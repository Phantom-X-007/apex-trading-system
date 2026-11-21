"""Declared flow: the venue's TWAP orders say their side, size and end time in advance. Recorded hourly, scored forward, and traded on paper.

python -m apex.declared_flow        record now, then the count

Why this exists. A TWAP order on Hyperliquid is an on-chain action: coin, side, size and length in minutes are public the moment it starts. It
is the only flow on the venue that announces what it will do for the next hours. The public index that lists them keeps about a day, and the
venue serves no history of them, so they are recorded from 2026-11-11. Found by a scout pass over sources this system had never read.

REGISTERED DESIGN (2026-11-11, docs/HL_EDGE.md section 47, written before any order was matched to a price)
Record   every hour, the TWAP orders listed at api.hypurrscan.io/twap/* (a third party's index of the chain), each kept once by its hash with
         the time it was first seen here. Orders with an error are dropped. A cancel is not in the feed, so an order is taken to run its length.
         The index lists orders still running (seen on the first poll: 423 listed, 421 running), so an order shorter than the hour
         between two polls can be missed; the signal is about the long ones.
Scope    main-dex perps and xyz builder markets, by the venue's asset index. Spot is left out. Reduce-only orders are left out: they close.
Signal   twap_ahead, per coin at each hour's close, from orders first seen before that close: the signed dollars still scheduled over the next
         4 hours (size at the hour's closing mid, times the share of the order's life that falls in those 4 hours), over 4 times the coin's mean
         hourly taker notional of the last 24 hours. A coin with no order is 0.
Scored   by apex/fwd_desk.py on crypto perps, held 1 and 4 hours, with the 1-hour timing cell, at the tape lab's bar and looks.
Book     twap_follow in apex/desk_books.py: the same measure over the next 24 hours and the day's volume, on the desk books' daily clock.
What to expect: everyone can read the same feed and a visible TWAP's impact is known to be small, so TIMING is likelier than BOOK.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Dict, List, Optional

import numpy as np
import pandas as pd
import requests

STATE = Path("state/declared_flow")
FEED = "https://api.hypurrscan.io/twap/*"
INFO = "https://api.hyperliquid.xyz/info"
AHEAD_H = 4
VOLUME_H = 24
BUILDER_BASE, BUILDER_STEP, SPOT_BASE = 100_000, 10_000, 10_000
BUILDER_DEX = {1: "xyz"}        # the venue's perpDexs order on 2026-11-11; other builder dexes are not on the tape


def fetch_feed() -> List[dict]:
    r = requests.get(FEED, timeout=60)
    r.raise_for_status()
    return r.json()


def fetch_names() -> Dict[int, str]:
    """Asset index to coin, for the main dex and the builder dexes kept."""
    out = {}
    for k, dex in [(0, "")] + list(BUILDER_DEX.items()):
        r = requests.post(INFO, json={"type": "meta", **({"dex": dex} if dex else {})}, timeout=30)
        r.raise_for_status()
        base = BUILDER_BASE + k * BUILDER_STEP if k else 0
        out.update({base + i: u["name"] for i, u in enumerate(r.json()["universe"])})
    return out


def parse(rows: List[dict], names: Dict[int, str]) -> List[dict]:
    out = []
    for x in rows:
        a = x.get("action") or {}
        t = a.get("twap") or {}
        if a.get("type") != "twapOrder" or x.get("error") or t.get("r") or not x.get("hash"):
            continue
        coin = names.get(int(t.get("a", -1)))
        if coin is None or not float(t.get("m", 0) or 0):
            continue
        out.append({"hash": x["hash"], "start_ms": int(x["time"]), "user": x.get("user"), "coin": coin, "side": 1 if t.get("b") else -1, "size": float(t["s"]), "minutes": float(t["m"])})
    return out


def load(state: Path = STATE) -> pd.DataFrame:
    p = Path(state) / "twaps.jsonl"
    cols = ["hash", "start_ms", "user", "coin", "side", "size", "minutes", "seen"]
    if not p.exists():
        return pd.DataFrame(columns=cols)
    d = pd.DataFrame([json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()], columns=cols)
    d["start"], d["seen"] = pd.to_datetime(d["start_ms"], unit="ms"), pd.to_datetime(d["seen"])
    d["end"] = d["start"] + pd.to_timedelta(d["minutes"], unit="m")
    return d


def record(state: Path = STATE, now: Optional[pd.Timestamp] = None, feed: Callable = fetch_feed, names: Callable = fetch_names) -> dict:
    """Appends the orders not seen before. `seen` is this machine's clock, which is what decides when the signal may use an order."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    have = set(load(state)["hash"])
    new = [dict(r, seen=str(now)) for r in parse(feed(), names()) if r["hash"] not in have]
    Path(state).mkdir(parents=True, exist_ok=True)
    with open(Path(state) / "twaps.jsonl", "a", encoding="utf-8") as f:
        for r in new:
            f.write(json.dumps(r) + "\n")
    return {"status": "ok", "new": len(new), "stored": len(have) + len(new)}


def scheduled(d: pd.DataFrame, close_at: pd.Timestamp, ahead_h: float) -> pd.Series:
    """Signed coin units each coin's known orders still plan to trade in (close_at, close_at + ahead_h]."""
    known = d["seen"].where(d["seen"] >= d["start"], d["start"])     # sweep 2026-11-20: `seen` is the clock before the feed is read, so an order
    d = d[(known <= close_at) & (d["end"] > close_at)]                # placed during the read looked known before it began
    if not len(d):
        return pd.Series(dtype=float)
    a, b = d["start"].clip(lower=close_at), d["end"].clip(upper=close_at + pd.Timedelta(hours=ahead_h))
    share = ((b - a).dt.total_seconds().clip(lower=0) / 60.0) / d["minutes"]
    return (d["side"] * d["size"] * share).groupby(d["coin"]).sum()


def signal(p: Dict[str, pd.DataFrame], state: Path = STATE, ahead_h: float = AHEAD_H, volume_h: int = VOLUME_H) -> pd.DataFrame:
    """hour x coin on the tape panel's grid. Row t closes at t + 1 hour."""
    d = load(state)
    close, ntl = p["mid_close"], p["ntl"]
    if not len(d):
        return pd.DataFrame(index=close.index, columns=close.columns, dtype=float)
    first = d["seen"].min().floor("h")
    vol = ntl.rolling(volume_h, min_periods=volume_h // 2).mean()
    rows = {}
    for t in close.index[close.index >= first]:
        units = scheduled(d, t + pd.Timedelta(hours=1), ahead_h).reindex(close.columns).fillna(0.0)
        rows[t] = units * close.loc[t] / (ahead_h * vol.loc[t]).where(vol.loc[t] > 0)
    return pd.DataFrame(rows).T.reindex(close.index) if rows else pd.DataFrame(index=close.index, columns=close.columns, dtype=float)


def status_line(state: Path = STATE) -> str:
    d = load(state)
    if not len(d):
        return ""
    live = d[d["end"] > pd.Timestamp.now(tz="UTC").tz_localize(None)]
    return f"Declared flow: {len(d)} TWAP orders recorded since {d['seen'].min():%Y-%m-%d %H:%M}, {len(live)} still running on {live['coin'].nunique()} markets."


if __name__ == "__main__":
    print(json.dumps(record()))
    print(status_line())
