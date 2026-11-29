"""Wave 31-B (Pure Lane A): Citadel/Millennium "Center Book" Internal Crossing,
Alpha-Decay Half-Life Scheduler & Netting Fragility Shield.

Institutional multi-pod Platform OS layer sitting above APEX's 22 live paper
books, 10 desks, 83 strategies, and 11 bots — strictly offline / paper-shadow:

- ``PAPER_SHADOW_ONLY = True``
- ``LIVE_ORDER_CAPABLE = False`` / ``live_order_capable = False``
- ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``
- ZERO ``apex.live.*`` imports, zero network I/O, zero private keys, zero live orders.
- Exact ``decimal.Decimal`` arithmetic (80-digit private ``Context``) for all
  notional, quantity, price, spread, fee, market-impact, savings, attribution,
  eigenvalue, and minimal-L2 hedge overlay computations.

Core subsystems (schema ``apex.center_book_netter.v1``, Control Center ``v21.12.0``):

1. **Internal Crossing & Multi-Pod Netting Engine** (``CenterBookCrossEngine``):
   - Harvests live ``state/paper/*`` desires safely via
     ``harvest_live_paper_book_desires(state_dir)`` with deterministic offline
     fixtures when absent.
   - Nets opposing pod order flows per ``(venue, asset)`` at a verifiable mid
     reference price using exact integer-unit Hamilton / Largest-Remainder
     allocation (with Tier-0 fill priority for risk-reducing orders) so every
     pod satisfies ``internal_qty + external_qty == desired_qty`` with **zero**
     rounding drift.
   - Emits a fair pairwise Internal Crossing Attribution Ledger (``pod_a`` buys
     from ``pod_b`` at mid with zero internal fee) and computes exact convex
     internal crossing savings (fee + half-spread + square-root market impact).

2. **Alpha-Decay Half-Life Optimal Urgency Scheduler** (``AlphaDecayUrgencyScheduler``):
   - Applies Gârleanu-Pedersen / Almgren-Chriss closed-form optimal execution
     urgency from each sleeve's empirical alpha half-life vs marginal spread,
     fee differential, and market impact, routing residual tickets into:
     ``IMMEDIATE_IOC``, ``PASSIVE_ALO_POST_ONLY``, ``ADAPTIVE_TWAP``, or
     ``DEFER_TO_CROSS_WINDOW``.
   - Hard invariant: risk reductions (``reduce_only=True``, ``HALT``,
     ``FLATTEN``, ``STOP_EXIT``, ``RISK_REDUCTION``) ALWAYS bypass deferral and
     receive ``priority_rank = 0`` immediate execution.

3. **Netting Fragility & Factor Crowding Shield** (``NettingFragilityMonitor``):
   - Computes firm-wide Gross-to-Net Netting Ratio, pure-Python exact-Decimal
     Jacobi eigendecomposition Shannon-entropy Effective Rank (Roy & Vetterli,
     2007), top-1 principal factor variance share, and Crowding Collapse Alert
     (``GREEN``, ``ELEVATED_CROWDING``, ``NETTING_FRAGILITY_ALERT``).
   - Solves the exact minimal-L2 Moore-Penrose pseudoinverse Center Book
     Orthogonal Hedge Overlay (``pure risk reduction``, ``zero alpha distortion``)
     to neutralize unintended net factor drift.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import re
import tempfile
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import (
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    ROUND_DOWN,
    ROUND_HALF_EVEN,
    localcontext,
)
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Module-level lane, safety & schema flags
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
THREE_PLANE_ISOLATED: bool = True
SCHEMA: str = "apex.center_book_netter.v1"
CONTROL_CENTER_TARGET: str = "v21.12.0"

DEFAULT_FIXTURE_AS_OF_MS: int = 1_795_996_800_000  # 2026-11-30T00:00:00Z
MAX_EPOCH_MS: int = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z

# Urgency execution routes
ROUTE_IMMEDIATE_IOC: str = "IMMEDIATE_IOC"
ROUTE_PASSIVE_ALO: str = "PASSIVE_ALO_POST_ONLY"
ROUTE_ADAPTIVE_TWAP: str = "ADAPTIVE_TWAP"
ROUTE_DEFER_CROSS: str = "DEFER_TO_CROSS_WINDOW"
VALID_URGENCY_ROUTES: tuple[str, ...] = (
    ROUTE_IMMEDIATE_IOC,
    ROUTE_PASSIVE_ALO,
    ROUTE_ADAPTIVE_TWAP,
    ROUTE_DEFER_CROSS,
)

# Crowding & fragility alert states
ALERT_GREEN: str = "GREEN"
ALERT_ELEVATED_CROWDING: str = "ELEVATED_CROWDING"
ALERT_NETTING_FRAGILITY: str = "NETTING_FRAGILITY_ALERT"
VALID_ALERT_LEVELS: tuple[str, ...] = (
    ALERT_GREEN,
    ALERT_ELEVATED_CROWDING,
    ALERT_NETTING_FRAGILITY,
)

RISK_REDUCTION_OVERRIDES: frozenset[str] = frozenset({
    "HALT",
    "FLATTEN",
    "STOP_EXIT",
    "RISK_REDUCTION",
})

# Exact Decimal working context (private via localcontext, never mutates global)
_CALC_CTX = Context(
    prec=80,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_HALF = _D("0.5")
_HUNDRED = _D("100")
_BPS_SCALE = _D("10000")
_SECONDS_PER_DAY = _D("86400")
_LN2 = _D("0.69314718055994530941723212145817656807550013436025525412068")
_Q2 = _D("0.01")
_Q4 = _D("0.0001")
_Q6 = _D("0.000001")
_Q8 = _D("0.00000001")
_MAX_ADJUSTED_POS = 24
_MIN_FRAC_EXP = -36

# Identifier & viewer-safety regexes
_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,95}$")
_HASH64_RE = re.compile(r"^[0-9a-f]{64}$")
_ETH_ADDR_RE = re.compile(
    r"(?<![0-9A-Za-z])0[xX]([0-9a-fA-F]{4})[0-9a-fA-F]{32}([0-9a-fA-F]{4})(?![0-9A-Za-z])"
)
_SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b0x[0-9a-fA-F]{64}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}", re.IGNORECASE),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)
_FORBIDDEN_KEY_SUBSTRINGS: tuple[str, ...] = (
    "private_key",
    "privatekey",
    "privkey",
    "secret",
    "mnemonic",
    "seed_phrase",
    "seedphrase",
    "api_key",
    "apikey",
    "password",
    "passphrase",
    "credential",
    "authorization",
    "bearer",
    "access_token",
    "refresh_token",
    "auth_token",
    "wallet_key",
    "hl_mainnet_agent_key",
    "hl_testnet_key",
    "apex_token",
    "customer_id",
    "customer_order",
    "ssn",
    "passport",
    "kyc",
    "cookie",
    "session_id",
    "mainnet_armed",
)
_FORBIDDEN_EXACT_KEYS: frozenset[str] = frozenset({
    "token",
    "seed",
    "private",
    "email",
    "phone",
    "pii",
    "signature",
    "cloid",
})

# Calibrated empirical alpha half-lives (seconds) across APEX desks & sleeves
DEFAULT_ALPHA_HALF_LIFE_SECONDS: dict[str, Decimal] = {
    # Ultra-fast microstructure / cascade / snipers (seconds)
    "H14": _D("5"),
    "H14_mm_micro": _D("5"),
    "M1": _D("8"),
    "M1_meme_sniper": _D("8"),
    "O3": _D("12"),
    "O3_oracle_lag": _D("12"),
    "O2": _D("15"),
    "O2_liq_cascade": _D("15"),
    "SOLANA_DEX_ATOMIC_ARB": _D("6"),
    "HL_ORACLE_MARK_MEANREV": _D("30"),
    # Intraday / tactical session & squeeze (minutes - hours)
    "S3": _D("1800"),
    "S3_session_drift": _D("1800"),
    "C243": _D("3600"),
    "C243_funding_squeeze": _D("3600"),
    "asia_breakout": _D("7200"),
    "fast_hull": _D("10800"),
    "S1": _D("14400"),
    "S1_overnight_session": _D("14400"),
    "whale_exit": _D("5400"),
    "xyz_orb": _D("3600"),
    # Funding / carry / regime sleeves (hours)
    "carry_sameday": _D("28800"),
    "CC_HL": _D("28800"),
    "CC_BX": _D("28800"),
    "HL_EXTREME_FUNDING_CARRY": _D("28800"),
    "CROSS_VENUE_FUNDING_ARB": _D("21600"),
    "HL_SPOT_PERP_BASIS": _D("28800"),
    "funding_carry": _D("43200"),
    "frama_regime": _D("43200"),
    "vol_vrp": _D("86400"),
    # Swing / structural trend & macro (days - weeks)
    "trend_vt": _D("259200"),       # 3 days
    "G1": _D("604800"),             # 7 days
    "G1_thermal": _D("604800"),
    "roc_reset": _D("864000"),      # 10 days
    "R2": _D("1209600"),            # 14 days
    "R2_rate_arb": _D("1209600"),
    "MACRO_GOLD_SUPERATR": _D("345600"),  # 4 days
}
_DEFAULT_FALLBACK_HALF_LIFE_S = _D("7200")  # 2 hours conservative default

# Calibrated market parameters for APEX traded instruments (GROUND_TRUTH.md §1.1)
DEFAULT_ASSET_MARKET_PARAMS: dict[str, dict[str, Decimal]] = {
    "BTC": {
        "spread_bps": _D("2.0"),
        "adv_usd": _D("1500000000"),
        "sigma_daily": _D("0.028"),
    },
    "ETH": {
        "spread_bps": _D("2.5"),
        "adv_usd": _D("900000000"),
        "sigma_daily": _D("0.036"),
    },
    "SOL": {
        "spread_bps": _D("3.5"),
        "adv_usd": _D("450000000"),
        "sigma_daily": _D("0.048"),
    },
    "HYPE": {
        "spread_bps": _D("5.0"),
        "adv_usd": _D("180000000"),
        "sigma_daily": _D("0.062"),
    },
    "PAXG": {
        "spread_bps": _D("4.0"),
        "adv_usd": _D("90000000"),
        "sigma_daily": _D("0.012"),
    },
    "xyz:NVDA": {
        "spread_bps": _D("3.0"),
        "adv_usd": _D("120000000"),
        "sigma_daily": _D("0.032"),
    },
    "xyz:SPX": {
        "spread_bps": _D("2.0"),
        "adv_usd": _D("200000000"),
        "sigma_daily": _D("0.011"),
    },
}

# Default multi-factor loadings (asset -> factor -> beta) for orthogonal overlay
DEFAULT_FACTOR_LOADINGS: dict[str, dict[str, Decimal]] = {
    "BTC": {
        "CRYPTO_BETA": _D("1.00"),
        "ALT_GROWTH": _D("0.00"),
        "EQUITY_MACRO": _D("0.20"),
    },
    "ETH": {
        "CRYPTO_BETA": _D("1.15"),
        "ALT_GROWTH": _D("0.45"),
        "EQUITY_MACRO": _D("0.25"),
    },
    "SOL": {
        "CRYPTO_BETA": _D("1.30"),
        "ALT_GROWTH": _D("1.00"),
        "EQUITY_MACRO": _D("0.30"),
    },
    "HYPE": {
        "CRYPTO_BETA": _D("1.10"),
        "ALT_GROWTH": _D("1.25"),
        "EQUITY_MACRO": _D("0.15"),
    },
    "PAXG": {
        "CRYPTO_BETA": _D("0.05"),
        "ALT_GROWTH": _D("-0.10"),
        "EQUITY_MACRO": _D("0.10"),
    },
    "xyz:NVDA": {
        "CRYPTO_BETA": _D("0.25"),
        "ALT_GROWTH": _D("0.10"),
        "EQUITY_MACRO": _D("1.45"),
    },
    "xyz:SPX": {
        "CRYPTO_BETA": _D("0.15"),
        "ALT_GROWTH": _D("0.00"),
        "EQUITY_MACRO": _D("1.00"),
    },
}


# ---------------------------------------------------------------------------
# Strict validation, Decimal math & viewer-safe redaction helpers
# ---------------------------------------------------------------------------


def _dec(
    value: Any,
    name: str,
    *,
    allow_negative: bool = True,
    allow_zero: bool = True,
    enforce_frac_exp: bool = False,
) -> Decimal:
    """Strictly parse a finite Decimal; fail closed on bool, None, NaN, Inf, garbage."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value (got {type(value).__name__})")
    if isinstance(value, Decimal):
        num = value
    elif isinstance(value, int):
        num = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite (got {value!r})")
        num = Decimal(str(value))
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError(f"{name} must be a non-empty numeric string")
        try:
            num = Decimal(raw)
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid decimal: {value!r}") from exc
    else:
        raise ValueError(f"{name} has unsupported numeric type {type(value).__name__}")

    if not num.is_finite():
        raise ValueError(f"{name} must be finite (NaN/Inf rejected)")
    if num != _ZERO:
        norm_num = num.normalize()
        if norm_num.adjusted() > _MAX_ADJUSTED_POS:
            raise ValueError(f"{name} magnitude out of safe fixed-point range")
        if enforce_frac_exp:
            exp = norm_num.as_tuple().exponent
            if isinstance(exp, int) and exp < _MIN_FRAC_EXP:
                raise ValueError(f"{name} fractional precision exceeds 36 decimal places")
    if not allow_negative and num < _ZERO:
        raise ValueError(f"{name} must be non-negative (got {num})")
    if not allow_zero and num == _ZERO:
        raise ValueError(f"{name} must be non-zero")
    return _ZERO if num == _ZERO else num


def _pos_dec(value: Any, name: str) -> Decimal:
    return _dec(value, name, allow_negative=False, allow_zero=False)


def _nonneg_dec(value: Any, name: str) -> Decimal:
    return _dec(value, name, allow_negative=False, allow_zero=True)


def _int_strict(
    value: Any,
    name: str,
    *,
    minimum: int = 0,
    maximum: int | None = None,
) -> int:
    if type(value) is not int:
        raise ValueError(f"{name} must be an int (got {type(value).__name__})")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum} (got {value})")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum} (got {value})")
    return value


def _check_forbidden_key(key: Any) -> None:
    if not isinstance(key, str):
        raise ValueError("Mapping keys must be strings")
    low = key.strip().lower()
    compact = re.sub(r"[^a-z0-9_]", "", low)
    if compact in _FORBIDDEN_EXACT_KEYS:
        raise ValueError(f"Forbidden secret/PII key rejected: {key!r}")
    for sub in _FORBIDDEN_KEY_SUBSTRINGS:
        if sub in compact:
            raise ValueError(f"Forbidden secret/PII key rejected: {key!r}")


def _contains_secret_literal(text: str) -> bool:
    for pat in _SECRET_VALUE_PATTERNS:
        if pat.search(text):
            return True
    return False


def _mask_eth_addresses(text: str) -> str:
    return _ETH_ADDR_RE.sub(lambda m: f"0x{m.group(1)}...{m.group(2)}", text)


