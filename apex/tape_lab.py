"""Tape lab: every hour of the recorded Hyperliquid tape turned into the same fixed signals, scored forward, with the verdict rule fixed first.

python -m apex.tape_lab update     build the hours not yet built (the hourly tick does this)
python -m apex.tape_lab score      score every signal on all built hours and write state/tape_lab/summary.json
python -m apex.tape_lab            both, then the table

Why this exists. Every history this system could download has been spent (docs/HL_EDGE.md, docs/ESTATE_LEDGER.md), and the one source it owns that
nobody else can hand it is its own tape: every trade with both wallets, the book, funding, premium and open interest. A tape this short proves
nothing by backtest, so nothing is chosen here. The signals, the portfolios, the cost and the verdict rule below were written on 2026-11-11 before
any of them was computed, and they do not change. The lab adds no trial to the firm count until a signal reaches a verdict.

REGISTERED DESIGN (2026-11-11, docs/HL_EDGE.md section 42)
Signals, one value per coin per UTC hour, known at the hour's close:
  flow        taker buys less taker sells, over all taker notional
  whale_flow  the same for the five largest taker wallets in that coin and hour, over all taker notional
  taker_conc  how concentrated the taking was (sum of squared wallet shares), signed by flow
  skill_flow  net taking by wallets whose taking over the last 72 hours made money an hour later, less that of wallets whose taking lost
  book_imb    resting bid notional less ask notional over both, 20 levels, mean of the 10-second snapshots
  touch_imb   the same at the best bid and offer, mean of the 1-second quotes
  spread_bp   the quoted spread
  premium     mark over oracle, mean of the minute readings
  funding     the hourly funding rate at the close
  oi_chg      log change in open interest over the hour
  oi_flow     oi_chg signed by the hour's price move
  ret         the hour's own return
  vol_surge   log of the hour's taker notional over its mean of the last 24 hours, signed by the hour's price move
Universes: crypto perps on the tape, and the builder (xyz) markets on the tape, each scored alone. A coin counts in an hour with $20,000 of taking
and a two-sided quote; an hour counts with 12 such coins.
Portfolios: each hour the top fifth by signal is held long and the bottom fifth short, equal weight, for 1, 4 and 24 hours (overlapping cohorts,
so the book is the mean of the last h cohorts). Entry at the hour's closing mid. Cost 7 bp a side on every change of weight (4.5 fee and the
2.5 bp reports/maker_exec_251 measured on the mainnet tape). Each signal is read in both directions.
Two verdicts, read only when the tape reaches 28, 56, 112 and 182 scored days, on the days up to that point:
  BOOK    the net-of-cost daily return of one direction has t >= 3.9 and is positive in both halves. It may then be registered as one cluster and
          run as a paper book. That is all it earns.
  TIMING  the 1-hour rank correlation has |t| >= 3.9 on daily means, with one sign in both halves. The signal cannot pay its own costs but may
          time orders the stack sends anyway; that gets its own registered test.
3.9 is the one-sided 5 % bar across every cell and all four looks (13 signals x 3 holds x 2 universes x 2 directions, plus the timing cells:
832 reads). A signal that reaches neither by day 182 is closed as FLAT. Numbers shown before a look are running figures and decide nothing.
What to expect: at this cost almost nothing with an hourly clock has ever paid here (clusters 22 to 28, 182 to 189, 205, 206, 210, 241 to 244),
so the likely result is a few TIMING signals at most.
"""
from __future__ import annotations

import argparse
import json
import zlib
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from apex.tape_io import hour_path, hour_paths, read_path
from apex.fsutil import write_parquet_atomic

