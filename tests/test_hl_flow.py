import io
import urllib.error
import zipfile

import numpy as np
import pandas as pd
import pytest

from apex import hl_flow as f
from apex.data import hourly as h


def _zip(text: str) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("x.csv", text)
    return b.getvalue()


ROW = "1640995200000,1,1,1,{c},10,1640998799999,{q},7,5,{t},0"


@pytest.mark.parametrize("head", ["", ",".join(h.NAMES) + "\n"])
def test_a_file_parses_with_or_without_its_header(head):
    d = h.parse_zip(_zip(head + ROW.format(c=2.5, q=100, t=60) + "\n"))
    assert d.index[0] == pd.Timestamp("2022-01-01") and d["close"].iloc[0] == 2.5
    assert d["quote_volume"].iloc[0] == 100.0 and d["count"].iloc[0] == 7.0 and d["taker_buy_quote_volume"].iloc[0] == 60.0


def test_microsecond_stamps_read_as_the_same_hour():
    d = h.parse_zip(_zip("1640995200000000,1,1,1,2,10,1640998799999,3,7,5,1,0\n"))
    assert d.index[0] == pd.Timestamp("2022-01-01")


def test_a_missing_month_is_skipped_but_another_error_is_not():
    def get(url):
        if "2022-01" in url:
            raise urllib.error.HTTPError(url, 404, "x", {}, None)
        return _zip(ROW.format(c=2, q=1, t=1) + "\n")
    assert len(h.hourly_bars("A", "2022-01", "2022-02", get)) == 1

    def bad(url):
        raise urllib.error.HTTPError(url, 500, "x", {}, None)
    with pytest.raises(urllib.error.HTTPError):
        h.hourly_bars("A", "2022-01", "2022-02", bad)


def _bars(closes):
    idx = pd.date_range("2024-01-01", periods=len(closes), freq="h")
    q = pd.Series(np.arange(1.0, len(closes) + 1), index=idx)
    return pd.DataFrame({"close": closes, "quote_volume": q, "count": 2.0, "taker_buy_quote_volume": q / 2}, index=idx)


def test_daily_features_split_us_hours_and_count_ups_and_downs():
    c = np.exp(np.arange(48) * 0.01)
    c[30] = c[29]                                # no move in hour 30
    x = h.daily_features(_bars(c))
    first = x.loc["2024-01-01"]
    assert first["ret"] == pytest.approx(23 * 0.01)                 # the very first hour has no return
    assert first["ret_us"] == pytest.approx(8 * 0.01)
    assert first["n"] == 23 and first["up"] == 23 and first["down"] == 0
    assert first["m2"] == pytest.approx(23 * 0.01 ** 2) and first["m3"] == pytest.approx(23 * 0.01 ** 3)
    assert first["qvol"] == sum(range(1, 25)) and first["qvol_us"] == sum(range(14, 22))
    assert first["trades"] == 48 and first["taker"] == first["qvol"] / 2
    second = x.loc["2024-01-02"]
    assert second["n"] == 24 and second["ret"] == pytest.approx(np.log(c[47] / c[23]))
    assert second["up"] == 23 and second["down"] == 0               # hour 30 is flat, and hour 31 recovers it


def test_a_falling_hour_counts_as_down():
    x = h.daily_features(_bars(np.array([2.0, 1.0, 1.5])))
    assert x["up"].iloc[0] == 1 and x["down"].iloc[0] == 1


def test_download_skips_a_finished_coin_and_keeps_hours_only_for_the_two(tmp_path, monkeypatch):
    monkeypatch.setattr(h, "FEATURES", tmp_path / "f")
    monkeypatch.setattr(h, "HOURS", tmp_path / "h")
    monkeypatch.setattr(h, "FIRST", "2022-01")
    monkeypatch.setattr(h, "LAST", "2022-01")
    monkeypatch.setattr(h, "LONG_FIRST", "2022-01")
    seen = []

    def get(url):
        seen.append(url)
        return _zip(ROW.format(c=2, q=1, t=1) + "\n")
    assert h.download(["AUSDT", "BTCUSDT"], get, threads=1) == {"done": 2}
    assert (tmp_path / "h" / "BTCUSDT.parquet").exists() and not (tmp_path / "h" / "AUSDT.parquet").exists()
    n = len(seen)
    assert h.download(["AUSDT"], get, threads=1) == {"kept": 1} and len(seen) == n


