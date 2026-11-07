"""New worlds for clusters 194 to 203: Upbit's Korean market, Coin Metrics' chains, CFTC crypto futures, the Treasury's and the Fed's cash, spot ETF flows and Binance's dated futures.

python -m apex.data.wide
"""
from __future__ import annotations

import io
import json
import re
import time
import urllib.error
import zipfile
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

import pandas as pd

from .cross import _get, _put

ROOT = Path("data/wide")
UPBIT = "https://api.upbit.com/v1"
CM = "https://community-api.coinmetrics.io/v4"
TFF = "https://publicreporting.cftc.gov/resource/gpe5-46if.json"
TFF_MARKETS = {"BTC": "133741", "ETH": "146021"}
TGA = "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/accounting/dts/operating_cash_balance"
RRP = "https://markets.newyorkfed.org/api/rp/reverserepo/propositions/search.json"
ETF = "https://farside.co.uk/bitcoin-etf-flow-all-data/"
YAHOO_KRW = "https://query1.finance.yahoo.com/v8/finance/chart/KRW=X?period1=1483228800&period2=1800000000&interval=1d"
QUARTERLY = "https://data.binance.vision/data/futures/um/monthly/klines/{s}/1d/{s}-1d-{m}.zip"
START = "2021-01-01"
NAMES = {"avaxc": "AVAX"}                   # Coin Metrics' name for the C chain, where the token trades


def upbit_days(rows: List[dict]) -> pd.DataFrame:
    """Upbit's day runs on UTC when read by candle_date_time_utc, as Binance's does."""
    d = pd.DataFrame(rows)
    out = pd.DataFrame({"close": d["trade_price"].astype(float), "krw": d["candle_acc_trade_price"].astype(float)})
    out.index = pd.to_datetime(d["candle_date_time_utc"]).dt.floor("D")
    out.index.name = None
    return out[~out.index.duplicated()].sort_index()


def upbit_history(market: str, get: Callable = _get, pause: float = 0.15, limit: int = 200) -> pd.DataFrame:
    """Back from today, a page at a time, to the market's first day."""
    rows: List[dict] = []
    to = None
    while True:
        u = f"{UPBIT}/candles/days?market={market}&count={limit}" + (f"&to={to}" if to else "")
        page = json.loads(get(u))
        rows += page
        if len(page) < limit:
            break
        to = page[-1]["candle_date_time_utc"] + "Z"
        time.sleep(pause)
    return upbit_days(rows) if rows else pd.DataFrame(columns=["close", "krw"])


def download_upbit(get: Callable = _get) -> None:
    out = ROOT / "upbit"
    out.mkdir(parents=True, exist_ok=True)
    markets = [m["market"] for m in json.loads(get(f"{UPBIT}/market/all")) if m["market"].startswith("KRW-")]
    for i, m in enumerate(markets):
        p = out / f"{m[4:]}.parquet"
        if not p.exists():
            _put(upbit_history(m, get), p)
            time.sleep(0.15)
        if i % 50 == 0:
            print("upbit", i, "of", len(markets), flush=True)


def cm_assets(catalog: dict, metric: str) -> List[str]:
    for x in catalog["data"]:
        if x["metric"] == metric:
            for f in x["frequencies"]:
                if f["frequency"] == "1d":
                    return list(f["assets"])
    return []


def perp_name(asset: str) -> str:
    a = NAMES.get(asset, asset)
    return (a[:-4] if a.endswith("_eth") else a).upper() + "USDT"


def cm_series(asset: str, metrics: Iterable[str], get: Callable = _get, pause: float = 0.7) -> pd.DataFrame:
    url: Optional[str] = f"{CM}/timeseries/asset-metrics?assets={asset}&metrics={','.join(metrics)}&start_time={START}&frequency=1d&page_size=10000&ignore_unavailable_metrics=true"
    rows: List[dict] = []
    while url:
        r = json.loads(get(url))
        rows += r.get("data", [])
        url = r.get("next_page_url")
        time.sleep(pause)
    if not rows:
        return pd.DataFrame()
    d = pd.DataFrame(rows)
    d.index = pd.to_datetime(d["time"]).dt.tz_localize(None).dt.floor("D")
    d.index.name = None
    return d.drop(columns=["time", "asset"], errors="ignore").apply(pd.to_numeric, errors="coerce")


def download_cm(get: Callable = _get) -> None:
    out = ROOT / "coinmetrics"
    out.mkdir(parents=True, exist_ok=True)
    cat = json.loads(get(f"{CM}/catalog/asset-metrics?metrics=CapMVRVCur,AdrActCnt"))
    assets = sorted(set(cm_assets(cat, "CapMVRVCur")) | set(cm_assets(cat, "AdrActCnt")))
    for i, a in enumerate(assets):
        p = out / f"{perp_name(a)}__{a}.parquet"
        if not p.exists():
            d = cm_series(a, ("CapMVRVCur", "AdrActCnt"), get)
            if len(d):
                _put(d, p)
        if i % 25 == 0:
            print("coinmetrics", i, "of", len(assets), flush=True)


def tff_rows(rows: List[dict]) -> pd.DataFrame:
    d = pd.DataFrame(rows)
    out = pd.DataFrame({k: pd.to_numeric(d[k], errors="coerce") for k in ("open_interest_all", "asset_mgr_positions_long", "asset_mgr_positions_short", "lev_money_positions_long", "lev_money_positions_short")})
    out.index = pd.to_datetime(d["report_date_as_yyyy_mm_dd"]).dt.floor("D")
    out.index.name = None
    return out.sort_index()


