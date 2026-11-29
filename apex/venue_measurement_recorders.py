"""Public forward measurements for Track F #9, with no credentials or orders.

Schedule the premium recorder hourly. The peg recorder logs observed duration
and splits episodes across gaps over 65 minutes. The migration catalog accepts
curated announcement rows (announced_on, old_token, new_token, source_url).
The manifest is published last and points to immutable JSON and CSV files.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import tempfile
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False

UPBIT_HOURLY = "https://api.upbit.com/v1/candles/minutes/60"
BTC_USDT_HOURLY = "https://api.exchange.coinbase.com/products/BTC-USDT/candles"
USDT_USD_HOURLY = "https://api.exchange.coinbase.com/products/USDT-USD/candles"
USDKRW_DAILY = "https://api.frankfurter.dev/v1/latest"
HL_INFO = "https://api.hyperliquid.xyz/info"
HOUR = 3600
MAX_BODY = 2_000_000
PEG_THRESHOLD = Decimal("0.97")
MAX_BOOK_AGE_MS = 30_000
MAX_PEG_GAP_MS = 65 * 60_000
MIGRATION_INPUT = "token_migration_announcements.json"
Transport = Callable[[str, dict | None], object]


class MeasurementError(ValueError):
    """A missing, stale, inconsistent or malformed measurement."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise MeasurementError("Public measurement endpoint attempted a redirect")


def _unique_fields(fields):
    result = dict(fields)
    if len(result) != len(fields):
        raise MeasurementError("JSON object has duplicate fields")
    return result


def _invalid_constant(value: str):
    raise MeasurementError(f"Invalid JSON numeric constant {value}")


def _decode(raw: bytes | str) -> object:
    return json.loads(raw, parse_float=Decimal, parse_constant=_invalid_constant, object_pairs_hook=_unique_fields)


def public_https(url: str, body: dict | None) -> object:
    """Accept only the fixed measurement routes and public spot info queries."""
    endpoint, _, query = url.partition("?")
    if body is None:
        parameters = parse_qs(query, keep_blank_values=True)
        expected = {
            UPBIT_HOURLY: {"market", "count", "to"},
            BTC_USDT_HOURLY: {"granularity", "start", "end"},
            USDT_USD_HOURLY: {"granularity", "start", "end"},
            USDKRW_DAILY: {"base", "symbols"},
        }
        if (endpoint not in expected or set(parameters) != expected[endpoint] or "#" in query
                or any(len(values) != 1 or not values[0] for values in parameters.values())):
            raise MeasurementError("Public GET endpoint is outside the measurement allowlist")
    elif url != HL_INFO or not (
        body == {"type": "spotMeta"} or
        (set(body) == {"type", "coin"} and body["type"] == "l2Book"
         and re.fullmatch(r"@[0-9]+", str(body["coin"])))
    ):
        raise MeasurementError("Public POST query is outside the measurement allowlist")
    request = Request(url, data=None if body is None else json.dumps(body).encode("ascii"),
                      headers={"Accept": "application/json", "Content-Type": "application/json",
                               "User-Agent": "APEX-Venue-Recorder/1.0"})
    with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=10) as response:
        raw = response.read(MAX_BODY + 1)
    if len(raw) > MAX_BODY:
        raise MeasurementError("Public measurement response exceeds size limit")
    return _decode(raw)


def positive_decimal(value: object) -> Decimal:
    if not isinstance(value, (str, int, Decimal)) or isinstance(value, bool):
        raise MeasurementError("Expected an exact decimal price or size")
    try:
        result = Decimal(value)
    except InvalidOperation as exc:
        raise MeasurementError("Invalid decimal price or size") from exc
    if not result.is_finite() or result <= 0 or abs(result.adjusted()) > 30 or len(result.as_tuple().digits) > 40:
        raise MeasurementError("Price or size outside the finite positive range")
    return result


def _utc(now: datetime | None) -> datetime:
    now = datetime.now(timezone.utc) if now is None else now
    if now.utcoffset() is None:
        raise MeasurementError("Measurement clock must specify its timezone")
    return now.astimezone(timezone.utc)


