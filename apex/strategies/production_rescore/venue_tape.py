"""Venue tape normalisation for the production collectors (pure functions, no network).

scripts/collect_venue_tape.py owns the sockets; this module owns everything that can be unit-tested
offline: venue endpoints and subscription messages, message parsers that map every venue's public
book/trade payloads onto one record schema, a sequence-gap tracker, and the site guard that keeps
venues blocked in Indonesia off the PC.

Record schema (one JSON object per line):
  v       venue key (VENUES)
  ch      'bbo' | 'book' | 'trade'
  sym     venue symbol
  ex_ms   exchange event time in ms (int) or None when the venue sends none (Binance spot bookTicker)
  ex2_ms  second exchange time when the venue sends one (Binance futures T, Bybit cts, trade time)
  seq     venue update id / sequence (int) or None
  kind    'snapshot' | 'delta' for books, else None
  b, a    [[px, sz], ...] as the venue's own strings (never floats: venue precision is preserved)
  t       trades [[px, sz, side, ex_ms, id], ...] for ch == 'trade'
  rx_ns   receipt time, time.monotonic_ns() of the collector (PC/receipt clock; never mixed with ex_ms)
  rx_wall_ms  receipt wall clock, for joining files only
Clock rule (GROUND_TRUTH): ex_ms is the venue clock, rx_ns the collector's monotonic clock. Offsets
between them are estimated only from the separate clock probes (``clock_probe_record``).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Iterable

# Hosts the national filter blocks from the PC (docs/research/mev/README.md, E section 1). The
# collector refuses them unless the operator declares this process runs on a production server.
SITE_ENV = "APEX_TAPE_SITE"
SERVER_SITE = "server"


@dataclass(frozen=True)
class Venue:
    key: str
    ws_url: str
    blocked_from_pc: bool
    time_url: str | None
    ping_s: float | None
    note: str


VENUES: dict[str, Venue] = {
    "hyperliquid": Venue("hyperliquid", "wss://api.hyperliquid.xyz/ws", False, None, 50.0,
                         "l2Book/bbo/trades carry HL block time; 1000-subscription and 10-connection per-IP caps"),
    "binance_spot": Venue("binance_spot", "wss://stream.binance.com:9443/stream", True,
                          "https://api.binance.com/api/v3/time", None,
                          "WS port 9443 does not connect from the PC (filter-style DNS); REST is reachable"),
    "binance_usdm": Venue("binance_usdm", "wss://fstream.binance.com/stream", True,
                          "https://fapi.binance.com/fapi/v1/time", None, "fapi/fstream not reachable from the PC"),
    "bybit_linear": Venue("bybit_linear", "wss://stream.bybit.com/v5/public/linear", True,
                          "https://api.bybit.com/v5/market/time", 20.0, "blocked from the PC"),
    "bybit_spot": Venue("bybit_spot", "wss://stream.bybit.com/v5/public/spot", True,
                        "https://api.bybit.com/v5/market/time", 20.0, "blocked from the PC"),
    "okx": Venue("okx", "wss://ws.okx.com:8443/ws/v5/public", True,
                 "https://www.okx.com/api/v5/public/time", 25.0, "all okx.com hosts blocked from the PC"),
}


class SiteGuardError(RuntimeError):
    """Raised when a venue blocked from the PC is requested without the server declaration."""


def check_site(venue_keys: Iterable[str], env: dict | None = None) -> None:
    """Refuse blocked venues unless APEX_TAPE_SITE=server; refuse any proxy configuration anywhere.

    The PC must never route around the filter, so a proxy variable is an error on every site; the
    collector also passes proxy=None to the socket library.
    """
    env = dict(os.environ if env is None else env)
    for k in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"):
        if env.get(k):
            raise SiteGuardError(f"{k} is set; the tape collector never runs through a proxy")
    site = env.get(SITE_ENV, "pc")
    for key in venue_keys:
        if key not in VENUES:
            raise SiteGuardError(f"unknown venue {key!r}")
        if VENUES[key].blocked_from_pc and site != SERVER_SITE:
            raise SiteGuardError(f"{key} is blocked from the PC; run it only on a production server with {SITE_ENV}={SERVER_SITE}")


# ---------------------------------------------------------------------------------- subscriptions
def subscriptions(venue: str, symbols: list[str]) -> list[Any]:
    """Messages to send after connect (Binance uses URL streams; returns the stream list instead)."""
    if venue == "hyperliquid":
        out = []
        for c in symbols:
            for t in ("l2Book", "bbo", "trades"):
                out.append({"method": "subscribe", "subscription": {"type": t, "coin": c}})
        return out
    if venue == "binance_spot":
        return [f"{s.lower()}@{ch}" for s in symbols for ch in ("bookTicker", "depth@100ms", "aggTrade")]
    if venue == "binance_usdm":
        return [f"{s.lower()}@{ch}" for s in symbols for ch in ("bookTicker", "depth5@100ms", "aggTrade")]
    if venue.startswith("bybit"):
        args = [f"{t}.{s}" for s in symbols for t in ("orderbook.1", "orderbook.50", "publicTrade")]
        return [{"op": "subscribe", "args": args[i:i + 10]} for i in range(0, len(args), 10)]
    if venue == "okx":
        args = [{"channel": ch, "instId": s} for s in symbols for ch in ("bbo-tbt", "books5", "trades")]
        return [{"op": "subscribe", "args": args}]
    raise KeyError(venue)


def ws_url(venue: str, symbols: list[str]) -> str:
    base = VENUES[venue].ws_url
    if venue.startswith("binance"):
        return base + "?streams=" + "/".join(subscriptions(venue, symbols))
    return base


def ping_message(venue: str) -> Any:
    if venue == "hyperliquid":
        return {"method": "ping"}
    if venue.startswith("bybit"):
        return {"op": "ping"}
    if venue == "okx":
        return "ping"
    return None  # Binance pings the client; the socket library answers


# ---------------------------------------------------------------------------------- parsing
def _i(x) -> int | None:
    return None if x is None else int(x)


def _lv(levels) -> list[list[str]]:
    return [[str(lv[0]), str(lv[1])] for lv in levels]


def _rec(v, ch, sym, ex, ex2=None, seq=None, kind=None, b=None, a=None, t=None) -> dict:
    return {"v": v, "ch": ch, "sym": sym, "ex_ms": _i(ex), "ex2_ms": _i(ex2), "seq": _i(seq), "kind": kind,
            "b": b, "a": a, "t": t}


def parse(venue: str, raw: str | bytes) -> list[dict]:
    """Parse one websocket text frame into zero or more normalised records (no receipt fields)."""
    if isinstance(raw, bytes):
        raw = raw.decode()
    if raw in ("pong", "ping"):
        return []
    msg = json.loads(raw)
    if venue == "hyperliquid":
        return _parse_hl(msg)
    if venue.startswith("binance"):
        return _parse_binance(venue, msg)
    if venue.startswith("bybit"):
        return _parse_bybit(venue, msg)
    if venue == "okx":
        return _parse_okx(msg)
    raise KeyError(venue)


def _parse_hl(msg: dict) -> list[dict]:
    ch, d = msg.get("channel"), msg.get("data")
    if ch == "l2Book":
        bids, asks = d["levels"]
        return [_rec("hyperliquid", "book", d["coin"], d["time"], kind="snapshot",
                     b=[[x["px"], x["sz"]] for x in bids], a=[[x["px"], x["sz"]] for x in asks])]
    if ch == "bbo":
        bid, ask = d["bbo"]
        return [_rec("hyperliquid", "bbo", d["coin"], d["time"],
                     b=[[bid["px"], bid["sz"]]] if bid else [], a=[[ask["px"], ask["sz"]]] if ask else [])]
    if ch == "trades":
        out: dict[str, list] = {}
        for x in d:
            out.setdefault(x["coin"], []).append([x["px"], x["sz"], "buy" if x["side"] == "B" else "sell",
                                                  int(x["time"]), str(x["tid"])])
        return [_rec("hyperliquid", "trade", c, max(t[3] for t in ts), t=ts) for c, ts in out.items()]
    return []  # subscriptionResponse, pong, ...


def _parse_binance(venue: str, msg: dict) -> list[dict]:
    d = msg.get("data", msg)
    stream = msg.get("stream", "")
    if not isinstance(d, dict):
        return []
    e = d.get("e")
    if e == "bookTicker" or ("b" in d and "B" in d and "a" in d and "A" in d and "u" in d and e is None):
        # spot bookTicker carries no event time (ex_ms None); futures carries E (event) and T (transaction)
        return [_rec(venue, "bbo", d["s"], d.get("E"), d.get("T"), d.get("u"), b=[[d["b"], d["B"]]], a=[[d["a"], d["A"]]])]
    if e == "depthUpdate":
        return [_rec(venue, "book", d["s"], d.get("E"), d.get("T"), d.get("u"), kind="delta", b=_lv(d["b"]), a=_lv(d["a"]))]
    if e == "aggTrade":
        side = "sell" if d.get("m") else "buy"  # m = buyer is maker -> the aggressor sold
        return [_rec(venue, "trade", d["s"], d.get("E"), d.get("T"), d.get("a"),
                     t=[[d["p"], d["q"], side, int(d["T"]), str(d["a"])]])]
    if "lastUpdateId" in d and "bids" in d:  # partial book depth (no event time)
        sym = stream.split("@")[0].upper() or None
        return [_rec(venue, "book", sym, None, None, d["lastUpdateId"], kind="snapshot", b=_lv(d["bids"]), a=_lv(d["asks"]))]
    return []


def _parse_bybit(venue: str, msg: dict) -> list[dict]:
    topic = msg.get("topic", "")
    if topic.startswith("orderbook."):
        d = msg["data"]
        depth = int(topic.split(".")[1])
        return [_rec(venue, "bbo" if depth == 1 else "book", d["s"], msg.get("ts"), msg.get("cts"), d.get("u"),
                     kind=msg.get("type"), b=_lv(d.get("b", [])), a=_lv(d.get("a", [])))]
    if topic.startswith("publicTrade."):
        ts = [[x["p"], x["v"], "buy" if x["S"] == "Buy" else "sell", int(x["T"]), str(x["i"])] for x in msg["data"]]
        sym = topic.split(".", 1)[1]
        return [_rec(venue, "trade", sym, msg.get("ts"), max(t[3] for t in ts) if ts else None, t=ts)]
    return []  # op responses, pong


def _parse_okx(msg: dict) -> list[dict]:
    arg, data = msg.get("arg") or {}, msg.get("data")
    if not data:
        return []  # event: subscribe / error
    ch, inst = arg.get("channel"), arg.get("instId")
    out = []
    if ch in ("bbo-tbt", "books5", "books"):
        for d in data:
            kind = msg.get("action") or "snapshot"
            out.append(_rec("okx", "bbo" if ch == "bbo-tbt" else "book", inst, d["ts"], None, d.get("seqId"),
                            kind=kind, b=_lv(d.get("bids", [])), a=_lv(d.get("asks", []))))
        return out
    if ch == "trades":
        ts = [[d["px"], d["sz"], d["side"], int(d["ts"]), str(d["tradeId"])] for d in data]
        return [_rec("okx", "trade", inst, max(t[3] for t in ts), None, t=ts)]
    return []


class SeqTracker:
    """Flags gaps/out-of-order updates per (venue, channel, symbol) stream.

    Bybit ``u`` and OKX ``seqId`` increase by one per update on a book stream (a snapshot resets);
    Binance diff-depth ``u`` only increases. HL has no sequence number: block time must not go back.
    """

    def __init__(self):
        self.last: dict[tuple, int] = {}
        self.gaps = 0
        self.backwards = 0

    def update(self, rec: dict) -> str:
        key = (rec["v"], rec["ch"], rec["sym"])
        seq = rec["seq"] if rec["seq"] is not None else rec["ex_ms"]
        if seq is None:
            return "unsequenced"
        prev = self.last.get(key)
        self.last[key] = seq
        if prev is None or rec.get("kind") == "snapshot" and rec["v"] != "hyperliquid":
            return "start"
        if seq < prev:
            self.backwards += 1
            return "backwards"
        strict_plus_one = rec["v"].startswith("bybit") and rec["ch"] == "book" and rec.get("kind") == "delta"
        if strict_plus_one and seq != prev + 1:
            self.gaps += 1
            return "gap"
        return "ok"


def clock_probe_record(venue: str, send_ns: int, recv_ns: int, body: dict | list) -> dict:
    """Normalise a REST server-time probe: venue clock vs collector monotonic clock, never subtracted here."""
    if venue.startswith("binance"):
        st = body["serverTime"]
    elif venue.startswith("bybit"):
        st = int(body["time"]) if "time" in body else int(body["result"]["timeNano"]) // 1_000_000
    elif venue == "okx":
        st = int(body["data"][0]["ts"])
    else:
        raise KeyError(venue)
    return {"v": venue, "ch": "clock", "ex_ms": int(st), "send_ns": int(send_ns), "rx_ns": int(recv_ns)}


def tape_path(root: str, venue: str, wall_ms: int) -> str:
    """Hourly file: <root>/<venue>/<YYYYMMDD>/<HH>.jsonl (UTC, from the receipt wall clock)."""
    import datetime as _dt

    t = _dt.datetime.fromtimestamp(wall_ms / 1000, tz=_dt.timezone.utc)
    return os.path.join(root, venue, t.strftime("%Y%m%d"), t.strftime("%H") + ".jsonl")
