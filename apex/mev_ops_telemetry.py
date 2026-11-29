"""Tokyo VPS 24h Dry-Run Soak & Monday Live MEV Ops Telemetry Verifier.

Pure Lane A offline telemetry verifier (paper / shadow only):
- ZERO imports from ``apex.live`` or wallet/signing libraries.
- ZERO network calls.
- ZERO reading of ``.env``, private key, or secret files.
- Exact ``decimal.Decimal`` arithmetic inside an isolated 60-digit context
  (trapping ``InvalidOperation``, ``DivisionByZero``, and ``Overflow``).
- Fail closed on missing, corrupt, truncated, stale, or non-finite (``NaN``/``Inf``)
  telemetry.
- Strict redaction (``redact_telemetry_str``) on every string emitted: scrubs embedded
  RPC URLs to ``scheme://host/***``, ``0x`` 64-hex secrets/tx-hashes, ``0x`` 40-hex
  addresses, Bearer/API tokens, PEM blocks, and Windows/POSIX host paths.

Acceptance Gates (Sunday 24h Tokyo Dry-Run Go/No-Go)
----------------------------------------------------
1. ``n_plus_1_latency``: scan latency ``p50 < 400ms`` and ``p95 < 850ms``
   (``PASS`` / ``WARN`` / ``FAIL``).
2. ``rpc_reliability``: scan success rate ``>= 99.0%``; flags home-PC ``>= 50%``
   dropout runs clearly as ``BLOCKED`` (``HOME_PC_RPC_DROPOUT``).
3. ``pool_woofi_coverage``: ``100%`` of configured DEX & WOOFi pools healthy
   (``0`` skipped/rejected).
4. ``lending_book_indexing``: Morpho ``12/12`` markets with ``coverage == 1.0000``
   and ``sharesReconciled == True``; HyperLend active borrowers tracked
   (``< 500`` flagged as ``SHALLOW_BACKFILL``, ``>= 1,500`` as ``FULL_HISTORY``).
5. ``breaker_gas_runway``: valid ``breaker_state.json`` (not ``CORRUPT``), no active
   cooldown or ``HALT`` file, rolling 1h revert gas ``< $5.00``, daily gas within
   cap, operator balance ``>= 0.15 HYPE`` floor (warns ``< 0.50 HYPE``), and intact
   ``launch_lock.json`` (``expectedBytecodeSha256`` + ``>= 15`` locked files matching
   ``lockedFileCount == len(files)``).
6. ``soak_duration_visibility``: soak uptime ``>= 24h`` and non-zero simulated
   capture or clean dry-run observation.

Verdict Truth Table
-------------------
- ``BLOCKED``: any hard blocker in pre-checks or Gates 1-6.
- ``SOAK_IN_PROGRESS``: zero hard blockers, soak uptime ``< 24h``.
- ``GO_LIVE_READY``: zero hard blockers, soak uptime ``>= 24h`` with visibility.

Usage
-----
    python -m apex.mev_ops_telemetry --offline-sample --out state/mev_ops_telemetry.json
    python -m apex.mev_ops_telemetry --mev-dir state/paper/mev_bot --out state/mev_ops_telemetry.json
"""
from __future__ import annotations

