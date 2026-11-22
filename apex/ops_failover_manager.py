"""APEX Multi-Region Split-Brain Prevention Lease, Failover Coordinator & Canary Release Gate.

Why this module exists
----------------------
Live multi-region trading across Tokyo VPS primary (`tokyo-primary`), Singapore standby
(`singapore-standby`), and local operator PC (`pc-operator`) requires three deterministic,
fail-closed high-availability controls:
  1. Monotonic fencing-token leader leases (`LeaderLeaseStore`) guaranteeing AT MOST ONE
     executing leader at any wall-clock instant with clock-skew dead-band protection so a
     stale or partitioned primary immediately self-demotes (`FENCING_TOKEN_STALE -> REFUSE_EXECUTION`).
  2. Multi-region venue latency, packet-loss, clock-skew, and security-posture scoring
     (`evaluate_failover`) that keeps a healthy primary stable (anti-flap), selects the
     lowest-latency healthy standby when primary fails, halts fail-closed when no healthy
     host exists, and enforces an explicit human-signoff guard before live funded cutover.
  3. Zero-downtime canary release gating (`evaluate_canary_release`) comparing candidate
     deployment metrics against production baseline to emit `PROMOTE_CANARY`, `HOLD_OBSERVE`,
     or `AUTO_ROLLBACK_REQUIRED`.

Hard invariants (`AGENTS.md`, `docs/GROUND_TRUTH.md` §0, §4, §6, `docs/GO_LIVE_READINESS_PLAYBOOK.md`)
------------------------------------------------------------------------------------------------------
- Pure Python standard library ONLY — zero third-party packages, zero sockets/HTTP/SSH/subprocesses.
- Zero disk writes unless the caller explicitly passes `state_path` to `LeaderLeaseStore`
  (atomic temp-file + fsync + `os.replace` exclusively inside caller-supplied parent path).
- Advisory-only failover & canary decisions: `mutated_live_state` is always `False` and
  `advisory_only` is always `True` (enforced in `__post_init__`). Software NEVER auto-arms
  live capital or migrates mainnet keys.
- Strictly deterministic and RFC 8259 JSON-safe (`json.dumps(..., allow_nan=False)`).
- Full specification: `docs/pending/MULTI_REGION_FAILOVER_SPEC.md`.
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import hashlib
import json
import math
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

# --------------------------------------------------------------------------- Canonical constants & schemas

SCHEMA_VERSION = 1

DEFAULT_LEASE_TTL_MS = 30_000
DEFAULT_CLOCK_SKEW_GUARD_MS = 1_000

DEFAULT_MAX_CLOCK_SKEW_MS = 250.0
DEFAULT_MAX_RTT_MS = 150.0
DEFAULT_MAX_PACKET_LOSS_PCT = 1.0
DEFAULT_MAX_HEARTBEAT_AGE_MS = 15_000.0

LEASE_STATUSES: Tuple[str, ...] = ("VACANT", "ACTIVE", "STEPPED_DOWN", "EXPIRED")
HOST_ROLES: Tuple[str, ...] = ("primary", "standby", "operator")
FAILOVER_ACTIONS: Tuple[str, ...] = ("KEEP_PRIMARY", "FAILOVER_TO_STANDBY", "HALT_NO_HEALTHY_HOST")
CANARY_DECISIONS: Tuple[str, ...] = ("PROMOTE_CANARY", "HOLD_OBSERVE", "AUTO_ROLLBACK_REQUIRED")

CANONICAL_VENUES: Tuple[str, ...] = (
    "hyperliquid",
    "binance",
    "bybit",
    "okx",
    "deribit",
    "intafaced",
)

# Weights sum to 1.00 across canonical venues; Hyperliquid carries primary live pilot weight.
VENUE_RTT_WEIGHTS: Dict[str, float] = {
    "hyperliquid": 0.40,
    "binance": 0.15,
    "bybit": 0.12,
    "okx": 0.12,
    "deribit": 0.11,
    "intafaced": 0.10,
}
_UNKNOWN_VENUE_WEIGHT = 0.05

SCORE_WEIGHTS: Dict[str, float] = {
    "rtt": 0.50,
    "packet_loss": 0.20,
    "clock_skew": 0.20,
    "ops": 0.10,
}

# Default canary thresholds grounded in APEX operational limits (docs/pending/MULTI_REGION_FAILOVER_SPEC.md).
DEFAULT_CANARY_THRESHOLDS: Dict[str, float] = {
    "min_sample_count": 50.0,
    "min_observation_minutes": 30.0,
    "max_error_rate_rollback": 0.02,
    "max_error_rate_delta_rollback": 0.01,
    "error_rate_mult_rollback": 2.5,
    "error_rate_mult_floor": 0.005,
    "max_error_rate_hold": 0.005,
    "max_error_rate_delta_hold": 0.003,
    "max_p99_latency_ms_rollback": 250.0,
    "max_p99_delta_ms_rollback": 75.0,
    "p99_latency_mult_rollback": 1.75,
    "max_p99_latency_ms_hold": 175.0,
    "max_p99_delta_ms_hold": 35.0,
    "p99_latency_mult_hold": 1.35,
    "max_slippage_bps_rollback": 15.0,
    "max_slippage_delta_bps_rollback": 5.0,
    "max_slippage_bps_hold": 10.0,
    "max_slippage_delta_bps_hold": 2.5,
    "max_reconciliation_drift_usd_rollback": 25.0,
    "max_reconciliation_drift_usd_delta_rollback": 15.0,
    "max_reconciliation_drift_usd_hold": 5.0,
    "max_reconciliation_drift_bps_rollback": 25.0,
    "max_reconciliation_drift_bps_delta_rollback": 15.0,
    "max_reconciliation_drift_bps_hold": 5.0,
    "max_foreign_fills_rollback": 1.0,
}

# --------------------------------------------------------------------------- Exceptions


class LeaseStoreCorruptError(ValueError):
    """Raised when a persisted lease file is corrupt, tampered, or regresses fencing tokens."""


# --------------------------------------------------------------------------- Internal helpers


def _utc_iso_from_ms(epoch_ms: int) -> str:
    return _dt.datetime.fromtimestamp(epoch_ms / 1000.0, tz=_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _is_valid_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _sanitize_json(obj: Any) -> Any:
    """Convert nested structures into strictly RFC 8259 JSON-safe primitives."""
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else str(obj)
    if isinstance(obj, Mapping):
        return {str(k): _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    return str(obj)


def _canonical_checksum(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(_sanitize_json(payload), allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _replace_retry(src: Path, dst: Path, tries: int = 20, wait_s: float = 0.02) -> None:
    """Atomic os.replace with bounded retry for Windows transient file-handle contention."""
    for attempt in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == tries - 1:
                raise
            time.sleep(wait_s * (1 + attempt // 5))


def _fsync_dir(directory: Path) -> None:
    if os.name == "nt":
        return
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Write JSON atomically into `path.parent` using flush + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(_sanitize_json(payload), allow_nan=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    try:
        with open(tmp, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_retry(tmp, path)
        _fsync_dir(path.parent)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


# --------------------------------------------------------------------------- Dataclasses


@dataclasses.dataclass(frozen=True)
class LeaseState:
    """Immutable snapshot of the monotonic fencing-token leader lease."""

    leader_host_id: Optional[str]
    fencing_token: int
    lease_epoch: int
    acquired_at_ms: int
    renewed_at_ms: int
    expires_at_ms: int
    lease_ttl_ms: int
    clock_skew_guard_ms: int
    safe_until_ms: int
    status: str
    renewal_count: int = 0
    previous_leader_host_id: Optional[str] = None
    last_reason: str = "INITIALIZED"

    def __post_init__(self) -> None:
        if self.status not in LEASE_STATUSES:
            raise ValueError(f"invalid lease status: {self.status!r}")
        for name in (
            "fencing_token",
            "lease_epoch",
            "acquired_at_ms",
            "renewed_at_ms",
            "expires_at_ms",
            "lease_ttl_ms",
            "clock_skew_guard_ms",
            "safe_until_ms",
            "renewal_count",
        ):
            val = getattr(self, name)
            if not _is_valid_int(val) or val < 0:
                raise ValueError(f"{name} must be a non-negative integer (got {val!r})")
        if self.status == "ACTIVE":
            if not isinstance(self.leader_host_id, str) or not self.leader_host_id.strip():
                raise ValueError("ACTIVE lease requires a non-empty leader_host_id")
            if self.fencing_token < 1 or self.lease_epoch < 1:
                raise ValueError("ACTIVE lease requires fencing_token >= 1 and lease_epoch >= 1")
            if self.expires_at_ms <= self.renewed_at_ms:
                raise ValueError("ACTIVE lease requires expires_at_ms > renewed_at_ms")
            if self.safe_until_ms > self.expires_at_ms:
                raise ValueError("safe_until_ms cannot exceed expires_at_ms")
        elif self.status in ("VACANT", "STEPPED_DOWN"):
            if self.leader_host_id is not None:
                raise ValueError(f"{self.status} lease must have leader_host_id=None")

    def is_active_at(self, now_ms: int) -> bool:
        """Return True if this lease has an active leader and has not yet reached expires_at_ms."""
        if not _is_valid_int(now_ms) or now_ms < 0:
            return False
        return (
            self.status == "ACTIVE"
            and self.leader_host_id is not None
            and now_ms >= self.renewed_at_ms
            and now_ms < self.expires_at_ms
        )

    def is_safe_to_execute_at(self, now_ms: int) -> bool:
        """Return True only when active AND strictly before the clock-skew guard dead-band."""
        return self.is_active_at(now_ms) and now_ms < self.safe_until_ms

    def remaining_ttl_ms(self, now_ms: int) -> int:
        if not self.is_active_at(now_ms):
            return 0
        return max(0, self.expires_at_ms - now_ms)

    def remaining_safe_ms(self, now_ms: int) -> int:
        if not self.is_safe_to_execute_at(now_ms):
            return 0
        return max(0, self.safe_until_ms - now_ms)

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(
            {
                "leader_host_id": self.leader_host_id,
                "fencing_token": self.fencing_token,
                "lease_epoch": self.lease_epoch,
                "acquired_at_ms": self.acquired_at_ms,
                "renewed_at_ms": self.renewed_at_ms,
                "expires_at_ms": self.expires_at_ms,
                "lease_ttl_ms": self.lease_ttl_ms,
                "clock_skew_guard_ms": self.clock_skew_guard_ms,
                "safe_until_ms": self.safe_until_ms,
                "status": self.status,
                "renewal_count": self.renewal_count,
                "previous_leader_host_id": self.previous_leader_host_id,
                "last_reason": self.last_reason,
            }
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "LeaseState":
        if not isinstance(data, Mapping):
            raise LeaseStoreCorruptError("lease payload must be a JSON object")
        required = (
            "leader_host_id",
            "fencing_token",
            "lease_epoch",
            "acquired_at_ms",
            "renewed_at_ms",
            "expires_at_ms",
            "lease_ttl_ms",
            "clock_skew_guard_ms",
            "safe_until_ms",
            "status",
        )
        missing = [k for k in required if k not in data]
        if missing:
            raise LeaseStoreCorruptError(f"lease payload missing required fields: {missing}")
        try:
            return cls(
                leader_host_id=data["leader_host_id"],
                fencing_token=data["fencing_token"],
                lease_epoch=data["lease_epoch"],
                acquired_at_ms=data["acquired_at_ms"],
                renewed_at_ms=data["renewed_at_ms"],
                expires_at_ms=data["expires_at_ms"],
                lease_ttl_ms=data["lease_ttl_ms"],
                clock_skew_guard_ms=data["clock_skew_guard_ms"],
                safe_until_ms=data["safe_until_ms"],
                status=data["status"],
                renewal_count=data.get("renewal_count", 0),
                previous_leader_host_id=data.get("previous_leader_host_id"),
                last_reason=str(data.get("last_reason", "LOADED")),
            )
        except (TypeError, ValueError) as exc:
            raise LeaseStoreCorruptError(f"invalid lease payload: {exc}") from exc


@dataclasses.dataclass(frozen=True)
class HostHealth:
    """Multi-region venue latency, clock-skew, packet-loss, and security-posture snapshot for one host."""

    host_id: str
    region: str
    role: str = "standby"
    venue_rtt_ms: Mapping[str, float] = dataclasses.field(default_factory=dict)
    packet_loss_pct: float = 0.0
    clock_skew_ms: float = 0.0
    security_posture_ok: bool = True
    reachable: bool = True
    process_healthy: bool = True
    heartbeat_age_ms: float = 0.0
    kill_switch_active: bool = False
    funded_key_isolated: bool = True
    ledger_hash_synced: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.host_id, str) or not self.host_id.strip():
            raise ValueError("host_id must be a non-empty string")
        if not isinstance(self.region, str) or not self.region.strip():
            raise ValueError("region must be a non-empty string")
        if self.role not in HOST_ROLES:
            raise ValueError(f"invalid role {self.role!r}; expected one of {HOST_ROLES}")
        if not isinstance(self.venue_rtt_ms, Mapping):
            raise TypeError("venue_rtt_ms must be a mapping of venue_name -> rtt_ms")
        # Normalize venue_rtt_ms into a fresh dict to prevent external caller mutation.
        normalized: Dict[str, Any] = {str(k).strip().lower(): v for k, v in self.venue_rtt_ms.items()}
        object.__setattr__(self, "host_id", self.host_id.strip())
        object.__setattr__(self, "region", self.region.strip())
        object.__setattr__(self, "venue_rtt_ms", normalized)

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(
            {
                "host_id": self.host_id,
                "region": self.region,
                "role": self.role,
                "venue_rtt_ms": dict(self.venue_rtt_ms),
                "packet_loss_pct": self.packet_loss_pct,
                "clock_skew_ms": self.clock_skew_ms,
                "security_posture_ok": bool(self.security_posture_ok),
                "reachable": bool(self.reachable),
                "process_healthy": bool(self.process_healthy),
                "heartbeat_age_ms": self.heartbeat_age_ms,
                "kill_switch_active": bool(self.kill_switch_active),
                "funded_key_isolated": bool(self.funded_key_isolated),
                "ledger_hash_synced": bool(self.ledger_hash_synced),
            }
        )


@dataclasses.dataclass(frozen=True)
class FailoverDecision:
    """Deterministic multi-region failover arbiter output (strictly advisory, zero live mutation)."""

    action: str
    current_leader_host_id: Optional[str]
    target_host_id: Optional[str]
    current_fencing_token: int
    next_min_fencing_token: int
    evaluated_at_ms: int
    evaluated_at_utc: str
    human_signoff_required: bool
    live_cutover_blocked_pending_signoff: bool
    rationale: str
    disqualified_hosts: Dict[str, Tuple[str, ...]]
    host_rankings: Tuple[Dict[str, Any], ...]
    required_signoff_steps: Tuple[str, ...] = ()
    mutated_live_state: bool = False
    advisory_only: bool = True

    def __post_init__(self) -> None:
        if self.action not in FAILOVER_ACTIONS:
            raise ValueError(f"invalid failover action: {self.action!r}")
        if not self.rationale or not self.rationale.strip():
            raise ValueError("rationale must be a non-empty plain-English string")
        if self.action == "HALT_NO_HEALTHY_HOST" and self.target_host_id is not None:
            raise ValueError("HALT_NO_HEALTHY_HOST must have target_host_id=None")
        if self.action in ("KEEP_PRIMARY", "FAILOVER_TO_STANDBY") and not self.target_host_id:
            raise ValueError(f"{self.action} requires a non-empty target_host_id")
        if self.mutated_live_state is not False:
            raise ValueError("FailoverDecision is strictly advisory; mutated_live_state must always be False")
        if self.advisory_only is not True:
            raise ValueError("FailoverDecision is strictly advisory; advisory_only must always be True")

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(
            {
                "action": self.action,
                "current_leader_host_id": self.current_leader_host_id,
                "target_host_id": self.target_host_id,
                "current_fencing_token": self.current_fencing_token,
                "next_min_fencing_token": self.next_min_fencing_token,
                "evaluated_at_ms": self.evaluated_at_ms,
                "evaluated_at_utc": self.evaluated_at_utc,
                "human_signoff_required": self.human_signoff_required,
                "live_cutover_blocked_pending_signoff": self.live_cutover_blocked_pending_signoff,
                "rationale": self.rationale,
                "disqualified_hosts": {k: list(v) for k, v in self.disqualified_hosts.items()},
                "host_rankings": [dict(r) for r in self.host_rankings],
                "required_signoff_steps": list(self.required_signoff_steps),
                "mutated_live_state": False,
                "advisory_only": True,
            }
        )


@dataclasses.dataclass(frozen=True)
class CanaryEvaluation:
    """Deterministic zero-downtime canary promotion / rollback evaluation (strictly advisory)."""

    decision: str
    candidate_digest: str
    baseline_digest: str
    security_audit_passed: bool
    rollback_reasons: Tuple[str, ...]
    hold_reasons: Tuple[str, ...]
    metric_deltas: Dict[str, Dict[str, Any]]
    rationale: str
    mutated_live_state: bool = False
    advisory_only: bool = True

    def __post_init__(self) -> None:
        if self.decision not in CANARY_DECISIONS:
            raise ValueError(f"invalid canary decision: {self.decision!r}")
        if not self.rationale or not self.rationale.strip():
            raise ValueError("rationale must be a non-empty plain-English string")
        if self.decision == "PROMOTE_CANARY" and (self.rollback_reasons or self.hold_reasons or not self.security_audit_passed):
            raise ValueError("PROMOTE_CANARY cannot coexist with rollback_reasons, hold_reasons, or failed security audit")
        if self.mutated_live_state is not False:
            raise ValueError("CanaryEvaluation is strictly advisory; mutated_live_state must always be False")
        if self.advisory_only is not True:
            raise ValueError("CanaryEvaluation is strictly advisory; advisory_only must always be True")

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(
            {
                "decision": self.decision,
                "candidate_digest": self.candidate_digest,
                "baseline_digest": self.baseline_digest,
                "security_audit_passed": self.security_audit_passed,
                "rollback_reasons": list(self.rollback_reasons),
                "hold_reasons": list(self.hold_reasons),
                "metric_deltas": dict(self.metric_deltas),
                "rationale": self.rationale,
                "mutated_live_state": False,
                "advisory_only": True,
            }
        )


# --------------------------------------------------------------------------- LeaderLeaseStore


class LeaderLeaseStore:
    """Deterministic monotonic fencing-token lease store preventing multi-host split-brain.

    Operates strictly in-memory when `state_path=None` (default). When a caller supplies
    `state_path`, persists every state transition atomically (temp file + flush + fsync +
    `os.replace`) with a SHA-256 integrity checksum and monotonic token non-regression guard.
    """

    def __init__(
        self,
        state_path: Optional[Union[str, Path]] = None,
        *,
        clock_skew_guard_ms: int = DEFAULT_CLOCK_SKEW_GUARD_MS,
        default_ttl_ms: int = DEFAULT_LEASE_TTL_MS,
    ) -> None:
        if not _is_valid_int(clock_skew_guard_ms) or clock_skew_guard_ms < 0:
            raise ValueError(f"clock_skew_guard_ms must be a non-negative integer (got {clock_skew_guard_ms!r})")
        if not _is_valid_int(default_ttl_ms) or default_ttl_ms <= clock_skew_guard_ms:
            raise ValueError(
                f"default_ttl_ms ({default_ttl_ms!r}) must be an integer strictly greater than "
                f"clock_skew_guard_ms ({clock_skew_guard_ms!r})"
            )

        self._lock = threading.RLock()
        self._state_path: Optional[Path] = Path(state_path) if state_path is not None else None
        self._clock_skew_guard_ms: int = clock_skew_guard_ms
        self._default_ttl_ms: int = default_ttl_ms
        self._last_seen_now_ms: int = 0
        self._state: LeaseState = LeaseState(
            leader_host_id=None,
            fencing_token=0,
            lease_epoch=0,
            acquired_at_ms=0,
            renewed_at_ms=0,
            expires_at_ms=0,
            lease_ttl_ms=default_ttl_ms,
            clock_skew_guard_ms=clock_skew_guard_ms,
            safe_until_ms=0,
            status="VACANT",
            renewal_count=0,
            previous_leader_host_id=None,
            last_reason="INITIALIZED",
        )

        if self._state_path is not None and self._state_path.exists():
            self._load_from_disk()

    @property
    def state_path(self) -> Optional[Path]:
        return self._state_path

    @property
    def clock_skew_guard_ms(self) -> int:
        return self._clock_skew_guard_ms

    @property
    def default_ttl_ms(self) -> int:
        return self._default_ttl_ms

    def current_lease(self) -> LeaseState:
        """Return the latest immutable `LeaseState` snapshot."""
        with self._lock:
            if self._state_path is not None and self._state_path.exists():
                self._sync_from_disk_if_newer()
            return self._state

    def snapshot(self) -> Dict[str, Any]:
        """Return a strictly JSON-safe snapshot of the lease store."""
        with self._lock:
            state = self.current_lease()
            return _sanitize_json(
                {
                    "schema_version": SCHEMA_VERSION,
                    "clock_skew_guard_ms": self._clock_skew_guard_ms,
                    "default_ttl_ms": self._default_ttl_ms,
                    "last_seen_now_ms": self._last_seen_now_ms,
                    "persistence_enabled": self._state_path is not None,
                    "lease": state.to_dict(),
                }
            )

    def _read_disk_record(self) -> Tuple[LeaseState, int]:
        assert self._state_path is not None
        try:
            raw_text = self._state_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise LeaseStoreCorruptError(f"failed to read lease store file: {exc}") from exc
        if not raw_text.strip():
            raise LeaseStoreCorruptError("lease store file is empty")
        try:
            envelope = json.loads(raw_text)
        except ValueError as exc:
            raise LeaseStoreCorruptError(f"lease store JSON is corrupt: {exc}") from exc
        if not isinstance(envelope, Mapping):
            raise LeaseStoreCorruptError("lease store envelope must be a JSON object")
        if envelope.get("schema_version") != SCHEMA_VERSION:
            raise LeaseStoreCorruptError(f"unsupported lease store schema_version: {envelope.get('schema_version')!r}")
        lease_raw = envelope.get("lease")
        checksum = envelope.get("checksum_sha256")
        last_seen = envelope.get("last_seen_now_ms", 0)
        if not isinstance(lease_raw, Mapping) or not isinstance(checksum, str):
            raise LeaseStoreCorruptError("lease store envelope missing 'lease' or 'checksum_sha256'")
        if not _is_valid_int(last_seen) or last_seen < 0:
            raise LeaseStoreCorruptError(f"invalid last_seen_now_ms on disk: {last_seen!r}")
        expected_checksum = _canonical_checksum(lease_raw)
        if checksum != expected_checksum:
            raise LeaseStoreCorruptError("lease store checksum_sha256 mismatch (file tampered or torn)")
        loaded_state = LeaseState.from_dict(lease_raw)
        return loaded_state, last_seen

    def _load_from_disk(self) -> None:
        loaded_state, last_seen = self._read_disk_record()
        if loaded_state.fencing_token < self._state.fencing_token or loaded_state.lease_epoch < self._state.lease_epoch:
            raise LeaseStoreCorruptError(
                f"disk lease regressed fencing_token/epoch ({loaded_state.fencing_token}/{loaded_state.lease_epoch} "
                f"< {self._state.fencing_token}/{self._state.lease_epoch})"
            )
        self._state = loaded_state
        self._last_seen_now_ms = max(self._last_seen_now_ms, last_seen, loaded_state.renewed_at_ms)

    def _sync_from_disk_if_newer(self) -> None:
        assert self._state_path is not None
        loaded_state, last_seen = self._read_disk_record()
        if loaded_state.fencing_token < self._state.fencing_token or loaded_state.lease_epoch < self._state.lease_epoch:
            raise LeaseStoreCorruptError(
                f"disk lease regressed fencing_token/epoch ({loaded_state.fencing_token}/{loaded_state.lease_epoch} "
                f"< {self._state.fencing_token}/{self._state.lease_epoch})"
            )
        disk_key = (
            loaded_state.fencing_token,
            loaded_state.lease_epoch,
            loaded_state.renewal_count,
            1 if loaded_state.status == "STEPPED_DOWN" else 0,
            loaded_state.renewed_at_ms,
        )
        mem_key = (
            self._state.fencing_token,
            self._state.lease_epoch,
            self._state.renewal_count,
            1 if self._state.status == "STEPPED_DOWN" else 0,
            self._state.renewed_at_ms,
        )
        if disk_key >= mem_key:
            self._state = loaded_state
            self._last_seen_now_ms = max(self._last_seen_now_ms, last_seen, loaded_state.renewed_at_ms)

    def _persist(self, state: LeaseState, last_seen_now_ms: int) -> None:
        if self._state_path is None:
            return
        lease_dict = state.to_dict()
        envelope = {
            "schema_version": SCHEMA_VERSION,
            "last_seen_now_ms": last_seen_now_ms,
            "lease": lease_dict,
            "checksum_sha256": _canonical_checksum(lease_dict),
        }
        _atomic_write_json(self._state_path, envelope)

    def acquire_or_renew(
        self,
        host_id: str,
        now_ms: int,
        ttl_ms: Optional[int] = None,
    ) -> Tuple[bool, LeaseState, str]:
        """Attempt to acquire or renew the exclusive leader lease for `host_id`.

        Returns `(acquired: bool, lease_state: LeaseState, reason: str)`.
        Guarantees:
          - Mutual exclusion: a peer CANNOT acquire while an active leader's TTL has not expired.
          - Same-leader renewal before `expires_at_ms` extends TTL while preserving `(fencing_token, lease_epoch)`.
          - Any fresh acquisition, takeover after expiry, or acquisition after `voluntary_step_down`
            strictly increments both `fencing_token` and `lease_epoch`.
          - Backward wall-clock jumps (`now_ms < last_seen_now_ms`) fail closed.
        """
        with self._lock:
            if self._state_path is not None and self._state_path.exists():
                self._sync_from_disk_if_newer()

            if not isinstance(host_id, str) or not host_id.strip():
                return False, self._state, "INVALID_HOST_ID"
            norm_host = host_id.strip()

            if not _is_valid_int(now_ms) or now_ms < 0:
                return False, self._state, "INVALID_NOW_MS"

            effective_ttl = self._default_ttl_ms if ttl_ms is None else ttl_ms
            if not _is_valid_int(effective_ttl) or effective_ttl <= self._clock_skew_guard_ms:
                return False, self._state, "INVALID_TTL_MS"

            if now_ms < self._last_seen_now_ms:
                return False, self._state, "CLOCK_REGRESSION_REFUSED"

            cur = self._state

            # Case 1: Active unexpired lease exists
            if cur.status == "ACTIVE" and cur.leader_host_id is not None and now_ms < cur.expires_at_ms:
                if norm_host != cur.leader_host_id:
                    # Strict mutual exclusion: another host holds an unexpired lease.
                    # Never advance _last_seen_now_ms on a rejected peer call (prevents fast-clock DoS).
                    return False, cur, "LEASE_HELD_BY_ACTIVE_LEADER"

                # Same active leader renewing before expiry: preserve fencing_token & lease_epoch.
                new_exp = now_ms + effective_ttl
                new_safe = new_exp - self._clock_skew_guard_ms
                renewed = LeaseState(
                    leader_host_id=norm_host,
                    fencing_token=cur.fencing_token,
                    lease_epoch=cur.lease_epoch,
                    acquired_at_ms=cur.acquired_at_ms,
                    renewed_at_ms=now_ms,
                    expires_at_ms=new_exp,
                    lease_ttl_ms=effective_ttl,
                    clock_skew_guard_ms=self._clock_skew_guard_ms,
                    safe_until_ms=new_safe,
                    status="ACTIVE",
                    renewal_count=cur.renewal_count + 1,
                    previous_leader_host_id=cur.previous_leader_host_id,
                    last_reason="LEASE_RENEWED",
                )
                self._persist(renewed, now_ms)
                self._state = renewed
                self._last_seen_now_ms = now_ms
                return True, renewed, "LEASE_RENEWED"

            # Case 2: Vacant, stepped down, or expired -> grant strictly higher fencing_token & lease_epoch.
            if cur.status == "VACANT" and cur.fencing_token == 0:
                reason = "LEASE_ACQUIRED"
                prev_leader = None
            elif cur.status == "STEPPED_DOWN":
                reason = "LEASE_ACQUIRED_AFTER_STEP_DOWN"
                prev_leader = cur.previous_leader_host_id
            else:
                reason = "LEASE_ACQUIRED_AFTER_EXPIRY"
                prev_leader = cur.leader_host_id

            next_token = cur.fencing_token + 1
            next_epoch = cur.lease_epoch + 1
            new_exp = now_ms + effective_ttl
            new_safe = new_exp - self._clock_skew_guard_ms
            granted = LeaseState(
                leader_host_id=norm_host,
                fencing_token=next_token,
                lease_epoch=next_epoch,
                acquired_at_ms=now_ms,
                renewed_at_ms=now_ms,
                expires_at_ms=new_exp,
                lease_ttl_ms=effective_ttl,
                clock_skew_guard_ms=self._clock_skew_guard_ms,
                safe_until_ms=new_safe,
                status="ACTIVE",
                renewal_count=0,
                previous_leader_host_id=prev_leader,
                last_reason=reason,
            )
            self._persist(granted, now_ms)
            self._state = granted
            self._last_seen_now_ms = now_ms
            return True, granted, reason

    def validate_fencing_token(self, host_id: str, fencing_token: int, now_ms: int) -> Tuple[bool, str]:
        """Validate whether `(host_id, fencing_token)` is currently cleared to execute at `now_ms`.

        Returns `(valid: bool, reason: str)`.
        Any `valid=False` result mandates immediate self-demotion (`REFUSE_EXECUTION`).
        """
        with self._lock:
            if self._state_path is not None and self._state_path.exists():
                self._sync_from_disk_if_newer()

            if not isinstance(host_id, str) or not host_id.strip():
                return False, "INVALID_VALIDATION_INPUT"
            norm_host = host_id.strip()

            if not _is_valid_int(fencing_token) or not _is_valid_int(now_ms) or now_ms < 0:
                return False, "INVALID_VALIDATION_INPUT"

            cur = self._state
            if cur.fencing_token == 0 and cur.status == "VACANT":
                return False, "NO_ACTIVE_LEASE"

            # Highest priority split-brain check: lagging or retired token MUST return FENCING_TOKEN_STALE.
            if fencing_token <= 0 or fencing_token < cur.fencing_token:
                return False, "FENCING_TOKEN_STALE"
            if cur.status == "STEPPED_DOWN" and fencing_token <= cur.fencing_token:
                return False, "FENCING_TOKEN_STALE"
            if fencing_token > cur.fencing_token:
                return False, "FENCING_TOKEN_FUTURE"

            if cur.status != "ACTIVE" or cur.leader_host_id is None:
                return False, "NO_ACTIVE_LEASE"

            if norm_host != cur.leader_host_id:
                return False, "FENCING_TOKEN_HOST_MISMATCH"

            if now_ms < cur.acquired_at_ms or now_ms < cur.renewed_at_ms:
                return False, "CLOCK_REGRESSION_DETECTED"

            if now_ms >= cur.expires_at_ms:
                return False, "LEASE_EXPIRED"

            if now_ms >= cur.safe_until_ms:
                return False, "CLOCK_SKEW_GUARD_EXCEEDED"

            return True, "LEASE_VALID"

    def voluntary_step_down(
        self,
        host_id: str,
        fencing_token: int,
        now_ms: Optional[int] = None,
    ) -> Tuple[bool, LeaseState, str]:
        """Voluntarily release leadership from the active leader so standby can take over immediately.

        Retires `fencing_token` immediately (`validate_fencing_token` returns `FENCING_TOKEN_STALE`)
        and ensures the next `acquire_or_renew` receives a strictly higher `fencing_token`.
        Rejects non-leader callers or mismatched/stale tokens (cannot evict another host).
        """
        with self._lock:
            if self._state_path is not None and self._state_path.exists():
                self._sync_from_disk_if_newer()

            if not isinstance(host_id, str) or not host_id.strip():
                return False, self._state, "INVALID_HOST_ID"
            norm_host = host_id.strip()

            if not _is_valid_int(fencing_token) or fencing_token <= 0:
                return False, self._state, "INVALID_FENCING_TOKEN"

            if now_ms is not None:
                if not _is_valid_int(now_ms) or now_ms < 0:
                    return False, self._state, "INVALID_NOW_MS"
                if now_ms < self._last_seen_now_ms:
                    return False, self._state, "CLOCK_REGRESSION_REFUSED"

            cur = self._state
            if cur.status != "ACTIVE" or cur.leader_host_id is None:
                return False, cur, "NO_ACTIVE_LEASE"

            if fencing_token < cur.fencing_token:
                return False, cur, "FENCING_TOKEN_STALE"

            if fencing_token > cur.fencing_token:
                return False, cur, "FENCING_TOKEN_FUTURE"

            if norm_host != cur.leader_host_id:
                return False, cur, "STEP_DOWN_REJECTED_NOT_LEADER"

            if now_ms is not None and now_ms >= cur.expires_at_ms:
                return False, cur, "LEASE_ALREADY_EXPIRED"

            effective_now = self._last_seen_now_ms if now_ms is None else max(self._last_seen_now_ms, now_ms)
            stepped_down = LeaseState(
                leader_host_id=None,
                fencing_token=cur.fencing_token,
                lease_epoch=cur.lease_epoch,
                acquired_at_ms=0,
                renewed_at_ms=0,
                expires_at_ms=0,
                lease_ttl_ms=cur.lease_ttl_ms,
                clock_skew_guard_ms=cur.clock_skew_guard_ms,
                safe_until_ms=0,
                status="STEPPED_DOWN",
                renewal_count=cur.renewal_count,
                previous_leader_host_id=norm_host,
                last_reason="VOLUNTARY_STEP_DOWN",
            )
            self._persist(stepped_down, effective_now)
            self._state = stepped_down
            self._last_seen_now_ms = effective_now
            return True, stepped_down, "VOLUNTARY_STEP_DOWN"


def execution_gate(
    store: LeaderLeaseStore,
    host_id: str,
    fencing_token: int,
    now_ms: int,
) -> Tuple[bool, str, str]:
    """Convenience gate mapping `validate_fencing_token` to `(allowed, action, reason)`.

    Returns `(True, "ALLOW_EXECUTION", "LEASE_VALID")` or `(False, "REFUSE_EXECUTION", reason)`.
    """
    valid, reason = store.validate_fencing_token(host_id=host_id, fencing_token=fencing_token, now_ms=now_ms)
    return (True, "ALLOW_EXECUTION", reason) if valid else (False, "REFUSE_EXECUTION", reason)


# --------------------------------------------------------------------------- Multi-region failover arbiter


def _score_host(
    host: HostHealth,
    *,
    max_clock_skew_ms: float,
    max_rtt_ms: float,
    max_packet_loss_pct: float,
    max_heartbeat_age_ms: float,
) -> Dict[str, Any]:
    """Compute fail-closed eligibility, weighted venue RTT, and composite 0..100 score for one host."""
    disqualifiers: List[str] = []

    if not isinstance(host.reachable, bool) or not host.reachable:
        disqualifiers.append("HOST_UNREACHABLE")
    if not isinstance(host.process_healthy, bool) or not host.process_healthy:
        disqualifiers.append("PROCESS_UNHEALTHY")
    if not isinstance(host.kill_switch_active, bool) or host.kill_switch_active:
        disqualifiers.append("KILL_SWITCH_ACTIVE")
    if not isinstance(host.security_posture_ok, bool) or not host.security_posture_ok:
        disqualifiers.append("SECURITY_POSTURE_FAILED")

    # Heartbeat age
    heartbeat_ok = _is_finite_number(host.heartbeat_age_ms) and float(host.heartbeat_age_ms) >= 0.0
    heartbeat_val = float(host.heartbeat_age_ms) if heartbeat_ok else None
    if not heartbeat_ok:
        disqualifiers.append("CORRUPT_HEARTBEAT_AGE")
    elif heartbeat_val > max_heartbeat_age_ms:
        disqualifiers.append(f"HEARTBEAT_STALE:{heartbeat_val:.1f}ms>{max_heartbeat_age_ms:.1f}ms")

    # Clock skew
    skew_ok = _is_finite_number(host.clock_skew_ms)
    abs_skew = abs(float(host.clock_skew_ms)) if skew_ok else None
    if not skew_ok:
        disqualifiers.append("CORRUPT_CLOCK_SKEW")
    elif abs_skew > max_clock_skew_ms:
        disqualifiers.append(f"CLOCK_SKEW_EXCEEDED:{abs_skew:.1f}ms>{max_clock_skew_ms:.1f}ms")

    # Packet loss
    loss_ok = _is_finite_number(host.packet_loss_pct) and 0.0 <= float(host.packet_loss_pct) <= 100.0
    loss_val = float(host.packet_loss_pct) if loss_ok else None
    if not loss_ok:
        disqualifiers.append("CORRUPT_PACKET_LOSS")
    elif loss_val > max_packet_loss_pct:
        disqualifiers.append(f"PACKET_LOSS_EXCEEDED:{loss_val:.3f}%>{max_packet_loss_pct:.3f}%")

    # Venue RTT matrix
    weighted_rtt_ms: Optional[float] = None
    hl_rtt_ms: Optional[float] = None
    if not host.venue_rtt_ms:
        disqualifiers.append("VENUE_RTT_MISSING")
    else:
        total_w = 0.0
        weighted_sum = 0.0
        corrupt_venues: List[str] = []
        for venue, raw_rtt in sorted(host.venue_rtt_ms.items()):
            if not _is_finite_number(raw_rtt) or float(raw_rtt) < 0.0:
                corrupt_venues.append(venue)
                continue
            rtt_f = float(raw_rtt)
            if venue == "hyperliquid":
                hl_rtt_ms = rtt_f
            weight = VENUE_RTT_WEIGHTS.get(venue, _UNKNOWN_VENUE_WEIGHT)
            weighted_sum += weight * rtt_f
            total_w += weight

        if corrupt_venues:
            disqualifiers.append(f"CORRUPT_VENUE_RTT:{','.join(corrupt_venues)}")
        elif total_w <= 0.0:
            disqualifiers.append("VENUE_RTT_MISSING")
        else:
            weighted_rtt_ms = weighted_sum / total_w
            if hl_rtt_ms is not None and hl_rtt_ms > max_rtt_ms:
                disqualifiers.append(f"HYPERLIQUID_RTT_EXCEEDED:{hl_rtt_ms:.1f}ms>{max_rtt_ms:.1f}ms")
            if weighted_rtt_ms > max_rtt_ms:
                disqualifiers.append(f"WEIGHTED_RTT_EXCEEDED:{weighted_rtt_ms:.1f}ms>{max_rtt_ms:.1f}ms")

    eligible = len(disqualifiers) == 0
    if eligible:
        assert weighted_rtt_ms is not None and loss_val is not None and abs_skew is not None and heartbeat_val is not None
        s_rtt = 100.0 * max(0.0, 1.0 - (weighted_rtt_ms / max_rtt_ms))
        s_loss = 100.0 * max(0.0, 1.0 - (loss_val / max_packet_loss_pct)) if max_packet_loss_pct > 0.0 else (100.0 if loss_val == 0.0 else 0.0)
        s_clock = 100.0 * max(0.0, 1.0 - (abs_skew / max_clock_skew_ms))
        s_hb = 100.0 * max(0.0, 1.0 - (heartbeat_val / max_heartbeat_age_ms)) if max_heartbeat_age_ms > 0.0 else 100.0
        s_ops = (
            0.50 * s_hb
            + 30.0 * (1.0 if host.ledger_hash_synced else 0.0)
            + 20.0 * (1.0 if host.role != "operator" else 0.0)
        )
        score = round(
            SCORE_WEIGHTS["rtt"] * s_rtt
            + SCORE_WEIGHTS["packet_loss"] * s_loss
            + SCORE_WEIGHTS["clock_skew"] * s_clock
            + SCORE_WEIGHTS["ops"] * s_ops,
            4,
        )
    else:
        score = 0.0

    return {
        "host_id": host.host_id,
        "region": host.region,
        "role": host.role,
        "eligible": eligible,
        "score": score,
        "weighted_rtt_ms": round(weighted_rtt_ms, 3) if weighted_rtt_ms is not None else None,
        "hyperliquid_rtt_ms": round(hl_rtt_ms, 3) if hl_rtt_ms is not None else None,
        "packet_loss_pct": round(loss_val, 4) if loss_val is not None else None,
        "clock_skew_ms": round(abs_skew, 3) if abs_skew is not None else None,
        "heartbeat_age_ms": round(heartbeat_val, 3) if heartbeat_val is not None else None,
        "security_posture_ok": bool(host.security_posture_ok),
        "ledger_hash_synced": bool(host.ledger_hash_synced),
        "funded_key_isolated": bool(host.funded_key_isolated),
        "disqualifiers": disqualifiers,
    }


def _ranking_sort_key(entry: Mapping[str, Any]) -> Tuple[int, float, float, float, str]:
    eligible_flag = 0 if entry["eligible"] else 1
    score = float(entry["score"])
    rtt = float(entry["weighted_rtt_ms"]) if entry["weighted_rtt_ms"] is not None else 1e12
    skew = float(entry["clock_skew_ms"]) if entry["clock_skew_ms"] is not None else 1e12
    return (eligible_flag, -score, rtt, skew, str(entry["host_id"]))


def evaluate_failover(
    hosts: Sequence[HostHealth],
    current_lease: Optional[LeaseState],
    now_ms: int,
    max_clock_skew_ms: float = DEFAULT_MAX_CLOCK_SKEW_MS,
    max_rtt_ms: float = DEFAULT_MAX_RTT_MS,
    require_human_for_live_cutover: bool = True,
    *,
    max_packet_loss_pct: float = DEFAULT_MAX_PACKET_LOSS_PCT,
    max_heartbeat_age_ms: float = DEFAULT_MAX_HEARTBEAT_AGE_MS,
) -> FailoverDecision:
    """Deterministic multi-region failover arbiter across Tokyo/Singapore/PC candidates.

    Never mutates live state, never kills processes, never moves keys.
    Returns `FailoverDecision` with action in `("KEEP_PRIMARY", "FAILOVER_TO_STANDBY", "HALT_NO_HEALTHY_HOST")`.
    """
    if not _is_valid_int(now_ms) or now_ms < 0:
        raise ValueError(f"now_ms must be a non-negative integer (got {now_ms!r})")
    for label, bound in (
        ("max_clock_skew_ms", max_clock_skew_ms),
        ("max_rtt_ms", max_rtt_ms),
        ("max_heartbeat_age_ms", max_heartbeat_age_ms),
    ):
        if not _is_finite_number(bound) or float(bound) <= 0.0:
            raise ValueError(f"{label} must be a positive finite number (got {bound!r})")
    if not _is_finite_number(max_packet_loss_pct) or float(max_packet_loss_pct) < 0.0 or float(max_packet_loss_pct) > 100.0:
        raise ValueError(f"max_packet_loss_pct must be in [0, 100] (got {max_packet_loss_pct!r})")

    seen_ids: set[str] = set()
    scored_entries: List[Dict[str, Any]] = []
    by_host_id: Dict[str, Dict[str, Any]] = {}

    for host in hosts:
        if not isinstance(host, HostHealth):
            raise TypeError(f"hosts entries must be HostHealth instances (got {type(host).__name__})")
        if host.host_id in seen_ids:
            raise ValueError(f"duplicate host_id in failover evaluation: {host.host_id!r}")
        seen_ids.add(host.host_id)
        entry = _score_host(
            host,
            max_clock_skew_ms=float(max_clock_skew_ms),
            max_rtt_ms=float(max_rtt_ms),
            max_packet_loss_pct=float(max_packet_loss_pct),
            max_heartbeat_age_ms=float(max_heartbeat_age_ms),
        )
        scored_entries.append(entry)
        by_host_id[host.host_id] = entry

    scored_entries.sort(key=_ranking_sort_key)
    eligible_entries = [e for e in scored_entries if e["eligible"]]
    disqualified_hosts: Dict[str, Tuple[str, ...]] = {
        str(e["host_id"]): tuple(e["disqualifiers"]) for e in scored_entries if not e["eligible"]
    }

    current_leader_id = current_lease.leader_host_id if current_lease is not None else None
    current_token = current_lease.fencing_token if current_lease is not None else 0
    next_min_token = current_token + 1
    lease_active = current_lease.is_active_at(now_ms) if current_lease is not None else False
    lease_safe = current_lease.is_safe_to_execute_at(now_ms) if current_lease is not None else False
    eval_utc = _utc_iso_from_ms(now_ms)

    # Case 1: No healthy host exists -> HALT_NO_HEALTHY_HOST (fail closed)
    if not eligible_entries:
        if not scored_entries:
            rationale = (
                "Halt required: no candidate hosts were provided to the multi-region failover arbiter. "
                "Human operator intervention is mandatory before any trading resumes."
            )
        else:
            reasons_summary = "; ".join(
                f"{hid} ({', '.join(reasons)})" for hid, reasons in sorted(disqualified_hosts.items())
            )
            rationale = (
                f"Halt required: all {len(scored_entries)} candidate host(s) failed health or security SLAs "
                f"[{reasons_summary}]. Automated failover refused; operator intervention and off-machine safety check required."
            )
        return FailoverDecision(
            action="HALT_NO_HEALTHY_HOST",
            current_leader_host_id=current_leader_id,
            target_host_id=None,
            current_fencing_token=current_token,
            next_min_fencing_token=next_min_token,
            evaluated_at_ms=now_ms,
            evaluated_at_utc=eval_utc,
            human_signoff_required=True,
            live_cutover_blocked_pending_signoff=True,
            rationale=rationale,
            disqualified_hosts=disqualified_hosts,
            host_rankings=tuple(_sanitize_json(e) for e in scored_entries),
            required_signoff_steps=(
                "Confirm active trading loops are halted or flattened (check state/mainnet/HALT and alive.json).",
                "Restore NTP clock sync, venue connectivity, and security audit PASS on at least one VPS host.",
                "Run python -m apex.ops_go_live --json and verify zero blockers before operator re-arm.",
            ),
            mutated_live_state=False,
            advisory_only=True,
        )

    # Case 2: Current leader holds an active safe lease AND remains eligible -> KEEP_PRIMARY (anti-flap)
    if current_leader_id is not None and current_leader_id in by_host_id:
        leader_entry = by_host_id[current_leader_id]
        if leader_entry["eligible"] and lease_safe:
            rem_ms = current_lease.remaining_ttl_ms(now_ms) if current_lease is not None else 0
            rationale = (
                f"Keep active primary {current_leader_id} (region {leader_entry['region']}, score {leader_entry['score']:.2f}/100, "
                f"weighted RTT {leader_entry['weighted_rtt_ms']:.1f}ms, clock skew {leader_entry['clock_skew_ms']:.1f}ms, "
                f"security posture PASS). Active lease fencing_token={current_token} has {rem_ms}ms TTL remaining; "
                f"no failover required."
            )
            return FailoverDecision(
                action="KEEP_PRIMARY",
                current_leader_host_id=current_leader_id,
                target_host_id=current_leader_id,
                current_fencing_token=current_token,
                next_min_fencing_token=current_token,
                evaluated_at_ms=now_ms,
                evaluated_at_utc=eval_utc,
                human_signoff_required=False,
                live_cutover_blocked_pending_signoff=False,
                rationale=rationale,
                disqualified_hosts=disqualified_hosts,
                host_rankings=tuple(_sanitize_json(e) for e in scored_entries),
                required_signoff_steps=(),
                mutated_live_state=False,
                advisory_only=True,
            )

    best = eligible_entries[0]
    best_id = str(best["host_id"])

    # Case 3: Top-ranked eligible host is already the current/designated primary host -> KEEP_PRIMARY
    if (current_leader_id is not None and best_id == current_leader_id) or (
        current_leader_id is None and best["role"] == "primary"
    ):
        lease_note = (
            f"Current lease on {best_id} is expired or inside clock-skew guard; re-acquire lease "
            f"with fencing_token>={next_min_token} before submitting orders."
            if current_leader_id == best_id
            else f"No active lease is currently held; {best_id} may acquire initial leadership with fencing_token>={next_min_token}."
        )
        rationale = (
            f"Keep designated primary {best_id} (region {best['region']}, score {best['score']:.2f}/100, "
            f"weighted RTT {best['weighted_rtt_ms']:.1f}ms, clock skew {best['clock_skew_ms']:.1f}ms). {lease_note}"
        )
        return FailoverDecision(
            action="KEEP_PRIMARY",
            current_leader_host_id=current_leader_id,
            target_host_id=best_id,
            current_fencing_token=current_token,
            next_min_fencing_token=next_min_token,
            evaluated_at_ms=now_ms,
            evaluated_at_utc=eval_utc,
            human_signoff_required=False,
            live_cutover_blocked_pending_signoff=False,
            rationale=rationale,
            disqualified_hosts=disqualified_hosts,
            host_rankings=tuple(_sanitize_json(e) for e in scored_entries),
            required_signoff_steps=(),
            mutated_live_state=False,
            advisory_only=True,
        )

    # Case 4: Failover to highest-ranked healthy standby/operator host -> FAILOVER_TO_STANDBY
    if current_leader_id is not None and current_leader_id in disqualified_hosts:
        primary_cause = f"current leader {current_leader_id} failed checks ({', '.join(disqualified_hosts[current_leader_id])})"
    elif current_leader_id is not None and current_leader_id not in by_host_id:
        primary_cause = f"current leader {current_leader_id} is missing from health telemetry"
    elif current_leader_id is not None and not lease_safe:
        primary_cause = f"current leader {current_leader_id} lease expired or breached clock-skew guard"
    else:
        failed_primaries = [
            f"{e['host_id']} ({', '.join(e['disqualifiers'])})"
            for e in scored_entries
            if e["role"] == "primary" and not e["eligible"]
        ]
        if failed_primaries:
            primary_cause = f"primary host unavailable ({'; '.join(failed_primaries)})"
        else:
            primary_cause = "no active healthy primary leader present"

    human_guard = bool(require_human_for_live_cutover)
    signoff_steps: List[str] = []
    if current_lease is not None and lease_active and current_leader_id is not None:
        rem_ms = current_lease.remaining_ttl_ms(now_ms)
        signoff_steps.append(
            f"Wait for old primary {current_leader_id} to call voluntary_step_down or for lease TTL expiry "
            f"({rem_ms}ms remaining until expires_at_ms={current_lease.expires_at_ms}) so fencing_token advances to >={next_min_token}."
        )
    else:
        signoff_steps.append(
            f"Confirm old primary has self-demoted and cannot submit orders (stale tokens <={current_token} rejected via FENCING_TOKEN_STALE)."
        )

    if not best["ledger_hash_synced"]:
        signoff_steps.append(
            f"Synchronize state/ledger to {best_id} and verify python -m apex.fund.ledger_verify newest SHA-256 hash matches primary (Audit F1)."
        )
    else:
        signoff_steps.append(
            f"Re-verify python -m apex.fund.ledger_verify hash parity on {best_id} before enabling APEX_TICK_MESSAGES=1."
        )

    if human_guard:
        signoff_steps.append(
            f"Explicit human owner sign-off required before funded live cutover: revoke old primary API wallet if unreachable, "
            f"run python -m apex.ops_go_live --json and python -m apex.live.mainnet --check on {best_id}, "
            f"and type promotion confirmation for {best_id} (min fencing_token={next_min_token})."
        )
        signoff_clause = (
            "Live funded host cutover is BLOCKED pending explicit human owner sign-off "
            "(require_human_for_live_cutover=True; automated software never arms mainnet or migrates keys)."
        )
    else:
        signoff_clause = (
            "Human live-cutover guard is disabled for this non-funded/drill evaluation; "
            "caller still enforces fencing-token acquisition (mutated_live_state=False)."
        )

    rationale = (
        f"Failover to {best_id} (region {best['region']}, role {best['role']}, score {best['score']:.2f}/100, "
        f"weighted RTT {best['weighted_rtt_ms']:.1f}ms, clock skew {best['clock_skew_ms']:.1f}ms, security posture PASS) "
        f"because {primary_cause}. {signoff_clause}"
    )

    return FailoverDecision(
        action="FAILOVER_TO_STANDBY",
        current_leader_host_id=current_leader_id,
        target_host_id=best_id,
        current_fencing_token=current_token,
        next_min_fencing_token=next_min_token,
        evaluated_at_ms=now_ms,
        evaluated_at_utc=eval_utc,
        human_signoff_required=human_guard,
        live_cutover_blocked_pending_signoff=human_guard,
        rationale=rationale,
        disqualified_hosts=disqualified_hosts,
        host_rankings=tuple(_sanitize_json(e) for e in scored_entries),
        required_signoff_steps=tuple(signoff_steps),
        mutated_live_state=False,
        advisory_only=True,
    )


# --------------------------------------------------------------------------- Zero-downtime canary release gate


def _merge_canary_thresholds(overrides: Optional[Mapping[str, Any]]) -> Dict[str, float]:
    merged = dict(DEFAULT_CANARY_THRESHOLDS)
    if not overrides:
        return merged
    for key, val in overrides.items():
        if key not in merged:
            raise ValueError(f"unknown canary threshold key: {key!r}")
        if not _is_finite_number(val) or float(val) < 0.0:
            raise ValueError(f"canary threshold {key!r} must be a finite non-negative number (got {val!r})")
        merged[key] = float(val)
    return merged


def _extract_metric(
    metrics: Mapping[str, Any],
    keys: Sequence[str],
) -> Tuple[Optional[str], Optional[float], Optional[str]]:
    """Return `(matched_key, finite_float_or_none, corrupt_error_or_none)` from first present key."""
    for key in keys:
        if key not in metrics or metrics[key] is None:
            continue
        raw = metrics[key]
        if isinstance(raw, bool):
            return key, None, f"boolean value {raw!r} provided for numeric metric {key}"
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return key, None, f"non-numeric value provided for metric {key}"
        if not math.isfinite(val):
            return key, None, f"non-finite value ({raw!r}) provided for metric {key}"
        return key, val, None
    return None, None, None


def evaluate_canary_release(
    baseline_metrics: Mapping[str, Any],
    canary_metrics: Mapping[str, Any],
    security_audit_passed: bool = True,
    *,
    thresholds: Optional[Mapping[str, Any]] = None,
    candidate_digest: Optional[str] = None,
    baseline_digest: Optional[str] = None,
) -> CanaryEvaluation:
    """Deterministic zero-downtime canary promotion / auto-rollback gate.

    Evaluates candidate deployment metrics against baseline across:
      - Security audit pass/fail (hard rollback gate)
      - Observation maturity (`sample_count`, `observation_minutes` when supplied)
      - Error rate (`error_rate`)
      - p99 latency (`p99_latency_ms`)
      - Execution slippage (`slippage_bps`)
      - Reconciliation drift (`reconciliation_drift_usd`, `reconciliation_drift_bps`, `foreign_fills_detected`)

    Returns `CanaryEvaluation` with decision in `("PROMOTE_CANARY", "HOLD_OBSERVE", "AUTO_ROLLBACK_REQUIRED")`.
    Rollback triggers ALWAYS dominate `HOLD_OBSERVE`. Corrupt/NaN/Inf telemetry fails closed to rollback.
    """
    if not isinstance(baseline_metrics, Mapping):
        raise TypeError("baseline_metrics must be a mapping")
    if not isinstance(canary_metrics, Mapping):
        raise TypeError("canary_metrics must be a mapping")

    cfg = _merge_canary_thresholds(thresholds)
    rollback_reasons: List[str] = []
    hold_reasons: List[str] = []
    metric_deltas: Dict[str, Dict[str, Any]] = {}

    cand_dig = str(candidate_digest or canary_metrics.get("digest") or canary_metrics.get("candidate_digest") or "unspecified")
    base_dig = str(baseline_digest or baseline_metrics.get("digest") or baseline_metrics.get("baseline_digest") or "unspecified")

    # 1. Security audit gate (fail-closed)
    embedded_sec = canary_metrics.get("security_audit_passed", True)
    sec_ok = (security_audit_passed is True) and (embedded_sec is True)
    if not sec_ok:
        rollback_reasons.append("security_audit_failed")

    # 2. Optional observation maturity gates
    sc_key, sc_val, sc_err = _extract_metric(
        canary_metrics, ("sample_count", "orders_count", "requests_count", "cycles_observed", "trades_count")
    )
    if sc_err:
        rollback_reasons.append(f"corrupt_{sc_key or 'sample_count'}:{sc_err}")
    elif sc_val is not None:
        if sc_val < 0.0:
            rollback_reasons.append(f"corrupt_sample_count:negative({sc_val})")
        elif sc_val < cfg["min_sample_count"]:
            hold_reasons.append(f"insufficient_samples:{int(sc_val)}<{int(cfg['min_sample_count'])}")
        metric_deltas["sample_count"] = {
            "baseline": None,
            "canary": int(sc_val),
            "delta": None,
            "status": "PASS" if sc_val >= cfg["min_sample_count"] else "HOLD",
        }

    obs_key, obs_val, obs_err = _extract_metric(canary_metrics, ("observation_minutes", "duration_minutes"))
    if obs_err:
        rollback_reasons.append(f"corrupt_{obs_key or 'observation_minutes'}:{obs_err}")
    elif obs_val is not None:
        if obs_val < 0.0:
            rollback_reasons.append(f"corrupt_observation_minutes:negative({obs_val})")
        elif obs_val < cfg["min_observation_minutes"]:
            hold_reasons.append(f"observation_window_immature:{obs_val:.1f}m<{cfg['min_observation_minutes']:.1f}m")
        metric_deltas["observation_minutes"] = {
            "baseline": None,
            "canary": round(obs_val, 3),
            "delta": None,
            "status": "PASS" if obs_val >= cfg["min_observation_minutes"] else "HOLD",
        }

    # 3. Error rate (required core metric)
    _, base_err_rate, base_err_corrupt = _extract_metric(baseline_metrics, ("error_rate",))
    _, cand_err_rate, cand_err_corrupt = _extract_metric(canary_metrics, ("error_rate",))
    if base_err_corrupt or cand_err_corrupt:
        rollback_reasons.append(f"corrupt_error_rate:{cand_err_corrupt or base_err_corrupt}")
        metric_deltas["error_rate"] = {"baseline": base_err_rate, "canary": cand_err_rate, "delta": None, "status": "ROLLBACK"}
    elif cand_err_rate is None:
        hold_reasons.append("missing_required_metric:error_rate")
        metric_deltas["error_rate"] = {"baseline": base_err_rate, "canary": None, "delta": None, "status": "HOLD"}
    elif cand_err_rate < 0.0 or cand_err_rate > 1.0 or (base_err_rate is not None and (base_err_rate < 0.0 or base_err_rate > 1.0)):
        rollback_reasons.append(f"corrupt_error_rate:out_of_range(canary={cand_err_rate},baseline={base_err_rate})")
        metric_deltas["error_rate"] = {"baseline": base_err_rate, "canary": cand_err_rate, "delta": None, "status": "ROLLBACK"}
    else:
        base_er = 0.0 if base_err_rate is None else base_err_rate
        delta_er = cand_err_rate - base_er
        er_status = "PASS"
        if (
            cand_err_rate >= cfg["max_error_rate_rollback"]
            or delta_er >= cfg["max_error_rate_delta_rollback"]
            or (base_er > 0.0 and cand_err_rate >= base_er * cfg["error_rate_mult_rollback"] and cand_err_rate >= cfg["error_rate_mult_floor"])
        ):
            er_status = "ROLLBACK"
            rollback_reasons.append(f"error_rate_spike:canary={cand_err_rate:.4f},baseline={base_er:.4f},delta={delta_er:+.4f}")
        elif cand_err_rate >= cfg["max_error_rate_hold"] or delta_er >= cfg["max_error_rate_delta_hold"]:
            er_status = "HOLD"
            hold_reasons.append(f"error_rate_elevated:canary={cand_err_rate:.4f},baseline={base_er:.4f},delta={delta_er:+.4f}")
        metric_deltas["error_rate"] = {
            "baseline": round(base_er, 6),
            "canary": round(cand_err_rate, 6),
            "delta": round(delta_er, 6),
            "status": er_status,
        }

    # 4. p99 latency ms (required core metric)
    _, base_p99, base_p99_corrupt = _extract_metric(baseline_metrics, ("p99_latency_ms", "latency_p99_ms"))
    _, cand_p99, cand_p99_corrupt = _extract_metric(canary_metrics, ("p99_latency_ms", "latency_p99_ms"))
    if base_p99_corrupt or cand_p99_corrupt:
        rollback_reasons.append(f"corrupt_p99_latency_ms:{cand_p99_corrupt or base_p99_corrupt}")
        metric_deltas["p99_latency_ms"] = {"baseline": base_p99, "canary": cand_p99, "delta": None, "status": "ROLLBACK"}
    elif cand_p99 is None:
        hold_reasons.append("missing_required_metric:p99_latency_ms")
        metric_deltas["p99_latency_ms"] = {"baseline": base_p99, "canary": None, "delta": None, "status": "HOLD"}
    elif cand_p99 < 0.0 or (base_p99 is not None and base_p99 < 0.0):
        rollback_reasons.append(f"corrupt_p99_latency_ms:negative(canary={cand_p99},baseline={base_p99})")
        metric_deltas["p99_latency_ms"] = {"baseline": base_p99, "canary": cand_p99, "delta": None, "status": "ROLLBACK"}
    else:
        delta_p99 = (cand_p99 - base_p99) if base_p99 is not None else 0.0
        ratio_p99 = (cand_p99 / base_p99) if (base_p99 is not None and base_p99 > 0.0) else 1.0
        p99_status = "PASS"
        if (
            cand_p99 >= cfg["max_p99_latency_ms_rollback"]
            or delta_p99 >= cfg["max_p99_delta_ms_rollback"]
            or ratio_p99 >= cfg["p99_latency_mult_rollback"]
        ):
            p99_status = "ROLLBACK"
            rollback_reasons.append(f"p99_latency_spike:canary={cand_p99:.2f}ms,baseline={base_p99},delta={delta_p99:+.2f}ms")
        elif (
            cand_p99 >= cfg["max_p99_latency_ms_hold"]
            or delta_p99 >= cfg["max_p99_delta_ms_hold"]
            or ratio_p99 >= cfg["p99_latency_mult_hold"]
        ):
            p99_status = "HOLD"
            hold_reasons.append(f"p99_latency_elevated:canary={cand_p99:.2f}ms,baseline={base_p99},delta={delta_p99:+.2f}ms")
        metric_deltas["p99_latency_ms"] = {
            "baseline": round(base_p99, 3) if base_p99 is not None else None,
            "canary": round(cand_p99, 3),
            "delta": round(delta_p99, 3) if base_p99 is not None else None,
            "status": p99_status,
        }

    # 5. Execution slippage bps (required core metric)
    _, base_slip, base_slip_corrupt = _extract_metric(baseline_metrics, ("slippage_bps", "live_slippage_bps", "realized_slippage_bps"))
    _, cand_slip, cand_slip_corrupt = _extract_metric(canary_metrics, ("slippage_bps", "live_slippage_bps", "realized_slippage_bps"))
    if base_slip_corrupt or cand_slip_corrupt:
        rollback_reasons.append(f"corrupt_slippage_bps:{cand_slip_corrupt or base_slip_corrupt}")
        metric_deltas["slippage_bps"] = {"baseline": base_slip, "canary": cand_slip, "delta": None, "status": "ROLLBACK"}
    elif cand_slip is None:
        hold_reasons.append("missing_required_metric:slippage_bps")
        metric_deltas["slippage_bps"] = {"baseline": base_slip, "canary": None, "delta": None, "status": "HOLD"}
    else:
        delta_slip = (cand_slip - base_slip) if base_slip is not None else 0.0
        slip_status = "PASS"
        if cand_slip >= cfg["max_slippage_bps_rollback"] or delta_slip >= cfg["max_slippage_delta_bps_rollback"]:
            slip_status = "ROLLBACK"
            rollback_reasons.append(f"slippage_blowout:canary={cand_slip:.2f}bps,baseline={base_slip},delta={delta_slip:+.2f}bps")
        elif cand_slip >= cfg["max_slippage_bps_hold"] or delta_slip >= cfg["max_slippage_delta_bps_hold"]:
            slip_status = "HOLD"
            hold_reasons.append(f"slippage_elevated:canary={cand_slip:.2f}bps,baseline={base_slip},delta={delta_slip:+.2f}bps")
        metric_deltas["slippage_bps"] = {
            "baseline": round(base_slip, 4) if base_slip is not None else None,
            "canary": round(cand_slip, 4),
            "delta": round(delta_slip, 4) if base_slip is not None else None,
            "status": slip_status,
        }

    # 6. Reconciliation drift (USD and/or bps) + foreign fills
    _, base_d_usd, base_d_usd_corrupt = _extract_metric(baseline_metrics, ("reconciliation_drift_usd", "recon_drift_usd"))
    _, cand_d_usd, cand_d_usd_corrupt = _extract_metric(canary_metrics, ("reconciliation_drift_usd", "recon_drift_usd"))
    if base_d_usd_corrupt or cand_d_usd_corrupt:
        rollback_reasons.append(f"corrupt_reconciliation_drift_usd:{cand_d_usd_corrupt or base_d_usd_corrupt}")
        metric_deltas["reconciliation_drift_usd"] = {"baseline": base_d_usd, "canary": cand_d_usd, "delta": None, "status": "ROLLBACK"}
    elif cand_d_usd is not None:
        abs_cand_usd = abs(cand_d_usd)
        abs_base_usd = abs(base_d_usd) if base_d_usd is not None else 0.0
        delta_usd = abs_cand_usd - abs_base_usd
        usd_status = "PASS"
        if abs_cand_usd >= cfg["max_reconciliation_drift_usd_rollback"] or delta_usd >= cfg["max_reconciliation_drift_usd_delta_rollback"]:
            usd_status = "ROLLBACK"
            rollback_reasons.append(
                f"reconciliation_drift_usd_breach:canary=${abs_cand_usd:.2f},baseline=${abs_base_usd:.2f},delta={delta_usd:+.2f}"
            )
        elif abs_cand_usd >= cfg["max_reconciliation_drift_usd_hold"]:
            usd_status = "HOLD"
            hold_reasons.append(f"reconciliation_drift_usd_elevated:canary=${abs_cand_usd:.2f}")
        metric_deltas["reconciliation_drift_usd"] = {
            "baseline": round(abs_base_usd, 4),
            "canary": round(abs_cand_usd, 4),
            "delta": round(delta_usd, 4),
            "status": usd_status,
        }

    _, base_d_bps, base_d_bps_corrupt = _extract_metric(baseline_metrics, ("reconciliation_drift_bps", "recon_drift_bps"))
    _, cand_d_bps, cand_d_bps_corrupt = _extract_metric(canary_metrics, ("reconciliation_drift_bps", "recon_drift_bps"))
    if base_d_bps_corrupt or cand_d_bps_corrupt:
        rollback_reasons.append(f"corrupt_reconciliation_drift_bps:{cand_d_bps_corrupt or base_d_bps_corrupt}")
        metric_deltas["reconciliation_drift_bps"] = {"baseline": base_d_bps, "canary": cand_d_bps, "delta": None, "status": "ROLLBACK"}
    elif cand_d_bps is not None:
        abs_cand_bps = abs(cand_d_bps)
        abs_base_bps = abs(base_d_bps) if base_d_bps is not None else 0.0
        delta_bps = abs_cand_bps - abs_base_bps
        bps_status = "PASS"
        if abs_cand_bps >= cfg["max_reconciliation_drift_bps_rollback"] or delta_bps >= cfg["max_reconciliation_drift_bps_delta_rollback"]:
            bps_status = "ROLLBACK"
            rollback_reasons.append(
                f"reconciliation_drift_bps_breach:canary={abs_cand_bps:.2f}bps,baseline={abs_base_bps:.2f}bps,delta={delta_bps:+.2f}bps"
            )
        elif abs_cand_bps >= cfg["max_reconciliation_drift_bps_hold"]:
            bps_status = "HOLD"
            hold_reasons.append(f"reconciliation_drift_bps_elevated:canary={abs_cand_bps:.2f}bps")
        metric_deltas["reconciliation_drift_bps"] = {
            "baseline": round(abs_base_bps, 4),
            "canary": round(abs_cand_bps, 4),
            "delta": round(delta_bps, 4),
            "status": bps_status,
        }

    _, ff_val, ff_corrupt = _extract_metric(canary_metrics, ("foreign_fills_detected",))
    if ff_corrupt:
        rollback_reasons.append(f"corrupt_foreign_fills_detected:{ff_corrupt}")
    elif ff_val is not None:
        if ff_val < 0.0:
            rollback_reasons.append(f"corrupt_foreign_fills_detected:negative({ff_val})")
        elif ff_val >= cfg["max_foreign_fills_rollback"]:
            rollback_reasons.append(f"foreign_fills_detected:{int(ff_val)}")
        metric_deltas["foreign_fills_detected"] = {
            "baseline": 0,
            "canary": int(ff_val),
            "delta": int(ff_val),
            "status": "ROLLBACK" if ff_val >= cfg["max_foreign_fills_rollback"] or ff_val < 0.0 else "PASS",
        }

    # Final precedence: AUTO_ROLLBACK_REQUIRED > HOLD_OBSERVE > PROMOTE_CANARY
    if rollback_reasons:
        decision = "AUTO_ROLLBACK_REQUIRED"
        rationale = (
            f"Auto-rollback required for candidate {cand_dig} (baseline {base_dig}): "
            f"{'; '.join(rollback_reasons)}. Keep baseline active until root cause is resolved."
        )
    elif hold_reasons:
        decision = "HOLD_OBSERVE"
        rationale = (
            f"Hold and continue observing candidate {cand_dig} (baseline {base_dig}): "
            f"{'; '.join(hold_reasons)}. Promotion deferred until all bars clear."
        )
    else:
        decision = "PROMOTE_CANARY"
        rationale = (
            f"Canary {cand_dig} cleared all execution, latency, slippage, reconciliation, and security gates "
            f"against baseline {base_dig}; eligible for zero-downtime promotion."
        )

    return CanaryEvaluation(
        decision=decision,
        candidate_digest=cand_dig,
        baseline_digest=base_dig,
        security_audit_passed=sec_ok,
        rollback_reasons=tuple(rollback_reasons),
        hold_reasons=tuple(hold_reasons),
        metric_deltas=_sanitize_json(metric_deltas),
        rationale=rationale,
        mutated_live_state=False,
        advisory_only=True,
    )
