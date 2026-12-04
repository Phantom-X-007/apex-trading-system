"""O3 oracle-lag recorder: real, public, per-feed and per-protocol oracle staleness measurement (Track C, Pure Lane A).

Why this exists: `o3_oracle_lag_analyzer.py` scores oracle-lag observations, but until now it only ever ran on its
own synthetic fixture. Master strategy section 11 O3 says "measure the lag distribution per feed and per protocol,
and the fill we'd get, net of fees, in shadow". This module is that measurement: it reads public oracle prices and
an executable CEX bid/ask, turns each poll into `OracleLagObservation`s for every protocol that consumes the feed,
appends them to an append-only JSONL log and writes a sealed analyzer snapshot plus a history distribution.

Read-only and shadow-only (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `PROHIBITS_PRICE_PUSHING = True`).
No key, no signing, no order, no wallet. We only read the oracle; we never touch it or its source markets (hard
line 1). Network is OFF by default: `allow_network=False` installs a transport that refuses every call. Every
network call goes through an injectable `transport(method, url, payload, timeout_s) -> decoded JSON`.

Sources (public, unauthenticated):
  * Chainlink push feeds, read on chain through a public Ethereum JSON-RPC node: `eth_getBlockByNumber("latest")`
    gives the chain clock (block number + timestamp), then `latestRoundData()` (0xfeaf968c) and `decimals()`
    (0x313ce567) are `eth_call`ed AT THAT BLOCK, so price, updatedAt and "now" share one chain state.
  * Pyth pull feeds through Hermes `GET /v2/updates/price/latest?ids[]=...&parsed=true` (`publish_time`, seconds).
  * Executable CEX reference bid/ask: Coinbase `GET /products/<P>/ticker` (USD), Kraken `Ticker` (USD) fallback,
    Binance spot `ticker/bookTicker` (USDT; flagged, carries USDT/USD basis) last.

Math and clocks (GROUND_TRUTH 0.2: exchange, receipt and PC clocks are never mixed):
  * Chainlink lag is measured on the CHAIN clock only: `chain_lag_s = block.timestamp - updatedAt` (both chain
    seconds, same block). The analyzer works on one clock, so the row maps it onto the receipt clock as
    `oracle_publish_ts_ms = oracle_receipt_ms - chain_lag_s * 1000`; no raw chain timestamp is compared to the PC.
  * Pyth lag is `age_at_receipt_ms = oracle_receipt_ms - publish_time * 1000`: Pythnet publish clock vs this PC's
    receipt clock. That IS cross-clock, so the row says `cross_clock = True`; PC skew (`state/fund/health.json`
    "clock") bounds its error. Hermes is the freshest off-chain price, so for a pull-oracle protocol this is a
    LOWER bound on the on-chain age that protocol actually prices from (it prices from the last pushed update).
  * The analyzer's `now_ms` is the later receipt of the (oracle, CEX) pair, so its `lag_ms` also includes the gap
    between the two receipts (oracles are read first, then the CEX); every row keeps both receipts and the pure
    `lag_ms` so the gap can be removed in analysis.
  * CEX quotes carry receipt time only (Coinbase's `time` is the last trade, not the book; Kraken and Binance
    book tickers carry none). `cex_ts_ms = cex_receipt_ms`.
  * Divergence, threshold, heartbeat, no-mid-fill edge (buy the stale protocol at the oracle price and hedge at the
    CEX bid, or sell to it and hedge at the CEX ask), costs and the decision are the analyzer's, unchanged.
  * `our_reaction_ms` is MEASURED: the CEX request round trip from this machine (a lower bound on our reaction).
    `expected_oracle_update_ms` is an ASSUMED per-feed constant (Chainlink: one Ethereum block, 12 s; Pyth: one
    Pythnet slot, 400 ms) and every row says `latency_model = "assumed_per_feed_spec"`.
  * Sampling at arbitrary poll times measures the age-at-observation distribution (what a taker would meet), not
    the update-interval distribution. The history summary also counts distinct oracle updates seen per feed.

Consumer kinds (`CONSUMER_KINDS`): the analyzer's fill (buy from or sell to the protocol at the oracle price) exists
only on oracle-priced trading venues (Avantis, GMX). On a lending market (Aave, Kamino, MarginFi) a stale oracle
shifts liquidation timing and is never a fill, so scored rows carry `fill_model_applies` / `fillable_actionable`
and the history counts fillable edge separately.

Measured on 2026-12-04 (one live smoke): the Chainlink path and the CEX path work; Pyth Hermes answered HTTP 401
(it now wants an API key). The Pyth rows therefore stay empty until the owner provides a Hermes key through an
official path; this module never routes around the refusal.

Feed parameters (deviation threshold, heartbeat) are declared in `DEFAULT_FEEDS` with `spec_verified = False`:
they are the commonly published values for these feeds and must be re-checked on data.chain.link before a
verdict (GROUND_TRUTH section 8 rule: do not guess). Which protocol consumes which feed is declared, not read from
chain (`consumer_mapping = "declared"`). Costs are the analyzer's defaults, not measured per protocol.

Outputs (paper/shadow evidence only, never read by any order path):
  * `data/recorders/o3_oracle_lag.jsonl`: one row per (feed, poll) with every raw clock, append-only, fsynced,
    each row sealed with `row_sha256`.
  * `state/paper/o3_oracle_lag.json`: sealed analyzer snapshot of the latest poll + `history` distribution; written
    atomically, and only when the poll produced at least one valid observation (never clobbered by a failure).
  * `state/paper/o3_oracle_lag_status.json`: the last poll's status and errors, written every poll.

CLI:
  python -m apex.liq_desk.o3_oracle_lag_recorder --fixture                      # offline, deterministic
  python -m apex.liq_desk.o3_oracle_lag_recorder --allow-network --once         # one real public poll
  python -m apex.liq_desk.o3_oracle_lag_recorder --allow-network --samples 60 --interval-s 10
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import time
import urllib.error
import urllib.request
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from apex import live_public_feeds as lpf
from apex import live_recorders_suite as lrs
from apex.liq_desk import o3_oracle_lag_analyzer as o3

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PROHIBITS_PRICE_PUSHING: bool = True
READ_ONLY_PUBLIC_DATA: bool = True
SCHEMA: str = "apex.liq_desk.o3_oracle_lag_recorder.v1"
ROW_SCHEMA: str = "apex.liq_desk.o3_oracle_lag_row.v1"

DEFAULT_ROWS_PATH = Path("data/recorders/o3_oracle_lag.jsonl")
DEFAULT_SNAPSHOT_PATH = Path("state/paper/o3_oracle_lag.json")
DEFAULT_STATUS_PATH = Path("state/paper/o3_oracle_lag_status.json")
DEFAULT_TIMEOUT_S = 8.0
MAX_HISTORY_ROWS = 50_000
MAX_CLOCK_AHEAD_MS = 2_000          # a Pyth publish time this far ahead of our receipt clock is rejected (PC skew)
USER_AGENT = "apex-public-feeds/1"   # generic: names no person, account or machine
MAX_RESPONSE_BYTES = 4 * 1024 * 1024

ETH_RPC_URL = "https://ethereum-rpc.publicnode.com"
PYTH_HERMES_HOST = "hermes.pyth.network"
SEL_LATEST_ROUND_DATA = "0xfeaf968c"
SEL_DECIMALS = "0x313ce567"

_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
_ZERO = Decimal(0)
_BP = Decimal(10_000)
_ADDR_RE = re.compile(r"0x[0-9a-fA-F]{40}")
_HEX_RE = re.compile(r"0x[0-9a-fA-F]*")
_PYTH_ID_RE = re.compile(r"[0-9a-f]{64}")
_LABEL_RE = re.compile(r"[a-z0-9][a-z0-9_]{0,47}")

TransportFn = Callable[[str, str, Any, float], Any]
ClockFn = Callable[[], int]


class O3RecorderError(Exception):
    """Fail-closed recorder error carrying a short machine-readable code (never upstream text)."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message


