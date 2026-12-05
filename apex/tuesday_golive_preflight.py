"""Unified Dual-Track Tuesday Go-Live Mission-Control Preflight & Readiness Certifier.

Pure Lane A offline, read-only, deterministic preflight certifier covering:
  - Track 1: Zero-Capital Flash-Loan MEV Kit (`mev_bot/launch_lock.json`, compiled
    bytecode SHA-256 in `mev_bot/artifacts/ApexAtomicFlashExecutor.json`,
    `state/paper/mev_bot/HALT`, `state/paper/mev_bot/keeper_status.json`, and
    non-secret boolean presence checklist for `mev_bot/.env`).
  - Track 2: Funded Live Mainnet Account & OMS Readiness (`state/mainnet/readiness.json`,
    `state/mainnet/config.json`, `state/mainnet/dry_run.json`, `state/mainnet/ARMED`,
    `state/mainnet/HALT`, `state/mainnet/FLATTEN` / `state/mainnet/book/FLATTEN`,
    `state/mainnet/book/risk.json`, `state/mainnet/run.ps1`, `state/fund/health.json`,
    testnet soak health, and pure-AST inspection of `apex/live/oms_switches.py`).

Pre-account readiness (Wave 38-B): the active testnet copy is the runner named in
`state/testnet/runner.txt`, not necessarily the config's runner (a retired copy can
stay there). A dry run that is fresh, clean and held back only because no Hyperliquid
account address is connected is an OWNER_ACTION_REQUIRED item, not a SYSTEM_BLOCKER.
Every other defect keeps failing closed.

Safety & Lane A invariants:
  - `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `THREE_PLANE_ISOLATED = True`.
  - Pure Python standard library only; ZERO imports from `apex.live.*`, execution,
    ledger, risk, rate-limit, or network libraries.
  - `apex/live/oms_switches.py` is audited exclusively via `ast.parse` on source text.
  - NEVER reads, stores, logs, prints, or emits secret/private-key values.
  - Masks every `0x` 40-hex Ethereum address and redacts any accidental secret pattern.
  - Exact `decimal.Decimal` arithmetic, explicit `now_ms: int` (no hidden wall-clock
    calls in core evaluators), fail-closed verdicts, and canonical SHA-256 integrity seal.

CLI:
  python -m apex.tuesday_golive_preflight --root . --out state/tuesday_golive.json
  python -m apex.tuesday_golive_preflight --offline-sample --out state/tuesday_golive.sample.json
"""
from __future__ import annotations

import argparse
import ast
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import hmac
import json
import os
from pathlib import Path
import platform
import re
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any

# ---------------------------------------------------------------------------
# Lane A & Schema Invariants
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
THREE_PLANE_ISOLATED: bool = True
SCHEMA: str = "apex.tuesday_golive.v1"

VERDICT_GO: str = "GO"
VERDICT_HOLD_OWNER_GATES: str = "HOLD_OWNER_GATES"
VERDICT_BLOCKED_SYSTEM_FAULTS: str = "BLOCKED_SYSTEM_FAULTS"
VALID_VERDICTS: frozenset[str] = frozenset({
    VERDICT_GO,
    VERDICT_HOLD_OWNER_GATES,
    VERDICT_BLOCKED_SYSTEM_FAULTS,
})

CATEGORY_SYSTEM_OK: str = "SYSTEM_OK"
CATEGORY_SYSTEM_BLOCKER: str = "SYSTEM_BLOCKER"
CATEGORY_OWNER_ACTION: str = "OWNER_ACTION_REQUIRED"
VALID_CATEGORIES: frozenset[str] = frozenset({
    CATEGORY_SYSTEM_OK,
    CATEGORY_SYSTEM_BLOCKER,
    CATEGORY_OWNER_ACTION,
})

SEVERITY_OK: str = "OK"
SEVERITY_WARN: str = "WARN"
SEVERITY_CRIT: str = "CRIT"

# Freshness & limit policy constants (aligned with apex/live/mainnet.py & apex/hl_status.py)
DEFAULT_KEEPER_MAX_AGE_MS: int = 15 * 60 * 1000         # 15 minutes
DEFAULT_READINESS_MAX_AGE_MS: int = 2 * 3_600 * 1000    # 2 hours
DEFAULT_DRY_RUN_MAX_AGE_MS: int = 24 * 3_600 * 1000     # 24 hours
DEFAULT_TESTNET_MAX_AGE_MS: int = 2 * 3_600 * 1000      # 2 hours
DEFAULT_TESTNET_CLEAN_WINDOW_MS: int = 24 * 3_600 * 1000
DEFAULT_CLOCK_MAX_AGE_MS: int = 3 * 3_600 * 1000        # 3 hours
DEFAULT_DR_DRILL_MAX_AGE_MS: int = 24 * 3_600 * 1000    # 24 hours
DEFAULT_FUTURE_TOLERANCE_MS: int = 60 * 1000            # 60 seconds

# Pure-stdlib DR drill verifier constants (mirrors apex/dr_drill_verifier.py without importing apex.*)
DR_DRILL_SCHEMA: str = "apex.dr_drill.v2"
DR_DRILL_SAMPLE_NOW_MS: int = 1_796_083_200_000
DR_DRILL_IDS: tuple[str, ...] = (
    "DR1_MEV_STOLEN_OPERATOR_KEY",
    "DR2_MEV_GAS_REVERT_STORM",
    "DR3_MAINNET_FLASH_CRASH_PC_OFF",
    "DR4_MAINNET_WITHDRAWAL_FALSE_TRIP",
    "DR5_DUAL_HOST_DOUBLE_SPEND",
    "DR6_MAINNET_EXIT_LIQUIDITY_CRUNCH",
    "DR7_CARRY_FUNDING_FLIP_LEVERAGE",
    "DR8_THREE_PLANE_ISOLATION_BOUNDARY",
    "DR9_MEV_CORRUPT_BREAKER_STATE",
)
# R-043: DR1-DR9 score typed configuration (CONFIG_SCORED); these five run the real mainnet loop and carry runner on mocked venues.
DR_CONFIG_SCORED: str = "CONFIG_SCORED"
DR_BEHAVIOUR_EXERCISED: str = "BEHAVIOUR_EXERCISED"
DR_BEHAVIOUR_IDS: tuple[str, ...] = (
    "E03_FLATTEN_KEEPS_STOPS_AND_CLOSES_ON_A_FULL_DISK",
    "E04_SELF_DISARM_KEEPS_STOPS_WITH_POSITIONS_OPEN",
    "M1_HALT_AND_PHONE_GLOBAL_HALT_KEEP_THE_LIMITS",
    "R6_CARRY_JOURNAL_FULL_DISK_AND_LOCK_TAKEOVER",
    "R7_CARRY_RESTART_AFTER_BOOT_DRIFT_HOLDS",
)
DR_CODE_UNPINNED: str = "CODE_UNDER_TEST_UNPINNED"
_DR_SNAPSHOT_FIELDS: frozenset[str] = frozenset({
    "schema",
    "paper_shadow_only",
    "live_order_capable",
    "launch_date",
    "now_ms",
    "drill_count",
    "passed_count",
    "all_drills_passed",
    "failed_drills",
    "drills",
    "behaviour_drill_count",
    "behaviour_passed_count",
    "behaviour_drills",
    "code_under_test",
    "content_sha256",
})

# Statuses a testnet copy's last_run.json may carry for a healthy pass. "flattened" is a pass that closed the demo book.
ACTIVE_TESTNET_PASS_STATUSES: tuple[str, ...] = ("traded", "resized", "ok", "flattened")
PILOT_MAX_GROSS: Decimal = Decimal("2.0")                # mirrors the pilot's gross limit in apex/live/mainnet.py (read, never imported)
READINESS_STATE_BLOCKED: str = "BLOCKED_SYSTEM_FAULTS"
READINESS_STATE_ACCOUNT: str = "READY_FOR_OWNER_ACCOUNT_CONNECTION"
READINESS_STATE_GREEN: str = "ALL_GATES_GREEN"
PRE_ACCOUNT_DRY_RUN_DETAIL: str = (
    "Pre-account dry run fresh & 0 failed orders; connect real Hyperliquid address "
    "so dry run reads live per-coin leverage"
)
_DRY_RUN_NOT_OK_MSG: str = "dry_run.json ok is not true"

MIN_CAP_USD: Decimal = Decimal("100")
HARD_CAP_USD: Decimal = Decimal("250000")
MAX_DD_LIMIT: Decimal = Decimal("0.10")
MAX_DAY_LIMIT: Decimal = Decimal("0.03")
CAP_MATCH_TOL: Decimal = Decimal("0.000001")
CLOCK_SKEW_SOFT_S: Decimal = Decimal("5")
CLOCK_SKEW_HARD_S: Decimal = Decimal("10")

LAUNCH_LOCK_SCHEMA: str = "APEX_MEV_LAUNCH_LOCK_V2"
SEALED_EXECUTOR_BYTECODE_SHA256: str = (
    "776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642"
)
OFFLINE_SAMPLE_NOW_MS: int = 1_795_747_200_000          # 2026-11-27T02:40:00Z

# All 21 OMS switches in apex/live/oms_switches.py
ALL_OMS_SWITCHES: tuple[str, ...] = (
    "FRESH_MID",
    "EXIT_BAND",
    "FUNDING_STOP_BY_LEVERAGE",
    "TRANSFER_ADJUST",
    "FOREIGN_WATERMARK",
    "MARGIN_INCLUDE_ORDER",
    "SUBMIN_VENUE_SKIP",
    "FOREIGN_HALT_REDUCE",
    "STAGGER_FULL_PASS",
    "OWNED_RETRY",
    "PRUNE_ACCOUNTED_FILLS",
    "TESTNET_HALT_PER_ORDER",
    "CYCLE_ID_SUFFIX",
    "TURNOVER_ALLOW_EXITS",
    "FLATTEN_WITHOUT_HYPE",
    "BAK_TRIP_STICKY",
    "DAY_STOP_ACROSS_GAP",
    "CARRY_NET_CAPS",
    "STEPPED_REENTRY",
    "CANONICAL_SPOT_ONLY",
    "PARTIAL_ACCOUNT_READ",
)

# 18 critical production OMS switches required for Tuesday go-live sign-off
CRITICAL_OMS_SWITCHES: tuple[str, ...] = (
    "FRESH_MID",
    "EXIT_BAND",
    "FUNDING_STOP_BY_LEVERAGE",
    "TRANSFER_ADJUST",
    "FOREIGN_WATERMARK",
    "MARGIN_INCLUDE_ORDER",
    "SUBMIN_VENUE_SKIP",
    "OWNED_RETRY",
    "PRUNE_ACCOUNTED_FILLS",
    "CYCLE_ID_SUFFIX",
    "TURNOVER_ALLOW_EXITS",
    "FLATTEN_WITHOUT_HYPE",
    "BAK_TRIP_STICKY",
    "DAY_STOP_ACROSS_GAP",
    "CARRY_NET_CAPS",
    "STEPPED_REENTRY",
    "CANONICAL_SPOT_ONLY",
    "PARTIAL_ACCOUNT_READ",
)

OPTIONAL_OMS_SWITCHES: tuple[str, ...] = tuple(
    name for name in ALL_OMS_SWITCHES if name not in CRITICAL_OMS_SWITCHES
)

# The owner's launch posture (sign-off 2026-12-01, PR #424, docs/TUESDAY_GO_LIVE_RUNBOOK.md section 2.1): the 18 critical switches plus
# FOREIGN_HALT_REDUCE (drill DR5: a reduce-only pass after a foreign-fill HALT) ON; STAGGER_FULL_PASS (only while two armed hosts must
# coexist) and TESTNET_HALT_PER_ORDER (testnet only) OFF. The one list every readiness reader compares apex/live/oms_switches.py with
# (ops_go_live gate 2, app_stance_auditor, live_funding_readiness_verifier's tiers in tests). A switch arms nothing: mainnet trades only
# with the owner's state/mainnet/ARMED.
LAUNCH_POSTURE_ON: tuple[str, ...] = CRITICAL_OMS_SWITCHES + ("FOREIGN_HALT_REDUCE",)
LAUNCH_POSTURE_OFF: tuple[str, ...] = tuple(name for name in ALL_OMS_SWITCHES if name not in LAUNCH_POSTURE_ON)


def launch_posture_drift(switches: Mapping[str, Any]) -> dict[str, Any]:
    """How a parsed switch map ({name: bool}) differs from the owner's launch posture. A switch that is missing or not the literal True
    counts as not ON, so an unreadable file never reads as matching."""
    unexpected_on = [name for name in LAUNCH_POSTURE_OFF if switches.get(name) is True]
    unexpected_off = [name for name in LAUNCH_POSTURE_ON if switches.get(name) is not True]
    return {"matches": not unexpected_on and not unexpected_off, "unexpected_on": unexpected_on, "unexpected_off": unexpected_off}


PROTECTED_SWITCHES_NOTICE: str = (
    "apex/live/oms_switches.py is a protected Lane B file; it ships the owner's launch posture (sign-off 2026-12-01: 19 of 21 ON, "
    "STAGGER_FULL_PASS and TESTNET_HALT_PER_ORDER OFF), and changing any switch requires explicit owner sign-off. "
    "A switch arms nothing: mainnet trades only with the owner's state/mainnet/ARMED."
)

# Readiness items already evaluated by dedicated gates in Track 2
_DEDICATED_READINESS_KEYS: frozenset[str] = frozenset({
    "limits",
    "launcher",
    "dry_run",
    "testnet",
    "clock",
    "armed",
    "halt",
    "exch_stops",
})
_SYSTEM_READINESS_KEYS: frozenset[str] = frozenset({
    "account",
    "account_partial",
    "open_orders",
})
_TESTNET_THIN_BOOK_MARKERS: tuple[str, ...] = (
    "could not immediately match",
    "exceed maximum position size",
)

# Non-secret env variable allowlist for mev_bot/.env & mev_bot/env.example (all other keys, incl. *_KEY, skipped unread)
MEV_V22_ENV_KEYS: frozenset[str] = frozenset({
    "APEX_HYPEREVM_RPC_URLS",
    "APEX_MAX_ROLLING_REVERT_GAS_USD",
    "APEX_REVERT_WINDOW_S",
    "APEX_REVERT_COOLDOWN_S",
    "APEX_MIN_OPERATOR_HYPE",
    "APEX_MAX_BLOCK_AGE_S",
    "APEX_MAX_BLOCK_LAG",
    "APEX_SIM_CONCURRENCY",
    "APEX_MULTICALL_CHUNK",
    "APEX_LIQ_AT_RISK_HF",
    "APEX_LIQ_FULL_EVERY_MS",
})
_MEV_V22_NUMERIC_BOUNDS: dict[str, tuple[Decimal, Decimal, bool]] = {
    # key: (min_value, max_value, integer_only) — aligned with mev_bot/keeper_engine.mjs v2.2 loadConfig()
    "APEX_MAX_ROLLING_REVERT_GAS_USD": (Decimal("0"), Decimal("100000"), False),
    "APEX_REVERT_WINDOW_S": (Decimal("60"), Decimal("604800"), True),
    "APEX_REVERT_COOLDOWN_S": (Decimal("0"), Decimal("86400"), True),
    "APEX_MIN_OPERATOR_HYPE": (Decimal("0"), Decimal("1000000"), False),
    "APEX_MAX_BLOCK_AGE_S": (Decimal("1"), Decimal("600"), True),
    "APEX_MAX_BLOCK_LAG": (Decimal("0"), Decimal("100"), True),
    "APEX_SIM_CONCURRENCY": (Decimal("1"), Decimal("64"), True),
    "APEX_MULTICALL_CHUNK": (Decimal("10"), Decimal("1000"), True),
    "APEX_LIQ_AT_RISK_HF": (Decimal("1"), Decimal("3"), False),
    "APEX_LIQ_FULL_EVERY_MS": (Decimal("1000"), Decimal("3600000"), True),
}
_MEV_ENV_ALLOWLIST: frozenset[str] = frozenset({
    "APEX_HYPEREVM_RPC_URL",
    "APEX_EXECUTOR_ADDRESS",
    "APEX_MEV_LIVE_ARMED",
    "APEX_OWNER_ADDRESS",
    "APEX_TREASURY_ADDRESS",
    "APEX_DEPLOY_ARMED",
}) | MEV_V22_ENV_KEYS
MEV_ENV_ALLOWLIST: frozenset[str] = _MEV_ENV_ALLOWLIST
_PUBLIC_HYPEREVM_RPC_HOSTS: frozenset[str] = frozenset({
    "rpc.hyperliquid.xyz",
    "api.hyperliquid.xyz",
})

# Regex & validation guards
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MAX_TIMESTAMP_MS: int = 2**63 - 1
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_EXACT_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
_RUNNER_NAME_RE = re.compile(r"^[a-z0-9_]{1,40}$")
_LOOP_LOG_LINE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T[0-9:.]+(?:\+00:00|Z)?)\s+(\{.*\})\s*$")
_LOOP_LOG_TAIL_BYTES: int = 256 * 1024
_ETH_ADDR_EXACT_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_ZERO_ETH_ADDR = "0x" + ("0" * 40)
_ETH_ADDR_ANY_RE = re.compile(r"(?<![0-9a-fA-F])0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")
_HEX64_LITERAL_RE = re.compile(r"(?<![0-9a-fA-F])0x[0-9a-fA-F]{64}(?![0-9a-fA-F])")
_SECRET_LEAK_RES: tuple[re.Pattern[str], ...] = (
    _HEX64_LITERAL_RE,
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)
_PLACEHOLDER_RE = re.compile(
    r"(?:0xYOUR_[A-Z0-9_]*|\bYOUR_[A-Z0-9_]+|\bREPLACE_ME\b|\bCHANGE_?ME\b|\bPLACEHOLDER\b|\bDUMMY\b|\bREDACTED\b|<[A-Z0-9_ -]{3,}>)",
    re.IGNORECASE,
)
_PS1_ENV_ASSIGN_RE = re.compile(r"^\s*\$env:([A-Za-z0-9_]+)\s*=\s*(.*)$")
_PS1_GUARD_LINE_RE = re.compile(r"^\s*if\s*\(", re.IGNORECASE)
_RPC_SCHEME_RE = re.compile(r"^(?:https?|wss?)://([^/\s:?#]+)", re.IGNORECASE)

