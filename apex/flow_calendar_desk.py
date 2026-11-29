"""Predictable Flow Calendar (H9–H13) & Track A #3 (TWAP-Follow + Depeg-With-Redemption).

Pure Lane A, strictly causal, exact-Decimal research & decision engine implementing
``docs/APEX_MASTER_STRATEGY.md`` Sections 7 (I2 Dark Pools & Distressed Debt), 8
(Couplings #4 and #6), and 14B (Detective File H9–H13), pre-registered in
``docs/pending/flow_calendar_and_twap_h9_h13.md``:

  - H9  (Airdrop / TGE / Points-End Dump Short): Point-in-time event calendar scoring
        pre-market/perp shorts into TGE claim unlocks with hard stop & liquidity gates.
  - H10 (CEX Spot Delisting vs HL Perp): Distinct from failed futures-delist (#140);
        models forced spot liquidation after a CEX *spot* delisting announcement while
        the Hyperliquid perp remains open.
  - H11 (Index / ETF Rebalance Flow): Announced S&P 500 / Nasdaq-100 (HL ``xyz:``) and
        crypto ETF/index inclusion/exclusion flow sizing net of run-up & venue fees.
  - H12 (Deribit Friday 08:00 UTC Options-Expiry Pin): Computes Max-Pain and dealer
        gamma-pin magnet strike from the OI surface into Friday 08:00 UTC expiry.
  - H13 (Korea / Upbit Premium & Listing Pop): Measures KRW vs USD Kimchi premium
        sentiment regime and Upbit KRW listing velocity signal (feeds Meme Desk M8).
  - Track A #3a (``evaluate_twap_follow`` + Coupling #4 veto): Trades WITH a verified
        active Hyperliquid TWAP for its remaining duration, and exports Coupling #4
        veto (never fade a weekend move into a working TWAP on the same market).
  - Track A #3b (``evaluate_depeg_redemption`` + Coupling #6 ``Distress x Carry``):
        Scores stablecoin/LST depeg buys below 0.97 ONLY when a verifiable on-chain
        1.00 redemption rail exists within ``max_redemption_days`` (fail-closed on
        unbacked/insolvent/paused/unverified depegs) + paired extreme-funding leg.

Hard invariants:
  - ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``.
  - Zero ``apex.live`` imports, zero network I/O, zero key/secret reads, zero orders.
  - Exact ``decimal.Decimal`` arithmetic throughout; rejects ``float``, ``bool``,
    ``NaN``, ``Inf``, negative prices/notionals, future timestamps, and stale inputs.
  - Strict point-in-time causality with ``prefix_sha256`` lookahead invariance proofs
    and deterministic ``snapshot_sha256`` on every output.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.flow_calendar_desk.v1"

# --------------------------------------------------------------------------- constants
_CALC_CTX = Context(prec=50)
_ZERO = Decimal("0")
_ONE = Decimal("1")
_TWO = Decimal("2")
_BPS = Decimal("10000")
_Q4 = Decimal("0.0001")
_Q6 = Decimal("0.000001")
_HOUR_MS = 3_600_000
_MIN_MS = 60_000
_SEC_MS = 1_000
_DAYS_PER_YEAR = Decimal("365")
_HOURS_PER_DAY = Decimal("24")
_HOURS_PER_YEAR = Decimal("8760")

# Venue per-side fees in bp (docs/GROUND_TRUTH.md §1.1)
HL_MAKER_FEE_BP = Decimal("1.5")
HL_TAKER_FEE_BP = Decimal("4.5")
XYZ_GROWTH_MAKER_BP = Decimal("0.3")
XYZ_GROWTH_TAKER_BP = Decimal("0.9")
XYZ_STANDARD_MAKER_BP = Decimal("3.0")
XYZ_STANDARD_TAKER_BP = Decimal("9.0")

# H9 defaults
H9_VALID_EVENT_TYPES = frozenset({"TGE_CLAIM", "AIRDROP_UNLOCK", "POINTS_END"})
H9_DEFAULT_ENTRY_LEAD_HOURS = Decimal("48")
H9_DEFAULT_MIN_ADV_USD = Decimal("2000000")
H9_DEFAULT_MIN_DEPTH_USD = Decimal("50000")
H9_DEFAULT_MAX_DEPTH_SHARE = Decimal("0.10")
H9_DEFAULT_MIN_OVERHANG_ADV = Decimal("0.15")
H9_DEFAULT_MIN_OVERHANG_FLOAT = Decimal("0.05")
H9_DEFAULT_HARD_STOP_PCT = Decimal("0.08")
H9_MAX_HARD_STOP_PCT = Decimal("0.25")
H9_DEFAULT_MAX_FUNDING_DRAG_BP = Decimal("150")

# H10 defaults
H10_DEFAULT_MIN_SPOT_SHARE = Decimal("0.15")
H10_DEFAULT_MIN_HL_OI_USD = Decimal("500000")
H10_DEFAULT_MIN_HL_DEPTH_USD = Decimal("50000")
H10_DEFAULT_HARD_STOP_PCT = Decimal("0.10")
H10_DEFAULT_MAX_FUNDING_DRAG_BP = Decimal("150")

# H11 defaults
H11_EQUITY_INDICES = frozenset({"SP500", "NASDAQ100", "RUSSELL1000", "DJIA", "MSCI_USA"})
H11_CRYPTO_INDICES = frozenset({"BITWISE_10", "GRAYSCALE_GDLC", "COIN50", "CRYPTO_ETF_REBAL", "CMC20"})
H11_DEFAULT_IMPACT_COEFF_BP = Decimal("40")     # 40 bp modeled impact per 1.0x ADV passive flow
H11_MAX_MODELED_IMPACT_BP = Decimal("400")

# H12 defaults
H12_DEFAULT_MAX_WINDOW_HOURS = Decimal("36")
H12_DEFAULT_MIN_CONCENTRATION = Decimal("0.15")
H12_DEFAULT_MIN_DISTANCE_BP = Decimal("20")
H12_DEFAULT_MAX_DISTANCE_BP = Decimal("800")
H12_DEFAULT_PULL_CAPTURE_FRAC = Decimal("0.55")

# H13 defaults
H13_MANIA_THRESHOLD = Decimal("0.05")           # +5% Kimchi premium
H13_ELEVATED_THRESHOLD = Decimal("0.02")        # +2% Kimchi premium
H13_DISCOUNT_THRESHOLD = Decimal("-0.01")       # -1% discount capitulation
H13_DEFAULT_MAX_CHASE_SECONDS = Decimal("300")
H13_DEFAULT_MAX_ALREADY_PUMPED_BP = Decimal("1500")
H13_DEFAULT_MIN_HL_DEPTH_USD = Decimal("50000")
H13_VALID_UPBIT_PAIRS = frozenset({"KRW", "BTC", "USDT"})

# Track A #3a TWAP-Follow & Coupling #4 defaults
TWAP_DEFAULT_VISIBILITY_DELAY_MS = 5_000        # 5 s causal visibility lag (strat_twap_metaorder.md)
TWAP_DEFAULT_MIN_REMAINING_MIN = Decimal("15")
TWAP_DEFAULT_MIN_ADV_SHARE = Decimal("0.005")   # 0.5% of 24h ADV
COUPLING4_DEFAULT_VETO_MIN_NOTIONAL_USD = Decimal("50000")

# Track A #3b Depeg-With-Redemption & Coupling #6 defaults
DEPEG_DEFAULT_MAX_ENTRY_PRICE = Decimal("0.97")
DEPEG_DEFAULT_MAX_REDEMPTION_DAYS = Decimal("14")
DEPEG_DEFAULT_MIN_BACKING_RATIO = Decimal("1.00")
DEPEG_DEFAULT_MIN_NET_BP = Decimal("50")
COUPLING6_MIN_NEG_FUNDING_HOURLY = Decimal("-0.0002")  # <= -2 bp/h panic short crowding
COUPLING6_DEFAULT_MAX_PAIR_RATIO = Decimal("0.50")
COUPLING6_FUNDING_DECAY = Decimal("0.35")

_COIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._-]{0,31}$")
_EVM_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_ZERO_EVM_ADDR = "0x" + "0" * 40
_SOL_ADDR_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")


# --------------------------------------------------------------------------- validation & canonical hashing
def _decimal(
    value: object,
    name: str,
    *,
    minimum: Optional[Decimal] = None,
    maximum: Optional[Decimal] = None,
) -> Decimal:
    """Strictly validate exact Decimal inputs; fail closed on float, bool, NaN, Inf."""
    if isinstance(value, bool) or not isinstance(value, (Decimal, str, int)):
        raise ValueError(f"{name} must be Decimal, int, or decimal string (got {type(value).__name__})")
    try:
        num = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"{name} is not a valid decimal: {value!r}") from exc
    if not num.is_finite():
        raise ValueError(f"{name} must be finite (NaN/Inf rejected)")
    if num != _ZERO:
        sign, digits, exp = num.as_tuple()
        trailing = next(i for i, d in enumerate(reversed(digits)) if d)
        if exp + trailing < -36 or num.adjusted() > 24:
            raise ValueError(f"{name} exceeds supported fixed-point bounds")
        if trailing:
            num = Decimal((sign, digits[:-trailing], exp + trailing))
    else:
        num = _ZERO
    if minimum is not None and num < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {num}")
    if maximum is not None and num > maximum:
        raise ValueError(f"{name} must be <= {maximum}, got {num}")
    return num


def _positive(value: object, name: str) -> Decimal:
    num = _decimal(value, name, minimum=_ZERO)
    if num <= _ZERO:
        raise ValueError(f"{name} must be strictly positive")
    return num


def _non_negative(value: object, name: str) -> Decimal:
    return _decimal(value, name, minimum=_ZERO)


def _integer(value: object, name: str, *, minimum: int = 0, maximum: Optional[int] = None) -> int:
    if type(value) is not int:
        raise ValueError(f"{name} must be int (got {type(value).__name__})")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}, got {value}")
    return value


def _timestamp_ms(value: object, name: str) -> int:
    return _integer(value, name, minimum=0)


def _check_freshness(timestamp_ms: int, now_ms: int, max_age_ms: int, label: str = "telemetry") -> None:
    ts = _timestamp_ms(timestamp_ms, f"{label}_timestamp_ms")
    now = _timestamp_ms(now_ms, "now_ms")
    cap = _integer(max_age_ms, "max_age_ms", minimum=0)
    age = now - ts
    if age < 0:
        raise ValueError(f"{label} timestamp {ts} is in the future relative to now_ms={now}")
    if age > cap:
        raise ValueError(f"{label} is stale: age_ms={age} > max_age_ms={cap}")


def _validate_coin(coin: object, name: str = "coin") -> str:
    if not isinstance(coin, str) or not _COIN_RE.fullmatch(coin.strip()):
        raise ValueError(f"{name} must be a valid coin/instrument symbol, got {coin!r}")
    return coin.strip().upper()


def _validate_bool(val: object, name: str) -> bool:
    if not isinstance(val, bool):
        raise ValueError(f"{name} must be bool (got {type(val).__name__})")
    return val


def _is_valid_onchain_contract(address: object) -> bool:
    if not isinstance(address, str):
        return False
    addr = address.strip()
    if not addr:
        return False
    if _EVM_ADDR_RE.fullmatch(addr):
        return addr.lower() != _ZERO_EVM_ADDR
    if _SOL_ADDR_RE.fullmatch(addr):
        return set(addr) != {"1"}
    return False


def _q(val: Decimal, quant: Decimal = _Q4) -> Decimal:
    with localcontext(_CALC_CTX):
        return val.quantize(quant, rounding=ROUND_HALF_EVEN)


def _dec_str(val: Decimal) -> str:
    if val == _ZERO:
        return "0"
    norm = val.normalize()
    s = format(norm, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def _normalize_for_json(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return _dec_str(obj)
    if isinstance(obj, Mapping):
        return {str(k): _normalize_for_json(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_normalize_for_json(v) for v in obj]
    if hasattr(obj, "__dataclass_fields__"):
        return _normalize_for_json(asdict(obj))
    return obj


def canonical_json(obj: Any) -> str:
    return json.dumps(_normalize_for_json(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def compute_snapshot_sha256(payload: Mapping[str, Any]) -> str:
    cleaned = {k: v for k, v in payload.items() if k != "snapshot_sha256"}
    return hashlib.sha256(canonical_json(cleaned).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- data classes
@dataclass(frozen=True)
class H9CalendarEvent:
    event_id: str
    coin: str
    event_type: str
    announced_at_ms: int
    tge_timestamp_ms: int
    entry_price: Decimal
    unlock_supply_pct_float: Decimal
    unlock_notional_usd: Decimal
    adv_24h_usd: Decimal
    orderbook_depth_usd: Decimal
    hl_funding_rate_hourly: Decimal = _ZERO
    premarket_premium_pct: Decimal = _ZERO

    def __post_init__(self) -> None:
        if not isinstance(self.event_id, str) or not self.event_id.strip():
            raise ValueError("event_id must be non-empty string")
        coin = _validate_coin(self.coin)
        ev_type = str(self.event_type).strip().upper()
        if ev_type not in H9_VALID_EVENT_TYPES:
            raise ValueError(f"event_type must be one of {sorted(H9_VALID_EVENT_TYPES)}, got {self.event_type!r}")
        ann = _timestamp_ms(self.announced_at_ms, "announced_at_ms")
        tge = _timestamp_ms(self.tge_timestamp_ms, "tge_timestamp_ms")
        if tge < ann:
            raise ValueError("tge_timestamp_ms cannot precede announced_at_ms")
        px = _positive(self.entry_price, "entry_price")
        pct_f = _non_negative(self.unlock_supply_pct_float, "unlock_supply_pct_float")
        u_ntl = _positive(self.unlock_notional_usd, "unlock_notional_usd")
        adv = _positive(self.adv_24h_usd, "adv_24h_usd")
        depth = _non_negative(self.orderbook_depth_usd, "orderbook_depth_usd")
        hl_f = _decimal(self.hl_funding_rate_hourly, "hl_funding_rate_hourly")
        prem = _decimal(self.premarket_premium_pct, "premarket_premium_pct")
        object.__setattr__(self, "event_id", self.event_id.strip())
        object.__setattr__(self, "coin", coin)
        object.__setattr__(self, "event_type", ev_type)
        object.__setattr__(self, "announced_at_ms", ann)
        object.__setattr__(self, "tge_timestamp_ms", tge)
        object.__setattr__(self, "entry_price", px)
        object.__setattr__(self, "unlock_supply_pct_float", pct_f)
        object.__setattr__(self, "unlock_notional_usd", u_ntl)
        object.__setattr__(self, "adv_24h_usd", adv)
        object.__setattr__(self, "orderbook_depth_usd", depth)
        object.__setattr__(self, "hl_funding_rate_hourly", hl_f)
        object.__setattr__(self, "premarket_premium_pct", prem)


@dataclass(frozen=True)
class H9Decision:
    event_id: str
    coin: str
    event_type: str
    now_ms: int
    visible: bool
    hours_to_tge: Decimal
    unlock_to_adv_ratio: Decimal
    unlock_supply_pct_float: Decimal
    overhang_score: Decimal
    direction: int
    approved_notional_usd: Decimal
    hard_stop_pct: Decimal
    hard_stop_price: Decimal
    expected_gross_dump_bp: Decimal
    expected_funding_drag_bp: Decimal
    expected_net_maker_bp: Decimal
    expected_net_taker_bp: Decimal
    action: str
    reject_reasons: Tuple[str, ...]
    snapshot_sha256: str


@dataclass(frozen=True)
class H10DelistingDecision:
    coin: str
    now_ms: int
    cex_venue: str
    delisting_kind: str
    hl_perp_open: bool
    visible: bool
    hours_to_effective: Decimal
    affected_spot_volume_share: Decimal
    forced_selling_score: Decimal
    direction: int
    approved_notional_usd: Decimal
    hard_stop_pct: Decimal
    hard_stop_price: Decimal
    expected_gross_bp: Decimal
    expected_funding_drag_bp: Decimal
    expected_net_maker_bp: Decimal
    expected_net_taker_bp: Decimal
    action: str
    reject_reasons: Tuple[str, ...]
    snapshot_sha256: str


@dataclass(frozen=True)
class H11RebalanceDecision:
    coin: str
    now_ms: int
    index_name: str
    asset_class: str
    venue_market: str
    xyz_growth_mode: bool
    visible: bool
    hours_to_effective: Decimal
    delta_weight: Decimal
    passive_flow_usd: Decimal
    flow_to_adv_ratio: Decimal
    direction: int
    gross_modeled_impact_bp: Decimal
    already_priced_in_bp: Decimal
    residual_impact_bp: Decimal
    expected_funding_drag_bp: Decimal
    maker_rt_fee_bp: Decimal
    taker_rt_fee_bp: Decimal
    expected_net_maker_bp: Decimal
    expected_net_taker_bp: Decimal
    approved_notional_usd: Decimal
    action: str
    reject_reasons: Tuple[str, ...]
    snapshot_sha256: str


@dataclass(frozen=True)
class OptionStrikeOI:
    strike_price: Decimal
    call_oi_contracts: Decimal
    put_oi_contracts: Decimal
    dealer_gamma_usd_per_1pct: Optional[Decimal] = None

    def __post_init__(self) -> None:
        k = _positive(self.strike_price, "strike_price")
        c = _non_negative(self.call_oi_contracts, "call_oi_contracts")
        p = _non_negative(self.put_oi_contracts, "put_oi_contracts")
        g = None if self.dealer_gamma_usd_per_1pct is None else _decimal(
            self.dealer_gamma_usd_per_1pct, "dealer_gamma_usd_per_1pct"
        )
        object.__setattr__(self, "strike_price", k)
        object.__setattr__(self, "call_oi_contracts", c)
        object.__setattr__(self, "put_oi_contracts", p)
        object.__setattr__(self, "dealer_gamma_usd_per_1pct", g)


@dataclass(frozen=True)
class H12ExpiryPinDecision:
    coin: str
    now_ms: int
    expiry_timestamp_ms: int
    is_friday_0800_utc: bool
    hours_to_expiry: Decimal
    spot_price: Decimal
    magnet_strike: Decimal
    max_pain_strike: Decimal
    total_expiry_oi: Decimal
    magnet_strike_oi: Decimal
    pin_concentration_ratio: Decimal
    distance_to_magnet_bp: Decimal
    dealer_gamma_regime: str
    direction: int
    expected_pull_gross_bp: Decimal
    expected_net_maker_bp: Decimal
    expected_net_taker_bp: Decimal
    action: str
    reject_reasons: Tuple[str, ...]
    snapshot_sha256: str


@dataclass(frozen=True)
class H13KoreaDecision:
    coin: str
    now_ms: int
    upbit_price_krw: Decimal
    fx_krw_per_usd: Decimal
    upbit_usd_implied: Decimal
    global_price_usd: Decimal
    kimchi_premium_pct: Decimal
    kimchi_premium_bp: Decimal
    sentiment_regime: str
    sentiment_signal_direction: int
    listing_event_visible: bool
    m8_cex_sniper_signal: Mapping[str, Any]
    snapshot_sha256: str


@dataclass(frozen=True)
class TwapOrder:
    twap_id: str
    coin: str
    side: str
    status: str
    verified_onchain: bool
    recv_ms: int
    start_ms: int
    end_ms: int
    total_notional_usd: Decimal
    remaining_notional_usd: Decimal
    adv_24h_usd: Decimal
    orderbook_depth_usd: Decimal
    hl_funding_rate_hourly: Decimal = _ZERO

    def __post_init__(self) -> None:
        if not isinstance(self.twap_id, str) or not self.twap_id.strip():
            raise ValueError("twap_id must be a non-empty string")
        coin = _validate_coin(self.coin)
        side = str(self.side).strip().upper()
        if side not in ("BUY", "SELL"):
            raise ValueError(f"side must be 'BUY' or 'SELL', got {self.side!r}")
        status = str(self.status).strip().upper()
        if status not in ("ACTIVE", "COMPLETED", "CANCELLED", "EXPIRED"):
            raise ValueError(f"status must be ACTIVE/COMPLETED/CANCELLED/EXPIRED, got {self.status!r}")
        ver = _validate_bool(self.verified_onchain, "verified_onchain")
        recv = _timestamp_ms(self.recv_ms, "recv_ms")
        start = _timestamp_ms(self.start_ms, "start_ms")
        end = _timestamp_ms(self.end_ms, "end_ms")
        if end <= start:
            raise ValueError("end_ms must be strictly greater than start_ms")
        tot = _positive(self.total_notional_usd, "total_notional_usd")
        rem = _non_negative(self.remaining_notional_usd, "remaining_notional_usd")
        if rem > tot:
            raise ValueError("remaining_notional_usd cannot exceed total_notional_usd")
        adv = _positive(self.adv_24h_usd, "adv_24h_usd")
        depth = _non_negative(self.orderbook_depth_usd, "orderbook_depth_usd")
        hl_f = _decimal(self.hl_funding_rate_hourly, "hl_funding_rate_hourly")
        object.__setattr__(self, "twap_id", self.twap_id.strip())
        object.__setattr__(self, "coin", coin)
        object.__setattr__(self, "side", side)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "verified_onchain", ver)
        object.__setattr__(self, "recv_ms", recv)
        object.__setattr__(self, "start_ms", start)
        object.__setattr__(self, "end_ms", end)
        object.__setattr__(self, "total_notional_usd", tot)
        object.__setattr__(self, "remaining_notional_usd", rem)
        object.__setattr__(self, "adv_24h_usd", adv)
        object.__setattr__(self, "orderbook_depth_usd", depth)
        object.__setattr__(self, "hl_funding_rate_hourly", hl_f)

    @property
    def direction(self) -> int:
        return 1 if self.side == "BUY" else -1


@dataclass(frozen=True)
class TwapFollowDecision:
    twap_id: str
    coin: str
    now_ms: int
    visible: bool
    remaining_minutes: Decimal
    remaining_adv_share: Decimal
    slice_rate_usd_per_min: Decimal
    direction: int
    hold_until_ms: int
    expected_gross_drift_bp: Decimal
    expected_funding_cost_bp: Decimal
    expected_net_maker_bp: Decimal
    expected_net_taker_bp: Decimal
    approved_notional_usd: Decimal
    action: str
    reject_reasons: Tuple[str, ...]
    snapshot_sha256: str


@dataclass(frozen=True)
class Coupling4VetoDecision:
    coin: str
    now_ms: int
    proposed_fade_direction: int
    veto: bool
    confluence: bool
    opposing_twap_ids: Tuple[str, ...]
    supporting_twap_ids: Tuple[str, ...]
    opposing_remaining_notional_usd: Decimal
    reason: str
    snapshot_sha256: str


@dataclass(frozen=True)
class DepegRedemptionDecision:
    asset: str
    asset_kind: str
    now_ms: int
    market_price: Decimal
    fair_redemption_value: Decimal
    price_to_redemption_ratio: Decimal
    gross_discount_bp: Decimal
    redemption_rail_verified: bool
    redemption_contract_address: str
    redemption_paused: bool
    backing_ratio: Decimal
    redemption_days: Decimal
    max_redemption_days: Decimal
    approved_spot_notional_usd: Decimal
    total_costs_bp: Decimal
    net_redemption_bp: Decimal
    annualized_redemption_apr: Decimal
    coupling6_distress_carry: Mapping[str, Any]
    action: str
    reject_reasons: Tuple[str, ...]
    snapshot_sha256: str


# --------------------------------------------------------------------------- H9: Airdrop / TGE / Points-End Short
def evaluate_h9_tge_airdrop_short(
    event: H9CalendarEvent,
    *,
    now_ms: int,
    desired_notional_usd: Decimal,
    entry_lead_hours: Decimal = H9_DEFAULT_ENTRY_LEAD_HOURS,
    min_adv_usd: Decimal = H9_DEFAULT_MIN_ADV_USD,
    min_depth_usd: Decimal = H9_DEFAULT_MIN_DEPTH_USD,
    max_depth_share: Decimal = H9_DEFAULT_MAX_DEPTH_SHARE,
    min_overhang_adv: Decimal = H9_DEFAULT_MIN_OVERHANG_ADV,
    min_overhang_float: Decimal = H9_DEFAULT_MIN_OVERHANG_FLOAT,
    hard_stop_pct: Decimal = H9_DEFAULT_HARD_STOP_PCT,
    max_funding_drag_bp: Decimal = H9_DEFAULT_MAX_FUNDING_DRAG_BP,
    slippage_side_bp: Decimal = Decimal("4"),
) -> H9Decision:
    """Point-in-time H9 scorer for shorting HL pre-market/perp into TGE / airdrop / points unlock."""
    now = _timestamp_ms(now_ms, "now_ms")
    notional = _positive(desired_notional_usd, "desired_notional_usd")
    lead_h = _positive(entry_lead_hours, "entry_lead_hours")
    min_adv = _positive(min_adv_usd, "min_adv_usd")
    min_d = _positive(min_depth_usd, "min_depth_usd")
    max_d_sh = _decimal(max_depth_share, "max_depth_share", minimum=Decimal("0.01"), maximum=_ONE)
    min_ov_adv = _non_negative(min_overhang_adv, "min_overhang_adv")
    min_ov_fl = _non_negative(min_overhang_float, "min_overhang_float")
    stop_pct = _decimal(hard_stop_pct, "hard_stop_pct", minimum=Decimal("0.005"), maximum=H9_MAX_HARD_STOP_PCT)
    max_f_drag = _non_negative(max_funding_drag_bp, "max_funding_drag_bp")
    slip = _non_negative(slippage_side_bp, "slippage_side_bp")

    reject_reasons: List[str] = []
    visible = event.announced_at_ms <= now

    with localcontext(_CALC_CTX):
        hours_to_tge = Decimal(event.tge_timestamp_ms - now) / Decimal(_HOUR_MS)
        unlock_to_adv = event.unlock_notional_usd / event.adv_24h_usd
        overhang_score = (
            min(unlock_to_adv, Decimal("5")) * Decimal("60")
            + min(event.unlock_supply_pct_float, _ONE) * Decimal("200")
            + max(_ZERO, event.premarket_premium_pct) * Decimal("100")
        )
        stop_price = event.entry_price * (_ONE + stop_pct)

        if not visible:
            reject_reasons.append("EVENT_NOT_YET_ANNOUNCED_POINT_IN_TIME")
        if hours_to_tge <= _ZERO:
            reject_reasons.append("TGE_ALREADY_PASSED")
        elif hours_to_tge > lead_h:
            reject_reasons.append("OUTSIDE_ENTRY_LEAD_WINDOW")

        if event.adv_24h_usd < min_adv:
            reject_reasons.append("INSUFFICIENT_24H_ADV")
        if event.orderbook_depth_usd < min_d:
            reject_reasons.append("INSUFFICIENT_ORDERBOOK_DEPTH")
        if unlock_to_adv < min_ov_adv and event.unlock_supply_pct_float < min_ov_fl:
            reject_reasons.append("OVERHANG_BELOW_MATERIALITY_THRESHOLD")

        # Expected short-funding cost while holding short until TGE:
        # When hl_funding_rate_hourly < 0, shorts PAY |rate| * hours_to_tge.
        hold_h = max(_ZERO, min(hours_to_tge, lead_h))
        funding_drag_bp = (-event.hl_funding_rate_hourly) * hold_h * _BPS
        if funding_drag_bp > max_f_drag:
            reject_reasons.append("SHORT_FUNDING_SQUEEZE_DRAG_EXCEEDED")

        # Conservative modeled dump capture capped at 400 bp
        gross_dump_bp = min(
            Decimal("400"),
            unlock_to_adv * Decimal("120") + event.unlock_supply_pct_float * Decimal("400"),
        )
        maker_rt = _TWO * (HL_MAKER_FEE_BP + slip)
        taker_rt = _TWO * (HL_TAKER_FEE_BP + slip)
        net_maker = gross_dump_bp - max(_ZERO, funding_drag_bp) - maker_rt
        net_taker = gross_dump_bp - max(_ZERO, funding_drag_bp) - taker_rt
        if net_taker <= _ZERO:
            reject_reasons.append("NET_SHORT_EDGE_NON_POSITIVE")

        depth_cap = event.orderbook_depth_usd * max_d_sh
        approved_size = min(notional, depth_cap)
        if approved_size < Decimal("10"):
            reject_reasons.append("APPROVED_NOTIONAL_BELOW_MIN_ORDER")

    if not visible:
        action = "INVISIBLE_FUTURE_EVENT"
        direction = 0
        approved_size = _ZERO
    elif not reject_reasons:
        action = "SHORT_PRE_TGE"
        direction = -1
    elif reject_reasons == ["OUTSIDE_ENTRY_LEAD_WINDOW"]:
        action = "WAIT"
        direction = 0
        approved_size = _ZERO
    else:
        action = "REJECT"
        direction = 0
        approved_size = _ZERO

    payload: Dict[str, Any] = {
        "event_id": event.event_id,
        "coin": event.coin,
        "event_type": event.event_type,
        "now_ms": now,
        "visible": visible,
        "hours_to_tge": _q(hours_to_tge),
        "unlock_to_adv_ratio": _q(unlock_to_adv),
        "unlock_supply_pct_float": _q(event.unlock_supply_pct_float),
        "overhang_score": _q(overhang_score),
        "direction": direction,
        "approved_notional_usd": _q(approved_size),
        "hard_stop_pct": _q(stop_pct),
        "hard_stop_price": _q(stop_price, _Q6),
        "expected_gross_dump_bp": _q(gross_dump_bp),
        "expected_funding_drag_bp": _q(funding_drag_bp),
        "expected_net_maker_bp": _q(net_maker),
        "expected_net_taker_bp": _q(net_taker),
        "action": action,
        "reject_reasons": tuple(reject_reasons),
    }
    return H9Decision(**payload, snapshot_sha256=compute_snapshot_sha256(payload))


def scan_h9_calendar(
    events: Sequence[H9CalendarEvent],
    *,
    now_ms: int,
    desired_notional_usd: Decimal,
) -> List[H9Decision]:
    """Point-in-time scan returning strictly visible H9 calendar decisions (never leaks future announcements)."""
    now = _timestamp_ms(now_ms, "now_ms")
    visible_events = sorted(
        (e for e in events if e.announced_at_ms <= now),
        key=lambda e: (e.tge_timestamp_ms, e.event_id),
    )
    return [
        evaluate_h9_tge_airdrop_short(e, now_ms=now, desired_notional_usd=desired_notional_usd)
        for e in visible_events
    ]


# --------------------------------------------------------------------------- H10: CEX Spot Delisting vs HL Perp
def evaluate_h10_spot_delisting_vs_hl(
    *,
    coin: str,
    now_ms: int,
    cex_venue: str,
    delisting_kind: str,
    announced_at_ms: int,
    spot_delist_effective_ms: int,
    hl_perp_open: bool,
    hl_delist_announced: bool,
    entry_price: Decimal,
    affected_cex_spot_vol_usd: Decimal,
    total_global_spot_vol_usd: Decimal,
    hl_oi_usd: Decimal,
    hl_depth_usd: Decimal,
    desired_notional_usd: Decimal,
    hl_funding_rate_hourly: Decimal = _ZERO,
    min_spot_share: Decimal = H10_DEFAULT_MIN_SPOT_SHARE,
    min_hl_oi_usd: Decimal = H10_DEFAULT_MIN_HL_OI_USD,
    min_hl_depth_usd: Decimal = H10_DEFAULT_MIN_HL_DEPTH_USD,
    hard_stop_pct: Decimal = H10_DEFAULT_HARD_STOP_PCT,
    max_funding_drag_bp: Decimal = H10_DEFAULT_MAX_FUNDING_DRAG_BP,
    slippage_side_bp: Decimal = Decimal("5"),
) -> H10DelistingDecision:
    """Score H10 CEX *spot* delisting forced-selling short on HL perp (distinct from failed futures-delist #140)."""
    sym = _validate_coin(coin)
    now = _timestamp_ms(now_ms, "now_ms")
    if not isinstance(cex_venue, str) or not cex_venue.strip():
        raise ValueError("cex_venue must be a non-empty string")
    venue = cex_venue.strip().lower()
    if not isinstance(delisting_kind, str) or not delisting_kind.strip():
        raise ValueError("delisting_kind must be a non-empty string")
    kind = delisting_kind.strip().upper()
    ann = _timestamp_ms(announced_at_ms, "announced_at_ms")
    eff = _timestamp_ms(spot_delist_effective_ms, "spot_delist_effective_ms")
    if eff <= ann:
        raise ValueError("spot_delist_effective_ms must be after announced_at_ms")
    perp_open = _validate_bool(hl_perp_open, "hl_perp_open")
    hl_delist = _validate_bool(hl_delist_announced, "hl_delist_announced")
    px = _positive(entry_price, "entry_price")
    aff_vol = _non_negative(affected_cex_spot_vol_usd, "affected_cex_spot_vol_usd")
    tot_vol = _positive(total_global_spot_vol_usd, "total_global_spot_vol_usd")
    if aff_vol > tot_vol:
        raise ValueError("affected_cex_spot_vol_usd cannot exceed total_global_spot_vol_usd")
    oi = _non_negative(hl_oi_usd, "hl_oi_usd")
    depth = _non_negative(hl_depth_usd, "hl_depth_usd")
    notional = _positive(desired_notional_usd, "desired_notional_usd")
    hl_f = _decimal(hl_funding_rate_hourly, "hl_funding_rate_hourly")
    min_sh = _decimal(min_spot_share, "min_spot_share", minimum=Decimal("0.01"), maximum=_ONE)
    min_oi = _positive(min_hl_oi_usd, "min_hl_oi_usd")
    min_d = _positive(min_hl_depth_usd, "min_hl_depth_usd")
    stop_pct = _decimal(hard_stop_pct, "hard_stop_pct", minimum=Decimal("0.01"), maximum=H9_MAX_HARD_STOP_PCT)
    max_f_drag = _non_negative(max_funding_drag_bp, "max_funding_drag_bp")
    slip = _non_negative(slippage_side_bp, "slippage_side_bp")

    reject_reasons: List[str] = []
    visible = ann <= now

    with localcontext(_CALC_CTX):
        hours_to_eff = Decimal(eff - now) / Decimal(_HOUR_MS)
        spot_share = aff_vol / tot_vol
        stop_price = px * (_ONE + stop_pct)

        if not visible:
            reject_reasons.append("DELISTING_NOT_YET_ANNOUNCED")
        if kind != "CEX_SPOT":
            reject_reasons.append("NOT_CEX_SPOT_DELISTING_REF_HL_EDGE_140")
        if not perp_open or hl_delist:
            reject_reasons.append("HL_PERP_NOT_OPEN")
        if hours_to_eff <= _ZERO:
            reject_reasons.append("SPOT_DELISTING_ALREADY_EFFECTIVE")
        if spot_share < min_sh:
            reject_reasons.append("AFFECTED_SPOT_SHARE_TOO_SMALL")
        if oi < min_oi:
            reject_reasons.append("INSUFFICIENT_HL_OPEN_INTEREST")
        if depth < min_d:
            reject_reasons.append("INSUFFICIENT_HL_DEPTH")

        # Expected short funding over conservative 24h or remaining window
        hold_h = max(_ZERO, min(hours_to_eff, _HOURS_PER_DAY))
        funding_drag_bp = (-hl_f) * hold_h * _BPS
        if funding_drag_bp > max_f_drag:
            reject_reasons.append("SHORT_FUNDING_SQUEEZE_DRAG_EXCEEDED")

        forced_score = spot_share * Decimal("100")
        gross_bp = min(Decimal("500"), spot_share * Decimal("450"))
        maker_rt = _TWO * (HL_MAKER_FEE_BP + slip)
        taker_rt = _TWO * (HL_TAKER_FEE_BP + slip)
        net_maker = gross_bp - max(_ZERO, funding_drag_bp) - maker_rt
        net_taker = gross_bp - max(_ZERO, funding_drag_bp) - taker_rt
        if net_taker <= _ZERO:
            reject_reasons.append("NET_SHORT_EDGE_NON_POSITIVE")

        approved_size = min(notional, depth * Decimal("0.10"))
        if approved_size < Decimal("10"):
            reject_reasons.append("APPROVED_NOTIONAL_BELOW_MIN_ORDER")

    action = "SHORT_HL_PERP" if not reject_reasons else "REJECT"
    direction = -1 if action == "SHORT_HL_PERP" else 0
    if action != "SHORT_HL_PERP":
        approved_size = _ZERO

    payload: Dict[str, Any] = {
        "coin": sym,
        "now_ms": now,
        "cex_venue": venue,
        "delisting_kind": kind,
        "hl_perp_open": perp_open and not hl_delist,
        "visible": visible,
        "hours_to_effective": _q(hours_to_eff),
        "affected_spot_volume_share": _q(spot_share),
        "forced_selling_score": _q(forced_score),
        "direction": direction,
        "approved_notional_usd": _q(approved_size),
        "hard_stop_pct": _q(stop_pct),
        "hard_stop_price": _q(stop_price, _Q6),
        "expected_gross_bp": _q(gross_bp),
        "expected_funding_drag_bp": _q(funding_drag_bp),
        "expected_net_maker_bp": _q(net_maker),
        "expected_net_taker_bp": _q(net_taker),
        "action": action,
        "reject_reasons": tuple(reject_reasons),
    }
    return H10DelistingDecision(**payload, snapshot_sha256=compute_snapshot_sha256(payload))


# --------------------------------------------------------------------------- H11: Index / ETF Rebalance Flow
def evaluate_h11_index_rebalance_flow(
    *,
    coin: str,
    now_ms: int,
    index_name: str,
    announced_at_ms: int,
    effective_ms: int,
    tracking_aum_usd: Decimal,
    current_weight: Decimal,
    target_weight: Decimal,
    adv_24h_usd: Decimal,
    orderbook_depth_usd: Decimal,
    desired_notional_usd: Decimal,
    already_priced_in_bp: Decimal = _ZERO,
    hl_funding_rate_hourly: Decimal = _ZERO,
    xyz_growth_mode: bool = True,
    impact_coeff_bp: Decimal = H11_DEFAULT_IMPACT_COEFF_BP,
    slippage_side_bp: Decimal = Decimal("2"),
    min_flow_to_adv: Decimal = Decimal("0.25"),
) -> H11RebalanceDecision:
    """Score announced equity (HL ``xyz:``) or crypto ETF/index rebalance flow sizing."""
    sym = _validate_coin(coin)
    now = _timestamp_ms(now_ms, "now_ms")
    if not isinstance(index_name, str) or not index_name.strip():
        raise ValueError("index_name must be a non-empty string")
    idx = index_name.strip().upper()
    ann = _timestamp_ms(announced_at_ms, "announced_at_ms")
    eff = _timestamp_ms(effective_ms, "effective_ms")
    if eff <= ann:
        raise ValueError("effective_ms must be strictly after announced_at_ms")
    aum = _positive(tracking_aum_usd, "tracking_aum_usd")
    w_cur = _decimal(current_weight, "current_weight", minimum=_ZERO, maximum=_ONE)
    w_tgt = _decimal(target_weight, "target_weight", minimum=_ZERO, maximum=_ONE)
    adv = _positive(adv_24h_usd, "adv_24h_usd")
    depth = _non_negative(orderbook_depth_usd, "orderbook_depth_usd")
    notional = _positive(desired_notional_usd, "desired_notional_usd")
    priced_bp = _non_negative(already_priced_in_bp, "already_priced_in_bp")
    hl_f = _decimal(hl_funding_rate_hourly, "hl_funding_rate_hourly")
    growth = _validate_bool(xyz_growth_mode, "xyz_growth_mode")
    imp_coeff = _positive(impact_coeff_bp, "impact_coeff_bp")
    slip = _non_negative(slippage_side_bp, "slippage_side_bp")
    min_f2a = _positive(min_flow_to_adv, "min_flow_to_adv")

    is_equity_xyz = idx in H11_EQUITY_INDICES or sym.startswith("XYZ:")
    asset_class = "EQUITY_INDEX_XYZ" if is_equity_xyz else "CRYPTO_INDEX_ETF"
    venue_market = sym if sym.startswith("XYZ:") else (f"XYZ:{sym}" if is_equity_xyz else f"HL:{sym}")

    if is_equity_xyz:
        maker_side = XYZ_GROWTH_MAKER_BP if growth else XYZ_STANDARD_MAKER_BP
        taker_side = XYZ_GROWTH_TAKER_BP if growth else XYZ_STANDARD_TAKER_BP
    else:
        maker_side = HL_MAKER_FEE_BP
        taker_side = HL_TAKER_FEE_BP

    reject_reasons: List[str] = []
    visible = ann <= now

    with localcontext(_CALC_CTX):
        hours_to_eff = Decimal(eff - now) / Decimal(_HOUR_MS)
        delta_w = w_tgt - w_cur
        passive_flow = aum * abs(delta_w)
        flow_to_adv = passive_flow / adv

        if not visible:
            reject_reasons.append("REBALANCE_NOT_YET_ANNOUNCED")
        if hours_to_eff <= _ZERO:
            reject_reasons.append("REBALANCE_ALREADY_EFFECTIVE")
        if delta_w == _ZERO:
            reject_reasons.append("ZERO_WEIGHT_CHANGE")
        if flow_to_adv < min_f2a:
            reject_reasons.append("PASSIVE_FLOW_TOO_SMALL_VS_ADV")
        if depth < Decimal("25000"):
            reject_reasons.append("INSUFFICIENT_ORDERBOOK_DEPTH")

        direction = 1 if delta_w > _ZERO else (-1 if delta_w < _ZERO else 0)
        gross_impact = min(H11_MAX_MODELED_IMPACT_BP, flow_to_adv * imp_coeff)
        residual_impact = max(_ZERO, gross_impact - priced_bp)

        hold_h = max(_ZERO, min(hours_to_eff, Decimal("120")))
        # Positive direction (long) pays positive funding; short pays negative funding
        funding_drag_bp = Decimal(direction) * hl_f * hold_h * _BPS
        maker_rt = _TWO * maker_side
        taker_rt = _TWO * taker_side
        slip_rt = _TWO * slip

        net_maker = residual_impact - funding_drag_bp - maker_rt - slip_rt
        net_taker = residual_impact - funding_drag_bp - taker_rt - slip_rt
        if net_maker <= _ZERO:
            reject_reasons.append("RESIDUAL_EDGE_BELOW_MAKER_COSTS")

        approved_size = min(notional, depth * Decimal("0.10"), passive_flow * Decimal("0.05"))
        if approved_size < Decimal("10"):
            reject_reasons.append("APPROVED_NOTIONAL_BELOW_MIN_ORDER")

    if not reject_reasons:
        action = "LONG_INCLUSION_FLOW" if direction == 1 else "SHORT_EXCLUSION_FLOW"
    else:
        action = "SKIP"
        direction = 0
        approved_size = _ZERO

    payload: Dict[str, Any] = {
        "coin": sym,
        "now_ms": now,
        "index_name": idx,
        "asset_class": asset_class,
        "venue_market": venue_market,
        "xyz_growth_mode": growth if is_equity_xyz else False,
        "visible": visible,
        "hours_to_effective": _q(hours_to_eff),
        "delta_weight": _q(delta_w, _Q6),
        "passive_flow_usd": _q(passive_flow),
        "flow_to_adv_ratio": _q(flow_to_adv),
        "direction": direction,
        "gross_modeled_impact_bp": _q(gross_impact),
        "already_priced_in_bp": _q(priced_bp),
        "residual_impact_bp": _q(residual_impact),
        "expected_funding_drag_bp": _q(funding_drag_bp),
        "maker_rt_fee_bp": _q(maker_rt),
        "taker_rt_fee_bp": _q(taker_rt),
        "expected_net_maker_bp": _q(net_maker),
        "expected_net_taker_bp": _q(net_taker),
        "approved_notional_usd": _q(approved_size),
        "action": action,
        "reject_reasons": tuple(reject_reasons),
    }
    return H11RebalanceDecision(**payload, snapshot_sha256=compute_snapshot_sha256(payload))


# --------------------------------------------------------------------------- H12: Deribit Friday 08:00 UTC Expiry Pin
def is_deribit_friday_0800_utc(timestamp_ms: int) -> bool:
    ts = _timestamp_ms(timestamp_ms, "timestamp_ms")
    if ts % 1000 != 0:
        return False
    dt = datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc)
    return dt.weekday() == 4 and dt.hour == 8 and dt.minute == 0 and dt.second == 0


