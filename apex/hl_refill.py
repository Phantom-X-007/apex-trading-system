"""After heavy taker flow, how fast does a book refill and how much of the price move stays? Measured from the recorded tape.

python -m apex.hl_refill

Measurement only: no strategy rule changes and it adds no trial. It decides whether splitting orders could carry hl_core past the size hl_capacity allows.
An event is a 10-second interval whose one-sided flow reaches a share of that side's usual depth. Events are chosen against usual depth, never the depth at that moment:
thin moments would otherwise be picked more often and would appear to refill as they drift back to normal. Quiet intervals, scored the same way, are the control.
Someone else's flow is not our order, and flow that follows news moves prices by more than the same size would alone, so impact here is a guide and not a cost.
"""
from __future__ import annotations

from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

import numpy as np
import pandas as pd

from .hl_capacity import _read
from .hl_recorder import HYPE_SPOT, ROOT

BAND_BP = 10.0               # depth this close to the mid is what a slice can actually use
EVENT_SHARE = 0.5
QUIET_SHARE = 0.05
STEP_MS = 10_000
LAGS_S = (10, 30, 60, 120, 300)
PRE_S = 60
COOLDOWN_S = 300             # a burst is one event, and its overlapping windows are not separate evidence
MIN_EVENTS = 20              # fewer than this is reported as too few, not as an answer
RECOVERED = 0.9
COINS = ("HYPE", HYPE_SPOT, "BTC", "ETH", "XRP", "AAVE", "JUP", "W")


def depth_series(root: Path, coin: str, band_bp: float = BAND_BP) -> pd.DataFrame:
    """One row per snapshot: mid, and the dollars resting within the band on each side. Indexed by time in milliseconds."""
    frames, _ = _read(sorted((Path(root) / "book").glob("*/*.csv.gz")), usecols=["time", "coin", "side", "level", "px", "sz"])
    rows = [d[d["coin"] == coin] for d in frames]
    d = pd.concat(rows, ignore_index=True) if rows else pd.DataFrame(columns=["time", "side", "level", "px", "sz"])
    if not len(d):
        return pd.DataFrame(columns=["mid", "bid_usd", "ask_usd"])
    best = d[d["level"] == 0].pivot_table(index="time", columns="side", values="px", aggfunc="first").reindex(columns=["B", "A"]).dropna()
    mid = (best["B"] + best["A"]) / 2
    d = d[d["time"].isin(mid.index)].copy()
    d["mid"] = d["time"].map(mid)
    d = d[(d["px"] / d["mid"] - 1).abs() * 1e4 <= band_bp]
    d["usd"] = d["px"] * d["sz"]
    usd = d.pivot_table(index="time", columns="side", values="usd", aggfunc="sum").reindex(columns=["B", "A"]).reindex(mid.index).fillna(0.0)
    return pd.DataFrame({"mid": mid, "bid_usd": usd["B"], "ask_usd": usd["A"]}).sort_index()


def flow_series(root: Path, coin: str) -> pd.DataFrame:
    """Taker dollars by side per trade. Replays from reconnects count once, as they would flatter the flow."""
    frames, _ = _read(sorted((Path(root) / "trades").glob("*/*.csv.gz")), usecols=["time", "coin", "side", "px", "sz", "tid"])
    rows = [d[d["coin"] == coin] for d in frames]
    d = pd.concat(rows, ignore_index=True) if rows else pd.DataFrame(columns=["time", "coin", "side", "px", "sz", "tid"])
    d = d.drop_duplicates(subset=["tid"], keep="first").copy()
    d["usd"] = d["px"] * d["sz"]
    return d[["time", "side", "usd"]]


def interval_flow(depth: pd.DataFrame, flow: pd.DataFrame, side: str) -> pd.Series:
    """Flow of one aggressor side in the interval after each snapshot, up to the next one. Open-ended last interval is left out."""
    t = depth.index.to_numpy()
    out = np.zeros(len(t))
    f = flow[flow["side"] == side]
    if len(f) and len(t) > 1:
        pos = np.searchsorted(t, f["time"].to_numpy(), side="right") - 1          # a trade at a snapshot's own time falls after it
        ok = (pos >= 0) & (pos < len(t) - 1)
        np.add.at(out, pos[ok], f["usd"].to_numpy()[ok])
    return pd.Series(out, index=depth.index)


def _spaced(flow: pd.Series, hits: np.ndarray, cooldown_s: int) -> List[int]:
    out: List[int] = []
    t = flow.index.to_numpy()
    for i in np.flatnonzero(hits):
        if not out or t[i] - t[out[-1]] >= cooldown_s * 1000:
            out.append(int(i))
    return out


def pick_events(flow: pd.Series, usual: float, cooldown_s: int = COOLDOWN_S, share: float = EVENT_SHARE) -> List[int]:
    """Positions of intervals with flow of at least share x usual depth. The first of a burst only."""
    return _spaced(flow, flow.to_numpy() >= share * usual, cooldown_s) if usual > 0 else []


