"""Offline Quiet-Day Structural Cashflow Extraction Suite (Wave 14-B, Lane A).

Paper/shadow research & simulation engine only (`PAPER_SHADOW_ONLY = True`,
`LIVE_ORDER_CAPABLE = False`). This module never imports `apex.live`, never
touches private keys or signing libraries, never performs network I/O, and
never reads wall-clock time.

Purpose
-------
Liquidation-only MEV books earn lumpy tail payouts during market cascades and
starve on quiet, low-volatility days. This module models four $0-collateral
structural cashflow extractors that harvest intraday 3-5% swings, permissionless
keeper triggers, linear-decay protocol fee auctions, and fixed-income parity
dislocations across low-gas L2s and DeFi primitives:

1. **Curve LlamaLend V1/V2 LLAMMA Soft-Liquidation & De-Liquidation Band Arb**
   (``evaluate_llamma_band_arb``):
   - Models internal LLAMMA band price ``p_band`` vs external AMM spot ``p_ext``
     in BOTH directions:
     * Downward ``soft_liquidation`` (``p_band < p_ext``):
       ``g = (p_ext - p_band) / p_band``
     * Upward ``de_liquidation`` (``p_band > p_ext``):
       ``g = (p_band - p_ext) / p_ext``
   - Solves exact concave optimal zero-collateral flash-loan size ``Q*``:
     ``Pi(Q) = (g - f_flash - f_llamma - f_amm) * Q - (k_imp / D_ext) * Q^2 - G_gas``
     ``Q_unc* = e * D_ext / (2 * k_imp)``, clamped to ``[0, min(band_liq, max_flash)]``.
   - Filters saturated Ethereum mainnet blue-chip vaults when net margin or net
     USD sits below an elevated competition hurdle, while prioritizing Arbitrum
     and long-tail vaults.

2. **Avantis (Base) Permissionless Perp Liquidation & TP/SL Keeper**
   (``evaluate_avantis_keeper``):
   - Enforces $0 keeper collateral and exact trigger predicates for
     ``liquidation``, ``take_profit``, and ``stop_loss`` across ``long``/``short``.
   - Computes exact payout:
     ``gross = dynamic_keeper_fee_usd + liquidation_bonus_usd``
     ``cost  = l2_gas_units * (l2_gas_price_gwei + priority_tip_gwei) * 1e-9 * eth_usd + l1_data_fee_eth * eth_usd``
     ``net   = gross - cost``

3. **Euler V2 FeeFlowController Linear-Decay Dutch Auction Sweeper**
   (``evaluate_euler_feeflow_auction``):
   - Exact linear decay price:
     ``P(t) = init_price_usd * max(0, 1 - (t - epoch_start_ms) / epoch_period_ms)``
   - Unwinds a multi-asset fee basket net of per-asset DEX fees & slippage,
     flash-loan fee on ``P(t)``, and gas:
     ``basket_net_usd = basket_gross_usd - dex_fee_usd - dex_slippage_usd - flash_fee_usd - gas_usd``
   - Computes exact hurdle-clearing price and timestamp ``t_clear``:
     ``P_clear = (basket_after_dex_usd - gas_usd - min_profit_usd) / (1 + f_flash)``
     ``t_clear = epoch_start_ms + epoch_period_ms * (1 - P_clear / init_price_usd)``
   - Executes strictly when ``basket_net_usd > P(t) + min_profit_usd``; refuses
     pre-clear auctions cleanly while reporting exact ``seconds_until_clear``.

4. **Pendle V2 PT/YT/SY Parity & Post-Maturity Sweep Arb**
   (``evaluate_pendle_parity_arb``):
   - Enforces exact accounting identity ``1 SY == 1 PT + 1 YT``:
     * Pre-maturity ``MINT_AND_SELL`` when ``PT + YT > 1 + costs``
     * Pre-maturity ``BUY_AND_BURN`` when ``PT + YT < 1 - costs``
     * Post-maturity ``POST_MATURITY_PT_SWEEP`` when ``now_ms >= maturity_ms``
       and ``PT < 1.00 - costs``
     * Exact closed-form no-arb parity band ``[S_lower, S_upper]``

5. **Unified Portfolio Aggregator, Causality Proof & Host-Path-Free CLI**:
   - ``evaluate_quiet_day_suite`` enforces exact 60-digit Decimal PnL
     conservation (``sum(gross) - sum(cost) == sum(net)``), computes per-vertical
     daily EV breakdown and diversification HHI, and seals ``report_sha256``
     verified in constant time by ``verify_quiet_day_report``.
   - ``prove_causality`` verifies ``prefix_sha256`` invariance under all 5
     counterfactual suffix mutations (truncate, shuffle, reverse, negate,
     perturb).
   - Atomic, host-path-free CLI:
     ``python -m apex.quiet_day_yield_extractors --offline-sample --out state/quiet_day_yield_extractors.json``
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import random
import re
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass
from decimal import (
    ROUND_CEILING,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from numbers import Integral
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any


# ---------------------------------------------------------------------------
# Module-level lane & safety boundaries
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
THREE_PLANE_ISOLATED = True
SCHEMA = "apex.quiet_day_yield_extractors.v1"

ACTION_EXECUTE = "EXECUTE"
ACTION_SKIP = "SKIP"

VERTICAL_LLAMMA = "llamma_band_arb"
VERTICAL_AVANTIS = "avantis_keeper"
VERTICAL_EULER = "euler_feeflow"
VERTICAL_PENDLE = "pendle_parity"
ALL_VERTICALS: tuple[str, ...] = (
    VERTICAL_LLAMMA,
    VERTICAL_AVANTIS,
    VERTICAL_EULER,
    VERTICAL_PENDLE,
)

LLAMMA_DIR_AUTO = "auto"
LLAMMA_DIR_SOFT_LIQ = "soft_liquidation"
LLAMMA_DIR_DE_LIQ = "de_liquidation"
LLAMMA_DIR_FLAT = "flat"

VAULT_TIER_BLUE_CHIP = "blue_chip"
VAULT_TIER_LONG_TAIL = "long_tail"

AVANTIS_JOB_LIQUIDATION = "liquidation"
AVANTIS_JOB_TP = "take_profit"
AVANTIS_JOB_SL = "stop_loss"

PENDLE_MODE_MINT_AND_SELL = "MINT_AND_SELL"
PENDLE_MODE_BUY_AND_BURN = "BUY_AND_BURN"
PENDLE_MODE_POST_MATURITY_SWEEP = "POST_MATURITY_PT_SWEEP"
PENDLE_MODE_NO_ARB_BAND = "NO_ARB_PARITY_BAND"
PENDLE_MODE_POST_MATURITY_NO_DISCOUNT = "POST_MATURITY_NO_DISCOUNT"

SAMPLE_NOW_MS = 1_795_737_600_000  # 2026-11-27T00:00:00Z
_MAX_EPOCH_MS = 253_402_300_799_999

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_BPS = _D("10000")
_GWEI_PER_ETH = _D("1000000000")
_MS_PER_SECOND = _D("1000")
_DAYS_PER_MONTH = _D("30")
_JSON_QUANTUM = _D("1e-18")

_CTX = Context(
    prec=60,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)
_JSON_CTX = Context(
    prec=80,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,96}$")
_HEX64_RE = re.compile(r"(?<![0-9a-fA-F])0x[a-fA-F0-9]{64}(?![0-9a-fA-F])")
_ADDRESS_RE = re.compile(r"(?<![0-9a-fA-F])0x[a-fA-F0-9]{40}(?![0-9a-fA-F])")
_URL_RE = re.compile(r"(?i)\b(https?|wss?)://([^/\s'\"`<>)]+)([^\s'\"`<>)]*)")
_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:\\[^\s'\"`<>|]+")
_POSIX_HOST_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])/(?:Users|home|root|tmp|var|etc|opt|mnt|Volumes|private)/[^\s'\"`<>|]+"
)

_FORBIDDEN_KEYS: frozenset[str] = frozenset({
    "apikey", "apisecret", "accesstoken", "accesskey", "authorization", "authtoken",
    "bearertoken", "clientsecret", "credential", "credentials", "deployerkey",
    "hlmainnetagentkey", "hltestnetkey", "mnemonic", "operatorkey", "passphrase",
    "password", "privatekey", "refreshtoken", "secret", "secretkey", "seedphrase",
    "signingkey", "solverkey", "token", "walletkey", "walletprivatekey",
    "customerid", "customer", "customers", "customeremail", "customerwallet",
    "customerorders", "email", "emailaddress", "phone", "phonenumber",
    "fullname", "firstname", "lastname", "ssn", "taxid", "passport", "kyc", "pii",
})
_FORBIDDEN_PREFIXES: tuple[str, ...] = ("customer",)

CHAIN_PRIORITY_MULTIPLIERS: Mapping[str, Decimal] = {
    "arbitrum": _D("1.35"),
    "base": _D("1.25"),
    "optimism": _D("1.15"),
    "fraxtal": _D("1.15"),
    "mantle": _D("1.10"),
    "hyperevm": _D("1.25"),
    "ethereum": _D("0.75"),
}

__all__ = [
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "EXECUTION_MODE",
    "THREE_PLANE_ISOLATED",
    "SCHEMA",
    "ACTION_EXECUTE",
    "ACTION_SKIP",
    "VERTICAL_LLAMMA",
    "VERTICAL_AVANTIS",
    "VERTICAL_EULER",
    "VERTICAL_PENDLE",
    "ALL_VERTICALS",
    "LLAMMA_DIR_AUTO",
    "LLAMMA_DIR_SOFT_LIQ",
    "LLAMMA_DIR_DE_LIQ",
    "LLAMMA_DIR_FLAT",
    "VAULT_TIER_BLUE_CHIP",
    "VAULT_TIER_LONG_TAIL",
    "AVANTIS_JOB_LIQUIDATION",
    "AVANTIS_JOB_TP",
    "AVANTIS_JOB_SL",
    "PENDLE_MODE_MINT_AND_SELL",
    "PENDLE_MODE_BUY_AND_BURN",
    "PENDLE_MODE_POST_MATURITY_SWEEP",
    "PENDLE_MODE_NO_ARB_BAND",
    "PENDLE_MODE_POST_MATURITY_NO_DISCOUNT",
    "SAMPLE_NOW_MS",
    "CHAIN_PRIORITY_MULTIPLIERS",
    "ThreePlaneIsolationError",
    "LlammaBandConfig",
    "LlammaBandOpportunity",
    "LlammaBandResult",
    "AvantisKeeperConfig",
    "AvantisKeeperJob",
    "AvantisKeeperResult",
    "EulerFeeFlowConfig",
    "FeeBasketAsset",
    "EulerFeeFlowAuction",
    "EulerFeeFlowResult",
    "PendleParityConfig",
    "PendleParityOpportunity",
    "PendleParityResult",
    "QuietDaySuiteConfig",
    "QuietDaySnapshot",
    "redact_sensitive_str",
    "evaluate_llamma_band_arb",
    "evaluate_avantis_keeper",
    "evaluate_euler_feeflow_auction",
    "evaluate_pendle_parity_arb",
    "evaluate_quiet_day_suite",
    "verify_quiet_day_report",
    "sample_quiet_day_snapshot",
    "sample_causal_quiet_day_events",
    "causal_quiet_day_series",
    "prove_causality",
    "main",
]


class ThreePlaneIsolationError(ValueError):
    """Input contained forbidden secret, signing, or customer PII keys."""


# ---------------------------------------------------------------------------
# Strict fail-closed validation, redaction & canonical serialization helpers
# ---------------------------------------------------------------------------


def _strict_decimal(value: object, name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value, got {type(value).__name__}")
    if isinstance(value, Decimal):
        out = value
    elif isinstance(value, (int, float, str)):
        raw = str(value).strip()
        if not raw:
            raise ValueError(f"{name} must not be empty")
        try:
            with localcontext(_CTX):
                out = Decimal(raw)
        except InvalidOperation as exc:
            raise ValueError(f"{name} must be a finite numeric value") from exc
    else:
        raise ValueError(f"{name} must be a finite numeric value, got {type(value).__name__}")
    if not out.is_finite():
        raise ValueError(f"{name} must be finite (NaN/Inf rejected)")
    return out


def _strict_nonneg_decimal(value: object, name: str) -> Decimal:
    d = _strict_decimal(value, name)
    if d < _ZERO:
        raise ValueError(f"{name} must be non-negative, got {d}")
    return d


def _strict_pos_decimal(value: object, name: str) -> Decimal:
    d = _strict_decimal(value, name)
    if d <= _ZERO:
        raise ValueError(f"{name} must be strictly positive, got {d}")
    return d


def _strict_share(value: object, name: str) -> Decimal:
    d = _strict_decimal(value, name)
    if d < _ZERO or d > _ONE:
        raise ValueError(f"{name} must lie in [0, 1], got {d}")
    return d


def _strict_bps(value: object, name: str, *, strict_lt_100pct: bool = False) -> Decimal:
    d = _strict_nonneg_decimal(value, name)
    if strict_lt_100pct:
        if d >= _BPS:
            raise ValueError(f"{name} must be < 10000 bps, got {d}")
    elif d > _BPS:
        raise ValueError(f"{name} must be <= 10000 bps, got {d}")
    return d


def _strict_int(value: object, name: str, minimum: int = 0, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral):
        raise ValueError(f"{name} must be an integer")
    ival = int(value)
    if ival < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    if maximum is not None and ival > maximum:
        raise ValueError(f"{name} must be <= {maximum}")
    return ival


def _strict_bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a bool")
    return value


def _strict_identifier(value: object, name: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER_RE.match(value):
        raise ValueError(f"{name} must be a valid identifier [A-Za-z0-9_.:/-]{{1,96}}")
    return value


def _normalize_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _check_forbidden_keys(obj: object) -> None:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if isinstance(k, str):
                nk = _normalize_key(k)
                if nk in _FORBIDDEN_KEYS or any(nk.startswith(p) for p in _FORBIDDEN_PREFIXES):
                    raise ThreePlaneIsolationError(f"forbidden key rejected: {k!r}")
            _check_forbidden_keys(v)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _check_forbidden_keys(item)


def redact_sensitive_str(text: str) -> str:
    """Scrub 0x addresses, 0x64 hashes/keys, URL tokens, and host paths deterministically."""
    if not isinstance(text, str):
        raise ValueError("text must be a str")

    def _mask(match: re.Match[str], tag: str) -> str:
        digest = hashlib.sha256(match.group(0).lower().encode("ascii")).hexdigest()[:16]
        return f"[{tag}]-{digest}"

    def _mask_url(match: re.Match[str]) -> str:
        scheme = match.group(1).lower()
        host = match.group(2).split("@")[-1]
        return f"{scheme}://{host}/***"

    out = _URL_RE.sub(_mask_url, text)
    out = _WIN_PATH_RE.sub("[host-path-redacted]", out)
    out = _POSIX_HOST_PATH_RE.sub("[host-path-redacted]", out)
    out = _HEX64_RE.sub(lambda m: _mask(m, "redacted64"), out)
    out = _ADDRESS_RE.sub(lambda m: _mask(m, "redacted"), out)
    return out


def _format_decimal(value: Decimal) -> str:
    if not value.is_finite():
        raise ValueError("cannot serialize non-finite Decimal")
    with localcontext(_JSON_CTX):
        q = value.quantize(_JSON_QUANTUM, rounding=ROUND_HALF_EVEN)
        normalized = q.normalize()
        if normalized == _ZERO:
            return "0"
        text = format(normalized, "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return text


def _quant_usd(value: Decimal) -> Decimal:
    """Quantize USD monetary amounts to 18-decimal wei-USD for exact additive conservation."""
    with localcontext(_CTX):
        q = value.quantize(_JSON_QUANTUM, rounding=ROUND_HALF_EVEN)
        return _ZERO if q == _ZERO else q


def _json_value(obj: object) -> Any:
    if obj is None or isinstance(obj, (bool, int)):
        return obj
    if isinstance(obj, Decimal):
        return _format_decimal(obj)
    if isinstance(obj, str):
        return redact_sensitive_str(obj)
    if isinstance(obj, Mapping):
        _check_forbidden_keys(obj)
        return {str(k): _json_value(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_json_value(x) for x in obj]
    if hasattr(obj, "__dataclass_fields__"):
        return _json_value(asdict(obj))
    raise TypeError(f"unsupported canonical JSON type: {type(obj).__name__}")


def _canonical_bytes(payload: object) -> bytes:
    cleaned = _json_value(payload)
    return json.dumps(cleaned, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _sha256_canonical(payload: object) -> str:
    return hashlib.sha256(_canonical_bytes(payload)).hexdigest()


def _check_telemetry_freshness(
    timestamp_ms: int,
    now_ms: int | None,
    max_age_ms: int,
) -> tuple[int | None, str | None]:
    """Return ``(age_ms, skip_reason)`` for fail-closed staleness / future-clock guards."""
    if now_ms is None:
        return None, None
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    if timestamp_ms > now:
        return timestamp_ms - now, "FUTURE_TELEMETRY"
    age = now - timestamp_ms
    if age > max_age_ms:
        return age, "STALE_TELEMETRY"
    return age, None


# ---------------------------------------------------------------------------
# Vertical 1: Curve LlamaLend V1/V2 LLAMMA Soft-Liquidation Band Arb
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LlammaBandConfig:
    """Configuration & competition hurdles for Curve LlamaLend V1/V2 LLAMMA arb."""

    min_net_profit_usd: Decimal = _D("2.00")
    min_net_margin_bps: Decimal = _D("5.0")
    saturated_mainnet_bluechip_min_profit_usd: Decimal = _D("25.00")
    saturated_mainnet_bluechip_min_margin_bps: Decimal = _D("25.0")
    max_telemetry_age_ms: int = 30_000
    long_tail_priority_multiplier: Decimal = _D("1.30")
    blue_chip_priority_multiplier: Decimal = _D("0.85")

    def __post_init__(self) -> None:
        object.__setattr__(self, "min_net_profit_usd", _strict_pos_decimal(self.min_net_profit_usd, "min_net_profit_usd"))
        object.__setattr__(self, "min_net_margin_bps", _strict_nonneg_decimal(self.min_net_margin_bps, "min_net_margin_bps"))
        object.__setattr__(
            self,
            "saturated_mainnet_bluechip_min_profit_usd",
            _strict_pos_decimal(
                self.saturated_mainnet_bluechip_min_profit_usd,
                "saturated_mainnet_bluechip_min_profit_usd",
            ),
        )
        object.__setattr__(
            self,
            "saturated_mainnet_bluechip_min_margin_bps",
            _strict_nonneg_decimal(
                self.saturated_mainnet_bluechip_min_margin_bps,
                "saturated_mainnet_bluechip_min_margin_bps",
            ),
        )
        object.__setattr__(self, "max_telemetry_age_ms", _strict_int(self.max_telemetry_age_ms, "max_telemetry_age_ms", 0))
        object.__setattr__(
            self,
            "long_tail_priority_multiplier",
            _strict_pos_decimal(self.long_tail_priority_multiplier, "long_tail_priority_multiplier"),
        )
        object.__setattr__(
            self,
            "blue_chip_priority_multiplier",
            _strict_pos_decimal(self.blue_chip_priority_multiplier, "blue_chip_priority_multiplier"),
        )


@dataclass(frozen=True)
class LlammaBandOpportunity:
    """Curve LlamaLend V1/V2 LLAMMA internal-band vs external-AMM dislocation."""

    opportunity_id: str
    chain: str
    vault_id: str
    collateral_symbol: str
    llamma_version: str  # "v1" or "v2"
    vault_tier: str  # "blue_chip" or "long_tail"
    llamma_band_price_usd: Decimal
    external_amm_price_usd: Decimal
    band_liquidity_usd: Decimal
    external_amm_liquidity_usd: Decimal
    max_flash_loan_usd: Decimal
    gas_cost_usd: Decimal
    flash_loan_source: str = "balancer_zero_bp"
    flash_loan_fee_bps: Decimal = _ZERO
    llamma_fee_bps: Decimal = _D("6")
    external_amm_fee_bps: Decimal = _D("5")
    impact_coefficient: Decimal = _ONE
    direction: str = LLAMMA_DIR_AUTO
    saturated_mev_competition: bool | None = None
    capture_probability: Decimal = _D("0.75")
    expected_daily_triggers: Decimal = _D("4")
    timestamp_ms: int = SAMPLE_NOW_MS

    def __post_init__(self) -> None:
        oid = _strict_identifier(self.opportunity_id, "opportunity_id")
        chain = _strict_identifier(self.chain, "chain").lower()
        vault_id = _strict_identifier(self.vault_id, "vault_id")
        col_sym = _strict_identifier(self.collateral_symbol, "collateral_symbol")
        ver = _strict_identifier(self.llamma_version, "llamma_version").lower()
        if ver not in {"v1", "v2"}:
            raise ValueError("llamma_version must be 'v1' or 'v2'")
        tier = _strict_identifier(self.vault_tier, "vault_tier").lower()
        if tier not in {VAULT_TIER_BLUE_CHIP, VAULT_TIER_LONG_TAIL}:
            raise ValueError(f"vault_tier must be '{VAULT_TIER_BLUE_CHIP}' or '{VAULT_TIER_LONG_TAIL}'")
        direction = _strict_identifier(self.direction, "direction").lower()
        if direction not in {LLAMMA_DIR_AUTO, LLAMMA_DIR_SOFT_LIQ, LLAMMA_DIR_DE_LIQ}:
            raise ValueError("direction must be 'auto', 'soft_liquidation', or 'de_liquidation'")
        fl_src = _strict_identifier(self.flash_loan_source, "flash_loan_source").lower()

        p_band = _strict_pos_decimal(self.llamma_band_price_usd, "llamma_band_price_usd")
        p_ext = _strict_pos_decimal(self.external_amm_price_usd, "external_amm_price_usd")
        band_liq = _strict_nonneg_decimal(self.band_liquidity_usd, "band_liquidity_usd")
        ext_liq = _strict_pos_decimal(self.external_amm_liquidity_usd, "external_amm_liquidity_usd")
        max_fl = _strict_nonneg_decimal(self.max_flash_loan_usd, "max_flash_loan_usd")
        gas = _strict_nonneg_decimal(self.gas_cost_usd, "gas_cost_usd")
        fl_bps = _strict_bps(self.flash_loan_fee_bps, "flash_loan_fee_bps", strict_lt_100pct=True)
        llamma_bps = _strict_bps(self.llamma_fee_bps, "llamma_fee_bps", strict_lt_100pct=True)
        amm_bps = _strict_bps(self.external_amm_fee_bps, "external_amm_fee_bps", strict_lt_100pct=True)
        k_imp = _strict_pos_decimal(self.impact_coefficient, "impact_coefficient")
        cap_p = _strict_share(self.capture_probability, "capture_probability")
        triggers = _strict_nonneg_decimal(self.expected_daily_triggers, "expected_daily_triggers")
        ts = _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS)

        if self.saturated_mev_competition is None:
            sat = (chain == "ethereum" and tier == VAULT_TIER_BLUE_CHIP)
        else:
            sat = _strict_bool(self.saturated_mev_competition, "saturated_mev_competition")

        object.__setattr__(self, "opportunity_id", oid)
        object.__setattr__(self, "chain", chain)
        object.__setattr__(self, "vault_id", vault_id)
        object.__setattr__(self, "collateral_symbol", col_sym)
        object.__setattr__(self, "llamma_version", ver)
        object.__setattr__(self, "vault_tier", tier)
        object.__setattr__(self, "llamma_band_price_usd", p_band)
        object.__setattr__(self, "external_amm_price_usd", p_ext)
        object.__setattr__(self, "band_liquidity_usd", band_liq)
        object.__setattr__(self, "external_amm_liquidity_usd", ext_liq)
        object.__setattr__(self, "max_flash_loan_usd", max_fl)
        object.__setattr__(self, "gas_cost_usd", gas)
        object.__setattr__(self, "flash_loan_source", fl_src)
        object.__setattr__(self, "flash_loan_fee_bps", fl_bps)
        object.__setattr__(self, "llamma_fee_bps", llamma_bps)
        object.__setattr__(self, "external_amm_fee_bps", amm_bps)
        object.__setattr__(self, "impact_coefficient", k_imp)
        object.__setattr__(self, "direction", direction)
        object.__setattr__(self, "saturated_mev_competition", sat)
        object.__setattr__(self, "capture_probability", cap_p)
        object.__setattr__(self, "expected_daily_triggers", triggers)
        object.__setattr__(self, "timestamp_ms", ts)


@dataclass(frozen=True)
class LlammaBandResult:
    """Exact Decimal evaluation output for a LlamaLend LLAMMA band arb."""

    vertical: str
    opportunity_id: str
    chain: str
    vault_id: str
    collateral_symbol: str
    llamma_version: str
    vault_tier: str
    saturated_mainnet_bluechip: bool
    direction: str
    action: str
    executable: bool
    skip_reason: str | None
    zero_collateral_required: bool
    flash_loan_source: str
    gross_spread_bps: Decimal
    total_fee_bps: Decimal
    net_linear_edge_bps: Decimal
    unconstrained_optimal_size_usd: Decimal
    optimal_flash_loan_usd: Decimal
    gross_profit_usd: Decimal
    flash_loan_fee_usd: Decimal
    llamma_fee_usd: Decimal
    external_amm_fee_usd: Decimal
    price_impact_usd: Decimal
    gas_cost_usd: Decimal
    total_cost_usd: Decimal
    raw_net_profit_usd: Decimal
    executable_gross_usd: Decimal
    executable_cost_usd: Decimal
    executable_net_profit_usd: Decimal
    net_margin_bps: Decimal
    applied_min_profit_usd: Decimal
    applied_min_margin_bps: Decimal
    capture_probability: Decimal
    expected_net_profit_usd: Decimal
    expected_daily_triggers: Decimal
    daily_expected_net_usd: Decimal
    priority_score: Decimal
    telemetry_age_ms: int | None


def _coerce_llamma(raw: LlammaBandOpportunity | Mapping[str, Any]) -> LlammaBandOpportunity:
    if isinstance(raw, LlammaBandOpportunity):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        return LlammaBandOpportunity(**raw)
    raise ValueError(f"unsupported LLAMMA opportunity type: {type(raw).__name__}")


def evaluate_llamma_band_arb(
    opportunity: LlammaBandOpportunity | Mapping[str, Any],
    *,
    config: LlammaBandConfig | None = None,
    now_ms: int | None = None,
) -> LlammaBandResult:
    """Evaluate Curve LlamaLend V1/V2 LLAMMA soft-liq / de-liq band arbitrage."""
    opp = _coerce_llamma(opportunity)
    cfg = config if config is not None else LlammaBandConfig()
    if not isinstance(cfg, LlammaBandConfig):
        raise ValueError("config must be a LlammaBandConfig instance")

    is_sat_bluechip = bool(opp.saturated_mev_competition)
    hurdle_usd = (
        cfg.saturated_mainnet_bluechip_min_profit_usd
        if is_sat_bluechip
        else cfg.min_net_profit_usd
    )
    hurdle_bps = (
        cfg.saturated_mainnet_bluechip_min_margin_bps
        if is_sat_bluechip
        else cfg.min_net_margin_bps
    )

    def _skip_zero(direction_label: str, reason: str, age: int | None) -> LlammaBandResult:
        return LlammaBandResult(
            vertical=VERTICAL_LLAMMA,
            opportunity_id=opp.opportunity_id,
            chain=opp.chain,
            vault_id=opp.vault_id,
            collateral_symbol=opp.collateral_symbol,
            llamma_version=opp.llamma_version,
            vault_tier=opp.vault_tier,
            saturated_mainnet_bluechip=is_sat_bluechip,
            direction=direction_label,
            action=ACTION_SKIP,
            executable=False,
            skip_reason=reason,
            zero_collateral_required=True,
            flash_loan_source=opp.flash_loan_source,
            gross_spread_bps=_ZERO,
            total_fee_bps=_ZERO,
            net_linear_edge_bps=_ZERO,
            unconstrained_optimal_size_usd=_ZERO,
            optimal_flash_loan_usd=_ZERO,
            gross_profit_usd=_ZERO,
            flash_loan_fee_usd=_ZERO,
            llamma_fee_usd=_ZERO,
            external_amm_fee_usd=_ZERO,
            price_impact_usd=_ZERO,
            gas_cost_usd=_ZERO,
            total_cost_usd=_ZERO,
            raw_net_profit_usd=_ZERO,
            executable_gross_usd=_ZERO,
            executable_cost_usd=_ZERO,
            executable_net_profit_usd=_ZERO,
            net_margin_bps=_ZERO,
            applied_min_profit_usd=hurdle_usd,
            applied_min_margin_bps=hurdle_bps,
            capture_probability=opp.capture_probability,
            expected_net_profit_usd=_ZERO,
            expected_daily_triggers=opp.expected_daily_triggers,
            daily_expected_net_usd=_ZERO,
            priority_score=_ZERO,
            telemetry_age_ms=age,
        )

    age_ms, stale_reason = _check_telemetry_freshness(opp.timestamp_ms, now_ms, cfg.max_telemetry_age_ms)
    if stale_reason is not None:
        return _skip_zero(opp.direction, stale_reason, age_ms)

    with localcontext(_CTX):
        if opp.llamma_band_price_usd < opp.external_amm_price_usd:
            inferred_dir = LLAMMA_DIR_SOFT_LIQ
            gross_spread = (opp.external_amm_price_usd - opp.llamma_band_price_usd) / opp.llamma_band_price_usd
        elif opp.llamma_band_price_usd > opp.external_amm_price_usd:
            inferred_dir = LLAMMA_DIR_DE_LIQ
            gross_spread = (opp.llamma_band_price_usd - opp.external_amm_price_usd) / opp.external_amm_price_usd
        else:
            return _skip_zero(LLAMMA_DIR_FLAT, "NO_BAND_DISLOCATION", age_ms)

        if opp.direction != LLAMMA_DIR_AUTO and opp.direction != inferred_dir:
            return _skip_zero(inferred_dir, "DIRECTION_PRICE_MISMATCH", age_ms)

        f_flash = opp.flash_loan_fee_bps / _BPS
        f_llamma = opp.llamma_fee_bps / _BPS
        f_amm = opp.external_amm_fee_bps / _BPS
        total_fee_rate = f_flash + f_llamma + f_amm
        net_linear_edge = gross_spread - total_fee_rate

        gross_spread_bps = gross_spread * _BPS
        total_fee_bps = total_fee_rate * _BPS
        net_linear_edge_bps = net_linear_edge * _BPS

        max_size = min(opp.band_liquidity_usd, opp.max_flash_loan_usd)
        if net_linear_edge <= _ZERO or max_size <= _ZERO:
            reason = "INSUFFICIENT_BAND_LIQUIDITY" if max_size <= _ZERO else "FEES_EXCEED_BAND_DISLOCATION"
            return LlammaBandResult(
                vertical=VERTICAL_LLAMMA,
                opportunity_id=opp.opportunity_id,
                chain=opp.chain,
                vault_id=opp.vault_id,
                collateral_symbol=opp.collateral_symbol,
                llamma_version=opp.llamma_version,
                vault_tier=opp.vault_tier,
                saturated_mainnet_bluechip=is_sat_bluechip,
                direction=inferred_dir,
                action=ACTION_SKIP,
                executable=False,
                skip_reason=reason,
                zero_collateral_required=True,
                flash_loan_source=opp.flash_loan_source,
                gross_spread_bps=gross_spread_bps,
                total_fee_bps=total_fee_bps,
                net_linear_edge_bps=net_linear_edge_bps,
                unconstrained_optimal_size_usd=_ZERO,
                optimal_flash_loan_usd=_ZERO,
                gross_profit_usd=_ZERO,
                flash_loan_fee_usd=_ZERO,
                llamma_fee_usd=_ZERO,
                external_amm_fee_usd=_ZERO,
                price_impact_usd=_ZERO,
                gas_cost_usd=opp.gas_cost_usd,
                total_cost_usd=opp.gas_cost_usd,
                raw_net_profit_usd=-opp.gas_cost_usd,
                executable_gross_usd=_ZERO,
                executable_cost_usd=_ZERO,
                executable_net_profit_usd=_ZERO,
                net_margin_bps=_ZERO,
                applied_min_profit_usd=hurdle_usd,
                applied_min_margin_bps=hurdle_bps,
                capture_probability=opp.capture_probability,
                expected_net_profit_usd=_ZERO,
                expected_daily_triggers=opp.expected_daily_triggers,
                daily_expected_net_usd=_ZERO,
                priority_score=_ZERO,
                telemetry_age_ms=age_ms,
            )

        q_unconstrained = (net_linear_edge * opp.external_amm_liquidity_usd) / (_TWO * opp.impact_coefficient)
        q_opt = min(q_unconstrained, max_size)

        gross_profit = _quant_usd(gross_spread * q_opt)
        flash_fee_usd = _quant_usd(f_flash * q_opt)
        llamma_fee_usd = _quant_usd(f_llamma * q_opt)
        amm_fee_usd = _quant_usd(f_amm * q_opt)
        price_impact_usd = _quant_usd(opp.impact_coefficient * (q_opt * q_opt) / opp.external_amm_liquidity_usd)
        gas_usd = _quant_usd(opp.gas_cost_usd)
        total_cost = flash_fee_usd + llamma_fee_usd + amm_fee_usd + price_impact_usd + gas_usd
        raw_net = gross_profit - total_cost
        net_margin_bps = (raw_net / q_opt) * _BPS if q_opt > _ZERO else _ZERO

        skip_reason: str | None = None
        if raw_net <= _ZERO:
            skip_reason = "UNPROFITABLE_AFTER_IMPACT_AND_GAS"
        elif is_sat_bluechip and (raw_net < hurdle_usd or net_margin_bps < hurdle_bps):
            skip_reason = "SATURATED_MAINNET_BLUECHIP_BELOW_HURDLE"
        elif raw_net < hurdle_usd:
            skip_reason = "BELOW_MIN_NET_PROFIT_HURDLE"
        elif net_margin_bps < hurdle_bps:
            skip_reason = "BELOW_MIN_NET_MARGIN_HURDLE"

        executable = skip_reason is None
        action = ACTION_EXECUTE if executable else ACTION_SKIP
        exec_gross = gross_profit if executable else _ZERO
        exec_cost = total_cost if executable else _ZERO
        exec_net = raw_net if executable else _ZERO
        exp_net = exec_net * opp.capture_probability
        daily_ev = exp_net * opp.expected_daily_triggers

        chain_mult = CHAIN_PRIORITY_MULTIPLIERS.get(opp.chain, _ONE)
        tier_mult = (
            cfg.long_tail_priority_multiplier
            if opp.vault_tier == VAULT_TIER_LONG_TAIL
            else cfg.blue_chip_priority_multiplier
        )
        priority_score = (exp_net * chain_mult * tier_mult) if executable else _ZERO

    return LlammaBandResult(
        vertical=VERTICAL_LLAMMA,
        opportunity_id=opp.opportunity_id,
        chain=opp.chain,
        vault_id=opp.vault_id,
        collateral_symbol=opp.collateral_symbol,
        llamma_version=opp.llamma_version,
        vault_tier=opp.vault_tier,
        saturated_mainnet_bluechip=is_sat_bluechip,
        direction=inferred_dir,
        action=action,
        executable=executable,
        skip_reason=skip_reason,
        zero_collateral_required=True,
        flash_loan_source=opp.flash_loan_source,
        gross_spread_bps=gross_spread_bps,
        total_fee_bps=total_fee_bps,
        net_linear_edge_bps=net_linear_edge_bps,
        unconstrained_optimal_size_usd=q_unconstrained,
        optimal_flash_loan_usd=q_opt,
        gross_profit_usd=gross_profit,
        flash_loan_fee_usd=flash_fee_usd,
        llamma_fee_usd=llamma_fee_usd,
        external_amm_fee_usd=amm_fee_usd,
        price_impact_usd=price_impact_usd,
        gas_cost_usd=gas_usd,
        total_cost_usd=total_cost,
        raw_net_profit_usd=raw_net,
        executable_gross_usd=exec_gross,
        executable_cost_usd=exec_cost,
        executable_net_profit_usd=exec_net,
        net_margin_bps=net_margin_bps,
        applied_min_profit_usd=hurdle_usd,
        applied_min_margin_bps=hurdle_bps,
        capture_probability=opp.capture_probability,
        expected_net_profit_usd=exp_net,
        expected_daily_triggers=opp.expected_daily_triggers,
        daily_expected_net_usd=daily_ev,
        priority_score=priority_score,
        telemetry_age_ms=age_ms,
    )


# ---------------------------------------------------------------------------
# Vertical 2: Avantis (Base) Permissionless Perp Liquidation & TP/SL Keeper
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AvantisKeeperConfig:
    """Configuration for Avantis (Base) $0-collateral permissionless keeper."""

    min_net_profit_usd: Decimal = _D("0.25")
    min_gas_coverage_ratio: Decimal = _D("1.50")
    max_telemetry_age_ms: int = 30_000
    liquidation_priority_multiplier: Decimal = _D("1.25")
    tpsl_priority_multiplier: Decimal = _D("1.00")

    def __post_init__(self) -> None:
        object.__setattr__(self, "min_net_profit_usd", _strict_pos_decimal(self.min_net_profit_usd, "min_net_profit_usd"))
        cov = _strict_pos_decimal(self.min_gas_coverage_ratio, "min_gas_coverage_ratio")
        if cov < _ONE:
            raise ValueError("min_gas_coverage_ratio must be >= 1.0")
        object.__setattr__(self, "min_gas_coverage_ratio", cov)
        object.__setattr__(self, "max_telemetry_age_ms", _strict_int(self.max_telemetry_age_ms, "max_telemetry_age_ms", 0))
        object.__setattr__(
            self,
            "liquidation_priority_multiplier",
            _strict_pos_decimal(self.liquidation_priority_multiplier, "liquidation_priority_multiplier"),
        )
        object.__setattr__(
            self,
            "tpsl_priority_multiplier",
            _strict_pos_decimal(self.tpsl_priority_multiplier, "tpsl_priority_multiplier"),
        )


@dataclass(frozen=True)
class AvantisKeeperJob:
    """Avantis (Base) permissionless liquidation or TP/SL execution job."""

    job_id: str
    market: str
    job_type: str  # "liquidation", "take_profit", "stop_loss"
    side: str  # "long" or "short"
    collateral_usd: Decimal
    position_notional_usd: Decimal
    mark_price_usd: Decimal
    trigger_price_usd: Decimal
    dynamic_keeper_fee_usd: Decimal
    l2_gas_units: int
    l2_gas_price_gwei: Decimal
    l1_data_fee_eth: Decimal
    eth_price_usd: Decimal
    chain: str = "base"
    liquidation_penalty_bps: Decimal = _ZERO
    keeper_penalty_share: Decimal = _ZERO
    penalty_base: str = "collateral"  # "collateral" or "notional"
    priority_tip_gwei: Decimal = _ZERO
    keeper_collateral_required_usd: Decimal = _ZERO
    capture_probability: Decimal = _D("0.65")
    expected_daily_triggers: Decimal = _D("12")
    timestamp_ms: int = SAMPLE_NOW_MS

    def __post_init__(self) -> None:
        jid = _strict_identifier(self.job_id, "job_id")
        mkt = _strict_identifier(self.market, "market")
        chain = _strict_identifier(self.chain, "chain").lower()
        jtype = _strict_identifier(self.job_type, "job_type").lower()
        if jtype not in {AVANTIS_JOB_LIQUIDATION, AVANTIS_JOB_TP, AVANTIS_JOB_SL}:
            raise ValueError("job_type must be 'liquidation', 'take_profit', or 'stop_loss'")
        side = _strict_identifier(self.side, "side").lower()
        if side not in {"long", "short"}:
            raise ValueError("side must be 'long' or 'short'")
        pbase = _strict_identifier(self.penalty_base, "penalty_base").lower()
        if pbase not in {"collateral", "notional"}:
            raise ValueError("penalty_base must be 'collateral' or 'notional'")

        col_usd = _strict_pos_decimal(self.collateral_usd, "collateral_usd")
        notional = _strict_pos_decimal(self.position_notional_usd, "position_notional_usd")
        mark = _strict_pos_decimal(self.mark_price_usd, "mark_price_usd")
        trig = _strict_pos_decimal(self.trigger_price_usd, "trigger_price_usd")
        dyn_fee = _strict_nonneg_decimal(self.dynamic_keeper_fee_usd, "dynamic_keeper_fee_usd")
        gas_units = _strict_int(self.l2_gas_units, "l2_gas_units", 1)
        l2_gwei = _strict_nonneg_decimal(self.l2_gas_price_gwei, "l2_gas_price_gwei")
        tip_gwei = _strict_nonneg_decimal(self.priority_tip_gwei, "priority_tip_gwei")
        l1_eth = _strict_nonneg_decimal(self.l1_data_fee_eth, "l1_data_fee_eth")
        eth_usd = _strict_pos_decimal(self.eth_price_usd, "eth_price_usd")
        pen_bps = _strict_bps(self.liquidation_penalty_bps, "liquidation_penalty_bps")
        pen_share = _strict_share(self.keeper_penalty_share, "keeper_penalty_share")
        keeper_col = _strict_nonneg_decimal(self.keeper_collateral_required_usd, "keeper_collateral_required_usd")
        if keeper_col != _ZERO:
            raise ValueError("Avantis keeper must require $0 keeper collateral (keeper_collateral_required_usd == 0)")
        cap_p = _strict_share(self.capture_probability, "capture_probability")
        triggers = _strict_nonneg_decimal(self.expected_daily_triggers, "expected_daily_triggers")
        ts = _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS)

        object.__setattr__(self, "job_id", jid)
        object.__setattr__(self, "market", mkt)
        object.__setattr__(self, "chain", chain)
        object.__setattr__(self, "job_type", jtype)
        object.__setattr__(self, "side", side)
        object.__setattr__(self, "collateral_usd", col_usd)
        object.__setattr__(self, "position_notional_usd", notional)
        object.__setattr__(self, "mark_price_usd", mark)
        object.__setattr__(self, "trigger_price_usd", trig)
        object.__setattr__(self, "dynamic_keeper_fee_usd", dyn_fee)
        object.__setattr__(self, "l2_gas_units", gas_units)
        object.__setattr__(self, "l2_gas_price_gwei", l2_gwei)
        object.__setattr__(self, "priority_tip_gwei", tip_gwei)
        object.__setattr__(self, "l1_data_fee_eth", l1_eth)
        object.__setattr__(self, "eth_price_usd", eth_usd)
        object.__setattr__(self, "liquidation_penalty_bps", pen_bps)
        object.__setattr__(self, "keeper_penalty_share", pen_share)
        object.__setattr__(self, "penalty_base", pbase)
        object.__setattr__(self, "keeper_collateral_required_usd", keeper_col)
        object.__setattr__(self, "capture_probability", cap_p)
        object.__setattr__(self, "expected_daily_triggers", triggers)
        object.__setattr__(self, "timestamp_ms", ts)


@dataclass(frozen=True)
class AvantisKeeperResult:
    """Exact Decimal evaluation output for an Avantis (Base) keeper job."""

    vertical: str
    opportunity_id: str
    chain: str
    market: str
    job_type: str
    side: str
    triggered: bool
    action: str
    executable: bool
    skip_reason: str | None
    zero_collateral_required: bool
    dynamic_keeper_fee_usd: Decimal
    liquidation_bonus_usd: Decimal
    gross_profit_usd: Decimal
    l2_gas_eth: Decimal
    l2_gas_usd: Decimal
    l1_data_fee_eth: Decimal
    l1_data_fee_usd: Decimal
    total_cost_usd: Decimal
    raw_net_profit_usd: Decimal
    executable_gross_usd: Decimal
    executable_cost_usd: Decimal
    executable_net_profit_usd: Decimal
    gas_coverage_ratio: Decimal | None
    capture_probability: Decimal
    expected_net_profit_usd: Decimal
    expected_daily_triggers: Decimal
    daily_expected_net_usd: Decimal
    priority_score: Decimal
    telemetry_age_ms: int | None


def _coerce_avantis(raw: AvantisKeeperJob | Mapping[str, Any]) -> AvantisKeeperJob:
    if isinstance(raw, AvantisKeeperJob):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        return AvantisKeeperJob(**raw)
    raise ValueError(f"unsupported Avantis keeper job type: {type(raw).__name__}")


def _avantis_is_triggered(job: AvantisKeeperJob) -> bool:
    if job.job_type == AVANTIS_JOB_TP:
        return (
            job.mark_price_usd >= job.trigger_price_usd
            if job.side == "long"
            else job.mark_price_usd <= job.trigger_price_usd
        )
    # Both liquidation and stop_loss trigger on adverse move across trigger_price_usd.
    return (
        job.mark_price_usd <= job.trigger_price_usd
        if job.side == "long"
        else job.mark_price_usd >= job.trigger_price_usd
    )


def evaluate_avantis_keeper(
    job: AvantisKeeperJob | Mapping[str, Any],
    *,
    config: AvantisKeeperConfig | None = None,
    now_ms: int | None = None,
) -> AvantisKeeperResult:
    """Evaluate an Avantis (Base) $0-collateral liquidation / TP / SL keeper job."""
    j = _coerce_avantis(job)
    cfg = config if config is not None else AvantisKeeperConfig()
    if not isinstance(cfg, AvantisKeeperConfig):
        raise ValueError("config must be an AvantisKeeperConfig instance")

    def _skip_zero(triggered_flag: bool, reason: str, age: int | None) -> AvantisKeeperResult:
        return AvantisKeeperResult(
            vertical=VERTICAL_AVANTIS,
            opportunity_id=j.job_id,
            chain=j.chain,
            market=j.market,
            job_type=j.job_type,
            side=j.side,
            triggered=triggered_flag,
            action=ACTION_SKIP,
            executable=False,
            skip_reason=reason,
            zero_collateral_required=True,
            dynamic_keeper_fee_usd=_ZERO,
            liquidation_bonus_usd=_ZERO,
            gross_profit_usd=_ZERO,
            l2_gas_eth=_ZERO,
            l2_gas_usd=_ZERO,
            l1_data_fee_eth=_ZERO,
            l1_data_fee_usd=_ZERO,
            total_cost_usd=_ZERO,
            raw_net_profit_usd=_ZERO,
            executable_gross_usd=_ZERO,
            executable_cost_usd=_ZERO,
            executable_net_profit_usd=_ZERO,
            gas_coverage_ratio=None,
            capture_probability=j.capture_probability,
            expected_net_profit_usd=_ZERO,
            expected_daily_triggers=j.expected_daily_triggers,
            daily_expected_net_usd=_ZERO,
            priority_score=_ZERO,
            telemetry_age_ms=age,
        )

    age_ms, stale_reason = _check_telemetry_freshness(j.timestamp_ms, now_ms, cfg.max_telemetry_age_ms)
    if stale_reason is not None:
        return _skip_zero(False, stale_reason, age_ms)

    triggered = _avantis_is_triggered(j)
    if not triggered:
        return _skip_zero(False, "TRIGGER_NOT_MET", age_ms)

    with localcontext(_CTX):
        penalty_base_usd = j.collateral_usd if j.penalty_base == "collateral" else j.position_notional_usd
        dyn_fee_usd = _quant_usd(j.dynamic_keeper_fee_usd)
        liq_bonus_usd = (
            _quant_usd(penalty_base_usd * (j.liquidation_penalty_bps / _BPS) * j.keeper_penalty_share)
            if j.job_type == AVANTIS_JOB_LIQUIDATION
            else _ZERO
        )
        gross_profit = dyn_fee_usd + liq_bonus_usd

        effective_gwei = j.l2_gas_price_gwei + j.priority_tip_gwei
        l2_gas_eth = (_D(j.l2_gas_units) * effective_gwei) / _GWEI_PER_ETH
        l2_gas_usd = _quant_usd(l2_gas_eth * j.eth_price_usd)
        l1_data_fee_usd = _quant_usd(j.l1_data_fee_eth * j.eth_price_usd)
        total_cost = l2_gas_usd + l1_data_fee_usd
        raw_net = gross_profit - total_cost

        coverage: Decimal | None = (gross_profit / total_cost) if total_cost > _ZERO else None

        skip_reason: str | None = None
        if raw_net <= _ZERO:
            skip_reason = "GAS_AND_L1_FEE_EXCEED_PAYOUT"
        elif raw_net < cfg.min_net_profit_usd:
            skip_reason = "BELOW_MIN_NET_PROFIT_HURDLE"
        elif coverage is not None and coverage < cfg.min_gas_coverage_ratio:
            skip_reason = "BELOW_MIN_GAS_COVERAGE_RATIO"

        executable = skip_reason is None
        action = ACTION_EXECUTE if executable else ACTION_SKIP
        exec_gross = gross_profit if executable else _ZERO
        exec_cost = total_cost if executable else _ZERO
        exec_net = raw_net if executable else _ZERO
        exp_net = exec_net * j.capture_probability
        daily_ev = exp_net * j.expected_daily_triggers

        chain_mult = CHAIN_PRIORITY_MULTIPLIERS.get(j.chain, _ONE)
        job_mult = (
            cfg.liquidation_priority_multiplier
            if j.job_type == AVANTIS_JOB_LIQUIDATION
            else cfg.tpsl_priority_multiplier
        )
        priority_score = (exp_net * chain_mult * job_mult) if executable else _ZERO

    return AvantisKeeperResult(
        vertical=VERTICAL_AVANTIS,
        opportunity_id=j.job_id,
        chain=j.chain,
        market=j.market,
        job_type=j.job_type,
        side=j.side,
        triggered=True,
        action=action,
        executable=executable,
        skip_reason=skip_reason,
        zero_collateral_required=True,
        dynamic_keeper_fee_usd=dyn_fee_usd,
        liquidation_bonus_usd=liq_bonus_usd,
        gross_profit_usd=gross_profit,
        l2_gas_eth=l2_gas_eth,
        l2_gas_usd=l2_gas_usd,
        l1_data_fee_eth=j.l1_data_fee_eth,
        l1_data_fee_usd=l1_data_fee_usd,
        total_cost_usd=total_cost,
        raw_net_profit_usd=raw_net,
        executable_gross_usd=exec_gross,
        executable_cost_usd=exec_cost,
        executable_net_profit_usd=exec_net,
        gas_coverage_ratio=coverage,
        capture_probability=j.capture_probability,
        expected_net_profit_usd=exp_net,
        expected_daily_triggers=j.expected_daily_triggers,
        daily_expected_net_usd=daily_ev,
        priority_score=priority_score,
        telemetry_age_ms=age_ms,
    )


# ---------------------------------------------------------------------------
# Vertical 3: Euler V2 FeeFlowController Linear-Decay Dutch Auction Sweeper
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EulerFeeFlowConfig:
    """Configuration for Euler V2 FeeFlowController linear-decay auction sweeper."""

    default_min_profit_usd: Decimal = _D("5.00")
    max_telemetry_age_ms: int = 60_000
    priority_multiplier: Decimal = _D("1.15")

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "default_min_profit_usd",
            _strict_nonneg_decimal(self.default_min_profit_usd, "default_min_profit_usd"),
        )
        object.__setattr__(self, "max_telemetry_age_ms", _strict_int(self.max_telemetry_age_ms, "max_telemetry_age_ms", 0))
        object.__setattr__(
            self,
            "priority_multiplier",
            _strict_pos_decimal(self.priority_multiplier, "priority_multiplier"),
        )


@dataclass(frozen=True)
class FeeBasketAsset:
    """One accumulated fee-vault token inside an Euler V2 FeeFlow basket."""

    symbol: str
    amount: Decimal
    spot_price_usd: Decimal
    dex_fee_bps: Decimal = _D("5")
    dex_slippage_bps: Decimal = _D("10")

    def __post_init__(self) -> None:
        sym = _strict_identifier(self.symbol, "symbol")
        amt = _strict_nonneg_decimal(self.amount, "amount")
        px = _strict_pos_decimal(self.spot_price_usd, "spot_price_usd")
        fee_bps = _strict_bps(self.dex_fee_bps, "dex_fee_bps", strict_lt_100pct=True)
        slip_bps = _strict_bps(self.dex_slippage_bps, "dex_slippage_bps", strict_lt_100pct=True)
        if fee_bps + slip_bps >= _BPS:
            raise ValueError("dex_fee_bps + dex_slippage_bps must be < 10000 bps")
        object.__setattr__(self, "symbol", sym)
        object.__setattr__(self, "amount", amt)
        object.__setattr__(self, "spot_price_usd", px)
        object.__setattr__(self, "dex_fee_bps", fee_bps)
        object.__setattr__(self, "dex_slippage_bps", slip_bps)


@dataclass(frozen=True)
class EulerFeeFlowAuction:
    """Euler V2 FeeFlowController linear-decay Dutch auction state."""

    auction_id: str
    chain: str
    epoch_id: int
    epoch_start_ms: int
    epoch_period_ms: int
    init_price_usd: Decimal
    assets: tuple[FeeBasketAsset, ...]
    gas_cost_usd: Decimal
    flash_loan_fee_bps: Decimal = _ZERO
    min_profit_usd: Decimal | None = None
    capture_probability: Decimal = _D("0.55")
    expected_daily_triggers: Decimal = _D("0.5")
    timestamp_ms: int = SAMPLE_NOW_MS

    def __post_init__(self) -> None:
        aid = _strict_identifier(self.auction_id, "auction_id")
        chain = _strict_identifier(self.chain, "chain").lower()
        eid = _strict_int(self.epoch_id, "epoch_id", 0)
        start_ms = _strict_int(self.epoch_start_ms, "epoch_start_ms", 0, _MAX_EPOCH_MS)
        period_ms = _strict_int(self.epoch_period_ms, "epoch_period_ms", 1)
        init_px = _strict_pos_decimal(self.init_price_usd, "init_price_usd")
        gas = _strict_nonneg_decimal(self.gas_cost_usd, "gas_cost_usd")
        fl_bps = _strict_bps(self.flash_loan_fee_bps, "flash_loan_fee_bps", strict_lt_100pct=True)
        min_p = None if self.min_profit_usd is None else _strict_nonneg_decimal(self.min_profit_usd, "min_profit_usd")
        cap_p = _strict_share(self.capture_probability, "capture_probability")
        triggers = _strict_nonneg_decimal(self.expected_daily_triggers, "expected_daily_triggers")
        ts = _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS)

        if not isinstance(self.assets, Sequence) or isinstance(self.assets, (str, bytes)) or not self.assets:
            raise ValueError("assets must be a non-empty sequence of FeeBasketAsset")
        parsed_assets: list[FeeBasketAsset] = []
        for item in self.assets:
            if isinstance(item, FeeBasketAsset):
                parsed_assets.append(item)
            elif isinstance(item, Mapping):
                _check_forbidden_keys(item)
                parsed_assets.append(FeeBasketAsset(**item))
            else:
                raise ValueError(f"unsupported fee basket asset type: {type(item).__name__}")

        object.__setattr__(self, "auction_id", aid)
        object.__setattr__(self, "chain", chain)
        object.__setattr__(self, "epoch_id", eid)
        object.__setattr__(self, "epoch_start_ms", start_ms)
        object.__setattr__(self, "epoch_period_ms", period_ms)
        object.__setattr__(self, "init_price_usd", init_px)
        object.__setattr__(self, "assets", tuple(parsed_assets))
        object.__setattr__(self, "gas_cost_usd", gas)
        object.__setattr__(self, "flash_loan_fee_bps", fl_bps)
        object.__setattr__(self, "min_profit_usd", min_p)
        object.__setattr__(self, "capture_probability", cap_p)
        object.__setattr__(self, "expected_daily_triggers", triggers)
        object.__setattr__(self, "timestamp_ms", ts)


@dataclass(frozen=True)
class EulerFeeFlowResult:
    """Exact Decimal evaluation output for an Euler V2 FeeFlow Dutch auction."""

    vertical: str
    opportunity_id: str
    chain: str
    epoch_id: int
    asset_count: int
    action: str
    executable: bool
    pre_clear: bool
    clearing_possible: bool
    skip_reason: str | None
    zero_collateral_required: bool
    elapsed_ms: int
    epoch_period_ms: int
    decay_fraction_remaining: Decimal
    current_price_usd: Decimal
    clearing_price_usd: Decimal | None
    clearing_timestamp_exact_ms: Decimal | None
    clearing_timestamp_ms: int | None
    seconds_until_clear: Decimal | None
    basket_gross_usd: Decimal
    total_dex_fee_usd: Decimal
    total_dex_slippage_usd: Decimal
    basket_after_dex_usd: Decimal
    flash_loan_fee_usd: Decimal
    gas_cost_usd: Decimal
    basket_net_usd: Decimal
    min_profit_usd: Decimal
    gross_profit_usd: Decimal
    total_cost_usd: Decimal
    raw_net_profit_usd: Decimal
    executable_gross_usd: Decimal
    executable_cost_usd: Decimal
    executable_net_profit_usd: Decimal
    capture_probability: Decimal
    expected_net_profit_usd: Decimal
    expected_daily_triggers: Decimal
    daily_expected_net_usd: Decimal
    priority_score: Decimal
    telemetry_age_ms: int | None


def _coerce_euler(raw: EulerFeeFlowAuction | Mapping[str, Any]) -> EulerFeeFlowAuction:
    if isinstance(raw, EulerFeeFlowAuction):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        return EulerFeeFlowAuction(**raw)
    raise ValueError(f"unsupported Euler FeeFlow auction type: {type(raw).__name__}")


def evaluate_euler_feeflow_auction(
    auction: EulerFeeFlowAuction | Mapping[str, Any],
    *,
    config: EulerFeeFlowConfig | None = None,
    now_ms: int | None = None,
) -> EulerFeeFlowResult:
    """Evaluate Euler V2 FeeFlowController linear-decay Dutch auction at ``now_ms``.

    Linear decay price:
        ``P(t) = init_price_usd * max(0, 1 - elapsed_ms / epoch_period_ms)``
    Executes strictly when ``basket_net_usd > current_price_usd + min_profit_usd``.
    """
    auc = _coerce_euler(auction)
    cfg = config if config is not None else EulerFeeFlowConfig()
    if not isinstance(cfg, EulerFeeFlowConfig):
        raise ValueError("config must be an EulerFeeFlowConfig instance")

    eval_now = auc.timestamp_ms if now_ms is None else _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    min_profit = cfg.default_min_profit_usd if auc.min_profit_usd is None else auc.min_profit_usd

    def _skip_zero(reason: str, age: int | None, elapsed: int = 0) -> EulerFeeFlowResult:
        return EulerFeeFlowResult(
            vertical=VERTICAL_EULER,
            opportunity_id=auc.auction_id,
            chain=auc.chain,
            epoch_id=auc.epoch_id,
            asset_count=len(auc.assets),
            action=ACTION_SKIP,
            executable=False,
            pre_clear=False,
            clearing_possible=False,
            skip_reason=reason,
            zero_collateral_required=True,
            elapsed_ms=elapsed,
            epoch_period_ms=auc.epoch_period_ms,
            decay_fraction_remaining=_ZERO,
            current_price_usd=_ZERO,
            clearing_price_usd=None,
            clearing_timestamp_exact_ms=None,
            clearing_timestamp_ms=None,
            seconds_until_clear=None,
            basket_gross_usd=_ZERO,
            total_dex_fee_usd=_ZERO,
            total_dex_slippage_usd=_ZERO,
            basket_after_dex_usd=_ZERO,
            flash_loan_fee_usd=_ZERO,
            gas_cost_usd=_ZERO,
            basket_net_usd=_ZERO,
            min_profit_usd=min_profit,
            gross_profit_usd=_ZERO,
            total_cost_usd=_ZERO,
            raw_net_profit_usd=_ZERO,
            executable_gross_usd=_ZERO,
            executable_cost_usd=_ZERO,
            executable_net_profit_usd=_ZERO,
            capture_probability=auc.capture_probability,
            expected_net_profit_usd=_ZERO,
            expected_daily_triggers=auc.expected_daily_triggers,
            daily_expected_net_usd=_ZERO,
            priority_score=_ZERO,
            telemetry_age_ms=age,
        )

    age_ms, stale_reason = _check_telemetry_freshness(auc.timestamp_ms, now_ms, cfg.max_telemetry_age_ms)
    if stale_reason is not None:
        return _skip_zero(stale_reason, age_ms)

    if eval_now < auc.epoch_start_ms:
        return _skip_zero("AUCTION_EPOCH_NOT_STARTED", age_ms, elapsed=0)

    elapsed_ms = eval_now - auc.epoch_start_ms

    with localcontext(_CTX):
        period_d = _D(auc.epoch_period_ms)
        elapsed_d = _D(elapsed_ms)
        decay_rem = max(_ZERO, _ONE - (elapsed_d / period_d))
        current_price_exact = auc.init_price_usd * decay_rem
        current_price = _quant_usd(current_price_exact)

        basket_gross = _ZERO
        total_dex_fee = _ZERO
        total_dex_slip = _ZERO
        for asset in auc.assets:
            agross = _quant_usd(asset.amount * asset.spot_price_usd)
            afee = _quant_usd(agross * (asset.dex_fee_bps / _BPS))
            aslip = _quant_usd(agross * (asset.dex_slippage_bps / _BPS))
            basket_gross += agross
            total_dex_fee += afee
            total_dex_slip += aslip

        basket_after_dex = basket_gross - total_dex_fee - total_dex_slip
        f_flash = auc.flash_loan_fee_bps / _BPS
        flash_fee_usd = _quant_usd(f_flash * current_price)
        gas_usd = _quant_usd(auc.gas_cost_usd)
        basket_net = basket_after_dex - flash_fee_usd - gas_usd

        # Exact clearing price where basket_net_usd == price_usd + min_profit_usd:
        # basket_after_dex - gas - (1 + f_flash) * P_clear == min_profit_usd
        numerator = basket_after_dex - gas_usd - min_profit
        clearing_price_raw = numerator / (_ONE + f_flash)

        if clearing_price_raw < _ZERO:
            clearing_possible = False
            clearing_price_out: Decimal | None = None
            t_clear_exact: Decimal | None = None
            t_clear_int: int | None = None
            secs_until_clear: Decimal | None = None
        else:
            clearing_possible = True
            clearing_price_out = min(auc.init_price_usd, clearing_price_raw)
            if clearing_price_raw >= auc.init_price_usd:
                elapsed_clear = _ZERO
            else:
                elapsed_clear = period_d * (_ONE - clearing_price_raw / auc.init_price_usd)
            t_clear_exact = _D(auc.epoch_start_ms) + elapsed_clear
            t_clear_int = int(t_clear_exact.to_integral_value(rounding=ROUND_CEILING))
            rem_ms = max(_ZERO, t_clear_exact - _D(eval_now))
            secs_until_clear = rem_ms / _MS_PER_SECOND

        gross_profit = basket_gross
        total_cost = current_price + flash_fee_usd + total_dex_fee + total_dex_slip + gas_usd
        raw_net = basket_net - current_price  # Exact identity: == gross_profit - total_cost

        cleared = basket_net > (current_price + min_profit)
        if cleared:
            action = ACTION_EXECUTE
            executable = True
            pre_clear = False
            skip_reason: str | None = None
        elif not clearing_possible:
            action = ACTION_SKIP
            executable = False
            pre_clear = False
            skip_reason = "BASKET_UNPROFITABLE_EVEN_AT_ZERO_PRICE"
        elif elapsed_ms >= auc.epoch_period_ms:
            action = ACTION_SKIP
            executable = False
            pre_clear = False
            skip_reason = "BASKET_NET_AT_OR_BELOW_MIN_PROFIT_AT_ZERO_PRICE"
        else:
            action = ACTION_SKIP
            executable = False
            pre_clear = True
            skip_reason = "PRE_CLEAR_PRICE_ABOVE_CLEARING"

        exec_gross = gross_profit if executable else _ZERO
        exec_cost = total_cost if executable else _ZERO
        exec_net = raw_net if executable else _ZERO
        exp_net = exec_net * auc.capture_probability
        daily_ev = exp_net * auc.expected_daily_triggers

        chain_mult = CHAIN_PRIORITY_MULTIPLIERS.get(auc.chain, _ONE)
        priority_score = (exp_net * chain_mult * cfg.priority_multiplier) if executable else _ZERO

    return EulerFeeFlowResult(
        vertical=VERTICAL_EULER,
        opportunity_id=auc.auction_id,
        chain=auc.chain,
        epoch_id=auc.epoch_id,
        asset_count=len(auc.assets),
        action=action,
        executable=executable,
        pre_clear=pre_clear,
        clearing_possible=clearing_possible,
        skip_reason=skip_reason,
        zero_collateral_required=True,
        elapsed_ms=elapsed_ms,
        epoch_period_ms=auc.epoch_period_ms,
        decay_fraction_remaining=decay_rem,
        current_price_usd=current_price,
        clearing_price_usd=clearing_price_out,
        clearing_timestamp_exact_ms=t_clear_exact,
        clearing_timestamp_ms=t_clear_int,
        seconds_until_clear=secs_until_clear,
        basket_gross_usd=basket_gross,
        total_dex_fee_usd=total_dex_fee,
        total_dex_slippage_usd=total_dex_slip,
        basket_after_dex_usd=basket_after_dex,
        flash_loan_fee_usd=flash_fee_usd,
        gas_cost_usd=gas_usd,
        basket_net_usd=basket_net,
        min_profit_usd=min_profit,
        gross_profit_usd=gross_profit,
        total_cost_usd=total_cost,
        raw_net_profit_usd=raw_net,
        executable_gross_usd=exec_gross,
        executable_cost_usd=exec_cost,
        executable_net_profit_usd=exec_net,
        capture_probability=auc.capture_probability,
        expected_net_profit_usd=exp_net,
        expected_daily_triggers=auc.expected_daily_triggers,
        daily_expected_net_usd=daily_ev,
        priority_score=priority_score,
        telemetry_age_ms=age_ms,
    )


# ---------------------------------------------------------------------------
# Vertical 4: Pendle V2 PT/YT/SY Parity & Post-Maturity Sweep Arb
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PendleParityConfig:
    """Configuration for Pendle V2 PT/YT/SY parity & post-maturity sweep arb."""

    min_net_profit_usd: Decimal = _D("2.00")
    max_telemetry_age_ms: int = 30_000
    post_maturity_priority_multiplier: Decimal = _D("1.30")
    parity_priority_multiplier: Decimal = _D("1.10")

    def __post_init__(self) -> None:
        object.__setattr__(self, "min_net_profit_usd", _strict_pos_decimal(self.min_net_profit_usd, "min_net_profit_usd"))
        object.__setattr__(self, "max_telemetry_age_ms", _strict_int(self.max_telemetry_age_ms, "max_telemetry_age_ms", 0))
        object.__setattr__(
            self,
            "post_maturity_priority_multiplier",
            _strict_pos_decimal(self.post_maturity_priority_multiplier, "post_maturity_priority_multiplier"),
        )
        object.__setattr__(
            self,
            "parity_priority_multiplier",
            _strict_pos_decimal(self.parity_priority_multiplier, "parity_priority_multiplier"),
        )


@dataclass(frozen=True)
class PendleParityOpportunity:
    """Pendle V2 PT/YT/SY parity or post-maturity PT < 1.00 sweep opportunity."""

    opportunity_id: str
    chain: str
    market_id: str
    underlying_symbol: str
    underlying_price_usd: Decimal
    pt_price_in_sy: Decimal
    yt_price_in_sy: Decimal
    maturity_ms: int
    trade_size_sy: Decimal
    max_liquidity_sy: Decimal
    gas_cost_usd: Decimal
    max_flash_loan_sy: Decimal | None = None
    mint_burn_cost_bps: Decimal = _D("5")
    dex_swap_fee_bps: Decimal = _D("10")
    flash_loan_fee_bps: Decimal = _ZERO
    capture_probability: Decimal = _D("0.70")
    expected_daily_triggers: Decimal = _D("3")
    timestamp_ms: int = SAMPLE_NOW_MS

    def __post_init__(self) -> None:
        oid = _strict_identifier(self.opportunity_id, "opportunity_id")
        chain = _strict_identifier(self.chain, "chain").lower()
        mid = _strict_identifier(self.market_id, "market_id")
        usym = _strict_identifier(self.underlying_symbol, "underlying_symbol")
        u_px = _strict_pos_decimal(self.underlying_price_usd, "underlying_price_usd")
        pt_px = _strict_pos_decimal(self.pt_price_in_sy, "pt_price_in_sy")
        yt_px = _strict_nonneg_decimal(self.yt_price_in_sy, "yt_price_in_sy")
        mat_ms = _strict_int(self.maturity_ms, "maturity_ms", 1, _MAX_EPOCH_MS)
        t_sz = _strict_pos_decimal(self.trade_size_sy, "trade_size_sy")
        m_liq = _strict_nonneg_decimal(self.max_liquidity_sy, "max_liquidity_sy")
        m_fl = None if self.max_flash_loan_sy is None else _strict_nonneg_decimal(self.max_flash_loan_sy, "max_flash_loan_sy")
        gas = _strict_nonneg_decimal(self.gas_cost_usd, "gas_cost_usd")
        mb_bps = _strict_bps(self.mint_burn_cost_bps, "mint_burn_cost_bps", strict_lt_100pct=True)
        sw_bps = _strict_bps(self.dex_swap_fee_bps, "dex_swap_fee_bps", strict_lt_100pct=True)
        fl_bps = _strict_bps(self.flash_loan_fee_bps, "flash_loan_fee_bps", strict_lt_100pct=True)
        cap_p = _strict_share(self.capture_probability, "capture_probability")
        triggers = _strict_nonneg_decimal(self.expected_daily_triggers, "expected_daily_triggers")
        ts = _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS)

        object.__setattr__(self, "opportunity_id", oid)
        object.__setattr__(self, "chain", chain)
        object.__setattr__(self, "market_id", mid)
        object.__setattr__(self, "underlying_symbol", usym)
        object.__setattr__(self, "underlying_price_usd", u_px)
        object.__setattr__(self, "pt_price_in_sy", pt_px)
        object.__setattr__(self, "yt_price_in_sy", yt_px)
        object.__setattr__(self, "maturity_ms", mat_ms)
        object.__setattr__(self, "trade_size_sy", t_sz)
        object.__setattr__(self, "max_liquidity_sy", m_liq)
        object.__setattr__(self, "max_flash_loan_sy", m_fl)
        object.__setattr__(self, "gas_cost_usd", gas)
        object.__setattr__(self, "mint_burn_cost_bps", mb_bps)
        object.__setattr__(self, "dex_swap_fee_bps", sw_bps)
        object.__setattr__(self, "flash_loan_fee_bps", fl_bps)
        object.__setattr__(self, "capture_probability", cap_p)
        object.__setattr__(self, "expected_daily_triggers", triggers)
        object.__setattr__(self, "timestamp_ms", ts)


@dataclass(frozen=True)
class PendleParityResult:
    """Exact Decimal evaluation output for Pendle V2 PT/YT/SY parity arb."""

    vertical: str
    opportunity_id: str
    chain: str
    market_id: str
    underlying_symbol: str
    matured: bool
    mode: str
    action: str
    executable: bool
    skip_reason: str | None
    zero_collateral_required: bool
    pt_price_in_sy: Decimal
    yt_price_in_sy: Decimal
    parity_sum_sy: Decimal
    parity_deviation_sy: Decimal
    no_arb_lower_sy: Decimal
    no_arb_upper_sy: Decimal
    executable_size_sy: Decimal
    notional_usd: Decimal
    gross_profit_usd: Decimal
    mint_burn_cost_usd: Decimal
    dex_swap_fee_usd: Decimal
    flash_loan_fee_usd: Decimal
    gas_cost_usd: Decimal
    total_cost_usd: Decimal
    raw_net_profit_usd: Decimal
    executable_gross_usd: Decimal
    executable_cost_usd: Decimal
    executable_net_profit_usd: Decimal
    capture_probability: Decimal
    expected_net_profit_usd: Decimal
    expected_daily_triggers: Decimal
    daily_expected_net_usd: Decimal
    priority_score: Decimal
    telemetry_age_ms: int | None


def _coerce_pendle(raw: PendleParityOpportunity | Mapping[str, Any]) -> PendleParityOpportunity:
    if isinstance(raw, PendleParityOpportunity):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        return PendleParityOpportunity(**raw)
    raise ValueError(f"unsupported Pendle parity opportunity type: {type(raw).__name__}")


def evaluate_pendle_parity_arb(
    opportunity: PendleParityOpportunity | Mapping[str, Any],
    *,
    config: PendleParityConfig | None = None,
    now_ms: int | None = None,
) -> PendleParityResult:
    """Evaluate Pendle V2 ``1 SY == 1 PT + 1 YT`` parity & post-maturity sweep arb."""
    opp = _coerce_pendle(opportunity)
    cfg = config if config is not None else PendleParityConfig()
    if not isinstance(cfg, PendleParityConfig):
        raise ValueError("config must be a PendleParityConfig instance")

    eval_now = opp.timestamp_ms if now_ms is None else _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)

    def _skip_zero(matured_flag: bool, mode_label: str, reason: str, age: int | None) -> PendleParityResult:
        with localcontext(_CTX):
            psum = opp.pt_price_in_sy if matured_flag else (opp.pt_price_in_sy + opp.yt_price_in_sy)
            pdev = psum - _ONE
        return PendleParityResult(
            vertical=VERTICAL_PENDLE,
            opportunity_id=opp.opportunity_id,
            chain=opp.chain,
            market_id=opp.market_id,
            underlying_symbol=opp.underlying_symbol,
            matured=matured_flag,
            mode=mode_label,
            action=ACTION_SKIP,
            executable=False,
            skip_reason=reason,
            zero_collateral_required=True,
            pt_price_in_sy=opp.pt_price_in_sy,
            yt_price_in_sy=_ZERO if matured_flag else opp.yt_price_in_sy,
            parity_sum_sy=psum,
            parity_deviation_sy=pdev,
            no_arb_lower_sy=_ONE,
            no_arb_upper_sy=_ONE,
            executable_size_sy=_ZERO,
            notional_usd=_ZERO,
            gross_profit_usd=_ZERO,
            mint_burn_cost_usd=_ZERO,
            dex_swap_fee_usd=_ZERO,
            flash_loan_fee_usd=_ZERO,
            gas_cost_usd=_ZERO,
            total_cost_usd=_ZERO,
            raw_net_profit_usd=_ZERO,
            executable_gross_usd=_ZERO,
            executable_cost_usd=_ZERO,
            executable_net_profit_usd=_ZERO,
            capture_probability=opp.capture_probability,
            expected_net_profit_usd=_ZERO,
            expected_daily_triggers=opp.expected_daily_triggers,
            daily_expected_net_usd=_ZERO,
            priority_score=_ZERO,
            telemetry_age_ms=age,
        )

    age_ms, stale_reason = _check_telemetry_freshness(opp.timestamp_ms, now_ms, cfg.max_telemetry_age_ms)
    matured = eval_now >= opp.maturity_ms
    if stale_reason is not None:
        return _skip_zero(matured, PENDLE_MODE_NO_ARB_BAND, stale_reason, age_ms)

    with localcontext(_CTX):
        size_sy = min(opp.trade_size_sy, opp.max_liquidity_sy)
        if opp.max_flash_loan_sy is not None:
            size_sy = min(size_sy, opp.max_flash_loan_sy)
        if size_sy <= _ZERO:
            return _skip_zero(matured, PENDLE_MODE_NO_ARB_BAND, "INSUFFICIENT_MARKET_LIQUIDITY", age_ms)

        notional_usd = size_sy * opp.underlying_price_usd
        r_mb = opp.mint_burn_cost_bps / _BPS
        r_swap = opp.dex_swap_fee_bps / _BPS
        r_flash = opp.flash_loan_fee_bps / _BPS
        g_unit = opp.gas_cost_usd / notional_usd

        # Exact closed-form no-arb parity band [S_lower, S_upper] in SY units:
        no_arb_upper = (_ONE + r_mb + r_flash + g_unit) / (_ONE - r_swap)
        no_arb_lower = max(_ZERO, (_ONE - r_mb - g_unit) / (_ONE + r_swap + r_flash))

        if matured:
            # Post-maturity: YT expired (0 future yield); 1 PT redeems atomically for 1.00 SY.
            effective_yt = _ZERO
            parity_sum = opp.pt_price_in_sy
            parity_dev = parity_sum - _ONE

            if opp.pt_price_in_sy >= _ONE:
                return PendleParityResult(
                    vertical=VERTICAL_PENDLE,
                    opportunity_id=opp.opportunity_id,
                    chain=opp.chain,
                    market_id=opp.market_id,
                    underlying_symbol=opp.underlying_symbol,
                    matured=True,
                    mode=PENDLE_MODE_POST_MATURITY_NO_DISCOUNT,
                    action=ACTION_SKIP,
                    executable=False,
                    skip_reason="POST_MATURITY_PT_NOT_DISCOUNTED",
                    zero_collateral_required=True,
                    pt_price_in_sy=opp.pt_price_in_sy,
                    yt_price_in_sy=_ZERO,
                    parity_sum_sy=parity_sum,
                    parity_deviation_sy=parity_dev,
                    no_arb_lower_sy=no_arb_lower,
                    no_arb_upper_sy=_ONE,
                    executable_size_sy=_ZERO,
                    notional_usd=notional_usd,
                    gross_profit_usd=_ZERO,
                    mint_burn_cost_usd=_ZERO,
                    dex_swap_fee_usd=_ZERO,
                    flash_loan_fee_usd=_ZERO,
                    gas_cost_usd=_ZERO,
                    total_cost_usd=_ZERO,
                    raw_net_profit_usd=_ZERO,
                    executable_gross_usd=_ZERO,
                    executable_cost_usd=_ZERO,
                    executable_net_profit_usd=_ZERO,
                    capture_probability=opp.capture_probability,
                    expected_net_profit_usd=_ZERO,
                    expected_daily_triggers=opp.expected_daily_triggers,
                    daily_expected_net_usd=_ZERO,
                    priority_score=_ZERO,
                    telemetry_age_ms=age_ms,
                )

            gross_profit = _quant_usd((_ONE - opp.pt_price_in_sy) * notional_usd)
            mint_burn_usd = _quant_usd(r_mb * notional_usd)
            dex_swap_usd = _quant_usd(r_swap * (opp.pt_price_in_sy * notional_usd))
            flash_fee_usd = _quant_usd(r_flash * (opp.pt_price_in_sy * notional_usd))
            gas_usd = _quant_usd(opp.gas_cost_usd)
            total_cost = mint_burn_usd + dex_swap_usd + flash_fee_usd + gas_usd
            raw_net = gross_profit - total_cost

            if raw_net <= _ZERO:
                mode = PENDLE_MODE_POST_MATURITY_SWEEP
                skip_reason: str | None = "POST_MATURITY_DISCOUNT_BELOW_COSTS"
            elif raw_net < cfg.min_net_profit_usd:
                mode = PENDLE_MODE_POST_MATURITY_SWEEP
                skip_reason = "BELOW_MIN_NET_PROFIT_HURDLE"
            else:
                mode = PENDLE_MODE_POST_MATURITY_SWEEP
                skip_reason = None
        else:
            effective_yt = opp.yt_price_in_sy
            parity_sum = opp.pt_price_in_sy + opp.yt_price_in_sy
            parity_dev = parity_sum - _ONE

            if parity_sum > _ONE:
                # Mint-and-sell: flash-borrow 1 SY underlying -> wrap SY -> mint PT+YT -> sell both -> repay.
                gross_profit = _quant_usd((parity_sum - _ONE) * notional_usd)
                mint_burn_usd = _quant_usd(r_mb * notional_usd)
                dex_swap_usd = _quant_usd(r_swap * (parity_sum * notional_usd))
                flash_fee_usd = _quant_usd(r_flash * notional_usd)
                gas_usd = _quant_usd(opp.gas_cost_usd)
                total_cost = mint_burn_usd + dex_swap_usd + flash_fee_usd + gas_usd
                raw_net = gross_profit - total_cost

                if raw_net <= _ZERO:
                    mode = PENDLE_MODE_NO_ARB_BAND
                    skip_reason = "WITHIN_PARITY_NO_ARB_BAND"
                elif raw_net < cfg.min_net_profit_usd:
                    mode = PENDLE_MODE_MINT_AND_SELL
                    skip_reason = "BELOW_MIN_NET_PROFIT_HURDLE"
                else:
                    mode = PENDLE_MODE_MINT_AND_SELL
                    skip_reason = None
            elif parity_sum < _ONE:
                # Buy-and-burn: flash-borrow (PT+YT) underlying -> buy cheap PT+YT -> redeem 1 SY -> repay.
                gross_profit = _quant_usd((_ONE - parity_sum) * notional_usd)
                mint_burn_usd = _quant_usd(r_mb * notional_usd)
                dex_swap_usd = _quant_usd(r_swap * (parity_sum * notional_usd))
                flash_fee_usd = _quant_usd(r_flash * (parity_sum * notional_usd))
                gas_usd = _quant_usd(opp.gas_cost_usd)
                total_cost = mint_burn_usd + dex_swap_usd + flash_fee_usd + gas_usd
                raw_net = gross_profit - total_cost

                if raw_net <= _ZERO:
                    mode = PENDLE_MODE_NO_ARB_BAND
                    skip_reason = "WITHIN_PARITY_NO_ARB_BAND"
                elif raw_net < cfg.min_net_profit_usd:
                    mode = PENDLE_MODE_BUY_AND_BURN
                    skip_reason = "BELOW_MIN_NET_PROFIT_HURDLE"
                else:
                    mode = PENDLE_MODE_BUY_AND_BURN
                    skip_reason = None
            else:
                gross_profit = _ZERO
                mint_burn_usd = _ZERO
                dex_swap_usd = _ZERO
                flash_fee_usd = _ZERO
                gas_usd = _ZERO
                total_cost = _ZERO
                raw_net = _ZERO
                mode = PENDLE_MODE_NO_ARB_BAND
                skip_reason = "EXACT_PARITY_NO_EDGE"

        executable = skip_reason is None
        action = ACTION_EXECUTE if executable else ACTION_SKIP
        exec_gross = gross_profit if executable else _ZERO
        exec_cost = total_cost if executable else _ZERO
        exec_net = raw_net if executable else _ZERO
        exp_net = exec_net * opp.capture_probability
        daily_ev = exp_net * opp.expected_daily_triggers

        chain_mult = CHAIN_PRIORITY_MULTIPLIERS.get(opp.chain, _ONE)
        mode_mult = (
            cfg.post_maturity_priority_multiplier
            if matured
            else cfg.parity_priority_multiplier
        )
        priority_score = (exp_net * chain_mult * mode_mult) if executable else _ZERO

    return PendleParityResult(
        vertical=VERTICAL_PENDLE,
        opportunity_id=opp.opportunity_id,
        chain=opp.chain,
        market_id=opp.market_id,
        underlying_symbol=opp.underlying_symbol,
        matured=matured,
        mode=mode,
        action=action,
        executable=executable,
        skip_reason=skip_reason,
        zero_collateral_required=True,
        pt_price_in_sy=opp.pt_price_in_sy,
        yt_price_in_sy=effective_yt,
        parity_sum_sy=parity_sum,
        parity_deviation_sy=parity_dev,
        no_arb_lower_sy=no_arb_lower,
        no_arb_upper_sy=no_arb_upper if not matured else _ONE,
        executable_size_sy=size_sy if executable else _ZERO,
        notional_usd=notional_usd,
        gross_profit_usd=gross_profit,
        mint_burn_cost_usd=mint_burn_usd,
        dex_swap_fee_usd=dex_swap_usd,
        flash_loan_fee_usd=flash_fee_usd,
        gas_cost_usd=gas_usd,
        total_cost_usd=total_cost,
        raw_net_profit_usd=raw_net,
        executable_gross_usd=exec_gross,
        executable_cost_usd=exec_cost,
        executable_net_profit_usd=exec_net,
        capture_probability=opp.capture_probability,
        expected_net_profit_usd=exp_net,
        expected_daily_triggers=opp.expected_daily_triggers,
        daily_expected_net_usd=daily_ev,
        priority_score=priority_score,
        telemetry_age_ms=age_ms,
    )


# ---------------------------------------------------------------------------
# Unified Portfolio Aggregator, Tamper Verification, Causality Proof & CLI
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class QuietDaySuiteConfig:
    """Bundled configuration for all 4 quiet-day structural yield extractors."""

    llamma: LlammaBandConfig = LlammaBandConfig()
    avantis: AvantisKeeperConfig = AvantisKeeperConfig()
    euler: EulerFeeFlowConfig = EulerFeeFlowConfig()
    pendle: PendleParityConfig = PendleParityConfig()

    def __post_init__(self) -> None:
        if not isinstance(self.llamma, LlammaBandConfig):
            raise ValueError("llamma must be a LlammaBandConfig instance")
        if not isinstance(self.avantis, AvantisKeeperConfig):
            raise ValueError("avantis must be an AvantisKeeperConfig instance")
        if not isinstance(self.euler, EulerFeeFlowConfig):
            raise ValueError("euler must be an EulerFeeFlowConfig instance")
        if not isinstance(self.pendle, PendleParityConfig):
            raise ValueError("pendle must be a PendleParityConfig instance")


@dataclass(frozen=True)
class QuietDaySnapshot:
    """Point-in-time market snapshot across all 4 zero-collateral quiet-day verticals."""

    llamma_opportunities: tuple[LlammaBandOpportunity, ...] = ()
    avantis_jobs: tuple[AvantisKeeperJob, ...] = ()
    euler_auctions: tuple[EulerFeeFlowAuction, ...] = ()
    pendle_opportunities: tuple[PendleParityOpportunity, ...] = ()

    def __post_init__(self) -> None:
        llamma = tuple(_coerce_llamma(x) for x in self.llamma_opportunities)
        avantis = tuple(_coerce_avantis(x) for x in self.avantis_jobs)
        euler = tuple(_coerce_euler(x) for x in self.euler_auctions)
        pendle = tuple(_coerce_pendle(x) for x in self.pendle_opportunities)
        object.__setattr__(self, "llamma_opportunities", llamma)
        object.__setattr__(self, "avantis_jobs", avantis)
        object.__setattr__(self, "euler_auctions", euler)
        object.__setattr__(self, "pendle_opportunities", pendle)


def _coerce_snapshot(raw: QuietDaySnapshot | Mapping[str, Any]) -> QuietDaySnapshot:
    if isinstance(raw, QuietDaySnapshot):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        allowed = {"llamma_opportunities", "avantis_jobs", "euler_auctions", "pendle_opportunities"}
        unknown = set(raw.keys()) - allowed
        if unknown:
            raise ValueError(f"unknown snapshot keys: {sorted(unknown)}")
        return QuietDaySnapshot(
            llamma_opportunities=tuple(raw.get("llamma_opportunities", ())),
            avantis_jobs=tuple(raw.get("avantis_jobs", ())),
            euler_auctions=tuple(raw.get("euler_auctions", ())),
            pendle_opportunities=tuple(raw.get("pendle_opportunities", ())),
        )
    raise ValueError(f"unsupported snapshot type: {type(raw).__name__}")


def _vertical_summary(
    vertical_id: str,
    results: Sequence[LlammaBandResult | AvantisKeeperResult | EulerFeeFlowResult | PendleParityResult],
    total_daily_ev: Decimal,
) -> dict[str, Any]:
    with localcontext(_CTX):
        evaluated = len(results)
        exec_items = [r for r in results if r.executable]
        exec_count = len(exec_items)
        skip_count = evaluated - exec_count
        exec_gross = sum((r.executable_gross_usd for r in exec_items), _ZERO)
        exec_cost = sum((r.executable_cost_usd for r in exec_items), _ZERO)
        exec_net = sum((r.executable_net_profit_usd for r in exec_items), _ZERO)
        exp_net = sum((r.expected_net_profit_usd for r in exec_items), _ZERO)
        daily_ev = sum((r.daily_expected_net_usd for r in exec_items), _ZERO)
        ev_share = (daily_ev / total_daily_ev) if total_daily_ev > _ZERO else _ZERO
        conservation_err = (exec_gross - exec_cost) - exec_net
    return {
        "vertical": vertical_id,
        "evaluated_count": evaluated,
        "executable_count": exec_count,
        "skipped_count": skip_count,
        "zero_collateral_verified": all(r.zero_collateral_required for r in results),
        "executable_gross_usd": exec_gross,
        "executable_cost_usd": exec_cost,
        "executable_net_usd": exec_net,
        "pnl_conservation_error_usd": conservation_err,
        "expected_net_usd": exp_net,
        "daily_expected_net_usd": daily_ev,
        "projected_30d_net_usd": daily_ev * _DAYS_PER_MONTH,
        "daily_ev_share": ev_share,
    }


def evaluate_quiet_day_suite(
    snapshot: QuietDaySnapshot | Mapping[str, Any],
    now_ms: int = SAMPLE_NOW_MS,
    *,
    config: QuietDaySuiteConfig | None = None,
    historical_events: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate all 4 zero-collateral quiet-day extractors with exact PnL conservation."""
    snap = _coerce_snapshot(snapshot)
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    cfg = config if config is not None else QuietDaySuiteConfig()
    if not isinstance(cfg, QuietDaySuiteConfig):
        raise ValueError("config must be a QuietDaySuiteConfig instance")

    llamma_res = tuple(evaluate_llamma_band_arb(o, config=cfg.llamma, now_ms=now) for o in snap.llamma_opportunities)
    avantis_res = tuple(evaluate_avantis_keeper(j, config=cfg.avantis, now_ms=now) for j in snap.avantis_jobs)
    euler_res = tuple(evaluate_euler_feeflow_auction(a, config=cfg.euler, now_ms=now) for a in snap.euler_auctions)
    pendle_res = tuple(evaluate_pendle_parity_arb(o, config=cfg.pendle, now_ms=now) for o in snap.pendle_opportunities)

    by_vertical: dict[str, tuple[Any, ...]] = {
        VERTICAL_LLAMMA: llamma_res,
        VERTICAL_AVANTIS: avantis_res,
        VERTICAL_EULER: euler_res,
        VERTICAL_PENDLE: pendle_res,
    }

    with localcontext(_CTX):
        all_results: list[Any] = [*llamma_res, *avantis_res, *euler_res, *pendle_res]
        exec_results = [r for r in all_results if r.executable]

        total_exec_gross = sum((r.executable_gross_usd for r in exec_results), _ZERO)
        total_exec_cost = sum((r.executable_cost_usd for r in exec_results), _ZERO)
        total_exec_net = sum((r.executable_net_profit_usd for r in exec_results), _ZERO)
        pnl_conservation_err = (total_exec_gross - total_exec_cost) - total_exec_net
        pnl_conserved = pnl_conservation_err == _ZERO

        total_exp_net = sum((r.expected_net_profit_usd for r in exec_results), _ZERO)
        total_daily_ev = sum((r.daily_expected_net_usd for r in exec_results), _ZERO)
        projected_30d = total_daily_ev * _DAYS_PER_MONTH

        vertical_breakdown = {
            vid: _vertical_summary(vid, vres, total_daily_ev)
            for vid, vres in by_vertical.items()
        }

        active_verticals = sum(1 for v in vertical_breakdown.values() if v["executable_count"] > 0)
        hhi = sum(
            (v["daily_ev_share"] * v["daily_ev_share"] for v in vertical_breakdown.values()),
            _ZERO,
        )

        ranked_exec = sorted(
            exec_results,
            key=lambda r: (-r.priority_score, -r.expected_net_profit_usd, r.vertical, r.opportunity_id),
        )
        ranked_queue = [
            {
                "rank": idx + 1,
                "vertical": r.vertical,
                "opportunity_id": r.opportunity_id,
                "chain": r.chain,
                "executable_net_profit_usd": r.executable_net_profit_usd,
                "expected_net_profit_usd": r.expected_net_profit_usd,
                "daily_expected_net_usd": r.daily_expected_net_usd,
                "priority_score": r.priority_score,
            }
            for idx, r in enumerate(ranked_exec)
        ]

    causality = (
        prove_causality(historical_events, config=cfg)
        if historical_events is not None
        else None
    )

    body = _json_value({
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "three_plane_isolated": THREE_PLANE_ISOLATED,
        "evaluated_at_ms": now,
        "summary": {
            "total_evaluated_count": len(all_results),
            "total_executable_count": len(exec_results),
            "total_skipped_count": len(all_results) - len(exec_results),
            "active_verticals_count": active_verticals,
            "zero_collateral_verified": all(r.zero_collateral_required for r in all_results),
            "total_executable_gross_usd": total_exec_gross,
            "total_executable_cost_usd": total_exec_cost,
            "total_executable_net_usd": total_exec_net,
            "pnl_conservation_error_usd": pnl_conservation_err,
            "pnl_conserved": pnl_conserved,
            "total_expected_net_usd": total_exp_net,
            "total_daily_expected_net_usd": total_daily_ev,
            "projected_30d_quiet_day_net_usd": projected_30d,
            "diversification_hhi": hhi,
            "causality_passed": causality["passed"] if causality is not None else None,
        },
        "vertical_breakdown": vertical_breakdown,
        "ranked_opportunities": ranked_queue,
        "results": {
            VERTICAL_LLAMMA: llamma_res,
            VERTICAL_AVANTIS: avantis_res,
            VERTICAL_EULER: euler_res,
            VERTICAL_PENDLE: pendle_res,
        },
        "causality_proof": causality,
    })
    report_sha256 = _sha256_canonical(body)
    return {**body, "report_sha256": report_sha256}


