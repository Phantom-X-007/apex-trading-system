"""Cluster 275: does a builder market's mid lag its own oracle, and can a taker scalp the lag at growth-mode fees? (docs/HL_EDGE.md section
103, registered 2026-11-19 before any of its data existed)

python -m apex.oracle_lead            development days (the first two thirds of recorded days); writes reports/oracle_lead.json
python -m apex.oracle_lead holdout    the locked last third, once, after development passes

Why: on Hyperliquid's builder markets (xyz) the deployer publishes an oracle that follows the real stock, index or commodity every few
seconds. The order book is thin and has few makers, so the book may follow the oracle late. That is the lead-lag of cluster 273 with the
oracle as the faster market, and it needs nothing from Binance, whose live feed this PC cannot reach. Data: the full-rate recorder's
Hyperliquid bbo and ctx files (apex/fullrate.py records every oracle update for the builder markets from 2026-11-19).

Rule, fixed now. At each oracle change on a market, the gap g = (oracle / mid - 1) in bp, mid from the last quote seen at that moment
(quote no older than 5 s). Trade when |g| >= half the quoted spread + the taker fee + 1 bp: buy when g > 0, sell when g < 0, one position
per market at a time. Filled at the first quote after the moment plus the latency, at the ask to buy and the bid to sell; out 30 s later
at the bid or the ask. Fees: 0.9 bp a side (growth mode), also at 1.8 bp (double) and 9 bp (growth mode ended). Latency 130 ms (this PC
to Tokyo) and 10 ms (a Tokyo server), both reported; the PC's figure is the one judged.
Controls: the same moments with a random side (50 draws), so what is measured is the oracle's direction, not the moments.
Bar on development, at 130 ms and 0.9 bp: net mean per trade above zero with t >= 2 over days, the real side beats the random side with
paired t >= 2 over days, and the double fee still makes money. 10 recorded days at least before any verdict; fewer is reported as early.
Also reported, never a gate: the mid's move over 3, 10, 30 and 60 s against g (does the book close the gap?), and the split by US
market hours (13:30 to 20:00 UTC), when stock oracles move.
"""
from __future__ import annotations

import gzip
import io
import json
import sys
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

ROOT = Path("data/fullrate/hl")
REPORT = Path("reports/oracle_lead.json")
FEE_BP = 0.9
MARGIN_BP = 1.0
STALE_MS = 5_000
HOLD_MS = 30_000
LATENCIES_MS = (130, 10)
FEES = (0.9, 1.8, 9.0)
HORIZONS_S = (3, 10, 30, 60)
DRAWS = 50
MIN_DAYS = 10


def read_kind(day_dir: Path, kind: str) -> pd.DataFrame:
    parts = []
    for p in sorted(Path(day_dir).glob(f"{kind}-*.csv.gz")):
        try:
            with gzip.open(p, "rb") as f:
                raw = f.read()
            parts.append(pd.read_csv(io.BytesIO(raw)))
        except Exception:                       # the hour being written can end mid-line; what was read before it stays
            continue
    if not parts:
        return pd.DataFrame()
    df = pd.concat(parts, ignore_index=True)
    return df[df["coin"].astype(str).str.contains(":")]


def days(root: Path = ROOT) -> List[str]:
    return sorted(p.name for p in Path(root).iterdir() if p.is_dir() and any(p.glob("ctx-*.csv.gz"))) if Path(root).exists() else []


def events(bbo: pd.DataFrame, ctx: pd.DataFrame) -> pd.DataFrame:
    """One row per oracle change on one market: t, oracle, mid, spread, g."""
    b = bbo.dropna(subset=["bid", "ask"]).sort_values("recv_ms")
    t_b, bid, ask = b["recv_ms"].to_numpy(np.int64), b["bid"].to_numpy(float), b["ask"].to_numpy(float)
    c = ctx.dropna(subset=["oracle"]).sort_values("recv_ms")
    c = c[c["oracle"].astype(float).diff().fillna(1.0) != 0]
    t = c["recv_ms"].to_numpy(np.int64)
    i = np.searchsorted(t_b, t, "right") - 1
    ok = (i >= 0) & (t - t_b[np.maximum(i, 0)] <= STALE_MS)
    i, t, orc = i[ok], t[ok], c["oracle"].to_numpy(float)[ok]
    mid = (bid[i] + ask[i]) / 2
    return pd.DataFrame({"t": t, "oracle": orc, "mid": mid, "spread_bp": (ask[i] - bid[i]) / mid * 1e4, "g": (orc / mid - 1) * 1e4})


def trades(ev: pd.DataFrame, bbo: pd.DataFrame, latency_ms: int, fee_bp: float = FEE_BP) -> pd.DataFrame:
    """The rule on one market's day. pnl_bp for the oracle's side and for the other side at the same moments, both net of fees."""
    b = bbo.dropna(subset=["bid", "ask"]).sort_values("recv_ms")
    t_b, bid, ask = b["recv_ms"].to_numpy(np.int64), b["bid"].to_numpy(float), b["ask"].to_numpy(float)
    out, busy_until = [], -1
    for r in ev.itertuples(index=False):
        if r.t < busy_until or abs(r.g) < r.spread_bp / 2 + FEE_BP + MARGIN_BP:
            continue
        j = np.searchsorted(t_b, r.t + latency_ms, "left")
        k = np.searchsorted(t_b, r.t + latency_ms + HOLD_MS, "left")
        if k >= len(t_b) or j >= len(t_b):
            break
        long_bp = (bid[k] / ask[j] - 1) * 1e4 - 2 * fee_bp
        short_bp = (bid[j] / ask[k] - 1) * 1e4 - 2 * fee_bp
        side = 1 if r.g > 0 else -1
        out.append({"t": r.t, "g": r.g, "side": side, "pnl_bp": long_bp if side > 0 else short_bp, "other_bp": short_bp if side > 0 else long_bp})
        busy_until = r.t + latency_ms + HOLD_MS
    return pd.DataFrame(out)


