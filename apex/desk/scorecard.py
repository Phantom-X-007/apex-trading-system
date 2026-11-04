"""Scorecard for the Analyst. Trial cluster 31; each provider and model is scored separately.

Pre-registered 2026-11-04, before any call exists:
  entry    live mid when the call was logged; exit is the close of the first hourly bar ending at or after entry + horizon
  cost     13 bp round trip. Flat calls are counted but not scored.
  control  random direction on the same coin, time and horizon (seeded)
  unit     one batch = one independent observation, since calls in a batch share one market view. t is across batches.
  EARNED   needs >= 300 directional calls over >= 60 batches, batch mean net > 0 with t >= 2, and above the control.
  FAILED   the same sample sizes with batch mean net <= 0.
Otherwise COLLECTING. EARNED is evidence only: it changes no sizing and places no order. Giving the Analyst any
influence would be a separate decision, tested as its own trial.
"""
from __future__ import annotations

import math
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

COST_BP = 13.0
MIN_CALLS, MIN_BATCHES = 300, 60


def score_calls(calls: List[dict], P: pd.DataFrame, cost_bp: float = COST_BP, seed: int = 31) -> pd.DataFrame:
    rng, rows = np.random.default_rng(seed), []
    for c in calls:
        if c.get("view") == "flat" or not c.get("mid") or c["coin"] not in P:
            continue
        t0 = pd.Timestamp(c["batch"]).tz_localize(None) if pd.Timestamp(c["batch"]).tzinfo is None else pd.Timestamp(c["batch"]).tz_convert(None)
        bar_end = P.index + pd.Timedelta(hours=1)
        after = P[c["coin"]][bar_end >= t0 + pd.Timedelta(hours=int(c["horizon_h"]))].dropna()
        ctrl_side = int(rng.choice([-1, 1]))                  # drawn for every scorable call so results are stable over time
        if after.empty:
            continue
        move = float(after.iloc[0]) / float(c["mid"]) - 1
        side = 1 if c["view"] == "long" else -1
        rows.append({"batch": c["batch"], "provider": c.get("provider"), "model": c.get("model"), "role": c.get("role", ""), "coin": c["coin"], "side": side,
                     "horizon_h": c["horizon_h"], "confidence": c.get("confidence"), "net_bp": side * move * 1e4 - cost_bp,
                     "control_bp": ctrl_side * move * 1e4 - cost_bp})
    return pd.DataFrame(rows)


def summarize(scored: pd.DataFrame, by: tuple = ("provider", "model")) -> List[dict]:
    if scored.empty:
        return []
    out = []
    for key, g in scored.groupby(list(by)):
        prov, model = key[0], key[-1] if len(by) == 2 else ""
        b = g.groupby("batch")["net_bp"].mean()
        t = float(b.mean() / b.std(ddof=1) * math.sqrt(len(b))) if len(b) > 1 and b.std(ddof=1) > 0 else 0.0
        mean, ctrl = float(g["net_bp"].mean()), float(g["control_bp"].mean())
        enough = len(g) >= MIN_CALLS and len(b) >= MIN_BATCHES
        verdict = "COLLECTING"
        if enough:
            verdict = "EARNED" if b.mean() > 0 and t >= 2 and mean > ctrl else ("FAILED" if b.mean() <= 0 else "COLLECTING")
        out.append({"provider": prov, "model": model, "calls": int(len(g)), "batches": int(len(b)), "mean_net_bp": round(mean, 1),
                    "t_batches": round(t, 2), "hit": round(float((g["net_bp"] > 0).mean()), 3), "control_bp": round(ctrl, 1), "verdict": verdict})
    return out
