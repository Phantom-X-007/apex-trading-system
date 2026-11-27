"""Offline multi-region VPS, multi-RPC failover, NTP clock-skew & DNS resilience watchdog.

Pure Lane A (PAPER_SHADOW_ONLY = True, LIVE_ORDER_CAPABLE = False).
Performs zero network I/O, touches zero live money-path modules, scrubs all RPC URL
credentials/tokens immediately on ingestion, masks all 0x hex addresses, uses exact
Decimal arithmetic with explicit now_ms, and emits tamper-evident SHA-256 snapshots.

Usage:
    python -m apex.infra_resilience_monitor --offline-sample --out state/infra_resilience.json
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from pathlib import Path
from tempfile import NamedTemporaryFile

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.infra_resilience.v1"

# --------------------------------------------------------------------------- enums & constants
PRIMARY_PRIVATE = "PRIMARY_PRIVATE"
SECONDARY_PRIVATE = "SECONDARY_PRIVATE"
FALLBACK_PUBLIC = "FALLBACK_PUBLIC"
RPC_TIERS: tuple[str, ...] = (PRIMARY_PRIVATE, SECONDARY_PRIVATE, FALLBACK_PUBLIC)
_TIER_PRIORITY: dict[str, int] = {
    PRIMARY_PRIVATE: 0,
    SECONDARY_PRIVATE: 1,
    FALLBACK_PUBLIC: 2,
}
_PRIVATE_TIERS: frozenset[str] = frozenset({PRIMARY_PRIVATE, SECONDARY_PRIVATE})

REDUNDANT_PRIVATE = "REDUNDANT_PRIVATE"
SINGLE_PRIVATE_SPOF = "SINGLE_PRIVATE_SPOF"
PUBLIC_ONLY_UNCOMPETITIVE = "PUBLIC_ONLY_UNCOMPETITIVE"
OUTAGE_FAIL_CLOSED = "OUTAGE_FAIL_CLOSED"
RPC_REDUNDANCY_GRADES: tuple[str, ...] = (
    REDUNDANT_PRIVATE,
    SINGLE_PRIVATE_SPOF,
    PUBLIC_ONLY_UNCOMPETITIVE,
    OUTAGE_FAIL_CLOSED,
)

MEV_TOKYO_VPS = "MEV_TOKYO_VPS"
MAINNET_EXEC_HOST = "MAINNET_EXEC_HOST"
BACKUP_WATCHDOG = "BACKUP_WATCHDOG"
HOST_ROLES: tuple[str, ...] = (MEV_TOKYO_VPS, MAINNET_EXEC_HOST, BACKUP_WATCHDOG)

PRODUCTION_READY = "PRODUCTION_READY"
DEGRADED_WARN = "DEGRADED_WARN"
NOT_SAFE_FOR_LIVE = "NOT_SAFE_FOR_LIVE"
HOST_GRADES: tuple[str, ...] = (PRODUCTION_READY, DEGRADED_WARN, NOT_SAFE_FOR_LIVE)
_GRADE_SEVERITY: dict[str, int] = {
    PRODUCTION_READY: 0,
    DEGRADED_WARN: 1,
    NOT_SAFE_FOR_LIVE: 2,
}

# Exact arithmetic bounds
_CONTEXT = Context(prec=80, rounding=ROUND_HALF_EVEN)
_ZERO = Decimal(0)
_HUNDRED = Decimal(100)
_SCORE_STEP = Decimal("0.01")
_MAX_INT = 2**63 - 1
Numeric = Decimal | int | str | float

# Security & redaction patterns
_ADDRESS_RE = re.compile(r"0x[0-9a-fA-F]{40,}", re.ASCII)
_SCHEME_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*://)(.*)$")
_VERSION_SEG_RE = re.compile(r"^v\d+$", re.IGNORECASE | re.ASCII)
_RAW_QUERY_SECRET_RE = re.compile(r"\?(?!\[redacted\](?:$|\s|#))")
_RAW_VERSION_TOKEN_RE = re.compile(r"/v\d+/(?!\[redacted\](?:$|/|\?|#|\s))", re.IGNORECASE | re.ASCII)
_RAW_USERINFO_SECRET_RE = re.compile(r"://(?!\[redacted\]@)[^/\s@]+@")

_SECRET_PATH_PREFIXES: frozenset[str] = frozenset({
    "key", "apikey", "api-key", "api_key", "token", "auth", "secret",
    "project", "projects", "endpoint", "endpoints", "ext", "access",
    "pass", "credential", "credentials",
})
_SAFE_RPC_PATH_WORDS: frozenset[str] = frozenset({
    "api", "rpc", "evm", "hyperevm", "mainnet", "testnet", "eth", "jsonrpc",
    "http", "https", "ws", "wss", "public", "private", "info", "exchange",
    "node", "chain", "hl", "hyperliquid", "status", "health", "arbitrum",
    "optimism", "base", "polygon", "solana",
})

_FORBIDDEN_EXACT_KEYS: frozenset[str] = frozenset({
    "key", "pwd", "auth", "token", "seed", "cookie", "authorization",
})
_FORBIDDEN_KEY_MARKERS: tuple[str, ...] = (
    "apikey", "privatekey", "privkey", "secret", "password", "passphrase", "credential",
    "mnemonic", "bearer", "accesskey", "authkey", "encryptionkey",
    "sessionkey", "signingkey", "sshkey", "walletkey",
    "accesstoken", "refreshtoken", "keystore", "customer",
)

_REMEDIATIONS: dict[str, str] = {
    "INVALID_TELEMETRY": "Repair malformed/non-finite telemetry emitter and verify schema before re-evaluating.",
    "STALE_TELEMETRY": "Restore telemetry publisher freshness within configured staleness SLA.",
    "MISSING_TELEMETRY": "Verify telemetry agent liveness for missing expected endpoint or host.",
    "CONFLICTING_TELEMETRY": "Eliminate duplicate conflicting telemetry emitters for the same timestamp.",
    "FUTURE_TELEMETRY_REJECTED": "Reject future-dated telemetry and audit emitter wall-clock synchronization.",
    "BIG_BLOCKS_LEAK_CRIT": (
        "CRITICAL: Immediately remove/reconfigure operator RPC using HyperEVM big blocks (60s) "
        "back to small blocks (1s) before any live execution."
    ),
    "BLOCK_LAG_EXCEEDED": "Fail over away from lagging RPC (>2 blocks behind highest valid peer) and resync node.",
    "WS_DISCONNECTED": "Restore WebSocket subscription on RPC endpoint before promoting back to primary.",
    "ERROR_RATE_EXCEEDED": "Drain RPC endpoint exceeding error-rate SLA and inspect upstream quota/health.",
    "RTT_TIMEOUT_EXCEEDED": "Replace high-latency RPC endpoint (>2000ms RTT) with regional low-latency provider.",
    "RTT_ELEVATED_WARN": "Monitor elevated RPC RTT (>250ms) and verify regional proximity to Tokyo/execution host.",
    "ERROR_RATE_NONZERO_WARN": "Inspect non-zero RPC error rate and confirm rate-limit headroom.",
    "BLOCK_LAG_MINOR_WARN": "Monitor minor RPC block lag (1-2 blocks) for drift toward lag cutoff.",
    "OUTAGE_FAIL_CLOSED": "CRITICAL: Zero eligible RPC endpoints; hold live execution disarmed until private RPCs recover.",
    "PUBLIC_ONLY_UNCOMPETITIVE": (
        "CRITICAL: Only public fallback RPC is healthy; restore at least two independent private RPCs before live go-live."
    ),
    "SINGLE_PRIVATE_SPOF": (
        "Provision a second independent private RPC provider to remove single-provider SPOF."
    ),
    "CLOCK_GATE_FAIL": (
        "CRITICAL: Resync NTP daemon (chrony/w32tm) so |ntp_skew_ms| <= 1000ms and ntp_measured_age_s <= 10800s."
    ),
    "NTP_SKEW_ELEVATED_WARN": "Tighten NTP discipline so |ntp_skew_ms| stays <= 250ms.",
    "HOST_SLEEP_HAZARD": (
        "CRITICAL: Migrate execution off sleep-capable/residential host to always-on VPS with >=99.5% 7d uptime "
        "and disable OS sleep/hibernation."
    ),
    "NONZERO_AVAILABILITY_GAP_WARN": "Audit observed host availability gap and confirm no sleep/network drop occurred.",
    "DNS_TOTAL_OUTAGE_CRIT": (
        "CRITICAL: Both primary DNS and DNS-over-HTTPS (DoH) fallback failed; restore redundant resolvers before arming."
    ),
    "DNS_PRIMARY_FAIL_DOH_ACTIVE_WARN": "Primary DNS failed (operating on DoH fallback); restore primary resolver.",
    "DNS_DOH_FALLBACK_UNAVAILABLE_WARN": (
        "Configure and verify DNS-over-HTTPS (DoH) fallback resolver to survive ISP/upstream DNS outages."
    ),
    "DEAD_MAN_SWITCH_ALERT": (
        "CRITICAL: Dead-man switch heartbeat > 300s stale; inspect host liveness and failover watchdog immediately."
    ),
    "DISK_SPACE_CRIT": "CRITICAL: Free disk space immediately (<10% free) to prevent ledger/state write failure.",
    "DISK_SPACE_LOW_WARN": "Rotate logs/artifacts to restore >=20% free disk headroom.",
    "RAM_FREE_CRIT": "CRITICAL: Free RAM critically low (<10%); investigate memory leak before OOM kill.",
    "RAM_FREE_LOW_WARN": "Monitor host memory pressure (<20% free RAM) and trim non-essential processes.",
    "NO_HOSTS_REPORTED": "CRITICAL: Zero hosts reported; fail closed until production host telemetry arrives.",
}

_SNAPSHOT_FIELDS: frozenset[str] = frozenset({
    "schema",
    "paper_shadow_only",
    "live_order_capable",
    "now_ms",
    "summary",
    "rpc_pool",
    "hosts",
    "alerts",
    "remediations",
    "content_sha256",
})


# --------------------------------------------------------------------------- validation & sanitization helpers
def mask_addresses(text: str) -> str:
    """Replace any 0x + >=40 hex character sequence with a deterministic SHA-256 tag."""
    if not isinstance(text, str):
        raise ValueError("text must be a string")

    def _replace(match: re.Match[str]) -> str:
        digest = hashlib.sha256(match.group(0).lower().encode("ascii")).hexdigest()[:16]
        return f"[address:{digest}]"

    return _ADDRESS_RE.sub(_replace, text)


def sanitize_url_hint(url_hint: str) -> str:
    """Immediately scrub query strings, fragments, userinfo, API-key path tokens, and 0x addresses.

    Examples:
        https://rpc.example.com/v2/SECRET123       -> https://rpc.example.com/v2/[redacted]
        https://rpc.example.com/v3/SECRETKEY456    -> https://rpc.example.com/v3/[redacted]
        https://rpc.example.com/evm?api_key=SECRET -> https://rpc.example.com/evm?[redacted]
        https://user:pass@rpc.example.com/evm      -> https://[redacted]@rpc.example.com/evm
    """
    if not isinstance(url_hint, str):
        raise ValueError("url_hint must be a string")
    raw = url_hint.strip()
    if not raw or not raw.isprintable() or len(raw) > 2048 or any(ch.isspace() for ch in raw):
        raise ValueError("url_hint must be a non-empty printable URL without whitespace")

    # Mask 0x addresses first so raw wallet/key hex never survives anywhere in host or path.
    cleaned = mask_addresses(raw)

    # Separate fragment and query string; never retain query/fragment contents.
    has_fragment = False
    if "#" in cleaned:
        cleaned, _frag = cleaned.split("#", 1)
        has_fragment = True

    has_query = False
    if "?" in cleaned:
        cleaned, _query = cleaned.split("?", 1)
        has_query = True

    scheme = ""
    rest = cleaned
    scheme_match = _SCHEME_RE.match(cleaned)
    if scheme_match:
        scheme = scheme_match.group(1)
        rest = scheme_match.group(2)

    if "/" in rest:
        authority, path = rest.split("/", 1)
        has_path = True
    else:
        authority, path = rest, ""
        has_path = False

    if not authority:
        raise ValueError("url_hint must include a host")

    # Scrub userinfo (user:pass@host -> [redacted]@host)
    if "@" in authority:
        _userinfo, hostport = authority.rsplit("@", 1)
        if not hostport:
            raise ValueError("url_hint must include a host")
        authority = f"[redacted]@{hostport}"

    sanitized_path = ""
    if has_path:
        raw_segments = path.split("/")
        out_segments: list[str] = []
        expect_secret = False
        for seg in raw_segments:
            if seg == "":
                out_segments.append("")
                continue
            low = seg.lower()
            if expect_secret:
                out_segments.append("[redacted]")
                expect_secret = False
            elif seg == "[redacted]":
                out_segments.append("[redacted]")
                expect_secret = False
            elif _VERSION_SEG_RE.fullmatch(low) or low in _SECRET_PATH_PREFIXES:
                out_segments.append(seg)
                expect_secret = True
            elif low in _SAFE_RPC_PATH_WORDS:
                out_segments.append(seg)
                expect_secret = False
            else:
                out_segments.append("[redacted]")
                expect_secret = False
        sanitized_path = "/" + "/".join(out_segments)

    suffix = ""
    if has_query:
        suffix += "?[redacted]"
    if has_fragment:
        suffix += "#[redacted]"
    return f"{scheme}{authority}{sanitized_path}{suffix}"


def _check_keys(keys: Iterable[object]) -> None:
    for key in keys:
        if not isinstance(key, str) or _ADDRESS_RE.search(key):
            raise ValueError("invalid field name")
        normalized = re.sub(r"[^a-z0-9]", "", key.lower())
        if normalized in _FORBIDDEN_EXACT_KEYS or any(m in normalized for m in _FORBIDDEN_KEY_MARKERS):
            raise ValueError("forbidden private or secret key")


def _nonneg_int(value: object, field: str, *, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= _MAX_INT:
        raise ValueError(f"{field} must be an integer >= {minimum}")
    return value


def _boolean(value: object, field: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{field} must be a boolean")
    return value


def _decimal(
    value: object,
    field: str,
    *,
    signed: bool = False,
    maximum: Decimal | None = None,
) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, str, float)):
        raise ValueError(f"{field} must be a finite exact decimal")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{field} must be finite")
        raw = str(value)
    else:
        raw = value
    try:
        number = raw if isinstance(raw, Decimal) else Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError(f"{field} must be a finite exact decimal") from exc
    if not number.is_finite():
        raise ValueError(f"{field} must be finite")
    if not signed and number < 0:
        raise ValueError(f"{field} must be nonnegative")
    if maximum is not None and number > maximum:
        raise ValueError(f"{field} exceeds maximum {maximum}")
    if number.is_zero():
        return _ZERO
    if number.adjusted() > 29 or number.as_tuple().exponent < -30:
        raise ValueError(f"{field} exceeds supported decimal precision")
    return number.normalize(_CONTEXT.copy())


def _clean_identifier(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a non-empty string")
    stripped = value.strip()
    if not stripped or not stripped.isprintable() or len(stripped) > 128:
        raise ValueError(f"{field} must be a non-empty printable identifier <= 128 chars")
    return mask_addresses(stripped)


# --------------------------------------------------------------------------- data models
@dataclass(frozen=True)
class InfraResilienceConfig:
    rpc_stale_after_ms: int = 15_000
    max_block_lag: Decimal = Decimal(2)
    max_rpc_error_rate_pct: Decimal = Decimal(5)
    warn_rpc_rtt_ms: Decimal = Decimal(250)
    max_rpc_rtt_ms: Decimal = Decimal(2000)
    host_stale_after_ms: int = 60_000
    max_abs_ntp_skew_ms: Decimal = Decimal(1000)
    warn_abs_ntp_skew_ms: Decimal = Decimal(250)
    max_ntp_measured_age_s: Decimal = Decimal(10_800)
    min_uptime_7d_pct: Decimal = Decimal("99.5")
    max_heartbeat_age_s: Decimal = Decimal(300)
    min_disk_free_pct: Decimal = Decimal(10)
    warn_disk_free_pct: Decimal = Decimal(20)
    min_ram_free_pct: Decimal = Decimal(10)
    warn_ram_free_pct: Decimal = Decimal(20)

    def __post_init__(self) -> None:
        _nonneg_int(self.rpc_stale_after_ms, "rpc_stale_after_ms")
        _nonneg_int(self.host_stale_after_ms, "host_stale_after_ms")
        object.__setattr__(self, "max_block_lag", _decimal(self.max_block_lag, "max_block_lag"))
        object.__setattr__(
            self, "max_rpc_error_rate_pct", _decimal(self.max_rpc_error_rate_pct, "max_rpc_error_rate_pct", maximum=_HUNDRED)
        )
        warn_rtt = _decimal(self.warn_rpc_rtt_ms, "warn_rpc_rtt_ms")
        max_rtt = _decimal(self.max_rpc_rtt_ms, "max_rpc_rtt_ms")
        if warn_rtt > max_rtt:
            raise ValueError("warn_rpc_rtt_ms cannot exceed max_rpc_rtt_ms")
        object.__setattr__(self, "warn_rpc_rtt_ms", warn_rtt)
        object.__setattr__(self, "max_rpc_rtt_ms", max_rtt)

        warn_skew = _decimal(self.warn_abs_ntp_skew_ms, "warn_abs_ntp_skew_ms")
        max_skew = _decimal(self.max_abs_ntp_skew_ms, "max_abs_ntp_skew_ms")
        if warn_skew > max_skew:
            raise ValueError("warn_abs_ntp_skew_ms cannot exceed max_abs_ntp_skew_ms")
        object.__setattr__(self, "warn_abs_ntp_skew_ms", warn_skew)
        object.__setattr__(self, "max_abs_ntp_skew_ms", max_skew)

        object.__setattr__(
            self, "max_ntp_measured_age_s", _decimal(self.max_ntp_measured_age_s, "max_ntp_measured_age_s")
        )
        object.__setattr__(
            self, "min_uptime_7d_pct", _decimal(self.min_uptime_7d_pct, "min_uptime_7d_pct", maximum=_HUNDRED)
        )
        object.__setattr__(
            self, "max_heartbeat_age_s", _decimal(self.max_heartbeat_age_s, "max_heartbeat_age_s")
        )
        min_disk = _decimal(self.min_disk_free_pct, "min_disk_free_pct", maximum=_HUNDRED)
        warn_disk = _decimal(self.warn_disk_free_pct, "warn_disk_free_pct", maximum=_HUNDRED)
        if min_disk > warn_disk:
            raise ValueError("min_disk_free_pct cannot exceed warn_disk_free_pct")
        object.__setattr__(self, "min_disk_free_pct", min_disk)
        object.__setattr__(self, "warn_disk_free_pct", warn_disk)

        min_ram = _decimal(self.min_ram_free_pct, "min_ram_free_pct", maximum=_HUNDRED)
        warn_ram = _decimal(self.warn_ram_free_pct, "warn_ram_free_pct", maximum=_HUNDRED)
        if min_ram > warn_ram:
            raise ValueError("min_ram_free_pct cannot exceed warn_ram_free_pct")
        object.__setattr__(self, "min_ram_free_pct", min_ram)
        object.__setattr__(self, "warn_ram_free_pct", warn_ram)


@dataclass(frozen=True)
class RpcEndpointTelemetry:
    """Single RPC endpoint telemetry probe.

    `url_hint` is sanitized immediately in `__post_init__` so API keys, query
    tokens, userinfo, and 0x addresses never survive even in memory.
    """

    name: str
    url_hint: str
    tier: str
    rtt_ms: Numeric
    block_height: int
    error_rate_pct: Numeric
    ws_connected: bool
    using_big_blocks: bool
    timestamp_ms: int

    def __post_init__(self) -> None:
        if isinstance(self.name, str):
            object.__setattr__(self, "name", mask_addresses(self.name.strip()))
        if isinstance(self.url_hint, str) and self.url_hint.strip() and self.url_hint.isprintable() and not any(
            ch.isspace() for ch in self.url_hint.strip()
        ):
            try:
                object.__setattr__(self, "url_hint", sanitize_url_hint(self.url_hint))
            except ValueError:
                pass


@dataclass(frozen=True)
class RpcEndpointStatus:
    name: str
    url_hint: str | None
    tier: str | None
    timestamp_ms: int | None
    age_ms: int | None
    rtt_ms: Decimal | None
    block_height: int | None
    block_lag: Decimal | None
    error_rate_pct: Decimal | None
    ws_connected: bool | None
    using_big_blocks: bool | None
    eligible: bool
    faults: tuple[str, ...]
    warnings: tuple[str, ...]
    failover_rank: int | None = None


@dataclass(frozen=True)
class RpcPoolEvaluation:
    now_ms: int
    highest_valid_block_height: int | None
    endpoints: Mapping[str, RpcEndpointStatus]
    failover_order: tuple[str, ...]
    active_primary: str | None
    eligible_private_count: int
    eligible_public_count: int
    big_blocks_leak_detected: bool
    rpc_redundancy_grade: str
    critical_alerts: tuple[str, ...]
    warnings: tuple[str, ...]
    remediations: tuple[str, ...]


@dataclass(frozen=True)
class HostTelemetry:
    """Single host availability, NTP clock-skew, DNS resilience & heartbeat probe."""

    host_id: str
    host_role: str
    uptime_7d_pct: Numeric
    sleep_gaps_7d_count: int
    longest_gap_min: Numeric
    ntp_skew_ms: Numeric
    ntp_measured_age_s: Numeric
    dns_primary_ok: bool
    dns_doh_fallback_ok: bool
    heartbeat_age_s: Numeric
    disk_free_pct: Numeric
    ram_free_pct: Numeric
    timestamp_ms: int

    def __post_init__(self) -> None:
        if isinstance(self.host_id, str):
            object.__setattr__(self, "host_id", mask_addresses(self.host_id.strip()))


@dataclass(frozen=True)
class HostResilienceReport:
    host_id: str
    host_role: str | None
    now_ms: int
    timestamp_ms: int | None
    age_ms: int | None
    uptime_7d_pct: Decimal | None
    sleep_gaps_7d_count: int | None
    longest_gap_min: Decimal | None
    ntp_skew_ms: Decimal | None
    abs_ntp_skew_ms: Decimal | None
    ntp_measured_age_s: Decimal | None
    dns_primary_ok: bool | None
    dns_doh_fallback_ok: bool | None
    heartbeat_age_s: Decimal | None
    disk_free_pct: Decimal | None
    ram_free_pct: Decimal | None
    clock_gate_ok: bool
    dns_resilient: bool
    dead_man_ok: bool
    score: Decimal
    host_grade: str
    critical_faults: tuple[str, ...]
    warnings: tuple[str, ...]
    remediations: tuple[str, ...]


@dataclass(frozen=True)
class HostFleetEvaluation:
    now_ms: int
    hosts: Mapping[str, HostResilienceReport]
    fleet_grade: str
    grade_counts: Mapping[str, int]
    critical_alerts: tuple[str, ...]
    warnings: tuple[str, ...]
    remediations: tuple[str, ...]


_RPC_FIELDS = frozenset(f.name for f in fields(RpcEndpointTelemetry))
_HOST_FIELDS = frozenset(f.name for f in fields(HostTelemetry))


def _dedupe_remediations(codes: Iterable[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for code in codes:
        text = _REMEDIATIONS.get(code)
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return tuple(out)


# --------------------------------------------------------------------------- 1. Multi-RPC evaluator
def _extract_row(item: object, cls: type, allowed_fields: frozenset[str]) -> Mapping:
    if isinstance(item, cls):
        return vars(item)
    if not isinstance(item, Mapping):
        raise ValueError(f"expected {cls.__name__} or mapping")
    _check_keys(item)
    if item.keys() - allowed_fields:
        raise ValueError("unknown telemetry field")
    return item


def _validate_rpc_row(row: Mapping, name: str, timestamp_ms: int) -> RpcEndpointTelemetry:
    if row.keys() != _RPC_FIELDS:
        raise ValueError("rpc telemetry fields do not match schema")
    url_hint = sanitize_url_hint(row["url_hint"])
    tier = row["tier"]
    if not isinstance(tier, str) or tier not in RPC_TIERS:
        raise ValueError("unknown rpc tier")
    rtt_ms = _decimal(row["rtt_ms"], "rtt_ms")
    block_height = _nonneg_int(row["block_height"], "block_height")
    error_rate_pct = _decimal(row["error_rate_pct"], "error_rate_pct", maximum=_HUNDRED)
    ws_connected = _boolean(row["ws_connected"], "ws_connected")
    using_big_blocks = _boolean(row["using_big_blocks"], "using_big_blocks")
    return RpcEndpointTelemetry(
        name=name,
        url_hint=url_hint,
        tier=tier,
        rtt_ms=rtt_ms,
        block_height=block_height,
        error_rate_pct=error_rate_pct,
        ws_connected=ws_connected,
        using_big_blocks=using_big_blocks,
        timestamp_ms=timestamp_ms,
    )


def evaluate_rpc_pool(
    endpoints: Iterable[RpcEndpointTelemetry | Mapping],
    *,
    now_ms: int,
    config: InfraResilienceConfig = InfraResilienceConfig(),
    expected_endpoints: Iterable[str] = (),
) -> RpcPoolEvaluation:
    """Evaluate multi-RPC pool redundancy, block lag, big-blocks leak, and failover order.

    Future telemetry (`timestamp_ms > now_ms`) is ignored for strict causality.
    Invalid, conflicting, stale, lagging (> max_block_lag), disconnected, high-error,
    or big-blocks endpoints are disqualified fail-closed.
    """
    _nonneg_int(now_ms, "now_ms")
    grouped: dict[str, dict[int, RpcEndpointTelemetry]] = {
        _clean_identifier(name, "expected_endpoint"): {} for name in expected_endpoints
    }
    invalid: dict[str, str] = {}
    url_hints_fallback: dict[str, str | None] = {}

    with localcontext(_CONTEXT):
        for idx, item in enumerate(endpoints):
            row = _extract_row(item, RpcEndpointTelemetry, _RPC_FIELDS)
            raw_ts = row.get("timestamp_ms")
            valid_ts = type(raw_ts) is int and 0 <= raw_ts <= _MAX_INT
            if valid_ts and raw_ts > now_ms:
                continue
            try:
                name = _clean_identifier(row.get("name"), "name")
            except ValueError:
                name = f"__invalid_rpc_{idx}"
                grouped.setdefault(name, {})
                invalid[name] = "INVALID_TELEMETRY"
                continue
            bucket = grouped.setdefault(name, {})
            raw_hint = row.get("url_hint")
            if isinstance(raw_hint, str):
                try:
                    url_hints_fallback[name] = sanitize_url_hint(raw_hint)
                except ValueError:
                    url_hints_fallback.setdefault(name, None)
            if not valid_ts:
                invalid[name] = "INVALID_TELEMETRY"
                continue
            try:
                validated = _validate_rpc_row(row, name, raw_ts)
            except ValueError:
                invalid[name] = "INVALID_TELEMETRY"
                continue
            existing = bucket.get(raw_ts)
            if existing is not None and existing != validated:
                invalid[name] = "CONFLICTING_TELEMETRY"
                continue
            bucket[raw_ts] = validated

        latest_valid: dict[str, RpcEndpointTelemetry] = {}
        stale_names: set[str] = set()
        for name in sorted(grouped):
            if name in invalid or not grouped[name]:
                continue
            latest_ts = max(grouped[name])
            ep = grouped[name][latest_ts]
            latest_valid[name] = ep
            if now_ms - ep.timestamp_ms > config.rpc_stale_after_ms:
                stale_names.add(name)

        fresh_heights = [
            ep.block_height for name, ep in latest_valid.items() if name not in stale_names
        ]
        highest_block: int | None = max(fresh_heights) if fresh_heights else None
        highest_block_dec = Decimal(highest_block) if highest_block is not None else None

        statuses_raw: dict[str, RpcEndpointStatus] = {}
        for name in sorted(grouped):
            if name in invalid:
                fault = invalid[name]
                statuses_raw[name] = RpcEndpointStatus(
                    name=name,
                    url_hint=url_hints_fallback.get(name),
                    tier=None,
                    timestamp_ms=None,
                    age_ms=None,
                    rtt_ms=None,
                    block_height=None,
                    block_lag=None,
                    error_rate_pct=None,
                    ws_connected=None,
                    using_big_blocks=None,
                    eligible=False,
                    faults=(fault,),
                    warnings=(),
                )
                continue
            if name not in latest_valid:
                statuses_raw[name] = RpcEndpointStatus(
                    name=name,
                    url_hint=url_hints_fallback.get(name),
                    tier=None,
                    timestamp_ms=None,
                    age_ms=None,
                    rtt_ms=None,
                    block_height=None,
                    block_lag=None,
                    error_rate_pct=None,
                    ws_connected=None,
                    using_big_blocks=None,
                    eligible=False,
                    faults=("MISSING_TELEMETRY",),
                    warnings=(),
                )
                continue

            ep = latest_valid[name]
            age_ms = now_ms - ep.timestamp_ms
            faults: list[str] = []
            warnings: list[str] = []

            if name in stale_names:
                faults.append("STALE_TELEMETRY")

            if ep.using_big_blocks:
                faults.append("BIG_BLOCKS_LEAK_CRIT")

            block_lag: Decimal | None = None
            if highest_block_dec is not None:
                block_lag = (highest_block_dec - Decimal(ep.block_height)).normalize(_CONTEXT.copy())
                if block_lag.is_zero():
                    block_lag = _ZERO
                if block_lag > config.max_block_lag:
                    faults.append("BLOCK_LAG_EXCEEDED")
                elif block_lag > _ZERO:
                    warnings.append("BLOCK_LAG_MINOR_WARN")

            if not ep.ws_connected:
                faults.append("WS_DISCONNECTED")
            if ep.error_rate_pct > config.max_rpc_error_rate_pct:
                faults.append("ERROR_RATE_EXCEEDED")
            elif ep.error_rate_pct > _ZERO:
                warnings.append("ERROR_RATE_NONZERO_WARN")

            if ep.rtt_ms > config.max_rpc_rtt_ms:
                faults.append("RTT_TIMEOUT_EXCEEDED")
            elif ep.rtt_ms > config.warn_rpc_rtt_ms:
                warnings.append("RTT_ELEVATED_WARN")

            statuses_raw[name] = RpcEndpointStatus(
                name=name,
                url_hint=ep.url_hint,
                tier=ep.tier,
                timestamp_ms=ep.timestamp_ms,
                age_ms=age_ms,
                rtt_ms=ep.rtt_ms,
                block_height=ep.block_height,
                block_lag=block_lag,
                error_rate_pct=ep.error_rate_pct,
                ws_connected=ep.ws_connected,
                using_big_blocks=ep.using_big_blocks,
                eligible=not faults,
                faults=tuple(faults),
                warnings=tuple(warnings),
            )

        eligible_list = [st for st in statuses_raw.values() if st.eligible]
        eligible_list.sort(
            key=lambda st: (
                _TIER_PRIORITY[st.tier],
                st.block_lag if st.block_lag is not None else Decimal(10**9),
                st.error_rate_pct if st.error_rate_pct is not None else _HUNDRED,
                st.rtt_ms if st.rtt_ms is not None else Decimal(10**9),
                st.name,
            )
        )
        failover_order = tuple(st.name for st in eligible_list)
        rank_map = {name: rank for rank, name in enumerate(failover_order, start=1)}

        statuses: dict[str, RpcEndpointStatus] = {}
        for name, st in statuses_raw.items():
            statuses[name] = RpcEndpointStatus(
                name=st.name,
                url_hint=st.url_hint,
                tier=st.tier,
                timestamp_ms=st.timestamp_ms,
                age_ms=st.age_ms,
                rtt_ms=st.rtt_ms,
                block_height=st.block_height,
                block_lag=st.block_lag,
                error_rate_pct=st.error_rate_pct,
                ws_connected=st.ws_connected,
                using_big_blocks=st.using_big_blocks,
                eligible=st.eligible,
                faults=st.faults,
                warnings=st.warnings,
                failover_rank=rank_map.get(name),
            )

        eligible_private = sum(1 for st in eligible_list if st.tier in _PRIVATE_TIERS)
        eligible_public = sum(1 for st in eligible_list if st.tier == FALLBACK_PUBLIC)
        big_blocks_leak = any("BIG_BLOCKS_LEAK_CRIT" in st.faults for st in statuses.values())

        if eligible_private >= 2:
            grade = REDUNDANT_PRIVATE
        elif eligible_private == 1:
            grade = SINGLE_PRIVATE_SPOF
        elif eligible_public >= 1:
            grade = PUBLIC_ONLY_UNCOMPETITIVE
        else:
            grade = OUTAGE_FAIL_CLOSED

        pool_crits: list[str] = []
        pool_warns: list[str] = []
        if big_blocks_leak:
            pool_crits.append("BIG_BLOCKS_LEAK_CRIT")
        if grade == OUTAGE_FAIL_CLOSED:
            pool_crits.append("OUTAGE_FAIL_CLOSED")
        elif grade == PUBLIC_ONLY_UNCOMPETITIVE:
            pool_crits.append("PUBLIC_ONLY_UNCOMPETITIVE")
        elif grade == SINGLE_PRIVATE_SPOF:
            pool_warns.append("SINGLE_PRIVATE_SPOF")

        all_codes: list[str] = list(pool_crits) + list(pool_warns)
        for st in statuses.values():
            all_codes.extend(st.faults)
            all_codes.extend(st.warnings)
            for w in st.warnings:
                if w not in pool_warns:
                    pool_warns.append(w)

        return RpcPoolEvaluation(
            now_ms=now_ms,
            highest_valid_block_height=highest_block,
            endpoints=statuses,
            failover_order=failover_order,
            active_primary=failover_order[0] if failover_order else None,
            eligible_private_count=eligible_private,
            eligible_public_count=eligible_public,
            big_blocks_leak_detected=big_blocks_leak,
            rpc_redundancy_grade=grade,
            critical_alerts=tuple(pool_crits),
            warnings=tuple(pool_warns),
            remediations=_dedupe_remediations(all_codes),
        )


# --------------------------------------------------------------------------- 2. Host resilience scorer
def _validate_host_row(row: Mapping, host_id: str, timestamp_ms: int) -> HostTelemetry:
    if row.keys() != _HOST_FIELDS:
        raise ValueError("host telemetry fields do not match schema")
    host_role = row["host_role"]
    if not isinstance(host_role, str) or host_role not in HOST_ROLES:
        raise ValueError("unknown host_role")
    uptime_7d_pct = _decimal(row["uptime_7d_pct"], "uptime_7d_pct", maximum=_HUNDRED)
    sleep_gaps_7d_count = _nonneg_int(row["sleep_gaps_7d_count"], "sleep_gaps_7d_count")
    longest_gap_min = _decimal(row["longest_gap_min"], "longest_gap_min")
    ntp_skew_ms = _decimal(row["ntp_skew_ms"], "ntp_skew_ms", signed=True)
    ntp_measured_age_s = _decimal(row["ntp_measured_age_s"], "ntp_measured_age_s")
    dns_primary_ok = _boolean(row["dns_primary_ok"], "dns_primary_ok")
    dns_doh_fallback_ok = _boolean(row["dns_doh_fallback_ok"], "dns_doh_fallback_ok")
    heartbeat_age_s = _decimal(row["heartbeat_age_s"], "heartbeat_age_s")
    disk_free_pct = _decimal(row["disk_free_pct"], "disk_free_pct", maximum=_HUNDRED)
    ram_free_pct = _decimal(row["ram_free_pct"], "ram_free_pct", maximum=_HUNDRED)
    return HostTelemetry(
        host_id=host_id,
        host_role=host_role,
        uptime_7d_pct=uptime_7d_pct,
        sleep_gaps_7d_count=sleep_gaps_7d_count,
        longest_gap_min=longest_gap_min,
        ntp_skew_ms=ntp_skew_ms,
        ntp_measured_age_s=ntp_measured_age_s,
        dns_primary_ok=dns_primary_ok,
        dns_doh_fallback_ok=dns_doh_fallback_ok,
        heartbeat_age_s=heartbeat_age_s,
        disk_free_pct=disk_free_pct,
        ram_free_pct=ram_free_pct,
        timestamp_ms=timestamp_ms,
    )


def _fail_closed_host_report(host_id: str, now_ms: int, fault: str) -> HostResilienceReport:
    return HostResilienceReport(
        host_id=host_id,
        host_role=None,
        now_ms=now_ms,
        timestamp_ms=None,
        age_ms=None,
        uptime_7d_pct=None,
        sleep_gaps_7d_count=None,
        longest_gap_min=None,
        ntp_skew_ms=None,
        abs_ntp_skew_ms=None,
        ntp_measured_age_s=None,
        dns_primary_ok=None,
        dns_doh_fallback_ok=None,
        heartbeat_age_s=None,
        disk_free_pct=None,
        ram_free_pct=None,
        clock_gate_ok=False,
        dns_resilient=False,
        dead_man_ok=False,
        score=Decimal("0.00"),
        host_grade=NOT_SAFE_FOR_LIVE,
        critical_faults=(fault,),
        warnings=(),
        remediations=_dedupe_remediations((fault,)),
    )


def _score_validated_host(
    host: HostTelemetry, now_ms: int, config: InfraResilienceConfig
) -> HostResilienceReport:
    age_ms = now_ms - host.timestamp_ms
    abs_skew = host.ntp_skew_ms.copy_abs()
    if abs_skew.is_zero():
        abs_skew = _ZERO

    critical_faults: list[str] = []
    warnings: list[str] = []

    if age_ms > config.host_stale_after_ms:
        critical_faults.append("STALE_TELEMETRY")

    clock_gate_ok = (
        abs_skew <= config.max_abs_ntp_skew_ms
        and host.ntp_measured_age_s <= config.max_ntp_measured_age_s
    )
    if not clock_gate_ok:
        critical_faults.append("CLOCK_GATE_FAIL")
    elif abs_skew > config.warn_abs_ntp_skew_ms:
        warnings.append("NTP_SKEW_ELEVATED_WARN")

    if host.sleep_gaps_7d_count > 0 or host.uptime_7d_pct < config.min_uptime_7d_pct:
        critical_faults.append("HOST_SLEEP_HAZARD")
    elif host.longest_gap_min > _ZERO:
        warnings.append("NONZERO_AVAILABILITY_GAP_WARN")

    if not host.dns_primary_ok and not host.dns_doh_fallback_ok:
        critical_faults.append("DNS_TOTAL_OUTAGE_CRIT")
        dns_resilient = False
    elif not host.dns_primary_ok and host.dns_doh_fallback_ok:
        warnings.append("DNS_PRIMARY_FAIL_DOH_ACTIVE_WARN")
        dns_resilient = False
    elif host.dns_primary_ok and not host.dns_doh_fallback_ok:
        warnings.append("DNS_DOH_FALLBACK_UNAVAILABLE_WARN")
        dns_resilient = False
    else:
        dns_resilient = True

    dead_man_ok = host.heartbeat_age_s <= config.max_heartbeat_age_s
    if not dead_man_ok:
        critical_faults.append("DEAD_MAN_SWITCH_ALERT")

    if host.disk_free_pct < config.min_disk_free_pct:
        critical_faults.append("DISK_SPACE_CRIT")
    elif host.disk_free_pct < config.warn_disk_free_pct:
        warnings.append("DISK_SPACE_LOW_WARN")

    if host.ram_free_pct < config.min_ram_free_pct:
        critical_faults.append("RAM_FREE_CRIT")
    elif host.ram_free_pct < config.warn_ram_free_pct:
        warnings.append("RAM_FREE_LOW_WARN")

    if critical_faults:
        host_grade = NOT_SAFE_FOR_LIVE
    elif warnings:
        host_grade = DEGRADED_WARN
    else:
        host_grade = PRODUCTION_READY

    # Exact bounded resilience score
    if "STALE_TELEMETRY" in critical_faults:
        score = Decimal("0.00")
    else:
        ntp_pen = min(Decimal(25), max(_ZERO, abs_skew - Decimal(100)) / Decimal(36))
        if host.ntp_measured_age_s > config.max_ntp_measured_age_s:
            ntp_pen += Decimal(15)
        else:
            ntp_pen += min(Decimal(10), max(_ZERO, host.ntp_measured_age_s - Decimal(3600)) / Decimal(720))
        uptime_pen = min(
            Decimal(30),
            max(_ZERO, _HUNDRED - host.uptime_7d_pct) * Decimal(20)
            + Decimal(host.sleep_gaps_7d_count) * Decimal(15),
        )
        dns_pen = (
            Decimal(25)
            if (not host.dns_primary_ok and not host.dns_doh_fallback_ok)
            else Decimal(10)
            if not host.dns_primary_ok
            else Decimal(5)
            if not host.dns_doh_fallback_ok
            else _ZERO
        )
        hb_pen = min(Decimal(25), max(_ZERO, host.heartbeat_age_s - Decimal(60)) / Decimal(10))
        res_pen = min(
            Decimal(15),
            max(_ZERO, Decimal(20) - host.disk_free_pct) * Decimal("0.75")
            + max(_ZERO, Decimal(20) - host.ram_free_pct) * Decimal("0.75"),
        )
        raw_score = max(_ZERO, _HUNDRED - (ntp_pen + uptime_pen + dns_pen + hb_pen + res_pen))
        score = raw_score.quantize(_SCORE_STEP)

    return HostResilienceReport(
        host_id=host.host_id,
        host_role=host.host_role,
        now_ms=now_ms,
        timestamp_ms=host.timestamp_ms,
        age_ms=age_ms,
        uptime_7d_pct=host.uptime_7d_pct,
        sleep_gaps_7d_count=host.sleep_gaps_7d_count,
        longest_gap_min=host.longest_gap_min,
        ntp_skew_ms=host.ntp_skew_ms,
        abs_ntp_skew_ms=abs_skew,
        ntp_measured_age_s=host.ntp_measured_age_s,
        dns_primary_ok=host.dns_primary_ok,
        dns_doh_fallback_ok=host.dns_doh_fallback_ok,
        heartbeat_age_s=host.heartbeat_age_s,
        disk_free_pct=host.disk_free_pct,
        ram_free_pct=host.ram_free_pct,
        clock_gate_ok=clock_gate_ok and ("STALE_TELEMETRY" not in critical_faults),
        dns_resilient=dns_resilient and ("STALE_TELEMETRY" not in critical_faults),
        dead_man_ok=dead_man_ok and ("STALE_TELEMETRY" not in critical_faults),
        score=score,
        host_grade=host_grade,
        critical_faults=tuple(critical_faults),
        warnings=tuple(warnings),
        remediations=_dedupe_remediations(critical_faults + warnings),
    )


def evaluate_host_resilience(
    host: HostTelemetry | Mapping,
    *,
    now_ms: int,
    config: InfraResilienceConfig = InfraResilienceConfig(),
) -> HostResilienceReport:
    """Score a single host for uptime/sleep hazards, NTP clock skew, DNS resilience & heartbeat."""
    _nonneg_int(now_ms, "now_ms")
    row = _extract_row(host, HostTelemetry, _HOST_FIELDS)
    try:
        host_id = _clean_identifier(row.get("host_id"), "host_id")
    except ValueError:
        return _fail_closed_host_report("__invalid_host", now_ms, "INVALID_TELEMETRY")

    raw_ts = row.get("timestamp_ms")
    if type(raw_ts) is not int or not 0 <= raw_ts <= _MAX_INT:
        return _fail_closed_host_report(host_id, now_ms, "INVALID_TELEMETRY")
    if raw_ts > now_ms:
        return _fail_closed_host_report(host_id, now_ms, "FUTURE_TELEMETRY_REJECTED")

    with localcontext(_CONTEXT):
        try:
            validated = _validate_host_row(row, host_id, raw_ts)
        except ValueError:
            return _fail_closed_host_report(host_id, now_ms, "INVALID_TELEMETRY")
        return _score_validated_host(validated, now_ms, config)


def evaluate_host_fleet(
    hosts: HostTelemetry | Mapping | Iterable[HostTelemetry | Mapping],
    *,
    now_ms: int,
    config: InfraResilienceConfig = InfraResilienceConfig(),
    expected_hosts: Iterable[str] = (),
) -> HostFleetEvaluation:
    """Evaluate a fleet of hosts with strict causal filtering (`timestamp_ms <= now_ms`)."""
    _nonneg_int(now_ms, "now_ms")
    items: Iterable[HostTelemetry | Mapping] = (
        (hosts,) if isinstance(hosts, (HostTelemetry, Mapping)) else hosts
    )
    grouped: dict[str, dict[int, HostTelemetry]] = {
        _clean_identifier(hid, "expected_host"): {} for hid in expected_hosts
    }
    invalid: dict[str, str] = {}

    with localcontext(_CONTEXT):
        for idx, item in enumerate(items):
            row = _extract_row(item, HostTelemetry, _HOST_FIELDS)
            raw_ts = row.get("timestamp_ms")
            valid_ts = type(raw_ts) is int and 0 <= raw_ts <= _MAX_INT
            if valid_ts and raw_ts > now_ms:
                continue
            try:
                host_id = _clean_identifier(row.get("host_id"), "host_id")
            except ValueError:
                host_id = f"__invalid_host_{idx}"
                grouped.setdefault(host_id, {})
                invalid[host_id] = "INVALID_TELEMETRY"
                continue
            bucket = grouped.setdefault(host_id, {})
            if not valid_ts:
                invalid[host_id] = "INVALID_TELEMETRY"
                continue
            try:
                validated = _validate_host_row(row, host_id, raw_ts)
            except ValueError:
                invalid[host_id] = "INVALID_TELEMETRY"
                continue
            existing = bucket.get(raw_ts)
            if existing is not None and existing != validated:
                invalid[host_id] = "CONFLICTING_TELEMETRY"
                continue
            bucket[raw_ts] = validated

        reports: dict[str, HostResilienceReport] = {}
        for host_id in sorted(grouped):
            if host_id in invalid:
                reports[host_id] = _fail_closed_host_report(host_id, now_ms, invalid[host_id])
            elif not grouped[host_id]:
                reports[host_id] = _fail_closed_host_report(host_id, now_ms, "MISSING_TELEMETRY")
            else:
                latest_ts = max(grouped[host_id])
                reports[host_id] = _score_validated_host(grouped[host_id][latest_ts], now_ms, config)

    grade_counts = {
        grade: sum(1 for rep in reports.values() if rep.host_grade == grade)
        for grade in HOST_GRADES
    }
    crit_codes: list[str] = []
    warn_codes: list[str] = []
    if not reports:
        fleet_grade = NOT_SAFE_FOR_LIVE
        crit_codes.append("NO_HOSTS_REPORTED")
    else:
        worst_sev = max(_GRADE_SEVERITY[rep.host_grade] for rep in reports.values())
        fleet_grade = HOST_GRADES[worst_sev]
        for rep in reports.values():
            for code in rep.critical_faults:
                if code not in crit_codes:
                    crit_codes.append(code)
            for code in rep.warnings:
                if code not in warn_codes:
                    warn_codes.append(code)

    return HostFleetEvaluation(
        now_ms=now_ms,
        hosts=reports,
        fleet_grade=fleet_grade,
        grade_counts=grade_counts,
        critical_alerts=tuple(crit_codes),
        warnings=tuple(warn_codes),
        remediations=_dedupe_remediations(crit_codes + warn_codes),
    )


# --------------------------------------------------------------------------- 3. Snapshot, verification & causality
def _canonical_bytes(payload: Mapping) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("ascii")


def _decimal_json(value: object) -> str:
    if not isinstance(value, Decimal):
        raise TypeError("unsupported snapshot value")
    return format(value, "f")


def build_infra_resilience_snapshot(
    rpc_endpoints: Iterable[RpcEndpointTelemetry | Mapping],
    hosts: HostTelemetry | Mapping | Iterable[HostTelemetry | Mapping],
    *,
    now_ms: int,
    config: InfraResilienceConfig = InfraResilienceConfig(),
    expected_endpoints: Iterable[str] = (),
    expected_hosts: Iterable[str] = (),
) -> dict:
    """Build a deterministic, JSON-ready, SHA-256 tamper-evident resilience snapshot."""
    _nonneg_int(now_ms, "now_ms")
    rpc_eval = evaluate_rpc_pool(
        rpc_endpoints, now_ms=now_ms, config=config, expected_endpoints=expected_endpoints
    )
    fleet_eval = evaluate_host_fleet(
        hosts, now_ms=now_ms, config=config, expected_hosts=expected_hosts
    )

    rpc_critical = (
        rpc_eval.rpc_redundancy_grade in (OUTAGE_FAIL_CLOSED, PUBLIC_ONLY_UNCOMPETITIVE)
        or rpc_eval.big_blocks_leak_detected
    )
    if rpc_critical or fleet_eval.fleet_grade == NOT_SAFE_FOR_LIVE:
        overall_grade = NOT_SAFE_FOR_LIVE
    elif (
        rpc_eval.rpc_redundancy_grade == SINGLE_PRIVATE_SPOF
        or fleet_eval.fleet_grade == DEGRADED_WARN
        or bool(rpc_eval.warnings)
    ):
        overall_grade = DEGRADED_WARN
    else:
        overall_grade = PRODUCTION_READY

    go_live_ready = overall_grade == PRODUCTION_READY

    alerts: list[dict[str, str]] = []
    for code in rpc_eval.critical_alerts:
        alerts.append({"severity": "CRITICAL", "scope": "rpc_pool", "target": "pool", "code": code})
    for ep in rpc_eval.endpoints.values():
        for code in ep.faults:
            alerts.append({"severity": "CRITICAL", "scope": "rpc_endpoint", "target": ep.name, "code": code})
        for code in ep.warnings:
            alerts.append({"severity": "WARN", "scope": "rpc_endpoint", "target": ep.name, "code": code})
    if rpc_eval.rpc_redundancy_grade == SINGLE_PRIVATE_SPOF:
        alerts.append(
            {"severity": "WARN", "scope": "rpc_pool", "target": "pool", "code": "SINGLE_PRIVATE_SPOF"}
        )
    if not fleet_eval.hosts:
        alerts.append({"severity": "CRITICAL", "scope": "host_fleet", "target": "fleet", "code": "NO_HOSTS_REPORTED"})
    for rep in fleet_eval.hosts.values():
        for code in rep.critical_faults:
            alerts.append({"severity": "CRITICAL", "scope": "host", "target": rep.host_id, "code": code})
        for code in rep.warnings:
            alerts.append({"severity": "WARN", "scope": "host", "target": rep.host_id, "code": code})

    remediations: list[str] = []
    for text in (*rpc_eval.remediations, *fleet_eval.remediations):
        if text not in remediations:
            remediations.append(text)

    critical_count = sum(1 for a in alerts if a["severity"] == "CRITICAL")
    warning_count = sum(1 for a in alerts if a["severity"] == "WARN")

    payload = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "now_ms": now_ms,
        "summary": {
            "overall_grade": overall_grade,
            "go_live_ready": go_live_ready,
            "rpc_redundancy_grade": rpc_eval.rpc_redundancy_grade,
            "rpc_endpoint_count": len(rpc_eval.endpoints),
            "rpc_eligible_private_count": rpc_eval.eligible_private_count,
            "rpc_eligible_public_count": rpc_eval.eligible_public_count,
            "big_blocks_leak_detected": rpc_eval.big_blocks_leak_detected,
            "host_count": len(fleet_eval.hosts),
            "host_grade_counts": dict(fleet_eval.grade_counts),
            "critical_alert_count": critical_count,
            "warning_count": warning_count,
        },
        "rpc_pool": {
            "highest_valid_block_height": rpc_eval.highest_valid_block_height,
            "rpc_redundancy_grade": rpc_eval.rpc_redundancy_grade,
            "active_primary": rpc_eval.active_primary,
            "failover_order": list(rpc_eval.failover_order),
            "big_blocks_leak_detected": rpc_eval.big_blocks_leak_detected,
            "endpoints": [asdict(ep) for ep in rpc_eval.endpoints.values()],
            "critical_alerts": list(rpc_eval.critical_alerts),
            "warnings": list(rpc_eval.warnings),
            "remediations": list(rpc_eval.remediations),
        },
        "hosts": [asdict(rep) for rep in fleet_eval.hosts.values()],
        "alerts": alerts,
        "remediations": remediations,
    }
    snapshot = json.loads(json.dumps(payload, default=_decimal_json, allow_nan=False))
    snapshot["content_sha256"] = hashlib.sha256(_canonical_bytes(snapshot)).hexdigest()
    return snapshot


def _check_snapshot_tree(value: object) -> None:
    if isinstance(value, dict):
        _check_keys(value)
        for key, child in value.items():
            _check_snapshot_tree(key)
            _check_snapshot_tree(child)
    elif isinstance(value, list):
        for child in value:
            _check_snapshot_tree(child)
    elif isinstance(value, str):
        if _ADDRESS_RE.search(value):
            raise ValueError("unmasked 0x address in snapshot")
        if _RAW_QUERY_SECRET_RE.search(value):
            raise ValueError("unsanitized query string in snapshot")
        if _RAW_VERSION_TOKEN_RE.search(value):
            raise ValueError("unsanitized API key path token in snapshot")
        if _RAW_USERINFO_SECRET_RE.search(value):
            raise ValueError("unsanitized URL userinfo in snapshot")
    elif type(value) not in (bool, int, type(None)):
        raise ValueError("invalid JSON value type in snapshot")


def verify_infra_resilience_snapshot(snapshot: Mapping) -> bool:
    """Verify SHA-256 integrity (constant-time), schema, privacy & URL redaction invariants."""
    if (
        not isinstance(snapshot, Mapping)
        or snapshot.keys() != _SNAPSHOT_FIELDS
        or snapshot["schema"] != SCHEMA
        or snapshot["paper_shadow_only"] is not True
        or snapshot["live_order_capable"] is not False
        or not isinstance(snapshot["summary"], dict)
        or not isinstance(snapshot["rpc_pool"], dict)
        or not all(isinstance(snapshot[k], list) for k in ("hosts", "alerts", "remediations"))
    ):
        return False

    payload = dict(snapshot)
    expected = payload.pop("content_sha256")
    if not isinstance(expected, str) or re.fullmatch(r"[0-9a-f]{64}", expected) is None:
        return False
    try:
        _nonneg_int(payload["now_ms"], "now_ms")
        _check_snapshot_tree(payload)
        observed = hashlib.sha256(_canonical_bytes(payload)).hexdigest()
    except (TypeError, ValueError, RecursionError):
        return False
    return hmac.compare_digest(expected, observed)


def infra_resilience_digest_series(
    frames: Iterable[Mapping],
    *,
    config: InfraResilienceConfig = InfraResilienceConfig(),
) -> list[int]:
    """Causal digest series for `prove_causality`.

    Each frame is shaped as `{"now_ms": int, "rpc_endpoints": [...], "hosts": [...]}`.
    Observed endpoint names and host IDs carry forward strictly causally; invalid or
    non-monotonic frames emit a fixed invalid-frame digest without polluting state.
    """
    seen_endpoints: set[str] = set()
    seen_hosts: set[str] = set()
    digests: list[int] = []
    last_now = -1
    invalid_digest = int(
        hashlib.sha256(_canonical_bytes({"schema": SCHEMA, "error": "invalid_replay_frame"})).hexdigest(),
        16,
    )

    for frame in frames:
        try:
            if not isinstance(frame, Mapping) or frame.keys() != {"now_ms", "rpc_endpoints", "hosts"}:
                raise ValueError("invalid replay frame")
            now_ms = _nonneg_int(frame["now_ms"], "now_ms", minimum=last_now + 1)
            if not isinstance(frame["rpc_endpoints"], (list, tuple)) or not isinstance(
                frame["hosts"], (list, tuple)
            ):
                raise ValueError("invalid replay frame collections")
            snapshot = build_infra_resilience_snapshot(
                frame["rpc_endpoints"],
                frame["hosts"],
                now_ms=now_ms,
                config=config,
                expected_endpoints=sorted(seen_endpoints),
                expected_hosts=sorted(seen_hosts),
            )
        except ValueError:
            digests.append(invalid_digest)
            continue

        digests.append(int(snapshot["content_sha256"], 16))
        for ep in snapshot["rpc_pool"]["endpoints"]:
            name = ep["name"]
            if not name.startswith("__invalid_rpc_"):
                seen_endpoints.add(name)
        for rep in snapshot["hosts"]:
            hid = rep["host_id"]
            if not hid.startswith("__invalid_host"):
                seen_hosts.add(hid)
        last_now = now_ms

    return digests


# --------------------------------------------------------------------------- offline sample & atomic CLI
def _offline_sample() -> dict:
    now_ms = 1_795_752_000_000  # 2026-11-27T04:00:00Z
    rpcs = [
        RpcEndpointTelemetry(
            name="tokyo-primary-rpc",
            url_hint="https://hyperevm-tokyo.internal/v2/OFFLINE_SAMPLE_PLACEHOLDER",
            tier=PRIMARY_PRIVATE,
            rtt_ms=Decimal("18.5"),
            block_height=24_500_120,
            error_rate_pct=Decimal("0"),
            ws_connected=True,
            using_big_blocks=False,
            timestamp_ms=now_ms - 1_000,
        ),
        RpcEndpointTelemetry(
            name="sg-secondary-rpc",
            url_hint="https://hyperevm-sg.internal/v3/OFFLINE_SAMPLE_PLACEHOLDER?api_key=PLACEHOLDER",
            tier=SECONDARY_PRIVATE,
            rtt_ms=Decimal("42.0"),
            block_height=24_500_120,
            error_rate_pct=Decimal("0"),
            ws_connected=True,
            using_big_blocks=False,
            timestamp_ms=now_ms - 1_200,
        ),
        RpcEndpointTelemetry(
            name="hl-public-fallback",
            url_hint="https://rpc.hyperliquid.xyz/evm",
            tier=FALLBACK_PUBLIC,
            rtt_ms=Decimal("145.0"),
            block_height=24_500_120,
            error_rate_pct=Decimal("0"),
            ws_connected=True,
            using_big_blocks=False,
            timestamp_ms=now_ms - 1_500,
        ),
    ]
    hosts = [
        HostTelemetry(
            host_id="tokyo-mev-vps-01",
            host_role=MEV_TOKYO_VPS,
            uptime_7d_pct=Decimal("99.99"),
            sleep_gaps_7d_count=0,
            longest_gap_min=Decimal("0"),
            ntp_skew_ms=Decimal("12.4"),
            ntp_measured_age_s=Decimal("120"),
            dns_primary_ok=True,
            dns_doh_fallback_ok=True,
            heartbeat_age_s=Decimal("8"),
            disk_free_pct=Decimal("64.5"),
            ram_free_pct=Decimal("58.0"),
            timestamp_ms=now_ms - 2_000,
        ),
        HostTelemetry(
            host_id="hl-mainnet-exec-01",
            host_role=MAINNET_EXEC_HOST,
            uptime_7d_pct=Decimal("99.98"),
            sleep_gaps_7d_count=0,
            longest_gap_min=Decimal("0"),
            ntp_skew_ms=Decimal("-18.2"),
            ntp_measured_age_s=Decimal("240"),
            dns_primary_ok=True,
            dns_doh_fallback_ok=True,
            heartbeat_age_s=Decimal("12"),
            disk_free_pct=Decimal("71.0"),
            ram_free_pct=Decimal("62.5"),
            timestamp_ms=now_ms - 2_500,
        ),
        HostTelemetry(
            host_id="sg-watchdog-01",
            host_role=BACKUP_WATCHDOG,
            uptime_7d_pct=Decimal("100.00"),
            sleep_gaps_7d_count=0,
            longest_gap_min=Decimal("0"),
            ntp_skew_ms=Decimal("9.0"),
            ntp_measured_age_s=Decimal("180"),
            dns_primary_ok=True,
            dns_doh_fallback_ok=True,
            heartbeat_age_s=Decimal("15"),
            disk_free_pct=Decimal("80.0"),
            ram_free_pct=Decimal("75.0"),
            timestamp_ms=now_ms - 3_000,
        ),
    ]
    return build_infra_resilience_snapshot(rpcs, hosts, now_ms=now_ms)


def _write_snapshot_atomic(path: Path, snapshot: Mapping) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(_canonical_bytes(snapshot) + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline-sample", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    _write_snapshot_atomic(args.out, _offline_sample())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
