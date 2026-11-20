"""whale_exit (cluster 281, docs/HL_EDGE.md section 110): when the ranked wallets leave a coin, what cutting what moves with it would have done.

python -m apex.whale_exit           the table, read only
python -m apex.whale_exit tick      record stack_core's legs, find new events, score the ones whose windows have closed

SHADOW ONLY. It never trades: it holds no venue, no order and no key, and it writes only under state/whale_exit. It reads the wallet book's
snapshots and stack_core's paper book (state/hl_core_exec/stack_core: last_watch.json, paper_venue.json, paper_spot.json) and changes
neither; no stack, the testnet copy or the mainnet pilot reads anything it writes. Network: hourly candles, read only, for scoring.

The owner, 2026-11-20: "a whale account closes, maybe we should close other trades that correlate with it". The rule is section 110's,
registered 2026-11-20 before any of it was computed, and it is followed here as written:
  Event      at the close of hour h, for a crypto perp c with at least MIN_HOLDERS ranked wallets holding it at h-1:
             ranked_pos(h-1) > 0 and ranked_pos(h) <= CUT x ranked_pos(h-1) (the cohort cut half or more of its long in one hour), or
             the mirror for shorts covering half or more. One event per coin per COOLDOWN_H hours.
  Cluster    the coins whose hourly returns over the CORR_DAYS days before h correlate with c's at CORR_MIN or more, c included,
             computed on bars closed by h.
  (a)        the sign-adjusted return of c and of each cluster coin from h+1 to h+24 against the same coin's 24-hour return from hours
             drawn at random in the same week (the control).
  (b)        an overlay on stack_core's paper book: its legs in the cluster on the cohort's side are halved at h+1 for 24 hours, paying
             COST_BP a side on the notional cut and on the notional restored; scored as the change in the book's net return.
  Verdict    at WEEKS weeks from 2026-11-20: CANDIDATE if (b) adds to stack_core's net return with t of T_BAR or more over the events
             and (a) beats its control; otherwise FAILED. CANDIDATE changes nothing by itself: an overlay in any traded book is the
             owner's decision.

How the words are read (fixed here before any event was found; docs/pending/whale_exit.md, no change to the rule):
  - hours are 1-hour bars by their opening time, as the venue labels them. The snapshot of hour h is known at the close of bar h; the cut
    is made at that close and held over bars h+1 to h+24, 24 hours; returns are closes of bar h+24 over bar h.
  - ranked_pos is wallet_book's measure (mean over ranked wallets read, account value $1,000 or more, of position value over account
    value clipped at 3), taken over the ranked wallets read in both hours, so a wallet unread in one hour, or the weekly change of cohort,
    is not read as a cut. MIN_HOLDERS is counted at h-1 on the same wallets.
  - the cluster's candidates are the coins with MIN_HOLDERS ranked holders at h-1 and stack_core's legs at the event; a pair needs
    MIN_CORR_OBS shared hourly returns of the 720.
  - sign: the adjusted return is what cutting the cohort's side earned: minus the return after a long was cut, the return after a short
    was covered. (a) beats its control when the mean over events of (event less control), each event the mean over its cluster's coins,
    is above zero. The control is CONTROL_DRAWS start hours drawn (seeded) from the UTC Monday-to-Monday week of h whose 24-hour windows
    are in the bars; an event is scored once that week's last window has closed.
  - (b) legs: stack_core's legs (perp notional over its equity, as profit_lock reads its book) recorded by this module each hour; the leg
    held over bar b is the last record at or before b's opening, at most LEGS_STALE_H old. t over the events where the overlay cut
    something; an event with nothing to cut is recorded with (b) 0 and acted false. An event with no stack_core record is not in (b).
1 and 4 hour horizons are not recorded: section 110 registered 24 hours only.
"""
from __future__ import annotations

import argparse
import json
import math
import zlib
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

import numpy as np
import pandas as pd

from . import profit_lock, wallet_book
from .fsutil import read_parquet_or_aside, write_parquet

