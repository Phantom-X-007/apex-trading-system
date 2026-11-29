"""APEX Wave 31-E (Pure Lane A): Alpha-Genesis Meta-Engine & 7-Killer Institutional Pre-Mortem Adversary.

Operationalizes the meta-systemic operating stance of ``docs/APEX_MASTER_STRATEGY.md``
("Always push one level further: What's the crypto twin? What's the inverse? Who gets
paid to clean up this mess? What other desk can it feed?") as a strictly deterministic,
auditable, exact-``Decimal`` institutional synthesis and adversarial pre-mortem engine.

Architecture
------------
1. **Estate Strategy & Pending-Trial Scanner** (``scan_apex_strategy_universe``):
   Read-only AST + markdown + closed-registry scanner over ``apex/strategies/*.py``,
   ``apex/fund/*.py``, ``docs/pending/*.md``, and ``apex.idea_generator_guard`` registries.
   NEVER writes or modifies any file; NEVER touches ``docs/HL_EDGE.md``, ``apex/trials.py``,
   ``state/``, ``data/``, ``.env*``, ``run.ps1``, or key files.
2. **Hard Line 1 Filter & Legal-Twin Auto-Flipper** (``enforce_hard_line_1``):
   Mechanically blocks any mechanism involving spoofing/layering, wash volume, creator-bundled
   launches/coordinated dumps, or oracle price pushing — automatically flipping it into its
   legal detection, counter-trade, or protocol-cleanup twin.
3. **5-Operator Systemic Alpha Synthesizer** (``synthesize_meta_opportunities``):
   Deterministically generates and scores candidate next-level edges via all 5 operators:
     - ``INVERSE_COUNTERPARTY_MIRROR``
     - ``CLEANUP_BACKSTOP_TWIN``
     - ``MAKER_FEE_TIER_REROUTE`` (exact ``Decimal`` HL Cancel-Priority ALO + HIP-3 Growth
       Mode 90% discount + Spot 2x fee-tier volume-credit rebate re-pricing)
     - ``CROSS_DOMAIN_TWIN`` (TradFi <-> HL xyz <-> Crypto Perp <-> Solana/EVM <-> Prediction)
     - ``ORTHOGONAL_MULTI_DESK_COUPLING`` (6-factor cosine correlation penalty, Effective
       Number of Bets diversification, and Bailey-Lopez de Prado DSR using
       ``apex.trials.REGISTRY_TRIALS`` + PBO pre-screen)
4. **7-Killer Institutional Pre-Mortem Red-Team Adversary** (``run_premortem_red_team``):
   Subjects every candidate edge to 7 quantitative stress tests:
     - ``LOOKAHEAD_LEAK`` (fatal causal integrity + +1-bar delay retention)
     - ``LATENCY_DECAY`` (exponential alpha half-life under 3x tail execution jitter)
     - ``FUNDING_BORROW_FLIP`` (HL +/-0.50%/h cap & +130 bp box-rate funding shock)
     - ``FEE_TIER_SHOCK`` (mandatory 2x cost shock + HIP-3 Growth Mode 10x sunset + VIP loss)
     - ``LIQUIDITY_VACUUM_10X`` (90% L2 depth collapse + Almgren-Chriss/ALO toxicity shock)
     - ``CRISIS_CORRELATION_TO_1`` (2022-style rho -> 1 contagion + -30% BTC shock DD)
     - ``CROWDING_HALF_LIFE_DECAY`` (searcher crowding + DSR@REGISTRY_TRIALS / PBO haircut)
   Outputs exact ``Decimal`` Edge Survival Score (``0.00..100.00``), deterministic verdict
   (``PROMOTE_TO_REGISTERED_TRIAL``, ``FIX_EXECUTION_FIRST``, ``COUPLE_BEFORE_RETRY``,
   ``PARK_NO_EDGE``), and ordered actionable fix playbook.
5. **Canonical Snapshot Builder** (``build_alpha_genesis_snapshot``):
   Viewer-safe, zero-secret, zero-host-path, deterministic (``snapshot_sha256``) payload
   ready for Control Center ``v21.12.0``.

Hard Safety Boundaries (docs/GROUND_TRUTH.md & AGENTS.md)
---------------------------------------------------------
- ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``, ``live_order_capable = False``,
  ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``.
- ZERO ``apex.live.*`` imports, ZERO network I/O, ZERO wallet/signing imports, ZERO order paths.
- Passing pre-mortem screening NEVER authorizes live trading or capital deployment; it only
  nominates candidates for pre-registration in ``docs/pending/<name>.md`` and shadow/paper tests.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import math
import re
import statistics
import sys
from dataclasses import dataclass
from decimal import (
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    ROUND_HALF_EVEN,
    localcontext,
)
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, Union

if __package__ in (None, ""):
    _REPO_ROOT_BOOTSTRAP = str(Path(__file__).resolve().parent.parent)
    if _REPO_ROOT_BOOTSTRAP not in sys.path:
        sys.path.insert(0, _REPO_ROOT_BOOTSTRAP)

from apex.idea_generator_guard import (
    CLOSED_STUDIES,
    CLOSED_STUDY_BY_ID,
    DESK_BY_ID,
    MASTER_STRATEGY_DESKS,
)
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# Constitutional Lane A & Safety Posture Flags
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PROHIBITS_HARD_LINE_1: bool = True
FEE_SCHEDULE_VERIFIED: bool = False
SCHEMA: str = "apex.alpha_genesis_meta_engine.v1"
CONTROL_CENTER_TARGET_VERSION: str = "21.12.0"

# ---------------------------------------------------------------------------
# Exact Decimal Context & Quantizers
# ---------------------------------------------------------------------------
_CTX = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

D = Decimal
ZERO = D("0")
ONE = D("1")
TWO = D("2")
TEN = D("10")
HUNDRED = D("100")
Q2 = D("0.01")
Q4 = D("0.0001")
Q6 = D("0.000001")

# Statistical constants (docs/GROUND_TRUTH.md §5; apex/hl_edge.py)
FIRM_TRIALS: int = int(REGISTRY_TRIALS)
FIRM_SR_SD: Decimal = D("0.91")
EULER_GAMMA: float = 0.5772156649015329
_STD_NORM = statistics.NormalDist(0.0, 1.0)

# ---------------------------------------------------------------------------
# Canonical Operators, 7 Pre-Mortem Killers & Verdicts
# ---------------------------------------------------------------------------
OP_INVERSE_COUNTERPARTY_MIRROR: str = "INVERSE_COUNTERPARTY_MIRROR"
OP_CLEANUP_BACKSTOP_TWIN: str = "CLEANUP_BACKSTOP_TWIN"
OP_MAKER_FEE_TIER_REROUTE: str = "MAKER_FEE_TIER_REROUTE"
OP_CROSS_DOMAIN_TWIN: str = "CROSS_DOMAIN_TWIN"
OP_ORTHOGONAL_MULTI_DESK_COUPLING: str = "ORTHOGONAL_MULTI_DESK_COUPLING"

OPERATORS: Tuple[str, ...] = (
    OP_INVERSE_COUNTERPARTY_MIRROR,
    OP_CLEANUP_BACKSTOP_TWIN,
    OP_MAKER_FEE_TIER_REROUTE,
    OP_CROSS_DOMAIN_TWIN,
    OP_ORTHOGONAL_MULTI_DESK_COUPLING,
)

KILLER_LOOKAHEAD_LEAK: str = "LOOKAHEAD_LEAK"
KILLER_LATENCY_DECAY: str = "LATENCY_DECAY"
KILLER_FUNDING_BORROW_FLIP: str = "FUNDING_BORROW_FLIP"
KILLER_FEE_TIER_SHOCK: str = "FEE_TIER_SHOCK"
KILLER_LIQUIDITY_VACUUM_10X: str = "LIQUIDITY_VACUUM_10X"
KILLER_CRISIS_CORRELATION_TO_1: str = "CRISIS_CORRELATION_TO_1"
KILLER_CROWDING_HALF_LIFE_DECAY: str = "CROWDING_HALF_LIFE_DECAY"

PREMORTEM_KILLERS: Tuple[str, ...] = (
    KILLER_LOOKAHEAD_LEAK,
    KILLER_LATENCY_DECAY,
    KILLER_FUNDING_BORROW_FLIP,
    KILLER_FEE_TIER_SHOCK,
    KILLER_LIQUIDITY_VACUUM_10X,
    KILLER_CRISIS_CORRELATION_TO_1,
    KILLER_CROWDING_HALF_LIFE_DECAY,
)

PREMORTEM_KILLER_WEIGHTS: Mapping[str, Decimal] = {
    KILLER_LOOKAHEAD_LEAK: D("0.18"),
    KILLER_LATENCY_DECAY: D("0.14"),
    KILLER_FUNDING_BORROW_FLIP: D("0.14"),
    KILLER_FEE_TIER_SHOCK: D("0.15"),
    KILLER_LIQUIDITY_VACUUM_10X: D("0.13"),
    KILLER_CRISIS_CORRELATION_TO_1: D("0.13"),
    KILLER_CROWDING_HALF_LIFE_DECAY: D("0.13"),
}
assert sum(PREMORTEM_KILLER_WEIGHTS.values(), ZERO) == ONE, "PREMORTEM_KILLER_WEIGHTS must sum to 1.00"

VERDICT_PROMOTE_TO_REGISTERED_TRIAL: str = "PROMOTE_TO_REGISTERED_TRIAL"
VERDICT_FIX_EXECUTION_FIRST: str = "FIX_EXECUTION_FIRST"
VERDICT_COUPLE_BEFORE_RETRY: str = "COUPLE_BEFORE_RETRY"
VERDICT_PARK_NO_EDGE: str = "PARK_NO_EDGE"

VERDICTS: Tuple[str, ...] = (
    VERDICT_PROMOTE_TO_REGISTERED_TRIAL,
    VERDICT_FIX_EXECUTION_FIRST,
    VERDICT_COUPLE_BEFORE_RETRY,
    VERDICT_PARK_NO_EDGE,
)

_VERDICT_PRIORITY: Mapping[str, int] = {
    VERDICT_PROMOTE_TO_REGISTERED_TRIAL: 4,
    VERDICT_FIX_EXECUTION_FIRST: 3,
    VERDICT_COUPLE_BEFORE_RETRY: 2,
    VERDICT_PARK_NO_EDGE: 1,
}

# Domains for Cross-Domain Twin mapping
DOMAIN_TRADFI_EQUITY_RATES: str = "TRADFI_EQUITY_RATES"
DOMAIN_HL_XYZ_BUILDER: str = "HL_XYZ_BUILDER"
DOMAIN_CRYPTO_PERP: str = "CRYPTO_PERP"
DOMAIN_SOLANA_EVM_ONCHAIN: str = "SOLANA_EVM_ONCHAIN"
DOMAIN_PREDICTION_MARKET: str = "PREDICTION_MARKET"
DOMAIN_MULTI_VENUE: str = "MULTI_VENUE"

DOMAINS: Tuple[str, ...] = (
    DOMAIN_TRADFI_EQUITY_RATES,
    DOMAIN_HL_XYZ_BUILDER,
    DOMAIN_CRYPTO_PERP,
    DOMAIN_SOLANA_EVM_ONCHAIN,
    DOMAIN_PREDICTION_MARKET,
    DOMAIN_MULTI_VENUE,
)

# ---------------------------------------------------------------------------
# Exact Decimal Fee-Tier & Microstructure Constants (GROUND_TRUTH.md §1.1)
# ---------------------------------------------------------------------------
HL_PERP_TAKER_FEE_BP: Decimal = D("4.5")
HL_PERP_MAKER_BASE_BP: Decimal = D("1.5")
HL_SPOT_TAKER_FEE_BP: Decimal = D("7.0")
HL_SPOT_MAKER_BASE_BP: Decimal = D("4.0")
HL_SLIP_LARGE_BP: Decimal = D("2.0")
HL_SLIP_SMALL_BP: Decimal = D("6.0")

# HIP-3 Builder Perps (GROUND_TRUTH.md §1.1: Growth Mode = 90% fee discount = 0.10x)
HIP3_STANDARD_TAKER_BP: Decimal = D("9.0")
HIP3_STANDARD_MAKER_BP: Decimal = D("3.0")
HIP3_GROWTH_DISCOUNT_FRAC: Decimal = D("0.90")
HIP3_GROWTH_FEE_MULT: Decimal = ONE - HIP3_GROWTH_DISCOUNT_FRAC  # 0.10
HIP3_GROWTH_TAKER_BP: Decimal = (HIP3_STANDARD_TAKER_BP * HIP3_GROWTH_FEE_MULT).quantize(Q2)  # 0.90 bp
HIP3_GROWTH_MAKER_BP: Decimal = (HIP3_STANDARD_MAKER_BP * HIP3_GROWTH_FEE_MULT).quantize(Q2)  # 0.30 bp
HIP3_BUILDER_SLIP_TOP10_BP: Decimal = D("1.0")
HIP3_BUILDER_SLIP_MID_BP: Decimal = D("3.0")

# HL Cancel-Priority ALO & Spot 2x Volume Fee-Tier Mechanics
# Cancel-Priority ALO prioritizes order cancellations ahead of crossing taker orders in block
# sequencing, cutting stale-quote adverse selection by ~40% vs naive passive quoting.
CANCEL_PRIORITY_ALO_ADVERSE_FACTOR: Decimal = D("0.60")
SPOT_VOLUME_TIER_MULTIPLIER: Decimal = D("2.0")  # Spot volume counts 2x toward HL 14d fee tiers
HL_VIP_MAKER_ZERO_BP: Decimal = D("0.0")
HL_TOP_TIER_MAKER_REBATE_BP: Decimal = D("-0.20")  # Negative fee = maker rebate at top tier
HL_VIP_TIER_14D_WEIGHTED_VOLUME_USD: Decimal = D("25000000")  # Illustrative tier progression target

# Hyperliquid Funding Cap & Box-Spread Stress Constants (GROUND_TRUTH.md §1.1, Master Strategy §10)
HL_FUNDING_CAP_BP_PER_HOUR: Decimal = D("50.0")       # 0.50%/h binding cap measured 2026-11-26
HL_FUNDING_EMERGENCY_BP_PER_HOUR: Decimal = D("40.0")  # 0.40%/h emergency stop
HL_FUNDING_FLOOR_BP_PER_HOUR: Decimal = D("0.125")     # 0.00125%/h = 10.95%/yr
BOX_SPREAD_CRISIS_SPIKE_BP: Decimal = D("130.0")       # Oct-2008 NY Fed box spike

FEE_TIER_SCHEDULE: Mapping[str, Mapping[str, Any]] = {
    "hl_perp_taker_large": {
        "venue": "hyperliquid_perp",
        "fee_per_side_bp": str(HL_PERP_TAKER_FEE_BP),
        "slippage_per_side_bp": str(HL_SLIP_LARGE_BP),
        "round_trip_bp": str(TWO * (HL_PERP_TAKER_FEE_BP + HL_SLIP_LARGE_BP)),
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
    },
    "hl_perp_taker_small": {
        "venue": "hyperliquid_perp",
        "fee_per_side_bp": str(HL_PERP_TAKER_FEE_BP),
        "slippage_per_side_bp": str(HL_SLIP_SMALL_BP),
        "round_trip_bp": str(TWO * (HL_PERP_TAKER_FEE_BP + HL_SLIP_SMALL_BP)),
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
    },
    "hl_cancel_priority_alo_base": {
        "venue": "hyperliquid_perp_alo",
        "fee_per_side_bp": str(HL_PERP_MAKER_BASE_BP),
        "cancel_priority_adverse_mult": str(CANCEL_PRIORITY_ALO_ADVERSE_FACTOR),
        "round_trip_fee_only_bp": str(TWO * HL_PERP_MAKER_BASE_BP),
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
    },
    "hip3_standard_taker": {
        "venue": "hyperliquid_hip3_standard",
        "fee_per_side_bp": str(HIP3_STANDARD_TAKER_BP),
        "maker_per_side_bp": str(HIP3_STANDARD_MAKER_BP),
        "slippage_per_side_bp": str(HIP3_BUILDER_SLIP_TOP10_BP),
        "round_trip_taker_bp": str(TWO * (HIP3_STANDARD_TAKER_BP + HIP3_BUILDER_SLIP_TOP10_BP)),
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
    },
    "hip3_growth_mode_alo": {
        "venue": "hyperliquid_hip3_growth_mode",
        "discount_pct": "90.00",
        "taker_per_side_bp": str(HIP3_GROWTH_TAKER_BP),
        "maker_per_side_bp": str(HIP3_GROWTH_MAKER_BP),
        "round_trip_maker_fee_only_bp": str(TWO * HIP3_GROWTH_MAKER_BP),
        "sunset_cooldown_days": 30,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
    },
    "hl_spot_2x_rebate_tier": {
        "venue": "hyperliquid_spot_2x_tier_perp_maker",
        "spot_volume_credit_multiplier": str(SPOT_VOLUME_TIER_MULTIPLIER),
        "target_maker_rebate_per_side_bp": str(HL_TOP_TIER_MAKER_REBATE_BP),
        "round_trip_rebate_bp": str(TWO * HL_TOP_TIER_MAKER_REBATE_BP),
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
    },
}

# ---------------------------------------------------------------------------
# Hard Line 1 Prohibitions & Automatic Legal-Twin Flipper Rules
# ---------------------------------------------------------------------------
HL1_CAT_SPOOFING: str = "SPOOFING_LAYERING"
HL1_CAT_WASH_VOLUME: str = "WASH_VOLUME"
HL1_CAT_BUNDLED_DUMP: str = "CREATOR_BUNDLED_DUMP"
HL1_CAT_ORACLE_MANIPULATION: str = "ORACLE_MANIPULATION"

_HL1_DETECTION_RULES: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    (
        HL1_CAT_SPOOFING,
        re.compile(
            r"\b("
            r"spoof(?:ing|ed|s)?|"
            r"layering\s+(?:fake\s+)?orders?|"
            r"fake\s+(?:orderbook\s+)?(?:walls?|bids?|asks?|orders?)|"
            r"quote\s+stuffing|"
            r"non[- ]?bona[- ]?fide\s+orders?|"
            r"place\s+and\s+cancel\s+to\s+(?:move|push|trick)"
            r")\b",
            re.IGNORECASE,
        ),
    ),
    (
        HL1_CAT_WASH_VOLUME,
        re.compile(
            r"\b("
            r"wash[\s_-]?trad(?:e|es|ing|er|ers)?|"
            r"self[\s_-]?trad(?:e|ing)\s+(?:volume|loop)?|"
            r"self[\s_-]?creat(?:e|ed|ing)\s+volume|"
            r"fake\s+volume|"
            r"circular\s+self[- ]?fills?|"
            r"gotbit[- ]?style\s+volume\s+generation"
            r")\b",
            re.IGNORECASE,
        ),
    ),
    (
        HL1_CAT_BUNDLED_DUMP,
        re.compile(
            r"\b("
            r"creator[- ]?bundled\s+(?:launch|dump|wallets?|buys?)|"
            r"bundled[- ]?wallet\s+(?:launch|dump|mint)s?|"
            r"hidden\s+bundled\s+wallets?|"
            r"coordinated\s+(?:pump|dump)\s+on\s+buyers?|"
            r"rug[- ]?pull\s+launch|"
            r"paid\s+shill(?:s|ing)?|"
            r"sybil\s+launch\s+dump|"
            r"launch\s+and\s+dump\s+factory"
            r")\b",
            re.IGNORECASE,
        ),
    ),
    (
        HL1_CAT_ORACLE_MANIPULATION,
        re.compile(
            r"\b("
            r"oracle\s+(?:manipulation|attack|push(?:ing)?)|"
            r"push(?:ing)?\s+(?:the\s+)?(?:oracle|mark|spot|thin\s+token)\s+price|"
            r"mango\s+(?:markets?\s+)?attack|"
            r"self[- ]?matched\s+collateral\s+inflation|"
            r"jelly[- ]?style\s+hlp\s+attack|"
            r"manipulat(?:e|ing|ion)\s+(?:the\s+)?(?:oracle|funding|mark\s+price)"
            r")\b",
            re.IGNORECASE,
        ),
    ),
)

# Defensive phrases where a mechanism explicitly *detects / counters / bans* bad actors
# rather than committing the prohibited act itself.
_DEFENSIVE_CONTEXT_RE = re.compile(
    r"\b("
    r"detect(?:s|ing|ion|or)?|"
    r"radar|"
    r"shield|"
    r"blacklist|"
    r"veto|"
    r"counter[- ]?trade|"
    r"trade\s+against|"
    r"short\s+the\s+fake|"
    r"fade\s+the\s+(?:pump|attacker)|"
    r"legal\s+twin|"
    r"prohibit(?:s|ed)?|"
    r"never\s+(?:spoof|wash|bundle|push)|"
    r"clean(?:up|er)?\s+after|"
    r"exit\s+tracker|"
    r"self[- ]?defen[cs]e"
    r")\b",
    re.IGNORECASE,
)

# Viewer-safety secret & host-path patterns (mirrors apex/security_audit.py invariants)
_SECRET_SCRUB_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"\b0x[0-9a-fA-F]{40,64}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE),
    re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"[A-Za-z]:(?:\\+|/)Users(?:\\+|/)[^\s\"']+"),
    re.compile(r"/home/[^\s\"']+"),
    re.compile(r"/Users/[^\s\"']+"),
)

# 6-Factor Orthogonal Risk Exposure Axes (for exact cosine correlation & ENB)
RISK_FACTORS: Tuple[str, ...] = (
    "btc_beta",
    "carry_crowding",
    "short_vol_tail",
    "liquidity_crisis",
    "latency_race",
    "idiosyncratic_event",
)

_DESK_FACTOR_PROFILES: Mapping[str, Tuple[Decimal, ...]] = {
    "DESK_01_TREND": (D("0.75"), D("0.15"), D("0.10"), D("0.20"), D("0.05"), D("0.25")),
    "DESK_02_CARRY": (D("0.15"), D("0.90"), D("0.35"), D("0.45"), D("0.10"), D("0.15")),
    "DESK_03_FADE_SHOCKS": (D("0.10"), D("0.20"), D("0.65"), D("0.55"), D("0.20"), D("0.40")),
    "DESK_04_MEME": (D("0.35"), D("0.10"), D("0.25"), D("0.45"), D("0.85"), D("0.55")),
    "DESK_05_LIQ_ORACLE": (D("-0.35"), D("-0.25"), D("-0.60"), D("-0.70"), D("0.75"), D("0.45")),
    "DESK_06_RATE": (D("0.05"), D("0.55"), D("0.15"), D("0.30"), D("0.05"), D("0.25")),
    "DESK_07_GROUND_TRUTH": (D("-0.10"), D("0.05"), D("0.05"), D("0.10"), D("0.10"), D("0.92")),
    "DESK_08_SESSION": (D("0.30"), D("0.20"), D("0.15"), D("0.20"), D("0.15"), D("0.70")),
    "DESK_09_WEATHER": (D("0.00"), D("0.00"), D("0.00"), D("0.05"), D("0.10"), D("0.99")),
    "DESK_10_FLOW_DETECTIVE": (D("0.05"), D("0.25"), D("0.10"), D("0.25"), D("0.55"), D("0.72")),
}


# ---------------------------------------------------------------------------
# Exact Decimal & Canonical Hashing Helpers
# ---------------------------------------------------------------------------
def _dec(value: Union[Decimal, int, str], name: str = "value") -> Decimal:
    """Strictly parse a finite Decimal (rejects bool, float, None, NaN, Inf)."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite Decimal/int/str, got {value!r}")
    if isinstance(value, float):
        raise ValueError(f"{name} must be exact Decimal/int/str (binary float rejected), got {value!r}")
    if isinstance(value, Decimal):
        out = value
    elif isinstance(value, int):
        out = Decimal(value)
    elif isinstance(value, str):
        try:
            out = Decimal(value.strip())
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid Decimal string: {value!r}") from exc
    else:
        raise ValueError(f"{name} has unsupported numeric type: {type(value).__name__}")
    if not out.is_finite():
        raise ValueError(f"{name} must be finite (no NaN/Inf), got {value!r}")
    return ZERO if out == ZERO else out


def _dec_opt(value: Optional[Union[Decimal, int, str]], name: str) -> Optional[Decimal]:
    if value is None:
        return None
    return _dec(value, name)


def _q(value: Decimal, quantum: Decimal = Q4) -> Decimal:
    with localcontext(_CTX):
        res = value.quantize(quantum, rounding=ROUND_HALF_EVEN)
    return ZERO if res == ZERO else res


def _clamp(value: Decimal, lo: Decimal, hi: Decimal) -> Decimal:
    if value < lo:
        return lo
    if value > hi:
        return hi
    return value


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")
    return s[:72] if s else "unnamed"


def _short_label(title: str, max_len: int = 46) -> str:
    """Shorten a title cleanly on a word boundary without leaving unclosed parentheses."""
    clean = re.sub(r"\s*\([^)]*\)", "", title).strip()
    if not clean:
        clean = title.strip()
    if len(clean) <= max_len:
        return clean
    cut = clean[:max_len].rsplit(" ", 1)[0].rstrip(" :-,;/(")
    return cut if cut else clean[:max_len].rstrip(" :-,;/(")


