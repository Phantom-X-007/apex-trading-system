"""Fresh flow: net taking by wallets new to this machine's tape, recorded hourly, scored forward, and traded on paper once it is defined.

python -m apex.fresh_flow          bring the record up to date, then the count

Why this exists. A strategy-gap sweep on 2026-11-11 (reports/strategy_gap_20261111.md) found every common crypto-perp family already covered,
tested or out of reach, and two cohorts the recorders collect but no signal reads. This is one of them: every tape signal judges wallets by their
past taking (skill_flow) or their size (whale_flow); none asks whether the wallet is new. New accounts are the classic losing cohort, and only a
tape with both wallets of every trade can see them. The other is wallet_book.lever_tilt.

REGISTERED DESIGN (2026-11-11, docs/HL_EDGE.md section 56, written before any value of it was computed)
Record   every hour the tape lab has built, in order: each taker wallet's first hour on the tape (the tape lab keeps a wallet's coin-hour when it
         took $1,000 or more, so "new" means new among wallets of that size), and the net taking per coin of wallets first seen in the last 7 days,
         the hour itself included.
Signal   fresh_flow, per coin at each hour's close: that net taking over the hour's taker notional. Undefined before 2026-12-04 00:00 UTC, when
         the tape (built from 2026-11-06) holds 28 days and "first seen" begins to mean new. No value before then is shown or scored.
Scored   by apex/fwd_desk.py on crypto perps with the tape lab's eligibility, held 1, 4 and 24 hours, both directions tried at a look, with the
         1-hour timing cell; the tape lab's cost, bar and looks.
Book     fresh_fade in apex/desk_books.py: minus the signal summed over the last 24 hours, on the desk books' clock, band and cost.
What to expect: the literature says new money loses, so the fade is the likelier side; a TIMING cell is likelier than a BOOK.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Optional

import numpy as np
import pandas as pd

from . import tape_lab as tl

STATE = Path("state/fresh_flow")
NEW_DAYS = 7
DEFINED_FROM = pd.Timestamp("2026-12-04")


def _net_path(state: Path, hour: pd.Timestamp) -> Path:
    return Path(state) / "net" / f"{hour:%Y-%m-%d}" / f"{hour:%H}.parquet"


def update(lab: Path = tl.STATE, state: Path = STATE, limit: Optional[int] = None) -> dict:
    """Walks the tape lab's complete hours (a feature file exists) after the last one done. First-seen times and per-hour net taking are written
    once; an hour is never redone, so a wallet's first hour cannot move."""
    state = Path(state)
    fs_path, mark_path = state / "first_seen.parquet", state / "done.json"
    first = pd.read_parquet(fs_path)["first"] if fs_path.exists() else pd.Series(dtype="datetime64[ns]")
    done = pd.Timestamp(json.loads(mark_path.read_text(encoding="utf-8"))["hour"]) if mark_path.exists() else None
    hours = sorted(pd.Timestamp(f"{p.parent.name} {p.stem}:00") for p in (Path(lab) / "hours").glob("*/*.parquet"))
    built = 0
    for h in hours:
        if done is not None and h <= done:
            continue
        w = tl.load_wallets(lab, h)
        new = pd.Index(w["wallet"].unique()).difference(first.index) if len(w) else pd.Index([])
        if len(new):
            first = pd.concat([first, pd.Series(h, index=new)]) if len(first) else pd.Series(h, index=new)
        if len(w):
            seen = w["wallet"].map(first)
            fresh = w[seen > h - pd.Timedelta(days=NEW_DAYS)]
            net = fresh.groupby("coin")["net"].sum()
        else:
            net = pd.Series(dtype=float)
        p = _net_path(state, h)
        p.parent.mkdir(parents=True, exist_ok=True)
        net.rename("net").to_frame().to_parquet(p)
        first.rename("first").to_frame().to_parquet(fs_path)
        mark_path.write_text(json.dumps({"hour": str(h)}), encoding="utf-8")   # written last: an hour marked done is complete
        done, built = h, built + 1
        if limit and built >= limit:
            break
    return {"built": built, "wallets": int(len(first)), "through": str(done) if done is not None else None}


def signal(p: Dict[str, pd.DataFrame], state: Path = STATE, defined_from: pd.Timestamp = DEFINED_FROM) -> pd.DataFrame:
    """hour x coin on the tape panel's grid: fresh wallets' net taking over all taking. NaN before `defined_from` and in hours not recorded."""
    close, ntl = p["mid_close"], p["ntl"]
    out = pd.DataFrame(np.nan, index=close.index, columns=close.columns)
    for t in close.index[close.index >= defined_from]:
        f = _net_path(state, t)
        if f.exists():
            net = pd.read_parquet(f)["net"].reindex(close.columns).fillna(0.0)
            out.loc[t] = (net / ntl.loc[t]).where(ntl.loc[t] > 0)
    return out


def status_line(state: Path = STATE) -> str:
    mark = Path(state) / "done.json"
    if not mark.exists():
        return ""
    fs = Path(state) / "first_seen.parquet"
    n = len(pd.read_parquet(fs)) if fs.exists() else 0
    h = json.loads(mark.read_text(encoding="utf-8"))["hour"]
    return f"Fresh flow: {n} taker wallets tracked through {h[:16]} UTC; the signal is defined from {DEFINED_FROM:%Y-%m-%d}, nothing scored before."


def tick() -> dict:
    return update()


if __name__ == "__main__":
    print(json.dumps(update(), default=str))
    print(status_line())
