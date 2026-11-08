"""Estate shadow: rules brought over from the owner's other projects, run forward on the venue where they would trade, with no capital.

docs/ESTATE_LEDGER.md lists every project and why each rule is here. A rule joins when it has been rebuilt in APEX and tested, and has shown
something worth a forward record without yet passing. Each run re-simulates from the stored bars with the same code as the backtest, so there
is no state to corrupt and a missed hour loses nothing. A rule's record only counts trades entered from its START and already closed.

Rules, each registered with its verdict before its first forward bar:
  superatr_stop_1h  cluster 214. The owner's SuperATR 7-Step on 1-hour bars with a 2 ATR stop and no stacking, on Hyperliquid's PAXG perp.
                    Beat every random control on development, missed the 0.75 bar at 0.67, holdout never read.
                    Verdict at 26 weeks: CANDIDATE if the daily Sharpe net of 10 bp is >= 0.75 and above the 95th percentile of 200 random-entry
                    controls run on the same forward bars, otherwise FAILED.
  superatr_breadth  cluster 219. The same rule on 10 coins at once (ADA AVAX BNB BTC DOGE ETH LINK SOL SUI XRP), equal weight, each position 1/10
                    of capital, 9 bp, on Hyperliquid's own 1-hour candles. Passed development (0.92 against a control 95th percentile of 0.31) and its
                    one holdout look (1.06, +12.0 % in six months); correlation -0.07 with a trend book on the same coins. DSR at 216 trials 0.007.
                    Verdict at 26 weeks: CANDIDATE if the basket's daily Sharpe net of 9 bp is >= 0.75 and above the 95th percentile of 200 random-entry
                    baskets on the same forward bars, otherwise FAILED.
CANDIDATE changes nothing by itself: funding a part is the owner's call, recorded in apex/registry.py.

python -m apex.fund.estate_shadow
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Callable, Dict, Optional

import numpy as np
import pandas as pd

from .. import tv_gold as g

STATE = Path("state/fund/estate_shadow")
BARS = Path("data/live_paxg/PAXG_5m.parquet")
COIN = "PAXG"
FIVE = pd.Timedelta(minutes=5)
RUN_EVERY_H = 1.0
COST_BP = 10.0                     # Hyperliquid's PAXG perp: 4.5 bp taker a side and about 1 bp of spread
CONTROLS = 200

BREADTH = ("ADA", "AVAX", "BNB", "BTC", "DOGE", "ETH", "LINK", "SOL", "SUI", "XRP")
HOURS_DIR = Path("data/live_estate")
HOUR = pd.Timedelta(hours=1)


def refresh_hours(coin: str, now: pd.Timestamp, post: Callable, root: Path = HOURS_DIR) -> pd.DataFrame:
    """Closed 1-hour bars for one perp, topped up. The venue serves 5,000 candles, about 208 days, which covers the rule's warm-up."""
    path = root / f"{coin}_1h.parquet"
    old = pd.read_parquet(path) if path.exists() else None
    since = old.index[-1] if old is not None and len(old) else now - pd.Timedelta(days=200)
    rows = post({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1h", "startTime": int(since.timestamp() * 1000), "endTime": int(now.timestamp() * 1000)}})
    new = pd.DataFrame({k: [float(r[s]) for r in rows] for k, s in (("open", "o"), ("high", "h"), ("low", "l"), ("close", "c"))},
                       index=pd.to_datetime([r["t"] for r in rows], unit="ms"))
    df = pd.concat([x for x in (old, new) if x is not None and len(x)]) if len(new) or old is not None else new
    df = df[~df.index.duplicated(keep="last")].sort_index()
    df = df[df.index + HOUR <= now]
    root.mkdir(parents=True, exist_ok=True)
    df.to_parquet(path)
    return df


def score_breadth(hrs: Dict[str, pd.DataFrame], now: pd.Timestamp, start: pd.Timestamp, weeks_needed: int = 26, cost_bp: float = 9.0,
                  rng: Optional[np.random.Generator] = None) -> dict:
    n = len(hrs)
    real = {c: g.simulate_superatr(b, prm=g.SUPERATR_STOP) for c, b in hrs.items()}
    closed = sum(int(((t["time"] >= start) & ~t["open"]).sum()) for t in real.values())
    weeks = max(0.0, (now - start) / pd.Timedelta(weeks=1))
    out = {"cluster": 219, "start": str(start.date()), "weeks": round(weeks, 1), "coins": n, "closed": closed,
           "open": sum(int(((t["time"] >= start) & t["open"]).sum()) for t in real.values()), "verdict": "COLLECTING"}
    if now <= start or not n:
        return out
    book = sum(g.daily(t[~t["open"]], cost_bp, start, now) for t in real.values()) / n
    out.update(total_net=round(float(book.sum()), 5), sharpe=round(g.sharpe(book), 2))
    if weeks >= weeks_needed:
        rng = rng or np.random.default_rng(219)
        ctrl = []
        for _ in range(CONTROLS):
            fake = 0.0
            for c, b in hrs.items():
                sig = g.superatr_signals(b)
                rate = float((sig != 0).mean())
                fs = pd.Series(np.where(rng.random(len(b)) < rate, rng.choice([-1, 1], size=len(b)), 0), index=b.index)
                t = g.simulate_superatr(b, fs, g.SUPERATR_STOP)
                fake = fake + g.daily(t[~t["open"]], cost_bp, start, now)
            ctrl.append(g.sharpe(fake / n))
        out["control_p95"] = round(float(np.percentile(ctrl, 95)), 2)
        out["verdict"] = "CANDIDATE" if out["sharpe"] >= 0.75 and out["sharpe"] > out["control_p95"] else "FAILED"
    return out


RULES: Dict[str, dict] = {
    "superatr_stop_1h": {"start": pd.Timestamp("2026-11-09"), "weeks": 26, "sharpe": 0.75, "cluster": 214, "market": "gold", "venue_coin": COIN,
                          "run": lambda b5: g.simulate_superatr(g.resample(b5, "1h"), prm=g.SUPERATR_STOP),
                          "signals": lambda b5: g.superatr_signals(g.resample(b5, "1h")),
                          "control": lambda b5, sig: g.simulate_superatr(g.resample(b5, "1h"), sig, g.SUPERATR_STOP)},
}


def _post(body: dict):
    from ..live.crypto_book import _post as post
    return post(body)


def refresh(now: pd.Timestamp, path: Path = BARS, post: Callable = _post) -> pd.DataFrame:
    """Closed 5-minute PAXG perp bars, topped up from the last stored one. The venue serves about 17 days, so an outage longer than that leaves a gap."""
    old = pd.read_parquet(path) if path.exists() else None
    since = old.index[-1] if old is not None and len(old) else now - pd.Timedelta(days=17)
    rows = post({"type": "candleSnapshot", "req": {"coin": COIN, "interval": "5m", "startTime": int(since.timestamp() * 1000), "endTime": int(now.timestamp() * 1000)}})
    new = pd.DataFrame({k: [float(r[s]) for r in rows] for k, s in (("open", "o"), ("high", "h"), ("low", "l"), ("close", "c"), ("volume", "v"))},
                       index=pd.to_datetime([r["t"] for r in rows], unit="ms"))
    df = pd.concat([x for x in (old, new) if x is not None and len(x)]) if len(new) or old is not None else new
    df = df[~df.index.duplicated(keep="last")].sort_index()
    df = df[df.index + FIVE <= now]
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(path)
    return df


MARKET_OF = {"PAXG": "gold"}           # what each stored bar series is; a rule is scored only on the market it was designed for


def score(name: str, b5: pd.DataFrame, now: pd.Timestamp, rng: Optional[np.random.Generator] = None, market: str = "gold") -> dict:
    rule = RULES[name]
    if rule.get("market") and rule["market"] != market:
        raise ValueError(f"{name} is designed for {rule['market']}, not {market}: the estate scores a rule only on its own market")
    start = rule["start"]
    tr = rule["run"](b5)
    done = tr[(tr["time"] >= start) & ~tr["open"]]
    net = done["gross"] - done["units"] * COST_BP / 2 * 1e-4
    weeks = max(0.0, (now - start) / pd.Timedelta(weeks=1))
    out = {"cluster": rule["cluster"], "start": str(start.date()), "weeks": round(weeks, 1), "closed": int(len(done)),
           "open": int(((tr["time"] >= start) & tr["open"]).sum()), "mean_net_bp": round(float(net.mean()) * 1e4, 2) if len(net) else None,
           "total_net": round(float(net.sum()), 5), "verdict": "COLLECTING"}
    if now <= start:
        return out
    daily = g.daily(tr[~tr["open"]], COST_BP, start, now)
    out["sharpe"] = round(g.sharpe(daily), 2)
    if weeks >= rule["weeks"]:
        rng = rng or np.random.default_rng(rule["cluster"])
        sig = rule["signals"](b5)
        rate = float((sig != 0).mean())
        ctrl = []
        for _ in range(CONTROLS):
            fake = pd.Series(np.where(rng.random(len(sig)) < rate, rng.choice([-1, 1], size=len(sig)), 0), index=sig.index)
            c = rule["control"](b5, fake)
            ctrl.append(g.sharpe(g.daily(c[~c["open"]], COST_BP, start, now)))
        out["control_p95"] = round(float(np.percentile(ctrl, 95)), 2)
        out["verdict"] = "CANDIDATE" if out["sharpe"] >= rule["sharpe"] and out["sharpe"] > out["control_p95"] else "FAILED"
    return out


def due(state: Path = STATE, now: Optional[pd.Timestamp] = None) -> bool:
    p = state / "summary.json"
    if not p.exists():
        return True
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    return now - pd.Timestamp(json.loads(p.read_text(encoding="utf-8"))["ran"]) >= pd.Timedelta(hours=RUN_EVERY_H) - pd.Timedelta(minutes=5)


BREADTH_START = pd.Timestamp("2026-11-09")


def run(state: Path = STATE, now: Optional[pd.Timestamp] = None, post: Callable = _post, bars_path: Path = BARS, hours_root: Path = HOURS_DIR) -> dict:
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    b5 = refresh(now, bars_path, post)
    out = {"ran": now.isoformat(timespec="seconds"), "bars": int(len(b5)), "last_bar": str(b5.index[-1]) if len(b5) else None, "rules": {}}
    gap = b5.index.to_series().diff().max() if len(b5) > 1 else pd.Timedelta(0)
    if gap > pd.Timedelta(hours=2):
        out["gap"] = f"largest gap in the stored bars: {gap}"
    for name in RULES:
        try:
            out["rules"][name] = score(name, b5, now, market=MARKET_OF[RULES[name].get("venue_coin", COIN)])
        except Exception as e:                                # one rule's fault must not stop the others' records
            out["rules"][name] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
    try:
        hrs, missing = {}, []
        for c in BREADTH:
            try:
                hrs[c] = refresh_hours(c, now, post, hours_root)
            except Exception as e:                            # a coin the venue does not answer for is left out this hour and named
                missing.append(f"{c}: {type(e).__name__}")
        out["rules"]["superatr_breadth"] = {**score_breadth(hrs, now, BREADTH_START), **({"missing": missing} if missing else {})}
    except Exception as e:
        out["rules"]["superatr_breadth"] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
    state.mkdir(parents=True, exist_ok=True)
    tmp = state / "summary.tmp"
    tmp.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    tmp.replace(state / "summary.json")
    return out


if __name__ == "__main__":
    print(json.dumps(run(), indent=1, default=str))
