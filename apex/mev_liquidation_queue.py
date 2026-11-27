"""Offline liquidation trigger-price queue for HyperEVM lending markets.

Paper/shadow research only. Nothing here signs, sends, or sizes a live order;
every planned action is a dry run that needs explicit owner approval. Inputs are
opaque public on-chain position records (never customer data); every 0x address
in an output is masked to 0x1234...abcd (with a unicode ellipsis).

Health and trigger price. For a position with primary collateral quantity q at
price P, liquidation threshold LT (Morpho: LLTV), LT-weighted other collateral W
and total debt D (primary debt qty * price plus other debt), the health factor is
HF = (q * P * LT + W) / D. Liquidation requires HF < 1 on Aave-style markets and
on Morpho Blue, so HF == 1 is healthy. The classification compares
q * P * LT + W < D by cross-multiplication, which is exact for the input ranges
below, so no division rounding can flip it. The trigger price solves HF == 1:
P_liq = (D - W) / (q * LT). If D <= W no collateral drop can liquidate the
position and P_liq is reported as 0 with trigger_unreachable. Distance to
liquidation is (P - P_liq) / P * 10,000 bps: negative means liquidatable now,
0 <= d < 100 is IMMINENT_UNDER_100BP, 100 <= d <= 500 is WATCH_100_500BP, and
anything farther is SAFE. A debt-asset price move changes D, so an oracle update
recomputes every position instead of comparing against a stale P_liq; with only
the collateral asset moving this is identical to P_liq > new_price.

Protocol mechanics (scenario policy, not read from chain):
  HYPERLEND_AAVE_V3 / HYPURRFI_LENDING: Aave v3 style. Close factor 50%, and
    100% when HF < 0.95 (at exactly 0.95 this model stays at 50%, the conservative
    side). Bonus is liquidation_bonus_bps on repaid debt, and
    LT * (1 + bonus) <= 1 is required. Flash-loan fee: 4 bps HyperLend (task
    specification); HypurrFi uses the Aave v3 default of 5 bps (assumption).
  FELIX_MORPHO_BLUE: LLTV is liquidation_threshold; no close factor (up to the
    full debt, limited by collateral); LIF = min(1.15, 1 / (1 - 0.3 * (1 - LLTV)))
    and the bonus is LIF - 1, so liquidation_bonus_bps must be omitted. The native
    flash loan costs 0 bps. Other legs are not modelled (isolated market).

Economics. repay = min(close_factor * primary_debt, collateral / (1 + bonus));
seized = repay * (1 + bonus); gross bonus = repay * bonus. Costs are the
flash-loan fee, a linear DEX swap-back impact (swap_fee_bps plus 100 bps per
swap_depth_usd of seized collateral) and gas (units * gwei * native price).
A priority bid takes priority_bid_pct of a positive pre-bid profit. For positions
that are not yet liquidatable the economics are evaluated at the trigger price
(economics_basis AT_TRIGGER, HF = 1), otherwise at current prices. The block
gas limit (3,000,000, from the task specification) is not independently verified
and gas units per protocol are assumptions. None of these are calibrated.

Queue order is (liquidatable now first, distance ascending, net profit
descending, position_ref). Dust (net profit <= min_profit_usd) is rejected from
the block plan. Timestamps are UTC availability times; future-dated or stale
positions and oracle ticks are rejected, never repaired.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, fields
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from pathlib import Path
from tempfile import NamedTemporaryFile

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.mev_liq_queue.v1"
THREE_PLANE_ISOLATED = True

HYPERLEND_AAVE_V3 = "HYPERLEND_AAVE_V3"
FELIX_MORPHO_BLUE = "FELIX_MORPHO_BLUE"
HYPURRFI_LENDING = "HYPURRFI_LENDING"
PROTOCOLS = (HYPERLEND_AAVE_V3, FELIX_MORPHO_BLUE, HYPURRFI_LENDING)

TIER_LIQUIDATABLE_NOW = "LIQUIDATABLE_NOW"
TIER_IMMINENT = "IMMINENT_UNDER_100BP"
TIER_WATCH = "WATCH_100_500BP"
TIER_SAFE = "SAFE"

DEFAULT_MAX_AGE_MS = 60_000
DEFAULT_ORACLE_MAX_AGE_MS = 15_000
SMALL_BLOCK_GAS_LIMIT = 3_000_000

D = Decimal
Numeric = Decimal | int | str | float
_CTX = Context(prec=60, rounding=ROUND_HALF_EVEN)
_ZERO = D(0)
_ONE = D(1)
_BPS = D(10_000)
_HALF = D("0.5")
_FULL_CLOSE_HF = D("0.95")
_MORPHO_BETA = D("0.3")
_MORPHO_MAX_LIF = D("1.15")
_IMMINENT_BPS = D(100)
_WATCH_BPS = D(500)
_MAX_TIMESTAMP_MS = 2**63 - 1
_ADDRESS = re.compile(r"0x[0-9a-f]{40}", re.IGNORECASE)
_SHA256 = re.compile(r"[0-9a-f]{64}")
_REF = re.compile(r"[0-9a-f]{16}")
_ASSET = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,31}")
_PRIVATE_KEYS = {
    "seed", "nsec", "wif", "ssn", "email", "phone", "name", "address", "dob",
    "ipaddress", "orders", "raworders", "auth", "token", "cookie", "authorization",
}
_PRIVATE_KEY_PARTS = (
    "privatekey", "privkey", "signingkey", "secret", "apikey", "mnemonic", "passphrase",
    "password", "recoveryphrase", "keystore", "walletseed", "seedphrase", "accesstoken",
    "refreshtoken", "xprv", "credential", "customer", "individualorder", "clientorder",
    "personallyidentifiable", "pii", "fullname", "firstname", "lastname", "phonenumber",
    "emailaddress", "dateofbirth", "passport", "socialsecurity", "accountid", "userid",
)

# Input grids chosen so every product used in the exact classification fits in
# 60 digits: qty (1e9, 18 dp) * price (1e9, 12 dp) * ratio (6 dp) < 58 digits.
_QTY = (D("1e9"), D("1e-18"))
_PRICE = (D("1e9"), D("1e-12"))
_RATIO = (D(1), D("1e-6"))
_BONUS_BPS = (D(5000), D("1e-4"))
_USD = (D("1e12"), D("1e-8"))

_POLICY = {
    HYPERLEND_AAVE_V3: {"kind": "AAVE", "flash_fee_bps": D(4), "gas_units": 650_000},
    FELIX_MORPHO_BLUE: {"kind": "MORPHO", "flash_fee_bps": D(0), "gas_units": 450_000},
    HYPURRFI_LENDING: {"kind": "AAVE", "flash_fee_bps": D(5), "gas_units": 650_000},
}
_SNAPSHOT_FIELDS = {
    "schema", "paper_shadow_only", "live_order_capable", "three_plane_isolated", "summary",
    "queue", "trigger_plan", "alerts", "content_sha256",
}


@dataclass(frozen=True, slots=True)
class BorrowerPosition:
    """One opaque public borrow position: primary collateral/debt pair plus fixed legs."""

    position_id: str
    protocol: str
    collateral_asset: str
    collateral_qty: Numeric
    collateral_price: Numeric
    debt_asset: str
    debt_qty: Numeric
    debt_price: Numeric
    liquidation_threshold: Numeric
    timestamp_ms: int
    liquidation_bonus_bps: Numeric | None = None
    other_weighted_collateral_usd: Numeric = 0
    other_debt_usd: Numeric = 0


@dataclass(frozen=True, slots=True)
class OraclePrice:
    asset: str
    price: Numeric
    timestamp_ms: int


@dataclass(frozen=True, slots=True)
class QueueConfig:
    min_profit_usd: Numeric = 1
    priority_bid_pct: Numeric = 30
    swap_fee_bps: Numeric = 5
    swap_depth_usd: Numeric = 5_000_000
    gas_price_gwei: Numeric = 1
    native_price_usd: Numeric = 40
    block_gas_limit: int = SMALL_BLOCK_GAS_LIMIT
    max_age_ms: int = DEFAULT_MAX_AGE_MS
    oracle_max_age_ms: int = DEFAULT_ORACLE_MAX_AGE_MS


_POSITION_FIELDS = {field.name for field in fields(BorrowerPosition)}
_POSITION_OPTIONAL = frozenset(
    {"liquidation_bonus_bps", "other_weighted_collateral_usd", "other_debt_usd", "position_ref"}
)
_CONFIG_FIELDS = {field.name for field in fields(QueueConfig)}
PositionInput = BorrowerPosition | Mapping


def _number(value: object, field: str, *, bound: tuple[Decimal, Decimal], positive: bool = False) -> D:
    maximum, step = bound
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, str, float)):
        raise ValueError(f"{field} must be a finite decimal")
    try:
        number = value if isinstance(value, Decimal) else D(str(value))
        if not number.is_finite() or not (0 < number if positive else 0 <= number) or number > maximum:
            raise ValueError(f"{field} is outside its finite {'positive' if positive else 'nonnegative'} range")
        exact = number.quantize(step, context=_CTX)
    except InvalidOperation:
        raise ValueError(f"{field} must be a finite decimal") from None
    if exact != number:
        raise ValueError(f"{field} has more precision than its input grid")
    return exact if exact else _ZERO


def _clock(value: object, field: str, *, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= _MAX_TIMESTAMP_MS:
        raise ValueError(f"{field} must be an integer in its valid millisecond range")
    return value


def _check_key(key: object) -> None:
    if not isinstance(key, str) or _ADDRESS.search(key):
        raise ValueError("invalid field name")
    compact = re.sub(r"[^a-z0-9]", "", key.lower())
    if compact in _PRIVATE_KEYS or any(part in compact for part in _PRIVATE_KEY_PARTS):
        raise ValueError("forbidden private, secret, or customer field")


def _record(value: object, required: set[str], optional: frozenset[str] = frozenset()) -> dict:
    if not isinstance(value, Mapping):
        raise ValueError("expected a field mapping")
    for key in value:
        _check_key(key)
    keys = set(value)
    if required - keys or keys - required - optional:
        raise ValueError("missing or unexpected fields")
    return dict(value)


def mask_address(text: str) -> str:
    """Mask every 0x + 40 hex address in text to 0x1234…abcd."""
    return _ADDRESS.sub(lambda match: match[0][:6].lower() + "…" + match[0][-4:].lower(), text)


def _asset(value: object, field: str) -> str:
    if not isinstance(value, str) or not _ASSET.fullmatch(value):
        raise ValueError(f"{field} must be an asset symbol of at most 32 safe characters")
    return value.upper()


def _config(value: object) -> dict:
    if value is None:
        value = QueueConfig()
    if type(value) is QueueConfig:
        raw = {name: getattr(value, name) for name in _CONFIG_FIELDS}
    else:
        raw = _record(value, set(), frozenset(_CONFIG_FIELDS))
        raw = {field.name: field.default for field in fields(QueueConfig)} | raw
    return {
        "min_profit_usd": _number(raw["min_profit_usd"], "min_profit_usd", bound=_USD),
        "priority_bid_pct": _number(raw["priority_bid_pct"], "priority_bid_pct", bound=(D(100), D("1e-4"))),
        "swap_fee_bps": _number(raw["swap_fee_bps"], "swap_fee_bps", bound=(_BPS, D("1e-4"))),
        "swap_depth_usd": _number(raw["swap_depth_usd"], "swap_depth_usd", bound=_USD, positive=True),
        "gas_price_gwei": _number(raw["gas_price_gwei"], "gas_price_gwei", bound=(D("1e6"), D("1e-9"))),
        "native_price_usd": _number(raw["native_price_usd"], "native_price_usd", bound=(D("1e9"), D("1e-8"))),
        "block_gas_limit": _clock(raw["block_gas_limit"], "block_gas_limit", minimum=1),
        "max_age_ms": _clock(raw["max_age_ms"], "max_age_ms", minimum=1),
        "oracle_max_age_ms": _clock(raw["oracle_max_age_ms"], "oracle_max_age_ms", minimum=1),
    }


def _position(value: PositionInput, now_ms: int, cfg: dict) -> dict:
    if type(value) is BorrowerPosition:
        raw = {name: getattr(value, name) for name in _POSITION_FIELDS}
    else:
        raw = _record(value, _POSITION_FIELDS - _POSITION_OPTIONAL, _POSITION_OPTIONAL)
    identifier = raw["position_id"]
    if (not isinstance(identifier, str) or not identifier.strip() or not identifier.isprintable()
            or len(identifier) > 128):
        raise ValueError("position_id must be a nonempty printable identifier of at most 128 characters")
    ref = raw.get("position_ref")
    if ref is None:
        ref = hashlib.sha256(identifier.strip().lower().encode("utf-8")).hexdigest()[:16]
    elif not isinstance(ref, str) or not _REF.fullmatch(ref):
        raise ValueError("position_ref must be 16 lowercase hex characters")
    protocol = raw["protocol"]
    if not isinstance(protocol, str) or protocol not in _POLICY:
        raise ValueError("unsupported protocol")
    timestamp = _clock(raw["timestamp_ms"], "timestamp_ms")
    if timestamp > now_ms:
        raise ValueError("position timestamp is after now_ms (lookahead)")
    if now_ms - timestamp > cfg["max_age_ms"]:
        raise ValueError("position data is stale")
    bonus = raw.get("liquidation_bonus_bps")
    if _POLICY[protocol]["kind"] == "MORPHO":
        if bonus is not None:
            raise ValueError("Morpho Blue derives its bonus from LLTV; omit liquidation_bonus_bps")
        other_weighted = _number(raw.get("other_weighted_collateral_usd", 0), "other_weighted_collateral_usd", bound=_USD)
        other_debt = _number(raw.get("other_debt_usd", 0), "other_debt_usd", bound=_USD)
        if other_weighted or other_debt:
            raise ValueError("Morpho Blue markets are isolated; other legs are not allowed")
    else:
        if bonus is None:
            raise ValueError("liquidation_bonus_bps is required for Aave-style markets")
        bonus = _number(bonus, "liquidation_bonus_bps", bound=_BONUS_BPS, positive=True)
        other_weighted = _number(raw.get("other_weighted_collateral_usd", 0), "other_weighted_collateral_usd", bound=_USD)
        other_debt = _number(raw.get("other_debt_usd", 0), "other_debt_usd", bound=_USD)
    threshold = _number(raw["liquidation_threshold"], "liquidation_threshold", bound=_RATIO, positive=True)
    if threshold >= _ONE:
        raise ValueError("liquidation_threshold must be below 1")
    if bonus is not None and threshold * (_ONE + bonus / _BPS) > _ONE:
        raise ValueError("liquidation_threshold * (1 + bonus) must not exceed 1")
    return {
        "position_id": mask_address(identifier.strip()), "position_ref": ref, "protocol": protocol,
        "collateral_asset": _asset(raw["collateral_asset"], "collateral_asset"),
        "collateral_qty": _number(raw["collateral_qty"], "collateral_qty", bound=_QTY, positive=True),
        "collateral_price": _number(raw["collateral_price"], "collateral_price", bound=_PRICE, positive=True),
        "debt_asset": _asset(raw["debt_asset"], "debt_asset"),
        "debt_qty": _number(raw["debt_qty"], "debt_qty", bound=_QTY, positive=True),
        "debt_price": _number(raw["debt_price"], "debt_price", bound=_PRICE, positive=True),
        "liquidation_threshold": threshold, "liquidation_bonus_bps": bonus,
        "other_weighted_collateral_usd": other_weighted, "other_debt_usd": other_debt,
        "timestamp_ms": timestamp,
    }


def _bonus_fraction(pos: dict) -> D:
    if _POLICY[pos["protocol"]]["kind"] == "MORPHO":
        lif = min(_MORPHO_MAX_LIF, _ONE / (_ONE - _MORPHO_BETA * (_ONE - pos["liquidation_threshold"])))
        return lif - _ONE
    return pos["liquidation_bonus_bps"] / _BPS


def _solve(pos: dict, cfg: dict) -> dict:
    """Exact health, trigger price, distance, and economics. Caller holds _CTX."""
    policy = _POLICY[pos["protocol"]]
    lt, qty, price = pos["liquidation_threshold"], pos["collateral_qty"], pos["collateral_price"]
    other_weighted = pos["other_weighted_collateral_usd"]
    collateral_usd = qty * price
    primary_debt = pos["debt_qty"] * pos["debt_price"]
    total_debt = primary_debt + pos["other_debt_usd"]
    borrowing_power = collateral_usd * lt + other_weighted
    health = borrowing_power / total_debt
    liquidatable = borrowing_power < total_debt
    raw_trigger = (total_debt - other_weighted) / (qty * lt)
    unreachable = raw_trigger <= 0
    trigger = _ZERO if unreachable else raw_trigger
    distance = (price - trigger) / price * _BPS
    if liquidatable:
        tier = TIER_LIQUIDATABLE_NOW
    elif distance < _IMMINENT_BPS:
        tier = TIER_IMMINENT
    elif distance <= _WATCH_BPS:
        tier = TIER_WATCH
    else:
        tier = TIER_SAFE

    basis_price, basis_health = (price, health) if liquidatable else (trigger, _ONE)
    bonus = _bonus_fraction(pos)
    close_factor = _ONE if policy["kind"] == "MORPHO" or basis_health < _FULL_CLOSE_HF else _HALF
    basis_collateral = qty * basis_price
    coverable = basis_collateral / (_ONE + bonus)
    repay = min(primary_debt * close_factor, coverable)
    seized = repay * (_ONE + bonus)
    gross_bonus = repay * bonus
    uncovered = max(_ZERO, primary_debt - coverable)
    flash_bps = policy["flash_fee_bps"]
    if repay > 0:
        flash_fee = repay * flash_bps / _BPS
        swap_bps = cfg["swap_fee_bps"] + D(100) * seized / cfg["swap_depth_usd"]
        swap_cost = seized * swap_bps / _BPS
        gas_units = policy["gas_units"]
        gas_cost = D(gas_units) * cfg["gas_price_gwei"] * D("1e-9") * cfg["native_price_usd"]
        pre_bid = gross_bonus - flash_fee - swap_cost - gas_cost
        bid = max(_ZERO, pre_bid) * cfg["priority_bid_pct"] / D(100)
    else:
        flash_fee = swap_bps = swap_cost = gas_cost = pre_bid = bid = _ZERO
        gas_units = 0
    return {
        "position_id": pos["position_id"], "position_ref": pos["position_ref"],
        "protocol": pos["protocol"], "collateral_asset": pos["collateral_asset"],
        "debt_asset": pos["debt_asset"], "health_factor": health, "is_liquidatable_now": liquidatable,
        "collateral_usd": collateral_usd, "total_debt_usd": total_debt, "p_liq_collateral": trigger,
        "trigger_unreachable": unreachable, "distance_to_liq_bps": distance, "tier": tier,
        "economics_basis": "CURRENT" if liquidatable else "AT_TRIGGER",
        "close_factor": close_factor, "full_close_factor": close_factor == _ONE,
        "effective_bonus_bps": bonus * _BPS, "max_repay_usd": repay, "seized_collateral_usd": seized,
        "gross_bonus_usd": gross_bonus, "flash_fee_bps": flash_bps, "flash_fee_usd": flash_fee,
        "swap_impact_bps": swap_bps, "swap_cost_usd": swap_cost, "gas_units": gas_units,
        "gas_cost_usd": gas_cost, "priority_bid_usd": bid, "net_profit_usd": pre_bid - bid,
        "uncovered_debt_usd": uncovered, "bad_debt": uncovered > 0,
    }


def _sort_key(row: dict) -> tuple:
    return (not row["is_liquidatable_now"], row["distance_to_liq_bps"], -row["net_profit_usd"],
            row["position_ref"])


def compute_borrower_trigger(position: PositionInput, *, now_ms: int, config: object = None) -> dict:
    """Exact health factor, trigger price, distance, and economics for one position."""
    with localcontext(_CTX):
        cfg = _config(config)
        return _solve(_position(position, _clock(now_ms, "now_ms"), cfg), cfg)


def health_factor_at_price(position: PositionInput, collateral_price: Numeric, *, now_ms: int,
                           config: object = None) -> D:
    """Health factor with the collateral price replaced by any positive finite value."""
    with localcontext(_CTX):
        cfg = _config(config)
        pos = _position(position, _clock(now_ms, "now_ms"), cfg)
        if isinstance(collateral_price, bool) or not isinstance(collateral_price, (Decimal, int, str, float)):
            raise ValueError("collateral_price must be a finite positive decimal")
        try:
            price = collateral_price if isinstance(collateral_price, Decimal) else D(str(collateral_price))
        except InvalidOperation:
            raise ValueError("collateral_price must be a finite positive decimal") from None
        if not price.is_finite() or price <= 0:
            raise ValueError("collateral_price must be a finite positive decimal")
        debt = pos["debt_qty"] * pos["debt_price"] + pos["other_debt_usd"]
        return (pos["collateral_qty"] * price * pos["liquidation_threshold"]
                + pos["other_weighted_collateral_usd"]) / debt


def _entries(positions: Sequence[dict], cfg: dict) -> list[dict]:
    seen = set()
    entries = []
    for pos in positions:
        if pos["position_ref"] in seen:
            raise ValueError("duplicate position")
        seen.add(pos["position_ref"])
        entries.append({"position": pos, "trigger": _solve(pos, cfg)})
    entries.sort(key=lambda entry: _sort_key(entry["trigger"]))
    return entries


def _queue_dict(now_ms: int, cfg: dict, positions: Sequence[dict]) -> dict:
    return {"schema": SCHEMA, "now_ms": now_ms, "config": cfg, "entries": _entries(positions, cfg)}


def _position_list(positions: object) -> list:
    if isinstance(positions, (str, bytes, Mapping)) or not isinstance(positions, Iterable):
        raise ValueError("positions must be an iterable of position records")
    return list(positions)


def build_liquidation_queue(positions: Iterable[PositionInput], *, now_ms: int, config: object = None) -> dict:
    """Pre-compute every position's trigger and return the deterministic priority queue."""
    with localcontext(_CTX):
        cfg = _config(config)
        now = _clock(now_ms, "now_ms")
        return _queue_dict(now, cfg, [_position(item, now, cfg) for item in _position_list(positions)])


