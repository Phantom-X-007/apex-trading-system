"""APEX Wave 16A Systemic Infrastructure Engine #4 — External Venue Settlement, Fill, Funding, Transfer & Outage Reconciliation Engine.

Why this module exists (closing `gpt-6.2-sol (high)` Systemic Blind Spot #4)
---------------------------------------------------------------------------
Internal double-entry cash conservation NEVER proves that external exchanges and
blockchain rails settled the same amounts. At institutional multi-venue scale
($200k -> $10M+ across Hyperliquid, HIP-3 Builder markets, Binance USD-M, OKX,
Bybit, Deribit, and Intafaced), real-money leaks and operational halts happen
outside the internal ledger through five distinct external failure modes:

1. **Missing / Ghost Fills:**
   An order fills on an exchange during a WebSocket/API disconnect while the
   internal OMS times out, creating an unknown unhedged position
   (`MISSING_EXTERNAL_FILL`), or the internal OMS books a phantom fill that the
   exchange never confirmed (`GHOST_INTERNAL_FILL`).
2. **Fee-Tier & Rebate Drift:**
   The exchange bills a higher taker/maker fee (e.g., `4.50 bp` base tier) than
   the OMS modeled (`1.50 bp` maker or `-0.30 bp` VIP rebate), causing silent
   compounding edge bleed (`FEE_DRIFT_WARN` / `FEE_DRIFT_HALT`).
3. **Funding Settlement Mismatches & Duplicate Settlement IDs:**
   An exchange settles funding on an unexpected hourly/4h/8h clock window,
   diverges in payment amount or sign convention (`positive rate = long pays`),
   misses a required interval in a coverage window, or re-emits a duplicate
   settlement ID on reconnect (`DUPLICATE_FUNDING_SETTLEMENT_ID` idempotent
   dedup; `CONFLICTING_DUPLICATE_FUNDING_ID` hard halt).
4. **Delayed / Stranded Cross-Venue Bridge & Transfer Credits:**
   Capital is debited from Venue A, but the matching credit on Venue B either
   breaks conservation (`outflow != inflow + fee`) or stalls past the transit
   SLA (`TRANSFER_OVERDUE_HALT`).
5. **Post-Outage Position & Equity Divergence:**
   After a venue outage, API restart, or clock fault, the internal shadow
   balance or per-symbol signed position diverges from the exchange snapshot
   beyond tolerance (`$1.00` USD equity or `1e-6` base qty), requiring an
   immediate fail-closed `RECON_BREAK_HALT` that blocks ALL new position
   openings (`openings_allowed = False`) while keeping risk reductions 100%
   unblockable (`reductions_allowed = True`).

Formal Mathematical Specification & Invariants (`docs/GROUND_TRUTH.md` §0, §1, §4, §6)
-------------------------------------------------------------------------------------
- **Exact Fixed-Point Monetary Arithmetic (`decimal.Decimal`, `ROUND_HALF_UP`):**
  All intermediate calculations run in a 28-digit `Decimal` context with
  `ROUND_HALF_UP` (zero binary floats in accounting arithmetic). Canonical
  reporting quantizes USD amounts to `$0.01` (`USD_QUANT`), base quantities to
  `1e-8` (`QTY_QUANT`), basis points to `0.0001 bp` (`BP_QUANT`), and raw
  funding rates to `1e-8` (`RATE_QUANT`). Exact unrounded `Decimal` sums are
  compared against tolerances before presentation quantization so sub-cent
  multi-fill accumulations never trigger phantom rounding breaks.
- **Fill & Fee Equations:**
  - Trade notional: ``N = qty * price`` (`qty > 0`, `price > 0`).
  - Effective fee rate in bps: ``fee_bp = (fee_usd / N) * 10_000``.
    Sign convention: ``fee_usd > 0`` = fee paid by APEX; ``fee_usd < 0`` =
    maker/VIP rebate credited to APEX.
  - Signed fee drift: ``fee_drift_bp = realized_fee_bp - modeled_fee_bp`` and
    ``fee_drift_usd = realized_fee_usd - modeled_fee_usd``.
  - Thresholds:
    - ``|fee_drift_bp| >= fee_drift_halt_bp`` (default ``2.00 bp``) ->
      ``FEE_DRIFT_HALT`` -> ``RECON_BREAK_HALT``.
    - ``fee_drift_warn_bp <= |fee_drift_bp| < fee_drift_halt_bp`` (default
      ``0.50 bp``) -> ``FEE_DRIFT_WARN`` -> ``WARN_FEE_DRIFT``.
  - Canonical matching: exact `(venue, trade_id)` deduplication first
    (identical reconnect replays are idempotently deduplicated; conflicting
    payloads under the same `(venue, trade_id)` trigger `RECON_BREAK_HALT`),
    followed by `(venue, trade_id)` match requiring explicit `cloid`/`client_id`
    agreement whenever both sides provide it (`FILL_IDENTITY_CONFLICT` on
    disagreement), and `(venue, cloid)` aggregated partial-fill match ONLY when
    internal `trade_id` is absent/blank (conflicting explicit `trade_id`s under
    the same `cloid` trigger `FILL_IDENTITY_CONFLICT`).
  - Exact dollar notional drift: ``|int_qty * int_price - ext_qty * ext_price|``
    is ALWAYS computed and reported unconditionally in exact `Decimal` USD;
    drift exceeding ``notional_tol_usd`` (default ``$1.00``) triggers
    ``FILL_NOTIONAL_MISMATCH`` -> ``RECON_BREAK_HALT`` even if relative price
    difference is below ``1.00 bp``.
- **Funding Equations & Venue-Clock Normalization:**
  - Sign convention (`docs/GROUND_TRUTH.md` §1.1): **positive funding rate =
    long pays, short receives**.
  - Strict funding identity check: matching by `settlement_id` (or slot) MUST
    verify exact equality of `(venue, symbol, settlement_ts_ms, interval_h)`
    BEFORE comparing position quantity or cashflow; any mismatch triggers
    `FUNDING_IDENTITY_CONFLICT` -> `RECON_BREAK_HALT`.
  - For signed base position ``q_signed`` (`> 0` long, `< 0` short) at mark
    price ``P_mark > 0`` and per-interval rate ``r``:
    ``expected_payment_usd = -(q_signed * P_mark * r)``.
    Cashflow sign: ``payment_usd < 0`` = cash outflow (APEX paid);
    ``payment_usd > 0`` = cash inflow (APEX received).
  - Cross-venue annualized carry normalization:
    ``annualized_rate = r * (24 / interval_h) * 365`` (`interval_h` must divide
    `24`). Raw rates across different intervals (`1h`, `4h`, `8h`) are NEVER
    compared directly.
  - UTC clock alignment: ``settlement_ts_ms % 3_600_000 == 0`` and
    ``((settlement_ts_ms // 3_600_000) - anchor_h) % interval_h == 0``.
- **Transfer Conservation & Outage Reconciliation Equations:**
  - Conservation invariant for every settled cross-venue/bridge transfer:
    ``|outflow_amount - (inflow_amount + fee_amount)| <= usd_tol`` (`$0.01`).
  - Transit SLA for uncredited outbound transfers:
    ``transit_age_ms = now_ms - initiated_ts_ms``. If
    ``transit_age_ms > max_transit_sla_ms`` (default `1_800_000 ms` = 30 min)
    -> ``TRANSFER_OVERDUE_HALT`` -> ``RECON_BREAK_HALT``.
  - Post-outage balance & position tolerances:
    - Equity: ``|internal_equity_usd - venue_equity_usd| <= $1.00``.
    - Position: ``|internal_qty - venue_qty| <= 1e-6`` base units per
      `(venue, symbol)`.
    - Hyperliquid `unifiedAccount` invariant (`docs/GROUND_TRUTH.md` §1.1):
      BOTH `spot_usdc` AND `perp_account_value` are REQUIRED (missing either
      triggers `MISSING_UNIFIED_ACCOUNT_EVIDENCE` fail-closed halt), equity
      equals `spot_usdc` (NEVER `spot_usdc + perp_account_value`), and
      `spot_usdc + equity_tol_usd >= perp_account_value` (strictly
      `spot_usdc >= perp_account_value` when `equity_tol_usd = 0`; checked
      independently against any supplied component so mismatches are never
      suppressed).
    - Roster & non-empty snapshot completeness: empty reconciliation runs with
      zero balance snapshots on either/both sides, or omission of any declared
      `expected_venues` / `expected_accounts` (or active fill/funding/transfer
      venue) from either snapshot feed, fail closed to
      `INCOMPLETE_EVIDENCE_HALT` (`openings_allowed = False`,
      `reductions_allowed = True`).
- **Fail-Closed Clock, Freshness, Security & Execution Boundaries:**
  - Pure Python stdlib ONLY: zero network calls, zero disk I/O, zero ambient
    wall-clock reads (`now_ms` is always explicit), zero signing/secret reads.
  - Hard execution boundary: ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``,
    ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``. Any attempt
    to pass ``live != False`` raises ``PermissionError``.
  - Recursive ``assert_no_secrets`` rejects secret/key/seed/mnemonic field
    names and credential patterns without echoing any secret values.
  - Strict numeric validation rejects ``NaN``, ``+/-Inf``, and ``bool`` as
    numbers; stale snapshots (``now_ms - snapshot_ts_ms > max_snapshot_age_ms``),
    missing snapshot timestamps, and future/clock-skew violations
    (``> 5_000 ms``) fail closed to ``RECON_BREAK_HALT``.
  - Unblockable risk-reduction invariant (`docs/GROUND_TRUTH.md` §4):
    ``reductions_allowed`` is UNCONDITIONALLY ``True`` across every status.
  - Tamper-evident cryptographic attestation: canonical sorted-key RFC-8259
    JSON (`json.dumps(..., allow_nan=False)`) sealed with a domain-separated
    SHA-256 hash chain (`prev_cert_hash -> cert_payload_sha256 ->
    certificate_sha256`).
"""
from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
import hashlib
import hmac
import json
import math
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, Union


__all__ = [
    "SCHEMA_VERSION",
    "CERT_PROTOCOL_VERSION",
    "PREVIEW_MODE_TAG",
    "EXECUTION_MODE",
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "GENESIS_HASH",
    "STATUS_CLEAN",
    "STATUS_WARN_FEE_DRIFT",
    "STATUS_INCOMPLETE_EVIDENCE_HALT",
    "STATUS_RECON_BREAK_HALT",
    "USD_QUANT",
    "QTY_QUANT",
    "BP_QUANT",
    "RATE_QUANT",
    "DEFAULT_FEE_DRIFT_WARN_BP",
    "DEFAULT_FEE_DRIFT_HALT_BP",
    "DEFAULT_MAX_TRANSIT_SLA_MS",
    "DEFAULT_EQUITY_TOL_USD",
    "DEFAULT_QTY_TOL",
    "DEFAULT_USD_TOL",
    "DEFAULT_NOTIONAL_TOL_USD",
    "DEFAULT_PRICE_TOL_REL",
    "DEFAULT_MAX_SNAPSHOT_AGE_MS",
    "DEFAULT_MAX_CLOCK_SKEW_MS",
    "VENUE_SETTLEMENT_SPECS",
    "InternalFill",
    "VenueFill",
    "InternalFundingEvent",
    "VenueFundingEvent",
    "InternalTransfer",
    "VenueTransferReceipt",
    "VenueBalanceSnapshot",
    "ReconciliationBreak",
    "assert_no_secrets",
    "quantize_usd",
    "quantize_qty",
    "quantize_bp",
    "reconcile_fills_and_fees",
    "reconcile_funding_statements",
    "reconcile_transfers_and_outage",
    "run_full_settlement_reconciliation",
    "verify_reconciliation_certificate",
    "verify_reconciliation_chain",
    "build_settlement_reconciler_summary",
]


# ---------------------------------------------------------------------------
# Protocol, Provenance & Execution Boundary Constants
# ---------------------------------------------------------------------------

SCHEMA_VERSION: str = "APEX_WAVE16A_EXTERNAL_SETTLEMENT_RECON_V1"
CERT_PROTOCOL_VERSION: str = "APEX_SETTLEMENT_RECON_CERT_V1"
PREVIEW_MODE_TAG: str = "OFFLINE_CERTIFICATION_PREVIEW"

EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False

GENESIS_HASH: str = "0" * 64
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

STATUS_CLEAN: str = "CLEAN"
STATUS_WARN_FEE_DRIFT: str = "WARN_FEE_DRIFT"
STATUS_INCOMPLETE_EVIDENCE_HALT: str = "INCOMPLETE_EVIDENCE_HALT"
STATUS_RECON_BREAK_HALT: str = "RECON_BREAK_HALT"

_HALT_STATUSES = frozenset({
    STATUS_INCOMPLETE_EVIDENCE_HALT,
    STATUS_RECON_BREAK_HALT,
})

_STATUS_RANK: Dict[str, int] = {
    STATUS_CLEAN: 0,
    STATUS_WARN_FEE_DRIFT: 1,
    STATUS_INCOMPLETE_EVIDENCE_HALT: 2,
    STATUS_RECON_BREAK_HALT: 3,
}

# Fixed-point accounting grids (28-digit Decimal context, ROUND_HALF_UP).
_WORK_PREC: int = 28
_ZERO = Decimal("0")
_ONE = Decimal("1")
_TEN_THOUSAND = Decimal("10000")
_HOURS_PER_DAY = Decimal("24")
_DAYS_PER_YEAR = Decimal("365")
_HOUR_MS: int = 3_600_000

USD_QUANT = Decimal("0.01")
QTY_QUANT = Decimal("0.00000001")
BP_QUANT = Decimal("0.0001")
RATE_QUANT = Decimal("0.00000001")

# Default institutional tolerances and SLAs.
DEFAULT_FEE_DRIFT_WARN_BP = Decimal("0.50")
DEFAULT_FEE_DRIFT_HALT_BP = Decimal("2.00")
DEFAULT_MAX_TRANSIT_SLA_MS: int = 1_800_000        # 30 minutes
DEFAULT_EQUITY_TOL_USD = Decimal("1.00")           # $1.00 post-outage equity break tolerance
DEFAULT_QTY_TOL = Decimal("0.000001")              # 1e-6 base-asset position break tolerance
DEFAULT_USD_TOL = Decimal("0.01")                  # $0.01 cent-exact cashflow tolerance
DEFAULT_NOTIONAL_TOL_USD = Decimal("1.00")         # $1.00 absolute dollar fill notional drift tolerance
DEFAULT_PRICE_TOL_REL = Decimal("0.0001")          # 1.00 bp execution price tolerance
DEFAULT_MAX_SNAPSHOT_AGE_MS: int = 300_000         # 5 minutes post-outage snapshot freshness
DEFAULT_MAX_CLOCK_SKEW_MS: int = 5_000             # 5 seconds (GROUND_TRUTH.md §0.2 / AGENTS.md §4)

# Reference venue settlement specs aligned with `apex/venue_profiles.py` & `docs/GROUND_TRUTH.md` §1.
# Unverified base fee schedules explicitly carry `fee_schedule_verified = False`.
VENUE_SETTLEMENT_SPECS: Dict[str, Dict[str, Any]] = {
    "hyperliquid": {
        "label": "Hyperliquid",
        "interval_h": 1,
        "anchor_h": 0,
        "taker_bp": Decimal("4.5"),
        "maker_bp": Decimal("1.5"),
        "fee_schedule_verified": False,
        "interval_verified": True,
        "margin_currency": "USDC",
        "cloid_uniqueness": "unverified",
        "supports_unified_account": True,
    },
    "hyperliquid_xyz": {
        "label": "Hyperliquid HIP-3 Builder (xyz:)",
        "interval_h": 1,
        "anchor_h": 0,
        "taker_bp": Decimal("9.0"),
        "maker_bp": Decimal("3.0"),
        "growth_taker_bp": Decimal("0.9"),
        "growth_maker_bp": Decimal("0.3"),
        "fee_schedule_verified": False,
        "interval_verified": False,
        "margin_currency": "USDC",
        "cloid_uniqueness": "unverified",
        "supports_unified_account": True,
    },
    "binance": {
        "label": "Binance USD-M",
        "interval_h": 8,
        "anchor_h": 0,
        "taker_bp": Decimal("5.0"),
        "maker_bp": Decimal("2.0"),
        "fee_schedule_verified": False,
        "interval_verified": True,
        "margin_currency": "USDT",
        "cloid_uniqueness": "open_only",
        "supports_unified_account": False,
    },
    "okx": {
        "label": "OKX",
        "interval_h": 8,
        "anchor_h": 0,
        "taker_bp": Decimal("5.0"),
        "maker_bp": Decimal("2.0"),
        "fee_schedule_verified": False,
        "interval_verified": False,
        "margin_currency": "USDT",
        "cloid_uniqueness": "open_only",
        "supports_unified_account": False,
    },
    "bybit": {
        "label": "Bybit",
        "interval_h": 8,
        "anchor_h": 0,
        "taker_bp": Decimal("5.5"),
        "maker_bp": Decimal("2.0"),
        "fee_schedule_verified": False,
        "interval_verified": False,
        "margin_currency": "USDT",
        "cloid_uniqueness": "account",
        "supports_unified_account": False,
    },
    "deribit": {
        "label": "Deribit",
        "interval_h": 8,
        "anchor_h": 0,
        "taker_bp": Decimal("3.5"),
        "maker_bp": Decimal("1.5"),
        "fee_schedule_verified": True,
        "interval_verified": True,
        "margin_currency": "USDC",
        "cloid_uniqueness": "none",
        "supports_unified_account": False,
    },
    "intafaced": {
        "label": "Intafaced Exchange",
        "interval_h": 1,
        "anchor_h": 0,
        "taker_bp": Decimal("4.0"),
        "maker_bp": Decimal("1.0"),
        "fee_schedule_verified": False,
        "interval_verified": False,
        "margin_currency": "USDC",
        "cloid_uniqueness": "open_only",
        "supports_unified_account": False,
    },
}

DecimalLike = Union[Decimal, int, str, float]


# ---------------------------------------------------------------------------
# Security Guard: Execution Boundary & Recursive Secret Rejection
# ---------------------------------------------------------------------------

_FORBIDDEN_EXACT_TOKENS = frozenset({
    "secret",
    "seed",
    "mnemonic",
    "passphrase",
    "password",
    "passwd",
    "keystore",
    "xprv",
    "tprv",
    "wif",
    "nsec",
})

_FORBIDDEN_COMPACT_SUBSTRINGS: Tuple[str, ...] = (
    "privatekey",
    "privkey",
    "signingkey",
    "secretkey",
    "apisecret",
    "apikey",
    "apitoken",
    "authtoken",
    "bearertoken",
    "accesstoken",
    "refreshtoken",
    "sessiontoken",
    "secrettoken",
    "apextoken",
    "agentkey",
    "testnetkey",
    "mainnetkey",
    "secret",
    "mnemonic",
    "passphrase",
    "password",
    "seedphrase",
    "recoveryphrase",
    "walletseed",
    "masterseed",
    "hdseed",
    "masterkey",
    "rawkey",
    "keystore",
    "xprv",
    "tprv",
)

# Public blockchain hash keys where 0x + 64 hex is a legitimate on-chain tx identifier.
_PUBLIC_HASH_KEYS = frozenset({"tx_hash", "transaction_hash", "txid", "block_hash"})

# Regexes constructed cleanly without embedding literal secrets in source.
_SECRET_VALUE_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRI" + r"VATE KEY-----")),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}")),
    ("api_sk_token", re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b")),
    ("github_pat", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("extended_private_key", re.compile(r"\b(?:xprv|tprv)[A-Za-z0-9]{20,}\b")),
    ("nsec_key", re.compile(r"\bnsec1[a-z0-9]{20,}\b")),
)
_HEX64_KEY_RE = re.compile(r"\b0x[0-9a-fA-F]{64}\b")


def _refuse_live(live: Any, context: str) -> None:
    """Fail-closed execution guard: refuse any live execution request with PermissionError."""
    if live is not False:
        raise PermissionError(
            f"fail-closed: {context} operates strictly in {EXECUTION_MODE} "
            f"(LIVE_ORDER_CAPABLE={LIVE_ORDER_CAPABLE}); live={live!r} is forbidden"
        )


def _normalize_key_name(key: Any) -> str:
    raw = str(key).strip()
    if not raw:
        return ""
    camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", raw)
    return re.sub(r"[^a-z0-9]+", "_", camel_split.lower()).strip("_")


def _is_forbidden_secret_key(key: Any) -> bool:
    normalized = _normalize_key_name(key)
    if not normalized:
        return False
    tokens = set(normalized.split("_"))
    if tokens & _FORBIDDEN_EXACT_TOKENS:
        return True
    compact = normalized.replace("_", "")
    return any(sub in compact for sub in _FORBIDDEN_COMPACT_SUBSTRINGS)


def _check_secret_string_value(val: str, path: str, leaf_key: str) -> None:
    if not val:
        return
    for pattern_name, pat in _SECRET_VALUE_PATTERNS:
        if pat.search(val):
            raise ValueError(
                f"Forbidden secret credential pattern ({pattern_name}) rejected at {path}"
            )
    norm_leaf = _normalize_key_name(leaf_key)
    if norm_leaf not in _PUBLIC_HASH_KEYS and _HEX64_KEY_RE.search(val):
        raise ValueError(
            f"Forbidden 64-hex private-key literal rejected at {path}"
        )


def assert_no_secrets(payload: Any, *, _path: str = "$") -> None:
    """Recursively reject any structure containing secret keys or credential values.

    Raises `ValueError` naming ONLY the offending field path (never echoing the
    secret value itself).
    """
    active_ids: Set[int] = set()

    def _walk(obj: Any, path: str, leaf_key: str) -> None:
        if obj is None or isinstance(obj, (int, float, bool, Decimal)):
            return
        if isinstance(obj, str):
            _check_secret_string_value(obj, path, leaf_key)
            return
        if isinstance(obj, (bytes, bytearray)):
            decoded = obj.decode("utf-8", errors="ignore")
            _check_secret_string_value(decoded, path, leaf_key)
            return
        obj_id = id(obj)
        if obj_id in active_ids:
            return
        active_ids.add(obj_id)
        try:
            if isinstance(obj, Mapping):
                for k, v in obj.items():
                    key_str = str(k)
                    child_path = f"{path}.{key_str}"
                    if _is_forbidden_secret_key(key_str):
                        raise ValueError(
                            f"Forbidden secret/key field rejected in settlement reconciliation payload at {child_path}"
                        )
                    _walk(v, child_path, key_str)
            elif is_dataclass(obj) and not isinstance(obj, type):
                for f in fields(obj):
                    child_path = f"{path}.{f.name}"
                    if _is_forbidden_secret_key(f.name):
                        raise ValueError(
                            f"Forbidden secret/key field rejected in settlement reconciliation payload at {child_path}"
                        )
                    _walk(getattr(obj, f.name), child_path, f.name)
            elif isinstance(obj, (list, tuple, set, frozenset)):
                for idx, item in enumerate(obj):
                    _walk(item, f"{path}[{idx}]", leaf_key)
        finally:
            active_ids.discard(obj_id)

    _walk(payload, _path, "")


# ---------------------------------------------------------------------------
# Strict Fixed-Point Decimal, Validation & Formatting Helpers
# ---------------------------------------------------------------------------

def _to_decimal(val: Any, name: str = "value") -> Decimal:
    """Parse finite numeric input into exact Decimal; strictly rejects bool, None, NaN, Inf."""
    if isinstance(val, bool) or val is None:
        raise ValueError(f"{name}: expected finite numeric value, got {val!r}")
    if isinstance(val, Decimal):
        dec = val
    elif isinstance(val, int):
        dec = Decimal(val)
    elif isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"{name}: non-finite float {val!r}")
        dec = Decimal(str(val))
    elif isinstance(val, str):
        text = val.strip()
        if not text:
            raise ValueError(f"{name}: empty numeric string")
        try:
            dec = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"{name}: invalid decimal string {val!r}") from exc
    else:
        raise ValueError(f"{name}: unsupported numeric type {type(val).__name__}")
    if not dec.is_finite():
        raise ValueError(f"{name}: non-finite Decimal {val!r}")
    return _ZERO if dec == _ZERO else dec


def _to_positive_decimal(val: Any, name: str) -> Decimal:
    dec = _to_decimal(val, name)
    if dec <= _ZERO:
        raise ValueError(f"{name}: must be > 0, got {val!r}")
    return dec


def _to_nonneg_decimal(val: Any, name: str) -> Decimal:
    dec = _to_decimal(val, name)
    if dec < _ZERO:
        raise ValueError(f"{name}: must be >= 0, got {val!r}")
    return dec


def _require_int(val: Any, name: str, *, allow_negative: bool = False) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{name}: expected strict integer (not bool), got {val!r}")
    if not allow_negative and val < 0:
        raise ValueError(f"{name}: must be >= 0, got {val!r}")
    return int(val)


def _require_positive_int(val: Any, name: str) -> int:
    iv = _require_int(val, name, allow_negative=False)
    if iv <= 0:
        raise ValueError(f"{name}: must be > 0, got {val!r}")
    return iv


def _require_non_empty_str(val: Any, name: str) -> str:
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{name}: expected non-empty string, got {val!r}")
    return val.strip()


def _normalize_venue(val: Any, name: str = "venue") -> str:
    return _require_non_empty_str(val, name).lower()


def _normalize_symbol(val: Any, name: str = "symbol") -> str:
    return _require_non_empty_str(val, name).upper()


def _normalize_side(val: Any, name: str = "side") -> str:
    raw = _require_non_empty_str(val, name).lower()
    if raw in ("buy", "long"):
        return "buy"
    if raw in ("sell", "short"):
        return "sell"
    raise ValueError(f"{name}: must be 'buy'/'long' or 'sell'/'short', got {val!r}")