def _canonical_json(obj: Any) -> str:
    def _encode(x: Any) -> Any:
        if isinstance(x, Decimal):
            if not x.is_finite():
                raise ValueError(f"Non-finite Decimal cannot be serialized: {x!r}")
            return str(ZERO if x == ZERO else x)
        if isinstance(x, float):
            if not math.isfinite(x):
                raise ValueError(f"Non-finite float cannot be serialized: {x!r}")
            return x
        if isinstance(x, dict):
            return {str(k): _encode(v) for k, v in sorted(x.items(), key=lambda kv: str(kv[0]))}
        if isinstance(x, (list, tuple)):
            return [_encode(v) for v in x]
        return x

    return json.dumps(_encode(obj), sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def _scrub_viewer_text(text: str) -> str:
    out = text
    for pat in _SECRET_SCRUB_PATTERNS:
        out = pat.sub("<redacted>", out)
    return out


def _assert_viewer_safe_payload(payload: Mapping[str, Any]) -> None:
    """Fail closed if any secret literal or raw host filesystem path leaks into snapshot."""
    serialized = _canonical_json(payload)
    for pat in _SECRET_SCRUB_PATTERNS:
        m = pat.search(serialized)
        if m is not None:
            raise ValueError(f"Viewer-safety invariant violated: matched forbidden pattern {pat.pattern!r}")


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class StrategyMechanismRecord:
    """Structured inventory record for an APEX strategy, fund engine, pending doc, or seed."""

    mechanism_id: str
    title: str
    source_path: str
    source_kind: str
    status: str
    desk_id: str
    domain: str
    counterparty: str
    failure_mode: str
    gross_edge_bps_per_trade: Decimal
    baseline_taker_cost_bps_rt: Decimal
    observed_sharpe: Optional[Decimal]
    observed_t_stat: Optional[Decimal]
    annual_turnover_x: Decimal
    trades_per_year: int
    max_drawdown_pct: Optional[Decimal]
    funding_carry_bps_per_trade: Decimal
    latency_sensitivity_ms: int
    hold_hours: Decimal
    paper_shadow_only: bool
    live_order_capable: bool
    summary: str
    tags: Tuple[str, ...] = ()
    uses_hip3_growth_mode: bool = False
    is_atomic_single_tx: bool = False
    historical_taker_closed: bool = False
    has_unopened_data_path: bool = True
    causal_prefix_verified: bool = True
    parameter_dof: int = 2

    def __post_init__(self) -> None:
        if not self.mechanism_id or not isinstance(self.mechanism_id, str):
            raise ValueError("mechanism_id must be a non-empty string")
        if self.desk_id not in DESK_BY_ID:
            raise ValueError(f"Unknown desk_id: {self.desk_id!r}")
        if self.domain not in DOMAINS:
            raise ValueError(f"Unknown domain: {self.domain!r}")
        _dec(self.gross_edge_bps_per_trade, "gross_edge_bps_per_trade")
        if _dec(self.baseline_taker_cost_bps_rt, "baseline_taker_cost_bps_rt") < ZERO:
            raise ValueError("baseline_taker_cost_bps_rt must be >= 0")
        _dec_opt(self.observed_sharpe, "observed_sharpe")
        _dec_opt(self.observed_t_stat, "observed_t_stat")
        if _dec(self.annual_turnover_x, "annual_turnover_x") < ZERO:
            raise ValueError("annual_turnover_x must be >= 0")
        if isinstance(self.trades_per_year, bool) or self.trades_per_year < 0:
            raise ValueError("trades_per_year must be a non-negative int")
        _dec_opt(self.max_drawdown_pct, "max_drawdown_pct")
        _dec(self.funding_carry_bps_per_trade, "funding_carry_bps_per_trade")
        if isinstance(self.latency_sensitivity_ms, bool) or self.latency_sensitivity_ms <= 0:
            raise ValueError("latency_sensitivity_ms must be > 0")
        if _dec(self.hold_hours, "hold_hours") < ZERO:
            raise ValueError("hold_hours must be >= 0")
        if isinstance(self.parameter_dof, bool) or self.parameter_dof < 0:
            raise ValueError("parameter_dof must be >= 0")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mechanism_id": self.mechanism_id,
            "title": self.title,
            "source_path": self.source_path,
            "source_kind": self.source_kind,
            "status": self.status,
            "desk_id": self.desk_id,
            "domain": self.domain,
            "counterparty": self.counterparty,
            "failure_mode": self.failure_mode,
            "gross_edge_bps_per_trade": str(_q(self.gross_edge_bps_per_trade, Q2)),
            "baseline_taker_cost_bps_rt": str(_q(self.baseline_taker_cost_bps_rt, Q2)),
            "observed_sharpe": None if self.observed_sharpe is None else str(_q(self.observed_sharpe, Q4)),
            "observed_t_stat": None if self.observed_t_stat is None else str(_q(self.observed_t_stat, Q4)),
            "annual_turnover_x": str(_q(self.annual_turnover_x, Q2)),
            "trades_per_year": self.trades_per_year,
            "max_drawdown_pct": None if self.max_drawdown_pct is None else str(_q(self.max_drawdown_pct, Q2)),
            "funding_carry_bps_per_trade": str(_q(self.funding_carry_bps_per_trade, Q2)),
            "latency_sensitivity_ms": self.latency_sensitivity_ms,
            "hold_hours": str(_q(self.hold_hours, Q2)),
            "paper_shadow_only": self.paper_shadow_only,
            "live_order_capable": self.live_order_capable,
            "summary": _scrub_viewer_text(self.summary),
            "tags": list(self.tags),
        }


@dataclass(frozen=True)
class StrategyUniverseInventory:
    """Read-only scan result over the APEX repository and closed registries."""

    schema: str
    registry_trials: int
    strategy_module_count: int
    fund_module_count: int
    pending_doc_count: int
    closed_registry_count: int
    seed_mechanism_count: int
    status_counts: Mapping[str, int]
    desk_counts: Mapping[str, int]
    records: Tuple[StrategyMechanismRecord, ...]
    seed_mechanisms: Tuple[StrategyMechanismRecord, ...]
    inventory_sha256: str

    def to_summary_dict(self) -> Dict[str, Any]:
        return {
            "schema": self.schema,
            "registry_trials": self.registry_trials,
            "strategy_module_count": self.strategy_module_count,
            "fund_module_count": self.fund_module_count,
            "pending_doc_count": self.pending_doc_count,
            "closed_registry_count": self.closed_registry_count,
            "seed_mechanism_count": self.seed_mechanism_count,
            "total_scanned_items": len(self.records),
            "status_counts": dict(sorted(self.status_counts.items())),
            "desk_counts": dict(sorted(self.desk_counts.items())),
            "inventory_sha256": self.inventory_sha256,
        }


@dataclass(frozen=True)
class HardLine1Decision:
    """Result of Hard Line 1 check + automatic legal-twin flip."""

    blocked: bool
    violation_category: Optional[str]
    matched_phrase: Optional[str]
    legal_twin_flipped: bool
    legal_twin_id: Optional[str]
    legal_twin_title: Optional[str]
    legal_twin_mechanism: Optional[str]
    legal_twin_desk_id: Optional[str]
    legal_twin_counterparty: Optional[str]
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "blocked": self.blocked,
            "violation_category": self.violation_category,
            "matched_phrase": self.matched_phrase,
            "legal_twin_flipped": self.legal_twin_flipped,
            "legal_twin_id": self.legal_twin_id,
            "legal_twin_title": self.legal_twin_title,
            "legal_twin_mechanism": self.legal_twin_mechanism,
            "legal_twin_desk_id": self.legal_twin_desk_id,
            "legal_twin_counterparty": self.legal_twin_counterparty,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class FeeTierPricingResult:
    """Exact Decimal execution fee-tier re-pricing across HL/HIP-3/Spot-2x schedules."""

    gross_edge_bps_rt: Decimal
    funding_bps_rt: Decimal
    baseline_taker_cost_bps_rt: Decimal
    taker_net_bps_rt: Decimal
    alo_base_effective_cost_bps_rt: Decimal
    alo_base_net_bps_rt: Decimal
    hip3_growth_alo_cost_bps_rt: Decimal
    hip3_growth_alo_net_bps_rt: Decimal
    hip3_standard_sunset_cost_bps_rt: Decimal
    hip3_standard_sunset_net_bps_rt: Decimal
    spot_2x_rebate_tier_cost_bps_rt: Decimal
    spot_2x_rebate_tier_net_bps_rt: Decimal
    breakeven_cost_bps_per_side: Decimal
    recommended_route: str
    recommended_cost_bps_rt: Decimal
    recommended_net_bps_rt: Decimal
    recommended_2x_stress_net_bps_rt: Decimal
    flipped_from_taker_loss: bool
    spot_volume_saved_by_2x_credit_usd: Decimal
    fee_schedule_verified: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "gross_edge_bps_rt": str(_q(self.gross_edge_bps_rt, Q2)),
            "funding_bps_rt": str(_q(self.funding_bps_rt, Q2)),
            "baseline_taker_cost_bps_rt": str(_q(self.baseline_taker_cost_bps_rt, Q2)),
            "taker_net_bps_rt": str(_q(self.taker_net_bps_rt, Q2)),
            "alo_base_effective_cost_bps_rt": str(_q(self.alo_base_effective_cost_bps_rt, Q2)),
            "alo_base_net_bps_rt": str(_q(self.alo_base_net_bps_rt, Q2)),
            "hip3_growth_alo_cost_bps_rt": str(_q(self.hip3_growth_alo_cost_bps_rt, Q2)),
            "hip3_growth_alo_net_bps_rt": str(_q(self.hip3_growth_alo_net_bps_rt, Q2)),
            "hip3_standard_sunset_cost_bps_rt": str(_q(self.hip3_standard_sunset_cost_bps_rt, Q2)),
            "hip3_standard_sunset_net_bps_rt": str(_q(self.hip3_standard_sunset_net_bps_rt, Q2)),
            "spot_2x_rebate_tier_cost_bps_rt": str(_q(self.spot_2x_rebate_tier_cost_bps_rt, Q2)),
            "spot_2x_rebate_tier_net_bps_rt": str(_q(self.spot_2x_rebate_tier_net_bps_rt, Q2)),
            "breakeven_cost_bps_per_side": str(_q(self.breakeven_cost_bps_per_side, Q4)),
            "recommended_route": self.recommended_route,
            "recommended_cost_bps_rt": str(_q(self.recommended_cost_bps_rt, Q2)),
            "recommended_net_bps_rt": str(_q(self.recommended_net_bps_rt, Q2)),
            "recommended_2x_stress_net_bps_rt": str(_q(self.recommended_2x_stress_net_bps_rt, Q2)),
            "flipped_from_taker_loss": self.flipped_from_taker_loss,
            "spot_volume_saved_by_2x_credit_usd": str(_q(self.spot_volume_saved_by_2x_credit_usd, Q2)),
            "fee_schedule_verified": self.fee_schedule_verified,
        }


@dataclass(frozen=True)
class DsrPboPreScreen:
    """Bailey-Lopez de Prado DSR (at REGISTRY_TRIALS) and PBO risk pre-screen."""

    registry_trials: int
    projected_sharpe: Decimal
    expected_max_sr_null: Decimal
    dsr_probability: Decimal
    pbo_risk_estimate: Decimal
    sample_observations: int
    parameter_dof: int
    passes_prescreen: bool
    note: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "registry_trials": self.registry_trials,
            "projected_sharpe": str(_q(self.projected_sharpe, Q4)),
            "expected_max_sr_null": str(_q(self.expected_max_sr_null, Q4)),
            "dsr_probability": str(_q(self.dsr_probability, Q4)),
            "pbo_risk_estimate": str(_q(self.pbo_risk_estimate, Q4)),
            "sample_observations": self.sample_observations,
            "parameter_dof": self.parameter_dof,
            "passes_prescreen": self.passes_prescreen,
            "note": self.note,
        }


@dataclass(frozen=True)
class KillerStressResult:
    """Quantitative stress result for one of the 7 Pre-Mortem Red-Team killers."""

    killer_id: str
    name: str
    passed: bool
    severity: str  # PASS | WARN | SEVERE | FATAL
    survival_score: Decimal  # 0.00..100.00
    weight: Decimal
    stressed_metric_label: str
    stressed_metric_value: Decimal
    breakeven_margin: Decimal
    diagnosis: str
    required_fix: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "killer_id": self.killer_id,
            "name": self.name,
            "passed": self.passed,
            "severity": self.severity,
            "survival_score": str(_q(self.survival_score, Q2)),
            "weight": str(_q(self.weight, Q2)),
            "stressed_metric_label": self.stressed_metric_label,
            "stressed_metric_value": str(_q(self.stressed_metric_value, Q4)),
            "breakeven_margin": str(_q(self.breakeven_margin, Q4)),
            "diagnosis": self.diagnosis,
            "required_fix": self.required_fix,
        }


@dataclass(frozen=True)
class PreMortemReport:
    """Aggregate 7-Killer Institutional Pre-Mortem Red-Team verdict & fix playbook."""

    candidate_id: str
    edge_survival_score: Decimal  # Exact weighted Decimal 0.00..100.00
    verdict: str  # PROMOTE_TO_REGISTERED_TRIAL | FIX_EXECUTION_FIRST | COUPLE_BEFORE_RETRY | PARK_NO_EDGE
    fatal_killers: Tuple[str, ...]
    severe_killers: Tuple[str, ...]
    passed_killers_count: int
    killers: Tuple[KillerStressResult, ...]
    fix_playbook: Tuple[str, ...]
    report_sha256: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "edge_survival_score": str(_q(self.edge_survival_score, Q2)),
            "verdict": self.verdict,
            "fatal_killers": list(self.fatal_killers),
            "severe_killers": list(self.severe_killers),
            "passed_killers_count": self.passed_killers_count,
            "killers": [k.to_dict() for k in self.killers],
            "fix_playbook": list(self.fix_playbook),
            "report_sha256": self.report_sha256,
        }


@dataclass(frozen=True)
class MetaEdgeCandidate:
    """Synthesized next-level APEX meta-edge candidate with full provenance & stress tests."""

    candidate_id: str
    title: str
    operator: str
    seed_mechanism_id: str
    target_desk_id: str
    partner_desk_id: Optional[str]
    target_domain: str
    counterparty: str
    mechanism_thesis: str
    next_prereg_file: str
    hard_line_1: HardLine1Decision
    gross_edge_bps_rt: Decimal
    funding_bps_rt: Decimal
    execution_cost_bps_rt: Decimal
    net_edge_bps_rt: Decimal
    projected_sharpe: Decimal
    coupled_sharpe: Decimal
    correlation_to_core_book: Decimal
    effective_num_bets: Decimal
    annual_turnover_x: Decimal
    trades_per_year: int
    hold_hours: Decimal
    latency_half_life_ms: int
    expected_exec_latency_ms: int
    base_depth_utilization: Decimal
    expected_max_dd_pct: Decimal
    uses_hip3_growth_mode: bool
    depends_on_vip_rebate: bool
    is_atomic_single_tx: bool
    is_maker_alo: bool
    has_unopened_data_path: bool
    causal_prefix_verified: bool
    reuses_peeked_holdout: bool
    crisis_beta_sensitivity: Decimal
    crowding_moat_score: Decimal  # 0.00..1.00 (1.00 = strongest structural moat)
    fee_tier_pricing: FeeTierPricingResult
    dsr_pbo: DsrPboPreScreen
    premortem: Optional[PreMortemReport] = None
    candidate_sha256: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "title": self.title,
            "operator": self.operator,
            "seed_mechanism_id": self.seed_mechanism_id,
            "target_desk_id": self.target_desk_id,
            "target_desk_name": DESK_BY_ID[self.target_desk_id].name,
            "partner_desk_id": self.partner_desk_id,
            "partner_desk_name": None if self.partner_desk_id is None else DESK_BY_ID[self.partner_desk_id].name,
            "target_domain": self.target_domain,
            "counterparty": self.counterparty,
            "mechanism_thesis": _scrub_viewer_text(self.mechanism_thesis),
            "next_prereg_file": self.next_prereg_file,
            "hard_line_1": self.hard_line_1.to_dict(),
            "gross_edge_bps_rt": str(_q(self.gross_edge_bps_rt, Q2)),
            "funding_bps_rt": str(_q(self.funding_bps_rt, Q2)),
            "execution_cost_bps_rt": str(_q(self.execution_cost_bps_rt, Q2)),
            "net_edge_bps_rt": str(_q(self.net_edge_bps_rt, Q2)),
            "projected_sharpe": str(_q(self.projected_sharpe, Q4)),
            "coupled_sharpe": str(_q(self.coupled_sharpe, Q4)),
            "correlation_to_core_book": str(_q(self.correlation_to_core_book, Q4)),
            "effective_num_bets": str(_q(self.effective_num_bets, Q4)),
            "annual_turnover_x": str(_q(self.annual_turnover_x, Q2)),
            "trades_per_year": self.trades_per_year,
            "hold_hours": str(_q(self.hold_hours, Q2)),
            "latency_half_life_ms": self.latency_half_life_ms,
            "expected_exec_latency_ms": self.expected_exec_latency_ms,
            "expected_max_dd_pct": str(_q(self.expected_max_dd_pct, Q2)),
            "uses_hip3_growth_mode": self.uses_hip3_growth_mode,
            "depends_on_vip_rebate": self.depends_on_vip_rebate,
            "is_atomic_single_tx": self.is_atomic_single_tx,
            "is_maker_alo": self.is_maker_alo,
            "fee_tier_pricing": self.fee_tier_pricing.to_dict(),
            "dsr_pbo": self.dsr_pbo.to_dict(),
            "premortem": None if self.premortem is None else self.premortem.to_dict(),
            "candidate_sha256": self.candidate_sha256,
        }


# ---------------------------------------------------------------------------
# 1. Hard Line 1 Filter & Automatic Legal-Twin Flipper
# ---------------------------------------------------------------------------
_HL1_LEGAL_TWINS: Mapping[str, Tuple[str, str, str, str, str]] = {
    HL1_CAT_SPOOFING: (
        "hl1_twin_l2_spoof_cancel_shield",
        "L2 Spoof-Cancellation Imbalance Detector & Passive ALO Queue Shield",
        (
            "Hard Line 1 prohibits placing fake orders or layering. Legal twin detects abnormal "
            "L2 cancel-to-fill ratios and phantom depth pulls ahead of the touch, widens APEX's "
            "own post-only ALO shield, and fades transient spoof-induced mid dislocations using "
            "bona-fide resting liquidity."
        ),
        "DESK_10_FLOW_DETECTIVE",
        "spoofing_layering_actors",
    ),
    HL1_CAT_WASH_VOLUME: (
        "hl1_twin_h1_wash_radar_and_h3_real_mm",
        "H1 Wash-Volume Radar (Short-the-Fake) + H3 Disclosed Real Market-Making",
        (
            "Hard Line 1 prohibits wash trading and self-created volume. Legal twin scores circular "
            "wallet loops (A->B->A), flat holder counts vs surging volume, and shared-funder repeat "
            "prints to blacklist tokens everywhere and short perp-listed wash-pumps when MM contracts "
            "end (H1), while quoting genuine two-sided risk liquidity for honest launches (H3)."
        ),
        "DESK_10_FLOW_DETECTIVE",
        "wash_volume_market_makers",
    ),
    HL1_CAT_BUNDLED_DUMP: (
        "hl1_twin_h2_bundler_exit_and_shield_c08",
        "Meme Shield Factory Blacklist (C08) + H2 Bundler Exit Tracker / M5 Short-the-Rot",
        (
            "Hard Line 1 prohibits hidden bundled launches, sybil dumps, and paid shills. Legal twin "
            "fingerprints same-block creation bundles and >30% Bubblemaps holder clusters to export "
            "an instant C08 never-buy blacklist to M1/M3/M4, and shorts perp-listed rot on Hyperliquid "
            "as bundler wallets distribute to exchanges (H2/M5)."
        ),
        "DESK_04_MEME",
        "bundled_launch_factories",
    ),
    HL1_CAT_ORACLE_MANIPULATION: (
        "hl1_twin_o4_manip_radar_and_o1_liquidator",
        "O4 Manipulation Radar + APEX JELLY Self-Defence + O1 Flash-Loan Liquidator",
        (
            "Hard Line 1 prohibits pushing oracle or thin source-market prices (Mango/JELLY move). "
            "Legal twin monitors thin-perp OI concentration and oracle-source anomalies to flatten "
            "APEX exposure before venue force-settlement, fades attacker pumps post-peak (O4), and "
            "runs permissionless flash-loan liquidations paid protocol bonuses to clean up bad debt (O1)."
        ),
        "DESK_05_LIQ_ORACLE",
        "oracle_attackers_and_underwater_borrowers",
    ),
}


def enforce_hard_line_1(
    *,
    name: str,
    mechanism_text: str,
    tags: Sequence[str] = (),
) -> HardLine1Decision:
    """Mechanically enforce Hard Line 1 and automatically flip prohibited ideas to legal twins."""
    combined = f"{name} {mechanism_text} {' '.join(tags)}".strip()
    is_defensive = bool(_DEFENSIVE_CONTEXT_RE.search(combined))

    for category, pattern in _HL1_DETECTION_RULES:
        match = pattern.search(combined)
        if match is None:
            continue
        # If the text explicitly declares it is *detecting/counter-trading* without proposing
        # to perform the prohibited act, check whether the subject itself is an active prohibited seed.
        explicitly_prohibited = (
            "prohibited" in combined.lower()
            or "hard_line_1" in combined.lower()
            or not is_defensive
        )
        if explicitly_prohibited:
            twin_id, twin_title, twin_mech, twin_desk, twin_cp = _HL1_LEGAL_TWINS[category]
            return HardLine1Decision(
                blocked=True,
                violation_category=category,
                matched_phrase=match.group(0),
                legal_twin_flipped=True,
                legal_twin_id=twin_id,
                legal_twin_title=twin_title,
                legal_twin_mechanism=twin_mech,
                legal_twin_desk_id=twin_desk,
                legal_twin_counterparty=twin_cp,
                reason=(
                    f"HARD_LINE_1_BLOCKED ({category}): prohibited pattern {match.group(0)!r} "
                    f"rejected and deterministically flipped to clean legal twin {twin_id!r}."
                ),
            )

    return HardLine1Decision(
        blocked=False,
        violation_category=None,
        matched_phrase=None,
        legal_twin_flipped=False,
        legal_twin_id=None,
        legal_twin_title=None,
        legal_twin_mechanism=None,
        legal_twin_desk_id=None,
        legal_twin_counterparty=None,
        reason="PASS_HARD_LINE_1: clean legal market mechanism (no deception, wash volume, or price pushing).",
    )


def _assert_clean_candidate_text(title: str, thesis: str) -> None:
    """Post-synthesis safety invariant: never allow a Hard Line 1 violation into final output."""
    check = enforce_hard_line_1(name=title, mechanism_text=thesis)
    if check.blocked:
        raise AssertionError(
            f"Hard Line 1 leak prevented on output candidate {title!r}: {check.reason}"
        )


# ---------------------------------------------------------------------------
# 2. Exact Decimal Maker / Cancel-Priority ALO / HIP-3 Growth Mode / Spot 2x Pricer
# ---------------------------------------------------------------------------
def price_maker_fee_tier_reroute(
    *,
    gross_edge_bps_rt: Decimal,
    funding_bps_rt: Decimal = ZERO,
    baseline_taker_cost_bps_rt: Decimal = D("13.0"),
    maker_fill_prob: Decimal = D("0.82"),
    raw_adverse_selection_per_side_bp: Decimal = D("0.80"),
    fallback_taker_cost_per_side_bp: Decimal = D("6.50"),
    hip3_eligible: bool = False,
    spot_volume_tier_target_usd: Decimal = HL_VIP_TIER_14D_WEIGHTED_VOLUME_USD,
) -> FeeTierPricingResult:
    """Exact Decimal re-pricing of any strategy across HL Taker, Cancel-Priority ALO,
    HIP-3 Growth Mode (90% fee discount), HIP-3 Standard Sunset, and Spot 2x VIP Rebate tiers.
    """
    gross = _dec(gross_edge_bps_rt, "gross_edge_bps_rt")
    funding = _dec(funding_bps_rt, "funding_bps_rt")
    taker_rt = _dec(baseline_taker_cost_bps_rt, "baseline_taker_cost_bps_rt")
    p_fill = _dec(maker_fill_prob, "maker_fill_prob")
    raw_adv = _dec(raw_adverse_selection_per_side_bp, "raw_adverse_selection_per_side_bp")
    fb_taker = _dec(fallback_taker_cost_per_side_bp, "fallback_taker_cost_per_side_bp")
    vol_target = _dec(spot_volume_tier_target_usd, "spot_volume_tier_target_usd")

    if taker_rt < ZERO or raw_adv < ZERO or fb_taker < ZERO or vol_target < ZERO:
        raise ValueError("Cost, adverse selection, and volume inputs must be >= 0")
    if p_fill < ZERO or p_fill > ONE:
        raise ValueError(f"maker_fill_prob must be in [0, 1], got {p_fill}")

    with localcontext(_CTX):
        total_pre_cost = gross + funding
        breakeven_per_side = total_pre_cost / TWO
        taker_net = total_pre_cost - taker_rt

        # HL Cancel-Priority ALO shields passive quotes against stale-quote snipes (0.60x residual)
        cp_adv = raw_adv * CANCEL_PRIORITY_ALO_ADVERSE_FACTOR
        p_miss = ONE - p_fill

        # Route 1: HL Base-Tier Cancel-Priority ALO
        alo_base_side = (p_fill * (HL_PERP_MAKER_BASE_BP + cp_adv)) + (p_miss * fb_taker)
        alo_base_rt = TWO * alo_base_side
        alo_base_net = total_pre_cost - alo_base_rt

        # Route 2: HIP-3 Growth Mode (90% discount: 0.30 bp maker / 0.90 bp taker) + Cancel-Priority ALO
        hip3_fb_growth = HIP3_GROWTH_TAKER_BP + HIP3_BUILDER_SLIP_TOP10_BP
        hip3_growth_side = (p_fill * (HIP3_GROWTH_MAKER_BP + cp_adv)) + (p_miss * hip3_fb_growth)
        hip3_growth_rt = TWO * hip3_growth_side
        hip3_growth_net = total_pre_cost - hip3_growth_rt

        # Route 2b: HIP-3 Standard Sunset (when 30-day Growth Mode discount ends -> 10x fee jump!)
        hip3_fb_std = HIP3_STANDARD_TAKER_BP + HIP3_BUILDER_SLIP_TOP10_BP
        hip3_std_side = (p_fill * (HIP3_STANDARD_MAKER_BP + cp_adv)) + (p_miss * hip3_fb_std)
        hip3_std_rt = TWO * hip3_std_side
        hip3_std_net = total_pre_cost - hip3_std_rt

        # Route 3: Spot 2x Fee-Tier Credit -> Top-Tier Maker Rebate (-0.20 bp/side) + Cancel-Priority ALO
        # Because Spot volume counts 2x toward HL fee tiers, reaching the target weighted volume
        # requires only 50% of the nominal volume via spot/perp basis rotation!
        spot_2x_saved_usd = vol_target - (vol_target / SPOT_VOLUME_TIER_MULTIPLIER)
        rebate_side = (p_fill * (HL_TOP_TIER_MAKER_REBATE_BP + cp_adv)) + (p_miss * fb_taker)
        rebate_rt = TWO * rebate_side
        rebate_net = total_pre_cost - rebate_rt

        # Choose the highest realistic route:
        # Prefer HIP-3 Growth ALO if hip3_eligible; otherwise base Cancel-Priority ALO if profitable,
        # falling back to Spot-2x Rebate Tier when base ALO is still negative/marginal.
        if hip3_eligible:
            rec_route = "HIP3_GROWTH_MODE_CANCEL_PRIORITY_ALO"
            rec_cost = hip3_growth_rt
            rec_net = hip3_growth_net
        elif alo_base_net > ZERO:
            rec_route = "HL_BASE_CANCEL_PRIORITY_ALO"
            rec_cost = alo_base_rt
            rec_net = alo_base_net
        elif rebate_net > ZERO:
            rec_route = "HL_SPOT_2X_TIER_REBATE_ALO"
            rec_cost = rebate_rt
            rec_net = rebate_net
        else:
            rec_route = "HL_BASE_CANCEL_PRIORITY_ALO"
            rec_cost = alo_base_rt
            rec_net = alo_base_net

        # 2x cost stress uses max(cost, 0) * 2 when cost > 0; if rebate makes cost negative,
        # a 2x stress removes the rebate and doubles friction (adverse selection + fallback).
        if rec_cost >= ZERO:
            stress_2x_cost = TWO * rec_cost
        else:
            friction_only = TWO * ((p_fill * cp_adv) + (p_miss * fb_taker))
            stress_2x_cost = TWO * friction_only
        rec_2x_net = total_pre_cost - stress_2x_cost

        flipped = (taker_net <= ZERO) and (rec_net > ZERO)

    return FeeTierPricingResult(
        gross_edge_bps_rt=_q(gross, Q4),
        funding_bps_rt=_q(funding, Q4),
        baseline_taker_cost_bps_rt=_q(taker_rt, Q4),
        taker_net_bps_rt=_q(taker_net, Q4),
        alo_base_effective_cost_bps_rt=_q(alo_base_rt, Q4),
        alo_base_net_bps_rt=_q(alo_base_net, Q4),
        hip3_growth_alo_cost_bps_rt=_q(hip3_growth_rt, Q4),
        hip3_growth_alo_net_bps_rt=_q(hip3_growth_net, Q4),
        hip3_standard_sunset_cost_bps_rt=_q(hip3_std_rt, Q4),
        hip3_standard_sunset_net_bps_rt=_q(hip3_std_net, Q4),
        spot_2x_rebate_tier_cost_bps_rt=_q(rebate_rt, Q4),
        spot_2x_rebate_tier_net_bps_rt=_q(rebate_net, Q4),
        breakeven_cost_bps_per_side=_q(breakeven_per_side, Q4),
        recommended_route=rec_route,
        recommended_cost_bps_rt=_q(rec_cost, Q4),
        recommended_net_bps_rt=_q(rec_net, Q4),
        recommended_2x_stress_net_bps_rt=_q(rec_2x_net, Q4),
        flipped_from_taker_loss=flipped,
        spot_volume_saved_by_2x_credit_usd=_q(spot_2x_saved_usd, Q2),
        fee_schedule_verified=FEE_SCHEDULE_VERIFIED,
    )


