"""Zero-key public market measurement and append-only research tapes.

Run `python -m apex.live_public_recorders_frontier --dry-run` to inspect
coverage without publishing state or adding tape rows.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal, localcontext
import hashlib
import hmac
import http.client
import json
from pathlib import Path
import re
import socket
import urllib.error
import urllib.request
from urllib.parse import urlencode, urlsplit

from apex import live_recorders_suite as suite, weather_markets
from apex.compact import writer_lock
from apex.prediction_weather_live_edge import _assert_viewer_safe

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
READ_ONLY_PUBLIC_DATA = True

DERIBIT_INDEX_URL = "https://www.deribit.com/api/v2/public/get_index_price"
PENDLE_ACTIVE_URL = "https://api-v2.pendle.finance/core/v1/{chain}/markets/active"
PENDLE_DETAILS_URL = "https://api-v2.pendle.finance/core/v2/markets/all"
HLP_ADDRESS = "0xdfc24b077bc1425ad1dea75bcb6f8158e10df303"
COINBASE_BTC_USD_URL = "https://api.coinbase.com/v2/prices/BTC-USD/spot"
POLYMARKET_RESOLUTION_URL = suite.POLYMARKET_GAMMA_MARKETS_URL
KALSHI_RESOLUTION_URL = suite.KALSHI_MARKETS_URL

_STATE = Path("state")
_TAPE = Path("data/recorders")
_DAY_MS = 86_400_000
_HOUR_MS = 3_600_000
_BPS = Decimal(10_000)
_MIN_TVL = Decimal(5_000_000)
_FLAGS = {
    "paper_shadow_only": PAPER_SHADOW_ONLY,
    "live_order_capable": LIVE_ORDER_CAPABLE,
    "read_only_public_data": READ_ONLY_PUBLIC_DATA,
}
_FILES = {
    "deribit_options_live": "deribit_options_surface",
    "defi_yields_pendle_live": "defi_yields_pendle",
    "prediction_weather_calibration": "prediction_weather_resolutions",
    "stable_depeg_kimchi_live": "stable_depeg_kimchi_episodes",
}
_SCHEMAS = {name: f"apex.{name}.v1" for name in _FILES}
_WEATHER_EVENT = "apex.prediction_weather_resolution_record.v1"
_IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_. +:-]{0,95}")
_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}\Z")
_EXTRA_HOSTS = frozenset({"api-v2.pendle.finance", "api.coinbase.com"})
_GET_ENDPOINTS = frozenset({
    DERIBIT_INDEX_URL, suite.DERIBIT_BOOK_SUMMARY_URL, suite.DEFILLAMA_YIELDS_URL,
    suite.DEFILLAMA_STABLECOINS_URL, suite.UPBIT_TICKER_URL, suite.BINANCE_SPOT_TICKER_URL,
    COINBASE_BTC_USD_URL, PENDLE_DETAILS_URL, POLYMARKET_RESOLUTION_URL,
    KALSHI_RESOLUTION_URL, suite.POLYMARKET_GAMMA_EVENTS_URL, suite.OPEN_METEO_ENSEMBLE_URL,
    *(PENDLE_ACTIVE_URL.format(chain=c) for c in (1, 42161)),
})


def _validate_endpoint(url, params):
    if url == suite.HL_INFO_URL and params == {"type": "vaultDetails", "vaultAddress": HLP_ADDRESS}:
        suite.validate_public_url(url)
    elif url in _GET_ENDPOINTS:
        suite.validate_public_url(url, params=params, allowed_hosts=suite.PUBLIC_HOST_ALLOWLIST | _EXTRA_HOSTS)
    else:
        raise suite.RecorderSecurityError("ENDPOINT_REFUSED", "Unapproved frontier public request")


def default_frontier_public_transport(url, params=None, timeout_s=8.0):
    """Public HTTPS only, including the single fixed, read-only HLP POST."""
    timeout_s = suite._validate_timeout(timeout_s)
    _validate_endpoint(url, params)
    host = urlsplit(url).hostname
    if host not in _EXTRA_HOSTS and url != suite.HL_INFO_URL and not (
        url == POLYMARKET_RESOLUTION_URL and "id" in (params or {})
    ):
        return suite.default_public_transport(url, params, timeout_s)

    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not addresses:
        raise suite.RecorderError("DNS_FAILURE", "Public endpoint returned no addresses")
    for addr in addresses:
        suite.check_resolved_ip_public(addr[4][0])

    headers = {"Accept": "application/json", "Accept-Encoding": "gzip", "User-Agent": suite.USER_AGENT}
    body = None
    if url == suite.HL_INFO_URL:
        body = json.dumps(params, separators=(",", ":")).encode("ascii")
        headers["Content-Type"] = "application/json"
    elif params:
        url += "?" + urlencode(params, doseq=True)
        suite.validate_public_url(url, allowed_hosts=suite.PUBLIC_HOST_ALLOWLIST | _EXTRA_HOSTS)
    if host == "api-v2.pendle.finance":
        # Pendle's public frontend API filters generic clients at its edge.
        headers.update({"Origin": "https://app.pendle.finance", "User-Agent": "Mozilla/5.0"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), suite._RefuseRedirect())
    with opener.open(urllib.request.Request(url, data=body, headers=headers), timeout=timeout_s) as response:
        return suite.decode_json_strict(suite._read_http_body_bounded(response))


def _invalid(code):
    return suite.RecorderDataError(code, "Invalid frontier public data")


def _object(value):
    if not isinstance(value, Mapping):
        raise _invalid("BAD_OBJECT")
    return value


def _rows(value, *, allow_empty=False):
    if not isinstance(value, list) or (not value and not allow_empty):
        raise _invalid("EMPTY_OR_BAD_ROWS")
    return [_object(row) for row in value]


def _number(value, *, positive=False, signed=False):
    result = suite._dec(value, field="measurement", allow_zero=not positive, allow_negative=signed)
    if result and result.adjusted() < -36:
        raise _invalid("NUMBER_OUT_OF_RANGE")
    return result


def _identifier(value):
    if not isinstance(value, str) or not _IDENT.fullmatch(value) or suite.contains_secret_like(value):
        raise _invalid("UNSAFE_IDENTIFIER")
    return value


def _time_ms(value):
    try:
        return suite._validate_clock_ms(suite._parse_ts_ms(value, field="measurement_time", unit="ms"))
    except weather_markets.WeatherMarketValidationError:
        raise _invalid("INVALID_TIMESTAMP") from None


def _date(value):
    try:
        if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise _invalid("INVALID_DATE")


def _hash_matches(doc, field):
    stored = doc.get(field)
    return isinstance(stored, str) and re.fullmatch(r"[a-f0-9]{64}", stored) is not None and hmac.compare_digest(
        stored, suite.sha256_canonical({key: val for key, val in doc.items() if key != field})
    )


def _seal(body):
    doc = json.loads(suite.canonical_json_str({**_FLAGS, **body}))
    doc["snapshot_sha256"] = suite.sha256_canonical(doc)
    _assert_viewer_safe(doc)
    return doc


def _signed_safe(doc, schemas):
    try:
        if not isinstance(doc, Mapping) or doc.get("schema") not in schemas:
            return False
        if any(doc.get(flag) is not value for flag, value in _FLAGS.items()):
            return False
        return _hash_matches(doc, "snapshot_sha256") and _assert_viewer_safe(doc) is None
    except (suite.RecorderError, ValueError, TypeError, RecursionError):
        return False


def verify_frontier_recorder_snapshot(snapshot):
    """Verify a frontier state document's schema, shadow flags, viewer safety and SHA-256."""
    return _signed_safe(snapshot, tuple(_SCHEMAS.values()))


