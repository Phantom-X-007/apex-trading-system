"""Hyperliquid's outcome markets (HIP-4): record them and score two forward tests. Rules are in docs/HL_EDGE.md section 17, committed before the first score.

python -m apex.hl_outcomes record       a snapshot every 10 minutes until stopped
python -m apex.hl_outcomes tick         one snapshot and one score
python -m apex.hl_outcomes trades       every trade on these markets, from the free feed, until stopped
python -m apex.hl_outcomes status       the score so far

Reads public data only. No orders, no keys. These markets keep no candle history, so nothing can be backtested and every result here is forward.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import lzma
import math
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests
from scipy.stats import norm

from . import http_keepalive as keepalive

API = "https://api.hyperliquid.xyz/info"
ROOT = Path("data/hl/outcomes")
STATE = Path("state/fund/hl_shadow/outcomes")
LIMITLESS = "https://api.limitless.exchange/markets/active?limit=25&page={p}"
PAUSE_S = 0.3                  # a book costs 2 of the 1,200 weight a minute this address has, and the recorder and runners share it
EVERY_S = 600
MAX_SPREAD, MIN_T_H, MAX_T_H, MIN_TOUCH_USD, MIN_EDGE = 0.08, 2.0, 168.0, 100.0, 0.05
VOL_DAYS = 45
MIN_SETTLED, MIN_T = 200, 2.0
BOOK_USD = 100.0               # paper size a trade, to read the score in dollars


def _read(body: dict) -> object:
    """One read on a kept-alive connection (http_keepalive), failing as urllib.request.urlopen did, so every handler here sees the same kinds
    of error: an error status or a connection fault as URLError, a timeout as TimeoutError, a body that is not JSON as ValueError."""
    try:
        r = keepalive.post(API, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, timeout=30)
        r.raise_for_status()
    except requests.Timeout as e:
        raise TimeoutError(str(e)) from e
    except requests.RequestException as e:
        raise urllib.error.URLError(e) from e
    return json.loads(r.content)


def post(body: dict, tries: int = 4) -> object:
    from . import ratelimit as rl
    for i in range(tries):
        rl.acquire(rl.info_weight(body), "research")
        try:
            ans = _read(body)
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if i == tries - 1:
                raise
            time.sleep(2 * (i + 1))
            continue
        if isinstance(ans, list):
            extra = rl.items_weight(body, len(ans))
            if extra:
                rl.charge(extra)
        return ans
    raise RuntimeError("unreachable")


def fields(description: str) -> Dict[str, str]:
    return dict(x.split(":", 1) for x in str(description).split("|") if ":" in x)


def contract(name: str, description: str) -> Optional[dict]:
    """A price contract's market, strike and expiry. Anything else, such as sports, returns None. A touch contract depends on the path, so a terminal model does not price it."""
    f = fields(description)
    try:
        if name == "template:binaryPrice":
            return {"perp": f["perp"], "K": float(f["threshold"]), "expiry": pd.to_datetime(f["time"], format="%Y%m%d-%H%M")}
        if name == "Recurring" and f.get("class") == "priceBinary":
            return {"perp": f["underlying"], "K": float(f["targetPrice"]), "expiry": pd.to_datetime(f["expiry"], format="%Y%m%d-%H%M")}
    except (KeyError, ValueError):
        return None
    return None


def touch(book: dict) -> dict:
    """Best prices and what is there, in dollars. The Yes coin's book: No shares the same book at one less."""
    bids, asks = book["levels"]
    b, a = bids[0] if bids else None, asks[0] if asks else None
    return {"bid": float(b["px"]) if b else np.nan, "ask": float(a["px"]) if a else np.nan,
            "bid_usd": float(b["px"]) * float(b["sz"]) if b else 0.0, "ask_usd": float(a["px"]) * float(a["sz"]) if a else 0.0}


