"""Wave 40-H (Pure Lane A): Pillar P12 Meme Desk M7-M10 Expansion + Live H1/H2 Shield Engine.

Offline, paper-shadow-only, exact-Decimal research & decision engine implementing
``docs/APEX_MASTER_STRATEGY.md`` Sections 2B, 14 (M7-M10), and 14B (H1/H2/H13):

  - **M7 Multi-Launchpad Block-0 Sniper** (``Pump.fun``, ``Raydium LaunchLab``,
    ``Moonshot``, ``Believe/Meteora DBC``, plus extended cross-chain launchpads):
    scores bonding-curve / migration dynamics, real non-bundled buyer count,
    liquidity-lock & authority status, creator wallet reputation, and Jito/priority
    tip cost vs expected capture in bps, with live ``H1`` wash-volume & ``H2``
    bundler-overhang (>25% strict threshold + short-cover) vetoes wired directly
    from ``apex.detective_file_h1_h16_engine`` (refusing longs and flipping
    perp-listed fakes to ``M5``/``H1``/``H2`` short candidates).
  - **M8 CEX-Listing Announcement Sniper** (``Upbit KRW``, ``Binance Spot/Perp``,
    ``Coinbase``, ``OKX``, ``Bybit``): pure causal event-latency scorer evaluating
    official listing announcement timestamps vs venue liquidity depth, observed
    perp/DEX spread jump, Upbit KRW kimchi multiplier (``H13``), optimal
    chase-vs-fade cutoff window in seconds (refusing chase past peak slippage
    threshold), and realistic fee/impact net edge in bps.
  - **M9 KOL / Smart-Wallet Copy with Anti-Exit-Liquidity Guard**: scores tracked
    wallets by historical realized alpha net of copy lag & slippage, enforces
    creator-side funding-link & ``H1`` shared-funder vetoes plus prior
    dump-on-followers detection, sizes safely relative to real pool depth, and
    enforces an unblocked automatic front-exit trigger when the copied wallet
    begins offloading.
  - **M10 Team / Investor Unlock & On-Chain Thermal Short Engine**: consumes
    unlock calendar schedules (local ``data/unlocks/*.parquet`` via ``.git``
    pointer / ``APEX_DATA_DIR`` override, development-only sealed before
    2025-01-01, plus generic event inputs) and ``G2`` on-chain thermal inflows
    (team/VC wallet -> CEX deposit spikes via ``apex.ground_truth.thermal_and_onchain``),
    sizing short entries strictly against contemporaneous HL perp depth &
    borrow/funding cost, with explicit pre-unlock lead and placebo windows.

Hard Invariants (Hard Lines 1-5)
--------------------------------
* ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``,
  ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``, ``MEME_DESK_LIVE_ARMED = False``.
* Zero ``apex.live`` imports, zero network I/O, zero key/signing reads, zero orders.
* Exact ``decimal.Decimal`` arithmetic inside an isolated ``localcontext``; zero
  floats anywhere on the wire; fail closed on ``float``, ``bool``, ``NaN``, ``Inf``,
  future timestamps, stale telemetry, and Drift protocol references.
* Risk reductions (``reduce_only``, ``HALT``, ``FLATTEN``, ``COVER_INTO_DUMP``,
  ``FRONT_EXIT_COPIED_WALLET_OFFLOAD``) are never blocked.
* Viewer-safe output: no external URLs, no unmasked ``0x`` addresses, no credential
  patterns, and no OS host paths anywhere in sealed snapshots.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import random
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import (
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DecimalException,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import apex.meme_desk as _meme_desk
from apex import detective_file_h1_h16_engine as _detective
from apex.ground_truth import thermal_and_onchain as _ground_truth
from apex.meme_desk.sniper_engine import w33_is_drift_reference

# ---------------------------------------------------------------------------
# Constitutional safety flags, schema & constants
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
MEME_DESK_LIVE_ARMED: bool = False
SCHEMA: str = "apex.meme_m7_m10_expansion.v1"
WAVE: str = "40-H"
PILLAR: str = "P12"

MODULE_IDS: Tuple[str, ...] = ("M7", "M8", "M9", "M10")

D = Decimal
ZERO = D("0")
ONE = D("1")
TWO = D("2")
HUNDRED = D("100")
BPS = D("10000")
Q2 = D("0.01")
Q4 = D("0.0001")
Q6 = D("0.000001")

SEC_MS: int = 1_000
MIN_MS: int = 60_000
HOUR_MS: int = 3_600_000
DAY_MS: int = 86_400_000
MAX_EPOCH_MS: int = 253_402_300_799_999

# Sealed development cutoff matching Wave 40-A / 40-B (holdout 2025-01-01+ never peeked)
DEVELOPMENT_START_MS: int = 1_640_995_200_000  # 2022-01-01T00:00:00Z
DEVELOPMENT_END_MS: int = 1_735_689_600_000    # 2025-01-01T00:00:00Z exclusive

CALC_CTX = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

# Risk-reduction actions that are NEVER blocked
RISK_REDUCTION_ACTIONS = frozenset({
    "HALT",
    "FLATTEN",
    "REDUCE",
    "REDUCE_ONLY",
    "CLOSE",
    "EMERGENCY_CLOSE",
    "DELEVER",
    "CUT",
    "COVER_SHORT_INTO_DUMP",
    "FRONT_EXIT_COPIED_WALLET_OFFLOAD",
})

# H1 / H2 shield thresholds (aligned with Master Strategy §14B & Wave 40-H mandate)
H1_VETO_SCORE_THRESHOLD: Decimal = D("60")
H1_SHORT_SCORE_THRESHOLD: Decimal = D("75")
H1_SHARED_FUNDER_COMPONENT_VETO: Decimal = D("0.5")  # >= 30% buyers sharing one funder
H2_BUNDLER_VETO_PCT: Decimal = D("25")               # strictly > 25% bundled supply vetoes long
H2_COVER_OVERHANG_PCT: Decimal = D("5")
H2_COVER_VELOCITY_PCT_PER_HR: Decimal = D("8")

# M7 Multi-Launchpad profiles (4 primary Solana launchpads + extended multi-chain coverage)
M7_PRIMARY_LAUNCHPADS: Tuple[str, ...] = (
    "pump.fun",
    "raydium_launchlab",
    "moonshot",
    "believe_meteora_dbc",
)
M7_LAUNCHPAD_PROFILES: Dict[str, Dict[str, Any]] = {
    "pump.fun": {
        "chain": "solana",
        "migration_venue": "pumpswap",
        "fee_side_bp": D("100"),
        "target_curve_sol": D("85"),
        "min_real_buyers": 15,
        "min_creator_rep": D("60"),
    },
    "raydium_launchlab": {
        "chain": "solana",
        "migration_venue": "raydium_cpmm",
        "fee_side_bp": D("100"),
        "target_curve_sol": D("85"),
        "min_real_buyers": 15,
        "min_creator_rep": D("60"),
    },
    "moonshot": {
        "chain": "solana",
        "migration_venue": "meteora_damm",
        "fee_side_bp": D("100"),
        "target_curve_sol": D("432"),
        "min_real_buyers": 15,
        "min_creator_rep": D("60"),
    },
    "believe_meteora_dbc": {
        "chain": "solana",
        "migration_venue": "meteora_dbc",
        "fee_side_bp": D("100"),
        "target_curve_sol": D("85"),
        "min_real_buyers": 15,
        "min_creator_rep": D("60"),
    },
    "letsbonk": {
        "chain": "solana",
        "migration_venue": "raydium_launchlab",
        "fee_side_bp": D("100"),
        "target_curve_sol": D("85"),
        "min_real_buyers": 15,
        "min_creator_rep": D("60"),
    },
    "zora": {
        "chain": "base",
        "migration_venue": "uniswap_v4",
        "fee_side_bp": D("100"),
        "target_curve_sol": D("0"),
        "min_real_buyers": 15,
        "min_creator_rep": D("60"),
    },
    "clanker": {
        "chain": "base",
        "migration_venue": "uniswap_v3",
        "fee_side_bp": D("100"),
        "target_curve_sol": D("0"),
        "min_real_buyers": 15,
        "min_creator_rep": D("60"),
    },
    "four.meme": {
        "chain": "bsc",
        "migration_venue": "pancakeswap",
        "fee_side_bp": D("100"),
        "target_curve_sol": D("0"),
        "min_real_buyers": 15,
        "min_creator_rep": D("60"),
    },
}
_M7_LAUNCHPAD_ALIASES: Dict[str, str] = {
    "pump": "pump.fun",
    "pumpfun": "pump.fun",
    "pump.fun": "pump.fun",
    "raydium_launchlab": "raydium_launchlab",
    "raydium launchlab": "raydium_launchlab",
    "raydium-launchlab": "raydium_launchlab",
    "launchlab": "raydium_launchlab",
    "moonshot": "moonshot",
    "believe": "believe_meteora_dbc",
    "meteora_dbc": "believe_meteora_dbc",
    "meteora dbc": "believe_meteora_dbc",
    "believe/meteora dbc": "believe_meteora_dbc",
    "believe_meteora_dbc": "believe_meteora_dbc",
    "believe-meteora-dbc": "believe_meteora_dbc",
    "dbc": "believe_meteora_dbc",
    "bonk.fun": "letsbonk",
    "letsbonk": "letsbonk",
    "zora.co": "zora",
    "zora": "zora",
    "clanker": "clanker",
    "four.meme": "four.meme",
}

# M8 CEX-Listing Sniper profiles (assumed prior benchmarks pending live announcement tape)
M8_CEX_PROFILES: Dict[str, Dict[str, Decimal]] = {
    "upbit_krw": {
        "base_pop_bp": D("1800"),
        "optimal_chase_cutoff_s": D("45"),
        "decay_half_life_s": D("90"),
        "peak_slippage_threshold_bp": D("1200"),
        "fade_overextension_mult": D("1.20"),
        "fade_capture_frac": D("0.35"),
    },
    "binance_spot": {
        "base_pop_bp": D("1200"),
        "optimal_chase_cutoff_s": D("30"),
        "decay_half_life_s": D("60"),
        "peak_slippage_threshold_bp": D("900"),
        "fade_overextension_mult": D("1.20"),
        "fade_capture_frac": D("0.35"),
    },
    "binance_perp": {
        "base_pop_bp": D("750"),
        "optimal_chase_cutoff_s": D("25"),
        "decay_half_life_s": D("50"),
        "peak_slippage_threshold_bp": D("550"),
        "fade_overextension_mult": D("1.20"),
        "fade_capture_frac": D("0.30"),
    },
    "coinbase": {
        "base_pop_bp": D("650"),
        "optimal_chase_cutoff_s": D("40"),
        "decay_half_life_s": D("75"),
        "peak_slippage_threshold_bp": D("500"),
        "fade_overextension_mult": D("1.20"),
        "fade_capture_frac": D("0.30"),
    },
    "okx": {
        "base_pop_bp": D("500"),
        "optimal_chase_cutoff_s": D("30"),
        "decay_half_life_s": D("60"),
        "peak_slippage_threshold_bp": D("400"),
        "fade_overextension_mult": D("1.20"),
        "fade_capture_frac": D("0.30"),
    },
    "bybit": {
        "base_pop_bp": D("450"),
        "optimal_chase_cutoff_s": D("30"),
        "decay_half_life_s": D("60"),
        "peak_slippage_threshold_bp": D("350"),
        "fade_overextension_mult": D("1.20"),
        "fade_capture_frac": D("0.30"),
    },
}
_M8_CEX_ALIASES: Dict[str, str] = {
    "upbit": "upbit_krw",
    "upbit krw": "upbit_krw",
    "upbit_krw": "upbit_krw",
    "upbit-krw": "upbit_krw",
    "binance": "binance_spot",
    "binance spot": "binance_spot",
    "binance_spot": "binance_spot",
    "binance-spot": "binance_spot",
    "binance perp": "binance_perp",
    "binance_perp": "binance_perp",
    "binance-perp": "binance_perp",
    "binance_futures": "binance_perp",
    "coinbase": "coinbase",
    "coinbase_spot": "coinbase",
    "okx": "okx",
    "bybit": "bybit",
}

# Hyperliquid base-tier fees (docs/GROUND_TRUTH.md §1.1)
HL_MAKER_FEE_BP: Decimal = D("1.5")
HL_TAKER_FEE_BP: Decimal = D("4.5")
HL_ALT_SLIPPAGE_SIDE_BP: Decimal = D("6.0")

# M10 defaults (aligned with copy_grad_rot.py W33_G2_* & Master Strategy §14)
M10_DEFAULT_G2_CFG = _ground_truth.G2OnChainConfig(
    unlock_min_inflow_usd=D("250000"),
    unlock_min_vol_ratio=D("0.05"),
    unlock_near_hours=D("72"),
    unlock_min_supply_pct=D("0.01"),
    unlock_max_age_ms=DAY_MS,
)
M10_DEFAULT_PLACEBO_SHIFT_DAYS: int = 37
M10_DEFAULT_MIN_DEPTH_USD: Decimal = D("50000")
M10_DEFAULT_MAX_DEPTH_PARTICIPATION: Decimal = D("0.08")
M10_DEFAULT_MAX_CARRY_COST_BP: Decimal = D("150")
M10_DEFAULT_MIN_NET_EDGE_BP: Decimal = D("40")

# Viewer-safety regexes (mirrors Wave 40-B strict zero-trust redaction)
_URL_RE = re.compile(r"""(?:https?|wss?|ftp)://[^\s<>"'`\\)\]}]+""", re.IGNORECASE)
_HEX64_RE = re.compile(r"\b0x[0-9a-fA-F]{64}\b")
_EVM_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]{40}\b")
_PEM_RE = re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE KEY-----")
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE)
_API_TOKEN_RE = re.compile(
    r"(?:\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b|\bgh[pousr]_[A-Za-z0-9]{16,}\b|\bAKIA[0-9A-Z]{16}\b)"
)
_WIN_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])[A-Za-z]:(?:\\\\|\\|/)[^\s"'<>|]+""")
_UNC_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])\\\\[A-Za-z0-9._-]+\\[^\s"'<>|]+""")
_UNIX_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_/])/(?:Users|home|root|var|tmp|etc|opt|srv|mnt)/[^\s"'<>|]+""")
_SYMBOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._-]{0,31}$")
_FORBIDDEN_STATE_PARTS = frozenset({"mainnet", "testnet", ".git"})


class MemeExpansionError(ValueError):
    """Fail-closed validation or causality error for Wave 40-H Meme Desk expansion."""


# ---------------------------------------------------------------------------
# Strict Decimal, timestamp, viewer-safety & canonical JSON helpers
# ---------------------------------------------------------------------------
def _assert_disarmed() -> None:
    if (
        _meme_desk.MEME_DESK_LIVE_ARMED is not False
        or _meme_desk.PAPER_SHADOW_ONLY is not True
        or _meme_desk.LIVE_ORDER_CAPABLE is not False
        or PAPER_SHADOW_ONLY is not True
        or LIVE_ORDER_CAPABLE is not False
        or MEME_DESK_LIVE_ARMED is not False
    ):
        raise RuntimeError("MEME_DESK_ARMED_REFUSED: Wave 40-H runs disarmed paper-shadow only")


