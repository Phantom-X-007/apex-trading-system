"""Dates and stock history for the event tests: python -m apex.data.events fomc|stocks|vix|earnings|all

The Fed's scheduled decision dates from its own calendar pages, daily closes for the stocks on xyz and the VIX from Yahoo, and Nasdaq's earnings calendar.
Public pages only. A name's Yahoo prices are kept only if they match its xyz perp, as a check that one ticker is one company.
"""
from __future__ import annotations

import argparse
import json
import re
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Dict, List, Optional

import numpy as np
import pandas as pd

from .cross import _put

ROOT = Path("data/events")
FED = "https://www.federalreserve.gov/monetarypolicy"
NASDAQ = "https://api.nasdaq.com/api/calendar/earnings?date={d}"
HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json, text/plain, */*"}
EARN_START = "2016-01-01"
SAME_COMPANY_GAP = 0.05
MONTHS = {m: i + 1 for i, m in enumerate(("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"))}
SKIP = ("unscheduled", "cancelled", "notation")      # what was not a scheduled decision


def _month(names: List[str]) -> Optional[int]:
    """The last month named, in full or short, as in 'Jan/Feb': a meeting ends in its last month."""
    found = [MONTHS[n[:3]] for n in names if n[:3] in MONTHS]
    return found[-1] if found else None


def _fetch(url: str, timeout: float = 40.0, tries: int = 4) -> str:
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if i == tries - 1:
                raise
            time.sleep(2 ** i)
    raise RuntimeError(url)


def parse_historical(html: str, year: int) -> List[pd.Timestamp]:
    """Meetings only. A conference call is not a scheduled decision, and the drift was documented on scheduled ones."""
    out = []
    for head in re.findall(r"<h5[^>]*>(.*?)</h5>", html):
        if "Meeting" not in head or any(w in head.lower() for w in SKIP):
            continue
        month = _month(re.findall(r"[A-Z][a-z]+", head.split("Meeting")[0]))
        days = re.findall(r"\d+", head.split("Meeting")[0])
        if month and days:
            out.append(pd.Timestamp(year=year, month=month, day=int(days[-1])))
    return out


def parse_calendar(html: str) -> List[pd.Timestamp]:
    out = []
    for part in re.split(r"(?=\d{4} FOMC Meetings)", html)[1:]:
        year = int(part[:4])
        for month, day in re.findall(r'fomc-meeting__month[^>]*>\s*<strong>([^<]+)</strong>\s*</div>\s*<div[^>]*fomc-meeting__date[^>]*>\s*([^<]+?)\s*</div>', part):
            if any(w in day.lower() for w in SKIP):
                continue
            m = _month(re.findall(r"[A-Z][a-z]+", month))
            nums = re.findall(r"\d+", day)
            if m and nums:
                out.append(pd.Timestamp(year=year, month=m, day=int(nums[-1])))
    return out


def fomc_dates(get: Callable[[str], str] = _fetch, first: int = 2007, last_historical: int = 2020) -> pd.DatetimeIndex:
    days = set(parse_calendar(get(f"{FED}/fomccalendars.htm")))
    for y in range(first, last_historical + 1):
        days |= set(parse_historical(get(f"{FED}/fomchistorical{y}.htm"), y))
    return pd.DatetimeIndex(sorted(days))


def download_fomc(root: Path = ROOT) -> None:
    d = fomc_dates()
    _put(pd.DataFrame({"decision": 1}, index=d), Path(root) / "fomc.parquet")
    print("FOMC", len(d), d[0].date(), d[-1].date(), "per year", pd.Series(1, index=d).groupby(d.year).sum().to_dict(), flush=True)


def xyz_tickers(universe: str = "data/hl/xyz/universe.json") -> List[str]:
    from ..hl_angles import NOT_STOCKS
    names = [u["name"].split(":")[1] for u in json.loads(Path(universe).read_text(encoding="utf-8"))["xyz"]]
    return [n for n in names if n not in NOT_STOCKS]


def same_company(yahoo: pd.Series, perp: pd.Series, limit: float = SAME_COMPANY_GAP) -> bool:
    j = pd.concat([yahoo, perp], axis=1).dropna()
    return len(j) >= 5 and float(np.log(j.iloc[:, 0] / j.iloc[:, 1]).abs().tail(60).median()) < limit


def download_stocks(root: Path = ROOT, xyz: Path = Path("data/hl/xyz/d1")) -> None:
    import yfinance as yf
    kept, dropped = [], []
    for n in xyz_tickers():
        try:
            d = yf.download(n, start="2007-01-01", interval="1d", auto_adjust=False, progress=False, threads=False)
        except Exception as e:                             # a name Yahoo has no record of is simply not used
            dropped.append(f"{n}:{type(e).__name__}")
            continue
        if d is None or not len(d):
            dropped.append(n)
            continue
        d.columns = [c[0] if isinstance(c, tuple) else c for c in d.columns]
        d.index = pd.DatetimeIndex(d.index).tz_localize(None)
        perp = xyz / f"xyz_{n}.parquet"
        if perp.exists() and same_company(d["Close"], pd.read_parquet(perp)["c"]):
            _put(pd.DataFrame({"close": d["Adj Close"], "raw": d["Close"], "open": d["Open"], "usd": d["Close"] * d["Volume"]}).dropna(subset=["close"]), Path(root) / "stocks" / f"{n}.parquet")
            kept.append(n)
        else:
            dropped.append(n)
    print(len(kept), "stocks kept", kept, flush=True)
    print(len(dropped), "dropped", dropped, flush=True)


def download_vix(root: Path = ROOT) -> None:
    import yfinance as yf
    out = {}
    for t, name in (("^VIX", "vix"), ("^VIX3M", "vix3m")):
        d = yf.download(t, start="2006-01-01", auto_adjust=False, progress=False, threads=False)
        d.columns = [c[0] if isinstance(c, tuple) else c for c in d.columns]
        out[name] = d["Close"]
    v = pd.DataFrame(out)
    v.index = pd.DatetimeIndex(v.index).tz_localize(None)
    _put(v, Path(root) / "vix.parquet")
    print("VIX", v.dropna().index[0].date(), v.index[-1].date(), flush=True)


def _num(x: Optional[str]) -> float:
    try:
        return float(str(x).replace("$", "").replace(",", "").replace("(", "-").replace(")", ""))
    except ValueError:
        return float("nan")


def earnings_day(day: pd.Timestamp, get: Callable[[str], str] = _fetch) -> pd.DataFrame:
    rows = (json.loads(get(NASDAQ.format(d=day.date()))).get("data") or {}).get("rows") or []
    return pd.DataFrame([{"date": day, "symbol": r.get("symbol"), "surprise": _num(r.get("surprise")), "eps": _num(r.get("eps")), "forecast": _num(r.get("epsForecast")), "time": r.get("time"), "ests": _num(r.get("noOfEsts"))} for r in rows])


def download_earnings(root: Path = ROOT, start: str = EARN_START, end: Optional[str] = None, workers: int = 2, pause: float = 0.5) -> None:
    """Saved month by month, so a stop loses at most a month and a restart carries on."""
    end = end or str(pd.Timestamp.now().date())
    keep = set(xyz_tickers())
    out = Path(root) / "earnings"
    for month in pd.period_range(start, end, freq="M"):
        p = out / f"{month}.parquet"
        if p.exists() and month < pd.Timestamp(end).to_period("M") - 1:
            continue
        days = pd.bdate_range(month.start_time, min(month.end_time, pd.Timestamp(end)))

        def one(day):
            time.sleep(pause)
            try:
                return earnings_day(day)
            except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError) as e:
                print("skip", day.date(), type(e).__name__, flush=True)
                return pd.DataFrame()

        with ThreadPoolExecutor(workers) as ex:
            parts = [x for x in ex.map(one, days) if len(x)]
        d = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=["date", "symbol", "surprise", "eps", "forecast", "time", "ests"])
        _put(d[d["symbol"].isin(keep)].reset_index(drop=True), p)
        print(month, len(d), flush=True)
    print("earnings done", flush=True)


def load_earnings(root: Path = ROOT) -> pd.DataFrame:
    return pd.concat([pd.read_parquet(p) for p in sorted((Path(root) / "earnings").glob("*.parquet"))], ignore_index=True).sort_values("date").reset_index(drop=True)


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("what", choices=["fomc", "stocks", "vix", "earnings", "all"])
    x = a.parse_args()
    for name, fn in (("fomc", download_fomc), ("vix", download_vix), ("stocks", download_stocks), ("earnings", download_earnings)):
        if x.what in (name, "all"):
            fn()