def _normalize_liquidity(val: Any, name: str = "liquidity") -> str:
    raw = _require_non_empty_str(val, name).lower()
    if raw in ("maker", "taker"):
        return raw
    raise ValueError(f"{name}: must be 'maker' or 'taker', got {val!r}")


def _validate_hex64(val: Any, name: str) -> str:
    if not isinstance(val, str) or not _HEX64_RE.match(val):
        raise ValueError(f"{name}: must be a 64-character lowercase hex string, got {val!r}")
    return val


def quantize_usd(val: DecimalLike) -> Decimal:
    """Quantize a monetary USD amount to `$0.01` using exact `ROUND_HALF_UP`."""
    dec = _to_decimal(val, "usd")
    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.rounding = ROUND_HALF_UP
        q = dec.quantize(USD_QUANT, rounding=ROUND_HALF_UP)
    return Decimal("0.00") if q == _ZERO else q


def quantize_qty(val: DecimalLike) -> Decimal:
    """Quantize a base-asset quantity to `1e-8` using exact `ROUND_HALF_UP`."""
    dec = _to_decimal(val, "qty")
    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.rounding = ROUND_HALF_UP
        q = dec.quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
    return Decimal("0.00000000") if q == _ZERO else q


def quantize_bp(val: DecimalLike) -> Decimal:
    """Quantize a basis-point value to `0.0001 bp` using exact `ROUND_HALF_UP`."""
    dec = _to_decimal(val, "bp")
    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.rounding = ROUND_HALF_UP
        q = dec.quantize(BP_QUANT, rounding=ROUND_HALF_UP)
    return Decimal("0.0000") if q == _ZERO else q


def _quantize_rate(val: DecimalLike) -> Decimal:
    dec = _to_decimal(val, "rate")
    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.rounding = ROUND_HALF_UP
        q = dec.quantize(RATE_QUANT, rounding=ROUND_HALF_UP)
    return Decimal("0.00000000") if q == _ZERO else q


def _fmt_usd(val: DecimalLike) -> str:
    return f"{quantize_usd(val):f}"


def _fmt_qty(val: DecimalLike) -> str:
    return f"{quantize_qty(val):f}"


def _fmt_bp(val: DecimalLike) -> str:
    return f"{quantize_bp(val):f}"


def _fmt_rate(val: DecimalLike) -> str:
    return f"{_quantize_rate(val):f}"


