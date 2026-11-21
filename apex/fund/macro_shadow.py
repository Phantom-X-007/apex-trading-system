"""The macro pod in shadow. No capital. It failed cluster 33, so it earns its place forward or not at all.

Each run re-simulates from scratch: ETF closes pick the positions, and P&L comes from the real perps with their real funding and this
venue's costs. No stored state can drift, and a missed day is filled in later. ETF closes (about 20:00 UTC) decide; the perp's next
UTC day earns, so a position cannot see its own return.

Pre-registered before the first forward day:
  start        2026-11-05
  CANDIDATE    52+ weeks, t >= 2 on weekly returns, mean above zero
  FAILED       52+ weeks, mean at or below zero
A Sharpe of 0.62 reaches t = 2 only after about 10 years, so this is a high bar on purpose. CANDIDATE changes nothing by itself:
the book must also pass the gates, then the owner decides.
"""
from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Callable, Dict, Optional

import numpy as np
import pandas as pd

from ..perp_book import INVERTED, PROXY, holdings, market_snapshot, venue_from, _post, _side_bp

START = pd.Timestamp("2026-11-05")
MIN_WEEKS = 52
STATE = Path("state/fund/macro_shadow")
LIVE_ETF = Path("data/etf_live")
RUN_EVERY_H = 20
RETRY_ON_FAIL_H = 1.0             # retry sooner after a transient ETF download failure instead of waiting 20 h
ETF_TRIES = 3


US_CLOSE_DONE = (16, 15)          # New York time after which the day's ETF session is taken as closed (16:00 close, 15 minutes for the print)
ETF_LAG_BDAYS = 1                 # a ticker whose last close is this many business days behind the others' is lagging (noted)


def session_closed(day: pd.Timestamp, now: pd.Timestamp) -> bool:
    """Whether the US session dated `day` has closed by `now` (naive UTC)."""
    ny = pd.Timestamp(now).tz_localize("UTC").tz_convert("America/New_York")
    if pd.Timestamp(day).date() < ny.date():
        return True
    return pd.Timestamp(day).date() == ny.date() and (ny.hour, ny.minute) >= US_CLOSE_DONE


