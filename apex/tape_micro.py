"""Microstructure of each coin-hour of the tape, as inputs for the learner (apex/tape_learner.py). Nothing here is scored on its own.

python -m apex.tape_micro      build the hours not yet built

REGISTERED LIST (2026-11-11, docs/HL_EDGE.md section 43), one value per coin per UTC hour, known at the hour's close:
  ofi          order-flow imbalance at the touch (Cont, Kukanov and Stoikov 2014) on the 1-second quotes, net over gross, in [-1, 1]
  micro_dev    size-weighted mid (Stoikov 2018, first order) less the mid, mean, in bp
  rv           realised volatility of the hour from 1-minute mid returns
  rv_skew      up-move variance less down-move variance over their sum
  ret_last15   the last 15 minutes' return
  flow_last15  taker buys less sells over taker notional, last 15 minutes
  impact_corr  correlation of 1-minute returns with 1-minute net taking (a unit-free Kyle slope)
  illiq        log of rv in bp over the square root of taker notional (Amihud's ratio on a square-root law)
  vpin         sum of each minute's absolute net taking over the hour's taker notional
  big_share    net taking in trades at least 10 times the coin-hour's median trade, over taker notional
  depth        log of resting notional over 20 levels, mean of the 10-second snapshots
  trade_size   log of the mean taker trade notional
"""
from __future__ import annotations

from pathlib import Path
from typing import Dict, Optional

import numpy as np
import pandas as pd

from . import tape_lab as tl

STATE = Path("state/tape_micro")
FEATURES = ("ofi", "micro_dev", "rv", "rv_skew", "ret_last15", "flow_last15", "impact_corr", "illiq", "vpin", "big_share", "depth", "trade_size")
BIG_MULT = 10.0
MIN_MINUTES = 30


