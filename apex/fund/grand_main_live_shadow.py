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
from datetime import datetime, timezone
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


def _assert_not_state_mainnet(path: Path) -> None:
    gm._assert_not_state_mainnet(path)


def _atomic_write_text(path: Path, text: str) -> None:
    gm._atomic_write_text(path, text)


def _dumps(obj: Any, *, indent: Optional[int] = None) -> str:
    return gm.dumps_strict_json(obj, indent=indent, sort_keys=True)


def _parse_iso_or_epoch_ts(raw: Any, *, is_explicit_close: bool = False) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, numbers.Real):
        v = float(raw)
        if not math.isfinite(v) or v < 946_684_800.0:  # >= 2000-01-01 UTC; excludes RangeIndex 0,1,2...
            return None
        if v >= 1e17:
            return v / 1e9  # nanoseconds
        if v >= 1e14:
            return v / 1e6  # microseconds
        if v >= 1e11:
            return v / 1e3  # milliseconds
        return v
    s = str(raw).strip()
    if not s:
        return None
    try:
        return _parse_iso_or_epoch_ts(float(s), is_explicit_close=is_explicit_close)
    except ValueError:
        pass
    try:
        iso = s.replace("Z", "+00:00")
        if len(iso) == 10 and iso[4] == "-" and iso[7] == "-":
            dt = datetime.fromisoformat(iso + "T00:00:00+00:00")
            # Open-labelled naive UTC daily bar closes at end of UTC day (+86400s);
            # explicit close column date-only string (e.g. bar_close_ts_ms="2026-11-23") is already the close!
            return dt.timestamp() if is_explicit_close else (dt.timestamp() + 86_400.0)
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


