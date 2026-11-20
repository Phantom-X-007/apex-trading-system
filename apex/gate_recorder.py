"""Gate recorder: four public states that serve no history, saved each hour so that a test of them can exist later. Nothing here is a signal yet.

python -m apex.gate_recorder        record now

What is recorded (found by a scout pass on 2026-11-11; docs/HL_EDGE.md section 47):
  upbit_flags    Upbit's per-market warning and its five caution flags (price, volume soaring, deposits soaring, global price gap, small accounts)
  upbit_wallets  Upbit's deposit and withdrawal state per currency (working, withdraw_only, paused)
  binance_gates  Binance's deposit and withdrawal switches per coin and network
  binance_borrow Binance cross-margin's daily borrow rate and borrow limit per asset at the base tier
Why record without a rule. Each needs event counts before a rule can be registered honestly: a guess from one snapshot is 8 to 25 Upbit
deposit-surge flags a month on coins this venue lists, and 5 to 15 coin-specific Binance deposit closures. REGISTERED NOW: nothing is tested
before 2026-12-09 (28 days of rows). On that day the events are counted without reading any price, and a rule is registered only for a
source with at least 30 events on coins the tape holds. The first candidates, fixed here so they cannot be shaped by the count: short a coin
BTC-hedged for 72 hours when Upbit's deposits-soaring flag first turns on; and the Hyperliquid premium and the spot-to-perp gap in the 24 hours
after Binance shuts every deposit network of a coin that keeps trading.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Dict, Optional

import pandas as pd
import requests

from .fsutil import write_parquet_atomic

STATE = Path("state/gates")
FIRST_COUNT = "2026-12-09"


def _get(url: str):
    r = requests.get(url, timeout=60)
    r.raise_for_status()
    j = r.json()
    return j.get("data", j) if isinstance(j, dict) else j


def upbit_flags() -> pd.DataFrame:
    rows = []
    for m in _get("https://api.upbit.com/v1/market/all?is_details=true"):
        e = m.get("market_event") or {}
        rows.append({"market": m["market"], "warning": bool(e.get("warning")), **{k.lower(): bool(v) for k, v in (e.get("caution") or {}).items()}})
    return pd.DataFrame(rows)


def upbit_wallets() -> pd.DataFrame:
    return pd.DataFrame([{"currency": w["currency"], "wallet_state": w.get("wallet_state"), "block_state": w.get("block_state"), "block_elapsed_minutes": w.get("block_elapsed_minutes")}
                         for w in _get("https://ccx.upbit.com/api/v1/status/wallet")])


def binance_gates() -> pd.DataFrame:
    rows = []
    for c in _get("https://www.binance.com/bapi/capital/v1/public/capital/getNetworkCoinAll"):
        for n in c.get("networkList") or [{}]:
            rows.append({"coin": c["coin"], "deposit_all": bool(c.get("depositAllEnable")), "withdraw_all": bool(c.get("withdrawAllEnable")), "network": n.get("network"),
                         "deposit": n.get("depositEnable"), "withdraw": n.get("withdrawEnable"), "busy": n.get("busy"), "deposit_note": (n.get("depositDesc") or "")[:120]})
    return pd.DataFrame(rows)


def binance_borrow() -> pd.DataFrame:
    rows = []
    for a in _get("https://www.binance.com/bapi/margin/v1/public/margin/vip/spec/list-all"):
        base = next((s for s in a.get("specs") or [] if str(s.get("vipLevel")) == "0"), None)
        if base:
            rows.append({"asset": a["assetName"], "daily_rate": float(base["dailyInterestRate"]), "borrow_limit": float(base["borrowLimit"])})
    return pd.DataFrame(rows)


SOURCES: Dict[str, Callable] = {"upbit_flags": upbit_flags, "upbit_wallets": upbit_wallets, "binance_gates": binance_gates, "binance_borrow": binance_borrow}


def path(state: Path, kind: str, hour: pd.Timestamp) -> Path:
    return Path(state) / kind / f"{hour:%Y-%m-%d}" / f"{hour:%H}.parquet"


def record(state: Path = STATE, now: Optional[pd.Timestamp] = None, sources: Optional[Dict[str, Callable]] = None) -> dict:
    """One snapshot of each source an hour. One source failing does not cost the others their hour."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    out = {}
    for kind, fn in (sources or SOURCES).items():
        p = path(state, kind, now.floor("h"))
        if p.exists():
            out[kind] = "already taken"
            continue
        try:
            d = fn()
            if not len(d):
                out[kind] = "empty"
                continue
            d["at"] = now
            write_parquet_atomic(d, p, index=False)          # whole or absent: "the file exists" means "this hour is taken"
            out[kind] = int(len(d))
        except Exception as e:
            out[kind] = f"failed: {type(e).__name__}"
    return out


def status_line(state: Path = STATE) -> str:
    n = {k: len(list((Path(state) / k).glob("*/*.parquet"))) for k in SOURCES}
    if not any(n.values()):
        return ""
    return "Gate recorder: hourly snapshots so far " + ", ".join(f"{k} {v}" for k, v in n.items()) + f". Record only; events are counted on {FIRST_COUNT}, no price read before."


if __name__ == "__main__":
    print(json.dumps(record(), default=str))
    print(status_line())