def verify_quiet_day_report(report: Mapping[str, Any]) -> bool:
    """Verify tamper-evident ``report_sha256``, paper-only flags, and PnL conservation."""
    if not isinstance(report, Mapping):
        return False
    if report.get("schema") != SCHEMA:
        return False
    if report.get("paper_shadow_only") is not True or report.get("live_order_capable") is not False:
        return False
    if report.get("execution_mode") != EXECUTION_MODE:
        return False
    if report.get("three_plane_isolated") is not True:
        return False
    given = report.get("report_sha256")
    if not isinstance(given, str) or len(given) != 64:
        return False

    summary = report.get("summary")
    if not isinstance(summary, Mapping) or summary.get("pnl_conserved") is not True:
        return False
    if summary.get("pnl_conservation_error_usd") != "0":
        return False
    try:
        gross = _strict_decimal(summary.get("total_executable_gross_usd"), "total_executable_gross_usd")
        cost = _strict_decimal(summary.get("total_executable_cost_usd"), "total_executable_cost_usd")
        net = _strict_decimal(summary.get("total_executable_net_usd"), "total_executable_net_usd")
        with localcontext(_CTX):
            if (gross - cost) != net:
                return False
    except ValueError:
        return False

    body = {k: v for k, v in report.items() if k != "report_sha256"}
    try:
        expected = _sha256_canonical(body)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(expected, given)