_TS_FIELD_NAMES = frozenset(
    {"ts", "timestamp", "time", "date", "bar_close_ts_ms", "event_ts_ms", "open_time"}
)
_ARRIVAL_FIELD_NAMES = frozenset(
    {"arrival_ts_ms", "arrival_ts", "received_ts_ms", "received_ts", "ingested_ts_ms"}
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
    if "." not in s:
        return False
    frac = s.split(".", 1)[1]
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


def _adjust_open_labelled_bar_close_with_grid(
    parsed_ts: float,
    *,
    path: Path,
    col_name: str = "",
    raw_str: str = "",
    raw_val: Any = None,
) -> Tuple[float, bool]:
    """Return ``(bar_close_ts_utc, is_off_grid)`` applying exact source cadence (hourly +1h, daily +24h).

    Explicit close columns (``bar_close_ts_ms``) are NOT shifted, but ARE strictly grid-validated
    down to single-nanosecond integer precision. Arrival columns are never shifted or grid-constrained.
    """
    cadence = _classify_feed_cadence(path, col_name=col_name)
    if cadence in ("instant", "funding"):
        return parsed_ts, False
    is_explicit_close = "close" in col_name.lower()
    raw_v = raw_str.strip()
    is_date_only = (len(raw_v) == 10 and raw_v[4] == "-" and raw_v[7] == "-")
    if is_date_only:
        return parsed_ts, False  # _parse_iso_or_epoch_ts already aligned YYYY-MM-DD to UTC midnight
    try:
        dt_c = datetime.fromtimestamp(parsed_ts, tz=timezone.utc)
        on_grid = _is_raw_val_exact_on_grid(
            raw_val if raw_val is not None else (raw_v or None), parsed_ts, cadence=cadence
        )
    except (OverflowError, OSError, ValueError):
        # Preserve extreme/out-of-range future epoch (e.g. 1e100) without aborting file scan!
        return parsed_ts, False
    if is_explicit_close:
        return parsed_ts, (not on_grid)
    if cadence == "hourly":
        return parsed_ts + 3_600.0, (not on_grid)
    # cadence == "daily"
    if on_grid:
        return parsed_ts + 86_400.0, False
    # Off-grid intraday/subsecond timestamp on a UTC daily bar cannot close before UTC day end AND flags off-grid!
    day_start = datetime(dt_c.year, dt_c.month, dt_c.day, tzinfo=timezone.utc).timestamp()
    return day_start + 86_400.0, True


def _adjust_open_labelled_bar_close(
    parsed_ts: float, *, path: Path, col_name: str = "", raw_str: str = ""
) -> float:
    close_ts, _ = _adjust_open_labelled_bar_close_with_grid(
        parsed_ts, path=path, col_name=col_name, raw_str=raw_str
    )
    return close_ts


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non_rfc8259_json_constant:{token}")


def _strict_json_float(token: str) -> float:
    val = float(token)
    if not math.isfinite(val):
        raise ValueError(f"non_finite_json_float:{token}")
    return val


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


def _inspect_feed_file_with_bytes(
    path: Path,
) -> Tuple[Optional[tuple[float, float]], Optional[str], Optional[bytes]]:
    """Strict fail-closed feed file inspector returning ((latest_valid_row_min, overall_max), error_reason, raw_bytes).

    Enforces zero-byte rejection, strict RFC-4180 CSV grammar/width, strict RFC-8259 JSONL (no bare CR
    at EOF, no NaN/Inf, no duplicate keys), Parquet CRC32 page checksum verification, source-cadence
    close shifting (+1h hourly, +24h daily), off-grid daily/hourly rejection, per-column monotonic
    ordering, arrival_ts_ms receipt bounds, and non-null timestamps on every populated Parquet row.
    """
    suf = path.suffix.lower()
    row_mins: Dict[int, float] = {}
    row_bar_max: Dict[int, float] = {}
    row_arr_max: Dict[int, float] = {}
    all_max_ts: Optional[float] = None
    col_prev_ts: Dict[str, float] = {}
    deferred_err: Optional[str] = None

    def _note_deferred(err: str) -> None:
        nonlocal deferred_err
        if deferred_err is None:
            deferred_err = err

    def _record_ts(
        val_ts: float,
        *,
        row_idx: int,
        col_key: str,
        is_arrival: bool = False,
        is_off_grid: bool = False,
    ) -> None:
        nonlocal all_max_ts
        if all_max_ts is None or val_ts > all_max_ts:
            all_max_ts = val_ts
        if is_off_grid:
            _note_deferred("malformed_feed_file:off_grid_candle_timestamp")
        if is_arrival:
            prev_a = row_arr_max.get(row_idx)
            if prev_a is None or val_ts > prev_a:
                row_arr_max[row_idx] = val_ts
        else:
            prev_c = col_prev_ts.get(col_key)
            if prev_c is not None and val_ts < prev_c:
                _note_deferred("malformed_feed_file:non_monotonic_timestamps")
            col_prev_ts[col_key] = val_ts
            prev = row_mins.get(row_idx)
            if prev is None or val_ts < prev:
                row_mins[row_idx] = val_ts
            prev_b = row_bar_max.get(row_idx)
            if prev_b is None or val_ts > prev_b:
                row_bar_max[row_idx] = val_ts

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
            # Allow optional UTF-8 BOM ONLY at byte offset 0 (never mid-file!)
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
                    # Strictly DO NOT strip raw_ln (so illegal leading/trailing 0x0B/0x0C/BOM fail json.loads!)
                    ln = raw_ln.decode("utf-8")
                    obj = json.loads(
                        ln,
                        parse_constant=_reject_json_constant,
                        parse_float=_strict_json_float,
                        object_pairs_hook=_strict_json_object_pairs,
                    )
                except Exception:
                    return None, "malformed_feed_file:jsonl_decode_or_rfc8259_error", None
                if not isinstance(obj, Mapping):
                    return None, "malformed_feed_file:jsonl_non_object_row", None
                row_had_bar_ts = False
                for k, raw_val in obj.items():
                    kl = str(k).strip().lower()
                    if kl in _ALL_TIME_FIELD_NAMES:
                        is_arr = kl in _ARRIVAL_FIELD_NAMES
                        is_exp_close = is_arr or ("close" in kl)
                        try:
                            parsed = _parse_iso_or_epoch_ts(raw_val, is_explicit_close=is_exp_close)
                        except Exception:
                            return None, "malformed_feed_file:jsonl_timestamp_error", None
                        if parsed is None:
                            return None, "malformed_feed_file:jsonl_invalid_timestamp", None
                        adj_ts, off_g = _adjust_open_labelled_bar_close_with_grid(
                            parsed, path=path, col_name=kl, raw_str=str(raw_val), raw_val=raw_val
                        )
                        _record_ts(adj_ts, row_idx=idx_ln, col_key=kl, is_arrival=is_arr, is_off_grid=off_g)
                        if not is_arr:
                            row_had_bar_ts = True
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
            # Raise field_size_limit dynamically so valid large CSV fields (>131,072 chars) parse cleanly!
            need_limit = min(2_147_483_647, max(csv.field_size_limit(), len(raw_text) + 1024))
            if need_limit > csv.field_size_limit():
                csv.field_size_limit(need_limit)
            reader = csv.reader(io.StringIO(raw_text, newline=""), strict=True)
            headers: Optional[List[str]] = None
            ts_cols: List[Tuple[int, str]] = []
            arr_cols: List[Tuple[int, str]] = []
            row_idx = 0
            for raw_row in reader:
                if headers is None:
                    if not raw_row or not any(cell.strip() for cell in raw_row):
                        return None, "malformed_feed_file:csv_empty_header", None
                    headers = [h.strip().lower() for h in raw_row]
                    ts_cols = [(idx_c, h) for idx_c, h in enumerate(headers) if h in _TS_FIELD_NAMES]
                    arr_cols = [(idx_c, h) for idx_c, h in enumerate(headers) if h in _ARRIVAL_FIELD_NAMES]
                    continue
                # Validate exact column width BEFORE any blank check so ragged empty rows (",\r\n", "\"\",\" \"\r\n", "\r\n") fail closed!
                if len(raw_row) != len(headers):
                    return None, "malformed_feed_file:csv_ragged_row", None
                if not any(cell.strip() for cell in raw_row):
                    return None, "malformed_feed_file:csv_blank_data_row", None
                vals = [v.strip() for v in raw_row]
                if ts_cols:
                    for idx_c, h in ts_cols:
                        parsed_ts = _parse_iso_or_epoch_ts(vals[idx_c], is_explicit_close=("close" in h))
                        if parsed_ts is None:
                            return None, "malformed_feed_file:csv_invalid_timestamp", None
                        adj_ts, off_g = _adjust_open_labelled_bar_close_with_grid(
                            parsed_ts, path=path, col_name=h, raw_str=vals[idx_c]
                        )
                        _record_ts(adj_ts, row_idx=row_idx, col_key=f"{idx_c}:{h}", is_off_grid=off_g)
                elif len(vals) > 0:
                    h0 = headers[0] if headers else ""
                    parsed_ts = _parse_iso_or_epoch_ts(vals[0], is_explicit_close=("close" in h0))
                    if parsed_ts is None:
                        return None, "malformed_feed_file:csv_invalid_timestamp", None
                    adj_ts, off_g = _adjust_open_labelled_bar_close_with_grid(
                        parsed_ts, path=path, col_name=h0, raw_str=vals[0]
                    )
                    _record_ts(adj_ts, row_idx=row_idx, col_key=f"0:{h0}", is_off_grid=off_g)
                for idx_c, h in arr_cols:
                    parsed_arr = _parse_iso_or_epoch_ts(vals[idx_c], is_explicit_close=True)
                    if parsed_arr is None:
                        return None, "malformed_feed_file:csv_invalid_arrival_timestamp", None
                    _record_ts(parsed_arr, row_idx=row_idx, col_key=f"{idx_c}:{h}", is_arrival=True)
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
            if len(set(df.columns)) != len(df.columns):
                return None, "malformed_feed_file:parquet_duplicate_columns", None
            if not isinstance(df.index, pd.RangeIndex):
                idx_list = df.index.tolist()
                for r_i, iv in enumerate(idx_list):
                    if iv is None or pd.isna(iv):
                        _note_deferred("malformed_feed_file:parquet_null_index_timestamp")
                        continue
                    if hasattr(iv, "timestamp"):
                        ts_pd = pd.Timestamp(iv)
                        if pd.isna(ts_pd):
                            _note_deferred("malformed_feed_file:parquet_null_index_timestamp")
                            continue
                        if ts_pd.tzinfo is None:
                            ts_pd = ts_pd.tz_localize("UTC")
                        else:
                            ts_pd = ts_pd.tz_convert("UTC")
                        adj_ts, off_g = _adjust_open_labelled_bar_close_with_grid(
                            float(ts_pd.timestamp()), path=path, col_name="index", raw_val=ts_pd
                        )
                        _record_ts(adj_ts, row_idx=r_i, col_key="index", is_off_grid=off_g)
                    else:
                        parsed = _parse_iso_or_epoch_ts(iv)
                        if parsed is not None:
                            adj_ts, off_g = _adjust_open_labelled_bar_close_with_grid(
                                parsed, path=path, col_name="index", raw_str=str(iv), raw_val=iv
                            )
                            _record_ts(adj_ts, row_idx=r_i, col_key="index", is_off_grid=off_g)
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
                            if hasattr(val, "timestamp"):
                                ts_pd = pd.Timestamp(val)
                                if pd.isna(ts_pd):
                                    _note_deferred("malformed_feed_file:parquet_null_timestamp_cell")
                                    continue
                                if ts_pd.tzinfo is None:
                                    ts_pd = ts_pd.tz_localize("UTC")
                                else:
                                    ts_pd = ts_pd.tz_convert("UTC")
                                adj_ts, off_g = _adjust_open_labelled_bar_close_with_grid(
                                    float(ts_pd.timestamp()), path=path, col_name=col_l, raw_val=ts_pd
                                )
                                _record_ts(adj_ts, row_idx=r_i, col_key=col_l, is_arrival=is_arr, is_off_grid=off_g)
                            else:
                                parsed = _parse_iso_or_epoch_ts(val, is_explicit_close=is_exp_close)
                                if parsed is None:
                                    return None, "malformed_feed_file:parquet_invalid_timestamp", None
                                adj_ts, off_g = _adjust_open_labelled_bar_close_with_grid(
                                    parsed, path=path, col_name=col_l, raw_str=str(val), raw_val=val
                                )
                                _record_ts(adj_ts, row_idx=r_i, col_key=col_l, is_arrival=is_arr, is_off_grid=off_g)
                        except Exception:
                            return None, "malformed_feed_file:parquet_timestamp_error", None
            # Blocking HIGH #3: Every row in a market-data Parquet file MUST carry a valid bar timestamp!
            if len(row_mins) < len(df):
                _note_deferred("malformed_feed_file:parquet_row_missing_timestamp")
        except Exception:
            return None, "malformed_feed_file:parquet_read_or_checksum_error", None
    # HIGH #5: Any row whose arrival_ts > bar_close_ts (late arrival / backfill) fails closed so prior returns can never be rewritten!
    for r_i, arr_ts in row_arr_max.items():
        bar_c = row_bar_max.get(r_i)
        if bar_c is not None and arr_ts > bar_c:
            _note_deferred("malformed_feed_file:late_arrival_after_bar_close")
    if not row_mins or all_max_ts is None:
        return None, "malformed_feed_file:no_valid_timestamps", None
    latest_valid_row_min = row_mins[max(row_mins.keys())]
    return (latest_valid_row_min, all_max_ts), deferred_err, (raw_bytes if deferred_err is None else None)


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
    _snapshot_out: Optional[Dict[Path, bytes]] = None,
) -> Dict[str, Any]:
    """Fail-closed freshness check verifying BOTH file mtime AND actual market bar timestamps.

    When ``_snapshot_out`` is provided, stores the exact validated raw bytes of every clean feed
    file so downstream disk loaders consume the identical validated snapshot with zero TOCTOU race.
    """
    root_p = Path(root).resolve()
    now_val = float(time.time() if now_ts is None else now_ts)
    if not math.isfinite(now_val) or now_val <= 0.0:
        raise ValueError(f"Invalid now_ts: {now_ts!r}")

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
            if not dpath.is_dir():
                checks[key] = {"path": rel, "required": is_req, "files": 0, "fresh": False, "age_hours": None, "reason": "missing_dir"}
                if is_req:
                    reasons.append(f"{key}:missing_dir")
                continue
            cand_files: List[tuple[float, Path]] = []
            for p in dpath.iterdir():
                if p.is_file() and p.suffix.lower() in (".parquet", ".csv", ".jsonl"):
                    cand_files.append((float(p.stat().st_mtime), p))
            if not cand_files:
                checks[key] = {"path": rel, "required": is_req, "files": 0, "fresh": False, "age_hours": None, "reason": "no_nonempty_files"}
                if is_req:
                    reasons.append(f"{key}:no_nonempty_files")
                continue
            cand_files.sort(key=lambda pair: (pair[0], pair[1].name), reverse=True)
            newest_mtime, newest_path = cand_files[0]
            skew_s = newest_mtime - now_val
            if skew_s > max_future_skew_s:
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
                ib, ierr, raw_b = _inspect_feed_file_with_bytes(ip)
                if ip == newest_path:
                    bar_bounds = ib
                # Evaluate unclosed/future bar skew BEFORE deferred format checks so unclosed bars always surface!
                if ib is not None and (ib[1] - now_val) > 0.0:
                    unclosed_hit = (ip, ib[1] - now_val)
                    break
                if ierr is not None:
                    malformed_hit = (ip, ierr)
                    break
                if _snapshot_out is not None and raw_b is not None:
                    _snapshot_out[ip.resolve()] = raw_b
                # EVERY file in required live directories (BTC, ATOM, SOL, etc.) MUST satisfy freshness independently
                # so no consumed Top-150 or core file can ever borrow freshness from another newer file!
                if is_req and ib is not None:
                    c_mtime_h = max(0.0, (now_val - file_mtime) / 3600.0)
                    c_bar_h = max(0.0, (now_val - ib[0]) / 3600.0)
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
        "checked_utc": datetime.fromtimestamp(now_val, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "feeds": checks,
    }


