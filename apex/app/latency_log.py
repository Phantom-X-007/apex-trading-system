"""One line an hour of how long this machine takes to reach Hyperliquid (lane L3, 2026-11-17).

trading.latency_probe measures only when someone asks, so the figures the speed decisions rest on (2026-11-17: 222 ms a read on a new
connection, 2.1 s an order) are one afternoon's. The hourly tick calls record(), which runs the probe once and appends its whole answer
as one JSON line to state/app/latency.jsonl: the TCP connect, a first request on a new connection and the kept-alive median for mainnet
and for the testnet, with the edge that answered. Public reads of allMids only; nothing is signed.

The file is bounded: KEEP lines (90 days of hours). It is cut back to KEEP once it is SLACK lines over, so it is rewritten about once
a week and appended to otherwise. A probe that could not reach a host is still a line (its "error"): a bad hour is what the log is for.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Callable, Optional

from . import data as D

FILE = D.STATE / "app" / "latency.jsonl"
KEEP = 24 * 90
SLACK = 24 * 7


def record(probe: Optional[Callable[[], dict]] = None, path: Path = FILE, keep: int = KEEP, slack: int = SLACK) -> dict:
    """Run the probe once, append its line, trim the file if it has outgrown keep + slack. Returns the hour's headline figures."""
    if probe is None:
        from .trading import latency_probe as probe
    r = probe()
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(r, separators=(",", ":"), default=str) + "\n")
    lines = path.read_text(encoding="utf-8").splitlines()
    if len(lines) > keep + slack:
        tmp = path.with_suffix(".tmp")
        tmp.write_text("\n".join(lines[-keep:]) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        lines = lines[-keep:]
    out: dict = {"at": r.get("at"), "lines": len(lines)}
    for name in ("mainnet", "testnet"):
        v = r.get(name) or {}
        out[name] = v.get("error") or {k: v.get(k) for k in ("tcp_connect_ms", "new_connection_ms", "kept_alive_ms")}
    return out

