"""APEX Owner-Only Super-Admin Control Plane & Multi-Tenant Licensee Tracking Engine.

Architecture & Security Contract (see ``docs/pending/ADMIN_CONTROL_PLANE_SPEC.md``)
-----------------------------------------------------------------------------------
1. Pure Python standard library only — strictly offline, zero network sockets,
   zero subprocess calls, zero third-party imports.
2. Zero-Secret & Privacy-by-Design:
   - NEVER stores, logs, returns, or accepts raw API keys, EVM/HL private keys or
     addresses (``0x[0-9a-fA-F]{40,}``), PEM private keys, ``sk-...`` keys, GitHub
     PATs, AWS access keys, wallet seeds/mnemonics, or raw ``Bearer`` tokens.
   - Any session token is reduced immediately to a 16-hex salted SHA-256
     ``token_fingerprint`` and discarded.
   - Recursive ``assert_no_secrets`` guards every payload and persistence write.
3. Fail-Closed Owner Exclusivity:
   - ``for_viewer_guard(role)`` allows ONLY ``SUPER_ADMIN`` (or legacy ``owner``)
     and raises ``PermissionError("SUPER_ADMIN_ONLY")`` for every other role
     including ``LICENSED_TENANT_ADMIN``, ``viewer``, ``lp``, ``licensee``, ``""``,
     or ``None``.
4. Safe Storage Isolation:
   - ``AdminRegistryStore(state_dir=None)`` is strictly in-memory by default
     (zero disk writes).
   - Optional ``state_dir`` rejects symlinks, any path under ``state/mainnet`` or
     ``state/testnet``, and any secret filename; writes atomically via
     ``tmp + flush + os.fsync + os.replace``.
5. Tamper-Evident SHA-256 Admin Audit Chain:
   - Every registration, status change, tier change, seat update, or security
     anomaly is cryptographically linked to the prior entry hash from genesis.
6. Strict Exact-Decimal Accounting & RFC-8259 JSON Safety:
   - MRR, ARR, and Trial Pipeline use exact ``decimal.Decimal`` quantized to
     ``0.01`` (``ROUND_HALF_UP``); all JSON output is verified ``allow_nan=False``.
"""
from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import math
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

# --------------------------------------------------------------------------- Constants & Catalogs
SCHEMA_VERSION = 1
GENESIS_AUDIT_HASH = "0" * 64
DEFAULT_FINGERPRINT_SALT = "apex-acp-fp-v1"
DEFAULT_OWNER_FINGERPRINT = "a9e4c01b7f28d301"

MODE_DEMO_PREVIEW = "DEMO_PREVIEW_SAMPLE"
MODE_LIVE_REGISTRY = "LIVE_REGISTRY"

CENT = Decimal("0.01")
ZERO_USD = Decimal("0.00")

VALID_ROLES: Tuple[str, ...] = (
    "SUPER_ADMIN",
    "LICENSED_TENANT_ADMIN",
    "LICENSED_PRO_TRADER",
    "LP_READ_ONLY_VIEWER",
)
_VALID_ROLE_SET = frozenset(VALID_ROLES)

# Strictly allowlisted platform owner roles. Tenant admins and generic "admin" are excluded.
_SUPER_ADMIN_ALLOWED_LOWER = frozenset({"super_admin", "owner"})

VALID_TENANT_STATUSES: Tuple[str, ...] = (
    "ACTIVE",
    "TRIAL",
    "SUSPENDED",
    "REVOKED",
)
_VALID_STATUS_SET = frozenset(VALID_TENANT_STATUSES)

VALID_SESSION_STATUSES: Tuple[str, ...] = (
    "ONLINE",
    "IDLE",
    "RATE_LIMITED",
    "LOCKED",
    "REVOKED",
)
_VALID_SESSION_STATUS_SET = frozenset(VALID_SESSION_STATUSES)

VALID_EVENT_TYPES: Tuple[str, ...] = (
    "LOGIN",
    "ROUTE_HIT",
    "WORKSPACE_SWITCH",
    "TEARSHEET_EXPORT",
    "DDQ_EXPORT",
    "RATE_LIMIT",
    "AUTH_403",
    "SECRET_REJECTED",
    "ANOMALY",
)
_VALID_EVENT_TYPE_SET = frozenset(VALID_EVENT_TYPES)
_ANOMALY_EVENT_TYPES = frozenset({"RATE_LIMIT", "AUTH_403", "SECRET_REJECTED", "ANOMALY"})
_EXPORT_EVENT_TYPES = frozenset({"TEARSHEET_EXPORT", "DDQ_EXPORT"})

VALID_THEMES: Dict[str, Dict[str, str]] = {
    "obsidian-acid": {
        "id": "obsidian-acid",
        "label": "Obsidian Acid",
        "accent": "#d6fb3e",
        "bg": "#060706",
        "card": "#0d0f0d",
    },
    "bloomberg-amber": {
        "id": "bloomberg-amber",
        "label": "Bloomberg Amber",
        "accent": "#ff9f1c",
        "bg": "#070708",
        "card": "#101114",
    },
    "institutional-slate": {
        "id": "institutional-slate",
        "label": "Institutional Slate",
        "accent": "#d4af37",
        "bg": "#0b1017",
        "card": "#121923",
    },
    "midnight-cyan": {
        "id": "midnight-cyan",
        "label": "Midnight Cyan",
        "accent": "#22d3ee",
        "bg": "#050912",
        "card": "#0b1220",
    },
}

ALL_MODULES: Tuple[str, ...] = (
    "terminal",
    "cockpit",
    "sim_studio",
    "war_room",
    "ddq_export",
    "ccxt_110",
    "intafaced_mm",
    "market_surveillance",
    "flashloan_sim",
    "alpha_factory",
    "zk_solvency",
)
_ALL_MODULES_SET = frozenset(ALL_MODULES)

TIER_ORDER: Tuple[str, ...] = (
    "EXCHANGE_PARTNER",
    "HEDGE_FUND",
    "FAMILY_OFFICE",
    "PRO_TRADER",
    "TRIAL_14D",
    "PROPRIETARY_DESK",
)

TIER_CATALOG: Dict[str, Dict[str, Any]] = {
    "TRIAL_14D": {
        "tier_id": "TRIAL_14D",
        "label": "14-Day Trial",
        "short_label": "Trial",
        "mrr_usd": Decimal("0.00"),
        "max_seats": 2,
        "theme_id": "obsidian-acid",
        "entitled_modules": (
            "terminal",
            "cockpit",
            "sim_studio",
            "war_room",
        ),
        "is_internal": False,
        "is_trial": True,
        "trial_days": 14,
        "default_upgrade_tier": "PRO_TRADER",
    },
    "PRO_TRADER": {
        "tier_id": "PRO_TRADER",
        "label": "Pro Trader",
        "short_label": "Pro",
        "mrr_usd": Decimal("299.00"),
        "max_seats": 1,
        "theme_id": "bloomberg-amber",
        "entitled_modules": (
            "terminal",
            "cockpit",
            "sim_studio",
            "war_room",
            "ccxt_110",
        ),
        "is_internal": False,
        "is_trial": False,
    },
    "FAMILY_OFFICE": {
        "tier_id": "FAMILY_OFFICE",
        "label": "Family Office",
        "short_label": "Family Office",
        "mrr_usd": Decimal("2500.00"),
        "max_seats": 10,
        "theme_id": "institutional-slate",
        "entitled_modules": (
            "terminal",
            "cockpit",
            "sim_studio",
            "war_room",
            "ddq_export",
            "ccxt_110",
            "zk_solvency",
        ),
        "is_internal": False,
        "is_trial": False,
    },
    "HEDGE_FUND": {
        "tier_id": "HEDGE_FUND",
        "label": "Hedge Fund",
        "short_label": "Hedge Fund",
        "mrr_usd": Decimal("7500.00"),
        "max_seats": 25,
        "theme_id": "midnight-cyan",
        "entitled_modules": (
            "terminal",
            "cockpit",
            "sim_studio",
            "war_room",
            "ddq_export",
            "ccxt_110",
            "flashloan_sim",
            "alpha_factory",
            "zk_solvency",
        ),
        "is_internal": False,
        "is_trial": False,
    },
    "EXCHANGE_PARTNER": {
        "tier_id": "EXCHANGE_PARTNER",
        "label": "Exchange Partner",
        "short_label": "Exchange",
        "mrr_usd": Decimal("15000.00"),
        "max_seats": 100,
        "theme_id": "obsidian-acid",
        "entitled_modules": ALL_MODULES,
        "is_internal": False,
        "is_trial": False,
    },
    "PROPRIETARY_DESK": {
        "tier_id": "PROPRIETARY_DESK",
        "label": "APEX Proprietary Desk",
        "short_label": "Prop Desk",
        "mrr_usd": Decimal("0.00"),
        "max_seats": 25,
        "theme_id": "obsidian-acid",
        "entitled_modules": ALL_MODULES,
        "is_internal": True,
        "is_trial": False,
    },
}

# --------------------------------------------------------------------------- Validation & Secret Guards
_TENANT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
_HEX16_RE = re.compile(r"^[0-9a-f]{16}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Secret detection patterns (note: regexes written so static scanners do not false-positive on the patterns themselves)
_SECRET_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("raw_0x_hex_key_or_address", re.compile(r"(?<![0-9a-fA-F])0[xX][0-9a-fA-F]{40,}(?![0-9a-fA-F])")),
    ("raw_sk_api_key", re.compile(r"(?<![A-Za-z0-9])sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,}(?![A-Za-z0-9_-])")),
    ("pem_private_key", re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE\s+KEY-----")),
    ("github_pat", re.compile(r"(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{16,}(?![A-Za-z0-9])")),
    ("aws_access_key", re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])")),
    ("raw_bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE)),
    (
        "raw_kv_credential",
        re.compile(
            r"(?i)\b(?:private[_-]?key|api[_-]?secret|api[_-]?key|wallet[_-]?seed|seed[_-]?phrase|"
            r"mnemonic|hl_mainnet_agent_key|hl_testnet_key|apex_token|x-apex-token|signing[_-]?key)"
            r"\s*[:=]\s*['\"]?[^\s,'\";\)]+"
        ),
    ),
)

_FORBIDDEN_SECRET_KEYS = frozenset({
    "private_key",
    "api_key",
    "apikey",
    "api_secret",
    "secret",
    "secret_key",
    "wallet_seed",
    "seed_phrase",
    "mnemonic",
    "raw_token",
    "bearer_token",
    "auth_token",
    "access_token",
    "password",
    "passwd",
    "passphrase",
    "signing_key",
    "hl_mainnet_agent_key",
    "hl_testnet_key",
    "apex_token",
})

_FORBIDDEN_STATE_BASENAMES = frozenset({
    "token",
    "viewers.json",
    "remote.json",
    "alerts.json",
    "run.ps1",
    "server_key.json",
    "mainnet.env",
    "testnet.env",
    ".env",
    "secrets.json",
    "credentials.json",
})
_FORBIDDEN_STATE_PREFIXES = (".env", "token", "secret", "credential")
_FORBIDDEN_STATE_SUFFIXES = (".key", ".pem", ".p12", ".pfx", ".jks", ".der", ".crt", ".cer", ".env")


def _utc_now(now_utc: Optional[datetime] = None) -> datetime:
    dt = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    return _utc_now(dt).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_iso_utc(raw: str) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("timestamp must be a non-empty ISO-8601 string")
    dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _quantize_usd(val: Union[Decimal, int, str]) -> Decimal:
    if isinstance(val, bool):
        raise ValueError("USD amount cannot be a boolean")
    if isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError("USD amount must be finite")
        val = str(val)
    try:
        dec = Decimal(val) if not isinstance(val, Decimal) else val
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"invalid USD Decimal value: {val!r}") from exc
    if not dec.is_finite():
        raise ValueError("USD amount must be finite")
    if dec < ZERO_USD:
        raise ValueError("USD amount cannot be negative")
    return dec.quantize(CENT, rounding=ROUND_HALF_UP)