def _sanitize_ident(value: Any, name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    raw = value.strip()
    if not raw:
        if allow_empty:
            return ""
        raise ValueError(f"{name} must be a non-empty string")
    if _contains_secret_literal(raw):
        raise ValueError(f"{name} contains forbidden secret material")
    masked = _mask_eth_addresses(raw)
    if len(masked) > 96 or not masked.isprintable():
        raise ValueError(f"{name} exceeds length or contains non-printable characters")
    if not _IDENT_RE.fullmatch(masked):
        raise ValueError(f"{name} has invalid identifier syntax: {masked!r}")
    return masked


def _normalize_asset(asset: Any) -> str:
    s = _sanitize_ident(asset, "asset")
    if ":" in s:
        prefix, rest = s.split(":", 1)
        return f"{prefix.lower()}:{rest.upper()}"
    return s.upper()


def _normalize_venue(venue: Any) -> str:
    return _sanitize_ident(venue, "venue").lower()


def _fmt_dec(val: Decimal, quant: Decimal | None = None) -> str:
    if not val.is_finite():
        raise ValueError("Cannot format non-finite Decimal")
    if quant is not None:
        v = val.quantize(quant, rounding=ROUND_HALF_EVEN)
        return format(_ZERO if v == _ZERO else v, "f")
    v = _ZERO if val == _ZERO else val.normalize()
    text = format(v, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha256_payload(payload: Mapping[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "snapshot_sha256"}
    return hashlib.sha256(_canonical_json(body).encode("utf-8")).hexdigest()


def _sanitize_viewer_obj(obj: Any, *, key_path: str = "root") -> Any:
    """Recursively verify zero secrets, zero unmasked 0x addresses, zero NaN/Inf."""
    if obj is None or isinstance(obj, bool) or isinstance(obj, int):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"Non-finite Decimal at {key_path}")
        return _fmt_dec(obj)
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float at {key_path}")
        return obj
    if isinstance(obj, str):
        if _contains_secret_literal(obj):
            raise ValueError(f"Secret literal detected in viewer payload at {key_path}")
        return _mask_eth_addresses(obj)
    if isinstance(obj, Mapping):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            _check_forbidden_key(k)
            out[str(k)] = _sanitize_viewer_obj(v, key_path=f"{key_path}.{k}")
        return out
    if isinstance(obj, (list, tuple)):
        return [_sanitize_viewer_obj(v, key_path=f"{key_path}[{i}]") for i, v in enumerate(obj)]
    raise ValueError(f"Unsupported type {type(obj).__name__} in viewer payload at {key_path}")


def verify_center_book_snapshot(snapshot: Mapping[str, Any]) -> bool:
    """Verify tamper-evident canonical SHA-256 digest using constant-time compare_digest."""
    if not isinstance(snapshot, Mapping):
        return False
    digest = snapshot.get("snapshot_sha256")
    if not isinstance(digest, str) or not _HASH64_RE.fullmatch(digest):
        return False
    try:
        expected = _sha256_payload(snapshot)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(digest, expected)


# ---------------------------------------------------------------------------
# Pure-Python Exact-Decimal Linear Algebra (Jacobi Eigen + Moore-Penrose)
# ---------------------------------------------------------------------------


def _jacobi_eigen(
    matrix: Sequence[Sequence[Decimal]],
    *,
    max_sweeps: int = 80,
    tol: Decimal = _D("1e-22"),
) -> tuple[list[Decimal], list[list[Decimal]]]:
    """Symmetric eigendecomposition A = V diag(lambda) V^T in exact 60-digit Decimal.

    Returns ``(eigenvalues_descending, eigenvectors_columns)`` where
    ``eigenvectors_columns[row][col]`` is the ``row``-th entry of the ``col``-th
    unit eigenvector corresponding to ``eigenvalues_descending[col]``.
    """
    n = len(matrix)
    if n == 0:
        return [], []
    for row in matrix:
        if len(row) != n:
            raise ValueError("Jacobi eigensolver requires a square matrix")

    with localcontext(_CALC_CTX):
        a = [[_dec(matrix[i][j], f"A[{i}][{j}]") for j in range(n)] for i in range(n)]
        # Verify symmetry within tight tolerance and symmetrize exact average
        for i in range(n):
            for j in range(i + 1, n):
                diff = abs(a[i][j] - a[j][i])
                scale = max(_ONE, abs(a[i][j]), abs(a[j][i]))
                if diff > _D("1e-12") * scale:
                    raise ValueError(f"Matrix is not symmetric at ({i}, {j})")
                avg = (a[i][j] + a[j][i]) * _HALF
                a[i][j] = avg
                a[j][i] = avg

        v = [[_ONE if i == j else _ZERO for j in range(n)] for i in range(n)]

        if n == 1:
            return [a[0][0]], v

        max_iters = max(1, max_sweeps * n * (n - 1) // 2)
        for _ in range(max_iters):
            p, q = 0, 1
            max_off = abs(a[0][1])
            for i in range(n):
                for j in range(i + 1, n):
                    val = abs(a[i][j])
                    if val > max_off:
                        max_off = val
                        p, q = i, j
            if max_off <= tol:
                break

            apq = a[p][q]
            app = a[p][p]
            aqq = a[q][q]
            if apq == _ZERO:
                break

            tau = (aqq - app) / (_TWO * apq)
            if tau >= _ZERO:
                t = _ONE / (tau + (_ONE + tau * tau).sqrt())
            else:
                t = -_ONE / (-tau + (_ONE + tau * tau).sqrt())
            c = _ONE / (_ONE + t * t).sqrt()
            s = t * c

            a[p][p] = app - t * apq
            a[q][q] = aqq + t * apq
            a[p][q] = _ZERO
            a[q][p] = _ZERO

            for r in range(n):
                if r != p and r != q:
                    arp = a[r][p]
                    arq = a[r][q]
                    nrp = c * arp - s * arq
                    nrq = s * arp + c * arq
                    a[r][p] = nrp
                    a[p][r] = nrp
                    a[r][q] = nrq
                    a[q][r] = nrq

            for r in range(n):
                vrp = v[r][p]
                vrq = v[r][q]
                v[r][p] = c * vrp - s * vrq
                v[r][q] = s * vrp + c * vrq

        # Sort descending by eigenvalue (deterministic tie-break by original index)
        order = sorted(range(n), key=lambda idx: (-a[idx][idx], idx))
        eigvals = [a[idx][idx] for idx in order]
        eigvecs = [[v[row][idx] for idx in order] for row in range(n)]
        return eigvals, eigvecs


def _effective_rank_from_psd(
    matrix: Sequence[Sequence[Decimal]],
    max_possible_rank: int,
) -> dict[str, Any]:
    """Compute Roy & Vetterli (2007) Shannon-entropy Effective Rank from a PSD matrix."""
    n = len(matrix)
    if n == 0 or max_possible_rank <= 0:
        return {
            "effective_rank": _ZERO,
            "max_possible_rank": 0,
            "normalized_effective_rank": _ZERO,
            "shannon_entropy": _ZERO,
            "top_factor_variance_share": _ZERO,
            "eigenvalues": [],
        }

    with localcontext(_CALC_CTX):
        raw_eigs, _ = _jacobi_eigen(matrix)
        cleaned: list[Decimal] = []
        for lam in raw_eigs:
            if lam < _D("-1e-6"):
                raise ValueError(f"PSD violation: negative eigenvalue {lam}")
            cleaned.append(_ZERO if lam <= _D("1e-12") else lam)

        total = sum(cleaned, _ZERO)
        if total <= _ZERO:
            return {
                "effective_rank": _ZERO,
                "max_possible_rank": max_possible_rank,
                "normalized_effective_rank": _ZERO,
                "shannon_entropy": _ZERO,
                "top_factor_variance_share": _ZERO,
                "eigenvalues": cleaned,
            }

        entropy = _ZERO
        for lam in cleaned:
            if lam > _ZERO:
                p = lam / total
                entropy -= p * p.ln()

        if entropy < _ZERO and abs(entropy) <= _D("1e-18"):
            entropy = _ZERO
        eff_rank = entropy.exp()
        cap_rank = Decimal(max_possible_rank)
        if eff_rank > cap_rank:
            eff_rank = cap_rank
        norm_rank = eff_rank / cap_rank if cap_rank > _ZERO else _ZERO
        top_share = cleaned[0] / total
        return {
            "effective_rank": eff_rank,
            "max_possible_rank": max_possible_rank,
            "normalized_effective_rank": norm_rank,
            "shannon_entropy": entropy,
            "top_factor_variance_share": top_share,
            "eigenvalues": cleaned,
        }


def _solve_min_l2_moore_penrose(
    b_h: Sequence[Sequence[Decimal]],
    target_d: Sequence[Decimal],
    *,
    rel_tol: Decimal = _D("1e-12"),
) -> list[Decimal]:
    """Exact minimal-L2 solution to B_H h = -target_d via Jacobi Moore-Penrose pseudoinverse.

    For F x M factor-loading matrix B_H, forms symmetric PSD M_gram = B_H B_H^T,
    eigendecomposes M_gram = V diag(mu) V^T, and returns:
        h* = -B_H^T V diag(mu^+) V^T target_d
    which is the unique minimum-L2-norm least-squares solution even when B_H is
    rank-deficient or rectangular, and is strictly orthogonal to ker(B_H).
    """
    f_dim = len(b_h)
    if f_dim == 0:
        return []
    m_dim = len(b_h[0])
    if m_dim == 0:
        return []
    if len(target_d) != f_dim:
        raise ValueError("target_d length must match factor rows in B_H")

    with localcontext(_CALC_CTX):
        gram = [
            [
                sum((b_h[i][k] * b_h[j][k] for k in range(m_dim)), _ZERO)
                for j in range(f_dim)
            ]
            for i in range(f_dim)
        ]
        eigvals, eigvecs = _jacobi_eigen(gram)
        max_eig = max(eigvals) if eigvals else _ZERO
        if max_eig <= _ZERO:
            return [_ZERO for _ in range(m_dim)]

        cutoff = max_eig * rel_tol
        # y = V diag(mu^+) V^T target_d
        vt_d = [
            sum((eigvecs[row][col] * target_d[row] for row in range(f_dim)), _ZERO)
            for col in range(f_dim)
        ]
        scaled = [
            (vt_d[col] / eigvals[col]) if eigvals[col] > cutoff else _ZERO
            for col in range(f_dim)
        ]
        y = [
            sum((eigvecs[row][col] * scaled[col] for col in range(f_dim)), _ZERO)
            for row in range(f_dim)
        ]
        # h* = -B_H^T y
        h_star = [
            -sum((b_h[f_idx][m_idx] * y[f_idx] for f_idx in range(f_dim)), _ZERO)
            for m_idx in range(m_dim)
        ]
        return h_star


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VenueCostModel:
    """Realistic no-mid-fill venue friction parameters (GROUND_TRUTH.md §1.1)."""

    taker_fee_bps: Decimal = _D("4.5")
    maker_fee_bps: Decimal = _D("1.5")
    default_half_spread_bps: Decimal = _D("2.0")
    impact_coeff_y: Decimal = _D("0.50")
    default_adv_usd: Decimal = _D("250000000")
    default_sigma_daily: Decimal = _D("0.035")
    internal_cross_fee_bps: Decimal = _D("0")
    qty_quant: Decimal = _Q8
    usd_quant: Decimal = _Q2

    def __post_init__(self) -> None:
        object.__setattr__(self, "taker_fee_bps", _nonneg_dec(self.taker_fee_bps, "taker_fee_bps"))
        object.__setattr__(self, "maker_fee_bps", _nonneg_dec(self.maker_fee_bps, "maker_fee_bps"))
        object.__setattr__(
            self, "default_half_spread_bps", _nonneg_dec(self.default_half_spread_bps, "default_half_spread_bps")
        )
        object.__setattr__(self, "impact_coeff_y", _nonneg_dec(self.impact_coeff_y, "impact_coeff_y"))
        object.__setattr__(self, "default_adv_usd", _pos_dec(self.default_adv_usd, "default_adv_usd"))
        object.__setattr__(self, "default_sigma_daily", _pos_dec(self.default_sigma_daily, "default_sigma_daily"))
        object.__setattr__(
            self, "internal_cross_fee_bps", _nonneg_dec(self.internal_cross_fee_bps, "internal_cross_fee_bps")
        )
        object.__setattr__(self, "qty_quant", _pos_dec(self.qty_quant, "qty_quant"))
        object.__setattr__(self, "usd_quant", _pos_dec(self.usd_quant, "usd_quant"))

    def impact_bps(
        self,
        notional_usd: Decimal,
        *,
        adv_usd: Decimal | None = None,
        sigma_daily: Decimal | None = None,
    ) -> Decimal:
        """Square-root temporary market impact in bps: 10000 * Y * sigma * sqrt(N / ADV)."""
        n = _nonneg_dec(notional_usd, "notional_usd")
        if n == _ZERO or self.impact_coeff_y == _ZERO:
            return _ZERO
        adv = _pos_dec(adv_usd, "adv_usd") if adv_usd is not None else self.default_adv_usd
        sig = _pos_dec(sigma_daily, "sigma_daily") if sigma_daily is not None else self.default_sigma_daily
        with localcontext(_CALC_CTX):
            return _BPS_SCALE * self.impact_coeff_y * sig * (n / adv).sqrt()

    def impact_usd(
        self,
        notional_usd: Decimal,
        *,
        adv_usd: Decimal | None = None,
        sigma_daily: Decimal | None = None,
    ) -> Decimal:
        """Total temporary market impact dollars: N * impact_bps(N) / 10000 (convex N^(3/2))."""
        n = _nonneg_dec(notional_usd, "notional_usd")
        if n == _ZERO:
            return _ZERO
        with localcontext(_CALC_CTX):
            return n * self.impact_bps(n, adv_usd=adv_usd, sigma_daily=sigma_daily) / _BPS_SCALE


@dataclass(frozen=True)
class PodOrderDesire:
    """Desired signed target quantity delta from a single pod/sleeve."""

    pod_id: str
    desk: str
    asset: str
    delta_qty: Decimal
    mid_price: Decimal
    venue: str = "hyperliquid"
    half_life_s: Decimal | None = None
    signal_family: str | None = None
    expected_alpha_bps: Decimal = _D("15")
    reduce_only: bool = False
    urgency_override: str | None = None
    current_qty: Decimal = _ZERO
    venue_spread_bps: Decimal | None = None
    adv_usd: Decimal | None = None
    sigma_daily: Decimal | None = None
    ts_ms: int | None = None
    client_tag: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "pod_id", _sanitize_ident(self.pod_id, "pod_id"))
        object.__setattr__(self, "desk", _sanitize_ident(self.desk, "desk"))
        object.__setattr__(self, "asset", _normalize_asset(self.asset))
        object.__setattr__(self, "delta_qty", _dec(self.delta_qty, "delta_qty", enforce_frac_exp=True))
        object.__setattr__(self, "mid_price", _pos_dec(self.mid_price, "mid_price"))
        object.__setattr__(self, "venue", _normalize_venue(self.venue))
        if self.half_life_s is not None:
            object.__setattr__(self, "half_life_s", _pos_dec(self.half_life_s, "half_life_s"))
        if self.signal_family is not None:
            object.__setattr__(self, "signal_family", _sanitize_ident(self.signal_family, "signal_family"))
        object.__setattr__(
            self, "expected_alpha_bps", _nonneg_dec(self.expected_alpha_bps, "expected_alpha_bps")
        )
        if not isinstance(self.reduce_only, bool):
            raise ValueError("reduce_only must be a bool")
        if self.urgency_override is not None:
            ov = _sanitize_ident(self.urgency_override, "urgency_override").upper()
            if ov not in RISK_REDUCTION_OVERRIDES:
                raise ValueError(
                    f"Unsupported urgency_override {ov!r}; allowed: {sorted(RISK_REDUCTION_OVERRIDES)}"
                )
            object.__setattr__(self, "urgency_override", ov)
        object.__setattr__(self, "current_qty", _dec(self.current_qty, "current_qty"))
        if self.venue_spread_bps is not None:
            object.__setattr__(
                self, "venue_spread_bps", _nonneg_dec(self.venue_spread_bps, "venue_spread_bps")
            )
        if self.adv_usd is not None:
            object.__setattr__(self, "adv_usd", _pos_dec(self.adv_usd, "adv_usd"))
        if self.sigma_daily is not None:
            object.__setattr__(self, "sigma_daily", _pos_dec(self.sigma_daily, "sigma_daily"))
        if self.ts_ms is not None:
            object.__setattr__(self, "ts_ms", _int_strict(self.ts_ms, "ts_ms", minimum=0, maximum=MAX_EPOCH_MS))
        object.__setattr__(self, "client_tag", _sanitize_ident(self.client_tag, "client_tag", allow_empty=True))

    @property
    def is_risk_reduction(self) -> bool:
        if self.reduce_only or (self.urgency_override in RISK_REDUCTION_OVERRIDES):
            return True
        if self.current_qty != _ZERO and self.delta_qty != _ZERO:
            after = self.current_qty + self.delta_qty
            same_or_zero_sign = (after == _ZERO) or ((after > _ZERO) == (self.current_qty > _ZERO))
            if same_or_zero_sign and abs(after) < abs(self.current_qty):
                return True
        return False

    @property
    def is_emergency_override(self) -> bool:
        return self.urgency_override in {"HALT", "FLATTEN", "STOP_EXIT"}

    @property
    def notional_usd(self) -> Decimal:
        with localcontext(_CALC_CTX):
            return abs(self.delta_qty) * self.mid_price


@dataclass(frozen=True)
class InternalCrossMatch:
    """Fair pairwise mid-reference internal crossing attribution ledger record."""

    match_id: str
    venue: str
    asset: str
    buyer_pod: str
    seller_pod: str
    buyer_desk: str
    seller_desk: str
    qty: Decimal
    reference_mid_price: Decimal
    notional_usd: Decimal
    buyer_fee_usd: Decimal
    seller_fee_usd: Decimal
    saved_cost_usd: Decimal
    saved_bps: Decimal

    def to_dict(self) -> dict[str, Any]:
        return {
            "match_id": self.match_id,
            "venue": self.venue,
            "asset": self.asset,
            "buyer_pod": self.buyer_pod,
            "seller_pod": self.seller_pod,
            "buyer_desk": self.buyer_desk,
            "seller_desk": self.seller_desk,
            "qty": _fmt_dec(self.qty),
            "reference_mid_price": _fmt_dec(self.reference_mid_price),
            "notional_usd": _fmt_dec(self.notional_usd, _Q2),
            "buyer_fee_usd": _fmt_dec(self.buyer_fee_usd, _Q4),
            "seller_fee_usd": _fmt_dec(self.seller_fee_usd, _Q4),
            "saved_cost_usd": _fmt_dec(self.saved_cost_usd, _Q4),
            "saved_bps": _fmt_dec(self.saved_bps, _Q2),
        }


@dataclass(frozen=True)
class PodFillAttribution:
    """Exact per-pod decomposition into internal cross fill + external residual."""

    pod_id: str
    desk: str
    venue: str
    asset: str
    desired_qty: Decimal
    internal_filled_qty: Decimal
    external_residual_qty: Decimal
    conservation_residual_qty: Decimal
    reference_mid_price: Decimal
    desired_notional_usd: Decimal
    internal_notional_usd: Decimal
    external_notional_usd: Decimal
    internal_cross_share: Decimal
    risk_reduction: bool
    urgency_override: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pod_id": self.pod_id,
            "desk": self.desk,
            "venue": self.venue,
            "asset": self.asset,
            "desired_qty": _fmt_dec(self.desired_qty),
            "internal_filled_qty": _fmt_dec(self.internal_filled_qty),
            "external_residual_qty": _fmt_dec(self.external_residual_qty),
            "conservation_residual_qty": _fmt_dec(self.conservation_residual_qty),
            "reference_mid_price": _fmt_dec(self.reference_mid_price),
            "desired_notional_usd": _fmt_dec(self.desired_notional_usd, _Q2),
            "internal_notional_usd": _fmt_dec(self.internal_notional_usd, _Q2),
            "external_notional_usd": _fmt_dec(self.external_notional_usd, _Q2),
            "internal_cross_share": _fmt_dec(self.internal_cross_share, _Q6),
            "risk_reduction": self.risk_reduction,
            "urgency_override": self.urgency_override,
        }


@dataclass(frozen=True)
class ExternalResidualOrder:
    """Exact residual external venue ticket after internal Center Book netting."""

    order_id: str
    venue: str
    asset: str
    side: str
    signed_qty: Decimal
    abs_qty: Decimal
    reference_mid_price: Decimal
    notional_usd: Decimal
    contributing_pods: tuple[str, ...]
    contributing_desks: tuple[str, ...]
    dominant_pod: str
    dominant_signal_family: str | None
    effective_half_life_s: Decimal | None
    expected_alpha_bps: Decimal
    reduce_only: bool
    urgency_override: str | None
    venue_spread_bps: Decimal | None
    adv_usd: Decimal | None
    sigma_daily: Decimal | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "venue": self.venue,
            "asset": self.asset,
            "side": self.side,
            "signed_qty": _fmt_dec(self.signed_qty),
            "abs_qty": _fmt_dec(self.abs_qty),
            "reference_mid_price": _fmt_dec(self.reference_mid_price),
            "notional_usd": _fmt_dec(self.notional_usd, _Q2),
            "contributing_pods": list(self.contributing_pods),
            "contributing_desks": list(self.contributing_desks),
            "dominant_pod": self.dominant_pod,
            "dominant_signal_family": self.dominant_signal_family,
            "effective_half_life_s": (
                _fmt_dec(self.effective_half_life_s, _Q2) if self.effective_half_life_s is not None else None
            ),
            "expected_alpha_bps": _fmt_dec(self.expected_alpha_bps, _Q2),
            "reduce_only": self.reduce_only,
            "urgency_override": self.urgency_override,
        }