_FORBIDDEN_LOCK_NAMES: frozenset[str] = frozenset({
    ".env",
    "run.ps1",
    "arm.key",
    "viewers.json",
    "remote.json",
})
_FORBIDDEN_LOCK_SUFFIXES: frozenset[str] = frozenset({
    ".env",
    ".key",
    ".pem",
    ".p12",
    ".pfx",
})

_SNAPSHOT_FIELDS: frozenset[str] = frozenset({
    "schema",
    "paper_shadow_only",
    "live_order_capable",
    "three_plane_isolated",
    "now_ms",
    "now_utc",
    "overall_verdict",
    "summary",
    "track1_flashloan_mev",
    "track2_funded_mainnet",
    "tracks",
    "system_blockers",
    "owner_checklist",
    "content_sha256",
})


# ---------------------------------------------------------------------------
# Low-Level Deterministic Helpers (Decimal, Time, JSON, Privacy)
# ---------------------------------------------------------------------------

def _validate_clock(value: object, field_name: str, *, minimum: int = 0) -> int:
    if type(value) is not int or not (minimum <= value <= _MAX_TIMESTAMP_MS):
        raise ValueError(f"{field_name} must be an integer in [{minimum}, {_MAX_TIMESTAMP_MS}]")
    return value


def _ms_to_iso_utc(ms: int) -> str:
    dt = _EPOCH_UTC + timedelta(milliseconds=ms)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_to_ms(value: object) -> int | None:
    if type(value) is int:
        if 0 <= value <= _MAX_TIMESTAMP_MS:
            return value
        return None
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z") or raw.endswith("z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    delta = dt - _EPOCH_UTC
    ms = delta // timedelta(milliseconds=1)
    if not (0 <= ms <= _MAX_TIMESTAMP_MS):
        return None
    return int(ms)


def _to_finite_decimal(value: object) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    if not isinstance(value, (Decimal, int, float, str)):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite():
        return None
    return dec


def _json_decimal(value: object) -> str:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise TypeError(f"expected finite Decimal, got {type(value).__name__}")
    if value == 0:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _dec_str(value: Decimal, places: int | None = None) -> str:
    if not value.is_finite():
        raise ValueError("non-finite Decimal")
    if places is not None:
        q = Decimal(10) ** (-places)
        value = value.quantize(q, rounding=ROUND_HALF_UP)
    return _json_decimal(value)


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant rejected: {token}")


def _read_json_strict(path: Path) -> tuple[Any, str | None]:
    """Read JSON strictly rejecting NaN/Infinity constants and non-UTF8/corrupt payloads."""
    if not path.is_file():
        return None, "missing"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"unreadable ({type(exc).__name__})"
    try:
        parsed = json.loads(text, parse_constant=_reject_json_constant)
    except (ValueError, TypeError) as exc:
        return None, f"corrupt JSON ({str(exc)[:100]})"
    return parsed, None


def mask_eth_address(address: str) -> str:
    """Mask a 0x 40-hex address to 0x1234...abcd; returns empty string for empty input."""
    cleaned = str(address or "").strip()
    if not cleaned:
        return ""
    if _ETH_ADDR_EXACT_RE.fullmatch(cleaned):
        low = cleaned.lower()
        return f"{low[:6]}...{low[-4:]}"
    return sanitize_text(cleaned)


def sanitize_text(text: str, *, max_len: int = 320) -> str:
    """Mask any 0x40 addresses and redact accidental secret patterns in free text."""
    out = str(text or "")
    for pat in _SECRET_LEAK_RES:
        out = pat.sub("[REDACTED_SECRET]", out)
    out = _ETH_ADDR_ANY_RE.sub(lambda m: f"{m.group(0)[:6].lower()}...{m.group(0)[-4:].lower()}", out)
    if len(out) > max_len:
        out = out[: max_len - 3] + "..."
    return out


def _canonical_json(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
        default=_json_decimal,
    ).encode("ascii")


def _make_gate(
    *,
    gate_id: str,
    track: str,
    title: str,
    category: str,
    severity: str,
    ok: bool,
    detail: str,
    remediation: str = "",
) -> dict[str, Any]:
    if category not in VALID_CATEGORIES:
        raise ValueError(f"invalid gate category: {category}")
    return {
        "gate_id": gate_id,
        "track": track,
        "title": title,
        "category": category,
        "severity": severity,
        "ok": bool(ok),
        "detail": sanitize_text(detail),
        "remediation": sanitize_text(remediation),
    }


def _verdict_from_gates(gates: Sequence[Mapping[str, Any]]) -> str:
    if any(g["category"] == CATEGORY_SYSTEM_BLOCKER for g in gates):
        return VERDICT_BLOCKED_SYSTEM_FAULTS
    if any(g["category"] == CATEGORY_OWNER_ACTION for g in gates):
        return VERDICT_HOLD_OWNER_GATES
    return VERDICT_GO


def _safe_rel_path(repo_root: Path, rel: str) -> Path | None:
    if not isinstance(rel, str) or not rel.strip():
        return None
    norm = rel.strip()
    if "\\" in norm or norm.startswith("/") or ":" in norm:
        return None
    parts = norm.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None
    leaf = parts[-1].lower()
    if leaf in _FORBIDDEN_LOCK_NAMES or leaf.startswith(".env") or any(leaf.endswith(s) for s in _FORBIDDEN_LOCK_SUFFIXES):
        return None
    candidate = (repo_root / norm).resolve()
    try:
        candidate.relative_to(repo_root)
    except ValueError:
        return None
    return candidate


def _sha256_text_lf(path: Path) -> str:
    """SHA-256 of UTF-8 file with CRLF normalized to LF (matches mev_bot/verify_launch_lock.mjs)."""
    raw = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _unquote_env_value(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1].strip()
    if " #" in val:
        val = val.split(" #", 1)[0].strip()
    return val


def _is_non_zero_eth_addr(value: str) -> bool:
    return bool(_ETH_ADDR_EXACT_RE.fullmatch(value)) and value.lower() != _ZERO_ETH_ADDR


def _is_valid_rpc_url(value: str) -> bool:
    if not value or _PLACEHOLDER_RE.search(value):
        return False
    match = _RPC_SCHEME_RE.match(value)
    if not match:
        return False
    host = match.group(1).lower().rstrip(".")
    return bool(host)


def _is_private_rpc_url(value: str) -> bool:
    if not _is_valid_rpc_url(value):
        return False
    match = _RPC_SCHEME_RE.match(value)
    assert match is not None
    host = match.group(1).lower().rstrip(".")
    if not host or host in _PUBLIC_HYPEREVM_RPC_HOSTS:
        return False
    return True


def _validate_v22_numeric(key: str, val: str) -> bool:
    if not val:
        return True
    if _PLACEHOLDER_RE.search(val):
        return False
    dec = _to_finite_decimal(val)
    if dec is None:
        return False
    lo, hi, integer_only = _MEV_V22_NUMERIC_BOUNDS[key]
    if not (lo <= dec <= hi):
        return False
    if integer_only and dec != dec.to_integral_value():
        return False
    return True


def validate_mev_env_file(env_path: Path | str) -> dict[str, Any]:
    """Inspect a MEV .env or env.example file for non-secret v2.1/v2.2 readiness without storing any values."""
    path = Path(env_path)
    result: dict[str, Any] = {
        "env_exists": False,
        "private_rpc_configured": False,
        "rpc_urls_configured": False,
        "rpc_urls_count": 0,
        "executor_address_configured": False,
        "live_armed_flag": False,
        "owner_address_configured": False,
        "treasury_address_configured": False,
        "deploy_armed_flag": False,
        "v22_keys_present": [],
        "v22_profile_detected": False,
        "invalid_keys": [],
        "v22_config_valid": True,
    }
    if not path.is_file():
        return result
    result["env_exists"] = True
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return result

    single_rpc_private = False
    rpc_urls_seen_nonempty = False
    rpc_urls_valid_all = False
    rpc_urls_primary_private = False
    rpc_urls_count = 0
    v22_present: set[str] = set()
    invalid_keys: set[str] = set()

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, rhs = line.split("=", 1)
        key = key.strip()
        # Strictly ignore any key outside the non-secret allowlist (never inspect PRIVATE_KEY, *_KEY, etc.)
        if key not in _MEV_ENV_ALLOWLIST:
            continue
        val = _unquote_env_value(rhs)
        if key in MEV_V22_ENV_KEYS:
            v22_present.add(key)
        if key == "APEX_HYPEREVM_RPC_URL":
            single_rpc_private = _is_private_rpc_url(val)
        elif key == "APEX_HYPEREVM_RPC_URLS":
            parts = [p.strip() for p in val.split(",") if p.strip()]
            if parts:
                rpc_urls_seen_nonempty = True
                rpc_urls_count = len(parts)
                rpc_urls_valid_all = all(_is_valid_rpc_url(u) for u in parts)
                if not rpc_urls_valid_all:
                    invalid_keys.add(key)
                    rpc_urls_primary_private = False
                else:
                    invalid_keys.discard(key)
                    rpc_urls_primary_private = _is_private_rpc_url(parts[0])
            else:
                rpc_urls_seen_nonempty = False
                rpc_urls_count = 0
                rpc_urls_valid_all = False
                rpc_urls_primary_private = False
                invalid_keys.discard(key)
        elif key == "APEX_EXECUTOR_ADDRESS":
            result["executor_address_configured"] = _is_non_zero_eth_addr(val)
        elif key == "APEX_MEV_LIVE_ARMED":
            result["live_armed_flag"] = val.lower() in ("1", "true", "yes")
        elif key == "APEX_OWNER_ADDRESS":
            result["owner_address_configured"] = _is_non_zero_eth_addr(val)
        elif key == "APEX_TREASURY_ADDRESS":
            if not val:
                result["treasury_address_configured"] = False
                invalid_keys.discard(key)
            elif _is_non_zero_eth_addr(val):
                result["treasury_address_configured"] = True
                invalid_keys.discard(key)
            else:
                result["treasury_address_configured"] = False
                invalid_keys.add(key)
        elif key == "APEX_DEPLOY_ARMED":
            result["deploy_armed_flag"] = val.lower() in ("1", "true", "yes")
        elif key in _MEV_V22_NUMERIC_BOUNDS:
            if _validate_v22_numeric(key, val):
                invalid_keys.discard(key)
            else:
                invalid_keys.add(key)

    if rpc_urls_seen_nonempty:
        result["rpc_urls_count"] = rpc_urls_count
        result["rpc_urls_configured"] = rpc_urls_valid_all and rpc_urls_primary_private
        result["private_rpc_configured"] = result["rpc_urls_configured"]
    else:
        result["private_rpc_configured"] = single_rpc_private

    result["v22_keys_present"] = sorted(v22_present)
    result["v22_profile_detected"] = bool(v22_present)
    result["invalid_keys"] = sorted(invalid_keys)
    result["v22_config_valid"] = len(invalid_keys) == 0
    return result


def validate_mev_env_example(env_example_path: Path | str) -> dict[str, Any]:
    """Validate mev_bot/env.example (supports both v2.1 and v2.2 templates cleanly; ships disarmed)."""
    parsed = validate_mev_env_file(env_example_path)
    if not parsed["env_exists"]:
        return {
            "present": False,
            "version_profile": "missing",
            "ships_disarmed": True,
            "v22_keys_present": [],
            "invalid_keys": [],
            "ok": True,
        }
    ships_disarmed = (not parsed["live_armed_flag"]) and (not parsed["deploy_armed_flag"])
    ok = ships_disarmed and parsed["v22_config_valid"]
    return {
        "present": True,
        "version_profile": "v2.2" if parsed["v22_profile_detected"] else "v2.1",
        "ships_disarmed": ships_disarmed,
        "v22_keys_present": parsed["v22_keys_present"],
        "invalid_keys": parsed["invalid_keys"],
        "ok": ok,
    }


def _check_mev_env_booleans(env_path: Path) -> dict[str, Any]:
    """Inspect mev_bot/.env for non-secret boolean readiness flags & v2.2 validation without storing values."""
    return validate_mev_env_file(env_path)


def _check_launcher_ps1_booleans(launcher_path: Path) -> dict[str, bool]:
    """Check state/mainnet/run.ps1 existence & placeholder status (booleans only, never stores values)."""
    result: dict[str, bool] = {
        "exists": False,
        "has_placeholder": False,
        "address_configured": False,
        "agent_key_configured": False,
        "configured": False,
    }
    if not launcher_path.is_file():
        return result
    result["exists"] = True
    try:
        lines = launcher_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return result

    non_empty_code_lines = 0
    saw_address_assign = False
    saw_key_assign = False

    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        non_empty_code_lines += 1
        # Template guard line (`if ($env:HL_MAINNET_AGENT_KEY -like "*YOUR_*")`) is expected even when configured
        if _PS1_GUARD_LINE_RE.match(stripped) and "-like" in stripped.lower():
            continue
        assign_match = _PS1_ENV_ASSIGN_RE.match(stripped)
        if assign_match:
            var_name = assign_match.group(1).upper()
            val = _unquote_env_value(assign_match.group(2))
            has_ph = bool(_PLACEHOLDER_RE.search(val))
            if has_ph:
                result["has_placeholder"] = True
            if var_name == "HL_MAINNET_ADDRESS":
                saw_address_assign = True
                result["address_configured"] = bool(val) and not has_ph and _is_non_zero_eth_addr(val)
            elif var_name == "HL_MAINNET_AGENT_KEY":
                saw_key_assign = True
                # Only evaluate boolean presence & non-placeholder; NEVER inspect or store key text
                result["agent_key_configured"] = bool(val) and not has_ph
            continue
        if _PLACEHOLDER_RE.search(stripped):
            result["has_placeholder"] = True

    if non_empty_code_lines == 0:
        return result
    if result["has_placeholder"]:
        return result
    if saw_key_assign:
        address_ok = result["address_configured"] if saw_address_assign else True
        result["configured"] = result["agent_key_configured"] and address_ok
    else:
        result["configured"] = False
    return result


def _current_host_id() -> str:
    """Resolve host id matching apex/live/mainnet.py host_id() without importing socket or apex.*."""
    return str(os.environ.get("APEX_HOST_ID") or "").strip() or platform.node()


