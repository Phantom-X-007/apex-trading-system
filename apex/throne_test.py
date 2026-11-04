"""Trial cluster 30: Throne OS technical strategies, run exactly as Throne's scheduler runs them.

Pre-registered before any result was seen (2026-11-04):
  strategies  the seven self-contained technical strategies in apex/throne/strategies, default parameters,
              no optimisation (Throne's own scheduler disables its optimiser as in-sample only)
  data        15-minute bars resampled from data/m1, 10 coins, 2024-01-01 .. 2025-12-31 ONLY.
              2026 is the locked holdout and is refused by load_bars(); it is not touched here.
  view        last 200 bars with the regime injected, as scheduler._run_signals_tiered_inner does
  fills       Throne's BacktestEngine model: signal on bar i close, fill at bar i+1 open, one position per
              coin and strategy, stop checked before target inside a bar, fixed stop/target from the signal.
              One change, against us only where it applies: a bar that gaps through a level fills at the open.
  clock       each strategy's now() returns the simulated bar time (see SimClock), and closed trades are reported
              through on_trade_closed as strategy_manager does live, so daily limits and auto-pause work
  costs       13 bp round trip (2 x (4.5 bp taker + 2 bp slippage)), funding not charged (short holds)
  control     same signal times and stop/target distances, random direction (seeded)
  book        each trade risks 0.5 % of equity at the stop; daily returns summed across coins
  PASS needs ALL of: >= 100 trades, mean net R > 0 with t >= 2, book Sharpe >= 0.5, 2024 and 2025 both
              positive, and mean net R above the random control.

Not tested here: partial take-profits and Throne's smart exit manager (its backtester does not model them
either), LSTM strategies (the checkpoint was already scored in MASTER_PLAN s1), HFT (needs ticks and L2) and
crypto_bot (depends on the old strategy_ package).

Run:  python -m apex.throne_test [--workers 24] [--smoke]
"""
from __future__ import annotations