@dataclass(frozen=True)
class AssetNettingSummary:
    """Exact per-(venue, asset) crossing, residual, savings & conservation breakdown."""

    venue: str
    asset: str
    reference_mid_price: Decimal
    buy_desired_qty: Decimal
    sell_desired_qty: Decimal
    gross_desired_qty: Decimal
    internally_matched_qty: Decimal
    internally_crossed_gross_qty: Decimal
    net_external_signed_qty: Decimal
    net_external_abs_qty: Decimal
    qty_conservation_error: Decimal
    gross_desired_notional_usd: Decimal
    internally_matched_notional_usd: Decimal
    internally_crossed_notional_usd: Decimal
    net_external_residual_notional_usd: Decimal
    notional_conservation_error_usd: Decimal
    crossing_efficiency_ratio: Decimal
    savings_fee_usd: Decimal
    savings_spread_usd: Decimal
    savings_impact_usd: Decimal
    savings_total_usd: Decimal
    savings_bps_gross: Decimal
    savings_bps_crossed: Decimal
    unnetted_cost_usd: Decimal
    netted_cost_usd: Decimal

    def to_dict(self) -> dict[str, Any]:
        return {
            "venue": self.venue,
            "asset": self.asset,
            "reference_mid_price": _fmt_dec(self.reference_mid_price),
            "buy_desired_qty": _fmt_dec(self.buy_desired_qty),
            "sell_desired_qty": _fmt_dec(self.sell_desired_qty),
            "gross_desired_qty": _fmt_dec(self.gross_desired_qty),
            "internally_matched_qty": _fmt_dec(self.internally_matched_qty),
            "internally_crossed_gross_qty": _fmt_dec(self.internally_crossed_gross_qty),
            "net_external_signed_qty": _fmt_dec(self.net_external_signed_qty),
            "net_external_abs_qty": _fmt_dec(self.net_external_abs_qty),
            "qty_conservation_error": _fmt_dec(self.qty_conservation_error),
            "gross_desired_notional_usd": _fmt_dec(self.gross_desired_notional_usd, _Q2),
            "internally_matched_notional_usd": _fmt_dec(self.internally_matched_notional_usd, _Q2),
            "internally_crossed_notional_usd": _fmt_dec(self.internally_crossed_notional_usd, _Q2),
            "net_external_residual_notional_usd": _fmt_dec(self.net_external_residual_notional_usd, _Q2),
            "notional_conservation_error_usd": _fmt_dec(self.notional_conservation_error_usd),
            "crossing_efficiency_ratio": _fmt_dec(self.crossing_efficiency_ratio, _Q6),
            "crossing_efficiency_pct": _fmt_dec(self.crossing_efficiency_ratio * _HUNDRED, _Q2),
            "savings_fee_usd": _fmt_dec(self.savings_fee_usd, _Q4),
            "savings_spread_usd": _fmt_dec(self.savings_spread_usd, _Q4),
            "savings_impact_usd": _fmt_dec(self.savings_impact_usd, _Q4),
            "savings_total_usd": _fmt_dec(self.savings_total_usd, _Q4),
            "savings_bps_gross": _fmt_dec(self.savings_bps_gross, _Q2),
            "savings_bps_crossed": _fmt_dec(self.savings_bps_crossed, _Q2),
            "unnetted_cost_usd": _fmt_dec(self.unnetted_cost_usd, _Q4),
            "netted_cost_usd": _fmt_dec(self.netted_cost_usd, _Q4),
        }


@dataclass(frozen=True)
class CenterBookCrossResult:
    """Complete output of one CenterBookCrossEngine crossing cycle."""

    asset_summaries: tuple[AssetNettingSummary, ...]
    internal_cross_ledger: tuple[InternalCrossMatch, ...]
    pod_attributions: tuple[PodFillAttribution, ...]
    external_residual_orders: tuple[ExternalResidualOrder, ...]
    gross_desired_notional_usd: Decimal
    internally_matched_notional_usd: Decimal
    internally_crossed_notional_usd: Decimal
    net_external_residual_notional_usd: Decimal
    crossing_efficiency_ratio: Decimal
    savings_fee_usd: Decimal
    savings_spread_usd: Decimal
    savings_impact_usd: Decimal
    savings_total_usd: Decimal
    savings_bps_gross: Decimal
    savings_bps_crossed: Decimal
    qty_conservation_max_error: Decimal
    notional_conservation_max_error_usd: Decimal


# ---------------------------------------------------------------------------
# Internal Crossing & Multi-Pod Netting Engine
# ---------------------------------------------------------------------------


def _coerce_desire(raw: PodOrderDesire | Mapping[str, Any]) -> PodOrderDesire:
    if isinstance(raw, PodOrderDesire):
        return raw
    if not isinstance(raw, Mapping):
        raise ValueError(f"Order desire must be PodOrderDesire or Mapping (got {type(raw).__name__})")
    for k in raw:
        _check_forbidden_key(k)
    return PodOrderDesire(
        pod_id=raw["pod_id"],
        desk=raw.get("desk", "paper_book"),
        asset=raw["asset"],
        delta_qty=raw["delta_qty"],
        mid_price=raw["mid_price"],
        venue=raw.get("venue", "hyperliquid"),
        half_life_s=raw.get("half_life_s"),
        signal_family=raw.get("signal_family"),
        expected_alpha_bps=raw.get("expected_alpha_bps", _D("15")),
        reduce_only=bool(raw.get("reduce_only", False)) if isinstance(raw.get("reduce_only", False), bool) else _raise_bool("reduce_only"),
        urgency_override=raw.get("urgency_override"),
        current_qty=raw.get("current_qty", _ZERO),
        venue_spread_bps=raw.get("venue_spread_bps"),
        adv_usd=raw.get("adv_usd"),
        sigma_daily=raw.get("sigma_daily"),
        ts_ms=raw.get("ts_ms"),
        client_tag=raw.get("client_tag", ""),
    )


def _raise_bool(name: str) -> bool:
    raise ValueError(f"{name} must be a bool")


def _finest_unit(quantities: Sequence[Decimal], default_unit: Decimal) -> Decimal:
    """Return finest power-of-10 tick unit u <= default_unit dividing every quantity cleanly."""
    min_exp = default_unit.normalize().as_tuple().exponent
    if not isinstance(min_exp, int):
        raise ValueError("Invalid default qty unit")
    for q in quantities:
        if q == _ZERO:
            continue
        exp = q.normalize().as_tuple().exponent
        if isinstance(exp, int) and exp < min_exp:
            min_exp = exp
    min_exp = max(min_exp, _MIN_FRAC_EXP)
    return Decimal((0, (1,), min_exp))


def _allocate_hamilton_exact(
    entries: Sequence[tuple[int, PodOrderDesire, Decimal]],
    target_qty: Decimal,
    unit: Decimal,
) -> dict[int, Decimal]:
    """Exact conservation allocation of ``target_qty`` across ``entries``.

    Priority tiers:
      - Tier 0: risk-reducing orders (``reduce_only``, ``HALT``, ``FLATTEN``, etc.)
      - Tier 1: normal alpha orders

    Within a partially filled tier, allocates via exact integer Largest-Remainder
    (Hamilton) method so ``sum(allocated) == target_qty`` with **zero** drift
    and ``0 <= allocated[i] <= abs_qty[i]`` for every entry.
    """
    alloc: dict[int, Decimal] = {idx: _ZERO for idx, _, _ in entries}
    if target_qty <= _ZERO or not entries:
        return alloc

    total_avail = sum((q for _, _, q in entries), _ZERO)
    if target_qty >= total_avail:
        for idx, _, q in entries:
            alloc[idx] = q
        return alloc

    rem_target = target_qty
    tier0 = [e for e in entries if e[1].is_risk_reduction]
    tier1 = [e for e in entries if not e[1].is_risk_reduction]

    for tier in (tier0, tier1):
        if rem_target <= _ZERO or not tier:
            continue
        tier_total = sum((q for _, _, q in tier), _ZERO)
        if rem_target >= tier_total:
            for idx, _, q in tier:
                alloc[idx] = q
            rem_target -= tier_total
            continue

        # Convert tier quantities and remaining target to exact integer ticks of `unit`
        with localcontext(_CALC_CTX):
            int_caps = [int((q / unit).to_integral_exact()) for _, _, q in tier]
            int_total = sum(int_caps)
            int_target = int((rem_target / unit).to_integral_exact())

        floors: list[int] = []
        remainders: list[tuple[int, str, int, int]] = []
        for pos, ((idx, desire, _q), cap_i) in enumerate(zip(tier, int_caps)):
            numer = int_target * cap_i
            fl = numer // int_total
            rem = numer % int_total
            floors.append(fl)
            # Sort key: highest exact remainder first, then deterministic pod_id, seq idx
            remainders.append((-rem, desire.pod_id, idx, pos))

        leftover = int_target - sum(floors)
        remainders.sort()
        for _, _, _, pos in remainders:
            if leftover <= 0:
                break
            if floors[pos] < int_caps[pos]:
                floors[pos] += 1
                leftover -= 1

        for pos, (idx, _, _) in enumerate(tier):
            alloc[idx] = Decimal(floors[pos]) * unit
        rem_target = _ZERO

    return alloc


def _resolve_asset_market_params(
    asset: str,
    desires: Sequence[PodOrderDesire],
    cost_model: VenueCostModel,
) -> tuple[Decimal, Decimal, Decimal]:
    """Resolve (half_spread_bps, adv_usd, sigma_daily) for an asset."""
    defaults = DEFAULT_ASSET_MARKET_PARAMS.get(asset, {})
    spreads = [d.venue_spread_bps for d in desires if d.venue_spread_bps is not None]
    advs = [d.adv_usd for d in desires if d.adv_usd is not None]
    sigs = [d.sigma_daily for d in desires if d.sigma_daily is not None]

    with localcontext(_CALC_CTX):
        if spreads:
            half_spread_bps = (sum(spreads, _ZERO) / Decimal(len(spreads))) * _HALF
        elif "spread_bps" in defaults:
            half_spread_bps = defaults["spread_bps"] * _HALF
        else:
            half_spread_bps = cost_model.default_half_spread_bps

        adv_usd = min(advs) if advs else defaults.get("adv_usd", cost_model.default_adv_usd)
        sigma_daily = max(sigs) if sigs else defaults.get("sigma_daily", cost_model.default_sigma_daily)
    return half_spread_bps, adv_usd, sigma_daily