import argparse
import hmac
import json
import math
import os
import re
import tempfile
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import (
    ROUND_HALF_UP,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# --------------------------------------------------------------------------- module boundaries

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
SCHEMA = "apex.mev_ops_telemetry.v1"

EXPECTED_BYTECODE_SHA256 = "776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642"
MIN_LOCKED_FILE_COUNT = 15
EXPECTED_LOCKED_FILE_COUNT = MIN_LOCKED_FILE_COUNT
EXPECTED_MORPHO_MARKET_COUNT = 12

VERDICT_GO_LIVE_READY = "GO_LIVE_READY"
VERDICT_SOAK_IN_PROGRESS = "SOAK_IN_PROGRESS"
VERDICT_BLOCKED = "BLOCKED"

GATE_PASS = "PASS"
GATE_WARN = "WARN"
GATE_FAIL = "FAIL"

__all__ = [
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "EXECUTION_MODE",
    "SCHEMA",
    "EXPECTED_BYTECODE_SHA256",
    "MIN_LOCKED_FILE_COUNT",
    "EXPECTED_LOCKED_FILE_COUNT",
    "EXPECTED_MORPHO_MARKET_COUNT",
    "VERDICT_GO_LIVE_READY",
    "VERDICT_SOAK_IN_PROGRESS",
    "VERDICT_BLOCKED",
    "GATE_PASS",
    "GATE_WARN",
    "GATE_FAIL",
    "TelemetryError",
    "NonFiniteTelemetryError",
    "TelemetryGateConfig",
    "redact_telemetry_str",
    "sanitize_telemetry_obj",
    "compute_decimal_percentile",
    "load_mev_telemetry_dir",
    "evaluate_mev_ops_telemetry",
    "verify_mev_dir",
    "verify_telemetry_report",
    "build_offline_sample_inputs",
    "build_synthetic_run5_inputs",
    "main",
]

# --------------------------------------------------------------------------- decimal & limits

_CTX = Context(prec=60, traps=[InvalidOperation, DivisionByZero, Overflow])
_ZERO = Decimal(0)
_ONE = Decimal(1)
_HUNDRED = Decimal(100)
_WEI_PER_HYPE = Decimal("1000000000000000000")
_SECONDS_PER_HOUR = Decimal(3600)
_Q4 = Decimal("0.0001")
_Q2 = Decimal("0.01")
_Q6 = Decimal("0.000001")

_MAX_JSON_BYTES = 4 * 1024 * 1024
_MAX_JSONL_BYTES = 32 * 1024 * 1024
_MAX_HALT_BYTES = 4096

_ALLOWED_ARTIFACT_NAMES = frozenset({
    "keeper_status.json",
    "breaker_state.json",
    "ws_events.jsonl",
    "launch_lock.json",
    "HALT",
})

_DECIMAL_TEXT_RE = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")

# --------------------------------------------------------------------------- redaction patterns

_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_URL_RE = re.compile(r"(?:https?|wss?)://[^\s'\"`<>()\[\]{}]+", re.IGNORECASE)
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_API_TOKEN_RE = re.compile(
    r"\b(?:sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{16})\b"
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|auth[_-]?token|token|secret|password|passwd|private[_-]?key)\s*([:=])\s*([^\s&;,'\"`<>()\[\]{}]+)"
)
_HEX64_RE = re.compile(r"(?<![0-9a-fA-F])0x[0-9a-fA-F]{64}(?![0-9a-fA-F])")
_HEX40_RE = re.compile(r"(?<![0-9a-fA-F])0x([0-9a-fA-F]{4})[0-9a-fA-F]{32}([0-9a-fA-F]{4})(?![0-9a-fA-F])")
_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s'\"`<>|]+")
_UNC_PATH_RE = re.compile(r"\\\\[A-Za-z0-9._-]+\\[^\s'\"`<>|]+")
_POSIX_HOME_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.:/-])/(?:home|Users|root|var|etc|opt|srv|tmp|mnt|private)/[^\s'\"`<>|]+"
)
_TILDE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.:/-])~/[^\s'\"`<>|]+")

_TRAILING_URL_PUNCT = ".,;:!?"


class TelemetryError(ValueError):
    """Raised when telemetry input is structurally invalid."""


class NonFiniteTelemetryError(TelemetryError):
    """Raised when NaN or +/-Infinity appears in telemetry input."""


# --------------------------------------------------------------------------- config


@dataclass(frozen=True, slots=True)
class TelemetryGateConfig:
    """Acceptance thresholds for the Sunday 24h Tokyo dry-run Go/No-Go verifier."""

    # Clock & staleness hygiene
    max_status_age_s: Decimal = Decimal("300")
    max_future_skew_s: Decimal = Decimal("30")

    # Gate 1: N+1 Latency (ms)
    latency_p50_pass_ms: Decimal = Decimal("400")
    latency_p95_pass_ms: Decimal = Decimal("850")
    latency_p50_warn_ms: Decimal = Decimal("320")
    latency_p95_warn_ms: Decimal = Decimal("680")

    # Gate 2: RPC Reliability (ratios in [0, 1])
    rpc_success_rate_min: Decimal = Decimal("0.99")
    rpc_success_rate_warn: Decimal = Decimal("0.995")
    rpc_home_pc_dropout_fail_rate: Decimal = Decimal("0.50")
    ws_reconnects_warn_max: int = 10

    # Gate 4: Lending Book Indexing
    expected_morpho_markets: int = EXPECTED_MORPHO_MARKET_COUNT
    morpho_required_coverage: Decimal = Decimal("1.0000")
    hyperlend_shallow_borrowers: int = 500
    hyperlend_full_borrowers: int = 1500

    # Gate 5: Breaker & Gas Runway
    max_consecutive_reverts: int = 3
    rolling_1h_revert_gas_halt_usd: Decimal = Decimal("5.00")
    rolling_1h_revert_gas_warn_usd: Decimal = Decimal("3.75")
    max_daily_gas_hype: Decimal = Decimal("0.50")
    daily_gas_warn_ratio: Decimal = Decimal("0.80")
    operator_balance_floor_hype: Decimal = Decimal("0.15")
    operator_balance_warn_hype: Decimal = Decimal("0.50")
    expected_bytecode_sha256: str = EXPECTED_BYTECODE_SHA256
    min_locked_file_count: int = MIN_LOCKED_FILE_COUNT
    expected_locked_file_count: int | None = None

    # Gate 6: Soak Duration & Visibility
    soak_min_hours: Decimal = Decimal("24")


# --------------------------------------------------------------------------- redaction helpers


def _scrub_url_match(match: re.Match[str]) -> str:
    raw = match.group(0)
    tail = ""
    while raw and raw[-1] in _TRAILING_URL_PUNCT:
        tail = raw[-1] + tail
        raw = raw[:-1]
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return f"[REDACTED_URL]{tail}"
    scheme = (parsed.scheme or "").lower()
    host = parsed.hostname or ""
    if not scheme or not host:
        return f"[REDACTED_URL]{tail}"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{scheme}://{host}/***{tail}"


def redact_telemetry_str(value: str) -> str:
    """Scrub RPC credentials/paths, 0x 64-hex secrets, 0x addresses, tokens & host paths."""
    if not isinstance(value, str):
        raise TypeError(f"redact_telemetry_str expects str, got {type(value).__name__}")
    out = _PEM_RE.sub("[REDACTED_PEM]", value)
    out = _URL_RE.sub(_scrub_url_match, out)
    out = _BEARER_RE.sub("Bearer [REDACTED]", out)
    out = _API_TOKEN_RE.sub("[REDACTED_TOKEN]", out)
    out = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", out)
    out = _HEX64_RE.sub("0x[REDACTED_HEX64]", out)
    out = _HEX40_RE.sub(lambda m: f"0x{m.group(1)}...{m.group(2)}", out)
    out = _WIN_PATH_RE.sub("<HOST_PATH>", out)
    out = _UNC_PATH_RE.sub("<HOST_PATH>", out)
    out = _POSIX_HOME_PATH_RE.sub("<HOST_PATH>", out)
    out = _TILDE_PATH_RE.sub("<HOST_PATH>", out)
    return out


def sanitize_telemetry_obj(obj: Any) -> Any:
    """Recursively redact every string and normalize Decimals in a telemetry payload."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise NonFiniteTelemetryError(f"Non-finite float encountered during sanitization: {obj!r}")
        return str(_to_decimal(obj, "sanitized_float"))
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise NonFiniteTelemetryError(f"Non-finite Decimal encountered during sanitization: {obj!r}")
        return _fmt_decimal(obj)
    if isinstance(obj, str):
        return redact_telemetry_str(obj)
    if isinstance(obj, Mapping):
        clean: dict[str, Any] = {}
        for k, v in obj.items():
            key_str = redact_telemetry_str(str(k))
            clean[key_str] = sanitize_telemetry_obj(v)
        return clean
    if isinstance(obj, (list, tuple)):
        return [sanitize_telemetry_obj(x) for x in obj]
    return redact_telemetry_str(str(obj))


# --------------------------------------------------------------------------- strict parsing & decimal math


def _reject_json_constant(token: str) -> Any:
    raise NonFiniteTelemetryError(f"Non-finite JSON constant rejected: {token!r}")


def _strict_json_loads(raw_text: str, source_name: str) -> Any:
    try:
        data = json.loads(raw_text, parse_constant=_reject_json_constant)
    except NonFiniteTelemetryError:
        raise
    except Exception as exc:
        raise TelemetryError(f"Corrupt JSON in {source_name}: {exc}") from exc
    _assert_no_nonfinite(data, source_name)
    return data


def _assert_no_nonfinite(obj: Any, path: str = "root") -> None:
    """Walk an arbitrary Python structure and fail closed on NaN/Inf floats, Decimals, or strings."""
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise NonFiniteTelemetryError(f"Non-finite float at {path}: {obj!r}")
        return
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise NonFiniteTelemetryError(f"Non-finite Decimal at {path}: {obj!r}")
        return
    if isinstance(obj, str):
        low = obj.strip().lower()
        if low in {"nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"}:
            raise NonFiniteTelemetryError(f"Non-finite string literal at {path}: {obj!r}")
        return
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            _assert_no_nonfinite(v, f"{path}.{k}")
        return
    if isinstance(obj, (list, tuple)):
        for i, item in enumerate(obj):
            _assert_no_nonfinite(item, f"{path}[{i}]")


def _to_decimal(val: Any, field_name: str) -> Decimal:
    if isinstance(val, bool) or val is None:
        raise TelemetryError(f"{field_name} must be numeric, got {type(val).__name__}")
    if isinstance(val, Decimal):
        if not val.is_finite():
            raise NonFiniteTelemetryError(f"{field_name} is non-finite: {val!r}")
        return val
    if isinstance(val, int):
        return Decimal(val)
    if isinstance(val, float):
        if not math.isfinite(val):
            raise NonFiniteTelemetryError(f"{field_name} is non-finite: {val!r}")
        return Decimal(str(val))
    if isinstance(val, str):
        s = val.strip()
        low = s.lower()
        if low in {"nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"}:
            raise NonFiniteTelemetryError(f"{field_name} is non-finite: {val!r}")
        if not _DECIMAL_TEXT_RE.match(s):
            raise TelemetryError(f"{field_name} is not a valid decimal string: {val!r}")
        try:
            d = Decimal(s)
        except InvalidOperation as exc:
            raise TelemetryError(f"{field_name} invalid decimal: {val!r}") from exc
        if not d.is_finite():
            raise NonFiniteTelemetryError(f"{field_name} is non-finite: {val!r}")
        return d
    raise TelemetryError(f"{field_name} unsupported numeric type: {type(val).__name__}")


def _to_nonneg_int(val: Any, field_name: str) -> int:
    if isinstance(val, bool) or val is None:
        raise TelemetryError(f"{field_name} must be a non-negative integer, got {type(val).__name__}")
    if isinstance(val, int):
        if val < 0:
            raise TelemetryError(f"{field_name} must be >= 0, got {val}")
        return val
    d = _to_decimal(val, field_name)
    if d < _ZERO or d != d.to_integral_value():
        raise TelemetryError(f"{field_name} must be a non-negative integer, got {val!r}")
    return int(d)


def _fmt_decimal(d: Decimal, places: Decimal | None = None) -> str:
    with localcontext(_CTX):
        if places is not None:
            q = d.quantize(places, rounding=ROUND_HALF_UP)
            return format(q, "f")
        s = format(d.normalize(), "f")
        if s == "-0":
            return "0"
        return s


def _parse_utc_timestamp(val: Any, field_name: str) -> datetime:
    """Parse an ISO-8601 UTC string or epoch ms/seconds into timezone-aware UTC datetime."""
    if isinstance(val, datetime):
        if val.tzinfo is None:
            return val.replace(tzinfo=timezone.utc)
        return val.astimezone(timezone.utc)
    if isinstance(val, bool) or val is None:
        raise TelemetryError(f"{field_name} timestamp is missing or invalid")
    if isinstance(val, (int, float, Decimal)):
        d = _to_decimal(val, field_name)
        if d < _ZERO:
            raise TelemetryError(f"{field_name} epoch timestamp cannot be negative")
        # Treat values >= 1e11 as epoch milliseconds, otherwise epoch seconds
        with localcontext(_CTX):
            sec = d / Decimal(1000) if d >= Decimal("100000000000") else d
        return datetime.fromtimestamp(float(sec), tz=timezone.utc)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            raise TelemetryError(f"{field_name} timestamp is empty")
        if s.endswith("Z") or s.endswith("z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError as exc:
            raise TelemetryError(f"{field_name} invalid ISO-8601 timestamp: {val!r}") from exc
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    raise TelemetryError(f"{field_name} unsupported timestamp type: {type(val).__name__}")


def _delta_seconds_decimal(later: datetime, earlier: datetime) -> Decimal:
    delta = later - earlier
    with localcontext(_CTX):
        return Decimal(delta.days * 86_400 + delta.seconds) + (
            Decimal(delta.microseconds) / Decimal(1_000_000)
        )


def compute_decimal_percentile(samples: Sequence[Decimal], pct: Decimal) -> Decimal:
    """Compute exact linear-interpolated percentile in ``Decimal`` for ``pct`` in ``[0, 100]``."""
    if not samples:
        raise TelemetryError("Cannot compute percentile of empty sample list")
    with localcontext(_CTX):
        p = _to_decimal(pct, "percentile")
        if p < _ZERO or p > _HUNDRED:
            raise TelemetryError(f"Percentile must be in [0, 100], got {p}")
        ordered = sorted(samples)
        n = len(ordered)
        if n == 1:
            return ordered[0]
        rank = (p / _HUNDRED) * Decimal(n - 1)
        lo = int(rank)
        hi = min(lo + 1, n - 1)
        frac = rank - Decimal(lo)
        return ordered[lo] + (ordered[hi] - ordered[lo]) * frac


# --------------------------------------------------------------------------- directory ingestion


def _read_regular_file(path: Path, max_bytes: int) -> tuple[str | None, str]:
    """Read a strictly allowlisted regular file without following symlinks."""
    if not path.exists() and not path.is_symlink():
        return None, "MISSING"
    if path.is_symlink():
        return None, "SYMLINK_REJECTED"
    if not path.is_file():
        return None, "CORRUPT"
    try:
        size = path.stat().st_size
    except OSError:
        return None, "CORRUPT"
    if size > max_bytes:
        return None, "OVERSIZED"
    try:
        return path.read_text(encoding="utf-8"), "OK"
    except (OSError, UnicodeDecodeError):
        return None, "CORRUPT"


def load_mev_telemetry_dir(
    mev_dir: Path | str,
    *,
    launch_lock_path: Path | str | None = None,
) -> dict[str, Any]:
    """Read ONLY the allowlisted MEV keeper telemetry artifacts from ``mev_dir``.

    Never reads ``.env``, private keys, or files outside the explicit artifact allowlist.
    """
    base = Path(mev_dir)
    bundle: dict[str, Any] = {
        "source": "directory",
        "artifact_states": {},
        "keeper_status": None,
        "breaker_state": None,
        "ws_events": [],
        "ws_events_corrupt_lines": 0,
        "launch_lock": None,
        "halt_present": False,
        "halt_reason": None,
        "non_finite_errors": [],
    }

    if not base.exists() or not base.is_dir():
        for name in ("keeper_status.json", "breaker_state.json", "ws_events.jsonl", "launch_lock.json"):
            bundle["artifact_states"][name] = "MISSING"
        bundle["artifact_states"]["HALT"] = "ABSENT"
        return bundle

    # 1. keeper_status.json
    ks_raw, ks_state = _read_regular_file(base / "keeper_status.json", _MAX_JSON_BYTES)
    if ks_state != "OK" or ks_raw is None:
        bundle["artifact_states"]["keeper_status.json"] = ks_state
    else:
        try:
            ks_obj = _strict_json_loads(ks_raw, "keeper_status.json")
            if not isinstance(ks_obj, dict):
                bundle["artifact_states"]["keeper_status.json"] = "CORRUPT"
            else:
                bundle["keeper_status"] = ks_obj
                bundle["artifact_states"]["keeper_status.json"] = "OK"
        except NonFiniteTelemetryError as exc:
            bundle["artifact_states"]["keeper_status.json"] = "NON_FINITE"
            bundle["non_finite_errors"].append(redact_telemetry_str(str(exc)))
        except TelemetryError:
            bundle["artifact_states"]["keeper_status.json"] = "CORRUPT"

    # 2. breaker_state.json
    bs_raw, bs_state = _read_regular_file(base / "breaker_state.json", _MAX_JSON_BYTES)
    if bs_state != "OK" or bs_raw is None:
        bundle["artifact_states"]["breaker_state.json"] = bs_state
    else:
        try:
            bs_obj = _strict_json_loads(bs_raw, "breaker_state.json")
            if not isinstance(bs_obj, dict):
                bundle["artifact_states"]["breaker_state.json"] = "CORRUPT"
            else:
                bundle["breaker_state"] = bs_obj
                bundle["artifact_states"]["breaker_state.json"] = "OK"
        except NonFiniteTelemetryError as exc:
            bundle["artifact_states"]["breaker_state.json"] = "NON_FINITE"
            bundle["non_finite_errors"].append(redact_telemetry_str(str(exc)))
        except TelemetryError:
            bundle["artifact_states"]["breaker_state.json"] = "CORRUPT"

    # 3. ws_events.jsonl
    ws_raw, ws_state = _read_regular_file(base / "ws_events.jsonl", _MAX_JSONL_BYTES)
    if ws_state != "OK" or ws_raw is None:
        bundle["artifact_states"]["ws_events.jsonl"] = ws_state
    else:
        events: list[dict[str, Any]] = []
        corrupt_lines = 0
        has_nonfinite = False
        for idx, line in enumerate(ws_raw.splitlines(), 1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                ev = _strict_json_loads(stripped, f"ws_events.jsonl:{idx}")
                if isinstance(ev, dict):
                    events.append(ev)
                else:
                    corrupt_lines += 1
            except NonFiniteTelemetryError as exc:
                has_nonfinite = True
                bundle["non_finite_errors"].append(redact_telemetry_str(str(exc)))
            except TelemetryError:
                corrupt_lines += 1
        bundle["ws_events"] = events
        bundle["ws_events_corrupt_lines"] = corrupt_lines
        if has_nonfinite:
            bundle["artifact_states"]["ws_events.jsonl"] = "NON_FINITE"
        elif corrupt_lines > 0:
            bundle["artifact_states"]["ws_events.jsonl"] = "CORRUPT_LINES"
        else:
            bundle["artifact_states"]["ws_events.jsonl"] = "OK"

    # 4. launch_lock.json
    ll_target = Path(launch_lock_path) if launch_lock_path is not None else (base / "launch_lock.json")
    if ll_target.name != "launch_lock.json":
        bundle["artifact_states"]["launch_lock.json"] = "INVALID_FILENAME"
    else:
        ll_raw, ll_state = _read_regular_file(ll_target, _MAX_JSON_BYTES)
        if ll_state != "OK" or ll_raw is None:
            bundle["artifact_states"]["launch_lock.json"] = ll_state
        else:
            try:
                ll_obj = _strict_json_loads(ll_raw, "launch_lock.json")
                if not isinstance(ll_obj, dict):
                    bundle["artifact_states"]["launch_lock.json"] = "CORRUPT"
                else:
                    bundle["launch_lock"] = ll_obj
                    bundle["artifact_states"]["launch_lock.json"] = "OK"
            except NonFiniteTelemetryError as exc:
                bundle["artifact_states"]["launch_lock.json"] = "NON_FINITE"
                bundle["non_finite_errors"].append(redact_telemetry_str(str(exc)))
            except TelemetryError:
                bundle["artifact_states"]["launch_lock.json"] = "CORRUPT"

    # 5. HALT kill-switch file
    halt_path = base / "HALT"
    if halt_path.exists() or halt_path.is_symlink():
        bundle["halt_present"] = True
        bundle["artifact_states"]["HALT"] = "PRESENT"
        if halt_path.is_symlink():
            bundle["halt_reason"] = "HALT symlink present"
        else:
            try:
                snippet = halt_path.read_bytes()[:_MAX_HALT_BYTES].decode("utf-8", errors="replace").strip()
                first_line = snippet.splitlines()[0] if snippet else "HALT file present"
                bundle["halt_reason"] = redact_telemetry_str(first_line)[:200]
            except OSError:
                bundle["halt_reason"] = "HALT file present (unreadable)"
    else:
        bundle["artifact_states"]["HALT"] = "ABSENT"

    return bundle


# --------------------------------------------------------------------------- gate evaluators


def _is_failed_event(ev: Mapping[str, Any]) -> bool:
    if ev.get("rpcOk") is False or ev.get("ok") is False or ev.get("success") is False:
        return True
    if ev.get("rpcError") or ev.get("error"):
        return True
    status = str(ev.get("status") or "").upper()
    if status in {"RPC_ERROR", "SCAN_ERROR", "FAILED", "TIMEOUT", "HTTP_ERROR", "RATE_LIMITED"}:
        return True
    ev_type = str(ev.get("event") or ev.get("type") or "").lower()
    if ev_type in {"rpc_error", "scan_error", "rpc_timeout", "rpc_failure"}:
        return True
    return False


def _is_ws_reconnect_event(ev: Mapping[str, Any]) -> bool:
    if ev.get("wsReconnect") is True or ev.get("ws_reconnect") is True:
        return True
    ev_type = str(ev.get("event") or ev.get("type") or "").lower()
    return ev_type in {"ws_reconnect", "reconnect", "ws_close_reconnect"}


def _extract_event_reason(ev: Mapping[str, Any]) -> str | None:
    for key in ("revertReason", "skipReason", "reason", "rpcError", "error"):
        val = ev.get(key)
        if isinstance(val, str) and val.strip():
            return redact_telemetry_str(val.strip())[:120]
    ex = ev.get("executionResult")
    if isinstance(ex, Mapping):
        st = ex.get("status") or ex.get("reason")
        if isinstance(st, str) and st.strip():
            return redact_telemetry_str(st.strip())[:120]
    for opp_key in ("arbOpportunity", "liquidationOpportunity", "morphoOpportunity"):
        opp = ev.get(opp_key)
        if isinstance(opp, Mapping):
            st = opp.get("status")
            if isinstance(st, str) and st.strip() and st.upper() not in {"SIMULATED", "EXECUTABLE", "OK"}:
                return redact_telemetry_str(st.strip())[:120]
    brk = ev.get("breaker")
    if isinstance(brk, str) and brk.strip() and brk.strip().upper() != "OK":
        return redact_telemetry_str(brk.strip())[:120]
    return None


def _evaluate_gate1_latency(
    keeper_status: Mapping[str, Any] | None,
    ws_events: Sequence[Mapping[str, Any]],
    cfg: TelemetryGateConfig,
) -> tuple[dict[str, Any], list[str], list[str]]:
    blockers: list[str] = []
    warnings: list[str] = []
    latencies: list[Decimal] = []

    for idx, ev in enumerate(ws_events):
        if _is_ws_reconnect_event(ev) and "latencyMs" not in ev and "latency_ms" not in ev:
            continue
        raw_lat = ev.get("latencyMs", ev.get("latency_ms"))
        if raw_lat is not None:
            d = _to_decimal(raw_lat, f"ws_events[{idx}].latencyMs")
            if d < _ZERO:
                raise TelemetryError(f"Negative latencyMs in ws_events[{idx}]: {d}")
            latencies.append(d)

    if not latencies and isinstance(keeper_status, Mapping):
        raw_list = keeper_status.get("latencySamplesMs", keeper_status.get("latency_samples_ms"))
        if isinstance(raw_list, Sequence) and not isinstance(raw_list, (str, bytes)):
            for idx, item in enumerate(raw_list):
                d = _to_decimal(item, f"keeper_status.latencySamplesMs[{idx}]")
                if d < _ZERO:
                    raise TelemetryError(f"Negative latency sample at index {idx}: {d}")
                latencies.append(d)
        elif keeper_status.get("latencyMs", keeper_status.get("latency_ms")) is not None:
            d = _to_decimal(
                keeper_status.get("latencyMs", keeper_status.get("latency_ms")),
                "keeper_status.latencyMs",
            )
            if d < _ZERO:
                raise TelemetryError(f"Negative keeper_status.latencyMs: {d}")
            latencies.append(d)

    if not latencies:
        blockers.append("NO_LATENCY_SAMPLES")
        return (
            {
                "gate": "n_plus_1_latency",
                "status": GATE_FAIL,
                "sample_count": 0,
                "p50_ms": None,
                "p95_ms": None,
                "p99_ms": None,
                "min_ms": None,
                "max_ms": None,
                "thresholds": {
                    "p50_pass_lt_ms": _fmt_decimal(cfg.latency_p50_pass_ms, _Q2),
                    "p95_pass_lt_ms": _fmt_decimal(cfg.latency_p95_pass_ms, _Q2),
                    "p50_warn_ge_ms": _fmt_decimal(cfg.latency_p50_warn_ms, _Q2),
                    "p95_warn_ge_ms": _fmt_decimal(cfg.latency_p95_warn_ms, _Q2),
                },
                "blockers": list(blockers),
                "warnings": list(warnings),
            },
            blockers,
            warnings,
        )

    p50 = compute_decimal_percentile(latencies, Decimal("50"))
    p95 = compute_decimal_percentile(latencies, Decimal("95"))
    p99 = compute_decimal_percentile(latencies, Decimal("99"))
    lo = min(latencies)
    hi = max(latencies)

    if p50 >= cfg.latency_p50_pass_ms:
        blockers.append(
            f"LATENCY_P50_EXCEEDED: p50={_fmt_decimal(p50, _Q2)}ms >= {_fmt_decimal(cfg.latency_p50_pass_ms, _Q2)}ms"
        )
    if p95 >= cfg.latency_p95_pass_ms:
        blockers.append(
            f"LATENCY_P95_EXCEEDED: p95={_fmt_decimal(p95, _Q2)}ms >= {_fmt_decimal(cfg.latency_p95_pass_ms, _Q2)}ms"
        )

    if not blockers:
        if p50 >= cfg.latency_p50_warn_ms or p95 >= cfg.latency_p95_warn_ms:
            warnings.append(
                f"LATENCY_NEAR_CEILING: p50={_fmt_decimal(p50, _Q2)}ms p95={_fmt_decimal(p95, _Q2)}ms"
            )

    status = GATE_FAIL if blockers else (GATE_WARN if warnings else GATE_PASS)
    return (
        {
            "gate": "n_plus_1_latency",
            "status": status,
            "sample_count": len(latencies),
            "p50_ms": _fmt_decimal(p50, _Q2),
            "p95_ms": _fmt_decimal(p95, _Q2),
            "p99_ms": _fmt_decimal(p99, _Q2),
            "min_ms": _fmt_decimal(lo, _Q2),
            "max_ms": _fmt_decimal(hi, _Q2),
            "thresholds": {
                "p50_pass_lt_ms": _fmt_decimal(cfg.latency_p50_pass_ms, _Q2),
                "p95_pass_lt_ms": _fmt_decimal(cfg.latency_p95_pass_ms, _Q2),
                "p50_warn_ge_ms": _fmt_decimal(cfg.latency_p50_warn_ms, _Q2),
                "p95_warn_ge_ms": _fmt_decimal(cfg.latency_p95_warn_ms, _Q2),
            },
            "blockers": list(blockers),
            "warnings": list(warnings),
        },
        blockers,
        warnings,
    )


def _evaluate_gate2_rpc_reliability(
    keeper_status: Mapping[str, Any] | None,
    ws_events: Sequence[Mapping[str, Any]],
    cfg: TelemetryGateConfig,
) -> tuple[dict[str, Any], list[str], list[str], int]:
    blockers: list[str] = []
    warnings: list[str] = []

    ws_reconnects = 0
    event_total_scans = 0
    event_failed_scans = 0
    reason_counts: Counter[str] = Counter()

    for ev in ws_events:
        if _is_ws_reconnect_event(ev):
            ws_reconnects += 1
            reason = _extract_event_reason(ev)
            if reason:
                reason_counts[reason] += 1
            if "latencyMs" not in ev and "latency_ms" not in ev and "blockNumber" not in ev:
                continue
        event_total_scans += 1
        if _is_failed_event(ev):
            event_failed_scans += 1
        reason = _extract_event_reason(ev)
        if reason:
            reason_counts[reason] += 1

    status_scans = 0
    status_failed = 0
    if isinstance(keeper_status, Mapping):
        if keeper_status.get("scans") is not None:
            status_scans = _to_nonneg_int(keeper_status["scans"], "keeper_status.scans")
        for fk in ("failedScans", "failed_scans", "rpcErrors", "rpc_errors", "scanErrors", "scan_errors"):
            if keeper_status.get(fk) is not None:
                status_failed = _to_nonneg_int(keeper_status[fk], f"keeper_status.{fk}")
                break
        if keeper_status.get("wsReconnects", keeper_status.get("ws_reconnects")) is not None:
            status_reconn = _to_nonneg_int(
                keeper_status.get("wsReconnects", keeper_status.get("ws_reconnects")),
                "keeper_status.wsReconnects",
            )
            ws_reconnects = max(ws_reconnects, status_reconn)

    if event_total_scans > 0:
        total_scans = max(event_total_scans, status_scans)
        # If status reports aggregate counts covering more scans than the recent ws_events window,
        # use the more conservative (higher) failure rate across event window and aggregate status.
        if status_scans > event_total_scans and status_failed > 0:
            if status_failed > status_scans:
                raise TelemetryError("keeper_status failedScans exceeds total scans")
            with localcontext(_CTX):
                ev_fail_rate = Decimal(event_failed_scans) / Decimal(event_total_scans)
                st_fail_rate = Decimal(status_failed) / Decimal(status_scans)
            if st_fail_rate >= ev_fail_rate:
                effective_total = status_scans
                effective_failed = status_failed
            else:
                effective_total = event_total_scans
                effective_failed = event_failed_scans
        else:
            effective_total = event_total_scans
            effective_failed = event_failed_scans
    else:
        total_scans = status_scans
        effective_total = status_scans
        effective_failed = status_failed
        if effective_failed > effective_total and effective_total > 0:
            raise TelemetryError("keeper_status failedScans exceeds total scans")

    if effective_total <= 0:
        blockers.append("NO_SCAN_SAMPLES")
        return (
            {
                "gate": "rpc_reliability",
                "status": GATE_FAIL,
                "total_scans": 0,
                "successful_scans": 0,
                "failed_scans": 0,
                "rpc_success_rate": None,
                "rpc_success_pct": None,
                "rpc_failure_rate": None,
                "rpc_failure_pct": None,
                "ws_reconnects": ws_reconnects,
                "home_pc_dropout_detected": False,
                "revert_skip_reasons": dict(sorted(reason_counts.items())),
                "thresholds": {
                    "min_success_rate": _fmt_decimal(cfg.rpc_success_rate_min, _Q4),
                    "warn_success_rate": _fmt_decimal(cfg.rpc_success_rate_warn, _Q4),
                },
                "blockers": list(blockers),
                "warnings": list(warnings),
            },
            blockers,
            warnings,
            0,
        )

    successful_scans = effective_total - effective_failed
    with localcontext(_CTX):
        success_rate = Decimal(successful_scans) / Decimal(effective_total)
        failure_rate = Decimal(effective_failed) / Decimal(effective_total)
        success_pct = success_rate * _HUNDRED
        failure_pct = failure_rate * _HUNDRED

    home_pc_dropout = failure_rate >= cfg.rpc_home_pc_dropout_fail_rate
    if home_pc_dropout:
        blockers.append(
            f"HOME_PC_RPC_DROPOUT: failure_rate={_fmt_decimal(failure_pct, _Q2)}% >= 50.00% (migrate to Tokyo VPS)"
        )
    if success_rate < cfg.rpc_success_rate_min:
        blockers.append(
            f"RPC_SUCCESS_RATE_BELOW_FLOOR: {_fmt_decimal(success_pct, _Q2)}% < {_fmt_decimal(cfg.rpc_success_rate_min * _HUNDRED, _Q2)}%"
        )
    elif success_rate < cfg.rpc_success_rate_warn:
        warnings.append(
            f"RPC_SUCCESS_RATE_NEAR_FLOOR: {_fmt_decimal(success_pct, _Q2)}% < {_fmt_decimal(cfg.rpc_success_rate_warn * _HUNDRED, _Q2)}%"
        )

    if ws_reconnects > cfg.ws_reconnects_warn_max:
        warnings.append(f"WS_RECONNECTS_ELEVATED: {ws_reconnects} reconnects > {cfg.ws_reconnects_warn_max}")

    status = GATE_FAIL if blockers else (GATE_WARN if warnings else GATE_PASS)
    return (
        {
            "gate": "rpc_reliability",
            "status": status,
            "total_scans": total_scans,
            "evaluated_scans": effective_total,
            "successful_scans": successful_scans,
            "failed_scans": effective_failed,
            "rpc_success_rate": _fmt_decimal(success_rate, _Q6),
            "rpc_success_pct": _fmt_decimal(success_pct, _Q2),
            "rpc_failure_rate": _fmt_decimal(failure_rate, _Q6),
            "rpc_failure_pct": _fmt_decimal(failure_pct, _Q2),
            "ws_reconnects": ws_reconnects,
            "home_pc_dropout_detected": home_pc_dropout,
            "revert_skip_reasons": dict(sorted(reason_counts.items())),
            "thresholds": {
                "min_success_rate": _fmt_decimal(cfg.rpc_success_rate_min, _Q4),
                "warn_success_rate": _fmt_decimal(cfg.rpc_success_rate_warn, _Q4),
            },
            "blockers": list(blockers),
            "warnings": list(warnings),
        },
        blockers,
        warnings,
        total_scans,
    )


def _evaluate_gate3_pool_coverage(
    keeper_status: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], list[str], list[str]]:
    blockers: list[str] = []
    warnings: list[str] = []

    if not isinstance(keeper_status, Mapping):
        blockers.append("NO_HEALTHY_POOLS")
        return (
            {
                "gate": "pool_woofi_coverage",
                "status": GATE_FAIL,
                "configured_pools": 0,
                "healthy_pools": 0,
                "skipped_pools": 0,
                "pool_coverage_ratio": "0.0000",
                "woofi_configured": 0,
                "woofi_healthy": 0,
                "woofi_skipped": 0,
                "woofi_coverage_ratio": None,
                "skipped_pool_labels": [],
                "blockers": list(blockers),
                "warnings": list(warnings),
            },
            blockers,
            warnings,
        )

    pools_raw = keeper_status.get("pools")
    rejected_raw = keeper_status.get("rejectedPools", keeper_status.get("skippedPools"))

    skipped_labels: list[str] = []
    if isinstance(pools_raw, list):
        healthy_pools = 0
        inline_skipped = 0
        for p in pools_raw:
            if isinstance(p, Mapping):
                if p.get("ok") is False or p.get("healthy") is False or p.get("skipped") is True:
                    inline_skipped += 1
                    skipped_labels.append(redact_telemetry_str(str(p.get("label") or "unknown_pool")))
                else:
                    healthy_pools += 1
            else:
                healthy_pools += 1
    elif keeper_status.get("healthyPools", keeper_status.get("healthy_pools")) is not None:
        healthy_pools = _to_nonneg_int(
            keeper_status.get("healthyPools", keeper_status.get("healthy_pools")),
            "keeper_status.healthyPools",
        )
        inline_skipped = 0
    else:
        healthy_pools = 0
        inline_skipped = 0

    if isinstance(rejected_raw, list):
        rejected_count = len(rejected_raw)
        for rp in rejected_raw:
            if isinstance(rp, Mapping):
                skipped_labels.append(redact_telemetry_str(str(rp.get("label") or "rejected_pool")))
            else:
                skipped_labels.append(redact_telemetry_str(str(rp)))
    elif rejected_raw is not None:
        rejected_count = _to_nonneg_int(rejected_raw, "keeper_status.rejectedPools")
    else:
        rejected_count = 0

    skipped_pools = inline_skipped + rejected_count
    if keeper_status.get("configuredPools", keeper_status.get("configured_pools")) is not None:
        configured_pools = _to_nonneg_int(
            keeper_status.get("configuredPools", keeper_status.get("configured_pools")),
            "keeper_status.configuredPools",
        )
        if configured_pools < healthy_pools + skipped_pools:
            configured_pools = healthy_pools + skipped_pools
        elif configured_pools > healthy_pools + skipped_pools:
            skipped_pools = configured_pools - healthy_pools
    else:
        configured_pools = healthy_pools + skipped_pools

    # Optional WOOFi PMM pool telemetry
    woofi_configured = 0
    woofi_healthy = 0
    woofi_skipped = 0
    woofi_raw = keeper_status.get("woofiPools", keeper_status.get("woofi_pools"))
    if isinstance(woofi_raw, list):
        woofi_configured = len(woofi_raw)
        for wp in woofi_raw:
            if isinstance(wp, Mapping):
                if wp.get("ok") is False or wp.get("healthy") is False or wp.get("skipped") is True:
                    woofi_skipped += 1
                    skipped_labels.append(redact_telemetry_str(str(wp.get("label") or "woofi_pool")))
                else:
                    woofi_healthy += 1
            else:
                woofi_healthy += 1
    elif isinstance(keeper_status.get("woofi"), Mapping):
        w = keeper_status["woofi"]
        woofi_healthy = _to_nonneg_int(w.get("healthy", 0), "woofi.healthy")
        woofi_skipped = _to_nonneg_int(w.get("skipped", 0), "woofi.skipped")
        woofi_configured = _to_nonneg_int(w.get("configured", woofi_healthy + woofi_skipped), "woofi.configured")
        if woofi_configured > woofi_healthy + woofi_skipped:
            woofi_skipped = woofi_configured - woofi_healthy
    else:
        if keeper_status.get("woofiConfigured", keeper_status.get("woofi_configured")) is not None:
            woofi_configured = _to_nonneg_int(
                keeper_status.get("woofiConfigured", keeper_status.get("woofi_configured")),
                "keeper_status.woofiConfigured",
            )
            woofi_healthy = _to_nonneg_int(
                keeper_status.get("woofiHealthy", keeper_status.get("woofi_healthy", woofi_configured)),
                "keeper_status.woofiHealthy",
            )
            woofi_skipped = _to_nonneg_int(
                keeper_status.get("woofiSkipped", keeper_status.get("woofi_skipped", max(0, woofi_configured - woofi_healthy))),
                "keeper_status.woofiSkipped",
            )
            if woofi_configured > woofi_healthy + woofi_skipped:
                woofi_skipped = woofi_configured - woofi_healthy

    if configured_pools <= 0 or healthy_pools <= 0:
        blockers.append("NO_HEALTHY_POOLS")
        pool_ratio = _ZERO
    else:
        with localcontext(_CTX):
            pool_ratio = Decimal(healthy_pools) / Decimal(configured_pools)
        if skipped_pools > 0 or pool_ratio < _ONE:
            blockers.append(
                f"POOL_COVERAGE_INCOMPLETE: {healthy_pools}/{configured_pools} healthy ({skipped_pools} skipped)"
            )

    woofi_ratio_str: str | None = None
    if woofi_configured > 0:
        with localcontext(_CTX):
            woofi_ratio = Decimal(woofi_healthy) / Decimal(woofi_configured)
        woofi_ratio_str = _fmt_decimal(woofi_ratio, _Q4)
        if woofi_skipped > 0 or woofi_ratio < _ONE:
            blockers.append(
                f"WOOFI_COVERAGE_INCOMPLETE: {woofi_healthy}/{woofi_configured} WOOFi pools healthy ({woofi_skipped} skipped)"
            )

    status = GATE_FAIL if blockers else (GATE_WARN if warnings else GATE_PASS)
    return (
        {
            "gate": "pool_woofi_coverage",
            "status": status,
            "configured_pools": configured_pools,
            "healthy_pools": healthy_pools,
            "skipped_pools": skipped_pools,
            "pool_coverage_ratio": _fmt_decimal(pool_ratio, _Q4),
            "woofi_configured": woofi_configured,
            "woofi_healthy": woofi_healthy,
            "woofi_skipped": woofi_skipped,
            "woofi_coverage_ratio": woofi_ratio_str,
            "skipped_pool_labels": skipped_labels,
            "blockers": list(blockers),
            "warnings": list(warnings),
        },
        blockers,
        warnings,
    )


def _evaluate_gate4_lending_indexing(
    keeper_status: Mapping[str, Any] | None,
    cfg: TelemetryGateConfig,
) -> tuple[dict[str, Any], list[str], list[str]]:
    blockers: list[str] = []
    warnings: list[str] = []

    if not isinstance(keeper_status, Mapping):
        blockers.extend(["MORPHO_SCANNER_MISSING", "HYPERLEND_BORROWERS_UNINDEXED"])
        return (
            {
                "gate": "lending_book_indexing",
                "status": GATE_FAIL,
                "morpho_expected_markets": cfg.expected_morpho_markets,
                "morpho_markets_total": 0,
                "morpho_markets_reconciled": 0,
                "morpho_markets_full_coverage": 0,
                "morpho_disabled_count": 0,
                "morpho_min_coverage": None,
                "morpho_all_reconciled": False,
                "morpho_index_errors": 0,
                "hyperlend_borrowers_tracked": 0,
                "hyperlend_backfill_tier": "UNINDEXED",
                "blockers": list(blockers),
                "warnings": list(warnings),
            },
            blockers,
            warnings,
        )

    morpho_raw = keeper_status.get("morphoScanner", keeper_status.get("morpho_scanner"))
    markets_total = 0
    markets_reconciled = 0
    markets_full_cov = 0
    disabled_count = 0
    index_errors = 0
    min_coverage: Decimal | None = None
    unreconciled_labels: list[str] = []
    low_cov_labels: list[str] = []

    if not isinstance(morpho_raw, Mapping):
        blockers.append("MORPHO_SCANNER_MISSING")
    else:
        markets = morpho_raw.get("markets")
        disabled = morpho_raw.get("disabled")
        if isinstance(disabled, list):
            disabled_count = len(disabled)
        elif disabled is not None:
            disabled_count = _to_nonneg_int(disabled, "morphoScanner.disabled")
        if morpho_raw.get("indexErrors", morpho_raw.get("index_errors")) is not None:
            index_errors = _to_nonneg_int(
                morpho_raw.get("indexErrors", morpho_raw.get("index_errors")),
                "morphoScanner.indexErrors",
            )

        if not isinstance(markets, list):
            blockers.append("MORPHO_MARKETS_MISSING")
        else:
            markets_total = len(markets)
            if markets_total < cfg.expected_morpho_markets:
                blockers.append(
                    f"MORPHO_MARKET_COUNT_INCOMPLETE: {markets_total}/{cfg.expected_morpho_markets} markets"
                )
            if disabled_count > 0:
                blockers.append(f"MORPHO_MARKETS_DISABLED: {disabled_count} disabled market(s)")

            for idx, m in enumerate(markets):
                if not isinstance(m, Mapping):
                    blockers.append(f"MORPHO_MARKET_CORRUPT: index={idx}")
                    continue
                label = redact_telemetry_str(str(m.get("label") or f"market_{idx}"))
                if m.get("ok") is False:
                    blockers.append(f"MORPHO_MARKET_UNHEALTHY: {label}")
                cov_raw = m.get("coverage")
                if cov_raw is None:
                    low_cov_labels.append(label)
                    min_coverage = _ZERO
                else:
                    cov = _to_decimal(cov_raw, f"morphoScanner.markets[{idx}].coverage")
                    if cov < _ZERO or cov > _ONE:
                        raise TelemetryError(f"Morpho coverage out of [0, 1] for {label}: {cov}")
                    if min_coverage is None or cov < min_coverage:
                        min_coverage = cov
                    with localcontext(_CTX):
                        cov_q4 = cov.quantize(_Q4, rounding=ROUND_HALF_UP)
                    if cov_q4 == cfg.morpho_required_coverage and cov == _ONE:
                        markets_full_cov += 1
                    else:
                        low_cov_labels.append(f"{label}({_fmt_decimal(cov, _Q4)})")

                reconciled = m.get("sharesReconciled", m.get("shares_reconciled"))
                if reconciled is True:
                    markets_reconciled += 1
                else:
                    unreconciled_labels.append(label)

            if low_cov_labels:
                blockers.append(
                    f"MORPHO_COVERAGE_INCOMPLETE: {len(low_cov_labels)} market(s) < 1.0000 ({', '.join(low_cov_labels[:5])})"
                )
            if unreconciled_labels:
                blockers.append(
                    f"MORPHO_SHARES_UNRECONCILED: {len(unreconciled_labels)} market(s) ({', '.join(unreconciled_labels[:5])})"
                )
            if index_errors > 0:
                warnings.append(f"MORPHO_INDEX_ERRORS_NONZERO: {index_errors} index error(s)")

    all_reconciled = (
        markets_total >= cfg.expected_morpho_markets
        and disabled_count == 0
        and markets_reconciled == markets_total
        and markets_full_cov == markets_total
    )

    # HyperLend active/tracked borrowers
    hl_raw = keeper_status.get(
        "borrowersTracked",
        keeper_status.get(
            "hyperlendBorrowers",
            keeper_status.get("activeBorrowers", keeper_status.get("hyperlend_borrowers")),
        ),
    )
    if hl_raw is None and isinstance(keeper_status.get("hyperlend"), Mapping):
        hl_obj = keeper_status["hyperlend"]
        hl_raw = hl_obj.get("borrowersTracked", hl_obj.get("activeBorrowers", hl_obj.get("borrowers")))

    if hl_raw is None:
        hl_borrowers = 0
        hl_tier = "UNINDEXED"
        blockers.append("HYPERLEND_BORROWERS_UNINDEXED: missing borrower count")
    else:
        hl_borrowers = _to_nonneg_int(hl_raw, "keeper_status.borrowersTracked")
        if hl_borrowers <= 0:
            hl_tier = "UNINDEXED"
            blockers.append("HYPERLEND_BORROWERS_UNINDEXED: 0 borrowers tracked")
        elif hl_borrowers < cfg.hyperlend_shallow_borrowers:
            hl_tier = "SHALLOW_BACKFILL"
            warnings.append(
                f"HYPERLEND_SHALLOW_BACKFILL: {hl_borrowers} borrowers < {cfg.hyperlend_shallow_borrowers} (full history >= {cfg.hyperlend_full_borrowers})"
            )
        elif hl_borrowers < cfg.hyperlend_full_borrowers:
            hl_tier = "PARTIAL_HISTORY"
        else:
            hl_tier = "FULL_HISTORY"

    status = GATE_FAIL if blockers else (GATE_WARN if warnings else GATE_PASS)
    return (
        {
            "gate": "lending_book_indexing",
            "status": status,
            "morpho_expected_markets": cfg.expected_morpho_markets,
            "morpho_markets_total": markets_total,
            "morpho_markets_reconciled": markets_reconciled,
            "morpho_markets_full_coverage": markets_full_cov,
            "morpho_disabled_count": disabled_count,
            "morpho_min_coverage": _fmt_decimal(min_coverage, _Q4) if min_coverage is not None else None,
            "morpho_all_reconciled": all_reconciled,
            "morpho_index_errors": index_errors,
            "hyperlend_borrowers_tracked": hl_borrowers,
            "hyperlend_backfill_tier": hl_tier,
            "blockers": list(blockers),
            "warnings": list(warnings),
        },
        blockers,
        warnings,
    )


def _evaluate_gate5_breaker_gas_runway(
    keeper_status: Mapping[str, Any] | None,
    breaker_state: Mapping[str, Any] | None,
    launch_lock: Mapping[str, Any] | None,
    *,
    artifact_states: Mapping[str, str],
    halt_present: bool,
    halt_reason: str | None,
    now_dt: datetime,
    cfg: TelemetryGateConfig,
) -> tuple[dict[str, Any], list[str], list[str]]:
    blockers: list[str] = []
    warnings: list[str] = []

    # 1. Breaker state validity
    bs_artifact_state = artifact_states.get("breaker_state.json", "OK" if breaker_state is not None else "MISSING")
    breaker_valid = True
    consecutive_reverts: int | None = None
    cooldown_active = False
    cooldown_until_utc: str | None = None
    rolling_1h_revert_gas_usd: Decimal | None = None
    daily_gas_hype: Decimal | None = None
    max_daily_gas_hype = cfg.max_daily_gas_hype

    if isinstance(keeper_status, Mapping):
        bid_pol = keeper_status.get("bidPolicy")
        if isinstance(bid_pol, Mapping) and bid_pol.get("maxDailyGasHype") is not None:
            max_daily_gas_hype = _to_decimal(bid_pol["maxDailyGasHype"], "bidPolicy.maxDailyGasHype")
            if max_daily_gas_hype < _ZERO:
                raise TelemetryError("bidPolicy.maxDailyGasHype cannot be negative")

    if bs_artifact_state not in {"OK", "MISSING"}:
        breaker_valid = False
        blockers.append(f"BREAKER_STATE_CORRUPT: artifact_state={bs_artifact_state}")
    elif bs_artifact_state == "MISSING" or breaker_state is None:
        breaker_valid = False
        blockers.append("BREAKER_STATE_MISSING")
    elif not isinstance(breaker_state, Mapping):
        breaker_valid = False
        blockers.append("BREAKER_STATE_CORRUPT: expected JSON object")
    else:
        if breaker_state.get("corrupt") is True or str(breaker_state.get("state") or "").upper() == "CORRUPT":
            breaker_valid = False
            blockers.append("BREAKER_STATE_CORRUPT: flagged corrupt in breaker_state.json")
        else:
            # Validate required fields & types; any malformed field marks breaker CORRUPT (fail closed)
            try:
                if "consecutiveReverts" not in breaker_state and "consecutive_reverts" not in breaker_state:
                    raise TelemetryError("missing consecutiveReverts")
                consecutive_reverts = _to_nonneg_int(
                    breaker_state.get("consecutiveReverts", breaker_state.get("consecutive_reverts")),
                    "breaker_state.consecutiveReverts",
                )
                if consecutive_reverts >= cfg.max_consecutive_reverts:
                    blockers.append(
                        f"CONSECUTIVE_REVERTS_TRIPPED: {consecutive_reverts} >= {cfg.max_consecutive_reverts}"
                    )
                elif consecutive_reverts > 0:
                    warnings.append(
                        f"CONSECUTIVE_REVERTS_NONZERO: {consecutive_reverts}/{cfg.max_consecutive_reverts}"
                    )

                # Cooldown check
                cd_raw = breaker_state.get(
                    "cooldownUntilUtc",
                    breaker_state.get(
                        "cooldownExpiryUtc",
                        breaker_state.get("cooldownUntilMs", breaker_state.get("cooldown_until_utc")),
                    ),
                )
                if cd_raw is not None and cd_raw != "":
                    cd_dt = _parse_utc_timestamp(cd_raw, "breaker_state.cooldownUntilUtc")
                    cooldown_until_utc = cd_dt.isoformat().replace("+00:00", "Z")
                    if cd_dt > now_dt:
                        cooldown_active = True
                        blockers.append(f"BREAKER_COOLDOWN_ACTIVE: until {cooldown_until_utc}")
                elif breaker_state.get("cooldownActive") is True:
                    cooldown_active = True
                    blockers.append("BREAKER_COOLDOWN_ACTIVE")

                # Rolling 1h revert gas USD
                rg_raw = breaker_state.get(
                    "rolling1hRevertGasUsd",
                    breaker_state.get(
                        "rollingRevertGasUsd",
                        breaker_state.get("rolling_1h_revert_gas_usd"),
                    ),
                )
                if rg_raw is not None:
                    rolling_1h_revert_gas_usd = _to_decimal(rg_raw, "breaker_state.rolling1hRevertGasUsd")
                    if rolling_1h_revert_gas_usd < _ZERO:
                        raise TelemetryError("rolling1hRevertGasUsd cannot be negative")
                elif isinstance(breaker_state.get("revertHistory"), list):
                    total_rg = _ZERO
                    for r_idx, item in enumerate(breaker_state["revertHistory"]):
                        if not isinstance(item, Mapping):
                            raise TelemetryError(f"revertHistory[{r_idx}] not a dict")
                        r_ts = _parse_utc_timestamp(
                            item.get("timestampUtc", item.get("tsMs")),
                            f"revertHistory[{r_idx}].ts",
                        )
                        age_s = _delta_seconds_decimal(now_dt, r_ts)
                        if _ZERO <= age_s <= _SECONDS_PER_HOUR:
                            g_usd = _to_decimal(item.get("gasUsd", item.get("gas_usd", 0)), f"revertHistory[{r_idx}].gasUsd")
                            if g_usd < _ZERO:
                                raise TelemetryError("negative revertHistory gasUsd")
                            with localcontext(_CTX):
                                total_rg += g_usd
                    rolling_1h_revert_gas_usd = total_rg
                else:
                    rolling_1h_revert_gas_usd = _ZERO

                if rolling_1h_revert_gas_usd >= cfg.rolling_1h_revert_gas_halt_usd:
                    blockers.append(
                        f"ROLLING_REVERT_GAS_HALT_EXCEEDED: ${_fmt_decimal(rolling_1h_revert_gas_usd, _Q2)} >= ${_fmt_decimal(cfg.rolling_1h_revert_gas_halt_usd, _Q2)}"
                    )
                elif rolling_1h_revert_gas_usd >= cfg.rolling_1h_revert_gas_warn_usd:
                    warnings.append(
                        f"ROLLING_REVERT_GAS_HIGH: ${_fmt_decimal(rolling_1h_revert_gas_usd, _Q2)} / ${_fmt_decimal(cfg.rolling_1h_revert_gas_halt_usd, _Q2)}"
                    )

                # Daily gas HYPE
                if breaker_state.get("dailyGasHype", breaker_state.get("daily_gas_hype")) is not None:
                    daily_gas_hype = _to_decimal(
                        breaker_state.get("dailyGasHype", breaker_state.get("daily_gas_hype")),
                        "breaker_state.dailyGasHype",
                    )
                elif breaker_state.get("dailyGasWei", breaker_state.get("daily_gas_wei")) is not None:
                    wei_d = _to_decimal(
                        breaker_state.get("dailyGasWei", breaker_state.get("daily_gas_wei")),
                        "breaker_state.dailyGasWei",
                    )
                    if wei_d < _ZERO or wei_d != wei_d.to_integral_value():
                        raise TelemetryError("dailyGasWei must be a non-negative integer")
                    with localcontext(_CTX):
                        daily_gas_hype = wei_d / _WEI_PER_HYPE
                elif isinstance(keeper_status, Mapping) and keeper_status.get("dailyGasHype") is not None:
                    daily_gas_hype = _to_decimal(keeper_status["dailyGasHype"], "keeper_status.dailyGasHype")
                else:
                    daily_gas_hype = _ZERO

                if daily_gas_hype < _ZERO:
                    raise TelemetryError("dailyGasHype cannot be negative")
                if max_daily_gas_hype <= _ZERO or daily_gas_hype >= max_daily_gas_hype:
                    blockers.append(
                        f"DAILY_GAS_BUDGET_EXHAUSTED: {_fmt_decimal(daily_gas_hype, _Q6)} >= {_fmt_decimal(max_daily_gas_hype, _Q6)} HYPE"
                    )
                else:
                    with localcontext(_CTX):
                        if daily_gas_hype >= max_daily_gas_hype * cfg.daily_gas_warn_ratio:
                            warnings.append(
                                f"DAILY_GAS_BUDGET_HIGH: {_fmt_decimal(daily_gas_hype, _Q6)} / {_fmt_decimal(max_daily_gas_hype, _Q6)} HYPE"
                            )

                if breaker_state.get("tripped") or breaker_state.get("halted") is True:
                    reason = redact_telemetry_str(str(breaker_state.get("tripped") or breaker_state.get("haltReason") or "tripped"))
                    blockers.append(f"BREAKER_TRIPPED: {reason}")
            except NonFiniteTelemetryError:
                raise
            except TelemetryError as exc:
                breaker_valid = False
                blockers.append(f"BREAKER_STATE_CORRUPT: {redact_telemetry_str(str(exc))}")

    # 2. HALT file & keeper_status.breaker
    if halt_present:
        reason_s = redact_telemetry_str(halt_reason or "HALT file present")
        blockers.append(f"HALT_FILE_PRESENT: {reason_s}")
    if isinstance(keeper_status, Mapping):
        ks_brk = keeper_status.get("breaker")
        if isinstance(ks_brk, str) and ks_brk.strip() and ks_brk.strip().upper() != "OK":
            blockers.append(f"BREAKER_NOT_OK: {redact_telemetry_str(ks_brk.strip())[:160]}")

    # 3. Operator HYPE balance
    bal_raw = None
    for src in (breaker_state, keeper_status):
        if isinstance(src, Mapping):
            for bk in ("operatorBalanceHype", "operator_balance_hype", "gasWalletHype", "gas_wallet_hype", "walletBalanceHype"):
                if src.get(bk) is not None:
                    bal_raw = src[bk]
                    break
        if bal_raw is not None:
            break

    operator_balance_hype: Decimal | None = None
    if bal_raw is None:
        blockers.append("OPERATOR_BALANCE_MISSING")
    else:
        operator_balance_hype = _to_decimal(bal_raw, "operatorBalanceHype")
        if operator_balance_hype < _ZERO:
            raise TelemetryError(f"operatorBalanceHype cannot be negative: {operator_balance_hype}")
        if operator_balance_hype < cfg.operator_balance_floor_hype:
            blockers.append(
                f"OPERATOR_BALANCE_BELOW_FLOOR: {_fmt_decimal(operator_balance_hype, _Q4)} HYPE < {_fmt_decimal(cfg.operator_balance_floor_hype, _Q4)} HYPE"
            )
        elif operator_balance_hype < cfg.operator_balance_warn_hype:
            warnings.append(
                f"OPERATOR_BALANCE_LOW_RUNWAY: {_fmt_decimal(operator_balance_hype, _Q4)} HYPE < {_fmt_decimal(cfg.operator_balance_warn_hype, _Q4)} HYPE"
            )

    # 4. launch_lock.json integrity
    ll_state = artifact_states.get("launch_lock.json", "OK" if launch_lock is not None else "MISSING")
    launch_lock_intact = False
    observed_bytecode_sha256: str | None = None
    locked_file_count = 0

    if ll_state not in {"OK", "MISSING"}:
        blockers.append(f"LAUNCH_LOCK_CORRUPT: artifact_state={ll_state}")
    elif ll_state == "MISSING" or launch_lock is None:
        blockers.append("LAUNCH_LOCK_MISSING")
    elif not isinstance(launch_lock, Mapping):
        blockers.append("LAUNCH_LOCK_CORRUPT: expected JSON object")
    else:
        raw_sha = launch_lock.get("expectedBytecodeSha256")
        raw_files = launch_lock.get("files")
        raw_count = launch_lock.get("lockedFileCount")

        sha_ok = False
        if isinstance(raw_sha, str) and _SHA256_HEX_RE.match(raw_sha.strip()):
            observed_bytecode_sha256 = raw_sha.strip().lower()
            sha_ok = hmac.compare_digest(observed_bytecode_sha256, cfg.expected_bytecode_sha256.lower())
        if not sha_ok:
            blockers.append("LAUNCH_LOCK_BYTECODE_MISMATCH")

        files_ok = False
        expected_desc = (
            f"expected={cfg.expected_locked_file_count}"
            if cfg.expected_locked_file_count is not None
            else f"expected>={cfg.min_locked_file_count}"
        )
        if not isinstance(raw_files, Mapping):
            blockers.append(f"LAUNCH_LOCK_FILE_COUNT_MISMATCH: observed=0 {expected_desc}")
        else:
            locked_file_count = len(raw_files)
            all_hashes_valid = all(
                isinstance(k, str) and bool(k.strip()) and isinstance(v, str) and bool(_SHA256_HEX_RE.match(v.strip()))
                for k, v in raw_files.items()
            )
            declared_matches = False
            if raw_count is not None:
                try:
                    declared_matches = _to_nonneg_int(raw_count, "launch_lock.lockedFileCount") == locked_file_count
                except TelemetryError:
                    declared_matches = False
            if cfg.expected_locked_file_count is not None:
                count_ok = (
                    cfg.expected_locked_file_count >= 1
                    and locked_file_count == cfg.expected_locked_file_count
                )
            else:
                count_ok = (
                    cfg.min_locked_file_count >= 1
                    and locked_file_count >= cfg.min_locked_file_count
                )
            if not count_ok:
                blockers.append(
                    f"LAUNCH_LOCK_FILE_COUNT_MISMATCH: observed={locked_file_count} {expected_desc}"
                )
            if not declared_matches:
                blockers.append(
                    f"LAUNCH_LOCK_DECLARED_COUNT_MISMATCH: declared={redact_telemetry_str(str(raw_count))} observed={locked_file_count}"
                )
            if not all_hashes_valid:
                blockers.append("LAUNCH_LOCK_INVALID_FILE_HASHES")
            files_ok = count_ok and declared_matches and all_hashes_valid
        launch_lock_intact = sha_ok and files_ok

    status = GATE_FAIL if blockers else (GATE_WARN if warnings else GATE_PASS)
    return (
        {
            "gate": "breaker_gas_runway",
            "status": status,
            "breaker_state_valid": breaker_valid,
            "consecutive_reverts": consecutive_reverts,
            "cooldown_active": cooldown_active,
            "cooldown_until_utc": cooldown_until_utc,
            "halt_file_present": halt_present,
            "halt_reason": redact_telemetry_str(halt_reason) if halt_reason else None,
            "rolling_1h_revert_gas_usd": (
                _fmt_decimal(rolling_1h_revert_gas_usd, _Q2) if rolling_1h_revert_gas_usd is not None else None
            ),
            "daily_gas_hype": _fmt_decimal(daily_gas_hype, _Q6) if daily_gas_hype is not None else None,
            "max_daily_gas_hype": _fmt_decimal(max_daily_gas_hype, _Q6),
            "operator_balance_hype": (
                _fmt_decimal(operator_balance_hype, _Q4) if operator_balance_hype is not None else None
            ),
            "launch_lock_intact": launch_lock_intact,
            "observed_bytecode_sha256": observed_bytecode_sha256,
            "locked_file_count": locked_file_count,
            "thresholds": {
                "rolling_1h_revert_gas_halt_usd": _fmt_decimal(cfg.rolling_1h_revert_gas_halt_usd, _Q2),
                "operator_balance_floor_hype": _fmt_decimal(cfg.operator_balance_floor_hype, _Q4),
                "operator_balance_warn_hype": _fmt_decimal(cfg.operator_balance_warn_hype, _Q4),
                "min_locked_file_count": cfg.min_locked_file_count,
                "expected_locked_file_count": cfg.expected_locked_file_count,
            },
            "blockers": list(blockers),
            "warnings": list(warnings),
        },
        blockers,
        warnings,
    )


def _evaluate_gate6_soak_visibility(
    keeper_status: Mapping[str, Any] | None,
    ws_events: Sequence[Mapping[str, Any]],
    *,
    status_dt: datetime | None,
    total_scans: int,
    cfg: TelemetryGateConfig,
) -> tuple[dict[str, Any], list[str], list[str], bool]:
    blockers: list[str] = []
    warnings: list[str] = []

    soak_hours: Decimal | None = None
    if isinstance(keeper_status, Mapping):
        if keeper_status.get("soakDurationHours", keeper_status.get("soak_duration_hours")) is not None:
            soak_hours = _to_decimal(
                keeper_status.get("soakDurationHours", keeper_status.get("soak_duration_hours")),
                "keeper_status.soakDurationHours",
            )
        elif keeper_status.get("uptimeHours", keeper_status.get("uptime_hours")) is not None:
            soak_hours = _to_decimal(
                keeper_status.get("uptimeHours", keeper_status.get("uptime_hours")),
                "keeper_status.uptimeHours",
            )
        elif keeper_status.get("uptimeSeconds", keeper_status.get("uptime_seconds")) is not None:
            up_s = _to_decimal(
                keeper_status.get("uptimeSeconds", keeper_status.get("uptime_seconds")),
                "keeper_status.uptimeSeconds",
            )
            with localcontext(_CTX):
                soak_hours = up_s / _SECONDS_PER_HOUR
        elif status_dt is not None:
            start_raw = keeper_status.get(
                "startedAtUtc",
                keeper_status.get("started_at_utc", keeper_status.get("soakStartUtc")),
            )
            if start_raw is not None:
                start_dt = _parse_utc_timestamp(start_raw, "keeper_status.startedAtUtc")
                with localcontext(_CTX):
                    soak_hours = _delta_seconds_decimal(status_dt, start_dt) / _SECONDS_PER_HOUR

    if soak_hours is None and ws_events:
        event_dts: list[datetime] = []
        for idx, ev in enumerate(ws_events):
            ts_raw = ev.get("asOfUtc", ev.get("timestampUtc", ev.get("tsMs")))
            if ts_raw is not None:
                event_dts.append(_parse_utc_timestamp(ts_raw, f"ws_events[{idx}].asOfUtc"))
        if event_dts:
            earliest = min(event_dts)
            latest = status_dt if (status_dt is not None and status_dt >= max(event_dts)) else max(event_dts)
            with localcontext(_CTX):
                soak_hours = _delta_seconds_decimal(latest, earliest) / _SECONDS_PER_HOUR

    # Simulated opportunities & would-capture USD
    sim_opps = 0
    would_capture_usd = _ZERO
    if isinstance(keeper_status, Mapping):
        totals = keeper_status.get("totals")
        if isinstance(totals, Mapping):
            if totals.get("simulatedOpportunities", totals.get("simulated_opportunities")) is not None:
                sim_opps = _to_nonneg_int(
                    totals.get("simulatedOpportunities", totals.get("simulated_opportunities")),
                    "keeper_status.totals.simulatedOpportunities",
                )
            if totals.get("wouldCaptureUsd", totals.get("would_capture_usd")) is not None:
                would_capture_usd = _to_decimal(
                    totals.get("wouldCaptureUsd", totals.get("would_capture_usd")),
                    "keeper_status.totals.wouldCaptureUsd",
                )
                if would_capture_usd < _ZERO:
                    raise TelemetryError("wouldCaptureUsd cannot be negative")

    # Also tally event-level simulated capture if keeper_status totals are zero
    ev_sim_opps = 0
    ev_capture_usd = _ZERO
    for idx, ev in enumerate(ws_events):
        for opp_key in ("arbOpportunity", "liquidationOpportunity", "morphoOpportunity"):
            opp = ev.get(opp_key)
            if isinstance(opp, Mapping) and opp.get("netUsd") is not None:
                net_d = _to_decimal(opp["netUsd"], f"ws_events[{idx}].{opp_key}.netUsd")
                if net_d > _ZERO:
                    ev_sim_opps += 1
                    with localcontext(_CTX):
                        ev_capture_usd += net_d

    sim_opps = max(sim_opps, ev_sim_opps)
    would_capture_usd = max(would_capture_usd, ev_capture_usd)

    if total_scans <= 0:
        visibility_mode = "NO_VISIBILITY"
        blockers.append("NO_DRY_RUN_VISIBILITY: zero scans recorded")
    elif sim_opps > 0 or would_capture_usd > _ZERO:
        visibility_mode = "SIMULATED_CAPTURE"
    else:
        visibility_mode = "CLEAN_DRY_RUN_OBSERVATION"

    soak_complete = False
    if soak_hours is None:
        blockers.append("SOAK_DURATION_UNKNOWN")
    elif soak_hours < _ZERO:
        blockers.append(f"SOAK_DURATION_NEGATIVE: {_fmt_decimal(soak_hours, _Q2)}h")
    elif soak_hours < cfg.soak_min_hours:
        warnings.append(
            f"SOAK_DURATION_IN_PROGRESS: {_fmt_decimal(soak_hours, _Q2)}h / {_fmt_decimal(cfg.soak_min_hours, _Q2)}h"
        )
    else:
        soak_complete = True

    status = GATE_FAIL if blockers else (GATE_WARN if warnings else GATE_PASS)
    return (
        {
            "gate": "soak_duration_visibility",
            "status": status,
            "soak_uptime_hours": _fmt_decimal(soak_hours, _Q2) if soak_hours is not None else None,
            "soak_min_hours": _fmt_decimal(cfg.soak_min_hours, _Q2),
            "soak_complete": soak_complete,
            "simulated_opportunities": sim_opps,
            "would_capture_usd": _fmt_decimal(would_capture_usd, _Q4),
            "visibility_mode": visibility_mode,
            "blockers": list(blockers),
            "warnings": list(warnings),
        },
        blockers,
        warnings,
        soak_complete,
    )


# --------------------------------------------------------------------------- main verifier


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _seal_report(report_body: dict[str, Any]) -> dict[str, Any]:
    sanitized = sanitize_telemetry_obj(report_body)
    sanitized.pop("content_sha256", None)
    digest = sha256(_canonical_json_bytes(sanitized)).hexdigest()
    sanitized["content_sha256"] = digest
    return sanitized


def verify_telemetry_report(report: Mapping[str, Any]) -> bool:
    """Verify tamper-evident ``content_sha256`` digest on a telemetry report."""
    if not isinstance(report, Mapping):
        return False
    claimed = report.get("content_sha256")
    if not isinstance(claimed, str) or not _SHA256_HEX_RE.match(claimed):
        return False
    body = {k: v for k, v in report.items() if k != "content_sha256"}
    actual = sha256(_canonical_json_bytes(body)).hexdigest()
    return hmac.compare_digest(claimed.lower(), actual.lower())


def evaluate_mev_ops_telemetry(
    payload: Mapping[str, Any] | None = None,
    *,
    keeper_status: Mapping[str, Any] | None = None,
    breaker_state: Mapping[str, Any] | None = None,
    ws_events: Sequence[Mapping[str, Any]] | None = None,
    launch_lock: Mapping[str, Any] | None = None,
    halt_present: bool | None = None,
    halt_reason: str | None = None,
    now_utc: str | datetime | int | Decimal,
    config: TelemetryGateConfig | None = None,
) -> dict[str, Any]:
    """Evaluate all 6 Sunday 24h Tokyo dry-run Go/No-Go acceptance gates.

    Accepts either a ``payload`` bundle (e.g. from ``load_mev_telemetry_dir``) or
    explicit keyword dicts. Fails closed on missing, corrupt, stale, or non-finite data.
    """
    cfg = config or TelemetryGateConfig()
    now_dt = _parse_utc_timestamp(now_utc, "now_utc")

    if payload is not None:
        ks = keeper_status if keeper_status is not None else payload.get("keeper_status")
        bs = breaker_state if breaker_state is not None else payload.get("breaker_state")
        events = list(ws_events) if ws_events is not None else list(payload.get("ws_events") or [])
        ll = launch_lock if launch_lock is not None else payload.get("launch_lock")
        hp = bool(halt_present if halt_present is not None else payload.get("halt_present", False))
        hr = halt_reason if halt_reason is not None else payload.get("halt_reason")
        artifact_states = dict(payload.get("artifact_states") or {})
        corrupt_event_lines = int(payload.get("ws_events_corrupt_lines") or 0)
        pre_non_finite = list(payload.get("non_finite_errors") or [])
    else:
        ks = keeper_status
        bs = breaker_state
        events = list(ws_events or [])
        ll = launch_lock
        hp = bool(halt_present or False)
        hr = halt_reason
        artifact_states = {
            "keeper_status.json": "OK" if isinstance(ks, Mapping) else "MISSING",
            "breaker_state.json": "OK" if isinstance(bs, Mapping) else "MISSING",
            "ws_events.jsonl": "OK" if events else "MISSING",
            "launch_lock.json": "OK" if isinstance(ll, Mapping) else "MISSING",
            "HALT": "PRESENT" if hp else "ABSENT",
        }
        corrupt_event_lines = 0
        pre_non_finite = []

    blockers: list[str] = []
    warnings: list[str] = []

    # Pre-check 1: fail closed on any NaN / Inf in loaded or injected inputs
    non_finite_found = list(pre_non_finite)
    for label, obj in (
        ("keeper_status", ks),
        ("breaker_state", bs),
        ("ws_events", events),
        ("launch_lock", ll),
    ):
        try:
            _assert_no_nonfinite(obj, label)
        except NonFiniteTelemetryError as exc:
            non_finite_found.append(redact_telemetry_str(str(exc)))

    if non_finite_found:
        blockers.append(f"TELEMETRY_NON_FINITE: {non_finite_found[0]}")
        report = {
            "schema": SCHEMA,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "execution_mode": EXECUTION_MODE,
            "evaluated_at_utc": now_dt.isoformat().replace("+00:00", "Z"),
            "verdict": VERDICT_BLOCKED,
            "artifact_states": artifact_states,
            "status_age_seconds": None,
            "gates": {
                "n_plus_1_latency": {"gate": "n_plus_1_latency", "status": GATE_FAIL, "blockers": ["TELEMETRY_NON_FINITE"], "warnings": []},
                "rpc_reliability": {"gate": "rpc_reliability", "status": GATE_FAIL, "blockers": ["TELEMETRY_NON_FINITE"], "warnings": []},
                "pool_woofi_coverage": {"gate": "pool_woofi_coverage", "status": GATE_FAIL, "blockers": ["TELEMETRY_NON_FINITE"], "warnings": []},
                "lending_book_indexing": {"gate": "lending_book_indexing", "status": GATE_FAIL, "blockers": ["TELEMETRY_NON_FINITE"], "warnings": []},
                "breaker_gas_runway": {"gate": "breaker_gas_runway", "status": GATE_FAIL, "blockers": ["TELEMETRY_NON_FINITE"], "warnings": []},
                "soak_duration_visibility": {"gate": "soak_duration_visibility", "status": GATE_FAIL, "blockers": ["TELEMETRY_NON_FINITE"], "warnings": []},
            },
            "blockers": blockers,
            "warnings": warnings,
        }
        return _seal_report(report)

    # Pre-check 2: keeper_status presence & freshness
    ks_state = artifact_states.get("keeper_status.json", "OK" if isinstance(ks, Mapping) else "MISSING")
    status_dt: datetime | None = None
    status_age_s: Decimal | None = None

    if ks_state not in {"OK", "MISSING"}:
        blockers.append(f"KEEPER_STATUS_CORRUPT: artifact_state={ks_state}")
    elif ks_state == "MISSING" or ks is None:
        blockers.append("KEEPER_STATUS_MISSING")
    elif not isinstance(ks, Mapping):
        blockers.append("KEEPER_STATUS_CORRUPT: expected JSON object")
    else:
        ts_raw = ks.get("asOfUtc", ks.get("as_of_utc", ks.get("updatedUtc", ks.get("timestampUtc"))))
        if ts_raw is None:
            blockers.append("MISSING_STATUS_TIMESTAMP")
        else:
            try:
                status_dt = _parse_utc_timestamp(ts_raw, "keeper_status.asOfUtc")
                status_age_s = _delta_seconds_decimal(now_dt, status_dt)
                if status_age_s > cfg.max_status_age_s:
                    blockers.append(
                        f"STALE_KEEPER_STATUS: age={_fmt_decimal(status_age_s, _Q2)}s > max={_fmt_decimal(cfg.max_status_age_s, _Q2)}s"
                    )
                elif status_age_s < -cfg.max_future_skew_s:
                    blockers.append(
                        f"FUTURE_KEEPER_STATUS: skew={_fmt_decimal(-status_age_s, _Q2)}s > max={_fmt_decimal(cfg.max_future_skew_s, _Q2)}s"
                    )
            except TelemetryError as exc:
                blockers.append(f"INVALID_STATUS_TIMESTAMP: {redact_telemetry_str(str(exc))}")

    if corrupt_event_lines > 0:
        blockers.append(f"WS_EVENTS_CORRUPT_LINES: {corrupt_event_lines} corrupt JSONL line(s)")

    # Run all 6 acceptance gates (fail closed if any numeric parsing fails)
    try:
        g1, b1, w1 = _evaluate_gate1_latency(ks, events, cfg)
        g2, b2, w2, total_scans = _evaluate_gate2_rpc_reliability(ks, events, cfg)
        g3, b3, w3 = _evaluate_gate3_pool_coverage(ks)
        g4, b4, w4 = _evaluate_gate4_lending_indexing(ks, cfg)
        g5, b5, w5 = _evaluate_gate5_breaker_gas_runway(
            ks,
            bs,
            ll,
            artifact_states=artifact_states,
            halt_present=hp,
            halt_reason=hr,
            now_dt=now_dt,
            cfg=cfg,
        )
        g6, b6, w6, soak_complete = _evaluate_gate6_soak_visibility(
            ks,
            events,
            status_dt=status_dt,
            total_scans=total_scans,
            cfg=cfg,
        )
    except TelemetryError as exc:
        err_code = "TELEMETRY_NON_FINITE" if isinstance(exc, NonFiniteTelemetryError) else "TELEMETRY_SCHEMA_ERROR"
        blockers.append(f"{err_code}: {redact_telemetry_str(str(exc))}")
        return _seal_report(
            {
                "schema": SCHEMA,
                "paper_shadow_only": PAPER_SHADOW_ONLY,
                "live_order_capable": LIVE_ORDER_CAPABLE,
                "execution_mode": EXECUTION_MODE,
                "evaluated_at_utc": now_dt.isoformat().replace("+00:00", "Z"),
                "verdict": VERDICT_BLOCKED,
                "artifact_states": artifact_states,
                "status_age_seconds": _fmt_decimal(status_age_s, _Q2) if status_age_s is not None else None,
                "gates": {
                    "n_plus_1_latency": {"gate": "n_plus_1_latency", "status": GATE_FAIL, "blockers": [err_code], "warnings": []},
                    "rpc_reliability": {"gate": "rpc_reliability", "status": GATE_FAIL, "blockers": [err_code], "warnings": []},
                    "pool_woofi_coverage": {"gate": "pool_woofi_coverage", "status": GATE_FAIL, "blockers": [err_code], "warnings": []},
                    "lending_book_indexing": {"gate": "lending_book_indexing", "status": GATE_FAIL, "blockers": [err_code], "warnings": []},
                    "breaker_gas_runway": {"gate": "breaker_gas_runway", "status": GATE_FAIL, "blockers": [err_code], "warnings": []},
                    "soak_duration_visibility": {"gate": "soak_duration_visibility", "status": GATE_FAIL, "blockers": [err_code], "warnings": []},
                },
                "blockers": blockers,
                "warnings": warnings,
            }
        )

    for b_list in (b1, b2, b3, b4, b5, b6):
        blockers.extend(b_list)
    for w_list in (w1, w2, w3, w4, w5, w6):
        warnings.extend(w_list)

    if blockers:
        verdict = VERDICT_BLOCKED
    elif not soak_complete:
        verdict = VERDICT_SOAK_IN_PROGRESS
    else:
        verdict = VERDICT_GO_LIVE_READY

    report = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "evaluated_at_utc": now_dt.isoformat().replace("+00:00", "Z"),
        "verdict": verdict,
        "artifact_states": artifact_states,
        "status_age_seconds": _fmt_decimal(status_age_s, _Q2) if status_age_s is not None else None,
        "gates": {
            "n_plus_1_latency": g1,
            "rpc_reliability": g2,
            "pool_woofi_coverage": g3,
            "lending_book_indexing": g4,
            "breaker_gas_runway": g5,
            "soak_duration_visibility": g6,
        },
        "blockers": blockers,
        "warnings": warnings,
    }
    return _seal_report(report)


def verify_mev_dir(
    mev_dir: Path | str,
    *,
    launch_lock_path: Path | str | None = None,
    now_utc: str | datetime | int | Decimal | None = None,
    config: TelemetryGateConfig | None = None,
) -> dict[str, Any]:
    """Load allowlisted telemetry artifacts from ``mev_dir`` and evaluate all 6 gates."""
    bundle = load_mev_telemetry_dir(mev_dir, launch_lock_path=launch_lock_path)
    eval_now = now_utc if now_utc is not None else datetime.now(timezone.utc)
    return evaluate_mev_ops_telemetry(bundle, now_utc=eval_now, config=config)


# --------------------------------------------------------------------------- deterministic offline fixtures


def _sample_launch_lock() -> dict[str, Any]:
    file_names = (
        "contracts/ApexAtomicFlashExecutor.sol",
        "mev_bot/compile_contract.mjs",
        "mev_bot/deploy_executor.mjs",
        "mev_bot/hl_big_blocks.mjs",
        "mev_bot/hyperevm_common.mjs",
        "mev_bot/keeper_engine.mjs",
        "mev_bot/morpho_scanner.mjs",
        "mev_bot/hyperevm_ws_keeper.mjs",
        "mev_bot/solana_jito_fast_watcher.mjs",
        "mev_bot/verify_launch_lock.mjs",
        "mev_bot/export_frozen_bundle.mjs",
        "mev_bot/package.json",
        "mev_bot/package-lock.json",
        "mev_bot/env.example",
        "mev_bot/setup_tokyo_vps.sh",
    )
    return {
        "schema": "APEX_MEV_LAUNCH_LOCK_V2",
        "owner": "Phantom-X-007",
        "sealedAtUtc": "2026-11-26T03:21:55.915Z",
        "lockedFileCount": EXPECTED_LOCKED_FILE_COUNT,
        "expectedBytecodeSha256": EXPECTED_BYTECODE_SHA256,
        "files": {name: sha256(name.encode("utf-8")).hexdigest() for name in file_names},
    }


def _sample_morpho_markets() -> list[dict[str, Any]]:
    labels = (
        "WHYPE/USDC@0.77",
        "kHYPE/USDC@0.77",
        "kHYPE/USDC@0.625",
        "WHYPE/USDT0@0.625",
        "kHYPE/USDT0@0.625",
        "kHYPE/WHYPE@0.86",
        "WHYPE/USDC@0.625",
        "kHYPE/USDT0@0.77",
        "WHYPE/USDC@0.86",
        "WHYPE/USDT0@0.77",
        "UBTC/USDC@0.77",
        "UBTC/USDT0@0.77",
    )
    return [
        {
            "label": lbl,
            "ok": True,
            "coverage": 1.0,
            "sharesReconciled": True,
            "positions": 42 + idx * 5,
            "minHf": 1.12,
        }
        for idx, lbl in enumerate(labels)
    ]


def build_offline_sample_inputs(now_utc: str = "2026-11-29T12:00:00Z") -> dict[str, Any]:
    """Build a deterministic Tokyo VPS 24h+ clean dry-run fixture (``GO_LIVE_READY``)."""
    now_dt = _parse_utc_timestamp(now_utc, "now_utc")
    status_dt = now_dt.replace(second=max(0, now_dt.second - 5)) if now_dt.second >= 5 else now_dt
    iso_status = status_dt.isoformat().replace("+00:00", "Z")

    # 200 clean scan events with Tokyo N+1 latencies (p50 ~180ms, p95 ~390ms, 99.5% RPC success)
    ws_events: list[dict[str, Any]] = []
    for i in range(200):
        lat_ms = 120 + (i % 20) * 14 + (95 if i % 25 == 0 else 0)
        is_fail = i == 199  # 199/200 = 99.50%
        ev: dict[str, Any] = {
            "asOfUtc": iso_status,
            "mode": "DRY_RUN_VIRTUAL_EXECUTOR",
            "blockNumber": 32_500_000 + i,
            "latencyMs": lat_ms,
            "rpcOk": not is_fail,
            "breaker": "OK",
        }
        if is_fail:
            ev["rpcError"] = "transient timeout on https://tokyo-node.example.net/v2/secret_key_xyz"
        elif i in (40, 120, 175):
            ev["arbOpportunity"] = {"kind": "V3_FLASH_ARB", "netUsd": "1.8500"}
        else:
            ev["arbOpportunity"] = {"kind": "V3_FLASH_ARB", "status": "BELOW_MIN_PROFIT"}
        ws_events.append(ev)

    pools = [
        {"label": f"dex_pool_{idx:02d}", "ok": True, "feePpm": 500}
        for idx in range(24)
    ]
    woofi_pools = [
        {"label": "woofi_WHYPE_USDC", "ok": True},
        {"label": "woofi_UBTC_USDC", "ok": True},
    ]

    keeper_status = {
        "asOfUtc": iso_status,
        "mode": "DRY_RUN_VIRTUAL_EXECUTOR",
        "kitVersion": 2.2,
        "armed": False,
        "breaker": "OK",
        "scans": 86_400,
        "failedScans": 120,
        "latencyMs": 182,
        "soakDurationHours": "25.50",
        "pools": pools,
        "rejectedPools": [],
        "woofiPools": woofi_pools,
        "borrowersTracked": 1840,
        "operatorBalanceHype": "1.4500",
        "dailyGasHype": "0.0420",
        "bidPolicy": {"maxDailyGasHype": "0.5000"},
        "totals": {
            "executed": 0,
            "reverted": 0,
            "simulatedOpportunities": 14,
            "wouldCaptureUsd": "37.4200",
        },
        "morphoScanner": {
            "multicall": True,
            "indexErrors": 0,
            "disabled": [],
            "markets": _sample_morpho_markets(),
        },
    }

    breaker_state = {
        "day": status_dt.strftime("%Y-%m-%d"),
        "consecutiveReverts": 0,
        "cooldownUntilUtc": None,
        "rolling1hRevertGasUsd": "0.18",
        "dailyGasWei": "42000000000000000",
        "dailyPriorityWei": "0",
        "operatorBalanceHype": "1.4500",
    }

    return {
        "source": "offline_sample",
        "artifact_states": {
            "keeper_status.json": "OK",
            "breaker_state.json": "OK",
            "ws_events.jsonl": "OK",
            "launch_lock.json": "OK",
            "HALT": "ABSENT",
        },
        "keeper_status": keeper_status,
        "breaker_state": breaker_state,
        "ws_events": ws_events,
        "ws_events_corrupt_lines": 0,
        "launch_lock": _sample_launch_lock(),
        "halt_present": False,
        "halt_reason": None,
        "non_finite_errors": [],
    }


def build_synthetic_run5_inputs(now_utc: str = "2026-11-29T12:00:00Z") -> dict[str, Any]:
    """Synthetic home-PC Run 5 fixture (26.3s latency + 50.7% RPC failure rate -> ``BLOCKED``)."""
    now_dt = _parse_utc_timestamp(now_utc, "now_utc")
    iso_status = now_dt.isoformat().replace("+00:00", "Z")

    # 1000 scans: 507 failed (50.7%), 493 succeeded; median latency 26,300ms (26.3s)
    ws_events: list[dict[str, Any]] = []
    for i in range(1000):
        failed = i < 507
        lat_ms = 24_000 + (i % 47) * 100  # p50 == 26,300ms
        ev: dict[str, Any] = {
            "asOfUtc": iso_status,
            "blockNumber": 32_410_000 + i,
            "latencyMs": lat_ms,
            "rpcOk": not failed,
            "breaker": "OK",
        }
        if failed:
            ev["rpcError"] = "HTTP 429 rate limited at C:\\Users\\Operator\\apex\\mev_bot\\keeper_engine.mjs"
        ws_events.append(ev)

    keeper_status = {
        "asOfUtc": iso_status,
        "mode": "DRY_RUN_VIRTUAL_EXECUTOR",
        "kitVersion": 2.1,
        "armed": False,
        "breaker": "OK",
        "scans": 1000,
        "failedScans": 507,
        "latencyMs": 26_300,
        "soakDurationHours": "6.50",
        "pools": [{"label": f"dex_pool_{idx:02d}", "ok": True} for idx in range(23)],
        "rejectedPools": [{"label": "kitten_WHYPE_USDC", "reasons": ["rpc timeout"]}],
        "borrowersTracked": 312,
        "operatorBalanceHype": "0.3500",
        "dailyGasHype": "0.0000",
        "totals": {"executed": 0, "reverted": 0, "simulatedOpportunities": 0, "wouldCaptureUsd": "0"},
        "morphoScanner": {
            "multicall": True,
            "indexErrors": 4,
            "disabled": [],
            "markets": _sample_morpho_markets(),
        },
    }

    breaker_state = {
        "day": now_dt.strftime("%Y-%m-%d"),
        "consecutiveReverts": 0,
        "rolling1hRevertGasUsd": "0.00",
        "dailyGasWei": "0",
        "operatorBalanceHype": "0.3500",
    }

    return {
        "source": "synthetic_run5",
        "artifact_states": {
            "keeper_status.json": "OK",
            "breaker_state.json": "OK",
            "ws_events.jsonl": "OK",
            "launch_lock.json": "OK",
            "HALT": "ABSENT",
        },
        "keeper_status": keeper_status,
        "breaker_state": breaker_state,
        "ws_events": ws_events,
        "ws_events_corrupt_lines": 0,
        "launch_lock": _sample_launch_lock(),
        "halt_present": False,
        "halt_reason": None,
        "non_finite_errors": [],
    }


# --------------------------------------------------------------------------- atomic I/O & CLI


def _atomic_write_json(out_path: Path, payload: Mapping[str, Any]) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{out_path.name}.", suffix=".tmp", dir=str(out_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, out_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.mev_ops_telemetry",
        description="Tokyo VPS 24h Dry-Run Soak & Monday Live MEV Ops Telemetry Verifier (Lane A, read-only).",
    )
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument(
        "--offline-sample",
        action="store_true",
        help="Evaluate the deterministic Tokyo VPS 24h dry-run sample fixture.",
    )
    src.add_argument(
        "--mev-dir",
        type=Path,
        help="Read-only MEV keeper telemetry directory (keeper_status.json, breaker_state.json, ws_events.jsonl, launch_lock.json).",
    )
    parser.add_argument(
        "--launch-lock",
        type=Path,
        default=None,
        help="Optional explicit path to launch_lock.json when not inside --mev-dir.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Optional output path for atomic redacted JSON report.",
    )
    parser.add_argument(
        "--now-utc",
        type=str,
        default=None,
        help="Optional deterministic ISO-8601 UTC evaluation timestamp.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="full_json",
        help="Emit the full redacted telemetry report JSON to stdout.",
    )
    parser.add_argument(
        "--fail-on-blocked",
        action="store_true",
        help="Return exit code 2 if the verdict is BLOCKED.",
    )
    args = parser.parse_args(argv)

    if args.offline_sample:
        eval_now = args.now_utc or "2026-11-29T12:00:00Z"
        bundle = build_offline_sample_inputs(now_utc=eval_now)
        report = evaluate_mev_ops_telemetry(bundle, now_utc=eval_now)
    else:
        report = verify_mev_dir(
            args.mev_dir,
            launch_lock_path=args.launch_lock,
            now_utc=args.now_utc,
        )

    if args.out is not None:
        _atomic_write_json(args.out, report)

    if args.full_json:
        print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=True))
    else:
        summary = {
            "schema": report["schema"],
            "verdict": report["verdict"],
            "blocker_count": len(report["blockers"]),
            "warning_count": len(report["warnings"]),
            "content_sha256": report["content_sha256"],
        }
        if args.out is not None:
            summary["out"] = args.out.name
        print(json.dumps(summary, sort_keys=True, ensure_ascii=True))

    if args.fail_on_blocked and report["verdict"] == VERDICT_BLOCKED:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
