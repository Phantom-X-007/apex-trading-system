"""Binance spot REST client for the pair executor: signed requests, exchangeInfo filters, rate-limit headers, and an order model that
never resends. Standard library plus `requests` (pinned in requirements.lock) and, for Ed25519 keys, `cryptography`; no trading SDK.

Rules this file relies on (binance-spot-api-docs, read 2026-11-26: rest-api.md, errors.md, filters.md, user-data-stream.md, CHANGELOG):
  - newClientOrderId is "a unique id among open orders"; an id whose order FILLED may be accepted again. So an IOC is never resent under
    its id: an order whose answer was lost is looked up by origClientOrderId first.
  - A signed request is accepted only while serverTime - timestamp <= recvWindow (default 5000, max 60000), checked again before the
    matching engine. So once Binance's own clock (GET /api/v3/time) is past timestamp + recvWindow + SETTLE_MS and the lookup answers
    -2013 NO_SUCH_ORDER, the order can never execute: UNSENT. Before that, UNKNOWN.
  - HTTP 5XX and -1007: "execution status is UNKNOWN and could have been a success". 429/418 carry Retry-After (seconds).
  - Signature payload = the query string (we send no body). HMAC-SHA256 as hex; Ed25519 as base64. Payloads are percent-encoded
    before signing (enforced since 2026-01).
  - Headers X-MBX-USED-WEIGHT-<n><unit> on every answer, X-MBX-ORDER-COUNT-<n><unit> on accepted orders.
  - The REST listenKey endpoints were removed on 2026-02-20; the user-data stream is the WS API userDataStream.subscribe.signature.
  - WS API v3 order.place takes the same parameters, filters, recvWindow rule and error codes as POST /api/v3/order, plus apiKey and a
    signature over every other parameter sorted by name; its answer is {"id", "status", "result" | "error", "rateLimits"} and it counts
    against the same request-weight and order-count limits (web-socket-api.md).

Order path (send). With a warm WS API connection (enable_ws_orders, kept open by warm() outside any clip) the IOC goes as order.place
and its answer comes back on the same socket: no TLS or HTTP set-up inside the naked-leg window. Fallback to REST POST /api/v3/order
only when the WS request CERTAINLY never left this process (not connected, a parameter that is not plain text). Once a WS request may
have left (send error, closed socket, no answer in time) the outcome is UNKNOWN and the client id is looked up by origClientOrderId
before anything else; it is never resent on either path (an IOC id whose order FILLED may be accepted again: a double fill).

Keys: the API key and secret are held in memory by this object only. Nothing here logs, repr()s or raises with a key, a secret, a
signature or the signed query string.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import queue
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from . import engine as E
from . import gate

SETTLE_MS = 1000                   # past timestamp + recvWindow, on Binance's clock, before a missing order is called never-executable
TERMINAL = frozenset({"FILLED", "CANCELED", "EXPIRED", "REJECTED", "EXPIRED_IN_MATCH"})
# Refused before execution (errors.md): -1013 "didn't reach the Matching Engine"; -11xx parameter errors; -1021 outside recvWindow;
# -1022 bad signature; -2010 NEW_ORDER_REJECTED (balance, duplicate id, filters); -2014/-2015 key problems.
REFUSED_CODES = frozenset({-1013, -1021, -1022, -2010, -2014, -2015} | set(range(-1199, -1099)))
KEY_CODES = frozenset({-2014, -2015, -1022})
UNKNOWN_CODES = frozenset({-1007, -1003, -1015, -1006, -1008})
WS_TIMEOUT_S = 5.0                 # an IOC answers in milliseconds; past this the order is looked up, never resent
_PLAIN = re.compile(r"^[A-Za-z0-9._-]*$")     # identical before and after percent-encoding: one signature payload, whichever rule applies
_WS_LIMITS = {("REQUEST_WEIGHT", "MINUTE", 1): "weight_1m", ("ORDERS", "SECOND", 10): "orders_10s", ("ORDERS", "DAY", 1): "orders_1d"}


class BinanceError(Exception):
    def __init__(self, http: int, code: Optional[int], msg: str):
        super().__init__(f"binance http {http} code {code}: {msg[:200]}")
        self.http, self.code, self.msg = http, code, msg


class TransportError(Exception):
    """No answer: the connection was refused, reset or timed out. Whether the request reached Binance is not known."""


Transport = Callable[[str, str, Mapping[str, str], float], Tuple[int, Mapping[str, str], bytes]]


def requests_transport(session=None) -> Transport:
    """requests with the environment ignored (no proxy, no netrc): ARCHITECTURE section 9."""
    import requests
    s = session or requests.Session()
    s.trust_env = False
    s.proxies = {}

    def call(method: str, url: str, headers: Mapping[str, str], timeout_s: float):
        try:
            r = s.request(method, url, headers=dict(headers), timeout=timeout_s, allow_redirects=False)
        except requests.RequestException as e:
            raise TransportError(type(e).__name__) from None
        return r.status_code, {k.lower(): v for k, v in r.headers.items()}, r.content
    return call


class HmacSigner:
    kind = "hmac"

    def __init__(self, secret: str):
        if not secret:
            raise ValueError("empty HMAC secret")
        self.__secret = secret.encode("utf-8")

    def sign(self, payload: str) -> str:
        return hmac.new(self.__secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()

    def __repr__(self) -> str:
        return "HmacSigner(<redacted>)"


class Ed25519Signer:
    kind = "ed25519"

    def __init__(self, private_key_pem: bytes):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import load_pem_private_key
        key = load_pem_private_key(private_key_pem, password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError("the key file is not an Ed25519 private key")
        self.__key = key

    @classmethod
    def from_file(cls, path: str) -> "Ed25519Signer":
        with open(path, "rb") as f:
            return cls(f.read())

    def sign(self, payload: str) -> str:
        return base64.b64encode(self.__key.sign(payload.encode("utf-8"))).decode("ascii")

    def __repr__(self) -> str:
        return "Ed25519Signer(<redacted>)"


def encode_params(params: Sequence[Tuple[str, Any]]) -> str:
    """The exact query string sent and signed: every value percent-encoded (Binance enforces encoding before signing since 2026-01)."""
    return urllib.parse.urlencode([(k, str(v)) for k, v in params], quote_via=urllib.parse.quote, safe="")


def fmt(d: Decimal) -> str:
    """A Decimal as Binance takes it: plain digits, no exponent."""
    t = format(d.normalize(), "f")
    return "0" if t in ("-0", "") else t


class RateTracker:
    """Binance's own counters, read from each answer's headers. Openings stop at OPEN_SHARE of a limit, reductions at REDUCE_SHARE; a
    429 or 418 stops everything until its Retry-After."""
    OPEN_SHARE, REDUCE_SHARE = Decimal("0.80"), Decimal("0.95")

    def __init__(self):
        self.limits: Dict[str, int] = {"weight_1m": 6000, "orders_10s": 100, "orders_1d": 200000}
        self.used: Dict[str, Tuple[int, int]] = {}         # counter -> (value, the server-time window it belongs to)
        self.blocked_until_ms = 0
        self.banned = False

    def set_limits(self, rate_limits: Sequence[Mapping[str, Any]]) -> None:
        for r in rate_limits or ():
            n, unit, lim = int(r.get("intervalNum", 0)), str(r.get("interval", "")), int(r.get("limit", 0))
            if r.get("rateLimitType") == "REQUEST_WEIGHT" and unit == "MINUTE" and n == 1:
                self.limits["weight_1m"] = lim
            elif r.get("rateLimitType") == "ORDERS" and unit == "SECOND" and n == 10:
                self.limits["orders_10s"] = lim
            elif r.get("rateLimitType") == "ORDERS" and unit == "DAY" and n == 1:
                self.limits["orders_1d"] = lim

    @staticmethod
    def _window(name: str, server_ms: int) -> int:
        span = {"weight_1m": 60_000, "orders_10s": 10_000, "orders_1d": 86_400_000}[name]
        return server_ms // span

    def update(self, headers: Mapping[str, str], status: int, server_ms: int) -> None:
        h = {k.lower(): v for k, v in headers.items()}
        for name, key in (("weight_1m", "x-mbx-used-weight-1m"), ("orders_10s", "x-mbx-order-count-10s"),
                          ("orders_1d", "x-mbx-order-count-1d")):
            if key in h:
                try:
                    self.used[name] = (int(h[key]), self._window(name, server_ms))
                except ValueError:
                    pass
        if status in (429, 418):
            try:
                wait_s = max(1, int(h.get("retry-after", "60")))
            except ValueError:
                wait_s = 60
            self.blocked_until_ms = max(self.blocked_until_ms, server_ms + wait_s * 1000)
            self.banned = self.banned or status == 418

    def update_ws(self, rate_limits: Any, status: Any, server_ms: int, retry_after_ms: Any = None) -> None:
        """The WS API's own counters ({"rateLimitType", "interval", "intervalNum", "limit", "count"}) and its 429/418 retryAfter (ms)."""
        for r in rate_limits if isinstance(rate_limits, list) else ():
            if not isinstance(r, Mapping):
                continue
            name = _WS_LIMITS.get((r.get("rateLimitType"), r.get("interval"), r.get("intervalNum")))
            cnt, lim = r.get("count"), r.get("limit")
            if name is None or isinstance(cnt, bool) or not isinstance(cnt, int):
                continue
            self.used[name] = (cnt, self._window(name, server_ms))
            if isinstance(lim, int) and not isinstance(lim, bool) and lim > 0:
                self.limits[name] = lim
        if status in (429, 418):
            ok = isinstance(retry_after_ms, int) and not isinstance(retry_after_ms, bool) and retry_after_ms > server_ms
            self.blocked_until_ms = max(self.blocked_until_ms, retry_after_ms if ok else server_ms + 60_000)
            self.banned = self.banned or status == 418

    def allows(self, weight: int, order: bool, reduce: bool, server_ms: int) -> Optional[str]:
        if server_ms < self.blocked_until_ms:
            return f"rate limited until {self.blocked_until_ms}"
        if reduce:
            return None
        checks = [("weight_1m", weight)] + ([("orders_10s", 1), ("orders_1d", 1)] if order else [])
        for name, add in checks:
            val, win = self.used.get(name, (0, -1))
            if win != self._window(name, server_ms):
                val = 0
            if Decimal(val + add) > self.OPEN_SHARE * self.limits[name]:
                return f"{name} at {val}/{self.limits[name]}"
        return None


