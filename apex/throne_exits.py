"""Cluster 221: Throne's own trade management, never tested. Each strategy's entries from cluster 30, managed by its Throne exit profile.

Cluster 30 (apex/throne_test.py) used one fixed stop and target, and THRONE_AUDIT.md named the smart exit manager and partial exits as untested.
Throne's live code manages every position by a per-strategy profile in throne/execution/smart_exit_manager.py (read only; the profiles are loaded
from that file at run time, not copied): breakeven after x R, a trail after y R at a share of the best move, a partial close at z R, a time exit.

Registered before any result (2026-11-08):
  entries   the same simulate() as cluster 30: 10 coins, 15-minute bars, 2024-01-01..2025-12-31, default parameters, next-bar-open fills
  exits     the strategy's profile, bar by bar from entry: the stop as it stands is checked first, then the target, then the partial limit;
            breakeven and the trail move the stop for the next bar from the best excursion so far; the time exit closes at that bar's close.
            Thesis decay is left out: it needs the LSTM score, which clusters 212 and 213 found cannot pay its way
  cost      13 bp a round trip on the whole position, as cluster 30
  control   the same entries with a random side, the same stop and target distances, through the same profile
  pass      mean net R > 0 with t >= 2, above the control's mean, for a strategy. A pass then needs breadth and a holdout like any other rule
One trial cluster for all seven.

python -m apex.throne_exits
"""
from __future__ import annotations

import importlib.util
import json
import math
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Dict, List

import numpy as np

sys.dont_write_bytecode = True

SMART = Path(r"C:\Users\User\HQ\01_INTAFACED\Platform\Workspace_Versions\platform-workspace\unified-platform\backend\engine\trading\throne\execution\smart_exit_manager.py")
PROFILE_OF = {"liquidity_sweep": "cluster1.liquidity_sweep", "trend_continuation": "cluster1.trend_continuation", "breakout_rr125": "cluster1.breakout",
              "momentum": "cluster1.momentum", "mean_reversion": "cluster7.mean_reversion", "scalping": "cluster6.scalper", "sr_fibo": "cluster2.sr_fibo"}


def profiles() -> Dict[str, dict]:
    spec = importlib.util.spec_from_file_location("throne_smart_exits", SMART)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m.EXIT_PROFILES


def manage(d: int, entry: float, sl: float, tp: float, i0: int, o, h, l, c, prof: dict, cost_bp: float = 13.0) -> float:
    """Net R of one position under a Throne exit profile."""
    risk = abs(entry - sl)
    if risk <= 0:
        return 0.0
    stop, left, booked, best = sl, 1.0, 0.0, 0.0
    part_r, part_pct = prof.get("partial_close_at_r"), float(prof.get("partial_close_pct") or 0.0)
    part_done = not part_r or part_pct <= 0
    be_r, tr_r, tr_pct = prof.get("breakeven_at_r"), prof.get("trail_after_r"), float(prof.get("trail_pct_of_max") or 0.0)
    t_exit = prof.get("time_exit_bars")
    r_of = lambda px: d * (px - entry) / risk
    cost_r = cost_bp * 1e-4 * entry / risk
    for i in range(i0, len(o)):
        hit_stop = (l[i] <= stop) if d > 0 else (h[i] >= stop)
        if hit_stop:
            px = min(o[i], stop) if d > 0 else max(o[i], stop)
            return booked + left * r_of(px) - cost_r
        if (h[i] >= tp) if d > 0 else (l[i] <= tp):
            px = max(o[i], tp) if d > 0 else min(o[i], tp)
            return booked + left * r_of(px) - cost_r
        if not part_done:
            lvl = entry + d * part_r * risk
            if (h[i] >= lvl) if d > 0 else (l[i] <= lvl):
                q = min(part_pct, left)
                booked += q * r_of(max(o[i], lvl) if d > 0 else min(o[i], lvl))
                left -= q
                part_done = True
        best = max(best, r_of(h[i]) if d > 0 else r_of(l[i]))
        new_stop = stop
        if be_r is not None and best >= be_r:
            new_stop = max(new_stop, entry) if d > 0 else min(new_stop, entry)
        if tr_r is not None and best >= tr_r and tr_pct > 0:
            trail = entry + d * best * tr_pct * risk
            new_stop = max(new_stop, trail) if d > 0 else min(new_stop, trail)
        stop = new_stop
        if t_exit and i - i0 + 1 >= t_exit:
            return booked + left * r_of(c[i]) - cost_r
    return booked + left * r_of(c[-1]) - cost_r


def run_one(args):
    name, coin = args
    from . import throne_test as tt
    import logging
    logging.disable(logging.CRITICAL)
    from .throne.regime_detector import RegimeDetector
    bars = tt.load_bars(coin)
    trades = tt.simulate(tt.build(name), bars, f"{coin}/USDT", RegimeDetector())
    o, h, l, c = (bars[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    prof = profiles()[PROFILE_OF[name]]
    rng = np.random.default_rng(sum(map(ord, name + coin)) + 221)
    real, ctrl, fixed = [], [], []
    for t in trades:
        e, d = t["entry"], t["dir"]
        sl, tp = e - d * t["sl_dist"], e + d * t["tp_dist"]
        real.append(manage(d, e, sl, tp, t["i_in"], o, h, l, c, prof))
        fixed.append(t["r"])
        rd = int(rng.choice([-1, 1]))
        ctrl.append(manage(rd, e, e - rd * t["sl_dist"], e + rd * t["tp_dist"], t["i_in"], o, h, l, c, prof))
    return name, coin, real, ctrl, fixed


def main() -> dict:
    jobs = [(n, c) for n in PROFILE_OF for c in __import__("apex.throne_test", fromlist=["COINS"]).COINS]
    rows: Dict[str, Dict[str, List[float]]] = {n: {"real": [], "ctrl": [], "fixed": []} for n in PROFILE_OF}
    with ProcessPoolExecutor(max_workers=6) as ex:
        for name, coin, real, ctrl, fixed in ex.map(run_one, jobs):
            rows[name]["real"] += real
            rows[name]["ctrl"] += ctrl
            rows[name]["fixed"] += fixed
    out = {}
    for n, r in rows.items():
        x, cx, fx = (np.asarray(r[k], float) for k in ("real", "ctrl", "fixed"))
        t = float(x.mean() / x.std() * math.sqrt(len(x))) if len(x) > 2 and x.std() > 0 else 0.0
        out[n] = {"trades": int(len(x)), "net_r_smart": round(float(x.mean()), 4) if len(x) else None, "t": round(t, 2),
                  "net_r_fixed_cluster30": round(float(fx.mean()), 4) if len(fx) else None, "control_smart": round(float(cx.mean()), 4) if len(cx) else None,
                  "pass": bool(len(x) and x.mean() > 0 and t >= 2 and x.mean() > cx.mean())}
    return out


if __name__ == "__main__":
    r = main()
    Path("reports").mkdir(exist_ok=True)
    Path("reports/throne_exits_221.json").write_text(json.dumps(r, indent=1), encoding="utf-8")
    print(json.dumps(r, indent=1))
