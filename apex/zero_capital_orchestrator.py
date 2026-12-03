"""Offline zero-capital / minimal-capital multi-venue execution orchestrator telemetry.

Pure Lane A research and telemetry engine (paper / shadow only): nothing here signs,
routes, or broadcasts real transactions, holds secrets, or opens network sockets.
Designed for zero-collateral / minimal-capital execution venues (HyperEVM flash-loan
arbitrage, WOOFi PMM arbitrage, Morpho / HyperLend liquidations, OEV priority bidding,
and optional Solana Jito micro-arb) where the only capital at risk is the hot gas
wallet (e.g. 1-2 HYPE).

Math & Safety Spec
------------------
All monetary, gas, ratio, and runway quantities use ``decimal.Decimal`` inside an
isolated 60-digit context (trapping ``InvalidOperation``, ``DivisionByZero``, and
``Overflow``). Every public entry point requires an explicit ``now_ms: int`` and never
reads the wall clock. Bools, ``NaN``, ``Inf``, negative costs, future timestamps, stale
telemetry, and forbidden PII/secret keys fail closed.

1. Rolling Revert-Gas Budget & Anti-Self-Halt Circuit Breaker
   (``evaluate_rolling_breaker``):
   Evaluates all transactions within ``[now_ms - rolling_window_s * 1000, now_ms]``.
   - Non-negotiable hard instant HALT triggers (``HALT_HARD_SAFETY``, NEVER relaxed):
       * any window tx with status in ``{TIMEOUT_STUCK, AMBIGUOUS_SEND, NONCE_COLLISION}``
       * ``gas_wallet_hype < min_gas_floor_hype``
       * ``effective_daily_gas_hype_spent >= max_daily_gas_hype``
         where ``effective_daily_gas_hype_spent = max(wallet.daily_gas_hype_spent,
         sum(tx.gas_hype for same-UTC-day txs))``
       * ``using_big_blocks is True`` (HyperEVM 60s big blocks break latency & stick txs)
   - Rolling competitive-revert budget gate (survives 50-96% competitive revert rates):
       * ``rolling_revert_gas_usd`` = sum of ``(gas_cost_usd + priority_bid_usd)`` over
         non-landed window transactions (HyperEVM burns priority bids on reverts).
       * ``rolling_net_pnl_usd`` = sum of ``(gross_profit_usd - gas_cost_usd -
         priority_bid_usd)`` over all window transactions.
       * When ``rolling_revert_gas_usd <= max_rolling_revert_gas_usd`` AND
         ``rolling_net_pnl_usd >= -max_rolling_loss_usd`` -> ``RUNNING``.
       * When ``rolling_revert_gas_usd > max_rolling_revert_gas_usd`` AND
         ``rolling_net_pnl_usd >= 0`` -> ``COOLDOWN_DEGRADED`` (profitable bot hitting
         revert-gas pacing limit; pause & recalibrate bids).
       * When ``rolling_net_pnl_usd < -max_rolling_loss_usd`` OR
         (``rolling_revert_gas_usd > max_rolling_revert_gas_usd`` AND
         ``rolling_net_pnl_usd < 0``) -> ``HALT_BUDGET_EXHAUSTED``.

2. Gas-Wallet Runway, Priority-Bid Calibration & Venue/Strategy ROI Attribution
   (``compute_zero_cap_attribution``):
   - Exact USD PnL conservation per strategy, per venue, and portfolio-wide:
       * Landed txs book ``gross_profit_usd``, ``base_gas_usd = gas_cost_usd``,
         and ``priority_bid_usd = priority_bid_usd``.
       * Non-landed txs book ``gross_profit_usd = 0`` and
         ``revert_gas_usd = gas_cost_usd + priority_bid_usd``.
       * ``total_gas_spent_usd = base_gas_usd + priority_bid_usd + revert_gas_usd``.
       * ``net_profit_usd = gross_profit_usd - base_gas_usd - priority_bid_usd
         - revert_gas_usd`` (exact equality verified across every rollup).
   - ``gas_roi = net_profit_usd / total_gas_spent_usd`` (``None`` when total gas == 0).
   - Gas-wallet runway:
       * ``usable_gas_hype = max(0, gas_wallet_hype - min_gas_floor_hype)``
       * ``burn_rate_hype_per_hour = window_hype_burned / (rolling_window_s / 3600)``
       * ``usable_runway_hours = usable_gas_hype / burn_rate_hype_per_hour``
         (``None`` when idle with zero HYPE burn).
   - Budget mismatch check: flags when
     ``max_daily_gas_hype * hype_price_usd < daily_priority_budget_usd`` (the silent
     HyperEVM keeper mismatch where HYPE cap binds far below the USD priority budget).
   - Priority-bid share calibration bounded strictly to ``[min_bid_share, max_bid_share]``
     with hard ceiling ``<= 0.50``.

3. Tamper-Evident Snapshot, Causal Replay Proof & Atomic CLI:
   - ``build_zero_capital_snapshot`` / ``verify_zero_capital_snapshot`` (canonical ASCII
     JSON SHA-256 verified via ``hmac.compare_digest``).
   - ``zero_cap_digest_series`` emits one causal integer digest per step for
     ``apex.replay_harness.prove_causality``.
   - CLI ``python -m apex.zero_capital_orchestrator --offline-sample --out <path>``
     writes atomically via temp file + ``fsync`` + ``os.replace``.
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from decimal import (
    ROUND_CEILING,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from hashlib import sha256
from pathlib import Path

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
THREE_PLANE_ISOLATED = True
SCHEMA = "apex.zero_capital_orchestrator.v1"

VALID_STRATEGIES: frozenset[str] = frozenset({
    "DEX_ARB",
    "WOOFI_ARB",
    "MORPHO_LIQ",
    "HYPERLEND_LIQ",
    "OEV_BID",
    "SOLANA_JITO",
})
VALID_STATUSES: frozenset[str] = frozenset({
    "LANDED_PROFIT",
    "REVERTED_COMPETED",
    "TIMEOUT_STUCK",
    "AMBIGUOUS_SEND",
    "NONCE_COLLISION",
})
HARD_HALT_STATUSES: frozenset[str] = frozenset({
    "TIMEOUT_STUCK",
    "AMBIGUOUS_SEND",
    "NONCE_COLLISION",
})
BREAKER_STATES: tuple[str, ...] = (
    "RUNNING",
    "COOLDOWN_DEGRADED",
    "HALT_BUDGET_EXHAUSTED",
    "HALT_HARD_SAFETY",
)

__all__ = [
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "THREE_PLANE_ISOLATED",
    "SCHEMA",
    "VALID_STRATEGIES",
    "VALID_STATUSES",
    "HARD_HALT_STATUSES",
    "BREAKER_STATES",
    "ThreePlaneIsolationError",
    "StaleTelemetryError",
    "TxOutcome",
    "GasWalletState",
    "OrchestratorConfig",
    "RollingBreakerEvaluation",
    "BucketAttribution",
    "GasRunwayReport",
    "BudgetMismatchReport",
    "StrategyBidCalibration",
    "PriorityBidCalibration",
    "ZeroCapAttributionReport",
    "mask_addresses",
    "redact_tx_hash",
    "scrub_rpc_url",
    "scrub_text",
    "evaluate_rolling_breaker",
    "compute_zero_cap_attribution",
    "build_zero_capital_snapshot",
    "verify_zero_capital_snapshot",
    "zero_cap_digest_series",
    "main",
]

_CTX = Context(prec=60, traps=[InvalidOperation, DivisionByZero, Overflow])
_ZERO = Decimal(0)
_ONE = Decimal(1)
_HALF = Decimal("0.50")
_HOUR_S = Decimal(3600)
_DAY_MS = 86_400_000
_MAX_EPOCH_MS = 253_402_300_799_999
_MAX_TXS = 100_000
_BID_STEP = Decimal("0.05")
_HIGH_REVERT_THRESHOLD = Decimal("0.70")
_HYPE_STEP = Decimal("0.000001")
_RATIO_STEP = Decimal("0.000001")

_HEX64_RE = re.compile(r"(?<![0-9a-fA-F])0x[a-fA-F0-9]{64}(?![0-9a-fA-F])")
_ADDRESS_RE = re.compile(r"(?<![0-9a-fA-F])0x[a-fA-F0-9]{40}(?![0-9a-fA-F])")
_URL_RE = re.compile(r"(?:https?|wss?)://[^\s'\"`<>)]+", re.IGNORECASE)
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_SK_TOKEN_RE = re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,}\b")
_UUID_SEG_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_HEX_SEG_RE = re.compile(r"^[0-9a-fA-F]{16,}$")
_LONG_TOKEN_SEG_RE = re.compile(r"^(?=.*[A-Za-z])(?=.*[0-9])[A-Za-z0-9_-]{16,}$")
_KEY_PARENT_SEGS = frozenset({"v1", "v2", "v3", "key", "apikey", "api-key", "token", "auth", "secret"})
_SAFE_PATH_WORDS = frozenset({"evm", "rpc", "ws", "wss", "info", "exchange", "mainnet", "testnet", "jsonrpc", "http"})
_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9_.:/-]{1,96}")
_DECIMAL_TEXT_RE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")

_FORBIDDEN_KEYS: frozenset[str] = frozenset({
    "customerid", "customer", "customers", "customername", "customeremail", "customerwallet",
    "userid", "user", "users", "username", "useraddress", "userpositions", "userorders",
    "walletaddress", "wallet", "wallets", "walletkey", "address", "accountid", "account", "accounts",
    "subaccount", "subaccountid", "traderid", "trader", "clientid", "clientorders",
    "clientorderid", "cloid", "orderid", "orders", "positions",
    "privatekey", "deployerkey", "operatorkey", "apexdeployerkey", "apexoperatorkey",
    "hlmainnetagentkey", "hltestnetkey", "apextoken", "apikey", "apisecret", "secret",
    "secretkey", "seed", "seedphrase", "mnemonic", "password", "passphrase", "token",
    "accesstoken", "refreshtoken", "sessiontoken", "authorization", "bearer", "credential",
    "credentials", "signingkey", "email", "phone", "phonenumber", "ipaddress",
    "fullname", "firstname", "lastname", "ssn", "pii", "kyc",
})


class ThreePlaneIsolationError(ValueError):
    """Input carried forbidden customer, wallet, order, or secret/credential keys."""


class StaleTelemetryError(ValueError):
    """Telemetry is older than max_telemetry_age_ms or dated after now_ms."""


# --------------------------------------------------------------------------- data models


@dataclass(frozen=True, slots=True)
class TxOutcome:
    """Single zero-capital execution transaction telemetry record."""

    tx_hash_redacted: str
    venue: str
    strategy: str
    status: str
    gross_profit_usd: object
    gas_cost_usd: object
    priority_bid_usd: object
    gas_hype: object
    block_lag_ms: int
    timestamp_ms: int


@dataclass(frozen=True, slots=True)
class GasWalletState:
    """Hot gas wallet state snapshot (gas-only execution wallet, no customer funds)."""

    gas_wallet_hype: object
    hype_price_usd: object
    daily_gas_hype_spent: object
    using_big_blocks: bool
    timestamp_ms: int
    wallet_label: str = "hot_gas_wallet"
    rpc_endpoint: str = ""


@dataclass(frozen=True, slots=True)
class OrchestratorConfig:
    """Rolling breaker, gas-runway, and priority-bid calibration configuration."""

    rolling_window_s: int = 3600
    max_rolling_revert_gas_usd: object = Decimal("5.00")
    max_rolling_loss_usd: object = Decimal("10.00")
    warn_utilization_ratio: object = Decimal("0.75")
    min_gas_floor_hype: object = Decimal("0.50")
    max_daily_gas_hype: object = Decimal("0.50")
    daily_priority_budget_usd: object = Decimal("250.00")
    max_priority_spend_per_tx_usd: object = Decimal("250.00")
    target_priority_bid_share: object = Decimal("0.30")
    min_priority_bid_share: object = Decimal("0.10")
    max_priority_bid_share: object = Decimal("0.50")
    runway_warn_hours: object = Decimal("24")
    runway_crit_hours: object = Decimal("6")
    max_telemetry_age_ms: int = 60_000


@dataclass(frozen=True, slots=True)
class RollingBreakerEvaluation:
    """Result of the rolling revert-gas & hard-safety circuit breaker evaluator."""

    state: str
    can_broadcast: bool
    halt_recommended: bool
    cooldown_recommended: bool
    recommended_action: str
    hard_halt_triggers: tuple[str, ...]
    rolling_triggers: tuple[str, ...]
    warnings: tuple[str, ...]
    rolling_window_s: int
    window_tx_count: int
    landed_count: int
    reverted_competed_count: int
    hard_fault_tx_count: int
    consecutive_reverts: int
    max_consecutive_reverts_in_window: int
    rolling_revert_gas_usd: Decimal
    rolling_revert_gas_utilization: Decimal
    rolling_gross_profit_usd: Decimal
    rolling_total_gas_usd: Decimal
    rolling_net_pnl_usd: Decimal
    rolling_loss_utilization: Decimal
    effective_daily_gas_hype_spent: Decimal
    daily_gas_hype_remaining: Decimal
    gas_wallet_hype: Decimal
    using_big_blocks: bool
    evaluated_at_ms: int


@dataclass(frozen=True, slots=True)
class BucketAttribution:
    """Exact USD and HYPE PnL attribution for a strategy, venue, or portfolio total."""

    key: str
    tx_count: int
    landed_count: int
    reverted_competed_count: int
    hard_fault_count: int
    gross_profit_usd: Decimal
    base_gas_usd: Decimal
    priority_bid_usd: Decimal
    revert_gas_usd: Decimal
    reverted_base_gas_usd: Decimal
    reverted_priority_bid_usd: Decimal
    total_gas_spent_usd: Decimal
    net_profit_usd: Decimal
    total_gas_hype: Decimal
    win_rate: Decimal
    revert_rate: Decimal
    gas_roi: Decimal | None
    avg_block_lag_ms: Decimal | None
    max_block_lag_ms: int
    realized_bid_share: Decimal | None


@dataclass(frozen=True, slots=True)
class GasRunwayReport:
    """Hot gas wallet runway estimation at the observed rolling burn rate."""

    gas_wallet_hype: Decimal
    min_gas_floor_hype: Decimal
    usable_gas_hype: Decimal
    hype_price_usd: Decimal
    gas_wallet_usd: Decimal
    usable_gas_usd: Decimal
    window_hours: Decimal
    window_hype_burned: Decimal
    window_usd_burned: Decimal
    burn_rate_hype_per_hour: Decimal
    burn_rate_usd_per_hour: Decimal
    usable_runway_hours: Decimal | None
    gross_runway_hours: Decimal | None
    runway_alert: str


@dataclass(frozen=True, slots=True)
class BudgetMismatchReport:
    """Cross-check between HYPE daily gas budget and USD priority-bid budget."""

    daily_gas_budget_hype: Decimal
    hype_price_usd: Decimal
    daily_gas_budget_usd: Decimal
    daily_priority_budget_usd: Decimal
    max_priority_spend_per_tx_usd: Decimal
    mismatch_detected: bool
    shortfall_usd: Decimal
    recommended_min_daily_gas_hype: Decimal
    per_tx_cap_exceeds_daily_gas_usd: bool
    usable_wallet_covers_daily_gas_budget: bool
    effective_daily_spend_cap_usd: Decimal


@dataclass(frozen=True, slots=True)
class StrategyBidCalibration:
    """Per-strategy priority-bid share calibration."""

    strategy: str
    recommended_bid_share: Decimal
    realized_bid_share: Decimal | None
    revert_rate: Decimal
    gas_roi: Decimal | None
    rationale: str


@dataclass(frozen=True, slots=True)
class PriorityBidCalibration:
    """Portfolio and per-strategy priority-bid calibration summary."""

    target_bid_share: Decimal
    recommended_bid_share: Decimal
    realized_bid_share: Decimal | None
    max_safe_bid_per_tx_usd: Decimal
    rationale: str
    per_strategy: tuple[StrategyBidCalibration, ...]


@dataclass(frozen=True, slots=True)
class ZeroCapAttributionReport:
    """Unified PnL attribution, gas runway, budget mismatch, and bid calibration report."""

    rolling_window_s: int
    evaluated_at_ms: int
    totals: BucketAttribution
    by_strategy: tuple[BucketAttribution, ...]
    by_venue: tuple[BucketAttribution, ...]
    runway: GasRunwayReport
    budget_check: BudgetMismatchReport
    bid_calibration: PriorityBidCalibration
    conservation_ok: bool


# --------------------------------------------------------------------------- redaction & scrubbing


def mask_addresses(value: str) -> str:
    """Mask every 0x-prefixed 40-hex address to ``0xabcd...wxyz``."""
    return _ADDRESS_RE.sub(lambda m: m[0][:6] + "..." + m[0][-4:], value)


def redact_tx_hash(value: str) -> str:
    """Redact any full 64-hex tx hash (or 40-hex address) to a viewer-safe stub."""
    redacted = _HEX64_RE.sub(lambda m: m[0][:8] + "..." + m[0][-4:], value)
    return mask_addresses(redacted)


def _scrub_single_url(url: str) -> str:
    scheme_sep = url.find("://")
    if scheme_sep < 0:
        return mask_addresses(url)
    scheme = url[:scheme_sep]
    rest = url[scheme_sep + 3:]

    # Strip fragment if present
    frag = ""
    hash_idx = rest.find("#")
    if hash_idx >= 0:
        frag = "#[REDACTED]"
        rest = rest[:hash_idx]

    # Separate query string
    query = ""
    q_idx = rest.find("?")
    if q_idx >= 0:
        raw_query = rest[q_idx + 1:]
        rest = rest[:q_idx]
        if raw_query:
            scrubbed_pairs: list[str] = []
            for part in raw_query.split("&"):
                if "=" in part:
                    k, _ = part.split("=", 1)
                    scrubbed_pairs.append(f"{k}=[REDACTED]")
                elif part:
                    scrubbed_pairs.append("[REDACTED]")
            query = "?" + "&".join(scrubbed_pairs)

    # Separate authority and path
    slash_idx = rest.find("/")
    if slash_idx >= 0:
        authority = rest[:slash_idx]
        path = rest[slash_idx:]
    else:
        authority = rest
        path = ""

    # Redact userinfo (user:pass@host)
    if "@" in authority:
        _, host_part = authority.rsplit("@", 1)
        authority = f"[REDACTED]@{host_part}"

    # Redact API-key / token-like path segments
    if path:
        segs = path.split("/")
        out_segs: list[str] = []
        prev_lower = ""
        for idx, seg in enumerate(segs):
            if idx == 0 or not seg:
                out_segs.append(seg)
                prev_lower = ""
                continue
            seg_lower = seg.lower()
            is_secret_seg = (
                _UUID_SEG_RE.fullmatch(seg) is not None
                or _HEX_SEG_RE.fullmatch(seg) is not None
                or _LONG_TOKEN_SEG_RE.fullmatch(seg) is not None
                or (prev_lower in _KEY_PARENT_SEGS and seg_lower not in _SAFE_PATH_WORDS)
                or len(seg) >= 24
            )
            if is_secret_seg:
                out_segs.append("[REDACTED]")
            else:
                out_segs.append(redact_tx_hash(seg))
            prev_lower = seg_lower
        path = "/".join(out_segs)

    return f"{scheme}://{authority}{path}{query}{frag}"


def scrub_rpc_url(url: str) -> str:
    """Remove credentials, query secrets, and API-key path segments from an RPC URL."""
    if not isinstance(url, str):
        raise ValueError("rpc_endpoint must be a string")
    stripped = url.strip()
    if not stripped:
        return ""
    scrubbed = _URL_RE.sub(lambda m: _scrub_single_url(m[0]), stripped)
    scrubbed = _BEARER_RE.sub("Bearer [REDACTED]", scrubbed)
    scrubbed = _SK_TOKEN_RE.sub("sk-[REDACTED]", scrubbed)
    return redact_tx_hash(scrubbed)


def scrub_text(value: str) -> str:
    """Scrub URLs, bearer/sk tokens, 64-hex hashes, and 40-hex addresses from text."""
    text = _URL_RE.sub(lambda m: _scrub_single_url(m[0]), value)
    text = _BEARER_RE.sub("Bearer [REDACTED]", text)
    text = _SK_TOKEN_RE.sub("sk-[REDACTED]", text)
    return redact_tx_hash(text)


# --------------------------------------------------------------------------- validation


def _norm_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def _refuse_forbidden_keys(value: object) -> None:
    pending: list[object] = [value]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if is_dataclass(current) and not isinstance(current, type):
            current = {f.name: getattr(current, f.name) for f in fields(current)}
        if isinstance(current, Mapping):
            for key, item in current.items():
                if not isinstance(key, str):
                    raise ThreePlaneIsolationError("non-string key in telemetry input")
                if _norm_key(key) in _FORBIDDEN_KEYS:
                    raise ThreePlaneIsolationError(
                        "Three-Plane Isolation: customer, wallet-identity, order, or secret "
                        "keys are refused in zero-capital orchestrator telemetry"
                    )
                pending.append(item)
        elif isinstance(current, (list, tuple)):
            pending.extend(current)


def _record(value: object, model, *, allow_defaults: bool = False) -> dict:
    if isinstance(value, model):
        return {f.name: getattr(value, f.name) for f in fields(model)}
    if not isinstance(value, Mapping):
        raise ValueError(f"expected {model.__name__} or a mapping")
    _refuse_forbidden_keys(value)
    names = {f.name for f in fields(model)}
    extra = set(value) - names
    if extra:
        raise ValueError(f"unknown {model.__name__} fields: {sorted(extra)}")
    if not allow_defaults and set(value) != names:
        raise ValueError(f"missing {model.__name__} fields: {sorted(names - set(value))}")
    try:
        built = model(**value)
        return {f.name: getattr(built, f.name) for f in fields(model)}
    except TypeError:
        raise ValueError(f"invalid {model.__name__} fields") from None


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite decimal")
    if isinstance(value, float):
        value = repr(value)
    if isinstance(value, str):
        stripped = value.strip()
        if len(stripped) > 96 or not _DECIMAL_TEXT_RE.fullmatch(stripped):
            raise ValueError(f"{name} must be a finite decimal")
        value = stripped
    elif not isinstance(value, (Decimal, int)):
        raise ValueError(f"{name} must be a finite decimal")
    try:
        number = Decimal(value)
    except (InvalidOperation, ValueError):
        raise ValueError(f"{name} must be a finite decimal") from None
    if not number.is_finite():
        raise ValueError(f"{name} must be a finite decimal")
    if number and (number.adjusted() > 30 or number.adjusted() < -30):
        raise ValueError(f"{name} is outside the supported scale")
    return +number


def _nonneg(value: object, name: str) -> Decimal:
    number = _decimal(value, name)
    if number < 0:
        raise ValueError(f"{name} must be non-negative")
    return number


def _positive(value: object, name: str) -> Decimal:
    number = _decimal(value, name)
    if number <= 0:
        raise ValueError(f"{name} must be positive")
    return number


def _bounded(
    value: object,
    name: str,
    low: Decimal,
    high: Decimal,
    *,
    low_open: bool = False,
    high_open: bool = False,
) -> Decimal:
    number = _decimal(value, name)
    if number < low or number > high:
        raise ValueError(f"{name} is outside [{low}, {high}]")
    if low_open and number == low:
        raise ValueError(f"{name} must be strictly greater than {low}")
    if high_open and number == high:
        raise ValueError(f"{name} must be strictly less than {high}")
    return number


def _integer(value: object, name: str, low: int, high: int) -> int:
    if type(value) is not int or not (low <= value <= high):
        raise ValueError(f"{name} must be an integer in [{low}, {high}]")
    return value


def _strict_bool(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{name} must be a strict boolean")
    return value


def _identifier(value: object, name: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER_RE.fullmatch(value):
        raise ValueError(f"{name} must be an opaque identifier")
    return value


def _now(now_ms: object) -> int:
    return _integer(now_ms, "now_ms", 0, _MAX_EPOCH_MS)


def _ceil(value: Decimal, step: Decimal) -> Decimal:
    return value.quantize(step, rounding=ROUND_CEILING)


# --------------------------------------------------------------------------- validated internal models


@dataclass(frozen=True, slots=True)
class _Config:
    rolling_window_s: int
    max_rolling_revert_gas_usd: Decimal
    max_rolling_loss_usd: Decimal
    warn_utilization_ratio: Decimal
    min_gas_floor_hype: Decimal
    max_daily_gas_hype: Decimal
    daily_priority_budget_usd: Decimal
    max_priority_spend_per_tx_usd: Decimal
    target_priority_bid_share: Decimal
    min_priority_bid_share: Decimal
    max_priority_bid_share: Decimal
    runway_warn_hours: Decimal
    runway_crit_hours: Decimal
    max_telemetry_age_ms: int


@dataclass(frozen=True, slots=True)
class _Wallet:
    gas_wallet_hype: Decimal
    hype_price_usd: Decimal
    daily_gas_hype_spent: Decimal
    using_big_blocks: bool
    timestamp_ms: int
    wallet_label: str
    rpc_endpoint_scrubbed: str


@dataclass(frozen=True, slots=True)
class _Tx:
    tx_hash_redacted: str
    venue: str
    strategy: str
    status: str
    gross_profit_usd: Decimal
    gas_cost_usd: Decimal
    priority_bid_usd: Decimal
    gas_hype: Decimal
    block_lag_ms: int
    timestamp_ms: int
    index: int


def _parse_config(raw: object) -> _Config:
    row = _record(OrchestratorConfig() if raw is None else raw, OrchestratorConfig, allow_defaults=True)
    target_share = _bounded(row["target_priority_bid_share"], "target_priority_bid_share", _ZERO, _HALF)
    min_share = _bounded(row["min_priority_bid_share"], "min_priority_bid_share", _ZERO, _HALF)
    max_share = _bounded(row["max_priority_bid_share"], "max_priority_bid_share", _ZERO, _HALF)
    if not (min_share <= target_share <= max_share):
        raise ValueError("priority bid shares must satisfy min <= target <= max <= 0.50")
    warn_h = _positive(row["runway_warn_hours"], "runway_warn_hours")
    crit_h = _positive(row["runway_crit_hours"], "runway_crit_hours")
    if crit_h >= warn_h:
        raise ValueError("runway_crit_hours must be strictly less than runway_warn_hours")
    return _Config(
        rolling_window_s=_integer(row["rolling_window_s"], "rolling_window_s", 60, 86_400),
        max_rolling_revert_gas_usd=_positive(row["max_rolling_revert_gas_usd"], "max_rolling_revert_gas_usd"),
        max_rolling_loss_usd=_positive(row["max_rolling_loss_usd"], "max_rolling_loss_usd"),
        warn_utilization_ratio=_bounded(
            row["warn_utilization_ratio"], "warn_utilization_ratio", _ZERO, _ONE, low_open=True, high_open=True,
        ),
        min_gas_floor_hype=_nonneg(row["min_gas_floor_hype"], "min_gas_floor_hype"),
        max_daily_gas_hype=_positive(row["max_daily_gas_hype"], "max_daily_gas_hype"),
        daily_priority_budget_usd=_nonneg(row["daily_priority_budget_usd"], "daily_priority_budget_usd"),
        max_priority_spend_per_tx_usd=_nonneg(
            row["max_priority_spend_per_tx_usd"], "max_priority_spend_per_tx_usd",
        ),
        target_priority_bid_share=target_share,
        min_priority_bid_share=min_share,
        max_priority_bid_share=max_share,
        runway_warn_hours=warn_h,
        runway_crit_hours=crit_h,
        max_telemetry_age_ms=_integer(row["max_telemetry_age_ms"], "max_telemetry_age_ms", 1, _DAY_MS),
    )


def _parse_wallet(raw: object, now_ms: int, max_age_ms: int) -> _Wallet:
    row = _record(raw, GasWalletState, allow_defaults=True)
    ts = _integer(row["timestamp_ms"], "wallet_state.timestamp_ms", 0, _MAX_EPOCH_MS)
    if ts > now_ms:
        raise StaleTelemetryError("wallet_state is dated after now_ms")
    if now_ms - ts > max_age_ms:
        raise StaleTelemetryError("wallet_state telemetry is stale")
    label = row["wallet_label"]
    if not isinstance(label, str) or not (1 <= len(label.strip()) <= 96):
        raise ValueError("wallet_label must be a non-empty string up to 96 chars")
    rpc = row["rpc_endpoint"]
    if not isinstance(rpc, str) or len(rpc) > 512:
        raise ValueError("rpc_endpoint must be a string up to 512 chars")
    return _Wallet(
        gas_wallet_hype=_nonneg(row["gas_wallet_hype"], "gas_wallet_hype"),
        hype_price_usd=_positive(row["hype_price_usd"], "hype_price_usd"),
        daily_gas_hype_spent=_nonneg(row["daily_gas_hype_spent"], "daily_gas_hype_spent"),
        using_big_blocks=_strict_bool(row["using_big_blocks"], "using_big_blocks"),
        timestamp_ms=ts,
        wallet_label=scrub_text(label.strip()),
        rpc_endpoint_scrubbed=scrub_rpc_url(rpc),
    )


def _parse_txs(raw_txs: object, now_ms: int) -> list[_Tx]:
    if not isinstance(raw_txs, (list, tuple)):
        raise ValueError("txs must be a sequence")
    if len(raw_txs) > _MAX_TXS:
        raise ValueError(f"txs exceeds maximum supported count ({_MAX_TXS})")
    _refuse_forbidden_keys(raw_txs)
    out: list[_Tx] = []
    for idx, item in enumerate(raw_txs):
        row = _record(item, TxOutcome)
        tx_hash = row["tx_hash_redacted"]
        if not isinstance(tx_hash, str) or not (1 <= len(tx_hash.strip()) <= 128):
            raise ValueError("tx_hash_redacted must be a non-empty string")
        venue = _identifier(row["venue"], "venue")
        strategy = row["strategy"]
        if not isinstance(strategy, str) or strategy not in VALID_STRATEGIES:
            raise ValueError(f"unsupported strategy: {strategy!r}")
        status = row["status"]
        if not isinstance(status, str) or status not in VALID_STATUSES:
            raise ValueError(f"unsupported tx status: {status!r}")
        gross = _nonneg(row["gross_profit_usd"], "gross_profit_usd")
        if status != "LANDED_PROFIT" and gross != _ZERO:
            raise ValueError(f"non-landed tx ({status}) cannot report positive gross_profit_usd")
        gas_cost = _nonneg(row["gas_cost_usd"], "gas_cost_usd")
        priority_bid = _nonneg(row["priority_bid_usd"], "priority_bid_usd")
        gas_hype = _nonneg(row["gas_hype"], "gas_hype")
        lag = _integer(row["block_lag_ms"], "block_lag_ms", 0, _DAY_MS)
        ts = _integer(row["timestamp_ms"], "tx.timestamp_ms", 0, _MAX_EPOCH_MS)
        if ts > now_ms:
            raise StaleTelemetryError("tx.timestamp_ms is dated after now_ms")
        out.append(_Tx(
            tx_hash_redacted=scrub_text(tx_hash.strip()),
            venue=scrub_text(venue),
            strategy=strategy,
            status=status,
            gross_profit_usd=gross,
            gas_cost_usd=gas_cost,
            priority_bid_usd=priority_bid,
            gas_hype=gas_hype,
            block_lag_ms=lag,
            timestamp_ms=ts,
            index=idx,
        ))
    return out


def _window_txs(txs: list[_Tx], now_ms: int, rolling_window_s: int) -> list[_Tx]:
    start_ms = now_ms - rolling_window_s * 1_000
    selected = [t for t in txs if start_ms <= t.timestamp_ms <= now_ms]
    selected.sort(key=lambda t: (t.timestamp_ms, t.index))
    return selected


# --------------------------------------------------------------------------- capability 1: rolling breaker


def _evaluate_breaker(txs: list[_Tx], wallet: _Wallet, cfg: _Config, now_ms: int) -> RollingBreakerEvaluation:
    window = _window_txs(txs, now_ms, cfg.rolling_window_s)
    utc_day_start_ms = (now_ms // _DAY_MS) * _DAY_MS
    same_day_tx_gas_hype = sum((t.gas_hype for t in txs if t.timestamp_ms >= utc_day_start_ms), _ZERO)
    effective_daily_gas_hype = max(wallet.daily_gas_hype_spent, same_day_tx_gas_hype)
    daily_gas_remaining = max(_ZERO, cfg.max_daily_gas_hype - effective_daily_gas_hype)

    hard_triggers: list[str] = []
    if wallet.using_big_blocks:
        hard_triggers.append("HARD_BIG_BLOCKS_ENABLED")
    if wallet.gas_wallet_hype < cfg.min_gas_floor_hype:
        hard_triggers.append("HARD_LOW_GAS_FLOOR")
    if effective_daily_gas_hype >= cfg.max_daily_gas_hype:
        hard_triggers.append("HARD_DAILY_GAS_CAP")

    status_to_trigger = {
        "TIMEOUT_STUCK": "HARD_TIMEOUT_STUCK",
        "AMBIGUOUS_SEND": "HARD_AMBIGUOUS_SEND",
        "NONCE_COLLISION": "HARD_NONCE_COLLISION",
    }
    seen_hard_statuses: set[str] = set()
    for t in window:
        if t.status in HARD_HALT_STATUSES:
            seen_hard_statuses.add(t.status)
    for st in ("TIMEOUT_STUCK", "AMBIGUOUS_SEND", "NONCE_COLLISION"):
        if st in seen_hard_statuses:
            hard_triggers.append(status_to_trigger[st])

    landed = 0
    reverted_competed = 0
    hard_faults = 0
    rolling_revert_gas = _ZERO
    rolling_gross = _ZERO
    rolling_total_gas = _ZERO
    rolling_net = _ZERO

    current_revert_streak = 0
    max_revert_streak = 0
    for t in window:
        tx_gas_usd = t.gas_cost_usd + t.priority_bid_usd
        rolling_gross += t.gross_profit_usd
        rolling_total_gas += tx_gas_usd
        rolling_net += t.gross_profit_usd - tx_gas_usd
        if t.status == "LANDED_PROFIT":
            landed += 1
            current_revert_streak = 0
        elif t.status == "REVERTED_COMPETED":
            reverted_competed += 1
            rolling_revert_gas += tx_gas_usd
            current_revert_streak += 1
            if current_revert_streak > max_revert_streak:
                max_revert_streak = current_revert_streak
        else:
            hard_faults += 1
            rolling_revert_gas += tx_gas_usd
            current_revert_streak = 0

    revert_util = rolling_revert_gas / cfg.max_rolling_revert_gas_usd
    loss_util = max(_ZERO, -rolling_net) / cfg.max_rolling_loss_usd

    rolling_triggers: list[str] = []
    warnings: list[str] = []

    revert_breached = rolling_revert_gas > cfg.max_rolling_revert_gas_usd
    loss_breached = rolling_net < -cfg.max_rolling_loss_usd

    if revert_breached:
        rolling_triggers.append("ROLLING_REVERT_GAS_EXCEEDED")
    elif revert_util >= cfg.warn_utilization_ratio:
        warnings.append("ROLLING_REVERT_GAS_APPROACHING_CAP")

    if loss_breached:
        rolling_triggers.append("ROLLING_NET_LOSS_EXCEEDED")
    elif loss_util >= cfg.warn_utilization_ratio:
        warnings.append("ROLLING_LOSS_APPROACHING_CAP")

    if wallet.gas_wallet_hype == cfg.min_gas_floor_hype and not hard_triggers:
        warnings.append("GAS_WALLET_AT_FLOOR")

    daily_util = effective_daily_gas_hype / cfg.max_daily_gas_hype
    if not hard_triggers and daily_util >= cfg.warn_utilization_ratio:
        warnings.append("DAILY_GAS_BUDGET_APPROACHING_CAP")

    if hard_triggers:
        state = "HALT_HARD_SAFETY"
        can_broadcast = False
        halt_recommended = True
        cooldown_recommended = False
        recommended_action = "HALT_IMMEDIATE"
    elif loss_breached or (revert_breached and rolling_net < _ZERO):
        state = "HALT_BUDGET_EXHAUSTED"
        can_broadcast = False
        halt_recommended = True
        cooldown_recommended = False
        recommended_action = "HALT_BUDGET_EXHAUSTED"
    elif revert_breached:
        state = "COOLDOWN_DEGRADED"
        can_broadcast = False
        halt_recommended = False
        cooldown_recommended = True
        recommended_action = "COOLDOWN_RECALIBRATE_BIDS"
    else:
        state = "RUNNING"
        can_broadcast = True
        halt_recommended = False
        cooldown_recommended = False
        recommended_action = "CONTINUE_NORMAL"

    return RollingBreakerEvaluation(
        state=state,
        can_broadcast=can_broadcast,
        halt_recommended=halt_recommended,
        cooldown_recommended=cooldown_recommended,
        recommended_action=recommended_action,
        hard_halt_triggers=tuple(hard_triggers),
        rolling_triggers=tuple(rolling_triggers),
        warnings=tuple(warnings),
        rolling_window_s=cfg.rolling_window_s,
        window_tx_count=len(window),
        landed_count=landed,
        reverted_competed_count=reverted_competed,
        hard_fault_tx_count=hard_faults,
        consecutive_reverts=current_revert_streak,
        max_consecutive_reverts_in_window=max_revert_streak,
        rolling_revert_gas_usd=rolling_revert_gas,
        rolling_revert_gas_utilization=revert_util,
        rolling_gross_profit_usd=rolling_gross,
        rolling_total_gas_usd=rolling_total_gas,
        rolling_net_pnl_usd=rolling_net,
        rolling_loss_utilization=loss_util,
        effective_daily_gas_hype_spent=effective_daily_gas_hype,
        daily_gas_hype_remaining=daily_gas_remaining,
        gas_wallet_hype=wallet.gas_wallet_hype,
        using_big_blocks=wallet.using_big_blocks,
        evaluated_at_ms=now_ms,
    )


def evaluate_rolling_breaker(
    txs,
    wallet_state,
    config=None,
    *,
    now_ms: int,
) -> RollingBreakerEvaluation:
    """Evaluate rolling revert-gas budget and non-negotiable hard safety circuit breakers."""
    with localcontext(_CTX):
        now = _now(now_ms)
        cfg = _parse_config(config)
        wallet = _parse_wallet(wallet_state, now, cfg.max_telemetry_age_ms)
        parsed_txs = _parse_txs(txs, now)
        return _evaluate_breaker(parsed_txs, wallet, cfg, now)


# --------------------------------------------------------------------------- capability 2: attribution & runway


def _aggregate_bucket(key: str, items: Sequence[_Tx]) -> BucketAttribution:
    tx_count = len(items)
    landed = 0
    reverted = 0
    hard_faults = 0
    gross = _ZERO
    base_gas = _ZERO
    priority_bid = _ZERO
    revert_gas = _ZERO
    rev_base_gas = _ZERO
    rev_priority_bid = _ZERO
    gas_hype = _ZERO
    lag_sum = 0
    max_lag = 0

    for t in items:
        gas_hype += t.gas_hype
        lag_sum += t.block_lag_ms
        if t.block_lag_ms > max_lag:
            max_lag = t.block_lag_ms
        if t.status == "LANDED_PROFIT":
            landed += 1
            gross += t.gross_profit_usd
            base_gas += t.gas_cost_usd
            priority_bid += t.priority_bid_usd
        else:
            if t.status == "REVERTED_COMPETED":
                reverted += 1
            else:
                hard_faults += 1
            rev_base_gas += t.gas_cost_usd
            rev_priority_bid += t.priority_bid_usd
            revert_gas += t.gas_cost_usd + t.priority_bid_usd

    total_gas = base_gas + priority_bid + revert_gas
    net = gross - base_gas - priority_bid - revert_gas
    win_rate = Decimal(landed) / Decimal(tx_count) if tx_count else _ZERO
    revert_rate = Decimal(reverted) / Decimal(tx_count) if tx_count else _ZERO
    gas_roi = (net / total_gas) if total_gas > _ZERO else None
    avg_lag = (Decimal(lag_sum) / Decimal(tx_count)) if tx_count else None
    realized_bid_share = (priority_bid / gross) if gross > _ZERO else None

    return BucketAttribution(
        key=key,
        tx_count=tx_count,
        landed_count=landed,
        reverted_competed_count=reverted,
        hard_fault_count=hard_faults,
        gross_profit_usd=gross,
        base_gas_usd=base_gas,
        priority_bid_usd=priority_bid,
        revert_gas_usd=revert_gas,
        reverted_base_gas_usd=rev_base_gas,
        reverted_priority_bid_usd=rev_priority_bid,
        total_gas_spent_usd=total_gas,
        net_profit_usd=net,
        total_gas_hype=gas_hype,
        win_rate=win_rate,
        revert_rate=revert_rate,
        gas_roi=gas_roi,
        avg_block_lag_ms=avg_lag,
        max_block_lag_ms=max_lag,
        realized_bid_share=realized_bid_share,
    )


def _calibrate_bid_for_bucket(bucket: BucketAttribution, cfg: _Config) -> tuple[Decimal, str]:
    if bucket.tx_count == 0:
        return cfg.target_priority_bid_share, "INSUFFICIENT_SAMPLES_HOLD"
    if bucket.net_profit_usd < _ZERO or (
        bucket.gross_profit_usd > _ZERO and bucket.revert_gas_usd > bucket.gross_profit_usd
    ):
        stepped = max(cfg.min_priority_bid_share, cfg.target_priority_bid_share - _BID_STEP)
        return min(stepped, cfg.max_priority_bid_share), "NEGATIVE_EV_STEP_DOWN"
    if (
        bucket.revert_rate >= _HIGH_REVERT_THRESHOLD
        and bucket.net_profit_usd > _ZERO
        and bucket.gas_roi is not None
        and bucket.gas_roi >= _ONE
    ):
        stepped = min(cfg.max_priority_bid_share, cfg.target_priority_bid_share + _BID_STEP)
        return max(stepped, cfg.min_priority_bid_share), "COMPETED_PROFITABLE_STEP_UP"
    return cfg.target_priority_bid_share, "CALIBRATED_HOLD"


def _compute_attribution(txs: list[_Tx], wallet: _Wallet, cfg: _Config, now_ms: int) -> ZeroCapAttributionReport:
    window = _window_txs(txs, now_ms, cfg.rolling_window_s)
    totals = _aggregate_bucket("PORTFOLIO_TOTAL", window)

    strat_groups: dict[str, list[_Tx]] = {}
    venue_groups: dict[str, list[_Tx]] = {}
    for t in window:
        strat_groups.setdefault(t.strategy, []).append(t)
        venue_groups.setdefault(t.venue, []).append(t)

    by_strategy = tuple(_aggregate_bucket(k, strat_groups[k]) for k in sorted(strat_groups))
    by_venue = tuple(_aggregate_bucket(k, venue_groups[k]) for k in sorted(venue_groups))

    # Conservation verification across every single bucket and rollup
    def _conserves(b: BucketAttribution) -> bool:
        return (
            b.gross_profit_usd - b.base_gas_usd - b.priority_bid_usd - b.revert_gas_usd == b.net_profit_usd
            and b.base_gas_usd + b.priority_bid_usd + b.revert_gas_usd == b.total_gas_spent_usd
            and b.reverted_base_gas_usd + b.reverted_priority_bid_usd == b.revert_gas_usd
        )

    strat_net_sum = sum((b.net_profit_usd for b in by_strategy), _ZERO)
    venue_net_sum = sum((b.net_profit_usd for b in by_venue), _ZERO)
    strat_gas_sum = sum((b.total_gas_spent_usd for b in by_strategy), _ZERO)
    venue_gas_sum = sum((b.total_gas_spent_usd for b in by_venue), _ZERO)
    conservation_ok = (
        _conserves(totals)
        and all(_conserves(b) for b in by_strategy)
        and all(_conserves(b) for b in by_venue)
        and strat_net_sum == totals.net_profit_usd == venue_net_sum
        and strat_gas_sum == totals.total_gas_spent_usd == venue_gas_sum
    )

    # Gas-wallet runway
    window_hours = Decimal(cfg.rolling_window_s) / _HOUR_S
    usable_hype = max(_ZERO, wallet.gas_wallet_hype - cfg.min_gas_floor_hype)
    gas_wallet_usd = wallet.gas_wallet_hype * wallet.hype_price_usd
    usable_usd = usable_hype * wallet.hype_price_usd
    burn_hype_hr = totals.total_gas_hype / window_hours
    burn_usd_hr = totals.total_gas_spent_usd / window_hours

    if wallet.gas_wallet_hype < cfg.min_gas_floor_hype:
        usable_runway: Decimal | None = _ZERO
        gross_runway: Decimal | None = (
            wallet.gas_wallet_hype / burn_hype_hr if burn_hype_hr > _ZERO else None
        )
        runway_alert = "CRITICAL_FLOOR_BREACHED"
    elif wallet.gas_wallet_hype == cfg.min_gas_floor_hype:
        usable_runway = _ZERO
        gross_runway = wallet.gas_wallet_hype / burn_hype_hr if burn_hype_hr > _ZERO else None
        runway_alert = "CRITICAL_AT_FLOOR"
    elif burn_hype_hr == _ZERO:
        usable_runway = None
        gross_runway = None
        runway_alert = "IDLE_NO_BURN"
    else:
        usable_runway = usable_hype / burn_hype_hr
        gross_runway = wallet.gas_wallet_hype / burn_hype_hr
        if usable_runway <= cfg.runway_crit_hours:
            runway_alert = "CRITICAL_LOW_RUNWAY"
        elif usable_runway <= cfg.runway_warn_hours:
            runway_alert = "WARN_LOW_RUNWAY"
        else:
            runway_alert = "HEALTHY"

    runway = GasRunwayReport(
        gas_wallet_hype=wallet.gas_wallet_hype,
        min_gas_floor_hype=cfg.min_gas_floor_hype,
        usable_gas_hype=usable_hype,
        hype_price_usd=wallet.hype_price_usd,
        gas_wallet_usd=gas_wallet_usd,
        usable_gas_usd=usable_usd,
        window_hours=window_hours,
        window_hype_burned=totals.total_gas_hype,
        window_usd_burned=totals.total_gas_spent_usd,
        burn_rate_hype_per_hour=burn_hype_hr,
        burn_rate_usd_per_hour=burn_usd_hr,
        usable_runway_hours=usable_runway,
        gross_runway_hours=gross_runway,
        runway_alert=runway_alert,
    )

    # Budget mismatch check
    daily_gas_budget_usd = cfg.max_daily_gas_hype * wallet.hype_price_usd
    mismatch = daily_gas_budget_usd < cfg.daily_priority_budget_usd
    shortfall_usd = max(_ZERO, cfg.daily_priority_budget_usd - daily_gas_budget_usd)
    rec_min_daily_hype = _ceil(cfg.daily_priority_budget_usd / wallet.hype_price_usd, _HYPE_STEP)
    per_tx_exceeds = cfg.max_priority_spend_per_tx_usd > daily_gas_budget_usd
    usable_covers = usable_hype >= cfg.max_daily_gas_hype
    effective_daily_cap_usd = min(daily_gas_budget_usd, cfg.daily_priority_budget_usd)

    budget_check = BudgetMismatchReport(
        daily_gas_budget_hype=cfg.max_daily_gas_hype,
        hype_price_usd=wallet.hype_price_usd,
        daily_gas_budget_usd=daily_gas_budget_usd,
        daily_priority_budget_usd=cfg.daily_priority_budget_usd,
        max_priority_spend_per_tx_usd=cfg.max_priority_spend_per_tx_usd,
        mismatch_detected=mismatch,
        shortfall_usd=shortfall_usd,
        recommended_min_daily_gas_hype=rec_min_daily_hype,
        per_tx_cap_exceeds_daily_gas_usd=per_tx_exceeds,
        usable_wallet_covers_daily_gas_budget=usable_covers,
        effective_daily_spend_cap_usd=effective_daily_cap_usd,
    )

    # Priority-bid calibration
    port_rec_share, port_rationale = _calibrate_bid_for_bucket(totals, cfg)
    per_strat_cal = tuple(
        StrategyBidCalibration(
            strategy=b.key,
            recommended_bid_share=_calibrate_bid_for_bucket(b, cfg)[0],
            realized_bid_share=b.realized_bid_share,
            revert_rate=b.revert_rate,
            gas_roi=b.gas_roi,
            rationale=_calibrate_bid_for_bucket(b, cfg)[1],
        )
        for b in by_strategy
    )
    bid_calibration = PriorityBidCalibration(
        target_bid_share=cfg.target_priority_bid_share,
        recommended_bid_share=port_rec_share,
        realized_bid_share=totals.realized_bid_share,
        max_safe_bid_per_tx_usd=min(cfg.max_priority_spend_per_tx_usd, effective_daily_cap_usd),
        rationale=port_rationale,
        per_strategy=per_strat_cal,
    )

    return ZeroCapAttributionReport(
        rolling_window_s=cfg.rolling_window_s,
        evaluated_at_ms=now_ms,
        totals=totals,
        by_strategy=by_strategy,
        by_venue=by_venue,
        runway=runway,
        budget_check=budget_check,
        bid_calibration=bid_calibration,
        conservation_ok=conservation_ok,
    )


def compute_zero_cap_attribution(
    txs,
    wallet_state,
    config=None,
    *,
    now_ms: int,
) -> ZeroCapAttributionReport:
    """Compute exact Decimal per-strategy/venue PnL attribution, gas runway, and budget checks."""
    with localcontext(_CTX):
        now = _now(now_ms)
        cfg = _parse_config(config)
        wallet = _parse_wallet(wallet_state, now, cfg.max_telemetry_age_ms)
        parsed_txs = _parse_txs(txs, now)
        return _compute_attribution(parsed_txs, wallet, cfg, now)


# --------------------------------------------------------------------------- snapshot & causal replay


def _text(value: Decimal) -> str:
    return format(value.normalize() if value else _ZERO, "f")


def _jsonable(value: object) -> object:
    if isinstance(value, Decimal):
        return _text(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _jsonable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, str):
        return scrub_text(value)
    return value


def _canonical(value: object) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        ensure_ascii=True,
    ).encode("ascii")


def build_zero_capital_snapshot(
    txs,
    wallet_state,
    config=None,
    *,
    now_ms: int,
) -> dict:
    """Build a tamper-evident, viewer-safe JSON snapshot for the zero-capital orchestrator."""
    with localcontext(_CTX):
        now = _now(now_ms)
        cfg = _parse_config(config)
        wallet = _parse_wallet(wallet_state, now, cfg.max_telemetry_age_ms)
        parsed_txs = _parse_txs(txs, now)
        breaker = _evaluate_breaker(parsed_txs, wallet, cfg, now)
        attribution = _compute_attribution(parsed_txs, wallet, cfg, now)

        warnings: list[str] = list(breaker.warnings)
        if attribution.budget_check.mismatch_detected:
            warnings.append("BUDGET_MISMATCH_DAILY_GAS_BELOW_PRIORITY_CAP")
        if attribution.budget_check.per_tx_cap_exceeds_daily_gas_usd:
            warnings.append("PER_TX_PRIORITY_CAP_EXCEEDS_DAILY_GAS_BUDGET")
        if not attribution.budget_check.usable_wallet_covers_daily_gas_budget:
            warnings.append("USABLE_GAS_WALLET_BELOW_DAILY_GAS_BUDGET")
        if attribution.runway.runway_alert in {
            "CRITICAL_FLOOR_BREACHED",
            "CRITICAL_AT_FLOOR",
            "CRITICAL_LOW_RUNWAY",
            "WARN_LOW_RUNWAY",
        }:
            warnings.append(f"GAS_RUNWAY_{attribution.runway.runway_alert}")

        snapshot = {
            "schema": SCHEMA,
            "now_ms": now,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "three_plane_isolated": THREE_PLANE_ISOLATED,
            "summary": {
                "breaker_state": breaker.state,
                "can_broadcast": breaker.can_broadcast,
                "halt_recommended": breaker.halt_recommended,
                "cooldown_recommended": breaker.cooldown_recommended,
                "recommended_action": breaker.recommended_action,
                "hard_halt_triggers": list(breaker.hard_halt_triggers),
                "rolling_triggers": list(breaker.rolling_triggers),
                "tx_count_window": breaker.window_tx_count,
                "landed_count_window": breaker.landed_count,
                "reverted_competed_count_window": breaker.reverted_competed_count,
                "consecutive_reverts": breaker.consecutive_reverts,
                "win_rate": _text(attribution.totals.win_rate),
                "revert_rate": _text(attribution.totals.revert_rate),
                "gross_profit_usd": _text(attribution.totals.gross_profit_usd),
                "base_gas_usd": _text(attribution.totals.base_gas_usd),
                "priority_bid_usd": _text(attribution.totals.priority_bid_usd),
                "revert_gas_usd": _text(attribution.totals.revert_gas_usd),
                "total_gas_spent_usd": _text(attribution.totals.total_gas_spent_usd),
                "net_profit_usd": _text(attribution.totals.net_profit_usd),
                "gas_roi": (
                    None if attribution.totals.gas_roi is None else _text(attribution.totals.gas_roi)
                ),
                "gas_wallet_hype": _text(wallet.gas_wallet_hype),
                "usable_runway_hours": (
                    None
                    if attribution.runway.usable_runway_hours is None
                    else _text(attribution.runway.usable_runway_hours)
                ),
                "runway_alert": attribution.runway.runway_alert,
                "budget_mismatch_detected": attribution.budget_check.mismatch_detected,
                "recommended_bid_share": _text(attribution.bid_calibration.recommended_bid_share),
                "conservation_ok": attribution.conservation_ok,
            },
            "wallet_telemetry": {
                "wallet_label": wallet.wallet_label,
                "rpc_endpoint_scrubbed": wallet.rpc_endpoint_scrubbed,
                "gas_wallet_hype": _text(wallet.gas_wallet_hype),
                "hype_price_usd": _text(wallet.hype_price_usd),
                "daily_gas_hype_spent": _text(wallet.daily_gas_hype_spent),
                "using_big_blocks": wallet.using_big_blocks,
                "timestamp_ms": wallet.timestamp_ms,
            },
            "breaker": _jsonable(breaker),
            "attribution": _jsonable(attribution),
            "warnings": warnings,
        }
        snapshot["content_sha256"] = sha256(_canonical(snapshot)).hexdigest()
        return snapshot


def verify_zero_capital_snapshot(snapshot: object) -> bool:
    """Return True only for an untampered snapshot carrying all Lane A safety invariants."""
    if not isinstance(snapshot, Mapping) or snapshot.get("schema") != SCHEMA:
        return False
    if (
        snapshot.get("paper_shadow_only") is not True
        or snapshot.get("live_order_capable") is not False
        or snapshot.get("three_plane_isolated") is not True
    ):
        return False
    body = dict(snapshot)
    digest = body.pop("content_sha256", None)
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return False
    try:
        expected = sha256(_canonical(body)).hexdigest()
    except (TypeError, ValueError, RecursionError):
        return False
    return hmac.compare_digest(digest, expected)


def zero_cap_digest_series(frames: Sequence, config=None) -> list[int]:
    """Emit one causal snapshot digest per frame using strictly frames [0..i].

    Each frame is a mapping with ``now_ms``, ``wallet_state``, and ``txs`` (newly
    observed transactions arriving at that step). Invalid, corrupt, stale, or
    out-of-order frames emit ``0`` and leave causal history untouched. Forbidden
    Three-Plane Isolation keys always raise ``ThreePlaneIsolationError``.
    """
    with localcontext(_CTX):
        cfg = _parse_config(config)
        digests: list[int] = []
        history: list[_Tx] = []
        watermark = -1
        for frame in frames:
            _refuse_forbidden_keys(frame)
            if not isinstance(frame, Mapping):
                digests.append(0)
                continue
            try:
                frame_now = _now(frame.get("now_ms"))
                if frame_now < watermark:
                    raise ValueError("frames must be in non-decreasing timestamp order")
                wallet = _parse_wallet(frame.get("wallet_state"), frame_now, cfg.max_telemetry_age_ms)
                new_txs = _parse_txs(frame.get("txs", ()), frame_now)
                combined = history + new_txs
                # Build snapshot strictly from causal prefix [0..i]
                breaker = _evaluate_breaker(combined, wallet, cfg, frame_now)
                attribution = _compute_attribution(combined, wallet, cfg, frame_now)
                payload = {
                    "schema": SCHEMA,
                    "now_ms": frame_now,
                    "breaker": _jsonable(breaker),
                    "attribution": _jsonable(attribution),
                }
                digest = int(sha256(_canonical(payload)).hexdigest(), 16)
            except ThreePlaneIsolationError:
                raise
            except (ValueError, ArithmeticError):
                digests.append(0)
                continue
            history = combined
            watermark = frame_now
            digests.append(digest)
        return digests


# --------------------------------------------------------------------------- CLI


def _atomic_write(path: Path, data: bytes) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _sample(now_ms: int) -> dict:
    wallet = GasWalletState(
        gas_wallet_hype=Decimal("1.50"),
        hype_price_usd=Decimal("25.00"),
        daily_gas_hype_spent=Decimal("0.045"),
        using_big_blocks=False,
        timestamp_ms=now_ms - 1_500,
        wallet_label="hyperevm_hot_gas_01",
        rpc_endpoint="https://rpc.hyperevm.example/v2/SAMPLE_KEY_REDACTED_TEST?api-key=SAMPLE_QUERY_TOKEN",
    )
    txs = [
        TxOutcome(
            tx_hash_redacted="tx-dex-001",
            venue="hyperevm_kittenswap",
            strategy="DEX_ARB",
            status="REVERTED_COMPETED",
            gross_profit_usd=Decimal("0"),
            gas_cost_usd=Decimal("0.0020"),
            priority_bid_usd=Decimal("0.0010"),
            gas_hype=Decimal("0.00012"),
            block_lag_ms=320,
            timestamp_ms=now_ms - 900_000,
        ),
        TxOutcome(
            tx_hash_redacted="tx-dex-002",
            venue="hyperevm_kittenswap",
            strategy="DEX_ARB",
            status="REVERTED_COMPETED",
            gross_profit_usd=Decimal("0"),
            gas_cost_usd=Decimal("0.0020"),
            priority_bid_usd=Decimal("0.0010"),
            gas_hype=Decimal("0.00012"),
            block_lag_ms=340,
            timestamp_ms=now_ms - 840_000,
        ),
        TxOutcome(
            tx_hash_redacted="tx-dex-003",
            venue="hyperevm_kittenswap",
            strategy="DEX_ARB",
            status="REVERTED_COMPETED",
            gross_profit_usd=Decimal("0"),
            gas_cost_usd=Decimal("0.0020"),
            priority_bid_usd=Decimal("0.0010"),
            gas_hype=Decimal("0.00012"),
            block_lag_ms=310,
            timestamp_ms=now_ms - 780_000,
        ),
        TxOutcome(
            tx_hash_redacted="tx-dex-004",
            venue="hyperevm_kittenswap",
            strategy="DEX_ARB",
            status="REVERTED_COMPETED",
            gross_profit_usd=Decimal("0"),
            gas_cost_usd=Decimal("0.0020"),
            priority_bid_usd=Decimal("0.0010"),
            gas_hype=Decimal("0.00012"),
            block_lag_ms=295,
            timestamp_ms=now_ms - 720_000,
        ),
        TxOutcome(
            tx_hash_redacted="tx-woofi-005",
            venue="hyperevm_woofi",
            strategy="WOOFI_ARB",
            status="LANDED_PROFIT",
            gross_profit_usd=Decimal("4.2500"),
            gas_cost_usd=Decimal("0.0040"),
            priority_bid_usd=Decimal("1.2000"),
            gas_hype=Decimal("0.04816"),
            block_lag_ms=240,
            timestamp_ms=now_ms - 600_000,
        ),
        TxOutcome(
            tx_hash_redacted="tx-morpho-006",
            venue="hyperevm_morpho",
            strategy="MORPHO_LIQ",
            status="LANDED_PROFIT",
            gross_profit_usd=Decimal("18.5000"),
            gas_cost_usd=Decimal("0.0080"),
            priority_bid_usd=Decimal("5.5000"),
            gas_hype=Decimal("0.22032"),
            block_lag_ms=410,
            timestamp_ms=now_ms - 420_000,
        ),
        TxOutcome(
            tx_hash_redacted="tx-hlend-007",
            venue="hyperevm_hyperlend",
            strategy="HYPERLEND_LIQ",
            status="REVERTED_COMPETED",
            gross_profit_usd=Decimal("0"),
            gas_cost_usd=Decimal("0.0030"),
            priority_bid_usd=Decimal("0.0500"),
            gas_hype=Decimal("0.00212"),
            block_lag_ms=490,
            timestamp_ms=now_ms - 300_000,
        ),
        TxOutcome(
            tx_hash_redacted="tx-oev-008",
            venue="hyperevm_oev",
            strategy="OEV_BID",
            status="LANDED_PROFIT",
            gross_profit_usd=Decimal("12.0000"),
            gas_cost_usd=Decimal("0.0050"),
            priority_bid_usd=Decimal("3.6000"),
            gas_hype=Decimal("0.14420"),
            block_lag_ms=180,
            timestamp_ms=now_ms - 180_000,
        ),
        TxOutcome(
            tx_hash_redacted="tx-jito-009",
            venue="solana_jito",
            strategy="SOLANA_JITO",
            status="LANDED_PROFIT",
            gross_profit_usd=Decimal("2.1000"),
            gas_cost_usd=Decimal("0.0010"),
            priority_bid_usd=Decimal("0.3000"),
            gas_hype=Decimal("0"),
            block_lag_ms=115,
            timestamp_ms=now_ms - 60_000,
        ),
    ]
    return build_zero_capital_snapshot(txs, wallet, OrchestratorConfig(), now_ms=now_ms)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Write an offline zero-capital multi-venue orchestrator telemetry snapshot",
    )
    parser.add_argument("--offline-sample", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--now-ms", type=int, default=1_798_675_200_000)
    args = parser.parse_args(argv)
    snapshot = _sample(args.now_ms)
    _atomic_write(args.out, _canonical(snapshot) + b"\n")
    print(json.dumps({
        "out": str(args.out),
        "content_sha256": snapshot["content_sha256"],
        "breaker_state": snapshot["summary"]["breaker_state"],
        "net_profit_usd": snapshot["summary"]["net_profit_usd"],
        "budget_mismatch_detected": snapshot["summary"]["budget_mismatch_detected"],
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