# --------------------------------------------------------------------------- feed specification
@dataclass(frozen=True)
class OracleFeedSpec:
    """One public oracle feed and the protocols declared to price from it."""

    feed_key: str
    feed_kind: str                      # "CHAINLINK" | "PYTH"
    asset: str
    source_ref: str                     # Chainlink aggregator address on `chain`, or Pyth feed id (64 hex, no 0x)
    chain: str                          # "ethereum" | "pythnet"
    deviation_threshold_bps: Decimal
    heartbeat_s: int
    consumers: tuple[str, ...]
    expected_oracle_update_ms: int
    spec_verified: bool = False
    note: str = ""

    def __post_init__(self) -> None:
        if not _LABEL_RE.fullmatch(self.feed_key):
            raise O3RecorderError("BAD_FEED_SPEC", "feed_key")
        if self.feed_kind not in o3.VALID_FEED_KINDS:
            raise O3RecorderError("BAD_FEED_SPEC", "feed_kind")
        if self.feed_kind == "CHAINLINK" and not _ADDR_RE.fullmatch(self.source_ref):
            raise O3RecorderError("BAD_FEED_SPEC", "chainlink source_ref must be a 0x address")
        if self.feed_kind == "PYTH" and not _PYTH_ID_RE.fullmatch(self.source_ref):
            raise O3RecorderError("BAD_FEED_SPEC", "pyth source_ref must be 64 lowercase hex without 0x")
        if not self.consumers or any(not _LABEL_RE.fullmatch(c) for c in self.consumers):
            raise O3RecorderError("BAD_FEED_SPEC", "consumers")
        if isinstance(self.deviation_threshold_bps, (bool, float)) or not isinstance(self.deviation_threshold_bps, Decimal):
            raise O3RecorderError("BAD_FEED_SPEC", "deviation_threshold_bps must be Decimal")
        if not (_ZERO < self.deviation_threshold_bps <= Decimal(2000)):
            raise O3RecorderError("BAD_FEED_SPEC", "deviation_threshold_bps range")
        if not (1 <= self.heartbeat_s <= 86_400) or not (1 <= self.expected_oracle_update_ms <= 600_000):
            raise O3RecorderError("BAD_FEED_SPEC", "heartbeat/update range")


_CL_NOTE = "Chainlink push feed; 0.5%/3600s are the commonly published parameters: re-verify on data.chain.link."
_PYTH_NOTE = ("Pyth pull feed via Hermes; no on-chain deviation rule, the 50 bp threshold and 60 s heartbeat are "
              "the analyzer's divergence/age flags only. Hermes age is a lower bound on the on-chain age.")

DEFAULT_FEEDS: tuple[OracleFeedSpec, ...] = (
    OracleFeedSpec("chainlink_eth_usd_ethereum", "CHAINLINK", "ETH", "0x5f4eC3Df9cbd43714FE2740f5E3616155c5b8419",
                   "ethereum", Decimal("50"), 3600, ("aave_v3",), 12_000, note=_CL_NOTE),
    OracleFeedSpec("chainlink_btc_usd_ethereum", "CHAINLINK", "BTC", "0xF4030086522a5bEEa4988F8cA5B36dbC97BeE88c",
                   "ethereum", Decimal("50"), 3600, ("aave_v3",), 12_000, note=_CL_NOTE),
    OracleFeedSpec("pyth_btc_usd", "PYTH", "BTC", lpf.PYTH_FEED_IDS["BTC"], "pythnet", Decimal("50"), 60,
                   ("kamino", "marginfi", "avantis"), 400, note=_PYTH_NOTE),
    OracleFeedSpec("pyth_eth_usd", "PYTH", "ETH", lpf.PYTH_FEED_IDS["ETH"], "pythnet", Decimal("50"), 60,
                   ("kamino", "marginfi", "avantis"), 400, note=_PYTH_NOTE),
    OracleFeedSpec("pyth_sol_usd", "PYTH", "SOL", lpf.PYTH_FEED_IDS["SOL"], "pythnet", Decimal("50"), 60,
                   ("kamino", "marginfi"), 400, note=_PYTH_NOTE),
)

# How each declared consumer uses the feed. Lending markets value collateral/debt at the oracle (a stale price
# moves liquidation timing; nobody can trade with the pool at it). Oracle-priced trading venues fill at the oracle.
CONSUMER_KINDS: Mapping[str, str] = {
    "aave_v3": "LENDING",
    "morpho": "LENDING",
    "spark": "LENDING",
    "kamino": "LENDING",
    "marginfi": "LENDING",
    "avantis": "ORACLE_PRICED_TRADING",
    "gmx_v2": "ORACLE_PRICED_TRADING",
}