# ---------------------------------------------------------------------------
# Deterministic offline samples & strict causal replay proof (prefix_sha256)
# ---------------------------------------------------------------------------


def sample_quiet_day_snapshot(now_ms: int = SAMPLE_NOW_MS) -> QuietDaySnapshot:
    """Deterministic offline sample covering all 4 zero-collateral quiet-day extractors."""
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    epoch_period = 86_400_000  # 24h FeeFlow epoch

    llamma_opps = (
        # 1. Arbitrum long-tail downward soft-liquidation swing (~1.75% discount, 0bp Balancer flash)
        LlammaBandOpportunity(
            opportunity_id="llamma-arb-wsteth-soft",
            chain="arbitrum",
            vault_id="llamalend-v2-arb-wsteth",
            collateral_symbol="wstETH",
            llamma_version="v2",
            vault_tier=VAULT_TIER_LONG_TAIL,
            llamma_band_price_usd=_D("3145.00"),
            external_amm_price_usd=_D("3200.00"),
            band_liquidity_usd=_D("65000.00"),
            external_amm_liquidity_usd=_D("12000000.00"),
            max_flash_loan_usd=_D("500000.00"),
            gas_cost_usd=_D("0.18"),
            flash_loan_source="balancer_zero_bp",
            flash_loan_fee_bps=_ZERO,
            llamma_fee_bps=_D("6"),
            external_amm_fee_bps=_D("4"),
            capture_probability=_D("0.80"),
            expected_daily_triggers=_D("5"),
            timestamp_ms=now - 1_500,
        ),
        # 2. Arbitrum long-tail upward de-liquidation rebound (~2.54% LLAMMA premium, 0bp crvUSD FlashMinter)
        LlammaBandOpportunity(
            opportunity_id="llamma-arb-crv-deliq",
            chain="arbitrum",
            vault_id="llamalend-v2-arb-crv",
            collateral_symbol="CRV",
            llamma_version="v2",
            vault_tier=VAULT_TIER_LONG_TAIL,
            llamma_band_price_usd=_D("0.7280"),
            external_amm_price_usd=_D("0.7100"),
            band_liquidity_usd=_D("35000.00"),
            external_amm_liquidity_usd=_D("4500000.00"),
            max_flash_loan_usd=_D("250000.00"),
            gas_cost_usd=_D("0.15"),
            flash_loan_source="crvusd_flashminter_zero_bp",
            flash_loan_fee_bps=_ZERO,
            llamma_fee_bps=_D("10"),
            external_amm_fee_bps=_D("5"),
            capture_probability=_D("0.82"),
            expected_daily_triggers=_D("6"),
            timestamp_ms=now - 2_000,
        ),
        # 3. Saturated Ethereum mainnet blue-chip vault with thin edge -> skipped cleanly!
        LlammaBandOpportunity(
            opportunity_id="llamma-eth-wbtc-saturated",
            chain="ethereum",
            vault_id="llamalend-v1-eth-wbtc",
            collateral_symbol="WBTC",
            llamma_version="v1",
            vault_tier=VAULT_TIER_BLUE_CHIP,
            llamma_band_price_usd=_D("94840.00"),
            external_amm_price_usd=_D("95000.00"),
            band_liquidity_usd=_D("80000.00"),
            external_amm_liquidity_usd=_D("45000000.00"),
            max_flash_loan_usd=_D("1000000.00"),
            gas_cost_usd=_D("14.00"),
            flash_loan_source="univ4_zero_bp",
            flash_loan_fee_bps=_ZERO,
            llamma_fee_bps=_D("6"),
            external_amm_fee_bps=_D("5"),
            capture_probability=_D("0.25"),
            expected_daily_triggers=_D("2"),
            timestamp_ms=now - 1_000,
        ),
    )

    avantis_jobs = (
        # 1. Base under-margin ETH/USD long liquidation (dynamic fee + penalty share)
        AvantisKeeperJob(
            job_id="avantis-base-liq-eth-01",
            market="ETH/USD",
            job_type=AVANTIS_JOB_LIQUIDATION,
            side="long",
            collateral_usd=_D("2400.00"),
            position_notional_usd=_D("48000.00"),
            mark_price_usd=_D("3118.50"),
            trigger_price_usd=_D("3120.00"),
            dynamic_keeper_fee_usd=_D("2.50"),
            liquidation_penalty_bps=_D("250"),
            keeper_penalty_share=_D("0.30"),
            penalty_base="collateral",
            l2_gas_units=290_000,
            l2_gas_price_gwei=_D("0.012"),
            priority_tip_gwei=_D("0.003"),
            l1_data_fee_eth=_D("0.000012"),
            eth_price_usd=_D("3200.00"),
            capture_probability=_D("0.65"),
            expected_daily_triggers=_D("14"),
            timestamp_ms=now - 1_200,
        ),
        # 2. Base executable BTC/USD take-profit order
        AvantisKeeperJob(
            job_id="avantis-base-tp-btc-02",
            market="BTC/USD",
            job_type=AVANTIS_JOB_TP,
            side="long",
            collateral_usd=_D("1500.00"),
            position_notional_usd=_D("30000.00"),
            mark_price_usd=_D("96420.00"),
            trigger_price_usd=_D("96400.00"),
            dynamic_keeper_fee_usd=_D("1.85"),
            l2_gas_units=240_000,
            l2_gas_price_gwei=_D("0.010"),
            priority_tip_gwei=_D("0.002"),
            l1_data_fee_eth=_D("0.000010"),
            eth_price_usd=_D("3200.00"),
            capture_probability=_D("0.72"),
            expected_daily_triggers=_D("45"),
            timestamp_ms=now - 800,
        ),
        # 3. Base executable SOL/USD short stop-loss order
        AvantisKeeperJob(
            job_id="avantis-base-sl-sol-03",
            market="SOL/USD",
            job_type=AVANTIS_JOB_SL,
            side="short",
            collateral_usd=_D("900.00"),
            position_notional_usd=_D("13500.00"),
            mark_price_usd=_D("245.50"),
            trigger_price_usd=_D("245.00"),
            dynamic_keeper_fee_usd=_D("1.65"),
            l2_gas_units=235_000,
            l2_gas_price_gwei=_D("0.011"),
            priority_tip_gwei=_D("0.002"),
            l1_data_fee_eth=_D("0.000009"),
            eth_price_usd=_D("3200.00"),
            capture_probability=_D("0.70"),
            expected_daily_triggers=_D("38"),
            timestamp_ms=now - 900,
        ),
        # 4. Untriggered TP job -> skipped cleanly!
        AvantisKeeperJob(
            job_id="avantis-base-tp-pending-04",
            market="ETH/USD",
            job_type=AVANTIS_JOB_TP,
            side="long",
            collateral_usd=_D("1000.00"),
            position_notional_usd=_D("10000.00"),
            mark_price_usd=_D("3190.00"),
            trigger_price_usd=_D("3350.00"),
            dynamic_keeper_fee_usd=_D("1.75"),
            l2_gas_units=230_000,
            l2_gas_price_gwei=_D("0.010"),
            l1_data_fee_eth=_D("0.000010"),
            eth_price_usd=_D("3200.00"),
            capture_probability=_D("0.70"),
            expected_daily_triggers=_D("20"),
            timestamp_ms=now - 500,
        ),
    )

    euler_auctions = (
        # 1. Arbitrum Euler V2 FeeFlow auction past t_clear -> executable sweep!
        EulerFeeFlowAuction(
            auction_id="euler-arb-feeflow-ep42",
            chain="arbitrum",
            epoch_id=42,
            epoch_start_ms=now - 64_800_000,  # 18h elapsed of 24h -> P(t) = 25% of init
            epoch_period_ms=epoch_period,
            init_price_usd=_D("2400.00"),  # current_price = $600.00
            assets=(
                FeeBasketAsset("eWETH", _D("0.11"), _D("3200.00"), _D("5"), _D("8")),
                FeeBasketAsset("eUSDC", _D("215.00"), _D("1.00"), _D("1"), _D("2")),
                FeeBasketAsset("eWBTC", _D("0.0014"), _D("95000.00"), _D("5"), _D("10")),
            ),
            gas_cost_usd=_D("0.45"),
            flash_loan_fee_bps=_ZERO,
            min_profit_usd=_D("10.00"),
            capture_probability=_D("0.60"),
            expected_daily_triggers=_D("1.5"),
            timestamp_ms=now - 2_500,
        ),
        # 2. Base Euler V2 FeeFlow auction still pre-clear -> refused with exact t_clear!
        EulerFeeFlowAuction(
            auction_id="euler-base-feeflow-ep19",
            chain="base",
            epoch_id=19,
            epoch_start_ms=now - 21_600_000,  # 6h elapsed of 24h -> P(t) = 75% of init
            epoch_period_ms=epoch_period,
            init_price_usd=_D("1600.00"),  # current_price = $1200.00 > ~$850 basket
            assets=(
                FeeBasketAsset("eWETH", _D("0.15"), _D("3200.00"), _D("5"), _D("8")),
                FeeBasketAsset("eUSDC", _D("370.00"), _D("1.00"), _D("1"), _D("2")),
            ),
            gas_cost_usd=_D("0.20"),
            flash_loan_fee_bps=_ZERO,
            min_profit_usd=_D("10.00"),
            capture_probability=_D("0.60"),
            expected_daily_triggers=_D("1.0"),
            timestamp_ms=now - 2_000,
        ),
    )

    pendle_opps = (
        # 1. Pre-maturity Mint-and-Sell (PT + YT = 1.0140 > 1 + costs)
        PendleParityOpportunity(
            opportunity_id="pendle-arb-eeth-mint-sell",
            chain="arbitrum",
            market_id="PT-eETH-25DEC2026",
            underlying_symbol="eETH",
            underlying_price_usd=_D("3200.00"),
            pt_price_in_sy=_D("0.9410"),
            yt_price_in_sy=_D("0.0730"),
            maturity_ms=now + 28 * 86_400_000,
            trade_size_sy=_D("12.0"),
            max_liquidity_sy=_D("40.0"),
            max_flash_loan_sy=_D("100.0"),
            gas_cost_usd=_D("0.35"),
            mint_burn_cost_bps=_D("5"),
            dex_swap_fee_bps=_D("12"),
            flash_loan_fee_bps=_ZERO,
            capture_probability=_D("0.72"),
            expected_daily_triggers=_D("3"),
            timestamp_ms=now - 1_000,
        ),
        # 2. Pre-maturity Buy-and-Burn (PT + YT = 0.9865 < 1 - costs)
        PendleParityOpportunity(
            opportunity_id="pendle-arb-susde-buy-burn",
            chain="arbitrum",
            market_id="PT-sUSDe-25DEC2026",
            underlying_symbol="sUSDe",
            underlying_price_usd=_D("1.12"),
            pt_price_in_sy=_D("0.9325"),
            yt_price_in_sy=_D("0.0540"),
            maturity_ms=now + 28 * 86_400_000,
            trade_size_sy=_D("30000.0"),
            max_liquidity_sy=_D("80000.0"),
            max_flash_loan_sy=_D("250000.0"),
            gas_cost_usd=_D("0.30"),
            mint_burn_cost_bps=_D("5"),
            dex_swap_fee_bps=_D("10"),
            flash_loan_fee_bps=_ZERO,
            capture_probability=_D("0.75"),
            expected_daily_triggers=_D("3"),
            timestamp_ms=now - 1_100,
        ),
        # 3. Post-maturity PT < 1.00 atomic sweep (now >= maturity_ms)
        PendleParityOpportunity(
            opportunity_id="pendle-base-usde-postmat",
            chain="base",
            market_id="PT-USDe-26NOV2026",
            underlying_symbol="USDe",
            underlying_price_usd=_D("1.00"),
            pt_price_in_sy=_D("0.9930"),
            yt_price_in_sy=_ZERO,
            maturity_ms=now - 3_600_000,  # matured 1h ago
            trade_size_sy=_D("25000.0"),
            max_liquidity_sy=_D("60000.0"),
            max_flash_loan_sy=_D("200000.0"),
            gas_cost_usd=_D("0.15"),
            mint_burn_cost_bps=_D("4"),
            dex_swap_fee_bps=_D("8"),
            flash_loan_fee_bps=_ZERO,
            capture_probability=_D("0.80"),
            expected_daily_triggers=_D("2"),
            timestamp_ms=now - 700,
        ),
        # 4. Pre-maturity inside no-arb parity band (PT + YT = 1.0004) -> skipped!
        PendleParityOpportunity(
            opportunity_id="pendle-arb-wsteth-parity-noarb",
            chain="arbitrum",
            market_id="PT-wstETH-25DEC2026",
            underlying_symbol="wstETH",
            underlying_price_usd=_D("3200.00"),
            pt_price_in_sy=_D("0.9551"),
            yt_price_in_sy=_D("0.0453"),
            maturity_ms=now + 28 * 86_400_000,
            trade_size_sy=_D("10.0"),
            max_liquidity_sy=_D("50.0"),
            gas_cost_usd=_D("0.30"),
            mint_burn_cost_bps=_D("5"),
            dex_swap_fee_bps=_D("10"),
            flash_loan_fee_bps=_ZERO,
            capture_probability=_D("0.70"),
            expected_daily_triggers=_D("2"),
            timestamp_ms=now - 900,
        ),
    )

    return QuietDaySnapshot(
        llamma_opportunities=llamma_opps,
        avantis_jobs=avantis_jobs,
        euler_auctions=euler_auctions,
        pendle_opportunities=pendle_opps,
    )