def _dec_add(a: Decimal, b: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.rounding = ROUND_HALF_UP
        res = a + b
    return _ZERO if res == _ZERO else res


def _dec_sub(a: Decimal, b: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.rounding = ROUND_HALF_UP
        res = a - b
    return _ZERO if res == _ZERO else res


def _dec_mul(a: Decimal, b: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.rounding = ROUND_HALF_UP
        res = a * b
    return _ZERO if res == _ZERO else res


def _dec_div(a: Decimal, b: Decimal) -> Decimal:
    if b == _ZERO:
        raise ValueError("division by zero in exact Decimal calculation")
    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.rounding = ROUND_HALF_UP
        res = a / b
    return _ZERO if res == _ZERO else res


def _ms_to_iso_utc(ts_ms: int) -> str:
    sec, rem_ms = divmod(ts_ms, 1000)
    dt = datetime.fromtimestamp(sec, tz=timezone.utc)
    return f"{dt.strftime('%Y-%m-%dT%H:%M:%S')}.{rem_ms:03d}Z"


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _escalate_status(current: str, candidate: str) -> str:
    return candidate if _STATUS_RANK[candidate] > _STATUS_RANK[current] else current


def _sanitize_json_strict(value: Any) -> Any:
    """Recursively verify and normalize output into strict RFC-8259 JSON primitives."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite float in reconciliation output: {value!r}")
        return 0.0 if value == 0.0 else value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"Non-finite Decimal in reconciliation output: {value!r}")
        v = _ZERO if value == _ZERO else value
        return f"{v:f}"
    if isinstance(value, Mapping):
        return {str(k): _sanitize_json_strict(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json_strict(v) for v in value]
    raise TypeError(f"Unsupported type in JSON output: {type(value).__name__}")


def _venue_default_fee_bp(venue: str, liquidity: str) -> Tuple[Decimal, bool]:
    spec = VENUE_SETTLEMENT_SPECS.get(venue)
    if spec is None:
        return Decimal("5.0") if liquidity == "taker" else Decimal("2.0"), False
    key = "taker_bp" if liquidity == "taker" else "maker_bp"
    return spec[key], bool(spec["fee_schedule_verified"])


def _venue_funding_clock(venue: str, interval_override: Optional[int] = None) -> Tuple[int, int]:
    spec = VENUE_SETTLEMENT_SPECS.get(venue)
    if interval_override is not None:
        interval_h = _require_positive_int(interval_override, "interval_h")
    elif spec is not None:
        interval_h = int(spec["interval_h"])
    else:
        raise ValueError(
            f"Unknown venue {venue!r} requires explicit interval_h on funding event"
        )
    if 24 % interval_h != 0:
        raise ValueError(f"{venue}: funding interval_h must divide 24 hours, got {interval_h}")
    anchor_h = int(spec["anchor_h"]) if spec is not None else 0
    return interval_h, anchor_h


# ---------------------------------------------------------------------------
# Immutable Validated Data Contracts
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ReconciliationBreak:
    """Single deterministic reconciliation break or warning finding."""

    code: str
    severity: str               # "HALT" | "WARN" | "INFO"
    category: str               # "fills" | "fees" | "funding" | "transfers" | "outage" | "clock"
    venue: str
    entity_id: str
    message: str
    discrepancy_usd: Decimal = _ZERO
    discrepancy_qty: Decimal = _ZERO
    discrepancy_bp: Decimal = _ZERO
    symbol: Optional[str] = None
    details: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "category": self.category,
            "venue": self.venue,
            "symbol": self.symbol,
            "entity_id": self.entity_id,
            "message": self.message,
            "discrepancy_usd": _fmt_usd(self.discrepancy_usd),
            "discrepancy_qty": _fmt_qty(self.discrepancy_qty),
            "discrepancy_bp": _fmt_bp(self.discrepancy_bp),
            "details": _sanitize_json_strict(self.details),
        }

    def sort_key(self) -> Tuple[int, str, str, str, str, str]:
        sev_rank = {"HALT": 0, "WARN": 1, "INFO": 2}.get(self.severity, 3)
        return (
            sev_rank,
            self.category,
            self.venue,
            self.symbol or "",
            self.code,
            self.entity_id,
        )


@dataclass(frozen=True)
class InternalFill:
    """Internal OMS fill record expected to match an external exchange fill."""

    venue: str
    symbol: str
    side: str
    qty: Decimal
    price: Decimal
    ts_ms: int
    cloid: Optional[str] = None
    trade_id: Optional[str] = None
    modeled_fee_usd: Optional[Decimal] = None
    modeled_fee_bp: Optional[Decimal] = None
    liquidity: str = "taker"
    is_reduce_only: bool = False

    def __post_init__(self) -> None:
        assert_no_secrets(self)
        venue = _normalize_venue(self.venue, "InternalFill.venue")
        symbol = _normalize_symbol(self.symbol, "InternalFill.symbol")
        side = _normalize_side(self.side, "InternalFill.side")
        qty = _to_positive_decimal(self.qty, "InternalFill.qty")
        price = _to_positive_decimal(self.price, "InternalFill.price")
        ts_ms = _require_int(self.ts_ms, "InternalFill.ts_ms")
        liquidity = _normalize_liquidity(self.liquidity, "InternalFill.liquidity")
        if not isinstance(self.is_reduce_only, bool):
            raise ValueError("InternalFill.is_reduce_only must be bool")

        cloid = self.cloid.strip() if isinstance(self.cloid, str) and self.cloid.strip() else None
        trade_id = self.trade_id.strip() if isinstance(self.trade_id, str) and self.trade_id.strip() else None
        if self.cloid is not None and cloid is None:
            raise ValueError("InternalFill.cloid must be non-empty string or None")
        if self.trade_id is not None and trade_id is None:
            raise ValueError("InternalFill.trade_id must be non-empty string or None")
        if cloid is None and trade_id is None:
            raise ValueError("InternalFill requires at least one of cloid or trade_id")

        notional = _dec_mul(qty, price)
        if self.modeled_fee_usd is not None and self.modeled_fee_bp is not None:
            fee_usd = _to_decimal(self.modeled_fee_usd, "InternalFill.modeled_fee_usd")
            fee_bp = _to_decimal(self.modeled_fee_bp, "InternalFill.modeled_fee_bp")
            implied_usd = _dec_div(_dec_mul(notional, fee_bp), _TEN_THOUSAND)
            implied_bp = _dec_mul(_dec_div(fee_usd, notional), _TEN_THOUSAND)
            if abs(_dec_sub(fee_usd, implied_usd)) > Decimal("0.01") and abs(_dec_sub(fee_bp, implied_bp)) > Decimal("0.01"):
                raise ValueError(
                    "InternalFill.modeled_fee_usd and modeled_fee_bp contradict each other"
                )
        elif self.modeled_fee_usd is not None:
            fee_usd = _to_decimal(self.modeled_fee_usd, "InternalFill.modeled_fee_usd")
            fee_bp = _dec_mul(_dec_div(fee_usd, notional), _TEN_THOUSAND)
        elif self.modeled_fee_bp is not None:
            fee_bp = _to_decimal(self.modeled_fee_bp, "InternalFill.modeled_fee_bp")
            fee_usd = _dec_div(_dec_mul(notional, fee_bp), _TEN_THOUSAND)
        else:
            fee_bp, _ = _venue_default_fee_bp(venue, liquidity)
            fee_usd = _dec_div(_dec_mul(notional, fee_bp), _TEN_THOUSAND)

        object.__setattr__(self, "venue", venue)
        object.__setattr__(self, "symbol", symbol)
        object.__setattr__(self, "side", side)
        object.__setattr__(self, "qty", qty)
        object.__setattr__(self, "price", price)
        object.__setattr__(self, "ts_ms", ts_ms)
        object.__setattr__(self, "cloid", cloid)
        object.__setattr__(self, "trade_id", trade_id)
        object.__setattr__(self, "modeled_fee_usd", fee_usd)
        object.__setattr__(self, "modeled_fee_bp", fee_bp)
        object.__setattr__(self, "liquidity", liquidity)

    @property
    def notional_usd(self) -> Decimal:
        return _dec_mul(self.qty, self.price)


@dataclass(frozen=True)
class VenueFill:
    """External exchange fill record reported by a venue settlement/trade feed."""

    venue: str
    symbol: str
    side: str
    qty: Decimal
    price: Decimal
    ts_ms: int
    trade_id: str
    cloid: Optional[str] = None
    realized_fee_usd: Optional[Decimal] = None
    realized_fee_bp: Optional[Decimal] = None
    liquidity: str = "taker"
    exchange_order_id: Optional[str] = None

    def __post_init__(self) -> None:
        assert_no_secrets(self)
        venue = _normalize_venue(self.venue, "VenueFill.venue")
        symbol = _normalize_symbol(self.symbol, "VenueFill.symbol")
        side = _normalize_side(self.side, "VenueFill.side")
        qty = _to_positive_decimal(self.qty, "VenueFill.qty")
        price = _to_positive_decimal(self.price, "VenueFill.price")
        ts_ms = _require_int(self.ts_ms, "VenueFill.ts_ms")
        trade_id = _require_non_empty_str(self.trade_id, "VenueFill.trade_id")
        liquidity = _normalize_liquidity(self.liquidity, "VenueFill.liquidity")

        cloid = self.cloid.strip() if isinstance(self.cloid, str) and self.cloid.strip() else None
        if self.cloid is not None and cloid is None:
            raise ValueError("VenueFill.cloid must be non-empty string or None")
        exch_oid = (
            self.exchange_order_id.strip()
            if isinstance(self.exchange_order_id, str) and self.exchange_order_id.strip()
            else None
        )

        notional = _dec_mul(qty, price)
        if self.realized_fee_usd is not None and self.realized_fee_bp is not None:
            fee_usd = _to_decimal(self.realized_fee_usd, "VenueFill.realized_fee_usd")
            fee_bp = _to_decimal(self.realized_fee_bp, "VenueFill.realized_fee_bp")
            implied_usd = _dec_div(_dec_mul(notional, fee_bp), _TEN_THOUSAND)
            implied_bp = _dec_mul(_dec_div(fee_usd, notional), _TEN_THOUSAND)
            if abs(_dec_sub(fee_usd, implied_usd)) > Decimal("0.01") and abs(_dec_sub(fee_bp, implied_bp)) > Decimal("0.01"):
                raise ValueError(
                    "VenueFill.realized_fee_usd and realized_fee_bp contradict each other"
                )
        elif self.realized_fee_usd is not None:
            fee_usd = _to_decimal(self.realized_fee_usd, "VenueFill.realized_fee_usd")
            fee_bp = _dec_mul(_dec_div(fee_usd, notional), _TEN_THOUSAND)
        elif self.realized_fee_bp is not None:
            fee_bp = _to_decimal(self.realized_fee_bp, "VenueFill.realized_fee_bp")
            fee_usd = _dec_div(_dec_mul(notional, fee_bp), _TEN_THOUSAND)
        else:
            raise ValueError("VenueFill requires at least one of realized_fee_usd or realized_fee_bp")

        object.__setattr__(self, "venue", venue)
        object.__setattr__(self, "symbol", symbol)
        object.__setattr__(self, "side", side)
        object.__setattr__(self, "qty", qty)
        object.__setattr__(self, "price", price)
        object.__setattr__(self, "ts_ms", ts_ms)
        object.__setattr__(self, "trade_id", trade_id)
        object.__setattr__(self, "cloid", cloid)
        object.__setattr__(self, "realized_fee_usd", fee_usd)
        object.__setattr__(self, "realized_fee_bp", fee_bp)
        object.__setattr__(self, "liquidity", liquidity)
        object.__setattr__(self, "exchange_order_id", exch_oid)

    @property
    def notional_usd(self) -> Decimal:
        return _dec_mul(self.qty, self.price)


@dataclass(frozen=True)
class InternalFundingEvent:
    """Internal OMS funding accrual/settlement record."""

    venue: str
    symbol: str
    settlement_id: str
    settlement_ts_ms: int
    position_qty: Decimal       # Signed: >0 long, <0 short
    mark_price: Decimal
    funding_rate: Decimal       # Per-interval rate: >0 means longs pay shorts
    payment_usd: Decimal        # Signed cashflow: <0 paid by APEX, >0 received by APEX
    interval_h: Optional[int] = None

    def __post_init__(self) -> None:
        assert_no_secrets(self)
        venue = _normalize_venue(self.venue, "InternalFundingEvent.venue")
        symbol = _normalize_symbol(self.symbol, "InternalFundingEvent.symbol")
        settlement_id = _require_non_empty_str(self.settlement_id, "InternalFundingEvent.settlement_id")
        settlement_ts_ms = _require_int(self.settlement_ts_ms, "InternalFundingEvent.settlement_ts_ms")
        position_qty = _to_decimal(self.position_qty, "InternalFundingEvent.position_qty")
        mark_price = _to_positive_decimal(self.mark_price, "InternalFundingEvent.mark_price")
        funding_rate = _to_decimal(self.funding_rate, "InternalFundingEvent.funding_rate")
        payment_usd = _to_decimal(self.payment_usd, "InternalFundingEvent.payment_usd")
        interval_h, _ = _venue_funding_clock(venue, self.interval_h)

        object.__setattr__(self, "venue", venue)
        object.__setattr__(self, "symbol", symbol)
        object.__setattr__(self, "settlement_id", settlement_id)
        object.__setattr__(self, "settlement_ts_ms", settlement_ts_ms)
        object.__setattr__(self, "position_qty", position_qty)
        object.__setattr__(self, "mark_price", mark_price)
        object.__setattr__(self, "funding_rate", funding_rate)
        object.__setattr__(self, "payment_usd", payment_usd)
        object.__setattr__(self, "interval_h", interval_h)

    @property
    def signed_notional_usd(self) -> Decimal:
        return _dec_mul(self.position_qty, self.mark_price)

    @property
    def expected_payment_usd(self) -> Decimal:
        # Positive rate = long pays -> negative cashflow when position_qty > 0 and rate > 0.
        return _dec_sub(_ZERO, _dec_mul(self.signed_notional_usd, self.funding_rate))

    @property
    def annualized_rate(self) -> Decimal:
        assert self.interval_h is not None
        periods_per_day = _dec_div(_HOURS_PER_DAY, Decimal(self.interval_h))
        return _dec_mul(_dec_mul(self.funding_rate, periods_per_day), _DAYS_PER_YEAR)


@dataclass(frozen=True)
class VenueFundingEvent:
    """External exchange funding statement record."""

    venue: str
    symbol: str
    settlement_id: str
    settlement_ts_ms: int
    position_qty: Decimal
    mark_price: Decimal
    funding_rate: Decimal
    payment_usd: Decimal
    interval_h: Optional[int] = None

    def __post_init__(self) -> None:
        assert_no_secrets(self)
        venue = _normalize_venue(self.venue, "VenueFundingEvent.venue")
        symbol = _normalize_symbol(self.symbol, "VenueFundingEvent.symbol")
        settlement_id = _require_non_empty_str(self.settlement_id, "VenueFundingEvent.settlement_id")
        settlement_ts_ms = _require_int(self.settlement_ts_ms, "VenueFundingEvent.settlement_ts_ms")
        position_qty = _to_decimal(self.position_qty, "VenueFundingEvent.position_qty")
        mark_price = _to_positive_decimal(self.mark_price, "VenueFundingEvent.mark_price")
        funding_rate = _to_decimal(self.funding_rate, "VenueFundingEvent.funding_rate")
        payment_usd = _to_decimal(self.payment_usd, "VenueFundingEvent.payment_usd")
        interval_h, _ = _venue_funding_clock(venue, self.interval_h)

        object.__setattr__(self, "venue", venue)
        object.__setattr__(self, "symbol", symbol)
        object.__setattr__(self, "settlement_id", settlement_id)
        object.__setattr__(self, "settlement_ts_ms", settlement_ts_ms)
        object.__setattr__(self, "position_qty", position_qty)
        object.__setattr__(self, "mark_price", mark_price)
        object.__setattr__(self, "funding_rate", funding_rate)
        object.__setattr__(self, "payment_usd", payment_usd)
        object.__setattr__(self, "interval_h", interval_h)

    @property
    def signed_notional_usd(self) -> Decimal:
        return _dec_mul(self.position_qty, self.mark_price)

    @property
    def expected_payment_usd(self) -> Decimal:
        return _dec_sub(_ZERO, _dec_mul(self.signed_notional_usd, self.funding_rate))

    @property
    def annualized_rate(self) -> Decimal:
        assert self.interval_h is not None
        periods_per_day = _dec_div(_HOURS_PER_DAY, Decimal(self.interval_h))
        return _dec_mul(_dec_mul(self.funding_rate, periods_per_day), _DAYS_PER_YEAR)


@dataclass(frozen=True)
class InternalTransfer:
    """Internal cross-venue or bridge outbound transfer record."""

    transfer_id: str
    source_venue: str
    dest_venue: str
    asset: str
    outflow_amount: Decimal
    initiated_ts_ms: int
    expected_fee_amount: Decimal = _ZERO
    tx_hash: Optional[str] = None
    rail: str = "bridge"

    def __post_init__(self) -> None:
        assert_no_secrets(self)
        transfer_id = _require_non_empty_str(self.transfer_id, "InternalTransfer.transfer_id")
        source_venue = _normalize_venue(self.source_venue, "InternalTransfer.source_venue")
        dest_venue = _normalize_venue(self.dest_venue, "InternalTransfer.dest_venue")
        asset = _normalize_symbol(self.asset, "InternalTransfer.asset")
        outflow = _to_positive_decimal(self.outflow_amount, "InternalTransfer.outflow_amount")
        expected_fee = _to_nonneg_decimal(self.expected_fee_amount, "InternalTransfer.expected_fee_amount")
        initiated_ts_ms = _require_int(self.initiated_ts_ms, "InternalTransfer.initiated_ts_ms")
        rail = _require_non_empty_str(self.rail, "InternalTransfer.rail").lower()
        tx_hash = self.tx_hash.strip() if isinstance(self.tx_hash, str) and self.tx_hash.strip() else None

        object.__setattr__(self, "transfer_id", transfer_id)
        object.__setattr__(self, "source_venue", source_venue)
        object.__setattr__(self, "dest_venue", dest_venue)
        object.__setattr__(self, "asset", asset)
        object.__setattr__(self, "outflow_amount", outflow)
        object.__setattr__(self, "expected_fee_amount", expected_fee)
        object.__setattr__(self, "initiated_ts_ms", initiated_ts_ms)
        object.__setattr__(self, "tx_hash", tx_hash)
        object.__setattr__(self, "rail", rail)


@dataclass(frozen=True)
class VenueTransferReceipt:
    """External destination-venue deposit/bridge credit receipt."""

    transfer_id: str
    dest_venue: str
    asset: str
    inflow_amount: Decimal
    credited_ts_ms: int
    fee_amount: Decimal = _ZERO
    source_venue: Optional[str] = None
    tx_hash: Optional[str] = None
    receipt_id: Optional[str] = None

    def __post_init__(self) -> None:
        assert_no_secrets(self)
        transfer_id = _require_non_empty_str(self.transfer_id, "VenueTransferReceipt.transfer_id")
        dest_venue = _normalize_venue(self.dest_venue, "VenueTransferReceipt.dest_venue")
        asset = _normalize_symbol(self.asset, "VenueTransferReceipt.asset")
        inflow = _to_nonneg_decimal(self.inflow_amount, "VenueTransferReceipt.inflow_amount")
        fee = _to_nonneg_decimal(self.fee_amount, "VenueTransferReceipt.fee_amount")
        credited_ts_ms = _require_int(self.credited_ts_ms, "VenueTransferReceipt.credited_ts_ms")
        source_venue = (
            _normalize_venue(self.source_venue, "VenueTransferReceipt.source_venue")
            if self.source_venue is not None
            else None
        )
        tx_hash = self.tx_hash.strip() if isinstance(self.tx_hash, str) and self.tx_hash.strip() else None
        receipt_id = (
            self.receipt_id.strip()
            if isinstance(self.receipt_id, str) and self.receipt_id.strip()
            else None
        )

        object.__setattr__(self, "transfer_id", transfer_id)
        object.__setattr__(self, "dest_venue", dest_venue)
        object.__setattr__(self, "asset", asset)
        object.__setattr__(self, "inflow_amount", inflow)
        object.__setattr__(self, "fee_amount", fee)
        object.__setattr__(self, "credited_ts_ms", credited_ts_ms)
        object.__setattr__(self, "source_venue", source_venue)
        object.__setattr__(self, "tx_hash", tx_hash)
        object.__setattr__(self, "receipt_id", receipt_id)


@dataclass(frozen=True)
class VenueBalanceSnapshot:
    """Point-in-time venue equity & per-symbol signed position snapshot."""

    venue: str
    equity_usd: Decimal
    positions: Mapping[str, Decimal] = field(default_factory=dict)
    snapshot_ts_ms: Optional[int] = None
    account_mode: str = "default"
    spot_usdc: Optional[Decimal] = None
    perp_account_value: Optional[Decimal] = None
    clock_skew_ms: Optional[int] = None
    account_id: Optional[str] = None

    def __post_init__(self) -> None:
        assert_no_secrets(self)
        venue = _normalize_venue(self.venue, "VenueBalanceSnapshot.venue")
        equity_usd = _to_decimal(self.equity_usd, f"VenueBalanceSnapshot({venue}).equity_usd")
        if not isinstance(self.positions, Mapping):
            raise ValueError(f"VenueBalanceSnapshot({venue}).positions must be a mapping")
        norm_pos: Dict[str, Decimal] = {}
        for raw_sym, raw_qty in self.positions.items():
            sym = _normalize_symbol(raw_sym, f"VenueBalanceSnapshot({venue}).positions key")
            qty = _to_decimal(raw_qty, f"VenueBalanceSnapshot({venue}).positions[{sym}]")
            if sym in norm_pos:
                raise ValueError(f"Duplicate normalized symbol {sym!r} in {venue} snapshot positions")
            norm_pos[sym] = qty

        snap_ts: Optional[int] = None
        if self.snapshot_ts_ms is not None:
            snap_ts = _require_int(self.snapshot_ts_ms, f"VenueBalanceSnapshot({venue}).snapshot_ts_ms")

        account_mode = _require_non_empty_str(self.account_mode, f"VenueBalanceSnapshot({venue}).account_mode")
        spot_usdc = (
            _to_decimal(self.spot_usdc, f"VenueBalanceSnapshot({venue}).spot_usdc")
            if self.spot_usdc is not None
            else None
        )
        perp_val = (
            _to_decimal(self.perp_account_value, f"VenueBalanceSnapshot({venue}).perp_account_value")
            if self.perp_account_value is not None
            else None
        )
        skew: Optional[int] = None
        if self.clock_skew_ms is not None:
            skew = _require_int(
                self.clock_skew_ms,
                f"VenueBalanceSnapshot({venue}).clock_skew_ms",
                allow_negative=True,
            )
        acct_id = (
            self.account_id.strip()
            if isinstance(self.account_id, str) and self.account_id.strip()
            else None
        )
        if self.account_id is not None and acct_id is None:
            raise ValueError(f"VenueBalanceSnapshot({venue}).account_id must be non-empty string or None")

        object.__setattr__(self, "venue", venue)
        object.__setattr__(self, "equity_usd", equity_usd)
        object.__setattr__(self, "positions", norm_pos)
        object.__setattr__(self, "snapshot_ts_ms", snap_ts)
        object.__setattr__(self, "account_mode", account_mode)
        object.__setattr__(self, "spot_usdc", spot_usdc)
        object.__setattr__(self, "perp_account_value", perp_val)
        object.__setattr__(self, "clock_skew_ms", skew)
        object.__setattr__(self, "account_id", acct_id)


# ---------------------------------------------------------------------------
# Input Coercers (Accept Immutable Dataclasses OR Validated Dicts)
# ---------------------------------------------------------------------------

def _extract_cloid_from_mapping(item: Mapping[str, Any], label: str) -> Optional[str]:
    raw_cloid = item.get("cloid")
    raw_client_id = item.get("client_id")
    if raw_cloid is not None and raw_client_id is not None:
        c1 = _require_non_empty_str(raw_cloid, f"{label}.cloid")
        c2 = _require_non_empty_str(raw_client_id, f"{label}.client_id")
        if c1 != c2:
            raise ValueError(f"{label}: conflicting cloid ({c1!r}) and client_id ({c2!r})")
        return c1
    return raw_cloid if raw_cloid is not None else raw_client_id


def _coerce_internal_fill(item: Union[InternalFill, Mapping[str, Any]]) -> InternalFill:
    assert_no_secrets(item)
    if isinstance(item, InternalFill):
        return item
    if not isinstance(item, Mapping):
        raise TypeError(f"InternalFill or mapping required, got {type(item).__name__}")
    return InternalFill(
        venue=item["venue"],
        symbol=item["symbol"],
        side=item["side"],
        qty=item["qty"],
        price=item["price"],
        ts_ms=item["ts_ms"],
        cloid=_extract_cloid_from_mapping(item, "InternalFill"),
        trade_id=item.get("trade_id"),
        modeled_fee_usd=item.get("modeled_fee_usd", item.get("fee_usd")),
        modeled_fee_bp=item.get("modeled_fee_bp", item.get("fee_bp")),
        liquidity=item.get("liquidity", "taker"),
        is_reduce_only=item.get("is_reduce_only", False),
    )


def _coerce_venue_fill(item: Union[VenueFill, Mapping[str, Any]]) -> VenueFill:
    assert_no_secrets(item)
    if isinstance(item, VenueFill):
        return item
    if not isinstance(item, Mapping):
        raise TypeError(f"VenueFill or mapping required, got {type(item).__name__}")
    return VenueFill(
        venue=item["venue"],
        symbol=item["symbol"],
        side=item["side"],
        qty=item["qty"],
        price=item["price"],
        ts_ms=item["ts_ms"],
        trade_id=item["trade_id"],
        cloid=_extract_cloid_from_mapping(item, "VenueFill"),
        realized_fee_usd=item.get("realized_fee_usd", item.get("fee_usd")),
        realized_fee_bp=item.get("realized_fee_bp", item.get("fee_bp")),
        liquidity=item.get("liquidity", "taker"),
        exchange_order_id=item.get("exchange_order_id"),
    )


def _coerce_internal_funding(item: Union[InternalFundingEvent, Mapping[str, Any]]) -> InternalFundingEvent:
    assert_no_secrets(item)
    if isinstance(item, InternalFundingEvent):
        return item
    if not isinstance(item, Mapping):
        raise TypeError(f"InternalFundingEvent or mapping required, got {type(item).__name__}")
    return InternalFundingEvent(
        venue=item["venue"],
        symbol=item["symbol"],
        settlement_id=item["settlement_id"],
        settlement_ts_ms=item["settlement_ts_ms"],
        position_qty=item["position_qty"],
        mark_price=item["mark_price"],
        funding_rate=item["funding_rate"],
        payment_usd=item["payment_usd"],
        interval_h=item.get("interval_h"),
    )


def _coerce_venue_funding(item: Union[VenueFundingEvent, Mapping[str, Any]]) -> VenueFundingEvent:
    assert_no_secrets(item)
    if isinstance(item, VenueFundingEvent):
        return item
    if not isinstance(item, Mapping):
        raise TypeError(f"VenueFundingEvent or mapping required, got {type(item).__name__}")
    return VenueFundingEvent(
        venue=item["venue"],
        symbol=item["symbol"],
        settlement_id=item["settlement_id"],
        settlement_ts_ms=item["settlement_ts_ms"],
        position_qty=item["position_qty"],
        mark_price=item["mark_price"],
        funding_rate=item["funding_rate"],
        payment_usd=item["payment_usd"],
        interval_h=item.get("interval_h"),
    )


def _coerce_internal_transfer(item: Union[InternalTransfer, Mapping[str, Any]]) -> InternalTransfer:
    assert_no_secrets(item)
    if isinstance(item, InternalTransfer):
        return item
    if not isinstance(item, Mapping):
        raise TypeError(f"InternalTransfer or mapping required, got {type(item).__name__}")
    return InternalTransfer(
        transfer_id=item["transfer_id"],
        source_venue=item["source_venue"],
        dest_venue=item["dest_venue"],
        asset=item["asset"],
        outflow_amount=item["outflow_amount"],
        initiated_ts_ms=item["initiated_ts_ms"],
        expected_fee_amount=item.get("expected_fee_amount", _ZERO),
        tx_hash=item.get("tx_hash"),
        rail=item.get("rail", "bridge"),
    )


def _coerce_venue_receipt(item: Union[VenueTransferReceipt, Mapping[str, Any]]) -> VenueTransferReceipt:
    assert_no_secrets(item)
    if isinstance(item, VenueTransferReceipt):
        return item
    if not isinstance(item, Mapping):
        raise TypeError(f"VenueTransferReceipt or mapping required, got {type(item).__name__}")
    return VenueTransferReceipt(
        transfer_id=item["transfer_id"],
        dest_venue=item["dest_venue"],
        asset=item["asset"],
        inflow_amount=item["inflow_amount"],
        credited_ts_ms=item["credited_ts_ms"],
        fee_amount=item.get("fee_amount", _ZERO),
        source_venue=item.get("source_venue"),
        tx_hash=item.get("tx_hash"),
        receipt_id=item.get("receipt_id"),
    )


def _snap_label(venue: str, account_id: Optional[str]) -> str:
    return f"{venue}:{account_id}" if account_id is not None else venue


def _is_unified_account_mode(account_mode: str) -> bool:
    norm = re.sub(r"[^a-z0-9]+", "", account_mode.strip().lower())
    return norm == "unifiedaccount"


def _parse_account_key(raw: Any, name: str) -> Tuple[str, Optional[str]]:
    if isinstance(raw, str):
        text = _require_non_empty_str(raw, name)
        if ":" in text:
            v_raw, a_raw = text.split(":", 1)
            return _normalize_venue(v_raw, f"{name}.venue"), _require_non_empty_str(a_raw, f"{name}.account_id")
        return _normalize_venue(text, name), None
    if isinstance(raw, (tuple, list)) and len(raw) == 2:
        v = _normalize_venue(raw[0], f"{name}[0]")
        a = _require_non_empty_str(raw[1], f"{name}[1]") if raw[1] is not None else None
        return v, a
    if isinstance(raw, Mapping):
        v = _normalize_venue(raw["venue"], f"{name}.venue")
        raw_a = raw.get("account_id")
        a = _require_non_empty_str(raw_a, f"{name}.account_id") if raw_a is not None else None
        return v, a
    raise TypeError(f"{name}: expected venue string, (venue, account_id), or mapping, got {type(raw).__name__}")


def _normalize_expected_roster(
    expected_venues: Optional[Iterable[str]],
    expected_accounts: Optional[Iterable[Any]],
) -> Tuple[Tuple[str, ...], Tuple[Tuple[str, Optional[str]], ...], bool]:
    """Normalize declared expected venue/account rosters; returns (venues, accounts, empty_declared_roster)."""
    assert_no_secrets(expected_venues, _path="$.expected_venues")
    assert_no_secrets(expected_accounts, _path="$.expected_accounts")

    venues_set: Set[str] = set()
    accounts_set: Set[Tuple[str, Optional[str]]] = set()
    roster_supplied = (expected_venues is not None) or (expected_accounts is not None)

    if expected_venues is not None:
        if isinstance(expected_venues, (str, bytes, bytearray)):
            raise TypeError("expected_venues must be an iterable of venue strings, not a bare string")
        for idx, raw_v in enumerate(expected_venues):
            venues_set.add(_normalize_venue(raw_v, f"expected_venues[{idx}]"))

    if expected_accounts is not None:
        if isinstance(expected_accounts, (str, bytes, bytearray)):
            raise TypeError("expected_accounts must be an iterable of account specs, not a bare string")
        for idx, raw_a in enumerate(expected_accounts):
            v, a = _parse_account_key(raw_a, f"expected_accounts[{idx}]")
            if a is None:
                venues_set.add(v)
            else:
                accounts_set.add((v, a))

    empty_declared = roster_supplied and (len(venues_set) == 0 and len(accounts_set) == 0)
    return tuple(sorted(venues_set)), tuple(sorted(accounts_set, key=lambda x: (x[0], x[1] or ""))), empty_declared


def _coerce_balance_snapshots(
    raw: Union[Sequence[Union[VenueBalanceSnapshot, Mapping[str, Any]]], Mapping[str, Any]],
    side_label: str,
) -> Dict[Tuple[str, Optional[str]], VenueBalanceSnapshot]:
    assert_no_secrets(raw)
    out: Dict[Tuple[str, Optional[str]], VenueBalanceSnapshot] = {}
    items: List[Tuple[Optional[str], Any]] = []
    if isinstance(raw, Mapping):
        for k, v in raw.items():
            items.append((str(k), v))
    elif isinstance(raw, (list, tuple)):
        for v in raw:
            items.append((None, v))
    else:
        raise TypeError(f"{side_label} must be a sequence or venue->snapshot mapping")

    for map_key, item in items:
        key_venue: Optional[str] = None
        key_acct: Optional[str] = None
        if map_key is not None:
            key_venue, key_acct = _parse_account_key(map_key, f"{side_label} key")

        if isinstance(item, VenueBalanceSnapshot):
            snap = item
            if key_venue is not None and (key_venue != snap.venue or (key_acct is not None and key_acct != snap.account_id)):
                raise ValueError(
                    f"{side_label}: mapping key {map_key!r} does not match snapshot "
                    f"{_snap_label(snap.venue, snap.account_id)!r}"
                )
        elif isinstance(item, Mapping):
            venue_val = item.get("venue", key_venue)
            if venue_val is None:
                raise ValueError(f"{side_label}: snapshot missing 'venue'")
            acct_val = item.get("account_id", key_acct)
            snap = VenueBalanceSnapshot(
                venue=venue_val,
                equity_usd=item["equity_usd"],
                positions=item.get("positions", {}),
                snapshot_ts_ms=item.get("snapshot_ts_ms"),
                account_mode=item.get("account_mode", "default"),
                spot_usdc=item.get("spot_usdc"),
                perp_account_value=item.get("perp_account_value"),
                clock_skew_ms=item.get("clock_skew_ms"),
                account_id=acct_val,
            )
            if key_venue is not None and (key_venue != snap.venue or (key_acct is not None and key_acct != snap.account_id)):
                raise ValueError(
                    f"{side_label}: mapping key {map_key!r} does not match snapshot "
                    f"{_snap_label(snap.venue, snap.account_id)!r}"
                )
        else:
            raise TypeError(f"{side_label}: expected VenueBalanceSnapshot or mapping, got {type(item).__name__}")

        snap_key = (snap.venue, snap.account_id)
        if snap_key in out:
            raise ValueError(
                f"{side_label}: duplicate snapshot for {_snap_label(snap.venue, snap.account_id)!r}"
            )
        out[snap_key] = snap
    return out


# ---------------------------------------------------------------------------
# Engine 1: Fills, Ghost/Missing Detection & Fee-Tier / Rebate Drift
# ---------------------------------------------------------------------------

def _venue_fill_signature(f: VenueFill) -> Tuple[Any, ...]:
    return (
        f.venue,
        f.symbol,
        f.side,
        f.qty,
        f.price,
        f.ts_ms,
        f.cloid,
        f.realized_fee_usd,
        f.liquidity,
    )


def _internal_fill_signature(f: InternalFill) -> Tuple[Any, ...]:
    return (
        f.venue,
        f.symbol,
        f.side,
        f.qty,
        f.price,
        f.ts_ms,
        f.cloid,
        f.modeled_fee_usd,
        f.liquidity,
    )


def reconcile_fills_and_fees(
    internal_fills: Sequence[Union[InternalFill, Mapping[str, Any]]],
    venue_fills: Sequence[Union[VenueFill, Mapping[str, Any]]],
    *,
    fee_drift_warn_bp: DecimalLike = DEFAULT_FEE_DRIFT_WARN_BP,
    fee_drift_halt_bp: DecimalLike = DEFAULT_FEE_DRIFT_HALT_BP,
    qty_tol: DecimalLike = DEFAULT_QTY_TOL,
    usd_tol: DecimalLike = DEFAULT_USD_TOL,
    notional_tol_usd: DecimalLike = DEFAULT_NOTIONAL_TOL_USD,
    price_tol_rel: DecimalLike = DEFAULT_PRICE_TOL_REL,
    now_ms: Optional[int] = None,
    max_clock_skew_ms: int = DEFAULT_MAX_CLOCK_SKEW_MS,
    live: bool = False,
) -> Dict[str, Any]:
    """Reconcile internal OMS fills against external exchange fills & realized fees.

    Detects:
      - Missing external fills (exchange filled during disconnect -> unknown position)
      - Ghost internal fills (internal OMS booked fill unconfirmed by venue)
      - Duplicate venue trade IDs (idempotent dedup if identical; hard halt if conflicting)
      - Identity conflicts: conflicting `cloid`/`client_id` on matching `trade_id`, or
        conflicting explicit `trade_id`s on shared `cloid`/`client_id`
      - Qty, price, exact dollar notional drift (independent of relative-price bp gate),
        side, and symbol mismatches
      - Realized-vs-modeled fee-tier and maker/VIP rebate drift in exact Decimal bps
      - Future timestamps past `now_ms + max_clock_skew_ms` when `now_ms` is provided
    """
    _refuse_live(live, "reconcile_fills_and_fees")
    assert_no_secrets(internal_fills, _path="$.internal_fills")
    assert_no_secrets(venue_fills, _path="$.venue_fills")

    warn_bp = _to_nonneg_decimal(fee_drift_warn_bp, "fee_drift_warn_bp")
    halt_bp = _to_nonneg_decimal(fee_drift_halt_bp, "fee_drift_halt_bp")
    if warn_bp > halt_bp:
        raise ValueError(f"fee_drift_warn_bp ({warn_bp}) cannot exceed fee_drift_halt_bp ({halt_bp})")
    q_tol = _to_nonneg_decimal(qty_tol, "qty_tol")
    u_tol = _to_nonneg_decimal(usd_tol, "usd_tol")
    n_tol = _to_nonneg_decimal(notional_tol_usd, "notional_tol_usd")
    p_tol_rel = _to_nonneg_decimal(price_tol_rel, "price_tol_rel")
    skew_limit = _require_int(max_clock_skew_ms, "max_clock_skew_ms")
    ref_now_ms: Optional[int] = _require_int(now_ms, "now_ms") if now_ms is not None else None

    coerced_internal = [_coerce_internal_fill(x) for x in internal_fills]
    coerced_venue = [_coerce_venue_fill(x) for x in venue_fills]

    breaks: List[ReconciliationBreak] = []
    status = STATUS_CLEAN

    # 1. Deduplicate venue fills strictly by canonical (venue, trade_id).
    dedup_venue_by_tid: Dict[Tuple[str, str], VenueFill] = {}
    duplicate_venue_trade_ids: List[str] = []
    conflicting_venue_tids: Set[Tuple[str, str]] = set()
    for vf in coerced_venue:
        if ref_now_ms is not None and vf.ts_ms > ref_now_ms + skew_limit:
            breaks.append(
                ReconciliationBreak(
                    code="CLOCK_SKEW_HALT",
                    severity="HALT",
                    category="clock",
                    venue=vf.venue,
                    symbol=vf.symbol,
                    entity_id=vf.trade_id,
                    message=(
                        f"Venue fill {vf.trade_id} timestamp {vf.ts_ms} exceeds "
                        f"now_ms ({ref_now_ms}) + clock skew ({skew_limit}ms)"
                    ),
                    details={"ts_ms": vf.ts_ms, "now_ms": ref_now_ms, "max_clock_skew_ms": skew_limit},
                )
            )
            status = _escalate_status(status, STATUS_RECON_BREAK_HALT)

        k = (vf.venue, vf.trade_id)
        if k in dedup_venue_by_tid:
            existing = dedup_venue_by_tid[k]
            if _venue_fill_signature(existing) == _venue_fill_signature(vf):
                duplicate_venue_trade_ids.append(f"{vf.venue}:{vf.trade_id}")
            else:
                conflicting_venue_tids.add(k)
                breaks.append(
                    ReconciliationBreak(
                        code="CONFLICTING_DUPLICATE_VENUE_TRADE_ID",
                        severity="HALT",
                        category="fills",
                        venue=vf.venue,
                        symbol=vf.symbol,
                        entity_id=vf.trade_id,
                        message=(
                            f"Conflicting duplicate venue trade_id {vf.trade_id} on {vf.venue}: "
                            f"economic fields disagree across duplicate records"
                        ),
                        discrepancy_qty=abs(_dec_sub(existing.qty, vf.qty)),
                        discrepancy_usd=abs(_dec_sub(existing.notional_usd, vf.notional_usd)),
                    )
                )
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
        else:
            dedup_venue_by_tid[k] = vf

    # 2. Deduplicate internal fills when trade_id is populated.
    dedup_internal: List[InternalFill] = []
    seen_internal_tids: Dict[Tuple[str, str], InternalFill] = {}
    duplicate_internal_trade_ids: List[str] = []
    for inf in coerced_internal:
        if ref_now_ms is not None and inf.ts_ms > ref_now_ms + skew_limit:
            breaks.append(
                ReconciliationBreak(
                    code="CLOCK_SKEW_HALT",
                    severity="HALT",
                    category="clock",
                    venue=inf.venue,
                    symbol=inf.symbol,
                    entity_id=inf.trade_id or inf.cloid or "unknown",
                    message=(
                        f"Internal fill timestamp {inf.ts_ms} exceeds "
                        f"now_ms ({ref_now_ms}) + clock skew ({skew_limit}ms)"
                    ),
                    details={"ts_ms": inf.ts_ms, "now_ms": ref_now_ms, "max_clock_skew_ms": skew_limit},
                )
            )
            status = _escalate_status(status, STATUS_RECON_BREAK_HALT)

        if inf.trade_id is not None:
            k = (inf.venue, inf.trade_id)
            if k in seen_internal_tids:
                existing = seen_internal_tids[k]
                if _internal_fill_signature(existing) == _internal_fill_signature(inf):
                    duplicate_internal_trade_ids.append(f"{inf.venue}:{inf.trade_id}")
                    continue
                breaks.append(
                    ReconciliationBreak(
                        code="CONFLICTING_DUPLICATE_INTERNAL_FILL_ID",
                        severity="HALT",
                        category="fills",
                        venue=inf.venue,
                        symbol=inf.symbol,
                        entity_id=inf.trade_id,
                        message=(
                            f"Conflicting duplicate internal trade_id {inf.trade_id} on {inf.venue}"
                        ),
                        discrepancy_qty=abs(_dec_sub(existing.qty, inf.qty)),
                        discrepancy_usd=abs(_dec_sub(existing.notional_usd, inf.notional_usd)),
                    )
                )
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
                continue
            seen_internal_tids[k] = inf
        dedup_internal.append(inf)

    # 3. Canonical matching: Pass 1 by (venue, trade_id); Pass 2 by (venue, cloid) ONLY when internal trade_id is absent.
    matched_venue_tids: Set[Tuple[str, str]] = set()
    matched_internal_indices: Set[int] = set()
    match_groups: List[Tuple[str, str, List[InternalFill], List[VenueFill]]] = []
    fill_identity_conflicts = 0

    for idx, inf in enumerate(dedup_internal):
        if inf.trade_id is not None:
            k = (inf.venue, inf.trade_id)
            if k in dedup_venue_by_tid and k not in matched_venue_tids:
                matched_internal_indices.add(idx)
                matched_venue_tids.add(k)
                match_groups.append(("trade_id", f"{inf.venue}:{inf.trade_id}", [inf], [dedup_venue_by_tid[k]]))

    # Detect explicit conflicting trade_ids sharing the same (venue, cloid) before Pass 2 aggregation.
    all_venue_by_cloid: Dict[Tuple[str, str], List[VenueFill]] = {}
    for k in sorted(dedup_venue_by_tid):
        vf = dedup_venue_by_tid[k]
        if vf.cloid is not None:
            all_venue_by_cloid.setdefault((vf.venue, vf.cloid), []).append(vf)

    unmatched_explicit_tid_by_cloid: Dict[Tuple[str, str], List[InternalFill]] = {}
    for idx, inf in enumerate(dedup_internal):
        if idx in matched_internal_indices:
            continue
        if inf.trade_id is not None and inf.cloid is not None:
            unmatched_explicit_tid_by_cloid.setdefault((inf.venue, inf.cloid), []).append(inf)

    conflicting_cloids: Set[Tuple[str, str]] = set()
    for ck in sorted(unmatched_explicit_tid_by_cloid):
        ven_with_cloid = all_venue_by_cloid.get(ck)
        if not ven_with_cloid:
            continue
        int_list = unmatched_explicit_tid_by_cloid[ck]
        int_tids = sorted({f.trade_id for f in int_list if f.trade_id is not None})
        ven_tids = sorted({f.trade_id for f in ven_with_cloid})
        conflicting_cloids.add(ck)
        fill_identity_conflicts += 1
        venue_name, cloid_val = ck
        conflict_sym = sorted({f.symbol for f in ven_with_cloid})[0]
        conflict_notional = _ZERO
        for f in int_list:
            conflict_notional = _dec_add(conflict_notional, f.notional_usd)
        breaks.append(
            ReconciliationBreak(
                code="FILL_IDENTITY_CONFLICT",
                severity="HALT",
                category="fills",
                venue=venue_name,
                symbol=conflict_sym,
                entity_id=f"{venue_name}:{cloid_val}",
                message=(
                    f"Fill identity conflict on {venue_name}:{cloid_val}: shared cloid/client_id has "
                    f"conflicting explicit trade_id(s) (internal={int_tids} vs venue={ven_tids}); "
                    f"cloid aggregation refused"
                ),
                discrepancy_usd=conflict_notional,
                details={
                    "conflict_type": "trade_id_mismatch_on_cloid",
                    "cloid": cloid_val,
                    "internal_trade_ids": int_tids,
                    "venue_trade_ids": ven_tids,
                },
            )
        )
        status = _escalate_status(status, STATUS_RECON_BREAK_HALT)

    # Detect ambiguous multi-(symbol, side) reuse under one (venue, cloid) before Pass 2 aggregation.
    cloid_symbol_sides: Dict[Tuple[str, str], Set[Tuple[str, str]]] = {}
    cloid_notional_by_key: Dict[Tuple[str, str], Decimal] = {}
    for inf in dedup_internal:
        if inf.cloid is not None:
            ck = (inf.venue, inf.cloid)
            cloid_symbol_sides.setdefault(ck, set()).add((inf.symbol, inf.side))
            cloid_notional_by_key[ck] = _dec_add(cloid_notional_by_key.get(ck, _ZERO), inf.notional_usd)
    for k in sorted(dedup_venue_by_tid):
        vf = dedup_venue_by_tid[k]
        if vf.cloid is not None:
            ck = (vf.venue, vf.cloid)
            cloid_symbol_sides.setdefault(ck, set()).add((vf.symbol, vf.side))
            cloid_notional_by_key[ck] = _dec_add(cloid_notional_by_key.get(ck, _ZERO), vf.notional_usd)

    ambiguous_cloids: Set[Tuple[str, str]] = set()
    for ck in sorted(cloid_symbol_sides):
        sym_sides = sorted(cloid_symbol_sides[ck])
        if len(sym_sides) > 1:
            ambiguous_cloids.add(ck)
            fill_identity_conflicts += 1
            venue_name, cloid_val = ck
            syms = sorted({s for s, _ in sym_sides})
            sides = sorted({sd for _, sd in sym_sides})
            breaks.append(
                ReconciliationBreak(
                    code="FILL_IDENTITY_CONFLICT",
                    severity="HALT",
                    category="fills",
                    venue=venue_name,
                    symbol=syms[0],
                    entity_id=f"{venue_name}:{cloid_val}",
                    message=(
                        f"Fill identity conflict on {venue_name}:{cloid_val}: shared cloid/client_id "
                        f"spans multiple (symbol, side) pairs {sym_sides}; cross-symbol/side aggregation refused"
                    ),
                    discrepancy_usd=cloid_notional_by_key.get(ck, _ZERO),
                    details={
                        "conflict_type": "ambiguous_symbol_or_side_on_cloid",
                        "cloid": cloid_val,
                        "symbols": syms,
                        "sides": sides,
                        "symbol_sides": [[s, sd] for s, sd in sym_sides],
                    },
                )
            )
            status = _escalate_status(status, STATUS_RECON_BREAK_HALT)

    # Pass 2: cloid/client_id aggregation strictly ONLY when internal trade_id is absent/blank,
    # keyed strictly by (venue, cloid, symbol, side) so qty & dollar drift are NEVER netted
    # across distinct symbols or sides sharing one cloid.
    unmatched_internal_by_cloid: Dict[Tuple[str, str, str, str], List[int]] = {}
    for idx, inf in enumerate(dedup_internal):
        if idx in matched_internal_indices:
            continue
        if inf.trade_id is None and inf.cloid is not None:
            ck = (inf.venue, inf.cloid)
            if ck not in conflicting_cloids:
                ck4 = (inf.venue, inf.cloid, inf.symbol, inf.side)
                unmatched_internal_by_cloid.setdefault(ck4, []).append(idx)

    unmatched_venue_by_cloid: Dict[Tuple[str, str, str, str], List[Tuple[str, str]]] = {}
    for k, vf in dedup_venue_by_tid.items():
        if k in matched_venue_tids:
            continue
        if vf.cloid is not None:
            ck = (vf.venue, vf.cloid)
            if ck not in conflicting_cloids:
                ck4 = (vf.venue, vf.cloid, vf.symbol, vf.side)
                unmatched_venue_by_cloid.setdefault(ck4, []).append(k)

    for ck4 in sorted(set(unmatched_internal_by_cloid) & set(unmatched_venue_by_cloid)):
        venue_name, cloid_val, sym_val, side_val = ck4
        ck = (venue_name, cloid_val)
        int_idxs = unmatched_internal_by_cloid[ck4]
        ven_keys = sorted(unmatched_venue_by_cloid[ck4])
        for idx in int_idxs:
            matched_internal_indices.add(idx)
        for vk in ven_keys:
            matched_venue_tids.add(vk)
        match_key = (
            f"{venue_name}:{cloid_val}:{sym_val}:{side_val}"
            if ck in ambiguous_cloids
            else f"{venue_name}:{cloid_val}"
        )
        match_groups.append(
            (
                "cloid",
                match_key,
                [dedup_internal[i] for i in int_idxs],
                [dedup_venue_by_tid[vk] for vk in ven_keys],
            )
        )

    # 4. Evaluate matched groups for identity, symbol/side/qty/price/notional/fee-drift.
    matched_records: List[Dict[str, Any]] = []
    total_int_notional_usd = _ZERO
    total_notional_usd = _ZERO
    total_modeled_fee_usd = _ZERO
    total_realized_fee_usd = _ZERO
    fill_notional_disc_usd = _ZERO
    fill_qty_abs_disc = _ZERO
    max_abs_fill_fee_drift_bp = _ZERO

    per_venue_agg: Dict[str, Dict[str, Decimal]] = {}

    def _ensure_venue_agg(v: str) -> Dict[str, Decimal]:
        if v not in per_venue_agg:
            per_venue_agg[v] = {
                "int_notional_usd": _ZERO,
                "notional_usd": _ZERO,
                "modeled_fee_usd": _ZERO,
                "realized_fee_usd": _ZERO,
                "matched_groups": _ZERO,
                "missing_external_fills": _ZERO,
                "ghost_internal_fills": _ZERO,
            }
        return per_venue_agg[v]

    for match_by, match_key, int_group, ven_group in sorted(match_groups, key=lambda x: x[1]):
        venue = ven_group[0].venue
        v_agg = _ensure_venue_agg(venue)
        v_agg["matched_groups"] = _dec_add(v_agg["matched_groups"], _ONE)

        int_symbols = sorted({f.symbol for f in int_group})
        ven_symbols = sorted({f.symbol for f in ven_group})
        int_sides = sorted({f.side for f in int_group})
        ven_sides = sorted({f.side for f in ven_group})
        primary_sym = ven_symbols[0]
        group_identity_conflict = bool(
            match_by == "cloid"
            and ven_group[0].cloid is not None
            and (venue, ven_group[0].cloid) in ambiguous_cloids
        )

        # Strict identity check: when matched by trade_id and both sides provide cloid/client_id, they MUST agree.
        if match_by == "trade_id":
            inf0 = int_group[0]
            vf0 = ven_group[0]
            if inf0.cloid is not None and vf0.cloid is not None and inf0.cloid != vf0.cloid:
                group_identity_conflict = True
                fill_identity_conflicts += 1
                breaks.append(
                    ReconciliationBreak(
                        code="FILL_IDENTITY_CONFLICT",
                        severity="HALT",
                        category="fills",
                        venue=venue,
                        symbol=primary_sym,
                        entity_id=match_key,
                        message=(
                            f"Fill identity conflict on {match_key}: matching trade_id {inf0.trade_id!r} "
                            f"has conflicting cloid/client_id (internal={inf0.cloid!r} vs venue={vf0.cloid!r})"
                        ),
                        discrepancy_usd=abs(_dec_sub(inf0.notional_usd, vf0.notional_usd)),
                        details={
                            "conflict_type": "cloid_mismatch_on_trade_id",
                            "trade_id": inf0.trade_id,
                            "internal_cloid": inf0.cloid,
                            "venue_cloid": vf0.cloid,
                        },
                    )
                )
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)

        if len(int_symbols) != 1 or len(ven_symbols) != 1 or int_symbols != ven_symbols:
            breaks.append(
                ReconciliationBreak(
                    code="FILL_SYMBOL_MISMATCH",
                    severity="HALT",
                    category="fills",
                    venue=venue,
                    symbol=primary_sym,
                    entity_id=match_key,
                    message=f"Symbol mismatch on {match_key}: internal={int_symbols}, venue={ven_symbols}",
                    details={"internal_symbols": int_symbols, "venue_symbols": ven_symbols},
                )
            )
            status = _escalate_status(status, STATUS_RECON_BREAK_HALT)

        if len(int_sides) != 1 or len(ven_sides) != 1 or int_sides != ven_sides:
            breaks.append(
                ReconciliationBreak(
                    code="FILL_SIDE_MISMATCH",
                    severity="HALT",
                    category="fills",
                    venue=venue,
                    symbol=primary_sym,
                    entity_id=match_key,
                    message=f"Side mismatch on {match_key}: internal={int_sides}, venue={ven_sides}",
                    details={"internal_sides": int_sides, "venue_sides": ven_sides},
                )
            )
            status = _escalate_status(status, STATUS_RECON_BREAK_HALT)

        int_qty = _ZERO
        int_notional = _ZERO
        int_fee_usd = _ZERO
        for f in int_group:
            int_qty = _dec_add(int_qty, f.qty)
            int_notional = _dec_add(int_notional, f.notional_usd)
            assert f.modeled_fee_usd is not None
            int_fee_usd = _dec_add(int_fee_usd, f.modeled_fee_usd)

        ven_qty = _ZERO
        ven_notional = _ZERO
        ven_fee_usd = _ZERO
        for f in ven_group:
            ven_qty = _dec_add(ven_qty, f.qty)
            ven_notional = _dec_add(ven_notional, f.notional_usd)
            assert f.realized_fee_usd is not None
            ven_fee_usd = _dec_add(ven_fee_usd, f.realized_fee_usd)

        int_vwap = _dec_div(int_notional, int_qty)
        ven_vwap = _dec_div(ven_notional, ven_qty)

        qty_diff = _dec_sub(int_qty, ven_qty)
        notional_diff = _dec_sub(int_notional, ven_notional)
        abs_notional_diff = abs(notional_diff)
        price_rel_diff = abs(_dec_div(_dec_sub(int_vwap, ven_vwap), ven_vwap))
        price_rel_diff_bp = _dec_mul(price_rel_diff, _TEN_THOUSAND)

        # ALWAYS compute and accumulate exact Decimal dollar notional discrepancy
        # unconditionally and independently of the relative-price bp gate.
        fill_notional_disc_usd = _dec_add(fill_notional_disc_usd, abs_notional_diff)

        if abs(qty_diff) > q_tol:
            fill_qty_abs_disc = _dec_add(fill_qty_abs_disc, abs(qty_diff))
            breaks.append(
                ReconciliationBreak(
                    code="FILL_QTY_MISMATCH",
                    severity="HALT",
                    category="fills",
                    venue=venue,
                    symbol=primary_sym,
                    entity_id=match_key,
                    message=(
                        f"Fill quantity mismatch on {match_key}: "
                        f"internal={_fmt_qty(int_qty)} vs venue={_fmt_qty(ven_qty)}"
                    ),
                    discrepancy_qty=abs(qty_diff),
                    discrepancy_usd=abs_notional_diff,
                )
            )
            status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
        else:
            price_breach = price_rel_diff > p_tol_rel and abs_notional_diff > u_tol
            notional_breach = abs_notional_diff > n_tol
            if price_breach:
                breaks.append(
                    ReconciliationBreak(
                        code="FILL_PRICE_MISMATCH",
                        severity="HALT",
                        category="fills",
                        venue=venue,
                        symbol=primary_sym,
                        entity_id=match_key,
                        message=(
                            f"Fill execution price mismatch on {match_key}: "
                            f"internal_vwap={int_vwap:.6f} vs venue_vwap={ven_vwap:.6f} "
                            f"(abs_notional_diff={_fmt_usd(abs_notional_diff)} USD)"
                        ),
                        discrepancy_usd=abs_notional_diff,
                        discrepancy_bp=price_rel_diff_bp,
                        details={
                            "internal_notional_usd": _fmt_usd(int_notional),
                            "venue_notional_usd": _fmt_usd(ven_notional),
                            "notional_diff_usd": _fmt_usd(notional_diff),
                            "abs_notional_discrepancy_usd": _fmt_usd(abs_notional_diff),
                            "price_rel_diff_bp": _fmt_bp(price_rel_diff_bp),
                        },
                    )
                )
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
            elif notional_breach:
                breaks.append(
                    ReconciliationBreak(
                        code="FILL_NOTIONAL_MISMATCH",
                        severity="HALT",
                        category="fills",
                        venue=venue,
                        symbol=primary_sym,
                        entity_id=match_key,
                        message=(
                            f"Fill absolute dollar notional drift on {match_key}: "
                            f"internal={_fmt_usd(int_notional)} vs venue={_fmt_usd(ven_notional)} "
                            f"(abs_diff={_fmt_usd(abs_notional_diff)} USD > tol={_fmt_usd(n_tol)} USD, "
                            f"price_rel_diff={_fmt_bp(price_rel_diff_bp)}bp)"
                        ),
                        discrepancy_usd=abs_notional_diff,
                        discrepancy_bp=price_rel_diff_bp,
                        details={
                            "internal_notional_usd": _fmt_usd(int_notional),
                            "venue_notional_usd": _fmt_usd(ven_notional),
                            "notional_diff_usd": _fmt_usd(notional_diff),
                            "abs_notional_discrepancy_usd": _fmt_usd(abs_notional_diff),
                            "notional_tol_usd": _fmt_usd(n_tol),
                            "price_rel_diff_bp": _fmt_bp(price_rel_diff_bp),
                        },
                    )
                )
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)

        # Exact Decimal fee drift in bps: modeled bps on internal notional vs realized bps on venue notional.
        modeled_bp = _dec_mul(_dec_div(int_fee_usd, int_notional), _TEN_THOUSAND)
        realized_bp = _dec_mul(_dec_div(ven_fee_usd, ven_notional), _TEN_THOUSAND)
        drift_bp = _dec_sub(realized_bp, modeled_bp)
        drift_usd = _dec_sub(ven_fee_usd, int_fee_usd)
        abs_drift_bp = abs(drift_bp)
        if abs_drift_bp > max_abs_fill_fee_drift_bp:
            max_abs_fill_fee_drift_bp = abs_drift_bp

        fee_status = STATUS_CLEAN
        if abs_drift_bp >= halt_bp:
            fee_status = STATUS_RECON_BREAK_HALT
            breaks.append(
                ReconciliationBreak(
                    code="FEE_DRIFT_HALT",
                    severity="HALT",
                    category="fees",
                    venue=venue,
                    symbol=primary_sym,
                    entity_id=match_key,
                    message=(
                        f"Severe fee-tier/rebate drift on {match_key}: "
                        f"realized={_fmt_bp(realized_bp)}bp vs modeled={_fmt_bp(modeled_bp)}bp "
                        f"(drift={_fmt_bp(drift_bp)}bp >= halt={_fmt_bp(halt_bp)}bp)"
                    ),
                    discrepancy_usd=drift_usd,
                    discrepancy_bp=drift_bp,
                    details={
                        "modeled_fee_bp": _fmt_bp(modeled_bp),
                        "realized_fee_bp": _fmt_bp(realized_bp),
                        "modeled_fee_usd": _fmt_usd(int_fee_usd),
                        "realized_fee_usd": _fmt_usd(ven_fee_usd),
                    },
                )
            )
            status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
        elif abs_drift_bp >= warn_bp:
            fee_status = STATUS_WARN_FEE_DRIFT
            breaks.append(
                ReconciliationBreak(
                    code="FEE_DRIFT_WARN",
                    severity="WARN",
                    category="fees",
                    venue=venue,
                    symbol=primary_sym,
                    entity_id=match_key,
                    message=(
                        f"Fee-tier/rebate drift warning on {match_key}: "
                        f"realized={_fmt_bp(realized_bp)}bp vs modeled={_fmt_bp(modeled_bp)}bp "
                        f"(drift={_fmt_bp(drift_bp)}bp >= warn={_fmt_bp(warn_bp)}bp)"
                    ),
                    discrepancy_usd=drift_usd,
                    discrepancy_bp=drift_bp,
                    details={
                        "modeled_fee_bp": _fmt_bp(modeled_bp),
                        "realized_fee_bp": _fmt_bp(realized_bp),
                        "modeled_fee_usd": _fmt_usd(int_fee_usd),
                        "realized_fee_usd": _fmt_usd(ven_fee_usd),
                    },
                )
            )
            status = _escalate_status(status, STATUS_WARN_FEE_DRIFT)

        total_int_notional_usd = _dec_add(total_int_notional_usd, int_notional)
        total_notional_usd = _dec_add(total_notional_usd, ven_notional)
        total_modeled_fee_usd = _dec_add(total_modeled_fee_usd, int_fee_usd)
        total_realized_fee_usd = _dec_add(total_realized_fee_usd, ven_fee_usd)
        v_agg["int_notional_usd"] = _dec_add(v_agg["int_notional_usd"], int_notional)
        v_agg["notional_usd"] = _dec_add(v_agg["notional_usd"], ven_notional)
        v_agg["modeled_fee_usd"] = _dec_add(v_agg["modeled_fee_usd"], int_fee_usd)
        v_agg["realized_fee_usd"] = _dec_add(v_agg["realized_fee_usd"], ven_fee_usd)

        matched_records.append(
            {
                "match_by": match_by,
                "match_key": match_key,
                "venue": venue,
                "symbol": primary_sym,
                "side": ven_sides[0],
                "identity_conflict": group_identity_conflict,
                "internal_fill_count": len(int_group),
                "venue_fill_count": len(ven_group),
                "venue_trade_ids": sorted(f.trade_id for f in ven_group),
                "internal_qty": _fmt_qty(int_qty),
                "venue_qty": _fmt_qty(ven_qty),
                "qty_diff": _fmt_qty(qty_diff),
                "internal_notional_usd": _fmt_usd(int_notional),
                "venue_notional_usd": _fmt_usd(ven_notional),
                "notional_diff_usd": _fmt_usd(notional_diff),
                "abs_notional_discrepancy_usd": _fmt_usd(abs_notional_diff),
                "price_rel_diff_bp": _fmt_bp(price_rel_diff_bp),
                "modeled_fee_usd": _fmt_usd(int_fee_usd),
                "realized_fee_usd": _fmt_usd(ven_fee_usd),
                "fee_drift_usd": _fmt_usd(drift_usd),
                "modeled_fee_bp": _fmt_bp(modeled_bp),
                "realized_fee_bp": _fmt_bp(realized_bp),
                "fee_drift_bp": _fmt_bp(drift_bp),
                "fee_status": fee_status,
            }
        )

    # 5. Unmatched external venue fills -> MISSING_EXTERNAL_FILL (unknown position -> HARD HALT).
    missing_external_fills: List[Dict[str, Any]] = []
    for k in sorted(dedup_venue_by_tid):
        if k in matched_venue_tids:
            continue
        vf = dedup_venue_by_tid[k]
        v_agg = _ensure_venue_agg(vf.venue)
        v_agg["missing_external_fills"] = _dec_add(v_agg["missing_external_fills"], _ONE)
        fill_qty_abs_disc = _dec_add(fill_qty_abs_disc, vf.qty)
        fill_notional_disc_usd = _dec_add(fill_notional_disc_usd, vf.notional_usd)
        breaks.append(
            ReconciliationBreak(
                code="MISSING_EXTERNAL_FILL",
                severity="HALT",
                category="fills",
                venue=vf.venue,
                symbol=vf.symbol,
                entity_id=vf.trade_id,
                message=(
                    f"Missing external fill on {vf.venue} ({vf.symbol} {vf.side} "
                    f"{_fmt_qty(vf.qty)} @ {vf.price:f}, trade_id={vf.trade_id}): "
                    f"executed on exchange without internal OMS record (unknown position)"
                ),
                discrepancy_usd=vf.notional_usd,
                discrepancy_qty=vf.qty,
                details={"cloid": vf.cloid, "ts_ms": vf.ts_ms},
            )
        )
        status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
        missing_external_fills.append(
            {
                "venue": vf.venue,
                "symbol": vf.symbol,
                "side": vf.side,
                "trade_id": vf.trade_id,
                "cloid": vf.cloid,
                "qty": _fmt_qty(vf.qty),
                "notional_usd": _fmt_usd(vf.notional_usd),
                "realized_fee_usd": _fmt_usd(vf.realized_fee_usd or _ZERO),
                "ts_ms": vf.ts_ms,
            }
        )

    # 6. Unmatched internal OMS fills -> GHOST_INTERNAL_FILL (phantom position -> HARD HALT).
    ghost_internal_fills: List[Dict[str, Any]] = []
    unmatched_internals = [
        dedup_internal[idx]
        for idx in range(len(dedup_internal))
        if idx not in matched_internal_indices
    ]
    unmatched_internals.sort(
        key=lambda f: (f.venue, f.symbol, f.trade_id or "", f.cloid or "", f.ts_ms)
    )
    for inf in unmatched_internals:
        v_agg = _ensure_venue_agg(inf.venue)
        v_agg["ghost_internal_fills"] = _dec_add(v_agg["ghost_internal_fills"], _ONE)
        entity_id = inf.trade_id or inf.cloid or "unknown"
        fill_qty_abs_disc = _dec_add(fill_qty_abs_disc, inf.qty)
        fill_notional_disc_usd = _dec_add(fill_notional_disc_usd, inf.notional_usd)
        breaks.append(
            ReconciliationBreak(
                code="GHOST_INTERNAL_FILL",
                severity="HALT",
                category="fills",
                venue=inf.venue,
                symbol=inf.symbol,
                entity_id=entity_id,
                message=(
                    f"Ghost internal fill on {inf.venue} ({inf.symbol} {inf.side} "
                    f"{_fmt_qty(inf.qty)} @ {inf.price:f}, id={entity_id}): "
                    f"booked internally but unconfirmed by exchange"
                ),
                discrepancy_usd=inf.notional_usd,
                discrepancy_qty=inf.qty,
                details={"cloid": inf.cloid, "trade_id": inf.trade_id, "ts_ms": inf.ts_ms},
            )
        )
        status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
        ghost_internal_fills.append(
            {
                "venue": inf.venue,
                "symbol": inf.symbol,
                "side": inf.side,
                "trade_id": inf.trade_id,
                "cloid": inf.cloid,
                "qty": _fmt_qty(inf.qty),
                "notional_usd": _fmt_usd(inf.notional_usd),
                "modeled_fee_usd": _fmt_usd(inf.modeled_fee_usd or _ZERO),
                "ts_ms": inf.ts_ms,
            }
        )

    # 7. Aggregate weighted fee drift metrics & per-venue schedule provenance.
    total_fee_drift_usd = _dec_sub(total_realized_fee_usd, total_modeled_fee_usd)
    if total_notional_usd > _ZERO and total_int_notional_usd > _ZERO:
        weighted_modeled_bp = _dec_mul(_dec_div(total_modeled_fee_usd, total_int_notional_usd), _TEN_THOUSAND)
        weighted_realized_bp = _dec_mul(_dec_div(total_realized_fee_usd, total_notional_usd), _TEN_THOUSAND)
        weighted_drift_bp = _dec_sub(weighted_realized_bp, weighted_modeled_bp)
    else:
        weighted_modeled_bp = _ZERO
        weighted_realized_bp = _ZERO
        weighted_drift_bp = _ZERO

    per_venue_summary: Dict[str, Dict[str, Any]] = {}
    for v in sorted(per_venue_agg):
        va = per_venue_agg[v]
        spec = VENUE_SETTLEMENT_SPECS.get(v)
        v_int_notional = va["int_notional_usd"]
        v_notional = va["notional_usd"]
        v_mod = va["modeled_fee_usd"]
        v_real = va["realized_fee_usd"]
        v_drift_usd = _dec_sub(v_real, v_mod)
        if v_notional > _ZERO and v_int_notional > _ZERO:
            v_mod_bp = _dec_mul(_dec_div(v_mod, v_int_notional), _TEN_THOUSAND)
            v_real_bp = _dec_mul(_dec_div(v_real, v_notional), _TEN_THOUSAND)
            v_drift_bp = _dec_sub(v_real_bp, v_mod_bp)
        else:
            v_mod_bp = _ZERO
            v_real_bp = _ZERO
            v_drift_bp = _ZERO
        per_venue_summary[v] = {
            "matched_groups": int(va["matched_groups"]),
            "missing_external_fills": int(va["missing_external_fills"]),
            "ghost_internal_fills": int(va["ghost_internal_fills"]),
            "notional_usd": _fmt_usd(v_notional),
            "modeled_fee_usd": _fmt_usd(v_mod),
            "realized_fee_usd": _fmt_usd(v_real),
            "fee_drift_usd": _fmt_usd(v_drift_usd),
            "weighted_modeled_fee_bp": _fmt_bp(v_mod_bp),
            "weighted_realized_fee_bp": _fmt_bp(v_real_bp),
            "weighted_fee_drift_bp": _fmt_bp(v_drift_bp),
            "fee_schedule_verified": bool(spec["fee_schedule_verified"]) if spec is not None else False,
        }

    breaks.sort(key=lambda b: b.sort_key())
    openings_allowed = status not in _HALT_STATUSES

    result: Dict[str, Any] = {
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "status": status,
        "openings_allowed": openings_allowed,
        "reductions_allowed": True,
        "counts": {
            "internal_fills_input": len(coerced_internal),
            "venue_fills_input": len(coerced_venue),
            "venue_fills_deduped": len(dedup_venue_by_tid),
            "duplicate_venue_trade_ids_deduped": len(duplicate_venue_trade_ids),
            "duplicate_internal_trade_ids_deduped": len(duplicate_internal_trade_ids),
            "matched_groups": len(matched_records),
            "fill_identity_conflicts": fill_identity_conflicts,
            "missing_external_fills": len(missing_external_fills),
            "ghost_internal_fills": len(ghost_internal_fills),
            "breaks_total": len(breaks),
            "halt_breaks": sum(1 for b in breaks if b.severity == "HALT"),
            "warn_breaks": sum(1 for b in breaks if b.severity == "WARN"),
        },
        "thresholds": {
            "fee_drift_warn_bp": _fmt_bp(warn_bp),
            "fee_drift_halt_bp": _fmt_bp(halt_bp),
            "qty_tol": _fmt_qty(q_tol),
            "usd_tol": _fmt_usd(u_tol),
            "notional_tol_usd": _fmt_usd(n_tol),
            "price_tol_rel_bp": _fmt_bp(_dec_mul(p_tol_rel, _TEN_THOUSAND)),
        },
        "totals": {
            "matched_notional_usd": _fmt_usd(total_notional_usd),
            "modeled_fee_usd": _fmt_usd(total_modeled_fee_usd),
            "realized_fee_usd": _fmt_usd(total_realized_fee_usd),
            "fee_drift_usd": _fmt_usd(total_fee_drift_usd),
            "abs_fee_drift_usd": _fmt_usd(abs(total_fee_drift_usd)),
            "adverse_fee_drift_usd": _fmt_usd(total_fee_drift_usd if total_fee_drift_usd > _ZERO else _ZERO),
            "weighted_modeled_fee_bp": _fmt_bp(weighted_modeled_bp),
            "weighted_realized_fee_bp": _fmt_bp(weighted_realized_bp),
            "weighted_fee_drift_bp": _fmt_bp(weighted_drift_bp),
            "max_abs_fill_fee_drift_bp": _fmt_bp(max_abs_fill_fee_drift_bp),
            "fill_notional_discrepancy_usd": _fmt_usd(fill_notional_disc_usd),
            "fill_qty_abs_discrepancy": _fmt_qty(fill_qty_abs_disc),
        },
        "duplicate_venue_trade_ids": sorted(duplicate_venue_trade_ids),
        "duplicate_internal_trade_ids": sorted(duplicate_internal_trade_ids),
        "per_venue": per_venue_summary,
        "matched_fills": matched_records,
        "missing_external_fills": missing_external_fills,
        "ghost_internal_fills": ghost_internal_fills,
        "breaks": [b.to_dict() for b in breaks],
    }
    assert_no_secrets(result)
    return _sanitize_json_strict(result)


# ---------------------------------------------------------------------------
# Engine 2: Funding Statements, Sign Convention, Duplicate IDs & Intervals
# ---------------------------------------------------------------------------

def _funding_signature(ev: Union[InternalFundingEvent, VenueFundingEvent]) -> Tuple[Any, ...]:
    return (
        ev.venue,
        ev.symbol,
        ev.settlement_ts_ms,
        ev.position_qty,
        ev.mark_price,
        ev.funding_rate,
        ev.payment_usd,
        ev.interval_h,
    )


def _check_funding_event_invariants(
    ev: Union[InternalFundingEvent, VenueFundingEvent],
    *,
    source: str,
    usd_tol: Decimal,
    now_ms: Optional[int],
    max_clock_skew_ms: int,
) -> List[ReconciliationBreak]:
    """Verify clock alignment, causal timestamp hygiene, sign convention, and exact formula."""
    found: List[ReconciliationBreak] = []
    assert ev.interval_h is not None
    interval_h, anchor_h = _venue_funding_clock(ev.venue, ev.interval_h)

    if now_ms is not None and ev.settlement_ts_ms > now_ms + max_clock_skew_ms:
        found.append(
            ReconciliationBreak(
                code="CLOCK_SKEW_HALT",
                severity="HALT",
                category="clock",
                venue=ev.venue,
                symbol=ev.symbol,
                entity_id=ev.settlement_id,
                message=(
                    f"{source} funding settlement {ev.settlement_id} timestamp "
                    f"{ev.settlement_ts_ms} exceeds now_ms ({now_ms}) + clock skew ({max_clock_skew_ms}ms)"
                ),
            )
        )

    # 1. Venue clock alignment: exact UTC whole hour and `(utc_hour - anchor_h) % interval_h == 0`.
    on_hour = (ev.settlement_ts_ms % _HOUR_MS) == 0
    utc_hour = (ev.settlement_ts_ms // _HOUR_MS) % 24
    aligned = on_hour and (((utc_hour - anchor_h) % interval_h) == 0)
    if not aligned:
        found.append(
            ReconciliationBreak(
                code="UNEXPECTED_FUNDING_WINDOW",
                severity="HALT",
                category="funding",
                venue=ev.venue,
                symbol=ev.symbol,
                entity_id=ev.settlement_id,
                message=(
                    f"{source} funding settlement {ev.settlement_id} at {_ms_to_iso_utc(ev.settlement_ts_ms)} "
                    f"violates {ev.venue} {interval_h}h clock (anchor={anchor_h:02d}:00 UTC)"
                ),
                discrepancy_usd=abs(ev.payment_usd),
                details={
                    "source": source,
                    "settlement_ts_ms": ev.settlement_ts_ms,
                    "interval_h": interval_h,
                    "anchor_h": anchor_h,
                },
            )
        )

    # 2. Sign-convention check: positive rate = long pays (cashflow < 0), short receives (> 0).
    expected = ev.expected_payment_usd
    signed_notional = ev.signed_notional_usd
    if signed_notional != _ZERO and ev.funding_rate != _ZERO:
        sign_violated = (expected < _ZERO and ev.payment_usd > _ZERO) or (
            expected > _ZERO and ev.payment_usd < _ZERO
        )
        if sign_violated:
            found.append(
                ReconciliationBreak(
                    code="FUNDING_SIGN_CONVENTION_BREACH",
                    severity="HALT",
                    category="funding",
                    venue=ev.venue,
                    symbol=ev.symbol,
                    entity_id=ev.settlement_id,
                    message=(
                        f"{source} funding sign-convention breach on {ev.venue}:{ev.symbol} "
                        f"({ev.settlement_id}): pos_qty={_fmt_qty(ev.position_qty)}, "
                        f"rate={_fmt_rate(ev.funding_rate)}, expected={_fmt_usd(expected)} USD "
                        f"but booked={_fmt_usd(ev.payment_usd)} USD (positive rate MUST mean long pays)"
                    ),
                    discrepancy_usd=abs(_dec_sub(ev.payment_usd, expected)),
                    details={
                        "source": source,
                        "expected_payment_usd": _fmt_usd(expected),
                        "booked_payment_usd": _fmt_usd(ev.payment_usd),
                        "funding_rate": _fmt_rate(ev.funding_rate),
                    },
                )
            )

    # 3. Formula magnitude consistency: |payment_usd - (-(pos_qty * mark_price * rate))| <= usd_tol.
    formula_diff = _dec_sub(ev.payment_usd, expected)
    if abs(formula_diff) > usd_tol:
        found.append(
            ReconciliationBreak(
                code="FUNDING_FORMULA_MISMATCH",
                severity="HALT",
                category="funding",
                venue=ev.venue,
                symbol=ev.symbol,
                entity_id=ev.settlement_id,
                message=(
                    f"{source} funding payment deviates from exact notional*rate formula on "
                    f"{ev.venue}:{ev.symbol} ({ev.settlement_id}): "
                    f"booked={_fmt_usd(ev.payment_usd)} vs expected={_fmt_usd(expected)}"
                ),
                discrepancy_usd=abs(formula_diff),
                details={
                    "source": source,
                    "expected_payment_usd": _fmt_usd(expected),
                    "booked_payment_usd": _fmt_usd(ev.payment_usd),
                },
            )
        )

    return found


def reconcile_funding_statements(
    internal_funding: Sequence[Union[InternalFundingEvent, Mapping[str, Any]]],
    venue_funding: Sequence[Union[VenueFundingEvent, Mapping[str, Any]]],
    *,
    usd_tol: DecimalLike = DEFAULT_USD_TOL,
    qty_tol: DecimalLike = DEFAULT_QTY_TOL,
    window_start_ms: Optional[int] = None,
    window_end_ms: Optional[int] = None,
    now_ms: Optional[int] = None,
    max_clock_skew_ms: int = DEFAULT_MAX_CLOCK_SKEW_MS,
    halt_on_duplicate_id: bool = False,
    live: bool = False,
) -> Dict[str, Any]:
    """Reconcile internal funding accruals against external venue funding statements.

    Verifies:
      - Exact `Decimal` cashflow parity (`|internal - venue| <= usd_tol`)
      - Funding sign convention (`positive rate = long pays`, `negative = short pays`)
      - Duplicate settlement-ID rejection (idempotent dedup on identical replays;
        hard `RECON_BREAK_HALT` on conflicting payloads or when `halt_on_duplicate_id=True`)
      - Venue UTC funding clock alignment (1h / 4h / 8h) and interval coverage checks
      - Cross-venue clock-normalized annualized rates (`rate * (24 / interval_h) * 365`)
    """
    _refuse_live(live, "reconcile_funding_statements")
    assert_no_secrets(internal_funding, _path="$.internal_funding")
    assert_no_secrets(venue_funding, _path="$.venue_funding")
    if not isinstance(halt_on_duplicate_id, bool):
        raise ValueError("halt_on_duplicate_id must be bool")

    u_tol = _to_nonneg_decimal(usd_tol, "usd_tol")
    q_tol = _to_nonneg_decimal(qty_tol, "qty_tol")
    skew_limit = _require_int(max_clock_skew_ms, "max_clock_skew_ms")
    ref_now_ms: Optional[int] = _require_int(now_ms, "now_ms") if now_ms is not None else None
    w_start = _require_int(window_start_ms, "window_start_ms") if window_start_ms is not None else None
    w_end = _require_int(window_end_ms, "window_end_ms") if window_end_ms is not None else None
    if (w_start is None) != (w_end is None):
        raise ValueError("window_start_ms and window_end_ms must either both be provided or both be None")
    if w_start is not None and w_end is not None and w_start > w_end:
        raise ValueError(f"window_start_ms ({w_start}) cannot exceed window_end_ms ({w_end})")

    coerced_internal = [_coerce_internal_funding(x) for x in internal_funding]
    coerced_venue = [_coerce_venue_funding(x) for x in venue_funding]

    breaks: List[ReconciliationBreak] = []
    status = STATUS_CLEAN

    # 1. Duplicate settlement-ID rejection on external venue funding events.
    dedup_venue_by_id: Dict[Tuple[str, str], VenueFundingEvent] = {}
    dup_venue_ids_rejected: List[str] = []
    for vf in coerced_venue:
        k = (vf.venue, vf.settlement_id)
        if k in dedup_venue_by_id:
            existing = dedup_venue_by_id[k]
            dup_venue_ids_rejected.append(f"{vf.venue}:{vf.settlement_id}")
            if _funding_signature(existing) != _funding_signature(vf):
                breaks.append(
                    ReconciliationBreak(
                        code="CONFLICTING_DUPLICATE_FUNDING_ID",
                        severity="HALT",
                        category="funding",
                        venue=vf.venue,
                        symbol=vf.symbol,
                        entity_id=vf.settlement_id,
                        message=(
                            f"Conflicting duplicate venue funding settlement_id {vf.settlement_id} "
                            f"on {vf.venue}:{vf.symbol} (amounts/rates disagree)"
                        ),
                        discrepancy_usd=abs(_dec_sub(existing.payment_usd, vf.payment_usd)),
                    )
                )
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
            elif halt_on_duplicate_id:
                breaks.append(
                    ReconciliationBreak(
                        code="DUPLICATE_FUNDING_SETTLEMENT_ID",
                        severity="HALT",
                        category="funding",
                        venue=vf.venue,
                        symbol=vf.symbol,
                        entity_id=vf.settlement_id,
                        message=(
                            f"Duplicate venue funding settlement_id {vf.settlement_id} rejected "
                            f"on {vf.venue}:{vf.symbol} (strict duplicate halt enabled)"
                        ),
                        discrepancy_usd=abs(vf.payment_usd),
                    )
                )
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
            continue
        dedup_venue_by_id[k] = vf

    # 2. Duplicate settlement-ID rejection on internal funding events.
    dedup_internal_by_id: Dict[Tuple[str, str], InternalFundingEvent] = {}
    dup_internal_ids_rejected: List[str] = []
    for inf in coerced_internal:
        k = (inf.venue, inf.settlement_id)
        if k in dedup_internal_by_id:
            existing = dedup_internal_by_id[k]
            dup_internal_ids_rejected.append(f"{inf.venue}:{inf.settlement_id}")
            if _funding_signature(existing) != _funding_signature(inf):
                breaks.append(
                    ReconciliationBreak(
                        code="CONFLICTING_DUPLICATE_INTERNAL_FUNDING_ID",
                        severity="HALT",
                        category="funding",
                        venue=inf.venue,
                        symbol=inf.symbol,
                        entity_id=inf.settlement_id,
                        message=(
                            f"Conflicting duplicate internal funding settlement_id {inf.settlement_id} "
                            f"on {inf.venue}:{inf.symbol}"
                        ),
                        discrepancy_usd=abs(_dec_sub(existing.payment_usd, inf.payment_usd)),
                    )
                )
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
            elif halt_on_duplicate_id:
                breaks.append(
                    ReconciliationBreak(
                        code="DUPLICATE_INTERNAL_FUNDING_ID",
                        severity="HALT",
                        category="funding",
                        venue=inf.venue,
                        symbol=inf.symbol,
                        entity_id=inf.settlement_id,
                        message=f"Duplicate internal funding settlement_id {inf.settlement_id} rejected",
                        discrepancy_usd=abs(inf.payment_usd),
                    )
                )
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
            continue
        dedup_internal_by_id[k] = inf

    # 3. Validate individual event invariants (clock alignment, sign convention, formula).
    for k in sorted(dedup_venue_by_id):
        ev_breaks = _check_funding_event_invariants(
            dedup_venue_by_id[k],
            source="venue",
            usd_tol=u_tol,
            now_ms=ref_now_ms,
            max_clock_skew_ms=skew_limit,
        )
        for b in ev_breaks:
            breaks.append(b)
            if b.severity == "HALT":
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)

    for k in sorted(dedup_internal_by_id):
        ev_breaks = _check_funding_event_invariants(
            dedup_internal_by_id[k],
            source="internal",
            usd_tol=u_tol,
            now_ms=ref_now_ms,
            max_clock_skew_ms=skew_limit,
        )
        for b in ev_breaks:
            breaks.append(b)
            if b.severity == "HALT":
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)

    # 4. Detect sub-interval double-charging under distinct settlement IDs on same (venue, symbol).
    venue_by_vs: Dict[Tuple[str, str], List[VenueFundingEvent]] = {}
    for k in sorted(dedup_venue_by_id):
        vf = dedup_venue_by_id[k]
        venue_by_vs.setdefault((vf.venue, vf.symbol), []).append(vf)

    for (venue, sym), evs in sorted(venue_by_vs.items()):
        evs_sorted = sorted(evs, key=lambda e: (e.settlement_ts_ms, e.settlement_id))
        for i in range(1, len(evs_sorted)):
            prev_ev = evs_sorted[i - 1]
            curr_ev = evs_sorted[i]
            assert curr_ev.interval_h is not None
            min_gap_ms = curr_ev.interval_h * _HOUR_MS
            gap_ms = curr_ev.settlement_ts_ms - prev_ev.settlement_ts_ms
            if gap_ms < min_gap_ms:
                breaks.append(
                    ReconciliationBreak(
                        code="UNEXPECTED_FUNDING_WINDOW",
                        severity="HALT",
                        category="funding",
                        venue=venue,
                        symbol=sym,
                        entity_id=curr_ev.settlement_id,
                        message=(
                            f"Venue {venue}:{sym} emitted two distinct funding settlements "
                            f"({prev_ev.settlement_id}, {curr_ev.settlement_id}) only {gap_ms}ms apart "
                            f"(< expected {curr_ev.interval_h}h = {min_gap_ms}ms interval)"
                        ),
                        discrepancy_usd=abs(curr_ev.payment_usd),
                    )
                )
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)

    # 5. Match internal vs venue funding (Pass 1: (venue, settlement_id); Pass 2: (venue, symbol, ts_ms)).
    # Strictly verify (venue, symbol, settlement_ts_ms, interval_h) match BEFORE comparing quantity/cashflow.
    matched_int_keys: Set[Tuple[str, str]] = set()
    matched_ven_keys: Set[Tuple[str, str]] = set()
    matched_pairs: List[Tuple[str, InternalFundingEvent, VenueFundingEvent]] = []
    funding_identity_conflicts = 0
    total_internal_usd = _ZERO
    total_venue_usd = _ZERO
    abs_discrepancy_usd = _ZERO

    def _funding_identity_mismatches(
        inf: InternalFundingEvent,
        vf: VenueFundingEvent,
    ) -> Dict[str, Dict[str, Any]]:
        mismatches: Dict[str, Dict[str, Any]] = {}
        if inf.venue != vf.venue:
            mismatches["venue"] = {"internal": inf.venue, "venue": vf.venue}
        if inf.symbol != vf.symbol:
            mismatches["symbol"] = {"internal": inf.symbol, "venue": vf.symbol}
        if inf.settlement_ts_ms != vf.settlement_ts_ms:
            mismatches["settlement_ts_ms"] = {
                "internal": inf.settlement_ts_ms,
                "venue": vf.settlement_ts_ms,
                "internal_utc": _ms_to_iso_utc(inf.settlement_ts_ms),
                "venue_utc": _ms_to_iso_utc(vf.settlement_ts_ms),
            }
        if inf.interval_h != vf.interval_h:
            mismatches["interval_h"] = {"internal": inf.interval_h, "venue": vf.interval_h}
        return mismatches

    def _record_funding_identity_conflict(
        inf: InternalFundingEvent,
        vf: VenueFundingEvent,
        mismatches: Dict[str, Dict[str, Any]],
        match_by: str,
    ) -> None:
        nonlocal status, funding_identity_conflicts, total_internal_usd, total_venue_usd, abs_discrepancy_usd
        funding_identity_conflicts += 1
        total_internal_usd = _dec_add(total_internal_usd, inf.payment_usd)
        total_venue_usd = _dec_add(total_venue_usd, vf.payment_usd)
        conflict_disc = _dec_add(abs(inf.payment_usd), abs(vf.payment_usd))
        abs_discrepancy_usd = _dec_add(abs_discrepancy_usd, conflict_disc)
        breaks.append(
            ReconciliationBreak(
                code="FUNDING_IDENTITY_CONFLICT",
                severity="HALT",
                category="funding",
                venue=vf.venue,
                symbol=vf.symbol,
                entity_id=vf.settlement_id,
                message=(
                    f"Funding identity conflict on settlement_id {vf.settlement_id!r} (match_by={match_by}): "
                    f"mismatched field(s) {', '.join(sorted(mismatches))} "
                    f"(internal={inf.venue}:{inf.symbol}@{_ms_to_iso_utc(inf.settlement_ts_ms)}/{inf.interval_h}h vs "
                    f"venue={vf.venue}:{vf.symbol}@{_ms_to_iso_utc(vf.settlement_ts_ms)}/{vf.interval_h}h)"
                ),
                discrepancy_usd=conflict_disc,
                details={
                    "match_by": match_by,
                    "settlement_id": vf.settlement_id,
                    "internal_settlement_id": inf.settlement_id,
                    "mismatched_fields": sorted(mismatches),
                    "mismatches": mismatches,
                    "internal_payment_usd": _fmt_usd(inf.payment_usd),
                    "venue_payment_usd": _fmt_usd(vf.payment_usd),
                },
            )
        )
        status = _escalate_status(status, STATUS_RECON_BREAK_HALT)

    for k in sorted(set(dedup_internal_by_id) & set(dedup_venue_by_id)):
        inf = dedup_internal_by_id[k]
        vf = dedup_venue_by_id[k]
        matched_int_keys.add(k)
        matched_ven_keys.add(k)
        mismatches = _funding_identity_mismatches(inf, vf)
        if mismatches:
            _record_funding_identity_conflict(inf, vf, mismatches, "settlement_id")
            continue
        matched_pairs.append(("settlement_id", inf, vf))

    int_by_slot: Dict[Tuple[str, str, int], List[Tuple[str, str]]] = {}
    for k, inf in dedup_internal_by_id.items():
        if k not in matched_int_keys:
            int_by_slot.setdefault((inf.venue, inf.symbol, inf.settlement_ts_ms), []).append(k)

    ven_by_slot: Dict[Tuple[str, str, int], List[Tuple[str, str]]] = {}
    for k, vf in dedup_venue_by_id.items():
        if k not in matched_ven_keys:
            ven_by_slot.setdefault((vf.venue, vf.symbol, vf.settlement_ts_ms), []).append(k)

    for slot in sorted(set(int_by_slot) & set(ven_by_slot)):
        ik_list = sorted(int_by_slot[slot])
        vk_list = sorted(ven_by_slot[slot])
        if len(ik_list) == 1 and len(vk_list) == 1:
            ik, vk = ik_list[0], vk_list[0]
            inf = dedup_internal_by_id[ik]
            vf = dedup_venue_by_id[vk]
            matched_int_keys.add(ik)
            matched_ven_keys.add(vk)
            mismatches = _funding_identity_mismatches(inf, vf)
            if mismatches:
                _record_funding_identity_conflict(inf, vf, mismatches, "slot_ts")
                continue
            matched_pairs.append(("slot_ts", inf, vf))

    # Cross-venue settlement_id collision check among remaining unmatched events.
    unm_int_by_sid: Dict[str, List[Tuple[str, str]]] = {}
    for k, inf in dedup_internal_by_id.items():
        if k not in matched_int_keys:
            unm_int_by_sid.setdefault(inf.settlement_id, []).append(k)
    unm_ven_by_sid: Dict[str, List[Tuple[str, str]]] = {}
    for k, vf in dedup_venue_by_id.items():
        if k not in matched_ven_keys:
            unm_ven_by_sid.setdefault(vf.settlement_id, []).append(k)
    for sid in sorted(set(unm_int_by_sid) & set(unm_ven_by_sid)):
        ik_list = sorted(unm_int_by_sid[sid])
        vk_list = sorted(unm_ven_by_sid[sid])
        if len(ik_list) == 1 and len(vk_list) == 1:
            ik, vk = ik_list[0], vk_list[0]
            inf = dedup_internal_by_id[ik]
            vf = dedup_venue_by_id[vk]
            mismatches = _funding_identity_mismatches(inf, vf)
            if mismatches:
                matched_int_keys.add(ik)
                matched_ven_keys.add(vk)
                _record_funding_identity_conflict(inf, vf, mismatches, "cross_venue_settlement_id")

    reconciled_rows: List[Dict[str, Any]] = []

    for match_by, inf, vf in sorted(
        matched_pairs, key=lambda p: (p[2].venue, p[2].symbol, p[2].settlement_ts_ms, p[2].settlement_id)
    ):
        # Belt-and-suspenders guard: identity fields MUST match before comparing quantity/cashflow.
        mismatches = _funding_identity_mismatches(inf, vf)
        if mismatches:
            _record_funding_identity_conflict(inf, vf, mismatches, match_by)
            continue

        total_internal_usd = _dec_add(total_internal_usd, inf.payment_usd)
        total_venue_usd = _dec_add(total_venue_usd, vf.payment_usd)
        diff_usd = _dec_sub(inf.payment_usd, vf.payment_usd)
        qty_diff = _dec_sub(inf.position_qty, vf.position_qty)

        if abs(diff_usd) > u_tol:
            abs_discrepancy_usd = _dec_add(abs_discrepancy_usd, abs(diff_usd))
            breaks.append(
                ReconciliationBreak(
                    code="FUNDING_AMOUNT_MISMATCH",
                    severity="HALT",
                    category="funding",
                    venue=vf.venue,
                    symbol=vf.symbol,
                    entity_id=vf.settlement_id,
                    message=(
                        f"Funding amount mismatch on {vf.venue}:{vf.symbol} ({vf.settlement_id}): "
                        f"internal={_fmt_usd(inf.payment_usd)} vs venue={_fmt_usd(vf.payment_usd)}"
                    ),
                    discrepancy_usd=abs(diff_usd),
                )
            )
            status = _escalate_status(status, STATUS_RECON_BREAK_HALT)

        if abs(qty_diff) > q_tol:
            breaks.append(
                ReconciliationBreak(
                    code="FUNDING_POSITION_QTY_MISMATCH",
                    severity="HALT",
                    category="funding",
                    venue=vf.venue,
                    symbol=vf.symbol,
                    entity_id=vf.settlement_id,
                    message=(
                        f"Funding position quantity mismatch on {vf.venue}:{vf.symbol} ({vf.settlement_id}): "
                        f"internal={_fmt_qty(inf.position_qty)} vs venue={_fmt_qty(vf.position_qty)}"
                    ),
                    discrepancy_qty=abs(qty_diff),
                )
            )
            status = _escalate_status(status, STATUS_RECON_BREAK_HALT)

        reconciled_rows.append(
            {
                "match_by": match_by,
                "venue": vf.venue,
                "symbol": vf.symbol,
                "settlement_id": vf.settlement_id,
                "settlement_ts_ms": vf.settlement_ts_ms,
                "settlement_utc": _ms_to_iso_utc(vf.settlement_ts_ms),
                "interval_h": vf.interval_h,
                "position_qty": _fmt_qty(vf.position_qty),
                "funding_rate": _fmt_rate(vf.funding_rate),
                "annualized_rate": _fmt_rate(vf.annualized_rate),
                "internal_payment_usd": _fmt_usd(inf.payment_usd),
                "venue_payment_usd": _fmt_usd(vf.payment_usd),
                "diff_usd": _fmt_usd(diff_usd),
            }
        )

    # 6. Unmatched venue or internal funding events.
    missing_external_funding: List[Dict[str, Any]] = []
    for k in sorted(dedup_venue_by_id):
        if k in matched_ven_keys:
            continue
        vf = dedup_venue_by_id[k]
        total_venue_usd = _dec_add(total_venue_usd, vf.payment_usd)
        abs_discrepancy_usd = _dec_add(abs_discrepancy_usd, abs(vf.payment_usd))
        breaks.append(
            ReconciliationBreak(
                code="MISSING_EXTERNAL_FUNDING",
                severity="HALT",
                category="funding",
                venue=vf.venue,
                symbol=vf.symbol,
                entity_id=vf.settlement_id,
                message=(
                    f"External funding settlement {vf.settlement_id} on {vf.venue}:{vf.symbol} "
                    f"({_fmt_usd(vf.payment_usd)} USD) missing from internal ledger"
                ),
                discrepancy_usd=abs(vf.payment_usd),
            )
        )
        status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
        missing_external_funding.append(
            {
                "venue": vf.venue,
                "symbol": vf.symbol,
                "settlement_id": vf.settlement_id,
                "settlement_ts_ms": vf.settlement_ts_ms,
                "payment_usd": _fmt_usd(vf.payment_usd),
            }
        )

    ghost_internal_funding: List[Dict[str, Any]] = []
    for k in sorted(dedup_internal_by_id):
        if k in matched_int_keys:
            continue
        inf = dedup_internal_by_id[k]
        total_internal_usd = _dec_add(total_internal_usd, inf.payment_usd)
        abs_discrepancy_usd = _dec_add(abs_discrepancy_usd, abs(inf.payment_usd))
        breaks.append(
            ReconciliationBreak(
                code="GHOST_INTERNAL_FUNDING",
                severity="HALT",
                category="funding",
                venue=inf.venue,
                symbol=inf.symbol,
                entity_id=inf.settlement_id,
                message=(
                    f"Internal funding settlement {inf.settlement_id} on {inf.venue}:{inf.symbol} "
                    f"({_fmt_usd(inf.payment_usd)} USD) unconfirmed by exchange"
                ),
                discrepancy_usd=abs(inf.payment_usd),
            )
        )
        status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
        ghost_internal_funding.append(
            {
                "venue": inf.venue,
                "symbol": inf.symbol,
                "settlement_id": inf.settlement_id,
                "settlement_ts_ms": inf.settlement_ts_ms,
                "payment_usd": _fmt_usd(inf.payment_usd),
            }
        )

    # 7. Optional explicit coverage window check for every active (venue, symbol).
    coverage_report: Dict[str, Dict[str, Any]] = {}
    if w_start is not None and w_end is not None:
        all_vs_meta: Dict[Tuple[str, str], int] = {}
        for ev in list(dedup_internal_by_id.values()) + list(dedup_venue_by_id.values()):
            assert ev.interval_h is not None
            all_vs_meta[(ev.venue, ev.symbol)] = ev.interval_h

        for (venue, sym), interval_h in sorted(all_vs_meta.items()):
            _, anchor_h = _venue_funding_clock(venue, interval_h)
            first_hour_idx = (w_start + _HOUR_MS - 1) // _HOUR_MS
            last_hour_idx = w_end // _HOUR_MS
            expected_slots: List[int] = []
            for h_idx in range(first_hour_idx, last_hour_idx + 1):
                if ((h_idx % 24) - anchor_h) % interval_h == 0:
                    expected_slots.append(h_idx * _HOUR_MS)

            observed_slots = {
                vf.settlement_ts_ms
                for vf in venue_by_vs.get((venue, sym), ())
                if w_start <= vf.settlement_ts_ms <= w_end
            }
            missing_slots = [ts for ts in expected_slots if ts not in observed_slots]
            coverage_report[f"{venue}:{sym}"] = {
                "interval_h": interval_h,
                "expected_slots": len(expected_slots),
                "observed_slots": len(observed_slots),
                "missing_slot_timestamps_ms": missing_slots,
                "complete": len(missing_slots) == 0,
            }
            if missing_slots:
                breaks.append(
                    ReconciliationBreak(
                        code="MISSING_FUNDING_INTERVAL_COVERAGE",
                        severity="HALT",
                        category="funding",
                        venue=venue,
                        symbol=sym,
                        entity_id=f"{venue}:{sym}:coverage",
                        message=(
                            f"Funding interval coverage incomplete for {venue}:{sym}: "
                            f"missing {len(missing_slots)}/{len(expected_slots)} {interval_h}h slots"
                        ),
                        details={"missing_slot_timestamps_ms": missing_slots},
                    )
                )
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)

    net_discrepancy_usd = _dec_sub(total_internal_usd, total_venue_usd)
    breaks.sort(key=lambda b: b.sort_key())
    openings_allowed = status not in _HALT_STATUSES

    result: Dict[str, Any] = {
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "status": status,
        "openings_allowed": openings_allowed,
        "reductions_allowed": True,
        "sign_convention": "positive_rate_long_pays_negative_cashflow",
        "counts": {
            "internal_events_input": len(coerced_internal),
            "venue_events_input": len(coerced_venue),
            "venue_events_deduped": len(dedup_venue_by_id),
            "duplicate_venue_settlement_ids_rejected": len(dup_venue_ids_rejected),
            "duplicate_internal_settlement_ids_rejected": len(dup_internal_ids_rejected),
            "matched_settlements": len(reconciled_rows),
            "funding_identity_conflicts": funding_identity_conflicts,
            "missing_external_funding": len(missing_external_funding),
            "ghost_internal_funding": len(ghost_internal_funding),
            "breaks_total": len(breaks),
        },
        "totals": {
            "internal_funding_usd": _fmt_usd(total_internal_usd),
            "venue_funding_usd": _fmt_usd(total_venue_usd),
            "net_discrepancy_usd": _fmt_usd(net_discrepancy_usd),
            "abs_discrepancy_usd": _fmt_usd(abs_discrepancy_usd),
        },
        "duplicate_venue_settlement_ids_rejected": sorted(dup_venue_ids_rejected),
        "duplicate_internal_settlement_ids_rejected": sorted(dup_internal_ids_rejected),
        "interval_coverage": coverage_report,
        "reconciled_settlements": reconciled_rows,
        "missing_external_funding": missing_external_funding,
        "ghost_internal_funding": ghost_internal_funding,
        "breaks": [b.to_dict() for b in breaks],
    }
    assert_no_secrets(result)
    return _sanitize_json_strict(result)


# ---------------------------------------------------------------------------
# Engine 3: Transfers, Bridge SLA & Post-Outage Equity/Position Reconciliation
# ---------------------------------------------------------------------------

def _receipt_signature(r: VenueTransferReceipt) -> Tuple[Any, ...]:
    return (
        r.transfer_id,
        r.dest_venue,
        r.asset,
        r.inflow_amount,
        r.fee_amount,
        r.credited_ts_ms,
        r.source_venue,
        r.tx_hash,
    )


def _transfer_signature(t: InternalTransfer) -> Tuple[Any, ...]:
    return (
        t.transfer_id,
        t.source_venue,
        t.dest_venue,
        t.asset,
        t.outflow_amount,
        t.expected_fee_amount,
        t.initiated_ts_ms,
        t.tx_hash,
        t.rail,
    )


def reconcile_transfers_and_outage(
    internal_transfers: Sequence[Union[InternalTransfer, Mapping[str, Any]]],
    venue_receipts: Sequence[Union[VenueTransferReceipt, Mapping[str, Any]]],
    internal_balances: Union[
        Sequence[Union[VenueBalanceSnapshot, Mapping[str, Any]]],
        Mapping[str, Any],
    ],
    venue_balances: Union[
        Sequence[Union[VenueBalanceSnapshot, Mapping[str, Any]]],
        Mapping[str, Any],
    ],
    *,
    now_ms: int,
    max_transit_sla_ms: int = DEFAULT_MAX_TRANSIT_SLA_MS,
    equity_tol_usd: DecimalLike = DEFAULT_EQUITY_TOL_USD,
    qty_tol: DecimalLike = DEFAULT_QTY_TOL,
    usd_tol: DecimalLike = DEFAULT_USD_TOL,
    max_snapshot_age_ms: int = DEFAULT_MAX_SNAPSHOT_AGE_MS,
    max_clock_skew_ms: int = DEFAULT_MAX_CLOCK_SKEW_MS,
    expected_venues: Optional[Iterable[str]] = None,
    expected_accounts: Optional[Iterable[Any]] = None,
    _required_activity_venues: Optional[Iterable[str]] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Verify cross-venue transfer conservation, SLA deadlines & post-outage balance/position parity.

    Enforces:
      - Exact transfer conservation: ``|outflow_amount - (inflow_amount + fee_amount)| <= usd_tol``
      - Overdue stranded transfer halt: ``now_ms - initiated_ts_ms > max_transit_sla_ms`` ->
        ``TRANSFER_OVERDUE_HALT`` -> ``RECON_BREAK_HALT``
      - Post-outage venue equity tolerance (`$1.00`) and signed position tolerance (`1e-6`)
      - Hyperliquid `unifiedAccount` equity invariant (`spot_usdc` AND `perp_account_value` BOTH
        required; `equity == spot_usdc`, never double-counted, checked independently against any
        supplied component)
      - Declared `expected_venues` / `expected_accounts` roster coverage and non-empty snapshot
        evidence on BOTH internal and external sides (empty runs fail closed to
        ``INCOMPLETE_EVIDENCE_HALT`` with ``openings_allowed = False``)
      - Fail-closed snapshot freshness & clock-skew checks (`max_snapshot_age_ms`, `max_clock_skew_ms`)
      - Unblockable risk reductions (`reductions_allowed == True` ALWAYS!)
    """
    _refuse_live(live, "reconcile_transfers_and_outage")
    assert_no_secrets(internal_transfers, _path="$.internal_transfers")
    assert_no_secrets(venue_receipts, _path="$.venue_receipts")
    assert_no_secrets(internal_balances, _path="$.internal_balances")
    assert_no_secrets(venue_balances, _path="$.venue_balances")

    ref_now_ms = _require_int(now_ms, "now_ms")
    sla_ms = _require_positive_int(max_transit_sla_ms, "max_transit_sla_ms")
    snap_age_limit = _require_positive_int(max_snapshot_age_ms, "max_snapshot_age_ms")
    skew_limit = _require_int(max_clock_skew_ms, "max_clock_skew_ms")
    eq_tol = _to_nonneg_decimal(equity_tol_usd, "equity_tol_usd")
    q_tol = _to_nonneg_decimal(qty_tol, "qty_tol")
    u_tol = _to_nonneg_decimal(usd_tol, "usd_tol")

    declared_venues, declared_accounts, empty_declared_roster = _normalize_expected_roster(
        expected_venues,
        expected_accounts,
    )
    required_activity_venues: Set[str] = set()
    if _required_activity_venues is not None:
        assert_no_secrets(_required_activity_venues, _path="$._required_activity_venues")
        for idx, raw_v in enumerate(_required_activity_venues):
            required_activity_venues.add(_normalize_venue(raw_v, f"_required_activity_venues[{idx}]"))

    coerced_transfers = [_coerce_internal_transfer(x) for x in internal_transfers]
    coerced_receipts = [_coerce_venue_receipt(x) for x in venue_receipts]
    int_snaps = _coerce_balance_snapshots(internal_balances, "internal_balances")
    ven_snaps = _coerce_balance_snapshots(venue_balances, "venue_balances")

    breaks: List[ReconciliationBreak] = []
    status = STATUS_CLEAN

    # 1. Deduplicate internal transfers & external receipts by transfer_id.
    transfers_by_id: Dict[str, InternalTransfer] = {}
    for tr in coerced_transfers:
        if tr.transfer_id in transfers_by_id:
            if _transfer_signature(transfers_by_id[tr.transfer_id]) != _transfer_signature(tr):
                breaks.append(
                    ReconciliationBreak(
                        code="CONFLICTING_DUPLICATE_INTERNAL_TRANSFER",
                        severity="HALT",
                        category="transfers",
                        venue=tr.source_venue,
                        entity_id=tr.transfer_id,
                        message=f"Conflicting duplicate internal transfer_id {tr.transfer_id}",
                        discrepancy_usd=tr.outflow_amount,
                    )
                )
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
            continue
        transfers_by_id[tr.transfer_id] = tr

    receipts_by_id: Dict[str, VenueTransferReceipt] = {}
    dup_receipt_ids_deduped: List[str] = []
    for rc in coerced_receipts:
        if rc.transfer_id in receipts_by_id:
            if _receipt_signature(receipts_by_id[rc.transfer_id]) == _receipt_signature(rc):
                dup_receipt_ids_deduped.append(rc.transfer_id)
            else:
                breaks.append(
                    ReconciliationBreak(
                        code="CONFLICTING_DUPLICATE_TRANSFER_RECEIPT",
                        severity="HALT",
                        category="transfers",
                        venue=rc.dest_venue,
                        entity_id=rc.transfer_id,
                        message=f"Conflicting duplicate venue transfer receipt for {rc.transfer_id}",
                        discrepancy_usd=abs(_dec_sub(receipts_by_id[rc.transfer_id].inflow_amount, rc.inflow_amount)),
                    )
                )
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
            continue
        receipts_by_id[rc.transfer_id] = rc

    # 2. Reconcile transfers: conservation + transit SLA.
    transfer_rows: List[Dict[str, Any]] = []
    matched_receipt_ids: Set[str] = set()
    conservation_disc_usd = _ZERO
    overdue_transfer_usd = _ZERO
    in_transit_within_sla_usd = _ZERO
    total_settled_outflow_usd = _ZERO
    total_settled_inflow_usd = _ZERO
    total_settled_fee_usd = _ZERO
    settled_count = 0
    overdue_count = 0
    in_transit_count = 0

    for tid in sorted(transfers_by_id):
        tr = transfers_by_id[tid]
        if tr.initiated_ts_ms > ref_now_ms + skew_limit:
            breaks.append(
                ReconciliationBreak(
                    code="CLOCK_SKEW_HALT",
                    severity="HALT",
                    category="clock",
                    venue=tr.source_venue,
                    entity_id=tr.transfer_id,
                    message=(
                        f"Transfer {tr.transfer_id} initiated_ts_ms ({tr.initiated_ts_ms}) exceeds "
                        f"now_ms ({ref_now_ms}) + clock skew ({skew_limit}ms)"
                    ),
                )
            )
            status = _escalate_status(status, STATUS_RECON_BREAK_HALT)

        rc = receipts_by_id.get(tid)
        if rc is None and tr.tx_hash is not None:
            for cand_id, cand in receipts_by_id.items():
                if (
                    cand_id not in matched_receipt_ids
                    and cand.tx_hash == tr.tx_hash
                    and cand.dest_venue == tr.dest_venue
                    and cand.asset == tr.asset
                ):
                    rc = cand
                    break

        if rc is not None:
            matched_receipt_ids.add(rc.transfer_id)
            settled_count += 1
            total_settled_outflow_usd = _dec_add(total_settled_outflow_usd, tr.outflow_amount)
            total_settled_inflow_usd = _dec_add(total_settled_inflow_usd, rc.inflow_amount)
            total_settled_fee_usd = _dec_add(total_settled_fee_usd, rc.fee_amount)

            if rc.dest_venue != tr.dest_venue or rc.asset != tr.asset:
                breaks.append(
                    ReconciliationBreak(
                        code="TRANSFER_ASSET_OR_VENUE_MISMATCH",
                        severity="HALT",
                        category="transfers",
                        venue=rc.dest_venue,
                        entity_id=tr.transfer_id,
                        message=(
                            f"Transfer {tr.transfer_id} destination/asset mismatch: "
                            f"expected {tr.dest_venue}:{tr.asset}, receipt={rc.dest_venue}:{rc.asset}"
                        ),
                        discrepancy_usd=tr.outflow_amount,
                    )
                )
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)

            if rc.credited_ts_ms > ref_now_ms + skew_limit or rc.credited_ts_ms < tr.initiated_ts_ms - skew_limit:
                breaks.append(
                    ReconciliationBreak(
                        code="CLOCK_SKEW_HALT",
                        severity="HALT",
                        category="clock",
                        venue=rc.dest_venue,
                        entity_id=tr.transfer_id,
                        message=(
                            f"Transfer {tr.transfer_id} receipt timestamp ({rc.credited_ts_ms}) "
                            f"violates causal bounds [initiated={tr.initiated_ts_ms}, now={ref_now_ms}]"
                        ),
                    )
                )
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)

            # Exact transfer conservation: outflow == inflow + fee
            inflow_plus_fee = _dec_add(rc.inflow_amount, rc.fee_amount)
            cons_delta = _dec_sub(tr.outflow_amount, inflow_plus_fee)
            tr_state = "SETTLED_CLEAN"
            if abs(cons_delta) > u_tol:
                tr_state = "CONSERVATION_BREAK"
                conservation_disc_usd = _dec_add(conservation_disc_usd, abs(cons_delta))
                breaks.append(
                    ReconciliationBreak(
                        code="TRANSFER_CONSERVATION_BREAK",
                        severity="HALT",
                        category="transfers",
                        venue=rc.dest_venue,
                        entity_id=tr.transfer_id,
                        message=(
                            f"Transfer conservation break on {tr.transfer_id} "
                            f"({tr.source_venue}->{tr.dest_venue} {tr.asset}): "
                            f"outflow={_fmt_usd(tr.outflow_amount)} != "
                            f"inflow({_fmt_usd(rc.inflow_amount)}) + fee({_fmt_usd(rc.fee_amount)}) "
                            f"[delta={_fmt_usd(cons_delta)}]"
                        ),
                        discrepancy_usd=abs(cons_delta),
                    )
                )
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)

            transit_ms = max(0, rc.credited_ts_ms - tr.initiated_ts_ms)
            transfer_rows.append(
                {
                    "transfer_id": tr.transfer_id,
                    "source_venue": tr.source_venue,
                    "dest_venue": tr.dest_venue,
                    "asset": tr.asset,
                    "rail": tr.rail,
                    "state": tr_state,
                    "outflow_amount": _fmt_usd(tr.outflow_amount),
                    "inflow_amount": _fmt_usd(rc.inflow_amount),
                    "fee_amount": _fmt_usd(rc.fee_amount),
                    "conservation_delta": _fmt_usd(cons_delta),
                    "transit_ms": transit_ms,
                    "settled_after_sla": transit_ms > sla_ms,
                }
            )
        else:
            transit_age_ms = ref_now_ms - tr.initiated_ts_ms
            if transit_age_ms > sla_ms:
                overdue_count += 1
                overdue_transfer_usd = _dec_add(overdue_transfer_usd, tr.outflow_amount)
                breaks.append(
                    ReconciliationBreak(
                        code="TRANSFER_OVERDUE_HALT",
                        severity="HALT",
                        category="transfers",
                        venue=tr.dest_venue,
                        entity_id=tr.transfer_id,
                        message=(
                            f"Stranded/overdue transfer {tr.transfer_id} "
                            f"({tr.source_venue}->{tr.dest_venue} {_fmt_usd(tr.outflow_amount)} {tr.asset}): "
                            f"uncredited after {transit_age_ms}ms > SLA {sla_ms}ms"
                        ),
                        discrepancy_usd=tr.outflow_amount,
                        details={
                            "source_venue": tr.source_venue,
                            "dest_venue": tr.dest_venue,
                            "transit_age_ms": transit_age_ms,
                            "max_transit_sla_ms": sla_ms,
                        },
                    )
                )
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
                tr_state = "TRANSFER_OVERDUE_HALT"
            else:
                in_transit_count += 1
                in_transit_within_sla_usd = _dec_add(in_transit_within_sla_usd, tr.outflow_amount)
                tr_state = "IN_TRANSIT_WITHIN_SLA"

            transfer_rows.append(
                {
                    "transfer_id": tr.transfer_id,
                    "source_venue": tr.source_venue,
                    "dest_venue": tr.dest_venue,
                    "asset": tr.asset,
                    "rail": tr.rail,
                    "state": tr_state,
                    "outflow_amount": _fmt_usd(tr.outflow_amount),
                    "inflow_amount": None,
                    "fee_amount": None,
                    "conservation_delta": None,
                    "transit_ms": max(0, transit_age_ms),
                    "settled_after_sla": transit_age_ms > sla_ms,
                }
            )

    # Unmatched external receipts (unexplained credit).
    unmatched_receipts: List[Dict[str, Any]] = []
    for rid in sorted(receipts_by_id):
        if rid in matched_receipt_ids:
            continue
        rc = receipts_by_id[rid]
        conservation_disc_usd = _dec_add(conservation_disc_usd, rc.inflow_amount)
        breaks.append(
            ReconciliationBreak(
                code="UNMATCHED_VENUE_RECEIPT",
                severity="HALT",
                category="transfers",
                venue=rc.dest_venue,
                entity_id=rc.transfer_id,
                message=(
                    f"Unmatched external transfer receipt {rc.transfer_id} on {rc.dest_venue}: "
                    f"inflow={_fmt_usd(rc.inflow_amount)} {rc.asset} has no outbound record"
                ),
                discrepancy_usd=rc.inflow_amount,
            )
        )
        status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
        unmatched_receipts.append(
            {
                "transfer_id": rc.transfer_id,
                "dest_venue": rc.dest_venue,
                "asset": rc.asset,
                "inflow_amount": _fmt_usd(rc.inflow_amount),
                "credited_ts_ms": rc.credited_ts_ms,
            }
        )

    # 3. Validate snapshot clock hygiene, freshness & Hyperliquid unifiedAccount invariants.
    unhealthy_snap_keys: Set[Tuple[str, Optional[str]]] = set()

    def _audit_snapshot_health(snap: VenueBalanceSnapshot, side_label: str) -> None:
        nonlocal status
        snap_key = (snap.venue, snap.account_id)
        snap_label = _snap_label(snap.venue, snap.account_id)
        if snap.snapshot_ts_ms is None:
            breaks.append(
                ReconciliationBreak(
                    code="MISSING_SNAPSHOT_TIMESTAMP",
                    severity="HALT",
                    category="clock",
                    venue=snap.venue,
                    entity_id=f"{snap_label}:{side_label}",
                    message=f"{side_label} snapshot for {snap_label} is missing snapshot_ts_ms (fail-closed)",
                )
            )
            status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
            unhealthy_snap_keys.add(snap_key)
        else:
            if snap.snapshot_ts_ms > ref_now_ms + skew_limit:
                breaks.append(
                    ReconciliationBreak(
                        code="CLOCK_SKEW_HALT",
                        severity="HALT",
                        category="clock",
                        venue=snap.venue,
                        entity_id=f"{snap_label}:{side_label}",
                        message=(
                            f"{side_label} snapshot for {snap_label} has future timestamp "
                            f"{snap.snapshot_ts_ms} > now_ms ({ref_now_ms}) + skew ({skew_limit}ms)"
                        ),
                    )
                )
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
                unhealthy_snap_keys.add(snap_key)
            elif ref_now_ms - snap.snapshot_ts_ms > snap_age_limit:
                age_ms = ref_now_ms - snap.snapshot_ts_ms
                breaks.append(
                    ReconciliationBreak(
                        code="STALE_SNAPSHOT_HALT",
                        severity="HALT",
                        category="clock",
                        venue=snap.venue,
                        entity_id=f"{snap_label}:{side_label}",
                        message=(
                            f"{side_label} snapshot for {snap_label} is stale: "
                            f"age={age_ms}ms > max_snapshot_age_ms={snap_age_limit}ms"
                        ),
                        details={"age_ms": age_ms, "max_snapshot_age_ms": snap_age_limit},
                    )
                )
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
                unhealthy_snap_keys.add(snap_key)

        if snap.clock_skew_ms is not None and abs(snap.clock_skew_ms) > skew_limit:
            breaks.append(
                ReconciliationBreak(
                    code="CLOCK_SKEW_HALT",
                    severity="HALT",
                    category="clock",
                    venue=snap.venue,
                    entity_id=f"{snap_label}:{side_label}:clock_skew",
                    message=(
                        f"{side_label} snapshot for {snap_label} reports clock skew "
                        f"{snap.clock_skew_ms}ms exceeding +/-{skew_limit}ms limit"
                    ),
                    details={"clock_skew_ms": snap.clock_skew_ms, "max_clock_skew_ms": skew_limit},
                )
            )
            status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
            unhealthy_snap_keys.add(snap_key)

        # Hyperliquid unifiedAccount rule (docs/GROUND_TRUTH.md §1.1 / ledger_recon.py):
        # BOTH spot_usdc AND perp_account_value are REQUIRED in unifiedAccount mode.
        # Fail closed when either backing field is missing, AND independently check
        # reported equity against any supplied component so mismatches are never suppressed.
        if _is_unified_account_mode(snap.account_mode):
            missing_unified_fields: List[str] = []
            if snap.spot_usdc is None:
                missing_unified_fields.append("spot_usdc")
            if snap.perp_account_value is None:
                missing_unified_fields.append("perp_account_value")
            if missing_unified_fields:
                missing_disc = (
                    abs(_dec_sub(snap.equity_usd, snap.spot_usdc))
                    if snap.spot_usdc is not None
                    else abs(snap.equity_usd)
                )
                breaks.append(
                    ReconciliationBreak(
                        code="MISSING_UNIFIED_ACCOUNT_EVIDENCE",
                        severity="HALT",
                        category="outage",
                        venue=snap.venue,
                        entity_id=f"{snap_label}:{side_label}:unified_account_evidence",
                        message=(
                            f"{side_label} unifiedAccount snapshot on {snap_label} is missing required "
                            f"backing field(s): {', '.join(missing_unified_fields)} (fail-closed)"
                        ),
                        discrepancy_usd=missing_disc,
                        details={
                            "side": side_label,
                            "account_mode": snap.account_mode,
                            "missing_fields": missing_unified_fields,
                            "equity_usd": _fmt_usd(snap.equity_usd),
                            "spot_usdc": _fmt_usd(snap.spot_usdc) if snap.spot_usdc is not None else None,
                            "perp_account_value": (
                                _fmt_usd(snap.perp_account_value)
                                if snap.perp_account_value is not None
                                else None
                            ),
                        },
                    )
                )
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
                unhealthy_snap_keys.add(snap_key)

            equity_not_spot = (
                snap.spot_usdc is not None
                and abs(_dec_sub(snap.equity_usd, snap.spot_usdc)) > eq_tol
            )
            spot_below_perp = (
                snap.spot_usdc is not None
                and snap.perp_account_value is not None
                and _dec_add(snap.spot_usdc, eq_tol) < snap.perp_account_value
            )
            equity_below_perp = (
                snap.spot_usdc is None
                and snap.perp_account_value is not None
                and _dec_add(snap.equity_usd, eq_tol) < snap.perp_account_value
            )
            if equity_not_spot or spot_below_perp or equity_below_perp:
                if snap.spot_usdc is not None:
                    inv_disc = abs(_dec_sub(snap.equity_usd, snap.spot_usdc))
                    if spot_below_perp and snap.perp_account_value is not None:
                        perp_excess = _dec_sub(snap.perp_account_value, snap.spot_usdc)
                        if perp_excess > inv_disc:
                            inv_disc = perp_excess
                elif snap.perp_account_value is not None:
                    inv_disc = abs(_dec_sub(snap.perp_account_value, snap.equity_usd))
                else:
                    inv_disc = _ZERO
                breaks.append(
                    ReconciliationBreak(
                        code="UNIFIED_ACCOUNT_EQUITY_INVARIANT_BREACH",
                        severity="HALT",
                        category="outage",
                        venue=snap.venue,
                        entity_id=f"{snap_label}:{side_label}:unified_account",
                        message=(
                            f"{side_label} unifiedAccount equity invariant breach on {snap_label}: "
                            f"equity={_fmt_usd(snap.equity_usd)}, "
                            f"spot_usdc={_fmt_usd(snap.spot_usdc) if snap.spot_usdc is not None else 'MISSING'}, "
                            f"perp_account_value="
                            f"{_fmt_usd(snap.perp_account_value) if snap.perp_account_value is not None else 'MISSING'}"
                        ),
                        discrepancy_usd=inv_disc,
                        details={
                            "side": side_label,
                            "equity_not_spot": equity_not_spot,
                            "spot_below_perp": spot_below_perp,
                            "equity_below_perp": equity_below_perp,
                            "equity_usd": _fmt_usd(snap.equity_usd),
                            "spot_usdc": _fmt_usd(snap.spot_usdc) if snap.spot_usdc is not None else None,
                            "perp_account_value": (
                                _fmt_usd(snap.perp_account_value)
                                if snap.perp_account_value is not None
                                else None
                            ),
                        },
                    )
                )
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
                unhealthy_snap_keys.add(snap_key)

    for k in sorted(int_snaps, key=lambda x: (x[0], x[1] or "")):
        _audit_snapshot_health(int_snaps[k], "internal")
    for k in sorted(ven_snaps, key=lambda x: (x[0], x[1] or "")):
        _audit_snapshot_health(ven_snaps[k], "venue")

    # 3b. Verify non-empty snapshot evidence & declared/active expected venue/account roster coverage.
    active_venues_set: Set[str] = set(required_activity_venues)
    for tr in transfers_by_id.values():
        active_venues_set.add(tr.source_venue)
        active_venues_set.add(tr.dest_venue)
    for rc in receipts_by_id.values():
        active_venues_set.add(rc.dest_venue)
        if rc.source_venue is not None:
            active_venues_set.add(rc.source_venue)

    missing_expected_internal: Set[str] = set()
    missing_expected_venue: Set[str] = set()
    missing_active_venues: Set[str] = set()
    missing_both_rows: List[Dict[str, Any]] = []

    if empty_declared_roster:
        breaks.append(
            ReconciliationBreak(
                code="EMPTY_EXPECTED_ROSTER",
                severity="HALT",
                category="outage",
                venue="ALL",
                entity_id="expected_roster",
                message="Declared expected_venues / expected_accounts roster is empty (fail-closed)",
            )
        )
        status = _escalate_status(status, STATUS_INCOMPLETE_EVIDENCE_HALT)

    if len(int_snaps) == 0 and len(ven_snaps) == 0:
        breaks.append(
            ReconciliationBreak(
                code="EMPTY_SETTLEMENT_EVIDENCE",
                severity="HALT",
                category="outage",
                venue="ALL",
                entity_id="balance_snapshots",
                message=(
                    "Zero internal and external venue balance snapshots supplied; "
                    "cannot certify reconciliation CLEAN without snapshot evidence (fail-closed)"
                ),
            )
        )
        status = _escalate_status(status, STATUS_INCOMPLETE_EVIDENCE_HALT)

    for exp_v in declared_venues:
        int_has = any(k[0] == exp_v for k in int_snaps)
        ven_has = any(k[0] == exp_v for k in ven_snaps)
        if not int_has:
            missing_expected_internal.add(exp_v)
        if not ven_has:
            missing_expected_venue.add(exp_v)
        if not int_has or not ven_has:
            missing_sides = ([] if int_has else ["internal"]) + ([] if ven_has else ["venue"])
            breaks.append(
                ReconciliationBreak(
                    code="MISSING_EXPECTED_VENUE_SNAPSHOT",
                    severity="HALT",
                    category="outage",
                    venue=exp_v,
                    entity_id=f"{exp_v}:expected_snapshot",
                    message=(
                        f"Expected venue {exp_v!r} missing balance snapshot on side(s): "
                        f"{', '.join(missing_sides)} (fail-closed)"
                    ),
                    details={"expected_venue": exp_v, "missing_sides": missing_sides},
                )
            )
            status = _escalate_status(status, STATUS_INCOMPLETE_EVIDENCE_HALT)
            if not int_has and not ven_has:
                missing_both_rows.append(
                    {
                        "venue": exp_v,
                        "account_id": None,
                        "status": STATUS_INCOMPLETE_EVIDENCE_HALT,
                        "internal_equity_usd": None,
                        "venue_equity_usd": None,
                        "equity_diff_usd": None,
                        "missing_sides": ["internal", "venue"],
                        "positions": [],
                    }
                )

    for exp_v, exp_a in declared_accounts:
        int_has = (exp_v, exp_a) in int_snaps
        ven_has = (exp_v, exp_a) in ven_snaps
        label = _snap_label(exp_v, exp_a)
        if not int_has:
            missing_expected_internal.add(label)
        if not ven_has:
            missing_expected_venue.add(label)
        if not int_has or not ven_has:
            missing_sides = ([] if int_has else ["internal"]) + ([] if ven_has else ["venue"])
            breaks.append(
                ReconciliationBreak(
                    code="MISSING_EXPECTED_ACCOUNT_SNAPSHOT",
                    severity="HALT",
                    category="outage",
                    venue=exp_v,
                    entity_id=f"{label}:expected_snapshot",
                    message=(
                        f"Expected account {label!r} missing balance snapshot on side(s): "
                        f"{', '.join(missing_sides)} (fail-closed)"
                    ),
                    details={
                        "expected_venue": exp_v,
                        "expected_account_id": exp_a,
                        "missing_sides": missing_sides,
                    },
                )
            )
            status = _escalate_status(status, STATUS_INCOMPLETE_EVIDENCE_HALT)
            if not int_has and not ven_has:
                missing_both_rows.append(
                    {
                        "venue": exp_v,
                        "account_id": exp_a,
                        "status": STATUS_INCOMPLETE_EVIDENCE_HALT,
                        "internal_equity_usd": None,
                        "venue_equity_usd": None,
                        "equity_diff_usd": None,
                        "missing_sides": ["internal", "venue"],
                        "positions": [],
                    }
                )

    declared_venue_set = set(declared_venues)
    for act_v in sorted(active_venues_set):
        if act_v in declared_venue_set:
            continue
        int_has = any(k[0] == act_v for k in int_snaps)
        ven_has = any(k[0] == act_v for k in ven_snaps)
        if not int_has or not ven_has:
            missing_active_venues.add(act_v)
            missing_sides = ([] if int_has else ["internal"]) + ([] if ven_has else ["venue"])
            breaks.append(
                ReconciliationBreak(
                    code="MISSING_ACTIVE_VENUE_SNAPSHOT",
                    severity="HALT",
                    category="outage",
                    venue=act_v,
                    entity_id=f"{act_v}:active_snapshot",
                    message=(
                        f"Active venue {act_v!r} referenced in settlement activity is missing "
                        f"balance snapshot on side(s): {', '.join(missing_sides)} (fail-closed)"
                    ),
                    details={"active_venue": act_v, "missing_sides": missing_sides},
                )
            )
            status = _escalate_status(status, STATUS_INCOMPLETE_EVIDENCE_HALT)
            if not int_has and not ven_has:
                missing_both_rows.append(
                    {
                        "venue": act_v,
                        "account_id": None,
                        "status": STATUS_INCOMPLETE_EVIDENCE_HALT,
                        "internal_equity_usd": None,
                        "venue_equity_usd": None,
                        "equity_diff_usd": None,
                        "missing_sides": ["internal", "venue"],
                        "positions": [],
                    }
                )

    # 4. Venue-by-venue post-outage equity & position snapshot reconciliation.
    all_snap_keys = sorted(set(int_snaps) | set(ven_snaps), key=lambda x: (x[0], x[1] or ""))
    venue_recons: List[Dict[str, Any]] = []
    total_internal_equity_usd = _ZERO
    total_venue_equity_usd = _ZERO
    abs_equity_disc_usd = _ZERO
    pos_qty_abs_disc = _ZERO
    position_break_count = 0
    equity_break_count = 0
    venues_matched_both_sides = 0

    for snap_key in all_snap_keys:
        venue, acct_id = snap_key
        snap_label = _snap_label(venue, acct_id)
        i_snap = int_snaps.get(snap_key)
        v_snap = ven_snaps.get(snap_key)

        if i_snap is not None and v_snap is None:
            total_internal_equity_usd = _dec_add(total_internal_equity_usd, i_snap.equity_usd)
            abs_equity_disc_usd = _dec_add(abs_equity_disc_usd, abs(i_snap.equity_usd))
            equity_break_count += 1
            breaks.append(
                ReconciliationBreak(
                    code="MISSING_VENUE_SNAPSHOT",
                    severity="HALT",
                    category="outage",
                    venue=venue,
                    entity_id=f"{snap_label}:snapshot",
                    message=f"Post-outage venue snapshot missing for {snap_label} (internal equity={_fmt_usd(i_snap.equity_usd)})",
                    discrepancy_usd=abs(i_snap.equity_usd),
                )
            )
            status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
            venue_recons.append(
                {
                    "venue": venue,
                    "account_id": acct_id,
                    "status": STATUS_RECON_BREAK_HALT,
                    "internal_equity_usd": _fmt_usd(i_snap.equity_usd),
                    "venue_equity_usd": None,
                    "equity_diff_usd": _fmt_usd(i_snap.equity_usd),
                    "positions": [],
                }
            )
            continue

        if i_snap is None and v_snap is not None:
            total_venue_equity_usd = _dec_add(total_venue_equity_usd, v_snap.equity_usd)
            abs_equity_disc_usd = _dec_add(abs_equity_disc_usd, abs(v_snap.equity_usd))
            equity_break_count += 1
            breaks.append(
                ReconciliationBreak(
                    code="UNKNOWN_VENUE_SNAPSHOT",
                    severity="HALT",
                    category="outage",
                    venue=venue,
                    entity_id=f"{snap_label}:snapshot",
                    message=f"Untracked venue snapshot reported for {snap_label} (venue equity={_fmt_usd(v_snap.equity_usd)})",
                    discrepancy_usd=abs(v_snap.equity_usd),
                )
            )
            status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
            venue_recons.append(
                {
                    "venue": venue,
                    "account_id": acct_id,
                    "status": STATUS_RECON_BREAK_HALT,
                    "internal_equity_usd": None,
                    "venue_equity_usd": _fmt_usd(v_snap.equity_usd),
                    "equity_diff_usd": _fmt_usd(_dec_sub(_ZERO, v_snap.equity_usd)),
                    "positions": [],
                }
            )
            continue

        assert i_snap is not None and v_snap is not None
        venues_matched_both_sides += 1
        total_internal_equity_usd = _dec_add(total_internal_equity_usd, i_snap.equity_usd)
        total_venue_equity_usd = _dec_add(total_venue_equity_usd, v_snap.equity_usd)
        eq_diff = _dec_sub(i_snap.equity_usd, v_snap.equity_usd)
        venue_status = STATUS_RECON_BREAK_HALT if snap_key in unhealthy_snap_keys else STATUS_CLEAN

        if (
            _is_unified_account_mode(i_snap.account_mode) != _is_unified_account_mode(v_snap.account_mode)
            or i_snap.account_mode != v_snap.account_mode
        ):
            venue_status = STATUS_RECON_BREAK_HALT
            breaks.append(
                ReconciliationBreak(
                    code="ACCOUNT_MODE_MISMATCH",
                    severity="HALT",
                    category="outage",
                    venue=venue,
                    entity_id=f"{snap_label}:account_mode",
                    message=(
                        f"Account mode mismatch on {snap_label}: "
                        f"internal={i_snap.account_mode!r} vs venue={v_snap.account_mode!r}"
                    ),
                    details={
                        "internal_account_mode": i_snap.account_mode,
                        "venue_account_mode": v_snap.account_mode,
                    },
                )
            )
            status = _escalate_status(status, STATUS_RECON_BREAK_HALT)

        if abs(eq_diff) > eq_tol:
            abs_equity_disc_usd = _dec_add(abs_equity_disc_usd, abs(eq_diff))
            equity_break_count += 1
            venue_status = STATUS_RECON_BREAK_HALT
            breaks.append(
                ReconciliationBreak(
                    code="OUTAGE_EQUITY_DIVERGENCE",
                    severity="HALT",
                    category="outage",
                    venue=venue,
                    entity_id=f"{snap_label}:equity",
                    message=(
                        f"Post-outage equity divergence on {snap_label}: "
                        f"internal={_fmt_usd(i_snap.equity_usd)} vs venue={_fmt_usd(v_snap.equity_usd)} "
                        f"(diff={_fmt_usd(eq_diff)}, tol={_fmt_usd(eq_tol)})"
                    ),
                    discrepancy_usd=abs(eq_diff),
                )
            )
            status = _escalate_status(status, STATUS_RECON_BREAK_HALT)

        pos_rows: List[Dict[str, Any]] = []
        all_syms = sorted(set(i_snap.positions) | set(v_snap.positions))
        for sym in all_syms:
            iq = i_snap.positions.get(sym, _ZERO)
            vq = v_snap.positions.get(sym, _ZERO)
            q_diff = _dec_sub(iq, vq)
            pos_ok = abs(q_diff) <= q_tol
            if not pos_ok:
                pos_qty_abs_disc = _dec_add(pos_qty_abs_disc, abs(q_diff))
                position_break_count += 1
                venue_status = STATUS_RECON_BREAK_HALT
                breaks.append(
                    ReconciliationBreak(
                        code="OUTAGE_POSITION_DIVERGENCE",
                        severity="HALT",
                        category="outage",
                        venue=venue,
                        symbol=sym,
                        entity_id=f"{snap_label}:{sym}:position",
                        message=(
                            f"Post-outage position divergence on {snap_label}:{sym}: "
                            f"internal={_fmt_qty(iq)} vs venue={_fmt_qty(vq)} "
                            f"(diff={_fmt_qty(q_diff)}, tol={_fmt_qty(q_tol)})"
                        ),
                        discrepancy_qty=abs(q_diff),
                    )
                )
                status = _escalate_status(status, STATUS_RECON_BREAK_HALT)
            pos_rows.append(
                {
                    "symbol": sym,
                    "internal_qty": _fmt_qty(iq),
                    "venue_qty": _fmt_qty(vq),
                    "qty_diff": _fmt_qty(q_diff),
                    "within_tolerance": pos_ok,
                }
            )

        venue_recons.append(
            {
                "venue": venue,
                "account_id": acct_id,
                "status": venue_status,
                "account_mode": v_snap.account_mode,
                "internal_equity_usd": _fmt_usd(i_snap.equity_usd),
                "venue_equity_usd": _fmt_usd(v_snap.equity_usd),
                "equity_diff_usd": _fmt_usd(eq_diff),
                "internal_snapshot_age_ms": (
                    ref_now_ms - i_snap.snapshot_ts_ms if i_snap.snapshot_ts_ms is not None else None
                ),
                "venue_snapshot_age_ms": (
                    ref_now_ms - v_snap.snapshot_ts_ms if v_snap.snapshot_ts_ms is not None else None
                ),
                "positions": pos_rows,
            }
        )

    missing_both_rows.sort(key=lambda r: (str(r["venue"]), str(r.get("account_id") or "")))
    venue_recons.extend(missing_both_rows)

    evidence_complete = (
        not empty_declared_roster
        and len(int_snaps) > 0
        and len(ven_snaps) > 0
        and venues_matched_both_sides > 0
        and not missing_expected_internal
        and not missing_expected_venue
        and not missing_active_venues
    )

    net_equity_diff_usd = _dec_sub(total_internal_equity_usd, total_venue_equity_usd)
    breaks.sort(key=lambda b: b.sort_key())
    openings_allowed = status not in _HALT_STATUSES

    result: Dict[str, Any] = {
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "status": status,
        "openings_allowed": openings_allowed,
        "reductions_allowed": True,
        "now_ms": ref_now_ms,
        "now_utc": _ms_to_iso_utc(ref_now_ms),
        "evidence_coverage": {
            "complete": evidence_complete,
            "snapshot_evidence_present": len(int_snaps) > 0 and len(ven_snaps) > 0,
            "declared_expected_venues": list(declared_venues),
            "declared_expected_accounts": [_snap_label(v, a) for v, a in declared_accounts],
            "internal_snapshot_venues": sorted({k[0] for k in int_snaps}),
            "venue_snapshot_venues": sorted({k[0] for k in ven_snaps}),
            "missing_expected_internal": sorted(missing_expected_internal),
            "missing_expected_venue": sorted(missing_expected_venue),
            "missing_active_venues": sorted(missing_active_venues),
        },
        "thresholds": {
            "max_transit_sla_ms": sla_ms,
            "equity_tol_usd": _fmt_usd(eq_tol),
            "qty_tol": _fmt_qty(q_tol),
            "usd_tol": _fmt_usd(u_tol),
            "max_snapshot_age_ms": snap_age_limit,
            "max_clock_skew_ms": skew_limit,
        },
        "counts": {
            "internal_transfers": len(transfers_by_id),
            "venue_receipts_deduped": len(receipts_by_id),
            "duplicate_receipts_deduped": len(dup_receipt_ids_deduped),
            "settled_transfers": settled_count,
            "in_transit_within_sla": in_transit_count,
            "overdue_transfers": overdue_count,
            "unmatched_receipts": len(unmatched_receipts),
            "venues_reconciled": len(all_snap_keys),
            "venues_matched_both_sides": venues_matched_both_sides,
            "missing_expected_venues": len(missing_expected_internal | missing_expected_venue),
            "equity_breaks": equity_break_count,
            "position_breaks": position_break_count,
            "breaks_total": len(breaks),
        },
        "totals": {
            "settled_outflow_usd": _fmt_usd(total_settled_outflow_usd),
            "settled_inflow_usd": _fmt_usd(total_settled_inflow_usd),
            "settled_fee_usd": _fmt_usd(total_settled_fee_usd),
            "transfer_conservation_discrepancy_usd": _fmt_usd(conservation_disc_usd),
            "overdue_transfer_usd": _fmt_usd(overdue_transfer_usd),
            "in_transit_within_sla_usd": _fmt_usd(in_transit_within_sla_usd),
            "total_internal_equity_usd": _fmt_usd(total_internal_equity_usd),
            "total_venue_equity_usd": _fmt_usd(total_venue_equity_usd),
            "net_equity_discrepancy_usd": _fmt_usd(net_equity_diff_usd),
            "abs_equity_discrepancy_usd": _fmt_usd(abs_equity_disc_usd),
            "position_qty_abs_discrepancy": _fmt_qty(pos_qty_abs_disc),
        },
        "duplicate_receipt_ids_deduped": sorted(dup_receipt_ids_deduped),
        "transfers": transfer_rows,
        "unmatched_receipts": unmatched_receipts,
        "venues": venue_recons,
        "breaks": [b.to_dict() for b in breaks],
    }
    assert_no_secrets(result)
    return _sanitize_json_strict(result)