COINBASE_PRODUCTS = {"BTC": "BTC-USD", "ETH": "ETH-USD", "SOL": "SOL-USD"}
KRAKEN_PAIRS = {"BTC": "XBTUSD", "ETH": "ETHUSD", "SOL": "SOLUSD"}
KRAKEN_RESULT_KEYS = {"XXBTZUSD": "BTC", "XBTUSD": "BTC", "XETHZUSD": "ETH", "ETHUSD": "ETH", "SOLUSD": "SOL"}
BINANCE_SYMBOLS = {"BTC": "BTCUSDT", "ETH": "ETHUSDT", "SOL": "SOLUSDT"}


# --------------------------------------------------------------------------- request guard & transports
_PUBLIC_GET = {
    "api.exchange.coinbase.com": re.compile(r"/products/[A-Z0-9]+-USD/ticker"),
    "api.kraken.com": re.compile(r"/0/public/Ticker"),
    "api.binance.com": re.compile(r"/api/v3/ticker/bookTicker"),
    PYTH_HERMES_HOST: re.compile(r"/v2/updates/price/latest"),
}
_RPC_HOST = urlsplit(ETH_RPC_URL).hostname or ""
_ALLOWED_RPC_METHODS = frozenset({"eth_getBlockByNumber", "eth_call"})


def _allowed_aggregators(feeds: Sequence[OracleFeedSpec]) -> frozenset[str]:
    return frozenset(f.source_ref.lower() for f in feeds if f.feed_kind == "CHAINLINK")


def check_request(method: str, url: str, payload: Any, *, feeds: Sequence[OracleFeedSpec] = DEFAULT_FEEDS) -> None:
    """Refuse anything but a plain public read: https, allowlisted host + path, no credentials or custom port;
    JSON-RPC POSTs only `eth_getBlockByNumber` or a read-only `eth_call` of an allowlisted aggregator selector."""
    if method not in ("GET", "POST") or not isinstance(url, str) or not 0 < len(url) <= 2048:
        raise O3RecorderError("REFUSED_REQUEST", "method/url")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise O3RecorderError("REFUSED_REQUEST", "unparseable url") from None
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or parts.username or parts.password or port is not None or parts.fragment:
        raise O3RecorderError("REFUSED_REQUEST", "scheme/credentials/port")
    if method == "GET":
        pat = _PUBLIC_GET.get(host)
        if pat is None or not pat.fullmatch(parts.path) or payload is not None:
            raise O3RecorderError("REFUSED_REQUEST", "get route")
        if lpf._SECRET_WORDS.search(parts.query or ""):
            raise O3RecorderError("REFUSED_REQUEST", "secret-like query")
        return
    if host != _RPC_HOST or parts.path not in ("", "/") or parts.query or not isinstance(payload, Mapping):
        raise O3RecorderError("REFUSED_REQUEST", "rpc route")
    if set(payload) != {"jsonrpc", "id", "method", "params"} or payload.get("method") not in _ALLOWED_RPC_METHODS:
        raise O3RecorderError("REFUSED_REQUEST", "rpc method")
    params = payload.get("params")
    if not isinstance(params, list) or len(params) != 2:
        raise O3RecorderError("REFUSED_REQUEST", "rpc params")
    if payload["method"] == "eth_getBlockByNumber":
        if params != ["latest", False]:
            raise O3RecorderError("REFUSED_REQUEST", "block params")
        return
    call, block = params
    if (not isinstance(call, Mapping) or set(call) != {"to", "data"} or not isinstance(block, str)
            or not _HEX_RE.fullmatch(block)):
        raise O3RecorderError("REFUSED_REQUEST", "eth_call shape")
    if str(call["to"]).lower() not in _allowed_aggregators(feeds) or call["data"] not in (SEL_LATEST_ROUND_DATA, SEL_DECIMALS):
        raise O3RecorderError("REFUSED_REQUEST", "eth_call target")


def refusing_transport(method: str, url: str, payload: Any, timeout_s: float) -> Any:
    """Default transport: the network is off unless the caller passes `allow_network=True`."""
    raise O3RecorderError("NETWORK_DISABLED", "allow_network is False")


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401, ANN001
        raise O3RecorderError("REFUSED_REDIRECT", "redirect")


def urllib_transport(method: str, url: str, payload: Any, timeout_s: float) -> Any:
    """The only network code: one unauthenticated public GET or JSON-RPC POST, strict JSON reply.
    No auth header, cookie or key; env proxies and redirects are refused."""
    check_request(method, url, payload)
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not 0 < timeout_s <= 30:
        raise O3RecorderError("BAD_TIMEOUT", "timeout")
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    data = None
    if payload is not None:
        data = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _RefuseRedirect())
    try:
        with opener.open(req, timeout=float(timeout_s)) as resp:
            body = resp.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        if code in (401, 403):
            # The venue wants credentials now: a blocker for the owner to clear, never something to route around.
            raise O3RecorderError("AUTH_REQUIRED_BLOCKED", f"status {code}") from None
        raise O3RecorderError("HTTP_ERROR", f"status {code}") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise O3RecorderError("UNREACHABLE", "network error") from None
    if len(body) > MAX_RESPONSE_BYTES:
        raise O3RecorderError("RESPONSE_TOO_LARGE", "body")
    try:
        return lpf.decode_json(body)
    except lpf.FeedError as exc:
        raise O3RecorderError("MALFORMED_JSON", exc.reason) from None


def wall_clock_ms() -> int:
    return time.time_ns() // 1_000_000


# --------------------------------------------------------------------------- strict parsing (pure)
def _dec(value: Any, field: str, *, positive: bool = True) -> Decimal:
    if isinstance(value, (bool, float)) or not isinstance(value, (Decimal, int, str)):
        raise O3RecorderError("BAD_NUMBER", field)
    try:
        num = Decimal(value.strip()) if isinstance(value, str) else Decimal(value)
    except (InvalidOperation, ValueError):
        raise O3RecorderError("BAD_NUMBER", field) from None
    if not num.is_finite() or abs(num) > Decimal("1e18") or (positive and num <= 0):
        raise O3RecorderError("BAD_NUMBER", field)
    return num