def all_mids(meta: dict, fetch: Callable = post) -> Dict[str, str]:
    """The default feed leaves out builder markets, so each dex a contract uses is asked for too."""
    mids = dict(fetch({"type": "allMids"}))
    dexes = {c["perp"].split(":")[0] for c in (contract(o["name"], o["description"]) for o in meta["outcomes"]) if c and ":" in c["perp"]}
    for dex in sorted(dexes):
        mids.update(fetch({"type": "allMids", "dex": dex}))
    return mids


def snapshot(now: pd.Timestamp, fetch: Callable = post, root: Path = ROOT, pause: float = PAUSE_S) -> pd.DataFrame:
    """Every outcome with a book, by its Yes coin, with the perp's price at that moment. A fallback has no book and is left out."""
    meta = fetch({"type": "outcomeMeta"})
    mids = all_mids(meta, fetch)
    fallback = {q.get("fallbackOutcome") for q in meta["questions"]}
    rows = []
    for o in meta["outcomes"]:
        if o["outcome"] in fallback:
            continue
        try:
            t = touch(fetch({"type": "l2Book", "coin": f"#{o['outcome'] * 10}"}))
        except (urllib.error.URLError, TimeoutError, ConnectionError, KeyError, ValueError, TypeError):
            continue
        c = contract(o["name"], o["description"]) or {}
        px = mids.get(c.get("perp", ""))
        rows.append({"ts": now, "outcome": o["outcome"], "name": o["name"], "description": o["description"], **t, "perp": c.get("perp"), "K": c.get("K"), "expiry": c.get("expiry"), "px": float(px) if px is not None else np.nan})
        if pause:
            time.sleep(pause)
    d = pd.DataFrame(rows)
    if len(d):
        d["expiry"] = pd.to_datetime(d["expiry"])
        append(Path(root) / f"{now.date()}.parquet", d)
    append_questions(now, meta["questions"], d, root)
    return d


LOCK_WAIT_S = 120.0            # a holder reads, adds to and rewrites one file, a second or two; this long means something is wrong

