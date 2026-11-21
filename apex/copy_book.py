"""copy_book: a paper book that mirrors a vetted set of Hyperliquid wallets and vaults, scaled to its own equity, against random wallets.

python -m apex.copy_book            the table, read only
python -m apex.copy_book vet        vet the universe if the last vet is a week old (network: portfolio and fills, read only)
python -m apex.copy_book run        rebuild the book from the recorded snapshots and append finished days (no network)

Paper only. It holds no venue, no order, no key; it reads the wallet book's and the vault book's hourly snapshots and writes only its own
files and two daily records. Nothing a stack, the testnet copy or the mainnet pilot reads is written by it.

Why this is new and what is not rebuilt (docs/HL_EDGE.md, read 2026-11-20):
  cluster 39   wallets ranked by past PnL skill, a long/short rank book: missed t and its beat over random wallets was noise. Not rebuilt:
               nothing here ranks by past return.
  cluster 40   the top five vaults by past return over volatility, deposited in: lost, "choosing vaults this way is dropped". Not rebuilt.
  section 43   "copy-trading bots (mirror one wallet's fills): one wallet is a sample of one". Not rebuilt: this follows a vetted set.
  section 46   whale_follow / whale_edge: the ranked cohort's mean tilt as a daily rank book. Running; not rebuilt.
What is new: a position mirror (each account's own leverage per coin, an hour late, not a rank) of every account that passes risk rules
that do not look at return, an auto-stop on each followed account, and a control of random accounts from the same universe at the same size.

THE RULE (docs/pending/copy_book.md, registered 2026-11-20 before any vet or return was computed)
Universe at a vet: every account read in the newest wallet book snapshot (ranked and big, apex/wallet_book.py) and vault book snapshot (user
  vaults; HLP is left out, it is the venue's market maker and was closed in clusters 38 and 41) with account value of MIN_AV or more.
Vet, every VET_DAYS, using only what is known at the vet:
  history     the account's public PnL history (portfolio, allTime) starts MIN_HISTORY_DAYS or more before the vet, with MIN_POINTS points
  drawdown    worst fall of the PnL-over-account-value curve in the last DD_WINDOW_DAYS at most MAX_DRAWDOWN (PnL, not account value, so a
              deposit or withdrawal is not read as a return: cluster 40's histories were spoiled by exactly that)
  turnover    position changes seen between consecutive recorded hours, valued at the mark, over account value, at most MAX_DAILY_TURNOVER
              a day over the last RECORD_WINDOW_H hours, with MIN_RECORD_HOURS pairs. An account that turns over faster cannot be followed
              an hour late
  one coin    the median hour's largest coin is at most MAX_COIN_SHARE of the account's gross notional (an account that is mostly one coin
              is a bet on that coin, a sample of one); an account flat in every recorded hour is left out (nothing to follow)
  audit       apex/provider_audit.py on the account's fills since MIN_HISTORY_DAYS before the vet: verdict DANGEROUS (martingale sizing or
              a hidden tail) is out. Fills that do not reach back (10,000 in the window) are out too: too active to follow hourly
  Every account that passes is followed, at equal weight. None is ranked.
Book: one sub-book per followed account, each scaled to its share of the book's equity. Each hour t, the sub-book trades to the account's
  signed position value over account value per coin from the snapshot of hour t-1 (clipped at MAX_LEVER per coin, scaled down to MAX_GROSS),
  at the snapshot marks of hour t: one hour of latency, as the snapshots are hourly. An hour with no snapshot of the account trades nothing.
  Every dollar traded pays COST_BP (Hyperliquid's base taker 4.5 bp and 2 bp of slippage, the paper stacks' PaperVenue cost). A change under
  MIN_TRADE of the sub-book's equity is not traded. Funding is not charged (the snapshots carry none); both books carry the same omission.
Auto-stop: a followed account is dropped, and stays dropped, when its sub-book's return since it was followed trails its record's pace (the
  geometric daily return of its PnL curve over the MIN_HISTORY_DAYS before the vet, compounded over the days followed) by more than STOP_GAP.
  Its sub-book closes (paying COST_BP) and its equity is shared equally among the rest.
At each vet the book's equity is shared equally across the new set; accounts leaving close, accounts joining buy their positions, accounts
  staying trade only the change in their share. Each trade pays COST_BP.
Control (copy_random): CONTROL_DRAWS books, each the same number of accounts drawn at random from the same universe at the vet (seeded),
  run the same way with no auto-stop; its daily record is the mean of the draws. So the comparison is the whole rule against no rule.
Bar: forward only from the first whole UTC day after the first vet (never before START). After WEEKS weeks, CANDIDATE if the daily
  difference copy_book less copy_random has a mean above zero with t of T_BAR or more, both after costs; otherwise FAILED. One cluster.
  CANDIDATE changes nothing by itself: any traded copy is a new registration and the owner's decision.

Record: state/fund/hl_shadow/copy_book_daily.parquet and copy_random_daily.parquet (one "net" per finished UTC day, a stored day never
rewritten, the format every shadow book uses), the verdict in state/fund/hl_shadow/copy_book_summary.json, the vets in state/copy_book/vets.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

from . import provider_audit, vault_book, wallet_book

NAME = "copy_book"
CONTROL = "copy_random"
START = pd.Timestamp("2026-11-21")          # registered 2026-11-20; no day before this is scored, and none before the first vet's next day
WALLETS = wallet_book.STATE
VAULTS = vault_book.STATE
STATE = Path("state/copy_book")
SHADOW = Path("state/fund/hl_shadow")       # where every forward book's daily record is kept (hl_scoreboard reads <book>_daily.parquet)
SUMMARY = "copy_book_summary.json"

# universe
MIN_AV = 10_000.0                            # account value in the newest snapshot; below this a position over account value is noise
# vetting: each rule is one constant
VET_DAYS = 7
MIN_HISTORY_DAYS = 60
MIN_POINTS = 10
MAX_DRAWDOWN = 0.30
DD_WINDOW_DAYS = 365
MIN_POINT_AV = 1_000.0                       # a PnL step over an account value below this is not a return
MAX_DAILY_TURNOVER = 1.0
RECORD_WINDOW_H = 168
MIN_RECORD_HOURS = 72
MAX_COIN_SHARE = 0.5
DANGEROUS = "DANGEROUS"                      # provider_audit's verdict for martingale sizing or a hidden tail
# book
MAX_LEVER = wallet_book.CLIP                 # 3, as the wallet book clips each position
MAX_GROSS = 3.0
COST_BP = 6.5                                # taker 4.5 + slippage 2.0, as desk.execution.PaperVenue
MIN_TRADE = 0.001
STOP_GAP = 0.10
# control and bar
CONTROL_DRAWS = 20
SEED = 20_261_120
WEEKS = 8
T_BAR = 2.0
# Audit 2026-11-21 (S05): the verdict waits until the record holds at least this share of the calendar days since `first`. WEEKS counts
# calendar time, so a recorder that stopped (fwd_desk's wallet and vault recorders did on 2026-11-20) left a verdict on whatever days
# were scored: two days gave a CANDIDATE. Stricter only: a full record is judged exactly as registered.
MIN_SCORED_SHARE = 0.9
HOUR = pd.Timedelta(hours=1)
DAY = pd.Timedelta(days=1)


def _now() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC").tz_localize(None)


# ------------------------------------------------------------------------------------------------ snapshots
def _hours(state: Path) -> List[pd.Timestamp]:
    return sorted(pd.Timestamp(f"{p.parent.name} {p.stem}:00") for p in (Path(state) / "snaps").glob("*/*.parquet"))


def hour_frame(hour: pd.Timestamp, wallets: Path = WALLETS, vaults: Path = VAULTS) -> Optional[pd.DataFrame]:
    """Every account read in this hour, both books: acct, kind, av, coin, szi, value. HLP is left out. None when neither book has the hour."""
    parts = []
    w = wallet_book.snap_path(wallets, hour)
    if w.exists():
        d = pd.read_parquet(w)
        parts.append(pd.DataFrame({"acct": d["wallet"].astype(str), "kind": "wallet", "av": d["av"], "coin": d["coin"], "szi": d["szi"], "value": d["value"]}))
    v = vault_book.snap_path(vaults, hour)
    if v.exists():
        d = pd.read_parquet(v)
        d = d[d["group"] != "hlp"]
        parts.append(pd.DataFrame({"acct": d["vault"].astype(str), "kind": "vault", "av": d["av"], "coin": d["coin"], "szi": d["szi"], "value": d["value"]}))
    if not parts:
        return None
    return pd.concat(parts, ignore_index=True)


def marks(f: pd.DataFrame) -> Dict[str, float]:
    """The mark of each coin in the hour: the median of position value over size across every account holding it."""
    h = f[(f["coin"] != "") & (f["szi"] != 0)]
    if not len(h):
        return {}
    px = (h["value"].abs() / h["szi"].abs()).groupby(h["coin"]).median()
    return {c: float(p) for c, p in px.items() if p > 0 and np.isfinite(p)}


def targets(f: pd.DataFrame, accts: Optional[set] = None) -> Dict[str, Dict[str, float]]:
    """Each account's wanted leverage per coin: signed value over account value, clipped at MAX_LEVER, the whole scaled to MAX_GROSS.
    An account read with account value under MIN_POINT_AV wants nothing (it is flat or emptied). accts: only these accounts."""
    if accts is not None:
        f = f[f["acct"].isin(accts)]
    out: Dict[str, Dict[str, float]] = {a: {} for a in f["acct"].unique()}
    g = f[(f["coin"] != "") & (f["av"] >= MIN_POINT_AV)]
    if len(g):
        lev = (g["value"] / g["av"]).clip(-MAX_LEVER, MAX_LEVER).groupby([g["acct"], g["coin"]]).sum()
        gross = lev.abs().groupby(level=0).sum()
        scale = (MAX_GROSS / gross).clip(upper=1.0)
        lev = lev * scale.reindex(lev.index.get_level_values(0)).to_numpy()
        for (a, c), x in lev.items():
            if x:
                out[a][c] = float(x)
    return out


# ------------------------------------------------------------------------------------------------ vetting
def activity(rows: Dict[pd.Timestamp, pd.DataFrame]) -> dict:
    """Turnover a day and the median largest-coin share of one account, from its rows in each recorded hour. Turnover counts pairs of
    consecutive hours that both hold the account: the change in size per coin, valued at the hour's mark, over account value."""
    pairs, turned = 0, 0.0
    shares = []
    for h in sorted(rows):
        g = rows[h]
        av = float(g["av"].iloc[0])
        held = g[g["coin"] != ""]
        gross = float(held["value"].abs().sum())
        if gross > 0:
            shares.append(float(held["value"].abs().groupby(held["coin"]).sum().max()) / gross)
        prev = rows.get(h - HOUR)
        if prev is None or av < MIN_POINT_AV:
            continue
        before = prev[prev["coin"] != ""]
        a = held.groupby("coin")["szi"].sum()
        b = before.groupby("coin")["szi"].sum()
        px = (held["value"].abs() / held["szi"].abs()).groupby(held["coin"]).median()
        px = px.combine_first((before["value"].abs() / before["szi"].abs()).groupby(before["coin"]).median())   # closed this hour: last hour's mark
        d = (a.reindex(px.index, fill_value=0.0) - b.reindex(px.index, fill_value=0.0)).abs() * px
        turned += float(d.sum()) / av
        pairs += 1
    return {"pairs": pairs, "turnover": turned / (pairs / 24.0) if pairs else float("nan"),
            "coin_share": float(np.median(shares)) if shares else float("nan")}


