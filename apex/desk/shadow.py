"""Shadow book: every Throne strategy runs forward on live Hyperliquid 15-minute bars with no capital, scored net of costs.

Each run re-simulates from the fixed start with throne_test.simulate, the same code as the backtest, so there is no state
to corrupt and a crash loses nothing. A strategy's record can only come from bars after START.

Pre-registered 2026-11-04. CANDIDATE needs >= 100 trades over >= 8 weeks, mean net R > 0 and t >= 2.7. FAILED needs the same
sample with mean net R <= 0. CANDIDATE changes nothing by itself: moving a part to FUNDED is a registry edit, made by the owner.

Run:  python -m apex.desk.shadow
"""
from __future__ import annotations

import json
import logging
import math
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional

import numpy as np
import pandas as pd

from ..throne_test import BAR, COINS, STRATEGIES, VARIANTS, WINDOW, build, simulate

START = pd.Timestamp("2026-11-04 00:00")
RUN_EVERY_H = 6.0
MIN_TRADES, MIN_WEEKS, MIN_T = 100, 8.0, 2.7
NAMES = [n for n in STRATEGIES if n != "breakout"] + list(VARIANTS)      # default breakout cannot trade


def fetch_15m(coin: str, cache_dir: Path, now: pd.Timestamp, post: Optional[Callable] = None) -> pd.DataFrame:
    """Closed 15-minute bars from before START's warm-up to now, cached and topped up."""
    if post is None:
        from ..live.crypto_book import _post as post
    path = Path(cache_dir) / f"{coin}.parquet"
    old = pd.read_parquet(path) if path.exists() else None
    first = START - BAR * (WINDOW + 4)
    since = old.index[-1] if old is not None and len(old) else first
    rows = post({"type": "candleSnapshot", "req": {"coin": coin, "interval": "15m", "startTime": int(since.timestamp() * 1000), "endTime": int(now.timestamp() * 1000)}})
    new = pd.DataFrame({"open": [float(r["o"]) for r in rows], "high": [float(r["h"]) for r in rows], "low": [float(r["l"]) for r in rows],
                        "close": [float(r["c"]) for r in rows], "qvol": [float(r["v"]) * float(r["c"]) for r in rows]},
                       index=pd.to_datetime([r["t"] for r in rows], unit="ms"))
    df = pd.concat([x for x in (old, new) if x is not None and len(x)]) if len(new) or old is not None else new
    df = df[~df.index.duplicated(keep="last")].sort_index()
    df = df[df.index + BAR <= now]
    Path(cache_dir).mkdir(parents=True, exist_ok=True)
    df.to_parquet(path)
    return df


def _sim(name: str, coin: str, bars: pd.DataFrame) -> List[dict]:
    logging.disable(logging.CRITICAL)
    from ..throne.regime_detector import RegimeDetector
    keep = ("t_in", "t_out", "dir", "entry", "exit", "why", "r", "conf")
    return [{"strategy": name, "coin": coin, **{k: t[k] for k in keep}} for t in simulate(build(name), bars, f"{coin}/USDT", RegimeDetector())
            if t["t_in"] >= START]


def verdict(r: np.ndarray, weeks: float) -> dict:
    n, mean = len(r), float(r.mean()) if len(r) else 0.0
    sd = float(r.std(ddof=1)) if n > 1 else 0.0
    t = mean / sd * math.sqrt(n) if sd > 0 else 0.0
    v = "COLLECTING"
    if n >= MIN_TRADES and weeks >= MIN_WEEKS:
        v = "CANDIDATE" if mean > 0 and t >= MIN_T else ("FAILED" if mean <= 0 else "COLLECTING")
    return {"trades": n, "mean_r": round(mean, 4), "t": round(t, 2), "win": round(float((r > 0).mean()), 3) if n else None, "verdict": v}


def summarize(trades: pd.DataFrame, now: pd.Timestamp, names=NAMES) -> Dict[str, dict]:
    weeks = (now - START) / pd.Timedelta(weeks=1)
    return {n: verdict(trades.loc[trades["strategy"] == n, "r"].to_numpy(float) if len(trades) else np.array([]), weeks) for n in names}


def run(state_dir: str = "state/desk/shadow", cache_dir: str = "data/live_hl_15m", now: Optional[pd.Timestamp] = None, coins=COINS, names=NAMES,
        workers: int = 8, post: Optional[Callable] = None, pause: float = 0.3) -> dict:
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    out = Path(state_dir)
    out.mkdir(parents=True, exist_ok=True)
    bars = {}
    for c in coins:
        bars[c] = fetch_15m(c, Path(cache_dir), now, post)
        time.sleep(pause)
    jobs = [(n, c) for n in names for c in coins if len(bars[c]) > WINDOW]
    if workers <= 1:
        results = [_sim(n, c, bars[c]) for n, c in jobs]
    else:
        with ProcessPoolExecutor(workers) as pool:
            results = list(pool.map(_sim, [j[0] for j in jobs], [j[1] for j in jobs], [bars[j[1]] for j in jobs]))
    rows = [t for res in results for t in res]
    trades = pd.DataFrame(rows, columns=["strategy", "coin", "t_in", "t_out", "dir", "entry", "exit", "why", "r", "conf"])
    trades.to_parquet(out / "trades.parquet")
    summary = {"as_of": str(now), "start": str(START), "last_bar": str(max(b.index[-1] for b in bars.values() if len(b))) if bars else None, "strategies": summarize(trades, now, names)}
    tmp = out / "summary.tmp"
    tmp.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    tmp.replace(out / "summary.json")
    return summary


def due(state_dir: str = "state/desk/shadow", every_h: float = RUN_EVERY_H) -> bool:
    p = Path(state_dir) / "summary.json"
    return not p.exists() or (time.time() - p.stat().st_mtime) >= every_h * 3600 - 300


if __name__ == "__main__":
    s = run()
    print(json.dumps(s, indent=2))
