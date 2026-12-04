"""M8: exchange-listing announcement recorder (public endpoints, network off by default).

Why: M8 (master strategy §14) trades public listing news faster than the crowd, and H13
uses the Upbit listing pop. No recorder captured *listing* notices with the time APEX
first saw them (W61 audit B9): ``apex/data/notices.py`` only keeps Binance monitoring
tags and delistings. Without receipt times no latency claim can be measured.

What it records: one JSONL row per announcement, the first time it is seen, with

* ``published_ms``: the venue's own publication stamp (exchange clock; ``None`` when the
  source has none, e.g. a new product appearing in Coinbase's product list);
* ``received_ms``: the receipt clock read right after the response body arrived, and
  ``request_sent_ms`` just before the request (both receipt clock);
* ``prev_poll_received_ms``: receipt time of this source's previous successful poll in the
  same process; ``backlog = True`` when there was none (first poll after start or resume),
  so the backlog of old notices is never read as a latency.

The two clocks are stored in separate fields and the recorder never subtracts one from
the other. ``latency_rows`` is the one place a cross-clock difference is formed, labelled
as such, for non-backlog rows only (GROUND_TRUTH §0.2 clock domains).

Durability: append-only binary writes with flush + fsync, one writer per file, a
SHA-256 chain (``prev_row_sha256`` -> ``row_sha256``). On open, a torn last line (a crash
mid-write) is moved to ``<file>.torn`` and cut off; any other corrupt or out-of-chain row
refuses to open (never silently skipped). Seen ids are rebuilt from the file, so a restart
does not record a notice twice.

Network: the default fetcher raises ``NetworkDisabledError``. Pass ``urllib_get`` (or a
fake in tests) explicitly. Parsers fail closed on an unexpected payload shape, so a
changed page writes nothing rather than an empty list that would read as "no listings".

Endpoints (public, no key; shapes taken from the venues' public docs/pages and pinned by
fixtures, still to be confirmed on the first networked poll):
  binance  CMS article list, catalog 48 "New Cryptocurrency Listing"
  upbit    api-manager announcements, category "trade"
  bybit    v5 /announcements/index, type new_crypto
  okx      v5 /support/announcements, annType announcements-new-listings
  coinbase exchange /products (new product ids; no publication time)

Paper only: ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``; no keys.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Iterator, Mapping, Sequence

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
SCHEMA = "apex.meme_desk.listing_recorder.v1"
GENESIS = "0" * 64
MAX_BODY_BYTES = 4 * 1024 * 1024
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

Fetcher = Callable[[str], bytes]
Clock = Callable[[], int]


class NetworkDisabledError(RuntimeError):
    """Raised by the default fetcher: network access must be opted into explicitly."""


class ListingParseError(ValueError):
    """The payload did not have the shape this parser was built for."""


class ListingRecorderError(ValueError):
    """The JSONL file is corrupt beyond a torn last line."""


def network_disabled_get(url: str) -> bytes:
    raise NetworkDisabledError(f"network is off by default; refusing to fetch {url}")


def urllib_get(url: str, *, timeout_s: float = 15.0) -> bytes:
    """Real fetcher for public endpoints. Only used when a caller passes it in."""
    import urllib.request

    req = urllib.request.Request(url, headers={"User-Agent": "apex-research/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 - fixed https URLs below
        body = resp.read(MAX_BODY_BYTES + 1)
    if len(body) > MAX_BODY_BYTES:
        raise ListingParseError("response body too large")
    return body


def receipt_clock_ms() -> int:
    """PC wall clock in epoch ms (receipt clock; checked hourly against HL, GROUND_TRUTH §0.2)."""
    return time.time_ns() // 1_000_000


@dataclass(frozen=True)
class ListingNotice:
    exchange: str
    notice_id: str
    title: str
    published_ms: int | None
    kind: str  # listing_spot | listing_perp | other
    assets: tuple[str, ...]
    url: str


# --------------------------------------------------------------------------- parsing
_PERP = re.compile(r"perpetual|futures will launch|usd[sⓢ]?-?m(?:argined)?|\bswap\b|무기한", re.I)
_SPOT = re.compile(r"will list|new listing|\blisting\b|market support|hodler airdrops|"
                   r"digital asset addition|디지털 자산 추가|will add .*(?:spot|trading)|now available for trading",
                   re.I)
_PAREN = re.compile(r"\(([A-Z0-9]{2,15})\)")
_PAIR = re.compile(r"\b([A-Z0-9]{2,15}?)(?:/)?(?:USDT|USDC|KRW|USD)\b")
_QUOTES = {"USDT", "USDC", "KRW", "USD", "BTC", "ETH"}


def classify(title: str) -> str:
    if _PERP.search(title):
        return "listing_perp"
    if _SPOT.search(title):
        return "listing_spot"
    return "other"


def extract_assets(title: str) -> tuple[str, ...]:
    found: list[str] = []
    for m in (*_PAREN.finditer(title), *_PAIR.finditer(title)):
        sym = m.group(1)
        if sym not in _QUOTES and sym not in found:
            found.append(sym)
    return tuple(found)


def _reject_constant(token: str):
    raise ListingParseError(f"non-finite JSON constant {token}")


def _load(body: bytes) -> Any:
    if not isinstance(body, (bytes, bytearray)) or len(body) > MAX_BODY_BYTES:
        raise ListingParseError("body must be bytes under the size cap")
    try:
        return json.loads(bytes(body).decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ListingParseError(f"invalid JSON: {exc}") from exc


def _int_ms(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ListingParseError(f"{name} must be integer ms")
    if isinstance(value, str) and value.isdigit():
        value = int(value)
    if type(value) is not int or value <= 0:
        raise ListingParseError(f"{name} must be positive integer ms")
    return value


def _iso_ms(value: Any, name: str) -> int:
    """ISO-8601 with an explicit UTC offset; a naive time is refused (the zone is never guessed)."""
    if not isinstance(value, str):
        raise ListingParseError(f"{name} must be an ISO string")
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ListingParseError(f"{name} is not ISO-8601: {value!r}") from exc
    if dt.tzinfo is None:
        raise ListingParseError(f"{name} has no UTC offset: {value!r}")
    return (dt - _EPOCH) // timedelta(milliseconds=1)  # exact integer ms, no float rounding


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ListingParseError(f"{name} must be a non-empty string")
    return value.strip()


def _notice(exchange: str, notice_id: Any, title: Any, published_ms: int | None, url: str) -> ListingNotice:
    t = _text(title, f"{exchange}.title")
    return ListingNotice(exchange, _text(str(notice_id), f"{exchange}.id"), t, published_ms, classify(t),
                         extract_assets(t), url)


def parse_binance(body: bytes) -> list[ListingNotice]:
    doc = _load(body)
    data = doc.get("data") if isinstance(doc, dict) else None
    if not isinstance(data, dict):
        raise ListingParseError("binance: missing data")
    if isinstance(data.get("catalogs"), list):
        articles = [a for c in data["catalogs"] if isinstance(c, dict) for a in (c.get("articles") or [])]
    elif isinstance(data.get("articles"), list):
        articles = data["articles"]
    else:
        raise ListingParseError("binance: no catalogs/articles list")
    out = []
    for a in articles:
        if not isinstance(a, dict):
            raise ListingParseError("binance: article must be an object")
        code = a.get("code") or a.get("id")
        out.append(_notice("binance", code, a.get("title"), _int_ms(a.get("releaseDate"), "binance.releaseDate"),
                           f"https://www.binance.com/en/support/announcement/{code}"))
    return out


def parse_upbit(body: bytes) -> list[ListingNotice]:
    doc = _load(body)
    data = doc.get("data") if isinstance(doc, dict) else None
    rows = None
    if isinstance(data, dict):
        rows = data.get("notices") if isinstance(data.get("notices"), list) else data.get("list")
    if not isinstance(rows, list):
        raise ListingParseError("upbit: no data.notices list")
    out = []
    for n in rows:
        if not isinstance(n, dict):
            raise ListingParseError("upbit: notice must be an object")
        stamp = n.get("first_listed_at") or n.get("listed_at") or n.get("created_at")
        out.append(_notice("upbit", n.get("id"), n.get("title"), _iso_ms(stamp, "upbit.listed_at"),
                           f"https://upbit.com/service_center/notice?id={n.get('id')}"))
    return out


def parse_bybit(body: bytes) -> list[ListingNotice]:
    doc = _load(body)
    if not isinstance(doc, dict) or doc.get("retCode") != 0:
        raise ListingParseError("bybit: retCode != 0")
    rows = (doc.get("result") or {}).get("list")
    if not isinstance(rows, list):
        raise ListingParseError("bybit: no result.list")
    out = []
    for n in rows:
        if not isinstance(n, dict):
            raise ListingParseError("bybit: notice must be an object")
        stamp = n.get("publishTime") if n.get("publishTime") is not None else n.get("dateTimestamp")
        url = _text(n.get("url"), "bybit.url")
        out.append(_notice("bybit", url, n.get("title"), _int_ms(stamp, "bybit.publishTime"), url))
    return out


def parse_okx(body: bytes) -> list[ListingNotice]:
    doc = _load(body)
    if not isinstance(doc, dict) or str(doc.get("code")) != "0" or not isinstance(doc.get("data"), list):
        raise ListingParseError("okx: code != 0 or no data list")
    out = []
    for page in doc["data"]:
        details = page.get("details") if isinstance(page, dict) else None
        if not isinstance(details, list):
            raise ListingParseError("okx: page without details list")
        for n in details:
            if not isinstance(n, dict):
                raise ListingParseError("okx: notice must be an object")
            url = _text(n.get("url"), "okx.url")
            out.append(_notice("okx", url, n.get("title"), _int_ms(n.get("pTime"), "okx.pTime"), url))
    return out


def parse_coinbase_products(body: bytes) -> list[ListingNotice]:
    doc = _load(body)
    if not isinstance(doc, list):
        raise ListingParseError("coinbase: products must be a list")
    out = []
    for p in doc:
        if not isinstance(p, dict):
            raise ListingParseError("coinbase: product must be an object")
        pid = _text(p.get("id"), "coinbase.id")
        base = _text(p.get("base_currency"), "coinbase.base_currency").upper()
        out.append(ListingNotice("coinbase", pid, f"Coinbase product {pid} listed", None, "listing_spot",
                                 (base,), f"https://api.exchange.coinbase.com/products/{pid}"))
    return out


@dataclass(frozen=True)
class Source:
    name: str
    exchange: str
    url: str
    parse: Callable[[bytes], list[ListingNotice]]


SOURCES: Mapping[str, Source] = {s.name: s for s in (
    Source("binance_new_listings", "binance",
           "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query?type=1&catalogId=48&pageNo=1&pageSize=20",
           parse_binance),
    Source("upbit_trade_notices", "upbit",
           "https://api-manager.upbit.com/api/v1/announcements?os=web&page=1&per_page=20&category=trade",
           parse_upbit),
    Source("bybit_new_crypto", "bybit",
           "https://api.bybit.com/v5/announcements/index?locale=en-US&type=new_crypto&page=1&limit=20",
           parse_bybit),
    Source("okx_new_listings", "okx",
           "https://www.okx.com/api/v5/support/announcements?annType=announcements-new-listings",
           parse_okx),
    Source("coinbase_products", "coinbase", "https://api.exchange.coinbase.com/products", parse_coinbase_products),
)}


# --------------------------------------------------------------------------- durable JSONL
def _canonical(row: Mapping[str, Any]) -> str:
    return json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _row_hash(row: Mapping[str, Any]) -> str:
    body = {k: v for k, v in row.items() if k != "row_sha256"}
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


def _no_float(token: str):
    raise ListingRecorderError(f"float in recorder row: {token}")


def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(items)
    if len(out) != len(items):
        raise ListingRecorderError("duplicate key in recorder row")
    return out


_ROW_KEYS = frozenset({
    "schema", "seq", "source", "exchange", "notice_id", "title", "kind", "assets", "url", "published_ms",
    "received_ms", "request_sent_ms", "prev_poll_received_ms", "backlog", "body_sha256",
    "prev_row_sha256", "row_sha256",
})


@dataclass(frozen=True)
class PollResult:
    source: str
    request_sent_ms: int | None
    received_ms: int | None
    notices_seen: int
    rows_written: int
    error: str | None


class ListingRecorder:
    """Single-writer, hash-chained, torn-tail-safe JSONL recorder of listing notices."""

    def __init__(self, path: str | Path, *, get: Fetcher = network_disabled_get, clock: Clock = receipt_clock_ms,
                 sources: Mapping[str, Source] = SOURCES):
        self.path = Path(path)
        self._get = get
        self._clock = clock
        self._sources = dict(sources)
        self._seen: set[tuple[str, str]] = set()
        self._last_hash = GENESIS
        self._seq = 0
        self._prev_poll: dict[str, int] = {}
        self.torn_bytes_recovered = 0
        self._resume()

    # -- resume -------------------------------------------------------------
    def _resume(self) -> None:
        if not self.path.exists():
            return
        data = self.path.read_bytes()
        cut = data.rfind(b"\n") + 1
        if cut < len(data):
            torn = data[cut:]
            with open(str(self.path) + ".torn", "ab") as side:
                side.write(torn + b"\n")
                side.flush()
                os.fsync(side.fileno())
            with self.path.open("r+b") as handle:
                handle.truncate(cut)
                handle.flush()
                os.fsync(handle.fileno())
            self.torn_bytes_recovered = len(torn)
        for row in self._validated_rows(data[:cut]):
            self._seen.add((row["exchange"], row["notice_id"]))
            self._last_hash = row["row_sha256"]
            self._seq = row["seq"]

    @staticmethod
    def _validated_rows(data: bytes) -> Iterator[dict[str, Any]]:
        prev, seq = GENESIS, 0
        for line_no, raw in enumerate(data.splitlines(), 1):
            try:
                row = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs, parse_float=_no_float,
                                 parse_constant=_no_float)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ListingRecorderError(f"row {line_no}: invalid JSON ({exc})") from exc
            if not isinstance(row, dict) or set(row) != _ROW_KEYS or row["schema"] != SCHEMA:
                raise ListingRecorderError(f"row {line_no}: wrong schema or keys")
            if row["seq"] != seq + 1 or row["prev_row_sha256"] != prev or row["row_sha256"] != _row_hash(row):
                raise ListingRecorderError(f"row {line_no}: hash chain or sequence broken")
            prev, seq = row["row_sha256"], row["seq"]
            yield row

    def rows(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        data = self.path.read_bytes()
        return list(self._validated_rows(data[: data.rfind(b"\n") + 1]))

    # -- polling ------------------------------------------------------------
    def poll(self, source_name: str) -> PollResult:
        source = self._sources[source_name]
        sent = self._clock()
        try:
            body = self._get(source.url)
        except Exception as exc:  # network failure or disabled network: nothing is written
            return PollResult(source_name, sent, None, 0, 0, f"{type(exc).__name__}: {exc}")
        received = self._clock()
        if type(sent) is not int or type(received) is not int or received < sent:
            raise ListingRecorderError("receipt clock must return non-decreasing int ms")
        try:
            notices = source.parse(body)
        except ListingParseError as exc:
            return PollResult(source_name, sent, received, 0, 0, f"ListingParseError: {exc}")
        prev_poll = self._prev_poll.get(source_name)
        body_sha = hashlib.sha256(bytes(body)).hexdigest()
        lines: list[bytes] = []
        for n in sorted(notices, key=lambda x: (x.published_ms or 0, x.notice_id)):
            key = (n.exchange, n.notice_id)
            if key in self._seen:
                continue
            row: dict[str, Any] = {
                "schema": SCHEMA, "seq": self._seq + 1, "source": source_name, "exchange": n.exchange,
                "notice_id": n.notice_id, "title": n.title, "kind": n.kind, "assets": list(n.assets),
                "url": n.url, "published_ms": n.published_ms, "received_ms": received,
                "request_sent_ms": sent, "prev_poll_received_ms": prev_poll, "backlog": prev_poll is None,
                "body_sha256": body_sha, "prev_row_sha256": self._last_hash,
            }
            row["row_sha256"] = _row_hash(row)
            lines.append((_canonical(row) + "\n").encode("utf-8"))
            self._seen.add(key)
            self._seq += 1
            self._last_hash = row["row_sha256"]
        if lines:
            with self.path.open("ab") as handle:
                handle.write(b"".join(lines))
                handle.flush()
                os.fsync(handle.fileno())
        self._prev_poll[source_name] = received
        return PollResult(source_name, sent, received, len(notices), len(lines), None)

    def poll_all(self) -> list[PollResult]:
        return [self.poll(name) for name in sorted(self._sources)]


def latency_rows(rows: Sequence[Mapping[str, Any]], *, kinds: Sequence[str] = ("listing_spot", "listing_perp"),
                 max_poll_gap_ms: int | None = None) -> list[dict[str, Any]]:
    """Cross-clock latency (receipt minus publication) for notices APEX was watching for.

    Backlog rows, rows with no publication stamp and rows whose previous poll was more than
    ``max_poll_gap_ms`` earlier (recorder outage) are left out. The figure mixes the venue's
    clock and the PC clock on purpose: it is labelled ``cross_clock`` and inherits the PC
    clock skew (``state/fund/health.json`` "clock").
    """
    out = []
    for r in rows:
        if r["kind"] not in kinds or r["backlog"] or r["published_ms"] is None:
            continue
        gap = r["received_ms"] - r["prev_poll_received_ms"]
        if max_poll_gap_ms is not None and gap > max_poll_gap_ms:
            continue
        out.append({"exchange": r["exchange"], "notice_id": r["notice_id"], "assets": r["assets"],
                    "published_ms": r["published_ms"], "received_ms": r["received_ms"],
                    "cross_clock_latency_ms": r["received_ms"] - r["published_ms"], "poll_gap_ms": gap})
    return out


def to_flow_calendar_entry(row: Mapping[str, Any], *, hole: str, effective_at_ms: int, payload: Mapping[str, Any]):
    """Carry a recorded notice into the H9-H13 flow calendar with both clocks kept apart.

    ``announced_at_ms`` <- venue ``published_ms``; ``received_at_ms`` <- recorder receipt time.
    Backlog rows keep their receipt time (that is when APEX really held them).
    """
    from apex.detective_h1_h16 import FlowCalendarEntry

    if row.get("published_ms") is None:
        raise ValueError("a notice without a publication stamp cannot enter the flow calendar")
    return FlowCalendarEntry(
        entry_id=f"{row['exchange']}:{row['notice_id']}", hole=hole, announced_at_ms=row["published_ms"],
        effective_at_ms=effective_at_ms, coin=(row["assets"] or [""])[0], payload=payload,
        received_at_ms=row["received_ms"],
    )


def main(argv: Sequence[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="M8 listing-announcement recorder (paper only)")
    ap.add_argument("--out", default="data/notices/listings_m8.jsonl")
    ap.add_argument("--network", action="store_true", help="opt in to public HTTP polling")
    ap.add_argument("--source", action="append", choices=sorted(SOURCES), help="default: all sources")
    args = ap.parse_args(argv)
    rec = ListingRecorder(args.out, get=urllib_get if args.network else network_disabled_get)
    for name in args.source or sorted(SOURCES):
        print(json.dumps(rec.poll(name).__dict__, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