def _d(
    value: Any,
    name: str = "value",
    *,
    minimum: Optional[Decimal] = None,
    maximum: Optional[Decimal] = None,
) -> Decimal:
    """Strict finite Decimal parser. Rejects float, bool, None, NaN, Inf, non-numeric strings."""
    if isinstance(value, bool) or value is None or isinstance(value, float):
        raise MemeExpansionError(f"{name}: bool/None/float rejected; exact Decimal/int/str required")
    if isinstance(value, Decimal):
        out = value
    elif isinstance(value, int):
        out = Decimal(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise MemeExpansionError(f"{name}: empty numeric string")
        try:
            out = Decimal(stripped)
        except InvalidOperation as exc:
            raise MemeExpansionError(f"{name}: invalid decimal string {value!r}") from exc
    else:
        raise MemeExpansionError(f"{name}: unsupported type {type(value).__name__}")
    if not out.is_finite():
        raise MemeExpansionError(f"{name}: non-finite value rejected (NaN/Inf)")
    if out != ZERO and abs(out.adjusted()) > 24:
        raise MemeExpansionError(f"{name}: magnitude out of supported fixed-point bounds")
    if out == ZERO:
        out = ZERO
    if minimum is not None and out < minimum:
        raise MemeExpansionError(f"{name}: {out} < minimum {minimum}")
    if maximum is not None and out > maximum:
        raise MemeExpansionError(f"{name}: {out} > maximum {maximum}")
    return out


def _pos(value: Any, name: str) -> Decimal:
    out = _d(value, name, minimum=ZERO)
    if out <= ZERO:
        raise MemeExpansionError(f"{name}: must be strictly positive")
    return out


def _nonneg(value: Any, name: str) -> Decimal:
    return _d(value, name, minimum=ZERO)


def _unit(value: Any, name: str) -> Decimal:
    return _d(value, name, minimum=ZERO, maximum=ONE)


def _pct(value: Any, name: str) -> Decimal:
    return _d(value, name, minimum=ZERO, maximum=HUNDRED)


def _strict_int(
    value: Any,
    name: str,
    *,
    minimum: int = 0,
    maximum: Optional[int] = None,
) -> int:
    if type(value) is not int:
        raise MemeExpansionError(f"{name}: must be exact int (got {type(value).__name__})")
    if value < minimum:
        raise MemeExpansionError(f"{name}: {value} < minimum {minimum}")
    if maximum is not None and value > maximum:
        raise MemeExpansionError(f"{name}: {value} > maximum {maximum}")
    return value


def _timestamp_ms(value: Any, name: str = "timestamp_ms") -> int:
    return _strict_int(value, name, minimum=0, maximum=MAX_EPOCH_MS)


def _strict_bool(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise MemeExpansionError(f"{name}: must be strict bool (got {type(value).__name__})")
    return value


def _strict_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise MemeExpansionError(f"{name}: must be a non-empty string")
    return value.strip()


def _validate_symbol(value: Any, name: str = "asset") -> str:
    s = _strict_str(value, name)
    if not _SYMBOL_RE.fullmatch(s):
        raise MemeExpansionError(f"{name}: invalid symbol {value!r}")
    return s.upper()


def _check_freshness(observed_ms: Any, now_ms: int, max_age_ms: int, label: str = "telemetry") -> int:
    ts = _timestamp_ms(observed_ms, f"{label}_observed_ms")
    cap = _strict_int(max_age_ms, "max_age_ms", minimum=0)
    age = now_ms - ts
    if age < 0:
        raise MemeExpansionError(f"{label}: future observation {ts} > now_ms {now_ms}")
    if age > cap:
        raise MemeExpansionError(f"{label}: stale observation age_ms={age} > max_age_ms={cap}")
    return ts


def _clip(value: Decimal, lo: Decimal = ZERO, hi: Decimal = ONE) -> Decimal:
    return max(lo, min(hi, value))


def _q(value: Decimal, quant: Decimal = Q4) -> Decimal:
    with localcontext(CALC_CTX):
        out = value.quantize(quant, rounding=ROUND_HALF_EVEN)
        return ZERO if out == ZERO else out


def _dec_str(value: Decimal) -> str:
    if not value.is_finite():
        raise MemeExpansionError("non-finite Decimal on wire")
    if value == ZERO:
        return "0"
    with localcontext(CALC_CTX):
        text = format(value.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _dec_exp_neg(x: Decimal) -> Decimal:
    if x <= ZERO:
        return ONE
    if x > D("50"):
        return ZERO
    with localcontext(CALC_CTX):
        return (-x).exp()


def _check_no_drift(*refs: Any) -> None:
    for ref in refs:
        if isinstance(ref, str) and w33_is_drift_reference(ref):
            raise MemeExpansionError("DRIFT_PROTOCOL_HARD_BLOCKED: Drift references are forbidden")


def redact_viewer_text(text: str) -> str:
    """Strip external URLs, private keys, credentials, unmasked 0x addresses, and OS host paths."""
    if not text:
        return ""
    out = _PEM_RE.sub("[REDACTED_KEY]", str(text))
    out = _URL_RE.sub("[REDACTED_URL]", out)
    out = _BEARER_RE.sub("Bearer [REDACTED]", out)
    out = _API_TOKEN_RE.sub("[REDACTED_TOKEN]", out)
    out = _HEX64_RE.sub("[REDACTED_HEX64]", out)
    out = _EVM_ADDR_RE.sub(lambda m: m.group(0)[:6] + "..." + m.group(0)[-4:], out)
    out = _UNC_PATH_RE.sub("<redacted-path>", out)
    out = _WIN_PATH_RE.sub("<redacted-path>", out)
    out = _UNIX_PATH_RE.sub("<redacted-path>", out)
    return out


def mask_wallet_id(wallet_id: str) -> str:
    """Return a deterministic viewer-safe identifier for any wallet string."""
    clean = redact_viewer_text(_strict_str(wallet_id, "wallet_id"))
    if len(clean) > 24 and "..." not in clean:
        return f"{clean[:6]}...{clean[-4:]}"
    return clean


def to_wire(obj: Any) -> Any:
    """Convert internal exact-Decimal structures to zero-float JSON-ready wire objects."""
    if obj is None or type(obj) in (bool, int, str):
        return obj
    if isinstance(obj, Decimal):
        return _dec_str(obj)
    if isinstance(obj, float):
        raise MemeExpansionError("float value forbidden on exact-Decimal JSON wire")
    if isinstance(obj, Mapping):
        out: Dict[str, Any] = {}
        for k in sorted(obj.keys(), key=str):
            if type(k) is not str:
                raise MemeExpansionError(f"wire object key must be str (got {type(k).__name__})")
            out[k] = to_wire(obj[k])
        return out
    if isinstance(obj, (list, tuple)):
        return [to_wire(item) for item in obj]
    raise MemeExpansionError(f"unsupported wire value type: {type(obj).__name__}")


def _has_no_floats(obj: Any) -> bool:
    if isinstance(obj, float):
        return False
    if obj is None or type(obj) in (bool, int, str):
        return True
    if isinstance(obj, list):
        return all(_has_no_floats(v) for v in obj)
    if isinstance(obj, dict):
        return all(type(k) is str and _has_no_floats(v) for k, v in obj.items())
    return False


def canonical_json(obj: Any) -> str:
    """Deterministic strict ASCII JSON (sorted keys, zero floats, no NaN/Inf)."""
    return json.dumps(to_wire(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _sha256_wire(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def _assert_viewer_safe(payload: Mapping[str, Any]) -> None:
    """Fail closed if any URL, unmasked 0x address, credential, or OS host path appears."""
    raw = canonical_json(payload)
    if _URL_RE.search(raw):
        raise MemeExpansionError("viewer safety violation: external URL detected")
    if _HEX64_RE.search(raw) or _EVM_ADDR_RE.search(raw):
        raise MemeExpansionError("viewer safety violation: unmasked 0x address or 64-hex secret detected")
    if _PEM_RE.search(raw) or _API_TOKEN_RE.search(raw) or _BEARER_RE.search(raw):
        raise MemeExpansionError("viewer safety violation: credential pattern detected")
    if _WIN_PATH_RE.search(raw) or _UNC_PATH_RE.search(raw) or _UNIX_PATH_RE.search(raw):
        raise MemeExpansionError("viewer safety violation: OS host path detected")


def _parse_risk_reduction(action: Optional[str], reduce_only: bool) -> Optional[str]:
    _strict_bool(reduce_only, "reduce_only")
    if action is not None and not isinstance(action, str):
        raise MemeExpansionError("action must be str or None")
    norm = (action or "").strip().upper()
    if norm in RISK_REDUCTION_ACTIONS:
        return norm
    if reduce_only:
        return "REDUCE_ONLY"
    return None


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------
def normalize_m7_launchpad(launchpad: str) -> str:
    raw = _strict_str(launchpad, "launchpad").lower()
    _check_no_drift(raw)
    canonical = _M7_LAUNCHPAD_ALIASES.get(raw)
    if canonical is None:
        raise MemeExpansionError(f"unsupported M7 launchpad: {launchpad!r}")
    return canonical


def normalize_m8_cex_venue(cex_venue: str) -> str:
    raw = _strict_str(cex_venue, "cex_venue").lower()
    _check_no_drift(raw)
    canonical = _M8_CEX_ALIASES.get(raw)
    if canonical is None:
        raise MemeExpansionError(f"unsupported M8 CEX venue: {cex_venue!r}")
    return canonical


# ---------------------------------------------------------------------------
# Live H1 / H2 Shield Integration (directly wired to detective_file_h1_h16_engine)
# ---------------------------------------------------------------------------
def evaluate_h1_h2_shield(
    *,
    now_ms: int,
    h1_inputs: Optional[Mapping[str, Any]] = None,
    h2_inputs: Optional[Mapping[str, Any]] = None,
    perp_listed: bool = False,
    short_open: bool = False,
    h2_veto_threshold_pct: Decimal = H2_BUNDLER_VETO_PCT,
) -> Dict[str, Any]:
    """Evaluate H1 wash-volume & H2 bundler-overhang shield directly via Wave 40-A Detective engine.

    Boundary rules:
      - ``H1`` vetoes longs whenever ``meme_shield_veto`` is True (wash score >= 60 or busted MM).
      - ``H2`` vetoes longs whenever ``bundler_overhang_pct > h2_veto_threshold_pct`` (strictly > 25%).
        Exact ``25%`` is NOT vetoed; ``25.0001%`` IS vetoed.
      - When ``short_open=True`` and ``H2`` emits ``COVER_INTO_DUMP`` (overhang <= 5% or unload
        velocity >= 8%/hr), ``short_cover_triggered=True`` and risk reduction is never blocked.
      - When ``perp_listed=True`` and a fake/bundled token is vetoed on the long side, the shield
        routes it to ``M5``/``H1``/``H2`` short candidates.
    """
    now = _timestamp_ms(now_ms, "now_ms")
    listed = _strict_bool(perp_listed, "perp_listed")
    holding_short = _strict_bool(short_open, "short_open")
    h2_thresh = _pct(h2_veto_threshold_pct, "h2_veto_threshold_pct")

    h1_wire: Optional[Dict[str, Any]] = None
    h2_wire: Optional[Dict[str, Any]] = None
    h1_veto = False
    h1_shared_funder_veto = False
    h1_short_ready = False
    h1_wash_score = ZERO
    h1_short_mult = ZERO
    h2_veto = False
    h2_overhang_pct = ZERO
    h2_exit_imminence = ZERO
    h2_signal = "UNOBSERVED"
    h2_cover_triggered = False
    h2_short_ahead = False

    if h1_inputs is not None:
        if not isinstance(h1_inputs, Mapping):
            raise MemeExpansionError("h1_inputs must be a mapping or None")
        h1_payload = dict(h1_inputs)
        if "perp_listed" in h1_payload:
            if _strict_bool(h1_payload["perp_listed"], "h1_inputs.perp_listed") != listed:
                raise MemeExpansionError("h1_inputs.perp_listed conflicts with perp_listed")
        else:
            h1_payload["perp_listed"] = listed
        try:
            h1_wire = _detective.evaluate_signal("H1", h1_payload, now_ms=now)
        except ValueError as exc:
            raise MemeExpansionError(f"H1 shield validation failed: {exc}") from exc
        h1_wash_score = _d(h1_wire["wash_score_0_100"], "h1.wash_score_0_100")
        h1_veto = bool(h1_wire["meme_shield_veto"])
        h1_short_ready = h1_wire["action"] == "SHORT_PERP_AND_BLACKLIST"
        h1_short_mult = _d(h1_wire["target_short_size_multiplier"], "h1.target_short_size_multiplier")
        shared_comp = _d(h1_wire["wash_components_0_1"]["shared_funding"], "h1.shared_funding")
        h1_shared_funder_veto = shared_comp >= H1_SHARED_FUNDER_COMPONENT_VETO

    if h2_inputs is not None:
        if not isinstance(h2_inputs, Mapping):
            raise MemeExpansionError("h2_inputs must be a mapping or None")
        h2_payload = dict(h2_inputs)
        if "perp_listed" in h2_payload:
            if _strict_bool(h2_payload["perp_listed"], "h2_inputs.perp_listed") != listed:
                raise MemeExpansionError("h2_inputs.perp_listed conflicts with perp_listed")
        else:
            h2_payload["perp_listed"] = listed
        if "short_open" in h2_payload:
            if _strict_bool(h2_payload["short_open"], "h2_inputs.short_open") != holding_short:
                raise MemeExpansionError("h2_inputs.short_open conflicts with short_open")
        else:
            h2_payload["short_open"] = holding_short
        try:
            h2_wire = _detective.evaluate_signal("H2", h2_payload, now_ms=now)
        except ValueError as exc:
            raise MemeExpansionError(f"H2 shield validation failed: {exc}") from exc
        h2_overhang_pct = _d(h2_wire["bundler_overhang_pct"], "h2.bundler_overhang_pct")
        h2_exit_imminence = _d(h2_wire["exit_imminence_score"], "h2.exit_imminence_score")
        h2_signal = str(h2_wire["signal"])
        # STRICT > 25% boundary requirement (exact 25% does NOT veto long)
        h2_veto = h2_overhang_pct > h2_thresh
        h2_cover_triggered = holding_short and h2_signal == "COVER_INTO_DUMP"
        h2_short_ahead = (not holding_short) and listed and h2_signal == "SHORT_AHEAD_OF_UNLOAD"

    veto_reasons: List[str] = []
    if h1_veto:
        veto_reasons.append("H1_WASH_VOLUME_VETO")
    if h2_veto:
        veto_reasons.append("H2_BUNDLER_OVERHANG_GT_25PCT_VETO")
    if h2_short_ahead:
        veto_reasons.append("H2_ACTIVE_BUNDLER_UNLOAD")
    long_vetoed = h1_veto or h2_veto or h2_short_ahead

    short_targets: List[str] = []
    flip_to_short = False
    short_size_mult = ZERO
    if not h2_cover_triggered and listed and long_vetoed:
        flip_to_short = True
        short_targets.append("M5")
        if h1_veto or h1_short_ready:
            short_targets.append("H1")
        if h2_veto or h2_short_ahead:
            short_targets.append("H2")
        with localcontext(CALC_CTX):
            h2_mult = _clip((h2_overhang_pct - h2_thresh) / D("25")) if h2_veto else (
                _clip(h2_exit_imminence / HUNDRED) if h2_short_ahead else ZERO
            )
            h1_eff = h1_short_mult if h1_short_ready else (
                _clip((h1_wash_score - D("40")) / D("60")) if h1_veto else ZERO
            )
            short_size_mult = _q(max(D("0.25"), min(ONE, max(h1_eff, h2_mult))), Q4)

    if h2_cover_triggered:
        shield_action = "COVER_SHORT_INTO_DUMP"
    elif flip_to_short:
        shield_action = "FLIP_TO_M5_H1_SHORT" if "H1" in short_targets else "FLIP_TO_M5_H2_SHORT"
    elif long_vetoed:
        shield_action = "VETO_LONG_BLACKLIST"
    else:
        shield_action = "PASS_CLEAN"

    return to_wire({
        "shield_engine": "apex.detective_file_h1_h16_engine",
        "h1_evaluated": h1_wire is not None,
        "h2_evaluated": h2_wire is not None,
        "h1_result": h1_wire,
        "h2_result": h2_wire,
        "h1_wash_veto": h1_veto,
        "h1_shared_funder_veto": h1_shared_funder_veto,
        "h1_short_ready": h1_short_ready,
        "h2_bundler_overhang_pct": _q(h2_overhang_pct, Q4),
        "h2_veto_threshold_pct": _q(h2_thresh, Q4),
        "h2_bundler_veto": h2_veto,
        "h2_signal": h2_signal,
        "short_cover_triggered": h2_cover_triggered,
        "allow_long": not long_vetoed and not h2_cover_triggered,
        "long_vetoed": long_vetoed,
        "flip_to_short_candidate": flip_to_short,
        "short_targets": short_targets,
        "target_short_size_multiplier": _q(short_size_mult, Q4),
        "shield_action": shield_action,
        "veto_reasons": veto_reasons,
    })


# ---------------------------------------------------------------------------
# M7: Multi-Launchpad Block-0 Sniper + H1/H2 Shield
# ---------------------------------------------------------------------------
def evaluate_m7_launchpad_sniper(
    *,
    now_ms: int,
    observed_ms: int,
    launch_ms: int,
    launchpad: str,
    curve_progress_pct: Any,
    curve_velocity_pct_per_min: Any,
    real_non_bundled_buyers: int,
    total_buyers: int,
    liquidity_locked: bool,
    creator_reputation_score: Any,
    expected_capture_bp: Any,
    priority_tip_sol: Any,
    sol_price_usd: Any,
    snipe_notional_usd: Any,
    mint_auth_revoked: bool = True,
    freeze_auth_revoked: bool = True,
    creator_launches_30d: int = 1,
    creator_self_buy_pct: Any = ZERO,
    curve_impact_bp: Any = D("80"),
    venue_fee_side_bp: Optional[Any] = None,
    min_net_edge_bp: Any = D("50"),
    max_tip_to_capture_ratio: Any = D("0.35"),
    min_composite_score: Any = D("65"),
    max_age_ms: int = 60_000,
    perp_listed: bool = False,
    short_open: bool = False,
    h1_inputs: Optional[Mapping[str, Any]] = None,
    h2_inputs: Optional[Mapping[str, Any]] = None,
    venue_refs: Sequence[str] = (),
    action: Optional[str] = None,
    reduce_only: bool = False,
) -> Dict[str, Any]:
    """Pure causal M7 Multi-Launchpad Block-0 sniper with direct H1/H2 shield integration."""
    rr_act = _parse_risk_reduction(action, reduce_only)
    if rr_act is not None:
        return to_wire({
            "module": "M7",
            "action": rr_act,
            "direction": 0,
            "allow_long": False,
            "risk_reduction_immune": True,
            "short_cover_triggered": rr_act == "COVER_SHORT_INTO_DUMP",
            "flip_to_short_candidate": False,
            "short_targets": [],
            "reject_reasons": ["RISK_REDUCTION_NEVER_BLOCKED"],
        })

    _assert_disarmed()
    now = _timestamp_ms(now_ms, "now_ms")
    lp = normalize_m7_launchpad(launchpad)
    profile = M7_LAUNCHPAD_PROFILES[lp]
    if isinstance(venue_refs, (str, bytes)):
        raise MemeExpansionError("venue_refs must be a sequence of strings")
    _check_no_drift(lp, profile["chain"], profile["migration_venue"], *venue_refs)

    obs = _check_freshness(observed_ms, now, max_age_ms, label="m7_launchpad")
    l_ms = _timestamp_ms(launch_ms, "launch_ms")
    if l_ms > obs:
        raise MemeExpansionError("launch_ms cannot postdate observed_ms")

    curve_pct = _pct(curve_progress_pct, "curve_progress_pct")
    curve_vel = _nonneg(curve_velocity_pct_per_min, "curve_velocity_pct_per_min")
    real_buyers = _strict_int(real_non_bundled_buyers, "real_non_bundled_buyers", minimum=0)
    tot_buyers = _strict_int(total_buyers, "total_buyers", minimum=0)
    if real_buyers > tot_buyers:
        raise MemeExpansionError("real_non_bundled_buyers cannot exceed total_buyers")
    lp_locked = _strict_bool(liquidity_locked, "liquidity_locked")
    mint_ok = _strict_bool(mint_auth_revoked, "mint_auth_revoked")
    freeze_ok = _strict_bool(freeze_auth_revoked, "freeze_auth_revoked")
    creator_rep = _pct(creator_reputation_score, "creator_reputation_score")
    launches_30d = _strict_int(creator_launches_30d, "creator_launches_30d", minimum=0)
    self_buy_pct = _pct(creator_self_buy_pct, "creator_self_buy_pct")
    gross_capture_bp = _nonneg(expected_capture_bp, "expected_capture_bp")
    tip_sol = _nonneg(priority_tip_sol, "priority_tip_sol")
    sol_px = _pos(sol_price_usd, "sol_price_usd")
    notional_usd = _pos(snipe_notional_usd, "snipe_notional_usd")
    impact_bp = _nonneg(curve_impact_bp, "curve_impact_bp")
    fee_side_bp = profile["fee_side_bp"] if venue_fee_side_bp is None else _nonneg(venue_fee_side_bp, "venue_fee_side_bp")
    min_edge_bp = _nonneg(min_net_edge_bp, "min_net_edge_bp")
    max_tip_ratio = _unit(max_tip_to_capture_ratio, "max_tip_to_capture_ratio")
    min_score = _pct(min_composite_score, "min_composite_score")
    listed = _strict_bool(perp_listed, "perp_listed")
    holding_short = _strict_bool(short_open, "short_open")

    # Direct H1/H2 shield evaluation via Wave 40-A engine
    shield = evaluate_h1_h2_shield(
        now_ms=now,
        h1_inputs=h1_inputs,
        h2_inputs=h2_inputs,
        perp_listed=listed,
        short_open=holding_short,
    )

    with localcontext(CALC_CTX):
        organic_ratio = D(real_buyers) / D(tot_buyers) if tot_buyers > 0 else ZERO
        # Curve dynamics score: best in active 15%..85% migration acceleration zone
        if curve_pct < D("15"):
            progress_comp = (curve_pct / D("15")) * D("70")
        elif curve_pct <= D("85"):
            progress_comp = D("70") + ((curve_pct - D("15")) / D("70")) * D("30")
        else:
            progress_comp = max(D("20"), HUNDRED - (curve_pct - D("85")) * D("5"))
        velocity_comp = _clip(curve_vel / D("10")) * HUNDRED
        curve_score = D("0.55") * progress_comp + D("0.45") * velocity_comp

        buyer_count_comp = _clip(D(real_buyers) / D("40")) * HUNDRED
        buyer_score = D("0.60") * buyer_count_comp + D("0.40") * (organic_ratio * HUNDRED)

        factory_flag = launches_30d >= 20
        self_buy_flag = self_buy_pct > D("8")
        effective_rep_score = ZERO if (factory_flag or self_buy_flag) else creator_rep
        safety_lock_ok = lp_locked and mint_ok and freeze_ok
        safety_score = HUNDRED if safety_lock_ok else ZERO

        composite_score = (
            D("0.30") * curve_score
            + D("0.30") * buyer_score
            + D("0.25") * effective_rep_score
            + D("0.15") * safety_score
        )

        tip_usd = tip_sol * sol_px
        priority_tip_bp = (tip_usd / notional_usd) * BPS
        total_cost_bp = TWO * fee_side_bp + impact_bp + priority_tip_bp
        net_edge_bp = gross_capture_bp - total_cost_bp
        tip_to_capture_ratio = (priority_tip_bp / gross_capture_bp) if gross_capture_bp > ZERO else ONE

    reject_reasons: List[str] = []
    if shield["short_cover_triggered"]:
        return to_wire({
            "module": "M7",
            "launchpad": lp,
            "chain": profile["chain"],
            "migration_venue": profile["migration_venue"],
            "action": "COVER_SHORT_INTO_DUMP",
            "direction": 0,
            "allow_long": False,
            "risk_reduction_immune": True,
            "short_cover_triggered": True,
            "flip_to_short_candidate": False,
            "short_targets": [],
            "target_short_size_multiplier": ZERO,
            "curve_score_0_100": _q(curve_score, Q2),
            "buyer_score_0_100": _q(buyer_score, Q2),
            "creator_reputation_effective": _q(effective_rep_score, Q2),
            "m7_composite_score_0_100": _q(composite_score, Q2),
            "organic_buyer_ratio": _q(organic_ratio, Q4),
            "priority_tip_bp": _q(priority_tip_bp, Q2),
            "total_cost_bp": _q(total_cost_bp, Q2),
            "net_edge_bp": _q(net_edge_bp, Q2),
            "tip_to_capture_ratio": _q(tip_to_capture_ratio, Q4),
            "h1_h2_shield": shield,
            "reject_reasons": [],
        })

    if shield["long_vetoed"] or shield["flip_to_short_candidate"]:
        reject_reasons.extend(shield["veto_reasons"])
        if shield["flip_to_short_candidate"]:
            return to_wire({
                "module": "M7",
                "launchpad": lp,
                "chain": profile["chain"],
                "migration_venue": profile["migration_venue"],
                "action": "FLIP_TO_SHORT_CANDIDATE",
                "direction": -1,
                "allow_long": False,
                "risk_reduction_immune": False,
                "short_cover_triggered": False,
                "flip_to_short_candidate": True,
                "short_targets": shield["short_targets"],
                "target_short_size_multiplier": shield["target_short_size_multiplier"],
                "curve_score_0_100": _q(curve_score, Q2),
                "buyer_score_0_100": _q(buyer_score, Q2),
                "creator_reputation_effective": _q(effective_rep_score, Q2),
                "m7_composite_score_0_100": _q(composite_score, Q2),
                "organic_buyer_ratio": _q(organic_ratio, Q4),
                "priority_tip_bp": _q(priority_tip_bp, Q2),
                "total_cost_bp": _q(total_cost_bp, Q2),
                "net_edge_bp": _q(net_edge_bp, Q2),
                "tip_to_capture_ratio": _q(tip_to_capture_ratio, Q4),
                "h1_h2_shield": shield,
                "reject_reasons": reject_reasons,
            })
        return to_wire({
            "module": "M7",
            "launchpad": lp,
            "chain": profile["chain"],
            "migration_venue": profile["migration_venue"],
            "action": "VETO_LONG_BLACKLIST",
            "direction": 0,
            "allow_long": False,
            "risk_reduction_immune": False,
            "short_cover_triggered": False,
            "flip_to_short_candidate": False,
            "short_targets": [],
            "target_short_size_multiplier": ZERO,
            "curve_score_0_100": _q(curve_score, Q2),
            "buyer_score_0_100": _q(buyer_score, Q2),
            "creator_reputation_effective": _q(effective_rep_score, Q2),
            "m7_composite_score_0_100": _q(composite_score, Q2),
            "organic_buyer_ratio": _q(organic_ratio, Q4),
            "priority_tip_bp": _q(priority_tip_bp, Q2),
            "total_cost_bp": _q(total_cost_bp, Q2),
            "net_edge_bp": _q(net_edge_bp, Q2),
            "tip_to_capture_ratio": _q(tip_to_capture_ratio, Q4),
            "h1_h2_shield": shield,
            "reject_reasons": reject_reasons,
        })

    if not lp_locked:
        reject_reasons.append("LIQUIDITY_NOT_LOCKED")
    if not mint_ok:
        reject_reasons.append("MINT_AUTHORITY_LIVE")
    if not freeze_ok:
        reject_reasons.append("FREEZE_AUTHORITY_LIVE")
    if factory_flag:
        reject_reasons.append("FACTORY_DEPLOYER_30D_COUNT")
    if self_buy_flag:
        reject_reasons.append("CREATOR_SELF_BUY_OVER_8PCT")
    if real_buyers < profile["min_real_buyers"]:
        reject_reasons.append("INSUFFICIENT_REAL_NON_BUNDLED_BUYERS")
    if creator_rep < profile["min_creator_rep"]:
        reject_reasons.append("CREATOR_REPUTATION_BELOW_THRESHOLD")
    if tip_to_capture_ratio > max_tip_ratio:
        reject_reasons.append("PRIORITY_TIP_TOO_HIGH_VS_CAPTURE")
    if net_edge_bp < min_edge_bp:
        reject_reasons.append("NET_EDGE_BELOW_HURDLE")
    if composite_score < min_score:
        reject_reasons.append("COMPOSITE_SCORE_BELOW_THRESHOLD")

    allow_long = not reject_reasons
    return to_wire({
        "module": "M7",
        "launchpad": lp,
        "chain": profile["chain"],
        "migration_venue": profile["migration_venue"],
        "action": "SNIPE_BLOCK0_LONG_SHADOW" if allow_long else "SKIP",
        "direction": 1 if allow_long else 0,
        "allow_long": allow_long,
        "risk_reduction_immune": False,
        "short_cover_triggered": False,
        "flip_to_short_candidate": False,
        "short_targets": [],
        "target_short_size_multiplier": ZERO,
        "curve_score_0_100": _q(curve_score, Q2),
        "buyer_score_0_100": _q(buyer_score, Q2),
        "creator_reputation_effective": _q(effective_rep_score, Q2),
        "m7_composite_score_0_100": _q(composite_score, Q2),
        "organic_buyer_ratio": _q(organic_ratio, Q4),
        "priority_tip_bp": _q(priority_tip_bp, Q2),
        "total_cost_bp": _q(total_cost_bp, Q2),
        "net_edge_bp": _q(net_edge_bp, Q2),
        "tip_to_capture_ratio": _q(tip_to_capture_ratio, Q4),
        "h1_h2_shield": shield,
        "reject_reasons": reject_reasons,
    })


# ---------------------------------------------------------------------------
# M8: CEX-Listing Announcement Sniper (with H13 Upbit Kimchi Multiplier)
# ---------------------------------------------------------------------------
def evaluate_m8_cex_listing_sniper(
    *,
    now_ms: int,
    observed_ms: int,
    announced_at_ms: int,
    trading_open_ms: int,
    cex_venue: str,
    execution_venue: str,
    venue_liquidity_depth_usd: Any,
    desired_notional_usd: Any,
    observed_spread_jump_bp: Any,
    bid_ask_spread_bp: Any = D("10"),
    official_announcement: bool = True,
    fee_side_bp: Any = HL_TAKER_FEE_BP,
    min_venue_depth_usd: Any = D("50000"),
    max_depth_participation: Any = D("0.05"),
    peak_slippage_threshold_bp: Optional[Any] = None,
    chase_cutoff_seconds: Optional[Any] = None,
    min_net_edge_bp: Any = D("50"),
    allow_post_spike_fade: bool = True,
    perp_listed: bool = True,
    max_age_ms: int = 120_000,
    kimchi_premium_pct: Optional[Any] = None,
    h13_inputs: Optional[Mapping[str, Any]] = None,
    h1_inputs: Optional[Mapping[str, Any]] = None,
    h2_inputs: Optional[Mapping[str, Any]] = None,
    action: Optional[str] = None,
    reduce_only: bool = False,
) -> Dict[str, Any]:
    """Pure causal M8 CEX-listing announcement sniper with H13 Kimchi multiplier and slippage cutoff."""
    rr_act = _parse_risk_reduction(action, reduce_only)
    if rr_act is not None:
        return to_wire({
            "module": "M8",
            "action": rr_act,
            "direction": 0,
            "visible": True,
            "risk_reduction_immune": True,
            "reject_reasons": ["RISK_REDUCTION_NEVER_BLOCKED"],
        })

    _assert_disarmed()
    now = _timestamp_ms(now_ms, "now_ms")
    cex = normalize_m8_cex_venue(cex_venue)
    exec_venue = _strict_str(execution_venue, "execution_venue").lower()
    _check_no_drift(cex, exec_venue)

    ann_ms = _timestamp_ms(announced_at_ms, "announced_at_ms")
    open_ms = _timestamp_ms(trading_open_ms, "trading_open_ms")
    if open_ms <= ann_ms:
        raise MemeExpansionError("trading_open_ms must be strictly greater than announced_at_ms")

    # Strict causality: an announcement not yet published is completely invisible
    if ann_ms > now:
        return to_wire({
            "module": "M8",
            "cex_venue": cex,
            "execution_venue": exec_venue,
            "visible": False,
            "phase": "INVISIBLE_FUTURE",
            "action": "INVISIBLE_FUTURE_ANNOUNCEMENT",
            "direction": 0,
            "elapsed_seconds": ZERO,
            "seconds_to_open": ZERO,
            "kimchi_multiplier": ONE,
            "kimchi_regime": "UNOBSERVED",
            "approved_notional_usd": ZERO,
            "net_chase_edge_bp": ZERO,
            "net_fade_edge_bp": ZERO,
            "risk_reduction_immune": False,
            "reject_reasons": ["ANNOUNCEMENT_NOT_YET_PUBLIC"],
        })

    obs = _check_freshness(observed_ms, now, max_age_ms, label="m8_quote")
    if obs < ann_ms:
        raise MemeExpansionError("observed_ms precedes announced_at_ms")

    official = _strict_bool(official_announcement, "official_announcement")
    depth = _nonneg(venue_liquidity_depth_usd, "venue_liquidity_depth_usd")
    desired = _pos(desired_notional_usd, "desired_notional_usd")
    jump_bp = _d(observed_spread_jump_bp, "observed_spread_jump_bp")
    spread_bp = _nonneg(bid_ask_spread_bp, "bid_ask_spread_bp")
    fee_bp = _nonneg(fee_side_bp, "fee_side_bp")
    min_depth = _pos(min_venue_depth_usd, "min_venue_depth_usd")
    max_part = _d(max_depth_participation, "max_depth_participation", minimum=D("0.001"), maximum=D("0.25"))
    min_edge = _nonneg(min_net_edge_bp, "min_net_edge_bp")
    fade_ok = _strict_bool(allow_post_spike_fade, "allow_post_spike_fade")
    listed = _strict_bool(perp_listed, "perp_listed")

    prof = M8_CEX_PROFILES[cex]
    peak_slip_bp = (
        prof["peak_slippage_threshold_bp"]
        if peak_slippage_threshold_bp is None
        else _pos(peak_slippage_threshold_bp, "peak_slippage_threshold_bp")
    )
    cutoff_s = (
        prof["optimal_chase_cutoff_s"]
        if chase_cutoff_seconds is None
        else _pos(chase_cutoff_seconds, "chase_cutoff_seconds")
    )

    # Wire H13 Upbit KRW Kimchi multiplier directly from detective_file_h1_h16_engine
    h13_wire: Optional[Dict[str, Any]] = None
    kimchi_regime = "UNOBSERVED"
    eff_kimchi_pct = ZERO
    if h13_inputs is not None:
        if not isinstance(h13_inputs, Mapping):
            raise MemeExpansionError("h13_inputs must be a mapping or None")
        try:
            h13_wire = _detective.evaluate_signal("H13", dict(h13_inputs), now_ms=now)
        except ValueError as exc:
            raise MemeExpansionError(f"H13 evaluation failed: {exc}") from exc
        eff_kimchi_pct = _d(h13_wire["kimchi_premium_pct"], "h13.kimchi_premium_pct")
        kimchi_regime = str(h13_wire["sentiment_regime"])
    elif kimchi_premium_pct is not None:
        eff_kimchi_pct = _d(kimchi_premium_pct, "kimchi_premium_pct", minimum=D("-0.50"), maximum=D("1.00"))
        kimchi_regime = "DIRECT_INPUT"

    # Optional H1/H2 shield guard against wash/bundler traps on listing hype
    shield = None
    if h1_inputs is not None or h2_inputs is not None:
        shield = evaluate_h1_h2_shield(
            now_ms=now,
            h1_inputs=h1_inputs,
            h2_inputs=h2_inputs,
            perp_listed=listed,
            short_open=False,
        )

    with localcontext(CALC_CTX):
        elapsed_s = D(now - ann_ms) / D(SEC_MS)
        seconds_to_open = max(ZERO, D(open_ms - now) / D(SEC_MS))

        if cex == "upbit_krw":
            kimchi_mult = ONE + _clip(eff_kimchi_pct * D("4"), D("-0.25"), D("0.40"))
        else:
            kimchi_mult = ONE + _clip(eff_kimchi_pct, D("-0.10"), D("0.15"))

        approved = min(desired, depth * max_part) if depth >= min_depth else ZERO
        participation = (approved / depth) if depth > ZERO else ZERO
        # Realistic crossed spread + linear depth impact + round-trip fees
        impact_side_bp = spread_bp / TWO + participation * D("400")
        total_cost_bp = TWO * (fee_bp + impact_side_bp)

        # Causal exponential decay of announcement surprise with publication latency
        decay = _dec_exp_neg(elapsed_s / prof["decay_half_life_s"])
        adjusted_pop_bp = prof["base_pop_bp"] * kimchi_mult * decay
        remaining_chase_gross_bp = adjusted_pop_bp - max(ZERO, jump_bp)
        net_chase_edge_bp = remaining_chase_gross_bp - total_cost_bp

        # Post-spike fade potential only when jump exceeds peak slippage threshold
        overextension_bp = max(ZERO, jump_bp - peak_slip_bp)
        fade_gross_bp = overextension_bp * prof["fade_capture_frac"] * (
            D("1.15") if (cex == "upbit_krw" and eff_kimchi_pct >= D("0.05")) else ONE
        )
        net_fade_edge_bp = fade_gross_bp - total_cost_bp

    reject_reasons: List[str] = []
    if not official:
        reject_reasons.append("UNOFFICIAL_ANNOUNCEMENT_REFUSED")
    if now >= open_ms:
        reject_reasons.append("TRADING_ALREADY_OPEN")
    if depth < min_depth:
        reject_reasons.append("INSUFFICIENT_VENUE_LIQUIDITY_DEPTH")
    if approved < D("10"):
        reject_reasons.append("APPROVED_NOTIONAL_BELOW_MIN_ORDER")

    past_peak_slippage = jump_bp > peak_slip_bp
    past_chase_cutoff = elapsed_s > cutoff_s

    if shield is not None and shield["long_vetoed"]:
        reject_reasons.extend(shield["veto_reasons"])

    # Determine chase vs fade decision strictly
    if past_peak_slippage:
        reject_reasons.append("CHASE_REFUSED_PAST_PEAK_SLIPPAGE_THRESHOLD")
        can_fade = (
            official
            and fade_ok
            and listed
            and now < open_ms
            and depth >= min_depth
            and approved >= D("10")
            and past_chase_cutoff
            and jump_bp >= peak_slip_bp * prof["fade_overextension_mult"]
            and net_fade_edge_bp >= min_edge
        )
        if can_fade:
            phase = "FADE_WINDOW"
            act = "FADE_POST_SPIKE_SHORT_SHADOW"
            direction = -1
        else:
            phase = "SLIPPAGE_EXCEEDED"
            act = "REFUSE_CHASE_SLIPPAGE_EXCEEDED"
            direction = 0
            approved = ZERO
    elif past_chase_cutoff:
        reject_reasons.append("CHASE_CUTOFF_WINDOW_EXPIRED")
        phase = "PAST_CHASE_CUTOFF"
        act = "SKIP"
        direction = 0
        approved = ZERO
    else:
        phase = "OPTIMAL_CHASE_WINDOW"
        if net_chase_edge_bp < min_edge:
            reject_reasons.append("NET_CHASE_EDGE_BELOW_HURDLE")
        if not reject_reasons:
            act = "SNIPE_LISTING_LONG_SHADOW"
            direction = 1
        else:
            act = "SKIP"
            direction = 0
            approved = ZERO

    return to_wire({
        "module": "M8",
        "cex_venue": cex,
        "execution_venue": exec_venue,
        "visible": True,
        "phase": phase,
        "action": act,
        "direction": direction,
        "elapsed_seconds": _q(elapsed_s, Q2),
        "seconds_to_open": _q(seconds_to_open, Q2),
        "optimal_chase_cutoff_seconds": _q(cutoff_s, Q2),
        "peak_slippage_threshold_bp": _q(peak_slip_bp, Q2),
        "observed_spread_jump_bp": _q(jump_bp, Q2),
        "kimchi_premium_pct": _q(eff_kimchi_pct, Q6),
        "kimchi_multiplier": _q(kimchi_mult, Q4),
        "kimchi_regime": kimchi_regime,
        "h13_wired": h13_wire is not None,
        "adjusted_pop_bp": _q(adjusted_pop_bp, Q2),
        "total_cost_bp": _q(total_cost_bp, Q2),
        "net_chase_edge_bp": _q(net_chase_edge_bp, Q2),
        "net_fade_edge_bp": _q(net_fade_edge_bp, Q2),
        "approved_notional_usd": _q(approved, Q2),
        "exit_before_open_ms": open_ms,
        "h1_h2_shield": shield,
        "risk_reduction_immune": False,
        "reject_reasons": reject_reasons,
    })


# ---------------------------------------------------------------------------
# M9: KOL / Smart-Wallet Copy with Anti-Exit-Liquidity Guard
# ---------------------------------------------------------------------------
def evaluate_m9_kol_wallet_copy(
    *,
    now_ms: int,
    observed_ms: int,
    wallet_id: str,
    historical_trades: Sequence[Mapping[str, Any]],
    pool_depth_usd: Any,
    desired_copy_notional_usd: Any,
    copy_lag_ms: int,
    is_kol_tier: bool = True,
    shared_funder_with_creator: bool = False,
    creator_funding_hops: Optional[int] = None,
    h1_inputs: Optional[Mapping[str, Any]] = None,
    h2_inputs: Optional[Mapping[str, Any]] = None,
    max_pool_depth_share: Any = D("0.02"),
    max_copy_lag_ms: int = 3_000,
    min_history_trades: int = 5,
    min_net_alpha_bp: Any = D("100"),
    min_win_rate: Any = D("0.50"),
    max_dump_on_followers_rate: Any = D("0.15"),
    alpha_half_life_days: Any = D("14"),
    max_age_ms: int = 60_000,
    position_open: bool = False,
    copied_wallet_initial_tokens: Any = ZERO,
    copied_wallet_current_tokens: Any = ZERO,
    copied_wallet_recent_sell_pct: Any = ZERO,
    front_exit_offload_threshold: Any = D("0.10"),
    venue_refs: Sequence[str] = (),
    action: Optional[str] = None,
    reduce_only: bool = False,
) -> Dict[str, Any]:
    """Pure causal M9 KOL / smart-wallet copy with anti-exit-liquidity and front-exit guards."""
    rr_act = _parse_risk_reduction(action, reduce_only)
    now = _timestamp_ms(now_ms, "now_ms")
    masked_wallet = mask_wallet_id(wallet_id)
    if rr_act is not None:
        return to_wire({
            "module": "M9",
            "wallet_masked": masked_wallet,
            "action": rr_act,
            "direction": 0,
            "exit_fraction": ONE,
            "front_exit_triggered": rr_act == "FRONT_EXIT_COPIED_WALLET_OFFLOAD",
            "risk_reduction_immune": True,
            "max_safe_copy_usd": ZERO,
            "reject_reasons": ["RISK_REDUCTION_NEVER_BLOCKED"],
        })

    _assert_disarmed()
    if isinstance(venue_refs, (str, bytes)):
        raise MemeExpansionError("venue_refs must be a sequence of strings")
    _check_no_drift(wallet_id, *venue_refs)

    # Enforce strict causality (no future observation) before front-exit evaluation,
    # while preserving risk-reduction immunity against stale telemetry or entry vetoes.
    obs_ts = _timestamp_ms(observed_ms, "m9_wallet_observed_ms")
    if obs_ts > now:
        raise MemeExpansionError(f"m9_wallet: future observation {obs_ts} > now_ms {now}")

    # Evaluate automatic front-exit trigger BEFORE new-entry vetoes (risk reduction never blocked!)
    pos_open = _strict_bool(position_open, "position_open")
    init_tok = _nonneg(copied_wallet_initial_tokens, "copied_wallet_initial_tokens")
    curr_tok = _nonneg(copied_wallet_current_tokens, "copied_wallet_current_tokens")
    recent_sell = _unit(copied_wallet_recent_sell_pct, "copied_wallet_recent_sell_pct")
    offload_thresh = _d(front_exit_offload_threshold, "front_exit_offload_threshold", minimum=D("0.01"), maximum=ONE)

    with localcontext(CALC_CTX):
        balance_drop_frac = max(ZERO, (init_tok - curr_tok) / init_tok) if init_tok > ZERO else ZERO
        offload_fraction = max(recent_sell, balance_drop_frac)

    if pos_open and offload_fraction >= offload_thresh:
        return to_wire({
            "module": "M9",
            "wallet_masked": masked_wallet,
            "is_kol_tier": _strict_bool(is_kol_tier, "is_kol_tier"),
            "action": "FRONT_EXIT_COPIED_WALLET_OFFLOAD",
            "direction": 0,
            "exit_fraction": ONE,
            "front_exit_triggered": True,
            "offload_fraction": _q(offload_fraction, Q4),
            "front_exit_threshold": _q(offload_thresh, Q4),
            "risk_reduction_immune": True,
            "max_safe_copy_usd": ZERO,
            "reject_reasons": [],
        })

    _check_freshness(observed_ms, now, max_age_ms, label="m9_wallet")
    kol_tier = _strict_bool(is_kol_tier, "is_kol_tier")
    creator_link = _strict_bool(shared_funder_with_creator, "shared_funder_with_creator")
    hops = None if creator_funding_hops is None else _strict_int(creator_funding_hops, "creator_funding_hops", minimum=0)
    depth = _pos(pool_depth_usd, "pool_depth_usd")
    desired = _pos(desired_copy_notional_usd, "desired_copy_notional_usd")
    lag_ms = _strict_int(copy_lag_ms, "copy_lag_ms", minimum=0)
    max_lag = _strict_int(max_copy_lag_ms, "max_copy_lag_ms", minimum=0)
    min_hist = _strict_int(min_history_trades, "min_history_trades", minimum=1)
    max_share = _d(max_pool_depth_share, "max_pool_depth_share", minimum=D("0.001"), maximum=D("0.10"))
    min_alpha = _nonneg(min_net_alpha_bp, "min_net_alpha_bp")
    min_wr = _unit(min_win_rate, "min_win_rate")
    max_dump_rate = _unit(max_dump_on_followers_rate, "max_dump_on_followers_rate")
    half_life_ms = _pos(alpha_half_life_days, "alpha_half_life_days") * D(DAY_MS)

    if not isinstance(historical_trades, Sequence) or isinstance(historical_trades, (str, bytes)):
        raise MemeExpansionError("historical_trades must be a sequence of trade records")

    net_alphas: List[Decimal] = []
    weights: List[Decimal] = []
    dump_count = 0
    wins = 0
    with localcontext(CALC_CTX):
        ln2 = D("2").ln()
        for idx, tr in enumerate(historical_trades):
            if not isinstance(tr, Mapping):
                raise MemeExpansionError(f"historical_trades[{idx}] must be a mapping")
            closed_ms = _timestamp_ms(tr["closed_ms"], f"trade[{idx}].closed_ms")
            if closed_ms > now:
                raise MemeExpansionError(f"future historical trade rejected: closed_ms={closed_ms} > now_ms={now}")
            gross_bp = _d(tr["gross_return_bp"], f"trade[{idx}].gross_return_bp")
            lag_slip_bp = _nonneg(tr["copy_lag_slippage_bp"], f"trade[{idx}].copy_lag_slippage_bp")
            fee_bp = _nonneg(tr.get("fee_bp", D("100")), f"trade[{idx}].fee_bp")
            _nonneg(tr.get("hold_seconds", D("60")), f"trade[{idx}].hold_seconds")
            dumped = _strict_bool(tr.get("dumped_on_followers", False), f"trade[{idx}].dumped_on_followers")
            net_bp = gross_bp - lag_slip_bp - fee_bp
            age_ms = D(now - closed_ms)
            w = _dec_exp_neg(ln2 * age_ms / half_life_ms)
            net_alphas.append(net_bp)
            weights.append(w)
            if net_bp > ZERO:
                wins += 1
            if dumped:
                dump_count += 1

        n_trades = len(net_alphas)
        if n_trades > 0:
            mean_net_alpha = sum(net_alphas, ZERO) / D(n_trades)
            w_sum = sum(weights, ZERO)
            decayed_net_alpha = (
                sum((w * a for w, a in zip(weights, net_alphas)), ZERO) / w_sum
                if w_sum > ZERO
                else mean_net_alpha
            )
            win_rate = D(wins) / D(n_trades)
            dump_rate = D(dump_count) / D(n_trades)
        else:
            mean_net_alpha = ZERO
            decayed_net_alpha = ZERO
            win_rate = ZERO
            dump_rate = ZERO

    # Wire H1 shared-funder & wash veto + optional H2 bundler veto
    shield = None
    if h1_inputs is not None or h2_inputs is not None:
        shield = evaluate_h1_h2_shield(
            now_ms=now,
            h1_inputs=h1_inputs,
            h2_inputs=h2_inputs,
            perp_listed=False,
            short_open=False,
        )

    trap_vetoes: List[str] = []
    other_rejects: List[str] = []

    if creator_link or (hops is not None and hops <= 3):
        trap_vetoes.append("CREATOR_FUNDING_LINK_VETO")
    if shield is not None:
        if shield["h1_shared_funder_veto"]:
            trap_vetoes.append("H1_SHARED_FUNDER_VETO")
        if shield["h1_wash_veto"]:
            trap_vetoes.append("H1_WASH_VOLUME_VETO")
        if shield["h2_bundler_veto"]:
            trap_vetoes.append("H2_BUNDLER_OVERHANG_GT_25PCT_VETO")
    if dump_count >= 2 or dump_rate > max_dump_rate:
        trap_vetoes.append("PRIOR_DUMP_ON_FOLLOWERS_VETO")

    if n_trades < min_hist:
        other_rejects.append("INSUFFICIENT_WALLET_HISTORY")
    if lag_ms > max_lag:
        other_rejects.append("COPY_LAG_EXCEEDS_MAX")
    if mean_net_alpha < min_alpha or decayed_net_alpha < min_alpha:
        other_rejects.append("REALIZED_NET_ALPHA_BELOW_HURDLE")
    if win_rate < min_wr:
        other_rejects.append("WIN_RATE_BELOW_THRESHOLD")

    with localcontext(CALC_CTX):
        pool_cap_usd = depth * max_share
        conviction = _clip(decayed_net_alpha / D("500")) * win_rate
        raw_copy_usd = min(desired, pool_cap_usd) * conviction
        # Estimate exit impact in bps if we have to exit quickly against pool depth
        est_exit_impact_bp = (raw_copy_usd / depth) * D("600")
        if raw_copy_usd > ZERO and decayed_net_alpha > ZERO and est_exit_impact_bp > decayed_net_alpha * D("0.50"):
            other_rejects.append("EXIT_IMPACT_TOO_HIGH_VS_ALPHA")

    all_rejects = [*trap_vetoes, *other_rejects]
    if not all_rejects and raw_copy_usd >= D("10"):
        act = "COPY_WALLET_LONG_SHADOW"
        direction = 1
        safe_copy_usd = raw_copy_usd
    elif trap_vetoes:
        act = "VETO_EXIT_LIQUIDITY_TRAP"
        direction = 0
        safe_copy_usd = ZERO
    else:
        act = "SKIP"
        direction = 0
        safe_copy_usd = ZERO
        if not all_rejects and raw_copy_usd < D("10"):
            all_rejects.append("SAFE_COPY_SIZE_BELOW_MIN_ORDER")

    return to_wire({
        "module": "M9",
        "wallet_masked": masked_wallet,
        "is_kol_tier": kol_tier,
        "action": act,
        "direction": direction,
        "exit_fraction": ZERO,
        "front_exit_triggered": False,
        "offload_fraction": _q(offload_fraction, Q4),
        "front_exit_threshold": _q(offload_thresh, Q4),
        "history_trade_count": n_trades,
        "mean_net_alpha_bp": _q(mean_net_alpha, Q2),
        "decayed_net_alpha_bp": _q(decayed_net_alpha, Q2),
        "net_win_rate": _q(win_rate, Q4),
        "dump_on_followers_count": dump_count,
        "dump_on_followers_rate": _q(dump_rate, Q4),
        "pool_depth_cap_usd": _q(pool_cap_usd, Q2),
        "max_safe_copy_usd": _q(safe_copy_usd, Q2),
        "estimated_exit_impact_bp": _q(est_exit_impact_bp, Q2),
        "h1_h2_shield": shield,
        "risk_reduction_immune": False,
        "reject_reasons": all_rejects,
    })


# ---------------------------------------------------------------------------
# M10: Team / Investor Unlock & On-Chain Thermal Short Engine (G2-wired)
# ---------------------------------------------------------------------------
def evaluate_m10_unlock_thermal_short(
    *,
    now_ms: int,
    observed_ms: int,
    asset: str,
    unlock_announced_ms: int,
    unlock_timestamp_ms: int,
    unlock_pct_circulating_float: Any,
    unlock_notional_usd: Any,
    adv_24h_usd: Any,
    hl_perp_depth_usd: Any,
    desired_short_notional_usd: Any,
    hl_hourly_funding_rate: Any = ZERO,
    borrow_apr_pct: Any = ZERO,
    hl_perp_available: bool = True,
    hl_taker_fee_side_bp: Any = HL_TAKER_FEE_BP,
    slippage_side_bp: Any = HL_ALT_SLIPPAGE_SIDE_BP,
    pre_unlock_lead_hours_max: Any = D("72"),
    pre_unlock_lead_hours_min: Any = D("1"),
    placebo_shift_days: int = M10_DEFAULT_PLACEBO_SHIFT_DAYS,
    is_placebo_window: bool = False,
    min_unlock_pct_float: Any = D("0.01"),
    min_hl_depth_usd: Any = M10_DEFAULT_MIN_DEPTH_USD,
    max_depth_participation: Any = M10_DEFAULT_MAX_DEPTH_PARTICIPATION,
    max_carry_cost_bp: Any = M10_DEFAULT_MAX_CARRY_COST_BP,
    min_net_edge_bp: Any = M10_DEFAULT_MIN_NET_EDGE_BP,
    hard_stop_pct: Any = D("0.08"),
    max_age_ms: int = DAY_MS,
    g2_inflow_events: Optional[Sequence[_ground_truth.UnlockCexInflowEvent | Mapping[str, Any]]] = None,
    g2_team_cex_inflow_usd: Optional[Any] = None,
    g2_circulating_mcap_usd: Optional[Any] = None,
    g2_wallet_role: str = "TEAM",
    g2_cex_destination: str = "binance",
    g2_event_ts_ms: Optional[int] = None,
    action: Optional[str] = None,
    reduce_only: bool = False,
) -> Dict[str, Any]:
    """Pure causal M10 Team/Investor Unlock & G2 On-Chain Thermal Short scorer."""
    rr_act = _parse_risk_reduction(action, reduce_only)
    if rr_act is not None:
        return to_wire({
            "module": "M10",
            "action": rr_act,
            "direction": 0,
            "visible": True,
            "approved_short_notional_usd": ZERO,
            "risk_reduction_immune": True,
            "reject_reasons": ["RISK_REDUCTION_NEVER_BLOCKED"],
        })

    _assert_disarmed()
    now = _timestamp_ms(now_ms, "now_ms")
    sym = _validate_symbol(asset, "asset")
    _check_no_drift(sym, g2_cex_destination)

    ann_ms = _timestamp_ms(unlock_announced_ms, "unlock_announced_ms")
    unlock_ms = _timestamp_ms(unlock_timestamp_ms, "unlock_timestamp_ms")
    if unlock_ms < ann_ms:
        raise MemeExpansionError("unlock_timestamp_ms cannot precede unlock_announced_ms")

    shift_days = _strict_int(placebo_shift_days, "placebo_shift_days", minimum=7, maximum=180)
    placebo_flag = _strict_bool(is_placebo_window, "is_placebo_window")
    lead_max_h = _pos(pre_unlock_lead_hours_max, "pre_unlock_lead_hours_max")
    lead_min_h = _nonneg(pre_unlock_lead_hours_min, "pre_unlock_lead_hours_min")
    if lead_min_h >= lead_max_h:
        raise MemeExpansionError("pre_unlock_lead_hours_min must be < pre_unlock_lead_hours_max")

    placebo_window_start_ms = unlock_ms + shift_days * DAY_MS - int(lead_max_h * D(HOUR_MS))
    placebo_window_end_ms = unlock_ms + shift_days * DAY_MS

    # Strict causality: unannounced unlock cannot enter a decision
    if ann_ms > now:
        return to_wire({
            "module": "M10",
            "asset": sym,
            "visible": False,
            "window_role": "INVISIBLE_FUTURE",
            "action": "INVISIBLE_FUTURE_UNLOCK",
            "direction": 0,
            "hours_to_unlock": ZERO,
            "g2_thermal_confirmed": False,
            "g2_inflow_usd": ZERO,
            "approved_short_notional_usd": ZERO,
            "net_expected_edge_bp": ZERO,
            "placebo_window_start_ms": placebo_window_start_ms,
            "placebo_window_end_ms": placebo_window_end_ms,
            "risk_reduction_immune": False,
            "reject_reasons": ["UNLOCK_NOT_YET_ANNOUNCED"],
        })

    _check_freshness(observed_ms, now, max_age_ms, label="m10_unlock")
    unlock_pct = _unit(unlock_pct_circulating_float, "unlock_pct_circulating_float")
    unlock_usd = _pos(unlock_notional_usd, "unlock_notional_usd")
    adv_usd = _pos(adv_24h_usd, "adv_24h_usd")
    depth_usd = _nonneg(hl_perp_depth_usd, "hl_perp_depth_usd")
    desired_usd = _pos(desired_short_notional_usd, "desired_short_notional_usd")
    hl_fund = _d(hl_hourly_funding_rate, "hl_hourly_funding_rate", minimum=D("-0.05"), maximum=D("0.05"))
    borrow_apr = _nonneg(borrow_apr_pct, "borrow_apr_pct")
    hl_avail = _strict_bool(hl_perp_available, "hl_perp_available")
    taker_bp = _nonneg(hl_taker_fee_side_bp, "hl_taker_fee_side_bp")
    slip_bp = _nonneg(slippage_side_bp, "slippage_side_bp")
    min_u_pct = _unit(min_unlock_pct_float, "min_unlock_pct_float")
    min_depth = _pos(min_hl_depth_usd, "min_hl_depth_usd")
    max_part = _d(max_depth_participation, "max_depth_participation", minimum=D("0.005"), maximum=D("0.20"))
    max_carry = _nonneg(max_carry_cost_bp, "max_carry_cost_bp")
    min_edge = _nonneg(min_net_edge_bp, "min_net_edge_bp")
    stop_pct = _d(hard_stop_pct, "hard_stop_pct", minimum=D("0.01"), maximum=D("0.25"))

    with localcontext(CALC_CTX):
        hours_to_unlock = D(unlock_ms - now) / D(HOUR_MS)

    # Wire G2 on-chain thermal inflows directly through apex.ground_truth.thermal_and_onchain
    g2_events: List[_ground_truth.UnlockCexInflowEvent | Mapping[str, Any]] = []
    if g2_inflow_events is not None:
        if isinstance(g2_inflow_events, (str, bytes)) or not isinstance(g2_inflow_events, Sequence):
            raise MemeExpansionError("g2_inflow_events must be a sequence")
        g2_events.extend(g2_inflow_events)
    elif g2_team_cex_inflow_usd is not None:
        inflow_val = _nonneg(g2_team_cex_inflow_usd, "g2_team_cex_inflow_usd")
        if inflow_val > ZERO:
            ev_ts = observed_ms if g2_event_ts_ms is None else _timestamp_ms(g2_event_ts_ms, "g2_event_ts_ms")
            mcap_val = (
                _pos(g2_circulating_mcap_usd, "g2_circulating_mcap_usd")
                if g2_circulating_mcap_usd is not None
                else max(unlock_usd * D("10"), adv_usd * D("5"))
            )
            g2_events.append(
                _ground_truth.UnlockCexInflowEvent(
                    event_id=f"m10-{sym}-{ev_ts}",
                    token=sym,
                    wallet_label="team_or_investor_vesting",
                    wallet_role=_strict_str(g2_wallet_role, "g2_wallet_role").upper(),
                    cex_destination=_strict_str(g2_cex_destination, "g2_cex_destination").lower(),
                    inflow_usd=inflow_val,
                    circulating_mcap_usd=mcap_val,
                    daily_volume_usd=adv_usd,
                    upcoming_unlock_pct_supply=unlock_pct,
                    hours_to_unlock=max(ZERO, hours_to_unlock),
                    event_ts_ms=ev_ts,
                )
            )

    g2_confirmed = False
    g2_inflow_usd = ZERO
    g2_vol_ratio = ZERO
    g2_severity = ZERO
    if g2_events:
        try:
            g2_report = _ground_truth.score_g2_unlock_inflows(g2_events, decision_ts_ms=now, cfg=M10_DEFAULT_G2_CFG)
        except ValueError as exc:
            raise MemeExpansionError(f"G2 thermal inflow validation failed: {exc}") from exc
        tok_sig = g2_report["signals"].get(sym)
        if tok_sig is not None:
            g2_confirmed = bool(tok_sig["triggered"])
            g2_inflow_usd = _nonneg(tok_sig["total_inflow_usd"], "g2.total_inflow_usd")
            g2_vol_ratio = _nonneg(tok_sig["inflow_to_daily_vol_ratio"], "g2.inflow_to_daily_vol_ratio")
            g2_severity = _unit(tok_sig["severity_score"], "g2.severity_score")

    with localcontext(CALC_CTX):
        unlock_to_adv = unlock_usd / adv_usd
        hold_hours = lead_max_h if placebo_flag else max(lead_min_h, min(max(ZERO, hours_to_unlock), lead_max_h))

        # Signed funding drag for a SHORT: positive HL funding is a credit (negative drag); negative funding costs the short
        net_funding_drag_bp = (-hl_fund) * hold_hours * BPS
        borrow_cost_bp = borrow_apr * HUNDRED * hold_hours / D("8760")
        carry_cost_bp = net_funding_drag_bp + borrow_cost_bp
        exec_cost_bp = TWO * (taker_bp + slip_bp)

        gross_pressure_bp = min(
            D("600"),
            unlock_pct * D("4000")
            + min(D("3"), unlock_to_adv) * D("80")
            + min(ONE, g2_vol_ratio * D("5")) * D("150"),
        )
        net_edge_bp = gross_pressure_bp - exec_cost_bp - carry_cost_bp

        depth_cap_usd = depth_usd * max_part
        unlock_cap_usd = unlock_usd * D("0.05")
        raw_short_usd = min(desired_usd, depth_cap_usd, unlock_cap_usd) if (hl_avail and depth_usd >= min_depth) else ZERO

    reject_reasons: List[str] = []
    if placebo_flag:
        window_role = "PLACEBO_CONTROL"
    elif hours_to_unlock <= ZERO:
        window_role = "POST_UNLOCK"
        reject_reasons.append("UNLOCK_ALREADY_OCCURRED")
    elif hours_to_unlock < lead_min_h:
        window_role = "TOO_CLOSE_TO_UNLOCK"
        reject_reasons.append("BELOW_MIN_PRE_UNLOCK_LEAD")
    elif hours_to_unlock > lead_max_h:
        window_role = "OUTSIDE_LEAD_WINDOW"
        reject_reasons.append("OUTSIDE_PRE_UNLOCK_LEAD_WINDOW")
    else:
        window_role = "PRE_UNLOCK_LEAD"

    if not hl_avail:
        reject_reasons.append("HL_PERP_UNAVAILABLE")
    if depth_usd < min_depth:
        reject_reasons.append("INSUFFICIENT_HL_PERP_DEPTH")
    if unlock_pct < min_u_pct:
        reject_reasons.append("UNLOCK_PCT_BELOW_MIN_FLOAT_SHARE")
    if not g2_confirmed and not placebo_flag:
        reject_reasons.append("G2_TEAM_CEX_THERMAL_INFLOW_UNCONFIRMED")
    if carry_cost_bp > max_carry:
        reject_reasons.append("FUNDING_AND_BORROW_COST_TOO_HIGH")
    if net_edge_bp < min_edge:
        reject_reasons.append("NET_EXPECTED_EDGE_BELOW_HURDLE")
    if raw_short_usd < D("10"):
        reject_reasons.append("APPROVED_SHORT_BELOW_MIN_ORDER")

    if not reject_reasons:
        act = "PLACEBO_CONTROL_SHORT_SHADOW" if placebo_flag else "ENTER_M10_UNLOCK_SHORT_SHADOW"
        direction = -1
        approved_short = raw_short_usd
    else:
        act = "SKIP"
        direction = 0
        approved_short = ZERO

    return to_wire({
        "module": "M10",
        "asset": sym,
        "visible": True,
        "window_role": window_role,
        "is_placebo_window": placebo_flag,
        "action": act,
        "direction": direction,
        "hours_to_unlock": _q(hours_to_unlock, Q2),
        "pre_unlock_lead_hours_min": _q(lead_min_h, Q2),
        "pre_unlock_lead_hours_max": _q(lead_max_h, Q2),
        "placebo_shift_days": shift_days,
        "placebo_window_start_ms": placebo_window_start_ms,
        "placebo_window_end_ms": placebo_window_end_ms,
        "in_placebo_window": placebo_window_start_ms <= now < placebo_window_end_ms,
        "unlock_pct_circulating_float": _q(unlock_pct, Q6),
        "unlock_to_adv_ratio": _q(unlock_to_adv, Q4),
        "g2_thermal_wired": True,
        "g2_thermal_confirmed": g2_confirmed,
        "g2_inflow_usd": _q(g2_inflow_usd, Q2),
        "g2_inflow_to_adv_ratio": _q(g2_vol_ratio, Q4),
        "g2_severity_score": _q(g2_severity, Q4),
        "hl_perp_depth_usd": _q(depth_usd, Q2),
        "depth_cap_usd": _q(depth_cap_usd, Q2),
        "approved_short_notional_usd": _q(approved_short, Q2),
        "hard_stop_pct": _q(stop_pct, Q4),
        "gross_unlock_pressure_bp": _q(gross_pressure_bp, Q2),
        "exec_cost_bp": _q(exec_cost_bp, Q2),
        "net_funding_drag_bp": _q(net_funding_drag_bp, Q2),
        "borrow_cost_bp": _q(borrow_cost_bp, Q2),
        "total_carry_cost_bp": _q(carry_cost_bp, Q2),
        "net_expected_edge_bp": _q(net_edge_bp, Q2),
        "risk_reduction_immune": False,
        "reject_reasons": reject_reasons,
    })


# ---------------------------------------------------------------------------
# Unified Dispatcher + Causal prefix_sha256 Lookahead-Shuffling Proof Harness
# ---------------------------------------------------------------------------
_MODULE_EVALUATORS = {
    "M7": evaluate_m7_launchpad_sniper,
    "M8": evaluate_m8_cex_listing_sniper,
    "M9": evaluate_m9_kol_wallet_copy,
    "M10": evaluate_m10_unlock_thermal_short,
}


@dataclass(frozen=True)
class ExpansionFrame:
    """One arrival-stamped candidate observation in a chronological tape."""
    available_ms: int
    payload: Mapping[str, Any]

    def __post_init__(self) -> None:
        _timestamp_ms(self.available_ms, "available_ms")
        if not isinstance(self.payload, Mapping):
            raise MemeExpansionError("ExpansionFrame.payload must be a mapping")


def evaluate_module_signal(module: str, payload: Mapping[str, Any], *, now_ms: int) -> Dict[str, Any]:
    """Dispatch a single causal decision for M7, M8, M9, or M10."""
    if module not in _MODULE_EVALUATORS:
        raise MemeExpansionError(f"unknown Meme Desk expansion module: {module!r}")
    if not isinstance(payload, Mapping):
        raise MemeExpansionError("payload must be a mapping")
    now = _timestamp_ms(now_ms, "now_ms")
    try:
        return _MODULE_EVALUATORS[module](now_ms=now, **dict(payload))
    except MemeExpansionError:
        raise
    except (TypeError, KeyError, ValueError, DecimalException) as exc:
        raise MemeExpansionError(f"{module} evaluation error: {exc}") from exc


def _evaluate_causal_prefix(
    module: str,
    frames: Sequence[ExpansionFrame],
    cutoff_ms: int,
) -> List[List[Any]]:
    chosen = sorted(
        (frame for frame in frames if _timestamp_ms(frame.available_ms, "available_ms") <= cutoff_ms),
        key=lambda f: f.available_ms,
    )
    series: List[List[Any]] = []
    for frame in chosen:
        decision = evaluate_module_signal(module, frame.payload, now_ms=frame.available_ms)
        series.append([frame.available_ms, decision])
    # Canonical sort makes simultaneous-timestamp ordering immaterial
    series.sort(key=lambda item: (item[0], _sha256_wire(item[1])))
    return series


def _leaky_evaluate_prefix(
    module: str,
    frames: Sequence[ExpansionFrame],
    cutoff_ms: int,
) -> List[List[Any]]:
    """Deliberately leaky one-step-future evaluator peeking at the earliest suffix frame."""
    prefix_series = _evaluate_causal_prefix(module, frames, cutoff_ms)
    suffix = sorted(
        (frame for frame in frames if frame.available_ms > cutoff_ms),
        key=lambda f: f.available_ms,
    )
    if prefix_series:
        last_ts, last_dec = prefix_series[-1]
        if suffix:
            nxt = suffix[0]
            peek = hashlib.sha256(
                repr((nxt.available_ms, sorted(nxt.payload.items(), key=lambda kv: str(kv[0])))).encode("utf-8")
            ).hexdigest()[:16]
        else:
            peek = "NONE"
        prefix_series[-1] = [last_ts, {**last_dec, "_leaky_future_peek": peek}]
    return prefix_series


def prove_module_causality(
    module: str,
    frames: Sequence[ExpansionFrame],
    *,
    cutoff_ms: int,
    origin: str = "SYNTHETIC_VERIFICATION_TAPE",
    tape_evaluator: Optional[Any] = None,
) -> Dict[str, Any]:
    """Prove strict prefix causality via suffix truncation, poisoning, shuffling, and leaky control.

    Passes ONLY when:
      1. ``prefix_sha256 == truncated_prefix_sha256 == shuffled_prefix_sha256`` (future suffix
         truncation, NaN/Inf poisoning, and deterministic shuffling never alter any prefix decision).
      2. ``active_prefix_signals >= 1`` (non-vacuous: at least one active directional or protective
         signal fires in the prefix).
      3. ``leaky_control_caught is True`` (the deliberately leaky negative control MUST diverge
         across full vs truncated AND full vs suffix-perturbed histories).
    """
    if module not in _MODULE_EVALUATORS:
        raise MemeExpansionError(f"unknown module for causal proof: {module!r}")
    cutoff = _timestamp_ms(cutoff_ms, "cutoff_ms")
    prefix_frames = [f for f in frames if f.available_ms <= cutoff]
    suffix_frames = [f for f in frames if f.available_ms > cutoff]
    if not prefix_frames:
        raise MemeExpansionError(f"{module}: causal proof requires at least one prefix frame")
    if not suffix_frames:
        raise MemeExpansionError(f"{module}: causal proof requires at least one suffix frame for perturbation")

    poisoned_suffix = [
        ExpansionFrame(f.available_ms, {"poison_future": "NaN", "bad_inf": "Infinity", "seq": idx})
        for idx, f in enumerate(suffix_frames)
    ]
    mutated_frames = [*prefix_frames, *poisoned_suffix, ExpansionFrame(cutoff + 1, {"extra_future": "NaN"})]
    rng = random.Random(20261130)
    rng.shuffle(mutated_frames)

    eval_fn = _evaluate_causal_prefix if tape_evaluator is None else tape_evaluator
    full_series = eval_fn(module, frames, cutoff)
    trunc_series = eval_fn(module, prefix_frames, cutoff)
    shuf_series = eval_fn(module, mutated_frames, cutoff)

    full_sha = _sha256_wire(full_series)
    trunc_sha = _sha256_wire(trunc_series)
    shuf_sha = _sha256_wire(shuf_series)

    prefix_invariant = full_sha == trunc_sha == shuf_sha
    active_count = sum(
        1
        for _, dec in full_series
        if dec.get("direction", 0) != 0
        or dec.get("front_exit_triggered") is True
        or dec.get("short_cover_triggered") is True
    )
    non_vacuous = active_count >= 1

    leaky_full = _sha256_wire(_leaky_evaluate_prefix(module, frames, cutoff))
    leaky_trunc = _sha256_wire(_leaky_evaluate_prefix(module, prefix_frames, cutoff))
    leaky_perturbed = _sha256_wire(_leaky_evaluate_prefix(module, mutated_frames, cutoff))
    leaky_caught = (leaky_full != leaky_trunc) and (leaky_full != leaky_perturbed)

    passed = prefix_invariant and non_vacuous and leaky_caught
    return to_wire({
        "module": module,
        "cutoff_ms": cutoff,
        "prefix_count": len(full_series),
        "suffix_count": len(suffix_frames),
        "active_prefix_signals": active_count,
        "prefix_sha256": full_sha,
        "truncated_prefix_sha256": trunc_sha,
        "shuffled_prefix_sha256": shuf_sha,
        "prefix_invariant": prefix_invariant,
        "non_vacuous": non_vacuous,
        "leaky_control_caught": leaky_caught,
        "leaky_clean_sha256": leaky_full,
        "leaky_truncated_sha256": leaky_trunc,
        "leaky_perturbed_sha256": leaky_perturbed,
        "proof_passed": passed,
        "proof_input_origin": origin,
    })


# ---------------------------------------------------------------------------
# Read-only local disk discovery (worktree .git pointer + APEX_DATA_DIR override)
# ---------------------------------------------------------------------------
def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _main_checkout_of(root: Path) -> Optional[Path]:
    """Resolve ``<main>`` when ``root`` is a git worktree whose ``.git`` file points into ``worktrees/``."""
    marker = root / ".git"
    try:
        if marker.is_file():
            text = marker.read_text(encoding="utf-8", errors="replace").strip()
            if text.startswith("gitdir:"):
                gitdir = Path(text.split(":", 1)[1].strip())
                if not gitdir.is_absolute():
                    gitdir = (root / gitdir).resolve()
                if gitdir.parent.name == "worktrees":
                    return gitdir.parent.parent.parent
    except OSError:
        return None
    return None


def _discover_dir(explicit: Any, env_name: str, leaf: str) -> Optional[Path]:
    if explicit is not None:
        p = Path(explicit)
        return p if p.is_dir() else None
    candidates: List[Path] = []
    env_val = os.environ.get(env_name)
    if env_val:
        candidates.append(Path(env_val))
    root = _repo_root()
    candidates.append(root / leaf)
    main = _main_checkout_of(root)
    if main is not None:
        candidates.append(main / leaf)
    for cand in candidates:
        try:
            if cand.is_dir():
                return cand
        except OSError:
            continue
    return None


def discover_data_dir(explicit: Any = None) -> Optional[Path]:
    return _discover_dir(explicit, "APEX_DATA_DIR", "data")


def discover_state_dir(explicit: Any = None) -> Optional[Path]:
    return _discover_dir(explicit, "APEX_STATE_DIR", "state")


def _read_strict_json(path: Path, limit: int = 8 * 1024 * 1024) -> Optional[Any]:
    try:
        if any(part in _FORBIDDEN_STATE_PARTS for part in path.parts) or path.is_symlink() or not path.is_file():
            return None
        if path.stat().st_size > limit:
            return None
        raw = path.read_text(encoding="utf-8-sig")

        def _no_dupes(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
            out: Dict[str, Any] = {}
            for k, v in pairs:
                if k in out:
                    raise ValueError("duplicate key")
                out[k] = v
            return out

        def _no_const(name: str) -> Any:
            raise ValueError(f"non-finite JSON constant: {name}")

        return json.loads(raw, object_pairs_hook=_no_dupes, parse_constant=_no_const, parse_float=Decimal)
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def scan_local_unlock_schedules(
    data_dir: Optional[Path],
    *,
    min_unlock_pct: Decimal = D("0.01"),
    cooldown_days: int = 14,
    max_sample_events: int = 8,
) -> Dict[str, Any]:
    """Read-only inventory of local ``data/unlocks/*.parquet`` strictly inside the 2022-2024 dev window.

    Never reads bars on or after 2025-01-01 (sealed holdout) and never exposes OS host paths.
    """
    if data_dir is None or not (data_dir / "unlocks").is_dir():
        return to_wire({
            "available": False,
            "logical_source": "data/unlocks",
            "parquet_files_found": 0,
            "dev_window_events_ge_1pct": 0,
            "dev_window_coins_with_events": 0,
            "sealed_holdout_from_utc": "2025-01-01",
            "schedule_caveat": "NO_LOCAL_UNLOCK_ARCHIVE_FOUND",
            "sample_events": [],
        })

    unlock_dir = data_dir / "unlocks"
    files = sorted(p for p in unlock_dir.glob("*.parquet") if p.is_file() and not p.is_symlink())
    total_files = len(files)
    if total_files == 0:
        return to_wire({
            "available": False,
            "logical_source": "data/unlocks",
            "parquet_files_found": 0,
            "dev_window_events_ge_1pct": 0,
            "dev_window_coins_with_events": 0,
            "sealed_holdout_from_utc": "2025-01-01",
            "schedule_caveat": "EMPTY_LOCAL_UNLOCK_DIR",
            "sample_events": [],
        })

    try:
        import pyarrow.parquet as pq
    except ImportError:
        return to_wire({
            "available": True,
            "logical_source": "data/unlocks",
            "parquet_files_found": total_files,
            "dev_window_events_ge_1pct": 0,
            "dev_window_coins_with_events": 0,
            "sealed_holdout_from_utc": "2025-01-01",
            "schedule_caveat": "PYARROW_NOT_INSTALLED_FOR_PARQUET_SCAN",
            "sample_events": [],
        })

    dev_start = datetime(2022, 1, 1, tzinfo=timezone.utc)
    dev_end = datetime(2025, 1, 1, tzinfo=timezone.utc)
    total_events = 0
    coins_with_events = 0
    top_events: List[Tuple[Decimal, int, str]] = []

    for path in files:
        coin = path.stem.upper()
        try:
            tbl = pq.read_table(path)
            rows = tbl.to_pylist()
        except Exception:  # noqa: BLE001
            continue
        if not rows:
            continue
        ts_col = next((k for k in rows[0] if k != "unlocked"), None)
        if ts_col is None or "unlocked" not in rows[0]:
            continue

        # Sort ascending and strictly cap inside development window (< 2025-01-01)
        parsed: List[Tuple[int, Decimal]] = []
        for r in rows:
            raw_t = r.get(ts_col)
            raw_u = r.get("unlocked")
            if raw_t is None or raw_u is None:
                continue
            try:
                if hasattr(raw_t, "to_pydatetime"):
                    dt = raw_t.to_pydatetime()
                elif isinstance(raw_t, datetime):
                    dt = raw_t
                else:
                    continue
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                else:
                    dt = dt.astimezone(timezone.utc)
                if dt < dev_start or dt >= dev_end:
                    continue
                f_u = float(raw_u)
                if not math.isfinite(f_u) or f_u < 0.0:
                    continue
                u_val = Decimal(repr(f_u))
                if not u_val.is_finite() or u_val < ZERO:
                    continue
                ts_ms = int(dt.timestamp() * 1000)
                parsed.append((ts_ms, u_val))
            except (TypeError, ValueError, InvalidOperation):
                continue

        parsed.sort(key=lambda pair: pair[0])
        if len(parsed) < 2:
            continue

        coin_events = 0
        last_event_ms = -10 ** 18
        prev_u = parsed[0][1]
        for ts_ms, cur_u in parsed[1:]:
            if prev_u > ZERO and cur_u > prev_u:
                with localcontext(CALC_CTX):
                    frac = (cur_u - prev_u) / prev_u
                if frac >= min_unlock_pct and (ts_ms - last_event_ms) >= cooldown_days * DAY_MS:
                    coin_events += 1
                    total_events += 1
                    last_event_ms = ts_ms
                    top_events.append((_q(frac, Q6), ts_ms, coin))
            prev_u = cur_u
        if coin_events > 0:
            coins_with_events += 1

    # Prefer representative post-TGE cliff unlocks (1%..100%) sorted newest-first in the dev window
    cliff_events = [item for item in top_events if item[0] <= ONE]
    chosen_pool = cliff_events if cliff_events else top_events
    chosen_pool.sort(key=lambda item: (-item[1], -item[0], item[2]))
    samples = [
        {
            "asset": coin,
            "unlock_timestamp_ms": ts_ms,
            "unlock_pct_of_prior_unlocked": _dec_str(frac),
        }
        for frac, ts_ms, coin in chosen_pool[:max_sample_events]
    ]
    return to_wire({
        "available": True,
        "logical_source": "data/unlocks",
        "parquet_files_found": total_files,
        "dev_window_events_ge_1pct": total_events,
        "dev_window_coins_with_events": coins_with_events,
        "sealed_holdout_from_utc": "2025-01-01",
        "schedule_caveat": "LOCAL_DEFILLAMA_SCHEDULES_ARE_CURRENT_NOT_POINT_IN_TIME_AND_LACK_G2_CEX_INFLOWS",
        "sample_events": samples,
    })


def scan_local_listing_notices(data_dir: Optional[Path]) -> Dict[str, Any]:
    """Read-only count of local Binance listing notices strictly before 2025-01-01."""
    if data_dir is None or not (data_dir / "notices" / "listings.parquet").is_file():
        return to_wire({
            "available": False,
            "logical_source": "data/notices/listings.parquet",
            "dev_window_notices_count": 0,
            "spot_notices": 0,
            "perp_notices": 0,
            "sealed_holdout_from_utc": "2025-01-01",
            "caveat": "NO_LOCAL_LISTING_NOTICES_FOUND",
        })
    try:
        import pyarrow.parquet as pq
    except ImportError:
        return to_wire({
            "available": True,
            "logical_source": "data/notices/listings.parquet",
            "dev_window_notices_count": 0,
            "spot_notices": 0,
            "perp_notices": 0,
            "sealed_holdout_from_utc": "2025-01-01",
            "caveat": "PYARROW_NOT_INSTALLED",
        })
    path = data_dir / "notices" / "listings.parquet"
    if path.is_symlink():
        return to_wire({"available": False, "logical_source": "data/notices/listings.parquet", "dev_window_notices_count": 0})
    dev_start = datetime(2022, 1, 1, tzinfo=timezone.utc)
    dev_end = datetime(2025, 1, 1, tzinfo=timezone.utc)
    spot = perp = 0
    try:
        tbl = pq.read_table(path, columns=["released", "arm"])
        for row in tbl.to_pylist():
            raw_t = row.get("released")
            arm = str(row.get("arm") or "").strip().lower()
            if raw_t is None:
                continue
            dt = raw_t.to_pydatetime() if hasattr(raw_t, "to_pydatetime") else raw_t
            if not isinstance(dt, datetime):
                continue
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt.astimezone(timezone.utc)
            if dev_start <= dt < dev_end:
                if arm == "spot":
                    spot += 1
                elif arm == "perp":
                    perp += 1
    except Exception:  # noqa: BLE001
        return to_wire({
            "available": False,
            "logical_source": "data/notices/listings.parquet",
            "dev_window_notices_count": 0,
            "spot_notices": 0,
            "perp_notices": 0,
            "sealed_holdout_from_utc": "2025-01-01",
            "caveat": "PARQUET_READ_ERROR",
        })
    return to_wire({
        "available": True,
        "logical_source": "data/notices/listings.parquet",
        "dev_window_notices_count": spot + perp,
        "spot_notices": spot,
        "perp_notices": perp,
        "sealed_holdout_from_utc": "2025-01-01",
        "caveat": "BINANCE_ONLY_HISTORICAL_NOTICES_LACK_SECOND_LEVEL_DEPTH_UPBIT_COINBASE_OKX_BYBIT_FEEDS_PENDING",
    })


def read_fresh_h13_upbit_state(state_dir: Optional[Path], now_ms: int) -> Optional[Dict[str, Any]]:
    """Read local public ``state/venue_measurements.json`` for fresh H13 Upbit Kimchi telemetry."""
    if state_dir is None:
        return None
    doc = _read_strict_json(state_dir / "venue_measurements.json")
    if not isinstance(doc, dict):
        return None
    try:
        upbit = doc.get("upbit_kimchi")
        if (
            doc.get("schema") != "apex.venue_measurements_live.v1"
            or doc.get("read_only_public_data") is not True
            or doc.get("live_order_capable") is not False
            or doc.get("paper_shadow_only") is not True
            or not isinstance(upbit, dict)
            or upbit.get("available") is not True
            or upbit.get("data_origin") != "live_public"
        ):
            return None
        obs_ms = _timestamp_ms(doc["now_ms"], "venue_measurements.now_ms")
        _check_freshness(obs_ms, now_ms, HOUR_MS, label="upbit_kimchi")
        with localcontext(CALC_CTX):
            global_usd = _pos(upbit["btc_usdt"], "btc_usdt") * _pos(upbit["usdt_usd"], "usdt_usd")
        h13 = _detective.evaluate_signal(
            "H13",
            {
                "coin": "BTC",
                "telemetry_timestamp_ms": obs_ms,
                "upbit_price_krw": upbit["btc_krw"],
                "fx_krw_per_usd": upbit["usdkrw_daily_reference"],
                "global_price_usd": global_usd,
                "max_age_ms": HOUR_MS,
            },
            now_ms=now_ms,
        )
        return to_wire({
            "observed_ms": obs_ms,
            "kimchi_premium_pct": h13["kimchi_premium_pct"],
            "kimchi_premium_bp": h13["kimchi_premium_bp"],
            "sentiment_regime": h13["sentiment_regime"],
            "logical_source": "state/venue_measurements.json",
        })
    except (KeyError, TypeError, ValueError, DecimalException):
        return None


# ---------------------------------------------------------------------------
# Verification fixture tapes for M7-M10 causal proofs & shield boundary audit
# ---------------------------------------------------------------------------
def _build_verification_tapes(base_ms: int) -> Dict[str, Tuple[List[ExpansionFrame], int]]:
    """Deterministic arrival-stamped verification tapes for M7..M10 causal proofs.

    NOTE: Explicitly synthetic verification fixtures only (NEVER reported as real P&L).
    """
    t0 = base_ms - 6 * HOUR_MS
    t1 = t0 + HOUR_MS
    t2 = t0 + 2 * HOUR_MS
    t3 = t0 + 3 * HOUR_MS
    cutoff = t1

    # M7 tape: clean launchpad snipes across the 4 primary launchpads + H1/H2 veto cases
    m7_frames = [
        ExpansionFrame(t0, {
            "observed_ms": t0,
            "launch_ms": t0 - 2_000,
            "launchpad": "pump.fun",
            "curve_progress_pct": D("42"),
            "curve_velocity_pct_per_min": D("8.5"),
            "real_non_bundled_buyers": 36,
            "total_buyers": 40,
            "liquidity_locked": True,
            "creator_reputation_score": D("84"),
            "expected_capture_bp": D("900"),
            "priority_tip_sol": D("0.015"),
            "sol_price_usd": D("200"),
            "snipe_notional_usd": D("500"),
            "h1_inputs": {
                "volume_usd": D("4000"),
                "unique_traders": 80,
                "baseline_volume_per_trader_usd": D("100"),
                "circular_flow_ratio": D("0.02"),
                "shared_funder_ratio": D("0.05"),
                "volume_multiple": D("1.2"),
                "holder_growth_ratio": D("0.15"),
                "round_repeat_ratio": D("0.04"),
                "observed_ms": t0,
            },
            "h2_inputs": {
                "total_supply": D("1000"),
                "prev_cluster_balance": D("150"),
                "cluster_balance": D("150"),
                "largest_wallet_balance": D("40"),
                "previous_ms": t0 - 600_000,
                "observed_ms": t0,
            },
        }),
        ExpansionFrame(t1, {
            "observed_ms": t1,
            "launch_ms": t1 - 1_500,
            "launchpad": "believe_meteora_dbc",
            "curve_progress_pct": D("55"),
            "curve_velocity_pct_per_min": D("9.0"),
            "real_non_bundled_buyers": 30,
            "total_buyers": 35,
            "liquidity_locked": True,
            "creator_reputation_score": D("80"),
            "expected_capture_bp": D("950"),
            "priority_tip_sol": D("0.01"),
            "sol_price_usd": D("200"),
            "snipe_notional_usd": D("500"),
            "perp_listed": True,
            "h1_inputs": {
                "volume_usd": D("40000"),
                "unique_traders": 100,
                "baseline_volume_per_trader_usd": D("100"),
                "circular_flow_ratio": D("0.40"),
                "shared_funder_ratio": D("0.60"),
                "volume_multiple": D("4"),
                "holder_growth_ratio": D("0.005"),
                "round_repeat_ratio": D("0.60"),
                "observed_ms": t1,
            },
        }),
        ExpansionFrame(t2, {
            "observed_ms": t2,
            "launch_ms": t2 - 1_000,
            "launchpad": "raydium_launchlab",
            "curve_progress_pct": D("60"),
            "curve_velocity_pct_per_min": D("7.5"),
            "real_non_bundled_buyers": 42,
            "total_buyers": 45,
            "liquidity_locked": True,
            "creator_reputation_score": D("88"),
            "expected_capture_bp": D("850"),
            "priority_tip_sol": D("0.01"),
            "sol_price_usd": D("200"),
            "snipe_notional_usd": D("600"),
        }),
        ExpansionFrame(t3, {
            "observed_ms": t3,
            "launch_ms": t3 - 1_000,
            "launchpad": "moonshot",
            "curve_progress_pct": D("35"),
            "curve_velocity_pct_per_min": D("6.0"),
            "real_non_bundled_buyers": 25,
            "total_buyers": 30,
            "liquidity_locked": True,
            "creator_reputation_score": D("76"),
            "expected_capture_bp": D("800"),
            "priority_tip_sol": D("0.01"),
            "sol_price_usd": D("200"),
            "snipe_notional_usd": D("500"),
        }),
    ]

    # M8 tape: Upbit KRW listing inside chase window (H13 wired), Binance over-slippage refusal, Coinbase/OKX suffix
    m8_frames = [
        ExpansionFrame(t0, {
            "observed_ms": t0,
            "announced_at_ms": t0 - 12_000,
            "trading_open_ms": t0 + 2 * HOUR_MS,
            "cex_venue": "upbit_krw",
            "execution_venue": "hyperliquid_perp",
            "venue_liquidity_depth_usd": D("400000"),
            "desired_notional_usd": D("10000"),
            "observed_spread_jump_bp": D("350"),
            "bid_ask_spread_bp": D("12"),
            "h13_inputs": {
                "coin": "BTC",
                "telemetry_timestamp_ms": t0,
                "upbit_price_krw": D("147000000"),
                "fx_krw_per_usd": D("1400"),
                "global_price_usd": D("100000"),
                "max_age_ms": HOUR_MS,
            },
        }),
        ExpansionFrame(t1, {
            "observed_ms": t1,
            "announced_at_ms": t1 - 20_000,
            "trading_open_ms": t1 + 2 * HOUR_MS,
            "cex_venue": "binance_spot",
            "execution_venue": "hyperliquid_perp",
            "venue_liquidity_depth_usd": D("500000"),
            "desired_notional_usd": D("12000"),
            "observed_spread_jump_bp": D("980"),  # exceeds 900 bp peak slippage threshold -> refuse chase
            "bid_ask_spread_bp": D("10"),
        }),
        ExpansionFrame(t2, {
            "observed_ms": t2,
            "announced_at_ms": t2 - 15_000,
            "trading_open_ms": t2 + HOUR_MS,
            "cex_venue": "coinbase",
            "execution_venue": "hyperliquid_perp",
            "venue_liquidity_depth_usd": D("300000"),
            "desired_notional_usd": D("8000"),
            "observed_spread_jump_bp": D("150"),
        }),
        ExpansionFrame(t3, {
            "observed_ms": t3,
            "announced_at_ms": t3 - 10_000,
            "trading_open_ms": t3 + HOUR_MS,
            "cex_venue": "bybit",
            "execution_venue": "hyperliquid_perp",
            "venue_liquidity_depth_usd": D("250000"),
            "desired_notional_usd": D("5000"),
            "observed_spread_jump_bp": D("90"),
        }),
    ]

    # M9 tape: clean KOL copy + automatic front-exit offload + suffix
    clean_hist = [
        {"closed_ms": t0 - (i + 1) * DAY_MS, "gross_return_bp": D("650"), "copy_lag_slippage_bp": D("90"),
         "fee_bp": D("100"), "hold_seconds": D("300"), "dumped_on_followers": False}
        for i in range(6)
    ]
    m9_frames = [
        ExpansionFrame(t0, {
            "observed_ms": t0,
            "wallet_id": "kol_alpha_01",
            "historical_trades": clean_hist,
            "pool_depth_usd": D("250000"),
            "desired_copy_notional_usd": D("4000"),
            "copy_lag_ms": 450,
            "shared_funder_with_creator": False,
        }),
        ExpansionFrame(t1, {
            "observed_ms": t1,
            "wallet_id": "kol_alpha_01",
            "historical_trades": clean_hist,
            "pool_depth_usd": D("250000"),
            "desired_copy_notional_usd": D("4000"),
            "copy_lag_ms": 450,
            "position_open": True,
            "copied_wallet_initial_tokens": D("100000"),
            "copied_wallet_current_tokens": D("82000"),  # 18% offload -> triggers front exit!
            "copied_wallet_recent_sell_pct": D("0.18"),
        }),
        ExpansionFrame(t2, {
            "observed_ms": t2,
            "wallet_id": "kol_trap_02",
            "historical_trades": clean_hist,
            "pool_depth_usd": D("200000"),
            "desired_copy_notional_usd": D("3000"),
            "copy_lag_ms": 400,
            "shared_funder_with_creator": True,
        }),
        ExpansionFrame(t3, {
            "observed_ms": t3,
            "wallet_id": "kol_alpha_03",
            "historical_trades": clean_hist,
            "pool_depth_usd": D("300000"),
            "desired_copy_notional_usd": D("5000"),
            "copy_lag_ms": 350,
        }),
    ]

    # M10 tape: G2 thermal-confirmed pre-unlock short + placebo control + suffix
    m10_frames = [
        ExpansionFrame(t0, {
            "observed_ms": t0,
            "asset": "ALTCOIN",
            "unlock_announced_ms": t0 - 7 * DAY_MS,
            "unlock_timestamp_ms": t0 + 36 * HOUR_MS,
            "unlock_pct_circulating_float": D("0.045"),
            "unlock_notional_usd": D("8000000"),
            "adv_24h_usd": D("10000000"),
            "hl_perp_depth_usd": D("300000"),
            "desired_short_notional_usd": D("20000"),
            "hl_hourly_funding_rate": D("0.0001"),
            "borrow_apr_pct": D("0"),
            "g2_team_cex_inflow_usd": D("900000"),
            "g2_wallet_role": "TEAM",
            "g2_cex_destination": "binance",
            "g2_event_ts_ms": t0 - 1_800_000,
        }),
        ExpansionFrame(t1, {
            "observed_ms": t1,
            "asset": "ALTCOIN",
            "unlock_announced_ms": t1 - 7 * DAY_MS,
            "unlock_timestamp_ms": t1 + 35 * HOUR_MS,
            "unlock_pct_circulating_float": D("0.045"),
            "unlock_notional_usd": D("8000000"),
            "adv_24h_usd": D("10000000"),
            "hl_perp_depth_usd": D("300000"),
            "desired_short_notional_usd": D("20000"),
            "hl_hourly_funding_rate": D("0.0001"),
            "is_placebo_window": True,
        }),
        ExpansionFrame(t2, {
            "observed_ms": t2,
            "asset": "ALTCOIN",
            "unlock_announced_ms": t2 - 7 * DAY_MS,
            "unlock_timestamp_ms": t2 + 120 * HOUR_MS,  # outside 72h lead window
            "unlock_pct_circulating_float": D("0.045"),
            "unlock_notional_usd": D("8000000"),
            "adv_24h_usd": D("10000000"),
            "hl_perp_depth_usd": D("300000"),
            "desired_short_notional_usd": D("20000"),
            "g2_team_cex_inflow_usd": D("900000"),
            "g2_event_ts_ms": t2 - 600_000,
        }),
        ExpansionFrame(t3, {
            "observed_ms": t3,
            "asset": "ALTCOIN",
            "unlock_announced_ms": t3 - 7 * DAY_MS,
            "unlock_timestamp_ms": t3 + 24 * HOUR_MS,
            "unlock_pct_circulating_float": D("0.03"),
            "unlock_notional_usd": D("6000000"),
            "adv_24h_usd": D("10000000"),
            "hl_perp_depth_usd": D("250000"),
            "desired_short_notional_usd": D("15000"),
            "g2_team_cex_inflow_usd": D("750000"),
            "g2_event_ts_ms": t3 - 600_000,
        }),
    ]

    return {
        "M7": (m7_frames, cutoff),
        "M8": (m8_frames, cutoff),
        "M9": (m9_frames, cutoff),
        "M10": (m10_frames, cutoff),
    }


def _build_h1_h2_boundary_verification(now_ms: int) -> Dict[str, Any]:
    """Deterministic fixture verification of H2 strictly >25% boundary & short-cover behavior."""
    h2_exact_25 = evaluate_h1_h2_shield(
        now_ms=now_ms,
        perp_listed=True,
        short_open=False,
        h2_inputs={
            "total_supply": D("1000"),
            "prev_cluster_balance": D("250"),
            "cluster_balance": D("250"),
            "largest_wallet_balance": D("100"),
            "previous_ms": now_ms - HOUR_MS,
            "observed_ms": now_ms,
        },
    )
    h2_above_25 = evaluate_h1_h2_shield(
        now_ms=now_ms,
        perp_listed=True,
        short_open=False,
        h2_inputs={
            "total_supply": D("1000"),
            "prev_cluster_balance": D("270"),
            "cluster_balance": D("250.1"),
            "largest_wallet_balance": D("150"),
            "previous_ms": now_ms - HOUR_MS,
            "observed_ms": now_ms,
        },
    )
    h2_cover = evaluate_h1_h2_shield(
        now_ms=now_ms,
        perp_listed=True,
        short_open=True,
        h2_inputs={
            "total_supply": D("1000"),
            "prev_cluster_balance": D("140"),
            "cluster_balance": D("40"),
            "largest_wallet_balance": D("20"),
            "previous_ms": now_ms - HOUR_MS,
            "observed_ms": now_ms,
        },
    )
    return to_wire({
        "label": "SYNTHETIC_BOUNDARY_VERIFICATION_NOT_LIVE_PNL",
        "h2_exact_25pct_allow_long": h2_exact_25["allow_long"],
        "h2_exact_25pct_veto": h2_exact_25["h2_bundler_veto"],
        "h2_above_25pct_allow_long": h2_above_25["allow_long"],
        "h2_above_25pct_veto": h2_above_25["h2_bundler_veto"],
        "h2_above_25pct_flip_to_short": h2_above_25["flip_to_short_candidate"],
        "h2_cover_action": h2_cover["shield_action"],
        "h2_cover_triggered": h2_cover["short_cover_triggered"],
    })


# ---------------------------------------------------------------------------
# Unified Snapshot Builder & Tamper-Evident Verifier
# ---------------------------------------------------------------------------
PENDING_LIVE_FEEDS: Tuple[Dict[str, str], ...] = (
    {
        "feed": "solana_yellowstone_grpc_laserstream",
        "modules": "M7,M9",
        "status": "PENDING_OWNER_ACCOUNT_AND_EU_US_VPS",
        "needed_for": "Sub-50ms block-0 create/migration events across Pump.fun, LaunchLab, Moonshot, Believe/Meteora DBC",
    },
    {
        "feed": "jito_block_engine_tip_floor_stream",
        "modules": "M7,M9",
        "status": "PENDING_LIVE_STREAM",
        "needed_for": "Real-time Jito leader schedule and adaptive priority tip calibration",
    },
    {
        "feed": "cex_official_listing_announcement_websockets",
        "modules": "M8",
        "status": "PENDING_LIVE_SUBSCRIBER",
        "needed_for": "Second-level official listing timestamps for Upbit KRW, Binance Spot/Perp, Coinbase, OKX, Bybit",
    },
    {
        "feed": "kol_smart_wallet_realtime_tx_indexer",
        "modules": "M9",
        "status": "PENDING_LIVE_INDEXER",
        "needed_for": "Live wallet trade history net of copy lag, funding-graph hops, and offload front-exit triggers",
    },
    {
        "feed": "g2_team_vc_cex_deposit_thermal_feed",
        "modules": "M10",
        "status": "PENDING_LIVE_LABEL_FEED",
        "needed_for": "Real-time team/VC vesting wallet to CEX deposit spikes paired with point-in-time unlock schedules",
    },
    {
        "feed": "hyperliquid_l2_depth_and_funding_recorder",
        "modules": "M7,M8,M10",
        "status": "PENDING_CONTINUOUS_L2_ARCHIVE",
        "needed_for": "Contemporaneous HL perp book depth, slippage impact, and borrow/funding carry sizing",
    },
)


def build_meme_m7_m10_snapshot(
    *,
    data_dir: Optional[Path | str] = None,
    state_dir: Optional[Path | str] = None,
    now_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """Build the canonical viewer-safe, zero-float, SHA-256-sealed Wave 40-H snapshot."""
    _assert_disarmed()
    now = time.time_ns() // 1_000_000 if now_ms is None else _timestamp_ms(now_ms, "now_ms")
    resolved_data = discover_data_dir(data_dir)
    resolved_state = discover_state_dir(state_dir)

    unlock_inventory = scan_local_unlock_schedules(resolved_data)
    listing_inventory = scan_local_listing_notices(resolved_data)
    h13_live = read_fresh_h13_upbit_state(resolved_state, now)

    state_files_present: List[str] = []
    if resolved_state is not None:
        for fname in ("venue_measurements.json", "meme_shield_desk.json", "ground_truth_desk.json"):
            p = resolved_state / fname
            if p.is_file() and not p.is_symlink():
                state_files_present.append(f"state/{fname}")

    tapes = _build_verification_tapes(now)
    proofs: Dict[str, Dict[str, Any]] = {}
    for mod in MODULE_IDS:
        frames, cutoff = tapes[mod]
        origin = (
            "LOCAL_UNLOCK_INVENTORY_PLUS_SYNTHETIC_TAPE"
            if (mod == "M10" and unlock_inventory["available"])
            else "SYNTHETIC_VERIFICATION_TAPE"
        )
        proofs[mod] = prove_module_causality(mod, frames, cutoff_ms=cutoff, origin=origin)

    boundary_check = _build_h1_h2_boundary_verification(now)

    # Sample scenario outputs from the first prefix frame of each module (explicitly tagged as verification fixture)
    sample_decisions = {
        mod: evaluate_module_signal(mod, tapes[mod][0][0].payload, now_ms=tapes[mod][0][0].available_ms)
        for mod in MODULE_IDS
    }

    modules_section = {
        "M7": {
            "name": "Multi-Launchpad Block-0 Sniper + H1/H2 Shield",
            "primary_launchpads": list(M7_PRIMARY_LAUNCHPADS),
            "extended_launchpads": sorted(set(M7_LAUNCHPAD_PROFILES) - set(M7_PRIMARY_LAUNCHPADS)),
            "status": "ENGINE_VERIFIED_AWAITING_LIVE_GRPC_FEED",
            "h1_h2_shield_wired": True,
            "causal_proof": proofs["M7"],
            "verification_fixture_sample": {
                "label": "SYNTHETIC_VERIFICATION_FIXTURE_NOT_LIVE_PNL",
                "decision": sample_decisions["M7"],
            },
            "local_data_available": False,
            "pending_live_feeds": [
                "solana_yellowstone_grpc_laserstream",
                "jito_block_engine_tip_floor_stream",
            ],
        },
        "M8": {
            "name": "CEX-Listing Announcement Sniper + H13 Kimchi Multiplier",
            "cex_venues": sorted(M8_CEX_PROFILES),
            "status": "ENGINE_VERIFIED_AWAITING_LIVE_LISTING_FEEDS",
            "h13_kimchi_wired": True,
            "h13_live_public_state": h13_live,
            "causal_proof": proofs["M8"],
            "verification_fixture_sample": {
                "label": "SYNTHETIC_VERIFICATION_FIXTURE_NOT_LIVE_PNL",
                "decision": sample_decisions["M8"],
            },
            "local_data_available": bool(listing_inventory["available"]),
            "local_listing_inventory": listing_inventory,
            "pending_live_feeds": [
                "cex_official_listing_announcement_websockets",
                "hyperliquid_l2_depth_and_funding_recorder",
            ],
        },
        "M9": {
            "name": "KOL / Smart-Wallet Copy with Anti-Exit-Liquidity Guard",
            "status": "ENGINE_VERIFIED_AWAITING_LIVE_WALLET_INDEXER",
            "h1_shared_funder_veto_wired": True,
            "front_exit_offload_guard_wired": True,
            "causal_proof": proofs["M9"],
            "verification_fixture_sample": {
                "label": "SYNTHETIC_VERIFICATION_FIXTURE_NOT_LIVE_PNL",
                "decision": sample_decisions["M9"],
            },
            "local_data_available": False,
            "pending_live_feeds": [
                "kol_smart_wallet_realtime_tx_indexer",
                "solana_yellowstone_grpc_laserstream",
            ],
        },
        "M10": {
            "name": "Team / Investor Unlock & G2 On-Chain Thermal Short Engine",
            "status": (
                "ENGINE_VERIFIED_LOCAL_UNLOCK_ARCHIVE_DETECTED_AWAITING_G2_LIVE_FEED"
                if unlock_inventory["available"]
                else "ENGINE_VERIFIED_AWAITING_UNLOCK_AND_G2_FEEDS"
            ),
            "g2_thermal_wired": True,
            "causal_proof": proofs["M10"],
            "verification_fixture_sample": {
                "label": "SYNTHETIC_VERIFICATION_FIXTURE_NOT_LIVE_PNL",
                "decision": sample_decisions["M10"],
            },
            "local_data_available": bool(unlock_inventory["available"]),
            "local_unlock_inventory": unlock_inventory,
            "pending_live_feeds": [
                "g2_team_vc_cex_deposit_thermal_feed",
                "hyperliquid_l2_depth_and_funding_recorder",
            ],
        },
    }

    causal_passed = sum(1 for mod in MODULE_IDS if proofs[mod]["proof_passed"])
    leaky_caught = sum(1 for mod in MODULE_IDS if proofs[mod]["leaky_control_caught"])

    contents = to_wire({
        "schema": SCHEMA,
        "wave": WAVE,
        "pillar": PILLAR,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "meme_desk_live_armed": MEME_DESK_LIVE_ARMED,
        "viewer_safe": True,
        "hard_lines_1_5_clean": True,
        "h1_h2_shield": {
            "engine": "apex.detective_file_h1_h16_engine",
            "h1_veto_score_threshold": H1_VETO_SCORE_THRESHOLD,
            "h1_short_score_threshold": H1_SHORT_SCORE_THRESHOLD,
            "h1_shared_funder_component_veto": H1_SHARED_FUNDER_COMPONENT_VETO,
            "h2_bundler_veto_strictly_gt_pct": H2_BUNDLER_VETO_PCT,
            "h2_cover_overhang_lte_pct": H2_COVER_OVERHANG_PCT,
            "h2_cover_velocity_gte_pct_per_hr": H2_COVER_VELOCITY_PCT_PER_HR,
            "boundary_verification": boundary_check,
        },
        "modules": modules_section,
        "local_data_vs_pending_feeds": {
            "local_data_root_detected": resolved_data is not None,
            "local_state_root_detected": resolved_state is not None,
            "local_state_artifacts_present": state_files_present,
            "local_unlocks": unlock_inventory,
            "local_listing_notices": listing_inventory,
            "h13_live_public_state": h13_live,
            "pending_live_feeds": list(PENDING_LIVE_FEEDS),
            "honesty_note": (
                "No live gRPC launchpad stream, live CEX listing WebSocket, real-time KOL tx indexer, "
                "or live G2 team-to-CEX label stream is active on this host; zero real-data P&L is claimed."
            ),
        },
        "summary": {
            "modules_built": len(MODULE_IDS),
            "module_ids": list(MODULE_IDS),
            "causal_proofs_passed": causal_passed,
            "negative_leaky_controls_caught": leaky_caught,
            "h1_h2_shield_wired": True,
            "h13_kimchi_wired": True,
            "g2_thermal_wired": True,
            "local_unlock_files_found": unlock_inventory["parquet_files_found"],
            "local_unlock_dev_events_found": unlock_inventory["dev_window_events_ge_1pct"],
            "local_listing_notices_found": listing_inventory["dev_window_notices_count"],
            "h13_live_measurement_fresh": h13_live is not None,
            "real_data_backtested_count": 0,
            "pending_live_feeds_count": len(PENDING_LIVE_FEEDS),
            "prefix_sha256": {mod: proofs[mod]["prefix_sha256"] for mod in MODULE_IDS},
        },
    })

    content_sha = _sha256_wire(contents)
    envelope = {**contents, "content_sha256": content_sha, "now_ms": now}
    _assert_viewer_safe(envelope)
    return {**envelope, "snapshot_sha256": _sha256_wire(envelope)}


def verify_meme_m7_m10_snapshot(doc: Mapping[str, Any]) -> bool:
    """Verify schema, safety invariants, zero-float JSON, viewer safety, and SHA-256 digests."""
    try:
        if (
            type(doc) is not dict
            or doc.get("schema") != SCHEMA
            or doc.get("paper_shadow_only") is not True
            or doc.get("live_order_capable") is not False
            or doc.get("meme_desk_live_armed") is not False
            or doc.get("viewer_safe") is not True
            or doc.get("hard_lines_1_5_clean") is not True
        ):
            return False
        if not _has_no_floats(doc):
            return False
        _timestamp_ms(doc["now_ms"], "now_ms")
        modules = doc.get("modules")
        summary = doc.get("summary")
        if not isinstance(modules, dict) or set(modules.keys()) != set(MODULE_IDS):
            return False
        if not isinstance(summary, dict) or summary.get("modules_built") != len(MODULE_IDS):
            return False
        if summary.get("h1_h2_shield_wired") is not True:
            return False
        passed = sum(
            1
            for mod in MODULE_IDS
            if isinstance(modules[mod].get("causal_proof"), dict)
            and modules[mod]["causal_proof"].get("proof_passed") is True
        )
        if summary.get("causal_proofs_passed") != passed:
            return False

        snap_sha = doc.get("snapshot_sha256")
        cont_sha = doc.get("content_sha256")
        if not isinstance(snap_sha, str) or not isinstance(cont_sha, str):
            return False

        envelope = {k: v for k, v in doc.items() if k != "snapshot_sha256"}
        _assert_viewer_safe(envelope)
        contents = {k: v for k, v in envelope.items() if k not in {"now_ms", "content_sha256"}}
        return (
            hmac.compare_digest(_sha256_wire(contents), cont_sha)
            and hmac.compare_digest(_sha256_wire(envelope), snap_sha)
        )
    except (TypeError, ValueError, KeyError, DecimalException, RecursionError):
        return False


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="APEX Wave 40-H Meme Desk M7-M10 Snapshot")
    parser.add_argument("--data-dir", default=None, help="Optional override for local data/ directory")
    parser.add_argument("--state-dir", default=None, help="Optional override for local state/ directory")
    parser.add_argument("--now-ms", type=int, default=None, help="Optional deterministic UTC epoch ms")
    parser.add_argument("--full", action="store_true", help="Print full canonical JSON snapshot")
    args = parser.parse_args(argv)

    snap = build_meme_m7_m10_snapshot(data_dir=args.data_dir, state_dir=args.state_dir, now_ms=args.now_ms)
    verified = verify_meme_m7_m10_snapshot(snap)
    if args.full:
        print(canonical_json(snap))
    else:
        print(
            canonical_json({
                "schema": snap["schema"],
                "verified": verified,
                "now_ms": snap["now_ms"],
                "snapshot_sha256": snap["snapshot_sha256"],
                "summary": snap["summary"],
            })
        )
    return 0 if verified else 1


if __name__ == "__main__":
    raise SystemExit(main())
