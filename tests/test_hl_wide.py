import io
import json
import urllib.error
import zipfile

import numpy as np
import pandas as pd
import pytest

from apex import hl_wide as w
from apex.data import wide as d

IDX = pd.date_range("2024-01-01", periods=300)


def test_upbit_days_read_utc_and_sort():
    x = d.upbit_days([{"candle_date_time_utc": "2024-01-02T00:00:00", "trade_price": 2, "candle_acc_trade_price": 20},
                      {"candle_date_time_utc": "2024-01-01T00:00:00", "trade_price": 1, "candle_acc_trade_price": 10}])
    assert x.index[0] == pd.Timestamp("2024-01-01") and x["close"].tolist() == [1.0, 2.0] and x["krw"].iloc[1] == 20.0


def test_upbit_history_walks_back_until_a_short_page(monkeypatch):
    urls = []

    def get(u):
        urls.append(u)
        days = ["2024-01-03", "2024-01-02"] if len(urls) == 1 else ["2024-01-01"]
        return json.dumps([{"candle_date_time_utc": f"{x}T00:00:00", "trade_price": 1, "candle_acc_trade_price": 1} for x in days]).encode()
    x = d.upbit_history("KRW-A", get, pause=0.0, limit=2)
    assert len(urls) == 2 and "to=2024-01-02T00:00:00Z" in urls[1] and "to=" not in urls[0] and len(x) == 3


def test_catalog_and_names():
    cat = {"data": [{"metric": "AdrActCnt", "frequencies": [{"frequency": "1b", "assets": ["z"]}, {"frequency": "1d", "assets": ["a"]}]}]}
    assert d.cm_assets(cat, "AdrActCnt") == ["a"] and d.cm_assets(cat, "X") == []
    assert d.perp_name("uni") == "UNIUSDT" and d.perp_name("eos_eth") == "EOSUSDT" and d.perp_name("avaxc") == "AVAXUSDT"


def test_cm_series_follows_pages():
    pages = [{"data": [{"asset": "a", "time": "2024-01-01T00:00:00.000000000Z", "AdrActCnt": "5"}], "next_page_url": "u2"},
             {"data": [{"asset": "a", "time": "2024-01-02T00:00:00.000000000Z", "AdrActCnt": "7"}]}]
    x = d.cm_series("a", ("AdrActCnt",), lambda u: json.dumps(pages.pop(0)).encode(), pause=0.0)
    assert x["AdrActCnt"].tolist() == [5.0, 7.0] and x.index[1] == pd.Timestamp("2024-01-02") and x.index.tz is None


def test_tff_rows_are_numbers_by_date():
    r = {"report_date_as_yyyy_mm_dd": "2024-01-02T00:00:00.000", "open_interest_all": "100", "asset_mgr_positions_long": "30", "asset_mgr_positions_short": "10", "lev_money_positions_long": "1", "lev_money_positions_short": "2"}
    x = d.tff_rows([r])
    assert x.index[0] == pd.Timestamp("2024-01-02") and x["asset_mgr_positions_long"].iloc[0] == 30.0


def test_tga_reads_each_naming_and_ignores_other_rows():
    x = d.tga_rows([
        {"record_date": "2022-03-01", "account_type": "Treasury General Account (TGA)", "close_today_bal": "500", "open_today_bal": "490"},
        {"record_date": "2022-03-01", "account_type": "Short-Term Cash Investments (Table V)", "close_today_bal": "9", "open_today_bal": "9"},
        {"record_date": "2026-01-02", "account_type": "Treasury General Account (TGA) Closing Balance", "close_today_bal": "null", "open_today_bal": "800"},
        {"record_date": "2026-01-02", "account_type": "Treasury General Account (TGA) Opening Balance", "close_today_bal": "null", "open_today_bal": "700"},
    ])
    assert x.tolist() == [500.0, 800.0]


def test_etf_rows_read_brackets_dashes_and_commas():
    html = """<table><tr><th>Date</th><th>IBIT</th><th>Total</th></tr>
    <tr><td>11 Jan 2024</td><td>1</td><td>655.3</td></tr>
    <tr><td>12 Jan 2024</td><td>1</td><td><span>(1,200.5)</span></td></tr>
    <tr><td>15 Jan 2024</td><td>1</td><td>-</td></tr>
    <tr><td>Total</td><td>1</td><td>9</td></tr></table>"""
    x = d.etf_rows(html)
    assert x.tolist() == [655.3, -1200.5] and x.index[1] == pd.Timestamp("2024-01-12")