if os.name == "nt":
    import msvcrt

    def _try_lock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def locked(path: Path, wait: float = LOCK_WAIT_S):
    """One writer at a time for path, across processes: the 10-minute recorder and the hourly tick both read, add to and replace the same
    files, and two at once lost one side's rows. The lock is the operating system's on the first byte of <name>.lock, held only for the
    read, add and replace. A process that is killed holding it loses it with its handles, so no stale lock is left to clear."""
    lock = Path(path).with_name(Path(path).name + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        stop = time.monotonic() + wait
        while True:
            try:
                _try_lock(fd)
                break
            except OSError:
                if time.monotonic() > stop:
                    raise TimeoutError(f"{lock} was held for over {wait:.0f} s")
                time.sleep(0.02)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def _replace(tmp: Path, path: Path, tries: int = 100) -> None:
    """Windows refuses to replace a file another process has open, as a scorer reading the day's file may for a moment."""
    for i in range(tries):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(0.05)


def append(path: Path, d: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with locked(path):
        if path.exists():
            d = pd.concat([pd.read_parquet(path), d], ignore_index=True)
        tmp = path.with_suffix(".tmp")
        d.to_parquet(tmp)
        _replace(tmp, path)


def question_gaps(questions: List[dict], books: pd.DataFrame) -> pd.DataFrame:
    """Exactly one outcome of a question settles Yes, so No on all its named outcomes can pay no less than the count less one. Selling every Yes at the bid for more than 1 in all is locked profit, for the smallest size on the touch."""
    y = books.drop_duplicates("outcome").set_index("outcome")
    rows = []
    for q in questions:
        ids = [i for i in q["namedOutcomes"] if i not in q.get("settledNamedOutcomes", [])]
        if len(ids) < 2 or any(i not in y.index for i in ids):
            continue
        bids, usd = y.loc[ids, "bid"], y.loc[ids, "bid_usd"]
        if bids.isna().any():
            continue
        rows.append({"question": q["question"], "n": len(ids), "sum_bids": float(bids.sum()), "edge": float(bids.sum() - 1.0), "size_usd": float(usd.min())})
    return pd.DataFrame(rows, columns=["question", "n", "sum_bids", "edge", "size_usd"])


def append_questions(now: pd.Timestamp, questions: List[dict], books: pd.DataFrame, root: Path) -> None:
    if not len(books):
        return
    g = question_gaps(questions, books)
    if len(g):
        g.insert(0, "ts", now)
        append(Path(root) / "questions" / f"{now.date()}.parquet", g)


def session(hours: pd.DatetimeIndex) -> np.ndarray:
    """True from Friday 21:00 to Sunday 22:00 UTC, about when US markets are shut. Volatility in those hours is far lower for what they underlie."""
    d, h = np.asarray(hours.dayofweek), np.asarray(hours.hour)
    return (d == 5) | ((d == 4) & (h >= 21)) | ((d == 6) & (h < 22))


def bucket_variance(close: pd.Series) -> Tuple[float, float]:
    """Hourly variance, shut hours and open hours kept apart, for each hour's own session."""
    r = np.log(close).diff().dropna()
    shut = session(r.index)
    return float(r[shut].var()) if shut.sum() > 10 else float(r.var()), float(r[~shut].var()) if (~shut).sum() > 10 else float(r.var())


def expected_variance(now: pd.Timestamp, expiry: pd.Timestamp, shut_var: float, open_var: float) -> float:
    """Each whole or part hour to expiry at its own session's variance."""
    hours = pd.date_range(now.floor("h"), expiry, freq="h")
    if len(hours) < 2:
        return 0.0
    part = np.diff(np.clip(np.array([t.value for t in hours]), now.value, expiry.value)) / 3.6e12
    return float(np.sum(part * np.where(session(hours[:-1]), shut_var, open_var)))


def fair_yes(px: float, K: float, var: float) -> float:
    """The chance of finishing above K, with no drift. No volatility means the current side wins."""
    if var <= 0:
        return float(px > K)
    sd = math.sqrt(var)
    return float(norm.cdf(math.log(px / K) / sd - sd / 2))


def candidates(d: pd.DataFrame, now: pd.Timestamp, variances: Dict[str, Tuple[float, float]]) -> pd.DataFrame:
    """Price contracts on a real two-sided market, 2 hours to a week out, with the model at least 5 cents beyond the price to trade at."""
    rows = []
    for _, r in d[d["perp"].notna()].iterrows():
        v = variances.get(r["perp"])
        if v is None or np.isnan(r["px"]) or np.isnan(r["bid"]) or np.isnan(r["ask"]):
            continue
        T = (r["expiry"] - now) / pd.Timedelta(hours=1)
        if r["ask"] - r["bid"] > MAX_SPREAD or not (MIN_T_H <= T <= MAX_T_H):
            continue
        fair = fair_yes(r["px"], r["K"], expected_variance(now, r["expiry"], *v))
        if fair - r["ask"] >= MIN_EDGE and r["ask_usd"] >= MIN_TOUCH_USD:
            rows.append({"outcome": r["outcome"], "perp": r["perp"], "K": r["K"], "expiry": r["expiry"], "side": "yes", "cost": float(r["ask"]), "fair": fair, "px": r["px"], "ts": now})
        elif r["bid"] - fair >= MIN_EDGE and r["bid_usd"] >= MIN_TOUCH_USD:
            rows.append({"outcome": r["outcome"], "perp": r["perp"], "K": r["K"], "expiry": r["expiry"], "side": "no", "cost": float(1 - r["bid"]), "fair": 1 - fair, "px": r["px"], "ts": now})
    return pd.DataFrame(rows)


def enter(c: pd.DataFrame, trades: pd.DataFrame) -> pd.DataFrame:
    """One trade an outcome, the first time it qualifies. A later sighting of the same mispricing is not more evidence."""
    if not len(c):
        return trades
    new = c[~c["outcome"].isin(trades["outcome"])] if len(trades) else c
    return pd.concat([trades, new], ignore_index=True) if len(trades) else new.reset_index(drop=True)


def settle(trades: pd.DataFrame, now: pd.Timestamp, price_at: Callable[[str, pd.Timestamp], Optional[float]]) -> pd.DataFrame:
    """A price contract is paid by whether the perp finished above K. The contract's own source can differ a little from this hourly price, and the ones closest to K may be scored wrongly either way."""
    t = trades.copy()
    for col in ("settle_px", "payoff"):
        if col not in t:
            t[col] = np.nan
    for i, r in t[t["payoff"].isna() & (t["expiry"] <= now)].iterrows():
        p = price_at(r["perp"], r["expiry"])
        if p is None:
            continue
        won = (p > r["K"]) if r["side"] == "yes" else (p <= r["K"])
        t.loc[i, ["settle_px", "payoff"]] = [p, 1.0 if won else 0.0]
    return t


def verdict(trades: pd.DataFrame) -> dict:
    s = trades[trades["payoff"].notna()] if len(trades) and "payoff" in trades else pd.DataFrame()
    if not len(s):
        return {"settled": 0, "open": int(len(trades)), "verdict": "COLLECTING"}
    gain = s["payoff"] - s["cost"]
    mean, sd = float(gain.mean()), float(gain.std())
    t = mean / (sd / math.sqrt(len(gain))) if len(gain) > 1 and sd > 0 else 0.0
    v = "COLLECTING" if len(s) < MIN_SETTLED else ("CANDIDATE" if mean > 0 and t >= MIN_T else "FAILED")
    return {"settled": int(len(s)), "open": int(len(trades) - len(s)), "mean_per_contract": round(mean, 4), "t": round(t, 2), "win_rate": round(float(s["payoff"].mean()), 3), "mean_cost": round(float(s["cost"].mean()), 3), "usd_at_100": round(float((BOOK_USD * gain / s["cost"]).sum()), 2), "verdict": v}


def question_score(root: Path = ROOT) -> dict:
    """What locked profit has been there, per snapshot. Counted once per question and day at its best, as the same gap seen twice can only be taken once."""
    fs = sorted((Path(root) / "questions").glob("*.parquet"))
    if not fs:
        return {"days": 0, "verdict": "COLLECTING"}
    g = pd.concat([pd.read_parquet(f) for f in fs], ignore_index=True)
    g = g[g["edge"] > 0]
    days = len(fs)
    if not len(g):
        return {"days": days, "gaps": 0, "usd_a_day": 0.0, "verdict": "COLLECTING"}
    g["usd"] = g["edge"] * g["size_usd"]
    best = g.groupby([g["ts"].dt.date, "question"])["usd"].max()
    return {"days": days, "gaps": int(len(best)), "usd_a_day": round(float(best.sum()) / days, 2), "median_edge": round(float(g["edge"].median()), 5), "median_size": round(float(g["size_usd"].median()), 2), "verdict": "COLLECTING"}


WS_URL = "wss://api.hyperliquid.xyz/ws"
REFRESH_S = 1800
MIN_MAKER_TRADES, MIN_MAKER_OUTCOMES, MIN_MAKER_T = 500, 30, 2.0
SETTLED_HIGH, SETTLED_LOW = 0.9, 0.1


def trade_row(t: dict) -> dict:
    """One print, stated as Yes. A coin ending in 1 is the No side of the same book, so a taker buying it at p sold Yes at 1 - p."""
    coin = str(t["coin"])
    n = int(coin[1:])
    px, buy = float(t["px"]), t["side"] == "B"
    if n % 10 == 1:
        px, buy = 1 - px, not buy
    users = t.get("users") or [None, None]
    return {"outcome": n // 10, "px": px, "sz": float(t["sz"]), "taker_buys": buy, "time": int(t["time"]), "tid": t.get("tid"), "buyer": users[0], "seller": users[1]}


def outcome_class(name: str) -> str:
    n = str(name)
    if n in ("template:binaryPrice", "Recurring"):
        return "price"
    if n == "template:priceTouch":
        return "touch"
    if n.startswith("template:sports"):
        return "sports"
    return "other"


def results(snapshots: pd.DataFrame) -> pd.DataFrame:
    """What settled, from the books. An outcome gone from the latest snapshot whose last mid had reached 0.9 or 0.1 is read as Yes or No. One that vanished in between stays unknown and is not scored. This is a stand-in for the venue's own settlement record, and it leaves out contracts that jump late."""
    latest = snapshots["ts"].max()
    s = snapshots.sort_values("ts").groupby("outcome").tail(1).copy()
    s = s[s["ts"] < latest]
    mid = (s["bid"] + s["ask"]) / 2
    s["payoff"] = np.where(mid >= SETTLED_HIGH, 1.0, np.where(mid <= SETTLED_LOW, 0.0, np.nan))
    return s.dropna(subset=["payoff"])[["outcome", "name", "payoff"]]


def maker_score(trades: pd.DataFrame, res: pd.DataFrame) -> dict:
    """What the resting side made, in cents per contract and per dollar traded, as an upper limit on what a new maker would make: it does not know its place in the queue, and it is not hedged."""
    if not len(trades) or not len(res):
        return {"trades": 0, "outcomes": 0, "verdict": "COLLECTING"}
    t = trades.drop_duplicates("tid").merge(res, on="outcome")
    if not len(t):
        return {"trades": 0, "outcomes": 0, "verdict": "COLLECTING"}
    t["gain"] = np.where(t["taker_buys"], t["px"] - t["payoff"], t["payoff"] - t["px"]) * t["sz"]
    t["usd"] = t["px"] * t["sz"]
    t["cls"] = t["name"].map(outcome_class)
    by = t.groupby("outcome")[["gain", "usd"]].sum()
    per = by["gain"] / by["usd"].where(by["usd"] > 0)
    sd = float(per.std())
    tt = float(per.mean() / (sd / math.sqrt(len(per)))) if len(per) > 1 and sd > 0 else 0.0
    rate = float(by["gain"].sum() / by["usd"].sum()) if by["usd"].sum() > 0 else 0.0
    v = "COLLECTING" if len(t) < MIN_MAKER_TRADES or len(per) < MIN_MAKER_OUTCOMES else ("CANDIDATE" if rate > 0 and tt >= MIN_MAKER_T else "FAILED")
    classes = {c: {"trades": int(len(g)), "outcomes": int(g["outcome"].nunique()), "usd": round(float(g["usd"].sum()), 2), "maker_gain_per_usd": round(float(g["gain"].sum() / g["usd"].sum()), 4) if g["usd"].sum() > 0 else 0.0} for c, g in t.groupby("cls")}
    return {"trades": int(len(t)), "outcomes": int(len(per)), "usd": round(float(by["usd"].sum()), 2), "maker_gain_per_usd": round(rate, 4), "t": round(tt, 2), "by_class": classes, "verdict": v}


def load_trades(root: Path = ROOT, unique: bool = False) -> pd.DataFrame:
    """unique: a line written twice, word for word, is read once, at its first place. The feed's reconnects and overlapping streams write
    the same print more than once; maker_score keeps a trade id's first row, which this leaves where it was, so its score is the same."""
    if unique:
        lines: Dict[str, None] = {}
        for f in trade_files(root):
            with _open_text(f) as h:
                for x in h:
                    x = x.strip()
                    if x:
                        lines.setdefault(x, None)
        return pd.DataFrame(_parse(list(lines)) if lines else [])
    rows = []
    for f in trade_files(root):
        with _open_text(f) as h:
            rows += _parse([x for x in h if x.strip()])
    return pd.DataFrame(rows)


def trade_files(root: Path = ROOT) -> List[Path]:
    """One file a day, in day order: <day>.jsonl as the feed writes it, or <day>.jsonl.xz once apex.compact has packed a closed day.
    While both exist, mid-compaction, the .jsonl is the one read, so a day is never counted twice."""
    days: Dict[str, Path] = {}
    for f in (Path(root) / "trades").glob("*.jsonl.xz"):
        days[f.name[:-len(".jsonl.xz")]] = f
    for f in (Path(root) / "trades").glob("*.jsonl"):
        days[f.name[:-len(".jsonl")]] = f
    return [days[d] for d in sorted(days)]


def _open_text(f: Path):
    """The same text either way: universal newlines turn the feed's \\r\\n into \\n for both, as open() did."""
    return lzma.open(f, "rt", encoding="utf-8") if f.name.endswith(".xz") else open(f, encoding="utf-8")


def _parse(lines: List[str]) -> List[dict]:
    """The feed appends while the scorer reads, so the last line can be half written, and a feed killed mid-line leaves one behind. Such a
    line is not a trade and is skipped; when every line is whole, which is the usual case, this is one json.loads as before."""
    try:
        return json.loads("[" + ",".join(lines) + "]")
    except ValueError:
        out = []
        for x in lines:
            try:
                out.append(json.loads(x))
            except ValueError:
                continue
        return out


def load_snapshots(root: Path = ROOT) -> pd.DataFrame:
    fs = sorted(Path(root).glob("2*.parquet"))
    return pd.concat([pd.read_parquet(f, columns=["ts", "outcome", "name", "bid", "ask"]) for f in fs], ignore_index=True) if fs else pd.DataFrame()


async def _stream(root: Path, seconds: float = REFRESH_S) -> int:
    import websockets
    meta = post({"type": "outcomeMeta"})
    fallback = {q.get("fallbackOutcome") for q in meta["questions"]}
    coins = [f"#{o['outcome'] * 10 + i}" for o in meta["outcomes"] if o["outcome"] not in fallback for i in (0, 1)]
    out = Path(root) / "trades"
    out.mkdir(parents=True, exist_ok=True)
    n, stop = 0, time.time() + seconds
    async with websockets.connect(WS_URL, ping_interval=20, max_size=2 ** 24) as ws:
        for c in coins:
            await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "trades", "coin": c}}))
            await asyncio.sleep(0.02)
        while time.time() < stop:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=60)
            except asyncio.TimeoutError:
                continue
            m = json.loads(raw)
            if m.get("channel") != "trades":
                continue
            batch = "".join(json.dumps(trade_row(t)) + "\n" for t in m["data"])
            with open(out / f"{pd.Timestamp.now(tz='UTC').date()}.jsonl", "a", encoding="utf-8") as f:
                f.write(batch)                             # one write: a reader sees at most one part-written line, which load_trades skips
            n += len(m["data"])
    return n