def _check_server_key_receipt(
    server_key_path: Path,
    cfg_data: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Validate state/mainnet/server_key.json booleans & host/agent binding (NEVER reads secrets)."""
    out: dict[str, Any] = {
        "exists": server_key_path.is_file(),
        "valid": False,
        "ok_flag": False,
        "agent_matches": False,
        "host_matches": False,
        "error": None,
    }
    if not out["exists"]:
        return out
    kdata, kerr = _read_json_strict(server_key_path)
    if kerr is not None or not isinstance(kdata, dict):
        out["error"] = f"state/mainnet/server_key.json {kerr or 'is not a JSON object'}"
        return out
    if kdata.get("ok") is not True:
        out["error"] = "state/mainnet/server_key.json ok is not true"
        return out
    out["ok_flag"] = True

    cfg_agent = str((cfg_data or {}).get("agent_address") or "").strip().lower()
    raw_rec_agent = kdata.get("agent_address")
    rec_agent = raw_rec_agent.strip().lower() if isinstance(raw_rec_agent, str) else ""
    if not cfg_agent or not rec_agent or not _is_non_zero_eth_addr(rec_agent) or rec_agent != cfg_agent:
        out["error"] = "state/mainnet/server_key.json agent_address does not match state/mainnet/config.json"
        return out
    out["agent_matches"] = True

    raw_host = kdata.get("host")
    rec_host = raw_host.strip() if isinstance(raw_host, str) else ""
    cur_host = _current_host_id()
    if not rec_host or not cur_host or rec_host != cur_host:
        out["error"] = (
            f"state/mainnet/server_key.json host {sanitize_text(rec_host or 'missing', max_len=64)!r} "
            f"does not match this host {sanitize_text(cur_host or 'unknown', max_len=64)!r}"
        )
        return out
    out["host_matches"] = True
    out["valid"] = True
    return out


def _validate_armed_receipt(
    armed_path: Path,
    *,
    now_ms: int,
    cfg_cap_dec: Decimal | None = None,
) -> dict[str, Any]:
    """Strictly validate state/mainnet/ARMED JSON receipt (rejects garbage, missing MAC/host/at; never leaks contents)."""
    present = armed_path.is_file()
    out: dict[str, Any] = {
        "present": present,
        "valid": False,
        "has_host": False,
        "has_mac": False,
        "error": None,
    }
    if not present:
        return out
    data, err = _read_json_strict(armed_path)
    if err is not None or not isinstance(data, dict):
        out["error"] = f"state/mainnet/ARMED is not a valid JSON arming receipt ({err or 'not a JSON object'})"
        return out

    raw_host = data.get("host")
    host_ok = isinstance(raw_host, str) and bool(raw_host.strip()) and len(raw_host.strip()) <= 128
    out["has_host"] = host_ok

    raw_mac = data.get("mac")
    mac_ok = isinstance(raw_mac, str) and bool(_SHA256_HEX_RE.fullmatch(raw_mac.strip().lower()))
    out["has_mac"] = mac_ok

    at_ms = _parse_iso_to_ms(data.get("at"))
    at_ok = at_ms is not None and at_ms <= now_ms + DEFAULT_FUTURE_TOLERANCE_MS

    errors: list[str] = []
    if not host_ok:
        errors.append("missing or invalid host field")
    if not mac_ok:
        errors.append("missing or invalid 64-hex mac field")
    if not at_ok:
        errors.append("missing or invalid/future at timestamp")

    if "cap_usd" in data and data.get("cap_usd") is not None:
        cap_dec = _to_finite_decimal(data.get("cap_usd"))
        if cap_dec is None or cap_dec < MIN_CAP_USD or cap_dec > HARD_CAP_USD:
            errors.append("cap_usd out of bounds or non-finite")
        elif cfg_cap_dec is not None and abs(cap_dec - cfg_cap_dec) > CAP_MATCH_TOL:
            errors.append("cap_usd does not match state/mainnet/config.json")

    if errors:
        out["error"] = f"state/mainnet/ARMED invalid receipt: {'; '.join(errors)}"
        return out
    out["valid"] = True
    return out


def _dr_no_address(value: object) -> bool:
    if type(value) is dict:
        return all(type(k) is str and not _ETH_ADDR_ANY_RE.search(k) and _dr_no_address(v) for k, v in value.items())
    if type(value) is list:
        return all(_dr_no_address(v) for v in value)
    if type(value) is str:
        return not _ETH_ADDR_ANY_RE.search(value)
    return value is None or type(value) in (bool, int)


_DR_PROVENANCE_FIELDS = frozenset({"provenance", "is_sample", "fixture"})
# The built-in CLI sample carries no source metadata and allows --now-ms overrides.
# Its drill outcomes are invariant to that clock and independently identify the sample.
_DR_BUILTIN_SAMPLE_DRILLS_SHA256 = "4c4d0d29a44f44b5c90688ac49013dde0fdf23d51869a6dfd89920b91c07c719"   # v2: the drills carry their evidence label


def _dr_drill_consistent(d: object, drill_id: str, evidence: str) -> bool:
    """Mirror of dr_drill_verifier._drill_consistent: its id and evidence label, PASS exactly when it has checks and all are ok."""
    if not isinstance(d, Mapping) or d.get("drill_id") != drill_id or d.get("evidence") != evidence:
        return False
    checks = d.get("checks")
    if type(checks) is not list or not all(isinstance(c, Mapping) and type(c.get("ok")) is bool for c in checks):
        return False
    passed = bool(checks) and all(c["ok"] for c in checks)
    return d.get("passed") is passed and d.get("status") == ("PASS" if passed else "FAIL")


def _dr_code_ok(code: object) -> bool:
    """Mirror of dr_drill_verifier._code_ok: the commit (40 hex or "unknown"), a dirty flag, and a SHA-256 (or null) per drilled file."""
    if not isinstance(code, Mapping) or set(code) != {"commit", "dirty", "files"} or type(code["dirty"]) is not bool:
        return False
    commit, files = code["commit"], code["files"]
    if not (commit == "unknown" or (type(commit) is str and re.fullmatch(r"[0-9a-f]{40}", commit))):
        return False
    return type(files) is dict and bool(files) and all(
        type(k) is str and (v is None or (type(v) is str and _SHA256_HEX_RE.fullmatch(v) is not None)) for k, v in files.items())


def _verify_dr_drill_snapshot_pure(snapshot: object) -> bool:
    """Pure-stdlib replica of apex.dr_drill_verifier.verify_dr_drill_snapshot (zero apex.* imports)."""
    try:
        if not isinstance(snapshot, Mapping) or set(snapshot) - _DR_PROVENANCE_FIELDS != _DR_SNAPSHOT_FIELDS:
            return False
        payload = dict(snapshot)
        claimed = payload.pop("content_sha256")
        if not isinstance(claimed, str) or not _SHA256_HEX_RE.fullmatch(claimed):
            return False
        if (
            payload["schema"] != DR_DRILL_SCHEMA
            or payload["paper_shadow_only"] is not True
            or payload["live_order_capable"] is not False
            or not _dr_no_address(payload)
        ):
            return False
        drills, exercised, code = payload["drills"], payload["behaviour_drills"], payload["code_under_test"]
        if (
            type(drills) is not list
            or len(drills) != len(DR_DRILL_IDS)
            or not all(_dr_drill_consistent(d, i, DR_CONFIG_SCORED) for d, i in zip(drills, DR_DRILL_IDS))
            or type(exercised) is not list
            or len(exercised) != len(DR_BEHAVIOUR_IDS)
            or not all(_dr_drill_consistent(d, i, DR_BEHAVIOUR_EXERCISED) for d, i in zip(exercised, DR_BEHAVIOUR_IDS))
            or not _dr_code_ok(code)
        ):
            return False
        config_failed = [d["drill_id"] for d in drills if not d["passed"]]
        failed = (config_failed + [d["drill_id"] for d in exercised if not d["passed"]]
                  + ([DR_CODE_UNPINNED] if code["commit"] == "unknown" else []))
        if (
            payload["failed_drills"] != failed
            or payload["all_drills_passed"] is not (not failed)
            or payload["drill_count"] != len(DR_DRILL_IDS)
            or payload["passed_count"] != len(drills) - len(config_failed)
            or payload["behaviour_drill_count"] != len(DR_BEHAVIOUR_IDS)
            or payload["behaviour_passed_count"] != sum(1 for d in exercised if d["passed"])
        ):
            return False
        recomputed = hashlib.sha256(_canonical_json(payload)).hexdigest()
        return hmac.compare_digest(claimed, recomputed)
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        return False


def _evaluate_dr_drill_file(
    dr_path: Path,
    *,
    now_ms: int,
    dr_max_age_ms: int = DEFAULT_DR_DRILL_MAX_AGE_MS,
) -> tuple[bool, str, dict[str, Any]]:
    """Verify state/dr_drill.json: valid seal, fresh (<24h), live (not sample), all 9 drills PASS."""
    summary: dict[str, Any] = {
        "present": dr_path.is_file(),
        "verified": False,
        "fresh": False,
        "is_sample": False,
        "drill_count": 0,
        "passed_count": 0,
        "behaviour_drill_count": 0,
        "behaviour_passed_count": 0,
        "code_commit": None,
        "code_dirty": None,
        "all_drills_passed": False,
        "age_h": None,
        "ok": False,
    }
    if not summary["present"]:
        return (
            False,
            "state/dr_drill.json missing (run `python -m apex.dr_drill_verifier --fixtures ... --now-ms <live_ms> --out state/dr_drill.json`)",
            summary,
        )
    data, err = _read_json_strict(dr_path)
    if err is not None or not isinstance(data, dict):
        return False, f"state/dr_drill.json {err or 'is not a JSON object'}", summary
    if not _verify_dr_drill_snapshot_pure(data):
        return False, "state/dr_drill.json failed schema, 9+5-drill, evidence-label, address-safety, or SHA-256 verification", summary
    summary["verified"] = True
    summary["drill_count"] = int(data["drill_count"])
    summary["passed_count"] = int(data["passed_count"])
    summary["behaviour_drill_count"] = int(data["behaviour_drill_count"])
    summary["behaviour_passed_count"] = int(data["behaviour_passed_count"])
    summary["code_commit"] = str(data["code_under_test"]["commit"])
    summary["code_dirty"] = bool(data["code_under_test"]["dirty"])
    summary["all_drills_passed"] = bool(data["all_drills_passed"])

    snap_now = data.get("now_ms")
    if type(snap_now) is not int or snap_now < 0 or snap_now > _MAX_TIMESTAMP_MS:
        return False, "state/dr_drill.json has invalid now_ms", summary
    provenance = data.get("provenance")
    if (
        snap_now == DR_DRILL_SAMPLE_NOW_MS
        or hashlib.sha256(_canonical_json(data["drills"])).hexdigest() == _DR_BUILTIN_SAMPLE_DRILLS_SHA256
        or ("provenance" in data and provenance != "live")
        or ("is_sample" in data and data["is_sample"] is not False)
        or ("fixture" in data and data["fixture"] is not False)
    ):
        summary["is_sample"] = True
        return False, "state/dr_drill.json has sample or unverified fixture provenance; run live DR drills", summary
    if snap_now > now_ms + DEFAULT_FUTURE_TOLERANCE_MS:
        return False, "state/dr_drill.json timestamp is in the future", summary
    age_ms = max(0, now_ms - snap_now)
    age_h = Decimal(age_ms) / Decimal("3600000")
    summary["age_h"] = _dec_str(age_h, 2)
    if age_ms > dr_max_age_ms:
        return (
            False,
            f"state/dr_drill.json stale ({summary['age_h']}h > {_dec_str(Decimal(dr_max_age_ms) / Decimal('3600000'), 2)}h)",
            summary,
        )
    summary["fresh"] = True
    if summary["drill_count"] != len(DR_DRILL_IDS) or not summary["all_drills_passed"]:
        failed = [sanitize_text(str(x), max_len=56) for x in (data.get("failed_drills") or [])[:15]]
        return (
            False,
            f"DR drills incomplete/failed ({summary['passed_count']}/{len(DR_DRILL_IDS)} config scored, "
            f"{summary['behaviour_passed_count']}/{len(DR_BEHAVIOUR_IDS)} behaviour exercised; failed={','.join(failed) or 'unknown'})",
            summary,
        )
    summary["ok"] = True
    return (
        True,
        f"{summary['passed_count']}/{len(DR_DRILL_IDS)} DR drills config scored (typed values) and "
        f"{summary['behaviour_passed_count']}/{len(DR_BEHAVIOUR_IDS)} behaviour drills exercised the code at "
        f"{summary['code_commit'][:12]}{' (dirty)' if summary['code_dirty'] else ''} ({summary['age_h']}h old, live fixture)",
        summary,
    )


# ---------------------------------------------------------------------------
# Pure AST OMS Switches Auditor (ZERO Runtime Import of apex.live)
# ---------------------------------------------------------------------------

def audit_oms_switches_ast(oms_switches_path: Path | str) -> dict[str, Any]:
    """Audit all 21 switches in `apex/live/oms_switches.py` using pure `ast.parse` only."""
    path = Path(oms_switches_path)
    if not path.is_file():
        return {
            "ok": False,
            "file_present": False,
            "parse_error": "apex/live/oms_switches.py not found",
            "total_expected": len(ALL_OMS_SWITCHES),
            "total_found": 0,
            "switches": {},
            "missing_switches": list(ALL_OMS_SWITCHES),
            "invalid_type_switches": [],
            "extra_switches": [],
            "critical_enabled": [],
            "critical_disabled": list(CRITICAL_OMS_SWITCHES),
            "optional_enabled": [],
            "optional_disabled": list(OPTIONAL_OMS_SWITCHES),
            "dependency_violations": [],
            "launch_posture": launch_posture_drift({}),
            "protected_file_notice": PROTECTED_SWITCHES_NOTICE,
        }

    try:
        source = path.read_text(encoding="utf-8")
    except OSError as exc:
        return {
            "ok": False,
            "file_present": True,
            "parse_error": f"unreadable ({type(exc).__name__})",
            "total_expected": len(ALL_OMS_SWITCHES),
            "total_found": 0,
            "switches": {},
            "missing_switches": list(ALL_OMS_SWITCHES),
            "invalid_type_switches": [],
            "extra_switches": [],
            "critical_enabled": [],
            "critical_disabled": list(CRITICAL_OMS_SWITCHES),
            "optional_enabled": [],
            "optional_disabled": list(OPTIONAL_OMS_SWITCHES),
            "dependency_violations": [],
            "launch_posture": launch_posture_drift({}),
            "protected_file_notice": PROTECTED_SWITCHES_NOTICE,
        }

    try:
        tree = ast.parse(source, filename="apex/live/oms_switches.py")
    except SyntaxError as exc:
        return {
            "ok": False,
            "file_present": True,
            "parse_error": f"syntax error at line {exc.lineno or 0}: {exc.msg}",
            "total_expected": len(ALL_OMS_SWITCHES),
            "total_found": 0,
            "switches": {},
            "missing_switches": list(ALL_OMS_SWITCHES),
            "invalid_type_switches": [],
            "extra_switches": [],
            "critical_enabled": [],
            "critical_disabled": list(CRITICAL_OMS_SWITCHES),
            "optional_enabled": [],
            "optional_disabled": list(OPTIONAL_OMS_SWITCHES),
            "dependency_violations": [],
            "launch_posture": launch_posture_drift({}),
            "protected_file_notice": PROTECTED_SWITCHES_NOTICE,
        }

    expected_set = set(ALL_OMS_SWITCHES)
    bool_assignments: dict[str, bool] = {}
    invalid_type_switches: list[str] = []

    for stmt in tree.body:
        names: list[str] = []
        val_node: ast.AST | None = None
        if isinstance(stmt, ast.Assign):
            names = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
            val_node = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            names = [stmt.target.id]
            val_node = stmt.value
        for name in names:
            is_bool_const = isinstance(val_node, ast.Constant) and type(val_node.value) is bool
            if is_bool_const:
                bool_assignments[name] = bool(val_node.value)  # type: ignore[union-attr]
            elif name in expected_set:
                invalid_type_switches.append(name)

    invalid_sorted = sorted(set(invalid_type_switches))
    missing = [name for name in ALL_OMS_SWITCHES if name not in bool_assignments and name not in invalid_sorted]
    extra = sorted(name for name in bool_assignments if name not in expected_set)

    ordered_switches = {name: bool_assignments[name] for name in ALL_OMS_SWITCHES if name in bool_assignments}
    critical_enabled = [name for name in CRITICAL_OMS_SWITCHES if ordered_switches.get(name) is True]
    critical_disabled = [name for name in CRITICAL_OMS_SWITCHES if ordered_switches.get(name) is not True]
    optional_enabled = [name for name in OPTIONAL_OMS_SWITCHES if ordered_switches.get(name) is True]
    optional_disabled = [name for name in OPTIONAL_OMS_SWITCHES if ordered_switches.get(name) is not True]

    dependency_violations: list[str] = []
    if ordered_switches.get("DAY_STOP_ACROSS_GAP") is True and ordered_switches.get("TRANSFER_ADJUST") is not True:
        dependency_violations.append(
            "DAY_STOP_ACROSS_GAP is enabled while TRANSFER_ADJUST is disabled (withdrawals across gaps would falsely trip day stop)"
        )

    structural_ok = not missing and not invalid_sorted and not dependency_violations
    return {
        "ok": structural_ok,
        "file_present": True,
        "parse_error": None,
        "total_expected": len(ALL_OMS_SWITCHES),
        "total_found": len(ordered_switches),
        "switches": ordered_switches,
        "missing_switches": missing,
        "invalid_type_switches": invalid_sorted,
        "extra_switches": extra,
        "critical_enabled": critical_enabled,
        "critical_disabled": critical_disabled,
        "optional_enabled": optional_enabled,
        "optional_disabled": optional_disabled,
        "dependency_violations": dependency_violations,
        "launch_posture": launch_posture_drift(ordered_switches),
        "protected_file_notice": PROTECTED_SWITCHES_NOTICE,
    }


# ---------------------------------------------------------------------------
# Track 1: Zero-Capital Flash-Loan MEV Kit Verifier
# ---------------------------------------------------------------------------

def _check_unpinned_mev_deps(pkg_path: Path) -> list[str]:
    parsed, err = _read_json_strict(pkg_path)
    if err or not isinstance(parsed, dict):
        return [f"package.json unreadable: {err}"]
    bad: list[str] = []
    for section in ("dependencies", "devDependencies"):
        deps = parsed.get(section)
        if not isinstance(deps, dict):
            continue
        for name, spec in sorted(deps.items()):
            if not _EXACT_SEMVER_RE.fullmatch(str(spec)):
                bad.append(f"{name}@{spec}")
    return bad


_DEFAULT_SEALED_BYTECODE: Any = object()


def check_mev_launch_lock(
    repo_root: Path | str,
    *,
    expected_sealed_bytecode_sha256: Any = _DEFAULT_SEALED_BYTECODE,
) -> dict[str, Any]:
    """Independently verify mev_bot/launch_lock.json integrity and expectedBytecodeSha256 seal.

    By default validates `expectedBytecodeSha256 == SEALED_EXECUTOR_BYTECODE_SHA256`
    (`776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642`). Pass
    `expected_sealed_bytecode_sha256=None` only for synthetic test fixtures that compile
    placeholder bytecode; `matches_sealed_bytecode` always reports equality against the
    sealed production hash.
    """
    if expected_sealed_bytecode_sha256 is _DEFAULT_SEALED_BYTECODE:
        expected_sealed_bytecode_sha256 = SEALED_EXECUTOR_BYTECODE_SHA256
    root = Path(repo_root).resolve()
    lock_path = root / "mev_bot" / "launch_lock.json"

    lock_errors: list[str] = []
    missing_files: list[str] = []
    mismatched_files: list[str] = []
    expected_bytecode_sha256: str | None = None
    lock_schema: str | None = None
    lock_owner: str | None = None
    sealed_at_utc: str | None = None
    expected_file_count = 0
    verified_file_count = 0

    lock_data, lock_err = _read_json_strict(lock_path)
    if lock_err is not None or not isinstance(lock_data, dict):
        lock_errors.append(f"mev_bot/launch_lock.json {lock_err or 'is not a JSON object'}")
    else:
        lock_schema = str(lock_data.get("schema") or "")
        lock_owner = str(lock_data.get("owner") or "")
        sealed_at_utc = str(lock_data.get("sealedAtUtc") or "") or None
        if lock_schema != LAUNCH_LOCK_SCHEMA:
            lock_errors.append(f"unexpected launch lock schema: {lock_schema!r} (expected {LAUNCH_LOCK_SCHEMA!r})")

        raw_bc = lock_data.get("expectedBytecodeSha256")
        if isinstance(raw_bc, str) and _SHA256_HEX_RE.fullmatch(raw_bc.lower()):
            expected_bytecode_sha256 = raw_bc.lower()
            if expected_sealed_bytecode_sha256 is not None:
                pinned = expected_sealed_bytecode_sha256.strip().lower()
                if not hmac.compare_digest(expected_bytecode_sha256, pinned):
                    lock_errors.append(
                        f"BYTECODE_SEAL_MISMATCH: expectedBytecodeSha256 ({expected_bytecode_sha256[:12]}) "
                        f"!= pinned ({pinned[:12]})"
                    )
        else:
            lock_errors.append("launch_lock.json missing valid 64-hex expectedBytecodeSha256")

        files_map = lock_data.get("files")
        if not isinstance(files_map, dict) or not files_map:
            lock_errors.append("launch_lock.json contains zero locked files")
        else:
            expected_file_count = len(files_map)
            declared_count = lock_data.get("lockedFileCount")
            if declared_count is not None and (type(declared_count) is not int or declared_count != expected_file_count):
                lock_errors.append(
                    f"lockedFileCount ({declared_count}) does not match files count ({expected_file_count})"
                )

            for rel, expected_hash in sorted(files_map.items()):
                if not isinstance(expected_hash, str) or not _SHA256_HEX_RE.fullmatch(expected_hash.lower()):
                    lock_errors.append(f"INVALID_HASH_FORMAT: {rel}")
                    mismatched_files.append(str(rel))
                    continue
                target = _safe_rel_path(root, str(rel))
                if target is None:
                    lock_errors.append(f"UNSAFE_PATH: {rel}")
                    mismatched_files.append(str(rel))
                    continue
                if not target.is_file():
                    missing_files.append(str(rel))
                    lock_errors.append(f"MISSING: {rel}")
                    continue
                try:
                    actual_hash = _sha256_text_lf(target)
                except (OSError, UnicodeDecodeError) as exc:
                    mismatched_files.append(str(rel))
                    lock_errors.append(f"UNREADABLE: {rel} ({type(exc).__name__})")
                    continue
                if not hmac.compare_digest(actual_hash, expected_hash.lower()):
                    mismatched_files.append(str(rel))
                    lock_errors.append(
                        f"HASH_MISMATCH: {rel} (expected {expected_hash.lower()[:12]}, got {actual_hash[:12]})"
                    )
                else:
                    verified_file_count += 1

            if "mev_bot/package.json" in files_map and (root / "mev_bot" / "package.json").is_file():
                unpinned = _check_unpinned_mev_deps(root / "mev_bot" / "package.json")
                if unpinned:
                    lock_errors.append(f"UNPINNED_DEPENDENCIES: {', '.join(unpinned)}")

    matches_sealed = bool(
        expected_bytecode_sha256 is not None
        and hmac.compare_digest(expected_bytecode_sha256, SEALED_EXECUTOR_BYTECODE_SHA256)
    )
    lock_ok = len(lock_errors) == 0 and expected_file_count > 0
    return {
        "present": lock_path.is_file(),
        "schema": lock_schema,
        "owner": lock_owner,
        "sealed_at_utc": sealed_at_utc,
        "expected_file_count": expected_file_count,
        "verified_file_count": verified_file_count,
        "missing_files": sorted(missing_files),
        "mismatched_files": sorted(mismatched_files),
        "expected_bytecode_sha256": expected_bytecode_sha256,
        "matches_sealed_bytecode": matches_sealed,
        "ok": lock_ok,
        "errors": [sanitize_text(e) for e in lock_errors],
    }


def evaluate_mev_track(
    repo_root: Path | str,
    *,
    now_ms: int,
    keeper_max_age_ms: int = DEFAULT_KEEPER_MAX_AGE_MS,
    expected_sealed_bytecode_sha256: Any = _DEFAULT_SEALED_BYTECODE,
) -> dict[str, Any]:
    """Evaluate Track 1 (Zero-Capital Flash-Loan MEV Kit) readiness fail-closed."""
    if expected_sealed_bytecode_sha256 is _DEFAULT_SEALED_BYTECODE:
        expected_sealed_bytecode_sha256 = SEALED_EXECUTOR_BYTECODE_SHA256
    root = Path(repo_root).resolve()
    now_ms = _validate_clock(now_ms, "now_ms")
    keeper_max_age_ms = _validate_clock(keeper_max_age_ms, "keeper_max_age_ms", minimum=1)

    gates: list[dict[str, Any]] = []
    artifact_path = root / "mev_bot" / "artifacts" / "ApexAtomicFlashExecutor.json"
    halt_path = root / "state" / "paper" / "mev_bot" / "HALT"
    keeper_path = root / "state" / "paper" / "mev_bot" / "keeper_status.json"
    env_path = root / "mev_bot" / ".env"
    env_example_path = root / "mev_bot" / "env.example"

    # 1. Launch lock manifest + independent SHA-256 verification of every listed file
    launch_lock = check_mev_launch_lock(
        root,
        expected_sealed_bytecode_sha256=expected_sealed_bytecode_sha256,
    )
    lock_ok = bool(launch_lock["ok"])
    lock_errors = launch_lock["errors"]
    expected_bytecode_sha256 = launch_lock["expected_bytecode_sha256"]
    expected_file_count = launch_lock["expected_file_count"]
    verified_file_count = launch_lock["verified_file_count"]

    gates.append(
        _make_gate(
            gate_id="mev_launch_lock_integrity",
            track="track1_flashloan_mev",
            title="MEV launch_lock.json source integrity",
            category=CATEGORY_SYSTEM_OK if lock_ok else CATEGORY_SYSTEM_BLOCKER,
            severity=SEVERITY_OK if lock_ok else SEVERITY_CRIT,
            ok=lock_ok,
            detail=(
                f"{verified_file_count}/{expected_file_count} sealed MEV files verified"
                if lock_ok
                else f"Launch lock verification failed ({len(lock_errors)} error(s)): {'; '.join(lock_errors[:3])}"
            ),
            remediation="" if lock_ok else "Restore tampered/missing MEV kit files or obtain explicit owner reseal.",
        )
    )

    # 2. Compiled bytecode SHA-256 verification (fail-closed CRIT on missing or mismatch)
    artifact_present = artifact_path.is_file()
    actual_bytecode_sha256: str | None = None
    compiler_version: str | None = None
    deployed_bytecode_bytes: int | None = None
    bytecode_error: str | None = None

    if not expected_bytecode_sha256:
        bytecode_error = "expectedBytecodeSha256 missing from mev_bot/launch_lock.json"
    elif not artifact_present:
        bytecode_error = "missing compiled artifact mev_bot/artifacts/ApexAtomicFlashExecutor.json"
    else:
        art_data, art_err = _read_json_strict(artifact_path)
        if art_err is not None or not isinstance(art_data, dict):
            bytecode_error = f"compiled artifact {art_err or 'is not a JSON object'}"
        else:
            raw_bytecode = art_data.get("bytecode")
            compiler_version = str(art_data.get("compilerVersion") or "") or None
            if type(art_data.get("deployedBytecodeBytes")) is int:
                deployed_bytecode_bytes = art_data["deployedBytecodeBytes"]
            if not isinstance(raw_bytecode, str) or not raw_bytecode.startswith("0x") or len(raw_bytecode) <= 2:
                bytecode_error = "compiled artifact missing valid 0x bytecode string"
            else:
                actual_bytecode_sha256 = hashlib.sha256(raw_bytecode.encode("utf-8")).hexdigest()
                declared_art_sha = art_data.get("bytecodeSha256")
                if (
                    isinstance(declared_art_sha, str)
                    and declared_art_sha.strip()
                    and not hmac.compare_digest(actual_bytecode_sha256, declared_art_sha.strip().lower())
                ):
                    bytecode_error = "artifact self-reported bytecodeSha256 disagrees with computed bytecode hash"
                elif not hmac.compare_digest(actual_bytecode_sha256, expected_bytecode_sha256):
                    bytecode_error = (
                        f"bytecode SHA-256 mismatch (expected {expected_bytecode_sha256[:12]}, "
                        f"got {actual_bytecode_sha256[:12]})"
                    )

    bytecode_ok = bytecode_error is None
    gates.append(
        _make_gate(
            gate_id="mev_compiled_bytecode_integrity",
            track="track1_flashloan_mev",
            title="ApexAtomicFlashExecutor compiled bytecode SHA-256",
            category=CATEGORY_SYSTEM_OK if bytecode_ok else CATEGORY_SYSTEM_BLOCKER,
            severity=SEVERITY_OK if bytecode_ok else SEVERITY_CRIT,
            ok=bytecode_ok,
            detail=(
                f"Compiled bytecode matches launch_lock.json ({actual_bytecode_sha256[:16]}...)"
                if bytecode_ok and actual_bytecode_sha256
                else f"Bytecode integrity failure: {bytecode_error}"
            ),
            remediation=(
                ""
                if bytecode_ok
                else "Compile with pinned solc (`npm run compile` in mev_bot/) and verify against mev_bot/launch_lock.json."
            ),
        )
    )

    # 3. MEV circuit-breaker HALT flag presence
    halt_present = halt_path.exists()
    gates.append(
        _make_gate(
            gate_id="mev_halt_flag",
            track="track1_flashloan_mev",
            title="MEV circuit-breaker HALT clear",
            category=CATEGORY_SYSTEM_BLOCKER if halt_present else CATEGORY_SYSTEM_OK,
            severity=SEVERITY_CRIT if halt_present else SEVERITY_OK,
            ok=not halt_present,
            detail=(
                "state/paper/mev_bot/HALT is present (circuit breaker tripped or manual halt active)"
                if halt_present
                else "No state/paper/mev_bot/HALT file present"
            ),
            remediation=(
                "Investigate revert/gas cause in state/paper/mev_bot/ and remove HALT only after owner approval."
                if halt_present
                else ""
            ),
        )
    )

    # 4. Keeper status freshness & metrics (gracefully MISSING/WARN if not yet run)
    keeper_summary: dict[str, Any] = {
        "present": keeper_path.is_file(),
        "status": "MISSING",
        "as_of_utc": None,
        "age_ms": None,
        "age_s": None,
        "stale": None,
        "mode": None,
        "executor_masked": None,
        "virtual_executor": None,
        "armed": None,
        "breaker_tripped": False,
        "breaker_corrupt": False,
        "breaker_cooldown": False,
        "last_block": None,
        "scans": None,
        "pools_count": None,
        "daily_gas_hype": None,
        "would_capture_usd": None,
    }
    if not keeper_path.is_file():
        gates.append(
            _make_gate(
                gate_id="mev_keeper_status",
                track="track1_flashloan_mev",
                title="MEV keeper telemetry status",
                category=CATEGORY_SYSTEM_OK,
                severity=SEVERITY_WARN,
                ok=True,
                detail="state/paper/mev_bot/keeper_status.json MISSING (keeper has not run yet)",
                remediation="Run dry-run keeper soak to populate keeper_status.json before live arming.",
            )
        )
    else:
        kdata, kerr = _read_json_strict(keeper_path)
        if kerr is not None or not isinstance(kdata, dict):
            keeper_summary["status"] = "CORRUPT"
            gates.append(
                _make_gate(
                    gate_id="mev_keeper_status",
                    track="track1_flashloan_mev",
                    title="MEV keeper telemetry status",
                    category=CATEGORY_SYSTEM_BLOCKER,
                    severity=SEVERITY_CRIT,
                    ok=False,
                    detail=f"state/paper/mev_bot/keeper_status.json {kerr or 'is not a JSON object'}",
                    remediation="Inspect or regenerate state/paper/mev_bot/keeper_status.json.",
                )
            )
        else:
            ts_ms = _parse_iso_to_ms(kdata.get("asOfUtc"))
            if ts_ms is None:
                ts_ms = _parse_iso_to_ms(kdata.get("timestamp_ms"))
            raw_breaker = kdata.get("breaker")
            breaker = raw_breaker if isinstance(raw_breaker, dict) else {}
            breaker_detail = kdata.get("breakerDetail") if isinstance(kdata.get("breakerDetail"), dict) else {}
            breaker_str = raw_breaker.strip() if isinstance(raw_breaker, str) else ""
            breaker_cooldown = (
                bool(breaker_detail.get("cooldownUntilUtc"))
                or breaker_str.upper().startswith("REVERT_COOLDOWN")
            )
            breaker_corrupt = bool(
                breaker.get("corrupt")
                or breaker_detail.get("corrupt")
                or breaker_str.upper().startswith("BREAKER_STATE_CORRUPT")
            )
            breaker_str_tripped = bool(
                breaker_str
                and breaker_str.upper() != "OK"
                and not breaker_str.upper().startswith("REVERT_COOLDOWN")
            )
            breaker_tripped = bool(
                breaker.get("tripped")
                or breaker.get("halted")
                or breaker_detail.get("tripped")
                or breaker_corrupt
                or breaker_str_tripped
            )
            totals = kdata.get("totals") if isinstance(kdata.get("totals"), dict) else {}
            daily_gas = _to_finite_decimal(kdata.get("dailyGasHype"))
            would_cap = _to_finite_decimal(totals.get("wouldCaptureUsd"))
            pools = kdata.get("pools")

            keeper_summary.update({
                "as_of_utc": sanitize_text(str(kdata.get("asOfUtc") or ""), max_len=64) or None,
                "mode": sanitize_text(str(kdata.get("mode") or ""), max_len=64) or None,
                "executor_masked": mask_eth_address(str(kdata.get("executor") or "")) or None,
                "virtual_executor": bool(kdata.get("virtualExecutor")) if "virtualExecutor" in kdata else None,
                "armed": bool(kdata.get("armed")) if "armed" in kdata else None,
                "breaker_tripped": breaker_tripped,
                "breaker_corrupt": breaker_corrupt,
                "breaker_cooldown": breaker_cooldown,
                "last_block": kdata["lastBlock"] if type(kdata.get("lastBlock")) is int else None,
                "scans": kdata["scans"] if type(kdata.get("scans")) is int else None,
                "pools_count": len(pools) if isinstance(pools, list) else None,
                "daily_gas_hype": _dec_str(daily_gas, 6) if daily_gas is not None else None,
                "would_capture_usd": _dec_str(would_cap, 2) if would_cap is not None else None,
            })

            if ts_ms is None or ts_ms > now_ms + DEFAULT_FUTURE_TOLERANCE_MS:
                keeper_summary["status"] = "INVALID_TIMESTAMP"
                gates.append(
                    _make_gate(
                        gate_id="mev_keeper_status",
                        track="track1_flashloan_mev",
                        title="MEV keeper telemetry status",
                        category=CATEGORY_SYSTEM_BLOCKER,
                        severity=SEVERITY_CRIT,
                        ok=False,
                        detail="keeper_status.json has missing or future timestamp",
                        remediation="Verify host clock and restart dry-run keeper.",
                    )
                )
            else:
                age_ms = max(0, now_ms - ts_ms)
                stale = age_ms > keeper_max_age_ms
                age_s = Decimal(age_ms) / Decimal("1000")
                keeper_summary["age_ms"] = age_ms
                keeper_summary["age_s"] = _dec_str(age_s, 1)
                keeper_summary["stale"] = stale

                if breaker_tripped:
                    keeper_summary["status"] = "BREAKER_CORRUPT" if breaker_corrupt else "BREAKER_TRIPPED"
                    gates.append(
                        _make_gate(
                            gate_id="mev_keeper_status",
                            track="track1_flashloan_mev",
                            title="MEV keeper telemetry status",
                            category=CATEGORY_SYSTEM_BLOCKER,
                            severity=SEVERITY_CRIT,
                            ok=False,
                            detail=(
                                "MEV keeper reports CORRUPT breaker_state.json (fail-closed HALT)"
                                if breaker_corrupt
                                else "MEV keeper circuit breaker reports tripped state"
                            ),
                            remediation=(
                                "Inspect/repair or remove state/paper/mev_bot/breaker_state.json and delete HALT before resuming."
                                if breaker_corrupt
                                else "Resolve on-chain revert/gas breaker trip before arming."
                            ),
                        )
                    )
                elif stale:
                    keeper_summary["status"] = "STALE"
                    gates.append(
                        _make_gate(
                            gate_id="mev_keeper_status",
                            track="track1_flashloan_mev",
                            title="MEV keeper telemetry status",
                            category=CATEGORY_SYSTEM_OK,
                            severity=SEVERITY_WARN,
                            ok=True,
                            detail=f"keeper_status.json is stale ({_dec_str(age_s, 1)}s old > {keeper_max_age_ms // 1000}s)",
                            remediation="Run a fresh dry-run keeper pass before Tuesday go-live.",
                        )
                    )
                elif breaker_cooldown:
                    keeper_summary["status"] = "BREAKER_COOLDOWN"
                    gates.append(
                        _make_gate(
                            gate_id="mev_keeper_status",
                            track="track1_flashloan_mev",
                            title="MEV keeper telemetry status",
                            category=CATEGORY_SYSTEM_OK,
                            severity=SEVERITY_WARN,
                            ok=True,
                            detail=(
                                f"Fresh keeper status ({_dec_str(age_s, 1)}s old); "
                                "MEV breaker in temporary revert COOLDOWN pause"
                            ),
                            remediation="Wait for revert cooldown to expire and verify rolling 1h revert gas remains below cap.",
                        )
                    )
                else:
                    keeper_summary["status"] = "FRESH"
                    gates.append(
                        _make_gate(
                            gate_id="mev_keeper_status",
                            track="track1_flashloan_mev",
                            title="MEV keeper telemetry status",
                            category=CATEGORY_SYSTEM_OK,
                            severity=SEVERITY_OK,
                            ok=True,
                            detail=(
                                f"Fresh keeper status ({_dec_str(age_s, 1)}s old, "
                                f"scans={keeper_summary['scans']}, pools={keeper_summary['pools_count']})"
                            ),
                        )
                    )

    # 5. mev_bot/.env & mev_bot/env.example existence, v2.1/v2.2 guardrails & non-secret checklist
    env_checklist = _check_mev_env_booleans(env_path)
    env_example = validate_mev_env_example(env_example_path)
    gates.append(
        _make_gate(
            gate_id="mev_env_file",
            track="track1_flashloan_mev",
            title="mev_bot/.env file present",
            category=CATEGORY_SYSTEM_OK if env_checklist["env_exists"] else CATEGORY_OWNER_ACTION,
            severity=SEVERITY_OK if env_checklist["env_exists"] else SEVERITY_WARN,
            ok=env_checklist["env_exists"],
            detail="mev_bot/.env present" if env_checklist["env_exists"] else "mev_bot/.env not found",
            remediation="" if env_checklist["env_exists"] else "Copy mev_bot/env.example to mev_bot/.env (chmod 600) and populate owner values.",
        )
    )
    env_guardrail_issues: list[str] = []
    if env_checklist["invalid_keys"]:
        env_guardrail_issues.append(f"invalid mev_bot/.env key(s): {', '.join(env_checklist['invalid_keys'])}")
    if env_example["present"] and not env_example["ships_disarmed"]:
        env_guardrail_issues.append("mev_bot/env.example does not ship disarmed")
    if env_example["present"] and env_example["invalid_keys"]:
        env_guardrail_issues.append(f"invalid mev_bot/env.example key(s): {', '.join(env_example['invalid_keys'])}")
    env_guardrails_ok = len(env_guardrail_issues) == 0
    gates.append(
        _make_gate(
            gate_id="mev_env_v22_guardrails",
            track="track1_flashloan_mev",
            title="MEV Kit v2.1/v2.2 env guardrail keys valid",
            category=CATEGORY_SYSTEM_OK if env_guardrails_ok else CATEGORY_SYSTEM_BLOCKER,
            severity=SEVERITY_OK if env_guardrails_ok else SEVERITY_CRIT,
            ok=env_guardrails_ok,
            detail=(
                f"MEV env guardrails valid (env v2.2 keys={len(env_checklist['v22_keys_present'])}, "
                f"env.example={env_example['version_profile']})"
                if env_guardrails_ok
                else f"MEV env guardrail validation failed: {'; '.join(env_guardrail_issues)}"
            ),
            remediation="" if env_guardrails_ok else "Fix invalid or out-of-range MEV v2.2 guardrail values in mev_bot/.env / env.example.",
        )
    )
    gates.append(
        _make_gate(
            gate_id="mev_private_rpc",
            track="track1_flashloan_mev",
            title="Private HyperEVM RPC configured",
            category=CATEGORY_SYSTEM_OK if env_checklist["private_rpc_configured"] else CATEGORY_OWNER_ACTION,
            severity=SEVERITY_OK if env_checklist["private_rpc_configured"] else SEVERITY_WARN,
            ok=env_checklist["private_rpc_configured"],
            detail=(
                f"Private HyperEVM RPC failover list configured ({env_checklist['rpc_urls_count']} endpoint(s)) in mev_bot/.env"
                if env_checklist["rpc_urls_configured"]
                else (
                    "Private HyperEVM RPC URL configured in mev_bot/.env"
                    if env_checklist["private_rpc_configured"]
                    else "Private HyperEVM RPC URL not configured (missing, placeholder, or default public endpoint)"
                )
            ),
            remediation="" if env_checklist["private_rpc_configured"] else "Set APEX_HYPEREVM_RPC_URLS or APEX_HYPEREVM_RPC_URL to a dedicated private HyperEVM endpoint in mev_bot/.env.",
        )
    )
    gates.append(
        _make_gate(
            gate_id="mev_executor_address",
            track="track1_flashloan_mev",
            title="Deployed executor address configured",
            category=CATEGORY_SYSTEM_OK if env_checklist["executor_address_configured"] else CATEGORY_OWNER_ACTION,
            severity=SEVERITY_OK if env_checklist["executor_address_configured"] else SEVERITY_WARN,
            ok=env_checklist["executor_address_configured"],
            detail=(
                "APEX_EXECUTOR_ADDRESS configured in mev_bot/.env"
                if env_checklist["executor_address_configured"]
                else "APEX_EXECUTOR_ADDRESS not yet configured in mev_bot/.env"
            ),
            remediation="" if env_checklist["executor_address_configured"] else "Deploy ApexAtomicFlashExecutor and set APEX_EXECUTOR_ADDRESS in mev_bot/.env.",
        )
    )

    if env_checklist["live_armed_flag"] and not env_checklist["executor_address_configured"]:
        gates.append(
            _make_gate(
                gate_id="mev_live_armed",
                track="track1_flashloan_mev",
                title="MEV live armed switch",
                category=CATEGORY_SYSTEM_BLOCKER,
                severity=SEVERITY_CRIT,
                ok=False,
                detail="APEX_MEV_LIVE_ARMED=1 is set without a configured APEX_EXECUTOR_ADDRESS",
                remediation="Disarm APEX_MEV_LIVE_ARMED=0 until APEX_EXECUTOR_ADDRESS is deployed and verified.",
            )
        )
    else:
        gates.append(
            _make_gate(
                gate_id="mev_live_armed",
                track="track1_flashloan_mev",
                title="MEV live armed switch",
                category=CATEGORY_SYSTEM_OK if env_checklist["live_armed_flag"] else CATEGORY_OWNER_ACTION,
                severity=SEVERITY_OK if env_checklist["live_armed_flag"] else SEVERITY_WARN,
                ok=env_checklist["live_armed_flag"],
                detail=(
                    "APEX_MEV_LIVE_ARMED enabled by owner"
                    if env_checklist["live_armed_flag"]
                    else "APEX_MEV_LIVE_ARMED is disarmed (ships OFF)"
                ),
                remediation="" if env_checklist["live_armed_flag"] else "Owner sets APEX_MEV_LIVE_ARMED=1 in mev_bot/.env as final launch step.",
            )
        )

    return {
        "track": "track1_flashloan_mev",
        "verdict": _verdict_from_gates(gates),
        "launch_lock": launch_lock,
        "bytecode": {
            "artifact_present": artifact_present,
            "expected_sha256": expected_bytecode_sha256,
            "actual_sha256": actual_bytecode_sha256,
            "matches": bytecode_ok,
            "compiler_version": compiler_version,
            "deployed_bytecode_bytes": deployed_bytecode_bytes,
            "error": sanitize_text(bytecode_error) if bytecode_error else None,
        },
        "halt_present": halt_present,
        "keeper_status": keeper_summary,
        "env_checklist": env_checklist,
        "env_example": env_example,
        "gates": gates,
    }


# ---------------------------------------------------------------------------
# Track 2: Funded Live Account & OMS Readiness Verifier
# ---------------------------------------------------------------------------

def _resolve_active_testnet_runner(root: Path) -> str | None:
    """The testnet copy's active runner from state/testnet/runner.txt, or None when absent, oversized or not a safe name."""
    path = root / "state" / "testnet" / "runner.txt"
    try:
        if not path.is_file() or path.stat().st_size > 256:
            return None
        name = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return name if _RUNNER_NAME_RE.fullmatch(name) else None


def _evaluate_active_runner_last_run(
    root: Path,
    runner: str,
    now_ms: int,
    testnet_max_age_ms: int,
    status_present: bool,
) -> tuple[bool | None, str, dict[str, Any]]:
    """Judge the active testnet copy's last pass from its last_run.json.

    A healthy pass has a recognised status (flattened on the demo testnet counts) and zero failed orders. Freshness comes
    from testnet_status.json when that file exists; when it does not, last_run.json must itself be fresh.
    """
    path = root / "state" / "hl_core_exec" / runner / "testnet" / "last_run.json"
    summary: dict[str, Any] = {
        "present": path.is_file(),
        "status": None,
        "failed": None,
        "age_h": None,
        "flattened": False,
    }
    if not summary["present"]:
        return None, "no last_run.json for the active testnet runner", summary
    doc, err = _read_json_strict(path)
    if err is not None or not isinstance(doc, dict):
        return False, f"last_run.json {err or 'is not a JSON object'}", summary
    status = doc.get("status")
    summary["status"] = status if status in ACTIVE_TESTNET_PASS_STATUSES else "other"
    summary["flattened"] = status == "flattened"
    failed = doc.get("failed")
    summary["failed"] = failed if type(failed) is int and 0 <= failed <= 1_000_000 else None
    ran_ms = _parse_iso_to_ms(doc.get("ran"))
    if ran_ms is None or ran_ms > now_ms + DEFAULT_FUTURE_TOLERANCE_MS:
        return False, "last_run.json missing or future ran timestamp", summary
    age_ms = max(0, now_ms - ran_ms)
    summary["age_h"] = _dec_str(Decimal(age_ms) / Decimal("3600000"), 2)
    if summary["status"] == "other":
        return False, "active testnet runner's last pass has an unrecognised status", summary
    if summary["failed"] is None or summary["failed"] > 0:
        return False, "active testnet runner's last pass recorded failed or uncounted orders", summary
    if not status_present and age_ms > testnet_max_age_ms:
        return (
            False,
            f"last_run.json stale ({summary['age_h']}h > {_dec_str(Decimal(testnet_max_age_ms) / Decimal('3600000'), 2)}h)",
            summary,
        )
    note = (
        "last pass flattened the demo testnet book (a healthy pass, not a dead runner)"
        if summary["flattened"]
        else f"last pass {summary['status']}"
    )
    return True, f"active testnet runner {runner!r}: {note}, 0 failed orders ({summary['age_h']}h old)", summary


def _read_loop_log_tail(path: Path, now_ms: int) -> dict[str, Any]:
    """Informational only: the age, status and failed count of the newest dated line of state/testnet/loop.log."""
    out: dict[str, Any] = {"present": path.is_file(), "age_h": None, "status": None, "failed": None}
    if not out["present"]:
        return out
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - _LOOP_LOG_TAIL_BYTES))
            tail = handle.read(_LOOP_LOG_TAIL_BYTES)
    except OSError:
        return out
    for line in reversed(tail.decode("utf-8", errors="replace").splitlines()):
        match = _LOOP_LOG_LINE_RE.match(line)
        if match is None:
            continue
        at_ms = _parse_iso_to_ms(match.group(1))
        if at_ms is None or at_ms > now_ms + DEFAULT_FUTURE_TOLERANCE_MS:
            continue
        out["age_h"] = _dec_str(Decimal(max(0, now_ms - at_ms)) / Decimal("3600000"), 2)
        try:
            row = json.loads(match.group(2), parse_constant=_reject_json_constant)
        except (ValueError, TypeError):
            row = None
        if isinstance(row, dict):
            out["status"] = row.get("status") if row.get("status") in ACTIVE_TESTNET_PASS_STATUSES else "other"
            failed = row.get("failed")
            out["failed"] = failed if type(failed) is int and 0 <= failed <= 1_000_000 else None
        return out
    return out