def test_yahoo_closes_drop_blanks():
    raw = json.dumps({"chart": {"result": [{"timestamp": [1704067200, 1704153600], "indicators": {"quote": [{"close": [1300.0, None]}]}}]}}).encode()
    x = d.yahoo_closes(raw)
    assert x.tolist() == [1300.0] and x.index[0] == pd.Timestamp("2024-01-01")


def test_quarter_ends_are_last_fridays():
    q = d.quarter_ends(2024, 2024)
    assert [str(x.date()) for x in q] == ["2024-03-29", "2024-06-28", "2024-09-27", "2024-12-27"]


def test_quarterly_closes_skip_missing_months_and_read_either_file():
    def zipped(text):
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w") as z:
            z.writestr("x.csv", text)
        return b.getvalue()

    def get(u):
        if "2024-03" in u:
            return zipped("open_time,o,h,l,close,v\n1709251200000,1,1,1,50.0,1\n")
        if "2024-02" in u:
            return zipped("1706745600000,1,1,1,40.0,1\n")
        raise urllib.error.HTTPError(u, 404, "x", {}, None)
    x = d.quarterly_closes("BTC", pd.Timestamp("2024-03-29"), get)
    assert x.tolist() == [40.0, 50.0] and x.index[1] == pd.Timestamp("2024-03-01")

    def bad(u):
        raise urllib.error.HTTPError(u, 500, "x", {}, None)
    with pytest.raises(urllib.error.HTTPError):
        d.quarterly_closes("BTC", pd.Timestamp("2024-03-29"), bad)


def _px():
    P = pd.DataFrame({"BTCUSDT": 100.0, "AUSDT": 10.0, "1000PEPEUSDT": 2.0, "ZUSDT": 5.0}, index=IDX)
    krw = pd.DataFrame({"BTC": 1000.0 * 100, "A": 1000.0 * 10, "PEPE": 1000.0 * 2 / 1000}, index=IDX)
    return P, krw


def test_relative_premium_cancels_the_won_and_scales_a_thousand_coin():
    P, krw = _px()
    r = w.relative_premium(krw, P)
    assert r["AUSDT"].iloc[0] == pytest.approx(0.0) and r["1000PEPEUSDT"].iloc[0] == pytest.approx(0.0) and r["ZUSDT"].isna().all()
    k2 = krw.copy()
    k2["A"] *= 1.1
    k2 = k2 * 1.3                                 # all of Korea dearer, and only A relatively so
    assert w.relative_premium(k2, P)["AUSDT"].iloc[0] == pytest.approx(0.1)


def test_a_huge_gap_is_a_different_token():
    P, krw = _px()
    krw["A"] *= 3.0
    assert w.relative_premium(krw, P)["AUSDT"].isna().all()


def test_kimchi_is_short_the_premium_and_stops_the_day_before():
    P, krw = _px()
    krw.loc[IDX[100:], "A"] *= 1.2
    s = w.kimchi_signal(krw, P)
    assert s["AUSDT"].iloc[110] == pytest.approx(-0.2) and s["AUSDT"].iloc[50] == pytest.approx(0.0)
    k2 = krw.copy()
    k2.loc[IDX[150], "A"] *= 1.1
    assert w.kimchi_signal(k2, P)["AUSDT"].iloc[150] == s["AUSDT"].iloc[150]


def test_korea_is_short_a_surge_and_a_thousand_coin_is_not_scaled_by_value():
    P, krw = _px()
    Q = pd.DataFrame(1e6, index=IDX, columns=P.columns)
    val = pd.DataFrame(1e8, index=IDX, columns=krw.columns)
    val.loc[IDX[200:], "A"] = 5e8
    s = w.korea_signal(val, krw, P, Q)
    assert s["AUSDT"].iloc[205] < -0.5 and s["BTCUSDT"].iloc[205] == pytest.approx(0.0) and s["ZUSDT"].isna().all()
    v2 = val.copy()
    v2.loc[IDX[200:], "PEPE"] = 5e8
    assert w.korea_signal(v2, krw, P, Q)["1000PEPEUSDT"].iloc[205] == pytest.approx(s["AUSDT"].iloc[205])