def _oracle(prices: object, now_ms: int, cfg: dict) -> dict[str, D]:
    if isinstance(prices, Mapping):
        items = []
        for asset, tick in prices.items():
            if type(tick) is OraclePrice:
                item = {"asset": asset, "price": tick.price, "timestamp_ms": tick.timestamp_ms}
                if _asset(tick.asset, "asset") != _asset(asset, "asset"):
                    raise ValueError("oracle asset does not match its key")
            else:
                item = _record(tick, {"price", "timestamp_ms"}) | {"asset": asset}
            items.append(item)
    elif isinstance(prices, Iterable) and not isinstance(prices, (str, bytes)):
        items = [
            {"asset": tick.asset, "price": tick.price, "timestamp_ms": tick.timestamp_ms}
            if type(tick) is OraclePrice else _record(tick, {"asset", "price", "timestamp_ms"})
            for tick in prices
        ]
    else:
        raise ValueError("oracle_prices must be a mapping or an iterable of ticks")
    if not items:
        raise ValueError("oracle_prices must contain at least one price")
    result: dict[str, tuple[D, int]] = {}
    for item in items:
        asset = _asset(item["asset"], "asset")
        if asset in result:
            raise ValueError("duplicate oracle asset")
        stamp = _clock(item["timestamp_ms"], "oracle timestamp_ms")
        if stamp > now_ms:
            raise ValueError("oracle timestamp is after now_ms (lookahead)")
        if now_ms - stamp > cfg["oracle_max_age_ms"]:
            raise ValueError("oracle price is stale")
        result[asset] = (_number(item["price"], "oracle price", bound=_PRICE, positive=True), stamp)
    return result


