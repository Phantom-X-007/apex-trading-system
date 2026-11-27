"""Offline Multi-Regime MEV Bidding, PGA Game-Theory & Inclusion-Latency Optimizer.

Pure Lane A research / shadow module (``PAPER_SHADOW_ONLY = True``,
``LIVE_ORDER_CAPABLE = False``):
- ZERO imports from ``apex.live`` or wallet/signing libraries.
- ZERO network calls, ZERO private keys, ZERO wall-clock reads.
- Exact 60-digit ``decimal.Decimal`` arithmetic inside an isolated context
  (trapping ``InvalidOperation``, ``DivisionByZero``, and ``Overflow``).
- Fail closed on ``NaN``, ``Inf``, ``bool``, ``float``, stale/future clocks,
  negative latencies, non-positive gas limits, out-of-range bid shares, and
  secret/PII keys.

Mathematical Specification
--------------------------
1. **Regime 1 — Burned Priority Gas (HyperEVM ``999``):**
   Both ``base_fee`` and ``priority_fee`` are burned in HYPE. Enforces the
   small-block safety ceiling (``gas_limit <= min(max_tx_gas, 2_500_000)``),
   the on-chain ``minProfit > 0`` invariant (``I1``), and detects the silent
   daily budget choke::

       max_daily_gas_hype * hype_usd < max_daily_priority_spend_usd

   Inclusion decays with ``decision_latency_ms / block_time_ms`` (reaching ``0``
   when ``decision_latency_ms >= block_time_ms``, e.g. ``26s`` home-PC polling).

2. **Regime 2 — Public EIP-1559 PGA (Avalanche ``43114``, Flare ``14``, Polygon non-FastLane):**
   Symmetric ``k``-rival first-price Priority Gas Auction with valuation surplus
   ``V = gross - slippage - base_gas`` and losing revert gas ``R >= 0``::

       P_win(s) = f_lat * s^(k - 1)   (k >= 2; P_win = f_lat for k == 1)
       EV(s)    = P_win(s) * V * (1 - s) - (1 - P_win(s)) * R

   Exact first-order condition yields Bayes-Nash shading ``s_bn = (k - 1) / k``
   and revert-adjusted optimum ``s_adj = ((k - 1) / k) * (1 + R / V)``, capped
   by ``min(max_bid_share, (V - min_profit_usd) / V)``. Whenever ``EV(s*) <= 0``,
   the engine skips (never bids into negative EV).

3. **Regime 3 — 200ms Flashblocks Sub-Slots (X Layer ``196``, Base):**
   Models sharp superlinear sub-slot inclusion decay over ``sub_slot_ms = 200``::

       p_inclusion(lat) = (1 - lat / sub_slot_ms)^decay_exp   for lat < sub_slot_ms
                        = 0                                   for lat >= sub_slot_ms

   Automatically drops hopeless stale sends where
   ``P_win(s*) * win_net - (1 - P_win(s*)) * revert_gas <= 0`` BEFORE wasting a
   single wei of revert gas, and computes the exact break-even latency cutoff.

4. **Regime 4 — Sui Shared-Object PGA vs Shio SIP-19 Soft-Bundle Auctions:**
   Evaluates both:
   - Direct MIST gas-price priority (``SUI_DIRECT_PGA``) on shared-object contention,
   - Off-chain Shio SIP-19 backrun auction (``SUI_SHIO_SIP19``) with zero on-chain
     revert gas on loss,
   selecting whichever rail strictly maximizes expected net USD (ties favor
   ``SUI_SHIO_SIP19`` for zero revert risk).

5. **Regime 5 — 300ms Sealed-Bid OEV Auctions (FastLane Atlas / Chainlink SVR / RedStone Atom):**
   Exact piecewise-linear empirical incumbent quantile CDF ``P_win(s)``
   (anchored in the ``75%–90%`` incumbent band) solved globally across every
   segment's concave quadratic vertex and knots, enforcing a hard minimum net
   profit floor ``>= $1.00`` and verifying ``0%`` revert risk when losing
   bundles are never included on-chain.

6. **Latency-Value Calculator (``value_of_latency_ms``):**
   Quantifies exact expected ``$/day`` lift from shaving ``100ms`` of latency
   per regime, proves why Tokyo ``<15ms`` private RPC lifts HyperEVM from
   ``$0/d`` at ``26s`` into positive EV, and computes the exact break-even gross
   capture threshold where a ``$1,028/mo`` dedicated node beats a ``$50/mo`` VPS.

7. **Causality Proof & Tamper-Evident Suite:**
   - ``evaluate_pga_suite(scenarios, now_ms)`` produces a canonical report with
     ``report_sha256`` verified in constant time by ``verify_pga_report``.
   - ``prove_causality`` proves ``prefix_sha256`` invariance over 5 suffix
     counterfactuals (``truncate``, ``shuffle``, ``reverse``, ``negate``,
     ``perturb``).
   - Host-path-free atomic CLI::

       python -m apex.mev_gas_and_pga_game_theory --offline-sample --out state/mev_pga_game_theory.json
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
from dataclasses import asdict, dataclass, replace
from decimal import (
    ROUND_FLOOR,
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

# --------------------------------------------------------------------------- module boundaries

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
SCHEMA = "apex.mev_gas_and_pga_game_theory.v1"
THREE_PLANE_ISOLATED = True

# --------------------------------------------------------------------------- constants

_D = Decimal
Numeric = Decimal | int | str

_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_HUNDRED = _D("100")
_GWEI_TO_UNIT = _D("1e-9")
_MIST_PER_SUI = _D("1000000000")
_JSON_QUANTUM = _D("1e-18")
_INPUT_MAX = _D(10) ** 24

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

# Ordering regimes
REGIME_BURNED_PRIORITY_GAS = "burned_priority_gas"
REGIME_PUBLIC_EIP1559_PGA = "public_eip1559_pga"
REGIME_FLASHBLOCKS_200MS = "flashblocks_200ms"
REGIME_SUI_PGA_SHIO = "sui_pga_shio"
REGIME_SEALED_BID_OEV = "sealed_bid_oev"

ALL_REGIMES: tuple[str, ...] = (
    REGIME_BURNED_PRIORITY_GAS,
    REGIME_PUBLIC_EIP1559_PGA,
    REGIME_FLASHBLOCKS_200MS,
    REGIME_SUI_PGA_SHIO,
    REGIME_SEALED_BID_OEV,
)

ACTION_BID = "BID"
ACTION_SKIP = "SKIP"

RAIL_DIRECT_PGA = "DIRECT_PGA"
RAIL_BURNED_PRIORITY = "BURNED_PRIORITY"
RAIL_FLASHBLOCKS = "FLASHBLOCKS"
RAIL_SUI_DIRECT_PGA = "SUI_DIRECT_PGA"
RAIL_SUI_SHIO_SIP19 = "SUI_SHIO_SIP19"
RAIL_SEALED_OEV = "SEALED_OEV"
RAIL_NONE = "NONE"

INFRA_TIER_VPS = "VPS"
INFRA_TIER_DEDICATED_NODE = "DEDICATED_NODE"

# Protocol & chain constants
HYPEREVM_CHAIN_ID = 999
AVALANCHE_CHAIN_ID = 43114
FLARE_CHAIN_ID = 14
POLYGON_CHAIN_ID = 137
XLAYER_CHAIN_ID = 196
BASE_CHAIN_ID = 8453

HYPEREVM_SMALL_BLOCK_GAS_LIMIT = 3_000_000
HYPEREVM_MAX_TX_GAS = 2_500_000
HYPEREVM_BLOCK_TIME_MS = _D("1000")

FLASHBLOCKS_SUB_SLOT_MS = _D("200")
FLASHBLOCKS_DEFAULT_DECAY_EXP = 2

SUI_CHECKPOINT_MS = _D("400")
SHIO_AUCTION_WINDOW_MS = _D("200")

SEALED_OEV_WINDOW_MS = _D("300")
HARD_OEV_MIN_NET_USD = _D("1.00")

DEFAULT_VPS_MONTHLY_USD = _D("50.00")
DEFAULT_DEDICATED_NODE_MONTHLY_USD = _D("1028.00")
DEFAULT_DAYS_PER_MONTH = _D("30")

DEFAULT_MAX_AGE_MS = 5_000
SAMPLE_NOW_MS = 1_795_737_600_000  # 2026-11-27T00:00:00Z
_MAX_EPOCH_MS = 253_402_300_799_999
_MAX_RIVAL_COUNT = 10_000
_MAX_GAS_LIMIT = 1_000_000_000

_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,96}$")
_WIN_PATH_RE = re.compile(r"(?:^|[\s'\"])[A-Za-z]:[\\/]")
_UNC_PATH_RE = re.compile(r"\\\\[A-Za-z0-9._-]+\\")
_POSIX_HOST_PATH_RE = re.compile(r"(?:^|[\s'\"])/(?:home|Users|root|var|etc|opt|srv|tmp|mnt|private)/")
_HEX64_RE = re.compile(r"(?<![0-9a-fA-F])0x[0-9a-fA-F]{64}(?![0-9a-fA-F])")

_FORBIDDEN_KEYS: frozenset[str] = frozenset({
    "apikey", "apisecret", "accesstoken", "accesskey", "authorization", "authtoken",
    "bearertoken", "clientsecret", "credential", "credentials", "deployerkey",
    "hlmainnetagentkey", "hltestnetkey", "mnemonic", "operatorkey", "passphrase",
    "password", "privatekey", "refreshtoken", "secret", "secretkey", "seedphrase",
    "signingkey", "solverkey", "token", "walletkey", "walletprivatekey",
    "customerid", "customer", "customers", "customeremail", "customerwallet",
    "customerorders", "email", "phone", "ssn", "passport", "kyc", "pii",
})
_FORBIDDEN_PREFIXES: tuple[str, ...] = ("customer",)

__all__ = [
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "EXECUTION_MODE",
    "SCHEMA",
    "THREE_PLANE_ISOLATED",
    "REGIME_BURNED_PRIORITY_GAS",
    "REGIME_PUBLIC_EIP1559_PGA",
    "REGIME_FLASHBLOCKS_200MS",
    "REGIME_SUI_PGA_SHIO",
    "REGIME_SEALED_BID_OEV",
    "ALL_REGIMES",
    "ACTION_BID",
    "ACTION_SKIP",
    "RAIL_DIRECT_PGA",
    "RAIL_BURNED_PRIORITY",
    "RAIL_FLASHBLOCKS",
    "RAIL_SUI_DIRECT_PGA",
    "RAIL_SUI_SHIO_SIP19",
    "RAIL_SEALED_OEV",
    "RAIL_NONE",
    "INFRA_TIER_VPS",
    "INFRA_TIER_DEDICATED_NODE",
    "HYPEREVM_CHAIN_ID",
    "AVALANCHE_CHAIN_ID",
    "FLARE_CHAIN_ID",
    "POLYGON_CHAIN_ID",
    "XLAYER_CHAIN_ID",
    "BASE_CHAIN_ID",
    "HYPEREVM_SMALL_BLOCK_GAS_LIMIT",
    "HYPEREVM_MAX_TX_GAS",
    "HYPEREVM_BLOCK_TIME_MS",
    "FLASHBLOCKS_SUB_SLOT_MS",
    "SUI_CHECKPOINT_MS",
    "SHIO_AUCTION_WINDOW_MS",
    "SEALED_OEV_WINDOW_MS",
    "HARD_OEV_MIN_NET_USD",
    "DEFAULT_VPS_MONTHLY_USD",
    "DEFAULT_DEDICATED_NODE_MONTHLY_USD",
    "DEFAULT_DAYS_PER_MONTH",
    "DEFAULT_MAX_AGE_MS",
    "SAMPLE_NOW_MS",
    "RivalBidQuantiles",
    "BidScenario",
    "RailEvaluation",
    "BidDecision",
    "LatencyValueReport",
    "optimize_mev_bid",
    "value_of_latency_ms",
    "causal_pga_digest_series",
    "prove_causality",
    "evaluate_pga_suite",
    "verify_pga_report",
    "sample_pga_scenarios",
    "main",
]

# --------------------------------------------------------------------------- strict validation helpers


def _check_forbidden_keys(mapping: Mapping[str, Any]) -> None:
    for raw_key in mapping:
        if not isinstance(raw_key, str):
            raise ValueError("mapping keys must be strings")
        norm = re.sub(r"[^a-z0-9]", "", raw_key.lower())
        if norm in _FORBIDDEN_KEYS or any(norm.startswith(p) for p in _FORBIDDEN_PREFIXES):
            raise ValueError(f"forbidden credential/PII key rejected: {raw_key!r}")


def _assert_safe_identifier(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    text = value.strip()
    if _WIN_PATH_RE.search(text) or _UNC_PATH_RE.search(text) or _POSIX_HOST_PATH_RE.search(text):
        raise ValueError(f"{name} must not contain host filesystem paths")
    if _HEX64_RE.search(text):
        raise ValueError(f"{name} must not contain 64-hex key/hash literals")
    if not _IDENTIFIER_RE.match(text):
        raise ValueError(f"{name} contains disallowed characters: {text!r}")
    return text


def _dec(
    value: object,
    name: str,
    *,
    min_value: Decimal | None = _ZERO,
    max_value: Decimal | None = _INPUT_MAX,
    strictly_positive: bool = False,
) -> Decimal:
    """Strictly parse Decimal, int, or decimal string; fail closed on bool/float/NaN/Inf."""
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError(f"{name} must be Decimal, int, or decimal string (got {type(value).__name__})")
    if isinstance(value, Decimal):
        num = value
    elif isinstance(value, Integral):
        num = _D(int(value))
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError(f"{name} must be a non-empty decimal string")
        try:
            num = _D(stripped)
        except InvalidOperation:
            raise ValueError(f"{name} is not a valid finite decimal: {value!r}") from None
    else:
        raise ValueError(f"{name} must be Decimal, int, or decimal string (got {type(value).__name__})")

    if not num.is_finite():
        raise ValueError(f"{name} must be finite (got {num})")
    with localcontext(_CTX):
        num = num + _ZERO
        if strictly_positive and num <= _ZERO:
            raise ValueError(f"{name} must be strictly positive (got {num})")
        if min_value is not None and num < min_value:
            raise ValueError(f"{name} must be >= {min_value} (got {num})")
        if max_value is not None and num > max_value:
            raise ValueError(f"{name} must be <= {max_value} (got {num})")
    return num


def _strict_int(value: object, name: str, minimum: int, maximum: int = _MAX_EPOCH_MS) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral):
        raise ValueError(f"{name} must be an integer (got {type(value).__name__})")
    out = int(value)
    if out < minimum or out > maximum:
        raise ValueError(f"{name} must be in [{minimum}, {maximum}] (got {out})")
    return out


def _strict_bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a bool (got {type(value).__name__})")
    return value


def _pow_int(base: Decimal, exp: int) -> Decimal:
    """Exact non-negative integer power inside 60-digit context."""
    if exp < 0:
        raise ValueError("exponent must be non-negative")
    if exp == 0:
        return _ONE
    if base == _ZERO:
        return _ZERO
    with localcontext(_CTX):
        return base ** exp


def _format_decimal(value: Decimal) -> str:
    if not value.is_finite():
        raise ValueError(f"cannot serialize non-finite Decimal: {value}")
    with localcontext(_JSON_CTX):
        q = value.quantize(_JSON_QUANTUM, rounding=ROUND_HALF_EVEN)
        if q == _ZERO:
            return "0"
        text = format(q, "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return text if text != "-0" else "0"


def _json_value(obj: Any) -> Any:
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, Decimal):
        return _format_decimal(obj)
    if isinstance(obj, Integral):
        return int(obj)
    if isinstance(obj, float):
        raise ValueError("float values are forbidden in exact-Decimal serialized output")
    if isinstance(obj, str):
        if _WIN_PATH_RE.search(obj) or _UNC_PATH_RE.search(obj) or _POSIX_HOST_PATH_RE.search(obj):
            raise ValueError("host filesystem path detected in serialized output")
        return obj
    if hasattr(obj, "__dataclass_fields__"):
        return _json_value(asdict(obj))
    if isinstance(obj, Mapping):
        return {str(k): _json_value(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_value(x) for x in obj]
    raise TypeError(f"unsupported value for canonical JSON: {type(obj).__name__}")


def _canonical_bytes(payload: Any) -> bytes:
    return json.dumps(
        _json_value(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("ascii")


def _sha256_canonical(payload: Any) -> str:
    return hashlib.sha256(_canonical_bytes(payload)).hexdigest()


# --------------------------------------------------------------------------- data models


@dataclass(frozen=True)
class RivalBidQuantiles:
    """Piecewise-linear empirical rival bid-share CDF anchored at 6 quantiles."""

    p0: Decimal
    p25: Decimal
    p50: Decimal
    p75: Decimal
    p90: Decimal
    p100: Decimal

    def __post_init__(self) -> None:
        vals = (
            _dec(self.p0, "p0", min_value=_ZERO, max_value=_ONE),
            _dec(self.p25, "p25", min_value=_ZERO, max_value=_ONE),
            _dec(self.p50, "p50", min_value=_ZERO, max_value=_ONE),
            _dec(self.p75, "p75", min_value=_ZERO, max_value=_ONE),
            _dec(self.p90, "p90", min_value=_ZERO, max_value=_ONE),
            _dec(self.p100, "p100", min_value=_ZERO, max_value=_ONE),
        )
        for name, v in zip(("p0", "p25", "p50", "p75", "p90", "p100"), vals):
            object.__setattr__(self, name, v)
        if not (vals[0] <= vals[1] <= vals[2] <= vals[3] <= vals[4] <= vals[5]):
            raise ValueError("rival bid quantiles must be non-decreasing within [0, 1]")

    @classmethod
    def empirical_oev_incumbent(cls) -> RivalBidQuantiles:
        """Empirical FastLane Atlas / Chainlink SVR / RedStone Atom incumbent quantiles (75%-90% core)."""
        return cls(
            p0=_D("0.60"),
            p25=_D("0.75"),
            p50=_D("0.80"),
            p75=_D("0.85"),
            p90=_D("0.90"),
            p100=_D("0.95"),
        )

    @classmethod
    def empirical_shio_incumbent(cls) -> RivalBidQuantiles:
        """Empirical Sui Shio SIP-19 soft-bundle backrun incumbent quantiles."""
        return cls(
            p0=_D("0.30"),
            p25=_D("0.45"),
            p50=_D("0.58"),
            p75=_D("0.70"),
            p90=_D("0.80"),
            p100=_D("0.90"),
        )

    def knots(self) -> tuple[tuple[Decimal, Decimal], ...]:
        return (
            (self.p0, _D("0.00")),
            (self.p25, _D("0.25")),
            (self.p50, _D("0.50")),
            (self.p75, _D("0.75")),
            (self.p90, _D("0.90")),
            (self.p100, _D("1.00")),
        )

    def win_probability(self, bid_share: Decimal) -> Decimal:
        """Evaluate piecewise-linear CDF P(S_rival <= bid_share) in exact Decimal."""
        s = _dec(bid_share, "bid_share", min_value=_ZERO, max_value=_ONE)
        pts = self.knots()
        if s < pts[0][0]:
            return _ZERO
        if s >= pts[-1][0]:
            return _ONE
        with localcontext(_CTX):
            # Walk knots left-to-right; handle flat point-mass steps cleanly.
            for idx in range(len(pts) - 1):
                x0, y0 = pts[idx]
                x1, y1 = pts[idx + 1]
                if x0 == x1:
                    if s == x0:
                        # Continue to capture full mass at equal knot
                        continue
                    continue
                if x0 <= s <= x1:
                    if s == x1:
                        # Return highest cumulative probability at x1 if next knots tie
                        prob = y1
                        j = idx + 1
                        while j + 1 < len(pts) and pts[j + 1][0] == x1:
                            j += 1
                            prob = pts[j][1]
                        return prob
                    frac = (s - x0) / (x1 - x0)
                    return y0 + frac * (y1 - y0)
        return _ONE

    def blend_observed(self, observations: Sequence[Decimal], *, prior_weight: int = 4) -> RivalBidQuantiles:
        """Strictly causal empirical quantile update blending prior knots with past observations."""
        if not observations:
            return self
        obs_sorted = sorted(_dec(x, "observed_rival_share", min_value=_ZERO, max_value=_ONE) for x in observations)
        n = len(obs_sorted)
        pw = _strict_int(prior_weight, "prior_weight", 1, 1000)

        def _emp_q(q: Decimal) -> Decimal:
            if n == 1:
                return obs_sorted[0]
            with localcontext(_CTX):
                pos = q * _D(n - 1)
                lo = int(pos.to_integral_value(rounding=ROUND_FLOOR))
                hi = min(n - 1, lo + 1)
                frac = pos - _D(lo)
                return obs_sorted[lo] + frac * (obs_sorted[hi] - obs_sorted[lo])

        with localcontext(_CTX):
            denom = _D(pw + n)
            w_prior = _D(pw) / denom
            w_emp = _D(n) / denom
            raw = [
                w_prior * prior_val + w_emp * _emp_q(q)
                for prior_val, q in self.knots()
            ]
            # Guarantee monotonicity after blending
            mono: list[Decimal] = []
            prev = _ZERO
            for val in raw:
                clamped = min(_ONE, max(prev, val))
                mono.append(clamped)
                prev = clamped
        return RivalBidQuantiles(*mono)


@dataclass(frozen=True)
class BidScenario:
    """Unified immutable input specification for any of the 5 MEV ordering regimes."""

    scenario_id: str
    regime: str
    chain_id: int | str
    venue: str
    gross_profit_usd: Numeric
    slippage_usd: Numeric = _D("0")
    base_gas_usd: Numeric = _D("0")
    revert_gas_usd: Numeric = _D("0")
    gas_limit: int = 450_000
    min_profit_usd: Numeric = _D("0.50")
    max_bid_share: Numeric = _D("0.50")
    decision_latency_ms: Numeric = _D("15")
    observed_ms: int = SAMPLE_NOW_MS
    max_age_ms: int = DEFAULT_MAX_AGE_MS
    rival_count: int = 3
    block_time_ms: Numeric = HYPEREVM_BLOCK_TIME_MS

    # Regime 1 (HyperEVM burned priority gas)
    base_fee_gwei: Numeric = _D("0.10")
    bid_floor_gwei: Numeric = _D("0.01")
    max_priority_gwei: Numeric = _D("50000")
    hype_usd: Numeric = _D("25.00")
    target_bid_share: Numeric = _D("0.30")
    max_tx_gas: int = HYPEREVM_MAX_TX_GAS
    max_daily_gas_hype: Numeric = _D("0.50")
    max_daily_priority_spend_usd: Numeric = _D("250.00")
    daily_gas_spent_hype: Numeric = _D("0")
    daily_priority_spent_usd: Numeric = _D("0")
    onchain_min_profit_guard_usd: Numeric | None = None

    # Regime 3 (200ms Flashblocks)
    sub_slot_ms: Numeric = FLASHBLOCKS_SUB_SLOT_MS
    latency_decay_exponent: int = FLASHBLOCKS_DEFAULT_DECAY_EXP

    # Regime 4 (Sui PGA + Shio SIP-19)
    sui_usd: Numeric = _D("3.00")
    sui_reference_gas_price_mist: int = 1_000
    sui_max_gas_price_mist: int = 50_000_000
    sui_checkpoint_ms: Numeric = SUI_CHECKPOINT_MS
    shio_available: bool = True
    shio_auction_window_ms: Numeric = SHIO_AUCTION_WINDOW_MS
    shio_bid_share_cap: Numeric = _D("0.85")
    shio_protocol_fee_share: Numeric = _D("0")
    shio_rival_quantiles: RivalBidQuantiles | None = None

    # Regime 5 (300ms Sealed-Bid OEV)
    oev_window_ms: Numeric = SEALED_OEV_WINDOW_MS
    loser_included_onchain: bool = False
    oev_rival_quantiles: RivalBidQuantiles | None = None

    # Optional realized post-auction observation (used strictly for causal updates at t' > t)
    observed_rival_share: Numeric | None = None


@dataclass(frozen=True)
class RailEvaluation:
    """Per-rail economic evaluation (used by Sui PGA vs Shio comparison)."""

    rail: str
    feasible: bool
    optimal_bid_share: Decimal
    bid_cost_usd: Decimal
    p_win: Decimal
    net_profit_if_won_usd: Decimal
    expected_revert_loss_usd: Decimal
    expected_net_usd: Decimal
    gas_price_mist: int | None = None
    skip_reason: str | None = None


@dataclass(frozen=True)
class BidDecision:
    """Exact Decimal optimal bid decision for a single MEV scenario."""

    scenario_id: str
    regime: str
    chain_id: int | str
    venue: str
    action: str
    should_submit: bool
    selected_rail: str
    gross_profit_usd: Decimal
    net_surplus_before_bid_usd: Decimal
    optimal_bid_share: Decimal
    unadjusted_bn_bid_share: Decimal
    optimal_bid_usd: Decimal
    optimal_priority_gwei: Decimal | None
    total_gas_burned_usd: Decimal | None
    p_inclusion: Decimal
    p_win: Decimal
    net_profit_if_won_usd: Decimal
    expected_revert_loss_usd: Decimal
    expected_net_usd: Decimal
    revert_gas_saved_usd: Decimal
    min_profit_floor_usd: Decimal
    small_block_safe: bool | None
    budget_choke_detected: bool
    effective_daily_budget_usd: Decimal | None
    budget_choke_shortfall_usd: Decimal
    zero_revert_verified: bool
    revert_risk_pct: Decimal
    max_profitable_latency_ms: Decimal | None
    sui_direct_pga: RailEvaluation | None
    sui_shio_sip19: RailEvaluation | None
    skip_reasons: tuple[str, ...]
    observed_ms: int
    evaluated_at_ms: int


@dataclass(frozen=True)
class LatencyValueReport:
    """Exact $/day latency-value & VPS vs dedicated-node break-even report."""

    scenario_id: str
    regime: str
    venue: str
    baseline_latency_ms: Decimal
    improved_latency_ms: Decimal
    latency_saved_ms: Decimal
    daily_opportunities: Decimal
    baseline_action: str
    improved_action: str
    baseline_ev_per_opp_usd: Decimal
    improved_ev_per_opp_usd: Decimal
    baseline_daily_ev_usd: Decimal
    improved_daily_ev_usd: Decimal
    daily_ev_lift_usd: Decimal
    monthly_ev_lift_usd: Decimal
    shave_100ms_daily_lift_usd: Decimal
    normalized_lift_per_100ms_daily_usd: Decimal
    vps_monthly_cost_usd: Decimal
    dedicated_node_monthly_cost_usd: Decimal
    infra_cost_delta_monthly_usd: Decimal
    infra_cost_delta_daily_usd: Decimal
    vps_net_monthly_usd: Decimal
    dedicated_net_monthly_usd: Decimal
    net_upgrade_gain_monthly_usd: Decimal
    recommended_infra_tier: str
    breakeven_daily_opportunities: Decimal | None
    breakeven_daily_gross_capture_usd: Decimal | None
    breakeven_monthly_gross_capture_usd: Decimal | None


# --------------------------------------------------------------------------- coercion & validation


def _coerce_quantiles(raw: object, default_factory: Callable[[], RivalBidQuantiles]) -> RivalBidQuantiles:
    if raw is None:
        return default_factory()
    if isinstance(raw, RivalBidQuantiles):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        return RivalBidQuantiles(
            p0=_dec(raw["p0"], "p0", min_value=_ZERO, max_value=_ONE),
            p25=_dec(raw["p25"], "p25", min_value=_ZERO, max_value=_ONE),
            p50=_dec(raw["p50"], "p50", min_value=_ZERO, max_value=_ONE),
            p75=_dec(raw["p75"], "p75", min_value=_ZERO, max_value=_ONE),
            p90=_dec(raw["p90"], "p90", min_value=_ZERO, max_value=_ONE),
            p100=_dec(raw["p100"], "p100", min_value=_ZERO, max_value=_ONE),
        )
    raise ValueError(f"rival quantiles must be RivalBidQuantiles or mapping (got {type(raw).__name__})")


def _coerce_scenario(raw: BidScenario | Mapping[str, object]) -> BidScenario:
    if isinstance(raw, BidScenario):
        data: dict[str, Any] = {
            f: getattr(raw, f) for f in BidScenario.__dataclass_fields__
        }
    elif isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        unknown = set(raw) - set(BidScenario.__dataclass_fields__)
        if unknown:
            raise ValueError(f"unknown scenario field(s): {sorted(unknown)}")
        data = dict(raw)
    else:
        raise ValueError(f"scenario must be BidScenario or mapping (got {type(raw).__name__})")

    required = ("scenario_id", "regime", "chain_id", "venue", "gross_profit_usd")
    for req in required:
        if req not in data:
            raise ValueError(f"missing required scenario field: {req}")

    scenario_id = _assert_safe_identifier(data["scenario_id"], "scenario_id")
    regime = _assert_safe_identifier(data["regime"], "regime")
    if regime not in ALL_REGIMES:
        raise ValueError(f"unsupported regime {regime!r}; expected one of {ALL_REGIMES}")

    raw_chain = data["chain_id"]
    if isinstance(raw_chain, bool):
        raise ValueError("chain_id must not be a bool")
    if isinstance(raw_chain, Integral):
        chain_id: int | str = _strict_int(raw_chain, "chain_id", 1, 10**12)
    elif isinstance(raw_chain, str):
        chain_id = _assert_safe_identifier(raw_chain, "chain_id")
    else:
        raise ValueError(f"chain_id must be int or str (got {type(raw_chain).__name__})")

    venue = _assert_safe_identifier(data["venue"], "venue")
    gross_profit_usd = _dec(data["gross_profit_usd"], "gross_profit_usd", min_value=_ZERO)
    slippage_usd = _dec(data.get("slippage_usd", _ZERO), "slippage_usd", min_value=_ZERO)
    base_gas_usd = _dec(data.get("base_gas_usd", _ZERO), "base_gas_usd", min_value=_ZERO)
    revert_gas_usd = _dec(data.get("revert_gas_usd", _ZERO), "revert_gas_usd", min_value=_ZERO)
    gas_limit = _strict_int(data.get("gas_limit", 450_000), "gas_limit", 1, _MAX_GAS_LIMIT)
    min_profit_usd = _dec(data.get("min_profit_usd", _D("0.50")), "min_profit_usd", min_value=_ZERO)
    max_bid_share = _dec(data.get("max_bid_share", _D("0.50")), "max_bid_share", min_value=_ZERO, max_value=_ONE)
    decision_latency_ms = _dec(data.get("decision_latency_ms", _D("15")), "decision_latency_ms", min_value=_ZERO)
    observed_ms = _strict_int(data.get("observed_ms", SAMPLE_NOW_MS), "observed_ms", 0, _MAX_EPOCH_MS)
    max_age_ms = _strict_int(data.get("max_age_ms", DEFAULT_MAX_AGE_MS), "max_age_ms", 0, 86_400_000)
    rival_count = _strict_int(data.get("rival_count", 3), "rival_count", 1, _MAX_RIVAL_COUNT)
    block_time_ms = _dec(data.get("block_time_ms", HYPEREVM_BLOCK_TIME_MS), "block_time_ms", strictly_positive=True)

    # Regime 1
    base_fee_gwei = _dec(data.get("base_fee_gwei", _D("0.10")), "base_fee_gwei", min_value=_ZERO)
    bid_floor_gwei = _dec(data.get("bid_floor_gwei", _D("0.01")), "bid_floor_gwei", min_value=_ZERO)
    max_priority_gwei = _dec(data.get("max_priority_gwei", _D("50000")), "max_priority_gwei", min_value=_ZERO)
    if max_priority_gwei < bid_floor_gwei:
        raise ValueError("max_priority_gwei must be >= bid_floor_gwei")
    hype_usd = _dec(data.get("hype_usd", _D("25.00")), "hype_usd", strictly_positive=True)
    target_bid_share = _dec(data.get("target_bid_share", _D("0.30")), "target_bid_share", min_value=_ZERO, max_value=_ONE)
    max_tx_gas = _strict_int(data.get("max_tx_gas", HYPEREVM_MAX_TX_GAS), "max_tx_gas", 1, _MAX_GAS_LIMIT)
    max_daily_gas_hype = _dec(data.get("max_daily_gas_hype", _D("0.50")), "max_daily_gas_hype", min_value=_ZERO)
    max_daily_priority_spend_usd = _dec(
        data.get("max_daily_priority_spend_usd", _D("250.00")), "max_daily_priority_spend_usd", min_value=_ZERO
    )
    daily_gas_spent_hype = _dec(data.get("daily_gas_spent_hype", _ZERO), "daily_gas_spent_hype", min_value=_ZERO)
    daily_priority_spent_usd = _dec(
        data.get("daily_priority_spent_usd", _ZERO), "daily_priority_spent_usd", min_value=_ZERO
    )
    raw_guard = data.get("onchain_min_profit_guard_usd")
    onchain_guard = (
        _dec(raw_guard, "onchain_min_profit_guard_usd", strictly_positive=True)
        if raw_guard is not None
        else None
    )

    # Regime 3
    sub_slot_ms = _dec(data.get("sub_slot_ms", FLASHBLOCKS_SUB_SLOT_MS), "sub_slot_ms", strictly_positive=True)
    latency_decay_exponent = _strict_int(
        data.get("latency_decay_exponent", FLASHBLOCKS_DEFAULT_DECAY_EXP), "latency_decay_exponent", 1, 10
    )

    # Regime 4
    sui_usd = _dec(data.get("sui_usd", _D("3.00")), "sui_usd", strictly_positive=True)
    sui_ref_mist = _strict_int(data.get("sui_reference_gas_price_mist", 1_000), "sui_reference_gas_price_mist", 1, 10**12)
    sui_max_mist = _strict_int(data.get("sui_max_gas_price_mist", 50_000_000), "sui_max_gas_price_mist", sui_ref_mist, 10**15)
    sui_checkpoint_ms = _dec(data.get("sui_checkpoint_ms", SUI_CHECKPOINT_MS), "sui_checkpoint_ms", strictly_positive=True)
    shio_available = _strict_bool(data.get("shio_available", True), "shio_available")
    shio_window_ms = _dec(
        data.get("shio_auction_window_ms", SHIO_AUCTION_WINDOW_MS), "shio_auction_window_ms", strictly_positive=True
    )
    shio_cap = _dec(data.get("shio_bid_share_cap", _D("0.85")), "shio_bid_share_cap", min_value=_ZERO, max_value=_ONE)
    shio_fee = _dec(data.get("shio_protocol_fee_share", _ZERO), "shio_protocol_fee_share", min_value=_ZERO, max_value=_ONE)
    if shio_fee >= _ONE:
        raise ValueError("shio_protocol_fee_share must be < 1")
    shio_quantiles = (
        _coerce_quantiles(data["shio_rival_quantiles"], RivalBidQuantiles.empirical_shio_incumbent)
        if data.get("shio_rival_quantiles") is not None
        else None
    )

    # Regime 5
    oev_window_ms = _dec(data.get("oev_window_ms", SEALED_OEV_WINDOW_MS), "oev_window_ms", strictly_positive=True)
    loser_included = _strict_bool(data.get("loser_included_onchain", False), "loser_included_onchain")
    oev_quantiles = (
        _coerce_quantiles(data["oev_rival_quantiles"], RivalBidQuantiles.empirical_oev_incumbent)
        if data.get("oev_rival_quantiles") is not None
        else None
    )

    raw_obs = data.get("observed_rival_share")
    obs_share = (
        _dec(raw_obs, "observed_rival_share", min_value=_ZERO, max_value=_ONE)
        if raw_obs is not None
        else None
    )

    return BidScenario(
        scenario_id=scenario_id,
        regime=regime,
        chain_id=chain_id,
        venue=venue,
        gross_profit_usd=gross_profit_usd,
        slippage_usd=slippage_usd,
        base_gas_usd=base_gas_usd,
        revert_gas_usd=revert_gas_usd,
        gas_limit=gas_limit,
        min_profit_usd=min_profit_usd,
        max_bid_share=max_bid_share,
        decision_latency_ms=decision_latency_ms,
        observed_ms=observed_ms,
        max_age_ms=max_age_ms,
        rival_count=rival_count,
        block_time_ms=block_time_ms,
        base_fee_gwei=base_fee_gwei,
        bid_floor_gwei=bid_floor_gwei,
        max_priority_gwei=max_priority_gwei,
        hype_usd=hype_usd,
        target_bid_share=target_bid_share,
        max_tx_gas=max_tx_gas,
        max_daily_gas_hype=max_daily_gas_hype,
        max_daily_priority_spend_usd=max_daily_priority_spend_usd,
        daily_gas_spent_hype=daily_gas_spent_hype,
        daily_priority_spent_usd=daily_priority_spent_usd,
        onchain_min_profit_guard_usd=onchain_guard,
        sub_slot_ms=sub_slot_ms,
        latency_decay_exponent=latency_decay_exponent,
        sui_usd=sui_usd,
        sui_reference_gas_price_mist=sui_ref_mist,
        sui_max_gas_price_mist=sui_max_mist,
        sui_checkpoint_ms=sui_checkpoint_ms,
        shio_available=shio_available,
        shio_auction_window_ms=shio_window_ms,
        shio_bid_share_cap=shio_cap,
        shio_protocol_fee_share=shio_fee,
        shio_rival_quantiles=shio_quantiles,
        oev_window_ms=oev_window_ms,
        loser_included_onchain=loser_included,
        oev_rival_quantiles=oev_quantiles,
        observed_rival_share=obs_share,
    )


def _validate_clock(observed_ms: int, now_ms: int, max_age_ms: int) -> None:
    if observed_ms > now_ms:
        raise ValueError(f"future-dated telemetry rejected: observed_ms={observed_ms} > now_ms={now_ms}")
    age = now_ms - observed_ms
    if age > max_age_ms:
        raise ValueError(f"stale telemetry rejected: age_ms={age} > max_age_ms={max_age_ms}")


# --------------------------------------------------------------------------- shared exact optimization kernels


def _solve_piecewise_sealed_auction(
    net_surplus_usd: Decimal,
    revert_gas_usd: Decimal,
    max_bid_share_cap: Decimal,
    min_net_floor_usd: Decimal,
    quantiles: RivalBidQuantiles,
    arrival_prob: Decimal,
    fee_share: Decimal = _ZERO,
) -> tuple[bool, Decimal, Decimal, Decimal, Decimal, Decimal, str | None]:
    """Provably exact global Bayes-Nash optimizer over a piecewise-linear rival CDF.

    Returns ``(feasible, s_star, p_win, win_net, exp_revert_loss, ev, skip_reason)``.
    """
    with localcontext(_CTX):
        if arrival_prob <= _ZERO:
            return False, _ZERO, _ZERO, _ZERO, revert_gas_usd, -revert_gas_usd, "AUCTION_WINDOW_MISSED"
        if net_surplus_usd <= _ZERO:
            return False, _ZERO, _ZERO, _ZERO, _ZERO, _ZERO, "NON_POSITIVE_SURPLUS"
        keep_mult = _ONE - fee_share
        max_possible_net = net_surplus_usd * keep_mult
        if max_possible_net < min_net_floor_usd:
            return False, _ZERO, _ZERO, max_possible_net, _ZERO, _ZERO, "BELOW_MIN_NET_FLOOR"

        with localcontext(_CTX) as floor_ctx:
            floor_ctx.rounding = ROUND_FLOOR
            s_afford = (max_possible_net - min_net_floor_usd) / max_possible_net
        s_cap = min(max_bid_share_cap, s_afford)
        if s_cap < _ZERO:
            return False, _ZERO, _ZERO, _ZERO, _ZERO, _ZERO, "BELOW_MIN_NET_FLOOR"

        candidates: list[Decimal] = [_ZERO, s_cap]
        pts = quantiles.knots()
        for x, _y in pts:
            if _ZERO <= x <= s_cap:
                candidates.append(x)

        v_eff = max_possible_net
        for idx in range(len(pts) - 1):
            a, p_a = pts[idx]
            b, p_b = pts[idx + 1]
            if b <= a or a >= s_cap:
                continue
            slope = (p_b - p_a) / (b - a)
            if slope <= _ZERO:
                continue
            # EV(s) = arrival_prob * (p_a + m*(s - a)) * (v_eff*(1 - s) + R) - R
            # dEV/ds = 0 => s_vertex = ((v_eff + R)/v_eff + a - p_a/m) / 2
            s_vertex = ((v_eff + revert_gas_usd) / v_eff + a - p_a / slope) / _TWO
            lo = max(_ZERO, a)
            hi = min(s_cap, b)
            if lo <= s_vertex <= hi:
                candidates.append(s_vertex)

        best_s = _ZERO
        best_p = _ZERO
        best_win_net = _ZERO
        best_rev = revert_gas_usd
        best_ev: Decimal | None = None

        for s in candidates:
            cdf_p = quantiles.win_probability(s)
            p_win = arrival_prob * cdf_p
            win_net = v_eff * (_ONE - s)
            if win_net < min_net_floor_usd:
                continue
            exp_rev = (_ONE - p_win) * revert_gas_usd
            ev = p_win * win_net - exp_rev
            if best_ev is None or ev > best_ev or (ev == best_ev and s < best_s):
                best_ev = ev
                best_s = s
                best_p = p_win
                best_win_net = win_net
                best_rev = exp_rev

        if best_ev is None or best_ev <= _ZERO or best_p <= _ZERO:
            return (
                False,
                best_s,
                best_p,
                best_win_net,
                best_rev,
                best_ev if best_ev is not None else _ZERO,
                "NON_POSITIVE_EV",
            )
        return True, best_s, best_p, best_win_net, best_rev, best_ev, None


def _solve_symmetric_k_rival_pga(
    net_surplus_usd: Decimal,
    revert_gas_usd: Decimal,
    max_bid_share_cap: Decimal,
    min_profit_usd: Decimal,
    rival_count: int,
    p_inclusion: Decimal,
) -> tuple[bool, Decimal, Decimal, Decimal, Decimal, Decimal, Decimal, str | None]:
    """Exact symmetric k-rival first-price PGA with revert-gas loss adjustment.

    Returns ``(feasible, s_star, s_bn, p_win, win_net, exp_revert_loss, ev, skip_reason)``.
    """
    with localcontext(_CTX):
        k = rival_count
        s_bn = _D(k - 1) / _D(k) if k >= 2 else _ZERO
        if p_inclusion <= _ZERO:
            return False, _ZERO, s_bn, _ZERO, _ZERO, revert_gas_usd, -revert_gas_usd, "INCLUSION_ZERO"
        if net_surplus_usd <= _ZERO:
            return False, _ZERO, s_bn, _ZERO, _ZERO, _ZERO, _ZERO, "NON_POSITIVE_SURPLUS"
        if net_surplus_usd < min_profit_usd:
            return False, _ZERO, s_bn, _ZERO, net_surplus_usd, _ZERO, _ZERO, "BELOW_MIN_PROFIT"

        with localcontext(_CTX) as floor_ctx:
            floor_ctx.rounding = ROUND_FLOOR
            s_afford = (net_surplus_usd - min_profit_usd) / net_surplus_usd
        s_cap = min(max_bid_share_cap, s_afford)
        if s_cap < _ZERO:
            return False, _ZERO, s_bn, _ZERO, _ZERO, _ZERO, _ZERO, "BELOW_MIN_PROFIT"

        if k == 1:
            s_star = _ZERO
            p_win = p_inclusion
        else:
            # Exact FOC of EV(s) = p_inc * s^(k-1) * (V*(1-s) + R) - R:
            # s_adj = ((k - 1) / k) * (1 + R / V)
            s_adj = s_bn * (_ONE + revert_gas_usd / net_surplus_usd)
            s_star = min(max(_ZERO, s_adj), s_cap)
            p_win = p_inclusion * _pow_int(s_star, k - 1)

        win_net = net_surplus_usd * (_ONE - s_star)
        exp_rev = (_ONE - p_win) * revert_gas_usd
        ev = p_win * win_net - exp_rev

        if ev <= _ZERO or p_win <= _ZERO:
            return False, s_star, s_bn, p_win, win_net, exp_rev, ev, "NEGATIVE_EV_REVERT_RISK"
        return True, s_star, s_bn, p_win, win_net, exp_rev, ev, None


# --------------------------------------------------------------------------- 5 regime engines


def _optimize_regime1_burned_priority(s: BidScenario, now_ms: int) -> BidDecision:
    """Regime 1: HyperEVM (999) burned base + priority gas with 2.5M cap & daily HYPE budget choke."""
    with localcontext(_CTX):
        reasons: list[str] = []
        effective_max_tx_gas = min(s.max_tx_gas, HYPEREVM_MAX_TX_GAS)
        small_block_safe = s.gas_limit <= effective_max_tx_gas

        # Silent HYPE-vs-USD daily budget choke detection
        daily_hype_budget_usd = s.max_daily_gas_hype * s.hype_usd
        budget_choke_detected = daily_hype_budget_usd < s.max_daily_priority_spend_usd
        budget_choke_shortfall_usd = (
            s.max_daily_priority_spend_usd - daily_hype_budget_usd
            if budget_choke_detected
            else _ZERO
        )
        effective_daily_budget_usd = min(daily_hype_budget_usd, s.max_daily_priority_spend_usd)

        rem_hype_usd = max(_ZERO, (s.max_daily_gas_hype - s.daily_gas_spent_hype) * s.hype_usd)
        rem_priority_usd = max(_ZERO, s.max_daily_priority_spend_usd - s.daily_priority_spent_usd)
        effective_rem_budget_usd = min(rem_hype_usd, rem_priority_usd)

        # Base gas burned in HYPE -> USD
        gas_unit_usd = _D(s.gas_limit) * _GWEI_TO_UNIT * s.hype_usd
        base_gas_from_gwei_usd = gas_unit_usd * s.base_fee_gwei
        effective_base_gas_usd = max(s.base_gas_usd, base_gas_from_gwei_usd)
        net_before_priority = s.gross_profit_usd - s.slippage_usd - effective_base_gas_usd

        # On-chain minProfit guard (I1 invariant: strictly positive when possible)
        guard_usd = (
            s.onchain_min_profit_guard_usd
            if s.onchain_min_profit_guard_usd is not None
            else s.min_profit_usd
        )
        s_bn = _D(s.rival_count - 1) / _D(s.rival_count) if s.rival_count >= 2 else _ZERO

        # Inclusion probability from latency over HyperEVM 1s small block
        if s.decision_latency_ms >= s.block_time_ms:
            p_inclusion = _ZERO
        else:
            p_inclusion = _ONE - s.decision_latency_ms / s.block_time_ms

        if not small_block_safe:
            reasons.append("GAS_LIMIT_EXCEEDS_SMALL_BLOCK_CAP")
        if p_inclusion <= _ZERO:
            reasons.append("STALE_LATENCY_MISS")
        if net_before_priority <= _ZERO:
            reasons.append("NON_POSITIVE_SURPLUS")
        elif net_before_priority <= guard_usd:
            reasons.append("BELOW_ONCHAIN_MIN_PROFIT_GUARD")

        floor_priority_usd = gas_unit_usd * s.bid_floor_gwei
        ceil_priority_usd = gas_unit_usd * s.max_priority_gwei
        rem_priority_after_base_usd = max(_ZERO, effective_rem_budget_usd - effective_base_gas_usd)

        if effective_rem_budget_usd <= effective_base_gas_usd:
            reasons.append("DAILY_HYPE_BUDGET_EXHAUSTED")

        if reasons:
            return BidDecision(
                scenario_id=s.scenario_id,
                regime=s.regime,
                chain_id=s.chain_id,
                venue=s.venue,
                action=ACTION_SKIP,
                should_submit=False,
                selected_rail=RAIL_NONE,
                gross_profit_usd=s.gross_profit_usd,
                net_surplus_before_bid_usd=net_before_priority,
                optimal_bid_share=_ZERO,
                unadjusted_bn_bid_share=s_bn,
                optimal_bid_usd=_ZERO,
                optimal_priority_gwei=_ZERO,
                total_gas_burned_usd=_ZERO,
                p_inclusion=p_inclusion,
                p_win=_ZERO,
                net_profit_if_won_usd=_ZERO,
                expected_revert_loss_usd=_ZERO,
                expected_net_usd=_ZERO,
                revert_gas_saved_usd=s.revert_gas_usd,
                min_profit_floor_usd=guard_usd,
                small_block_safe=small_block_safe,
                budget_choke_detected=budget_choke_detected,
                effective_daily_budget_usd=effective_daily_budget_usd,
                budget_choke_shortfall_usd=budget_choke_shortfall_usd,
                zero_revert_verified=(s.revert_gas_usd == _ZERO),
                revert_risk_pct=_ZERO,
                max_profitable_latency_ms=s.block_time_ms,
                sui_direct_pga=None,
                sui_shio_sip19=None,
                skip_reasons=tuple(reasons),
                observed_ms=s.observed_ms,
                evaluated_at_ms=now_ms,
            )

        max_affordable_priority_usd = net_before_priority - guard_usd
        max_allowed_priority_usd = min(
            max_affordable_priority_usd,
            ceil_priority_usd,
            rem_priority_after_base_usd,
        )
        if max_allowed_priority_usd < floor_priority_usd:
            reasons.append("PRIORITY_CAP_BELOW_BID_FLOOR")
            return BidDecision(
                scenario_id=s.scenario_id,
                regime=s.regime,
                chain_id=s.chain_id,
                venue=s.venue,
                action=ACTION_SKIP,
                should_submit=False,
                selected_rail=RAIL_NONE,
                gross_profit_usd=s.gross_profit_usd,
                net_surplus_before_bid_usd=net_before_priority,
                optimal_bid_share=_ZERO,
                unadjusted_bn_bid_share=s_bn,
                optimal_bid_usd=_ZERO,
                optimal_priority_gwei=_ZERO,
                total_gas_burned_usd=_ZERO,
                p_inclusion=p_inclusion,
                p_win=_ZERO,
                net_profit_if_won_usd=_ZERO,
                expected_revert_loss_usd=_ZERO,
                expected_net_usd=_ZERO,
                revert_gas_saved_usd=s.revert_gas_usd,
                min_profit_floor_usd=guard_usd,
                small_block_safe=True,
                budget_choke_detected=budget_choke_detected,
                effective_daily_budget_usd=effective_daily_budget_usd,
                budget_choke_shortfall_usd=budget_choke_shortfall_usd,
                zero_revert_verified=(s.revert_gas_usd == _ZERO),
                revert_risk_pct=_ZERO,
                max_profitable_latency_ms=s.block_time_ms,
                sui_direct_pga=None,
                sui_shio_sip19=None,
                skip_reasons=tuple(reasons),
                observed_ms=s.observed_ms,
                evaluated_at_ms=now_ms,
            )

        eff_share_cap = min(s.target_bid_share, s.max_bid_share)
        desired_priority_usd = eff_share_cap * net_before_priority
        optimal_priority_usd = min(max(desired_priority_usd, floor_priority_usd), max_allowed_priority_usd)
        optimal_bid_share = min(_ONE, optimal_priority_usd / net_before_priority)
        optimal_priority_gwei = optimal_priority_usd / gas_unit_usd
        total_gas_burned_usd = effective_base_gas_usd + optimal_priority_usd

        f_comp = _ONE if s.rival_count == 1 else _pow_int(optimal_bid_share, s.rival_count - 1)
        p_win = p_inclusion * f_comp
        win_net = net_before_priority - optimal_priority_usd
        exp_rev = (_ONE - p_win) * s.revert_gas_usd
        ev = p_win * win_net - exp_rev

        # Exact break-even latency cutoff for this bid
        denom = f_comp * (win_net + s.revert_gas_usd)
        if denom > s.revert_gas_usd:
            max_lat = s.block_time_ms * (_ONE - s.revert_gas_usd / denom)
        else:
            max_lat = _ZERO

        if ev <= _ZERO or p_win <= _ZERO:
            return BidDecision(
                scenario_id=s.scenario_id,
                regime=s.regime,
                chain_id=s.chain_id,
                venue=s.venue,
                action=ACTION_SKIP,
                should_submit=False,
                selected_rail=RAIL_NONE,
                gross_profit_usd=s.gross_profit_usd,
                net_surplus_before_bid_usd=net_before_priority,
                optimal_bid_share=optimal_bid_share,
                unadjusted_bn_bid_share=s_bn,
                optimal_bid_usd=optimal_priority_usd,
                optimal_priority_gwei=optimal_priority_gwei,
                total_gas_burned_usd=total_gas_burned_usd,
                p_inclusion=p_inclusion,
                p_win=p_win,
                net_profit_if_won_usd=win_net,
                expected_revert_loss_usd=exp_rev,
                expected_net_usd=ev,
                revert_gas_saved_usd=s.revert_gas_usd,
                min_profit_floor_usd=guard_usd,
                small_block_safe=True,
                budget_choke_detected=budget_choke_detected,
                effective_daily_budget_usd=effective_daily_budget_usd,
                budget_choke_shortfall_usd=budget_choke_shortfall_usd,
                zero_revert_verified=(s.revert_gas_usd == _ZERO),
                revert_risk_pct=_ZERO if s.revert_gas_usd == _ZERO else (_ONE - p_win) * _HUNDRED,
                max_profitable_latency_ms=max_lat,
                sui_direct_pga=None,
                sui_shio_sip19=None,
                skip_reasons=("NEGATIVE_EV_REVERT_RISK",),
                observed_ms=s.observed_ms,
                evaluated_at_ms=now_ms,
            )

        return BidDecision(
            scenario_id=s.scenario_id,
            regime=s.regime,
            chain_id=s.chain_id,
            venue=s.venue,
            action=ACTION_BID,
            should_submit=True,
            selected_rail=RAIL_BURNED_PRIORITY,
            gross_profit_usd=s.gross_profit_usd,
            net_surplus_before_bid_usd=net_before_priority,
            optimal_bid_share=optimal_bid_share,
            unadjusted_bn_bid_share=s_bn,
            optimal_bid_usd=optimal_priority_usd,
            optimal_priority_gwei=optimal_priority_gwei,
            total_gas_burned_usd=total_gas_burned_usd,
            p_inclusion=p_inclusion,
            p_win=p_win,
            net_profit_if_won_usd=win_net,
            expected_revert_loss_usd=exp_rev,
            expected_net_usd=ev,
            revert_gas_saved_usd=_ZERO,
            min_profit_floor_usd=guard_usd,
            small_block_safe=True,
            budget_choke_detected=budget_choke_detected,
            effective_daily_budget_usd=effective_daily_budget_usd,
            budget_choke_shortfall_usd=budget_choke_shortfall_usd,
            zero_revert_verified=(s.revert_gas_usd == _ZERO),
            revert_risk_pct=_ZERO if s.revert_gas_usd == _ZERO else (_ONE - p_win) * _HUNDRED,
            max_profitable_latency_ms=max_lat,
            sui_direct_pga=None,
            sui_shio_sip19=None,
            skip_reasons=(),
            observed_ms=s.observed_ms,
            evaluated_at_ms=now_ms,
        )


def _optimize_regime2_public_pga(s: BidScenario, now_ms: int) -> BidDecision:
    """Regime 2: Public EIP-1559 PGA (Avalanche 43114, Flare 14, Polygon non-FastLane)."""
    with localcontext(_CTX):
        net_surplus = s.gross_profit_usd - s.slippage_usd - s.base_gas_usd
        p_inclusion = (
            _ZERO
            if s.decision_latency_ms >= s.block_time_ms
            else _ONE - s.decision_latency_ms / s.block_time_ms
        )
        ok, s_star, s_bn, p_win, win_net, exp_rev, ev, skip_reason = _solve_symmetric_k_rival_pga(
            net_surplus_usd=net_surplus,
            revert_gas_usd=s.revert_gas_usd,
            max_bid_share_cap=s.max_bid_share,
            min_profit_usd=s.min_profit_usd,
            rival_count=s.rival_count,
            p_inclusion=p_inclusion,
        )
        bid_usd = max(_ZERO, net_surplus * s_star) if net_surplus > _ZERO else _ZERO
        f_comp = _ONE if s.rival_count == 1 else _pow_int(s_star, s.rival_count - 1)
        denom = f_comp * (win_net + s.revert_gas_usd)
        max_lat = (
            s.block_time_ms * (_ONE - s.revert_gas_usd / denom)
            if denom > s.revert_gas_usd and win_net >= s.min_profit_usd
            else _ZERO
        )
        return BidDecision(
            scenario_id=s.scenario_id,
            regime=s.regime,
            chain_id=s.chain_id,
            venue=s.venue,
            action=ACTION_BID if ok else ACTION_SKIP,
            should_submit=ok,
            selected_rail=RAIL_DIRECT_PGA if ok else RAIL_NONE,
            gross_profit_usd=s.gross_profit_usd,
            net_surplus_before_bid_usd=net_surplus,
            optimal_bid_share=s_star if ok else _ZERO,
            unadjusted_bn_bid_share=s_bn,
            optimal_bid_usd=bid_usd if ok else _ZERO,
            optimal_priority_gwei=None,
            total_gas_burned_usd=(s.base_gas_usd + bid_usd) if ok else _ZERO,
            p_inclusion=p_inclusion,
            p_win=p_win if ok else _ZERO,
            net_profit_if_won_usd=win_net if ok else _ZERO,
            expected_revert_loss_usd=exp_rev if ok else _ZERO,
            expected_net_usd=ev if ok else _ZERO,
            revert_gas_saved_usd=_ZERO if ok else s.revert_gas_usd,
            min_profit_floor_usd=s.min_profit_usd,
            small_block_safe=None,
            budget_choke_detected=False,
            effective_daily_budget_usd=None,
            budget_choke_shortfall_usd=_ZERO,
            zero_revert_verified=(s.revert_gas_usd == _ZERO),
            revert_risk_pct=_ZERO if (not ok or s.revert_gas_usd == _ZERO) else (_ONE - p_win) * _HUNDRED,
            max_profitable_latency_ms=max_lat,
            sui_direct_pga=None,
            sui_shio_sip19=None,
            skip_reasons=() if ok else (skip_reason or "NON_POSITIVE_EV",),
            observed_ms=s.observed_ms,
            evaluated_at_ms=now_ms,
        )


def _optimize_regime3_flashblocks(s: BidScenario, now_ms: int) -> BidDecision:
    """Regime 3: 200ms Flashblocks sub-slots (X Layer 196, Base) with hopeless-send drop guard."""
    with localcontext(_CTX):
        net_surplus = s.gross_profit_usd - s.slippage_usd - s.base_gas_usd
        slot_missed = s.decision_latency_ms >= s.sub_slot_ms
        if slot_missed:
            p_inclusion = _ZERO
        else:
            remaining_frac = _ONE - s.decision_latency_ms / s.sub_slot_ms
            p_inclusion = _pow_int(remaining_frac, s.latency_decay_exponent)

        ok, s_star, s_bn, p_win, win_net, exp_rev, ev, skip_reason = _solve_symmetric_k_rival_pga(
            net_surplus_usd=net_surplus,
            revert_gas_usd=s.revert_gas_usd,
            max_bid_share_cap=s.max_bid_share,
            min_profit_usd=s.min_profit_usd,
            rival_count=s.rival_count,
            p_inclusion=p_inclusion,
        )

        # Compute exact millisecond cutoff where EV crosses 0 for this opportunity
        # Evaluate optimal s at zero latency to establish opportunity's theoretical max latency
        if net_surplus >= s.min_profit_usd and net_surplus > _ZERO:
            s_afford = (net_surplus - s.min_profit_usd) / net_surplus
            s_cap = min(s.max_bid_share, s_afford)
            if s.rival_count == 1:
                s_ref = _ZERO
                f_comp_ref = _ONE
            else:
                s_adj = s_bn * (_ONE + s.revert_gas_usd / net_surplus)
                s_ref = min(max(_ZERO, s_adj), s_cap)
                f_comp_ref = _pow_int(s_ref, s.rival_count - 1)
            win_net_ref = net_surplus * (_ONE - s_ref)
            denom = f_comp_ref * (win_net_ref + s.revert_gas_usd)
            if denom > s.revert_gas_usd and s.revert_gas_usd > _ZERO:
                ratio = s.revert_gas_usd / denom
                # (1 - lat/sub_slot)^exp > ratio => lat < sub_slot * (1 - ratio^(1/exp))
                root = (
                    ratio.sqrt()
                    if s.latency_decay_exponent == 2
                    else ratio ** (_ONE / _D(s.latency_decay_exponent))
                )
                max_lat = s.sub_slot_ms * (_ONE - root)
            elif denom > _ZERO and s.revert_gas_usd == _ZERO:
                max_lat = s.sub_slot_ms
            else:
                max_lat = _ZERO
        else:
            max_lat = _ZERO

        if slot_missed:
            reasons: tuple[str, ...] = ("FLASHBLOCKS_SLOT_MISSED",)
        elif not ok:
            reasons = ("FLASHBLOCKS_NEGATIVE_EV_CUTOFF",) if skip_reason == "NEGATIVE_EV_REVERT_RISK" else (skip_reason or "NON_POSITIVE_EV",)
        else:
            reasons = ()

        bid_usd = max(_ZERO, net_surplus * s_star) if (ok and net_surplus > _ZERO) else _ZERO
        return BidDecision(
            scenario_id=s.scenario_id,
            regime=s.regime,
            chain_id=s.chain_id,
            venue=s.venue,
            action=ACTION_BID if ok else ACTION_SKIP,
            should_submit=ok,
            selected_rail=RAIL_FLASHBLOCKS if ok else RAIL_NONE,
            gross_profit_usd=s.gross_profit_usd,
            net_surplus_before_bid_usd=net_surplus,
            optimal_bid_share=s_star if ok else _ZERO,
            unadjusted_bn_bid_share=s_bn,
            optimal_bid_usd=bid_usd,
            optimal_priority_gwei=None,
            total_gas_burned_usd=(s.base_gas_usd + bid_usd) if ok else _ZERO,
            p_inclusion=p_inclusion,
            p_win=p_win if ok else _ZERO,
            net_profit_if_won_usd=win_net if ok else _ZERO,
            expected_revert_loss_usd=exp_rev if ok else _ZERO,
            expected_net_usd=ev if ok else _ZERO,
            revert_gas_saved_usd=_ZERO if ok else s.revert_gas_usd,
            min_profit_floor_usd=s.min_profit_usd,
            small_block_safe=None,
            budget_choke_detected=False,
            effective_daily_budget_usd=None,
            budget_choke_shortfall_usd=_ZERO,
            zero_revert_verified=(s.revert_gas_usd == _ZERO),
            revert_risk_pct=_ZERO if (not ok or s.revert_gas_usd == _ZERO) else (_ONE - p_win) * _HUNDRED,
            max_profitable_latency_ms=max_lat,
            sui_direct_pga=None,
            sui_shio_sip19=None,
            skip_reasons=reasons,
            observed_ms=s.observed_ms,
            evaluated_at_ms=now_ms,
        )


def _optimize_regime4_sui_pga_shio(
    s: BidScenario,
    now_ms: int,
    *,
    shio_quantiles_override: RivalBidQuantiles | None = None,
) -> BidDecision:
    """Regime 4: Sui shared-object MIST PGA vs Shio SIP-19 off-chain soft-bundle auction."""
    with localcontext(_CTX):
        base_mist_gas_usd = _D(s.gas_limit) * _D(s.sui_reference_gas_price_mist) / _MIST_PER_SUI * s.sui_usd
        effective_base_gas_usd = max(s.base_gas_usd, base_mist_gas_usd)
        net_surplus = s.gross_profit_usd - s.slippage_usd - effective_base_gas_usd
        s_bn = _D(s.rival_count - 1) / _D(s.rival_count) if s.rival_count >= 2 else _ZERO

        # --- Rail A: Direct Sui Shared-Object MIST PGA ---
        p_inc_pga = (
            _ZERO
            if s.decision_latency_ms >= s.sui_checkpoint_ms
            else _ONE - s.decision_latency_ms / s.sui_checkpoint_ms
        )
        max_extra_mist_per_unit = s.sui_max_gas_price_mist - s.sui_reference_gas_price_mist
        max_mist_priority_usd = _D(s.gas_limit) * _D(max_extra_mist_per_unit) / _MIST_PER_SUI * s.sui_usd
        pga_share_cap = (
            min(s.max_bid_share, max_mist_priority_usd / net_surplus)
            if net_surplus > _ZERO
            else _ZERO
        )
        pga_ok, pga_s, _sbn, pga_pwin, pga_win_net, pga_rev, pga_ev, pga_reason = _solve_symmetric_k_rival_pga(
            net_surplus_usd=net_surplus,
            revert_gas_usd=s.revert_gas_usd,
            max_bid_share_cap=pga_share_cap,
            min_profit_usd=s.min_profit_usd,
            rival_count=s.rival_count,
            p_inclusion=p_inc_pga,
        )
        if pga_ok:
            pga_bid_usd = net_surplus * pga_s
            extra_mist = int(
                (pga_bid_usd / (_D(s.gas_limit) * s.sui_usd) * _MIST_PER_SUI).to_integral_value(rounding=ROUND_FLOOR)
            )
            gas_price_mist = min(s.sui_max_gas_price_mist, s.sui_reference_gas_price_mist + max(0, extra_mist))
            # Snap actual priority cost to discrete MIST integer
            actual_priority_usd = _D(s.gas_limit) * _D(gas_price_mist - s.sui_reference_gas_price_mist) / _MIST_PER_SUI * s.sui_usd
            pga_s = min(_ONE, actual_priority_usd / net_surplus) if net_surplus > _ZERO else _ZERO
            pga_pwin = p_inc_pga if s.rival_count == 1 else p_inc_pga * _pow_int(pga_s, s.rival_count - 1)
            pga_win_net = net_surplus - actual_priority_usd
            pga_rev = (_ONE - pga_pwin) * s.revert_gas_usd
            pga_ev = pga_pwin * pga_win_net - pga_rev
            if pga_ev <= _ZERO or pga_win_net < s.min_profit_usd or pga_pwin <= _ZERO:
                pga_ok = False
                pga_reason = "NEGATIVE_EV_REVERT_RISK"
        else:
            actual_priority_usd = _ZERO
            gas_price_mist = s.sui_reference_gas_price_mist

        rail_pga = RailEvaluation(
            rail=RAIL_SUI_DIRECT_PGA,
            feasible=pga_ok,
            optimal_bid_share=pga_s if pga_ok else _ZERO,
            bid_cost_usd=actual_priority_usd if pga_ok else _ZERO,
            p_win=pga_pwin if pga_ok else _ZERO,
            net_profit_if_won_usd=pga_win_net if pga_ok else _ZERO,
            expected_revert_loss_usd=pga_rev if pga_ok else _ZERO,
            expected_net_usd=pga_ev if pga_ok else _ZERO,
            gas_price_mist=gas_price_mist,
            skip_reason=None if pga_ok else (pga_reason or "NON_POSITIVE_EV"),
        )

        # --- Rail B: Shio SIP-19 Soft-Bundle Auction (0% revert gas on loss) ---
        if not s.shio_available:
            p_inc_shio = _ZERO
            rail_shio = RailEvaluation(
                rail=RAIL_SUI_SHIO_SIP19,
                feasible=False,
                optimal_bid_share=_ZERO,
                bid_cost_usd=_ZERO,
                p_win=_ZERO,
                net_profit_if_won_usd=_ZERO,
                expected_revert_loss_usd=_ZERO,
                expected_net_usd=_ZERO,
                gas_price_mist=None,
                skip_reason="SHIO_UNAVAILABLE",
            )
        else:
            p_inc_shio = (
                _ZERO
                if s.decision_latency_ms >= s.shio_auction_window_ms
                else _ONE - _pow_int(s.decision_latency_ms / s.shio_auction_window_ms, 2)
            )
            shio_q = (
                shio_quantiles_override
                if shio_quantiles_override is not None
                else (s.shio_rival_quantiles or RivalBidQuantiles.empirical_shio_incumbent())
            )
            shio_ok, shio_s, shio_pwin, shio_win_net, shio_rev, shio_ev, shio_reason = _solve_piecewise_sealed_auction(
                net_surplus_usd=net_surplus,
                revert_gas_usd=_ZERO,  # Shio SIP-19 loser bundles never land on-chain
                max_bid_share_cap=s.shio_bid_share_cap,
                min_net_floor_usd=s.min_profit_usd,
                quantiles=shio_q,
                arrival_prob=p_inc_shio,
                fee_share=s.shio_protocol_fee_share,
            )
            shio_bid_usd = max(_ZERO, net_surplus * (_ONE - s.shio_protocol_fee_share) * shio_s) if shio_ok else _ZERO
            rail_shio = RailEvaluation(
                rail=RAIL_SUI_SHIO_SIP19,
                feasible=shio_ok,
                optimal_bid_share=shio_s if shio_ok else _ZERO,
                bid_cost_usd=shio_bid_usd,
                p_win=shio_pwin if shio_ok else _ZERO,
                net_profit_if_won_usd=shio_win_net if shio_ok else _ZERO,
                expected_revert_loss_usd=shio_rev if shio_ok else _ZERO,
                expected_net_usd=shio_ev if shio_ok else _ZERO,
                gas_price_mist=None,
                skip_reason=None if shio_ok else (shio_reason or "NON_POSITIVE_EV"),
            )

        # Pick whichever feasible rail strictly maximizes expected net USD (ties -> Shio for 0% revert)
        chosen: RailEvaluation | None = None
        if rail_pga.feasible and rail_shio.feasible:
            chosen = rail_shio if rail_shio.expected_net_usd >= rail_pga.expected_net_usd else rail_pga
        elif rail_shio.feasible:
            chosen = rail_shio
        elif rail_pga.feasible:
            chosen = rail_pga

        if chosen is None:
            skip_reasons = tuple(
                r for r in (rail_pga.skip_reason, rail_shio.skip_reason) if r is not None
            ) or ("NON_POSITIVE_EV",)
            return BidDecision(
                scenario_id=s.scenario_id,
                regime=s.regime,
                chain_id=s.chain_id,
                venue=s.venue,
                action=ACTION_SKIP,
                should_submit=False,
                selected_rail=RAIL_NONE,
                gross_profit_usd=s.gross_profit_usd,
                net_surplus_before_bid_usd=net_surplus,
                optimal_bid_share=_ZERO,
                unadjusted_bn_bid_share=s_bn,
                optimal_bid_usd=_ZERO,
                optimal_priority_gwei=None,
                total_gas_burned_usd=_ZERO,
                p_inclusion=max(p_inc_pga, p_inc_shio),
                p_win=_ZERO,
                net_profit_if_won_usd=_ZERO,
                expected_revert_loss_usd=_ZERO,
                expected_net_usd=_ZERO,
                revert_gas_saved_usd=s.revert_gas_usd,
                min_profit_floor_usd=s.min_profit_usd,
                small_block_safe=None,
                budget_choke_detected=False,
                effective_daily_budget_usd=None,
                budget_choke_shortfall_usd=_ZERO,
                zero_revert_verified=True,
                revert_risk_pct=_ZERO,
                max_profitable_latency_ms=max(s.sui_checkpoint_ms, s.shio_auction_window_ms),
                sui_direct_pga=rail_pga,
                sui_shio_sip19=rail_shio,
                skip_reasons=skip_reasons,
                observed_ms=s.observed_ms,
                evaluated_at_ms=now_ms,
            )

        is_shio = chosen.rail == RAIL_SUI_SHIO_SIP19
        p_inc_chosen = p_inc_shio if is_shio else p_inc_pga
        zero_rev = is_shio or (s.revert_gas_usd == _ZERO)
        return BidDecision(
            scenario_id=s.scenario_id,
            regime=s.regime,
            chain_id=s.chain_id,
            venue=s.venue,
            action=ACTION_BID,
            should_submit=True,
            selected_rail=chosen.rail,
            gross_profit_usd=s.gross_profit_usd,
            net_surplus_before_bid_usd=net_surplus,
            optimal_bid_share=chosen.optimal_bid_share,
            unadjusted_bn_bid_share=s_bn,
            optimal_bid_usd=chosen.bid_cost_usd,
            optimal_priority_gwei=None,
            total_gas_burned_usd=effective_base_gas_usd + (chosen.bid_cost_usd if not is_shio else _ZERO),
            p_inclusion=p_inc_chosen,
            p_win=chosen.p_win,
            net_profit_if_won_usd=chosen.net_profit_if_won_usd,
            expected_revert_loss_usd=chosen.expected_revert_loss_usd,
            expected_net_usd=chosen.expected_net_usd,
            revert_gas_saved_usd=s.revert_gas_usd if is_shio else _ZERO,
            min_profit_floor_usd=s.min_profit_usd,
            small_block_safe=None,
            budget_choke_detected=False,
            effective_daily_budget_usd=None,
            budget_choke_shortfall_usd=_ZERO,
            zero_revert_verified=zero_rev,
            revert_risk_pct=_ZERO if zero_rev else (_ONE - chosen.p_win) * _HUNDRED,
            max_profitable_latency_ms=s.shio_auction_window_ms if is_shio else s.sui_checkpoint_ms,
            sui_direct_pga=rail_pga,
            sui_shio_sip19=rail_shio,
            skip_reasons=(),
            observed_ms=s.observed_ms,
            evaluated_at_ms=now_ms,
        )


def _optimize_regime5_sealed_oev(
    s: BidScenario,
    now_ms: int,
    *,
    oev_quantiles_override: RivalBidQuantiles | None = None,
) -> BidDecision:
    """Regime 5: 300ms Sealed-Bid OEV Auctions (FastLane Atlas / Chainlink SVR / RedStone Atom)."""
    with localcontext(_CTX):
        net_surplus = s.gross_profit_usd - s.slippage_usd - s.base_gas_usd
        effective_min_net = max(s.min_profit_usd, HARD_OEV_MIN_NET_USD)

        # Verify 0% revert risk when loser bundles are never included on-chain
        zero_revert_verified = not s.loser_included_onchain
        effective_revert_gas = _ZERO if zero_revert_verified else s.revert_gas_usd

        window_missed = s.decision_latency_ms >= s.oev_window_ms
        if window_missed:
            p_arrival = _ZERO
        else:
            p_arrival = _ONE - _pow_int(s.decision_latency_ms / s.oev_window_ms, 2)

        quantiles = (
            oev_quantiles_override
            if oev_quantiles_override is not None
            else (s.oev_rival_quantiles or RivalBidQuantiles.empirical_oev_incumbent())
        )
        ok, s_star, p_win, win_net, exp_rev, ev, skip_reason = _solve_piecewise_sealed_auction(
            net_surplus_usd=net_surplus,
            revert_gas_usd=effective_revert_gas,
            max_bid_share_cap=s.max_bid_share,
            min_net_floor_usd=effective_min_net,
            quantiles=quantiles,
            arrival_prob=p_arrival,
        )

        # Compute unadjusted Bayes-Nash reference (unconstrained optimum at p_arrival=1, R=0)
        _ok_ref, s_ref, *_ = _solve_piecewise_sealed_auction(
            net_surplus_usd=max(net_surplus, effective_min_net + _ONE),
            revert_gas_usd=_ZERO,
            max_bid_share_cap=_ONE,
            min_net_floor_usd=_ZERO,
            quantiles=quantiles,
            arrival_prob=_ONE,
        )

        if window_missed:
            reasons: tuple[str, ...] = ("OEV_AUCTION_WINDOW_MISSED",)
        elif not ok:
            reasons = ("BELOW_OEV_MIN_NET_FLOOR",) if skip_reason == "BELOW_MIN_NET_FLOOR" else (skip_reason or "NON_POSITIVE_EV",)
        else:
            reasons = ()

        bid_usd = max(_ZERO, net_surplus * s_star) if (ok and net_surplus > _ZERO) else _ZERO
        revert_risk_pct = _ZERO if (zero_revert_verified or not ok or effective_revert_gas == _ZERO) else (_ONE - p_win) * _HUNDRED

        return BidDecision(
            scenario_id=s.scenario_id,
            regime=s.regime,
            chain_id=s.chain_id,
            venue=s.venue,
            action=ACTION_BID if ok else ACTION_SKIP,
            should_submit=ok,
            selected_rail=RAIL_SEALED_OEV if ok else RAIL_NONE,
            gross_profit_usd=s.gross_profit_usd,
            net_surplus_before_bid_usd=net_surplus,
            optimal_bid_share=s_star if ok else _ZERO,
            unadjusted_bn_bid_share=s_ref,
            optimal_bid_usd=bid_usd,
            optimal_priority_gwei=None,
            total_gas_burned_usd=s.base_gas_usd if ok else _ZERO,
            p_inclusion=p_arrival,
            p_win=p_win if ok else _ZERO,
            net_profit_if_won_usd=win_net if ok else _ZERO,
            expected_revert_loss_usd=exp_rev if ok else _ZERO,
            expected_net_usd=ev if ok else _ZERO,
            revert_gas_saved_usd=s.revert_gas_usd if (zero_revert_verified or not ok) else _ZERO,
            min_profit_floor_usd=effective_min_net,
            small_block_safe=None,
            budget_choke_detected=False,
            effective_daily_budget_usd=None,
            budget_choke_shortfall_usd=_ZERO,
            zero_revert_verified=zero_revert_verified,
            revert_risk_pct=revert_risk_pct,
            max_profitable_latency_ms=s.oev_window_ms,
            sui_direct_pga=None,
            sui_shio_sip19=None,
            skip_reasons=reasons,
            observed_ms=s.observed_ms,
            evaluated_at_ms=now_ms,
        )


# --------------------------------------------------------------------------- public engine API


def optimize_mev_bid(
    scenario: BidScenario | Mapping[str, object],
    *,
    now_ms: int = SAMPLE_NOW_MS,
    shio_quantiles_override: RivalBidQuantiles | None = None,
    oev_quantiles_override: RivalBidQuantiles | None = None,
) -> BidDecision:
    """Compute the exact 60-digit Decimal optimal bid across any of the 5 live ordering regimes."""
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    parsed = _coerce_scenario(scenario)
    _validate_clock(parsed.observed_ms, now, parsed.max_age_ms)

    if parsed.regime == REGIME_BURNED_PRIORITY_GAS:
        return _optimize_regime1_burned_priority(parsed, now)
    if parsed.regime == REGIME_PUBLIC_EIP1559_PGA:
        return _optimize_regime2_public_pga(parsed, now)
    if parsed.regime == REGIME_FLASHBLOCKS_200MS:
        return _optimize_regime3_flashblocks(parsed, now)
    if parsed.regime == REGIME_SUI_PGA_SHIO:
        return _optimize_regime4_sui_pga_shio(parsed, now, shio_quantiles_override=shio_quantiles_override)
    if parsed.regime == REGIME_SEALED_BID_OEV:
        return _optimize_regime5_sealed_oev(parsed, now, oev_quantiles_override=oev_quantiles_override)
    raise ValueError(f"unsupported regime: {parsed.regime!r}")


def value_of_latency_ms(
    scenario: BidScenario | Mapping[str, object],
    *,
    baseline_latency_ms: Numeric,
    improved_latency_ms: Numeric,
    daily_opportunities: Numeric,
    now_ms: int = SAMPLE_NOW_MS,
    vps_monthly_cost_usd: Numeric = DEFAULT_VPS_MONTHLY_USD,
    dedicated_node_monthly_cost_usd: Numeric = DEFAULT_DEDICATED_NODE_MONTHLY_USD,
    days_per_month: Numeric = DEFAULT_DAYS_PER_MONTH,
) -> LatencyValueReport:
    """Quantify exact $/day latency lift, 100ms shave value, and VPS vs dedicated-node break-even."""
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    parsed = _coerce_scenario(scenario)
    _validate_clock(parsed.observed_ms, now, parsed.max_age_ms)

    base_lat = _dec(baseline_latency_ms, "baseline_latency_ms", min_value=_ZERO)
    imp_lat = _dec(improved_latency_ms, "improved_latency_ms", min_value=_ZERO)
    daily_opps = _dec(daily_opportunities, "daily_opportunities", min_value=_ZERO)
    vps_cost = _dec(vps_monthly_cost_usd, "vps_monthly_cost_usd", min_value=_ZERO)
    ded_cost = _dec(dedicated_node_monthly_cost_usd, "dedicated_node_monthly_cost_usd", min_value=_ZERO)
    dpm = _dec(days_per_month, "days_per_month", strictly_positive=True)

    dec_base = optimize_mev_bid(replace(parsed, decision_latency_ms=base_lat), now_ms=now)
    dec_imp = optimize_mev_bid(replace(parsed, decision_latency_ms=imp_lat), now_ms=now)

    with localcontext(_CTX):
        ev_base = dec_base.expected_net_usd if dec_base.should_submit else _ZERO
        ev_imp = dec_imp.expected_net_usd if dec_imp.should_submit else _ZERO

        base_daily = ev_base * daily_opps
        imp_daily = ev_imp * daily_opps
        daily_lift = imp_daily - base_daily
        monthly_lift = daily_lift * dpm
        lat_saved = base_lat - imp_lat

        # Exact lift from shaving 100ms right off baseline_latency_ms
        shave_target_lat = max(_ZERO, base_lat - _HUNDRED)
        dec_shave = optimize_mev_bid(replace(parsed, decision_latency_ms=shave_target_lat), now_ms=now)
        ev_shave = dec_shave.expected_net_usd if dec_shave.should_submit else _ZERO
        shave_100ms_daily = (ev_shave - ev_base) * daily_opps

        if lat_saved > _ZERO:
            norm_100ms = daily_lift * _HUNDRED / lat_saved
        elif lat_saved < _ZERO:
            norm_100ms = daily_lift * _HUNDRED / abs(lat_saved)
        else:
            norm_100ms = _ZERO

        infra_delta_monthly = ded_cost - vps_cost
        infra_delta_daily = infra_delta_monthly / dpm
        vps_net_monthly = base_daily * dpm - vps_cost
        ded_net_monthly = imp_daily * dpm - ded_cost
        net_upgrade_gain = monthly_lift - infra_delta_monthly
        recommended = INFRA_TIER_DEDICATED_NODE if net_upgrade_gain > _ZERO else INFRA_TIER_VPS

        ev_delta_per_opp = ev_imp - ev_base
        if ev_delta_per_opp > _ZERO and infra_delta_daily > _ZERO:
            be_opps: Decimal | None = infra_delta_daily / ev_delta_per_opp
            be_daily_gross: Decimal | None = be_opps * parsed.gross_profit_usd
            be_monthly_gross: Decimal | None = be_daily_gross * dpm
        elif ev_delta_per_opp > _ZERO and infra_delta_daily <= _ZERO:
            be_opps = _ZERO
            be_daily_gross = _ZERO
            be_monthly_gross = _ZERO
        else:
            be_opps = None
            be_daily_gross = None
            be_monthly_gross = None

    return LatencyValueReport(
        scenario_id=parsed.scenario_id,
        regime=parsed.regime,
        venue=parsed.venue,
        baseline_latency_ms=base_lat,
        improved_latency_ms=imp_lat,
        latency_saved_ms=lat_saved,
        daily_opportunities=daily_opps,
        baseline_action=dec_base.action,
        improved_action=dec_imp.action,
        baseline_ev_per_opp_usd=ev_base,
        improved_ev_per_opp_usd=ev_imp,
        baseline_daily_ev_usd=base_daily,
        improved_daily_ev_usd=imp_daily,
        daily_ev_lift_usd=daily_lift,
        monthly_ev_lift_usd=monthly_lift,
        shave_100ms_daily_lift_usd=shave_100ms_daily,
        normalized_lift_per_100ms_daily_usd=norm_100ms,
        vps_monthly_cost_usd=vps_cost,
        dedicated_node_monthly_cost_usd=ded_cost,
        infra_cost_delta_monthly_usd=infra_delta_monthly,
        infra_cost_delta_daily_usd=infra_delta_daily,
        vps_net_monthly_usd=vps_net_monthly,
        dedicated_net_monthly_usd=ded_net_monthly,
        net_upgrade_gain_monthly_usd=net_upgrade_gain,
        recommended_infra_tier=recommended,
        breakeven_daily_opportunities=be_opps,
        breakeven_daily_gross_capture_usd=be_daily_gross,
        breakeven_monthly_gross_capture_usd=be_monthly_gross,
    )


# --------------------------------------------------------------------------- causal replay & proof


def causal_pga_digest_series(
    scenarios: Sequence[BidScenario | Mapping[str, object]],
    *,
    now_ms: int = SAMPLE_NOW_MS,
) -> list[int]:
    """Produce one deterministic causal integer digest per scenario frame.

    Strictly causal: running empirical Shio/OEV rival quantiles used at index
    ``t`` are built solely from past observations ``[0..t-1]``. Malformed,
    stale, or future-dated frames fail closed to ``-1`` without mutating state.
    """
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    oev_history: list[Decimal] = []
    shio_history: list[Decimal] = []
    digests: list[int] = []

    for item in scenarios:
        try:
            parsed = _coerce_scenario(item)
            _validate_clock(parsed.observed_ms, now, parsed.max_age_ms)
        except (ValueError, TypeError, InvalidOperation):
            digests.append(-1)
            continue

        shio_q = (
            (parsed.shio_rival_quantiles or RivalBidQuantiles.empirical_shio_incumbent()).blend_observed(shio_history)
            if parsed.regime == REGIME_SUI_PGA_SHIO
            else None
        )
        oev_q = (
            (parsed.oev_rival_quantiles or RivalBidQuantiles.empirical_oev_incumbent()).blend_observed(oev_history)
            if parsed.regime == REGIME_SEALED_BID_OEV
            else None
        )
        decision = optimize_mev_bid(
            parsed,
            now_ms=now,
            shio_quantiles_override=shio_q,
            oev_quantiles_override=oev_q,
        )
        # Update causal observation history strictly AFTER computing step t
        if parsed.observed_rival_share is not None:
            if parsed.regime == REGIME_SEALED_BID_OEV:
                oev_history.append(parsed.observed_rival_share)
            elif parsed.regime == REGIME_SUI_PGA_SHIO:
                shio_history.append(parsed.observed_rival_share)

        frame_hash = _sha256_canonical({
            "scenario_id": decision.scenario_id,
            "regime": decision.regime,
            "action": decision.action,
            "selected_rail": decision.selected_rail,
            "optimal_bid_share": decision.optimal_bid_share,
            "expected_net_usd": decision.expected_net_usd,
            "p_win": decision.p_win,
            "budget_choke_detected": decision.budget_choke_detected,
        })
        digests.append(int(frame_hash[:15], 16))
    return digests


def _perturb_scenario(value: Any, rng: random.Random, *, negate: bool) -> Any:
    if isinstance(value, BidScenario):
        if negate:
            return {
                "scenario_id": value.scenario_id,
                "regime": value.regime,
                "chain_id": value.chain_id,
                "venue": value.venue,
                "gross_profit_usd": -_dec(value.gross_profit_usd, "gross_profit_usd"),
                "decision_latency_ms": -_dec(value.decision_latency_ms, "decision_latency_ms"),
                "observed_ms": value.observed_ms,
            }
        mult = _D(rng.randint(2, 5))
        obs = value.observed_rival_share
        new_obs = min(_D("0.94"), max(_D("0.35"), (_dec(obs, "obs") + _D("0.04")) if obs is not None else _D("0.82")))
        return replace(
            value,
            gross_profit_usd=_dec(value.gross_profit_usd, "gross_profit_usd") * mult,
            decision_latency_ms=_dec(value.decision_latency_ms, "decision_latency_ms") + _D(rng.randint(5, 40)),
            observed_rival_share=new_obs,
        )
    if isinstance(value, Mapping):
        return {k: _perturb_scenario(v, rng, negate=negate) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(_perturb_scenario(x, rng, negate=negate) for x in value)
    if isinstance(value, (int, Decimal)) and not isinstance(value, bool):
        if negate:
            return value.copy_negate() if isinstance(value, Decimal) else -value
        return value * rng.randint(2, 5) + rng.randint(1, 9)
    return value


def _encode_prefix(fn: Callable[[Sequence], Sequence], rows: list, prefix_len: int) -> list[bytes]:
    out = fn(deepcopy(rows))
    if len(out) != len(rows):
        raise ValueError("causal signal function must return one output per scenario frame")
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
    scenarios: Sequence[BidScenario | Mapping[str, object]] | None = None,
    *,
    cuts: Sequence[int] | None = None,
    seed: int = 0,
    now_ms: int = SAMPLE_NOW_MS,
    fn: Callable[[Sequence], Sequence] | None = None,
) -> dict[str, Any]:
    """Prove ``prefix_sha256`` invariance over 5 counterfactual suffix mutations.

    Holds prefix ``[0, cut)`` fixed and applies ``truncate``, ``shuffle``,
    ``reverse``, ``negate``, and ``perturb`` to suffix ``[cut, n)``.
    """
    rows = list(sample_pga_scenarios(now_ms) if scenarios is None else scenarios)
    if len(rows) < 2:
        raise ValueError("prove_causality requires at least 2 scenario frames")
    seed_i = _strict_int(seed, "seed", 0, 2**31 - 1)
    now_i = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    boundaries = (
        list(range(1, len(rows)))
        if cuts is None
        else sorted({_strict_int(c, "cut", 1, len(rows) - 1) for c in cuts})
    )
    if not boundaries:
        raise ValueError("provide at least one cut strictly between 0 and len(scenarios)")

    signal_fn: Callable[[Sequence], Sequence] = (
        fn if fn is not None else (lambda seq: causal_pga_digest_series(seq, now_ms=now_i))
    )

    baseline = _encode_prefix(signal_fn, rows, len(rows))
    rng = random.Random(seed_i)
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
            "negate": [_perturb_scenario(r, rng, negate=True) for r in suffix],
            "perturb": [_perturb_scenario(r, rng, negate=False) for r in shuffled],
        }
        expected = baseline[:cut]
        prefix_hashes[cut] = _prefix_sha256(expected)
        for pname in perturbation_names:
            observed = _encode_prefix(signal_fn, prefix + variants[pname], cut)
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


# --------------------------------------------------------------------------- built-in offline sample & suite


def sample_pga_scenarios(now_ms: int = SAMPLE_NOW_MS) -> tuple[BidScenario, ...]:
    """Deterministic multi-regime offline sample suite covering all 5 live ordering regimes."""
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    return (
        # Regime 1a: HyperEVM 999 Tokyo VPS (<15ms) with silent HYPE daily budget choke ($12.50 < $250)
        BidScenario(
            scenario_id="r1-hyperevm-tokyo-arb",
            regime=REGIME_BURNED_PRIORITY_GAS,
            chain_id=HYPEREVM_CHAIN_ID,
            venue="hyperevm_999",
            gross_profit_usd=_D("42.00"),
            slippage_usd=_D("1.50"),
            base_gas_usd=_D("0.0094"),
            revert_gas_usd=_D("0.0150"),
            gas_limit=650_000,
            min_profit_usd=_D("1.00"),
            max_bid_share=_D("0.50"),
            target_bid_share=_D("0.30"),
            decision_latency_ms=_D("12"),
            observed_ms=now - 500,
            rival_count=3,
            hype_usd=_D("25.00"),
            max_daily_gas_hype=_D("0.50"),
            max_daily_priority_spend_usd=_D("250.00"),
        ),
        # Regime 1b: HyperEVM 999 oversized tx breaching 2.5M small-block ceiling -> SKIP
        BidScenario(
            scenario_id="r1-hyperevm-oversized-tx",
            regime=REGIME_BURNED_PRIORITY_GAS,
            chain_id=HYPEREVM_CHAIN_ID,
            venue="hyperevm_999",
            gross_profit_usd=_D("120.00"),
            slippage_usd=_D("2.00"),
            base_gas_usd=_D("0.05"),
            revert_gas_usd=_D("0.05"),
            gas_limit=2_750_000,
            min_profit_usd=_D("1.00"),
            max_bid_share=_D("0.50"),
            target_bid_share=_D("0.30"),
            decision_latency_ms=_D("12"),
            observed_ms=now - 450,
            rival_count=3,
        ),
        # Regime 2a: Avalanche C-Chain (43114) public EIP-1559 PGA (k=4 rivals)
        BidScenario(
            scenario_id="r2-avalanche-aave-liq",
            regime=REGIME_PUBLIC_EIP1559_PGA,
            chain_id=AVALANCHE_CHAIN_ID,
            venue="avalanche_43114",
            gross_profit_usd=_D("140.00"),
            slippage_usd=_D("4.00"),
            base_gas_usd=_D("0.0227"),
            revert_gas_usd=_D("0.12"),
            gas_limit=520_000,
            min_profit_usd=_D("1.00"),
            max_bid_share=_D("0.75"),
            decision_latency_ms=_D("25"),
            observed_ms=now - 400,
            rival_count=4,
            block_time_ms=_D("1050"),
        ),
        # Regime 2b: Flare (14) low-competition public PGA (k=2 rivals)
        BidScenario(
            scenario_id="r2-flare-morpho-liq",
            regime=REGIME_PUBLIC_EIP1559_PGA,
            chain_id=FLARE_CHAIN_ID,
            venue="flare_14",
            gross_profit_usd=_D("65.00"),
            slippage_usd=_D("1.20"),
            base_gas_usd=_D("0.0012"),
            revert_gas_usd=_D("0.0050"),
            gas_limit=480_000,
            min_profit_usd=_D("0.50"),
            max_bid_share=_D("0.60"),
            decision_latency_ms=_D("30"),
            observed_ms=now - 350,
            rival_count=2,
            block_time_ms=_D("1800"),
        ),
        # Regime 3a: X Layer (196) 200ms Flashblocks fast send (18ms) -> BID
        BidScenario(
            scenario_id="r3-xlayer-flashblock-fast",
            regime=REGIME_FLASHBLOCKS_200MS,
            chain_id=XLAYER_CHAIN_ID,
            venue="xlayer_196",
            gross_profit_usd=_D("28.00"),
            slippage_usd=_D("0.80"),
            base_gas_usd=_D("0.0008"),
            revert_gas_usd=_D("0.0150"),
            gas_limit=380_000,
            min_profit_usd=_D("0.50"),
            max_bid_share=_D("0.70"),
            decision_latency_ms=_D("18"),
            observed_ms=now - 300,
            rival_count=3,
            sub_slot_ms=FLASHBLOCKS_SUB_SLOT_MS,
        ),
        # Regime 3b: Base (8453) 200ms Flashblocks stale send (195ms) -> hopeless drop BEFORE revert gas
        BidScenario(
            scenario_id="r3-base-flashblock-stale",
            regime=REGIME_FLASHBLOCKS_200MS,
            chain_id=BASE_CHAIN_ID,
            venue="base_8453",
            gross_profit_usd=_D("15.00"),
            slippage_usd=_D("0.50"),
            base_gas_usd=_D("0.02"),
            revert_gas_usd=_D("0.35"),
            gas_limit=420_000,
            min_profit_usd=_D("0.50"),
            max_bid_share=_D("0.75"),
            decision_latency_ms=_D("195"),
            observed_ms=now - 250,
            rival_count=4,
            sub_slot_ms=FLASHBLOCKS_SUB_SLOT_MS,
        ),
        # Regime 4a: Sui Shio SIP-19 vs Direct PGA (backrunnable contested pool -> Shio wins)
        BidScenario(
            scenario_id="r4-sui-shio-backrun",
            regime=REGIME_SUI_PGA_SHIO,
            chain_id="sui",
            venue="sui_shio_sip19",
            gross_profit_usd=_D("80.00"),
            slippage_usd=_D("1.50"),
            base_gas_usd=_D("0.0060"),
            revert_gas_usd=_D("0.40"),
            gas_limit=2_000,
            min_profit_usd=_D("0.50"),
            max_bid_share=_D("0.75"),
            decision_latency_ms=_D("22"),
            observed_ms=now - 200,
            rival_count=5,
            shio_available=True,
            observed_rival_share=_D("0.62"),
        ),
        # Regime 4b: Sui direct MIST PGA (quiet-day LST instant-unstake arb, low contention -> Direct PGA wins)
        BidScenario(
            scenario_id="r4-sui-lst-direct-pga",
            regime=REGIME_SUI_PGA_SHIO,
            chain_id="sui",
            venue="sui_deepbook_lst",
            gross_profit_usd=_D("24.00"),
            slippage_usd=_D("0.20"),
            base_gas_usd=_D("0.0040"),
            revert_gas_usd=_D("0.0040"),
            gas_limit=2_000,
            min_profit_usd=_D("0.50"),
            max_bid_share=_D("0.50"),
            decision_latency_ms=_D("20"),
            observed_ms=now - 150,
            rival_count=2,
            shio_available=True,
            observed_rival_share=_D("0.58"),
        ),
        # Regime 5a: 300ms Sealed-Bid OEV (RedStone Atom / Chainlink SVR / FastLane Atlas)
        BidScenario(
            scenario_id="r5-sealed-oev-atom-liq",
            regime=REGIME_SEALED_BID_OEV,
            chain_id=HYPEREVM_CHAIN_ID,
            venue="redstone_atom_oev",
            gross_profit_usd=_D("250.00"),
            slippage_usd=_D("4.50"),
            base_gas_usd=_D("0.0150"),
            revert_gas_usd=_D("0.00"),
            gas_limit=600_000,
            min_profit_usd=_D("1.00"),
            max_bid_share=_D("0.90"),
            decision_latency_ms=_D("35"),
            observed_ms=now - 100,
            rival_count=5,
            oev_window_ms=SEALED_OEV_WINDOW_MS,
            loser_included_onchain=False,
            observed_rival_share=_D("0.83"),
        ),
        # Regime 5b: FastLane Atlas / Chainlink SVR 300ms OEV with small gross enforcing >= $1.00 floor
        BidScenario(
            scenario_id="r5-sealed-oev-atlas-floor",
            regime=REGIME_SEALED_BID_OEV,
            chain_id=POLYGON_CHAIN_ID,
            venue="fastlane_atlas_oev",
            gross_profit_usd=_D("6.50"),
            slippage_usd=_D("0.30"),
            base_gas_usd=_D("0.02"),
            revert_gas_usd=_D("0.00"),
            gas_limit=550_000,
            min_profit_usd=_D("0.25"),  # Hard $1.00 OEV floor overrides lower min_profit_usd
            max_bid_share=_D("0.90"),
            decision_latency_ms=_D("40"),
            observed_ms=now - 50,
            rival_count=4,
            oev_window_ms=SEALED_OEV_WINDOW_MS,
            loser_included_onchain=False,
            observed_rival_share=_D("0.79"),
        ),
    )


def evaluate_pga_suite(
    scenarios: Sequence[BidScenario | Mapping[str, object]] | None = None,
    now_ms: int = SAMPLE_NOW_MS,
    *,
    daily_opportunities_per_regime: Numeric = _D("40"),
) -> dict[str, Any]:
    """Run deterministic multi-regime bid optimization, latency benchmarks & causality proof."""
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    daily_opps = _dec(daily_opportunities_per_regime, "daily_opportunities_per_regime", strictly_positive=True)
    raw_scenarios = sample_pga_scenarios(now) if scenarios is None else scenarios
    parsed_scenarios = tuple(_coerce_scenario(s) for s in raw_scenarios)
    if not parsed_scenarios:
        raise ValueError("scenarios must be non-empty")

    decisions = tuple(optimize_mev_bid(s, now_ms=now) for s in parsed_scenarios)

    # Per-regime summary and 100ms latency-value lift benchmarks
    regime_summary: dict[str, dict[str, Any]] = {}
    latency_benchmarks: list[LatencyValueReport] = []
    seen_regimes: set[str] = set()

    with localcontext(_CTX):
        for s, dec in zip(parsed_scenarios, decisions):
            bucket = regime_summary.setdefault(
                dec.regime,
                {
                    "scenario_count": 0,
                    "bid_count": 0,
                    "skip_count": 0,
                    "total_expected_net_usd": _ZERO,
                    "total_revert_gas_saved_usd": _ZERO,
                    "budget_chokes_detected": 0,
                },
            )
            bucket["scenario_count"] += 1
            if dec.should_submit:
                bucket["bid_count"] += 1
                bucket["total_expected_net_usd"] += dec.expected_net_usd
            else:
                bucket["skip_count"] += 1
                bucket["total_revert_gas_saved_usd"] += dec.revert_gas_saved_usd
            if dec.budget_choke_detected:
                bucket["budget_chokes_detected"] += 1

            # First valid (BID) representative per regime gets a 100ms shave benchmark
            if dec.regime not in seen_regimes and dec.should_submit:
                seen_regimes.add(dec.regime)
                base_lat = min(
                    s.decision_latency_ms + _HUNDRED,
                    (s.sub_slot_ms - _D("10")) if s.regime == REGIME_FLASHBLOCKS_200MS else s.decision_latency_ms + _HUNDRED,
                )
                latency_benchmarks.append(
                    value_of_latency_ms(
                        s,
                        baseline_latency_ms=max(base_lat, s.decision_latency_ms),
                        improved_latency_ms=s.decision_latency_ms,
                        daily_opportunities=daily_opps,
                        now_ms=now,
                    )
                )

        # Canonical HyperEVM Tokyo (<15ms) vs Home-PC (26s) & VPS ($50/mo) vs Dedicated ($1,028/mo) proofs
        hyperevm_ref = next(
            (s for s in parsed_scenarios if s.regime == REGIME_BURNED_PRIORITY_GAS and s.gas_limit <= HYPEREVM_MAX_TX_GAS),
            None,
        )
        hyperevm_home_vs_tokyo: LatencyValueReport | None = None
        hyperevm_vps_vs_dedicated: LatencyValueReport | None = None
        if hyperevm_ref is not None:
            hyperevm_home_vs_tokyo = value_of_latency_ms(
                hyperevm_ref,
                baseline_latency_ms=_D("26000"),
                improved_latency_ms=_D("12"),
                daily_opportunities=daily_opps,
                now_ms=now,
            )
            hyperevm_vps_vs_dedicated = value_of_latency_ms(
                hyperevm_ref,
                baseline_latency_ms=_D("15"),
                improved_latency_ms=_D("3"),
                daily_opportunities=daily_opps,
                now_ms=now,
                vps_monthly_cost_usd=DEFAULT_VPS_MONTHLY_USD,
                dedicated_node_monthly_cost_usd=DEFAULT_DEDICATED_NODE_MONTHLY_USD,
            )

        causality = prove_causality(parsed_scenarios, now_ms=now) if len(parsed_scenarios) >= 2 else None

        bid_count = sum(1 for d in decisions if d.should_submit)
        skip_count = len(decisions) - bid_count
        total_ev = sum((d.expected_net_usd for d in decisions if d.should_submit), _ZERO)
        total_saved = sum((d.revert_gas_saved_usd for d in decisions), _ZERO)
        choke_count = sum(1 for d in decisions if d.budget_choke_detected)

    body = _json_value({
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "three_plane_isolated": THREE_PLANE_ISOLATED,
        "evaluated_at_ms": now,
        "summary": {
            "scenario_count": len(decisions),
            "regimes_covered": sorted({d.regime for d in decisions}),
            "bid_count": bid_count,
            "skip_count": skip_count,
            "total_expected_net_usd": total_ev,
            "total_revert_gas_saved_usd": total_saved,
            "budget_chokes_detected": choke_count,
            "causality_passed": causality["passed"] if causality is not None else None,
        },
        "regime_summary": regime_summary,
        "decisions": decisions,
        "latency_benchmarks": latency_benchmarks,
        "hyperevm_home_vs_tokyo_proof": hyperevm_home_vs_tokyo,
        "hyperevm_vps_vs_dedicated_proof": hyperevm_vps_vs_dedicated,
        "causality_proof": causality,
    })
    report_sha256 = _sha256_canonical(body)
    return {**body, "report_sha256": report_sha256}


def verify_pga_report(report: Mapping[str, Any]) -> bool:
    """Verify tamper-evident ``report_sha256`` and paper-only invariants in constant time."""
    if not isinstance(report, Mapping):
        return False
    if report.get("schema") != SCHEMA:
        return False
    if report.get("paper_shadow_only") is not True or report.get("live_order_capable") is not False:
        return False
    if report.get("execution_mode") != EXECUTION_MODE:
        return False
    given = report.get("report_sha256")
    if not isinstance(given, str) or len(given) != 64:
        return False
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    try:
        expected = _sha256_canonical(body)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(expected, given)


# --------------------------------------------------------------------------- atomic host-path-free CLI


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
    parser = argparse.ArgumentParser(
        prog="python -m apex.mev_gas_and_pga_game_theory",
        description="Offline multi-regime MEV bidding, PGA game-theory & inclusion-latency optimizer.",
    )
    parser.add_argument(
        "--offline-sample",
        action="store_true",
        required=True,
        help="Run built-in deterministic 5-regime offline sample suite (zero network).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Destination JSON report path written atomically.",
    )
    parser.add_argument(
        "--now-ms",
        type=int,
        default=SAMPLE_NOW_MS,
        help="Explicit UTC epoch millisecond timestamp (no wall-clock reads).",
    )
    args = parser.parse_args(argv)

    try:
        report = evaluate_pga_suite(sample_pga_scenarios(args.now_ms), now_ms=args.now_ms)
    except (ValueError, InvalidOperation) as exc:
        parser.error(str(exc))

    _write_report_atomic(args.out, report)
    # Emit strictly host-path-free JSON summary (basename only, never full filesystem path)
    print(
        _canonical_bytes({
            "out_filename": args.out.name,
            "schema": report["schema"],
            "report_sha256": report["report_sha256"],
            "summary": report["summary"],
        }).decode("ascii")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