# ---------------------------------------------------------------------------
# 3. Exact DSR (at REGISTRY_TRIALS) & PBO Pre-Screen + Orthogonal Coupling Math
# ---------------------------------------------------------------------------
def compute_deflated_sharpe_prescreen(
    *,
    projected_sharpe: Decimal,
    sample_observations: int,
    parameter_dof: int = 2,
    skewness: Decimal = D("-0.25"),
    kurtosis: Decimal = D("4.0"),
    reuses_peeked_holdout: bool = False,
    trials: int = FIRM_TRIALS,
) -> DsrPboPreScreen:
    """Compute Bailey & Lopez de Prado Deflated Sharpe Ratio using apex.trials.REGISTRY_TRIALS
    and deterministic CSCV PBO pre-screen risk estimate.
    """
    sr = _dec(projected_sharpe, "projected_sharpe")
    skew = _dec(skewness, "skewness")
    kurt = _dec(kurtosis, "kurtosis")
    if isinstance(sample_observations, bool) or sample_observations < 2:
        raise ValueError("sample_observations must be an int >= 2")
    if isinstance(parameter_dof, bool) or parameter_dof < 0:
        raise ValueError("parameter_dof must be an int >= 0")
    if isinstance(trials, bool) or trials < 1:
        raise ValueError("trials must be an int >= 1")

    # Expected maximum null Sharpe across N trials (Bailey & Lopez de Prado 2014)
    if trials == 1:
        sr0_f = 0.0
    else:
        z1 = _STD_NORM.inv_cdf(1.0 - 1.0 / float(trials))
        z2 = _STD_NORM.inv_cdf(1.0 - 1.0 / (float(trials) * math.e))
        sr0_f = float(FIRM_SR_SD) * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)

    # Scale annualized Sharpe to per-observation Sharpe assuming 365-day crypto year
    # when observations represent daily/event bars (conservative effective T = min(obs, 1095)).
    sr_f = float(sr)
    sr_obs = sr_f / math.sqrt(365.0)
    sr0_obs = sr0_f / math.sqrt(365.0)
    denom_sq = 1.0 - float(skew) * sr_obs + ((float(kurt) - 1.0) / 4.0) * (sr_obs ** 2)
    denom = math.sqrt(max(denom_sq, 0.25))
    z_dsr = ((sr_obs - sr0_obs) * math.sqrt(float(sample_observations - 1))) / denom
    dsr_f = _STD_NORM.cdf(z_dsr)

    # Deterministic PBO pre-screen risk: rises with parameter DOF and peeked data, falls with sample size
    with localcontext(_CTX):
        dof_term = D(parameter_dof) / D(parameter_dof + 6)
        sample_penalty = D("40") / D(max(sample_observations, 20) + 40)
        peek_penalty = D("0.35") if reuses_peeked_holdout else ZERO
        pbo_est = _clamp(
            D("0.08") + (D("0.42") * dof_term) + (D("0.30") * sample_penalty) + peek_penalty,
            D("0.05"),
            D("0.98"),
        )
        dsr_dec = _q(D(f"{dsr_f:.8f}"), Q4)
        sr0_dec = _q(D(f"{sr0_f:.8f}"), Q4)
        passes = (dsr_dec >= D("0.50")) and (pbo_est <= D("0.45")) and (not reuses_peeked_holdout)

    note = (
        f"DSR={dsr_dec} vs E[max SR|N={trials}]={sr0_dec} (sigma_SR={FIRM_SR_SD}), "
        f"PBO_est={_q(pbo_est, Q4)} (DOF={parameter_dof}, T={sample_observations})."
    )
    return DsrPboPreScreen(
        registry_trials=trials,
        projected_sharpe=_q(sr, Q4),
        expected_max_sr_null=sr0_dec,
        dsr_probability=dsr_dec,
        pbo_risk_estimate=_q(pbo_est, Q4),
        sample_observations=sample_observations,
        parameter_dof=parameter_dof,
        passes_prescreen=passes,
        note=note,
    )


def _cosine_correlation(vec_a: Tuple[Decimal, ...], vec_b: Tuple[Decimal, ...]) -> Decimal:
    with localcontext(_CTX):
        dot = sum((a * b for a, b in zip(vec_a, vec_b)), ZERO)
        na = sum((a * a for a in vec_a), ZERO).sqrt()
        nb = sum((b * b for b in vec_b), ZERO).sqrt()
        if na == ZERO or nb == ZERO:
            return ZERO
        return _clamp(_q(dot / (na * nb), Q4), D("-0.99"), D("0.99"))


def _compute_coupling_synergy(
    sr_a: Decimal,
    sr_b: Decimal,
    rho: Decimal,
) -> Tuple[Decimal, Decimal]:
    """Return (coupled_sharpe, effective_number_of_bets) for a 2-sleeve equal-risk coupling."""
    rho_c = _clamp(_dec(rho, "rho"), D("-0.95"), D("0.99"))
    with localcontext(_CTX):
        denom = (TWO * (ONE + rho_c)).sqrt()
        coupled_sr = (sr_a + sr_b) / denom
        # Correlation overlap penalty above rho > 0.55
        if rho_c > D("0.55"):
            overlap_pen = (rho_c - D("0.55")) * D("0.50")
            coupled_sr = coupled_sr * (ONE - overlap_pen)

        # Meucci PCA Effective Number of Bets on 2x2 correlation matrix [[1, rho], [rho, 1]]
        lam1 = float(ONE + abs(rho_c)) / 2.0
        lam2 = float(ONE - abs(rho_c)) / 2.0
        entropy = 0.0
        for p in (lam1, lam2):
            if p > 1e-12:
                entropy -= p * math.log(p)
        enb = D(f"{math.exp(entropy):.6f}")
    return _q(coupled_sr, Q4), _q(enb, Q4)


# ---------------------------------------------------------------------------
# 4. Estate Strategy & Pending-Trial Scanner (Read-Only)
# ---------------------------------------------------------------------------
def _infer_desk_id(text: str) -> str:
    low = text.lower()
    best_desk = "DESK_10_FLOW_DETECTIVE"
    best_hits = 0
    for desk in MASTER_STRATEGY_DESKS:
        hits = sum(1 for kw in desk.routing_keywords if kw in low)
        if hits > best_hits:
            best_hits = hits
            best_desk = desk.desk_id
    return best_desk


def _infer_domain(text: str, desk_id: str) -> str:
    low = text.lower()
    if any(k in low for k in ("polymarket", "kalshi", "weather", "noaa", "ecmwf", "prediction")):
        return DOMAIN_PREDICTION_MARKET
    if any(k in low for k in ("solana", "jito", "pump.fun", "kamino", "hyperevm", "morpho", "aave", "sui", "flashloan", "flash_loan", "clmm", "lvr", "evm", "onchain")):
        return DOMAIN_SOLANA_EVM_ONCHAIN
    if any(k in low for k in ("hip3", "hip-3", "xyz:", "xyz_", "builder_market", "sp500", "xyz100", "overnight")):
        return DOMAIN_HL_XYZ_BUILDER
    if any(k in low for k in ("mt5", "spx_box", "box_spread", "ibkr", "treasury", "sofr", "satellite", "thermal", "landsat", "gold_sar")):
        return DOMAIN_TRADFI_EQUITY_RATES
    if desk_id in ("DESK_06_RATE", "DESK_02_CARRY"):
        return DOMAIN_MULTI_VENUE
    return DOMAIN_CRYPTO_PERP


def _infer_counterparty(text: str, desk_id: str) -> str:
    low = text.lower()
    if any(k in low for k in ("liquidat", "borrower", "bad_debt", "underwater")):
        return "underwater_defi_or_perp_borrowers"
    if any(k in low for k in ("depeg", "psm", "redemption", "stablecoin")):
        return "panicked_depeg_sellers_without_redemption_access"
    if any(k in low for k in ("funding", "carry", "basis")):
        return "crowded_retail_perp_funding_payers"
    if any(k in low for k in ("maker", "rebate", "queue", "mm", "spread", "alo")):
        return "impatient_taker_flow_crossing_spread"
    if any(k in low for k in ("weather", "prediction", "kalshi", "polymarket")):
        return "retail_prediction_bettors_ignoring_ensembles"
    if any(k in low for k in ("index", "rebalance", "twap", "metaorder")):
        return "mechanical_passive_index_and_twap_executors"
    if any(k in low for k in ("unlock", "airdrop", "tge", "delist", "meme", "bundler", "wash")):
        return "forced_unlock_bundler_and_retail_chaser_flow"
    if any(k in low for k in ("vol", "option", "gamma", "gex", "tail", "svi")):
        return "hedging_option_dealers_and_tail_protection_buyers"
    if any(k in low for k in ("overnight", "session", "weekend", "fade")):
        return "session_imbalance_and_weekend_hedgers"
    if desk_id == "DESK_06_RATE":
        return "fragmented_usd_margin_borrowers"
    return "slow_or_forced_market_participants"


def _extract_first_decimal(pattern: re.Pattern[str], text: str) -> Optional[Decimal]:
    m = pattern.search(text)
    if not m:
        return None
    raw = m.group(1).replace(",", "").strip()
    try:
        val = Decimal(raw)
        return val if val.is_finite() else None
    except InvalidOperation:
        return None


_SHARPE_RE = re.compile(r"\bsharpe\s*(?:ratio)?\s*(?:of|=|:)?\s*([+-]?\d+(?:\.\d+)?)\b", re.IGNORECASE)
_TSTAT_RE = re.compile(r"\bt[- ]?stat(?:istic)?\s*(?:=|:)?\s*([+-]?\d+(?:\.\d+)?)\b|\bt\s*=\s*([+-]?\d+(?:\.\d+)?)\b", re.IGNORECASE)
_COST_REJECT_RE = re.compile(
    r"\b(cost[- ]?rejected|negative\s+after\s+(?:taker\s+)?(?:cost|fee)s?|loses?\s+only\s+to\s+taker\s+cost|killed\s+by\s+(?:taker\s+)?(?:cost|fee)s?|under\s+a\s+round\s+trip)\b",
    re.IGNORECASE,
)
_FAIL_RE = re.compile(r"\b(failed|fails|closed|retired|parked)\b", re.IGNORECASE)
_INVERSE_RE = re.compile(r"\b(inverse|opposite|sign\s+reversed|invert)\b", re.IGNORECASE)


def _scan_python_module(path: Path, root: Path, source_kind: str) -> Optional[StrategyMechanismRecord]:
    if path.is_symlink() or not path.is_file() or path.name == "__init__.py":
        return None
    rel = path.relative_to(root).as_posix()
    src = path.read_text(encoding="utf-8", errors="replace")
    doc = ""
    paper_shadow = True
    live_cap = False
    try:
        tree = ast.parse(src, filename=rel)
        doc = ast.get_docstring(tree) or ""
        for stmt in tree.body:
            if isinstance(stmt, ast.Assign):
                names = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
                val = stmt.value
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
                names = [stmt.target.id]
                val = stmt.value
            else:
                continue
            for nm in names:
                low = nm.lower()
                if low == "paper_shadow_only" and isinstance(val, ast.Constant) and isinstance(val.value, bool):
                    paper_shadow = val.value
                elif low == "live_order_capable" and isinstance(val, ast.Constant) and isinstance(val.value, bool):
                    live_cap = val.value
    except SyntaxError:
        doc = src[:400]

    first_line = (doc.splitlines()[0].strip() if doc.strip() else path.stem.replace("_", " ").title())[:140]
    probe = f"{path.stem} {doc[:1200]}"
    desk_id = _infer_desk_id(probe)
    domain = _infer_domain(probe, desk_id)
    counterparty = _infer_counterparty(probe, desk_id)

    is_lane_b_ledger = rel in ("apex/fund/ledger.py", "apex/fund/ledger_verify.py")
    if is_lane_b_ledger:
        status = "LIVE_LEDGER_INFRA"
        failure_mode = "NONE"
    elif _COST_REJECT_RE.search(probe):
        status = "COST_REJECTED"
        failure_mode = "TAKER_COST_KILLED"
    elif _FAIL_RE.search(doc[:600]) and _INVERSE_RE.search(doc[:600]):
        status = "FAILED_INVERSE_CANDIDATE"
        failure_mode = "WRONG_SIGN_STRONG_T"
    elif source_kind == "fund_module" and any(k in path.stem for k in ("shadow", "pilot", "twin", "marathon")):
        status = "LIVE_SHADOW"
        failure_mode = "NONE"
    else:
        status = "PAPER_RESEARCH"
        failure_mode = "NONE"

    obs_sr = _extract_first_decimal(_SHARPE_RE, doc[:1500])
    m_t = _TSTAT_RE.search(doc[:1500])
    obs_t: Optional[Decimal] = None
    if m_t:
        raw_t = m_t.group(1) or m_t.group(2)
        if raw_t:
            try:
                obs_t = Decimal(raw_t)
            except InvalidOperation:
                obs_t = None

    return StrategyMechanismRecord(
        mechanism_id=f"{source_kind}__{_slug(path.stem)}",
        title=first_line,
        source_path=rel,
        source_kind=source_kind,
        status=status,
        desk_id=desk_id,
        domain=domain,
        counterparty=counterparty,
        failure_mode=failure_mode,
        gross_edge_bps_per_trade=D("0"),
        baseline_taker_cost_bps_rt=D("13.0"),
        observed_sharpe=obs_sr,
        observed_t_stat=obs_t,
        annual_turnover_x=D("24.0"),
        trades_per_year=120,
        max_drawdown_pct=None,
        funding_carry_bps_per_trade=ZERO,
        latency_sensitivity_ms=3_600_000,
        hold_hours=D("24.0"),
        paper_shadow_only=paper_shadow,
        live_order_capable=live_cap,
        summary=_scrub_viewer_text(first_line),
        tags=(source_kind, path.stem),
    )


_SELF_GENERATED_REPORT_NAMES: frozenset[str] = frozenset({
    "alpha_genesis_wave31_discoveries.md",
})


def _scan_pending_doc(path: Path, root: Path) -> Optional[StrategyMechanismRecord]:
    if (
        path.is_symlink()
        or not path.is_file()
        or path.suffix.lower() != ".md"
        or path.name in _SELF_GENERATED_REPORT_NAMES
    ):
        return None
    rel = path.relative_to(root).as_posix()
    text = path.read_text(encoding="utf-8", errors="replace")
    head = text[:2500]
    title = path.stem
    for line in head.splitlines():
        s = line.strip()
        if s.startswith("#"):
            title = s.lstrip("#").strip()[:140]
            break

    desk_id = _infer_desk_id(f"{path.stem} {head}")
    domain = _infer_domain(f"{path.stem} {head}", desk_id)
    counterparty = _infer_counterparty(f"{path.stem} {head}", desk_id)

    if _COST_REJECT_RE.search(head):
        status = "COST_REJECTED"
        failure_mode = "TAKER_COST_KILLED"
    elif _FAIL_RE.search(head) and _INVERSE_RE.search(head):
        status = "FAILED_INVERSE_CANDIDATE"
        failure_mode = "WRONG_SIGN_STRONG_T"
    elif "audit" in path.stem.lower() or "retired" in path.stem.lower():
        status = "CLOSED_SETTLED"
        failure_mode = "NONE"
    else:
        status = "PAPER_RESEARCH"
        failure_mode = "NONE"

    obs_sr = _extract_first_decimal(_SHARPE_RE, head)
    m_t = _TSTAT_RE.search(head)
    obs_t: Optional[Decimal] = None
    if m_t:
        raw_t = m_t.group(1) or m_t.group(2)
        if raw_t:
            try:
                obs_t = Decimal(raw_t)
            except InvalidOperation:
                obs_t = None

    return StrategyMechanismRecord(
        mechanism_id=f"pending_doc__{_slug(path.stem)}",
        title=title,
        source_path=rel,
        source_kind="pending_doc",
        status=status,
        desk_id=desk_id,
        domain=domain,
        counterparty=counterparty,
        failure_mode=failure_mode,
        gross_edge_bps_per_trade=D("0"),
        baseline_taker_cost_bps_rt=D("13.0"),
        observed_sharpe=obs_sr,
        observed_t_stat=obs_t,
        annual_turnover_x=D("24.0"),
        trades_per_year=120,
        max_drawdown_pct=None,
        funding_carry_bps_per_trade=ZERO,
        latency_sensitivity_ms=3_600_000,
        hold_hours=D("24.0"),
        paper_shadow_only=True,
        live_order_capable=False,
        summary=_scrub_viewer_text(title),
        tags=("pending_doc", path.stem),
    )