def sample_causal_quiet_day_events(now_ms: int = SAMPLE_NOW_MS) -> list[dict[str, Any]]:
    """Build a deterministic 8-frame UTC-ordered quiet-day event series for causality proofs."""
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    step_ms = 60_000
    n_frames = 8
    start_ms = max(0, now - (n_frames - 1) * step_ms)
    events: list[dict[str, Any]] = []

    price_shifts = (
        _D("-55.00"),
        _D("42.00"),
        _D("-38.00"),
        _D("61.00"),
        _D("-25.00"),
        _D("49.00"),
        _D("-70.00"),
        _D("34.00"),
    )
    obs_captures = (
        _D("0.78"),
        _D("0.74"),
        _D("0.81"),
        _D("0.69"),
        _D("0.76"),
        _D("0.83"),
        _D("0.72"),
        _D("0.79"),
    )

    for idx in range(n_frames):
        frame_now = start_ms + idx * step_ms
        shift = price_shifts[idx]
        p_ext = _D("3200.00")
        p_band = p_ext + shift
        pt_px = _D("0.9410") + (_D("0.0015") * _D(idx % 3))
        yt_px = _D("0.0720") if idx % 2 == 0 else _D("0.0445")
        events.append({
            "frame_id": f"qd-frame-{idx + 1:02d}",
            "now_ms": frame_now,
            "observed_capture_rate": obs_captures[idx],
            "snapshot": {
                "llamma_opportunities": [
                    {
                        "opportunity_id": f"llamma-f{idx + 1}",
                        "chain": "arbitrum",
                        "vault_id": "llamalend-v2-arb-wsteth",
                        "collateral_symbol": "wstETH",
                        "llamma_version": "v2",
                        "vault_tier": VAULT_TIER_LONG_TAIL,
                        "llamma_band_price_usd": p_band,
                        "external_amm_price_usd": p_ext,
                        "band_liquidity_usd": _D("50000.00"),
                        "external_amm_liquidity_usd": _D("10000000.00"),
                        "max_flash_loan_usd": _D("500000.00"),
                        "gas_cost_usd": _D("0.18"),
                        "timestamp_ms": frame_now - 1_000,
                    }
                ],
                "avantis_jobs": [
                    {
                        "job_id": f"avantis-f{idx + 1}",
                        "market": "ETH/USD",
                        "job_type": AVANTIS_JOB_LIQUIDATION if idx % 2 == 0 else AVANTIS_JOB_TP,
                        "side": "long",
                        "collateral_usd": _D("2000.00"),
                        "position_notional_usd": _D("30000.00"),
                        "mark_price_usd": _D("3115.00") if idx % 2 == 0 else _D("3260.00"),
                        "trigger_price_usd": _D("3120.00") if idx % 2 == 0 else _D("3250.00"),
                        "dynamic_keeper_fee_usd": _D("2.20"),
                        "liquidation_penalty_bps": _D("250") if idx % 2 == 0 else _ZERO,
                        "keeper_penalty_share": _D("0.30") if idx % 2 == 0 else _ZERO,
                        "l2_gas_units": 260_000,
                        "l2_gas_price_gwei": _D("0.012"),
                        "l1_data_fee_eth": _D("0.000010"),
                        "eth_price_usd": _D("3200.00"),
                        "timestamp_ms": frame_now - 800,
                    }
                ],
                "euler_auctions": [
                    {
                        "auction_id": f"euler-f{idx + 1}",
                        "chain": "arbitrum",
                        "epoch_id": 40 + idx,
                        "epoch_start_ms": frame_now - (60_000_000 + idx * 1_800_000),
                        "epoch_period_ms": 86_400_000,
                        "init_price_usd": _D("2000.00"),
                        "assets": [
                            {"symbol": "eWETH", "amount": _D("0.15"), "spot_price_usd": _D("3200.00")},
                            {"symbol": "eUSDC", "amount": _D("250.00"), "spot_price_usd": _D("1.00")},
                        ],
                        "gas_cost_usd": _D("0.40"),
                        "min_profit_usd": _D("10.00"),
                        "timestamp_ms": frame_now - 1_500,
                    }
                ],
                "pendle_opportunities": [
                    {
                        "opportunity_id": f"pendle-f{idx + 1}",
                        "chain": "arbitrum",
                        "market_id": "PT-eETH-25DEC2026",
                        "underlying_symbol": "eETH",
                        "underlying_price_usd": _D("3200.00"),
                        "pt_price_in_sy": pt_px,
                        "yt_price_in_sy": yt_px,
                        "maturity_ms": frame_now + 20 * 86_400_000,
                        "trade_size_sy": _D("10.0"),
                        "max_liquidity_sy": _D("50.0"),
                        "gas_cost_usd": _D("0.30"),
                        "timestamp_ms": frame_now - 900,
                    }
                ],
            },
        })
    return events