def _hex_word_uint(word: str) -> int:
    return int(word, 16)


def _hex_word_int(word: str) -> int:
    val = int(word, 16)
    return val - (1 << 256) if val >= (1 << 255) else val


def decode_latest_round_data(result: Any) -> dict[str, int]:
    """ABI-decode `latestRoundData()` -> (roundId, answer int256, startedAt, updatedAt, answeredInRound)."""
    if not isinstance(result, str) or not _HEX_RE.fullmatch(result) or len(result) != 2 + 5 * 64:
        raise O3RecorderError("BAD_ABI", "latestRoundData length")
    words = [result[2 + i * 64: 2 + (i + 1) * 64] for i in range(5)]
    return {
        "round_id": _hex_word_uint(words[0]),
        "answer": _hex_word_int(words[1]),
        "started_at_s": _hex_word_uint(words[2]),
        "updated_at_s": _hex_word_uint(words[3]),
        "answered_in_round": _hex_word_uint(words[4]),
    }


def decode_uint8(result: Any) -> int:
    if not isinstance(result, str) or not _HEX_RE.fullmatch(result) or len(result) != 66:
        raise O3RecorderError("BAD_ABI", "decimals length")
    val = int(result, 16)
    if not 0 <= val <= 36:
        raise O3RecorderError("BAD_ABI", "decimals range")
    return val


def parse_chainlink_round(block: Any, round_result: Any, decimals_result: Any) -> dict[str, Any]:
    """Pure: block header + latestRoundData + decimals -> price and chain-clock lag (fail closed)."""
    if not isinstance(block, Mapping) or not isinstance(block.get("timestamp"), str) or not isinstance(block.get("number"), str):
        raise O3RecorderError("BAD_BLOCK", "block header")
    try:
        block_ts_s = int(block["timestamp"], 16)
        block_number = int(block["number"], 16)
    except ValueError:
        raise O3RecorderError("BAD_BLOCK", "block hex") from None
    rd = decode_latest_round_data(round_result)
    dec = decode_uint8(decimals_result)
    if rd["answer"] <= 0:
        raise O3RecorderError("NON_POSITIVE_ANSWER", "answer <= 0")
    if rd["updated_at_s"] <= 0 or rd["updated_at_s"] > block_ts_s:
        raise O3RecorderError("BAD_UPDATED_AT", "updatedAt missing or after the block")
    if rd["answered_in_round"] < rd["round_id"]:
        raise O3RecorderError("STALE_ROUND", "answeredInRound < roundId")
    with localcontext(_CTX):
        price = Decimal(rd["answer"]).scaleb(-dec)
    return {
        "oracle_price": price,
        "round_id": str(rd["round_id"]),
        "updated_at_s": rd["updated_at_s"],
        "block_number": block_number,
        "block_ts_s": block_ts_s,
        "chain_lag_s": block_ts_s - rd["updated_at_s"],
        "decimals": dec,
    }


def parse_pyth_parsed(doc: Any) -> dict[str, dict[str, Any]]:
    """Hermes `parsed[]` -> {feed id: {price, conf_bps, publish_time_s}}; a malformed feed is skipped, not guessed."""
    rows = doc.get("parsed") if isinstance(doc, Mapping) else None
    if not isinstance(rows, list):
        raise O3RecorderError("BAD_PYTH", "parsed[] missing")
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, Mapping) or not isinstance(row.get("price"), Mapping) or not isinstance(row.get("id"), str):
            continue
        fid = row["id"].lower().removeprefix("0x")
        px = row["price"]
        price, conf, expo, pt = px.get("price"), px.get("conf"), px.get("expo"), px.get("publish_time")
        if (not _PYTH_ID_RE.fullmatch(fid) or not isinstance(price, str) or not lpf._PYTH_INT.fullmatch(price)
                or not isinstance(conf, str) or not lpf._PYTH_INT.fullmatch(conf) or isinstance(expo, bool)
                or not isinstance(expo, int) or not -30 <= expo <= 30 or isinstance(pt, bool) or not isinstance(pt, int)
                or pt <= 0):
            continue
        with localcontext(_CTX):
            value = Decimal(int(price)).scaleb(expo)
            spread = Decimal(int(conf)).scaleb(expo)
            if value <= 0 or spread < 0:
                continue
            conf_bps = (spread / value * _BP).quantize(Decimal("0.0001"))
        out[fid] = {"oracle_price": value, "pyth_conf_bps": conf_bps, "publish_time_s": pt}
    return out


def parse_coinbase_ticker(doc: Any) -> tuple[Decimal, Decimal]:
    if not isinstance(doc, Mapping):
        raise O3RecorderError("BAD_CEX", "coinbase shape")
    return _bid_ask(doc.get("bid"), doc.get("ask"), "coinbase")


def parse_kraken_ticker(doc: Any) -> dict[str, tuple[Decimal, Decimal]]:
    if not isinstance(doc, Mapping) or doc.get("error") not in ([], None) or not isinstance(doc.get("result"), Mapping):
        raise O3RecorderError("BAD_CEX", "kraken shape")
    out = {}
    for key, row in doc["result"].items():
        asset = KRAKEN_RESULT_KEYS.get(key)
        if asset is None or not isinstance(row, Mapping):
            continue
        a, b = row.get("a"), row.get("b")
        if not isinstance(a, list) or not isinstance(b, list) or not a or not b:
            raise O3RecorderError("BAD_CEX", "kraken levels")
        out[asset] = _bid_ask(b[0], a[0], "kraken")
    return out


def parse_binance_book_ticker(doc: Any) -> tuple[Decimal, Decimal]:
    if not isinstance(doc, Mapping):
        raise O3RecorderError("BAD_CEX", "binance shape")
    return _bid_ask(doc.get("bidPrice"), doc.get("askPrice"), "binance")


def _bid_ask(bid: Any, ask: Any, venue: str) -> tuple[Decimal, Decimal]:
    b, a = _dec(bid, f"{venue}.bid"), _dec(ask, f"{venue}.ask")
    if b >= a:
        raise O3RecorderError("CROSSED_CEX", f"{venue} bid >= ask")
    return b, a


