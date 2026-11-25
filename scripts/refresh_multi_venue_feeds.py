"""APEX Wave 21 Public Multi-Venue Closed-Bar Feed Refresher (Read-Only Public REST, Zero API Keys).

================================================================================
FORMAL SPECIFICATION & ISOLATION GUARANTEES (docs/GROUND_TRUTH.md §1, §2, §4)
================================================================================
1. Strictly Read-Only Public Market Data (Zero Secrets / Zero Order Authority)
   - ``EXECUTION_MODE = "READ_ONLY_PUBLIC_REST"``
   - ``LIVE_ORDER_CAPABLE = False``
   - ``API_KEYS_USED = False``
   - Uses ONLY public unauthenticated REST endpoints (Binance USD-M/Spot, OKX,
     Bybit) and public yfinance ETF daily closes. Never reads `.env*`, API keys,
     private keys, or wallet files; never sends Authorization headers.

2. Strict 00:00 UTC Closed-Bar Cutoff (Zero Intraday Lookahead)
   - Daily bars are open-labelled UTC (`00:00:00 UTC`). A bar opened at `T_open`
     closes strictly at `T_close = T_open + 86_400_000 ms`.
   - Any candle with `T_open % 86_400_000 != 0` or `T_close > now_ms` (including
     the current unclosed UTC day!) is strictly rejected BEFORE serialization.
   - Funding observations require `funding_ts_ms <= now_ms`, finite rates, and
     strictly unique monotonically ascending timestamps.

3. Strict Directory Isolation (Historical Archives Immutable)
   - NEVER writes to `data/universe`, `data/binance_spot`, `data/depth`,
     `data/etf` (read-only historical seed only), `data/hl/d1`, or
     `state/mainnet/*`.
   - Writes ONLY to:
       * `data/live_multi_venue/binance/perp_d1/<SYM>USDT.parquet`
       * `data/live_multi_venue/binance/spot_d1/<SYM>USDT.parquet`
       * `data/live_multi_venue/binance/funding/<SYM>USDT.parquet`
       * `data/live_multi_venue/okx/perp_d1/<SYM>USDT.parquet`
       * `data/live_multi_venue/bybit/perp_d1/<SYM>USDT.parquet`
       * `data/etf_live/<SYM>_D1.csv` & `data/etf_live/<SYM>_D1.parquet`
         (all 28 symbols from `MT5_INSTRUMENT_CATALOG`)
       * `data/live_multi_venue/refresh_status.json` (atomic strict RFC-8259)
   - All Parquet files are written atomically with pyarrow CRC32 page checksums
     (`write_page_checksum=True`), fsync, and `replace_retry`.
================================================================================
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import secrets
import sys
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

# Ensure repository root is importable when invoked as `python scripts/refresh_multi_venue_feeds.py`
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from apex.fsutil import replace_retry
from apex.strategies.mt5_macro_fx_commodities_engine import MT5_INSTRUMENT_CATALOG

SCHEMA_VERSION: str = "APEX_MULTI_VENUE_FEED_REFRESH_V1"
EXECUTION_MODE: str = "READ_ONLY_PUBLIC_REST"
LIVE_ORDER_CAPABLE: bool = False
API_KEYS_USED: bool = False

DAY_MS: int = 86_400_000
DEFAULT_TIMEOUT_S: float = 10.0
DEFAULT_RETRIES: int = 2
DEFAULT_LIMIT: int = 90
USER_AGENT: str = "APEX-MultiVenue-PublicFeedRefresher/1.0"

# Top-20 liquid crypto symbols refreshed across public CEX REST endpoints
DEFAULT_CRYPTO_SYMBOLS: Tuple[str, ...] = (
    "BTC",
    "ETH",
    "SOL",
    "XRP",
    "BNB",
    "DOGE",
    "ADA",
    "AVAX",
    "LINK",
    "SUI",
    "LTC",
    "BCH",
    "UNI",
    "AAVE",
    "NEAR",
    "APT",
    "ARB",
    "OP",
    "TIA",
    "INJ",
)

# All 28 macro ETF/FX/Metals/Energy/Rates/Equity/Credit/Agri proxies from MT5_INSTRUMENT_CATALOG
ALL_MT5_ETF_SYMBOLS: Tuple[str, ...] = tuple(MT5_INSTRUMENT_CATALOG.keys())

ALL_VENUE_KEYS: Tuple[str, ...] = (
    "binance_perp_d1",
    "binance_spot_d1",
    "binance_funding",
    "okx_perp_d1",
    "bybit_perp_d1",
    "etf_live_mt5",
)

# Historical archive & live-money directories strictly forbidden as write targets
_FORBIDDEN_WRITE_PREFIXES: Tuple[Tuple[str, ...], ...] = (
    ("state", "mainnet"),
    ("data", "universe"),
    ("data", "universe_ohlcv"),
    ("data", "binance_spot"),
    ("data", "depth"),
    ("data", "etf"),
    ("data", "hl", "d1"),
)

_ALLOWED_WRITE_PREFIXES: Tuple[Tuple[str, ...], ...] = (
    ("data", "live_multi_venue"),
    ("data", "etf_live"),
)


class GeoBlockedError(RuntimeError):
    """Raised when a public REST endpoint returns HTTP 451 or 403 geo-block."""

    def __init__(self, status_code: int, url: str) -> None:
        self.status_code = int(status_code)
        self.url = url
        super().__init__(f"http_{status_code}_geo_blocked")


# ---------------------------------------------------------------------------
# Strict Safety, JSON & Atomic File Helpers
# ---------------------------------------------------------------------------
def _assert_safe_output_path(root: Path, target: Path) -> None:
    """Fail-closed write containment: allow ONLY `data/live_multi_venue/*` and `data/etf_live/*`."""
    root_r = Path(root).resolve()
    raw_norm = str(target).replace("\\", "/").lower()
    if "state/mainnet" in raw_norm:
        raise ValueError(f"FAIL_CLOSED_MAINNET_GUARD: refusing write into state/mainnet: {target}")
    if target.is_symlink():
        raise ValueError(f"FAIL_CLOSED_SYMLINK_GUARD: refusing write to symlink: {target}")

    try:
        rel = target.resolve().relative_to(root_r)
    except ValueError as exc:
        raise ValueError(f"FAIL_CLOSED_PATH_ESCAPE: target outside root: {target}") from exc

    parts = tuple(p.lower() for p in rel.parts)
    for pref in _FORBIDDEN_WRITE_PREFIXES:
        if len(parts) >= len(pref) and parts[: len(pref)] == pref:
            raise ValueError(f"FAIL_CLOSED_ARCHIVE_GUARD: refusing mutation of protected path: {rel.as_posix()}")

    if not any(len(parts) > len(pref) and parts[: len(pref)] == pref for pref in _ALLOWED_WRITE_PREFIXES):
        raise ValueError(f"FAIL_CLOSED_OUTPUT_SCOPE: target outside allowed live feed dirs: {rel.as_posix()}")


def _to_json_safe(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float rejected in strict JSON: {obj!r}")
        return 0.0 if obj == 0.0 else obj
    if isinstance(obj, Mapping):
        return {str(k): _to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_json_safe(v) for v in obj]
    raise TypeError(f"Unsupported JSON type: {type(obj).__name__}")


def dumps_strict_json(obj: Any, *, indent: Optional[int] = 2) -> str:
    return json.dumps(_to_json_safe(obj), allow_nan=False, indent=indent, sort_keys=True)


def _fsync_parent(d: Path) -> None:
    if os.name == "nt":
        return
    try:
        fd = os.open(str(d), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_write_text(root: Path, path: Path, text: str, *, keep_bak: bool = True) -> None:
    _assert_safe_output_path(root, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = text.encode("utf-8")
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    bak_tmp: Optional[Path] = None
    try:
        with open(tmp, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        if keep_bak and path.exists():
            bak = path.with_name(path.name + ".bak")
            _assert_safe_output_path(root, bak)
            prev_bytes = path.read_bytes()
            bak_tmp = path.with_name(f".{bak.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
            with open(bak_tmp, "wb") as bfh:
                bfh.write(prev_bytes)
                bfh.flush()
                os.fsync(bfh.fileno())
            replace_retry(bak_tmp, bak)
            bak_tmp = None
        replace_retry(tmp, path)
        _fsync_parent(path.parent)
    finally:
        for leftover in (tmp, bak_tmp):
            if leftover is not None:
                try:
                    leftover.unlink()
                except OSError:
                    pass


def _atomic_write_parquet(root: Path, path: Path, df: pd.DataFrame) -> None:
    """Write Parquet atomically with CRC32 page checksums (required by grand_main_live_shadow)."""
    _assert_safe_output_path(root, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        table = pa.Table.from_pandas(df)
        pq.write_table(table, tmp, write_page_checksum=True)
        with open(tmp, "rb+") as fh:
            os.fsync(fh.fileno())
        replace_retry(tmp, path)
        _fsync_parent(path.parent)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _atomic_write_etf_csv(root: Path, path: Path, df: pd.DataFrame) -> None:
    """Write strict RFC-4180 CSV preserving existing `data/etf_live/<SYM>_D1.csv` format."""
    _assert_safe_output_path(root, path)
    out_df = df[["open", "high", "low", "close", "volume"]].copy()
    out_df.index = pd.DatetimeIndex(out_df.index).strftime("%Y-%m-%d")
    out_df.index.name = "time"
    csv_text = out_df.to_csv(lineterminator="\n")
    _atomic_write_text(root, path, csv_text, keep_bak=False)


# ---------------------------------------------------------------------------
# Timestamp & Strict Closed-Bar Filtering Helpers
# ---------------------------------------------------------------------------
def _parse_now_utc(now_utc: Optional[str] = None, now_ts: Optional[float] = None) -> Tuple[datetime, int]:
    if now_utc is not None and now_ts is not None:
        raise ValueError("Specify at most one of now_utc or now_ts")
    if now_utc is not None:
        s = str(now_utc).strip()
        iso = (s[:-1] + "+00:00") if s.endswith(("Z", "z")) else s
        dt = datetime.fromisoformat(iso)
        dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
        now_ms = int(dt.timestamp() * 1000)
        return dt, now_ms
    ts_val = time.time() if now_ts is None else float(now_ts)
    if not math.isfinite(ts_val) or ts_val <= 0.0:
        raise ValueError(f"Invalid now_ts: {now_ts!r}")
    dt = datetime.fromtimestamp(ts_val, tz=timezone.utc)
    return dt, int(ts_val * 1000)


def _finite_pos(val: Any) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return None
    return fv if (math.isfinite(fv) and fv > 0.0) else None


def _finite_nonneg(val: Any) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return None
    return fv if (math.isfinite(fv) and fv >= 0.0) else None


def _finite_real(val: Any) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return None
    return fv if math.isfinite(fv) else None


def _build_clean_d1_frame(records: List[Tuple[int, float, float, float, float, float]]) -> pd.DataFrame:
    """Build strictly sorted, deduplicated naive-UTC midnight D1 OHLCV DataFrame."""
    if not records:
        return pd.DataFrame(
            columns=["open", "high", "low", "close", "volume"],
            index=pd.DatetimeIndex([], name="time"),
        )
    by_ms: Dict[int, Tuple[float, float, float, float, float]] = {}
    for open_ms, o, h, l, c, v in records:
        h_clean = max(o, h, c)
        l_clean = min(o, l, c)
        by_ms[int(open_ms)] = (o, h_clean, l_clean, c, v)
    ordered_ms = sorted(by_ms.keys())
    idx = pd.to_datetime(ordered_ms, unit="ms", utc=True).tz_localize(None)
    idx.name = "time"
    rows = [by_ms[m] for m in ordered_ms]
    return pd.DataFrame(rows, index=idx, columns=["open", "high", "low", "close", "volume"])


def parse_binance_klines_closed_d1(rows: Any, *, now_ms: int) -> pd.DataFrame:
    """Parse Binance /fapi/v1/klines or /api/v3/klines strictly rejecting unclosed 00:00 UTC bars."""
    if not isinstance(rows, list):
        raise ValueError(f"Expected Binance klines list, got {type(rows).__name__}")
    clean: List[Tuple[int, float, float, float, float, float]] = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        try:
            open_ms = int(row[0])
        except (TypeError, ValueError):
            continue
        if open_ms % DAY_MS != 0:
            continue
        if open_ms + DAY_MS > now_ms:
            continue  # Strictly reject unclosed current-day or future bar!
        if len(row) >= 7:
            try:
                close_ms = int(row[6])
                if close_ms >= now_ms:
                    continue
            except (TypeError, ValueError):
                pass
        o = _finite_pos(row[1])
        h = _finite_pos(row[2])
        l = _finite_pos(row[3])
        c = _finite_pos(row[4])
        v = _finite_nonneg(row[5])
        if None in (o, h, l, c, v):
            continue
        clean.append((open_ms, o, h, l, c, v))  # type: ignore[arg-type]
    return _build_clean_d1_frame(clean)


def parse_binance_funding_closed(rows: Any, *, now_ms: int) -> pd.DataFrame:
    """Parse Binance /fapi/v1/fundingRate into unique strictly ascending UTC-indexed DataFrame."""
    if not isinstance(rows, list):
        raise ValueError(f"Expected Binance fundingRate list, got {type(rows).__name__}")
    by_ms: Dict[int, float] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        try:
            ts_ms = int(row.get("fundingTime"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if ts_ms <= 0 or ts_ms > now_ms:
            continue
        rate = _finite_real(row.get("fundingRate"))
        if rate is None:
            continue
        by_ms[ts_ms] = rate
    if not by_ms:
        return pd.DataFrame(columns=["fundingRate"], index=pd.DatetimeIndex([], tz="UTC", name="timestamp"))
    ordered = sorted(by_ms.keys())
    idx = pd.to_datetime(ordered, unit="ms", utc=True)
    idx.name = "timestamp"
    return pd.DataFrame({"fundingRate": [by_ms[m] for m in ordered]}, index=idx)


def parse_okx_klines_closed_d1(payload: Any, *, now_ms: int) -> pd.DataFrame:
    """Parse OKX /api/v5/market/candles?bar=1Dutc strictly rejecting unclosed bars."""
    if not isinstance(payload, Mapping):
        raise ValueError(f"Expected OKX payload dict, got {type(payload).__name__}")
    code = str(payload.get("code", ""))
    if code != "0":
        raise ValueError(f"OKX API error code={code!r} msg={payload.get('msg')!r}")
    data = payload.get("data")
    if not isinstance(data, list):
        raise ValueError("OKX payload missing data list")
    clean: List[Tuple[int, float, float, float, float, float]] = []
    for row in data:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        if len(row) >= 9 and str(row[8]) != "1":
            continue  # OKX confirm flag: "0" means candle is still open!
        try:
            open_ms = int(row[0])
        except (TypeError, ValueError):
            continue
        if open_ms % DAY_MS != 0 or open_ms + DAY_MS > now_ms:
            continue
        o = _finite_pos(row[1])
        h = _finite_pos(row[2])
        l = _finite_pos(row[3])
        c = _finite_pos(row[4])
        v = _finite_nonneg(row[5])
        if None in (o, h, l, c, v):
            continue
        clean.append((open_ms, o, h, l, c, v))  # type: ignore[arg-type]
    return _build_clean_d1_frame(clean)


def parse_bybit_klines_closed_d1(payload: Any, *, now_ms: int) -> pd.DataFrame:
    """Parse Bybit /v5/market/kline?category=linear&interval=D strictly rejecting unclosed bars."""
    if not isinstance(payload, Mapping):
        raise ValueError(f"Expected Bybit payload dict, got {type(payload).__name__}")
    ret_code = payload.get("retCode")
    if ret_code != 0:
        raise ValueError(f"Bybit API error retCode={ret_code!r} retMsg={payload.get('retMsg')!r}")
    result = payload.get("result")
    rows = result.get("list") if isinstance(result, Mapping) else None
    if not isinstance(rows, list):
        raise ValueError("Bybit payload missing result.list")
    clean: List[Tuple[int, float, float, float, float, float]] = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        try:
            open_ms = int(row[0])
        except (TypeError, ValueError):
            continue
        if open_ms % DAY_MS != 0 or open_ms + DAY_MS > now_ms:
            continue
        o = _finite_pos(row[1])
        h = _finite_pos(row[2])
        l = _finite_pos(row[3])
        c = _finite_pos(row[4])
        v = _finite_nonneg(row[5])
        if None in (o, h, l, c, v):
            continue
        clean.append((open_ms, o, h, l, c, v))  # type: ignore[arg-type]
    return _build_clean_d1_frame(clean)


def normalize_etf_closed_d1(raw: Any, *, now_utc: datetime) -> pd.DataFrame:
    """Normalize a yfinance-like DataFrame into closed UTC-midnight D1 bars (`bar_date + 1d <= now_utc`)."""
    if raw is None or not isinstance(raw, pd.DataFrame) or len(raw) == 0:
        return _build_clean_d1_frame([])
    df = raw.copy()
    df.columns = [
        (str(c[0]).strip().lower() if isinstance(c, tuple) else str(c).strip().lower())
        for c in df.columns
    ]
    if "close" not in df.columns:
        return _build_clean_d1_frame([])
    # Deduplicate columns if yfinance produced duplicate flattened names
    df = df.loc[:, ~df.columns.duplicated()]
    for col in ("open", "high", "low"):
        if col not in df.columns:
            df[col] = df["close"]
    if "volume" not in df.columns:
        df["volume"] = 0.0

    idx = pd.to_datetime(df.index, errors="coerce")
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_convert("UTC").tz_localize(None)
    cutoff_date = now_utc.astimezone(timezone.utc).date()
    records: List[Tuple[int, float, float, float, float, float]] = []
    for pos, ts in enumerate(idx):
        if pd.isna(ts):
            continue
        bar_d = ts.date()
        # Strict 00:00 UTC closed-bar cutoff: bar labelled bar_d closes at (bar_d + 1 day) 00:00:00 UTC
        bar_close_dt = datetime(bar_d.year, bar_d.month, bar_d.day, tzinfo=timezone.utc) + timedelta(days=1)
        if bar_close_dt > now_utc.astimezone(timezone.utc) or bar_d >= cutoff_date:
            continue
        row = df.iloc[pos]
        o = _finite_pos(row["open"])
        h = _finite_pos(row["high"])
        l = _finite_pos(row["low"])
        c = _finite_pos(row["close"])
        v = _finite_nonneg(row["volume"])
        if None in (o, h, l, c, v):
            continue
        open_ms = int(datetime(bar_d.year, bar_d.month, bar_d.day, tzinfo=timezone.utc).timestamp() * 1000)
        records.append((open_ms, o, h, l, c, v))  # type: ignore[arg-type]
    return _build_clean_d1_frame(records)


def _merge_d1_frames(
    existing: Optional[pd.DataFrame],
    fresh: pd.DataFrame,
    *,
    now_utc: datetime,
    dividend_splice: bool = False,
) -> pd.DataFrame:
    """Merge freshly fetched closed bars onto existing history, keeping ONLY strictly closed bars."""
    cutoff_ts = pd.Timestamp(now_utc.astimezone(timezone.utc).date())
    clean_old: Optional[pd.DataFrame] = None
    if existing is not None and len(existing) > 0:
        old_df = existing.copy()
        old_df.columns = [str(c).strip().lower() for c in old_df.columns]
        if "close" in old_df.columns:
            for col in ("open", "high", "low"):
                if col not in old_df.columns:
                    old_df[col] = old_df["close"]
            if "volume" not in old_df.columns:
                old_df["volume"] = 0.0
            old_idx = pd.to_datetime(old_df.index, errors="coerce")
            if getattr(old_idx, "tz", None) is not None:
                old_idx = old_idx.tz_convert("UTC").tz_localize(None)
            old_df = old_df.loc[~pd.isna(old_idx), ["open", "high", "low", "close", "volume"]].copy()
            old_df.index = pd.DatetimeIndex(old_idx[~pd.isna(old_idx)]).normalize()
            old_df.index.name = "time"
            old_df = old_df[old_df.index < cutoff_ts]
            old_df = old_df[~old_df.index.duplicated(keep="last")].sort_index()
            if len(old_df) > 0:
                clean_old = old_df

    if clean_old is None or len(clean_old) == 0:
        out = fresh.copy()
    elif len(fresh) == 0:
        out = clean_old.copy()
    elif dividend_splice:
        shared = clean_old.index.intersection(fresh.index)
        if len(shared) > 0:
            old_ref = float(clean_old.loc[shared[-1], "close"])
            new_ref = float(fresh.loc[shared[-1], "close"])
            k = (old_ref / new_ref) if (old_ref > 0.0 and new_ref > 0.0) else 1.0
            tail = fresh[fresh.index > clean_old.index[-1]].copy()
            if len(tail) > 0:
                tail[["open", "high", "low", "close"]] = tail[["open", "high", "low", "close"]] * k
                out = pd.concat([clean_old, tail])
            else:
                out = clean_old.copy()
        else:
            out = pd.concat([clean_old, fresh[fresh.index > clean_old.index[-1]]])
    else:
        combined = pd.concat([clean_old, fresh])
        out = combined[~combined.index.duplicated(keep="last")].sort_index()

    if len(out) > 0:
        out = out[out.index < cutoff_ts]
        out = out[~out.index.duplicated(keep="last")].sort_index()
        out.index.name = "time"
    return out


def _merge_funding_frames(
    existing: Optional[pd.DataFrame],
    fresh: pd.DataFrame,
    *,
    now_ms: int,
) -> pd.DataFrame:
    now_ts = pd.Timestamp(now_ms, unit="ms", tz="UTC")
    parts: List[pd.DataFrame] = []
    if existing is not None and len(existing) > 0:
        e = existing.copy()
        e.columns = [str(c).strip() for c in e.columns]
        col = "fundingRate" if "fundingRate" in e.columns else ("rate" if "rate" in e.columns else None)
        if col is not None:
            e = e[[col]].rename(columns={col: "fundingRate"})
            idx = pd.to_datetime(e.index, utc=True, errors="coerce")
            e = e.loc[~pd.isna(idx)].copy()
            e.index = idx[~pd.isna(idx)]
            e = e[e.index <= now_ts]
            if len(e) > 0:
                parts.append(e)
    if len(fresh) > 0:
        parts.append(fresh[fresh.index <= now_ts])
    if not parts:
        return pd.DataFrame(columns=["fundingRate"], index=pd.DatetimeIndex([], tz="UTC", name="timestamp"))
    merged = pd.concat(parts)
    merged = merged[~merged.index.duplicated(keep="last")].sort_index()
    merged.index.name = "timestamp"
    return merged


# ---------------------------------------------------------------------------
# Read-Only Public HTTP Client (Zero Auth / Zero Secrets)
# ---------------------------------------------------------------------------
_BINANCE_FAPI_HOSTS: Tuple[str, ...] = (
    "fapi.binance.com",
    "fapi1.binance.com",
    "fapi2.binance.com",
    "fapi3.binance.com",
)


def fetch_json_with_retry(
    url: str,
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    retries: int = DEFAULT_RETRIES,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Any:
    """Fetch public REST JSON with bounded retries, Binance FAPI mirror fallback, and clean geo-block detection."""
    parsed = urlparse.urlparse(url)
    if parsed.scheme not in ("https", "http"):
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r}")
    candidate_urls: List[str] = [url]
    if parsed.netloc == "fapi.binance.com":
        for alt_host in _BINANCE_FAPI_HOSTS[1:]:
            candidate_urls.append(parsed._replace(netloc=alt_host).geturl())
    attempts = max(1, int(retries) + 1)
    last_exc: Optional[Exception] = None
    for cand_url in candidate_urls:
        for attempt in range(attempts):
            if attempt > 0:
                sleep_fn(min(3.0, 0.5 * (2 ** (attempt - 1))))
            req = urlrequest.Request(
                cand_url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json",
                },
                method="GET",
            )
            try:
                with urlrequest.urlopen(req, timeout=float(timeout_s)) as resp:
                    raw = resp.read().decode("utf-8", errors="strict")
                    return json.loads(raw)
            except urlerror.HTTPError as exc:
                code = int(getattr(exc, "code", 0) or 0)
                if code in (451, 403):
                    raise GeoBlockedError(code, cand_url) from exc
                last_exc = exc
                if code in (400, 404):
                    break  # Symbol unsupported / bad request -> no retry needed
            except (urlerror.URLError, TimeoutError, OSError, ValueError) as exc:
                last_exc = exc
        # If it was a 400/404 symbol error, don't try mirror hosts
        if isinstance(last_exc, urlerror.HTTPError) and int(getattr(last_exc, "code", 0) or 0) in (400, 404):
            break
    assert last_exc is not None
    raise last_exc


def _default_yfinance_downloader(symbol: str) -> Any:
    import yfinance as yf  # Lazy import so offline runs without yfinance degrade gracefully

    return yf.download(symbol, period="90d", interval="1d", auto_adjust=True, progress=False)


# ---------------------------------------------------------------------------
# Per-Venue Refreshers
# ---------------------------------------------------------------------------
def _safe_read_existing_parquet(path: Path) -> Optional[pd.DataFrame]:
    if not path.is_file():
        return None
    try:
        return pd.read_parquet(path)
    except Exception:
        return None


def _safe_read_existing_csv(path: Path) -> Optional[pd.DataFrame]:
    if not path.is_file():
        return None
    try:
        return pd.read_csv(path, index_col=0, parse_dates=True)
    except Exception:
        return None


def _refresh_crypto_venue(
    root: Path,
    *,
    venue_key: str,
    rel_dir: str,
    symbols: Sequence[str],
    url_builder: Callable[[str, int], str],
    parser_fn: Callable[[Any, int], pd.DataFrame],
    is_funding: bool,
    limit: int,
    now_utc: datetime,
    now_ms: int,
    dry_run: bool,
    http_get: Callable[[str], Any],
) -> Dict[str, Any]:
    out_dir = root / rel_dir
    as_of_utc = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    updated = 0
    skipped_unclosed = 0
    errors: Dict[str, str] = {}
    last_dates: List[str] = []
    geo_blocked = False

    for raw_sym in symbols:
        sym = str(raw_sym).strip().upper()
        if not sym:
            continue
        url = url_builder(sym, int(limit))
        try:
            payload = http_get(url)
            fresh_df = parser_fn(payload, now_ms)
        except GeoBlockedError as exc:
            geo_blocked = True
            errors[sym] = str(exc)
            break  # Venue geo-blocked: stop hammering remaining symbols cleanly
        except Exception as exc:
            err_s = f"{type(exc).__name__}:{str(exc)[:120]}"
            errors[sym] = err_s
            if updated == 0 and len(errors) >= 2 and ("10054" in err_s or "timed out" in err_s.lower()):
                break  # Fail-fast when venue TCP host resets consecutive symbols
            continue

        if len(fresh_df) == 0:
            skipped_unclosed += 1
            errors[sym] = "no_closed_bars_available"
            continue

        out_path = out_dir / f"{sym}USDT.parquet"
        existing = _safe_read_existing_parquet(out_path)
        if is_funding:
            merged = _merge_funding_frames(existing, fresh_df, now_ms=now_ms)
        else:
            merged = _merge_d1_frames(existing, fresh_df, now_utc=now_utc, dividend_splice=False)

        if len(merged) == 0:
            skipped_unclosed += 1
            errors[sym] = "empty_after_closed_bar_filter"
            continue

        if not dry_run:
            _atomic_write_parquet(root, out_path, merged)
        updated += 1
        last_dates.append(pd.Timestamp(merged.index[-1]).strftime("%Y-%m-%d"))

    ok = updated > 0 and not geo_blocked
    err_summary: Optional[str] = None
    if geo_blocked:
        err_summary = "geo_blocked_or_forbidden"
    elif updated == 0 and errors:
        first_k = next(iter(errors))
        err_summary = f"{first_k}:{errors[first_k]}"
    elif errors:
        err_summary = f"partial_errors:{len(errors)}"

    return {
        "ok": ok,
        "symbols_updated": updated,
        "symbols_attempted": len(symbols),
        "symbols_failed": len(errors),
        "skipped_unclosed_only": skipped_unclosed,
        "geo_blocked": geo_blocked,
        "last_bar_date": max(last_dates) if last_dates else None,
        "error": err_summary,
        "symbol_errors": errors,
        "as_of_utc": as_of_utc,
        "output_dir": rel_dir,
        "dry_run": dry_run,
    }


def _refresh_etf_live_mt5(
    root: Path,
    *,
    symbols: Sequence[str],
    now_utc: datetime,
    dry_run: bool,
    etf_downloader: Optional[Callable[[str], Any]],
    retries: int,
    sleep_fn: Callable[[float], None],
) -> Dict[str, Any]:
    out_dir = root / "data" / "etf_live"
    base_dir = root / "data" / "etf"
    as_of_utc = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    dl = etf_downloader if etf_downloader is not None else _default_yfinance_downloader

    updated = 0
    errors: Dict[str, str] = {}
    last_dates: List[str] = []
    n_tries = max(1, int(retries) + 1)

    for raw_sym in symbols:
        sym = str(raw_sym).strip().upper()
        if not sym:
            continue
        fresh_df = _build_clean_d1_frame([])
        last_err: Optional[str] = None
        for attempt in range(n_tries):
            if attempt > 0:
                sleep_fn(min(3.0, 0.5 * attempt))
            try:
                raw_df = dl(sym)
                fresh_df = normalize_etf_closed_d1(raw_df, now_utc=now_utc)
                if len(fresh_df) > 0:
                    last_err = None
                    break
                last_err = "no_closed_bars_available"
            except ImportError as exc:
                last_err = f"yfinance_unavailable:{exc}"
                break
            except Exception as exc:
                last_err = f"{type(exc).__name__}:{str(exc)[:120]}"

        csv_path = out_dir / f"{sym}_D1.csv"
        pq_path = out_dir / f"{sym}_D1.parquet"
        existing = _safe_read_existing_csv(csv_path)
        if existing is None:
            existing = _safe_read_existing_parquet(pq_path)
        if existing is None:
            # Read-only seed from historical archive (NEVER written back to data/etf/)
            existing = _safe_read_existing_csv(base_dir / f"{sym}_D1.csv")

        if len(fresh_df) == 0:
            errors[sym] = last_err or "no_closed_bars_available"
            continue

        merged = _merge_d1_frames(existing, fresh_df, now_utc=now_utc, dividend_splice=True)
        if len(merged) == 0:
            errors[sym] = "empty_after_closed_bar_filter"
            continue

        if not dry_run:
            _atomic_write_etf_csv(root, csv_path, merged)
            _atomic_write_parquet(root, pq_path, merged)
        updated += 1
        last_dates.append(pd.Timestamp(merged.index[-1]).strftime("%Y-%m-%d"))

    ok = updated > 0
    err_summary: Optional[str] = None
    if updated == 0 and errors:
        first_k = next(iter(errors))
        err_summary = f"{first_k}:{errors[first_k]}"
    elif errors:
        err_summary = f"partial_errors:{len(errors)}"

    return {
        "ok": ok,
        "symbols_updated": updated,
        "symbols_attempted": len(symbols),
        "symbols_failed": len(errors),
        "catalog_size": len(ALL_MT5_ETF_SYMBOLS),
        "last_bar_date": max(last_dates) if last_dates else None,
        "error": err_summary,
        "symbol_errors": errors,
        "as_of_utc": as_of_utc,
        "output_dir": "data/etf_live",
        "formats": ["csv", "parquet"],
        "dry_run": dry_run,
    }


# ---------------------------------------------------------------------------
# Unified Orchestrator Entrypoint
# ---------------------------------------------------------------------------
def refresh_all_venues(
    root: Path,
    *,
    now_utc: Optional[str] = None,
    now_ts: Optional[float] = None,
    dry_run: bool = False,
    venues: Optional[Sequence[str]] = None,
    crypto_symbols: Sequence[str] = DEFAULT_CRYPTO_SYMBOLS,
    etf_symbols: Optional[Sequence[str]] = None,
    limit: int = DEFAULT_LIMIT,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    retries: int = DEFAULT_RETRIES,
    http_get_json: Optional[Callable[[str], Any]] = None,
    etf_downloader: Optional[Callable[[str], Any]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Refresh all public multi-venue closed daily bars into isolated live directories."""
    root_p = Path(root).resolve()
    now_dt, now_ms = _parse_now_utc(now_utc=now_utc, now_ts=now_ts)
    as_of_utc = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    cutoff_closed_date = (now_dt.date() - timedelta(days=1)).isoformat()

    selected_venues = tuple(
        ALL_VENUE_KEYS if venues is None else [str(v).strip().lower() for v in venues if str(v).strip()]
    )
    unknown = [v for v in selected_venues if v not in ALL_VENUE_KEYS]
    if unknown:
        raise ValueError(f"Unknown venue key(s): {unknown}; valid={list(ALL_VENUE_KEYS)}")

    http_fn: Callable[[str], Any] = (
        http_get_json
        if http_get_json is not None
        else (lambda u: fetch_json_with_retry(u, timeout_s=timeout_s, retries=retries, sleep_fn=sleep_fn))
    )
    etf_list = tuple(ALL_MT5_ETF_SYMBOLS if etf_symbols is None else etf_symbols)

    venue_specs: Dict[str, Tuple[str, Callable[[str, int], str], Callable[[Any, int], pd.DataFrame], bool]] = {
        "binance_perp_d1": (
            "data/live_multi_venue/binance/perp_d1",
            lambda sym, lim: f"https://fapi.binance.com/fapi/v1/klines?symbol={sym}USDT&interval=1d&limit={lim}",
            lambda raw, nms: parse_binance_klines_closed_d1(raw, now_ms=nms),
            False,
        ),
        "binance_spot_d1": (
            "data/live_multi_venue/binance/spot_d1",
            lambda sym, lim: f"https://api.binance.com/api/v3/klines?symbol={sym}USDT&interval=1d&limit={lim}",
            lambda raw, nms: parse_binance_klines_closed_d1(raw, now_ms=nms),
            False,
        ),
        "binance_funding": (
            "data/live_multi_venue/binance/funding",
            lambda sym, lim: f"https://fapi.binance.com/fapi/v1/fundingRate?symbol={sym}USDT&limit={lim}",
            lambda raw, nms: parse_binance_funding_closed(raw, now_ms=nms),
            True,
        ),
        "okx_perp_d1": (
            "data/live_multi_venue/okx/perp_d1",
            lambda sym, lim: f"https://www.okx.com/api/v5/market/candles?instId={sym}-USDT-SWAP&bar=1Dutc&limit={lim}",
            lambda raw, nms: parse_okx_klines_closed_d1(raw, now_ms=nms),
            False,
        ),
        "bybit_perp_d1": (
            "data/live_multi_venue/bybit/perp_d1",
            lambda sym, lim: f"https://api.bybit.com/v5/market/kline?category=linear&symbol={sym}USDT&interval=D&limit={lim}",
            lambda raw, nms: parse_bybit_klines_closed_d1(raw, now_ms=nms),
            False,
        ),
    }

    results: Dict[str, Dict[str, Any]] = {}
    for vkey in selected_venues:
        if vkey == "etf_live_mt5":
            results[vkey] = _refresh_etf_live_mt5(
                root_p,
                symbols=etf_list,
                now_utc=now_dt,
                dry_run=bool(dry_run),
                etf_downloader=etf_downloader,
                retries=retries,
                sleep_fn=sleep_fn,
            )
        else:
            rel_dir, url_fn, parse_fn, is_fund = venue_specs[vkey]
            results[vkey] = _refresh_crypto_venue(
                root_p,
                venue_key=vkey,
                rel_dir=rel_dir,
                symbols=crypto_symbols,
                url_builder=url_fn,
                parser_fn=parse_fn,
                is_funding=is_fund,
                limit=limit,
                now_utc=now_dt,
                now_ms=now_ms,
                dry_run=bool(dry_run),
                http_get=http_fn,
            )

    status_doc: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "api_keys_used": API_KEYS_USED,
        "as_of_utc": as_of_utc,
        "cutoff_closed_bar_date": cutoff_closed_date,
        "dry_run": bool(dry_run),
        "wrote_files": False,
        "all_ok": all(bool(v.get("ok")) for v in results.values()) if results else False,
        "any_ok": any(bool(v.get("ok")) for v in results.values()),
        "total_symbols_updated": sum(int(v.get("symbols_updated") or 0) for v in results.values()),
        "venues": results,
    }

    status_path = root_p / "data" / "live_multi_venue" / "refresh_status.json"
    if not dry_run:
        status_doc["wrote_files"] = True
        _atomic_write_text(root_p, status_path, dumps_strict_json(status_doc, indent=2) + "\n", keep_bak=True)

    return status_doc


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="APEX Wave 21 Public Multi-Venue Closed-Bar Feed Refresher (Read-Only, Zero API Keys)"
    )
    parser.add_argument("--root", type=str, default=".", help="APEX repository root")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and validate closed bars without writing files")
    parser.add_argument("--now-utc", type=str, default=None, help="Override UTC timestamp (ISO-8601) for deterministic runs")
    parser.add_argument(
        "--venues",
        type=str,
        default=None,
        help=f"Comma-separated venue subset from: {','.join(ALL_VENUE_KEYS)}",
    )
    parser.add_argument(
        "--symbols",
        type=str,
        default=None,
        help="Optional comma-separated crypto base symbols (e.g. BTC,ETH,SOL)",
    )
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="Bars/rows per symbol per public REST request")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, help="HTTP timeout in seconds")
    parser.add_argument("--retries", type=int, default=DEFAULT_RETRIES, help="Retry count on transient errors")
    args = parser.parse_args(argv)

    venue_list = [v.strip() for v in args.venues.split(",") if v.strip()] if args.venues else None
    sym_list = tuple(s.strip().upper() for s in args.symbols.split(",") if s.strip()) if args.symbols else DEFAULT_CRYPTO_SYMBOLS

    out = refresh_all_venues(
        Path(args.root),
        now_utc=args.now_utc,
        dry_run=bool(args.dry_run),
        venues=venue_list,
        crypto_symbols=sym_list,
        limit=int(args.limit),
        timeout_s=float(args.timeout),
        retries=int(args.retries),
    )
    print(dumps_strict_json({
        "schema_version": out["schema_version"],
        "execution_mode": out["execution_mode"],
        "live_order_capable": out["live_order_capable"],
        "api_keys_used": out["api_keys_used"],
        "as_of_utc": out["as_of_utc"],
        "cutoff_closed_bar_date": out["cutoff_closed_bar_date"],
        "dry_run": out["dry_run"],
        "wrote_files": out["wrote_files"],
        "all_ok": out["all_ok"],
        "total_symbols_updated": out["total_symbols_updated"],
        "venues": {
            k: {
                "ok": v["ok"],
                "symbols_updated": v["symbols_updated"],
                "last_bar_date": v["last_bar_date"],
                "error": v["error"],
                "as_of_utc": v["as_of_utc"],
            }
            for k, v in out["venues"].items()
        },
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
