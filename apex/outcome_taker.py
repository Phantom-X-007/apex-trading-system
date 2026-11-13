"""outcome_taker: follow the hour's net taker flow in Hyperliquid's outcome markets, paper, forward only. docs/HL_EDGE.md section 70,
registered 2026-11-13 before any value of it was read.

Every whole UTC hour H, for each outcome (each outcome id is its own Yes/No book, so a question with many outcomes gives one market per
outcome) that is listed, unexpired and not settled, with at least 20 recorded taker trades in [H - 1 h, H): net = taker-buy notional less
taker-sell notional of its Yes side, stated as hl_outcomes.trade_row states every print (a print on the No coin is a Yes print at one less,
with the taker's side turned). If |net| >= $500, buy $100 of the side takers net bought: Yes at the recorded best ask, No at one less the best
bid (the venue's one-book model in hl_outcomes.touch), from the first recorded snapshot of that outcome at or after H and no more than 15
minutes after it. A book that is missing, older than that, or empty on either side (the control must be priced too) gives no position. Fee:
hl_outcomes models none (the venue charges zero "during initial testing"), so 0 is charged and kept in each row. Held to settlement, 1 a share
for the winning side. A random-side control, seeded by (outcome, hour), takes the same stake at the same book.

Only positions opened from START are ever written or scored. Looks at days 28/56/112/182 from START; a look needs t >= 3.9 on per-position
returns, a positive mean and a control mean at or below zero. Nothing but counts is shown before a look.

python -m apex.outcome_taker record     the hours due now
python -m apex.outcome_taker settle     settle what the books show settled
python -m apex.outcome_taker status     counts only

Reads only what hl_outcomes records (its snapshots and trade feed). No venue reads, no orders, no keys.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set

import numpy as np
import pandas as pd

from . import hl_outcomes as ho

STATE = Path("state/outcome_taker")
ROOT = ho.ROOT
START = pd.Timestamp("2026-11-13 03:00")       # naive UTC, as hl_outcomes. Nothing opened earlier is written or scored, ever
MIN_TRADES = 20
MIN_NET_USD = 500.0
STAKE = 100.0
FEE = 0.0                                      # per share; hl_outcomes has no fee model (zero on the venue now)
BOOK_WITHIN = pd.Timedelta(minutes=15)
DUE_AFTER = pd.Timedelta(minutes=30)           # an hour is decided once its book window has shut and in-flight snapshots are written
SETTLED_FOR = pd.Timedelta(hours=1)            # an outcome must be gone from the books this long before its result is read
CHECKPOINTS = (28, 56, 112, 182)
T_BAR = 3.9
_TIME = '"time": '


# ------------------------------------------------------------------------------------------------ files
def _jsonl(p: Path) -> List[dict]:
    if not Path(p).exists():
        return []
    out = []
    with open(p, encoding="utf-8") as f:
        for x in f:
            x = x.strip()
            if x:
                try:
                    out.append(json.loads(x))
                except ValueError:                 # a half-written last line
                    continue
    return out


def _append(p: Path, rows: Iterable[dict]) -> None:
    rows = list(rows)
    if not rows:
        return
    with open(p, "a", encoding="utf-8") as f:
        f.write("".join(json.dumps(r, default=str) + "\n" for r in rows))
        f.flush()
        os.fsync(f.fileno())


def positions(state: Path = STATE) -> List[dict]:
    return [r for r in _jsonl(Path(state) / "positions.jsonl") if pd.Timestamp(r["hour"]) >= START]


def settlements(state: Path = STATE) -> Dict[int, dict]:
    return {int(r["outcome"]): r for r in _jsonl(Path(state) / "settlements.jsonl")}


def _line_time(x: str) -> Optional[int]:
    i = x.find(_TIME)
    if i < 0:
        return None
    j = i + len(_TIME)
    k = j
    while k < len(x) and (x[k].isdigit() or x[k] == "-"):
        k += 1
    try:
        return int(x[j:k])
    except ValueError:
        return None


def load_trades(a: pd.Timestamp, b: pd.Timestamp, root: Path = ROOT) -> pd.DataFrame:
    """The recorded prints with time in [a, b), once each by trade id as maker_score keeps them. Only the day files that can hold them are
    read: the feed names its file by the wall-clock day it writes, so a print can sit in the next day's file. The feed appends without a lock
    and a half-written line is skipped, as hl_outcomes._parse does."""
    days = {str(d.date()) for d in pd.date_range(a.normalize(), b.normalize(), freq="D")}
    lo, hi = int(a.value // 1_000_000), int(b.value // 1_000_000)
    keep: List[str] = []
    for f in ho.trade_files(root):
        if f.name.split(".")[0] not in days:
            continue
        with ho._open_text(f) as h:
            for x in h:
                t = _line_time(x)
                if t is None or lo <= t < hi:
                    if x.strip():
                        keep.append(x.strip())
    rows = [r for r in ho._parse(keep) if lo <= int(r.get("time", -1)) < hi]
    d = pd.DataFrame(rows, columns=["outcome", "px", "sz", "taker_buys", "time", "tid"]) if rows else pd.DataFrame(columns=["outcome", "px", "sz", "taker_buys", "time", "tid"])
    return d.drop_duplicates("tid") if len(d) else d


def load_books(a: pd.Timestamp, b: pd.Timestamp, root: Path = ROOT) -> pd.DataFrame:
    """Snapshot rows with ts in [a, b], each day file read under hl_outcomes' writer lock, as the recorder and the tick replace them."""
    out = []
    for d in pd.date_range(a.normalize(), b.normalize(), freq="D"):
        p = Path(root) / f"{d.date()}.parquet"
        if not p.exists():
            continue
        with ho.locked(p):
            x = pd.read_parquet(p)
        out.append(x[(x["ts"] >= a) & (x["ts"] <= b)])
    return pd.concat(out, ignore_index=True) if out else pd.DataFrame()