TAPE = Path("data/hl/tape")
STATE = Path("state/tape_lab")
FEATURES = ("flow", "whale_flow", "taker_conc", "skill_flow", "book_imb", "touch_imb", "spread_bp", "premium", "funding", "oi_chg", "oi_flow", "ret", "vol_surge")
HORIZONS = (1, 4, 24)
UNIVERSES = ("crypto", "xyz")
COST_BP = 7.0
MIN_NTL = 20_000.0
MIN_COINS = 12
TOP_WALLETS = 5
WALLET_MIN_NTL = 1_000.0       # smaller taking is not stored: it cannot move skill_flow and would fill the disk
SKILL_WINDOW_H = 72
SKILL_MIN_ROWS = 10            # coin-hours of taking in the window before a wallet is called either way
SURGE_WINDOW_H = 24
MIN_CTX_SPAN_MIN = 50.0        # an hour the recorder covered less than this is a gap, not a quiet hour
MIN_DAY_HOURS = 12
CHECKPOINT_DAYS = (28, 56, 112, 182)
T_BAR = 3.9
SETTLE_S = 120                 # the recorder flushes every 15 seconds; an hour is read once it is this far behind
SCORE_EVERY_H = 20.0
HOUR_COLS = ["ntl", "trades", "flow", "whale_flow", "taker_conc", "book_imb", "touch_imb", "spread_bp", "premium", "funding", "oi_chg", "oi_flow", "ret", "mid_open", "mid_close"]


# ------------------------------------------------------------------------------------------------ one hour of tape
def _tape_file(kind: str, hour: pd.Timestamp, tape: Path) -> Path:
    return hour_path(tape, kind, f"{hour:%Y-%m-%d}", f"{hour:%H}")


def _read(kind: str, hour: pd.Timestamp, tape: Path) -> Optional[pd.DataFrame]:
    p = _tape_file(kind, hour, tape)
    if not p.exists():
        return None
    try:
        return read_path(p, low_memory=False)
    except (OSError, EOFError, ValueError, zlib.error):        # a file cut short by a crash is a gap, not a reason to stop
        return None