def quote_part(b: pd.DataFrame, hour_ms: int) -> pd.DataFrame:
    b = b.dropna(subset=["bid", "ask"])
    b = b[(b["bid"] > 0) & (b["ask"] >= b["bid"])].sort_values(["coin", "time"])
    mid = (b["bid"] + b["ask"]) / 2
    size = b["bid_sz"] + b["ask_sz"]
    micro = (b["bid"] * b["ask_sz"] + b["ask"] * b["bid_sz"]) / size.where(size > 0)
    g = b.groupby("coin", sort=False)
    pb, pa, qb, qa = g["bid"].shift(), g["ask"].shift(), g["bid_sz"].shift(), g["ask_sz"].shift()
    e = (np.where(b["bid"] >= pb, b["bid_sz"], 0.0) - np.where(b["bid"] <= pb, qb, 0.0)
         - np.where(b["ask"] <= pa, b["ask_sz"], 0.0) + np.where(b["ask"] >= pa, qa, 0.0))
    b = b.assign(mid=mid, e=np.where(pb.notna(), e, 0.0), micro_dev=(micro - mid) / mid * 1e4, minute=((b["time"] - hour_ms) // 60_000).clip(0, 59))
    g = b.groupby("coin")
    out = pd.DataFrame({"ofi": g["e"].sum() / g["e"].apply(lambda x: x.abs().sum()).replace(0.0, np.nan), "micro_dev": g["micro_dev"].mean()})
    m = b.groupby(["coin", "minute"])["mid"].last().unstack("minute").reindex(columns=range(60))
    r = np.log(m.ffill(axis=1)).diff(axis=1)
    enough = m.notna().sum(axis=1) >= MIN_MINUTES
    sq = (r ** 2).sum(axis=1)
    out["rv"] = np.sqrt(sq).where(enough)
    out["rv_skew"] = (((r.clip(lower=0) ** 2).sum(axis=1) - (r.clip(upper=0) ** 2).sum(axis=1)) / sq.where(sq > 0)).where(enough)
    filled = m.ffill(axis=1)
    out["ret_last15"] = (filled[59] / filled[44] - 1).where(enough)
    return out, r


def trade_part(t: pd.DataFrame, hour_ms: int, r: pd.DataFrame) -> pd.DataFrame:
    t = t.drop_duplicates(subset=["coin", "tid"], keep="first")
    ntl = t["px"].astype(float) * t["sz"].astype(float)
    t = pd.DataFrame({"coin": t["coin"].to_numpy(), "ntl": ntl.to_numpy(), "signed": np.where(t["side"] == "B", ntl, -ntl), "minute": ((t["time"].to_numpy() - hour_ms) // 60_000).clip(0, 59)})
    g = t.groupby("coin")
    total = g["ntl"].sum()
    net = t.groupby(["coin", "minute"])["signed"].sum().unstack("minute").reindex(columns=range(60)).fillna(0.0)
    out = pd.DataFrame({"vpin": net.abs().sum(axis=1) / total, "trade_size": np.log(g["ntl"].mean())})
    last = t[t["minute"] >= 45].groupby("coin")
    out["flow_last15"] = last["signed"].sum() / last["ntl"].sum()
    big = t[t["ntl"] >= BIG_MULT * t["coin"].map(g["ntl"].median())]
    out["big_share"] = (big.groupby("coin")["signed"].sum() / total).reindex(out.index).fillna(0.0)
    both = net.index.intersection(r.index)
    a, b = net.loc[both], r.loc[both].fillna(0.0)
    a, b = a.sub(a.mean(axis=1), axis=0), b.sub(b.mean(axis=1), axis=0)
    den = np.sqrt((a ** 2).sum(axis=1) * (b ** 2).sum(axis=1))
    out["impact_corr"] = ((a * b).sum(axis=1) / den.where(den > 0)).reindex(out.index)
    out["ntl"] = total
    return out


def hour_features(hour: pd.Timestamp, tape: Path = tl.TAPE) -> pd.DataFrame:
    parts = {k: tl._read(k, hour, tape) for k in ("trades", "bbo", "book")}
    if any(v is None or not len(v) for v in parts.values()):
        return pd.DataFrame(columns=list(FEATURES))
    ms = int(hour.timestamp() * 1000)
    q, r = quote_part(parts["bbo"], ms)
    f = q.join(trade_part(parts["trades"], ms, r), how="left")
    k = parts["book"]
    depth = (k["px"].astype(float) * k["sz"].astype(float)).groupby([k["coin"], k["time"]]).sum().groupby("coin").mean()
    f["depth"] = np.log(depth.where(depth > 0))
    f["illiq"] = np.log((f["rv"] * 1e4 / np.sqrt(f["ntl"])).where((f["rv"] > 0) & (f["ntl"] > 0)))
    f.index.name = "coin"
    return f.reindex(columns=list(FEATURES)).replace([np.inf, -np.inf], np.nan)


def update(tape: Path = tl.TAPE, state: Path = STATE, now: Optional[pd.Timestamp] = None, limit: Optional[int] = None) -> dict:
    now = now or pd.Timestamp.now(tz="UTC")
    if now.tzinfo is not None:
        now = now.tz_convert("UTC").tz_localize(None)
    built = 0
    for h in tl.tape_hours(tape):
        fp = tl._hour_path(state, "hours", h)
        if fp.exists() or h + pd.Timedelta(hours=1, seconds=tl.SETTLE_S) > now:
            continue
        fp.parent.mkdir(parents=True, exist_ok=True)
        hour_features(h, tape).to_parquet(fp)
        built += 1
        if limit and built >= limit:
            break
    return {"built": built}


def panel(state: Path = STATE) -> Dict[str, pd.DataFrame]:
    frames = []
    for p in sorted((Path(state) / "hours").glob("*/*.parquet")):
        d = pd.read_parquet(p)
        if len(d):
            d = d.reset_index()
            d.insert(0, "hour", pd.Timestamp(f"{p.parent.name} {p.stem}:00"))
            frames.append(d)
    if not frames:
        return {}
    long = pd.concat(frames, ignore_index=True).set_index(["hour", "coin"])
    return {c: long[c].unstack("coin").sort_index() for c in FEATURES}


if __name__ == "__main__":
    print(update())
