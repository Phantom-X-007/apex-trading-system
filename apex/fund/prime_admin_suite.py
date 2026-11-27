"""Offline fund-administration NAV, high-water-mark fees and prime-broker break reconciliation.

Three pure components feed one daily sign-off pack (schema ``apex.prime_admin.v1``):

1. ``compute_fund_admin_nav``: multi-series NAV with ACT/365 management fees,
   hurdle + high-water-mark performance fees, subscriptions and redemptions.
2. ``reconcile_prime_books``: internal ledger vs. venue/custodian statements.
3. ``build_prime_admin_snapshot``: canonical, hashed sign-off document.

Math (per series; every rounding point is one exact rational rounding,
``ROUND_HALF_UP`` = half away from zero; per-share values to 8 dp, USD to cents):

    gross_nav_ps    = q8(prior_nav_ps * (1 + r / 100))
    mgmt_fee_ps     = q8(gross_nav_ps * mgmt_pct / 100 * days / 365)
    nav_after_mgmt  = gross_nav_ps - mgmt_fee_ps
    hurdle_floor    = q8(hwm_ps * (1 + hurdle_pct / 100 * days / 365))
    perf_fee_ps     = q8(max(0, nav_after_mgmt - hurdle_floor) * perf_pct / 100)
    ending_nav_ps   = nav_after_mgmt - perf_fee_ps
    new_hwm         = max(hwm_ps, ending_nav_ps) if crystallize else hwm_ps

USD legs are ``q2(opening_shares * value_ps)``. Subscriptions mint
``q8(amount / ending_nav_ps)`` shares and redemptions burn shares at the same
price; a redemption equal to the series' full cent value burns every share and
a larger one fails closed. Conservation per series and for the fund:

    gross - mgmt_fees - perf_fees + subs - redemptions == ending_net + residual

The quantization ``residual`` is reported in cents, never dropped, and checked
against its proven bound: 0.005 for each of the four cent roundings plus, per
cash flow, max(0.005, 0.5e-8 * ending_nav_ps).

Safety boundary: ``PAPER_SHADOW_ONLY``; no network, keys, orders or
``apex.live`` imports. Inputs reject floats, bools, NaN/Inf, negative NAV,
shares or fee rates, personal data keys/values and secrets. Any ``0x`` address
in a label is masked before it is stored. The only write is the explicit
``--offline-sample`` CLI, which writes atomically (temp + fsync + os.replace).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import tempfile
from dataclasses import MISSING, dataclass, fields
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
from fractions import Fraction
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.prime_admin.v1"

VENUES = ("hyperliquid", "intafaced", "binance", "okx", "deribit", "custody_cold")
FLOW_KINDS = ("subscription", "redemption")
BREAK_TYPES = ("MATCHED", "QTY_BREAK", "PRICE_BREAK", "CASH_BREAK", "MISSING_EXTERNAL", "MISSING_INTERNAL")
RECON_STATUSES = ("CLEAN", "WARN", "BREAK_CRIT")
READY = "READY_FOR_SIGNOFF"
HOLD = "HOLD_BREAKS_OPEN"

MAX_NOW_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
CENT = Decimal("0.01")
Q8 = Decimal("0.00000001")
_HALF_CENT = Fraction(1, 200)
_ZERO = Decimal("0")
_ZERO_USD = Decimal("0.00")
_DAYS_PER_YEAR = 365
_MAX_MAGNITUDE = Decimal("1e15")  # USD, shares and prices stay below 10^15
_MAX_PERIOD_DAYS = Decimal("3660")
_MAX_RETURN_PCT = 1_000_000  # +10,000x in one period is a data error, not a return
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_RANK = {"OK": 0, "WARN": 1, "CRIT": 2}

_HEX64 = re.compile(r"[0-9a-fA-F]{64}")
_ADDRESS = re.compile(r"(?<![0-9a-fA-F])0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")
_EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
_SECRET_VALUE = re.compile(
    r"(?i)(?:sk-|gh[pousr]_)[a-z0-9_-]{12,}|AKIA[A-Z0-9]{16}|-----BEGIN|"
    r"(?:private[_.-]?key|api[_.-]?(?:key|secret|token)|authorization|bearer|password|mnemonic)\s*[:=]"
)
_LABEL = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_SERIES_ID = re.compile(r"series_[a-z0-9_.]{1,57}")
_CLASS_ID = re.compile(r"[a-z][a-z0-9_]{0,31}")
_SHA = re.compile(r"[0-9a-f]{64}")
_FORBIDDEN_KEYS = frozenset({
    # secrets and order authority
    "apikey", "apisecret", "secretkey", "privatekey", "privkey", "signingkey", "walletkey", "secret",
    "secrets", "password", "passphrase", "seed", "seedphrase", "mnemonic", "token", "credentials",
    "accesstoken", "refreshtoken", "bearertoken", "authorization", "sessiontoken", "mainnetarmed",
    "customerfunds", "clientfunds",
    # personal data: investors are opaque series labels only
    "name", "fullname", "firstname", "lastname", "surname", "investorname", "lpname", "clientname",
    "holdername", "beneficiary", "email", "emailaddress", "phone", "phonenumber", "mobile", "ssn",
    "taxid", "tin", "nationalid", "passport", "dob", "dateofbirth", "birthdate", "address",
    "homeaddress", "streetaddress", "postaladdress", "walletaddress", "ipaddress",
})
_FORBIDDEN_SUFFIX = re.compile(r"(?:privatekeys?|apisecrets?|apikeys?|apitokens?|accesstokens?|seedphrases?|emails?)$")


class PrimeAdminError(ValueError):
    """Fail-closed rejection. ``code`` is a fixed, publishable reason (never echoes input values)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# --------------------------------------------------------------------------- records