def trade_features(t: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """(per coin: taker notional, trades, flow, whale_flow, taker_conc; per coin and taker wallet: net taking, for skill_flow)."""
    t = t.drop_duplicates(subset=["coin", "tid"], keep="first")           # each reconnect replays recent trades
    ntl = t["px"].astype(float) * t["sz"].astype(float)
    buy = (t["side"] == "B").to_numpy()
    t = pd.DataFrame({"coin": t["coin"].to_numpy(), "ntl": ntl.to_numpy(), "signed": np.where(buy, ntl, -ntl), "wallet": np.where(buy, t["buyer"], t["seller"])})
    g = t.groupby("coin")
    out = pd.DataFrame({"ntl": g["ntl"].sum(), "trades": g.size(), "net": g["signed"].sum()})
    out["flow"] = out["net"] / out["ntl"]
    w = t.dropna(subset=["wallet"]).groupby(["coin", "wallet"], as_index=False).agg(net=("signed", "sum"), gross=("ntl", "sum"))
    share = w["gross"] / w["coin"].map(out["ntl"])
    out["taker_conc"] = (share ** 2).groupby(w["coin"]).sum() * np.sign(out["flow"])
    top = w.sort_values("gross", ascending=False).groupby("coin").head(TOP_WALLETS)
    out["whale_flow"] = top.groupby("coin")["net"].sum() / out["ntl"]
    return out.drop(columns="net"), w.loc[w["gross"] >= WALLET_MIN_NTL, ["coin", "wallet", "net"]].reset_index(drop=True)


def quote_features(b: pd.DataFrame) -> pd.DataFrame:
    b = b.dropna(subset=["bid", "ask"]).sort_values("time")
    b = b[(b["bid"] > 0) & (b["ask"] >= b["bid"])]
    mid = (b["bid"] + b["ask"]) / 2
    size = b["bid_sz"] + b["ask_sz"]
    b = b.assign(mid=mid, spread_bp=(b["ask"] - b["bid"]) / mid * 1e4, touch_imb=((b["bid_sz"] - b["ask_sz"]) / size).where(size > 0))
    g = b.groupby("coin")
    return pd.DataFrame({"mid_open": g["mid"].first(), "mid_close": g["mid"].last(), "spread_bp": g["spread_bp"].mean(), "touch_imb": g["touch_imb"].mean()})


def book_features(k: pd.DataFrame) -> pd.DataFrame:
    k = k.assign(ntl=k["px"].astype(float) * k["sz"].astype(float))
    s = k.groupby(["coin", "time", "side"])["ntl"].sum().unstack("side")
    if "B" not in s or "A" not in s:
        return pd.DataFrame(columns=["book_imb"])
    both = s["B"] + s["A"]                                     # a one-sided snapshot is NaN here, so it does not read as a full imbalance
    return pd.DataFrame({"book_imb": ((s["B"] - s["A"]) / both).where(both > 0).groupby("coin").mean()})


def ctx_features(c: pd.DataFrame) -> Tuple[pd.DataFrame, float]:
    """(per coin: premium, funding, oi_chg; minutes of the hour the readings span)."""
    c = c.sort_values("time")
    g = c.groupby("coin")
    first, last = g["oi"].first(), g["oi"].last()
    out = pd.DataFrame({"premium": g["premium"].mean(), "funding": g["funding"].last(), "oi_chg": np.log((last / first).where((first > 0) & (last > 0)))})
    return out, float(c["time"].max() - c["time"].min()) / 60_000.0 if len(c) else 0.0


def hour_features(hour: pd.Timestamp, tape: Path = TAPE) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """One UTC hour's signals per coin, and its wallet rows. Empty frames for an hour the tape does not cover."""
    empty = pd.DataFrame(columns=HOUR_COLS), pd.DataFrame(columns=["coin", "wallet", "net"])
    parts = {k: _read(k, hour, tape) for k in ("trades", "bbo", "book", "ctx")}
    if any(v is None or not len(v) for v in parts.values()):
        return empty
    ctx, span = ctx_features(parts["ctx"])
    if span < MIN_CTX_SPAN_MIN:
        return empty
    trades, wallets = trade_features(parts["trades"])
    f = quote_features(parts["bbo"]).join(trades, how="left").join(book_features(parts["book"]), how="left").join(ctx, how="left")
    f["ret"] = f["mid_close"] / f["mid_open"] - 1
    f["oi_flow"] = f["oi_chg"] * np.sign(f["ret"])
    f.index.name = "coin"
    return f.reindex(columns=HOUR_COLS), wallets


# ------------------------------------------------------------------------------------------------ the store
def _hour_path(state: Path, kind: str, hour: pd.Timestamp) -> Path:
    return Path(state) / kind / f"{hour:%Y-%m-%d}" / f"{hour:%H}.parquet"


def tape_hours(tape: Path = TAPE) -> List[pd.Timestamp]:
    out = []
    for p in hour_paths(tape, "ctx"):
        try:
            out.append(pd.Timestamp(f"{p.parent.name} {p.name[:2]}:00"))
        except ValueError:
            continue
    return out


def update(tape: Path = TAPE, state: Path = STATE, now: Optional[pd.Timestamp] = None, limit: Optional[int] = None) -> dict:
    """Builds every finished hour not built yet. A gap hour is written empty, so it is not read again each pass."""
    now = now or pd.Timestamp.now(tz="UTC")
    if now.tzinfo is not None:
        now = now.tz_convert("UTC").tz_localize(None)          # the tape's folders are UTC without a zone
    built, gaps = 0, 0
    for h in tape_hours(tape):
        if h + pd.Timedelta(hours=1, seconds=SETTLE_S) > now:
            continue
        fp = _hour_path(state, "hours", h)
        if fp.exists():
            continue
        f, w = hour_features(h, tape)
        wp = _hour_path(state, "wallets", h)
        write_parquet_atomic(w, wp)
        write_parquet_atomic(f, fp)                            # written last, and whole or absent: an hour with a feature file is complete (a kill part way used to leave half a file that was never rebuilt)
        built += 1
        gaps += int(not len(f))
        if limit and built >= limit:
            break
    return {"built": built, "gaps": gaps}


def load_hours(state: Path = STATE) -> pd.DataFrame:
    """Every built hour, long: index (hour, coin)."""
    frames = []
    for p in sorted((Path(state) / "hours").glob("*/*.parquet")):
        d = pd.read_parquet(p)
        if len(d):
            d = d.reset_index()
            d.insert(0, "hour", pd.Timestamp(f"{p.parent.name} {p.stem}:00"))
            frames.append(d)
    if not frames:
        return pd.DataFrame(columns=["hour", "coin"] + HOUR_COLS).set_index(["hour", "coin"])
    return pd.concat(frames, ignore_index=True).set_index(["hour", "coin"])


def load_wallets(state: Path, hour: pd.Timestamp) -> pd.DataFrame:
    p = _hour_path(state, "wallets", hour)
    return pd.read_parquet(p) if p.exists() else pd.DataFrame(columns=["coin", "wallet", "net"])


# ------------------------------------------------------------------------------------------------ signals that need earlier hours
def wide(long: pd.DataFrame, col: str) -> pd.DataFrame:
    """hour x coin on an unbroken hourly index, so a shift is always one hour and a gap stays a gap."""
    w = long[col].unstack("coin")
    return w.reindex(pd.date_range(w.index.min(), w.index.max(), freq="h")) if len(w) else w


def skill_flow(hours: pd.DatetimeIndex, wallets, r1: pd.DataFrame, ntl: pd.DataFrame) -> pd.DataFrame:
    """Net taking by wallets with a winning last 72 hours, less that of losing ones, over all taking. A wallet's taking in hour s is judged by the
    return from the close of s to the close of s+1, which is known one hour before the close of any hour that uses it.
    wallets: hour -> frame (coin, wallet, net)."""
    out = pd.DataFrame(np.nan, index=hours, columns=ntl.columns)
    score, count = pd.Series(dtype=float), pd.Series(dtype=float)
    judged: Dict[pd.Timestamp, Tuple[pd.Series, pd.Series]] = {}
    for t in hours:
        s = t - pd.Timedelta(hours=1)
        w = wallets(s) if s in r1.index else None
        if w is not None and len(w):
            r = w["coin"].map(r1.loc[s]) if len(r1.columns) else pd.Series(np.nan, index=w.index)
            ok = r.notna()
            pnl = (w.loc[ok, "net"] * r[ok]).groupby(w.loc[ok, "wallet"]).sum()
            n = w.loc[ok].groupby("wallet").size().astype(float)
            judged[s] = (pnl, n)
            score, count = score.add(pnl, fill_value=0.0), count.add(n, fill_value=0.0)
        old = judged.pop(t - pd.Timedelta(hours=SKILL_WINDOW_H + 1), None)
        if old is not None:
            score, count = score.sub(old[0], fill_value=0.0), count.sub(old[1], fill_value=0.0)
            live = count > 0.5
            score, count = score[live], count[live]
        now = wallets(t)
        if not len(now) or not len(score):
            continue
        side = np.sign(score.where(count >= SKILL_MIN_ROWS, 0.0))
        v = (now["net"] * now["wallet"].map(side).fillna(0.0)).groupby(now["coin"]).sum()
        out.loc[t] = (v.reindex(ntl.columns).fillna(0.0) / ntl.loc[t]).where(ntl.loc[t] > 0)
    return out


def panel(state: Path = STATE) -> Dict[str, pd.DataFrame]:
    """Every signal as hour x coin, with the closing mid and the taker notional."""
    long = load_hours(state)
    if not len(long):
        return {}
    p = {c: wide(long, c) for c in HOUR_COLS}
    close, ntl = p["mid_close"], p["ntl"].fillna(0.0)
    r1 = close.shift(-1) / close - 1
    surge = np.log((ntl / ntl.shift(1).rolling(SURGE_WINDOW_H, min_periods=SURGE_WINDOW_H // 2).mean()).where(ntl > 0))
    p["vol_surge"] = surge.replace([np.inf, -np.inf], np.nan) * np.sign(p["ret"])
    p["skill_flow"] = skill_flow(close.index, lambda h: load_wallets(state, h), r1, ntl)
    p["ntl"] = ntl
    return p


def universe_of(coin: str) -> Optional[str]:
    if coin.startswith("@"):
        return None                                            # spot, here only for the hedge's cost
    return "xyz" if ":" in coin else "crypto"


# ------------------------------------------------------------------------------------------------ scoring
def _t(x: pd.Series) -> float:
    x = x.dropna()
    sd = x.std(ddof=1) if len(x) > 1 else 0.0
    return float(x.mean() / sd * np.sqrt(len(x))) if sd and np.isfinite(sd) and sd > 0 else 0.0


def rank_ic(f: pd.DataFrame, r: pd.DataFrame) -> pd.Series:
    """Rank correlation across coins, one value per hour."""
    both = f.notna() & r.notna()
    a, b = f.where(both).rank(axis=1), r.where(both).rank(axis=1)
    a, b = a.sub(a.mean(axis=1), axis=0), b.sub(b.mean(axis=1), axis=0)
    den = np.sqrt((a ** 2).sum(axis=1) * (b ** 2).sum(axis=1))
    return ((a * b).sum(axis=1) / den.where(den > 0)).where(both.sum(axis=1) >= MIN_COINS)


def cohort_weights(f: pd.DataFrame) -> pd.DataFrame:
    """Top fifth long, bottom fifth short, equal weight, gross 2. Zero in an hour with too few coins."""
    n = f.notna().sum(axis=1)
    q = (n // 5).clip(lower=2)
    rk = f.rank(axis=1, method="first")
    w = rk.gt(n - q, axis=0).astype(float).div(q, axis=0) - rk.le(q, axis=0).astype(float).div(q, axis=0)
    w[f.isna()] = 0.0
    w[n < MIN_COINS] = 0.0
    return w


def book_returns(f: pd.DataFrame, close: pd.DataFrame, h: int, cost_bp: float = COST_BP) -> pd.DataFrame:
    """Hourly gross return and cost of holding each hour's cohort for h hours. The return in row t is earned from the close of t to the close of t+1."""
    w = cohort_weights(f)
    held = w.rolling(h, min_periods=1).sum() / h
    r1 = (close.shift(-1) / close - 1).reindex(columns=held.columns)
    gross = (held * r1.fillna(0.0)).sum(axis=1)
    cost = held.diff().abs().sum(axis=1)
    cost.iloc[0] = held.iloc[0].abs().sum()
    exposed = held.abs().sum(axis=1) > 0
    live = (exposed & r1.notna().any(axis=1)) | (~exposed & (cost > 0))
    return pd.DataFrame({"gross": gross, "cost": cost * cost_bp / 1e4}).where(live)


def daily(x: pd.Series, how: str = "sum") -> pd.Series:
    """One value per finished UTC day with enough scored hours.

    The last input day is still forming, even after MIN_DAY_HOURS. Wait for an
    observation in the following day before admitting it to a permanent look.
    Keep the full input index for this boundary, including unscored gap hours.
    """
    if not len(x):
        return x.copy()
    settled = x[x.index < x.index.max().floor("D")].dropna()
    g = settled.groupby(settled.index.floor("D"))
    return (g.sum() if how == "sum" else g.mean())[g.size() >= MIN_DAY_HOURS]


def look(n_days: int) -> int:
    """The newest look the record has reached: verdicts are read on the days up to it and on nothing later."""
    done = [c for c in CHECKPOINT_DAYS if c <= n_days]
    return done[-1] if done else 0


def _halves_agree(x: pd.Series) -> bool:
    k = len(x) // 2
    return bool(k and x.iloc[:k].mean() > 0 and x.iloc[k:].mean() > 0)


def cell(f: pd.DataFrame, close: pd.DataFrame, h: int) -> dict:
    """One signal, one universe, one holding time: running figures on every day, and the verdict figures on the days up to the newest look."""
    b = book_returns(f, close, h)
    gross, cost = daily(b["gross"]), daily(b["cost"])
    side = 1.0 if gross.mean() >= 0 else -1.0                  # the direction shown; the verdict tries both, and the bar is set for both
    out = {"days": int(len(gross)), "side": int(side), "gross_bp_day": float(side * gross.mean() * 1e4) if len(gross) else 0.0,
           "net_bp_day": float((side * gross - cost).mean() * 1e4) if len(gross) else 0.0, "t_net": _t(side * gross - cost),
           "turnover_day": float(cost.mean() * 1e4 / COST_BP) if len(cost) else 0.0}
    k = look(len(gross))
    out["look_days"], out["book"] = k, False
    if k:
        for d in (1.0, -1.0):
            net = (d * gross - cost).iloc[:k]
            if _t(net) >= T_BAR and _halves_agree(net):
                out["book"], out["look_side"], out["look_t_net"] = True, int(d), _t(net)
    return out


def timing_cell(f: pd.DataFrame, close: pd.DataFrame) -> dict:
    ic = daily(rank_ic(f, close.shift(-1) / close - 1), "mean")
    out = {"ic": float(ic.mean()) if len(ic) else 0.0, "t_ic": _t(ic), "ic_days": int(len(ic)), "timing": False}
    k = look(len(ic))
    if k:
        x = ic.iloc[:k]
        t = _t(x)
        out["timing"] = bool(abs(t) >= T_BAR and _halves_agree(x * np.sign(t)))
        out["look_t_ic"] = t
    return out


def score(state: Path = STATE, p: Optional[Dict[str, pd.DataFrame]] = None) -> dict:
    p = p if p is not None else panel(state)
    if not p:
        return {"hours": 0, "cells": []}
    close, ntl, spread = p["mid_close"], p["ntl"], p["spread_bp"]
    cells = []
    for u in UNIVERSES:
        cols = [c for c in close.columns if universe_of(c) == u]
        ok = (ntl[cols] >= MIN_NTL) & spread[cols].notna() & close[cols].notna()
        for name in FEATURES:
            f = p[name].reindex(columns=cols).where(ok)
            tc = timing_cell(f, close[cols])
            for h in HORIZONS:
                cells.append({"universe": u, "signal": name, "hold_h": h, **cell(f, close[cols], h), **(tc if h == 1 else {})})
    days = max((c["days"] for c in cells), default=0)
    out = {"scored": str(pd.Timestamp.now(tz="UTC")), "hours": int(close.notna().any(axis=1).sum()), "first": str(close.index.min()), "last": str(close.index.max()),
           "days": days, "look_days": look(days), "next_look": next((c for c in CHECKPOINT_DAYS if c > days), None), "t_bar": T_BAR, "cells": cells}
    out["candidates"] = record_verdicts(state, out)
    Path(state).mkdir(parents=True, exist_ok=True)
    (Path(state) / "summary.json").write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    return out


def record_verdicts(state: Path, s: dict) -> List[dict]:
    """A verdict reached at a look is kept for good: later hours cannot take it back, and cannot add one between looks."""
    path = Path(state) / "verdicts.jsonl"
    have = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()] if path.exists() else []
    seen = {(v["universe"], v["signal"], v["hold_h"], v["kind"], v["look_days"]) for v in have}
    new = []
    for c in s["cells"]:
        for kind, hit in (("BOOK", c.get("book")), ("TIMING", c.get("timing"))):
            look_days = c.get("look_days") if kind == "BOOK" else look(c.get("ic_days", 0))
            key = (c["universe"], c["signal"], c["hold_h"], kind, look_days)
            if hit and key not in seen:
                new.append({"universe": c["universe"], "signal": c["signal"], "hold_h": c["hold_h"], "kind": kind, "look_days": look_days,
                            "t": c.get("look_t_net") if kind == "BOOK" else c.get("look_t_ic"), "side": c.get("look_side"), "at": s["scored"]})
    if new:
        Path(state).mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            for v in new:
                f.write(json.dumps(v) + "\n")
    return have + new


# ------------------------------------------------------------------------------------------------ the hourly step and the table
def score_due(state: Path = STATE, now: Optional[pd.Timestamp] = None) -> bool:
    p = Path(state) / "summary.json"
    if not p.exists():
        return True
    now = now or pd.Timestamp.now(tz="UTC")
    return (now - pd.Timestamp(json.loads(p.read_text(encoding="utf-8"))["scored"])).total_seconds() / 3600 >= SCORE_EVERY_H


def tick(tape: Path = TAPE, state: Path = STATE) -> dict:
    """For the hourly pass: new hours every time, the scores about once a day."""
    out = update(tape, state)
    if score_due(state):
        s = score(state)
        out.update({"scored_days": s.get("days", 0), "candidates": len(s.get("candidates", []))})
    return out


def status_line(state: Path = STATE) -> str:
    p = Path(state) / "summary.json"
    if not p.exists():
        return "Tape lab: not scored yet"
    s = json.loads(p.read_text(encoding="utf-8"))
    cand = s.get("candidates", [])
    nxt = f"first look at {s['next_look']} days" if not s.get("look_days") else (f"next look at {s['next_look']} days" if s.get("next_look") else "all looks done")
    names = "; ".join(f"{v['signal']} {v['universe']} {v['hold_h']}h {v['kind']}" for v in cand)
    return f"Tape lab: {s.get('days', 0)} scored days of tape, {len(FEATURES)} signals, {nxt}. " + (f"Candidates: {names}" if cand else "No verdict yet, and nothing here is evidence before a look")


def table(s: dict, top: int = 15) -> str:
    if not s.get("cells"):
        return "nothing built yet: python -m apex.tape_lab update"
    lines = [f"Tape lab: {s['hours']} hours from {s['first']} to {s['last']}, {s['days']} scored days. Verdicts are read at {', '.join(map(str, CHECKPOINT_DAYS))} days, bar t {T_BAR}.",
             "Running figures below decide nothing." if not s["look_days"] else f"Looks so far: day {s['look_days']}.",
             "", "Books, by running net t (the direction shown is the better one so far):",
             f"{'universe':8} {'signal':11} {'hold':>4} {'side':>5} {'gross bp/d':>10} {'net bp/d':>9} {'t net':>6} {'turn/d':>7} {'days':>4}"]
    for c in sorted(s["cells"], key=lambda c: -c["t_net"])[:top]:
        lines.append(f"{c['universe']:8} {c['signal']:11} {c['hold_h']:>3}h {'long' if c['side'] > 0 else 'short':>5} {c['gross_bp_day']:>10.1f} {c['net_bp_day']:>9.1f} {c['t_net']:>6.2f} {c['turnover_day']:>7.2f} {c['days']:>4}")
    lines += ["", "Timing, 1-hour rank correlation by |t|:", f"{'universe':8} {'signal':11} {'ic':>7} {'t':>6} {'days':>4}"]
    for c in sorted((c for c in s["cells"] if "ic" in c), key=lambda c: -abs(c["t_ic"]))[:top]:
        lines.append(f"{c['universe']:8} {c['signal']:11} {c['ic']:>7.3f} {c['t_ic']:>6.2f} {c['ic_days']:>4}")
    cand = s.get("candidates", [])
    lines += ["", "Candidates: " + ("; ".join(f"{v['signal']} {v['universe']} {v['hold_h']}h {v['kind']} at day {v['look_days']} (t {v['t']:.2f})" for v in cand) if cand else "none")]
    return "\n".join(lines)


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    a.add_argument("what", nargs="?", default="all", choices=["all", "update", "score", "show"])
    x = a.parse_args()
    if x.what in ("all", "update"):
        print(json.dumps(update()))
    if x.what in ("all", "score"):
        print(table(score()))
    if x.what == "show":
        p = STATE / "summary.json"
        print(table(json.loads(p.read_text(encoding="utf-8"))) if p.exists() else "not scored yet")