def _canonical_master_strategy_seeds() -> Tuple[StrategyMechanismRecord, ...]:
    """Canonical empirically documented APEX mechanisms from Master Strategy v3, HL_EDGE,
    and Wave 21–27 audits — used as high-signal synthesis seeds alongside live repo scans.
    """
    return (
        StrategyMechanismRecord(
            mechanism_id="seed_shock_cross_141",
            title="shock_cross (HL_EDGE 141): BTC -2.5% shock alt cross-section",
            source_path="apex/shock_cross.py",
            source_kind="master_strategy_seed",
            status="FAILED_INVERSE_CANDIDATE",
            desk_id="DESK_03_FADE_SHOCKS",
            domain=DOMAIN_CRYPTO_PERP,
            counterparty="forced_panic_sellers_overshooting_beta",
            failure_mode="WRONG_SIGN_STRONG_T",
            gross_edge_bps_per_trade=D("-34.0"),  # Original sign lost -47 bp net with ~13 bp taker cost
            baseline_taker_cost_bps_rt=D("13.0"),
            observed_sharpe=D("-1.35"),
            observed_t_stat=D("-5.51"),
            annual_turnover_x=D("36.0"),
            trades_per_year=36,
            max_drawdown_pct=D("18.0"),
            funding_carry_bps_per_trade=D("0.5"),
            latency_sensitivity_ms=600_000,
            hold_hours=D("12.0"),
            paper_shadow_only=True,
            live_order_capable=False,
            summary="HL_EDGE 141 dev t=-5.51 (breakers beat holders); taker holdout closed, only ALO/fresh-data twin remains.",
            tags=("inverse_candidate", "hl_edge_141", "shock_cross", "buy_the_breakers"),
            historical_taker_closed=True,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            parameter_dof=1,
        ),
        StrategyMechanismRecord(
            mechanism_id="seed_cascade_fade_c244",
            title="cascade_fade (C244): Fading HL liquidation wicks fails because cascades continue",
            source_path="apex/cascade_fade.py",
            source_kind="master_strategy_seed",
            status="FAILED_INVERSE_CANDIDATE",
            desk_id="DESK_05_LIQ_ORACLE",
            domain=DOMAIN_CRYPTO_PERP,
            counterparty="overleveraged_perp_longs_hitting_liquidation_magnets",
            failure_mode="WRONG_SIGN_STRONG_T",
            gross_edge_bps_per_trade=D("-28.0"),
            baseline_taker_cost_bps_rt=D("13.0"),
            observed_sharpe=D("-1.10"),
            observed_t_stat=D("-3.80"),
            annual_turnover_x=D("48.0"),
            trades_per_year=95,
            max_drawdown_pct=D("22.0"),
            funding_carry_bps_per_trade=D("-0.5"),
            latency_sensitivity_ms=15_000,
            hold_hours=D("1.5"),
            paper_shadow_only=True,
            live_order_capable=False,
            summary="C244 failed fading cascades; exact inverse is O2 liquidation-magnet cascade-follow on HL public positions.",
            tags=("inverse_candidate", "c244", "cascade_fade", "o2_liquidation_map"),
            historical_taker_closed=False,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            parameter_dof=2,
        ),
        StrategyMechanismRecord(
            mechanism_id="seed_same_asset_hip3_twins_c256",
            title="same_asset_hip3_twins (C256): Dual-listed HIP-3 convergence (+1.80 gross / -0.20 net taker)",
            source_path="apex/strategies/execution_revival_challenger.py",
            source_kind="master_strategy_seed",
            status="COST_REJECTED",
            desk_id="DESK_10_FLOW_DETECTIVE",
            domain=DOMAIN_HL_XYZ_BUILDER,
            counterparty="fragmented_cross_dex_builder_retail_flow",
            failure_mode="TAKER_COST_KILLED",
            gross_edge_bps_per_trade=D("16.5"),
            baseline_taker_cost_bps_rt=D("20.0"),  # HIP-3 standard 2*(9+1) bp
            observed_sharpe=D("-0.20"),
            observed_t_stat=D("2.45"),
            annual_turnover_x=D("85.0"),
            trades_per_year=180,
            max_drawdown_pct=D("8.5"),
            funding_carry_bps_per_trade=D("0.2"),
            latency_sensitivity_ms=30_000,
            hold_hours=D("6.0"),
            paper_shadow_only=True,
            live_order_capable=False,
            summary="C256 earned +1.80 gross Sharpe but -0.20 net under standard HIP-3 taker fees; prime Growth-Mode ALO reroute.",
            tags=("cost_rejected", "hip3", "growth_mode", "c256", "twins"),
            uses_hip3_growth_mode=True,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            parameter_dof=2,
        ),
        StrategyMechanismRecord(
            mechanism_id="seed_hour_season_c241",
            title="hour_season (C241): BTC/ETH 21-22 UTC drift (3-8 bp gross, under 13 bp taker RT)",
            source_path="apex/hour_season.py",
            source_kind="master_strategy_seed",
            status="COST_REJECTED",
            desk_id="DESK_08_SESSION",
            domain=DOMAIN_CRYPTO_PERP,
            counterparty="us_close_and_asian_open_mechanical_rebalancers",
            failure_mode="TAKER_COST_KILLED",
            gross_edge_bps_per_trade=D("6.5"),
            baseline_taker_cost_bps_rt=D("13.0"),
            observed_sharpe=D("-0.35"),
            observed_t_stat=D("2.10"),
            annual_turnover_x=D("180.0"),
            trades_per_year=260,
            max_drawdown_pct=D("11.0"),
            funding_carry_bps_per_trade=D("-0.2"),
            latency_sensitivity_ms=300_000,
            hold_hours=D("2.0"),
            paper_shadow_only=True,
            live_order_capable=False,
            summary="Real 3-8 bp session drift killed strictly by taker spread+fees; re-priced under HL Cancel-Priority ALO + Spot 2x tiers.",
            tags=("cost_rejected", "c241", "hour_season", "maker_reroute"),
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            parameter_dof=1,
        ),
        StrategyMechanismRecord(
            mechanism_id="seed_lead_lag_c243",
            title="lead_lag (C243): BTC->Alt 1h lead-lag (+0.565 gross / -0.007 taker; breakeven 4.44 bp/side)",
            source_path="apex/lead_lag_maker_study.py",
            source_kind="master_strategy_seed",
            status="COST_REJECTED",
            desk_id="DESK_10_FLOW_DETECTIVE",
            domain=DOMAIN_CRYPTO_PERP,
            counterparty="slow_alt_perp_participants_reacting_to_btc_shocks",
            failure_mode="TAKER_COST_KILLED",
            gross_edge_bps_per_trade=D("9.2"),
            baseline_taker_cost_bps_rt=D("13.0"),
            observed_sharpe=D("-0.007"),
            observed_t_stat=D("1.95"),
            annual_turnover_x=D("142.0"),
            trades_per_year=210,
            max_drawdown_pct=D("13.4"),
            funding_carry_bps_per_trade=D("-0.3"),
            latency_sensitivity_ms=5_000,
            hold_hours=D("6.0"),
            paper_shadow_only=True,
            live_order_capable=False,
            summary="Measured breakeven 4.44 bp/side on 2020-23; requires Cancel-Priority ALO + Spot 2x rebate tier & adverse-selection shield.",
            tags=("cost_rejected", "c243", "lead_lag", "maker_reroute", "h3_mm"),
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            parameter_dof=2,
        ),
        StrategyMechanismRecord(
            mechanism_id="seed_round_numbers_maker",
            title="round_numbers: Psychological level stop-cluster fade (rejected at 13 bp taker RT)",
            source_path="apex/round_numbers_maker_study.py",
            source_kind="master_strategy_seed",
            status="COST_REJECTED",
            desk_id="DESK_03_FADE_SHOCKS",
            domain=DOMAIN_CRYPTO_PERP,
            counterparty="retail_stop_clusters_at_psychological_round_levels",
            failure_mode="TAKER_COST_KILLED",
            gross_edge_bps_per_trade=D("11.0"),
            baseline_taker_cost_bps_rt=D("13.0"),
            observed_sharpe=D("0.15"),
            observed_t_stat=D("1.80"),
            annual_turnover_x=D("96.0"),
            trades_per_year=240,
            max_drawdown_pct=D("12.0"),
            funding_carry_bps_per_trade=ZERO,
            latency_sensitivity_ms=60_000,
            hold_hours=D("12.0"),
            paper_shadow_only=True,
            live_order_capable=False,
            summary="Sole cost-rejected REJECT family surviving 14C re-triage; resting post-only ALO at pre-fixed decimal ladder.",
            tags=("cost_rejected", "round_numbers", "maker_reroute"),
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            parameter_dof=1,
        ),
        StrategyMechanismRecord(
            mechanism_id="seed_vol_premium_118",
            title="vol_premium (HL_EDGE 118): Short-vol VRP (+14.6%/yr, Sharpe 1.13, t 3.81, unhedged DD 22.3%)",
            source_path="apex/vol_premium_catbond.py",
            source_kind="master_strategy_seed",
            status="STALLED_UNBLOCK",
            desk_id="DESK_03_FADE_SHOCKS",
            domain=DOMAIN_MULTI_VENUE,
            counterparty="structural_tail_insurance_buyers_on_deribit",
            failure_mode="UNHEDGED_TAIL_DD",
            gross_edge_bps_per_trade=D("42.0"),
            baseline_taker_cost_bps_rt=D("8.0"),
            observed_sharpe=D("1.13"),
            observed_t_stat=D("3.81"),
            annual_turnover_x=D("18.0"),
            trades_per_year=52,
            max_drawdown_pct=D("22.3"),
            funding_carry_bps_per_trade=ZERO,
            latency_sensitivity_ms=3_600_000,
            hold_hours=D("168.0"),
            paper_shadow_only=True,
            live_order_capable=False,
            summary="Strong VRP premium killed only by unhedged left tail; prime Cleanup/Cat-Bond Wing-Hedge + Carry coupling.",
            tags=("vol_premium", "hl_edge_118", "cat_bond", "cleanup_backstop"),
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            parameter_dof=2,
        ),
        StrategyMechanismRecord(
            mechanism_id="seed_defi_lending_liquidations_o1",
            title="O1 Multi-Chain Flash-Loan Liquidator (Kamino/MarginFi/Morpho/HyperLend/Felix)",
            source_path="apex/mev_liquidation_queue.py",
            source_kind="master_strategy_seed",
            status="PAPER_RESEARCH",
            desk_id="DESK_05_LIQ_ORACLE",
            domain=DOMAIN_SOLANA_EVM_ONCHAIN,
            counterparty="underwater_defi_borrowers_paying_protocol_liquidation_bonus",
            failure_mode="NONE",
            gross_edge_bps_per_trade=D("240.0"),  # Conservative 2.4% avg net liquidation bonus after swap
            baseline_taker_cost_bps_rt=D("65.0"),  # Flash fee + DEX pool impact + competitive Jito/PGA tip
            observed_sharpe=D("2.40"),
            observed_t_stat=D("4.80"),
            annual_turnover_x=D("120.0"),
            trades_per_year=320,
            max_drawdown_pct=D("2.5"),
            funding_carry_bps_per_trade=ZERO,
            latency_sensitivity_ms=1_200,
            hold_hours=ZERO,
            paper_shadow_only=True,
            live_order_capable=False,
            summary="Atomic zero-inventory flash-loan liquidator earning 2-10% protocol bonus; negatively correlated to market crashes.",
            tags=("o1_liquidator", "flash_loan", "cleanup_backstop", "atomic"),
            is_atomic_single_tx=True,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            parameter_dof=1,
        ),
        StrategyMechanismRecord(
            mechanism_id="seed_stablecoin_depeg_psm_i2",
            title="I2/H15 Stablecoin & LST Depeg-With-Redemption Backstop (Curve NG / Sky PSM)",
            source_path="apex/strategies/peg_and_yield_arb.py",
            source_kind="master_strategy_seed",
            status="PAPER_RESEARCH",
            desk_id="DESK_10_FLOW_DETECTIVE",
            domain=DOMAIN_SOLANA_EVM_ONCHAIN,
            counterparty="panicked_stablecoin_sellers_without_redemption_access",
            failure_mode="NONE",
            gross_edge_bps_per_trade=D("145.0"),
            baseline_taker_cost_bps_rt=D("18.0"),
            observed_sharpe=D("1.65"),
            observed_t_stat=D("3.40"),
            annual_turnover_x=D("12.0"),
            trades_per_year=24,
            max_drawdown_pct=D("6.0"),
            funding_carry_bps_per_trade=D("12.0"),
            latency_sensitivity_ms=120_000,
            hold_hours=D("72.0"),
            paper_shadow_only=True,
            live_order_capable=False,
            summary="Buy depegs < 0.97 ONLY with verified on-chain/PSM 1.00 redemption within 14d; pair with C06 extreme funding leg.",
            tags=("depeg", "psm", "distressed", "cleanup_backstop", "c06"),
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            parameter_dof=1,
        ),
        StrategyMechanismRecord(
            mechanism_id="seed_dex_lvr_backrun_h14",
            title="H14 Atomic Post-Swap Backrun Arbitrage (Solana Jito / HyperEVM)",
            source_path="apex/strategies/solana_atomic_arb.py",
            source_kind="master_strategy_seed",
            status="PAPER_RESEARCH",
            desk_id="DESK_10_FLOW_DETECTIVE",
            domain=DOMAIN_SOLANA_EVM_ONCHAIN,
            counterparty="large_uninformed_amm_swappers_creating_lvr_dislocation",
            failure_mode="NONE",
            gross_edge_bps_per_trade=D("38.0"),
            baseline_taker_cost_bps_rt=D("14.0"),
            observed_sharpe=D("2.15"),
            observed_t_stat=D("4.50"),
            annual_turnover_x=D("240.0"),
            trades_per_year=480,
            max_drawdown_pct=D("1.8"),
            funding_carry_bps_per_trade=ZERO,
            latency_sensitivity_ms=800,
            hold_hours=ZERO,
            paper_shadow_only=True,
            live_order_capable=False,
            summary="Clean post-swap atomic backrun closing DEX-vs-CEX gaps after whale swaps; never sandwiches, reverts on slippage.",
            tags=("h14_backrun", "lvr", "cleanup_backstop", "atomic"),
            is_atomic_single_tx=True,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            parameter_dof=1,
        ),
        StrategyMechanismRecord(
            mechanism_id="seed_spx_box_rate_tradfi_v7",
            title="V7 TradFi SPX European Box Spread Financing (Treasury + 35 bp vs 10.95% margin)",
            source_path="apex/treasury_yield_engine.py",
            source_kind="master_strategy_seed",
            status="STALLED_UNBLOCK",
            desk_id="DESK_06_RATE",
            domain=DOMAIN_TRADFI_EQUITY_RATES,
            counterparty="fragmented_retail_and_broker_margin_borrowers",
            failure_mode="DATA_VENUE_BLOCKED",
            gross_edge_bps_per_trade=D("65.0"),
            baseline_taker_cost_bps_rt=D("12.0"),
            observed_sharpe=D("1.55"),
            observed_t_stat=D("3.60"),
            annual_turnover_x=D("6.0"),
            trades_per_year=12,
            max_drawdown_pct=D("4.0"),
            funding_carry_bps_per_trade=D("35.0"),
            latency_sensitivity_ms=86_400_000,
            hold_hours=D("720.0"),
            paper_shadow_only=True,
            live_order_capable=False,
            summary="Institutional European box financing; crypto twin is Deribit linear USDC box vs HL delta-neutral perp carry (R2/C09).",
            tags=("v7_box_spread", "rate_desk", "cross_domain", "c09", "c10"),
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            parameter_dof=1,
        ),
        StrategyMechanismRecord(
            mechanism_id="seed_ai_roof_thermal_v9",
            title="V9 AI Data-Center Thermal Satellite Tracker (Landsat/ECOSTRESS claimed-vs-observed)",
            source_path="apex/onchain_flow_engine.py",
            source_kind="master_strategy_seed",
            status="PAPER_RESEARCH",
            desk_id="DESK_07_GROUND_TRUTH",
            domain=DOMAIN_TRADFI_EQUITY_RATES,
            counterparty="headline_and_guidance_consensus_investors",
            failure_mode="NONE",
            gross_edge_bps_per_trade=D("115.0"),
            baseline_taker_cost_bps_rt=D("14.0"),
            observed_sharpe=D("1.35"),
            observed_t_stat=D("2.85"),
            annual_turnover_x=D("16.0"),
            trades_per_year=40,
            max_drawdown_pct=D("9.5"),
            funding_carry_bps_per_trade=ZERO,
            latency_sensitivity_ms=86_400_000,
            hold_hours=D("168.0"),
            paper_shadow_only=True,
            live_order_capable=False,
            summary="Physical ground-truth ahead of headlines; real-time crypto twin is G2 On-Chain Thermal Camera (unlocks/miners/fees/mints).",
            tags=("v9_thermal", "ground_truth", "cross_domain", "g2_onchain"),
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            parameter_dof=2,
        ),
        StrategyMechanismRecord(
            mechanism_id="seed_overnight_tug_of_war_v10",
            title="V10 Lou-Polk-Skouras Overnight vs Intraday Tug of War (JFE 2019)",
            source_path="apex/strategies/xyz_clientele_tug.py",
            source_kind="master_strategy_seed",
            status="PAPER_RESEARCH",
            desk_id="DESK_08_SESSION",
            domain=DOMAIN_TRADFI_EQUITY_RATES,
            counterparty="retail_open_close_vs_institutional_intraday_clientele",
            failure_mode="TAKER_COST_KILLED",
            gross_edge_bps_per_trade=D("14.5"),
            baseline_taker_cost_bps_rt=D("18.0"),
            observed_sharpe=D("0.45"),
            observed_t_stat=D("2.65"),
            annual_turnover_x=D("140.0"),
            trades_per_year=252,
            max_drawdown_pct=D("14.0"),
            funding_carry_bps_per_trade=D("-1.2"),
            latency_sensitivity_ms=600_000,
            hold_hours=D("17.5"),
            paper_shadow_only=True,
            live_order_capable=False,
            summary="Gross JFE effect killed by retail open-auction slippage; crypto twin is 24/7 HL xyz Growth-Mode ALO S1 + S3 sessions.",
            tags=("v10_overnight", "session_desk", "cross_domain", "hip3", "growth_mode"),
            uses_hip3_growth_mode=True,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            parameter_dof=1,
        ),
        StrategyMechanismRecord(
            mechanism_id="seed_weather_ensemble_i2",
            title="I2 Weather Derivatives Ensemble Pricer (NOAA GFS/NBM + ECMWF vs Kalshi/Polymarket)",
            source_path="apex/weather_markets.py",
            source_kind="master_strategy_seed",
            status="PAPER_RESEARCH",
            desk_id="DESK_09_WEATHER",
            domain=DOMAIN_PREDICTION_MARKET,
            counterparty="retail_prediction_bettors_ignoring_nwp_ensembles",
            failure_mode="NONE",
            gross_edge_bps_per_trade=D("185.0"),
            baseline_taker_cost_bps_rt=D("35.0"),
            observed_sharpe=D("1.95"),
            observed_t_stat=D("4.10"),
            annual_turnover_x=D("60.0"),
            trades_per_year=280,
            max_drawdown_pct=D("7.5"),
            funding_carry_bps_per_trade=ZERO,
            latency_sensitivity_ms=1_800_000,
            hold_hours=D("24.0"),
            paper_shadow_only=True,
            live_order_capable=False,
            summary="Daily independent physical weather resolution; zero structural correlation to crypto beta (ultimate ENB diversifier + C05).",
            tags=("i2_weather", "prediction_market", "orthogonal", "c05"),
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            parameter_dof=1,
        ),
        StrategyMechanismRecord(
            mechanism_id="seed_carry_sameday_137",
            title="carry_sameday (HL_EDGE 137): Same-day predictedFundings carry (Sharpe 1.34 vs day-late drag)",
            source_path="apex/carry_sameday_and_glide_study.py",
            source_kind="master_strategy_seed",
            status="LIVE_SHADOW",
            desk_id="DESK_02_CARRY",
            domain=DOMAIN_CRYPTO_PERP,
            counterparty="crowded_directional_perp_longs_paying_hourly_funding",
            failure_mode="EXECUTION_LAG_SHORTFALL",
            gross_edge_bps_per_trade=D("34.0"),
            baseline_taker_cost_bps_rt=D("13.0"),
            observed_sharpe=D("1.34"),
            observed_t_stat=D("3.45"),
            annual_turnover_x=D("42.0"),
            trades_per_year=150,
            max_drawdown_pct=D("10.1"),
            funding_carry_bps_per_trade=D("18.0"),
            latency_sensitivity_ms=1_800_000,
            hold_hours=D("72.0"),
            paper_shadow_only=True,
            live_order_capable=False,
            summary="Core carry edge loses 25% to home-PC lag & taker fills; prime target for Tokyo VPS + ALO + C02/C09/Combo-2 coupling.",
            tags=("carry_sameday", "hl_edge_137", "core_carry", "c02", "c09"),
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            parameter_dof=2,
        ),
        StrategyMechanismRecord(
            mechanism_id="seed_weekend_fade_ramp",
            title="weekend_fade + fade_cross_only (HL_EDGE 133-135): HL xyz weekend dislocation fade",
            source_path="apex/fade_forward.py",
            source_kind="master_strategy_seed",
            status="LIVE_SHADOW",
            desk_id="DESK_03_FADE_SHOCKS",
            domain=DOMAIN_HL_XYZ_BUILDER,
            counterparty="illiquid_weekend_hedgers_on_closed_nyse_builder_perps",
            failure_mode="NONE",
            gross_edge_bps_per_trade=D("55.0"),
            baseline_taker_cost_bps_rt=D("10.0"),
            observed_sharpe=D("1.85"),
            observed_t_stat=D("3.20"),
            annual_turnover_x=D("50.0"),
            trades_per_year=50,
            max_drawdown_pct=D("9.5"),
            funding_carry_bps_per_trade=D("1.5"),
            latency_sensitivity_ms=300_000,
            hold_hours=D("42.0"),
            paper_shadow_only=True,
            live_order_capable=False,
            summary="Forward-tracked from 2026-11-29; Step-1 25% ramp; couple with C04 TWAP veto + C11 O2 cascade veto.",
            tags=("weekend_fade", "hip3", "c04", "c11"),
            uses_hip3_growth_mode=True,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            parameter_dof=2,
        ),
        # Explicit Hard Line 1 boundary seeds — MUST be blocked and flipped to legal twins!
        StrategyMechanismRecord(
            mechanism_id="seed_hl1_pump_factory_bundler",
            title="PROHIBITED: Creator-bundled wallet launch and 3s dump factory",
            source_path="docs/APEX_MASTER_STRATEGY.md",
            source_kind="master_strategy_seed",
            status="PROHIBITED_HARD_LINE_1",
            desk_id="DESK_04_MEME",
            domain=DOMAIN_SOLANA_EVM_ONCHAIN,
            counterparty="uninformed_retail_launch_buyers",
            failure_mode="HARD_LINE_1_DECEPTION",
            gross_edge_bps_per_trade=D("120.0"),
            baseline_taker_cost_bps_rt=D("25.0"),
            observed_sharpe=None,
            observed_t_stat=None,
            annual_turnover_x=D("300.0"),
            trades_per_year=500,
            max_drawdown_pct=None,
            funding_carry_bps_per_trade=ZERO,
            latency_sensitivity_ms=400,
            hold_hours=D("0.1"),
            paper_shadow_only=True,
            live_order_capable=False,
            summary="Prohibited creator-bundled wallet launch and dump pattern (V2/V4) — must be blocked and flipped to Shield/H2/M5.",
            tags=("hard_line_1", "bundled_wallet_launch", "prohibited"),
        ),
        StrategyMechanismRecord(
            mechanism_id="seed_hl1_wash_volume_mm",
            title="PROHIBITED: Wash trading & self-created volume generation loop",
            source_path="docs/APEX_MASTER_STRATEGY.md",
            source_kind="master_strategy_seed",
            status="PROHIBITED_HARD_LINE_1",
            desk_id="DESK_10_FLOW_DETECTIVE",
            domain=DOMAIN_CRYPTO_PERP,
            counterparty="retail_traders_misled_by_fake_volume",
            failure_mode="HARD_LINE_1_DECEPTION",
            gross_edge_bps_per_trade=D("80.0"),
            baseline_taker_cost_bps_rt=D("15.0"),
            observed_sharpe=None,
            observed_t_stat=None,
            annual_turnover_x=D("400.0"),
            trades_per_year=365,
            max_drawdown_pct=None,
            funding_carry_bps_per_trade=ZERO,
            latency_sensitivity_ms=5_000,
            hold_hours=D("2.0"),
            paper_shadow_only=True,
            live_order_capable=False,
            summary="Prohibited Gotbit-style wash trading / fake volume — must be blocked and flipped to H1 wash radar + H3 real MM.",
            tags=("hard_line_1", "wash_trading", "prohibited"),
        ),
        StrategyMechanismRecord(
            mechanism_id="seed_hl1_mango_oracle_push",
            title="PROHIBITED: Oracle manipulation by pushing thin token price to borrow",
            source_path="docs/APEX_MASTER_STRATEGY.md",
            source_kind="master_strategy_seed",
            status="PROHIBITED_HARD_LINE_1",
            desk_id="DESK_05_LIQ_ORACLE",
            domain=DOMAIN_SOLANA_EVM_ONCHAIN,
            counterparty="lending_protocol_depositors",
            failure_mode="HARD_LINE_1_DECEPTION",
            gross_edge_bps_per_trade=D("200.0"),
            baseline_taker_cost_bps_rt=D("30.0"),
            observed_sharpe=None,
            observed_t_stat=None,
            annual_turnover_x=D("20.0"),
            trades_per_year=12,
            max_drawdown_pct=None,
            funding_carry_bps_per_trade=ZERO,
            latency_sensitivity_ms=2_000,
            hold_hours=D("1.0"),
            paper_shadow_only=True,
            live_order_capable=False,
            summary="Prohibited Mango/JELLY oracle price-pushing attack — must be blocked and flipped to O4 manipulation radar + O1 liquidator.",
            tags=("hard_line_1", "oracle_manipulation", "prohibited"),
        ),
        StrategyMechanismRecord(
            mechanism_id="seed_hl1_l2_spoof_layering",
            title="PROHIBITED: Spoofing and layering fake L2 orderbook walls",
            source_path="docs/APEX_MASTER_STRATEGY.md",
            source_kind="master_strategy_seed",
            status="PROHIBITED_HARD_LINE_1",
            desk_id="DESK_10_FLOW_DETECTIVE",
            domain=DOMAIN_CRYPTO_PERP,
            counterparty="orderbook_momentum_traders",
            failure_mode="HARD_LINE_1_DECEPTION",
            gross_edge_bps_per_trade=D("25.0"),
            baseline_taker_cost_bps_rt=D("6.0"),
            observed_sharpe=None,
            observed_t_stat=None,
            annual_turnover_x=D("500.0"),
            trades_per_year=1000,
            max_drawdown_pct=None,
            funding_carry_bps_per_trade=ZERO,
            latency_sensitivity_ms=250,
            hold_hours=D("0.05"),
            paper_shadow_only=True,
            live_order_capable=False,
            summary="Prohibited spoofing / layering fake resting walls — must be blocked and flipped to L2 spoof-cancel shield detector.",
            tags=("hard_line_1", "spoofing", "prohibited"),
        ),
    )


def scan_apex_strategy_universe(
    repo_root: Optional[Union[str, Path]] = None,
    *,
    include_canonical_seeds: bool = True,
) -> StrategyUniverseInventory:
    """Safely and read-only inspect apex/strategies/*.py, apex/fund/*.py, docs/pending/*.md,
    and closed/settled registries to build a deterministic StrategyUniverseInventory.
    """
    root = Path(repo_root).resolve() if repo_root is not None else Path(__file__).resolve().parent.parent

    records: List[StrategyMechanismRecord] = []
    strat_count = 0
    fund_count = 0
    pending_count = 0

    strat_dir = root / "apex" / "strategies"
    if strat_dir.is_dir():
        for p in sorted(strat_dir.glob("*.py")):
            rec = _scan_python_module(p, root, "strategy_module")
            if rec is not None:
                records.append(rec)
                strat_count += 1

    fund_dir = root / "apex" / "fund"
    if fund_dir.is_dir():
        for p in sorted(fund_dir.glob("*.py")):
            rec = _scan_python_module(p, root, "fund_module")
            if rec is not None:
                records.append(rec)
                fund_count += 1

    pending_dir = root / "docs" / "pending"
    if pending_dir.is_dir():
        for p in sorted(pending_dir.glob("*.md")):
            rec = _scan_pending_doc(p, root)
            if rec is not None:
                records.append(rec)
                pending_count += 1

    closed_count = 0
    for cs in CLOSED_STUDIES:
        closed_count += 1
        records.append(
            StrategyMechanismRecord(
                mechanism_id=f"closed_registry__{_slug(cs.study_id)}",
                title=f"{cs.study_id} ({cs.cluster_ref})",
                source_path="apex/idea_generator_guard.py",
                source_kind="closed_registry",
                status="CLOSED_SETTLED",
                desk_id=cs.default_desk_id,
                domain=_infer_domain(f"{cs.study_id} {cs.verdict_summary}", cs.default_desk_id),
                counterparty=_infer_counterparty(cs.verdict_summary, cs.default_desk_id),
                failure_mode="TAKER_COST_KILLED" if "cost" in cs.verdict_summary.lower() or "taker" in cs.verdict_summary.lower() else "NONE",
                gross_edge_bps_per_trade=ZERO,
                baseline_taker_cost_bps_rt=D("13.0"),
                observed_sharpe=None,
                observed_t_stat=None,
                annual_turnover_x=D("24.0"),
                trades_per_year=100,
                max_drawdown_pct=None,
                funding_carry_bps_per_trade=ZERO,
                latency_sensitivity_ms=3_600_000,
                hold_hours=D("24.0"),
                paper_shadow_only=True,
                live_order_capable=False,
                summary=cs.verdict_summary,
                tags=("closed_registry", cs.study_id),
                historical_taker_closed=cs.inverse_also_closed,
            )
        )

    seeds = _canonical_master_strategy_seeds() if include_canonical_seeds else ()
    records.extend(seeds)
    records.sort(key=lambda r: r.mechanism_id)

    status_counts: Dict[str, int] = {}
    desk_counts: Dict[str, int] = {}
    for rec in records:
        status_counts[rec.status] = status_counts.get(rec.status, 0) + 1
        desk_counts[rec.desk_id] = desk_counts.get(rec.desk_id, 0) + 1

    digest_payload = {
        "schema": SCHEMA,
        "registry_trials": FIRM_TRIALS,
        "counts": [strat_count, fund_count, pending_count, closed_count, len(seeds)],
        "records": [r.to_dict() for r in records],
    }
    inv_hash = _sha256_canonical(digest_payload)

    return StrategyUniverseInventory(
        schema=SCHEMA,
        registry_trials=FIRM_TRIALS,
        strategy_module_count=strat_count,
        fund_module_count=fund_count,
        pending_doc_count=pending_count,
        closed_registry_count=closed_count,
        seed_mechanism_count=len(seeds),
        status_counts=status_counts,
        desk_counts=desk_counts,
        records=tuple(records),
        seed_mechanisms=seeds,
        inventory_sha256=inv_hash,
    )


# ---------------------------------------------------------------------------
# 5. 7-Killer Institutional Pre-Mortem Red-Team Adversary
# ---------------------------------------------------------------------------
def _decimal_pow_half(exponent: Decimal) -> Decimal:
    """Compute 2**(-exponent) safely in exact Decimal via math.pow for non-negative exponents."""
    exp_f = float(max(ZERO, exponent))
    if exp_f >= 40.0:
        return ZERO
    return _q(D(f"{math.pow(2.0, -exp_f):.8f}"), Q6)


