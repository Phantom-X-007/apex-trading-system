"""Offline RedStone Atom OEV Auction Optimal Bid-Share & Bond Economics Optimizer.

Paper/shadow research only (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`).
This module never imports `apex.live`, never makes network calls, never holds or reads
private keys/API credentials, and never reads wall-clock time.

Mathematical specification (exact ``decimal.Decimal`` at 60 significant digits)
-------------------------------------------------------------------------------
1. **First-Price Sealed-Bid OEV Auction Equilibrium (0%..95% grid + exact peak):**
   Let rival bid share ``S_rival in [0, 1]`` follow a piecewise-linear CDF ``P_win(s)``
   anchored at empirical HyperEVM incumbent quantiles:
       ``p0 = 0.55, p25 = 0.70, p50 = 0.78, p75 = 0.84, p90 = 0.88, p100 = 0.95``
   For gross liquidation bonus ``B > 0``, swap slippage ``L >= 0``, base gas ``G >= 0``,
   and failed-bid revert gas ``R >= 0``:
       ``net_profit_if_won(s) = (1 - s) * B - L - G``
       ``E[net](s) = P_win(s) * net_profit_if_won(s) - (1 - P_win(s)) * R``

   Feasibility constraints enforced mechanically (fail closed -> ``SKIP``):
     - Hard max bid-share ceiling: ``0 <= s <= max_bid_share_cap <= 0.90``
     - Minimum net profit floor if won: ``net_profit_if_won(s) >= min_net_profit_usd >= $1.00``
     - Strictly positive expected value: ``E[net](s) > 0``

   On each linear CDF segment ``[a, b]`` with slope ``m = (P(b) - P(a)) / (b - a) > 0``,
   ``E[net](s)`` is a strictly concave quadratic whose exact interior stationary point is:
       ``s_vertex = ((B - L - G + R) / B - (P(a) / m - a)) / 2``
   Evaluating all segment stationary points, segment knots, and the feasibility ceiling
   ``s_cap = min(max_bid_share_cap, 1 - (L + G + min_net_profit_usd) / B)`` yields the
   provably exact global optimum ``bid_share*`` in exact ``Decimal`` arithmetic alongside
   the full ``0%..95%`` bid-share curve.

2. **Public PGA (30%) vs RedStone Atom OEV (70%-90%) Protocol Economics:**
   Models HyperEVM Morpho Blue (80% Atom share, $314k/30d historical bonus, 0 bps flash)
   and HyperLend v3.6 (90% Atom share, $64k/7d crash bonus, 4 bps flash), contrasting:
     - Public PGA at 30% bid share competing only for the 10%-20% public remainder
       (and winning 0% of contested 78%-88% Atom auctions), vs
     - RedStone Atom OEV solver at optimal ``bid_share*`` (78%-85%, capped <= 90%)
       unlocking the 80%-90% Atom OEV tier with zero off-chain revert gas.

3. **HYPE Bond (0.1..5.0 HYPE) & HYPE-vs-USD Priority-Spend Budget Calibration:**
   - Evaluates exact payback days across Quiet / Normal / Crash-Day (-20% HYPE) regimes
     at both entry USD and mark-to-market regime USD.
   - Detects the silent operator budget choke:
         ``max_daily_gas_hype * hype_usd < max_daily_priority_spend_usd``
     and stress-tests the same constraint under a -20% HYPE crash.

4. **Deterministic Causal Replay & Tamper-Evident Snapshots:**
   - ``causal_auction_digest_series`` updates empirical rival bid quantiles strictly from
     past auctions ``[0..t-1]`` before optimizing auction ``t`` (zero lookahead).
   - ``prove_causality`` verifies ``prefix_sha256`` invariance under suffix truncation,
     shuffling, reversal, negation, and perturbation.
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


PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
SCHEMA = "apex.redstone_atom_bid_optimizer.v1"
THREE_PLANE_ISOLATED = True

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_BPS = _D("10000")
_HYPE_STEP = _D("0.000001")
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

ACTION_BID = "BID"
ACTION_SKIP = "SKIP"

DEFAULT_MIN_NET_PROFIT_USD = _D("1.00")
HARD_MIN_NET_PROFIT_FLOOR_USD = _D("1.00")
DEFAULT_MAX_BID_SHARE_CAP = _D("0.90")
HARD_MAX_BID_SHARE_CEILING = _D("0.90")
PUBLIC_PGA_BID_SHARE = _D("0.30")
DEFAULT_GRID_MIN_SHARE = _D("0.00")
DEFAULT_GRID_MAX_SHARE = _D("0.95")
DEFAULT_GRID_STEP = _D("0.01")

BOND_MIN_HYPE = _D("0.1")
BOND_MAX_HYPE = _D("5.0")
DEFAULT_BOND_LADDER_HYPE: tuple[Decimal, ...] = (
    _D("0.1"),
    _D("0.25"),
    _D("0.5"),
    _D("1.0"),
    _D("2.0"),
    _D("3.0"),
    _D("5.0"),
)

REGIME_QUIET = "quiet"
REGIME_NORMAL = "normal"
REGIME_CRASH_DAY = "crash_day"
CRASH_DAY_HYPE_MULTIPLIER = _D("0.80")

SAMPLE_NOW_MS = 1_795_737_600_000  # 2026-11-27T00:00:00Z
_MAX_EPOCH_MS = 253_402_300_799_999

_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,96}$")
_HEX64_RE = re.compile(r"(?<![0-9a-fA-F])0x[a-fA-F0-9]{64}(?![0-9a-fA-F])")
_ADDRESS_RE = re.compile(r"(?<![0-9a-fA-F])0x[a-fA-F0-9]{40}(?![0-9a-fA-F])")

_FORBIDDEN_KEYS: frozenset[str] = frozenset({
    "apikey", "apisecret", "accesstoken", "accesskey", "authorization", "authtoken",
    "bearertoken", "clientsecret", "credential", "credentials", "deployerkey",
    "hlmainnetagentkey", "hltestnetkey", "mnemonic", "oevredstoneapikey",
    "operatorkey", "passphrase", "password", "privatekey", "refreshtoken",
    "secret", "secretkey", "seedphrase", "signingkey", "solverkey", "token",
    "walletkey", "walletprivatekey",
    "customerid", "customer", "customers", "customeremail", "customerwallet",
    "customerorders", "email", "emailaddress", "phone", "phonenumber",
    "fullname", "firstname", "lastname", "ssn", "taxid", "passport", "kyc", "pii",
})
_FORBIDDEN_PREFIXES: tuple[str, ...] = ("customer",)

__all__ = [
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "EXECUTION_MODE",
    "SCHEMA",
    "THREE_PLANE_ISOLATED",
    "ACTION_BID",
    "ACTION_SKIP",
    "DEFAULT_MIN_NET_PROFIT_USD",
    "HARD_MIN_NET_PROFIT_FLOOR_USD",
    "DEFAULT_MAX_BID_SHARE_CAP",
    "HARD_MAX_BID_SHARE_CEILING",
    "PUBLIC_PGA_BID_SHARE",
    "DEFAULT_GRID_MIN_SHARE",
    "DEFAULT_GRID_MAX_SHARE",
    "DEFAULT_GRID_STEP",
    "BOND_MIN_HYPE",
    "BOND_MAX_HYPE",
    "DEFAULT_BOND_LADDER_HYPE",
    "REGIME_QUIET",
    "REGIME_NORMAL",
    "REGIME_CRASH_DAY",
    "CRASH_DAY_HYPE_MULTIPLIER",
    "SAMPLE_NOW_MS",
    "ThreePlaneIsolationError",
    "RivalBidDistribution",
    "ProtocolProfile",
    "MORPHO_BLUE_PROFILE",
    "HYPERLEND_V36_PROFILE",
    "DEFAULT_PROTOCOL_PROFILES",
    "PUBLIC_MEMPOOL_RIVAL_DIST",
    "AuctionOpportunity",
    "AtomBidOptimizerConfig",
    "BidGridPoint",
    "AuctionEquilibriumResult",
    "ProtocolTierComparison",
    "RegimeSpec",
    "DEFAULT_REGIMES",
    "BondBudgetConfig",
    "BondPaybackRow",
    "BudgetMismatchReport",
    "scrub_hex_identifiers",
    "win_probability",
    "expected_net_profit",
    "evaluate_bid_grid",
    "solve_auction_equilibrium",
    "compare_protocol_tiers",
    "calibrate_bond_economics",
    "evaluate_hype_budget_mismatch",
    "optimize_atom_bidding",
    "verify_optimization_snapshot",
    "causal_auction_digest_series",
    "prove_causality",
    "sample_historical_auctions",
    "main",
]


class ThreePlaneIsolationError(ValueError):
    """Input contained forbidden secret, signing, or customer PII keys."""


# ---------------------------------------------------------------------------
# Strict fail-closed validation & canonical serialization helpers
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


def _strict_int(value: object, name: str, minimum: int = 0, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral):
        raise ValueError(f"{name} must be an integer")
    ival = int(value)
    if ival < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    if maximum is not None and ival > maximum:
        raise ValueError(f"{name} must be <= {maximum}")
    return ival


def _strict_identifier(value: object, name: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER_RE.match(value):
        raise ValueError(f"{name} must be a valid identifier [A-Za-z0-9_.:/-]{{1,96}}")
    return value


def _strict_share(value: object, name: str) -> Decimal:
    d = _strict_decimal(value, name)
    if d < _ZERO or d > _ONE:
        raise ValueError(f"{name} must lie in [0, 1], got {d}")
    return d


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


def scrub_hex_identifiers(text: str) -> str:
    """Redact 0x40 addresses and 0x64 hashes/keys into deterministic tags."""
    if not isinstance(text, str):
        raise ValueError("text must be a str")

    def _mask(match: re.Match[str], tag: str) -> str:
        digest = hashlib.sha256(match.group(0).lower().encode("ascii")).hexdigest()[:16]
        return f"[{tag}]-{digest}"

    out = _HEX64_RE.sub(lambda m: _mask(m, "redacted64"), text)
    out = _ADDRESS_RE.sub(lambda m: _mask(m, "redacted"), out)
    return out


def _ceil_step(value: Decimal, step: Decimal) -> Decimal:
    with localcontext(_CTX):
        return (value / step).to_integral_value(rounding=ROUND_CEILING) * step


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


def _json_value(obj: object) -> Any:
    if obj is None or isinstance(obj, (bool, int)):
        return obj
    if isinstance(obj, Decimal):
        return _format_decimal(obj)
    if isinstance(obj, str):
        return scrub_hex_identifiers(obj)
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


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RivalBidDistribution:
    """Piecewise-linear CDF quantiles of rival OEV solver bid shares in [0, 1].

    Defaults reflect empirical HyperEVM incumbent RedStone Atom bid shares:
    median 78%, p75 84%, p90 88% of gross liquidation bonus.
    """

    p0: Decimal = _D("0.55")
    p25: Decimal = _D("0.70")
    p50: Decimal = _D("0.78")
    p75: Decimal = _D("0.84")
    p90: Decimal = _D("0.88")
    p100: Decimal = _D("0.95")

    def __post_init__(self) -> None:
        q = (
            _strict_share(self.p0, "p0"),
            _strict_share(self.p25, "p25"),
            _strict_share(self.p50, "p50"),
            _strict_share(self.p75, "p75"),
            _strict_share(self.p90, "p90"),
            _strict_share(self.p100, "p100"),
        )
        for idx in range(len(q) - 1):
            if q[idx] > q[idx + 1]:
                raise ValueError("rival bid quantiles must be non-decreasing: p0 <= p25 <= p50 <= p75 <= p90 <= p100")
        if q[-1] <= q[0]:
            raise ValueError("rival bid distribution must have non-zero support width (p100 > p0)")
        for field_name, val in zip(("p0", "p25", "p50", "p75", "p90", "p100"), q):
            object.__setattr__(self, field_name, val)

    @property
    def knots(self) -> tuple[tuple[Decimal, Decimal], ...]:
        """Quantile knots ``(bid_share, cumulative_probability)``."""
        return (
            (self.p0, _D("0.00")),
            (self.p25, _D("0.25")),
            (self.p50, _D("0.50")),
            (self.p75, _D("0.75")),
            (self.p90, _D("0.90")),
            (self.p100, _D("1.00")),
        )

    @classmethod
    def empirical_hyperevm_incumbent(cls) -> RivalBidDistribution:
        """Empirical HyperEVM incumbent quantiles (p50=78%, p75=84%, p90=88%)."""
        return cls()

    @classmethod
    def from_observed_bids(
        cls,
        observed_shares: Sequence[object],
        *,
        prior: RivalBidDistribution | None = None,
        prior_weight: int = 4,
    ) -> RivalBidDistribution:
        """Compute an exact-Decimal empirical quantile distribution from observed shares.

        When ``prior`` is supplied, blends ``prior_weight`` synthetic prior anchor draws
        with the observed history so small sample sizes remain smooth and non-degenerate.
        """
        prior_weight = _strict_int(prior_weight, "prior_weight", 0)
        parsed = [_strict_share(x, f"observed_shares[{i}]") for i, x in enumerate(observed_shares)]
        if prior is not None and prior_weight > 0:
            anchors = (prior.p0, prior.p25, prior.p50, prior.p75, prior.p90, prior.p100)
            for _ in range(prior_weight):
                parsed.extend(anchors)
        if len(parsed) < 2:
            raise ValueError("at least 2 bid observations (or a prior) are required")
        parsed.sort()
        if parsed[-1] <= parsed[0]:
            # Widen infinitesimally within [0, 1] only if all observations are identical.
            lo = max(_ZERO, parsed[0] - _D("0.01"))
            hi = min(_ONE, parsed[-1] + _D("0.01"))
            return cls(
                p0=lo,
                p25=lo + (hi - lo) * _D("0.25"),
                p50=lo + (hi - lo) * _D("0.50"),
                p75=lo + (hi - lo) * _D("0.75"),
                p90=lo + (hi - lo) * _D("0.90"),
                p100=hi,
            )

        def _quantile(prob: Decimal) -> Decimal:
            with localcontext(_CTX):
                pos = prob * _D(len(parsed) - 1)
                lo_idx = int(pos)
                hi_idx = min(lo_idx + 1, len(parsed) - 1)
                frac = pos - _D(lo_idx)
                return parsed[lo_idx] + (parsed[hi_idx] - parsed[lo_idx]) * frac

        return cls(
            p0=_quantile(_D("0.00")),
            p25=_quantile(_D("0.25")),
            p50=_quantile(_D("0.50")),
            p75=_quantile(_D("0.75")),
            p90=_quantile(_D("0.90")),
            p100=_quantile(_D("1.00")),
        )


PUBLIC_MEMPOOL_RIVAL_DIST = RivalBidDistribution(
    p0=_D("0.15"),
    p25=_D("0.35"),
    p50=_D("0.45"),
    p75=_D("0.55"),
    p90=_D("0.65"),
    p100=_D("0.80"),
)


@dataclass(frozen=True)
class ProtocolProfile:
    """HyperEVM lending protocol liquidation bonus & RedStone Atom OEV profile."""

    protocol_id: str
    display_name: str
    atom_share: Decimal
    historical_bonus_usd: Decimal
    historical_window_days: int
    flash_fee_bps: Decimal
    typical_bonus_per_auction_usd: Decimal
    typical_swap_slippage_usd: Decimal
    typical_base_gas_usd: Decimal
    atom_revert_gas_usd: Decimal = _D("0.00")
    public_pga_revert_gas_usd: Decimal = _D("0.60")
    is_crash_window_history: bool = False

    def __post_init__(self) -> None:
        pid = _strict_identifier(self.protocol_id, "protocol_id")
        if not isinstance(self.display_name, str) or not self.display_name.strip():
            raise ValueError("display_name must be a non-empty string")
        atom_share = _strict_share(self.atom_share, "atom_share")
        hist_bonus = _strict_decimal(self.historical_bonus_usd, "historical_bonus_usd")
        if hist_bonus <= _ZERO:
            raise ValueError("historical_bonus_usd must be strictly positive")
        win_days = _strict_int(self.historical_window_days, "historical_window_days", 1, 3650)
        flash_bps = _strict_decimal(self.flash_fee_bps, "flash_fee_bps")
        if flash_bps < _ZERO or flash_bps >= _BPS:
            raise ValueError("flash_fee_bps must lie in [0, 10000)")
        typ_bonus = _strict_decimal(self.typical_bonus_per_auction_usd, "typical_bonus_per_auction_usd")
        if typ_bonus <= _ZERO:
            raise ValueError("typical_bonus_per_auction_usd must be strictly positive")
        typ_slip = _strict_decimal(self.typical_swap_slippage_usd, "typical_swap_slippage_usd")
        if typ_slip < _ZERO:
            raise ValueError("typical_swap_slippage_usd must be non-negative")
        typ_gas = _strict_decimal(self.typical_base_gas_usd, "typical_base_gas_usd")
        if typ_gas < _ZERO:
            raise ValueError("typical_base_gas_usd must be non-negative")
        atom_rev = _strict_decimal(self.atom_revert_gas_usd, "atom_revert_gas_usd")
        if atom_rev < _ZERO:
            raise ValueError("atom_revert_gas_usd must be non-negative")
        pub_rev = _strict_decimal(self.public_pga_revert_gas_usd, "public_pga_revert_gas_usd")
        if pub_rev < _ZERO:
            raise ValueError("public_pga_revert_gas_usd must be non-negative")
        if not isinstance(self.is_crash_window_history, bool):
            raise ValueError("is_crash_window_history must be a bool")

        object.__setattr__(self, "protocol_id", pid)
        object.__setattr__(self, "display_name", self.display_name.strip())
        object.__setattr__(self, "atom_share", atom_share)
        object.__setattr__(self, "historical_bonus_usd", hist_bonus)
        object.__setattr__(self, "historical_window_days", win_days)
        object.__setattr__(self, "flash_fee_bps", flash_bps)
        object.__setattr__(self, "typical_bonus_per_auction_usd", typ_bonus)
        object.__setattr__(self, "typical_swap_slippage_usd", typ_slip)
        object.__setattr__(self, "typical_base_gas_usd", typ_gas)
        object.__setattr__(self, "atom_revert_gas_usd", atom_rev)
        object.__setattr__(self, "public_pga_revert_gas_usd", pub_rev)

    @property
    def public_remainder_share(self) -> Decimal:
        with localcontext(_CTX):
            return _ONE - self.atom_share

    @property
    def historical_daily_bonus_usd(self) -> Decimal:
        with localcontext(_CTX):
            return self.historical_bonus_usd / _D(self.historical_window_days)


MORPHO_BLUE_PROFILE = ProtocolProfile(
    protocol_id="morpho_blue",
    display_name="Morpho Blue (HyperEVM)",
    atom_share=_D("0.80"),
    historical_bonus_usd=_D("314000"),
    historical_window_days=30,
    flash_fee_bps=_D("0"),
    typical_bonus_per_auction_usd=_D("500"),
    typical_swap_slippage_usd=_D("12.00"),
    typical_base_gas_usd=_D("1.50"),
    atom_revert_gas_usd=_D("0.00"),
    public_pga_revert_gas_usd=_D("0.60"),
    is_crash_window_history=False,
)

HYPERLEND_V36_PROFILE = ProtocolProfile(
    protocol_id="hyperlend_v3_6",
    display_name="HyperLend v3.6 (HyperEVM)",
    atom_share=_D("0.90"),
    historical_bonus_usd=_D("64000"),
    historical_window_days=7,
    flash_fee_bps=_D("4"),
    typical_bonus_per_auction_usd=_D("550"),
    typical_swap_slippage_usd=_D("16.50"),
    typical_base_gas_usd=_D("1.60"),
    atom_revert_gas_usd=_D("0.00"),
    public_pga_revert_gas_usd=_D("0.75"),
    is_crash_window_history=True,
)

DEFAULT_PROTOCOL_PROFILES: tuple[ProtocolProfile, ...] = (
    MORPHO_BLUE_PROFILE,
    HYPERLEND_V36_PROFILE,
)


@dataclass(frozen=True)
class AuctionOpportunity:
    """Single RedStone Atom OEV liquidation auction input."""

    auction_id: str
    protocol: str
    gross_bonus_usd: Decimal
    swap_slippage_usd: Decimal
    base_gas_usd: Decimal
    revert_gas_usd: Decimal = _D("0.00")
    timestamp_ms: int = SAMPLE_NOW_MS
    observed_rival_winning_share: Decimal | None = None

    def __post_init__(self) -> None:
        aid = _strict_identifier(self.auction_id, "auction_id")
        proto = _strict_identifier(self.protocol, "protocol")
        bonus = _strict_decimal(self.gross_bonus_usd, "gross_bonus_usd")
        if bonus <= _ZERO:
            raise ValueError("gross_bonus_usd must be strictly positive")
        slip = _strict_decimal(self.swap_slippage_usd, "swap_slippage_usd")
        if slip < _ZERO:
            raise ValueError("swap_slippage_usd must be non-negative")
        base_gas = _strict_decimal(self.base_gas_usd, "base_gas_usd")
        if base_gas < _ZERO:
            raise ValueError("base_gas_usd must be non-negative")
        rev_gas = _strict_decimal(self.revert_gas_usd, "revert_gas_usd")
        if rev_gas < _ZERO:
            raise ValueError("revert_gas_usd must be non-negative")
        ts = _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS)
        obs = None
        if self.observed_rival_winning_share is not None:
            obs = _strict_share(self.observed_rival_winning_share, "observed_rival_winning_share")

        object.__setattr__(self, "auction_id", aid)
        object.__setattr__(self, "protocol", proto)
        object.__setattr__(self, "gross_bonus_usd", bonus)
        object.__setattr__(self, "swap_slippage_usd", slip)
        object.__setattr__(self, "base_gas_usd", base_gas)
        object.__setattr__(self, "revert_gas_usd", rev_gas)
        object.__setattr__(self, "timestamp_ms", ts)
        object.__setattr__(self, "observed_rival_winning_share", obs)


@dataclass(frozen=True)
class AtomBidOptimizerConfig:
    """Optimizer guardrails with hard profit floor (>= $1.00) and bid ceiling (<= 0.90)."""

    min_net_profit_usd: Decimal = DEFAULT_MIN_NET_PROFIT_USD
    max_bid_share_cap: Decimal = DEFAULT_MAX_BID_SHARE_CAP
    public_pga_bid_share: Decimal = PUBLIC_PGA_BID_SHARE
    grid_min_share: Decimal = DEFAULT_GRID_MIN_SHARE
    grid_max_share: Decimal = DEFAULT_GRID_MAX_SHARE
    grid_step: Decimal = DEFAULT_GRID_STEP
    max_telemetry_age_ms: int = 5_000

    def __post_init__(self) -> None:
        min_prof = _strict_decimal(self.min_net_profit_usd, "min_net_profit_usd")
        if min_prof < HARD_MIN_NET_PROFIT_FLOOR_USD:
            raise ValueError(f"min_net_profit_usd must be >= {HARD_MIN_NET_PROFIT_FLOOR_USD}")
        max_cap = _strict_share(self.max_bid_share_cap, "max_bid_share_cap")
        if max_cap <= _ZERO or max_cap > HARD_MAX_BID_SHARE_CEILING:
            raise ValueError(f"max_bid_share_cap must lie in (0, {HARD_MAX_BID_SHARE_CEILING}]")
        pga_share = _strict_share(self.public_pga_bid_share, "public_pga_bid_share")
        g_min = _strict_share(self.grid_min_share, "grid_min_share")
        g_max = _strict_share(self.grid_max_share, "grid_max_share")
        if g_max <= g_min:
            raise ValueError("grid_max_share must be strictly greater than grid_min_share")
        g_step = _strict_decimal(self.grid_step, "grid_step")
        if g_step <= _ZERO or g_step > _D("0.10"):
            raise ValueError("grid_step must lie in (0, 0.10]")
        max_age = _strict_int(self.max_telemetry_age_ms, "max_telemetry_age_ms", 0)

        object.__setattr__(self, "min_net_profit_usd", min_prof)
        object.__setattr__(self, "max_bid_share_cap", max_cap)
        object.__setattr__(self, "public_pga_bid_share", pga_share)
        object.__setattr__(self, "grid_min_share", g_min)
        object.__setattr__(self, "grid_max_share", g_max)
        object.__setattr__(self, "grid_step", g_step)
        object.__setattr__(self, "max_telemetry_age_ms", max_age)


@dataclass(frozen=True)
class BidGridPoint:
    """Single point on the 0%..95% bid-share evaluation grid."""

    bid_share: Decimal
    bid_usd: Decimal
    win_probability: Decimal
    net_profit_if_won_usd: Decimal
    expected_net_profit_usd: Decimal
    meets_profit_floor: bool
    within_bid_share_cap: bool
    feasible: bool


@dataclass(frozen=True)
class AuctionEquilibriumResult:
    """Exact optimal bid-share equilibrium and PGA 30% comparison for one auction."""

    auction_id: str
    protocol: str
    action: str
    should_bid: bool
    skip_reason: str | None
    optimal_bid_share: Decimal | None
    optimal_bid_usd: Decimal | None
    optimal_win_probability: Decimal
    net_profit_if_won_usd: Decimal
    expected_net_profit_usd: Decimal
    max_feasible_bid_share: Decimal | None
    best_grid_bid_share: Decimal | None
    best_grid_expected_net_usd: Decimal
    pga_30pct_win_probability: Decimal
    pga_30pct_net_profit_if_won_usd: Decimal
    pga_30pct_expected_net_usd: Decimal
    atom_vs_pga_30pct_ev_uplift_usd: Decimal
    grid: tuple[BidGridPoint, ...]


@dataclass(frozen=True)
class ProtocolTierComparison:
    """Protocol-level comparison between Public PGA (30%) and RedStone Atom OEV solver."""

    protocol_id: str
    display_name: str
    atom_share: Decimal
    public_remainder_share: Decimal
    historical_bonus_usd: Decimal
    historical_window_days: int
    historical_daily_bonus_usd: Decimal
    public_pga_bid_share: Decimal
    public_pga_accessible_daily_bonus_usd: Decimal
    public_pga_atom_auction_win_prob: Decimal
    public_pga_remainder_win_prob: Decimal
    public_pga_expected_daily_net_usd: Decimal
    atom_optimal_bid_share: Decimal | None
    atom_win_probability: Decimal
    atom_accessible_daily_bonus_usd: Decimal
    atom_expected_daily_net_usd: Decimal
    atom_expected_monthly_net_usd: Decimal
    daily_net_uplift_usd: Decimal
    uplift_multiple: Decimal | None
    representative_equilibrium: AuctionEquilibriumResult


@dataclass(frozen=True)
class RegimeSpec:
    """Market volatility regime multiplier for HYPE bond payback analysis."""

    regime_id: str
    hype_price_multiplier: Decimal
    volume_multiplier: Decimal
    description: str

    def __post_init__(self) -> None:
        rid = _strict_identifier(self.regime_id, "regime_id")
        h_mult = _strict_decimal(self.hype_price_multiplier, "hype_price_multiplier")
        if h_mult <= _ZERO:
            raise ValueError("hype_price_multiplier must be strictly positive")
        v_mult = _strict_decimal(self.volume_multiplier, "volume_multiplier")
        if v_mult < _ZERO:
            raise ValueError("volume_multiplier must be non-negative")
        if not isinstance(self.description, str) or not self.description.strip():
            raise ValueError("description must be non-empty")
        object.__setattr__(self, "regime_id", rid)
        object.__setattr__(self, "hype_price_multiplier", h_mult)
        object.__setattr__(self, "volume_multiplier", v_mult)
        object.__setattr__(self, "description", self.description.strip())


DEFAULT_REGIMES: tuple[RegimeSpec, ...] = (
    RegimeSpec(
        regime_id=REGIME_QUIET,
        hype_price_multiplier=_D("1.00"),
        volume_multiplier=_D("0.35"),
        description="Low-volatility quiet regime (0.35x normal liquidation volume, flat HYPE)",
    ),
    RegimeSpec(
        regime_id=REGIME_NORMAL,
        hype_price_multiplier=_D("1.00"),
        volume_multiplier=_D("1.00"),
        description="Baseline normal regime (1.00x liquidation volume, flat HYPE)",
    ),
    RegimeSpec(
        regime_id=REGIME_CRASH_DAY,
        hype_price_multiplier=CRASH_DAY_HYPE_MULTIPLIER,
        volume_multiplier=_D("3.00"),
        description="Crash-day cascade regime (-20% HYPE spot, 3.00x liquidation volume)",
    ),
)


@dataclass(frozen=True)
class BondBudgetConfig:
    """HYPE Atom solver bond ladder and daily priority-spend budget parameters."""

    hype_usd: Decimal = _D("25.00")
    bond_ladder_hype: tuple[Decimal, ...] = DEFAULT_BOND_LADDER_HYPE
    max_daily_gas_hype: Decimal = _D("0.50")
    max_daily_priority_spend_usd: Decimal = _D("250.00")
    per_tx_priority_cap_usd: Decimal = _D("250.00")

    def __post_init__(self) -> None:
        hype_usd = _strict_decimal(self.hype_usd, "hype_usd")
        if hype_usd <= _ZERO:
            raise ValueError("hype_usd must be strictly positive")
        if not isinstance(self.bond_ladder_hype, Sequence) or not self.bond_ladder_hype:
            raise ValueError("bond_ladder_hype must be a non-empty sequence")
        parsed_ladder: list[Decimal] = []
        for idx, b in enumerate(self.bond_ladder_hype):
            bd = _strict_decimal(b, f"bond_ladder_hype[{idx}]")
            if bd < BOND_MIN_HYPE or bd > BOND_MAX_HYPE:
                raise ValueError(f"bond_ladder_hype[{idx}] must lie in [{BOND_MIN_HYPE}, {BOND_MAX_HYPE}] HYPE")
            if parsed_ladder and bd <= parsed_ladder[-1]:
                raise ValueError("bond_ladder_hype must be strictly increasing")
            parsed_ladder.append(bd)
        max_gas_hype = _strict_decimal(self.max_daily_gas_hype, "max_daily_gas_hype")
        if max_gas_hype < _ZERO:
            raise ValueError("max_daily_gas_hype must be non-negative")
        max_daily_usd = _strict_decimal(self.max_daily_priority_spend_usd, "max_daily_priority_spend_usd")
        if max_daily_usd < _ZERO:
            raise ValueError("max_daily_priority_spend_usd must be non-negative")
        per_tx_usd = _strict_decimal(self.per_tx_priority_cap_usd, "per_tx_priority_cap_usd")
        if per_tx_usd < _ZERO:
            raise ValueError("per_tx_priority_cap_usd must be non-negative")

        object.__setattr__(self, "hype_usd", hype_usd)
        object.__setattr__(self, "bond_ladder_hype", tuple(parsed_ladder))
        object.__setattr__(self, "max_daily_gas_hype", max_gas_hype)
        object.__setattr__(self, "max_daily_priority_spend_usd", max_daily_usd)
        object.__setattr__(self, "per_tx_priority_cap_usd", per_tx_usd)


@dataclass(frozen=True)
class BondPaybackRow:
    """Exact payback-day metrics for one (regime, bond_hype) cell."""

    regime: str
    bond_hype: Decimal
    hype_usd: Decimal
    bond_cost_entry_usd: Decimal
    bond_cost_regime_usd: Decimal
    daily_expected_net_profit_usd: Decimal
    payback_days_entry_usd: Decimal | None
    payback_days_regime_usd: Decimal | None
    payback_viable: bool


@dataclass(frozen=True)
class BudgetMismatchReport:
    """HYPE-vs-USD daily priority-spend choke diagnostics (spot & -20% HYPE crash)."""

    max_daily_gas_hype: Decimal
    hype_usd: Decimal
    daily_gas_budget_usd: Decimal
    max_daily_priority_spend_usd: Decimal
    per_tx_priority_cap_usd: Decimal
    mismatch_detected: bool
    shortfall_usd: Decimal
    choke_ratio: Decimal
    effective_daily_spend_cap_usd: Decimal
    per_tx_cap_choked: bool
    recommended_min_daily_gas_hype: Decimal
    crash_day_hype_usd: Decimal
    crash_day_daily_gas_budget_usd: Decimal
    crash_day_mismatch_detected: bool
    crash_day_shortfall_usd: Decimal
    recommended_crash_safe_daily_gas_hype: Decimal
    severity: str


# ---------------------------------------------------------------------------
# Capability 1: First-price sealed-bid OEV auction equilibrium
# ---------------------------------------------------------------------------


def win_probability(
    bid_share: object,
    rival_dist: RivalBidDistribution | None = None,
) -> Decimal:
    """Compute exact win probability ``P_win(bid_share)`` against ``rival_dist``.

    Fails closed (raises ``ValueError``) if ``bid_share`` is non-finite, boolean,
    or outside ``[0, 1]``.
    """
    s = _strict_share(bid_share, "bid_share")
    dist = rival_dist if rival_dist is not None else RivalBidDistribution.empirical_hyperevm_incumbent()
    if not isinstance(dist, RivalBidDistribution):
        raise ValueError("rival_dist must be a RivalBidDistribution instance")

    knots = dist.knots
    if s <= knots[0][0]:
        return _ZERO
    if s >= knots[-1][0]:
        return _ONE

    with localcontext(_CTX):
        for idx in range(len(knots) - 1):
            x0, y0 = knots[idx]
            x1, y1 = knots[idx + 1]
            if s <= x1:
                if x1 == x0:
                    return y1
                return y0 + (y1 - y0) * (s - x0) / (x1 - x0)
    return _ONE


def expected_net_profit(
    bid_share: object,
    gross_bonus_usd: object,
    swap_slippage_usd: object,
    base_gas_usd: object,
    revert_gas_usd: object = _ZERO,
    rival_dist: RivalBidDistribution | None = None,
) -> tuple[Decimal, Decimal, Decimal]:
    """Return ``(P_win(s), net_profit_if_won_usd, E[net](s))`` in exact Decimal.

    Formula:
        ``net_if_won = (1 - s) * bonus - swap_slippage - base_gas``
        ``E[net]     = P_win(s) * net_if_won - (1 - P_win(s)) * revert_gas``
    """
    s = _strict_share(bid_share, "bid_share")
    bonus = _strict_decimal(gross_bonus_usd, "gross_bonus_usd")
    if bonus <= _ZERO:
        raise ValueError("gross_bonus_usd must be strictly positive")
    slip = _strict_decimal(swap_slippage_usd, "swap_slippage_usd")
    if slip < _ZERO:
        raise ValueError("swap_slippage_usd must be non-negative")
    gas = _strict_decimal(base_gas_usd, "base_gas_usd")
    if gas < _ZERO:
        raise ValueError("base_gas_usd must be non-negative")
    rev = _strict_decimal(revert_gas_usd, "revert_gas_usd")
    if rev < _ZERO:
        raise ValueError("revert_gas_usd must be non-negative")

    p_win = win_probability(s, rival_dist)
    with localcontext(_CTX):
        net_if_won = (_ONE - s) * bonus - slip - gas
        e_net = p_win * net_if_won - (_ONE - p_win) * rev
    return p_win, net_if_won, e_net


def _grid_shares(cfg: AtomBidOptimizerConfig) -> tuple[Decimal, ...]:
    shares: list[Decimal] = []
    with localcontext(_CTX):
        step_idx = 0
        while True:
            s = cfg.grid_min_share + _D(step_idx) * cfg.grid_step
            if s > cfg.grid_max_share:
                break
            shares.append(s)
            step_idx += 1
        if not shares or shares[-1] < cfg.grid_max_share:
            shares.append(cfg.grid_max_share)
    return tuple(shares)


def evaluate_bid_grid(
    opportunity: AuctionOpportunity,
    rival_dist: RivalBidDistribution | None = None,
    config: AtomBidOptimizerConfig | None = None,
) -> tuple[BidGridPoint, ...]:
    """Evaluate the 0%..95% bid-share grid for a single liquidation opportunity."""
    if not isinstance(opportunity, AuctionOpportunity):
        raise ValueError("opportunity must be an AuctionOpportunity instance")
    dist = rival_dist if rival_dist is not None else RivalBidDistribution.empirical_hyperevm_incumbent()
    cfg = config if config is not None else AtomBidOptimizerConfig()
    if not isinstance(dist, RivalBidDistribution):
        raise ValueError("rival_dist must be a RivalBidDistribution instance")
    if not isinstance(cfg, AtomBidOptimizerConfig):
        raise ValueError("config must be an AtomBidOptimizerConfig instance")

    points: list[BidGridPoint] = []
    for s in _grid_shares(cfg):
        p_win, net_if_won, e_net = expected_net_profit(
            s,
            opportunity.gross_bonus_usd,
            opportunity.swap_slippage_usd,
            opportunity.base_gas_usd,
            opportunity.revert_gas_usd,
            dist,
        )
        with localcontext(_CTX):
            bid_usd = s * opportunity.gross_bonus_usd
        meets_floor = net_if_won >= cfg.min_net_profit_usd
        within_cap = s <= cfg.max_bid_share_cap
        feasible = meets_floor and within_cap and e_net > _ZERO
        points.append(
            BidGridPoint(
                bid_share=s,
                bid_usd=bid_usd,
                win_probability=p_win,
                net_profit_if_won_usd=net_if_won,
                expected_net_profit_usd=e_net,
                meets_profit_floor=meets_floor,
                within_bid_share_cap=within_cap,
                feasible=feasible,
            )
        )
    return tuple(points)


def solve_auction_equilibrium(
    opportunity: AuctionOpportunity,
    rival_dist: RivalBidDistribution | None = None,
    config: AtomBidOptimizerConfig | None = None,
    *,
    now_ms: int | None = None,
) -> AuctionEquilibriumResult:
    """Find the exact optimal ``bid_share*`` maximizing ``E[net]`` subject to guardrails.

    Enforces:
      - optional telemetry freshness check when ``now_ms`` is passed
      - ``net_profit_if_won_usd >= config.min_net_profit_usd`` (>= $1.00)
      - ``bid_share <= config.max_bid_share_cap`` (<= 0.90)
      - ``expected_net_profit_usd > 0``
    """
    if not isinstance(opportunity, AuctionOpportunity):
        raise ValueError("opportunity must be an AuctionOpportunity instance")
    dist = rival_dist if rival_dist is not None else RivalBidDistribution.empirical_hyperevm_incumbent()
    cfg = config if config is not None else AtomBidOptimizerConfig()
    if not isinstance(dist, RivalBidDistribution):
        raise ValueError("rival_dist must be a RivalBidDistribution instance")
    if not isinstance(cfg, AtomBidOptimizerConfig):
        raise ValueError("config must be an AtomBidOptimizerConfig instance")

    grid = evaluate_bid_grid(opportunity, dist, cfg)
    pga_p_win, pga_net_if_won, pga_e_net = expected_net_profit(
        cfg.public_pga_bid_share,
        opportunity.gross_bonus_usd,
        opportunity.swap_slippage_usd,
        opportunity.base_gas_usd,
        opportunity.revert_gas_usd,
        dist,
    )

    def _skip(reason: str, max_feasible: Decimal | None = None) -> AuctionEquilibriumResult:
        return AuctionEquilibriumResult(
            auction_id=opportunity.auction_id,
            protocol=opportunity.protocol,
            action=ACTION_SKIP,
            should_bid=False,
            skip_reason=reason,
            optimal_bid_share=None,
            optimal_bid_usd=None,
            optimal_win_probability=_ZERO,
            net_profit_if_won_usd=_ZERO,
            expected_net_profit_usd=_ZERO,
            max_feasible_bid_share=max_feasible,
            best_grid_bid_share=None,
            best_grid_expected_net_usd=_ZERO,
            pga_30pct_win_probability=pga_p_win,
            pga_30pct_net_profit_if_won_usd=pga_net_if_won,
            pga_30pct_expected_net_usd=pga_e_net,
            atom_vs_pga_30pct_ev_uplift_usd=-pga_e_net,
            grid=grid,
        )

    if now_ms is not None:
        now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
        if opportunity.timestamp_ms > now:
            return _skip("FUTURE_TIMESTAMP")
        if now - opportunity.timestamp_ms > cfg.max_telemetry_age_ms:
            return _skip("STALE_TELEMETRY")

    B = opportunity.gross_bonus_usd
    C = opportunity.swap_slippage_usd + opportunity.base_gas_usd
    R = opportunity.revert_gas_usd

    with localcontext(_CTX):
        net_at_zero = B - C
        if net_at_zero <= _ZERO:
            return _skip("HIGH_SLIPPAGE_OR_GAS")
        if net_at_zero < cfg.min_net_profit_usd:
            return _skip("BELOW_MIN_PROFIT_FLOOR")

        max_share_for_floor = (B - C - cfg.min_net_profit_usd) / B
        s_cap = min(cfg.max_bid_share_cap, max_share_for_floor)
        if s_cap < _ZERO:
            return _skip("BELOW_MIN_PROFIT_FLOOR")

        # Collect all exact candidate maximizers on [0, s_cap]:
        # endpoints, CDF knots within [0, s_cap], and concave quadratic vertices per segment.
        candidates: list[Decimal] = [_ZERO, s_cap]
        knots = dist.knots
        for idx in range(len(knots) - 1):
            a, pa = knots[idx]
            b, pb = knots[idx + 1]
            if a <= s_cap:
                candidates.append(a)
            if b <= s_cap:
                candidates.append(b)
            seg_lo = a
            seg_hi = min(b, s_cap)
            if seg_hi > seg_lo and pb > pa and b > a:
                slope = (pb - pa) / (b - a)
                s_vertex = ((B - C + R) / B - (pa / slope - a)) / _TWO
                if seg_lo <= s_vertex <= seg_hi:
                    candidates.append(s_vertex)

        # Deduplicate deterministically and evaluate exact E[net].
        unique_candidates = sorted(set(candidates))
        best_s: Decimal | None = None
        best_p = _ZERO
        best_net_if_won = _ZERO
        best_ev = _ZERO

        for s in unique_candidates:
            p_win, net_if_won, e_net = expected_net_profit(s, B, opportunity.swap_slippage_usd, opportunity.base_gas_usd, R, dist)
            if net_if_won < cfg.min_net_profit_usd:
                continue
            if s > cfg.max_bid_share_cap:
                continue
            if p_win <= _ZERO or e_net <= _ZERO:
                continue
            if best_s is None or e_net > best_ev or (e_net == best_ev and s < best_s):
                best_s = s
                best_p = p_win
                best_net_if_won = net_if_won
                best_ev = e_net

        if best_s is None:
            if win_probability(s_cap, dist) <= _ZERO:
                return _skip("ZERO_WIN_PROBABILITY", max_feasible=s_cap)
            return _skip("NEGATIVE_EV", max_feasible=s_cap)

        # Best feasible point on the discrete 0%..95% grid.
        feasible_grid = [pt for pt in grid if pt.feasible]
        if feasible_grid:
            best_pt = max(feasible_grid, key=lambda pt: (pt.expected_net_profit_usd, -pt.bid_share))
            best_grid_share: Decimal | None = best_pt.bid_share
            best_grid_ev = best_pt.expected_net_profit_usd
        else:
            best_grid_share = None
            best_grid_ev = _ZERO

        optimal_bid_usd = best_s * B
        uplift = best_ev - pga_e_net

    return AuctionEquilibriumResult(
        auction_id=opportunity.auction_id,
        protocol=opportunity.protocol,
        action=ACTION_BID,
        should_bid=True,
        skip_reason=None,
        optimal_bid_share=best_s,
        optimal_bid_usd=optimal_bid_usd,
        optimal_win_probability=best_p,
        net_profit_if_won_usd=best_net_if_won,
        expected_net_profit_usd=best_ev,
        max_feasible_bid_share=s_cap,
        best_grid_bid_share=best_grid_share,
        best_grid_expected_net_usd=best_grid_ev,
        pga_30pct_win_probability=pga_p_win,
        pga_30pct_net_profit_if_won_usd=pga_net_if_won,
        pga_30pct_expected_net_usd=pga_e_net,
        atom_vs_pga_30pct_ev_uplift_usd=uplift,
        grid=grid,
    )


def compare_protocol_tiers(
    profiles: Sequence[ProtocolProfile] = DEFAULT_PROTOCOL_PROFILES,
    rival_dist: RivalBidDistribution | None = None,
    config: AtomBidOptimizerConfig | None = None,
    public_rival_dist: RivalBidDistribution = PUBLIC_MEMPOOL_RIVAL_DIST,
) -> tuple[ProtocolTierComparison, ...]:
    """Compare Public PGA (30% on 10-20% public remainder) vs RedStone Atom (80-90% tier)."""
    if not isinstance(profiles, Sequence) or not profiles:
        raise ValueError("profiles must be a non-empty sequence of ProtocolProfile")
    dist = rival_dist if rival_dist is not None else RivalBidDistribution.empirical_hyperevm_incumbent()
    cfg = config if config is not None else AtomBidOptimizerConfig()
    if not isinstance(public_rival_dist, RivalBidDistribution):
        raise ValueError("public_rival_dist must be a RivalBidDistribution instance")

    results: list[ProtocolTierComparison] = []
    for prof in profiles:
        if not isinstance(prof, ProtocolProfile):
            raise ValueError("every element of profiles must be a ProtocolProfile")

        rep_opp = AuctionOpportunity(
            auction_id=f"rep-{prof.protocol_id}",
            protocol=prof.protocol_id,
            gross_bonus_usd=prof.typical_bonus_per_auction_usd,
            swap_slippage_usd=prof.typical_swap_slippage_usd,
            base_gas_usd=prof.typical_base_gas_usd,
            revert_gas_usd=prof.atom_revert_gas_usd,
            timestamp_ms=SAMPLE_NOW_MS,
        )
        eq = solve_auction_equilibrium(rep_opp, dist, cfg)

        with localcontext(_CTX):
            daily_bonus = prof.historical_daily_bonus_usd
            atom_daily_bonus = daily_bonus * prof.atom_share
            public_daily_bonus = daily_bonus * prof.public_remainder_share

            # Public PGA 30% evaluated on the 10-20% public remainder (with on-chain revert gas).
            pub_p_win, _pub_net_won, pub_e_net = expected_net_profit(
                cfg.public_pga_bid_share,
                prof.typical_bonus_per_auction_usd,
                prof.typical_swap_slippage_usd,
                prof.typical_base_gas_usd,
                prof.public_pga_revert_gas_usd,
                public_rival_dist,
            )
            pub_efficiency = max(_ZERO, pub_e_net / prof.typical_bonus_per_auction_usd)
            pub_daily_net = public_daily_bonus * pub_efficiency

            # Atom solver evaluated on the 80-90% Atom OEV tier (optimal bid_share*).
            atom_efficiency = (
                eq.expected_net_profit_usd / prof.typical_bonus_per_auction_usd if eq.should_bid else _ZERO
            )
            atom_daily_net = atom_daily_bonus * atom_efficiency
            atom_monthly_net = atom_daily_net * _D("30")
            uplift_daily = atom_daily_net - pub_daily_net
            uplift_mult = (atom_daily_net / pub_daily_net) if pub_daily_net > _ZERO else None

        results.append(
            ProtocolTierComparison(
                protocol_id=prof.protocol_id,
                display_name=prof.display_name,
                atom_share=prof.atom_share,
                public_remainder_share=prof.public_remainder_share,
                historical_bonus_usd=prof.historical_bonus_usd,
                historical_window_days=prof.historical_window_days,
                historical_daily_bonus_usd=daily_bonus,
                public_pga_bid_share=cfg.public_pga_bid_share,
                public_pga_accessible_daily_bonus_usd=public_daily_bonus,
                public_pga_atom_auction_win_prob=eq.pga_30pct_win_probability,
                public_pga_remainder_win_prob=pub_p_win,
                public_pga_expected_daily_net_usd=pub_daily_net,
                atom_optimal_bid_share=eq.optimal_bid_share,
                atom_win_probability=eq.optimal_win_probability,
                atom_accessible_daily_bonus_usd=atom_daily_bonus,
                atom_expected_daily_net_usd=atom_daily_net,
                atom_expected_monthly_net_usd=atom_monthly_net,
                daily_net_uplift_usd=uplift_daily,
                uplift_multiple=uplift_mult,
                representative_equilibrium=eq,
            )
        )
    return tuple(results)


# ---------------------------------------------------------------------------
# Capability 2: HYPE bond payback & HYPE-vs-USD daily budget mismatch
# ---------------------------------------------------------------------------


def calibrate_bond_economics(
    base_daily_net_usd: object,
    bond_config: BondBudgetConfig | None = None,
    regimes: Sequence[RegimeSpec] = DEFAULT_REGIMES,
) -> tuple[BondPaybackRow, ...]:
    """Compute exact payback days for 0.1..5.0 HYPE bonds across Quiet/Normal/Crash regimes."""
    daily_base = _strict_decimal(base_daily_net_usd, "base_daily_net_usd")
    if daily_base < _ZERO:
        raise ValueError("base_daily_net_usd must be non-negative")
    bcfg = bond_config if bond_config is not None else BondBudgetConfig()
    if not isinstance(bcfg, BondBudgetConfig):
        raise ValueError("bond_config must be a BondBudgetConfig instance")
    if not isinstance(regimes, Sequence) or not regimes:
        raise ValueError("regimes must be a non-empty sequence of RegimeSpec")

    rows: list[BondPaybackRow] = []
    with localcontext(_CTX):
        for reg in regimes:
            if not isinstance(reg, RegimeSpec):
                raise ValueError("every element of regimes must be a RegimeSpec")
            reg_hype_usd = bcfg.hype_usd * reg.hype_price_multiplier
            reg_daily_net = daily_base * reg.volume_multiplier
            for bond_hype in bcfg.bond_ladder_hype:
                entry_cost = bond_hype * bcfg.hype_usd
                regime_cost = bond_hype * reg_hype_usd
                if reg_daily_net > _ZERO:
                    pb_entry: Decimal | None = entry_cost / reg_daily_net
                    pb_regime: Decimal | None = regime_cost / reg_daily_net
                    viable = True
                else:
                    pb_entry = None
                    pb_regime = None
                    viable = False
                rows.append(
                    BondPaybackRow(
                        regime=reg.regime_id,
                        bond_hype=bond_hype,
                        hype_usd=reg_hype_usd,
                        bond_cost_entry_usd=entry_cost,
                        bond_cost_regime_usd=regime_cost,
                        daily_expected_net_profit_usd=reg_daily_net,
                        payback_days_entry_usd=pb_entry,
                        payback_days_regime_usd=pb_regime,
                        payback_viable=viable,
                    )
                )
    return tuple(rows)


def evaluate_hype_budget_mismatch(bond_config: BondBudgetConfig) -> BudgetMismatchReport:
    """Detect HYPE-vs-USD daily priority-spend budget choke (spot & -20% HYPE crash).

    Triggers ``mismatch_detected = True`` whenever:
        ``max_daily_gas_hype * hype_usd < max_daily_priority_spend_usd``
    """
    if not isinstance(bond_config, BondBudgetConfig):
        raise ValueError("bond_config must be a BondBudgetConfig instance")

    with localcontext(_CTX):
        daily_gas_usd = bond_config.max_daily_gas_hype * bond_config.hype_usd
        target_usd = bond_config.max_daily_priority_spend_usd
        mismatch = daily_gas_usd < target_usd
        shortfall = max(_ZERO, target_usd - daily_gas_usd)
        choke_ratio = (daily_gas_usd / target_usd) if target_usd > _ZERO else _ONE
        effective_cap = min(daily_gas_usd, target_usd)
        per_tx_choked = bond_config.per_tx_priority_cap_usd > daily_gas_usd
        rec_min_hype = _ceil_step(target_usd / bond_config.hype_usd, _HYPE_STEP) if target_usd > _ZERO else _ZERO

        crash_hype_usd = bond_config.hype_usd * CRASH_DAY_HYPE_MULTIPLIER
        crash_daily_gas_usd = bond_config.max_daily_gas_hype * crash_hype_usd
        crash_mismatch = crash_daily_gas_usd < target_usd
        crash_shortfall = max(_ZERO, target_usd - crash_daily_gas_usd)
        rec_crash_hype = _ceil_step(target_usd / crash_hype_usd, _HYPE_STEP) if target_usd > _ZERO else _ZERO

        if mismatch:
            severity = "CHOKED"
        elif crash_mismatch:
            severity = "CRASH_AT_RISK"
        else:
            severity = "HEALTHY"

    return BudgetMismatchReport(
        max_daily_gas_hype=bond_config.max_daily_gas_hype,
        hype_usd=bond_config.hype_usd,
        daily_gas_budget_usd=daily_gas_usd,
        max_daily_priority_spend_usd=target_usd,
        per_tx_priority_cap_usd=bond_config.per_tx_priority_cap_usd,
        mismatch_detected=mismatch,
        shortfall_usd=shortfall,
        choke_ratio=choke_ratio,
        effective_daily_spend_cap_usd=effective_cap,
        per_tx_cap_choked=per_tx_choked,
        recommended_min_daily_gas_hype=rec_min_hype,
        crash_day_hype_usd=crash_hype_usd,
        crash_day_daily_gas_budget_usd=crash_daily_gas_usd,
        crash_day_mismatch_detected=crash_mismatch,
        crash_day_shortfall_usd=crash_shortfall,
        recommended_crash_safe_daily_gas_hype=rec_crash_hype,
        severity=severity,
    )


# ---------------------------------------------------------------------------
# Capability 3: End-to-end optimizer, causality proof, snapshot seal & CLI
# ---------------------------------------------------------------------------


def sample_historical_auctions(now_ms: int = SAMPLE_NOW_MS) -> list[AuctionOpportunity]:
    """Deterministic offline sample of HyperEVM Morpho Blue & HyperLend v3.6 auctions."""
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    step_ms = 60_000
    specs = (
        ("hist-morpho-001", "morpho_blue", "480.00", "11.50", "1.40", "0.00", "0.79"),
        ("hist-hyperlend-002", "hyperlend_v3_6", "620.00", "18.00", "1.65", "0.00", "0.83"),
        ("hist-morpho-003", "morpho_blue", "1250.00", "24.00", "1.50", "0.00", "0.86"),
        ("hist-hyperlend-004", "hyperlend_v3_6", "340.00", "10.20", "1.55", "0.00", "0.77"),
        ("hist-morpho-005", "morpho_blue", "890.00", "19.50", "1.45", "0.00", "0.84"),
        ("hist-hyperlend-006", "hyperlend_v3_6", "14.00", "12.80", "1.50", "0.00", "0.88"),  # high-slippage skip
        ("hist-morpho-007", "morpho_blue", "2100.00", "35.00", "1.60", "0.00", "0.85"),
        ("hist-hyperlend-008", "hyperlend_v3_6", "760.00", "21.00", "1.60", "0.00", "0.81"),
    )
    out: list[AuctionOpportunity] = []
    start_ms = max(0, now - (len(specs) - 1) * step_ms)
    for idx, (aid, proto, bonus, slip, gas, rev, obs) in enumerate(specs):
        out.append(
            AuctionOpportunity(
                auction_id=aid,
                protocol=proto,
                gross_bonus_usd=_D(bonus),
                swap_slippage_usd=_D(slip),
                base_gas_usd=_D(gas),
                revert_gas_usd=_D(rev),
                timestamp_ms=start_ms + idx * step_ms,
                observed_rival_winning_share=_D(obs),
            )
        )
    return out


def _coerce_opportunity(raw: object) -> AuctionOpportunity:
    if isinstance(raw, AuctionOpportunity):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        return AuctionOpportunity(
            auction_id=raw["auction_id"],
            protocol=raw["protocol"],
            gross_bonus_usd=raw["gross_bonus_usd"],
            swap_slippage_usd=raw["swap_slippage_usd"],
            base_gas_usd=raw["base_gas_usd"],
            revert_gas_usd=raw.get("revert_gas_usd", _ZERO),
            timestamp_ms=raw.get("timestamp_ms", SAMPLE_NOW_MS),
            observed_rival_winning_share=raw.get("observed_rival_winning_share"),
        )
    raise ValueError(f"unsupported auction opportunity type: {type(raw).__name__}")


def causal_auction_digest_series(
    auctions: Sequence[AuctionOpportunity | Mapping[str, object]],
    *,
    prior_dist: RivalBidDistribution | None = None,
    config: AtomBidOptimizerConfig | None = None,
) -> list[int]:
    """Evaluate a historical auction sequence strictly causally and emit chained 256-bit digests.

    At step ``t``, the rival bid distribution is updated ONLY from ``auctions[0..t-1]``
    observations — never from ``t`` or any future index ``> t``. Malformed or invalid
    frames fail closed to a deterministic sentinel digest without corrupting prior state.
    """
    prior = prior_dist if prior_dist is not None else RivalBidDistribution.empirical_hyperevm_incumbent()
    cfg = config if config is not None else AtomBidOptimizerConfig()
    if not isinstance(prior, RivalBidDistribution):
        raise ValueError("prior_dist must be a RivalBidDistribution instance")
    if not isinstance(cfg, AtomBidOptimizerConfig):
        raise ValueError("config must be an AtomBidOptimizerConfig instance")

    invalid_sentinel = int(_sha256_canonical({"schema": SCHEMA, "status": "INVALID_CAUSAL_FRAME"}), 16)
    digests: list[int] = []
    chain = "0" * 64
    past_observed: list[Decimal] = []
    cum_expected_net = _ZERO
    cum_bids = 0

    for item in auctions:
        try:
            opp = _coerce_opportunity(item)
        except (ValueError, KeyError, TypeError):
            digests.append(invalid_sentinel)
            continue

        current_dist = (
            RivalBidDistribution.from_observed_bids(past_observed, prior=prior, prior_weight=4)
            if past_observed
            else prior
        )
        eq = solve_auction_equilibrium(opp, current_dist, cfg)
        with localcontext(_CTX):
            if eq.should_bid:
                cum_bids += 1
                cum_expected_net += eq.expected_net_profit_usd

        frame_payload = {
            "schema": SCHEMA,
            "previous_digest": chain,
            "auction_id": eq.auction_id,
            "protocol": eq.protocol,
            "action": eq.action,
            "skip_reason": eq.skip_reason,
            "optimal_bid_share": eq.optimal_bid_share,
            "optimal_win_probability": eq.optimal_win_probability,
            "expected_net_profit_usd": eq.expected_net_profit_usd,
            "prior_observed_count": len(past_observed),
            "cumulative_bids": cum_bids,
            "cumulative_expected_net_usd": cum_expected_net,
        }
        chain = _sha256_canonical(frame_payload)
        digests.append(int(chain, 16))

        # Causal update: only AFTER step t's decision is finalized and hashed!
        if opp.observed_rival_winning_share is not None:
            past_observed.append(opp.observed_rival_winning_share)

    return digests


def _perturb_record(value: object, rng: random.Random, *, negate: bool) -> object:
    if isinstance(value, AuctionOpportunity):
        if negate:
            # Negate numeric fields via Mapping so invalid/negative suffix tests fail-closed isolation.
            return {
                "auction_id": value.auction_id,
                "protocol": value.protocol,
                "gross_bonus_usd": -value.gross_bonus_usd,
                "swap_slippage_usd": -value.swap_slippage_usd,
                "base_gas_usd": -value.base_gas_usd,
                "revert_gas_usd": -value.revert_gas_usd,
                "timestamp_ms": value.timestamp_ms,
                "observed_rival_winning_share": (
                    -value.observed_rival_winning_share
                    if value.observed_rival_winning_share is not None
                    else None
                ),
            }
        mult = _D(rng.randint(2, 5))
        obs = value.observed_rival_winning_share
        new_obs = min(_D("0.94"), max(_D("0.56"), (obs + _D("0.03")) if obs is not None else _D("0.80")))
        return AuctionOpportunity(
            auction_id=value.auction_id,
            protocol=value.protocol,
            gross_bonus_usd=value.gross_bonus_usd * mult,
            swap_slippage_usd=value.swap_slippage_usd + _D(rng.randint(1, 5)),
            base_gas_usd=value.base_gas_usd + _D("0.25"),
            revert_gas_usd=value.revert_gas_usd,
            timestamp_ms=value.timestamp_ms,
            observed_rival_winning_share=new_obs,
        )
    if isinstance(value, Mapping):
        return {k: _perturb_record(v, rng, negate=negate) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(_perturb_record(x, rng, negate=negate) for x in value)
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        if negate:
            return value.copy_negate() if isinstance(value, Decimal) else -value
        return value * rng.randint(2, 7) + rng.randint(1, 13)
    return value


def _encode_signal_prefix(fn: Callable[[Sequence], Sequence], rows: list, prefix_len: int) -> list[bytes]:
    out = fn(deepcopy(rows))
    if len(out) != len(rows):
        raise ValueError("causal signal function must return one value per auction frame")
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
    auctions: Sequence[AuctionOpportunity | Mapping[str, object]] | None = None,
    *,
    cuts: Sequence[int] | None = None,
    seed: int = 0,
    prior_dist: RivalBidDistribution | None = None,
    config: AtomBidOptimizerConfig | None = None,
    fn: Callable[[Sequence], Sequence] | None = None,
) -> dict[str, Any]:
    """Prove ``prefix_sha256`` causal invariance over a historical auction series.

    Holds prefix ``[0, cut)`` fixed and applies 5 counterfactual suffix mutations
    (``truncate``, ``shuffle``, ``reverse``, ``negate``, ``perturb``) on ``[cut, n)``.
    Any mismatch immediately reports ``passed = False`` and the first ``offending_index``.
    """
    rows = list(sample_historical_auctions() if auctions is None else auctions)
    if len(rows) < 2:
        raise ValueError("prove_causality requires at least 2 historical auction rows")
    seed = _strict_int(seed, "seed", 0)
    boundaries = (
        list(range(1, len(rows)))
        if cuts is None
        else sorted({_strict_int(c, "cut", 1, len(rows) - 1) for c in cuts})
    )
    if not boundaries:
        raise ValueError("provide at least one cut strictly between 0 and len(auctions)")

    signal_fn: Callable[[Sequence], Sequence] = (
        fn if fn is not None else (lambda seq: causal_auction_digest_series(seq, prior_dist=prior_dist, config=config))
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
            "negate": [_perturb_record(r, rng, negate=True) for r in suffix],
            "perturb": [_perturb_record(r, rng, negate=False) for r in shuffled],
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


def optimize_atom_bidding(
    opportunities: Sequence[AuctionOpportunity | Mapping[str, object]] | None = None,
    *,
    rival_dist: RivalBidDistribution | None = None,
    config: AtomBidOptimizerConfig | None = None,
    bond_config: BondBudgetConfig | None = None,
    protocol_profiles: Sequence[ProtocolProfile] = DEFAULT_PROTOCOL_PROFILES,
    now_ms: int = SAMPLE_NOW_MS,
) -> dict[str, Any]:
    """Run the complete deterministic RedStone Atom OEV bid & bond optimizer."""
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    dist = rival_dist if rival_dist is not None else RivalBidDistribution.empirical_hyperevm_incumbent()
    cfg = config if config is not None else AtomBidOptimizerConfig()
    bcfg = bond_config if bond_config is not None else BondBudgetConfig()

    raw_opps = sample_historical_auctions(now) if opportunities is None else opportunities
    parsed_opps = tuple(_coerce_opportunity(o) for o in raw_opps)
    if not parsed_opps:
        raise ValueError("opportunities must be non-empty")

    equilibriums = tuple(solve_auction_equilibrium(opp, dist, cfg) for opp in parsed_opps)
    protocol_comparisons = compare_protocol_tiers(protocol_profiles, dist, cfg)

    # Derive normal-regime daily expected net USD from non-crash protocols + 1/3 of crash-window rate.
    with localcontext(_CTX):
        base_daily_net = _ZERO
        for comp, prof in zip(protocol_comparisons, protocol_profiles):
            weight = _D("1") / _D("3") if prof.is_crash_window_history else _ONE
            base_daily_net += comp.atom_expected_daily_net_usd * weight

    bond_rows = calibrate_bond_economics(base_daily_net, bcfg)
    budget_report = evaluate_hype_budget_mismatch(bcfg)
    causality = prove_causality(parsed_opps, prior_dist=dist, config=cfg) if len(parsed_opps) >= 2 else None

    with localcontext(_CTX):
        bid_count = sum(1 for eq in equilibriums if eq.should_bid)
        skip_count = len(equilibriums) - bid_count
        total_atom_ev = sum((eq.expected_net_profit_usd for eq in equilibriums if eq.should_bid), _ZERO)
        total_pga_ev = sum((eq.pga_30pct_expected_net_usd for eq in equilibriums), _ZERO)

    body = _json_value({
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "three_plane_isolated": THREE_PLANE_ISOLATED,
        "evaluated_at_ms": now,
        "rival_distribution": dist,
        "optimizer_config": cfg,
        "bond_budget_config": bcfg,
        "summary": {
            "auction_count": len(equilibriums),
            "bid_count": bid_count,
            "skip_count": skip_count,
            "total_atom_expected_net_usd": total_atom_ev,
            "total_pga_30pct_expected_net_usd": total_pga_ev,
            "normal_regime_daily_expected_net_usd": base_daily_net,
            "budget_mismatch_detected": budget_report.mismatch_detected,
            "budget_severity": budget_report.severity,
            "causality_passed": causality["passed"] if causality is not None else None,
        },
        "auction_equilibriums": equilibriums,
        "protocol_comparisons": protocol_comparisons,
        "bond_payback_matrix": bond_rows,
        "budget_mismatch": budget_report,
        "causality_proof": causality,
    })
    content_sha256 = _sha256_canonical(body)
    return {**body, "content_sha256": content_sha256}


def verify_optimization_snapshot(snapshot: Mapping[str, Any]) -> bool:
    """Verify tamper-evident ``content_sha256`` and paper-only invariants in constant time."""
    if not isinstance(snapshot, Mapping):
        return False
    if snapshot.get("schema") != SCHEMA:
        return False
    if snapshot.get("paper_shadow_only") is not True or snapshot.get("live_order_capable") is not False:
        return False
    if snapshot.get("execution_mode") != EXECUTION_MODE:
        return False
    given = snapshot.get("content_sha256")
    if not isinstance(given, str) or len(given) != 64:
        return False
    body = {k: v for k, v in snapshot.items() if k != "content_sha256"}
    try:
        expected = _sha256_canonical(body)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(expected, given)


def _write_snapshot_atomic(path: Path, snapshot: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = _canonical_bytes(snapshot) + b"\n"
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
        prog="python -m apex.redstone_atom_bid_optimizer",
        description="Offline RedStone Atom OEV optimal bid-share & HYPE bond economics optimizer.",
    )
    parser.add_argument(
        "--offline-sample",
        action="store_true",
        required=True,
        help="Run built-in deterministic HyperEVM OEV sample (zero network).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Destination JSON path written atomically.",
    )
    parser.add_argument(
        "--now-ms",
        type=int,
        default=SAMPLE_NOW_MS,
        help="Explicit UTC epoch millisecond clock (no wall-clock reads).",
    )
    parser.add_argument(
        "--hype-usd",
        type=str,
        default="25.00",
        help="HYPE spot price in USD for bond and budget calibration.",
    )
    parser.add_argument(
        "--max-daily-gas-hype",
        type=str,
        default="0.50",
        help="Configured max_daily_gas_hype cap.",
    )
    parser.add_argument(
        "--max-daily-priority-spend-usd",
        type=str,
        default="250.00",
        help="Configured max_daily_priority_spend_usd budget.",
    )
    args = parser.parse_args(argv)

    try:
        bcfg = BondBudgetConfig(
            hype_usd=_D(args.hype_usd),
            max_daily_gas_hype=_D(args.max_daily_gas_hype),
            max_daily_priority_spend_usd=_D(args.max_daily_priority_spend_usd),
        )
        snapshot = optimize_atom_bidding(
            sample_historical_auctions(args.now_ms),
            bond_config=bcfg,
            now_ms=args.now_ms,
        )
    except (ValueError, InvalidOperation) as exc:
        parser.error(str(exc))

    _write_snapshot_atomic(args.out, snapshot)
    print(
        _canonical_bytes({
            "out": str(args.out),
            "schema": snapshot["schema"],
            "content_sha256": snapshot["content_sha256"],
            "summary": snapshot["summary"],
        }).decode("ascii")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