def _decimal_exp_neg(x: Decimal) -> Decimal:
    """High-precision exp(-x) for non-negative x using Decimal.exp()."""
    if x <= _ZERO:
        return _ONE
    if x > Decimal("50"):
        return _ZERO
    with localcontext(_CALC_CTX):
        return (-x).exp()


def evaluate_h12_deribit_expiry_pin(
    *,
    coin: str,
    now_ms: int,
    telemetry_timestamp_ms: int,
    expiry_timestamp_ms: int,
    spot_price: Decimal,
    oi_surface: Sequence[OptionStrikeOI],
    dealer_net_gamma_positive: bool = True,
    implied_vol_annual: Decimal = Decimal("0.60"),
    max_window_hours: Decimal = H12_DEFAULT_MAX_WINDOW_HOURS,
    min_concentration_ratio: Decimal = H12_DEFAULT_MIN_CONCENTRATION,
    min_distance_bp: Decimal = H12_DEFAULT_MIN_DISTANCE_BP,
    max_distance_bp: Decimal = H12_DEFAULT_MAX_DISTANCE_BP,
    pull_capture_frac: Decimal = H12_DEFAULT_PULL_CAPTURE_FRAC,
    slippage_side_bp: Decimal = Decimal("1.5"),
    max_age_ms: int = 300_000,
) -> H12ExpiryPinDecision:
    """Compute Deribit Friday 08:00 UTC dealer gamma-pin magnet and Max-Pain strike from OI surface."""
    sym = _validate_coin(coin)
    now = _timestamp_ms(now_ms, "now_ms")
    _check_freshness(telemetry_timestamp_ms, now, max_age_ms, label="h12_oi_surface")
    exp_ms = _timestamp_ms(expiry_timestamp_ms, "expiry_timestamp_ms")
    spot = _positive(spot_price, "spot_price")
    pos_gamma = _validate_bool(dealer_net_gamma_positive, "dealer_net_gamma_positive")
    iv = _positive(implied_vol_annual, "implied_vol_annual")
    max_win_h = _positive(max_window_hours, "max_window_hours")
    min_conc = _decimal(min_concentration_ratio, "min_concentration_ratio", minimum=Decimal("0.01"), maximum=_ONE)
    min_dist = _non_negative(min_distance_bp, "min_distance_bp")
    max_dist = _positive(max_distance_bp, "max_distance_bp")
    capture = _decimal(pull_capture_frac, "pull_capture_frac", minimum=Decimal("0.05"), maximum=_ONE)
    slip = _non_negative(slippage_side_bp, "slippage_side_bp")

    if not oi_surface:
        raise ValueError("oi_surface must contain at least one OptionStrikeOI")

    is_fri_08 = is_deribit_friday_0800_utc(exp_ms)
    reject_reasons: List[str] = []

    with localcontext(_CALC_CTX):
        hours_to_exp = Decimal(exp_ms - now) / Decimal(_HOUR_MS)
        if not is_fri_08:
            reject_reasons.append("EXPIRY_NOT_DERIBIT_FRIDAY_0800_UTC")
        if hours_to_exp <= _ZERO:
            reject_reasons.append("EXPIRY_ALREADY_PASSED")
        elif hours_to_exp > max_win_h:
            reject_reasons.append("OUTSIDE_EXPIRY_PIN_WINDOW")

        # Aggregate OI per strike (handles duplicate strike entries deterministically)
        by_strike: Dict[Decimal, Tuple[Decimal, Decimal, Optional[Decimal]]] = {}
        for row in oi_surface:
            prev_c, prev_p, prev_g = by_strike.get(row.strike_price, (_ZERO, _ZERO, None))
            new_g: Optional[Decimal]
            if row.dealer_gamma_usd_per_1pct is not None:
                new_g = (prev_g or _ZERO) + row.dealer_gamma_usd_per_1pct
            else:
                new_g = prev_g
            by_strike[row.strike_price] = (prev_c + row.call_oi_contracts, prev_p + row.put_oi_contracts, new_g)

        strikes = sorted(by_strike.keys())
        total_oi = sum((by_strike[k][0] + by_strike[k][1] for k in strikes), _ZERO)
        if total_oi <= _ZERO:
            raise ValueError("oi_surface total open interest must be positive")

        # 1) Exact Max-Pain strike: minimizes aggregate intrinsic payout to option buyers
        best_mp_strike = strikes[0]
        best_mp_payout: Optional[Decimal] = None
        for settle_k in strikes:
            payout = _ZERO
            for k in strikes:
                c_oi, p_oi, _ = by_strike[k]
                if settle_k > k:
                    payout += (settle_k - k) * c_oi
                elif settle_k < k:
                    payout += (k - settle_k) * p_oi
            if best_mp_payout is None or payout < best_mp_payout:
                best_mp_payout = payout
                best_mp_strike = settle_k

        # 2) Dealer gamma-pin magnet strike within max_distance_bp of spot
        sigma_rem = iv * (max(hours_to_exp, Decimal("0.5")) / _HOURS_PER_YEAR).sqrt()
        sigma_floor = max(sigma_rem, Decimal("0.01"))

        magnet_strike = strikes[0]
        magnet_score = Decimal("-1")
        magnet_gamma_sum = _ZERO
        for k in strikes:
            c_oi, p_oi, explicit_g = by_strike[k]
            k_oi = c_oi + p_oi
            rel_dist = abs(k - spot) / spot
            if explicit_g is not None:
                magnet_gamma_sum += explicit_g
            if rel_dist * _BPS > max_dist:
                continue
            if explicit_g is not None:
                score = explicit_g if pos_gamma else _ZERO
            else:
                # Proximity-weighted Gaussian gamma kernel around strike
                z = rel_dist / sigma_floor
                score = k_oi * _decimal_exp_neg(Decimal("0.5") * z * z)
            if score > magnet_score:
                magnet_score = score
                magnet_strike = k

        if magnet_score <= _ZERO:
            # Fallback to highest-OI strike if none fell inside max_distance_bp
            magnet_strike = max(strikes, key=lambda k: by_strike[k][0] + by_strike[k][1])

        magnet_oi = by_strike[magnet_strike][0] + by_strike[magnet_strike][1]
        pin_conc = magnet_oi / total_oi
        dist_bp = ((magnet_strike - spot) / spot) * _BPS

        # Determine effective dealer gamma regime
        effective_pos_gamma = pos_gamma and (magnet_gamma_sum >= _ZERO)
        gamma_regime = "LONG_GAMMA_PIN" if effective_pos_gamma else "SHORT_GAMMA_REPULSION"
        if not effective_pos_gamma:
            reject_reasons.append("SHORT_GAMMA_REPULSION_REGIME")
        if pin_conc < min_conc:
            reject_reasons.append("PIN_CONCENTRATION_BELOW_THRESHOLD")
        if abs(dist_bp) < min_dist:
            reject_reasons.append("SPOT_ALREADY_PINNED_AT_MAGNET")
        elif abs(dist_bp) > max_dist:
            reject_reasons.append("MAGNET_TOO_FAR_FROM_SPOT")

        direction = 1 if dist_bp > _ZERO else (-1 if dist_bp < _ZERO else 0)
        gross_pull_bp = abs(dist_bp) * capture
        maker_rt = _TWO * (HL_MAKER_FEE_BP + slip)
        taker_rt = _TWO * (HL_TAKER_FEE_BP + slip)
        net_maker = gross_pull_bp - maker_rt
        net_taker = gross_pull_bp - taker_rt
        if net_maker <= _ZERO:
            reject_reasons.append("EXPECTED_PIN_PULL_BELOW_COSTS")

    if not reject_reasons:
        action = "TRADE_TOWARD_MAGNET_PIN"
    else:
        action = "NO_PIN_TRADE"
        direction = 0

    payload: Dict[str, Any] = {
        "coin": sym,
        "now_ms": now,
        "expiry_timestamp_ms": exp_ms,
        "is_friday_0800_utc": is_fri_08,
        "hours_to_expiry": _q(hours_to_exp),
        "spot_price": _q(spot, _Q6),
        "magnet_strike": _q(magnet_strike, _Q6),
        "max_pain_strike": _q(best_mp_strike, _Q6),
        "total_expiry_oi": _q(total_oi),
        "magnet_strike_oi": _q(magnet_oi),
        "pin_concentration_ratio": _q(pin_conc),
        "distance_to_magnet_bp": _q(dist_bp),
        "dealer_gamma_regime": gamma_regime,
        "direction": direction,
        "expected_pull_gross_bp": _q(gross_pull_bp),
        "expected_net_maker_bp": _q(net_maker),
        "expected_net_taker_bp": _q(net_taker),
        "action": action,
        "reject_reasons": tuple(reject_reasons),
    }
    return H12ExpiryPinDecision(**payload, snapshot_sha256=compute_snapshot_sha256(payload))