def causal_quiet_day_series(
    events: Sequence[Mapping[str, Any]],
    *,
    config: QuietDaySuiteConfig | None = None,
) -> list[int]:
    """Evaluate a quiet-day event series strictly causally and emit chained 256-bit digests.

    At step ``t``, the empirical capture multiplier is updated ONLY from observations
    at ``[0..t-1]`` — never from step ``t`` or any future index ``> t``. Malformed or
    negated suffix frames fail closed to a deterministic sentinel digest without
    mutating prior prefix state.
    """
    cfg = config if config is not None else QuietDaySuiteConfig()
    if not isinstance(cfg, QuietDaySuiteConfig):
        raise ValueError("config must be a QuietDaySuiteConfig instance")

    invalid_sentinel = int(_sha256_canonical({"schema": SCHEMA, "status": "INVALID_CAUSAL_FRAME"}), 16)
    digests: list[int] = []
    chain = "0" * 64
    past_captures: list[Decimal] = []
    cum_exec_net = _ZERO
    cum_scaled_ev = _ZERO
    cum_exec_count = 0

    for item in events:
        try:
            if not isinstance(item, Mapping):
                raise ValueError("event frame must be a mapping")
            _check_forbidden_keys(item)
            frame_id = _strict_identifier(item.get("frame_id", "frame"), "frame_id")
            frame_now = _strict_int(item["now_ms"], "now_ms", 0, _MAX_EPOCH_MS)
            raw_snap = item["snapshot"]
            obs_cap_raw = item.get("observed_capture_rate")
            obs_cap = None if obs_cap_raw is None else _strict_share(obs_cap_raw, "observed_capture_rate")
            report = evaluate_quiet_day_suite(raw_snap, now_ms=frame_now, config=cfg)
        except (ValueError, KeyError, TypeError):
            digests.append(invalid_sentinel)
            continue

        with localcontext(_CTX):
            # Causal prior capture calibration from strictly past frames [0..t-1] only.
            causal_capture_scale = (
                sum(past_captures, _ZERO) / _D(len(past_captures))
                if past_captures
                else _D("0.75")
            )
            frame_exec_net = _D(report["summary"]["total_executable_net_usd"])
            frame_scaled_ev = frame_exec_net * causal_capture_scale
            cum_exec_net += frame_exec_net
            cum_scaled_ev += frame_scaled_ev
            cum_exec_count += int(report["summary"]["total_executable_count"])

        frame_payload = {
            "schema": SCHEMA,
            "previous_digest": chain,
            "frame_id": frame_id,
            "now_ms": frame_now,
            "prior_obs_count": len(past_captures),
            "causal_capture_scale": causal_capture_scale,
            "report_sha256": report["report_sha256"],
            "frame_exec_net_usd": frame_exec_net,
            "frame_scaled_ev_usd": frame_scaled_ev,
            "cum_exec_net_usd": cum_exec_net,
            "cum_scaled_ev_usd": cum_scaled_ev,
            "cum_exec_count": cum_exec_count,
        }
        chain = _sha256_canonical(frame_payload)
        digests.append(int(chain, 16))

        # Strictly causal update AFTER step t's output has been hashed and emitted.
        if obs_cap is not None:
            past_captures.append(obs_cap)

    return digests