@dataclass(frozen=True)
class SymbolInfo:
    symbol: str
    base: str
    quote: str
    status: str
    rules: E.Rules


def parse_symbol(s: Mapping[str, Any]) -> SymbolInfo:
    f = {x["filterType"]: x for x in s["filters"]}
    lot, pf = f["LOT_SIZE"], f["PRICE_FILTER"]
    notional = f.get("NOTIONAL") or f.get("MIN_NOTIONAL") or {}
    step, tick = E.D(lot["stepSize"]), E.D(pf["tickSize"])
    if step <= 0 or tick <= 0:
        raise E.DataError(f"{s.get('symbol')}: zero step or tick")
    maxq = E.D(lot["maxQty"]) if E.D(lot.get("maxQty", "0")) > 0 else None
    rules = E.Rules(step=step, min_qty=E.D(lot["minQty"]), min_notional=E.D(notional.get("minNotional", "0")), tick=tick, max_qty=maxq)
    return SymbolInfo(str(s["symbol"]), str(s["baseAsset"]), str(s["quoteAsset"]), str(s["status"]), rules)


class BinanceSpot:
    """One Binance spot account through REST. Testnet unless the production gate is open (gate.bn_rest_allowed)."""
    venue = E.BN

    def __init__(self, base_url: str = gate.BN_TESTNET_REST, api_key: str = "", signer=None, transport: Optional[Transport] = None,
                 wall_ms: Callable[[], int] = lambda: int(time.time() * 1000),
                 mono_ms: Callable[[], int] = lambda: int(time.monotonic() * 1000),
                 recv_window_ms: int = 5000, timeout_s: float = 10.0):
        if not gate.bn_rest_allowed(base_url):
            raise gate.GateRefused(f"Binance base URL not allowed in this build: {base_url!r}")
        if not 1000 <= int(recv_window_ms) <= 60000:
            raise ValueError("recv_window_ms must be 1000..60000")
        self.base = base_url
        self.__api_key = api_key or ""
        self.__signer = signer
        self.transport = transport or requests_transport()
        self.wall_ms, self.mono_ms = wall_ms, mono_ms
        self.recv_window_ms = int(recv_window_ms)
        self.timeout_s = float(timeout_s)
        self.offset_ms = 0                         # serverTime - local wall, measured by sync_time
        self.offset_rtt_ms: Optional[int] = None
        self.rate = RateTracker()
        self.symbols: Dict[str, SymbolInfo] = {}
        self.key_trouble = False
        self.need_resync = False
        self.ws_api: Optional["BinanceWsApi"] = None
        self.ws_counts: Dict[str, int] = {"ws_sent": 0, "ws_fallback_rest": 0, "ws_unknown": 0}

    def __repr__(self) -> str:
        return f"BinanceSpot({self.base!r}, key=<redacted>)"

    # -- the WS API order path
    def enable_ws_orders(self, ws_url: str, connect: Optional[Callable] = None, timeout_s: float = WS_TIMEOUT_S) -> "BinanceWsApi":
        """Send IOCs as WS API order.place from now on (REST stays the fallback). The URL passes the gate; the key stays here."""
        self.ws_api = BinanceWsApi(ws_url, connect=connect, mono_ms=self.mono_ms, timeout_s=timeout_s)
        return self.ws_api

    def warm(self) -> bool:
        """Open (or re-open, after its backoff) the WS API connection. Called once a pass, before any clip: never inside one."""
        return self.ws_api.ensure_open() if self.ws_api is not None else False

    def close_ws(self) -> None:
        if self.ws_api is not None:
            self.ws_api.close()

    def ws_status(self) -> Optional[Dict[str, Any]]:
        if self.ws_api is None:
            return None
        return {"ready": self.ws_api.ready(), "last_error": self.ws_api.last_error, **self.ws_counts}

    # -- transport
    def _request(self, method: str, path: str, params: Sequence[Tuple[str, Any]] = (), signed: bool = False, weight: int = 1,
                 order: bool = False, reduce: bool = True) -> Any:
        """One request. Raises BinanceError (an answer with an error), TransportError (no answer) or RateLimited (not sent)."""
        why = self.rate.allows(weight, order, reduce, self.server_now_ms())
        if why:
            raise RateLimited(why)
        params = list(params)
        headers = {"Accept": "application/json", "User-Agent": "APEX-PairExec/1.0"}
        if signed:
            if not self.__api_key or self.__signer is None:
                raise gate.GateRefused("signed Binance request without a key")
            params += [("recvWindow", self.recv_window_ms), ("timestamp", self._ts_param(params))]
            q = encode_params([p for p in params if p[0] != "__ts"])
            q = q + "&signature=" + urllib.parse.quote(self.__signer.sign(q), safe="")
            headers["X-MBX-APIKEY"] = self.__api_key
        else:
            q = encode_params(params)
        url = self.base + path + ("?" + q if q else "")
        status, hdrs, body = self.transport(method, url, headers, self.timeout_s)
        self.rate.update(hdrs, status, self.server_now_ms())
        try:
            data = json.loads(body.decode("utf-8")) if body else None
        except (UnicodeDecodeError, ValueError):
            data = None
        if status == 200:
            if data is None:
                raise BinanceError(status, None, "answer is not JSON")
            return data
        code = data.get("code") if isinstance(data, dict) else None
        msg = str(data.get("msg") if isinstance(data, dict) else body[:200])
        if code in KEY_CODES:
            self.key_trouble = True
        raise BinanceError(status, code if isinstance(code, int) else None, msg)

    def _ts_param(self, params: List[Tuple[str, Any]]) -> int:
        for k, v in params:
            if k == "__ts":
                return int(v)
        return self.stamp()

    # -- time
    def sync_time(self) -> int:
        t0 = self.wall_ms()
        data = self._request("GET", "/api/v3/time", weight=1)
        t1 = self.wall_ms()
        server = int(data["serverTime"])
        self.offset_ms = server - (t0 + t1) // 2
        self.offset_rtt_ms = t1 - t0
        return self.offset_ms

    def stamp(self) -> int:
        """The request timestamp: local wall time corrected by the measured offset to Binance's clock."""
        return self.wall_ms() + self.offset_ms

    def server_now_ms(self) -> int:
        return self.wall_ms() + self.offset_ms

    def server_time(self) -> int:
        return int(self._request("GET", "/api/v3/time", weight=1)["serverTime"])

    # -- public data
    def load_symbols(self, symbols: Sequence[str]) -> Dict[str, SymbolInfo]:
        data = self._request("GET", "/api/v3/exchangeInfo", [("symbols", json.dumps(sorted(set(symbols)), separators=(",", ":")))],
                             weight=20)
        self.rate.set_limits(data.get("rateLimits") or ())
        out = {}
        for s in data["symbols"]:
            info = parse_symbol(s)
            out[info.symbol] = info
        self.symbols.update(out)
        return out

    def rules(self, coin: str, symbol: str) -> E.Rules:
        info = self.symbols.get(symbol)
        if info is None:
            info = self.load_symbols([symbol])[symbol]
        if info.status != "TRADING":
            raise E.DataError(f"{symbol} is {info.status}")
        return info.rules

    def book(self, coin: str, symbol: str, limit: int = 20) -> E.Book:
        raw = self._request("GET", "/api/v3/depth", [("symbol", symbol), ("limit", limit)], weight=5)
        if not isinstance(raw, dict):
            raise E.DataError(f"depth {symbol}: unexpected shape")
        return E.make_book(raw.get("bids") or [], raw.get("asks") or [], self.mono_ms())

    # -- account
    def account(self) -> Dict[str, Any]:
        return self._request("GET", "/api/v3/account", [("omitZeroBalances", "true")], signed=True, weight=20)

    def balances(self) -> Tuple[Dict[str, Decimal], Dict[str, Decimal]]:
        """(free, free + locked) per asset. An answer without a balances list is unread (DataError), never "holds 0" (#663 review
        P1-1). An asset absent from a present list holds 0: account() asks omitZeroBalances=true, which leaves zero balances out."""
        acct = self.account()
        rows = acct.get("balances") if isinstance(acct, dict) else None
        if not isinstance(rows, list):
            raise E.DataError("account: no balances list (an incomplete answer is unread, never zero)")
        free, total = {}, {}
        for b in rows:
            f, l = E.D(b["free"]), E.D(b["locked"])
            free[str(b["asset"])], total[str(b["asset"])] = f, f + l
        return free, total

    def open_orders(self, symbol: str) -> List[Dict[str, Any]]:
        return list(self._request("GET", "/api/v3/openOrders", [("symbol", symbol)], signed=True, weight=6))

    def api_restrictions(self) -> Dict[str, Any]:
        """Production only (the testnet has no /sapi): the key's own rights. The start refuses a key that can withdraw."""
        return self._request("GET", "/sapi/v1/account/apiRestrictions", signed=True, weight=1)

    def check_key_rights(self) -> None:
        r = self.api_restrictions()
        if r.get("enableWithdrawals") is not False:
            raise gate.GateRefused("the Binance key can withdraw (enableWithdrawals is not false): use a trade-only key")
        if r.get("ipRestrict") is not True:
            raise gate.GateRefused("the Binance key is not IP-restricted: bind it to the server's addresses")
        if r.get("enableSpotAndMarginTrading") is not True:
            raise gate.GateRefused("the Binance key cannot trade spot")

    # -- orders
    def send(self, it: E.Intent) -> E.Outcome:
        """One IOC limit order under the intent's client id and timestamp (it.ts_ms, journaled before this call): over the warm WS API
        when it is up, else REST. Never both for one id unless the WS request certainly never left (see the module docstring)."""
        if it.venue != E.BN or it.limit_px is None or it.qty <= 0 or not it.ts_ms:
            return E.Outcome(E.UNSENT, reason="malformed Binance intent")
        out = self._send_ws(it)
        if out is not None:
            return out
        return self._send_rest(it)

    def _send_ws(self, it: E.Intent) -> Optional[E.Outcome]:
        """The order.place fast path. None: nothing left this process over WS, so the REST path may send this id."""
        ws = self.ws_api
        if ws is None or not ws.ready():
            return None
        if not self.__api_key or self.__signer is None:
            raise gate.GateRefused("signed Binance request without a key")
        reduce = it.role != E.LEAD or it.kind == E.CLOSE or it.reduce_only
        why = self.rate.allows(1, True, reduce, self.server_now_ms())
        if why:
            return E.Outcome(E.UNSENT, reason=f"not sent: rate limited ({why})", via="local")
        params: Dict[str, Any] = {"symbol": it.symbol, "side": it.side, "type": "LIMIT", "timeInForce": "IOC", "quantity": fmt(it.qty),
                                  "price": fmt(it.limit_px), "newClientOrderId": it.cloid, "newOrderRespType": "FULL",
                                  "recvWindow": self.recv_window_ms, "timestamp": int(it.ts_ms), "apiKey": self.__api_key}
        if not all(_PLAIN.fullmatch(str(v)) for v in params.values()):
            self.ws_counts["ws_fallback_rest"] += 1
            return None
        params["signature"] = self.__signer.sign(ws_signature_payload(params))
        try:
            msg = ws.request("order.place", params, it.cloid)
        except WsNotSent:
            self.ws_counts["ws_fallback_rest"] += 1
            return None
        except WsNoAnswer as e:
            self.ws_counts["ws_unknown"] += 1
            return E.Outcome(E.UNKNOWN, reason=f"ws: {e}: look up before anything else", via="ws")
        except Exception as e:                                 # anything after the attempt began: it may have left, so look it up
            self.ws_counts["ws_unknown"] += 1
            return E.Outcome(E.UNKNOWN, reason=f"ws: {type(e).__name__}: look up before anything else", via="ws")
        self.ws_counts["ws_sent"] += 1
        status = msg.get("status")
        err = msg.get("error") if isinstance(msg.get("error"), Mapping) else {}
        data = err.get("data") if isinstance(err.get("data"), Mapping) else {}
        self.rate.update_ws(msg.get("rateLimits"), status, self.server_now_ms(), data.get("retryAfter"))
        if status == 200 and isinstance(msg.get("result"), Mapping):
            res = msg["result"]
            return self._from_order(it, res, fills=res.get("fills"), via="ws")
        code = err.get("code") if isinstance(err.get("code"), int) and not isinstance(err.get("code"), bool) else None
        text = str(err.get("msg") or "")[:160]
        if code in KEY_CODES:
            self.key_trouble = True
        if code == -1021:
            self.need_resync = True
        if isinstance(status, int) and not isinstance(status, bool) and status < 500 and code in REFUSED_CODES:
            return E.Outcome(E.DONE, status="REJECTED", reason=f"refused {code}: {text}", via="ws")
        return E.Outcome(E.UNKNOWN, reason=f"ws status {status} code {code}: look up", via="ws")

    def _send_rest(self, it: E.Intent) -> E.Outcome:
        params = [("symbol", it.symbol), ("side", it.side), ("type", "LIMIT"), ("timeInForce", "IOC"), ("quantity", fmt(it.qty)),
                  ("price", fmt(it.limit_px)), ("newClientOrderId", it.cloid), ("newOrderRespType", "FULL"), ("__ts", it.ts_ms)]
        reduce = it.role != E.LEAD or it.kind == E.CLOSE or it.reduce_only
        try:
            ans = self._request("POST", "/api/v3/order", params, signed=True, weight=1, order=True, reduce=reduce)
        except RateLimited as e:
            return E.Outcome(E.UNSENT, reason=f"not sent: {e}", via="local")
        except TransportError as e:
            return E.Outcome(E.UNKNOWN, reason=f"no answer ({e}): look up before anything else", via="transport")
        except BinanceError as e:
            if e.code == -1021:
                self.need_resync = True                    # outside recvWindow: refused, and the clock offset is re-measured
            if e.http < 500 and e.code in REFUSED_CODES:
                return E.Outcome(E.DONE, status="REJECTED", reason=f"refused {e.code}: {e.msg[:160]}", via="answer")
            return E.Outcome(E.UNKNOWN, reason=f"http {e.http} code {e.code}: look up", via="answer")
        return self._from_order(it, ans, fills=ans.get("fills"))

    def lookup(self, it: E.Intent) -> E.Outcome:
        """What Binance knows of the intent's client id. Never sends an order."""
        try:
            ans = self._request("GET", "/api/v3/order", [("symbol", it.symbol), ("origClientOrderId", it.cloid)], signed=True, weight=4)
        except (TransportError, RateLimited) as e:
            return E.Outcome(E.UNKNOWN, reason=f"lookup failed ({type(e).__name__})", via="lookup")
        except BinanceError as e:
            if e.code in (-2013, -2026):
                try:
                    srv = self.server_time()
                except (TransportError, RateLimited, BinanceError, KeyError, ValueError):
                    return E.Outcome(E.UNKNOWN, reason="not found; Binance's clock unread", via="lookup")
                if it.ts_ms and srv >= it.ts_ms + self.recv_window_ms + SETTLE_MS:
                    return E.Outcome(E.UNSENT, reason=f"not found {e.code} and past timestamp + recvWindow on Binance's clock",
                                     via="expired")
                return E.Outcome(E.UNKNOWN, reason="not found yet; it may still arrive inside recvWindow", via="lookup")
            return E.Outcome(E.UNKNOWN, reason=f"lookup http {e.http} code {e.code}", via="lookup")
        fills = None
        if str(ans.get("clientOrderId")) != it.cloid or str(ans.get("symbol")) != it.symbol:
            return E.Outcome(E.UNKNOWN, reason="answer is for another order", via="lookup")
        if E.D(ans.get("executedQty", "0")) > 0:
            try:
                fills = self._request("GET", "/api/v3/myTrades", [("symbol", it.symbol), ("orderId", ans["orderId"])], signed=True,
                                      weight=5)
            except (TransportError, RateLimited, BinanceError) as e:
                return E.Outcome(E.UNKNOWN, reason=f"order found, its trades unread ({type(e).__name__})", via="lookup")
        return self._from_order(it, ans, fills=fills, via="lookup")

    def _from_order(self, it: E.Intent, ans: Mapping[str, Any], fills: Optional[Sequence[Mapping[str, Any]]], via: str = "answer") -> E.Outcome:
        if str(ans.get("clientOrderId", it.cloid)) != it.cloid or str(ans.get("symbol", it.symbol)) != it.symbol:
            return E.Outcome(E.UNKNOWN, reason="answer is for another order", via=via)
        status = str(ans.get("status", ""))
        if status not in TERMINAL:
            return E.Outcome(E.UNKNOWN, status=status, reason=f"order {status}: not final yet", via=via)
        filled = E.D(ans.get("executedQty", "0"))
        quote = E.D(ans.get("cummulativeQuoteQty", "0"))
        base = self.symbols.get(it.symbol).base if it.symbol in self.symbols else it.coin
        fee_q, fee_base, other = Decimal(0), Decimal(0), {}
        got = Decimal(0)
        for f in fills or ():
            amt, ccy = E.D(f.get("commission", "0")), str(f.get("commissionAsset", ""))
            got += E.D(f.get("qty", "0"))
            if ccy == base:
                fee_base += amt
            elif ccy == "USDT":
                fee_q += amt
            elif amt:
                other[ccy] = other.get(ccy, Decimal(0)) + amt
        if filled > 0 and fills is not None and got != filled:
            return E.Outcome(E.UNKNOWN, status=status, reason=f"trades sum to {got}, order says {filled}", via=via)
        delta = (filled if it.side == E.BUY else -filled) - fee_base
        avg = (quote / filled) if filled > 0 else None
        fee_ccy, fee = ("USDT", fee_q) if fee_q or not other else next(iter(sorted(other.items())))
        return E.Outcome(E.DONE, filled=filled, avg_px=avg, base_delta=delta, fee=fee, fee_ccy=fee_ccy, status=status, via=via,
                         reason=f"commission in {base}: {fee_base}" if fee_base else "", venue_order_id=str(ans.get("orderId")))

    # -- executor protocol
    def healthy(self) -> bool:
        return not self.key_trouble and not self.rate.banned and self.server_now_ms() >= self.rate.blocked_until_ms


