"""APEX Wave 19 Off-By-Default Live Forward Shadow Bridge for the Grand Combined Main Stack.

================================================================================
FORMAL SPECIFICATION & CONSTITUTIONAL SAFETY BOUNDARIES (GROUND_TRUTH.md §2, §4)
================================================================================
1. Strictly Off-By-Default & Paper Shadow Only
   - ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``
   - ``LIVE_ORDER_CAPABLE = False`` (passing ``live=True`` raises ``PermissionError``)
   - ``FEE_SCHEDULE_VERIFIED = False``
   - Ships strictly DISABLED: requires explicit owner-created gate file
     ``state/paper/grand_main_stack/ENABLED`` before writing ANY forward tick.
     Without that gate file, ``run_grand_main_forward_tick(...)`` returns
     ``status = "DISABLED_OFF_BY_DEFAULT"`` with zero state writes and zero orders.
   - Refuses ANY write target resolving inside ``state/mainnet`` on Windows or POSIX.

2. Fail-Closed Freshness & Clock-Skew Gate (GROUND_TRUTH.md §2)
   - Validates real live data directories (``data/hl/live/d1``, ``data/hl/live/funding``,
     ``data/live_hl``) against strict ``max_data_age_hours = 48.0`` and
     ``max_future_skew_s = 5.0``.
   - Any missing, empty, stale (``> 48h``), or future-skewed (``mtime > now + 5s``)
     live feed fails closed (``status = "FAIL_CLOSED_STALE_OR_MISSING_DATA"``)
     and emits ZERO target weights (``{}``).

3. Hash-Chained Tamper-Evident Forward Shadow Ledger
   - When explicitly enabled (or in isolated test/dry-run with explicit ``out_subdir``),
     computes deterministic Hyperliquid-only + All-Exchanges target weights from
     ``apex.fund.apex_grand_combined_main_stack``, verifies exact Decimal conservation,
     and appends a SHA-256 hash-chained record to
     ``state/paper/grand_main_stack/forward_shadow_ledger.jsonl`` plus
     ``forward_shadow_latest.json`` (strict RFC-8259 JSON, ``allow_nan=False``).
================================================================================
"""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import io
import json
import math
import numbers
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from apex.fund import apex_grand_combined_main_stack as gm

SCHEMA_VERSION: str = "APEX_GRAND_MAIN_LIVE_SHADOW_V1"
ENGINE_ID: str = "grand_main_live_shadow"
ENGINE_VERSION: str = "21.0.0"
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PROVENANCE_TIER: str = "LIVE_FORWARD_ON_DISK_SHADOW"
LIVE_ORDER_CAPABLE: bool = False
FEE_SCHEDULE_VERIFIED: bool = False
DEFAULT_SUBDIR: str = "state/paper/grand_main_stack"
GATE_FILENAME: str = "ENABLED"
MAX_DATA_AGE_HOURS: float = 48.0
MAX_FUTURE_SKEW_SECONDS: float = 5.0
DEFAULT_MIN_INTERVAL_MINUTES: float = 55.0
_LIVE_MARKET_FEED_DIRS: Tuple[str, ...] = (
    "data/hl/live/d1",
    "data/hl/live/funding",
    "data/hl/live/premium",
    "data/live_hl",
    "data/etf_live",
)
_MULTI_VENUE_FEED_DIRS: Tuple[Tuple[str, str], ...] = (
    ("binance_perp_d1", "data/live_multi_venue/binance/perp_d1"),
    ("binance_spot_d1", "data/live_multi_venue/binance/spot_d1"),
    ("binance_funding", "data/live_multi_venue/binance/funding"),
    ("okx_perp_d1", "data/live_multi_venue/okx/perp_d1"),
    ("bybit_perp_d1", "data/live_multi_venue/bybit/perp_d1"),
)

# Independent Incremental $200,000.00 Forward Paper-Fill Book Constants
PAPER_BOOK_SCHEMA_VERSION: str = "APEX_GRAND_MAIN_FORWARD_PAPER_BOOK_V1"
PAPER_BOOK_STATE_FILENAME: str = "paper_book_state.json"
PAPER_FILLS_LEDGER_FILENAME: str = "paper_fills_ledger.jsonl"
PAPER_BOOK_STARTING_NAV_USD: Decimal = Decimal("200000.00")
PAPER_BOOK_IDLE_YIELD_APY: Decimal = Decimal("0.045")
PAPER_BOOK_MAX_VENUE_MARGIN_UTIL: float = 0.80
PAPER_BOOK_MARGIN_RATE_PER_GROSS: float = 0.135
_PAPER_CENT: Decimal = Decimal("0.01")
_PAPER_ZERO: Decimal = Decimal("0.00")
_PAPER_ULP_SAFE: float = 1.0 - 1e-12

# Explicit no-mid-fill per-venue crossing cost schedule (FEE_SCHEDULE_VERIFIED = False)
PAPER_BOOK_VENUE_COST_MODEL_BP: Dict[str, Dict[str, float]] = {
    "hyperliquid_perp": {"fee_bp": 4.5, "slippage_bp": 2.0, "total_side_bp": 6.5},
    "binance_cex": {"fee_bp": 5.0, "slippage_bp": 2.0, "total_side_bp": 7.0},
    "okx_bybit_cex": {"fee_bp": 5.0, "slippage_bp": 2.0, "total_side_bp": 7.0},
    "spot_leg": {"fee_bp": 10.0, "slippage_bp": 0.0, "total_side_bp": 10.0},
    "ic_markets_mt5": {"fee_bp": 0.35, "slippage_bp": 1.65, "total_side_bp": 2.0},
    "hip3_builder": {"fee_bp": 9.0, "slippage_bp": 1.0, "total_side_bp": 10.0},
    "deribit_defi_pred": {"fee_bp": 5.0, "slippage_bp": 2.0, "total_side_bp": 7.0},
}

_UNIFIED_CACHE_LOCK = threading.Lock()
_TOTAL_SYSTEM_12PILLAR_CACHE: Dict[str, Dict[str, Any]] = {}
_OMNIBUS_82_CACHE: Dict[str, Dict[str, Any]] = {}


def _assert_not_state_mainnet(path: Path) -> None:
    gm._assert_not_state_mainnet(path)


def _atomic_write_text(path: Path, text: str) -> None:
    gm._atomic_write_text(path, text)


def _dumps(obj: Any, *, indent: Optional[int] = None) -> str:
    return gm.dumps_strict_json(obj, indent=indent, sort_keys=True)