# --------------------------------------------------------------------------- H13: Korea / Upbit Premium & Listing Pop
def evaluate_h13_korea_premium_and_upbit(
    *,
    coin: str,
    now_ms: int,
    telemetry_timestamp_ms: int,
    upbit_price_krw: Decimal,
    fx_krw_per_usd: Decimal,
    global_price_usd: Decimal,
    listing_announced_at_ms: Optional[int] = None,
    listing_trading_open_ms: Optional[int] = None,
    upbit_market_pair: str = "KRW",
    pre_pop_return_bp: Decimal = _ZERO,
    hl_perp_available: bool = True,
    hl_depth_usd: Decimal = Decimal("250000"),
    max_chase_seconds: Decimal = H13_DEFAULT_MAX_CHASE_SECONDS,
    max_already_pumped_bp: Decimal = H13_DEFAULT_MAX_ALREADY_PUMPED_BP,
    min_hl_depth_usd: Decimal = H13_DEFAULT_MIN_HL_DEPTH_USD,
    max_age_ms: int = 120_000,
) -> H13KoreaDecision:
    """Measure KRW vs USD Kimchi premium sentiment regime & emit Meme Desk M8 Upbit listing pop signal."""
    sym = _validate_coin(coin)
    now = _timestamp_ms(now_ms, "now_ms")
    _check_freshness(telemetry_timestamp_ms, now, max_age_ms, label="h13_korea_quote")
    krw_px = _positive(upbit_price_krw, "upbit_price_krw")
    fx = _positive(fx_krw_per_usd, "fx_krw_per_usd")
    glob_px = _positive(global_price_usd, "global_price_usd")
    pair = str(upbit_market_pair).strip().upper()
    if pair not in H13_VALID_UPBIT_PAIRS:
        raise ValueError(f"upbit_market_pair must be one of {sorted(H13_VALID_UPBIT_PAIRS)}, got {upbit_market_pair!r}")
    pumped_bp = _decimal(pre_pop_return_bp, "pre_pop_return_bp")
    hl_avail = _validate_bool(hl_perp_available, "hl_perp_available")
    hl_depth = _non_negative(hl_depth_usd, "hl_depth_usd")
    max_chase = _positive(max_chase_seconds, "max_chase_seconds")
    max_pump = _positive(max_already_pumped_bp, "max_already_pumped_bp")
    min_d = _positive(min_hl_depth_usd, "min_hl_depth_usd")

    with localcontext(_CALC_CTX):
        usd_implied = krw_px / fx
        prem_pct = (usd_implied - glob_px) / glob_px
        prem_bp = prem_pct * _BPS

        if prem_pct >= H13_MANIA_THRESHOLD:
            regime = "MANIA_OVERHEATED"
            sent_dir = -1  # Contrarian overheated caution
        elif prem_pct >= H13_ELEVATED_THRESHOLD:
            regime = "ELEVATED_RETAIL_BID"
            sent_dir = 1
        elif prem_pct < H13_DISCOUNT_THRESHOLD:
            regime = "DISCOUNT_CAPITULATION"
            sent_dir = 1   # Local capitulation mean-reversion buy
        else:
            regime = "NEUTRAL"
            sent_dir = 0

        # Upbit listing pop velocity signal feeding Meme Desk M8
        listing_visible = False
        m8_rejects: List[str] = []
        elapsed_s = _ZERO
        rem_edge_bp = _ZERO
        urgency = "NONE"

        if listing_announced_at_ms is not None:
            ann_ms = _timestamp_ms(listing_announced_at_ms, "listing_announced_at_ms")
            if ann_ms <= now:
                listing_visible = True
                elapsed_s = Decimal(now - ann_ms) / Decimal(_SEC_MS)
                # KRW spot listings carry strongest retail flow; BTC/USDT pairs substantially smaller
                base_pop_bp = Decimal("1800") if pair == "KRW" else Decimal("450")
                if listing_trading_open_ms is not None:
                    open_ms = _timestamp_ms(listing_trading_open_ms, "listing_trading_open_ms")
                    if now >= open_ms:
                        m8_rejects.append("UPBIT_TRADING_ALREADY_OPEN")
                else:
                    open_ms = ann_ms + 2 * _HOUR_MS

                if elapsed_s > max_chase:
                    m8_rejects.append("CHASE_LATENCY_WINDOW_EXPIRED")
                if pumped_bp > max_pump:
                    m8_rejects.append("ALREADY_PUMPED_PAST_CHASE_CAP")
                if not hl_avail:
                    m8_rejects.append("NO_HL_PERP_EXECUTION_RAIL")
                if hl_depth < min_d:
                    m8_rejects.append("INSUFFICIENT_HL_DEPTH")

                rem_edge_bp = max(_ZERO, base_pop_bp - max(_ZERO, pumped_bp) - _TWO * HL_TAKER_FEE_BP)
                if rem_edge_bp <= Decimal("50"):
                    m8_rejects.append("REMAINING_POP_EDGE_TOO_SMALL")

                if not m8_rejects:
                    urgency = "IMMEDIATE_KRW_SNIPE" if pair == "KRW" and elapsed_s <= Decimal("60") else "STANDARD_POP"
            else:
                open_ms = None
                m8_rejects.append("LISTING_NOT_YET_ANNOUNCED")
        else:
            open_ms = None
            m8_rejects.append("NO_LISTING_ANNOUNCEMENT")

        m8_eligible = listing_visible and not m8_rejects
        m8_signal: Dict[str, Any] = {
            "feed_target": "MEME_DESK_M8",
            "coin": sym,
            "upbit_market_pair": pair,
            "eligible": m8_eligible,
            "direction": 1 if m8_eligible else 0,
            "urgency_tier": urgency,
            "elapsed_seconds": _q(elapsed_s),
            "pre_pop_return_bp": _q(pumped_bp),
            "remaining_pop_edge_bp": _q(rem_edge_bp),
            "max_chase_bp": _q(max_pump),
            "exit_before_trading_open_ms": open_ms,
            "reject_reasons": list(m8_rejects),
        }

    payload: Dict[str, Any] = {
        "coin": sym,
        "now_ms": now,
        "upbit_price_krw": _q(krw_px, _Q6),
        "fx_krw_per_usd": _q(fx, _Q4),
        "upbit_usd_implied": _q(usd_implied, _Q6),
        "global_price_usd": _q(glob_px, _Q6),
        "kimchi_premium_pct": _q(prem_pct, _Q6),
        "kimchi_premium_bp": _q(prem_bp),
        "sentiment_regime": regime,
        "sentiment_signal_direction": sent_dir,
        "listing_event_visible": listing_visible,
        "m8_cex_sniper_signal": m8_signal,
    }
    return H13KoreaDecision(**payload, snapshot_sha256=compute_snapshot_sha256(payload))


