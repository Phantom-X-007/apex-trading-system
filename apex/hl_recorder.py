"""Records what Hyperliquid does not keep for later: every trade with both wallets, best bid and offer, book depth, funding, premium and open interest.

python -m apex.hl_recorder run                 records until stopped
python -m apex.hl_recorder run --minutes 15    records for a while
python -m apex.hl_recorder costs               real cost per side against the slippage every backtest assumes

Public market data only. It has no keys and cannot place orders. Files are gzip CSV by hour, in data/hl/tape/<kind>/<YYYY-MM-DD>/<HH>.csv.gz.
Thinned so a year stays on disk: best bid and offer at most once a second per coin, depth every 10 seconds, funding and open interest every minute. Trades are never thinned.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import gzip
import json
import shutil
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

from apex.hl_status import MemoryWatch

WS_URL = "wss://api.hyperliquid.xyz/ws"
ROOT = Path("data/hl/tape")
BBO_EVERY_MS = 1_000
BOOK_EVERY_MS = 10_000
CTX_EVERY_MS = 60_000
FLUSH_S = 15
MIN_FREE_GB = 20.0
HYPE_SPOT = "@107"           # the HYPE/USDC spot market: the hedge's most expensive side
MAX_BACKOFF_S = 60
DEPTH = 20                   # all the feed sends
ASSUMED_LARGE_BP, ASSUMED_SMALL_BP = 2.0, 6.0
LARGE = {"BTC", "ETH", "SOL", "XRP", "HYPE", "DOGE", "BNB", "SUI", "ZEC", "AAVE"}      # shown for reference; the tests rank by trailing volume
SIZES = (1_000.0, 10_000.0, 100_000.0)
FIELDS = {"trades": ["time", "coin", "side", "px", "sz", "tid", "buyer", "seller"],
          "bbo": ["time", "coin", "bid", "bid_sz", "ask", "ask_sz"],
          "book": ["time", "coin", "side", "level", "px", "sz", "n"],
          "ctx": ["time", "coin", "mark", "oracle", "mid", "funding", "premium", "oi", "day_ntl"]}


def skip_indexing(path: Path) -> bool:
    """Tell Windows Search to leave the tape alone. Files rewritten every few seconds are the worst case for an indexer, and new files inherit this from the folder."""
    if sys.platform != "win32":
        return False
    import ctypes
    NOT_CONTENT_INDEXED = 0x2000
    k = ctypes.windll.kernel32
    k.GetFileAttributesW.restype = ctypes.c_uint32
    now = k.GetFileAttributesW(str(path))
    if now == 0xFFFFFFFF:
        return False
    return bool(k.SetFileAttributesW(str(path), now | NOT_CONTENT_INDEXED))


class Tape:
    """Buffers rows and appends them to hourly files. A new gzip member per flush means a crash loses only the unflushed rows."""

    def __init__(self, root: Path = ROOT):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        skip_indexing(self.root)
        self.buf: Dict[Tuple[str, str], List[list]] = defaultdict(list)
        self.rows = 0

    def add(self, kind: str, row: list) -> None:
        t = pd.Timestamp(row[0], unit="ms")
        self.buf[(kind, t.strftime("%Y-%m-%d/%H"))].append(row)
        self.rows += 1

    def flush(self) -> int:
        n = 0
        for (kind, stamp), rows in self.buf.items():
            path = self.root / kind / f"{stamp}.csv.gz"
            path.parent.mkdir(parents=True, exist_ok=True)
            new = not path.exists()
            with gzip.open(path, "at", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(FIELDS[kind])
                w.writerows(rows)
            n += len(rows)
        self.buf.clear()
        return n


class Thin:
    """At most one row per key per period, by the feed's own clock."""

    def __init__(self, every_ms: int):
        self.every, self.last = every_ms, {}

    def ok(self, key: str, t: int) -> bool:
        if t - self.last.get(key, -10 ** 15) < self.every:
            return False
        self.last[key] = t
        return True