def verify_frontier_recorder_record(record):
    """Verify a regular manifest and its payload, or an immutable weather journal event."""
    if _signed_safe(record, (_WEATHER_EVENT,)):
        return True
    try:
        if not suite.verify_record_manifest(record):
            return False
        payload = record.get("payload")
        return (verify_frontier_recorder_snapshot(payload)
                and record.get("data_contract") == payload["schema"]
                and record.get("snapshot_sha256") == payload["snapshot_sha256"]
                and _assert_viewer_safe(record) is None)
    except (suite.RecorderError, ValueError, TypeError, RecursionError):
        return False


def _local_path(directory, filename):
    if directory is None:
        return None
    path = Path(directory).absolute() / filename
    for part in (path, *path.parents):
        if part.name.lower() in {".git", "mainnet", "testnet"} or part.is_symlink() or getattr(part, "is_junction", lambda: False)():
            raise suite.RecorderSecurityError("LOCAL_PATH_REFUSED", "Unsafe frontier recorder path")
    return path


def _read_json(path):
    if path is None or not path.is_file():
        return None
    with path.open("rb") as handle:
        return suite.decode_json_strict(handle.read(suite.MAX_RESPONSE_BYTES + 1))


@contextmanager
def _publication_lock(path, timeout_s, dry_run):
    if path is None or dry_run:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    _local_path(path.parent, ".tape.lock")
    with writer_lock(path.parent, wait=timeout_s) as locked:
        if not locked:
            raise _invalid("PUBLICATION_LOCK_UNAVAILABLE")
        yield


def _last_manifest(path):
    if path is None or not path.is_file():
        return None
    with path.open("rb") as handle:
        end = handle.seek(0, 2)
        if not end:
            return None
        tail = b""
        cursor = end
        while cursor and b"\n" not in tail[:-1]:
            start = max(0, cursor - 65_536)
            handle.seek(start)
            tail = handle.read(cursor - start) + tail
            cursor = start
            if len(tail) > suite.MAX_RESPONSE_BYTES:
                raise _invalid("TAPE_LINE_TOO_LONG")
    if not tail.endswith(b"\n"):
        raise _invalid("TORN_TAPE_LINE")
    doc = suite.decode_json_strict(tail[:-1].rsplit(b"\n", 1)[-1])
    if not verify_frontier_recorder_record(doc):
        raise _invalid("UNVERIFIED_TAPE")
    return doc


class _Run:
    def __init__(self, name, transport, clock, out_dir, data_dir, timeout_s, dry_run):
        self.name = name
        self.transport = transport
        self.clock = clock
        self.timeout = suite._validate_timeout(timeout_s)
        self.dry_run = dry_run
        self.path = _local_path(out_dir, name + ".json")
        self.tape = _local_path(data_dir, _FILES[name] + ".jsonl")
        self.sources = {}

    def now(self):
        return suite._validate_clock_ms(self.clock())

    def issue(self, source, code):
        self.sources[source] = {"status": "UNAVAILABLE", "code": code}

    def capture(self, source, url, params, normalize):
        _validate_endpoint(url, params)
        try:
            response = self.transport(url, params, self.timeout)
            received = self.now()
            if isinstance(response, (str, bytes, bytearray)):
                response = suite.decode_json_strict(response)
            response = suite.sanitize_upstream_payload(response)
            value, source_time = normalize(response, received)
            self.sources[source] = {"status": "OK", **suite._clock_entry(
                source_time, received, clock_domain="source_event" if source_time else "receipt_only_untimestamped"
            )}
            return value
        except urllib.error.HTTPError as exc:
            self.issue(source, f"HTTP_{exc.code}")
            exc.close()
        except TimeoutError:
            self.issue(source, "TIMEOUT")
        except OSError:
            self.issue(source, "NETWORK_ERROR")
        except (http.client.HTTPException, ArithmeticError, TypeError, ValueError):
            self.issue(source, "INVALID_PUBLIC_RESPONSE")
        except suite.RecorderError as exc:
            code = exc.code
            self.issue(source, code if isinstance(code, str) and re.fullmatch(r"[A-Z0-9_]{1,64}", code) else "SOURCE_ERROR")
        return None

    def finish(self, body, *, now=None, weather_events=None):
        now = self.now() if now is None else now
        schema = _SCHEMAS[self.name]
        errors = [{"source": source, "code": row["code"]}
                  for source, row in self.sources.items() if row["status"] != "OK"]
        clocks = {source: {k: v for k, v in row.items() if k != "status"}
                  for source, row in self.sources.items() if row["status"] == "OK"}
        receipt = max((row["receipt_ts_ms"] for row in clocks.values()), default=now)
        latest_source = max((row["source_clock_ms"] for row in clocks.values() if row["source_clock_ms"]), default=None)
        status = ("PARTIAL" if errors else "OK") if body is not None else "DEGRADED"
        snapshot = None if body is None else _seal({
            "schema": schema, "data_origin": "live_public", "recorded_at_ms": now,
            "receipt_ts_ms": receipt, "source_clock_ms": latest_source,
            "clock_skew_ms": receipt - latest_source if latest_source is not None else None,
            "sources": self.sources, **body,
        })
        manifest = suite.build_record_manifest(
            recorder=self.name, status=status, data_contract=schema, recorded_at_ms=now,
            receipt_ts_ms=receipt, source_clock_ms=latest_source, source_clocks_by_feed=clocks,
            snapshot=snapshot, errors=errors,
        )
        _assert_viewer_safe(manifest)
        count = 0
        action = "dry_run" if self.dry_run else "not_written_degraded"
        if not self.dry_run and snapshot is not None and (self.tape is not None or self.path is not None):
            if weather_events is not None:
                for event in weather_events:
                    if self.tape is not None:
                        suite.append_jsonl_record(self.tape, event)
                        count += 1
                action = "written"
            else:
                with _publication_lock(self.tape or self.path, self.timeout, False):
                    last = _last_manifest(self.tape)
                    saved = _read_json(self.path) if last is None else last["payload"]
                    if verify_frontier_recorder_snapshot(saved) and saved["schema"] == schema and saved["recorded_at_ms"] >= now:
                        if saved["recorded_at_ms"] == now and last is not None and self.path is not None:
                            suite.write_json_atomic(self.path, saved)
                        action = "duplicate" if saved["recorded_at_ms"] == now else "older_observation"
                    else:
                        if self.tape is not None:
                            suite.append_jsonl_record(self.tape, manifest)
                            count = 1
                        if self.path is not None:
                            suite.write_json_atomic(self.path, snapshot)
                        action = "written"
            if weather_events is not None and self.path is not None:
                suite.write_json_atomic(self.path, snapshot)
        elif not self.dry_run and snapshot is not None:
            action = "not_configured"
        elif not self.dry_run and self.path is not None and self.path.is_file():
            action = "preserved_last_valid"
        return {
            "status": status, "valid": snapshot is not None, "action": action, "errors": errors,
            "snapshot": snapshot, "snapshot_sha256": manifest["snapshot_sha256"],
            "data_contract_sha256": manifest["data_contract_sha256"], "manifest": manifest,
            "jsonl_appended": bool(count), "jsonl_appended_count": count,
        }