# --------------------------------------------------------------------------- Track A #3a: TWAP-Follow & Coupling #4
def evaluate_twap_follow(
    twap: TwapOrder,
    *,
    now_ms: int,
    desired_notional_usd: Decimal,
    visibility_delay_ms: int = TWAP_DEFAULT_VISIBILITY_DELAY_MS,
    min_remaining_minutes: Decimal = TWAP_DEFAULT_MIN_REMAINING_MIN,
    min_adv_share: Decimal = TWAP_DEFAULT_MIN_ADV_SHARE,
    slippage_side_bp: Decimal = Decimal("2"),
) -> TwapFollowDecision:
    """Trade WITH a verified active Hyperliquid TWAP strictly for its remaining duration."""
    now = _timestamp_ms(now_ms, "now_ms")
    notional = _positive(desired_notional_usd, "desired_notional_usd")
    vis_delay = _integer(visibility_delay_ms, "visibility_delay_ms", minimum=0)
    min_rem_m = _positive(min_remaining_minutes, "min_remaining_minutes")
    min_adv = _positive(min_adv_share, "min_adv_share")
    slip = _non_negative(slippage_side_bp, "slippage_side_bp")

    visible = now >= (twap.recv_ms + vis_delay)
    reject_reasons: List[str] = []

    with localcontext(_CALC_CTX):
        rem_ms = max(0, twap.end_ms - now)
        rem_min = Decimal(rem_ms) / Decimal(_MIN_MS)
        rem_adv_share = twap.remaining_notional_usd / twap.adv_24h_usd
        slice_rate = twap.remaining_notional_usd / rem_min if rem_min > _ZERO else _ZERO

        if not visible:
            reject_reasons.append("TWAP_NOT_YET_CAUSALLY_VISIBLE")
        if not twap.verified_onchain:
            reject_reasons.append("TWAP_NOT_VERIFIED_ONCHAIN")
        if twap.status != "ACTIVE":
            reject_reasons.append(f"TWAP_STATUS_{twap.status}")
        if rem_ms <= 0 or twap.remaining_notional_usd <= _ZERO:
            reject_reasons.append("TWAP_NO_REMAINING_DURATION_OR_SIZE")
        elif rem_min < min_rem_m:
            reject_reasons.append("TWAP_REMAINING_DURATION_TOO_SHORT")
        if rem_adv_share < min_adv:
            reject_reasons.append("TWAP_REMAINING_SIZE_BELOW_ADV_THRESHOLD")
        if twap.orderbook_depth_usd < Decimal("25000"):
            reject_reasons.append("INSUFFICIENT_ORDERBOOK_DEPTH")

        # Modeled impact drift during remaining TWAP execution (capped at 150 bp)
        gross_drift_bp = min(Decimal("150"), rem_adv_share * Decimal("2200"))
        # Funding cost over remaining duration (hours)
        rem_hours = rem_min / Decimal("60")
        funding_cost_bp = Decimal(twap.direction) * twap.hl_funding_rate_hourly * rem_hours * _BPS
        maker_rt = _TWO * (HL_MAKER_FEE_BP + slip)
        taker_rt = _TWO * (HL_TAKER_FEE_BP + slip)

        net_maker = gross_drift_bp - funding_cost_bp - maker_rt
        net_taker = gross_drift_bp - funding_cost_bp - taker_rt
        if net_maker <= _ZERO:
            reject_reasons.append("TWAP_FOLLOW_EDGE_BELOW_COSTS")

        approved_size = min(notional, twap.orderbook_depth_usd * Decimal("0.10"), twap.remaining_notional_usd * Decimal("0.20"))
        if approved_size < Decimal("10"):
            reject_reasons.append("APPROVED_NOTIONAL_BELOW_MIN_ORDER")

    if not reject_reasons:
        action = "FOLLOW_TWAP_LONG" if twap.direction == 1 else "FOLLOW_TWAP_SHORT"
        direction = twap.direction
    else:
        action = "SKIP"
        direction = 0
        approved_size = _ZERO

    payload: Dict[str, Any] = {
        "twap_id": twap.twap_id,
        "coin": twap.coin,
        "now_ms": now,
        "visible": visible,
        "remaining_minutes": _q(rem_min),
        "remaining_adv_share": _q(rem_adv_share, _Q6),
        "slice_rate_usd_per_min": _q(slice_rate),
        "direction": direction,
        "hold_until_ms": twap.end_ms,
        "expected_gross_drift_bp": _q(gross_drift_bp),
        "expected_funding_cost_bp": _q(funding_cost_bp),
        "expected_net_maker_bp": _q(net_maker),
        "expected_net_taker_bp": _q(net_taker),
        "approved_notional_usd": _q(approved_size),
        "action": action,
        "reject_reasons": tuple(reject_reasons),
    }
    return TwapFollowDecision(**payload, snapshot_sha256=compute_snapshot_sha256(payload))