def _json_bytes(payload: object) -> bytes:
    return (json.dumps(payload, allow_nan=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def write_atomic(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _publish(root: Path, name: str, payload: dict, rows: list[dict], fields: tuple[str, ...]) -> None:
    data = _json_bytes(payload)
    csv_text = io.StringIO(newline="")
    writer = csv.DictWriter(csv_text, fieldnames=fields, lineterminator="\n", extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    csv_data = csv_text.getvalue().encode("utf-8")
    stem = f"{name}.{_sha(data)}"
    filenames = {f"{stem}.json": data, f"{stem}.csv": csv_data}
    for filename, raw in filenames.items():
        write_atomic(root / filename, raw)
    write_atomic(root / f"{name}.manifest.json",
                 _json_bytes({"schema": "apex.venue_measurement.v1", "files": {p: _sha(r) for p, r in filenames.items()}}))


def _latest(root: Path, name: str) -> dict | None:
    path = root / f"{name}.manifest.json"
    if not path.exists():
        return None
    manifest = _decode(path.read_bytes())
    try:
        files = manifest["files"]
        if manifest["schema"] != "apex.venue_measurement.v1" or len(files) != 2:
            raise MeasurementError(f"Invalid {name} manifest")
        data = {}
        for filename, expected in files.items():
            if not re.fullmatch(rf"{name}\.[0-9a-f]{{64}}\.(json|csv)", filename):
                raise MeasurementError(f"Invalid {name} manifest filename")
            raw = (root / filename).read_bytes()
            if _sha(raw) != expected:
                raise MeasurementError(f"Invalid {name} measurement digest")
            data[Path(filename).suffix] = raw
        result = _decode(data[".json"])
        if not isinstance(result, dict) or ".csv" not in data:
            raise MeasurementError(f"Invalid {name} measurement bundle")
        return result
    except (KeyError, TypeError, AttributeError) as exc:
        raise MeasurementError(f"Invalid {name} measurement bundle") from exc


def _hour_close(rows: object, hour: int) -> Decimal:
    if not isinstance(rows, list):
        raise MeasurementError("Invalid Coinbase hourly candle payload")
    matches = [row for row in rows if isinstance(row, list) and len(row) == 6
               and type(row[0]) is int and row[0] == hour]
    if len(matches) != 1:
        raise MeasurementError("Missing or ambiguous last closed Coinbase hour")
    return positive_decimal(matches[0][4])


class KimchiPremiumRecorder:
    name = "kimchi_arb_upbit"

    def __init__(self, out_dir: Path, transport: Transport = public_https):
        self.out_dir = Path(out_dir)
        self.transport = transport

    def record(self, now: datetime | None = None, *, dry_run: bool = False) -> dict:
        now = _utc(now)
        end = int(now.timestamp()) // HOUR * HOUR
        hour = end - HOUR
        start_dt, end_dt = (datetime.fromtimestamp(t, timezone.utc) for t in (hour, end))
        upbit_time = start_dt.replace(tzinfo=None).isoformat(timespec="seconds")
        bars = self.transport(f"{UPBIT_HOURLY}?{urlencode({'market': 'KRW-BTC', 'count': 1, 'to': end_dt.isoformat()})}", None)
        if not isinstance(bars, list) or len(bars) != 1 or not isinstance(bars[0], dict):
            raise MeasurementError("Invalid Upbit hourly candle payload")
        bar = bars[0]
        if bar.get("market") != "KRW-BTC" or bar.get("unit") != 60 or bar.get("candle_date_time_utc") != upbit_time:
            raise MeasurementError("Missing last closed Upbit hour")
        query = urlencode({"granularity": HOUR, "start": start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                           "end": end_dt.strftime("%Y-%m-%dT%H:%M:%SZ")}, safe=":")
        krw = positive_decimal(bar.get("trade_price"))
        btc_usdt = _hour_close(self.transport(f"{BTC_USDT_HOURLY}?{query}", None), hour)
        usdt_usd = _hour_close(self.transport(f"{USDT_USD_HOURLY}?{query}", None), hour)
        fx = self.transport(f"{USDKRW_DAILY}?base=USD&symbols=KRW", None)
        try:
            fixing_date = date.fromisoformat(fx["date"])
            usdkrw = positive_decimal(fx["rates"]["KRW"])
            if fx["base"] != "USD" or not 0 <= (now.date() - fixing_date).days <= 5:
                raise MeasurementError("Stale, future-dated or mismatched USD/KRW fixing")
        except (KeyError, TypeError) as exc:
            raise MeasurementError("Invalid USD/KRW fixing") from exc
        with localcontext() as ctx:
            ctx.prec = 50
            premium = ((krw / (usdkrw * btc_usdt * usdt_usd) - 1) * 10_000).quantize(Decimal("0.000000000001"))
        result = {"hour_utc": start_dt.isoformat(), "observed_at_utc": now.isoformat(),
                  "btc_krw": str(krw), "btc_usdt": str(btc_usdt), "usdt_usd": str(usdt_usd),
                  "usdkrw_daily_reference": str(usdkrw), "usdkrw_fixing_date": fixing_date.isoformat(),
                  "premium_bp": str(premium)}
        if not dry_run:
            latest = _latest(self.out_dir, self.name)
            if latest is not None and result["hour_utc"] <= latest["hour_utc"]:
                if result["hour_utc"] == latest["hour_utc"]:
                    return latest
                raise MeasurementError("Premium hour predates the recorded history")
            _publish(self.out_dir, self.name, result, [result], tuple(result))
        return result


def _spot_market(meta: object) -> str:
    try:
        tokens = [[t["index"] for t in meta["tokens"] if t["name"] == name] for name in ("USDT0", "USDC")]
        if any(len(indices) != 1 or type(indices[0]) is not int or indices[0] < 0 for indices in tokens):
            raise MeasurementError("Unresolved USDT0/USDC token identity")
        pair = [indices[0] for indices in tokens]
        if pair[0] == pair[1]:
            raise MeasurementError("Overlapping USDT0 and USDC token indices")
        markets = [m for m in meta["universe"] if m["tokens"] == pair]
        if len(markets) == 1:
            market = markets[0]
            idx = market["index"]
            if type(idx) is int and idx >= 0 and market["name"] == f"@{idx}":
                return market["name"]
    except (KeyError, TypeError) as exc:
        raise MeasurementError("Invalid Hyperliquid spot metadata") from exc
    raise MeasurementError("Missing or ambiguous USDT0/USDC market")


def book_edges(book: object, coin: str, now_ms: int) -> tuple[int, Decimal, Decimal]:
    """Best bid and ask from a fresh, two-sided Hyperliquid book."""
    try:
        ts = book["time"]
        if (book["coin"] != coin or type(ts) is not int or
                not -2_000 <= now_ms - ts <= MAX_BOOK_AGE_MS):
            raise MeasurementError("Stale, future-dated or wrong-market Hyperliquid book")
        levels = book["levels"]
        if not isinstance(levels, list) or len(levels) != 2:
            raise MeasurementError("Malformed Hyperliquid book sides")
        bids, asks = levels
        for side in (bids, asks):
            if not isinstance(side, list) or not side:
                raise MeasurementError("Empty Hyperliquid book side")
            for level in side:
                positive_decimal(level["sz"])
        bid = max(positive_decimal(row["px"]) for row in bids)
        ask = min(positive_decimal(row["px"]) for row in asks)
    except (KeyError, TypeError, IndexError) as exc:
        raise MeasurementError("Malformed Hyperliquid book") from exc
    if bid > ask:
        raise MeasurementError("Crossed Hyperliquid book")
    return ts, bid, ask


class HlStablePegRecorder:
    name = "stable_peg"

    def __init__(self, out_dir: Path, transport: Transport = public_https):
        self.out_dir = Path(out_dir)
        self.transport = transport

    def record(self, now: datetime | None = None, *, dry_run: bool = False) -> dict:
        market = _spot_market(self.transport(HL_INFO, {"type": "spotMeta"}))
        book = self.transport(HL_INFO, {"type": "l2Book", "coin": market})
        clock = _utc(now)
        ts, bid, ask = book_edges(book, market, int(clock.timestamp() * 1000))
        with localcontext() as ctx:
            ctx.prec = 64
            mid = (bid + ask) / 2
        previous = _latest(self.out_dir, self.name)
        episodes = []
        if previous is not None:
            last_ts = previous["book_time_ms"]
            if previous["market"] != market or ts < last_ts:
                raise MeasurementError("Peg market changed or book timestamp regressed")
            if ts == last_ts:
                if Decimal(previous["bid"]) == bid and Decimal(previous["ask"]) == ask:
                    return previous
                raise MeasurementError("Conflicting peg book at an already recorded timestamp")
            episodes = previous["episodes"]
            if episodes and episodes[-1]["status"] == "open" and ts - last_ts > MAX_PEG_GAP_MS:
                episodes[-1]["status"] = "gap"
        if episodes and episodes[-1]["status"] == "open":
            episode = episodes[-1]
            episode.update(last_observed_ms=ts, duration_ms=ts - episode["started_ms"])
            if mid < PEG_THRESHOLD:
                episode["minimum_mid"] = str(min(mid, Decimal(episode["minimum_mid"])))
            else:
                episode["status"] = "recovered"
        elif mid < PEG_THRESHOLD:
            episodes.append({"started_ms": ts, "last_observed_ms": ts, "duration_ms": 0,
                             "minimum_mid": str(mid), "status": "open"})
        quote = {"market": market, "book_time_ms": ts, "bid": str(bid), "ask": str(ask),
                 "mid": str(mid), "below_0_97": mid < PEG_THRESHOLD}
        result = {**quote, "episodes": episodes}
        if not dry_run:
            _publish(self.out_dir, self.name, result, [quote], tuple(quote))
        return result


class TokenMigrationCatalog:
    name = "token_migration"

    def __init__(self, out_dir: Path):
        self.out_dir = Path(out_dir)

    def record(self, events: Iterable[dict], today: date | None = None, *, dry_run: bool = False) -> dict:
        today = datetime.now(timezone.utc).date() if today is None else today
        fields = ("announced_on", "old_token", "new_token", "source_url")
        unique = {}
        for row in events:
            try:
                announced, old, new, source = (row[key] for key in fields)
                when = date.fromisoformat(announced)
                parsed = urlsplit(source)
                if (when > today or when.isoformat() != announced or
                        not all(re.fullmatch(r"[A-Z0-9][A-Z0-9.-]{0,31}", token) for token in (old, new)) or
                        parsed.scheme != "https" or parsed.netloc != "www.binance.com" or
                        not re.fullmatch(r"/en/support/announcement/(?:detail/)?[0-9a-f]{32}", parsed.path) or
                        parsed.query or parsed.fragment):
                    raise MeasurementError("Invalid Binance migration announcement")
            except (TypeError, KeyError, ValueError) as exc:
                raise MeasurementError("Invalid Binance migration announcement") from exc
            code = parsed.path.rsplit("/", 1)[-1]
            key = (code, old, new)
            event = dict(zip(fields, (announced, old, new, f"https://www.binance.com/en/support/announcement/detail/{code}")))
            if key in unique and unique[key] != event:
                raise MeasurementError("Conflicting dates for a migration announcement")
            unique[key] = event
        rows = sorted(unique.values(), key=lambda row: tuple(row[field] for field in fields))
        # Count distinct announced swaps; repeated notices for the same conversion
        # do not independently advance the readiness gate.
        count = len({(row["old_token"], row["new_token"]) for row in rows})
        result = {"events": rows, "event_count": count, "required_events": 10,
                  "ready": count >= 10, "catalog_sha256": _sha(_json_bytes(rows))}
        if not dry_run:
            _publish(self.out_dir, self.name, result, rows, fields)
        return result