def _panel(days=200):
    idx = pd.date_range("2023-01-01", periods=days)
    return {k: pd.DataFrame(1.0, index=idx, columns=["A", "B"]) for k in f.FEATURE_NAMES}, idx


def test_load_features_leaves_a_missing_coin_blank(tmp_path):
    idx = pd.date_range("2024-01-01", periods=2)
    pd.DataFrame({k: 1.0 for k in f.FEATURE_NAMES}, index=idx).to_parquet(tmp_path / "A.parquet")
    x = f.load_features(idx, ["A", "B"], tmp_path)
    assert x["ret"]["A"].tolist() == [1.0, 1.0] and x["ret"]["B"].isna().all()


def test_trade_size_rises_when_trades_grow_and_stops_the_day_before():
    p, idx = _panel()
    q = p["qvol"].copy()
    q.loc[idx[150:], "A"] = 3.0                  # the same trades, three times the dollars
    p["qvol"] = q
    s = f.size_signal(p)
    assert s["A"].iloc[155] > 0.5 and s["B"].iloc[155] == 0.0
    assert s["A"].iloc[150] == pytest.approx(0.0)
    q2 = q.copy()
    q2.iloc[160, 0] = 1e6                         # today's dollars are not read today
    assert f.size_signal({**p, "qvol": q2})["A"].iloc[160] == s["A"].iloc[160]


def test_a_week_needs_five_days_and_ninety_days_forty_five():
    p, idx = _panel()
    q = p["qvol"].copy()
    q.iloc[:, 0] = np.nan
    q.iloc[100:104, 0] = 1.0                      # four days are not a week
    assert f.size_signal({**p, "qvol": q})["A"].isna().all()
    q.iloc[100:150, 0] = 1.0
    x = f.size_signal({**p, "qvol": q})["A"]
    assert np.isnan(x.iloc[144]) and x.iloc[145] == pytest.approx(0.0)        # 45 days end on day 144, and are read the day after


def test_skew_keeps_its_sign_and_reads_nothing_of_today():
    falls = np.exp(np.r_[np.zeros(30), np.full(18, -0.5)])     # one fall in hour 30, and it stays down
    x = h.daily_features(_bars(falls))
    assert x["m3"].iloc[1] == pytest.approx(-0.125)
    p, idx = _panel(60)
    p["m3"] = pd.DataFrame(0.001, index=idx, columns=["A", "B"])
    m3 = p["m3"].copy()
    m3.iloc[40, 0] = 99.0
    assert f.skew_signal({**p, "m3": m3})["A"].iloc[40] == f.skew_signal(p)["A"].iloc[40]


def test_a_gap_leaves_too_few_days_for_the_week_and_for_ninety():
    p, idx = _panel()
    q = p["qvol"].copy()
    q.iloc[100:, 0] = np.nan                      # the coin stops on day 99
    x = f.size_signal({**p, "qvol": q})["A"]
    assert x.iloc[100:103].notna().all()          # on day 102 the week is days 95 to 101, of which five have bars
    assert x.iloc[102] == pytest.approx(0.0) and x.iloc[103:].isna().all()
    q = p["qvol"].copy()
    q.iloc[:, 0] = np.nan
    q.iloc[100:144, 0] = 1.0                      # 44 days have a week but not 90 days
    assert f.size_signal({**p, "qvol": q})["A"].isna().all()


def test_taker_fade_is_short_when_buyers_chase():
    p, idx = _panel()
    t = p["taker"] * 0.5
    t.loc[idx[150:], "A"] = 0.9
    p["taker"] = t
    s = f.taker_signal(p)
    assert s["A"].iloc[155] < -0.2 and s["B"].iloc[155] == pytest.approx(0.0)