def _queue_positions(queue: object, now_ms: int) -> tuple[dict, list[dict]]:
    payload = _record(queue, {"schema", "now_ms", "config", "entries"})
    if payload["schema"] != SCHEMA:
        raise ValueError("queue schema mismatch")
    if _clock(payload["now_ms"], "queue now_ms") > now_ms:
        raise ValueError("oracle update predates the queue (lookahead)")
    cfg = _config(payload["config"])
    entries = payload["entries"]
    if not isinstance(entries, (list, tuple)):
        raise ValueError("queue entries must be a list")
    positions = [_position(_record(entry, {"position"}, frozenset({"trigger"}))["position"], now_ms, cfg)
                 for entry in entries]
    return cfg, positions


def _plan_item(sequence: int, row: dict) -> dict:
    return {
        "sequence": sequence, "position_id": row["position_id"], "position_ref": row["position_ref"],
        "protocol": row["protocol"], "collateral_asset": row["collateral_asset"],
        "debt_asset": row["debt_asset"], "repay_usd": row["max_repay_usd"],
        "flash_fee_bps": row["flash_fee_bps"], "gas_units": row["gas_units"],
        "net_profit_usd": row["net_profit_usd"], "dry_run_only": True, "requires_owner_approval": True,
    }


def trigger_on_oracle_update(queue: Mapping, oracle_prices: object, now_ms: int) -> dict:
    """Apply an oracle tick to a queue and return the exact block-execution plan.

    Every position is revalued with the new collateral and debt prices, so a debt
    price move is handled as exactly as a collateral move. Liquidatable positions
    below the dust floor are rejected; the rest are ordered by queue priority and
    packed first-fit into the block gas limit. The result also carries the updated
    queue so ticks can be chained.
    """
    with localcontext(_CTX):
        now = _clock(now_ms, "now_ms")
        cfg, positions = _queue_positions(queue, now)
        ticks = _oracle(oracle_prices, now, cfg)
        shocked, rows = [], []
        for pos in positions:
            prior = _solve(pos, cfg)
            moved = pos | {
                "collateral_price": ticks.get(pos["collateral_asset"], (pos["collateral_price"], 0))[0],
                "debt_price": ticks.get(pos["debt_asset"], (pos["debt_price"], 0))[0],
            }
            shocked.append(moved)
            row = _solve(moved, cfg)
            rows.append(row | {"newly_liquidatable": row["is_liquidatable_now"] and not prior["is_liquidatable_now"]})
        updated = _queue_dict(now, cfg, shocked)
        triggered = sorted((row for row in rows if row["is_liquidatable_now"]), key=_sort_key)
        dust = [row for row in triggered if row["net_profit_usd"] <= cfg["min_profit_usd"]]
        profitable = [row for row in triggered if row["net_profit_usd"] > cfg["min_profit_usd"]]
        included, deferred, gas_used = [], [], 0
        for row in profitable:
            if row["gas_units"] > cfg["block_gas_limit"]:
                deferred.append(_plan_item(len(deferred), row) | {"reason": "EXCEEDS_BLOCK_GAS"})
            elif gas_used + row["gas_units"] <= cfg["block_gas_limit"]:
                included.append(_plan_item(len(included), row))
                gas_used += row["gas_units"]
            else:
                deferred.append(_plan_item(len(deferred), row) | {"reason": "BLOCK_GAS_FULL"})
        return {
            "schema": SCHEMA, "now_ms": now,
            "oracle": [{"asset": asset, "price": tick[0], "timestamp_ms": tick[1]}
                       for asset, tick in sorted(ticks.items())],
            "summary": {
                "position_count": len(rows), "triggered_count": len(triggered),
                "newly_liquidatable_count": sum(row["newly_liquidatable"] for row in rows),
                "full_close_factor_count": sum(row["full_close_factor"] for row in triggered),
                "dust_rejected_count": len(dust), "included_count": len(included),
                "deferred_count": len(deferred),
            },
            "triggered": triggered,
            "block_plan": {
                "block_gas_limit": cfg["block_gas_limit"], "gas_used": gas_used,
                "expected_net_profit_usd": sum((item["net_profit_usd"] for item in included), _ZERO),
                "included": included, "deferred": deferred,
                "dry_run_only": True, "requires_owner_approval": True,
            },
            "rejected_dust": dust, "queue": updated,
        }