def stream_trades(root: Path = ROOT) -> None:
    """A new connection every half hour picks up markets listed since. Duplicates from a reconnect are removed by trade id when scored."""
    while True:
        try:
            print(pd.Timestamp.now(tz="UTC").isoformat(timespec="seconds"), "trades", asyncio.run(_stream(root)), flush=True)
        except Exception as e:                             # a dropped feed must not end the record
            print("reconnecting", type(e).__name__, str(e)[:160], flush=True)
            time.sleep(10)


def candle_variances(perps: List[str], now: pd.Timestamp, fetch: Callable = post, pause: float = PAUSE_S) -> Dict[str, Tuple[float, float]]:
    out = {}
    end = int(now.timestamp() * 1000)
    for p in perps:
        try:
            k = fetch({"type": "candleSnapshot", "req": {"coin": p, "interval": "1h", "startTime": end - VOL_DAYS * 86_400_000, "endTime": end}})
            c = pd.Series({pd.Timestamp(x["t"], unit="ms"): float(x["c"]) for x in k})
            c = c[c.index + pd.Timedelta(hours=1) <= now]      # the bar still forming is not used
            if len(c) > 48:
                out[p] = bucket_variance(c)
        except (urllib.error.URLError, TimeoutError, ConnectionError, KeyError, ValueError):
            continue
        if pause:
            time.sleep(pause)
    return out


