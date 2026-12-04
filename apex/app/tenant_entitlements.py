"""Offline tenant licensing and export-safe institutional evidence."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from enum import StrEnum
from pathlib import Path

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
ENTITLEMENT_SCHEMA = "apex.tenant_entitlements.v1"
AUDIT_PACK_SCHEMA = "apex.audit_pack.v1"

_PRO_MODULES = frozenset({
    "terminal_core", "bloomberg_command_bar", "sim_studio_sor", "venue_connectivity_hub",
})
_PROP_MODULES = _PRO_MODULES | {
    "war_room_bunker", "carry_margin_defense", "arb_telemetry_router", "oev_oracle_radar", "duckdb_data_lake",
}
_NON_VIEWER_MODULES = frozenset({"white_label_studio", "multi_venue_oms_spine", "portfolio_crossing_router"})
LICENSABLE_MODULES = _PROP_MODULES | _NON_VIEWER_MODULES | {"replay_causality_certifier", "audit_certificate_pack"}
OWNER_ONLY_MODULES = frozenset({
    "apex_prop_mainnet", "apex_mev_keys", "apex_live_oms_switches", "apex_admin_control_plane",
    "apex_internal_alpha_weights", "intafaced_builder_private_keys",
})
_STATUSES = frozenset({"ACTIVE", "TRIAL", "SUSPENDED", "REVOKED"})
_TENANT_ID = re.compile(r"[a-z0-9][a-z0-9_-]{2,47}")
_WINDOWS_DEVICE = re.compile(r"con|prn|aux|nul|com[1-9]|lpt[1-9]")
_COLOR = re.compile(r"#[0-9a-fA-F]{6}")
_THEME_PRESET = re.compile(r"[a-zA-Z0-9_-]+")
_UNSAFE_BRAND = re.compile(
    r"[<>\\;{}]|//|https?\s*:|javascript\s*:|data\s*:|url\s*\(|expression\s*\(|@import|0x[0-9a-f]{40}",
    re.IGNORECASE,
)
_ADDRESS = re.compile(r"0x[0-9a-f]{40}", re.IGNORECASE)
_PRIVATE_HASH = re.compile(r"[0-9a-fA-F]{64}")
_CREDENTIAL = re.compile(
    r"\b(?:Bearer\s+\S+|(?:private[_-]?key|api[_-]?(?:key|secret)|mnemonic|seed)\s*[:=]\s*\S+)"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:sk-|gh[pousr]_)[a-z0-9_-]{12,}|\bAKIA[0-9A-Z]{16}",
    re.IGNORECASE,
)
_DIGEST = re.compile(r"[0-9a-fA-F]+")
_SHA12 = re.compile(r"(?:[0-9a-f]{12})?")
_EMAIL = re.compile(r"\S*@\S*")
_KEY_PATH_SEGMENT = re.compile(r"[a-zA-Z0-9_-]+")
# Match common separator and case variants of forbidden field names.
_FORBIDDEN_KEYS = frozenset({
    "privatekey", "privkey", "secret", "seed", "mnemonic", "apisecret", "mevkey",
    "mainnetarmed", "customerorders", "customerfunds", "apikey", "bearertoken", "password",
})
_ZERO_USD = Decimal("0.00")
_BILLING_FIELDS = frozenset({"mrr_usd", "arr_usd", "seat_utilization_pct"})
_AUDIT_COUNTS = frozenset({"security_checks_passed", "security_checks_total", "ledger_entries", "seats_licensed", "seats_active"})
_AUDIT_CONTROLS = ("security_audit_passed", "ledger_chain_ok", "three_plane_isolated")
_AUDIT_FLAGS = frozenset(_AUDIT_CONTROLS) | {"custom_venue_branding", "sla_included", "owner_only_isolated"}
_AUDIT_FIELDS = _AUDIT_COUNTS | _AUDIT_FLAGS | {
    "schema", "generated_ms", "tenant_id", "firm_name", "tier", "status", "billing", "entitled_modules",
    "causality_proofs", "data_catalog_sha12", "compliance_verdict",
}


class LicenseTier(StrEnum):
    PRO_TRADER = "PRO_TRADER"
    PROP_DESK = "PROP_DESK"
    HEDGE_FUND_ENTERPRISE = "HEDGE_FUND_ENTERPRISE"
    EXCHANGE_WHITE_LABEL = "EXCHANGE_WHITE_LABEL"


class Role(StrEnum):
    OWNER = "OWNER"
    LICENSED_TENANT_ADMIN = "LICENSED_TENANT_ADMIN"
    LICENSED_PRO_TRADER = "LICENSED_PRO_TRADER"
    VIEWER = "VIEWER"


_VALID_ROLES = frozenset(Role)


@dataclass(frozen=True)
class _TierTerms:
    monthly_usd: Decimal
    max_seats: int
    modules: frozenset[str]
    custom_venue_branding: bool = False
    sla_included: bool = False


_TIERS = {
    LicenseTier.PRO_TRADER: _TierTerms(Decimal("2500.00"), 3, _PRO_MODULES),
    LicenseTier.PROP_DESK: _TierTerms(Decimal("7500.00"), 15, _PROP_MODULES),
    LicenseTier.HEDGE_FUND_ENTERPRISE: _TierTerms(Decimal("15000.00"), 50, LICENSABLE_MODULES),
    LicenseTier.EXCHANGE_WHITE_LABEL: _TierTerms(Decimal("25000.00"), 200, LICENSABLE_MODULES, True, True),
}


class TenantIsolationError(ValueError):
    """A tenant export or path attempted to cross an isolation boundary."""


def _validate_tenant_id(tenant_id: str) -> None:
    if not isinstance(tenant_id, str) or not _TENANT_ID.fullmatch(tenant_id) or _WINDOWS_DEVICE.fullmatch(tenant_id):
        raise TenantIsolationError("invalid tenant_id")


def _nonnegative_int(value: int, field: str) -> None:
    if type(value) is not int or value < 0:
        raise ValueError(f"{field} must be a nonnegative integer")


def _display_label(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or not value.strip().isprintable():
        raise ValueError(f"invalid {field}")
    return value.strip()


def _string_set(values: Iterable[str], field: str) -> frozenset[str]:
    if isinstance(values, (str, bytes, Mapping)) or not isinstance(values, Iterable):
        raise ValueError(f"{field} must be a collection of strings")
    result = set()
    for value in values:
        if _display_label(value, field) != value:
            raise ValueError(f"invalid {field} identifier")
        result.add(value)
    return frozenset(result)


def _price(value: Decimal | int | str) -> Decimal:
    field = "monthly_price_override_usd"
    if type(value) not in (Decimal, int, str):
        raise ValueError(f"{field} must be an exact decimal")
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise ValueError(f"{field} must be an exact decimal") from None
    if not amount.is_finite() or amount < 0:
        raise ValueError(f"{field} must be finite and nonnegative")
    # Bound fixed-point export size and arithmetic for untrusted scientific notation.
    if amount.adjusted() > 63 or amount.as_tuple().exponent < -64:
        raise ValueError(f"{field} exceeds the supported precision")
    return _ZERO_USD if amount.is_zero() else amount


@dataclass(frozen=True)
class WhiteLabelTheme:
    brand_name: str
    theme_preset: str
    accent_hex: str
    bg_hex: str
    surface_hex: str

    def __post_init__(self) -> None:
        brand_name = _display_label(self.brand_name, "brand_name")
        if _UNSAFE_BRAND.search(brand_name):
            raise ValueError("brand_name contains unsafe markup or a URL")
        if not isinstance(self.theme_preset, str) or not _THEME_PRESET.fullmatch(self.theme_preset):
            raise ValueError("invalid theme_preset")
        for field in ("accent_hex", "bg_hex", "surface_hex"):
            value = getattr(self, field)
            if not isinstance(value, str) or not _COLOR.fullmatch(value):
                raise ValueError(f"invalid {field}")
        object.__setattr__(self, "brand_name", brand_name)


@dataclass(frozen=True)
class TenantLicense:
    tenant_id: str
    firm_name: str
    tier: LicenseTier
    status: str
    seats_licensed: int
    seats_active: int
    extra_modules: Iterable[str]
    revoked_modules: Iterable[str]
    allowed_venues: Iterable[str]
    theme: WhiteLabelTheme
    monthly_price_override_usd: Decimal | int | str | None = None
    expires_ms: int | None = None

    def __post_init__(self) -> None:
        _validate_tenant_id(self.tenant_id)
        try:
            tier = LicenseTier(self.tier)
        except ValueError:
            raise ValueError("invalid license tier") from None
        if not isinstance(self.status, str) or self.status not in _STATUSES:
            raise ValueError("invalid license status")
        _nonnegative_int(self.seats_licensed, "seats_licensed")
        _nonnegative_int(self.seats_active, "seats_active")
        if not 1 <= self.seats_licensed <= _TIERS[tier].max_seats:
            raise ValueError("seats_licensed outside tier limits")
        if self.expires_ms is not None:
            _nonnegative_int(self.expires_ms, "expires_ms")
        if not isinstance(self.theme, WhiteLabelTheme):
            raise ValueError("invalid white-label theme")
        object.__setattr__(self, "tier", tier)
        object.__setattr__(self, "firm_name", _display_label(self.firm_name, "firm_name"))
        for field in ("extra_modules", "revoked_modules", "allowed_venues"):
            object.__setattr__(self, field, _string_set(getattr(self, field), field))
        assert_tenant_isolation(self)
        if self.monthly_price_override_usd is not None:
            object.__setattr__(self, "monthly_price_override_usd", _price(self.monthly_price_override_usd))


@dataclass(frozen=True)
class EntitlementDecision:
    allowed: bool
    reason: str
    module_id: str
    tenant_id: str
    role: str


def _assert_public_keys(payload: object, path: str = "$", ancestors: frozenset[int] = frozenset()) -> None:
    if isinstance(payload, (str, bytes, bytearray)) or not isinstance(payload, (Mapping, Sequence)):
        return
    if id(payload) in ancestors:
        raise TenantIsolationError(path)
    ancestors = ancestors | {id(payload)}
    if isinstance(payload, Mapping):
        for key, value in payload.items():
            if not isinstance(key, str):
                raise TenantIsolationError(path)
            segment = _export_label(key) if _KEY_PATH_SEGMENT.fullmatch(key) else "[field]"
            key_path = f"{path}.{segment}"
            if re.sub(r"[^a-z0-9]", "", key.casefold()) in _FORBIDDEN_KEYS:
                raise TenantIsolationError(key_path)
            _assert_public_keys(value, key_path, ancestors)
    else:
        for index, value in enumerate(payload):
            _assert_public_keys(value, f"{path}[{index}]", ancestors)


def assert_tenant_isolation(license: TenantLicense, payload: object = None) -> None:
    if not LICENSABLE_MODULES.issuperset(license.extra_modules):
        raise TenantIsolationError("$.extra_modules")
    _assert_public_keys(payload)


def mask_addresses(text: str) -> str:
    return _ADDRESS.sub(lambda match: f"{match[0][:6]}\u2026{match[0][-4:]}", text)


def _export_label(value: str) -> str:
    value = _EMAIL.sub("[redacted]", value)
    if re.search(r"[\\/<>]", value) or _CREDENTIAL.search(value):
        return "[redacted]"
    return mask_addresses(_PRIVATE_HASH.sub("[redacted]", value))


def _license_denial(license: TenantLicense, now_ms: int) -> str | None:
    if type(now_ms) is not int or now_ms < 0:
        return "invalid_now_ms"
    if license.status not in ("ACTIVE", "TRIAL"):
        return "license_inactive"
    if license.expires_ms is not None and now_ms > license.expires_ms:
        return "license_expired"
    if license.seats_active > license.seats_licensed:
        return "seat_limit_exceeded"
    return None


def _effective_modules(license: TenantLicense) -> frozenset[str]:
    return (_TIERS[license.tier].modules | license.extra_modules) - license.revoked_modules


def check_entitlement(license: TenantLicense, role: str, module_id: str, now_ms: int) -> EntitlementDecision:
    role = str(role) if isinstance(role, str) else ""
    module_id = module_id if isinstance(module_id, str) else ""
    if module_id in OWNER_ONLY_MODULES and role != Role.OWNER:
        reason = "owner_only_403"
    elif role not in _VALID_ROLES:
        reason = "unknown_role"
    elif reason := _license_denial(license, now_ms):
        pass
    elif module_id not in _effective_modules(license):
        reason = "module_not_entitled"
    elif role == Role.VIEWER and module_id in _NON_VIEWER_MODULES:
        reason = "viewer_readonly_403"
    else:
        reason = "allowed"
    return EntitlementDecision(reason == "allowed", reason, module_id, license.tenant_id, role)


def tenant_state_dir(base_state_dir: str | Path, tenant_id: str) -> Path:
    _validate_tenant_id(tenant_id)
    try:
        tenant_root = Path(base_state_dir).resolve() / "tenants"
        expected = tenant_root / tenant_id
        resolved = expected.resolve()
    except (OSError, ValueError, RuntimeError):
        raise TenantIsolationError("cannot resolve tenant state directory") from None
    if not resolved.is_relative_to(tenant_root) or resolved != expected:
        raise TenantIsolationError("tenant state directory crosses its isolation boundary")
    return resolved


def compute_tenant_billing(license: TenantLicense) -> dict[str, Decimal]:
    mrr = _ZERO_USD
    if license.status == "ACTIVE":
        mrr = license.monthly_price_override_usd
        if mrr is None:
            mrr = _TIERS[license.tier].monthly_usd
    # Give the multiplication and seat percentage their own precision and rounding.
    precision = max(len(mrr.as_tuple().digits) + 2, len(str(license.seats_active)) + 8)
    with localcontext(Context(prec=precision, rounding=ROUND_HALF_EVEN)):
        utilization = (Decimal(license.seats_active) * 100 / license.seats_licensed).quantize(Decimal("0.01"))
        return {"mrr_usd": mrr, "arr_usd": mrr * 12, "seat_utilization_pct": utilization}


def _sha256(payload: Mapping) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _sha12(value: str) -> str:
    if value == "":
        return ""
    if not isinstance(value, str) or len(value) not in (12, 16, 64) or not _DIGEST.fullmatch(value):
        raise ValueError("invalid evidence digest")
    return value[:12].lower()


def _proof_summary(proof: Mapping) -> dict:
    if not isinstance(proof, Mapping):
        raise ValueError("causality proof must be a mapping")
    for field in ("sha12", "prefix_sha256", "prefix_sha256_16"):
        if field in proof:
            return {"passed": proof.get("passed") is True, "sha12": _sha12(proof[field])}
    return {"passed": proof.get("passed") is True, "sha12": ""}


def _verdict(controls: Iterable[bool], proofs: Sequence[Mapping]) -> str:
    verified = all(controls) and all(proof["passed"] for proof in proofs)
    return "VERIFIED" if verified else "ATTENTION_REQUIRED"


def build_audit_certificate_pack(
    license: TenantLicense,
    now_ms: int,
    *,
    security_audit_passed: bool,
    security_checks_passed: int = 7,
    security_checks_total: int = 7,
    ledger_chain_ok: bool = True,
    ledger_entries: int = 0,
    causality_proofs: Sequence[Mapping] = (),
    data_catalog_sha12: str = "",
    three_plane_isolated: bool = False,  # W62 A10 (I-5): no default attestation; the caller passes evidence-backed True
) -> dict:
    _nonnegative_int(now_ms, "now_ms")
    _nonnegative_int(security_checks_passed, "security_checks_passed")
    _nonnegative_int(security_checks_total, "security_checks_total")
    _nonnegative_int(ledger_entries, "ledger_entries")
    controls = (security_audit_passed, ledger_chain_ok, three_plane_isolated)
    if any(type(flag) is not bool for flag in controls):
        raise ValueError("audit controls must be booleans")
    if security_checks_passed > security_checks_total or (
        security_audit_passed and not 0 < security_checks_passed == security_checks_total
    ):
        raise ValueError("inconsistent security audit counts")
    if not isinstance(causality_proofs, Sequence) or isinstance(causality_proofs, (str, bytes)):
        raise ValueError("causality_proofs must be a sequence of mappings")
    assert_tenant_isolation(license, causality_proofs)
    proofs = [_proof_summary(proof) for proof in causality_proofs]
    terms = _TIERS[license.tier]
    pack = {
        "schema": AUDIT_PACK_SCHEMA,
        "generated_ms": now_ms,
        "tenant_id": _export_label(license.tenant_id),
        "firm_name": _export_label(license.firm_name),
        "tier": license.tier.value,
        "status": license.status,
        "seats_licensed": str(license.seats_licensed),
        "seats_active": str(license.seats_active),
        "billing": {key: format(value, "f") for key, value in compute_tenant_billing(license).items()},
        "entitled_modules": sorted(_effective_modules(license)) if _license_denial(license, now_ms) is None else [],
        "custom_venue_branding": terms.custom_venue_branding,
        "sla_included": terms.sla_included,
        "owner_only_isolated": True,
        "security_audit_passed": security_audit_passed,
        "security_checks_passed": str(security_checks_passed),
        "security_checks_total": str(security_checks_total),
        "ledger_chain_ok": ledger_chain_ok,
        "ledger_entries": str(ledger_entries),
        "causality_proofs": proofs,
        "data_catalog_sha12": _sha12(data_catalog_sha12),
        "three_plane_isolated": three_plane_isolated,
        "compliance_verdict": _verdict(controls, proofs),
    }
    pack["pack_sha256"] = _sha256(pack)
    return pack


def _validate_audit_payload(payload: dict) -> None:
    if payload.keys() != _AUDIT_FIELDS:
        raise ValueError("invalid audit fields")
    _nonnegative_int(payload["generated_ms"], "generated_ms")
    for label in ("tenant_id", "firm_name"):
        value = _display_label(payload[label], label)
        if payload[label] != value or value != _export_label(value):
            raise ValueError("unsafe audit label")
    if payload["tier"] not in _TIERS or payload["status"] not in _STATUSES:
        raise ValueError("invalid license terms")
    if any(type(payload[field]) is not bool for field in _AUDIT_FLAGS) or not payload["owner_only_isolated"]:
        raise ValueError("invalid audit controls")
    if any(not re.fullmatch(r"0|[1-9][0-9]*", payload[field]) for field in _AUDIT_COUNTS):
        raise ValueError("invalid audit count")
    billing = payload["billing"]
    if not isinstance(billing, dict) or billing.keys() != _BILLING_FIELDS or any(
        not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value) for value in billing.values()
    ):
        raise ValueError("invalid audit billing")
    modules = payload["entitled_modules"]
    if not isinstance(modules, list) or not LICENSABLE_MODULES.issuperset(modules) or modules != sorted(set(modules)):
        raise ValueError("invalid audit modules")
    proofs = payload["causality_proofs"]
    if not isinstance(proofs, list) or any(
        not isinstance(proof, dict) or proof.keys() != {"passed", "sha12"}
        or type(proof["passed"]) is not bool or not _SHA12.fullmatch(proof["sha12"])
        for proof in proofs
    ) or not _SHA12.fullmatch(payload["data_catalog_sha12"]):
        raise ValueError("invalid evidence summary")
    controls = (payload[field] for field in _AUDIT_CONTROLS)
    if payload["compliance_verdict"] != _verdict(controls, proofs):
        raise ValueError("inconsistent audit verdict")


def verify_audit_certificate_pack(pack: Mapping) -> tuple[bool, str]:
    """Check canonical integrity. Authenticity requires a separately trusted digest."""
    if not isinstance(pack, Mapping) or pack.get("schema") != AUDIT_PACK_SCHEMA:
        return False, "invalid_schema"
    try:
        _assert_public_keys(pack)
        payload = dict(pack)
        digest = payload.pop("pack_sha256", None)
        if not isinstance(digest, str) or not _PRIVATE_HASH.fullmatch(digest):
            return False, "invalid_digest"
        if _sha256(payload) != digest:
            return False, "digest_mismatch"
        _validate_audit_payload(payload)
    except TenantIsolationError as error:
        return False, str(error)
    except (TypeError, ValueError, RecursionError, OverflowError):
        return False, "invalid_payload"
    return True, "ok"


def build_viewer_snapshot(licenses: Iterable[TenantLicense], now_ms: int) -> dict:
    _nonnegative_int(now_ms, "now_ms")
    counts = dict.fromkeys(_STATUSES, 0)
    adoption = dict.fromkeys(sorted(LICENSABLE_MODULES), 0)
    tenants = []
    seen_ids = set()
    amounts = []
    for license in sorted(licenses, key=lambda item: item.tenant_id):
        if license.tenant_id in seen_ids:
            raise ValueError("duplicate tenant_id")
        seen_ids.add(license.tenant_id)
        assert_tenant_isolation(license)
        counts[license.status] += 1
        billing = compute_tenant_billing(license)
        amounts.append(billing["mrr_usd"])
        modules = _effective_modules(license) if _license_denial(license, now_ms) is None else frozenset()
        for module in modules:
            adoption[module] += 1
        tenants.append({
            "tenant_id": _export_label(license.tenant_id),
            "firm_name": _export_label(license.firm_name),
            "tier": license.tier.value,
            "status": license.status,
            "seats_licensed": license.seats_licensed,
            "seats_active": license.seats_active,
            "entitled_modules": sorted(modules - _NON_VIEWER_MODULES),
        })
    # Prices have at most 64 integer and 64 fractional places; allow for growth in the sum and ARR.
    with localcontext(Context(prec=130 + len(str(len(amounts))))):
        total_mrr = sum(amounts, _ZERO_USD)
        total_arr = total_mrr * 12
    snapshot = {
        "schema": ENTITLEMENT_SCHEMA,
        "generated_ms": now_ms,
        "active_tenants": counts["ACTIVE"],
        "trial_tenants": counts["TRIAL"],
        "suspended_tenants": counts["SUSPENDED"],
        "revoked_tenants": counts["REVOKED"],
        "total_mrr_usd": format(total_mrr, "f"),
        "total_arr_usd": format(total_arr, "f"),
        "module_adoption": adoption,
        "tenants": tenants,
    }
    snapshot["snapshot_sha256"] = _sha256(snapshot)
    return snapshot


# --------------------------------------------------------------------------- Wave 49: Commercial 4-tier seat lifecycle
SEAT_LIFECYCLE_SCHEMA = "apex.seat_lifecycle.v1"
_SEAT_ID_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{1,63}")
_SEAT_ROLES = frozenset({Role.LICENSED_TENANT_ADMIN, Role.LICENSED_PRO_TRADER, Role.VIEWER})


class SeatStatus(StrEnum):
    ACTIVE = "ACTIVE"
    REVOKED = "REVOKED"
    EXPIRED = "EXPIRED"


def seat_token_digest(tenant_id: str, seat_id: str, raw_token: str) -> str:
    """Domain-separated SHA-256 digest for a commercial seat token. Never persists the raw token."""
    _validate_tenant_id(tenant_id)
    if not isinstance(seat_id, str) or not _SEAT_ID_RE.fullmatch(seat_id):
        raise ValueError("invalid seat_id")
    if not isinstance(raw_token, str) or len(raw_token.strip()) < 12 or len(raw_token) > 256:
        raise ValueError("seat token must be a non-empty string between 12 and 256 characters")
    material = f"apex-seat-v1:{tenant_id}:{seat_id}:{raw_token}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()


@dataclass(frozen=True)
class CommercialSeatRecord:
    seat_id: str
    tenant_id: str
    tier: LicenseTier
    role: Role
    label: str
    token_sha256: str
    issued_ms: int
    expires_ms: int | None = None
    status: SeatStatus = SeatStatus.ACTIVE
    rotation_count: int = 0
    rotated_at_ms: int | None = None
    revoked_at_ms: int | None = None
    revocation_reason: str | None = None

    def __post_init__(self) -> None:
        _validate_tenant_id(self.tenant_id)
        if not isinstance(self.seat_id, str) or not _SEAT_ID_RE.fullmatch(self.seat_id):
            raise ValueError("invalid seat_id")
        object.__setattr__(self, "tier", LicenseTier(self.tier))
        role = Role(self.role)
        if role not in _SEAT_ROLES:
            raise TenantIsolationError("commercial seats cannot hold OWNER role")
        object.__setattr__(self, "role", role)
        label = _display_label(self.label, "label")
        if _UNSAFE_BRAND.search(label) or _CREDENTIAL.search(label):
            raise ValueError("seat label contains unsafe markup, URL, address, or credential")
        object.__setattr__(self, "label", label)
        if not isinstance(self.token_sha256, str) or not _PRIVATE_HASH.fullmatch(self.token_sha256):
            raise ValueError("invalid token_sha256")
        _nonnegative_int(self.issued_ms, "issued_ms")
        if self.expires_ms is not None:
            _nonnegative_int(self.expires_ms, "expires_ms")
            if self.expires_ms <= self.issued_ms:
                raise ValueError("expires_ms must be greater than issued_ms")
        object.__setattr__(self, "status", SeatStatus(self.status))
        _nonnegative_int(self.rotation_count, "rotation_count")

    def to_viewer_safe_dict(self) -> dict:
        return {
            "seat_id": self.seat_id,
            "tenant_id": self.tenant_id,
            "tier": self.tier.value,
            "role": self.role.value,
            "label": _export_label(self.label),
            "token_fp12": self.token_sha256[:12],
            "issued_ms": self.issued_ms,
            "expires_ms": self.expires_ms,
            "status": self.status.value,
            "rotation_count": self.rotation_count,
            "rotated_at_ms": self.rotated_at_ms,
            "revoked_at_ms": self.revoked_at_ms,
            "revocation_reason": self.revocation_reason,
        }


class SeatLifecycleManager:
    """In-memory deterministic seat lifecycle manager (issue / rotate / revoke / expire / verify) across all 4 tiers.

    Zero raw bearer tokens are ever stored; only domain-separated SHA-256 digests are retained.
    """

    def __init__(self) -> None:
        self._seats: dict[str, CommercialSeatRecord] = {}
        self._events: list[dict] = []

    def _record_event(self, action: str, seat: CommercialSeatRecord, now_ms: int, detail: str = "") -> None:
        self._events.append({
            "seq": len(self._events) + 1,
            "action": action,
            "tenant_id": seat.tenant_id,
            "seat_id": seat.seat_id,
            "tier": seat.tier.value,
            "status": seat.status.value,
            "token_fp12": seat.token_sha256[:12],
            "at_ms": now_ms,
            "detail": detail,
        })

    def active_seats_for(self, tenant_id: str, now_ms: int) -> list[CommercialSeatRecord]:
        _validate_tenant_id(tenant_id)
        _nonnegative_int(now_ms, "now_ms")
        out: list[CommercialSeatRecord] = []
        for seat in self._seats.values():
            if seat.tenant_id != tenant_id or seat.status != SeatStatus.ACTIVE:
                continue
            if seat.expires_ms is not None and now_ms >= seat.expires_ms:
                continue
            out.append(seat)
        return sorted(out, key=lambda s: s.seat_id)

    def issue_seat(
        self,
        license: TenantLicense,
        *,
        seat_id: str,
        label: str,
        role: Role | str,
        raw_token: str,
        now_ms: int,
        expires_ms: int | None = None,
    ) -> CommercialSeatRecord:
        assert_tenant_isolation(license)
        _nonnegative_int(now_ms, "now_ms")
        denial = _license_denial(license, now_ms)
        if denial is not None:
            raise TenantIsolationError(f"cannot issue seat: {denial}")
        if seat_id in self._seats:
            raise ValueError(f"seat_id already exists: {seat_id}")
        self.expire_seats(now_ms)
        tier_cap = _TIERS[license.tier].max_seats
        effective_cap = min(tier_cap, license.seats_licensed)
        if len(self.active_seats_for(license.tenant_id, now_ms)) >= effective_cap:
            raise ValueError(f"seat_limit_exceeded: max {effective_cap} active seat(s) for {license.tier.value}")
        digest = seat_token_digest(license.tenant_id, seat_id, raw_token)
        seat = CommercialSeatRecord(
            seat_id=seat_id,
            tenant_id=license.tenant_id,
            tier=license.tier,
            role=Role(role),
            label=label,
            token_sha256=digest,
            issued_ms=now_ms,
            expires_ms=expires_ms,
            status=SeatStatus.ACTIVE,
        )
        self._seats[seat_id] = seat
        self._record_event("SEAT_ISSUED", seat, now_ms)
        return seat

    def rotate_seat(
        self,
        license: TenantLicense,
        *,
        seat_id: str,
        new_raw_token: str,
        now_ms: int,
        new_expires_ms: int | None = None,
    ) -> CommercialSeatRecord:
        assert_tenant_isolation(license)
        _nonnegative_int(now_ms, "now_ms")
        denial = _license_denial(license, now_ms)
        if denial is not None:
            raise TenantIsolationError(f"cannot rotate seat: {denial}")
        self.expire_seats(now_ms)
        cur = self._seats.get(seat_id)
        if cur is None or cur.tenant_id != license.tenant_id:
            raise KeyError(f"unknown seat_id for tenant: {seat_id}")
        if cur.status != SeatStatus.ACTIVE:
            raise ValueError(f"cannot rotate non-active seat ({cur.status.value})")
        new_digest = seat_token_digest(cur.tenant_id, seat_id, new_raw_token)
        if hmac.compare_digest(cur.token_sha256, new_digest):
            raise ValueError("rotated token must differ from the active token")
        eff_expires = new_expires_ms if new_expires_ms is not None else cur.expires_ms
        if eff_expires is not None and eff_expires <= now_ms:
            raise ValueError("new_expires_ms must be in the future")
        updated = CommercialSeatRecord(
            seat_id=cur.seat_id,
            tenant_id=cur.tenant_id,
            tier=license.tier,
            role=cur.role,
            label=cur.label,
            token_sha256=new_digest,
            issued_ms=cur.issued_ms,
            expires_ms=eff_expires,
            status=SeatStatus.ACTIVE,
            rotation_count=cur.rotation_count + 1,
            rotated_at_ms=now_ms,
        )
        self._seats[seat_id] = updated
        self._record_event("SEAT_ROTATED", updated, now_ms, f"rotation={updated.rotation_count}")
        return updated

    def revoke_seat(self, *, seat_id: str, now_ms: int, reason: str = "owner_revoked") -> CommercialSeatRecord:
        _nonnegative_int(now_ms, "now_ms")
        cur = self._seats.get(seat_id)
        if cur is None:
            raise KeyError(f"unknown seat_id: {seat_id}")
        if cur.status == SeatStatus.REVOKED:
            return cur
        clean_reason = _display_label(reason, "reason")
        if _UNSAFE_BRAND.search(clean_reason) or _CREDENTIAL.search(clean_reason):
            raise ValueError("revocation reason contains unsafe text")
        revoked = CommercialSeatRecord(
            seat_id=cur.seat_id,
            tenant_id=cur.tenant_id,
            tier=cur.tier,
            role=cur.role,
            label=cur.label,
            token_sha256=cur.token_sha256,
            issued_ms=cur.issued_ms,
            expires_ms=cur.expires_ms,
            status=SeatStatus.REVOKED,
            rotation_count=cur.rotation_count,
            rotated_at_ms=cur.rotated_at_ms,
            revoked_at_ms=now_ms,
            revocation_reason=clean_reason,
        )
        self._seats[seat_id] = revoked
        self._record_event("SEAT_REVOKED", revoked, now_ms, clean_reason)
        return revoked

    def expire_seats(self, now_ms: int) -> list[str]:
        _nonnegative_int(now_ms, "now_ms")
        expired_ids: list[str] = []
        for seat_id, cur in list(self._seats.items()):
            if cur.status == SeatStatus.ACTIVE and cur.expires_ms is not None and now_ms >= cur.expires_ms:
                exp = CommercialSeatRecord(
                    seat_id=cur.seat_id,
                    tenant_id=cur.tenant_id,
                    tier=cur.tier,
                    role=cur.role,
                    label=cur.label,
                    token_sha256=cur.token_sha256,
                    issued_ms=cur.issued_ms,
                    expires_ms=cur.expires_ms,
                    status=SeatStatus.EXPIRED,
                    rotation_count=cur.rotation_count,
                    rotated_at_ms=cur.rotated_at_ms,
                )
                self._seats[seat_id] = exp
                self._record_event("SEAT_EXPIRED", exp, now_ms, "ttl_elapsed")
                expired_ids.append(seat_id)
        return sorted(expired_ids)

    def verify_seat(
        self,
        license: TenantLicense,
        *,
        seat_id: str,
        raw_token: str,
        now_ms: int,
    ) -> tuple[bool, str, CommercialSeatRecord | None]:
        if type(now_ms) is not int or now_ms < 0:
            return False, "invalid_timestamp", None
        denial = _license_denial(license, now_ms)
        if denial is not None:
            return False, denial, None
        cur = self._seats.get(seat_id)
        if cur is None or cur.tenant_id != license.tenant_id:
            return False, "seat_unknown", None
        if cur.status == SeatStatus.REVOKED:
            return False, "seat_revoked", None
        if cur.status == SeatStatus.EXPIRED or (cur.expires_ms is not None and now_ms >= cur.expires_ms):
            return False, "seat_expired", None
        try:
            candidate = seat_token_digest(license.tenant_id, seat_id, raw_token)
        except ValueError:
            return False, "invalid_token", None
        if not hmac.compare_digest(cur.token_sha256, candidate):
            return False, "token_mismatch", None
        return True, "ok", cur

    def export_viewer_safe_summary(self, now_ms: int) -> dict:
        _nonnegative_int(now_ms, "now_ms")
        self.expire_seats(now_ms)
        seats = [self._seats[k].to_viewer_safe_dict() for k in sorted(self._seats)]
        by_status = dict.fromkeys((s.value for s in SeatStatus), 0)
        for row in seats:
            by_status[row["status"]] += 1
        summary = {
            "schema": SEAT_LIFECYCLE_SCHEMA,
            "generated_ms": now_ms,
            "counts": by_status,
            "seats": seats,
            "events": list(self._events),
        }
        summary["summary_sha256"] = _sha256(summary)
        return summary
