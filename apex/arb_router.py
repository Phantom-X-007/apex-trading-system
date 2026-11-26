"""Paper-only router from telemetry-spine snapshots to paired two-leg arb intents.

Input is one `apex.telemetry_spine.v1` snapshot (see `apex/telemetry_spine.py`)
and an explicit evaluation clock `now_ms`. Output is an `ArbPlan`: ranked,
sized, hash-stamped paired intents plus an explicit reason for everything the
router refused. Nothing here sends an order, opens a socket or reads a clock.

Math (all exact `Decimal`, basis points):

* Funding carry (`cross_venue_arb`). The spine publishes
  `spread_bp_h = (hl_rate_1h - cex_rate_1h) * 1e4`. A long pays a positive
  rate and a short receives it (GROUND_TRUTH section 1.1), so a positive spread
  means short the Hyperliquid perp and long the CEX perp; a negative spread is
  the mirror. `gross = |spread_bp_h| * hold_hours` and
  `net = gross - round_trip_fee_bp - slippage_bp - safety_buffer_bp`.
  CEX funding settles per interval; the hourly normalization is the spine's
  approximation and the safety buffer is there to absorb it. A Hyperliquid
  cap-pin (`|hl_rate_1h| >= 0.0045`) with no valid CEX leg is published as an
  advisory alert only (`executable_pair=False`, `requires_hedge_leg=True`).
* Neutralized basis (`cross_venue_arb`). `adjusted_bp = raw_bp - usdc_usdt_basis_bp`
  where `raw_bp = (binance_mark_usdt - hl_mark_usdc) / hl_mark_usdc * 1e4`.
  Without a finite basis and a USDCUSDT mid inside [0.90, 1.10] the whole
  family fails closed: a raw USDT-vs-USDC price gap is never traded.
  Positive adjusted basis means Binance is rich: short Binance, long HL.
  `net = |adjusted_bp| - round_trip_fee_bp - slippage_bp`.
* HIP-3 dislocation (`hip3_arb` or `prop_mm`). `dislocation_bp =
  (mark - oracle) / oracle * 1e4`; positive means short the builder mark and
  long the oracle-anchored hedge proxy. Dead DEXes and markets with
  `oi_usd < min_hip3_oi_usd` are excluded.
  `net = |dislocation_bp| - hip3_round_trip_fee_bp - hip3_slippage_bp`.

Every family accepts an opportunity only when `net > min_edge_bp`. Each leg is
sized `min(max_notional_per_opp_usd, oi_usd * max_oi_participation_pct)`
(the OI term only where OI is published), rounded down to cents, and the gross
notional of all legs in one plan never exceeds `max_cycle_notional_usd`.
Opportunities are ranked by net edge descending, then key ascending; a
lower-ranked opportunity that reuses a venue/symbol leg is refused.

Default costs come from GROUND_TRUTH section 1: HL perp taker 4.5 bp, CEX perp
taker <= 5.5 bp (two venues, open and close: 20 bp), 2 bp slippage per fill
on large coins (four fills: 8 bp); HIP-3 standard taker 9 bp on the builder
leg open+close plus the HL hedge leg (27 bp) and 8 bp builder plus 2 bp hedge
slippage per side (20 bp). They are research assumptions, not fills.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, fields
from decimal import ROUND_DOWN, Context, Decimal, InvalidOperation, localcontext

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.arb_router.v1"
SNAPSHOT_SCHEMA = "apex.telemetry_spine.v1"

BP = Decimal("10000")
HL_PIN_1H = Decimal("0.0045")
PEG_LOW = Decimal("0.90")
PEG_HIGH = Decimal("1.10")
MIN_ORDER_USD = Decimal("10")
CENT = Decimal("0.01")
CONSISTENCY_TOLERANCE = Decimal("1e-18")
CALCULATION_CONTEXT = Context(prec=40)
CEX_VENUES = ("binance", "bybit")
HIP3_SLEEVES = frozenset({"hip3_arb", "prop_mm"})
BASIS_FAIL_CLOSED = "missing_or_invalid_usdc_usdt_basis"
_HEX64 = re.compile(r"[0-9a-f]{64}")
_ZERO = Decimal(0)


class _Reject(Exception):
    """Internal fail-closed signal carrying a machine-readable reason."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _number(value, *, reason: str = "non_finite_or_malformed_number") -> Decimal:
    """Exact finite Decimal from str/int/Decimal; bools, floats and NaN/Inf fail closed."""
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise _Reject(reason)
    try:
        number = Decimal(value)
    except (InvalidOperation, ValueError) as exc:
        raise _Reject(reason) from exc
    if not number.is_finite():
        raise _Reject(reason)
    return number