def _step(key: str) -> D:
    if key.endswith("_bps") or key in {"close_factor", "liquidation_threshold"}:
        return D("1e-6")
    if key in {"health_factor", "p_liq_collateral", "collateral_price", "debt_price", "price"}:
        return D("1e-12")
    if key.endswith("_qty"):
        return D("1e-18")
    if key.endswith("_gwei"):
        return D("1e-9")
    return D("1e-8")


def _present(value: object, key: str = "") -> object:
    if isinstance(value, Decimal):
        return value.quantize(_step(key), context=_CTX) if value.is_finite() else value
    if isinstance(value, dict):
        return {name: _present(item, name) for name, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_present(item, key) for item in value]
    return value


def _json_decimal(value: object) -> str:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise TypeError("expected a finite Decimal")
    if not value:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _canonical_json(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False,
                      default=_json_decimal).encode("ascii")


def build_liq_queue_snapshot(
    positions: Iterable[PositionInput], *, now_ms: int, oracle_prices: object = None, config: object = None,
) -> dict:
    """Build a JSON-ready snapshot. Decimal amounts are canonical decimal strings."""
    with localcontext(_CTX):
        cfg = _config(config)
        now = _clock(now_ms, "now_ms")
        queue = _queue_dict(now, cfg, [_position(item, now, cfg) for item in _position_list(positions)])
        plan = None
        if oracle_prices is not None:
            result = trigger_on_oracle_update(queue, oracle_prices, now)
            queue = result.pop("queue")
            plan = result
        rows = [entry["trigger"] for entry in queue["entries"]]
        alerts = [{"position_ref": row["position_ref"], "code": "LIQUIDATABLE_NOW"}
                  for row in rows if row["is_liquidatable_now"]]
        alerts += [{"position_ref": row["position_ref"], "code": "BAD_DEBT_RISK"} for row in rows if row["bad_debt"]]
        tiers = {tier: sum(row["tier"] == tier for row in rows)
                 for tier in (TIER_LIQUIDATABLE_NOW, TIER_IMMINENT, TIER_WATCH, TIER_SAFE)}
        payload = _present({
            "schema": SCHEMA, "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE, "three_plane_isolated": THREE_PLANE_ISOLATED,
            "summary": {
                "now_ms": now, "position_count": len(rows), "tier_counts": tiers,
                "liquidatable_net_profit_usd": sum(
                    (row["net_profit_usd"] for row in rows if row["is_liquidatable_now"]), _ZERO),
            },
            "queue": {"config": cfg, "entries": queue["entries"]},
            "trigger_plan": plan, "alerts": alerts,
        })
        canonical = _canonical_json(payload)
    return json.loads(canonical) | {"content_sha256": hashlib.sha256(canonical).hexdigest()}