class Recorder:
    def __init__(self, tape: Tape):
        self.tape = tape
        self.bbo, self.book, self.ctx = Thin(BBO_EVERY_MS), Thin(BOOK_EVERY_MS), Thin(CTX_EVERY_MS)

    def handle(self, msg: dict, now_ms: Optional[int] = None) -> None:
        ch, d = msg.get("channel"), msg.get("data")
        if ch == "trades":
            for x in d:
                users = x.get("users") or ["", ""]
                self.tape.add("trades", [x["time"], x["coin"], x["side"], x["px"], x["sz"], x.get("tid", ""), users[0], users[1]])
        elif ch == "bbo":
            t, (bid, ask) = d["time"], d["bbo"]
            if self.bbo.ok(d["coin"], t):
                self.tape.add("bbo", [t, d["coin"], bid["px"] if bid else "", bid["sz"] if bid else "", ask["px"] if ask else "", ask["sz"] if ask else ""])
        elif ch == "l2Book":
            t = d["time"]
            if self.book.ok(d["coin"], t):
                for side, levels in zip("BA", d["levels"]):
                    for i, lv in enumerate(levels[:DEPTH]):
                        self.tape.add("book", [t, d["coin"], side, i, lv["px"], lv["sz"], lv.get("n", "")])
        elif ch in ("activeAssetCtx", "activeSpotAssetCtx"):
            c = d["ctx"]
            t = now_ms if now_ms is not None else int(time.time() * 1000)
            if self.ctx.ok(d["coin"], t):
                self.tape.add("ctx", [t, d["coin"], c.get("markPx", ""), c.get("oraclePx", ""), c.get("midPx", ""), c.get("funding", ""), c.get("premium", ""), c.get("openInterest", ""), c.get("dayNtlVlm", "")])


def subscriptions(coins: Iterable[str]) -> List[dict]:
    out = []
    for c in coins:
        for kind in ("trades", "bbo", "l2Book", "activeAssetCtx"):
            out.append({"method": "subscribe", "subscription": {"type": kind, "coin": c}})
    return out


def top_coins(n: int = 30, extra: Iterable[str] = ("HYPE", HYPE_SPOT)) -> List[str]:
    """Most traded perps now, plus whatever the book currently holds."""
    from .hl_data import post
    meta, ctx = post({"type": "metaAndAssetCtxs"})
    vol = sorted(((float(x.get("dayNtlVlm") or 0), u["name"]) for u, x in zip(meta["universe"], ctx) if not u.get("isDelisted")), reverse=True)
    coins = [c for _, c in vol[:n]]
    held: List[str] = []
    p = Path("state/fund/hl_shadow/hl_core_targets.json")
    if p.exists():
        held = list(json.loads(p.read_text(encoding="utf-8"))["binance_sleeve_perps"])
    return list(dict.fromkeys(coins + list(extra) + held))


def disk_ok(root: Path = ROOT, min_gb: float = MIN_FREE_GB) -> bool:
    root.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(root).free / 1e9 >= min_gb


async def record(coins: List[str], minutes: Optional[float] = None, tape: Optional[Tape] = None) -> dict:
    import websockets
    tape = tape or Tape()
    rec = Recorder(tape)
    stop_at = time.time() + minutes * 60 if minutes else None
    backoff, reconnects = 1, 0
    memory = MemoryWatch()
    while (stop_at is None or time.time() < stop_at) and disk_ok():
        try:
            async with websockets.connect(WS_URL, ping_interval=20, max_size=2 ** 24) as ws:
                for s in subscriptions(coins):
                    await ws.send(json.dumps(s))
                    await asyncio.sleep(0.02)
                backoff, last = 1, time.time()
                while stop_at is None or time.time() < stop_at:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=30)
                    except asyncio.TimeoutError:
                        raise ConnectionError("no data for 30 seconds")
                    rec.handle(json.loads(raw))
                    memory.tick(time.time())
                    if time.time() - last >= FLUSH_S:
                        tape.flush()
                        last = time.time()
                        if not disk_ok():
                            break
        except (OSError, ConnectionError, websockets.WebSocketException, asyncio.IncompleteReadError) as e:   # the tape gets a gap, never a crash
            print(f"{pd.Timestamp.now(tz='UTC')} reconnecting after {type(e).__name__}: {str(e)[:120]}", flush=True)
            tape.flush()
            reconnects += 1
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF_S)
    tape.flush()
    return {"rows": tape.rows, "reconnects": reconnects, "coins": len(coins)}


