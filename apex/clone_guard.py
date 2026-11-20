"""Clone guard: books that move together count once (APEX 2.0 phase 2, audit finding 6).

Over 9-19 Nov 2026 stack_max held trend, bayes_band, chassis_refined_gold and chassis_robot_breakout, whose daily returns correlated
0.98-1.00: one bet held four times. This finds such groups from the books' own recent daily returns and scales each group so its combined
weight is no larger than its largest member's. It only ever lowers a weight, never raises one, so it is a safety limit and not an allocator
that chases returns (cluster 240 found those did not beat fixed weights on held-out data).

    python -m apex.clone_guard state/fund/hl_shadow        groups among every *_daily.parquet there, at the default threshold

Groups: books joined when their correlation over the last WINDOW days (at least MIN_OVERLAP shared days) is THRESHOLD or more, and every pair in a
group must clear it (complete link), so a chain of near-pairs never merges into one group. Apply it to sleeves, not to books that
already contain several sleeves: a composite correlates with each of its parts and would join them all. Books with too little shared history are left alone and named.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Dict, List, Mapping, Tuple

import numpy as np
import pandas as pd

THRESHOLD = 0.90
WINDOW = 60
MIN_OVERLAP = 10


def groups(returns: Mapping[str, pd.Series], threshold: float = THRESHOLD, window: int = WINDOW,
           min_overlap: int = MIN_OVERLAP) -> Tuple[List[List[str]], List[str]]:
    """Groups of two or more books that move together, and the books with too little history to judge."""
    names = sorted(returns)
    frame = pd.DataFrame({n: pd.Series(returns[n], dtype=float) for n in names}).sort_index()
    frame = frame.iloc[-window:] if window else frame
    short = [n for n in names if frame[n].count() < min_overlap or frame[n].std() == 0]
    live = [n for n in names if n not in short]
    corr = frame[live].corr(min_periods=min_overlap)
    clusters: List[List[str]] = [[n] for n in live]

    def link(a: List[str], b: List[str]) -> float:            # complete link: the weakest pair decides, so a chain of near-pairs never merges
        vals = [corr.at[x, y] for x in a for y in b]
        return float(min(vals)) if vals and all(pd.notna(v) for v in vals) else -1.0
    while True:
        best, pair = threshold, None
        for i in range(len(clusters)):
            for j in range(i + 1, len(clusters)):
                v = link(clusters[i], clusters[j])
                if v >= best:
                    best, pair = v, (i, j)
        if pair is None:
            break
        i, j = pair
        clusters[i] = clusters[i] + clusters[j]
        del clusters[j]
    found = {c[0]: c for c in clusters}
    return sorted((sorted(g) for g in found.values() if len(g) > 1), key=lambda g: (-len(g), g)), short


def guard(weights: Mapping[str, float], returns: Mapping[str, pd.Series], **kw) -> Tuple[Dict[str, float], List[dict]]:
    """Weights with every group of clones scaled so its gross weight equals its largest member's. Signs are kept."""
    out = {k: float(v) for k, v in weights.items()}
    notes: List[dict] = []
    held = {k: returns[k] for k in weights if k in returns}
    for g in groups(held, **kw)[0]:
        gross = sum(abs(out[n]) for n in g)
        cap = max(abs(out[n]) for n in g)
        if gross <= cap or gross == 0:
            continue
        k = cap / gross
        for n in g:
            out[n] *= k
        notes.append({"group": g, "gross_before": round(gross, 6), "gross_after": round(cap, 6), "scale": round(k, 4)})
    return out, notes


def _load(folder: Path) -> Dict[str, pd.Series]:
    out = {}
    for p in sorted(folder.glob("*_daily.parquet")):
        d = pd.read_parquet(p)
        r = d["net"] if "net" in d else (d["gross"] + d["fund"] - d["cost"]) if {"gross", "fund", "cost"} <= set(d) else None
        if r is not None:
            r.index = pd.to_datetime(r.index)
            out[p.name.replace("_daily.parquet", "")] = r.astype(float)
    return out


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    folder = Path(argv[0] if argv else "state/fund/hl_shadow")
    g, short = groups(_load(folder))
    print(json.dumps({"threshold": THRESHOLD, "window_days": WINDOW, "groups": g, "too_little_history": short}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
