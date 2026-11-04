"""Order-book + trade recorder for Binance (spot or USD-M futures), public streams, no keys.

Writes one parquet file per symbol per hour under `out_dir/<symbol>/`:
  book_<YYYYmmdd_HH>.parquet   ts, bid_px_0..N-1, bid_sz_0..N-1, ask_px_0..N-1, ask_sz_0..N-1 (100 ms)
  trades_<YYYYmmdd_HH>.parquet ts, price, qty, buyer_maker (aggressor = seller when True)

This is the raw material for the microstructure research (OFI, microprice, markouts, toxicity,
Avellaneda-Stoikov simulation). Recording from a host near the exchange (AWS Tokyo for Binance)
gives timestamps closest to what a live quoter would see.
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Dict, List

import pandas as pd

HOSTS = {"spot": "wss://data-stream.binance.vision/stream?streams=",   # market-data-only host
         "futures": "wss://fstream.binance.com/stream?streams="}


class Recorder:
    def __init__(self, symbols: List[str], out_dir: str, market: str = "futures", levels: int = 10,
                 flush_seconds: float = 30.0):
        self.symbols = [s.lower() for s in symbols]
        self.out = Path(out_dir)
        self.market = market
        self.levels = levels
        self.flush_seconds = flush_seconds
        self.book: Dict[str, list] = {s: [] for s in self.symbols}
        self.trades: Dict[str, list] = {s: [] for s in self.symbols}

    def url(self) -> str:
        streams = [f"{s}@depth20@100ms" for s in self.symbols] + [f"{s}@aggTrade" for s in self.symbols]
        return HOSTS[self.market] + "/".join(streams)

    def on_message(self, raw: str, recv_ts: float) -> None:
        m = json.loads(raw)
        stream, d = m.get("stream", ""), m.get("data", {})
        sym = stream.split("@")[0]
        if "@depth" in stream:
            bids, asks = d.get("bids") or d.get("b", []), d.get("asks") or d.get("a", [])
            row = {"ts": d.get("E", int(recv_ts * 1000)), "recv": int(recv_ts * 1000)}
            for i in range(self.levels):
                row[f"bid_px_{i}"], row[f"bid_sz_{i}"] = (float(bids[i][0]), float(bids[i][1])) if i < len(bids) else (None, None)
                row[f"ask_px_{i}"], row[f"ask_sz_{i}"] = (float(asks[i][0]), float(asks[i][1])) if i < len(asks) else (None, None)
            self.book[sym].append(row)
        elif "@aggTrade" in stream:
            self.trades[sym].append({"ts": d["T"], "recv": int(recv_ts * 1000), "price": float(d["p"]),
                                     "qty": float(d["q"]), "buyer_maker": bool(d["m"])})

    def flush(self) -> None:
        for sym in self.symbols:
            for kind, buf in (("book", self.book[sym]), ("trades", self.trades[sym])):
                if not buf:
                    continue
                df = pd.DataFrame(buf)
                buf.clear()
                df["hour"] = pd.to_datetime(df["ts"], unit="ms").dt.strftime("%Y%m%d_%H")
                d = self.out / sym
                d.mkdir(parents=True, exist_ok=True)
                for hour, part in df.groupby("hour"):
                    path = d / f"{kind}_{hour}.parquet"
                    part = part.drop(columns="hour")
                    if path.exists():
                        part = pd.concat([pd.read_parquet(path), part], ignore_index=True)
                    part.to_parquet(path, index=False)

    async def run(self, duration_s: float = 0.0) -> None:
        import websockets

        t_end = time.time() + duration_s if duration_s else float("inf")
        last_flush = time.time()
        while time.time() < t_end:
            try:
                async with websockets.connect(self.url(), ping_interval=20, max_size=2**22) as ws:
                    while time.time() < t_end:
                        raw = await asyncio.wait_for(ws.recv(), timeout=30)
                        self.on_message(raw, time.time())
                        if time.time() - last_flush >= self.flush_seconds:
                            self.flush()
                            last_flush = time.time()
            except (asyncio.TimeoutError, OSError, Exception) as e:  # reconnect on any transport error
                print(f"recorder reconnect: {type(e).__name__}: {e}")
                await asyncio.sleep(2)
        self.flush()


def load_book(out_dir: str, symbol: str) -> pd.DataFrame:
    files = sorted((Path(out_dir) / symbol.lower()).glob("book_*.parquet"))
    df = pd.concat([pd.read_parquet(f) for f in files], ignore_index=True) if files else pd.DataFrame()
    return df.sort_values("ts").reset_index(drop=True) if len(df) else df


def load_trades(out_dir: str, symbol: str) -> pd.DataFrame:
    files = sorted((Path(out_dir) / symbol.lower()).glob("trades_*.parquet"))
    df = pd.concat([pd.read_parquet(f) for f in files], ignore_index=True) if files else pd.DataFrame()
    return df.sort_values("ts").reset_index(drop=True) if len(df) else df