def evaluate_coupling4_weekend_fade_twap_veto(
    *,
    coin: str,
    proposed_fade_direction: int,
    now_ms: int,
    active_twaps: Sequence[TwapOrder],
    visibility_delay_ms: int = TWAP_DEFAULT_VISIBILITY_DELAY_MS,
    veto_min_notional_usd: Decimal = COUPLING4_DEFAULT_VETO_MIN_NOTIONAL_USD,
) -> Coupling4VetoDecision:
    """Coupling #4 (TWAP x Fade): NEVER fade a weekend move into a working TWAP on the same market."""
    sym = _validate_coin(coin)
    fade_dir = _integer(proposed_fade_direction, "proposed_fade_direction", minimum=-1, maximum=1)
    if fade_dir == 0:
        raise ValueError("proposed_fade_direction must be +1 (long fade) or -1 (short fade)")
    now = _timestamp_ms(now_ms, "now_ms")
    vis_delay = _integer(visibility_delay_ms, "visibility_delay_ms", minimum=0)
    min_ntl = _non_negative(veto_min_notional_usd, "veto_min_notional_usd")

    opposing_ids: List[str] = []
    supporting_ids: List[str] = []
    opposing_notional = _ZERO

    for tw in active_twaps:
        if tw.coin != sym:
            continue
        # Strict causal visibility + verified active check
        if now < tw.recv_ms + vis_delay:
            continue
        if not tw.verified_onchain or tw.status != "ACTIVE":
            continue
        if now >= tw.end_ms or tw.remaining_notional_usd < min_ntl:
            continue
        if tw.direction == -fade_dir:
            opposing_ids.append(tw.twap_id)
            opposing_notional += tw.remaining_notional_usd
        elif tw.direction == fade_dir:
            supporting_ids.append(tw.twap_id)

    opposing_ids.sort()
    supporting_ids.sort()
    veto = len(opposing_ids) > 0
    confluence = (not veto) and (len(supporting_ids) > 0)

    if veto:
        reason = "COUPLING_4_VETO_WORKING_TWAP_OPPOSES_FADE"
    elif confluence:
        reason = "TWAP_CONFLUENCE_SUPPORTS_WEEKEND_FADE"
    else:
        reason = "NO_CONFLICTING_ACTIVE_TWAP"

    payload: Dict[str, Any] = {
        "coin": sym,
        "now_ms": now,
        "proposed_fade_direction": fade_dir,
        "veto": veto,
        "confluence": confluence,
        "opposing_twap_ids": tuple(opposing_ids),
        "supporting_twap_ids": tuple(supporting_ids),
        "opposing_remaining_notional_usd": _q(opposing_notional),
        "reason": reason,
    }
    return Coupling4VetoDecision(**payload, snapshot_sha256=compute_snapshot_sha256(payload))