@dataclass(frozen=True)
class ShareSeriesState:
    series_id: str
    share_class: str
    shares_outstanding: Decimal
    prior_nav_per_share: Decimal
    high_water_mark_per_share: Decimal
    mgmt_fee_annual_pct: Decimal
    perf_fee_pct: Decimal
    hurdle_annual_pct: Decimal = Decimal("0")


@dataclass(frozen=True)
class SeriesCashflow:
    series_id: str
    kind: str
    amount_usd: Decimal
    effective_ms: int | None = None


@dataclass(frozen=True)
class BookPosition:
    venue: str
    symbol: str
    qty: Decimal
    mark_px: Decimal
    cash_usd: Decimal | None = None


@dataclass(frozen=True)
class BookCash:
    venue: str
    asset: str
    balance_usd: Decimal


@dataclass(frozen=True)
class PrimeAdminConfig:
    qty_tol: Decimal = Decimal("0")
    cash_tol_usd: Decimal = Decimal("0.01")
    px_tol_bp: Decimal = Decimal("5")
    crit_notional_usd: Decimal = Decimal("1000")
    crit_cash_usd: Decimal = Decimal("1000")
    crystallize: bool = True


# --------------------------------------------------------------------------- validation


def _normalized_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.casefold())


def _forbidden_key(key: str) -> bool:
    normalized = _normalized_key(key)
    return normalized in _FORBIDDEN_KEYS or bool(_FORBIDDEN_SUFFIX.search(normalized))


def _check_text(value: str) -> None:
    if _HEX64.search(value) or _SECRET_VALUE.search(value):
        raise PrimeAdminError("secret_value")
    if _EMAIL.search(value):
        raise PrimeAdminError("pii_value")


def _validate_tree(value: Any, depth: int = 0) -> None:
    """Recursively reject secret/PII keys and values in mapping inputs."""
    if depth > 16:
        raise PrimeAdminError("payload_depth")
    if isinstance(value, Mapping):
        for key, item in value.items():
            if type(key) is not str:
                raise PrimeAdminError("payload_key")
            if _forbidden_key(key):
                raise PrimeAdminError("forbidden_key")
            _check_text(key)
            _validate_tree(item, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _validate_tree(item, depth + 1)
    elif isinstance(value, str):
        _check_text(value)


def mask_address(value: str) -> str:
    """Mask every 0x EVM address as ``0xabcd...1234``."""
    return _ADDRESS.sub(lambda m: m[0][:6] + "..." + m[0][-4:], value)


def _label(value: Any, code: str, pattern: re.Pattern[str] = _LABEL) -> str:
    if type(value) is not str:
        raise PrimeAdminError(code)
    _check_text(value)
    public = mask_address(value)
    if not pattern.fullmatch(public):
        raise PrimeAdminError(code)
    return public


def _series_id(value: Any) -> str:
    return _label(value, "series_id", _SERIES_ID)


def _venue(value: Any) -> str:
    if type(value) is not str or value not in VENUES:
        raise PrimeAdminError("venue")
    return value


def _number(value: Any, code: str, *, minimum: Decimal | None = None, positive: bool = False,
            maximum: Decimal | None = None, places: int | None = None) -> Decimal:
    """Exact Decimal from Decimal/int/str only; floats, bools, NaN and Inf fail closed."""
    if type(value) not in (Decimal, int, str):
        raise PrimeAdminError(code)
    try:
        number = Decimal(value.strip() if isinstance(value, str) else value)
    except ArithmeticError:
        raise PrimeAdminError(code) from None
    if not number.is_finite() or abs(number) >= _MAX_MAGNITUDE:
        raise PrimeAdminError(code)
    if places is not None and number != number.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP):
        raise PrimeAdminError(code + "_precision")
    if minimum is not None and number < minimum:
        raise PrimeAdminError(code)
    if positive and number <= 0:
        raise PrimeAdminError(code)
    if maximum is not None and number > maximum:
        raise PrimeAdminError(code)
    return _plain(number)


def _plain(number: Decimal) -> Decimal:
    """Drop a negative-zero sign without rounding."""
    return number.copy_abs() if number.is_zero() else number


