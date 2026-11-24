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
from decimal import Decimal
import hashlib
import io
import json
import math
import numbers
import os
from pathlib import Path
import tempfile
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from apex.fund import apex_grand_combined_main_stack as gm

SCHEMA_VERSION: str = "APEX_GRAND_MAIN_LIVE_SHADOW_V1"
ENGINE_ID: str = "grand_main_live_shadow"
ENGINE_VERSION: str = "19.0.0"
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
    """Return the newest mtime across on-disk live market feed files, or None if none exist."""
    newest: Optional[float] = None
    for rel in _LIVE_MARKET_FEED_DIRS:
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
    live: bool = False,
) -> Dict[str, Any]:
    """Run one off-by-default live forward shadow tick for the Grand Combined Main Stack.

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

    if if_due and not dry_run:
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

    record: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "execution_mode": EXECUTION_MODE,
        "provenance_tier": (PROVENANCE_TIER if is_real_panel else "OFFLINE_FIXTURE_SHADOW_TEST"),
        "real_historical_market_data": is_real_panel,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "status": "DRY_RUN_PREVIEW" if dry_run else ("ACTIVE_FORWARD_SHADOW_TICK" if is_real_panel else "FIXTURE_TEST_TICK"),
        "enabled": enabled,
        "as_of_utc": as_of_utc,
        "latest_bar_date": sep_sim["date_range"].get("end"),
        "profile": profile,
        "freshness": fresh,
        "hl_only_snapshot": {
            "regime": hl_sim["portfolio_telemetry"].get("latest_regime"),
            "gross_leverage": round(sum(abs(v) for v in hl_w.values()), 4),
            "active_sleeves": len(hl_w),
            "target_weights": hl_w,
            "ending_nav_usd": hl_sim["decimal_nav_accounting"].get("ending_nav_usd"),
            "exact_conservation": hl_sim["decimal_nav_accounting"].get("exact_conservation_passed"),
        },
        "all_exchanges_separate_snapshot": {
            "regime": sep_sim["portfolio_telemetry"].get("latest_regime"),
            "gross_leverage": round(sum(abs(v) for v in sep_w.values()), 4),
            "active_sleeves": len(sep_w),
            "target_weights": sep_w,
            "venue_collateral_shares": sep_sim["portfolio_telemetry"].get("latest_venue_collateral_shares"),
            "ending_nav_usd": sep_sim["decimal_nav_accounting"].get("ending_nav_usd"),
            "exact_conservation": sep_sim["decimal_nav_accounting"].get("exact_conservation_passed"),
        },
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

    return record


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="APEX Wave 19 Off-By-Default Grand Main Forward Shadow Bridge")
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
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    panel = gm.build_grand_fixture_panel(n_days=360) if args.fixture else None
    out = run_grand_main_forward_tick(
        root,
        panel=panel,
        profile=args.profile,
        enforce_freshness=not args.fixture,
        dry_run=bool(args.dry_run or args.fixture),
        if_due=bool(args.if_due),
        min_interval_min=float(args.min_interval_min),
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
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
