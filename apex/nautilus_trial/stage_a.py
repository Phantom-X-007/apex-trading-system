"""Stage A of the Nautilus trial: market data only, no keys. Nautilus's Hyperliquid adapter and APEX's recorder path, on the TESTNET, at once.

python -m apex.nautilus_trial.stage_a run [--minutes 10]          both feeds as child processes for the same window, then the comparison
python -m apex.nautilus_trial.stage_a nautilus --minutes 10 --out DIR    one feed (what run starts)
python -m apex.nautilus_trial.stage_a apex --minutes 10 --out DIR
python -m apex.nautilus_trial.stage_a compare DIR                   the comparison again, from the files

Quotes, trades and the L2 book for BTC, ETH and SOL. The APEX side is hl_recorder's own path (its subscriptions(), Recorder.handle and Tape,
so the tape it writes in DIR/tape is the recorder's format) on the testnet URL, with a tap that logs every message before the recorder thins
it: the comparison is of what arrived, not of what the recorder keeps. Each feed logs one row per quote, trade and book message, with the
exchange's time and the local time it arrived. compare() gives, over the window both covered: message counts, trade coverage by trade id,
gaps (more than GAP_S with nothing on a quote or book stream), latency (arrival less exchange time; both feeds read one PC clock, so the
comparison holds even if that clock is off) and reconnects. Two feeds in two processes, so neither slows the other's loop.

Public market data only. Nothing here has a key or can place an order. Output: reports/nautilus_trial/stage_a/<UTC time>/.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import gzip
import io
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

import numpy as np
import pandas as pd

from . import COINS, OUT, TESTNET_WS, coin_of, instrument_id, provider_config, require, testnet

FIELDS = ["kind", "coin", "ts_event_ms", "ts_recv_ms", "trade_id", "px", "sz"]
FLUSH_S = 15
GAP_S = 5.0                     # a quote or book stream silent this long is a gap (the testnet's BTC book updates every second or so)
WARMUP_S = 30.0                 # subscriptions settle and trades replay: left out of the comparison
EDGE_S = 5.0                    # trades this close to either end of the window may be missing from one feed by timing alone
CHANNEL = {"bbo": "quote", "trades": "trade", "l2Book": "book"}
# The success bar, fixed before any run (docs/NAUTILUS_TRIAL.md):
MIN_TRADE_COVERAGE = 0.999
MAX_P50_EXTRA_MS, MAX_P99_EXTRA_MS = 5.0, 50.0


class EventLog:
    """Rows to DIR/<feed>.csv.gz, one gzip member per flush, so a killed feed loses at most FLUSH_S of rows (as hl_recorder.Tape)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.buf: List[list] = []
        self.rows, self.new = 0, not self.path.exists()

    def add(self, kind: str, coin: str, ts_event_ms: float, ts_recv_ms: float, trade_id: str = "", px="", sz="") -> None:
        self.buf.append([kind, coin, int(ts_event_ms), round(float(ts_recv_ms), 3), trade_id, px, sz])
        self.rows += 1

    def flush(self) -> None:
        if not self.buf and not self.new:
            return
        data = io.StringIO(newline="")
        w = csv.writer(data)
        if self.new:
            w.writerow(FIELDS)
            self.new = False
        w.writerows(self.buf)
        with open(self.path, "ab") as f:
            f.write(gzip.compress(data.getvalue().encode("utf-8")))
        self.buf = []


def _meta(out: Path, name: str, **kw) -> None:
    (Path(out) / f"{name}.meta.json").write_text(json.dumps(kw, indent=1, default=str), encoding="utf-8")


# ------------------------------------------------------------------------------------------------ the APEX side
def tap(msg: dict, now_ms: float, log: EventLog) -> int:
    """One raw feed message into the log, before any thinning. Returns the rows it added."""
    kind, d = CHANNEL.get(msg.get("channel")), msg.get("data")
    if kind is None or d is None:
        return 0
    if kind == "trade":
        for x in d:
            log.add("trade", x["coin"], x["time"], now_ms, str(x.get("tid", "")), x.get("px", ""), x.get("sz", ""))
        return len(d)
    if kind == "quote":
        bid, ask = d["bbo"]
        log.add("quote", d["coin"], d["time"], now_ms, "", bid["px"] if bid else "", ask["px"] if ask else "")
    else:
        log.add("book", d["coin"], d["time"], now_ms, "", "", sum(len(s) for s in d["levels"]))
    return 1


