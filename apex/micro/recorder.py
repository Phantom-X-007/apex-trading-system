"""Order-book + trade recorder for Binance (spot or USD-M futures), public streams, no keys.

Writes one parquet file per symbol per hour under `out_dir/<symbol>/`:
  book_<YYYYmmdd_HH>.parquet   ts, recv, ts_clock, uid, puid, bid_px_0..N-1, bid_sz_0..N-1, ask_px_0..N-1, ask_sz_0..N-1 (100 ms)
  trades_<YYYYmmdd_HH>.parquet ts, recv, ts_clock, agg_id, price, qty, buyer_maker (aggressor = seller when True)
  _conn.jsonl                  one line per connect and disconnect: event, recv_ms, detail (the holes between them are not in the parquet)

Clocks (2026-11-20 data-layer review): `ts` is the exchange's event time (futures depth E, aggTrade T) and `recv` is this PC's clock when the
message was read. Binance spot's partial book carries no event time, and it used to fall back to the PC's clock in `ts` with nothing to say
so; `ts_clock` is now "exch" or "recv" on every row, and features.markouts refuses a book and trades that are not on the same clock.
Gaps: `agg_id` (aggTrade `a`) is consecutive per symbol, and a futures depth message carries `u` and `pu` (the previous message's `u`), kept as
`uid` and `puid`, so a missed message shows as a break. apex.data_contracts counts both.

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

from ..fsutil import write_parquet_atomic

HOSTS = {"spot": "wss://data-stream.binance.vision/stream?streams=",   # market-data-only host
         "futures": "wss://fstream.binance.com/stream?streams="}
# Idle-feed timeout (audit of 2026-11-20): depth20@100ms sends ten messages a second, so a socket silent this long is dead or wedged and
# is opened again, with a line saying so. Binance pings from its side; the library answers, which keeps a wedged socket looking alive.
IDLE_S = 30.0
RECONNECT_S = 2.0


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
            recv = int(recv_ts * 1000)
            row = {"ts": d.get("E", recv), "recv": recv, "ts_clock": "exch" if "E" in d else "recv",
                   "uid": d.get("u", d.get("lastUpdateId")), "puid": d.get("pu")}
            for i in range(self.levels):
                row[f"bid_px_{i}"], row[f"bid_sz_{i}"] = (float(bids[i][0]), float(bids[i][1])) if i < len(bids) else (None, None)
                row[f"ask_px_{i}"], row[f"ask_sz_{i}"] = (float(asks[i][0]), float(asks[i][1])) if i < len(asks) else (None, None)
            self.book[sym].append(row)
        elif "@aggTrade" in stream:
            self.trades[sym].append({"ts": d["T"], "recv": int(recv_ts * 1000), "ts_clock": "exch", "agg_id": d.get("a"), "price": float(d["p"]),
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
                    write_parquet_atomic(part, path, index=False)      # a kill part way used to leave the hour's whole file half written

    def log_conn(self, event: str, recv_ms: int, detail: str = "") -> None:
        """A line for each connect and disconnect, so research can tell a quiet market from a deaf recorder."""
        self.out.mkdir(parents=True, exist_ok=True)
        with open(self.out / "_conn.jsonl", "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps({"event": event, "recv_ms": int(recv_ms), "detail": detail[:160]}) + "\n")

    async def run(self, duration_s: float = 0.0, connect=None, idle_s: float = IDLE_S, sleep=asyncio.sleep) -> int:
        """Records until duration_s has passed (for ever with 0). Returns the reconnects. connect, sleep: the websockets library and
        asyncio unless a test passes fakes."""
        if connect is None:
            import websockets
            connect = websockets.connect

        t_end = time.time() + duration_s if duration_s else float("inf")
        last_flush = time.time()
        reconnects = 0
        while time.time() < t_end:
            try:
                async with connect(self.url(), ping_interval=20, max_size=2**22) as ws:
                    self.log_conn("connect", int(time.time() * 1000))
                    while time.time() < t_end:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=idle_s)
                        except asyncio.TimeoutError:
                            raise ConnectionError(f"no data for {idle_s:g} seconds") from None
                        self.on_message(raw, time.time())
                        if time.time() - last_flush >= self.flush_seconds:
                            self.flush()
                            last_flush = time.time()
            except Exception as e:  # reconnect on any transport error, an idle feed included
                reconnects += 1
                print(f"recorder reconnect: {type(e).__name__}: {e}", flush=True)
                self.log_conn("disconnect", int(time.time() * 1000), type(e).__name__)
                await sleep(RECONNECT_S)
        self.flush()
        return reconnects


def load_book(out_dir: str, symbol: str) -> pd.DataFrame:
    files = sorted((Path(out_dir) / symbol.lower()).glob("book_*.parquet"))
    df = pd.concat([pd.read_parquet(f) for f in files], ignore_index=True) if files else pd.DataFrame()
    return df.sort_values("ts").reset_index(drop=True) if len(df) else df


def load_trades(out_dir: str, symbol: str) -> pd.DataFrame:
    files = sorted((Path(out_dir) / symbol.lower()).glob("trades_*.parquet"))
    df = pd.concat([pd.read_parquet(f) for f in files], ignore_index=True) if files else pd.DataFrame()
    return df.sort_values("ts").reset_index(drop=True) if len(df) else df
