"""Paper shadow of the HL market maker on the live public feeds (read-only: no keys, no orders, no signing).

Quotes virtually with the registered policy (docs/pending/hl_mm_engine.md), applies the simulator's pessimistic queue rule to the live
Hyperliquid book and trades, and records every would-fill with its 1/5/30/60 s markouts. Built to run on the Tokyo server:

    APEX_TAPE_SITE=server python scripts/run_hl_mm_paper.py --coins xyz:NVDA,xyz:SILVER,BTC --hours 24
    python scripts/run_hl_mm_paper.py --coins xyz:NVDA --minutes 10          # the PC: Hyperliquid only, so the no-lead quoter

SITE RULE (apex/strategies/production_rescore/venue_tape.check_site): the Binance USD-M feed is blocked from the PC by the national
filter and is opened only with APEX_TAPE_SITE=server; any proxy variable stops the runner on every site; sockets use proxy=None.
Without Binance the runner says so and quotes the registered no-lead control (beta 0, no pulls).

Output: state/hl_mm_paper/<UTC day>/fills.jsonl and state/hl_mm_paper/summary.json (gitignored). A HALT file in that folder pulls every
virtual quote until removed; a STOP file ends the run cleanly.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from apex.strategies.hl_mm import data as mm_data  # noqa: E402
from apex.strategies.hl_mm.paper import LIVE_ORDER_CAPABLE, PAPER_SHADOW_ONLY, PaperRunner  # noqa: E402
from apex.strategies.hl_mm.policy import QuoteParams  # noqa: E402
from apex.strategies.hl_mm.study import FAMILIES, SIZE_USD  # noqa: E402
from apex.strategies.production_rescore.venue_tape import SiteGuardError, check_site, parse  # noqa: E402

EXECUTION_MODE = "PAPER_SHADOW_ONLY"
HL_WS = "wss://api.hyperliquid.xyz/ws"
BN_WS = "wss://fstream.binance.com/market/stream?streams="     # aggTrade is served under /market since the 2026 split (apex/fullrate.py)
OUT = Path("state/hl_mm_paper")
TWINS = {c: s for f in FAMILIES.values() for c, s in f["markets"].items()}


def hl_subscriptions(coins):
    return [{"method": "subscribe", "subscription": {"type": t, "coin": c}} for c in coins for t in ("bbo", "trades")]


async def hl_loop(runner: PaperRunner, coins, stop) -> None:
    import websockets
    backoff = 1.0
    while not stop():
        try:
            async with websockets.connect(HL_WS, proxy=None, ping_interval=None, max_size=2 ** 23) as ws:
                for m in hl_subscriptions(coins):
                    await ws.send(json.dumps(m))
                backoff, last_ping = 1.0, time.time()
                while not stop():
                    if time.time() - last_ping > 50:
                        await ws.send(json.dumps({"method": "ping"}))
                        last_ping = time.time()
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=30)
                    except asyncio.TimeoutError:
                        break                                            # silent feed: reconnect
                    recv_ms = int(time.time() * 1000)
                    for rec in parse("hyperliquid", raw):
                        runner.on_record(rec, recv_ms)
        except Exception as e:                                           # network errors: back off and reconnect
            print(f"hl feed: {type(e).__name__}: {e}", flush=True)
        for m in runner.markets.values():
            m.engine.drop_quotes()                                       # a hole: the dead-man's switch would have pulled them
        await asyncio.sleep(backoff)
        backoff = min(60.0, backoff * 2)


async def bn_loop(runner: PaperRunner, symbols, stop) -> None:
    import websockets
    url = BN_WS + "/".join(f"{s.lower()}@aggTrade" for s in symbols)
    backoff = 1.0
    while not stop():
        try:
            async with websockets.connect(url, proxy=None, max_size=2 ** 23) as ws:
                backoff = 1.0
                while not stop():
                    raw = await asyncio.wait_for(ws.recv(), timeout=30)
                    for rec in parse("binance_usdm", raw):
                        runner.on_record(rec, int(time.time() * 1000))
        except Exception as e:
            print(f"binance feed: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(backoff)
        backoff = min(60.0, backoff * 2)


async def main_async(a) -> int:
    coins = [c for c in a.coins.split(",") if c]
    use_bn = False
    try:
        check_site(["hyperliquid"])
        if not a.no_binance:
            check_site(["binance_usdm"])
            use_bn = True
    except SiteGuardError as e:
        if "proxy" in str(e).lower():
            print(f"refused: {e}", flush=True)
            return 2
        print(f"Binance not used: {e}. Quoting the no-lead control on Hyperliquid only.", flush=True)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    params = QuoteParams(edge_bp=a.edge, theta_bp=a.theta, window_ms=a.window)
    runner = PaperRunner({c: TWINS.get(c) for c in coins}, out, mm_data.growth_mode(a.data_root), params=params,
                         latency_ms=a.latency, pi_hl_ms=a.pi_hl, use_binance=use_bn, sizes=dict(SIZE_USD))
    t_end = time.time() + (a.minutes * 60 if a.minutes else a.hours * 3600)
    stop = lambda: time.time() >= t_end or (out / "STOP").exists()
    tasks = [asyncio.create_task(hl_loop(runner, coins, stop))]
    if use_bn:
        tasks.append(asyncio.create_task(bn_loop(runner, sorted({TWINS[c] for c in coins if TWINS.get(c)}), stop)))
    while not stop():
        await asyncio.sleep(min(60.0, max(1.0, t_end - time.time())))
        runner.write_summary()
    for t in tasks:
        t.cancel()
    runner.write_summary()
    print(json.dumps(runner.summary(), indent=1), flush=True)
    return 0


def main(argv=None) -> int:
    assert PAPER_SHADOW_ONLY and not LIVE_ORDER_CAPABLE
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--coins", default="xyz:NVDA,xyz:SILVER,xyz:CL,BTC,ETH")
    ap.add_argument("--hours", type=float, default=24.0)
    ap.add_argument("--minutes", type=float, default=None)
    ap.add_argument("--edge", type=float, default=1.0, help="the development choice for families A1 and A3 (docs/research/mm/REPORT.md)")
    ap.add_argument("--theta", type=float, default=1.0)
    ap.add_argument("--window", type=int, default=500)
    ap.add_argument("--latency", type=int, default=200)
    ap.add_argument("--pi-hl", type=int, default=100)
    ap.add_argument("--no-binance", action="store_true")
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--data-root", default=None)
    a = ap.parse_args(argv)
    return asyncio.run(main_async(a))


if __name__ == "__main__":
    sys.exit(main())