def _positive(value) -> Decimal:
    number = _number(value)
    if number <= 0:
        raise _Reject("non_positive_price")
    return number


def _close(a: Decimal, b: Decimal) -> bool:
    return (a - b).copy_abs() <= CONSISTENCY_TOLERANCE


def _cents(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_DOWN) if value > 0 else _ZERO.quantize(CENT)


def _json_default(value):
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"cannot encode {type(value).__name__}")


def _canonical(value) -> str:
    return json.dumps(value, default=_json_default, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def snapshot_digest(snapshot: Mapping) -> str:
    """SHA-256 the spine way: compact sorted-key JSON of every field except the hash."""
    return _sha256(_canonical({key: value for key, value in snapshot.items() if key != "snapshot_sha256"}))


def stamp_snapshot(snapshot: Mapping) -> dict:
    """Return a copy carrying `snapshot_sha256` (fixture and replay helper)."""
    stamped = {key: value for key, value in snapshot.items() if key != "snapshot_sha256"}
    stamped["snapshot_sha256"] = snapshot_digest(stamped)
    return stamped


_DECIMAL_FIELDS = (
    "hold_hours", "round_trip_fee_bp", "slippage_bp", "safety_buffer_bp", "min_edge_bp",
    "hip3_round_trip_fee_bp", "hip3_slippage_bp", "min_hip3_oi_usd", "max_notional_per_opp_usd",
    "max_oi_participation_pct", "max_cycle_notional_usd", "min_notional_usd",
)


@dataclass(frozen=True)
class ArbRouterConfig:
    hold_hours: Decimal = Decimal("8")
    round_trip_fee_bp: Decimal = Decimal("20")
    slippage_bp: Decimal = Decimal("8")
    safety_buffer_bp: Decimal = Decimal("2")
    min_edge_bp: Decimal = Decimal("5")
    hip3_round_trip_fee_bp: Decimal = Decimal("27")
    hip3_slippage_bp: Decimal = Decimal("20")
    min_hip3_oi_usd: Decimal = Decimal("1000000")
    max_snapshot_age_ms: int = 60_000
    max_notional_per_opp_usd: Decimal = Decimal("1000")
    max_oi_participation_pct: Decimal = Decimal("0.001")
    max_cycle_notional_usd: Decimal = Decimal("5000")
    min_notional_usd: Decimal = MIN_ORDER_USD
    require_snapshot_hash: bool = False
    hip3_sleeve: str = "hip3_arb"

    def __post_init__(self):
        for name in _DECIMAL_FIELDS:
            try:
                value = _number(getattr(self, name))
            except _Reject as exc:
                raise ValueError(f"{name} must be a finite decimal (str, int or Decimal)") from exc
            if value < 0:
                raise ValueError(f"{name} must be non-negative")
            object.__setattr__(self, name, value)
        if self.hold_hours <= 0:
            raise ValueError("hold_hours must be positive")
        if self.max_oi_participation_pct > 1:
            raise ValueError("max_oi_participation_pct must be within [0, 1]")
        age = self.max_snapshot_age_ms
        if isinstance(age, bool) or not isinstance(age, int) or age < 0:
            raise ValueError("max_snapshot_age_ms must be a non-negative integer")
        if not isinstance(self.require_snapshot_hash, bool):
            raise ValueError("require_snapshot_hash must be a bool")
        if self.hip3_sleeve not in HIP3_SLEEVES:
            raise ValueError(f"hip3_sleeve must be one of {sorted(HIP3_SLEEVES)}")


@dataclass(frozen=True)
class ArbIntent:
    intent_id: str
    sleeve: str
    venue: str
    symbol: str
    side: str
    notional_usd: Decimal
    ref_px: Decimal | None
    pair_id: str
    expected_net_edge_bp: Decimal
    reason: str
    leg_index: int
    instrument: str
    quote_ccy: str
    reduce_only: bool = False

    def to_dict(self) -> dict:
        return {item.name: getattr(self, item.name) for item in fields(self)}


@dataclass(frozen=True)
class ArbPlan:
    schema: str
    now_ms: int | None
    snapshot_sha12: str | None
    opportunities: tuple
    intents: tuple
    rejections: tuple
    total_notional_usd: Decimal
    plan_sha256: str
    paper_shadow_only: bool = True
    live_order_capable: bool = False

    def to_dict(self) -> dict:
        """JSON-ready view; Decimals become exact strings."""
        return json.loads(_canonical(_plan_body(
            self.now_ms, self.snapshot_sha12, self.opportunities, self.intents,
            self.rejections, self.total_notional_usd,
        ) | {"plan_sha256": self.plan_sha256}))


def _plan_body(now_ms, sha12, opportunities, intents, rejections, total) -> dict:
    return {
        "schema": SCHEMA,
        "now_ms": now_ms,
        "snapshot_sha12": sha12,
        "opportunities": [dict(item) for item in opportunities],
        "intents": [intent.to_dict() for intent in intents],
        "rejections": [dict(item) for item in rejections],
        "total_notional_usd": total,
        "paper_shadow_only": True,
        "live_order_capable": False,
    }


def _make_plan(now_ms, sha12, opportunities=(), intents=(), rejections=(), total=None) -> ArbPlan:
    total = _ZERO.quantize(CENT) if total is None else total
    opportunities, intents, rejections = tuple(opportunities), tuple(intents), tuple(rejections)
    digest = _sha256(_canonical(_plan_body(now_ms, sha12, opportunities, intents, rejections, total)))
    return ArbPlan(SCHEMA, now_ms, sha12, opportunities, intents, rejections, total, digest)


@dataclass
class _Leg:
    venue: str
    symbol: str
    side: str
    instrument: str
    quote_ccy: str
    ref_px: Decimal | None


@dataclass
class _Candidate:
    key: str
    family: str
    sleeve: str
    coin: str
    gross_edge_bp: Decimal
    cost_bp: Decimal
    net_edge_bp: Decimal
    legs: list
    oi_usd: Decimal | None = None
    hl_cap_pin: bool = False
    reason: str = ""

    @property
    def executable(self) -> bool:
        return len(self.legs) == 2


def _validate(snapshot, now_ms: int, cfg: ArbRouterConfig) -> tuple[str, int]:
    """Return (sha256, generated_ms) or raise _Reject."""
    if not isinstance(snapshot, Mapping):
        raise _Reject("malformed_snapshot")
    if snapshot.get("schema") != SNAPSHOT_SCHEMA:
        raise _Reject("schema_mismatch")
    try:
        digest = snapshot_digest(snapshot)
    except (TypeError, ValueError) as exc:
        raise _Reject("unhashable_snapshot") from exc
    if "snapshot_sha256" in snapshot:
        claimed = snapshot["snapshot_sha256"]
        if not isinstance(claimed, str) or not _HEX64.fullmatch(claimed) or claimed != digest:
            raise _Reject("snapshot_hash_mismatch")
    elif cfg.require_snapshot_hash:
        raise _Reject("missing_snapshot_hash")
    generated = snapshot.get("generated_ms")
    if isinstance(generated, bool) or not isinstance(generated, int) or generated < 0:
        raise _Reject("malformed_generated_ms")
    age = now_ms - generated
    if age < 0:
        raise _Reject("future_dated_snapshot")
    if age > cfg.max_snapshot_age_ms:
        raise _Reject("stale_snapshot")
    hip3 = snapshot.get("hip3_dislocations")
    if not (
        isinstance(snapshot.get("funding_spreads"), list)
        and isinstance(snapshot.get("basis_adjusted_spreads"), list)
        and isinstance(snapshot.get("errors"), list)
        and isinstance(hip3, Mapping)
        and isinstance(hip3.get("markets"), list)
        and isinstance(hip3.get("dead_dexes"), list)
        and all(isinstance(dex, str) for dex in hip3["dead_dexes"])
        and all(isinstance(error, Mapping) for error in snapshot["errors"])
    ):
        raise _Reject("malformed_snapshot")
    return digest, generated


def _coin(row) -> str:
    coin = row.get("coin") if isinstance(row, Mapping) else None
    if not isinstance(coin, str) or not coin:
        raise _Reject("malformed_row")
    return coin


class _Book:
    """Collects candidates and rejections for one snapshot."""

    def __init__(self, error_coins: set):
        self.error_coins = error_coins
        self.candidates: list[_Candidate] = []
        self.rejections: list[dict] = []

    def reject(self, key: str, reason: str, net_edge_bp: Decimal | None = None):
        item = {"key": key, "reason": reason}
        if net_edge_bp is not None:
            item["expected_net_edge_bp"] = net_edge_bp
        self.rejections.append(item)

    def check_coin(self, coin: str):
        if coin in self.error_coins:
            raise _Reject("coin_has_feed_error")


def _cex_leg_spread(hl_rate: Decimal, leg) -> Decimal:
    if not isinstance(leg, Mapping):
        raise _Reject("malformed_row")
    rate = _number(leg.get("rate"))
    hours = _number(leg.get("interval_hours"))
    if hours <= 0:
        raise _Reject("non_positive_funding_interval")
    rate_1h = _number(leg.get("rate_1h"))
    spread = _number(leg.get("spread_bp_h"))
    if not (_close(rate_1h, rate / hours) and _close(spread, (hl_rate - rate_1h) * BP)):
        raise _Reject("funding_row_inconsistent")
    return spread


def _funding_family(snapshot, cfg: ArbRouterConfig, book: _Book, marks: dict):
    cost = cfg.round_trip_fee_bp + cfg.slippage_bp + cfg.safety_buffer_bp
    for row in snapshot["funding_spreads"]:
        try:
            coin = _coin(row)
        except _Reject as exc:
            book.reject("funding:?", exc.reason)
            continue
        key = f"funding:{coin}"
        try:
            book.check_coin(coin)
            hl_rate = _number(row.get("hl_rate_1h"))
            pinned = row.get("hl_cap_pin")
            if not isinstance(pinned, bool):
                raise _Reject("malformed_row")
            if pinned != (hl_rate.copy_abs() >= HL_PIN_1H):
                raise _Reject("cap_pin_flag_inconsistent")
        except _Reject as exc:
            book.reject(key, exc.reason)
            continue
        venues = []
        for venue in CEX_VENUES:
            if venue not in row:
                continue
            try:
                venues.append((venue, _cex_leg_spread(hl_rate, row[venue])))
            except _Reject as exc:
                book.reject(f"{key}:{venue}", exc.reason)
        if not venues:
            if pinned:
                gross = hl_rate.copy_abs() * BP * cfg.hold_hours
                book.candidates.append(_Candidate(
                    key=f"{key}:cap_pin", family="funding_cap_pin_alert", sleeve="cross_venue_arb",
                    coin=coin, gross_edge_bp=gross, cost_bp=cost, net_edge_bp=gross - cost,
                    legs=[_Leg("hyperliquid", coin, "sell" if hl_rate > 0 else "buy", "perp", "USDC",
                               marks.get(coin, {}).get("hyperliquid"))],
                    hl_cap_pin=True, reason="hl_cap_pin_without_valid_hedge_venue",
                ))
            else:
                book.reject(key, "no_paired_hedge_venue")
            continue
        scored = []
        for venue, spread in venues:
            gross = spread.copy_abs() * cfg.hold_hours
            scored.append((gross - cost, venue, spread, gross))
        scored.sort(key=lambda item: (-item[0], item[1]))
        net, venue, spread, gross = scored[0]
        for other in scored[1:]:
            book.reject(f"{key}:{other[1]}", "superseded_by_better_hedge_venue", other[0])
        hl_side, cex_side = ("sell", "buy") if spread > 0 else ("buy", "sell")
        book.candidates.append(_Candidate(
            key=f"{key}:{venue}", family="funding_carry", sleeve="cross_venue_arb", coin=coin,
            gross_edge_bp=gross, cost_bp=cost, net_edge_bp=net,
            legs=[
                _Leg("hyperliquid", coin, hl_side, "perp", "USDC", marks.get(coin, {}).get("hyperliquid")),
                _Leg(venue, f"{coin}USDT", cex_side, "perp", "USDT", marks.get(coin, {}).get(venue)),
            ],
            hl_cap_pin=pinned,
            reason=f"funding_carry hl_minus_{venue}_bp_h={spread} hold_h={cfg.hold_hours}",
        ))


def _peg(snapshot) -> Decimal:
    """Snapshot-level USDT-per-USDC basis in bp, or fail closed."""
    try:
        mid = _number(snapshot.get("usdc_usdt_mid"))
        basis = _number(snapshot.get("usdc_usdt_basis_bp"))
    except _Reject as exc:
        raise _Reject(BASIS_FAIL_CLOSED) from exc
    if not PEG_LOW <= mid <= PEG_HIGH or not _close(basis, (mid - 1) * BP):
        raise _Reject(BASIS_FAIL_CLOSED)
    return basis


def _basis_row(row, basis_bp: Decimal) -> tuple[str, Decimal, Decimal, Decimal]:
    coin = _coin(row)
    hl = _positive(row.get("hl_mark_usdc"))
    binance = _positive(row.get("binance_mark_usdt"))
    raw = (binance - hl) / hl * BP
    adjusted = raw - basis_bp
    if not (
        _close(_number(row.get("usdc_usdt_basis_bp")), basis_bp)
        and _close(_number(row.get("raw_bp")), raw)
        and _close(_number(row.get("adjusted_bp")), adjusted)
    ):
        raise _Reject("basis_row_inconsistent")
    return coin, hl, binance, adjusted


def _marks(snapshot) -> dict:
    """Reference marks for funding legs; marks never price a fill."""
    marks = {}
    for row in snapshot["basis_adjusted_spreads"]:
        try:
            coin = _coin(row)
            marks[coin] = {
                "hyperliquid": _positive(row.get("hl_mark_usdc")),
                "binance": _positive(row.get("binance_mark_usdt")),
            }
        except _Reject:
            continue
    return marks


def _basis_family(snapshot, cfg: ArbRouterConfig, book: _Book):
    try:
        basis_bp = _peg(snapshot)
    except _Reject as exc:
        book.reject("basis:*", exc.reason)
        return
    cost = cfg.round_trip_fee_bp + cfg.slippage_bp
    for row in snapshot["basis_adjusted_spreads"]:
        try:
            coin = _coin(row)
        except _Reject as exc:
            book.reject("basis:?", exc.reason)
            continue
        key = f"basis:{coin}:binance"
        try:
            book.check_coin(coin)
            coin, hl, binance, adjusted = _basis_row(row, basis_bp)
        except _Reject as exc:
            book.reject(key, exc.reason)
            continue
        gross = adjusted.copy_abs()
        hl_side, cex_side = ("buy", "sell") if adjusted > 0 else ("sell", "buy")
        book.candidates.append(_Candidate(
            key=key, family="basis_neutralized", sleeve="cross_venue_arb", coin=coin,
            gross_edge_bp=gross, cost_bp=cost, net_edge_bp=gross - cost,
            legs=[
                _Leg("hyperliquid", coin, hl_side, "perp", "USDC", hl),
                _Leg("binance", f"{coin}USDT", cex_side, "perp", "USDT", binance),
            ],
            reason=f"basis_neutralized adjusted_bp={adjusted} usdc_usdt_basis_bp={basis_bp}",
        ))


def _hip3_family(snapshot, cfg: ArbRouterConfig, book: _Book):
    hip3 = snapshot["hip3_dislocations"]
    dead = set(hip3["dead_dexes"])
    cost = cfg.hip3_round_trip_fee_bp + cfg.hip3_slippage_bp
    for row in hip3["markets"]:
        try:
            coin = _coin(row)
            dex = row.get("dex")
            if not isinstance(dex, str) or not dex:
                raise _Reject("malformed_row")
        except _Reject as exc:
            book.reject("hip3:?", exc.reason)
            continue
        symbol = coin if coin.startswith(f"{dex}:") else f"{dex}:{coin}"
        key = f"hip3:{symbol}"
        try:
            if dex in dead:
                raise _Reject("dead_dex")
            book.check_coin(coin)
            mark = _positive(row.get("mark_px"))
            oracle = _positive(row.get("oracle_px"))
            oi = _number(row.get("oi_usd"))
            if oi < 0:
                raise _Reject("negative_open_interest")
            dislocation = (mark - oracle) / oracle * BP
            if not _close(_number(row.get("dislocation_bp")), dislocation):
                raise _Reject("hip3_row_inconsistent")
            if oi < cfg.min_hip3_oi_usd:
                raise _Reject("low_open_interest")
        except _Reject as exc:
            book.reject(key, exc.reason)
            continue
        gross = dislocation.copy_abs()
        mark_side, hedge_side = ("sell", "buy") if dislocation > 0 else ("buy", "sell")
        book.candidates.append(_Candidate(
            key=key, family="hip3_dislocation", sleeve=cfg.hip3_sleeve, coin=symbol,
            gross_edge_bp=gross, cost_bp=cost, net_edge_bp=gross - cost,
            legs=[
                _Leg("hyperliquid_hip3", symbol, mark_side, "perp", "USDC", mark),
                _Leg("oracle_anchor", f"{symbol}:oracle", hedge_side, "oracle_proxy", "USDC", oracle),
            ],
            oi_usd=oi, reason=f"hip3_dislocation dislocation_bp={dislocation} oi_usd={oi}",
        ))


def _opportunity(candidate: _Candidate, notional: Decimal, pair_id: str | None, status: str) -> dict:
    return {
        "key": candidate.key,
        "family": candidate.family,
        "sleeve": candidate.sleeve,
        "coin": candidate.coin,
        "status": status,
        "gross_edge_bp": candidate.gross_edge_bp,
        "cost_bp": candidate.cost_bp,
        "expected_net_edge_bp": candidate.net_edge_bp,
        "executable_pair": candidate.executable,
        "requires_hedge_leg": not candidate.executable,
        "hl_cap_pin": candidate.hl_cap_pin,
        "oi_usd": candidate.oi_usd,
        "notional_usd": notional,
        "pair_id": pair_id,
        "legs": [
            {"venue": leg.venue, "symbol": leg.symbol, "side": leg.side, "instrument": leg.instrument}
            for leg in candidate.legs
        ],
        "reason": candidate.reason,
    }


def _plan_candidates(book: _Book, cfg: ArbRouterConfig, digest: str):
    counts: dict[str, int] = {}
    for candidate in book.candidates:
        counts[candidate.key] = counts.get(candidate.key, 0) + 1
    opportunities, intents = [], []
    used_legs: set = set()
    remaining = cfg.max_cycle_notional_usd
    total = _ZERO
    ranked = sorted(book.candidates, key=lambda item: (-item.net_edge_bp, item.key))
    for candidate in ranked:
        if counts[candidate.key] > 1:
            book.reject(candidate.key, "duplicate_row", candidate.net_edge_bp)
            continue
        if candidate.net_edge_bp <= cfg.min_edge_bp:
            book.reject(candidate.key, "below_cost_hurdle", candidate.net_edge_bp)
            continue
        if not candidate.executable:
            opportunities.append(_opportunity(candidate, _ZERO.quantize(CENT), None, "advisory"))
            continue
        legs = {(leg.venue, leg.symbol) for leg in candidate.legs}
        if legs & used_legs:
            book.reject(candidate.key, "leg_conflict", candidate.net_edge_bp)
            continue
        size = cfg.max_notional_per_opp_usd
        if candidate.oi_usd is not None:
            size = min(size, candidate.oi_usd * cfg.max_oi_participation_pct)
        uncapped = _cents(size)
        size = _cents(min(size, remaining / len(candidate.legs)))
        if size < cfg.min_notional_usd or size <= 0:
            capped = uncapped >= cfg.min_notional_usd and uncapped > 0
            book.reject(candidate.key, "cycle_notional_cap" if capped else "below_min_notional",
                        candidate.net_edge_bp)
            continue
        pair_id = _sha256(f"{SCHEMA}|{digest}|{candidate.key}")[:24]
        used_legs |= legs
        remaining -= size * len(candidate.legs)
        total += size * len(candidate.legs)
        opportunities.append(_opportunity(candidate, size, pair_id, "planned"))
        for index, leg in enumerate(candidate.legs):
            intents.append(ArbIntent(
                intent_id=f"arb-{pair_id}-{index}", sleeve=candidate.sleeve, venue=leg.venue,
                symbol=leg.symbol, side=leg.side, notional_usd=size, ref_px=leg.ref_px,
                pair_id=pair_id, expected_net_edge_bp=candidate.net_edge_bp, reason=candidate.reason,
                leg_index=index, instrument=leg.instrument, quote_ccy=leg.quote_ccy,
            ))
    opportunities.sort(key=lambda item: (-item["expected_net_edge_bp"], item["key"]))
    return opportunities, intents, _cents(total) if total > 0 else _ZERO.quantize(CENT)


def _route(snapshot, now_ms: int, cfg: ArbRouterConfig, after_generated_ms: int | None):
    try:
        digest, generated = _validate(snapshot, now_ms, cfg)
        if after_generated_ms is not None and generated <= after_generated_ms:
            raise _Reject("non_monotonic_snapshot")
    except _Reject as exc:
        sha12 = None
        if exc.reason not in {"malformed_snapshot", "schema_mismatch", "unhashable_snapshot"}:
            try:
                sha12 = snapshot_digest(snapshot)[:12]
            except (TypeError, ValueError):
                sha12 = None
        return _make_plan(now_ms, sha12, rejections=[{"key": "snapshot", "reason": exc.reason}]), None
    error_coins = {
        error["coin"] for error in snapshot["errors"] if isinstance(error.get("coin"), str)
    }
    book = _Book(error_coins)
    _funding_family(snapshot, cfg, book, _marks(snapshot))
    _basis_family(snapshot, cfg, book)
    _hip3_family(snapshot, cfg, book)
    opportunities, intents, total = _plan_candidates(book, cfg, digest)
    rejections = sorted(book.rejections, key=lambda item: (item["key"], item["reason"]))
    return _make_plan(now_ms, digest[:12], opportunities, intents, rejections, total), generated


def _check_now(now_ms) -> int:
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError("now_ms must be a non-negative integer (explicit clock, no wall-clock default)")
    return now_ms


def route_snapshot(snapshot, *, now_ms: int, cfg: ArbRouterConfig | None = None) -> ArbPlan:
    """Pure: convert one telemetry-spine snapshot into a paired-intent ArbPlan."""
    cfg = ArbRouterConfig() if cfg is None else cfg
    with localcontext(CALCULATION_CONTEXT):
        return _route(snapshot, _check_now(now_ms), cfg, None)[0]


def _series_row(row):
    """A row is {"now_ms": int, "snapshot": {...}} or a bare snapshot read at its generated_ms."""
    if isinstance(row, Mapping) and set(row) == {"now_ms", "snapshot"}:
        now_ms, snapshot = row["now_ms"], row["snapshot"]
    elif isinstance(row, Mapping):
        now_ms, snapshot = row.get("generated_ms"), row
    else:
        return None, None
    try:
        return _check_now(now_ms), snapshot
    except ValueError:
        return None, None


def evaluate_snapshot_series(snapshots: Iterable, cfg: ArbRouterConfig | None = None) -> list[ArbPlan]:
    """Causal replay: plan i depends only on rows [0, i].

    State carried forward is the last accepted `generated_ms`; a snapshot that
    does not strictly advance it (a replay or reordering) is refused.
    """
    cfg = ArbRouterConfig() if cfg is None else cfg
    plans, last_generated = [], None
    with localcontext(CALCULATION_CONTEXT):
        for row in snapshots:
            now_ms, snapshot = _series_row(row)
            if now_ms is None:
                plans.append(_make_plan(None, None, rejections=[{"key": "snapshot", "reason": "malformed_series_row"}]))
                continue
            plan, generated = _route(snapshot, now_ms, cfg, last_generated)
            if generated is not None:
                last_generated = generated
            plans.append(plan)
    return plans


def plan_digest_series(snapshots: Sequence, cfg: ArbRouterConfig | None = None) -> list[int]:
    """One integer per row (the plan hash) for `apex.replay_harness.prove_causality`."""
    return [int(plan.plan_sha256, 16) for plan in evaluate_snapshot_series(snapshots, cfg)]
