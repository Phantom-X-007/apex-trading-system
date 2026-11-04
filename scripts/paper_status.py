"""How is the paper book doing?  python scripts/paper_status.py

Reads state/crypto_book (paper.json, journal.jsonl, health.json) and prints equity, return, drawdown,
costs, health, and how the live record compares with the backtest's expectation (Sharpe 0.77 at 10 % vol).
Flags: runner silent > 2 h, consecutive errors, drawdown beyond the backtest's 95 % range.
"""
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
D = ROOT / "state" / "crypto_book"
START_EQUITY = 100_000.0
BT_SHARPE, BT_VOL = 0.77, 0.10
PAPER_WEEKS = 12
HOURLY_SINCE = "2026-11-02T04:00:00+00:00"                          # when the hourly task began
MIN_COVERAGE = 0.90


def coverage(ts, since, now):
    """(hours with a cycle, hours expected, largest gap in hours) since the hourly task began.
    A cycle catches up marks and funding, but a missed hour is still a missed rebalance."""
    since = pd.Timestamp(since)
    t = pd.DatetimeIndex(ts)
    t = t[t >= since]
    expected = max(int((pd.Timestamp(now) - since) / pd.Timedelta(hours=1)), 1)
    edges = pd.DatetimeIndex([since]).append(t).append(pd.DatetimeIndex([pd.Timestamp(now)]))
    gap = float(pd.Series(edges).diff().max() / pd.Timedelta(hours=1))
    return min(t.floor("h").nunique(), expected), expected, gap


def main():
    st = json.loads((D / "paper.json").read_text(encoding="utf-8"))
    health = json.loads((D / "health.json").read_text(encoding="utf-8")) if (D / "health.json").exists() else {}
    rows = [json.loads(x) for x in (D / "journal.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    cyc = pd.DataFrame([r for r in rows if r["event"] == "cycle"])
    cyc["ts"] = pd.to_datetime(cyc["ts"], utc=True, format="ISO8601")
    eq = cyc.set_index("ts")["equity"]
    now = datetime.now(timezone.utc)
    days = max((now - eq.index[0]).total_seconds() / 86400, 1e-9)
    ret = st["equity"] / START_EQUITY - 1
    dd = float((eq / eq.cummax() - 1).min())
    daily = eq.resample("1D").last().ffill().pct_change().dropna()
    live_sr = float(daily.mean() / daily.std() * math.sqrt(365)) if len(daily) > 5 and daily.std() > 0 else None
    exp_ret = BT_SHARPE * BT_VOL * days / 365
    band = 2 * BT_VOL * math.sqrt(days / 365)                       # ~95 % range of the return by now
    worst_dd = -2.5 * BT_VOL * math.sqrt(max(days, 7) / 365)         # rough 95 % drawdown bound for this horizon
    print(f"paper book   day {days:.1f} of {PAPER_WEEKS * 7}   equity {st['equity']:,.2f}   return {ret:+.2%}")
    print(f"drawdown     max {dd:.2%}   (alarm below {worst_dd:.1%})")
    print(f"costs        fees {st['fees']:,.2f}   funding paid {st['funding_paid']:,.2f}")
    print(f"positions    {len(st['qty'])}   cycles {len(cyc)}   last bar {st.get('last_bar')}")
    print(f"vs backtest  expected {exp_ret:+.2%}, 95 % range {exp_ret - band:+.1%} .. {exp_ret + band:+.1%}"
          + (f"   live Sharpe {live_sr:.2f} (noise until ~8 weeks)" if live_sr is not None else ""))
    seen, expected, gap = coverage(cyc["ts"], HOURLY_SINCE, now)
    print(f"coverage     {seen} of {expected} hourly cycles ({seen / expected:.0%}), largest gap {gap:.1f} h")
    alerts = []
    if seen / expected < MIN_COVERAGE:
        alerts.append(f"warning: only {seen / expected:.0%} of hourly cycles ran; missed rebalances weaken the paper evidence (needs an always-on host)")
    last_ok = pd.Timestamp(health.get("last_ok") or cyc["ts"].iloc[-1])
    silent_h = (now - last_ok.to_pydatetime()).total_seconds() / 3600
    if silent_h > 2:
        alerts.append(f"runner silent for {silent_h:.1f} h (is the PC asleep, or the task disabled?)")
    if health.get("consecutive_errors"):
        alerts.append(f"{health['consecutive_errors']} failed cycles in a row, last: {health.get('error')}")
    if dd < worst_dd:
        alerts.append("drawdown beyond the backtest's 95 % range: review before continuing")
    if ret < exp_ret - band:
        alerts.append("return below the backtest's 95 % range")
    alerts += [f"warning: {w}" for w in health.get("warnings", [])]
    print("health       " + ("OK" if not alerts else "ATTENTION"))
    for a in alerts:
        print("  !", a.removeprefix("warning: "))
    return 1 if any(not a.startswith("warning") for a in alerts) else 0


if __name__ == "__main__":
    sys.exit(main())