def download_tff(get: Callable = _get) -> None:
    for coin, code in TFF_MARKETS.items():
        _put(tff_rows(json.loads(get(f"{TFF}?$limit=5000&cftc_contract_market_code={code}"))), ROOT / f"tff_{coin}.parquet")


def tga_rows(rows: List[dict]) -> pd.Series:
    """Millions of dollars at the day's close. The Treasury renamed the row in 2022 and reports it in either column since."""
    out = {}
    for r in rows:
        if r["account_type"] in ("Treasury General Account (TGA)", "Treasury General Account (TGA) Closing Balance", "Federal Reserve Account"):
            for k in ("close_today_bal", "open_today_bal"):
                v = r.get(k)
                if v not in (None, "null", ""):
                    out[pd.Timestamp(r["record_date"])] = float(v)
                    break
    return pd.Series(out, dtype=float).sort_index()


def download_liquidity(get: Callable = _get) -> None:
    rows: List[dict] = []
    page = 1
    while True:
        r = json.loads(get(f"{TGA}?filter=record_date:gte:{START}&page[size]=5000&page[number]={page}"))
        rows += r["data"]
        if page >= int(r["meta"]["total-pages"]):
            break
        page += 1
    _put(tga_rows(rows).to_frame("tga"), ROOT / "tga.parquet")
    ops: Dict[pd.Timestamp, float] = {}
    for y in range(int(START[:4]), pd.Timestamp.now().year + 1):
        for o in json.loads(get(f"{RRP}?startDate={y}-01-01&endDate={y}-12-31"))["repo"]["operations"]:
            d = pd.Timestamp(o["operationDate"])
            ops[d] = ops.get(d, 0.0) + float(o["totalAmtAccepted"]) / 1e6       # in millions, as the Treasury's
    _put(pd.Series(ops, dtype=float).sort_index().to_frame("rrp"), ROOT / "rrp.parquet")


def etf_rows(html: str) -> pd.Series:
    """The Total column by date, in millions of dollars. A bracket is an outflow and a dash no report."""
    out = {}
    strip = lambda s: re.sub(r"<[^>]+>", "", s).replace("&nbsp;", "").strip()
    head: Optional[int] = None
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", html, flags=re.S):
        cells = [strip(c) for c in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", row, flags=re.S)]
        if head is None and "Total" in cells:
            head = cells.index("Total")
            continue
        if head is None or len(cells) <= head or not re.fullmatch(r"\d{2} \w{3} 20\d\d", cells[0]):
            continue
        v = cells[head].replace(",", "")
        neg = v.startswith("(") or v.startswith("-") and len(v) > 1
        v = v.strip("()-")
        if v:
            out[pd.to_datetime(cells[0], format="%d %b %Y")] = -float(v) if neg else float(v)
    return pd.Series(out, dtype=float).sort_index()


def yahoo_closes(raw: bytes) -> pd.Series:
    r = json.loads(raw)["chart"]["result"][0]
    s = pd.Series(r["indicators"]["quote"][0]["close"], index=pd.to_datetime(r["timestamp"], unit="s").floor("D"), dtype=float).dropna()
    return s[~s.index.duplicated(keep="last")].sort_index()


def quarter_ends(first: int = 2021, last: int = 2026) -> List[pd.Timestamp]:
    """Binance's quarterlies settle on the last Friday of March, June, September and December."""
    out = []
    for y in range(first, last + 1):
        for m in (3, 6, 9, 12):
            end = pd.Timestamp(y, m, 1) + pd.offsets.MonthEnd(0)
            out.append(end - pd.Timedelta(days=(end.dayofweek - 4) % 7))
    return out


def quarterly_closes(coin: str, end: pd.Timestamp, get: Callable = _get) -> pd.Series:
    s = f"{coin}USDT_{end.strftime('%y%m%d')}"
    out = []
    for m in pd.period_range(end - pd.DateOffset(months=9), end, freq="M"):
        try:
            raw = get(QUARTERLY.format(s=s, m=str(m)))
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            continue
        z = zipfile.ZipFile(io.BytesIO(raw))
        text = z.read(z.namelist()[0])
        d = pd.read_csv(io.BytesIO(text), header=None if text[:1].isdigit() else 0, usecols=[0, 4])
        d.columns = ["t", "close"]
        d.index = pd.to_datetime(pd.to_numeric(d["t"]), unit="ms").dt.floor("D")
        out.append(d["close"].astype(float))
    if not out:
        return pd.Series(dtype=float)
    x = pd.concat(out).sort_index()
    return x[~x.index.duplicated(keep="last")]


def download_quarterly(get: Callable = _get) -> None:
    out = ROOT / "quarterly"
    out.mkdir(parents=True, exist_ok=True)
    for coin in ("BTC", "ETH"):
        for end in quarter_ends():
            p = out / f"{coin}_{end.date()}.parquet"
            if not p.exists():
                s = quarterly_closes(coin, end, get)
                if len(s):
                    _put(s.to_frame("close"), p)


def main() -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    steps = [("cftc", download_tff), ("liquidity", download_liquidity), ("quarterly", download_quarterly), ("coinmetrics", download_cm), ("upbit", download_upbit)]
    _put(etf_rows(_get(ETF).decode("utf-8", "replace")).to_frame("flow"), ROOT / "etf.parquet")
    _put(yahoo_closes(_get(YAHOO_KRW)).to_frame("krw"), ROOT / "krw.parquet")
    for name, f in steps:
        f()
        print(name, "done", flush=True)
    print("finished", flush=True)


if __name__ == "__main__":
    main()
