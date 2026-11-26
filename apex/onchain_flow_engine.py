"""Paper-only on-chain flow, stablecoin peg and venue-reserve intelligence engine.

Pure, deterministic, strictly causal. Nothing here opens a socket, reads a
clock, holds a key or sends an order or transaction: every function takes an
explicit evaluation clock `now_ms` (UTC epoch milliseconds) and caller-supplied
telemetry records. Output is the canonical `apex.onchain_flow.v1` JSON
snapshot, hash-stamped with `snapshot_sha256`.

Math (exact `Decimal`, no floats; percentages are 0-100):

* Stablecoin peg radar (`evaluate_stablecoins`).
  `peg_dev_bp = (price_usd - 1) * 10000`;
  `supply_change_24h_pct = net_mint_24h_usd / total_supply_usd * 100`.
  `WARN` when `|peg_dev_bp| >= 25` or `dex_pool_share_pct >= 70` (pool skew:
  one side of the Curve/Uniswap/HyperSwap pool is being dumped into), or when
  24h supply shrinks by >= 10 % (mass redemption). `CRIT` when
  `|peg_dev_bp| >= 100` or pool share >= 85. A haircut is recommended only when
  `|peg_dev_bp| >= 25` or pool share >= 75:
  `haircut = clamp(max(2, |peg_dev_bp| / 100 * 2 + pool_add), 0, 100)` with
  `pool_add = 5` at >= 75 % and `10` at >= 85 %, rounded up to cents (twice the
  observed discount: a depeg that has started tends to overshoot).
  Missing, stale, future-dated, duplicated or malformed telemetry for a coin
  fails closed: `CRIT`, reason `STALE_FAIL_CLOSED`, haircut 100 %.
* Venue / bridge reserve bank-run detector (`evaluate_venue_reserves`).
  `outflow_24h_pct = -net_flow_24h_usd / total_reserves_usd * 100` when the
  24h net flow is negative, else 0 (same for 1h). `BANK_RUN_CRIT` when
  withdrawals are paused, `outflow_24h_pct >= 15` or
  `bridge_queue_delay_s >= 1800`; `OUTFLOW_WARN` when `outflow_24h_pct >= 5`,
  `outflow_1h_pct >= 3` or `bridge_queue_delay_s >= 600`; else `NORMAL`.
  Actions: `NORMAL`, `HALT_DEPOSITS_AND_REDUCE_CONCENTRATION`,
  `EMERGENCY_REDUCE_ONLY_AND_WITHDRAW`. Bad telemetry for a venue fails closed
  to status `STALE_FAIL_CLOSED` with the halt-deposits action (stale data is
  not evidence of a run, but it is no reason to add exposure either).
* Smart-money cohorts (`evaluate_smart_money_and_tvl`). Per asset,
  `net = sum(net_flow_usd_24h)`, `prior = sum(balance_usd) - net` (holdings at
  the start of the window) and `net_flow_pct = net / prior * 100`.
  `ACCUMULATING` when `net_flow_pct >= 2`, `DISTRIBUTING` when `<= -2`, else
  `NEUTRAL`; flows below `min_abs_flow_usd` are always `NEUTRAL`. A brand-new
  position (`prior == 0`, `net > 0`) is `ACCUMULATING` with no percentage.
* Protocol TVL velocity. `LIQUIDITY_EXODUS` when `tvl_change_24h_pct <= -15`,
  `UTILIZATION_CRUNCH` when `utilization_pct >= 90` (both `CRIT`: liquidation
  cascade and borrow-rate spike precursors); `TVL_DRAWDOWN_7D` at
  `<= -30` and `UTILIZATION_HIGH` at `>= 80` are `WARN`.

Zero-trust privacy: mapping inputs are scanned recursively and any secret /
customer / order key (`private_key`, `api_key`, `customer_orders`, `cloid`,
`email`, ...) rejects the record without echoing it. `0x` hex strings longer
than an address (keys, tx hashes) are rejected; every `0x` + 40-hex address is
masked to `0x1234…abcd` in all emitted strings, and the finished snapshot is
scrubbed once more before hashing. APEX never reads individual customer
orders: cohorts are public aggregate labels only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields, is_dataclass
from decimal import ROUND_CEILING, ROUND_HALF_EVEN, Context, Decimal, InvalidOperation, localcontext
from pathlib import Path

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.onchain_flow.v1"

CALCULATION_CONTEXT = Context(prec=60)
BP = Decimal("10000")
HUNDRED = Decimal("100")
ONE = Decimal("1")
_ZERO = Decimal(0)
MAX_USD = Decimal("1e15")
MIN_DENOMINATOR_USD = Decimal("1")  # a ratio over < $1 is noise, and bounds every quotient
MAX_DELAY_S = Decimal("1e9")
MAX_STABLE_PRICE = Decimal("2")
STALE_FAIL_CLOSED = "STALE_FAIL_CLOSED"

ACTION_NORMAL = "NORMAL"
ACTION_HALT = "HALT_DEPOSITS_AND_REDUCE_CONCENTRATION"
ACTION_EMERGENCY = "EMERGENCY_REDUCE_ONLY_AND_WITHDRAW"

_IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.:/-]{0,63}")
_TEXT = re.compile(r"[^\x00-\x1f\x7f]{1,128}")
_ADDRESS = re.compile(r"(?<![0-9A-Za-z])0[xX]([0-9a-fA-F]{4})[0-9a-fA-F]{32}([0-9a-fA-F]{4})(?![0-9A-Za-z])")
_LONG_HEX = re.compile(r"0[xX][0-9a-fA-F]{41,}")
_FORBIDDEN_KEY_PARTS = (
    "private", "privkey", "secret", "mnemonic", "seed", "api_key", "apikey", "password", "passphrase",
    "credential", "auth", "token", "bearer", "signature", "customer", "client", "cloid", "orders", "order_id",
    "email", "phone", "kyc", "ssn", "passport", "pii", "user_id", "account_id", "wallet_key",
)


class _Reject(Exception):
    """Internal fail-closed signal carrying a machine-readable reason."""

    def __init__(self, reason: str, field: str | None = None):
        super().__init__(reason)
        self.reason = reason
        self.field = field


# --- input records ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StablecoinSnapshot:
    symbol: str
    price_usd: Decimal | int | str
    total_supply_usd: Decimal | int | str
    net_mint_24h_usd: Decimal | int | str
    dex_pool_share_pct: Decimal | int | str
    ts_ms: int


@dataclass(frozen=True)
class VenueReserveSnapshot:
    venue: str
    total_reserves_usd: Decimal | int | str
    stablecoin_reserves_usd: Decimal | int | str
    net_flow_1h_usd: Decimal | int | str
    net_flow_24h_usd: Decimal | int | str
    bridge_queue_delay_s: Decimal | int | str
    withdrawals_paused: bool
    ts_ms: int


@dataclass(frozen=True)
class CohortFlow:
    cohort_id: str
    label: str
    asset: str
    net_flow_usd_24h: Decimal | int | str
    balance_usd: Decimal | int | str
    ts_ms: int


@dataclass(frozen=True)
class ProtocolTvlSnapshot:
    protocol: str
    chain: str
    tvl_usd: Decimal | int | str
    tvl_change_24h_pct: Decimal | int | str
    tvl_change_7d_pct: Decimal | int | str
    utilization_pct: Decimal | int | str
    ts_ms: int


_CONFIG_DECIMALS = (
    "warn_peg_bp", "crit_peg_bp", "warn_pool_pct", "haircut_pool_pct", "crit_pool_pct",
    "redemption_warn_pct", "min_haircut_pct", "depeg_haircut_multiplier", "pool_haircut_pct",
    "pool_crit_haircut_pct", "fail_closed_haircut_pct", "outflow_warn_pct", "outflow_crit_pct",
    "outflow_1h_warn_pct", "bridge_warn_s", "bridge_crit_s", "accumulation_pct", "min_abs_flow_usd",
    "tvl_exodus_24h_pct", "tvl_drawdown_7d_pct", "utilization_warn_pct", "utilization_crunch_pct",
)
_CONFIG_INTS = (
    "max_future_skew_ms", "stablecoin_max_age_ms", "reserve_max_age_ms", "cohort_max_age_ms",
    "protocol_max_age_ms",
)


@dataclass(frozen=True)
class OnchainFlowConfig:
    warn_peg_bp: Decimal = Decimal("25")
    crit_peg_bp: Decimal = Decimal("100")
    warn_pool_pct: Decimal = Decimal("70")
    haircut_pool_pct: Decimal = Decimal("75")
    crit_pool_pct: Decimal = Decimal("85")
    redemption_warn_pct: Decimal = Decimal("10")
    min_haircut_pct: Decimal = Decimal("2")
    depeg_haircut_multiplier: Decimal = Decimal("2")
    pool_haircut_pct: Decimal = Decimal("5")
    pool_crit_haircut_pct: Decimal = Decimal("10")
    fail_closed_haircut_pct: Decimal = Decimal("100")
    outflow_warn_pct: Decimal = Decimal("5")
    outflow_crit_pct: Decimal = Decimal("15")
    outflow_1h_warn_pct: Decimal = Decimal("3")
    bridge_warn_s: Decimal = Decimal("600")
    bridge_crit_s: Decimal = Decimal("1800")
    accumulation_pct: Decimal = Decimal("2")
    min_abs_flow_usd: Decimal = Decimal("100000")
    tvl_exodus_24h_pct: Decimal = Decimal("-15")
    tvl_drawdown_7d_pct: Decimal = Decimal("-30")
    utilization_warn_pct: Decimal = Decimal("80")
    utilization_crunch_pct: Decimal = Decimal("90")
    max_future_skew_ms: int = 5_000
    stablecoin_max_age_ms: int = 300_000
    reserve_max_age_ms: int = 3_600_000
    cohort_max_age_ms: int = 3_600_000
    protocol_max_age_ms: int = 3_600_000
    required_stablecoins: tuple[str, ...] = ()
    required_venues: tuple[str, ...] = ()

    def __post_init__(self):
        for name in _CONFIG_DECIMALS:
            try:
                value = _number(getattr(self, name), name)
            except _Reject as exc:
                raise ValueError(f"config {name} must be a finite number") from exc
            object.__setattr__(self, name, value)
        for name in _CONFIG_INTS:
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"config {name} must be an integer >= 0")
        for name in ("required_stablecoins", "required_venues"):
            values = tuple(getattr(self, name))
            if any(not isinstance(v, str) or not _IDENT.fullmatch(v) for v in values):
                raise ValueError(f"config {name} must be identifiers")
            object.__setattr__(self, name, tuple(sorted(set(values))))
        ordered = (
            ("warn_peg_bp", "crit_peg_bp"), ("warn_pool_pct", "crit_pool_pct"),
            ("haircut_pool_pct", "crit_pool_pct"), ("outflow_warn_pct", "outflow_crit_pct"),
            ("bridge_warn_s", "bridge_crit_s"), ("utilization_warn_pct", "utilization_crunch_pct"),
        )
        for low, high in ordered:
            if getattr(self, low) > getattr(self, high):
                raise ValueError(f"config {low} must be <= {high}")
        if not _ZERO <= self.fail_closed_haircut_pct <= HUNDRED:
            raise ValueError("config fail_closed_haircut_pct must be within [0, 100]")

    def to_json(self) -> dict:
        return {key: (str(value) if isinstance(value, Decimal) else (list(value) if isinstance(value, tuple) else value))
                for key, value in asdict(self).items()}


# --- validation helpers -----------------------------------------------------------------------


def _number(value, field: str) -> Decimal:
    """Exact finite Decimal from str/int/Decimal; bool, float, NaN and Inf fail closed."""
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise _Reject("non_finite_or_malformed_number", field)
    if isinstance(value, str) and len(value) > 64:
        raise _Reject("non_finite_or_malformed_number", field)
    try:
        number = Decimal(value)
    except (InvalidOperation, ValueError) as exc:
        raise _Reject("non_finite_or_malformed_number", field) from exc
    if not number.is_finite():
        raise _Reject("non_finite_or_malformed_number", field)
    return number


def _usd(value, field: str, *, signed: bool = False) -> Decimal:
    number = _number(value, field)
    if not signed and number < 0:
        raise _Reject("negative_value", field)
    if number.copy_abs() > MAX_USD:
        raise _Reject("implausible_magnitude", field)
    return number


def _pct(value, field: str, low: Decimal, high: Decimal) -> Decimal:
    number = _number(value, field)
    if number < 0 and low >= 0:
        raise _Reject("negative_value", field)
    if not low <= number <= high:
        raise _Reject("out_of_range", field)
    return number


def _check_now(now_ms) -> int:
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms <= 0:
        raise ValueError("now_ms must be a positive integer of UTC epoch milliseconds")
    return now_ms


def _age(ts_ms, now_ms: int, max_age_ms: int, cfg: OnchainFlowConfig) -> int:
    if isinstance(ts_ms, bool) or not isinstance(ts_ms, int) or ts_ms <= 0:
        raise _Reject("malformed_timestamp", "ts_ms")
    if ts_ms > now_ms + cfg.max_future_skew_ms:
        raise _Reject("future_timestamp", "ts_ms")
    age = max(now_ms - ts_ms, 0)
    if age > max_age_ms:
        raise _Reject("stale_telemetry", "ts_ms")
    return age


def _ident(value, field: str) -> str:
    if not isinstance(value, str) or not _IDENT.fullmatch(value):
        raise _Reject("malformed_identifier", field)
    _reject_long_hex(value, field)
    return value


def _text(value, field: str) -> str:
    if not isinstance(value, str) or not _TEXT.fullmatch(value):
        raise _Reject("malformed_text", field)
    _reject_long_hex(value, field)
    return value


def _reject_long_hex(value: str, field: str) -> None:
    if _LONG_HEX.search(value):
        raise _Reject("secret_like_hex_value", field)


def _forbidden_key(key: str) -> bool:
    normalized = key.strip().lower().replace("-", "_").replace(" ", "_")
    return any(part in normalized for part in _FORBIDDEN_KEY_PARTS)


def find_forbidden_keys(value, path: str = "$") -> list[str]:
    """Paths of every secret / customer / order key anywhere inside `value`."""
    hits = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str) or _forbidden_key(key):
                hits.append(f"{path}.{key!s}")
            hits.extend(find_forbidden_keys(item, f"{path}.{key!s}"))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            hits.extend(find_forbidden_keys(item, f"{path}[{index}]"))
    return hits


def mask_address(text: str) -> str:
    """Mask every `0x` + 40-hex address to `0x1234…abcd`."""
    return _ADDRESS.sub(lambda m: f"0x{m.group(1)}…{m.group(2)}", text)


def _scrub(value):
    if isinstance(value, str):
        return mask_address(value)
    if isinstance(value, Mapping):
        return {mask_address(str(key)): _scrub(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(item) for item in value]
    return value


def viewer_safe_violations(value, path: str = "$") -> list[str]:
    """Raw addresses, secret-like hex or forbidden keys anywhere in an output object."""
    hits = []
    if isinstance(value, str):
        if _ADDRESS.search(value) or _LONG_HEX.search(value):
            hits.append(path)
    elif isinstance(value, Mapping):
        for key, item in value.items():
            if _forbidden_key(str(key)) or _ADDRESS.search(str(key)):
                hits.append(f"{path}.{key}")
            hits.extend(viewer_safe_violations(item, f"{path}.{key}"))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            hits.extend(viewer_safe_violations(item, f"{path}[{index}]"))
    return hits


def _record(obj, cls) -> dict:
    """Dataclass instance or strict mapping -> plain dict of exactly `cls` fields."""
    names = [f.name for f in fields(cls)]
    if isinstance(obj, cls):
        return {name: getattr(obj, name) for name in names}
    if is_dataclass(obj) or not isinstance(obj, Mapping):
        raise _Reject("malformed_record")
    if find_forbidden_keys(obj):
        raise _Reject("forbidden_key")
    missing = [name for name in names if name not in obj]
    if missing:
        raise _Reject("missing_field", missing[0])
    if set(obj) - set(names):
        raise _Reject("unexpected_field")
    return {name: obj[name] for name in names}


def _peek_ident(obj, field: str) -> str | None:
    """Best-effort identifier for rejection keys; never echoes anything unvalidated."""
    value = getattr(obj, field, None) if not isinstance(obj, Mapping) else obj.get(field)
    if isinstance(value, str) and _IDENT.fullmatch(value) and not _LONG_HEX.search(value):
        return value
    return None


def _rejection(kind: str, key: str, exc: _Reject) -> dict:
    row = {"kind": kind, "key": mask_address(key), "reason": exc.reason}
    if exc.field is not None:
        row["field"] = exc.field
    return row


def _items(values, name: str) -> list:
    if values is None:
        return []
    if isinstance(values, (str, bytes, Mapping)) or not isinstance(values, Iterable):
        raise ValueError(f"{name} must be a list or tuple of records")
    return list(values)


def _fmt(value: Decimal, places: int, rounding=ROUND_HALF_EVEN) -> str:
    quantum = Decimal(1).scaleb(-places)
    result = value.quantize(quantum, rounding=rounding)
    if result.is_zero():
        result = result.copy_abs()
    return format(result, "f")


def _sort_rejections(rows: list[dict]) -> list[dict]:
    return sorted(rows, key=lambda r: (r["kind"], r["key"], r["reason"], r.get("field", "")))


# --- component 1: stablecoin peg radar --------------------------------------------------------


def _haircut(peg_abs_bp: Decimal, pool_pct: Decimal, cfg: OnchainFlowConfig) -> Decimal:
    if peg_abs_bp < cfg.warn_peg_bp and pool_pct < cfg.haircut_pool_pct:
        return _ZERO
    pool_add = (
        cfg.pool_crit_haircut_pct if pool_pct >= cfg.crit_pool_pct
        else cfg.pool_haircut_pct if pool_pct >= cfg.haircut_pool_pct else _ZERO
    )
    raw = max(cfg.min_haircut_pct, peg_abs_bp / HUNDRED * cfg.depeg_haircut_multiplier + pool_add)
    return min(HUNDRED, raw).quantize(Decimal("0.01"), rounding=ROUND_CEILING)


def _fail_closed_stablecoin(symbol: str, telemetry: str, cfg: OnchainFlowConfig) -> dict:
    return {
        "symbol": symbol, "status": "CRIT", "reasons": [STALE_FAIL_CLOSED], "telemetry": telemetry,
        "price_usd": None, "peg_dev_bp": None, "supply_change_24h_pct": None, "dex_pool_share_pct": None,
        "total_supply_usd": None, "recommended_haircut_pct": _fmt(cfg.fail_closed_haircut_pct, 2), "age_ms": None,
    }


def _stablecoin_row(rec: dict, now_ms: int, cfg: OnchainFlowConfig) -> dict:
    symbol = _ident(rec["symbol"], "symbol")
    price = _number(rec["price_usd"], "price_usd")
    if price <= 0:
        raise _Reject("non_positive_value", "price_usd")
    if price > MAX_STABLE_PRICE:
        raise _Reject("implausible_magnitude", "price_usd")
    supply = _usd(rec["total_supply_usd"], "total_supply_usd")
    if supply < MIN_DENOMINATOR_USD:
        raise _Reject("non_positive_value", "total_supply_usd")
    net_mint = _usd(rec["net_mint_24h_usd"], "net_mint_24h_usd", signed=True)
    if net_mint > supply:
        raise _Reject("inconsistent_net_mint", "net_mint_24h_usd")
    pool = _pct(rec["dex_pool_share_pct"], "dex_pool_share_pct", _ZERO, HUNDRED)
    age = _age(rec["ts_ms"], now_ms, cfg.stablecoin_max_age_ms, cfg)

    peg_dev_bp = (price - ONE) * BP
    peg_abs = peg_dev_bp.copy_abs()
    supply_change = net_mint / supply * HUNDRED
    reasons, status = [], "OK"
    if peg_abs >= cfg.crit_peg_bp:
        reasons.append("DEPEG_CRIT")
    elif peg_abs >= cfg.warn_peg_bp:
        reasons.append("DEPEG_WARN")
    if pool >= cfg.crit_pool_pct:
        reasons.append("POOL_SKEW_CRIT")
    elif pool >= cfg.warn_pool_pct:
        reasons.append("POOL_SKEW_WARN")
    if supply_change <= -cfg.redemption_warn_pct:
        reasons.append("MASS_REDEMPTION_WARN")
    if any(r.endswith("_CRIT") for r in reasons):
        status = "CRIT"
    elif reasons:
        status = "WARN"
    return {
        "symbol": symbol, "status": status, "reasons": reasons, "telemetry": "ok",
        "price_usd": _fmt(price, 8), "peg_dev_bp": _fmt(peg_dev_bp, 4),
        "supply_change_24h_pct": _fmt(supply_change, 4), "dex_pool_share_pct": _fmt(pool, 4),
        "total_supply_usd": _fmt(supply, 2), "recommended_haircut_pct": _fmt(_haircut(peg_abs, pool, cfg), 2),
        "age_ms": age,
    }


def _telemetry_label(reason: str) -> str:
    return {"stale_telemetry": "stale", "future_timestamp": "future"}.get(reason, "invalid")


def evaluate_stablecoins(snapshots, now_ms: int, cfg: OnchainFlowConfig | None = None) -> dict:
    """Pure: peg deviation, pool skew, redemption flow and collateral haircut per stablecoin."""
    cfg = OnchainFlowConfig() if cfg is None else cfg
    now_ms = _check_now(now_ms)
    rows, rejections, failed, seen = {}, [], {}, {}
    with localcontext(CALCULATION_CONTEXT):
        for index, obj in enumerate(_items(snapshots, "stablecoins")):
            symbol = _peek_ident(obj, "symbol")
            seen[symbol] = seen.get(symbol, 0) + 1
            try:
                row = _stablecoin_row(_record(obj, StablecoinSnapshot), now_ms, cfg)
            except _Reject as exc:
                rejections.append(_rejection("stablecoin", symbol or f"#{index}", exc))
                if symbol is not None:
                    failed[symbol] = _telemetry_label(exc.reason) if symbol not in failed else "invalid"
                continue
            rows[row["symbol"]] = row
        for symbol, count in seen.items():
            if symbol is not None and count > 1:
                rejections.append({"kind": "stablecoin", "key": mask_address(symbol), "reason": "duplicate_record"})
                failed[symbol] = "duplicate"
        for symbol in cfg.required_stablecoins:
            if symbol not in rows and symbol not in failed:
                rejections.append({"kind": "stablecoin", "key": symbol, "reason": "missing_telemetry"})
                failed[symbol] = "missing"
        for symbol, telemetry in failed.items():
            rows[symbol] = _fail_closed_stablecoin(symbol, telemetry, cfg)
    return {"stablecoins": [_scrub(rows[k]) for k in sorted(rows)], "rejections": _sort_rejections(rejections)}


# --- component 2: venue reserves / bank-run detector -------------------------------------------


def _outflow_pct(net_flow: Decimal, reserves: Decimal) -> Decimal:
    return -net_flow / reserves * HUNDRED if net_flow < 0 else _ZERO


def _fail_closed_venue(venue: str, telemetry: str) -> dict:
    return {
        "venue": venue, "status": STALE_FAIL_CLOSED, "action": ACTION_HALT, "reasons": [STALE_FAIL_CLOSED],
        "telemetry": telemetry, "total_reserves_usd": None, "stablecoin_reserves_usd": None,
        "stablecoin_share_pct": None, "net_flow_1h_usd": None, "net_flow_24h_usd": None,
        "outflow_1h_pct": None, "outflow_24h_pct": None, "bridge_queue_delay_s": None,
        "withdrawals_paused": None, "age_ms": None,
    }


def _venue_row(rec: dict, now_ms: int, cfg: OnchainFlowConfig) -> dict:
    venue = _ident(rec["venue"], "venue")
    total = _usd(rec["total_reserves_usd"], "total_reserves_usd")
    if total < MIN_DENOMINATOR_USD:
        raise _Reject("non_positive_value", "total_reserves_usd")
    stable = _usd(rec["stablecoin_reserves_usd"], "stablecoin_reserves_usd")
    if stable > total:
        raise _Reject("inconsistent_stablecoin_reserves", "stablecoin_reserves_usd")
    flow_1h = _usd(rec["net_flow_1h_usd"], "net_flow_1h_usd", signed=True)
    flow_24h = _usd(rec["net_flow_24h_usd"], "net_flow_24h_usd", signed=True)
    delay = _number(rec["bridge_queue_delay_s"], "bridge_queue_delay_s")
    if delay < 0:
        raise _Reject("negative_value", "bridge_queue_delay_s")
    if delay > MAX_DELAY_S:
        raise _Reject("implausible_magnitude", "bridge_queue_delay_s")
    paused = rec["withdrawals_paused"]
    if not isinstance(paused, bool):
        raise _Reject("malformed_boolean", "withdrawals_paused")
    age = _age(rec["ts_ms"], now_ms, cfg.reserve_max_age_ms, cfg)

    out_1h, out_24h = _outflow_pct(flow_1h, total), _outflow_pct(flow_24h, total)
    crit, warn = [], []
    if paused:
        crit.append("WITHDRAWALS_PAUSED")
    if out_24h >= cfg.outflow_crit_pct:
        crit.append("OUTFLOW_24H_CRIT")
    elif out_24h >= cfg.outflow_warn_pct:
        warn.append("OUTFLOW_24H_WARN")
    if out_1h >= cfg.outflow_1h_warn_pct:
        warn.append("OUTFLOW_1H_WARN")
    if delay >= cfg.bridge_crit_s:
        crit.append("BRIDGE_QUEUE_CRIT")
    elif delay >= cfg.bridge_warn_s:
        warn.append("BRIDGE_QUEUE_WARN")
    if crit:
        status, action = "BANK_RUN_CRIT", ACTION_EMERGENCY
    elif warn:
        status, action = "OUTFLOW_WARN", ACTION_HALT
    else:
        status, action = "NORMAL", ACTION_NORMAL
    return {
        "venue": venue, "status": status, "action": action, "reasons": crit + warn, "telemetry": "ok",
        "total_reserves_usd": _fmt(total, 2), "stablecoin_reserves_usd": _fmt(stable, 2),
        "stablecoin_share_pct": _fmt(stable / total * HUNDRED, 4),
        "net_flow_1h_usd": _fmt(flow_1h, 2), "net_flow_24h_usd": _fmt(flow_24h, 2),
        "outflow_1h_pct": _fmt(out_1h, 4), "outflow_24h_pct": _fmt(out_24h, 4),
        "bridge_queue_delay_s": _fmt(delay, 3), "withdrawals_paused": paused, "age_ms": age,
    }


def evaluate_venue_reserves(snapshots, now_ms: int, cfg: OnchainFlowConfig | None = None) -> dict:
    """Pure: proof-of-reserves outflow, bridge queue and paused-withdrawal run detector per venue."""
    cfg = OnchainFlowConfig() if cfg is None else cfg
    now_ms = _check_now(now_ms)
    rows, rejections, failed, seen = {}, [], {}, {}
    with localcontext(CALCULATION_CONTEXT):
        for index, obj in enumerate(_items(snapshots, "reserves")):
            venue = _peek_ident(obj, "venue")
            seen[venue] = seen.get(venue, 0) + 1
            try:
                row = _venue_row(_record(obj, VenueReserveSnapshot), now_ms, cfg)
            except _Reject as exc:
                rejections.append(_rejection("venue_reserve", venue or f"#{index}", exc))
                if venue is not None:
                    failed[venue] = _telemetry_label(exc.reason) if venue not in failed else "invalid"
                continue
            rows[row["venue"]] = row
        for venue, count in seen.items():
            if venue is not None and count > 1:
                rejections.append({"kind": "venue_reserve", "key": mask_address(venue), "reason": "duplicate_record"})
                failed[venue] = "duplicate"
        for venue in cfg.required_venues:
            if venue not in rows and venue not in failed:
                rejections.append({"kind": "venue_reserve", "key": venue, "reason": "missing_telemetry"})
                failed[venue] = "missing"
        for venue, telemetry in failed.items():
            rows[venue] = _fail_closed_venue(venue, telemetry)
    return {"venue_reserves": [_scrub(rows[k]) for k in sorted(rows)], "rejections": _sort_rejections(rejections)}


# --- component 3: smart-money cohorts and protocol TVL velocity -------------------------------


def _cohort(rec: dict, now_ms: int, cfg: OnchainFlowConfig) -> dict:
    cohort_id = _text(rec["cohort_id"], "cohort_id")
    label = _text(rec["label"], "label")
    asset = _ident(rec["asset"], "asset")
    net = _usd(rec["net_flow_usd_24h"], "net_flow_usd_24h", signed=True)
    balance = _usd(rec["balance_usd"], "balance_usd")
    if net > balance:
        raise _Reject("inconsistent_net_flow", "net_flow_usd_24h")
    _age(rec["ts_ms"], now_ms, cfg.cohort_max_age_ms, cfg)
    return {"cohort_id": cohort_id, "label": label, "asset": asset, "net": net, "balance": balance}


def _asset_row(asset: str, members: list[dict], cfg: OnchainFlowConfig) -> dict:
    net = sum((m["net"] for m in members), _ZERO)
    balance = sum((m["balance"] for m in members), _ZERO)
    prior = balance - net
    pct = net / prior * HUNDRED if prior >= MIN_DENOMINATOR_USD else None
    if net.copy_abs() < cfg.min_abs_flow_usd:
        signal = "NEUTRAL"
    elif pct is None:
        signal = "ACCUMULATING" if net > 0 else "NEUTRAL"
    elif pct >= cfg.accumulation_pct:
        signal = "ACCUMULATING"
    elif pct <= -cfg.accumulation_pct:
        signal = "DISTRIBUTING"
    else:
        signal = "NEUTRAL"
    cohorts = [
        {"cohort_id": mask_address(m["cohort_id"]), "label": mask_address(m["label"]),
         "net_flow_usd_24h": _fmt(m["net"], 2), "balance_usd": _fmt(m["balance"], 2)}
        for m in sorted(members, key=lambda m: (m["cohort_id"], m["label"]))
    ]
    return {
        "asset": asset, "signal": signal, "net_flow_usd_24h": _fmt(net, 2), "balance_usd": _fmt(balance, 2),
        "prior_balance_usd": _fmt(prior, 2), "net_flow_pct": None if pct is None else _fmt(pct, 4),
        "cohort_count": len(members), "accumulating_cohorts": sum(1 for m in members if m["net"] > 0),
        "distributing_cohorts": sum(1 for m in members if m["net"] < 0), "cohorts": cohorts,
    }


def _protocol_row(rec: dict, now_ms: int, cfg: OnchainFlowConfig) -> dict:
    protocol = _ident(rec["protocol"], "protocol")
    chain = _ident(rec["chain"], "chain")
    tvl = _usd(rec["tvl_usd"], "tvl_usd")
    change_24h = _pct(rec["tvl_change_24h_pct"], "tvl_change_24h_pct", -HUNDRED, MAX_USD)
    change_7d = _pct(rec["tvl_change_7d_pct"], "tvl_change_7d_pct", -HUNDRED, MAX_USD)
    utilization = _pct(rec["utilization_pct"], "utilization_pct", _ZERO, HUNDRED)
    age = _age(rec["ts_ms"], now_ms, cfg.protocol_max_age_ms, cfg)
    crit, warn = [], []
    if change_24h <= cfg.tvl_exodus_24h_pct:
        crit.append("LIQUIDITY_EXODUS")
    if utilization >= cfg.utilization_crunch_pct:
        crit.append("UTILIZATION_CRUNCH")
    elif utilization >= cfg.utilization_warn_pct:
        warn.append("UTILIZATION_HIGH")
    if change_7d <= cfg.tvl_drawdown_7d_pct:
        warn.append("TVL_DRAWDOWN_7D")
    return {
        "protocol": protocol, "chain": chain, "status": "CRIT" if crit else "WARN" if warn else "OK",
        "flags": crit + warn, "tvl_usd": _fmt(tvl, 2), "tvl_change_24h_pct": _fmt(change_24h, 4),
        "tvl_change_7d_pct": _fmt(change_7d, 4), "utilization_pct": _fmt(utilization, 4), "age_ms": age,
    }


def evaluate_smart_money_and_tvl(cohorts, protocols, now_ms: int, cfg: OnchainFlowConfig | None = None) -> dict:
    """Pure: per-asset cohort accumulation/distribution and protocol TVL exodus / utilization crunch."""
    cfg = OnchainFlowConfig() if cfg is None else cfg
    now_ms = _check_now(now_ms)
    rejections = []
    with localcontext(CALCULATION_CONTEXT):
        parsed, keys = [], {}
        for index, obj in enumerate(_items(cohorts, "cohorts")):
            try:
                row = _cohort(_record(obj, CohortFlow), now_ms, cfg)
            except _Reject as exc:
                rejections.append(_rejection("cohort", _peek_ident(obj, "asset") or f"#{index}", exc))
                continue
            parsed.append(row)
            key = (row["cohort_id"], row["asset"])
            keys[key] = keys.get(key, 0) + 1
        by_asset: dict[str, list[dict]] = {}
        for row in parsed:
            if keys[(row["cohort_id"], row["asset"])] > 1:
                rejections.append({"kind": "cohort", "key": mask_address(f"{row['cohort_id']}|{row['asset']}"),
                                   "reason": "duplicate_record"})
                continue
            by_asset.setdefault(row["asset"], []).append(row)
        assets = [_asset_row(asset, by_asset[asset], cfg) for asset in sorted(by_asset)]

        protocol_rows, protocol_keys = {}, {}
        for index, obj in enumerate(_items(protocols, "protocols")):
            try:
                row = _protocol_row(_record(obj, ProtocolTvlSnapshot), now_ms, cfg)
            except _Reject as exc:
                rejections.append(_rejection("protocol", _peek_ident(obj, "protocol") or f"#{index}", exc))
                continue
            key = (row["protocol"], row["chain"])
            protocol_keys[key] = protocol_keys.get(key, 0) + 1
            protocol_rows[key] = row
        for key, count in protocol_keys.items():
            if count > 1:
                del protocol_rows[key]
                rejections.append({"kind": "protocol", "key": mask_address(f"{key[0]}|{key[1]}"),
                                   "reason": "duplicate_record"})
    return {
        "smart_money_by_asset": _scrub(assets),
        "protocols": [_scrub(protocol_rows[k]) for k in sorted(protocol_rows)],
        "rejections": _sort_rejections(rejections),
    }


# --- component 4: canonical snapshot, series and CLI -----------------------------------------


def _json_default(value):
    if isinstance(value, Decimal):
        return format(value, "f")
    raise TypeError(f"cannot encode {type(value).__name__}")


def canonical_json(value) -> str:
    return json.dumps(value, default=_json_default, sort_keys=True, separators=(",", ":"), allow_nan=False)


def snapshot_digest(snapshot: Mapping) -> str:
    """SHA-256 of compact sorted-key JSON of every field except `snapshot_sha256`."""
    body = {key: value for key, value in snapshot.items() if key != "snapshot_sha256"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def _top(assets: list[dict], signal: str) -> str | None:
    picked = [a for a in assets if a["signal"] == signal]
    if not picked:
        return None
    sign = -1 if signal == "ACCUMULATING" else 1
    return min(picked, key=lambda a: (sign * Decimal(a["net_flow_usd_24h"]), a["asset"]))["asset"]


def _summary(stables, venues, assets, protocols, rejections) -> dict:
    depeg = [
        {"symbol": s["symbol"], "status": s["status"], "reasons": s["reasons"], "peg_dev_bp": s["peg_dev_bp"],
         "recommended_haircut_pct": s["recommended_haircut_pct"]}
        for s in stables if s["status"] != "OK"
    ]
    runs = [
        {"venue": v["venue"], "status": v["status"], "action": v["action"], "reasons": v["reasons"],
         "outflow_24h_pct": v["outflow_24h_pct"]}
        for v in venues if v["status"] != "NORMAL"
    ]
    crunch = [
        {"protocol": p["protocol"], "chain": p["chain"], "utilization_pct": p["utilization_pct"]}
        for p in protocols if "UTILIZATION_CRUNCH" in p["flags"]
    ]
    exodus = [
        {"protocol": p["protocol"], "chain": p["chain"], "tvl_change_24h_pct": p["tvl_change_24h_pct"]}
        for p in protocols if "LIQUIDITY_EXODUS" in p["flags"]
    ]
    crit = (
        any(s["status"] == "CRIT" for s in stables)
        or any(v["status"] in ("BANK_RUN_CRIT", STALE_FAIL_CLOSED) for v in venues)
        or any(p["status"] == "CRIT" for p in protocols)
    )
    warn = (
        bool(depeg) or bool(runs) or bool(rejections) or any(p["status"] != "OK" for p in protocols)
    )
    haircuts = [Decimal(s["recommended_haircut_pct"]) for s in stables]
    return {
        "status": "CRIT" if crit else "WARN" if warn else "OK",
        "depeg_alerts": depeg,
        "bank_run_alerts": runs,
        "utilization_crunch_alerts": crunch,
        "tvl_exodus_alerts": exodus,
        "top_accumulated_asset": _top(assets, "ACCUMULATING"),
        "top_distributed_asset": _top(assets, "DISTRIBUTING"),
        "max_recommended_haircut_pct": _fmt(max(haircuts, default=_ZERO), 2),
        "rejections": rejections,
        "counts": {"stablecoins": len(stables), "venue_reserves": len(venues), "assets": len(assets),
                   "protocols": len(protocols), "rejections": len(rejections)},
    }


def _empty_snapshot(now_ms, rejections: list[dict], cfg: OnchainFlowConfig) -> dict:
    return _stamp({
        "schema": SCHEMA, "generated_ms": now_ms, "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE, "config": cfg.to_json(), "stablecoins": [],
        "venue_reserves": [], "smart_money_by_asset": [], "protocols": [],
        "summary": _summary([], [], [], [], _sort_rejections(rejections)),
    })


def _stamp(snapshot: dict) -> dict:
    snapshot = _scrub(snapshot)
    snapshot["snapshot_sha256"] = snapshot_digest(snapshot)
    return snapshot


def build_onchain_flow_snapshot(stablecoins, reserves, cohorts, protocols, now_ms: int,
                                cfg: OnchainFlowConfig | None = None) -> dict:
    """Pure: canonical, viewer-safe `apex.onchain_flow.v1` snapshot of all four components."""
    cfg = OnchainFlowConfig() if cfg is None else cfg
    now_ms = _check_now(now_ms)
    stable = evaluate_stablecoins(stablecoins, now_ms, cfg)
    venue = evaluate_venue_reserves(reserves, now_ms, cfg)
    flow = evaluate_smart_money_and_tvl(cohorts, protocols, now_ms, cfg)
    rejections = _sort_rejections(stable["rejections"] + venue["rejections"] + flow["rejections"])
    return _stamp({
        "schema": SCHEMA,
        "generated_ms": now_ms,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "config": cfg.to_json(),
        "stablecoins": stable["stablecoins"],
        "venue_reserves": venue["venue_reserves"],
        "smart_money_by_asset": flow["smart_money_by_asset"],
        "protocols": flow["protocols"],
        "summary": _summary(stable["stablecoins"], venue["venue_reserves"], flow["smart_money_by_asset"],
                            flow["protocols"], rejections),
    })


_FRAME_KEYS = frozenset({"now_ms", "stablecoins", "reserves", "cohorts", "protocols"})


def evaluate_onchain_series(frames: Iterable, cfg: OnchainFlowConfig | None = None) -> list[dict]:
    """Causal replay: snapshot i depends only on frames [0, i].

    A frame is `{"now_ms": int, "stablecoins": [...], "reserves": [...],
    "cohorts": [...], "protocols": [...]}` (lists optional). The only state
    carried forward is the last accepted `now_ms`; a frame that does not
    strictly advance it (replay / reordering) is refused, never evaluated.
    """
    cfg = OnchainFlowConfig() if cfg is None else cfg
    out, last_now = [], None
    for frame in frames:
        now_ms = frame.get("now_ms") if isinstance(frame, Mapping) else None
        if isinstance(frame, Mapping) and find_forbidden_keys(frame):
            out.append(_empty_snapshot(None, [{"kind": "frame", "key": "frame", "reason": "forbidden_key"}], cfg))
            continue
        if not isinstance(frame, Mapping) or set(frame) - _FRAME_KEYS:
            out.append(_empty_snapshot(None, [{"kind": "frame", "key": "frame", "reason": "malformed_frame"}], cfg))
            continue
        try:
            now_ms = _check_now(now_ms)
            if last_now is not None and now_ms <= last_now:
                out.append(_empty_snapshot(now_ms, [{"kind": "frame", "key": "frame",
                                                     "reason": "non_monotonic_frame"}], cfg))
                continue
            snapshot = build_onchain_flow_snapshot(
                frame.get("stablecoins"), frame.get("reserves"), frame.get("cohorts"), frame.get("protocols"),
                now_ms, cfg,
            )
        except ValueError:
            out.append(_empty_snapshot(None, [{"kind": "frame", "key": "frame", "reason": "malformed_frame"}], cfg))
            continue
        last_now = now_ms
        out.append(snapshot)
    return out


def onchain_digest_series(frames: Sequence, cfg: OnchainFlowConfig | None = None) -> list[int]:
    """One integer per frame (the snapshot hash) for `apex.replay_harness.prove_causality`."""
    return [int(s["snapshot_sha256"], 16) for s in evaluate_onchain_series(frames, cfg)]


# --- offline sample and CLI ------------------------------------------------------------------

SAMPLE_NOW_MS = 1_795_651_200_000  # 2026-11-26T00:00:00Z; fixed so the sample is reproducible
_SAMPLE_WHALE = "0x" + "1234" + "0" * 32 + "abcd"  # synthetic, not a real wallet


def offline_sample_inputs() -> dict:
    """Synthetic stress-day fixture: no network, no real wallets, no customer data."""
    t = SAMPLE_NOW_MS - 60_000
    D = Decimal
    return {
        "now_ms": SAMPLE_NOW_MS,
        "stablecoins": [
            StablecoinSnapshot("USDC", D("0.9991"), D("74000000000"), D("-120000000"), D("41"), t),
            StablecoinSnapshot("USDT", D("1.0002"), D("140000000000"), D("350000000"), D("38"), t),
            StablecoinSnapshot("USDT0", D("0.9985"), D("2100000000"), D("5000000"), D("63"), t),
            StablecoinSnapshot("USDe", D("0.9962"), D("5800000000"), D("-640000000"), D("78"), t),
            StablecoinSnapshot("DAI", D("0.9999"), D("5300000000"), D("0"), D("44"), t),
            StablecoinSnapshot("FDUSD", D("0.9890"), D("1900000000"), D("-210000000"), D("88"), t),
        ],
        "reserves": [
            VenueReserveSnapshot("hyperliquid", D("4200000000"), D("3900000000"), D("-2000000"), D("35000000"),
                                 D("0"), False, t),
            VenueReserveSnapshot("intafaced", D("12000000"), D("11000000"), D("0"), D("150000"), D("0"), False, t),
            VenueReserveSnapshot("binance", D("130000000000"), D("41000000000"), D("-150000000"),
                                 D("-900000000"), D("0"), False, t),
            VenueReserveSnapshot("okx", D("21000000000"), D("7000000000"), D("-90000000"), D("-1200000000"),
                                 D("0"), False, t),
            VenueReserveSnapshot("bybit", D("16000000000"), D("5000000000"), D("10000000"), D("40000000"),
                                 D("0"), False, t),
            VenueReserveSnapshot("hyperevm_bridge", D("900000000"), D("850000000"), D("-1000000"), D("-4000000"),
                                 D("720"), False, t),
            VenueReserveSnapshot("arbitrum_bridge", D("2600000000"), D("2400000000"), D("0"), D("12000000"),
                                 D("60"), False, t),
        ],
        "cohorts": [
            CohortFlow("mm_cohorts", "Public market-maker cohort", "HYPE", D("18000000"), D("420000000"), t),
            CohortFlow("whale_accumulators", f"Whale {_SAMPLE_WHALE}", "HYPE", D("9000000"), D("150000000"), t),
            CohortFlow("hlp_vault", "HLP vault", "BTC", D("-4000000"), D("60000000"), t),
            CohortFlow("dex_lps", "DEX liquidity providers", "ETH", D("-25000000"), D("310000000"), t),
            CohortFlow(_SAMPLE_WHALE, "Labelled fund wallet", "ETH", D("-6000000"), D("95000000"), t),
        ],
        "protocols": [
            ProtocolTvlSnapshot("morpho", "ethereum", D("6400000000"), D("-2.1"), D("-4.5"), D("86"), t),
            ProtocolTvlSnapshot("hyperlend", "hyperevm", D("410000000"), D("-17.5"), D("-22"), D("93"), t),
            ProtocolTvlSnapshot("felix", "hyperevm", D("520000000"), D("1.2"), D("3.4"), D("71"), t),
            ProtocolTvlSnapshot("hlp", "hyperliquid", D("380000000"), D("-0.8"), D("-1.5"), D("0"), t),
            ProtocolTvlSnapshot("aave", "ethereum", D("23000000000"), D("-0.4"), D("-2.0"), D("78"), t),
        ],
    }


def offline_sample_snapshot(cfg: OnchainFlowConfig | None = None) -> dict:
    sample = offline_sample_inputs()
    return build_onchain_flow_snapshot(sample["stablecoins"], sample["reserves"], sample["cohorts"],
                                       sample["protocols"], sample["now_ms"], cfg)


def write_atomic(path: Path, body: str) -> None:
    """Temp file in the target directory + fsync + `os.replace`; never a half-written file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as file:
            temporary = Path(file.name)
            file.write(body.encode("utf-8"))
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Paper-only on-chain flow intelligence snapshot (offline).")
    parser.add_argument("--offline-sample", action="store_true",
                        help="evaluate the built-in synthetic fixture (the only mode: zero network)")
    parser.add_argument("--out", type=Path, help="write the snapshot atomically to this path")
    args = parser.parse_args(argv)
    if not args.offline_sample:
        parser.error("only --offline-sample is supported; this engine never touches the network")
    snapshot = offline_sample_snapshot()
    body = canonical_json(snapshot)
    if args.out is not None:
        write_atomic(args.out, body + "\n")
    print(body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