def test_tug_counts_us_hours_against_the_rest_with_the_right_sign():
    p, idx = _panel(60)
    p["ret"] = pd.DataFrame({"A": 0.02, "B": 0.02}, index=idx)
    p["ret_us"] = pd.DataFrame({"A": 0.02, "B": 0.0}, index=idx)
    s = f.tug_signal(p)
    assert s["A"].iloc[40] == pytest.approx(28 * 0.02)
    assert s["B"].iloc[40] == pytest.approx(-28 * 0.02)
    assert s["A"].iloc[:21].isna().all() and s["A"].iloc[21:].notna().all()


def test_skew_is_minus_the_formula():
    p, idx = _panel(60)
    p["n"] = pd.DataFrame(24.0, index=idx, columns=["A", "B"])
    p["m2"] = pd.DataFrame(0.01, index=idx, columns=["A", "B"])
    p["m3"] = pd.DataFrame({"A": 0.001, "B": -0.001}, index=idx)
    s = f.skew_signal(p)
    want = np.sqrt(28 * 24) * 28 * 0.001 / (28 * 0.01) ** 1.5
    assert s["A"].iloc[40] == pytest.approx(-want) and s["B"].iloc[40] == pytest.approx(want)


def test_smooth_is_the_share_of_up_hours_less_down():
    p, idx = _panel(100)
    p["n"] = pd.DataFrame(24.0, index=idx, columns=["A", "B"])
    p["up"] = pd.DataFrame({"A": 18.0, "B": 6.0}, index=idx)
    p["down"] = pd.DataFrame({"A": 6.0, "B": 18.0}, index=idx)
    s = f.smooth_signal(p)
    assert s["A"].iloc[70] == pytest.approx(0.5) and s["B"].iloc[70] == pytest.approx(-0.5)
    assert s["A"].iloc[:42].isna().all() and s["A"].iloc[42:].notna().all()


def test_us_share_rises_with_the_week():
    p, idx = _panel()
    u = p["qvol_us"] * 0.3
    u.loc[idx[150:], "A"] = 0.8
    p["qvol_us"] = u
    s = f.us_share_signal(p)
    assert s["A"].iloc[155] > 0.3 and s["B"].iloc[155] == pytest.approx(0.0)


def test_leverage_is_short_where_perps_take_over_and_blank_without_spot():
    idx = pd.date_range("2023-01-01", periods=200)
    perp = pd.DataFrame(1.0, index=idx, columns=["A", "B", "C"])
    perp.loc[idx[150:], "A"] = 9.0
    spot = pd.DataFrame({"A": 1.0, "B": 1.0, "C": np.nan}, index=idx)
    s = f.leverage_signal(perp, spot)
    assert s["A"].iloc[155] < -0.2 and s["B"].iloc[155] == pytest.approx(0.0) and s["C"].isna().all()


def test_spot_volume_reads_the_plain_name_for_a_thousand_coin(tmp_path):
    idx = pd.date_range("2024-01-01", periods=3)
    pd.DataFrame({"qvol": [1.0, 2.0, 3.0]}, index=idx).to_parquet(tmp_path / "PEPEUSDT.parquet")
    x = f.spot_volume(idx, ["1000PEPEUSDT", "ZZZUSDT"], tmp_path)
    assert x["1000PEPEUSDT"].tolist() == [1.0, 2.0, 3.0] and x["ZZZUSDT"].isna().all()


def test_to_venue_maps_names():
    idx = pd.date_range("2024-01-01", periods=2)
    s = pd.DataFrame({"AUSDT": 1.0, "1000PEPEUSDT": 2.0, "1000000MOGUSDT": 3.0}, index=idx)
    x = f.to_venue(s, idx, ["A", "kPEPE", "MOG"])
    assert x["A"].iloc[0] == 1.0 and x["kPEPE"].iloc[0] == 2.0 and x["MOG"].isna().all()


def test_hour_table_puts_each_return_under_its_hour():
    idx = pd.date_range("2024-01-01", periods=30, freq="h")
    c = pd.Series(1.0, index=idx)
    c.iloc[5:] = np.exp(0.03)
    t = f.hour_table(c)
    assert t.loc["2024-01-01", 5] == pytest.approx(0.03) and t.loc["2024-01-01", 6] == 0.0
    assert list(t.columns) == list(range(24))