NAME = "whale_exit"
CLUSTER = 281
START = pd.Timestamp("2026-11-20")          # registered that day; no event before it, and the verdict is 12 weeks from it
WALLETS = wallet_book.STATE
CORE = Path("state/hl_core_exec/stack_core")   # stack_exec.STATE_CORE, read only (a test holds the two equal)
STATE = Path("state/whale_exit")
# the registered rule
MIN_HOLDERS = wallet_book.MIN_HOLDERS       # 5
CUT = 0.5
COOLDOWN_H = 24
CORR_DAYS = 30
CORR_MIN = 0.8
HOLD_H = 24
SCALE = 0.5                                 # the overlay halves the legs
COST_BP = 4.5
WEEKS = 12
T_BAR = 2.0
# how its words are read (docstring)
MIN_AV = 1_000.0                            # wallet_book.hour_signals' floor
CLIP = wallet_book.CLIP
MIN_CORR_OBS = 600
CONTROL_DRAWS = 20
SEED = 281_000
LEGS_STALE_H = 3.0
BAR_DAYS = 45                               # a coin's first fetch of hourly candles reaches this far back; later fetches top it up
HOUR = pd.Timedelta(hours=1)


def _now() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC").tz_localize(None)


def _jsonl(path: Path) -> List[dict]:
    if not Path(path).exists():
        return []
    out = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _append(path: Path, rows: List[dict]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, default=str) + "\n")


def _save(path: Path, d: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1, default=str), encoding="utf-8")
    tmp.replace(path)


# ------------------------------------------------------------------------------------------------ events
def ranked_tilts(prev: pd.DataFrame, cur: pd.DataFrame) -> pd.DataFrame:
    """coin x (prev, cur, holders): ranked_pos at h-1 and at h over the ranked wallets read in both hours, and holders at h-1."""
    def ranked(d):
        return d[(d["cohort"] == "ranked") & (d["av"] >= MIN_AV)]
    a, b = ranked(prev), ranked(cur)
    common = sorted(set(a["wallet"]) & set(b["wallet"]))
    if not common:
        return pd.DataFrame(columns=["prev", "cur", "holders"])
    n = len(common)

    def tilt(d):
        h = d[d["wallet"].isin(common) & (d["coin"] != "")]
        return (h["value"] / h["av"]).clip(-CLIP, CLIP).groupby(h["coin"]).sum() / n, h.groupby("coin")["wallet"].nunique()
    p, holders = tilt(a)
    c, _ = tilt(b)
    out = pd.DataFrame({"prev": p, "cur": c.reindex(p.index).fillna(0.0), "holders": holders.reindex(p.index).fillna(0).astype(int)})
    return out.sort_index()


def detect(prev: pd.DataFrame, cur: pd.DataFrame, h: pd.Timestamp, last_event: Dict[str, pd.Timestamp]) -> List[dict]:
    """The registered event on one pair of hours. last_event: each coin's last event hour (updated here)."""
    t = ranked_tilts(prev, cur)
    if not len(t):
        return []
    universe = sorted(t.index[t["holders"] >= MIN_HOLDERS])
    out = []
    for coin in universe:
        p, c = float(t.at[coin, "prev"]), float(t.at[coin, "cur"])
        if p > 0 and c <= CUT * p:
            side = 1
        elif p < 0 and c >= CUT * p:
            side = -1
        else:
            continue
        if coin in last_event and h - last_event[coin] < pd.Timedelta(hours=COOLDOWN_H):
            continue
        last_event[coin] = h
        out.append({"h": str(h), "coin": coin, "side": side, "prev": round(p, 6), "cur": round(c, 6), "holders": int(t.at[coin, "holders"]),
                    "universe": universe})
    return out


def scan(state: Path = STATE, wallets: Path = WALLETS, start: pd.Timestamp = START) -> int:
    """New events from snapshot pairs (h-1, h) with h after the last one scanned. Appended to events.jsonl; never rewritten."""
    state = Path(state)
    mark = state / "scan.json"
    try:
        done = pd.Timestamp(json.loads(mark.read_text(encoding="utf-8"))["through"])
    except (OSError, ValueError, KeyError):
        done = None
    last_event: Dict[str, pd.Timestamp] = {}
    for e in _jsonl(state / "events.jsonl"):
        last_event[e["coin"]] = max(last_event.get(e["coin"], pd.Timestamp.min), pd.Timestamp(e["h"]))
    hours = set(wallet_book.snap_hours(wallets))
    new, through = [], done
    for h in sorted(hours):
        if h < start or (done is not None and h <= done):
            continue
        through = h
        if h - HOUR not in hours:
            continue                                                # an hour missing either side is no pair: no event can be read
        new += detect(pd.read_parquet(wallet_book.snap_path(wallets, h - HOUR)), pd.read_parquet(wallet_book.snap_path(wallets, h)), h, last_event)
    _append(state / "events.jsonl", new)
    if through is not None:
        _save(mark, {"through": str(through)})
    return len(new)


