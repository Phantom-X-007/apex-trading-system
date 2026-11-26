"""Stop-grid causality (GROUND_TRUTH 6.1 / 6.5): changing the future leaves everything before it unchanged."""
from __future__ import annotations

import numpy as np
import pandas as pd

from apex.strategies import assert_no_lookahead
from apex.strategies.stopgrid import (OPP_CANCEL, OPP_HEDGE, OPP_SAR, TP_BASKET, TP_POS, TP_TRAIL, CostModel,
                                      GridConfig, Stream, bars_to_adverse_path, simulate, step_from_vol)
from apex.strategies.stopgrid_study import bars_path


def _rw(n=40_000, seed=5):
    rng = np.random.default_rng(seed)
    px = np.round(2_000 * np.exp(np.cumsum(rng.normal(0, 2e-4, n))), 2)
    ts = np.cumsum(rng.integers(0, 300, n)).astype(np.int64) + 1_700_000_000_000
    return ts, px


def _mutate_after(px, cut, seed=9):
    rng = np.random.default_rng(seed)
    out = px.copy()
    tail = len(px) - cut - 1
    out[cut + 1:] = np.round(px[cut + 1:] * rng.uniform(0.97, 1.03, tail), 2)
    return out


def test_vol_step_uses_only_closed_minutes():
    ts, px = _rw()
    for cut in (5_000, 17_321, 33_000):
        a = step_from_vol(ts, px, 1.0)
        b = step_from_vol(ts, _mutate_after(px, cut), 1.0)
        assert np.array_equal(a[: cut + 1], b[: cut + 1])
        assert not np.array_equal(a, b)  # the future does move later steps


def test_vol_step_passes_repo_lookahead_shuffle():
    ts, px = _rw(8_000)

    def fn(df: pd.DataFrame) -> pd.DataFrame:
        return pd.DataFrame({"step": step_from_vol(df["ts"].to_numpy(np.int64), df["px"].to_numpy(float), 2.0)})

    df = pd.DataFrame({"ts": ts.astype(np.int64), "px": px})
    # assert_no_lookahead scales numeric columns after the cutoff; keep timestamps intact by using an int column
    df["ts"] = df["ts"].astype(np.int64)

    def fn2(d: pd.DataFrame) -> pd.DataFrame:
        return fn(pd.DataFrame({"ts": ts, "px": d["px"].to_numpy(float)}))

    assert_no_lookahead(fn2, df[["px"]], cutoff_idx=4_000)


def _cfgs():
    return [GridConfig(step_bp=3.0, tp_mode=TP_POS, opposite=OPP_HEDGE, max_loss_us=64.0),
            GridConfig(step_bp=2.0, tp_mode=TP_TRAIL, opposite=OPP_CANCEL),
            GridConfig(step_bp=2.0, tp_mode=TP_TRAIL, opposite=OPP_SAR, anchor_jitter_steps=0.9, seed=3),
            GridConfig(step_bp=2.0, tp_mode=TP_BASKET, opposite=OPP_CANCEL, max_loss_us=64.0, cycle_s=300.0),
            GridConfig(step_bp=1.0, vol_k=1.0, tp_mode=TP_POS, minute_reset=True)]


def test_simulator_past_fills_and_equity_ignore_the_future():
    ts, px = _rw()
    cost = CostModel("c", 4.5, 1.5, slip_bp=0.5, lat_ms=250, fill_delay_ms=100, tick=0.01,
                     fund_interval_ms=3_600_000, fund_rate=1e-5)
    for cut in (9_000, 25_000):
        # the fill price may use prints up to fill_delay_ms after a trigger (execution happens after it);
        # decisions never do. Mutate strictly after that horizon and compare everything up to the cut.
        horizon = int(np.searchsorted(ts, ts[cut] + cost.fill_delay_ms, side="right"))
        mut = px.copy()
        mut[horizon:] = _mutate_after(px, horizon - 1)[horizon:]
        a_st = Stream.make("a", ts, px, hs=0.005)
        b_st = Stream.make("b", ts, mut, hs=0.005)
        for cfg in _cfgs():
            a = simulate(a_st, cfg, cost, max_log=200_000)
            b = simulate(b_st, cfg, cost, max_log=200_000)
            ma = a.fills["ts"] <= ts[cut]
            mb = b.fills["ts"] <= ts[cut]
            for k in ("ts", "side", "kind", "level", "px", "qty", "fee"):
                assert np.array_equal(a.fills[k][ma], b.fills[k][mb]), (cfg, k)
            h_cut = int((ts[cut] - a.hour_t0) // 3_600_000)
            assert np.array_equal(a.equity_h[:h_cut], b.equity_h[:h_cut])


def test_bar_path_is_built_bar_by_bar():
    t = np.array([0, 60_000, 120_000], np.int64)
    o, h, l, c = (np.array(x, float) for x in ([100, 101, 99], [102, 101.5, 100], [99.5, 98, 97], [101, 99, 99.5]))
    ts, px = bars_path(t, o, h, l, c, res_bp=10.0)
    ts2, px2 = bars_to_adverse_path(t, o, h, l, c, res_bp=10.0)
    assert np.array_equal(ts, ts2) and np.allclose(px, px2)
    for k in range(3):
        m = (ts >= t[k]) & (ts < t[k] + 60_000)
        seg = px[m]
        assert seg[0] == o[k] and seg[-1] == c[k]
        assert seg.max() == h[k] and seg.min() == l[k]
    # up bar 0 visits the high first (adverse = longest path); changing bar 2 leaves bars 0-1 unchanged
    m0 = ts < 60_000
    assert np.argmax(px[m0]) < np.argmin(px[m0])
    ts3, px3 = bars_path(t, o, h, np.array([99.5, 98, 90.0]), c, res_bp=10.0)
    assert np.array_equal(px[ts < 120_000], px3[ts3 < 120_000])
    _, pf = bars_path(t, o, h, l, c, res_bp=10.0, order="favorable")
    assert len(pf) < len(px)  # favorable order = shorter path through the same range
