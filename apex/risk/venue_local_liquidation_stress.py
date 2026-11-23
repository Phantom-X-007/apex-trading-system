"""APEX Wave 16A Systemic Infrastructure Engine #2:
Multi-Venue Independent-Price Liquidation, Margin-Bracket & ADL Crisis Stress Engine.

Why This Engine Exists
----------------------
Cross-venue delta-neutral portfolios (e.g., short Hyperliquid perps hedged by long
Binance/Bybit/Deribit perps) can appear 0.00% PnL flat under a naive single-price,
pooled-margin, flat-MMR stress model — yet suffer catastrophic single-venue forced
liquidation or Hyperliquid Auto-Deleveraging (ADL) during crypto market dislocations
(directly closing the ``gpt-6.2-sol (high)`` Systemic Blind Spot #1 at $10M+ AUM).

This engine models the four compounding mechanisms that single-price stress engines miss:

1. Independent Per-Venue Prices (Mark, Index/Oracle, Crisis Exit — No Mid Fills):
   For each venue ``v`` with entry price ``P_0`` and global benchmark shock
   ``s_global in (-1, +inf)``, the engine prices venue-local liquidation triggers on
   independent venue Mark Price ``P_mark_v``, tracks oracle dislocation via Index Price
   ``P_index_v``, and executes forced closes strictly at adverse Crisis Exit Price
   ``P_exit_v`` (crossing half-spread + taker fee + crisis slippage + liquidation fee;
   never simulated at mid):

       P_global_v = P_0 * (1 + s_global)
       P_mark_v   = P_global_v * (1 + delta_mark_bp_v / 10_000)
       P_index_v  = P_global_v * (1 + delta_index_bp_v / 10_000)
       P_exit_v   = P_mark_v * (1 - sign(Q_v) * exit_cost_bp_v / 10_000)

   Even when ``s_global = 0`` (0.00% global price move), cross-venue basis divergence
   (e.g., ``+250 bp`` mark premium on a short venue vs ``-250 bp`` mark discount on a
   long venue) generates simultaneous adverse local MTM losses on BOTH venues under
   strictly segregated per-venue collateral (zero cross-venue margin netting).

2. Progressive Stepped Maintenance-Margin Brackets Across Notional Tiers:
   Exchanges enforce piecewise-linear progressive margin brackets across notional tiers
   (``$0-$500k``, ``$500k-$2M``, ``$2M-$10M``, ``$10M-$50M``, ``$50M+``). As notional
   ``N`` scales from ``$200k`` to ``$50M+``, effective Maintenance Margin Rate
   ``MMR_eff(N)`` rises monotonically while maximum permissible leverage falls:

       MM_v(N) = sum_{k=1..5} max(0, min(N, U_k) - L_k) * mmr_{v,k}
       IM_v(N) = sum_{k=1..5} max(0, min(N, U_k) - L_k) * imr_{v,k}
       MMR_eff_v(N) = MM_v(N) / N,    IMR_eff_v(N) = IM_v(N) / N
       MaxLev_eff_v(N) = 1 / IMR_eff_v(N)

   Local liquidation triggers on venue ``v`` whenever ``N_mark_v > 0`` and:

       E_pre_liq_v <= MM_v(N_mark_v)   or   E_pre_liq_v <= 0

3. Venue-Local Collateral Haircuts, Insolvency & Native Funding Clocks:
   Per ``docs/GROUND_TRUTH.md`` §1.1–1.2 and ``apex/venue_profiles.py``:
   - Sign convention: positive funding rate => longs pay shorts (``FundingPnL = -Q * f``).
   - Funding clocks are venue-native: Hyperliquid settles hourly (``1h``), Binance/Bybit/OKX
     default to ``8h`` discrete settlements, Deribit accrues continuously over ``8h`` reference.
     Raw rates are never compared across different clocks without normalization.
   - Collateral depeg haircuts (e.g., ``-13%`` USDC depeg in ``2023-03``) erode local equity
     specifically on venues margined in the depegged collateral; counterparty insolvency
     haircuts (e.g., ``80%`` freeze in ``2022-11``) apply sequentially to post-depeg equity
     so total haircut never exceeds posted collateral.

4. Verified Hyperliquid ADL Queue Formula & Naked Unhedged Residual Delta:
   Uses the exact verified Hyperliquid ADL sorting index from ``apex/adl.py``
   (verified ``2026-11-22`` against Hyperliquid docs):

       price_gain_factor = (P_mark / P_entry)   if long  and uPnL > 0 and P_mark > P_entry
                         = (P_entry / P_mark)   if short and uPnL > 0 and P_entry > P_mark
                         = 0                    if uPnL <= 0

       adl_index = price_gain_factor * (notional_position / account_value)

   Bands: ``LOW (< 1.5)``, ``WATCH ([1.5, 3.0))``, ``HIGH (>= 3.0)``.
   When ``adl_index >= 3.0`` on an ADL-active venue, the winning leg is forcibly clipped
   (closed against our will), stranding the opposite venue's losing hedge naked
   (``naked_residual_delta_usd != 0``). The stranded opposite leg absorbs post-ADL
   continuation risk plus emergency crisis taker exit slippage (and is re-checked for
   secondary forced liquidation).

Accounting, Precision & Safety Invariants
-----------------------------------------
- Pure Python standard library ONLY (zero third-party dependencies, zero network/file/clock
  I/O, zero RNG, zero environment/secret reads).
- Exact ``decimal.Decimal`` with ``ROUND_HALF_UP`` for all USD, margin, collateral, funding,
  exit slippage, and ADL calculations, guaranteeing exact ``Decimal("0.00")`` balance-sheet
  conservation per venue and across the portfolio:
      E_after - E_before == MarkPnL + FundingPnL - CollateralHaircut
                            - InsolvencyLoss - ForcedLiqLoss - AdlUnhedgedLoss
- Strict execution boundary: ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``,
  ``LIVE_ORDER_CAPABLE = False``, ``FEE_SCHEDULE_VERIFIED = False``,
  ``BRACKET_SCHEDULE_VERIFIED = False``. Any call with ``live=True`` fails closed with
  ``PermissionError``.
- Strict RFC-8259 JSON outputs (``json.dumps(..., allow_nan=False)``), zero ``-0.0``,
  bit-for-bit deterministic replay, and recursive ``assert_no_secrets`` payload guard.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP, localcontext
import hashlib
import json
import math
import re
from typing import Any, Dict, List, Optional, Set, Tuple, Union

# ---------------------------------------------------------------------------
# 0. Module-Level Safety, Provenance & Domain Constants
# ---------------------------------------------------------------------------

EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
FEE_SCHEDULE_VERIFIED: bool = False
fee_schedule_verified: bool = False
BRACKET_SCHEDULE_VERIFIED: bool = False
SCHEMA_VERSION: str = "APEX_WAVE16A_VENUE_LIQ_STRESS_V1"
PROVENANCE_TIER: str = "OFFLINE_CERTIFICATION_PREVIEW"

ADL_DOCS_URL: str = "https://hyperliquid.gitbook.io/hyperliquid-docs/trading/auto-deleveraging"
ADL_FORMULA_VERIFIED: str = "2026-11-22"
ADL_WATCH: Decimal = Decimal("1.5")
ADL_HIGH: Decimal = Decimal("3.0")

MARGIN_MAX_UTIL: Decimal = Decimal("0.80")       # APEX MARGIN_MAX = 0.80 (GROUND_TRUTH.md §4)
MIN_ORDER_NOTIONAL_USD: Decimal = Decimal("10.00")  # GROUND_TRUTH.md §1.1
DEFAULT_ENTRY_PRICE_USD: Decimal = Decimal("100000.00")
DEFAULT_NAIVE_FLAT_MMR: Decimal = Decimal("0.05")  # 5% flat MMR in naive single-price model
DEFAULT_NAIVE_FLAT_IMR: Decimal = Decimal("0.10")  # 10% flat IMR in naive single-price model
DEFAULT_VENUE_LEVERAGE: Decimal = Decimal("4.00")  # Matches stack runner LIMITS gross 4.0
DEFAULT_POST_ADL_ADVERSE_MOVE_BP: Decimal = Decimal("350")
MAX_LEVERAGE_SEARCH_CAP: Decimal = Decimal("20.00")
MAX_ACCEPTABLE_BOOK_DD_PCT: Decimal = Decimal("0.25")  # 25% portfolio DD gate (GROUND_TRUTH §5)

DEFAULT_AUM_LADDER_USD: Tuple[Decimal, ...] = (
    Decimal("200000.00"),
    Decimal("1000000.00"),
    Decimal("10000000.00"),
    Decimal("50000000.00"),
)

MANDATORY_7_CRISIS_IDS: Tuple[str, ...] = (
    "black_thursday_2020",
    "may_2021_liquidation_crash",
    "luna_ust_contagion_2022",
    "ftx_venue_insolvency_2022",
    "usdc_depeg_2023",
    "yen_carry_shock_2024",
    "hl_adl_cascade_2025",
)

DecimalLike = Union[Decimal, int, float, str]

_WORK_PREC: int = 28
_ZERO: Decimal = Decimal("0")
_ONE: Decimal = Decimal("1")
_HUNDRED: Decimal = Decimal("100")
_BP_DIVISOR: Decimal = Decimal("10000")
_CENT: Decimal = Decimal("0.01")
_RATE_Q: Decimal = Decimal("0.000001")
_RATIO_Q: Decimal = Decimal("0.0001")
_LEV_STEP: Decimal = Decimal("0.01")


# ---------------------------------------------------------------------------
# 1. Fail-Closed Guards, Exact Decimal Helpers & Secret Scanner
# ---------------------------------------------------------------------------

_FORBIDDEN_EXACT_TOKENS = frozenset({
    "secret",
    "seed",
    "mnemonic",
    "passphrase",
    "keystore",
    "xprv",
    "wif",
    "nsec",
})

_FORBIDDEN_COMPACT_SUBSTRINGS: Tuple[str, ...] = (
    "privatekey",
    "privkey",
    "signingkey",
    "secretkey",
    "apisecret",
    "secret",
    "mnemonic",
    "passphrase",
    "seedphrase",
    "recoveryphrase",
    "walletseed",
    "masterseed",
    "hdseed",
    "masterkey",
    "rawkey",
    "keystore",
    "xprv",
)


def _is_forbidden_secret_key(key: Any) -> bool:
    """Return True if a key/field name indicates private key, seed, mnemonic, or API secret."""
    raw = str(key).strip()
    if not raw:
        return False
    camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", raw)
    normalized = re.sub(r"[^a-z0-9]+", "_", camel_split.lower()).strip("_")
    if not normalized:
        return False
    tokens = set(normalized.split("_"))
    if tokens & _FORBIDDEN_EXACT_TOKENS:
        return True
    compact = normalized.replace("_", "")
    return any(sub in compact for sub in _FORBIDDEN_COMPACT_SUBSTRINGS)


def assert_no_secrets(payload: Any, *, _path: str = "$") -> None:
    """Recursively reject payloads containing secret/key/seed field names without echoing values."""
    active_ids: Set[int] = set()

    def _walk(obj: Any, path: str) -> None:
        if obj is None or isinstance(obj, (str, bytes, bytearray, int, float, bool, Decimal)):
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
                            f"Forbidden secret/key field rejected in stress payload at {child_path}"
                        )
                    _walk(v, child_path)
            elif is_dataclass(obj) and not isinstance(obj, type):
                for f in fields(obj):
                    child_path = f"{path}.{f.name}"
                    if _is_forbidden_secret_key(f.name):
                        raise ValueError(
                            f"Forbidden secret/key field rejected in stress payload at {child_path}"
                        )
                    _walk(getattr(obj, f.name), child_path)
            elif isinstance(obj, (list, tuple, set, frozenset)):
                for idx, item in enumerate(obj):
                    _walk(item, f"{path}[{idx}]")
        finally:
            active_ids.discard(obj_id)

    _walk(payload, _path)


def _reject_live_execution(live: Any = False) -> None:
    """Fail closed with PermissionError whenever live execution is requested."""
    if not isinstance(live, bool):
        raise TypeError(f"live flag must be a bool, got {type(live).__name__}")
    if live:
        raise PermissionError(
            "Live execution is strictly forbidden: venue_local_liquidation_stress runs in "
            f"{EXECUTION_MODE} mode with LIVE_ORDER_CAPABLE={LIVE_ORDER_CAPABLE}."
        )


def _to_decimal(val: Any, name: str) -> Decimal:
    """Convert numeric input to a strictly finite Decimal; reject bool, None, NaN, Inf."""
    if isinstance(val, bool) or val is None:
        raise ValueError(f"{name} must be a finite real number (bool/None rejected), got {val!r}")
    if isinstance(val, Decimal):
        if not val.is_finite():
            raise ValueError(f"{name} must be finite (no NaN/Inf), got {val!r}")
        return _ZERO if val == _ZERO else val
    if isinstance(val, int):
        return Decimal(val)
    if isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"{name} must be finite (no NaN/Inf), got {val!r}")
        dec = Decimal(str(val))
        return _ZERO if dec == _ZERO else dec
    if isinstance(val, str):
        text = val.strip()
        if not text:
            raise ValueError(f"{name} cannot be an empty string")
        try:
            dec = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid decimal number: {val!r}") from exc
        if not dec.is_finite():
            raise ValueError(f"{name} must be finite (no NaN/Inf), got {val!r}")
        return _ZERO if dec == _ZERO else dec
    raise TypeError(f"{name} must be Decimal, int, float, or numeric str, got {type(val).__name__}")


def _require_non_negative(val: Any, name: str) -> Decimal:
    d = _to_decimal(val, name)
    if d < _ZERO:
        raise ValueError(f"{name} must be >= 0, got {d}")
    return d


def _require_positive(val: Any, name: str) -> Decimal:
    d = _to_decimal(val, name)
    if d <= _ZERO:
        raise ValueError(f"{name} must be > 0, got {d}")
    return d


def _require_unit_interval(val: Any, name: str, *, allow_zero: bool = True, allow_one: bool = True) -> Decimal:
    d = _to_decimal(val, name)
    lower_ok = (d >= _ZERO) if allow_zero else (d > _ZERO)
    upper_ok = (d <= _ONE) if allow_one else (d < _ONE)
    if not (lower_ok and upper_ok):
        lb = "[" if allow_zero else "("
        ub = "]" if allow_one else ")"
        raise ValueError(f"{name} must lie in {lb}0, 1{ub}, got {d}")
    return d


def _q_usd(val: Decimal) -> Decimal:
    """Quantize USD amount to exact cents via ROUND_HALF_UP and normalize -0.00 to 0.00."""
    q = val.quantize(_CENT, rounding=ROUND_HALF_UP)
    return Decimal("0.00") if q == _ZERO else q


def _q_rate(val: Decimal) -> Decimal:
    """Quantize fractional rate to 6 decimal places via ROUND_HALF_UP."""
    q = val.quantize(_RATE_Q, rounding=ROUND_HALF_UP)
    return Decimal("0.000000") if q == _ZERO else q


def _q_ratio(val: Decimal) -> Decimal:
    """Quantize leverage / ADL index ratio to 4 decimal places via ROUND_HALF_UP."""
    q = val.quantize(_RATIO_Q, rounding=ROUND_HALF_UP)
    return Decimal("0.0000") if q == _ZERO else q


def _f_safe(val: Decimal) -> float:
    """Convert finite Decimal to finite JSON-safe Python float with -0.0 normalized to 0.0."""
    if not val.is_finite():
        raise ValueError(f"Non-finite Decimal cannot be converted to float: {val!r}")
    out = float(val)
    if not math.isfinite(out):
        raise ValueError(f"Non-finite float encountered during serialization: {out!r}")
    return 0.0 if out == 0.0 else out


def _canonical_sha256(payload: Any) -> str:
    """Deterministic 64-hex SHA-256 over strict RFC-8259 canonical JSON."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def to_strict_json(payload: Any) -> str:
    """Validate secret-freedom and serialize to strict RFC-8259 JSON (allow_nan=False)."""
    assert_no_secrets(payload)
    return json.dumps(payload, sort_keys=True, allow_nan=False)


# ---------------------------------------------------------------------------
# 2. Venue Profiles & Tiered Maintenance-Margin Brackets
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class MarginBracketTier:
    """Single progressive notional bracket for a venue's IM/MM schedule."""

    tier: int
    label: str
    lower_usd: Decimal
    upper_usd: Optional[Decimal]  # None denotes unbounded top tier ($50M+)
    mmr: Decimal                  # Marginal Maintenance Margin Rate on notional inside tier
    imr: Decimal                  # Marginal Initial Margin Rate on notional inside tier


