"""Autopsy 2026-11-20: extended_panel's candle volume must join the bulk file's volume without a jump at the seam (BULK_END)."""
import numpy as np
import pandas as pd
import pytest

import apex.hl_search3 as h3


def _write(tmp_path, bulk_mult: float, days: int = 200, seam: int = 120):
    idx = pd.date_range("2025-12-01", periods=days, freq="D")
    rng = np.random.default_rng(3)
    d1 = tmp_path / "data/hl/d1"
    fr = tmp_path / "data/hl/funding_recent"
    d1.mkdir(parents=True)
    fr.mkdir(parents=True)
    P, V = {}, {}
    for i, c in enumerate(("AAA", "BBB", "CCC")):
        px = 10.0 * (i + 1) * np.exp(np.cumsum(rng.normal(0, 0.02, days)))
        base = rng.uniform(1e5, 3e5, days)                       # base-unit volume
        o = np.r_[px[0], px[:-1]]
        pd.DataFrame({"o": o, "c": px, "v": base}, index=idx).to_parquet(d1 / f"{c}.parquet")
        P[c] = pd.Series(px, index=idx)
        V[c] = pd.Series(base * px * bulk_mult, index=idx)       # the bulk file's dollars, at whatever scale it counts them
        h = pd.date_range(idx[0], idx[-1] + pd.Timedelta(hours=23), freq="h")
        pd.DataFrame({"rate": 1e-5}, index=h).to_parquet(fr / f"{c}.parquet")
    bulk_idx = idx[:seam]
    native = {"P": pd.DataFrame(P).loc[bulk_idx], "V": pd.DataFrame(V).loc[bulk_idx], "F": pd.DataFrame(1e-4, index=bulk_idx, columns=list(P))}
    return idx, seam, native


@pytest.mark.parametrize("bulk_mult", [1.0, 2.0])
def test_volume_has_no_jump_at_the_seam(tmp_path, monkeypatch, bulk_mult):
    idx, seam, native = _write(tmp_path, bulk_mult)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(h3, "load_native", lambda: native)
    D = h3.extended_panel(str(idx[-1].date()))
    V = D["V"]
    before = V.iloc[seam - 30:seam].mean()
    after = V.iloc[seam:seam + 30].mean()
    ratio = (after / before).median()
    # before the fix a bulk file counted as base x price read as half the candles after the seam (ratio about 2)
    assert 0.8 < ratio < 1.25


def test_seam_scale_falls_back_to_one_without_overlap():
    a = pd.DataFrame({"X": [1.0, 2.0]}, index=pd.date_range("2025-01-01", periods=2))
    b = pd.DataFrame({"X": [np.nan, np.nan]}, index=a.index)
    assert h3.seam_scale(a, b, a.index[-1]) == 1.0
    assert h3.seam_scale(a, a * 0.5, a.index[-1]) == 2.0