def history(portfolio, at: pd.Timestamp) -> Optional[dict]:
    """The allTime PnL history as of `at`: days since its first point, points, worst drawdown in DD_WINDOW_DAYS, and the record's pace (geometric
    daily return over the last MIN_HISTORY_DAYS). Returns are PnL steps over the account value before them, so deposits do not count."""
    try:
        h = _all_time(portfolio)
    except (TypeError, ValueError, KeyError):
        return None
    if h is None:
        return None
    av = pd.Series({pd.Timestamp(int(t), unit="ms"): float(x) for t, x in h["av"]}).sort_index()
    pnl = pd.Series({pd.Timestamp(int(t), unit="ms"): float(x) for t, x in h["pnl"]}).sort_index()
    av, pnl = av[av.index <= at], pnl[pnl.index <= at]
    if len(pnl) < 2:
        return None
    base = av.reindex(pnl.index, method="ffill").shift(1)
    r = (pnl.diff() / base).where(base >= MIN_POINT_AV).dropna()
    win = r[r.index >= at - pd.Timedelta(days=DD_WINDOW_DAYS)]
    eq = (1 + win).cumprod()
    dd = float((1 - eq / eq.cummax().clip(lower=1.0)).max()) if len(eq) else 0.0
    recent = r[r.index >= at - pd.Timedelta(days=MIN_HISTORY_DAYS)]
    growth = float((1 + recent).prod())
    pace = growth ** (1.0 / MIN_HISTORY_DAYS) - 1.0 if growth > 0 else -1.0
    return {"days": float((at - pnl.index[0]) / DAY), "points": int(len(win)), "dd": dd, "pace": pace}