class CenterBookCrossEngine:
    """Citadel/Millennium Center Book Internal Crossing & Multi-Pod Netting Engine."""

    def __init__(
        self,
        cost_model: VenueCostModel | None = None,
        *,
        max_mid_divergence_bps: Decimal = _D("50"),
    ) -> None:
        self.cost_model = cost_model or VenueCostModel()
        self.max_mid_divergence_bps = _nonneg_dec(max_mid_divergence_bps, "max_mid_divergence_bps")

    def net_and_cross(
        self,
        desires: Sequence[PodOrderDesire | Mapping[str, Any]],
        *,
        now_ms: int | None = None,
        max_age_ms: int | None = None,
        reference_mids: Mapping[str, Decimal | int | str | float] | None = None,
    ) -> CenterBookCrossResult:
        """Net opposing pod flows, emit pairwise internal cross ledger and external residuals."""
        if now_ms is not None:
            _int_strict(now_ms, "now_ms", minimum=0, maximum=MAX_EPOCH_MS)
        if max_age_ms is not None:
            _int_strict(max_age_ms, "max_age_ms", minimum=0)

        parsed: list[PodOrderDesire] = []
        for raw in desires:
            d = _coerce_desire(raw)
            if now_ms is not None and d.ts_ms is not None:
                if d.ts_ms > now_ms:
                    raise ValueError(
                        f"Future timestamp rejected for pod {d.pod_id} {d.asset}: {d.ts_ms} > {now_ms}"
                    )
                if max_age_ms is not None and (now_ms - d.ts_ms) > max_age_ms:
                    raise ValueError(
                        f"Stale telemetry rejected for pod {d.pod_id} {d.asset}: age {now_ms - d.ts_ms} > {max_age_ms}"
                    )
            if d.delta_qty != _ZERO:
                parsed.append(d)

        ref_mid_map: dict[str, Decimal] = {}
        if reference_mids is not None:
            for k, v in reference_mids.items():
                ref_mid_map[_normalize_asset(k)] = _pos_dec(v, f"reference_mids[{k}]")

        # Group by (venue, asset) deterministically
        grouped: dict[tuple[str, str], list[tuple[int, PodOrderDesire]]] = defaultdict(list)
        for seq_idx, d in enumerate(parsed):
            grouped[(d.venue, d.asset)].append((seq_idx, d))

        asset_summaries: list[AssetNettingSummary] = []
        cross_ledger: list[InternalCrossMatch] = []
        pod_attributions: list[PodFillAttribution] = []
        external_residuals: list[ExternalResidualOrder] = []

        total_gross_usd = _ZERO
        total_matched_usd = _ZERO
        total_crossed_usd = _ZERO
        total_ext_usd = _ZERO
        total_fee_saved = _ZERO
        total_spread_saved = _ZERO
        total_impact_saved = _ZERO
        total_saved = _ZERO
        max_qty_err = _ZERO
        max_ntl_err = _ZERO

        with localcontext(_CALC_CTX):
            for venue, asset in sorted(grouped.keys()):
                items = grouped[(venue, asset)]
                desire_objs = [d for _, d in items]

                # Verifiable reference mid price with fail-closed divergence check
                mids = [d.mid_price for d in desire_objs]
                if asset in ref_mid_map:
                    ref_mid = ref_mid_map[asset]
                else:
                    min_m, max_m = min(mids), max(mids)
                    if min_m != max_m:
                        div_bps = (max_m - min_m) / min_m * _BPS_SCALE
                        if div_bps > self.max_mid_divergence_bps:
                            raise ValueError(
                                f"Mid price divergence {div_bps} bps exceeds limit "
                                f"{self.max_mid_divergence_bps} bps for {venue}:{asset}"
                            )
                        ref_mid = sum(mids, _ZERO) / Decimal(len(mids))
                    else:
                        ref_mid = min_m

                unit = _finest_unit([abs(d.delta_qty) for d in desire_objs], self.cost_model.qty_quant)

                buys: list[tuple[int, PodOrderDesire, Decimal]] = []
                sells: list[tuple[int, PodOrderDesire, Decimal]] = []
                for idx, d in items:
                    if d.delta_qty > _ZERO:
                        buys.append((idx, d, d.delta_qty))
                    else:
                        sells.append((idx, d, -d.delta_qty))

                q_buy = sum((q for _, _, q in buys), _ZERO)
                q_sell = sum((q for _, _, q in sells), _ZERO)
                q_gross = q_buy + q_sell
                q_match = min(q_buy, q_sell)
                q_crossed_gross = _TWO * q_match
                q_net_signed = q_buy - q_sell
                q_net_abs = abs(q_net_signed)

                buy_alloc = _allocate_hamilton_exact(buys, q_match, unit)
                sell_alloc = _allocate_hamilton_exact(sells, q_match, unit)

                # Cost & savings calculation (convex N^(3/2) market impact + fee + spread)
                half_spread_bps, adv_usd, sigma_daily = _resolve_asset_market_params(
                    asset, desire_objs, self.cost_model
                )
                n_buy = q_buy * ref_mid
                n_sell = q_sell * ref_mid
                n_gross = q_gross * ref_mid
                n_match = q_match * ref_mid
                n_crossed = q_crossed_gross * ref_mid
                n_ext = q_net_abs * ref_mid

                eff_fee_bps = self.cost_model.taker_fee_bps - self.cost_model.internal_cross_fee_bps
                if eff_fee_bps < _ZERO:
                    eff_fee_bps = _ZERO

                fee_saved = n_crossed * eff_fee_bps / _BPS_SCALE
                spread_saved = n_crossed * half_spread_bps / _BPS_SCALE
                impact_unnetted = (
                    self.cost_model.impact_usd(n_buy, adv_usd=adv_usd, sigma_daily=sigma_daily)
                    + self.cost_model.impact_usd(n_sell, adv_usd=adv_usd, sigma_daily=sigma_daily)
                )
                impact_netted = self.cost_model.impact_usd(n_ext, adv_usd=adv_usd, sigma_daily=sigma_daily)
                impact_saved = impact_unnetted - impact_netted
                if impact_saved < _ZERO and abs(impact_saved) <= _D("1e-18"):
                    impact_saved = _ZERO

                unnetted_cost = (
                    n_gross * (self.cost_model.taker_fee_bps + half_spread_bps) / _BPS_SCALE
                    + impact_unnetted
                )
                internal_fee_cost = n_crossed * self.cost_model.internal_cross_fee_bps / _BPS_SCALE
                netted_cost = (
                    n_ext * (self.cost_model.taker_fee_bps + half_spread_bps) / _BPS_SCALE
                    + impact_netted
                    + internal_fee_cost
                )
                saved_total = fee_saved + spread_saved + impact_saved
                cross_eff = (n_crossed / n_gross) if n_gross > _ZERO else _ZERO
                saved_bps_gross = (saved_total / n_gross * _BPS_SCALE) if n_gross > _ZERO else _ZERO
                saved_bps_crossed = (saved_total / n_crossed * _BPS_SCALE) if n_crossed > _ZERO else _ZERO

                # Pairwise internal crossing attribution ledger (two-pointer deterministic sweep)
                buy_queue: list[list[Any]] = [
                    [d, buy_alloc[idx], idx]
                    for idx, d, _ in sorted(
                        buys, key=lambda e: (0 if e[1].is_risk_reduction else 1, e[1].pod_id, e[0])
                    )
                    if buy_alloc[idx] > _ZERO
                ]
                sell_queue: list[list[Any]] = [
                    [d, sell_alloc[idx], idx]
                    for idx, d, _ in sorted(
                        sells, key=lambda e: (0 if e[1].is_risk_reduction else 1, e[1].pod_id, e[0])
                    )
                    if sell_alloc[idx] > _ZERO
                ]

                bi, si, match_seq = 0, 0, 0
                ledger_qty_sum = _ZERO
                while bi < len(buy_queue) and si < len(sell_queue):
                    b_desire, b_rem, _ = buy_queue[bi]
                    s_desire, s_rem, _ = sell_queue[si]
                    pair_qty = min(b_rem, s_rem)
                    if pair_qty > _ZERO:
                        match_seq += 1
                        pair_ntl = pair_qty * ref_mid
                        pair_share = (pair_qty / q_match) if q_match > _ZERO else _ZERO
                        pair_saved = saved_total * pair_share
                        pair_saved_bps = (
                            pair_saved / (_TWO * pair_ntl) * _BPS_SCALE
                            if pair_ntl > _ZERO
                            else _ZERO
                        )
                        leg_internal_fee = pair_ntl * self.cost_model.internal_cross_fee_bps / _BPS_SCALE
                        mid_hash = hashlib.sha256(
                            f"{venue}|{asset}|{b_desire.pod_id}|{s_desire.pod_id}|{match_seq}".encode("utf-8")
                        ).hexdigest()[:12]
                        cross_ledger.append(
                            InternalCrossMatch(
                                match_id=f"X-{asset}-{match_seq:03d}-{mid_hash}",
                                venue=venue,
                                asset=asset,
                                buyer_pod=b_desire.pod_id,
                                seller_pod=s_desire.pod_id,
                                buyer_desk=b_desire.desk,
                                seller_desk=s_desire.desk,
                                qty=pair_qty,
                                reference_mid_price=ref_mid,
                                notional_usd=pair_ntl,
                                buyer_fee_usd=leg_internal_fee,
                                seller_fee_usd=leg_internal_fee,
                                saved_cost_usd=pair_saved,
                                saved_bps=pair_saved_bps,
                            )
                        )
                        ledger_qty_sum += pair_qty
                    buy_queue[bi][1] -= pair_qty
                    sell_queue[si][1] -= pair_qty
                    if buy_queue[bi][1] == _ZERO:
                        bi += 1
                    if sell_queue[si][1] == _ZERO:
                        si += 1

                # Per-pod exact attribution & conservation proof
                sum_internal_signed = _ZERO
                sum_external_signed = _ZERO
                sum_abs_fills = _ZERO
                residual_contribs: list[tuple[PodOrderDesire, Decimal]] = []

                for idx, d in sorted(items, key=lambda e: (e[1].pod_id, e[0])):
                    if d.delta_qty > _ZERO:
                        int_signed = buy_alloc[idx]
                    else:
                        int_signed = -sell_alloc[idx]
                    ext_signed = d.delta_qty - int_signed
                    cons_err = d.delta_qty - (int_signed + ext_signed)

                    sum_internal_signed += int_signed
                    sum_external_signed += ext_signed
                    sum_abs_fills += abs(int_signed) + abs(ext_signed)
                    if abs(cons_err) > max_qty_err:
                        max_qty_err = abs(cons_err)

                    pod_attributions.append(
                        PodFillAttribution(
                            pod_id=d.pod_id,
                            desk=d.desk,
                            venue=venue,
                            asset=asset,
                            desired_qty=d.delta_qty,
                            internal_filled_qty=int_signed,
                            external_residual_qty=ext_signed,
                            conservation_residual_qty=cons_err,
                            reference_mid_price=ref_mid,
                            desired_notional_usd=abs(d.delta_qty) * ref_mid,
                            internal_notional_usd=abs(int_signed) * ref_mid,
                            external_notional_usd=abs(ext_signed) * ref_mid,
                            internal_cross_share=abs(int_signed) / abs(d.delta_qty),
                            risk_reduction=d.is_risk_reduction,
                            urgency_override=d.urgency_override,
                        )
                    )
                    if ext_signed != _ZERO:
                        residual_contribs.append((d, ext_signed))

                # Asset-level exact conservation check
                qty_err = max(
                    abs(sum_abs_fills - (q_crossed_gross + q_net_abs)),
                    abs(sum_internal_signed),
                    abs(sum_external_signed - q_net_signed),
                    abs(ledger_qty_sum - q_match),
                )
                ntl_err = abs(n_gross - (n_crossed + n_ext))
                if qty_err > max_qty_err:
                    max_qty_err = qty_err
                if ntl_err > max_ntl_err:
                    max_ntl_err = ntl_err

                asset_summaries.append(
                    AssetNettingSummary(
                        venue=venue,
                        asset=asset,
                        reference_mid_price=ref_mid,
                        buy_desired_qty=q_buy,
                        sell_desired_qty=q_sell,
                        gross_desired_qty=q_gross,
                        internally_matched_qty=q_match,
                        internally_crossed_gross_qty=q_crossed_gross,
                        net_external_signed_qty=q_net_signed,
                        net_external_abs_qty=q_net_abs,
                        qty_conservation_error=qty_err,
                        gross_desired_notional_usd=n_gross,
                        internally_matched_notional_usd=n_match,
                        internally_crossed_notional_usd=n_crossed,
                        net_external_residual_notional_usd=n_ext,
                        notional_conservation_error_usd=ntl_err,
                        crossing_efficiency_ratio=cross_eff,
                        savings_fee_usd=fee_saved,
                        savings_spread_usd=spread_saved,
                        savings_impact_usd=impact_saved,
                        savings_total_usd=saved_total,
                        savings_bps_gross=saved_bps_gross,
                        savings_bps_crossed=saved_bps_crossed,
                        unnetted_cost_usd=unnetted_cost,
                        netted_cost_usd=netted_cost,
                    )
                )

                # Emit residual external tickets:
                # Split risk-reducing residual legs from normal alpha legs so slow alpha
                # pods can NEVER cause a risk-reducing residual to be deferred.
                if residual_contribs:
                    rr_bucket = [(d, q) for d, q in residual_contribs if d.is_risk_reduction]
                    alpha_bucket = [(d, q) for d, q in residual_contribs if not d.is_risk_reduction]
                    for tag, bucket in (("RR", rr_bucket), ("AL", alpha_bucket)):
                        if not bucket:
                            continue
                        b_signed = sum((q for _, q in bucket), _ZERO)
                        if b_signed == _ZERO:
                            continue
                        b_abs = abs(b_signed)
                        b_ntl = b_abs * ref_mid
                        side = "BUY" if b_signed > _ZERO else "SELL"

                        # Dominant contributor by absolute residual size
                        bucket_sorted = sorted(bucket, key=lambda x: (-abs(x[1]), x[0].pod_id))
                        dom_d = bucket_sorted[0][0]
                        pods = tuple(sorted({d.pod_id for d, _ in bucket}))
                        desks = tuple(sorted({d.desk for d, _ in bucket}))

                        # Weighted expected alpha & effective decay rate
                        w_sum = sum((abs(q) for _, q in bucket), _ZERO)
                        w_alpha = (
                            sum((abs(q) * d.expected_alpha_bps for d, q in bucket), _ZERO) / w_sum
                            if w_sum > _ZERO
                            else _D("15")
                        )

                        # Compute effective half-life using decay-rate weighting
                        phi_num = _ZERO
                        phi_den = _ZERO
                        for d, q in bucket:
                            hl = _lookup_half_life_s(d.pod_id, d.signal_family, d.half_life_s)
                            phi = _LN2 / hl
                            weight = abs(q) * max(_ONE, d.expected_alpha_bps)
                            phi_num += weight * phi
                            phi_den += weight
                        eff_hl = (_LN2 / (phi_num / phi_den)) if phi_num > _ZERO else None

                        override: str | None = None
                        for sev in ("HALT", "FLATTEN", "STOP_EXIT", "RISK_REDUCTION"):
                            if any(d.urgency_override == sev for d, _ in bucket):
                                override = sev
                                break

                        oid_hash = hashlib.sha256(
                            f"{venue}|{asset}|{tag}|{side}|{'/'.join(pods)}".encode("utf-8")
                        ).hexdigest()[:10]
                        external_residuals.append(
                            ExternalResidualOrder(
                                order_id=f"EXT-{asset}-{tag}-{oid_hash}",
                                venue=venue,
                                asset=asset,
                                side=side,
                                signed_qty=b_signed,
                                abs_qty=b_abs,
                                reference_mid_price=ref_mid,
                                notional_usd=b_ntl,
                                contributing_pods=pods,
                                contributing_desks=desks,
                                dominant_pod=dom_d.pod_id,
                                dominant_signal_family=dom_d.signal_family,
                                effective_half_life_s=eff_hl,
                                expected_alpha_bps=w_alpha,
                                reduce_only=(tag == "RR"),
                                urgency_override=override,
                                venue_spread_bps=half_spread_bps * _TWO,
                                adv_usd=adv_usd,
                                sigma_daily=sigma_daily,
                            )
                        )

                total_gross_usd += n_gross
                total_matched_usd += n_match
                total_crossed_usd += n_crossed
                total_ext_usd += n_ext
                total_fee_saved += fee_saved
                total_spread_saved += spread_saved
                total_impact_saved += impact_saved
                total_saved += saved_total

            firm_eff = (total_crossed_usd / total_gross_usd) if total_gross_usd > _ZERO else _ZERO
            firm_bps_gross = (
                (total_saved / total_gross_usd * _BPS_SCALE) if total_gross_usd > _ZERO else _ZERO
            )
            firm_bps_crossed = (
                (total_saved / total_crossed_usd * _BPS_SCALE) if total_crossed_usd > _ZERO else _ZERO
            )

        return CenterBookCrossResult(
            asset_summaries=tuple(asset_summaries),
            internal_cross_ledger=tuple(cross_ledger),
            pod_attributions=tuple(pod_attributions),
            external_residual_orders=tuple(external_residuals),
            gross_desired_notional_usd=total_gross_usd,
            internally_matched_notional_usd=total_matched_usd,
            internally_crossed_notional_usd=total_crossed_usd,
            net_external_residual_notional_usd=total_ext_usd,
            crossing_efficiency_ratio=firm_eff,
            savings_fee_usd=total_fee_saved,
            savings_spread_usd=total_spread_saved,
            savings_impact_usd=total_impact_saved,
            savings_total_usd=total_saved,
            savings_bps_gross=firm_bps_gross,
            savings_bps_crossed=firm_bps_crossed,
            qty_conservation_max_error=max_qty_err,
            notional_conservation_max_error_usd=max_ntl_err,
        )


# ---------------------------------------------------------------------------
# Alpha-Decay Half-Life Optimal Urgency Scheduler (Gârleanu-Pedersen / Almgren-Chriss)
# ---------------------------------------------------------------------------


def _lookup_half_life_s(
    pod_id: str,
    signal_family: str | None = None,
    explicit_half_life_s: Decimal | None = None,
    registry: Mapping[str, Decimal] | None = None,
) -> Decimal:
    if explicit_half_life_s is not None:
        return _pos_dec(explicit_half_life_s, "half_life_s")
    reg = registry if registry is not None else DEFAULT_ALPHA_HALF_LIFE_SECONDS
    for candidate in (signal_family, pod_id):
        if not candidate:
            continue
        if candidate in reg:
            return _pos_dec(reg[candidate], f"half_life[{candidate}]")
        low = candidate.lower()
        for k, v in reg.items():
            kl = k.lower()
            if low == kl or low.startswith(kl + "_") or kl.startswith(low + "_"):
                return _pos_dec(v, f"half_life[{k}]")
    return _DEFAULT_FALLBACK_HALF_LIFE_S


