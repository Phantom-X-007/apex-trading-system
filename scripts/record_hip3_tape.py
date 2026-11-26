"""Polite REST recorder for HIP-3 index perps (xyz:XYZ100, xyz:SP500): trades + top of book, PUBLIC DATA ONLY.

Fallback for the stop-grid study's forward dataset. The repo's WebSocket recorder (apex/hl_recorder.py ->
data/hl/tape) already captures these coins' trades at full rate and BBO at <= 1/s; run this only when that
recorder is off, because this PC sits near Hyperliquid's per-IP WebSocket subscription limit and this uses
REST instead. Not scheduled by anything: the operator starts and stops it by hand.

Budget: info weight 2 per l2Book and 20 per recentTrades (GROUND_TRUTH 1.1: 1,200 weight/min per IP shared
by every APEX process). Defaults (book every 5 s, trades every 10 s, 2 coins) = 2*12*2 + 20*6*2 = 288/min;
the script refuses to start above --max-weight (default 300/min). recentTrades returns only the latest
trades, so a poll whose trades are ALL unseen may have missed some: it is counted in gap_polls and logged.
Wallet addresses in the response are dropped (never stored).

Output (exchange event time `time`, ms UTC; file = UTC hour of the row):
  <dst>/trades/<YYYY-MM-DD>/<HH>.csv   time,coin,side,px,sz,tid
  <dst>/bbo/<YYYY-MM-DD>/<HH>.csv      time,coin,bid,bid_sz,ask,ask_sz,bid5_sz,ask5_sz
    python scripts/record_hip3_tape.py --minutes 60
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import time
import urllib.request
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Deque, Dict, List, Optional, Sequence, Set

ROOT = Path(__file__).resolve().parents[1]
INFO = "https://api.hyperliquid.xyz/info"
W_BOOK, W_TRADES = 2, 20
TRADE_COLS = ["time", "coin", "side", "px", "sz", "tid"]
BBO_COLS = ["time", "coin", "bid", "bid_sz", "ask", "ask_sz", "bid5_sz", "ask5_sz"]


def _post(payload: Dict, timeout: float = 15.0) -> object:
    req = urllib.request.Request(INFO, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "apex-research-stopgrid/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (fixed https host)
        return json.loads(r.read().decode())


def weight_per_min(n_coins: int, book_every_s: float, trades_every_s: float) -> float:
    return n_coins * (W_BOOK * 60.0 / book_every_s + W_TRADES * 60.0 / trades_every_s)


def _hour_path(dst: Path, kind: str, t_ms: int) -> Path:
    d = datetime.fromtimestamp(t_ms / 1000, tz=timezone.utc)
    return dst / kind / d.strftime("%Y-%m-%d") / f"{d.strftime('%H')}.csv"


def _append(path: Path, cols: Sequence[str], rows: List[List]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(cols)
        w.writerows(rows)


def book_row(coin: str, book: Dict) -> Optional[List]:
    lv = book.get("levels") if isinstance(book, dict) else None
    if not lv or len(lv) != 2 or not lv[0] or not lv[1]:
        return None
    bids, asks = lv
    return [int(book["time"]), coin, bids[0]["px"], bids[0]["sz"], asks[0]["px"], asks[0]["sz"],
            f"{sum(float(x['sz']) for x in bids[:5]):.6g}", f"{sum(float(x['sz']) for x in asks[:5]):.6g}"]


class Recorder:
    def __init__(self, coins: Sequence[str], dst: Path, post: Callable[[Dict], object] = _post,
                 seen_max: int = 5000):
        self.coins = list(coins)
        self.dst = Path(dst)
        self.post = post
        self.seen: Dict[str, Set[int]] = {c: set() for c in coins}
        self.order: Dict[str, Deque[int]] = {c: deque() for c in coins}
        self.seen_max = seen_max
        self.stats = {"trade_polls": 0, "book_polls": 0, "trades": 0, "books": 0, "gap_polls": 0, "errors": 0}

    def poll_trades(self) -> None:
        for c in self.coins:
            try:
                got = self.post({"type": "recentTrades", "coin": c})
            except Exception:
                self.stats["errors"] += 1
                continue
            self.stats["trade_polls"] += 1
            if not isinstance(got, list):
                continue
            fresh = [t for t in got if int(t["tid"]) not in self.seen[c]]
            if got and len(fresh) == len(got) and self.seen[c]:
                self.stats["gap_polls"] += 1  # nothing overlapped the previous poll: trades may be missing
            rows = []
            for t in sorted(fresh, key=lambda x: (int(x["time"]), int(x["tid"]))):
                tid = int(t["tid"])
                self.seen[c].add(tid)
                self.order[c].append(tid)
                rows.append([int(t["time"]), c, t["side"], t["px"], t["sz"], tid])  # wallet addresses dropped
            while len(self.order[c]) > self.seen_max:
                self.seen[c].discard(self.order[c].popleft())
            for r in rows:
                _append(_hour_path(self.dst, "trades", r[0]), TRADE_COLS, [r])
            self.stats["trades"] += len(rows)

    def poll_books(self) -> None:
        for c in self.coins:
            try:
                b = self.post({"type": "l2Book", "coin": c})
            except Exception:
                self.stats["errors"] += 1
                continue
            self.stats["book_polls"] += 1
            r = book_row(c, b)
            if r:
                _append(_hour_path(self.dst, "bbo", r[0]), BBO_COLS, [r])
                self.stats["books"] += 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="polite REST recorder for HIP-3 index perps (public data)")
    ap.add_argument("--coins", nargs="+", default=["xyz:XYZ100", "xyz:SP500"])
    ap.add_argument("--dst", default=str(ROOT / "data" / "stopgrid" / "hip3_tape"))
    ap.add_argument("--book-every", type=float, default=5.0)
    ap.add_argument("--trades-every", type=float, default=10.0)
    ap.add_argument("--minutes", type=float, default=60.0, help="stop after this many minutes (0 = until Ctrl+C)")
    ap.add_argument("--max-weight", type=float, default=300.0, help="refuse to start above this weight/min")
    a = ap.parse_args(argv)
    w = weight_per_min(len(a.coins), a.book_every, a.trades_every)
    if w > a.max_weight:
        print(f"refusing: {w:.0f} weight/min exceeds --max-weight {a.max_weight:.0f} (IP budget 1200/min shared)")
        return 2
    print(f"recording {a.coins} -> {a.dst} at ~{w:.0f} weight/min", flush=True)
    rec = Recorder(a.coins, Path(a.dst))
    t_end = time.time() + a.minutes * 60 if a.minutes > 0 else float("inf")
    next_b = next_t = time.time()
    try:
        while time.time() < t_end:
            now = time.time()
            if now >= next_b:
                rec.poll_books()
                next_b = now + a.book_every
            if now >= next_t:
                rec.poll_trades()
                next_t = now + a.trades_every
                print(json.dumps(rec.stats), flush=True)
            time.sleep(max(0.05, min(next_b, next_t) - time.time()))
    except KeyboardInterrupt:
        pass
    print("final", json.dumps(rec.stats), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