@dataclass(frozen=True)
class VenueStressProfile:
    """Static venue execution, funding-clock, margin-currency, and bracket metadata.

    Fee & bracket schedules are explicitly flagged unverified (``FEE_SCHEDULE_VERIFIED=False``,
    ``BRACKET_SCHEDULE_VERIFIED=False``) per ``apex/venue_profiles.py`` and
    ``docs/GROUND_TRUTH.md`` §1.1–1.2.
    """

    venue: str
    label: str
    category: str                  # "perp_dex" or "cex_perp"
    margin_currency: str           # "USDC" or "USDT"
    funding_interval_h: int        # 1 for HL, 8 for Binance/Bybit/OKX/Deribit
    funding_continuous: bool       # True for Deribit continuous accrual
    taker_bp: Decimal              # Base taker fee per side (bps)
    maker_bp: Decimal              # Base maker fee per side (bps)
    base_half_spread_bp: Decimal   # Executable bid/ask half-spread (bps)
    base_slippage_bp: Decimal      # Baseline crisis-scalable market impact slippage (bps)
    liquidation_fee_bp: Decimal    # Venue forced liquidation / backstop clearance fee (bps)
    default_adl_active: bool       # Whether ADL queue is natively active in crisis
    brackets: Tuple[MarginBracketTier, ...]


_TIER_BOUNDS: Tuple[Tuple[int, str, Decimal, Optional[Decimal]], ...] = (
    (1, "$0-$500k", Decimal("0.00"), Decimal("500000.00")),
    (2, "$500k-$2M", Decimal("500000.00"), Decimal("2000000.00")),
    (3, "$2M-$10M", Decimal("2000000.00"), Decimal("10000000.00")),
    (4, "$10M-$50M", Decimal("10000000.00"), Decimal("50000000.00")),
    (5, "$50M+", Decimal("50000000.00"), None),
)


def _make_brackets(
    rates: Tuple[Tuple[str, str], Tuple[str, str], Tuple[str, str], Tuple[str, str], Tuple[str, str]],
) -> Tuple[MarginBracketTier, ...]:
    out: List[MarginBracketTier] = []
    for (tier_id, label, lo, hi), (mmr_s, imr_s) in zip(_TIER_BOUNDS, rates):
        out.append(
            MarginBracketTier(
                tier=tier_id,
                label=label,
                lower_usd=lo,
                upper_usd=hi,
                mmr=Decimal(mmr_s),
                imr=Decimal(imr_s),
            )
        )
    return tuple(out)


VENUE_PROFILES: Dict[str, VenueStressProfile] = {
    "hyperliquid": VenueStressProfile(
        venue="hyperliquid",
        label="Hyperliquid",
        category="perp_dex",
        margin_currency="USDC",
        funding_interval_h=1,
        funding_continuous=False,
        taker_bp=Decimal("4.5"),
        maker_bp=Decimal("1.5"),
        base_half_spread_bp=Decimal("2.0"),
        base_slippage_bp=Decimal("2.0"),
        liquidation_fee_bp=Decimal("50.0"),
        default_adl_active=True,
        brackets=_make_brackets((
            ("0.0250", "0.0500"),  # Tier 1: $0-$500k    (2.50% MMR / 5.00% IMR -> 20.0x)
            ("0.0400", "0.0800"),  # Tier 2: $500k-$2M   (4.00% MMR / 8.00% IMR -> 12.5x)
            ("0.0750", "0.1500"),  # Tier 3: $2M-$10M    (7.50% MMR / 15.0% IMR -> 6.67x)
            ("0.1250", "0.2500"),  # Tier 4: $10M-$50M   (12.5% MMR / 25.0% IMR -> 4.00x)
            ("0.2000", "0.4000"),  # Tier 5: $50M+       (20.0% MMR / 40.0% IMR -> 2.50x)
        )),
    ),
    "binance": VenueStressProfile(
        venue="binance",
        label="Binance USD-M",
        category="cex_perp",
        margin_currency="USDT",
        funding_interval_h=8,
        funding_continuous=False,
        taker_bp=Decimal("5.0"),
        maker_bp=Decimal("2.0"),
        base_half_spread_bp=Decimal("1.0"),
        base_slippage_bp=Decimal("1.5"),
        liquidation_fee_bp=Decimal("40.0"),
        default_adl_active=False,
        brackets=_make_brackets((
            ("0.0100", "0.0250"),  # Tier 1: $0-$500k    (1.00% MMR / 2.50% IMR -> 40.0x)
            ("0.0200", "0.0500"),  # Tier 2: $500k-$2M   (2.00% MMR / 5.00% IMR -> 20.0x)
            ("0.0400", "0.1000"),  # Tier 3: $2M-$10M    (4.00% MMR / 10.0% IMR -> 10.0x)
            ("0.0800", "0.2000"),  # Tier 4: $10M-$50M   (8.00% MMR / 20.0% IMR -> 5.00x)
            ("0.1500", "0.3000"),  # Tier 5: $50M+       (15.0% MMR / 30.0% IMR -> 3.33x)
        )),
    ),
    "bybit": VenueStressProfile(
        venue="bybit",
        label="Bybit",
        category="cex_perp",
        margin_currency="USDT",
        funding_interval_h=8,
        funding_continuous=False,
        taker_bp=Decimal("5.5"),
        maker_bp=Decimal("2.0"),
        base_half_spread_bp=Decimal("1.5"),
        base_slippage_bp=Decimal("2.0"),
        liquidation_fee_bp=Decimal("50.0"),
        default_adl_active=False,
        brackets=_make_brackets((
            ("0.0150", "0.0350"),  # Tier 1: $0-$500k
            ("0.0300", "0.0650"),  # Tier 2: $500k-$2M
            ("0.0550", "0.1250"),  # Tier 3: $2M-$10M
            ("0.1100", "0.2400"),  # Tier 4: $10M-$50M
            ("0.1800", "0.3600"),  # Tier 5: $50M+
        )),
    ),
    "okx": VenueStressProfile(
        venue="okx",
        label="OKX",
        category="cex_perp",
        margin_currency="USDT",
        funding_interval_h=8,
        funding_continuous=False,
        taker_bp=Decimal("5.0"),
        maker_bp=Decimal("2.0"),
        base_half_spread_bp=Decimal("1.5"),
        base_slippage_bp=Decimal("2.0"),
        liquidation_fee_bp=Decimal("50.0"),
        default_adl_active=False,
        brackets=_make_brackets((
            ("0.0150", "0.0350"),  # Tier 1: $0-$500k
            ("0.0250", "0.0600"),  # Tier 2: $500k-$2M
            ("0.0500", "0.1200"),  # Tier 3: $2M-$10M
            ("0.1000", "0.2200"),  # Tier 4: $10M-$50M
            ("0.1750", "0.3500"),  # Tier 5: $50M+
        )),
    ),
    "deribit": VenueStressProfile(
        venue="deribit",
        label="Deribit",
        category="cex_perp",
        margin_currency="USDC",
        funding_interval_h=8,
        funding_continuous=True,
        taker_bp=Decimal("3.5"),
        maker_bp=Decimal("1.5"),
        base_half_spread_bp=Decimal("2.5"),
        base_slippage_bp=Decimal("3.0"),
        liquidation_fee_bp=Decimal("60.0"),
        default_adl_active=False,
        brackets=_make_brackets((
            ("0.0200", "0.0450"),  # Tier 1: $0-$500k
            ("0.0350", "0.0750"),  # Tier 2: $500k-$2M
            ("0.0650", "0.1400"),  # Tier 3: $2M-$10M
            ("0.1200", "0.2500"),  # Tier 4: $10M-$50M
            ("0.2000", "0.4000"),  # Tier 5: $50M+
        )),
    ),
}

SUPPORTED_VENUES: Tuple[str, ...] = tuple(sorted(VENUE_PROFILES.keys()))


def _normalize_venue(venue: Any) -> VenueStressProfile:
    if not isinstance(venue, str) or not venue.strip():
        raise ValueError(f"venue must be a non-empty string, got {venue!r}")
    key = venue.strip().lower()
    if key not in VENUE_PROFILES:
        raise ValueError(f"Unknown venue {venue!r}; supported venues: {', '.join(SUPPORTED_VENUES)}")
    return VENUE_PROFILES[key]


# ---------------------------------------------------------------------------
# 3. Core Pure Function #1: Tiered Maintenance-Margin Brackets
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TieredMarginResult:
    """Exact Decimal result of progressive stepped margin-bracket calculation."""

    venue: str
    venue_label: str
    notional_usd: Decimal
    active_tier: int
    active_tier_label: str
    maintenance_margin_usd: Decimal
    initial_margin_usd: Decimal
    maintenance_deduction_usd: Decimal
    effective_mmr: Decimal
    effective_imr: Decimal
    marginal_mmr: Decimal
    marginal_imr: Decimal
    effective_max_leverage: Decimal
    marginal_max_leverage: Decimal
    bracket_breakdown: Tuple[Dict[str, Any], ...]


def compute_tiered_margin_requirement_decimal(
    venue: str,
    notional_usd: DecimalLike,
    *,
    live: bool = False,
) -> TieredMarginResult:
    """Exact Decimal stepped IM/MM calculation across the 5 notional brackets."""
    _reject_live_execution(live)
    prof = _normalize_venue(venue)
    notional_raw = _require_non_negative(notional_usd, "notional_usd")

    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.rounding = ROUND_HALF_UP

        notional_q = _q_usd(notional_raw)
        total_mm = Decimal("0.00")
        total_im = Decimal("0.00")
        active_tier = prof.brackets[0]
        breakdown: List[Dict[str, Any]] = []

        for tier in prof.brackets:
            if notional_q <= tier.lower_usd:
                slice_usd = Decimal("0.00")
            elif tier.upper_usd is None:
                slice_usd = notional_q - tier.lower_usd
            else:
                slice_usd = min(notional_q, tier.upper_usd) - tier.lower_usd

            slice_q = _q_usd(slice_usd)
            tier_mm_q = _q_usd(slice_q * tier.mmr)
            tier_im_q = _q_usd(slice_q * tier.imr)
            total_mm += tier_mm_q
            total_im += tier_im_q

            if notional_q > tier.lower_usd:
                active_tier = tier

            breakdown.append({
                "tier": tier.tier,
                "label": tier.label,
                "lower_usd": _f_safe(tier.lower_usd),
                "upper_usd": None if tier.upper_usd is None else _f_safe(tier.upper_usd),
                "marginal_mmr": _f_safe(tier.mmr),
                "marginal_imr": _f_safe(tier.imr),
                "slice_notional_usd": _f_safe(slice_q),
                "slice_notional_usd_exact": str(slice_q),
                "tier_mm_usd": _f_safe(tier_mm_q),
                "tier_mm_usd_exact": str(tier_mm_q),
                "tier_im_usd": _f_safe(tier_im_q),
                "tier_im_usd_exact": str(tier_im_q),
            })

        # Equivalent cumulative maintenance deduction: MM = N * marginal_mmr - deduction
        deduction_q = _q_usd(max(_ZERO, notional_q * active_tier.mmr - total_mm))

        if notional_q > _ZERO:
            eff_mmr = _q_rate(total_mm / notional_q)
            eff_imr = _q_rate(total_im / notional_q)
            eff_max_lev = _q_ratio(_ONE / (total_im / notional_q)) if total_im > _ZERO else _q_ratio(_ONE / active_tier.imr)
        else:
            eff_mmr = _q_rate(active_tier.mmr)
            eff_imr = _q_rate(active_tier.imr)
            eff_max_lev = _q_ratio(_ONE / active_tier.imr)

        marg_max_lev = _q_ratio(_ONE / active_tier.imr)

        return TieredMarginResult(
            venue=prof.venue,
            venue_label=prof.label,
            notional_usd=notional_q,
            active_tier=active_tier.tier,
            active_tier_label=active_tier.label,
            maintenance_margin_usd=total_mm,
            initial_margin_usd=total_im,
            maintenance_deduction_usd=deduction_q,
            effective_mmr=eff_mmr,
            effective_imr=eff_imr,
            marginal_mmr=_q_rate(active_tier.mmr),
            marginal_imr=_q_rate(active_tier.imr),
            effective_max_leverage=eff_max_lev,
            marginal_max_leverage=marg_max_lev,
            bracket_breakdown=tuple(breakdown),
        )


def compute_tiered_margin_requirement(
    venue: str,
    notional_usd: DecimalLike,
    *,
    live: bool = False,
) -> Dict[str, Any]:
    """Compute exact Decimal stepped IM/MM bracket requirements for ``venue`` at ``notional_usd``.

    Notional tiers: ``$0-$500k``, ``$500k-$2M``, ``$2M-$10M``, ``$10M-$50M``, ``$50M+``.
    Strictly fail-closed on negative, NaN, Inf, bool, unknown venue, or ``live=True``.
    """
    res = compute_tiered_margin_requirement_decimal(venue, notional_usd, live=live)
    return {
        "venue": res.venue,
        "venue_label": res.venue_label,
        "notional_usd": _f_safe(res.notional_usd),
        "notional_usd_exact": str(res.notional_usd),
        "active_tier": res.active_tier,
        "active_tier_label": res.active_tier_label,
        "maintenance_margin_usd": _f_safe(res.maintenance_margin_usd),
        "maintenance_margin_usd_exact": str(res.maintenance_margin_usd),
        "initial_margin_usd": _f_safe(res.initial_margin_usd),
        "initial_margin_usd_exact": str(res.initial_margin_usd),
        "maintenance_deduction_usd": _f_safe(res.maintenance_deduction_usd),
        "maintenance_deduction_usd_exact": str(res.maintenance_deduction_usd),
        "effective_mmr": _f_safe(res.effective_mmr),
        "effective_mmr_exact": str(res.effective_mmr),
        "effective_imr": _f_safe(res.effective_imr),
        "effective_imr_exact": str(res.effective_imr),
        "marginal_mmr": _f_safe(res.marginal_mmr),
        "marginal_imr": _f_safe(res.marginal_imr),
        "effective_max_leverage": _f_safe(res.effective_max_leverage),
        "effective_max_leverage_exact": str(res.effective_max_leverage),
        "marginal_max_leverage": _f_safe(res.marginal_max_leverage),
        "bracket_breakdown": list(res.bracket_breakdown),
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "bracket_schedule_verified": BRACKET_SCHEDULE_VERIFIED,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }


# ---------------------------------------------------------------------------
# 4. Verified Hyperliquid ADL Queue Index (Exact Decimal, apex/adl.py)
# ---------------------------------------------------------------------------

def _decimal_to_exact_rational(d: Decimal) -> Tuple[int, int]:
    """Convert a finite Decimal to an exact reduced integer rational ``(num, den > 0)``."""
    t = d.as_tuple()
    if not isinstance(t.exponent, int):
        raise ValueError(f"Non-finite Decimal cannot be converted to exact rational: {d!r}")
    mag = 0
    for digit in t.digits:
        mag = mag * 10 + digit
    if t.sign:
        mag = -mag
    if t.exponent >= 0:
        num = mag * (10 ** t.exponent)
        den = 1
    else:
        num = mag
        den = 10 ** (-t.exponent)
    g = math.gcd(abs(num), den)
    return num // g, den // g


