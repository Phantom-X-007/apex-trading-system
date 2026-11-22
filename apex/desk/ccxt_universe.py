"""Universal CCXT 100+ exchange discovery, MultiVenueAdapter spine, offline simulator, and read-only wallet aggregator.

Why this module exists:
- Scaling APEX safely across CCXT's 100+ spot, perp, and futures venues requires dynamic offline capability
  inspection, uniform client order ID sanitization, durable pre-send journaling, lookup-before-resend
  reconciliation, per-venue rate-limit isolation, and strict zero-withdrawal / paper-only safety gates.
- Full architectural blueprint, crash/disconnect state transitions, concurrency failure modes, and
  wallet aggregation math spec live in `docs/pending/CCXT_100_VENUE_ARCHITECTURE.md` (per `docs/GROUND_TRUTH.md`
  sections 0.2, 0.3, 1.1, 1.2, and 6).

Hard safety posture:
- ZERO hardcoded API keys, secrets, or wallet private keys.
- ZERO live network calls in discovery (`discover_ccxt_venues` reads static class descriptors only).
- ZERO withdrawal capability exposed: `withdraw()` and `transfer()` raise `WithdrawalForbiddenError`.
- `paper_only=True` by default: live submission against any non-simulated exchange requires BOTH
  `paper_only=False` AND `allow_live=True` AND a verified non-withdrawal API key check.
- Fixed-point venue boundary (`GROUND_TRUTH §0.2`): prices and sizes ALWAYS pass through
  `exchange.price_to_precision` and `exchange.amount_to_precision`, never hand-rounded.
- Hyperliquid builder-fee suppression (`GROUND_TRUTH §1.1`): `CCXT_QUIET = {"builderFee": False, "refSet": True}`
  is applied automatically to every Hyperliquid exchange instance.
"""
from __future__ import annotations

import copy
import hashlib
import math
import re
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_EVEN
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .. import venue_profiles as vp
from . import venue_spine as vs

# GROUND_TRUTH §1.1: stop ccxt's hyperliquid from signing setReferrer or a builder-fee approval.
CCXT_QUIET: Dict[str, Any] = {"builderFee": False, "refSet": True}

# Canonical product verticals spanned by CCXT's 100+ exchanges.
ALL_VERTICALS: Tuple[str, ...] = ("spot", "perp", "future", "option", "dex")

# Tier 1: deep primary perp/spot exchanges; Tier 3: DEX/hybrid venues; Tier 2: all other regional/long-tail CEXs.
TIER1_VENUES = frozenset({
    "hyperliquid",
    "binance",
    "binanceusdm",
    "binancecoinm",
    "okx",
    "bybit",
    "deribit",
    "bitget",
    "gate",
    "gateio",
    "kucoin",
    "kucoinfutures",
    "kraken",
    "krakenfutures",
    "coinbase",
    "coinbaseadvanced",
    "coinbaseinternational",
})

KNOWN_DEX_VENUES = frozenset({
    "aftermath",
    "apex",
    "aster",
    "derive",
    "dydx",
    "grvt",
    "hibachi",
    "hyperliquid",
    "lighter",
    "modetrade",
    "paradex",
    "wavesexchange",
    "woofipro",
})

# Family alias map to apex.venue_profiles.PROFILES (exact matches reported separately via has_apex_profile).
APEX_PROFILE_ALIASES: Dict[str, str] = {
    "binanceusdm": "binance",
    "binancecoinm": "binance",
    "binanceus": "binance",
    "okxus": "okx",
    "myokx": "okx",
}

USD_STABLECOINS = frozenset({
    "USD",
    "USDC",
    "USDT",
    "FDUSD",
    "DAI",
    "USDE",
    "PYUSD",
    "TUSD",
    "BUSD",
})

_SENSITIVE_KEY_FRAGMENTS = (
    "secret",
    "password",
    "passwd",
    "private",
    "apikey",
    "api_key",
    "passphrase",
    "signature",
    "token",
    "auth",
    "mnemonic",
    "seed",
    "cookie",
    "credential",
    "wallet_key",
    "headers",
)

_WITHDRAW_PERMISSION_KEYS = (
    "withdraw",
    "enablewithdrawals",
    "canwithdraw",
    "withdrawal",
    "withdrawals",
    "allowwithdraw",
    "full_custody",
    "fullcustody",
)

# Per-venue client order ID format constraints for venues outside apex.venue_profiles.PROFILES.
@dataclass(frozen=True)
class CloidRule:
    prefix: str
    pattern: str
    max_len: int
    style: str = "alnum"  # "alnum", "hex_dash", "uuid", "gate_t"


_DEFAULT_CLOID_RULE = CloidRule(
    prefix="apx",
    pattern=r"^[A-Za-z0-9]{1,32}$",
    max_len=32,
    style="alnum",
)

CCXT_CLOID_RULES: Dict[str, CloidRule] = {
    "binanceusdm": CloidRule(prefix="apx-", pattern=r"^[\.A-Z:/a-z0-9_-]{1,36}$", max_len=36, style="hex_dash"),
    "binancecoinm": CloidRule(prefix="apx-", pattern=r"^[\.A-Z:/a-z0-9_-]{1,36}$", max_len=36, style="hex_dash"),
    "binanceus": CloidRule(prefix="apx-", pattern=r"^[\.A-Z:/a-z0-9_-]{1,36}$", max_len=36, style="hex_dash"),
    "okxus": CloidRule(prefix="apx", pattern=r"^[A-Za-z0-9]{1,32}$", max_len=32, style="alnum"),
    "myokx": CloidRule(prefix="apx", pattern=r"^[A-Za-z0-9]{1,32}$", max_len=32, style="alnum"),
    "gate": CloidRule(prefix="t-apx", pattern=r"^t-[A-Za-z0-9_-]{1,28}$", max_len=30, style="gate_t"),
    "gateio": CloidRule(prefix="t-apx", pattern=r"^t-[A-Za-z0-9_-]{1,28}$", max_len=30, style="gate_t"),
    "coinbase": CloidRule(
        prefix="",
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
        max_len=36,
        style="uuid",
    ),
    "coinbaseadvanced": CloidRule(
        prefix="",
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
        max_len=36,
        style="uuid",
    ),
    "coinbaseinternational": CloidRule(
        prefix="",
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
        max_len=36,
        style="uuid",
    ),
    "kraken": CloidRule(prefix="apx", pattern=r"^[A-Za-z0-9]{1,32}$", max_len=32, style="alnum"),
    "krakenfutures": CloidRule(prefix="apx", pattern=r"^[A-Za-z0-9]{1,32}$", max_len=32, style="alnum"),
    "kucoin": CloidRule(prefix="apx-", pattern=r"^[A-Za-z0-9_-]{1,32}$", max_len=32, style="hex_dash"),
    "kucoinfutures": CloidRule(prefix="apx-", pattern=r"^[A-Za-z0-9_-]{1,32}$", max_len=32, style="hex_dash"),
    "bitget": CloidRule(prefix="apx", pattern=r"^[A-Za-z0-9]{1,32}$", max_len=32, style="alnum"),
}


# ------------------------------------------------------------------------------------------------ exceptions
class WithdrawalForbiddenError(PermissionError):
    """Raised whenever any withdrawal/transfer path is invoked or a withdrawal-capable API key is detected."""


class PaperOnlyModeError(PermissionError):
    """Raised when live real-exchange execution is attempted while paper_only=True or allow_live=False."""


class VenueCapabilityError(RuntimeError):
    """Raised when a CCXT exchange lacks a required capability for the requested operation."""


class VenueRateLimitError(RuntimeError):
    """Raised when a venue signals HTTP 429 / rate-limit throttling."""

    def __init__(self, message: str = "rate_limited_429", retry_after_ms: int = 1_000):
        super().__init__(message)
        self.retry_after_ms = max(0, int(retry_after_ms))


class VenueTimeoutError(TimeoutError):
    """Raised on an ambiguous transport timeout (outcome on the exchange is unknown until reconciled)."""


