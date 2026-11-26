"""Public market-data tape collector for the production servers (read-only, no keys, no orders).

Records books and trades from Hyperliquid, Binance spot and USDⓈ-M futures, Bybit (linear, spot)
and OKX into hourly JSONL files with both the venue's event time and the collector's monotonic
receipt time, plus periodic REST server-time probes for clock offsets. Parsing and the record
schema live in apex/strategies/production_rescore/venue_tape.py (unit-tested on recorded fixtures).

SITE RULE. Bybit, OKX, Binance futures and the Binance spot WebSocket are blocked from the APEX PC by
the national filter. The collector refuses them unless APEX_TAPE_SITE=server is set, which the
operator sets only on a production server abroad (docs/research/production/ARCHITECTURE.md). It also
refuses to start if any proxy variable is set and opens every socket with proxy=None: the PC never
routes around the filter. On the PC only Hyperliquid is allowed.

Examples (on a server):
    APEX_TAPE_SITE=server python scripts/collect_venue_tape.py --venue binance_usdm --symbols BTCUSDT ETHUSDT --hours 24
    APEX_TAPE_SITE=server python scripts/collect_venue_tape.py --venue okx --symbols BTC-USDT-SWAP BTC-USDT
    python scripts/collect_venue_tape.py --venue hyperliquid --symbols BTC ETH HYPE --hours 1     # PC or server
Output: data/tape/<venue>/<YYYYMMDD>/<HH>.jsonl (gitignored). Large data never goes into git.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from apex.strategies.production_rescore.venue_tape import (  # noqa: E402
    VENUES,
    SeqTracker,
    SiteGuardError,
    check_site,
    clock_probe_record,
    parse,
    ping_message,
    subscriptions,
    tape_path,
    ws_url,
)


class HourlyWriter:
    def __init__(self, root: str, venue: str):
        self.root, self.venue, self.path, self.fh = root, venue, None, None

    def write(self, rec: dict) -> None:
        p = tape_path(self.root, self.venue, rec["rx_wall_ms"])
        if p != self.path:
            if self.fh:
                self.fh.close()
            os.makedirs(os.path.dirname(p), exist_ok=True)
            self.fh, self.path = open(p, "a", encoding="utf-8"), p
        self.fh.write(json.dumps(rec, separators=(",", ":")) + "\n")

    def close(self) -> None:
        if self.fh:
            self.fh.close()


async def clock_probes(venue: str, writer: HourlyWriter, every_s: float, stop: asyncio.Event) -> None:
    url = VENUES[venue].time_url
    if not url:
        return
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never a proxy
    while not stop.is_set():
        try:
            s = time.monotonic_ns()
            body = await asyncio.to_thread(lambda: json.loads(opener.open(url, timeout=5).read()))
            r = time.monotonic_ns()
            rec = clock_probe_record(venue, s, r, body)
            rec["rx_wall_ms"] = time.time_ns() // 1_000_000
            writer.write(rec)
        except Exception as e:  # logged, never retried in a tight loop
            print(f"clock probe {venue}: {e}", file=sys.stderr)
        try:
            await asyncio.wait_for(stop.wait(), timeout=every_s)
        except asyncio.TimeoutError:
            pass


async def run(venue: str, symbols: list[str], hours: float, root: str, keep_raw: bool, probe_s: float) -> int:
    import websockets  # lazy: tests never need it

    writer = HourlyWriter(root, venue)
    seq = SeqTracker()
    stop = asyncio.Event()
    deadline = time.monotonic() + hours * 3600
    probe = asyncio.create_task(clock_probes(venue, writer, probe_s, stop))
    n, reconnects = 0, 0
    try:
        while time.monotonic() < deadline:
            try:
                async with websockets.connect(ws_url(venue, symbols), proxy=None, max_size=2**23,
                                              ping_interval=20 if venue.startswith("binance") else None) as ws:
                    if not venue.startswith("binance"):
                        for m in subscriptions(venue, symbols):
                            await ws.send(json.dumps(m))
                    last_ping = time.monotonic()
                    ping_s = VENUES[venue].ping_s
                    while time.monotonic() < deadline:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=5)
                        except asyncio.TimeoutError:
                            raw = None
                        if ping_s and time.monotonic() - last_ping > ping_s:
                            pm = ping_message(venue)
                            await ws.send(pm if isinstance(pm, str) else json.dumps(pm))
                            last_ping = time.monotonic()
                        if raw is None:
                            continue
                        rx_ns, rx_wall = time.monotonic_ns(), time.time_ns() // 1_000_000
                        for rec in parse(venue, raw):
                            rec["rx_ns"], rec["rx_wall_ms"] = rx_ns, rx_wall
                            rec["gap"] = seq.update(rec)
                            if keep_raw:
                                rec["raw"] = raw if isinstance(raw, str) else raw.decode()
                            writer.write(rec)
                            n += 1
            except Exception as e:
                reconnects += 1
                print(f"{venue}: socket error {e!r}; reconnect {reconnects} in 5 s", file=sys.stderr)
                await asyncio.sleep(5)
    finally:
        stop.set()
        await probe
        writer.close()
    print(json.dumps({"venue": venue, "records": n, "reconnects": reconnects, "seq_gaps": seq.gaps,
                      "seq_backwards": seq.backwards}))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="APEX public tape collector (server use; see module docstring)")
    ap.add_argument("--venue", required=True, choices=sorted(VENUES))
    ap.add_argument("--symbols", nargs="+", required=True)
    ap.add_argument("--hours", type=float, default=1.0)
    ap.add_argument("--root", default=os.path.join("data", "tape"))
    ap.add_argument("--keep-raw", action="store_true", help="also store the raw frame (for re-parsing)")
    ap.add_argument("--clock-probe-s", type=float, default=15.0)
    a = ap.parse_args(argv)
    try:
        check_site([a.venue])
    except SiteGuardError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    return asyncio.run(run(a.venue, a.symbols, a.hours, a.root, a.keep_raw, a.clock_probe_s))


if __name__ == "__main__":
    raise SystemExit(main())
