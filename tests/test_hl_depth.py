import io
import urllib.error
import zipfile

import numpy as np
import pandas as pd
import pytest

from apex import hl_depth as hd
from apex.data import depth as dd

LEVELS = [-5.0, -4.0, -3.0, -2.0, -1.0, -0.2, 0.2, 1.0, 2.0, 3.0, 4.0, 5.0]


def _zip(levels=LEVELS, scale=1.0, bid_extra=0.0):
    rows = ["timestamp,percentage,depth,notional"]
    for t in ("2026-11-06 00:00:01", "2026-11-06 00:00:31", "2026-11-06 00:01:01"):
        for p in levels:
            rows.append(f"{t},{p:.2f},1,{(abs(p) * 100 * scale + (bid_extra if p < 0 else 0))}")
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("f.csv", "\n".join(rows))
    return b.getvalue()


def test_reduce_file_reads_levels_and_signs_bids_as_negative():
    r = dd.reduce_file(_zip(bid_extra=100.0))
    assert r["depth1"] == pytest.approx(300.0) and r["depth5"] == pytest.approx(1100.0)
    assert r["skew5"] == pytest.approx(100.0 / 1100.0)


def test_reduce_file_uses_the_median_so_one_bad_snapshot_cannot_move_it():
    rows = ["timestamp,percentage,depth,notional"] + [f"t{i},{p},1,{1e12 if i == 0 else 100.0}" for i in range(3) for p in (-5.0, -1.0, 1.0, 5.0)]
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("f.csv", "\n".join(rows))
    assert dd.reduce_file(b.getvalue())["depth1"] == 200.0


def test_reduce_file_gives_nothing_without_a_needed_level_or_with_an_empty_book():
    assert dd.reduce_file(_zip(levels=[-1.0, 1.0])) is None
    assert dd.reduce_file(_zip(scale=0.0)) is None


def test_sample_days_move_through_the_weekdays():
    assert set(dd.sample_days().dayofweek) == set(range(7))


def _http(code):
    return urllib.error.HTTPError("u", code, "x", {}, None)


def test_coin_rows_treat_404_as_no_file_and_report_any_other_failure():
    days = pd.to_datetime(["2024-01-01", "2024-01-06", "2024-01-11", "2024-01-16"])
    seq = [_zip(), _http(404), _http(500), b"not a zip"]

    def get(url):
        v = seq.pop(0)
        if isinstance(v, Exception):
            raise v
        return v
    rows, failed = dd.coin_rows("X", days, get)
    assert list(rows.index) == [days[0]] and failed == ["2024-01-11", "2024-01-16"]


def test_update_coin_resumes(tmp_path):
    days = pd.to_datetime(["2024-01-01", "2024-01-06"])
    calls = []

    def get(url):
        calls.append(url)
        return _zip()
    assert dd.update_coin("X", days[:1], tmp_path, get)[0] == 1
    assert dd.update_coin("X", days, tmp_path, get)[0] == 1
    assert len(calls) == 2 and len(pd.read_parquet(tmp_path / "X.parquet")) == 2


def test_wanted_days_reach_ahead_of_joining_the_list_and_skip_the_rest():
    idx = pd.date_range("2024-01-01", periods=200)
    e = pd.DataFrame(False, index=idx, columns=["IN", "NEVER"])
    e.loc[idx[100]:idx[120], "IN"] = True
    days = idx[::5]
    got = dd.wanted_days(e, days, lead=80)
    assert set(got) == {"IN"}
    assert got["IN"][0] == idx[20] and got["IN"][-1] == idx[120]


def _grid(n=200, step=5):
    return pd.date_range("2023-01-01", periods=n), step


def test_mm_exit_is_long_where_book_grew_against_volume_and_ignores_price_scale():
    idx, step = _grid()
    Q = pd.DataFrame({"UP": 1e6, "DOWN": 1e6, "RICH": 1e9}, index=idx)
    d = pd.DataFrame(np.nan, index=idx, columns=Q.columns)
    samples = idx[::step]
    d.loc[samples, "UP"] = np.r_[np.full(len(samples) - 3, 1e5), np.full(3, 2e5)]
    d.loc[samples, "DOWN"] = np.r_[np.full(len(samples) - 3, 1e5), np.full(3, 5e4)]
    d.loc[samples, "RICH"] = 1e8
    s = hd.mm_exit_signal(d, Q).iloc[-1]
    assert s["UP"] > 0 > s["DOWN"] and s["RICH"] == pytest.approx(0.0)
    assert s["UP"] == pytest.approx(np.log(2.0))


def test_signal_cannot_read_a_sample_before_it_is_published():
    idx, step = _grid()
    Q = pd.DataFrame({"X": 1e6}, index=idx)
    d = pd.DataFrame(np.nan, index=idx, columns=["X"])
    samples = idx[::step]
    d.loc[samples, "X"] = 1e5
    base = hd.mm_exit_signal(d, Q)["X"]
    t = samples[30]
    d2 = d.copy()
    d2.loc[t:, "X"] = 9e9                              # a later file cannot change anything up to and including its own day
    moved = hd.mm_exit_signal(d2, Q)["X"]
    pd.testing.assert_series_equal(base.loc[:t], moved.loc[:t])
    assert moved.loc[t + pd.Timedelta(days=1)] != base.loc[t + pd.Timedelta(days=1)]


def test_signal_goes_blank_when_a_coins_files_stop():
    idx, step = _grid()
    Q = pd.DataFrame({"X": 1e6}, index=idx)
    d = pd.DataFrame(np.nan, index=idx, columns=["X"])
    samples = idx[::step][:30]
    d.loc[samples, "X"] = 1e5
    s = hd.mm_exit_signal(d, Q)["X"]
    assert s.loc[samples[-1] + pd.Timedelta(days=1)] == pytest.approx(0.0)
    assert np.isnan(s.loc[samples[-1] + pd.Timedelta(days=hd.STALE + 2)])


def test_short_history_gives_no_signal():
    idx, step = _grid()
    Q = pd.DataFrame({"X": 1e6}, index=idx)
    d = pd.DataFrame(np.nan, index=idx, columns=["X"])
    d.loc[idx[::step][:hd.RECENT + hd.PAST_MIN - 1], "X"] = 1e5
    assert hd.mm_exit_signal(d, Q)["X"].isna().all()


def test_skew_signal_is_a_mean_of_three_and_lags():
    idx, step = _grid(60)
    x = pd.DataFrame(np.nan, index=idx, columns=["X"])
    samples = idx[::step]
    x.loc[samples, "X"] = 0.1
    x.loc[samples[-1], "X"] = 0.4
    s = hd.skew_signal(x)["X"]
    assert np.isnan(s.loc[samples[2]])
    assert s.loc[samples[2] + pd.Timedelta(days=1)] == pytest.approx(0.1)
    assert s.loc[samples[-1] + pd.Timedelta(days=1)] == pytest.approx(0.2)


def test_panel_leaves_days_without_a_sample_empty(tmp_path):
    idx = pd.date_range("2024-01-01", periods=10)
    pd.DataFrame({"depth1": [5.0]}, index=[idx[3]]).to_parquet(tmp_path / "X.parquet")
    p = hd.panel("depth1", idx, ["X", "GONE"], tmp_path)
    assert p.at[idx[3], "X"] == 5.0 and p["X"].notna().sum() == 1 and p["GONE"].isna().all()