def refresh_etfs(out: Path = LIVE_ETF, base: Path = Path("data/etf"), etfs=None, download: Optional[Callable] = None,
                 now: Optional[pd.Timestamp] = None, info: Optional[dict] = None,
                 tries: int = ETF_TRIES, sleep: Callable[[float], None] = time.sleep) -> pd.Timestamp:
    """A separate copy with recent closes appended. The research data in data/etf stays fixed. Returns the last date every ticker has.
    Lane F, F-8 (2026-11-18): the copy is topped up from itself (the research file only seeds it), so a failed or empty download keeps the
    closes already stored instead of rewriting the copy as the research file alone; a ticker with no new rows, or whose last close lags the
    others', is named in info["etf_lag"]. A row for a session still trading (dated today in New York before 16:15) is not stored: its price
    so far is not a close. Files are written whole (fsutil.write_csv)."""
    from ..fsutil import write_csv
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    if download is None:
        import yfinance as yf
        dl = lambda t: yf.download(t, period="60d", interval="1d", auto_adjust=True, progress=False)
    else:
        dl = download
    out.mkdir(parents=True, exist_ok=True)
    ends, failed = {}, []
    n_tries = max(1, int(tries))
    for t in etfs or [e for e in PROXY if not e.endswith("USDT")]:
        live = out / f"{t}_D1.csv"
        old = None
        if live.exists():
            try:
                old = pd.read_csv(live, index_col=0, parse_dates=True)
            except Exception:                                  # a torn copy: start again from the research file
                old = None
        if old is None or not len(old):
            old = pd.read_csv(base / f"{t}_D1.csv", index_col=0, parse_dates=True)
        d = pd.DataFrame(columns=["open", "high", "low", "close", "volume"], index=pd.DatetimeIndex([], name="time"))
        last_err = ""
        for attempt in range(n_tries):
            if attempt:
                sleep(2.0 * attempt)
            try:
                raw = dl(t)
                if raw is None or not len(raw):
                    last_err = f"{t}: no rows"
                    continue
                raw = raw.copy()
                raw.columns = [c[0].lower() if isinstance(c, tuple) else c.lower() for c in raw.columns]
                raw = raw[["open", "high", "low", "close", "volume"]].dropna()
                raw.index = pd.to_datetime(raw.index)
                raw.index = raw.index.tz_localize(None) if raw.index.tz is not None else raw.index
                raw.index.name = "time"
                raw = raw[[session_closed(x, now) for x in raw.index]] if len(raw) else raw
                if len(raw):
                    d, last_err = raw, ""
                    break
                last_err = f"{t}: no rows"
            except Exception as e:                             # transient network/yfinance failure: retry up to n_tries
                last_err = f"{t}: {type(e).__name__}"
        if not len(d):
            failed.append(last_err or f"{t}: no rows")
        # yfinance adjusts history when a dividend lands, so splice on the last shared close instead of mixing levels
        shared = old.index.intersection(d.index)
        if len(shared):
            k = float(old.loc[shared[-1], "close"]) / float(d.loc[shared[-1], "close"])
            new = d[d.index > old.index[-1]].copy()
            new[["open", "high", "low", "close"]] *= k
            merged = pd.concat([old, new])
        else:
            merged = old
        write_csv(merged, live)
        ends[t] = merged.index[-1]
    newest = max(ends.values()) if ends else None
    lag = {t: str(e.date()) for t, e in ends.items() if newest is not None and len(pd.bdate_range(e, newest)) - 1 >= ETF_LAG_BDAYS}
    if info is not None:
        info["etf_lag"] = lag
        if failed:
            info["etf_failed"] = failed
    return min(ends.values()) if ends else None