def _is_awaiting_account_address(
    dry: Mapping[str, Any],
    cfg: Mapping[str, Any] | None,
    summary: Mapping[str, Any],
) -> bool:
    """True only when a held-back dry run has one cause: no Hyperliquid account address is connected yet.

    With no address, `_Dry.leverage()` cannot read a coin's cross leverage, every read is skipped and leverage falls back to
    1x. Margin use then runs high and the venue model holds openings back that the real account would send. This requires a
    traded or resized, non-preview run with orders, zero failed orders and gross inside the pilot limit; every leverage read
    skipped and none read or failed; and no address in the config. Any other held-back run stays a hard failure.
    """
    reads = dry.get("leverage_reads")
    if not isinstance(reads, Mapping) or cfg is None:
        return False
    address = cfg.get("address")
    if not (address is None or (isinstance(address, str) and not address.strip())):
        return False

    def _n(value: object) -> int | None:
        return value if type(value) is int and 0 <= value <= 1_000_000 else None

    orders, failed = summary.get("orders"), summary.get("failed")
    held = dry.get("held_back")
    gross = _to_finite_decimal(dry.get("gross"))
    skipped = _n(reads.get("skipped"))
    return bool(
        dry.get("ok") is False
        and dry.get("status") in ("traded", "resized")
        and dry.get("preview") is False
        and orders is not None and orders >= 1
        and failed == 0
        and isinstance(held, list) and len(held) > 0
        and gross is not None and Decimal("0") <= gross <= PILOT_MAX_GROSS
        and skipped is not None and skipped >= orders
        and _n(reads.get("read")) == 0
        and _n(reads.get("failed")) == 0
    )


