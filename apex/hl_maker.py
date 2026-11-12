"""Could resting orders beat crossing the spread? Rules and bar are in docs/HL_EDGE.md, fixed before any result.

python -m apex.hl_maker        reads data/hl/tape and prints the result per coin and on hl_core's weights

Each path is costed against the mid at the decision, so a fill just before the price runs away is charged for it. Reads only.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Iterable, Optional

import numpy as np
import pandas as pd

from apex.tape_io import hour_paths

from .hl_recorder import ROOT, read_tape

PERP_TAKER_BP, PERP_MAKER_BP = 4.5, 1.5
SPOT_TAKER_BP, SPOT_MAKER_BP = 7.0, 4.0
EVERY_MS = 300_000
HORIZONS_MIN = (1, 5, 15)
MAX_BBO_AGE_MS = 30_000
BAR_BP = 1.0
BAR_DAYS = 30


def simulate(bbo: pd.DataFrame, trades: pd.DataFrame, t0: int, side: int, horizon_ms: int, taker_bp: float = PERP_TAKER_BP, maker_bp: float = PERP_MAKER_BP) -> Optional[dict]:
    """side +1 buys at the bid, -1 sells at the ask. bbo and trades are one coin's, sorted by time. None when the decision or the crossing has no fresh quote."""
    i = bbo["time"].searchsorted(t0, side="right") - 1
    if i < 0 or t0 - bbo["time"].iloc[i] > MAX_BBO_AGE_MS:
        return None
    q = bbo.iloc[i]
    if not (q["bid"] > 0 and q["ask"] > q["bid"]):
        return None
    mid = (q["bid"] + q["ask"]) / 2
    px, queue = (q["bid"], q["bid_sz"]) if side > 0 else (q["ask"], q["ask_sz"])
    taker = taker_bp + (q["ask"] - mid) / mid * 1e4
    t1 = t0 + horizon_ms
    tr = trades[(trades["time"] > t0) & (trades["time"] <= t1)]
    through = (tr["px"] < px) if side > 0 else (tr["px"] > px)
    hit_side = "A" if side > 0 else "B"                    # a seller crossing is what reaches a resting bid
    at_px = tr[(tr["px"] == px) & (tr["side"] == hit_side)]
    done_at = tr.loc[through, "time"].min() if through.any() else np.inf
    if len(at_px):
        cum = at_px["sz"].cumsum()
        past = cum > queue
        if past.any():
            done_at = min(done_at, at_px.loc[past.idxmax(), "time"])
    if np.isfinite(done_at):
        return {"filled": True, "taker_bp": taker, "maker_bp": maker_bp + side * (px - mid) / mid * 1e4, "wait_s": (done_at - t0) / 1000}
    j = bbo["time"].searchsorted(t1, side="right") - 1
    if j < 0 or t1 - bbo["time"].iloc[j] > MAX_BBO_AGE_MS:
        return None
    later = bbo.iloc[j]
    cross = later["ask"] if side > 0 else later["bid"]
    if not cross > 0:
        return None
    return {"filled": False, "taker_bp": taker, "maker_bp": taker_bp + side * (cross - mid) / mid * 1e4, "wait_s": horizon_ms / 1000}


def coin_result(bbo: pd.DataFrame, trades: pd.DataFrame, horizon_min: int, taker_bp: float = PERP_TAKER_BP, maker_bp: float = PERP_MAKER_BP) -> dict:
    bbo = bbo.dropna(subset=["bid", "ask"]).sort_values("time").reset_index(drop=True)
    trades = trades.sort_values("time").reset_index(drop=True)
    if not len(bbo):
        return {"n": 0}
    h = horizon_min * 60_000
    rows = []
    for t in range(int(bbo["time"].iloc[0]), int(bbo["time"].iloc[-1]) - h, EVERY_MS):
        for side in (1, -1):
            r = simulate(bbo, trades, t, side, h, taker_bp, maker_bp)
            if r:
                rows.append(r)
    if not rows:
        return {"n": 0}
    d = pd.DataFrame(rows)
    saved = d["taker_bp"] - d["maker_bp"]
    return {"n": len(d), "fill_rate": float(d["filled"].mean()), "taker_bp": float(d["taker_bp"].mean()), "maker_bp": float(d["maker_bp"].mean()), "saved_bp": float(saved.mean()),
            "saved_se": float(saved.std(ddof=1) / np.sqrt(len(d))) if len(d) > 1 else float("nan")}


def tape_days(root: Path = ROOT) -> float:
    files = hour_paths(root, "bbo")
    return len(files) / 24.0


def run(root: Path = ROOT, weights: Optional[Dict[str, float]] = None) -> Dict[int, pd.DataFrame]:
    bbo, tr = read_tape("bbo", root), read_tape("trades", root)
    out = {}
    for h in HORIZONS_MIN:
        rows = {}
        for c, g in bbo.groupby("coin"):
            fees = (SPOT_TAKER_BP, SPOT_MAKER_BP) if str(c).startswith("@") else (PERP_TAKER_BP, PERP_MAKER_BP)
            rows[c] = coin_result(g, tr[tr["coin"] == c], h, *fees)
        out[h] = pd.DataFrame(rows).T
    return out


def verdict(saved_median: float, saved_weighted: float, days: float) -> str:
    if days < BAR_DAYS:
        return f"TOO LITTLE TAPE: {days:.1f} of {BAR_DAYS} days. Keep taker costs."
    return "USE MAKER ORDERS" if saved_median >= BAR_BP and saved_weighted >= BAR_BP else "KEEP TAKER ORDERS"


def main() -> None:
    days = tape_days()
    tg = Path("state/fund/hl_shadow/hl_core_targets.json")
    w: Dict[str, float] = {}
    if tg.exists():
        t = json.loads(tg.read_text(encoding="utf-8"))
        w = {c: abs(float(x)) for c, x in t["binance_sleeve_perps"].items()}
        w["HYPE"] = w.get("HYPE", 0.0) + abs(float(t["hype_sleeve"]["perp_HYPE"]))
    print(f"tape: {days:.2f} days")
    res = run()
    for h, d in res.items():
        d = d[d["n"].fillna(0) > 0].astype(float)
        if not len(d):
            print(f"{h} min: no decisions yet")
            continue
        ww = pd.Series(w).reindex(d.index).fillna(0.0)
        weighted = float((d["saved_bp"] * ww).sum() / ww.sum()) if ww.sum() > 0 else float("nan")
        med = float(d["saved_bp"].median())
        print(f"\n{h} min: {int(d['n'].sum())} decisions. Saved per side: median coin {med:.2f} bp, hl_core weights {weighted:.2f} bp. Fill rate median {d['fill_rate'].median():.0%}. {verdict(med, weighted, days)}")
        print(d.sort_values("saved_bp", ascending=False).round(2).to_string())


if __name__ == "__main__":
    main()