def refresh_crypto(out: Path = LIVE_ETF, base: Path = Path("data"), now_ms: Optional[int] = None, post: Callable = _post) -> None:
    """BTC and ETH: the research files stop where they stop, so recent hours come from Hyperliquid's candles, spliced on price level."""
    now_ms = now_ms or int(time.time() * 1000)
    out.mkdir(parents=True, exist_ok=True)
    for sym, coin in (("BTCUSDT", "BTC"), ("ETHUSDT", "ETH")):
        old = pd.read_csv(base / f"{sym}_H1.csv", index_col=0, parse_dates=True)
        start = int(old.index[-1].timestamp() * 1000) + 1
        rows = post({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1h", "startTime": start, "endTime": now_ms}})
        bar_ms = 3_600_000
        rows = [r for r in rows if r["t"] + bar_ms <= now_ms]             # closed bars only
        new = pd.DataFrame({"open": [float(r["o"]) for r in rows], "high": [float(r["h"]) for r in rows], "low": [float(r["l"]) for r in rows],
                            "close": [float(r["c"]) for r in rows], "volume": [float(r["v"]) for r in rows]}, index=pd.to_datetime([r["t"] for r in rows], unit="ms"))
        new.index.name = old.index.name
        from ..fsutil import write_csv
        write_csv(pd.concat([old, new[old.columns.intersection(new.columns)]]), out / f"{sym}_H1.csv")     # whole or not at all (F-3)


def load_live_panel(etf_dir: Path = LIVE_ETF, through: Optional[pd.Timestamp] = None):
    """through (lane F, F-8): the last date every ETF has (refresh_etfs). Later rows are cut, so factors.load_panel's forward fill cannot
    serve a lagging ticker's old close as a current one."""
    from ..factors import load_panel
    P, cls = load_panel(etf_dir=str(etf_dir), crypto_dir=str(etf_dir))
    if through is not None:
        P = P[P.index <= pd.Timestamp(through)]
    keep = [c for c in PROXY if c in P.columns]
    return P[keep], cls[keep]


def perp_days(coin: str, now_ms: int, post: Callable = _post, pause: float = 0.2):
    """Closed UTC days of the perp, and the funding summed per day."""
    start = int(START.timestamp() * 1000) - 5 * 86_400_000
    d = post({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1d", "startTime": start, "endTime": now_ms}})
    time.sleep(pause)
    idx = pd.to_datetime([r["t"] for r in d], unit="ms")
    px = pd.Series([float(r["c"]) for r in d], index=idx, name=coin)
    today = pd.Timestamp(now_ms, unit="ms").floor("D")
    px = px[px.index < today]
    rows, t = [], start
    while t < now_ms:
        b = post({"type": "fundingHistory", "coin": coin, "startTime": t, "endTime": now_ms})
        time.sleep(pause)
        if not b:
            break
        rows += b
        if len(b) < 500:
            break
        t = b[-1]["time"] + 1
    f = pd.Series([float(r["fundingRate"]) for r in rows], index=pd.to_datetime([r["time"] for r in rows], unit="ms"), dtype=float)
    return px, (f.groupby(f.index.floor("D")).sum() if len(f) else f)


def score(H: pd.DataFrame, px: Dict[str, pd.Series], fund: Dict[str, pd.Series], side_bp: Dict[str, float], start: pd.Timestamp = START) -> pd.DataFrame:
    """Daily P&L per calendar day from `start`. H is in ETF terms (a long FXY is a short USD/JPY perp), so inverted markets flip here.
    A day with no fresh holding keeps the last one: weights do not change at weekends, but the perps still move and pay funding.
    These are the real contracts, so nothing is added for dividends: the price and funding already show what a holder gets."""
    days = pd.date_range(start, max([p.index.max() for p in px.values() if len(p)], default=start), freq="D")
    rows = {}
    H = H.reindex(H.index.union(days)).ffill().reindex(days).fillna(0.0)
    for etf in H.columns:
        p = px.get(etf)
        if p is None or not len(p):
            rows[etf] = pd.DataFrame({"gross": 0.0, "fund": 0.0, "cost": 0.0}, index=days)
            continue
        sign = -1.0 if etf in INVERTED else 1.0
        h = H[etf]                                               # held through each day, signed in ETF terms
        r = p.pct_change(fill_method=None).reindex(days).fillna(0.0)
        f = fund.get(etf, pd.Series(dtype=float)).reindex(days).fillna(0.0)
        rows[etf] = pd.DataFrame({"gross": h * sign * r, "fund": h * sign * f, "cost": h.diff().abs().fillna(h.abs()) * side_bp[etf] * 1e-4}, index=days)
    tot = sum(rows.values())
    tot["net"] = tot["gross"] - tot["fund"] - tot["cost"]
    tot["gross_exposure"] = H.abs().sum(axis=1)
    return tot


def verdict(daily: pd.Series) -> dict:
    wk = (1 + daily).resample("W-FRI").prod() - 1
    n = len(wk)
    t = float(wk.mean() / wk.std(ddof=1) * math.sqrt(n)) if n > 1 and wk.std(ddof=1) > 0 else 0.0
    v = "COLLECTING"
    if n >= MIN_WEEKS:
        v = "CANDIDATE" if t >= 2 and wk.mean() > 0 else ("FAILED" if wk.mean() <= 0 else "COLLECTING")
    return {"weeks": n, "t": round(t, 2), "total_return": round(float((1 + daily).prod() - 1), 5) if len(daily) else 0.0, "verdict": v}


def live_snapshot(state: Path, now: pd.Timestamp, fund: Dict[str, pd.Series], post: Callable = _post) -> tuple:
    """Lane F, F-12: the venue as it is, read once a UTC day and kept as state/fund/macro_shadow/venue/<day>.json, instead of the research
    snapshot taken once in data (fees by growth mode, half spreads from the impact prices, volume, open interest; carry from the last 30
    days' settled funding fetched for scoring). A day already read is reused. If the read fails, the latest stored day's snapshot is used,
    else the research one, and the note says which. Each stored day carries the snapshot's `taken` (store, venue_taken)."""
    folder = Path(state) / "venue"
    path = folder / f"{now.date()}.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8")), f"live, read {now.date()}"
    try:
        research = market_snapshot()
        books = {"xyz": post({"type": "metaAndAssetCtxs", "dex": "xyz"}), "": post({"type": "metaAndAssetCtxs"})}
        snap = {"taken": now.isoformat(timespec="seconds"), "source": "live", "markets": {}}
        for etf, coin in PROXY.items():
            meta, ctx = books["xyz" if coin.startswith("xyz:") else ""]
            i = next(k for k, m in enumerate(meta["universe"]) if m["name"] == coin)
            m, c = meta["universe"][i], ctx[i]
            lo, hi = [float(x) for x in c["impactPxs"]]
            mid = float(c["midPx"])
            f = fund.get(etf, pd.Series(dtype=float))
            f = f[f.index >= now.floor("D") - pd.Timedelta(days=30)]
            ann = float(f.mean() * 365) if len(f) else research["markets"][etf]["funding_ann"]
            snap["markets"][etf] = {"coin": coin, "growth": m.get("growthMode") == "enabled", "half_spread_bp": (hi - lo) / mid * 1e4 / 2,
                                    "funding_ann": ann, "funding_n": int(len(f)), "volume_usd": float(c["dayNtlVlm"]),
                                    "oi_usd": float(c["openInterest"]) * float(c["markPx"])}
        from ..fsutil import replace_retry
        folder.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(snap, indent=1), encoding="utf-8")
        replace_retry(tmp, path)
        return snap, f"live, read {now.date()}"
    except Exception as e:
        kept = sorted(folder.glob("*.json")) if folder.exists() else []
        if kept:
            return json.loads(kept[-1].read_text(encoding="utf-8")), f"live read failed ({type(e).__name__}): the {kept[-1].stem} snapshot"
        return market_snapshot(), f"live read failed ({type(e).__name__}): the research snapshot"


STOPPED_DAYS = 2                 # a market whose last price is more than this many days behind the newest market's has stopped (HL_EDGE 95)


def store(state: Path, fresh: pd.DataFrame, snap: dict, side: Dict[str, float], px: Dict[str, pd.Series], now: pd.Timestamp,
          info: Optional[dict] = None, through: Optional[pd.Timestamp] = None) -> pd.DataFrame:
    """HL_EDGE 95 (FOUNDRY audit 2026-11-18). Until then every run rewrote the whole daily.parquet from scratch with that run's venue snapshot, so
    a past day's cost could change after it was scored. Now only finished days are appended, through hl_shadow.save_daily: a day before today on
    which every market with a price has closed; a day already stored is never rewritten. Each appended day carries the venue snapshot it was
    scored with (column venue_taken), and the snapshot's costs are logged once to venue_used.jsonl. Days stored before 2026-11-18 stay as they
    were; this applies from the next scored day. A market more than STOPPED_DAYS behind the newest market's last price has stopped: it no
    longer holds the others' days back (score already books it 0 from its last price on), and it is named in info["stopped_markets"]."""
    from .hl_shadow import save_daily
    ends = {k: p.index.max() for k, p in px.items() if p is not None and len(p)}
    newest = max(ends.values()) if ends else None
    stopped = sorted(k for k, e in ends.items() if newest - e > pd.Timedelta(days=STOPPED_DAYS))
    live = [e for k, e in ends.items() if k not in stopped]
    last = min([now.floor("D") - pd.Timedelta(days=1)] + live)
    if through is not None:                                    # review of lane F: no day the ETF closes do not reach yet. A close on day T
        last = min(last, pd.Timestamp(through).normalize() + pd.offsets.BDay(1))   # sets what is held through the next business day
    if info is not None:
        info["stopped_markets"] = {k: str(ends[k].date()) for k in stopped}
    taken = str(snap.get("taken"))
    new = fresh[fresh.index <= last].assign(venue_taken=taken)
    path = Path(state) / "daily.parquet"
    before = pd.read_parquet(path).index.max() if path.exists() else None
    kept = save_daily(path, new)
    added = kept.index[kept.index > before] if before is not None and not pd.isna(before) else kept.index
    if len(added):
        with open(Path(state) / "venue_used.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"days": [str(added.min().date()), str(added.max().date())], "taken": taken,
                                 "side_bp": {k: round(float(v), 4) for k, v in side.items()},
                                 "funding_ann": {k: m.get("funding_ann") for k, m in snap.get("markets", {}).items()}}) + "\n")
    return kept