# --------------------------------------------------------------------------- fetch shell (injectable I/O)
def _timed(transport: TransportFn, clock: ClockFn, method: str, url: str, payload: Any, timeout_s: float) -> tuple[Any, int, int]:
    """Call the transport and return (doc, receipt_ms, round_trip_ms) on the receipt clock."""
    start = int(clock())
    doc = transport(method, url, payload, timeout_s)
    end = int(clock())
    if end < start:
        raise O3RecorderError("CLOCK_BACKWARDS", "receipt clock went backwards")
    return doc, end, end - start


def _rpc(method: str, params: list, rid: int) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}


def _rpc_result(doc: Any) -> Any:
    if not isinstance(doc, Mapping) or "error" in doc or "result" not in doc:
        raise O3RecorderError("RPC_ERROR", "json-rpc error or missing result")
    return doc["result"]


def fetch_cex_quotes(assets: Sequence[str], *, transport: TransportFn, clock: ClockFn, timeout_s: float,
                     errors: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Executable bid/ask per asset: Coinbase (USD), then Kraken (USD), then Binance spot (USDT, flagged)."""
    out: dict[str, dict[str, Any]] = {}
    for asset in assets:
        product = COINBASE_PRODUCTS.get(asset)
        if product is None:
            continue
        try:
            doc, rcpt, rtt = _timed(transport, clock, "GET", f"https://api.exchange.coinbase.com/products/{product}/ticker",
                                    None, timeout_s)
            bid, ask = parse_coinbase_ticker(doc)
            out[asset] = {"venue": "coinbase", "quote_ccy": "USD", "bid": bid, "ask": ask, "receipt_ms": rcpt, "rtt_ms": rtt}
        except O3RecorderError as exc:
            errors.append({"source": f"coinbase_{asset.lower()}", "code": exc.code})
    missing = [a for a in assets if a not in out and a in KRAKEN_PAIRS]
    if missing:
        try:
            url = "https://api.kraken.com/0/public/Ticker?pair=" + ",".join(KRAKEN_PAIRS[a] for a in missing)
            doc, rcpt, rtt = _timed(transport, clock, "GET", url, None, timeout_s)
            for asset, (bid, ask) in parse_kraken_ticker(doc).items():
                if asset in missing:
                    out[asset] = {"venue": "kraken", "quote_ccy": "USD", "bid": bid, "ask": ask, "receipt_ms": rcpt, "rtt_ms": rtt}
        except O3RecorderError as exc:
            errors.append({"source": "kraken", "code": exc.code})
    for asset in [a for a in assets if a not in out and a in BINANCE_SYMBOLS]:
        try:
            doc, rcpt, rtt = _timed(transport, clock, "GET",
                                    f"https://api.binance.com/api/v3/ticker/bookTicker?symbol={BINANCE_SYMBOLS[asset]}",
                                    None, timeout_s)
            bid, ask = parse_binance_book_ticker(doc)
            out[asset] = {"venue": "binance_spot", "quote_ccy": "USDT", "bid": bid, "ask": ask, "receipt_ms": rcpt, "rtt_ms": rtt}
        except O3RecorderError as exc:
            errors.append({"source": f"binance_{asset.lower()}", "code": exc.code})
    return out


def fetch_oracle_readings(feeds: Sequence[OracleFeedSpec], *, transport: TransportFn, clock: ClockFn, timeout_s: float,
                          errors: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """{feed_key: reading} for every feed that answered validly; failures go to `errors` (never guessed)."""
    out: dict[str, dict[str, Any]] = {}
    chainlink = [f for f in feeds if f.feed_kind == "CHAINLINK"]
    if chainlink:
        try:
            doc, _, _ = _timed(transport, clock, "POST", ETH_RPC_URL, _rpc("eth_getBlockByNumber", ["latest", False], 1), timeout_s)
            block = _rpc_result(doc)
            block_tag = block.get("number") if isinstance(block, Mapping) else None
            if not isinstance(block_tag, str) or not _HEX_RE.fullmatch(block_tag):
                raise O3RecorderError("BAD_BLOCK", "block number")
        except O3RecorderError as exc:
            errors.append({"source": "ethereum_rpc_block", "code": exc.code})
            block = None
        if block is not None:
            for f in chainlink:
                try:
                    rd_doc, rcpt, _ = _timed(transport, clock, "POST", ETH_RPC_URL,
                                             _rpc("eth_call", [{"to": f.source_ref, "data": SEL_LATEST_ROUND_DATA}, block_tag], 2),
                                             timeout_s)
                    dec_doc, _, _ = _timed(transport, clock, "POST", ETH_RPC_URL,
                                           _rpc("eth_call", [{"to": f.source_ref, "data": SEL_DECIMALS}, block_tag], 3), timeout_s)
                    reading = parse_chainlink_round(block, _rpc_result(rd_doc), _rpc_result(dec_doc))
                    reading["receipt_ms"] = rcpt
                    out[f.feed_key] = reading
                except O3RecorderError as exc:
                    errors.append({"source": f.feed_key, "code": exc.code})
    pyth = [f for f in feeds if f.feed_kind == "PYTH"]
    if pyth:
        url = (f"https://{PYTH_HERMES_HOST}/v2/updates/price/latest?" + "&".join(f"ids[]={f.source_ref}" for f in pyth)
               + "&parsed=true")
        try:
            doc, rcpt, _ = _timed(transport, clock, "GET", url, None, timeout_s)
            parsed = parse_pyth_parsed(doc)
            for f in pyth:
                if f.source_ref not in parsed:
                    errors.append({"source": f.feed_key, "code": "PYTH_FEED_MISSING"})
                    continue
                reading = dict(parsed[f.source_ref])
                reading["receipt_ms"] = rcpt
                out[f.feed_key] = reading
        except O3RecorderError as exc:
            errors.append({"source": "pyth_hermes", "code": exc.code})
    return out


# --------------------------------------------------------------------------- rows & observations (pure)
def _row_seal(row: Mapping[str, Any]) -> str:
    body = {k: v for k, v in row.items() if k != "row_sha256"}
    return hashlib.sha256(lrs.canonical_json_str(body).encode("utf-8")).hexdigest()


def build_rows(feeds: Sequence[OracleFeedSpec], readings: Mapping[str, Mapping[str, Any]],
               cex: Mapping[str, Mapping[str, Any]], *, poll_id: str,
               errors: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One sealed JSONL row per feed that has both an oracle reading and a CEX quote. Clocks stay separate."""
    rows: list[dict[str, Any]] = []
    for f in feeds:
        rd, q = readings.get(f.feed_key), cex.get(f.asset)
        if rd is None or q is None:
            if rd is not None:
                errors.append({"source": f.feed_key, "code": "NO_CEX_REFERENCE"})
            continue
        oracle_rcpt = int(rd["receipt_ms"])
        if f.feed_kind == "CHAINLINK":
            lag_ms = int(rd["chain_lag_s"]) * 1000
            clock_fields = {"lag_clock": "chain_block", "cross_clock": False, "chain_lag_s": int(rd["chain_lag_s"]),
                            "updated_at_s": int(rd["updated_at_s"]), "block_ts_s": int(rd["block_ts_s"]),
                            "block_number": int(rd["block_number"]), "round_id": rd["round_id"]}
            conf_bps = _ZERO
        else:
            publish_ms = int(rd["publish_time_s"]) * 1000
            lag_ms = oracle_rcpt - publish_ms
            if lag_ms < -MAX_CLOCK_AHEAD_MS:
                errors.append({"source": f.feed_key, "code": "FUTURE_SOURCE_CLOCK"})
                continue
            lag_ms = max(lag_ms, 0)
            clock_fields = {"lag_clock": "offchain_publish_vs_receipt", "cross_clock": True,
                            "publish_time_s": int(rd["publish_time_s"])}
            conf_bps = rd["pyth_conf_bps"]
        row: dict[str, Any] = {
            "row_schema": ROW_SCHEMA,
            "poll_id": poll_id,
            "feed_key": f.feed_key,
            "feed_kind": f.feed_kind,
            "asset": f.asset,
            "chain": f.chain,
            "consumers": list(f.consumers),
            "consumer_mapping": "declared",
            "spec_verified": f.spec_verified,
            "deviation_threshold_bps": f.deviation_threshold_bps,
            "heartbeat_s": f.heartbeat_s,
            "oracle_price": rd["oracle_price"],
            "pyth_conf_bps": conf_bps,
            "oracle_receipt_ms": oracle_rcpt,
            "lag_ms": lag_ms,
            "cex_venue": q["venue"],
            "cex_quote_ccy": q["quote_ccy"],
            "cex_bid": q["bid"],
            "cex_ask": q["ask"],
            "cex_receipt_ms": int(q["receipt_ms"]),
            "cex_rtt_ms": int(q["rtt_ms"]),
            "expected_oracle_update_ms": f.expected_oracle_update_ms,
            "latency_model": "assumed_per_feed_spec",
            **clock_fields,
        }
        row = lrs._canonicalize(row)
        row["row_sha256"] = _row_seal(row)
        rows.append(row)
    return rows


def verify_row(row: Any) -> bool:
    if not isinstance(row, Mapping) or row.get("row_schema") != ROW_SCHEMA or not isinstance(row.get("row_sha256"), str):
        return False
    try:
        return row["row_sha256"] == _row_seal(row)
    except Exception:  # noqa: BLE001 - any malformed row simply fails verification
        return False


def row_observations(row: Mapping[str, Any]) -> tuple[int, list[o3.OracleLagObservation]]:
    """(now_ms, observations): one per declared consumer. `now_ms` is the later receipt of the pair, and the oracle
    publish time is mapped onto that receipt clock through the row's own lag (chain-clock lag for Chainlink)."""
    oracle_rcpt, cex_rcpt = int(row["oracle_receipt_ms"]), int(row["cex_receipt_ms"])
    now_ms = max(oracle_rcpt, cex_rcpt)
    publish_on_receipt_clock = oracle_rcpt - int(row["lag_ms"])
    obs = []
    for proto in row["consumers"]:
        obs.append(o3.OracleLagObservation(
            observation_id=f"{row['poll_id']}:{row['feed_key']}:{proto}",
            protocol=str(proto),
            feed_kind=str(row["feed_kind"]),
            asset=str(row["asset"]),
            oracle_price=Decimal(str(row["oracle_price"])),
            oracle_publish_ts_ms=publish_on_receipt_clock,
            cex_bid=Decimal(str(row["cex_bid"])),
            cex_ask=Decimal(str(row["cex_ask"])),
            cex_ts_ms=cex_rcpt,
            deviation_threshold_bps=Decimal(str(row["deviation_threshold_bps"])),
            heartbeat_s=int(row["heartbeat_s"]),
            pyth_conf_bps=Decimal(str(row["pyth_conf_bps"])),
            our_reaction_ms=max(1, int(row["cex_rtt_ms"])),
            expected_oracle_update_ms=int(row["expected_oracle_update_ms"]),
        ))
    return now_ms, obs


def score_rows(rows: Sequence[Mapping[str, Any]], cfg: o3.O3AnalyzerConfig | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Score each row at its own receipt time with the unchanged analyzer; (scored, rejected)."""
    scored, rejected = [], []
    for row in rows:
        try:
            now_ms, obs = row_observations(row)
            for ob in obs:
                out = o3.measure_oracle_lag_observation(ob, now_ms, cfg)
                kind = CONSUMER_KINDS.get(ob.protocol, "UNKNOWN")
                out["consumer_kind"] = kind
                # The analyzer's fill (buy from / sell to the protocol AT the oracle price) exists only on venues that
                # quote trades at the oracle. On a lending market a stale oracle is a liquidation-timing signal, not
                # a fill, so its "actionable" edge is not counted as fillable.
                out["fill_model_applies"] = kind == "ORACLE_PRICED_TRADING"
                out["fillable_actionable"] = bool(out["actionable"]) and out["fill_model_applies"]
                scored.append(out)
        except (o3.O3OracleLagValidationError, KeyError, ValueError, InvalidOperation) as exc:
            rejected.append({"feed_key": str(row.get("feed_key", "?")), "poll_id": str(row.get("poll_id", "?")),
                             "reason": type(exc).__name__, "detail": str(exc)[:160]})
    return scored, rejected


def _pct(sorted_vals: Sequence[Decimal], p: int) -> str:
    return str(o3._exact_percentile(sorted_vals, Decimal(p)).quantize(Decimal("0.01")))


def summarize_history(rows: Sequence[Mapping[str, Any]], cfg: o3.O3AnalyzerConfig | None = None) -> dict[str, Any]:
    """Distribution over the recorded history: analyzer per (feed kind, protocol, asset) groups, plus per-feed
    chain-clock lag percentiles and the number of distinct oracle updates actually observed."""
    good = [r for r in rows if verify_row(r)]
    scored, rejected = score_rows(good, cfg)
    per_feed: dict[str, dict[str, Any]] = {}
    by_feed: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for r in good:
        by_feed[str(r["feed_key"])].append(r)
    for key in sorted(by_feed):
        rs = by_feed[key]
        lags = sorted(Decimal(int(r["lag_ms"])) for r in rs)
        updates = {r.get("round_id") or r.get("publish_time_s") or r.get("updated_at_s") for r in rs}
        per_feed[key] = {
            "rows": len(rs),
            "lag_clock": rs[0].get("lag_clock"),
            "cross_clock": bool(rs[0].get("cross_clock")),
            "distinct_oracle_updates_seen": len(updates),
            "lag_ms_p50": _pct(lags, 50),
            "lag_ms_p90": _pct(lags, 90),
            "lag_ms_p99": _pct(lags, 99),
            "lag_ms_max": str(lags[-1]),
            "first_receipt_ms": min(int(r["oracle_receipt_ms"]) for r in rs),
            "last_receipt_ms": max(int(r["oracle_receipt_ms"]) for r in rs),
            "cex_venues": sorted({str(r["cex_venue"]) for r in rs}),
        }
    return {
        "rows_read": len(rows),
        "rows_verified": len(good),
        "rows_failed_verification": len(rows) - len(good),
        "observations_scored": len(scored),
        "observations_rejected": len(rejected),
        "rejected_sample": rejected[:20],
        "per_feed": per_feed,
        "by_feed_protocol_asset": o3.summarize_lag_distribution(scored) if scored else {},
        "actionable_observations": sum(1 for s in scored if s["actionable"]),
        "fillable_actionable_observations": sum(1 for s in scored if s["fillable_actionable"]),
    }


def read_history(path: Path, max_rows: int = MAX_HISTORY_ROWS) -> list[dict[str, Any]]:
    """Tail of the append-only JSONL (bounded); a torn or non-JSON line is skipped and counted by verification."""
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()[-max_rows:]
    out = []
    for line in lines:
        try:
            doc = json.loads(line, parse_float=Decimal)
        except ValueError:
            continue
        if isinstance(doc, dict):
            out.append(doc)
    return out


# --------------------------------------------------------------------------- one poll (I/O shell)
def record_oracle_lag(
    *,
    allow_network: bool = False,
    transport: TransportFn | None = None,
    clock: ClockFn = wall_clock_ms,
    feeds: Sequence[OracleFeedSpec] = DEFAULT_FEEDS,
    rows_path: Path | None = DEFAULT_ROWS_PATH,
    snapshot_path: Path | None = DEFAULT_SNAPSHOT_PATH,
    status_path: Path | None = DEFAULT_STATUS_PATH,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    dry_run: bool = False,
    cfg: o3.O3AnalyzerConfig | None = None,
) -> dict[str, Any]:
    """One poll: read oracles + CEX, append rows, write the sealed snapshot (only if valid) and the status file.

    `transport` overrides the network choice (tests inject a fake). Without it the network is used only when
    `allow_network=True`; otherwise every call is refused and the poll records NETWORK_DISABLED."""
    tx = transport if transport is not None else (urllib_transport if allow_network else refusing_transport)
    errors: list[dict[str, Any]] = []
    started_ms = int(clock())
    poll_id = f"o3poll-{started_ms}"
    readings = fetch_oracle_readings(feeds, transport=tx, clock=clock, timeout_s=timeout_s, errors=errors)
    cex = fetch_cex_quotes(sorted({f.asset for f in feeds}), transport=tx, clock=clock, timeout_s=timeout_s, errors=errors)
    rows = build_rows(feeds, readings, cex, poll_id=poll_id, errors=errors)
    scored, rejected = score_rows(rows, cfg)
    recorded_at_ms = int(clock())

    bad_feeds = {r["feed_key"] for r in rejected}
    valid_rows = [r for r in rows if r["feed_key"] not in bad_feeds]
    status = "OK" if valid_rows and not rejected else ("DEGRADED" if valid_rows else "NO_VALID_OBSERVATION")
    if not valid_rows and not errors and rejected:
        errors.append({"source": "analyzer", "code": "ALL_ROWS_REJECTED"})
    snapshot: dict[str, Any] | None = None
    if valid_rows:
        # The sealed latest-poll report is the analyzer's own, over the rows it accepted at the poll's last receipt.
        now_ms = max(max(int(r["oracle_receipt_ms"]), int(r["cex_receipt_ms"])) for r in valid_rows)
        obs = []
        for r in valid_rows:
            obs.extend(row_observations(r)[1])
        report = o3.evaluate_o3_oracle_lag_snapshot(obs, now_ms, cfg=cfg, data_verdict="REAL_DATA_VERIFIED")
        history_rows = read_history(rows_path) if rows_path is not None else []
        snapshot = {
            "schema": SCHEMA,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "execution_mode": EXECUTION_MODE,
            "prohibits_price_pushing": PROHIBITS_PRICE_PUSHING,
            "poll_id": poll_id,
            "poll_started_ms": started_ms,
            "recorded_at_ms": recorded_at_ms,
            "status": status,
            "latest_poll": report,
            "latest_poll_scored": scored,
            "history": summarize_history(history_rows + valid_rows, cfg),
            "feeds": [{"feed_key": f.feed_key, "feed_kind": f.feed_kind, "asset": f.asset, "chain": f.chain,
                       "consumers": list(f.consumers), "spec_verified": f.spec_verified, "note": f.note} for f in feeds],
            "errors": errors[:200],
        }
        snapshot = lrs._canonicalize(snapshot)
        snapshot["snapshot_sha256"] = hashlib.sha256(lrs.canonical_json_str(snapshot).encode("utf-8")).hexdigest()

    action = "dry_run"
    if not dry_run:
        if rows_path is not None:
            for r in rows:
                lrs.append_jsonl_record(rows_path, r)
        if snapshot is not None and snapshot_path is not None:
            lrs.write_json_atomic(snapshot_path, snapshot)
            action = "written"
        elif snapshot_path is not None and snapshot_path.exists():
            action = "preserved_last_valid"
        else:
            action = "not_written"
        if status_path is not None:
            lrs.write_json_atomic(status_path, {
                "schema": SCHEMA + ".status", "status": status, "poll_id": poll_id, "recorded_at_ms": recorded_at_ms,
                "rows_appended": len(rows), "errors": errors[:200], "network_enabled": tx is not refusing_transport,
            })
    return {
        "status": status,
        "action": action,
        "poll_id": poll_id,
        "rows": rows,
        "rows_appended": 0 if dry_run else len(rows),
        "scored": scored,
        "rejected": rejected,
        "errors": errors,
        "snapshot": snapshot,
    }


def verify_snapshot(snapshot: Any) -> bool:
    if not isinstance(snapshot, Mapping) or snapshot.get("schema") != SCHEMA:
        return False
    if snapshot.get("paper_shadow_only") is not True or snapshot.get("live_order_capable") is not False:
        return False
    stored = snapshot.get("snapshot_sha256")
    body = {k: v for k, v in snapshot.items() if k != "snapshot_sha256"}
    try:
        expected = hashlib.sha256(lrs.canonical_json_str(body).encode("utf-8")).hexdigest()
    except Exception:  # noqa: BLE001
        return False
    return isinstance(stored, str) and stored == expected


# --------------------------------------------------------------------------- offline fixture
FIXTURE_NOW_MS = 1_796_380_800_000  # 2026-12-04T12:00:00Z


def _word(v: int) -> str:
    return format(v % (1 << 256), "064x")


def build_fixture_transport(now_ms: int = FIXTURE_NOW_MS, *, eth_answer: int = 3_000_00000000,
                            chain_lag_s: int = 1_800, pyth_lag_s: int = 1) -> TransportFn:
    """Deterministic fake public endpoints (shapes as the venues document them) for tests and `--fixture`."""
    block_ts = now_ms // 1000

    def transport(method: str, url: str, payload: Any, timeout_s: float) -> Any:
        check_request(method, url, payload)
        if method == "POST":
            m = payload["method"]
            if m == "eth_getBlockByNumber":
                return {"jsonrpc": "2.0", "id": payload["id"], "result": {"number": hex(21_000_000), "timestamp": hex(block_ts)}}
            to, data = payload["params"][0]["to"].lower(), payload["params"][0]["data"]
            if data == SEL_DECIMALS:
                return {"jsonrpc": "2.0", "id": payload["id"], "result": "0x" + _word(8)}
            answer = eth_answer if to == DEFAULT_FEEDS[0].source_ref.lower() else 95_000_00000000
            res = "0x" + _word(110) + _word(answer) + _word(block_ts - chain_lag_s) + _word(block_ts - chain_lag_s) + _word(110)
            return {"jsonrpc": "2.0", "id": payload["id"], "result": res}
        host = urlsplit(url).hostname
        if host == PYTH_HERMES_HOST:
            prices = {"BTC": ("9500100000000", "2500000000"), "ETH": ("300250000000", "150000000"), "SOL": ("18000000000", "9000000")}
            parsed = []
            for asset, (px, conf) in prices.items():
                parsed.append({"id": lpf.PYTH_FEED_IDS[asset], "price": {"price": px, "conf": conf, "expo": -8,
                                                                         "publish_time": block_ts - pyth_lag_s}})
            return {"parsed": parsed}
        if host == "api.exchange.coinbase.com":
            product = urlsplit(url).path.split("/")[2]
            book = {"BTC-USD": ("95010.00", "95011.00"), "ETH-USD": ("3020.10", "3020.30"), "SOL-USD": ("180.01", "180.03")}
            bid, ask = book[product]
            return {"bid": bid, "ask": ask, "price": bid, "time": "2026-12-04T11:59:59Z"}
        raise O3RecorderError("UNREACHABLE", "fixture has no such endpoint")

    return transport


def _fixture_clock(now_ms: int = FIXTURE_NOW_MS) -> ClockFn:
    state = {"t": now_ms}

    def clock() -> int:
        state["t"] += 7
        return state["t"]

    return clock


# --------------------------------------------------------------------------- CLI
def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="O3 oracle-lag recorder (public, read-only, shadow)")
    ap.add_argument("--fixture", action="store_true", help="offline deterministic fixture endpoints")
    ap.add_argument("--allow-network", action="store_true", help="enable public reads (off by default)")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--samples", type=int, default=1)
    ap.add_argument("--interval-s", type=float, default=10.0)
    ap.add_argument("--rows", type=Path, default=DEFAULT_ROWS_PATH)
    ap.add_argument("--snapshot", type=Path, default=DEFAULT_SNAPSHOT_PATH)
    ap.add_argument("--status", type=Path, default=DEFAULT_STATUS_PATH)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    samples = 1 if args.once else max(1, min(int(args.samples), 10_000))
    transport = build_fixture_transport() if args.fixture else None
    clock = _fixture_clock() if args.fixture else wall_clock_ms
    last: dict[str, Any] = {}
    for i in range(samples):
        last = record_oracle_lag(allow_network=args.allow_network, transport=transport, clock=clock,
                                 rows_path=args.rows, snapshot_path=args.snapshot, status_path=args.status,
                                 dry_run=args.dry_run)
        print(json.dumps({"poll": i + 1, "status": last["status"], "action": last["action"],
                          "rows": last["rows_appended"], "errors": last["errors"][:10]}, sort_keys=True))
        if i + 1 < samples and not args.fixture:
            time.sleep(max(1.0, float(args.interval_s)))
    return 0 if last.get("status") in ("OK", "DEGRADED") else 1


if __name__ == "__main__":
    raise SystemExit(main())