def walk_cost_bp(levels: List[Tuple[float, float]], mid: float, usd: float) -> float:
    """Cost of taking `usd` from one side of the book, over the mid, in bp. NaN if the recorded depth is too thin to fill it, which must not read as cheap."""
    left, paid, got = usd, 0.0, 0.0
    for px, sz in levels:
        take = min(left, px * sz)
        paid += take
        got += take / px
        left -= take
        if left <= 1e-9:
            return abs(paid / got / mid - 1) * 1e4
    return float("nan")


def read_tape(kind: str, root: Path = ROOT) -> pd.DataFrame:
    files = sorted((Path(root) / kind).glob("*/*.csv.gz"))
    if not files:
        return pd.DataFrame(columns=FIELDS[kind])
    d = pd.concat([pd.read_csv(f) for f in files], ignore_index=True)
    if kind == "trades":                 # each connection replays recent trades, and counting them twice would flatter any fill estimate
        d = d.drop_duplicates(subset=["coin", "tid"], keep="first")
    return d


def costs(root: Path = ROOT) -> pd.DataFrame:
    """Real cost per side at each size from the recorded depth, median over snapshots, with the 95th percentile for the largest."""
    b = read_tape("book", root)
    rows = []
    for coin, g in b.groupby("coin"):
        out: Dict[float, list] = {s: [] for s in SIZES}
        snaps = 0
        for _, snap in g.groupby("time"):
            bid = snap[snap["side"] == "B"].sort_values("level")
            ask = snap[snap["side"] == "A"].sort_values("level")
            if not len(bid) or not len(ask):
                continue
            mid = (bid["px"].iloc[0] + ask["px"].iloc[0]) / 2
            snaps += 1
            for s in SIZES:
                out[s].append(walk_cost_bp(list(zip(ask["px"], ask["sz"])), mid, s))
        row = {"coin": coin, "snapshots": snaps}
        for s in SIZES:
            v = np.array(out[s], dtype=float)
            label = f"{int(s / 1000)}k"
            row[f"bp_{label}"] = float(np.nanmedian(v)) if np.isfinite(v).any() else float("nan")
            row[f"p95_{label}"] = float(np.nanpercentile(v, 95)) if np.isfinite(v).any() else float("nan")
            row[f"too_thin_{label}"] = float(np.isnan(v).mean()) if len(v) else float("nan")
        rows.append(row)
    return pd.DataFrame(rows).set_index("coin") if rows else pd.DataFrame()


def report_costs(root: Path = ROOT) -> None:
    t = costs(root)
    if not len(t):
        print("nothing recorded yet")
        return
    print(t.sort_values("bp_10k").round(2).to_string())
    for label in ("1k", "10k", "100k"):
        print(f"median across coins at ${label}: {t[f'bp_{label}'].median():.2f} bp per side, worst {t[f'bp_{label}'].max():.2f}, coins too thin to fill in recorded depth over half the time {int((t[f'too_thin_{label}'] > .5).sum())}")
    print(f"assumed in the backtests: {ASSUMED_LARGE_BP} bp large coins, {ASSUMED_SMALL_BP} bp small coins")


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    a.add_argument("what", choices=["run", "costs"])
    a.add_argument("--minutes", type=float)
    a.add_argument("--top", type=int, default=30)
    x = a.parse_args()
    if x.what == "costs":
        report_costs()
    else:
        cs = top_coins(x.top)
        print("recording", len(cs), "coins", flush=True)
        print(json.dumps(asyncio.run(record(cs, x.minutes))), flush=True)