class RateLimited(Exception):
    """Not sent: Binance's own counters (or a Retry-After) say this request would pass the limit."""


# ------------------------------------------------------------------------------------------------ WS API v3 (order.place)
class WsNotSent(Exception):
    """Certain: no byte of this request left the process (no open connection). The REST path may send the same id."""


class WsNoAnswer(Exception):
    """The request may have reached Binance (a send error, a closed socket or no answer in time): look the id up, never resend it."""


class BinanceWsApi:
    """One WS API v3 connection carrying order.place for the executor's thread: a synchronous request and its answer, one at a time (the
    executor sends one order at a time). It holds no key; BinanceSpot signs every request. Opened by ensure_open() between clips, with a
    backoff after failures, and dropped on any doubt (send error, timeout, close), so the next order goes by REST until it is warm again.
    The websockets client answers Binance's pings on its own thread while the connection idles."""

    def __init__(self, ws_url: str, connect: Optional[Callable] = None, mono_ms: Callable[[], int] = lambda: int(time.monotonic() * 1000),
                 timeout_s: float = WS_TIMEOUT_S, backoff_ms: Sequence[int] = (1000, 2000, 5000, 10000, 30000)):
        if not gate.bn_ws_allowed(ws_url):
            raise gate.GateRefused(f"Binance WS URL not allowed in this build: {ws_url!r}")
        if not 0 < float(timeout_s) <= 30:
            raise ValueError("timeout_s must be in (0, 30]")
        self.url, self.connect, self.mono_ms = ws_url, connect, mono_ms
        self.timeout_ms = int(float(timeout_s) * 1000)
        self.backoff_ms = tuple(int(b) for b in backoff_ms)
        self.ws = None
        self.fails = 0
        self.next_try_ms = -10**15
        self.last_error = ""
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return f"BinanceWsApi({self.url!r}, ready={self.ready()})"

    def ready(self) -> bool:
        return self.ws is not None

    def _open(self):
        if self.connect is not None:
            return self.connect(self.url)
        from websockets.sync.client import connect
        kw: Dict[str, Any] = {"open_timeout": 5, "close_timeout": 1}
        if "proxy" in connect.__code__.co_varnames:
            kw["proxy"] = None                                   # never through a proxy (ARCHITECTURE section 9)
        return connect(self.url, **kw)

    def ensure_open(self) -> bool:
        with self._lock:
            if self.ws is not None:
                return True
            now = int(self.mono_ms())
            if now < self.next_try_ms:
                return False
            try:
                self.ws = self._open()
                self.fails = 0
                return True
            except Exception as e:                               # unreachable now: REST carries the orders; try again after the backoff
                self.ws = None
                self.last_error = f"connect: {type(e).__name__}"
                self.next_try_ms = now + self.backoff_ms[min(self.fails, len(self.backoff_ms) - 1)]
                self.fails += 1
                return False

    def _drop(self, why: str) -> None:
        ws, self.ws = self.ws, None
        self.last_error = why
        self.next_try_ms = int(self.mono_ms())                   # reconnect at the next warm(), outside any clip
        if ws is not None:
            try:
                ws.close()
            except Exception:                                    # already broken: nothing more to do
                pass

    def close(self) -> None:
        with self._lock:
            self._drop("closed")

    def request(self, method: str, params: Mapping[str, Any], req_id: str, timeout_s: Optional[float] = None) -> Dict[str, Any]:
        """Send {"id", "method", "params"} and return the answer with that id. WsNotSent before any byte leaves; WsNoAnswer after."""
        with self._lock:
            ws = self.ws
            if ws is None:
                raise WsNotSent("WS API not connected")
            frame = json.dumps({"id": req_id, "method": method, "params": dict(params)}, separators=(",", ":"))
            try:
                ws.send(frame)
            except Exception as e:
                self._drop(f"send: {type(e).__name__}")
                raise WsNoAnswer(f"send failed ({type(e).__name__})") from None
            deadline = int(self.mono_ms()) + (self.timeout_ms if timeout_s is None else int(float(timeout_s) * 1000))
            while True:
                left = deadline - int(self.mono_ms())
                if left <= 0:
                    self._drop("no answer in time")
                    raise WsNoAnswer("no answer in time")
                try:
                    raw = ws.recv(timeout=left / 1000.0)
                except TimeoutError:
                    self._drop("no answer in time")
                    raise WsNoAnswer("no answer in time") from None
                except Exception as e:
                    self._drop(f"recv: {type(e).__name__}")
                    raise WsNoAnswer(f"connection lost ({type(e).__name__})") from None
                try:
                    msg = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if isinstance(msg, dict) and msg.get("id") == req_id:
                    return msg
                # any other frame (a server event, a late answer to an earlier request) is not this order's answer