@dataclass(frozen=True)
class UrgencySchedulerConfig:
    """Parameters for Gârleanu-Pedersen / Almgren-Chriss optimal urgency routing."""

    risk_aversion_gamma: Decimal = _D("2.0")
    alo_queue_wait_s: Decimal = _D("30")
    cross_window_s: Decimal = _D("300")
    expected_cross_prob_window: Decimal = _D("0.35")
    immediate_half_life_cutoff_s: Decimal = _D("120")
    defer_min_half_life_s: Decimal = _D("86400")
    twap_impact_threshold_bps: Decimal = _D("4.0")
    twap_adv_frac_threshold: Decimal = _D("0.005")
    max_twap_horizon_s: Decimal = _D("7200")
    min_twap_slices: int = 4
    max_twap_slices: int = 30

    def __post_init__(self) -> None:
        object.__setattr__(self, "risk_aversion_gamma", _pos_dec(self.risk_aversion_gamma, "risk_aversion_gamma"))
        object.__setattr__(self, "alo_queue_wait_s", _pos_dec(self.alo_queue_wait_s, "alo_queue_wait_s"))
        object.__setattr__(self, "cross_window_s", _pos_dec(self.cross_window_s, "cross_window_s"))
        p = _nonneg_dec(self.expected_cross_prob_window, "expected_cross_prob_window")
        if p > _ONE:
            raise ValueError("expected_cross_prob_window must be <= 1")
        object.__setattr__(self, "expected_cross_prob_window", p)
        object.__setattr__(
            self,
            "immediate_half_life_cutoff_s",
            _pos_dec(self.immediate_half_life_cutoff_s, "immediate_half_life_cutoff_s"),
        )
        object.__setattr__(
            self, "defer_min_half_life_s", _pos_dec(self.defer_min_half_life_s, "defer_min_half_life_s")
        )
        object.__setattr__(
            self, "twap_impact_threshold_bps", _nonneg_dec(self.twap_impact_threshold_bps, "twap_impact_threshold_bps")
        )
        object.__setattr__(
            self, "twap_adv_frac_threshold", _pos_dec(self.twap_adv_frac_threshold, "twap_adv_frac_threshold")
        )
        object.__setattr__(self, "max_twap_horizon_s", _pos_dec(self.max_twap_horizon_s, "max_twap_horizon_s"))
        min_s = _int_strict(self.min_twap_slices, "min_twap_slices", minimum=2)
        max_s = _int_strict(self.max_twap_slices, "max_twap_slices", minimum=min_s)
        object.__setattr__(self, "min_twap_slices", min_s)
        object.__setattr__(self, "max_twap_slices", max_s)


@dataclass(frozen=True)
class ScheduledExecutionOrder:
    """Urgency-routed external residual execution ticket."""

    order_id: str
    venue: str
    asset: str
    side: str
    signed_qty: Decimal
    abs_qty: Decimal
    reference_mid_price: Decimal
    notional_usd: Decimal
    pod_id: str
    desk: str
    contributing_pods: tuple[str, ...]
    route: str
    priority_rank: int
    risk_reduction: bool
    bypassed_deferral: bool
    urgency_override: str | None
    half_life_s: Decimal
    decay_rate_per_s: Decimal
    gp_ac_kappa_per_s: Decimal
    gp_urgency_score: Decimal
    optimal_horizon_s: Decimal
    twap_slices: int
    defer_window_s: Decimal
    expected_alpha_bps: Decimal
    decay_loss_alo_bps: Decimal
    decay_loss_window_bps: Decimal
    alo_gain_bps: Decimal
    defer_gain_bps: Decimal
    marginal_impact_bps: Decimal
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "venue": self.venue,
            "asset": self.asset,
            "side": self.side,
            "signed_qty": _fmt_dec(self.signed_qty),
            "abs_qty": _fmt_dec(self.abs_qty),
            "reference_mid_price": _fmt_dec(self.reference_mid_price),
            "notional_usd": _fmt_dec(self.notional_usd, _Q2),
            "pod_id": self.pod_id,
            "desk": self.desk,
            "contributing_pods": list(self.contributing_pods),
            "route": self.route,
            "priority_rank": self.priority_rank,
            "risk_reduction": self.risk_reduction,
            "bypassed_deferral": self.bypassed_deferral,
            "urgency_override": self.urgency_override,
            "half_life_s": _fmt_dec(self.half_life_s, _Q2),
            "decay_rate_per_s": _fmt_dec(self.decay_rate_per_s, _Q8),
            "gp_ac_kappa_per_s": _fmt_dec(self.gp_ac_kappa_per_s, _Q8),
            "gp_urgency_score": _fmt_dec(self.gp_urgency_score, _Q6),
            "optimal_horizon_s": _fmt_dec(self.optimal_horizon_s, _Q2),
            "twap_slices": self.twap_slices,
            "defer_window_s": _fmt_dec(self.defer_window_s, _Q2),
            "expected_alpha_bps": _fmt_dec(self.expected_alpha_bps, _Q2),
            "decay_loss_alo_bps": _fmt_dec(self.decay_loss_alo_bps, _Q4),
            "decay_loss_window_bps": _fmt_dec(self.decay_loss_window_bps, _Q4),
            "alo_gain_bps": _fmt_dec(self.alo_gain_bps, _Q4),
            "defer_gain_bps": _fmt_dec(self.defer_gain_bps, _Q4),
            "marginal_impact_bps": _fmt_dec(self.marginal_impact_bps, _Q4),
            "reason": self.reason,
        }


def _safe_exp_neg(z: Decimal) -> Decimal:
    """Compute exp(-z) safely in 60-digit Decimal without underflow traps."""
    if z <= _ZERO:
        return _ONE
    if z >= _D("200"):
        return _ZERO
    with localcontext(_CALC_CTX):
        return (-z).exp()


def _cube_root(x: Decimal) -> Decimal:
    """Exact Decimal cube root via Newton-Raphson for x >= 0."""
    if x <= _ZERO:
        return _ZERO
    with localcontext(_CALC_CTX):
        # Initial seed using float pow (only for starting guess; Newton refines to 50 digits)
        guess = Decimal(str(float(x) ** (1.0 / 3.0)))
        if guess <= _ZERO:
            guess = _ONE
        three = _D("3")
        for _ in range(12):
            guess = (_TWO * guess + x / (guess * guess)) / three
        return guess


class AlphaDecayUrgencyScheduler:
    """Gârleanu-Pedersen / Almgren-Chriss closed-form optimal execution urgency router."""

    def __init__(
        self,
        config: UrgencySchedulerConfig | None = None,
        cost_model: VenueCostModel | None = None,
        half_life_registry: Mapping[str, Decimal] | None = None,
    ) -> None:
        self.config = config or UrgencySchedulerConfig()
        self.cost_model = cost_model or VenueCostModel()
        self.half_life_registry: dict[str, Decimal] = dict(DEFAULT_ALPHA_HALF_LIFE_SECONDS)
        if half_life_registry is not None:
            for k, v in half_life_registry.items():
                self.half_life_registry[_sanitize_ident(k, "half_life_key")] = _pos_dec(v, f"half_life[{k}]")

    def resolve_half_life_s(
        self,
        *,
        pod_id: str,
        signal_family: str | None = None,
        explicit_half_life_s: Decimal | None = None,
    ) -> Decimal:
        return _lookup_half_life_s(
            pod_id,
            signal_family=signal_family,
            explicit_half_life_s=explicit_half_life_s,
            registry=self.half_life_registry,
        )

    def schedule_order(
        self,
        *,
        asset: str,
        venue: str = "hyperliquid",
        signed_qty: Decimal,
        mid_price: Decimal,
        pod_id: str,
        desk: str = "center_book",
        contributing_pods: Sequence[str] | None = None,
        signal_family: str | None = None,
        half_life_s: Decimal | None = None,
        expected_alpha_bps: Decimal = _D("15"),
        reduce_only: bool = False,
        urgency_override: str | None = None,
        spread_bps: Decimal | None = None,
        adv_usd: Decimal | None = None,
        sigma_daily: Decimal | None = None,
        order_id: str = "",
    ) -> ScheduledExecutionOrder:
        norm_asset = _normalize_asset(asset)
        norm_venue = _normalize_venue(venue)
        s_qty = _dec(signed_qty, "signed_qty", allow_zero=False)
        mid = _pos_dec(mid_price, "mid_price")
        clean_pod = _sanitize_ident(pod_id, "pod_id")
        clean_desk = _sanitize_ident(desk, "desk")
        alpha_bps = _nonneg_dec(expected_alpha_bps, "expected_alpha_bps")
        if not isinstance(reduce_only, bool):
            raise ValueError("reduce_only must be a bool")

        norm_override: str | None = None
        if urgency_override is not None:
            norm_override = _sanitize_ident(urgency_override, "urgency_override").upper()
            if norm_override not in RISK_REDUCTION_OVERRIDES:
                raise ValueError(f"Invalid urgency_override: {norm_override!r}")

        hl_s = self.resolve_half_life_s(
            pod_id=clean_pod,
            signal_family=signal_family,
            explicit_half_life_s=half_life_s,
        )
        defaults = DEFAULT_ASSET_MARKET_PARAMS.get(norm_asset, {})
        half_spread = (
            _nonneg_dec(spread_bps, "spread_bps") * _HALF
            if spread_bps is not None
            else defaults.get("spread_bps", self.cost_model.default_half_spread_bps * _TWO) * _HALF
        )
        adv = _pos_dec(adv_usd, "adv_usd") if adv_usd is not None else defaults.get("adv_usd", self.cost_model.default_adv_usd)
        sig = (
            _pos_dec(sigma_daily, "sigma_daily")
            if sigma_daily is not None
            else defaults.get("sigma_daily", self.cost_model.default_sigma_daily)
        )

        with localcontext(_CALC_CTX):
            abs_qty = abs(s_qty)
            notional = abs_qty * mid
            side = "BUY" if s_qty > _ZERO else "SELL"
            phi = _LN2 / hl_s
            impact_bps = self.cost_model.impact_bps(notional, adv_usd=adv, sigma_daily=sig)

            # Gârleanu-Pedersen / Almgren-Chriss closed-form speed & horizon
            sigma_s_sq = (sig * sig) / _SECONDS_PER_DAY
            total_friction_bps = max(
                _D("0.5"),
                self.cost_model.taker_fee_bps + half_spread + impact_bps,
            )
            lambda_frac = total_friction_bps / _BPS_SCALE
            kappa_ac = (self.config.risk_aversion_gamma * sigma_s_sq / lambda_frac).sqrt()

            # Closed-form optimal horizon T* = (impact_bps * sqrt(T_ref) / (alpha_eff * phi))^(2/3)
            t_ref = _D("60")
            alpha_eff = max(_ONE, alpha_bps)
            c0 = max(_D("0.25"), impact_bps + half_spread)
            inner = (c0 * t_ref.sqrt()) / (alpha_eff * phi)
            t_opt = _cube_root(inner * inner)
            t_opt = min(max(t_opt, _ONE), self.config.max_twap_horizon_s)

            # Decay loss over ALO queue wait & cross window
            decay_alo = alpha_bps * (_ONE - _safe_exp_neg(phi * self.config.alo_queue_wait_s))
            decay_win = alpha_bps * (_ONE - _safe_exp_neg(phi * self.config.cross_window_s))

            # Patience gains (bps)
            fee_diff = max(_ZERO, self.cost_model.taker_fee_bps - self.cost_model.maker_fee_bps)
            alo_gain = fee_diff + half_spread
            defer_gain = self.config.expected_cross_prob_window * (
                self.cost_model.taker_fee_bps + half_spread + impact_bps
            )

            # Normalized urgency score in [0, 1]: monotonically increases with phi / (phi + kappa_scale)
            ref_speed = max(kappa_ac, _LN2 / _D("3600"))
            gp_urgency = phi / (phi + ref_speed)

            is_rr = reduce_only or (norm_override in RISK_REDUCTION_OVERRIDES)
            adv_frac = notional / adv
            bypassed_deferral = False
            twap_slices = 1
            defer_window_s = _ZERO

            if is_rr:
                # HARD INVARIANT: Risk reductions / HALT / FLATTEN NEVER defer
                route = ROUTE_IMMEDIATE_IOC
                priority_rank = 0
                bypassed_deferral = True
                gp_urgency = _ONE
                t_opt = _ONE
                tag = norm_override or "REDUCE_ONLY"
                reason = f"RISK_REDUCTION_BYPASS ({tag}): deferral unconditionally blocked; immediate IOC priority"
            elif (
                hl_s <= self.config.immediate_half_life_cutoff_s
                or decay_alo > alo_gain
            ):
                route = ROUTE_IMMEDIATE_IOC
                priority_rank = 1
                t_opt = min(t_opt, _D("5"))
                reason = (
                    f"FAST_ALPHA_DECAY: half_life={_fmt_dec(hl_s, _Q2)}s, "
                    f"alo_decay={_fmt_dec(decay_alo, _Q2)}bp > alo_gain={_fmt_dec(alo_gain, _Q2)}bp"
                )
            elif (
                impact_bps >= self.config.twap_impact_threshold_bps
                or adv_frac >= self.config.twap_adv_frac_threshold
            ):
                route = ROUTE_ADAPTIVE_TWAP
                priority_rank = 2
                # Optimal slice count proportional to optimal horizon / 60s, clamped
                raw_slices = int((t_opt / _D("60")).to_integral_value(rounding=ROUND_HALF_EVEN))
                twap_slices = max(self.config.min_twap_slices, min(self.config.max_twap_slices, raw_slices))
                reason = (
                    f"HIGH_IMPACT_SLICE: impact={_fmt_dec(impact_bps, _Q2)}bp, "
                    f"adv_frac={_fmt_dec(adv_frac * _HUNDRED, _Q4)}%, T*={_fmt_dec(t_opt, _Q2)}s"
                )
            elif (
                hl_s >= self.config.defer_min_half_life_s
                and decay_win < defer_gain
            ):
                route = ROUTE_DEFER_CROSS
                priority_rank = 4
                defer_window_s = self.config.cross_window_s
                reason = (
                    f"SLOW_ALPHA_DEFER_TO_CROSS: half_life={_fmt_dec(hl_s, _Q2)}s, "
                    f"win_decay={_fmt_dec(decay_win, _Q4)}bp < expected_cross_gain={_fmt_dec(defer_gain, _Q2)}bp"
                )
            else:
                route = ROUTE_PASSIVE_ALO
                priority_rank = 3
                reason = (
                    f"PASSIVE_MAKER_CAPTURE: alo_gain={_fmt_dec(alo_gain, _Q2)}bp >= "
                    f"alo_decay={_fmt_dec(decay_alo, _Q4)}bp, impact={_fmt_dec(impact_bps, _Q2)}bp"
                )

        pods_tuple = tuple(sorted({_sanitize_ident(p, "pod") for p in (contributing_pods or (clean_pod,))}))
        oid = _sanitize_ident(order_id, "order_id", allow_empty=True)
        if not oid:
            oh = hashlib.sha256(f"{norm_venue}|{norm_asset}|{clean_pod}|{side}|{route}".encode("utf-8")).hexdigest()[:10]
            oid = f"SCH-{norm_asset}-{oh}"

        return ScheduledExecutionOrder(
            order_id=oid,
            venue=norm_venue,
            asset=norm_asset,
            side=side,
            signed_qty=s_qty,
            abs_qty=abs_qty,
            reference_mid_price=mid,
            notional_usd=notional,
            pod_id=clean_pod,
            desk=clean_desk,
            contributing_pods=pods_tuple,
            route=route,
            priority_rank=priority_rank,
            risk_reduction=is_rr,
            bypassed_deferral=bypassed_deferral,
            urgency_override=norm_override,
            half_life_s=hl_s,
            decay_rate_per_s=phi,
            gp_ac_kappa_per_s=kappa_ac,
            gp_urgency_score=gp_urgency,
            optimal_horizon_s=t_opt,
            twap_slices=twap_slices,
            defer_window_s=defer_window_s,
            expected_alpha_bps=alpha_bps,
            decay_loss_alo_bps=decay_alo,
            decay_loss_window_bps=decay_win,
            alo_gain_bps=alo_gain,
            defer_gain_bps=defer_gain,
            marginal_impact_bps=impact_bps,
            reason=reason,
        )

    def schedule_residual_orders(
        self,
        residuals: Sequence[ExternalResidualOrder],
    ) -> list[ScheduledExecutionOrder]:
        """Schedule all external residual orders sorted by priority_rank (risk reductions first)."""
        scheduled = [
            self.schedule_order(
                asset=r.asset,
                venue=r.venue,
                signed_qty=r.signed_qty,
                mid_price=r.reference_mid_price,
                pod_id=r.dominant_pod,
                desk=r.contributing_desks[0] if r.contributing_desks else "center_book",
                contributing_pods=r.contributing_pods,
                signal_family=r.dominant_signal_family,
                half_life_s=r.effective_half_life_s,
                expected_alpha_bps=r.expected_alpha_bps,
                reduce_only=r.reduce_only,
                urgency_override=r.urgency_override,
                spread_bps=r.venue_spread_bps,
                adv_usd=r.adv_usd,
                sigma_daily=r.sigma_daily,
                order_id=r.order_id,
            )
            for r in residuals
        ]
        scheduled.sort(key=lambda s: (s.priority_rank, -s.notional_usd, s.asset, s.order_id))
        return scheduled


