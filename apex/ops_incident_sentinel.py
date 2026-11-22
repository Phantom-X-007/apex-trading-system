"""APEX 24/7 Autonomous Incident Responder, Watchdog Sentinel & Safe Alert Dispatch Engine.

Why
  Day-1 live operations need one deterministic, fail-closed SRE watchdog that evaluates all
  12 trading-desk health invariants on every cycle, maps breaches onto a 5-tier advisory
  escalation state machine, prevents alert storms via fingerprint deduplication and cooldown
  backoff (with immediate P0 escalation and quiet-hours bypass), blocks SSRF webhook targets
  (Audit L-03), and scrubs secrets and wallet addresses from every outbound alert payload.

Contract
  - Pure Python stdlib ONLY. Zero network calls, zero disk writes, zero subprocesses.
  - Strictly advisory/signal-only: `mutated_live_state` is always `False` and `transmitted`
    is always `False`. Never modifies HALT/FLATTEN/ARMED flags or sends live HTTP requests.
  - Deterministic & JSON-safe (`json.dumps(..., allow_nan=False)`).
  - Full specification: `docs/pending/INCIDENT_SENTINEL_SPEC.md`.
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import hashlib
import ipaddress
import json
import math
import re
import time
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

# --------------------------------------------------------------------------- Canonical enums & constants

INVARIANT_NAMES: Tuple[str, ...] = (
    "feed_staleness",
    "ws_disconnect_storm",
    "clock_skew_ms",
    "rate_limit_exhaustion",
    "margin_utilization_spike",
    "adl_priority_spike",
    "kill_switch_desync",
    "reconciliation_drift",
    "live_slippage_blowout",
    "runner_heartbeat_missed",
    "disk_memory_pressure",
    "security_posture_regression",
)

SEVERITIES: Tuple[str, ...] = ("INFO", "P2", "P1", "P0")
SEVERITY_RANK: Dict[str, int] = {name: idx for idx, name in enumerate(SEVERITIES)}

ESCALATION_LEVELS: Tuple[str, ...] = (
    "NOMINAL",
    "DEGRADED_ALERT",
    "AUTO_PAUSE_ENTRIES_RECOMMENDED",
    "HALT_RECOMMENDED",
    "EMERGENCY_FLATTEN_RECOMMENDED",
)
ESCALATION_RANK: Dict[str, int] = {name: idx for idx, name in enumerate(ESCALATION_LEVELS)}

SUPPORTED_CHANNELS: Tuple[str, ...] = (
    "slack_webhook",
    "discord_webhook",
    "telegram_bot",
    "pagerduty_v2",
)

# Public webhook/alert hosts allowed by default (Audit L-03).
DEFAULT_ALLOWED_WEBHOOK_HOSTS: FrozenSet[str] = frozenset(
    {
        "hc-ping.com",
        "hchk.io",
        "ntfy.sh",
        "hooks.slack.com",
        "discord.com",
        "discordapp.com",
        "api.telegram.org",
        "events.pagerduty.com",
    }
)

# Explicitly blocked IP ranges (Audit L-03: private, loopback, link-local, Tailscale CGNAT, reserved).
BLOCKED_IP_NETWORKS: Tuple[ipaddress._BaseNetwork, ...] = (
    # IPv4 non-public / internal ranges
    ipaddress.ip_network("0.0.0.0/8"),         # "this network" / unspecified
    ipaddress.ip_network("10.0.0.0/8"),        # RFC 1918 private
    ipaddress.ip_network("100.64.0.0/10"),     # RFC 6598 CGNAT / Tailscale
    ipaddress.ip_network("127.0.0.0/8"),       # IPv4 loopback
    ipaddress.ip_network("169.254.0.0/16"),    # Link-local / cloud IMDS
    ipaddress.ip_network("172.16.0.0/12"),     # RFC 1918 private
    ipaddress.ip_network("192.0.0.0/24"),      # IETF protocol assignments
    ipaddress.ip_network("192.0.2.0/24"),      # TEST-NET-1
    ipaddress.ip_network("192.168.0.0/16"),    # RFC 1918 private
    ipaddress.ip_network("198.18.0.0/15"),     # Benchmarking
    ipaddress.ip_network("198.51.100.0/24"),   # TEST-NET-2
    ipaddress.ip_network("203.0.113.0/24"),    # TEST-NET-3
    ipaddress.ip_network("224.0.0.0/4"),       # Multicast
    ipaddress.ip_network("240.0.0.0/4"),       # Reserved / broadcast
    # IPv6 non-public / internal ranges
    ipaddress.ip_network("::/128"),            # Unspecified
    ipaddress.ip_network("::1/128"),           # Loopback
    ipaddress.ip_network("fc00::/7"),          # Unique local (ULA)
    ipaddress.ip_network("fe80::/10"),         # Link-local
    ipaddress.ip_network("ff00::/8"),          # Multicast
    ipaddress.ip_network("64:ff9b::/96"),      # NAT64 well-known
    ipaddress.ip_network("64:ff9b:1::/48"),    # NAT64 local-use
    ipaddress.ip_network("2001:db8::/32"),     # Documentation
)

_BLOCKED_HOST_EXACT: FrozenSet[str] = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
    }
)

_BLOCKED_HOST_SUFFIXES: Tuple[str, ...] = (
    ".localhost",
    ".localdomain",
    ".local",
    ".internal",
    ".home.arpa",
    ".ts.net",
)

_ASCII_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?)*$")
_NUMERIC_LABEL_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|0[0-7]*|[0-9]+)$")
_MAX_URL_LENGTH = 2048

# Default thresholds grounded in APEX repo constants (see docs/pending/INCIDENT_SENTINEL_SPEC.md).
DEFAULT_THRESHOLDS: Dict[str, Dict[str, Any]] = {
    "feed_staleness": {
        "feed_age_p2_s": 30.0,
        "feed_age_p1_s": 120.0,
        "feed_age_p0_s": 600.0,
        "tape_age_p2_s": 600.0,
        "tape_age_p1_s": 1800.0,
        "tape_age_p0_s": 3600.0,
        "targets_age_p2_h": 36.0,
        "targets_age_p1_h": 48.0,
    },
    "ws_disconnect_storm": {
        "disconnects_p2": 3,
        "disconnects_p1": 6,
        "disconnects_p0": 12,
    },
    "clock_skew_ms": {
        "skew_p2_ms": 1000.0,
        "skew_p1_ms": 5000.0,
        "skew_p0_ms": 10000.0,
        "measurement_age_p2_h": 3.0,
        "measurement_age_p1_h": 6.0,
    },
    "rate_limit_exhaustion": {
        "capacity": 1200.0,
        "util_p2": 0.75,
        "util_p1": 0.90,
        "util_p0": 0.98,
        "http_429_p2": 1,
        "http_429_p1": 3,
        "http_429_p0": 10,
    },
    "margin_utilization_spike": {
        "margin_p2": 0.70,
        "margin_p1": 0.80,
        "margin_p0_halt": 0.90,
        "margin_p0_flatten": 0.95,
    },
    "adl_priority_spike": {
        "adl_p2": 1.5,
        "adl_p1": 3.0,
        "adl_p0": 5.0,
    },
    "kill_switch_desync": {
        "unack_warn_s": 360.0,
        "unack_alarm_s": 600.0,
    },
    "reconciliation_drift": {
        "drift_p2_usd": 25.0,
        "drift_p1_usd": 100.0,
        "drift_p0_halt_usd": 250.0,
        "drift_p0_flatten_usd": 1000.0,
        "drift_p2_bps": 25.0,
        "drift_p1_bps": 100.0,
        "drift_p0_halt_bps": 250.0,
        "drift_p0_flatten_bps": 500.0,
        "unmatched_orders_p2": 1,
    },
    "live_slippage_blowout": {
        "slippage_p2_bps": 15.0,
        "slippage_p1_bps": 35.0,
        "slippage_p0_bps": 75.0,
    },
    "runner_heartbeat_missed": {
        "heartbeat_p2_s": 360.0,
        "heartbeat_p1_s": 600.0,
        "heartbeat_p0_s": 1200.0,
        "mainnet_alive_stale_s": 600.0,
        "fast_watch_warn_s": 600.0,
        "fast_watch_stale_s": 1200.0,
        "testnet_alive_stale_s": 4500.0,
    },
    "disk_memory_pressure": {
        "disk_free_p2_gb": 40.0,
        "disk_free_p1_gb": 15.0,
        "disk_free_p0_gb": 5.0,
        "disk_used_p2_pct": 85.0,
        "disk_used_p1_pct": 92.0,
        "disk_used_p0_pct": 97.0,
        "mem_used_p2_pct": 85.0,
        "mem_used_p1_pct": 92.0,
        "mem_used_p0_pct": 97.0,
        "commit_free_p2_gb": 8.0,
        "commit_free_p1_gb": 4.0,
        "commit_free_p0_gb": 2.0,
    },
    "security_posture_regression": {
        "api_wallet_p2_days": 14.0,
        "api_wallet_p1_days": 3.0,
        "api_wallet_p0_days": 0.0,
        "tls_cert_p2_days": 14.0,
        "tls_cert_p1_days": 3.0,
        "tls_cert_p0_days": 0.0,
    },
}

_CRITICAL_SECURITY_TAGS: Tuple[str, ...] = (
    "key_leak",
    "secret_leak",
    "auth_bypass",
    "unsigned_arm",
    "ssrf",
    "expired",
    "rce",
    "public_bind",
    "compromised",
    "unauthenticated",
    "private_key",
)

# --------------------------------------------------------------------------- Exceptions


class WebhookValidationError(ValueError):
    """Raised when a webhook URL violates SSRF, scheme, host, or allowlist policy (Audit L-03)."""


# --------------------------------------------------------------------------- Secret redaction

# Regex order is critical: 64-hex keys MUST be scrubbed before 40-hex wallet address masking.
_REDACT_RULES: Tuple[Tuple[re.Pattern[str], str], ...] = (
    # 1. 0x-prefixed 64-hex private keys (never leak any nibbles)
    (re.compile(r"\b0x[0-9a-fA-F]{64}\b"), "0x[REDACTED_64HEX]"),
    # 2. Bare 64-hex private keys
    (re.compile(r"(?<![0-9a-fA-Fx])[0-9a-fA-F]{64}(?![0-9a-fA-F])"), "[REDACTED_64HEX]"),
    # 3. Bearer / Basic auth headers (idempotent via negative lookahead)
    (re.compile(r"(?i)\b(Bearer\s+)(?!\[REDACTED\])[^\s\"',;\]\}]+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\b(Basic\s+)(?!\[REDACTED\])[A-Za-z0-9+/=]{8,}"), r"\1[REDACTED]"),
    # 4. API key prefixes: sk-*, sk_live_*, pk_live_*, Slack xox*, GitHub PATs, AWS AKIA
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{6,}\b"), "sk-[REDACTED]"),
    (re.compile(r"\b(?:sk_live_|pk_live_|rk_live_)[A-Za-z0-9_\-]{8,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(?:xox[baprs]-[A-Za-z0-9\-]{8,}|gh[pou]_[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{16})\b"), "[REDACTED_TOKEN]"),
    # 5. Telegram Bot API secret token embedded in URL path (/bot<id>:<secret>)
    (re.compile(r"(/bot)(?!\[REDACTED\])[0-9]{4,}:[A-Za-z0-9_\-]{8,}"), r"\1[REDACTED]"),
    # 6. Key=value / key: value credentials (token=, secret=, api_key=, password=, routing_key=, etc.)
    (
        re.compile(
            r"(?i)\b([A-Za-z0-9_]*(?:token|secret|password|passwd|api[_-]?key|private[_-]?key|"
            r"routing[_-]?key|auth[_-]?key|hl_testnet_key|hl_mainnet_key))"
            r"(\s*[=:]\s*)([\"']?)(?!\[REDACTED\])([^\s\"'&,;\]\}]+)\3"
        ),
        r"\1\2\3[REDACTED]\3",
    ),
    # 7. 40-hex wallet addresses masked to 0x1234...abcd (preserving 4-hex prefix & suffix)
    (re.compile(r"\b(0x[0-9a-fA-F]{4})[0-9a-fA-F]{32}([0-9a-fA-F]{4})\b"), r"\1...\2"),
)


def redact_alert_text(text: Any) -> str:
    """Scrub private keys, API keys, Bearer headers, token=* values, and mask 40-hex wallet addresses.

    Strictly idempotent: `redact_alert_text(redact_alert_text(s)) == redact_alert_text(s)`.
    """
    if text is None:
        return ""
    out = str(text)
    for pattern, replacement in _REDACT_RULES:
        out = pattern.sub(replacement, out)
    return out


def _redact_obj(obj: Any) -> Any:
    """Recursively redact all string values in a JSON-safe object structure."""
    if isinstance(obj, str):
        return redact_alert_text(obj)
    if isinstance(obj, dict):
        return {str(k): _redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_obj(v) for v in obj]
    if isinstance(obj, tuple):
        return [_redact_obj(v) for v in obj]
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else str(obj)
    return obj


def _one_line(text: str) -> str:
    return " ".join(redact_alert_text(text).replace("\r", " ").replace("\n", " ").split())


# --------------------------------------------------------------------------- SSRF-Safe Webhook Validator (Audit L-03)


def _is_obfuscated_ipv4(host: str) -> bool:
    """Detect non-standard numeric IPv4 literals such as 2130706433, 0x7f000001, 0177.0.0.1, or 127.1."""
    if not host or ":" in host:
        return False
    labels = host.split(".")
    if not (1 <= len(labels) <= 4):
        return False
    return all(bool(_NUMERIC_LABEL_RE.match(lbl)) for lbl in labels)


def is_blocked_ip(ip_str: str) -> bool:
    """Return True if `ip_str` is a private, loopback, link-local, CGNAT (100.64.0.0/10), or non-global IP.

    Also unwraps IPv4-mapped IPv6 addresses (e.g. `::ffff:127.0.0.1`, `::ffff:100.64.1.5`).
    Non-parseable strings fail closed and return True.
    """
    if not isinstance(ip_str, str) or not ip_str.strip() or "%" in ip_str:
        return True
    try:
        addr = ipaddress.ip_address(ip_str.strip())
    except ValueError:
        return True

    candidates: List[ipaddress._BaseAddress] = [addr]
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        candidates.append(addr.ipv4_mapped)

    for candidate in candidates:
        for net in BLOCKED_IP_NETWORKS:
            if candidate.version == net.version and candidate in net:
                return True
        if not candidate.is_global:
            return True
    return False


def validate_webhook_url(url: str, allowed_hosts: Optional[Iterable[str]] = None) -> str:
    """Strict SSRF-safe webhook URL validator (Audit L-03).

    Allows ONLY `https://` URLs targeting public allowlisted hosts on port 443.
    Unconditionally rejects:
      - Non-HTTPS schemes (`http://`, `file://`, `ftp://`, `gopher://`, etc.)
      - Embedded credentials (`user:pass@host`), whitespace, control characters, backslashes
      - Non-443 explicit ports
      - `localhost`, `*.localhost`, `*.local`, `*.internal`, `*.ts.net`, cloud metadata hosts
      - Raw or obfuscated IP literals in private/loopback/link-local/CGNAT/non-global space
        (`127.0.0.0/8`, `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`,
        `100.64.0.0/10` Tailscale CGNAT, `::1`, `fc00::/7`, `fe80::/10`, `::ffff:127.0.0.1`)
      - Any host outside `allowed_hosts` (defaults to `DEFAULT_ALLOWED_WEBHOOK_HOSTS`).

    Returns the validated stripped URL string, or raises `WebhookValidationError(ValueError)`.
    """
    if not isinstance(url, str):
        raise WebhookValidationError("webhook URL must be a string")
    raw = url.strip()
    if not raw:
        raise WebhookValidationError("webhook URL must not be empty")
    if len(raw) > _MAX_URL_LENGTH:
        raise WebhookValidationError(f"webhook URL exceeds maximum length ({_MAX_URL_LENGTH})")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise WebhookValidationError("webhook URL must not contain whitespace or control characters")
    if "\\" in raw:
        raise WebhookValidationError("webhook URL must not contain backslashes")

    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        raise WebhookValidationError(f"malformed webhook URL: {exc}") from exc

    if parsed.scheme.lower() != "https":
        raise WebhookValidationError(f"only https:// scheme is permitted (got {parsed.scheme or 'empty'!r})")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise WebhookValidationError("webhook URL must not embed userinfo credentials")

    try:
        port = parsed.port
    except ValueError as exc:
        raise WebhookValidationError(f"invalid port in webhook URL: {exc}") from exc
    if port is not None and port != 443:
        raise WebhookValidationError(f"only standard HTTPS port 443 is permitted (got port {port})")

    host = parsed.hostname
    if not host:
        raise WebhookValidationError("webhook URL must include a hostname")

    host_norm = host.lower()
    if "%" in host_norm:
        raise WebhookValidationError("webhook host must not contain percent-encoding or zone identifiers")
    if not host_norm.isascii():
        raise WebhookValidationError("webhook host must be pure ASCII (IDN homographs rejected)")
    if host_norm.endswith("."):
        raise WebhookValidationError("webhook host must not end with a trailing dot")

    # Block localhost, internal, Tailscale MagicDNS, and cloud metadata names unconditionally.
    if host_norm in _BLOCKED_HOST_EXACT or any(host_norm.endswith(sfx) for sfx in _BLOCKED_HOST_SUFFIXES):
        raise WebhookValidationError(f"blocked internal/local webhook host: {host_norm!r}")

    # Block raw IPv4/IPv6 literals (especially private/loopback/link-local/CGNAT) and obfuscated numeric IPs.
    ip_parsed: Optional[ipaddress._BaseAddress] = None
    try:
        ip_parsed = ipaddress.ip_address(host_norm)
    except ValueError:
        ip_parsed = None

    if ip_parsed is not None:
        if is_blocked_ip(host_norm):
            raise WebhookValidationError(f"blocked non-public IP address in webhook URL: {host_norm!r}")
        raise WebhookValidationError(f"raw IP literals are not permitted in webhook URLs: {host_norm!r}")

    if _is_obfuscated_ipv4(host_norm):
        raise WebhookValidationError(f"obfuscated numeric IP host is not permitted: {host_norm!r}")

    if not _ASCII_HOST_RE.match(host_norm):
        raise WebhookValidationError(f"invalid hostname syntax: {host_norm!r}")

    # Enforce strict public host allowlist.
    if allowed_hosts is None:
        allowset = DEFAULT_ALLOWED_WEBHOOK_HOSTS
    else:
        allowset = frozenset(str(h).strip().lower() for h in allowed_hosts if str(h).strip())
        if not allowset:
            raise WebhookValidationError("allowed_hosts must contain at least one valid public host")

    if host_norm not in allowset:
        raise WebhookValidationError(f"webhook host {host_norm!r} is not in the public host allowlist")

    return raw


def check_webhook_url(url: str, allowed_hosts: Optional[Iterable[str]] = None) -> Tuple[bool, str]:
    """Non-raising helper wrapping `validate_webhook_url`; returns `(ok, reason)`."""
    try:
        validate_webhook_url(url, allowed_hosts=allowed_hosts)
        return True, "ok"
    except WebhookValidationError as exc:
        return False, str(exc)


# --------------------------------------------------------------------------- Dataclasses


def _utc_iso(ts: float) -> str:
    return _dt.datetime.fromtimestamp(ts, tz=_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _coerce_now_ts(now_ts: Any, telemetry: Mapping[str, Any]) -> float:
    candidate = now_ts
    if candidate is None:
        for key in ("now_ts", "evaluated_at_ts", "as_of_ts", "timestamp_ts"):
            if telemetry.get(key) is not None:
                candidate = telemetry[key]
                break
    if candidate is None:
        return float(time.time())
    if isinstance(candidate, _dt.datetime):
        if candidate.tzinfo is None:
            candidate = candidate.replace(tzinfo=_dt.timezone.utc)
        return float(candidate.timestamp())
    if isinstance(candidate, str):
        s = candidate.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt_val = _dt.datetime.fromisoformat(s)
        if dt_val.tzinfo is None:
            dt_val = dt_val.replace(tzinfo=_dt.timezone.utc)
        return float(dt_val.timestamp())
    if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
        fval = float(candidate)
        if not math.isfinite(fval):
            raise ValueError("now_ts must be finite")
        return fval
    raise TypeError(f"unsupported now_ts type: {type(candidate).__name__}")


def _make_fingerprint(invariant: str, scope: str = "desk") -> str:
    raw = f"apex-sentinel-v1|{scope}|{invariant}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


@dataclasses.dataclass(frozen=True)
class Incident:
    """Single deterministic invariant breach (or informational notice)."""

    invariant: str
    severity: str
    recommended_level: str
    diagnosis: str
    runbook_command: str
    metric_name: str
    observed_value: Any
    threshold_value: Any
    fingerprint: str
    timestamp_utc: str

    def __post_init__(self) -> None:
        if self.invariant not in INVARIANT_NAMES:
            raise ValueError(f"unknown invariant: {self.invariant!r}")
        if self.severity not in SEVERITY_RANK:
            raise ValueError(f"invalid severity: {self.severity!r}")
        if self.recommended_level not in ESCALATION_RANK:
            raise ValueError(f"invalid escalation level: {self.recommended_level!r}")
        if not self.diagnosis or not self.diagnosis.strip():
            raise ValueError("diagnosis must be a non-empty string")
        if not self.runbook_command or not self.runbook_command.strip():
            raise ValueError("runbook_command must be a non-empty string")

    def to_dict(self) -> Dict[str, Any]:
        return _redact_obj(
            {
                "invariant": self.invariant,
                "severity": self.severity,
                "recommended_level": self.recommended_level,
                "diagnosis": self.diagnosis,
                "runbook_command": self.runbook_command,
                "metric_name": self.metric_name,
                "observed_value": self.observed_value,
                "threshold_value": self.threshold_value,
                "fingerprint": self.fingerprint,
                "timestamp_utc": self.timestamp_utc,
            }
        )


@dataclasses.dataclass(frozen=True)
class EscalationDecision:
    """Deterministic desk-health evaluation result across all 12 invariants (strictly advisory)."""

    level: str
    highest_severity: str
    incidents: Tuple[Incident, ...]
    evaluated_invariants: Tuple[str, ...]
    invariant_statuses: Dict[str, str]
    summary: str
    recommended_actions: Tuple[str, ...]
    evaluated_at_utc: str
    evaluated_at_ts: float
    mutated_live_state: bool = False
    advisory_only: bool = True

    def __post_init__(self) -> None:
        if self.level not in ESCALATION_RANK:
            raise ValueError(f"invalid escalation level: {self.level!r}")
        if self.highest_severity not in SEVERITY_RANK:
            raise ValueError(f"invalid highest_severity: {self.highest_severity!r}")
        if self.mutated_live_state is not False:
            raise ValueError("Incident Sentinel is strictly advisory; mutated_live_state must always be False")
        if self.advisory_only is not True:
            raise ValueError("Incident Sentinel is strictly advisory; advisory_only must always be True")

    def to_dict(self) -> Dict[str, Any]:
        return _redact_obj(
            {
                "level": self.level,
                "highest_severity": self.highest_severity,
                "incidents": [inc.to_dict() for inc in self.incidents],
                "evaluated_invariants": list(self.evaluated_invariants),
                "invariant_statuses": dict(self.invariant_statuses),
                "summary": self.summary,
                "recommended_actions": list(self.recommended_actions),
                "evaluated_at_utc": self.evaluated_at_utc,
                "evaluated_at_ts": self.evaluated_at_ts,
                "mutated_live_state": False,
                "advisory_only": True,
            }
        )


@dataclasses.dataclass(frozen=True)
class AlertPayload:
    """Validated, strictly redacted, ready-to-send outbound alert payload (never transmitted here)."""

    channel: str
    target_url: str
    target_host: str
    severity: str
    escalation_level: str
    fingerprint: str
    title: str
    text: str
    body: Dict[str, Any]
    headers: Dict[str, str]
    created_at_utc: str
    bypass_quiet_hours: bool = False
    escalation_bypass: bool = False
    mutated_live_state: bool = False
    transmitted: bool = False

    def __post_init__(self) -> None:
        if self.channel not in SUPPORTED_CHANNELS:
            raise ValueError(f"unsupported alert channel: {self.channel!r}")
        if self.severity not in SEVERITY_RANK:
            raise ValueError(f"invalid severity: {self.severity!r}")
        if self.escalation_level not in ESCALATION_RANK:
            raise ValueError(f"invalid escalation_level: {self.escalation_level!r}")
        if self.mutated_live_state is not False:
            raise ValueError("AlertPayload.mutated_live_state must always be False")
        if self.transmitted is not False:
            raise ValueError("AlertPayload.transmitted must always be False (offline engine)")

    def to_dict(self) -> Dict[str, Any]:
        return _redact_obj(
            {
                "channel": self.channel,
                "target_url": self.target_url,
                "target_host": self.target_host,
                "severity": self.severity,
                "escalation_level": self.escalation_level,
                "fingerprint": self.fingerprint,
                "title": self.title,
                "text": self.text,
                "body": self.body,
                "headers": self.headers,
                "created_at_utc": self.created_at_utc,
                "bypass_quiet_hours": self.bypass_quiet_hours,
                "escalation_bypass": self.escalation_bypass,
                "mutated_live_state": False,
                "transmitted": False,
            }
        )


# --------------------------------------------------------------------------- Numeric parsing & threshold merging


def _merge_thresholds(overrides: Optional[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    merged: Dict[str, Dict[str, Any]] = {k: dict(v) for k, v in DEFAULT_THRESHOLDS.items()}
    if not overrides:
        return merged
    for inv, cfg in overrides.items():
        if inv not in merged:
            raise ValueError(f"unknown invariant in thresholds override: {inv!r}")
        if not isinstance(cfg, Mapping):
            raise TypeError(f"threshold override for {inv!r} must be a mapping")
        for key, val in cfg.items():
            if key not in merged[inv]:
                raise ValueError(f"unknown threshold key {key!r} for invariant {inv!r}")
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                raise ValueError(f"threshold {inv}.{key} must be a finite number")
            merged[inv][key] = val
    return merged


def _read_number(
    telemetry: Mapping[str, Any],
    keys: Sequence[str],
    *,
    scale: float = 1.0,
) -> Tuple[Optional[str], Optional[float], Optional[str]]:
    """Return `(matched_key, finite_float_or_none, corrupt_reason_or_none)` from first present key."""
    for key in keys:
        if key not in telemetry or telemetry[key] is None:
            continue
        raw = telemetry[key]
        if isinstance(raw, bool):
            return key, None, f"boolean value {raw!r} supplied for numeric metric {key}"
        try:
            val = float(raw) * scale
        except (TypeError, ValueError):
            return key, None, f"non-numeric value for metric {key}"
        if not math.isfinite(val):
            return key, None, f"non-finite value ({raw!r}) for metric {key}"
        return key, val, None
    return None, None, None


def _corrupt_incident(
    invariant: str,
    metric_name: str,
    reason: str,
    runbook_command: str,
    scope: str,
    ts_iso: str,
) -> Incident:
    return Incident(
        invariant=invariant,
        severity="P1",
        recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
        diagnosis=_one_line(
            f"Telemetry for {invariant} failed closed due to corrupt {metric_name} ({reason}), "
            f"so new risk-increasing entries should pause until telemetry is verified."
        ),
        runbook_command=runbook_command,
        metric_name=metric_name,
        observed_value=redact_alert_text(reason),
        threshold_value="finite_number",
        fingerprint=_make_fingerprint(invariant, scope),
        timestamp_utc=ts_iso,
    )


def _pick_higher(cur: Optional[Incident], cand: Optional[Incident]) -> Optional[Incident]:
    if cand is None:
        return cur
    if cur is None:
        return cand
    c_key = (SEVERITY_RANK[cand.severity], ESCALATION_RANK[cand.recommended_level])
    k_key = (SEVERITY_RANK[cur.severity], ESCALATION_RANK[cur.recommended_level])
    return cand if c_key > k_key else cur


# --------------------------------------------------------------------------- The 12 Invariant Evaluators


def _eval_feed_staleness(
    tel: Mapping[str, Any], cfg: Mapping[str, Any], now_ts: float, scope: str, ts_iso: str
) -> Optional[Incident]:
    runbook = "python -m apex.ops_audit --out reports/ops_latest.json && python -m apex.hl_status"
    best: Optional[Incident] = None

    key, feed_age_s, err = _read_number(tel, ("feed_age_s",))
    if err:
        return _corrupt_incident("feed_staleness", key or "feed_age_s", err, runbook, scope, ts_iso)

    if feed_age_s is None:
        key_ms, bbo_ms, err_ms = _read_number(tel, ("bbo_age_ms",), scale=0.001)
        if err_ms:
            return _corrupt_incident("feed_staleness", key_ms or "bbo_age_ms", err_ms, runbook, scope, ts_iso)
        if bbo_ms is not None:
            key, feed_age_s = "feed_age_s", bbo_ms
        else:
            key_ts, recv_ts, err_ts = _read_number(tel, ("last_feed_recv_ts", "last_feed_ts"))
            if err_ts:
                return _corrupt_incident("feed_staleness", key_ts or "last_feed_recv_ts", err_ts, runbook, scope, ts_iso)
            if recv_ts is not None:
                key, feed_age_s = "feed_age_s", now_ts - recv_ts

    if feed_age_s is not None:
        if feed_age_s < -5.0:
            best = _pick_higher(
                best,
                Incident(
                    invariant="feed_staleness",
                    severity="P1",
                    recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Market data timestamp is inverted ({feed_age_s:.1f}s ahead of evaluation clock), "
                        f"indicating clock-domain corruption that warrants pausing new entries."
                    ),
                    runbook_command=runbook,
                    metric_name="feed_age_s",
                    observed_value=round(feed_age_s, 3),
                    threshold_value=-5.0,
                    fingerprint=_make_fingerprint("feed_staleness", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif feed_age_s >= cfg["feed_age_p0_s"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="feed_staleness",
                    severity="P0",
                    recommended_level="HALT_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Market data feed is critically stale at {feed_age_s:.1f}s (>= {cfg['feed_age_p0_s']:.0f}s P0 limit), "
                        f"so trading must halt until live quotes resume."
                    ),
                    runbook_command=runbook,
                    metric_name="feed_age_s",
                    observed_value=round(feed_age_s, 3),
                    threshold_value=cfg["feed_age_p0_s"],
                    fingerprint=_make_fingerprint("feed_staleness", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif feed_age_s >= cfg["feed_age_p1_s"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="feed_staleness",
                    severity="P1",
                    recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Market data feed age reached {feed_age_s:.1f}s (>= {cfg['feed_age_p1_s']:.0f}s P1 limit), "
                        f"so new entries should pause while risk-reducing exits remain permitted."
                    ),
                    runbook_command=runbook,
                    metric_name="feed_age_s",
                    observed_value=round(feed_age_s, 3),
                    threshold_value=cfg["feed_age_p1_s"],
                    fingerprint=_make_fingerprint("feed_staleness", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif feed_age_s >= cfg["feed_age_p2_s"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="feed_staleness",
                    severity="P2",
                    recommended_level="DEGRADED_ALERT",
                    diagnosis=_one_line(
                        f"Market data feed age is elevated at {feed_age_s:.1f}s (>= {cfg['feed_age_p2_s']:.0f}s P2 freshness cap), "
                        f"signaling degraded market-data delivery."
                    ),
                    runbook_command=runbook,
                    metric_name="feed_age_s",
                    observed_value=round(feed_age_s, 3),
                    threshold_value=cfg["feed_age_p2_s"],
                    fingerprint=_make_fingerprint("feed_staleness", scope),
                    timestamp_utc=ts_iso,
                ),
            )

    t_key, tape_age_s, t_err = _read_number(tel, ("tape_age_s",))
    if t_err:
        return _corrupt_incident("feed_staleness", t_key or "tape_age_s", t_err, runbook, scope, ts_iso)
    if tape_age_s is not None:
        if tape_age_s >= cfg["tape_age_p0_s"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="feed_staleness",
                    severity="P0",
                    recommended_level="HALT_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Tape recorder output is critically stale at {tape_age_s:.0f}s (>= {cfg['tape_age_p0_s']:.0f}s P0 limit), "
                        f"requiring an immediate recorder audit and desk halt review."
                    ),
                    runbook_command=runbook,
                    metric_name="tape_age_s",
                    observed_value=round(tape_age_s, 3),
                    threshold_value=cfg["tape_age_p0_s"],
                    fingerprint=_make_fingerprint("feed_staleness", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif tape_age_s >= cfg["tape_age_p1_s"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="feed_staleness",
                    severity="P1",
                    recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Tape recorder lag reached {tape_age_s:.0f}s (>= {cfg['tape_age_p1_s']:.0f}s P1 limit), "
                        f"warranting a pause on new entries."
                    ),
                    runbook_command=runbook,
                    metric_name="tape_age_s",
                    observed_value=round(tape_age_s, 3),
                    threshold_value=cfg["tape_age_p1_s"],
                    fingerprint=_make_fingerprint("feed_staleness", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif tape_age_s >= cfg["tape_age_p2_s"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="feed_staleness",
                    severity="P2",
                    recommended_level="DEGRADED_ALERT",
                    diagnosis=_one_line(
                        f"Tape recorder output has not refreshed for {tape_age_s:.0f}s (>= {cfg['tape_age_p2_s']:.0f}s P2 limit), "
                        f"indicating delayed market-data writes."
                    ),
                    runbook_command=runbook,
                    metric_name="tape_age_s",
                    observed_value=round(tape_age_s, 3),
                    threshold_value=cfg["tape_age_p2_s"],
                    fingerprint=_make_fingerprint("feed_staleness", scope),
                    timestamp_utc=ts_iso,
                ),
            )

    tg_key, targets_age_h, tg_err = _read_number(tel, ("targets_age_h",))
    if tg_err:
        return _corrupt_incident("feed_staleness", tg_key or "targets_age_h", tg_err, runbook, scope, ts_iso)
    if targets_age_h is not None:
        if targets_age_h >= cfg["targets_age_p1_h"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="feed_staleness",
                    severity="P1",
                    recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Strategy targets are stale at {targets_age_h:.1f}h (>= {cfg['targets_age_p1_h']:.0f}h hold cap), "
                        f"so new entries must remain paused while reductions stay enabled."
                    ),
                    runbook_command=runbook,
                    metric_name="targets_age_h",
                    observed_value=round(targets_age_h, 3),
                    threshold_value=cfg["targets_age_p1_h"],
                    fingerprint=_make_fingerprint("feed_staleness", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif targets_age_h >= cfg["targets_age_p2_h"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="feed_staleness",
                    severity="P2",
                    recommended_level="DEGRADED_ALERT",
                    diagnosis=_one_line(
                        f"Strategy targets are aging at {targets_age_h:.1f}h (>= {cfg['targets_age_p2_h']:.0f}h P2 threshold), "
                        f"approaching the 48h book-hold cutoff."
                    ),
                    runbook_command=runbook,
                    metric_name="targets_age_h",
                    observed_value=round(targets_age_h, 3),
                    threshold_value=cfg["targets_age_p2_h"],
                    fingerprint=_make_fingerprint("feed_staleness", scope),
                    timestamp_utc=ts_iso,
                ),
            )

    return best


def _eval_ws_disconnect_storm(
    tel: Mapping[str, Any], cfg: Mapping[str, Any], _now_ts: float, scope: str, ts_iso: str
) -> Optional[Incident]:
    runbook = "python -m apex.ops_audit --out reports/ops_latest.json && python -m apex.hl_status"
    key, count, err = _read_number(tel, ("ws_disconnects_5m", "ws_disconnects_per_5m", "ws_reconnects_5m"))
    if err:
        return _corrupt_incident("ws_disconnect_storm", key or "ws_disconnects_5m", err, runbook, scope, ts_iso)
    if count is None:
        return None
    if count < 0:
        return _corrupt_incident("ws_disconnect_storm", key or "ws_disconnects_5m", f"negative count {count}", runbook, scope, ts_iso)

    n = int(count)
    if count >= cfg["disconnects_p0"]:
        return Incident(
            invariant="ws_disconnect_storm",
            severity="P0",
            recommended_level="HALT_RECOMMENDED",
            diagnosis=_one_line(
                f"WebSocket disconnect storm hit {n} reconnects in 5m (>= {cfg['disconnects_p0']} P0 threshold), "
                f"severing reliable order-book and fill streaming and requiring a desk halt."
            ),
            runbook_command=runbook,
            metric_name=key or "ws_disconnects_5m",
            observed_value=n,
            threshold_value=cfg["disconnects_p0"],
            fingerprint=_make_fingerprint("ws_disconnect_storm", scope),
            timestamp_utc=ts_iso,
        )
    if count >= cfg["disconnects_p1"]:
        return Incident(
            invariant="ws_disconnect_storm",
            severity="P1",
            recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
            diagnosis=_one_line(
                f"WebSocket reconnect churn reached {n} disconnects in 5m (>= {cfg['disconnects_p1']} P1 threshold), "
                f"so new entries should pause until transport stabilizes."
            ),
            runbook_command=runbook,
            metric_name=key or "ws_disconnects_5m",
            observed_value=n,
            threshold_value=cfg["disconnects_p1"],
            fingerprint=_make_fingerprint("ws_disconnect_storm", scope),
            timestamp_utc=ts_iso,
        )
    if count >= cfg["disconnects_p2"]:
        return Incident(
            invariant="ws_disconnect_storm",
            severity="P2",
            recommended_level="DEGRADED_ALERT",
            diagnosis=_one_line(
                f"WebSocket connection flapped {n} times in 5m (>= {cfg['disconnects_p2']} P2 threshold), "
                f"increasing trade-replay and quote-gap risk."
            ),
            runbook_command=runbook,
            metric_name=key or "ws_disconnects_5m",
            observed_value=n,
            threshold_value=cfg["disconnects_p2"],
            fingerprint=_make_fingerprint("ws_disconnect_storm", scope),
            timestamp_utc=ts_iso,
        )
    return None


def _eval_clock_skew_ms(
    tel: Mapping[str, Any], cfg: Mapping[str, Any], _now_ts: float, scope: str, ts_iso: str
) -> Optional[Incident]:
    runbook = "w32tm /resync /force && python -m apex.hl_status"
    best: Optional[Incident] = None

    key, skew_ms, err = _read_number(tel, ("clock_skew_ms",))
    if err:
        return _corrupt_incident("clock_skew_ms", key or "clock_skew_ms", err, runbook, scope, ts_iso)
    if skew_ms is None:
        key_s, skew_from_s, err_s = _read_number(tel, ("clock_skew_s",), scale=1000.0)
        if err_s:
            return _corrupt_incident("clock_skew_ms", key_s or "clock_skew_s", err_s, runbook, scope, ts_iso)
        if skew_from_s is not None:
            key, skew_ms = "clock_skew_ms", skew_from_s
        elif tel.get("local_ts") is not None and tel.get("exchange_ts") is not None:
            _, l_ts, l_err = _read_number(tel, ("local_ts",))
            _, e_ts, e_err = _read_number(tel, ("exchange_ts",))
            if l_err or e_err:
                return _corrupt_incident("clock_skew_ms", "local_ts/exchange_ts", l_err or e_err or "corrupt", runbook, scope, ts_iso)
            if l_ts is not None and e_ts is not None:
                key, skew_ms = "clock_skew_ms", (l_ts - e_ts) * 1000.0

    if skew_ms is not None:
        abs_skew = abs(skew_ms)
        direction = "ahead of" if skew_ms >= 0 else "behind"
        if abs_skew >= cfg["skew_p0_ms"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="clock_skew_ms",
                    severity="P0",
                    recommended_level="HALT_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Host clock skew is critically off at {abs_skew:.0f}ms {direction} Hyperliquid "
                        f"(>= {cfg['skew_p0_ms']:.0f}ms P0 limit), threatening nonce/timestamp rejections and requiring a halt."
                    ),
                    runbook_command=runbook,
                    metric_name="clock_skew_ms",
                    observed_value=round(abs_skew, 3),
                    threshold_value=cfg["skew_p0_ms"],
                    fingerprint=_make_fingerprint("clock_skew_ms", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif abs_skew >= cfg["skew_p1_ms"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="clock_skew_ms",
                    severity="P1",
                    recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Host clock skew reached {abs_skew:.0f}ms {direction} Hyperliquid "
                        f"(>= {cfg['skew_p1_ms']:.0f}ms P1 limit), so new entries should pause until NTP resync completes."
                    ),
                    runbook_command=runbook,
                    metric_name="clock_skew_ms",
                    observed_value=round(abs_skew, 3),
                    threshold_value=cfg["skew_p1_ms"],
                    fingerprint=_make_fingerprint("clock_skew_ms", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif abs_skew >= cfg["skew_p2_ms"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="clock_skew_ms",
                    severity="P2",
                    recommended_level="DEGRADED_ALERT",
                    diagnosis=_one_line(
                        f"Host clock drifted {abs_skew:.0f}ms {direction} Hyperliquid "
                        f"(>= {cfg['skew_p2_ms']:.0f}ms P2 threshold), requiring NTP sync verification."
                    ),
                    runbook_command=runbook,
                    metric_name="clock_skew_ms",
                    observed_value=round(abs_skew, 3),
                    threshold_value=cfg["skew_p2_ms"],
                    fingerprint=_make_fingerprint("clock_skew_ms", scope),
                    timestamp_utc=ts_iso,
                ),
            )

    a_key, age_h, a_err = _read_number(tel, ("clock_measurement_age_h",))
    if a_err:
        return _corrupt_incident("clock_skew_ms", a_key or "clock_measurement_age_h", a_err, runbook, scope, ts_iso)
    if age_h is not None:
        if age_h >= cfg["measurement_age_p1_h"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="clock_skew_ms",
                    severity="P1",
                    recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Clock-skew measurement is {age_h:.1f}h old (>= {cfg['measurement_age_p1_h']:.0f}h P1 limit), "
                        f"leaving local-vs-venue time alignment unverified."
                    ),
                    runbook_command=runbook,
                    metric_name="clock_measurement_age_h",
                    observed_value=round(age_h, 3),
                    threshold_value=cfg["measurement_age_p1_h"],
                    fingerprint=_make_fingerprint("clock_skew_ms", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif age_h >= cfg["measurement_age_p2_h"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="clock_skew_ms",
                    severity="P2",
                    recommended_level="DEGRADED_ALERT",
                    diagnosis=_one_line(
                        f"Clock-skew measurement is stale at {age_h:.1f}h (>= {cfg['measurement_age_p2_h']:.0f}h P2 limit), "
                        f"indicating hourly record_clock may not be running."
                    ),
                    runbook_command=runbook,
                    metric_name="clock_measurement_age_h",
                    observed_value=round(age_h, 3),
                    threshold_value=cfg["measurement_age_p2_h"],
                    fingerprint=_make_fingerprint("clock_skew_ms", scope),
                    timestamp_utc=ts_iso,
                ),
            )

    return best


def _eval_rate_limit_exhaustion(
    tel: Mapping[str, Any], cfg: Mapping[str, Any], _now_ts: float, scope: str, ts_iso: str
) -> Optional[Incident]:
    runbook = "python -m apex.hl_status"
    best: Optional[Incident] = None

    key, util, err = _read_number(tel, ("rate_limit_utilization",))
    if err:
        return _corrupt_incident("rate_limit_exhaustion", key or "rate_limit_utilization", err, runbook, scope, ts_iso)

    if util is None and tel.get("rate_limit_remaining") is not None:
        r_key, rem, r_err = _read_number(tel, ("rate_limit_remaining",))
        if r_err:
            return _corrupt_incident("rate_limit_exhaustion", r_key or "rate_limit_remaining", r_err, runbook, scope, ts_iso)
        _, cap, c_err = _read_number(tel, ("rate_limit_capacity",))
        if c_err:
            return _corrupt_incident("rate_limit_exhaustion", "rate_limit_capacity", c_err, runbook, scope, ts_iso)
        capacity = cap if (cap is not None and cap > 0) else float(cfg["capacity"])
        if rem is not None:
            util = max(0.0, (capacity - rem) / capacity)
            key = "rate_limit_utilization"

    if util is not None:
        if util < 0.0:
            return _corrupt_incident("rate_limit_exhaustion", "rate_limit_utilization", f"negative utilization {util}", runbook, scope, ts_iso)
        if util >= cfg["util_p0"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="rate_limit_exhaustion",
                    severity="P0",
                    recommended_level="HALT_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Hyperliquid IP rate-limit budget is exhausted at {util:.1%} (>= {cfg['util_p0']:.0%} P0 cap), "
                        f"risking order and stop-check 429 failures so non-essential traffic and entries must halt."
                    ),
                    runbook_command=runbook,
                    metric_name="rate_limit_utilization",
                    observed_value=round(util, 4),
                    threshold_value=cfg["util_p0"],
                    fingerprint=_make_fingerprint("rate_limit_exhaustion", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif util >= cfg["util_p1"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="rate_limit_exhaustion",
                    severity="P1",
                    recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Hyperliquid rate-limit utilization hit {util:.1%} (>= {cfg['util_p1']:.0%} P1 limit), "
                        f"depleting the trade reserve so new entries should pause."
                    ),
                    runbook_command=runbook,
                    metric_name="rate_limit_utilization",
                    observed_value=round(util, 4),
                    threshold_value=cfg["util_p1"],
                    fingerprint=_make_fingerprint("rate_limit_exhaustion", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif util >= cfg["util_p2"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="rate_limit_exhaustion",
                    severity="P2",
                    recommended_level="DEGRADED_ALERT",
                    diagnosis=_one_line(
                        f"Hyperliquid rate-limit utilization reached {util:.1%} (>= {cfg['util_p2']:.0%} trade-reserve boundary), "
                        f"indicating heavy shared-IP request contention."
                    ),
                    runbook_command=runbook,
                    metric_name="rate_limit_utilization",
                    observed_value=round(util, 4),
                    threshold_value=cfg["util_p2"],
                    fingerprint=_make_fingerprint("rate_limit_exhaustion", scope),
                    timestamp_utc=ts_iso,
                ),
            )

    k429, n429, e429 = _read_number(tel, ("http_429_count_5m", "rate_limit_429_5m"))
    if e429:
        return _corrupt_incident("rate_limit_exhaustion", k429 or "http_429_count_5m", e429, runbook, scope, ts_iso)
    if n429 is not None:
        if n429 < 0:
            return _corrupt_incident("rate_limit_exhaustion", k429 or "http_429_count_5m", f"negative count {n429}", runbook, scope, ts_iso)
        c429 = int(n429)
        if n429 >= cfg["http_429_p0"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="rate_limit_exhaustion",
                    severity="P0",
                    recommended_level="HALT_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Venue returned {c429} HTTP 429 rate-limit rejections in 5m (>= {cfg['http_429_p0']} P0 threshold), "
                        f"requiring an immediate halt to protect order and risk-check capacity."
                    ),
                    runbook_command=runbook,
                    metric_name=k429 or "http_429_count_5m",
                    observed_value=c429,
                    threshold_value=cfg["http_429_p0"],
                    fingerprint=_make_fingerprint("rate_limit_exhaustion", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif n429 >= cfg["http_429_p1"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="rate_limit_exhaustion",
                    severity="P1",
                    recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Venue returned {c429} HTTP 429 responses in 5m (>= {cfg['http_429_p1']} P1 threshold), "
                        f"so new entries should pause while backoff clears."
                    ),
                    runbook_command=runbook,
                    metric_name=k429 or "http_429_count_5m",
                    observed_value=c429,
                    threshold_value=cfg["http_429_p1"],
                    fingerprint=_make_fingerprint("rate_limit_exhaustion", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif n429 >= cfg["http_429_p2"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="rate_limit_exhaustion",
                    severity="P2",
                    recommended_level="DEGRADED_ALERT",
                    diagnosis=_one_line(
                        f"Venue returned {c429} HTTP 429 throttling response(s) in 5m (>= {cfg['http_429_p2']} P2 threshold), "
                        f"signaling tight IP quota headroom."
                    ),
                    runbook_command=runbook,
                    metric_name=k429 or "http_429_count_5m",
                    observed_value=c429,
                    threshold_value=cfg["http_429_p2"],
                    fingerprint=_make_fingerprint("rate_limit_exhaustion", scope),
                    timestamp_utc=ts_iso,
                ),
            )

    return best


def _eval_margin_utilization_spike(
    tel: Mapping[str, Any], cfg: Mapping[str, Any], _now_ts: float, scope: str, ts_iso: str
) -> Optional[Incident]:
    runbook = "python -m apex.live.mainnet --check && python -m apex.hl_status"
    key, margin, err = _read_number(tel, ("margin_utilization",))
    if err:
        return _corrupt_incident("margin_utilization_spike", key or "margin_utilization", err, runbook, scope, ts_iso)

    if margin is None and tel.get("margin_used_usd") is not None and tel.get("equity_usd") is not None:
        _, used, u_err = _read_number(tel, ("margin_used_usd",))
        _, eq, e_err = _read_number(tel, ("equity_usd",))
        if u_err or e_err:
            return _corrupt_incident("margin_utilization_spike", "margin_used_usd/equity_usd", u_err or e_err or "corrupt", runbook, scope, ts_iso)
        if used is not None and eq is not None:
            if eq <= 0.0:
                margin = 1.0 if used > 0 else 0.0
            else:
                margin = used / eq

    if margin is None:
        return None
    if margin < 0.0:
        return _corrupt_incident("margin_utilization_spike", "margin_utilization", f"negative margin {margin}", runbook, scope, ts_iso)

    if margin >= cfg["margin_p0_flatten"]:
        return Incident(
            invariant="margin_utilization_spike",
            severity="P0",
            recommended_level="EMERGENCY_FLATTEN_RECOMMENDED",
            diagnosis=_one_line(
                f"Account margin utilization spiked to {margin:.1%} (>= {cfg['margin_p0_flatten']:.0%} emergency cap), "
                f"creating imminent liquidation risk that requires an immediate emergency flatten."
            ),
            runbook_command="Control Center -> mainnet.flatten (confirm: FLATTEN MAINNET) && python -m apex.live.mainnet --check",
            metric_name="margin_utilization",
            observed_value=round(margin, 4),
            threshold_value=cfg["margin_p0_flatten"],
            fingerprint=_make_fingerprint("margin_utilization_spike", scope),
            timestamp_utc=ts_iso,
        )
    if margin >= cfg["margin_p0_halt"]:
        return Incident(
            invariant="margin_utilization_spike",
            severity="P0",
            recommended_level="HALT_RECOMMENDED",
            diagnosis=_one_line(
                f"Account margin utilization breached {margin:.1%} (>= {cfg['margin_p0_halt']:.0%} MARGIN_CAP), "
                f"requiring an immediate desk halt and risk reduction."
            ),
            runbook_command="Control Center -> mainnet.halt (true) && python -m apex.live.mainnet --check",
            metric_name="margin_utilization",
            observed_value=round(margin, 4),
            threshold_value=cfg["margin_p0_halt"],
            fingerprint=_make_fingerprint("margin_utilization_spike", scope),
            timestamp_utc=ts_iso,
        )
    if margin >= cfg["margin_p1"]:
        return Incident(
            invariant="margin_utilization_spike",
            severity="P1",
            recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
            diagnosis=_one_line(
                f"Account margin utilization reached {margin:.1%} (>= {cfg['margin_p1']:.0%} MARGIN_MAX), "
                f"so all new risk-increasing entries should pause."
            ),
            runbook_command=runbook,
            metric_name="margin_utilization",
            observed_value=round(margin, 4),
            threshold_value=cfg["margin_p1"],
            fingerprint=_make_fingerprint("margin_utilization_spike", scope),
            timestamp_utc=ts_iso,
        )
    if margin >= cfg["margin_p2"]:
        return Incident(
            invariant="margin_utilization_spike",
            severity="P2",
            recommended_level="DEGRADED_ALERT",
            diagnosis=_one_line(
                f"Account margin utilization climbed to {margin:.1%} (>= {cfg['margin_p2']:.0%} P2 warning band), "
                f"approaching the 80% mainnet opening limit."
            ),
            runbook_command=runbook,
            metric_name="margin_utilization",
            observed_value=round(margin, 4),
            threshold_value=cfg["margin_p2"],
            fingerprint=_make_fingerprint("margin_utilization_spike", scope),
            timestamp_utc=ts_iso,
        )
    return None


def _eval_adl_priority_spike(
    tel: Mapping[str, Any], cfg: Mapping[str, Any], _now_ts: float, scope: str, ts_iso: str
) -> Optional[Incident]:
    runbook = "python -m apex.adl"
    key, score, err = _read_number(tel, ("adl_priority_score", "max_adl_score", "adl_score"))
    if err:
        return _corrupt_incident("adl_priority_spike", key or "adl_priority_score", err, runbook, scope, ts_iso)
    if score is None:
        return None
    if score < 0.0:
        return _corrupt_incident("adl_priority_spike", key or "adl_priority_score", f"negative ADL score {score}", runbook, scope, ts_iso)

    coin_label = f" on {redact_alert_text(tel['adl_coin'])}" if tel.get("adl_coin") else ""
    if score >= cfg["adl_p0"]:
        return Incident(
            invariant="adl_priority_spike",
            severity="P0",
            recommended_level="HALT_RECOMMENDED",
            diagnosis=_one_line(
                f"Hyperliquid ADL sorting index{coin_label} surged to {score:.2f} (>= {cfg['adl_p0']:.1f} P0 ceiling), "
                f"exposing profitable hedged legs to forced auto-deleveraging and requiring a desk halt."
            ),
            runbook_command=runbook,
            metric_name=key or "adl_priority_score",
            observed_value=round(score, 4),
            threshold_value=cfg["adl_p0"],
            fingerprint=_make_fingerprint("adl_priority_spike", scope),
            timestamp_utc=ts_iso,
        )
    if score >= cfg["adl_p1"]:
        return Incident(
            invariant="adl_priority_spike",
            severity="P1",
            recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
            diagnosis=_one_line(
                f"Hyperliquid ADL sorting index{coin_label} entered HIGH band at {score:.2f} (>= {cfg['adl_p1']:.1f} ADL_HIGH), "
                f"so new entries should pause while verifying queue rank on app.hyperliquid.xyz."
            ),
            runbook_command=runbook,
            metric_name=key or "adl_priority_score",
            observed_value=round(score, 4),
            threshold_value=cfg["adl_p1"],
            fingerprint=_make_fingerprint("adl_priority_spike", scope),
            timestamp_utc=ts_iso,
        )
    if score >= cfg["adl_p2"]:
        return Incident(
            invariant="adl_priority_spike",
            severity="P2",
            recommended_level="DEGRADED_ALERT",
            diagnosis=_one_line(
                f"Hyperliquid ADL sorting index{coin_label} reached WATCH band at {score:.2f} (>= {cfg['adl_p2']:.1f} ADL_WATCH), "
                f"meriting active hedge-imbalance monitoring."
            ),
            runbook_command=runbook,
            metric_name=key or "adl_priority_score",
            observed_value=round(score, 4),
            threshold_value=cfg["adl_p2"],
            fingerprint=_make_fingerprint("adl_priority_spike", scope),
            timestamp_utc=ts_iso,
        )
    return None


def _eval_kill_switch_desync(
    tel: Mapping[str, Any], cfg: Mapping[str, Any], _now_ts: float, scope: str, ts_iso: str
) -> Optional[Incident]:
    emergency_runbook = (
        "Revoke APEX API wallet at https://app.hyperliquid.xyz -> API, close open perp positions manually, "
        "and run python -m apex.live.mainnet --check"
    )
    check_runbook = "python -m apex.live.mainnet --check && python -m apex.hl_status"
    best: Optional[Incident] = None

    # Support nested apex.app.kill_status.snapshot() dict in addition to flat telemetry flags.
    ks = tel.get("kill_status")
    mn = ks.get("mainnet") if isinstance(ks, Mapping) and isinstance(ks.get("mainnet"), Mapping) else {}
    mn_halt = mn.get("halt") if isinstance(mn.get("halt"), Mapping) else {}
    mn_flat = mn.get("flatten") if isinstance(mn.get("flatten"), Mapping) else {}

    explicit_desync = bool(tel.get("kill_switch_desync"))
    armed_dead = bool(tel.get("armed_but_loop_dead")) or (bool(mn.get("armed")) and mn.get("loop_alive") is False)
    flat_incomplete = bool(tel.get("flatten_incomplete")) or (mn_flat.get("status") == "incomplete")
    unclosed = tel.get("unclosed_positions")
    if isinstance(unclosed, (list, tuple)) and len(unclosed) > 0:
        flat_incomplete = True
    elif isinstance(unclosed, (int, float)) and not isinstance(unclosed, bool) and unclosed > 0:
        flat_incomplete = True

    disarmed_open = bool(tel.get("disarmed_with_open_positions"))

    fk, flat_unack, f_err = _read_number(tel, ("flatten_unack_s",))
    if f_err:
        return _corrupt_incident("kill_switch_desync", fk or "flatten_unack_s", f_err, check_runbook, scope, ts_iso)
    if flat_unack is None and isinstance(mn_flat.get("stale_unack_s"), (int, float)) and not isinstance(mn_flat.get("stale_unack_s"), bool):
        if mn_flat.get("active") and not mn_flat.get("acknowledged"):
            flat_unack = float(mn_flat["stale_unack_s"])

    hk, halt_unack, h_err = _read_number(tel, ("halt_unack_s",))
    if h_err:
        return _corrupt_incident("kill_switch_desync", hk or "halt_unack_s", h_err, check_runbook, scope, ts_iso)
    if halt_unack is None and isinstance(mn_halt.get("stale_unack_s"), (int, float)) and not isinstance(mn_halt.get("stale_unack_s"), bool):
        if mn_halt.get("active") and not mn_halt.get("acknowledged"):
            halt_unack = float(mn_halt["stale_unack_s"])

    if explicit_desync:
        best = _pick_higher(
            best,
            Incident(
                invariant="kill_switch_desync",
                severity="P0",
                recommended_level="EMERGENCY_FLATTEN_RECOMMENDED",
                diagnosis=_one_line(
                    "Kill-switch state is desynchronized between operator flags and the executing runner, "
                    "requiring immediate off-machine API wallet revocation and manual position verification."
                ),
                runbook_command=emergency_runbook,
                metric_name="kill_switch_desync",
                observed_value=True,
                threshold_value=False,
                fingerprint=_make_fingerprint("kill_switch_desync", scope),
                timestamp_utc=ts_iso,
            ),
        )

    if flat_unack is not None and flat_unack >= cfg["unack_alarm_s"]:
        best = _pick_higher(
            best,
            Incident(
                invariant="kill_switch_desync",
                severity="P0",
                recommended_level="EMERGENCY_FLATTEN_RECOMMENDED",
                diagnosis=_one_line(
                    f"FLATTEN flag has remained unacknowledged for {flat_unack:.0f}s (>= {cfg['unack_alarm_s']:.0f}s Audit A9 alarm), "
                    f"requiring immediate API wallet revocation and manual close on app.hyperliquid.xyz."
                ),
                runbook_command=emergency_runbook,
                metric_name="flatten_unack_s",
                observed_value=round(flat_unack, 1),
                threshold_value=cfg["unack_alarm_s"],
                fingerprint=_make_fingerprint("kill_switch_desync", scope),
                timestamp_utc=ts_iso,
            ),
        )
    elif flat_unack is not None and flat_unack >= cfg["unack_warn_s"]:
        best = _pick_higher(
            best,
            Incident(
                invariant="kill_switch_desync",
                severity="P2",
                recommended_level="DEGRADED_ALERT",
                diagnosis=_one_line(
                    f"FLATTEN flag has been pending acknowledgement for {flat_unack:.0f}s (>= {cfg['unack_warn_s']:.0f}s warning), "
                    f"exceeding one 5-minute pass window."
                ),
                runbook_command=check_runbook,
                metric_name="flatten_unack_s",
                observed_value=round(flat_unack, 1),
                threshold_value=cfg["unack_warn_s"],
                fingerprint=_make_fingerprint("kill_switch_desync", scope),
                timestamp_utc=ts_iso,
            ),
        )

    if flat_incomplete:
        best = _pick_higher(
            best,
            Incident(
                invariant="kill_switch_desync",
                severity="P0",
                recommended_level="EMERGENCY_FLATTEN_RECOMMENDED",
                diagnosis=_one_line(
                    "FLATTEN pass completed with positions still open on the exchange, "
                    "requiring immediate manual position closure and kill-path inspection."
                ),
                runbook_command=emergency_runbook,
                metric_name="flatten_incomplete",
                observed_value=True,
                threshold_value=False,
                fingerprint=_make_fingerprint("kill_switch_desync", scope),
                timestamp_utc=ts_iso,
            ),
        )

    if armed_dead:
        best = _pick_higher(
            best,
            Incident(
                invariant="kill_switch_desync",
                severity="P0",
                recommended_level="EMERGENCY_FLATTEN_RECOMMENDED",
                diagnosis=_one_line(
                    "Mainnet is ARMED while the executing loop heartbeat is dead, "
                    "leaving open exposure unprotected so API wallet revocation and manual review are required immediately."
                ),
                runbook_command=emergency_runbook,
                metric_name="armed_but_loop_dead",
                observed_value=True,
                threshold_value=False,
                fingerprint=_make_fingerprint("kill_switch_desync", scope),
                timestamp_utc=ts_iso,
            ),
        )

    if halt_unack is not None and halt_unack >= cfg["unack_alarm_s"]:
        best = _pick_higher(
            best,
            Incident(
                invariant="kill_switch_desync",
                severity="P0",
                recommended_level="HALT_RECOMMENDED",
                diagnosis=_one_line(
                    f"HALT flag has gone unacknowledged for {halt_unack:.0f}s (>= {cfg['unack_alarm_s']:.0f}s Audit A9 alarm), "
                    f"meaning the runner may not have picked up the operator pause."
                ),
                runbook_command=emergency_runbook,
                metric_name="halt_unack_s",
                observed_value=round(halt_unack, 1),
                threshold_value=cfg["unack_alarm_s"],
                fingerprint=_make_fingerprint("kill_switch_desync", scope),
                timestamp_utc=ts_iso,
            ),
        )
    elif halt_unack is not None and halt_unack >= cfg["unack_warn_s"]:
        best = _pick_higher(
            best,
            Incident(
                invariant="kill_switch_desync",
                severity="P2",
                recommended_level="DEGRADED_ALERT",
                diagnosis=_one_line(
                    f"HALT flag has waited {halt_unack:.0f}s for runner acknowledgement (>= {cfg['unack_warn_s']:.0f}s warning), "
                    f"warranting immediate runner liveness verification."
                ),
                runbook_command=check_runbook,
                metric_name="halt_unack_s",
                observed_value=round(halt_unack, 1),
                threshold_value=cfg["unack_warn_s"],
                fingerprint=_make_fingerprint("kill_switch_desync", scope),
                timestamp_utc=ts_iso,
            ),
        )

    if disarmed_open:
        best = _pick_higher(
            best,
            Incident(
                invariant="kill_switch_desync",
                severity="P1",
                recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
                diagnosis=_one_line(
                    "Mainnet is disarmed while live exchange positions remain open without automated stop management, "
                    "requiring operator inspection and manual unwind verification."
                ),
                runbook_command=check_runbook,
                metric_name="disarmed_with_open_positions",
                observed_value=True,
                threshold_value=False,
                fingerprint=_make_fingerprint("kill_switch_desync", scope),
                timestamp_utc=ts_iso,
            ),
        )

    return best


def _eval_reconciliation_drift(
    tel: Mapping[str, Any], cfg: Mapping[str, Any], _now_ts: float, scope: str, ts_iso: str
) -> Optional[Incident]:
    runbook = "python -m apex.fund.ledger_recon && python -m apex.fund.ledger_verify"
    best: Optional[Incident] = None

    uk, drift_usd, u_err = _read_number(tel, ("reconciliation_drift_usd",))
    if u_err:
        return _corrupt_incident("reconciliation_drift", uk or "reconciliation_drift_usd", u_err, runbook, scope, ts_iso)
    if drift_usd is not None:
        abs_usd = abs(drift_usd)
        if abs_usd >= cfg["drift_p0_flatten_usd"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="reconciliation_drift",
                    severity="P0",
                    recommended_level="EMERGENCY_FLATTEN_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Ledger-vs-exchange reconciliation drift hit ${abs_usd:.2f} (>= ${cfg['drift_p0_flatten_usd']:.0f} emergency cap), "
                        f"indicating severe position or equity divergence requiring immediate flatten review."
                    ),
                    runbook_command=runbook,
                    metric_name="reconciliation_drift_usd",
                    observed_value=round(abs_usd, 2),
                    threshold_value=cfg["drift_p0_flatten_usd"],
                    fingerprint=_make_fingerprint("reconciliation_drift", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif abs_usd >= cfg["drift_p0_halt_usd"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="reconciliation_drift",
                    severity="P0",
                    recommended_level="HALT_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Ledger-vs-exchange reconciliation drift reached ${abs_usd:.2f} (>= ${cfg['drift_p0_halt_usd']:.0f} P0 halt limit), "
                        f"requiring an immediate desk halt before another rebalance runs."
                    ),
                    runbook_command=runbook,
                    metric_name="reconciliation_drift_usd",
                    observed_value=round(abs_usd, 2),
                    threshold_value=cfg["drift_p0_halt_usd"],
                    fingerprint=_make_fingerprint("reconciliation_drift", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif abs_usd >= cfg["drift_p1_usd"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="reconciliation_drift",
                    severity="P1",
                    recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Ledger-vs-exchange reconciliation drift reached ${abs_usd:.2f} (>= ${cfg['drift_p1_usd']:.0f} P1 limit), "
                        f"so new entries should pause until fills and funding reconcile."
                    ),
                    runbook_command=runbook,
                    metric_name="reconciliation_drift_usd",
                    observed_value=round(abs_usd, 2),
                    threshold_value=cfg["drift_p1_usd"],
                    fingerprint=_make_fingerprint("reconciliation_drift", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif abs_usd >= cfg["drift_p2_usd"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="reconciliation_drift",
                    severity="P2",
                    recommended_level="DEGRADED_ALERT",
                    diagnosis=_one_line(
                        f"Ledger-vs-exchange reconciliation drift is ${abs_usd:.2f} (>= ${cfg['drift_p2_usd']:.0f} P2 warning), "
                        f"warranting fill and fee audit."
                    ),
                    runbook_command=runbook,
                    metric_name="reconciliation_drift_usd",
                    observed_value=round(abs_usd, 2),
                    threshold_value=cfg["drift_p2_usd"],
                    fingerprint=_make_fingerprint("reconciliation_drift", scope),
                    timestamp_utc=ts_iso,
                ),
            )

    bk, drift_bps, b_err = _read_number(tel, ("reconciliation_drift_bps", "position_drift_bps"))
    if b_err:
        return _corrupt_incident("reconciliation_drift", bk or "reconciliation_drift_bps", b_err, runbook, scope, ts_iso)
    if drift_bps is not None:
        abs_bps = abs(drift_bps)
        if abs_bps >= cfg["drift_p0_flatten_bps"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="reconciliation_drift",
                    severity="P0",
                    recommended_level="EMERGENCY_FLATTEN_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Relative reconciliation drift hit {abs_bps:.1f}bp (>= {cfg['drift_p0_flatten_bps']:.0f}bp emergency cap), "
                        f"requiring immediate flatten review and exchange position audit."
                    ),
                    runbook_command=runbook,
                    metric_name=bk or "reconciliation_drift_bps",
                    observed_value=round(abs_bps, 2),
                    threshold_value=cfg["drift_p0_flatten_bps"],
                    fingerprint=_make_fingerprint("reconciliation_drift", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif abs_bps >= cfg["drift_p0_halt_bps"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="reconciliation_drift",
                    severity="P0",
                    recommended_level="HALT_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Relative reconciliation drift reached {abs_bps:.1f}bp (>= {cfg['drift_p0_halt_bps']:.0f}bp P0 halt limit), "
                        f"requiring a desk halt until journal and exchange state agree."
                    ),
                    runbook_command=runbook,
                    metric_name=bk or "reconciliation_drift_bps",
                    observed_value=round(abs_bps, 2),
                    threshold_value=cfg["drift_p0_halt_bps"],
                    fingerprint=_make_fingerprint("reconciliation_drift", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif abs_bps >= cfg["drift_p1_bps"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="reconciliation_drift",
                    severity="P1",
                    recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Relative reconciliation drift reached {abs_bps:.1f}bp (>= {cfg['drift_p1_bps']:.0f}bp P1 limit), "
                        f"so new entries should pause pending reconciliation."
                    ),
                    runbook_command=runbook,
                    metric_name=bk or "reconciliation_drift_bps",
                    observed_value=round(abs_bps, 2),
                    threshold_value=cfg["drift_p1_bps"],
                    fingerprint=_make_fingerprint("reconciliation_drift", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif abs_bps >= cfg["drift_p2_bps"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="reconciliation_drift",
                    severity="P2",
                    recommended_level="DEGRADED_ALERT",
                    diagnosis=_one_line(
                        f"Relative reconciliation drift is elevated at {abs_bps:.1f}bp (>= {cfg['drift_p2_bps']:.0f}bp P2 warning), "
                        f"meriting ledger verification."
                    ),
                    runbook_command=runbook,
                    metric_name=bk or "reconciliation_drift_bps",
                    observed_value=round(abs_bps, 2),
                    threshold_value=cfg["drift_p2_bps"],
                    fingerprint=_make_fingerprint("reconciliation_drift", scope),
                    timestamp_utc=ts_iso,
                ),
            )

    raw_foreign = tel.get("foreign_fills_detected")
    foreign_n = 1 if raw_foreign is True else (0 if (raw_foreign is False or raw_foreign is None) else None)
    if foreign_n is None:
        _, f_val, f_err = _read_number(tel, ("foreign_fills_detected",))
        if f_err:
            return _corrupt_incident("reconciliation_drift", "foreign_fills_detected", f_err, runbook, scope, ts_iso)
        foreign_n = int(f_val) if f_val is not None else 0
    if foreign_n >= 1:
        best = _pick_higher(
            best,
            Incident(
                invariant="reconciliation_drift",
                severity="P0",
                recommended_level="HALT_RECOMMENDED",
                diagnosis=_one_line(
                    f"Detected {foreign_n} foreign fill(s) not matching this machine's sent cloids, "
                    f"indicating a possible second runner or unauthorized order flow requiring an immediate halt."
                ),
                runbook_command=runbook,
                metric_name="foreign_fills_detected",
                observed_value=foreign_n,
                threshold_value=1,
                fingerprint=_make_fingerprint("reconciliation_drift", scope),
                timestamp_utc=ts_iso,
            ),
        )

    ok_u, unmatched, um_err = _read_number(tel, ("unmatched_open_orders",))
    if um_err:
        return _corrupt_incident("reconciliation_drift", ok_u or "unmatched_open_orders", um_err, runbook, scope, ts_iso)
    if unmatched is not None and unmatched >= cfg["unmatched_orders_p2"]:
        best = _pick_higher(
            best,
            Incident(
                invariant="reconciliation_drift",
                severity="P2",
                recommended_level="DEGRADED_ALERT",
                diagnosis=_one_line(
                    f"Found {int(unmatched)} unmatched open order(s) on the venue (>= {cfg['unmatched_orders_p2']} P2 warning), "
                    f"requiring OMS state reconciliation."
                ),
                runbook_command=runbook,
                metric_name="unmatched_open_orders",
                observed_value=int(unmatched),
                threshold_value=cfg["unmatched_orders_p2"],
                fingerprint=_make_fingerprint("reconciliation_drift", scope),
                timestamp_utc=ts_iso,
            ),
        )

    return best


def _eval_live_slippage_blowout(
    tel: Mapping[str, Any], cfg: Mapping[str, Any], _now_ts: float, scope: str, ts_iso: str
) -> Optional[Incident]:
    runbook = "python -m apex.hl_status && python -m apex.ops_audit --out reports/ops_latest.json"
    key, slip_bps, err = _read_number(tel, ("live_slippage_bps", "slippage_bps", "realized_slippage_bp", "slippage_bps_p95"))
    if err:
        return _corrupt_incident("live_slippage_blowout", key or "live_slippage_bps", err, runbook, scope, ts_iso)
    if slip_bps is None:
        return None

    if slip_bps >= cfg["slippage_p0_bps"]:
        return Incident(
            invariant="live_slippage_blowout",
            severity="P0",
            recommended_level="HALT_RECOMMENDED",
            diagnosis=_one_line(
                f"Realized execution slippage blew out to {slip_bps:.1f}bp (>= {cfg['slippage_p0_bps']:.0f}bp P0 ceiling), "
                f"exceeding the IOC price-band envelope so trading must halt."
            ),
            runbook_command=runbook,
            metric_name=key or "live_slippage_bps",
            observed_value=round(slip_bps, 2),
            threshold_value=cfg["slippage_p0_bps"],
            fingerprint=_make_fingerprint("live_slippage_blowout", scope),
            timestamp_utc=ts_iso,
        )
    if slip_bps >= cfg["slippage_p1_bps"]:
        return Incident(
            invariant="live_slippage_blowout",
            severity="P1",
            recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
            diagnosis=_one_line(
                f"Realized execution slippage spiked to {slip_bps:.1f}bp (>= {cfg['slippage_p1_bps']:.0f}bp P1 limit), "
                f"eroding strategy edge so new entries should pause."
            ),
            runbook_command=runbook,
            metric_name=key or "live_slippage_bps",
            observed_value=round(slip_bps, 2),
            threshold_value=cfg["slippage_p1_bps"],
            fingerprint=_make_fingerprint("live_slippage_blowout", scope),
            timestamp_utc=ts_iso,
        )
    if slip_bps >= cfg["slippage_p2_bps"]:
        return Incident(
            invariant="live_slippage_blowout",
            severity="P2",
            recommended_level="DEGRADED_ALERT",
            diagnosis=_one_line(
                f"Realized execution slippage rose to {slip_bps:.1f}bp (>= {cfg['slippage_p2_bps']:.0f}bp P2 warning), "
                f"indicating thinning book depth."
            ),
            runbook_command=runbook,
            metric_name=key or "live_slippage_bps",
            observed_value=round(slip_bps, 2),
            threshold_value=cfg["slippage_p2_bps"],
            fingerprint=_make_fingerprint("live_slippage_blowout", scope),
            timestamp_utc=ts_iso,
        )
    return None


def _eval_runner_heartbeat_missed(
    tel: Mapping[str, Any], cfg: Mapping[str, Any], now_ts: float, scope: str, ts_iso: str
) -> Optional[Incident]:
    runbook = "python -m apex.hl_status && powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts/keepalive.ps1"
    best: Optional[Incident] = None

    key, hb_age, err = _read_number(tel, ("runner_heartbeat_age_s",))
    if err:
        return _corrupt_incident("runner_heartbeat_missed", key or "runner_heartbeat_age_s", err, runbook, scope, ts_iso)
    if hb_age is None and tel.get("last_runner_heartbeat_ts") is not None:
        _, last_ts, l_err = _read_number(tel, ("last_runner_heartbeat_ts",))
        if l_err:
            return _corrupt_incident("runner_heartbeat_missed", "last_runner_heartbeat_ts", l_err, runbook, scope, ts_iso)
        if last_ts is not None:
            hb_age = now_ts - last_ts

    if hb_age is not None:
        if hb_age < -5.0:
            return _corrupt_incident("runner_heartbeat_missed", "runner_heartbeat_age_s", f"inverted heartbeat age {hb_age:.1f}s", runbook, scope, ts_iso)
        if hb_age >= cfg["heartbeat_p0_s"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="runner_heartbeat_missed",
                    severity="P0",
                    recommended_level="HALT_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Runner heartbeat has been silent for {hb_age:.0f}s (>= {cfg['heartbeat_p0_s']:.0f}s P0 threshold), "
                        f"indicating a stalled execution loop requiring immediate inspection and halt verification."
                    ),
                    runbook_command=runbook,
                    metric_name="runner_heartbeat_age_s",
                    observed_value=round(hb_age, 1),
                    threshold_value=cfg["heartbeat_p0_s"],
                    fingerprint=_make_fingerprint("runner_heartbeat_missed", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif hb_age >= cfg["heartbeat_p1_s"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="runner_heartbeat_missed",
                    severity="P1",
                    recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Runner heartbeat age reached {hb_age:.0f}s (>= {cfg['heartbeat_p1_s']:.0f}s P1 stale cap), "
                        f"so new entries should pause until liveness recovers."
                    ),
                    runbook_command=runbook,
                    metric_name="runner_heartbeat_age_s",
                    observed_value=round(hb_age, 1),
                    threshold_value=cfg["heartbeat_p1_s"],
                    fingerprint=_make_fingerprint("runner_heartbeat_missed", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif hb_age >= cfg["heartbeat_p2_s"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="runner_heartbeat_missed",
                    severity="P2",
                    recommended_level="DEGRADED_ALERT",
                    diagnosis=_one_line(
                        f"Runner heartbeat is overdue at {hb_age:.0f}s (>= {cfg['heartbeat_p2_s']:.0f}s P2 warning), "
                        f"having missed a 5-minute check interval."
                    ),
                    runbook_command=runbook,
                    metric_name="runner_heartbeat_age_s",
                    observed_value=round(hb_age, 1),
                    threshold_value=cfg["heartbeat_p2_s"],
                    fingerprint=_make_fingerprint("runner_heartbeat_missed", scope),
                    timestamp_utc=ts_iso,
                ),
            )

    mk, mn_age, m_err = _read_number(tel, ("mainnet_alive_age_s",))
    if m_err:
        return _corrupt_incident("runner_heartbeat_missed", mk or "mainnet_alive_age_s", m_err, runbook, scope, ts_iso)
    if mn_age is not None and mn_age >= cfg["mainnet_alive_stale_s"]:
        is_armed = tel.get("mainnet_armed", True)
        sev = "P0" if is_armed else "P1"
        lvl = "HALT_RECOMMENDED" if is_armed else "AUTO_PAUSE_ENTRIES_RECOMMENDED"
        best = _pick_higher(
            best,
            Incident(
                invariant="runner_heartbeat_missed",
                severity=sev,
                recommended_level=lvl,
                diagnosis=_one_line(
                    f"Mainnet alive.json heartbeat is stale at {mn_age:.0f}s (>= {cfg['mainnet_alive_stale_s']:.0f}s MAINNET_ALIVE_STALE_S), "
                    f"indicating the live execution loop stopped reporting."
                ),
                runbook_command=runbook,
                metric_name="mainnet_alive_age_s",
                observed_value=round(mn_age, 1),
                threshold_value=cfg["mainnet_alive_stale_s"],
                fingerprint=_make_fingerprint("runner_heartbeat_missed", scope),
                timestamp_utc=ts_iso,
            ),
        )

    fk, fw_age, f_err = _read_number(tel, ("fast_watch_age_s",))
    if f_err:
        return _corrupt_incident("runner_heartbeat_missed", fk or "fast_watch_age_s", f_err, runbook, scope, ts_iso)
    if fw_age is not None:
        if fw_age >= cfg["fast_watch_stale_s"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="runner_heartbeat_missed",
                    severity="P0",
                    recommended_level="HALT_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Five-minute fast_watch heartbeat is stale at {fw_age:.0f}s (>= {cfg['fast_watch_stale_s']:.0f}s FAST_WATCH_STALE_S), "
                        f"leaving intraday stop monitoring blind."
                    ),
                    runbook_command=runbook,
                    metric_name="fast_watch_age_s",
                    observed_value=round(fw_age, 1),
                    threshold_value=cfg["fast_watch_stale_s"],
                    fingerprint=_make_fingerprint("runner_heartbeat_missed", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif fw_age >= cfg["fast_watch_warn_s"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="runner_heartbeat_missed",
                    severity="P2",
                    recommended_level="DEGRADED_ALERT",
                    diagnosis=_one_line(
                        f"Five-minute fast_watch heartbeat is delayed at {fw_age:.0f}s (>= {cfg['fast_watch_warn_s']:.0f}s warning), "
                        f"requiring keepalive verification."
                    ),
                    runbook_command=runbook,
                    metric_name="fast_watch_age_s",
                    observed_value=round(fw_age, 1),
                    threshold_value=cfg["fast_watch_warn_s"],
                    fingerprint=_make_fingerprint("runner_heartbeat_missed", scope),
                    timestamp_utc=ts_iso,
                ),
            )

    tk, tn_age, t_err = _read_number(tel, ("testnet_alive_age_s",))
    if t_err:
        return _corrupt_incident("runner_heartbeat_missed", tk or "testnet_alive_age_s", t_err, runbook, scope, ts_iso)
    if tn_age is not None and tn_age >= cfg["testnet_alive_stale_s"]:
        best = _pick_higher(
            best,
            Incident(
                invariant="runner_heartbeat_missed",
                severity="P1",
                recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
                diagnosis=_one_line(
                    f"Testnet twin runner heartbeat is stale at {tn_age:.0f}s (>= {cfg['testnet_alive_stale_s']:.0f}s TESTNET_ALIVE_STALE_S), "
                    f"so mainnet readiness twin verification is degraded."
                ),
                runbook_command=runbook,
                metric_name="testnet_alive_age_s",
                observed_value=round(tn_age, 1),
                threshold_value=cfg["testnet_alive_stale_s"],
                fingerprint=_make_fingerprint("runner_heartbeat_missed", scope),
                timestamp_utc=ts_iso,
            ),
        )

    return best


def _eval_disk_memory_pressure(
    tel: Mapping[str, Any], cfg: Mapping[str, Any], _now_ts: float, scope: str, ts_iso: str
) -> Optional[Incident]:
    runbook = "python -m apex.hl_status && python -m apex.ops_audit --out reports/ops_latest.json"
    best: Optional[Incident] = None

    dk, disk_free, d_err = _read_number(tel, ("disk_free_gb",))
    if d_err:
        return _corrupt_incident("disk_memory_pressure", dk or "disk_free_gb", d_err, runbook, scope, ts_iso)
    if disk_free is not None:
        if disk_free <= cfg["disk_free_p0_gb"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="disk_memory_pressure",
                    severity="P0",
                    recommended_level="HALT_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Free disk space dropped to {disk_free:.1f}GB (<= {cfg['disk_free_p0_gb']:.0f}GB P0 floor), "
                        f"threatening durable journal and ledger writes so trading must halt."
                    ),
                    runbook_command=runbook,
                    metric_name="disk_free_gb",
                    observed_value=round(disk_free, 2),
                    threshold_value=cfg["disk_free_p0_gb"],
                    fingerprint=_make_fingerprint("disk_memory_pressure", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif disk_free <= cfg["disk_free_p1_gb"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="disk_memory_pressure",
                    severity="P1",
                    recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Free disk space fell to {disk_free:.1f}GB (<= {cfg['disk_free_p1_gb']:.0f}GB P1 floor), "
                        f"so new entries should pause while freeing storage."
                    ),
                    runbook_command=runbook,
                    metric_name="disk_free_gb",
                    observed_value=round(disk_free, 2),
                    threshold_value=cfg["disk_free_p1_gb"],
                    fingerprint=_make_fingerprint("disk_memory_pressure", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif disk_free <= cfg["disk_free_p2_gb"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="disk_memory_pressure",
                    severity="P2",
                    recommended_level="DEGRADED_ALERT",
                    diagnosis=_one_line(
                        f"Free disk space is low at {disk_free:.1f}GB (<= {cfg['disk_free_p2_gb']:.0f}GB MIN_DISK_GB), "
                        f"requiring tape compaction or log cleanup."
                    ),
                    runbook_command=runbook,
                    metric_name="disk_free_gb",
                    observed_value=round(disk_free, 2),
                    threshold_value=cfg["disk_free_p2_gb"],
                    fingerprint=_make_fingerprint("disk_memory_pressure", scope),
                    timestamp_utc=ts_iso,
                ),
            )

    dpk, disk_pct, dp_err = _read_number(tel, ("disk_used_pct",))
    if dp_err:
        return _corrupt_incident("disk_memory_pressure", dpk or "disk_used_pct", dp_err, runbook, scope, ts_iso)
    if disk_pct is not None:
        if disk_pct >= cfg["disk_used_p0_pct"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="disk_memory_pressure",
                    severity="P0",
                    recommended_level="HALT_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Disk utilization reached {disk_pct:.1f}% (>= {cfg['disk_used_p0_pct']:.0f}% P0 ceiling), "
                        f"risking imminent durable-write failures and requiring a desk halt."
                    ),
                    runbook_command=runbook,
                    metric_name="disk_used_pct",
                    observed_value=round(disk_pct, 2),
                    threshold_value=cfg["disk_used_p0_pct"],
                    fingerprint=_make_fingerprint("disk_memory_pressure", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif disk_pct >= cfg["disk_used_p1_pct"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="disk_memory_pressure",
                    severity="P1",
                    recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Disk utilization climbed to {disk_pct:.1f}% (>= {cfg['disk_used_p1_pct']:.0f}% P1 limit), "
                        f"so new entries should pause while reclaiming disk space."
                    ),
                    runbook_command=runbook,
                    metric_name="disk_used_pct",
                    observed_value=round(disk_pct, 2),
                    threshold_value=cfg["disk_used_p1_pct"],
                    fingerprint=_make_fingerprint("disk_memory_pressure", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif disk_pct >= cfg["disk_used_p2_pct"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="disk_memory_pressure",
                    severity="P2",
                    recommended_level="DEGRADED_ALERT",
                    diagnosis=_one_line(
                        f"Disk utilization reached {disk_pct:.1f}% (>= {cfg['disk_used_p2_pct']:.0f}% P2 warning), "
                        f"signaling tightening storage headroom."
                    ),
                    runbook_command=runbook,
                    metric_name="disk_used_pct",
                    observed_value=round(disk_pct, 2),
                    threshold_value=cfg["disk_used_p2_pct"],
                    fingerprint=_make_fingerprint("disk_memory_pressure", scope),
                    timestamp_utc=ts_iso,
                ),
            )

    mpk, mem_pct, mp_err = _read_number(tel, ("memory_used_pct",))
    if mp_err:
        return _corrupt_incident("disk_memory_pressure", mpk or "memory_used_pct", mp_err, runbook, scope, ts_iso)
    if mem_pct is not None:
        if mem_pct >= cfg["mem_used_p0_pct"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="disk_memory_pressure",
                    severity="P0",
                    recommended_level="HALT_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Host memory utilization hit {mem_pct:.1f}% (>= {cfg['mem_used_p0_pct']:.0f}% P0 ceiling), "
                        f"risking OOM termination of trading loops so operations must halt."
                    ),
                    runbook_command=runbook,
                    metric_name="memory_used_pct",
                    observed_value=round(mem_pct, 2),
                    threshold_value=cfg["mem_used_p0_pct"],
                    fingerprint=_make_fingerprint("disk_memory_pressure", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif mem_pct >= cfg["mem_used_p1_pct"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="disk_memory_pressure",
                    severity="P1",
                    recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Host memory utilization reached {mem_pct:.1f}% (>= {cfg['mem_used_p1_pct']:.0f}% P1 limit), "
                        f"so new entries should pause until memory pressure abates."
                    ),
                    runbook_command=runbook,
                    metric_name="memory_used_pct",
                    observed_value=round(mem_pct, 2),
                    threshold_value=cfg["mem_used_p1_pct"],
                    fingerprint=_make_fingerprint("disk_memory_pressure", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif mem_pct >= cfg["mem_used_p2_pct"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="disk_memory_pressure",
                    severity="P2",
                    recommended_level="DEGRADED_ALERT",
                    diagnosis=_one_line(
                        f"Host memory utilization is elevated at {mem_pct:.1f}% (>= {cfg['mem_used_p2_pct']:.0f}% P2 warning), "
                        f"requiring process memory inspection."
                    ),
                    runbook_command=runbook,
                    metric_name="memory_used_pct",
                    observed_value=round(mem_pct, 2),
                    threshold_value=cfg["mem_used_p2_pct"],
                    fingerprint=_make_fingerprint("disk_memory_pressure", scope),
                    timestamp_utc=ts_iso,
                ),
            )

    ck, commit_gb, c_err = _read_number(tel, ("commit_free_gb",))
    if c_err:
        return _corrupt_incident("disk_memory_pressure", ck or "commit_free_gb", c_err, runbook, scope, ts_iso)
    if commit_gb is not None:
        if commit_gb <= cfg["commit_free_p0_gb"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="disk_memory_pressure",
                    severity="P0",
                    recommended_level="HALT_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Available OS commit charge fell to {commit_gb:.1f}GB (<= {cfg['commit_free_p0_gb']:.0f}GB P0 floor), "
                        f"preventing reliable Python runner startup and requiring a desk halt."
                    ),
                    runbook_command=runbook,
                    metric_name="commit_free_gb",
                    observed_value=round(commit_gb, 2),
                    threshold_value=cfg["commit_free_p0_gb"],
                    fingerprint=_make_fingerprint("disk_memory_pressure", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif commit_gb <= cfg["commit_free_p1_gb"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="disk_memory_pressure",
                    severity="P1",
                    recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Available OS commit charge dropped to {commit_gb:.1f}GB (<= {cfg['commit_free_p1_gb']:.0f}GB P1 floor), "
                        f"so new entries should pause until heavy processes clear."
                    ),
                    runbook_command=runbook,
                    metric_name="commit_free_gb",
                    observed_value=round(commit_gb, 2),
                    threshold_value=cfg["commit_free_p1_gb"],
                    fingerprint=_make_fingerprint("disk_memory_pressure", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif commit_gb <= cfg["commit_free_p2_gb"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="disk_memory_pressure",
                    severity="P2",
                    recommended_level="DEGRADED_ALERT",
                    diagnosis=_one_line(
                        f"Available OS commit charge is low at {commit_gb:.1f}GB (<= {cfg['commit_free_p2_gb']:.0f}GB MIN_COMMIT_GB), "
                        f"approaching process-spawn degradation."
                    ),
                    runbook_command=runbook,
                    metric_name="commit_free_gb",
                    observed_value=round(commit_gb, 2),
                    threshold_value=cfg["commit_free_p2_gb"],
                    fingerprint=_make_fingerprint("disk_memory_pressure", scope),
                    timestamp_utc=ts_iso,
                ),
            )

    return best


def _eval_security_posture_regression(
    tel: Mapping[str, Any], cfg: Mapping[str, Any], _now_ts: float, scope: str, ts_iso: str
) -> Optional[Incident]:
    runbook = "python -m apex.app.phone_diag && python -m apex.live.mainnet --check"
    rotate_runbook = (
        "python -m apex.app.phone_diag && Control Center -> phone.rotate_owner (confirm: ROTATE OWNER LINK)"
    )
    best: Optional[Incident] = None

    if bool(tel.get("secret_exposure_detected")):
        best = _pick_higher(
            best,
            Incident(
                invariant="security_posture_regression",
                severity="P0",
                recommended_level="HALT_RECOMMENDED",
                diagnosis=_one_line(
                    "Secret or credential exposure was detected in operational artifacts, "
                    "requiring immediate desk halt and credential rotation."
                ),
                runbook_command=rotate_runbook,
                metric_name="secret_exposure_detected",
                observed_value=True,
                threshold_value=False,
                fingerprint=_make_fingerprint("security_posture_regression", scope),
                timestamp_utc=ts_iso,
            ),
        )

    if bool(tel.get("unsigned_arm_detected")):
        best = _pick_higher(
            best,
            Incident(
                invariant="security_posture_regression",
                severity="P0",
                recommended_level="HALT_RECOMMENDED",
                diagnosis=_one_line(
                    "Detected an unsigned or tampered mainnet ARMED marker (Audit Y07), "
                    "requiring immediate halt and host integrity verification."
                ),
                runbook_command=runbook,
                metric_name="unsigned_arm_detected",
                observed_value=True,
                threshold_value=False,
                fingerprint=_make_fingerprint("security_posture_regression", scope),
                timestamp_utc=ts_iso,
            ),
        )

    if bool(tel.get("unauthenticated_bind_detected")):
        best = _pick_higher(
            best,
            Incident(
                invariant="security_posture_regression",
                severity="P0",
                recommended_level="HALT_RECOMMENDED",
                diagnosis=_one_line(
                    "Control Center or local service bound to an unauthenticated network interface, "
                    "requiring immediate halt and network-binding remediation."
                ),
                runbook_command=rotate_runbook,
                metric_name="unauthenticated_bind_detected",
                observed_value=True,
                threshold_value=False,
                fingerprint=_make_fingerprint("security_posture_regression", scope),
                timestamp_utc=ts_iso,
            ),
        )

    ak, api_days, a_err = _read_number(tel, ("api_wallet_days_left",))
    if a_err:
        return _corrupt_incident("security_posture_regression", ak or "api_wallet_days_left", a_err, runbook, scope, ts_iso)
    if api_days is not None:
        if api_days <= cfg["api_wallet_p0_days"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="security_posture_regression",
                    severity="P0",
                    recommended_level="HALT_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Mainnet API wallet has expired ({api_days:.1f} days remaining), "
                        f"blocking live order signing until rotated on app.hyperliquid.xyz -> API."
                    ),
                    runbook_command=runbook,
                    metric_name="api_wallet_days_left",
                    observed_value=round(api_days, 2),
                    threshold_value=cfg["api_wallet_p0_days"],
                    fingerprint=_make_fingerprint("security_posture_regression", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif api_days <= cfg["api_wallet_p1_days"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="security_posture_regression",
                    severity="P1",
                    recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Mainnet API wallet expires in {api_days:.1f} days (<= {cfg['api_wallet_p1_days']:.0f}d P1 threshold), "
                        f"so new entries should pause until wallet rotation is completed."
                    ),
                    runbook_command=runbook,
                    metric_name="api_wallet_days_left",
                    observed_value=round(api_days, 2),
                    threshold_value=cfg["api_wallet_p1_days"],
                    fingerprint=_make_fingerprint("security_posture_regression", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif api_days <= cfg["api_wallet_p2_days"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="security_posture_regression",
                    severity="P2",
                    recommended_level="DEGRADED_ALERT",
                    diagnosis=_one_line(
                        f"Mainnet API wallet expires in {api_days:.1f} days (<= {cfg['api_wallet_p2_days']:.0f}d Audit Y14 warning), "
                        f"requiring scheduled rotation before expiry."
                    ),
                    runbook_command=runbook,
                    metric_name="api_wallet_days_left",
                    observed_value=round(api_days, 2),
                    threshold_value=cfg["api_wallet_p2_days"],
                    fingerprint=_make_fingerprint("security_posture_regression", scope),
                    timestamp_utc=ts_iso,
                ),
            )

    tk, tls_days, t_err = _read_number(tel, ("tls_cert_days_left",))
    if t_err:
        return _corrupt_incident("security_posture_regression", tk or "tls_cert_days_left", t_err, runbook, scope, ts_iso)
    if tls_days is not None:
        if tls_days <= cfg["tls_cert_p0_days"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="security_posture_regression",
                    severity="P0",
                    recommended_level="HALT_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Remote Control Center TLS certificate has expired ({tls_days:.1f} days left), "
                        f"breaking authenticated mobile kill-switch access and requiring a halt."
                    ),
                    runbook_command=runbook,
                    metric_name="tls_cert_days_left",
                    observed_value=round(tls_days, 2),
                    threshold_value=cfg["tls_cert_p0_days"],
                    fingerprint=_make_fingerprint("security_posture_regression", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif tls_days <= cfg["tls_cert_p1_days"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="security_posture_regression",
                    severity="P1",
                    recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
                    diagnosis=_one_line(
                        f"Remote Control Center TLS certificate expires in {tls_days:.1f} days (<= {cfg['tls_cert_p1_days']:.0f}d P1 limit), "
                        f"so new entries should pause until renewal succeeds."
                    ),
                    runbook_command=runbook,
                    metric_name="tls_cert_days_left",
                    observed_value=round(tls_days, 2),
                    threshold_value=cfg["tls_cert_p1_days"],
                    fingerprint=_make_fingerprint("security_posture_regression", scope),
                    timestamp_utc=ts_iso,
                ),
            )
        elif tls_days <= cfg["tls_cert_p2_days"]:
            best = _pick_higher(
                best,
                Incident(
                    invariant="security_posture_regression",
                    severity="P2",
                    recommended_level="DEGRADED_ALERT",
                    diagnosis=_one_line(
                        f"Remote Control Center TLS certificate expires in {tls_days:.1f} days (<= {cfg['tls_cert_p2_days']:.0f}d P2 warning), "
                        f"requiring renewal verification."
                    ),
                    runbook_command=runbook,
                    metric_name="tls_cert_days_left",
                    observed_value=round(tls_days, 2),
                    threshold_value=cfg["tls_cert_p2_days"],
                    fingerprint=_make_fingerprint("security_posture_regression", scope),
                    timestamp_utc=ts_iso,
                ),
            )

    raw_regs = tel.get("security_regressions")
    if isinstance(raw_regs, (list, tuple)) and len(raw_regs) > 0:
        clean_regs = [_one_line(str(item)) for item in raw_regs if str(item).strip()]
        if clean_regs:
            joined_lower = " ".join(clean_regs).lower()
            is_critical = any(tag in joined_lower for tag in _CRITICAL_SECURITY_TAGS)
            sev = "P0" if is_critical else "P1"
            lvl = "HALT_RECOMMENDED" if is_critical else "AUTO_PAUSE_ENTRIES_RECOMMENDED"
            preview = ", ".join(clean_regs[:4])
            best = _pick_higher(
                best,
                Incident(
                    invariant="security_posture_regression",
                    severity=sev,
                    recommended_level=lvl,
                    diagnosis=_one_line(
                        f"Security posture regression flagged {len(clean_regs)} failed control(s) ({preview}), "
                        f"requiring immediate security verification before resuming risk-taking."
                    ),
                    runbook_command=rotate_runbook if is_critical else runbook,
                    metric_name="security_regressions",
                    observed_value=clean_regs,
                    threshold_value=[],
                    fingerprint=_make_fingerprint("security_posture_regression", scope),
                    timestamp_utc=ts_iso,
                ),
            )

    if tel.get("security_posture_ok") is False:
        best = _pick_higher(
            best,
            Incident(
                invariant="security_posture_regression",
                severity="P1",
                recommended_level="AUTO_PAUSE_ENTRIES_RECOMMENDED",
                diagnosis=_one_line(
                    "Security posture audit reported unhealthy status (security_posture_ok=False), "
                    "so new entries should pause until host and token hardening checks pass."
                ),
                runbook_command=runbook,
                metric_name="security_posture_ok",
                observed_value=False,
                threshold_value=True,
                fingerprint=_make_fingerprint("security_posture_regression", scope),
                timestamp_utc=ts_iso,
            ),
        )

    return best


_EVALUATORS = (
    ("feed_staleness", _eval_feed_staleness),
    ("ws_disconnect_storm", _eval_ws_disconnect_storm),
    ("clock_skew_ms", _eval_clock_skew_ms),
    ("rate_limit_exhaustion", _eval_rate_limit_exhaustion),
    ("margin_utilization_spike", _eval_margin_utilization_spike),
    ("adl_priority_spike", _eval_adl_priority_spike),
    ("kill_switch_desync", _eval_kill_switch_desync),
    ("reconciliation_drift", _eval_reconciliation_drift),
    ("live_slippage_blowout", _eval_live_slippage_blowout),
    ("runner_heartbeat_missed", _eval_runner_heartbeat_missed),
    ("disk_memory_pressure", _eval_disk_memory_pressure),
    ("security_posture_regression", _eval_security_posture_regression),
)


def evaluate_desk_health(
    telemetry_snapshot: Mapping[str, Any],
    thresholds: Optional[Mapping[str, Any]] = None,
    now_ts: Optional[Any] = None,
) -> EscalationDecision:
    """Evaluate all 12 deterministic desk-health invariants and return an advisory EscalationDecision.

    Pure function: performs zero disk I/O, zero network I/O, and never mutates live trading state
    (`mutated_live_state=False`).
    """
    if not isinstance(telemetry_snapshot, Mapping):
        raise TypeError("telemetry_snapshot must be a mapping")

    ts = _coerce_now_ts(now_ts, telemetry_snapshot)
    ts_iso = _utc_iso(ts)
    cfg = _merge_thresholds(thresholds)
    scope = _one_line(str(telemetry_snapshot.get("scope") or telemetry_snapshot.get("runner") or "desk"))[:48] or "desk"

    incidents: List[Incident] = []
    statuses: Dict[str, str] = {}

    for inv_name, evaluator in _EVALUATORS:
        inc = evaluator(telemetry_snapshot, cfg[inv_name], ts, scope, ts_iso)
        if inc is None:
            statuses[inv_name] = "PASS"
        else:
            statuses[inv_name] = f"BREACH:{inc.severity}"
            incidents.append(inc)

    incidents.sort(
        key=lambda item: (
            -SEVERITY_RANK[item.severity],
            -ESCALATION_RANK[item.recommended_level],
            item.invariant,
        )
    )

    if not incidents:
        level = "NOMINAL"
        highest_severity = "INFO"
        summary = "All 12 desk-health invariants passed; operations are NOMINAL (advisory-only, mutated_live_state=False)."
        actions: Tuple[str, ...] = ()
    else:
        level = max((inc.recommended_level for inc in incidents), key=lambda lv: ESCALATION_RANK[lv])
        highest_severity = max((inc.severity for inc in incidents), key=lambda sv: SEVERITY_RANK[sv])
        lead = incidents[0]
        extra = f" (+{len(incidents) - 1} additional incident(s))" if len(incidents) > 1 else ""
        summary = _one_line(
            f"[{highest_severity} | {level}] {lead.invariant}: {lead.diagnosis}{extra}"
        )
        seen_cmds: List[str] = []
        for inc in incidents:
            if inc.runbook_command not in seen_cmds:
                seen_cmds.append(inc.runbook_command)
        actions = tuple(seen_cmds)

    return EscalationDecision(
        level=level,
        highest_severity=highest_severity,
        incidents=tuple(incidents),
        evaluated_invariants=INVARIANT_NAMES,
        invariant_statuses=statuses,
        summary=summary,
        recommended_actions=actions,
        evaluated_at_utc=ts_iso,
        evaluated_at_ts=ts,
        mutated_live_state=False,
        advisory_only=True,
    )


# --------------------------------------------------------------------------- AlertDispatcher (Deduplication, Backoff, Formatters)


@dataclasses.dataclass
class _DedupState:
    last_sent_ts: float
    next_allowed_ts: float
    last_severity_rank: int
    last_level_rank: int
    send_count: int = 0
    suppressed_count: int = 0


_DISCORD_COLORS: Dict[str, int] = {
    "P0": 15158332,  # Red (#E74C3C)
    "P1": 15105570,  # Orange (#E67E22)
    "P2": 15844367,  # Amber (#F1C40F)
    "INFO": 3066993,  # Green (#2ECC71)
}

_PAGERDUTY_SEVERITY: Dict[str, str] = {
    "P0": "critical",
    "P1": "error",
    "P2": "warning",
    "INFO": "info",
}


class AlertDispatcher:
    """Pure deterministic stateful deduplicator, cooldown tracker, and safe multi-channel payload formatter.

    Performs ZERO network calls: validates webhook URLs against SSRF policy (Audit L-03), scrubs all
    secrets/addresses via `redact_alert_text`, suppresses duplicate alert storms via exponential
    cooldown backoff, and immediately allows P0 / severity-upgrade bypasses (including quiet hours).
    """

    def __init__(
        self,
        *,
        base_cooldown_s: float = 300.0,
        max_cooldown_s: float = 3600.0,
        backoff_factor: float = 2.0,
        p0_cooldown_s: float = 60.0,
        p0_max_cooldown_s: float = 300.0,
        quiet_hours_utc: Optional[Tuple[int, int]] = None,
        allowed_hosts: Optional[Iterable[str]] = None,
    ) -> None:
        if base_cooldown_s < 0 or max_cooldown_s < base_cooldown_s:
            raise ValueError("base_cooldown_s must be >= 0 and <= max_cooldown_s")
        if backoff_factor < 1.0:
            raise ValueError("backoff_factor must be >= 1.0")
        if p0_cooldown_s < 0 or p0_max_cooldown_s < p0_cooldown_s:
            raise ValueError("p0_cooldown_s must be >= 0 and <= p0_max_cooldown_s")
        if quiet_hours_utc is not None:
            if (
                not isinstance(quiet_hours_utc, tuple)
                or len(quiet_hours_utc) != 2
                or not all(isinstance(h, int) and 0 <= h <= 23 for h in quiet_hours_utc)
            ):
                raise ValueError("quiet_hours_utc must be a (start_hour, end_hour) tuple with hours in 0..23")

        self.base_cooldown_s = float(base_cooldown_s)
        self.max_cooldown_s = float(max_cooldown_s)
        self.backoff_factor = float(backoff_factor)
        self.p0_cooldown_s = float(p0_cooldown_s)
        self.p0_max_cooldown_s = float(p0_max_cooldown_s)
        self.quiet_hours_utc = quiet_hours_utc
        self.allowed_hosts: Optional[FrozenSet[str]] = (
            None
            if allowed_hosts is None
            else frozenset(str(h).strip().lower() for h in allowed_hosts if str(h).strip())
        )
        self._state: Dict[Tuple[str, str], _DedupState] = {}
        self._total_dispatched: int = 0
        self._total_suppressed: int = 0
        self._total_quiet_suppressed: int = 0
        self._total_p0_bypasses: int = 0

    def is_quiet_hour(self, now_ts: float) -> bool:
        """Return True if `now_ts` (UTC epoch seconds) falls inside configured `quiet_hours_utc`."""
        if self.quiet_hours_utc is None:
            return False
        start_h, end_h = self.quiet_hours_utc
        if start_h == end_h:
            return False
        hour = _dt.datetime.fromtimestamp(now_ts, tz=_dt.timezone.utc).hour
        if start_h < end_h:
            return start_h <= hour < end_h
        return hour >= start_h or hour < end_h

    def _cooldown_duration(self, severity: str, send_count: int) -> float:
        base = self.p0_cooldown_s if severity == "P0" else self.base_cooldown_s
        cap = self.p0_max_cooldown_s if severity == "P0" else self.max_cooldown_s
        exp = min(max(0, send_count - 1), 16)
        return min(cap, base * (self.backoff_factor ** exp))

    def format_payload(
        self,
        decision: EscalationDecision,
        *,
        channel: str,
        target_url: str,
        incidents: Optional[Sequence[Incident]] = None,
        chat_id: Optional[str] = None,
        routing_key: Optional[str] = None,
        allowed_hosts: Optional[Iterable[str]] = None,
        bypass_quiet_hours: bool = False,
        escalation_bypass: bool = False,
    ) -> AlertPayload:
        """Validate webhook URL and format a strictly redacted, JSON-safe channel payload without network I/O."""
        if channel not in SUPPORTED_CHANNELS:
            raise ValueError(f"unsupported channel {channel!r}; expected one of {SUPPORTED_CHANNELS}")

        effective_hosts = allowed_hosts if allowed_hosts is not None else self.allowed_hosts
        validated_url = validate_webhook_url(target_url, allowed_hosts=effective_hosts)
        parsed_host = (urlsplit(validated_url).hostname or "").lower()
        safe_url = redact_alert_text(validated_url)

        active = tuple(incidents) if incidents is not None else decision.incidents
        if active:
            sev = max((inc.severity for inc in active), key=lambda s: SEVERITY_RANK[s])
            lvl = max((inc.recommended_level for inc in active), key=lambda lv: ESCALATION_RANK[lv])
            fp_src = "|".join(sorted({inc.fingerprint for inc in active}))
            fp = active[0].fingerprint if len(active) == 1 else hashlib.sha256(fp_src.encode("utf-8")).hexdigest()[:16]
        else:
            sev = decision.highest_severity
            lvl = decision.level
            fp = hashlib.sha256(f"{lvl}|{decision.evaluated_at_utc}".encode("utf-8")).hexdigest()[:16]

        title = redact_alert_text(f"[{sev} | {lvl}] APEX Desk Watchdog ({len(active)} incident(s))")
        lines = [title, f"Summary: {redact_alert_text(decision.summary)}"]
        for inc in active:
            lines.append(
                f"- [{inc.severity}] {inc.invariant}: {redact_alert_text(inc.diagnosis)} | "
                f"Runbook: {redact_alert_text(inc.runbook_command)}"
            )
        lines.append("Safety: advisory_only=true | mutated_live_state=false")
        text = redact_alert_text("\n".join(lines))

        if channel == "slack_webhook":
            body: Dict[str, Any] = {
                "text": text,
                "blocks": [
                    {"type": "header", "text": {"type": "plain_text", "text": title[:150]}},
                    {"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}},
                    {
                        "type": "context",
                        "elements": [
                            {
                                "type": "mrkdwn",
                                "text": (
                                    f"fingerprint={fp} | at={decision.evaluated_at_utc} | "
                                    "advisory_only=true | mutated_live_state=false"
                                ),
                            }
                        ],
                    },
                ],
            }
        elif channel == "discord_webhook":
            runbook_str = "\n".join(f"`{redact_alert_text(cmd)}`" for cmd in decision.recommended_actions) or "`python -m apex.hl_status`"
            body = {
                "content": title,
                "embeds": [
                    {
                        "title": title[:256],
                        "description": text[:4000],
                        "color": _DISCORD_COLORS.get(sev, _DISCORD_COLORS["INFO"]),
                        "timestamp": decision.evaluated_at_utc,
                        "fields": [
                            {"name": "Escalation", "value": lvl, "inline": True},
                            {"name": "Severity", "value": sev, "inline": True},
                            {"name": "Live State Mutated", "value": "false (advisory-only)", "inline": True},
                            {"name": "Runbook", "value": runbook_str[:1024], "inline": False},
                        ],
                    }
                ],
            }
        elif channel == "telegram_bot":
            body = {
                "chat_id": redact_alert_text(str(chat_id or "operator")),
                "text": text[:4000],
                "parse_mode": "Markdown",
                "disable_web_page_preview": True,
                "disable_notification": sev in ("INFO", "P2"),
            }
        else:  # pagerduty_v2
            # Never emit raw secret routing_key in logged/offline payload dicts.
            masked_routing = "[REDACTED_ROUTING_KEY]" if routing_key else "[UNSET_ROUTING_KEY]"
            body = {
                "routing_key": masked_routing,
                "event_action": "trigger",
                "dedup_key": f"apex-sentinel-{fp}",
                "payload": {
                    "summary": title[:1024],
                    "source": "apex-incident-sentinel",
                    "severity": _PAGERDUTY_SEVERITY.get(sev, "warning"),
                    "timestamp": decision.evaluated_at_utc,
                    "component": "trading-desk",
                    "group": "apex-live-ops",
                    "class": active[0].invariant if len(active) == 1 else lvl,
                    "custom_details": {
                        "escalation_level": lvl,
                        "highest_severity": sev,
                        "mutated_live_state": False,
                        "advisory_only": True,
                        "recommended_actions": list(decision.recommended_actions),
                        "incidents": [inc.to_dict() for inc in active],
                    },
                },
            }

        safe_body = _redact_obj(body)
        headers = {"Content-Type": "application/json", "X-APEX-Advisory-Only": "true"}

        return AlertPayload(
            channel=channel,
            target_url=safe_url,
            target_host=parsed_host,
            severity=sev,
            escalation_level=lvl,
            fingerprint=fp,
            title=title,
            text=text,
            body=safe_body,
            headers=headers,
            created_at_utc=decision.evaluated_at_utc,
            bypass_quiet_hours=bypass_quiet_hours,
            escalation_bypass=escalation_bypass,
            mutated_live_state=False,
            transmitted=False,
        )

    def dispatch(
        self,
        decision: EscalationDecision,
        *,
        channel: str,
        target_url: str,
        now_ts: Optional[float] = None,
        chat_id: Optional[str] = None,
        routing_key: Optional[str] = None,
        allowed_hosts: Optional[Iterable[str]] = None,
    ) -> Optional[AlertPayload]:
        """Evaluate dedup/cooldown/quiet-hours policy and return a redacted AlertPayload or None if suppressed.

        Always validates `channel` and `target_url` first (fail-closed SSRF enforcement).
        Never performs network I/O or mutates live state.
        """
        if channel not in SUPPORTED_CHANNELS:
            raise ValueError(f"unsupported channel {channel!r}; expected one of {SUPPORTED_CHANNELS}")
        effective_hosts = allowed_hosts if allowed_hosts is not None else self.allowed_hosts
        validate_webhook_url(target_url, allowed_hosts=effective_hosts)

        if not decision.incidents or decision.level == "NOMINAL":
            return None

        ts = float(now_ts) if now_ts is not None else decision.evaluated_at_ts
        if not math.isfinite(ts):
            raise ValueError("now_ts must be finite")

        in_quiet = self.is_quiet_hour(ts)
        eligible: List[Incident] = []
        any_quiet_bypass = False
        any_escalation_bypass = False

        for inc in decision.incidents:
            sev_rank = SEVERITY_RANK[inc.severity]
            lvl_rank = ESCALATION_RANK[inc.recommended_level]
            is_p0 = inc.severity == "P0"

            if in_quiet and not is_p0:
                self._total_suppressed += 1
                self._total_quiet_suppressed += 1
                st = self._state.get((channel, inc.fingerprint))
                if st is not None:
                    st.suppressed_count += 1
                continue

            key = (channel, inc.fingerprint)
            st = self._state.get(key)
            if st is None:
                eligible.append(inc)
                if in_quiet and is_p0:
                    any_quiet_bypass = True
                    self._total_p0_bypasses += 1
                continue

            escalated = sev_rank > st.last_severity_rank or lvl_rank > st.last_level_rank
            if escalated:
                eligible.append(inc)
                any_escalation_bypass = True
                if is_p0:
                    self._total_p0_bypasses += 1
                    if in_quiet:
                        any_quiet_bypass = True
                continue

            if ts >= st.next_allowed_ts:
                eligible.append(inc)
                if in_quiet and is_p0:
                    any_quiet_bypass = True
                    self._total_p0_bypasses += 1
                continue

            # Suppressed duplicate within cooldown window
            st.suppressed_count += 1
            self._total_suppressed += 1

        if not eligible:
            return None

        for inc in eligible:
            key = (channel, inc.fingerprint)
            sev_rank = SEVERITY_RANK[inc.severity]
            lvl_rank = ESCALATION_RANK[inc.recommended_level]
            prev = self._state.get(key)
            if prev is None:
                send_count = 1
            elif sev_rank > prev.last_severity_rank or lvl_rank > prev.last_level_rank:
                # Reset backoff counter on escalation so repeated critical updates follow P0 cadence
                send_count = 1
            else:
                send_count = prev.send_count + 1
            cooldown = self._cooldown_duration(inc.severity, send_count)
            self._state[key] = _DedupState(
                last_sent_ts=ts,
                next_allowed_ts=ts + cooldown,
                last_severity_rank=sev_rank,
                last_level_rank=lvl_rank,
                send_count=send_count,
                suppressed_count=prev.suppressed_count if prev is not None else 0,
            )

        self._total_dispatched += 1
        return self.format_payload(
            decision,
            channel=channel,
            target_url=target_url,
            incidents=eligible,
            chat_id=chat_id,
            routing_key=routing_key,
            allowed_hosts=effective_hosts,
            bypass_quiet_hours=any_quiet_bypass,
            escalation_bypass=any_escalation_bypass,
        )

    def dispatch_many(
        self,
        decision: EscalationDecision,
        targets: Sequence[Mapping[str, Any]],
        now_ts: Optional[float] = None,
    ) -> List[AlertPayload]:
        """Fan out a decision across multiple configured channel targets without network I/O."""
        payloads: List[AlertPayload] = []
        for target in targets:
            payload = self.dispatch(
                decision,
                channel=str(target["channel"]),
                target_url=str(target["target_url"]),
                now_ts=now_ts,
                chat_id=target.get("chat_id"),
                routing_key=target.get("routing_key"),
                allowed_hosts=target.get("allowed_hosts"),
            )
            if payload is not None:
                payloads.append(payload)
        return payloads

    def stats(self) -> Dict[str, Any]:
        """Return deterministic JSON-safe dispatcher telemetry."""
        return {
            "total_dispatched": self._total_dispatched,
            "total_suppressed": self._total_suppressed,
            "total_quiet_suppressed": self._total_quiet_suppressed,
            "total_p0_bypasses": self._total_p0_bypasses,
            "tracked_keys": len(self._state),
            "mutated_live_state": False,
        }

    def reset(self) -> None:
        """Clear in-memory deduplication state and counters."""
        self._state.clear()
        self._total_dispatched = 0
        self._total_suppressed = 0
        self._total_quiet_suppressed = 0
        self._total_p0_bypasses = 0