async def apex_feed(coins: Iterable[str], minutes: float, out: Path, url: str = TESTNET_WS, connect: Optional[Callable] = None,
                    clock: Callable[[], float] = time.time, sleep: Callable = asyncio.sleep) -> dict:
    """hl_recorder's connect, subscribe and reconnect loop (record()), on the testnet URL, with the tap. connect is websockets.connect."""
    from apex import hl_recorder as hr
    if connect is None:
        import websockets
        connect = websockets.connect
    out = Path(out)
    log, tape = EventLog(out / "apex.csv.gz"), hr.Tape(out / "tape")
    rec = hr.Recorder(tape)
    coins = list(coins)
    start = clock()
    stop_at = start + minutes * 60
    backoff, reconnects, bad = 1, 0, 0
    while clock() < stop_at:
        try:
            async with connect(url, ping_interval=20, max_size=2 ** 24) as ws:
                for s in hr.subscriptions(coins):
                    await ws.send(json.dumps(s))
                backoff, last = 1, clock()
                while clock() < stop_at:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=30)
                    except asyncio.TimeoutError:
                        raise ConnectionError("no data for 30 seconds")
                    now = clock()
                    try:
                        msg = json.loads(raw)
                        tap(msg, now * 1000.0, log)
                        rec.handle(msg)
                    except (KeyError, ValueError, TypeError, IndexError, AttributeError):    # as the recorder: one odd message must not end the feed
                        bad += 1
                    if now - last >= FLUSH_S:
                        log.flush()
                        tape.flush()
                        last = now
        except (OSError, ConnectionError, asyncio.IncompleteReadError) as e:
            reconnects += 1
            hr.note(f"stage_a apex feed reconnecting after {type(e).__name__}: {str(e)[:120]}", log=out / "apex.log")
            await sleep(backoff)
            backoff = min(backoff * 2, hr.MAX_BACKOFF_S)
        except Exception as e:                                  # websockets' own errors: counted as a reconnect, as record() does
            if type(e).__module__.split(".")[0] != "websockets":
                raise
            reconnects += 1
            await sleep(backoff)
            backoff = min(backoff * 2, hr.MAX_BACKOFF_S)
    log.flush()
    tape.flush()
    meta = {"feed": "apex", "url": url, "coins": coins, "start_ms": start * 1000.0, "end_ms": clock() * 1000.0, "rows": log.rows,
            "tape_rows": tape.rows, "reconnects": reconnects, "bad_messages": bad}
    _meta(out, "apex", **meta)
    return meta


# ------------------------------------------------------------------------------------------------ the Nautilus side
def nautilus_node(coins: Iterable[str], out: Path, log_level_file: str = "INFO"):
    """A TradingNode with the Hyperliquid data client on the TESTNET and the counting actor. No exec client, so no key is read or needed."""
    require()
    from nautilus_trader.adapters.hyperliquid import (HYPERLIQUID, HyperliquidDataClientConfig, HyperliquidLiveDataClientFactory,
                                                      HyperliquidProductType)
    from nautilus_trader.config import LoggingConfig, TradingNodeConfig
    from nautilus_trader.live.node import TradingNode
    from nautilus_trader.model.identifiers import TraderId
    coins = list(coins)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    cfg = TradingNodeConfig(
        trader_id=TraderId("APEXNTQ-001"),
        logging=LoggingConfig(log_level="WARNING", log_level_file=log_level_file, log_directory=str(out), log_file_name="nautilus",
                              log_colors=False, print_config=False),
        data_clients={HYPERLIQUID: HyperliquidDataClientConfig(instrument_provider=provider_config(coins), environment=testnet(),
                                                               product_types=(HyperliquidProductType.PERP,))},
        timeout_post_stop=2.0)
    node = TradingNode(config=cfg, loop=fresh_loop())
    node.add_data_client_factory(HYPERLIQUID, HyperliquidLiveDataClientFactory)
    actor = _counter(coins, out)
    node.trader.add_actor(actor)
    node.build()
    return node, actor