# ---------------------------------------------------------------------------
# Netting Fragility & Factor Crowding Shield + Orthogonal Hedge Overlay
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NettingFragilityConfig:
    """Thresholds for Netting Fragility & Hidden-Factor Crowding Collapse Shield."""

    elevated_norm_erank_threshold: Decimal = _D("0.70")
    alert_norm_erank_threshold: Decimal = _D("0.45")
    alert_raw_erank_threshold: Decimal = _D("1.50")
    elevated_top_factor_share: Decimal = _D("0.50")
    alert_top_factor_share: Decimal = _D("0.70")
    elevated_g2n_ratio: Decimal = _D("3.0")
    alert_g2n_ratio: Decimal = _D("4.0")
    alert_g2n_with_erank_below: Decimal = _D("0.65")
    hedge_drift_deadband_usd: Decimal = _ZERO
    max_hedge_notional_per_asset_usd: Decimal | None = None

    def __post_init__(self) -> None:
        for name in (
            "elevated_norm_erank_threshold",
            "alert_norm_erank_threshold",
            "elevated_top_factor_share",
            "alert_top_factor_share",
            "alert_g2n_with_erank_below",
        ):
            v = _pos_dec(getattr(self, name), name)
            if v > _ONE:
                raise ValueError(f"{name} must be <= 1")
            object.__setattr__(self, name, v)
        if self.alert_norm_erank_threshold > self.elevated_norm_erank_threshold:
            raise ValueError("alert_norm_erank_threshold must be <= elevated_norm_erank_threshold")
        if self.alert_top_factor_share < self.elevated_top_factor_share:
            raise ValueError("alert_top_factor_share must be >= elevated_top_factor_share")
        object.__setattr__(
            self, "alert_raw_erank_threshold", _pos_dec(self.alert_raw_erank_threshold, "alert_raw_erank_threshold")
        )
        object.__setattr__(self, "elevated_g2n_ratio", _pos_dec(self.elevated_g2n_ratio, "elevated_g2n_ratio"))
        object.__setattr__(self, "alert_g2n_ratio", _pos_dec(self.alert_g2n_ratio, "alert_g2n_ratio"))
        object.__setattr__(
            self, "hedge_drift_deadband_usd", _nonneg_dec(self.hedge_drift_deadband_usd, "hedge_drift_deadband_usd")
        )
        if self.max_hedge_notional_per_asset_usd is not None:
            object.__setattr__(
                self,
                "max_hedge_notional_per_asset_usd",
                _pos_dec(self.max_hedge_notional_per_asset_usd, "max_hedge_notional_per_asset_usd"),
            )


@dataclass(frozen=True)
class HedgeOverlayTicket:
    """Single leg of the minimal-L2 Center Book Orthogonal Hedge Overlay."""

    asset: str
    side: str
    signed_notional_usd: Decimal
    abs_notional_usd: Decimal
    pod_id: str = "CENTER_BOOK_HEDGE_OVERLAY"
    reduce_only: bool = True
    is_hedge_overlay: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset": self.asset,
            "side": self.side,
            "signed_notional_usd": _fmt_dec(self.signed_notional_usd, _Q2),
            "abs_notional_usd": _fmt_dec(self.abs_notional_usd, _Q2),
            "pod_id": self.pod_id,
            "reduce_only": self.reduce_only,
            "is_hedge_overlay": self.is_hedge_overlay,
        }


@dataclass(frozen=True)
class OrthogonalHedgeOverlay:
    """Minimal-L2 Center Book Orthogonal Hedge Overlay neutralizing net factor drift."""

    factor_names: tuple[str, ...]
    hedge_instruments: tuple[str, ...]
    factor_drift_before_usd: dict[str, Decimal]
    factor_drift_after_usd: dict[str, Decimal]
    drift_l2_before_usd: Decimal
    drift_l2_after_usd: Decimal
    drift_reduction_pct: Decimal
    hedge_notional_by_asset_usd: dict[str, Decimal]
    hedge_l2_norm_usd: Decimal
    hedge_gross_notional_usd: Decimal
    hedge_tickets: tuple[HedgeOverlayTicket, ...]
    pure_risk_reduction_verified: bool
    alpha_distortion_usd: Decimal = _ZERO

    def to_dict(self) -> dict[str, Any]:
        return {
            "factor_names": list(self.factor_names),
            "hedge_instruments": list(self.hedge_instruments),
            "factor_drift_before_usd": {k: _fmt_dec(v, _Q2) for k, v in sorted(self.factor_drift_before_usd.items())},
            "factor_drift_after_usd": {k: _fmt_dec(v, _Q2) for k, v in sorted(self.factor_drift_after_usd.items())},
            "drift_l2_before_usd": _fmt_dec(self.drift_l2_before_usd, _Q2),
            "drift_l2_after_usd": _fmt_dec(self.drift_l2_after_usd, _Q2),
            "drift_reduction_pct": _fmt_dec(self.drift_reduction_pct, _Q2),
            "hedge_notional_by_asset_usd": {
                k: _fmt_dec(v, _Q2) for k, v in sorted(self.hedge_notional_by_asset_usd.items())
            },
            "hedge_l2_norm_usd": _fmt_dec(self.hedge_l2_norm_usd, _Q2),
            "hedge_gross_notional_usd": _fmt_dec(self.hedge_gross_notional_usd, _Q2),
            "hedge_tickets": [t.to_dict() for t in self.hedge_tickets],
            "pure_risk_reduction_verified": self.pure_risk_reduction_verified,
            "alpha_distortion_usd": _fmt_dec(self.alpha_distortion_usd, _Q2),
        }


@dataclass(frozen=True)
class NettingFragilityReport:
    """Firm-wide Netting Fragility, Effective Rank & Crowding Shield output."""

    alert_level: str
    alert_reasons: tuple[str, ...]
    active_pods_count: int
    active_assets_count: int
    gross_exposure_usd: Decimal
    net_exposure_usd: Decimal
    gross_to_net_ratio: Decimal | None
    net_to_gross_ratio: Decimal
    netting_benefit_fraction: Decimal
    effective_rank: Decimal
    max_possible_rank: int
    normalized_effective_rank: Decimal
    top_factor_variance_share: Decimal
    eigenvalues: tuple[Decimal, ...]
    exposure_effective_rank: Decimal | None
    return_effective_rank: Decimal | None
    orthogonal_hedge_overlay: OrthogonalHedgeOverlay

    def to_dict(self) -> dict[str, Any]:
        return {
            "alert_level": self.alert_level,
            "alert_reasons": list(self.alert_reasons),
            "active_pods_count": self.active_pods_count,
            "active_assets_count": self.active_assets_count,
            "gross_exposure_usd": _fmt_dec(self.gross_exposure_usd, _Q2),
            "net_exposure_usd": _fmt_dec(self.net_exposure_usd, _Q2),
            "gross_to_net_ratio": (
                _fmt_dec(self.gross_to_net_ratio, _Q4) if self.gross_to_net_ratio is not None else None
            ),
            "net_to_gross_ratio": _fmt_dec(self.net_to_gross_ratio, _Q6),
            "netting_benefit_fraction": _fmt_dec(self.netting_benefit_fraction, _Q6),
            "effective_rank": _fmt_dec(self.effective_rank, _Q6),
            "max_possible_rank": self.max_possible_rank,
            "normalized_effective_rank": _fmt_dec(self.normalized_effective_rank, _Q6),
            "top_factor_variance_share": _fmt_dec(self.top_factor_variance_share, _Q6),
            "eigenvalues": [_fmt_dec(ev, _Q6) for ev in self.eigenvalues],
            "exposure_effective_rank": (
                _fmt_dec(self.exposure_effective_rank, _Q6) if self.exposure_effective_rank is not None else None
            ),
            "return_effective_rank": (
                _fmt_dec(self.return_effective_rank, _Q6) if self.return_effective_rank is not None else None
            ),
        }