def candle_price(fetch: Callable = post) -> Callable[[str, pd.Timestamp], Optional[float]]:
    def at(perp: str, t: pd.Timestamp) -> Optional[float]:
        a = int(t.floor("h").timestamp() * 1000)
        k = fetch({"type": "candleSnapshot", "req": {"coin": perp, "interval": "1h", "startTime": a - 3_600_000, "endTime": a + 3_600_000}})
        if not k:
            return None
        hit = [x for x in k if int(x["t"]) == a]
        return float(hit[0]["o"]) if hit else None     # the open of the hour at expiry
    return at


def score(d: pd.DataFrame, now: pd.Timestamp, state: Path = STATE, root: Path = ROOT, fetch: Callable = post) -> dict:
    state = Path(state)
    state.mkdir(parents=True, exist_ok=True)
    p = state / "outcome_fair.parquet"
    trades = pd.read_parquet(p) if p.exists() else pd.DataFrame()
    perps = sorted(d["perp"].dropna().unique()) if len(d) else []
    c = candidates(d, now, candle_variances(perps, now, fetch)) if len(perps) else pd.DataFrame()
    price = _once(candle_price(fetch))
    if len(trades) or len(c):
        settle(enter(c, trades), now, price)               # the venue reads, outside the lock; the answers are kept for the pass below
    with locked(p):                                        # the other process may have entered or settled since the read above
        trades = pd.read_parquet(p) if p.exists() else pd.DataFrame()
        trades = settle(enter(c, trades), now, price) if len(trades) or len(c) else trades
        if len(trades):
            tmp = p.with_suffix(".tmp")
            trades.to_parquet(tmp)
            _replace(tmp, p)
    out = {"ran": now.isoformat(timespec="seconds"), "books": int(len(d)), "outcome_fair": verdict(trades), "question_arb": question_score(root), "maker": maker_score(load_trades(root, unique=True), results(load_snapshots(root)))}
    with locked(state / "summary.json"):
        tmp = state / "summary.tmp"
        tmp.write_text(json.dumps(out, indent=1), encoding="utf-8")
        _replace(tmp, state / "summary.json")
    return out