# ------------------------------------------------------------------------------------------------ helpers
def _finite_float(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _positive_float(value: Any) -> Optional[float]:
    number = _finite_float(value)
    return number if number is not None and number > 0.0 else None


def _now_ms_default() -> int:
    return int(time.time() * 1000)


def _cap_state(raw: Any) -> str:
    """Normalize a CCXT `has` capability entry to 'supported', 'emulated', or 'unsupported'."""
    if raw is True:
        return "supported"
    if isinstance(raw, str) and raw.lower() == "emulated":
        return "emulated"
    return "unsupported"


def _cap_bool(raw: Any) -> bool:
    return _cap_state(raw) != "unsupported"


def _rate_to_bp(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return round(f * 1e4, 4)


def _extract_fee_pair(section: Any) -> Tuple[Optional[float], Optional[float]]:
    if not isinstance(section, Mapping):
        return None, None
    maker = _rate_to_bp(section.get("maker"))
    taker = _rate_to_bp(section.get("taker"))
    if maker is None and taker is None and isinstance(section.get("trading"), Mapping):
        tr = section["trading"]
        maker = _rate_to_bp(tr.get("maker"))
        taker = _rate_to_bp(tr.get("taker"))
    return maker, taker


def _normalize_base_asset(symbol_or_coin: str) -> str:
    """Extract canonical base asset symbol from CCXT unified or native ticker strings."""
    s = str(symbol_or_coin or "").strip().upper()
    if not s:
        return ""
    if "/" in s:
        return s.split("/", 1)[0]
    if ":" in s:
        s = s.split(":", 1)[0]
    if "-" in s:
        return s.split("-", 1)[0]
    for quote in ("USDT", "USDC", "USD", "PERP"):
        if s.endswith(quote) and len(s) > len(quote):
            return s[: -len(quote)]
    return s


def scrub_sensitive_fields(obj: Any) -> Any:
    """Recursively remove any credential/secret/auth/raw-info fields from nested structures."""
    if isinstance(obj, Mapping):
        cleaned: Dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if kl == "info":
                continue
            if any(frag in kl for frag in _SENSITIVE_KEY_FRAGMENTS):
                continue
            cleaned[str(k)] = scrub_sensitive_fields(v)
        return cleaned
    if isinstance(obj, list):
        return [scrub_sensitive_fields(item) for item in obj]
    if isinstance(obj, tuple):
        return [scrub_sensitive_fields(item) for item in obj]
    return obj


# ------------------------------------------------------------------------------------------------ cloid & journal
def encode_ccxt_client_id(venue: str, cycle_id: str, coin: str, leg: str = "") -> str:
    """Deterministic client order ID valid for any profiled or arbitrary CCXT venue."""
    v = str(venue or "").strip().lower()
    if not v:
        raise ValueError("venue must be non-empty")
    if v in vp.PROFILES:
        prof = vp.PROFILES[v]
        if prof.cloid_alphabet and prof.cloid_max_len:
            return vs.encode_client_id(v, cycle_id, coin, leg)

    rule = CCXT_CLOID_RULES.get(v, _DEFAULT_CLOID_RULE)
    digest = hashlib.sha256(f"{v}|{cycle_id}|{coin}|{leg}".encode("utf-8")).hexdigest()
    if rule.style == "uuid":
        # Deterministic RFC-4122-shaped v4 UUID string from SHA-256 digest
        cid = (
            f"{digest[0:8]}-{digest[8:12]}-4{digest[13:16]}-"
            f"8{digest[17:20]}-{digest[20:32]}"
        )
    elif rule.style == "gate_t":
        room = max(8, min(23, rule.max_len - len(rule.prefix)))
        cid = rule.prefix + digest[:room]
    elif rule.style == "hex_dash":
        room = max(8, min(32, rule.max_len - len(rule.prefix)))
        cid = rule.prefix + digest[:room]
    else:
        room = max(8, min(25, rule.max_len - len(rule.prefix)))
        cid = rule.prefix + digest[:room]

    if len(cid) > rule.max_len or not re.fullmatch(rule.pattern, cid):
        raise ValueError(
            f"{v}: encoded client id {cid!r} violates rule pattern {rule.pattern!r} / max_len {rule.max_len}"
        )
    return cid


def sanitize_client_id(venue: str, raw_cloid: str) -> str:
    """Sanitize an arbitrary client order ID to comply strictly with a venue's alphabet and max length."""
    v = str(venue or "").strip().lower()
    raw = str(raw_cloid or "").strip()
    if not raw:
        raise ValueError(f"{v}: client order ID cannot be empty")

    if v in vp.PROFILES:
        prof = vp.PROFILES[v]
        if prof.cloid_alphabet and prof.cloid_max_len:
            if len(raw) <= prof.cloid_max_len and re.fullmatch(prof.cloid_alphabet, raw):
                return raw
            return vs.encode_client_id(v, "sanitized", raw, "0")

    rule = CCXT_CLOID_RULES.get(v, _DEFAULT_CLOID_RULE)
    if len(raw) <= rule.max_len and re.fullmatch(rule.pattern, raw):
        return raw

    if rule.style == "uuid":
        return encode_ccxt_client_id(v, "sanitized", raw, "0")

    alnum_only = re.sub(r"[^A-Za-z0-9]", "", raw)
    if not alnum_only:
        return encode_ccxt_client_id(v, "sanitized", raw, "0")
    room = max(1, rule.max_len - len(rule.prefix))
    candidate = rule.prefix + alnum_only[:room]
    if len(candidate) <= rule.max_len and re.fullmatch(rule.pattern, candidate):
        return candidate
    return encode_ccxt_client_id(v, "sanitized", raw, "0")


class UniversalSentJournal(vs.SentJournal):
    """SentJournal subclass extending V02 lookup-before-resend to arbitrary CCXT venues without mutating venue_profiles."""

    def can_submit(self, venue: str, client_id: str) -> Tuple[bool, str]:
        if venue in vp.PROFILES:
            return super().can_submit(venue, client_id)
        rec = self.latest_by_id().get((venue, client_id))
        if rec is None:
            return True, "ok"
        st = str(rec.get("status") or "unknown")
        if st in self.PENDING:
            return False, "unknown_outcome_lookup_required"
        if st in self.TERMINAL_FILLED:
            return False, f"already_{st}"
        return False, f"id_already_used_{st}_use_new_leg_suffix"


# ------------------------------------------------------------------------------------------------ discovery engine
@dataclass(frozen=True)
class CcxtVenueInfo:
    exchange_id: str
    name: str
    tier: int
    is_dex: bool
    spot: bool
    swap: bool
    future: bool
    option: bool
    funding: bool
    funding_emulated: bool
    l2_book: bool
    ws: bool
    has_fetch_order: bool
    has_fetch_open_orders: bool
    has_create_order: bool
    has_cancel_order: bool
    has_fetch_balance: bool
    has_fetch_positions: bool
    has_fetch_my_trades: bool
    maker_bp: Optional[float] = None
    taker_bp: Optional[float] = None
    spot_maker_bp: Optional[float] = None
    spot_taker_bp: Optional[float] = None
    swap_maker_bp: Optional[float] = None
    swap_taker_bp: Optional[float] = None
    rate_limit_ms: Optional[float] = None
    has_apex_profile: bool = False
    apex_profile_name: Optional[str] = None
    apex_verified_fields: Tuple[str, ...] = ()
    verticals: Tuple[str, ...] = ()
    capabilities: Dict[str, str] = field(default_factory=dict)
    notes: str = ""


def _describe_exchange_offline(ccxt_module: Any, exchange_id: str) -> Dict[str, Any]:
    """Read static exchange metadata offline without making any network calls."""
    attr = getattr(ccxt_module, exchange_id, None)
    if attr is None:
        return {"id": exchange_id, "name": exchange_id, "has": {}, "fees": {}}

    cfg: Dict[str, Any] = {"enableRateLimit": True}
    if exchange_id == "hyperliquid":
        cfg["options"] = dict(CCXT_QUIET)

    instance = None
    if isinstance(attr, Mapping):
        return dict(attr)
    if callable(attr):
        try:
            instance = attr(cfg)
        except TypeError:
            instance = attr()
    else:
        instance = attr

    if hasattr(instance, "describe") and callable(instance.describe):
        desc = instance.describe()
        if isinstance(desc, Mapping):
            return dict(desc)
    elif hasattr(instance, "describe") and isinstance(instance.describe, Mapping):
        return dict(instance.describe)

    return {
        "id": getattr(instance, "id", exchange_id),
        "name": getattr(instance, "name", exchange_id),
        "has": dict(getattr(instance, "has", {}) or {}),
        "fees": dict(getattr(instance, "fees", {}) or {}),
        "rateLimit": getattr(instance, "rateLimit", None),
        "pro": getattr(instance, "pro", False),
        "dex": getattr(instance, "dex", False),
    }


def _classify_venue_tier(exchange_id: str, is_dex: bool) -> int:
    if exchange_id in TIER1_VENUES:
        return 1
    if is_dex or exchange_id in KNOWN_DEX_VENUES:
        return 3
    return 2


def discover_ccxt_venues(ccxt_module: Any = None) -> Dict[str, CcxtVenueInfo]:
    """Offline-safe discovery across every exchange ID in ccxt.exchanges (100+ venues, zero network calls).

    Works deterministically with both the real installed `ccxt` package and an injected fake module in tests.
    """
    if ccxt_module is None:
        import ccxt as ccxt_module  # local import keeps module load cheap and injectable

    raw_ids = getattr(ccxt_module, "exchanges", ()) or ()
    exchange_ids = sorted({str(eid).strip().lower() for eid in raw_ids if str(eid).strip()})

    out: Dict[str, CcxtVenueInfo] = {}
    for eid in exchange_ids:
        desc = _describe_exchange_offline(ccxt_module, eid)
        has_map = desc.get("has") or {}
        if not isinstance(has_map, Mapping):
            has_map = {}
        fees_map = desc.get("fees") or {}
        if not isinstance(fees_map, Mapping):
            fees_map = {}

        is_dex = bool(desc.get("dex")) or (eid in KNOWN_DEX_VENUES)
        tier = _classify_venue_tier(eid, is_dex)

        spot = _cap_bool(has_map.get("spot"))
        swap = _cap_bool(has_map.get("swap"))
        future = _cap_bool(has_map.get("future"))
        option = _cap_bool(has_map.get("option"))

        fr_single = _cap_state(has_map.get("fetchFundingRate"))
        fr_multi = _cap_state(has_map.get("fetchFundingRates"))
        funding = (fr_single != "unsupported") or (fr_multi != "unsupported")
        funding_emulated = funding and (fr_single != "supported") and (fr_multi != "supported")

        l2_book = _cap_bool(has_map.get("fetchL2OrderBook")) or _cap_bool(has_map.get("fetchOrderBook"))
        ws = bool(desc.get("pro")) or _cap_bool(has_map.get("ws")) or _cap_bool(has_map.get("watchOrderBook"))

        has_fetch_order = _cap_bool(has_map.get("fetchOrder"))
        has_fetch_open_orders = _cap_bool(has_map.get("fetchOpenOrders"))
        has_create_order = _cap_bool(has_map.get("createOrder"))
        has_cancel_order = _cap_bool(has_map.get("cancelOrder"))
        has_fetch_balance = _cap_bool(has_map.get("fetchBalance"))
        has_fetch_positions = _cap_bool(has_map.get("fetchPositions"))
        has_fetch_my_trades = _cap_bool(has_map.get("fetchMyTrades"))

        swap_maker_bp, swap_taker_bp = _extract_fee_pair(fees_map.get("swap"))
        if swap_maker_bp is None and swap_taker_bp is None:
            swap_maker_bp, swap_taker_bp = _extract_fee_pair(fees_map.get("linear"))
        spot_maker_bp, spot_taker_bp = _extract_fee_pair(fees_map.get("spot"))
        tr_maker_bp, tr_taker_bp = _extract_fee_pair(fees_map.get("trading"))
        if spot_maker_bp is None and spot_taker_bp is None and spot:
            spot_maker_bp, spot_taker_bp = tr_maker_bp, tr_taker_bp

        if swap and (swap_maker_bp is not None or swap_taker_bp is not None):
            maker_bp, taker_bp = swap_maker_bp, swap_taker_bp
        elif tr_maker_bp is not None or tr_taker_bp is not None:
            maker_bp, taker_bp = tr_maker_bp, tr_taker_bp
        else:
            maker_bp, taker_bp = spot_maker_bp, spot_taker_bp

        rl_raw = desc.get("rateLimit")
        try:
            rate_limit_ms = float(rl_raw) if rl_raw is not None and math.isfinite(float(rl_raw)) else None
        except (TypeError, ValueError):
            rate_limit_ms = None

        has_apex_profile = eid in vp.PROFILES
        apex_profile_name = eid if has_apex_profile else APEX_PROFILE_ALIASES.get(eid)
        apex_verified_fields: Tuple[str, ...] = ()
        if has_apex_profile:
            apex_verified_fields = tuple(sorted(vp.PROFILES[eid].verified.keys()))

        cap_keys = (
            "spot",
            "swap",
            "future",
            "option",
            "fetchOrder",
            "fetchOpenOrders",
            "fetchClosedOrders",
            "fetchL2OrderBook",
            "fetchOrderBook",
            "fetchFundingRate",
            "fetchFundingRates",
            "createOrder",
            "cancelOrder",
            "fetchBalance",
            "fetchPositions",
            "fetchMyTrades",
            "ws",
        )
        capabilities = {k: _cap_state(has_map.get(k)) for k in cap_keys}
        if ws and capabilities["ws"] == "unsupported":
            capabilities["ws"] = "supported"

        notes_parts: List[str] = []
        if is_dex:
            notes_parts.append("dex_custody_audit_required")
        if has_apex_profile:
            notes_parts.append(f"apex_profile={eid}")
        elif apex_profile_name:
            notes_parts.append(f"apex_family_alias={apex_profile_name}")
        else:
            notes_parts.append("unverified_ccxt_defaults")

        verticals_list: List[str] = []
        if spot:
            verticals_list.append("spot")
        if swap:
            verticals_list.append("perp")
        if future:
            verticals_list.append("future")
        if option:
            verticals_list.append("option")
        if is_dex:
            verticals_list.append("dex")

        out[eid] = CcxtVenueInfo(
            exchange_id=eid,
            name=str(desc.get("name") or eid),
            tier=tier,
            is_dex=is_dex,
            spot=spot,
            swap=swap,
            future=future,
            option=option,
            funding=funding,
            funding_emulated=funding_emulated,
            l2_book=l2_book,
            ws=ws,
            has_fetch_order=has_fetch_order,
            has_fetch_open_orders=has_fetch_open_orders,
            has_create_order=has_create_order,
            has_cancel_order=has_cancel_order,
            has_fetch_balance=has_fetch_balance,
            has_fetch_positions=has_fetch_positions,
            has_fetch_my_trades=has_fetch_my_trades,
            maker_bp=maker_bp,
            taker_bp=taker_bp,
            spot_maker_bp=spot_maker_bp,
            spot_taker_bp=spot_taker_bp,
            swap_maker_bp=swap_maker_bp,
            swap_taker_bp=swap_taker_bp,
            rate_limit_ms=rate_limit_ms,
            has_apex_profile=has_apex_profile,
            apex_profile_name=apex_profile_name,
            apex_verified_fields=apex_verified_fields,
            verticals=tuple(verticals_list),
            capabilities=capabilities,
            notes="; ".join(notes_parts),
        )
    return out


def filter_venues_by_vertical(
    venues: Mapping[str, CcxtVenueInfo],
    vertical: str,
    *,
    tier_max: Optional[int] = None,
    require_order_path: bool = False,
    require_funding: bool = False,
    require_l2: bool = False,
    require_ws: bool = False,
) -> Dict[str, CcxtVenueInfo]:
    """Filter discovered CCXT venues by product vertical ('spot', 'perp'/'swap', 'future', 'option', 'dex')."""
    v_norm = "perp" if str(vertical).strip().lower() == "swap" else str(vertical).strip().lower()
    if v_norm not in ALL_VERTICALS:
        raise ValueError(f"unknown vertical {vertical!r}; expected one of {ALL_VERTICALS}")
    out: Dict[str, CcxtVenueInfo] = {}
    for eid, info in sorted(venues.items()):
        if v_norm not in info.verticals:
            continue
        if tier_max is not None and info.tier > int(tier_max):
            continue
        if require_order_path and not (info.has_create_order and info.has_cancel_order):
            continue
        if require_funding and not info.funding:
            continue
        if require_l2 and not info.l2_book:
            continue
        if require_ws and not info.ws:
            continue
        out[eid] = info
    return out


def vertical_matrix(venues: Mapping[str, CcxtVenueInfo]) -> Dict[str, Dict[str, Any]]:
    """Build a complete per-vertical capability & tier breakdown across the discovered CCXT universe."""
    matrix: Dict[str, Dict[str, Any]] = {}
    for vert in ALL_VERTICALS:
        matched = filter_venues_by_vertical(venues, vert)
        vals = list(matched.values())
        matrix[vert] = {
            "count": len(vals),
            "by_tier": {
                1: sum(1 for v in vals if v.tier == 1),
                2: sum(1 for v in vals if v.tier == 2),
                3: sum(1 for v in vals if v.tier == 3),
            },
            "with_l2_book": sum(1 for v in vals if v.l2_book),
            "with_ws": sum(1 for v in vals if v.ws),
            "with_funding": sum(1 for v in vals if v.funding),
            "with_order_path": sum(1 for v in vals if v.has_create_order and v.has_cancel_order),
            "apex_profiled": sorted(v.exchange_id for v in vals if v.has_apex_profile),
            "tier1_examples": sorted(v.exchange_id for v in vals if v.tier == 1)[:10],
        }
    return matrix


def summarize_universe(venues: Mapping[str, CcxtVenueInfo]) -> Dict[str, Any]:
    """Summarize discovered CCXT universe counts by tier, product vertical, capability, and APEX coverage."""
    vals = list(venues.values())
    return {
        "total_venues": len(vals),
        "by_tier": {
            1: sum(1 for v in vals if v.tier == 1),
            2: sum(1 for v in vals if v.tier == 2),
            3: sum(1 for v in vals if v.tier == 3),
        },
        "by_vertical": {vert: sum(1 for v in vals if vert in v.verticals) for vert in ALL_VERTICALS},
        "dex_venues": sum(1 for v in vals if v.is_dex),
        "spot_venues": sum(1 for v in vals if v.spot),
        "swap_venues": sum(1 for v in vals if v.swap),
        "future_venues": sum(1 for v in vals if v.future),
        "option_venues": sum(1 for v in vals if v.option),
        "funding_venues": sum(1 for v in vals if v.funding),
        "l2_book_venues": sum(1 for v in vals if v.l2_book),
        "ws_venues": sum(1 for v in vals if v.ws),
        "apex_profiled": sorted(v.exchange_id for v in vals if v.has_apex_profile),
        "apex_verified_any": sorted(v.exchange_id for v in vals if v.apex_verified_fields),
    }


# ------------------------------------------------------------------------------------------------ rate-limit isolation
class VenueRateLimiter:
    """Isolated per-venue rate-limit tracker and 429 backoff gate.

    Opening orders obey backoff windows strictly; cancel() and reduce_only=True orders draw from
    an unblocked emergency reserve so risk reduction is never stalled by opening throttles.
    """

    def __init__(self, venue: str, min_interval_ms: float = 50.0, clock_fn: Optional[Callable[[], int]] = None):
        self.venue = venue
        self.min_interval_ms = max(0.0, float(min_interval_ms))
        self._clock_fn = clock_fn or _now_ms_default
        self.backoff_until_ms: int = 0
        self.consecutive_429: int = 0
        self.last_request_ms: Optional[int] = None

    def is_opening_throttled(self) -> bool:
        return self._clock_fn() < self.backoff_until_ms

    def record_429(self, retry_after_ms: int = 1_000) -> int:
        self.consecutive_429 += 1
        scaled = max(int(retry_after_ms), 250) * (2 ** min(self.consecutive_429 - 1, 5))
        until = self._clock_fn() + scaled
        self.backoff_until_ms = max(self.backoff_until_ms, until)
        return self.backoff_until_ms

    def record_success(self) -> None:
        self.last_request_ms = self._clock_fn()
        if self._clock_fn() >= self.backoff_until_ms:
            self.consecutive_429 = 0


# ------------------------------------------------------------------------------------------------ offline fake exchange
@dataclass
class _SimMarket:
    symbol: str
    base: str
    quote: str
    settle: str
    tick_size: Decimal
    lot_size: Decimal
    min_notional: float
    contract_size: float = 1.0
    mid: float = 100.0
    spread_bp: float = 4.0
    level_qty: float = 5.0
    funding_rate: float = 0.0001
    funding_interval_h: int = 8
    sig_figs: Optional[int] = None  # Hyperliquid 5-sig-fig price precision rule


_EXCHANGE_PRESETS: Dict[str, Dict[str, Any]] = {
    "binance": {"name": "Binance", "settle": "USDT", "maker": 0.0002, "taker": 0.0005, "interval_h": 8, "rate_limit": 50, "dex": False, "open_only": True, "ct_val": 1.0},
    "binanceusdm": {"name": "Binance USD-M", "settle": "USDT", "maker": 0.0002, "taker": 0.0005, "interval_h": 8, "rate_limit": 50, "dex": False, "open_only": True, "ct_val": 1.0},
    "hyperliquid": {"name": "Hyperliquid", "settle": "USDC", "maker": 0.00015, "taker": 0.00045, "interval_h": 1, "rate_limit": 50, "dex": True, "open_only": False, "ct_val": 1.0, "sig_figs": 5},
    "okx": {"name": "OKX", "settle": "USDT", "maker": 0.0002, "taker": 0.0005, "interval_h": 8, "rate_limit": 110, "dex": False, "open_only": True, "ct_val": 0.01},
    "bybit": {"name": "Bybit", "settle": "USDT", "maker": 0.0002, "taker": 0.00055, "interval_h": 8, "rate_limit": 20, "dex": False, "open_only": False, "ct_val": 1.0},
    "deribit": {"name": "Deribit", "settle": "BTC", "maker": 0.00015, "taker": 0.00035, "interval_h": 8, "rate_limit": 50, "dex": False, "open_only": False, "ct_val": 1.0},
    "kraken": {"name": "Kraken", "settle": "USD", "maker": 0.0016, "taker": 0.0026, "interval_h": 4, "rate_limit": 1000, "dex": False, "open_only": False, "ct_val": 1.0},
    "coinbase": {"name": "Coinbase", "settle": "USDC", "maker": 0.004, "taker": 0.006, "interval_h": 1, "rate_limit": 100, "dex": False, "open_only": False, "ct_val": 1.0},
    "kucoin": {"name": "KuCoin", "settle": "USDT", "maker": 0.0002, "taker": 0.0006, "interval_h": 8, "rate_limit": 100, "dex": False, "open_only": True, "ct_val": 1.0},
    "gate": {"name": "Gate.io", "settle": "USDT", "maker": 0.0002, "taker": 0.0005, "interval_h": 8, "rate_limit": 50, "dex": False, "open_only": True, "ct_val": 1.0},
    "bitget": {"name": "Bitget", "settle": "USDT", "maker": 0.0002, "taker": 0.0006, "interval_h": 8, "rate_limit": 50, "dex": False, "open_only": True, "ct_val": 1.0},
}


def _quantize_to_step(value: float, step: Decimal, rounding: str = ROUND_HALF_EVEN) -> str:
    d_val = Decimal(str(value))
    if not d_val.is_finite() or d_val <= 0:
        raise ValueError(f"value must be finite positive, got {value!r}")
    units = (d_val / step).to_integral_value(rounding=rounding)
    q = units * step
    return format(q.normalize(), "f") if q != 0 else "0"


def _quantize_sig_figs(value: float, sig_figs: int, max_decimals: int = 6) -> str:
    d_val = Decimal(str(value))
    if not d_val.is_finite() or d_val <= 0:
        raise ValueError(f"value must be finite positive, got {value!r}")
    exp = d_val.adjusted() - (sig_figs - 1)
    step = Decimal(10) ** max(exp, -max_decimals)
    units = (d_val / step).to_integral_value(rounding=ROUND_HALF_EVEN)
    q = units * step
    return format(q.normalize(), "f") if q != 0 else "0"


class _CompleteOrderHistoryMiss(KeyError):
    """The simulator checked its complete, unpaginated order history."""


class FakeCcxtExchange:
    """Deterministic offline CCXT-compatible exchange simulator supporting multiple venues and fault injection.

    Features:
    - Exact `price_to_precision` / `amount_to_precision` (records every call and rejects off-grid orders).
    - Realistic L2 order books with finite depth (partial fills, spread & book-sweep slippage; no mid fills).
    - Funding snapshots per venue clock (1h HL, 8h Binance/OKX/Bybit/etc.).
    - Timeout-after-accept, timeout-before-accept, HTTP 429, stale-book, and crossed-book fault injection.
    - Open-only cloid deduplication simulation (like Binance/OKX) so double-fill protection is genuinely tested.
    """

    is_simulated: bool = True

    def __init__(
        self,
        exchange_id: str = "binance",
        *,
        balances: Optional[Mapping[str, Mapping[str, float]]] = None,
        positions: Optional[Mapping[str, Mapping[str, Any]]] = None,
        markets: Optional[Mapping[str, Mapping[str, Any]]] = None,
        has_overrides: Optional[Mapping[str, Any]] = None,
        api_key_permissions: Optional[Mapping[str, Any]] = None,
        sensitive_info_noise: Optional[Mapping[str, Any]] = None,
        unified_account_mode: Optional[str] = None,
        include_all_verticals: bool = False,
        clock_fn: Optional[Callable[[], int]] = None,
    ) -> None:
        eid = str(exchange_id).strip().lower()
        preset = _EXCHANGE_PRESETS.get(
            eid,
            {"name": eid.title(), "settle": "USDT", "maker": 0.0002, "taker": 0.0005, "interval_h": 8, "rate_limit": 100, "dex": eid in KNOWN_DEX_VENUES, "open_only": True, "ct_val": 1.0},
        )
        self.id = eid
        self.name = str(preset["name"])
        self.rateLimit = float(preset["rate_limit"])
        self.dex = bool(preset["dex"])
        self.pro = True
        self.options: Dict[str, Any] = {}
        self._preset = dict(preset)
        self._clock_fn = clock_fn or (lambda: 1_760_000_000_000)
        self._book_age_offset_ms: int = 0
        self._crossed_symbols: set[str] = set()
        self._unified_account_mode = unified_account_mode
        self._sensitive_info_noise = dict(sensitive_info_noise or {})
        self.api_key_permissions: Dict[str, Any] = dict(api_key_permissions or {"withdraw": False, "trade": True})

        self.has: Dict[str, Any] = {
            "spot": True,
            "swap": True,
            "future": eid in ("binance", "binanceusdm", "okx", "deribit", "kraken", "bitget", "gate"),
            "option": eid in ("deribit", "okx", "bybit", "binance"),
            "createOrder": True,
            "cancelOrder": True,
            "fetchOrder": True,
            "fetchOpenOrders": True,
            "fetchClosedOrders": True,
            "fetchL2OrderBook": True,
            "fetchOrderBook": True,
            "fetchFundingRate": eid != "hyperliquid",
            "fetchFundingRates": True,
            "fetchBalance": True,
            "fetchPositions": True,
            "fetchMyTrades": True,
            "ws": True,
            "withdraw": False,
        }
        if has_overrides:
            self.has.update(dict(has_overrides))

        self.fees: Dict[str, Any] = {
            "trading": {"maker": preset["maker"], "taker": preset["taker"]},
            "swap": {"maker": preset["maker"], "taker": preset["taker"]},
            "spot": {"maker": preset["maker"] * 2.0, "taker": preset["taker"] * 2.0},
        }

        settle = str(preset["settle"])
        ct_val = float(preset["ct_val"])
        sig_figs = preset.get("sig_figs")
        default_specs: Dict[str, Dict[str, Any]] = {
            f"BTC/{settle}:{settle}": {"base": "BTC", "quote": settle, "settle": settle, "tick": "0.1", "lot": "0.001" if ct_val == 1.0 else "1", "min_notional": 10.0, "ct_val": ct_val, "mid": 65_000.0, "level_qty": 2.0, "funding": 0.00012},
            f"ETH/{settle}:{settle}": {"base": "ETH", "quote": settle, "settle": settle, "tick": "0.01", "lot": "0.01" if ct_val == 1.0 else "1", "min_notional": 10.0, "ct_val": ct_val, "mid": 3_200.0, "level_qty": 15.0, "funding": 0.00008},
            f"SOL/{settle}:{settle}": {"base": "SOL", "quote": settle, "settle": settle, "tick": "0.001", "lot": "0.1" if ct_val == 1.0 else "1", "min_notional": 10.0, "ct_val": ct_val, "mid": 160.0, "level_qty": 100.0, "funding": 0.00015},
        }
        if include_all_verticals:
            default_specs[f"BTC/{settle}"] = {"base": "BTC", "quote": settle, "settle": settle, "tick": "0.1", "lot": "0.001", "min_notional": 10.0, "ct_val": 1.0, "mid": 64_980.0, "level_qty": 3.0, "funding": 0.0}
            default_specs[f"BTC/{settle}:{settle}-261225"] = {"base": "BTC", "quote": settle, "settle": settle, "tick": "0.5", "lot": "0.001" if ct_val == 1.0 else "1", "min_notional": 10.0, "ct_val": ct_val, "mid": 66_100.0, "level_qty": 1.5, "funding": 0.0}
            default_specs[f"BTC/{settle}:{settle}-261225-70000-C"] = {"base": "BTC", "quote": settle, "settle": settle, "tick": "0.5", "lot": "0.1", "min_notional": 10.0, "ct_val": 1.0, "mid": 65_000.0, "level_qty": 5.0, "funding": 0.0}
        if markets:
            default_specs.update({k: dict(v) for k, v in markets.items()})

        self._sim_markets: Dict[str, _SimMarket] = {}
        self.markets: Dict[str, Dict[str, Any]] = {}
        for sym, spec in default_specs.items():
            sm = _SimMarket(
                symbol=sym,
                base=str(spec.get("base", _normalize_base_asset(sym))),
                quote=str(spec.get("quote", settle)),
                settle=str(spec.get("settle", settle)),
                tick_size=Decimal(str(spec.get("tick", "0.01"))),
                lot_size=Decimal(str(spec.get("lot", "0.001"))),
                min_notional=float(spec.get("min_notional", 10.0)),
                contract_size=float(spec.get("ct_val", 1.0)),
                mid=float(spec.get("mid", 100.0)),
                spread_bp=float(spec.get("spread_bp", 4.0)),
                level_qty=float(spec.get("level_qty", 10.0)),
                funding_rate=float(spec.get("funding", 0.0001)),
                funding_interval_h=int(spec.get("interval_h", preset["interval_h"])),
                sig_figs=spec.get("sig_figs", sig_figs),
            )
            self._sim_markets[sym] = sm
            self.markets[sym] = {
                "symbol": sym,
                "base": sm.base,
                "quote": sm.quote,
                "settle": sm.settle,
                "contractSize": sm.contract_size,
                "precision": {"price": float(sm.tick_size), "amount": float(sm.lot_size)},
                "limits": {"cost": {"min": sm.min_notional}, "amount": {"min": float(sm.lot_size)}},
            }

        self._balances: Dict[str, Dict[str, float]] = {}
        if balances is not None:
            for cur, vals in balances.items():
                free = float(vals.get("free", 0.0))
                used = float(vals.get("used", 0.0))
                total = float(vals.get("total", free + used))
                self._balances[str(cur).upper()] = {"free": free, "used": used, "total": total}
        else:
            self._balances[settle] = {"free": 50_000.0, "used": 0.0, "total": 50_000.0}

        # Signed position contracts per symbol
        self._positions: Dict[str, Dict[str, Any]] = {}
        if positions:
            for sym, pinfo in positions.items():
                resolved_sym = self._resolve_symbol(sym)
                sm = self._sim_markets[resolved_sym]
                contracts = float(pinfo.get("contracts", 0.0))
                side = str(pinfo.get("side") or ("long" if contracts >= 0 else "short")).lower()
                signed = abs(contracts) if side == "long" else -abs(contracts)
                if "signed_contracts" in pinfo:
                    signed = float(pinfo["signed_contracts"])
                mark = float(pinfo.get("markPrice", sm.mid))
                self._positions[resolved_sym] = {
                    "symbol": resolved_sym,
                    "signed_contracts": signed,
                    "entry_price": float(pinfo.get("entryPrice", mark)),
                    "mark_price": mark,
                    "unrealized_pnl": float(pinfo.get("unrealizedPnl", 0.0)),
                    "initial_margin": float(pinfo.get("initialMargin", abs(signed) * sm.contract_size * mark * 0.1)),
                    "margin_asset": str(pinfo.get("marginAsset", sm.settle)).upper(),
                    "delta": pinfo.get("delta"),
                    "vertical": pinfo.get("vertical"),
                }

        self._orders: List[Dict[str, Any]] = []
        self._trades: List[Dict[str, Any]] = []
        self._seq_id: int = 0
        self.precision_calls: List[Tuple[str, str, Any, str]] = []
        self.create_order_calls: int = 0

        # Fault-injection hooks
        self._next_timeout_after_accept: bool = False
        self._timeout_after_accept_cloids: set[str] = set()
        self._next_timeout_before_accept: bool = False
        self._next_rate_limit_ms: Optional[int] = None
        self._fail_balance_error: Optional[Exception] = None

    def describe(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "rateLimit": self.rateLimit,
            "pro": self.pro,
            "dex": self.dex,
            "has": dict(self.has),
            "fees": copy.deepcopy(self.fees),
        }

    def load_markets(self) -> Dict[str, Dict[str, Any]]:
        return copy.deepcopy(self.markets)

    def _resolve_symbol(self, symbol_or_coin: str) -> str:
        s = str(symbol_or_coin or "").strip()
        if s in self._sim_markets:
            return s
        base = _normalize_base_asset(s)
        for sym, sm in self._sim_markets.items():
            if sm.base == base:
                return sym
        raise KeyError(f"{self.id}: unknown symbol {symbol_or_coin!r}")

    def price_to_precision(self, symbol: str, price: Any) -> str:
        sym = self._resolve_symbol(symbol)
        sm = self._sim_markets[sym]
        if sm.sig_figs is not None:
            out = _quantize_sig_figs(float(price), sm.sig_figs)
        else:
            out = _quantize_to_step(float(price), sm.tick_size, ROUND_HALF_EVEN)
        self.precision_calls.append(("price", sym, price, out))
        return out

    def amount_to_precision(self, symbol: str, amount: Any) -> str:
        sym = self._resolve_symbol(symbol)
        sm = self._sim_markets[sym]
        out = _quantize_to_step(float(amount), sm.lot_size, ROUND_DOWN)
        self.precision_calls.append(("amount", sym, amount, out))
        return out

    # ---- fault injection API
    def inject_timeout_after_accept(self, client_id: Optional[str] = None) -> None:
        if client_id is None:
            self._next_timeout_after_accept = True
        else:
            self._timeout_after_accept_cloids.add(str(client_id))

    def inject_timeout_before_accept(self) -> None:
        self._next_timeout_before_accept = True

    def inject_rate_limit_429(self, retry_after_ms: int = 1_000) -> None:
        self._next_rate_limit_ms = int(retry_after_ms)

    def set_book_age_offset_ms(self, offset_ms: int) -> None:
        self._book_age_offset_ms = int(offset_ms)

    def inject_crossed_book(self, symbol: str, crossed: bool = True) -> None:
        sym = self._resolve_symbol(symbol)
        if crossed:
            self._crossed_symbols.add(sym)
        else:
            self._crossed_symbols.discard(sym)

    def set_market_depth(self, symbol: str, level_qty: float) -> None:
        sym = self._resolve_symbol(symbol)
        self._sim_markets[sym].level_qty = float(level_qty)

    def set_mid_price(self, symbol: str, mid: float) -> None:
        sym = self._resolve_symbol(symbol)
        self._sim_markets[sym].mid = float(mid)

    def set_funding_rate(self, symbol: str, rate: float, interval_h: Optional[int] = None) -> None:
        sym = self._resolve_symbol(symbol)
        self._sim_markets[sym].funding_rate = float(rate)
        if interval_h is not None:
            self._sim_markets[sym].funding_interval_h = int(interval_h)

    def inject_balance_error(self, err: Optional[Exception]) -> None:
        self._fail_balance_error = err

    # ---- market data
    def fetch_l2_order_book(self, symbol: str, limit: int = 20) -> Dict[str, Any]:
        sym = self._resolve_symbol(symbol)
        sm = self._sim_markets[sym]
        half_spread = sm.mid * (sm.spread_bp / 2.0 / 1e4)
        best_bid = float(self.price_to_precision(sym, sm.mid - half_spread))
        best_ask = float(self.price_to_precision(sym, sm.mid + half_spread))
        if sym in self._crossed_symbols:
            best_bid, best_ask = best_ask + float(sm.tick_size), best_bid
        step = max(float(sm.tick_size), sm.mid * 0.0002)
        bids: List[List[float]] = []
        asks: List[List[float]] = []
        n = max(1, min(int(limit), 20))
        for i in range(n):
            b_px = float(self.price_to_precision(sym, max(float(sm.tick_size), best_bid - i * step)))
            a_px = float(self.price_to_precision(sym, best_ask + i * step))
            qty = float(self.amount_to_precision(sym, sm.level_qty * (1.0 + 0.5 * i)))
            bids.append([b_px, qty])
            asks.append([a_px, qty])
        ts = self._clock_fn() - self._book_age_offset_ms
        return {
            "symbol": sym,
            "bids": bids,
            "asks": asks,
            "timestamp": ts,
            "nonce": self._seq_id,
        }

    fetch_order_book = fetch_l2_order_book

    def fetch_funding_rate(self, symbol: str) -> Dict[str, Any]:
        sym = self._resolve_symbol(symbol)
        sm = self._sim_markets[sym]
        return {
            "symbol": sym,
            "fundingRate": sm.funding_rate,
            "fundingTimestamp": self._clock_fn(),
            "interval": f"{sm.funding_interval_h}h",
            "markPrice": sm.mid,
        }

    def fetch_funding_rates(self, symbols: Optional[Sequence[str]] = None) -> Dict[str, Dict[str, Any]]:
        targets = [self._resolve_symbol(s) for s in symbols] if symbols else list(self._sim_markets.keys())
        return {sym: self.fetch_funding_rate(sym) for sym in targets}

    # ---- orders & execution
    def _extract_cloid(self, params: Optional[Mapping[str, Any]]) -> Optional[str]:
        if not params:
            return None
        for k in ("clientOrderId", "cloid", "clOrdId", "newClientOrderId", "text"):
            if params.get(k):
                return str(params[k])
        return None

    def _validate_precision_grid(self, sm: _SimMarket, qty: float, price: float) -> Optional[str]:
        expected_p = _quantize_sig_figs(price, sm.sig_figs) if sm.sig_figs else _quantize_to_step(price, sm.tick_size)
        expected_q = _quantize_to_step(qty, sm.lot_size, ROUND_DOWN)
        if abs(Decimal(str(price)) - Decimal(expected_p)) > Decimal("1e-9"):
            return f"price {price} not aligned with venue precision {expected_p}"
        if abs(Decimal(str(qty)) - Decimal(expected_q)) > Decimal("1e-9"):
            return f"amount {qty} not aligned with venue precision {expected_q}"
        return None

    def create_order(
        self,
        symbol: str,
        type: str,
        side: str,
        amount: Any,
        price: Any = None,
        params: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        self.create_order_calls += 1
        params = dict(params or {})

        if self._next_rate_limit_ms is not None:
            retry_ms = self._next_rate_limit_ms
            self._next_rate_limit_ms = None
            raise VenueRateLimitError(f"{self.id}: HTTP 429 rate limited", retry_after_ms=retry_ms)

        if self._next_timeout_before_accept:
            self._next_timeout_before_accept = False
            raise VenueTimeoutError(f"{self.id}: timeout before exchange accept")

        sym = self._resolve_symbol(symbol)
        sm = self._sim_markets[sym]
        side_l = str(side).lower()
        if side_l not in ("buy", "sell"):
            raise ValueError(f"invalid side {side!r}")

        qty = float(amount)
        px = float(price) if price is not None else sm.mid
        cloid = self._extract_cloid(params)
        reduce_only = bool(params.get("reduceOnly", False))
        tif = str(params.get("timeInForce", "GTC")).upper()

        # Check exchange-side cloid dedup:
        # open_only venues (Binance/OKX) ONLY deduplicate against currently open orders,
        # NOT already-filled orders (proving why SentJournal is mandatory!).
        if cloid:
            for existing in self._orders:
                if existing.get("clientOrderId") == cloid:
                    if not self._preset.get("open_only", False) or existing["status"] == "open":
                        return copy.deepcopy(existing)

        grid_err = self._validate_precision_grid(sm, qty, px)
        if grid_err is not None:
            return self._record_rejected(sym, side_l, qty, px, cloid, f"precision_rejected: {grid_err}")

        if qty <= 0.0:
            return self._record_rejected(sym, side_l, qty, px, cloid, "invalid_size_zero")

        notional = qty * sm.contract_size * px
        cur_pos = self._positions.get(sym, {}).get("signed_contracts", 0.0)
        if reduce_only:
            if cur_pos == 0.0 or (cur_pos > 0 and side_l == "buy") or (cur_pos < 0 and side_l == "sell"):
                return self._record_rejected(sym, side_l, qty, px, cloid, "reduce_only_no_opposing_position")
            if qty > abs(cur_pos) + 1e-9:
                qty = float(self.amount_to_precision(sym, abs(cur_pos)))
        elif notional < sm.min_notional - 1e-9:
            return self._record_rejected(sym, side_l, qty, px, cloid, f"min_notional_rejected_{notional:.2f}")

        # Sweep finite L2 book up to limit price (NO fills at mid!)
        book = self.fetch_l2_order_book(sym, limit=5)
        levels = book["asks"] if side_l == "buy" else book["bids"]
        remaining = qty
        filled = 0.0
        cost = 0.0
        for lvl_px, lvl_qty in levels:
            if remaining <= 1e-12:
                break
            crosses = (lvl_px <= px + 1e-12) if side_l == "buy" else (lvl_px >= px - 1e-12)
            if not crosses:
                break
            take = min(remaining, lvl_qty)
            filled += take
            cost += take * lvl_px
            remaining = max(0.0, remaining - take)

        self._seq_id += 1
        oid = f"{self.id}-ord-{self._seq_id}"
        now_ms = self._clock_fn()
        avg_px = (cost / filled) if filled > 0 else None

        if filled > 0:
            fee_rate = float(self._preset["taker"])
            fee_usd = cost * sm.contract_size * fee_rate
            self._apply_position_fill(sym, sm, side_l, filled, avg_px or px, fee_usd)
            self._trades.append({
                "id": f"{self.id}-trd-{self._seq_id}",
                "order": oid,
                "clientOrderId": cloid,
                "symbol": sym,
                "side": side_l,
                "amount": filled,
                "price": avg_px,
                "cost": cost * sm.contract_size,
                "fee": {"cost": fee_usd, "currency": sm.settle},
                "timestamp": now_ms,
            })

        if remaining <= 1e-9 and filled > 0:
            status = "closed"
        elif tif == "IOC":
            status = "closed" if filled > 0 else "canceled"
            remaining = 0.0
        else:
            status = "open"

        order = {
            "id": oid,
            "clientOrderId": cloid,
            "symbol": sym,
            "type": type,
            "side": side_l,
            "amount": qty,
            "filled": filled,
            "remaining": remaining,
            "price": px,
            "average": avg_px,
            "status": status,
            "reduceOnly": reduce_only,
            "timestamp": now_ms,
            "info": dict(self._sensitive_info_noise),
        }
        self._orders.append(order)

        should_timeout = self._next_timeout_after_accept or (cloid is not None and cloid in self._timeout_after_accept_cloids)
        if should_timeout:
            self._next_timeout_after_accept = False
            if cloid is not None:
                self._timeout_after_accept_cloids.discard(cloid)
            raise VenueTimeoutError(f"{self.id}: timeout after exchange accepted order {oid}")

        return copy.deepcopy(order)

    def _record_rejected(self, sym: str, side: str, qty: float, px: float, cloid: Optional[str], reason: str) -> Dict[str, Any]:
        self._seq_id += 1
        order = {
            "id": f"{self.id}-rej-{self._seq_id}",
            "clientOrderId": cloid,
            "symbol": sym,
            "side": side,
            "amount": qty,
            "filled": 0.0,
            "remaining": 0.0,
            "price": px,
            "average": None,
            "status": "rejected",
            "timestamp": self._clock_fn(),
            "info": {"reason": reason},
        }
        self._orders.append(order)
        return copy.deepcopy(order)

    def _apply_position_fill(self, sym: str, sm: _SimMarket, side: str, filled: float, fill_px: float, fee_usd: float) -> None:
        delta = filled if side == "buy" else -filled
        pos = self._positions.get(sym)
        if pos is None:
            new_signed = delta
            self._positions[sym] = {
                "symbol": sym,
                "signed_contracts": new_signed,
                "entry_price": fill_px,
                "mark_price": sm.mid,
                "unrealized_pnl": 0.0,
                "initial_margin": abs(new_signed) * sm.contract_size * sm.mid * 0.1,
                "margin_asset": sm.settle,
            }
        else:
            new_signed = pos["signed_contracts"] + delta
            if abs(new_signed) <= 1e-12:
                self._positions.pop(sym, None)
            else:
                pos["signed_contracts"] = new_signed
                pos["initial_margin"] = abs(new_signed) * sm.contract_size * sm.mid * 0.1

        settle_bal = self._balances.setdefault(sm.settle, {"free": 0.0, "used": 0.0, "total": 0.0})
        if sm.settle in USD_STABLECOINS:
            settle_bal["free"] = max(0.0, settle_bal["free"] - fee_usd)
            settle_bal["total"] = max(0.0, settle_bal["total"] - fee_usd)

    def fetch_order(self, id: Optional[str], symbol: Optional[str] = None, params: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        cloid = self._extract_cloid(params) or id
        for o in reversed(self._orders):
            if (id and o["id"] == id) or (cloid and o.get("clientOrderId") == cloid):
                return copy.deepcopy(o)
        raise _CompleteOrderHistoryMiss(f"OrderNotFound: {cloid or id}")

    def fetch_open_orders(self, symbol: Optional[str] = None, since: Optional[int] = None, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        res_sym = self._resolve_symbol(symbol) if symbol else None
        return [copy.deepcopy(o) for o in self._orders if o["status"] == "open" and (res_sym is None or o["symbol"] == res_sym)]

    def fetch_closed_orders(self, symbol: Optional[str] = None, since: Optional[int] = None, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        res_sym = self._resolve_symbol(symbol) if symbol else None
        return [copy.deepcopy(o) for o in self._orders if o["status"] != "open" and (res_sym is None or o["symbol"] == res_sym)]

    def cancel_order(self, id: Optional[str], symbol: Optional[str] = None, params: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        cloid = self._extract_cloid(params) or id
        for o in reversed(self._orders):
            if (id and o["id"] == id) or (cloid and o.get("clientOrderId") == cloid):
                if o["status"] == "open":
                    o["status"] = "canceled"
                    o["remaining"] = 0.0
                return copy.deepcopy(o)
        raise KeyError(f"OrderNotFound: {cloid or id}")

    def fetch_my_trades(self, symbol: Optional[str] = None, since: Optional[int] = None, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        res_sym = self._resolve_symbol(symbol) if symbol else None
        out = []
        for t in self._trades:
            if res_sym is not None and t["symbol"] != res_sym:
                continue
            if since is not None and t["timestamp"] < int(since):
                continue
            out.append(copy.deepcopy(t))
        return out

    def fetch_balance(self, params: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        if self._fail_balance_error is not None:
            raise self._fail_balance_error
        free_map = {c: v["free"] for c, v in self._balances.items()}
        used_map = {c: v["used"] for c, v in self._balances.items()}
        total_map = {c: v["total"] for c, v in self._balances.items()}
        info = dict(self._sensitive_info_noise)
        if self._unified_account_mode:
            info["userAbstraction"] = self._unified_account_mode
        out: Dict[str, Any] = {
            "free": free_map,
            "used": used_map,
            "total": total_map,
            "info": info,
        }
        for c, v in self._balances.items():
            out[c] = dict(v)
        return out

    def fetch_positions(self, symbols: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
        targets = {self._resolve_symbol(s) for s in symbols} if symbols else None
        out: List[Dict[str, Any]] = []
        for sym, pos in self._positions.items():
            if targets is not None and sym not in targets:
                continue
            sm = self._sim_markets[sym]
            signed = float(pos["signed_contracts"])
            if abs(signed) <= 1e-12:
                continue
            mark = float(pos["mark_price"])
            rec = {
                "symbol": sym,
                "contracts": abs(signed),
                "contractSize": sm.contract_size,
                "side": "long" if signed > 0 else "short",
                "notional": abs(signed) * sm.contract_size * mark,
                "markPrice": mark,
                "entryPrice": float(pos["entry_price"]),
                "unrealizedPnl": float(pos["unrealized_pnl"]),
                "initialMargin": float(pos["initial_margin"]),
                "marginAsset": pos["margin_asset"],
                "info": dict(self._sensitive_info_noise),
            }
            if pos.get("delta") is not None:
                rec["delta"] = float(pos["delta"])
            if pos.get("vertical") is not None:
                rec["vertical"] = str(pos["vertical"])
            out.append(rec)
        return out


# ------------------------------------------------------------------------------------------------ universal adapter
class UniversalCcxtAdapter(vs.MultiVenueAdapter):
    """Wraps any CCXT-compatible exchange (real or FakeCcxtExchange) behind APEX's MultiVenueAdapter spine.

    Guarantees:
    - `paper_only=True` by default; live real-exchange orders require explicit `allow_live=True` AND
      non-withdrawal API key verification.
    - `withdraw()` and `transfer()` unconditionally raise `WithdrawalForbiddenError`.
    - `CCXT_QUIET` (`{"builderFee": False, "refSet": True}`) applied automatically to Hyperliquid.
    - Fixed-point venue boundary via `ex.price_to_precision` and `ex.amount_to_precision`.
    - Durable pre-send `SentJournal` persistence and V02 lookup-before-resend reconciliation.
    - `VenueHealth` gating: blocks openings when `DEGRADED`/`HALTED`, NEVER blocks `reduce_only` or `cancel()`.
    - Isolated per-venue rate-limit tracker (`VenueRateLimiter`).
    """

    def __init__(
        self,
        exchange: Any,
        journal: vs.SentJournal,
        *,
        venue_name: Optional[str] = None,
        paper_only: bool = True,
        allow_live: bool = False,
        non_withdrawal_verified: bool = False,
        key_permission_checker: Optional[Callable[[Any], Mapping[str, Any]]] = None,
        max_book_age_ms: int = 30_000,
        clock_fn: Optional[Callable[[], int]] = None,
        default_symbol_map: Optional[Mapping[str, str]] = None,
    ) -> None:
        self.exchange = exchange
        self.journal = journal
        raw_id = venue_name or getattr(exchange, "id", "") or ""
        self.venue_name = str(raw_id).strip().lower()
        if not self.venue_name:
            raise ValueError("venue_name or exchange.id must be non-empty")

        self.paper_only = bool(paper_only)
        self.allow_live = bool(allow_live)
        self.non_withdrawal_verified = bool(non_withdrawal_verified)
        self._key_permission_checker = key_permission_checker
        self.max_book_age_ms = max(1_000, int(max_book_age_ms))
        self._is_simulated = bool(getattr(exchange, "is_simulated", False)) or isinstance(exchange, FakeCcxtExchange)
        if clock_fn is not None:
            self._clock_fn = clock_fn
        elif self._is_simulated and callable(getattr(exchange, "_clock_fn", None)):
            self._clock_fn = getattr(exchange, "_clock_fn")
        else:
            self._clock_fn = _now_ms_default
        self._symbol_map: Dict[str, str] = {str(k).upper(): str(v) for k, v in (default_symbol_map or {}).items()}

        # GROUND_TRUTH §1.1: enforce CCXT_QUIET automatically on Hyperliquid.
        if self.venue_name == "hyperliquid":
            self._apply_hyperliquid_quiet()

        # Fail closed on inconsistent mode flags immediately.
        if not self.paper_only and not self.allow_live:
            raise PaperOnlyModeError(
                f"{self.venue_name}: live mode requires BOTH paper_only=False AND allow_live=True"
            )
        if not self.paper_only and self.allow_live and not self._is_simulated:
            self.verify_non_withdrawal_capability()

        desc = exchange.describe() if hasattr(exchange, "describe") and callable(exchange.describe) else {}
        has_raw = getattr(exchange, "has", None) or (desc.get("has") if isinstance(desc, Mapping) else {}) or {}
        self.capabilities: Dict[str, str] = {str(k): _cap_state(v) for k, v in dict(has_raw).items()}

        rl_ms = getattr(exchange, "rateLimit", None)
        if rl_ms is None and isinstance(desc, Mapping):
            rl_ms = desc.get("rateLimit", 100.0)
        self.rate_limiter = VenueRateLimiter(self.venue_name, min_interval_ms=float(rl_ms or 100.0), clock_fn=self._clock_fn)

        self._health: vs.VenueHealth = vs.VenueHealth.UP
        self.health_reason: str = "ok"
        self._cloid_symbol: Dict[str, str] = {}
        self._cloid_venue_id: Dict[str, str] = {}
        self._submitted_in_process: set[str] = set()
        self._seen_trade_ids: set[str] = set()

        # Snapshot unresolved pre-existing intents/unknowns on boot so blind resend is blocked across restarts.
        self._boot_pending_cloids: set[str] = {
            str(rec["client_id"]) for rec in self.journal.pending_unknown(self.venue_name)
        }
        for (venue, cid), rec in self.journal.latest_by_id().items():
            if venue != self.venue_name:
                continue
            if rec.get("symbol") or rec.get("coin"):
                self._cloid_symbol[cid] = rec.get("symbol") or self._resolve_symbol(rec["coin"])
            if rec.get("venue_order_id"):
                self._cloid_venue_id[cid] = rec["venue_order_id"]

    # ---- safety walls (zero withdrawals, HL CCXT_QUIET, paper_only)
    def _apply_hyperliquid_quiet(self) -> None:
        opts = getattr(self.exchange, "options", None)
        if isinstance(opts, dict):
            opts.update(CCXT_QUIET)
        else:
            setattr(self.exchange, "options", dict(CCXT_QUIET))

    def withdraw(self, *args: Any, **kwargs: Any) -> Any:
        """Unconditionally forbidden: APEX adapters never expose or invoke withdrawals."""
        raise WithdrawalForbiddenError(
            f"{self.venue_name}: withdrawals are strictly forbidden in APEX adapters"
        )

    def transfer(self, *args: Any, **kwargs: Any) -> Any:
        """Unconditionally forbidden: APEX adapters never transfer funds off-account."""
        raise WithdrawalForbiddenError(
            f"{self.venue_name}: fund transfers are strictly forbidden in APEX adapters"
        )

    def verify_non_withdrawal_capability(self) -> Dict[str, Any]:
        """Verify that the wrapped exchange API key does NOT hold withdrawal permission.

        Raises `WithdrawalForbiddenError` if withdrawal permission is enabled or cannot be confirmed disabled.
        """
        perms: Optional[Mapping[str, Any]] = None
        if self._key_permission_checker is not None:
            perms = self._key_permission_checker(self.exchange)
        elif isinstance(getattr(self.exchange, "api_key_permissions", None), Mapping):
            perms = getattr(self.exchange, "api_key_permissions")

        if perms is not None:
            for k, v in perms.items():
                kl = str(k).lower().replace("-", "").replace("_", "")
                if any(wk.replace("_", "") == kl for wk in _WITHDRAW_PERMISSION_KEYS) and bool(v):
                    raise WithdrawalForbiddenError(
                        f"{self.venue_name}: API key permission {k!r}=True violates zero-withdrawal policy"
                    )
            has_explicit_false = any(
                str(k).lower().replace("-", "").replace("_", "") in ("withdraw", "enablewithdrawals", "canwithdraw", "withdrawal", "withdrawals")
                and v is False
                for k, v in perms.items()
            )
            if has_explicit_false or self.non_withdrawal_verified:
                return {"verified": True, "venue": self.venue_name, "permissions_checked": True}

        if self.non_withdrawal_verified and perms is None:
            return {"verified": True, "venue": self.venue_name, "permissions_checked": False}

        raise WithdrawalForbiddenError(
            f"{self.venue_name}: live mode refused without verified non-withdrawal API key capability"
        )

    def _assert_order_submission_authorized(self) -> None:
        if self._is_simulated:
            return
        if self.paper_only or not self.allow_live:
            raise PaperOnlyModeError(
                f"{self.venue_name}: order submission blocked (paper_only={self.paper_only}, allow_live={self.allow_live})"
            )
        self.verify_non_withdrawal_capability()

    def has_capability(self, name: str) -> str:
        return self.capabilities.get(name, "unsupported")

    def _require_capability(self, name: str) -> None:
        if self.has_capability(name) == "unsupported":
            raise VenueCapabilityError(f"{self.venue_name}: exchange does not support {name!r}")

    def _resolve_symbol(self, coin_or_symbol: str) -> str:
        raw = str(coin_or_symbol or "").strip()
        if not raw:
            raise ValueError(f"{self.venue_name}: symbol/coin must be non-empty")
        markets = getattr(self.exchange, "markets", None) or {}
        if raw in markets:
            return raw
        mapped = self._symbol_map.get(raw.upper())
        if mapped:
            return mapped
        base = _normalize_base_asset(raw)
        if base in self._symbol_map:
            return self._symbol_map[base]
        for sym, m in markets.items():
            if isinstance(m, Mapping) and str(m.get("base", "")).upper() == base:
                return str(sym)
            if _normalize_base_asset(str(sym)) == base:
                return str(sym)
        return raw

    def _journal_can_submit(self, client_id: str) -> Tuple[bool, str]:
        if isinstance(self.journal, UniversalSentJournal) or self.venue_name in vp.PROFILES:
            return self.journal.can_submit(self.venue_name, client_id)
        rec = self.journal.latest_by_id().get((self.venue_name, client_id))
        if rec is None:
            return True, "ok"
        st = str(rec.get("status") or "unknown")
        if st in self.journal.PENDING:
            return False, "unknown_outcome_lookup_required"
        if st in self.journal.TERMINAL_FILLED:
            return False, f"already_{st}"
        return False, f"id_already_used_{st}_use_new_leg_suffix"

    # ---- MultiVenueAdapter interface
    def client_id(self, cycle_id: str, coin: str, leg: str = "") -> str:
        return encode_ccxt_client_id(self.venue_name, cycle_id, coin, leg)

    def health(self) -> vs.VenueHealth:
        return self._health

    def set_health(self, health: vs.VenueHealth, reason: str = "") -> None:
        self._health = health
        self.health_reason = reason or health.value

    def instrument(self, symbol: str) -> vs.InstrumentSpec:
        sym = self._resolve_symbol(symbol)
        markets = getattr(self.exchange, "markets", None) or {}
        m = markets.get(sym, {}) if isinstance(markets, Mapping) else {}
        prec = m.get("precision", {}) if isinstance(m, Mapping) else {}
        limits = m.get("limits", {}) if isinstance(m, Mapping) else {}
        tick = float(prec.get("price") or 0.01)
        lot = float(prec.get("amount") or 0.001)
        min_notional = float((limits.get("cost") or {}).get("min") or 10.0)
        ct_val = float(m.get("contractSize") or 1.0)
        settle = str(m.get("settle") or m.get("quote") or "USDC").upper()
        return vs.InstrumentSpec(
            venue=self.venue_name,
            symbol=sym,
            tick_size=tick,
            lot_size=lot,
            min_notional=min_notional,
            contract_value=ct_val,
            margin_currency=settle,
        )

    def _map_order_lookup(
        self, client_id: str, order: Mapping[str, Any],
        prior_fill: float = 0.0, prior_avg: Optional[float] = None,
    ) -> vs.OrderLookup:
        raw_status = str(order.get("status") or "").lower()
        filled = float(order.get("filled") or 0.0)
        avg_px_raw = order.get("average") if order.get("average") is not None else order.get("price")
        avg_px = float(avg_px_raw) if (avg_px_raw is not None and filled > 0) else None
        if prior_fill > filled:
            filled, avg_px = prior_fill, prior_avg
        vid = str(order["id"]) if order.get("id") is not None else self._cloid_venue_id.get(client_id)
        if raw_status in ("closed", "filled"):
            st = "filled" if filled > 0 else "cancelled"
        elif raw_status in ("open", "partially_filled"):
            st = "open"
        elif raw_status in ("canceled", "cancelled", "expired"):
            st = "cancelled"
        elif raw_status == "rejected":
            st = "rejected"
        else:
            st = "unknown"
        detail = ""
        info = order.get("info")
        if isinstance(info, Mapping) and info.get("reason"):
            detail = str(info["reason"])
        if vid:
            self._cloid_venue_id[client_id] = vid
        return vs.OrderLookup(
            client_id=client_id,
            status=st,
            filled_qty=filled,
            avg_px=avg_px,
            venue_order_id=vid,
            detail=detail,
        )

    def lookup(self, client_id: str) -> vs.OrderLookup:
        """Resolve by identity. A missing page or unverified client-ID lookup proves no absence."""
        cid = str(client_id)
        rec = self.journal.latest_by_id().get((self.venue_name, cid), {})
        sym = self._cloid_symbol.get(cid)
        vid = self._cloid_venue_id.get(cid) or rec.get("venue_order_id")
        prior_fill = float(rec.get("filled_qty") or 0.0)
        prior_avg = rec.get("avg_px")
        known_trades = dict(rec.get("trade_fills") or {})
        direct_absence = False
        detail = "order_state_not_confirmed"

        def matches(row: Mapping[str, Any], order_key: str) -> bool:
            row_symbol = row.get("symbol")
            order_id = row.get(order_key)
            if sym and row_symbol and sym != row_symbol:
                return False
            row_cid = str(row.get("clientOrderId") or "")
            if row_cid and row_cid != cid:
                return False
            if vid and order_id:
                return str(order_id) == vid
            return row_cid == cid

        fetch_order = self.has_capability("fetchOrder")
        if fetch_order != "unsupported" and hasattr(self.exchange, "fetch_order"):
            try:
                order = self.exchange.fetch_order(vid or cid, sym, {} if vid else {"clientOrderId": cid})
                if isinstance(order, Mapping) and matches(order, "id"):
                    found = self._map_order_lookup(cid, order, prior_fill, prior_avg)
                    if found.status != "unknown":
                        return found
                    vid = found.venue_order_id or vid
                    prior_fill, prior_avg = found.filled_qty, found.avg_px
            except Exception as e:
                history_complete = isinstance(e, _CompleteOrderHistoryMiss)
                order_not_found = any(cls.__name__ == "OrderNotFound" for cls in type(e).__mro__)
                direct_absence = fetch_order == "supported" and (history_complete or bool(vid and order_not_found))
                detail = f"{type(e).__name__}: {e}"

        for capability, method in (("fetchOpenOrders", "fetch_open_orders"),
                                   ("fetchClosedOrders", "fetch_closed_orders")):
            fetch = getattr(self.exchange, method, None)
            if self.has_capability(capability) == "unsupported" or fetch is None:
                continue
            try:
                for order in fetch(sym) or []:
                    if isinstance(order, Mapping) and matches(order, "id"):
                        found = self._map_order_lookup(cid, order, prior_fill, prior_avg)
                        if found.status != "unknown":
                            return found
                        vid = found.venue_order_id or vid
                        prior_fill, prior_avg = found.filled_qty, found.avg_px
            except Exception as e:
                detail = f"{type(e).__name__}: {e}"

        # Accumulate stable trade IDs across pages and restarts before checking the wire quantity.
        full_fill = False
        if self.has_capability("fetchMyTrades") != "unsupported" and hasattr(self.exchange, "fetch_my_trades"):
            try:
                trades = self.exchange.fetch_my_trades(sym) or []
                matched = [t for t in trades if isinstance(t, Mapping) and matches(t, "order")]
                order_ids = {str(t["order"]) for t in matched if t.get("order")}
                if matched and len(order_ids) <= 1:
                    vid = next(iter(order_ids), vid)
                    anonymous: List[Tuple[Decimal, Optional[Decimal]]] = []
                    for trade in matched:
                        amount = _positive_float(trade.get("amount"))
                        if amount is None:
                            continue
                        price = _positive_float(trade.get("price"))
                        if trade.get("id"):
                            trade_id = str(trade["id"])
                            fill = known_trades.setdefault(trade_id, [str(trade["amount"]), ""])
                            if not fill[1] and price is not None:
                                fill[1] = str(trade["price"])
                        else:
                            anonymous.append((Decimal(str(amount)), Decimal(str(price)) if price is not None else None))
                    fills = [(Decimal(qty), Decimal(price) if price else None) for qty, price in known_trades.values()]
                    total_qty = sum((qty for qty, _ in fills), Decimal(0))
                    # An anonymous fill can duplicate an identified trade.
                    largest = max(anonymous, key=lambda fill: fill[0], default=None)
                    if largest is not None and largest[0] > total_qty:
                        fills, total_qty = [largest], largest[0]
                    if total_qty > 0 and float(total_qty) >= prior_fill:
                        if all(price is not None for _, price in fills):
                            total_value = sum(qty * price for qty, price in fills if price is not None)
                            prior_avg = float(total_value / total_qty)
                        elif float(total_qty) > prior_fill:
                            prior_avg = None
                        prior_fill = float(total_qty)
                    sent_qty = rec.get("sent_qty")
                    full_fill = sent_qty is not None and total_qty == Decimal(str(sent_qty)) > 0
                    detail = "resolved_via_trades" if full_fill else "trade_history_mentions_order"
            except Exception as e:
                detail = f"{type(e).__name__}: {e}"

        if full_fill:
            status = "filled"
        elif prior_fill > 0 or rec.get("status") == "partially_filled_unknown":
            status = "partially_filled_unknown"
            if direct_absence:
                detail = "conflicting_order_not_found_with_partial_fill"
        elif direct_absence:
            status = "not_found"
            detail = "authoritative_order_lookup_not_found"
        else:
            status = "unknown"
        if vid:
            self._cloid_venue_id[cid] = vid
        return vs.OrderLookup(cid, status, prior_fill, prior_avg, vid, detail, trade_fills=known_trades or None)

    def open_orders(self) -> List[Dict[str, Any]]:
        self._require_capability("fetchOpenOrders")
        raw = self.exchange.fetch_open_orders()
        if not isinstance(raw, list) or any(not isinstance(o, Mapping) for o in raw):
            raise ValueError("expected an open-order list")
        return [scrub_sensitive_fields(o) for o in raw]

    def fills(self, since_ms: int) -> List[Dict[str, Any]]:
        self._require_capability("fetchMyTrades")
        raw = self.exchange.fetch_my_trades(None, int(since_ms)) or []
        out: List[Dict[str, Any]] = []
        for t in raw:
            if not isinstance(t, Mapping):
                continue
            tid = str(t.get("id") or "")
            if tid:
                self._seen_trade_ids.add(tid)
            out.append(scrub_sensitive_fields(t))
        return out

    def cancel(self, client_id: str) -> bool:
        """Cancel an open order; NEVER blocked by VenueHealth.DEGRADED/HALTED or opening rate-limit backoff."""
        self._require_capability("cancelOrder")
        cid = str(client_id)
        sym = self._cloid_symbol.get(cid)
        vid = self._cloid_venue_id.get(cid)
        try:
            res = self.exchange.cancel_order(vid or cid, sym, {} if vid else {"clientOrderId": cid})
            if not isinstance(res, Mapping):
                return False
            rec = self.journal.latest_by_id().get((self.venue_name, cid), {})
            lk = self._map_order_lookup(cid, res, float(rec.get("filled_qty") or 0.0), rec.get("avg_px"))
            self.journal.record_outcome(
                self.venue_name,
                cid,
                lk.status,
                filled_qty=lk.filled_qty,
                avg_px=lk.avg_px,
                detail="cancelled_by_adapter",
                now_ms=self._clock_fn(),
                venue_order_id=lk.venue_order_id or vid,
                trade_fills=rec.get("trade_fills"),
            )
            if lk.status not in self.journal.PENDING:
                self._boot_pending_cloids.discard(cid)
            return lk.status in ("cancelled", "filled")
        except Exception:
            return False

    def _quantize_order_boundary(self, symbol: str, side: str, qty: float, limit_px: float) -> Tuple[str, str, float]:
        """GROUND_TRUTH §0.2: ALWAYS round via exchange.price_to_precision & amount_to_precision."""
        if not hasattr(self.exchange, "price_to_precision") or not hasattr(self.exchange, "amount_to_precision"):
            raise VenueCapabilityError(
                f"{self.venue_name}: exchange missing price_to_precision / amount_to_precision"
            )
        px_str = str(self.exchange.price_to_precision(symbol, limit_px))
        qty_str = str(self.exchange.amount_to_precision(symbol, qty))
        try:
            px_dec = Decimal(px_str)
            bound = Decimal(str(limit_px))
            qty_dec = Decimal(qty_str)
        except InvalidOperation as e:
            raise ValueError(f"{self.venue_name}: non-decimal precision output px={px_str!r}, qty={qty_str!r}") from e
        if not px_dec.is_finite() or px_dec <= 0 or not bound.is_finite() or bound <= 0:
            raise ValueError(f"{self.venue_name}: invalid rounded price {px_str!r}")
        if not qty_dec.is_finite() or qty_dec < 0:
            raise ValueError(f"{self.venue_name}: invalid rounded qty {qty_str!r}")
        buy = side == "buy"
        if (buy and px_dec > bound) or (not buy and px_dec < bound):
            market = (getattr(self.exchange, "markets", None) or {}).get(symbol, {})
            precision = (market.get("precision") or {}).get("price")
            simulated = getattr(self.exchange, "_sim_markets", {}).get(symbol)
            mode = getattr(self.exchange, "precisionMode", None)
            # CCXT precision modes: decimal places (2), significant digits (3), tick size (4).
            if simulated is not None and simulated.sig_figs is not None:
                step = Decimal(10) ** max(bound.adjusted() - simulated.sig_figs + 1, -6)
            elif precision is None:
                raise ValueError("precision cannot preserve limit price bound")
            elif mode == 3:
                step = Decimal(10) ** (bound.adjusted() - int(precision) + 1)
            elif mode == 2:
                step = Decimal(10) ** -int(precision)
            else:
                step = Decimal(str(precision))
            if not step.is_finite() or step <= 0:
                raise ValueError("precision cannot preserve limit price bound")
            candidate = _quantize_to_step(bound, step, ROUND_FLOOR if buy else ROUND_CEILING)
            px_str = str(self.exchange.price_to_precision(symbol, candidate))
            px_dec = Decimal(px_str)
            if not px_dec.is_finite() or px_dec <= 0 or (buy and px_dec > bound) or (not buy and px_dec < bound):
                raise ValueError("precision cannot preserve limit price bound")
        return px_str, qty_str, float(qty_dec)

    def submit(
        self,
        client_id: str,
        coin: str,
        side: str,
        qty: float,
        limit_px: float,
        reduce_only: bool,
        *,
        tif: Optional[str] = None,
    ) -> vs.OrderLookup:
        """MultiVenueAdapter.submit enforcing paper_only/allow_live, VenueHealth, precision, and SentJournal V02."""
        # 1. Paper-only & zero-withdrawal authorization wall (fail closed before anything else).
        self._assert_order_submission_authorized()

        # 2. VenueHealth gate: blocks openings when DEGRADED/HALTED; NEVER blocks reduce_only.
        ok_h, why_h = vs.may_send_in_health(self.health(), reduce_only)
        if not ok_h:
            return vs.OrderLookup(client_id=client_id, status="rejected", detail=why_h)

        # 3. Per-venue isolated rate-limit backoff (openings only; reductions always allowed).
        if not reduce_only and self.rate_limiter.is_opening_throttled():
            return vs.OrderLookup(client_id=client_id, status="rejected", detail="rate_limit_backoff_active")

        # 4. Capability check.
        self._require_capability("createOrder")

        # 5. Sanitize/verify cloid & V02 SentJournal guard.
        cid = sanitize_client_id(self.venue_name, client_id)
        if cid in self._boot_pending_cloids or cid in self._submitted_in_process:
            return vs.OrderLookup(client_id=cid, status="rejected", detail="unknown_outcome_lookup_required")

        records = self.journal.latest_by_id()
        latest = records.get((self.venue_name, cid))
        # A bare intent may come from the generic submit_idempotent wrapper immediately before this call.
        if latest is not None and (latest.get("status") != "intent" or "sent_qty" in latest):
            allowed, reason = self._journal_can_submit(cid)
            if not allowed:
                return vs.OrderLookup(client_id=cid, status="rejected", detail=reason)

        if not reduce_only and any(
            venue == self.venue_name and other_cid != cid and rec.get("status") in self.journal.PENDING
            for (venue, other_cid), rec in records.items()
        ):
            return vs.OrderLookup(client_id=cid, status="rejected", detail="unknown_outcome_lookup_required")

        sym = self._resolve_symbol(coin)
        side = str(side).lower()
        if side not in ("buy", "sell"):
            return vs.OrderLookup(client_id=cid, status="rejected", detail="invalid_order_side")
        try:
            px_str, qty_str, q_qty = self._quantize_order_boundary(sym, side, qty, limit_px)
        except (ValueError, InvalidOperation) as e:
            return vs.OrderLookup(client_id=cid, status="rejected", detail=str(e))
        if q_qty <= 0.0:
            return vs.OrderLookup(client_id=cid, status="rejected", detail="qty_rounded_to_zero")

        self._cloid_symbol[cid] = sym
        self._submitted_in_process.add(cid)

        # Persist the resolved instrument and exact wire quantity before calling create_order.
        self.journal.record_intent(
            self.venue_name, cid, coin, side, q_qty, reduce_only,
            now_ms=self._clock_fn(), symbol=sym, wire_qty=qty_str,
        )

        # 8. Build venue-specific params (including CCXT_QUIET on Hyperliquid).
        params: Dict[str, Any] = {
            "clientOrderId": cid,
            "reduceOnly": bool(reduce_only),
        }
        if tif is not None:
            params["timeInForce"] = tif
        if self.venue_name == "hyperliquid":
            self._apply_hyperliquid_quiet()
            params["cloid"] = cid
        elif self.venue_name in ("okx", "okxus", "myokx"):
            params["clOrdId"] = cid
        elif self.venue_name in ("gate", "gateio"):
            params["text"] = cid

        try:
            raw = self.exchange.create_order(sym, "limit", side, qty_str, px_str, params)
        except VenueRateLimitError as e:
            self.rate_limiter.record_429(e.retry_after_ms)
            self.set_health(vs.VenueHealth.DEGRADED, f"rate_limited_429: {e}")
            self.journal.record_outcome(
                self.venue_name,
                cid,
                "unknown",
                detail=f"VenueRateLimitError: {e}",
                now_ms=self._clock_fn(),
            )
            raise
        except Exception as e:
            self.journal.record_outcome(
                self.venue_name,
                cid,
                "unknown",
                detail=f"{type(e).__name__}: {e}",
                now_ms=self._clock_fn(),
            )
            raise

        self.rate_limiter.record_success()
        lk = self._map_order_lookup(cid, raw if isinstance(raw, Mapping) else {})
        self.journal.record_outcome(
            self.venue_name, cid, lk.status, filled_qty=lk.filled_qty, avg_px=lk.avg_px,
            detail=lk.detail or f"px={px_str},qty={qty_str}", now_ms=self._clock_fn(),
            venue_order_id=lk.venue_order_id,
        )
        return lk

    def submit_order(
        self,
        cycle_id: str,
        coin: str,
        side: str,
        qty: float,
        limit_px: float,
        reduce_only: bool = False,
        leg: str = "",
        *,
        tif: Optional[str] = None,
    ) -> Tuple[bool, str, Optional[vs.OrderLookup]]:
        """High-level idempotent submit wrapper safe for any CCXT venue (even with plain SentJournal)."""
        self._assert_order_submission_authorized()
        ok_h, why_h = vs.may_send_in_health(self.health(), reduce_only)
        if not ok_h:
            return False, why_h, None
        cid = self.client_id(cycle_id, coin, leg)
        ok_j, why_j = self._journal_can_submit(cid)
        if not ok_j:
            return False, why_j, None
        if cid in self._boot_pending_cloids or cid in self._submitted_in_process:
            return False, "unknown_outcome_lookup_required", None

        try:
            res = self.submit(cid, coin, side, qty, limit_px, reduce_only, tif=tif)
        except Exception as e:
            return False, f"submit_uncertain_{type(e).__name__}", None
        if res.detail == "unknown_outcome_lookup_required":
            return False, res.detail, None
        return res.status in ("filled", "open"), res.status, res

    def reconcile_unknown(self) -> List[vs.OrderLookup]:
        """Resolve all pending/unknown client IDs on this venue via lookup() before any retry."""
        resolved = vs.reconcile_unknown(self, self.journal)
        for lk in resolved:
            if lk.status not in self.journal.PENDING:
                self._boot_pending_cloids.discard(lk.client_id)
        return resolved

    def halt(self, reason: str) -> Dict[str, Any]:
        """HALT venue: block all new openings and cancel own resting open orders."""
        self.set_health(vs.VenueHealth.HALTED, reason)
        cancelled: List[str] = []
        errors: List[str] = []
        for order in self._open_orders_for_emergency(errors, "enumerate_open_orders") or []:
            cid = str(order.get("clientOrderId") or order.get("id") or "")
            if cid and order.get("id"):
                self._cloid_venue_id[cid] = str(order["id"])
            if cid and order.get("symbol"):
                self._cloid_symbol[cid] = str(order["symbol"])
            try:
                if cid and self.cancel(cid):
                    cancelled.append(cid)
                else:
                    errors.append(f"cancel_not_confirmed:{cid or 'missing_order_id'}")
            except Exception as e:
                errors.append(f"cancel:{cid}:{type(e).__name__}:{e}")
        return {
            "venue": self.venue_name,
            "health": self._health.value,
            "reason": reason,
            "cancelled": cancelled,
            "errors": errors,
        }

    def _positions_for_flatten(self, errors: List[str], phase: str) -> Optional[List[Dict[str, Any]]]:
        try:
            self._require_capability("fetchPositions")
            positions = self.exchange.fetch_positions()
            if not isinstance(positions, list):
                raise ValueError("expected a position list")
            held = []
            for position in positions:
                qty = float(position["contracts"])
                if not math.isfinite(qty) or (qty != 0.0 and not position.get("symbol")):
                    raise ValueError("position has invalid contracts or missing symbol")
                if qty != 0.0:
                    held.append(position)
            return held
        except Exception as e:
            errors.append(f"{phase}:{type(e).__name__}:{e}")
            return None

    def flatten(self, reason: str) -> Dict[str, Any]:
        """Submit reduce-only IOC closes, then verify positions and working orders independently."""
        halt_info = self.halt(reason)
        errors = halt_info["errors"]
        closed: List[Dict[str, Any]] = []
        positions = self._positions_for_flatten(errors, "enumerate_positions")
        cycle_id = self.journal.close_cycle_id(self.venue_name) if positions else ""
        for idx, position in enumerate(positions or []):
            sym = str(position["symbol"])
            contracts = abs(float(position["contracts"]))
            side = str(position.get("side") or "").lower()
            try:
                mark = float(position.get("markPrice") or position.get("entryPrice") or 0.0)
                if not math.isfinite(mark) or mark <= 0.0 or side not in ("long", "short"):
                    raise ValueError("position lacks an executable mark or direction")
                close_side = "sell" if side == "long" else "buy"
                limit_px = mark * (0.95 if close_side == "sell" else 1.05)
                ok, status, lookup = self.submit_order(
                    cycle_id, sym, close_side, contracts, limit_px, reduce_only=True, leg=f"flt-{idx}", tif="IOC",
                )
                if lookup is not None and (ok or lookup.filled_qty > 0):
                    closed.append({"symbol": sym, "status": status, "filled_qty": lookup.filled_qty,
                                   "client_id": lookup.client_id})
                else:
                    errors.append(f"close:{sym}:{status}")
            except Exception as e:
                errors.append(f"close:{sym}:{type(e).__name__}:{e}")

        remaining = self._positions_for_flatten(errors, "verify_positions")
        open_orders = self._open_orders_for_emergency(errors, "verify_open_orders")
        residual = None if remaining is None else []
        for position in remaining or []:
            sym = str(position["symbol"])
            contracts = abs(float(position["contracts"]))
            reported_notional = _finite_float(position.get("notional"))
            notional = abs(reported_notional) if reported_notional else None
            if notional is None:
                mark = _positive_float(position.get("markPrice"))
                market = (getattr(self.exchange, "markets", None) or {}).get(sym, {})
                ct_size = _positive_float(position.get("contractSize")) or _positive_float(market.get("contractSize"))
                if mark is not None and ct_size is not None:
                    notional = contracts * ct_size * mark
            residual.append({"symbol": sym, "side": position.get("side"), "contracts": contracts,
                             "notional_usd": notional})
        return {
            **halt_info,
            "closed": closed,
            "unclosed": sorted({position["symbol"] for position in residual or []}),
            "remaining_positions": residual,
            "remaining_notional_usd": (
                sum(position["notional_usd"] for position in residual)
                if residual is not None and all(position["notional_usd"] is not None for position in residual)
                else None
            ),
            "open_order_count": len(open_orders) if open_orders is not None else None,
            "flattened": remaining == [] and open_orders == [],
        }

    # ---- read-only market data & wallet telemetry
    def fetch_l2_book(self, coin_or_symbol: str, limit: int = 20) -> Dict[str, Any]:
        """Fetch L2 order book and enforce staleness / crossed-book health checks (GROUND_TRUTH §0.2 & §0.3)."""
        sym = self._resolve_symbol(coin_or_symbol)
        if self.has_capability("fetchL2OrderBook") != "unsupported" and hasattr(self.exchange, "fetch_l2_order_book"):
            book = self.exchange.fetch_l2_order_book(sym, limit)
        elif self.has_capability("fetchOrderBook") != "unsupported" and hasattr(self.exchange, "fetch_order_book"):
            book = self.exchange.fetch_order_book(sym, limit)
        else:
            raise VenueCapabilityError(f"{self.venue_name}: L2 order book unsupported")

        recv_ms = self._clock_fn()
        exchange_ts = _positive_float(book.get("timestamp"))
        event_ms = int(exchange_ts) if exchange_ts is not None else None
        bids = list(book.get("bids") or [])
        asks = list(book.get("asks") or [])
        best_bid = float(bids[0][0]) if bids else 0.0
        best_ask = float(asks[0][0]) if asks else 0.0
        age_ms = recv_ms - event_ms if event_ms is not None else None

        stale = age_ms is not None and age_ms > self.max_book_age_ms
        crossed = best_bid <= 0.0 or best_ask <= 0.0 or best_bid >= best_ask
        if stale:
            self.set_health(vs.VenueHealth.DEGRADED, f"stale_book_age_ms={age_ms}")
        elif crossed:
            self.set_health(vs.VenueHealth.DEGRADED, f"crossed_book bid={best_bid} ask={best_ask}")

        return {
            "venue": self.venue_name,
            "symbol": sym,
            "event_ms": event_ms,
            "exchange_ts_ms": event_ms,
            "exchange_clock_verified": event_ms is not None,
            "recv_ms": recv_ms,
            "age_ms": age_ms,
            "best_bid": best_bid,
            "best_ask": best_ask,
            "bids": bids,
            "asks": asks,
            "stale": stale,
            "crossed": crossed,
        }

    def fetch_funding_rate(self, coin_or_symbol: str) -> Dict[str, Any]:
        """Fetch funding rate using fetchFundingRate or fetchFundingRates according to venue capability."""
        sym = self._resolve_symbol(coin_or_symbol)
        if self.has_capability("fetchFundingRate") != "unsupported" and hasattr(self.exchange, "fetch_funding_rate"):
            raw = self.exchange.fetch_funding_rate(sym)
        elif self.has_capability("fetchFundingRates") != "unsupported" and hasattr(self.exchange, "fetch_funding_rates"):
            rates = self.exchange.fetch_funding_rates([sym]) or {}
            raw = rates.get(sym) or (next(iter(rates.values())) if rates else {})
        else:
            raise VenueCapabilityError(f"{self.venue_name}: funding rate unsupported")
        return scrub_sensitive_fields(dict(raw or {}))

    def read_wallet_raw(self) -> Dict[str, Any]:
        """Pure read-only fetch of balances, positions, and market marks for wallet aggregation."""
        self._require_capability("fetchBalance")
        bal = self.exchange.fetch_balance() or {}
        raw_positions: List[Dict[str, Any]] = []
        if self.has_capability("fetchPositions") != "unsupported" and hasattr(self.exchange, "fetch_positions"):
            raw_positions = list(self.exchange.fetch_positions() or [])
        info = bal.get("info") if isinstance(bal, Mapping) else {}
        user_abstraction = str(info.get("userAbstraction") or "") if isinstance(info, Mapping) else ""
        marks: Dict[str, float] = {}
        positions: List[Dict[str, Any]] = []
        markets = getattr(self.exchange, "markets", None) or {}
        for position in raw_positions:
            if not isinstance(position, Mapping):
                continue
            symbol = str(position.get("symbol") or "")
            base = _normalize_base_asset(symbol)
            vertical = _infer_position_vertical(self.venue_name, symbol, {**markets.get(symbol, {}), **position})
            positions.append(scrub_sensitive_fields({**position, "vertical": vertical}))
            if vertical == "option":
                mark = _option_underlying_mark(position)
            elif vertical != "future":
                mark = _positive_float(position.get("markPrice"))
            else:
                continue
            if base and mark is not None:
                marks.setdefault(base, mark)
        for sm in getattr(self.exchange, "_sim_markets", {}).values():
            vertical = _infer_position_vertical(self.venue_name, sm.symbol, markets.get(sm.symbol, {}))
            mark = _positive_float(sm.mid)
            if vertical not in ("option", "future") and mark is not None:
                marks.setdefault(sm.base, mark)
        return {
            "venue": self.venue_name,
            "health": self.health(),
            "balance": scrub_sensitive_fields(bal),
            "positions": positions,
            "user_abstraction": user_abstraction,
            "marks": marks,
        }


# ------------------------------------------------------------------------------------------------ wallet aggregator
class MultiVenueWalletAggregator:
    """Pure read-only consolidated balance, equity, margin, and exposure aggregator across N CCXT adapters.

    Normalizes USDT/USDC/USD stablecoins and coin-margined balances (BTC/ETH/SOL/etc.) into USD,
    computes per-venue concentration shares and cross-venue net/gross asset exposure without netting
    margin across venues, integrates with `CrossVenueRiskBook`, and strictly scrubs sensitive fields.
    """

    def __init__(
        self,
        *,
        max_venue_share: float = 0.70,
        max_venue_margin_use: float = 0.80,
        stablecoin_pegs: Optional[Mapping[str, float]] = None,
    ) -> None:
        self.max_venue_share = float(max_venue_share)
        self.max_venue_margin_use = float(max_venue_margin_use)
        self.stablecoin_pegs: Dict[str, float] = {c: 1.0 for c in USD_STABLECOINS}
        if stablecoin_pegs:
            for k, v in stablecoin_pegs.items():
                self.stablecoin_pegs[str(k).upper()] = float(v)

    def _currency_price_usd(
        self,
        currency: str,
        venue_marks: Mapping[str, float],
        global_marks: Mapping[str, float],
        price_overrides: Mapping[str, float],
    ) -> Optional[float]:
        c = str(currency).upper()
        if c in price_overrides:
            return float(price_overrides[c])
        if c in self.stablecoin_pegs:
            return float(self.stablecoin_pegs[c])
        if _positive_float(venue_marks.get(c)) is not None:
            return float(venue_marks[c])
        if _positive_float(global_marks.get(c)) is not None:
            return float(global_marks[c])
        return None

    def aggregate_wallets(
        self,
        adapters: Sequence[UniversalCcxtAdapter],
        *,
        price_overrides: Optional[Mapping[str, float]] = None,
    ) -> Dict[str, Any]:
        overrides = {str(k).upper(): float(v) for k, v in (price_overrides or {}).items()}
        raw_reads: List[Dict[str, Any]] = []
        errors: Dict[str, str] = {}
        global_marks: Dict[str, float] = {}

        # Pass 1: isolated read-only fetch across all adapters (fault on one venue never aborts others).
        for ad in adapters:
            try:
                data = ad.read_wallet_raw()
                raw_reads.append(data)
                for base, px in data.get("marks", {}).items():
                    if _positive_float(px) is not None and base not in global_marks:
                        global_marks[base] = float(px)
            except Exception as e:
                errors[ad.venue_name] = f"{type(e).__name__}: {e}"

        # Pass 2: normalize balances, margin, and positions per venue.
        per_venue: Dict[str, Dict[str, Any]] = {}
        venue_snapshots: List[vs.VenueSnapshot] = []
        net_by_asset: Dict[str, float] = {}
        gross_by_asset: Dict[str, float] = {}
        net_by_vertical: Dict[str, float] = {}
        gross_by_vertical: Dict[str, float] = {}
        unpriced_assets: Dict[str, List[str]] = {}
        unpriced_positions: Dict[str, List[str]] = {}

        for data in raw_reads:
            vname = str(data["venue"])
            health: vs.VenueHealth = data["health"]
            bal = data["balance"]
            positions = data["positions"]
            vmarks = data.get("marks") or {}
            user_abs = str(data.get("user_abstraction") or "")

            totals = bal.get("total") if isinstance(bal.get("total"), Mapping) else {}
            frees = bal.get("free") if isinstance(bal.get("free"), Mapping) else {}
            useds = bal.get("used") if isinstance(bal.get("used"), Mapping) else {}

            balances_norm: Dict[str, Dict[str, float]] = {}
            spot_usd: Dict[str, float] = {}
            equity_usd = 0.0
            free_usd = 0.0
            used_bal_usd = 0.0

            # GROUND_TRUTH §1.1: Hyperliquid unifiedAccount -> equity = spot USDC, never double-count perp accountValue.
            unified_hl = (vname == "hyperliquid" and user_abs == "unifiedAccount")
            for cur, raw_tot in totals.items():
                cu = str(cur).upper()
                if unified_hl and cu in ("PERP_USDC", "HL_PERP_ACCOUNT_VALUE"):
                    continue
                tot_amt = float(raw_tot or 0.0)
                free_amt = float(frees.get(cur, 0.0) or 0.0)
                used_amt = float(useds.get(cur, 0.0) or 0.0)
                if abs(tot_amt) <= 1e-12 and abs(free_amt) <= 1e-12 and abs(used_amt) <= 1e-12:
                    continue
                px = self._currency_price_usd(cu, vmarks, global_marks, overrides)
                if px is None:
                    unpriced_assets.setdefault(vname, []).append(cu)
                    continue
                val_usd = tot_amt * px
                free_val = free_amt * px
                used_val = used_amt * px
                balances_norm[cu] = {
                    "total": round(tot_amt, 8),
                    "free": round(free_amt, 8),
                    "used": round(used_amt, 8),
                    "price_usd": round(px, 6),
                    "usd_value": round(val_usd, 2),
                }
                if cu not in self.stablecoin_pegs and val_usd != 0.0:
                    spot_usd[cu] = val_usd
                equity_usd += val_usd
                free_usd += free_val
                used_bal_usd += used_val

            pos_margin_usd = 0.0
            upnl_usd = 0.0
            venue_positions_usd: Dict[str, float] = {}
            venue_vertical_gross: Dict[str, float] = {}
            venue_vertical_net: Dict[str, float] = {}

            def add_exposure(base: str, vertical: str, signed_usd: float) -> None:
                venue_positions_usd[base] = venue_positions_usd.get(base, 0.0) + signed_usd
                net_by_asset[base] = net_by_asset.get(base, 0.0) + signed_usd
                gross_by_asset[base] = gross_by_asset.get(base, 0.0) + abs(signed_usd)
                venue_vertical_gross[vertical] = venue_vertical_gross.get(vertical, 0.0) + abs(signed_usd)
                venue_vertical_net[vertical] = venue_vertical_net.get(vertical, 0.0) + signed_usd
                gross_by_vertical[vertical] = gross_by_vertical.get(vertical, 0.0) + abs(signed_usd)
                net_by_vertical[vertical] = net_by_vertical.get(vertical, 0.0) + signed_usd

            for base, signed_usd in spot_usd.items():
                add_exposure(base, "spot", signed_usd)

            for p in positions:
                if not isinstance(p, Mapping):
                    continue
                signed_contracts = float(p.get("contracts") or 0.0)
                contracts = abs(signed_contracts)
                if contracts <= 1e-12:
                    continue
                sym = str(p.get("symbol") or "")
                base = _normalize_base_asset(sym)
                ct_val = float(p.get("contractSize") or 1.0)
                mark = self._currency_price_usd(base, vmarks, global_marks, overrides)
                vert = _infer_position_vertical(vname, sym, p)
                position_mark = _positive_float(p.get("markPrice"))
                raw_notional = abs(float(p.get("notional") or contracts * ct_val * (
                    position_mark or (mark if vert != "option" else None) or 0.0
                )))
                side = str(p.get("side") or ("short" if signed_contracts < 0 else "long")).lower()
                sign = -1.0 if side == "short" else 1.0

                if vert == "option":
                    # First-order USD delta uses base units times the underlying USD mark.
                    underlying_mark = _option_underlying_mark(p) or _positive_float(mark)
                    delta = _finite_float(p.get("delta"))
                    if underlying_mark is None or delta is None:
                        unpriced_positions.setdefault(vname, []).append(sym)
                    else:
                        add_exposure(base, vert, sign * contracts * ct_val * underlying_mark * delta)
                elif vert != "spot" or (base not in balances_norm and base not in self.stablecoin_pegs):
                    # A spot position mirrored in wallet inventory has already been counted.
                    add_exposure(base, vert, sign * raw_notional)

                margin_asset = str(p.get("marginAsset") or "USD").upper()
                margin_px = self._currency_price_usd(margin_asset, vmarks, global_marks, overrides) or 1.0
                init_margin = float(p.get("initialMargin") or 0.0)
                # If margin_asset is coin-margined and initialMargin looks denominated in base coin, scale;
                # FakeCcxtExchange & USD-M exchanges report initialMargin in USD when settle is USD stable.
                pos_margin_usd += init_margin if margin_asset in USD_STABLECOINS else (init_margin * margin_px if init_margin < raw_notional * 0.05 else init_margin)
                upnl_usd += float(p.get("unrealizedPnl") or 0.0)

            margin_used_usd = max(used_bal_usd, pos_margin_usd)
            margin_use = (margin_used_usd / equity_usd) if equity_usd > 0 else (1.0 if margin_used_usd > 0 else 0.0)
            gross_v = sum(venue_vertical_gross.values())
            net_v = sum(venue_positions_usd.values())

            per_venue[vname] = {
                "equity_usd": round(equity_usd, 2),
                "free_usd": round(free_usd, 2),
                "margin_used_usd": round(margin_used_usd, 2),
                "margin_use": round(margin_use, 4),
                "unrealized_pnl_usd": round(upnl_usd, 2),
                "gross_exposure_usd": round(gross_v, 2),
                "net_exposure_usd": round(net_v, 2),
                "positions_usd": {k: round(v, 2) for k, v in sorted(venue_positions_usd.items()) if abs(v) > 1e-6},
                "vertical_exposure_usd": {
                    k: {"gross": round(venue_vertical_gross.get(k, 0.0), 2), "net": round(venue_vertical_net.get(k, 0.0), 2)}
                    for k in ALL_VERTICALS
                    if abs(venue_vertical_gross.get(k, 0.0)) > 1e-6 or abs(venue_vertical_net.get(k, 0.0)) > 1e-6
                },
                "balances": balances_norm,
                "health": health.value,
                "unified_account_mode": user_abs or "standard",
            }
            venue_snapshots.append(
                vs.VenueSnapshot(
                    venue=vname,
                    equity_usd=equity_usd,
                    margin_used_usd=margin_used_usd,
                    positions_usd=venue_positions_usd,
                    health=health,
                )
            )

        total_equity_usd = sum(max(0.0, s.equity_usd) for s in venue_snapshots)
        total_margin_used_usd = sum(max(0.0, s.margin_used_usd) for s in venue_snapshots)
        concentration_share: Dict[str, float] = {}
        for s in venue_snapshots:
            share = (max(0.0, s.equity_usd) / total_equity_usd) if total_equity_usd > 0 else 0.0
            concentration_share[s.venue] = round(share, 4)
            per_venue[s.venue]["concentration_share"] = round(share, 4)

        exposure_by_vertical: Dict[str, Dict[str, float]] = {}
        for vert in ALL_VERTICALS:
            vg = gross_by_vertical.get(vert, 0.0)
            vn = net_by_vertical.get(vert, 0.0)
            if abs(vg) > 1e-6 or abs(vn) > 1e-6:
                exposure_by_vertical[vert] = {"gross_usd": round(vg, 2), "net_usd": round(vn, 2)}

        hhi = sum(sh * sh for sh in concentration_share.values())
        risk_book = vs.CrossVenueRiskBook(
            max_venue_share=self.max_venue_share,
            max_venue_margin_use=self.max_venue_margin_use,
        )
        risk_summary = risk_book.summarize(venue_snapshots)
        total_gross = round(sum(gross_by_asset.values()), 2)
        total_net = round(sum(net_by_asset.values()), 2)
        net_by_asset_usd = {k: round(v, 2) for k, v in sorted(net_by_asset.items()) if abs(v) > 1e-6}
        gross_by_asset_usd = {k: round(v, 2) for k, v in sorted(gross_by_asset.items()) if abs(v) > 1e-6}
        # Use component gross before the risk book nets exposures by venue and asset.
        risk_summary.update(total_gross_usd=total_gross, total_net_usd=total_net,
                            gross_by_asset_usd=gross_by_asset_usd, net_by_asset_usd=net_by_asset_usd)
        for venue, exposure in per_venue.items():
            risk_summary["per_venue"][venue]["gross_usd"] = exposure["gross_exposure_usd"]

        result: Dict[str, Any] = {
            "venue_count": len(venue_snapshots),
            "total_equity_usd": round(total_equity_usd, 2),
            "total_margin_used_usd": round(total_margin_used_usd, 2),
            "total_gross_exposure_usd": total_gross,
            "total_net_exposure_usd": total_net,
            "venue_concentration_share": concentration_share,
            "max_venue_share_observed": round(max(concentration_share.values(), default=0.0), 4),
            "hhi_concentration": round(hhi, 4),
            "net_exposure_by_asset_usd": net_by_asset_usd,
            "gross_exposure_by_asset_usd": gross_by_asset_usd,
            "exposure_by_vertical_usd": exposure_by_vertical,
            "per_venue": per_venue,
            "risk_summary": risk_summary,
            "unpriced_assets": unpriced_assets,
            "unpriced_positions": unpriced_positions,
            "errors": errors,
        }
        return scrub_sensitive_fields(result)


def _option_underlying_mark(position: Mapping[str, Any]) -> Optional[float]:
    for field_name in ("underlyingMarkPrice", "underlyingPrice", "indexPrice"):
        mark = _positive_float(position.get(field_name))
        if mark is not None:
            return mark
    return None


def _infer_position_vertical(venue: str, symbol: str, pos: Mapping[str, Any]) -> str:
    explicit = str(pos.get("vertical") or "").strip().lower()
    if explicit in ALL_VERTICALS:
        return explicit
    sym_u = str(symbol or "").upper()
    market_type = pos.get("type")
    if (pos.get("option") is True or market_type == "option"
            or re.search(r"-[0-9.]+-[CP]$", sym_u) or pos.get("delta") is not None):
        return "option"
    if pos.get("future") is True or market_type == "future" or re.search(r"-[0-9]{6}$", sym_u):
        return "future"
    if pos.get("spot") is True or market_type == "spot":
        return "spot"
    if venue in KNOWN_DEX_VENUES:
        return "dex"
    if ":" not in sym_u and "/" in sym_u:
        return "spot"
    return "perp"


# ------------------------------------------------------------------------------------------------ all-vertical scanners
def _venue_fee_bp(adapter: UniversalCcxtAdapter, *, maker: bool = False, overrides: Optional[Mapping[str, float]] = None) -> Tuple[float, bool]:
    """Return (fee_bp_per_side, is_verified) honoring overrides -> apex.venue_profiles -> ccxt fees -> conservative default."""
    v = adapter.venue_name
    if overrides and v in overrides:
        return float(overrides[v]), False
    if v in vp.PROFILES:
        prof = vp.PROFILES[v]
        field_name = "maker_bp" if maker else "taker_bp"
        return float(prof.maker_bp if maker else prof.taker_bp), (field_name in prof.verified)
    desc = adapter.exchange.describe() if hasattr(adapter.exchange, "describe") and callable(adapter.exchange.describe) else {}
    fees = desc.get("fees") if isinstance(desc, Mapping) else {}
    if isinstance(fees, Mapping):
        for sec in ("swap", "linear", "trading", "spot"):
            mk, tk = _extract_fee_pair(fees.get(sec))
            val = mk if maker else tk
            if val is not None:
                return float(val), False
    return (2.0 if maker else 5.0), False


def parse_funding_interval_h(venue: str, raw_funding: Mapping[str, Any]) -> Tuple[float, bool]:
    """Resolve a venue's funding settlement interval in hours and whether it is verified in venue_profiles."""
    v = str(venue).strip().lower()
    verified = v in vp.PROFILES and "interval_h" in vp.PROFILES[v].verified
    raw_iv = raw_funding.get("interval") or raw_funding.get("fundingIntervalHours") or raw_funding.get("interval_h")
    if isinstance(raw_iv, (int, float)) and math.isfinite(float(raw_iv)) and float(raw_iv) > 0:
        return float(raw_iv), verified
    if isinstance(raw_iv, str):
        m = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*h?\s*$", raw_iv.lower())
        if m and float(m.group(1)) > 0:
            return float(m.group(1)), verified
    if v in vp.PROFILES and vp.PROFILES[v].interval_h:
        return float(vp.PROFILES[v].interval_h), verified
    return 8.0, False


def scan_cross_venue_funding(
    adapters: Sequence[UniversalCcxtAdapter],
    coin: str,
    *,
    maker: bool = False,
    hold_days: float = 30.0,
    fee_bp_overrides: Optional[Mapping[str, float]] = None,
) -> Dict[str, Any]:
    """Pure read-only cross-venue funding normalizer and hedged carry-gap ranker (GROUND_TRUTH §1.2).

    Annualizes every venue strictly on its own funding settlement clock (`venue_profiles.annualised` / `funding_gap`)
    and nets round-trip maker/taker fees over `hold_days`.
    """
    if hold_days <= 0 or not math.isfinite(hold_days):
        raise ValueError(f"hold_days must be finite positive, got {hold_days!r}")

    per_venue: Dict[str, Dict[str, Any]] = {}
    errors: Dict[str, str] = {}

    for ad in adapters:
        try:
            raw = ad.fetch_funding_rate(coin)
            rate = float(raw.get("fundingRate"))
            if not math.isfinite(rate):
                raise ValueError(f"non-finite fundingRate {raw.get('fundingRate')!r}")
            interval_h, interval_verified = parse_funding_interval_h(ad.venue_name, raw)
            ann = vp.annualised(rate, interval_h)
            fee_bp, fee_verified = _venue_fee_bp(ad, maker=maker, overrides=fee_bp_overrides)
            per_venue[ad.venue_name] = {
                "venue": ad.venue_name,
                "symbol": str(raw.get("symbol") or coin),
                "raw_rate": rate,
                "interval_h": interval_h,
                "interval_verified": interval_verified,
                "annualised_apr": round(ann, 6),
                "fee_bp_per_side": fee_bp,
                "fee_verified": fee_verified,
                "funding_timestamp_ms": raw.get("fundingTimestamp"),
                "health": ad.health().value,
            }
        except Exception as e:
            errors[ad.venue_name] = f"{type(e).__name__}: {e}"

    pairs: List[Dict[str, Any]] = []
    vnames = sorted(per_venue.keys())
    for va in vnames:
        for vb in vnames:
            if va == vb:
                continue
            a, b = per_venue[va], per_venue[vb]
            gross_gap = vp.funding_gap(a["raw_rate"], a["interval_h"], b["raw_rate"], b["interval_h"])
            rt_bp = 2.0 * (a["fee_bp_per_side"] + b["fee_bp_per_side"])
            ann_cost = (rt_bp / 1e4) * (365.0 / float(hold_days))
            net_gap = gross_gap - ann_cost
            pairs.append({
                "short_venue": va,
                "long_venue": vb,
                "gross_gap_apr": round(gross_gap, 6),
                "round_trip_cost_bp": round(rt_bp, 4),
                "annualised_cost_apr": round(ann_cost, 6),
                "net_gap_apr": round(net_gap, 6),
                "all_fees_verified": bool(a["fee_verified"] and b["fee_verified"]),
                "all_clocks_verified": bool(a["interval_verified"] and b["interval_verified"]),
            })

    pairs.sort(key=lambda r: r["net_gap_apr"], reverse=True)
    return {
        "coin": _normalize_base_asset(coin),
        "hold_days": float(hold_days),
        "maker": bool(maker),
        "per_venue": per_venue,
        "ranked_pairs": pairs,
        "best_pair": pairs[0] if pairs else None,
        "errors": errors,
    }


def _sweep_l2_vwap(levels: Sequence[Sequence[float]], qty: float) -> Tuple[Optional[float], float]:
    """Walk finite L2 depth for `qty`; returns (vwap_px, filled_qty) or (None, filled) if depth insufficient."""
    rem = float(qty)
    filled = 0.0
    cost = 0.0
    for lvl in levels:
        if rem <= 1e-12:
            break
        px, sz = float(lvl[0]), float(lvl[1])
        if px <= 0 or sz <= 0:
            continue
        take = min(rem, sz)
        filled += take
        cost += take * px
        rem -= take
    if rem > 1e-9 or filled <= 0:
        return None, filled
    return cost / filled, filled


def scan_cross_venue_quotes(
    adapters: Sequence[UniversalCcxtAdapter],
    coin: str,
    qty: float,
    *,
    maker: bool = False,
    limit: int = 20,
    fee_bp_overrides: Optional[Mapping[str, float]] = None,
) -> Dict[str, Any]:
    """Pure read-only cross-venue finite-depth L2 quote & best-execution scanner (GROUND_TRUTH §6.2).

    Excludes non-UP, stale, crossed, or depth-insufficient venues; computes fee-adjusted VWAP execution prices
    (never mid fills) and executable net cross-venue spread in basis points.
    """
    if qty <= 0 or not math.isfinite(qty):
        raise ValueError(f"qty must be finite positive, got {qty!r}")

    quotes: Dict[str, Dict[str, Any]] = {}
    excluded: Dict[str, str] = {}

    for ad in adapters:
        if ad.health() != vs.VenueHealth.UP:
            excluded[ad.venue_name] = f"venue_health_{ad.health().value}"
            continue
        try:
            book = ad.fetch_l2_book(coin, limit=limit)
        except Exception as e:
            excluded[ad.venue_name] = f"{type(e).__name__}: {e}"
            continue
        if not book["exchange_clock_verified"]:
            excluded[ad.venue_name] = "exchange_clock_unverified"
            continue
        if book["stale"]:
            excluded[ad.venue_name] = f"stale_book_age_ms={book['age_ms']}"
            continue
        if book["crossed"]:
            excluded[ad.venue_name] = "crossed_book"
            continue

        buy_vwap, buy_avail = _sweep_l2_vwap(book["asks"], qty)
        sell_vwap, sell_avail = _sweep_l2_vwap(book["bids"], qty)
        if buy_vwap is None or sell_vwap is None:
            excluded[ad.venue_name] = f"insufficient_depth(ask={buy_avail:.6g},bid={sell_avail:.6g})"
            continue

        fee_bp, fee_verified = _venue_fee_bp(ad, maker=maker, overrides=fee_bp_overrides)
        eff_buy = buy_vwap * (1.0 + fee_bp / 1e4)
        eff_sell = sell_vwap * (1.0 - fee_bp / 1e4)
        buy_slip_bp = (buy_vwap / book["best_ask"] - 1.0) * 1e4
        sell_slip_bp = (1.0 - sell_vwap / book["best_bid"]) * 1e4

        quotes[ad.venue_name] = {
            "venue": ad.venue_name,
            "symbol": book["symbol"],
            "event_ms": book["event_ms"],
            "recv_ms": book["recv_ms"],
            "age_ms": book["age_ms"],
            "best_bid": book["best_bid"],
            "best_ask": book["best_ask"],
            "buy_vwap": round(buy_vwap, 6),
            "sell_vwap": round(sell_vwap, 6),
            "buy_slip_bp": round(buy_slip_bp, 4),
            "sell_slip_bp": round(sell_slip_bp, 4),
            "fee_bp": fee_bp,
            "fee_verified": fee_verified,
            "effective_buy_px": round(eff_buy, 6),
            "effective_sell_px": round(eff_sell, 6),
        }

    best_buy = min(quotes.values(), key=lambda q: q["effective_buy_px"]) if quotes else None
    best_sell = max(quotes.values(), key=lambda q: q["effective_sell_px"]) if quotes else None
    net_arb_bp: Optional[float] = None
    if best_buy is not None and best_sell is not None and best_buy["effective_buy_px"] > 0:
        net_arb_bp = round((best_sell["effective_sell_px"] / best_buy["effective_buy_px"] - 1.0) * 1e4, 4)

    return {
        "coin": _normalize_base_asset(coin),
        "qty": float(qty),
        "maker": bool(maker),
        "quotes": quotes,
        "excluded": excluded,
        "best_buy_venue": best_buy["venue"] if best_buy else None,
        "best_sell_venue": best_sell["venue"] if best_sell else None,
        "best_effective_buy_px": best_buy["effective_buy_px"] if best_buy else None,
        "best_effective_sell_px": best_sell["effective_sell_px"] if best_sell else None,
        "net_arb_spread_bp": net_arb_bp,
    }


# ------------------------------------------------------------------------------------------------ go-live preflight gate
@dataclass(frozen=True)
class LivePreflightReport:
    venue: str
    ready_for_live: bool
    blockers: Tuple[str, ...]
    warnings: Tuple[str, ...]
    checks: Dict[str, Dict[str, Any]]


def evaluate_live_readiness(
    adapter: UniversalCcxtAdapter,
    *,
    probe_symbol: str = "BTC",
    max_clock_skew_ms: int = 5_000,
    require_verified_profile: bool = False,
    require_ip_allowlist: bool = True,
) -> LivePreflightReport:
    """Strictly read-only 9-point go-live preflight checklist before an operator ever arms live execution.

    NEVER places orders, NEVER modifies risk limits, and NEVER flips paper_only/allow_live.
    """
    v = adapter.venue_name
    blockers: List[str] = []
    warnings: List[str] = []
    checks: Dict[str, Dict[str, Any]] = {}
    is_dex = bool(getattr(adapter.exchange, "dex", False)) or (v in KNOWN_DEX_VENUES)

    # 1. Non-withdrawal API key verification
    try:
        nw = adapter.verify_non_withdrawal_capability()
        checks["non_withdrawal_key"] = {"ok": True, "detail": nw}
    except WithdrawalForbiddenError as e:
        checks["non_withdrawal_key"] = {"ok": False, "detail": str(e)}
        blockers.append(f"non_withdrawal_key: {e}")

    # 2. IP allow-list / sub-account key hygiene
    perms: Optional[Mapping[str, Any]] = None
    if adapter._key_permission_checker is not None:
        perms = adapter._key_permission_checker(adapter.exchange)
    elif isinstance(getattr(adapter.exchange, "api_key_permissions", None), Mapping):
        perms = getattr(adapter.exchange, "api_key_permissions")
    ip_ok = False
    if isinstance(perms, Mapping):
        ip_ok = any(
            str(k).lower().replace("_", "") in ("iprestricted", "iprestrict", "ipallowlist", "ipwhitelist") and bool(val)
            for k, val in perms.items()
        )
    if is_dex:
        checks["ip_allowlist"] = {"ok": True, "detail": "not_applicable_on_dex_signer"}
    elif ip_ok:
        checks["ip_allowlist"] = {"ok": True, "detail": "ip_restricted_confirmed"}
    else:
        checks["ip_allowlist"] = {"ok": not require_ip_allowlist, "detail": "ip_allowlist_not_confirmed"}
        if require_ip_allowlist:
            blockers.append("ip_allowlist: API key IP allow-list restriction not confirmed")
        else:
            warnings.append("ip_allowlist: API key IP allow-list restriction not confirmed")

    # 3. Hyperliquid CCXT_QUIET verification (GROUND_TRUTH §1.1)
    if v == "hyperliquid":
        opts = getattr(adapter.exchange, "options", None) or {}
        quiet_ok = (opts.get("builderFee") is False) and (opts.get("refSet") is True)
        checks["hyperliquid_ccxt_quiet"] = {"ok": quiet_ok, "detail": {"builderFee": opts.get("builderFee"), "refSet": opts.get("refSet")}}
        if not quiet_ok:
            blockers.append("hyperliquid_ccxt_quiet: options must enforce builderFee=False and refSet=True")
    else:
        checks["hyperliquid_ccxt_quiet"] = {"ok": True, "detail": "not_applicable"}

    # 4. DEX custody attestation (Tier 3 / DEX extra check)
    if is_dex:
        custody_ok = isinstance(perms, Mapping) and not bool(perms.get("full_custody") or perms.get("fullCustody"))
        has_api_wallet_flag = isinstance(perms, Mapping) and (
            perms.get("withdraw") is False or bool(perms.get("api_wallet")) or bool(perms.get("session_key"))
        )
        dex_ok = custody_ok and has_api_wallet_flag
        checks["dex_signer_custody"] = {"ok": dex_ok, "detail": "non_custodial_trade_signer_confirmed" if dex_ok else "dex_signer_custody_unverified"}
        if not dex_ok:
            blockers.append("dex_signer_custody: DEX signer must explicitly confirm non-custodial trade-only rights")
    else:
        checks["dex_signer_custody"] = {"ok": True, "detail": "not_applicable"}

    # 5. Capability completeness (execution + reconciliation + L2 book + balance)
    required_caps = ("createOrder", "cancelOrder", "fetchBalance")
    missing_caps = [c for c in required_caps if adapter.has_capability(c) == "unsupported"]
    has_l2 = adapter.has_capability("fetchL2OrderBook") != "unsupported" or adapter.has_capability("fetchOrderBook") != "unsupported"
    has_recon = any(
        adapter.has_capability(c) != "unsupported"
        for c in ("fetchOrder", "fetchOpenOrders", "fetchClosedOrders", "fetchMyTrades")
    )
    if not has_l2:
        missing_caps.append("fetchL2OrderBook")
    if not has_recon:
        missing_caps.append("reconcile_lookup(fetchOrder/fetchOpenOrders/fetchMyTrades)")
    checks["capabilities"] = {"ok": len(missing_caps) == 0, "missing": missing_caps}
    if missing_caps:
        blockers.append(f"capabilities: missing {', '.join(missing_caps)}")

    # 6. SentJournal pending/unknown check (V02)
    pending = adapter.journal.pending_unknown(v)
    checks["sent_journal_clean"] = {"ok": len(pending) == 0, "pending_count": len(pending)}
    if pending:
        blockers.append(f"sent_journal_clean: {len(pending)} unresolved pending/unknown cloid(s); run reconcile_unknown() first")

    # 7. VenueHealth == UP
    h_ok = adapter.health() == vs.VenueHealth.UP
    checks["venue_health"] = {"ok": h_ok, "health": adapter.health().value, "reason": adapter.health_reason}
    if not h_ok:
        blockers.append(f"venue_health: venue is {adapter.health().value} ({adapter.health_reason})")

    # 8. Fresh, uncrossed L2 book & clock skew check (GROUND_TRUTH §0.2)
    try:
        book = adapter.fetch_l2_book(probe_symbol, limit=5)
        event_ms = book["exchange_ts_ms"]
        skew_ms = abs(book["recv_ms"] - event_ms) if event_ms is not None else None
        book_ok = skew_ms is not None and not book["stale"] and not book["crossed"] and skew_ms <= max_clock_skew_ms
        checks["l2_freshness_and_clock"] = {
            "ok": book_ok,
            "symbol": book["symbol"],
            "age_ms": book["age_ms"],
            "abs_skew_ms": skew_ms,
            "exchange_clock_verified": book["exchange_clock_verified"],
            "stale": book["stale"],
            "crossed": book["crossed"],
        }
        if skew_ms is None:
            blockers.append("l2_freshness_and_clock: exchange_clock_unverified (missing exchange timestamp)")
        elif not book_ok:
            blockers.append(
                f"l2_freshness_and_clock: stale={book['stale']} crossed={book['crossed']} "
                f"abs_skew_ms={skew_ms} limit_ms={max_clock_skew_ms}"
            )
    except Exception as e:
        checks["l2_freshness_and_clock"] = {"ok": False, "detail": f"{type(e).__name__}: {e}"}
        blockers.append(f"l2_freshness_and_clock: probe failed ({type(e).__name__}: {e})")

    # 9. APEX venue_profiles audit
    if v in vp.PROFILES:
        unver = vp.unverified(v)
        checks["apex_profile"] = {"ok": len(unver) == 0 or not require_verified_profile, "profiled": True, "unverified_fields": unver}
        if unver:
            msg = f"apex_profile: unverified fields in venue_profiles.PROFILES[{v!r}]: {', '.join(unver)}"
            if require_verified_profile:
                blockers.append(msg)
            else:
                warnings.append(msg)
    else:
        checks["apex_profile"] = {"ok": not require_verified_profile, "profiled": False, "unverified_fields": ["all"]}
        msg = f"apex_profile: {v!r} is not yet registered in apex.venue_profiles.PROFILES"
        if require_verified_profile:
            blockers.append(msg)
        else:
            warnings.append(msg)

    return LivePreflightReport(
        venue=v,
        ready_for_live=(len(blockers) == 0),
        blockers=tuple(blockers),
        warnings=tuple(warnings),
        checks=checks,
    )