def _evaluate_testnet_soak_files(
    root: Path,
    runner: str,
    now_ms: int,
    testnet_max_age_ms: int,
) -> tuple[bool | None, str, dict[str, Any]]:
    """Inspect state/hl_core_exec/<runner>/testnet files if present.

    Returns (ok_or_none_if_absent, detail, summary_dict).
    """
    if not _RUNNER_NAME_RE.fullmatch(runner):
        return None, "testnet runner name is not a safe path component", {
            "source": "none", "runner": None, "status_present": False, "refused_present": False,
            "status": None, "age_h": None, "failed_orders_24h": 0,
        }
    tdir = root / "state" / "hl_core_exec" / runner / "testnet"
    status_path = tdir / "testnet_status.json"
    refused_path = tdir / "REFUSED"
    journal_path = tdir / "journal.jsonl"
    summary: dict[str, Any] = {
        "source": "none",
        "runner": runner,
        "status_present": status_path.is_file(),
        "refused_present": refused_path.exists(),
        "status": None,
        "age_h": None,
        "failed_orders_24h": 0,
    }
    if not status_path.is_file() and not refused_path.exists():
        return None, "no direct testnet_status.json on disk", summary

    summary["source"] = "testnet_files"
    if refused_path.exists():
        return False, f"testnet runner {runner!r} has REFUSED flag present", summary

    st, err = _read_json_strict(status_path)
    if err is not None or not isinstance(st, dict):
        return False, f"testnet_status.json {err or 'is not a JSON object'}", summary

    summary["status"] = sanitize_text(str(st.get("status") or ""), max_len=32) or None
    ran_ms = _parse_iso_to_ms(st.get("ran"))
    if ran_ms is None or ran_ms > now_ms + DEFAULT_FUTURE_TOLERANCE_MS:
        return False, "testnet_status.json missing or future ran timestamp", summary

    age_ms = max(0, now_ms - ran_ms)
    age_h = Decimal(age_ms) / Decimal("3600000")
    summary["age_h"] = _dec_str(age_h, 2)
    if st.get("status") != "ok" or age_ms > testnet_max_age_ms:
        return (
            False,
            f"testnet copy status={summary['status']!r}, age={summary['age_h']}h (max {_dec_str(Decimal(testnet_max_age_ms) / Decimal('3600000'), 2)}h)",
            summary,
        )

    if journal_path.is_file():
        try:
            raw_lines = [ln for ln in journal_path.read_text(encoding="utf-8", errors="replace").splitlines()[-200:] if ln.strip()]
        except OSError as exc:
            return False, f"testnet journal unreadable ({type(exc).__name__})", summary
        failed_24h = 0
        parsed_count = 0
        for ln in raw_lines:
            try:
                row = json.loads(ln, parse_constant=_reject_json_constant)
            except (ValueError, TypeError):
                continue
            if not isinstance(row, dict) or "ran" not in row:
                continue
            row_ms = _parse_iso_to_ms(row.get("ran"))
            if row_ms is None:
                continue
            parsed_count += 1
            if 0 <= now_ms - row_ms <= DEFAULT_TESTNET_CLEAN_WINDOW_MS:
                n_fail = row.get("failed")
                if type(n_fail) is int and n_fail > 0:
                    fills = row.get("fills") if isinstance(row.get("fills"), list) else []
                    thin_skips = sum(
                        1
                        for f in fills
                        if isinstance(f, dict)
                        and not f.get("ok")
                        and any(marker in str(f.get("error") or "").lower() for marker in _TESTNET_THIN_BOOK_MARKERS)
                    )
                    failed_24h += max(0, n_fail - thin_skips)
        if raw_lines and parsed_count == 0:
            return False, "testnet journal contains no parseable entries", summary
        summary["failed_orders_24h"] = failed_24h
        if failed_24h > 0:
            return False, f"{failed_24h} non-thin failed testnet order(s) in last 24h", summary

    return True, f"testnet {runner} healthy (age {summary['age_h']}h, 0 failed orders in 24h)", summary


def _evaluate_clock_file(
    health_path: Path,
    now_ms: int,
    clock_max_age_ms: int,
) -> tuple[bool | None, str, dict[str, Any]]:
    """Inspect state/fund/health.json clock telemetry if present."""
    summary: dict[str, Any] = {
        "source": "none",
        "skew_s": None,
        "prev_skew_s": None,
        "age_h": None,
    }
    if not health_path.is_file():
        return None, "state/fund/health.json not found", summary

    hdata, herr = _read_json_strict(health_path)
    if herr is not None or not isinstance(hdata, dict):
        summary["source"] = "health_json"
        return False, f"state/fund/health.json {herr or 'is not a JSON object'}", summary

    clock = hdata.get("clock")
    if clock is None:
        return None, "state/fund/health.json has no clock block", summary
    summary["source"] = "health_json"
    if not isinstance(clock, dict):
        return False, "clock entry in state/fund/health.json is malformed", summary

    skew = _to_finite_decimal(clock.get("skew_s"))
    if skew is None:
        return False, "clock skew_s is missing or non-finite", summary
    summary["skew_s"] = _dec_str(skew, 2)

    prev_raw = clock.get("prev_skew_s")
    prev_skew: Decimal | None = None
    if prev_raw is not None:
        prev_skew = _to_finite_decimal(prev_raw)
        if prev_skew is None:
            return False, "clock prev_skew_s is non-finite", summary
        summary["prev_skew_s"] = _dec_str(prev_skew, 2)

    at_ms = _parse_iso_to_ms(clock.get("at"))
    if at_ms is None or at_ms > now_ms + DEFAULT_FUTURE_TOLERANCE_MS:
        return False, "clock timestamp is missing or in the future", summary

    age_ms = max(0, now_ms - at_ms)
    age_h = Decimal(age_ms) / Decimal("3600000")
    summary["age_h"] = _dec_str(age_h, 2)
    if age_ms > clock_max_age_ms:
        return (
            False,
            f"clock telemetry stale ({summary['age_h']}h > {_dec_str(Decimal(clock_max_age_ms) / Decimal('3600000'), 2)}h)",
            summary,
        )

    hard_off = abs(skew) > CLOCK_SKEW_HARD_S
    sustained_off = abs(skew) > CLOCK_SKEW_SOFT_S and prev_skew is not None and abs(prev_skew) > CLOCK_SKEW_SOFT_S
    if hard_off or sustained_off:
        return False, f"PC clock skew out of bounds ({summary['skew_s']}s vs Hyperliquid)", summary

    return True, f"PC clock fresh ({summary['age_h']}h old, skew {summary['skew_s']}s)", summary