class NettingFragilityMonitor:
    """Detects hidden-factor crowding collapse and computes minimal-L2 hedge overlays."""

    def __init__(self, config: NettingFragilityConfig | None = None) -> None:
        self.config = config or NettingFragilityConfig()

    def _exposure_gram_erank(
        self,
        pod_exposures: Mapping[str, Mapping[str, Decimal]],
    ) -> dict[str, Any] | None:
        clean_pods: list[tuple[str, dict[str, Decimal]]] = []
        all_assets: set[str] = set()
        for pod_id in sorted(pod_exposures.keys()):
            _sanitize_ident(pod_id, "pod_id")
            row_map: dict[str, Decimal] = {}
            for asset, val in pod_exposures[pod_id].items():
                a = _normalize_asset(asset)
                d = _dec(val, f"pod_exposures[{pod_id}][{asset}]")
                if d != _ZERO:
                    row_map[a] = d
                    all_assets.add(a)
            if row_map:
                clean_pods.append((pod_id, row_map))

        p_cnt = len(clean_pods)
        assets = sorted(all_assets)
        a_cnt = len(assets)
        if p_cnt < 2 or a_cnt == 0:
            return None

        with localcontext(_CALC_CTX):
            # Unit-normalize each active pod exposure vector so cosine Gram matrix has diag = 1
            unit_rows: list[list[Decimal]] = []
            for _, row_map in clean_pods:
                vec = [row_map.get(a, _ZERO) for a in assets]
                norm = sum((x * x for x in vec), _ZERO).sqrt()
                unit_rows.append([x / norm for x in vec])

            gram = [
                [
                    sum((unit_rows[i][k] * unit_rows[j][k] for k in range(a_cnt)), _ZERO)
                    for j in range(p_cnt)
                ]
                for i in range(p_cnt)
            ]
            return _effective_rank_from_psd(gram, max_possible_rank=min(p_cnt, a_cnt))

    def _return_corr_erank(
        self,
        pod_returns: Mapping[str, Sequence[Decimal | int | str | float]],
    ) -> dict[str, Any] | None:
        pods = sorted(pod_returns.keys())
        if len(pods) < 2:
            return None
        lengths: set[int] = set()
        parsed_series: list[list[Decimal]] = []
        for pod in pods:
            _sanitize_ident(pod, "pod_id")
            seq = pod_returns[pod]
            if not isinstance(seq, Sequence) or isinstance(seq, (str, bytes)):
                raise ValueError(f"pod_returns[{pod}] must be a numeric sequence")
            vals = [_dec(x, f"pod_returns[{pod}][{i}]") for i, x in enumerate(seq)]
            lengths.add(len(vals))
            parsed_series.append(vals)

        if len(lengths) != 1:
            raise ValueError("All pod return series must have identical length")
        t_len = next(iter(lengths))
        if t_len < 2:
            raise ValueError("pod_returns requires at least 2 observations per pod")

        with localcontext(_CALC_CTX):
            # Center & standardize non-flat series into exact correlation matrix
            std_series: list[list[Decimal]] = []
            t_dec = Decimal(t_len)
            for series in parsed_series:
                mean = sum(series, _ZERO) / t_dec
                centered = [x - mean for x in series]
                ss = sum((c * c for c in centered), _ZERO)
                if ss > _ZERO:
                    inv_norm = _ONE / ss.sqrt()
                    std_series.append([c * inv_norm for c in centered])

            p_active = len(std_series)
            if p_active < 2:
                return None

            corr = [
                [
                    _ONE
                    if i == j
                    else sum((std_series[i][t] * std_series[j][t] for t in range(t_len)), _ZERO)
                    for j in range(p_active)
                ]
                for i in range(p_active)
            ]
            return _effective_rank_from_psd(corr, max_possible_rank=min(p_active, t_len - 1))

    def compute_effective_rank(
        self,
        *,
        pod_exposures: Mapping[str, Mapping[str, Decimal | int | str | float]] | None = None,
        pod_returns: Mapping[str, Sequence[Decimal | int | str | float]] | None = None,
    ) -> dict[str, Any]:
        """Compute Shannon-entropy effective rank from pod exposures and/or pod returns."""
        exp_res = self._exposure_gram_erank(pod_exposures) if pod_exposures else None
        ret_res = self._return_corr_erank(pod_returns) if pod_returns else None

        # Conservative fail-closed selection: if both present, take the more crowded (lower normalized rank)
        if exp_res is not None and ret_res is not None:
            primary = (
                ret_res
                if ret_res["normalized_effective_rank"] <= exp_res["normalized_effective_rank"]
                else exp_res
            )
        elif ret_res is not None:
            primary = ret_res
        elif exp_res is not None:
            primary = exp_res
        else:
            primary = {
                "effective_rank": _ONE if (pod_exposures or pod_returns) else _ZERO,
                "max_possible_rank": 1 if (pod_exposures or pod_returns) else 0,
                "normalized_effective_rank": _ONE if (pod_exposures or pod_returns) else _ZERO,
                "shannon_entropy": _ZERO,
                "top_factor_variance_share": _ONE if (pod_exposures or pod_returns) else _ZERO,
                "eigenvalues": [],
            }

        return {
            **primary,
            "exposure_effective_rank": exp_res["effective_rank"] if exp_res is not None else None,
            "return_effective_rank": ret_res["effective_rank"] if ret_res is not None else None,
        }

    def compute_orthogonal_hedge_overlay(
        self,
        net_exposures_usd: Mapping[str, Decimal | int | str | float],
        factor_loadings: Mapping[str, Mapping[str, Decimal | int | str | float]] | None = None,
        *,
        hedge_instruments: Sequence[str] | None = None,
        max_hedge_notional_usd: Decimal | None = None,
        drift_deadband_usd: Decimal | None = None,
    ) -> OrthogonalHedgeOverlay:
        """Compute minimal-L2 Center Book Orthogonal Hedge Overlay to neutralize net factor drift."""
        deadband = (
            _nonneg_dec(drift_deadband_usd, "drift_deadband_usd")
            if drift_deadband_usd is not None
            else self.config.hedge_drift_deadband_usd
        )
        cap_per_asset = (
            _pos_dec(max_hedge_notional_usd, "max_hedge_notional_usd")
            if max_hedge_notional_usd is not None
            else self.config.max_hedge_notional_per_asset_usd
        )

        clean_net: dict[str, Decimal] = {}
        for a, v in net_exposures_usd.items():
            clean_net[_normalize_asset(a)] = _dec(v, f"net_exposures_usd[{a}]")

        raw_loadings = factor_loadings if factor_loadings is not None else DEFAULT_FACTOR_LOADINGS
        clean_loadings: dict[str, dict[str, Decimal]] = {}
        factor_set: set[str] = set()
        for asset, f_map in raw_loadings.items():
            na = _normalize_asset(asset)
            if not isinstance(f_map, Mapping):
                raise ValueError(f"factor_loadings[{asset}] must be a Mapping")
            inner: dict[str, Decimal] = {}
            for fn, beta in f_map.items():
                _check_forbidden_key(fn)
                clean_fn = _sanitize_ident(fn, "factor_name")
                inner[clean_fn] = _dec(beta, f"factor_loadings[{asset}][{fn}]")
                factor_set.add(clean_fn)
            clean_loadings[na] = inner

        # Ensure every exposed asset without explicit custom loadings falls back cleanly to defaults if available
        for a in clean_net:
            if a not in clean_loadings and a in DEFAULT_FACTOR_LOADINGS:
                clean_loadings[a] = dict(DEFAULT_FACTOR_LOADINGS[a])
                factor_set.update(DEFAULT_FACTOR_LOADINGS[a].keys())

        factor_names = tuple(sorted(factor_set))
        if hedge_instruments is not None:
            hedges = tuple(sorted({_normalize_asset(h) for h in hedge_instruments}))
        else:
            candidates = sorted(a for a in clean_loadings if a in clean_net or a in DEFAULT_FACTOR_LOADINGS)
            hedges = tuple(candidates)

        if not factor_names or not hedges:
            return OrthogonalHedgeOverlay(
                factor_names=factor_names,
                hedge_instruments=hedges,
                factor_drift_before_usd={f: _ZERO for f in factor_names},
                factor_drift_after_usd={f: _ZERO for f in factor_names},
                drift_l2_before_usd=_ZERO,
                drift_l2_after_usd=_ZERO,
                drift_reduction_pct=_ZERO,
                hedge_notional_by_asset_usd={h: _ZERO for h in hedges},
                hedge_l2_norm_usd=_ZERO,
                hedge_gross_notional_usd=_ZERO,
                hedge_tickets=(),
                pure_risk_reduction_verified=True,
                alpha_distortion_usd=_ZERO,
            )

        with localcontext(_CALC_CTX):
            # Current unintended net factor drift d = B e_net
            drift_before: list[Decimal] = []
            for f in factor_names:
                d_f = sum(
                    (clean_loadings.get(a, {}).get(f, _ZERO) * ntl for a, ntl in clean_net.items()),
                    _ZERO,
                )
                drift_before.append(d_f)

            # Excess drift beyond deadband (soft-threshold toward zero)
            drift_excess: list[Decimal] = []
            for d_f in drift_before:
                if abs(d_f) <= deadband:
                    drift_excess.append(_ZERO)
                elif d_f > _ZERO:
                    drift_excess.append(d_f - deadband)
                else:
                    drift_excess.append(d_f + deadband)

            b_h = [
                [clean_loadings.get(h, {}).get(f, _ZERO) for h in hedges]
                for f in factor_names
            ]

            h_vec = _solve_min_l2_moore_penrose(b_h, drift_excess)

            # Apply optional per-asset hedge notional cap + pure-risk-reduction line-search guard
            if cap_per_asset is not None:
                h_clipped = [
                    max(-cap_per_asset, min(cap_per_asset, val)) for val in h_vec
                ]
                # Verify clipped step strictly reduces L2 factor drift via exact optimal step theta in [0, 1]
                bh_vec = [
                    sum((b_h[f_i][m_i] * h_clipped[m_i] for m_i in range(len(hedges))), _ZERO)
                    for f_i in range(len(factor_names))
                ]
                denom = sum((x * x for x in bh_vec), _ZERO)
                if denom > _ZERO:
                    numer = -sum((drift_before[f_i] * bh_vec[f_i] for f_i in range(len(factor_names))), _ZERO)
                    theta = max(_ZERO, min(_ONE, numer / denom))
                    h_vec = [val * theta for val in h_clipped]
                else:
                    h_vec = [_ZERO for _ in hedges]

            drift_after = [
                drift_before[f_i]
                + sum((b_h[f_i][m_i] * h_vec[m_i] for m_i in range(len(hedges))), _ZERO)
                for f_i in range(len(factor_names))
            ]

            l2_before = sum((x * x for x in drift_before), _ZERO).sqrt()
            l2_after = sum((x * x for x in drift_after), _ZERO).sqrt()
            # Clean numerical dust below 1e-18
            if l2_after <= _D("1e-18"):
                l2_after = _ZERO
            drift_after = [_ZERO if abs(x) <= _D("1e-18") else x for x in drift_after]

            reduction_pct = (
                ((l2_before - l2_after) / l2_before * _HUNDRED)
                if l2_before > _ZERO
                else _ZERO
            )
            hedge_l2 = sum((x * x for x in h_vec), _ZERO).sqrt()
            hedge_gross = sum((abs(x) for x in h_vec), _ZERO)
            pure_rr = l2_after <= l2_before + _D("1e-15")

            tickets: list[HedgeOverlayTicket] = []
            hedge_map: dict[str, Decimal] = {}
            for h_asset, ntl in zip(hedges, h_vec):
                clean_val = _ZERO if abs(ntl) <= _D("1e-12") else ntl
                hedge_map[h_asset] = clean_val
                if abs(clean_val) >= _D("0.01"):
                    tickets.append(
                        HedgeOverlayTicket(
                            asset=h_asset,
                            side="BUY" if clean_val > _ZERO else "SELL",
                            signed_notional_usd=clean_val,
                            abs_notional_usd=abs(clean_val),
                        )
                    )

        return OrthogonalHedgeOverlay(
            factor_names=factor_names,
            hedge_instruments=hedges,
            factor_drift_before_usd=dict(zip(factor_names, drift_before)),
            factor_drift_after_usd=dict(zip(factor_names, drift_after)),
            drift_l2_before_usd=l2_before,
            drift_l2_after_usd=l2_after,
            drift_reduction_pct=reduction_pct,
            hedge_notional_by_asset_usd=hedge_map,
            hedge_l2_norm_usd=hedge_l2,
            hedge_gross_notional_usd=hedge_gross,
            hedge_tickets=tuple(tickets),
            pure_risk_reduction_verified=pure_rr,
            alpha_distortion_usd=_ZERO,
        )

    def evaluate(
        self,
        *,
        pod_exposures: Mapping[str, Mapping[str, Decimal | int | str | float]] | None = None,
        pod_returns: Mapping[str, Sequence[Decimal | int | str | float]] | None = None,
        factor_loadings: Mapping[str, Mapping[str, Decimal | int | str | float]] | None = None,
        hedge_instruments: Sequence[str] | None = None,
    ) -> NettingFragilityReport:
        """Evaluate firm-wide Netting Fragility, Effective Rank, Crowding Alert & Hedge Overlay."""
        clean_pod_exp: dict[str, dict[str, Decimal]] = {}
        asset_gross: dict[str, Decimal] = defaultdict(lambda: _ZERO)
        asset_net: dict[str, Decimal] = defaultdict(lambda: _ZERO)

        for pod_id, amap in (pod_exposures or {}).items():
            clean_pod = _sanitize_ident(pod_id, "pod_id")
            if not isinstance(amap, Mapping):
                raise ValueError(f"pod_exposures[{pod_id}] must be a Mapping")
            inner: dict[str, Decimal] = {}
            for asset, val in amap.items():
                a = _normalize_asset(asset)
                d = _dec(val, f"pod_exposures[{pod_id}][{asset}]")
                if d != _ZERO:
                    inner[a] = d
                    asset_gross[a] += abs(d)
                    asset_net[a] += d
            if inner:
                clean_pod_exp[clean_pod] = inner

        with localcontext(_CALC_CTX):
            gross_usd = sum(asset_gross.values(), _ZERO)
            net_usd = sum((abs(v) for v in asset_net.values()), _ZERO)
            if gross_usd == _ZERO:
                g2n: Decimal | None = _ONE
                n2g = _ONE
                netting_benefit = _ZERO
            elif net_usd == _ZERO:
                g2n = None  # Perfectly netted gross (infinite gross-to-net ratio)
                n2g = _ZERO
                netting_benefit = _ONE
            else:
                g2n = gross_usd / net_usd
                n2g = net_usd / gross_usd
                netting_benefit = _ONE - n2g

            rank_info = self.compute_effective_rank(
                pod_exposures=clean_pod_exp,
                pod_returns=pod_returns,
            )
            eff_rank: Decimal = rank_info["effective_rank"]
            max_rank: int = int(rank_info["max_possible_rank"])
            norm_rank: Decimal = rank_info["normalized_effective_rank"]
            top_share: Decimal = rank_info["top_factor_variance_share"]
            eigs: tuple[Decimal, ...] = tuple(rank_info["eigenvalues"])

            reasons: list[str] = []
            alert = ALERT_GREEN

            if max_rank >= 2:
                # Check critical NETTING_FRAGILITY_ALERT conditions
                if norm_rank <= self.config.alert_norm_erank_threshold:
                    alert = ALERT_NETTING_FRAGILITY
                    reasons.append(
                        f"EFFECTIVE_RANK_COLLAPSE: norm_erank={_fmt_dec(norm_rank, _Q4)} "
                        f"<= {_fmt_dec(self.config.alert_norm_erank_threshold, _Q4)}"
                    )
                if max_rank >= 3 and eff_rank <= self.config.alert_raw_erank_threshold:
                    alert = ALERT_NETTING_FRAGILITY
                    reasons.append(
                        f"SINGLE_FACTOR_CONVERGENCE: erank={_fmt_dec(eff_rank, _Q4)} "
                        f"<= {_fmt_dec(self.config.alert_raw_erank_threshold, _Q4)} (of max {max_rank})"
                    )
                if top_share >= self.config.alert_top_factor_share:
                    alert = ALERT_NETTING_FRAGILITY
                    reasons.append(
                        f"DOMINANT_HIDDEN_FACTOR: top_eigen_share={_fmt_dec(top_share * _HUNDRED, _Q2)}% "
                        f">= {_fmt_dec(self.config.alert_top_factor_share * _HUNDRED, _Q2)}%"
                    )
                high_g2n = (g2n is None and gross_usd > _ZERO) or (
                    g2n is not None and g2n >= self.config.alert_g2n_ratio
                )
                if high_g2n and (
                    norm_rank <= self.config.alert_g2n_with_erank_below
                    or top_share >= self.config.elevated_top_factor_share
                ):
                    alert = ALERT_NETTING_FRAGILITY
                    g2n_lbl = "INF" if g2n is None else _fmt_dec(g2n, _Q2)
                    reasons.append(
                        f"NETTING_FRAGILITY_LEVERAGE: gross_to_net={g2n_lbl}x with crowded factor base"
                    )

                # Check warning ELEVATED_CROWDING conditions if not already critical
                if alert == ALERT_GREEN:
                    if norm_rank <= self.config.elevated_norm_erank_threshold:
                        alert = ALERT_ELEVATED_CROWDING
                        reasons.append(
                            f"ELEVATED_RANK_COMPRESSION: norm_erank={_fmt_dec(norm_rank, _Q4)} "
                            f"<= {_fmt_dec(self.config.elevated_norm_erank_threshold, _Q4)}"
                        )
                    if top_share >= self.config.elevated_top_factor_share:
                        alert = ALERT_ELEVATED_CROWDING
                        reasons.append(
                            f"ELEVATED_TOP_FACTOR_SHARE: {_fmt_dec(top_share * _HUNDRED, _Q2)}% "
                            f">= {_fmt_dec(self.config.elevated_top_factor_share * _HUNDRED, _Q2)}%"
                        )
                    if (g2n is None and gross_usd > _ZERO) or (
                        g2n is not None and g2n >= self.config.elevated_g2n_ratio
                    ):
                        alert = ALERT_ELEVATED_CROWDING
                        g2n_lbl = "INF" if g2n is None else _fmt_dec(g2n, _Q2)
                        reasons.append(
                            f"HIGH_GROSS_TO_NET_RATIO: {g2n_lbl}x >= {_fmt_dec(self.config.elevated_g2n_ratio, _Q2)}x"
                        )

            if not reasons:
                reasons.append("ORTHOGONAL_MULTI_POD_HEALTHY")

        overlay = self.compute_orthogonal_hedge_overlay(
            asset_net,
            factor_loadings=factor_loadings,
            hedge_instruments=hedge_instruments,
        )

        return NettingFragilityReport(
            alert_level=alert,
            alert_reasons=tuple(reasons),
            active_pods_count=len(clean_pod_exp),
            active_assets_count=len(asset_gross),
            gross_exposure_usd=gross_usd,
            net_exposure_usd=net_usd,
            gross_to_net_ratio=g2n,
            net_to_gross_ratio=n2g,
            netting_benefit_fraction=netting_benefit,
            effective_rank=eff_rank,
            max_possible_rank=max_rank,
            normalized_effective_rank=norm_rank,
            top_factor_variance_share=top_share,
            eigenvalues=eigs,
            exposure_effective_rank=rank_info["exposure_effective_rank"],
            return_effective_rank=rank_info["return_effective_rank"],
            orthogonal_hedge_overlay=overlay,
        )


# ---------------------------------------------------------------------------
# Live state/paper/* Harvester + Deterministic Institutional Offline Fixture
# ---------------------------------------------------------------------------


def build_offline_fixture_desires(
    as_of_ms: int = DEFAULT_FIXTURE_AS_OF_MS,
) -> list[PodOrderDesire]:
    """Deterministic multi-pod APEX fixture spanning fast, medium, slow & risk-reduction pods."""
    _int_strict(as_of_ms, "as_of_ms", minimum=0, maximum=MAX_EPOCH_MS)
    return [
        # BTC: multi-pod opposing flow (fast O2 buys, carry_sameday & roc_reset sell -> strong crossing!)
        PodOrderDesire(
            pod_id="O2_liq_cascade",
            desk="liq_oracle",
            asset="BTC",
            delta_qty=_D("1.25"),
            mid_price=_D("95000"),
            venue="hyperliquid",
            signal_family="O2",
            expected_alpha_bps=_D("32"),
            ts_ms=as_of_ms,
        ),
        PodOrderDesire(
            pod_id="S3_session_drift",
            desk="session",
            asset="BTC",
            delta_qty=_D("0.75"),
            mid_price=_D("95000"),
            venue="hyperliquid",
            signal_family="S3",
            expected_alpha_bps=_D("18"),
            ts_ms=as_of_ms,
        ),
        PodOrderDesire(
            pod_id="carry_sameday",
            desk="carry",
            asset="BTC",
            delta_qty=_D("-1.10"),
            mid_price=_D("95000"),
            venue="hyperliquid",
            signal_family="carry_sameday",
            expected_alpha_bps=_D("12"),
            ts_ms=as_of_ms,
        ),
        PodOrderDesire(
            pod_id="roc_reset",
            desk="trend",
            asset="BTC",
            delta_qty=_D("-0.50"),
            mid_price=_D("95000"),
            venue="hyperliquid",
            signal_family="roc_reset",
            expected_alpha_bps=_D("22"),
            ts_ms=as_of_ms,
        ),
        # ETH: opposing flow between C243 squeeze and fast_hull / trend_vt
        PodOrderDesire(
            pod_id="C243_funding_squeeze",
            desk="carry",
            asset="ETH",
            delta_qty=_D("45.0"),
            mid_price=_D("3400"),
            venue="hyperliquid",
            signal_family="C243",
            expected_alpha_bps=_D("20"),
            ts_ms=as_of_ms,
        ),
        PodOrderDesire(
            pod_id="trend_vt",
            desk="trend",
            asset="ETH",
            delta_qty=_D("-30.0"),
            mid_price=_D("3400"),
            venue="hyperliquid",
            signal_family="trend_vt",
            expected_alpha_bps=_D("16"),
            ts_ms=as_of_ms,
        ),
        # SOL: H14 micro-speed buys vs asia_breakout sells + risk reduction close
        PodOrderDesire(
            pod_id="H14_mm_micro",
            desk="flow",
            asset="SOL",
            delta_qty=_D("600"),
            mid_price=_D("220"),
            venue="hyperliquid",
            signal_family="H14",
            expected_alpha_bps=_D("25"),
            ts_ms=as_of_ms,
        ),
        PodOrderDesire(
            pod_id="asia_breakout",
            desk="session",
            asset="SOL",
            delta_qty=_D("-450"),
            mid_price=_D("220"),
            venue="hyperliquid",
            signal_family="asia_breakout",
            expected_alpha_bps=_D("14"),
            ts_ms=as_of_ms,
        ),
        # HYPE: slow roc_reset buy (defers to cross window when net residual)
        PodOrderDesire(
            pod_id="roc_reset",
            desk="trend",
            asset="HYPE",
            delta_qty=_D("1800"),
            mid_price=_D("28"),
            venue="hyperliquid",
            signal_family="roc_reset",
            expected_alpha_bps=_D("18"),
            ts_ms=as_of_ms,
        ),
        PodOrderDesire(
            pod_id="frama_regime",
            desk="trend",
            asset="HYPE",
            delta_qty=_D("-600"),
            mid_price=_D("28"),
            venue="hyperliquid",
            signal_family="frama_regime",
            expected_alpha_bps=_D("12"),
            ts_ms=as_of_ms,
        ),
        # PAXG: slow multi-day roc_reset vs carry -> low-impact residual defers to cross window
        PodOrderDesire(
            pod_id="roc_reset_gold",
            desk="trend",
            asset="PAXG",
            delta_qty=_D("10.0"),
            mid_price=_D("2650"),
            venue="hyperliquid",
            signal_family="roc_reset",
            expected_alpha_bps=_D("16"),
            ts_ms=as_of_ms,
        ),
        PodOrderDesire(
            pod_id="R2_rate_arb",
            desk="rate",
            asset="PAXG",
            delta_qty=_D("-4.0"),
            mid_price=_D("2650"),
            venue="hyperliquid",
            signal_family="R2",
            expected_alpha_bps=_D("10"),
            ts_ms=as_of_ms,
        ),
        # xyz:NVDA: explicit risk-reduction order that must NEVER defer
        PodOrderDesire(
            pod_id="S1_overnight_session",
            desk="session",
            asset="xyz:NVDA",
            delta_qty=_D("-250"),
            mid_price=_D("140"),
            venue="hyperliquid",
            signal_family="S1",
            expected_alpha_bps=_D("10"),
            reduce_only=True,
            urgency_override="FLATTEN",
            current_qty=_D("250"),
            ts_ms=as_of_ms,
        ),
    ]


_SAFE_HARVEST_FILENAMES: frozenset[str] = frozenset({
    "book_state.json",
    "paper_book_state.json",
    "latest.json",
    "routing_plan.json",
    "desires.json",
    "targets.json",
})