# ------------------------------------------------------------------------------------------------ the rule
def net_flow(trades: pd.DataFrame) -> pd.DataFrame:
    """Per outcome: trades, taker-buy and taker-sell notional of the Yes side (px is already Yes), and the net."""
    if not len(trades):
        return pd.DataFrame(columns=["trades", "buy_usd", "sell_usd", "net_usd"])
    t = trades.copy()
    t["usd"] = t["px"].astype(float) * t["sz"].astype(float)
    buys = t["taker_buys"].astype(bool)
    g = pd.DataFrame({"trades": t.groupby("outcome").size(),
                      "buy_usd": t[buys].groupby("outcome")["usd"].sum(),
                      "sell_usd": t[~buys].groupby("outcome")["usd"].sum()}).fillna(0.0)
    g["trades"] = g["trades"].astype(int)
    g["net_usd"] = g["buy_usd"] - g["sell_usd"]
    g.index = g.index.astype(int)
    return g


def control_side(outcome: int, hour: pd.Timestamp) -> str:
    """Fixed by (outcome, hour) alone: the same side on any machine and any rerun."""
    seed = int.from_bytes(hashlib.sha256(f"outcome_taker|{int(outcome)}|{pd.Timestamp(hour).isoformat()}".encode()).digest()[:8], "big")
    return "yes" if np.random.default_rng(seed).random() < 0.5 else "no"


def _price(side: str, bid: float, ask: float) -> float:
    return float(ask) if side == "yes" else float(1.0 - bid)