def _all_time(portfolio) -> Optional[dict]:
    from .hl_data import _history                              # the parser cluster 39's download used
    return _history(portfolio or [])


def _default_post(body: dict):
    from .hl_data import post
    return post(body)


def _default_fills(acct: str, start_ms: int):
    from .hl_data import fills
    return fills(acct, start_ms)


def vet_files(state: Path = STATE) -> List[Path]:
    return sorted((Path(state) / "vets").glob("*.json"))


def vet_due(state: Path = STATE, now: Optional[pd.Timestamp] = None) -> bool:
    now = now if now is not None else _now()
    files = vet_files(state)
    return not files or now - pd.Timestamp(files[-1].stem.replace("_", " ")) >= pd.Timedelta(days=VET_DAYS)


def vet(now: Optional[pd.Timestamp] = None, state: Path = STATE, wallets: Path = WALLETS, vaults: Path = VAULTS,
        post: Callable = _default_post, fills: Callable = _default_fills) -> dict:
    """One vet, written whole to state/copy_book/vets/<YYYY-MM-DD_HH>.json. Uses snapshots of hours up to the vet's and the venue's answers at
    the vet. Network reads only: portfolio for accounts that pass the snapshot rules, fills for those that pass the history rules."""
    now = now if now is not None else _now()
    stamp = now.floor("h")
    hours = [h for h in sorted(set(_hours(wallets)) | set(_hours(vaults))) if h <= stamp]
    if not hours:
        return {"status": "no snapshot yet"}
    window = [h for h in hours if h > stamp - pd.Timedelta(hours=RECORD_WINDOW_H)]
    frames = {}
    for h in window:
        f = hour_frame(h, wallets, vaults)
        if f is not None:
            frames[h] = f
    if not frames:
        return {"status": "no snapshot in the last week"}
    newest = []                                                     # each book's newest snapshot: one book may have missed the last hour
    for kind in ("wallet", "vault"):
        h = max((h for h, f in frames.items() if (f["kind"] == kind).any()), default=None)
        if h is not None:
            newest.append(frames[h][frames[h]["kind"] == kind])
    last = pd.concat(newest, ignore_index=True)
    universe = sorted(last.loc[last["av"] >= MIN_AV, "acct"].unique().tolist())
    per: Dict[str, Dict[pd.Timestamp, pd.DataFrame]] = {}
    for h, f in frames.items():
        for a, g in f[f["acct"].isin(universe)].groupby("acct", sort=False):
            per.setdefault(a, {})[h] = g
    reasons: Dict[str, str] = {}
    record: Dict[str, float] = {}
    ok: List[str] = []
    for a in universe:
        act = activity(per.get(a, {}))
        if act["pairs"] < MIN_RECORD_HOURS:
            reasons[a] = f"recorded {act['pairs']} hour pairs, under {MIN_RECORD_HOURS}"
        elif not np.isfinite(act["coin_share"]):
            reasons[a] = "flat in every recorded hour"
        elif act["turnover"] > MAX_DAILY_TURNOVER:
            reasons[a] = f"turnover {act['turnover']:.2f} a day, over {MAX_DAILY_TURNOVER}"
        elif act["coin_share"] > MAX_COIN_SHARE:
            reasons[a] = f"largest coin {act['coin_share']:.0%} of gross, over {MAX_COIN_SHARE:.0%}"
        else:
            ok.append(a)
    passed: List[str] = []
    for a in ok:
        try:
            h = history(post({"type": "portfolio", "user": a}), now)
        except Exception as e:                                      # one account unread does not stop the vet; it is not followed
            reasons[a] = f"history unread ({type(e).__name__})"
            continue
        if h is None:
            reasons[a] = "no PnL history"
        elif h["days"] < MIN_HISTORY_DAYS or h["points"] < MIN_POINTS:
            reasons[a] = f"history {h['days']:.0f} days and {h['points']} points, under {MIN_HISTORY_DAYS} and {MIN_POINTS}"
        elif h["dd"] > MAX_DRAWDOWN:
            reasons[a] = f"drawdown {h['dd']:.0%}, over {MAX_DRAWDOWN:.0%}"
        else:
            record[a] = h["pace"]
            passed.append(a)
    followed: List[str] = []
    for a in passed:
        try:
            fl = fills(a, int((now - pd.Timedelta(days=MIN_HISTORY_DAYS)).timestamp() * 1000))
        except Exception as e:
            reasons[a] = f"fills unread ({type(e).__name__})"
            continue
        if fl is None:
            reasons[a] = "fills do not reach back: too active to follow hourly"
            continue
        f, start = provider_audit.from_hl_fills(fl)
        verdict = provider_audit.audit(f, start)["verdict"] if len(f) else "CANNOT JUDGE"
        if verdict == DANGEROUS:
            reasons[a] = "provider audit: DANGEROUS"
            continue
        followed.append(a)
    rng = np.random.default_rng(SEED + int(stamp.timestamp() // 3600))
    k = len(followed)
    draws = [sorted(rng.choice(universe, size=k, replace=False).tolist()) for _ in range(CONTROL_DRAWS)] if k else [[] for _ in range(CONTROL_DRAWS)]
    out = {"stamp": str(stamp), "universe": universe, "followed": followed, "record": {a: record[a] for a in followed},
           "random": draws, "reasons": reasons, "kind": {a: str(last.loc[last["acct"] == a, "kind"].iloc[0]) for a in universe}}
    p = Path(state) / "vets" / f"{stamp:%Y-%m-%d_%H}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, indent=1), encoding="utf-8")
    tmp.replace(p)                                                  # a vet appears whole or not at all
    return {"status": "ok", "stamp": str(stamp), "universe": len(universe), "followed": k}


def load_vets(state: Path = STATE) -> List[dict]:
    out = []
    for p in vet_files(state):
        try:
            v = json.loads(p.read_text(encoding="utf-8"))
            v["stamp"] = pd.Timestamp(v["stamp"])
            out.append(v)
        except (OSError, ValueError, KeyError):
            continue
    return out


# ------------------------------------------------------------------------------------------------ the book
def sub_book(acct: str, grid: List[pd.Timestamp], start: pd.Timestamp, px: Dict[pd.Timestamp, Dict[str, float]],
             want: Dict[pd.Timestamp, Dict[str, Dict[str, float]]]) -> Tuple[Dict[pd.Timestamp, float], Dict[pd.Timestamp, float]]:
    """One account followed with unit equity from `start`: (return each grid hour, gross leverage held after the hour's trade).
    Hour t marks the holdings at t's marks, then trades to the account's position at hour t-1 at those marks, paying COST_BP."""
    e, n, last = 1.0, {}, {}
    ret, gross = {}, {}
    for t in grid:
        if t < start:
            continue
        p = px.get(t, {})
        e0 = e
        for c in list(n):
            if c in p and c in last:
                move = n[c] * (p[c] / last[c] - 1.0)
                e += move
                n[c] += move
        last.update({c: p[c] for c in n if c in p})
        tg = want.get(t - HOUR, {}).get(acct) if (t - HOUR) in want else None
        if tg is not None and e > 0:
            for c in sorted(set(n) | set(tg)):
                if c not in p:
                    continue                                        # no mark this hour: it is traded when one comes
                goal = e * tg.get(c, 0.0)
                d = goal - n.get(c, 0.0)
                if abs(d) >= MIN_TRADE * e or (goal == 0.0 and c in n):
                    e -= abs(d) * COST_BP * 1e-4
                    if goal:
                        n[c] = goal
                        last[c] = p[c]
                    else:
                        n.pop(c, None)
        if e <= 0:                                                  # wiped out: the sub-book is gone
            e, n = 0.0, {}
        ret[t] = e / e0 - 1.0 if e0 > 0 else 0.0
        gross[t] = sum(abs(x) for x in n.values()) / e if e > 0 else 0.0
    return ret, gross


def run_book(grid: List[pd.Timestamp], periods: List[Tuple[pd.Timestamp, List[str], Dict[str, float]]], subs: Dict[str, Tuple[dict, dict]],
             stop: bool) -> Tuple[pd.Series, List[dict]]:
    """The book's equity at each grid hour. periods: (first hour, members, record pace per member). Equity 1.0 before the first period."""
    cost = COST_BP * 1e-4
    E = pd.Series(1.0, index=pd.DatetimeIndex(grid), dtype=float)
    e: Dict[str, float] = {}
    joined: Dict[str, Tuple[pd.Timestamp, float]] = {}            # member: (followed since, growth since)
    pace: Dict[str, float] = {}
    stopped: set = set()
    cash, events = 1.0, []
    starts = {p[0]: p for p in periods}
    for t in grid:
        for m in list(e):                                           # the hour's return on what each member holds
            r = subs[m][0].get(t, 0.0)
            e[m] *= 1.0 + r
            since, g = joined[m]
            joined[m] = (since, g * (1.0 + r))
        gross = lambda m: subs[m][1].get(t, 0.0)
        if t in starts:
            _, members, rec = starts[t]
            members = [m for m in members if m not in stopped]
            for m in [m for m in e if m not in members]:            # leaving: close
                cash += e.pop(m) * (1.0 - gross(m) * cost)
                joined.pop(m, None)
            total = cash + sum(e.values())
            share = total / len(members) if members else 0.0
            cash = total if not members else 0.0
            for m in members:
                if m in e:                                          # staying: trade only the change in its share
                    e[m] = share - abs(share - e[m]) * gross(m) * cost
                else:                                               # joining: buy its positions as they stand after this hour
                    e[m] = share * (1.0 - gross(m) * cost)
                    joined[m] = (t, 1.0)
                pace[m] = float(rec.get(m, 0.0))
        if stop:
            for m in sorted(e):
                since, g = joined[m]
                days = (t - since) / DAY
                expect = (1.0 + pace[m]) ** days - 1.0 if pace[m] > -1.0 else -1.0
                if g - 1.0 < expect - STOP_GAP:
                    freed = e.pop(m) * (1.0 - gross(m) * cost)
                    joined.pop(m)
                    stopped.add(m)
                    events.append({"t": str(t), "acct": m, "live": round(g - 1.0, 4), "record": round(expect, 4)})
                    rest = sorted(e)
                    if rest:
                        for r_ in rest:
                            e[r_] += freed / len(rest) * (1.0 - gross(r_) * cost)
                    else:
                        cash += freed
        E[t] = cash + sum(e.values())
    return E, events


def daily(E: pd.Series, first: pd.Timestamp, last_hour: pd.Timestamp) -> pd.Series:
    """One net return per finished UTC day from `first`: equity at the day's last recorded hour over the day before's. A day is finished
    once an hour of the next day has been recorded. A day with no recorded hour has no mark and returns 0."""
    if not len(E):
        return pd.Series(dtype=float, name="net")
    close = E.groupby(E.index.floor("D")).last()
    done = last_hour.floor("D")                                     # days before it are finished
    days = pd.date_range(first - DAY, done - DAY, freq="D")
    if len(days) < 2:
        return pd.Series(dtype=float, name="net")
    close = close.reindex(close.index.union(days)).sort_index().ffill().fillna(1.0).reindex(days)
    return (close / close.shift(1) - 1.0).iloc[1:].rename("net")


def build(state: Path = STATE, wallets: Path = WALLETS, vaults: Path = VAULTS) -> Optional[dict]:
    """The copy book and its control from the vets and snapshots, in memory. None before the first vet."""
    vets = load_vets(state)
    if not vets:
        return None
    hours = sorted(set(_hours(wallets)) | set(_hours(vaults)))
    grid = [h for h in hours if h > vets[0]["stamp"]]
    if not grid:
        return None
    needed = {m for v in vets for m in list(v["followed"]) + [m for d in (v.get("random") or []) for m in d]}
    px: Dict[pd.Timestamp, Dict[str, float]] = {}
    want: Dict[pd.Timestamp, Dict[str, Dict[str, float]]] = {}
    for h in [grid[0] - HOUR] + grid:
        f = hour_frame(h, wallets, vaults)
        if f is not None:
            px[h], want[h] = marks(f), targets(f, needed)
    periods_copy, periods_rand = [], [[] for _ in range(CONTROL_DRAWS)]
    first_need: Dict[str, pd.Timestamp] = {}
    for v in vets:
        at = next((h for h in grid if h > v["stamp"]), None)
        if at is None:
            continue
        periods_copy.append((at, list(v["followed"]), dict(v.get("record") or {})))
        for i, d in enumerate((v.get("random") or [])[:CONTROL_DRAWS]):
            periods_rand[i].append((at, list(d), {}))
        for m in list(v["followed"]) + [m for d in (v.get("random") or []) for m in d]:
            first_need[m] = min(first_need.get(m, at), at)
    subs = {m: sub_book(m, grid, s, px, want) for m, s in sorted(first_need.items())}
    E, stops = run_book(grid, periods_copy, subs, stop=True)
    first = max(START, periods_copy[0][0].ceil("D")) if periods_copy else START
    copy = daily(E, first, grid[-1])
    rand = [daily(run_book(grid, p, subs, stop=False)[0], first, grid[-1]) for p in periods_rand if p]
    control = pd.concat(rand, axis=1).mean(axis=1).rename("net") if rand else copy * 0.0
    return {"copy": copy, "control": control, "stops": stops, "first": first, "vets": vets, "last_hour": grid[-1]}


# ------------------------------------------------------------------------------------------------ record and verdict
def append_days(path: Path, new: pd.Series) -> pd.Series:
    """As xyz_shadow.append_days: a stored day stays as stored, only later days are added."""
    path = Path(path)
    if path.exists():
        old = pd.read_parquet(path)["net"]
        new = pd.concat([old, new[new.index > old.index.max()]]) if len(old) else new
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    new.to_frame("net").to_parquet(tmp)
    tmp.replace(path)
    return new


def keep(path: Path, new: pd.Series) -> pd.Series:
    """The stored record with any newly finished days added; nothing is written while there is no finished day."""
    if len(new):
        return append_days(path, new)
    return pd.read_parquet(path)["net"] if Path(path).exists() else new


def verdict(copy: pd.Series, control: pd.Series, first: pd.Timestamp, now: pd.Timestamp) -> dict:
    """The registered bar: after WEEKS weeks, the mean daily difference copy less control above zero with t of T_BAR or more."""
    diff = (copy - control.reindex(copy.index)).dropna()
    weeks = max(int((now - first) / pd.Timedelta(days=7)), 0)
    n = int(len(diff))
    sd = float(diff.std(ddof=1)) if n > 1 else 0.0
    t = float(diff.mean() / sd * math.sqrt(n)) if sd > 0 else 0.0
    out = {"weeks": weeks, "days": n, "mean_diff_bp": round(float(diff.mean()) * 1e4, 2) if n else 0.0, "t": round(t, 2),
           "total_copy": round(float((1 + copy).prod() - 1), 4) if len(copy) else 0.0,
           "total_control": round(float((1 + control).prod() - 1), 4) if len(control) else 0.0}
    need = int(math.ceil(MIN_SCORED_SHARE * 7 * WEEKS))
    if weeks < WEEKS:
        out["verdict"] = "COLLECTING"
    elif n < need:                                                  # a gap in the record is not evidence: wait, and say why
        out["verdict"] = "COLLECTING"
        out["note"] = f"{n} scored days of the {need} needed ({MIN_SCORED_SHARE:.0%} of {7 * WEEKS}): no verdict on a short record"
    else:
        out["verdict"] = "CANDIDATE" if n > 1 and diff.mean() > 0 and t >= T_BAR else "FAILED"
    return out


def run(now: Optional[pd.Timestamp] = None, state: Path = STATE, wallets: Path = WALLETS, vaults: Path = VAULTS, shadow: Path = SHADOW) -> dict:
    """Rebuild from the record and append finished days. No network, no order."""
    now = now if now is not None else _now()
    b = build(state, wallets, vaults)
    if b is None:
        return {"status": "waiting for the first vet"}
    copy = keep(Path(shadow) / f"{NAME}_daily.parquet", b["copy"])
    control = keep(Path(shadow) / f"{CONTROL}_daily.parquet", b["control"])
    v = verdict(copy, control, b["first"], now)
    last = b["vets"][-1]
    summary = {NAME: {**v, "first_day": str(b["first"].date()), "followed": len(last["followed"]), "universe": len(last["universe"]),
                      "stopped": b["stops"], "vet": str(last["stamp"]), "funding": "not charged", "paper_only": True},
               CONTROL: {"verdict": "CONTROL", "draws": CONTROL_DRAWS, "total": v["total_control"]}}
    p = Path(shadow) / SUMMARY
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(summary, indent=1, default=str), encoding="utf-8")
    tmp.replace(p)
    return {"status": "ok", "days": len(copy), "verdict": v["verdict"], "followed": len(last["followed"]), "stopped": len(b["stops"])}


def status_line(shadow: Path = SHADOW) -> str:
    try:
        s = json.loads((Path(shadow) / SUMMARY).read_text(encoding="utf-8"))[NAME]
    except (OSError, ValueError, KeyError):
        return ""
    return (f"Copy book (paper): {s['days']} days from {s['first_day']}, {s['followed']} accounts followed of {s['universe']}, "
            f"{len(s['stopped'])} stopped; {s['total_copy']:+.2%} against random {s['total_control']:+.2%}, t {s['t']}, {s['verdict']}.")


def main(argv: Optional[Iterable[str]] = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", nargs="?", default="show", choices=["show", "vet", "run"])
    a = ap.parse_args(list(argv) if argv is not None else None)
    if a.cmd == "vet":
        print(json.dumps(vet() if vet_due() else {"status": "not due"}, default=str))
    elif a.cmd == "run":
        print(json.dumps(run(), default=str))
    print(status_line() or "No copy book record yet.")


if __name__ == "__main__":
    main()