# ---------------------------------------------------------------------------
# Master Reconciliation Orchestrator & Hash-Chained Attestation Certificate
# ---------------------------------------------------------------------------

def _seal_certificate_body(body: Mapping[str, Any], prev_cert_hash: str) -> Tuple[str, str]:
    payload_json = _canonical_json(body)
    payload_sha256 = _sha256_hex(f"{CERT_PROTOCOL_VERSION}|PAYLOAD|{payload_json}")
    cert_sha256 = _sha256_hex(f"{CERT_PROTOCOL_VERSION}|{prev_cert_hash}|{payload_sha256}")
    return payload_sha256, cert_sha256


def run_full_settlement_reconciliation(
    internal_fills: Sequence[Union[InternalFill, Mapping[str, Any]]],
    venue_fills: Sequence[Union[VenueFill, Mapping[str, Any]]],
    internal_funding: Sequence[Union[InternalFundingEvent, Mapping[str, Any]]],
    venue_funding: Sequence[Union[VenueFundingEvent, Mapping[str, Any]]],
    internal_transfers: Sequence[Union[InternalTransfer, Mapping[str, Any]]],
    venue_receipts: Sequence[Union[VenueTransferReceipt, Mapping[str, Any]]],
    internal_balances: Union[
        Sequence[Union[VenueBalanceSnapshot, Mapping[str, Any]]],
        Mapping[str, Any],
    ],
    venue_balances: Union[
        Sequence[Union[VenueBalanceSnapshot, Mapping[str, Any]]],
        Mapping[str, Any],
    ],
    *,
    now_ms: int,
    fee_drift_warn_bp: DecimalLike = DEFAULT_FEE_DRIFT_WARN_BP,
    fee_drift_halt_bp: DecimalLike = DEFAULT_FEE_DRIFT_HALT_BP,
    max_transit_sla_ms: int = DEFAULT_MAX_TRANSIT_SLA_MS,
    equity_tol_usd: DecimalLike = DEFAULT_EQUITY_TOL_USD,
    qty_tol: DecimalLike = DEFAULT_QTY_TOL,
    usd_tol: DecimalLike = DEFAULT_USD_TOL,
    notional_tol_usd: DecimalLike = DEFAULT_NOTIONAL_TOL_USD,
    price_tol_rel: DecimalLike = DEFAULT_PRICE_TOL_REL,
    max_snapshot_age_ms: int = DEFAULT_MAX_SNAPSHOT_AGE_MS,
    max_clock_skew_ms: int = DEFAULT_MAX_CLOCK_SKEW_MS,
    funding_window_start_ms: Optional[int] = None,
    funding_window_end_ms: Optional[int] = None,
    halt_on_duplicate_funding_id: bool = False,
    expected_venues: Optional[Iterable[str]] = None,
    expected_accounts: Optional[Iterable[Any]] = None,
    prev_cert_hash: str = GENESIS_HASH,
    run_id: Optional[str] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Run full end-to-end external settlement reconciliation & emit SHA-256 hash-chained certificate.

    Returns a strictly RFC-8259 JSON-safe attestation certificate containing:
      - ``status`` in ``{"CLEAN", "WARN_FEE_DRIFT", "INCOMPLETE_EVIDENCE_HALT", "RECON_BREAK_HALT"}``
      - ``openings_allowed`` (``False`` on any halt status)
      - ``reductions_allowed`` (UNCONDITIONALLY ``True``)
      - ``evidence_coverage`` proving non-empty snapshot coverage and expected roster parity
      - Exact ``Decimal`` cent/qty/bp discrepancy breakdown
      - Hash-chained ``prev_cert_hash``, ``cert_payload_sha256``, ``certificate_sha256``
    """
    _refuse_live(live, "run_full_settlement_reconciliation")
    ref_now_ms = _require_int(now_ms, "now_ms")
    prev_hash = _validate_hex64(prev_cert_hash, "prev_cert_hash")
    if run_id is not None:
        run_id_clean = _require_non_empty_str(run_id, "run_id")
        assert_no_secrets({"run_id": run_id_clean})
    else:
        run_id_clean = f"recon-{ref_now_ms}"

    fills_report = reconcile_fills_and_fees(
        internal_fills,
        venue_fills,
        fee_drift_warn_bp=fee_drift_warn_bp,
        fee_drift_halt_bp=fee_drift_halt_bp,
        qty_tol=qty_tol,
        usd_tol=usd_tol,
        notional_tol_usd=notional_tol_usd,
        price_tol_rel=price_tol_rel,
        now_ms=ref_now_ms,
        max_clock_skew_ms=max_clock_skew_ms,
        live=live,
    )
    funding_report = reconcile_funding_statements(
        internal_funding,
        venue_funding,
        usd_tol=usd_tol,
        qty_tol=qty_tol,
        window_start_ms=funding_window_start_ms,
        window_end_ms=funding_window_end_ms,
        now_ms=ref_now_ms,
        max_clock_skew_ms=max_clock_skew_ms,
        halt_on_duplicate_id=halt_on_duplicate_funding_id,
        live=live,
    )

    activity_venues: Set[str] = set()
    for v_name in fills_report["per_venue"]:
        activity_venues.add(str(v_name))
    for row in fills_report["breaks"]:
        if row.get("venue") and str(row["venue"]).upper() != "ALL":
            activity_venues.add(str(row["venue"]))
    for row in funding_report["reconciled_settlements"]:
        if row.get("venue"):
            activity_venues.add(str(row["venue"]))
    for row in funding_report["missing_external_funding"]:
        if row.get("venue"):
            activity_venues.add(str(row["venue"]))
    for row in funding_report["ghost_internal_funding"]:
        if row.get("venue"):
            activity_venues.add(str(row["venue"]))
    for row in funding_report["breaks"]:
        if row.get("venue") and str(row["venue"]).upper() != "ALL":
            activity_venues.add(str(row["venue"]))

    outage_report = reconcile_transfers_and_outage(
        internal_transfers,
        venue_receipts,
        internal_balances,
        venue_balances,
        now_ms=ref_now_ms,
        max_transit_sla_ms=max_transit_sla_ms,
        equity_tol_usd=equity_tol_usd,
        qty_tol=qty_tol,
        usd_tol=usd_tol,
        max_snapshot_age_ms=max_snapshot_age_ms,
        max_clock_skew_ms=max_clock_skew_ms,
        expected_venues=expected_venues,
        expected_accounts=expected_accounts,
        _required_activity_venues=sorted(activity_venues),
        live=live,
    )

    overall_status = STATUS_CLEAN
    overall_status = _escalate_status(overall_status, fills_report["status"])
    overall_status = _escalate_status(overall_status, funding_report["status"])
    overall_status = _escalate_status(overall_status, outage_report["status"])

    openings_allowed = overall_status not in _HALT_STATUSES
    reductions_allowed = True  # Hard institutional invariant: risk reductions are NEVER blocked.

    all_breaks: List[Dict[str, Any]] = (
        list(fills_report["breaks"])
        + list(funding_report["breaks"])
        + list(outage_report["breaks"])
    )
    sev_rank = {"HALT": 0, "WARN": 1, "INFO": 2}
    all_breaks.sort(
        key=lambda b: (
            sev_rank.get(b["severity"], 3),
            b["category"],
            b["venue"],
            b.get("symbol") or "",
            b["code"],
            b["entity_id"],
        )
    )
    break_codes = sorted({b["code"] for b in all_breaks})

    fill_notional_disc = Decimal(fills_report["totals"]["fill_notional_discrepancy_usd"])
    abs_fee_drift = Decimal(fills_report["totals"]["abs_fee_drift_usd"])
    abs_funding_disc = Decimal(funding_report["totals"]["abs_discrepancy_usd"])
    transfer_cons_disc = Decimal(outage_report["totals"]["transfer_conservation_discrepancy_usd"])
    overdue_tr_usd = Decimal(outage_report["totals"]["overdue_transfer_usd"])
    abs_equity_disc = Decimal(outage_report["totals"]["abs_equity_discrepancy_usd"])
    fill_qty_disc = Decimal(fills_report["totals"]["fill_qty_abs_discrepancy"])
    pos_qty_disc = Decimal(outage_report["totals"]["position_qty_abs_discrepancy"])

    total_abs_usd_disc = _ZERO
    for part in (
        fill_notional_disc,
        abs_fee_drift,
        abs_funding_disc,
        transfer_cons_disc,
        overdue_tr_usd,
        abs_equity_disc,
    ):
        total_abs_usd_disc = _dec_add(total_abs_usd_disc, part)

    discrepancy_breakdown: Dict[str, Any] = {
        "fill_notional_discrepancy_usd": _fmt_usd(fill_notional_disc),
        "fill_qty_abs_discrepancy": _fmt_qty(fill_qty_disc),
        "fee_drift_usd": fills_report["totals"]["fee_drift_usd"],
        "abs_fee_drift_usd": _fmt_usd(abs_fee_drift),
        "weighted_fee_drift_bp": fills_report["totals"]["weighted_fee_drift_bp"],
        "max_abs_fill_fee_drift_bp": fills_report["totals"]["max_abs_fill_fee_drift_bp"],
        "funding_net_discrepancy_usd": funding_report["totals"]["net_discrepancy_usd"],
        "abs_funding_discrepancy_usd": _fmt_usd(abs_funding_disc),
        "transfer_conservation_discrepancy_usd": _fmt_usd(transfer_cons_disc),
        "overdue_transfer_usd": _fmt_usd(overdue_tr_usd),
        "in_transit_within_sla_usd": outage_report["totals"]["in_transit_within_sla_usd"],
        "net_equity_discrepancy_usd": outage_report["totals"]["net_equity_discrepancy_usd"],
        "abs_equity_discrepancy_usd": _fmt_usd(abs_equity_disc),
        "position_qty_abs_discrepancy": _fmt_qty(pos_qty_disc),
        "total_abs_usd_discrepancy": _fmt_usd(total_abs_usd_disc),
    }

    cert_body: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "protocol_version": CERT_PROTOCOL_VERSION,
        "run_id": run_id_clean,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "now_ms": ref_now_ms,
        "now_utc": _ms_to_iso_utc(ref_now_ms),
        "status": overall_status,
        "openings_allowed": openings_allowed,
        "reductions_allowed": reductions_allowed,
        "evidence_coverage": outage_report["evidence_coverage"],
        "break_codes": break_codes,
        "break_counts": {
            "total": len(all_breaks),
            "halt": sum(1 for b in all_breaks if b["severity"] == "HALT"),
            "warn": sum(1 for b in all_breaks if b["severity"] == "WARN"),
            "info": sum(1 for b in all_breaks if b["severity"] == "INFO"),
        },
        "discrepancy_breakdown": discrepancy_breakdown,
        "subsystems": {
            "fills_and_fees": fills_report,
            "funding": funding_report,
            "transfers_and_outage": outage_report,
        },
        "breaks": all_breaks,
        "safety_invariants": {
            "execution_mode": EXECUTION_MODE,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "reductions_never_blocked": True,
            "decimal_round_half_up": True,
            "zero_network_io": True,
            "zero_ambient_clock": True,
            "strict_rfc8259_json": True,
        },
    }

    clean_body = _sanitize_json_strict(cert_body)
    payload_sha256, cert_sha256 = _seal_certificate_body(clean_body, prev_hash)

    certificate: Dict[str, Any] = dict(clean_body)
    certificate["prev_cert_hash"] = prev_hash
    certificate["cert_payload_sha256"] = payload_sha256
    certificate["certificate_sha256"] = cert_sha256

    assert_no_secrets(certificate)
    # Final strict RFC-8259 round-trip validation (guarantees zero NaN/Inf).
    json.dumps(certificate, allow_nan=False)
    return certificate


def verify_reconciliation_certificate(
    certificate: Mapping[str, Any],
    *,
    expected_prev_hash: Optional[str] = None,
) -> Tuple[bool, str]:
    """Independently verify tamper-evidence, hash chain link, and safety invariants of a certificate."""
    if not isinstance(certificate, Mapping):
        return False, "certificate must be a mapping"
    try:
        assert_no_secrets(certificate)
    except ValueError as exc:
        return False, f"secret_guard_failed: {exc}"

    prev_hash = certificate.get("prev_cert_hash")
    payload_sha = certificate.get("cert_payload_sha256")
    cert_sha = certificate.get("certificate_sha256")
    for field_name, val in (
        ("prev_cert_hash", prev_hash),
        ("cert_payload_sha256", payload_sha),
        ("certificate_sha256", cert_sha),
    ):
        if not isinstance(val, str) or not _HEX64_RE.match(val):
            return False, f"invalid_{field_name}"

    if expected_prev_hash is not None:
        if not isinstance(expected_prev_hash, str) or not _HEX64_RE.match(expected_prev_hash):
            return False, "invalid_expected_prev_hash"
        if not hmac.compare_digest(prev_hash, expected_prev_hash):
            return False, "prev_cert_hash_mismatch"

    if certificate.get("execution_mode") != EXECUTION_MODE:
        return False, "invalid_execution_mode"
    if certificate.get("live_order_capable") is not False:
        return False, "live_order_capable_must_be_false"
    if certificate.get("reductions_allowed") is not True:
        return False, "reductions_allowed_must_be_true"
    status = certificate.get("status")
    if status not in _STATUS_RANK:
        return False, "invalid_status"
    expected_openings = status not in _HALT_STATUSES
    if certificate.get("openings_allowed") is not expected_openings:
        return False, "openings_allowed_status_mismatch"

    if status not in _HALT_STATUSES:
        break_counts = certificate.get("break_counts")
        if not isinstance(break_counts, Mapping) or break_counts.get("halt", 0) != 0:
            return False, "halt_breaks_present_on_non_halt_status"
        ev_cov = certificate.get("evidence_coverage")
        if not isinstance(ev_cov, Mapping) or ev_cov.get("complete") is not True or ev_cov.get("snapshot_evidence_present") is not True:
            return False, "incomplete_evidence_cannot_certify_clean"
        subsystems = certificate.get("subsystems")
        outage_sub = subsystems.get("transfers_and_outage") if isinstance(subsystems, Mapping) else None
        outage_counts = outage_sub.get("counts") if isinstance(outage_sub, Mapping) else None
        if not isinstance(outage_counts, Mapping):
            return False, "missing_outage_counts"
        matched_both = outage_counts.get("venues_matched_both_sides", outage_counts.get("venues_reconciled", 0))
        if not isinstance(matched_both, int) or isinstance(matched_both, bool) or matched_both <= 0:
            return False, "empty_snapshot_evidence_cannot_certify_clean"

    body = {
        k: v
        for k, v in certificate.items()
        if k not in ("prev_cert_hash", "cert_payload_sha256", "certificate_sha256")
    }
    try:
        recomputed_payload_sha, recomputed_cert_sha = _seal_certificate_body(body, prev_hash)
    except (TypeError, ValueError) as exc:
        return False, f"canonical_serialization_failed: {exc}"

    if not hmac.compare_digest(payload_sha, recomputed_payload_sha):
        return False, "cert_payload_sha256_mismatch"
    if not hmac.compare_digest(cert_sha, recomputed_cert_sha):
        return False, "certificate_sha256_mismatch"
    return True, "OK"


def verify_reconciliation_chain(
    certificates: Sequence[Mapping[str, Any]],
    *,
    genesis_hash: str = GENESIS_HASH,
) -> Tuple[bool, str]:
    """Verify an ordered hash chain of Reconciliation Attestation Certificates."""
    if not certificates:
        return False, "empty_certificate_chain"
    expected_prev = _validate_hex64(genesis_hash, "genesis_hash")
    for idx, cert in enumerate(certificates):
        ok, reason = verify_reconciliation_certificate(cert, expected_prev_hash=expected_prev)
        if not ok:
            return False, f"chain_index_{idx}:{reason}"
        expected_prev = str(cert["certificate_sha256"])
    return True, "OK"


# ---------------------------------------------------------------------------
# Deterministic Institutional Replay & Summary Builder
# ---------------------------------------------------------------------------

def build_settlement_reconciler_summary(*, live: bool = False) -> Dict[str, Any]:
    """Build deterministic offline institutional replay summary proving 100% break detection.

    Replays a two-certificate SHA-256 hash chain over a $2.5M multi-venue book
    (Hyperliquid + Binance USD-M + OKX):
      1. Clean 3-venue baseline (`CLEAN`, $0.00 discrepancy, `openings_allowed=True`).
      2. Realistic multi-venue outage + missing external fill + ghost internal fill
         + fee-tier drift (4.50bp vs 1.50bp) + duplicate funding settlement ID dedup
         + funding amount mismatch + overdue stranded bridge transfer (`>30m` SLA)
         + post-outage equity & position divergence (`RECON_BREAK_HALT`,
         `openings_allowed=False`, `reductions_allowed=True`, 100% break detection).
    """
    _refuse_live(live, "build_settlement_reconciler_summary")

    # Deterministic UTC anchor: 2026-11-22T08:00:00.000Z (exact 1h & 8h funding boundary).
    t_funding_ms = 1_795_334_400_000
    t_clean_now_ms = t_funding_ms + 60_000        # 08:01:00 UTC
    t_outage_now_ms = t_funding_ms + 3_660_000    # 09:01:00 UTC

    # --- Scenario 1: Clean 3-Venue Baseline ($2.5M Multi-Venue Book) ---
    clean_int_fills = [
        InternalFill(
            venue="hyperliquid",
            symbol="BTC",
            side="buy",
            qty=Decimal("2.50000000"),
            price=Decimal("90000.00"),
            ts_ms=t_funding_ms - 1_200_000,
            cloid="0x11112222333344445555666677778888",
            trade_id="hl-tr-1001",
            modeled_fee_bp=Decimal("1.50"),
            liquidity="maker",
        ),
        InternalFill(
            venue="binance",
            symbol="ETH",
            side="sell",
            qty=Decimal("50.00000000"),
            price=Decimal("3200.00"),
            ts_ms=t_funding_ms - 900_000,
            cloid="apex-bn-20261122-001",
            trade_id="bn-tr-2001",
            modeled_fee_bp=Decimal("2.00"),
            liquidity="maker",
        ),
        InternalFill(
            venue="okx",
            symbol="SOL",
            side="buy",
            qty=Decimal("400.00000000"),
            price=Decimal("200.00"),
            ts_ms=t_funding_ms - 600_000,
            cloid="apexokx20261122001",
            trade_id="okx-tr-3001",
            modeled_fee_bp=Decimal("2.00"),
            liquidity="maker",
        ),
    ]
    clean_ven_fills = [
        VenueFill(
            venue="hyperliquid",
            symbol="BTC",
            side="buy",
            qty=Decimal("2.50000000"),
            price=Decimal("90000.00"),
            ts_ms=t_funding_ms - 1_200_000,
            cloid="0x11112222333344445555666677778888",
            trade_id="hl-tr-1001",
            realized_fee_usd=Decimal("33.75"),   # 225,000 * 1.50 bp
            liquidity="maker",
        ),
        VenueFill(
            venue="binance",
            symbol="ETH",
            side="sell",
            qty=Decimal("50.00000000"),
            price=Decimal("3200.00"),
            ts_ms=t_funding_ms - 900_000,
            cloid="apex-bn-20261122-001",
            trade_id="bn-tr-2001",
            realized_fee_usd=Decimal("32.00"),   # 160,000 * 2.00 bp
            liquidity="maker",
        ),
        VenueFill(
            venue="okx",
            symbol="SOL",
            side="buy",
            qty=Decimal("400.00000000"),
            price=Decimal("200.00"),
            ts_ms=t_funding_ms - 600_000,
            cloid="apexokx20261122001",
            trade_id="okx-tr-3001",
            realized_fee_usd=Decimal("16.00"),   # 80,000 * 2.00 bp
            liquidity="maker",
        ),
    ]
    clean_int_funding = [
        InternalFundingEvent(
            venue="hyperliquid",
            symbol="BTC",
            settlement_id="hl-fnd-btc-0800",
            settlement_ts_ms=t_funding_ms,
            position_qty=Decimal("2.50000000"),
            mark_price=Decimal("90000.00"),
            funding_rate=Decimal("0.00002000"),
            payment_usd=Decimal("-4.50"),        # Long pays positive rate
            interval_h=1,
        ),
        InternalFundingEvent(
            venue="binance",
            symbol="ETH",
            settlement_id="bn-fnd-eth-0800",
            settlement_ts_ms=t_funding_ms,
            position_qty=Decimal("-50.00000000"),
            mark_price=Decimal("3200.00"),
            funding_rate=Decimal("0.00010000"),
            payment_usd=Decimal("16.00"),        # Short receives positive rate
            interval_h=8,
        ),
    ]
    clean_ven_funding = [
        VenueFundingEvent(
            venue="hyperliquid",
            symbol="BTC",
            settlement_id="hl-fnd-btc-0800",
            settlement_ts_ms=t_funding_ms,
            position_qty=Decimal("2.50000000"),
            mark_price=Decimal("90000.00"),
            funding_rate=Decimal("0.00002000"),
            payment_usd=Decimal("-4.50"),
            interval_h=1,
        ),
        VenueFundingEvent(
            venue="binance",
            symbol="ETH",
            settlement_id="bn-fnd-eth-0800",
            settlement_ts_ms=t_funding_ms,
            position_qty=Decimal("-50.00000000"),
            mark_price=Decimal("3200.00"),
            funding_rate=Decimal("0.00010000"),
            payment_usd=Decimal("16.00"),
            interval_h=8,
        ),
    ]
    clean_int_transfers = [
        InternalTransfer(
            transfer_id="tr-arb-20261122-001",
            source_venue="hyperliquid",
            dest_venue="binance",
            asset="USDC",
            outflow_amount=Decimal("100000.00"),
            expected_fee_amount=Decimal("1.50"),
            initiated_ts_ms=t_clean_now_ms - 600_000,
            tx_hash="arb-tx-20261122-001",
            rail="arbitrum_cctp",
        )
    ]
    clean_ven_receipts = [
        VenueTransferReceipt(
            transfer_id="tr-arb-20261122-001",
            source_venue="hyperliquid",
            dest_venue="binance",
            asset="USDC",
            inflow_amount=Decimal("99998.50"),
            fee_amount=Decimal("1.50"),
            credited_ts_ms=t_clean_now_ms - 180_000,
            tx_hash="arb-tx-20261122-001",
        )
    ]
    clean_int_balances = [
        VenueBalanceSnapshot(
            venue="hyperliquid",
            equity_usd=Decimal("1000000.00"),
            positions={"BTC": Decimal("2.50000000")},
            snapshot_ts_ms=t_clean_now_ms - 15_000,
            account_mode="unifiedAccount",
            spot_usdc=Decimal("1000000.00"),
            perp_account_value=Decimal("250000.00"),
            clock_skew_ms=120,
        ),
        VenueBalanceSnapshot(
            venue="binance",
            equity_usd=Decimal("900000.00"),
            positions={"ETH": Decimal("-50.00000000")},
            snapshot_ts_ms=t_clean_now_ms - 12_000,
            clock_skew_ms=-85,
        ),
        VenueBalanceSnapshot(
            venue="okx",
            equity_usd=Decimal("600000.00"),
            positions={"SOL": Decimal("400.00000000")},
            snapshot_ts_ms=t_clean_now_ms - 18_000,
            clock_skew_ms=95,
        ),
    ]
    clean_ven_balances = [
        VenueBalanceSnapshot(
            venue="hyperliquid",
            equity_usd=Decimal("1000000.00"),
            positions={"BTC": Decimal("2.50000000")},
            snapshot_ts_ms=t_clean_now_ms - 15_000,
            account_mode="unifiedAccount",
            spot_usdc=Decimal("1000000.00"),
            perp_account_value=Decimal("250000.00"),
            clock_skew_ms=120,
        ),
        VenueBalanceSnapshot(
            venue="binance",
            equity_usd=Decimal("900000.00"),
            positions={"ETH": Decimal("-50.00000000")},
            snapshot_ts_ms=t_clean_now_ms - 12_000,
            clock_skew_ms=-85,
        ),
        VenueBalanceSnapshot(
            venue="okx",
            equity_usd=Decimal("600000.00"),
            positions={"SOL": Decimal("400.00000000")},
            snapshot_ts_ms=t_clean_now_ms - 18_000,
            clock_skew_ms=95,
        ),
    ]

    cert_clean = run_full_settlement_reconciliation(
        clean_int_fills,
        clean_ven_fills,
        clean_int_funding,
        clean_ven_funding,
        clean_int_transfers,
        clean_ven_receipts,
        clean_int_balances,
        clean_ven_balances,
        now_ms=t_clean_now_ms,
        expected_venues=("hyperliquid", "binance", "okx"),
        prev_cert_hash=GENESIS_HASH,
        run_id="wave16a-clean-3venue-baseline",
        live=live,
    )

    # --- Scenario 2: Realistic Multi-Venue Outage + All 5 Break Classes (Chained onto Cert 1) ---
    t_funding_0900_ms = t_funding_ms + 3_600_000
    incident_int_fills = [
        # Matched fill on Binance, but exchange billed 4.50bp instead of modeled 1.50bp (+3.00bp halt!)
        InternalFill(
            venue="binance",
            symbol="BTC",
            side="buy",
            qty=Decimal("2.00000000"),
            price=Decimal("91000.00"),
            ts_ms=t_outage_now_ms - 1_500_000,
            cloid="apex-bn-20261122-002",
            trade_id="bn-tr-2002",
            modeled_fee_bp=Decimal("1.50"),
            liquidity="maker",
        ),
        # Ghost internal fill on OKX (booked internally, never confirmed by exchange)
        InternalFill(
            venue="okx",
            symbol="ETH",
            side="buy",
            qty=Decimal("15.00000000"),
            price=Decimal("3220.00"),
            ts_ms=t_outage_now_ms - 1_100_000,
            cloid="apexokx20261122002",
            trade_id="okx-tr-ghost-3002",
            modeled_fee_bp=Decimal("2.00"),
            liquidity="maker",
        ),
    ]
    incident_ven_fills = [
        # Fee-tier drift: 4.50bp billed on $182,000 = $81.90 vs modeled 1.50bp = $27.30
        VenueFill(
            venue="binance",
            symbol="BTC",
            side="buy",
            qty=Decimal("2.00000000"),
            price=Decimal("91000.00"),
            ts_ms=t_outage_now_ms - 1_500_000,
            cloid="apex-bn-20261122-002",
            trade_id="bn-tr-2002",
            realized_fee_usd=Decimal("81.90"),
            liquidity="taker",
        ),
        # Missing external fill on Hyperliquid (filled during WS disconnect -> unknown +0.25 BTC)
        VenueFill(
            venue="hyperliquid",
            symbol="BTC",
            side="buy",
            qty=Decimal("0.25000000"),
            price=Decimal("91000.00"),
            ts_ms=t_outage_now_ms - 900_000,
            cloid="0xaaaa1111bbbb2222cccc3333dddd4444",
            trade_id="hl-tr-disconnect-1002",
            realized_fee_usd=Decimal("10.24"),
            liquidity="taker",
        ),
    ]
    incident_int_funding = [
        InternalFundingEvent(
            venue="hyperliquid",
            symbol="BTC",
            settlement_id="hl-fnd-btc-0900",
            settlement_ts_ms=t_funding_0900_ms,
            position_qty=Decimal("2.50000000"),
            mark_price=Decimal("91000.00"),
            funding_rate=Decimal("0.00002000"),
            payment_usd=Decimal("-4.55"),
            interval_h=1,
        ),
    ]
    incident_ven_funding = [
        # Duplicate replay of the same Hyperliquid settlement ID (idempotently deduped)
        # PLUS venue actually charged on 2.75 BTC (because of the unknown missing fill!)
        VenueFundingEvent(
            venue="hyperliquid",
            symbol="BTC",
            settlement_id="hl-fnd-btc-0900",
            settlement_ts_ms=t_funding_0900_ms,
            position_qty=Decimal("2.75000000"),
            mark_price=Decimal("91000.00"),
            funding_rate=Decimal("0.00002000"),
            payment_usd=Decimal("-5.01"),
            interval_h=1,
        ),
        VenueFundingEvent(
            venue="hyperliquid",
            symbol="BTC",
            settlement_id="hl-fnd-btc-0900",
            settlement_ts_ms=t_funding_0900_ms,
            position_qty=Decimal("2.75000000"),
            mark_price=Decimal("91000.00"),
            funding_rate=Decimal("0.00002000"),
            payment_usd=Decimal("-5.01"),
            interval_h=1,
        ),
    ]
    incident_int_transfers = [
        # Overdue stranded bridge transfer: initiated 45 min ago (> 30 min SLA), uncredited!
        InternalTransfer(
            transfer_id="tr-arb-20261122-stranded",
            source_venue="hyperliquid",
            dest_venue="binance",
            asset="USDC",
            outflow_amount=Decimal("150000.00"),
            expected_fee_amount=Decimal("2.00"),
            initiated_ts_ms=t_outage_now_ms - 2_700_000,   # 45 min > 30 min SLA
            tx_hash="arb-tx-20261122-stranded",
            rail="arbitrum_cctp",
        )
    ]
    incident_ven_receipts: List[VenueTransferReceipt] = []
    incident_int_balances = [
        VenueBalanceSnapshot(
            venue="hyperliquid",
            equity_usd=Decimal("850000.00"),
            positions={"BTC": Decimal("2.50000000")},
            snapshot_ts_ms=t_outage_now_ms - 10_000,
            account_mode="unifiedAccount",
            spot_usdc=Decimal("850000.00"),
            perp_account_value=Decimal("250000.00"),
        ),
        VenueBalanceSnapshot(
            venue="binance",
            equity_usd=Decimal("900000.00"),
            positions={"ETH": Decimal("-50.00000000"), "BTC": Decimal("2.00000000")},
            snapshot_ts_ms=t_outage_now_ms - 10_000,
        ),
        VenueBalanceSnapshot(
            venue="okx",
            equity_usd=Decimal("600000.00"),
            positions={"SOL": Decimal("400.00000000"), "ETH": Decimal("15.00000000")},
            snapshot_ts_ms=t_outage_now_ms - 10_000,
        ),
    ]
    incident_ven_balances = [
        # Post-outage divergence on Hyperliquid: unknown +0.25 BTC position & -$148.50 equity break
        VenueBalanceSnapshot(
            venue="hyperliquid",
            equity_usd=Decimal("849851.50"),
            positions={"BTC": Decimal("2.75000000")},
            snapshot_ts_ms=t_outage_now_ms - 10_000,
            account_mode="unifiedAccount",
            spot_usdc=Decimal("849851.50"),
            perp_account_value=Decimal("272750.00"),
        ),
        VenueBalanceSnapshot(
            venue="binance",
            equity_usd=Decimal("899945.40"),    # -$54.60 adverse fee-tier drift
            positions={"ETH": Decimal("-50.00000000"), "BTC": Decimal("2.00000000")},
            snapshot_ts_ms=t_outage_now_ms - 10_000,
        ),
        # Post-outage divergence on OKX: ghost ETH fill never existed on exchange
        VenueBalanceSnapshot(
            venue="okx",
            equity_usd=Decimal("600000.00"),
            positions={"SOL": Decimal("400.00000000"), "ETH": Decimal("0.00000000")},
            snapshot_ts_ms=t_outage_now_ms - 10_000,
        ),
    ]

    cert_incident = run_full_settlement_reconciliation(
        incident_int_fills,
        incident_ven_fills,
        incident_int_funding,
        incident_ven_funding,
        incident_int_transfers,
        incident_ven_receipts,
        incident_int_balances,
        incident_ven_balances,
        now_ms=t_outage_now_ms,
        expected_venues=("hyperliquid", "binance", "okx"),
        prev_cert_hash=cert_clean["certificate_sha256"],
        run_id="wave16a-multi-venue-outage-replay",
        live=live,
    )

    expected_injected_breaks = (
        "MISSING_EXTERNAL_FILL",
        "GHOST_INTERNAL_FILL",
        "FEE_DRIFT_HALT",
        "FUNDING_AMOUNT_MISMATCH",
        "TRANSFER_OVERDUE_HALT",
        "OUTAGE_EQUITY_DIVERGENCE",
        "OUTAGE_POSITION_DIVERGENCE",
    )
    detected_codes = set(cert_incident["break_codes"])
    detected_injected = [code for code in expected_injected_breaks if code in detected_codes]
    duplicate_funding_deduped = (
        cert_incident["subsystems"]["funding"]["counts"]["duplicate_venue_settlement_ids_rejected"] == 1
    )
    detection_rate = _dec_div(Decimal(len(detected_injected)), Decimal(len(expected_injected_breaks)))
    chain_ok, chain_reason = verify_reconciliation_chain([cert_clean, cert_incident])

    summary: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "protocol_version": CERT_PROTOCOL_VERSION,
        "provenance_tier": PREVIEW_MODE_TAG,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "is_live_data": False,
        "live_claims": False,
        "engine_id": "wave16a_external_settlement_reconciler",
        "closes_blind_spot": "gpt-6.2-sol_systemic_blind_spot_4",
        "chain_verified": chain_ok,
        "chain_verification_reason": chain_reason,
        "replay_audit": {
            "expected_break_classes": list(expected_injected_breaks),
            "detected_break_classes": detected_injected,
            "detection_rate": f"{quantize_bp(detection_rate):f}",
            "detection_rate_pct": _fmt_usd(_dec_mul(detection_rate, Decimal("100"))),
            "duplicate_funding_settlement_deduped": duplicate_funding_deduped,
            "clean_baseline_status": cert_clean["status"],
            "clean_baseline_discrepancy_usd": cert_clean["discrepancy_breakdown"]["total_abs_usd_discrepancy"],
            "incident_replay_status": cert_incident["status"],
            "incident_openings_allowed": cert_incident["openings_allowed"],
            "incident_reductions_allowed": cert_incident["reductions_allowed"],
        },
        "scenarios": {
            "clean_3venue_baseline": cert_clean,
            "multi_venue_outage_and_breaks_replay": cert_incident,
        },
        "certificate_chain_hashes": [
            cert_clean["certificate_sha256"],
            cert_incident["certificate_sha256"],
        ],
    }

    clean_summary = _sanitize_json_strict(summary)
    assert_no_secrets(clean_summary)
    json.dumps(clean_summary, allow_nan=False)
    return clean_summary