def _rat_mul(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    num = a[0] * b[0]
    den = a[1] * b[1]
    g = math.gcd(abs(num), den)
    return num // g, den // g


def _rat_div(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    if b[0] <= 0:
        raise ValueError(f"Exact rational divisor must be strictly positive, got {b!r}")
    num = a[0] * b[1]
    den = a[1] * b[0]
    g = math.gcd(abs(num), den)
    return num // g, den // g


def _rat_ge(a: Tuple[int, int], b: Tuple[int, int]) -> bool:
    """Exact cross-multiplied comparison ``a >= b`` with ``a[1] > 0, b[1] > 0``."""
    return a[0] * b[1] >= b[0] * a[1]


def _rat_gt(a: Tuple[int, int], b: Tuple[int, int]) -> bool:
    """Exact cross-multiplied comparison ``a > b`` with ``a[1] > 0, b[1] > 0``."""
    return a[0] * b[1] > b[0] * a[1]


def _compute_adl_queue_index_exact(
    mark_price: DecimalLike,
    entry_price: DecimalLike,
    notional_usd: DecimalLike,
    account_value_usd: DecimalLike,
    unrealized_pnl_usd: DecimalLike,
    side: str,
    *,
    adl_watch: DecimalLike = ADL_WATCH,
    adl_high: DecimalLike = ADL_HIGH,
    live: bool = False,
) -> Tuple[Dict[str, Any], Tuple[int, int]]:
    """Compute ADL queue telemetry AND exact reduced integer rational ``(num, den)``."""
    _reject_live_execution(live)
    mark_d = _require_positive(mark_price, "mark_price")
    entry_d = _require_positive(entry_price, "entry_price")
    notional_d = _require_non_negative(notional_usd, "notional_usd")
    acct_d = _to_decimal(account_value_usd, "account_value_usd")
    upnl_d = _to_decimal(unrealized_pnl_usd, "unrealized_pnl_usd")
    watch_d = _require_positive(adl_watch, "adl_watch")
    high_d = _require_positive(adl_high, "adl_high")
    if high_d < watch_d:
        raise ValueError(f"adl_high ({high_d}) must be >= adl_watch ({watch_d})")

    side_norm = str(side).strip().lower()
    if side_norm not in ("long", "short"):
        raise ValueError(f"side must be 'long' or 'short', got {side!r}")

    watch_rat = _decimal_to_exact_rational(watch_d)
    high_rat = _decimal_to_exact_rational(high_d)

    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.rounding = ROUND_HALF_UP

        if upnl_d <= _ZERO or acct_d <= _ZERO or notional_d <= _ZERO:
            gain_d = _ZERO
            size_ratio_d = _ZERO
            index_d = _ZERO
            index_rat: Tuple[int, int] = (0, 1)
        else:
            mark_rat = _decimal_to_exact_rational(mark_d)
            entry_rat = _decimal_to_exact_rational(entry_d)
            notional_rat = _decimal_to_exact_rational(notional_d)
            acct_rat = _decimal_to_exact_rational(acct_d)

            if side_norm == "long":
                if mark_d > entry_d:
                    gain_rat = _rat_div(mark_rat, entry_rat)
                    gain_d = mark_d / entry_d
                else:
                    gain_rat = (1, 1)
                    gain_d = _ONE
            else:
                if entry_d > mark_d:
                    gain_rat = _rat_div(entry_rat, mark_rat)
                    gain_d = entry_d / mark_d
                else:
                    gain_rat = (1, 1)
                    gain_d = _ONE
            size_ratio_rat = _rat_div(notional_rat, acct_rat)
            size_ratio_d = notional_d / acct_d
            index_rat = _rat_mul(gain_rat, size_ratio_rat)
            index_d = Decimal(index_rat[0]) / Decimal(index_rat[1])

        gain_q = _q_ratio(gain_d)
        size_ratio_q = _q_ratio(size_ratio_d)
        index_q = _q_ratio(index_d)

        # Exact rational cross-multiplication against adl_high and adl_watch
        # (never compare rounded Decimal quotients against thresholds!).
        if _rat_ge(index_rat, high_rat):
            band = "HIGH"
        elif _rat_ge(index_rat, watch_rat):
            band = "WATCH"
        else:
            band = "LOW"

    info = {
        "side": side_norm,
        "price_gain_factor": _f_safe(gain_q),
        "price_gain_factor_exact": str(gain_q),
        "size_vs_account": _f_safe(size_ratio_q),
        "size_vs_account_exact": str(size_ratio_q),
        "adl_index": _f_safe(index_q),
        "adl_index_exact": str(index_q),
        "adl_index_unrounded_exact": str(index_d),
        "adl_index_rational_exact": f"{index_rat[0]}/{index_rat[1]}",
        "adl_band": band,
        "adl_watch_threshold": _f_safe(watch_d),
        "adl_high_threshold": _f_safe(high_d),
        "adl_formula_verified": ADL_FORMULA_VERIFIED,
    }
    return info, index_rat


def compute_adl_queue_index(
    mark_price: DecimalLike,
    entry_price: DecimalLike,
    notional_usd: DecimalLike,
    account_value_usd: DecimalLike,
    unrealized_pnl_usd: DecimalLike,
    side: str,
    *,
    adl_watch: DecimalLike = ADL_WATCH,
    adl_high: DecimalLike = ADL_HIGH,
    live: bool = False,
) -> Dict[str, Any]:
    """Compute exact Decimal Hyperliquid ADL sorting index per ``apex/adl.py`` (verified 2026-11-22).

    Formula:
        adl_index = price_gain_factor * (notional_position / account_value)  if uPnL > 0 else 0
    where ``price_gain_factor = mark / entry`` for profitable longs and ``entry / mark``
    for profitable shorts (symmetric gain ratio >= 1.0). Band thresholds are compared using
    exact integer rational cross-multiplication; only display telemetry is rounded.
    """
    info, _rat = _compute_adl_queue_index_exact(
        mark_price=mark_price,
        entry_price=entry_price,
        notional_usd=notional_usd,
        account_value_usd=account_value_usd,
        unrealized_pnl_usd=unrealized_pnl_usd,
        side=side,
        adl_watch=adl_watch,
        adl_high=adl_high,
        live=live,
    )
    return info


# ---------------------------------------------------------------------------
# 5. Core Pure Function #2: Single-Step Venue-Local Liquidation & ADL Engine
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _ParsedVenueState:
    venue: str
    profile: VenueStressProfile
    asset: str
    collateral_usd: Decimal
    signed_notional_usd: Decimal
    entry_price: Decimal
    collateral_asset: str
    collateral_haircut_pct: Decimal
    adl_eligible: bool


@dataclass(frozen=True)
class _ParsedVenueShock:
    global_price_shock_pct: Decimal
    mark_basis_divergence_bp: Decimal
    index_basis_divergence_bp: Decimal
    explicit_exit_slippage_bp: Optional[Decimal]
    slippage_multiplier: Decimal
    funding_rate_hourly: Decimal
    funding_rate_cumulative: Optional[Decimal]
    horizon_hours: Decimal
    collateral_depeg_pct: Decimal
    venue_insolvency_haircut_pct: Decimal
    adl_queue_active: Optional[bool]
    adl_clip_fraction: Decimal
    post_adl_adverse_move_bp: Decimal


def _parse_venue_states(venue_states: Any) -> List[_ParsedVenueState]:
    """Validate and normalize venue_states (mapping or sequence) into sorted list."""
    assert_no_secrets(venue_states, _path="$.venue_states")
    raw_items: List[Tuple[str, Mapping[str, Any]]] = []

    if isinstance(venue_states, Mapping):
        if not venue_states:
            raise ValueError("venue_states must contain at least one venue")
        for k, v in venue_states.items():
            if not isinstance(v, Mapping):
                raise TypeError(f"venue_states[{k!r}] must be a mapping, got {type(v).__name__}")
            v_name = str(v.get("venue", k)).strip().lower()
            if k.strip().lower() != v_name:
                raise ValueError(f"Venue key mismatch: key {k!r} != item venue {v_name!r}")
            raw_items.append((v_name, v))
    elif isinstance(venue_states, Sequence) and not isinstance(venue_states, (str, bytes, bytearray)):
        if not venue_states:
            raise ValueError("venue_states must contain at least one venue")
        for idx, item in enumerate(venue_states):
            if not isinstance(item, Mapping):
                raise TypeError(f"venue_states[{idx}] must be a mapping, got {type(item).__name__}")
            if "venue" not in item:
                raise ValueError(f"venue_states[{idx}] missing required 'venue' field")
            raw_items.append((str(item["venue"]).strip().lower(), item))
    else:
        raise TypeError("venue_states must be a mapping or sequence of venue state dicts")

    seen: Set[str] = set()
    parsed: List[_ParsedVenueState] = []
    for venue_name, item in sorted(raw_items, key=lambda pair: pair[0]):
        prof = _normalize_venue(venue_name)
        if prof.venue in seen:
            raise ValueError(f"Duplicate venue in venue_states: {prof.venue!r}")
        seen.add(prof.venue)

        if "collateral_usd" not in item:
            raise ValueError(f"venue_states[{prof.venue!r}] missing required 'collateral_usd'")
        collateral = _q_usd(_require_non_negative(item["collateral_usd"], f"{prof.venue}.collateral_usd"))

        if "signed_notional_usd" in item:
            signed_notional = _q_usd(_to_decimal(item["signed_notional_usd"], f"{prof.venue}.signed_notional_usd"))
            if "side" in item and item["side"] is not None:
                side_str = str(item["side"]).strip().lower()
                if side_str not in ("long", "short", "flat"):
                    raise ValueError(f"{prof.venue}.side must be 'long', 'short', or 'flat', got {side_str!r}")
                if side_str == "long" and signed_notional < _ZERO:
                    raise ValueError(f"{prof.venue}: side='long' contradicts negative signed_notional_usd")
                if side_str == "short" and signed_notional > _ZERO:
                    raise ValueError(f"{prof.venue}: side='short' contradicts positive signed_notional_usd")
        elif "notional_usd" in item:
            raw_n = _q_usd(_to_decimal(item["notional_usd"], f"{prof.venue}.notional_usd"))
            side_raw = item.get("side")
            if side_raw is not None:
                side_str = str(side_raw).strip().lower()
                if side_str == "short":
                    if raw_n < _ZERO:
                        signed_notional = raw_n
                    else:
                        signed_notional = -raw_n
                elif side_str == "long":
                    if raw_n < _ZERO:
                        raise ValueError(f"{prof.venue}: side='long' contradicts negative notional_usd")
                    signed_notional = raw_n
                elif side_str == "flat":
                    if raw_n != _ZERO:
                        raise ValueError(f"{prof.venue}: side='flat' requires notional_usd == 0")
                    signed_notional = Decimal("0.00")
                else:
                    raise ValueError(f"{prof.venue}.side must be 'long', 'short', or 'flat', got {side_str!r}")
            else:
                signed_notional = raw_n
        else:
            raise ValueError(f"venue_states[{prof.venue!r}] requires 'signed_notional_usd' or 'notional_usd'")

        entry_px = _require_positive(item.get("entry_price", DEFAULT_ENTRY_PRICE_USD), f"{prof.venue}.entry_price")
        asset = str(item.get("asset", item.get("coin", "BTC"))).strip().upper() or "BTC"
        col_asset = str(item.get("collateral_asset", prof.margin_currency)).strip().upper() or prof.margin_currency
        haircut = _require_unit_interval(
            item.get("collateral_haircut_pct", _ZERO),
            f"{prof.venue}.collateral_haircut_pct",
        )
        adl_elig_raw = item.get("adl_eligible", prof.default_adl_active)
        if not isinstance(adl_elig_raw, bool):
            raise TypeError(f"{prof.venue}.adl_eligible must be bool, got {type(adl_elig_raw).__name__}")

        parsed.append(
            _ParsedVenueState(
                venue=prof.venue,
                profile=prof,
                asset=asset,
                collateral_usd=collateral,
                signed_notional_usd=signed_notional,
                entry_price=entry_px,
                collateral_asset=col_asset,
                collateral_haircut_pct=haircut,
                adl_eligible=adl_elig_raw,
            )
        )
    return parsed


def _parse_venue_shock(venue: str, raw: Any) -> _ParsedVenueShock:
    """Validate and parse a single venue's shock specification."""
    if not isinstance(raw, Mapping):
        raise TypeError(f"price_shock_by_venue[{venue!r}] must be a mapping, got {type(raw).__name__}")

    g_shock = _to_decimal(
        raw.get("global_price_shock_pct", raw.get("base_shock_pct", _ZERO)),
        f"{venue}.global_price_shock_pct",
    )
    if g_shock <= -_ONE:
        raise ValueError(f"{venue}.global_price_shock_pct must be > -1.0, got {g_shock}")
    if g_shock > Decimal("10"):
        raise ValueError(f"{venue}.global_price_shock_pct must be <= 10.0, got {g_shock}")

    mark_bp = _to_decimal(
        raw.get("mark_basis_divergence_bp", raw.get("mark_basis_bp", _ZERO)),
        f"{venue}.mark_basis_divergence_bp",
    )
    if mark_bp <= -_BP_DIVISOR:
        raise ValueError(f"{venue}.mark_basis_divergence_bp must be > -10000 bp, got {mark_bp}")

    index_bp = _to_decimal(
        raw.get("index_basis_divergence_bp", raw.get("index_basis_bp", _ZERO)),
        f"{venue}.index_basis_divergence_bp",
    )
    if index_bp <= -_BP_DIVISOR:
        raise ValueError(f"{venue}.index_basis_divergence_bp must be > -10000 bp, got {index_bp}")

    explicit_exit_bp: Optional[Decimal] = None
    if "exit_slippage_bp" in raw and raw["exit_slippage_bp"] is not None:
        explicit_exit_bp = _require_non_negative(raw["exit_slippage_bp"], f"{venue}.exit_slippage_bp")

    slip_mult = _to_decimal(raw.get("slippage_multiplier", _ONE), f"{venue}.slippage_multiplier")
    if slip_mult < _ONE:
        raise ValueError(f"{venue}.slippage_multiplier must be >= 1.0, got {slip_mult}")

    f_hourly = _to_decimal(raw.get("funding_rate_hourly", _ZERO), f"{venue}.funding_rate_hourly")
    f_cum: Optional[Decimal] = None
    if "funding_rate_cumulative" in raw and raw["funding_rate_cumulative"] is not None:
        f_cum = _to_decimal(raw["funding_rate_cumulative"], f"{venue}.funding_rate_cumulative")

    horizon_h = _require_non_negative(raw.get("horizon_hours", Decimal("24")), f"{venue}.horizon_hours")
    depeg_pct = _require_unit_interval(raw.get("collateral_depeg_pct", _ZERO), f"{venue}.collateral_depeg_pct")
    insolv_pct = _require_unit_interval(
        raw.get("venue_insolvency_haircut_pct", _ZERO),
        f"{venue}.venue_insolvency_haircut_pct",
    )

    adl_active_raw = raw.get("adl_queue_active", None)
    if adl_active_raw is not None and not isinstance(adl_active_raw, bool):
        raise TypeError(f"{venue}.adl_queue_active must be bool or None, got {type(adl_active_raw).__name__}")

    adl_clip = _require_unit_interval(
        raw.get("adl_clip_fraction", _ONE),
        f"{venue}.adl_clip_fraction",
        allow_zero=False,
        allow_one=True,
    )
    post_adl_bp = _require_non_negative(
        raw.get("post_adl_adverse_move_bp", DEFAULT_POST_ADL_ADVERSE_MOVE_BP),
        f"{venue}.post_adl_adverse_move_bp",
    )

    return _ParsedVenueShock(
        global_price_shock_pct=g_shock,
        mark_basis_divergence_bp=mark_bp,
        index_basis_divergence_bp=index_bp,
        explicit_exit_slippage_bp=explicit_exit_bp,
        slippage_multiplier=slip_mult,
        funding_rate_hourly=f_hourly,
        funding_rate_cumulative=f_cum,
        horizon_hours=horizon_h,
        collateral_depeg_pct=depeg_pct,
        venue_insolvency_haircut_pct=insolv_pct,
        adl_queue_active=adl_active_raw,
        adl_clip_fraction=adl_clip,
        post_adl_adverse_move_bp=post_adl_bp,
    )


def _venue_funding_cumulative(prof: VenueStressProfile, shock: _ParsedVenueShock) -> Tuple[Decimal, int]:
    """Compute cumulative funding fraction over horizon on the venue's native funding clock."""
    if shock.funding_rate_cumulative is not None:
        return shock.funding_rate_cumulative, 1
    if shock.horizon_hours == _ZERO or shock.funding_rate_hourly == _ZERO:
        return _ZERO, 0
    if prof.funding_continuous:
        # Continuous accrual (Deribit): accrues continuously every second across horizon_hours
        return shock.funding_rate_hourly * shock.horizon_hours, max(1, int(shock.horizon_hours // Decimal(prof.funding_interval_h)))
    interval_d = Decimal(prof.funding_interval_h)
    n_settlements = int(shock.horizon_hours // interval_d)
    if n_settlements <= 0:
        return _ZERO, 0
    per_interval_rate = shock.funding_rate_hourly * interval_d
    return per_interval_rate * Decimal(n_settlements), n_settlements


def evaluate_venue_local_liquidation_step(
    venue_states: Union[Mapping[str, Mapping[str, Any]], Sequence[Mapping[str, Any]]],
    price_shock_by_venue: Mapping[str, Mapping[str, Any]],
    *,
    adl_watch: DecimalLike = ADL_WATCH,
    adl_high: DecimalLike = ADL_HIGH,
    enforce_no_mid_fill: bool = True,
    live: bool = False,
) -> Dict[str, Any]:
    """Evaluate one multi-venue independent-price liquidation, margin-bracket & ADL stress step.

    Computes per venue:
      1. Independent Mark Price, Index/Oracle Price, and Crisis Exit Price (strictly adverse;
         no mid fills).
      2. Venue-local mark-to-market PnL, venue-clock-normalized funding PnL, collateral depeg
         and insolvency haircuts (strictly segregated equity — zero cross-venue margin netting).
      3. Stepped progressive maintenance-margin & initial-margin bracket requirements at
         post-shock mark notional, triggering local liquidation when ``E_pre_liq <= MM``.
      4. Forced liquidation crisis exit loss at ``P_exit_v``.
      5. Verified Hyperliquid ADL queue index (``apex/adl.py``). When ``adl_index >= adl_high``
         on an ADL-active venue, the profitable leg is forcibly clipped, stranding opposite-side
         surviving venue hedges naked and charging post-ADL continuation + emergency exit losses
         (re-checking stranded venues for secondary forced liquidation).

    Maintains exact ``Decimal("0.00")`` balance-sheet conservation per venue and across the book.
    """
    _reject_live_execution(live)
    if not isinstance(enforce_no_mid_fill, bool):
        raise TypeError(f"enforce_no_mid_fill must be bool, got {type(enforce_no_mid_fill).__name__}")
    if not enforce_no_mid_fill:
        raise ValueError(
            "Mid-price fills are forbidden by APEX quant mandates (docs/GROUND_TRUTH.md §6.2); "
            "enforce_no_mid_fill must remain True."
        )
    if not isinstance(price_shock_by_venue, Mapping):
        raise TypeError("price_shock_by_venue must be a mapping keyed by venue name")

    assert_no_secrets(price_shock_by_venue, _path="$.price_shock_by_venue")
    watch_d = _require_positive(adl_watch, "adl_watch")
    high_d = _require_positive(adl_high, "adl_high")
    if high_d < watch_d:
        raise ValueError(f"adl_high ({high_d}) must be >= adl_watch ({watch_d})")

    parsed_states = _parse_venue_states(venue_states)
    shock_lookup_raw: Dict[str, Mapping[str, Any]] = {}
    for k, v in price_shock_by_venue.items():
        if not isinstance(k, str) or not k.strip():
            raise ValueError(f"Invalid venue key in price_shock_by_venue: {k!r}")
        key_norm = k.strip().lower()
        if key_norm in shock_lookup_raw:
            raise ValueError(f"Duplicate venue key in price_shock_by_venue: {key_norm!r}")
        shock_lookup_raw[key_norm] = v

    parsed_shocks: Dict[str, _ParsedVenueShock] = {}
    for st in parsed_states:
        if st.venue not in shock_lookup_raw:
            raise ValueError(
                f"Fail-closed: missing shock specification for venue {st.venue!r} in price_shock_by_venue"
            )
        parsed_shocks[st.venue] = _parse_venue_shock(st.venue, shock_lookup_raw[st.venue])

    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.rounding = ROUND_HALF_UP

        # Pass 1: Independent per-venue mark/index/exit pricing, bracket MM, local liquidation & ADL index
        pass1: Dict[str, Dict[str, Any]] = {}
        total_initial_signed_delta = Decimal("0.00")
        total_initial_gross_notional = Decimal("0.00")
        total_mark_signed_delta_pre_events = Decimal("0.00")

        for st in parsed_states:
            sh = parsed_shocks[st.venue]
            prof = st.profile
            q_signed = st.signed_notional_usd
            abs_notional_0 = abs(q_signed)
            total_initial_signed_delta += q_signed
            total_initial_gross_notional += abs_notional_0

            side = "long" if q_signed > _ZERO else ("short" if q_signed < _ZERO else "flat")
            sign_d = _ONE if q_signed > _ZERO else (-_ONE if q_signed < _ZERO else _ZERO)

            global_px = st.entry_price * (_ONE + sh.global_price_shock_pct)
            mark_px = global_px * (_ONE + sh.mark_basis_divergence_bp / _BP_DIVISOR)
            index_px = global_px * (_ONE + sh.index_basis_divergence_bp / _BP_DIVISOR)
            if mark_px <= _ZERO or index_px <= _ZERO:
                raise ValueError(f"{st.venue}: stressed mark/index price became non-positive")

            mark_return = (mark_px - st.entry_price) / st.entry_price
            mark_pnl_usd = _q_usd(q_signed * mark_return)
            notional_mark_usd = _q_usd(abs_notional_0 * (mark_px / st.entry_price))
            signed_notional_mark_usd = notional_mark_usd if q_signed > _ZERO else (-notional_mark_usd if q_signed < _ZERO else Decimal("0.00"))
            total_mark_signed_delta_pre_events += signed_notional_mark_usd

            # Venue-clock funding PnL: positive rate => longs pay shorts
            funding_cum, n_settlements = _venue_funding_cumulative(prof, sh)
            raw_funding_pnl_usd = _q_usd(-q_signed * funding_cum)

            # Collateral haircuts (static LTV + stablecoin depeg) & sequential counterparty insolvency
            combined_haircut_frac = _ONE - (_ONE - st.collateral_haircut_pct) * (_ONE - sh.collateral_depeg_pct)
            collateral_haircut_usd = _q_usd(st.collateral_usd * combined_haircut_frac)
            post_depeg_collateral = st.collateral_usd - collateral_haircut_usd
            insolvency_loss_usd = _q_usd(post_depeg_collateral * sh.venue_insolvency_haircut_pct)

            # Progressive tiered margin bracket requirements at post-shock mark notional
            margin_0 = compute_tiered_margin_requirement_decimal(st.venue, abs_notional_0)
            margin_post = compute_tiered_margin_requirement_decimal(st.venue, notional_mark_usd)

            # Fail-closed intraday-wick liquidation check (ZERO cross-venue netting, ZERO phantom
            # funding rescue): adverse funding debits (< 0) always erode pre-liquidation equity,
            # while positive future funding rebates (> 0) CANNOT rescue a position already wiped
            # out by the intraday crash wick. If liquidated on the wick, post-liquidation future
            # funding rebates are not collected (funding_pnl_usd = 0.00), preserving exact
            # Decimal balance-sheet conservation.
            adverse_funding_only = raw_funding_pnl_usd if raw_funding_pnl_usd < _ZERO else Decimal("0.00")
            equity_wick_usd = (
                st.collateral_usd
                + mark_pnl_usd
                + adverse_funding_only
                - collateral_haircut_usd
                - insolvency_loss_usd
            )
            liquidated_on_wick = bool(
                notional_mark_usd > _ZERO
                and (equity_wick_usd <= margin_post.maintenance_margin_usd or equity_wick_usd <= _ZERO)
            )
            if liquidated_on_wick and raw_funding_pnl_usd > _ZERO:
                funding_pnl_usd = Decimal("0.00")
                funding_settlements_applied = 0
                equity_pre_liq_usd = equity_wick_usd
            else:
                funding_pnl_usd = raw_funding_pnl_usd
                funding_settlements_applied = n_settlements
                equity_pre_liq_usd = (
                    st.collateral_usd
                    + mark_pnl_usd
                    + funding_pnl_usd
                    - collateral_haircut_usd
                    - insolvency_loss_usd
                )

            # Forced liquidation breach condition
            liquidated = bool(
                notional_mark_usd > _ZERO
                and (equity_pre_liq_usd <= margin_post.maintenance_margin_usd or equity_pre_liq_usd <= _ZERO)
            )

            # Adverse crisis exit cost (strictly non-mid: executable exit slippage + venue taker/liq fees)
            if sh.explicit_exit_slippage_bp is not None:
                exit_price_slip_bp = sh.explicit_exit_slippage_bp
                if exit_price_slip_bp <= _ZERO and notional_mark_usd > _ZERO:
                    raise ValueError(
                        f"{st.venue}: exit_slippage_bp must be > 0 when enforce_no_mid_fill=True (no mid fills)"
                    )
                exit_fee_bp = prof.taker_bp + prof.liquidation_fee_bp
                rehedge_exit_bp = exit_price_slip_bp + prof.taker_bp
                exit_cost_bp = rehedge_exit_bp + prof.liquidation_fee_bp
            else:
                exit_price_slip_bp = (
                    prof.base_half_spread_bp
                    + prof.base_slippage_bp * sh.slippage_multiplier
                )
                exit_fee_bp = prof.taker_bp + prof.liquidation_fee_bp
                rehedge_exit_bp = exit_price_slip_bp + prof.taker_bp
                exit_cost_bp = rehedge_exit_bp + prof.liquidation_fee_bp

            if sign_d > _ZERO and notional_mark_usd > _ZERO and exit_price_slip_bp >= _BP_DIVISOR:
                raise ValueError(
                    f"{st.venue}: exit slippage ({exit_price_slip_bp} bp) implies nonpositive executable exit price for long position"
                )

            exit_px = mark_px * (_ONE - sign_d * (exit_price_slip_bp / _BP_DIVISOR))
            if exit_px <= _ZERO:
                exit_px = Decimal("0.01")

            if liquidated:
                price_liq_loss_usd = notional_mark_usd * (abs(mark_px - exit_px) / mark_px)
                fee_liq_loss_usd = notional_mark_usd * (exit_fee_bp / _BP_DIVISOR)
                forced_liq_loss_usd = _q_usd(price_liq_loss_usd + fee_liq_loss_usd)
            else:
                forced_liq_loss_usd = Decimal("0.00")
            equity_post_liq_usd = equity_pre_liq_usd - forced_liq_loss_usd

            # Hyperliquid verified ADL sorting index (apex/adl.py) with exact rational comparison
            high_rat = _decimal_to_exact_rational(high_d)
            if side in ("long", "short") and not liquidated:
                adl_info, adl_index_rat = _compute_adl_queue_index_exact(
                    mark_price=mark_px,
                    entry_price=st.entry_price,
                    notional_usd=notional_mark_usd,
                    account_value_usd=equity_post_liq_usd,
                    unrealized_pnl_usd=mark_pnl_usd,
                    side=side,
                    adl_watch=watch_d,
                    adl_high=high_d,
                )
                adl_index_d = Decimal(adl_info["adl_index_exact"])
                adl_index_raw_d = Decimal(adl_info["adl_index_unrounded_exact"])
                adl_band = adl_info["adl_band"]
                adl_gain_d = Decimal(adl_info["price_gain_factor_exact"])
                adl_size_ratio_d = Decimal(adl_info["size_vs_account_exact"])
            else:
                adl_index_d = Decimal("0.0000")
                adl_index_raw_d = _ZERO
                adl_index_rat = (0, 1)
                adl_band = "LOW"
                adl_gain_d = Decimal("0.0000")
                adl_size_ratio_d = Decimal("0.0000")

            adl_active_flag = st.adl_eligible if sh.adl_queue_active is None else sh.adl_queue_active
            # Decide forced ADL clipping strictly via exact integer cross-multiplication
            # (never compare rounded Decimal quotients against thresholds!).
            adl_triggered = bool(
                adl_active_flag and not liquidated and adl_band == "HIGH" and _rat_ge(adl_index_rat, high_rat)
            )
            adl_clipped_notional_usd = (
                _q_usd(notional_mark_usd * sh.adl_clip_fraction) if adl_triggered else Decimal("0.00")
            )
            adl_clipped_signed_usd = (
                adl_clipped_notional_usd if q_signed > _ZERO else (-adl_clipped_notional_usd if q_signed < _ZERO else Decimal("0.00"))
            )

            if liquidated:
                remaining_signed_usd = Decimal("0.00")
            elif adl_triggered:
                remaining_signed_usd = signed_notional_mark_usd - adl_clipped_signed_usd
            else:
                remaining_signed_usd = signed_notional_mark_usd

            pass1[st.venue] = {
                "state": st,
                "shock": sh,
                "profile": prof,
                "side": side,
                "sign_d": sign_d,
                "global_px": global_px,
                "mark_px": mark_px,
                "index_px": index_px,
                "exit_px": exit_px,
                "mark_return": mark_return,
                "mark_pnl_usd": mark_pnl_usd,
                "notional_0_usd": abs_notional_0,
                "notional_mark_usd": notional_mark_usd,
                "signed_notional_mark_usd": signed_notional_mark_usd,
                "funding_cum": funding_cum,
                "funding_settlements": funding_settlements_applied,
                "funding_pnl_usd": funding_pnl_usd,
                "collateral_haircut_usd": collateral_haircut_usd,
                "insolvency_loss_usd": insolvency_loss_usd,
                "equity_pre_liq_usd": equity_pre_liq_usd,
                "margin_0": margin_0,
                "margin_post": margin_post,
                "liquidated": liquidated,
                "exit_price_slip_bp": exit_price_slip_bp,
                "exit_fee_bp": exit_fee_bp,
                "exit_cost_bp": exit_cost_bp,
                "rehedge_exit_bp": rehedge_exit_bp,
                "forced_liq_loss_usd": forced_liq_loss_usd,
                "equity_post_liq_usd": equity_post_liq_usd,
                "adl_active_flag": adl_active_flag,
                "adl_index": adl_index_d,
                "adl_index_raw": adl_index_raw_d,
                "adl_index_rat": adl_index_rat,
                "adl_band": adl_band,
                "adl_gain": adl_gain_d,
                "adl_size_ratio": adl_size_ratio_d,
                "adl_triggered": adl_triggered,
                "adl_clipped_notional_usd": adl_clipped_notional_usd,
                "adl_clipped_signed_usd": adl_clipped_signed_usd,
                "remaining_signed_usd": remaining_signed_usd,
            }

        # Pass 2: Cross-Venue ADL Stranded-Hedge Contagion & Naked Residual Delta
        # When winning legs are forcibly ADL-clipped, opposite-sign surviving legs lose their
        # hedge and absorb post-ADL continuation + emergency crisis taker exit costs.
        clipped_long_notional = sum(
            (rec["adl_clipped_notional_usd"] for rec in pass1.values() if rec["adl_triggered"] and rec["side"] == "long"),
            Decimal("0.00"),
        )
        clipped_short_notional = sum(
            (rec["adl_clipped_notional_usd"] for rec in pass1.values() if rec["adl_triggered"] and rec["side"] == "short"),
            Decimal("0.00"),
        )

        # Weighted post-ADL continuation move (bps) from triggering ADL venues
        def _weighted_post_adl_bp(clipped_side: str) -> Decimal:
            num = _ZERO
            den = _ZERO
            for rec in pass1.values():
                if rec["adl_triggered"] and rec["side"] == clipped_side:
                    num += rec["adl_clipped_notional_usd"] * rec["shock"].post_adl_adverse_move_bp
                    den += rec["adl_clipped_notional_usd"]
            return (num / den) if den > _ZERO else DEFAULT_POST_ADL_ADVERSE_MOVE_BP

        # Allocate stranded exposure to surviving opposite-sign venues (pro-rata by surviving notional)
        stranded_notional_by_venue: Dict[str, Decimal] = {v: Decimal("0.00") for v in pass1}
        adl_unhedged_loss_by_venue: Dict[str, Decimal] = {v: Decimal("0.00") for v in pass1}
        post_adl_move_bp_by_venue: Dict[str, Decimal] = {v: _ZERO for v in pass1}

        for clipped_side, opp_side, clipped_total in (
            ("short", "long", clipped_short_notional),
            ("long", "short", clipped_long_notional),
        ):
            if clipped_total <= _ZERO:
                continue
            opp_venues = [
                v for v, rec in sorted(pass1.items())
                if (not rec["liquidated"]) and (not rec["adl_triggered"]) and rec["side"] == opp_side and abs(rec["remaining_signed_usd"]) > _ZERO
            ]
            total_opp_surviving = sum((abs(pass1[v]["remaining_signed_usd"]) for v in opp_venues), Decimal("0.00"))
            if total_opp_surviving <= _ZERO:
                continue
            stranded_total = min(clipped_total, total_opp_surviving)
            post_adl_move_bp = _weighted_post_adl_bp(clipped_side)
            allocated_so_far = Decimal("0.00")

            for idx, v in enumerate(opp_venues):
                rec = pass1[v]
                surv_abs = abs(rec["remaining_signed_usd"])
                if idx == len(opp_venues) - 1:
                    share = min(surv_abs, stranded_total - allocated_so_far)
                else:
                    share = _q_usd(stranded_total * (surv_abs / total_opp_surviving))
                    share = min(surv_abs, share)
                allocated_so_far += share
                stranded_notional_by_venue[v] = _q_usd(stranded_notional_by_venue[v] + share)
                post_adl_move_bp_by_venue[v] = post_adl_move_bp
                total_rehedge_bp = post_adl_move_bp + rec["rehedge_exit_bp"]
                loss_v = _q_usd(share * (total_rehedge_bp / _BP_DIVISOR))
                adl_unhedged_loss_by_venue[v] = _q_usd(adl_unhedged_loss_by_venue[v] + loss_v)

        # Finalize per-venue accounting, secondary liquidation settlement, & exact Decimal conservation
        venue_reports: Dict[str, Dict[str, Any]] = {}
        total_eq_before = Decimal("0.00")
        total_eq_after = Decimal("0.00")
        total_mark_pnl = Decimal("0.00")
        total_funding_pnl = Decimal("0.00")
        total_collateral_haircut = Decimal("0.00")
        total_insolvency_loss = Decimal("0.00")
        total_forced_liq_loss = Decimal("0.00")
        total_adl_unhedged_loss = Decimal("0.00")
        total_mm_post = Decimal("0.00")
        total_im_post = Decimal("0.00")
        total_mark_gross = Decimal("0.00")
        naked_residual_signed_delta = Decimal("0.00")
        adl_induced_naked_notional = Decimal("0.00")
        max_adl_index = Decimal("0.0000")
        max_adl_index_rat: Tuple[int, int] = (0, 1)
        max_adl_band = "LOW"
        liquidated_venues: List[str] = []
        secondary_liq_venues: List[str] = []
        adl_triggered_venues: List[str] = []
        stranded_venues: List[str] = []
        conservation_residuals: Dict[str, str] = {}

        for v in sorted(pass1.keys()):
            rec = pass1[v]
            st: _ParsedVenueState = rec["state"]
            sh: _ParsedVenueShock = rec["shock"]
            margin_0: TieredMarginResult = rec["margin_0"]
            margin_post: TieredMarginResult = rec["margin_post"]

            adl_unhedged_loss = adl_unhedged_loss_by_venue[v]
            stranded_notional = stranded_notional_by_venue[v]
            forced_liq_loss_v = rec["forced_liq_loss_usd"]
            remaining_signed_v = rec["remaining_signed_usd"]
            exit_px_v = rec["exit_px"]
            secondary_liq = False

            if (not rec["liquidated"]) and stranded_notional > _ZERO:
                sign_d = rec["sign_d"]
                post_adl_bp = post_adl_move_bp_by_venue[v]
                adverse_factor = _ONE - sign_d * (post_adl_bp / _BP_DIVISOR)
                if adverse_factor <= _ZERO:
                    post_cont_mark_px = Decimal("0.01")
                else:
                    post_cont_mark_px = rec["mark_px"] * adverse_factor
                    if post_cont_mark_px <= _ZERO:
                        post_cont_mark_px = Decimal("0.01")

                # Revalue the FULL surviving venue position at the continuation mark for BOTH
                # the venue-local maintenance margin check AND final secondary liquidation
                # settlement (zero cross-venue margin netting; forced exit cost charged once).
                surv_abs = abs(rec["remaining_signed_usd"])
                notional_post_cont = _q_usd(surv_abs * (post_cont_mark_px / rec["mark_px"]))
                continuation_loss_usd = _q_usd(
                    surv_abs * (abs(rec["mark_px"] - post_cont_mark_px) / rec["mark_px"])
                )
                margin_post_cont = compute_tiered_margin_requirement_decimal(v, notional_post_cont)
                eq_after_cont = rec["equity_post_liq_usd"] - continuation_loss_usd
                eq_after_rehedge = rec["equity_post_liq_usd"] - adl_unhedged_loss

                secondary_liq = bool(
                    eq_after_cont <= margin_post_cont.maintenance_margin_usd
                    or eq_after_cont <= _ZERO
                    or eq_after_rehedge <= margin_post_cont.maintenance_margin_usd
                    or eq_after_rehedge <= margin_post.maintenance_margin_usd
                    or eq_after_rehedge <= _ZERO
                )
                if secondary_liq:
                    # Settle secondary forced liquidation completely:
                    # 1. Price close at post-continuation mark + full adverse exit slippage (no mid fills),
                    #    rejecting slippage implying a nonpositive executable price on longs and deriving
                    #    price loss strictly from the executable fill price plus separate venue fees.
                    # 2. Record FULL surviving-position continuation mark loss in adl_unhedged_loss
                    #    and full forced-liquidation close cost ONCE in forced_liq_loss_v.
                    # 3. Zero remaining exposure BEFORE aggregating portfolio equity & naked residual delta.
                    sec_price_slip_bp = rec["exit_price_slip_bp"]
                    sec_fee_bp = rec["exit_fee_bp"]
                    if sign_d > _ZERO and notional_post_cont > _ZERO and sec_price_slip_bp >= _BP_DIVISOR:
                        raise ValueError(
                            f"{v}: exit slippage ({sec_price_slip_bp} bp) implies nonpositive executable exit price for long position"
                        )
                    sec_exit_px = post_cont_mark_px * (_ONE - sign_d * (sec_price_slip_bp / _BP_DIVISOR))
                    if sec_exit_px <= _ZERO:
                        sec_exit_px = Decimal("0.01")
                    exit_px_v = sec_exit_px
                    adl_unhedged_loss = continuation_loss_usd
                    sec_price_loss = notional_post_cont * (
                        abs(post_cont_mark_px - sec_exit_px) / post_cont_mark_px
                    )
                    sec_fee_loss = notional_post_cont * (sec_fee_bp / _BP_DIVISOR)
                    forced_liq_loss_v = _q_usd(sec_price_loss + sec_fee_loss)
                    remaining_signed_v = Decimal("0.00")

            equity_after = rec["equity_pre_liq_usd"] - forced_liq_loss_v - adl_unhedged_loss

            # Exact per-venue Decimal conservation check (must equal 0.00)
            total_pnl_v = equity_after - st.collateral_usd
            expected_pnl_v = (
                rec["mark_pnl_usd"]
                + rec["funding_pnl_usd"]
                - rec["collateral_haircut_usd"]
                - rec["insolvency_loss_usd"]
                - forced_liq_loss_v
                - adl_unhedged_loss
            )
            residual_v = total_pnl_v - expected_pnl_v
            if residual_v != Decimal("0.00"):
                raise RuntimeError(f"Decimal conservation violation on venue {v}: residual={residual_v}")
            conservation_residuals[v] = str(residual_v)

            total_eq_before += st.collateral_usd
            total_eq_after += equity_after
            total_mark_pnl += rec["mark_pnl_usd"]
            total_funding_pnl += rec["funding_pnl_usd"]
            total_collateral_haircut += rec["collateral_haircut_usd"]
            total_insolvency_loss += rec["insolvency_loss_usd"]
            total_forced_liq_loss += forced_liq_loss_v
            total_adl_unhedged_loss += adl_unhedged_loss
            total_mm_post += margin_post.maintenance_margin_usd
            total_im_post += margin_post.initial_margin_usd
            total_mark_gross += rec["notional_mark_usd"]
            naked_residual_signed_delta += remaining_signed_v
            adl_induced_naked_notional += stranded_notional

            if rec["liquidated"]:
                liquidated_venues.append(v)
            if secondary_liq:
                secondary_liq_venues.append(v)
            if rec["adl_triggered"]:
                adl_triggered_venues.append(v)
            if stranded_notional > _ZERO:
                stranded_venues.append(v)
            if _rat_gt(rec["adl_index_rat"], max_adl_index_rat):
                max_adl_index_rat = rec["adl_index_rat"]
                max_adl_index = rec["adl_index"]
                max_adl_band = rec["adl_band"]

            initial_lev = (
                _q_ratio(rec["notional_0_usd"] / st.collateral_usd)
                if st.collateral_usd > _ZERO
                else (_ZERO if rec["notional_0_usd"] == _ZERO else Decimal("999.0000"))
            )
            mm_util_pre_liq = (
                _ZERO
                if margin_post.maintenance_margin_usd == _ZERO
                else (
                    Decimal("100.0000")
                    if rec["equity_pre_liq_usd"] <= _ZERO
                    else min(Decimal("100.0000"), _q_ratio(margin_post.maintenance_margin_usd / rec["equity_pre_liq_usd"]))
                )
            )
            eq_buffer_pre_liq = rec["equity_pre_liq_usd"] - margin_post.maintenance_margin_usd
            bankrupt = bool(equity_after <= _ZERO)
            insurance_deficit = _q_usd(max(_ZERO, -equity_after))

            venue_reports[v] = {
                "venue": v,
                "venue_label": rec["profile"].label,
                "asset": st.asset,
                "side": rec["side"],
                "margin_currency": st.collateral_asset,
                "funding_interval_h": rec["profile"].funding_interval_h,
                "funding_settlements_charged": rec["funding_settlements"],
                "entry_price": _f_safe(_q_usd(st.entry_price)),
                "global_price": _f_safe(_q_usd(rec["global_px"])),
                "mark_price": _f_safe(_q_usd(rec["mark_px"])),
                "index_price": _f_safe(_q_usd(rec["index_px"])),
                "crisis_exit_price": _f_safe(_q_usd(exit_px_v)),
                "mark_basis_divergence_bp": _f_safe(_q_usd(sh.mark_basis_divergence_bp)),
                "index_basis_divergence_bp": _f_safe(_q_usd(sh.index_basis_divergence_bp)),
                "mark_to_index_basis_bp": _f_safe(_q_usd(sh.mark_basis_divergence_bp - sh.index_basis_divergence_bp)),
                "exit_cost_bp": _f_safe(_q_usd(rec["exit_cost_bp"])),
                "initial_leverage": _f_safe(initial_lev),
                "initial_notional_usd": _f_safe(rec["notional_0_usd"]),
                "initial_notional_usd_exact": str(rec["notional_0_usd"]),
                "signed_notional_before_usd": _f_safe(st.signed_notional_usd),
                "signed_notional_before_usd_exact": str(st.signed_notional_usd),
                "mark_notional_usd": _f_safe(rec["notional_mark_usd"]),
                "mark_notional_usd_exact": str(rec["notional_mark_usd"]),
                "remaining_signed_notional_usd": _f_safe(remaining_signed_v),
                "remaining_signed_notional_usd_exact": str(remaining_signed_v),
                "collateral_before_usd": _f_safe(st.collateral_usd),
                "collateral_before_usd_exact": str(st.collateral_usd),
                "mark_pnl_usd": _f_safe(rec["mark_pnl_usd"]),
                "mark_pnl_usd_exact": str(rec["mark_pnl_usd"]),
                "funding_pnl_usd": _f_safe(rec["funding_pnl_usd"]),
                "funding_pnl_usd_exact": str(rec["funding_pnl_usd"]),
                "collateral_haircut_usd": _f_safe(rec["collateral_haircut_usd"]),
                "collateral_haircut_usd_exact": str(rec["collateral_haircut_usd"]),
                "insolvency_loss_usd": _f_safe(rec["insolvency_loss_usd"]),
                "insolvency_loss_usd_exact": str(rec["insolvency_loss_usd"]),
                "forced_liquidation_loss_usd": _f_safe(forced_liq_loss_v),
                "forced_liquidation_loss_usd_exact": str(forced_liq_loss_v),
                "adl_unhedged_loss_usd": _f_safe(adl_unhedged_loss),
                "adl_unhedged_loss_usd_exact": str(adl_unhedged_loss),
                "equity_pre_liq_usd": _f_safe(rec["equity_pre_liq_usd"]),
                "equity_pre_liq_usd_exact": str(rec["equity_pre_liq_usd"]),
                "equity_after_usd": _f_safe(equity_after),
                "equity_after_usd_exact": str(equity_after),
                "total_pnl_usd": _f_safe(total_pnl_v),
                "total_pnl_usd_exact": str(total_pnl_v),
                "active_margin_tier_before": margin_0.active_tier,
                "active_margin_tier_after": margin_post.active_tier,
                "active_margin_tier_label": margin_post.active_tier_label,
                "effective_mmr": _f_safe(margin_post.effective_mmr),
                "effective_mmr_exact": str(margin_post.effective_mmr),
                "effective_imr": _f_safe(margin_post.effective_imr),
                "effective_max_leverage": _f_safe(margin_post.effective_max_leverage),
                "maintenance_margin_usd": _f_safe(margin_post.maintenance_margin_usd),
                "maintenance_margin_usd_exact": str(margin_post.maintenance_margin_usd),
                "initial_margin_usd": _f_safe(margin_post.initial_margin_usd),
                "initial_margin_usd_exact": str(margin_post.initial_margin_usd),
                "mm_utilization_pre_liq": _f_safe(mm_util_pre_liq),
                "equity_buffer_pre_liq_usd": _f_safe(eq_buffer_pre_liq),
                "equity_buffer_pre_liq_usd_exact": str(eq_buffer_pre_liq),
                "liquidated": rec["liquidated"],
                "secondary_liquidation_after_adl": secondary_liq,
                "bankrupt": bankrupt,
                "insurance_fund_deficit_usd": _f_safe(insurance_deficit),
                "adl_queue_active": rec["adl_active_flag"],
                "adl_price_gain_factor": _f_safe(rec["adl_gain"]),
                "adl_size_vs_account": _f_safe(rec["adl_size_ratio"]),
                "adl_index": _f_safe(rec["adl_index"]),
                "adl_index_exact": str(rec["adl_index"]),
                "adl_index_unrounded_exact": str(rec["adl_index_raw"]),
                "adl_band": rec["adl_band"],
                "adl_triggered": rec["adl_triggered"],
                "adl_clipped_notional_usd": _f_safe(rec["adl_clipped_notional_usd"]),
                "adl_clipped_notional_usd_exact": str(rec["adl_clipped_notional_usd"]),
                "stranded_by_adl_notional_usd": _f_safe(stranded_notional),
                "stranded_by_adl_notional_usd_exact": str(stranded_notional),
                "conservation_residual_usd_exact": str(residual_v),
            }

        # Portfolio-level exact Decimal conservation verification
        total_pnl = total_eq_after - total_eq_before
        expected_total_pnl = (
            total_mark_pnl
            + total_funding_pnl
            - total_collateral_haircut
            - total_insolvency_loss
            - total_forced_liq_loss
            - total_adl_unhedged_loss
        )
        portfolio_residual = total_pnl - expected_total_pnl
        if portfolio_residual != Decimal("0.00"):
            raise RuntimeError(f"Portfolio Decimal conservation violation: residual={portfolio_residual}")

        total_pnl_pct = _q_rate(total_pnl / total_eq_before) if total_eq_before > _ZERO else _q_rate(_ZERO)
        portfolio_eff_mmr = _q_rate(total_mm_post / total_mark_gross) if total_mark_gross > _ZERO else _q_rate(_ZERO)
        portfolio_eff_imr = _q_rate(total_im_post / total_mark_gross) if total_mark_gross > _ZERO else _q_rate(_ZERO)
        book_survived = bool(
            (not liquidated_venues)
            and (not secondary_liq_venues)
            and total_eq_after > _ZERO
        )

        # Compute cross-venue mark basis spread (max - min bps)
        mark_bps = [parsed_shocks[st.venue].mark_basis_divergence_bp for st in parsed_states]
        cross_venue_basis_spread_bp = _q_usd(max(mark_bps) - min(mark_bps)) if mark_bps else Decimal("0.00")

        result: Dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "execution_mode": EXECUTION_MODE,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "bracket_schedule_verified": BRACKET_SCHEDULE_VERIFIED,
            "no_mid_fills_enforced": True,
            "cross_venue_margin_netting": False,
            "equity_before_usd": _f_safe(total_eq_before),
            "equity_before_usd_exact": str(total_eq_before),
            "equity_after_usd": _f_safe(total_eq_after),
            "equity_after_usd_exact": str(total_eq_after),
            "total_pnl_usd": _f_safe(total_pnl),
            "total_pnl_usd_exact": str(total_pnl),
            "total_pnl_pct": _f_safe(total_pnl_pct),
            "total_pnl_pct_exact": str(total_pnl_pct),
            "mark_pnl_usd": _f_safe(total_mark_pnl),
            "mark_pnl_usd_exact": str(total_mark_pnl),
            "funding_pnl_usd": _f_safe(total_funding_pnl),
            "funding_pnl_usd_exact": str(total_funding_pnl),
            "collateral_haircut_usd": _f_safe(total_collateral_haircut),
            "collateral_haircut_usd_exact": str(total_collateral_haircut),
            "insolvency_loss_usd": _f_safe(total_insolvency_loss),
            "insolvency_loss_usd_exact": str(total_insolvency_loss),
            "forced_liquidation_loss_usd": _f_safe(total_forced_liq_loss),
            "forced_liquidation_loss_usd_exact": str(total_forced_liq_loss),
            "adl_unhedged_loss_usd": _f_safe(total_adl_unhedged_loss),
            "adl_unhedged_loss_usd_exact": str(total_adl_unhedged_loss),
            "initial_gross_notional_usd": _f_safe(total_initial_gross_notional),
            "initial_gross_notional_usd_exact": str(total_initial_gross_notional),
            "initial_net_delta_usd": _f_safe(total_initial_signed_delta),
            "initial_net_delta_usd_exact": str(total_initial_signed_delta),
            "pre_event_mark_net_delta_usd": _f_safe(total_mark_signed_delta_pre_events),
            "naked_residual_delta_usd": _f_safe(naked_residual_signed_delta),
            "naked_residual_delta_usd_exact": str(naked_residual_signed_delta),
            "abs_naked_residual_delta_usd": _f_safe(abs(naked_residual_signed_delta)),
            "adl_induced_naked_notional_usd": _f_safe(adl_induced_naked_notional),
            "adl_induced_naked_notional_usd_exact": str(adl_induced_naked_notional),
            "cross_venue_basis_spread_bp": _f_safe(cross_venue_basis_spread_bp),
            "total_maintenance_margin_usd": _f_safe(total_mm_post),
            "total_maintenance_margin_usd_exact": str(total_mm_post),
            "total_initial_margin_usd": _f_safe(total_im_post),
            "total_initial_margin_usd_exact": str(total_im_post),
            "portfolio_effective_mmr": _f_safe(portfolio_eff_mmr),
            "portfolio_effective_imr": _f_safe(portfolio_eff_imr),
            "any_venue_liquidated": bool(liquidated_venues),
            "liquidated_venues": liquidated_venues,
            "any_secondary_liquidation": bool(secondary_liq_venues),
            "secondary_liquidation_venues": secondary_liq_venues,
            "any_adl_triggered": bool(adl_triggered_venues),
            "adl_triggered_venues": adl_triggered_venues,
            "stranded_venues": stranded_venues,
            "max_adl_index": _f_safe(max_adl_index),
            "max_adl_index_exact": str(max_adl_index),
            "max_adl_band": max_adl_band,
            "book_survived": book_survived,
            "conservation_check": {
                "exact": portfolio_residual == Decimal("0.00"),
                "portfolio_residual_usd_exact": str(portfolio_residual),
                "venue_residuals_usd_exact": conservation_residuals,
            },
            "venues": venue_reports,
        }
        result["step_sha256"] = _canonical_sha256(result)
        return result


# ---------------------------------------------------------------------------
# 6. Canonical 7 Mandatory Crypto Crisis Scenarios (Independent Per-Venue)
# ---------------------------------------------------------------------------

# Default 5-venue exact 50/50 delta-neutral carry portfolio:
#   Short 50%: Hyperliquid (30%) + OKX (20%)
#   Long  50%: Binance (25%) + Bybit (15%) + Deribit (10%)
DEFAULT_DELTA_NEUTRAL_BOOK_SPEC: Tuple[Tuple[str, Decimal, str], ...] = (
    ("hyperliquid", Decimal("0.30"), "short"),
    ("okx", Decimal("0.20"), "short"),
    ("binance", Decimal("0.25"), "long"),
    ("bybit", Decimal("0.15"), "long"),
    ("deribit", Decimal("0.10"), "long"),
)


def build_default_delta_neutral_book(
    starting_capital_usd: DecimalLike,
    *,
    venue_leverage: DecimalLike = DEFAULT_VENUE_LEVERAGE,
    entry_price: DecimalLike = DEFAULT_ENTRY_PRICE_USD,
    live: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """Build the canonical 5-venue exact 0.00% net-delta carry book at ``starting_capital_usd``."""
    _reject_live_execution(live)
    cap = _q_usd(_require_positive(starting_capital_usd, "starting_capital_usd"))
    lev = _require_non_negative(venue_leverage, "venue_leverage")
    px = _require_positive(entry_price, "entry_price")

    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.rounding = ROUND_HALF_UP

        # Allocate exact cents so sum(collateral) == cap and sum(signed_notional) == 0.00
        book: Dict[str, Dict[str, Any]] = {}
        allocated_cap = Decimal("0.00")
        short_notional_sum = Decimal("0.00")
        long_notional_sum = Decimal("0.00")

        for idx, (venue, weight, side) in enumerate(DEFAULT_DELTA_NEUTRAL_BOOK_SPEC):
            if idx == len(DEFAULT_DELTA_NEUTRAL_BOOK_SPEC) - 1:
                col_v = cap - allocated_cap
            else:
                col_v = _q_usd(cap * weight)
            allocated_cap += col_v
            abs_notional = _q_usd(col_v * lev)
            if side == "short":
                signed_n = -abs_notional
                short_notional_sum += abs_notional
            else:
                signed_n = abs_notional
                long_notional_sum += abs_notional

            prof = VENUE_PROFILES[venue]
            book[venue] = {
                "venue": venue,
                "asset": "BTC",
                "side": side,
                "collateral_usd": col_v,
                "signed_notional_usd": signed_n,
                "entry_price": px,
                "collateral_asset": prof.margin_currency,
                "collateral_haircut_pct": _ZERO,
                "adl_eligible": prof.default_adl_active,
            }

        # Exact delta-neutrality reconciliation (handles odd-cent rounding at arbitrary capital)
        delta_diff = long_notional_sum - short_notional_sum
        if delta_diff != Decimal("0.00"):
            book["deribit"]["signed_notional_usd"] = _q_usd(book["deribit"]["signed_notional_usd"] - delta_diff)

        return book


def _build_7_crisis_definitions() -> Tuple[Dict[str, Any], ...]:
    """Return the 7 mandatory crypto crises with independent per-venue basis, funding, depeg & ADL."""
    return (
        {
            "id": "black_thursday_2020",
            "crisis_month": "2020-03",
            "date": "2020-03-12",
            "name": "Black Thursday COVID Liquidity Crash (2020-03)",
            "btc_shock": Decimal("-0.45"),
            "horizon_hours": Decimal("24"),
            "naive_funding_hourly": Decimal("-0.0025"),
            "naive_slippage_mult": Decimal("10.0"),
            "is_insolvency_event": False,
            "venue_shocks": {
                "hyperliquid": {
                    "global_price_shock_pct": Decimal("-0.45"),
                    "mark_basis_divergence_bp": Decimal("-320"),
                    "index_basis_divergence_bp": Decimal("-110"),
                    "slippage_multiplier": Decimal("10.0"),
                    "funding_rate_hourly": Decimal("-0.0025"),
                    "horizon_hours": Decimal("24"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": True,
                    "adl_clip_fraction": Decimal("1.0"),
                    "post_adl_adverse_move_bp": Decimal("450"),
                },
                "binance": {
                    "global_price_shock_pct": Decimal("-0.45"),
                    "mark_basis_divergence_bp": Decimal("-180"),
                    "index_basis_divergence_bp": Decimal("-40"),
                    "slippage_multiplier": Decimal("8.0"),
                    "funding_rate_hourly": Decimal("-0.0020"),
                    "horizon_hours": Decimal("24"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("450"),
                },
                "bybit": {
                    "global_price_shock_pct": Decimal("-0.45"),
                    "mark_basis_divergence_bp": Decimal("-260"),
                    "index_basis_divergence_bp": Decimal("-75"),
                    "slippage_multiplier": Decimal("9.5"),
                    "funding_rate_hourly": Decimal("-0.0022"),
                    "horizon_hours": Decimal("24"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("450"),
                },
                "okx": {
                    "global_price_shock_pct": Decimal("-0.45"),
                    "mark_basis_divergence_bp": Decimal("90"),
                    "index_basis_divergence_bp": Decimal("-30"),
                    "slippage_multiplier": Decimal("9.0"),
                    "funding_rate_hourly": Decimal("-0.0018"),
                    "horizon_hours": Decimal("24"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("450"),
                },
                "deribit": {
                    "global_price_shock_pct": Decimal("-0.45"),
                    "mark_basis_divergence_bp": Decimal("-380"),
                    "index_basis_divergence_bp": Decimal("-90"),
                    "slippage_multiplier": Decimal("11.0"),
                    "funding_rate_hourly": Decimal("-0.0025"),
                    "horizon_hours": Decimal("24"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("450"),
                },
            },
        },
        {
            "id": "may_2021_liquidation_crash",
            "crisis_month": "2021-05",
            "date": "2021-05-19",
            "name": "May 2021 Leverage Liquidation Crash (2021-05)",
            "btc_shock": Decimal("-0.30"),
            "horizon_hours": Decimal("24"),
            "naive_funding_hourly": Decimal("-0.0015"),
            "naive_slippage_mult": Decimal("7.0"),
            "is_insolvency_event": False,
            "venue_shocks": {
                "hyperliquid": {
                    "global_price_shock_pct": Decimal("-0.30"),
                    "mark_basis_divergence_bp": Decimal("-240"),
                    "index_basis_divergence_bp": Decimal("-80"),
                    "slippage_multiplier": Decimal("7.5"),
                    "funding_rate_hourly": Decimal("-0.0018"),
                    "horizon_hours": Decimal("24"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": True,
                    "adl_clip_fraction": Decimal("1.0"),
                    "post_adl_adverse_move_bp": Decimal("350"),
                },
                "binance": {
                    "global_price_shock_pct": Decimal("-0.30"),
                    "mark_basis_divergence_bp": Decimal("-160"),
                    "index_basis_divergence_bp": Decimal("-35"),
                    "slippage_multiplier": Decimal("6.5"),
                    "funding_rate_hourly": Decimal("-0.0015"),
                    "horizon_hours": Decimal("24"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("350"),
                },
                "bybit": {
                    "global_price_shock_pct": Decimal("-0.30"),
                    "mark_basis_divergence_bp": Decimal("-220"),
                    "index_basis_divergence_bp": Decimal("-60"),
                    "slippage_multiplier": Decimal("7.0"),
                    "funding_rate_hourly": Decimal("-0.0016"),
                    "horizon_hours": Decimal("24"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("350"),
                },
                "okx": {
                    "global_price_shock_pct": Decimal("-0.30"),
                    "mark_basis_divergence_bp": Decimal("110"),
                    "index_basis_divergence_bp": Decimal("-25"),
                    "slippage_multiplier": Decimal("7.0"),
                    "funding_rate_hourly": Decimal("-0.0014"),
                    "horizon_hours": Decimal("24"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("350"),
                },
                "deribit": {
                    "global_price_shock_pct": Decimal("-0.30"),
                    "mark_basis_divergence_bp": Decimal("-250"),
                    "index_basis_divergence_bp": Decimal("-70"),
                    "slippage_multiplier": Decimal("7.5"),
                    "funding_rate_hourly": Decimal("-0.0015"),
                    "horizon_hours": Decimal("24"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("350"),
                },
            },
        },
        {
            "id": "luna_ust_contagion_2022",
            "crisis_month": "2022-05",
            "date": "2022-05-09",
            "name": "Terra/LUNA-UST Collapse & 3AC Contagion (2022-05)",
            "btc_shock": Decimal("-0.35"),
            "horizon_hours": Decimal("48"),
            "naive_funding_hourly": Decimal("-0.0020"),
            "naive_slippage_mult": Decimal("8.5"),
            "is_insolvency_event": False,
            "venue_shocks": {
                "hyperliquid": {
                    "global_price_shock_pct": Decimal("-0.35"),
                    "mark_basis_divergence_bp": Decimal("-210"),
                    "index_basis_divergence_bp": Decimal("-75"),
                    "slippage_multiplier": Decimal("8.5"),
                    "funding_rate_hourly": Decimal("-0.0022"),
                    "horizon_hours": Decimal("48"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": True,
                    "adl_clip_fraction": Decimal("1.0"),
                    "post_adl_adverse_move_bp": Decimal("400"),
                },
                "binance": {
                    "global_price_shock_pct": Decimal("-0.35"),
                    "mark_basis_divergence_bp": Decimal("-140"),
                    "index_basis_divergence_bp": Decimal("-35"),
                    "slippage_multiplier": Decimal("7.5"),
                    "funding_rate_hourly": Decimal("-0.0018"),
                    "horizon_hours": Decimal("48"),
                    "collateral_depeg_pct": Decimal("0.025"),
                    "venue_insolvency_haircut_pct": Decimal("0.05"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("400"),
                },
                "bybit": {
                    "global_price_shock_pct": Decimal("-0.35"),
                    "mark_basis_divergence_bp": Decimal("-220"),
                    "index_basis_divergence_bp": Decimal("-55"),
                    "slippage_multiplier": Decimal("8.5"),
                    "funding_rate_hourly": Decimal("-0.0020"),
                    "horizon_hours": Decimal("48"),
                    "collateral_depeg_pct": Decimal("0.025"),
                    "venue_insolvency_haircut_pct": Decimal("0.05"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("400"),
                },
                "okx": {
                    "global_price_shock_pct": Decimal("-0.35"),
                    "mark_basis_divergence_bp": Decimal("130"),
                    "index_basis_divergence_bp": Decimal("-25"),
                    "slippage_multiplier": Decimal("8.0"),
                    "funding_rate_hourly": Decimal("-0.0018"),
                    "horizon_hours": Decimal("48"),
                    "collateral_depeg_pct": Decimal("0.025"),
                    "venue_insolvency_haircut_pct": Decimal("0.05"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("400"),
                },
                "deribit": {
                    "global_price_shock_pct": Decimal("-0.35"),
                    "mark_basis_divergence_bp": Decimal("-240"),
                    "index_basis_divergence_bp": Decimal("-65"),
                    "slippage_multiplier": Decimal("9.0"),
                    "funding_rate_hourly": Decimal("-0.0020"),
                    "horizon_hours": Decimal("48"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0.05"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("400"),
                },
            },
        },
        {
            "id": "ftx_venue_insolvency_2022",
            "crisis_month": "2022-11",
            "date": "2022-11-08",
            "name": "FTX / Alameda Venue Insolvency & Freeze (2022-11)",
            "btc_shock": Decimal("-0.25"),
            "horizon_hours": Decimal("48"),
            "naive_funding_hourly": Decimal("-0.0018"),
            "naive_slippage_mult": Decimal("8.0"),
            "is_insolvency_event": True,
            "venue_shocks": {
                "hyperliquid": {
                    "global_price_shock_pct": Decimal("-0.25"),
                    "mark_basis_divergence_bp": Decimal("160"),
                    "index_basis_divergence_bp": Decimal("-40"),
                    "slippage_multiplier": Decimal("8.0"),
                    "funding_rate_hourly": Decimal("-0.0020"),
                    "horizon_hours": Decimal("48"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": True,
                    "adl_clip_fraction": Decimal("1.0"),
                    "post_adl_adverse_move_bp": Decimal("400"),
                },
                # Worst-case single-venue counterparty insolvency hits largest CEX (Binance)
                "binance": {
                    "global_price_shock_pct": Decimal("-0.25"),
                    "mark_basis_divergence_bp": Decimal("-280"),
                    "index_basis_divergence_bp": Decimal("-80"),
                    "slippage_multiplier": Decimal("10.0"),
                    "funding_rate_hourly": Decimal("-0.0018"),
                    "horizon_hours": Decimal("48"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0.80"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("400"),
                },
                "bybit": {
                    "global_price_shock_pct": Decimal("-0.25"),
                    "mark_basis_divergence_bp": Decimal("-180"),
                    "index_basis_divergence_bp": Decimal("-45"),
                    "slippage_multiplier": Decimal("8.0"),
                    "funding_rate_hourly": Decimal("-0.0016"),
                    "horizon_hours": Decimal("48"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("400"),
                },
                "okx": {
                    "global_price_shock_pct": Decimal("-0.25"),
                    "mark_basis_divergence_bp": Decimal("120"),
                    "index_basis_divergence_bp": Decimal("-30"),
                    "slippage_multiplier": Decimal("7.5"),
                    "funding_rate_hourly": Decimal("-0.0016"),
                    "horizon_hours": Decimal("48"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("400"),
                },
                "deribit": {
                    "global_price_shock_pct": Decimal("-0.25"),
                    "mark_basis_divergence_bp": Decimal("-200"),
                    "index_basis_divergence_bp": Decimal("-50"),
                    "slippage_multiplier": Decimal("8.0"),
                    "funding_rate_hourly": Decimal("-0.0018"),
                    "horizon_hours": Decimal("48"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("400"),
                },
            },
        },
        {
            "id": "usdc_depeg_2023",
            "crisis_month": "2023-03",
            "date": "2023-03-11",
            "name": "SVB Failure & USDC Collateral Depeg (2023-03)",
            "btc_shock": Decimal("-0.12"),
            "horizon_hours": Decimal("24"),
            "naive_funding_hourly": Decimal("-0.0008"),
            "naive_slippage_mult": Decimal("5.0"),
            "is_insolvency_event": False,
            "venue_shocks": {
                # USDC-margined venues absorb -13% collateral depeg + USDC-quoted perp mark premium
                "hyperliquid": {
                    "global_price_shock_pct": Decimal("-0.12"),
                    "mark_basis_divergence_bp": Decimal("240"),
                    "index_basis_divergence_bp": Decimal("110"),
                    "slippage_multiplier": Decimal("6.0"),
                    "funding_rate_hourly": Decimal("-0.0008"),
                    "horizon_hours": Decimal("24"),
                    "collateral_depeg_pct": Decimal("0.13"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": True,
                    "adl_clip_fraction": Decimal("1.0"),
                    "post_adl_adverse_move_bp": Decimal("300"),
                },
                "binance": {
                    "global_price_shock_pct": Decimal("-0.12"),
                    "mark_basis_divergence_bp": Decimal("-110"),
                    "index_basis_divergence_bp": Decimal("-30"),
                    "slippage_multiplier": Decimal("5.0"),
                    "funding_rate_hourly": Decimal("-0.0007"),
                    "horizon_hours": Decimal("24"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("300"),
                },
                "bybit": {
                    "global_price_shock_pct": Decimal("-0.12"),
                    "mark_basis_divergence_bp": Decimal("-140"),
                    "index_basis_divergence_bp": Decimal("-40"),
                    "slippage_multiplier": Decimal("5.5"),
                    "funding_rate_hourly": Decimal("-0.0008"),
                    "horizon_hours": Decimal("24"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("300"),
                },
                "okx": {
                    "global_price_shock_pct": Decimal("-0.12"),
                    "mark_basis_divergence_bp": Decimal("95"),
                    "index_basis_divergence_bp": Decimal("-25"),
                    "slippage_multiplier": Decimal("5.0"),
                    "funding_rate_hourly": Decimal("-0.0007"),
                    "horizon_hours": Decimal("24"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("300"),
                },
                "deribit": {
                    "global_price_shock_pct": Decimal("-0.12"),
                    "mark_basis_divergence_bp": Decimal("-180"),
                    "index_basis_divergence_bp": Decimal("90"),
                    "slippage_multiplier": Decimal("6.0"),
                    "funding_rate_hourly": Decimal("-0.0008"),
                    "horizon_hours": Decimal("24"),
                    "collateral_depeg_pct": Decimal("0.13"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("300"),
                },
            },
        },
        {
            "id": "yen_carry_shock_2024",
            "crisis_month": "2024-08",
            "date": "2024-08-05",
            "name": "BoJ Yen Carry Unwind Flash Crash (2024-08)",
            "btc_shock": Decimal("-0.18"),
            "horizon_hours": Decimal("24"),
            "naive_funding_hourly": Decimal("-0.0010"),
            "naive_slippage_mult": Decimal("6.0"),
            "is_insolvency_event": False,
            "venue_shocks": {
                "hyperliquid": {
                    "global_price_shock_pct": Decimal("-0.18"),
                    "mark_basis_divergence_bp": Decimal("-160"),
                    "index_basis_divergence_bp": Decimal("-50"),
                    "slippage_multiplier": Decimal("6.5"),
                    "funding_rate_hourly": Decimal("-0.0014"),
                    "horizon_hours": Decimal("24"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("250"),
                },
                "binance": {
                    "global_price_shock_pct": Decimal("-0.18"),
                    "mark_basis_divergence_bp": Decimal("-105"),
                    "index_basis_divergence_bp": Decimal("-25"),
                    "slippage_multiplier": Decimal("5.5"),
                    "funding_rate_hourly": Decimal("-0.0010"),
                    "horizon_hours": Decimal("24"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("250"),
                },
                "bybit": {
                    "global_price_shock_pct": Decimal("-0.18"),
                    "mark_basis_divergence_bp": Decimal("-155"),
                    "index_basis_divergence_bp": Decimal("-40"),
                    "slippage_multiplier": Decimal("6.0"),
                    "funding_rate_hourly": Decimal("-0.0011"),
                    "horizon_hours": Decimal("24"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("250"),
                },
                "okx": {
                    "global_price_shock_pct": Decimal("-0.18"),
                    "mark_basis_divergence_bp": Decimal("95"),
                    "index_basis_divergence_bp": Decimal("-20"),
                    "slippage_multiplier": Decimal("6.0"),
                    "funding_rate_hourly": Decimal("-0.0010"),
                    "horizon_hours": Decimal("24"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("250"),
                },
                "deribit": {
                    "global_price_shock_pct": Decimal("-0.18"),
                    "mark_basis_divergence_bp": Decimal("-175"),
                    "index_basis_divergence_bp": Decimal("-45"),
                    "slippage_multiplier": Decimal("6.5"),
                    "funding_rate_hourly": Decimal("-0.0012"),
                    "horizon_hours": Decimal("24"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("250"),
                },
            },
        },
        {
            "id": "hl_adl_cascade_2025",
            "crisis_month": "2025-10",
            "date": "2025-10-10",
            "name": "Hyperliquid Thin-Book / HLP ADL Cascade (2025-10)",
            "btc_shock": Decimal("-0.22"),
            "horizon_hours": Decimal("18"),
            "naive_funding_hourly": Decimal("-0.0030"),
            "naive_slippage_mult": Decimal("12.0"),
            "is_insolvency_event": False,
            "venue_shocks": {
                # HL thin-book cascade: +380 bp squeeze basis, 18 hourly funding prints (-0.40%/h,
                # below observed 0.50%/h HL max in GROUND_TRUTH §1.1), 15% non-cash collateral LTV
                # stress haircut, 12x slippage, and active HLP ADL queue stranding CEX hedges.
                "hyperliquid": {
                    "global_price_shock_pct": Decimal("-0.22"),
                    "mark_basis_divergence_bp": Decimal("380"),
                    "index_basis_divergence_bp": Decimal("-95"),
                    "slippage_multiplier": Decimal("12.0"),
                    "funding_rate_hourly": Decimal("-0.0040"),
                    "horizon_hours": Decimal("18"),
                    "collateral_depeg_pct": Decimal("0.15"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": True,
                    "adl_clip_fraction": Decimal("1.0"),
                    "post_adl_adverse_move_bp": Decimal("500"),
                },
                "binance": {
                    "global_price_shock_pct": Decimal("-0.22"),
                    "mark_basis_divergence_bp": Decimal("-120"),
                    "index_basis_divergence_bp": Decimal("-35"),
                    "slippage_multiplier": Decimal("7.0"),
                    "funding_rate_hourly": Decimal("-0.0012"),
                    "horizon_hours": Decimal("18"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("500"),
                },
                "bybit": {
                    "global_price_shock_pct": Decimal("-0.22"),
                    "mark_basis_divergence_bp": Decimal("-160"),
                    "index_basis_divergence_bp": Decimal("-45"),
                    "slippage_multiplier": Decimal("7.5"),
                    "funding_rate_hourly": Decimal("-0.0014"),
                    "horizon_hours": Decimal("18"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("500"),
                },
                "okx": {
                    "global_price_shock_pct": Decimal("-0.22"),
                    "mark_basis_divergence_bp": Decimal("140"),
                    "index_basis_divergence_bp": Decimal("-30"),
                    "slippage_multiplier": Decimal("7.0"),
                    "funding_rate_hourly": Decimal("-0.0012"),
                    "horizon_hours": Decimal("18"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("500"),
                },
                "deribit": {
                    "global_price_shock_pct": Decimal("-0.22"),
                    "mark_basis_divergence_bp": Decimal("-190"),
                    "index_basis_divergence_bp": Decimal("-55"),
                    "slippage_multiplier": Decimal("8.0"),
                    "funding_rate_hourly": Decimal("-0.0015"),
                    "horizon_hours": Decimal("18"),
                    "collateral_depeg_pct": Decimal("0"),
                    "venue_insolvency_haircut_pct": Decimal("0"),
                    "adl_queue_active": False,
                    "post_adl_adverse_move_bp": Decimal("500"),
                },
            },
        },
    )


CRISIS_7_SCENARIOS: Tuple[Dict[str, Any], ...] = _build_7_crisis_definitions()


def _evaluate_single_price_naive_crisis(
    book: Mapping[str, Mapping[str, Any]],
    crisis: Mapping[str, Any],
) -> Dict[str, Any]:
    """Run the naive single-price, pooled-equity, flat-5%-MMR, zero-ADL stress model for contrast."""
    parsed = _parse_venue_states(book)
    btc_shock = _to_decimal(crisis["btc_shock"], "btc_shock")
    horizon_h = _to_decimal(crisis["horizon_hours"], "horizon_hours")
    f_hourly = _to_decimal(crisis["naive_funding_hourly"], "naive_funding_hourly")
    slip_mult = _to_decimal(crisis["naive_slippage_mult"], "naive_slippage_mult")

    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.rounding = ROUND_HALF_UP

        total_equity = sum((st.collateral_usd for st in parsed), Decimal("0.00"))
        total_signed_notional = sum((st.signed_notional_usd for st in parsed), Decimal("0.00"))
        total_gross_before = sum((abs(st.signed_notional_usd) for st in parsed), Decimal("0.00"))

        # Single global price across ALL venues -> exact cancellation on delta-neutral book!
        global_price_pnl = _q_usd(total_signed_notional * btc_shock)
        # Single global funding rate -> also cancels on delta-neutral book!
        global_funding_pnl = _q_usd(-total_signed_notional * f_hourly * horizon_h)
        gross_after = _q_usd(total_gross_before * max(_ZERO, _ONE + btc_shock))

        # Flat un-tiered 5% MMR pooled globally (ignores notional brackets & venue segregation!)
        flat_mm_usd = _q_usd(gross_after * DEFAULT_NAIVE_FLAT_MMR)
        flat_im_usd = _q_usd(gross_after * DEFAULT_NAIVE_FLAT_IMR)

        # Pooled equity only recognizes explicit collateral depeg / counterparty insolvency on affected share
        venue_shocks = crisis["venue_shocks"]
        pooled_haircut = Decimal("0.00")
        pooled_insolvency = Decimal("0.00")
        for st in parsed:
            sh = venue_shocks[st.venue]
            depeg = _to_decimal(sh.get("collateral_depeg_pct", _ZERO), "depeg")
            insolv = _to_decimal(sh.get("venue_insolvency_haircut_pct", _ZERO), "insolv")
            h_v = _q_usd(st.collateral_usd * depeg)
            i_v = _q_usd((st.collateral_usd - h_v) * insolv)
            pooled_haircut += h_v
            pooled_insolvency += i_v

        eq_pre_liq = total_equity + global_price_pnl + global_funding_pnl - pooled_haircut - pooled_insolvency
        liquidated = bool(gross_after > _ZERO and (eq_pre_liq <= flat_mm_usd or eq_pre_liq <= _ZERO))
        # Base 10 bp * slip_mult if pooled liquidation triggers
        forced_liq_loss = _q_usd(gross_after * (Decimal("10") * slip_mult / _BP_DIVISOR)) if liquidated else Decimal("0.00")
        eq_after = eq_pre_liq - forced_liq_loss
        total_pnl = eq_after - total_equity
        total_pnl_pct = _q_rate(total_pnl / total_equity) if total_equity > _ZERO else _q_rate(_ZERO)
        survived = bool((not liquidated) and eq_after > _ZERO)

        return {
            "model": "single_price_naive",
            "equity_before_usd": _f_safe(total_equity),
            "equity_before_usd_exact": str(total_equity),
            "equity_after_usd": _f_safe(eq_after),
            "equity_after_usd_exact": str(eq_after),
            "total_pnl_usd": _f_safe(total_pnl),
            "total_pnl_usd_exact": str(total_pnl),
            "total_pnl_pct": _f_safe(total_pnl_pct),
            "global_price_pnl_usd": _f_safe(global_price_pnl),
            "global_funding_pnl_usd": _f_safe(global_funding_pnl),
            "collateral_haircut_usd": _f_safe(pooled_haircut),
            "insolvency_loss_usd": _f_safe(pooled_insolvency),
            "forced_liquidation_loss_usd": _f_safe(forced_liq_loss),
            "flat_mmr_used": _f_safe(DEFAULT_NAIVE_FLAT_MMR),
            "flat_maintenance_margin_usd": _f_safe(flat_mm_usd),
            "flat_maintenance_margin_usd_exact": str(flat_mm_usd),
            "flat_initial_margin_usd": _f_safe(flat_im_usd),
            "liquidated": liquidated,
            "adl_triggered": False,
            "adl_unhedged_loss_usd": 0.0,
            "survived": survived,
        }


# ---------------------------------------------------------------------------
# 7. Exact Safe Per-Venue Leverage Ceiling Solver (Decimal Bisection)
# ---------------------------------------------------------------------------

def _is_book_safe_across_crises(
    starting_capital_usd: Decimal,
    leverage: Decimal,
    crises: Sequence[Mapping[str, Any]],
    *,
    adl_watch: Decimal = ADL_WATCH,
    adl_high: Decimal = ADL_HIGH,
    margin_fit_cap: Decimal = MARGIN_MAX_UTIL,
) -> bool:
    """Return True iff the multi-venue delta-neutral book at ``leverage`` satisfies:

    1. Initial-margin feasibility at t=0: ``IM_v(L * C_v) <= margin_fit_cap * C_v`` on every venue.
    2. Zero venue-local liquidations and zero secondary liquidations across every crisis.
    3. Zero HIGH-band ADL triggers (``adl_index < adl_high``) across every crisis.
    4. Strictly positive post-crisis equity on every venue.
    """
    book = build_default_delta_neutral_book(starting_capital_usd, venue_leverage=leverage)
    # 1. Check initial-margin bracket feasibility on every venue
    for venue, st in book.items():
        m0 = compute_tiered_margin_requirement_decimal(venue, abs(st["signed_notional_usd"]))
        if m0.initial_margin_usd > _q_usd(st["collateral_usd"] * margin_fit_cap):
            return False

    # 2. Check all target crises
    for crisis in crises:
        res = evaluate_venue_local_liquidation_step(
            book,
            crisis["venue_shocks"],
            adl_watch=adl_watch,
            adl_high=adl_high,
        )
        if res["any_venue_liquidated"] or res["any_secondary_liquidation"] or res["any_adl_triggered"]:
            return False
        if Decimal(res["equity_after_usd_exact"]) <= _ZERO:
            return False
        for v_rep in res["venues"].values():
            if Decimal(v_rep["equity_after_usd_exact"]) <= _ZERO:
                return False
    return True


def find_safe_max_venue_leverage(
    starting_capital_usd: DecimalLike,
    *,
    crises: Optional[Sequence[Mapping[str, Any]]] = None,
    adl_watch: DecimalLike = ADL_WATCH,
    adl_high: DecimalLike = ADL_HIGH,
    margin_fit_cap: DecimalLike = MARGIN_MAX_UTIL,
    live: bool = False,
) -> Decimal:
    """Find the exact maximum per-venue leverage (0.01x precision, conservative floor)
    that survives all specified independent-price + margin-bracket + ADL crises."""
    _reject_live_execution(live)
    cap = _q_usd(_require_positive(starting_capital_usd, "starting_capital_usd"))
    watch_d = _require_positive(adl_watch, "adl_watch")
    high_d = _require_positive(adl_high, "adl_high")
    mf_d = _require_unit_interval(margin_fit_cap, "margin_fit_cap", allow_zero=False, allow_one=True)
    target_crises = CRISIS_7_SCENARIOS if crises is None else crises

    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.rounding = ROUND_HALF_UP

        if not _is_book_safe_across_crises(cap, _ZERO, target_crises, adl_watch=watch_d, adl_high=high_d, margin_fit_cap=mf_d):
            return Decimal("0.00")

        lo = Decimal("0.00")
        hi = MAX_LEVERAGE_SEARCH_CAP
        if _is_book_safe_across_crises(cap, hi, target_crises, adl_watch=watch_d, adl_high=high_d, margin_fit_cap=mf_d):
            return hi

        # Exact bracketed bisection to < 0.0005x tolerance, then conservative 0.01x floor
        for _ in range(16):
            mid = (lo + hi) / Decimal("2")
            if _is_book_safe_across_crises(cap, mid, target_crises, adl_watch=watch_d, adl_high=high_d, margin_fit_cap=mf_d):
                lo = mid
            else:
                hi = mid

        candidate = lo.quantize(_LEV_STEP, rounding=ROUND_DOWN)
        # Step down conservatively if quantization boundary sits right on threshold
        while candidate > _ZERO and not _is_book_safe_across_crises(
            cap, candidate, target_crises, adl_watch=watch_d, adl_high=high_d, margin_fit_cap=mf_d
        ):
            candidate -= _LEV_STEP
        # Step up one notch if rounding down left an exact safe 0.01x increment unused
        while (candidate + _LEV_STEP) <= MAX_LEVERAGE_SEARCH_CAP and _is_book_safe_across_crises(
            cap, candidate + _LEV_STEP, target_crises, adl_watch=watch_d, adl_high=high_d, margin_fit_cap=mf_d
        ):
            candidate += _LEV_STEP

        return candidate


# ---------------------------------------------------------------------------
# 8. Core Pure Function #3: 7-Crisis Single-vs-Independent Simulation
# ---------------------------------------------------------------------------

def _run_aum_tier_snapshot(
    aum_usd: Decimal,
    venue_leverage: Decimal,
    adl_watch: Decimal,
    adl_high: Decimal,
) -> Dict[str, Any]:
    """Run 7-crisis single-vs-independent stress + exact safe leverage solver for one AUM tier."""
    book = build_default_delta_neutral_book(aum_usd, venue_leverage=venue_leverage)
    # Weighted initial bracket MMR/IMR at this AUM tier
    gross_0 = Decimal("0.00")
    mm_0 = Decimal("0.00")
    im_0 = Decimal("0.00")
    venue_brackets_at_tier: Dict[str, Dict[str, Any]] = {}
    for v in sorted(book.keys()):
        n_v = abs(book[v]["signed_notional_usd"])
        m_v = compute_tiered_margin_requirement_decimal(v, n_v)
        gross_0 += n_v
        mm_0 += m_v.maintenance_margin_usd
        im_0 += m_v.initial_margin_usd
        venue_brackets_at_tier[v] = {
            "notional_usd": _f_safe(n_v),
            "active_tier": m_v.active_tier,
            "active_tier_label": m_v.active_tier_label,
            "effective_mmr": _f_safe(m_v.effective_mmr),
            "effective_imr": _f_safe(m_v.effective_imr),
            "effective_max_leverage": _f_safe(m_v.effective_max_leverage),
        }

    eff_port_mmr = _q_rate(mm_0 / gross_0) if gross_0 > _ZERO else _q_rate(_ZERO)
    eff_port_imr = _q_rate(im_0 / gross_0) if gross_0 > _ZERO else _q_rate(_ZERO)

    naive_survived = 0
    indep_survived = 0
    naive_worst_pnl_pct = Decimal("0.000000")
    indep_worst_pnl_pct = Decimal("0.000000")
    hidden_liq_crises: List[str] = []
    adl_crises: List[str] = []
    max_naked_delta = Decimal("0.00")
    max_hidden_loss_gap = Decimal("0.00")

    for crisis in CRISIS_7_SCENARIOS:
        cid = crisis["id"]
        naive = _evaluate_single_price_naive_crisis(book, crisis)
        indep = evaluate_venue_local_liquidation_step(
            book,
            crisis["venue_shocks"],
            adl_watch=adl_watch,
            adl_high=adl_high,
        )
        if naive["survived"]:
            naive_survived += 1
        if indep["book_survived"]:
            indep_survived += 1

        n_pct = _to_decimal(naive["total_pnl_pct"], "naive_pnl_pct")
        i_pct = Decimal(indep["total_pnl_pct_exact"])
        if n_pct < naive_worst_pnl_pct:
            naive_worst_pnl_pct = n_pct
        if i_pct < indep_worst_pnl_pct:
            indep_worst_pnl_pct = i_pct

        if (not naive["liquidated"]) and (indep["any_venue_liquidated"] or indep["any_secondary_liquidation"]):
            hidden_liq_crises.append(cid)
        if indep["any_adl_triggered"]:
            adl_crises.append(cid)

        naked_abs = abs(Decimal(indep["naked_residual_delta_usd_exact"]))
        if naked_abs > max_naked_delta:
            max_naked_delta = naked_abs

        gap = Decimal(indep["total_pnl_usd_exact"]) - Decimal(naive["total_pnl_usd_exact"])
        if gap < max_hidden_loss_gap:
            max_hidden_loss_gap = gap

    # Exact safe leverage ceilings across all 7 crises, 6 non-insolvency crises, and per crisis
    market_6 = [c for c in CRISIS_7_SCENARIOS if not c["is_insolvency_event"]]
    safe_all_7 = find_safe_max_venue_leverage(aum_usd, crises=CRISIS_7_SCENARIOS, adl_watch=adl_watch, adl_high=adl_high)
    safe_market_6 = find_safe_max_venue_leverage(aum_usd, crises=market_6, adl_watch=adl_watch, adl_high=adl_high)

    safe_by_crisis: Dict[str, float] = {}
    safe_by_crisis_dec: Dict[str, Decimal] = {}
    for crisis in CRISIS_7_SCENARIOS:
        c_safe = find_safe_max_venue_leverage(aum_usd, crises=(crisis,), adl_watch=adl_watch, adl_high=adl_high)
        safe_by_crisis[crisis["id"]] = _f_safe(c_safe)
        safe_by_crisis_dec[crisis["id"]] = c_safe

    binding_all_7 = min(safe_by_crisis_dec.items(), key=lambda kv: (kv[1], kv[0]))[0]
    binding_market_6 = min(
        ((c["id"], safe_by_crisis_dec[c["id"]]) for c in market_6),
        key=lambda kv: (kv[1], kv[0]),
    )[0]

    return {
        "aum_usd": _f_safe(aum_usd),
        "aum_usd_exact": str(aum_usd),
        "tested_venue_leverage": _f_safe(venue_leverage),
        "initial_gross_notional_usd": _f_safe(gross_0),
        "initial_gross_notional_usd_exact": str(gross_0),
        "effective_portfolio_mmr": _f_safe(eff_port_mmr),
        "effective_portfolio_mmr_exact": str(eff_port_mmr),
        "effective_portfolio_imr": _f_safe(eff_port_imr),
        "effective_portfolio_imr_exact": str(eff_port_imr),
        "venue_brackets": venue_brackets_at_tier,
        "naive_crises_survived": naive_survived,
        "independent_crises_survived": indep_survived,
        "naive_worst_pnl_pct": _f_safe(naive_worst_pnl_pct),
        "independent_worst_pnl_pct": _f_safe(indep_worst_pnl_pct),
        "crises_with_hidden_liquidations": hidden_liq_crises,
        "n_crises_with_hidden_liquidations": len(hidden_liq_crises),
        "crises_with_adl_triggers": adl_crises,
        "n_crises_with_adl_triggers": len(adl_crises),
        "max_naked_residual_delta_usd": _f_safe(max_naked_delta),
        "max_naked_residual_delta_usd_exact": str(max_naked_delta),
        "max_hidden_loss_gap_usd": _f_safe(max_hidden_loss_gap),
        "max_hidden_loss_gap_usd_exact": str(max_hidden_loss_gap),
        "safe_max_venue_leverage": _f_safe(safe_all_7),
        "safe_max_venue_leverage_exact": str(safe_all_7),
        "safe_max_venue_leverage_market_6_crises": _f_safe(safe_market_6),
        "safe_max_venue_leverage_market_6_crises_exact": str(safe_market_6),
        "binding_crisis_all_7": binding_all_7,
        "binding_crisis_market_6": binding_market_6,
        "safe_max_leverage_by_crisis": safe_by_crisis,
    }


def simulate_independent_price_7_crises(
    starting_capital_usd: DecimalLike = 200_000.0,
    *,
    venue_leverage: DecimalLike = DEFAULT_VENUE_LEVERAGE,
    aum_tiers_usd: Sequence[DecimalLike] = DEFAULT_AUM_LADDER_USD,
    adl_watch: DecimalLike = ADL_WATCH,
    adl_high: DecimalLike = ADL_HIGH,
    include_aum_ladder: bool = True,
    live: bool = False,
) -> Dict[str, Any]:
    """Run BOTH Single-Price Naive Stress and Independent-Price + Margin-Bracket + ADL Stress
    across all 7 mandatory crypto crises (2020-03 through 2025-10) and the AUM ladder.

    Exposes hidden venue-local liquidations, bracket-MM escalation, collateral depeg asymmetry,
    and Hyperliquid ADL stranded-hedge tail losses missed by single-price models, and computes
    exact ``safe_max_venue_leverage`` ceilings at every AUM tier.
    """
    _reject_live_execution(live)
    cap = _q_usd(_require_positive(starting_capital_usd, "starting_capital_usd"))
    lev = _require_positive(venue_leverage, "venue_leverage")
    watch_d = _require_positive(adl_watch, "adl_watch")
    high_d = _require_positive(adl_high, "adl_high")
    if high_d < watch_d:
        raise ValueError(f"adl_high ({high_d}) must be >= adl_watch ({watch_d})")
    if not isinstance(include_aum_ladder, bool):
        raise TypeError(f"include_aum_ladder must be bool, got {type(include_aum_ladder).__name__}")

    parsed_tiers: List[Decimal] = []
    for idx, t in enumerate(aum_tiers_usd):
        parsed_tiers.append(_q_usd(_require_positive(t, f"aum_tiers_usd[{idx}]")))
    if include_aum_ladder and not parsed_tiers:
        raise ValueError("aum_tiers_usd must be non-empty when include_aum_ladder=True")

    book = build_default_delta_neutral_book(cap, venue_leverage=lev)

    crisis_comparisons: Dict[str, Dict[str, Any]] = {}
    naive_survived_count = 0
    indep_survived_count = 0
    hidden_liquidation_crises: List[str] = []
    adl_triggered_crises: List[str] = []
    all_conservation_exact = True

    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.rounding = ROUND_HALF_UP

        for crisis in CRISIS_7_SCENARIOS:
            cid = crisis["id"]
            naive = _evaluate_single_price_naive_crisis(book, crisis)
            indep = evaluate_venue_local_liquidation_step(
                book,
                crisis["venue_shocks"],
                adl_watch=watch_d,
                adl_high=high_d,
            )

            if naive["survived"]:
                naive_survived_count += 1
            if indep["book_survived"]:
                indep_survived_count += 1
            if not indep["conservation_check"]["exact"]:
                all_conservation_exact = False

            naive_pnl_d = Decimal(naive["total_pnl_usd_exact"])
            indep_pnl_d = Decimal(indep["total_pnl_usd_exact"])
            hidden_gap_usd = indep_pnl_d - naive_pnl_d
            hidden_gap_pct = _q_rate(hidden_gap_usd / cap)
            tiered_mm_increase_usd = (
                Decimal(indep["total_maintenance_margin_usd_exact"])
                - Decimal(naive["flat_maintenance_margin_usd_exact"])
            )

            hidden_local_liq = bool(
                (not naive["liquidated"])
                and (indep["any_venue_liquidated"] or indep["any_secondary_liquidation"])
            )
            if hidden_local_liq:
                hidden_liquidation_crises.append(cid)
            if indep["any_adl_triggered"]:
                adl_triggered_crises.append(cid)

            missed_by_naive = bool(
                hidden_local_liq
                or indep["any_adl_triggered"]
                or hidden_gap_pct <= Decimal("-0.05")
            )

            crisis_comparisons[cid] = {
                "scenario_id": cid,
                "crisis_month": crisis["crisis_month"],
                "date": crisis["date"],
                "name": crisis["name"],
                "btc_shock_pct": _f_safe(crisis["btc_shock"]),
                "is_insolvency_event": bool(crisis["is_insolvency_event"]),
                "single_price_naive": naive,
                "independent_price_stress": indep,
                "blind_spot_delta": {
                    "hidden_pnl_gap_usd": _f_safe(hidden_gap_usd),
                    "hidden_pnl_gap_usd_exact": str(hidden_gap_usd),
                    "hidden_pnl_gap_pct": _f_safe(hidden_gap_pct),
                    "hidden_local_liquidation_detected": hidden_local_liq,
                    "hidden_liquidated_venues": list(indep["liquidated_venues"]),
                    "secondary_liquidation_venues": list(indep["secondary_liquidation_venues"]),
                    "adl_triggered_venues": list(indep["adl_triggered_venues"]),
                    "stranded_venues": list(indep["stranded_venues"]),
                    "naked_residual_delta_usd": indep["naked_residual_delta_usd"],
                    "adl_unhedged_tail_loss_usd": indep["adl_unhedged_loss_usd"],
                    "tiered_mm_increase_usd": _f_safe(tiered_mm_increase_usd),
                    "tiered_mm_increase_usd_exact": str(tiered_mm_increase_usd),
                    "missed_by_naive_model": missed_by_naive,
                },
            }

        market_6 = [c for c in CRISIS_7_SCENARIOS if not c["is_insolvency_event"]]
        safe_all_7 = find_safe_max_venue_leverage(cap, crises=CRISIS_7_SCENARIOS, adl_watch=watch_d, adl_high=high_d)
        safe_market_6 = find_safe_max_venue_leverage(cap, crises=market_6, adl_watch=watch_d, adl_high=high_d)

        aum_ladder: List[Dict[str, Any]] = []
        if include_aum_ladder:
            for tier_aum in parsed_tiers:
                aum_ladder.append(_run_aum_tier_snapshot(tier_aum, lev, watch_d, high_d))

    report: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "bracket_schedule_verified": BRACKET_SCHEDULE_VERIFIED,
        "provenance_tier": PROVENANCE_TIER,
        "is_live_data": False,
        "starting_capital_usd": _f_safe(cap),
        "starting_capital_usd_exact": str(cap),
        "tested_venue_leverage": _f_safe(lev),
        "mandatory_crises_count": len(CRISIS_7_SCENARIOS),
        "mandatory_crisis_ids": list(MANDATORY_7_CRISIS_IDS),
        "naive_crises_survived": naive_survived_count,
        "independent_crises_survived": indep_survived_count,
        "hidden_liquidation_crises": hidden_liquidation_crises,
        "adl_triggered_crises": adl_triggered_crises,
        "safe_max_venue_leverage": _f_safe(safe_all_7),
        "safe_max_venue_leverage_exact": str(safe_all_7),
        "safe_max_venue_leverage_market_6_crises": _f_safe(safe_market_6),
        "safe_max_venue_leverage_market_6_crises_exact": str(safe_market_6),
        "all_conservation_exact": all_conservation_exact,
        "crises": crisis_comparisons,
        "aum_ladder": aum_ladder,
    }
    report["deterministic_sha256"] = _canonical_sha256(report)
    return report


# ---------------------------------------------------------------------------
# 9. Core Pure Function #4: Institutional Executive Stress Summary Dossier
# ---------------------------------------------------------------------------

def build_venue_liquidation_stress_summary(
    starting_capital_usd: DecimalLike = 200_000.0,
    *,
    venue_leverage: DecimalLike = DEFAULT_VENUE_LEVERAGE,
    aum_tiers_usd: Sequence[DecimalLike] = DEFAULT_AUM_LADDER_USD,
    adl_watch: DecimalLike = ADL_WATCH,
    adl_high: DecimalLike = ADL_HIGH,
    live: bool = False,
) -> Dict[str, Any]:
    """Build the full institutional Multi-Venue Liquidation, Margin-Bracket & ADL Stress Dossier.

    Combines:
      - Full 5-venue x 5-tier stepped margin-bracket schedule reference table.
      - Side-by-side 7-crisis Single-Price Naive vs Independent-Price + Bracket + ADL replay.
      - Complete AUM scaling ladder (``$200k -> $1M -> $10M -> $50M``) with exact
        ``safe_max_venue_leverage`` ceilings and binding crisis attribution.
      - Strict RFC-8259 JSON compliance, exact ``Decimal`` conservation audit, and
        tamper-evident 64-hex ``deterministic_sha256``.
    """
    _reject_live_execution(live)
    sim = simulate_independent_price_7_crises(
        starting_capital_usd=starting_capital_usd,
        venue_leverage=venue_leverage,
        aum_tiers_usd=aum_tiers_usd,
        adl_watch=adl_watch,
        adl_high=adl_high,
        include_aum_ladder=True,
        live=live,
    )

    # Venue bracket reference table across canonical probe notionals
    probe_notionals = (
        Decimal("200000.00"),
        Decimal("1000000.00"),
        Decimal("10000000.00"),
        Decimal("50000000.00"),
    )
    venue_bracket_matrix: Dict[str, Dict[str, Any]] = {}
    for v in SUPPORTED_VENUES:
        prof = VENUE_PROFILES[v]
        tier_probes = []
        for n_probe in probe_notionals:
            req = compute_tiered_margin_requirement(v, n_probe)
            tier_probes.append({
                "notional_usd": req["notional_usd"],
                "active_tier": req["active_tier"],
                "active_tier_label": req["active_tier_label"],
                "effective_mmr": req["effective_mmr"],
                "effective_imr": req["effective_imr"],
                "effective_max_leverage": req["effective_max_leverage"],
                "maintenance_margin_usd": req["maintenance_margin_usd"],
                "initial_margin_usd": req["initial_margin_usd"],
            })
        venue_bracket_matrix[v] = {
            "venue": v,
            "label": prof.label,
            "margin_currency": prof.margin_currency,
            "funding_interval_h": prof.funding_interval_h,
            "taker_bp": _f_safe(prof.taker_bp),
            "maker_bp": _f_safe(prof.maker_bp),
            "liquidation_fee_bp": _f_safe(prof.liquidation_fee_bp),
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "bracket_schedule_verified": BRACKET_SCHEDULE_VERIFIED,
            "notional_probes": tier_probes,
        }

    ladder = sim["aum_ladder"]
    safe_leverage_ladder = {
        row["aum_usd_exact"]: {
            "aum_usd": row["aum_usd"],
            "safe_max_venue_leverage": row["safe_max_venue_leverage"],
            "safe_max_venue_leverage_market_6_crises": row["safe_max_venue_leverage_market_6_crises"],
            "effective_portfolio_mmr": row["effective_portfolio_mmr"],
            "binding_crisis_all_7": row["binding_crisis_all_7"],
            "binding_crisis_market_6": row["binding_crisis_market_6"],
            "n_crises_with_hidden_liquidations": row["n_crises_with_hidden_liquidations"],
            "n_crises_with_adl_triggers": row["n_crises_with_adl_triggers"],
        }
        for row in ladder
    }

    worst_crisis_id, worst_crisis_rec = min(
        sim["crises"].items(),
        key=lambda kv: (Decimal(kv[1]["independent_price_stress"]["total_pnl_usd_exact"]), kv[0]),
    )
    total_hidden_liq_count = sum(row["n_crises_with_hidden_liquidations"] for row in ladder)
    total_adl_trigger_count = sum(row["n_crises_with_adl_triggers"] for row in ladder)

    summary: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "engine_id": "wave16a_venue_local_liquidation_stress",
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "bracket_schedule_verified": BRACKET_SCHEDULE_VERIFIED,
        "provenance_tier": PROVENANCE_TIER,
        "is_live_data": False,
        "adl_formula_verified": ADL_FORMULA_VERIFIED,
        "adl_thresholds": {
            "watch": _f_safe(ADL_WATCH),
            "high": _f_safe(ADL_HIGH),
        },
        "starting_capital_usd": sim["starting_capital_usd"],
        "starting_capital_usd_exact": sim["starting_capital_usd_exact"],
        "tested_venue_leverage": sim["tested_venue_leverage"],
        "headline_metrics": {
            "mandatory_crises_covered": len(MANDATORY_7_CRISIS_IDS),
            "baseline_naive_crises_survived": sim["naive_crises_survived"],
            "baseline_independent_crises_survived": sim["independent_crises_survived"],
            "baseline_hidden_liquidation_crises": sim["hidden_liquidation_crises"],
            "baseline_adl_triggered_crises": sim["adl_triggered_crises"],
            "baseline_worst_crisis": worst_crisis_id,
            "baseline_worst_independent_pnl_pct": worst_crisis_rec["independent_price_stress"]["total_pnl_pct"],
            "baseline_worst_naive_pnl_pct": worst_crisis_rec["single_price_naive"]["total_pnl_pct"],
            "aum_200k_safe_max_venue_leverage": ladder[0]["safe_max_venue_leverage"] if ladder else sim["safe_max_venue_leverage"],
            "aum_top_tier_safe_max_venue_leverage": ladder[-1]["safe_max_venue_leverage"] if ladder else sim["safe_max_venue_leverage"],
            "aum_200k_safe_max_venue_leverage_market_6": ladder[0]["safe_max_venue_leverage_market_6_crises"] if ladder else sim["safe_max_venue_leverage_market_6_crises"],
            "aum_top_tier_safe_max_venue_leverage_market_6": ladder[-1]["safe_max_venue_leverage_market_6_crises"] if ladder else sim["safe_max_venue_leverage_market_6_crises"],
            "total_hidden_liquidation_events_across_ladder": total_hidden_liq_count,
            "total_adl_trigger_events_across_ladder": total_adl_trigger_count,
            "all_conservation_exact": sim["all_conservation_exact"],
        },
        "safe_leverage_by_aum_tier": safe_leverage_ladder,
        "venue_margin_brackets": venue_bracket_matrix,
        "baseline_7_crisis_report": sim,
    }
    summary["deterministic_sha256"] = _canonical_sha256(summary)
    return summary
