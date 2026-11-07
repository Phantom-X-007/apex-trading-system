"""Hyperliquid's outcome markets (HIP-4): record them and score two forward tests. Rules are in docs/HL_EDGE.md section 17, committed before the first score.

python -m apex.hl_outcomes record       a snapshot every 10 minutes until stopped
python -m apex.hl_outcomes tick         one snapshot and one score
python -m apex.hl_outcomes status       the score so far

Reads public data only. No orders, no keys. These markets keep no candle history, so nothing can be backtested and every result here is forward.
"""
from __future__ import annotations

import argparse
import json
import math
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from scipy.stats import norm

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


def post(body: dict, tries: int = 4) -> object:
    for i in range(tries):
        try:
            r = urllib.request.Request(API, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(r, timeout=30) as f:
                return json.loads(f.read())
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if i == tries - 1:
                raise
            time.sleep(2 * (i + 1))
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


def append(path: Path, d: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        d = pd.concat([pd.read_parquet(path), d], ignore_index=True)
    tmp = path.with_suffix(".tmp")
    d.to_parquet(tmp)
    tmp.replace(path)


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
    trades = settle(enter(c, trades), now, candle_price(fetch)) if len(trades) or len(c) else trades
    if len(trades):
        tmp = p.with_suffix(".tmp")
        trades.to_parquet(tmp)
        tmp.replace(p)
    out = {"ran": now.isoformat(timespec="seconds"), "books": int(len(d)), "outcome_fair": verdict(trades), "question_arb": question_score(root)}
    tmp = state / "summary.tmp"
    tmp.write_text(json.dumps(out, indent=1), encoding="utf-8")
    tmp.replace(state / "summary.json")
    return out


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
    a.add_argument("cmd", choices=["record", "tick", "status"])
    x = a.parse_args()
    if x.cmd == "record":
        record()
    elif x.cmd == "tick":
        print(json.dumps(tick(), indent=1))
    else:
        print((STATE / "summary.json").read_text(encoding="utf-8"))