# --------------------------------------------------------------------------- Track A #3b: Depeg-With-Redemption & Coupling #6
def evaluate_depeg_redemption(
    *,
    asset: str,
    asset_kind: str,
    now_ms: int,
    telemetry_timestamp_ms: int,
    market_price: Decimal,
    fair_redemption_value: Decimal = _ONE,
    redemption_rail_verified: bool,
    redemption_contract_address: str,
    redemption_paused: bool = False,
    backing_ratio: Decimal = _ONE,
    redemption_days: Decimal = Decimal("3"),
    redemption_capacity_usd: Decimal = Decimal("1000000"),
    desired_notional_usd: Decimal = Decimal("5000"),
    max_entry_price_ratio: Decimal = DEPEG_DEFAULT_MAX_ENTRY_PRICE,
    max_redemption_days: Decimal = DEPEG_DEFAULT_MAX_REDEMPTION_DAYS,
    min_backing_ratio: Decimal = DEPEG_DEFAULT_MIN_BACKING_RATIO,
    entry_fee_bp: Decimal = Decimal("10"),
    slippage_bp: Decimal = Decimal("15"),
    redemption_fee_bp: Decimal = Decimal("10"),
    gas_cost_usd: Decimal = Decimal("5"),
    financing_apr: Decimal = Decimal("0.06"),
    min_net_redemption_bp: Decimal = DEPEG_DEFAULT_MIN_NET_BP,
    # Coupling #6 (Distress x Carry) optional perp funding overlay
    perp_venue_available: bool = False,
    perp_funding_rate_hourly: Optional[Decimal] = None,
    coupling6_max_pair_ratio: Decimal = COUPLING6_DEFAULT_MAX_PAIR_RATIO,
    max_age_ms: int = 300_000,
) -> DepegRedemptionDecision:
    """Score stablecoin/LST depeg buys below 0.97 ONLY with a verified solvent on-chain redemption rail.

    Fail-closed invariant:
      - Unbacked, undercollateralized (``backing_ratio < 1.00``), paused, unverified,
        invalid/zero-address contract, or overly slow (``redemption_days > max_redemption_days``)
        depegs are STRICTLY REJECTED (``REJECT_INSOLVENT_OR_UNVERIFIED``).
      - Coupling #6 (``Distress x Carry``) pairs an extreme negative-funding perp long ONLY
        when every solvency & redemption-rail gate has already passed.
    """
    sym = _validate_coin(asset, "asset")
    kind = str(asset_kind).strip().upper()
    if kind not in ("STABLECOIN", "LST"):
        raise ValueError(f"asset_kind must be 'STABLECOIN' or 'LST', got {asset_kind!r}")
    now = _timestamp_ms(now_ms, "now_ms")
    _check_freshness(telemetry_timestamp_ms, now, max_age_ms, label="depeg_telemetry")
    px = _positive(market_price, "market_price")
    fair_val = _positive(fair_redemption_value, "fair_redemption_value")
    rail_ok = _validate_bool(redemption_rail_verified, "redemption_rail_verified")
    paused = _validate_bool(redemption_paused, "redemption_paused")
    backing = _non_negative(backing_ratio, "backing_ratio")
    red_days = _non_negative(redemption_days, "redemption_days")
    red_cap = _non_negative(redemption_capacity_usd, "redemption_capacity_usd")
    notional = _positive(desired_notional_usd, "desired_notional_usd")
    max_ratio = _decimal(max_entry_price_ratio, "max_entry_price_ratio", minimum=Decimal("0.10"), maximum=Decimal("0.999"))
    max_days = _positive(max_redemption_days, "max_redemption_days")
    min_back = _positive(min_backing_ratio, "min_backing_ratio")
    e_fee = _non_negative(entry_fee_bp, "entry_fee_bp")
    slip = _non_negative(slippage_bp, "slippage_bp")
    r_fee = _non_negative(redemption_fee_bp, "redemption_fee_bp")
    gas_usd = _non_negative(gas_cost_usd, "gas_cost_usd")
    fin_apr = _non_negative(financing_apr, "financing_apr")
    min_net = _non_negative(min_net_redemption_bp, "min_net_redemption_bp")
    perp_avail = _validate_bool(perp_venue_available, "perp_venue_available")
    perp_f = None if perp_funding_rate_hourly is None else _decimal(perp_funding_rate_hourly, "perp_funding_rate_hourly")
    c6_ratio = _decimal(coupling6_max_pair_ratio, "coupling6_max_pair_ratio", minimum=_ZERO, maximum=_ONE)

    addr_clean = redemption_contract_address.strip() if isinstance(redemption_contract_address, str) else ""
    solvency_rejects: List[str] = []
    other_rejects: List[str] = []

    if not rail_ok:
        solvency_rejects.append("NO_VERIFIED_ONCHAIN_REDEMPTION_RAIL")
    if not _is_valid_onchain_contract(addr_clean):
        solvency_rejects.append("INVALID_REDEMPTION_CONTRACT_ADDRESS")
    if paused:
        solvency_rejects.append("REDEMPTION_RAIL_PAUSED")
    if backing < min_back:
        solvency_rejects.append("INSOLVENT_UNDERCOLLATERALIZED_BACKING")
    if red_days > max_days:
        solvency_rejects.append("REDEMPTION_WINDOW_EXCEEDS_MAX_DAYS")
    if red_cap < notional:
        other_rejects.append("INSUFFICIENT_REDEMPTION_CAPACITY")

    with localcontext(_CALC_CTX):
        price_ratio = px / fair_val
        if price_ratio >= max_ratio:
            other_rejects.append("PRICE_NOT_BELOW_DEPEG_THRESHOLD")
        if fair_val <= px:
            other_rejects.append("NO_POSITIVE_REDEMPTION_DISCOUNT")

        gross_disc_bp = ((fair_val - px) / px) * _BPS
        gas_bp = (gas_usd / notional) * _BPS
        fin_bp = fin_apr * (red_days / _DAYS_PER_YEAR) * _BPS
        total_costs_bp = e_fee + slip + r_fee + gas_bp + fin_bp
        net_red_bp = gross_disc_bp - total_costs_bp
        eff_days = max(red_days, Decimal("0.25"))
        ann_apr = (net_red_bp / _BPS) * (_DAYS_PER_YEAR / eff_days)

        if net_red_bp < min_net:
            other_rejects.append("NET_REDEMPTION_EDGE_BELOW_MIN_THRESHOLD")

        all_rejects = solvency_rejects + other_rejects
        passed_all = len(all_rejects) == 0

        # Coupling #6 (Distress x Carry): NEVER enabled unless solvency & redemption gates ALL pass!
        c6_enabled = False
        c6_side = "NONE"
        c6_pair_notional = _ZERO
        c6_bonus_bp = _ZERO
        c6_regime = "INACTIVE"
        c6_reason = "SOLVENCY_OR_REDEMPTION_GATE_FAILED" if not passed_all else "NO_EXTREME_PERP_FUNDING"

        if passed_all and perp_avail and perp_f is not None:
            if perp_f <= COUPLING6_MIN_NEG_FUNDING_HOURLY:
                # Panic shorts crowded in -> long perp gets paid extreme negative funding!
                c6_enabled = True
                c6_side = "LONG_PERP_RECEIVE_PANIC_FUNDING"
                c6_pair_notional = notional * c6_ratio
                hold_h = max(Decimal("6"), red_days * _HOURS_PER_DAY)
                # Decayed funding collection less HL taker RT entry/exit
                raw_fund_bp = (-perp_f) * hold_h * COUPLING6_FUNDING_DECAY * _BPS - _TWO * HL_TAKER_FEE_BP
                c6_bonus_bp = max(_ZERO, raw_fund_bp * c6_ratio)
                c6_regime = "PANIC_SHORT_CROWDING_LONG_CARRY"
                c6_reason = "PAIRED_DISTRESS_BUY_WITH_LONG_PERP_FUNDING_LEG"
            elif perp_f > _ZERO:
                c6_regime = "POSITIVE_FUNDING_SPOT_ONLY"
                c6_reason = "FUNDING_POSITIVE_KEEP_SPOT_REDEMPTION_ONLY"

        combined_net_bp = net_red_bp + c6_bonus_bp

    if solvency_rejects:
        action = "REJECT_INSOLVENT_OR_UNVERIFIED"
        approved_spot = _ZERO
    elif other_rejects:
        action = "SKIP"
        approved_spot = _ZERO
    else:
        action = "BUY_DEPEG_AND_REDEEM_WITH_CARRY" if c6_enabled else "BUY_DEPEG_AND_REDEEM"
        approved_spot = notional

    coupling6_payload: Dict[str, Any] = {
        "coupling": "COUPLING_6_DISTRESS_X_CARRY",
        "enabled": c6_enabled,
        "funding_leg_side": c6_side,
        "perp_funding_rate_hourly": None if perp_f is None else _dec_str(perp_f),
        "pair_notional_usd": _q(c6_pair_notional),
        "expected_funding_bonus_bp": _q(c6_bonus_bp),
        "combined_net_edge_bp": _q(combined_net_bp),
        "funding_regime": c6_regime,
        "reason": c6_reason,
    }

    payload: Dict[str, Any] = {
        "asset": sym,
        "asset_kind": kind,
        "now_ms": now,
        "market_price": _q(px, _Q6),
        "fair_redemption_value": _q(fair_val, _Q6),
        "price_to_redemption_ratio": _q(price_ratio, _Q6),
        "gross_discount_bp": _q(gross_disc_bp),
        "redemption_rail_verified": rail_ok,
        "redemption_contract_address": addr_clean,
        "redemption_paused": paused,
        "backing_ratio": _q(backing),
        "redemption_days": _q(red_days),
        "max_redemption_days": _q(max_days),
        "approved_spot_notional_usd": _q(approved_spot),
        "total_costs_bp": _q(total_costs_bp),
        "net_redemption_bp": _q(net_red_bp),
        "annualized_redemption_apr": _q(ann_apr),
        "coupling6_distress_carry": coupling6_payload,
        "action": action,
        "reject_reasons": tuple(all_rejects),
    }
    return DepegRedemptionDecision(**payload, snapshot_sha256=compute_snapshot_sha256(payload))


