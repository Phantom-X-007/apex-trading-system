import numpy as np
import pandas as pd

from apex.carry import carry_pnl, cross_venue


def test_carry_collects_after_entry_and_pays_round_trip():
    idx = pd.date_range("2025-01-01", periods=40)
    edge = pd.Series(5e-4, index=idx)                    # 5 bp/day, far above the entry threshold
    out = carry_pnl(edge, cost_bp_round_trip=20.0, two_sided=False)
    first = out["pos"].ne(0).idxmax()
    assert first == idx[7]                               # 7-day mean exists at idx[6], earns from idx[7]
    assert np.isclose(out["pnl"].loc[first], 5e-4 - 10e-4)   # first day pays the opening half
    assert np.isclose(out["pnl"].iloc[-1], 5e-4)


def test_carry_is_causal_and_two_sided():
    idx = pd.date_range("2025-01-01", periods=60)
    hl = pd.Series(-4e-4, index=idx)
    bn = pd.Series(0.0, index=idx)
    a = cross_venue(hl, bn)
    assert (a["pos"].iloc[10:] == -1).all() and a["pnl"].iloc[20] > 0   # short the gap, collect it
    hl2 = hl.copy()
    hl2.iloc[45:] = 9e-4                                  # change the future only
    b = cross_venue(hl2, bn)
    pd.testing.assert_frame_equal(a.iloc[:45], b.iloc[:45])