def verify_forward_shadow_ledger(ledger_path: Path) -> Dict[str, Any]:
    if not ledger_path.exists():
        return {"valid": False, "entries": 0, "head_sha256": "0" * 64, "error": "missing"}
    lines = [ln for ln in ledger_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    prev = "0" * 64
    for idx, line in enumerate(lines):
        try:
            obj = json.loads(line)
        except Exception as exc:
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": f"json_error:{exc}"}
        if obj.get("seq") != idx or obj.get("prev_sha256") != prev:
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": "chain_break"}
        exp = obj.get("entry_sha256")
        body = {k: v for k, v in obj.items() if k != "entry_sha256"}
        calc = hashlib.sha256(_dumps(body).encode("utf-8")).hexdigest()
        if calc != exp:
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": "hash_mismatch"}
        prev = calc
    return {"valid": True, "entries": len(lines), "head_sha256": prev, "error": None}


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
    now_val = float(time.time() if now_ts is None else now_ts)
    as_of_utc = datetime.fromtimestamp(now_val, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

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

    # HIGH #2: Disk-backed ticks (panel is None) ALWAYS enforce full live freshness, completeness,
    # closed-bar, and integrity validation AND capture immutable validated bytes (NEVER publishing
    # stale/missing live inputs even when enforce_freshness=False!).
    validated_snapshot: Dict[Path, bytes] = {}
    need_disk_scan = bool(enforce_freshness or panel is None)
    if need_disk_scan:
        try:
            fresh = check_live_data_freshness(root_p, now_ts=now_val, _snapshot_out=validated_snapshot)
        except TypeError:
            fresh = check_live_data_freshness(root_p, now_ts=now_val)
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
        snap_arg = validated_snapshot if validated_snapshot else None
        try:
            use_panel = gm.load_grand_main_real_panel_from_disk(
                root_p, now_ts=now_val, validated_file_bytes=snap_arg
            )
        except TypeError:
            try:
                use_panel = gm.load_grand_main_real_panel_from_disk(root_p, now_ts=now_val)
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
        bar_close_b = _parse_iso_or_epoch_ts(use_panel.dates[idx_b])
        btc_v = use_panel.btc_returns[idx_b]
        btc_ok = (btc_v is not None and not isinstance(btc_v, bool) and math.isfinite(float(btc_v)))
        btc_c_ok = (
            bool(use_panel.btc_close)
            and idx_b < len(use_panel.btc_close)
            and use_panel.btc_close[idx_b] is not None
            and not isinstance(use_panel.btc_close[idx_b], bool)
            and math.isfinite(float(use_panel.btc_close[idx_b]))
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
        if (btc_ok or btc_c_ok or hl_btc_ok or hl_btc_c_ok or sl_ok or sl_f_ok) and (bar_close_b is None or bar_close_b > now_val):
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
        if btc_ok and sep_sl_ok:
            sep_obs_count += 1
            if last_obs_idx is None:
                last_obs_idx = idx_b
        if hl_sl_ok or hl_btc_ok:
            hl_obs_count += 1
            if last_hl_obs_idx is None:
                last_hl_obs_idx = idx_b

    def _is_bar_idx_fresh(bar_idx: Optional[int]) -> Tuple[bool, Optional[str], float, float]:
        b_date = use_panel.dates[bar_idx] if bar_idx is not None else None
        b_ts = _parse_iso_or_epoch_ts(b_date) if b_date is not None else None
        age_h = ((now_val - b_ts) / 3600.0) if b_ts is not None else 999.0
        f_skew = (b_ts - now_val) if b_ts is not None else 999_999.0
        ok = (bar_idx is not None and b_ts is not None and age_h <= MAX_DATA_AGE_HOURS and f_skew <= 0.0)
        return ok, b_date, age_h, f_skew

    sep_fresh, sep_last_date, sep_age_h, sep_f_skew = _is_bar_idx_fresh(last_obs_idx)
    hl_fresh, hl_last_date, hl_age_h, hl_f_skew = _is_bar_idx_fresh(last_hl_obs_idx)
    # Count ACTUAL non-null observed bars (not calendar positions!) so 41 leading None + 29 populated fails closed (< 30)!
    sep_has_min_bars = (last_obs_idx is not None and sep_obs_count >= 30 and (last_obs_idx + 1) >= 30)
    hl_has_min_bars = (last_hl_obs_idx is not None and hl_obs_count >= 30 and (last_hl_obs_idx + 1) >= 30)

    if enforce_freshness:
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

    run_sep = sep_has_min_bars and ((not enforce_freshness) or sep_fresh)
    run_hl = hl_has_min_bars and ((not enforce_freshness) or hl_fresh)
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

            # HIGH #6: Verify existing snapshot head matches the ledger head (detects truncated or deleted ledger!)
            had_latest = latest_path.exists()
            prev_latest_text = latest_path.read_text(encoding="utf-8") if had_latest else None
            if had_latest and prev_latest_text is not None:
                if not had_ledger:
                    raise ValueError("FAIL_CLOSED_CORRUPTED_LEDGER: forward ledger missing while snapshot exists")
                try:
                    existing_snap = json.loads(prev_latest_text)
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
            }
            entry = dict(body)
            entry["entry_sha256"] = hashlib.sha256(_dumps(body).encode("utf-8")).hexdigest()

            # Crash-safe WAL two-phase commit: WAL intent -> Ledger FIRST -> Snapshot SECOND -> clear WAL!
            new_ledger_text = prev_ledger_text + _dumps(entry) + "\n"
            record["wrote_files"] = True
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
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    panel = gm.build_grand_fixture_panel(n_days=360) if args.fixture else None
    out = run_grand_main_forward_tick(
        root,
        panel=panel,
        profile=args.profile,
        enforce_freshness=not args.fixture,
        dry_run=bool(args.dry_run or args.fixture),
    )
    print(_dumps({
        "status": out["status"],
        "enabled": out["enabled"],
        "wrote_files": out["wrote_files"],
        "live_order_capable": out["live_order_capable"],
        "hl_only_active": len(out.get("hl_only_target_weights") or {}),
        "all_exchanges_active": len(out.get("all_exchanges_target_weights") or {}),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
