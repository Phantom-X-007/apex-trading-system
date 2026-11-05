"""The hourly Hyperliquid work on its own, for a server: paper scoring, the order runner and the health checks.

python scripts/hl_tick.py          one pass
python scripts/hl_tick.py --loop   one pass now, then each hour at HH:06:30

Paper unless APEX_HL_CORE_TESTNET=1, which adds the testnet. There is no mainnet path. One step failing never stops the others or the loop.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from pathlib import Path
from typing import Callable, Dict

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def seconds_to_next(now: pd.Timestamp, minute: int = 6, second: int = 30) -> float:
    at = now.floor("h") + pd.Timedelta(minutes=minute, seconds=second)
    if at <= now:
        at += pd.Timedelta(hours=1)
    return (at - now).total_seconds()


def hl_books():
    from apex.fund import hl_shadow
    return hl_shadow.run() if hl_shadow.due() else "not_due"


def hl_core_exec():
    from apex.live import hl_core_exec as hx
    out = {"paper": hx.run()}
    if os.environ.get("APEX_HL_CORE_TESTNET") == "1":
        out["testnet"] = hx.run(testnet=True)
    return {k: {x: v.get(x) for x in ("status", "trigger", "failed", "equity", "hedge_gap")} for k, v in out.items()}


def hl_health():
    from apex.hl_status import alert
    return alert()


STEPS: Dict[str, Callable] = {"hl_books": hl_books, "hl_core_exec": hl_core_exec, "hl_health": hl_health}


def once(steps: Dict[str, Callable] = STEPS) -> Dict[str, bool]:
    done = {}
    print(f"--- {pd.Timestamp.now(tz='UTC').isoformat()} hl tick", flush=True)
    for label, fn in steps.items():
        try:
            print(label, json.dumps(fn(), default=str)[:800], flush=True)
            done[label] = True
        except Exception:                  # a venue or data fault in one step must not stop the limit checks in the next
            print(label, "failed", flush=True)
            traceback.print_exc()
            done[label] = False
    return done


if __name__ == "__main__":
    os.chdir(ROOT)
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("--loop", action="store_true")
    x = a.parse_args()
    if not x.loop:
        sys.exit(0 if all(once().values()) else 1)
    while True:
        once()
        time.sleep(seconds_to_next(pd.Timestamp.now(tz="UTC")))
