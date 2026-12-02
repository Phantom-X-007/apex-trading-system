"""Forward paper records of the 2026-11-21 audit's forward-only ideas, so they build evidence from the day each is switched on.

    python -m apex.fund.paper_ideas show                 one status line per book
    python -m apex.fund.paper_ideas enable <name>        switches one on (state/fund/paper_ideas/ENABLED_<name>); OFF until then
    python -m apex.fund.paper_ideas run                  one hourly pass of every book that is on (scripts/fund_tick.py: docs/pending/ideas_fwd_wiring.md)

The books (registrations: docs/pending/audit_pilot_twin.md, audit_carry_sameday.md, audit_carry_glide_late.md, "Forward rules" at the end of each):
  pilot_twin        the mainnet pilot's own book (state/mainnet/config.json through mainnet.run_kwargs and stack_exec.run) on a paper venue
                    that refuses what the live venue refuses. apex/fund/pilot_twin.py.
  carry_sameday     the live carry with its day-late Binance signal replaced by the same-day Binance rate, read from Hyperliquid's own
                    predictedFundings reply (venue_recorder's bin_rate, recorded from 2026-11-21). Beside it the live Monday form and the
                    same predicted signal one day late (the control).
  carry_glide_late  cluster 130's daily rebuild with a 25 % glide, on the live day-late signal. Beside it the live Monday form and the
                    seven-tranche book.

Why: the audit (docs/audit/parts/strategies.md, S01 and ideas 1, 3, 7) found the pilot has no record at its own size and shape, and that the
carry ideas with any promise can only be judged forward, every historical date having been seen for carry.

PAPER ONLY. Nothing here sends an order, reads a key, or writes a file any runner, target file or risk limit reads. The carry books read
hl_shadow's caches (data/hl/live) and the funding recorder's files without writing to either: they never call hl_shadow.refresh_carry, which
would rewrite the live signal's inputs. The one network read is the venue's public coin list (meta), and a failed read is not fatal.

Records (state/fund/paper_ideas/):
  <book>_daily.parquet        one row per finished UTC day from the book's first scored day, `net` plus carry_score's parts; a stored day is
                              never rewritten (hl_shadow.save_daily, the format every forward book uses). Comparators: <book>_<comparator>_daily.parquet.
  <book>_start.json           written once, at the first pass after the switch: when it was switched on, the first scored day, the read and
                              decision dates. Never rewritten, so switching off and on again continues the record rather than restarting it.
  summary.json                the last pass of every book; status lines read it.
Accounting (the carry books): hl_shadow.carry_score, net of the tiered taker cost (4.5 bp plus 2 bp on the ten largest, 6 bp on the rest) and
Hyperliquid funding as settled, at 1x (hl_edge.RISK_UNIT). A weight decided at day t's close earns t+1. The book enters at the close of its
entry day: that entry's cost is charged on the first scored day, so the record starts from flat and pays to get in.
"""
from __future__ import annotations

import argparse
import gzip
import json
import math
import zlib
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from ..fsutil import write_durable

STATE = Path("state/fund/paper_ideas")
LIVE = Path("data/hl/live")                         # hl_shadow.LIVE: its caches, read only
VENUES = Path("data/venues/funding/hyperliquid")     # venue_recorder.ROOT / "hyperliquid"
FUNDING_RAW = Path("data/funding_raw")              # Binance's settled rates per settlement (python -m apex.cap_switch download), for phase A
NAMES = ("pilot_twin", "carry_sameday", "carry_glide_late", "netted_pilot_twin")

READ_WEEKS = 26                  # the carry books are read at 26 weeks and decide nothing then (the drafts)
DECIDE_WEEKS = 52                # and decide on their first 52 weeks (364 scored days)
NW_LAG = 7                       # Newey-West lag for the paired daily difference: positions are held about a week
NW_T = 2.0
GLIDE = 0.25                     # hl_pool.trade_slowly's rule at 0.25 (cluster 130)
SAMEDAY_DAYS = 7                 # complete days of recorded Binance predictions before the same-day signal is whole (the 7-day sum)
MAX_LEAD_H = 2.0                 # the last prediction read before a settlement counts for it only if read within this long before it
BINANCE_DEFAULT_H = 8            # venue_recorder.BINANCE_DEFAULT_H
PHASE_A_DAYS = 28                # audit_carry_sameday.md phase A: 28 compared days
PHASE_A_RHO = 0.95               # rank correlation of predicted and settled 7-day sums, on every one of those days
PHASE_A_COVER = 0.90             # share of the carry's coins with a complete predicted day
MIN_NAMES = 15                   # hl_edge.MIN_NAMES: fewer coins cannot form two thirds
HOLD_BACK_DAYS = 3               # newest days carry_score holds back (a price or funding not yet fetched) before that is reported as a fault


