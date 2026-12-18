"""apex/edge_sleeves.py: pure, causal (prefix_sha256 lookahead proof), shuffled futures change nothing, idempotent child ids."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from apex import edge_sleeves as sl


def _sleeves(n: int = 120, seed: int = 4) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2026-06-01", periods=n, freq="D")
    return pd.DataFrame({"carry": rng.normal(0.0004, 0.002, n), "ts_trend": rng.normal(0.0003, 0.008, n)}, index=idx)


def test_weights_are_causal_prefix_hash_unchanged_when_the_future_changes():
    r = _sleeves()
    w = sl.equal_risk_weights(r)
    for k in (15, 40, 80, 118):
        future = r.copy()
        future.iloc[k + 1:] = future.iloc[k + 1:] * -7.0 + 0.05            # rewrite everything after day k
        w2 = sl.equal_risk_weights(future)
        assert sl.prefix_sha256(w, k + 1) == sl.prefix_sha256(w2, k + 1)  # weights through k+1 use data through k only
        assert sl.prefix_sha256(sl.combine(r, w).to_frame(), k) == sl.prefix_sha256(sl.combine(future, w2).to_frame(), k)


def test_shuffling_future_rows_changes_nothing_before_them():
    r = _sleeves()
    w = sl.equal_risk_weights(r)
    rng = np.random.default_rng(1)
    k = 60
    shuf = r.copy()
    shuf.iloc[k + 1:] = r.iloc[k + 1:].to_numpy()[rng.permutation(len(r) - k - 1)]
    assert sl.prefix_sha256(w, k + 1) == sl.prefix_sha256(sl.equal_risk_weights(shuf), k + 1)


def test_weights_sum_to_one_and_favour_the_calmer_sleeve():
    w = sl.equal_risk_weights(_sleeves())
    assert np.allclose(w.sum(axis=1), 1.0)
    assert (w.iloc[:sl.MIN_PERIODS] == 0.5).all().all()                    # equal until the window has data (t-1)
    assert w["carry"].iloc[sl.MIN_PERIODS] != 0.5                             # day 10 uses days 0..9: the first risk weight
    assert w["carry"].iloc[-1] > 0.7                                          # carry's sd is a quarter of trend's


def test_shuffled_labels_give_no_combined_edge():
    """Control: pairing a zero-mean sleeve with a shuffled copy of itself gives a mean indistinguishable from zero."""
    rng = np.random.default_rng(8)
    idx = pd.date_range("2026-01-01", periods=400, freq="D")
    a = pd.Series(rng.normal(0.0, 0.01, 400), index=idx)
    r = pd.DataFrame({"a": a, "a_shuffled": a.to_numpy()[rng.permutation(400)]}, index=idx)
    c = sl.combine(r)
    t = c.mean() / (c.std(ddof=1) / np.sqrt(len(c)))
    assert abs(t) < 3.0


def test_sliced_entry_grows_in_slices_and_shrinks_at_once_with_idempotent_ids():
    start = pd.Timestamp("2026-12-10 05:37")
    grow = sl.sliced_entry("hype_hedge", 0.0, 1_000_000.0, start, slices=24)
    assert len(grow) == 24 and sum(c["spot_usd"] for c in grow) == pytest.approx(1_000_000.0)
    assert all(c["perp_usd"] == -c["spot_usd"] for c in grow)
    assert grow[0]["hour"] == "2026-12-10T05" and grow[-1]["hour"] == "2026-12-11T04"
    assert sl.sliced_entry("hype_hedge", 0.0, 1_000_000.0, start, slices=24) == grow             # same inputs, same ids
    assert len({c["spot_cloid"] for c in grow} | {c["perp_cloid"] for c in grow}) == 48
    shrink = sl.sliced_entry("hype_hedge", 1_000_000.0, 200_000.0, start, slices=24)
    assert len(shrink) == 1 and shrink[0]["reduce"] and shrink[0]["spot_usd"] == pytest.approx(-800_000.0)
    assert sl.sliced_entry("hype_hedge", 5.0, 5.0, start) == []
    with pytest.raises(ValueError):
        sl.sliced_entry("hype_hedge", 0.0, 1.0, start, slices=0)


def test_capital_tier_units_scale_linearly_and_skip_missing_mids():
    u1 = sl.capital_tier_units({"BTC": 0.2, "ETH": -0.1, "NOPE": 0.3}, 10_000.0, {"BTC": 50_000.0, "ETH": 2_500.0})
    u2 = sl.capital_tier_units({"BTC": 0.2, "ETH": -0.1, "NOPE": 0.3}, 100_000.0, {"BTC": 50_000.0, "ETH": 2_500.0})
    assert u1 == {"BTC": pytest.approx(0.04), "ETH": pytest.approx(-0.4)}
    assert all(u2[c] == pytest.approx(10 * u1[c]) for c in u1)
    with pytest.raises(ValueError):
        sl.capital_tier_units({"BTC": 0.1}, 0.0, {"BTC": 1.0})


def test_module_is_paper_only():
    assert sl.EXECUTION_MODE == "PAPER_SHADOW_ONLY" and sl.LIVE_ORDER_CAPABLE is False