def pick_quiet(flow: pd.Series, usual: float, cooldown_s: int = COOLDOWN_S, share: float = QUIET_SHARE) -> List[int]:
    """Intervals with next to no flow, spaced like the events, as their control."""
    return _spaced(flow, flow.to_numpy() <= share * usual, cooldown_s) if usual > 0 else []


def around(depth: pd.DataFrame, events: Sequence[int], side_col: str, sign: int, lags: Sequence[int] = LAGS_S) -> pd.DataFrame:
    """For each event: depth at each lag over its own level before the event, and the mid's move in the flow's direction in bp. A lag with no snapshot near it is left empty."""
    t = depth.index.to_numpy()
    d, m = depth[side_col].to_numpy(), depth["mid"].to_numpy()
    rows = []
    for i in events:
        pre = d[(t >= t[i] - PRE_S * 1000) & (t <= t[i])]
        base = float(np.median(pre)) if len(pre) else 0.0
        if base <= 0:
            continue
        row: Dict[str, float] = {}
        for lag in lags:
            at = t[i] + STEP_MS + lag * 1000                                      # lags count from the end of the event's interval
            j = int(np.searchsorted(t, at))
            if j >= len(t) or t[j] - at > STEP_MS:                                # a gap in the tape must not pass for this lag
                row[f"depth_{lag}"], row[f"move_{lag}"] = np.nan, np.nan
            else:
                row[f"depth_{lag}"] = d[j] / base
                row[f"move_{lag}"] = sign * (m[j] / m[i] - 1) * 1e4
        rows.append(row)
    return pd.DataFrame(rows)


def refill_seconds(event: pd.DataFrame, quiet: pd.DataFrame, lags: Sequence[int] = LAGS_S, recovered: float = RECOVERED) -> Optional[int]:
    """The first lag at which depth after flow is back within reach of depth after quiet intervals. None if it never is inside the window."""
    for lag in lags:
        col = f"depth_{lag}"
        if col not in event or col not in quiet:
            return None
        e, q = np.nanmedian(event[col]), np.nanmedian(quiet[col])
        if np.isfinite(e) and np.isfinite(q) and q > 0 and e / q >= recovered:
            return lag
    return None


def study(root: Path, coin: str) -> dict:
    depth = depth_series(root, coin)
    if len(depth) < 2:
        return {"coin": coin, "events": 0, "quiet": 0, "usual_usd": 0.0}
    flow = flow_series(root, coin)
    ev, qu, sizes = [], [], []
    usuals = []
    for side, col, sign in (("B", "ask_usd", 1), ("A", "bid_usd", -1)):
        usual = float(depth[col].median())
        usuals.append(usual)
        f = interval_flow(depth, flow, side)
        picks = pick_events(f, usual)
        sizes += list(f.to_numpy()[picks])
        ev.append(around(depth, picks, col, sign))
        qu.append(around(depth, pick_quiet(f, usual), col, sign))
    event, quiet = pd.concat(ev, ignore_index=True), pd.concat(qu, ignore_index=True)
    out = {"coin": coin, "events": len(event), "quiet": len(quiet), "usual_usd": float(np.mean(usuals)), "event_usd": float(np.median(sizes)) if sizes else 0.0}
    if len(event) >= MIN_EVENTS and len(quiet) >= MIN_EVENTS:
        out["refill_s"] = refill_seconds(event, quiet)
        for lag in LAGS_S:
            out[f"depth_{lag}"] = float(np.nanmedian(event[f"depth_{lag}"]) / np.nanmedian(quiet[f"depth_{lag}"]))
            out[f"move_{lag}"] = float(np.nanmedian(event[f"move_{lag}"]))
            out[f"quiet_move_{lag}"] = float(np.nanmedian(quiet[f"move_{lag}"]))
    return out


def report(root: Path = ROOT, coins: Iterable[str] = COINS) -> List[dict]:
    rows = [study(root, c) for c in coins]
    print(f"Depth within {BAND_BP:.0f} bp after 10-second flow of at least {EVENT_SHARE:.0%} of usual depth. Depth is against quiet intervals, 100% = no lasting dent. Move is in the flow's direction.")
    lags = "  ".join(f"{x:>4}s" for x in LAGS_S)
    print(f"{'market':>8} {'events':>6} {'quiet':>6} {'usual $':>11} {'flow $':>10}  depth {lags}   move bp {lags}  refill")
    for r in rows:
        head = f"{r['coin']:>8} {r['events']:>6} {r['quiet']:>6} {r['usual_usd']:>11,.0f} {r.get('event_usd', 0):>10,.0f}"
        if "depth_10" not in r:
            print(f"{head}  too few events to read")
            continue
        d = "  ".join(f"{r[f'depth_{x}']:>5.0%}" for x in LAGS_S)
        m = "  ".join(f"{r[f'move_{x}']:>5.1f}" for x in LAGS_S)
        print(f"{head}        {d}           {m}  {str(r['refill_s']) + ' s' if r['refill_s'] else 'not in window'}")
    return rows


if __name__ == "__main__":
    report()