def test_market_premium_is_on_when_low_and_reads_to_the_day_before():
    k = pd.Series(1000.0 * 100, index=IDX)
    b = pd.Series(100.0, index=IDX)
    fx = pd.Series(1000.0, index=IDX)
    k.iloc[200:] *= 0.9
    on = w.market_premium_on(k, b, fx, IDX)
    assert not on.iloc[150] and on.iloc[210]
    assert not on.iloc[200]                       # the fall of day 200 is known after it
    fx2 = fx.iloc[::2]                            # a rate on some days is carried over
    assert w.market_premium_on(k, b, fx2, IDX).iloc[210]


def test_listing_shorts_only_a_new_market_with_a_month_on_binance():
    P = pd.DataFrame({"BTCUSDT": 1.0, "OLD": 1.0, "NEW": np.r_[np.full(100, np.nan), np.ones(200)], "BEFORE": 1.0, "THIN": 1.0, "NONE": 1.0}, index=IDX)
    krw = pd.DataFrame(index=IDX, columns=["BTC", "OLD", "NEW", "BEFORE", "THIN"], dtype=float)
    krw["BTC"] = 1.0
    krw["BEFORE"] = 1.0                           # already there when the record starts
    krw.loc[IDX[50:], "OLD"] = 1.0
    krw.loc[IDX[110:], "NEW"] = 1.0               # ten days on Binance is too few
    krw.loc[IDX[60:], "THIN"] = 1.0
    elig = pd.DataFrame(True, index=IDX, columns=P.columns)
    elig["THIN"] = False
    s = w.listing_sides(krw, P, elig)
    assert s["OLD"].iloc[50] == -1.0 and s.sum().sum() == -1.0


def test_bitcoin_itself_and_the_start_of_upbit_s_record_are_no_events():
    P = pd.DataFrame({"BTCUSDT": 1.0, "OLD": 1.0}, index=IDX)
    krw = pd.DataFrame({"BTC": 1.0, "OLD": 1.0}, index=IDX[60:])    # the file itself starts inside Binance's record, so both look new
    elig = pd.DataFrame(True, index=IDX, columns=P.columns)
    assert w.listing_sides(krw, P, elig).sum().sum() == 0.0
    late = pd.DataFrame({"BTC": 1.0, "OLD": 1.0}, index=IDX[60:])
    late.loc[IDX[60:70], "BTC"] = np.nan
    late.loc[IDX[60:70], "OLD"] = 1.0
    assert (w.listing_sides(late, P, elig)["BTCUSDT"] == 0.0).all()    # a later first day for Bitcoin is still not a listing


def test_chain_panel_keeps_the_longer_record(tmp_path):
    a = pd.DataFrame({"AdrActCnt": [1.0, 2.0, 3.0]}, index=IDX[:3])
    b = pd.DataFrame({"AdrActCnt": [9.0]}, index=IDX[:1])
    a.to_parquet(tmp_path / "AUSDT__a.parquet")
    b.to_parquet(tmp_path / "AUSDT__a_eth.parquet")
    x = w.chain_panel("AdrActCnt", IDX[:3], ["AUSDT", "B"], tmp_path)
    assert x["AUSDT"].tolist() == [1.0, 2.0, 3.0] and x["B"].isna().all()


def test_mvrv_is_long_the_low_with_a_lag_of_two():
    idx = pd.date_range("2022-01-01", periods=500)
    m = pd.DataFrame({"A": np.exp(np.random.default_rng(1).normal(0, 0.05, 500))}, index=idx)
    m.iloc[400:, 0] = 0.1
    s = w.mvrv_signal(m)["A"]
    assert s.iloc[403] > 2.0 and abs(s.iloc[401]) < 3.0 and s.iloc[401] < s.iloc[402]
    assert s.iloc[:181].isna().all() and s.iloc[182:].notna().all()


