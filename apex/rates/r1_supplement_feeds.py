"""R1 USD rate map supplements: OKX perp funding, the launch venue the hourly recorder does not read (Pure Lane A).

Why: master strategy section 10 R1 lists "HL/Binance/Bybit/OKX funding and quarterly basis". The hourly recorder
(`apex.live_recorders_suite.record_usd_rate_map`) reads Deribit, DeFiLlama, Hyperliquid, Binance (Bybit only as a
fallback) and the T-bill/SOFR benchmarks, but never OKX. That recorder already takes `extra_rate_quotes`, so this
module adds OKX without touching it: it fetches OKX's public funding rate, normalises each instrument into a
`usd_rate_map.RateQuote`, and runs the recorder with those quotes appended.

Read-only, public, no key, no order (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`). Network is OFF by
default: `allow_network=False` hands BOTH this module and the wrapped recorder a transport that refuses every call
(the wrapped recorder's own default would otherwise go to the network). Every call goes through the recorder's
injectable `transport(url, params, timeout_s)` and its URL allowlist (`www.okx.com` is already on it).

OKX `GET /api/v5/public/funding-rate?instId=<SWAP>` -> `data[0]`:
  * `fundingRate`: the rate for the current period, settled at `fundingTime` (epoch ms);
  * `nextFundingTime`: the settlement after that, so the funding interval is `nextFundingTime - fundingTime`
    and must be one of `usd_rate_map.SUPPORTED_FUNDING_INTERVALS_H` (1, 4 or 8 h) or the quote is rejected;
  * `ts`: OKX's own response time (exchange clock). When present it is the quote's source clock (validated not
    ahead of receipt and not older than `max_age_ms`); when absent the quote is receipt-clock only and says so.
  Annualisation is the rate map's own `annualize_funding_apr_pct(rate, interval_h)`.

Not measured here, stated rather than invented: OKX open interest (so `available_liquidity_usd = 0`, flagged
`liquidity_unmeasured`) and execution cost (`exec_cost_apr_pct = 0.75`, the same assumed figure the recorder uses
for Binance funding; flagged `exec_cost_assumed`).
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

from apex import live_recorders_suite as lrs
from apex.rates import usd_rate_map

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
READ_ONLY_PUBLIC_DATA: bool = True

OKX_FUNDING_URL: str = "https://www.okx.com/api/v5/public/funding-rate"
DEFAULT_OKX_INSTRUMENTS: tuple[str, ...] = ("BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP")
OKX_EXEC_COST_APR_PCT_ASSUMED = Decimal("0.75")
_MS_PER_H = 3_600_000


def refusing_transport(url: str, params: Mapping[str, Any] | None = None, timeout_s: float = 8.0) -> Any:
    """Network off: every call fails closed with NETWORK_DISABLED (the recorder records it, nothing is guessed)."""
    raise lrs.RecorderError("NETWORK_DISABLED", "allow_network is False")


def normalize_okx_funding(
    doc: Any,
    *,
    inst_id: str,
    receipt_ts_ms: int,
    max_age_ms: int = usd_rate_map.DEFAULT_MAX_QUOTE_AGE_MS,
) -> tuple[usd_rate_map.RateQuote, dict[str, Any]]:
    """Pure: one OKX funding-rate reply -> (RateQuote, provenance). Raises RecorderDataError on any bad field."""
    if not isinstance(doc, Mapping) or str(doc.get("code")) != "0" or not isinstance(doc.get("data"), list) or not doc["data"]:
        raise lrs.RecorderDataError("OKX_BAD_SHAPE", f"okx {inst_id}: code != 0 or empty data[]")
    row = doc["data"][0]
    if not isinstance(row, Mapping) or row.get("instId") != inst_id:
        raise lrs.RecorderDataError("OKX_INSTRUMENT_MISMATCH", f"okx reply is not for {inst_id}")
    rate = lrs._dec(row.get("fundingRate"), field=f"okx.{inst_id}.fundingRate", allow_zero=True, allow_negative=True)
    funding_ms = lrs._parse_ts_ms(row.get("fundingTime"), field=f"okx.{inst_id}.fundingTime", unit="ms")
    next_ms = lrs._parse_ts_ms(row.get("nextFundingTime"), field=f"okx.{inst_id}.nextFundingTime", unit="ms")
    if funding_ms is None or next_ms is None or next_ms <= funding_ms or (next_ms - funding_ms) % _MS_PER_H:
        raise lrs.RecorderDataError("OKX_BAD_INTERVAL", f"okx {inst_id}: fundingTime/nextFundingTime do not give whole hours")
    interval_h = (next_ms - funding_ms) // _MS_PER_H
    if interval_h not in usd_rate_map.SUPPORTED_FUNDING_INTERVALS_H:
        raise lrs.RecorderDataError("OKX_UNSUPPORTED_INTERVAL", f"okx {inst_id}: {interval_h}h interval")
    src_ts = lrs._parse_ts_ms(row.get("ts"), field=f"okx.{inst_id}.ts", unit="ms") if row.get("ts") not in (None, "") else None
    src_ts = lrs._validate_source_clock(src_ts, receipt_ts_ms, source=f"okx.{inst_id}", max_age_ms=max_age_ms)
    quote = usd_rate_map.RateQuote(
        quote_id=lrs._safe_ident(f"okx_{inst_id.lower().replace('-', '_')}_funding"),
        category="PERP_CARRY",
        venue="okx",
        instrument=inst_id,
        tenor_label=f"{interval_h}h",
        funding_rate_per_period=rate,
        funding_interval_h=interval_h,
        exec_cost_apr_pct=OKX_EXEC_COST_APR_PCT_ASSUMED,
        available_liquidity_usd=Decimal("0"),
        ts_ms=src_ts if src_ts is not None else receipt_ts_ms,
    )
    provenance = {
        "inst_id": inst_id,
        "source_clock_ms": src_ts,
        "receipt_ts_ms": receipt_ts_ms,
        "clock_domain": "source_event" if src_ts is not None else "receipt_only_untimestamped",
        "funding_time_ms": funding_ms,
        "interval_h": interval_h,
        "liquidity_unmeasured": True,
        "exec_cost_assumed": True,
    }
    return quote, provenance


def fetch_okx_funding_quotes(
    *,
    transport: lrs.TransportFn,
    clock: lrs.ClockFn,
    instruments: Sequence[str] = DEFAULT_OKX_INSTRUMENTS,
    timeout_s: float = lrs.DEFAULT_TIMEOUT_S,
    max_age_ms: int = usd_rate_map.DEFAULT_MAX_QUOTE_AGE_MS,
) -> tuple[list[usd_rate_map.RateQuote], list[dict[str, Any]], list[dict[str, Any]]]:
    """(quotes, provenance, errors). One request per instrument; one bad instrument never drops the others."""
    quotes: list[usd_rate_map.RateQuote] = []
    prov: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for inst in instruments:
        try:
            doc, rcpt = lrs._fetch_public_json(transport, OKX_FUNDING_URL, {"instId": inst}, timeout_s, clock,
                                               source="okx_funding")
            quote, meta = normalize_okx_funding(doc, inst_id=inst, receipt_ts_ms=rcpt, max_age_ms=max_age_ms)
            quotes.append(quote)
            prov.append(meta)
        except lrs.RecorderError as exc:
            errors.append({"source": "okx_funding", "inst_id": inst, "code": exc.code, "message": exc.message})
    return quotes, prov, errors


def record_usd_rate_map_with_supplements(
    *,
    allow_network: bool = False,
    transport: lrs.TransportFn | None = None,
    clock: lrs.ClockFn = lrs.wall_clock_ms,
    out_dir: Path | str | None = Path("state/paper"),
    data_dir: Path | str | None = Path("data/recorders"),
    okx_instruments: Sequence[str] = DEFAULT_OKX_INSTRUMENTS,
    dry_run: bool = False,
    **recorder_kwargs: Any,
) -> dict[str, Any]:
    """Run the hourly R1 recorder with OKX funding quotes appended. Same files, same schema
    (`apex.usd_rate_map.v1`); the result gains a `supplements` block with OKX provenance and errors."""
    tx = transport if transport is not None else (lrs.default_public_transport if allow_network else refusing_transport)
    quotes, prov, errors = fetch_okx_funding_quotes(transport=tx, clock=clock, instruments=okx_instruments)
    extra = list(recorder_kwargs.pop("extra_rate_quotes", ())) + quotes
    result = lrs.record_usd_rate_map(transport=tx, clock=clock, out_dir=out_dir, data_dir=data_dir, dry_run=dry_run,
                                     extra_rate_quotes=extra, **recorder_kwargs)
    result = dict(result)
    result["supplements"] = {
        "okx_funding": {"quotes": len(quotes), "provenance": prov, "errors": errors},
        "network_enabled": tx is not refusing_transport,
    }
    return result