def detect_secret_reason(value: Any) -> Optional[str]:
    """Return the matched secret rule name if ``value`` contains raw secret material, else ``None``."""
    if not isinstance(value, str) or not value:
        return None
    for reason, pat in _SECRET_PATTERNS:
        if pat.search(value):
            return reason
    return None


def refuse_raw_secret(value: Any, *, field_name: str = "value") -> str:
    """Validate that ``value`` is a clean string containing zero raw secret material."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    cleaned = _CONTROL_CHARS_RE.sub("", value)
    reason = detect_secret_reason(cleaned)
    if reason is not None:
        raise ValueError(f"Raw secret material refused in {field_name} ({reason})")
    return cleaned


def assert_no_secrets(obj: Any, *, _path: str = "$") -> None:
    """Recursively verify that no forbidden secret keys, secret literals, or non-finite floats exist."""
    if obj is None or isinstance(obj, (bool, int)):
        return
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"Non-finite Decimal at {_path}")
        return
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float at {_path}")
        return
    if isinstance(obj, str):
        reason = detect_secret_reason(obj)
        if reason is not None:
            raise ValueError(f"Secret material detected at {_path} ({reason})")
        return
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        for field in dataclasses.fields(obj):
            assert_no_secrets(getattr(obj, field.name), _path=f"{_path}.{field.name}")
        return
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            ks = str(k)
            if ks.strip().lower() in _FORBIDDEN_SECRET_KEYS:
                raise ValueError(f"Forbidden secret key '{ks}' at {_path}")
            assert_no_secrets(ks, _path=f"{_path}.<key>")
            assert_no_secrets(v, _path=f"{_path}.{ks}")
        return
    if isinstance(obj, (list, tuple, set, frozenset)):
        for idx, item in enumerate(obj):
            assert_no_secrets(item, _path=f"{_path}[{idx}]")
        return
    assert_no_secrets(str(obj), _path=_path)


def fingerprint_session_token(raw_token: str, *, salt: str = DEFAULT_FINGERPRINT_SALT) -> str:
    """Reduce a session token to a 16-char salted SHA-256 fingerprint, refusing raw secrets."""
    if not isinstance(raw_token, str):
        raise ValueError("session token must be a string")
    token = refuse_raw_secret(raw_token, field_name="raw_token").strip()
    if len(token) < 4:
        raise ValueError("session token must be at least 4 characters")
    if not isinstance(salt, str) or not salt:
        raise ValueError("fingerprint salt must be a non-empty string")
    return hashlib.sha256(f"{salt}:{token}".encode("utf-8")).hexdigest()[:16]


def mask_user_identifier(raw_user_id: str) -> str:
    """Return a privacy-preserving masked display identifier after refusing raw secret literals."""
    cleaned = refuse_raw_secret(raw_user_id, field_name="user_id").strip()
    if not cleaned:
        raise ValueError("user_id must be a non-empty string")
    if "@" in cleaned:
        local, domain = cleaned.split("@", 1)
        loc_mask = (local[:2] if len(local) >= 2 else local[:1]) + "***"
        dom_head = domain.split(".", 1)[0]
        dom_tail = ("." + domain.split(".", 1)[1]) if "." in domain else ""
        dom_mask = (dom_head[:2] if len(dom_head) >= 2 else dom_head[:1]) + "***" + dom_tail[:8]
        return f"{loc_mask}@{dom_mask}"[:48]
    if "…" in cleaned or "***" in cleaned:
        return cleaned[:48]
    if len(cleaned) <= 6:
        return f"{cleaned[:2]}…{cleaned[-1:]}"
    if len(cleaned) <= 14:
        return f"{cleaned[:4]}…{cleaned[-3:]}"
    return f"{cleaned[:6]}…{cleaned[-4:]}"


def for_viewer_guard(role: Any) -> str:
    """Fail-closed Super-Admin authorization guard.

    Raises ``PermissionError("SUPER_ADMIN_ONLY")`` for ANY non-owner role including
    ``viewer``, ``lp``, ``licensee``, ``LICENSED_TENANT_ADMIN``, ``admin``, ``""``, or ``None``.
    """
    if not isinstance(role, str):
        raise PermissionError("SUPER_ADMIN_ONLY")
    norm = role.strip().lower()
    if norm not in _SUPER_ADMIN_ALLOWED_LOWER:
        raise PermissionError("SUPER_ADMIN_ONLY")
    return "SUPER_ADMIN"


def validate_safe_state_dir(state_dir: Union[Path, str]) -> Path:
    """Validate that an optional persistence directory never touches mainnet/testnet state or secret files."""
    raw_path = Path(state_dir)
    if raw_path.is_symlink():
        raise ValueError("Refusing symlink state_dir for admin registry persistence")

    # Inspect both lexical and resolved path components so traversal cannot bypass checks.
    for candidate in (raw_path, raw_path.resolve(strict=False)):
        parts = [p.lower() for p in candidate.parts if p and p not in ("/", "\\")]
        for idx, part in enumerate(parts):
            if part in _FORBIDDEN_STATE_BASENAMES:
                raise ValueError(f"Refusing forbidden secret path component '{part}' in state_dir")
            if ".env." in part or part.endswith(".env"):
                raise ValueError(f"Refusing .env path component '{part}' in state_dir")
            if any(part.endswith(suf) for suf in _FORBIDDEN_STATE_SUFFIXES):
                raise ValueError(f"Refusing secret-file suffix in '{part}'")
            if idx == len(parts) - 1 and any(part.startswith(pref) for pref in _FORBIDDEN_STATE_PREFIXES):
                raise ValueError(f"Refusing forbidden secret filename prefix '{part}'")
        for idx in range(len(parts) - 1):
            if parts[idx] == "state" and parts[idx + 1] in {"mainnet", "testnet"}:
                raise ValueError(f"Refusing live trading state directory: state/{parts[idx + 1]}")
            if parts[idx] == "state" and parts[idx + 1] == "app":
                # Also reject pointing directly at state/app where token/viewers live.
                if idx + 1 == len(parts) - 1:
                    raise ValueError("Refusing shared state/app directory containing auth token files")
    return raw_path.resolve(strict=False)


def _atomic_write_json(target: Path, payload: Any) -> None:
    """Crash-safe atomic JSON writer (`tmp + flush + os.fsync + os.replace`) with secret guard."""
    assert_no_secrets(payload)
    encoded = json.dumps(payload, indent=2, sort_keys=True, allow_nan=False)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(encoded)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, target)


def _sanitize_route(route: str) -> str:
    cleaned = refuse_raw_secret(route, field_name="route").strip()
    if not cleaned:
        return "/"
    if re.search(r"(?i)^(?:https?|ftp|javascript|data|vbscript):", cleaned):
        raise ValueError("Route must be a relative path, not an external or executable URI")
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    return cleaned[:120]


# --------------------------------------------------------------------------- Immutable Validated Dataclasses
@dataclass(frozen=True)
class TenantRecord:
    tenant_id: str
    firm_name: str
    tier: str
    status: str
    max_seats: int
    used_seats: int
    mrr_usd: Decimal
    theme_id: str
    entitled_modules: Tuple[str, ...]
    created_at: str
    updated_at: str
    is_proprietary: bool = False
    trial_ends_at: Optional[str] = None
    pipeline_target_tier: Optional[str] = None
    brand_accent: Optional[str] = None
    primary_contact_masked: str = ""
    region: str = "ap-northeast-1"
    notes: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.tenant_id, str) or not _TENANT_ID_RE.fullmatch(self.tenant_id):
            raise ValueError(f"Invalid tenant_id: {self.tenant_id!r}")
        firm = refuse_raw_secret(self.firm_name, field_name="firm_name").strip()
        if not firm or len(firm) > 120:
            raise ValueError("firm_name must be 1..120 non-secret characters")
        if self.tier not in TIER_CATALOG:
            raise ValueError(f"Unknown tier: {self.tier!r}")
        if self.status not in _VALID_STATUS_SET:
            raise ValueError(f"Unknown tenant status: {self.status!r}")
        if isinstance(self.max_seats, bool) or not isinstance(self.max_seats, int) or self.max_seats < 1:
            raise ValueError("max_seats must be an integer >= 1")
        if isinstance(self.used_seats, bool) or not isinstance(self.used_seats, int) or self.used_seats < 0:
            raise ValueError("used_seats must be an integer >= 0")
        if self.used_seats > self.max_seats:
            raise ValueError(f"SEAT_CAP_EXCEEDED: used_seats ({self.used_seats}) > max_seats ({self.max_seats})")
        object.__setattr__(self, "mrr_usd", _quantize_usd(self.mrr_usd))
        if self.theme_id not in VALID_THEMES:
            raise ValueError(f"Unknown theme_id: {self.theme_id!r}")
        if not isinstance(self.entitled_modules, tuple) or not self.entitled_modules:
            raise ValueError("entitled_modules must be a non-empty tuple")
        bad_mods = [m for m in self.entitled_modules if m not in _ALL_MODULES_SET]
        if bad_mods:
            raise ValueError(f"Unknown entitled modules: {bad_mods!r}")
        _parse_iso_utc(self.created_at)
        _parse_iso_utc(self.updated_at)
        if self.trial_ends_at is not None:
            _parse_iso_utc(self.trial_ends_at)
        if self.pipeline_target_tier is not None and self.pipeline_target_tier not in TIER_CATALOG:
            raise ValueError(f"Unknown pipeline_target_tier: {self.pipeline_target_tier!r}")
        if self.brand_accent is not None:
            if not isinstance(self.brand_accent, str) or not _HEX_COLOR_RE.fullmatch(self.brand_accent):
                raise ValueError(f"Invalid hex brand_accent: {self.brand_accent!r}")
        refuse_raw_secret(self.primary_contact_masked, field_name="primary_contact_masked")
        refuse_raw_secret(self.region, field_name="region")
        refuse_raw_secret(self.notes, field_name="notes")

    def to_dict(self) -> Dict[str, Any]:
        theme = VALID_THEMES[self.theme_id]
        accent = self.brand_accent.lower() if self.brand_accent else theme["accent"]
        return {
            "tenant_id": self.tenant_id,
            "firm_name": self.firm_name,
            "tier": self.tier,
            "tier_label": TIER_CATALOG[self.tier]["label"],
            "status": self.status,
            "max_seats": self.max_seats,
            "used_seats": self.used_seats,
            "mrr_usd": float(self.mrr_usd),
            "mrr_usd_exact": f"{self.mrr_usd:.2f}",
            "theme_id": self.theme_id,
            "theme_label": theme["label"],
            "theme_accent": accent,
            "theme_bg": theme["bg"],
            "entitled_modules": list(self.entitled_modules),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "is_proprietary": self.is_proprietary,
            "trial_ends_at": self.trial_ends_at,
            "pipeline_target_tier": self.pipeline_target_tier,
            "brand_accent": accent,
            "primary_contact_masked": self.primary_contact_masked,
            "region": self.region,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class LicensedUserSession:
    session_id: str
    tenant_id: str
    masked_user_id: str
    role: str
    token_fingerprint: str
    active_workspace: str
    last_seen_at: str
    requests_24h: int
    exports_24h: int
    anomalies_24h: int
    top_routes: Tuple[str, ...]
    status: str = "ONLINE"

    def __post_init__(self) -> None:
        refuse_raw_secret(self.session_id, field_name="session_id")
        if not self.session_id:
            raise ValueError("session_id must be non-empty")
        if not _TENANT_ID_RE.fullmatch(self.tenant_id):
            raise ValueError(f"Invalid tenant_id: {self.tenant_id!r}")
        uid = refuse_raw_secret(self.masked_user_id, field_name="masked_user_id").strip()
        if not uid:
            raise ValueError("masked_user_id must be non-empty")
        if self.role not in _VALID_ROLE_SET:
            raise ValueError(f"Invalid session role: {self.role!r}")
        if not isinstance(self.token_fingerprint, str) or not _HEX16_RE.fullmatch(self.token_fingerprint):
            raise ValueError("token_fingerprint must be exactly 16 lowercase hex characters")
        refuse_raw_secret(self.active_workspace, field_name="active_workspace")
        _parse_iso_utc(self.last_seen_at)
        for cname in ("requests_24h", "exports_24h", "anomalies_24h"):
            val = getattr(self, cname)
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise ValueError(f"{cname} must be an integer >= 0")
        if not isinstance(self.top_routes, tuple):
            raise ValueError("top_routes must be a tuple of route strings")
        for r in self.top_routes:
            _sanitize_route(r)
        if self.status not in _VALID_SESSION_STATUS_SET:
            raise ValueError(f"Invalid session status: {self.status!r}")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "tenant_id": self.tenant_id,
            "masked_user_id": self.masked_user_id,
            "role": self.role,
            "token_fingerprint": self.token_fingerprint,
            "active_workspace": self.active_workspace,
            "last_seen_at": self.last_seen_at,
            "requests_24h": self.requests_24h,
            "exports_24h": self.exports_24h,
            "anomalies_24h": self.anomalies_24h,
            "top_routes": list(self.top_routes),
            "status": self.status,
        }


@dataclass(frozen=True)
class UsageTelemetryEvent:
    event_id: str
    timestamp: str
    tenant_id: str
    masked_user_id: str
    role: str
    token_fingerprint: str
    event_type: str
    route: str
    workspace: str
    http_status: int
    is_anomaly: bool
    detail: str = ""

    def __post_init__(self) -> None:
        refuse_raw_secret(self.event_id, field_name="event_id")
        if not self.event_id:
            raise ValueError("event_id must be non-empty")
        _parse_iso_utc(self.timestamp)
        if not _TENANT_ID_RE.fullmatch(self.tenant_id):
            raise ValueError(f"Invalid tenant_id: {self.tenant_id!r}")
        refuse_raw_secret(self.masked_user_id, field_name="masked_user_id")
        if self.role not in _VALID_ROLE_SET:
            raise ValueError(f"Invalid event role: {self.role!r}")
        if not isinstance(self.token_fingerprint, str) or not _HEX16_RE.fullmatch(self.token_fingerprint):
            raise ValueError("token_fingerprint must be exactly 16 lowercase hex characters")
        if self.event_type not in _VALID_EVENT_TYPE_SET:
            raise ValueError(f"Invalid event_type: {self.event_type!r}")
        _sanitize_route(self.route)
        refuse_raw_secret(self.workspace, field_name="workspace")
        if isinstance(self.http_status, bool) or not isinstance(self.http_status, int) or not (100 <= self.http_status <= 599):
            raise ValueError("http_status must be a valid HTTP status integer (100..599)")
        if not isinstance(self.is_anomaly, bool):
            raise ValueError("is_anomaly must be a boolean")
        refuse_raw_secret(self.detail, field_name="detail")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_id": self.event_id,
            "timestamp": self.timestamp,
            "tenant_id": self.tenant_id,
            "masked_user_id": self.masked_user_id,
            "role": self.role,
            "token_fingerprint": self.token_fingerprint,
            "event_type": self.event_type,
            "route": self.route,
            "workspace": self.workspace,
            "http_status": self.http_status,
            "is_anomaly": self.is_anomaly,
            "detail": self.detail,
        }


def compute_audit_entry_hash(
    *,
    seq: int,
    timestamp: str,
    actor_role: str,
    actor_fingerprint: str,
    action: str,
    tenant_id: str,
    summary: str,
    details: Mapping[str, Any],
    prev_hash: str,
) -> str:
    """Compute canonical SHA-256 hash linking an audit entry to ``prev_hash``."""
    canonical_body = json.dumps(
        {
            "seq": seq,
            "timestamp": timestamp,
            "actor_role": actor_role,
            "actor_fingerprint": actor_fingerprint,
            "action": action,
            "tenant_id": tenant_id,
            "summary": summary,
            "details": dict(details),
        },
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    preimage = f"{prev_hash}|{canonical_body}".encode("utf-8")
    return hashlib.sha256(preimage).hexdigest()


@dataclass(frozen=True)
class AdminAuditEntry:
    seq: int
    timestamp: str
    actor_role: str
    actor_fingerprint: str
    action: str
    tenant_id: str
    summary: str
    details_canonical: str
    prev_hash: str
    entry_hash: str

    def __post_init__(self) -> None:
        if isinstance(self.seq, bool) or not isinstance(self.seq, int) or self.seq < 1:
            raise ValueError("audit seq must be an integer >= 1")
        _parse_iso_utc(self.timestamp)
        if self.actor_role not in {"SUPER_ADMIN", "SYSTEM_SEED"}:
            raise ValueError(f"Invalid audit actor_role: {self.actor_role!r}")
        if not _HEX16_RE.fullmatch(self.actor_fingerprint):
            raise ValueError("actor_fingerprint must be 16 lowercase hex characters")
        refuse_raw_secret(self.action, field_name="action")
        refuse_raw_secret(self.tenant_id, field_name="tenant_id")
        refuse_raw_secret(self.summary, field_name="summary")
        refuse_raw_secret(self.details_canonical, field_name="details_canonical")
        parsed_details = json.loads(self.details_canonical)
        if not isinstance(parsed_details, dict):
            raise ValueError("details_canonical must encode a JSON object")
        assert_no_secrets(parsed_details)
        if not _HEX64_RE.fullmatch(self.prev_hash):
            raise ValueError("prev_hash must be 64 lowercase hex characters")
        if not _HEX64_RE.fullmatch(self.entry_hash):
            raise ValueError("entry_hash must be 64 lowercase hex characters")

    @property
    def details(self) -> Dict[str, Any]:
        return json.loads(self.details_canonical)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "timestamp": self.timestamp,
            "actor_role": self.actor_role,
            "actor_fingerprint": self.actor_fingerprint,
            "action": self.action,
            "tenant_id": self.tenant_id,
            "summary": self.summary,
            "details": self.details,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
        }


@dataclass(frozen=True)
class AdminControlPlaneSnapshot:
    schema_version: int
    generated_at: str
    owner_only: bool
    mode: str
    demo_banner: str
    audit_chain_verified: bool
    audit_chain_status: str
    audit_chain_head_hash: str
    total_mrr_usd: Decimal
    total_arr_usd: Decimal
    trial_pipeline_mrr_usd: Decimal
    total_tenants: int
    active_tenants: int
    trial_tenants: int
    suspended_tenants: int
    revoked_tenants: int
    proprietary_desks: int
    active_seats_used: int
    active_seats_capacity: int
    seat_utilization_pct: float
    actions_24h: int
    exports_24h: int
    security_anomaly_count: int
    churn_risk_count: int
    tier_breakdown: Tuple[Dict[str, Any], ...]
    tenants: Tuple[Dict[str, Any], ...]
    live_sessions: Tuple[Dict[str, Any], ...]
    security_anomalies: Tuple[Dict[str, Any], ...]
    audit_chain: Tuple[Dict[str, Any], ...]

    def __post_init__(self) -> None:
        if self.owner_only is not True:
            raise ValueError("AdminControlPlaneSnapshot strictly requires owner_only=True")
        if self.mode not in {MODE_DEMO_PREVIEW, MODE_LIVE_REGISTRY}:
            raise ValueError(f"Invalid snapshot mode: {self.mode!r}")
        _parse_iso_utc(self.generated_at)
        object.__setattr__(self, "total_mrr_usd", _quantize_usd(self.total_mrr_usd))
        object.__setattr__(self, "total_arr_usd", _quantize_usd(self.total_arr_usd))
        object.__setattr__(self, "trial_pipeline_mrr_usd", _quantize_usd(self.trial_pipeline_mrr_usd))
        if not math.isfinite(self.seat_utilization_pct) or not (0.0 <= self.seat_utilization_pct <= 100.0):
            raise ValueError("seat_utilization_pct must be finite in [0.0, 100.0]")

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "schema_version": self.schema_version,
            "generated_at": self.generated_at,
            "owner_only": True,
            "access_policy": "OWNER_ONLY_403_LOCKED",
            "mode": self.mode,
            "is_demo_sample": self.mode == MODE_DEMO_PREVIEW,
            "demo_banner": self.demo_banner,
            "audit_chain_verified": self.audit_chain_verified,
            "audit_chain_status": self.audit_chain_status,
            "audit_chain_head_hash": self.audit_chain_head_hash,
            "kpis": {
                "total_mrr_usd": float(self.total_mrr_usd),
                "total_mrr_usd_exact": f"{self.total_mrr_usd:.2f}",
                "total_arr_usd": float(self.total_arr_usd),
                "total_arr_usd_exact": f"{self.total_arr_usd:.2f}",
                "trial_pipeline_mrr_usd": float(self.trial_pipeline_mrr_usd),
                "trial_pipeline_mrr_usd_exact": f"{self.trial_pipeline_mrr_usd:.2f}",
                "total_tenants": self.total_tenants,
                "active_tenants": self.active_tenants,
                "trial_tenants": self.trial_tenants,
                "suspended_tenants": self.suspended_tenants,
                "revoked_tenants": self.revoked_tenants,
                "proprietary_desks": self.proprietary_desks,
                "active_seats_used": self.active_seats_used,
                "active_seats_capacity": self.active_seats_capacity,
                "seat_utilization_pct": self.seat_utilization_pct,
                "actions_24h": self.actions_24h,
                "exports_24h": self.exports_24h,
                "security_anomaly_count": self.security_anomaly_count,
                "churn_risk_count": self.churn_risk_count,
            },
            # Top-level mirrors for ergonomic direct access
            "total_mrr_usd": float(self.total_mrr_usd),
            "total_mrr_usd_exact": f"{self.total_mrr_usd:.2f}",
            "total_arr_usd": float(self.total_arr_usd),
            "total_arr_usd_exact": f"{self.total_arr_usd:.2f}",
            "trial_pipeline_mrr_usd": float(self.trial_pipeline_mrr_usd),
            "trial_pipeline_mrr_usd_exact": f"{self.trial_pipeline_mrr_usd:.2f}",
            "active_seats_used": self.active_seats_used,
            "active_seats_capacity": self.active_seats_capacity,
            "seat_utilization_pct": self.seat_utilization_pct,
            "actions_24h": self.actions_24h,
            "exports_24h": self.exports_24h,
            "security_anomaly_count": self.security_anomaly_count,
            "churn_risk_count": self.churn_risk_count,
            "tier_breakdown": list(self.tier_breakdown),
            "tenants": list(self.tenants),
            "live_sessions": list(self.live_sessions),
            "security_anomalies": list(self.security_anomalies),
            "audit_chain": list(self.audit_chain),
        }
        assert_no_secrets(out)
        return out


# --------------------------------------------------------------------------- Audit Chain Verifier
def verify_audit_entries(entries: Sequence[Union[AdminAuditEntry, Mapping[str, Any]]]) -> Tuple[bool, str]:
    """Verify integrity of an ordered sequence of ``AdminAuditEntry`` objects or serialized dicts."""
    if not entries:
        return True, "SHA-256 VERIFIED (0 entries, genesis)"

    expected_prev = GENESIS_AUDIT_HASH
    head = GENESIS_AUDIT_HASH
    for idx, raw in enumerate(entries, start=1):
        if isinstance(raw, AdminAuditEntry):
            seq = raw.seq
            ts = raw.timestamp
            actor_role = raw.actor_role
            actor_fp = raw.actor_fingerprint
            action = raw.action
            tenant_id = raw.tenant_id
            summary = raw.summary
            details = raw.details
            prev_hash = raw.prev_hash
            entry_hash = raw.entry_hash
        elif isinstance(raw, Mapping):
            seq = raw.get("seq")
            ts = str(raw.get("timestamp", ""))
            actor_role = str(raw.get("actor_role", ""))
            actor_fp = str(raw.get("actor_fingerprint", ""))
            action = str(raw.get("action", ""))
            tenant_id = str(raw.get("tenant_id", ""))
            summary = str(raw.get("summary", ""))
            details = raw.get("details") if isinstance(raw.get("details"), Mapping) else {}
            prev_hash = str(raw.get("prev_hash", ""))
            entry_hash = str(raw.get("entry_hash", ""))
        else:
            return False, f"TAMPER_DETECTED at index={idx}: unsupported audit entry type"

        if seq != idx:
            return False, f"TAMPER_DETECTED at seq={seq}: expected sequence {idx}"
        if not hmac.compare_digest(prev_hash, expected_prev):
            return False, f"TAMPER_DETECTED at seq={idx}: prev_hash mismatch"
        recomputed = compute_audit_entry_hash(
            seq=seq,
            timestamp=ts,
            actor_role=actor_role,
            actor_fingerprint=actor_fp,
            action=action,
            tenant_id=tenant_id,
            summary=summary,
            details=details,
            prev_hash=prev_hash,
        )
        if not hmac.compare_digest(entry_hash, recomputed):
            return False, f"TAMPER_DETECTED at seq={idx}: entry_hash mismatch"
        expected_prev = entry_hash
        head = entry_hash

    return True, f"SHA-256 VERIFIED ({len(entries)} entries, head={head[:12]})"


# --------------------------------------------------------------------------- AdminRegistryStore
class AdminRegistryStore:
    """Multi-tenant commercial licensee registry with SHA-256 tamper-evident audit chain.

    Strictly in-memory by default (``state_dir=None``). When ``state_dir`` is provided,
    validates path isolation (refusing ``state/mainnet``, ``state/testnet``, symlinks,
    and secret filenames) and writes atomically via ``tmp + fsync + os.replace``.
    """

    REGISTRY_FILENAME = "admin_registry.json"

    def __init__(
        self,
        state_dir: Optional[Union[Path, str]] = None,
        *,
        mode: str = MODE_LIVE_REGISTRY,
        fingerprint_salt: str = DEFAULT_FINGERPRINT_SALT,
        actor_fingerprint: str = DEFAULT_OWNER_FINGERPRINT,
    ) -> None:
        if mode not in {MODE_DEMO_PREVIEW, MODE_LIVE_REGISTRY}:
            raise ValueError(f"Invalid registry mode: {mode!r}")
        if not _HEX16_RE.fullmatch(actor_fingerprint):
            raise ValueError("actor_fingerprint must be 16 lowercase hex characters")
        self._state_dir: Optional[Path] = (
            validate_safe_state_dir(state_dir) if state_dir is not None else None
        )
        self._mode = mode
        self._fingerprint_salt = fingerprint_salt
        self._actor_fingerprint = actor_fingerprint
        self._tenants: Dict[str, TenantRecord] = {}
        self._sessions: Dict[str, LicensedUserSession] = {}
        self._events: List[UsageTelemetryEvent] = []
        self._audit: List[AdminAuditEntry] = []

        if self._state_dir is not None:
            reg_file = self._state_dir / self.REGISTRY_FILENAME
            if reg_file.is_file() and not reg_file.is_symlink():
                self._load_from_disk(reg_file)

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def state_dir(self) -> Optional[Path]:
        return self._state_dir

    @property
    def registry_path(self) -> Optional[Path]:
        return (self._state_dir / self.REGISTRY_FILENAME) if self._state_dir is not None else None

    def list_tenants(self) -> Tuple[TenantRecord, ...]:
        return tuple(self._tenants.values())

    def get_tenant(self, tenant_id: str) -> TenantRecord:
        if tenant_id not in self._tenants:
            raise KeyError(f"Unknown tenant_id: {tenant_id!r}")
        return self._tenants[tenant_id]

    def list_sessions(self, tenant_id: Optional[str] = None) -> Tuple[LicensedUserSession, ...]:
        if tenant_id is None:
            return tuple(self._sessions.values())
        return tuple(s for s in self._sessions.values() if s.tenant_id == tenant_id)

    def list_events(self, tenant_id: Optional[str] = None) -> Tuple[UsageTelemetryEvent, ...]:
        if tenant_id is None:
            return tuple(self._events)
        return tuple(e for e in self._events if e.tenant_id == tenant_id)

    def list_audit_chain(self) -> Tuple[AdminAuditEntry, ...]:
        return tuple(self._audit)

    def verify_audit_chain(self) -> Tuple[bool, str]:
        return verify_audit_entries(self._audit)

    def _append_audit(
        self,
        *,
        action: str,
        tenant_id: str,
        summary: str,
        details: Mapping[str, Any],
        actor_role: str = "SUPER_ADMIN",
        now_utc: Optional[datetime] = None,
    ) -> AdminAuditEntry:
        assert_no_secrets(details)
        seq = len(self._audit) + 1
        prev_hash = self._audit[-1].entry_hash if self._audit else GENESIS_AUDIT_HASH
        ts = _iso_utc(_utc_now(now_utc))
        clean_details = json.loads(json.dumps(dict(details), sort_keys=True, allow_nan=False))
        details_canonical = json.dumps(clean_details, sort_keys=True, separators=(",", ":"), allow_nan=False)
        entry_hash = compute_audit_entry_hash(
            seq=seq,
            timestamp=ts,
            actor_role=actor_role,
            actor_fingerprint=self._actor_fingerprint,
            action=action,
            tenant_id=tenant_id,
            summary=summary,
            details=clean_details,
            prev_hash=prev_hash,
        )
        entry = AdminAuditEntry(
            seq=seq,
            timestamp=ts,
            actor_role=actor_role,
            actor_fingerprint=self._actor_fingerprint,
            action=action,
            tenant_id=tenant_id,
            summary=summary,
            details_canonical=details_canonical,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
        )
        self._audit.append(entry)
        return entry

    def _persist_if_configured(self) -> None:
        if self._state_dir is None:
            return
        payload = {
            "schema_version": SCHEMA_VERSION,
            "mode": self._mode,
            "tenants": [t.to_dict() for t in self._tenants.values()],
            "sessions": [s.to_dict() for s in self._sessions.values()],
            "events": [e.to_dict() for e in self._events],
            "audit_chain": [a.to_dict() for a in self._audit],
        }
        _atomic_write_json(self._state_dir / self.REGISTRY_FILENAME, payload)

    def _load_from_disk(self, reg_file: Path) -> None:
        raw = json.loads(reg_file.read_text(encoding="utf-8"))
        assert_no_secrets(raw)
        if not isinstance(raw, Mapping):
            raise ValueError("Corrupt admin_registry.json: root must be a JSON object")
        for td in raw.get("tenants") or []:
            rec = TenantRecord(
                tenant_id=td["tenant_id"],
                firm_name=td["firm_name"],
                tier=td["tier"],
                status=td["status"],
                max_seats=int(td["max_seats"]),
                used_seats=int(td["used_seats"]),
                mrr_usd=_quantize_usd(td.get("mrr_usd_exact", td["mrr_usd"])),
                theme_id=td["theme_id"],
                entitled_modules=tuple(td["entitled_modules"]),
                created_at=td["created_at"],
                updated_at=td["updated_at"],
                is_proprietary=bool(td.get("is_proprietary", False)),
                trial_ends_at=td.get("trial_ends_at"),
                pipeline_target_tier=td.get("pipeline_target_tier"),
                brand_accent=td.get("brand_accent"),
                primary_contact_masked=str(td.get("primary_contact_masked", "")),
                region=str(td.get("region", "ap-northeast-1")),
                notes=str(td.get("notes", "")),
            )
            self._tenants[rec.tenant_id] = rec
        for sd in raw.get("sessions") or []:
            sess = LicensedUserSession(
                session_id=sd["session_id"],
                tenant_id=sd["tenant_id"],
                masked_user_id=sd["masked_user_id"],
                role=sd["role"],
                token_fingerprint=sd["token_fingerprint"],
                active_workspace=sd["active_workspace"],
                last_seen_at=sd["last_seen_at"],
                requests_24h=int(sd["requests_24h"]),
                exports_24h=int(sd["exports_24h"]),
                anomalies_24h=int(sd["anomalies_24h"]),
                top_routes=tuple(sd.get("top_routes") or ()),
                status=sd["status"],
            )
            self._sessions[f"{sess.tenant_id}:{sess.token_fingerprint}"] = sess
        for ed in raw.get("events") or []:
            ev = UsageTelemetryEvent(
                event_id=ed["event_id"],
                timestamp=ed["timestamp"],
                tenant_id=ed["tenant_id"],
                masked_user_id=ed["masked_user_id"],
                role=ed["role"],
                token_fingerprint=ed["token_fingerprint"],
                event_type=ed["event_type"],
                route=ed["route"],
                workspace=ed["workspace"],
                http_status=int(ed["http_status"]),
                is_anomaly=bool(ed["is_anomaly"]),
                detail=str(ed.get("detail", "")),
            )
            self._events.append(ev)
        for ad in raw.get("audit_chain") or []:
            entry = AdminAuditEntry(
                seq=int(ad["seq"]),
                timestamp=ad["timestamp"],
                actor_role=ad["actor_role"],
                actor_fingerprint=ad["actor_fingerprint"],
                action=ad["action"],
                tenant_id=ad["tenant_id"],
                summary=ad["summary"],
                details_canonical=json.dumps(ad.get("details") or {}, sort_keys=True, separators=(",", ":"), allow_nan=False),
                prev_hash=ad["prev_hash"],
                entry_hash=ad["entry_hash"],
            )
            self._audit.append(entry)

    def register_tenant(
        self,
        *,
        tenant_id: str,
        firm_name: str,
        tier: str,
        status: Optional[str] = None,
        max_seats: Optional[int] = None,
        used_seats: int = 0,
        theme_id: Optional[str] = None,
        entitled_modules: Optional[Sequence[str]] = None,
        mrr_usd: Optional[Union[Decimal, int, str]] = None,
        is_proprietary: Optional[bool] = None,
        trial_ends_at: Optional[str] = None,
        pipeline_target_tier: Optional[str] = None,
        brand_accent: Optional[str] = None,
        primary_contact: str = "",
        region: str = "ap-northeast-1",
        notes: str = "",
        actor_role: str = "SUPER_ADMIN",
        now_utc: Optional[datetime] = None,
    ) -> TenantRecord:
        for_viewer_guard(actor_role)
        if tenant_id in self._tenants:
            raise ValueError(f"Tenant already registered: {tenant_id!r}")
        if tier not in TIER_CATALOG:
            raise ValueError(f"Unknown tier: {tier!r}")
        spec = TIER_CATALOG[tier]
        now = _utc_now(now_utc)
        ts = _iso_utc(now)

        eff_status = status if status is not None else ("TRIAL" if spec.get("is_trial") else "ACTIVE")
        eff_max_seats = int(spec["max_seats"]) if max_seats is None else int(max_seats)
        eff_mrr = _quantize_usd(spec["mrr_usd"] if mrr_usd is None else mrr_usd)
        eff_theme = theme_id if theme_id is not None else str(spec["theme_id"])
        eff_mods = tuple(spec["entitled_modules"] if entitled_modules is None else entitled_modules)
        eff_prop = bool(spec.get("is_internal", False)) if is_proprietary is None else bool(is_proprietary)
        eff_trial_end = trial_ends_at
        eff_pipeline_tier = pipeline_target_tier
        if eff_status == "TRIAL":
            if eff_trial_end is None:
                eff_trial_end = _iso_utc(now + timedelta(days=int(spec.get("trial_days", 14))))
            if eff_pipeline_tier is None:
                eff_pipeline_tier = str(spec.get("default_upgrade_tier", "PRO_TRADER"))
        masked_contact = mask_user_identifier(primary_contact) if primary_contact.strip() else ""

        rec = TenantRecord(
            tenant_id=tenant_id,
            firm_name=firm_name,
            tier=tier,
            status=eff_status,
            max_seats=eff_max_seats,
            used_seats=used_seats,
            mrr_usd=eff_mrr,
            theme_id=eff_theme,
            entitled_modules=eff_mods,
            created_at=ts,
            updated_at=ts,
            is_proprietary=eff_prop,
            trial_ends_at=eff_trial_end,
            pipeline_target_tier=eff_pipeline_tier,
            brand_accent=brand_accent,
            primary_contact_masked=masked_contact,
            region=region,
            notes=notes,
        )
        self._tenants[tenant_id] = rec
        self._append_audit(
            action="TENANT_REGISTERED",
            tenant_id=tenant_id,
            summary=f"Registered {rec.firm_name} on {rec.tier} ({rec.status}, {rec.max_seats} seats)",
            details={
                "tier": rec.tier,
                "status": rec.status,
                "max_seats": rec.max_seats,
                "used_seats": rec.used_seats,
                "mrr_usd_exact": f"{rec.mrr_usd:.2f}",
                "is_proprietary": rec.is_proprietary,
            },
            now_utc=now,
        )
        self._persist_if_configured()
        return rec

    # ------------------------------------------------------------------ Wave 49: Seat lifecycle (issue/rotate/revoke/expire)
    def _seat_store(self) -> Dict[str, Dict[str, Any]]:
        if not hasattr(self, "_managed_seats"):
            self._managed_seats: Dict[str, Dict[str, Any]] = {}
        return self._managed_seats

    @staticmethod
    def _seat_token_hash(tenant_id: str, seat_id: str, raw_token: str) -> str:
        if not isinstance(raw_token, str) or len(raw_token.strip()) < 12 or len(raw_token) > 256:
            raise ValueError("raw_token must be 12..256 chars")
        return hashlib.sha256(f"apex-acp-seat-v1:{tenant_id}:{seat_id}:{raw_token}".encode("utf-8")).hexdigest()

    def issue_seat(
        self,
        tenant_id: str,
        *,
        seat_id: str,
        user_id: str,
        role: str,
        raw_token: str,
        expires_at: Optional[str] = None,
        actor_role: str = "SUPER_ADMIN",
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Issue a commercial seat (stores ONLY hashed digest + 16-hex fingerprint, never the raw token)."""
        for_viewer_guard(actor_role)
        tenant = self.get_tenant(tenant_id)
        if tenant.status not in {"ACTIVE", "TRIAL"}:
            raise ValueError(f"Cannot issue seat for {tenant.status} tenant {tenant_id!r}")
        if role not in {"LICENSED_TENANT_ADMIN", "LICENSED_PRO_TRADER", "VIEWER"}:
            raise ValueError(f"Unsupported commercial seat role: {role!r}")
        if not isinstance(seat_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{1,63}", seat_id):
            raise ValueError(f"Invalid seat_id: {seat_id!r}")
        assert_no_secrets({"user_id": user_id})
        now = _utc_now(now_utc)
        self.expire_seats(now_utc=now, actor_role=actor_role)
        seats = self._seat_store()
        key = f"{tenant_id}:{seat_id}"
        if key in seats:
            raise ValueError(f"Seat already exists: {seat_id!r}")
        active_count = sum(1 for s in seats.values() if s["tenant_id"] == tenant_id and s["status"] == "ACTIVE")
        if active_count >= tenant.max_seats:
            raise ValueError(f"SEAT_CAP_EXCEEDED: tenant {tenant_id!r} at {tenant.max_seats} active seats")
        if expires_at is not None:
            exp_dt = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            if exp_dt <= now:
                raise ValueError("expires_at must be in the future")
        token_hash = self._seat_token_hash(tenant_id, seat_id, raw_token)
        fp = fingerprint_session_token(raw_token)
        rec = {
            "seat_id": seat_id,
            "tenant_id": tenant_id,
            "tier": tenant.tier,
            "masked_user_id": mask_user_identifier(user_id),
            "role": role,
            "token_fingerprint": fp,
            "token_hash": token_hash,
            "status": "ACTIVE",
            "issued_at": _iso_utc(now),
            "expires_at": expires_at,
            "rotation_count": 0,
            "rotated_at": None,
            "revoked_at": None,
            "revocation_reason": None,
        }
        seats[key] = rec
        self._append_audit(
            action="SEAT_ISSUED",
            tenant_id=tenant_id,
            summary=f"Issued seat {seat_id} ({role}) fp={fp}",
            details={"seat_id": seat_id, "role": role, "token_fingerprint": fp, "expires_at": expires_at},
            now_utc=now,
        )
        return {k: v for k, v in rec.items() if k != "token_hash"}

    def rotate_seat(
        self,
        tenant_id: str,
        *,
        seat_id: str,
        new_raw_token: str,
        expires_at: Optional[str] = None,
        actor_role: str = "SUPER_ADMIN",
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        for_viewer_guard(actor_role)
        now = _utc_now(now_utc)
        self.expire_seats(now_utc=now, actor_role=actor_role)
        seats = self._seat_store()
        key = f"{tenant_id}:{seat_id}"
        rec = seats.get(key)
        if rec is None:
            raise KeyError(f"Unknown seat: {seat_id!r}")
        if rec["status"] != "ACTIVE":
            raise ValueError(f"Cannot rotate {rec['status']} seat {seat_id!r}")
        new_hash = self._seat_token_hash(tenant_id, seat_id, new_raw_token)
        if hmac.compare_digest(rec["token_hash"], new_hash):
            raise ValueError("Rotated seat token must differ from active token")
        new_fp = fingerprint_session_token(new_raw_token)
        if expires_at is not None:
            exp_dt = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            if exp_dt <= now:
                raise ValueError("expires_at must be in the future")
            rec["expires_at"] = expires_at
        rec["token_hash"] = new_hash
        rec["token_fingerprint"] = new_fp
        rec["rotation_count"] += 1
        rec["rotated_at"] = _iso_utc(now)
        self._append_audit(
            action="SEAT_ROTATED",
            tenant_id=tenant_id,
            summary=f"Rotated seat {seat_id} (rotation #{rec['rotation_count']}) fp={new_fp}",
            details={"seat_id": seat_id, "rotation_count": rec["rotation_count"], "token_fingerprint": new_fp},
            now_utc=now,
        )
        return {k: v for k, v in rec.items() if k != "token_hash"}

    def revoke_seat(
        self,
        tenant_id: str,
        *,
        seat_id: str,
        reason: str = "admin_revoked",
        actor_role: str = "SUPER_ADMIN",
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        for_viewer_guard(actor_role)
        assert_no_secrets({"reason": reason})
        now = _utc_now(now_utc)
        seats = self._seat_store()
        key = f"{tenant_id}:{seat_id}"
        rec = seats.get(key)
        if rec is None:
            raise KeyError(f"Unknown seat: {seat_id!r}")
        rec["status"] = "REVOKED"
        rec["revoked_at"] = _iso_utc(now)
        rec["revocation_reason"] = reason.strip()[:120]
        self._append_audit(
            action="SEAT_REVOKED",
            tenant_id=tenant_id,
            summary=f"Revoked seat {seat_id} ({rec['revocation_reason']})",
            details={"seat_id": seat_id, "reason": rec["revocation_reason"], "token_fingerprint": rec["token_fingerprint"]},
            now_utc=now,
        )
        return {k: v for k, v in rec.items() if k != "token_hash"}

    def expire_seats(
        self,
        *,
        now_utc: Optional[datetime] = None,
        actor_role: str = "SUPER_ADMIN",
    ) -> List[str]:
        for_viewer_guard(actor_role)
        now = _utc_now(now_utc)
        expired: List[str] = []
        for rec in self._seat_store().values():
            if rec["status"] != "ACTIVE" or not rec.get("expires_at"):
                continue
            exp_dt = datetime.fromisoformat(str(rec["expires_at"]).replace("Z", "+00:00"))
            if now >= exp_dt:
                rec["status"] = "EXPIRED"
                expired.append(rec["seat_id"])
                self._append_audit(
                    action="SEAT_EXPIRED",
                    tenant_id=rec["tenant_id"],
                    summary=f"Expired seat {rec['seat_id']} (ttl reached)",
                    details={"seat_id": rec["seat_id"], "expires_at": rec["expires_at"]},
                    now_utc=now,
                )
        return sorted(expired)

    def verify_seat_token(
        self,
        tenant_id: str,
        *,
        seat_id: str,
        raw_token: str,
        now_utc: Optional[datetime] = None,
    ) -> Tuple[bool, str]:
        tenant = self._tenants.get(tenant_id)
        if tenant is None or tenant.status not in {"ACTIVE", "TRIAL"}:
            return False, "tenant_inactive"
        rec = self._seat_store().get(f"{tenant_id}:{seat_id}")
        if rec is None:
            return False, "seat_unknown"
        if rec["status"] == "REVOKED":
            return False, "seat_revoked"
        now = _utc_now(now_utc)
        if rec["status"] == "EXPIRED":
            return False, "seat_expired"
        if rec.get("expires_at"):
            exp_dt = datetime.fromisoformat(str(rec["expires_at"]).replace("Z", "+00:00"))
            if now >= exp_dt:
                return False, "seat_expired"
        try:
            cand = self._seat_token_hash(tenant_id, seat_id, raw_token)
        except ValueError:
            return False, "invalid_token"
        if not hmac.compare_digest(rec["token_hash"], cand):
            return False, "token_mismatch"
        return True, "ok"

    def update_tenant_status(
        self,
        tenant_id: str,
        new_status: str,
        *,
        reason: str = "",
        actor_role: str = "SUPER_ADMIN",
        now_utc: Optional[datetime] = None,
    ) -> TenantRecord:
        for_viewer_guard(actor_role)
        cur = self.get_tenant(tenant_id)
        if new_status not in _VALID_STATUS_SET:
            raise ValueError(f"Unknown tenant status: {new_status!r}")
        clean_reason = refuse_raw_secret(reason, field_name="reason").strip()
        if cur.status == "REVOKED" and new_status != "REVOKED":
            raise ValueError("REVOKED_TENANT_TERMINAL: revoked tenants cannot be reactivated")

        now = _utc_now(now_utc)
        ts = _iso_utc(now)
        updated = dataclasses.replace(cur, status=new_status, updated_at=ts)
        self._tenants[tenant_id] = updated

        # Cascade session lockdown on suspension or revocation.
        if new_status in {"SUSPENDED", "REVOKED"}:
            sess_state = "REVOKED" if new_status == "REVOKED" else "LOCKED"
            for skey, sess in list(self._sessions.items()):
                if sess.tenant_id == tenant_id:
                    self._sessions[skey] = dataclasses.replace(sess, status=sess_state)

        self._append_audit(
            action="TENANT_STATUS_CHANGED",
            tenant_id=tenant_id,
            summary=f"Status transition {cur.status} -> {new_status}" + (f": {clean_reason}" if clean_reason else ""),
            details={
                "old_status": cur.status,
                "new_status": new_status,
                "reason": clean_reason,
            },
            now_utc=now,
        )
        self._persist_if_configured()
        return updated

    def change_tenant_tier(
        self,
        tenant_id: str,
        new_tier: str,
        *,
        preserve_custom_theme: bool = True,
        actor_role: str = "SUPER_ADMIN",
        now_utc: Optional[datetime] = None,
    ) -> TenantRecord:
        for_viewer_guard(actor_role)
        cur = self.get_tenant(tenant_id)
        if cur.status == "REVOKED":
            raise ValueError("REVOKED_TENANT_TERMINAL: cannot change tier of a revoked tenant")
        if new_tier not in TIER_CATALOG:
            raise ValueError(f"Unknown tier: {new_tier!r}")
        spec = TIER_CATALOG[new_tier]
        new_max_seats = int(spec["max_seats"])
        if cur.used_seats > new_max_seats:
            raise ValueError(
                f"SEAT_CAP_EXCEEDED_ON_DOWNGRADE: tenant uses {cur.used_seats} seats but {new_tier} allows {new_max_seats}"
            )

        now = _utc_now(now_utc)
        ts = _iso_utc(now)
        new_status = cur.status
        new_trial_end = cur.trial_ends_at
        new_pipeline = cur.pipeline_target_tier
        if cur.status == "TRIAL" and not spec.get("is_trial", False):
            new_status = "ACTIVE"
            new_trial_end = None
            new_pipeline = None
        elif spec.get("is_trial", False) and new_status == "ACTIVE":
            new_status = "TRIAL"
            new_trial_end = _iso_utc(now + timedelta(days=int(spec.get("trial_days", 14))))
            new_pipeline = str(spec.get("default_upgrade_tier", "PRO_TRADER"))

        new_theme = cur.theme_id if preserve_custom_theme else str(spec["theme_id"])
        updated = dataclasses.replace(
            cur,
            tier=new_tier,
            status=new_status,
            max_seats=new_max_seats,
            mrr_usd=_quantize_usd(spec["mrr_usd"]),
            theme_id=new_theme,
            entitled_modules=tuple(spec["entitled_modules"]),
            is_proprietary=bool(spec.get("is_internal", False)),
            trial_ends_at=new_trial_end,
            pipeline_target_tier=new_pipeline,
            updated_at=ts,
        )
        self._tenants[tenant_id] = updated
        self._append_audit(
            action="TENANT_TIER_CHANGED",
            tenant_id=tenant_id,
            summary=f"Tier changed {cur.tier} -> {new_tier} (MRR ${cur.mrr_usd:.2f} -> ${updated.mrr_usd:.2f})",
            details={
                "old_tier": cur.tier,
                "new_tier": new_tier,
                "old_mrr_exact": f"{cur.mrr_usd:.2f}",
                "new_mrr_exact": f"{updated.mrr_usd:.2f}",
                "old_max_seats": cur.max_seats,
                "new_max_seats": updated.max_seats,
                "status": updated.status,
            },
            now_utc=now,
        )
        self._persist_if_configured()
        return updated

    def update_tenant_seats(
        self,
        tenant_id: str,
        *,
        max_seats: Optional[int] = None,
        used_seats: Optional[int] = None,
        actor_role: str = "SUPER_ADMIN",
        now_utc: Optional[datetime] = None,
    ) -> TenantRecord:
        for_viewer_guard(actor_role)
        cur = self.get_tenant(tenant_id)
        if cur.status == "REVOKED":
            raise ValueError("REVOKED_TENANT_TERMINAL: cannot modify seats on a revoked tenant")
        new_max = cur.max_seats if max_seats is None else int(max_seats)
        new_used = cur.used_seats if used_seats is None else int(used_seats)
        now = _utc_now(now_utc)
        updated = dataclasses.replace(
            cur,
            max_seats=new_max,
            used_seats=new_used,
            updated_at=_iso_utc(now),
        )
        self._tenants[tenant_id] = updated
        self._append_audit(
            action="SEAT_CAP_UPDATED",
            tenant_id=tenant_id,
            summary=f"Seats updated ({cur.used_seats}/{cur.max_seats} -> {updated.used_seats}/{updated.max_seats})",
            details={
                "old_used": cur.used_seats,
                "old_max": cur.max_seats,
                "new_used": updated.used_seats,
                "new_max": updated.max_seats,
            },
            now_utc=now,
        )
        self._persist_if_configured()
        return updated

    def record_user_activity(
        self,
        *,
        tenant_id: str,
        user_id: str,
        role: str,
        raw_token: Optional[str] = None,
        token_fingerprint: Optional[str] = None,
        event_type: str = "ROUTE_HIT",
        route: str = "/v2/terminal",
        workspace: str = "terminal",
        http_status: int = 200,
        detail: str = "",
        seat_already_allocated: bool = False,
        now_utc: Optional[datetime] = None,
    ) -> UsageTelemetryEvent:
        """Track licensed user session activity, hashing any token to a 16-hex fingerprint and refusing secrets."""
        tenant = self.get_tenant(tenant_id)
        if role not in _VALID_ROLE_SET:
            raise ValueError(f"Invalid user role: {role!r}")
        if event_type not in _VALID_EVENT_TYPE_SET:
            raise ValueError(f"Invalid event_type: {event_type!r}")

        # Refuse any raw secrets in ALL input parameters before touching state.
        masked_uid = mask_user_identifier(user_id)
        clean_route = _sanitize_route(route)
        clean_ws = refuse_raw_secret(workspace, field_name="workspace").strip() or "terminal"
        clean_detail = refuse_raw_secret(detail, field_name="detail").strip()[:200]

        if raw_token is not None:
            fp = fingerprint_session_token(raw_token, salt=self._fingerprint_salt)
        elif token_fingerprint is not None:
            refuse_raw_secret(token_fingerprint, field_name="token_fingerprint")
            if not _HEX16_RE.fullmatch(token_fingerprint):
                raise ValueError("token_fingerprint must be 16 lowercase hex characters")
            fp = token_fingerprint
        else:
            fp = fingerprint_session_token(f"{tenant_id}:{masked_uid}", salt=self._fingerprint_salt)

        now = _utc_now(now_utc)
        ts = _iso_utc(now)
        is_anomaly = (
            event_type in _ANOMALY_EVENT_TYPES
            or http_status in {401, 403, 429}
            or tenant.status in {"SUSPENDED", "REVOKED"}
        )

        skey = f"{tenant_id}:{fp}"
        existing = self._sessions.get(skey)
        if existing is None and not is_anomaly:
            # Enforce seat cap when onboarding a new distinct active seat.
            active_fps = [
                s.token_fingerprint
                for s in self._sessions.values()
                if s.tenant_id == tenant_id and s.status not in {"REVOKED", "LOCKED"}
            ]
            occupied = len(active_fps) if seat_already_allocated else max(tenant.used_seats, len(active_fps))
            if occupied >= tenant.max_seats:
                raise ValueError(
                    f"SEAT_CAP_EXCEEDED: tenant {tenant_id!r} has reached max_seats={tenant.max_seats}"
                )
            new_used = max(tenant.used_seats, len(active_fps) + 1)
            if new_used != tenant.used_seats:
                self._tenants[tenant_id] = dataclasses.replace(tenant, used_seats=new_used, updated_at=ts)
                tenant = self._tenants[tenant_id]

        ev_id = f"ev-{len(self._events) + 1:06d}-{fp[:6]}"
        event = UsageTelemetryEvent(
            event_id=ev_id,
            timestamp=ts,
            tenant_id=tenant_id,
            masked_user_id=masked_uid,
            role=role,
            token_fingerprint=fp,
            event_type=event_type,
            route=clean_route,
            workspace=clean_ws,
            http_status=http_status,
            is_anomaly=is_anomaly,
            detail=clean_detail,
        )
        self._events.append(event)

        # Update or initialize the aggregated LicensedUserSession view.
        export_inc = 1 if event_type in _EXPORT_EVENT_TYPES else 0
        anom_inc = 1 if is_anomaly else 0
        if tenant.status == "REVOKED":
            sess_status = "REVOKED"
        elif tenant.status == "SUSPENDED":
            sess_status = "LOCKED"
        elif event_type == "RATE_LIMIT" or http_status == 429:
            sess_status = "RATE_LIMITED"
        else:
            sess_status = "ONLINE"

        if existing is None:
            routes = (clean_route,)
            sess = LicensedUserSession(
                session_id=f"sess-{tenant_id}-{fp[:8]}",
                tenant_id=tenant_id,
                masked_user_id=masked_uid,
                role=role,
                token_fingerprint=fp,
                active_workspace=clean_ws,
                last_seen_at=ts,
                requests_24h=1,
                exports_24h=export_inc,
                anomalies_24h=anom_inc,
                top_routes=routes,
                status=sess_status,
            )
        else:
            routes_list = list(existing.top_routes)
            if clean_route in routes_list:
                routes_list.remove(clean_route)
            routes_list.insert(0, clean_route)
            sess = dataclasses.replace(
                existing,
                active_workspace=clean_ws,
                last_seen_at=ts,
                requests_24h=existing.requests_24h + 1,
                exports_24h=existing.exports_24h + export_inc,
                anomalies_24h=existing.anomalies_24h + anom_inc,
                top_routes=tuple(routes_list[:6]),
                status=sess_status,
            )
        self._sessions[skey] = sess

        if is_anomaly:
            self._append_audit(
                action="SECURITY_ANOMALY_FLAGGED",
                tenant_id=tenant_id,
                summary=f"{event_type} (HTTP {http_status}) on {clean_route} by {masked_uid}",
                details={
                    "event_id": ev_id,
                    "event_type": event_type,
                    "route": clean_route,
                    "http_status": http_status,
                    "token_fingerprint": fp,
                },
                now_utc=now,
            )

        self._persist_if_configured()
        return event


# --------------------------------------------------------------------------- Sample Demo Registry Builder
def build_sample_demo_registry(now_utc: Optional[datetime] = None) -> AdminRegistryStore:
    """Create a realistic, explicitly labeled DEMO_PREVIEW_SAMPLE multi-tenant registry.

    Includes 1 APEX Proprietary Main Desk + 5 realistic sample licensees across
    Exchange Partner (Intafaced), Hedge Fund, Family Office, Pro Trader, and 14-Day Trial cohorts.
    """
    now = _utc_now(now_utc or datetime(2026, 11, 22, 9, 0, 0, tzinfo=timezone.utc))
    store = AdminRegistryStore(state_dir=None, mode=MODE_DEMO_PREVIEW)

    # 1. APEX Proprietary Main Desk (internal, $0 external MRR)
    store.register_tenant(
        tenant_id="apex-prop-desk",
        firm_name="APEX Proprietary Main Desk",
        tier="PROPRIETARY_DESK",
        status="ACTIVE",
        max_seats=25,
        used_seats=6,
        theme_id="obsidian-acid",
        is_proprietary=True,
        primary_contact="founder@apex-desk.local",
        region="ap-northeast-1",
        notes="Internal founder proprietary book & central-book governance desk.",
        now_utc=now - timedelta(days=120),
    )

    # 2. Exchange Partner (Intafaced Exchange Liquidity Ops) — $15,000/mo, 100 seats
    store.register_tenant(
        tenant_id="intafaced-exchange",
        firm_name="Intafaced Exchange Liquidity Ops",
        tier="EXCHANGE_PARTNER",
        status="ACTIVE",
        max_seats=100,
        used_seats=64,
        theme_id="obsidian-acid",
        primary_contact="liquidity-ops@intafaced.exchange",
        region="ap-southeast-1",
        notes="Flagship exchange partner running Intafaced House MM & Market Surveillance suite.",
        now_utc=now - timedelta(days=75),
    )

    # 3. Hedge Fund (Kestrel Systematic Quant LP) — $7,500/mo, 25 seats
    store.register_tenant(
        tenant_id="kestrel-quant-hf",
        firm_name="Kestrel Systematic Quant LP",
        tier="HEDGE_FUND",
        status="ACTIVE",
        max_seats=25,
        used_seats=22,
        theme_id="midnight-cyan",
        primary_contact="cto@kestrelquant.fund",
        region="us-east-1",
        notes="Multi-strategy perp basis & statistical arbitrage fund; approaching seat expansion.",
        now_utc=now - timedelta(days=52),
    )

    # 4. Family Office (Helvetia Private Family Office) — $2,500/mo, 10 seats
    store.register_tenant(
        tenant_id="helvetia-fo",
        firm_name="Helvetia Private Family Office",
        tier="FAMILY_OFFICE",
        status="ACTIVE",
        max_seats=10,
        used_seats=7,
        theme_id="institutional-slate",
        primary_contact="cio@helvetia-fo.ch",
        region="eu-central-1",
        notes="Zurich digital-asset treasury & verified ZK solvency / DDQ reporting suite.",
        now_utc=now - timedelta(days=34),
    )

    # 5. Pro Trader (Vektor Independent Desk) — $299/mo, 1 seat
    store.register_tenant(
        tenant_id="vektor-pro-01",
        firm_name="Vektor Independent Desk",
        tier="PRO_TRADER",
        status="ACTIVE",
        max_seats=1,
        used_seats=1,
        theme_id="bloomberg-amber",
        primary_contact="desk@vektor-trader.io",
        region="eu-west-2",
        notes="Independent systematic perp & funding-carry operator.",
        now_utc=now - timedelta(days=19),
    )

    # 6. 14-Day Trial Cohort (Meridian Digital Capital) — $0 realized, $7,500 pipeline
    store.register_tenant(
        tenant_id="meridian-trial",
        firm_name="Meridian Digital Capital (Trial)",
        tier="TRIAL_14D",
        status="TRIAL",
        max_seats=2,
        used_seats=2,
        theme_id="midnight-cyan",
        trial_ends_at=_iso_utc(now + timedelta(days=5)),
        pipeline_target_tier="HEDGE_FUND",
        primary_contact="eval@meridiancap.io",
        region="ap-northeast-1",
        notes="14-day Hedge Fund evaluation; active Sim Studio & War Room benchmarking.",
        now_utc=now - timedelta(days=9),
    )

    # Seed representative masked user sessions & telemetry events (zero raw secrets)
    demo_events = [
        # APEX Proprietary Desk
        ("apex-prop-desk", "owner-founder-01", "SUPER_ADMIN", "demo-tok-apex-owner-1", "ROUTE_HIT", "/v2/admin", "admin", 200, "Super-admin telemetry check", 3),
        ("apex-prop-desk", "owner-founder-01", "SUPER_ADMIN", "demo-tok-apex-owner-1", "ROUTE_HIT", "/v2/war-room", "war_room", 200, "Go-live 10-gate review", 9),
        ("apex-prop-desk", "apex-risk-lead", "SUPER_ADMIN", "demo-tok-apex-risk-2", "DDQ_EXPORT", "/api/ddq/export", "investor", 200, "Quarterly DDQ snapshot exported", 26),
        # Intafaced Exchange Partner
        ("intafaced-exchange", "ifx-mm-head@intafaced.exchange", "LICENSED_TENANT_ADMIN", "demo-tok-ifx-admin-1", "ROUTE_HIT", "/v2/intafaced-mm", "arb", 200, "Avellaneda-Stoikov spread calibration", 2),
        ("intafaced-exchange", "ifx-mm-head@intafaced.exchange", "LICENSED_TENANT_ADMIN", "demo-tok-ifx-admin-1", "ROUTE_HIT", "/v2/surveillance", "desk", 200, "Wash-trade & spoofing radar active", 7),
        ("intafaced-exchange", "ifx-mm-head@intafaced.exchange", "LICENSED_TENANT_ADMIN", "demo-tok-ifx-admin-1", "DDQ_EXPORT", "/api/ddq/export", "investor", 200, "Exchange partner compliance pack", 31),
        ("intafaced-exchange", "ifx-desk-ops-14", "LICENSED_PRO_TRADER", "demo-tok-ifx-ops-14", "ROUTE_HIT", "/v2/terminal", "terminal", 200, "Multi-venue orderbook depth view", 5),
        # Kestrel Hedge Fund
        ("kestrel-quant-hf", "pm-alpha@kestrelquant.fund", "LICENSED_TENANT_ADMIN", "demo-tok-kestrel-pm-1", "ROUTE_HIT", "/v2/sim-studio", "sim_studio", 200, "Crash-3x liquidation stress sweep", 4),
        ("kestrel-quant-hf", "pm-alpha@kestrelquant.fund", "LICENSED_TENANT_ADMIN", "demo-tok-kestrel-pm-1", "ROUTE_HIT", "/v2/alpha-factory", "desk", 200, "CSCV PBO validation check", 14),
        ("kestrel-quant-hf", "lp-alloc-08@endowment.org", "LP_READ_ONLY_VIEWER", "demo-tok-kestrel-lp-8", "TEARSHEET_EXPORT", "/api/tearsheet", "investor", 200, "Read-only LP tearsheet PDF export", 42),
        # Helvetia Family Office
        ("helvetia-fo", "cio@helvetia-fo.ch", "LICENSED_TENANT_ADMIN", "demo-tok-helvetia-cio", "TEARSHEET_EXPORT", "/api/tearsheet", "investor", 200, "Board committee monthly tearsheet", 18),
        ("helvetia-fo", "cio@helvetia-fo.ch", "LICENSED_TENANT_ADMIN", "demo-tok-helvetia-cio", "ROUTE_HIT", "/v2/zk-solvency", "investor", 200, "Verified solvency proof audit", 39),
        ("helvetia-fo", "trustee-view-02", "LP_READ_ONLY_VIEWER", "demo-tok-helvetia-lp", "ROUTE_HIT", "/v2/investor", "investor", 200, "Read-only NAV overview", 65),
        # Vektor Pro Trader
        ("vektor-pro-01", "vektor-desk-01", "LICENSED_PRO_TRADER", "demo-tok-vektor-pro-1", "ROUTE_HIT", "/v2/terminal", "terminal", 200, "Live perp chart & funding spread monitor", 6),
        ("vektor-pro-01", "vektor-desk-01", "LICENSED_PRO_TRADER", "demo-tok-vektor-pro-1", "ROUTE_HIT", "/v2/cockpit", "cockpit", 200, "Venue health & slippage gauge", 22),
        # Meridian 14D Trial (+ 1 fail-closed 403 security anomaly demonstration)
        ("meridian-trial", "eval-quant@meridiancap.io", "LICENSED_TENANT_ADMIN", "demo-tok-meridian-1", "ROUTE_HIT", "/v2/sim-studio", "sim_studio", 200, "Capital scaling what-if preview", 11),
        ("meridian-trial", "eval-quant@meridiancap.io", "LICENSED_TENANT_ADMIN", "demo-tok-meridian-1", "AUTH_403", "/api/admin/control-plane", "terminal", 403, "Blocked non-owner access to Super-Admin route (SUPER_ADMIN_ONLY)", 19),
    ]

    for tid, uid, role, tok, ev_type, route, ws, code, detail, mins_ago in demo_events:
        store.record_user_activity(
            tenant_id=tid,
            user_id=uid,
            role=role,
            raw_token=tok,
            event_type=ev_type,
            route=route,
            workspace=ws,
            http_status=code,
            detail=detail,
            seat_already_allocated=True,
            now_utc=now - timedelta(minutes=mins_ago),
        )

    return store


# --------------------------------------------------------------------------- Dashboard Payload Aggregator
def _compute_tenant_health(
    tenant: TenantRecord,
    *,
    actions_24h: int,
    anomalies_24h: int,
    now: datetime,
) -> Tuple[int, List[str], bool]:
    """Deterministically score tenant health (0..100), risk flags, and churn risk."""
    flags: List[str] = []
    if tenant.status == "REVOKED":
        return 0, ["ACCESS_REVOKED"], False
    if tenant.status == "SUSPENDED":
        return 25, ["ACCOUNT_SUSPENDED"], True

    score = 88 if tenant.status == "TRIAL" else 100
    seat_ratio = (tenant.used_seats / tenant.max_seats) if tenant.max_seats > 0 else 0.0

    if not tenant.is_proprietary and tenant.status == "ACTIVE" and actions_24h == 0:
        score -= 25
        flags.append("LOW_ENGAGEMENT_24H")
    if not tenant.is_proprietary and tenant.max_seats >= 5 and seat_ratio < 0.20:
        score -= 10
        flags.append("UNDERUTILIZED_SEATS")
    if anomalies_24h > 0:
        score -= min(40, 10 * anomalies_24h)
        flags.append(f"SECURITY_ANOMALIES_{anomalies_24h}")
    if seat_ratio >= 0.85 and not tenant.is_proprietary:
        flags.append("SEAT_EXPANSION_READY")
    if tenant.status == "TRIAL" and tenant.trial_ends_at:
        try:
            days_left = (_parse_iso_utc(tenant.trial_ends_at) - now).total_seconds() / 86400.0
            if days_left <= 7.0:
                flags.append("TRIAL_CONVERSION_WINDOW")
        except ValueError:
            pass

    score = max(0, min(100, score))
    churn_risk = (not tenant.is_proprietary) and (
        tenant.status == "SUSPENDED"
        or (tenant.status == "ACTIVE" and (score < 70 or actions_24h == 0))
    )
    return score, flags, churn_risk


def build_admin_dashboard_payload(
    store: Optional[AdminRegistryStore] = None,
    root: Optional[Union[Path, str]] = None,
    *,
    actor_role: str = "SUPER_ADMIN",
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build the owner-only Super-Admin Control Plane JSON-safe dashboard payload.

    Enforces:
      - ``for_viewer_guard(actor_role)`` (raises ``PermissionError("SUPER_ADMIN_ONLY")`` for non-owners).
      - Exact-``Decimal`` MRR / ARR / Trial Pipeline calculations (suspended/revoked/trial/prop excluded from active MRR).
      - Cryptographic SHA-256 audit chain integrity verification.
      - Recursive ``assert_no_secrets`` check and strict RFC-8259 JSON serializability (``allow_nan=False``).
    """
    for_viewer_guard(actor_role)
    _ = root  # Reserved for Sprint 14 non-secret metadata hooks; never touches state/ or secret files.

    now = _utc_now(now_utc)
    reg = store if store is not None else build_sample_demo_registry(now_utc=now)
    tenants = reg.list_tenants()
    sessions = reg.list_sessions()
    events = reg.list_events()
    audit_entries = reg.list_audit_chain()
    chain_ok, chain_status = reg.verify_audit_chain()
    head_hash = audit_entries[-1].entry_hash if audit_entries else GENESIS_AUDIT_HASH

    # Group sessions and events by tenant
    sessions_by_tenant: Dict[str, List[LicensedUserSession]] = {}
    for s in sessions:
        sessions_by_tenant.setdefault(s.tenant_id, []).append(s)

    events_by_tenant: Dict[str, List[UsageTelemetryEvent]] = {}
    for e in events:
        events_by_tenant.setdefault(e.tenant_id, []).append(e)

    # Exact-Decimal revenue & seat aggregation
    total_mrr = ZERO_USD
    trial_pipeline_mrr = ZERO_USD
    active_tenants = 0
    trial_tenants = 0
    suspended_tenants = 0
    revoked_tenants = 0
    proprietary_desks = 0
    active_seats_used = 0
    active_seats_capacity = 0
    total_actions_24h = 0
    total_exports_24h = 0
    total_anomalies = 0
    churn_risk_count = 0

    tier_stats: Dict[str, Dict[str, Any]] = {}
    for tid_key in TIER_ORDER:
        spec = TIER_CATALOG[tid_key]
        tier_stats[tid_key] = {
            "tier_id": tid_key,
            "label": spec["label"],
            "short_label": spec["short_label"],
            "unit_mrr_usd": float(spec["mrr_usd"]),
            "unit_mrr_usd_exact": f"{spec['mrr_usd']:.2f}",
            "max_seats_per_tenant": int(spec["max_seats"]),
            "tenant_count": 0,
            "active_count": 0,
            "seats_used": 0,
            "seats_capacity": 0,
            "_mrr_dec": ZERO_USD,
            "is_internal": bool(spec.get("is_internal", False)),
        }

    tenant_rows: List[Dict[str, Any]] = []
    tenant_name_map: Dict[str, str] = {}

    for t in tenants:
        tenant_name_map[t.tenant_id] = t.firm_name
        t_sessions = sorted(
            sessions_by_tenant.get(t.tenant_id, []),
            key=lambda s: s.last_seen_at,
            reverse=True,
        )
        t_events = events_by_tenant.get(t.tenant_id, [])
        t_actions = sum(s.requests_24h for s in t_sessions)
        t_exports = sum(s.exports_24h for s in t_sessions)
        t_anomalies = sum(1 for e in t_events if e.is_anomaly)

        total_actions_24h += t_actions
        total_exports_24h += t_exports
        total_anomalies += t_anomalies

        if t.is_proprietary:
            proprietary_desks += 1
        elif t.status == "ACTIVE":
            active_tenants += 1
            total_mrr += t.mrr_usd
        elif t.status == "TRIAL":
            trial_tenants += 1
            target = t.pipeline_target_tier or "PRO_TRADER"
            if target in TIER_CATALOG:
                trial_pipeline_mrr += _quantize_usd(TIER_CATALOG[target]["mrr_usd"])
        elif t.status == "SUSPENDED":
            suspended_tenants += 1
        elif t.status == "REVOKED":
            revoked_tenants += 1

        if t.status in {"ACTIVE", "TRIAL"}:
            active_seats_used += t.used_seats
            active_seats_capacity += t.max_seats

        ts_bucket = tier_stats[t.tier]
        ts_bucket["tenant_count"] += 1
        if t.status == "ACTIVE":
            ts_bucket["active_count"] += 1
            if not t.is_proprietary:
                ts_bucket["_mrr_dec"] += t.mrr_usd
        if t.status in {"ACTIVE", "TRIAL"}:
            ts_bucket["seats_used"] += t.used_seats
            ts_bucket["seats_capacity"] += t.max_seats

        health_score, risk_flags, churn_risk = _compute_tenant_health(
            t,
            actions_24h=t_actions,
            anomalies_24h=t_anomalies,
            now=now,
        )
        if churn_risk:
            churn_risk_count += 1

        # Aggregate top routes across sessions
        route_counts: Dict[str, int] = {}
        for ev in t_events:
            route_counts[ev.route] = route_counts.get(ev.route, 0) + 1
        top_routes = [
            r for r, _ in sorted(route_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        ]
        last_active_at = t_sessions[0].last_seen_at if t_sessions else t.updated_at

        eff_active_mrr = t.mrr_usd if (t.status == "ACTIVE" and not t.is_proprietary) else ZERO_USD
        eff_active_arr = (eff_active_mrr * Decimal("12")).quantize(CENT, rounding=ROUND_HALF_UP)

        row = t.to_dict()
        row.update(
            {
                "active_mrr_usd": float(eff_active_mrr),
                "active_mrr_usd_exact": f"{eff_active_mrr:.2f}",
                "active_arr_usd": float(eff_active_arr),
                "active_arr_usd_exact": f"{eff_active_arr:.2f}",
                "seat_utilization_pct": round((t.used_seats / t.max_seats) * 100.0, 1) if t.max_seats else 0.0,
                "actions_24h": t_actions,
                "exports_24h": t_exports,
                "anomalies_24h": t_anomalies,
                "health_score": health_score,
                "risk_flags": risk_flags,
                "churn_risk": churn_risk,
                "last_active_at": last_active_at,
                "top_routes": top_routes,
                "users": [s.to_dict() for s in t_sessions],
                "cli_inspect_snippet": (
                    f"python -m apex.app.admin_control_plane --inspect {t.tenant_id} "
                    f"--tier {t.tier} --status {t.status}"
                ),
            }
        )
        tenant_rows.append(row)

    total_mrr = _quantize_usd(total_mrr)
    total_arr = _quantize_usd(total_mrr * Decimal("12"))
    trial_pipeline_mrr = _quantize_usd(trial_pipeline_mrr)
    seat_util_pct = (
        round((active_seats_used / active_seats_capacity) * 100.0, 1)
        if active_seats_capacity > 0
        else 0.0
    )

    tier_breakdown_out: List[Dict[str, Any]] = []
    for tid_key in TIER_ORDER:
        b = tier_stats[tid_key]
        mrr_dec: Decimal = b.pop("_mrr_dec")
        mrr_dec = _quantize_usd(mrr_dec)
        share_pct = round(float(mrr_dec / total_mrr * Decimal("100")), 1) if total_mrr > ZERO_USD else 0.0
        b["mrr_usd"] = float(mrr_dec)
        b["mrr_usd_exact"] = f"{mrr_dec:.2f}"
        b["mrr_share_pct"] = share_pct
        tier_breakdown_out.append(b)

    # Sort sessions newest first and attach firm_name
    live_sessions_out: List[Dict[str, Any]] = []
    for s in sorted(sessions, key=lambda item: item.last_seen_at, reverse=True):
        sd = s.to_dict()
        sd["firm_name"] = tenant_name_map.get(s.tenant_id, s.tenant_id)
        live_sessions_out.append(sd)

    anomalies_out: List[Dict[str, Any]] = []
    for ev in sorted((e for e in events if e.is_anomaly), key=lambda item: item.timestamp, reverse=True):
        ed = ev.to_dict()
        ed["firm_name"] = tenant_name_map.get(ev.tenant_id, ev.tenant_id)
        anomalies_out.append(ed)

    audit_out = [entry.to_dict() for entry in audit_entries]

    demo_banner = (
        "DEMO PREVIEW SAMPLE · Representative multi-tenant portfolio shown because no live commercial "
        "registry is loaded yet. Zero real client credentials or mainnet state accessed."
        if reg.mode == MODE_DEMO_PREVIEW
        else "LIVE REGISTRY · Owner-only multi-tenant control plane. Zero raw secrets stored."
    )

    snapshot = AdminControlPlaneSnapshot(
        schema_version=SCHEMA_VERSION,
        generated_at=_iso_utc(now),
        owner_only=True,
        mode=reg.mode,
        demo_banner=demo_banner,
        audit_chain_verified=chain_ok,
        audit_chain_status=chain_status,
        audit_chain_head_hash=head_hash,
        total_mrr_usd=total_mrr,
        total_arr_usd=total_arr,
        trial_pipeline_mrr_usd=trial_pipeline_mrr,
        total_tenants=len(tenants),
        active_tenants=active_tenants,
        trial_tenants=trial_tenants,
        suspended_tenants=suspended_tenants,
        revoked_tenants=revoked_tenants,
        proprietary_desks=proprietary_desks,
        active_seats_used=active_seats_used,
        active_seats_capacity=active_seats_capacity,
        seat_utilization_pct=seat_util_pct,
        actions_24h=total_actions_24h,
        exports_24h=total_exports_24h,
        security_anomaly_count=total_anomalies,
        churn_risk_count=churn_risk_count,
        tier_breakdown=tuple(tier_breakdown_out),
        tenants=tuple(tenant_rows),
        live_sessions=tuple(live_sessions_out),
        security_anomalies=tuple(anomalies_out),
        audit_chain=tuple(audit_out),
    )

    payload = snapshot.to_dict()
    # Final defense-in-depth strict JSON verification (allow_nan=False)
    json.dumps(payload, allow_nan=False)
    return payload