def due(state: Path = STATE, now: Optional[pd.Timestamp] = None) -> bool:
    p = state / "summary.json"
    if not p.exists():
        return True
    now = now or pd.Timestamp.now(tz="UTC").tz_localize(None)
    meta = json.loads(p.read_text(encoding="utf-8"))
    wait_h = RETRY_ON_FAIL_H if meta.get("etf_failed") else RUN_EVERY_H
    return (now - pd.Timestamp(meta["ran"])) >= pd.Timedelta(hours=wait_h)


def run(state: Path = STATE, now: Optional[pd.Timestamp] = None, post: Callable = _post, refresh: bool = True) -> dict:
    now = now or pd.Timestamp.now(tz="UTC").tz_localize(None)
    etf_info: dict = {}
    through = None
    if refresh:
        through = refresh_etfs(now=now, info=etf_info)
        refresh_crypto(now_ms=int(now.timestamp() * 1000), post=post)
    P, cls = load_live_panel(through=through)
    now_ms = int(now.timestamp() * 1000)
    px, fund = {}, {}
    for etf, coin in PROXY.items():
        px[etf], fund[etf] = perp_days(coin, now_ms, post)
    snap, venue_note = live_snapshot(state, now, fund, post)
    v = venue_from(snap)
    H = holdings(P, cls, v, etf_dir=str(LIVE_ETF), crypto_dir=str(LIVE_ETF))
    side = {e: _side_bp(e, snap["markets"][e], False) for e in PROXY}
    state.mkdir(parents=True, exist_ok=True)
    latest = H.iloc[-1]
    out = {"ran": now.isoformat(timespec="seconds"), "start": str(START.date()), "last_signal_day": str(H.index[-1].date()),
           "etfs_through": str(pd.Timestamp(through).date()) if through is not None else None, "venue": venue_note,
           **({"etf_lag": etf_info["etf_lag"]} if etf_info.get("etf_lag") else {}), **({"etf_failed": etf_info["etf_failed"]} if etf_info.get("etf_failed") else {}),
           "targets": {k: round(float(x), 4) for k, x in latest.items() if abs(x) > 1e-4}, "gross": round(float(latest.abs().sum()), 3)}
    if now >= START + pd.Timedelta(days=1):
        info: dict = {}
        d = store(state, score(H, px, fund, side), snap, side, px, now, info, through=through)
        if info.get("stopped_markets"):
            out["stopped_markets"] = info["stopped_markets"]          # last price date of each: scored 0 from then, not holding the record back
        out.update(verdict(d["net"]), fees_and_funding=round(float((d["fund"] + d["cost"]).sum()), 5), stored_days=int(len(d)),
                   stored_through=str(d.index[-1].date()) if len(d) else None)
    else:
        out.update(weeks=0, t=0.0, total_return=0.0, verdict="COLLECTING", note=f"forward scoring starts {START.date()}")
    tmp = state / "summary.tmp"
    tmp.write_text(json.dumps(out, indent=1), encoding="utf-8")
    tmp.replace(state / "summary.json")
    return out


if __name__ == "__main__":
    print(json.dumps(run(), indent=1))