def _perturb_event_value(value: object, rng: random.Random, *, negate: bool) -> object:
    if isinstance(value, Mapping):
        return {k: _perturb_event_value(v, rng, negate=negate) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(_perturb_event_value(x, rng, negate=negate) for x in value)
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        if negate:
            return value.copy_negate() if isinstance(value, Decimal) else -value
        return value * rng.randint(2, 7) + rng.randint(1, 13)
    return value


def _encode_signal_prefix(fn: Callable[[Sequence], Sequence], rows: list, prefix_len: int) -> list[bytes]:
    out = fn(deepcopy(rows))
    if len(out) != len(rows):
        raise ValueError("causal signal function must return one value per frame")
    encoded: list[bytes] = []
    for idx, val in enumerate(out[:prefix_len]):
        if isinstance(val, Decimal) and val.is_finite():
            encoded.append(b"d" + _format_decimal(val).encode("ascii"))
        elif isinstance(val, Integral) and not isinstance(val, bool):
            encoded.append(b"i" + str(int(val)).encode("ascii"))
        else:
            raise ValueError(f"invalid causal output at index {idx}: {type(val).__name__}")
    return encoded


def _prefix_sha256(encoded_prefix: list[bytes]) -> str:
    h = hashlib.sha256()
    for item in encoded_prefix:
        h.update(len(item).to_bytes(4, "big"))
        h.update(item)
    return h.hexdigest()


def prove_causality(
    events: Sequence[Mapping[str, Any]] | None = None,
    *,
    cuts: Sequence[int] | None = None,
    seed: int = 0,
    config: QuietDaySuiteConfig | None = None,
    fn: Callable[[Sequence], Sequence] | None = None,
) -> dict[str, Any]:
    """Prove ``prefix_sha256`` causal invariance across 5 counterfactual suffix mutations.

    Holds prefix ``[0, cut)`` fixed and mutates suffix ``[cut, n)`` via
    ``truncate``, ``shuffle``, ``reverse``, ``negate``, and ``perturb``.
    """
    rows = list(sample_causal_quiet_day_events() if events is None else events)
    if len(rows) < 2:
        raise ValueError("prove_causality requires at least 2 historical event frames")
    seed = _strict_int(seed, "seed", 0)
    boundaries = (
        list(range(1, len(rows)))
        if cuts is None
        else sorted({_strict_int(c, "cut", 1, len(rows) - 1) for c in cuts})
    )
    if not boundaries:
        raise ValueError("provide at least one cut strictly between 0 and len(events)")

    signal_fn: Callable[[Sequence], Sequence] = (
        fn if fn is not None else (lambda seq: causal_quiet_day_series(seq, config=config))
    )

    baseline = _encode_signal_prefix(signal_fn, rows, len(rows))
    rng = random.Random(seed)
    prefix_hashes: dict[int, str] = {}
    perturbation_names = ("truncate", "shuffle", "reverse", "negate", "perturb")

    for cut in boundaries:
        prefix = rows[:cut]
        suffix = rows[cut:]
        shuffled = suffix.copy()
        rng.shuffle(shuffled)
        variants = {
            "truncate": [],
            "shuffle": shuffled,
            "reverse": suffix[::-1],
            "negate": [_perturb_event_value(r, rng, negate=True) for r in suffix],
            "perturb": [_perturb_event_value(r, rng, negate=False) for r in shuffled],
        }
        expected = baseline[:cut]
        prefix_hashes[cut] = _prefix_sha256(expected)
        for pname in perturbation_names:
            observed = _encode_signal_prefix(signal_fn, prefix + variants[pname], cut)
            if observed != expected:
                offending = next(
                    i for i, (before, after) in enumerate(zip(expected, observed)) if before != after
                )
                return {
                    "passed": False,
                    "prefix_sha256": prefix_hashes,
                    "cut": cut,
                    "perturbation": pname,
                    "offending_index": offending,
                    "actual_sha256": _prefix_sha256(observed),
                    "cuts_checked": len(prefix_hashes),
                    "perturbations_checked": perturbation_names,
                }

    return {
        "passed": True,
        "prefix_sha256": prefix_hashes,
        "offending_index": None,
        "cuts_checked": len(prefix_hashes),
        "perturbations_checked": perturbation_names,
    }


def _write_report_atomic(path: Path, report: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = _canonical_bytes(report) + b"\n"
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            temporary = Path(fh.name)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    """Atomic, host-path-free CLI for the Quiet-Day Structural Cashflow Extraction Suite."""
    parser = argparse.ArgumentParser(
        prog="python -m apex.quiet_day_yield_extractors",
        description="Offline Quiet-Day Structural Cashflow Extraction Suite (Lane A, paper/shadow only).",
    )
    parser.add_argument(
        "--offline-sample",
        action="store_true",
        required=True,
        help="Run built-in deterministic quiet-day 4-vertical sample (zero network).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Destination JSON path written atomically (host paths omitted from output).",
    )
    parser.add_argument(
        "--now-ms",
        type=int,
        default=SAMPLE_NOW_MS,
        help="Explicit UTC epoch millisecond clock (no wall-clock reads).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="full_json",
        help="Emit the full verified report JSON to stdout.",
    )
    args = parser.parse_args(argv)

    try:
        snapshot = sample_quiet_day_snapshot(args.now_ms)
        events = sample_causal_quiet_day_events(args.now_ms)
        report = evaluate_quiet_day_suite(
            snapshot,
            now_ms=args.now_ms,
            historical_events=events,
        )
    except (ValueError, InvalidOperation) as exc:
        parser.error(str(exc))

    _write_report_atomic(args.out, report)

    if args.full_json:
        print(_canonical_bytes(report).decode("ascii"))
    else:
        # Host-path-free stdout summary (emit only file basename, never host directories).
        print(
            _canonical_bytes({
                "out_file": args.out.name,
                "schema": report["schema"],
                "report_sha256": report["report_sha256"],
                "summary": report["summary"],
            }).decode("ascii")
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