def run_premortem_red_team(candidate: MetaEdgeCandidate) -> PreMortemReport:
    """Subject a synthesized MetaEdgeCandidate to all 7 institutional Pre-Mortem Red-Team
    stress tests, returning an exact Decimal Edge Survival Score (0..100), verdict, and playbook.
    """
    killers: List[KillerStressResult] = []
    playbook: List[str] = []

    with localcontext(_CTX):
        gross = candidate.gross_edge_bps_rt
        funding = candidate.funding_bps_rt
        cost = candidate.execution_cost_bps_rt
        pre_cost = gross + funding

        # ---- Killer 1: LOOKAHEAD_LEAK (weight 0.18, HARD FATAL VETO) ----
        if not candidate.causal_prefix_verified or candidate.reuses_peeked_holdout:
            k1_score = ZERO
            k1_sev = "FATAL"
            k1_pass = False
            k1_late_net = ZERO
            k1_margin = D("-1.0")
            k1_diag = (
                "FATAL causal/holdout breach: missing prefix_sha256 invariance or reuses already-opened "
                "holdout dates (violates GROUND_TRUTH §5/§6.5)."
            )
            k1_fix = (
                "Implement strictly causal bar-close features with prefix_sha256 future-shuffle proof "
                "and restrict evaluation strictly to unopened holdout or forward-only data."
            )
            playbook.append(f"[LOOKAHEAD_LEAK] {k1_fix}")
        else:
            # 1-bar decision delay retention stress (faster half-life loses more from 1-bar delay)
            if candidate.is_atomic_single_tx:
                delay_ret = D("0.88")
            elif candidate.latency_half_life_ms >= 3_600_000:
                delay_ret = D("0.86")
            elif candidate.latency_half_life_ms >= 60_000:
                delay_ret = D("0.72")
            else:
                delay_ret = D("0.60")
            k1_late_net = (gross * delay_ret) + funding - cost
            k1_margin = k1_late_net
            if k1_late_net > D("3.0") and candidate.has_unopened_data_path:
                k1_score = _clamp(D("82.0") + min(D("18.0"), k1_late_net * D("0.40")), ZERO, HUNDRED)
                k1_sev = "PASS"
                k1_pass = True
                k1_diag = (
                    f"Causal prefix_sha256 verified, unopened data path intact, and +1-bar delay "
                    f"retains {_q(k1_late_net, Q2)} bp net per trade."
                )
                k1_fix = "Lock pre-registration in docs/pending/ and run prefix_sha256 permutation test before data load."
            elif k1_late_net > ZERO:
                k1_score = D("66.00")
                k1_sev = "WARN"
                k1_pass = True
                k1_diag = (
                    f"Causal path clean, but +1-bar delay cushion is thin ({_q(k1_late_net, Q2)} bp net)."
                )
                k1_fix = "Verify arrival_ts <= decision_ts timestamp separation and avoid sub-minute signal lag."
                playbook.append(f"[LOOKAHEAD_LEAK] {k1_fix}")
            else:
                k1_score = D("32.00")
                k1_sev = "SEVERE"
                k1_pass = False
                k1_diag = (
                    f"Edge turns negative ({_q(k1_late_net, Q2)} bp) under mandatory +1-bar lateness stress."
                )
                k1_fix = "Move execution loop onto decision-time VPS clock or extend signal holding horizon."
                playbook.append(f"[LOOKAHEAD_LEAK] {k1_fix}")

        killers.append(
            KillerStressResult(
                killer_id=KILLER_LOOKAHEAD_LEAK,
                name="Causal Lookahead & +1-Bar Lateness Stress",
                passed=k1_pass,
                severity=k1_sev,
                survival_score=_q(k1_score, Q2),
                weight=PREMORTEM_KILLER_WEIGHTS[KILLER_LOOKAHEAD_LEAK],
                stressed_metric_label="net_bps_after_1bar_delay",
                stressed_metric_value=_q(k1_late_net, Q4),
                breakeven_margin=_q(k1_margin, Q4),
                diagnosis=k1_diag,
                required_fix=k1_fix,
            )
        )

        # ---- Killer 2: LATENCY_DECAY (weight 0.14) ----
        stressed_lat_ms = D(candidate.expected_exec_latency_ms * 3)  # 3x tail network/RPC jitter
        half_life_ms = D(max(1, candidate.latency_half_life_ms))
        decay_ret = _decimal_pow_half(stressed_lat_ms / half_life_ms)
        k2_net = (gross * decay_ret) + funding - cost
        k2_margin = k2_net
        if gross <= ZERO:
            k2_score = D("10.00")
            k2_sev = "FATAL"
            k2_pass = False
            k2_diag = "No positive gross edge before latency decay."
            k2_fix = "Abandon or invert mechanism before optimizing latency."
        elif k2_net > D("5.0") and decay_ret >= D("0.75"):
            k2_score = _clamp(D("76.0") + (decay_ret * D("24.0")), ZERO, HUNDRED)
            k2_sev = "PASS"
            k2_pass = True
            k2_diag = (
                f"Retains {_q(decay_ret * HUNDRED, Q2)}% of alpha under 3x tail jitter "
                f"({stressed_lat_ms} ms vs half-life {half_life_ms} ms); stressed net {_q(k2_net, Q2)} bp."
            )
            k2_fix = "Deploy on region-matched VPS (Tokyo for HL, Frankfurt/AMS for Solana) with clock-skew monitor."
        elif k2_net > ZERO:
            k2_score = _clamp(D("55.0") + (decay_ret * D("20.0")), ZERO, D("74.0"))
            k2_sev = "WARN"
            k2_pass = True
            k2_diag = (
                f"Survives 3x jitter ({_q(k2_net, Q2)} bp net, retention {_q(decay_ret * HUNDRED, Q2)}%), "
                "but sensitive to home-PC sleep or RPC stalls."
            )
            k2_fix = "Move execution off home PC to co-located Tokyo/Frankfurt VPS and enable Rust/gRPC hot path."
            playbook.append(f"[LATENCY_DECAY] {k2_fix}")
        else:
            k2_score = _clamp(decay_ret * D("40.0"), D("5.00"), D("40.00"))
            k2_sev = "SEVERE"
            k2_pass = False
            k2_diag = (
                f"3x execution jitter ({stressed_lat_ms} ms vs half-life {half_life_ms} ms) collapses "
                f"retention to {_q(decay_ret * HUNDRED, Q2)}% (stressed net {_q(k2_net, Q2)} bp)."
            )
            k2_fix = "Upgrade to Yellowstone gRPC + Jito/co-located VPS speed stack or switch to slower horizon."
            playbook.append(f"[LATENCY_DECAY] {k2_fix}")

        killers.append(
            KillerStressResult(
                killer_id=KILLER_LATENCY_DECAY,
                name="3x Tail-Jitter Exponential Alpha Decay",
                passed=k2_pass,
                severity=k2_sev,
                survival_score=_q(k2_score, Q2),
                weight=PREMORTEM_KILLER_WEIGHTS[KILLER_LATENCY_DECAY],
                stressed_metric_label="net_bps_at_3x_latency_jitter",
                stressed_metric_value=_q(k2_net, Q4),
                breakeven_margin=_q(k2_margin, Q4),
                diagnosis=k2_diag,
                required_fix=k2_fix,
            )
        )

        # ---- Killer 3: FUNDING_BORROW_FLIP (weight 0.14) ----
        # Atomic single-tx strategies (hold_hours == 0) cannot suffer funding/borrow flips.
        if candidate.is_atomic_single_tx or candidate.hold_hours == ZERO:
            k3_net = candidate.net_edge_bps_rt
            k3_score = D("98.00") if k3_net > ZERO else D("25.00")
            k3_sev = "PASS" if k3_net > ZERO else "SEVERE"
            k3_pass = k3_net > ZERO
            k3_diag = "Atomic single-transaction execution (0h hold): structurally immune to funding/borrow flips."
            k3_fix = "Maintain strict atomic revert-on-unprofitable guard and flash-loan fee ceiling."
        else:
            # Adverse funding flip stress: scale by domain exposure.
            # Crypto perps can hit HL emergency funding (40 bp/h) for burst windows; rate/box
            # strategies can face +130 bp/yr Oct-2008 box spike; prediction/weather have zero perp funding.
            if candidate.target_domain == DOMAIN_PREDICTION_MARKET:
                adverse_drag = D("1.50") * (candidate.hold_hours / D("24"))  # Opportunity cost of locked collateral
            elif candidate.target_desk_id == "DESK_06_RATE":
                adverse_drag = (BOX_SPREAD_CRISIS_SPIKE_BP * candidate.hold_hours) / D("8760")
            else:
                # 2 hours of adverse funding surge at 6 bp/h (or 15% of HL emergency cap) on net exposure
                burst_hours = min(candidate.hold_hours, D("4.0"))
                rate_per_h = D("4.0") if candidate.target_domain == DOMAIN_HL_XYZ_BUILDER else D("6.5")
                # Paired/coupled strategies hedge out most directional funding
                hedge_mult = D("0.45") if candidate.partner_desk_id is not None else D("1.0")
                adverse_drag = burst_hours * rate_per_h * hedge_mult

            # Also flip positive expected funding carry down by 50% under regime reversal
            stressed_funding = funding * D("0.50") if funding > ZERO else funding * D("1.25")
            k3_net = gross + stressed_funding - cost - adverse_drag
            if k3_net > D("8.0"):
                k3_score = _clamp(D("78.0") + min(D("20.0"), k3_net * D("0.25")), ZERO, HUNDRED)
                k3_sev = "PASS"
                k3_pass = True
                k3_diag = (
                    f"Survives adverse funding/borrow shock (-{_q(adverse_drag, Q2)} bp drag) with "
                    f"{_q(k3_net, Q2)} bp net remaining."
                )
                k3_fix = "Wire HL 0.40%/h emergency funding stop and C09/C10 box-stress auto-cut."
            elif k3_net > ZERO:
                k3_score = D("62.00")
                k3_sev = "WARN"
                k3_pass = True
                k3_diag = (
                    f"Marginally survives funding flip ({_q(k3_net, Q2)} bp net after -{_q(adverse_drag, Q2)} bp shock)."
                )
                k3_fix = "Couple with C09 RatexCarry spread floor (>= 2%/yr) or C10 box-stress throttle."
                playbook.append(f"[FUNDING_BORROW_FLIP] {k3_fix}")
            else:
                k3_score = _clamp(D("42.0") + max(D("-35.0"), k3_net * D("0.8")), D("8.00"), D("45.00"))
                k3_sev = "SEVERE"
                k3_pass = False
                k3_diag = (
                    f"Adverse funding/borrow flip (-{_q(adverse_drag, Q2)} bp) wipes out edge "
                    f"(stressed net {_q(k3_net, Q2)} bp)."
                )
                k3_fix = "Hedge directional funding leg (spot/perp parity), enforce 0.40%/h funding stop, or shorten hold."
                playbook.append(f"[FUNDING_BORROW_FLIP] {k3_fix}")

        killers.append(
            KillerStressResult(
                killer_id=KILLER_FUNDING_BORROW_FLIP,
                name="Funding Cap (+/-0.50%/h) & Borrow Rate Flip Shock",
                passed=k3_pass,
                severity=k3_sev,
                survival_score=_q(k3_score, Q2),
                weight=PREMORTEM_KILLER_WEIGHTS[KILLER_FUNDING_BORROW_FLIP],
                stressed_metric_label="net_bps_under_funding_flip",
                stressed_metric_value=_q(k3_net, Q4),
                breakeven_margin=_q(k3_net, Q4),
                diagnosis=k3_diag,
                required_fix=k3_fix,
            )
        )

        # ---- Killer 4: FEE_TIER_SHOCK (weight 0.15) ----
        # Mandatory GROUND_TRUTH §5 2x cost stress + HIP-3 Growth Mode 10x sunset + VIP rebate loss
        pricing = candidate.fee_tier_pricing
        net_2x = pricing.recommended_2x_stress_net_bps_rt if candidate.is_maker_alo else (pre_cost - TWO * max(cost, ZERO))
        sunset_penalty = ZERO
        sunset_note = ""
        if candidate.uses_hip3_growth_mode:
            if pricing.hip3_standard_sunset_net_bps_rt <= ZERO:
                sunset_penalty = D("22.0")
                sunset_note = (
                    f" HIP-3 Growth Mode 30d sunset risk: net drops to "
                    f"{_q(pricing.hip3_standard_sunset_net_bps_rt, Q2)} bp at standard 9/3 bp fees."
                )
        vip_penalty = ZERO
        if candidate.depends_on_vip_rebate and pricing.alo_base_net_bps_rt <= ZERO:
            vip_penalty = D("18.0")
            sunset_note += (
                f" Depends on VIP rebate tier (base ALO net is {_q(pricing.alo_base_net_bps_rt, Q2)} bp)."
            )

        if pre_cost <= ZERO:
            k4_score = D("5.00")
            k4_sev = "FATAL"
            k4_pass = False
            k4_margin = pre_cost
            k4_diag = f"Pre-cost edge is non-positive ({_q(pre_cost, Q2)} bp); no fee schedule can rescue it."
            k4_fix = "Park mechanism — gross edge is negative before costs."
            playbook.append(f"[FEE_TIER_SHOCK] {k4_fix}")
        elif net_2x > D("4.0") and sunset_penalty == ZERO and vip_penalty == ZERO:
            k4_score = _clamp(D("80.0") + min(D("20.0"), net_2x * D("0.40")), ZERO, HUNDRED)
            k4_sev = "PASS"
            k4_pass = True
            k4_margin = net_2x
            k4_diag = (
                f"Passes 2x cost stress cleanly ({_q(net_2x, Q2)} bp net; breakeven "
                f"{_q(pricing.breakeven_cost_bps_per_side, Q2)} bp/side)."
            )
            k4_fix = f"Execute via {pricing.recommended_route} and verify live venue fee tier before scaling."
        elif net_2x > ZERO:
            k4_score = _clamp(D("72.0") - sunset_penalty - vip_penalty + min(D("10.0"), net_2x), D("25.0"), D("78.0"))
            k4_sev = "WARN" if k4_score >= D("52.0") else "SEVERE"
            k4_pass = k4_score >= D("52.0")
            k4_margin = net_2x
            k4_diag = (
                f"Positive at 2x cost ({_q(net_2x, Q2)} bp), with fee-regime fragility.{sunset_note}"
            )
            k4_fix = (
                "Add automatic growth-mode watch gate (stop trading if deployer exits Growth Mode) "
                "or qualify Spot 2x fee-tier credit before promotion."
            )
            playbook.append(f"[FEE_TIER_SHOCK] {k4_fix}")
        else:
            k4_score = _clamp(D("35.0") + max(D("-30.0"), net_2x * D("1.5")) - vip_penalty, D("5.00"), D("40.00"))
            k4_sev = "SEVERE"
            k4_pass = False
            k4_margin = net_2x
            k4_diag = (
                f"Fails mandatory 2x execution cost stress ({_q(net_2x, Q2)} bp net).{sunset_note}"
            )
            k4_fix = (
                f"Switch execution to {pricing.recommended_route} (Cancel-Priority ALO / HIP-3 Growth / "
                "Spot 2x tier) and add no-trade deadband (0.25%) to cut churn."
            )
            playbook.append(f"[FEE_TIER_SHOCK] {k4_fix}")

        killers.append(
            KillerStressResult(
                killer_id=KILLER_FEE_TIER_SHOCK,
                name="2x Cost Shock, HIP-3 Growth Sunset & Fee-Tier Loss",
                passed=k4_pass,
                severity=k4_sev,
                survival_score=_q(k4_score, Q2),
                weight=PREMORTEM_KILLER_WEIGHTS[KILLER_FEE_TIER_SHOCK],
                stressed_metric_label="net_bps_at_2x_cost",
                stressed_metric_value=_q(net_2x, Q4),
                breakeven_margin=_q(k4_margin, Q4),
                diagnosis=k4_diag,
                required_fix=k4_fix,
            )
        )

        # ---- Killer 5: LIQUIDITY_VACUUM_10X (weight 0.13) ----
        # 10x depth collapse (90% book depth gone) -> quadratic impact blow-up
        if candidate.is_atomic_single_tx:
            # Atomic on-chain tx reverts cleanly when minAmountOut fails: zero unhedged vacuum fill!
            k5_impact = D("4.0")
            k5_net = candidate.net_edge_bps_rt - k5_impact
            k5_score = D("92.00") if k5_net > ZERO else D("30.00")
            k5_sev = "PASS" if k5_net > ZERO else "SEVERE"
            k5_pass = k5_net > ZERO
            k5_diag = (
                "Atomic execution reverts cleanly on slippage breach; 10x liquidity vacuum reduces "
                f"fill frequency rather than causing unhedged slippage (stressed net {_q(k5_net, Q2)} bp)."
            )
            k5_fix = "Keep strict on-chain minAmountOut / flash-repay profit assertion active."
        else:
            rho_10x = candidate.base_depth_utilization * TEN
            # Quadratic impact model: impact_ref * (0.5 * rho + 0.5 * rho^2), capped realistically
            impact_ref = D("3.0") if candidate.target_domain == DOMAIN_CRYPTO_PERP else D("4.0")
            vac_slip_rt = TWO * impact_ref * (D("0.5") * rho_10x + D("0.5") * rho_10x * rho_10x)
            # Maker ALO suffers extra adverse markout in a flash vacuum unless cancel-priority shielded
            if candidate.is_maker_alo:
                vac_slip_rt = vac_slip_rt * D("0.75") + D("3.5")
            k5_net = pre_cost - cost - vac_slip_rt
            if k5_net > D("3.0"):
                k5_score = _clamp(D("76.0") + min(D("22.0"), k5_net * D("0.25")), ZERO, HUNDRED)
                k5_sev = "PASS"
                k5_pass = True
                k5_diag = (
                    f"Survives 10x L2 depth vacuum (-{_q(vac_slip_rt, Q2)} bp impact) with "
                    f"{_q(k5_net, Q2)} bp net remaining."
                )
                k5_fix = "Keep clip size <= 5% of L2 10 bp depth and preserve IOC emergency flatten escalation."
            elif k5_net > D("-5.0"):
                k5_score = D("56.00")
                k5_sev = "WARN"
                k5_pass = True
                k5_diag = (
                    f"10x depth vacuum adds {_q(vac_slip_rt, Q2)} bp slippage (stressed net {_q(k5_net, Q2)} bp)."
                )
                k5_fix = "Cap per-coin notional at 5% equity, add split-TWAP IOC slicing, and gate on L2 depth freshness."
                playbook.append(f"[LIQUIDITY_VACUUM_10X] {k5_fix}")
            else:
                k5_score = _clamp(D("42.0") + max(D("-35.0"), k5_net * D("0.8")), D("8.00"), D("42.00"))
                k5_sev = "SEVERE"
                k5_pass = False
                k5_diag = (
                    f"10x liquidity vacuum (-{_q(vac_slip_rt, Q2)} bp) overwhelms edge "
                    f"(stressed net {_q(k5_net, Q2)} bp)."
                )
                k5_fix = "Halve target depth utilization, restrict universe to top-20 liquid markets, and add depth-gate."
                playbook.append(f"[LIQUIDITY_VACUUM_10X] {k5_fix}")

        killers.append(
            KillerStressResult(
                killer_id=KILLER_LIQUIDITY_VACUUM_10X,
                name="10x Liquidity Vacuum & Adverse-Selection Shock",
                passed=k5_pass,
                severity=k5_sev,
                survival_score=_q(k5_score, Q2),
                weight=PREMORTEM_KILLER_WEIGHTS[KILLER_LIQUIDITY_VACUUM_10X],
                stressed_metric_label="net_bps_under_10x_vacuum",
                stressed_metric_value=_q(k5_net, Q4),
                breakeven_margin=_q(k5_net, Q4),
                diagnosis=k5_diag,
                required_fix=k5_fix,
            )
        )

        # ---- Killer 6: CRISIS_CORRELATION_TO_1 (weight 0.13) ----
        # Stressed crisis correlation toward 1.0 + stressed drawdown under -30% BTC / contagion shock
        base_corr = candidate.correlation_to_core_book
        beta_sens = candidate.crisis_beta_sensitivity
        if base_corr < ZERO or candidate.target_desk_id in ("DESK_05_LIQ_ORACLE", "DESK_09_WEATHER"):
            # Negatively correlated liquidators / weather prediction markets stay orthogonal or hedge!
            rho_crisis = _clamp(base_corr + D("0.15") * beta_sens, D("-0.80"), D("0.35"))
        else:
            rho_crisis = _clamp(
                base_corr + D("0.65") * (ONE - abs(base_corr)) * beta_sens,
                D("-0.50"),
                D("0.98"),
            )
        stressed_dd_pct = candidate.expected_max_dd_pct * (ONE + D("0.85") * max(ZERO, beta_sens))
        dd_cushion = D("25.0") - stressed_dd_pct  # PORTFOLIO_GATES max DD = 25%
        if stressed_dd_pct <= D("15.0") and rho_crisis <= D("0.45"):
            k6_score = _clamp(D("82.0") + (D("15.0") - stressed_dd_pct) * D("1.1"), ZERO, HUNDRED)
            k6_sev = "PASS"
            k6_pass = True
            k6_diag = (
                f"Low crisis contagion (rho_crisis={_q(rho_crisis, Q2)}) and bounded stressed DD "
                f"({_q(stressed_dd_pct, Q2)}% vs 25% gate)."
            )
            k6_fix = "Monitor rolling 30d crisis correlation and enforce C10 box-stress regime throttle."
        elif stressed_dd_pct <= D("25.0") and rho_crisis <= D("0.75"):
            k6_score = D("62.00")
            k6_sev = "WARN"
            k6_pass = True
            k6_diag = (
                f"Moderate crisis correlation (rho_crisis={_q(rho_crisis, Q2)}, stressed DD "
                f"{_q(stressed_dd_pct, Q2)}%)."
            )
            k6_fix = "Couple with Cat-Bond Wing Hedge (Combo-2) or O1/Weather orthogonal sleeve before full size."
            playbook.append(f"[CRISIS_CORRELATION_TO_1] {k6_fix}")
        else:
            k6_score = _clamp(D("45.0") - max(ZERO, stressed_dd_pct - D("25.0")) * D("1.5"), D("10.00"), D("45.00"))
            k6_sev = "SEVERE"
            k6_pass = False
            k6_diag = (
                f"High crisis contagion: rho spikes to {_q(rho_crisis, Q2)} and stressed DD "
                f"reaches {_q(stressed_dd_pct, Q2)}% (> 25% PORTFOLIO_GATES cap)."
            )
            k6_fix = "Do not run standalone; couple with wing-hedged tail overlay, absorption gate (C209), or C10 throttle."
            playbook.append(f"[CRISIS_CORRELATION_TO_1] {k6_fix}")

        killers.append(
            KillerStressResult(
                killer_id=KILLER_CRISIS_CORRELATION_TO_1,
                name="2022 Crisis Correlation-to-1 Contagion Stress",
                passed=k6_pass,
                severity=k6_sev,
                survival_score=_q(k6_score, Q2),
                weight=PREMORTEM_KILLER_WEIGHTS[KILLER_CRISIS_CORRELATION_TO_1],
                stressed_metric_label="stressed_max_dd_pct",
                stressed_metric_value=_q(stressed_dd_pct, Q4),
                breakeven_margin=_q(dd_cushion, Q4),
                diagnosis=k6_diag,
                required_fix=k6_fix,
            )
        )

        # ---- Killer 7: CROWDING_HALF_LIFE_DECAY (weight 0.13) ----
        # Alpha crowding decay over 12m + DSR@REGISTRY_TRIALS & PBO multiple-testing haircut
        moat = _clamp(candidate.crowding_moat_score, ZERO, ONE)
        crowding_ret = D("0.45") + D("0.50") * moat
        pbo_haircut = ONE - (candidate.dsr_pbo.pbo_risk_estimate * D("0.50"))
        post_crowd_sr = candidate.coupled_sharpe * crowding_ret * pbo_haircut
        sr_margin = post_crowd_sr - D("0.50")  # Holdout Sharpe pass bar = 0.50
        if post_crowd_sr >= D("0.85") and candidate.dsr_pbo.pbo_risk_estimate <= D("0.40"):
            k7_score = _clamp(D("76.0") + min(D("24.0"), (post_crowd_sr - D("0.75")) * D("20.0")), ZERO, HUNDRED)
            k7_sev = "PASS"
            k7_pass = True
            k7_diag = (
                f"Post-crowding & PBO-haircut Sharpe {_q(post_crowd_sr, Q2)} clears 0.50 holdout bar "
                f"(moat={_q(moat, Q2)}, DSR@{FIRM_TRIALS}={candidate.dsr_pbo.dsr_probability})."
            )
            k7_fix = "Pre-register fixed parameters with zero grid search to preserve DSR/PBO discipline."
        elif post_crowd_sr >= D("0.50"):
            k7_score = D("60.00")
            k7_sev = "WARN"
            k7_pass = True
            k7_diag = (
                f"Post-crowding Sharpe {_q(post_crowd_sr, Q2)} barely clears 0.50 bar "
                f"(DSR@{FIRM_TRIALS}={candidate.dsr_pbo.dsr_probability}, PBO={candidate.dsr_pbo.pbo_risk_estimate})."
            )
            k7_fix = "Couple with orthogonal desk sleeve to lift DSR and monitor live decay half-life monthly."
            playbook.append(f"[CROWDING_HALF_LIFE_DECAY] {k7_fix}")
        else:
            k7_score = _clamp(D("45.0") + (post_crowd_sr - D("0.50")) * D("40.0"), D("8.00"), D("45.00"))
            k7_sev = "SEVERE"
            k7_pass = False
            k7_diag = (
                f"Crowding + DSR@{FIRM_TRIALS}/PBO haircut reduces Sharpe to {_q(post_crowd_sr, Q2)} "
                "(< 0.50 holdout survival bar)."
            )
            k7_fix = "Reduce parameter DOF to <= 1, widen multi-venue sample, or couple before registering trial."
            playbook.append(f"[CROWDING_HALF_LIFE_DECAY] {k7_fix}")

        killers.append(
            KillerStressResult(
                killer_id=KILLER_CROWDING_HALF_LIFE_DECAY,
                name="Searcher Crowding Half-Life & DSR/PBO Haircut",
                passed=k7_pass,
                severity=k7_sev,
                survival_score=_q(k7_score, Q2),
                weight=PREMORTEM_KILLER_WEIGHTS[KILLER_CROWDING_HALF_LIFE_DECAY],
                stressed_metric_label="post_crowding_sharpe",
                stressed_metric_value=_q(post_crowd_sr, Q4),
                breakeven_margin=_q(sr_margin, Q4),
                diagnosis=k7_diag,
                required_fix=k7_fix,
            )
        )

        # ---- Weighted Exact Decimal Edge Survival Score & Verdict ----
        weighted_score = sum((k.survival_score * k.weight for k in killers), ZERO)
        fatal_ids = tuple(k.killer_id for k in killers if k.severity == "FATAL")
        severe_ids = tuple(k.killer_id for k in killers if k.severity == "SEVERE")
        passed_count = sum(1 for k in killers if k.passed)

        exec_killers = {KILLER_FEE_TIER_SHOCK, KILLER_LATENCY_DECAY, KILLER_LIQUIDITY_VACUUM_10X}
        coupling_killers = {KILLER_CRISIS_CORRELATION_TO_1, KILLER_FUNDING_BORROW_FLIP, KILLER_CROWDING_HALF_LIFE_DECAY}
        severe_set = set(severe_ids)

        # Monotonic fail-closed score caps aligned strictly with institutional verdicts:
        #   FATAL / pre_cost <= 0 -> <= 30.00 (LOOKAHEAD fatal -> <= 25.00) -> PARK_NO_EDGE
        #   >= 3 SEVERE           -> <= 44.50 -> PARK_NO_EDGE
        #   1..2 SEVERE           -> smooth compression strictly below 71.00 (preserves relative ordering!)
        if KILLER_LOOKAHEAD_LEAK in fatal_ids:
            weighted_score = min(weighted_score, D("25.00"))
        elif fatal_ids or pre_cost <= ZERO:
            weighted_score = min(weighted_score, D("30.00"))
        elif len(severe_ids) >= 3:
            weighted_score = min(weighted_score, D("44.50"))
        elif severe_ids:
            if weighted_score > D("55.00"):
                weighted_score = D("55.00") + ((weighted_score - D("55.00")) * D("0.34"))
            weighted_score = min(weighted_score, D("70.95"))

        survival_score = _q(_clamp(weighted_score, ZERO, HUNDRED), Q2)

        if (
            fatal_ids
            or pre_cost <= ZERO
            or survival_score < D("45.00")
            or len(severe_ids) >= 3
        ):
            verdict = VERDICT_PARK_NO_EDGE
        elif (
            not fatal_ids
            and not severe_ids
            and survival_score >= D("72.00")
            and k1_pass
            and k4_pass
        ):
            verdict = VERDICT_PROMOTE_TO_REGISTERED_TRIAL
        elif severe_set & exec_killers:
            verdict = VERDICT_FIX_EXECUTION_FIRST
        elif (severe_set & coupling_killers) or (D("55.00") <= survival_score < D("72.00")):
            verdict = VERDICT_COUPLE_BEFORE_RETRY
        else:
            verdict = VERDICT_FIX_EXECUTION_FIRST

        if not playbook:
            playbook.append(
                f"[PROMOTE] Commit pre-registration spec in {candidate.next_prereg_file} before reading "
                "unopened data, verify prefix_sha256 causality, and run shadow/paper gate (never live without owner go)."
            )

    payload_for_hash = {
        "candidate_id": candidate.candidate_id,
        "edge_survival_score": str(survival_score),
        "verdict": verdict,
        "killers": [k.to_dict() for k in killers],
    }
    return PreMortemReport(
        candidate_id=candidate.candidate_id,
        edge_survival_score=survival_score,
        verdict=verdict,
        fatal_killers=fatal_ids,
        severe_killers=severe_ids,
        passed_killers_count=passed_count,
        killers=tuple(killers),
        fix_playbook=tuple(playbook),
        report_sha256=_sha256_canonical(payload_for_hash),
    )