# ------------------------------------------------------------------------------------------------ stack_core's legs
def record_legs(core: Path = CORE, state: Path = STATE) -> dict:
    """stack_core's perp legs as its last paper pass left them, once per pass: notional per coin and equity (profit_lock.read_mark's).
    Reads three files and writes only state/whale_exit/legs.jsonl."""
    mark, why = profit_lock.read_mark(core)
    if mark is None:
        return {"status": why}
    rows = _jsonl(Path(state) / "legs.jsonl")
    if rows and pd.Timestamp(rows[-1]["t"]) >= mark["t"]:
        return {"status": "already recorded", "t": str(mark["t"])}
    try:
        venue = json.loads((Path(core) / "paper_venue.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"status": "paper book unreadable"}
    px, qty = venue.get("px") or {}, venue.get("qty") or {}
    legs = {c: float(q) * float(px[c]) for c, q in sorted(qty.items()) if q and px.get(c)}
    _append(Path(state) / "legs.jsonl", [{"t": str(mark["t"]), "equity": mark["equity"], "legs": legs}])
    return {"status": "ok", "t": str(mark["t"]), "legs": len(legs)}


def legs_at(rows: List[dict], t: pd.Timestamp) -> Optional[dict]:
    """The last legs record at or before t, if it is at most LEGS_STALE_H old."""
    best = None
    for r in rows:
        rt = pd.Timestamp(r["t"])
        if rt <= t and (best is None or rt > pd.Timestamp(best["t"])):
            best = r
    if best is None or t - pd.Timestamp(best["t"]) > pd.Timedelta(hours=LEGS_STALE_H):
        return None
    return best


# ------------------------------------------------------------------------------------------------ bars
def _default_post(body: dict):
    from .hl_data import post
    return post(body)


def refresh_bars(coin: str, now: pd.Timestamp, post: Callable, root: Path) -> Optional[pd.Series]:
    """Closed 1-hour closes of one perp by opening time, topped up from the venue. None when there are none."""
    path = Path(root) / f"{coin.replace(':', '_')}_1h.parquet"
    old = read_parquet_or_aside(path)
    since = old.index[-1] if old is not None and len(old) else now - pd.Timedelta(days=BAR_DAYS)
    rows = post({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1h", "startTime": int(since.timestamp() * 1000), "endTime": int(now.timestamp() * 1000)}}) or []
    new = pd.DataFrame({"close": [float(r["c"]) for r in rows]}, index=pd.to_datetime([int(r["t"]) for r in rows], unit="ms"))
    df = pd.concat([x for x in (old, new) if x is not None and len(x)]) if (old is not None and len(old)) or len(new) else new
    if not len(df):
        return None
    df = df[~df.index.duplicated(keep="last")].sort_index()
    df = df[df.index + HOUR <= now]                                 # closed bars only
    write_parquet(df, path)
    return df["close"]


def cluster(bars: Dict[str, pd.Series], coin: str, h: pd.Timestamp, candidates: Iterable[str]) -> List[str]:
    """coin and every candidate whose hourly returns over the CORR_DAYS days of bars closed by h correlate with coin's at CORR_MIN or more."""
    def rets(c):
        s = bars.get(c)
        if s is None:
            return None
        return s[(s.index > h - pd.Timedelta(days=CORR_DAYS) - HOUR) & (s.index <= h)].pct_change().iloc[1:]
    base = rets(coin)
    out = [coin]
    if base is None or base.count() < MIN_CORR_OBS:
        return out
    for c in sorted(set(candidates) - {coin}):
        r = rets(c)
        if r is None:
            continue
        both = pd.concat([base, r], axis=1).dropna()
        if len(both) >= MIN_CORR_OBS and both.iloc[:, 0].corr(both.iloc[:, 1]) >= CORR_MIN:
            out.append(c)
    return out


def _ret(s: pd.Series, a: pd.Timestamp, b: pd.Timestamp) -> Optional[float]:
    if s is None or a not in s.index or b not in s.index:
        return None
    return float(s[b] / s[a] - 1.0)


def measure_a(bars: Dict[str, pd.Series], ev: dict, coins: List[str]) -> Optional[dict]:
    """(a): per cluster coin, the adjusted 24-hour return after the event less the mean of the same over random starts in the week of h."""
    h, side = pd.Timestamp(ev["h"]), int(ev["side"])
    week = h.normalize() - pd.Timedelta(days=h.dayofweek)
    starts = pd.date_range(week, week + pd.Timedelta(days=7) - HOUR, freq="h")
    per = {}
    for c in coins:
        s = bars.get(c)
        r = _ret(s, h, h + HOLD_H * HOUR)
        if r is None:
            continue
        ok = [u for u in starts if u in s.index and (u + HOLD_H * HOUR) in s.index]
        if not ok:
            continue
        rng = np.random.default_rng(SEED + int(h.timestamp() // 3600) + zlib.crc32(c.encode()))
        draw = rng.choice(len(ok), size=CONTROL_DRAWS, replace=True)
        ctrl = float(np.mean([_ret(s, ok[i], ok[i] + HOLD_H * HOUR) for i in draw]))
        per[c] = {"event": -side * r, "control": -side * ctrl}
    if not per:
        return None
    return {"a": float(np.mean([v["event"] - v["control"] for v in per.values()])), "a_coins": per}


def measure_b(bars: Dict[str, pd.Series], ev: dict, coins: List[str], legs: List[dict]) -> Optional[dict]:
    """(b): the change in stack_core's net return from halving its cluster legs on the cohort's side over bars h+1 to h+24. The legs cut
    are those held at h+1; each hour they are halved at the size stack_core then holds, and restored at the end."""
    h, side = pd.Timestamp(ev["h"]), int(ev["side"])
    first = legs_at(legs, h + HOUR)
    if first is None:
        return None                                                 # stack_core was not recorded at the cut
    chosen = sorted(c for c, n in first["legs"].items() if c in coins and np.sign(n) == side)
    if not chosen:
        return {"b": 0.0, "acted": False, "cut": 0.0, "cost": 0.0, "missing_bars": 0}
    total, missing, cut = 0.0, 0, []
    for k in range(1, HOLD_H + 1):
        b = h + k * HOUR
        rec = legs_at(legs, b)
        if rec is None:
            return None                                             # stack_core was not recorded through the window
        eq = float(rec["equity"])
        mine = {c: float(rec["legs"][c]) for c in chosen if np.sign(rec["legs"].get(c, 0.0)) == side}
        cut.append(sum(abs(n) for n in mine.values()) * SCALE / eq)
        for c, n in mine.items():
            r = _ret(bars.get(c), b - HOUR, b)
            if r is None:
                missing += 1
                continue
            total -= SCALE * n / eq * r
    cost = COST_BP * 1e-4 * (cut[0] + cut[-1])
    return {"b": total - cost, "acted": True, "cut": round(cut[0], 6), "cost": cost, "missing_bars": missing}


def ready_at(ev: dict) -> pd.Timestamp:
    """When an event can be scored: its own window and its week's last control window have closed."""
    h = pd.Timestamp(ev["h"])
    week_end = h.normalize() - pd.Timedelta(days=h.dayofweek) + pd.Timedelta(days=7)
    return max(h + (HOLD_H + 1) * HOUR, week_end - HOUR + (HOLD_H + 1) * HOUR)


def score(now: Optional[pd.Timestamp] = None, state: Path = STATE, post: Callable = _default_post) -> int:
    """Scores every event whose windows have closed and that is not scored yet. Appended to scores.jsonl; a score is never rewritten."""
    now = now if now is not None else _now()
    state = Path(state)
    done = {(s["h"], s["coin"]) for s in _jsonl(state / "scores.jsonl")}
    due = [e for e in _jsonl(state / "events.jsonl") if (e["h"], e["coin"]) not in done and ready_at(e) <= now]
    if not due:
        return 0
    legs = _jsonl(state / "legs.jsonl")
    bars: Dict[str, Optional[pd.Series]] = {}

    def bar(c):
        if c not in bars:
            try:
                bars[c] = refresh_bars(c, now, post, state / "bars")
            except Exception:                                       # a coin the venue does not serve: left out of every cluster
                bars[c] = None
        return bars[c]
    out = []
    for e in due:
        h = pd.Timestamp(e["h"])
        held = legs_at(legs, h + HOUR)
        cands = sorted(set(e.get("universe") or []) | set((held or {}).get("legs", {})) | {e["coin"]})
        got = {c: s for c in cands if (s := bar(c)) is not None}
        coins = cluster(got, e["coin"], h, cands)
        a = measure_a(got, e, coins)
        b = measure_b(got, e, coins, legs)
        out.append({"h": e["h"], "coin": e["coin"], "side": e["side"], "cluster": coins, "scored": str(now),
                    "a": None if a is None else round(a["a"], 6), "a_coins": None if a is None else a["a_coins"],
                    "b": None if b is None else round(b["b"], 6), "acted": None if b is None else b["acted"],
                    "cut": None if b is None else b["cut"], "missing_bars": None if b is None else b["missing_bars"]})
    _append(state / "scores.jsonl", out)
    return len(out)


# ------------------------------------------------------------------------------------------------ verdict
def _t(x: List[float]) -> float:
    n = len(x)
    if n < 2:
        return 0.0
    sd = float(np.std(x, ddof=1))
    return float(np.mean(x) / sd * math.sqrt(n)) if sd > 0 else 0.0


def verdict(scores: List[dict], now: pd.Timestamp, start: pd.Timestamp = START) -> dict:
    a = [s["a"] for s in scores if s.get("a") is not None]
    b = [s["b"] for s in scores if s.get("acted")]
    weeks = max(int((now - start) / pd.Timedelta(days=7)), 0)
    out = {"cluster": CLUSTER, "weeks": weeks, "events_scored": len(scores), "a_events": len(a), "a_mean_bp": round(float(np.mean(a)) * 1e4, 2) if a else None,
           "b_events": len(b), "b_mean_bp": round(float(np.mean(b)) * 1e4, 2) if b else None, "b_t": round(_t(b), 2),
           "b_total": round(float(np.sum(b)), 6) if b else 0.0, "shadow_only": True}
    if weeks < WEEKS:
        out["verdict"] = "COLLECTING"
    else:
        out["verdict"] = "CANDIDATE" if len(b) >= 2 and np.mean(b) > 0 and _t(b) >= T_BAR and a and np.mean(a) > 0 else "FAILED"
    return out


def tick(now: Optional[pd.Timestamp] = None, state: Path = STATE, wallets: Path = WALLETS, core: Path = CORE, post: Callable = _default_post) -> dict:
    """One hourly pass: legs, events, scores, summary. Trades nothing."""
    now = now if now is not None else _now()
    legs = record_legs(core, state)
    found = scan(state, wallets)
    scored = score(now, state, post)
    v = verdict(_jsonl(Path(state) / "scores.jsonl"), now)
    _save(Path(state) / "summary.json", {NAME: v})
    return {"legs": legs.get("status"), "events": found, "scored": scored, "verdict": v["verdict"]}


def status_line(state: Path = STATE) -> str:
    try:
        v = json.loads((Path(state) / "summary.json").read_text(encoding="utf-8"))[NAME]
    except (OSError, ValueError, KeyError):
        return ""
    n = len(_jsonl(Path(state) / "events.jsonl"))
    return (f"whale_exit (shadow, cluster {CLUSTER}): {n} events, {v['events_scored']} scored, overlay acted on {v['b_events']}"
            f" (t {v['b_t']}), week {v['weeks']} of {WEEKS}, {v['verdict']}.")


def main(argv: Optional[Iterable[str]] = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", nargs="?", default="show", choices=["show", "tick"])
    a = ap.parse_args(list(argv) if argv is not None else None)
    if a.cmd == "tick":
        print(json.dumps(tick(), default=str))
    print(status_line() or "No whale_exit record yet.")


if __name__ == "__main__":
    main()