def decide(hour: pd.Timestamp, trades: pd.DataFrame, books: pd.DataFrame, settled: Set[int]) -> dict:
    """The positions for decision hour H, from the prints in [H - 1 h, H) and the books in [H, H + 15 min]. Returns the rows and counts."""
    hour = pd.Timestamp(hour)
    flow = net_flow(trades[(trades["time"] >= hour.value // 1_000_000 - 3_600_000) & (trades["time"] < hour.value // 1_000_000)] if len(trades) else trades)
    active = flow[flow["trades"] >= MIN_TRADES]
    signal = active[active["net_usd"].abs() >= MIN_NET_USD]
    b = books[(books["ts"] >= hour) & (books["ts"] <= hour + BOOK_WITHIN)].sort_values("ts", kind="stable") if len(books) else books
    first = b.groupby("outcome").head(1).set_index("outcome") if len(b) else pd.DataFrame()
    rows, no_book, closed = [], 0, 0
    for o, f in signal.iterrows():
        o = int(o)
        if o in settled:
            closed += 1
            continue
        if not len(first) or o not in first.index:
            no_book += 1
            continue
        r = first.loc[o]
        expiry = r.get("expiry")
        if expiry is not None and not pd.isna(expiry) and pd.Timestamp(expiry) <= pd.Timestamp(r["ts"]):
            closed += 1
            continue
        bid, ask = float(r["bid"]), float(r["ask"])
        if not (np.isfinite(bid) and np.isfinite(ask) and 0.0 < bid < 1.0 and 0.0 < ask < 1.0):
            no_book += 1
            continue
        side = "yes" if f["net_usd"] > 0 else "no"
        ctrl = control_side(o, hour)
        px, cpx = _price(side, bid, ask), _price(ctrl, bid, ask)
        rows.append({"id": f"{o}|{hour.isoformat()}", "hour": hour.isoformat(), "outcome": o, "name": r.get("name"),
                     "expiry": None if expiry is None or pd.isna(expiry) else pd.Timestamp(expiry).isoformat(),
                     "trades": int(f["trades"]), "buy_usd": round(float(f["buy_usd"]), 6), "sell_usd": round(float(f["sell_usd"]), 6),
                     "net_usd": round(float(f["net_usd"]), 6), "book_ts": pd.Timestamp(r["ts"]).isoformat(), "bid": bid, "ask": ask,
                     "bid_usd": float(r.get("bid_usd", np.nan)), "ask_usd": float(r.get("ask_usd", np.nan)), "fee": FEE, "stake": STAKE,
                     "side": side, "price": px, "shares": STAKE / (px + FEE),
                     "control_side": ctrl, "control_price": cpx, "control_shares": STAKE / (cpx + FEE)})
    return {"rows": rows, "active": int(len(active)), "signals": int(len(signal)), "no_book": no_book, "closed": closed}


def due_hours(now: pd.Timestamp, done: Set[str]) -> List[pd.Timestamp]:
    last = (pd.Timestamp(now) - DUE_AFTER).floor("h")
    if last < START:
        return []
    return [h for h in pd.date_range(START, last, freq="h") if h.isoformat() not in done]


def record(now: Optional[pd.Timestamp] = None, state: Path = STATE, root: Path = ROOT) -> dict:
    """Decide every due hour not yet decided, from START on. Idempotent: an hour is written once to hours.jsonl, a position once by its id,
    and the positions are written first, so a run stopped between the two redoes the hour and adds nothing twice. Returns counts only."""
    now = pd.Timestamp(now) if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    state = Path(state)
    hours_p, pos_p = state / "hours.jsonl", state / "positions.jsonl"
    done = {r["hour"] for r in _jsonl(hours_p)}
    todo = due_hours(now, done)
    if not todo:
        return {"hours": 0, "positions": 0}
    state.mkdir(parents=True, exist_ok=True)
    added_h = added_p = 0
    for day, hours in pd.Series(todo, index=todo).groupby(lambda t: t.date()):
        hours = list(hours)
        trades = load_trades(hours[0] - pd.Timedelta(hours=1), hours[-1], root)
        books = load_books(hours[0], hours[-1] + BOOK_WITHIN, root)
        for h in hours:
            with ho.locked(pos_p):
                if h.isoformat() in {r["hour"] for r in _jsonl(hours_p)}:
                    continue
                settled = set(settlements(state))
                d = decide(h, trades, books, settled)
                have = {r["id"] for r in _jsonl(pos_p)}
                new = [dict(r, recorded_at=now.isoformat()) for r in d["rows"] if r["id"] not in have]
                _append(pos_p, new)
                _append(hours_p, [{"hour": h.isoformat(), "active": d["active"], "signals": d["signals"], "positions": len(d["rows"]),
                                   "no_book": d["no_book"], "closed": d["closed"], "recorded_at": now.isoformat()}])
            added_h += 1
            added_p += len(new)
    return {"hours": added_h, "positions": added_p}


# ------------------------------------------------------------------------------------------------ settlement and score
def load_books_since(since: pd.Timestamp, root: Path = ROOT) -> pd.DataFrame:
    fs = sorted(Path(root).glob("2*.parquet"))
    out = []
    for p in fs:
        if p.stem < str(since.date()):
            continue
        with ho.locked(p):
            out.append(pd.read_parquet(p, columns=["ts", "outcome", "name", "bid", "ask"]))
    return pd.concat(out, ignore_index=True) if out else pd.DataFrame()


def settle(now: Optional[pd.Timestamp] = None, state: Path = STATE, root: Path = ROOT) -> dict:
    """Write each held outcome's result once. The result is hl_outcomes.results, the maker score's settlement read from the books (gone
    from the latest snapshot with its last mid at 0.9 or above, or 0.1 or below), with one guard: gone for at least an hour, so a book that
    one snapshot failed to fetch is not read as settled. Returns counts only."""
    now = pd.Timestamp(now) if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    state = Path(state)
    pos = positions(state)
    if not pos:
        return {"settled_outcomes": 0}
    held = {int(r["outcome"]) for r in pos}
    p = state / "settlements.jsonl"
    snaps = load_books_since(START, root)
    if not len(snaps):
        return {"settled_outcomes": 0}
    latest = snaps["ts"].max()
    last = snaps.sort_values("ts").groupby("outcome").tail(1)[["outcome", "ts"]].rename(columns={"ts": "last_ts"})
    res = ho.results(snaps).merge(last, on="outcome")
    res = res[(res["last_ts"] <= latest - SETTLED_FOR) & res["outcome"].isin(held)]
    with ho.locked(p):
        have = settlements(state)
        new = [{"outcome": int(r["outcome"]), "payoff_yes": float(r["payoff"]), "last_ts": pd.Timestamp(r["last_ts"]).isoformat(),
                "read_at": now.isoformat()} for _, r in res.iterrows() if int(r["outcome"]) not in have]
        _append(p, new)
    return {"settled_outcomes": len(new)}


def scored(state: Path = STATE) -> pd.DataFrame:
    """Settled positions with their return a dollar staked, and the control's. Used only by verdict, at a look."""
    pos, st = positions(state), settlements(state)
    rows = []
    for r in pos:
        s = st.get(int(r["outcome"]))
        if s is None:
            continue
        y = float(s["payoff_yes"])
        pay = y if r["side"] == "yes" else 1.0 - y
        cpay = y if r["control_side"] == "yes" else 1.0 - y
        rows.append({"hour": pd.Timestamp(r["hour"]), "outcome": r["outcome"], "ret": r["shares"] * pay / r["stake"] - 1.0,
                     "control_ret": r["control_shares"] * cpay / r["stake"] - 1.0, "stake": r["stake"]})
    return pd.DataFrame(rows)


def look_dates() -> Dict[int, pd.Timestamp]:
    return {k: START + pd.Timedelta(days=k) for k in CHECKPOINTS}


def verdict(now: Optional[pd.Timestamp] = None, state: Path = STATE) -> dict:
    """Only at a reached look: positions opened before the look's date and settled since. Before day 28 it reads nothing."""
    now = pd.Timestamp(now) if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    reached = [k for k, d in look_dates().items() if now >= d]
    if not reached:
        return {"looks": {}, "note": f"no look before {look_dates()[CHECKPOINTS[0]]:%Y-%m-%d %H:%M} UTC; nothing is read"}
    s = scored(state)
    out = {}
    for k in reached:
        x = s[s["hour"] < look_dates()[k]] if len(s) else s
        n = len(x)
        if n < 2:
            out[k] = {"n": n, "verdict": "FAILED" if k == CHECKPOINTS[-1] else "NOT_YET"}
            continue
        mean, sd = float(x["ret"].mean()), float(x["ret"].std())
        t = mean / (sd / math.sqrt(n)) if sd > 0 else 0.0
        cm = float(x["control_ret"].mean())
        ok = t >= T_BAR and mean > 0 and cm <= 0
        out[k] = {"n": n, "mean_per_usd": round(mean, 5), "t": round(t, 2), "total_usd": round(float((x["ret"] * x["stake"]).sum()), 2),
                  "control_mean_per_usd": round(cm, 5), "control_total_usd": round(float((x["control_ret"] * x["stake"]).sum()), 2),
                  "verdict": "CANDIDATE" if ok else ("FAILED" if k == CHECKPOINTS[-1] else "NOT_YET")}
    return {"looks": out}


def status_line(state: Path = STATE, now: Optional[pd.Timestamp] = None) -> str:
    """Counts only: no return, price or side tally is shown before a look. Creates nothing."""
    now = pd.Timestamp(now) if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    pos, st = positions(state), settlements(state)
    hours = _jsonl(Path(state) / "hours.jsonl")
    settled = sum(1 for r in pos if int(r["outcome"]) in st)
    nxt = next(((k, d) for k, d in look_dates().items() if d > now), None)
    msg = (f"outcome_taker: {len(pos)} positions opened from {START:%Y-%m-%d %H:%M} UTC ({settled} settled, {len(pos) - settled} open), "
           f"{len(hours)} hours decided"
           + (f"; next look day {nxt[0]} at {nxt[1]:%Y-%m-%d}" if nxt else "; all looks reached")
           + "; no figure is read before a look.")
    pending = len(due_hours(now, {r["hour"] for r in hours}))
    if pending > 2:                    # with or without state: a step left out of the tick shows as no state (2026-11-13, 03:00-06:00)
        msg += f" ALERT: {pending} due hours not yet decided."
    elif not Path(state).exists():
        msg += " Not started: no state yet."
    return msg


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("cmd", choices=["record", "settle", "status"])
    x = a.parse_args()
    if x.cmd == "record":
        print(json.dumps(record()))
    elif x.cmd == "settle":
        print(json.dumps(settle()))
    else:
        print(status_line())