def _check_snapshot_json(value: object) -> None:
    if type(value) is dict:
        for key, item in value.items():
            _check_key(key)
            _check_snapshot_json(item)
    elif type(value) is list:
        for item in value:
            _check_snapshot_json(item)
    elif type(value) is str:
        if _ADDRESS.search(value):
            raise ValueError("snapshot contains an unmasked address")
    elif value is not None and type(value) not in (bool, int):
        raise ValueError("snapshot contains a noncanonical JSON value")


def _dry_run_flags(value: object) -> bool:
    return (type(value) is dict and value.get("dry_run_only") is True
            and value.get("requires_owner_approval") is True)


def verify_liq_queue_snapshot(snapshot: Mapping) -> bool:
    """Check schema, privacy, dry-run flags, and checksum for a decoded snapshot."""
    try:
        payload = _record(snapshot, _SNAPSHOT_FIELDS)
        claimed = payload.pop("content_sha256")
        if not isinstance(claimed, str) or not _SHA256.fullmatch(claimed):
            return False
        if (payload["schema"] != SCHEMA or payload["paper_shadow_only"] is not True
                or payload["live_order_capable"] is not False or payload["three_plane_isolated"] is not True):
            return False
        _check_snapshot_json(payload)
        plan = payload["trigger_plan"]
        if plan is not None:
            block = plan.get("block_plan")
            if not _dry_run_flags(block):
                return False
            for field in ("included", "deferred"):
                items = block.get(field)
                if type(items) is not list or not all(_dry_run_flags(item) for item in items):
                    return False
        return hmac.compare_digest(claimed, hashlib.sha256(_canonical_json(payload)).hexdigest())
    except (ValueError, TypeError, AttributeError, RecursionError):
        return False