def drift(ev: pd.DataFrame, bbo: pd.DataFrame) -> Dict[str, float]:
    """Correlation of the mid's later move with g, per horizon (does the book close the gap?)."""
    b = bbo.dropna(subset=["bid", "ask"]).sort_values("recv_ms")
    t_b, mid = b["recv_ms"].to_numpy(np.int64), ((b["bid"] + b["ask"]) / 2).to_numpy(float)
    res = {}
    for h in HORIZONS_S:
        k = np.searchsorted(t_b, ev["t"].to_numpy(np.int64) + h * 1000, "left")
        ok = k < len(t_b)
        if ok.sum() < 30:
            continue
        move = (mid[k[ok]] / ev["mid"].to_numpy(float)[ok] - 1) * 1e4
        res[f"{h}s"] = {"corr": round(float(np.corrcoef(ev["g"].to_numpy(float)[ok], move)[0, 1]), 3),
                        "beta": round(float(np.polyfit(ev["g"].to_numpy(float)[ok], move, 1)[0]), 3)}
    return res


def t_stat(x: np.ndarray) -> float:
    x = np.asarray(x, float)
    return float(x.mean() / x.std(ddof=1) * np.sqrt(len(x))) if len(x) > 2 and x.std(ddof=1) > 0 else 0.0


def run(phase: str = "dev", root: Path = ROOT, seed: int = 7) -> dict:
    ds = days(root)
    cut = int(np.ceil(len(ds) * 2 / 3))
    use = ds[:cut] if phase == "dev" else ds[cut:]
    rng = np.random.default_rng(seed)
    rows, drifts = [], []
    for d in use:
        bbo, ctx = read_kind(Path(root) / d, "bbo"), read_kind(Path(root) / d, "ctx")
        if bbo.empty or ctx.empty:
            continue
        for coin, cb in bbo.groupby("coin"):
            cc = ctx[ctx["coin"] == coin]
            if cc.empty:
                continue
            ev = events(cb, cc)
            if len(ev) < 10:
                continue
            drifts.append(drift(ev, cb))
            for lat in LATENCIES_MS:
                for fee in FEES:
                    tr = trades(ev, cb, lat, fee)
                    if len(tr):
                        tr = tr.assign(day=d, coin=coin, latency=lat, fee=fee,
                                       us_hours=((tr["t"] // 60000) % 1440).between(13 * 60 + 30, 20 * 60))
                        rows.append(tr)
    res = pd.concat(rows, ignore_index=True) if rows else pd.DataFrame()
    out = {"phase": phase, "days": use, "early": len(ds) < MIN_DAYS, "readings": []}
    for (lat, fee), g in (res.groupby(["latency", "fee"]) if len(res) else []):
        daily = g.groupby("day")["pnl_bp"].sum()
        other = g.groupby("day")["other_bp"].sum()
        rand = np.array([np.where(rng.random(len(g)) < 0.5, g["pnl_bp"], g["other_bp"]) for _ in range(DRAWS)])
        rand_daily = pd.DataFrame(rand.T, index=g["day"].values).groupby(level=0).sum().mean(axis=1)
        out["readings"].append({"latency_ms": int(lat), "fee_bp": float(fee), "trades": int(len(g)), "per_day": round(len(g) / max(1, g["day"].nunique()), 1),
                                "mean_bp": round(float(g["pnl_bp"].mean()), 2), "t_days": round(t_stat(daily.values), 2),
                                "random_mean_bp": round(float(rand.mean()), 2), "paired_t": round(t_stat((daily - rand_daily).values), 2),
                                "other_side_mean_bp": round(float(other.sum() / len(g)), 2),
                                "us_hours_mean_bp": round(float(g.loc[g["us_hours"], "pnl_bp"].mean()), 2) if g["us_hours"].any() else None,
                                "by_coin": g.groupby("coin")["pnl_bp"].agg(["count", "mean"]).round(2).to_dict("index")})
    judged = [r for r in out["readings"] if r["latency_ms"] == 130 and r["fee_bp"] == 0.9]
    double = [r for r in out["readings"] if r["latency_ms"] == 130 and r["fee_bp"] == 1.8]
    if out["early"] or not judged:
        out["verdict"] = "early: fewer than %d recorded days" % MIN_DAYS if out["early"] else "no trades"
    else:
        j, dd = judged[0], (double[0] if double else {"mean_bp": -1})
        ok = j["mean_bp"] > 0 and j["t_days"] >= 2 and j["paired_t"] >= 2 and dd["mean_bp"] > 0
        out["verdict"] = "PASS" if ok else "FAIL"
    if drifts:
        keys = sorted({k for d in drifts for k in d})
        out["drift"] = {k: round(float(np.nanmean([d[k]["corr"] for d in drifts if k in d])), 3) for k in keys}
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    print(json.dumps({k: v for k, v in out.items() if k != "readings"}, indent=1, default=str))
    for r in out["readings"]:
        print({k: v for k, v in r.items() if k != "by_coin"})
    return out


if __name__ == "__main__":
    run("holdout" if "holdout" in sys.argv[1:] else "dev")
