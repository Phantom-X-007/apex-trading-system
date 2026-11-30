"""Public, paper-only cross-venue telemetry. Run with python -m apex.telemetry_spine.

Funding spreads are Hyperliquid minus CEX. Annualized rates are simple 365-day
fractions. Price spreads are Binance mark over Hyperliquid mark, less the
concurrent USDCUSDT spot basis. None of these spreads models an executable fill.

When Binance futures (fapi.binance.com) is unreachable from this host at the transport
layer (DNS/TLS hostname mismatch, geo block, timeout), the allowlisted public Bybit v5
linear and OKX v5 funding feeds serve as the CEX comparison instead. The snapshot then
carries a `cex_fallback` record and Bybit-mark `fallback_basis_adjusted_spreads`; Bybit
or OKX values are never written into Binance-labelled fields.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import time
from decimal import Context, Decimal, InvalidOperation, localcontext
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.telemetry_spine.v1"

HL_INFO = "https://api.hyperliquid.xyz/info"
BINANCE_FUTURES = "https://fapi.binance.com/fapi/v1"
BINANCE_SPOT_BOOK = "https://api.binance.com/api/v3/ticker/bookTicker"
BYBIT_TICKERS = "https://api.bybit.com/v5/market/tickers"
OKX_FUNDING = "https://www.okx.com/api/v5/public/funding-rate"
# Public, read-only market-data hosts this module may contact (SSRF allowlist).
PUBLIC_HOSTS = frozenset({
    "api.hyperliquid.xyz", "fapi.binance.com", "api.binance.com", "api.bybit.com", "www.okx.com",
})
_HOUR_MS = 3_600_000
USER_AGENT = "apex-public-feeds/1"
HIP3_DEXES = ("xyz", "io", "para")
TIMEOUT_SECONDS = 6
BP = Decimal("10000")
HOURS_PER_YEAR = Decimal("8760")
HL_PIN_1H = Decimal("0.0045")
MIN_HIP3_OI_USD = Decimal("500000")
CALCULATION_CONTEXT = Context(prec=40)


def _decimal(value, field: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValueError(f"{field} must be a finite decimal")
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"{field} must be a finite decimal") from exc
    if not number.is_finite():
        raise ValueError(f"{field} must be a finite decimal")
    return number


def _positive(value, field: str) -> Decimal:
    number = _decimal(value, field)
    if number <= 0:
        raise ValueError(f"{field} must be positive")
    return number


def _cex_funding(hl_rate: Decimal, rate, interval_hours) -> dict:
    rate = _decimal(rate, "CEX funding rate")
    hours = _positive(interval_hours, "CEX funding interval hours")
    rate_1h = rate / hours
    spread = hl_rate - rate_1h
    return {
        "rate": rate,
        "interval_hours": hours,
        "rate_1h": rate_1h,
        "rate_annualized": rate_1h * HOURS_PER_YEAR,
        "spread_bp_h": spread * BP,
        "spread_annualized": spread * HOURS_PER_YEAR,
    }


def compute_funding_spreads(
    hl_1h, binance_rate=None, *, binance_interval_hours=8, bybit_rate=None, bybit_interval_hours=8,
) -> dict:
    """Compare hourly Hyperliquid funding with any supplied CEX prints."""
    with localcontext(CALCULATION_CONTEXT):
        hl_rate = _decimal(hl_1h, "Hyperliquid hourly funding rate")
        result = {
            "hl_rate_1h": hl_rate,
            "hl_rate_annualized": hl_rate * HOURS_PER_YEAR,
            "hl_cap_pin": hl_rate.copy_abs() >= HL_PIN_1H,
        }
        if binance_rate is not None:
            result["binance"] = _cex_funding(hl_rate, binance_rate, binance_interval_hours)
        if bybit_rate is not None:
            result["bybit"] = _cex_funding(hl_rate, bybit_rate, bybit_interval_hours)
        return result


def _peg_mid(value) -> Decimal:
    mid = _decimal(value, "USDCUSDT mid")
    if not Decimal("0.90") <= mid <= Decimal("1.10"):
        raise ValueError("USDCUSDT mid outside [0.90, 1.10]")
    return mid


def compute_basis_adjusted_spread(hl_price, binance_price, usdc_usdt_mid) -> dict:
    """Subtract the USDT-per-USDC basis from the Binance-over-HL raw basis."""
    with localcontext(CALCULATION_CONTEXT):
        hl_price = _positive(hl_price, "Hyperliquid mark")
        binance_price = _positive(binance_price, "Binance mark")
        mid = _peg_mid(usdc_usdt_mid)
        raw_bp = (binance_price - hl_price) / hl_price * BP
        basis_bp = (mid - 1) * BP
        return {
            "hl_mark_usdc": hl_price,
            "binance_mark_usdt": binance_price,
            "raw_bp": raw_bp,
            "usdc_usdt_basis_bp": basis_bp,
            "adjusted_bp": raw_bp - basis_bp,
        }


def _index_rows(rows, name_key: str) -> dict:
    if not isinstance(rows, list):
        raise ValueError("expected market rows")
    indexed = {}
    for row in rows:
        name = row.get(name_key) if isinstance(row, dict) else None
        if not isinstance(name, str) or not name or name in indexed:
            raise ValueError("missing or duplicate market name")
        indexed[name] = row
    return indexed


def _hl_contexts(payload) -> dict:
    meta, contexts = payload
    universe = meta["universe"]
    if not isinstance(contexts, list) or len(universe) != len(contexts):
        raise ValueError("Hyperliquid universe/context size mismatch")
    names = _index_rows(universe, "name")
    return {
        name: context
        for (name, market), context in zip(names.items(), contexts, strict=True)
        if market.get("isDelisted") is not True
    }


def _capture(errors: list, source: str, read, *, coin: str | None = None):
    try:
        return read()
    except Exception as exc:
        error = {"source": source, "error": type(exc).__name__}
        if coin is not None:
            error["coin"] = coin
        errors.append(error)
        return None


def _hip3_market(dex: str, coin: str, context: dict) -> dict:
    oi = _decimal(context["openInterest"], "open interest")
    if oi < 0:
        raise ValueError("open interest must be nonnegative")
    if not oi:
        return {"oi_usd": Decimal(0)}
    mark = _positive(context["markPx"], "mark price")
    oracle = _positive(context["oraclePx"], "oracle price")
    return {
        "dex": dex,
        "coin": coin,
        "mark_px": mark,
        "oracle_px": oracle,
        "oi_usd": oi * mark,
        "dislocation_bp": (mark - oracle) / oracle * BP,
    }


def scan_hip3_dislocations(dex_contexts: dict, *, min_oi_usd=MIN_HIP3_OI_USD) -> dict:
    """Scan Hyperliquid context replies keyed by DEX, including off-hours."""
    markets, dead_dexes, errors = [], [], []
    threshold = _decimal(min_oi_usd, "minimum open interest")
    if threshold < 0:
        raise ValueError("minimum open interest must be nonnegative")
    with localcontext(CALCULATION_CONTEXT):
        for dex, payload in sorted(dex_contexts.items()):
            source = f"hip3:{dex}"
            contexts = _capture(errors, source, lambda: _hl_contexts(payload))
            if not contexts:
                continue
            zero_oi = 0
            for coin, context in sorted(contexts.items()):
                market = _capture(errors, source, lambda: _hip3_market(dex, coin, context), coin=coin)
                if market is None:
                    continue
                if "dislocation_bp" not in market:
                    zero_oi += 1
                elif market["oi_usd"] >= threshold:
                    markets.append(market)
            if zero_oi == len(contexts):
                dead_dexes.append(dex)
    markets.sort(key=lambda row: (row["dislocation_bp"].copy_abs().copy_negate(), row["dex"], row["coin"]))
    return {"markets": markets, "dead_dexes": dead_dexes, "errors": errors}


def _check_public_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in PUBLIC_HOSTS or parts.username or parts.password:
        raise ValueError("refused non-allowlisted telemetry host")


def _get(url: str, *, params: dict, timeout: int):
    _check_public_url(url)
    if params:
        url = f"{url}?{urlencode(params)}"
    # Generic client name (no person, account or machine); OKX refuses urllib's default agent.
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urlopen(request, timeout=timeout) as response:
        return _load_response(response)


def _post(url: str, *, json: dict, timeout: int):
    _check_public_url(url)
    request = Request(url, data=_canonical_json(json).encode("utf-8"),
                      headers={"Content-Type": "application/json", "User-Agent": USER_AGENT}, method="POST")
    with urlopen(request, timeout=timeout) as response:
        return _load_response(response)


def _load_response(response):
    return json.load(response, parse_float=Decimal)


def _spot_mid(get) -> Decimal:
    quote = get(BINANCE_SPOT_BOOK, params={"symbol": "USDCUSDT"}, timeout=TIMEOUT_SECONDS)
    if quote["symbol"] != "USDCUSDT":
        raise ValueError("expected USDCUSDT spot book")
    bid = _positive(quote["bidPrice"], "USDCUSDT bid")
    ask = _positive(quote["askPrice"], "USDCUSDT ask")
    if bid > ask:
        raise ValueError("crossed USDCUSDT spot book")
    return _peg_mid((bid + ask) / 2)


def _bybit_rows(get) -> dict:
    reply = get(BYBIT_TICKERS, params={"category": "linear"}, timeout=TIMEOUT_SECONDS)
    if type(reply["retCode"]) is not int or reply["retCode"] != 0:
        raise ValueError("Bybit rejected ticker request")
    return _index_rows(reply["result"]["list"], "symbol")


def _okx_epoch_ms(value, field: str) -> int:
    if not isinstance(value, str) or not value.isdigit() or len(value) > 16:
        raise ValueError(f"OKX {field} must be an epoch millisecond string")
    return int(value)


def _okx_rows(get) -> dict:
    """OKX v5 public funding for every USDT swap, keyed like Binance/Bybit (`BTCUSDT`)."""
    reply = get(OKX_FUNDING, params={"instId": "ANY"}, timeout=TIMEOUT_SECONDS)
    if not isinstance(reply, dict) or reply.get("code") != "0" or not isinstance(reply.get("data"), list):
        raise ValueError("OKX rejected funding request")
    rows = {}
    for row in reply["data"]:
        inst = row.get("instId") if isinstance(row, dict) else None
        if not isinstance(inst, str) or not inst.endswith("-USDT-SWAP") or row.get("instType") != "SWAP":
            continue
        symbol = inst.removesuffix("-USDT-SWAP") + "USDT"
        if symbol == "USDT" or symbol in rows:
            raise ValueError("missing or duplicate OKX instrument")
        rows[symbol] = row
    if not rows:
        raise ValueError("OKX returned no USDT swaps")
    return rows


def _okx_interval_hours(row) -> Decimal:
    this = _okx_epoch_ms(row.get("fundingTime"), "fundingTime")
    following = _okx_epoch_ms(row.get("nextFundingTime"), "nextFundingTime")
    if following <= this or (following - this) % _HOUR_MS or following - this > 24 * _HOUR_MS:
        raise ValueError("OKX funding interval must be whole hours within one day")
    return Decimal((following - this) // _HOUR_MS)


def _transport_failure(exc: Exception) -> bool:
    """DNS, TLS (hostname mismatch), HTTP refusal and timeouts: the venue is unreachable, not corrupt."""
    return isinstance(exc, OSError)


def _funding_row(coin, context, binance_row, intervals, bybit_row, errors, okx_row=None) -> dict | None:
    result = _capture(errors, "hyperliquid_funding",
                      lambda: compute_funding_spreads(context["funding"]), coin=coin)
    if result is None:
        return None
    hl_rate = result["hl_rate_1h"]
    symbol = f"{coin}USDT"
    if binance_row is not None and intervals is not None:
        hours = intervals[symbol].get("fundingIntervalHours") if symbol in intervals else 8
        comparison = _capture(errors, "binance_funding",
                              lambda: _cex_funding(hl_rate, binance_row["lastFundingRate"], hours), coin=coin)
        if comparison is not None:
            result["binance"] = comparison
    if bybit_row is not None:
        comparison = _capture(
            errors, "bybit_funding",
            lambda: _cex_funding(hl_rate, bybit_row["fundingRate"], bybit_row["fundingIntervalHour"]),
            coin=coin,
        )
        if comparison is not None:
            result["bybit"] = comparison
    if okx_row is not None:
        comparison = _capture(
            errors, "okx_funding",
            lambda: _cex_funding(hl_rate, okx_row["fundingRate"], _okx_interval_hours(okx_row)),
            coin=coin,
        )
        if comparison is not None:
            result["okx"] = comparison
    if result["hl_cap_pin"] or any(venue in result for venue in ("binance", "bybit", "okx")):
        return {"coin": coin, **result}
    return None


def compute_cex_basis_adjusted_spread(venue: str, hl_price, cex_mark_usdt, usdc_usdt_mid) -> dict:
    """Venue-labelled form of `compute_basis_adjusted_spread` for a fallback CEX mark."""
    spread = compute_basis_adjusted_spread(hl_price, cex_mark_usdt, usdc_usdt_mid)
    return {
        "cex_venue": venue,
        "hl_mark_usdc": spread["hl_mark_usdc"],
        "cex_mark_usdt": spread["binance_mark_usdt"],
        "raw_bp": spread["raw_bp"],
        "usdc_usdt_basis_bp": spread["usdc_usdt_basis_bp"],
        "adjusted_bp": spread["adjusted_bp"],
    }


def _canonical_json(value, *, default=None) -> str:
    return json.dumps(value, default=default, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _decimal_string(value) -> str:
    if not isinstance(value, Decimal):
        raise TypeError(f"cannot encode {type(value).__name__}")
    return str(value)


def build_snapshot(*, get=_get, post=_post, now_ms: int | None = None, include_bybit: bool = True) -> dict:
    """Read independent public feeds and return a JSON-ready, hash-stamped snapshot.

    Injected GET/POST transports return decoded JSON and raise on HTTP errors.
    The hash covers the compact, sorted-key JSON before the hash field is added.
    """
    generated_ms = time.time_ns() // 1_000_000 if now_ms is None else now_ms
    if type(generated_ms) is not int or generated_ms < 0:
        raise ValueError("now_ms must be a non-negative integer")

    def hl_info(**params):
        payload = post(HL_INFO, json={"type": "metaAndAssetCtxs", **params}, timeout=TIMEOUT_SECONDS)
        if not isinstance(payload, list) or len(payload) != 2:
            raise ValueError("expected Hyperliquid meta and asset contexts")
        return payload

    binance_failures = []

    def binance_rows(endpoint):
        try:
            return _index_rows(get(f"{BINANCE_FUTURES}/{endpoint}", params={}, timeout=TIMEOUT_SECONDS), "symbol")
        except Exception as exc:
            binance_failures.append((endpoint, _transport_failure(exc)))
            raise

    errors, funding, basis_adjusted, fallback_basis = [], [], [], []
    with localcontext(CALCULATION_CONTEXT):
        hl = _capture(errors, "hyperliquid", lambda: _hl_contexts(hl_info())) or {}
        binance = _capture(errors, "binance", lambda: binance_rows("premiumIndex")) or {}
        mid = _capture(errors, "binance_spot", lambda: _spot_mid(get))
        intervals = _capture(errors, "binance_funding_info", lambda: binance_rows("fundingInfo"))
        bybit = (_capture(errors, "bybit", lambda: _bybit_rows(get)) or {}) if include_bybit else {}
        # Binance futures unreachable at the transport layer -> allowlisted Bybit/OKX public fallback.
        fallback_active = ("premiumIndex", True) in binance_failures
        okx = (_capture(errors, "okx", lambda: _okx_rows(get)) or {}) if fallback_active else {}

        for coin, context in sorted(hl.items()):
            symbol = f"{coin}USDT"
            binance_row = binance.get(symbol)
            row = _funding_row(coin, context, binance_row, intervals, bybit.get(symbol), errors, okx.get(symbol))
            if row is not None:
                funding.append(row)
            if binance_row is not None and mid is not None:
                spread = _capture(
                    errors, "price_spread",
                    lambda: compute_basis_adjusted_spread(context["markPx"], binance_row["markPrice"], mid),
                    coin=coin,
                )
                if spread is not None:
                    basis_adjusted.append({"coin": coin, **spread})
            bybit_row = bybit.get(symbol)
            if fallback_active and bybit_row is not None and mid is not None:
                spread = _capture(
                    errors, "fallback_price_spread",
                    lambda: compute_cex_basis_adjusted_spread("bybit", context["markPx"], bybit_row["markPrice"], mid),
                    coin=coin,
                )
                if spread is not None:
                    fallback_basis.append({"coin": coin, **spread})

        cex_fallback = None
        if fallback_active:
            venues = [venue for venue, rows in (("bybit", bybit), ("okx", okx)) if rows]
            covered = sum(1 for row in funding if "bybit" in row or "okx" in row)
            unreachable = [row for row in errors if row["source"] in ("binance", "binance_funding_info")]
            if venues and covered:
                # The venue is unreachable from this host, not corrupt: the fallback covers it, so the
                # Binance transport failures are kept here as resolved diagnostics, not open errors.
                errors = [row for row in errors if row not in unreachable]
            cex_fallback = {
                "primary": "binance_futures",
                "status": "ACTIVE" if venues and covered else "FAILED",
                "primary_errors": sorted(unreachable, key=lambda item: (item["source"], item["error"])),
                "fallback_venues": venues,
                "funding_rows_covered": covered,
            }

        dex_payloads = {}
        for dex in HIP3_DEXES:
            payload = _capture(errors, f"hip3:{dex}", lambda: hl_info(dex=dex))
            if payload is not None:
                dex_payloads[dex] = payload
        hip3 = scan_hip3_dislocations(dex_payloads)
        errors.extend(hip3.pop("errors"))
        errors.sort(key=lambda item: (item["source"], item.get("coin", ""), item["error"]))
        snapshot = {
            "schema": SCHEMA,
            "generated_ms": generated_ms,
            "usdc_usdt_mid": mid,
            "usdc_usdt_basis_bp": (mid - 1) * BP if mid is not None else None,
            "funding_spreads": funding,
            "basis_adjusted_spreads": basis_adjusted,
            "hip3_dislocations": hip3,
            "errors": errors,
        }
        if cex_fallback is not None:
            snapshot["cex_fallback"] = cex_fallback
            snapshot["fallback_basis_adjusted_spreads"] = fallback_basis
    body = _canonical_json(snapshot, default=_decimal_string)
    result = json.loads(body)
    result["snapshot_sha256"] = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return result


def _write_atomic(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as file:
            temporary = Path(file.name)
            file.write(body.encode("utf-8"))
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv=None, *, get=_get, post=_post) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="also write the snapshot atomically to this path")
    parser.add_argument("--no-bybit", action="store_true", help="skip the optional Bybit feed")
    args = parser.parse_args(argv)
    snapshot = build_snapshot(get=get, post=post, include_bybit=not args.no_bybit)
    body = _canonical_json(snapshot)
    if args.out is not None:
        _write_atomic(args.out, body + "\n")
    print(body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