# ------------------------------------------------------------------------------------------------ user-data stream (advisory)
def ws_signature_payload(params: Mapping[str, Any]) -> str:
    """WS API signing: every parameter but the signature, sorted by name, as name=value joined by '&'."""
    return "&".join(f"{k}={params[k]}" for k in sorted(params) if k != "signature")


def subscribe_request(req_id: int, api_key: str, signer, ts_ms: int) -> Dict[str, Any]:
    params: Dict[str, Any] = {"apiKey": api_key, "timestamp": int(ts_ms)}
    params["signature"] = signer.sign(ws_signature_payload(params))
    return {"id": req_id, "method": "userDataStream.subscribe.signature", "params": params}


def parse_execution_report(frame: Any) -> Optional[Dict[str, Any]]:
    """An executionReport, from a raw event or the WS API's {"subscriptionId", "event"} wrapper; None for any other frame."""
    ev = frame.get("event") if isinstance(frame, dict) and isinstance(frame.get("event"), dict) else frame
    if not isinstance(ev, dict) or ev.get("e") != "executionReport":
        return None
    return {"cloid": str(ev.get("c") or ""), "orig_cloid": str(ev.get("C") or ""), "symbol": str(ev.get("s") or ""),
            "side": ev.get("S"), "type": ev.get("o"), "tif": ev.get("f"), "exec_type": ev.get("x"), "status": ev.get("X"),
            "reject": ev.get("r"), "order_id": ev.get("i"), "last_qty": ev.get("l"), "cum_qty": ev.get("z"), "last_px": ev.get("L"),
            "commission": ev.get("n"), "commission_asset": ev.get("N"), "trade_id": ev.get("t"), "event_ms": ev.get("E"),
            "txn_ms": ev.get("T"), "cum_quote": ev.get("Z")}