def evaluate_live_account_track(
    repo_root: Path | str,
    *,
    now_ms: int,
    readiness_max_age_ms: int = DEFAULT_READINESS_MAX_AGE_MS,
    dry_run_max_age_ms: int = DEFAULT_DRY_RUN_MAX_AGE_MS,
    testnet_max_age_ms: int = DEFAULT_TESTNET_MAX_AGE_MS,
    clock_max_age_ms: int = DEFAULT_CLOCK_MAX_AGE_MS,
    dr_drill_max_age_ms: int = DEFAULT_DR_DRILL_MAX_AGE_MS,
) -> dict[str, Any]:
    """Evaluate Track 2 (Funded Live Account & OMS Readiness) fail-closed."""
    root = Path(repo_root).resolve()
    now_ms = _validate_clock(now_ms, "now_ms")
    readiness_max_age_ms = _validate_clock(readiness_max_age_ms, "readiness_max_age_ms", minimum=1)
    dry_run_max_age_ms = _validate_clock(dry_run_max_age_ms, "dry_run_max_age_ms", minimum=1)
    testnet_max_age_ms = _validate_clock(testnet_max_age_ms, "testnet_max_age_ms", minimum=1)
    clock_max_age_ms = _validate_clock(clock_max_age_ms, "clock_max_age_ms", minimum=1)
    dr_drill_max_age_ms = _validate_clock(dr_drill_max_age_ms, "dr_drill_max_age_ms", minimum=1)

    mainnet_dir = root / "state" / "mainnet"
    readiness_path = mainnet_dir / "readiness.json"
    config_path = mainnet_dir / "config.json"
    dry_run_path = mainnet_dir / "dry_run.json"
    armed_path = mainnet_dir / "ARMED"
    halt_path = mainnet_dir / "HALT"
    flatten_root_path = mainnet_dir / "FLATTEN"
    flatten_book_path = mainnet_dir / "book" / "FLATTEN"
    risk_path = mainnet_dir / "book" / "risk.json"
    launcher_path = mainnet_dir / "run.ps1"
    server_key_path = mainnet_dir / "server_key.json"
    health_path = root / "state" / "fund" / "health.json"
    dr_drill_path = root / "state" / "dr_drill.json"
    oms_switches_path = root / "apex" / "live" / "oms_switches.py"

    gates: list[dict[str, Any]] = []

    # 1. Pure AST audit of apex/live/oms_switches.py (ZERO runtime import)
    oms_audit = audit_oms_switches_ast(oms_switches_path)
    launch_posture = oms_audit.get("launch_posture") or launch_posture_drift(oms_audit.get("switches") or {})
    if not oms_audit["ok"]:
        err_bits: list[str] = []
        if oms_audit["parse_error"]:
            err_bits.append(oms_audit["parse_error"])
        if oms_audit["missing_switches"]:
            err_bits.append(f"missing={len(oms_audit['missing_switches'])}")
        if oms_audit["invalid_type_switches"]:
            err_bits.append(f"invalid_type={','.join(oms_audit['invalid_type_switches'])}")
        if oms_audit["dependency_violations"]:
            err_bits.extend(oms_audit["dependency_violations"])
        gates.append(
            _make_gate(
                gate_id="mainnet_oms_switches",
                track="track2_funded_mainnet",
                title="OMS 21-switch AST safety audit",
                category=CATEGORY_SYSTEM_BLOCKER,
                severity=SEVERITY_CRIT,
                ok=False,
                detail=f"OMS switches structural audit failed: {'; '.join(err_bits)}",
                remediation="Fix apex/live/oms_switches.py integrity or switch dependency violation under Lane B review.",
            )
        )
    elif oms_audit["critical_disabled"] or not launch_posture.get("matches"):
        drift_parts: list[str] = []
        if oms_audit["critical_disabled"]:
            n_en = len(oms_audit["critical_enabled"])
            n_tot = len(CRITICAL_OMS_SWITCHES)
            drift_parts.append(f"{n_en}/{n_tot} critical OMS switches enabled ({len(oms_audit['critical_disabled'])} disabled)")
        unexp_on = list(launch_posture.get("unexpected_on") or [])
        unexp_off = list(launch_posture.get("unexpected_off") or [])
        if unexp_on:
            drift_parts.append(f"unexpected_on=[{','.join(unexp_on)}]")
        if unexp_off:
            drift_parts.append(f"unexpected_off=[{','.join(unexp_off)}]")
        gates.append(
            _make_gate(
                gate_id="mainnet_oms_switches",
                track="track2_funded_mainnet",
                title="OMS launch-posture switches sign-off (19/21 ON)",
                category=CATEGORY_OWNER_ACTION,
                severity=SEVERITY_WARN,
                ok=False,
                detail=(
                    f"OMS launch-posture drift (requires explicit owner sign-off): {'; '.join(drift_parts)}. "
                    f"{PROTECTED_SWITCHES_NOTICE}"
                ),
                remediation=(
                    "Owner explicit sign-off required to align apex/live/oms_switches.py with the signed "
                    "19/21 launch posture (LAUNCH_POSTURE_ON / LAUNCH_POSTURE_OFF) via a dedicated Lane B PR."
                ),
            )
        )
    else:
        gates.append(
            _make_gate(
                gate_id="mainnet_oms_switches",
                track="track2_funded_mainnet",
                title="OMS launch-posture switches sign-off (19/21 ON)",
                category=CATEGORY_SYSTEM_OK,
                severity=SEVERITY_OK,
                ok=True,
                detail=(
                    f"OMS switches match signed launch posture ({len(LAUNCH_POSTURE_ON)}/{len(ALL_OMS_SWITCHES)} ON, "
                    f"{len(LAUNCH_POSTURE_OFF)} OFF; {oms_audit['total_found']}/{oms_audit['total_expected']} parsed via AST)"
                ),
            )
        )

    # 2. Emergency flags (HALT, FLATTEN, book/FLATTEN, book/risk.json tripped)
    halt_present = halt_path.exists()
    flatten_present = flatten_root_path.exists() or flatten_book_path.exists()
    risk_tripped = False
    risk_reason: str | None = None
    if risk_path.exists():
        rdata, rerr = _read_json_strict(risk_path)
        if rerr is not None or not isinstance(rdata, dict):
            risk_tripped = True
            risk_reason = f"state/mainnet/book/risk.json {rerr or 'malformed'} (fail-closed tripped)"
        elif rdata.get("tripped"):
            risk_tripped = True
            risk_reason = f"risk.json tripped: {sanitize_text(str(rdata.get('tripped')), max_len=120)}"

    emergency_active = halt_present or flatten_present or risk_tripped
    emergency_parts: list[str] = []
    if halt_present:
        emergency_parts.append("state/mainnet/HALT present")
    if flatten_present:
        emergency_parts.append("FLATTEN flag present")
    if risk_tripped and risk_reason:
        emergency_parts.append(risk_reason)
    gates.append(
        _make_gate(
            gate_id="mainnet_emergency_flags",
            track="track2_funded_mainnet",
            title="Mainnet HALT / FLATTEN / risk trip clear",
            category=CATEGORY_SYSTEM_BLOCKER if emergency_active else CATEGORY_SYSTEM_OK,
            severity=SEVERITY_CRIT if emergency_active else SEVERITY_OK,
            ok=not emergency_active,
            detail="; ".join(emergency_parts) if emergency_active else "No HALT, FLATTEN, or risk trip active",
            remediation=(
                "Resolve root cause and obtain explicit owner approval before clearing HALT/FLATTEN/risk.json."
                if emergency_active
                else ""
            ),
        )
    )

    # 3. Config bounds (cap_usd, max_dd <= 0.10, max_day <= 0.03, distinct agent) + exch_stops
    cfg_data, cfg_err = _read_json_strict(config_path)
    cfg_valid = cfg_err is None and isinstance(cfg_data, dict)
    cfg_cap_dec: Decimal | None = None
    runner_name = "stack_combo"
    config_summary: dict[str, Any] = {
        "present": config_path.is_file(),
        "valid_json": cfg_valid,
        "runner": None,
        "cap_usd": None,
        "max_dd": None,
        "max_day": None,
        "exch_stops": None,
        "address_masked": None,
        "agent_address_masked": None,
    }
    config_errors: list[str] = []

    if not cfg_valid:
        config_errors.append(f"state/mainnet/config.json {cfg_err or 'is not a JSON object'}")
    else:
        assert isinstance(cfg_data, dict)
        runner_raw = str(cfg_data.get("runner") or "stack_combo").strip()
        if runner_raw:
            runner_name = runner_raw
        config_summary["runner"] = sanitize_text(runner_name, max_len=64)

        cap_dec = _to_finite_decimal(cfg_data.get("cap_usd"))
        dd_dec = _to_finite_decimal(cfg_data.get("max_dd"))
        day_dec = _to_finite_decimal(cfg_data.get("max_day"))
        config_summary["cap_usd"] = _dec_str(cap_dec, 2) if cap_dec is not None else None
        config_summary["max_dd"] = _dec_str(dd_dec, 4) if dd_dec is not None else None
        config_summary["max_day"] = _dec_str(day_dec, 4) if day_dec is not None else None
        config_summary["exch_stops"] = cfg_data.get("exch_stops") if type(cfg_data.get("exch_stops")) is bool else None

        addr_raw = str(cfg_data.get("address") or "").strip()
        agent_raw = str(cfg_data.get("agent_address") or "").strip()
        config_summary["address_masked"] = mask_eth_address(addr_raw) or None
        config_summary["agent_address_masked"] = mask_eth_address(agent_raw) or None

        if cap_dec is None or not (MIN_CAP_USD <= cap_dec <= HARD_CAP_USD):
            config_errors.append(
                f"cap_usd out of allowed range [${MIN_CAP_USD}, ${HARD_CAP_USD}]"
            )
        else:
            cfg_cap_dec = cap_dec

        if dd_dec is None or not (Decimal("0") < dd_dec <= MAX_DD_LIMIT):
            config_errors.append(f"max_dd must be in (0, {MAX_DD_LIMIT}]")

        if day_dec is None or not (Decimal("0") < day_dec <= MAX_DAY_LIMIT):
            config_errors.append(f"max_day must be in (0, {MAX_DAY_LIMIT}]")

        if addr_raw and agent_raw and addr_raw.lower() == agent_raw.lower():
            config_errors.append("agent_address must not equal main account address")

    limits_ok = len(config_errors) == 0
    gates.append(
        _make_gate(
            gate_id="mainnet_config_limits",
            track="track2_funded_mainnet",
            title="Mainnet capital cap & loss-stop bounds",
            category=CATEGORY_SYSTEM_OK if limits_ok else CATEGORY_SYSTEM_BLOCKER,
            severity=SEVERITY_OK if limits_ok else SEVERITY_CRIT,
            ok=limits_ok,
            detail=(
                f"cap_usd=${config_summary['cap_usd']}, max_dd={config_summary['max_dd']}, max_day={config_summary['max_day']}"
                if limits_ok
                else f"Config limit check failed: {'; '.join(config_errors)}"
            ),
            remediation="" if limits_ok else "Fix state/mainnet/config.json bounds (cap <= $250k, max_dd <= 0.10, max_day <= 0.03).",
        )
    )

    if not cfg_valid:
        gates.append(
            _make_gate(
                gate_id="mainnet_exch_stops",
                track="track2_funded_mainnet",
                title="Exchange-side protective stops enabled",
                category=CATEGORY_SYSTEM_BLOCKER,
                severity=SEVERITY_CRIT,
                ok=False,
                detail="Cannot verify exch_stops because state/mainnet/config.json is missing or corrupt",
                remediation="Restore state/mainnet/config.json and set exch_stops=true.",
            )
        )
    else:
        exch_stops_on = config_summary["exch_stops"] is True
        gates.append(
            _make_gate(
                gate_id="mainnet_exch_stops",
                track="track2_funded_mainnet",
                title="Exchange-side protective stops enabled",
                category=CATEGORY_SYSTEM_OK if exch_stops_on else CATEGORY_OWNER_ACTION,
                severity=SEVERITY_OK if exch_stops_on else SEVERITY_WARN,
                ok=exch_stops_on,
                detail=(
                    "exch_stops=True in state/mainnet/config.json"
                    if exch_stops_on
                    else "exch_stops is not enabled in state/mainnet/config.json"
                ),
                remediation="" if exch_stops_on else "Enable exch_stops=true in state/mainnet/config.json before live launch.",
            )
        )

    # 4. Readiness snapshot freshness & item classification
    ready_data, ready_err = _read_json_strict(readiness_path)
    ready_items_by_key: dict[str, dict[str, Any]] = {}
    ready_fresh = False
    readiness_summary: dict[str, Any] = {
        "present": readiness_path.is_file(),
        "valid_json": ready_err is None and isinstance(ready_data, dict),
        "ran": None,
        "age_h": None,
        "fresh": False,
        "reported_ready": None,
        "system_failed_items": [],
        "owner_failed_items": [],
    }

    if ready_err is not None or not isinstance(ready_data, dict):
        gates.append(
            _make_gate(
                gate_id="mainnet_readiness",
                track="track2_funded_mainnet",
                title="Mainnet readiness.json freshness & system checks",
                category=CATEGORY_SYSTEM_BLOCKER,
                severity=SEVERITY_CRIT,
                ok=False,
                detail=f"state/mainnet/readiness.json {ready_err or 'is not a JSON object'}",
                remediation="Run `python -m apex.live.mainnet --check` to refresh state/mainnet/readiness.json.",
            )
        )
    else:
        readiness_summary["ran"] = sanitize_text(str(ready_data.get("ran") or ""), max_len=64) or None
        readiness_summary["reported_ready"] = bool(ready_data.get("ready")) if "ready" in ready_data else None
        ran_ms = _parse_iso_to_ms(ready_data.get("ran"))
        items_raw = ready_data.get("items")

        if ran_ms is None or ran_ms > now_ms + DEFAULT_FUTURE_TOLERANCE_MS:
            gates.append(
                _make_gate(
                    gate_id="mainnet_readiness",
                    track="track2_funded_mainnet",
                    title="Mainnet readiness.json freshness & system checks",
                    category=CATEGORY_SYSTEM_BLOCKER,
                    severity=SEVERITY_CRIT,
                    ok=False,
                    detail="state/mainnet/readiness.json has missing or future ran timestamp",
                    remediation="Verify host clock and re-run `python -m apex.live.mainnet --check`.",
                )
            )
        else:
            age_ms = max(0, now_ms - ran_ms)
            age_h = Decimal(age_ms) / Decimal("3600000")
            readiness_summary["age_h"] = _dec_str(age_h, 2)
            ready_fresh = age_ms <= readiness_max_age_ms
            readiness_summary["fresh"] = ready_fresh

            if isinstance(items_raw, list):
                for item in items_raw:
                    if isinstance(item, dict) and isinstance(item.get("key"), str):
                        ready_items_by_key[item["key"]] = item

            sys_failed: list[str] = []
            owner_failed: list[str] = []
            if not isinstance(items_raw, list) or not items_raw:     # R-043: an empty item list means no check ran, never ready
                sys_failed.append("items_missing")
            else:
                for key, item in sorted(ready_items_by_key.items()):
                    if key in _DEDICATED_READINESS_KEYS:
                        continue
                    if item.get("ok") is True:
                        continue
                    who = str(item.get("who") or "").lower()
                    if who == "system" or key in _SYSTEM_READINESS_KEYS:
                        sys_failed.append(key)
                    else:
                        owner_failed.append(key)

            readiness_summary["system_failed_items"] = sys_failed
            readiness_summary["owner_failed_items"] = owner_failed

            if not ready_fresh:
                gates.append(
                    _make_gate(
                        gate_id="mainnet_readiness",
                        track="track2_funded_mainnet",
                        title="Mainnet readiness.json freshness & system checks",
                        category=CATEGORY_SYSTEM_BLOCKER,
                        severity=SEVERITY_CRIT,
                        ok=False,
                        detail=(
                            f"state/mainnet/readiness.json is stale ({readiness_summary['age_h']}h > "
                            f"{_dec_str(Decimal(readiness_max_age_ms) / Decimal('3600000'), 2)}h)"
                        ),
                        remediation="Run `python -m apex.live.mainnet --check` to refresh readiness telemetry.",
                    )
                )
            elif sys_failed:
                gates.append(
                    _make_gate(
                        gate_id="mainnet_readiness",
                        track="track2_funded_mainnet",
                        title="Mainnet readiness.json freshness & system checks",
                        category=CATEGORY_SYSTEM_BLOCKER,
                        severity=SEVERITY_CRIT,
                        ok=False,
                        detail=f"Readiness system check(s) failing: {', '.join(sys_failed)}",
                        remediation="Restore Hyperliquid public API connectivity and re-run mainnet readiness check.",
                    )
                )
            else:
                gates.append(
                    _make_gate(
                        gate_id="mainnet_readiness",
                        track="track2_funded_mainnet",
                        title="Mainnet readiness.json freshness & system checks",
                        category=CATEGORY_SYSTEM_OK,
                        severity=SEVERITY_OK,
                        ok=True,
                        detail=f"Fresh readiness.json ({readiness_summary['age_h']}h old, 0 system failures)",
                    )
                )

            if owner_failed:
                gates.append(
                    _make_gate(
                        gate_id="mainnet_account_owner_gates",
                        track="track2_funded_mainnet",
                        title="Mainnet account owner readiness items",
                        category=CATEGORY_OWNER_ACTION,
                        severity=SEVERITY_WARN,
                        ok=False,
                        detail=f"Pending owner readiness item(s): {', '.join(owner_failed)}",
                        remediation="Complete pending account/approval/funding items in Go Live panel and re-run --check.",
                    )
                )
            else:
                gates.append(
                    _make_gate(
                        gate_id="mainnet_account_owner_gates",
                        track="track2_funded_mainnet",
                        title="Mainnet account owner readiness items",
                        category=CATEGORY_SYSTEM_OK,
                        severity=SEVERITY_OK,
                        ok=True,
                        detail="All account-level owner readiness items green",
                    )
                )

    # 5. Dry-run freshness (<= 24h), pass status, non-preview, orders >= 1, cap match
    dry_data, dry_err = _read_json_strict(dry_run_path)
    dry_summary: dict[str, Any] = {
        "present": dry_run_path.is_file(),
        "valid_json": dry_err is None and isinstance(dry_data, dict),
        "ran": None,
        "age_h": None,
        "ok": False,
        "preview": None,
        "orders": None,
        "failed": None,
        "cap_usd": None,
        "cap_matches_config": None,
        "held_back_count": None,
        "leverage_reads": None,
        "awaiting_account_address": False,
    }
    dry_errors: list[str] = []
    held_back_msg: str | None = None
    if dry_err is not None or not isinstance(dry_data, dict):
        dry_errors.append(f"state/mainnet/dry_run.json {dry_err or 'is not a JSON object'}")
    else:
        dry_summary["ran"] = sanitize_text(str(dry_data.get("ran") or ""), max_len=64) or None
        dry_summary["preview"] = bool(dry_data.get("preview"))
        dry_summary["orders"] = dry_data["orders"] if type(dry_data.get("orders")) is int else None
        dry_summary["failed"] = dry_data["failed"] if type(dry_data.get("failed")) is int else None
        lev_reads = dry_data.get("leverage_reads")
        dry_summary["leverage_reads"] = (
            {k: (lev_reads[k] if type(lev_reads.get(k)) is int and 0 <= lev_reads[k] <= 1_000_000 else None)
             for k in ("cached", "read", "failed", "skipped")}
            if isinstance(lev_reads, dict)
            else None
        )

        ran_ms = _parse_iso_to_ms(dry_data.get("ran"))
        if ran_ms is None or ran_ms > now_ms + DEFAULT_FUTURE_TOLERANCE_MS:
            dry_errors.append("dry_run.json missing or future ran timestamp")
        else:
            age_ms = max(0, now_ms - ran_ms)
            age_h = Decimal(age_ms) / Decimal("3600000")
            dry_summary["age_h"] = _dec_str(age_h, 2)
            if age_ms > dry_run_max_age_ms:
                dry_errors.append(
                    f"dry_run.json stale ({dry_summary['age_h']}h > {_dec_str(Decimal(dry_run_max_age_ms) / Decimal('3600000'), 2)}h)"
                )

        if dry_data.get("ok") is not True:
            dry_errors.append(_DRY_RUN_NOT_OK_MSG)
        if dry_data.get("preview") is True:
            dry_errors.append("dry_run.json is preview-only (shares not approved)")
        if dry_summary["orders"] is None or dry_summary["orders"] < 1:
            dry_errors.append("dry_run.json recorded zero orders")
        if dry_summary["failed"] is not None and dry_summary["failed"] > 0:
            dry_errors.append(f"dry_run.json recorded {dry_summary['failed']} failed order(s)")
        held_back = dry_data.get("held_back")
        dry_summary["held_back_count"] = len(held_back) if isinstance(held_back, list) else None
        if isinstance(held_back, list) and held_back:
            held_back_msg = f"dry_run.json has {len(held_back)} held-back order(s)"
            dry_errors.append(held_back_msg)

        raw_dcap = dry_data.get("cap_usd") if dry_data.get("cap_usd") is not None else dry_data.get("equity")
        dcap_dec = _to_finite_decimal(raw_dcap)
        dry_summary["cap_usd"] = _dec_str(dcap_dec, 2) if dcap_dec is not None else None
        if cfg_cap_dec is not None:
            cap_matches = dcap_dec is not None and abs(dcap_dec - cfg_cap_dec) <= CAP_MATCH_TOL
            dry_summary["cap_matches_config"] = cap_matches
            if not cap_matches:
                dry_errors.append(
                    f"dry_run cap (${dry_summary['cap_usd']}) does not match config cap (${_dec_str(cfg_cap_dec, 2)})"
                )

    # A held-back dry run whose only defects are "not ok" and "held back" is pre-account when no address is connected.
    awaiting_account = bool(
        held_back_msg is not None
        and cfg_valid
        and dry_errors
        and all(err in (_DRY_RUN_NOT_OK_MSG, held_back_msg) for err in dry_errors)
        and _is_awaiting_account_address(dry_data, cfg_data, dry_summary)  # type: ignore[arg-type]
    )
    dry_summary["awaiting_account_address"] = awaiting_account
    dry_ok = len(dry_errors) == 0
    dry_summary["ok"] = dry_ok
    if awaiting_account:
        gates.append(
            _make_gate(
                gate_id="mainnet_dry_run",
                track="track2_funded_mainnet",
                title="Mainnet dry_run.json fresh (<=24h) & passed",
                category=CATEGORY_OWNER_ACTION,
                severity=SEVERITY_WARN,
                ok=False,
                detail=PRE_ACCOUNT_DRY_RUN_DETAIL,
                remediation=(
                    "Connect the real Hyperliquid account address in the Control Center (state/mainnet/config.json), then re-run "
                    "`python -m apex.live.mainnet --dry-run`; it sends nothing and clears the held-back openings."
                ),
            )
        )
    else:
        gates.append(
            _make_gate(
                gate_id="mainnet_dry_run",
                track="track2_funded_mainnet",
                title="Mainnet dry_run.json fresh (<=24h) & passed",
                category=CATEGORY_SYSTEM_OK if dry_ok else CATEGORY_SYSTEM_BLOCKER,
                severity=SEVERITY_OK if dry_ok else SEVERITY_CRIT,
                ok=dry_ok,
                detail=(
                    f"Dry run passed {dry_summary['age_h']}h ago ({dry_summary['orders']} orders at ${dry_summary['cap_usd']} cap)"
                    if dry_ok
                    else f"Dry run check failed: {'; '.join(dry_errors)}"
                ),
                remediation="" if dry_ok else "Run `python -m apex.live.mainnet --dry-run` with approved shares at current cap_usd.",
            )
        )

    # 6. Testnet soak health. The active copy is the runner state/testnet/runner.txt names. The config's runner can be a
    #    retired copy that handed over, and readiness.json's testnet item judges that config runner, so it only counts as
    #    evidence when the config runner is the active one.
    active_runner = _resolve_active_testnet_runner(root)
    soak_runner = active_runner if active_runner is not None else runner_name
    tn_file_ok, tn_file_detail, tn_summary = _evaluate_testnet_soak_files(root, soak_runner, now_ms, testnet_max_age_ms)
    if active_runner is not None:
        lr_ok, lr_detail, lr_summary = _evaluate_active_runner_last_run(
            root, active_runner, now_ms, testnet_max_age_ms, bool(tn_summary["status_present"]),
        )
    else:
        lr_ok, lr_detail, lr_summary = None, "", None
    file_parts = [(ok, detail) for ok, detail in ((tn_file_ok, tn_file_detail), (lr_ok, lr_detail)) if ok is not None]
    if not file_parts:
        file_ok: bool | None = None
        file_detail = tn_file_detail
    elif all(ok for ok, _ in file_parts):
        file_ok = True
        file_detail = "; ".join(detail for _, detail in file_parts)
    else:
        file_ok = False
        file_detail = next(detail for ok, detail in file_parts if not ok)
    config_matches_active: bool | None = (
        None if active_runner is None or not cfg_valid else (runner_name == active_runner)
    )
    tn_ready_item = ready_items_by_key.get("testnet") if ready_fresh else None
    tn_summary["active_runner_source"] = "runner_txt" if active_runner is not None else "config"
    tn_summary["config_runner_matches_active"] = config_matches_active
    tn_summary["last_run"] = lr_summary
    tn_summary["loop_log"] = _read_loop_log_tail(root / "state" / "testnet" / "loop.log", now_ms)
    tn_summary["readiness_item_ignored"] = False
    if config_matches_active is False:
        tn_summary["readiness_item_ignored"] = tn_ready_item is not None
        tn_ready_item = None
    tn_ready_ok = (tn_ready_item.get("ok") is True) if isinstance(tn_ready_item, dict) else None

    if file_ok is not None and tn_ready_ok is not None:
        testnet_ok = file_ok and tn_ready_ok
        testnet_detail = (
            file_detail
            if testnet_ok
            else (
                file_detail
                if not file_ok
                else f"readiness.json testnet item failed: {sanitize_text(str(tn_ready_item.get('detail') or ''))}"
            )
        )
        tn_summary["source"] = "testnet_files+readiness" + ("+last_run" if lr_ok is not None else "")
    elif file_ok is not None:
        testnet_ok = file_ok
        testnet_detail = file_detail
        if lr_ok is not None:
            tn_summary["source"] = "last_run" if tn_file_ok is None else "testnet_files+last_run"
    elif tn_ready_ok is not None:
        testnet_ok = tn_ready_ok
        tn_summary["source"] = "readiness_json"
        testnet_detail = (
            f"readiness.json testnet healthy: {sanitize_text(str(tn_ready_item.get('detail') or 'ok'))}"
            if testnet_ok
            else f"readiness.json testnet unhealthy: {sanitize_text(str(tn_ready_item.get('detail') or 'failed'))}"
        )
    else:
        testnet_ok = False
        testnet_detail = "Missing fresh testnet soak telemetry (no testnet_status.json and no fresh readiness testnet item)"

    tn_summary["ok"] = testnet_ok
    tn_summary["retired"] = True
    tn_summary["blocking"] = False
    tn_summary["policy"] = "ZERO_TESTNET_RETIRED"
    tn_summary["detail"] = testnet_detail
    # Zero-Testnet policy (Wave 53/57): testnet soak is RETIRED and is no longer a mandatory blocker.
    # Historical/legacy testnet telemetry is retained in track2["testnet_soak"] while paper evidence &
    # mainnet dry-run / readiness / DR-drill checks govern readiness.
    if cfg_valid and config_matches_active is False:
        safe_cfg_runner = runner_name if _RUNNER_NAME_RE.fullmatch(runner_name) else "the configured runner"
        gates.append(
            _make_gate(
                gate_id="mainnet_runner_alignment",
                track="track2_funded_mainnet",
                title="Mainnet config runner is the active runner",
                category=CATEGORY_OWNER_ACTION,
                severity=SEVERITY_WARN,
                ok=False,
                detail=(
                    f"state/mainnet/config.json runner {safe_cfg_runner!r} is not the active runner "
                    f"{active_runner!r} (state/testnet/runner.txt)"
                ),
                remediation=(
                    "Owner sets runner in state/mainnet/config.json to match the active runner (or removes stale "
                    "state/testnet/runner.txt under Zero-Testnet policy) before arming."
                ),
            )
        )

    # 7. Clock health freshness & skew (direct state/fund/health.json + readiness clock item, fail-closed)
    clk_file_ok, clk_file_detail, clk_summary = _evaluate_clock_file(health_path, now_ms, clock_max_age_ms)
    clk_ready_item = ready_items_by_key.get("clock") if ready_fresh else None
    clk_ready_ok = (clk_ready_item.get("ok") is True) if isinstance(clk_ready_item, dict) else None

    if clk_file_ok is not None and clk_ready_ok is not None:
        clock_ok = clk_file_ok and clk_ready_ok
        clock_detail = (
            clk_file_detail
            if clock_ok
            else (
                clk_file_detail
                if not clk_file_ok
                else f"readiness.json clock item failed: {sanitize_text(str(clk_ready_item.get('detail') or ''))}"
            )
        )
        clk_summary["source"] = "health_json+readiness"
    elif clk_file_ok is not None:
        clock_ok = clk_file_ok
        clock_detail = clk_file_detail
    elif clk_ready_ok is not None:
        clock_ok = clk_ready_ok
        clk_summary["source"] = "readiness_json"
        clock_detail = (
            f"readiness.json clock healthy: {sanitize_text(str(clk_ready_item.get('detail') or 'ok'))}"
            if clock_ok
            else f"readiness.json clock failed: {sanitize_text(str(clk_ready_item.get('detail') or 'skew/stale'))}"
        )
    else:
        clock_ok = False
        clock_detail = "Missing fresh PC clock telemetry (no state/fund/health.json clock and no fresh readiness clock item)"

    clk_summary["ok"] = clock_ok
    gates.append(
        _make_gate(
            gate_id="mainnet_clock_health",
            track="track2_funded_mainnet",
            title="Host clock sync freshness & skew",
            category=CATEGORY_SYSTEM_OK if clock_ok else CATEGORY_SYSTEM_BLOCKER,
            severity=SEVERITY_OK if clock_ok else SEVERITY_CRIT,
            ok=clock_ok,
            detail=clock_detail,
            remediation="" if clock_ok else "Sync host time with NTP/Windows Time and refresh clock measurement.",
        )
    )

    # 8. state/mainnet/run.ps1 OR server launcher receipt state/mainnet/server_key.json
    #    (booleans/strings only, NEVER imports apex.live or reads secret values)
    launcher_status: dict[str, Any] = dict(_check_launcher_ps1_booleans(launcher_path))
    server_key_status = _check_server_key_receipt(server_key_path, cfg_data if cfg_valid else None)
    launcher_status["server_key_exists"] = bool(server_key_status["exists"])
    launcher_status["server_key_valid"] = bool(server_key_status["valid"])
    launcher_ok = bool(launcher_status["configured"] or server_key_status["valid"])
    launcher_status["configured"] = launcher_ok
    if launcher_status["exists"] and not launcher_status["has_placeholder"] and launcher_status["agent_key_configured"] and launcher_ok:
        launcher_detail = "state/mainnet/run.ps1 present with non-placeholder assignments"
    elif server_key_status["valid"]:
        launcher_detail = (
            "state/mainnet/server_key.json valid (ok=true, agent_address and host verified for this machine)"
        )
    elif server_key_status["exists"] and server_key_status["error"]:
        launcher_detail = str(server_key_status["error"])
    elif not launcher_status["exists"]:
        launcher_detail = "state/mainnet/run.ps1 not found (and no valid state/mainnet/server_key.json receipt)"
    elif launcher_status["has_placeholder"]:
        launcher_detail = "state/mainnet/run.ps1 still contains placeholder text"
    else:
        launcher_detail = "state/mainnet/run.ps1 missing required non-placeholder environment assignments"
    gates.append(
        _make_gate(
            gate_id="mainnet_launcher_ps1",
            track="track2_funded_mainnet",
            title="Mainnet launcher (run.ps1 or server_key.json) configured",
            category=CATEGORY_SYSTEM_OK if launcher_ok else CATEGORY_OWNER_ACTION,
            severity=SEVERITY_OK if launcher_ok else SEVERITY_WARN,
            ok=launcher_ok,
            detail=launcher_detail,
            remediation=(
                ""
                if launcher_ok
                else "Copy scripts/mainnet_run.ps1.template to state/mainnet/run.ps1 and fill in owner address + API wallet key, or verify server env via state/mainnet/server_key.json."
            ),
        )
    )

    # 9. Disaster Recovery Drills DR1-DR9 (state/dr_drill.json verified, <24h, live non-sample, 9/9 PASS)
    dr_ok, dr_detail, dr_summary = _evaluate_dr_drill_file(
        dr_drill_path,
        now_ms=now_ms,
        dr_max_age_ms=dr_drill_max_age_ms,
    )
    gates.append(
        _make_gate(
            gate_id="dr_drill",
            track="track2_funded_mainnet",
            title="Disaster recovery drills DR1-DR9 verified (<24h, live)",
            category=CATEGORY_SYSTEM_OK if dr_ok else CATEGORY_OWNER_ACTION,
            severity=SEVERITY_OK if dr_ok else SEVERITY_WARN,
            ok=dr_ok,
            detail=dr_detail,
            remediation=(
                ""
                if dr_ok
                else "Run live DR drill verification (`python -m apex.dr_drill_verifier --fixtures <live_fixtures.json> --now-ms <utc_ms> --out state/dr_drill.json`) with all 9 drills passing."
            ),
        )
    )

    # 10. state/mainnet/ARMED strict JSON receipt integrity (rejects garbage, missing host/mac/at; never leaks contents)
    armed_check = _validate_armed_receipt(armed_path, now_ms=now_ms, cfg_cap_dec=cfg_cap_dec)
    armed_present = bool(armed_check["present"])
    armed_valid = bool(armed_check["valid"])
    armed_non_empty = armed_valid

    if armed_present and not armed_valid:
        gates.append(
            _make_gate(
                gate_id="mainnet_armed",
                track="track2_funded_mainnet",
                title="Mainnet explicitly ARMED by owner",
                category=CATEGORY_SYSTEM_BLOCKER,
                severity=SEVERITY_CRIT,
                ok=False,
                detail=str(armed_check["error"] or "state/mainnet/ARMED invalid arming receipt"),
                remediation="Remove invalid/corrupt state/mainnet/ARMED and arm via explicit owner command (`ARM MAINNET $<cap>`).",
            )
        )
    else:
        gates.append(
            _make_gate(
                gate_id="mainnet_armed",
                track="track2_funded_mainnet",
                title="Mainnet explicitly ARMED by owner",
                category=CATEGORY_SYSTEM_OK if armed_valid else CATEGORY_OWNER_ACTION,
                severity=SEVERITY_OK if armed_valid else SEVERITY_WARN,
                ok=armed_valid,
                detail=(
                    "state/mainnet/ARMED receipt valid (non-empty; host, 64-hex mac, and timestamp verified; mainnet ARMED)"
                    if armed_valid
                    else "state/mainnet/ARMED absent (mainnet ships disarmed)"
                ),
                remediation="" if armed_valid else "Owner explicitly arms last (`ARM MAINNET $<cap>`) once all other gates are green.",
            )
        )

    return {
        "track": "track2_funded_mainnet",
        "verdict": _verdict_from_gates(gates),
        "flags": {
            "armed_present": armed_present,
            "armed_valid": armed_valid,
            "armed_non_empty": armed_non_empty,
            "halt_present": halt_present,
            "flatten_present": flatten_present,
            "risk_tripped": risk_tripped,
        },
        "config": config_summary,
        "readiness": readiness_summary,
        "dry_run": dry_summary,
        "testnet_soak": tn_summary,
        "clock_health": clk_summary,
        "launcher_ps1": launcher_status,
        "dr_drill": dr_summary,
        "oms_switches": oms_audit,
        "gates": gates,
    }