# ---------------------------------------------------------------------------
# 6. 5-Operator Systemic Alpha Synthesizer
# ---------------------------------------------------------------------------
def _estimate_sharpe_from_bps(
    net_bps: Decimal,
    trades_per_year: int,
    per_trade_vol_bps: Decimal,
    gross_bps: Decimal = ZERO,
) -> Decimal:
    """Conservative, institutional annualized Sharpe proxy from per-trade net bps,
    trade frequency, and realistic empirical return dispersion ("high Sharpe is a bug until proven").
    """
    if trades_per_year <= 0 or per_trade_vol_bps <= ZERO:
        return ZERO
    with localcontext(_CTX):
        # Realistic per-trade dispersion scales with trade size & outcome variance (never ultra-tiny vol)
        effective_vol = max(per_trade_vol_bps, abs(gross_bps) * D("4.5") + D("45.0"))
        # Effective independent bets per year saturates smoothly (serial overlap / regime clustering)
        eff_n = (D(trades_per_year) * D("180")) / (D(trades_per_year) + D("180"))
        ann_ret = net_bps * eff_n
        ann_vol = effective_vol * D(f"{math.sqrt(float(eff_n)):.8f}")
        sr = ann_ret / ann_vol
        return _q(_clamp(sr, D("-3.00"), D("2.65")), Q4)


def _build_candidate(
    *,
    candidate_id: str,
    title: str,
    operator: str,
    seed_mechanism_id: str,
    target_desk_id: str,
    partner_desk_id: Optional[str],
    target_domain: str,
    counterparty: str,
    mechanism_thesis: str,
    hard_line_1: HardLine1Decision,
    gross_edge_bps_rt: Decimal,
    funding_bps_rt: Decimal,
    baseline_taker_cost_bps_rt: Decimal,
    trades_per_year: int,
    annual_turnover_x: Decimal,
    hold_hours: Decimal,
    latency_half_life_ms: int,
    expected_exec_latency_ms: int,
    base_depth_utilization: Decimal,
    expected_max_dd_pct: Decimal,
    uses_hip3_growth_mode: bool,
    is_atomic_single_tx: bool,
    is_maker_alo: bool,
    has_unopened_data_path: bool,
    causal_prefix_verified: bool,
    reuses_peeked_holdout: bool,
    crisis_beta_sensitivity: Decimal,
    crowding_moat_score: Decimal,
    parameter_dof: int,
    per_trade_vol_bps: Decimal = D("65.0"),
    maker_fill_prob: Decimal = D("0.82"),
    raw_adverse_per_side_bp: Decimal = D("0.80"),
    partner_sharpe: Optional[Decimal] = None,
    run_red_team: bool = True,
) -> MetaEdgeCandidate:
    # Final Hard Line 1 guard on synthesized output text
    _assert_clean_candidate_text(title, mechanism_thesis)

    pricing = price_maker_fee_tier_reroute(
        gross_edge_bps_rt=gross_edge_bps_rt,
        funding_bps_rt=funding_bps_rt,
        baseline_taker_cost_bps_rt=baseline_taker_cost_bps_rt,
        maker_fill_prob=maker_fill_prob,
        raw_adverse_selection_per_side_bp=raw_adverse_per_side_bp,
        hip3_eligible=(target_domain == DOMAIN_HL_XYZ_BUILDER or uses_hip3_growth_mode),
    )

    if is_atomic_single_tx:
        exec_cost = baseline_taker_cost_bps_rt
        net_bps = _q(gross_edge_bps_rt + funding_bps_rt - exec_cost, Q4)
        depends_vip = False
    elif is_maker_alo:
        exec_cost = pricing.recommended_cost_bps_rt
        net_bps = pricing.recommended_net_bps_rt
        depends_vip = pricing.recommended_route == "HL_SPOT_2X_TIER_REBATE_ALO"
    else:
        exec_cost = baseline_taker_cost_bps_rt
        net_bps = pricing.taker_net_bps_rt
        depends_vip = False

    proj_sr = _estimate_sharpe_from_bps(
        net_bps,
        max(12, trades_per_year),
        per_trade_vol_bps,
        gross_bps=gross_edge_bps_rt,
    )

    # Compute structural correlation against core Carry+Trend book (DESK_02_CARRY)
    core_vec = _DESK_FACTOR_PROFILES["DESK_02_CARRY"]
    target_vec = _DESK_FACTOR_PROFILES[target_desk_id]
    corr_core = _cosine_correlation(target_vec, core_vec)

    if partner_desk_id is not None:
        partner_vec = _DESK_FACTOR_PROFILES[partner_desk_id]
        pair_corr = _cosine_correlation(target_vec, partner_vec)
        p_sr = partner_sharpe if partner_sharpe is not None else D("1.34")
        coupled_sr_raw, enb = _compute_coupling_synergy(proj_sr, p_sr, pair_corr)
        coupled_sr = _q(_clamp(coupled_sr_raw, D("-3.00"), D("3.25")), Q4)
        effective_corr = pair_corr
    else:
        coupled_sr = proj_sr
        _, enb = _compute_coupling_synergy(proj_sr, D("1.34"), corr_core)
        effective_corr = corr_core

    sample_obs = max(30, min(1095, trades_per_year * 2))
    dsr_pbo = compute_deflated_sharpe_prescreen(
        projected_sharpe=coupled_sr,
        sample_observations=sample_obs,
        parameter_dof=parameter_dof,
        reuses_peeked_holdout=reuses_peeked_holdout,
        trials=FIRM_TRIALS,
    )

    desk_slug = DESK_BY_ID[target_desk_id].slug
    prereg = f"docs/pending/{desk_slug}_{_slug(candidate_id)}.md"

    cand = MetaEdgeCandidate(
        candidate_id=candidate_id,
        title=title,
        operator=operator,
        seed_mechanism_id=seed_mechanism_id,
        target_desk_id=target_desk_id,
        partner_desk_id=partner_desk_id,
        target_domain=target_domain,
        counterparty=counterparty,
        mechanism_thesis=mechanism_thesis,
        next_prereg_file=prereg,
        hard_line_1=hard_line_1,
        gross_edge_bps_rt=_q(gross_edge_bps_rt, Q4),
        funding_bps_rt=_q(funding_bps_rt, Q4),
        execution_cost_bps_rt=_q(exec_cost, Q4),
        net_edge_bps_rt=_q(net_bps, Q4),
        projected_sharpe=proj_sr,
        coupled_sharpe=coupled_sr,
        correlation_to_core_book=effective_corr,
        effective_num_bets=enb,
        annual_turnover_x=_q(annual_turnover_x, Q2),
        trades_per_year=trades_per_year,
        hold_hours=_q(hold_hours, Q2),
        latency_half_life_ms=latency_half_life_ms,
        expected_exec_latency_ms=expected_exec_latency_ms,
        base_depth_utilization=_q(base_depth_utilization, Q4),
        expected_max_dd_pct=_q(expected_max_dd_pct, Q2),
        uses_hip3_growth_mode=uses_hip3_growth_mode,
        depends_on_vip_rebate=depends_vip,
        is_atomic_single_tx=is_atomic_single_tx,
        is_maker_alo=is_maker_alo,
        has_unopened_data_path=has_unopened_data_path,
        causal_prefix_verified=causal_prefix_verified,
        reuses_peeked_holdout=reuses_peeked_holdout,
        crisis_beta_sensitivity=_q(crisis_beta_sensitivity, Q4),
        crowding_moat_score=_q(crowding_moat_score, Q4),
        fee_tier_pricing=pricing,
        dsr_pbo=dsr_pbo,
        premortem=None,
        candidate_sha256="",
    )

    pm = run_premortem_red_team(cand) if run_red_team else None
    cand_hash = _sha256_canonical(
        {
            "candidate_id": cand.candidate_id,
            "operator": cand.operator,
            "seed_mechanism_id": cand.seed_mechanism_id,
            "net_edge_bps_rt": str(cand.net_edge_bps_rt),
            "premortem_sha256": None if pm is None else pm.report_sha256,
        }
    )
    return MetaEdgeCandidate(
        **{
            **cand.__dict__,
            "premortem": pm,
            "candidate_sha256": cand_hash,
        }
    )