def liq_queue_digest_series(frames: Iterable[Mapping], *, config: object = None) -> list[int]:
    """Return one integer SHA-256 per independent availability frame for replay.

    A frame supplies now_ms, positions, and optionally oracle_prices. A malformed
    frame returns -1 so perturbed future frames cannot stop evaluation of valid
    prefixes in prove_causality.
    """
    digests = []
    for frame in frames:
        try:
            row = _record(frame, {"now_ms", "positions"}, frozenset({"oracle_prices"}))
            snapshot = build_liq_queue_snapshot(
                row["positions"], now_ms=row["now_ms"], oracle_prices=row.get("oracle_prices"), config=config,
            )
            digests.append(int(snapshot["content_sha256"], 16))
        except ValueError:
            digests.append(-1)
    return digests


def _write_snapshot(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="wb", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp",
                                delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(_canonical_json(payload) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _sample(now_ms: int) -> tuple[list[BorrowerPosition], dict]:
    def hyper(pid: str, qty: str, debt: str, protocol: str = HYPERLEND_AAVE_V3, lt: str = "0.80",
              bonus: str | None = "500") -> BorrowerPosition:
        return BorrowerPosition(pid, protocol, "HYPE", qty, "30", "USDC", debt, "1", lt, now_ms - 1000, bonus)

    positions = [
        hyper("0x" + "11" * 20, "10000", "235000"),
        hyper("0x" + "22" * 20, "10000", "200000"),
        hyper("0x" + "33" * 20, "5000", "125000", FELIX_MORPHO_BLUE, "0.86", None),
        hyper("0x" + "44" * 20, "2000", "50000", HYPURRFI_LENDING, "0.75", "750"),
        hyper("0x" + "55" * 20, "1", "24.5"),
    ]
    return positions, {"HYPE": {"price": "29.04", "timestamp_ms": now_ms}}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write an offline liquidation trigger queue sample")
    parser.add_argument("--offline-sample", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    now_ms = 1_720_000_000_000
    positions, oracle = _sample(now_ms)
    snapshot = build_liq_queue_snapshot(positions, now_ms=now_ms, oracle_prices=oracle)
    if not verify_liq_queue_snapshot(snapshot):
        return 1
    _write_snapshot(args.out, snapshot)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