import argparse
import importlib
import json
import logging
import math
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime as _dt, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
COINS = ["BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "AVAX", "LINK", "ADA", "SUI"]
STRATEGIES = {
    "liquidity_sweep": ("liquidity_sweep", "LiquiditySweepStrategy"),
    "trend_continuation": ("trend_continuation", "TrendContinuationStrategy"),
    "breakout": ("breakout_strategy", "BreakoutStrategy"),
    "momentum": ("momentum_strategy", "MomentumStrategy"),
    "mean_reversion": ("mean_reversion_strategy", "MeanReversionStrategy"),
    "scalping": ("scalping_strategy", "ScalpingStrategy"),
    "sr_fibo": ("sr_fibo_wrapper", "SRFiboStrategy"),
}
# Declared before its result was seen. Default breakout cannot trade (see docs/THRONE_AUDIT.md): with no detected range,
# stop and first target are both 2 ATR, a reward:risk of 1.0, and its own gate needs 1.2. 1.25 is the smallest round
# multiple that clears the gate on that path. Same trial cluster; counted as one extra variant.
VARIANTS = {"breakout_rr125": ("breakout", {"tp1_range_mult": 1.25})}
DEV_START, DEV_END = pd.Timestamp("2024-01-01"), pd.Timestamp("2026-01-01")   # end exclusive: 2026 is locked
WINDOW = 200
BAR = pd.Timedelta(minutes=15)
COST_BP = 13.0
RISK_PER_TRADE = 0.005


def load_bars(coin: str, end: pd.Timestamp = DEV_END, tf: str = "15min", data_dir: Optional[Path] = None) -> pd.DataFrame:
    if end > DEV_END:
        raise ValueError("2026 is the locked holdout: this test must not read it")
    d = pd.read_parquet((data_dir or ROOT / "data" / "m1") / f"{coin}.parquet", columns=["open", "high", "low", "close", "qvol"])
    d = d[(d.index >= DEV_START) & (d.index < end)]
    return d.resample(tf).agg({"open": "first", "high": "max", "low": "min", "close": "last", "qvol": "sum"}).dropna()


def exit_of(direction: int, sl: float, tp: float, o: float, h: float, l: float) -> Optional[Tuple[float, str]]:
    """Exit on one bar, stop before target. A bar that opens beyond a level fills at the open."""
    if direction > 0:
        if l <= sl:
            return min(o, sl), "stop"
        if h >= tp:
            return max(o, tp), "target"
    else:
        if h >= sl:
            return max(o, sl), "stop"
        if l <= tp:
            return min(o, tp), "target"
    return None


def net_r(direction: int, entry: float, exit_px: float, sl_dist: float, cost_bp: float = COST_BP) -> float:
    return (direction * (exit_px - entry) - entry * cost_bp * 1e-4) / sl_dist


class SimClock(_dt):
    """Replaces `datetime` inside a strategy module so now() is the bar being simulated, not today's wall clock.
    The strategies read now() for daily signal limits, session filters and auto-pause expiry; with the wall clock
    a backtest would see one endless "today" and the session of the moment the test was run."""
    current: _dt = _dt(2024, 1, 1, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        c = cls.current
        return cls(c.year, c.month, c.day, c.hour, c.minute, c.second, tzinfo=tz or timezone.utc)


def simulate(strategy, bars: pd.DataFrame, pair: str, regime_detector=None, window: int = WINDOW,
             cost_bp: float = COST_BP, end_i: Optional[int] = None) -> List[dict]:
    """Bar by bar, one position at a time, the strategy sees only bars up to and including i."""
    from apex.throne.types import Direction, MarketData, MarketType
    sys.modules[type(strategy).__module__].datetime = SimClock
    o, h, l, c = (bars[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    v = bars["qvol"].to_numpy(float)
    ts = [t.to_pydatetime() for t in bars.index]
    n = len(bars) if end_i is None else min(end_i, len(bars))
    trades, pos, pending = [], None, None
    for i in range(window, n):
        SimClock.current = (bars.index[i] + BAR).to_pydatetime().replace(tzinfo=timezone.utc)   # bar i has closed
        if pending is not None:
            sig, pending = pending, None
            d = 1 if sig.direction == Direction.LONG else -1
            sl_dist = abs(o[i] - sig.stop_loss)
            wrong_side = (d > 0 and (sig.stop_loss >= o[i] or sig.take_profit <= o[i])) or \
                         (d < 0 and (sig.stop_loss <= o[i] or sig.take_profit >= o[i]))
            if sl_dist > 0 and not wrong_side:       # the open already passed a level: Throne would be invalid, skip
                pos = {"d": d, "entry": o[i], "sl": sig.stop_loss, "tp": sig.take_profit, "i": i, "sl_dist": sl_dist,
                       "tp_dist": abs(sig.take_profit - o[i]), "conf": float(sig.confidence)}
        if pos is not None:
            ex = exit_of(pos["d"], pos["sl"], pos["tp"], o[i], h[i], l[i])
            if ex is not None:
                px, why = ex
                trades.append({"t_in": bars.index[pos["i"]], "t_out": bars.index[i], "i_in": pos["i"], "dir": pos["d"],
                               "entry": pos["entry"], "exit": px, "why": why, "sl_dist": pos["sl_dist"],
                               "tp_dist": pos["tp_dist"], "conf": pos["conf"],
                               "r": net_r(pos["d"], pos["entry"], px, pos["sl_dist"], cost_bp),
                               "r_gross": net_r(pos["d"], pos["entry"], px, pos["sl_dist"], 0.0)})
                r = trades[-1]["r"]
                # as strategy_manager does live: this drives each strategy's history and loss-streak auto-pause
                strategy.on_trade_closed({"r_multiple": r, "pnl": r, "is_win": r > 0, "pair": pair})
                pos = None
        if pos is None and i < n - 1:
            a = i + 1 - window
            md = MarketData(pair=pair, timeframe="15m", market=MarketType.CRYPTO,
                            opens=o[a:i + 1].tolist(), highs=h[a:i + 1].tolist(), lows=l[a:i + 1].tolist(),
                            closes=c[a:i + 1].tolist(), volumes=v[a:i + 1].tolist(), timestamps=ts[a:i + 1])
            if regime_detector is not None:
                try:
                    r = regime_detector.detect(md)
                    md.extra["regime"] = r[0] if isinstance(r, tuple) else r
                except Exception:
                    pass
            sig = strategy.generate_signal(md)
            if sig is not None:
                pending = sig
    return trades


def control_r(trades: List[dict], bars: pd.DataFrame, seed: int, cost_bp: float = COST_BP) -> np.ndarray:
    """Random direction at the same entries with the same stop and target distances."""
    o, h, l = (bars[k].to_numpy(float) for k in ("open", "high", "low"))
    rng, out = np.random.default_rng(seed), []
    for t in trades:
        d, e = int(rng.choice([-1, 1])), t["entry"]
        sl, tp = e - d * t["sl_dist"], e + d * t["tp_dist"]
        for i in range(t["i_in"], len(o)):
            ex = exit_of(d, sl, tp, o[i], h[i], l[i])
            if ex is not None:
                out.append(net_r(d, e, ex[0], t["sl_dist"], cost_bp))
                break
    return np.asarray(out, float)


def build(name: str):
    base, overrides = VARIANTS.get(name, (name, {}))
    mod, cls = STRATEGIES[base]
    s = getattr(importlib.import_module(f"apex.throne.strategies.{mod}"), cls)()
    s._parameters.update(overrides)
    return s


def run_one(name: str, coin: str, end_i: Optional[int] = None) -> dict:
    logging.disable(logging.CRITICAL)
    from apex.throne.regime_detector import RegimeDetector
    bars = load_bars(coin)
    t0 = time.time()
    trades = simulate(build(name), bars, f"{coin}/USDT", RegimeDetector(), end_i=end_i)
    ctrl = control_r(trades, bars, seed=sum(map(ord, name + coin)))   # stable across processes
    return {"strategy": name, "coin": coin, "trades": trades, "control": ctrl.tolist(), "secs": time.time() - t0}


def summarize(name: str, rows: List[dict], risk: float = RISK_PER_TRADE) -> dict:
    tr = [t for r in rows for t in r["trades"]]
    ctrl = np.array([x for r in rows for x in r["control"]], float)
    out = {"strategy": name, "trades": len(tr)}
    if not tr:
        return {**out, "pass": False, "why": "no trades"}
    df = pd.DataFrame(tr)
    r = df["r"].to_numpy(float)
    t_stat = float(r.mean() / r.std(ddof=1) * math.sqrt(len(r))) if len(r) > 1 and r.std(ddof=1) > 0 else 0.0
    day = pd.to_datetime(df["t_out"]).dt.floor("D")
    daily = (df["r"] * risk).groupby(day).sum().reindex(pd.date_range(DEV_START, DEV_END - pd.Timedelta(days=1)), fill_value=0.0)
    sharpe = float(daily.mean() / daily.std() * math.sqrt(365)) if daily.std() > 0 else 0.0
    by_year = daily.groupby(daily.index.year).sum()
    y24, y25 = float(by_year.get(2024, 0.0)), float(by_year.get(2025, 0.0))
    cm = float(ctrl.mean()) if len(ctrl) else 0.0
    eq = (1 + daily).cumprod()
    out.update(win=round(float((r > 0).mean()), 3), mean_r=round(float(r.mean()), 4), mean_r_gross=round(float(df["r_gross"].mean()), 4),
               t=round(t_stat, 2), sharpe=round(sharpe, 2), ret_2024=round(y24, 3), ret_2025=round(y25, 3),
               max_dd=round(float((eq / eq.cummax() - 1).min()), 3), control_r=round(cm, 4),
               median_stop_bp=round(float((df["sl_dist"] / df["entry"]).median() * 1e4), 1),
               trades_per_day=round(len(r) / len(daily), 2))
    checks = {"trades>=100": len(r) >= 100, "mean_r>0,t>=2": r.mean() > 0 and t_stat >= 2, "sharpe>=0.5": sharpe >= 0.5,
              "both_years_up": y24 > 0 and y25 > 0, "beats_control": r.mean() > cm}
    out["failed"] = [k for k, v in checks.items() if not v]
    out["pass"] = not out["failed"]
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=24)
    ap.add_argument("--smoke", action="store_true", help="BTC only, first 4000 bars, timing check")
    ap.add_argument("--variants", action="store_true", help="run the declared VARIANTS instead of the defaults")
    a = ap.parse_args()
    names = list(VARIANTS) if a.variants else list(STRATEGIES)
    coins = ["BTC"] if a.smoke else COINS
    end_i = 4000 if a.smoke else None
    out = ROOT / "reports" / "throne"
    out.mkdir(parents=True, exist_ok=True)
    res: Dict[str, List[dict]] = {k: [] for k in names}
    with ProcessPoolExecutor(a.workers) as pool:
        futs = {pool.submit(run_one, s, c, end_i): (s, c) for s in names for c in coins}
        for f in as_completed(futs):
            s, c = futs[f]
            try:
                r = f.result()
                res[s].append(r)
                print(f"{s:20s} {c:5s} trades {len(r['trades']):5d}  {r['secs']:7.1f}s", flush=True)
            except Exception as e:
                print(f"{s:20s} {c:5s} FAILED {e!r}", flush=True)
    table = [summarize(s, rows) for s, rows in res.items()]
    tag = "smoke" if a.smoke else ("variants" if a.variants else "dev")
    (out / f"summary_{tag}.json").write_text(json.dumps(table, indent=2, default=str), encoding="utf-8")
    trades = [{**{k: t[k] for k in ("t_in", "t_out", "dir", "entry", "exit", "why", "r", "r_gross", "conf", "sl_dist", "tp_dist")}, "strategy": r["strategy"], "coin": r["coin"]}
              for rows in res.values() for r in rows for t in r["trades"]]
    if trades:
        pd.DataFrame(trades).to_parquet(out / f"trades_{tag}.parquet")
    print(pd.DataFrame(table).to_string())


if __name__ == "__main__":
    main()