def _extract_desires_from_book_json(
    book_name: str,
    raw: Mapping[str, Any],
    *,
    as_of_ms: int | None = None,
) -> tuple[list[PodOrderDesire], list[dict[str, str]]]:
    """Safely extract PodOrderDesire entries from an APEX state/paper/* JSON file."""
    desires: list[PodOrderDesire] = []
    skipped: list[dict[str, str]] = []

    def _try_add(candidate: Mapping[str, Any], default_pod: str, default_desk: str) -> None:
        try:
            for k in candidate:
                _check_forbidden_key(k)
            pod = str(candidate.get("pod_id") or candidate.get("vector") or candidate.get("sleeve") or default_pod)
            desk = str(candidate.get("desk") or default_desk)
            asset_raw = candidate.get("asset") or candidate.get("coin") or candidate.get("symbol")
            if not asset_raw:
                raise ValueError("missing asset/coin/symbol")
            mid_raw = (
                candidate.get("mid_price")
                or candidate.get("mark_px")
                or candidate.get("entry_fill_px")
                or candidate.get("price")
            )
            mid_px = _pos_dec(mid_raw, "mid_price")

            if candidate.get("delta_qty") is not None:
                d_qty = _dec(candidate["delta_qty"], "delta_qty")
            elif candidate.get("qty") is not None:
                q_abs = _nonneg_dec(candidate["qty"], "qty")
                side = str(candidate.get("side") or "long").strip().lower()
                d_qty = -q_abs if side in {"short", "sell", "-1"} else q_abs
            elif candidate.get("notional_usd") is not None:
                ntl = _nonneg_dec(candidate["notional_usd"], "notional_usd")
                side = str(candidate.get("side") or "long").strip().lower()
                with localcontext(_CALC_CTX):
                    q_abs = (ntl / mid_px).quantize(_Q8, rounding=ROUND_DOWN)
                d_qty = -q_abs if side in {"short", "sell", "-1"} else q_abs
            else:
                raise ValueError("missing delta_qty/qty/notional_usd")

            if d_qty == _ZERO:
                return

            venue = str(candidate.get("venue") or "hyperliquid")
            ro_raw = candidate.get("reduce_only", False)
            if not isinstance(ro_raw, bool):
                raise ValueError("reduce_only must be bool")
            desires.append(
                PodOrderDesire(
                    pod_id=pod,
                    desk=desk,
                    asset=str(asset_raw),
                    delta_qty=d_qty,
                    mid_price=mid_px,
                    venue=venue,
                    half_life_s=candidate.get("half_life_s"),
                    signal_family=candidate.get("signal_family") or candidate.get("vector"),
                    expected_alpha_bps=candidate.get("expected_alpha_bps", _D("15")),
                    reduce_only=ro_raw,
                    urgency_override=candidate.get("urgency_override"),
                    ts_ms=as_of_ms,
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            msg = str(exc)[:120]
            if _contains_secret_literal(msg):
                msg = "rejected_secret_or_malformed_entry"
            else:
                msg = _mask_eth_addresses(msg)
            skipped.append({"book": book_name, "reason": msg})

    # Pattern 1: explicit pod_desires / target_deltas
    for list_key in ("pod_desires", "target_deltas", "open_positions", "tickets"):
        seq = raw.get(list_key)
        if isinstance(seq, list):
            for entry in seq:
                if isinstance(entry, Mapping):
                    _try_add(entry, default_pod=book_name, default_desk="paper_book")

    # Pattern 2: carry_book sleeves.{sleeve_name}.positions.{coin}
    sleeves = raw.get("sleeves")
    if isinstance(sleeves, Mapping):
        for s_name, s_obj in sorted(sleeves.items()):
            if not isinstance(s_obj, Mapping):
                continue
            pos_map = s_obj.get("positions")
            if isinstance(pos_map, Mapping):
                for coin, p_obj in sorted(pos_map.items()):
                    if not isinstance(p_obj, Mapping):
                        continue
                    perp_q = p_obj.get("perp_qty")
                    mid_px = p_obj.get("mark_px") or p_obj.get("mid_px") or p_obj.get("mid")
                    if perp_q is not None and mid_px is not None:
                        _try_add(
                            {
                                "pod_id": f"{book_name}_{s_name}",
                                "desk": "carry",
                                "asset": coin,
                                "delta_qty": perp_q,
                                "mid_price": mid_px,
                                "signal_family": str(s_name),
                            },
                            default_pod=f"{book_name}_{s_name}",
                            default_desk="carry",
                        )

    return desires, skipped


def harvest_live_paper_book_report(
    state_dir: Path | str | None = None,
    *,
    as_of_ms: int | None = None,
    fallback_to_fixtures: bool = True,
) -> dict[str, Any]:
    """Read-only harvester for ``state/paper/*`` telemetry with deterministic offline fallback."""
    if as_of_ms is not None:
        _int_strict(as_of_ms, "as_of_ms", minimum=0, maximum=MAX_EPOCH_MS)

    harvested: list[PodOrderDesire] = []
    books_harvested: list[str] = []
    skipped: list[dict[str, str]] = []

    if state_dir is not None:
        base = Path(state_dir).resolve()
        # Allow passing either repo root (containing state/paper) or state/paper directly
        candidate_dir = (base / "state" / "paper") if (base / "state" / "paper").is_dir() else base
        if candidate_dir.is_dir() and not candidate_dir.is_symlink():
            for child in sorted(candidate_dir.iterdir()):
                if child.is_symlink():
                    continue
                if child.is_dir():
                    book_label = _sanitize_ident(child.name, "book_name") if _IDENT_RE.fullmatch(child.name) else "paper_book"
                    book_found_any = False
                    for fname in sorted(_SAFE_HARVEST_FILENAMES):
                        fp = child / fname
                        if not fp.is_file() or fp.is_symlink():
                            continue
                        try:
                            resolved_fp = fp.resolve()
                            resolved_fp.relative_to(candidate_dir.resolve())
                        except ValueError:
                            skipped.append({"book": book_label, "reason": "path_escape_blocked"})
                            continue
                        try:
                            raw = json.loads(fp.read_text(encoding="utf-8"))
                        except (OSError, ValueError) as exc:
                            skipped.append({"book": book_label, "reason": f"json_error: {type(exc).__name__}"})
                            continue
                        if not isinstance(raw, Mapping):
                            skipped.append({"book": book_label, "reason": "root_not_mapping"})
                            continue
                        sub_desires, sub_skipped = _extract_desires_from_book_json(
                            book_label, raw, as_of_ms=as_of_ms
                        )
                        if sub_desires:
                            harvested.extend(sub_desires)
                            book_found_any = True
                        skipped.extend(sub_skipped)
                    if book_found_any:
                        books_harvested.append(book_label)
                elif child.is_file() and child.name in _SAFE_HARVEST_FILENAMES:
                    book_label = child.stem
                    try:
                        raw = json.loads(child.read_text(encoding="utf-8"))
                        if isinstance(raw, Mapping):
                            sub_desires, sub_skipped = _extract_desires_from_book_json(
                                book_label, raw, as_of_ms=as_of_ms
                            )
                            if sub_desires:
                                harvested.extend(sub_desires)
                                books_harvested.append(book_label)
                            skipped.extend(sub_skipped)
                    except (OSError, ValueError) as exc:
                        skipped.append({"book": book_label, "reason": f"json_error: {type(exc).__name__}"})

    if harvested:
        return {
            "data_source": "LIVE_PAPER_STATE",
            "books_harvested": sorted(set(books_harvested)),
            "desires": harvested,
            "skipped_inputs": skipped,
        }

    if fallback_to_fixtures:
        fixture_ms = as_of_ms if as_of_ms is not None else DEFAULT_FIXTURE_AS_OF_MS
        return {
            "data_source": "OFFLINE_FIXTURE",
            "books_harvested": ["offline_fixture_multi_pod"],
            "desires": build_offline_fixture_desires(as_of_ms=fixture_ms),
            "skipped_inputs": skipped,
        }

    return {
        "data_source": "EMPTY",
        "books_harvested": [],
        "desires": [],
        "skipped_inputs": skipped,
    }


def harvest_live_paper_book_desires(
    state_dir: Path | str | None = None,
    *,
    as_of_ms: int | None = None,
    fallback_to_fixtures: bool = True,
) -> list[PodOrderDesire]:
    """Safely read live ``state/paper/*`` telemetry into ``PodOrderDesire`` records.

    Falls back to deterministic offline institutional fixtures when ``state_dir`` is
    absent or has no active paper-book desires (unless ``fallback_to_fixtures=False``).
    """
    report = harvest_live_paper_book_report(
        state_dir,
        as_of_ms=as_of_ms,
        fallback_to_fixtures=fallback_to_fixtures,
    )
    return list(report["desires"])


# ---------------------------------------------------------------------------
# Canonical Control Center v21.12.0 Snapshot API
# ---------------------------------------------------------------------------


def build_center_book_snapshot(
    state_dir: Path | str | None = None,
    pod_desires: Sequence[PodOrderDesire | Mapping[str, Any]] | None = None,
    *,
    pod_returns: Mapping[str, Sequence[Decimal | int | str | float]] | None = None,
    factor_loadings: Mapping[str, Mapping[str, Decimal | int | str | float]] | None = None,
    hedge_instruments: Sequence[str] | None = None,
    cost_model: VenueCostModel | None = None,
    scheduler_config: UrgencySchedulerConfig | None = None,
    fragility_config: NettingFragilityConfig | None = None,
    as_of_ms: int | None = None,
    max_age_ms: int | None = None,
) -> dict[str, Any]:
    """Build deterministic, viewer-safe, secret-free canonical snapshot for Control Center v21.12.0."""
    eval_ms = (
        _int_strict(as_of_ms, "as_of_ms", minimum=0, maximum=MAX_EPOCH_MS)
        if as_of_ms is not None
        else DEFAULT_FIXTURE_AS_OF_MS
    )

    rejected_inputs: list[dict[str, str]] = []
    books_harvested: list[str] = []

    if pod_desires is not None:
        data_source = "CALLER_SUPPLIED"
        active_desires = [_coerce_desire(d) for d in pod_desires]
        books_harvested = ["caller_supplied"]
    else:
        harvest = harvest_live_paper_book_report(
            state_dir,
            as_of_ms=eval_ms,
            fallback_to_fixtures=True,
        )
        data_source = str(harvest["data_source"])
        active_desires = list(harvest["desires"])
        books_harvested = list(harvest["books_harvested"])
        rejected_inputs.extend(harvest["skipped_inputs"])

    cm = cost_model or VenueCostModel()
    cross_engine = CenterBookCrossEngine(cost_model=cm)
    cross_res = cross_engine.net_and_cross(
        active_desires,
        now_ms=eval_ms,
        max_age_ms=max_age_ms,
    )

    scheduler = AlphaDecayUrgencyScheduler(config=scheduler_config, cost_model=cm)
    scheduled_residuals = scheduler.schedule_residual_orders(cross_res.external_residual_orders)

    # Build pod -> asset signed USD exposure matrix from active desires for fragility monitoring
    pod_exp_map: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(lambda: _ZERO))
    desks_seen: set[str] = set()
    for d in active_desires:
        if d.delta_qty == _ZERO:
            continue
        desks_seen.add(d.desk)
        with localcontext(_CALC_CTX):
            pod_exp_map[d.pod_id][d.asset] += d.delta_qty * d.mid_price

    fragility_monitor = NettingFragilityMonitor(config=fragility_config)
    fragility_report = fragility_monitor.evaluate(
        pod_exposures={p: dict(amap) for p, amap in pod_exp_map.items()},
        pod_returns=pod_returns,
        factor_loadings=factor_loadings,
        hedge_instruments=hedge_instruments,
    )

    route_counts = {r: 0 for r in VALID_URGENCY_ROUTES}
    rr_bypass_count = 0
    for s in scheduled_residuals:
        route_counts[s.route] = route_counts.get(s.route, 0) + 1
        if s.bypassed_deferral:
            rr_bypass_count += 1

    overlay = fragility_report.orthogonal_hedge_overlay

    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "control_center_target": CONTROL_CENTER_TARGET,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "three_plane_isolated": THREE_PLANE_ISOLATED,
        "viewer_safe": True,
        "as_of_ms": eval_ms,
        "data_source": data_source,
        "books_harvested": books_harvested,
        "summary": {
            "pods_count": len(pod_exp_map),
            "desks_count": len(desks_seen),
            "assets_count": len(cross_res.asset_summaries),
            "orders_count": len(active_desires),
            "internal_matches_count": len(cross_res.internal_cross_ledger),
            "external_residual_orders_count": len(scheduled_residuals),
            "gross_desired_notional_usd": _fmt_dec(cross_res.gross_desired_notional_usd, _Q2),
            "internally_matched_notional_usd": _fmt_dec(cross_res.internally_matched_notional_usd, _Q2),
            "internally_crossed_notional_usd": _fmt_dec(cross_res.internally_crossed_notional_usd, _Q2),
            "net_external_residual_notional_usd": _fmt_dec(cross_res.net_external_residual_notional_usd, _Q2),
            "crossing_efficiency_ratio": _fmt_dec(cross_res.crossing_efficiency_ratio, _Q6),
            "crossing_efficiency_pct": _fmt_dec(cross_res.crossing_efficiency_ratio * _HUNDRED, _Q2),
            "savings_fee_usd": _fmt_dec(cross_res.savings_fee_usd, _Q4),
            "savings_spread_usd": _fmt_dec(cross_res.savings_spread_usd, _Q4),
            "savings_impact_usd": _fmt_dec(cross_res.savings_impact_usd, _Q4),
            "savings_total_usd": _fmt_dec(cross_res.savings_total_usd, _Q4),
            "savings_bps_gross": _fmt_dec(cross_res.savings_bps_gross, _Q2),
            "savings_bps_crossed": _fmt_dec(cross_res.savings_bps_crossed, _Q2),
            "qty_conservation_max_error": _fmt_dec(cross_res.qty_conservation_max_error),
            "notional_conservation_max_error_usd": _fmt_dec(cross_res.notional_conservation_max_error_usd),
            "urgency_route_counts": route_counts,
            "risk_reduction_bypass_count": rr_bypass_count,
            "crowding_alert": fragility_report.alert_level,
            "gross_to_net_ratio": (
                _fmt_dec(fragility_report.gross_to_net_ratio, _Q4)
                if fragility_report.gross_to_net_ratio is not None
                else None
            ),
            "effective_rank": _fmt_dec(fragility_report.effective_rank, _Q6),
            "normalized_effective_rank": _fmt_dec(fragility_report.normalized_effective_rank, _Q6),
            "top_factor_variance_share": _fmt_dec(fragility_report.top_factor_variance_share, _Q6),
            "hedge_overlay_total_notional_usd": _fmt_dec(overlay.hedge_gross_notional_usd, _Q2),
            "factor_drift_l2_before_usd": _fmt_dec(overlay.drift_l2_before_usd, _Q2),
            "factor_drift_l2_after_usd": _fmt_dec(overlay.drift_l2_after_usd, _Q2),
            "factor_drift_reduction_pct": _fmt_dec(overlay.drift_reduction_pct, _Q2),
        },
        "asset_netting": [a.to_dict() for a in cross_res.asset_summaries],
        "internal_cross_ledger": [m.to_dict() for m in cross_res.internal_cross_ledger],
        "pod_attribution": [p.to_dict() for p in cross_res.pod_attributions],
        "external_residual_orders": [s.to_dict() for s in scheduled_residuals],
        "netting_fragility": fragility_report.to_dict(),
        "orthogonal_hedge_overlay": overlay.to_dict(),
        "rejected_inputs": rejected_inputs,
    }

    sanitized = _sanitize_viewer_obj(payload)
    sanitized["snapshot_sha256"] = _sha256_payload(sanitized)
    return sanitized


# ---------------------------------------------------------------------------
# Atomic CLI (offline / paper-shadow only)
# ---------------------------------------------------------------------------


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.center_book_netter_engine",
        description="APEX Wave 31-B Center Book Internal Crossing & Netting Fragility Engine (PAPER_SHADOW_ONLY).",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="Optional state/paper directory to harvest read-only desires from.",
    )
    parser.add_argument(
        "--offline-sample",
        action="store_true",
        help="Run using deterministic offline institutional multi-pod fixture.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Optional path to atomically write canonical JSON snapshot.",
    )
    args = parser.parse_args(argv)

    state_arg = None if args.offline_sample else args.state_dir
    snap = build_center_book_snapshot(state_dir=state_arg)
    if args.out is not None:
        _write_json_atomic(args.out, snap)
    else:
        print(json.dumps(snap, indent=2, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