# ---------------------------------------------------------------------------
# Combined Dual-Track Snapshot Builder & Tamper-Evident Verifier
# ---------------------------------------------------------------------------

def _summarize_track_breakdown(
    *,
    track_key: str,
    legacy_track: str,
    launch_day: str,
    capital_posture: str,
    track_payload: Mapping[str, Any],
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    gates = list(track_payload["gates"])
    blockers = [g for g in gates if g["category"] == CATEGORY_SYSTEM_BLOCKER]
    owners = [g for g in gates if g["category"] == CATEGORY_OWNER_ACTION]
    ok_count = sum(1 for g in gates if g["category"] == CATEGORY_SYSTEM_OK)
    warn_count = sum(1 for g in gates if g["severity"] == SEVERITY_WARN)
    total = len(gates)
    pct = (
        (Decimal(ok_count) * Decimal("100") / Decimal(total)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if total > 0
        else Decimal("0.00")
    )
    verdict = str(track_payload["verdict"])
    summary: dict[str, Any] = {
        "track_key": track_key,
        "legacy_track": legacy_track,
        "launch_day": launch_day,
        "capital_posture": capital_posture,
        "verdict": verdict,
        "ready": verdict == VERDICT_GO,
        "total_gates": total,
        "system_ok_count": ok_count,
        "system_blocker_count": len(blockers),
        "owner_action_count": len(owners),
        "warn_count": warn_count,
        "readiness_pct": _dec_str(pct, 2),
        "system_blocker_ids": [g["gate_id"] for g in blockers],
        "owner_action_ids": [g["gate_id"] for g in owners],
    }
    if extra:
        summary.update(extra)
    return summary


def build_tuesday_golive_snapshot(
    repo_root: Path | str,
    now_ms: int,
    *,
    keeper_max_age_ms: int = DEFAULT_KEEPER_MAX_AGE_MS,
    readiness_max_age_ms: int = DEFAULT_READINESS_MAX_AGE_MS,
    dry_run_max_age_ms: int = DEFAULT_DRY_RUN_MAX_AGE_MS,
    testnet_max_age_ms: int = DEFAULT_TESTNET_MAX_AGE_MS,
    clock_max_age_ms: int = DEFAULT_CLOCK_MAX_AGE_MS,
    dr_drill_max_age_ms: int = DEFAULT_DR_DRILL_MAX_AGE_MS,
    expected_sealed_bytecode_sha256: Any = _DEFAULT_SEALED_BYTECODE,
) -> dict[str, Any]:
    """Build canonical dual-track Monday/Tuesday Go-Live preflight snapshot sealed with SHA-256."""
    if expected_sealed_bytecode_sha256 is _DEFAULT_SEALED_BYTECODE:
        expected_sealed_bytecode_sha256 = SEALED_EXECUTOR_BYTECODE_SHA256
    now_ms = _validate_clock(now_ms, "now_ms")
    track1 = evaluate_mev_track(
        repo_root,
        now_ms=now_ms,
        keeper_max_age_ms=keeper_max_age_ms,
        expected_sealed_bytecode_sha256=expected_sealed_bytecode_sha256,
    )
    track2 = evaluate_live_account_track(
        repo_root,
        now_ms=now_ms,
        readiness_max_age_ms=readiness_max_age_ms,
        dry_run_max_age_ms=dry_run_max_age_ms,
        testnet_max_age_ms=testnet_max_age_ms,
        clock_max_age_ms=clock_max_age_ms,
        dr_drill_max_age_ms=dr_drill_max_age_ms,
    )

    all_gates = list(track1["gates"]) + list(track2["gates"])
    system_blockers = [g for g in all_gates if g["category"] == CATEGORY_SYSTEM_BLOCKER]
    owner_checklist = [g for g in all_gates if g["category"] == CATEGORY_OWNER_ACTION]
    ok_count = sum(1 for g in all_gates if g["category"] == CATEGORY_SYSTEM_OK)
    warn_count = sum(1 for g in all_gates if g["severity"] == SEVERITY_WARN)
    total_gates = len(all_gates)
    readiness_pct = (
        (Decimal(ok_count) * Decimal("100") / Decimal(total_gates)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if total_gates > 0
        else Decimal("0.00")
    )

    tracks = {
        "monday_zero_capital_mev": _summarize_track_breakdown(
            track_key="monday_zero_capital_mev",
            legacy_track="track1_flashloan_mev",
            launch_day="Monday",
            capital_posture="ZERO_COLLATERAL_FLASH_LOAN",
            track_payload=track1,
            extra={
                "sealed_bytecode_matches": bool(track1["launch_lock"]["matches_sealed_bytecode"]),
            },
        ),
        "tuesday_funded_hl_strategies": _summarize_track_breakdown(
            track_key="tuesday_funded_hl_strategies",
            legacy_track="track2_funded_mainnet",
            launch_day="Tuesday",
            capital_posture="FUNDED_MAINNET_CAPITAL",
            track_payload=track2,
            extra={
                "mainnet_armed_non_empty": bool(track2["flags"]["armed_non_empty"]),
            },
        ),
    }

    overall_verdict = _verdict_from_gates(all_gates)
    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "three_plane_isolated": THREE_PLANE_ISOLATED,
        "now_ms": now_ms,
        "now_utc": _ms_to_iso_utc(now_ms),
        "overall_verdict": overall_verdict,
        "summary": {
            "overall_verdict": overall_verdict,
            "track1_verdict": track1["verdict"],
            "track2_verdict": track2["verdict"],
            "total_gates": total_gates,
            "system_ok_count": ok_count,
            "system_blocker_count": len(system_blockers),
            "owner_action_count": len(owner_checklist),
            "warn_count": warn_count,
            "readiness_pct": _dec_str(readiness_pct, 2),
            "system_blockers_count": len(system_blockers),
            "pre_account_engineering_ready": not system_blockers,
            "readiness_state": (
                READINESS_STATE_BLOCKED
                if system_blockers
                else READINESS_STATE_ACCOUNT
                if owner_checklist
                else READINESS_STATE_GREEN
            ),
        },
        "track1_flashloan_mev": track1,
        "track2_funded_mainnet": track2,
        "tracks": tracks,
        "system_blockers": system_blockers,
        "owner_checklist": owner_checklist,
    }
    canonical = _canonical_json(payload)
    digest = hashlib.sha256(canonical).hexdigest()
    result = json.loads(canonical.decode("ascii"))
    result["content_sha256"] = digest
    return result


def _check_snapshot_json(value: object) -> None:
    if type(value) is dict:
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValueError("non-string JSON key")
            if _ETH_ADDR_ANY_RE.search(k):
                raise ValueError("unmasked address in key")
            _check_snapshot_json(v)
    elif type(value) is list:
        for item in value:
            _check_snapshot_json(item)
    elif type(value) is str:
        if _ETH_ADDR_ANY_RE.search(value):
            raise ValueError("snapshot contains unmasked 0x address")
        for pat in _SECRET_LEAK_RES:
            if pat.search(value):
                raise ValueError("snapshot contains forbidden secret literal")
    elif value is not None and type(value) not in (bool, int):
        raise ValueError(f"non-canonical JSON primitive type: {type(value).__name__}")


def verify_tuesday_golive_snapshot(snapshot: Mapping[str, Any]) -> bool:
    """Verify schema, Lane A safety flags, zero secret/address leaks, verdict consistency, and SHA-256."""
    try:
        if not isinstance(snapshot, Mapping):
            return False
        if set(snapshot.keys()) != _SNAPSHOT_FIELDS:
            return False
        payload = dict(snapshot)
        claimed = payload.pop("content_sha256")
        if not isinstance(claimed, str) or not _SHA256_HEX_RE.fullmatch(claimed):
            return False
        if (
            payload["schema"] != SCHEMA
            or payload["paper_shadow_only"] is not True
            or payload["live_order_capable"] is not False
            or payload["three_plane_isolated"] is not True
        ):
            return False
        _validate_clock(payload["now_ms"], "now_ms")
        verdict = payload["overall_verdict"]
        if verdict not in VALID_VERDICTS:
            return False

        blockers = payload["system_blockers"]
        owners = payload["owner_checklist"]
        if type(blockers) is not list or type(owners) is not list:
            return False
        expected_verdict = (
            VERDICT_BLOCKED_SYSTEM_FAULTS
            if blockers
            else VERDICT_HOLD_OWNER_GATES
            if owners
            else VERDICT_GO
        )
        if verdict != expected_verdict:
            return False

        summary = payload["summary"]
        if type(summary) is not dict:
            return False
        if "pre_account_engineering_ready" in summary:
            if (
                summary["pre_account_engineering_ready"] is not (len(blockers) == 0)
                or summary.get("system_blockers_count") != len(blockers)
                or type(summary.get("system_blockers_count")) is not int
            ):
                return False

        tracks = payload["tracks"]
        if type(tracks) is not dict:
            return False
        t1 = payload["track1_flashloan_mev"]
        t2 = payload["track2_funded_mainnet"]
        if type(t1) is not dict or type(t2) is not dict:
            return False
        for tkey, expected_t in (
            ("monday_zero_capital_mev", t1),
            ("tuesday_funded_hl_strategies", t2),
        ):
            tb = tracks.get(tkey)
            if type(tb) is not dict:
                return False
            tb_verdict = tb.get("verdict")
            if tb_verdict not in VALID_VERDICTS or tb_verdict != expected_t.get("verdict"):
                return False
            if tb.get("ready") is not (tb_verdict == VERDICT_GO):
                return False

        _check_snapshot_json(payload)
        recomputed = hashlib.sha256(_canonical_json(payload)).hexdigest()
        return hmac.compare_digest(claimed, recomputed)
    except (ValueError, TypeError, RecursionError):
        return False


# ---------------------------------------------------------------------------
# Deterministic Offline Sample Builder & Atomic Snapshot Writer
# ---------------------------------------------------------------------------

def _write_snapshot_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            tmp_path = Path(stream.name)
            stream.write(_canonical_json(payload) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def build_offline_sample_snapshot(*, now_ms: int = OFFLINE_SAMPLE_NOW_MS) -> dict[str, Any]:
    """Build a deterministic self-contained offline sample snapshot (HOLD_OWNER_GATES)."""
    now_ms = _validate_clock(now_ms, "now_ms")
    now_iso = _ms_to_iso_utc(now_ms)
    recent_iso = _ms_to_iso_utc(max(0, now_ms - 300_000))

    with TemporaryDirectory(prefix="apex_tuesday_sample_") as tmp_dir:
        root = Path(tmp_dir)
        # Track 1 fixture: sealed contract + matching bytecode + fresh keeper, owner .env disarmed
        sol_rel = "contracts/ApexAtomicFlashExecutor.sol"
        sol_text = "// SPDX-License-Identifier: MIT\npragma solidity 0.8.39;\ncontract ApexAtomicFlashExecutor {}\n"
        pkg_rel = "mev_bot/package.json"
        pkg_text = json.dumps({"name": "apex-mev-kit", "dependencies": {"ethers": "6.16.0"}}, indent=2) + "\n"
        for rel, content in ((sol_rel, sol_text), (pkg_rel, pkg_text)):
            fp = root / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8")

        sample_bytecode = "0x6080604052"
        bc_sha = hashlib.sha256(sample_bytecode.encode("utf-8")).hexdigest()
        lock_doc = {
            "schema": LAUNCH_LOCK_SCHEMA,
            "owner": "Phantom-X-007",
            "sealedAtUtc": "2026-11-26T03:21:55.915Z",
            "lockedFileCount": 2,
            "expectedBytecodeSha256": bc_sha,
            "files": {
                sol_rel: hashlib.sha256(sol_text.encode("utf-8")).hexdigest(),
                pkg_rel: hashlib.sha256(pkg_text.encode("utf-8")).hexdigest(),
            },
        }
        (root / "mev_bot" / "launch_lock.json").write_text(json.dumps(lock_doc, indent=2), encoding="utf-8")

        art_path = root / "mev_bot" / "artifacts" / "ApexAtomicFlashExecutor.json"
        art_path.parent.mkdir(parents=True, exist_ok=True)
        art_path.write_text(
            json.dumps({
                "contractName": "ApexAtomicFlashExecutor",
                "compilerVersion": "0.8.39+commit.sample",
                "bytecodeSha256": bc_sha,
                "deployedBytecodeBytes": 4096,
                "bytecode": sample_bytecode,
            }),
            encoding="utf-8",
        )

        keeper_path = root / "state" / "paper" / "mev_bot" / "keeper_status.json"
        keeper_path.parent.mkdir(parents=True, exist_ok=True)
        keeper_path.write_text(
            json.dumps({
                "asOfUtc": recent_iso,
                "mode": "dry_run",
                "executor": "0x1111111111111111111111111111111111111111",
                "virtualExecutor": True,
                "armed": False,
                "breaker": {"tripped": False},
                "lastBlock": 12345678,
                "scans": 42,
                "pools": [{"label": "HYPE/USDC"}],
                "dailyGasHype": "0.0",
                "totals": {"wouldCaptureUsd": "12.50"},
            }),
            encoding="utf-8",
        )

        # Track 2 fixture: all system checks green, protected OMS switches OFF & disarmed (owner gates)
        oms_path = root / "apex" / "live" / "oms_switches.py"
        oms_path.parent.mkdir(parents=True, exist_ok=True)
        oms_path.write_text(
            "\n".join(f"{name} = False" for name in ALL_OMS_SWITCHES) + "\n",
            encoding="utf-8",
        )

        mainnet_dir = root / "state" / "mainnet"
        mainnet_dir.mkdir(parents=True, exist_ok=True)
        (mainnet_dir / "config.json").write_text(
            json.dumps({
                "cap_usd": 5000,
                "max_dd": 0.10,
                "max_day": 0.03,
                "runner": "stack_combo",
                "exch_stops": True,
                "address": "0x2222222222222222222222222222222222222222",
                "agent_address": "0x3333333333333333333333333333333333333333",
            }),
            encoding="utf-8",
        )
        (mainnet_dir / "readiness.json").write_text(
            json.dumps({
                "ran": recent_iso,
                "ready": False,
                "cap_usd": 5000,
                "items": [
                    {"key": "account", "ok": True, "who": "system", "detail": "equity $5,000.00"},
                    {"key": "mode", "ok": True, "who": "owner", "detail": "unifiedAccount"},
                    {"key": "agent_approved", "ok": True, "who": "owner", "detail": "approved"},
                    {"key": "funds", "ok": True, "who": "owner", "detail": "$5,000.00"},
                    {"key": "within_cap", "ok": True, "who": "owner", "detail": "within cap"},
                    {"key": "flat_start", "ok": True, "who": "owner", "detail": "flat"},
                    {"key": "approved", "ok": True, "who": "owner", "detail": "approved"},
                    {"key": "testnet", "ok": True, "who": "system", "detail": "ran 0.2 h ago, no failed orders in 24 h"},
                    {"key": "clock", "ok": True, "who": "owner", "detail": "PC clock: +0.2 s"},
                    {"key": "armed", "ok": False, "who": "owner", "detail": "disarmed"},
                ],
            }),
            encoding="utf-8",
        )
        (mainnet_dir / "dry_run.json").write_text(
            json.dumps({
                "ran": recent_iso,
                "ok": True,
                "preview": False,
                "cap_usd": 5000,
                "orders": 12,
                "failed": 0,
                "held_back": [],
            }),
            encoding="utf-8",
        )
        health_path = root / "state" / "fund" / "health.json"
        health_path.parent.mkdir(parents=True, exist_ok=True)
        health_path.write_text(
            json.dumps({"clock": {"skew_s": "0.2", "prev_skew_s": "0.1", "at": now_iso}}),
            encoding="utf-8",
        )

        snap = build_tuesday_golive_snapshot(
            root,
            now_ms=now_ms,
            expected_sealed_bytecode_sha256=None,
        )
        if not verify_tuesday_golive_snapshot(snap):
            raise RuntimeError("offline sample snapshot failed self-verification")
        return snap


# ---------------------------------------------------------------------------
# CLI Entry Point
# ---------------------------------------------------------------------------

def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.tuesday_golive_preflight",
        description="Unified Dual-Track Tuesday Go-Live Mission-Control Preflight & Readiness Certifier (Lane A).",
    )
    parser.add_argument("--root", type=Path, default=Path("."), help="Repository root directory to audit.")
    parser.add_argument("--out", type=Path, default=None, help="Atomic JSON output path.")
    parser.add_argument(
        "--offline-sample",
        action="store_true",
        help="Generate a deterministic offline sample preflight snapshot instead of scanning --root.",
    )
    parser.add_argument(
        "--now-ms",
        type=int,
        default=None,
        help="Explicit UTC timestamp in epoch milliseconds (defaults to current UTC time for --root, fixed constant for --offline-sample).",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print canonical snapshot JSON to stdout.")
    args = parser.parse_args(argv)

    if args.offline_sample:
        now_ms = OFFLINE_SAMPLE_NOW_MS if args.now_ms is None else args.now_ms
        snapshot = build_offline_sample_snapshot(now_ms=now_ms)
    else:
        now_ms = (
            int((datetime.now(timezone.utc) - _EPOCH_UTC) // timedelta(milliseconds=1))
            if args.now_ms is None
            else args.now_ms
        )
        snapshot = build_tuesday_golive_snapshot(args.root, now_ms=now_ms)

    if args.out is not None:
        _write_snapshot_atomic(args.out, snapshot)

    if args.as_json or args.out is None:
        print(_canonical_json(snapshot).decode("ascii"))
    else:
        s = snapshot["summary"]
        print(
            f"[TUESDAY_GOLIVE] verdict={s['overall_verdict']} "
            f"track1={s['track1_verdict']} track2={s['track2_verdict']} "
            f"ok={s['system_ok_count']}/{s['total_gates']} "
            f"blockers={s['system_blocker_count']} owner_gates={s['owner_action_count']} "
            f"pre_account_ready={s['pre_account_engineering_ready']} "
            f"sha256={snapshot['content_sha256'][:16]}..."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