_NS_PER_SEC: int = 1_000_000_000
_NS_PER_HOUR: int = 3_600 * _NS_PER_SEC
_NS_PER_DAY: int = 86_400 * _NS_PER_SEC
_MIN_EPOCH_NS: int = 946_684_800 * _NS_PER_SEC
_EPOCH_UTC: datetime = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _parse_iso_or_epoch_ns(raw: Any, *, is_explicit_close: bool = False) -> Optional[int]:
    """Parse any scalar timestamp into exact integer UTC nanoseconds (zero float64 sub-second precision loss)."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        from decimal import ROUND_CEILING as _RCEIL, localcontext as _lctx

        if not raw.is_finite() or raw < Decimal("946684800"):
            return None
        if raw >= Decimal("1e25"):
            return 10**25
        prec_need = max(64, len(raw.as_tuple().digits) + 20)
        with _lctx() as ctx:
            ctx.prec = prec_need
            if raw >= Decimal("1e17"):
                ns_dec = raw
            elif raw >= Decimal("1e14"):
                ns_dec = raw * Decimal("1000")
            elif raw >= Decimal("1e11"):
                ns_dec = raw * Decimal("1000000")
            else:
                ns_dec = raw * Decimal("1000000000")
            ceiled = int(ns_dec.to_integral_value(rounding=_RCEIL))
            if ns_dec < Decimal(ceiled) and (ceiled % _NS_PER_SEC) == 0:
                return ceiled - 1
            return ceiled
    if isinstance(raw, numbers.Integral):
        iv = int(raw)
        if iv < 946_684_800:
            return None
        if iv >= 10**17:
            return iv
        if iv >= 10**14:
            return iv * 1_000
        if iv >= 10**11:
            return iv * 1_000_000
        return iv * _NS_PER_SEC
    if hasattr(raw, "timestamp"):
        if hasattr(raw, "value"):
            try:
                import pandas as pd

                ts_pd = pd.Timestamp(raw)
                if pd.isna(ts_pd):
                    return None
                if ts_pd.tzinfo is None:
                    ts_pd = ts_pd.tz_localize("UTC")
                else:
                    ts_pd = ts_pd.tz_convert("UTC")
                return int(ts_pd.value)
            except Exception:
                pass
        if isinstance(raw, datetime):
            dt = raw.replace(tzinfo=timezone.utc) if raw.tzinfo is None else raw.astimezone(timezone.utc)
            delta = dt - _EPOCH_UTC
            return (delta.days * 86_400 + delta.seconds) * _NS_PER_SEC + delta.microseconds * 1_000
    if isinstance(raw, numbers.Real):
        v = float(raw)
        if not math.isfinite(v) or v < 946_684_800.0:
            return None
        if v >= 1e25:
            return 10**25
        if v >= 1e17:
            return int(round(v))
        if v >= 1e14:
            return int(round(v * 1e3))
        if v >= 1e11:
            return int(round(v * 1e6))
        return int(round(v * 1e9))
    s = str(raw).strip()
    if not s:
        return None
    if s.isdigit():
        return _parse_iso_or_epoch_ns(int(s), is_explicit_close=is_explicit_close)
    try:
        from decimal import Decimal as _Dec, InvalidOperation as _InvOp, ROUND_CEILING as _RCEIL

        dec = _Dec(s)
        if not dec.is_finite() or dec < _Dec("946684800"):
            return None
        if dec >= _Dec("1e25"):
            return 10**25
        from decimal import localcontext as _lctx

        prec_need = max(64, len(dec.as_tuple().digits) + 20)
        with _lctx() as ctx:
            ctx.prec = prec_need
            if dec >= _Dec("1e17"):
                ns_dec = dec
            elif dec >= _Dec("1e14"):
                ns_dec = dec * _Dec("1000")
            elif dec >= _Dec("1e11"):
                ns_dec = dec * _Dec("1000000")
            else:
                ns_dec = dec * _Dec("1000000000")
            ceiled = int(ns_dec.to_integral_value(rounding=_RCEIL))
            if ns_dec < _Dec(ceiled) and (ceiled % _NS_PER_SEC) == 0:
                return ceiled - 1
            return ceiled
    except (_InvOp, ValueError):
        pass
    try:
        iso = (s[:-1] + "+00:00") if s.endswith(("Z", "z")) else s
        if len(iso) == 10 and iso[4] == "-" and iso[7] == "-":
            dt = datetime.fromisoformat(iso + "T00:00:00+00:00")
            delta = dt - _EPOCH_UTC
            base_ns = (delta.days * 86_400 + delta.seconds) * _NS_PER_SEC
            return base_ns if is_explicit_close else (base_ns + _NS_PER_DAY)
        # Preserve exact 9-digit nanosecond fractional part in ISO strings (both '.' and ISO-8601 ',' decimal separators!)
        extra_ns = 0
        iso_parse = iso
        sep_pos = -1
        for idx_s, ch_s in enumerate(iso):
            if ch_s in (".", ","):
                sep_pos = idx_s
                break
        if sep_pos >= 0:
            head, rest = iso[:sep_pos], iso[sep_pos + 1:]
            frac_digits = []
            idx_end = 0
            for idx_ch, ch in enumerate(rest):
                if ch.isdigit():
                    frac_digits.append(ch)
                    idx_end = idx_ch + 1
                else:
                    break
            tail = rest[idx_end:]
            if frac_digits:
                f_str = "".join(frac_digits)
                if len(f_str) > 9 and any(c != "0" for c in f_str[9:]):
                    base_ns = int(f_str[:9])
                    extra_ns = base_ns if base_ns == 999_999_999 else (base_ns + 1)
                else:
                    extra_ns = int(f_str[:9].ljust(9, "0"))
                iso_parse = head + tail
        dt = datetime.fromisoformat(iso_parse)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        delta = dt - _EPOCH_UTC
        return (delta.days * 86_400 + delta.seconds) * _NS_PER_SEC + (delta.microseconds * 1_000) + extra_ns
    except ValueError:
        return None


def _parse_iso_or_epoch_ts(raw: Any, *, is_explicit_close: bool = False) -> Optional[float]:
    ns = _parse_iso_or_epoch_ns(raw, is_explicit_close=is_explicit_close)
    return (ns / 1e9) if ns is not None else None


_TS_FIELD_NAMES = frozenset(
    {"ts", "timestamp", "time", "date", "bar_close_ts_ms", "event_ts_ms", "open_time"}
)
_ARRIVAL_FIELD_NAMES = frozenset(
    {"arrival_ts_ms", "arrival_ts", "received_ts_ms", "received_ts", "received_at", "ingested_ts_ms", "ingested_ts"}
)
_ALL_TIME_FIELD_NAMES = _TS_FIELD_NAMES | _ARRIVAL_FIELD_NAMES
_CORE_CONSUMED_STEMS = frozenset(
    {
        "BTC", "ETH", "SOL", "HYPE", "XRP", "DOGE", "SUI", "AVAX", "LINK", "AAVE",
        "ARB", "OP", "NEAR", "APT", "TIA", "INJ", "UNI", "LTC", "BCH", "ADA",
    }
)


def _exact_int_on_utc_grid(iv: int, *, period_s: int) -> bool:
    """Arbitrary-precision integer UTC grid alignment check (zero float64 nanosecond precision loss!)."""
    if iv >= 10**17:
        return (iv % (period_s * 1_000_000_000)) == 0
    if iv >= 10**14:
        return (iv % (period_s * 1_000_000)) == 0
    if iv >= 10**11:
        return (iv % (period_s * 1_000)) == 0
    return (iv % period_s) == 0


def _iso_has_nonzero_subsec(s: str) -> bool:
    sep_pos = -1
    for idx_s, ch_s in enumerate(s):
        if ch_s in (".", ","):
            sep_pos = idx_s
            break
    if sep_pos < 0:
        return False
    frac = s[sep_pos + 1:]
    digits = []
    for ch in frac:
        if ch.isdigit():
            digits.append(ch)
        else:
            break
    return any(ch != "0" for ch in digits)


def _is_raw_val_exact_on_grid(raw_val: Any, parsed_ts: float, *, cadence: str) -> bool:
    period_s = 3_600 if cadence == "hourly" else 86_400
    if raw_val is not None and not isinstance(raw_val, bool):
        if isinstance(raw_val, numbers.Integral):
            return _exact_int_on_utc_grid(int(raw_val), period_s=period_s)
        if hasattr(raw_val, "timestamp"):
            ns_part = int(getattr(raw_val, "nanosecond", 0) or 0)
            us_part = int(getattr(raw_val, "microsecond", 0) or 0)
            if ns_part != 0 or us_part != 0:
                return False
        elif isinstance(raw_val, str):
            sv = raw_val.strip()
            if sv.isdigit():
                return _exact_int_on_utc_grid(int(sv), period_s=period_s)
            if _iso_has_nonzero_subsec(sv):
                return False
    dt_c = datetime.fromtimestamp(parsed_ts, tz=timezone.utc)
    if cadence == "hourly":
        return dt_c.minute == 0 and dt_c.second == 0 and dt_c.microsecond == 0
    return dt_c.hour == 0 and dt_c.minute == 0 and dt_c.second == 0 and dt_c.microsecond == 0


def _classify_feed_cadence(path: Path, col_name: str = "") -> str:
    """Classify a feed file+column into 'instant', 'funding', 'hourly', or 'daily'.

    Explicit close columns (``bar_close_ts_ms``) retain the file's candle cadence so off-grid
    close timestamps (e.g. ``2026-11-23T01:00:00Z`` on a daily bar) are rejected fail-closed!
    """
    col_l = col_name.lower()
    if col_l in _ARRIVAL_FIELD_NAMES:
        return "instant"
    pnorm = str(path).replace("\\", "/").lower()
    stem_l = path.stem.lower()
    if "funding" in pnorm or "funding" in stem_l:
        return "funding"
    if (
        "_1h" in stem_l
        or "-1h" in stem_l
        or stem_l.endswith("1h")
        or "_h1" in stem_l
        or "-h1" in stem_l
        or stem_l.endswith("h1")
        or "/live_hl/" in pnorm
        or "/live/premium/" in pnorm
    ):
        return "hourly"
    if (
        "/d1/" in pnorm
        or pnorm.endswith("/d1")
        or "d1" in path.parent.name.lower()
        or "_d1" in stem_l
        or "-d1" in stem_l
        or stem_l.endswith("d1")
        or "/etf_live/" in pnorm
        or col_l == "open_time"
    ):
        return "daily"
    return "instant"


def _adjust_open_labelled_bar_close_ns_with_grid(
    parsed_ns: int,
    *,
    path: Path,
    col_name: str = "",
    raw_str: str = "",
) -> Tuple[int, bool]:
    """Return ``(bar_close_ns_utc, is_off_grid)`` in exact integer nanoseconds (hourly +1h, daily +24h)."""
    cadence = _classify_feed_cadence(path, col_name=col_name)
    if cadence in ("instant", "funding"):
        return parsed_ns, False
    is_explicit_close = "close" in col_name.lower()
    raw_v = raw_str.strip()
    is_date_only = (len(raw_v) == 10 and raw_v[4] == "-" and raw_v[7] == "-")
    if is_date_only:
        return parsed_ns, False
    if parsed_ns >= 10**24:
        return parsed_ns, False  # Preserve extreme overflow future epoch (e.g. 1e100)
    period_ns = _NS_PER_HOUR if cadence == "hourly" else _NS_PER_DAY
    on_grid = (parsed_ns % period_ns) == 0
    if is_explicit_close:
        return parsed_ns, (not on_grid)
    if cadence == "hourly":
        return parsed_ns + _NS_PER_HOUR, (not on_grid)
    if on_grid:
        return parsed_ns + _NS_PER_DAY, False
    # Off-grid intraday/subsecond timestamp on a UTC daily bar cannot close before UTC day end AND flags off-grid!
    return ((parsed_ns // _NS_PER_DAY) + 1) * _NS_PER_DAY, True


def _adjust_open_labelled_bar_close_with_grid(
    parsed_ts: float,
    *,
    path: Path,
    col_name: str = "",
    raw_str: str = "",
    raw_val: Any = None,
) -> Tuple[float, bool]:
    """Compatibility wrapper returning ``(bar_close_ts_utc, is_off_grid)``."""
    raw_ns = _parse_iso_or_epoch_ns(raw_val if raw_val is not None else parsed_ts, is_explicit_close=("close" in col_name.lower()))
    if raw_ns is None:
        raw_ns = int(round(parsed_ts * 1e9))
    close_ns, off_g = _adjust_open_labelled_bar_close_ns_with_grid(
        raw_ns, path=path, col_name=col_name, raw_str=raw_str
    )
    return close_ns / 1e9, off_g


def _adjust_open_labelled_bar_close(
    parsed_ts: float, *, path: Path, col_name: str = "", raw_str: str = ""
) -> float:
    close_ts, _ = _adjust_open_labelled_bar_close_with_grid(
        parsed_ts, path=path, col_name=col_name, raw_str=raw_str
    )
    return close_ts


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non_rfc8259_json_constant:{token}")


def _strict_json_decimal(token: str) -> Decimal:
    from decimal import InvalidOperation

    try:
        dec = Decimal(token)
    except InvalidOperation as exc:
        raise ValueError(f"invalid_json_decimal:{token}") from exc
    if not dec.is_finite() or not math.isfinite(float(dec)):
        raise ValueError(f"non_finite_json_float:{token}")
    return dec


def _strict_json_object_pairs(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate_json_key:{k}")
        out[k] = v
    return out


def _is_valid_rfc4180_csv(text: str) -> bool:
    """Deterministic O(N) finite automaton validating strict RFC-4180 CSV quoting grammar.

    Accepts valid multiline quoted fields and escaped ``""`` quotes; rejects unterminated quotes,
    balanced or unbalanced bare quotes inside unquoted fields (e.g. ``bad"note"``), trailing
    garbage after a closing quote (e.g. ``"bad"x``), and illegal C0 control characters
    (e.g. ``0x0B``, ``0x0C``).
    """
    state = 0  # 0=START_FIELD, 1=UNQUOTED, 2=IN_QUOTES, 3=AFTER_QUOTE
    for ch in text:
        code = ord(ch)
        if code < 0x20 and ch not in ("\t", "\r", "\n"):
            return False
        if state == 0:
            if ch == '"':
                state = 2
            elif ch in (",", "\r", "\n"):
                state = 0
            else:
                state = 1
        elif state == 1:
            if ch == '"':
                return False  # Bare quote inside unquoted field
            elif ch in (",", "\r", "\n"):
                state = 0
        elif state == 2:
            if ch == '"':
                state = 3
        else:  # state == 3 (AFTER_QUOTE)
            if ch == '"':
                state = 2  # Escaped "" inside quoted field
            elif ch in (",", "\r", "\n"):
                state = 0
            else:
                return False  # Character immediately after closing quote
    return state != 2  # False if unterminated quote at EOF


_MARKET_PRICE_FIELD_NAMES = frozenset({"c", "close"})
_MARKET_RATE_FIELD_NAMES = frozenset({"rate", "fundingrate", "funding", "r", "p", "premium"})
_MARKET_VALUE_FIELD_NAMES = _MARKET_PRICE_FIELD_NAMES | _MARKET_RATE_FIELD_NAMES


def _is_finite_market_scalar(val: Any, *, positive_only: bool = False) -> bool:
    if val is None or isinstance(val, bool):
        return False
    if isinstance(val, Decimal):
        return val.is_finite() and ((val > 0) if positive_only else True)
    if isinstance(val, numbers.Real):
        fv = float(val)
        return math.isfinite(fv) and ((fv > 0.0) if positive_only else True)
    s = str(val).strip()
    if not s:
        return False
    try:
        fv = float(s)
        return math.isfinite(fv) and ((fv > 0.0) if positive_only else True)
    except ValueError:
        return False


def _inspect_feed_file_with_bytes_ns(
    path: Path,
) -> Tuple[Optional[tuple[int, int]], Optional[str], Optional[bytes]]:
    """Strict fail-closed feed file inspector returning ((latest_valid_row_min_ns, overall_max_ns), error_reason, raw_bytes)."""
    return _inspect_feed_file_with_bytes_impl(path)


def _inspect_feed_file_with_bytes(
    path: Path,
) -> Tuple[Optional[tuple[float, float]], Optional[str], Optional[bytes]]:
    """Backward-compatible float-seconds wrapper around exact integer-nanosecond inspector."""
    bounds_ns, err, raw_bytes = _inspect_feed_file_with_bytes_impl(path)
    if bounds_ns is None:
        return None, err, raw_bytes
    return (bounds_ns[0] / 1e9, bounds_ns[1] / 1e9), err, raw_bytes


def _inspect_feed_file_with_bytes_impl(
    path: Path,
) -> Tuple[Optional[tuple[int, int]], Optional[str], Optional[bytes]]:
    """Strict fail-closed feed file inspector returning ((latest_valid_row_min, overall_max), error_reason, raw_bytes).

    Uses exact integer nanosecond timestamps throughout to enforce:
    - zero-byte rejection, strict RFC-4180 CSV grammar/width, strict RFC-8259 JSONL (no bare CR at EOF,
      no NaN/Inf, no duplicate keys), Parquet CRC32 page checksum verification,
    - exact source-cadence close shifting (+1h hourly, +24h daily) and ns-exact grid checks,
    - conflicting multi-column row bar timestamps rejection (`row_bar_min_ns != row_bar_max_ns`),
    - exact ns arrival vs earliest bar-close comparison (`arrival_ns > row_bar_min_ns`, catching +100ns!),
    - per-column monotonic ordering, non-null Parquet index/timestamp cells, and finite primary market values
      (preventing trailing NaN closes from masking stale usable prices!).
    """
    suf = path.suffix.lower()
    path_parts_l = {part.lower() for part in path.parts}
    is_funding_feed = ("funding" in path_parts_l) or ("funding" in path.stem.lower())
    is_premium_feed = "premium" in path_parts_l
    req_val_fields = (
        frozenset({"rate", "fundingrate", "funding", "r"})
        if is_funding_feed
        else (frozenset({"p", "premium", "rate"}) if is_premium_feed else frozenset({"c", "close"}))
    )
    row_mins_ns: Dict[int, int] = {}
    row_bar_max_ns: Dict[int, int] = {}
    row_arr_min_ns: Dict[int, int] = {}
    row_arr_max_ns: Dict[int, int] = {}
    row_value_bad: set[int] = set()
    all_max_ns: Optional[int] = None
    col_prev_ns: Dict[str, int] = {}
    deferred_err: Optional[str] = None

    def _note_deferred(err: str) -> None:
        nonlocal deferred_err
        if deferred_err is None:
            deferred_err = err

    def _record_ts_ns(
        val_ns: int,
        *,
        row_idx: int,
        col_key: str,
        is_arrival: bool = False,
        is_off_grid: bool = False,
    ) -> None:
        nonlocal all_max_ns
        if all_max_ns is None or val_ns > all_max_ns:
            all_max_ns = val_ns
        if is_off_grid:
            _note_deferred("malformed_feed_file:off_grid_candle_timestamp")
        if is_arrival:
            prev_a_min = row_arr_min_ns.get(row_idx)
            if prev_a_min is None or val_ns < prev_a_min:
                row_arr_min_ns[row_idx] = val_ns
            prev_a = row_arr_max_ns.get(row_idx)
            if prev_a is None or val_ns > prev_a:
                row_arr_max_ns[row_idx] = val_ns
        else:
            prev_c = col_prev_ns.get(col_key)
            if prev_c is not None:
                if val_ns < prev_c:
                    _note_deferred("malformed_feed_file:non_monotonic_timestamps")
                elif is_funding_feed and val_ns == prev_c:
                    _note_deferred("malformed_feed_file:duplicate_funding_timestamp")
            col_prev_ns[col_key] = val_ns
            prev = row_mins_ns.get(row_idx)
            if prev is None or val_ns < prev:
                row_mins_ns[row_idx] = val_ns
            prev_b = row_bar_max_ns.get(row_idx)
            if prev_b is None or val_ns > prev_b:
                row_bar_max_ns[row_idx] = val_ns

    if suf not in (".jsonl", ".csv", ".parquet"):
        return None, None, None

    try:
        raw_bytes = path.read_bytes()
    except Exception:
        return None, "malformed_feed_file:io_read_error", None
    if len(raw_bytes) == 0:
        return None, "malformed_feed_file:empty_zero_byte_file", None

    if suf == ".jsonl":
        try:
            if b"\x00" in raw_bytes:
                return None, "malformed_feed_file:jsonl_nul_byte", None
            body_bytes = raw_bytes[3:] if raw_bytes.startswith(b"\xef\xbb\xbf") else raw_bytes
            ends_with_lf = body_bytes.endswith(b"\n")
            raw_lines = body_bytes.split(b"\n")
            if ends_with_lf:
                raw_lines = raw_lines[:-1]
            if not raw_lines:
                return None, "malformed_feed_file:jsonl_empty_content", None
            for idx_ln, raw_ln in enumerate(raw_lines):
                has_lf_terminator = ends_with_lf or (idx_ln < len(raw_lines) - 1)
                if has_lf_terminator and raw_ln.endswith(b"\r"):
                    raw_ln = raw_ln[:-1]
                if b"\r" in raw_ln:
                    return None, "malformed_feed_file:jsonl_bare_cr", None
                if not raw_ln:
                    return None, "malformed_feed_file:jsonl_blank_line", None
                try:
                    ln = raw_ln.decode("utf-8")
                    obj = json.loads(
                        ln,
                        parse_constant=_reject_json_constant,
                        parse_float=_strict_json_decimal,
                        object_pairs_hook=_strict_json_object_pairs,
                    )
                except Exception:
                    return None, "malformed_feed_file:jsonl_decode_or_rfc8259_error", None
                if not isinstance(obj, Mapping):
                    return None, "malformed_feed_file:jsonl_non_object_row", None
                row_had_bar_ts = False
                row_had_req_val = False
                for k, raw_val in obj.items():
                    kl = str(k).strip().lower()
                    if kl in req_val_fields:
                        row_had_req_val = True
                    if kl in _MARKET_VALUE_FIELD_NAMES and not _is_finite_market_scalar(
                        raw_val, positive_only=(kl in _MARKET_PRICE_FIELD_NAMES)
                    ):
                        row_value_bad.add(idx_ln)
                    if kl in _ALL_TIME_FIELD_NAMES:
                        is_arr = kl in _ARRIVAL_FIELD_NAMES
                        is_exp_close = is_arr or ("close" in kl)
                        try:
                            parsed_ns = _parse_iso_or_epoch_ns(raw_val, is_explicit_close=is_exp_close)
                        except Exception:
                            return None, "malformed_feed_file:jsonl_timestamp_error", None
                        if parsed_ns is None:
                            return None, "malformed_feed_file:jsonl_invalid_timestamp", None
                        adj_ns, off_g = _adjust_open_labelled_bar_close_ns_with_grid(
                            parsed_ns, path=path, col_name=kl, raw_str=str(raw_val)
                        )
                        _record_ts_ns(adj_ns, row_idx=idx_ln, col_key=kl, is_arrival=is_arr, is_off_grid=off_g)
                        if not is_arr:
                            row_had_bar_ts = True
                if not row_had_req_val:
                    _note_deferred("malformed_feed_file:missing_required_value_field")
                if not row_had_bar_ts:
                    return None, "malformed_feed_file:jsonl_row_missing_timestamp", None
        except Exception:
            return None, "malformed_feed_file:jsonl_io_error", None
    elif suf == ".csv":
        try:
            if b"\x00" in raw_bytes:
                return None, "malformed_feed_file:csv_nul_byte", None
            body_bytes = raw_bytes[3:] if raw_bytes.startswith(b"\xef\xbb\xbf") else raw_bytes
            try:
                raw_text = body_bytes.decode("utf-8")
            except UnicodeDecodeError:
                return None, "malformed_feed_file:csv_invalid_utf8", None
            if "\ufeff" in raw_text:
                return None, "malformed_feed_file:csv_stray_utf8_bom", None
            if not raw_text.strip():
                return None, "malformed_feed_file:csv_empty_content", None
            if not _is_valid_rfc4180_csv(raw_text):
                return None, "malformed_feed_file:csv_rfc4180_quote_error", None
            need_limit = min(2_147_483_647, max(csv.field_size_limit(), len(raw_text) + 1024))
            if need_limit > csv.field_size_limit():
                csv.field_size_limit(need_limit)
            reader = csv.reader(io.StringIO(raw_text, newline=""), strict=True)
            headers: Optional[List[str]] = None
            ts_cols: List[Tuple[int, str]] = []
            arr_cols: List[Tuple[int, str]] = []
            val_cols: List[Tuple[int, bool]] = []
            row_idx = 0
            for raw_row in reader:
                if headers is None:
                    if not raw_row or not any(cell.strip() for cell in raw_row):
                        return None, "malformed_feed_file:csv_empty_header", None
                    headers = [h.strip().lower() for h in raw_row]
                    if any(not h for h in headers):
                        return None, "malformed_feed_file:csv_blank_header", None
                    if len(headers) != len(set(headers)):
                        return None, "malformed_feed_file:csv_duplicate_header", None
                    if not any(h in req_val_fields for h in headers):
                        _note_deferred("malformed_feed_file:missing_required_value_column")
                    ts_cols = [(idx_c, h) for idx_c, h in enumerate(headers) if h in _TS_FIELD_NAMES]
                    arr_cols = [(idx_c, h) for idx_c, h in enumerate(headers) if h in _ARRIVAL_FIELD_NAMES]
                    val_cols = [
                        (idx_c, h in _MARKET_PRICE_FIELD_NAMES)
                        for idx_c, h in enumerate(headers)
                        if h in _MARKET_VALUE_FIELD_NAMES
                    ]
                    continue
                if len(raw_row) != len(headers):
                    return None, "malformed_feed_file:csv_ragged_row", None
                if not any(cell.strip() for cell in raw_row):
                    return None, "malformed_feed_file:csv_blank_data_row", None
                vals = [v.strip() for v in raw_row]
                for idx_v, pos_only in val_cols:
                    if not _is_finite_market_scalar(vals[idx_v], positive_only=pos_only):
                        row_value_bad.add(row_idx)
                if ts_cols:
                    for idx_c, h in ts_cols:
                        parsed_ns = _parse_iso_or_epoch_ns(vals[idx_c], is_explicit_close=("close" in h))
                        if parsed_ns is None:
                            return None, "malformed_feed_file:csv_invalid_timestamp", None
                        adj_ns, off_g = _adjust_open_labelled_bar_close_ns_with_grid(
                            parsed_ns, path=path, col_name=h, raw_str=vals[idx_c]
                        )
                        _record_ts_ns(adj_ns, row_idx=row_idx, col_key=f"{idx_c}:{h}", is_off_grid=off_g)
                elif len(vals) > 0:
                    h0 = headers[0] if headers else ""
                    parsed_ns = _parse_iso_or_epoch_ns(vals[0], is_explicit_close=("close" in h0))
                    if parsed_ns is None:
                        return None, "malformed_feed_file:csv_invalid_timestamp", None
                    adj_ns, off_g = _adjust_open_labelled_bar_close_ns_with_grid(
                        parsed_ns, path=path, col_name=h0, raw_str=vals[0]
                    )
                    _record_ts_ns(adj_ns, row_idx=row_idx, col_key=f"0:{h0}", is_off_grid=off_g)
                for idx_c, h in arr_cols:
                    parsed_arr_ns = _parse_iso_or_epoch_ns(vals[idx_c], is_explicit_close=True)
                    if parsed_arr_ns is None:
                        return None, "malformed_feed_file:csv_invalid_arrival_timestamp", None
                    _record_ts_ns(parsed_arr_ns, row_idx=row_idx, col_key=f"{idx_c}:{h}", is_arrival=True)
                row_idx += 1
            if headers is None or row_idx == 0:
                return None, "malformed_feed_file:csv_no_data_rows", None
        except csv.Error:
            return None, "malformed_feed_file:csv_syntax_error", None
        except Exception:
            return None, "malformed_feed_file:csv_io_error", None
    elif suf == ".parquet":
        try:
            if len(raw_bytes) < 12 or raw_bytes[:4] != b"PAR1" or raw_bytes[-4:] != b"PAR1":
                return None, "malformed_feed_file:parquet_bad_magic", None
            import pandas as pd
            import pyarrow as pa
            import pyarrow.parquet as pq

            pf = pq.ParquetFile(pa.BufferReader(raw_bytes), page_checksum_verification=True)
            try:
                table = pf.read()
            finally:
                pf.close()
            df = table.to_pandas()
            if df is None or len(df) == 0:
                return None, "malformed_feed_file:parquet_empty_rows", None
            norm_pq_cols = [str(c).strip().lower() for c in df.columns]
            if len(set(norm_pq_cols)) != len(norm_pq_cols):
                return None, "malformed_feed_file:parquet_duplicate_columns", None
            if not any(c in req_val_fields for c in norm_pq_cols):
                _note_deferred("malformed_feed_file:missing_required_value_column")
            # Check primary market value columns (reject boolean dtypes/cells; c/close must be finite & > 0; rate/fundingRate/p must be finite)!
            for vcol in df.columns:
                vcol_l = str(vcol).strip().lower()
                if vcol_l in _MARKET_VALUE_FIELD_NAMES:
                    pos_only = vcol_l in _MARKET_PRICE_FIELD_NAMES
                    raw_col = df[vcol]
                    if pd.api.types.is_bool_dtype(raw_col):
                        row_value_bad.update(range(len(df)))
                        continue
                    raw_list = raw_col.tolist()
                    vser = pd.to_numeric(raw_col, errors="coerce").to_numpy(dtype=float)
                    for r_i, fv in enumerate(vser):
                        if isinstance(raw_list[r_i], bool):
                            row_value_bad.add(r_i)
                            continue
                        fvv = float(fv)
                        if (not math.isfinite(fvv)) or (pos_only and fvv <= 0.0):
                            row_value_bad.add(r_i)
            if not isinstance(df.index, pd.RangeIndex):
                idx_list = df.index.tolist()
                for r_i, iv in enumerate(idx_list):
                    if iv is None or pd.isna(iv):
                        _note_deferred("malformed_feed_file:parquet_null_index_timestamp")
                        continue
                    parsed_ns = _parse_iso_or_epoch_ns(iv, is_explicit_close=False)
                    if parsed_ns is not None:
                        adj_ns, off_g = _adjust_open_labelled_bar_close_ns_with_grid(
                            parsed_ns, path=path, col_name="index", raw_str=str(iv)
                        )
                        _record_ts_ns(adj_ns, row_idx=r_i, col_key="index", is_off_grid=off_g)
            for col in df.columns:
                col_l = str(col).strip().lower()
                if col_l in _ALL_TIME_FIELD_NAMES:
                    col_list = df[col].tolist()
                    is_arr = col_l in _ARRIVAL_FIELD_NAMES
                    is_exp_close = is_arr or ("close" in col_l)
                    for r_i, val in enumerate(col_list):
                        try:
                            if val is None or pd.isna(val):
                                _note_deferred("malformed_feed_file:parquet_null_timestamp_cell")
                                continue
                            parsed_ns = _parse_iso_or_epoch_ns(val, is_explicit_close=is_exp_close)
                            if parsed_ns is None:
                                return None, "malformed_feed_file:parquet_invalid_timestamp", None
                            adj_ns, off_g = _adjust_open_labelled_bar_close_ns_with_grid(
                                parsed_ns, path=path, col_name=col_l, raw_str=str(val)
                            )
                            _record_ts_ns(adj_ns, row_idx=r_i, col_key=col_l, is_arrival=is_arr, is_off_grid=off_g)
                        except Exception:
                            return None, "malformed_feed_file:parquet_timestamp_error", None
            if len(row_mins_ns) < len(df):
                _note_deferred("malformed_feed_file:parquet_row_missing_timestamp")
        except Exception:
            return None, "malformed_feed_file:parquet_read_or_checksum_error", None

    # HIGH #2: Conflicting bar-close timestamps on any row (e.g. index=Nov 10 vs bar_close_ts_ms=Nov 18) fail closed!
    for r_i, min_b_ns in row_mins_ns.items():
        max_b_ns = row_bar_max_ns.get(r_i, min_b_ns)
        if min_b_ns != max_b_ns:
            _note_deferred("malformed_feed_file:conflicting_row_bar_timestamps")
            break
    # Round 23 HIGH #3: Row-level funding timestamp uniqueness & monotonicity across ALL timestamp field aliases (time vs timestamp!)
    if is_funding_feed and row_mins_ns:
        seen_f_row_ns: set[int] = set()
        prev_f_row_ns: Optional[int] = None
        for r_i in sorted(row_mins_ns.keys()):
            cur_f_ns = row_mins_ns[r_i]
            if cur_f_ns in seen_f_row_ns:
                _note_deferred("malformed_feed_file:duplicate_funding_timestamp")
                break
            if prev_f_row_ns is not None and cur_f_ns < prev_f_row_ns:
                _note_deferred("malformed_feed_file:non_monotonic_timestamps")
                break
            seen_f_row_ns.add(cur_f_ns)
            prev_f_row_ns = cur_f_ns
    # HIGH #2 & #5 (Round 20): Check BOTH row_arr_max_ns (> bar close) AND row_arr_min_ns (< bar close) so a valid
    # received_ts can NEVER mask a premature arrival_ts (or vice versa) on the same row!
    for r_i, arr_max_ns in row_arr_max_ns.items():
        min_b_ns = row_mins_ns.get(r_i)
        if min_b_ns is not None and arr_max_ns > min_b_ns:
            _note_deferred("malformed_feed_file:late_arrival_after_bar_close")
            break
    for r_i, arr_min_ns in row_arr_min_ns.items():
        min_b_ns = row_mins_ns.get(r_i)
        if min_b_ns is not None and arr_min_ns < min_b_ns:
            _note_deferred("malformed_feed_file:premature_arrival_before_bar_close")
            break
    # HIGH #3: Non-finite primary market values (e.g. NaN close) cannot mask stale usable prices -> fail closed!
    if row_value_bad:
        _note_deferred("malformed_feed_file:non_finite_market_value")

    if not row_mins_ns or all_max_ns is None:
        return None, "malformed_feed_file:no_valid_timestamps", None
    usable_rows = [r_i for r_i in row_mins_ns.keys() if r_i not in row_value_bad]
    if not usable_rows:
        return None, "malformed_feed_file:no_finite_market_values", None
    latest_valid_row_min_ns = row_mins_ns[max(usable_rows)]
    return (latest_valid_row_min_ns, all_max_ns), deferred_err, (raw_bytes if deferred_err is None else None)


def _inspect_feed_file_bounds(path: Path) -> Tuple[Optional[tuple[float, float]], Optional[str]]:
    """Strict fail-closed feed file inspector returning ((latest_valid_row_min, overall_max), error_reason)."""
    bounds, err, _ = _inspect_feed_file_with_bytes(path)
    return bounds, err


def _extract_latest_market_bar_ts_bounds(path: Path) -> Optional[tuple[float, float]]:
    """Read ALL rows & timestamp fields and return (latest_row_min_close_ts, overall_max_close_ts)."""
    bounds, _ = _inspect_feed_file_bounds(path)
    return bounds


def _extract_latest_market_bar_ts(path: Path) -> Optional[float]:
    """Return latest bar close timestamp across all timestamp fields on the final row."""
    bounds = _extract_latest_market_bar_ts_bounds(path)
    return bounds[1] if bounds is not None else None


def check_live_data_freshness(
    root: Path,
    *,
    now_ts: Optional[float] = None,
    max_age_hours: float = MAX_DATA_AGE_HOURS,
    max_future_skew_s: float = MAX_FUTURE_SKEW_SECONDS,
    check_mtime_skew: bool = True,
    _snapshot_out: Optional[Dict[Path, bytes]] = None,
) -> Dict[str, Any]:
    """Fail-closed freshness check verifying BOTH file mtime AND actual market bar timestamps.

    When ``_snapshot_out`` is provided, stores the exact validated raw bytes of every clean feed
    file so downstream disk loaders consume the identical validated snapshot with zero TOCTOU race.
    """
    root_p = Path(root).resolve()
    now_raw = time.time() if now_ts is None else now_ts
    now_val = float(now_raw)
    if not math.isfinite(now_val) or now_val <= 0.0:
        raise ValueError(f"Invalid now_ts: {now_ts!r}")
    now_ns = gm._ts_to_exact_floor_ns(now_raw)

    required_dirs = (
        ("hl_live_d1", "data/hl/live/d1"),
        ("hl_live_funding", "data/hl/live/funding"),
    )
    optional_dirs = (
        ("hl_live_premium", "data/hl/live/premium"),
        ("live_hl_1h", "data/live_hl"),
        ("etf_live", "data/etf_live"),
    )
    checks: Dict[str, Dict[str, Any]] = {}
    reasons: List[str] = []

    for is_req, group in ((True, required_dirs), (False, optional_dirs)):
        for key, rel in group:
            dpath = root_p / rel
            try:
                is_dir_ok = dpath.is_dir()
            except OSError:
                checks[key] = {"path": rel, "required": is_req, "files": 0, "fresh": False, "age_hours": None, "reason": "malformed_feed_file:dir_permission_error"}
                reasons.append(f"{key}:malformed_feed_file:dir_permission_error")
                continue
            if not is_dir_ok:
                checks[key] = {"path": rel, "required": is_req, "files": 0, "fresh": False, "age_hours": None, "reason": "missing_dir"}
                if is_req:
                    reasons.append(f"{key}:missing_dir")
                continue
            cand_files: List[tuple[float, Path]] = []
            io_dir_err: Optional[str] = None
            try:
                entries = list(dpath.iterdir())
            except OSError:
                io_dir_err = "malformed_feed_file:dir_io_or_permission_error"
                entries = []
            if io_dir_err is not None:
                checks[key] = {"path": rel, "required": is_req, "files": 0, "fresh": False, "age_hours": None, "reason": io_dir_err}
                reasons.append(f"{key}:{io_dir_err}")
                continue
            stat_err_file: Optional[Path] = None
            for p in entries:
                try:
                    if p.is_file() and p.suffix.lower() in (".parquet", ".csv", ".jsonl"):
                        cand_files.append((float(p.stat().st_mtime), p))
                except OSError:
                    if stat_err_file is None:
                        stat_err_file = p
            if stat_err_file is not None:
                checks[key] = {"path": rel, "required": is_req, "files": len(cand_files), "fresh": False, "age_hours": None, "sample_file": stat_err_file.name, "reason": "malformed_feed_file:io_permission_error"}
                reasons.append(f"{key}:malformed_feed_file:io_permission_error:{stat_err_file.name}")
                continue
            if not cand_files:
                checks[key] = {"path": rel, "required": is_req, "files": 0, "fresh": False, "age_hours": None, "reason": "no_nonempty_files"}
                if is_req:
                    reasons.append(f"{key}:no_nonempty_files")
                continue
            cand_files.sort(key=lambda pair: (pair[0], pair[1].name), reverse=True)
            newest_mtime, newest_path = cand_files[0]
            skew_s = newest_mtime - now_val
            if check_mtime_skew and skew_s > max_future_skew_s:
                checks[key] = {"path": rel, "required": is_req, "files": len(cand_files), "fresh": False, "age_hours": 999.0, "future_skew_s": round(skew_s, 2), "reason": "future_timestamp_skew"}
                # Future clock skew in ANY live feed directory (required OR optional) fails closed!
                reasons.append(f"{key}:future_skew_{skew_s:.1f}s")
                continue
            # Exhaustively scan ALL feed files in the directory (zero sampling cap!) so an unclosed,
            # malformed, or stale core file behind 25+ newer valid files can NEVER be skipped!
            mtime_age_h = max(0.0, (now_val - newest_mtime) / 3600.0)
            bar_bounds: Optional[tuple[float, float]] = None
            unclosed_hit: Optional[tuple[Path, float]] = None
            malformed_hit: Optional[tuple[Path, str]] = None
            core_worst: Optional[tuple[float, Path, float, float]] = None
            for file_mtime, ip in cand_files:
                ib_ns, ierr, raw_b = _inspect_feed_file_with_bytes_ns(ip)
                ib = (ib_ns[0] / 1e9, ib_ns[1] / 1e9) if ib_ns is not None else None
                if ip == newest_path:
                    bar_bounds = ib
                # Exact integer-nanosecond cutoff check (zero float64 sub-microsecond rounding loss!)
                if ib_ns is not None and ib_ns[1] > now_ns:
                    unclosed_hit = (ip, (ib_ns[1] - now_ns) / 1e9)
                    break
                if ierr is not None:
                    malformed_hit = (ip, ierr)
                    break
                if _snapshot_out is not None and raw_b is not None:
                    # Key strictly by LOGICAL path under root_p (NOT ip.resolve()) so a junction live dir
                    # like data/etf_live -> data/etf can NEVER materialize back into data/etf!
                    _snapshot_out[root_p / rel / ip.name] = raw_b
                # EVERY file in required live directories (BTC, ATOM, SOL, etc.) MUST satisfy freshness independently
                # so no consumed Top-150 or core file can ever borrow freshness from another newer file!
                if is_req and ib_ns is not None:
                    c_mtime_h = max(0.0, (now_val - file_mtime) / 3600.0)
                    c_bar_h = max(0.0, (now_ns - ib_ns[0]) / (3600.0 * _NS_PER_SEC))
                    c_eff_h = max(c_mtime_h, c_bar_h)
                    if core_worst is None or c_eff_h > core_worst[0]:
                        core_worst = (c_eff_h, ip, c_mtime_h, c_bar_h)
            if unclosed_hit is not None:
                hit_p, hit_skew = unclosed_hit
                checks[key] = {
                    "path": rel,
                    "required": is_req,
                    "files": len(cand_files),
                    "fresh": False,
                    "age_hours": round(mtime_age_h, 2),
                    "bar_age_hours": 999.0,
                    "future_skew_s": round(hit_skew, 2),
                    "sample_file": hit_p.name,
                    "reason": "future_or_unclosed_bar_timestamp",
                }
                # Unclosed/future bar in ANY live feed directory (required OR optional like etf_live!) fails closed!
                reasons.append(f"{key}:future_bar_skew_{hit_skew:.1f}s")
                continue
            if malformed_hit is not None:
                bad_p, bad_err = malformed_hit
                checks[key] = {
                    "path": rel,
                    "required": is_req,
                    "files": len(cand_files),
                    "fresh": False,
                    "age_hours": round(mtime_age_h, 2),
                    "bar_age_hours": None,
                    "sample_file": bad_p.name,
                    "reason": bad_err,
                }
                reasons.append(f"{key}:{bad_err}")
                continue
            if bar_bounds is None:
                checks[key] = {
                    "path": rel,
                    "required": is_req,
                    "files": len(cand_files),
                    "fresh": False,
                    "age_hours": round(mtime_age_h, 2),
                    "bar_age_hours": None,
                    "sample_file": newest_path.name,
                    "reason": "unparseable_or_empty_market_rows",
                }
                if is_req:
                    reasons.append(f"{key}:unparseable_market_rows")
                continue
            bar_min_ts, bar_max_ts = bar_bounds
            bar_skew_s = bar_max_ts - now_val
            # Strict closed-bar availability (GROUND_TRUTH.md §2): ZERO future grace on bar close (even 1s before close fails closed!)
            if bar_skew_s > 0.0:
                checks[key] = {
                    "path": rel,
                    "required": is_req,
                    "files": len(cand_files),
                    "fresh": False,
                    "age_hours": round(mtime_age_h, 2),
                    "bar_age_hours": 999.0,
                    "future_skew_s": round(bar_skew_s, 2),
                    "sample_file": newest_path.name,
                    "reason": "future_or_unclosed_bar_timestamp",
                }
                if is_req:
                    reasons.append(f"{key}:future_bar_skew_{bar_skew_s:.1f}s")
                continue
            bar_age_h = max(0.0, (now_val - bar_min_ts) / 3600.0)
            eff_age_h = max(mtime_age_h, bar_age_h)
            sample_name = newest_path.name
            if core_worst is not None and core_worst[0] > eff_age_h:
                eff_age_h, worst_p, mtime_age_h, bar_age_h = core_worst
                sample_name = worst_p.name
            fresh = eff_age_h <= max_age_hours
            checks[key] = {
                "path": rel,
                "required": is_req,
                "files": len(cand_files),
                "fresh": fresh,
                "age_hours": round(mtime_age_h, 2),
                "bar_age_hours": round(bar_age_h, 2),
                "effective_age_hours": round(eff_age_h, 2),
                "sample_file": sample_name,
                "reason": "ok" if fresh else "stale",
            }
            if is_req and not fresh:
                reasons.append(f"{key}:stale_{eff_age_h:.1f}h")

    return {
        "passed": len(reasons) == 0,
        "reasons": reasons,
        "max_age_hours": max_age_hours,
        "max_future_skew_s": max_future_skew_s,
        "checked_utc": (_EPOCH_UTC + timedelta(seconds=(now_ns // _NS_PER_SEC))).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "feeds": checks,
    }


def verify_forward_shadow_ledger(ledger_path: Path) -> Dict[str, Any]:
    if not ledger_path.exists():
        return {"valid": False, "entries": 0, "head_sha256": "0" * 64, "error": "missing"}
    lines = [ln for ln in ledger_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    prev = "0" * 64
    prev_as_of_ns: Optional[int] = None
    for idx, line in enumerate(lines):
        try:
            obj = gm.loads_strict_json_object(line)
        except Exception as exc:
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": f"json_error:{exc}"}
        if obj.get("seq") != idx or obj.get("prev_sha256") != prev:
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": "chain_break"}
        cur_as_of_ns = _parse_iso_or_epoch_ns(obj.get("as_of_utc"))
        if cur_as_of_ns is None:
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": "invalid_as_of_utc"}
        if prev_as_of_ns is not None and cur_as_of_ns <= prev_as_of_ns:
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": "non_monotonic_or_duplicate_as_of_utc"}
        exp = obj.get("entry_sha256")
        body = {k: v for k, v in obj.items() if k != "entry_sha256"}
        calc = hashlib.sha256(_dumps(body).encode("utf-8")).hexdigest()
        if calc != exp:
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": "hash_mismatch"}
        prev = calc
        prev_as_of_ns = cur_as_of_ns
    return {"valid": True, "entries": len(lines), "head_sha256": prev, "error": None}


def _latest_live_market_mtime(root_p: Path) -> Optional[float]:
    """Return the newest mtime across on-disk live market feed files (HL, ETF, and live_multi_venue), or None."""
    newest: Optional[float] = None
    all_dirs = _LIVE_MARKET_FEED_DIRS + tuple(rel for _, rel in _MULTI_VENUE_FEED_DIRS)
    for rel in all_dirs:
        dpath = root_p / rel
        try:
            if not dpath.is_dir():
                continue
            for p in dpath.iterdir():
                try:
                    if p.is_file() and p.suffix.lower() in (".parquet", ".csv", ".jsonl"):
                        mt = float(p.stat().st_mtime)
                        if math.isfinite(mt) and (newest is None or mt > newest):
                            newest = mt
                except OSError:
                    continue
        except OSError:
            continue
    return newest


# ---------------------------------------------------------------------------
# Wave 21 Per-Venue Freshness Diagnostics (HL + ETF + data/live_multi_venue)
# ---------------------------------------------------------------------------
def inspect_multi_venue_freshness(
    root: Path,
    *,
    now_ts: Optional[Any] = None,
    max_age_hours: float = MAX_DATA_AGE_HOURS,
    max_future_skew_s: float = MAX_FUTURE_SKEW_SECONDS,
) -> Dict[str, Any]:
    """Per-venue freshness diagnostics across HL live dirs, ETF live, and `data/live_multi_venue/`.

    Explicitly separates HL vs non-HL feeds and reports ``fresh`` / ``stale`` / ``absent`` with
    exact ``age_hours`` per venue — NEVER blending stale non-HL feeds into fake "live" status.
    """
    root_p = Path(root).resolve()
    now_raw: Any = time.time() if now_ts is None else now_ts
    now_val = float(now_raw)
    if not math.isfinite(now_val) or now_val <= 0.0:
        raise ValueError(f"Invalid now_ts: {now_ts!r}")
    now_ns = gm._ts_to_exact_floor_ns(now_raw)
    checked_utc = (_EPOCH_UTC + timedelta(seconds=(now_ns // _NS_PER_SEC))).strftime("%Y-%m-%dT%H:%M:%SZ")

    venue_dirs: Tuple[Tuple[str, str, bool], ...] = (
        ("hl_live_d1", "data/hl/live/d1", True),
        ("hl_live_funding", "data/hl/live/funding", True),
        ("hl_live_premium", "data/hl/live/premium", True),
        ("live_hl_1h", "data/live_hl", True),
        ("etf_live_mt5", "data/etf_live", False),
        ("binance_perp_d1", "data/live_multi_venue/binance/perp_d1", False),
        ("binance_spot_d1", "data/live_multi_venue/binance/spot_d1", False),
        ("binance_funding", "data/live_multi_venue/binance/funding", False),
        ("okx_perp_d1", "data/live_multi_venue/okx/perp_d1", False),
        ("bybit_perp_d1", "data/live_multi_venue/bybit/perp_d1", False),
    )

    venues: Dict[str, Dict[str, Any]] = {}
    fresh_list: List[str] = []
    stale_list: List[str] = []
    absent_list: List[str] = []

    for vkey, rel, is_hl in venue_dirs:
        dpath = root_p / rel
        try:
            exists_dir = dpath.is_dir()
        except OSError:
            venues[vkey] = {
                "path": rel,
                "is_hl_venue": is_hl,
                "status": "stale",
                "fresh_within_48h": False,
                "integrity_ok": False,
                "files": 0,
                "age_hours": None,
                "mtime_age_hours": None,
                "bar_age_hours": None,
                "last_bar_date": None,
                "reason": "dir_permission_error",
            }
            stale_list.append(vkey)
            continue

        if not exists_dir:
            venues[vkey] = {
                "path": rel,
                "is_hl_venue": is_hl,
                "status": "absent",
                "fresh_within_48h": False,
                "integrity_ok": True,
                "files": 0,
                "age_hours": None,
                "mtime_age_hours": None,
                "bar_age_hours": None,
                "last_bar_date": None,
                "reason": "absent",
            }
            absent_list.append(vkey)
            continue

        cand_files: List[Tuple[float, Path]] = []
        io_err = False
        try:
            for p in dpath.iterdir():
                try:
                    if p.is_file() and p.suffix.lower() in (".parquet", ".csv", ".jsonl"):
                        cand_files.append((float(p.stat().st_mtime), p))
                except OSError:
                    io_err = True
        except OSError:
            io_err = True

        if io_err:
            venues[vkey] = {
                "path": rel,
                "is_hl_venue": is_hl,
                "status": "stale",
                "fresh_within_48h": False,
                "integrity_ok": False,
                "files": len(cand_files),
                "age_hours": None,
                "mtime_age_hours": None,
                "bar_age_hours": None,
                "last_bar_date": None,
                "reason": "io_permission_error",
            }
            stale_list.append(vkey)
            continue

        if not cand_files:
            venues[vkey] = {
                "path": rel,
                "is_hl_venue": is_hl,
                "status": "absent",
                "fresh_within_48h": False,
                "integrity_ok": True,
                "files": 0,
                "age_hours": None,
                "mtime_age_hours": None,
                "bar_age_hours": None,
                "last_bar_date": None,
                "reason": "no_files",
            }
            absent_list.append(vkey)
            continue

        cand_files.sort(key=lambda pair: (pair[0], pair[1].name), reverse=True)
        newest_mtime, newest_path = cand_files[0]
        mtime_skew_s = newest_mtime - now_val
        mtime_age_h = max(0.0, (now_val - newest_mtime) / 3600.0)
        if mtime_skew_s > max_future_skew_s:
            venues[vkey] = {
                "path": rel,
                "is_hl_venue": is_hl,
                "status": "stale",
                "fresh_within_48h": False,
                "integrity_ok": False,
                "files": len(cand_files),
                "age_hours": 999.0,
                "mtime_age_hours": 999.0,
                "bar_age_hours": None,
                "last_bar_date": None,
                "sample_file": newest_path.name,
                "future_skew_s": round(mtime_skew_s, 2),
                "reason": "future_timestamp_skew",
            }
            stale_list.append(vkey)
            continue

        newest_bounds_ns: Optional[Tuple[int, int]] = None
        unclosed_file: Optional[Tuple[str, float]] = None
        malformed_file: Optional[Tuple[str, str]] = None
        for _, ip in cand_files:
            ib_ns, ierr, _ = _inspect_feed_file_with_bytes_ns(ip)
            if ip == newest_path:
                newest_bounds_ns = ib_ns
            if ib_ns is not None and ib_ns[1] > now_ns:
                unclosed_file = (ip.name, (ib_ns[1] - now_ns) / 1e9)
                break
            if ierr is not None:
                malformed_file = (ip.name, ierr)
                break

        if unclosed_file is not None:
            venues[vkey] = {
                "path": rel,
                "is_hl_venue": is_hl,
                "status": "stale",
                "fresh_within_48h": False,
                "integrity_ok": False,
                "files": len(cand_files),
                "age_hours": 999.0,
                "mtime_age_hours": round(mtime_age_h, 2),
                "bar_age_hours": 999.0,
                "last_bar_date": None,
                "sample_file": unclosed_file[0],
                "future_skew_s": round(unclosed_file[1], 2),
                "reason": "future_or_unclosed_bar_timestamp",
            }
            stale_list.append(vkey)
            continue

        if malformed_file is not None or newest_bounds_ns is None:
            bad_name = malformed_file[0] if malformed_file else newest_path.name
            bad_reason = malformed_file[1] if malformed_file else "unparseable_or_empty_market_rows"
            venues[vkey] = {
                "path": rel,
                "is_hl_venue": is_hl,
                "status": "stale",
                "fresh_within_48h": False,
                "integrity_ok": False,
                "files": len(cand_files),
                "age_hours": round(mtime_age_h, 2),
                "mtime_age_hours": round(mtime_age_h, 2),
                "bar_age_hours": None,
                "last_bar_date": None,
                "sample_file": bad_name,
                "reason": bad_reason,
            }
            stale_list.append(vkey)
            continue

        bar_min_ns, _ = newest_bounds_ns
        bar_age_h = max(0.0, (now_ns - bar_min_ns) / (3600.0 * _NS_PER_SEC))
        eff_age_h = max(mtime_age_h, bar_age_h)
        cadence = _classify_feed_cadence(newest_path)
        bar_dt = _EPOCH_UTC + timedelta(seconds=(bar_min_ns // _NS_PER_SEC))
        if cadence == "daily":
            last_bar_date = (bar_dt - timedelta(days=1)).strftime("%Y-%m-%d")
        else:
            last_bar_date = bar_dt.strftime("%Y-%m-%d")

        is_fresh = eff_age_h <= max_age_hours
        v_status = "fresh" if is_fresh else "stale"
        venues[vkey] = {
            "path": rel,
            "is_hl_venue": is_hl,
            "status": v_status,
            "fresh_within_48h": is_fresh,
            "integrity_ok": True,
            "files": len(cand_files),
            "age_hours": round(eff_age_h, 2),
            "mtime_age_hours": round(mtime_age_h, 2),
            "bar_age_hours": round(bar_age_h, 2),
            "last_bar_date": last_bar_date,
            "sample_file": newest_path.name,
            "reason": "ok" if is_fresh else "stale",
        }
        if is_fresh:
            fresh_list.append(vkey)
        else:
            stale_list.append(vkey)

    refresh_status_path = root_p / "data" / "live_multi_venue" / "refresh_status.json"
    refresh_status_meta: Dict[str, Any] = {
        "present": False,
        "as_of_utc": None,
        "all_ok": None,
        "cutoff_closed_bar_date": None,
    }
    try:
        if refresh_status_path.is_file():
            rs_obj = gm.loads_strict_json_object(refresh_status_path.read_text(encoding="utf-8"))
            refresh_status_meta = {
                "present": True,
                "as_of_utc": rs_obj.get("as_of_utc"),
                "all_ok": bool(rs_obj.get("all_ok") is True),
                "cutoff_closed_bar_date": rs_obj.get("cutoff_closed_bar_date"),
            }
    except Exception:
        refresh_status_meta["error"] = "unreadable_refresh_status"

    non_hl_keys = [k for k, v in venues.items() if not v["is_hl_venue"]]
    non_hl_fresh = [k for k in non_hl_keys if venues[k]["status"] == "fresh"]
    non_hl_stale = [k for k in non_hl_keys if venues[k]["status"] == "stale"]
    non_hl_absent = [k for k in non_hl_keys if venues[k]["status"] == "absent"]
    hl_core_ok = (
        venues.get("hl_live_d1", {}).get("status") == "fresh"
        and venues.get("hl_live_funding", {}).get("status") == "fresh"
    )

    return {
        "checked_utc": checked_utc,
        "max_age_hours": float(max_age_hours),
        "hl_live_ready": hl_core_ok,
        "non_hl_live_ready": len(non_hl_fresh) > 0 and len(non_hl_stale) == 0,
        "any_non_hl_stale": len(non_hl_stale) > 0,
        "fresh_venues": fresh_list,
        "stale_venues": stale_list,
        "absent_venues": absent_list,
        "non_hl_fresh_venues": non_hl_fresh,
        "non_hl_stale_venues": non_hl_stale,
        "non_hl_absent_venues": non_hl_absent,
        "refresh_status": refresh_status_meta,
        "venues": venues,
    }


# ---------------------------------------------------------------------------
# Wave 21 Independent Incremental $200,000.00 Forward Paper-Fill Book
# ---------------------------------------------------------------------------
def _dec_usd(val: Any) -> Decimal:
    """Exact Decimal monetary quantization to $0.01 (ROUND_HALF_UP), normalizing -0.00 to 0.00."""
    if isinstance(val, bool) or val is None:
        raise ValueError(f"Invalid monetary value: {val!r}")
    if isinstance(val, Decimal):
        d = val
    elif isinstance(val, int):
        d = Decimal(val)
    elif isinstance(val, str):
        d = Decimal(val.strip())
    elif isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"Non-finite monetary float: {val!r}")
        d = Decimal(repr(0.0 if val == 0.0 else val))
    else:
        raise ValueError(f"Unsupported monetary value type: {type(val).__name__}")
    if not d.is_finite():
        raise ValueError(f"Non-finite Decimal monetary value: {val!r}")
    q = d.quantize(_PAPER_CENT, rounding=ROUND_HALF_UP)
    return _PAPER_ZERO if q == _PAPER_ZERO else q


def _floor_weight6(val: float) -> float:
    if not math.isfinite(val):
        return 0.0
    sign = -1.0 if val < 0.0 else 1.0
    mag = math.floor(abs(val) * 1_000_000.0) / 1_000_000.0
    return 0.0 if mag <= 1e-9 else (sign * mag)


def _normalize_venue_shares(raw_shares: Optional[Mapping[str, Any]]) -> Dict[str, float]:
    base = dict(gm.DEFAULT_VENUE_COLLATERAL_SHARES)
    if isinstance(raw_shares, Mapping) and raw_shares:
        parsed: Dict[str, float] = {}
        for vb in gm.VENUE_BUCKETS:
            v = raw_shares.get(vb)
            if v is not None and not isinstance(v, bool):
                try:
                    fv = float(v)
                    if math.isfinite(fv) and fv > 0.0:
                        parsed[vb] = fv
                except (TypeError, ValueError):
                    pass
        if parsed and sum(parsed.values()) > 0.0:
            base = {vb: parsed.get(vb, 0.005) for vb in gm.VENUE_BUCKETS}
    tot = sum(base.values())
    return {vb: round(base[vb] / tot, 6) for vb in gm.VENUE_BUCKETS}


def _sleeve_cost_breakdown_bp(sleeve_id: str, sl: Optional[gm.GrandSleeveSeries]) -> Tuple[float, Dict[str, float]]:
    """Return explicit per-side no-mid-fill crossing cost in bps and venue split."""
    sid_l = str(sleeve_id).lower()
    splits = gm._sleeve_venue_exposures(sl) if sl is not None else {"hyperliquid_perp": 1.0}
    if "spot" in sid_l or (sl is not None and sl.pillar == "SPOT_BASIS_DELIST_NOTICES"):
        if "spot" in sid_l and "basis" not in sid_l:
            return float(PAPER_BOOK_VENUE_COST_MODEL_BP["spot_leg"]["total_side_bp"]), {"spot_leg": 1.0}
        # Spot-perp basis pays explicit 10bp spot leg + 7bp perp leg weighted equally (8.5bp blended)
        spot_bp = float(PAPER_BOOK_VENUE_COST_MODEL_BP["spot_leg"]["total_side_bp"])
        perp_bp = float(PAPER_BOOK_VENUE_COST_MODEL_BP["binance_cex"]["total_side_bp"])
        return round(0.5 * spot_bp + 0.5 * perp_bp, 4), dict(splits)
    tot_w = sum(splits.values()) or 1.0
    blended = 0.0
    for vb, frac in splits.items():
        spec = PAPER_BOOK_VENUE_COST_MODEL_BP.get(vb, PAPER_BOOK_VENUE_COST_MODEL_BP["hyperliquid_perp"])
        blended += (frac / tot_w) * float(spec["total_side_bp"])
    return round(blended, 4), dict(splits)


def _clamp_weights_standalone_venue_margin(
    target_weights: Mapping[str, float],
    sleeve_map: Mapping[str, gm.GrandSleeveSeries],
    venue_shares: Mapping[str, float],
    *,
    margin_rate: float = PAPER_BOOK_MARGIN_RATE_PER_GROSS,
    max_util: float = PAPER_BOOK_MAX_VENUE_MARGIN_UTIL,
) -> Tuple[Dict[str, float], Dict[str, float], float, float]:
    """Enforce strict <= 80% standalone per-venue margin utilization (zero cross-venue netting)."""
    weights: Dict[str, float] = {}
    for sid, raw_w in sorted(target_weights.items()):
        if isinstance(raw_w, bool) or raw_w is None:
            continue
        fw = float(raw_w)
        if math.isfinite(fw) and abs(fw) > 1e-6:
            weights[str(sid)] = fw

    norm_shares = _normalize_venue_shares(venue_shares)
    splits_map: Dict[str, Dict[str, float]] = {
        sid: (gm._sleeve_venue_exposures(sleeve_map[sid]) if sid in sleeve_map else {"hyperliquid_perp": 1.0})
        for sid in weights
    }

    cap_safe = max_util * _PAPER_ULP_SAFE
    for _ in range(12):
        venue_gross: Dict[str, float] = {vb: 0.0 for vb in gm.VENUE_BUCKETS}
        for sid, sw in weights.items():
            for vb, frac in splits_map[sid].items():
                venue_gross[vb] = venue_gross.get(vb, 0.0) + abs(sw) * frac
        breached = False
        for vb, vg in venue_gross.items():
            if vg <= 1e-12:
                continue
            v_sh = max(0.005, float(norm_shares.get(vb, 0.05)))
            v_util = (vg * margin_rate) / v_sh
            if v_util > cap_safe:
                scale = (cap_safe / v_util) * _PAPER_ULP_SAFE
                for sid in list(weights.keys()):
                    if splits_map[sid].get(vb, 0.0) > 0.0:
                        weights[sid] *= scale
                breached = True
        if not breached:
            break

    agg_gross = sum(abs(v) for v in weights.values())
    max_agg_gross = cap_safe / max(0.01, margin_rate)
    if agg_gross > max_agg_gross and agg_gross > 1e-12:
        agg_scale = (max_agg_gross / agg_gross) * _PAPER_ULP_SAFE
        weights = {sid: w * agg_scale for sid, w in weights.items()}

    clamped: Dict[str, float] = {}
    for sid in sorted(weights.keys()):
        q = _floor_weight6(weights[sid])
        if abs(q) > 1e-6:
            clamped[sid] = q

    final_v_gross: Dict[str, float] = {vb: 0.0 for vb in gm.VENUE_BUCKETS}
    for sid, sw in clamped.items():
        for vb, frac in splits_map[sid].items():
            final_v_gross[vb] = final_v_gross.get(vb, 0.0) + abs(sw) * frac
    venue_utils: Dict[str, float] = {}
    for vb in gm.VENUE_BUCKETS:
        v_sh = max(0.005, float(norm_shares.get(vb, 0.05)))
        venue_utils[vb] = round(min(1.0, (final_v_gross.get(vb, 0.0) * margin_rate) / v_sh), 6)

    agg_util = round(min(1.0, sum(abs(v) for v in clamped.values()) * margin_rate), 6)
    max_v_util = round(max([agg_util] + list(venue_utils.values())), 6)
    return clamped, venue_utils, max_v_util, agg_util


def verify_paper_fills_ledger(ledger_path: Path) -> Dict[str, Any]:
    """Verify SHA-256 hash chain, strict RFC-8259 JSON, unique ascending bar dates, and $0.00 conservation."""
    if not ledger_path.exists():
        return {"valid": False, "entries": 0, "head_sha256": "0" * 64, "error": "missing"}
    try:
        lines = [ln for ln in ledger_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except OSError as exc:
        return {"valid": False, "entries": 0, "head_sha256": "0" * 64, "error": f"io_error:{exc}"}
    if not lines:
        return {"valid": False, "entries": 0, "head_sha256": "0" * 64, "error": "empty"}

    prev = "0" * 64
    seen_dates: set[str] = set()
    prev_bar_date: Optional[str] = None
    for idx, line in enumerate(lines):
        try:
            obj = gm.loads_strict_json_object(line)
        except Exception as exc:
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": f"json_error:{exc}"}
        if obj.get("seq") != idx or obj.get("prev_sha256") != prev:
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": "chain_break"}
        if obj.get("execution_mode") != EXECUTION_MODE or obj.get("live_order_capable") is not False:
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": "safety_contract_violation"}
        if obj.get("conservation_residual_usd") != "0.00":
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": "conservation_residual_nonzero"}
        b_date = str(obj.get("bar_date") or "").strip()
        if not b_date:
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": "missing_bar_date"}
        if b_date in seen_dates or (prev_bar_date is not None and b_date <= prev_bar_date):
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": "duplicate_or_non_monotonic_bar_date"}
        exp = obj.get("entry_sha256")
        body = {k: v for k, v in obj.items() if k != "entry_sha256"}
        calc = hashlib.sha256(_dumps(body).encode("utf-8")).hexdigest()
        if calc != exp:
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": "hash_mismatch"}
        prev = calc
        seen_dates.add(b_date)
        prev_bar_date = b_date
    return {
        "valid": True,
        "entries": len(lines),
        "head_sha256": prev,
        "last_bar_date": prev_bar_date,
        "error": None,
    }


def _compute_paper_book_plan(
    out_dir: Path,
    *,
    bar_date: Optional[str],
    as_of_utc: str,
    target_weights: Mapping[str, float],
    sleeve_map: Mapping[str, gm.GrandSleeveSeries],
    panel: gm.GrandMarketPanel,
    venue_shares: Mapping[str, float],
    starting_capital_usd: Decimal = PAPER_BOOK_STARTING_NAV_USD,
    provenance_tier: str = PROVENANCE_TIER,
) -> Dict[str, Any]:
    """Compute next independent incremental $200,000.00 forward paper-fill book state purely in memory."""
    _assert_not_state_mainnet(out_dir)
    state_path = out_dir / PAPER_BOOK_STATE_FILENAME
    fills_path = out_dir / PAPER_FILLS_LEDGER_FILENAME
    start_nav_d = _dec_usd(starting_capital_usd)
    if start_nav_d <= _PAPER_ZERO:
        raise ValueError(f"starting_capital_usd must be > 0, got {starting_capital_usd!r}")

    had_state = state_path.exists()
    had_fills = fills_path.exists()
    prev_fills_text = ""
    prev_head = "0" * 64
    prev_seq = 0
    existing_state: Optional[Dict[str, Any]] = None

    if had_fills:
        f_ver = verify_paper_fills_ledger(fills_path)
        if not f_ver["valid"]:
            raise ValueError(
                f"FAIL_CLOSED_CORRUPTED_PAPER_BOOK_LEDGER: existing paper fills ledger failed verification ({f_ver['error']})"
            )
        prev_fills_text = fills_path.read_text(encoding="utf-8")
        prev_head = str(f_ver["head_sha256"])
        prev_seq = int(f_ver["entries"])

    if had_state:
        if not had_fills:
            raise ValueError("FAIL_CLOSED_CORRUPTED_PAPER_BOOK_LEDGER: paper_book_state.json exists without paper_fills_ledger.jsonl")
        try:
            existing_state = gm.loads_strict_json_object(state_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ValueError(f"FAIL_CLOSED_CORRUPTED_PAPER_BOOK_LEDGER: invalid paper_book_state.json ({exc})") from exc
        if (
            existing_state.get("execution_mode") != EXECUTION_MODE
            or existing_state.get("live_order_capable") is not False
            or str(existing_state.get("ledger_head_sha256") or "") != prev_head
            or int(existing_state.get("ledger_entries") or -1) != prev_seq
        ):
            raise ValueError("FAIL_CLOSED_CORRUPTED_PAPER_BOOK_LEDGER: paper_book_state.json disagrees with paper_fills_ledger.jsonl head")
    elif had_fills:
        raise ValueError("FAIL_CLOSED_CORRUPTED_PAPER_BOOK_LEDGER: paper_fills_ledger.jsonl exists without paper_book_state.json")

    clamped_w, v_utils, max_v_util, agg_util = _clamp_weights_standalone_venue_margin(
        target_weights, sleeve_map, venue_shares
    )
    norm_shares = _normalize_venue_shares(venue_shares)

    if not bar_date or not str(bar_date).strip():
        summary_empty = {
            "schema_version": PAPER_BOOK_SCHEMA_VERSION,
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "separate_from_historical_backtest": True,
            "starting_nav_usd": format(start_nav_d, "f"),
            "nav_usd": str(existing_state.get("nav_usd")) if existing_state else format(start_nav_d, "f"),
            "last_settled_date": existing_state.get("last_settled_date") if existing_state else None,
            "settled_bars": int(existing_state.get("settled_bars") or 0) if existing_state else 0,
            "settlement_action": "SKIPPED_NO_BAR_DATE",
            "settled_this_tick": False,
            "conservation_residual_usd": "0.00",
            "exact_conservation_passed": True,
            "max_venue_margin_util": max_v_util,
            "ledger_entries": prev_seq,
            "ledger_head_sha256": prev_head,
            "ledger_valid": True if had_fills else False,
        }
        return {"needs_write": False, "state": existing_state, "new_ledger_text": prev_fills_text, "summary": summary_empty}

    cur_bar = str(bar_date).strip()[:10]

    # Case 1: Fresh initialization on first tick (starts at exact $200,000.00)
    if existing_state is None:
        entry_body: Dict[str, Any] = {
            "seq": 0,
            "prev_sha256": "0" * 64,
            "schema_version": PAPER_BOOK_SCHEMA_VERSION,
            "execution_mode": EXECUTION_MODE,
            "provenance_tier": provenance_tier,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "event": "INCEPTION_INIT",
            "bar_date": cur_bar,
            "as_of_utc": as_of_utc,
            "starting_nav_usd": format(start_nav_d, "f"),
            "prev_nav_usd": format(start_nav_d, "f"),
            "nav_usd": format(start_nav_d, "f"),
            "mtm_pnl_usd": "0.00",
            "funding_pnl_usd": "0.00",
            "crossing_cost_usd": "0.00",
            "idle_yield_usd": "0.00",
            "insolvency_writeoff_usd": "0.00",
            "net_pnl_usd": "0.00",
            "conservation_residual_usd": "0.00",
            "aggregate_margin_util": agg_util,
            "max_venue_margin_util": max_v_util,
            "venue_margin_utils": v_utils,
            "held_weights": clamped_w,
            "fills": [],
        }
        entry = dict(entry_body)
        entry["entry_sha256"] = hashlib.sha256(_dumps(entry_body).encode("utf-8")).hexdigest()
        head_sha = entry["entry_sha256"]
        state_obj: Dict[str, Any] = {
            "schema_version": PAPER_BOOK_SCHEMA_VERSION,
            "book_id": "grand_main_forward_paper_book",
            "execution_mode": EXECUTION_MODE,
            "provenance_tier": provenance_tier,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "separate_from_historical_backtest": True,
            "as_of_utc": as_of_utc,
            "inception_bar_date": cur_bar,
            "last_settled_date": cur_bar,
            "settled_bars": 0,
            "initial_entry_settled": False,
            "insolvent": False,
            "starting_nav_usd": format(start_nav_d, "f"),
            "nav_usd": format(start_nav_d, "f"),
            "peak_nav_usd": format(start_nav_d, "f"),
            "cum_mtm_pnl_usd": "0.00",
            "cum_funding_pnl_usd": "0.00",
            "cum_crossing_cost_usd": "0.00",
            "cum_idle_yield_usd": "0.00",
            "cum_insolvency_writeoff_usd": "0.00",
            "cum_net_pnl_usd": "0.00",
            "conservation_residual_usd": "0.00",
            "exact_conservation_passed": True,
            "max_venue_margin_cap": PAPER_BOOK_MAX_VENUE_MARGIN_UTIL,
            "aggregate_margin_util": agg_util,
            "max_venue_margin_util": max_v_util,
            "venue_margin_utils": v_utils,
            "venue_collateral_shares": norm_shares,
            "cost_schedule_bp": PAPER_BOOK_VENUE_COST_MODEL_BP,
            "idle_yield_apy": format(PAPER_BOOK_IDLE_YIELD_APY, "f"),
            "held_weights": clamped_w,
            "last_settlement": {
                "event": "INCEPTION_INIT",
                "bar_date": cur_bar,
                "net_pnl_usd": "0.00",
                "mtm_pnl_usd": "0.00",
                "funding_pnl_usd": "0.00",
                "crossing_cost_usd": "0.00",
                "idle_yield_usd": "0.00",
                "fills_count": 0,
            },
            "ledger_entries": 1,
            "ledger_head_sha256": head_sha,
            "ledger_valid": True,
        }
        new_fills_text = _dumps(entry) + "\n"
        summary = _paper_book_summary_from_state(state_obj, settlement_action="INITIALIZED_FRESH_200K", settled_this_tick=True)
        return {"needs_write": True, "state": state_obj, "new_ledger_text": new_fills_text, "summary": summary}

    # Case 2: Duplicate or older bar_date -> IDEMPOTENT NO-OP (refuses duplicate settlement!)
    last_settled = str(existing_state.get("last_settled_date") or "").strip()
    if last_settled and cur_bar <= last_settled:
        summary = _paper_book_summary_from_state(
            existing_state,
            settlement_action="SKIPPED_DUPLICATE_BAR_DATE",
            settled_this_tick=False,
        )
        return {"needs_write": False, "state": existing_state, "new_ledger_text": prev_fills_text, "summary": summary}

    # Case 3: Strictly newer closed bar_date > last_settled_date -> Settle incrementally in exact Decimal!
    book_start_d = _dec_usd(existing_state["starting_nav_usd"])
    nav_d = _dec_usd(existing_state["nav_usd"])
    peak_nav_d = _dec_usd(existing_state.get("peak_nav_usd", existing_state["nav_usd"]))
    cum_mtm_d = _dec_usd(existing_state.get("cum_mtm_pnl_usd", "0.00"))
    cum_fund_d = _dec_usd(existing_state.get("cum_funding_pnl_usd", "0.00"))
    cum_cost_d = _dec_usd(existing_state.get("cum_crossing_cost_usd", "0.00"))
    cum_yield_d = _dec_usd(existing_state.get("cum_idle_yield_usd", "0.00"))
    cum_writeoff_d = _dec_usd(existing_state.get("cum_insolvency_writeoff_usd", "0.00"))
    settled_bars = int(existing_state.get("settled_bars") or 0)
    initial_entry_settled = bool(existing_state.get("initial_entry_settled") is True)
    insolvent = bool(existing_state.get("insolvent") is True)
    held_w: Dict[str, float] = {
        str(k): float(v)
        for k, v in (existing_state.get("held_weights") or {}).items()
        if not isinstance(v, bool) and v is not None and math.isfinite(float(v)) and abs(float(v)) > 1e-6
    }

    date_to_idx: Dict[str, int] = {str(d)[:10]: i for i, d in enumerate(panel.dates)}
    dates_to_settle = [str(d)[:10] for d in panel.dates if last_settled < str(d)[:10] <= cur_bar]
    if not dates_to_settle or dates_to_settle[-1] != cur_bar:
        if cur_bar not in dates_to_settle:
            dates_to_settle.append(cur_bar)
    dates_to_settle = sorted(set(dates_to_settle))

    seq_cursor = prev_seq
    head_cursor = prev_head
    appended_lines: List[str] = []
    last_settlement_info: Dict[str, Any] = dict(existing_state.get("last_settlement") or {})

    for step_idx, d_step in enumerate(dates_to_settle):
        is_final_step = step_idx == (len(dates_to_settle) - 1)
        p_idx = date_to_idx.get(d_step)
        prev_nav_step = nav_d

        # Causal positions held entering d_step (never lookahead!)
        _, held_v_utils, held_max_v_util, held_agg_util = _clamp_weights_standalone_venue_margin(
            held_w, sleeve_map, norm_shares
        )

        mtm_pnl_d = _PAPER_ZERO
        fund_pnl_d = _PAPER_ZERO
        if not insolvent and prev_nav_step > _PAPER_ZERO and p_idx is not None:
            for sid, sw in sorted(held_w.items()):
                sl = sleeve_map.get(sid)
                if sl is None or p_idx >= len(sl.daily_returns):
                    continue
                raw_r = sl.daily_returns[p_idx]
                if raw_r is None or isinstance(raw_r, bool) or not math.isfinite(float(raw_r)):
                    continue
                tot_r = float(raw_r)
                fund_r = 0.0
                if sl.daily_funding_returns is not None and p_idx < len(sl.daily_funding_returns):
                    raw_f = sl.daily_funding_returns[p_idx]
                    if raw_f is not None and not isinstance(raw_f, bool) and math.isfinite(float(raw_f)):
                        fund_r = float(raw_f)
                price_r = tot_r - fund_r
                mtm_pnl_d += _dec_usd(prev_nav_step * Decimal(repr(sw)) * Decimal(repr(price_r)))
                if abs(fund_r) > 0.0:
                    fund_pnl_d += _dec_usd(prev_nav_step * Decimal(repr(sw)) * Decimal(repr(fund_r)))

        idle_frac = max(0.0, 1.0 - held_agg_util)
        idle_yield_d = (
            _dec_usd(prev_nav_step * Decimal(repr(idle_frac)) * PAPER_BOOK_IDLE_YIELD_APY / Decimal("365"))
            if (not insolvent and prev_nav_step > _PAPER_ZERO)
            else _PAPER_ZERO
        )

        next_w = {} if insolvent else (clamped_w if is_final_step else dict(held_w))
        crossing_cost_d = _PAPER_ZERO
        fills_list: List[Dict[str, Any]] = []
        if not insolvent and prev_nav_step > _PAPER_ZERO:
            all_sids = sorted(set(held_w.keys()) | set(next_w.keys()))
            for sid in all_sids:
                w_old = held_w.get(sid, 0.0)
                w_new = next_w.get(sid, 0.0)
                rebal_delta = w_new - w_old
                entry_turn = abs(w_old) if (not initial_entry_settled and abs(w_old) > 1e-9) else 0.0
                tot_turn = entry_turn + abs(rebal_delta)
                if tot_turn <= 1e-9:
                    continue
                cost_bp, v_split = _sleeve_cost_breakdown_bp(sid, sleeve_map.get(sid))
                notional_d = _dec_usd(prev_nav_step * Decimal(repr(tot_turn)))
                c_usd = _dec_usd(notional_d * Decimal(repr(cost_bp)) / Decimal("10000"))
                crossing_cost_d += c_usd
                fills_list.append({
                    "sleeve_id": sid,
                    "prev_weight": round(w_old, 6),
                    "new_weight": round(w_new, 6),
                    "turnover_weight": round(tot_turn, 6),
                    "includes_initial_entry": bool(entry_turn > 0.0),
                    "notional_usd": format(notional_d, "f"),
                    "cost_bp": cost_bp,
                    "cost_usd": format(c_usd, "f"),
                    "venues": v_split,
                    "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
                })
            initial_entry_settled = True

        net_pnl_d = mtm_pnl_d + fund_pnl_d + idle_yield_d - crossing_cost_d
        raw_next_nav = prev_nav_step + net_pnl_d
        writeoff_d = _PAPER_ZERO
        if raw_next_nav <= _PAPER_ZERO:
            writeoff_d = -raw_next_nav
            nav_d = _PAPER_ZERO
            insolvent = True
            next_w = {}
        else:
            nav_d = raw_next_nav
            if nav_d > peak_nav_d:
                peak_nav_d = nav_d

        cum_mtm_d += mtm_pnl_d
        cum_fund_d += fund_pnl_d
        cum_cost_d += crossing_cost_d
        cum_yield_d += idle_yield_d
        cum_writeoff_d += writeoff_d
        settled_bars += 1

        reconstructed_nav = (
            book_start_d + cum_mtm_d + cum_fund_d + cum_yield_d + cum_writeoff_d - cum_cost_d
        )
        residual_d = nav_d - reconstructed_nav
        if residual_d != _PAPER_ZERO:
            raise RuntimeError(f"FAIL_CLOSED_NAV_CONSERVATION_ERROR: residual={residual_d}")

        _, post_v_utils, post_max_v_util, post_agg_util = _clamp_weights_standalone_venue_margin(
            next_w, sleeve_map, norm_shares
        )
        entry_body = {
            "seq": seq_cursor,
            "prev_sha256": head_cursor,
            "schema_version": PAPER_BOOK_SCHEMA_VERSION,
            "execution_mode": EXECUTION_MODE,
            "provenance_tier": provenance_tier,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "event": "DAILY_BAR_SETTLEMENT",
            "bar_date": d_step,
            "as_of_utc": as_of_utc,
            "starting_nav_usd": format(book_start_d, "f"),
            "prev_nav_usd": format(prev_nav_step, "f"),
            "nav_usd": format(nav_d, "f"),
            "mtm_pnl_usd": format(mtm_pnl_d, "f"),
            "funding_pnl_usd": format(fund_pnl_d, "f"),
            "crossing_cost_usd": format(crossing_cost_d, "f"),
            "idle_yield_usd": format(idle_yield_d, "f"),
            "insolvency_writeoff_usd": format(writeoff_d, "f"),
            "net_pnl_usd": format(net_pnl_d, "f"),
            "conservation_residual_usd": format(residual_d, "f"),
            "aggregate_margin_util": post_agg_util,
            "max_venue_margin_util": post_max_v_util,
            "venue_margin_utils": post_v_utils,
            "held_weights": next_w,
            "fills": fills_list,
        }
        entry = dict(entry_body)
        entry["entry_sha256"] = hashlib.sha256(_dumps(entry_body).encode("utf-8")).hexdigest()
        appended_lines.append(_dumps(entry) + "\n")
        head_cursor = entry["entry_sha256"]
        seq_cursor += 1
        held_w = next_w
        last_settlement_info = {
            "event": "DAILY_BAR_SETTLEMENT",
            "bar_date": d_step,
            "net_pnl_usd": format(net_pnl_d, "f"),
            "mtm_pnl_usd": format(mtm_pnl_d, "f"),
            "funding_pnl_usd": format(fund_pnl_d, "f"),
            "crossing_cost_usd": format(crossing_cost_d, "f"),
            "idle_yield_usd": format(idle_yield_d, "f"),
            "fills_count": len(fills_list),
        }

    cum_net_d = nav_d - book_start_d
    _, final_v_utils, final_max_v_util, final_agg_util = _clamp_weights_standalone_venue_margin(
        held_w, sleeve_map, norm_shares
    )
    final_state: Dict[str, Any] = {
        "schema_version": PAPER_BOOK_SCHEMA_VERSION,
        "book_id": "grand_main_forward_paper_book",
        "execution_mode": EXECUTION_MODE,
        "provenance_tier": provenance_tier,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "separate_from_historical_backtest": True,
        "as_of_utc": as_of_utc,
        "inception_bar_date": str(existing_state.get("inception_bar_date") or last_settled),
        "last_settled_date": dates_to_settle[-1],
        "settled_bars": settled_bars,
        "initial_entry_settled": initial_entry_settled,
        "insolvent": insolvent,
        "starting_nav_usd": format(book_start_d, "f"),
        "nav_usd": format(nav_d, "f"),
        "peak_nav_usd": format(peak_nav_d, "f"),
        "cum_mtm_pnl_usd": format(cum_mtm_d, "f"),
        "cum_funding_pnl_usd": format(cum_fund_d, "f"),
        "cum_crossing_cost_usd": format(cum_cost_d, "f"),
        "cum_idle_yield_usd": format(cum_yield_d, "f"),
        "cum_insolvency_writeoff_usd": format(cum_writeoff_d, "f"),
        "cum_net_pnl_usd": format(cum_net_d, "f"),
        "conservation_residual_usd": "0.00",
        "exact_conservation_passed": True,
        "max_venue_margin_cap": PAPER_BOOK_MAX_VENUE_MARGIN_UTIL,
        "aggregate_margin_util": final_agg_util,
        "max_venue_margin_util": final_max_v_util,
        "venue_margin_utils": final_v_utils,
        "venue_collateral_shares": norm_shares,
        "cost_schedule_bp": PAPER_BOOK_VENUE_COST_MODEL_BP,
        "idle_yield_apy": format(PAPER_BOOK_IDLE_YIELD_APY, "f"),
        "held_weights": held_w,
        "last_settlement": last_settlement_info,
        "ledger_entries": seq_cursor,
        "ledger_head_sha256": head_cursor,
        "ledger_valid": True,
    }
    new_ledger_text = prev_fills_text + "".join(appended_lines)
    summary = _paper_book_summary_from_state(
        final_state,
        settlement_action="SETTLED_NEW_BAR",
        settled_this_tick=True,
        bars_settled_this_tick=len(dates_to_settle),
    )
    return {"needs_write": True, "state": final_state, "new_ledger_text": new_ledger_text, "summary": summary}


def _paper_book_summary_from_state(
    state: Mapping[str, Any],
    *,
    settlement_action: str,
    settled_this_tick: bool,
    bars_settled_this_tick: int = 0,
) -> Dict[str, Any]:
    return {
        "schema_version": PAPER_BOOK_SCHEMA_VERSION,
        "book_id": "grand_main_forward_paper_book",
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "separate_from_historical_backtest": True,
        "starting_nav_usd": str(state.get("starting_nav_usd", "200000.00")),
        "nav_usd": str(state.get("nav_usd", "200000.00")),
        "peak_nav_usd": str(state.get("peak_nav_usd", state.get("nav_usd", "200000.00"))),
        "inception_bar_date": state.get("inception_bar_date"),
        "last_settled_date": state.get("last_settled_date"),
        "settled_bars": int(state.get("settled_bars") or 0),
        "bars_settled_this_tick": int(bars_settled_this_tick),
        "settlement_action": settlement_action,
        "settled_this_tick": bool(settled_this_tick),
        "cum_net_pnl_usd": str(state.get("cum_net_pnl_usd", "0.00")),
        "cum_mtm_pnl_usd": str(state.get("cum_mtm_pnl_usd", "0.00")),
        "cum_funding_pnl_usd": str(state.get("cum_funding_pnl_usd", "0.00")),
        "cum_crossing_cost_usd": str(state.get("cum_crossing_cost_usd", "0.00")),
        "cum_idle_yield_usd": str(state.get("cum_idle_yield_usd", "0.00")),
        "conservation_residual_usd": str(state.get("conservation_residual_usd", "0.00")),
        "exact_conservation_passed": bool(state.get("exact_conservation_passed") is True),
        "max_venue_margin_cap": PAPER_BOOK_MAX_VENUE_MARGIN_UTIL,
        "aggregate_margin_util": float(state.get("aggregate_margin_util") or 0.0),
        "max_venue_margin_util": float(state.get("max_venue_margin_util") or 0.0),
        "venue_margin_utils": dict(state.get("venue_margin_utils") or {}),
        "active_sleeves": len(state.get("held_weights") or {}),
        "last_settlement": dict(state.get("last_settlement") or {}),
        "ledger_entries": int(state.get("ledger_entries") or 0),
        "ledger_head_sha256": str(state.get("ledger_head_sha256") or ("0" * 64)),
        "ledger_valid": bool(state.get("ledger_valid") is True),
    }


def _persist_paper_book(out_dir: Path, plan: Mapping[str, Any]) -> None:
    """Atomically persist `paper_fills_ledger.jsonl` first, verify hash chain, then `paper_book_state.json`."""
    _assert_not_state_mainnet(out_dir)
    if not plan.get("needs_write") or plan.get("state") is None:
        return
    state_path = out_dir / PAPER_BOOK_STATE_FILENAME
    fills_path = out_dir / PAPER_FILLS_LEDGER_FILENAME
    had_state = state_path.exists()
    had_fills = fills_path.exists()
    prev_state_text = state_path.read_text(encoding="utf-8") if had_state else None
    prev_fills_text = fills_path.read_text(encoding="utf-8") if had_fills else None
    state_text = _dumps(plan["state"], indent=2) + "\n"
    fills_text = str(plan["new_ledger_text"])
    try:
        _atomic_write_text(fills_path, fills_text)
        ver = verify_paper_fills_ledger(fills_path)
        if not ver["valid"]:
            raise RuntimeError(f"post_write_paper_fills_ledger_failed:{ver['error']}")
        _atomic_write_text(state_path, state_text)
    except Exception:
        try:
            if had_state and prev_state_text is not None:
                _atomic_write_text(state_path, prev_state_text)
            elif state_path.exists():
                state_path.unlink()
        except Exception:
            pass
        try:
            if had_fills and prev_fills_text is not None:
                _atomic_write_text(fills_path, prev_fills_text)
            elif fills_path.exists():
                fills_path.unlink()
        except Exception:
            pass
        raise


# ---------------------------------------------------------------------------
# Wave 21 Unified All-Engines Multi-Layer Shadow Telemetry
# ---------------------------------------------------------------------------
def _panel_fingerprint(panel: gm.GrandMarketPanel) -> str:
    h = hashlib.sha256()
    h.update(str(panel.source_label).encode("utf-8"))
    h.update(f"|{len(panel.dates)}|{panel.dates[0] if panel.dates else ''}|{panel.dates[-1] if panel.dates else ''}|{len(panel.sleeves)}".encode("utf-8"))
    for sl in panel.sleeves:
        tail = sl.daily_returns[-3:] if sl.daily_returns else ()
        h.update(f"|{sl.sleeve_id}:{tail!r}".encode("utf-8"))
    return h.hexdigest()[:24]


def _build_omnibus_82_status(
    base_panel: gm.GrandMarketPanel,
    *,
    starting_capital_usd: Decimal,
) -> Dict[str, Any]:
    """Layer 2: 82-Sleeve Full-System Omnibus (Real-PC + 16 External Infra; Separate Margin & Prime MAX_PROP_50V)."""
    cache_key = f"{_panel_fingerprint(base_panel)}:{format(starting_capital_usd, 'f')}"
    with _UNIFIED_CACHE_LOCK:
        cached = _OMNIBUS_82_CACHE.get(cache_key)
        if cached is not None:
            return json.loads(_dumps(cached))

    omni_panel = gm.build_full_system_omnibus_panel(base_panel, seed=20261123)

    def _pack_omni(sim: Mapping[str, Any]) -> Dict[str, Any]:
        m = sim["metrics"]
        t = sim["portfolio_telemetry"]
        a = sim["decimal_nav_accounting"]
        return {
            "profile": sim["profile"],
            "venue_mode": sim["venue_mode"],
            "eligible_sleeves": int(sim["eligible_sleeve_count"]),
            "active_sleeves": len(t.get("latest_scaled_weights") or {}),
            "cagr_pct": round(float(m["cagr"]) * 100.0, 2),
            "sharpe": round(float(m["sharpe"]), 4),
            "max_drawdown_pct": round(float(m["max_drawdown"]) * 100.0, 2),
            "avg_gross_leverage": round(float(t["avg_gross_leverage"]), 4),
            "avg_enb": round(float(t["avg_enb"]), 4),
            "max_standalone_venue_margin_util_pct": round(float(t["max_standalone_venue_margin_util"]) * 100.0, 2),
            "ending_nav_usd": str(a["ending_nav_usd"]),
            "exact_conservation": bool(a["exact_conservation_passed"]),
        }

    sep_ratchet = gm.simulate_grand_main_stack(
        omni_panel,
        gm.GrandMainStackConfig(
            profile="DYNAMIC_RATCHET",
            venue_mode=gm.VENUE_MODE_SEPARATE,
            starting_capital_usd=starting_capital_usd,
            top_k_sleeves=24,
        ),
    )
    sep_max = gm.simulate_grand_main_stack(
        omni_panel,
        gm.GrandMainStackConfig(
            profile="MAX_PROP_50V",
            venue_mode=gm.VENUE_MODE_SEPARATE,
            starting_capital_usd=starting_capital_usd,
            top_k_sleeves=24,
        ),
    )
    prime_max = gm.simulate_grand_main_stack(
        omni_panel,
        gm.GrandMainStackConfig(
            profile="MAX_PROP_50V",
            venue_mode=gm.VENUE_MODE_PRIME,
            starting_capital_usd=starting_capital_usd,
            top_k_sleeves=24,
        ),
    )

    out: Dict[str, Any] = {
        "provenance_tier": "OFFLINE_FULL_SYSTEM_INFRA_MODEL",
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "is_live_data": False,
        "real_historical_market_data": False,
        "real_pc_sleeves_count": len(base_panel.sleeves),
        "external_infra_sleeves_count": len(omni_panel.sleeves) - len(base_panel.sleeves),
        "total_sleeves": len(omni_panel.sleeves),
        "separate_margin_dynamic_ratchet": _pack_omni(sep_ratchet),
        "separate_margin_max_prop_50v": _pack_omni(sep_max),
        "prime_custody_max_prop_50v": _pack_omni(prime_max),
    }
    with _UNIFIED_CACHE_LOCK:
        if len(_OMNIBUS_82_CACHE) >= 16:
            _OMNIBUS_82_CACHE.clear()
        _OMNIBUS_82_CACHE[cache_key] = out
    return json.loads(_dumps(out))


def _build_total_system_12pillar_status(*, starting_capital_usd: Decimal) -> Dict[str, Any]:
    """Layer 3: Wave 15 12-Pillar Total-System Orchestrator tick (OFFLINE_CALIBRATED_12PILLAR_MODEL)."""
    cache_key = format(_dec_usd(starting_capital_usd), "f")
    with _UNIFIED_CACHE_LOCK:
        cached = _TOTAL_SYSTEM_12PILLAR_CACHE.get(cache_key)
        if cached is not None:
            return json.loads(_dumps(cached))

    from apex.fund.apex_total_system_orchestrator import build_total_system_summary

    summary = build_total_system_summary(starting_capital_usd=_dec_usd(starting_capital_usd), live=False)
    profiles_out: Dict[str, Dict[str, Any]] = {}
    for row in summary.get("profile_benchmark_table") or []:
        pid = str(row["profile"])
        profiles_out[pid] = {
            "cagr_pct": round(float(row["cagr"]) * 100.0, 2),
            "annualized_return_pct": round(float(row["annualized_return"]) * 100.0, 2),
            "net_sharpe": round(float(row["net_sharpe"]), 4),
            "max_drawdown_pct": round(float(row["max_drawdown"]) * 100.0, 2),
            "avg_gross_leverage": round(float(row["avg_gross_leverage"]), 4),
            "avg_enb": round(float(row["avg_enb"]), 4),
            "yr1_nav_usd": str(row["yr1_nav_usd"]),
            "yr2_nav_usd": str(row["yr2_nav_usd"]),
            "exact_nav_conservation": bool(row["exact_nav_conservation"]),
            "all_7_crises_survived": bool(row["all_7_crises_survived"]),
        }

    out: Dict[str, Any] = {
        "provenance_tier": "OFFLINE_CALIBRATED_12PILLAR_MODEL",
        "source_provenance_tier": str(summary.get("provenance_tier") or "OFFLINE_CERTIFICATION_PREVIEW"),
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "is_live_data": False,
        "starting_capital_usd": str(summary.get("starting_capital_usd")),
        "pillar_count": int(summary.get("pillar_count") or 12),
        "pillar_ids": [str(p["pillar_id"]) for p in (summary.get("pillars") or [])],
        "dynamic_ratchet_total_cagr_pct": profiles_out.get("DYNAMIC_RATCHET_TOTAL", {}).get("cagr_pct"),
        "prop_35v_cagr_pct": profiles_out.get("PROP_35V", {}).get("cagr_pct"),
        "max_prop_50v_cagr_pct": profiles_out.get("MAX_PROP_50V", {}).get("cagr_pct"),
        "profiles": profiles_out,
        "flagship_latest_weights": dict(summary.get("flagship_latest_weights") or {}),
        "lookahead_proof_passed": bool(
            (summary.get("statistical_validation") or {}).get("lookahead_shuffling_proof", {}).get("passed", False)
        ),
        "summary_sha256": str(summary.get("summary_sha256") or ""),
    }
    with _UNIFIED_CACHE_LOCK:
        _TOTAL_SYSTEM_12PILLAR_CACHE[cache_key] = out
    return json.loads(_dumps(out))


def _build_flashloan_mev_6vector_status(
    *,
    starting_capital_usd: Decimal,
    halt_flag_active: bool = False,
) -> Dict[str, Any]:
    """Layer 4: 6-Vector Flashloan Master Engine + 8-Gate Adversarial Pre-Flight Safety Verifier (DRY_RUN_PLAN_ONLY)."""
    from apex.strategies.flashloan_master_engine import (
        MODE_DRY_RUN_PLAN_ONLY,
        PoolSpec,
        evaluate_atomic_dex_arb,
        evaluate_atomic_refi_and_loop,
        evaluate_cross_domain_solver_flash,
        evaluate_jit_liquidity_flash,
        evaluate_oev_liquidation_flash,
        evaluate_peg_mint_redeem_flash,
        rank_flashloan_opportunities,
    )
    from apex.strategies.flashloan_safety_verifier import (
        CircuitBreakerState,
        FlashloanBundleSpec,
        GATE_PASS,
        RouteHop,
        TokenSecurityProfile,
        VERIFIER_MODE,
        cpmm_amount_out,
        verify_flashloan_bundle_preflight,
    )

    v1 = evaluate_atomic_dex_arb(
        PoolSpec.cpmm("hyperevm_a", chain="hyperevm", reserve_quote=1_000_000.0, reserve_base=500.0, fee_bp=5.0),
        PoolSpec.cpmm("hyperevm_b", chain="hyperevm", reserve_quote=1_015_000.0, reserve_base=500.0, fee_bp=5.0),
        gas_cost_usd=0.05,
        builder_tip_share=0.05,
        win_probability=0.90,
        opportunity_id="shadow_v1_dex_arb",
    )
    v2 = evaluate_oev_liquidation_flash(
        collateral_usd=250_000.0,
        debt_usd=220_000.0,
        liquidation_threshold=0.82,
        liquidation_bonus_bp=550.0,
        n_competing_bidders=4,
        opportunity_id="shadow_v2_oev_liq",
    )
    v3 = evaluate_peg_mint_redeem_flash(
        mode="pendle_pt_yt",
        pt_price_in_sy=0.912,
        yt_price_in_sy=0.077,
        amm_pool_depth_usd=6_000_000.0,
        protocol_cap_usd=250_000.0,
        opportunity_id="shadow_v3_peg_mint",
    )
    v4 = evaluate_atomic_refi_and_loop(
        operation="debt_refinance",
        equity_usd=40_000.0,
        collateral_usd=160_000.0,
        debt_usd=120_000.0,
        source_borrow_apr=0.12,
        target_borrow_apr=0.045,
        holding_horizon_days=90.0,
        opportunity_id="shadow_v4_refi_loop",
    )
    v5 = evaluate_jit_liquidity_flash(
        whale_swap_usd=800_000.0,
        pool_fee_bp=30.0,
        existing_active_liquidity_usd=200_000.0,
        jit_liquidity_usd=1_800_000.0,
        annual_volatility=0.40,
        hedge_perp_leverage=20.0,
        opportunity_id="shadow_v5_jit_lp",
    )
    v6 = evaluate_cross_domain_solver_flash(
        fill_notional_usd=40_000.0,
        gross_spread_bp=18.0,
        daily_fill_count=25.0,
        perp_leverage=5.0,
        margin_safety_buffer_frac=0.35,
        opportunity_id="shadow_v6_cross_solver",
    )

    margin_budget = max(50_000.0, float(_dec_usd(starting_capital_usd)) * 0.75)
    plan = rank_flashloan_opportunities(
        [v1, v2, v3, v4, v5, v6],
        total_margin_budget_usd=margin_budget,
        max_gas_budget_usd=500.0,
        max_stress_loss_budget_usd=50_000.0,
        rank_by="composite",
    )
    ps = plan["portfolio_summary"]

    # Canonical private-bundle 0-bp Balancer V3 2-hop atomic arb verified across all 8 adversarial gates
    borrow_usd = 25_000.0
    x1, y1, f1 = 2_000_000.0, 1_000.0, 5.0
    dy = cpmm_amount_out(borrow_usd, x1, y1, f1)
    x2, y2, f2 = 2_120_000.0, 1_000.0, 5.0
    dx_out = cpmm_amount_out(dy, y2, x2, f2)
    hop1 = RouteHop(
        hop_id="leg1_buy_weth",
        venue="balancer_v3",
        pool_type="cpmm",
        token_in="USDC",
        token_out="WETH",
        amount_in=borrow_usd,
        expected_amount_out=dy,
        min_amount_out=dy,
        token_in_price_usd=1.0,
        token_out_price_usd=2_000.0,
        fee_bp=f1,
        reserve_in=x1,
        reserve_out=y1,
    )
    hop2 = RouteHop(
        hop_id="leg2_sell_weth",
        venue="sushiswap_v2",
        pool_type="cpmm",
        token_in="WETH",
        token_out="USDC",
        amount_in=dy,
        expected_amount_out=dx_out,
        min_amount_out=dx_out,
        token_in_price_usd=2_000.0,
        token_out_price_usd=1.0,
        fee_bp=f2,
        reserve_in=y2,
        reserve_out=x2,
    )
    tokens = (
        TokenSecurityProfile(
            symbol="USDC",
            address="0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
            chain="ethereum",
            decimals=6,
            is_mutable_proxy=True,
            proxy_whitelisted=True,
        ),
        TokenSecurityProfile(
            symbol="WETH",
            address="0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2",
            chain="ethereum",
            decimals=18,
        ),
    )
    bundle = FlashloanBundleSpec(
        bundle_id="shadow_preflight_balv3_arb",
        chain="ethereum",
        route_type="arb",
        flashloan_provider="balancer_v3",
        borrow_token="USDC",
        borrow_amount_usd=borrow_usd,
        execution_channel="private_bundle",
        relay_name="flashbots_buildernet",
        hops=(hop1, hop2),
        tokens=tokens,
        base_gas_usd=12.0,
        l1_blob_fee_usd=0.0,
        builder_tip_frac=0.20,
        pre_balance_usd=1_000.0,
        min_net_profit_usd=50.0,
        revert_protection=True,
        onchain_profit_check=True,
        bundle_deadline_blocks=1,
    )
    verdict = verify_flashloan_bundle_preflight(
        bundle,
        circuit_state=CircuitBreakerState(halt_flag_active=bool(halt_flag_active)),
    )
    gates_passed = sum(1 for g in verdict.gates if g.status == GATE_PASS)

    return {
        "provenance_tier": MODE_DRY_RUN_PLAN_ONLY,
        "mode": MODE_DRY_RUN_PLAN_ONLY,
        "verifier_mode": VERIFIER_MODE,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "live_execution_enabled": False,
        "is_live_data": False,
        "vectors_evaluated": 6,
        "selected_count": int(ps["selected_count"]),
        "rejected_count": int(ps["rejected_count"]),
        "total_expected_net_profit_usd": round(float(ps["total_expected_net_profit_usd"]), 2),
        "total_daily_expected_net_profit_usd": round(float(ps["total_daily_expected_net_profit_usd"]), 2),
        "total_flashloan_notional_usd": round(float(ps["total_flashloan_notional_usd"]), 2),
        "total_margin_allocated_usd": round(float(ps["total_margin_allocated_usd"]), 2),
        "portfolio_annualized_romc_on_budget": round(float(ps["portfolio_annualized_romc_on_budget"]), 4),
        "by_vector": {
            k: {
                "count": int(v["count"]),
                "expected_net_profit_usd": round(float(v["expected_net_profit_usd"]), 2),
                "daily_expected_net_profit_usd": round(float(v["daily_expected_net_profit_usd"]), 2),
                "flashloan_notional_usd": round(float(v["flashloan_notional_usd"]), 2),
            }
            for k, v in (ps.get("by_vector") or {}).items()
        },
        "safety_verifier_8gates": {
            "bundle_id": verdict.bundle_id,
            "verdict": verdict.verdict,
            "approved_for_private_sim": bool(verdict.approved_for_private_sim),
            "gates_passed": int(gates_passed),
            "gates_total": int(len(verdict.gates)),
            "blocker_codes": list(verdict.blocker_codes),
            "warning_codes": list(verdict.warning_codes),
            "expected_net_profit_usd": round(float(verdict.expected_net_profit_usd), 2),
            "sandwich_extractable_usd": round(float(verdict.sandwich_extractable_usd), 2),
            "max_worst_case_loss_usd": round(float(verdict.max_worst_case_loss_usd), 2),
        },
    }


def _safe_read_json_readonly(path: Path) -> Optional[Dict[str, Any]]:
    try:
        if not path.is_file():
            return None
        obj = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _safe_tail_jsonl_readonly(path: Path, max_lines: int = 40) -> Tuple[List[Dict[str, Any]], int, bool]:
    try:
        if not path.is_file():
            return [], 0, False
        raw_lines = [ln for ln in path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        total = len(raw_lines)
        rows: List[Dict[str, Any]] = []
        for ln in raw_lines[-max_lines:]:
            try:
                rec = json.loads(ln)
                if isinstance(rec, dict):
                    rows.append(rec)
            except Exception:
                continue
        return rows, total, True
    except Exception:
        return [], 0, False


def _clean_opt_float(val: Any, digits: int = 2) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(fv):
        return None
    r = round(fv, digits)
    return 0.0 if r == 0.0 else r


def _age_hours_from_stamp(stamp: Any, now_val: float) -> Optional[float]:
    if not stamp:
        return None
    ns = _parse_iso_or_epoch_ns(stamp)
    if ns is None:
        return None
    return round(max(0.0, (now_val - (ns / 1e9)) / 3600.0), 2)


def _read_live_parallel_paper_engines(root_p: Path, *, now_val: float) -> Dict[str, Any]:
    """Layer 5: Strictly read-only status rollup of parallel live paper engines from `state/`."""
    state_root = root_p / "state"
    engines: Dict[str, Any] = {}

    # 1. twin_exec
    te_dir = state_root / "twin_exec"
    te_status = _safe_read_json_readonly(te_dir / "status.json")
    te_book = _safe_read_json_readonly(te_dir / "book.json")
    te_decs, te_dec_n, te_dec_ok = _safe_tail_jsonl_readonly(te_dir / "decisions.jsonl")
    if te_status is not None or te_book is not None or te_dec_ok:
        te_as_of = (te_status.get("ran") if te_status else None) or (te_decs[-1].get("now") if te_decs else None)
        te_halt = bool((te_status or {}).get("halt", False)) or (te_dir / "HALT").is_file()
        te_conn = bool((te_status or {}).get("connected", False))
        te_open = (te_status or {}).get("open")
        te_open_n = len(te_open) if isinstance(te_open, list) else (len((te_book or {}).get("open") or {}) if isinstance((te_book or {}).get("open"), dict) else 0)
        te_counts = (te_status or {}).get("counts") if isinstance((te_status or {}).get("counts"), dict) else ((te_book or {}).get("counts") if isinstance((te_book or {}).get("counts"), dict) else {})
        engines["twin_exec"] = {
            "present": True,
            "status": "HALTED" if te_halt else ("ACTIVE" if te_conn else "IDLE"),
            "provenance_tier": "LIVE_FORWARD_ON_DISK",
            "live_order_capable": False,
            "as_of_utc": str(te_as_of) if te_as_of else None,
            "age_hours": _age_hours_from_stamp(te_as_of, now_val),
            "equity_usd": _clean_opt_float((te_status or {}).get("equity"), 2),
            "day_pnl_usd": _clean_opt_float((te_status or {}).get("day_pnl"), 2),
            "open_pairs": int(te_open_n),
            "entered": int(_clean_opt_float(te_counts.get("entered"), 0) or 0),
            "closed": int(_clean_opt_float(te_counts.get("closed"), 0) or 0),
            "decisions_logged": int(te_dec_n),
            "halt": te_halt,
        }
    else:
        engines["twin_exec"] = {"present": False, "status": "ABSENT", "provenance_tier": "ABSENT", "live_order_capable": False}

    # 2. outcome_taker
    ot_dir = state_root / "outcome_taker"
    ot_h, ot_h_n, ot_h_ok = _safe_tail_jsonl_readonly(ot_dir / "hours.jsonl")
    ot_p, ot_p_n, ot_p_ok = _safe_tail_jsonl_readonly(ot_dir / "positions.jsonl")
    _, ot_s_n, ot_s_ok = _safe_tail_jsonl_readonly(ot_dir / "settlements.jsonl")
    if ot_h_ok or ot_p_ok or ot_s_ok:
        ot_ts = (ot_h[-1].get("recorded_at") or ot_h[-1].get("hour")) if ot_h else ((ot_p[-1].get("recorded_at") or ot_p[-1].get("hour")) if ot_p else None)
        engines["outcome_taker"] = {
            "present": True,
            "status": "COLLECTING" if (ot_h_n > 0 or ot_p_n > 0) else "IDLE",
            "provenance_tier": "LIVE_FORWARD_ON_DISK",
            "live_order_capable": False,
            "as_of_utc": str(ot_ts) if ot_ts else None,
            "age_hours": _age_hours_from_stamp(ot_ts, now_val),
            "hours_decided": int(ot_h_n),
            "positions_opened": int(ot_p_n),
            "settlements_recorded": int(ot_s_n),
        }
    else:
        engines["outcome_taker"] = {"present": False, "status": "ABSENT", "provenance_tier": "ABSENT", "live_order_capable": False}

    # 3. whale_exit
    we_dir = state_root / "whale_exit"
    we_sum = _safe_read_json_readonly(we_dir / "summary.json")
    we_scan = _safe_read_json_readonly(we_dir / "scan.json")
    we_ev, we_ev_n, we_ev_ok = _safe_tail_jsonl_readonly(we_dir / "events.jsonl")
    if we_sum is not None or we_scan is not None or we_ev_ok:
        we_v = we_sum.get("whale_exit") if (we_sum and isinstance(we_sum.get("whale_exit"), dict)) else (we_sum or {})
        we_ts = (we_scan.get("through") if we_scan else None) or (we_ev[-1].get("h") if we_ev else None)
        verdict_s = str(we_v.get("verdict") or "COLLECTING").upper()
        engines["whale_exit"] = {
            "present": True,
            "status": verdict_s if verdict_s in ("CANDIDATE", "FAILED", "COLLECTING") else "ACTIVE",
            "provenance_tier": "LIVE_FORWARD_ON_DISK",
            "live_order_capable": False,
            "as_of_utc": str(we_ts) if we_ts else None,
            "age_hours": _age_hours_from_stamp(we_ts, now_val),
            "verdict": verdict_s,
            "events_total": int(we_ev_n),
            "events_scored": int(_clean_opt_float(we_v.get("events_scored"), 0) or 0),
        }
    else:
        engines["whale_exit"] = {"present": False, "status": "ABSENT", "provenance_tier": "ABSENT", "live_order_capable": False}

    # 4. xyz_orb
    orb_rows, orb_n, orb_ok = _safe_tail_jsonl_readonly(state_root / "xyz_orb" / "journal.jsonl", max_lines=200)
    if orb_ok:
        scored = [r for r in orb_rows if str(r.get("status", "")).lower() == "scored"]
        orb_day = (scored[-1] if scored else (orb_rows[-1] if orb_rows else {})).get("day")
        engines["xyz_orb"] = {
            "present": True,
            "status": "ACTIVE" if scored else "COLLECTING",
            "provenance_tier": "LIVE_FORWARD_ON_DISK",
            "live_order_capable": False,
            "as_of_utc": str(orb_day) if orb_day else None,
            "age_hours": _age_hours_from_stamp(orb_day, now_val),
            "journal_rows": int(orb_n),
            "scored_sessions": len(scored),
            "long_trades": sum(int(_clean_opt_float(r.get("long_trades"), 0) or 0) for r in scored),
            "short_trades": sum(int(_clean_opt_float(r.get("short_trades"), 0) or 0) for r in scored),
        }
    else:
        engines["xyz_orb"] = {"present": False, "status": "ABSENT", "provenance_tier": "ABSENT", "live_order_capable": False}

    # 5. crypto_book
    cb_dir = state_root / "crypto_book"
    cb_paper = _safe_read_json_readonly(cb_dir / "paper.json")
    cb_health = _safe_read_json_readonly(cb_dir / "health.json")
    if cb_paper is not None or cb_health is not None:
        cb_ts = (cb_health or {}).get("last_ok") or (cb_paper or {}).get("last_bar")
        cb_age = _age_hours_from_stamp(cb_ts, now_val)
        cb_errs = int(_clean_opt_float((cb_health or {}).get("consecutive_errors"), 0) or 0)
        cb_qty = (cb_paper or {}).get("qty")
        cb_pos = len(cb_qty) if isinstance(cb_qty, dict) else 0
        cb_status = "STALE" if (cb_age is not None and cb_age > 48.0) else ("ACTIVE" if cb_errs == 0 else "IDLE")
        engines["crypto_book"] = {
            "present": True,
            "status": cb_status,
            "provenance_tier": "LIVE_FORWARD_ON_DISK",
            "live_order_capable": False,
            "as_of_utc": str(cb_ts) if cb_ts else None,
            "age_hours": cb_age,
            "equity_usd": _clean_opt_float((cb_paper or {}).get("equity"), 2),
            "positions": int(cb_pos),
            "consecutive_errors": cb_errs,
        }
    else:
        engines["crypto_book"] = {"present": False, "status": "ABSENT", "provenance_tier": "ABSENT", "live_order_capable": False}

    # 6. hl_core_exec (stack, stack_lab, stack_core)
    hl_exec_out: Dict[str, Any] = {}
    for runner in ("stack", "stack_lab", "stack_core"):
        rdir = state_root / "hl_core_exec" / runner
        last_run = _safe_read_json_readonly(rdir / "last_run.json")
        venue_p = _safe_read_json_readonly(rdir / "paper_venue.json")
        risk_p = _safe_read_json_readonly(rdir / "risk.json")
        if last_run is not None or venue_p is not None or risk_p is not None:
            r_ran = (last_run or {}).get("ran")
            r_age = _age_hours_from_stamp(r_ran, now_val)
            r_halt = (rdir / "HALT").is_file()
            r_flat = (rdir / "FLATTEN").is_file()
            r_eq = _clean_opt_float((venue_p or {}).get("equity"), 2)
            r_status = "HALTED" if (r_halt or r_flat) else ("STALE" if (r_age is not None and r_age > 48.0) else "ACTIVE")
            hl_exec_out[runner] = {
                "present": True,
                "status": r_status,
                "provenance_tier": "LIVE_FORWARD_ON_DISK",
                "live_order_capable": False,
                "as_of_utc": str(r_ran) if r_ran else None,
                "age_hours": r_age,
                "equity_usd": r_eq,
                "margin_use": _clean_opt_float((last_run or {}).get("margin_use"), 4),
                "runner_status": str((last_run or {}).get("status") or ""),
                "halt": r_halt,
                "flatten": r_flat,
                "tripped": bool((risk_p or {}).get("tripped")) if risk_p is not None else False,
            }
        else:
            hl_exec_out[runner] = {"present": False, "status": "ABSENT", "provenance_tier": "ABSENT", "live_order_capable": False}
    engines["hl_core_exec"] = hl_exec_out

    flat_statuses: Dict[str, bool] = {}
    for k, v in engines.items():
        if k == "hl_core_exec":
            for rk, rv in v.items():
                flat_statuses[f"hl_core_exec.{rk}"] = bool(rv.get("present"))
        else:
            flat_statuses[k] = bool(v.get("present"))

    return {
        "provenance_tier": "LIVE_FORWARD_ON_DISK_READONLY",
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "engines_present_count": sum(1 for ok in flat_statuses.values() if ok),
        "engines_total_count": len(flat_statuses),
        "present_engines": [k for k, ok in flat_statuses.items() if ok],
        "absent_engines": [k for k, ok in flat_statuses.items() if not ok],
        "engines": engines,
    }


def _parse_cli_now_utc(raw: Optional[str]) -> Optional[Any]:
    if raw is None or not str(raw).strip():
        return None
    s = str(raw).strip()
    try:
        dec = Decimal(s)
        if dec.is_finite() and dec >= Decimal("946684800"):
            return dec
    except InvalidOperation:
        pass
    ns = _parse_iso_or_epoch_ns(s, is_explicit_close=True)
    if ns is None:
        raise ValueError(f"Invalid --now-utc timestamp: {raw!r}")
    return Decimal(ns) / Decimal(_NS_PER_SEC)


def _maybe_skip_if_due(
    root_p: Path,
    out_dir: Path,
    *,
    now_ns_eff: int,
    now_ts_explicit: bool,
    as_of_utc: str,
    enabled: bool,
    min_interval_min: float,
    panel: Optional[gm.GrandMarketPanel],
) -> Optional[Dict[str, Any]]:
    """Fail-closed --if-due guard: skip ONLY when recent valid snapshot exists, ledger is intact, and market data has not advanced."""
    if isinstance(min_interval_min, bool) or not isinstance(min_interval_min, (int, float)):
        raise ValueError(f"Invalid min_interval_min: {min_interval_min!r}")
    min_iv = float(min_interval_min)
    if not math.isfinite(min_iv) or min_iv < 0.0:
        raise ValueError(f"Invalid min_interval_min: {min_interval_min!r}")
    if min_iv == 0.0:
        return None
    latest_path = out_dir / "forward_shadow_latest.json"
    if not latest_path.is_file():
        return None
    try:
        latest_stat = latest_path.stat()
        latest_obj = gm.loads_strict_json_object(latest_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if (
        latest_obj.get("execution_mode") != EXECUTION_MODE
        or latest_obj.get("live_order_capable") is not False
        or latest_obj.get("status") not in ("ACTIVE_FORWARD_SHADOW_TICK", "FIXTURE_TEST_TICK")
    ):
        return None
    ledger_path = out_dir / "forward_shadow_ledger.jsonl"
    if ledger_path.exists():
        ver = verify_forward_shadow_ledger(ledger_path)
        if not ver.get("valid"):
            return None
    last_as_of_s = str(latest_obj.get("as_of_utc") or "")
    last_as_of_ns = _parse_iso_or_epoch_ns(last_as_of_s)
    if last_as_of_ns is None:
        return None
    age_s = (now_ns_eff - last_as_of_ns) / float(_NS_PER_SEC)
    if age_s < 0.0 or age_s >= (min_iv * 60.0):
        return None
    last_as_of_sec = last_as_of_ns / float(_NS_PER_SEC)
    last_ref_ts = last_as_of_sec if now_ts_explicit else max(last_as_of_sec, float(latest_stat.st_mtime))
    max_mkt_mtime = _latest_live_market_mtime(root_p)
    if panel is None:
        if max_mkt_mtime is None or max_mkt_mtime > last_ref_ts:
            return None
    else:
        if max_mkt_mtime is not None and max_mkt_mtime > last_ref_ts:
            return None
        last_bar = latest_obj.get("latest_bar_date")
        if panel.dates and isinstance(last_bar, str) and last_bar.strip() and str(panel.dates[-1]) > last_bar.strip():
            return None
    return {
        "schema_version": SCHEMA_VERSION,
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "execution_mode": EXECUTION_MODE,
        "provenance_tier": str(latest_obj.get("provenance_tier") or PROVENANCE_TIER),
        "real_historical_market_data": bool(latest_obj.get("real_historical_market_data") is True),
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "status": "SKIPPED_NOT_DUE",
        "skipped_not_due": True,
        "enabled": enabled,
        "wrote_files": False,
        "as_of_utc": as_of_utc,
        "last_tick_as_of_utc": last_as_of_s,
        "latest_bar_date": latest_obj.get("latest_bar_date"),
        "age_minutes": round(age_s / 60.0, 2),
        "min_interval_min": round(min_iv, 2),
        "hl_only_target_weights": dict(latest_obj.get("hl_only_target_weights") or {}),
        "all_exchanges_target_weights": dict(latest_obj.get("all_exchanges_target_weights") or {}),
    }


def run_grand_main_forward_tick(
    root: Path,
    *,
    panel: Optional[gm.GrandMarketPanel] = None,
    subdir: str = DEFAULT_SUBDIR,
    profile: str = "DYNAMIC_RATCHET",
    starting_capital_usd: Decimal = Decimal("200000.00"),
    now_ts: Optional[float] = None,
    enforce_freshness: bool = True,
    dry_run: bool = False,
    allow_fixture_write: bool = False,
    if_due: bool = False,
    min_interval_min: float = DEFAULT_MIN_INTERVAL_MINUTES,
    force: bool = False,
    include_unified_engines: bool = True,
    settle_paper_book: bool = True,
    live: bool = False,
) -> Dict[str, Any]:
    """Run one off-by-default unified multi-engine live forward shadow tick for the Grand Combined Main Stack.

    Requires ``<root>/<subdir>/ENABLED`` to exist before writing any state (ships ABSENT/OFF).
    Never submits orders and refuses any write inside ``state/mainnet``.
    """
    if live:
        raise PermissionError("LIVE_ORDER_CAPABLE=False: grand_main_live_shadow is strictly PAPER_SHADOW_ONLY")

    root_p = Path(root).resolve()
    out_dir = (root_p / subdir).resolve()
    _assert_not_state_mainnet(out_dir)
    gate_path = out_dir / GATE_FILENAME
    enabled = gate_path.is_file()
    now_raw: Any = time.time() if now_ts is None else now_ts
    now_val = float(now_raw)
    now_ns_eff = gm._ts_to_exact_floor_ns(now_raw)
    as_of_utc = (_EPOCH_UTC + timedelta(seconds=(now_ns_eff // _NS_PER_SEC))).strftime("%Y-%m-%dT%H:%M:%SZ")

    if not enabled and not dry_run:
        return {
            "schema_version": SCHEMA_VERSION,
            "engine_id": ENGINE_ID,
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "status": "DISABLED_OFF_BY_DEFAULT",
            "gate_path": str(gate_path),
            "enabled": False,
            "wrote_files": False,
            "as_of_utc": as_of_utc,
            "hl_only_target_weights": {},
            "all_exchanges_target_weights": {},
        }

    if if_due and not force and not dry_run:
        skipped = _maybe_skip_if_due(
            root_p,
            out_dir,
            now_ns_eff=now_ns_eff,
            now_ts_explicit=(now_ts is not None),
            as_of_utc=as_of_utc,
            enabled=enabled,
            min_interval_min=min_interval_min,
            panel=panel,
        )
        if skipped is not None:
            return skipped

    # HIGH #2: Disk-backed ticks (panel is None) ALWAYS enforce full live freshness, completeness,
    # closed-bar, and integrity validation AND capture immutable validated bytes (NEVER publishing
    # stale/missing live inputs even when enforce_freshness=False!).
    validated_snapshot: Dict[Path, bytes] = {}
    need_disk_scan = bool(enforce_freshness or panel is None)
    if need_disk_scan:
        try:
            fresh = check_live_data_freshness(root_p, now_ts=now_raw, _snapshot_out=validated_snapshot)
        except TypeError:
            fresh = check_live_data_freshness(root_p, now_ts=now_raw)
    else:
        fresh = {"passed": True, "reasons": [], "skipped": True}
    venue_freshness = inspect_multi_venue_freshness(root_p, now_ts=now_raw)
    if need_disk_scan and not fresh["passed"]:
        return {
            "schema_version": SCHEMA_VERSION,
            "engine_id": ENGINE_ID,
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "status": "FAIL_CLOSED_STALE_OR_MISSING_DATA",
            "enabled": enabled,
            "wrote_files": False,
            "as_of_utc": as_of_utc,
            "freshness": fresh,
            "venue_freshness": venue_freshness,
            "hl_only_target_weights": {},
            "all_exchanges_target_weights": {},
        }

    if panel is not None:
        use_panel = panel
    else:
        snap_arg = validated_snapshot if need_disk_scan else None
        try:
            use_panel = gm.load_grand_main_real_panel_from_disk(
                root_p, now_ts=now_raw, validated_file_bytes=snap_arg
            )
        except TypeError:
            try:
                use_panel = gm.load_grand_main_real_panel_from_disk(root_p, now_ts=now_raw)
            except TypeError:
                use_panel = gm.load_grand_main_real_panel_from_disk(root_p)

    # HIGH #1: If disk loader detected ANY unclosed bar (e.g. index=Nov 22 + open_time=Nov 23T00:00Z before midnight close),
    # fail closed UNCONDITIONALLY even when enforce_freshness=False!
    if getattr(use_panel, "has_unclosed_source_bar", False):
        return {
            "schema_version": SCHEMA_VERSION,
            "engine_id": ENGINE_ID,
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "status": "FAIL_CLOSED_STALE_OR_MISSING_DATA",
            "enabled": enabled,
            "wrote_files": False,
            "as_of_utc": as_of_utc,
            "freshness": {
                **fresh,
                "unclosed_source_bar_detected": True,
                "panel_fresh": False,
            },
            "hl_only_target_weights": {},
            "all_exchanges_target_weights": {},
        }

    # HIGH #5: Strictly refuse modeled EXTERNAL_INFRA_MODEL panels in the live forward shadow bridge!
    if use_panel.source_label == "offline_full_system_omnibus_infra_model" or any(
        sl.wave_cohort == "EXTERNAL_INFRA_MODEL" or sl.sleeve_id.startswith("ext_")
        for sl in use_panel.sleeves
    ):
        raise ValueError(
            "FAIL_CLOSED_PROVENANCE_MIXING: grand_main_live_shadow refuses modeled EXTERNAL_INFRA_MODEL sleeves."
        )

    # Strict allowlist: ONLY real PC parquet panels are eligible for LIVE_FORWARD_ON_DISK_SHADOW publication!
    is_real_panel = (
        panel is None
        and use_panel.source_label == "real_pc_grand_all_waves_parquets"
    )
    if (not is_real_panel) and (not dry_run) and (not allow_fixture_write):
        raise ValueError(
            "FAIL_CLOSED_FIXTURE_LIVE_PUBLICATION: refusing to publish non-live/injected panel as live forward state "
            "(pass dry_run=True or allow_fixture_write=True in isolated tests)."
        )

    # HIGH #1 & #2: ALWAYS reject ANY populated unclosed/future bar (bar_close > now_val, ZERO future grace!)
    # EVEN when enforce_freshness=False, AND compute INDEPENDENT cutoffs for HL-only vs All-Exchanges
    # so blanking Binance BTC closes can NEVER shift the HL-only forward cutoff or HL-only NAV!
    last_obs_idx: Optional[int] = None
    last_hl_obs_idx: Optional[int] = None
    sep_obs_count = 0
    hl_obs_count = 0
    hl_only_sleeves = [sl for sl in use_panel.sleeves if sl.hl_only_eligible]
    all_ex_sleeves = [sl for sl in use_panel.sleeves if sl.all_exchanges_eligible]
    for idx_b in range(len(use_panel.dates) - 1, -1, -1):
        bar_close_b_ns = _parse_iso_or_epoch_ns(use_panel.dates[idx_b])
        btc_v = use_panel.btc_returns[idx_b]
        btc_ok = (btc_v is not None and not isinstance(btc_v, bool) and math.isfinite(float(btc_v)))
        btc_c_ok = (
            bool(use_panel.btc_close)
            and idx_b < len(use_panel.btc_close)
            and use_panel.btc_close[idx_b] is not None
            and not isinstance(use_panel.btc_close[idx_b], bool)
            and math.isfinite(float(use_panel.btc_close[idx_b]))
            and float(use_panel.btc_close[idx_b]) > 0.0
        )
        hl_btc_ok = (
            bool(use_panel.hl_btc_returns)
            and idx_b < len(use_panel.hl_btc_returns)
            and use_panel.hl_btc_returns[idx_b] is not None
            and not isinstance(use_panel.hl_btc_returns[idx_b], bool)
            and math.isfinite(float(use_panel.hl_btc_returns[idx_b]))
        )
        hl_btc_c_ok = (
            bool(use_panel.hl_btc_close)
            and idx_b < len(use_panel.hl_btc_close)
            and use_panel.hl_btc_close[idx_b] is not None
            and not isinstance(use_panel.hl_btc_close[idx_b], bool)
            and math.isfinite(float(use_panel.hl_btc_close[idx_b]))
            and float(use_panel.hl_btc_close[idx_b]) > 0.0
        )
        sl_ok = any(
            (sl.daily_returns[idx_b] is not None and not isinstance(sl.daily_returns[idx_b], bool) and math.isfinite(float(sl.daily_returns[idx_b])))
            for sl in use_panel.sleeves
        )
        sep_sl_ok = any(
            (sl.daily_returns[idx_b] is not None and not isinstance(sl.daily_returns[idx_b], bool) and math.isfinite(float(sl.daily_returns[idx_b])))
            for sl in all_ex_sleeves
        )
        hl_sl_ok = any(
            (sl.daily_returns[idx_b] is not None and not isinstance(sl.daily_returns[idx_b], bool) and math.isfinite(float(sl.daily_returns[idx_b])))
            for sl in hl_only_sleeves
        )
        sl_f_ok = any(
            (
                sl.daily_funding_returns is not None
                and idx_b < len(sl.daily_funding_returns)
                and sl.daily_funding_returns[idx_b] is not None
                and not isinstance(sl.daily_funding_returns[idx_b], bool)
                and math.isfinite(float(sl.daily_funding_returns[idx_b]))
            )
            for sl in use_panel.sleeves
        )
        if (btc_ok or btc_c_ok or hl_btc_ok or hl_btc_c_ok or sl_ok or sl_f_ok) and (bar_close_b_ns is None or bar_close_b_ns > now_ns_eff):
            return {
                "schema_version": SCHEMA_VERSION,
                "engine_id": ENGINE_ID,
                "execution_mode": EXECUTION_MODE,
                "live_order_capable": LIVE_ORDER_CAPABLE,
                "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
                "status": "FAIL_CLOSED_STALE_OR_MISSING_DATA",
                "enabled": enabled,
                "wrote_files": False,
                "as_of_utc": as_of_utc,
                "freshness": {
                    **fresh,
                    "unclosed_populated_bar_date": use_panel.dates[idx_b],
                    "panel_fresh": False,
                },
                "hl_only_target_weights": {},
                "all_exchanges_target_weights": {},
            }
        btc_usable = btc_ok and (btc_c_ok if bool(use_panel.btc_close) else True)
        hl_btc_usable = hl_btc_ok and (hl_btc_c_ok if bool(use_panel.hl_btc_close) else True)
        if btc_usable and sep_sl_ok:
            sep_obs_count += 1
            if last_obs_idx is None:
                last_obs_idx = idx_b
        # HIGH #3: On disk-backed live ticks (panel is None), require BOTH usable positive native HL BTC close+ret AND HL sleeve!
        hl_row_observed = (hl_btc_usable and hl_sl_ok) if (panel is None and getattr(use_panel, "require_native_hl_btc", False)) else (hl_sl_ok or hl_btc_usable)
        if hl_row_observed:
            hl_obs_count += 1
            if last_hl_obs_idx is None:
                last_hl_obs_idx = idx_b

    def _is_bar_idx_fresh(bar_idx: Optional[int]) -> Tuple[bool, Optional[str], float, float]:
        b_date = use_panel.dates[bar_idx] if bar_idx is not None else None
        b_ns = _parse_iso_or_epoch_ns(b_date) if b_date is not None else None
        age_h = ((now_ns_eff - b_ns) / (3600.0 * _NS_PER_SEC)) if b_ns is not None else 999.0
        f_skew = ((b_ns - now_ns_eff) / float(_NS_PER_SEC)) if b_ns is not None else 999_999.0
        max_age_ns = int(round(MAX_DATA_AGE_HOURS * 3600.0)) * _NS_PER_SEC
        ok = (
            bar_idx is not None
            and b_ns is not None
            and b_ns <= now_ns_eff
            and (now_ns_eff - b_ns) <= max_age_ns
        )
        return ok, b_date, age_h, f_skew

    sep_fresh, sep_last_date, sep_age_h, sep_f_skew = _is_bar_idx_fresh(last_obs_idx)
    hl_fresh, hl_last_date, hl_age_h, hl_f_skew = _is_bar_idx_fresh(last_hl_obs_idx)
    # Count ACTUAL non-null observed bars (not calendar positions!) so 41 leading None + 29 populated fails closed (< 30)!
    sep_has_min_bars = (last_obs_idx is not None and sep_obs_count >= 30 and (last_obs_idx + 1) >= 30)
    hl_has_min_bars = (last_hl_obs_idx is not None and hl_obs_count >= 30 and (last_hl_obs_idx + 1) >= 30)

    # HIGH #3: Disk-backed ticks (panel is None) NEVER bypass the panel-level freshness gate even with enforce_freshness=False!
    need_panel_fresh = bool(enforce_freshness or panel is None)
    if need_panel_fresh:
        # Fail closed completely only if NEITHER All-Exchanges NOR HL-Only is fresh!
        # If HL-only is fresh while Binance BTC was blanked (making sep stale), HL-only still runs independently!
        if (not sep_fresh) and (not hl_fresh):
            return {
                "schema_version": SCHEMA_VERSION,
                "engine_id": ENGINE_ID,
                "execution_mode": EXECUTION_MODE,
                "live_order_capable": LIVE_ORDER_CAPABLE,
                "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
                "status": "FAIL_CLOSED_STALE_OR_MISSING_DATA",
                "enabled": enabled,
                "wrote_files": False,
                "as_of_utc": as_of_utc,
                "freshness": {
                    **fresh,
                    "panel_last_observed_bar_date": sep_last_date or hl_last_date,
                    "panel_bar_age_hours": round(max(0.0, min(sep_age_h, hl_age_h)), 2),
                    "panel_future_skew_s": round(max(sep_f_skew, hl_f_skew), 2),
                    "panel_fresh": False,
                },
                "hl_only_target_weights": {},
                "all_exchanges_target_weights": {},
            }

    run_sep = sep_has_min_bars and ((not need_panel_fresh) or sep_fresh)
    run_hl = hl_has_min_bars and ((not need_panel_fresh) or hl_fresh)
    if (not run_sep) and (not run_hl):
        return {
            "schema_version": SCHEMA_VERSION,
            "engine_id": ENGINE_ID,
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "status": "FAIL_CLOSED_STALE_OR_MISSING_DATA",
            "enabled": enabled,
            "wrote_files": False,
            "as_of_utc": as_of_utc,
            "freshness": {
                **fresh,
                "insufficient_observed_bars": True,
                "hl_observed_bars": hl_obs_count,
                "sep_observed_bars": sep_obs_count,
                "panel_fresh": False,
            },
            "hl_only_target_weights": {},
            "all_exchanges_target_weights": {},
        }

    def _trim_panel(p_in: gm.GrandMarketPanel, cut_n: int) -> gm.GrandMarketPanel:
        if cut_n >= len(p_in.dates):
            return p_in
        return gm.GrandMarketPanel(
            dates=p_in.dates[:cut_n],
            sleeves=tuple(
                gm.GrandSleeveSeries(
                    **{
                        **sl.__dict__,
                        "daily_returns": sl.daily_returns[:cut_n],
                        "daily_funding_returns": (sl.daily_funding_returns[:cut_n] if sl.daily_funding_returns is not None else None),
                    }
                )
                for sl in p_in.sleeves
            ),
            btc_returns=p_in.btc_returns[:cut_n],
            btc_close=(p_in.btc_close[:cut_n] if p_in.btc_close else ()),
            hl_btc_returns=(p_in.hl_btc_returns[:cut_n] if p_in.hl_btc_returns else ()),
            hl_btc_close=(p_in.hl_btc_close[:cut_n] if p_in.hl_btc_close else ()),
            has_unclosed_source_bar=p_in.has_unclosed_source_bar,
            require_native_hl_btc=p_in.require_native_hl_btc,
            source_label=p_in.source_label,
            engines_loaded=p_in.engines_loaded,
            load_warnings=p_in.load_warnings,
            live_deployment_freshness=p_in.live_deployment_freshness,
        )

    def _empty_sim_placeholder(bar_end: Optional[str]) -> Dict[str, Any]:
        return {
            "date_range": {"end": bar_end},
            "portfolio_telemetry": {
                "insolvent": False,
                "latest_regime": "FAIL_CLOSED_INSUFFICIENT_OR_STALE_DATA",
                "latest_scaled_weights": {},
                "latest_venue_collateral_shares": {},
            },
            "decimal_nav_accounting": {
                "ending_nav_usd": format(starting_capital_usd, "f"),
                "exact_conservation_passed": True,
            },
        }

    hl_panel: Optional[gm.GrandMarketPanel] = None
    sep_panel: Optional[gm.GrandMarketPanel] = None

    if run_hl and last_hl_obs_idx is not None:
        hl_panel = _trim_panel(use_panel, last_hl_obs_idx + 1)
        hl_sim = gm.simulate_grand_main_stack(
            hl_panel,
            gm.GrandMainStackConfig(
                profile=profile,
                venue_mode=gm.VENUE_MODE_HL_ONLY,
                starting_capital_usd=starting_capital_usd,
            ),
        )
    else:
        hl_sim = _empty_sim_placeholder(hl_last_date)

    if run_sep and last_obs_idx is not None:
        sep_panel = _trim_panel(use_panel, last_obs_idx + 1)
        sep_sim = gm.simulate_grand_main_stack(
            sep_panel,
            gm.GrandMainStackConfig(
                profile=profile,
                venue_mode=gm.VENUE_MODE_SEPARATE,
                starting_capital_usd=starting_capital_usd,
            ),
        )
    else:
        sep_sim = _empty_sim_placeholder(sep_last_date or hl_last_date)

    hl_insolvent = bool(hl_sim["portfolio_telemetry"].get("insolvent", False))
    sep_insolvent = bool(sep_sim["portfolio_telemetry"].get("insolvent", False))
    if hl_insolvent or sep_insolvent:
        return {
            "schema_version": SCHEMA_VERSION,
            "engine_id": ENGINE_ID,
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "status": "FAIL_CLOSED_INSOLVENT_HALT",
            "enabled": enabled,
            "wrote_files": False,
            "as_of_utc": as_of_utc,
            "latest_bar_date": sep_sim["date_range"].get("end"),
            "hl_only_insolvent": hl_insolvent,
            "all_exchanges_insolvent": sep_insolvent,
            "hl_only_target_weights": {},
            "all_exchanges_target_weights": {},
        }

    hl_w = dict(hl_sim["portfolio_telemetry"].get("latest_scaled_weights") or {})
    sep_w = dict(sep_sim["portfolio_telemetry"].get("latest_scaled_weights") or {})
    tick_provenance = PROVENANCE_TIER if is_real_panel else "OFFLINE_FIXTURE_SHADOW_TEST"

    # Independent Incremental $200,000.00 Forward Paper-Fill Book inputs (strictly separated from historical $414k NAV!)
    sleeve_map_all = {sl.sleeve_id: sl for sl in use_panel.sleeves}
    paper_target_w = sep_w if sep_w else hl_w
    paper_bar_date = sep_sim["date_range"].get("end") if sep_w else hl_sim["date_range"].get("end")
    paper_panel = sep_panel if (sep_w and sep_panel is not None) else (hl_panel if hl_panel is not None else use_panel)
    paper_venue_shares = (
        sep_sim["portfolio_telemetry"].get("latest_venue_collateral_shares")
        if sep_w
        else gm.DEFAULT_VENUE_COLLATERAL_SHARES
    )
    paper_plan: Optional[Dict[str, Any]] = None
    if settle_paper_book and (dry_run or not enabled):
        paper_plan = _compute_paper_book_plan(
            out_dir,
            bar_date=paper_bar_date,
            as_of_utc=as_of_utc,
            target_weights=paper_target_w,
            sleeve_map=sleeve_map_all,
            panel=paper_panel,
            venue_shares=paper_venue_shares or gm.DEFAULT_VENUE_COLLATERAL_SHARES,
            starting_capital_usd=starting_capital_usd,
            provenance_tier=tick_provenance,
        )
    paper_book_summary = paper_plan["summary"] if paper_plan is not None else None

    hl_snapshot_box = {
        "regime": hl_sim["portfolio_telemetry"].get("latest_regime"),
        "gross_leverage": round(sum(abs(v) for v in hl_w.values()), 4),
        "active_sleeves": len(hl_w),
        "target_weights": hl_w,
        "ending_nav_usd": hl_sim["decimal_nav_accounting"].get("ending_nav_usd"),
        "exact_conservation": hl_sim["decimal_nav_accounting"].get("exact_conservation_passed"),
    }
    sep_snapshot_box = {
        "regime": sep_sim["portfolio_telemetry"].get("latest_regime"),
        "gross_leverage": round(sum(abs(v) for v in sep_w.values()), 4),
        "active_sleeves": len(sep_w),
        "target_weights": sep_w,
        "venue_collateral_shares": sep_sim["portfolio_telemetry"].get("latest_venue_collateral_shares"),
        "ending_nav_usd": sep_sim["decimal_nav_accounting"].get("ending_nav_usd"),
        "exact_conservation": sep_sim["decimal_nav_accounting"].get("exact_conservation_passed"),
    }

    unified_engines_status: Optional[Dict[str, Any]] = None
    if include_unified_engines:
        omni_base = sep_panel if sep_panel is not None else (hl_panel if hl_panel is not None else use_panel)
        halt_flag = (out_dir / "HALT").is_file()
        unified_engines_status = {
            "real_pc_grand_stack": {
                "provenance_tier": tick_provenance,
                "execution_mode": EXECUTION_MODE,
                "live_order_capable": LIVE_ORDER_CAPABLE,
                "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
                "real_historical_market_data": is_real_panel,
                "sleeves_loaded": len(use_panel.sleeves),
                "latest_bar_date": sep_sim["date_range"].get("end"),
                "flagship": {
                    "regime": sep_snapshot_box["regime"],
                    "gross_leverage": sep_snapshot_box["gross_leverage"],
                    "active_sleeves": sep_snapshot_box["active_sleeves"],
                    "ending_nav_usd": sep_snapshot_box["ending_nav_usd"],
                    "exact_conservation": sep_snapshot_box["exact_conservation"],
                },
                "hl_only": {
                    "regime": hl_snapshot_box["regime"],
                    "gross_leverage": hl_snapshot_box["gross_leverage"],
                    "active_sleeves": hl_snapshot_box["active_sleeves"],
                    "ending_nav_usd": hl_snapshot_box["ending_nav_usd"],
                    "exact_conservation": hl_snapshot_box["exact_conservation"],
                },
                "forward_paper_book": paper_book_summary,
            },
            "omnibus_82_model": _build_omnibus_82_status(
                omni_base,
                starting_capital_usd=starting_capital_usd,
            ),
            "total_system_12pillar": _build_total_system_12pillar_status(
                starting_capital_usd=starting_capital_usd,
            ),
            "flashloan_mev_6vector": _build_flashloan_mev_6vector_status(
                starting_capital_usd=starting_capital_usd,
                halt_flag_active=halt_flag,
            ),
            "live_parallel_paper_engines": _read_live_parallel_paper_engines(
                root_p,
                now_val=now_val,
            ),
        }

    # Wave 22.3 / 23: Same-Account 6-Stack Pre-Execution Netting & PM Pod Governance (PAPER_SHADOW_ONLY)
    from apex.fund import independent_multi_stack_netter as _imsn
    from apex.fund import pod_governance as _pgov

    _pod_ctrls = _pgov.load_pod_controls(out_dir)
    pod_halts_list: List[str] = sorted({str(x).strip() for x in (_pod_ctrls.get("halted_pods") or []) if str(x).strip()})
    _pod_scales: Dict[str, float] = {
        pid: float(_pod_ctrls["pods"][pid].get("scale", "1.00"))
        for pid in (_pod_ctrls.get("pods") or {})
    }
    pod_halts_p = out_dir / "pod_halts.json"
    if pod_halts_p.is_file():
        try:
            _ph_raw = json.loads(pod_halts_p.read_text(encoding="utf-8"))
            if isinstance(_ph_raw, list):
                pod_halts_list = sorted(set(pod_halts_list) | {str(x).strip() for x in _ph_raw if str(x).strip()})
            elif isinstance(_ph_raw, Mapping) and isinstance(_ph_raw.get("halted_stacks"), list):
                pod_halts_list = sorted(set(pod_halts_list) | {str(x).strip() for x in _ph_raw["halted_stacks"] if str(x).strip()})
        except (OSError, ValueError):
            pass

    _paper_nav_dec = _imsn._to_dec(
        (paper_book_summary or {}).get("nav_usd") or sep_snapshot_box.get("ending_nav_usd") or starting_capital_usd,
        Decimal("200000.00"),
    )
    _ims_payload = _imsn.build_independent_multi_stack_payload(
        summary_data={"flagship_grand_stack": sep_sim},
        forward_data={"all_exchanges_separate_snapshot": sep_snapshot_box},
        equity_usd=_paper_nav_dec if _paper_nav_dec > Decimal("0.00") else Decimal("200000.00"),
        live=False,
    )
    if pod_halts_list:
        _stack_pos = {
            st["stack_id"]: {a: coef for a, coef in _imsn._STACK_BY_ID[st["stack_id"]].factor_exposure if abs(coef) > 1e-9}
            for st in _ims_payload["stacks"]
            if st["stack_id"] in _imsn._STACK_BY_ID
        }
        _ims_net = _imsn.compute_pre_execution_netting(
            _stack_pos,
            equity_usd=_paper_nav_dec if _paper_nav_dec > Decimal("0.00") else Decimal("200000.00"),
            halted_stacks=pod_halts_list,
            live=False,
        )
    else:
        _ims_net = _ims_payload["same_account_netting"]

    independent_multi_stack_tick: Dict[str, Any] = {
        "schema_version": _imsn.SCHEMA_VERSION,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": False,
        "halted_stacks": pod_halts_list,
        "active_stacks_count": _ims_net["active_stacks_count"],
        "gross_leverage_unnetted": _ims_net["gross_leverage_unnetted"],
        "net_leverage_market": _ims_net["net_leverage_market"],
        "netting_compression_pct": _ims_net["netting_compression_pct"],
        "margin_util_unnetted_pct": _ims_net["margin_util_unnetted_pct"],
        "margin_util_netted_pct": _ims_net["margin_util_netted_pct"],
        "annual_fee_saved_usd": _ims_net["annual_fee_saved_usd"],
        "annual_fee_saved_bps": _ims_net["annual_fee_saved_bps"],
        "exact_margin_cap_respected": _ims_net["exact_margin_cap_respected"],
        "stacks_summary": [
            {
                "stack_id": st["stack_id"],
                "code": st["code"],
                "name": st["name"],
                "pm_scale": 0.0 if st["stack_id"] in pod_halts_list else _pod_scales.get(st["stack_id"], 1.0),
                "status": "HALTED_POD" if st["stack_id"] in pod_halts_list else st["status"],
                "live_target_gross": 0.0 if st["stack_id"] in pod_halts_list else round(float(st["live_target_gross"]) * _pod_scales.get(st["stack_id"], 1.0), 4),
            }
            for st in _ims_payload["stacks"]
        ],
    }

    record: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "execution_mode": EXECUTION_MODE,
        "provenance_tier": tick_provenance,
        "real_historical_market_data": is_real_panel,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "status": "DRY_RUN_PREVIEW" if dry_run else ("ACTIVE_FORWARD_SHADOW_TICK" if is_real_panel else "FIXTURE_TEST_TICK"),
        "enabled": enabled,
        "as_of_utc": as_of_utc,
        "latest_bar_date": sep_sim["date_range"].get("end"),
        "profile": profile,
        "freshness": fresh,
        "venue_freshness": venue_freshness,
        "hl_only_snapshot": hl_snapshot_box,
        "all_exchanges_separate_snapshot": sep_snapshot_box,
        "forward_paper_book": paper_book_summary,
        "independent_multi_stack_tick": independent_multi_stack_tick,
        "unified_engines_status": unified_engines_status,
        "hl_only_target_weights": hl_w,
        "all_exchanges_target_weights": sep_w,
        "wrote_files": False,
    }

    if not dry_run and enabled:
        out_dir.mkdir(parents=True, exist_ok=True)
        latest_path = out_dir / "forward_shadow_latest.json"
        ledger_path = out_dir / "forward_shadow_ledger.jsonl"

        with gm._DirectoryWriteGuard(out_dir):
            gm._recover_pending_commit(out_dir, verify_forward_shadow_ledger)
            prev_hash = "0" * 64
            seq = 0
            prev_ledger_text = ""
            had_ledger = ledger_path.exists()
            if had_ledger:
                pre_ver = verify_forward_shadow_ledger(ledger_path)
                if not pre_ver["valid"]:
                    raise ValueError(f"FAIL_CLOSED_CORRUPTED_LEDGER: existing forward ledger failed verification ({pre_ver['error']})")
                prev_ledger_text = ledger_path.read_text(encoding="utf-8")
                seq = int(pre_ver["entries"])
                prev_hash = str(pre_ver["head_sha256"])

            # HIGH #2 & #6: Verify existing snapshot head, weights digests, and full snapshot content match ledger head!
            prev_lines = [ln for ln in prev_ledger_text.splitlines() if ln.strip()] if had_ledger else []
            last_ledg_obj = gm.loads_strict_json_object(prev_lines[-1]) if prev_lines else {}
            had_latest = latest_path.exists()
            prev_latest_text = latest_path.read_text(encoding="utf-8") if had_latest else None
            prev_snap_as_of_s = ""
            prev_snap_as_of_ns: Optional[int] = None
            if had_latest and prev_latest_text is not None:
                if not had_ledger:
                    raise ValueError("FAIL_CLOSED_CORRUPTED_LEDGER: forward ledger missing while snapshot exists")
                try:
                    existing_snap = gm.loads_strict_json_object(prev_latest_text)
                except Exception as exc_s:
                    raise ValueError(f"FAIL_CLOSED_CORRUPTED_LEDGER: existing snapshot invalid JSON ({exc_s})") from exc_s
                snap_lv = existing_snap.get("ledger_verification") if isinstance(existing_snap, Mapping) else None
                if not isinstance(snap_lv, Mapping):
                    raise ValueError("FAIL_CLOSED_CORRUPTED_LEDGER: existing snapshot missing ledger_verification")
                snap_head = str(snap_lv.get("head_sha256") or "")
                snap_entries = snap_lv.get("entries")
                if snap_head != prev_hash or snap_entries != seq:
                    raise ValueError(
                        f"FAIL_CLOSED_CORRUPTED_LEDGER: ledger truncation or head mismatch "
                        f"(snapshot={snap_entries}:{snap_head[:12]} vs ledger={seq}:{prev_hash[:12]})"
                    )
                # Verify snapshot weights digests, gross leverages, provenance, and full snapshot_sha256 match last ledger entry!
                snap_hl_w = existing_snap.get("hl_only_target_weights")
                snap_sep_w = existing_snap.get("all_exchanges_target_weights")
                snap_hl_box = existing_snap.get("hl_only_snapshot") if isinstance(existing_snap.get("hl_only_snapshot"), Mapping) else {}
                snap_sep_box = existing_snap.get("all_exchanges_separate_snapshot") if isinstance(existing_snap.get("all_exchanges_separate_snapshot"), Mapping) else {}
                if (
                    not isinstance(snap_hl_w, Mapping)
                    or not isinstance(snap_sep_w, Mapping)
                    or snap_hl_box.get("target_weights") != snap_hl_w
                    or snap_sep_box.get("target_weights") != snap_sep_w
                ):
                    raise ValueError("FAIL_CLOSED_CORRUPTED_LEDGER: forward snapshot weights structure corrupted")
                calc_hl_sha16 = hashlib.sha256(_dumps(snap_hl_w).encode("utf-8")).hexdigest()[:16]
                calc_sep_sha16 = hashlib.sha256(_dumps(snap_sep_w).encode("utf-8")).hexdigest()[:16]
                if (
                    calc_hl_sha16 != str(last_ledg_obj.get("hl_only_weights_sha16") or "")
                    or calc_sep_sha16 != str(last_ledg_obj.get("all_exchanges_weights_sha16") or "")
                    or snap_hl_box.get("gross_leverage") != last_ledg_obj.get("hl_only_gross")
                    or snap_sep_box.get("gross_leverage") != last_ledg_obj.get("all_exchanges_gross")
                    or existing_snap.get("as_of_utc") != last_ledg_obj.get("as_of_utc")
                    or existing_snap.get("latest_bar_date") != last_ledg_obj.get("latest_bar_date")
                    or existing_snap.get("status") != last_ledg_obj.get("status")
                    or existing_snap.get("provenance_tier") != last_ledg_obj.get("provenance_tier")
                    or existing_snap.get("real_historical_market_data") is not last_ledg_obj.get("real_historical_market_data")
                    or existing_snap.get("live_order_capable") is not last_ledg_obj.get("live_order_capable")
                ):
                    raise ValueError("FAIL_CLOSED_CORRUPTED_LEDGER: forward snapshot content disagrees with ledger head")
                if last_ledg_obj.get("snapshot_sha256") is not None:
                    snap_body_chk = {k: v for k, v in existing_snap.items() if k != "ledger_verification"}
                    calc_snap_sha = hashlib.sha256(_dumps(snap_body_chk).encode("utf-8")).hexdigest()
                    if calc_snap_sha != str(last_ledg_obj.get("snapshot_sha256")):
                        raise ValueError("FAIL_CLOSED_CORRUPTED_LEDGER: forward snapshot_sha256 mismatch vs ledger head")
                prev_snap_as_of_s = str(existing_snap.get("as_of_utc") or "")
                prev_snap_as_of_ns = _parse_iso_or_epoch_ns(prev_snap_as_of_s)

            # HIGH #4 & #5: Enforce strictly monotonic forward tick timestamps UNCONDITIONALLY against BOTH
            # ledger tail AND snapshot (even when forward_shadow_latest.json was removed!)
            last_ledg_as_of_s = str(last_ledg_obj.get("as_of_utc") or "")
            last_ledg_as_of_ns = _parse_iso_or_epoch_ns(last_ledg_as_of_s) if last_ledg_as_of_s else None
            cur_as_of_ns = _parse_iso_or_epoch_ns(as_of_utc)
            prev_bound_ns = max(
                [v for v in (prev_snap_as_of_ns, last_ledg_as_of_ns) if v is not None],
                default=None,
            )
            if prev_bound_ns is not None and (cur_as_of_ns is None or cur_as_of_ns <= prev_bound_ns):
                return {
                    "schema_version": SCHEMA_VERSION,
                    "engine_id": ENGINE_ID,
                    "execution_mode": EXECUTION_MODE,
                    "provenance_tier": record["provenance_tier"],
                    "real_historical_market_data": record["real_historical_market_data"],
                    "live_order_capable": LIVE_ORDER_CAPABLE,
                    "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
                    "status": "FAIL_CLOSED_BACKWARD_OR_DUPLICATE_TICK",
                    "enabled": enabled,
                    "wrote_files": False,
                    "as_of_utc": as_of_utc,
                    "previous_as_of_utc": prev_snap_as_of_s or last_ledg_as_of_s,
                    "hl_only_target_weights": {},
                    "all_exchanges_target_weights": {},
                }

            # Compute incremental $200k paper-book plan strictly inside _DirectoryWriteGuard (zero TOCTOU race!)
            if settle_paper_book:
                paper_plan = _compute_paper_book_plan(
                    out_dir,
                    bar_date=paper_bar_date,
                    as_of_utc=as_of_utc,
                    target_weights=paper_target_w,
                    sleeve_map=sleeve_map_all,
                    panel=paper_panel,
                    venue_shares=paper_venue_shares or gm.DEFAULT_VENUE_COLLATERAL_SHARES,
                    starting_capital_usd=starting_capital_usd,
                    provenance_tier=tick_provenance,
                )
                record["forward_paper_book"] = paper_plan["summary"]
                if isinstance(record.get("unified_engines_status"), dict):
                    rc_box = record["unified_engines_status"].get("real_pc_grand_stack")
                    if isinstance(rc_box, dict):
                        rc_box["forward_paper_book"] = paper_plan["summary"]

            record["wrote_files"] = True
            snap_body_new = {k: v for k, v in record.items() if k != "ledger_verification"}
            snapshot_sha256 = hashlib.sha256(_dumps(snap_body_new).encode("utf-8")).hexdigest()
            body = {
                "seq": seq,
                "prev_sha256": prev_hash,
                "schema_version": SCHEMA_VERSION,
                "execution_mode": EXECUTION_MODE,
                "provenance_tier": record["provenance_tier"],
                "status": record["status"],
                "real_historical_market_data": record["real_historical_market_data"],
                "live_order_capable": LIVE_ORDER_CAPABLE,
                "as_of_utc": as_of_utc,
                "latest_bar_date": record["latest_bar_date"],
                "hl_only_gross": record["hl_only_snapshot"]["gross_leverage"],
                "all_exchanges_gross": record["all_exchanges_separate_snapshot"]["gross_leverage"],
                "hl_only_weights_sha16": hashlib.sha256(_dumps(hl_w).encode("utf-8")).hexdigest()[:16],
                "all_exchanges_weights_sha16": hashlib.sha256(_dumps(sep_w).encode("utf-8")).hexdigest()[:16],
                "snapshot_sha256": snapshot_sha256,
            }
            entry = dict(body)
            entry["entry_sha256"] = hashlib.sha256(_dumps(body).encode("utf-8")).hexdigest()

            # Crash-safe WAL two-phase commit: WAL intent -> Ledger FIRST -> Snapshot SECOND -> clear WAL!
            new_ledger_text = prev_ledger_text + _dumps(entry) + "\n"
            record["ledger_verification"] = {
                "valid": True,
                "entries": seq + 1,
                "head_sha256": entry["entry_sha256"],
                "error": None,
            }
            latest_text = _dumps(record, indent=2) + "\n"
            wal_path = out_dir / ".apex_pending_commit.json"
            wal_payload = _dumps(
                {
                    "snapshot_path": str(latest_path),
                    "ledger_path": str(ledger_path),
                    "expected_head_sha256": entry["entry_sha256"],
                    "snapshot_text": latest_text,
                }
            )
            try:
                _atomic_write_text(wal_path, wal_payload)
                _atomic_write_text(ledger_path, new_ledger_text)
                ver = verify_forward_shadow_ledger(ledger_path)
                if not ver["valid"]:
                    raise RuntimeError(f"post_write_ledger_verification_failed:{ver['error']}")
                record["ledger_verification"] = ver
                _atomic_write_text(latest_path, latest_text)
                try:
                    if wal_path.exists():
                        wal_path.unlink()
                except OSError:
                    pass
            except Exception:
                # Always restore snapshot independently FIRST, then ledger, and ONLY unlink WAL if ledger restored!
                try:
                    if had_latest and prev_latest_text is not None:
                        _atomic_write_text(latest_path, prev_latest_text)
                    elif latest_path.exists():
                        latest_path.unlink()
                except Exception:
                    pass
                ledger_restored_ok = False
                try:
                    if had_ledger:
                        _atomic_write_text(ledger_path, prev_ledger_text)
                        ledger_restored_ok = True
                    elif ledger_path.exists():
                        ledger_path.unlink()
                        ledger_restored_ok = True
                    else:
                        ledger_restored_ok = True
                except Exception:
                    ledger_restored_ok = False
                if not ledger_restored_ok:
                    try:
                        if not had_ledger and not ledger_path.exists():
                            ledger_restored_ok = True
                        elif ledger_path.exists():
                            cur_v = verify_forward_shadow_ledger(ledger_path)
                            if cur_v.get("valid") is True and str(cur_v.get("head_sha256")) == prev_hash:
                                ledger_restored_ok = True
                    except Exception:
                        ledger_restored_ok = False
                if ledger_restored_ok:
                    try:
                        if wal_path.exists():
                            wal_path.unlink()
                    except OSError:
                        pass
                raise

            # Persist independent $200,000.00 forward paper-fill book state + hash-chained fills ledger
            if paper_plan is not None and paper_plan.get("needs_write"):
                _persist_paper_book(out_dir, paper_plan)

    return record


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="APEX Wave 21 Unified Multi-Engine Off-By-Default Grand Main Forward Shadow Bridge")
    parser.add_argument("--root", type=str, default=".", help="APEX repository root")
    parser.add_argument("--profile", type=str, default="DYNAMIC_RATCHET", help="Risk profile")
    parser.add_argument("--dry-run", action="store_true", help="Compute preview weights without writing ledger")
    parser.add_argument("--fixture", action="store_true", help="Run on offline deterministic fixture")
    parser.add_argument(
        "--if-due",
        action="store_true",
        default=False,
        help="Skip re-running if forward_shadow_latest.json was written within --min-interval-min and on-disk market data has not advanced",
    )
    parser.add_argument(
        "--min-interval-min",
        type=float,
        default=DEFAULT_MIN_INTERVAL_MINUTES,
        help="Minimum minutes between forward ticks when --if-due is set (default: 55)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Force a fresh forward tick even when --if-due would otherwise skip",
    )
    parser.add_argument(
        "--now-utc",
        type=str,
        default=None,
        help="Override UTC timestamp (ISO-8601 or epoch seconds) for deterministic forward ticks",
    )
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    now_ts_override = _parse_cli_now_utc(args.now_utc)
    panel = gm.build_grand_fixture_panel(n_days=360) if args.fixture else None
    out = run_grand_main_forward_tick(
        root,
        panel=panel,
        profile=args.profile,
        now_ts=now_ts_override,
        enforce_freshness=not args.fixture,
        dry_run=bool(args.dry_run or args.fixture),
        if_due=bool(args.if_due),
        min_interval_min=float(args.min_interval_min),
        force=bool(args.force),
    )
    print(_dumps({
        "status": out["status"],
        "enabled": out["enabled"],
        "wrote_files": out["wrote_files"],
        "skipped_not_due": bool(out.get("skipped_not_due", False)),
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": out["live_order_capable"],
        "hl_only_active": len(out.get("hl_only_target_weights") or {}),
        "all_exchanges_active": len(out.get("all_exchanges_target_weights") or {}),
        "paper_book_nav_usd": (out.get("forward_paper_book") or {}).get("nav_usd"),
        "unified_layers": sorted((out.get("unified_engines_status") or {}).keys()),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