# ------------------------------------------------------------------------------------------------ the switch and the start record
def flag(name: str, state: Path = STATE) -> Path:
    return Path(state) / f"ENABLED_{name}"


def enabled(name: str, state: Path = STATE) -> bool:
    return flag(name, state).exists()


def _now() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC").tz_localize(None)


def _naive(t) -> pd.Timestamp:
    t = pd.Timestamp(t)
    return t.tz_convert("UTC").tz_localize(None) if t.tzinfo is not None else t


def enable(name: str, state: Path = STATE, now: Optional[pd.Timestamp] = None) -> Path:
    """Writes the switch with the time it was thrown. An existing switch is left as it is (its time is the record's start)."""
    if name not in NAMES:
        raise ValueError(f"unknown book {name!r}: one of {', '.join(NAMES)}")
    p = flag(name, state)
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text((now or _now()).isoformat(timespec="seconds"), encoding="utf-8")
    return p


def switched_on(name: str, state: Path = STATE) -> Optional[pd.Timestamp]:
    """When the switch was thrown: the time written in it, else the file's own modification time (a switch made by hand with no text)."""
    p = flag(name, state)
    if not p.exists():
        return None
    try:
        return _naive(p.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return pd.Timestamp(p.stat().st_mtime, unit="s")


def start_record(name: str, state: Path = STATE, read_weeks: int = READ_WEEKS, decide_weeks: Optional[int] = DECIDE_WEEKS) -> dict:
    """The record's start, written once at the first pass after the switch and never rewritten: switched on at T, first scored day the UTC
    day after T, read and decision dates from that day (decide_weeks None: a record that decides nothing). carry_sameday's first scored day
    can come later, when its data is whole; its summary says which day that is."""
    p = Path(state) / f"{name}_start.json"
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    on = switched_on(name, state)
    if on is None:
        raise ValueError(f"{name} is not switched on")
    first = on.floor("D") + pd.Timedelta(days=1)
    rec = {"book": name, "switched_on": on.isoformat(timespec="seconds"), "first_day": str(first.date()),
           "read_on": str((first + pd.Timedelta(weeks=read_weeks)).date()),
           "decide_on": str((first + pd.Timedelta(weeks=decide_weeks)).date()) if decide_weeks else None}
    write_durable(p, rec)
    return rec


# ------------------------------------------------------------------------------------------------ statistics
def sharpe(r: pd.Series) -> float:
    r = r.dropna()
    sd = r.std(ddof=1) if len(r) > 1 else 0.0
    return float(r.mean() / sd * math.sqrt(365)) if sd and sd > 0 else 0.0


def newey_west_t(x: pd.Series, lag: int = NW_LAG) -> float:
    """t of the mean of x with Bartlett-weighted autocovariances to `lag` (positions held a week make daily differences overlap)."""
    x = pd.Series(x).dropna().to_numpy(dtype=float)
    n = len(x)
    if n < lag + 2:
        return 0.0
    e = x - x.mean()
    s = float(e @ e) / n
    for k in range(1, lag + 1):
        s += 2 * (1 - k / (lag + 1)) * float(e[k:] @ e[:-k]) / n
    return float(x.mean() / math.sqrt(s / n)) if s > 0 else 0.0


# ------------------------------------------------------------------------------------------------ the live carry's inputs, from hl_shadow's caches (read only)
def _read(path: Path) -> Optional[pd.DataFrame]:
    try:
        return pd.read_parquet(path)
    except Exception:                                        # a torn cache: hl_shadow moves it aside and rebuilds it on its own next run
        return None


def read_universes(folder: Path, index: pd.DatetimeIndex, columns) -> pd.DataFrame:
    """hl_shadow.carry_universes' frozen lists, read only: a day with no file has no list (no signal), never one made up here."""
    mask = pd.DataFrame(False, index=index, columns=columns)
    for day in index:
        p = Path(folder) / f"{day:%Y-%m-%d}.json"
        if not p.exists():
            continue
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        cols = mask.columns.intersection(rec.get("coins") or [])
        mask.loc[day, cols] = True
    return mask


def live_carry_inputs(now: pd.Timestamp, root: Path = LIVE, fetch: Optional[Callable] = None) -> Dict[str, object]:
    """What hl_shadow.refresh_carry returns, rebuilt from its caches with no write and no fetch but the venue's coin list:
    P (daily close), V (USD volume), F (Hyperliquid funding per day, 24 settlements or NaN), B (Binance funding per day rebuilt from the
    premium files), membership (the frozen lists), listed (None when the list cannot be read), signal (the live form: minus the 7-day sum,
    known a day late). Coins whose Binance ticker is another market (premium/identity.json says so) carry no premium signal, as there."""
    from .hl_shadow import funding_daily, rebuild_funding
    root = Path(root)
    today = now.floor("D")
    close, vol = {}, {}
    for p in sorted((root / "d1").glob("*.parquet")):
        d = _read(p)
        if d is None or not len(d):
            continue
        d = d[d.index < today]                              # closed days only, as hl_shadow._candles keeps them
        if len(d):
            close[p.stem], vol[p.stem] = d["c"].astype(float), (d["c"] * d["v"]).astype(float)
    if not close:
        raise ValueError(f"no daily candles under {root / 'd1'}")
    P, V = pd.concat(close, axis=1).sort_index(), pd.concat(vol, axis=1).sort_index()
    membership = read_universes(root / "carry_universes", P.index, P.columns)
    try:
        ident = json.loads((root / "premium" / "identity.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        ident = {}
    other = {c for c, e in ident.items() if isinstance(e, dict) and e.get("ok") is False}
    sig = {}
    for c in P.columns:
        if c in other:
            continue
        have = _read(root / "premium" / f"{c}.parquet")
        if have is not None and len(have):
            sig[c] = rebuild_funding(have["p"])
    B = pd.concat(sig, axis=1).reindex(P.index) if sig else pd.DataFrame(index=P.index)
    listed = None
    if fetch is not None:
        try:
            listed = sorted(u["name"] for u in fetch({"type": "meta"})["universe"] if not u.get("isDelisted"))
        except Exception:                                    # requests and the reply raise many types: the trailing-rows rule decides a stop
            listed = None
    F = {}
    for c in P.columns:
        f = _read(root / "funding" / f"{c}.parquet")
        if f is None or not len(f):
            F[c] = pd.Series(dtype=float)
            continue
        f = f["rate"].astype(float)
        F[c] = funding_daily(f)
        last = P[c].last_valid_index()
        if listed is not None and c not in listed and last is not None and not np.isfinite(F[c].get(last, np.nan)):
            day = f[f.index.floor("D") == last]              # as refresh_carry: a delisted coin's last priced day pays what the venue settled
            F[c] = pd.concat([F[c].drop(last, errors="ignore"), pd.Series([float(day.groupby(day.index.floor("h")).last().sum())], index=[last])]).sort_index()
    F = pd.concat(F, axis=1).reindex(index=P.index, columns=P.columns)
    if listed is not None:
        P.attrs["listed"] = listed
    known = B.rolling(7, min_periods=5).sum().shift(1)       # refresh_carry's line: at a day's close that day's premium file is not out yet
    return {"P": P, "V": V * 1.0, "F": F, "B": B, "membership": membership, "listed": listed,
            "signal": (-known).reindex(columns=P.columns).where(membership)}


# ------------------------------------------------------------------------------------------------ books: pure functions of the inputs
def daily_target(signal: pd.DataFrame, P: pd.DataFrame, V: pd.DataFrame, top: int = 50, floor: float = 5e5) -> pd.DataFrame:
    """The full carry target computed at every close: hl_shadow.carry_weights' own lines without its weekday step (cluster 130's daily
    rebuild). carry_weights(days=(0,)) is this on Mondays held through the week (tested)."""
    from ..hl_edge import RISK_UNIT, balanced, delist_mask, universe
    elig, _ = universe(V, top, floor)
    dvol = np.log(P).diff().rolling(30, min_periods=10).std()
    w = (balanced(signal.where(elig)) / dvol).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    w = w.div((w.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0) * RISK_UNIT
    return w.fillna(0.0).where(delist_mask(P, True), 0.0)


def glide(target: pd.DataFrame, P: pd.DataFrame, lam: float = GLIDE) -> pd.DataFrame:
    """h_t = h_(t-1) + lam (target_t - h_(t-1)), hl_pool.trade_slowly's rule, with the forward delisting rule (a coin with no price that day
    is closed, hl_edge.delist_mask(P, True)) in place of trade_slowly's look at the NEXT day's price, which zeroes the newest day forward."""
    t = target.reindex_like(P).fillna(0.0).to_numpy()
    have = P.notna().to_numpy()
    w = np.zeros(t.shape)
    now = np.zeros(t.shape[1])
    for i in range(t.shape[0]):
        now = (1 - lam) * now + lam * t[i]
        now[~have[i]] = 0.0
        w[i] = now
    return pd.DataFrame(w, index=P.index, columns=P.columns)


def forward_score(w: pd.DataFrame, d: Dict[str, object], entry: pd.Timestamp) -> pd.DataFrame:
    """carry_score of a book that is flat until the close of `entry` and holds w from then: rows from the day after `entry`, the entry's cost
    folded into the first of them. A day carry_score holds back (a missing newest price or funding) is dropped with every day after it."""
    from .hl_shadow import carry_score
    P, V, F = d["P"], d["V"], d["F"]
    w0 = w.reindex_like(P).fillna(0.0).copy()
    w0.loc[w0.index < entry] = 0.0
    end, held_back = P.index.max(), None
    for _ in range(HOLD_BACK_DAYS + 1):                      # the newest days wait on a fetch: scored without them, never filled
        try:
            sc = carry_score(w0.loc[:end], P.loc[:end], V.loc[:end], F.loc[:end], start=entry, listed=d.get("listed"))
            break
        except ValueError as e:
            held_back = e
            end -= pd.Timedelta(days=1)
            if end <= entry:
                return pd.DataFrame(columns=["gross", "fund", "cost", "gross_exposure", "net"], dtype=float)
    else:                                                    # older than a fetch: a hole in the record, said, not skipped over
        raise ValueError(f"held back for more than {HOLD_BACK_DAYS} days: {held_back}")
    if entry not in sc.index:
        return sc.iloc[:0]
    first = sc.loc[entry]
    out = sc.loc[sc.index > entry].copy()
    if len(out):
        out.iloc[0, out.columns.get_loc("cost")] += float(first["cost"])
        out.iloc[0, out.columns.get_loc("net")] += float(first["net"])
    return out


# ------------------------------------------------------------------------------------------------ carry_sameday: the recorded Binance predictions
PRED_COLS = ["read_at", "coin", "rate", "settle", "interval_h"]


def _parse_day(f: Path) -> pd.DataFrame:
    """One recorder file's rows that carry a Binance prediction (bin_rate). Rows from before 2026-11-21 have none. A torn line is skipped."""
    rows = []
    try:
        with gzip.open(f, "rt", encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get("bin_rate") is not None and r.get("bin_next_ms"):
                    h = r.get("bin_interval_h")
                    rows.append((r["read_at"], str(r["symbol"]), float(r["bin_rate"]), int(r["bin_next_ms"]), float(h) if h is not None else np.nan))
    except (EOFError, OSError, gzip.BadGzipFile, zlib.error, UnicodeDecodeError):  # a member cut short or corrupted at the end: what was read before it stands
        pass
    out = pd.DataFrame(rows, columns=PRED_COLS)
    if len(out):
        out["read_at"] = pd.to_datetime(out["read_at"], utc=True).dt.tz_localize(None)
        out["settle"] = pd.to_datetime(out["settle"], unit="ms")
    return out


def at_settlement(pred: pd.DataFrame, max_lead_h: float = MAX_LEAD_H) -> pd.DataFrame:
    """One prediction per coin and Binance settlement: the last read before the settlement, if read within max_lead_h of it."""
    if not len(pred):
        return pd.DataFrame(columns=PRED_COLS)
    p = pred[(pred["read_at"] < pred["settle"]) & (pred["settle"] - pred["read_at"] <= pd.Timedelta(hours=max_lead_h))]
    return p.sort_values("read_at").groupby(["coin", "settle"], as_index=False).last()[PRED_COLS]


def read_predictions(root: Path = VENUES, now: Optional[pd.Timestamp] = None, cache: Optional[Path] = None) -> pd.DataFrame:
    """at_settlement over every recorder file. A file of a finished day (its name before now's UTC day) never changes, so its reduced rows
    are kept in `cache` (<day>.parquet) and the file is not parsed again: a year of hourly reads is about 400 MB of text."""
    now = now or _now()
    parts = []
    for f in sorted(Path(root).glob("????-??-??.jsonl.gz")):
        day = pd.Timestamp(f.name[:10])
        c = Path(cache) / f"{f.name[:10]}.parquet" if cache is not None else None
        if c is not None and c.exists():
            got = _read(c)
            if got is not None:
                parts.append(got)
                continue
        got = at_settlement(_parse_day(f))
        if c is not None and day < now.floor("D"):
            from ..fsutil import write_parquet
            c.parent.mkdir(parents=True, exist_ok=True)
            write_parquet(got, c)
        parts.append(got)
    parts = [p for p in parts if len(p)]
    return at_settlement(pd.concat(parts, ignore_index=True)) if parts else pd.DataFrame(columns=PRED_COLS)


def predicted_daily(settled: pd.DataFrame) -> pd.DataFrame:
    """Day x coin: the sum of the day's predicted-at-settlement rates, labelled by the UTC day of the settlement (the 00:00 one belongs to the
    day it opens, as data/universe's daily sums). NaN unless every settlement of that day on the coin's clock has one: 24 / interval, the
    interval from the reply, else the coin's own spacing of settlements, else Binance's default 8 h."""
    if not len(settled):
        return pd.DataFrame()
    s = settled.copy()
    s["day"] = s["settle"].dt.floor("D")
    spacing = {}
    for c, g in s.groupby("coin"):
        gaps = g["settle"].drop_duplicates().sort_values().diff().dropna() / pd.Timedelta(hours=1)
        spacing[c] = float(gaps.median()) if len(gaps) else float(BINANCE_DEFAULT_H)
    out = {}
    for (c, day), g in s.groupby(["coin", "day"]):
        h = pd.to_numeric(g["interval_h"], errors="coerce").dropna()
        h = float(h.iloc[-1]) if len(h) else spacing.get(c, float(BINANCE_DEFAULT_H))
        need = 24 / h if h > 0 and float(24 / h).is_integer() else None
        out[(day, c)] = float(g["rate"].sum()) if need is not None and len(g) == need else np.nan
    ser = pd.Series(out)
    ser.index = pd.MultiIndex.from_tuples(ser.index, names=["day", "coin"])
    return ser.unstack("coin").sort_index()


def sameday_signals(Bp: pd.DataFrame, index: pd.DatetimeIndex, membership: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame, Optional[pd.Timestamp]]:
    """(same-day signal, the same one day late (the control), the first day the same-day signal is whole). At day t's close: minus the
    7-day sum through day t of the predicted rates, refresh_carry's own rolling(7, min_periods=5), on the frozen lists. Whole from the
    SAMEDAY_DAYS-th recorded day: before it the signal is blanked, so no book trades on part of a week."""
    cols = membership.columns
    B = Bp.reindex(index=index, columns=cols)
    recorded = B.notna().any(axis=1)
    days = recorded[recorded].index
    warm = days[SAMEDAY_DAYS - 1] if len(days) >= SAMEDAY_DAYS else None
    s = -(B.rolling(7, min_periods=5).sum())
    if warm is None:
        s = s.where(pd.DataFrame(False, index=s.index, columns=s.columns))
    else:
        s.loc[s.index < warm] = np.nan
    s = s.where(membership)
    return s, s.shift(1).where(membership), warm


def read_settled(coins, root: Path = FUNDING_RAW) -> Dict[str, pd.Series]:
    """Binance's settled rates per settlement (data/funding_raw/<SYM>.parquet, t and rate), by Hyperliquid coin, settle times to the minute."""
    from .hl_shadow import binance_symbol
    out = {}
    for c in coins:
        f = _read(Path(root) / f"{binance_symbol(c)}.parquet")
        if f is None or not len(f):
            continue
        out[c] = pd.Series(f["rate"].astype(float).to_numpy(), index=pd.to_datetime(f["t"]).dt.round("min"))
    return out


def phase_a(settled_pred: pd.DataFrame, Bp: pd.DataFrame, settled: Dict[str, pd.Series], membership: pd.DataFrame, since: pd.Timestamp) -> dict:
    """audit_carry_sameday.md phase A, from `since` (the first recorded day): each prediction against Binance's settled rate, and the 7-day
    sums the carry ranks on, set against the settled sums across that day's list. The gate is decided on the first PHASE_A_DAYS days that
    have a comparison: every one of them at rank correlation PHASE_A_RHO or more, and coverage of PHASE_A_COVER or more. WAITING until then
    (the archive publishes a month's settlements after the month ends)."""
    out: dict = {"since": str(since.date())}
    m = membership.loc[membership.index >= since]
    if len(Bp) and len(m):
        b = Bp.reindex(index=m.index, columns=m.columns)
        per_day = (b.notna() & m).sum(axis=1) / m.sum(axis=1).replace(0, np.nan)
        out["coverage"] = round(float(per_day.dropna().mean()), 4) if per_day.notna().any() else None
    else:
        out["coverage"] = None
    pairs = []
    for c, s in settled.items():
        p = settled_pred[settled_pred["coin"] == c]
        if not len(p):
            continue
        j = pd.Series(p["rate"].to_numpy(), index=p["settle"].dt.round("min")).groupby(level=0).last()
        both = pd.concat({"pred": j, "set": s.groupby(level=0).last()}, axis=1, join="inner")
        pairs.append(both)
    if pairs:
        allp = pd.concat(pairs)
        out["settlements_compared"] = int(len(allp))
        out["corr"] = round(float(allp["pred"].corr(allp["set"])), 4) if len(allp) > 2 else None
        out["mae_bp"] = round(float((allp["pred"] - allp["set"]).abs().mean() * 1e4), 3)
    else:
        out.update(settlements_compared=0, corr=None, mae_bp=None)
    rhos = {}
    if settled and len(Bp):
        Sd = pd.DataFrame({c: s.groupby(s.index.floor("D")).sum() for c, s in settled.items()}).sort_index()
        last_settled = max(s.index.max() for s in settled.values()).floor("D")
        p7 = Bp.rolling(7, min_periods=7).sum()
        s7 = Sd.rolling(7, min_periods=7).sum()
        for day in m.index:
            if day > last_settled - pd.Timedelta(days=1) or day not in p7.index or day not in s7.index:
                continue
            coins = list(m.columns[m.loc[day]])
            j = pd.concat({"p": p7.loc[day].reindex(coins), "s": s7.loc[day].reindex(coins)}, axis=1).dropna()
            if len(j) >= MIN_NAMES:
                rhos[day] = float(j["p"].rank().corr(j["s"].rank()))
    out["days_compared"] = len(rhos)
    first = sorted(rhos)[:PHASE_A_DAYS]
    out["rho_min"] = round(min(rhos[d] for d in first), 4) if first else None
    if len(first) < PHASE_A_DAYS:
        out["verdict"] = "WAITING"
    else:
        ok = all(rhos[d] >= PHASE_A_RHO for d in first) and (out["coverage"] or 0.0) >= PHASE_A_COVER
        out["verdict"] = "PASS" if ok else "FAIL"
        out["decided_on"] = str(first[-1].date())
    return out


# ------------------------------------------------------------------------------------------------ verdicts
def carry_verdict(book: pd.Series, others: Dict[str, pd.Series], decide_days: int = DECIDE_WEEKS * 7, compare: Optional[str] = "monday",
                  must_beat: Optional[Tuple[str, ...]] = None) -> dict:
    """The drafts' bar, on the first decide_days scored days only (later days are recorded and decide nothing): hl_shadow.verdict_carry's
    CANDIDATE (weekly t >= 2, mean above zero), a Sharpe above each comparator in must_beat (all of them by default; the rest are reported),
    and the paired daily difference against `compare` with a Newey-West t (lag NW_LAG) of NW_T or more. Before that: COLLECTING, with READ
    due from READ_WEEKS."""
    from .hl_shadow import verdict_carry
    first = book.dropna().iloc[:decide_days]
    out = {"days": int(book.notna().sum()), "sharpe": round(sharpe(first), 3), "total": round(float((1 + book.dropna()).prod() - 1), 5)}
    for k, s in others.items():
        out[f"sharpe_{k}"] = round(sharpe(s.reindex(first.index)), 3)
    paired = (first - others[compare].reindex(first.index)) if compare else pd.Series(dtype=float)
    out["paired_bp_day"] = round(float(paired.mean() * 1e4), 3) if len(paired.dropna()) else None
    out["paired_nw_t"] = round(newey_west_t(paired), 2)
    vc = verdict_carry(first)
    out["weekly_t"] = vc["t"]
    if len(first) < decide_days:
        out["verdict"] = "COLLECTING"
        out["read_due"] = len(first) >= READ_WEEKS * 7
        return out
    beats = all(out["sharpe"] > out[f"sharpe_{k}"] for k in (others if must_beat is None else must_beat))
    ok = vc["t"] >= 2 and first.mean() > 0 and beats and out["paired_nw_t"] >= NW_T
    out["verdict"] = "CANDIDATE" if ok else "FAILED"
    return out


# ------------------------------------------------------------------------------------------------ the scorers
def _store(state: Path, name: str, df: pd.DataFrame) -> pd.Series:
    """Appended by hl_shadow.save_daily: only days after the last stored one, so a later re-simulation can never revise a stored day."""
    from .hl_shadow import save_daily
    if not len(df):
        p = Path(state) / f"{name}_daily.parquet"
        return pd.read_parquet(p)["net"] if p.exists() else pd.Series(dtype=float)
    return save_daily(Path(state) / f"{name}_daily.parquet", df)["net"]


def score_glide(d: Dict[str, object], start: dict, state: Path = STATE) -> dict:
    """carry_glide_late: the daily target on the live signal, glided at GLIDE, entered at the close of the day it was switched on. Beside it
    the live Monday form and the seven-tranche book, entered the same day."""
    from .hl_shadow import carry_weights, sleeve_scale
    entry = pd.Timestamp(start["first_day"]) - pd.Timedelta(days=1)
    P = d["P"]
    books = {"carry_glide_late": glide(daily_target(d["signal"], P, d["V"]), P),
             "carry_glide_late_monday": carry_weights(d["signal"], P, d["V"]),
             "carry_glide_late_seven": carry_weights(d["signal"], P, d["V"], days=tuple(range(7)))}
    kept = {}
    for name, w in books.items():
        sc = forward_score(w, d, entry)
        if name == "carry_glide_late" and len(sc):           # the draft's 10 % vol copy, sleeve_scale's causal rule on its own record
            sc["net_vol10"] = sc["net"] * sleeve_scale(sc["net"], start=sc.index[0]).reindex(sc.index)
        kept[name] = _store(state, name, sc)
    v = carry_verdict(kept["carry_glide_late"], {"monday": kept["carry_glide_late_monday"], "seven": kept["carry_glide_late_seven"]},
                      must_beat=("monday",))                 # the draft: above the Monday form; the seven-tranche book is read beside it
    latest = books["carry_glide_late"].iloc[-1]
    return {**v, "first_day": start["first_day"], "read_on": start["read_on"], "decide_on": start["decide_on"],
            "gross_now": round(float(latest.abs().sum()), 4), "longs": int((latest > 1e-9).sum()), "shorts": int((latest < -1e-9).sum())}


def score_sameday(d: Dict[str, object], start: dict, state: Path = STATE, venues: Path = VENUES, raw: Path = FUNDING_RAW,
                  now: Optional[pd.Timestamp] = None) -> dict:
    """carry_sameday: the live carry with its signal from the recorded same-day Binance predictions, Monday rebalance. COLLECTING until
    SAMEDAY_DAYS days are recorded; then the books enter at the first Monday close after both that and the switch, the control's one-day
    shift included. Beside it the live Monday form and the shifted control, entered the same Monday."""
    from .hl_shadow import carry_weights
    P, V = d["P"], d["V"]
    at = read_predictions(venues, now, cache=Path(state) / "predicted")
    Bp = predicted_daily(at)
    same, late, warm = sameday_signals(Bp, P.index, d["membership"])
    recorded = int(Bp.notna().any(axis=1).sum()) if len(Bp) else 0
    out = {"recorded_days": recorded, "needs_days": SAMEDAY_DAYS, "first_day": start["first_day"],
           "coins_last_day": int(Bp.iloc[-1].notna().sum()) if len(Bp) else 0}
    first_recorded = Bp.index[Bp.notna().any(axis=1)].min() if recorded else None
    if first_recorded is not None:
        out["phase_a"] = phase_a(at, Bp, read_settled(list(d["membership"].columns[d["membership"].any()]), raw), d["membership"], first_recorded)
    if warm is None:
        out["verdict"] = "COLLECTING"
        out["why"] = f"{recorded} of {SAMEDAY_DAYS} days of Binance predictions recorded"
        return out
    earliest = max(warm + pd.Timedelta(days=1), pd.Timestamp(start["first_day"]) - pd.Timedelta(days=1))
    entry = earliest + pd.Timedelta(days=(7 - earliest.dayofweek) % 7)       # the first Monday close on or after it
    out["entry_close"] = str(entry.date())
    books = {"carry_sameday": carry_weights(same, P, V), "carry_sameday_monday": carry_weights(d["signal"], P, V),
             "carry_sameday_shifted": carry_weights(late, P, V)}
    kept = {name: _store(state, name, forward_score(w, d, entry)) for name, w in books.items()}
    v = carry_verdict(kept["carry_sameday"], {"monday": kept["carry_sameday_monday"], "shifted": kept["carry_sameday_shifted"]})
    if (out.get("phase_a") or {}).get("verdict") == "FAIL":
        v["verdict"] = "VOID"                              # the gate failed: the record stands and is not judged (forward rules)
    latest = books["carry_sameday"].iloc[-1]
    first = entry + pd.Timedelta(days=1)                     # its read and decision dates count from its own first scored day
    return {**out, **v, "scored_from": str(first.date()), "read_on": str((first + pd.Timedelta(weeks=READ_WEEKS)).date()),
            "decide_on": str((first + pd.Timedelta(weeks=DECIDE_WEEKS)).date()), "longs": int((latest > 0).sum()), "shorts": int((latest < 0).sum())}


# ------------------------------------------------------------------------------------------------ the hourly pass
def _status_line(name: str, s: dict, on: bool) -> str:
    if not on:
        return f"{name}: off. `python -m apex.fund.paper_ideas enable {name}` turns it on (paper only)."
    if not s:
        return f"{name}: on, no pass yet."
    if s.get("error"):
        return f"{name}: on, last pass failed: {s['error'][:160]}"
    if s.get("status") == "waiting":
        return f"{name}: on, first scored day {s.get('first_day')}."
    if name in ("pilot_twin", "netted_pilot_twin"):
        return (f"{name}: from {s.get('first_day')}, {s.get('days', 0)} days {100 * (s.get('total') or 0):+.2f}%, drawdown {100 * (s.get('max_dd') or 0):.2f}%, "
                f"{s.get('trips', 0)} trip(s), gross {s.get('gross', 0):.2f}, net {s.get('net', 0):+.2f}, {s.get('legs_at_cap', 0)} legs at the cap; "
                f"{s.get('verdict')}, read at 8 weeks ({s.get('read_on')}).")
    if s.get("verdict") == "COLLECTING" and not s.get("days"):
        return f"{name}: COLLECTING ({s.get('why') or 'no scored day yet'}), first scored day {s.get('scored_from') or s.get('first_day')}."
    tail = f", phase A {s['phase_a'].get('verdict')}" if isinstance(s.get("phase_a"), dict) else ""
    return (f"{name}: {s.get('days', 0)} days {100 * (s.get('total') or 0):+.2f}%, Sharpe {s.get('sharpe')}, Monday {s.get('sharpe_monday')}, "
            f"paired NW t {s.get('paired_nw_t')}{tail}; {s.get('verdict')}, read {s.get('read_on')}, decides {s.get('decide_on')}.")


def status_lines(state: Path = STATE) -> List[str]:
    try:
        summ = json.loads((Path(state) / "summary.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        summ = {}
    return [_status_line(n, (summ.get("books") or {}).get(n) or {}, enabled(n, state)) for n in NAMES]


def tick(now: Optional[pd.Timestamp] = None, state: Path = STATE, live: Path = LIVE, venues: Path = VENUES, raw: Path = FUNDING_RAW,
         fetch: Optional[Callable] = None, twin: Optional[Callable] = None, netted_twin: Optional[Callable] = None) -> dict:
    """One pass of every book that is switched on, each on its own: one failing costs only its own line. A book that is off does nothing
    and writes nothing. fetch: the venue's info reader for the coin list (hl_data.post by default); twin: pilot_twin.tick (tests replace it)."""
    now = now or _now()
    on = {n: enabled(n, state) for n in NAMES}
    if not any(on.values()):
        return {"status": "off", "books": {}}
    books: Dict[str, dict] = {}
    if on["pilot_twin"]:
        try:
            if twin is None:
                from . import pilot_twin as pt
                twin = pt.tick
            books["pilot_twin"] = twin(now=now, ideas=state)
        except Exception as e:                               # paper only: one book's fault is its own line
            books["pilot_twin"] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
    if on["netted_pilot_twin"]:
        try:
            if netted_twin is None:
                from . import netted_pilot_twin as npt
                netted_twin = npt.tick
            books["netted_pilot_twin"] = netted_twin(now=now, ideas=state)
        except Exception as e:                               # paper only: one book's fault is its own line
            books["netted_pilot_twin"] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
    carry = [n for n in ("carry_sameday", "carry_glide_late") if on[n]]
    if carry:
        try:
            if fetch is None:
                from ..hl_data import post
                fetch = lambda body: post(body, pause=1.5)
            d = live_carry_inputs(now, live, fetch)
        except Exception as e:
            d = None
            for n in carry:
                books[n] = {"error": f"inputs: {type(e).__name__}: {str(e)[:200]}"}
        for n in carry if d is not None else ():
            try:
                start = start_record(n, state)
                if now < pd.Timestamp(start["first_day"]):
                    books[n] = {"status": "waiting", "first_day": start["first_day"]}
                    continue
                books[n] = {**start, **(score_sameday(d, start, state, venues, raw, now) if n == "carry_sameday" else score_glide(d, start, state))}
            except Exception as e:
                books[n] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
    out = {"ran": now.isoformat(timespec="seconds"), "books": books}
    write_durable(Path(state) / "summary.json", out, default=str)
    return out


def main(argv: Optional[List[str]] = None) -> None:
    ap = argparse.ArgumentParser(description="Forward paper records of the 2026-11-21 audit's ideas. Paper only: no orders, no keys.")
    ap.add_argument("cmd", nargs="?", default="show", choices=["show", "enable", "run"])
    ap.add_argument("name", nargs="?")
    a = ap.parse_args(argv)
    if a.cmd == "enable":
        if not a.name:
            ap.error("enable needs a book: " + ", ".join(NAMES))
        print(enable(a.name))
    elif a.cmd == "run":
        print(json.dumps(tick(), indent=1, default=str)[:4000])
    print("\n".join(status_lines()))


if __name__ == "__main__":
    main()