# --------------------------------------------------------------------------- strict causal prefix_sha256 proofs
def flow_calendar_prefix_sha256(
    *,
    decision_times_ms: Sequence[int],
    cutoff_ms: int,
    h9_events: Sequence[H9CalendarEvent] = (),
    twap_orders: Sequence[TwapOrder] = (),
    desired_notional_usd: Decimal = Decimal("5000"),
    visibility_delay_ms: int = TWAP_DEFAULT_VISIBILITY_DELAY_MS,
) -> str:
    """Compute canonical SHA-256 over all point-in-time H9 and TWAP decisions at ``t <= cutoff_ms``.

    Lookahead invariance guarantee: appending or mutating H9 announcements with
    ``announced_at_ms > cutoff_ms`` or TWAP declarations with
    ``recv_ms + visibility_delay_ms > cutoff_ms`` MUST leave the digest bit-for-bit identical.
    """
    cut = _timestamp_ms(cutoff_ms, "cutoff_ms")
    notional = _positive(desired_notional_usd, "desired_notional_usd")
    vis_delay = _integer(visibility_delay_ms, "visibility_delay_ms", minimum=0)

    times = sorted(_timestamp_ms(t, "decision_time_ms") for t in decision_times_ms if t <= cut)
    records: List[Dict[str, Any]] = []
    for t in times:
        h9_decs = scan_h9_calendar(h9_events, now_ms=t, desired_notional_usd=notional)
        vis_twaps = sorted(
            (tw for tw in twap_orders if t >= tw.recv_ms + vis_delay),
            key=lambda tw: (tw.recv_ms, tw.twap_id),
        )
        tw_decs = [
            evaluate_twap_follow(
                tw,
                now_ms=t,
                desired_notional_usd=notional,
                visibility_delay_ms=vis_delay,
            )
            for tw in vis_twaps
        ]
        records.append({
            "decision_ms": t,
            "h9": [asdict(d) for d in h9_decs],
            "twap": [asdict(d) for d in tw_decs],
        })
    return hashlib.sha256(canonical_json(records).encode("utf-8")).hexdigest()