def _now_ms(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= MAX_NOW_MS:
        raise PrimeAdminError("now_ms")
    return value


def _record(value: Any, cls: type) -> dict:
    """Return a field dict for a dataclass record or a strict mapping."""
    names = [f.name for f in fields(cls)]
    if isinstance(value, cls):
        return {name: getattr(value, name) for name in names}
    if not isinstance(value, Mapping):
        raise PrimeAdminError("record")
    _validate_tree(value)
    if not set(value) <= set(names):
        raise PrimeAdminError("unknown_field")
    out = {}
    for f in fields(cls):
        if f.name in value:
            out[f.name] = value[f.name]
        elif f.default is not MISSING:
            out[f.name] = f.default
        else:
            raise PrimeAdminError("missing_field")
    return out


def _records(values: Any, code: str) -> list:
    if isinstance(values, (str, bytes, Mapping)) or not isinstance(values, Iterable):
        raise PrimeAdminError(code)
    return list(values)


def _config(cfg: Any) -> PrimeAdminConfig:
    if cfg is None:
        return PrimeAdminConfig()
    raw = _record(cfg, PrimeAdminConfig)
    if type(raw["crystallize"]) is not bool:
        raise PrimeAdminError("crystallize")
    return PrimeAdminConfig(
        qty_tol=_number(raw["qty_tol"], "qty_tol", minimum=_ZERO),
        cash_tol_usd=_number(raw["cash_tol_usd"], "cash_tol_usd", minimum=_ZERO),
        px_tol_bp=_number(raw["px_tol_bp"], "px_tol_bp", minimum=_ZERO),
        crit_notional_usd=_number(raw["crit_notional_usd"], "crit_notional_usd", minimum=_ZERO),
        crit_cash_usd=_number(raw["crit_cash_usd"], "crit_cash_usd", minimum=_ZERO),
        crystallize=raw["crystallize"],
    )


# --------------------------------------------------------------------------- exact rounding


def _q(value: Fraction | Decimal | int, quantum: Decimal) -> Decimal:
    """Round an exact rational once, half away from zero (Decimal ROUND_HALF_UP)."""
    x = Fraction(value) / Fraction(quantum)
    n = abs(x)
    whole = int(n)
    if n - whole >= Fraction(1, 2):
        whole += 1
    if x < 0:
        whole = -whole
    return _plain(Decimal(whole).scaleb(quantum.as_tuple().exponent))


def _q2(value) -> Decimal:
    return _q(value, CENT)


def _q8(value) -> Decimal:
    return _q(value, Q8)


def _f(value: Decimal) -> Fraction:
    return Fraction(value)


# --------------------------------------------------------------------------- component 1: NAV / HWM


def _series_state(value: Any) -> ShareSeriesState:
    raw = _record(value, ShareSeriesState)
    return ShareSeriesState(
        series_id=_series_id(raw["series_id"]),
        share_class=_label(raw["share_class"], "share_class", _CLASS_ID),
        shares_outstanding=_number(raw["shares_outstanding"], "shares_outstanding", minimum=_ZERO, places=8),
        prior_nav_per_share=_number(raw["prior_nav_per_share"], "prior_nav_per_share", positive=True, places=8),
        high_water_mark_per_share=_number(raw["high_water_mark_per_share"], "high_water_mark_per_share",
                                          positive=True, places=8),
        mgmt_fee_annual_pct=_number(raw["mgmt_fee_annual_pct"], "mgmt_fee_annual_pct", minimum=_ZERO,
                                    maximum=Decimal(100), places=10),
        perf_fee_pct=_number(raw["perf_fee_pct"], "perf_fee_pct", minimum=_ZERO, maximum=Decimal(100), places=10),
        hurdle_annual_pct=_number(raw["hurdle_annual_pct"], "hurdle_annual_pct", minimum=_ZERO,
                                  maximum=Decimal(100), places=10),
    )


def _cashflow(value: Any, now_ms: int) -> SeriesCashflow:
    raw = _record(value, SeriesCashflow)
    kind = raw["kind"]
    if type(kind) is not str or kind not in FLOW_KINDS:
        raise PrimeAdminError("cashflow_kind")
    effective = raw["effective_ms"]
    if effective is not None:
        effective = _now_ms(effective)
        if effective > now_ms:
            raise PrimeAdminError("future_cashflow")
    return SeriesCashflow(
        series_id=_series_id(raw["series_id"]),
        kind=kind,
        amount_usd=_number(raw["amount_usd"], "cashflow_amount", positive=True, places=2),
        effective_ms=effective,
    )


def gross_return_pct_from_pnl(series_states: Sequence[Any], gross_pnl_usd: Any) -> Fraction:
    """Exact fund-level gross return (percent) implied by a total-fund gross PnL."""
    states = [_series_state(s) for s in _records(series_states, "series_states")]
    pnl = _number(gross_pnl_usd, "gross_pnl_usd", places=2)
    opening = sum((_f(s.shares_outstanding) * _f(s.prior_nav_per_share) for s in states), Fraction(0))
    if opening <= 0:
        raise PrimeAdminError("opening_nav")
    return _f(pnl) / opening * 100


def _series_nav(state: ShareSeriesState, ret: Fraction, days: Fraction, flows: list[SeriesCashflow],
                crystallize: bool) -> dict:
    shares = state.shares_outstanding
    year = days / _DAYS_PER_YEAR
    gross_ps = _q8(_f(state.prior_nav_per_share) * (1 + ret / 100))
    mgmt_ps = _q8(_f(gross_ps) * _f(state.mgmt_fee_annual_pct) / 100 * year)
    after_mgmt = gross_ps - mgmt_ps
    floor = _q8(_f(state.high_water_mark_per_share) * (1 + _f(state.hurdle_annual_pct) / 100 * year))
    excess = max(_ZERO, after_mgmt - floor)
    perf_ps = _q8(_f(excess) * _f(state.perf_fee_pct) / 100)
    ending_ps = after_mgmt - perf_ps
    if ending_ps <= 0:
        raise PrimeAdminError("nonpositive_nav")
    new_hwm = max(state.high_water_mark_per_share, ending_ps) if crystallize else state.high_water_mark_per_share

    opening_usd = _q2(_f(shares) * _f(state.prior_nav_per_share))
    gross_usd = _q2(_f(shares) * _f(gross_ps))
    mgmt_usd = _q2(_f(shares) * _f(mgmt_ps))
    perf_usd = _q2(_f(shares) * _f(perf_ps))
    pre_flow_usd = _q2(_f(shares) * _f(ending_ps))

    current = shares
    subs = reds = _ZERO_USD
    minted = burned = Decimal("0E-8")
    flow_rows = []
    bound = 4 * _HALF_CENT
    per_flow_bound = max(_HALF_CENT, Fraction(1, 2) * _f(Q8) * _f(ending_ps))
    for flow in flows:
        amount = flow.amount_usd
        if flow.kind == "subscription":
            delta = _q8(_f(amount) / _f(ending_ps))
            if delta <= 0:
                raise PrimeAdminError("subscription_dust")
            current += delta
            subs += amount
            minted += delta
        else:
            available = _q2(_f(current) * _f(ending_ps))
            if amount > available:
                raise PrimeAdminError("over_redemption")
            delta = current if amount == available else _q8(_f(amount) / _f(ending_ps))
            if delta > current:
                raise PrimeAdminError("over_redemption")
            current -= delta
            reds += amount
            burned += delta
        bound += per_flow_bound
        flow_rows.append({"kind": flow.kind, "amount_usd": amount, "shares": delta,
                          "nav_per_share": ending_ps, "effective_ms": flow.effective_ms})

    ending_usd = _q2(_f(current) * _f(ending_ps))
    residual = gross_usd - mgmt_usd - perf_usd + subs - reds - ending_usd
    bound_usd = Decimal(math.ceil(bound * 100)).scaleb(-2)
    return {
        "series_id": state.series_id,
        "share_class": state.share_class,
        "opening_shares": shares,
        "prior_nav_per_share": state.prior_nav_per_share,
        "high_water_mark_per_share": state.high_water_mark_per_share,
        "hurdle_floor_per_share": floor,
        "gross_nav_per_share": gross_ps,
        "mgmt_fee_per_share": mgmt_ps,
        "nav_after_mgmt_per_share": after_mgmt,
        "perf_fee_per_share": perf_ps,
        "ending_nav_per_share": ending_ps,
        "new_high_water_mark_per_share": new_hwm,
        "perf_fee_status": "CRYSTALLIZED" if crystallize else "ACCRUED",
        "underwater": after_mgmt <= floor,
        "opening_nav_usd": opening_usd,
        "gross_nav_usd": gross_usd,
        "mgmt_fee_usd": mgmt_usd,
        "perf_fee_usd": perf_usd,
        "perf_fee_crystallized_usd": perf_usd if crystallize else _ZERO_USD,
        "perf_fee_accrued_usd": _ZERO_USD if crystallize else perf_usd,
        "pre_flow_net_nav_usd": pre_flow_usd,
        "subscriptions_usd": subs,
        "redemptions_usd": reds,
        "shares_minted": minted,
        "shares_burned": burned,
        "ending_shares": current,
        "ending_net_nav_usd": ending_usd,
        "quantization_residual_usd": residual,
        "residual_bound_usd": bound_usd,
        "cashflows": flow_rows,
        "next_state": ShareSeriesState(
            series_id=state.series_id, share_class=state.share_class, shares_outstanding=current,
            prior_nav_per_share=ending_ps, high_water_mark_per_share=new_hwm,
            mgmt_fee_annual_pct=state.mgmt_fee_annual_pct, perf_fee_pct=state.perf_fee_pct,
            hurdle_annual_pct=state.hurdle_annual_pct,
        ),
    }


def compute_fund_admin_nav(
    series_states: Sequence[Any],
    *,
    now_ms: int,
    period_days: Any,
    gross_return_pct: Any = None,
    gross_pnl_usd: Any = None,
    cashflows: Sequence[Any] = (),
    crystallize: bool = True,
) -> dict:
    """Close one ACT/365 period for every share series; raises ``PrimeAdminError`` on bad input."""
    now_ms = _now_ms(now_ms)
    if type(crystallize) is not bool:
        raise PrimeAdminError("crystallize")
    states = [_series_state(s) for s in _records(series_states, "series_states")]
    if not states:
        raise PrimeAdminError("series_states")
    ids = [s.series_id for s in states]
    if len(set(ids)) != len(ids):
        raise PrimeAdminError("duplicate_series")
    days = _number(period_days, "period_days", positive=True, maximum=_MAX_PERIOD_DAYS, places=8)
    if (gross_return_pct is None) == (gross_pnl_usd is None):
        raise PrimeAdminError("gross_return_source")
    if gross_return_pct is not None:
        ret = _f(_number(gross_return_pct, "gross_return_pct", places=12))
    else:
        ret = gross_return_pct_from_pnl(states, gross_pnl_usd)
    if not -100 < ret <= _MAX_RETURN_PCT:
        raise PrimeAdminError("gross_return_pct")
    flows = [_cashflow(c, now_ms) for c in _records(cashflows, "cashflows")]
    by_series: dict[str, list[SeriesCashflow]] = {sid: [] for sid in ids}
    for flow in flows:
        if flow.series_id not in by_series:
            raise PrimeAdminError("unknown_series")
        by_series[flow.series_id].append(flow)

    ledger = [_series_nav(s, ret, _f(days), by_series[s.series_id], crystallize)
              for s in sorted(states, key=lambda s: s.series_id)]

    def total(key: str) -> Decimal:
        return sum((row[key] for row in ledger), _ZERO_USD)

    summary = {
        "period_days": days,
        "day_count": "ACT/365",
        "gross_return_pct": _q(ret, Decimal("1e-12")),
        "crystallize": crystallize,
        "series_count": len(ledger),
        "opening_fund_nav_usd": total("opening_nav_usd"),
        "ending_fund_gross_nav_usd": total("gross_nav_usd"),
        "total_mgmt_fees_usd": total("mgmt_fee_usd"),
        "total_perf_fees_usd": total("perf_fee_usd"),
        "total_perf_fees_crystallized_usd": total("perf_fee_crystallized_usd"),
        "total_perf_fees_accrued_usd": total("perf_fee_accrued_usd"),
        "total_subscriptions_usd": total("subscriptions_usd"),
        "total_redemptions_usd": total("redemptions_usd"),
        "ending_fund_net_nav_usd": total("ending_net_nav_usd"),
        "quantization_residual_usd": total("quantization_residual_usd"),
        "residual_bound_usd": total("residual_bound_usd"),
    }
    if gross_pnl_usd is not None:
        pnl = _number(gross_pnl_usd, "gross_pnl_usd", places=2)
        summary["gross_pnl_usd"] = pnl
        summary["pnl_allocation_residual_usd"] = (
            summary["ending_fund_gross_nav_usd"] - summary["opening_fund_nav_usd"] - pnl
        )
    lhs = (summary["ending_fund_gross_nav_usd"] - summary["total_mgmt_fees_usd"] - summary["total_perf_fees_usd"]
           + summary["total_subscriptions_usd"] - summary["total_redemptions_usd"])
    rhs = summary["ending_fund_net_nav_usd"] + summary["quantization_residual_usd"]
    errors = []
    if lhs != rhs:
        errors.append("fund_conservation")
    for row in ledger:
        if abs(row["quantization_residual_usd"]) > row["residual_bound_usd"]:
            errors.append("residual_exceeds_bound:" + row["series_id"])
    summary["conservation_holds"] = not errors
    return {
        "now_ms": now_ms,
        "nav_summary": summary,
        "series_ledger": ledger,
        "next_states": [row["next_state"] for row in ledger],
        "accounting_errors": errors,
    }


# --------------------------------------------------------------------------- component 2: prime-broker breaks


def _position(value: Any) -> BookPosition:
    raw = _record(value, BookPosition)
    cash = raw["cash_usd"]
    return BookPosition(
        venue=_venue(raw["venue"]),
        symbol=_label(raw["symbol"], "symbol"),
        qty=_number(raw["qty"], "qty", places=8),
        mark_px=_number(raw["mark_px"], "mark_px", positive=True, places=8),
        cash_usd=None if cash is None else _number(cash, "cash_usd", places=2),
    )


def _cash(value: Any) -> BookCash:
    raw = _record(value, BookCash)
    return BookCash(
        venue=_venue(raw["venue"]),
        asset=_label(raw["asset"], "asset"),
        balance_usd=_number(raw["balance_usd"], "balance_usd", places=2),
    )


def _keyed(rows: list, key) -> dict:
    out: dict = {}
    for row in rows:
        k = key(row)
        if k in out:
            raise PrimeAdminError("duplicate_book_row")
        out[k] = row
    return out


def _worst(*severities: str) -> str:
    return max(severities, key=_RANK.__getitem__)


def _position_row(key, internal: BookPosition | None, external: BookPosition | None,
                  cfg: PrimeAdminConfig) -> dict:
    venue, symbol = key
    breaks: list[str] = []
    severity = "OK"
    notional = cash_break = _ZERO_USD
    px_diff_bp = None
    if internal is not None and external is None:
        if abs(internal.qty) > cfg.qty_tol:
            breaks.append("MISSING_EXTERNAL")
            severity = "CRIT"
            notional = _q2(_f(abs(internal.qty)) * _f(internal.mark_px))
    elif internal is None and external is not None:
        if abs(external.qty) > cfg.qty_tol:
            breaks.append("MISSING_INTERNAL")
            severity = "CRIT"
            notional = _q2(_f(abs(external.qty)) * _f(external.mark_px))
    else:
        qty_diff = internal.qty - external.qty
        if abs(qty_diff) > cfg.qty_tol:
            breaks.append("QTY_BREAK")
            notional = _q2(_f(abs(qty_diff)) * _f(external.mark_px))
            flipped = (internal.qty > 0) != (external.qty > 0) and internal.qty != 0 and external.qty != 0
            severity = _worst(severity, "CRIT" if flipped or notional >= cfg.crit_notional_usd else "WARN")
        bp = _f(abs(internal.mark_px - external.mark_px)) / _f(external.mark_px) * 10_000
        px_diff_bp = _q(bp, Decimal("0.01"))
        if bp > _f(cfg.px_tol_bp):
            breaks.append("PRICE_BREAK")
            severity = _worst(severity, "WARN")
        if internal.cash_usd is not None and external.cash_usd is not None:
            diff = abs(internal.cash_usd - external.cash_usd)
            if diff > cfg.cash_tol_usd:
                breaks.append("CASH_BREAK")
                cash_break = diff
                severity = _worst(severity, "CRIT" if diff >= cfg.crit_cash_usd else "WARN")
    return {
        "kind": "position",
        "venue": venue,
        "symbol": symbol,
        "status": breaks[0] if breaks else "MATCHED",
        "break_types": breaks or ["MATCHED"],
        "severity": severity,
        "internal_qty": None if internal is None else internal.qty,
        "external_qty": None if external is None else external.qty,
        "internal_mark_px": None if internal is None else internal.mark_px,
        "external_mark_px": None if external is None else external.mark_px,
        "px_diff_bp": px_diff_bp,
        "abs_notional_break_usd": notional,
        "abs_cash_break_usd": cash_break,
    }


def _cash_row(key, internal: BookCash | None, external: BookCash | None, cfg: PrimeAdminConfig) -> dict:
    venue, asset = key
    status, severity, diff = "MATCHED", "OK", _ZERO_USD
    if external is None:
        if abs(internal.balance_usd) > cfg.cash_tol_usd:
            status, severity, diff = "MISSING_EXTERNAL", "CRIT", abs(internal.balance_usd)
    elif internal is None:
        if abs(external.balance_usd) > cfg.cash_tol_usd:
            status, severity, diff = "MISSING_INTERNAL", "CRIT", abs(external.balance_usd)
    else:
        gap = abs(internal.balance_usd - external.balance_usd)
        if gap > cfg.cash_tol_usd:
            status, diff = "CASH_BREAK", gap
            severity = "CRIT" if gap >= cfg.crit_cash_usd else "WARN"
    return {
        "kind": "cash",
        "venue": venue,
        "asset": asset,
        "status": status,
        "break_types": [status],
        "severity": severity,
        "internal_balance_usd": None if internal is None else internal.balance_usd,
        "external_balance_usd": None if external is None else external.balance_usd,
        "abs_notional_break_usd": _ZERO_USD,
        "abs_cash_break_usd": diff,
    }


def reconcile_prime_books(
    internal_pos: Sequence[Any],
    external_pos: Sequence[Any],
    internal_cash: Sequence[Any],
    external_cash: Sequence[Any],
    *,
    now_ms: int,
    cfg: Any = None,
) -> dict:
    """Classify every internal-vs-statement difference; raises ``PrimeAdminError`` on bad input."""
    now_ms = _now_ms(now_ms)
    config = _config(cfg)
    by_pos = lambda p: (p.venue, p.symbol)  # noqa: E731
    by_cash = lambda c: (c.venue, c.asset)  # noqa: E731
    ipos = _keyed([_position(p) for p in _records(internal_pos, "internal_pos")], by_pos)
    epos = _keyed([_position(p) for p in _records(external_pos, "external_pos")], by_pos)
    icash = _keyed([_cash(c) for c in _records(internal_cash, "internal_cash")], by_cash)
    ecash = _keyed([_cash(c) for c in _records(external_cash, "external_cash")], by_cash)
    rows = [_position_row(k, ipos.get(k), epos.get(k), config) for k in sorted(set(ipos) | set(epos))]
    rows += [_cash_row(k, icash.get(k), ecash.get(k), config) for k in sorted(set(icash) | set(ecash))]
    counts = {name: 0 for name in BREAK_TYPES}
    for row in rows:
        for name in row["break_types"]:
            counts[name] += 1
    crit = sum(row["severity"] == "CRIT" for row in rows)
    warn = sum(row["severity"] == "WARN" for row in rows)
    status = "BREAK_CRIT" if crit else "WARN" if warn else "CLEAN"
    venues = sorted({row["venue"] for row in rows})
    return {
        "now_ms": now_ms,
        "recon_status": status,
        "crit_break_count": crit,
        "warn_break_count": warn,
        "row_count": len(rows),
        "break_counts": counts,
        "venues": venues,
        "total_abs_cash_break_usd": sum((row["abs_cash_break_usd"] for row in rows), _ZERO_USD),
        "total_abs_notional_break_usd": sum((row["abs_notional_break_usd"] for row in rows), _ZERO_USD),
        "tolerances": {
            "qty_tol": config.qty_tol, "cash_tol_usd": config.cash_tol_usd, "px_tol_bp": config.px_tol_bp,
            "crit_notional_usd": config.crit_notional_usd, "crit_cash_usd": config.crit_cash_usd,
        },
        "rows": rows,
    }


# --------------------------------------------------------------------------- component 3: sign-off pack


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(_plain(value), "f")
    if isinstance(value, ShareSeriesState):
        return {f.name: _jsonable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if value is None or isinstance(value, (str, bool, int)):
        return value
    raise TypeError("unsupported value")


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _digest(doc: Mapping) -> str:
    body = {k: v for k, v in doc.items() if k != "snapshot_sha256"}
    return sha256(canonical_json(body).encode("utf-8")).hexdigest()


def _utc(now_ms: int) -> str:
    return (_EPOCH + timedelta(milliseconds=now_ms)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def build_prime_admin_snapshot(
    series_states: Sequence[Any],
    gross_return_pct: Any,
    period_days: Any,
    internal_pos: Sequence[Any],
    external_pos: Sequence[Any],
    internal_cash: Sequence[Any],
    external_cash: Sequence[Any],
    now_ms: int,
    cashflows: Sequence[Any] = (),
    cfg: Any = None,
) -> dict:
    """Build the canonical, hashed daily sign-off pack. Input rejections fail closed into HOLD."""
    now_ms = _now_ms(now_ms)
    rejections: list[dict] = []
    config = None
    try:
        config = _config(cfg)
    except PrimeAdminError as exc:
        rejections.append({"stage": "config", "code": exc.code})
    nav = recon = None
    if config is not None:
        try:
            nav = compute_fund_admin_nav(series_states, now_ms=now_ms, period_days=period_days,
                                         gross_return_pct=gross_return_pct, cashflows=cashflows,
                                         crystallize=config.crystallize)
        except PrimeAdminError as exc:
            rejections.append({"stage": "nav", "code": exc.code})
        try:
            recon = reconcile_prime_books(internal_pos, external_pos, internal_cash, external_cash,
                                          now_ms=now_ms, cfg=config)
        except PrimeAdminError as exc:
            rejections.append({"stage": "reconciliation", "code": exc.code})
    errors = list(nav["accounting_errors"]) if nav else []
    ready = (nav is not None and recon is not None and recon["recon_status"] == "CLEAN"
             and not errors and not rejections)
    ledger = []
    if nav:
        for row in nav["series_ledger"]:
            ledger.append({k: v for k, v in row.items() if k != "next_state"})
    doc = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "now_ms": now_ms,
        "as_of_utc": _utc(now_ms),
        "nav_summary": None if nav is None else nav["nav_summary"],
        "series_ledger": ledger,
        "next_series_states": [] if nav is None else nav["next_states"],
        "reconciliation": recon,
        "accounting_errors": errors,
        "rejections": rejections,
        "signoff_verdict": READY if ready else HOLD,
    }
    doc = _jsonable(doc)
    doc["snapshot_sha256"] = _digest(doc)
    return doc


def _dec(text: Any) -> Decimal:
    if type(text) is not str:
        raise ValueError("number")
    value = Decimal(text)
    if not value.is_finite():
        raise ValueError("number")
    return value


def verify_prime_admin_snapshot(doc: Any) -> bool:
    """Check digest, safety flags, conservation identity and verdict consistency."""
    try:
        if not isinstance(doc, Mapping) or doc.get("schema") != SCHEMA:
            return False
        digest = doc.get("snapshot_sha256")
        if type(digest) is not str or not _SHA.fullmatch(digest):
            return False
        if not compare_digest(digest, _digest(doc)):
            return False
        if doc.get("paper_shadow_only") is not True or doc.get("live_order_capable") is not False:
            return False
        nav, recon = doc.get("nav_summary"), doc.get("reconciliation")
        if nav is not None:
            lhs = (_dec(nav["ending_fund_gross_nav_usd"]) - _dec(nav["total_mgmt_fees_usd"])
                   - _dec(nav["total_perf_fees_usd"]) + _dec(nav["total_subscriptions_usd"])
                   - _dec(nav["total_redemptions_usd"]))
            if lhs != _dec(nav["ending_fund_net_nav_usd"]) + _dec(nav["quantization_residual_usd"]):
                return False
            if abs(_dec(nav["quantization_residual_usd"])) > _dec(nav["residual_bound_usd"]):
                return False
        ready = (nav is not None and isinstance(recon, Mapping) and recon.get("recon_status") == "CLEAN"
                 and not doc.get("accounting_errors") and not doc.get("rejections"))
        return doc.get("signoff_verdict") == (READY if ready else HOLD)
    except (ArithmeticError, KeyError, TypeError, ValueError, RecursionError):
        return False


def admin_digest_series(frames: Iterable[Mapping], cfg: Any = None) -> list[int]:
    """One snapshot digest per independent frame, for ``apex.replay_harness.prove_causality``.

    A frame holds ``now_ms`` and the snapshot inputs; a frame that cannot be
    read yields ``0``. Each output depends only on its own frame.
    """
    digests = []
    for frame in frames:
        try:
            doc = build_prime_admin_snapshot(
                frame["series_states"], frame["gross_return_pct"], frame["period_days"],
                frame.get("internal_pos", ()), frame.get("external_pos", ()),
                frame.get("internal_cash", ()), frame.get("external_cash", ()),
                frame["now_ms"], cashflows=frame.get("cashflows", ()), cfg=frame.get("cfg", cfg),
            )
        except (PrimeAdminError, KeyError, TypeError, AttributeError):
            digests.append(0)
        else:
            digests.append(int(doc["snapshot_sha256"], 16))
    return digests


# --------------------------------------------------------------------------- offline sample + CLI

SAMPLE_NOW_MS = 1_800_000_000_000


def offline_sample(now_ms: int = SAMPLE_NOW_MS) -> dict:
    """Deterministic, viewer-safe sample inputs (opaque labels only)."""
    states = [
        ShareSeriesState("series_founder", "founder", Decimal("10000"), Decimal("1000"), Decimal("1000"),
                         Decimal("0"), Decimal("10")),
        ShareSeriesState("series_inst_1_15", "inst", Decimal("25000"), Decimal("1050"), Decimal("1100"),
                         Decimal("1"), Decimal("15"), Decimal("5")),
        ShareSeriesState("series_std_2_20", "std", Decimal("8000"), Decimal("980"), Decimal("1000"),
                         Decimal("2"), Decimal("20")),
    ]
    flows = [
        SeriesCashflow("series_inst_1_15", "subscription", Decimal("250000.00"), now_ms - 3_600_000),
        SeriesCashflow("series_std_2_20", "redemption", Decimal("100000.00"), now_ms - 3_600_000),
    ]
    positions = [
        BookPosition("hyperliquid", "BTC-PERP", Decimal("1.25"), Decimal("97000")),
        BookPosition("binance", "ETH", Decimal("40"), Decimal("3500")),
        BookPosition("deribit", "BTC-27DEC26-100000-C", Decimal("-5"), Decimal("4200"), Decimal("21000.00")),
        BookPosition("custody_cold", "BTC", Decimal("12"), Decimal("97000")),
    ]
    cash = [
        BookCash("hyperliquid", "USDC", Decimal("1500000.00")),
        BookCash("okx", "USDT", Decimal("250000.00")),
        BookCash("intafaced", "USDC", Decimal("0.00")),
    ]
    return {
        "series_states": states, "gross_return_pct": Decimal("2.5"), "period_days": Decimal("30"),
        "internal_pos": positions, "external_pos": list(positions),
        "internal_cash": cash, "external_cash": list(cash), "now_ms": now_ms, "cashflows": flows,
    }


def write_json_atomic(path: Path, doc: Mapping) -> None:
    """Write via a same-directory temp file, flush + fsync, then os.replace."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = (json.dumps(doc, sort_keys=True, indent=2, ensure_ascii=True, allow_nan=False) + "\n").encode("utf-8")
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m apex.fund.prime_admin_suite",
                                     description="Offline fund-admin NAV + prime-broker reconciliation sample.")
    parser.add_argument("--offline-sample", action="store_true", required=True,
                        help="build the deterministic offline sample (the only mode; no network)")
    parser.add_argument("--out", required=True, help="output JSON path, e.g. state/prime_admin.json")
    parser.add_argument("--now-ms", type=int, default=SAMPLE_NOW_MS)
    args = parser.parse_args(argv)
    out = Path(args.out)
    if out.suffix != ".json":
        parser.error("--out must be a .json file")
    sample = offline_sample(_now_ms(args.now_ms))
    doc = build_prime_admin_snapshot(**sample)
    if not verify_prime_admin_snapshot(doc):
        print("prime_admin: snapshot failed self-verification", file=sys.stderr)
        return 2
    write_json_atomic(out, doc)
    print(f"prime_admin {doc['signoff_verdict']} recon={doc['reconciliation']['recon_status']} "
          f"sha256={doc['snapshot_sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