class UserStream:
    """The account's executionReports over the WS API, in a background thread, into a queue drained by poll(). Advisory only: the
    executor books fills from REST answers and lookups, and uses this stream to notice orders under client ids it never sent."""

    def __init__(self, ws_url: str, api_key: str, signer, wall_ms: Callable[[], int], connect: Optional[Callable] = None,
                 offset_ms: Callable[[], int] = lambda: 0, backoff_s: Sequence[float] = (1, 2, 5, 10, 30)):
        if not gate.bn_ws_allowed(ws_url):
            raise gate.GateRefused(f"Binance WS URL not allowed in this build: {ws_url!r}")
        self.url = ws_url
        self.__api_key, self.__signer = api_key, signer
        self.wall_ms, self.offset_ms = wall_ms, offset_ms
        self.connect = connect
        self.backoff_s = tuple(backoff_s)
        self.q: "queue.Queue[Dict[str, Any]]" = queue.Queue(maxsize=10000)
        self.up = False
        self.reconnects = 0
        self.last_error = ""
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def __repr__(self) -> str:
        return f"UserStream({self.url!r}, key=<redacted>)"

    def _connect(self):
        if self.connect is not None:
            return self.connect(self.url)
        from websockets.sync.client import connect
        return connect(self.url, open_timeout=10, close_timeout=2, proxy=None) if "proxy" in connect.__code__.co_varnames \
            else connect(self.url, open_timeout=10, close_timeout=2)

    def run_once(self, max_frames: Optional[int] = None) -> None:
        """One connection: subscribe, then read frames until the socket closes (or max_frames, for tests)."""
        ws = self._connect()
        try:
            ws.send(json.dumps(subscribe_request(1, self.__api_key, self.__signer, self.wall_ms() + self.offset_ms())))
            n = 0
            while not self._stop.is_set() and (max_frames is None or n < max_frames):
                raw = ws.recv()
                n += 1
                try:
                    frame = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if isinstance(frame, dict) and frame.get("id") == 1:
                    self.up = frame.get("status") == 200
                    if not self.up:
                        self.last_error = f"subscribe refused: {str(frame.get('error'))[:120]}"
                        return
                    continue
                rep = parse_execution_report(frame)
                if rep is not None:
                    try:
                        self.q.put_nowait(rep)
                    except queue.Full:
                        self.last_error = "event queue full"
        finally:
            self.up = False
            try:
                ws.close()
            except Exception:                                  # a closed or broken socket: nothing more to do
                pass

    def _loop(self) -> None:
        k = 0
        while not self._stop.is_set():
            try:
                self.run_once()
                k = 0
            except Exception as e:                              # resets are expected; the stream is advisory
                self.last_error = type(e).__name__
            self.reconnects += 1
            self._stop.wait(self.backoff_s[min(k, len(self.backoff_s) - 1)])
            k += 1

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="bn-user-stream", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def poll(self) -> List[Dict[str, Any]]:
        out = []
        while True:
            try:
                out.append(self.q.get_nowait())
            except queue.Empty:
                return out
