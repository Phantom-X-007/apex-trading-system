"""Cryptographic Maxwell Merkle-Sum Tree Proof-of-Solvency, Proof-of-Reserves & Privacy-Preserving NAV Attestation Engine.

Why
---
APEX Fund LPs, family offices, and Intafaced Exchange clients need independent
cryptographic assurance that:

1. Every client's exact balance is 100% included in the aggregate liability
   commitment (`liabilities_root_hash`, `total_liabilities`).
2. Total attested asset reserves strictly cover or exceed total client
   liabilities (`total_assets >= total_liabilities`, `reserve_ratio >= 1.0`).
3. Verification leaks zero information about any other client's identity,
   blinding salt, nonce, or private keys (`InclusionProof` carries only salted
   sibling hashes and sibling partial sums, with optional deterministic balance
   sharding across multiple salted leaves).

Protocol & safety boundaries
----------------------------
- Pure Python stdlib (`hashlib`, `hmac`, `decimal`, `secrets`, `json`,
  `dataclasses`, `datetime`, `math`, `typing`).
- Zero binary float arithmetic in accounting state (`decimal.Decimal` with
  50-digit exact working context and `Inexact` traps on all summations).
- Zero network I/O, zero disk I/O, zero signing or private-key material.
- Strict non-negativity invariant (`left_sum >= 0` and `right_sum >= 0`)
  enforced independently at BOTH tree builder AND proof verifier to defeat
  negative-liability offset attacks.
- Strictly JSON-safe serialization (`json.dumps(..., allow_nan=False)` safe).
- Formal specification: `docs/pending/ZK_SOLVENCY_ATTESTATION_SPEC.md`.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, Inexact, InvalidOperation, ROUND_DOWN, localcontext
import hashlib
import hmac
import json
import math
import secrets
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

DecimalLike = Union[Decimal, int, str, float]
TimestampLike = Union[str, datetime, date]

PROTOCOL_MST_VERSION = "APEX_MAXWELL_MST_V1"
PROTOCOL_CERT_VERSION = "APEX_SOLVENCY_CERT_V1"

DOMAIN_ACCOUNT = "APEX_ACCT_V1"
DOMAIN_LEAF = "APEX_POS_LEAF_V1"
DOMAIN_NODE = "APEX_POS_NODE_V1"
DOMAIN_PAD = "APEX_POS_PAD_V1"
DOMAIN_RESERVE_ITEM = "APEX_RES_ITEM_V1"
DOMAIN_RESERVE_ROOT = "APEX_RES_ROOT_V1"
DOMAIN_CERTIFICATE = "APEX_SOLVENCY_CERT_V1"

DOMAIN_PRF_NONCE = "APEX_PRF_NONCE_V1"
DOMAIN_PRF_SALT = "APEX_PRF_SALT_V1"
DOMAIN_PRF_PAD = "APEX_PRF_PAD_V1"
DOMAIN_PRF_SPLIT = "APEX_PRF_SPLIT_V1"
DOMAIN_PRF_PERM = "APEX_PRF_PERM_V1"

VERDICT_SOLVENT = "SOLVENT_VERIFIED"
VERDICT_INSOLVENT = "INSOLVENT_DEFICIT"
VERDICT_TAMPERED = "TAMPERED_INVALID"

_WORK_PREC = 50
_MAX_ADJUSTED_EXP = 24
_MAX_FRAC_PLACES = 18
_MIN_SPLIT_GRID_SCALE = 8
_MAX_SPLIT_FACTOR = 256
_ZERO = Decimal("0")
_ONE = Decimal("1")
_RATIO_QUANT = Decimal("0.000000000001")  # 12 dp conservative ROUND_DOWN
_HEX_LOWER = frozenset("0123456789abcdef")

_FORBIDDEN_SECRET_PATTERNS: Tuple[str, ...] = (
    "-----BEGIN ",
    "PRIVATE KEY",
    "PRIVATE_KEY",
    "SECRET_KEY",
    "API_SECRET",
    "SIGNING_KEY",
    "SEED_PHRASE",
    "MNEMONIC",
    "XPRV",
    "TPRV",
    "NSEC1",
    "SK_LIVE_",
    "SK_TEST_",
    "GHP_",
    "AKIA",
)

_FORBIDDEN_SECRET_KEYS = frozenset(
    {
        "private_key",
        "secret_key",
        "api_secret",
        "signing_key",
        "seed_phrase",
        "mnemonic",
        "password",
        "salt_seed",
        "master_seed",
    }
)


# --------------------------------------------------------------------------- Exact Decimal, Timestamp & Crypto Helpers
def _to_decimal(val: Any, name: str = "value") -> Decimal:
    """Convert numeric input to a strictly finite, bounded-scale Decimal."""
    if isinstance(val, bool) or val is None:
        raise ValueError(f"{name} must be a finite numeric value, got {val!r}")
    if isinstance(val, Decimal):
        dec = val
    elif isinstance(val, int):
        dec = Decimal(val)
    elif isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"{name} must be finite, got {val!r}")
        dec = Decimal(str(val))
    elif isinstance(val, str):
        text = val.strip()
        if not text:
            raise ValueError(f"{name} cannot be empty")
        try:
            dec = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"invalid decimal for {name}: {val!r}") from exc
    else:
        raise TypeError(f"{name} must be Decimal, int, float, or numeric str, got {type(val).__name__}")

    if not dec.is_finite():
        raise ValueError(f"{name} must be finite, got {val!r}")
    if dec == _ZERO:
        return _ZERO

    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.traps[Inexact] = True
        try:
            norm = dec.normalize()
        except Inexact as exc:
            raise ValueError(f"{name} exceeds exact precision capacity ({_WORK_PREC} digits)") from exc

    if norm.adjusted() > _MAX_ADJUSTED_EXP:
        raise ValueError(f"{name} magnitude exceeds max supported 10^{_MAX_ADJUSTED_EXP}: {val!r}")
    exp = norm.as_tuple().exponent
    if isinstance(exp, int) and exp < -_MAX_FRAC_PLACES:
        raise ValueError(
            f"{name} fractional precision exceeds max supported {_MAX_FRAC_PLACES} decimal places: {val!r}"
        )
    return norm


def _try_to_decimal(val: Any) -> Optional[Decimal]:
    """Best-effort strict Decimal conversion returning None instead of raising (for untrusted verifier inputs)."""
    try:
        return _to_decimal(val, "value")
    except (ValueError, TypeError):
        return None


def _exact_add(a: Decimal, b: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.traps[Inexact] = True
        res = a + b
    return _ZERO if res == _ZERO else res


def _exact_sub(a: Decimal, b: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.traps[Inexact] = True
        res = a - b
    return _ZERO if res == _ZERO else res


def _exact_sum(values: Sequence[Decimal]) -> Decimal:
    acc = _ZERO
    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.traps[Inexact] = True
        for v in values:
            acc = acc + v
    return _ZERO if acc == _ZERO else acc


def canonical_decimal_str(val: DecimalLike) -> str:
    """Bijective canonical fixed-point Decimal string for cryptographic hashing.

    Maps every mathematically equal finite Decimal (e.g. ``Decimal('100')``,
    ``Decimal('100.00')``, ``Decimal('1E+2')``) to one identical string
    (``'100'``), normalizes ``-0.00`` to ``'0'``, and preserves every
    significant fractional digit up to 18 decimal places without truncation.
    """
    dec = _to_decimal(val, "value")
    if dec == _ZERO:
        return "0"
    text = f"{dec:f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _fmt_exact_usd(val: Decimal) -> str:
    """Lossless fixed-point string with at least 2 decimal places (never truncates sub-cent digits)."""
    canon = canonical_decimal_str(val)
    if "." not in canon:
        return f"{canon}.00"
    whole, frac = canon.split(".", 1)
    if len(frac) < 2:
        frac = frac + ("0" * (2 - len(frac)))
    return f"{whole}.{frac}"


def _compute_reserve_ratio(total_assets: Decimal, total_liabilities: Decimal) -> Optional[Decimal]:
    """Conservative reserve ratio ``floor_12dp(total_assets / total_liabilities)``.

    Returns ``None`` when ``total_liabilities == 0`` (avoiding JSON-unsafe
    ``Infinity``/``NaN``). Uses ``ROUND_DOWN`` so an under-collateralized fund
    can never round up to ``1.000000000000``.
    """
    if total_liabilities == _ZERO:
        return None
    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.rounding = ROUND_DOWN
        raw = total_assets / total_liabilities
        ratio = raw.quantize(_RATIO_QUANT, rounding=ROUND_DOWN)
    return _ZERO if ratio == _ZERO else ratio


def _normalize_text(val: Any, name: str) -> str:
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return val.strip()


def _normalize_asset(val: Any, name: str = "asset") -> str:
    return _normalize_text(val, name).upper()


def _normalize_utc_timestamp(val: TimestampLike, name: str = "as_of_utc") -> str:
    """Normalize a UTC datetime, date, or ISO-8601 string to canonical ``YYYY-MM-DDTHH:MM:SSZ``."""
    if isinstance(val, datetime):
        dt = val.astimezone(timezone.utc) if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
    elif isinstance(val, date):
        dt = datetime(val.year, val.month, val.day, tzinfo=timezone.utc)
    elif isinstance(val, str):
        text = val.strip()
        if not text:
            raise ValueError(f"{name} cannot be empty")
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            try:
                d = date.fromisoformat(text)
            except ValueError as exc:
                raise ValueError(f"invalid ISO date for {name}: {val!r}") from exc
            dt = datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
        else:
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError(f"invalid ISO-8601 timestamp for {name}: {val!r}") from exc
            dt = (
                parsed.astimezone(timezone.utc)
                if parsed.tzinfo is not None
                else parsed.replace(tzinfo=timezone.utc)
            )
    else:
        raise TypeError(f"{name} must be str, datetime, or date, got {type(val).__name__}")

    if dt.microsecond:
        return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_hex_sha256(val: Any) -> bool:
    return isinstance(val, str) and len(val) == 64 and all(ch in _HEX_LOWER for ch in val)


def _normalize_seed(salt_seed: Optional[Union[bytes, str]]) -> bytes:
    if salt_seed is None:
        return secrets.token_bytes(32)
    if isinstance(salt_seed, bytes):
        if not salt_seed:
            raise ValueError("salt_seed bytes cannot be empty")
        return salt_seed
    if isinstance(salt_seed, str):
        if not salt_seed:
            raise ValueError("salt_seed string cannot be empty")
        return salt_seed.encode("utf-8")
    raise TypeError(f"salt_seed must be bytes, str, or None, got {type(salt_seed).__name__}")


def _hash_domain(domain: str, *fields: str) -> str:
    """Injection-proof domain-separated SHA-256 with 4-byte big-endian length prefixes."""
    h = hashlib.sha256()
    d_bytes = domain.encode("utf-8")
    h.update(len(d_bytes).to_bytes(4, "big"))
    h.update(d_bytes)
    for field in fields:
        f_bytes = field.encode("utf-8")
        h.update(len(f_bytes).to_bytes(4, "big"))
        h.update(f_bytes)
    return h.hexdigest()


def _hmac_domain(key: bytes, domain: str, *fields: str) -> bytes:
    """Domain-separated HMAC-SHA256 PRF with 4-byte big-endian length prefixes."""
    mac = hmac.new(key, digestmod=hashlib.sha256)
    d_bytes = domain.encode("utf-8")
    mac.update(len(d_bytes).to_bytes(4, "big"))
    mac.update(d_bytes)
    for field in fields:
        f_bytes = field.encode("utf-8")
        mac.update(len(f_bytes).to_bytes(4, "big"))
        mac.update(f_bytes)
    return mac.digest()


def _hmac_hex(key: bytes, domain: str, *fields: str) -> str:
    return _hmac_domain(key, domain, *fields).hex()


# --------------------------------------------------------------------------- Public Cryptographic Primitives
def compute_account_commitment(account_id: str, account_nonce: str) -> str:
    """Compute privacy-preserving account commitment ``SHA-256('APEX_ACCT_V1' || account_id || nonce)``."""
    clean_id = _normalize_text(account_id, "account_id")
    clean_nonce = _normalize_text(account_nonce, "account_nonce")
    return _hash_domain(DOMAIN_ACCOUNT, clean_id, clean_nonce)


def compute_leaf_hash(account_commitment: str, balance: DecimalLike, salt_hex: str) -> str:
    """Compute Maxwell leaf hash ``SHA-256('APEX_POS_LEAF_V1' || account_commitment || exact_units_str || salt_hex)``."""
    if not _is_hex_sha256(account_commitment):
        raise ValueError("account_commitment must be a 64-character lowercase hex SHA-256 digest")
    if not _is_hex_sha256(salt_hex):
        raise ValueError("salt_hex must be a 64-character lowercase hex string")
    dec = _to_decimal(balance, "balance")
    if dec < _ZERO:
        raise ValueError(f"negative leaf balance rejected: {dec}")
    return _hash_domain(DOMAIN_LEAF, account_commitment, canonical_decimal_str(dec), salt_hex)


def compute_node_hash(
    left_hash: str,
    left_sum: DecimalLike,
    right_hash: str,
    right_sum: DecimalLike,
) -> str:
    """Compute Maxwell internal node hash binding both child hashes and non-negative child sums."""
    if not _is_hex_sha256(left_hash):
        raise ValueError("left_hash must be a 64-character lowercase hex SHA-256 digest")
    if not _is_hex_sha256(right_hash):
        raise ValueError("right_hash must be a 64-character lowercase hex SHA-256 digest")
    ls = _to_decimal(left_sum, "left_sum")
    rs = _to_decimal(right_sum, "right_sum")
    if ls < _ZERO or rs < _ZERO:
        raise ValueError(f"negative child sum rejected: left_sum={ls}, right_sum={rs}")
    return _hash_domain(
        DOMAIN_NODE,
        left_hash,
        canonical_decimal_str(ls),
        right_hash,
        canonical_decimal_str(rs),
    )


def compute_padding_leaf_hash(pad_index: int, pad_salt_hex: str) -> str:
    """Compute domain-separated zero-balance padding leaf hash for non-power-of-two trees."""
    if isinstance(pad_index, bool) or not isinstance(pad_index, int) or pad_index < 0:
        raise ValueError(f"pad_index must be a non-negative int, got {pad_index!r}")
    if not _is_hex_sha256(pad_salt_hex):
        raise ValueError("pad_salt_hex must be a 64-character lowercase hex string")
    return _hash_domain(DOMAIN_PAD, str(pad_index), pad_salt_hex)


# --------------------------------------------------------------------------- Dataclasses
@dataclass(frozen=True)
class AccountLiability:
    """Immutable client/LP liability record (non-negative exact Decimal balance)."""

    account_id: str
    balance: Decimal
    asset: str = "USD"
    account_class: str = "LP"
    split_factor: Optional[int] = None

    def __post_init__(self) -> None:
        clean_id = _normalize_text(self.account_id, "account_id")
        dec = _to_decimal(self.balance, "balance")
        if dec < _ZERO:
            raise ValueError(f"negative liability balance rejected for {clean_id!r}: {dec}")
        clean_asset = _normalize_asset(self.asset, "asset")
        clean_class = _normalize_text(self.account_class, "account_class")
        if self.split_factor is not None:
            if (
                isinstance(self.split_factor, bool)
                or not isinstance(self.split_factor, int)
                or not (1 <= self.split_factor <= _MAX_SPLIT_FACTOR)
            ):
                raise ValueError(
                    f"split_factor must be an integer in [1, {_MAX_SPLIT_FACTOR}], got {self.split_factor!r}"
                )

        object.__setattr__(self, "account_id", clean_id)
        object.__setattr__(self, "balance", dec)
        object.__setattr__(self, "asset", clean_asset)
        object.__setattr__(self, "account_class", clean_class)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "account_id": self.account_id,
            "balance": canonical_decimal_str(self.balance),
            "asset": self.asset,
            "account_class": self.account_class,
            "split_factor": self.split_factor,
        }


@dataclass(frozen=True)
class AssetReserveAttestation:
    """Read-only venue/custodian/on-chain asset reserve snapshot (zero private keys)."""

    venue: str
    wallet_or_account_ref: str
    balance: Decimal
    asset: str = "USD"
    snapshot_utc: str = ""
    proof_method: str = "READ_ONLY_SNAPSHOT"
    block_or_seq: Optional[str] = None

    def __post_init__(self) -> None:
        clean_venue = _normalize_text(self.venue, "venue")
        clean_ref = _normalize_text(self.wallet_or_account_ref, "wallet_or_account_ref")
        dec = _to_decimal(self.balance, "balance")
        if dec < _ZERO:
            raise ValueError(f"negative asset reserve balance rejected for {clean_venue!r}: {dec}")
        clean_asset = _normalize_asset(self.asset, "asset")
        clean_snap = _normalize_utc_timestamp(self.snapshot_utc, "snapshot_utc") if self.snapshot_utc else ""
        clean_method = _normalize_text(self.proof_method, "proof_method")
        clean_seq = self.block_or_seq.strip() if isinstance(self.block_or_seq, str) and self.block_or_seq.strip() else None
        if self.block_or_seq is not None and not isinstance(self.block_or_seq, str):
            raise TypeError(f"block_or_seq must be str or None, got {type(self.block_or_seq).__name__}")

        object.__setattr__(self, "venue", clean_venue)
        object.__setattr__(self, "wallet_or_account_ref", clean_ref)
        object.__setattr__(self, "balance", dec)
        object.__setattr__(self, "asset", clean_asset)
        object.__setattr__(self, "snapshot_utc", clean_snap)
        object.__setattr__(self, "proof_method", clean_method)
        object.__setattr__(self, "block_or_seq", clean_seq)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "venue": self.venue,
            "wallet_or_account_ref": self.wallet_or_account_ref,
            "balance": _fmt_exact_usd(self.balance),
            "asset": self.asset,
            "snapshot_utc": self.snapshot_utc,
            "proof_method": self.proof_method,
            "block_or_seq": self.block_or_seq,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AssetReserveAttestation:
        if not isinstance(data, Mapping):
            raise TypeError("AssetReserveAttestation payload must be a mapping")
        return cls(
            venue=data["venue"],
            wallet_or_account_ref=data["wallet_or_account_ref"],
            balance=_to_decimal(data["balance"], "balance"),
            asset=data.get("asset", "USD"),
            snapshot_utc=data.get("snapshot_utc", ""),
            proof_method=data.get("proof_method", "READ_ONLY_SNAPSHOT"),
            block_or_seq=data.get("block_or_seq"),
        )


@dataclass(frozen=True)
class MerkleSumProofStep:
    """One sibling step along a Merkle-Sum inclusion path (untrusted wire artifact verified independently)."""

    level: int
    sibling_position: str  # "left" or "right"
    sibling_hash: str
    sibling_sum: Decimal

    def to_dict(self) -> Dict[str, Any]:
        dec = _to_decimal(self.sibling_sum, "sibling_sum")
        return {
            "level": self.level,
            "sibling_position": self.sibling_position,
            "sibling_hash": self.sibling_hash,
            "sibling_sum": canonical_decimal_str(dec),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MerkleSumProofStep:
        if not isinstance(data, Mapping):
            raise TypeError("MerkleSumProofStep payload must be a mapping")
        return cls(
            level=data["level"],
            sibling_position=data["sibling_position"],
            sibling_hash=data["sibling_hash"],
            sibling_sum=_to_decimal(data["sibling_sum"], "sibling_sum"),
        )


@dataclass(frozen=True)
class InclusionProof:
    """Privacy-preserving O(log N) Merkle-Sum inclusion proof for one account leaf shard.

    Contains ONLY the recipient's own leaf parameters plus sibling hashes and
    sibling sums — ZERO other client IDs, nonces, salts, or private keys.
    """

    protocol_version: str
    asset: str
    account_id: str
    account_nonce: str
    account_commitment: str
    balance: Decimal
    salt_hex: str
    leaf_hash: str
    leaf_index: int
    shard_index: int
    shard_count: int
    steps: Tuple[MerkleSumProofStep, ...]
    root_hash: str
    total_liabilities: Decimal
    tree_depth: int

    def to_dict(self) -> Dict[str, Any]:
        bal = _to_decimal(self.balance, "balance")
        tot = _to_decimal(self.total_liabilities, "total_liabilities")
        return {
            "protocol_version": self.protocol_version,
            "asset": self.asset,
            "account_id": self.account_id,
            "account_nonce": self.account_nonce,
            "account_commitment": self.account_commitment,
            "balance": canonical_decimal_str(bal),
            "salt_hex": self.salt_hex,
            "leaf_hash": self.leaf_hash,
            "leaf_index": self.leaf_index,
            "shard_index": self.shard_index,
            "shard_count": self.shard_count,
            "steps": [step.to_dict() for step in self.steps],
            "root_hash": self.root_hash,
            "total_liabilities": canonical_decimal_str(tot),
            "tree_depth": self.tree_depth,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> InclusionProof:
        if not isinstance(data, Mapping):
            raise TypeError("InclusionProof payload must be a mapping")
        raw_steps = data["steps"]
        if not isinstance(raw_steps, Sequence) or isinstance(raw_steps, (str, bytes)):
            raise TypeError("steps must be a sequence")
        return cls(
            protocol_version=data["protocol_version"],
            asset=data["asset"],
            account_id=data["account_id"],
            account_nonce=data["account_nonce"],
            account_commitment=data["account_commitment"],
            balance=_to_decimal(data["balance"], "balance"),
            salt_hex=data["salt_hex"],
            leaf_hash=data["leaf_hash"],
            leaf_index=data["leaf_index"],
            shard_index=data["shard_index"],
            shard_count=data["shard_count"],
            steps=tuple(MerkleSumProofStep.from_dict(s) for s in raw_steps),
            root_hash=data["root_hash"],
            total_liabilities=_to_decimal(data["total_liabilities"], "total_liabilities"),
            tree_depth=data["tree_depth"],
        )


@dataclass(frozen=True)
class _LeafRecord:
    """Internal immutable record of one positioned real account/shard leaf."""

    account_id: str
    account_nonce: str
    account_commitment: str
    balance: Decimal
    salt_hex: str
    leaf_hash: str
    shard_index: int
    shard_count: int
    leaf_index: int


@dataclass(frozen=True)
class MerkleSumTree:
    """Immutable Maxwell Merkle-Sum Tree holding root commitment, exact total liabilities, and proof data."""

    protocol_version: str
    asset: str
    root_hash: str
    total_liabilities: Decimal
    account_count: int
    leaf_count: int
    padded_leaf_count: int
    tree_depth: int
    split_factor: int
    _levels: Tuple[Tuple[Tuple[str, Decimal], ...], ...]
    _account_leaves: Mapping[str, Tuple[_LeafRecord, ...]]

    @property
    def account_ids(self) -> Tuple[str, ...]:
        return tuple(self._account_leaves.keys())

    def prove_account(self, account_id: str) -> List[InclusionProof]:
        """Generate privacy-preserving O(log N) inclusion proof(s) for ``account_id``."""
        return generate_inclusion_proof(self, account_id)

    def to_public_summary(self) -> Dict[str, Any]:
        """Return strictly public, JSON-safe Merkle-Sum root metadata (zero client IDs, balances, or salts)."""
        return {
            "protocol_version": self.protocol_version,
            "asset": self.asset,
            "root_hash": self.root_hash,
            "total_liabilities": _fmt_exact_usd(self.total_liabilities),
            "account_count": self.account_count,
            "leaf_count": self.leaf_count,
            "padded_leaf_count": self.padded_leaf_count,
            "tree_depth": self.tree_depth,
            "split_factor": self.split_factor,
        }


@dataclass(frozen=True)
class SolvencyCertificate:
    """Tamper-evident asset-vs-liability Proof-of-Solvency certificate."""

    protocol_version: str
    entity_name: str
    as_of_utc: str
    challenge_nonce: str
    asset: str
    liabilities_root_hash: str
    total_liabilities: Decimal
    liability_account_count: int
    liability_leaf_count: int
    liability_tree_depth: int
    split_factor: int
    asset_reserves: Tuple[AssetReserveAttestation, ...]
    asset_reserves_root_hash: str
    total_assets: Decimal
    surplus_usd: Decimal
    reserve_ratio: Optional[Decimal]
    verdict: str
    certificate_digest: str

    def to_dict(self) -> Dict[str, Any]:
        tot_liab = _to_decimal(self.total_liabilities, "total_liabilities")
        tot_assets = _to_decimal(self.total_assets, "total_assets")
        surplus = _to_decimal(self.surplus_usd, "surplus_usd")
        ratio_str: Optional[str] = None
        if self.reserve_ratio is not None:
            ratio_str = canonical_decimal_str(_to_decimal(self.reserve_ratio, "reserve_ratio"))
        return {
            "protocol_version": self.protocol_version,
            "entity_name": self.entity_name,
            "as_of_utc": self.as_of_utc,
            "challenge_nonce": self.challenge_nonce,
            "asset": self.asset,
            "liabilities_root_hash": self.liabilities_root_hash,
            "total_liabilities": _fmt_exact_usd(tot_liab),
            "liability_account_count": self.liability_account_count,
            "liability_leaf_count": self.liability_leaf_count,
            "liability_tree_depth": self.liability_tree_depth,
            "split_factor": self.split_factor,
            "asset_reserves": [r.to_dict() for r in self.asset_reserves],
            "asset_reserves_root_hash": self.asset_reserves_root_hash,
            "total_assets": _fmt_exact_usd(tot_assets),
            "surplus_usd": _fmt_exact_usd(surplus),
            "reserve_ratio": ratio_str,
            "verdict": self.verdict,
            "certificate_digest": self.certificate_digest,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SolvencyCertificate:
        if not isinstance(data, Mapping):
            raise TypeError("SolvencyCertificate payload must be a mapping")
        raw_reserves = data["asset_reserves"]
        if not isinstance(raw_reserves, Sequence) or isinstance(raw_reserves, (str, bytes)):
            raise TypeError("asset_reserves must be a sequence")
        raw_ratio = data.get("reserve_ratio")
        parsed_ratio = None if raw_ratio is None else _to_decimal(raw_ratio, "reserve_ratio")
        return cls(
            protocol_version=data["protocol_version"],
            entity_name=data["entity_name"],
            as_of_utc=data["as_of_utc"],
            challenge_nonce=data["challenge_nonce"],
            asset=data["asset"],
            liabilities_root_hash=data["liabilities_root_hash"],
            total_liabilities=_to_decimal(data["total_liabilities"], "total_liabilities"),
            liability_account_count=data["liability_account_count"],
            liability_leaf_count=data["liability_leaf_count"],
            liability_tree_depth=data["liability_tree_depth"],
            split_factor=data["split_factor"],
            asset_reserves=tuple(AssetReserveAttestation.from_dict(r) for r in raw_reserves),
            asset_reserves_root_hash=data["asset_reserves_root_hash"],
            total_assets=_to_decimal(data["total_assets"], "total_assets"),
            surplus_usd=_to_decimal(data["surplus_usd"], "surplus_usd"),
            reserve_ratio=parsed_ratio,
            verdict=data["verdict"],
            certificate_digest=data["certificate_digest"],
        )


# --------------------------------------------------------------------------- Balance Sharding (Exact Decimal Conservation)
def _split_balance_exact(
    balance: Decimal,
    split_factor: int,
    *,
    account_id: str,
    seed: bytes,
) -> List[Decimal]:
    """Deterministically partition ``balance >= 0`` into ``split_factor`` exact non-negative shards.

    Guarantees ``sum(shards) == balance`` identically (0 ULP residual) via
    exact big-integer floor allocation on the account's atomic decimal grid.
    """
    if split_factor == 1:
        return [balance]
    if balance == _ZERO:
        return [_ZERO for _ in range(split_factor)]

    exp = balance.as_tuple().exponent
    frac_digits = -exp if isinstance(exp, int) and exp < 0 else 0
    grid_scale = min(_MAX_FRAC_PLACES, max(_MIN_SPLIT_GRID_SCALE, frac_digits))
    scale_pow = Decimal(10) ** grid_scale
    quantum = Decimal(10) ** (-grid_scale)

    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.traps[Inexact] = True
        total_units_dec = balance * scale_pow
    total_units = int(total_units_dec)
    if Decimal(total_units) * quantum != balance:
        raise ValueError(f"failed exact atomic grid conversion for {balance}")

    weights: List[int] = []
    for idx in range(split_factor):
        digest = _hmac_domain(seed, DOMAIN_PRF_SPLIT, account_id, str(idx))
        weights.append(int.from_bytes(digest[:8], "big") + 1)
    weight_sum = sum(weights)

    shard_units: List[int] = []
    allocated = 0
    for idx in range(split_factor - 1):
        u = (total_units * weights[idx]) // weight_sum
        shard_units.append(u)
        allocated += u
    shard_units.append(total_units - allocated)

    shards: List[Decimal] = []
    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.traps[Inexact] = True
        for u in shard_units:
            val = _ZERO if u == 0 else (Decimal(u) * quantum).normalize()
            shards.append(val)

    if _exact_sum(shards) != balance:
        raise AssertionError("internal conservation invariant violated during balance sharding")
    return shards


# --------------------------------------------------------------------------- Maxwell Merkle-Sum Tree Builder & Prover
def build_merkle_sum_tree(
    liabilities: Sequence[AccountLiability],
    *,
    salt_seed: Optional[Union[bytes, str]] = None,
    split_factor: int = 1,
    shuffle_leaves: bool = True,
) -> MerkleSumTree:
    """Build an immutable Maxwell Merkle-Sum Tree over non-negative client liabilities.

    Rejects empty liabilities, any negative or non-finite balance, duplicate
    unsplit ``account_id``s, mixed assets, or invalid ``split_factor``.
    """
    if isinstance(liabilities, (str, bytes)) or not isinstance(liabilities, Sequence):
        raise TypeError("liabilities must be a non-empty sequence of AccountLiability")
    if len(liabilities) == 0:
        raise ValueError("liabilities must contain at least one AccountLiability")
    if isinstance(split_factor, bool) or not isinstance(split_factor, int) or not (1 <= split_factor <= _MAX_SPLIT_FACTOR):
        raise ValueError(f"split_factor must be an integer in [1, {_MAX_SPLIT_FACTOR}], got {split_factor!r}")
    if not isinstance(shuffle_leaves, bool):
        raise TypeError(f"shuffle_leaves must be bool, got {type(shuffle_leaves).__name__}")

    seed = _normalize_seed(salt_seed)
    seen_ids = set()
    unit_asset: Optional[str] = None
    validated_accounts: List[AccountLiability] = []

    for idx, item in enumerate(liabilities):
        if not isinstance(item, AccountLiability):
            raise TypeError(f"liabilities[{idx}] must be AccountLiability, got {type(item).__name__}")
        bal = _to_decimal(item.balance, f"liabilities[{idx}].balance")
        if bal < _ZERO:
            raise ValueError(f"negative liability balance rejected for {item.account_id!r}: {bal}")
        if item.account_id in seen_ids:
            raise ValueError(f"duplicate account_id rejected: {item.account_id!r}")
        seen_ids.add(item.account_id)
        if unit_asset is None:
            unit_asset = item.asset
        elif item.asset != unit_asset:
            raise ValueError(
                f"mixed liability assets rejected in single Merkle-Sum Tree: {unit_asset!r} vs {item.asset!r}"
            )
        validated_accounts.append(item)

    assert unit_asset is not None

    # Create salted real leaf entries (with optional balance sharding)
    raw_leaves: List[Tuple[str, Decimal, Optional[Tuple[str, str, str, Decimal, str, str, int, int]]]] = []
    for acct in validated_accounts:
        acct_k = acct.split_factor if acct.split_factor is not None else split_factor
        shards = _split_balance_exact(acct.balance, acct_k, account_id=acct.account_id, seed=seed)
        for shard_idx, shard_bal in enumerate(shards):
            acct_nonce = _hmac_hex(seed, DOMAIN_PRF_NONCE, acct.account_id, str(shard_idx))
            salt_hex = _hmac_hex(seed, DOMAIN_PRF_SALT, acct.account_id, str(shard_idx))
            acct_commit = compute_account_commitment(acct.account_id, acct_nonce)
            leaf_hash = compute_leaf_hash(acct_commit, shard_bal, salt_hex)
            raw_leaves.append(
                (
                    leaf_hash,
                    shard_bal,
                    (acct.account_id, acct_nonce, acct_commit, shard_bal, salt_hex, leaf_hash, shard_idx, acct_k),
                )
            )

    real_leaf_count = len(raw_leaves)
    tree_depth = 0 if real_leaf_count == 1 else (real_leaf_count - 1).bit_length()
    padded_leaf_count = 1 << tree_depth

    # Pad odd / non-power-of-two trees with domain-separated zero-balance padding leaves (never duplicate nodes!)
    for pad_idx in range(padded_leaf_count - real_leaf_count):
        pad_salt = _hmac_hex(seed, DOMAIN_PRF_PAD, str(pad_idx))
        pad_hash = compute_padding_leaf_hash(pad_idx, pad_salt)
        raw_leaves.append((pad_hash, _ZERO, None))

    if shuffle_leaves and padded_leaf_count > 1:
        raw_leaves.sort(key=lambda entry: (_hmac_hex(seed, DOMAIN_PRF_PERM, entry[0]), entry[0]))

    # Index positioned real leaves by account_id
    per_account_buckets: Dict[str, List[_LeafRecord]] = {acct.account_id: [] for acct in validated_accounts}
    level_zero: List[Tuple[str, Decimal]] = []
    for leaf_idx, (node_hash, node_sum, meta) in enumerate(raw_leaves):
        level_zero.append((node_hash, node_sum))
        if meta is not None:
            acct_id, acct_nonce, acct_commit, shard_bal, salt_hex, leaf_hash, shard_idx, shard_cnt = meta
            per_account_buckets[acct_id].append(
                _LeafRecord(
                    account_id=acct_id,
                    account_nonce=acct_nonce,
                    account_commitment=acct_commit,
                    balance=shard_bal,
                    salt_hex=salt_hex,
                    leaf_hash=leaf_hash,
                    shard_index=shard_idx,
                    shard_count=shard_cnt,
                    leaf_index=leaf_idx,
                )
            )

    account_leaves: Dict[str, Tuple[_LeafRecord, ...]] = {}
    for acct_id, recs in per_account_buckets.items():
        recs.sort(key=lambda r: r.shard_index)
        account_leaves[acct_id] = tuple(recs)

    # Build internal levels bottom-up with strict non-negativity checks
    levels: List[Tuple[Tuple[str, Decimal], ...]] = [tuple(level_zero)]
    current_level = level_zero
    while len(current_level) > 1:
        next_level: List[Tuple[str, Decimal]] = []
        for i in range(0, len(current_level), 2):
            left_hash, left_sum = current_level[i]
            right_hash, right_sum = current_level[i + 1]
            if left_sum < _ZERO or right_sum < _ZERO:
                raise ValueError(f"negative internal sum invariant violated: {left_sum}, {right_sum}")
            parent_sum = _exact_add(left_sum, right_sum)
            parent_hash = compute_node_hash(left_hash, left_sum, right_hash, right_sum)
            next_level.append((parent_hash, parent_sum))
        levels.append(tuple(next_level))
        current_level = next_level

    root_hash, root_sum = current_level[0]
    expected_total = _exact_sum([acct.balance for acct in validated_accounts])
    if root_sum != expected_total:
        raise AssertionError(f"Merkle-Sum root sum {root_sum} != exact liability total {expected_total}")

    return MerkleSumTree(
        protocol_version=PROTOCOL_MST_VERSION,
        asset=unit_asset,
        root_hash=root_hash,
        total_liabilities=root_sum,
        account_count=len(validated_accounts),
        leaf_count=real_leaf_count,
        padded_leaf_count=padded_leaf_count,
        tree_depth=tree_depth,
        split_factor=split_factor,
        _levels=tuple(levels),
        _account_leaves=account_leaves,
    )


def generate_inclusion_proof(tree: MerkleSumTree, account_id: str) -> List[InclusionProof]:
    """Generate O(log N) privacy-preserving inclusion proof(s) for ``account_id``.

    Returns one ``InclusionProof`` per leaf shard belonging to ``account_id``.
    Contains ONLY the account's own leaf parameters and sibling hashes/sums
    (ZERO other client IDs, nonces, or salts).
    """
    if not isinstance(tree, MerkleSumTree):
        raise TypeError(f"tree must be MerkleSumTree, got {type(tree).__name__}")
    clean_id = _normalize_text(account_id, "account_id")
    records = tree._account_leaves.get(clean_id)
    if records is None:
        raise KeyError(f"account_id {clean_id!r} not found in Merkle-Sum Tree")

    proofs: List[InclusionProof] = []
    for rec in records:
        steps: List[MerkleSumProofStep] = []
        idx = rec.leaf_index
        for level in range(tree.tree_depth):
            if (idx & 1) == 0:
                sib_idx = idx + 1
                sib_pos = "right"
            else:
                sib_idx = idx - 1
                sib_pos = "left"
            sib_hash, sib_sum = tree._levels[level][sib_idx]
            steps.append(
                MerkleSumProofStep(
                    level=level,
                    sibling_position=sib_pos,
                    sibling_hash=sib_hash,
                    sibling_sum=sib_sum,
                )
            )
            idx >>= 1

        proofs.append(
            InclusionProof(
                protocol_version=tree.protocol_version,
                asset=tree.asset,
                account_id=rec.account_id,
                account_nonce=rec.account_nonce,
                account_commitment=rec.account_commitment,
                balance=rec.balance,
                salt_hex=rec.salt_hex,
                leaf_hash=rec.leaf_hash,
                leaf_index=rec.leaf_index,
                shard_index=rec.shard_index,
                shard_count=rec.shard_count,
                steps=tuple(steps),
                root_hash=tree.root_hash,
                total_liabilities=tree.total_liabilities,
                tree_depth=tree.tree_depth,
            )
        )
    return proofs


# --------------------------------------------------------------------------- Independent Inclusion Proof Verifiers
def verify_inclusion_proof(
    proof: Union[InclusionProof, Mapping[str, Any]],
    expected_root_hash: str,
    expected_total_liabilities: DecimalLike,
) -> Tuple[bool, str]:
    """Independently verify one Maxwell Merkle-Sum inclusion proof.

    Checks:
    - Cryptographic format of all hashes, salts, and nonces
    - Exact recomputation of ``account_commitment`` and ``leaf_hash``
    - Strict non-negativity of claimed balance AND EVERY sibling sum along the path
    - Exact bit-level consistency between ``leaf_index`` and ``sibling_position``
    - Exact recomputation of Merkle-Sum root hash and root sum
    - Exact upper bound ``balance <= recomputed_sum == expected_total_liabilities``
    """
    if isinstance(proof, Mapping):
        try:
            proof_obj = InclusionProof.from_dict(proof)
        except (KeyError, TypeError, ValueError) as exc:
            return False, f"malformed inclusion proof payload: {exc}"
    elif isinstance(proof, InclusionProof):
        proof_obj = proof
    else:
        return False, f"proof must be InclusionProof or mapping, got {type(proof).__name__}"

    if not _is_hex_sha256(expected_root_hash):
        return False, "invalid expected_root_hash format"
    expected_total = _try_to_decimal(expected_total_liabilities)
    if expected_total is None or expected_total < _ZERO:
        return False, "invalid or negative expected_total_liabilities"

    if proof_obj.protocol_version != PROTOCOL_MST_VERSION:
        return False, f"unsupported proof protocol_version: {proof_obj.protocol_version!r}"
    if not isinstance(proof_obj.asset, str) or not proof_obj.asset.strip():
        return False, "invalid proof asset"
    if not isinstance(proof_obj.account_id, str) or not proof_obj.account_id.strip():
        return False, "invalid proof account_id"
    if not isinstance(proof_obj.account_nonce, str) or not proof_obj.account_nonce.strip():
        return False, "invalid proof account_nonce"
    if not _is_hex_sha256(proof_obj.account_commitment):
        return False, "invalid proof account_commitment format"
    if not _is_hex_sha256(proof_obj.salt_hex):
        return False, "invalid proof salt_hex format"
    if not _is_hex_sha256(proof_obj.leaf_hash):
        return False, "invalid proof leaf_hash format"
    if not _is_hex_sha256(proof_obj.root_hash):
        return False, "invalid proof root_hash format"

    balance = _try_to_decimal(proof_obj.balance)
    if balance is None:
        return False, "non-finite or invalid leaf balance"
    if balance < _ZERO:
        return False, f"negative leaf balance rejected: {balance}"

    proof_total = _try_to_decimal(proof_obj.total_liabilities)
    if proof_total is None or proof_total < _ZERO:
        return False, "invalid or negative proof total_liabilities"

    if isinstance(proof_obj.leaf_index, bool) or not isinstance(proof_obj.leaf_index, int) or proof_obj.leaf_index < 0:
        return False, f"invalid leaf_index: {proof_obj.leaf_index!r}"
    if isinstance(proof_obj.shard_count, bool) or not isinstance(proof_obj.shard_count, int) or proof_obj.shard_count < 1:
        return False, f"invalid shard_count: {proof_obj.shard_count!r}"
    if (
        isinstance(proof_obj.shard_index, bool)
        or not isinstance(proof_obj.shard_index, int)
        or not (0 <= proof_obj.shard_index < proof_obj.shard_count)
    ):
        return False, f"invalid shard_index {proof_obj.shard_index!r} for shard_count {proof_obj.shard_count!r}"
    if isinstance(proof_obj.tree_depth, bool) or not isinstance(proof_obj.tree_depth, int) or proof_obj.tree_depth < 0:
        return False, f"invalid tree_depth: {proof_obj.tree_depth!r}"

    if not isinstance(proof_obj.steps, (tuple, list)):
        return False, "proof steps must be a sequence"
    depth = len(proof_obj.steps)
    if depth != proof_obj.tree_depth:
        return False, f"tree_depth mismatch: declared {proof_obj.tree_depth}, got {depth} steps"
    if proof_obj.leaf_index >= (1 << depth):
        return False, f"leaf_index {proof_obj.leaf_index} out of bounds for tree_depth {depth}"

    # 1. Verify account_commitment and leaf_hash
    recomputed_acct_commit = compute_account_commitment(proof_obj.account_id, proof_obj.account_nonce)
    if not hmac.compare_digest(recomputed_acct_commit, proof_obj.account_commitment):
        return False, "account_commitment mismatch"

    recomputed_leaf_hash = compute_leaf_hash(recomputed_acct_commit, balance, proof_obj.salt_hex)
    if not hmac.compare_digest(recomputed_leaf_hash, proof_obj.leaf_hash):
        return False, "leaf_hash mismatch"

    # 2. Climb Merkle-Sum path enforcing non-negative sibling sums at EVERY level
    current_hash = recomputed_leaf_hash
    current_sum = balance
    for level, step in enumerate(proof_obj.steps):
        if not isinstance(step, MerkleSumProofStep):
            return False, f"invalid step type at level {level}"
        if isinstance(step.level, bool) or step.level != level:
            return False, f"step level mismatch at level {level}: got {step.level!r}"
        expected_pos = "right" if ((proof_obj.leaf_index >> level) & 1) == 0 else "left"
        if step.sibling_position not in ("left", "right"):
            return False, f"invalid sibling_position at level {level}: {step.sibling_position!r}"
        if step.sibling_position != expected_pos:
            return (
                False,
                f"sibling_position mismatch at level {level}: expected {expected_pos!r}, got {step.sibling_position!r}",
            )
        if not _is_hex_sha256(step.sibling_hash):
            return False, f"invalid sibling_hash format at level {level}"

        sib_sum = _try_to_decimal(step.sibling_sum)
        if sib_sum is None:
            return False, f"non-finite or invalid sibling_sum at level {level}"
        if sib_sum < _ZERO:
            return False, f"negative sibling_sum rejected at level {level}: {sib_sum}"

        if step.sibling_position == "left":
            left_hash, left_sum = step.sibling_hash, sib_sum
            right_hash, right_sum = current_hash, current_sum
        else:
            left_hash, left_sum = current_hash, current_sum
            right_hash, right_sum = step.sibling_hash, sib_sum

        try:
            current_sum = _exact_add(left_sum, right_sum)
            current_hash = compute_node_hash(left_hash, left_sum, right_hash, right_sum)
        except (ValueError, Inexact) as exc:
            return False, f"node recomputation failed at level {level}: {exc}"

    # 3. Verify root sum conservation, upper bound, and root hash
    if balance > current_sum or balance > expected_total:
        return False, f"claimed balance {balance} exceeds total liabilities {expected_total}"
    if current_sum != expected_total:
        return (
            False,
            f"recomputed root sum {canonical_decimal_str(current_sum)} != "
            f"expected_total_liabilities {canonical_decimal_str(expected_total)}",
        )
    if proof_total != expected_total:
        return False, "proof embedded total_liabilities does not match expected_total_liabilities"
    if not hmac.compare_digest(current_hash, expected_root_hash):
        return False, "recomputed root hash does not match expected_root_hash"
    if not hmac.compare_digest(proof_obj.root_hash, expected_root_hash):
        return False, "proof embedded root_hash does not match expected_root_hash"

    return True, "verified"


def verify_account_inclusion_proofs(
    proofs: Sequence[InclusionProof],
    account_id: str,
    expected_balance: DecimalLike,
    expected_root_hash: str,
    expected_total_liabilities: DecimalLike,
) -> Tuple[bool, str]:
    """Verify the complete set of shard inclusion proofs for one account (prevents duplicate-leaf replay)."""
    if not isinstance(proofs, Sequence) or isinstance(proofs, (str, bytes)) or len(proofs) == 0:
        return False, "proofs must be a non-empty sequence"
    clean_id = _normalize_text(account_id, "account_id")
    exp_bal = _try_to_decimal(expected_balance)
    if exp_bal is None or exp_bal < _ZERO:
        return False, "invalid or negative expected_balance"

    seen_leaf_indices = set()
    seen_shard_indices = set()
    expected_shard_count = len(proofs)
    shard_balances: List[Decimal] = []

    for idx, proof in enumerate(proofs):
        ok, reason = verify_inclusion_proof(proof, expected_root_hash, expected_total_liabilities)
        if not ok:
            return False, f"shard[{idx}] failed inclusion verification: {reason}"
        if proof.account_id != clean_id:
            return False, f"shard[{idx}] belongs to {proof.account_id!r}, expected {clean_id!r}"
        if proof.shard_count != expected_shard_count:
            return (
                False,
                f"shard[{idx}] declared shard_count={proof.shard_count}, got {expected_shard_count} proofs",
            )
        if proof.leaf_index in seen_leaf_indices:
            return False, f"duplicate leaf_index {proof.leaf_index} detected across shards (double-counting attack)"
        if proof.shard_index in seen_shard_indices:
            return False, f"duplicate shard_index {proof.shard_index} detected"
        seen_leaf_indices.add(proof.leaf_index)
        seen_shard_indices.add(proof.shard_index)
        shard_balances.append(_to_decimal(proof.balance, "balance"))

    if seen_shard_indices != set(range(expected_shard_count)):
        return False, "incomplete shard_index set"

    total_proven = _exact_sum(shard_balances)
    if total_proven != exp_bal:
        return (
            False,
            f"proven shard sum {canonical_decimal_str(total_proven)} != "
            f"expected_balance {canonical_decimal_str(exp_bal)}",
        )
    return True, "verified"


# --------------------------------------------------------------------------- Reserve Commitments & Solvency Certificates
def _canonical_reserve_source_key(res: AssetReserveAttestation) -> Tuple[str, str, str]:
    """Canonical `(venue, wallet_or_account_ref, asset)` identity preventing reserve double-counting."""
    return (
        res.venue.strip().lower(),
        res.wallet_or_account_ref.strip().lower(),
        res.asset.strip().upper(),
    )


def compute_reserves_root_hash(asset_reserves: Sequence[AssetReserveAttestation]) -> str:
    """Compute SHA-256 commitment over the ordered sequence of read-only asset reserve attestations."""
    item_hashes: List[str] = []
    for idx, res in enumerate(asset_reserves):
        if not isinstance(res, AssetReserveAttestation):
            raise TypeError(f"asset_reserves[{idx}] must be AssetReserveAttestation")
        bal = _to_decimal(res.balance, f"asset_reserves[{idx}].balance")
        if bal < _ZERO:
            raise ValueError(f"negative asset reserve balance rejected at index {idx}: {bal}")
        item_hash = _hash_domain(
            DOMAIN_RESERVE_ITEM,
            res.venue,
            res.wallet_or_account_ref,
            res.asset,
            canonical_decimal_str(bal),
            res.snapshot_utc,
            res.proof_method,
            res.block_or_seq or "",
        )
        item_hashes.append(item_hash)
    return _hash_domain(DOMAIN_RESERVE_ROOT, str(len(item_hashes)), *item_hashes)


def compute_certificate_digest(certificate: SolvencyCertificate) -> str:
    """Compute tamper-evident SHA-256 digest binding every field of a SolvencyCertificate."""
    ratio_field = "NONE" if certificate.reserve_ratio is None else canonical_decimal_str(certificate.reserve_ratio)
    return _hash_domain(
        DOMAIN_CERTIFICATE,
        certificate.protocol_version,
        certificate.entity_name,
        certificate.as_of_utc,
        certificate.challenge_nonce,
        certificate.asset,
        certificate.liabilities_root_hash,
        canonical_decimal_str(certificate.total_liabilities),
        str(certificate.liability_account_count),
        str(certificate.liability_leaf_count),
        str(certificate.liability_tree_depth),
        str(certificate.split_factor),
        certificate.asset_reserves_root_hash,
        str(len(certificate.asset_reserves)),
        canonical_decimal_str(certificate.total_assets),
        canonical_decimal_str(certificate.surplus_usd),
        ratio_field,
        certificate.verdict,
    )


def _scan_text_for_secrets(text: str, location: str, findings: List[str]) -> None:
    upper = text.upper()
    for pat in _FORBIDDEN_SECRET_PATTERNS:
        if pat in upper:
            findings.append(f"forbidden secret pattern {pat!r} detected in {location}")


def _scan_mapping_keys(obj: Any, path: str, findings: List[str]) -> None:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            key_str = str(k)
            if key_str.lower() in _FORBIDDEN_SECRET_KEYS:
                findings.append(f"forbidden secret key {key_str!r} at {path}")
            _scan_mapping_keys(v, f"{path}.{key_str}", findings)
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _scan_mapping_keys(item, f"{path}[{idx}]", findings)


def _collect_string_values(obj: Any, out: List[str]) -> None:
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, Mapping):
        for v in obj.values():
            _collect_string_values(v, out)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _collect_string_values(item, out)


def audit_zero_secret_payload(
    certificate: SolvencyCertificate,
    sample_proofs: Optional[Sequence[Union[InclusionProof, Mapping[str, Any]]]] = None,
) -> Tuple[bool, List[str]]:
    """Audit certificate (and optional sample proofs) for private-key patterns and cross-client leaks."""
    findings: List[str] = []

    try:
        cert_dict = certificate.to_dict()
        cert_json = json.dumps(cert_dict, allow_nan=False, sort_keys=True)
    except (ValueError, TypeError) as exc:
        return False, [f"certificate failed strict JSON serialization: {exc}"]

    _scan_mapping_keys(cert_dict, "certificate", findings)
    _scan_text_for_secrets(certificate.entity_name, "certificate.entity_name", findings)
    _scan_text_for_secrets(certificate.challenge_nonce, "certificate.challenge_nonce", findings)

    cert_free_text_fields: List[str] = [certificate.entity_name, certificate.challenge_nonce]
    for idx, res in enumerate(certificate.asset_reserves):
        _scan_text_for_secrets(res.venue, f"asset_reserves[{idx}].venue", findings)
        _scan_text_for_secrets(res.wallet_or_account_ref, f"asset_reserves[{idx}].wallet_or_account_ref", findings)
        _scan_text_for_secrets(res.proof_method, f"asset_reserves[{idx}].proof_method", findings)
        cert_free_text_fields.extend([res.venue, res.wallet_or_account_ref, res.proof_method])
        if res.block_or_seq:
            _scan_text_for_secrets(res.block_or_seq, f"asset_reserves[{idx}].block_or_seq", findings)
            cert_free_text_fields.append(res.block_or_seq)

    cert_free_text_set = set(cert_free_text_fields)
    cert_free_text_blob = "\n".join(cert_free_text_fields)

    if sample_proofs is not None:
        if isinstance(sample_proofs, (str, bytes)) or not isinstance(sample_proofs, Sequence):
            return False, ["sample_proofs must be a sequence of InclusionProof"]

        serialized_proofs: List[Tuple[InclusionProof, str, set[str]]] = []
        for idx, raw_proof in enumerate(sample_proofs):
            if isinstance(raw_proof, Mapping):
                try:
                    proof = InclusionProof.from_dict(raw_proof)
                except (KeyError, TypeError, ValueError) as exc:
                    findings.append(f"sample_proofs[{idx}] malformed proof mapping: {exc}")
                    continue
            elif isinstance(raw_proof, InclusionProof):
                proof = raw_proof
            else:
                findings.append(f"sample_proofs[{idx}] invalid proof type: {type(raw_proof).__name__}")
                continue

            try:
                p_dict = proof.to_dict()
                p_json = json.dumps(p_dict, allow_nan=False, sort_keys=True)
            except (ValueError, TypeError) as exc:
                findings.append(f"sample_proofs[{idx}] failed strict JSON serialization: {exc}")
                continue
            _scan_mapping_keys(p_dict, f"sample_proofs[{idx}]", findings)
            _scan_text_for_secrets(proof.account_id, f"sample_proofs[{idx}].account_id", findings)

            p_non_protocol = {k: v for k, v in p_dict.items() if k not in ("protocol_version", "asset")}
            p_non_protocol_json = json.dumps(p_non_protocol, allow_nan=False, sort_keys=True)
            p_strings: List[str] = []
            _collect_string_values(p_non_protocol, p_strings)
            serialized_proofs.append((proof, p_non_protocol_json, set(p_strings)))

            # Verify certificate never leaks client nonces, salts, or account IDs
            if proof.account_nonce and proof.account_nonce in cert_json:
                findings.append(f"client account_nonce from sample_proofs[{idx}] leaked in certificate")
            if proof.salt_hex and proof.salt_hex in cert_json:
                findings.append(f"client salt_hex from sample_proofs[{idx}] leaked in certificate")
            if proof.account_id in cert_free_text_set or (
                len(proof.account_id) >= 4 and proof.account_id in cert_free_text_blob
            ):
                findings.append(f"client account_id from sample_proofs[{idx}] leaked in certificate")

        # Cross-client isolation across proofs belonging to distinct accounts
        for i, (p_a, json_a, strings_a) in enumerate(serialized_proofs):
            for j, (p_b, _, _) in enumerate(serialized_proofs):
                if i == j or p_a.account_id == p_b.account_id:
                    continue
                if p_b.account_nonce and p_b.account_nonce in json_a:
                    findings.append(f"cross-client leak: proof[{j}] account_nonce found in proof[{i}]")
                if p_b.salt_hex and p_b.salt_hex in json_a:
                    findings.append(f"cross-client leak: proof[{j}] salt_hex found in proof[{i}]")
                if p_b.account_id in strings_a or (len(p_b.account_id) >= 4 and p_b.account_id in json_a):
                    findings.append(f"cross-client leak: proof[{j}] account_id found in proof[{i}]")

    return (len(findings) == 0), findings


def issue_solvency_certificate(
    liabilities: Union[Sequence[AccountLiability], MerkleSumTree],
    asset_reserves: Sequence[AssetReserveAttestation],
    as_of_utc: TimestampLike,
    challenge_nonce: Optional[str] = None,
    *,
    entity_name: str = "APEX Institutional Fund",
    salt_seed: Optional[Union[bytes, str]] = None,
    split_factor: int = 1,
    shuffle_leaves: bool = True,
) -> SolvencyCertificate:
    """Issue a tamper-evident Proof-of-Solvency certificate binding assets and Merkle-Sum liabilities.

    ``liabilities`` may be either a sequence of ``AccountLiability`` records or
    a prebuilt ``MerkleSumTree`` (enabling reuse of CSPRNG-salted trees).
    """
    if isinstance(liabilities, MerkleSumTree):
        tree = liabilities
    else:
        tree = build_merkle_sum_tree(
            liabilities,
            salt_seed=salt_seed,
            split_factor=split_factor,
            shuffle_leaves=shuffle_leaves,
        )

    if isinstance(asset_reserves, (str, bytes)) or not isinstance(asset_reserves, Sequence):
        raise TypeError("asset_reserves must be a sequence of AssetReserveAttestation")

    seen_reserve_sources: set[Tuple[str, str, str]] = set()
    validated_reserves: List[AssetReserveAttestation] = []
    for idx, res in enumerate(asset_reserves):
        if not isinstance(res, AssetReserveAttestation):
            raise TypeError(f"asset_reserves[{idx}] must be AssetReserveAttestation, got {type(res).__name__}")
        if res.asset != tree.asset:
            raise ValueError(
                f"asset_reserves[{idx}] asset {res.asset!r} does not match liability tree asset {tree.asset!r}"
            )
        bal = _to_decimal(res.balance, f"asset_reserves[{idx}].balance")
        if bal < _ZERO:
            raise ValueError(f"negative asset reserve balance rejected at index {idx}: {bal}")
        source_key = _canonical_reserve_source_key(res)
        if source_key in seen_reserve_sources:
            raise ValueError(
                f"duplicate asset reserve source rejected at index {idx}: "
                f"venue={res.venue!r}, wallet_or_account_ref={res.wallet_or_account_ref!r}, asset={res.asset!r}"
            )
        seen_reserve_sources.add(source_key)
        validated_reserves.append(res)

    clean_entity = _normalize_text(entity_name, "entity_name")
    clean_as_of = _normalize_utc_timestamp(as_of_utc, "as_of_utc")
    if challenge_nonce is None:
        clean_nonce = secrets.token_hex(32)
    else:
        clean_nonce = _normalize_text(challenge_nonce, "challenge_nonce")

    reserves_tuple = tuple(validated_reserves)
    reserves_root = compute_reserves_root_hash(reserves_tuple)
    total_assets = _exact_sum([r.balance for r in reserves_tuple])
    total_liabilities = tree.total_liabilities
    surplus = _exact_sub(total_assets, total_liabilities)
    ratio = _compute_reserve_ratio(total_assets, total_liabilities)
    verdict = VERDICT_SOLVENT if total_assets >= total_liabilities else VERDICT_INSOLVENT

    draft = SolvencyCertificate(
        protocol_version=PROTOCOL_CERT_VERSION,
        entity_name=clean_entity,
        as_of_utc=clean_as_of,
        challenge_nonce=clean_nonce,
        asset=tree.asset,
        liabilities_root_hash=tree.root_hash,
        total_liabilities=total_liabilities,
        liability_account_count=tree.account_count,
        liability_leaf_count=tree.leaf_count,
        liability_tree_depth=tree.tree_depth,
        split_factor=tree.split_factor,
        asset_reserves=reserves_tuple,
        asset_reserves_root_hash=reserves_root,
        total_assets=total_assets,
        surplus_usd=surplus,
        reserve_ratio=ratio,
        verdict=verdict,
        certificate_digest="0" * 64,
    )
    digest = compute_certificate_digest(draft)
    cert = SolvencyCertificate(
        protocol_version=draft.protocol_version,
        entity_name=draft.entity_name,
        as_of_utc=draft.as_of_utc,
        challenge_nonce=draft.challenge_nonce,
        asset=draft.asset,
        liabilities_root_hash=draft.liabilities_root_hash,
        total_liabilities=draft.total_liabilities,
        liability_account_count=draft.liability_account_count,
        liability_leaf_count=draft.liability_leaf_count,
        liability_tree_depth=draft.liability_tree_depth,
        split_factor=draft.split_factor,
        asset_reserves=draft.asset_reserves,
        asset_reserves_root_hash=draft.asset_reserves_root_hash,
        total_assets=draft.total_assets,
        surplus_usd=draft.surplus_usd,
        reserve_ratio=draft.reserve_ratio,
        verdict=draft.verdict,
        certificate_digest=digest,
    )

    audit_ok, audit_findings = audit_zero_secret_payload(cert)
    if not audit_ok:
        raise ValueError(f"zero-secret safety boundary violated during issuance: {'; '.join(audit_findings)}")
    return cert


def _tampered_result(
    reason: str,
    *,
    cert: Optional[SolvencyCertificate] = None,
    sample_checked: int = 0,
    sample_valid: int = 0,
    audit_ok: bool = False,
    audit_findings: Optional[List[str]] = None,
) -> Dict[str, Any]:
    findings = list(audit_findings) if audit_findings is not None else []
    total_assets_str = "0.00"
    total_liab_str = "0.00"
    surplus_str = "0.00"
    deficit_str = "0.00"
    ratio_str: Optional[str] = None
    if cert is not None:
        ta = _try_to_decimal(cert.total_assets)
        tl = _try_to_decimal(cert.total_liabilities)
        su = _try_to_decimal(cert.surplus_usd)
        rr = None if cert.reserve_ratio is None else _try_to_decimal(cert.reserve_ratio)
        if ta is not None:
            total_assets_str = _fmt_exact_usd(ta)
        if tl is not None:
            total_liab_str = _fmt_exact_usd(tl)
        if su is not None:
            surplus_str = _fmt_exact_usd(su)
            deficit_str = _fmt_exact_usd(-su) if su < _ZERO else "0.00"
        if rr is not None:
            ratio_str = canonical_decimal_str(rr)
    return {
        "valid": False,
        "integrity_valid": False,
        "is_solvent": False,
        "verdict": VERDICT_TAMPERED,
        "reason": reason,
        "asset": cert.asset if cert is not None and isinstance(cert.asset, str) else "",
        "as_of_utc": cert.as_of_utc if cert is not None and isinstance(cert.as_of_utc, str) else "",
        "challenge_nonce": cert.challenge_nonce if cert is not None and isinstance(cert.challenge_nonce, str) else "",
        "total_assets_usd": total_assets_str,
        "total_liabilities_usd": total_liab_str,
        "surplus_usd": surplus_str,
        "deficit_usd": deficit_str,
        "reserve_ratio": ratio_str,
        "liabilities_root_hash": cert.liabilities_root_hash if cert is not None else "",
        "asset_reserves_root_hash": cert.asset_reserves_root_hash if cert is not None else "",
        "certificate_digest": cert.certificate_digest if cert is not None else "",
        "sample_proofs_checked": sample_checked,
        "sample_proofs_valid": sample_valid,
        "zero_secret_audit_passed": audit_ok,
        "zero_secret_audit_findings": findings,
    }


def verify_solvency_certificate(
    certificate: Union[SolvencyCertificate, Mapping[str, Any]],
    sample_proofs: Optional[Sequence[InclusionProof]] = None,
    *,
    expected_challenge_nonce: Optional[str] = None,
    expected_as_of_utc: Optional[TimestampLike] = None,
) -> Dict[str, Any]:
    """Independently verify a SolvencyCertificate, reserve totals, digest, zero-secret audit, and optional sample proofs.

    Returns a strictly JSON-safe dictionary containing:
    - ``verdict``: ``SOLVENT_VERIFIED``, ``INSOLVENT_DEFICIT``, or ``TAMPERED_INVALID``
    - ``reserve_ratio``: exact conservative ``ROUND_DOWN`` Decimal string (or ``None`` if zero liabilities)
    - ``surplus_usd`` / ``deficit_usd``: exact Decimal USD strings
    - ``zero_secret_audit_passed`` & ``zero_secret_audit_findings``
    """
    if isinstance(certificate, Mapping):
        try:
            cert = SolvencyCertificate.from_dict(certificate)
        except (KeyError, TypeError, ValueError) as exc:
            return _tampered_result(f"malformed SolvencyCertificate payload: {exc}")
    elif isinstance(certificate, SolvencyCertificate):
        cert = certificate
    else:
        return _tampered_result(f"certificate must be SolvencyCertificate or mapping, got {type(certificate).__name__}")

    # Basic structural and format checks
    if cert.protocol_version != PROTOCOL_CERT_VERSION:
        return _tampered_result(f"unsupported protocol_version: {cert.protocol_version!r}", cert=cert)
    if not isinstance(cert.entity_name, str) or not cert.entity_name.strip():
        return _tampered_result("invalid entity_name", cert=cert)
    try:
        canonical_as_of = _normalize_utc_timestamp(cert.as_of_utc, "as_of_utc")
    except (ValueError, TypeError) as exc:
        return _tampered_result(f"invalid as_of_utc timestamp: {exc}", cert=cert)
    if cert.as_of_utc != canonical_as_of:
        return _tampered_result("non-canonical as_of_utc timestamp", cert=cert)
    if not isinstance(cert.challenge_nonce, str) or not cert.challenge_nonce.strip():
        return _tampered_result("invalid challenge_nonce", cert=cert)
    if not isinstance(cert.asset, str) or not cert.asset.strip() or cert.asset != cert.asset.strip().upper():
        return _tampered_result(f"invalid asset: {cert.asset!r}", cert=cert)
    if not _is_hex_sha256(cert.liabilities_root_hash):
        return _tampered_result("invalid liabilities_root_hash format", cert=cert)
    if not _is_hex_sha256(cert.asset_reserves_root_hash):
        return _tampered_result("invalid asset_reserves_root_hash format", cert=cert)
    if not _is_hex_sha256(cert.certificate_digest):
        return _tampered_result("invalid certificate_digest format", cert=cert)

    # Replay protection checks if verifier pinned expected nonce / timestamp
    if expected_challenge_nonce is not None:
        if not hmac.compare_digest(cert.challenge_nonce, expected_challenge_nonce.strip()):
            return _tampered_result("challenge_nonce replay mismatch", cert=cert)
    if expected_as_of_utc is not None:
        try:
            exp_ts = _normalize_utc_timestamp(expected_as_of_utc, "expected_as_of_utc")
        except (ValueError, TypeError) as exc:
            return _tampered_result(f"invalid expected_as_of_utc: {exc}", cert=cert)
        if cert.as_of_utc != exp_ts:
            return _tampered_result(f"as_of_utc mismatch: expected {exp_ts}, got {cert.as_of_utc}", cert=cert)

    # Counts sanity
    if (
        isinstance(cert.liability_account_count, bool)
        or not isinstance(cert.liability_account_count, int)
        or cert.liability_account_count < 1
    ):
        return _tampered_result("invalid liability_account_count", cert=cert)
    if (
        isinstance(cert.liability_leaf_count, bool)
        or not isinstance(cert.liability_leaf_count, int)
        or cert.liability_leaf_count < cert.liability_account_count
    ):
        return _tampered_result("invalid liability_leaf_count", cert=cert)
    if (
        isinstance(cert.liability_tree_depth, bool)
        or not isinstance(cert.liability_tree_depth, int)
        or cert.liability_tree_depth < 0
    ):
        return _tampered_result("invalid liability_tree_depth", cert=cert)
    expected_min_depth = 0 if cert.liability_leaf_count == 1 else (cert.liability_leaf_count - 1).bit_length()
    if cert.liability_tree_depth != expected_min_depth:
        return _tampered_result(
            f"liability_tree_depth {cert.liability_tree_depth} inconsistent with leaf_count {cert.liability_leaf_count}",
            cert=cert,
        )
    if (
        isinstance(cert.split_factor, bool)
        or not isinstance(cert.split_factor, int)
        or not (1 <= cert.split_factor <= _MAX_SPLIT_FACTOR)
    ):
        return _tampered_result("invalid split_factor", cert=cert)

    # Non-negative finite totals and reserve recomputation
    tot_liab = _try_to_decimal(cert.total_liabilities)
    tot_assets_claimed = _try_to_decimal(cert.total_assets)
    surplus_claimed = _try_to_decimal(cert.surplus_usd)
    if tot_liab is None or tot_liab < _ZERO:
        return _tampered_result("invalid or negative total_liabilities", cert=cert)
    if tot_assets_claimed is None or tot_assets_claimed < _ZERO:
        return _tampered_result("invalid or negative total_assets", cert=cert)
    if surplus_claimed is None:
        return _tampered_result("invalid or non-finite surplus_usd", cert=cert)

    if not isinstance(cert.asset_reserves, (tuple, list)):
        return _tampered_result("invalid asset_reserves container", cert=cert)

    seen_reserve_sources: set[Tuple[str, str, str]] = set()
    reserve_balances: List[Decimal] = []
    for idx, res in enumerate(cert.asset_reserves):
        if not isinstance(res, AssetReserveAttestation):
            return _tampered_result(f"asset_reserves[{idx}] is not AssetReserveAttestation", cert=cert)
        if res.asset != cert.asset:
            return _tampered_result(
                f"asset_reserves[{idx}] asset {res.asset!r} != certificate asset {cert.asset!r}",
                cert=cert,
            )
        r_bal = _try_to_decimal(res.balance)
        if r_bal is None or r_bal < _ZERO:
            return _tampered_result(f"negative or non-finite reserve balance at index {idx}", cert=cert)
        if (
            not isinstance(res.venue, str)
            or not res.venue.strip()
            or not isinstance(res.wallet_or_account_ref, str)
            or not res.wallet_or_account_ref.strip()
        ):
            return _tampered_result(f"invalid reserve venue or wallet_or_account_ref at index {idx}", cert=cert)
        source_key = _canonical_reserve_source_key(res)
        if source_key in seen_reserve_sources:
            return _tampered_result(
                f"duplicate asset reserve source detected at index {idx}: "
                f"venue={res.venue!r}, wallet_or_account_ref={res.wallet_or_account_ref!r} (double-counting attack)",
                cert=cert,
            )
        seen_reserve_sources.add(source_key)
        reserve_balances.append(r_bal)

    recomputed_total_assets = _exact_sum(reserve_balances)
    if recomputed_total_assets != tot_assets_claimed:
        return _tampered_result(
            f"total_assets mismatch: sum(asset_reserves)={_fmt_exact_usd(recomputed_total_assets)} "
            f"!= declared {_fmt_exact_usd(tot_assets_claimed)}",
            cert=cert,
        )

    try:
        recomputed_reserves_root = compute_reserves_root_hash(cert.asset_reserves)
    except (ValueError, TypeError) as exc:
        return _tampered_result(f"failed recomputing asset_reserves_root_hash: {exc}", cert=cert)
    if not hmac.compare_digest(recomputed_reserves_root, cert.asset_reserves_root_hash):
        return _tampered_result("asset_reserves_root_hash mismatch", cert=cert)

    recomputed_surplus = _exact_sub(recomputed_total_assets, tot_liab)
    if recomputed_surplus != surplus_claimed:
        return _tampered_result(
            f"surplus_usd mismatch: recomputed {_fmt_exact_usd(recomputed_surplus)} "
            f"!= declared {_fmt_exact_usd(surplus_claimed)}",
            cert=cert,
        )

    recomputed_ratio = _compute_reserve_ratio(recomputed_total_assets, tot_liab)
    claimed_ratio = None if cert.reserve_ratio is None else _try_to_decimal(cert.reserve_ratio)
    if (recomputed_ratio is None) != (claimed_ratio is None) or (
        recomputed_ratio is not None and claimed_ratio != recomputed_ratio
    ):
        return _tampered_result("reserve_ratio mismatch", cert=cert)

    expected_verdict = VERDICT_SOLVENT if recomputed_total_assets >= tot_liab else VERDICT_INSOLVENT
    if cert.verdict != expected_verdict:
        return _tampered_result(
            f"verdict mismatch: declared {cert.verdict!r}, accounting requires {expected_verdict!r}",
            cert=cert,
        )

    # Cryptographic certificate digest verification
    recomputed_digest = compute_certificate_digest(cert)
    if not hmac.compare_digest(recomputed_digest, cert.certificate_digest):
        return _tampered_result("certificate_digest mismatch", cert=cert)

    # Zero-secret and cross-client privacy audit
    audit_ok, audit_findings = audit_zero_secret_payload(cert, sample_proofs=sample_proofs)
    if not audit_ok:
        return _tampered_result(
            f"zero-secret / privacy audit failed: {'; '.join(audit_findings)}",
            cert=cert,
            audit_ok=False,
            audit_findings=audit_findings,
        )

    # Optional sample inclusion proofs verification
    sample_checked = 0
    sample_valid = 0
    if sample_proofs is not None:
        if isinstance(sample_proofs, (str, bytes)) or not isinstance(sample_proofs, Sequence):
            return _tampered_result("sample_proofs must be a sequence of InclusionProof", cert=cert, audit_ok=True)
        seen_leaf_owners: Dict[int, str] = {}
        for idx, raw_proof in enumerate(sample_proofs):
            sample_checked += 1
            ok, p_reason = verify_inclusion_proof(raw_proof, cert.liabilities_root_hash, tot_liab)
            if not ok:
                return _tampered_result(
                    f"sample_proofs[{idx}] failed verification: {p_reason}",
                    cert=cert,
                    sample_checked=sample_checked,
                    sample_valid=sample_valid,
                    audit_ok=True,
                )
            p_obj = InclusionProof.from_dict(raw_proof) if isinstance(raw_proof, Mapping) else raw_proof
            if p_obj.asset != cert.asset:
                return _tampered_result(
                    f"sample_proofs[{idx}] asset {p_obj.asset!r} != certificate asset {cert.asset!r}",
                    cert=cert,
                    sample_checked=sample_checked,
                    sample_valid=sample_valid,
                    audit_ok=True,
                )
            if p_obj.tree_depth != cert.liability_tree_depth:
                return _tampered_result(
                    f"sample_proofs[{idx}] tree_depth {p_obj.tree_depth} != certificate depth {cert.liability_tree_depth}",
                    cert=cert,
                    sample_checked=sample_checked,
                    sample_valid=sample_valid,
                    audit_ok=True,
                )
            prev_hash = seen_leaf_owners.get(p_obj.leaf_index)
            if prev_hash is not None and not hmac.compare_digest(prev_hash, p_obj.leaf_hash):
                return _tampered_result(
                    f"conflicting leaf_hash for leaf_index {p_obj.leaf_index}",
                    cert=cert,
                    sample_checked=sample_checked,
                    sample_valid=sample_valid,
                    audit_ok=True,
                )
            seen_leaf_owners[p_obj.leaf_index] = p_obj.leaf_hash
            sample_valid += 1

    is_solvent = expected_verdict == VERDICT_SOLVENT
    deficit = -recomputed_surplus if recomputed_surplus < _ZERO else _ZERO
    reason = (
        "solvency cryptographically verified"
        if is_solvent
        else f"under-collateralized deficit of {_fmt_exact_usd(recomputed_surplus)} {cert.asset}"
    )

    return {
        "valid": is_solvent,
        "integrity_valid": True,
        "is_solvent": is_solvent,
        "verdict": expected_verdict,
        "reason": reason,
        "asset": cert.asset,
        "as_of_utc": cert.as_of_utc,
        "challenge_nonce": cert.challenge_nonce,
        "total_assets_usd": _fmt_exact_usd(recomputed_total_assets),
        "total_liabilities_usd": _fmt_exact_usd(tot_liab),
        "surplus_usd": _fmt_exact_usd(recomputed_surplus),
        "deficit_usd": _fmt_exact_usd(deficit),
        "reserve_ratio": None if recomputed_ratio is None else canonical_decimal_str(recomputed_ratio),
        "liabilities_root_hash": cert.liabilities_root_hash,
        "asset_reserves_root_hash": cert.asset_reserves_root_hash,
        "certificate_digest": cert.certificate_digest,
        "sample_proofs_checked": sample_checked,
        "sample_proofs_valid": sample_valid,
        "zero_secret_audit_passed": True,
        "zero_secret_audit_findings": [],
    }


# --------------------------------------------------------------------------- Pure Adapter for FundAdminLedger Statements
def liabilities_from_fund_statements(
    statements_payload: Mapping[str, Any],
    *,
    asset: str = "USD",
    include_accrued_fees_as_gp_liability: bool = True,
    gp_account_id: str = "APEX_GP_ACCRUED_FEES",
) -> List[AccountLiability]:
    """Convert ``FundAdminLedger.lp_statements()`` JSON dict into exact ``AccountLiability`` entries.

    Preserves exact FundAdminLedger conservation:
    ``sum(LP_net_capital) + accrued_fees == Gross_Fund_NAV``.
    Operates purely on plain dicts (zero cross-module imports).
    """
    if not isinstance(statements_payload, Mapping):
        raise TypeError("statements_payload must be a mapping")
    raw_stmts = statements_payload.get("statements")
    if not isinstance(raw_stmts, Sequence) or isinstance(raw_stmts, (str, bytes)):
        raise ValueError("statements_payload['statements'] must be a sequence")

    clean_asset = _normalize_asset(asset, "asset")
    out: List[AccountLiability] = []
    for idx, stmt in enumerate(raw_stmts):
        if not isinstance(stmt, Mapping):
            raise TypeError(f"statements[{idx}] must be a mapping")
        lp_id = _normalize_text(stmt["lp_id"], f"statements[{idx}].lp_id")
        net_cap = _to_decimal(stmt["net_capital_usd"], f"statements[{idx}].net_capital_usd")
        out.append(AccountLiability(account_id=lp_id, balance=net_cap, asset=clean_asset, account_class="LP"))

    if include_accrued_fees_as_gp_liability:
        summary = statements_payload.get("fund_summary", {})
        if isinstance(summary, Mapping) and "total_accrued_fees_usd" in summary:
            accrued = _to_decimal(summary["total_accrued_fees_usd"], "fund_summary.total_accrued_fees_usd")
            if accrued > _ZERO:
                out.append(
                    AccountLiability(
                        account_id=_normalize_text(gp_account_id, "gp_account_id"),
                        balance=accrued,
                        asset=clean_asset,
                        account_class="GP_FEES",
                    )
                )

    return out