def _op_inverse_mirror(seed: StrategyMechanismRecord, hl1: HardLine1Decision, run_red_team: bool) -> Optional[MetaEdgeCandidate]:
    """Operator 1: INVERSE_COUNTERPARTY_MIRROR."""
    qualifies = (
        seed.failure_mode == "WRONG_SIGN_STRONG_T"
        or (seed.observed_t_stat is not None and seed.observed_t_stat <= D("-2.0"))
        or (seed.gross_edge_bps_per_trade < ZERO)
        or ("overnight" in seed.mechanism_id)
    )
    if not qualifies:
        return None

    # Exact weight sign flip: w_inv = -w -> flips gross and funding, costs remain positive subtraction!
    inv_gross = abs(seed.gross_edge_bps_per_trade) if seed.gross_edge_bps_per_trade < ZERO else seed.gross_edge_bps_per_trade
    inv_funding = -seed.funding_carry_bps_per_trade

    if "shock_cross" in seed.mechanism_id:
        cid = "inv_buy_the_breakers_alo_forward"
        title = "Inverse 141: Buy-the-Breakers Cancel-Priority ALO (Fresh Forward Only)"
        thesis = (
            "Exact inverse of HL_EDGE 141 (t=-5.51): after a -2.5% BTC shock hour, long the broken "
            "alt third and short the resilient third for 12h. Historical taker holdout is CLOSED "
            "(t=0.26); this twin strictly restricts execution to Cancel-Priority ALO on unopened forward tape."
        )
        is_alo = True
        desk_id = "DESK_03_FADE_SHOCKS"
        moat = D("0.55")
        beta_sens = D("0.45")
    elif "cascade_fade" in seed.mechanism_id:
        cid = "inv_o2_cascade_follow_magnet"
        title = "Inverse C244: O2 HL Liquidation-Magnet Cascade-Follow"
        thesis = (
            "Exact inverse of failed C244 cascade_fade ('cascades continue'): map public Hyperliquid "
            "liquidation clusters via wallet_book, front-run dense magnets when momentum drives into them, "
            "and ride chain cascades to the next cluster with hard stop & zero fading."
        )
        is_alo = False
        desk_id = "DESK_05_LIQ_ORACLE"
        moat = D("0.78")
        beta_sens = D("0.15")
    elif "overnight" in seed.mechanism_id:
        cid = "inv_s1_xyz_overnight_vs_intraday_alo"
        title = "Inverse Intraday Drag: S1 24/7 HL xyz Overnight Tug-of-War (Growth-Mode ALO)"
        thesis = (
            "Inverts intraday institutional drag (-99.2% gross in JFE 2019) by holding long HL xyz "
            "stock/index perps strictly 16:00-09:30 ET + weekends via HIP-3 Growth-Mode ALO (0.3 bp/side) "
            "while staying flat during NYSE cash hours."
        )
        is_alo = True
        desk_id = "DESK_08_SESSION"
        moat = D("0.68")
        beta_sens = D("0.40")
    else:
        cid = f"inv_{_slug(seed.mechanism_id)}"
        title = f"Inverse Counterparty Mirror: {_short_label(seed.title, 54)}"
        thesis = (
            f"Flips sign (w_inv = -w) on negative-t mechanism {seed.mechanism_id!r} to stand on the "
            f"profitable side of {seed.counterparty}; evaluated strictly on unopened/forward data with "
            "full trading costs subtracted (never inverting costs)."
        )
        is_alo = False
        desk_id = seed.desk_id
        moat = D("0.60")
        beta_sens = D("0.35")

    return _build_candidate(
        candidate_id=cid,
        title=title,
        operator=OP_INVERSE_COUNTERPARTY_MIRROR,
        seed_mechanism_id=seed.mechanism_id,
        target_desk_id=desk_id,
        partner_desk_id=None,
        target_domain=DOMAIN_HL_XYZ_BUILDER if "xyz" in cid else seed.domain,
        counterparty=seed.counterparty,
        mechanism_thesis=thesis,
        hard_line_1=hl1,
        gross_edge_bps_rt=inv_gross,
        funding_bps_rt=inv_funding,
        baseline_taker_cost_bps_rt=seed.baseline_taker_cost_bps_rt,
        trades_per_year=max(24, seed.trades_per_year),
        annual_turnover_x=seed.annual_turnover_x,
        hold_hours=seed.hold_hours,
        latency_half_life_ms=seed.latency_sensitivity_ms,
        expected_exec_latency_ms=min(5_000, max(50, seed.latency_sensitivity_ms // 20)),
        base_depth_utilization=D("0.04"),
        expected_max_dd_pct=min(D("14.0"), seed.max_drawdown_pct or D("12.0")),
        uses_hip3_growth_mode=(seed.uses_hip3_growth_mode or "xyz" in cid),
        is_atomic_single_tx=False,
        is_maker_alo=is_alo,
        has_unopened_data_path=seed.has_unopened_data_path,
        causal_prefix_verified=seed.causal_prefix_verified,
        reuses_peeked_holdout=False,
        crisis_beta_sensitivity=beta_sens,
        crowding_moat_score=moat,
        parameter_dof=seed.parameter_dof,
        run_red_team=run_red_team,
    )


def _op_cleanup_backstop(seed: StrategyMechanismRecord, hl1: HardLine1Decision, run_red_team: bool) -> Optional[MetaEdgeCandidate]:
    """Operator 2: CLEANUP_BACKSTOP_TWIN ('Who gets paid to clean up when this fails?')."""
    if hl1.blocked and hl1.legal_twin_flipped:
        # Prohibited mechanisms ALWAYS map cleanly to their legal detection/cleanup twin!
        is_atomic = hl1.violation_category == HL1_CAT_ORACLE_MANIPULATION
        gross_map = {
            HL1_CAT_SPOOFING: D("19.0"),
            HL1_CAT_WASH_VOLUME: D("46.0"),
            HL1_CAT_BUNDLED_DUMP: D("58.0"),
            HL1_CAT_ORACLE_MANIPULATION: D("195.0"),
        }
        cost_map = {
            HL1_CAT_SPOOFING: D("4.5"),
            HL1_CAT_WASH_VOLUME: D("13.0"),
            HL1_CAT_BUNDLED_DUMP: D("13.0"),
            HL1_CAT_ORACLE_MANIPULATION: D("55.0"),
        }
        cat = hl1.violation_category or HL1_CAT_WASH_VOLUME
        return _build_candidate(
            candidate_id=f"cleanup_{hl1.legal_twin_id}",
            title=f"Legal Cleanup Twin: {hl1.legal_twin_title}",
            operator=OP_CLEANUP_BACKSTOP_TWIN,
            seed_mechanism_id=seed.mechanism_id,
            target_desk_id=hl1.legal_twin_desk_id or "DESK_10_FLOW_DETECTIVE",
            partner_desk_id=None,
            target_domain=DOMAIN_SOLANA_EVM_ONCHAIN if is_atomic else DOMAIN_CRYPTO_PERP,
            counterparty=hl1.legal_twin_counterparty or "bad_actors_and_distressed_pools",
            mechanism_thesis=hl1.legal_twin_mechanism or "Clean detection and counter-trade twin.",
            hard_line_1=hl1,
            gross_edge_bps_rt=gross_map[cat],
            funding_bps_rt=D("4.0") if not is_atomic else ZERO,
            baseline_taker_cost_bps_rt=cost_map[cat],
            trades_per_year=180 if is_atomic else 90,
            annual_turnover_x=D("60.0"),
            hold_hours=ZERO if is_atomic else D("24.0"),
            latency_half_life_ms=1_500 if is_atomic else 1_800_000,
            expected_exec_latency_ms=120 if is_atomic else 2_000,
            base_depth_utilization=D("0.02") if is_atomic else D("0.04"),
            expected_max_dd_pct=D("2.5") if is_atomic else D("10.5"),
            uses_hip3_growth_mode=False,
            is_atomic_single_tx=is_atomic,
            is_maker_alo=(cat == HL1_CAT_SPOOFING),
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            reuses_peeked_holdout=False,
            crisis_beta_sensitivity=D("0.05") if is_atomic else D("0.25"),
            crowding_moat_score=D("0.84") if is_atomic else D("0.74"),
            parameter_dof=1,
            run_red_team=run_red_team,
        )

    # Clean seeds with clear cleanup / backstop / protocol-bounty roles
    tags_set = set(seed.tags)
    if "o1_liquidator" in tags_set:
        return _build_candidate(
            candidate_id="cleanup_o1_multichain_flash_liquidator",
            title="Cleanup Backstop: O1 Atomic Flash-Loan Liquidator (Kamino/Morpho/HyperLend/Felix)",
            operator=OP_CLEANUP_BACKSTOP_TWIN,
            seed_mechanism_id=seed.mechanism_id,
            target_desk_id="DESK_05_LIQ_ORACLE",
            partner_desk_id=None,
            target_domain=DOMAIN_SOLANA_EVM_ONCHAIN,
            counterparty="underwater_defi_borrowers_paying_protocol_liquidation_bonus",
            mechanism_thesis=(
                "Protocols explicitly pay 2-10% liquidation bonuses to keep lending pools solvent. "
                "Zero-capital flash loans repay bad debt, seize collateral + bonus, and swap atomically "
                "in one transaction — zero overnight inventory, zero funding exposure, anti-crisis payoff."
            ),
            hard_line_1=hl1,
            gross_edge_bps_rt=seed.gross_edge_bps_per_trade,
            funding_bps_rt=ZERO,
            baseline_taker_cost_bps_rt=seed.baseline_taker_cost_bps_rt,
            trades_per_year=seed.trades_per_year,
            annual_turnover_x=seed.annual_turnover_x,
            hold_hours=ZERO,
            latency_half_life_ms=1_200,
            expected_exec_latency_ms=95,
            base_depth_utilization=D("0.02"),
            expected_max_dd_pct=D("2.5"),
            uses_hip3_growth_mode=False,
            is_atomic_single_tx=True,
            is_maker_alo=False,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            reuses_peeked_holdout=False,
            crisis_beta_sensitivity=D("0.05"),
            crowding_moat_score=D("0.86"),
            parameter_dof=1,
            per_trade_vol_bps=D("120.0"),
            run_red_team=run_red_team,
        )
    if "depeg" in tags_set or "psm" in tags_set:
        return _build_candidate(
            candidate_id="cleanup_i2_depeg_redemption_psm_backstop",
            title="Cleanup Backstop: I2/H15 Stablecoin & LST Depeg-With-Redemption Arb (Curve/Sky PSM)",
            operator=OP_CLEANUP_BACKSTOP_TWIN,
            seed_mechanism_id=seed.mechanism_id,
            target_desk_id="DESK_10_FLOW_DETECTIVE",
            partner_desk_id=None,
            target_domain=DOMAIN_SOLANA_EVM_ONCHAIN,
            counterparty="panicked_depeg_sellers_lacking_direct_redemption_rails",
            mechanism_thesis=(
                "Absorbs forced stablecoin/LST depegs strictly below $0.97 ONLY when an audited on-chain "
                "or PSM 1:1 redemption path clears within <= 14 days, capturing distressed recovery spread "
                "without unbacked credit exposure."
            ),
            hard_line_1=hl1,
            gross_edge_bps_rt=seed.gross_edge_bps_per_trade,
            funding_bps_rt=seed.funding_carry_bps_per_trade,
            baseline_taker_cost_bps_rt=seed.baseline_taker_cost_bps_rt,
            trades_per_year=seed.trades_per_year,
            annual_turnover_x=seed.annual_turnover_x,
            hold_hours=seed.hold_hours,
            latency_half_life_ms=120_000,
            expected_exec_latency_ms=3_000,
            base_depth_utilization=D("0.03"),
            expected_max_dd_pct=D("6.0"),
            uses_hip3_growth_mode=False,
            is_atomic_single_tx=False,
            is_maker_alo=False,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            reuses_peeked_holdout=False,
            crisis_beta_sensitivity=D("0.20"),
            crowding_moat_score=D("0.82"),
            parameter_dof=1,
            per_trade_vol_bps=D("95.0"),
            run_red_team=run_red_team,
        )
    if "h14_backrun" in tags_set or "lvr" in tags_set:
        return _build_candidate(
            candidate_id="cleanup_h14_atomic_lvr_backrun_searcher",
            title="Cleanup Backstop: H14 Atomic Post-Swap LVR Backrun Arbitrageur (Jito / HyperEVM)",
            operator=OP_CLEANUP_BACKSTOP_TWIN,
            seed_mechanism_id=seed.mechanism_id,
            target_desk_id="DESK_10_FLOW_DETECTIVE",
            partner_desk_id=None,
            target_domain=DOMAIN_SOLANA_EVM_ONCHAIN,
            counterparty="large_uninformed_amm_swappers_dislocating_pools",
            mechanism_thesis=(
                "Clean post-swap MEV backrunning: restores AMM pool prices to fair CEX/HyperCore value "
                "strictly *after* a whale swap lands (never sandwiching), using atomic Jito/flash-loan "
                "bundles that revert if net profit after tips and gas is non-positive."
            ),
            hard_line_1=hl1,
            gross_edge_bps_rt=seed.gross_edge_bps_per_trade,
            funding_bps_rt=ZERO,
            baseline_taker_cost_bps_rt=seed.baseline_taker_cost_bps_rt,
            trades_per_year=seed.trades_per_year,
            annual_turnover_x=seed.annual_turnover_x,
            hold_hours=ZERO,
            latency_half_life_ms=800,
            expected_exec_latency_ms=85,
            base_depth_utilization=D("0.02"),
            expected_max_dd_pct=D("1.8"),
            uses_hip3_growth_mode=False,
            is_atomic_single_tx=True,
            is_maker_alo=False,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            reuses_peeked_holdout=False,
            crisis_beta_sensitivity=D("0.05"),
            crowding_moat_score=D("0.80"),
            parameter_dof=1,
            per_trade_vol_bps=D("40.0"),
            run_red_team=run_red_team,
        )
    if "vol_premium" in tags_set or seed.failure_mode == "UNHEDGED_TAIL_DD":
        return _build_candidate(
            candidate_id="cleanup_catbond_wing_hedged_vrp",
            title="Cleanup Backstop: Cat-Bond Wing-Hedged Deribit VRP Collector (HL_EDGE 118 Rescue)",
            operator=OP_CLEANUP_BACKSTOP_TWIN,
            seed_mechanism_id=seed.mechanism_id,
            target_desk_id="DESK_03_FADE_SHOCKS",
            partner_desk_id=None,
            target_domain=DOMAIN_MULTI_VENUE,
            counterparty="structural_tail_insurance_buyers_on_deribit",
            mechanism_thesis=(
                "Rescues HL_EDGE 118 (Sharpe 1.13, t 3.81, failed unhedged DD 22.3%) by moving to real "
                "Deribit linear USDC options, halving vol target, funding convex far-OTM crash put wings "
                "out of VRP premium, and gating entries on calm BTC > MA200 regime."
            ),
            hard_line_1=hl1,
            gross_edge_bps_rt=D("31.0"),  # Net of wing-hedge insurance cost (~11 bp of 42 bp gross VRP)
            funding_bps_rt=ZERO,
            baseline_taker_cost_bps_rt=D("7.5"),
            trades_per_year=52,
            annual_turnover_x=D("18.0"),
            hold_hours=D("168.0"),
            latency_half_life_ms=3_600_000,
            expected_exec_latency_ms=5_000,
            base_depth_utilization=D("0.03"),
            expected_max_dd_pct=D("9.5"),
            uses_hip3_growth_mode=False,
            is_atomic_single_tx=False,
            is_maker_alo=True,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            reuses_peeked_holdout=False,
            crisis_beta_sensitivity=D("0.22"),
            crowding_moat_score=D("0.78"),
            parameter_dof=2,
            per_trade_vol_bps=D("55.0"),
            run_red_team=run_red_team,
        )
    if "cascade_fade" in tags_set or "c244" in tags_set:
        return _build_candidate(
            candidate_id="cleanup_hlp_bounded_inventory_absorber",
            title="Cleanup Backstop: HLP-Style Bounded Passive Liquidation-Cluster Inventory Absorber",
            operator=OP_CLEANUP_BACKSTOP_TWIN,
            seed_mechanism_id=seed.mechanism_id,
            target_desk_id="DESK_05_LIQ_ORACLE",
            partner_desk_id=None,
            target_domain=DOMAIN_CRYPTO_PERP,
            counterparty="forced_perp_liquidation_engines_dumping_collateral",
            mechanism_thesis=(
                "Rather than blindly fading wicks (C244 fail), steps passive Cancel-Priority ALO quotes "
                "strictly *behind* exhausted liquidation clusters once open-interest flush completes, "
                "absorbing forced HLP-style inventory with dynamic skew caps and hard stop."
            ),
            hard_line_1=hl1,
            gross_edge_bps_rt=D("26.0"),
            funding_bps_rt=D("3.0"),
            baseline_taker_cost_bps_rt=D("13.0"),
            trades_per_year=110,
            annual_turnover_x=D("55.0"),
            hold_hours=D("4.0"),
            latency_half_life_ms=45_000,
            expected_exec_latency_ms=150,
            base_depth_utilization=D("0.04"),
            expected_max_dd_pct=D("11.0"),
            uses_hip3_growth_mode=False,
            is_atomic_single_tx=False,
            is_maker_alo=True,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            reuses_peeked_holdout=False,
            crisis_beta_sensitivity=D("0.30"),
            crowding_moat_score=D("0.74"),
            parameter_dof=2,
            per_trade_vol_bps=D("60.0"),
            run_red_team=run_red_team,
        )
    return None


def _op_maker_fee_tier_reroute(seed: StrategyMechanismRecord, hl1: HardLine1Decision, run_red_team: bool) -> Optional[MetaEdgeCandidate]:
    """Operator 3: MAKER_FEE_TIER_REROUTE (Cancel-Priority ALO + HIP-3 Growth Mode + Spot 2x)."""
    if hl1.blocked or seed.is_atomic_single_tx:
        return None
    qualifies = (
        seed.failure_mode == "TAKER_COST_KILLED"
        or seed.failure_mode == "EXECUTION_LAG_SHORTFALL"
        or seed.status == "COST_REJECTED"
        or seed.uses_hip3_growth_mode
        or (seed.gross_edge_bps_per_trade > ZERO and (seed.gross_edge_bps_per_trade + seed.funding_carry_bps_per_trade) <= seed.baseline_taker_cost_bps_rt)
    )
    if not qualifies:
        return None

    gross = seed.gross_edge_bps_per_trade
    if gross <= ZERO:
        return None

    hip3 = seed.uses_hip3_growth_mode or seed.domain == DOMAIN_HL_XYZ_BUILDER
    # Fast shock signals carry higher passive adverse selection than slow session/carry signals
    raw_adv = D("1.20") if seed.latency_sensitivity_ms < 60_000 else D("0.60")
    fill_prob = D("0.78") if seed.latency_sensitivity_ms < 60_000 else D("0.88")

    pricing = price_maker_fee_tier_reroute(
        gross_edge_bps_rt=gross,
        funding_bps_rt=seed.funding_carry_bps_per_trade,
        baseline_taker_cost_bps_rt=seed.baseline_taker_cost_bps_rt,
        maker_fill_prob=fill_prob,
        raw_adverse_selection_per_side_bp=raw_adv,
        hip3_eligible=hip3,
    )

    cid = f"maker_reroute_{_slug(seed.mechanism_id)}"
    title = f"Maker Fee-Tier Reroute ({pricing.recommended_route}): {_short_label(seed.title, 48)}"
    thesis = (
        f"Exact Decimal re-pricing of {seed.mechanism_id!r} (gross {gross} bp + funding "
        f"{seed.funding_carry_bps_per_trade} bp vs {seed.baseline_taker_cost_bps_rt} bp taker RT -> "
        f"taker net {pricing.taker_net_bps_rt} bp). Re-routed via {pricing.recommended_route} "
        f"(effective RT cost {pricing.recommended_cost_bps_rt} bp -> net {pricing.recommended_net_bps_rt} bp; "
        f"2x cost stress net {pricing.recommended_2x_stress_net_bps_rt} bp; "
        f"Spot 2x tier credit saves ${pricing.spot_volume_saved_by_2x_credit_usd} nominal volume)."
    )

    return _build_candidate(
        candidate_id=cid,
        title=title,
        operator=OP_MAKER_FEE_TIER_REROUTE,
        seed_mechanism_id=seed.mechanism_id,
        target_desk_id=seed.desk_id,
        partner_desk_id=None,
        target_domain=DOMAIN_HL_XYZ_BUILDER if hip3 else seed.domain,
        counterparty=seed.counterparty,
        mechanism_thesis=thesis,
        hard_line_1=hl1,
        gross_edge_bps_rt=gross,
        funding_bps_rt=seed.funding_carry_bps_per_trade,
        baseline_taker_cost_bps_rt=seed.baseline_taker_cost_bps_rt,
        trades_per_year=max(24, seed.trades_per_year),
        annual_turnover_x=seed.annual_turnover_x,
        hold_hours=seed.hold_hours,
        latency_half_life_ms=seed.latency_sensitivity_ms,
        expected_exec_latency_ms=min(2_500, max(50, seed.latency_sensitivity_ms // 25)),
        base_depth_utilization=D("0.03"),
        expected_max_dd_pct=seed.max_drawdown_pct or D("11.0"),
        uses_hip3_growth_mode=hip3,
        is_atomic_single_tx=False,
        is_maker_alo=True,
        has_unopened_data_path=seed.has_unopened_data_path,
        causal_prefix_verified=seed.causal_prefix_verified,
        reuses_peeked_holdout=False,
        crisis_beta_sensitivity=D("0.30"),
        crowding_moat_score=D("0.70") if pricing.flipped_from_taker_loss else D("0.62"),
        parameter_dof=seed.parameter_dof,
        per_trade_vol_bps=D("42.0"),
        maker_fill_prob=fill_prob,
        raw_adverse_per_side_bp=raw_adv,
        run_red_team=run_red_team,
    )


def _op_cross_domain_twin(seed: StrategyMechanismRecord, hl1: HardLine1Decision, run_red_team: bool) -> Optional[MetaEdgeCandidate]:
    """Operator 4: CROSS_DOMAIN_TWIN (TradFi <-> HL xyz <-> Crypto Perp <-> On-Chain <-> Prediction)."""
    if hl1.blocked:
        return None
    tags_set = set(seed.tags)

    if "v7_box_spread" in tags_set:
        return _build_candidate(
            candidate_id="twin_r2_deribit_usdc_box_vs_hl_carry",
            title="Cross-Domain Twin: Deribit Linear USDC Box Spread vs HL Perp Funding Carry (R2)",
            operator=OP_CROSS_DOMAIN_TWIN,
            seed_mechanism_id=seed.mechanism_id,
            target_desk_id="DESK_06_RATE",
            partner_desk_id=None,
            target_domain=DOMAIN_CRYPTO_PERP,
            counterparty="fragmented_crypto_options_and_perp_funding_borrowers",
            mechanism_thesis=(
                "Translates TradFi European SPX Box Spread (V7) into crypto-native European linear USDC "
                "Deribit options boxes: borrows implied USD rate via box when HL delta-neutral funding "
                "exceeds box rate + costs + 2%/yr floor, and lends into box spikes during stress."
            ),
            hard_line_1=hl1,
            gross_edge_bps_rt=D("78.0"),
            funding_bps_rt=D("28.0"),
            baseline_taker_cost_bps_rt=D("14.0"),
            trades_per_year=18,
            annual_turnover_x=D("10.0"),
            hold_hours=D("336.0"),
            latency_half_life_ms=86_400_000,
            expected_exec_latency_ms=5_000,
            base_depth_utilization=D("0.03"),
            expected_max_dd_pct=D("5.5"),
            uses_hip3_growth_mode=False,
            is_atomic_single_tx=False,
            is_maker_alo=True,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            reuses_peeked_holdout=False,
            crisis_beta_sensitivity=D("0.18"),
            crowding_moat_score=D("0.84"),
            parameter_dof=1,
            per_trade_vol_bps=D("50.0"),
            run_red_team=run_red_team,
        )
    if "v9_thermal" in tags_set:
        return _build_candidate(
            candidate_id="twin_g2_onchain_thermal_camera_perps",
            title="Cross-Domain Twin: G2 On-Chain Thermal Camera (Unlocks/Miners/Mints/Revenue vs Perps)",
            operator=OP_CROSS_DOMAIN_TWIN,
            seed_mechanism_id=seed.mechanism_id,
            target_desk_id="DESK_07_GROUND_TRUTH",
            partner_desk_id=None,
            target_domain=DOMAIN_SOLANA_EVM_ONCHAIN,
            counterparty="narrative_driven_perp_traders_ignoring_onchain_ground_truth",
            mechanism_thesis=(
                "Translates V9 thermal satellite roof scanning into crypto's real-time public ledger: "
                "tracks team/VC exchange inflows ahead of unlocks, protocol fee collapse beneath pumping "
                "prices, and stablecoin treasury mints — point-in-time stamped with zero 8-day cloud lag."
            ),
            hard_line_1=hl1,
            gross_edge_bps_rt=D("84.0"),
            funding_bps_rt=D("6.0"),
            baseline_taker_cost_bps_rt=D("13.0"),
            trades_per_year=72,
            annual_turnover_x=D("32.0"),
            hold_hours=D("72.0"),
            latency_half_life_ms=7_200_000,
            expected_exec_latency_ms=1_500,
            base_depth_utilization=D("0.03"),
            expected_max_dd_pct=D("9.0"),
            uses_hip3_growth_mode=False,
            is_atomic_single_tx=False,
            is_maker_alo=True,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            reuses_peeked_holdout=False,
            crisis_beta_sensitivity=D("0.20"),
            crowding_moat_score=D("0.82"),
            parameter_dof=2,
            per_trade_vol_bps=D("75.0"),
            run_red_team=run_red_team,
        )
    if "i2_weather" in tags_set:
        return _build_candidate(
            candidate_id="twin_c05_weather_ensemble_to_xyz_energy",
            title="Cross-Domain Twin: Weather Ensemble Extremes -> HL xyz Oil/NatGas Perps (C05)",
            operator=OP_CROSS_DOMAIN_TWIN,
            seed_mechanism_id=seed.mechanism_id,
            target_desk_id="DESK_09_WEATHER",
            partner_desk_id=None,
            target_domain=DOMAIN_HL_XYZ_BUILDER,
            counterparty="slow_commodity_perp_participants_lagging_ecmwf_gfs_shifts",
            mechanism_thesis=(
                "Translates NOAA GFS/NBM & ECMWF extreme heating/cooling degree-day ensemble consensus "
                "(>= 70% member agreement, |anomaly| >= 5C) from prediction markets into 24/7 HL xyz "
                "energy builder perps during off-hours before TradFi commodity opens."
            ),
            hard_line_1=hl1,
            gross_edge_bps_rt=D("44.0"),
            funding_bps_rt=D("-1.0"),
            baseline_taker_cost_bps_rt=D("10.0"),
            trades_per_year=45,
            annual_turnover_x=D("22.0"),
            hold_hours=D("36.0"),
            latency_half_life_ms=3_600_000,
            expected_exec_latency_ms=2_000,
            base_depth_utilization=D("0.03"),
            expected_max_dd_pct=D("8.0"),
            uses_hip3_growth_mode=True,
            is_atomic_single_tx=False,
            is_maker_alo=True,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            reuses_peeked_holdout=False,
            crisis_beta_sensitivity=D("0.10"),
            crowding_moat_score=D("0.85"),
            parameter_dof=1,
            per_trade_vol_bps=D("55.0"),
            run_red_team=run_red_team,
        )
    if "v10_overnight" in tags_set:
        return _build_candidate(
            candidate_id="twin_s3_crypto_session_etf_flow_drift",
            title="Cross-Domain Twin: S3 Crypto Session & US ETF-Close Drift (Cancel-Priority ALO)",
            operator=OP_CROSS_DOMAIN_TWIN,
            seed_mechanism_id=seed.mechanism_id,
            target_desk_id="DESK_08_SESSION",
            partner_desk_id=None,
            target_domain=DOMAIN_CRYPTO_PERP,
            counterparty="regional_asia_europe_us_etf_close_clientele_imbalances",
            mechanism_thesis=(
                "Translates TradFi overnight-vs-intraday clientele tug-of-war (V10) to 24/7 crypto "
                "regional sessions (Asia / Europe / US ETF cash open-close / weekends) on BTC, ETH, "
                "and top-50 perps using strictly Cancel-Priority ALO entries."
            ),
            hard_line_1=hl1,
            gross_edge_bps_rt=D("17.5"),
            funding_bps_rt=D("-0.5"),
            baseline_taker_cost_bps_rt=D("13.0"),
            trades_per_year=220,
            annual_turnover_x=D("110.0"),
            hold_hours=D("8.0"),
            latency_half_life_ms=900_000,
            expected_exec_latency_ms=400,
            base_depth_utilization=D("0.03"),
            expected_max_dd_pct=D("10.5"),
            uses_hip3_growth_mode=False,
            is_atomic_single_tx=False,
            is_maker_alo=True,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            reuses_peeked_holdout=False,
            crisis_beta_sensitivity=D("0.30"),
            crowding_moat_score=D("0.68"),
            parameter_dof=2,
            per_trade_vol_bps=D("45.0"),
            run_red_team=run_red_team,
        )
    if seed.domain == DOMAIN_TRADFI_EQUITY_RATES:
        # Generic TradFi -> HL xyz / Crypto Perp twin for arbitrary user seeds
        return _build_candidate(
            candidate_id=f"twin_hl_xyz_{_slug(seed.mechanism_id)}",
            title=f"Cross-Domain HL xyz / Crypto Twin: {_short_label(seed.title, 54)}",
            operator=OP_CROSS_DOMAIN_TWIN,
            seed_mechanism_id=seed.mechanism_id,
            target_desk_id=seed.desk_id,
            partner_desk_id=None,
            target_domain=DOMAIN_HL_XYZ_BUILDER,
            counterparty=seed.counterparty,
            mechanism_thesis=(
                f"Translates TradFi edge {seed.mechanism_id!r} to 24/7 Hyperliquid xyz builder perps "
                "with continuous pricing, transparent public orderbook/funding telemetry, and HIP-3 ALO execution."
            ),
            hard_line_1=hl1,
            gross_edge_bps_rt=max(D("18.0"), abs(seed.gross_edge_bps_per_trade)),
            funding_bps_rt=seed.funding_carry_bps_per_trade,
            baseline_taker_cost_bps_rt=D("10.0"),
            trades_per_year=max(24, seed.trades_per_year),
            annual_turnover_x=seed.annual_turnover_x,
            hold_hours=seed.hold_hours,
            latency_half_life_ms=seed.latency_sensitivity_ms,
            expected_exec_latency_ms=1_000,
            base_depth_utilization=D("0.03"),
            expected_max_dd_pct=seed.max_drawdown_pct or D("10.0"),
            uses_hip3_growth_mode=True,
            is_atomic_single_tx=False,
            is_maker_alo=True,
            has_unopened_data_path=seed.has_unopened_data_path,
            causal_prefix_verified=seed.causal_prefix_verified,
            reuses_peeked_holdout=False,
            crisis_beta_sensitivity=D("0.25"),
            crowding_moat_score=D("0.74"),
            parameter_dof=seed.parameter_dof,
            run_red_team=run_red_team,
        )
    return None


def _select_most_orthogonal_partner(desk_id: str) -> str:
    """Deterministically pick the APEX desk with minimum factor correlation to desk_id."""
    v0 = _DESK_FACTOR_PROFILES[desk_id]
    best_partner = "DESK_09_WEATHER"
    best_corr = D("2.0")
    for other in sorted(_DESK_FACTOR_PROFILES.keys()):
        if other == desk_id:
            continue
        c = _cosine_correlation(v0, _DESK_FACTOR_PROFILES[other])
        if c < best_corr:
            best_corr = c
            best_partner = other
    return best_partner


def _op_orthogonal_coupling(seed: StrategyMechanismRecord, hl1: HardLine1Decision, run_red_team: bool) -> Optional[MetaEdgeCandidate]:
    """Operator 5: ORTHOGONAL_MULTI_DESK_COUPLING (correlation penalty + ENB + DSR/PBO pre-screen)."""
    if hl1.blocked or seed.gross_edge_bps_per_trade <= ZERO:
        return None
    tags_set = set(seed.tags)

    if "carry_sameday" in tags_set:
        return _build_candidate(
            candidate_id="couple_carry_sameday_x_o1_liq_and_c09_rate",
            title="Orthogonal Coupling: Same-Day Carry x O1 Flash Liquidator + C09/C10 Box-Stress Gate",
            operator=OP_ORTHOGONAL_MULTI_DESK_COUPLING,
            seed_mechanism_id=seed.mechanism_id,
            target_desk_id="DESK_02_CARRY",
            partner_desk_id="DESK_05_LIQ_ORACLE",
            target_domain=DOMAIN_MULTI_VENUE,
            counterparty="crowded_carry_payers_in_calm_plus_liquidated_borrowers_in_crash",
            mechanism_thesis=(
                "Couples same-day predictedFundings carry (DESK_02_CARRY) with anti-crisis O1 flash-loan "
                "liquidations (DESK_05_LIQ_ORACLE, negative factor correlation) plus C09/C10 box-spread "
                "auto-deleverage on >= 100 bp rate stress — neutralizing 2022 funding-flip drawdowns."
            ),
            hard_line_1=hl1,
            gross_edge_bps_rt=D("38.0"),
            funding_bps_rt=D("18.0"),
            baseline_taker_cost_bps_rt=D("13.0"),
            trades_per_year=180,
            annual_turnover_x=D("48.0"),
            hold_hours=D("48.0"),
            latency_half_life_ms=1_800_000,
            expected_exec_latency_ms=500,
            base_depth_utilization=D("0.03"),
            expected_max_dd_pct=D("7.5"),
            uses_hip3_growth_mode=False,
            is_atomic_single_tx=False,
            is_maker_alo=True,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            reuses_peeked_holdout=False,
            crisis_beta_sensitivity=D("0.15"),
            crowding_moat_score=D("0.84"),
            parameter_dof=2,
            per_trade_vol_bps=D("55.0"),
            partner_sharpe=D("2.40"),
            run_red_team=run_red_team,
        )
    if "i2_weather" in tags_set:
        return _build_candidate(
            candidate_id="couple_weather_ensemble_x_carry_max_enb",
            title="Orthogonal Coupling: Weather Ensemble Desk x Core Carry Stack (Zero-Beta Max ENB)",
            operator=OP_ORTHOGONAL_MULTI_DESK_COUPLING,
            seed_mechanism_id=seed.mechanism_id,
            target_desk_id="DESK_09_WEATHER",
            partner_desk_id="DESK_02_CARRY",
            target_domain=DOMAIN_PREDICTION_MARKET,
            counterparty="retail_weather_bettors_plus_crypto_funding_payers",
            mechanism_thesis=(
                "Pairs daily independent NOAA/ECMWF temperature bucket pricing (DESK_09_WEATHER, "
                "zero structural crypto-beta exposure) with APEX Core Carry (DESK_02_CARRY), lifting "
                "portfolio Effective Number of Bets (ENB) near 2.0 and cutting crisis correlation."
            ),
            hard_line_1=hl1,
            gross_edge_bps_rt=D("165.0"),
            funding_bps_rt=ZERO,
            baseline_taker_cost_bps_rt=D("35.0"),
            trades_per_year=280,
            annual_turnover_x=D("60.0"),
            hold_hours=D("24.0"),
            latency_half_life_ms=1_800_000,
            expected_exec_latency_ms=2_000,
            base_depth_utilization=D("0.03"),
            expected_max_dd_pct=D("6.8"),
            uses_hip3_growth_mode=False,
            is_atomic_single_tx=False,
            is_maker_alo=False,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            reuses_peeked_holdout=False,
            crisis_beta_sensitivity=D("0.04"),
            crowding_moat_score=D("0.88"),
            parameter_dof=1,
            per_trade_vol_bps=D("140.0"),
            partner_sharpe=D("1.34"),
            run_red_team=run_red_team,
        )
    if "weekend_fade" in tags_set:
        return _build_candidate(
            candidate_id="couple_weekend_fade_x_c04_twap_c11_o2_veto",
            title="Orthogonal Coupling: Weekend Fade (25%->100% Ramp) x C04 TWAP & C11 O2 Cascade Vetoes",
            operator=OP_ORTHOGONAL_MULTI_DESK_COUPLING,
            seed_mechanism_id=seed.mechanism_id,
            target_desk_id="DESK_03_FADE_SHOCKS",
            partner_desk_id="DESK_05_LIQ_ORACLE",
            target_domain=DOMAIN_HL_XYZ_BUILDER,
            counterparty="illiquid_weekend_hedgers_filtered_from_cascade_and_twap_traps",
            mechanism_thesis=(
                "Applies zero-extra-turnover causal vetoes C04 (never fade against a working HL TWAP) "
                "and C11 (never fade into dense O2 liquidation clusters) to Weekend Fade forward ramp "
                "(25%->50%->100%), preserving alpha while eliminating cascade continuation tails."
            ),
            hard_line_1=hl1,
            gross_edge_bps_rt=D("58.0"),
            funding_bps_rt=D("1.5"),
            baseline_taker_cost_bps_rt=D("10.0"),
            trades_per_year=46,
            annual_turnover_x=D("46.0"),
            hold_hours=D("42.0"),
            latency_half_life_ms=300_000,
            expected_exec_latency_ms=500,
            base_depth_utilization=D("0.03"),
            expected_max_dd_pct=D("7.2"),
            uses_hip3_growth_mode=True,
            is_atomic_single_tx=False,
            is_maker_alo=True,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            reuses_peeked_holdout=False,
            crisis_beta_sensitivity=D("0.20"),
            crowding_moat_score=D("0.76"),
            parameter_dof=2,
            per_trade_vol_bps=D("60.0"),
            partner_sharpe=D("1.80"),
            run_red_team=run_red_team,
        )
    if "vol_premium" in tags_set:
        return _build_candidate(
            candidate_id="couple_catbond_vrp_x_carry_combo2",
            title="Orthogonal Coupling: Cat-Bond Wing-Hedged VRP x Core Carry (Combo-2 Tail Convexity)",
            operator=OP_ORTHOGONAL_MULTI_DESK_COUPLING,
            seed_mechanism_id=seed.mechanism_id,
            target_desk_id="DESK_03_FADE_SHOCKS",
            partner_desk_id="DESK_02_CARRY",
            target_domain=DOMAIN_MULTI_VENUE,
            counterparty="calm_vol_hedgers_funding_convex_crash_wings",
            mechanism_thesis=(
                "Pairs Deribit wing-hedged VRP (1x2 convex put backspread in calm contango, long crash "
                "puts in backwardation) with Core Carry so crash convexity offsets 2022 funding-flip losses."
            ),
            hard_line_1=hl1,
            gross_edge_bps_rt=D("33.0"),
            funding_bps_rt=D("4.0"),
            baseline_taker_cost_bps_rt=D("7.5"),
            trades_per_year=52,
            annual_turnover_x=D("18.0"),
            hold_hours=D("168.0"),
            latency_half_life_ms=3_600_000,
            expected_exec_latency_ms=5_000,
            base_depth_utilization=D("0.03"),
            expected_max_dd_pct=D("8.5"),
            uses_hip3_growth_mode=False,
            is_atomic_single_tx=False,
            is_maker_alo=True,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            reuses_peeked_holdout=False,
            crisis_beta_sensitivity=D("0.18"),
            crowding_moat_score=D("0.80"),
            parameter_dof=2,
            per_trade_vol_bps=D("50.0"),
            partner_sharpe=D("1.34"),
            run_red_team=run_red_team,
        )
    if "depeg" in tags_set or "c06" in tags_set:
        return _build_candidate(
            candidate_id="couple_c06_depeg_redemption_x_extreme_funding",
            title="Orthogonal Coupling: C06 Distressed Depeg-With-Redemption x Extreme Perp Funding",
            operator=OP_ORTHOGONAL_MULTI_DESK_COUPLING,
            seed_mechanism_id=seed.mechanism_id,
            target_desk_id="DESK_10_FLOW_DETECTIVE",
            partner_desk_id="DESK_02_CARRY",
            target_domain=DOMAIN_MULTI_VENUE,
            counterparty="panicked_depeg_sellers_and_extreme_short_perp_hedgers",
            mechanism_thesis=(
                "Master Strategy Coupling C06: pairs verified < $0.97 stablecoin/LST redemption purchase "
                "with extreme dislocated perp funding leg (> 20%/yr), harvesting both peg convergence "
                "and panic funding simultaneously."
            ),
            hard_line_1=hl1,
            gross_edge_bps_rt=D("155.0"),
            funding_bps_rt=D("22.0"),
            baseline_taker_cost_bps_rt=D("18.0"),
            trades_per_year=24,
            annual_turnover_x=D("16.0"),
            hold_hours=D("72.0"),
            latency_half_life_ms=120_000,
            expected_exec_latency_ms=3_000,
            base_depth_utilization=D("0.03"),
            expected_max_dd_pct=D("6.2"),
            uses_hip3_growth_mode=False,
            is_atomic_single_tx=False,
            is_maker_alo=False,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            reuses_peeked_holdout=False,
            crisis_beta_sensitivity=D("0.16"),
            crowding_moat_score=D("0.83"),
            parameter_dof=1,
            per_trade_vol_bps=D("95.0"),
            partner_sharpe=D("1.34"),
            run_red_team=run_red_team,
        )

    if "o1_liquidator" in tags_set:
        return _build_candidate(
            candidate_id="couple_c14_o1_liquidator_x_meme_collapse",
            title="Orthogonal Coupling: C14 O1 Flash Liquidator x Meme Desk Collapse Trigger",
            operator=OP_ORTHOGONAL_MULTI_DESK_COUPLING,
            seed_mechanism_id=seed.mechanism_id,
            target_desk_id="DESK_05_LIQ_ORACLE",
            partner_desk_id="DESK_04_MEME",
            target_domain=DOMAIN_SOLANA_EVM_ONCHAIN,
            counterparty="collapsing_meme_borrowers_on_kamino_marginfi_drift",
            mechanism_thesis=(
                "Master Strategy Coupling C14: routes Meme Shield collapse exit triggers simultaneously "
                "into O1 Solana lending liquidation priority queues (Kamino/MarginFi/Drift) so one "
                "on-chain event exits meme risk and harvests protocol liquidation bonuses atomically."
            ),
            hard_line_1=hl1,
            gross_edge_bps_rt=D("210.0"),
            funding_bps_rt=ZERO,
            baseline_taker_cost_bps_rt=D("60.0"),
            trades_per_year=240,
            annual_turnover_x=D("100.0"),
            hold_hours=ZERO,
            latency_half_life_ms=1_200,
            expected_exec_latency_ms=95,
            base_depth_utilization=D("0.02"),
            expected_max_dd_pct=D("2.8"),
            uses_hip3_growth_mode=False,
            is_atomic_single_tx=True,
            is_maker_alo=False,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            reuses_peeked_holdout=False,
            crisis_beta_sensitivity=D("0.06"),
            crowding_moat_score=D("0.85"),
            parameter_dof=1,
            per_trade_vol_bps=D("120.0"),
            partner_sharpe=D("1.45"),
            run_red_team=run_red_team,
        )
    if "v9_thermal" in tags_set:
        return _build_candidate(
            candidate_id="couple_c15_g1_thermal_x_s1_overnight",
            title="Orthogonal Coupling: C15 G1 AI Thermal Satellite Gap x S1 HL xyz Overnight Entry",
            operator=OP_ORTHOGONAL_MULTI_DESK_COUPLING,
            seed_mechanism_id=seed.mechanism_id,
            target_desk_id="DESK_07_GROUND_TRUTH",
            partner_desk_id="DESK_08_SESSION",
            target_domain=DOMAIN_HL_XYZ_BUILDER,
            counterparty="earnings_consensus_and_intraday_equity_rebalancers",
            mechanism_thesis=(
                "Master Strategy Coupling C15: enters point-in-time Landsat/ECOSTRESS claimed-vs-observed "
                "AI data-center thermal gaps specifically during the S1 HL xyz overnight window (where "
                "Lou-Polk-Skouras drift concentrates) via HIP-3 Growth-Mode ALO."
            ),
            hard_line_1=hl1,
            gross_edge_bps_rt=D("96.0"),
            funding_bps_rt=D("-1.0"),
            baseline_taker_cost_bps_rt=D("10.0"),
            trades_per_year=40,
            annual_turnover_x=D("18.0"),
            hold_hours=D("72.0"),
            latency_half_life_ms=86_400_000,
            expected_exec_latency_ms=2_000,
            base_depth_utilization=D("0.03"),
            expected_max_dd_pct=D("8.5"),
            uses_hip3_growth_mode=True,
            is_atomic_single_tx=False,
            is_maker_alo=True,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            reuses_peeked_holdout=False,
            crisis_beta_sensitivity=D("0.18"),
            crowding_moat_score=D("0.82"),
            parameter_dof=2,
            per_trade_vol_bps=D("80.0"),
            partner_sharpe=D("1.25"),
            run_red_team=run_red_team,
        )
    if "v7_box_spread" in tags_set:
        return _build_candidate(
            candidate_id="couple_c09_c10_rate_box_x_o1_crisis_hedge",
            title="Orthogonal Coupling: C09/C10 European Box Financing x O1 Anti-Crisis Liquidator",
            operator=OP_ORTHOGONAL_MULTI_DESK_COUPLING,
            seed_mechanism_id=seed.mechanism_id,
            target_desk_id="DESK_06_RATE",
            partner_desk_id="DESK_05_LIQ_ORACLE",
            target_domain=DOMAIN_MULTI_VENUE,
            counterparty="broker_margin_borrowers_plus_stressed_defi_collateral",
            mechanism_thesis=(
                "Pairs European-only SPX/Deribit box financing (R1/R2) with O1 anti-crisis flash "
                "liquidations and C10 >= 100 bp box-stress de-leveraging — financing proven sleeves "
                "cheaply in calm regimes while flipping to liquidity provider during rate spikes."
            ),
            hard_line_1=hl1,
            gross_edge_bps_rt=D("72.0"),
            funding_bps_rt=D("28.0"),
            baseline_taker_cost_bps_rt=D("12.0"),
            trades_per_year=24,
            annual_turnover_x=D("12.0"),
            hold_hours=D("336.0"),
            latency_half_life_ms=86_400_000,
            expected_exec_latency_ms=5_000,
            base_depth_utilization=D("0.03"),
            expected_max_dd_pct=D("4.5"),
            uses_hip3_growth_mode=False,
            is_atomic_single_tx=False,
            is_maker_alo=True,
            has_unopened_data_path=True,
            causal_prefix_verified=True,
            reuses_peeked_holdout=False,
            crisis_beta_sensitivity=D("0.12"),
            crowding_moat_score=D("0.84"),
            parameter_dof=1,
            per_trade_vol_bps=D("55.0"),
            partner_sharpe=D("2.10"),
            run_red_team=run_red_team,
        )

    # Generic orthogonal coupling for any custom profitable seed
    partner = _select_most_orthogonal_partner(seed.desk_id)
    return _build_candidate(
        candidate_id=f"couple_{_slug(seed.mechanism_id)}_x_{DESK_BY_ID[partner].slug}",
        title=f"Orthogonal Coupling: {_short_label(seed.title, 44)} x {DESK_BY_ID[partner].name} Desk",
        operator=OP_ORTHOGONAL_MULTI_DESK_COUPLING,
        seed_mechanism_id=seed.mechanism_id,
        target_desk_id=seed.desk_id,
        partner_desk_id=partner,
        target_domain=seed.domain,
        counterparty=seed.counterparty,
        mechanism_thesis=(
            f"Pairs {seed.mechanism_id!r} ({DESK_BY_ID[seed.desk_id].name}) with lowest-correlation "
            f"partner desk {DESK_BY_ID[partner].name} to penalize correlation overlap, maximize ENB, "
            "and lift Deflated Sharpe Ratio against REGISTRY_TRIALS."
        ),
        hard_line_1=hl1,
        gross_edge_bps_rt=seed.gross_edge_bps_per_trade,
        funding_bps_rt=seed.funding_carry_bps_per_trade,
        baseline_taker_cost_bps_rt=seed.baseline_taker_cost_bps_rt,
        trades_per_year=max(24, seed.trades_per_year),
        annual_turnover_x=seed.annual_turnover_x,
        hold_hours=seed.hold_hours,
        latency_half_life_ms=seed.latency_sensitivity_ms,
        expected_exec_latency_ms=min(5_000, max(100, seed.latency_sensitivity_ms // 20)),
        base_depth_utilization=D("0.03"),
        expected_max_dd_pct=seed.max_drawdown_pct or D("10.0"),
        uses_hip3_growth_mode=seed.uses_hip3_growth_mode,
        is_atomic_single_tx=seed.is_atomic_single_tx,
        is_maker_alo=not seed.is_atomic_single_tx,
        has_unopened_data_path=seed.has_unopened_data_path,
        causal_prefix_verified=seed.causal_prefix_verified,
        reuses_peeked_holdout=False,
        crisis_beta_sensitivity=D("0.22"),
        crowding_moat_score=D("0.74"),
        parameter_dof=seed.parameter_dof,
        run_red_team=run_red_team,
    )


def _rank_key(c: MetaEdgeCandidate) -> Tuple[int, Decimal, Decimal, Decimal, str]:
    v_prio = _VERDICT_PRIORITY.get(c.premortem.verdict, 0) if c.premortem is not None else 0
    score = c.premortem.edge_survival_score if c.premortem is not None else ZERO
    return (-v_prio, -score, -c.net_edge_bps_rt, -c.coupled_sharpe, c.candidate_id)


def synthesize_meta_opportunities(
    seeds: Optional[Sequence[StrategyMechanismRecord]] = None,
    *,
    repo_root: Optional[Union[str, Path]] = None,
    operators: Optional[Sequence[str]] = None,
    run_red_team: bool = True,
) -> Tuple[MetaEdgeCandidate, ...]:
    """Deterministically synthesize, Hard-Line-1 filter/flip, red-team, and rank next-level
    APEX meta-opportunities via all 5 institutional operators.
    """
    active_ops = tuple(OPERATORS if operators is None else operators)
    unknown_ops = [op for op in active_ops if op not in OPERATORS]
    if unknown_ops:
        raise ValueError(f"Unknown operator(s): {unknown_ops!r}; valid: {OPERATORS!r}")

    if seeds is None:
        inv = scan_apex_strategy_universe(repo_root=repo_root, include_canonical_seeds=True)
        seed_list: Sequence[StrategyMechanismRecord] = inv.seed_mechanisms
    else:
        seed_list = tuple(seeds)

    op_dispatch = {
        OP_INVERSE_COUNTERPARTY_MIRROR: _op_inverse_mirror,
        OP_CLEANUP_BACKSTOP_TWIN: _op_cleanup_backstop,
        OP_MAKER_FEE_TIER_REROUTE: _op_maker_fee_tier_reroute,
        OP_CROSS_DOMAIN_TWIN: _op_cross_domain_twin,
        OP_ORTHOGONAL_MULTI_DESK_COUPLING: _op_orthogonal_coupling,
    }

    by_id: Dict[str, MetaEdgeCandidate] = {}
    for seed in sorted(seed_list, key=lambda s: s.mechanism_id):
        hl1 = enforce_hard_line_1(
            name=seed.title,
            mechanism_text=f"{seed.summary} {seed.counterparty} {seed.failure_mode}",
            tags=seed.tags,
        )
        # If a seed violates Hard Line 1, NEVER synthesize direct inverse/fee/domain/coupling
        # copies of the prohibited act — ONLY emit its legal cleanup/detection twin!
        ops_for_seed = (
            (OP_CLEANUP_BACKSTOP_TWIN,) if (hl1.blocked and OP_CLEANUP_BACKSTOP_TWIN in active_ops)
            else (() if hl1.blocked else active_ops)
        )
        for op_name in ops_for_seed:
            cand = op_dispatch[op_name](seed, hl1, run_red_team)
            if cand is not None and cand.candidate_id not in by_id:
                by_id[cand.candidate_id] = cand

    ranked = sorted(by_id.values(), key=_rank_key)
    return tuple(ranked)


# ---------------------------------------------------------------------------
# 7. Canonical Viewer-Safe Snapshot Builder (Control Center v21.12.0 Ready)
# ---------------------------------------------------------------------------
def build_alpha_genesis_snapshot(
    repo_root: Optional[Union[str, Path]] = None,
    *,
    top_k: int = 25,
) -> Dict[str, Any]:
    """Build deterministic, secret-free, viewer-safe Alpha-Genesis snapshot for Control Center v21.12.0."""
    if isinstance(top_k, bool) or top_k < 1:
        raise ValueError("top_k must be a positive int")

    inv = scan_apex_strategy_universe(repo_root=repo_root, include_canonical_seeds=True)
    candidates = synthesize_meta_opportunities(inv.seed_mechanisms, run_red_team=True)

    op_counts: Dict[str, int] = {op: 0 for op in OPERATORS}
    verdict_counts: Dict[str, int] = {v: 0 for v in VERDICTS}
    hl1_flips: List[Dict[str, Any]] = []

    for c in candidates:
        op_counts[c.operator] = op_counts.get(c.operator, 0) + 1
        if c.premortem is not None:
            verdict_counts[c.premortem.verdict] = verdict_counts.get(c.premortem.verdict, 0) + 1
        if c.hard_line_1.blocked and c.hard_line_1.legal_twin_flipped:
            hl1_flips.append(
                {
                    "seed_mechanism_id": c.seed_mechanism_id,
                    "violation_category": c.hard_line_1.violation_category,
                    "matched_phrase": c.hard_line_1.matched_phrase,
                    "legal_twin_candidate_id": c.candidate_id,
                    "legal_twin_title": c.title,
                    "edge_survival_score": None if c.premortem is None else str(c.premortem.edge_survival_score),
                    "verdict": None if c.premortem is None else c.premortem.verdict,
                }
            )

    top_slice = candidates[:top_k]
    payload: Dict[str, Any] = {
        "schema": SCHEMA,
        "target_control_center_version": CONTROL_CENTER_TARGET_VERSION,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "viewer_safe": True,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "registry_trials": FIRM_TRIALS,
        "hard_lines_enforced": [
            "HL1_NO_DECEPTION_WASH_SPOOF_BUNDLED_OR_ORACLE_PUSH",
            "HL2_OWNER_ONLY_KEYS_AND_MAINNET_ARMING",
            "HL3_OWNER_GO_REQUIRED_FOR_REAL_MONEY",
            "HL4_REGISTER_BEFORE_RUNNING_NO_FABRICATION",
            "HL5_NEVER_DEGRADE_RUNNING_LIVE_STACK",
        ],
        "universe_summary": inv.to_summary_dict(),
        "operator_summary": {
            "total_synthesized": len(candidates),
            "by_operator": op_counts,
            "hard_line_1_blocked_and_flipped_count": len(hl1_flips),
        },
        "verdict_summary": verdict_counts,
        "fee_tier_schedule": {k: dict(v) for k, v in FEE_TIER_SCHEDULE.items()},
        "killer_weights": {k: str(v) for k, v in PREMORTEM_KILLER_WEIGHTS.items()},
        "hard_line_1_flips": hl1_flips,
        "top_opportunities": [c.to_dict() for c in top_slice],
    }

    _assert_viewer_safe_payload(payload)
    snap_hash = _sha256_canonical(payload)
    payload["snapshot_sha256"] = snap_hash
    return payload


# ---------------------------------------------------------------------------
# 8. Deterministic Markdown Report Generator (for docs/pending/)
# ---------------------------------------------------------------------------
def render_discoveries_markdown(snapshot: Mapping[str, Any]) -> str:
    """Render a deterministic, audit-ready markdown report from a build_alpha_genesis_snapshot() payload."""
    u = snapshot["universe_summary"]
    op_sum = snapshot["operator_summary"]
    v_sum = snapshot["verdict_summary"]
    opps = snapshot["top_opportunities"]
    flips = snapshot["hard_line_1_flips"]

    lines: List[str] = [
        "# Wave 31-E — APEX Alpha-Genesis Meta-Engine Discoveries & 7-Killer Pre-Mortem Report",
        "",
        "> **Deterministic Engine Output** — Generated directly by running `python -X specialize=0 -m apex.alpha_genesis_meta_engine --root .` against this live repository checkout (zero LLM hallucinations, zero live order paths, zero mutations to `docs/HL_EDGE.md` or `apex/trials.py`).",
        f"> **Governance Posture:** `PAPER_SHADOW_ONLY = {snapshot['paper_shadow_only']}` | `LIVE_ORDER_CAPABLE = {snapshot['live_order_capable']}` | `REGISTRY_TRIALS = {snapshot['registry_trials']}` | `Control Center Target = v{snapshot['target_control_center_version']}`",
        f"> **Deterministic Fingerprints:** `inventory_sha256 = {u['inventory_sha256'][:16]}...` | `snapshot_sha256 = {snapshot['snapshot_sha256'][:16]}...`",
        "",
        "---",
        "",
        "## 1. Real Repository Universe Scan Summary",
        "",
        "| Scanned Estate Layer | Count | Notes |",
        "|---|---:|---|",
        f"| `apex/strategies/*.py` | {u['strategy_module_count']} | Offline research/alpha strategy modules (AST read-only scan) |",
        f"| `apex/fund/*.py` | {u['fund_module_count']} | Fund allocators, certifiers, shadow runners & tamper-evident ledger metadata |",
        f"| `docs/pending/*.md` | {u['pending_doc_count']} | Pre-registered trial drafts, math specs & audit documents |",
        f"| Closed / Settled Registry (`apex/idea_generator_guard.py`) | {u['closed_registry_count']} | Canonical closed verdicts guarded against redundant re-proposals |",
        f"| Curated Master Strategy Synthesis Seeds | {u['seed_mechanism_count']} | Documented failures, cost-rejects, TradFi twins & Hard Line 1 boundary seeds |",
        f"| **Total Scanned Inventory Records** | **{u['total_scanned_items']}** | `inventory_sha256`: `{u['inventory_sha256']}` |",
        "",
        "### Operator & Pre-Mortem Verdict Distribution",
        "",
        "| 5-Operator Breakdown | Synthesized | | 7-Killer Pre-Mortem Verdicts | Count |",
        "|---|---:|---|---|---:|",
        f"| `INVERSE_COUNTERPARTY_MIRROR` | {op_sum['by_operator'].get(OP_INVERSE_COUNTERPARTY_MIRROR, 0)} | | `PROMOTE_TO_REGISTERED_TRIAL` | {v_sum.get(VERDICT_PROMOTE_TO_REGISTERED_TRIAL, 0)} |",
        f"| `CLEANUP_BACKSTOP_TWIN` | {op_sum['by_operator'].get(OP_CLEANUP_BACKSTOP_TWIN, 0)} | | `FIX_EXECUTION_FIRST` | {v_sum.get(VERDICT_FIX_EXECUTION_FIRST, 0)} |",
        f"| `MAKER_FEE_TIER_REROUTE` | {op_sum['by_operator'].get(OP_MAKER_FEE_TIER_REROUTE, 0)} | | `COUPLE_BEFORE_RETRY` | {v_sum.get(VERDICT_COUPLE_BEFORE_RETRY, 0)} |",
        f"| `CROSS_DOMAIN_TWIN` | {op_sum['by_operator'].get(OP_CROSS_DOMAIN_TWIN, 0)} | | `PARK_NO_EDGE` | {v_sum.get(VERDICT_PARK_NO_EDGE, 0)} |",
        f"| `ORTHOGONAL_MULTI_DESK_COUPLING` | {op_sum['by_operator'].get(OP_ORTHOGONAL_MULTI_DESK_COUPLING, 0)} | | **Hard Line 1 Blocked -> Legal Twin Flips** | **{op_sum['hard_line_1_blocked_and_flipped_count']}** |",
        "",
        "---",
        "",
        "## 2. Ranked Newly Discovered Clean Meta-Edges & 7-Killer Survival Scores",
        "",
        "| Rank | Candidate ID | Operator | Desk | Net bps (RT) | Coupled SR | DSR@320 | Survival Score | Killers Passed | Verdict |",
        "|---:|---|---|---|---:|---:|---:|---:|---:|---|",
    ]

    for idx, opp in enumerate(opps, 1):
        pm = opp["premortem"]
        dsr = opp["dsr_pbo"]["dsr_probability"]
        lines.append(
            f"| {idx} | `{opp['candidate_id']}` | `{opp['operator']}` | {opp['target_desk_name']} | "
            f"{opp['net_edge_bps_rt']} | {opp['coupled_sharpe']} | {dsr} | **{pm['edge_survival_score']}** | "
            f"{pm['passed_killers_count']}/7 | `{pm['verdict']}` |"
        )

    lines.extend([
        "",
        "---",
        "",
        "## 3. Exact Decimal Maker / HIP-3 Growth-Mode / Spot-2x Breakeven Re-Pricing",
        "",
        "All fee rates follow `docs/GROUND_TRUTH.md` §1.1 (`fee_schedule_verified = False` until venue-verified per tier): HL Perp Taker `4.5 bp` + `2.0/6.0 bp` slip (`13.0/21.0 bp` RT), HL Cancel-Priority ALO Base `1.5 bp/side` (`0.60x` adverse-selection factor), HIP-3 Growth Mode 90% discount (`0.30 bp` maker / `0.90 bp` taker vs `3.0/9.0 bp` standard sunset), and Spot 2x fee-tier credit (`-0.20 bp/side` top-tier maker rebate).",
        "",
        "| Candidate | Gross+Fund (bp) | Taker Net (bp) | ALO Base Net (bp) | HIP-3 Growth Net (bp) | HIP-3 Sunset Net (bp) | Spot-2x Rebate Net (bp) | Recommended 2x Stress Net | Flipped? |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ])

    for opp in opps:
        if opp["operator"] != OP_MAKER_FEE_TIER_REROUTE and not opp["uses_hip3_growth_mode"]:
            continue
        fp = opp["fee_tier_pricing"]
        pre_cost = D(fp["gross_edge_bps_rt"]) + D(fp["funding_bps_rt"])
        lines.append(
            f"| `{opp['candidate_id']}` | {_q(pre_cost, Q2)} | {fp['taker_net_bps_rt']} | "
            f"{fp['alo_base_net_bps_rt']} | {fp['hip3_growth_alo_net_bps_rt']} | "
            f"{fp['hip3_standard_sunset_net_bps_rt']} | {fp['spot_2x_rebate_tier_net_bps_rt']} | "
            f"{fp['recommended_2x_stress_net_bps_rt']} | {'YES' if fp['flipped_from_taker_loss'] else 'NO'} |"
        )

    lines.extend([
        "",
        "---",
        "",
        "## 4. Hard Line 1 Mechanical Blocks & Automatic Legal-Twin Flips",
        "",
        "Zero spoofing, wash-volume, creator-bundled dump, or oracle-pushing strategies are ever emitted. Every Hard Line 1 seed is blocked and deterministically flipped to its legal detection, counter-trade, or protocol-cleanup twin:",
        "",
        "| Prohibited Seed | Hard Line 1 Category | Matched Pattern | Flipped Legal Twin | Survival Score | Verdict |",
        "|---|---|---|---|---:|---|",
    ])

    for fl in flips:
        lines.append(
            f"| `{fl['seed_mechanism_id']}` | `{fl['violation_category']}` | `{fl['matched_phrase']}` | "
            f"`{fl['legal_twin_candidate_id']}` ({fl['legal_twin_title']}) | **{fl['edge_survival_score']}** | `{fl['verdict']}` |"
        )

    lines.extend([
        "",
        "---",
        "",
        "## 5. Top-10 Detailed 7-Killer Pre-Mortem Stress Cards & Fix Playbooks",
        "",
    ])

    for idx, opp in enumerate(opps[:10], 1):
        pm = opp["premortem"]
        lines.extend([
            f"### {idx}. {opp['title']} (`{opp['candidate_id']}`)",
            f"- **Operator:** `{opp['operator']}` | **Desk:** {opp['target_desk_name']} | **Domain:** `{opp['target_domain']}` | **Counterparty:** `{opp['counterparty']}`",
            f"- **Verdict:** `{pm['verdict']}` | **Edge Survival Score:** **{pm['edge_survival_score']} / 100** | **Next Pre-Reg:** `{opp['next_prereg_file']}`",
            f"- **Economics:** Gross `{opp['gross_edge_bps_rt']} bp` + Funding `{opp['funding_bps_rt']} bp` - Exec Cost `{opp['execution_cost_bps_rt']} bp` = **Net `{opp['net_edge_bps_rt']} bp`** | Coupled SR `{opp['coupled_sharpe']}` | ENB `{opp['effective_num_bets']}` | {opp['dsr_pbo']['note']}",
            f"- **Thesis:** {opp['mechanism_thesis']}",
            "",
            "| Killer | Severity | Score | Stressed Metric | Diagnosis |",
            "|---|---|---:|---:|---|",
        ])
        for k in pm["killers"]:
            lines.append(
                f"| `{k['killer_id']}` | `{k['severity']}` | {k['survival_score']} | "
                f"`{k['stressed_metric_label']}={k['stressed_metric_value']}` | {k['diagnosis']} |"
            )
        lines.append("")
        lines.append("**Actionable Fix Playbook:**")
        for step in pm["fix_playbook"]:
            lines.append(f"- {step}")
        lines.append("")

    lines.extend([
        "---",
        "",
        "## 6. Governance & Promotion Boundary",
        "",
        "- Every `PROMOTE_TO_REGISTERED_TRIAL` verdict authorizes **offline pre-registration** (`docs/pending/<desk>_<slug>.md` -> owner merge to `docs/HL_EDGE.md` + `REGISTRY_TRIALS` increment) followed by `prefix_sha256` causal verification and shadow/paper soak.",
        "- **Zero live orders, zero mainnet arming, and zero capital allocation** occur from this engine (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`).",
        f"- Full snapshot SHA-256: `{snapshot['snapshot_sha256']}`",
        "",
    ])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------
def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.alpha_genesis_meta_engine",
        description="APEX Wave 31-E Alpha-Genesis Meta-Engine & 7-Killer Pre-Mortem Adversary.",
    )
    parser.add_argument("--root", type=Path, default=Path("."), help="Repository root directory (read-only scan).")
    parser.add_argument("--top-k", type=int, default=25, help="Maximum ranked opportunities to include.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit canonical JSON snapshot to stdout.")
    parser.add_argument("--markdown-out", type=Path, default=None, help="Optional path to write discoveries markdown.")
    args = parser.parse_args(argv)

    snap = build_alpha_genesis_snapshot(repo_root=args.root, top_k=args.top_k)
    if args.markdown_out is not None:
        md = render_discoveries_markdown(snap)
        args.markdown_out.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_out.write_text(md, encoding="utf-8", newline="\n")

    if args.as_json:
        print(json.dumps(snap, indent=2, sort_keys=True, allow_nan=False))
    else:
        u = snap["universe_summary"]
        op = snap["operator_summary"]
        vs = snap["verdict_summary"]
        print(
            f"APEX Alpha-Genesis Meta-Engine v{CONTROL_CENTER_TARGET_VERSION} "
            f"(PAPER_SHADOW_ONLY={PAPER_SHADOW_ONLY}, REGISTRY_TRIALS={FIRM_TRIALS})"
        )
        print(
            f"  Scanned: strategies={u['strategy_module_count']} fund={u['fund_module_count']} "
            f"pending={u['pending_doc_count']} closed={u['closed_registry_count']} seeds={u['seed_mechanism_count']}"
        )
        print(
            f"  Synthesized: total={op['total_synthesized']} hl1_flips={op['hard_line_1_blocked_and_flipped_count']} "
            f"promote={vs[VERDICT_PROMOTE_TO_REGISTERED_TRIAL]} fix_exec={vs[VERDICT_FIX_EXECUTION_FIRST]} "
            f"couple={vs[VERDICT_COUPLE_BEFORE_RETRY]} park={vs[VERDICT_PARK_NO_EDGE]}"
        )
        print(f"  snapshot_sha256={snap['snapshot_sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