def _table(best=13, days=400):
    idx = pd.date_range("2022-01-01", periods=days)
    t = pd.DataFrame(-0.001, index=idx, columns=range(24))
    for k in range(6):
        t[(best + k) % 24] = 0.002
    return t


def test_window_picks_the_best_run_wrapping_midnight_after_a_full_year():
    s = f.window_starts(_table(21))
    assert s.iloc[:365].isna().all() and s.iloc[365] == 21.0 and s.iloc[-1] == 21.0


def test_window_reads_nothing_of_today_and_is_flat_when_no_run_is_positive():
    t = _table(5)
    t2 = t.copy()
    t2.iloc[380, 0] = 9.0                          # today cannot move today's choice
    assert f.window_starts(t2).iloc[380] == f.window_starts(t).iloc[380]
    assert f.window_starts(t2).iloc[381] != f.window_starts(t).iloc[381]
    assert f.window_starts(pd.DataFrame(-0.001, index=t.index, columns=t.columns)).notna().sum() == 0


def _hours(days=5, step=0.001):
    idx = pd.date_range("2024-01-01", periods=days * 24, freq="h")
    c = np.exp(np.arange(len(idx)) * step)
    return pd.DataFrame({"A": c, "B": c}, index=idx)


IDX = pd.date_range("2024-01-01", periods=5)
ZERO = pd.DataFrame(0.0, index=IDX, columns=["A", "B"])


def _one(hour):
    return pd.Series([np.nan, float(hour), np.nan, np.nan, np.nan], index=IDX)


def test_window_book_earns_its_six_hours_less_two_sides_and_funding():
    H = _hours()
    r, n = f.window_book(H, ZERO, _one(9))         # 09:00 to 15:00, no stamp
    assert n == 1 and r.iloc[1] == pytest.approx(np.expm1(6 * 0.001) - 2 * 6.5e-4)
    assert r.iloc[0] == 0.0
    r2, _ = f.window_book(H, ZERO + 0.0003, _one(6))   # 06:00 to 12:00, past the 08:00 stamp
    assert r2.iloc[1] == pytest.approx(np.expm1(6 * 0.001) - 2 * 6.5e-4 - 0.0003 / 3)
    r3, _ = f.window_book(H, ZERO, _one(9), cost_mult=2.0)
    assert r3.iloc[1] == pytest.approx(np.expm1(6 * 0.001) - 4 * 6.5e-4)


def test_window_book_runs_late_when_asked():
    x = np.exp(np.r_[np.zeros(34), np.full(86, 0.05)])    # one jump, in hour 34, 10:00 on day two
    H = pd.DataFrame({"A": x, "B": x}, index=_hours().index)
    assert f.window_book(H, ZERO, _one(5), cost_bp=0.0)[0].iloc[1] == pytest.approx(np.expm1(0.05))   # its last hour is 10:00
    assert f.window_book(H, ZERO, _one(4), cost_bp=0.0)[0].iloc[1] == 0.0                              # its last hour is 09:00
    assert f.window_book(H, ZERO, _one(10), cost_bp=0.0)[0].iloc[1] == pytest.approx(np.expm1(0.05))
    assert f.window_book(H, ZERO, _one(10), delay=1, cost_bp=0.0)[0].iloc[1] == 0.0


def test_window_book_skips_an_overlap_but_not_the_next_clear_day():
    over = pd.Series([22.0, 0.0, np.nan, np.nan, np.nan], index=IDX)    # the first runs to 04:00 on day two
    assert f.window_book(_hours(), ZERO, over)[1] == 1
    clear = pd.Series([22.0, 4.0, np.nan, np.nan, np.nan], index=IDX)
    assert f.window_book(_hours(), ZERO, clear)[1] == 2


def test_random_starts_keep_the_same_days():
    idx = pd.date_range("2024-01-01", periods=50)
    st = pd.Series([3.0, np.nan] * 25, index=idx)
    x = f.random_starts(st, np.random.default_rng(1))
    assert x.notna().tolist() == st.notna().tolist() and x.dropna().nunique() > 3