def fresh_loop() -> asyncio.AbstractEventLoop:
    """A new event loop, set as current, for one node. Python 3.12+ no longer makes one on demand, and a pytest run has none (2026-11-20)."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    return loop


def _counter(coins: List[str], out: Path):
    from nautilus_trader.common.actor import Actor
    from nautilus_trader.config import ActorConfig
    from nautilus_trader.model.enums import BookType
    from nautilus_trader.model.identifiers import InstrumentId

    class FeedCounter(Actor):
        """Subscribes quotes, trades and L2 book deltas for each coin and logs each, with ts_event and ts_init (Nautilus's arrival time)."""

        def __init__(self) -> None:
            super().__init__(ActorConfig(component_id="APEX-FEED-COUNTER"))
            self.log_ = EventLog(Path(out) / "nautilus.csv.gz")
            self.last = time.time()

        def on_start(self) -> None:
            for c in coins:
                iid = InstrumentId.from_str(instrument_id(c))
                self.subscribe_quote_ticks(iid)
                self.subscribe_trade_ticks(iid)
                self.subscribe_order_book_deltas(iid, BookType.L2_MBP)

        def _maybe_flush(self) -> None:
            if time.time() - self.last >= FLUSH_S:
                self.log_.flush()
                self.last = time.time()

        def on_quote_tick(self, t) -> None:
            self.log_.add("quote", coin_of(t.instrument_id), t.ts_event / 1e6, t.ts_init / 1e6, "", str(t.bid_price), str(t.ask_price))
            self._maybe_flush()

        def on_trade_tick(self, t) -> None:
            self.log_.add("trade", coin_of(t.instrument_id), t.ts_event / 1e6, t.ts_init / 1e6, str(t.trade_id), str(t.price), str(t.size))
            self._maybe_flush()

        def on_order_book_deltas(self, d) -> None:
            self.log_.add("book", coin_of(d.instrument_id), d.ts_event / 1e6, d.ts_init / 1e6, "", "", len(d.deltas))
            self._maybe_flush()

        def on_stop(self) -> None:
            self.log_.flush()

    return FeedCounter()


def count_reconnects(log_dir: Path, pattern: str = r"reconnect") -> int:
    """Nautilus logs a reconnect at INFO ("WebSocket reconnected"); it keeps no counter we can read, so its log file is counted."""
    n = 0
    for p in Path(log_dir).glob("nautilus*.log*"):
        n += sum(1 for ln in p.read_text(encoding="utf-8", errors="replace").splitlines() if re.search(pattern, ln, re.I))
    return n


def nautilus_feed(coins: Iterable[str], minutes: float, out: Path) -> dict:
    node, actor = nautilus_node(coins, out)
    start = time.time()
    node.get_event_loop().call_later(minutes * 60, node.stop)
    try:
        node.run()
    finally:
        node.dispose()
    actor.log_.flush()
    import nautilus_trader
    meta = {"feed": "nautilus", "version": nautilus_trader.__version__, "coins": list(coins), "start_ms": start * 1000.0,
            "end_ms": time.time() * 1000.0, "rows": actor.log_.rows, "reconnects": count_reconnects(out)}
    _meta(out, "nautilus", **meta)
    return meta


# ------------------------------------------------------------------------------------------------ the comparison
def read_log(path: Path) -> pd.DataFrame:
    if not Path(path).exists():
        return pd.DataFrame(columns=FIELDS)
    return pd.read_csv(path, compression="gzip", dtype={"trade_id": str, "coin": str, "kind": str})


def gaps(ts_ms: np.ndarray, start: float, end: float, gap_s: float = GAP_S) -> dict:
    """Silences over gap_s on one stream, the window's edges counted (a stream that never starts is one long gap)."""
    t = np.concatenate([[start], np.sort(ts_ms), [end]])
    d = np.diff(t) / 1000.0
    return {"n": int((d > gap_s).sum()), "max_s": round(float(d.max()), 3) if len(d) else 0.0}


def latency(df: pd.DataFrame) -> dict:
    x = (df["ts_recv_ms"] - df["ts_event_ms"]).to_numpy(dtype=float)
    if not len(x):
        return {"n": 0}
    q = np.percentile(x, [50, 95, 99])
    return {"n": int(len(x)), "p50_ms": round(float(q[0]), 2), "p95_ms": round(float(q[1]), 2), "p99_ms": round(float(q[2]), 2),
            "max_ms": round(float(x.max()), 2), "min_ms": round(float(x.min()), 2)}


def _trade_keys(df: pd.DataFrame, by: str) -> set:
    if by == "id":
        return set(zip(df["coin"], df["trade_id"].astype(str)))
    return set(zip(df["coin"], df["ts_event_ms"].astype("int64"), df["px"].astype(float).round(8), df["sz"].astype(float).round(8)))


def compare(a: pd.DataFrame, n: pd.DataFrame, meta_a: dict, meta_n: dict, coins: Iterable[str] = COINS) -> dict:
    """APEX (a) against Nautilus (n) over the window both feeds covered, after WARMUP_S."""
    start = max(meta_a["start_ms"], meta_n["start_ms"]) + WARMUP_S * 1000.0
    end = min(meta_a["end_ms"], meta_n["end_ms"])
    win = lambda df: df[(df["ts_recv_ms"] >= start) & (df["ts_recv_ms"] <= end)]           # noqa: E731
    a, n = win(a), win(n)
    out: dict = {"window_s": round((end - start) / 1000.0, 1), "counts": {}, "gaps": {}, "latency": {}, "trades": {},
                 "reconnects": {"apex": meta_a.get("reconnects"), "nautilus": meta_n.get("reconnects")}, "checks": {}}
    for kind in ("quote", "trade", "book"):
        for c in coins:
            ka, kn = a[(a["kind"] == kind) & (a["coin"] == c)], n[(n["kind"] == kind) & (n["coin"] == c)]
            out["counts"][f"{kind}/{c}"] = {"apex": int(len(ka)), "nautilus": int(len(kn)),
                                           "ratio": round(len(kn) / len(ka), 4) if len(ka) else None}
            if kind != "trade":
                out["gaps"][f"{kind}/{c}"] = {"apex": gaps(ka["ts_recv_ms"].to_numpy(), start, end),
                                             "nautilus": gaps(kn["ts_recv_ms"].to_numpy(), start, end)}
        out["latency"][kind] = {"apex": latency(a[a["kind"] == kind]), "nautilus": latency(n[n["kind"] == kind])}
    inner = lambda df: df[(df["kind"] == "trade") & (df["ts_event_ms"] >= start + EDGE_S * 1000) & (df["ts_event_ms"] <= end - EDGE_S * 1000)]   # noqa: E731
    ta, tn = inner(a), inner(n)
    by = "id"
    sa, sn = _trade_keys(ta, "id"), _trade_keys(tn, "id")
    if sa and sn and not (sa & sn):                    # Nautilus may not carry the venue's tid: match on time, price and size instead
        by = "time_px_sz"
        sa, sn = _trade_keys(ta, by), _trade_keys(tn, by)
    union = sa | sn
    out["trades"] = {"matched_by": by, "union": len(union), "both": len(sa & sn), "only_apex": len(sa - sn), "only_nautilus": len(sn - sa),
                     "apex_coverage": round(len(sa) / len(union), 5) if union else None,
                     "nautilus_coverage": round(len(sn) / len(union), 5) if union else None,
                     "duplicates": {"apex": int(len(ta) - len(sa)) if by == "id" else None, "nautilus": int(len(tn) - len(sn)) if by == "id" else None}}
    ck = out["checks"]
    ck["every_stream_arrived"] = all(v["nautilus"] > 0 for k, v in out["counts"].items() if not k.startswith("trade"))
    ck["trade_coverage"] = bool(union) and out["trades"]["nautilus_coverage"] >= MIN_TRADE_COVERAGE
    ck["no_extra_gaps"] = all(v["nautilus"]["n"] <= v["apex"]["n"] for v in out["gaps"].values())     # a gap in both is the venue's
    la, ln_ = out["latency"]["book"]["apex"], out["latency"]["book"]["nautilus"]
    ck["latency"] = bool(la.get("n")) and bool(ln_.get("n")) and ln_["p50_ms"] <= la["p50_ms"] + MAX_P50_EXTRA_MS and ln_["p99_ms"] <= la["p99_ms"] + MAX_P99_EXTRA_MS
    ck["no_more_reconnects"] = (meta_n.get("reconnects") or 0) <= (meta_a.get("reconnects") or 0)
    out["passes"] = all(ck.values())
    return out


def compare_dir(d: Path) -> dict:
    d = Path(d)
    meta_a = json.loads((d / "apex.meta.json").read_text(encoding="utf-8"))
    meta_n = json.loads((d / "nautilus.meta.json").read_text(encoding="utf-8"))
    res = compare(read_log(d / "apex.csv.gz"), read_log(d / "nautilus.csv.gz"), meta_a, meta_n, meta_a.get("coins") or COINS)
    (d / "summary.json").write_text(json.dumps(res, indent=1), encoding="utf-8")
    return res


def show(res: dict) -> None:
    print(f"window {res['window_s']} s. Counts (apex / nautilus):")
    for k, v in res["counts"].items():
        print(f"  {k:12s} {v['apex']:8d} {v['nautilus']:8d}  ratio {v['ratio']}")
    for kind, v in res["latency"].items():
        print(f"  latency {kind:6s} apex {v['apex']}  nautilus {v['nautilus']}")
    print(f"  trades {res['trades']}")
    print(f"  reconnects {res['reconnects']}")
    print(f"  checks {res['checks']} -> {'PASS' if res['passes'] else 'FAIL'}", flush=True)


def run(minutes: float, coins: Iterable[str] = COINS, root: Path = OUT / "stage_a", popen: Callable = subprocess.Popen) -> Path:
    d = Path(root) / time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    d.mkdir(parents=True, exist_ok=True)
    args = ["--minutes", str(minutes), "--out", str(d), "--coins", ",".join(coins)]
    kids = [popen([sys.executable, "-m", "apex.nautilus_trial.stage_a", feed, *args],
                  stdout=open(d / f"{feed}.stdout.log", "w", encoding="utf-8"), stderr=subprocess.STDOUT) for feed in ("apex", "nautilus")]
    for k in kids:
        try:
            k.wait(timeout=minutes * 60 + 180)
        except subprocess.TimeoutExpired:
            k.kill()
    return d


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["run", "nautilus", "apex", "compare"])
    ap.add_argument("dir", nargs="?")
    ap.add_argument("--minutes", type=float, default=10.0)
    ap.add_argument("--out")
    ap.add_argument("--coins", default=",".join(COINS))
    a = ap.parse_args(argv)
    coins = [c for c in a.coins.split(",") if c]
    if a.cmd == "apex":
        print(json.dumps(asyncio.run(apex_feed(coins, a.minutes, Path(a.out)))), flush=True)
    elif a.cmd == "nautilus":
        print(json.dumps(nautilus_feed(coins, a.minutes, Path(a.out))), flush=True)
    else:
        d = Path(a.dir) if a.cmd == "compare" else run(a.minutes, coins)
        try:
            res = compare_dir(d)
        except FileNotFoundError as e:
            print(f"one feed wrote nothing ({e.filename}): see the *.stdout.log files in {d}", flush=True)
            return 1
        show(res)
        print(f"written to {d / 'summary.json'}", flush=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ImportError as e:                                   # the optional package is missing: say how to install it, exit 2
        print(str(e), flush=True)
        raise SystemExit(2)