def _average(values):
    return sum(values, Decimal(0)) / len(values)


def _median(values):
    ordered = sorted(values)
    n = len(ordered)
    return _average(ordered[(n - 1) // 2:n // 2 + 1])


def _deribit_index(doc, received):
    value = _number(_object(_object(doc).get("result")).get("index_price"), positive=True)
    return value, None


def _deribit_chain(doc, received, currency):
    rows = []
    seen = set()
    for raw in _rows(_object(doc).get("result")):
        name = raw.get("instrument_name")
        match = suite._DERIBIT_ANY_OPT_RE.fullmatch(name) if isinstance(name, str) else None
        if not match or match["cur"] not in {currency, currency + "_USDC"} or name in seen:
            raise _invalid("BAD_OPTION_INSTRUMENT")
        seen.add(name)
        expiry = suite._parse_deribit_expiry_ms(match["day"], match["mon"], match["yy"])
        if expiry <= received:
            continue
        stamp = raw.get("creation_timestamp")
        stamp = suite._validate_source_clock(_time_ms(stamp), received, source="deribit", max_age_ms=900_000) if stamp is not None else None
        bid, ask = (_number(raw[key]) if raw.get(key) is not None else None for key in ("bid_price", "ask_price"))
        if bid and ask and bid > ask:
            raise _invalid("CROSSED_OPTION_QUOTE")
        rows.append({
            "instrument": name, "expiry_ts_ms": expiry, "option_type": match["cp"],
            "quote_currency": "USDC" if match["cur"].endswith("_USDC") else currency,
            "strike_usd": _number(match["strike"].replace("d", "."), positive=True),
            "mark_iv_pct": _number(raw["mark_iv"]) if raw.get("mark_iv") is not None else None,
            "bid": bid, "ask": ask, "source_clock_ms": stamp,
        })
    if not rows:
        raise _invalid("NO_ACTIVE_OPTIONS")
    rows.sort(key=lambda row: (row["expiry_ts_ms"], row["strike_usd"], row["instrument"]))
    return rows, max((row["source_clock_ms"] for row in rows if row["source_clock_ms"]), default=None)


def _surface(currency, spot, chain, received):
    expiry_quotes = defaultdict(list)
    wings = []
    for row in chain:
        bid, ask = row["bid"], row["ask"]
        if not bid or not ask or not row["mark_iv_pct"]:
            continue
        distance = row["strike_usd"] / spot - 1
        expiry_quotes[row["expiry_ts_ms"]].append((distance, row))
        if row["option_type"] != "P" or not Decimal("-.15") <= distance <= Decimal("-.05"):
            continue
        spread = (ask - bid) / ((ask + bid) / 2) * _BPS
        if spread > 2_000:
            continue
        premium_usd = ask * spot if row["quote_currency"] == currency else ask
        days = Decimal(row["expiry_ts_ms"] - received) / _DAY_MS
        wings.append({
            "instrument": row["instrument"], "expiry_ts_ms": row["expiry_ts_ms"],
            "strike_usd": row["strike_usd"], "bid": bid, "ask": ask,
            "quote_currency": row["quote_currency"], "ask_premium_usd": premium_usd,
            "spread_bps": spread, "annualized_wing_drag_bps": premium_usd / spot * _BPS * 365 / days,
        })
    expiries = []
    for expiry, quotes in sorted(expiry_quotes.items()):
        nearest = min(abs(distance) for distance, _ in quotes)
        atm = _average([row["mark_iv_pct"] for distance, row in quotes if abs(distance) == nearest])
        puts = [row["mark_iv_pct"] for d, row in quotes if Decimal("-.15") <= d <= Decimal("-.05") and row["option_type"] == "P"]
        calls = [row["mark_iv_pct"] for d, row in quotes if Decimal(".05") <= d <= Decimal(".15") and row["option_type"] == "C"]
        expiries.append({"expiry_ts_ms": expiry, "atm_iv_pct": atm,
                         "skew_25d_proxy_iv_points": _median(puts) - _median(calls) if puts and calls else None})
    if not expiries:
        raise _invalid("NO_TWO_SIDED_OPTION_QUOTES")
    term = dict(zip(("front", "mid", "back"), (expiries[0], expiries[len(expiries) // 2], expiries[-1]))) if len(expiries) >= 3 else {
        "front": expiries[0], "mid": None, "back": expiries[-1] if len(expiries) > 1 else None,
    }
    skews = [row["skew_25d_proxy_iv_points"] for row in expiries if row["skew_25d_proxy_iv_points"] is not None]
    return {
        "index_price_usd": spot, "instrument_count": len(chain), "chain": chain,
        "expiries": expiries, "atm_term_structure": term,
        "term_slope_iv_points": expiries[-1]["atm_iv_pct"] - expiries[0]["atm_iv_pct"] if term["back"] else None,
        "skew_25d_proxy_iv_points": _median(skews) if skews else None,
        "cheapest_liquid_otm_put": min(wings, key=lambda row: (
            row["ask_premium_usd"], row["spread_bps"], row["annualized_wing_drag_bps"], row["instrument"],
        )) if wings else None,
    }


def record_deribit_options_surface(*, transport=default_frontier_public_transport, clock=suite.wall_clock_ms,
                                   out_dir=_STATE, data_dir=_TAPE, timeout_s=8.0, dry_run=False):
    """Record inverse BTC/ETH chains, quoted IV structure and a two-sided 5%-15% put wing."""
    run = _Run("deribit_options_live", transport, clock, out_dir, data_dir, timeout_s, dry_run)
    surfaces = {}
    with localcontext(suite._CTX):
        for currency in ("BTC", "ETH"):
            code = currency.lower()
            index = run.capture(f"deribit_{code}_index", DERIBIT_INDEX_URL, {"index_name": f"{code}_usd"}, _deribit_index)
            source = f"deribit_{code}_options"
            chain = run.capture(source, suite.DERIBIT_BOOK_SUMMARY_URL, {"currency": currency, "kind": "option"},
                                lambda doc, ts: _deribit_chain(doc, ts, currency))
            if index is not None and chain is not None:
                try:
                    surfaces[currency] = _surface(currency, index, chain, run.sources[source]["receipt_ts_ms"])
                except suite.RecorderDataError as exc:
                    run.issue(source, exc.code)
    return run.finish({"currencies": surfaces} if surfaces else None)

_PENDLE_ASSETS = frozenset({
    "USDC", "USDT", "DAI", "USDE", "SUSDE", "USDS", "SUSDS", "SDAI", "USDT0", "FDUSD",
    "GHO", "USDL", "USDC.E", "USD3", "REUSD", "SUSDX", "SIUSD", "SUSDFR", "SUSDAI", "USDAI",
    "ETH", "WETH", "STETH", "WSTETH", "RETH", "WEETH", "EETH", "OSETH", "EZETH", "SFRXETH",
})
_USDC_CONTRACTS = {
    "Ethereum": "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48",
    "Base": "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
    "Arbitrum": "0xaf88d065e77c8cc2239327c5edb3a432268e5831",
}
_HAIRCUT_BPS = {
    "aave-v3": 50, "morpho": 125, "ethena-usde": 250, "sky-lending": 100, "sdai": 100,
    "pendle": 200, "hyperliquid_hlp_vault": 350,
}


def _ranked_yield(provider, name, chain, rate, tvl, rate_kind, identity, *, source):
    haircut = _HAIRCUT_BPS[provider]
    if name in {"USDE", "SUSDE"}:
        haircut = max(haircut, 250)
    return {
        "provider": provider, "asset": name, "chain": chain, "yield_kind": rate_kind, "source": source,
        "measured_yield_bps": rate, "risk_haircut_bps": haircut,
        "net_measured_yield_bps": rate - haircut, "tvl_usd": tvl, "reference_sha256": identity,
    }


def _llama_yields(doc, received):
    result = {}
    for row in _rows(_object(doc).get("data")):
        project, chain = row.get("project"), row.get("chain")
        symbol = str(row.get("symbol", "")).upper()
        if (project, symbol) in {("ethena-usde", "SUSDE"), ("sky-lending", "SUSDS"),
                                 ("sky-lending", "SDAI"), ("sdai", "SDAI")}:
            provider, kind = project, "savings_apy"
        elif project == "aave-v3" and symbol in {"USDC", "USDT", "WETH", "WETH.E", "ETH"}:
            provider, kind = project, "lending_apy"
        elif project in {"morpho-blue", "morpho-v1", "morpho-vaults"} and (
            symbol == "USDC" or _USDC_CONTRACTS.get(chain) in {
                str(token).lower() for token in row.get("underlyingTokens") or []
            }
        ):
            provider, kind, symbol = "morpho", "lending_apy", "USDC"
        elif project in {"pendle", "pendle-v2"} and symbol in _PENDLE_ASSETS:
            meta = row.get("poolMeta")
            if not isinstance(meta, str) or not meta.startswith(("For buying PT-", "For buying YT-")):
                continue
            provider = "pendle"
            kind = "pt_fixed_apy" if meta.startswith("For buying PT-") else "yt_variable_apy"
        else:
            continue
        tvl = _number(row.get("tvlUsd"))
        if tvl < _MIN_TVL or row.get("apy") is None:
            continue
        identity = suite.sha256_canonical([provider, chain, symbol, row.get("pool"), kind])
        result[identity] = _ranked_yield(
            provider, symbol, _identifier(chain), _number(row["apy"], signed=True) * 100, tvl, kind, identity, source="defillama",
        )
    if not result:
        raise _invalid("NO_ELIGIBLE_YIELD_POOLS")
    return list(result.values()), None


def _pendle_list(doc, received, field):
    return _rows(_object(doc).get(field)), None


def _pendle_address(row):
    address = row.get("address")
    if not isinstance(address, str) or not _ADDRESS.fullmatch(address):
        raise _invalid("INVALID_PENDLE_MARKET_ID")
    return address.lower()


def _pendle_markets(run, chain):
    label = f"pendle_{chain}"
    active = run.capture(label, PENDLE_ACTIVE_URL.format(chain=chain), None,
                         lambda doc, ts: _pendle_list(doc, ts, "markets"))
    if active is None:
        return []
    try:
        eligible = {}
        for row in active:
            name = str(row.get("name") or "").upper()
            if name not in _PENDLE_ASSETS:
                continue
            expiry = _time_ms(row.get("expiry"))
            address = _pendle_address(row)
            if expiry > run.sources[label]["receipt_ts_ms"]:
                if address in eligible:
                    raise _invalid("DUPLICATE_PENDLE_MARKET")
                eligible[address] = row, name, expiry
        if not eligible:
            return []

        # The v1 active endpoint measures implied APY and liquidity but currently omits underlying APY.
        detail_label = label + "_details"
        needs_detail = {key for key, (row, _, _) in eligible.items()
                        if _object(row.get("details")).get("underlyingApy") is None}
        details = {}
        for skip in range(0, len(active), 100) if needs_detail else ():
            page = run.capture(detail_label, PENDLE_DETAILS_URL,
                               {"chainId": chain, "isActive": "true", "limit": 100, "skip": skip},
                               lambda doc, ts: _pendle_list(doc, ts, "results"))
            if page is None:
                break
            for row in page:
                if type(row.get("chainId")) is not int or row["chainId"] != chain:
                    raise _invalid("PENDLE_CHAIN_MISMATCH")
                details[_pendle_address(row)] = _object(row.get("details"))
            if needs_detail.issubset(details):
                break

        result = []
        for address, (row, name, expiry) in eligible.items():
            measured = row["details"]
            liquidity = _number(measured.get("liquidity"))
            if not liquidity:
                continue
            fixed = _number(measured.get("impliedApy"), signed=True)
            floating = measured.get("underlyingApy")
            if floating is None:
                floating = details.get(address, {}).get("underlyingApy")
            floating = _number(floating, signed=True) if floating is not None else None
            identity = suite.sha256_canonical([chain, address])
            result.append({
                "chain_id": chain, "asset": name, "market_ref_sha256": identity,
                "maturity_ts_ms": expiry, "days_to_maturity": Decimal(expiry - run.sources[label]["receipt_ts_ms"]) / _DAY_MS,
                "liquidity_usd": liquidity,
                "pt_implied_fixed_apy_pct": fixed * 100,
                "underlying_floating_apy_pct": floating * 100 if floating is not None else None,
                "fixed_vs_floating_spread_bps": (fixed - floating) * _BPS if floating is not None else None,
                "tvl_usd": _number(details[address]["totalTvl"]) if address in details
                    and details[address].get("totalTvl") is not None else None,
            })
        if any(row["fixed_vs_floating_spread_bps"] is None for row in result) and (
            detail_label not in run.sources or run.sources[detail_label]["status"] == "OK"
        ):
            run.issue(detail_label, "MISSING_UNDERLYING_APY")
        return result
    except suite.RecorderDataError as exc:
        run.issue(label, exc.code)
        return []


def _hlp_yield(doc, received):
    doc = _object(doc)
    if doc.get("vaultAddress", HLP_ADDRESS) != HLP_ADDRESS or doc.get("isClosed") is True:
        raise _invalid("INVALID_HLP_VAULT")
    apr = _number(doc.get("apr"), signed=True)
    tvl = doc.get("tvl")
    stamp = None
    if tvl is None:
        portfolio = doc.get("portfolio")
        if not isinstance(portfolio, list):
            raise _invalid("MISSING_HLP_PORTFOLIO")
        day = next((p[1] for p in portfolio if isinstance(p, list) and len(p) == 2 and p[0] == "day"), None)
        if day is None:
            raise _invalid("MISSING_HLP_DAY_PORTFOLIO")
        history = _object(day).get("accountValueHistory")
        if not isinstance(history, list) or not history or any(not isinstance(p, list) or len(p) != 2 for p in history):
            raise _invalid("MISSING_HLP_ACCOUNT_VALUE")
        stamp, tvl = max((_time_ms(point[0]), _number(point[1], positive=True)) for point in history)
        suite._validate_source_clock(stamp, received, source="hlp", max_age_ms=_DAY_MS)
    return {"vault": "hyperliquid_hlp_vault", "apr_pct": apr * 100, "tvl_usd": _number(tvl, positive=True)}, stamp


def record_defi_fixed_and_vault_yields(*, transport=default_frontier_public_transport, clock=suite.wall_clock_ms,
                                       out_dir=_STATE, data_dir=_TAPE, timeout_s=8.0, dry_run=False):
    """Rank observed annual yield after fixed research haircuts, with APR/APY labels."""
    run = _Run("defi_yields_pendle_live", transport, clock, out_dir, data_dir, timeout_s, dry_run)
    with localcontext(suite._CTX):
        table = run.capture("defillama_yields", suite.DEFILLAMA_YIELDS_URL, None, _llama_yields) or []
        markets = [row for chain in (1, 42161) for row in _pendle_markets(run, chain)]
        spreads = [row["fixed_vs_floating_spread_bps"] for row in markets if row["fixed_vs_floating_spread_bps"] is not None]
        # Llama and direct Pendle observations carry separate provenance.
        for row in markets:
            chain = "Ethereum" if row["chain_id"] == 1 else "Arbitrum"
            tvl = row["tvl_usd"] if row["tvl_usd"] is not None else row["liquidity_usd"]
            if tvl >= _MIN_TVL:
                table.append(_ranked_yield("pendle", row["asset"], chain, row["pt_implied_fixed_apy_pct"] * 100,
                                           tvl, "pt_fixed_apy", row["market_ref_sha256"], source="pendle"))
        hlp = run.capture("hyperliquid_hlp_vault", suite.HL_INFO_URL,
                          {"type": "vaultDetails", "vaultAddress": HLP_ADDRESS}, _hlp_yield)
        if hlp is not None:
            table.append(_ranked_yield("hyperliquid_hlp_vault", "USDC", "Hyperliquid", hlp["apr_pct"] * 100,
                                       hlp["tvl_usd"], "vault_apr", None, source="hyperliquid"))
        table.sort(key=lambda row: (-row["net_measured_yield_bps"], row["provider"], row["chain"], row["asset"], row["reference_sha256"] or ""))
        markets.sort(key=lambda row: (row["chain_id"], row["maturity_ts_ms"], row["market_ref_sha256"]))
        return run.finish({
            "ranked_measured_yields": table, "pendle_markets": markets, "hyperliquid_hlp_vault": hlp,
            "f05_spread_summary": {"market_count": len(markets), "measured_spread_count": len(spreads),
                                   "median_fixed_vs_floating_bps": _median(spreads) if spreads else None},
        } if table or markets else None)


_STABLE_IDS = {"USDC": "2", "USDT": "1", "USDe": "146", "USDS": "209", "DAI": "5", "FDUSD": "119"}


def _stablecoins(doc, received):
    price_by_id, seen = {}, set()
    tracked = {value: key for key, value in _STABLE_IDS.items()}
    for row in _rows(_object(doc).get("peggedAssets")):
        asset = tracked.get(str(row.get("id")))
        if asset is None:
            continue
        if asset in seen or str(row.get("symbol")).upper() != asset.upper() or row.get("pegType", "peggedUSD") != "peggedUSD":
            raise _invalid("AMBIGUOUS_STABLECOIN")
        seen.add(asset)
        if row.get("price") is not None:
            price_by_id[asset] = _number(row["price"], positive=True)
    if not price_by_id:
        raise _invalid("NO_TRACKED_STABLECOINS")
    return price_by_id, None


def _upbit(doc, received):
    prices, times = {}, []
    for row in _rows(doc):
        market = row.get("market")
        if market not in {"KRW-BTC", "KRW-USDT"} or market in prices:
            raise _invalid("UNEXPECTED_UPBIT_TICKER")
        ts = row.get("trade_timestamp") or row.get("timestamp")
        if ts is not None:
            times.append(suite._validate_source_clock(_time_ms(ts), received, source="upbit", max_age_ms=300_000))
        prices[market] = _number(row.get("trade_price"), positive=True)
    if len(prices) != 2:
        raise _invalid("MISSING_UPBIT_TICKER")
    return prices, max(times, default=None)


def _coinbase(doc, received):
    obj = _object(_object(doc).get("data"))
    if obj.get("base") != "BTC" or obj.get("currency") != "USD":
        raise _invalid("WRONG_BTC_USD_REFERENCE")
    return _number(obj.get("amount"), positive=True), None


def _binance(doc, received):
    row = _object(doc)
    if row.get("symbol") != "BTCUSDT":
        raise _invalid("WRONG_BTC_USDT_REFERENCE")
    return _number(row.get("price"), positive=True), None


def _saved_kimchi(run, out_dir, now):
    source = "saved_venue_measurements"
    try:
        doc = _read_json(_local_path(out_dir, "venue_measurements.json"))
        if (not isinstance(doc, Mapping) or doc.get("schema") != "apex.venue_measurements_live.v1"
                or not _hash_matches(doc, "snapshot_sha256")):
            raise _invalid("UNVERIFIED_VENUE_MEASUREMENTS")
        row = _object(doc.get("upbit_kimchi"))
        if row.get("available") is not True or row.get("data_origin") != "live_public":
            raise _invalid("NO_LIVE_VENUE_MEASUREMENT")
        stamp = _time_ms(row.get("hour_utc") + "Z" if isinstance(row.get("hour_utc"), str)
                         and len(row["hour_utc"]) == 19 else row.get("hour_utc"))
        suite._validate_source_clock(stamp, now, source=source, max_age_ms=3 * _HOUR_MS)
        result = {"reference": source, "measured_at_ms": stamp,
                  "premium_bps": _number(row.get("premium_bp"), signed=True)}
        run.sources[source] = {"status": "OK", **suite._clock_entry(stamp, now, clock_domain="source_event")}
        return result
    except (suite.RecorderError, OSError) as exc:
        run.issue(source, exc.code if isinstance(exc, suite.RecorderError) else "LOCAL_READ_ERROR")
        return None


def record_stable_depeg_and_kimchi_episodes(*, transport=default_frontier_public_transport, clock=suite.wall_clock_ms,
                                           out_dir=_STATE, data_dir=_TAPE, timeout_s=8.0, dry_run=False):
    """Record exact USD peg deviations and the Upbit BTC premium through the KRW/USDT cross."""
    run = _Run("stable_depeg_kimchi_live", transport, clock, out_dir, data_dir, timeout_s, dry_run)
    with localcontext(suite._CTX):
        stables = run.capture("defillama_stablecoins", suite.DEFILLAMA_STABLECOINS_URL, {"includePrices": "true"}, _stablecoins)
        if stables is None:
            return run.finish(None)
        missing = [asset for asset in _STABLE_IDS if asset not in stables]
        if missing:
            run.issue("stablecoin_coverage", "MISSING_STABLECOIN_PRICES")
        prices = run.capture("upbit_ticker", suite.UPBIT_TICKER_URL, {"markets": "KRW-BTC,KRW-USDT"}, _upbit)
        kimchi = None
        if prices is not None and "USDT" in stables:
            reference = "coinbase_btc_usd"
            btc_usd = run.capture(reference, COINBASE_BTC_USD_URL, None, _coinbase)
            if btc_usd is None:
                reference = "binance_btc_usdt"
                btc_usdt = run.capture(reference, suite.BINANCE_SPOT_TICKER_URL, {"symbol": "BTCUSDT"}, _binance)
                btc_usd = btc_usdt * stables["USDT"] if btc_usdt is not None else None
            if btc_usd is not None:
                implied_krw_per_usd = prices["KRW-USDT"] / stables["USDT"]
                kimchi = {
                    "reference": reference, "fx_method": "upbit_usdt_implied_krw_per_usd",
                    "upbit_btc_krw": prices["KRW-BTC"], "upbit_usdt_krw": prices["KRW-USDT"],
                    "implied_krw_per_usd": implied_krw_per_usd, "reference_btc_usd": btc_usd,
                    "premium_bps": (prices["KRW-BTC"] * stables["USDT"] / (prices["KRW-USDT"] * btc_usd) - 1) * _BPS,
                }
        if kimchi is None:
            kimchi = _saved_kimchi(run, out_dir, run.now())
        pegs = []
        for asset, price in sorted(stables.items()):
            deviation = (price - 1) * _BPS
            pegs.append({"asset": asset, "price_usd": price, "peg_deviation_bps": deviation,
                         "depeg_episode": abs(deviation) >= 25})
        return run.finish({"depeg_threshold_bps": 25, "stablecoins": pegs, "unobserved_stablecoins": missing,
                           "depeg_assets": [row["asset"] for row in pegs if row["depeg_episode"]], "kimchi": kimchi})

_WEATHER_SNAPSHOT_SCHEMA = "apex.weather_markets.i2.v1"
_RESOLVED = {"RESOLVED_YES": 1, "RESOLVED_NO": 0}


def _probability(value):
    p = _number(value)
    if p > 1:
        raise _invalid("OUT_OF_RANGE_PROBABILITY")
    return p


def _weather_key(row):
    return (row["market_id"], row["target_date"])


def _weather_hour_key(row):
    return (*_weather_key(row), row["snapshot_hour_utc"])


def _has_offline_weather_origin(doc, out_dir, state_path):
    origin = doc.get("data_origin")
    if origin is not None and origin != "live_public":
        return True
    sidecar = _read_json(_local_path(out_dir, "intel_snapshot_provenance.json"))
    if not isinstance(sidecar, Mapping) or sidecar.get("schema") != "apex.intel_snapshot_provenance.v1":
        return False
    entry = _object(sidecar.get("feeds", {})).get("weather_markets")
    if not isinstance(entry, Mapping) or entry.get("wire_sha256") is None:
        return False
    raw = state_path.read_text(encoding="utf-8")
    return (hashlib.sha256(raw.encode("utf-8")).hexdigest() == entry["wire_sha256"]
            and entry.get("origin") in {"offline_fixture", "offline_sample"})


def _weather_predictions(doc, now):
    if (not isinstance(doc, Mapping) or doc.get("schema") != _WEATHER_SNAPSHOT_SCHEMA
            or not weather_markets.verify_weather_snapshot(doc)):
        raise _invalid("UNVERIFIED_WEATHER_SNAPSHOT")
    observed = _time_ms(doc.get("decision_ts_ms"))
    suite._validate_source_clock(observed, now, source="weather_markets", max_age_ms=6 * _HOUR_MS)
    result = {}
    for group in _rows(doc.get("markets")):
        if not weather_markets.verify_weather_snapshot(group):
            raise _invalid("UNVERIFIED_WEATHER_MARKET")
        venue = _identifier(group.get("venue"))
        if venue not in {"polymarket", "kalshi"}:
            raise _invalid("UNKNOWN_WEATHER_VENUE")
        parent = _identifier(group.get("market_id"))
        target = _date(group.get("target_date_utc"))
        model_ts = _time_ms(group.get("decision_ts_ms"))
        settle = _time_ms(group.get("settlement_ts_ms"))
        suite._validate_source_clock(model_ts, observed, source="weather_market", max_age_ms=6 * _HOUR_MS)
        if model_ts >= settle:
            raise _invalid("POST_SETTLEMENT_WEATHER_FORECAST")
        for row in _rows(group.get("bucket_evaluations")):
            contract = _identifier(row.get("bucket_id"))
            # Synthetic IDs from old sealed producers can still be scored via trusted
            # supplied outcomes. Only actual exchange IDs go into public requests.
            market_id = f"{venue}:{contract}" if _exchange_id(venue, contract) else f"{venue}:{parent}:{contract}"
            market_id = _identifier(market_id)
            model, ask = _probability(row.get("p_ens")), _probability(row.get("yes_ask"))
            if ask == suite._CONSERVATIVE_EMPTY_ASK:
                ask = None
            event = _seal({
                "schema": _WEATHER_EVENT, "event": "FORECAST", "venue": venue,
                "market_id": market_id, "parent_market_id": parent, "contract_id": contract,
                "target_date": target, "settlement_ts_ms": settle, "snapshot_ts_ms": model_ts,
                "snapshot_hour_utc": datetime.fromtimestamp(model_ts // _HOUR_MS * 3600, timezone.utc).strftime("%Y-%m-%dT%H:00:00Z"),
                "p_model": model, "p_market": ask, "edge_bps": (model - ask) * _BPS if ask is not None else None,
                "resolution_status": "OPEN",
            })
            key = _weather_hour_key(event)
            if key in result:
                raise _invalid("DUPLICATE_WEATHER_MARKET")
            result[key] = event
    return list(result.values()), observed


def _weather_history(path):
    forecasts, resolutions = {}, {}
    if path is None or not path.is_file():
        return forecasts, resolutions
    with path.open("rb") as handle:
        while line := handle.readline(suite.MAX_RESPONSE_BYTES + 1):
            if not line.endswith(b"\n"):
                raise _invalid("TORN_WEATHER_JOURNAL")
            row = _object(suite.decode_json_strict(line))
            if not _signed_safe(row, (_WEATHER_EVENT,)):
                raise _invalid("UNVERIFIED_WEATHER_JOURNAL")
            if row.get("event") == "FORECAST" and row.get("resolution_status") == "OPEN":
                key = _weather_hour_key(row)
                if key in forecasts or _weather_key(row) in resolutions:
                    raise _invalid("INCONSISTENT_WEATHER_JOURNAL")
                forecasts[key] = row
            elif row.get("event") == "RESOLUTION" and row.get("resolution_status") in _RESOLVED:
                key = _weather_key(row)
                if key in resolutions:
                    raise _invalid("INCONSISTENT_WEATHER_JOURNAL")
                resolutions[key] = row
            else:
                raise _invalid("INVALID_WEATHER_JOURNAL_EVENT")
    return forecasts, resolutions


def _earliest_weather_forecasts(forecasts):
    earliest = {}
    for row in sorted(forecasts, key=lambda row: row["snapshot_ts_ms"]):
        earliest.setdefault(_weather_key(row), row)
    return earliest


def reconcile_resolved_weather_markets(forecasts, official_outcomes, *, now_ms):
    """Build immutable settlement records from matched official binary outcomes.

    Outcomes carry market_id, target_date, resolution_status and resolved_at_ms.
    The recorder only creates events for previously observed, settled contracts.
    """
    now_ms = suite._validate_clock_ms(now_ms)
    open_markets = _earliest_weather_forecasts(forecasts)
    events = {}
    for raw in official_outcomes:
        row = _object(raw)
        key = (_identifier(row.get("market_id")), _date(row.get("target_date")))
        if key not in open_markets:
            continue
        forecast = open_markets[key]
        status = row.get("resolution_status")
        resolved_at = _time_ms(row.get("resolved_at_ms"))
        if status not in _RESOLVED or not forecast["settlement_ts_ms"] <= resolved_at <= now_ms:
            raise _invalid("INVALID_OFFICIAL_WEATHER_OUTCOME")
        if key in events and events[key]["resolution_status"] != status:
            raise _invalid("CONFLICTING_OFFICIAL_WEATHER_OUTCOMES")
        events[key] = _seal({
            "schema": _WEATHER_EVENT, "event": "RESOLUTION",
            "market_id": key[0], "target_date": key[1], "venue": forecast["venue"],
            "resolved_at_ms": resolved_at, "resolution_status": status,
        })
    return [events[key] for key in sorted(events)]


def _exchange_id(venue, contract):
    return re.fullmatch(r"[0-9]{1,20}" if venue == "polymarket" else r"[A-Z0-9]+(?:-[A-Z0-9.]+){2,4}", contract) is not None


def _venue_outcomes(doc, received, venue, requested):
    raw_rows = doc if venue == "polymarket" else _object(doc).get("markets")
    outcomes, returned = [], set()
    for row in _rows(raw_rows, allow_empty=True):
        contract = str(row.get("id" if venue == "polymarket" else "ticker"))
        if contract not in requested or contract in returned:
            raise _invalid("UNEXPECTED_RESOLUTION_CONTRACT")
        returned.add(contract)
        if venue == "kalshi":
            status, result = row.get("status"), row.get("result")
            if status not in {"finalized", "settled"} or result not in {"yes", "no"}:
                continue
            stamp = _time_ms(row["settlement_ts"]) if row.get("settlement_ts") else received
            yes = result == "yes"
        else:
            if row.get("closed") is not True or row.get("umaResolutionStatus") != "resolved":
                continue
            names, prices = (suite.decode_json_strict(row[k]) if isinstance(row.get(k), str) else row.get(k)
                             for k in ("outcomes", "outcomePrices"))
            if not isinstance(names, list) or not isinstance(prices, list) or len(names) != 2 or len(prices) != 2:
                raise _invalid("INVALID_POLYMARKET_RESOLUTION")
            if sorted(str(name) for name in names) != ["No", "Yes"]:
                raise _invalid("INVALID_POLYMARKET_OUTCOMES")
            payout = dict(zip(names, map(_probability, prices)))
            if set(payout) != {"Yes", "No"} or set(payout.values()) != {Decimal(0), Decimal(1)}:
                raise _invalid("NON_BINARY_POLYMARKET_SETTLEMENT")
            yes, stamp = payout["Yes"] == 1, received
        market = requested[contract]
        # The actual settlement can precede the forecast's estimated settlement clock.
        # We only poll after that estimate, and record the venue-confirmed observation
        # time when the supplied timestamp would predate the estimate.
        stamp = max(stamp, market["settlement_ts_ms"])
        outcomes.append({"market_id": market["market_id"], "target_date": market["target_date"],
                         "resolution_status": "RESOLVED_YES" if yes else "RESOLVED_NO", "resolved_at_ms": stamp})
    return (outcomes, returned), None


def _fetch_weather_outcomes(run, forecasts, resolved, now):
    candidates = defaultdict(dict)
    for key, row in _earliest_weather_forecasts(forecasts).items():
        venue, contract = row["venue"], row["contract_id"]
        if key not in resolved and row["settlement_ts_ms"] <= now and _exchange_id(venue, contract):
            candidates[venue][contract] = row
    result = []
    for venue, markets in sorted(candidates.items()):
        ids = sorted(markets)
        for batch_number, start in enumerate(range(0, len(ids), 30), 1):
            batch = ids[start:start + 30]
            requested = {contract: markets[contract] for contract in batch}
            label = f"{venue}_resolution_{batch_number}"
            if venue == "polymarket":
                url, params = POLYMARKET_RESOLUTION_URL, {"id": batch, "closed": "true", "limit": len(batch)}
            else:
                url, params = KALSHI_RESOLUTION_URL, {"tickers": ",".join(batch)}
            captured = run.capture(label, url, params, lambda doc, ts: _venue_outcomes(doc, ts, venue, requested))
            if captured is not None:
                outcomes, _ = captured
                result.extend(outcomes)
    return result


def _calibration(forecasts, resolutions):
    brier, log_loss, predicted, realized = [], [], [], []
    buckets = defaultdict(list)
    for key, row in _earliest_weather_forecasts(forecasts).items():
        if key not in resolutions:
            continue
        p = _probability(row["p_model"])
        outcome = Decimal(_RESOLVED[resolutions[key]["resolution_status"]])
        brier.append((p - outcome) ** 2)
        assigned = p if outcome == 1 else 1 - p
        log_loss.append(-max(assigned, Decimal("1e-15")).ln())
        if row["p_market"] is not None:
            q = _probability(row["p_market"])
            predicted.append((p - q) * _BPS)
            realized.append((outcome - q) * _BPS)
        buckets[min(9, int(p * 10))].append((p, outcome))
    count = len(brier)
    bins = [{"bin": n, "count": len(rows), "mean_forecast": _average([x[0] for x in rows]),
             "observed_frequency": _average([x[1] for x in rows])} for n, rows in sorted(buckets.items())]
    ece = sum(row["count"] * abs(row["mean_forecast"] - row["observed_frequency"]) for row in bins) / count if count else None
    return {
        "resolved_count": count,
        "brier_score": _average(brier) if count else None,
        "log_loss": _average(log_loss) if count else None,
        "log_loss_probability_floor": Decimal("1e-15"),
        "ece": ece, "calibration_bins": bins,
        "priced_resolution_count": len(realized),
        "predicted_edge_bps": _average(predicted) if predicted else None,
        "realized_edge_bps": _average(realized) if realized else None,
        "realized_minus_predicted_edge_bps": _average(realized) - _average(predicted) if realized else None,
        "sample_policy": "earliest_pre_settlement_forecast_per_binary_contract",
    }


def _current_weather(run, out_dir):
    source = "saved_weather_markets"
    try:
        path = _local_path(out_dir, "weather_markets.json")
        doc = _read_json(path)
        if doc is not None and not _has_offline_weather_origin(_object(doc), out_dir, path):
            now = run.now()
            forecasts, stamp = _weather_predictions(doc, now)
            run.sources[source] = {"status": "OK", **suite._clock_entry(stamp, now, clock_domain="source_event")}
            return forecasts
    except (suite.RecorderError, weather_markets.WeatherMarketValidationError, OSError):
        run.issue(source, "INVALID_SAVED_WEATHER")
    source = "live_weather_markets"
    try:
        report = suite.record_weather_markets(transport=run.transport, clock=run.clock, timeout_s=run.timeout,
                                              out_dir=None, data_dir=None, dry_run=True)
        now = run.now()
        forecasts, stamp = _weather_predictions(report.get("snapshot"), now)
        run.sources[source] = {"status": "OK", **suite._clock_entry(stamp, now, clock_domain="source_event")}
        return forecasts
    except (suite.RecorderError, weather_markets.WeatherMarketValidationError, OSError):
        run.issue(source, "NO_VERIFIED_LIVE_WEATHER")
        return []


def record_prediction_weather_calibration(*, transport=default_frontier_public_transport, clock=suite.wall_clock_ms,
                                          out_dir=_STATE, data_dir=_TAPE, timeout_s=8.0, dry_run=False,
                                          official_outcomes=()):
    """Journal each weather binary contract once per hour, then reconcile official outcomes."""
    run = _Run("prediction_weather_calibration", transport, clock, out_dir, data_dir, timeout_s, dry_run)
    with localcontext(suite._CTX):
        current = _current_weather(run, out_dir)
        with _publication_lock(run.tape or run.path, run.timeout, dry_run):
            try:
                forecasts, resolved = _weather_history(run.tape)
                earliest = _earliest_weather_forecasts(forecasts.values())
                if not resolved.keys() <= earliest.keys():
                    raise _invalid("UNMATCHED_WEATHER_HISTORY_RESOLUTION")
            except (suite.RecorderError, OSError, KeyError):
                run.issue("weather_journal", "INVALID_WEATHER_JOURNAL")
                return run.finish(None)
            new = []
            for row in current:
                key = _weather_hour_key(row)
                if key not in forecasts and _weather_key(row) not in resolved:
                    new.append(row)
                    forecasts[key] = row
            if not forecasts:
                return run.finish(None)
            raw = list(official_outcomes) + _fetch_weather_outcomes(run, forecasts.values(), resolved, run.now())
            now = run.now()
            try:
                outcomes = reconcile_resolved_weather_markets(forecasts.values(), raw, now_ms=now)
                if any(_weather_key(row) in resolved
                       and resolved[_weather_key(row)]["resolution_status"] != row["resolution_status"] for row in outcomes):
                    raise _invalid("CONFLICTING_OFFICIAL_WEATHER_OUTCOMES")
            except suite.RecorderDataError as exc:
                run.issue("weather_resolution", exc.code)
                return run.finish(None, now=now)
            for row in outcomes:
                key = _weather_key(row)
                if key not in resolved:
                    resolved[key] = row
                    new.append(row)
            most_recent = {}
            for row in sorted(forecasts.values(), key=lambda row: row["snapshot_ts_ms"]):
                most_recent[_weather_key(row)] = row
            markets = []
            for key, row in sorted(most_recent.items()):
                state = {field: row[field] for field in (
                    "market_id", "target_date", "snapshot_hour_utc", "venue", "p_model", "p_market", "edge_bps",
                )}
                state["resolution_status"] = resolved[key]["resolution_status"] if key in resolved else "OPEN"
                markets.append(state)
            return run.finish({
                "market_count": len(markets), "forecast_count": len(forecasts),
                "open_count": len(markets) - len(resolved), "markets": markets,
                **_calibration(forecasts.values(), resolved),
            }, now=now, weather_events=new)


_RECORDERS = {
    "deribit": record_deribit_options_surface,
    "defi": record_defi_fixed_and_vault_yields,
    "weather": record_prediction_weather_calibration,
    "stable": record_stable_depeg_and_kimchi_episodes,
}


def record_all_frontier_public_feeds(*, transport=default_frontier_public_transport, clock=suite.wall_clock_ms,
                                    out_dir=_STATE, data_dir=_TAPE, timeout_s=8.0, dry_run=False):
    """Run all four frontier recorders with the same transport and local recording roots."""
    return {name: record(transport=transport, clock=clock, out_dir=out_dir, data_dir=data_dir,
                         timeout_s=timeout_s, dry_run=dry_run) for name, record in _RECORDERS.items()}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--feed", action="append", choices=_RECORDERS, help="Select a feed. Default is all.")
    parser.add_argument("--out-dir", type=Path, default=_STATE)
    parser.add_argument("--data-dir", type=Path, default=_TAPE)
    parser.add_argument("--timeout-s", type=float, default=8)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    report = {}
    for name in dict.fromkeys(args.feed or _RECORDERS):
        result = _RECORDERS[name](out_dir=args.out_dir, data_dir=args.data_dir, timeout_s=args.timeout_s, dry_run=args.dry_run)
        report[name] = {k: result[k] for k in ("status", "action", "errors", "snapshot_sha256", "jsonl_appended_count")}
        doc = result["snapshot"] or {}
        if name == "deribit":
            report[name]["instrument_counts"] = {asset: row["instrument_count"] for asset, row in doc.get("currencies", {}).items()}
        elif name == "defi":
            report[name]["ranked_yield_count"] = len(doc.get("ranked_measured_yields", []))
            report[name]["pendle_spread_summary"] = doc.get("f05_spread_summary")
            report[name]["hlp"] = doc.get("hyperliquid_hlp_vault")
        elif name == "weather":
            report[name]["resolved_count"] = doc.get("resolved_count")
        else:
            report[name]["stablecoin_count"] = len(doc.get("stablecoins", []))
            report[name]["kimchi_available"] = doc.get("kimchi") is not None
    print(json.dumps(report, sort_keys=True, indent=2))
    return int(any(row["status"] == "DEGRADED" for row in report.values()))


if __name__ == "__main__":
    raise SystemExit(main())