def test_active_is_long_growth_with_a_lag_of_two():
    a = pd.DataFrame({"A": 100.0}, index=IDX)
    a.iloc[250:, 0] = 300.0
    s = w.active_signal(a)["A"]
    assert s.iloc[260] > 0.1 and s.iloc[200] == pytest.approx(0.0) and s.iloc[251] == pytest.approx(0.0)
    assert s.iloc[252] > 0.0 and s.iloc[:91].isna().all()


def test_tff_waits_for_the_report_and_goes_stale():
    idx = pd.date_range("2023-01-03", periods=80, freq="7D")
    d_ = pd.DataFrame({"asset_mgr_positions_long": 10.0, "asset_mgr_positions_short": 0.0, "open_interest_all": 100.0}, index=idx)
    d_.iloc[40:, 0] = 50.0
    days = pd.date_range("2023-06-01", "2024-10-01")
    on = w.tff_on(d_, days)
    t = idx[40]
    assert not on[t + pd.Timedelta(days=5)] and on[t + pd.Timedelta(days=6)]
    assert not on[idx[-1] + pd.Timedelta(days=6 + 22)] if idx[-1] + pd.Timedelta(days=28) in on.index else True
    short = w.tff_on(d_.iloc[:45], days)
    assert on[idx[44] + pd.Timedelta(days=6)] and short[idx[44] + pd.Timedelta(days=6 + 21)] and not short[idx[44] + pd.Timedelta(days=6 + 22)]


def test_tff_needs_a_past_to_compare_a_report_with():
    idx = pd.date_range("2023-01-03", periods=40, freq="7D")
    x = pd.DataFrame({"asset_mgr_positions_long": np.arange(40.0), "asset_mgr_positions_short": 0.0, "open_interest_all": 100.0}, index=idx)
    on = w.tff_on(x, pd.date_range("2023-01-01", "2024-02-01"))
    assert not on[idx[25] + pd.Timedelta(days=6)] and on[idx[26] + pd.Timedelta(days=6)]   # 26 reports end on the 26th, so the 27th is the first it can be set against


def test_liquidity_is_on_when_cash_fell_and_waits_two_days():
    days = pd.date_range("2024-01-01", periods=120)
    tga = pd.Series(800.0, index=days)
    tga.iloc[60:] = 700.0
    rrp = pd.Series(100.0, index=days)
    on = w.liquidity_on(tga, rrp, days)
    assert not on.iloc[61] and on.iloc[62] and on.iloc[62 + 27] and not on.iloc[62 + 28]
    rrp2 = rrp.copy()
    rrp2.iloc[60:] = 400.0                        # more in the Fed's account than left the Treasury's
    assert not w.liquidity_on(tga, rrp2, days).iloc[70]


def test_etf_needs_five_reports_waits_two_days_and_goes_stale():
    days = pd.date_range("2024-01-01", periods=40)
    f = pd.Series(1.0, index=days[:20])
    on = w.etf_on(f, days)
    assert not on.iloc[5] and on.iloc[6]          # five reports end on day 4, and are read on day 6
    assert on.iloc[19 + 2 + 4] and not on.iloc[19 + 2 + 5]
    assert not w.etf_on(-f, days).any()


def test_basis_takes_the_nearest_contract_with_room_and_annualises():
    days = pd.date_range("2024-01-01", periods=100)
    spot = pd.Series(100.0, index=days)
    near, far = days[30], days[99] + pd.Timedelta(days=60)
    b = w.annual_basis(spot, {near: pd.Series(101.0, index=days), far: pd.Series(110.0, index=days)})
    assert b.iloc[0] == pytest.approx(0.01 * 365 / 30)
    assert b.iloc[16] == pytest.approx(0.01 * 365 / 14)   # 14 days left is enough
    assert b.iloc[17] == pytest.approx(0.10 * 365 / (far - days[17]).days)   # 13 is not


def test_basis_on_is_low_and_reads_the_day_before():
    x = pd.Series(0.1, index=IDX)
    x.iloc[250:] = 0.01
    on = w.basis_on(x, x, IDX)
    assert not on.iloc[200] and on.iloc[251] and not on.iloc[250]
    y = x.copy()
    y.iloc[260] = np.nan
    assert not w.basis_on(x, y, IDX).iloc[261]    # needs both coins