def _once(price_at: Callable[[str, pd.Timestamp], Optional[float]]) -> Callable[[str, pd.Timestamp], Optional[float]]:
    """Each contract's settling price read from the venue once, so the pass under the lock costs no venue time."""
    seen: Dict[Tuple[str, pd.Timestamp], Optional[float]] = {}

    def at(perp: str, t: pd.Timestamp) -> Optional[float]:
        if (perp, t) not in seen:
            seen[(perp, t)] = price_at(perp, t)
        return seen[(perp, t)]
    return at


def tick(now: Optional[pd.Timestamp] = None, state: Path = STATE, root: Path = ROOT, fetch: Callable = post) -> dict:
    now = now or pd.Timestamp.now(tz="UTC").tz_localize(None)
    return score(snapshot(now, fetch, root), now, state, root, fetch)


def record() -> None:
    while True:
        t0 = time.time()
        try:
            print(json.dumps(tick()), flush=True)
        except Exception as e:                             # a venue fault must not end the record
            print("failed", type(e).__name__, str(e)[:160], flush=True)
        time.sleep(max(30.0, EVERY_S - (time.time() - t0)))


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("cmd", choices=["record", "tick", "trades", "status"])
    x = a.parse_args()
    if x.cmd in ("record", "trades"):                     # one copy of each feed, whichever session started it
        from . import singleton
        lock = singleton.hold_or_exit("hl_outcomes_" + x.cmd)
    if x.cmd == "record":
        record()
    elif x.cmd == "trades":
        stream_trades()
    elif x.cmd == "tick":
        print(json.dumps(tick(), indent=1))
    else:
        print((STATE / "summary.json").read_text(encoding="utf-8"))
