"""Institutional Fund Administration, HWM Multi-LP Share-Class NAV & Crypto Tax-Lot Engine.

Why
---
Institutional hedge-fund and family-office operations require exact, auditable,
floating-point-free accounting across three core back-office functions:

1. Multi-LP Share-Class NAV & High-Water-Mark (HWM) Fee Accounting (`FundAdminLedger`):
   Uses institutional series-of-shares accounting so LPs subscribing on different
   dates (including during drawdowns or mid-period gains) receive independent
   share series, fair High-Water-Mark protection, pro-rata ACT/365 management
   fee accrual, hard-hurdle performance fee accrual strictly above
   ``max(HWM, hurdle)``, fee crystallization on period close or redemption, and
   exact balance-sheet conservation
   (``sum(LP_net_capital) + accrued_fees == Gross_Fund_NAV``).
2. Deterministic Crypto Tax-Lot Cost-Basis & Income Ledger (`TaxLotEngine`):
   Tracks exact acquisition dates, quantities, unit cost bases, capitalized
   entry/exit fees, ``FIFO`` / ``LIFO`` / ``HIFO`` / ``AVG_COST`` lot relief,
   short-term (``<= 365`` days) vs. long-term (``> 365`` days) realized gains,
   unrealized mark-to-market (MTM) gain/loss, funding & rebate ordinary income,
   and exact quantity/cost-basis conservation.
3. Formula-Injection-Safe Institutional CSV Export (`safe_csv_cell`, `export_safe_csv`):
   Neutralizes CWE-1236 / Audit L-06 spreadsheet formula injection on any cell
   (data or header) starting with ``=``, ``+``, ``-``, ``@``, ``\\t``, or ``\\r``
   (as well as newline/leading-space smuggled trigger prefixes) by prefixing ``'``.

Design & safety boundaries
--------------------------
- Pure Python stdlib (`decimal`, `csv`, `io`, `dataclasses`, `datetime`).
- Zero binary float arithmetic in accounting state (`Decimal`, 28-digit
  `ROUND_HALF_EVEN` context).
- Zero network I/O, zero disk writes by default, zero order/signing paths.
- Strictly JSON-safe dictionary outputs (`json.dumps(..., allow_nan=False)` safe).
- Formal math specification: `docs/pending/FUND_ADMIN_ACCOUNTING_SPEC.md`.
"""
from __future__ import annotations

from contextlib import contextmanager
import csv
import io
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple, Union

DecimalLike = Union[Decimal, int, str, float]
DateLike = Union[date, datetime, str]

_WORK_PREC = 28
_ZERO = Decimal("0")
_ONE = Decimal("1")
_HUNDRED = Decimal("100.00")
_CENT = Decimal("0.01")
_INTERNAL_QUANT = Decimal("0.000000000001")  # 1e-12 USD/share fixed-point scale (exact +/- up to $10^14 AUM)
_FULL_REDEEM_EPS = Decimal("0.000000001")  # 1e-9 USD tolerance for serialized full-redeem amounts

SUPPORTED_TAX_METHODS: Tuple[str, ...] = ("FIFO", "LIFO", "HIFO", "AVG_COST")
CSV_FORMULA_PREFIXES: Tuple[str, ...] = ("=", "+", "-", "@", "\t", "\r")
_CSV_DANGER_SET = frozenset(CSV_FORMULA_PREFIXES)
_FULL_REDEEM_TOKENS = frozenset({"full", "all"})


# --------------------------------------------------------------------------- Exact Decimal & date helpers
def _to_decimal(val: Any, name: str = "value") -> Decimal:
    """Convert numeric input to a strictly finite Decimal without binary float drift."""
    if isinstance(val, bool) or val is None:
        raise ValueError(f"{name} must be a finite numeric value, got {val!r}")
    if isinstance(val, Decimal):
        if not val.is_finite():
            raise ValueError(f"{name} must be finite, got {val!r}")
        return val
    if isinstance(val, int):
        return Decimal(val)
    if isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"{name} must be finite, got {val!r}")
        return Decimal(str(val))
    if isinstance(val, str):
        text = val.strip()
        if not text:
            raise ValueError(f"{name} cannot be empty")
        try:
            dec = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"invalid decimal for {name}: {val!r}") from exc
        if not dec.is_finite():
            raise ValueError(f"{name} must be finite, got {val!r}")
        return dec
    raise TypeError(f"{name} must be Decimal, int, float, or numeric str, got {type(val).__name__}")


def _parse_date(val: DateLike, name: str = "date") -> date:
    """Parse a UTC accounting date from `date`, `datetime`, or ISO-8601 `str`."""
    if isinstance(val, datetime):
        if val.tzinfo is not None:
            return val.astimezone(timezone.utc).date()
        return val.date()
    if isinstance(val, date):
        return val
    if isinstance(val, str):
        text = val.strip()
        if not text:
            raise ValueError(f"{name} cannot be empty")
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            try:
                return date.fromisoformat(text)
            except ValueError as exc:
                raise ValueError(f"invalid ISO date for {name}: {val!r}") from exc
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"invalid ISO date/datetime for {name}: {val!r}") from exc
        if dt.tzinfo is not None:
            return dt.astimezone(timezone.utc).date()
        return dt.date()
    raise TypeError(f"{name} must be date, datetime, or ISO str, got {type(val).__name__}")


def _fmt_dec(val: Decimal, *, min_dp: int = 2, max_dp: int = 8) -> str:
    """Format a finite Decimal as fixed-point string with clean trailing-zero trimming.

    Never emits scientific notation or `-0.00`. Exact cent values render with
    2 decimal places; sub-cent accruals preserve up to `max_dp` places so
    multi-LP conservation remains well inside `$0.01`.
    """
    if not val.is_finite():
        raise ValueError(f"cannot serialize non-finite Decimal: {val!r}")
    quant = Decimal(10) ** (-max_dp)
    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.rounding = ROUND_HALF_EVEN
        q = val.quantize(quant, rounding=ROUND_HALF_EVEN)
    if q == _ZERO:
        q = _ZERO
    text = f"{q:f}"
    if max_dp == 0:
        return text
    if "." not in text:
        if min_dp > 0:
            return text + "." + ("0" * min_dp)
        return text
    whole, frac = text.split(".", 1)
    frac = frac.rstrip("0")
    if len(frac) < min_dp:
        frac = frac + ("0" * (min_dp - len(frac)))
    if not frac:
        return whole
    return f"{whole}.{frac}"


def _q_internal(val: Decimal) -> Decimal:
    """Quantize internal monetary/share ledger postings to 1e-12 (picodollar scale).

    Keeping stored balances on a 12-decimal-place fixed grid inside a 28-digit
    Decimal context guarantees that all balance-sheet additions and subtractions
    are algebraically exact (0 ULP residual) up to $10^14 AUM.
    """
    with localcontext() as ctx:
        ctx.prec = _WORK_PREC
        ctx.rounding = ROUND_HALF_EVEN
        q = val.quantize(_INTERNAL_QUANT, rounding=ROUND_HALF_EVEN)
    return _ZERO if q == _ZERO else q


def _normalize_id(raw: Any, name: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return raw.strip()


def _normalize_asset(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("asset must be a non-empty string")
    return raw.strip().upper()


# --------------------------------------------------------------------------- CSV Formula-Injection Defense (Audit L-06)
def safe_csv_cell(val: Any) -> str:
    """Neutralize spreadsheet formula injection (CWE-1236 / Audit L-06) in a single CSV cell.

    Any cell whose string representation begins with ``=``, ``+``, ``-``, ``@``,
    ``\\t``, or ``\\r`` (or begins with ``\\n`` / whitespace directly preceding
    one of those formula triggers) is prefixed with a literal single quote ``'``.

    Non-finite numeric values (`NaN`, `±Inf`) raise `ValueError`.
    Already-prefixed strings starting with ``'`` are returned unchanged (idempotent).
    """
    if val is None:
        return ""
    if isinstance(val, Decimal):
        if not val.is_finite():
            raise ValueError(f"non-finite Decimal cannot be exported to CSV: {val!r}")
        text = f"{val:f}"
    elif isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"non-finite float cannot be exported to CSV: {val!r}")
        text = str(val)
    elif isinstance(val, (date, datetime)):
        text = val.isoformat()
    else:
        text = str(val)

    if not text:
        return ""

    first = text[0]
    if first in _CSV_DANGER_SET or first == "\n":
        return "'" + text

    stripped = text.lstrip(" \n\f\v")
    if stripped and stripped[0] in _CSV_DANGER_SET:
        return "'" + text

    return text


def export_safe_csv(rows: Iterable[Mapping[str, Any]], fieldnames: Sequence[str]) -> str:
    """Serialize tabular records to an in-memory formula-injection-safe CSV string.

    Sanitizes both header cells and all row cells via `safe_csv_cell`.
    Performs zero disk I/O and uses deterministic LF (`\\n`) line endings.
    """
    if isinstance(fieldnames, (str, bytes)):
        raise TypeError("fieldnames must be a sequence of column names, not a string")
    cols = list(fieldnames)
    if not cols:
        raise ValueError("fieldnames must contain at least one column")

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow([safe_csv_cell(col) for col in cols])

    for idx, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise TypeError(f"row {idx} must be a mapping, got {type(row).__name__}")
        writer.writerow([safe_csv_cell(row.get(col, "")) for col in cols])

    return buf.getvalue()


# --------------------------------------------------------------------------- Subsystem 1: Multi-LP Share-Class NAV & HWM Engine
@dataclass(frozen=True)
class ShareClassTerms:
    """Immutable institutional share-class fee and subscription terms."""

    mgmt_fee_ann: Decimal = Decimal("0.02")
    perf_fee_pct: Decimal = Decimal("0.20")
    hurdle_ann: Decimal = Decimal("0.00")
    min_subscription_usd: Decimal = Decimal("10000.00")
    class_name: str = "Class A"
    day_count_basis: int = 365
    initial_nav_per_share: Decimal = _HUNDRED

    def __post_init__(self) -> None:
        mgmt = _to_decimal(self.mgmt_fee_ann, "mgmt_fee_ann")
        perf = _to_decimal(self.perf_fee_pct, "perf_fee_pct")
        hurdle = _to_decimal(self.hurdle_ann, "hurdle_ann")
        min_sub = _to_decimal(self.min_subscription_usd, "min_subscription_usd")
        init_nav = _to_decimal(self.initial_nav_per_share, "initial_nav_per_share")
        cname = _normalize_id(self.class_name, "class_name")

        if not (_ZERO <= mgmt < _ONE):
            raise ValueError(f"mgmt_fee_ann must be in [0, 1), got {mgmt}")
        if not (_ZERO <= perf < _ONE):
            raise ValueError(f"perf_fee_pct must be in [0, 1), got {perf}")
        if not (_ZERO <= hurdle < Decimal("10")):
            raise ValueError(f"hurdle_ann must be in [0, 10), got {hurdle}")
        if min_sub < _ZERO:
            raise ValueError(f"min_subscription_usd must be >= 0, got {min_sub}")
        if isinstance(self.day_count_basis, bool) or not isinstance(self.day_count_basis, int) or self.day_count_basis <= 0:
            raise ValueError(f"day_count_basis must be a positive integer, got {self.day_count_basis!r}")
        if init_nav <= _ZERO:
            raise ValueError(f"initial_nav_per_share must be > 0, got {init_nav}")

        object.__setattr__(self, "mgmt_fee_ann", mgmt)
        object.__setattr__(self, "perf_fee_pct", perf)
        object.__setattr__(self, "hurdle_ann", hurdle)
        object.__setattr__(self, "min_subscription_usd", min_sub)
        object.__setattr__(self, "class_name", cname)
        object.__setattr__(self, "initial_nav_per_share", init_nav)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "class_name": self.class_name,
            "mgmt_fee_ann": _fmt_dec(self.mgmt_fee_ann, min_dp=4, max_dp=8),
            "perf_fee_pct": _fmt_dec(self.perf_fee_pct, min_dp=4, max_dp=8),
            "hurdle_ann": _fmt_dec(self.hurdle_ann, min_dp=4, max_dp=8),
            "min_subscription_usd": _fmt_dec(self.min_subscription_usd, min_dp=2, max_dp=8),
            "day_count_basis": self.day_count_basis,
            "initial_nav_per_share": _fmt_dec(self.initial_nav_per_share, min_dp=2, max_dp=8),
        }


@dataclass
class ShareSeries:
    """Independent LP share series minted at subscription par with its own HWM and hurdle clock."""

    series_id: str
    lp_id: str
    issue_date: date
    shares: Decimal
    original_subscription_usd: Decimal
    gross_capital: Decimal
    hwm_per_share: Decimal
    period_start_nav_per_share: Decimal
    period_start_date: date
    last_mgmt_accrual_date: date
    accrued_mgmt_fee: Decimal = _ZERO
    accrued_perf_fee: Decimal = _ZERO
    crystallized_mgmt_fees: Decimal = _ZERO
    crystallized_perf_fees: Decimal = _ZERO
    closed: bool = False
    close_date: Optional[date] = None

    @property
    def accrued_fees(self) -> Decimal:
        return self.accrued_mgmt_fee + self.accrued_perf_fee

    @property
    def net_capital(self) -> Decimal:
        return self.gross_capital - self.accrued_mgmt_fee - self.accrued_perf_fee

    @property
    def gross_nav_per_share(self) -> Decimal:
        if self.shares <= _ZERO:
            return _ZERO
        with localcontext() as ctx:
            ctx.prec = _WORK_PREC
            ctx.rounding = ROUND_HALF_EVEN
            return self.gross_capital / self.shares

    @property
    def net_nav_per_share(self) -> Decimal:
        if self.shares <= _ZERO:
            return _ZERO
        with localcontext() as ctx:
            ctx.prec = _WORK_PREC
            ctx.rounding = ROUND_HALF_EVEN
            return self.net_capital / self.shares

    def hurdle_nav_per_share(self, as_of: date, terms: ShareClassTerms) -> Decimal:
        dt_days = max(0, (as_of - self.period_start_date).days)
        with localcontext() as ctx:
            ctx.prec = _WORK_PREC
            ctx.rounding = ROUND_HALF_EVEN
            factor = _ONE + (terms.hurdle_ann * Decimal(dt_days) / Decimal(terms.day_count_basis))
            return self.period_start_nav_per_share * factor

    def threshold_per_share(self, as_of: date, terms: ShareClassTerms) -> Decimal:
        return max(self.hwm_per_share, self.hurdle_nav_per_share(as_of, terms))

    def to_dict(self, *, as_of: Optional[date] = None, terms: Optional[ShareClassTerms] = None) -> Dict[str, Any]:
        eval_date = as_of or self.last_mgmt_accrual_date
        out: Dict[str, Any] = {
            "series_id": self.series_id,
            "lp_id": self.lp_id,
            "issue_date": self.issue_date.isoformat(),
            "closed": self.closed,
            "close_date": self.close_date.isoformat() if self.close_date is not None else None,
            "shares": _fmt_dec(self.shares, min_dp=2, max_dp=8),
            "original_subscription_usd": _fmt_dec(self.original_subscription_usd, min_dp=2, max_dp=8),
            "gross_capital_usd": _fmt_dec(self.gross_capital, min_dp=2, max_dp=8),
            "accrued_mgmt_fee_usd": _fmt_dec(self.accrued_mgmt_fee, min_dp=2, max_dp=8),
            "accrued_perf_fee_usd": _fmt_dec(self.accrued_perf_fee, min_dp=2, max_dp=8),
            "accrued_fees_usd": _fmt_dec(self.accrued_fees, min_dp=2, max_dp=8),
            "net_capital_usd": _fmt_dec(self.net_capital, min_dp=2, max_dp=8),
            "gross_nav_per_share": _fmt_dec(self.gross_nav_per_share, min_dp=2, max_dp=8),
            "net_nav_per_share": _fmt_dec(self.net_nav_per_share, min_dp=2, max_dp=8),
            "hwm_per_share": _fmt_dec(self.hwm_per_share, min_dp=2, max_dp=8),
            "period_start_nav_per_share": _fmt_dec(self.period_start_nav_per_share, min_dp=2, max_dp=8),
            "period_start_date": self.period_start_date.isoformat(),
            "last_mgmt_accrual_date": self.last_mgmt_accrual_date.isoformat(),
            "crystallized_mgmt_fees_usd": _fmt_dec(self.crystallized_mgmt_fees, min_dp=2, max_dp=8),
            "crystallized_perf_fees_usd": _fmt_dec(self.crystallized_perf_fees, min_dp=2, max_dp=8),
        }
        if terms is not None:
            hurdle_ps = self.hurdle_nav_per_share(eval_date, terms)
            threshold_ps = max(self.hwm_per_share, hurdle_ps)
            out["hurdle_nav_per_share"] = _fmt_dec(hurdle_ps, min_dp=2, max_dp=8)
            out["perf_threshold_per_share"] = _fmt_dec(threshold_ps, min_dp=2, max_dp=8)
        return out


@dataclass
class InvestorAccount:
    """Aggregated LP capital account across all share series owned by an investor."""

    lp_id: str
    name: str = ""
    series: List[ShareSeries] = field(default_factory=list)
    total_subscribed_usd: Decimal = _ZERO
    total_redeemed_usd: Decimal = _ZERO
    total_crystallized_mgmt_fees_usd: Decimal = _ZERO
    total_crystallized_perf_fees_usd: Decimal = _ZERO

    def __post_init__(self) -> None:
        self.lp_id = _normalize_id(self.lp_id, "lp_id")
        self.name = (self.name or "").strip() or self.lp_id
        self.total_subscribed_usd = _to_decimal(self.total_subscribed_usd, "total_subscribed_usd")
        self.total_redeemed_usd = _to_decimal(self.total_redeemed_usd, "total_redeemed_usd")
        self.total_crystallized_mgmt_fees_usd = _to_decimal(
            self.total_crystallized_mgmt_fees_usd, "total_crystallized_mgmt_fees_usd"
        )
        self.total_crystallized_perf_fees_usd = _to_decimal(
            self.total_crystallized_perf_fees_usd, "total_crystallized_perf_fees_usd"
        )

    @property
    def active_series(self) -> List[ShareSeries]:
        return [s for s in self.series if not s.closed and s.shares > _ZERO]

    @property
    def total_shares(self) -> Decimal:
        return sum((s.shares for s in self.active_series), _ZERO)

    @property
    def gross_capital(self) -> Decimal:
        return sum((s.gross_capital for s in self.active_series), _ZERO)

    @property
    def accrued_mgmt_fee(self) -> Decimal:
        return sum((s.accrued_mgmt_fee for s in self.active_series), _ZERO)

    @property
    def accrued_perf_fee(self) -> Decimal:
        return sum((s.accrued_perf_fee for s in self.active_series), _ZERO)

    @property
    def accrued_fees(self) -> Decimal:
        return self.accrued_mgmt_fee + self.accrued_perf_fee

    @property
    def net_capital(self) -> Decimal:
        return self.gross_capital - self.accrued_mgmt_fee - self.accrued_perf_fee

    @property
    def crystallized_fees(self) -> Decimal:
        return self.total_crystallized_mgmt_fees_usd + self.total_crystallized_perf_fees_usd

    @property
    def net_pnl(self) -> Decimal:
        return self.net_capital + self.total_redeemed_usd - self.total_subscribed_usd

    def to_dict(
        self,
        *,
        total_fund_net_capital: Optional[Decimal] = None,
        as_of: Optional[date] = None,
        terms: Optional[ShareClassTerms] = None,
    ) -> Dict[str, Any]:
        with localcontext() as ctx:
            ctx.prec = _WORK_PREC
            ctx.rounding = ROUND_HALF_EVEN
            net_ret = (
                self.net_pnl / self.total_subscribed_usd
                if self.total_subscribed_usd > _ZERO
                else _ZERO
            )
            ownership = (
                self.net_capital / total_fund_net_capital
                if total_fund_net_capital is not None and total_fund_net_capital > _ZERO
                else _ZERO
            )
        return {
            "lp_id": self.lp_id,
            "name": self.name,
            "active_series_count": len(self.active_series),
            "total_shares": _fmt_dec(self.total_shares, min_dp=2, max_dp=8),
            "total_subscribed_usd": _fmt_dec(self.total_subscribed_usd, min_dp=2, max_dp=8),
            "total_redeemed_usd": _fmt_dec(self.total_redeemed_usd, min_dp=2, max_dp=8),
            "gross_capital_usd": _fmt_dec(self.gross_capital, min_dp=2, max_dp=8),
            "accrued_mgmt_fee_usd": _fmt_dec(self.accrued_mgmt_fee, min_dp=2, max_dp=8),
            "accrued_perf_fee_usd": _fmt_dec(self.accrued_perf_fee, min_dp=2, max_dp=8),
            "accrued_fees_usd": _fmt_dec(self.accrued_fees, min_dp=2, max_dp=8),
            "net_capital_usd": _fmt_dec(self.net_capital, min_dp=2, max_dp=8),
            "crystallized_mgmt_fees_usd": _fmt_dec(self.total_crystallized_mgmt_fees_usd, min_dp=2, max_dp=8),
            "crystallized_perf_fees_usd": _fmt_dec(self.total_crystallized_perf_fees_usd, min_dp=2, max_dp=8),
            "crystallized_fees_usd": _fmt_dec(self.crystallized_fees, min_dp=2, max_dp=8),
            "net_pnl_usd": _fmt_dec(self.net_pnl, min_dp=2, max_dp=8),
            "net_return_pct": _fmt_dec(net_ret, min_dp=4, max_dp=8),
            "ownership_pct": _fmt_dec(ownership, min_dp=4, max_dp=8),
            "series": [s.to_dict(as_of=as_of, terms=terms) for s in self.series],
        }


class FundAdminLedger:
    """Deterministic multi-LP series-of-shares NAV & High-Water-Mark accounting engine."""

    def __init__(
        self,
        terms: Optional[ShareClassTerms] = None,
        *,
        fund_name: str = "APEX Institutional Fund",
    ) -> None:
        self.terms: ShareClassTerms = terms if terms is not None else ShareClassTerms()
        self.fund_name: str = _normalize_id(fund_name, "fund_name")
        self.investors: Dict[str, InvestorAccount] = {}
        self._series_seq: int = 0
        self._last_event_date: Optional[date] = None
        self._gross_fund_nav: Decimal = _ZERO
        self._total_subscriptions_usd: Decimal = _ZERO
        self._total_redemptions_usd: Decimal = _ZERO
        self._total_crystallized_mgmt_fees: Decimal = _ZERO
        self._total_crystallized_perf_fees: Decimal = _ZERO
        self.events: List[Dict[str, Any]] = []
        self._replay_log: List[Tuple[date, str, Dict[str, Any]]] = []

    # ---- Exact Decimal read-only properties ----
    @property
    def last_event_date(self) -> Optional[date]:
        return self._last_event_date

    @property
    def gross_fund_nav(self) -> Decimal:
        return self._gross_fund_nav

    @property
    def total_accrued_mgmt_fees(self) -> Decimal:
        return sum((acct.accrued_mgmt_fee for acct in self.investors.values()), _ZERO)

    @property
    def total_accrued_perf_fees(self) -> Decimal:
        return sum((acct.accrued_perf_fee for acct in self.investors.values()), _ZERO)

    @property
    def total_accrued_fees(self) -> Decimal:
        return self.total_accrued_mgmt_fees + self.total_accrued_perf_fees

    @property
    def total_lp_net_capital(self) -> Decimal:
        return sum((acct.net_capital for acct in self.investors.values()), _ZERO)

    @property
    def total_crystallized_mgmt_fees(self) -> Decimal:
        return self._total_crystallized_mgmt_fees

    @property
    def total_crystallized_perf_fees(self) -> Decimal:
        return self._total_crystallized_perf_fees

    @property
    def total_crystallized_fees(self) -> Decimal:
        return self._total_crystallized_mgmt_fees + self._total_crystallized_perf_fees

    @property
    def conservation_diff(self) -> Decimal:
        """Exact conservation residual: (sum(LP_net_capital) + accrued_fees) - Gross_Fund_NAV."""
        return (self.total_lp_net_capital + self.total_accrued_fees) - self._gross_fund_nav

    # ---- Internal helpers ----
    def _snapshot_state(self) -> Dict[str, Any]:
        """Capture lightweight in-place rollback snapshot for atomic ledger mutations (W2-25)."""
        inv_snaps: Dict[str, Tuple[Any, ...]] = {}
        for lp_id, acct in self.investors.items():
            series_snaps = [
                (
                    s,
                    s.shares,
                    s.gross_capital,
                    s.hwm_per_share,
                    s.period_start_nav_per_share,
                    s.period_start_date,
                    s.last_mgmt_accrual_date,
                    s.accrued_mgmt_fee,
                    s.accrued_perf_fee,
                    s.crystallized_mgmt_fees,
                    s.crystallized_perf_fees,
                    s.closed,
                    s.close_date,
                )
                for s in acct.series
            ]
            inv_snaps[lp_id] = (
                acct,
                acct.name,
                acct.total_subscribed_usd,
                acct.total_redeemed_usd,
                acct.total_crystallized_mgmt_fees_usd,
                acct.total_crystallized_perf_fees_usd,
                series_snaps,
            )
        return {
            "investors": inv_snaps,
            "series_seq": self._series_seq,
            "last_event_date": self._last_event_date,
            "gross_fund_nav": self._gross_fund_nav,
            "total_subscriptions_usd": self._total_subscriptions_usd,
            "total_redemptions_usd": self._total_redemptions_usd,
            "total_crystallized_mgmt_fees": self._total_crystallized_mgmt_fees,
            "total_crystallized_perf_fees": self._total_crystallized_perf_fees,
            "events_len": len(self.events),
            "replay_len": len(self._replay_log),
        }

    def _restore_state(self, snap: Mapping[str, Any]) -> None:
        """Restore ledger state in-place after an aborted mutation so zero side effects leak."""
        saved_inv: Mapping[str, Tuple[Any, ...]] = snap["investors"]
        for lp_id in list(self.investors.keys()):
            if lp_id not in saved_inv:
                del self.investors[lp_id]
        for lp_id, entry in saved_inv.items():
            (
                acct,
                name,
                tot_sub,
                tot_red,
                tot_cm,
                tot_cp,
                series_snaps,
            ) = entry
            self.investors[lp_id] = acct
            acct.name = name
            acct.total_subscribed_usd = tot_sub
            acct.total_redeemed_usd = tot_red
            acct.total_crystallized_mgmt_fees_usd = tot_cm
            acct.total_crystallized_perf_fees_usd = tot_cp
            restored_series: List[ShareSeries] = []
            for (
                s,
                shares,
                gross_capital,
                hwm_ps,
                period_start_nav_ps,
                period_start_date,
                last_mgmt_accrual_date,
                accrued_mgmt_fee,
                accrued_perf_fee,
                cryst_mgmt,
                cryst_perf,
                closed,
                close_date,
            ) in series_snaps:
                s.shares = shares
                s.gross_capital = gross_capital
                s.hwm_per_share = hwm_ps
                s.period_start_nav_per_share = period_start_nav_ps
                s.period_start_date = period_start_date
                s.last_mgmt_accrual_date = last_mgmt_accrual_date
                s.accrued_mgmt_fee = accrued_mgmt_fee
                s.accrued_perf_fee = accrued_perf_fee
                s.crystallized_mgmt_fees = cryst_mgmt
                s.crystallized_perf_fees = cryst_perf
                s.closed = closed
                s.close_date = close_date
                restored_series.append(s)
            acct.series[:] = restored_series

        self._series_seq = snap["series_seq"]
        self._last_event_date = snap["last_event_date"]
        self._gross_fund_nav = snap["gross_fund_nav"]
        self._total_subscriptions_usd = snap["total_subscriptions_usd"]
        self._total_redemptions_usd = snap["total_redemptions_usd"]
        self._total_crystallized_mgmt_fees = snap["total_crystallized_mgmt_fees"]
        self._total_crystallized_perf_fees = snap["total_crystallized_perf_fees"]
        del self.events[snap["events_len"]:]
        del self._replay_log[snap["replay_len"]:]

    @contextmanager
    def _atomic_transaction(self) -> Iterator[None]:
        snap = self._snapshot_state()
        try:
            yield
        except BaseException:
            self._restore_state(snap)
            raise

    def _check_monotonic_date(self, d: date) -> None:
        if self._last_event_date is not None and d < self._last_event_date:
            raise ValueError(
                f"non-monotonic event date {d.isoformat()} precedes last ledger date {self._last_event_date.isoformat()}"
            )

    def _recompute_gross_nav(self) -> None:
        self._gross_fund_nav = sum(
            (s.gross_capital for acct in self.investors.values() for s in acct.active_series),
            _ZERO,
        )

    def _accrue_series_to_date(self, series: ShareSeries, d: date) -> Tuple[Decimal, Decimal]:
        """Accrue management fee (ACT/365) and mark-to-market performance fee on one active series.

        Returns `(mgmt_fee_delta, accrued_perf_fee_after)`.
        Idempotent when called repeatedly on the same date.
        """
        if series.closed or series.shares <= _ZERO:
            return (_ZERO, _ZERO)
        if d < series.last_mgmt_accrual_date:
            raise ValueError(
                f"accrual date {d.isoformat()} precedes series {series.series_id} last accrual "
                f"{series.last_mgmt_accrual_date.isoformat()}"
            )

        with localcontext() as ctx:
            ctx.prec = _WORK_PREC
            ctx.rounding = ROUND_HALF_EVEN

            dt_mgmt = (d - series.last_mgmt_accrual_date).days
            mgmt_delta = _ZERO
            if dt_mgmt > 0 and self.terms.mgmt_fee_ann > _ZERO:
                basis_cap = max(_ZERO, series.gross_capital - series.accrued_mgmt_fee)
                raw_delta = _q_internal(
                    basis_cap
                    * self.terms.mgmt_fee_ann
                    * Decimal(dt_mgmt)
                    / Decimal(self.terms.day_count_basis)
                )
                max_additional = max(_ZERO, series.gross_capital - series.accrued_mgmt_fee)
                mgmt_delta = min(raw_delta, max_additional)
                series.accrued_mgmt_fee = _q_internal(series.accrued_mgmt_fee + mgmt_delta)
            series.last_mgmt_accrual_date = d

            # Pre-performance-fee capital & per-share NAV
            pre_perf_capital = max(_ZERO, series.gross_capital - series.accrued_mgmt_fee)
            pre_perf_nav_ps = pre_perf_capital / series.shares

            # Threshold = max(HWM, period_start_nav * (1 + hurdle_ann * dt_hurdle / day_count_basis))
            threshold_ps = series.threshold_per_share(d, self.terms)
            excess_ps = max(_ZERO, pre_perf_nav_ps - threshold_ps)
            series.accrued_perf_fee = _q_internal(excess_ps * series.shares * self.terms.perf_fee_pct)

            return (mgmt_delta, series.accrued_perf_fee)

    # ---- Public ledger operations ----
    def subscribe(
        self,
        lp_id: str,
        amount_usd: DecimalLike,
        date: DateLike,
        *,
        name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Record a cash subscription by `lp_id`, minting a new par share series."""
        with self._atomic_transaction():
            clean_lp = _normalize_id(lp_id, "lp_id")
            amt = _to_decimal(amount_usd, "amount_usd")
            sub_date = _parse_date(date, "date")
            self._check_monotonic_date(sub_date)

            if amt <= _ZERO:
                raise ValueError(f"subscription amount_usd must be > 0, got {amt}")
            if amt < self.terms.min_subscription_usd:
                raise ValueError(
                    f"subscription {amt} is below minimum {self.terms.min_subscription_usd} "
                    f"for {self.terms.class_name}"
                )

            acct = self.investors.get(clean_lp)
            if acct is None:
                acct = InvestorAccount(lp_id=clean_lp, name=name or clean_lp)
                self.investors[clean_lp] = acct
            elif name is not None and name.strip():
                acct.name = name.strip()

            self._series_seq += 1
            series_id = f"S-{sub_date.strftime('%Y%m%d')}-{self._series_seq:04d}"
            par = self.terms.initial_nav_per_share
            amt = _q_internal(amt)
            with localcontext() as ctx:
                ctx.prec = _WORK_PREC
                ctx.rounding = ROUND_HALF_EVEN
                shares = _q_internal(amt / par)

            series = ShareSeries(
                series_id=series_id,
                lp_id=clean_lp,
                issue_date=sub_date,
                shares=shares,
                original_subscription_usd=amt,
                gross_capital=amt,
                hwm_per_share=par,
                period_start_nav_per_share=par,
                period_start_date=sub_date,
                last_mgmt_accrual_date=sub_date,
            )
            acct.series.append(series)
            acct.total_subscribed_usd += amt
            self._total_subscriptions_usd += amt
            self._last_event_date = sub_date
            self._recompute_gross_nav()

            event: Dict[str, Any] = {
                "event": "subscribe",
                "date": sub_date.isoformat(),
                "lp_id": clean_lp,
                "series_id": series_id,
                "amount_usd": _fmt_dec(amt, min_dp=2, max_dp=8),
                "shares_issued": _fmt_dec(shares, min_dp=2, max_dp=8),
                "issue_nav_per_share": _fmt_dec(par, min_dp=2, max_dp=8),
                "gross_fund_nav_usd": _fmt_dec(self._gross_fund_nav, min_dp=2, max_dp=8),
                "conservation_diff_usd": _fmt_dec(self.conservation_diff, min_dp=2, max_dp=8),
            }
            self.events.append(event)
            self._replay_log.append(
                (
                    sub_date,
                    "subscribe",
                    {"lp_id": clean_lp, "amount_usd": amt, "date": sub_date, "name": name},
                )
            )
            return dict(event)

    def apply_gross_return(self, gross_return_pct: DecimalLike, date: DateLike) -> Dict[str, Any]:
        """Apply a fractional gross portfolio return (e.g. `0.10` for +10%) to all active series
        and atomically re-mark fee accruals as of `date` (W2-26)."""
        with self._atomic_transaction():
            ret = _to_decimal(gross_return_pct, "gross_return_pct")
            ret_date = _parse_date(date, "date")
            self._check_monotonic_date(ret_date)

            if ret < -_ONE:
                raise ValueError(f"gross_return_pct cannot be less than -1 (-100%), got {ret}")

            gross_before = self._gross_fund_nav
            multiplier = _ONE + ret

            with localcontext() as ctx:
                ctx.prec = _WORK_PREC
                ctx.rounding = ROUND_HALF_EVEN
                for acct in self.investors.values():
                    for s in acct.active_series:
                        s.gross_capital = _q_internal(s.gross_capital * multiplier)
                        # Limited-liability clamping so net capital never drops below 0
                        if s.accrued_mgmt_fee > s.gross_capital:
                            s.accrued_mgmt_fee = s.gross_capital
                        # Re-mark management & performance fee accruals as of valuation date (W2-26)
                        self._accrue_series_to_date(s, ret_date)

            self._last_event_date = ret_date
            self._recompute_gross_nav()
            gross_pnl = self._gross_fund_nav - gross_before

            event: Dict[str, Any] = {
                "event": "gross_return",
                "date": ret_date.isoformat(),
                "gross_return_pct": _fmt_dec(ret, min_dp=4, max_dp=8),
                "gross_nav_before_usd": _fmt_dec(gross_before, min_dp=2, max_dp=8),
                "gross_pnl_usd": _fmt_dec(gross_pnl, min_dp=2, max_dp=8),
                "gross_fund_nav_usd": _fmt_dec(self._gross_fund_nav, min_dp=2, max_dp=8),
                "accrued_mgmt_fees_usd": _fmt_dec(self.total_accrued_mgmt_fees, min_dp=2, max_dp=8),
                "accrued_perf_fees_usd": _fmt_dec(self.total_accrued_perf_fees, min_dp=2, max_dp=8),
                "total_accrued_fees_usd": _fmt_dec(self.total_accrued_fees, min_dp=2, max_dp=8),
                "total_lp_net_capital_usd": _fmt_dec(self.total_lp_net_capital, min_dp=2, max_dp=8),
                "conservation_diff_usd": _fmt_dec(self.conservation_diff, min_dp=2, max_dp=8),
            }
            self.events.append(event)
            self._replay_log.append(
                (ret_date, "apply_gross_return", {"gross_return_pct": ret, "date": ret_date})
            )
            return dict(event)

    def accrue_and_crystallize_fees(
        self,
        date: DateLike,
        crystallize: bool = False,
    ) -> Dict[str, Any]:
        """Accrue management & HWM/hurdle performance fees through `date`, optionally crystallizing."""
        with self._atomic_transaction():
            if not isinstance(crystallize, bool):
                raise TypeError(f"crystallize must be bool, got {type(crystallize).__name__}")
            val_date = _parse_date(date, "date")
            self._check_monotonic_date(val_date)

            total_mgmt_delta = _ZERO
            cryst_mgmt_total = _ZERO
            cryst_perf_total = _ZERO

            with localcontext() as ctx:
                ctx.prec = _WORK_PREC
                ctx.rounding = ROUND_HALF_EVEN

                for acct in self.investors.values():
                    for s in acct.active_series:
                        mgmt_delta, _ = self._accrue_series_to_date(s, val_date)
                        total_mgmt_delta += mgmt_delta

                        if crystallize:
                            cm = s.accrued_mgmt_fee
                            cp = s.accrued_perf_fee
                            total_cryst = cm + cp

                            post_net = s.gross_capital - total_cryst
                            post_nav_ps = post_net / s.shares if s.shares > _ZERO else _ZERO

                            # Transfer crystallized fees out of active trading equity to GP payable
                            s.gross_capital = post_net
                            s.crystallized_mgmt_fees += cm
                            s.crystallized_perf_fees += cp
                            s.accrued_mgmt_fee = _ZERO
                            s.accrued_perf_fee = _ZERO

                            acct.total_crystallized_mgmt_fees_usd += cm
                            acct.total_crystallized_perf_fees_usd += cp
                            cryst_mgmt_total += cm
                            cryst_perf_total += cp

                            # HWM ratchets strictly upward; never resets down on a drawdown close
                            if post_nav_ps > s.hwm_per_share:
                                s.hwm_per_share = post_nav_ps

                            # Start new performance/hurdle period from post-crystallization net NAV
                            s.period_start_nav_per_share = post_nav_ps
                            s.period_start_date = val_date

            self._total_crystallized_mgmt_fees += cryst_mgmt_total
            self._total_crystallized_perf_fees += cryst_perf_total
            self._last_event_date = val_date
            self._recompute_gross_nav()

            event: Dict[str, Any] = {
                "event": "crystallize_fees" if crystallize else "accrue_fees",
                "date": val_date.isoformat(),
                "crystallized": crystallize,
                "mgmt_fee_accrued_delta_usd": _fmt_dec(total_mgmt_delta, min_dp=2, max_dp=8),
                "accrued_mgmt_fees_usd": _fmt_dec(self.total_accrued_mgmt_fees, min_dp=2, max_dp=8),
                "accrued_perf_fees_usd": _fmt_dec(self.total_accrued_perf_fees, min_dp=2, max_dp=8),
                "total_accrued_fees_usd": _fmt_dec(self.total_accrued_fees, min_dp=2, max_dp=8),
                "crystallized_mgmt_fees_event_usd": _fmt_dec(cryst_mgmt_total, min_dp=2, max_dp=8),
                "crystallized_perf_fees_event_usd": _fmt_dec(cryst_perf_total, min_dp=2, max_dp=8),
                "crystallized_fees_event_usd": _fmt_dec(cryst_mgmt_total + cryst_perf_total, min_dp=2, max_dp=8),
                "gross_fund_nav_usd": _fmt_dec(self._gross_fund_nav, min_dp=2, max_dp=8),
                "total_lp_net_capital_usd": _fmt_dec(self.total_lp_net_capital, min_dp=2, max_dp=8),
                "conservation_diff_usd": _fmt_dec(self.conservation_diff, min_dp=2, max_dp=8),
            }
            self.events.append(event)
            self._replay_log.append(
                (val_date, "accrue_and_crystallize_fees", {"date": val_date, "crystallize": crystallize})
            )
            return dict(event)

    def redeem(
        self,
        lp_id: str,
        amount_usd_or_full: Union[DecimalLike, str, None],
        date: DateLike,
    ) -> Dict[str, Any]:
        """Redeem net USD amount (or `"FULL"` / `None`) for `lp_id`, crystallizing pro-rata fees.

        Strictly atomic (W2-25): any validation or insufficient-capital failure leaves zero
        mutations on series fee accruals, accrual dates, ledger dates, or event history.
        """
        with self._atomic_transaction():
            clean_lp = _normalize_id(lp_id, "lp_id")
            if clean_lp not in self.investors:
                raise ValueError(f"unknown investor lp_id: {clean_lp!r}")

            red_date = _parse_date(date, "date")
            self._check_monotonic_date(red_date)

            acct = self.investors[clean_lp]
            active = acct.active_series
            if not active:
                raise ValueError(f"investor {clean_lp!r} has no active shares to redeem")

            is_full = False
            requested_usd: Optional[Decimal] = None
            if amount_usd_or_full is None:
                is_full = True
            elif isinstance(amount_usd_or_full, str) and amount_usd_or_full.strip().lower() in _FULL_REDEEM_TOKENS:
                is_full = True
            else:
                requested_usd = _to_decimal(amount_usd_or_full, "amount_usd_or_full")
                if requested_usd <= _ZERO:
                    raise ValueError(f"redemption amount must be > 0 or 'FULL', got {requested_usd}")

            # Accrue fees on the redeeming LP's active series through red_date (rolled back on any error)
            for s in active:
                self._accrue_series_to_date(s, red_date)

            available_net = acct.net_capital
            if available_net <= _ZERO:
                raise ValueError(f"investor {clean_lp!r} has zero net capital available to redeem")

            if is_full:
                target_net = available_net
            else:
                assert requested_usd is not None
                if requested_usd > available_net + _FULL_REDEEM_EPS:
                    raise ValueError(
                        f"requested redemption {requested_usd} exceeds investor {clean_lp!r} "
                        f"available net capital {available_net}"
                    )
                if abs(requested_usd - available_net) <= _FULL_REDEEM_EPS:
                    is_full = True
                    target_net = available_net
                else:
                    target_net = requested_usd

            remaining_net = target_net
            payout_total = _ZERO
            cryst_mgmt_total = _ZERO
            cryst_perf_total = _ZERO
            shares_cancelled_total = _ZERO
            series_slices: List[Dict[str, Any]] = []

            with localcontext() as ctx:
                ctx.prec = _WORK_PREC
                ctx.rounding = ROUND_HALF_EVEN

                for s in active:
                    if remaining_net <= _ZERO:
                        break
                    s_net = s.net_capital
                    if s_net <= _ZERO:
                        if is_full:
                            cm = s.accrued_mgmt_fee
                            cp = s.accrued_perf_fee
                            shares_cancelled_total += s.shares
                            s.crystallized_mgmt_fees += cm
                            s.crystallized_perf_fees += cp
                            cryst_mgmt_total += cm
                            cryst_perf_total += cp
                            s.shares = _ZERO
                            s.gross_capital = _ZERO
                            s.accrued_mgmt_fee = _ZERO
                            s.accrued_perf_fee = _ZERO
                            s.closed = True
                            s.close_date = red_date
                        continue

                    if is_full or remaining_net >= s_net - _FULL_REDEEM_EPS:
                        # Full exit of series s
                        take_net = s_net
                        take_shares = s.shares
                        cm = s.accrued_mgmt_fee
                        cp = s.accrued_perf_fee
                        take_gross = s.gross_capital

                        s.shares = _ZERO
                        s.gross_capital = _ZERO
                        s.accrued_mgmt_fee = _ZERO
                        s.accrued_perf_fee = _ZERO
                        s.crystallized_mgmt_fees += cm
                        s.crystallized_perf_fees += cp
                        s.closed = True
                        s.close_date = red_date
                        remaining_net = max(_ZERO, remaining_net - take_net)
                    else:
                        # Partial pro-rata exit of series s (preserves per-share NAV & HWM identically)
                        take_net = _q_internal(remaining_net)
                        frac = take_net / s_net
                        take_shares = _q_internal(s.shares * frac)
                        cm = _q_internal(s.accrued_mgmt_fee * frac)
                        cp = _q_internal(s.accrued_perf_fee * frac)
                        take_gross = take_net + cm + cp

                        s.shares -= take_shares
                        s.gross_capital -= take_gross
                        s.accrued_mgmt_fee -= cm
                        s.accrued_perf_fee -= cp
                        s.crystallized_mgmt_fees += cm
                        s.crystallized_perf_fees += cp
                        remaining_net = _ZERO

                    payout_total += take_net
                    cryst_mgmt_total += cm
                    cryst_perf_total += cp
                    shares_cancelled_total += take_shares
                    series_slices.append(
                        {
                            "series_id": s.series_id,
                            "net_payout_usd": _fmt_dec(take_net, min_dp=2, max_dp=8),
                            "gross_capital_exited_usd": _fmt_dec(take_gross, min_dp=2, max_dp=8),
                            "shares_redeemed": _fmt_dec(take_shares, min_dp=2, max_dp=8),
                            "crystallized_mgmt_fee_usd": _fmt_dec(cm, min_dp=2, max_dp=8),
                            "crystallized_perf_fee_usd": _fmt_dec(cp, min_dp=2, max_dp=8),
                            "series_closed": s.closed,
                        }
                    )

            acct.total_redeemed_usd += payout_total
            acct.total_crystallized_mgmt_fees_usd += cryst_mgmt_total
            acct.total_crystallized_perf_fees_usd += cryst_perf_total
            self._total_redemptions_usd += payout_total
            self._total_crystallized_mgmt_fees += cryst_mgmt_total
            self._total_crystallized_perf_fees += cryst_perf_total
            self._last_event_date = red_date
            self._recompute_gross_nav()

            event: Dict[str, Any] = {
                "event": "redeem",
                "date": red_date.isoformat(),
                "lp_id": clean_lp,
                "full_redemption": is_full,
                "net_payout_usd": _fmt_dec(payout_total, min_dp=2, max_dp=8),
                "crystallized_mgmt_fee_usd": _fmt_dec(cryst_mgmt_total, min_dp=2, max_dp=8),
                "crystallized_perf_fee_usd": _fmt_dec(cryst_perf_total, min_dp=2, max_dp=8),
                "total_crystallized_fee_usd": _fmt_dec(cryst_mgmt_total + cryst_perf_total, min_dp=2, max_dp=8),
                "shares_redeemed": _fmt_dec(shares_cancelled_total, min_dp=2, max_dp=8),
                "remaining_lp_net_capital_usd": _fmt_dec(acct.net_capital, min_dp=2, max_dp=8),
                "gross_fund_nav_usd": _fmt_dec(self._gross_fund_nav, min_dp=2, max_dp=8),
                "conservation_diff_usd": _fmt_dec(self.conservation_diff, min_dp=2, max_dp=8),
                "series_slices": series_slices,
            }
            self.events.append(event)
            self._replay_log.append(
                (
                    red_date,
                    "redeem",
                    {
                        "lp_id": clean_lp,
                        "amount_usd_or_full": "FULL" if is_full else target_net,
                        "date": red_date,
                    },
                )
            )
            return dict(event)

    def lp_statements(self, *, as_of: Optional[DateLike] = None) -> Dict[str, Any]:
        """Return a read-only, strictly JSON-safe institutional LP capital statement package.

        When `as_of` precedes `last_event_date`, causally replays the recorded event log up
        to `as_of` on a fresh instance so future subscriptions/events never leak (W2-27).
        """
        eval_date = _parse_date(as_of, "as_of") if as_of is not None else self._last_event_date
        if eval_date is not None and self._last_event_date is not None and eval_date < self._last_event_date:
            if not self._replay_log:
                raise ValueError(
                    f"cannot compute historical lp_statements as of {eval_date.isoformat()} "
                    f"(precedes last ledger date {self._last_event_date.isoformat()}) "
                    f"without replayable event history"
                )
            replay = FundAdminLedger(terms=self.terms, fund_name=self.fund_name)
            for ev_date, op, kwargs in self._replay_log:
                if ev_date <= eval_date:
                    getattr(replay, op)(**kwargs)
            return replay.lp_statements(as_of=eval_date)
        total_net = self.total_lp_net_capital
        total_acc_mgmt = self.total_accrued_mgmt_fees
        total_acc_perf = self.total_accrued_perf_fees
        total_acc_fees = total_acc_mgmt + total_acc_perf
        gross_nav = self._gross_fund_nav
        exact_diff = (total_net + total_acc_fees) - gross_nav

        investors_map: Dict[str, Dict[str, Any]] = {}
        statements_list: List[Dict[str, Any]] = []
        active_lp_count = 0
        active_series_count = 0

        for lp_id in sorted(self.investors):
            acct = self.investors[lp_id]
            active_cnt = len(acct.active_series)
            if active_cnt > 0:
                active_lp_count += 1
                active_series_count += active_cnt
            stmt = acct.to_dict(
                total_fund_net_capital=total_net,
                as_of=eval_date,
                terms=self.terms,
            )
            investors_map[lp_id] = stmt
            statements_list.append(stmt)

        # Verify serialized USD strings also satisfy strict penny conservation
        serialized_sum_lp = sum((Decimal(s["net_capital_usd"]) for s in statements_list), _ZERO)
        serialized_fees = Decimal(_fmt_dec(total_acc_fees, min_dp=2, max_dp=8))
        serialized_gross = Decimal(_fmt_dec(gross_nav, min_dp=2, max_dp=8))
        serialized_diff = (serialized_sum_lp + serialized_fees) - serialized_gross

        return {
            "fund_name": self.fund_name,
            "as_of": eval_date.isoformat() if eval_date is not None else None,
            "share_class": self.terms.to_dict(),
            "fund_summary": {
                "gross_fund_nav_usd": _fmt_dec(gross_nav, min_dp=2, max_dp=8),
                "total_lp_net_capital_usd": _fmt_dec(total_net, min_dp=2, max_dp=8),
                "total_accrued_mgmt_fees_usd": _fmt_dec(total_acc_mgmt, min_dp=2, max_dp=8),
                "total_accrued_perf_fees_usd": _fmt_dec(total_acc_perf, min_dp=2, max_dp=8),
                "total_accrued_fees_usd": _fmt_dec(total_acc_fees, min_dp=2, max_dp=8),
                "total_crystallized_mgmt_fees_usd": _fmt_dec(self._total_crystallized_mgmt_fees, min_dp=2, max_dp=8),
                "total_crystallized_perf_fees_usd": _fmt_dec(self._total_crystallized_perf_fees, min_dp=2, max_dp=8),
                "total_crystallized_fees_usd": _fmt_dec(self.total_crystallized_fees, min_dp=2, max_dp=8),
                "total_subscriptions_usd": _fmt_dec(self._total_subscriptions_usd, min_dp=2, max_dp=8),
                "total_redemptions_usd": _fmt_dec(self._total_redemptions_usd, min_dp=2, max_dp=8),
                "conservation_diff_usd": _fmt_dec(exact_diff, min_dp=2, max_dp=8),
                "serialized_conservation_diff_usd": _fmt_dec(serialized_diff, min_dp=2, max_dp=8),
                "conservation_ok": abs(exact_diff) <= _CENT and abs(serialized_diff) <= _CENT,
                "active_lp_count": active_lp_count,
                "active_series_count": active_series_count,
            },
            "investors": investors_map,
            "statements": statements_list,
        }

    def export_statements_csv(self, *, as_of: Optional[DateLike] = None) -> str:
        """Export LP capital statements as a formula-injection-safe CSV string (in-memory)."""
        pkg = self.lp_statements(as_of=as_of)
        fieldnames = [
            "lp_id",
            "name",
            "total_subscribed_usd",
            "total_redeemed_usd",
            "gross_capital_usd",
            "accrued_mgmt_fee_usd",
            "accrued_perf_fee_usd",
            "accrued_fees_usd",
            "net_capital_usd",
            "crystallized_mgmt_fees_usd",
            "crystallized_perf_fees_usd",
            "net_pnl_usd",
            "net_return_pct",
            "ownership_pct",
            "total_shares",
        ]
        return export_safe_csv(pkg["statements"], fieldnames)


# --------------------------------------------------------------------------- Subsystem 2: Deterministic Crypto Tax-Lot Engine
@dataclass
class TaxLot:
    """Single acquisition tax lot with exact capitalized entry fee and remaining basis."""

    lot_id: str
    asset: str
    acquisition_date: date
    acquisition_seq: int
    original_qty: Decimal
    remaining_qty: Decimal
    unit_price_usd: Decimal
    entry_fee_usd: Decimal
    original_cost_basis_usd: Decimal
    remaining_cost_basis_usd: Decimal
    note: str = ""

    @property
    def unit_cost_basis_usd(self) -> Decimal:
        with localcontext() as ctx:
            ctx.prec = _WORK_PREC
            ctx.rounding = ROUND_HALF_EVEN
            if self.remaining_qty > _ZERO:
                return self.remaining_cost_basis_usd / self.remaining_qty
            if self.original_qty > _ZERO:
                return self.original_cost_basis_usd / self.original_qty
            return _ZERO

    def to_dict(self) -> Dict[str, Any]:
        return {
            "lot_id": self.lot_id,
            "asset": self.asset,
            "acquisition_date": self.acquisition_date.isoformat(),
            "acquisition_seq": self.acquisition_seq,
            "original_qty": _fmt_dec(self.original_qty, min_dp=0, max_dp=8),
            "remaining_qty": _fmt_dec(self.remaining_qty, min_dp=0, max_dp=8),
            "unit_price_usd": _fmt_dec(self.unit_price_usd, min_dp=2, max_dp=8),
            "entry_fee_usd": _fmt_dec(self.entry_fee_usd, min_dp=2, max_dp=8),
            "original_cost_basis_usd": _fmt_dec(self.original_cost_basis_usd, min_dp=2, max_dp=8),
            "remaining_cost_basis_usd": _fmt_dec(self.remaining_cost_basis_usd, min_dp=2, max_dp=8),
            "unit_cost_basis_usd": _fmt_dec(self.unit_cost_basis_usd, min_dp=2, max_dp=8),
            "note": self.note,
        }


@dataclass(frozen=True)
class RealizedDisposal:
    """Matched lot disposal slice with exact holding period, ST/LT class, and realized gain."""

    disposal_id: str
    asset: str
    lot_id: str
    method: str
    acquisition_date: date
    disposal_date: date
    holding_days: int
    term: str  # "short_term" (<= 365d) | "long_term" (> 365d)
    qty: Decimal
    unit_proceeds_price_usd: Decimal
    proceeds_gross_usd: Decimal
    exit_fee_usd: Decimal
    proceeds_net_usd: Decimal
    cost_basis_usd: Decimal
    realized_gain_usd: Decimal
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "disposal_id": self.disposal_id,
            "asset": self.asset,
            "lot_id": self.lot_id,
            "method": self.method,
            "acquisition_date": self.acquisition_date.isoformat(),
            "disposal_date": self.disposal_date.isoformat(),
            "holding_days": self.holding_days,
            "term": self.term,
            "qty": _fmt_dec(self.qty, min_dp=0, max_dp=8),
            "unit_proceeds_price_usd": _fmt_dec(self.unit_proceeds_price_usd, min_dp=2, max_dp=8),
            "proceeds_gross_usd": _fmt_dec(self.proceeds_gross_usd, min_dp=2, max_dp=8),
            "exit_fee_usd": _fmt_dec(self.exit_fee_usd, min_dp=2, max_dp=8),
            "proceeds_net_usd": _fmt_dec(self.proceeds_net_usd, min_dp=2, max_dp=8),
            "cost_basis_usd": _fmt_dec(self.cost_basis_usd, min_dp=2, max_dp=8),
            "realized_gain_usd": _fmt_dec(self.realized_gain_usd, min_dp=2, max_dp=8),
            "note": self.note,
        }


@dataclass(frozen=True)
class IncomeLedgerEntry:
    """Ordinary income / carry entry (perpetual funding payment or maker rebate)."""

    entry_id: str
    kind: str  # "funding" | "rebate"
    asset: str
    date: date
    amount_usd: Decimal
    venue: str = ""
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "kind": self.kind,
            "asset": self.asset,
            "date": self.date.isoformat(),
            "amount_usd": _fmt_dec(self.amount_usd, min_dp=2, max_dp=8),
            "venue": self.venue,
            "note": self.note,
        }


class TaxLotEngine:
    """Deterministic crypto tax-lot cost-basis, ST/LT gain, MTM & carry income engine."""

    def __init__(self, method: str = "HIFO") -> None:
        if not isinstance(method, str):
            raise TypeError(f"method must be str, got {type(method).__name__}")
        norm = method.strip().upper()
        if norm not in SUPPORTED_TAX_METHODS:
            raise ValueError(f"unsupported tax-lot method {method!r}; expected one of {SUPPORTED_TAX_METHODS}")
        self.method: str = norm
        self._lot_seq: int = 0
        self._disposal_seq: int = 0
        self._income_seq: int = 0
        self._lots: Dict[str, List[TaxLot]] = {}
        self._disposals: List[RealizedDisposal] = []
        self._income_entries: List[IncomeLedgerEntry] = []
        self._bought_qty_by_asset: Dict[str, Decimal] = {}
        self._sold_qty_by_asset: Dict[str, Decimal] = {}
        self._bought_basis_by_asset: Dict[str, Decimal] = {}
        self._disposed_basis_by_asset: Dict[str, Decimal] = {}

    def record_buy(
        self,
        asset: str,
        qty: DecimalLike,
        price_usd: DecimalLike,
        date: DateLike,
        fee_usd: DecimalLike = _ZERO,
        *,
        note: str = "",
    ) -> Dict[str, Any]:
        """Record an acquisition lot with capitalized entry fee."""
        sym = _normalize_asset(asset)
        q = _to_decimal(qty, "qty")
        px = _to_decimal(price_usd, "price_usd")
        fee = _to_decimal(fee_usd, "fee_usd")
        acq_date = _parse_date(date, "date")

        if q <= _ZERO:
            raise ValueError(f"buy qty must be > 0, got {q}")
        if px < _ZERO:
            raise ValueError(f"buy price_usd must be >= 0, got {px}")
        if fee < _ZERO:
            raise ValueError(f"buy fee_usd must be >= 0, got {fee}")

        with localcontext() as ctx:
            ctx.prec = _WORK_PREC
            ctx.rounding = ROUND_HALF_EVEN
            total_basis = _q_internal((q * px) + fee)

        self._lot_seq += 1
        lot = TaxLot(
            lot_id=f"LOT-{self._lot_seq:06d}",
            asset=sym,
            acquisition_date=acq_date,
            acquisition_seq=self._lot_seq,
            original_qty=q,
            remaining_qty=q,
            unit_price_usd=px,
            entry_fee_usd=fee,
            original_cost_basis_usd=total_basis,
            remaining_cost_basis_usd=total_basis,
            note=str(note or "").strip(),
        )
        self._lots.setdefault(sym, []).append(lot)
        self._bought_qty_by_asset[sym] = self._bought_qty_by_asset.get(sym, _ZERO) + q
        self._bought_basis_by_asset[sym] = self._bought_basis_by_asset.get(sym, _ZERO) + total_basis
        return lot.to_dict()

    def record_sell(
        self,
        asset: str,
        qty: DecimalLike,
        price_usd: DecimalLike,
        date: DateLike,
        fee_usd: DecimalLike = _ZERO,
        *,
        note: str = "",
    ) -> Dict[str, Any]:
        """Dispose of `qty` units of `asset` using the configured cost-basis method."""
        sym = _normalize_asset(asset)
        q = _to_decimal(qty, "qty")
        px = _to_decimal(price_usd, "price_usd")
        fee = _to_decimal(fee_usd, "fee_usd")
        sell_date = _parse_date(date, "date")
        clean_note = str(note or "").strip()

        if q <= _ZERO:
            raise ValueError(f"sell qty must be > 0, got {q}")
        if px < _ZERO:
            raise ValueError(f"sell price_usd must be >= 0, got {px}")
        if fee < _ZERO:
            raise ValueError(f"sell fee_usd must be >= 0, got {fee}")

        eligible = [
            lot
            for lot in self._lots.get(sym, ())
            if lot.remaining_qty > _ZERO and lot.acquisition_date <= sell_date
        ]
        avail_qty = sum((lot.remaining_qty for lot in eligible), _ZERO)
        if avail_qty < q:
            raise ValueError(
                f"insufficient causal open quantity for {sym} on {sell_date.isoformat()}: "
                f"requested {q}, available {avail_qty}"
            )

        if self.method == "FIFO":
            ordered = sorted(eligible, key=lambda l: (l.acquisition_date, l.acquisition_seq))
        elif self.method == "LIFO":
            ordered = sorted(eligible, key=lambda l: (l.acquisition_date, l.acquisition_seq), reverse=True)
        elif self.method == "HIFO":
            ordered = sorted(eligible, key=lambda l: (-l.unit_cost_basis_usd, l.acquisition_date, l.acquisition_seq))
        else:  # AVG_COST: FIFO quantity relief for ST/LT classification, pool weighted-average unit basis
            ordered = sorted(eligible, key=lambda l: (l.acquisition_date, l.acquisition_seq))

        created: List[RealizedDisposal] = []
        remaining_to_sell = q
        allocated_exit_fee = _ZERO

        with localcontext() as ctx:
            ctx.prec = _WORK_PREC
            ctx.rounding = ROUND_HALF_EVEN

            if self.method == "AVG_COST":
                pool_qty = avail_qty
                pool_basis = sum((lot.remaining_cost_basis_usd for lot in ordered), _ZERO)
                avg_unit_cost = pool_basis / pool_qty
                total_disposed_basis = (
                    pool_basis if q == pool_qty else _q_internal(pool_basis * (q / pool_qty))
                )
                allocated_basis = _ZERO

                for lot in ordered:
                    if remaining_to_sell <= _ZERO:
                        break
                    take_qty = min(remaining_to_sell, lot.remaining_qty)
                    remaining_to_sell -= take_qty
                    is_last_slice = remaining_to_sell == _ZERO

                    if is_last_slice:
                        slice_basis = total_disposed_basis - allocated_basis
                        slice_exit_fee = fee - allocated_exit_fee
                    else:
                        slice_basis = _q_internal(take_qty * avg_unit_cost)
                        slice_exit_fee = _q_internal(fee * (take_qty / q))
                    allocated_basis += slice_basis
                    allocated_exit_fee += slice_exit_fee

                    lot.remaining_qty -= take_qty
                    holding_days = (sell_date - lot.acquisition_date).days
                    term = "short_term" if holding_days <= 365 else "long_term"
                    gross_proc = _q_internal(take_qty * px)
                    net_proc = gross_proc - slice_exit_fee
                    gain = net_proc - slice_basis

                    self._disposal_seq += 1
                    rec = RealizedDisposal(
                        disposal_id=f"DISP-{self._disposal_seq:06d}",
                        asset=sym,
                        lot_id=lot.lot_id,
                        method=self.method,
                        acquisition_date=lot.acquisition_date,
                        disposal_date=sell_date,
                        holding_days=holding_days,
                        term=term,
                        qty=take_qty,
                        unit_proceeds_price_usd=px,
                        proceeds_gross_usd=gross_proc,
                        exit_fee_usd=slice_exit_fee,
                        proceeds_net_usd=net_proc,
                        cost_basis_usd=slice_basis,
                        realized_gain_usd=gain,
                        note=clean_note,
                    )
                    created.append(rec)

                # Re-basis remaining eligible lots so pool cost basis is conserved identically
                rem_pool_basis = pool_basis - total_disposed_basis
                rem_lots = [lot for lot in ordered if lot.remaining_qty > _ZERO]
                for lot in ordered:
                    if lot.remaining_qty == _ZERO:
                        lot.remaining_cost_basis_usd = _ZERO
                assigned_rem = _ZERO
                for idx, lot in enumerate(rem_lots):
                    if idx == len(rem_lots) - 1:
                        lot.remaining_cost_basis_usd = rem_pool_basis - assigned_rem
                    else:
                        b = _q_internal(lot.remaining_qty * avg_unit_cost)
                        lot.remaining_cost_basis_usd = b
                        assigned_rem += b
            else:
                for lot in ordered:
                    if remaining_to_sell <= _ZERO:
                        break
                    take_qty = min(remaining_to_sell, lot.remaining_qty)
                    remaining_to_sell -= take_qty
                    is_last_slice = remaining_to_sell == _ZERO

                    if take_qty == lot.remaining_qty:
                        slice_basis = lot.remaining_cost_basis_usd
                        lot.remaining_qty = _ZERO
                        lot.remaining_cost_basis_usd = _ZERO
                    else:
                        slice_basis = _q_internal(lot.remaining_cost_basis_usd * (take_qty / lot.remaining_qty))
                        lot.remaining_qty -= take_qty
                        lot.remaining_cost_basis_usd -= slice_basis

                    if is_last_slice:
                        slice_exit_fee = fee - allocated_exit_fee
                    else:
                        slice_exit_fee = _q_internal(fee * (take_qty / q))
                    allocated_exit_fee += slice_exit_fee

                    holding_days = (sell_date - lot.acquisition_date).days
                    term = "short_term" if holding_days <= 365 else "long_term"
                    gross_proc = _q_internal(take_qty * px)
                    net_proc = gross_proc - slice_exit_fee
                    gain = net_proc - slice_basis

                    self._disposal_seq += 1
                    rec = RealizedDisposal(
                        disposal_id=f"DISP-{self._disposal_seq:06d}",
                        asset=sym,
                        lot_id=lot.lot_id,
                        method=self.method,
                        acquisition_date=lot.acquisition_date,
                        disposal_date=sell_date,
                        holding_days=holding_days,
                        term=term,
                        qty=take_qty,
                        unit_proceeds_price_usd=px,
                        proceeds_gross_usd=gross_proc,
                        exit_fee_usd=slice_exit_fee,
                        proceeds_net_usd=net_proc,
                        cost_basis_usd=slice_basis,
                        realized_gain_usd=gain,
                        note=clean_note,
                    )
                    created.append(rec)

        self._disposals.extend(created)
        self._sold_qty_by_asset[sym] = self._sold_qty_by_asset.get(sym, _ZERO) + q
        disposed_basis_total = sum((r.cost_basis_usd for r in created), _ZERO)
        self._disposed_basis_by_asset[sym] = self._disposed_basis_by_asset.get(sym, _ZERO) + disposed_basis_total

        st_gain = sum((r.realized_gain_usd for r in created if r.term == "short_term"), _ZERO)
        lt_gain = sum((r.realized_gain_usd for r in created if r.term == "long_term"), _ZERO)
        tot_gross = sum((r.proceeds_gross_usd for r in created), _ZERO)
        tot_net = sum((r.proceeds_net_usd for r in created), _ZERO)

        return {
            "asset": sym,
            "method": self.method,
            "disposal_date": sell_date.isoformat(),
            "qty_sold": _fmt_dec(q, min_dp=0, max_dp=8),
            "unit_price_usd": _fmt_dec(px, min_dp=2, max_dp=8),
            "proceeds_gross_usd": _fmt_dec(tot_gross, min_dp=2, max_dp=8),
            "exit_fee_usd": _fmt_dec(fee, min_dp=2, max_dp=8),
            "proceeds_net_usd": _fmt_dec(tot_net, min_dp=2, max_dp=8),
            "cost_basis_disposed_usd": _fmt_dec(disposed_basis_total, min_dp=2, max_dp=8),
            "realized_short_term_gain_usd": _fmt_dec(st_gain, min_dp=2, max_dp=8),
            "realized_long_term_gain_usd": _fmt_dec(lt_gain, min_dp=2, max_dp=8),
            "realized_total_gain_usd": _fmt_dec(st_gain + lt_gain, min_dp=2, max_dp=8),
            "matched_slices": [r.to_dict() for r in created],
        }

    def record_funding(
        self,
        asset: str,
        amount_usd: DecimalLike,
        date: DateLike,
        *,
        venue: str = "",
        note: str = "",
    ) -> Dict[str, Any]:
        """Record a perpetual funding settlement (> 0 received income, < 0 paid expense)."""
        sym = _normalize_asset(asset)
        amt = _to_decimal(amount_usd, "amount_usd")
        d = _parse_date(date, "date")
        self._income_seq += 1
        entry = IncomeLedgerEntry(
            entry_id=f"INC-{self._income_seq:06d}",
            kind="funding",
            asset=sym,
            date=d,
            amount_usd=amt,
            venue=str(venue or "").strip(),
            note=str(note or "").strip(),
        )
        self._income_entries.append(entry)
        return entry.to_dict()

    def record_rebate(
        self,
        asset: str,
        amount_usd: DecimalLike,
        date: DateLike,
        *,
        venue: str = "",
        note: str = "",
    ) -> Dict[str, Any]:
        """Record a maker/fee rebate (>= 0 ordinary income)."""
        sym = _normalize_asset(asset)
        amt = _to_decimal(amount_usd, "amount_usd")
        if amt < _ZERO:
            raise ValueError(f"rebate amount_usd must be >= 0, got {amt}")
        d = _parse_date(date, "date")
        self._income_seq += 1
        entry = IncomeLedgerEntry(
            entry_id=f"INC-{self._income_seq:06d}",
            kind="rebate",
            asset=sym,
            date=d,
            amount_usd=amt,
            venue=str(venue or "").strip(),
            note=str(note or "").strip(),
        )
        self._income_entries.append(entry)
        return entry.to_dict()

    def open_lots(self, asset: Optional[str] = None) -> List[Dict[str, Any]]:
        """Return all remaining open tax lots as JSON-safe dicts."""
        assets = [_normalize_asset(asset)] if asset is not None else sorted(self._lots)
        out: List[Dict[str, Any]] = []
        for sym in assets:
            for lot in self._lots.get(sym, ()):
                if lot.remaining_qty > _ZERO:
                    out.append(lot.to_dict())
        return out

    def realized_disposals(self, asset: Optional[str] = None) -> List[Dict[str, Any]]:
        """Return all realized lot disposals as JSON-safe dicts."""
        sym = _normalize_asset(asset) if asset is not None else None
        return [
            r.to_dict()
            for r in self._disposals
            if sym is None or r.asset == sym
        ]

    def unrealized_mtm(
        self,
        mark_prices: Mapping[str, DecimalLike],
        *,
        as_of: Optional[DateLike] = None,
    ) -> Dict[str, Any]:
        """Compute unrealized mark-to-market gain/loss across all open lots."""
        if not isinstance(mark_prices, Mapping):
            raise TypeError("mark_prices must be a mapping of asset -> price_usd")
        norm_prices: Dict[str, Decimal] = {}
        for raw_sym, raw_px in mark_prices.items():
            sym = _normalize_asset(raw_sym)
            px = _to_decimal(raw_px, f"mark_prices[{sym!r}]")
            if px < _ZERO:
                raise ValueError(f"mark price for {sym} must be >= 0, got {px}")
            norm_prices[sym] = px

        eval_date = _parse_date(as_of, "as_of") if as_of is not None else None

        total_mv = _ZERO
        total_basis = _ZERO
        total_st = _ZERO
        total_lt = _ZERO
        unpriced: List[str] = []
        by_asset: Dict[str, Dict[str, Any]] = {}
        lot_rows: List[Dict[str, Any]] = []

        with localcontext() as ctx:
            ctx.prec = _WORK_PREC
            ctx.rounding = ROUND_HALF_EVEN

            for sym in sorted(self._lots):
                active = [lot for lot in self._lots[sym] if lot.remaining_qty > _ZERO]
                if not active:
                    continue
                if sym not in norm_prices:
                    unpriced.append(sym)
                    continue
                mark_px = norm_prices[sym]
                a_qty = _ZERO
                a_mv = _ZERO
                a_basis = _ZERO
                a_st = _ZERO
                a_lt = _ZERO

                for lot in active:
                    mv = lot.remaining_qty * mark_px
                    ugain = mv - lot.remaining_cost_basis_usd
                    a_qty += lot.remaining_qty
                    a_mv += mv
                    a_basis += lot.remaining_cost_basis_usd

                    term: Optional[str] = None
                    holding_days: Optional[int] = None
                    if eval_date is not None:
                        holding_days = (eval_date - lot.acquisition_date).days
                        if holding_days < 0:
                            raise ValueError(
                                f"as_of date {eval_date.isoformat()} precedes lot {lot.lot_id} "
                                f"acquisition_date {lot.acquisition_date.isoformat()}"
                            )
                        term = "short_term" if holding_days <= 365 else "long_term"
                        if term == "short_term":
                            a_st += ugain
                        else:
                            a_lt += ugain

                    lot_rows.append(
                        {
                            "lot_id": lot.lot_id,
                            "asset": sym,
                            "acquisition_date": lot.acquisition_date.isoformat(),
                            "remaining_qty": _fmt_dec(lot.remaining_qty, min_dp=0, max_dp=8),
                            "mark_price_usd": _fmt_dec(mark_px, min_dp=2, max_dp=8),
                            "cost_basis_usd": _fmt_dec(lot.remaining_cost_basis_usd, min_dp=2, max_dp=8),
                            "market_value_usd": _fmt_dec(mv, min_dp=2, max_dp=8),
                            "unrealized_gain_usd": _fmt_dec(ugain, min_dp=2, max_dp=8),
                            "holding_days": holding_days,
                            "term": term,
                        }
                    )

                total_mv += a_mv
                total_basis += a_basis
                total_st += a_st
                total_lt += a_lt
                by_asset[sym] = {
                    "qty": _fmt_dec(a_qty, min_dp=0, max_dp=8),
                    "mark_price_usd": _fmt_dec(mark_px, min_dp=2, max_dp=8),
                    "cost_basis_usd": _fmt_dec(a_basis, min_dp=2, max_dp=8),
                    "market_value_usd": _fmt_dec(a_mv, min_dp=2, max_dp=8),
                    "unrealized_gain_usd": _fmt_dec(a_mv - a_basis, min_dp=2, max_dp=8),
                    "unrealized_short_term_usd": _fmt_dec(a_st, min_dp=2, max_dp=8) if eval_date is not None else None,
                    "unrealized_long_term_usd": _fmt_dec(a_lt, min_dp=2, max_dp=8) if eval_date is not None else None,
                }

        return {
            "as_of": eval_date.isoformat() if eval_date is not None else None,
            "market_value_usd": _fmt_dec(total_mv, min_dp=2, max_dp=8),
            "cost_basis_usd": _fmt_dec(total_basis, min_dp=2, max_dp=8),
            "unrealized_gain_usd": _fmt_dec(total_mv - total_basis, min_dp=2, max_dp=8),
            "unrealized_short_term_usd": _fmt_dec(total_st, min_dp=2, max_dp=8) if eval_date is not None else None,
            "unrealized_long_term_usd": _fmt_dec(total_lt, min_dp=2, max_dp=8) if eval_date is not None else None,
            "unpriced_assets": unpriced,
            "by_asset": by_asset,
            "lots": lot_rows,
        }

    def tax_summary(
        self,
        *,
        mark_prices: Optional[Mapping[str, DecimalLike]] = None,
        as_of: Optional[DateLike] = None,
    ) -> Dict[str, Any]:
        """Return a complete, strictly JSON-safe tax summary, income ledger & conservation report."""
        st_total = _ZERO
        lt_total = _ZERO
        gross_proc_total = _ZERO
        exit_fee_total = _ZERO
        net_proc_total = _ZERO
        basis_disp_total = _ZERO
        by_asset_realized: Dict[str, Dict[str, Decimal]] = {}

        for r in self._disposals:
            bucket = by_asset_realized.setdefault(
                r.asset,
                {
                    "st": _ZERO,
                    "lt": _ZERO,
                    "gross": _ZERO,
                    "exit_fee": _ZERO,
                    "net": _ZERO,
                    "basis": _ZERO,
                    "qty_sold": _ZERO,
                },
            )
            if r.term == "short_term":
                st_total += r.realized_gain_usd
                bucket["st"] += r.realized_gain_usd
            else:
                lt_total += r.realized_gain_usd
                bucket["lt"] += r.realized_gain_usd
            gross_proc_total += r.proceeds_gross_usd
            exit_fee_total += r.exit_fee_usd
            net_proc_total += r.proceeds_net_usd
            basis_disp_total += r.cost_basis_usd
            bucket["gross"] += r.proceeds_gross_usd
            bucket["exit_fee"] += r.exit_fee_usd
            bucket["net"] += r.proceeds_net_usd
            bucket["basis"] += r.cost_basis_usd
            bucket["qty_sold"] += r.qty

        funding_recv = _ZERO
        funding_paid = _ZERO
        rebate_total = _ZERO
        for entry in self._income_entries:
            if entry.kind == "funding":
                if entry.amount_usd >= _ZERO:
                    funding_recv += entry.amount_usd
                else:
                    funding_paid += -entry.amount_usd
            elif entry.kind == "rebate":
                rebate_total += entry.amount_usd
        net_funding = funding_recv - funding_paid
        total_ordinary = net_funding + rebate_total

        # Exact quantity and cost-basis conservation check per asset
        conservation_by_asset: Dict[str, Dict[str, Any]] = {}
        qty_conserved = True
        basis_conserved = True
        all_assets = sorted(set(self._bought_qty_by_asset) | set(self._sold_qty_by_asset))
        for sym in all_assets:
            bought_q = self._bought_qty_by_asset.get(sym, _ZERO)
            sold_q = self._sold_qty_by_asset.get(sym, _ZERO)
            open_q = sum((l.remaining_qty for l in self._lots.get(sym, ()) if l.remaining_qty > _ZERO), _ZERO)
            q_diff = bought_q - sold_q - open_q

            bought_b = self._bought_basis_by_asset.get(sym, _ZERO)
            disp_b = self._disposed_basis_by_asset.get(sym, _ZERO)
            open_b = sum(
                (l.remaining_cost_basis_usd for l in self._lots.get(sym, ()) if l.remaining_qty > _ZERO),
                _ZERO,
            )
            b_diff = bought_b - disp_b - open_b

            if q_diff != _ZERO:
                qty_conserved = False
            if b_diff != _ZERO:
                basis_conserved = False

            conservation_by_asset[sym] = {
                "bought_qty": _fmt_dec(bought_q, min_dp=0, max_dp=8),
                "sold_qty": _fmt_dec(sold_q, min_dp=0, max_dp=8),
                "open_qty": _fmt_dec(open_q, min_dp=0, max_dp=8),
                "qty_diff": _fmt_dec(q_diff, min_dp=0, max_dp=8),
                "bought_basis_usd": _fmt_dec(bought_b, min_dp=2, max_dp=8),
                "disposed_basis_usd": _fmt_dec(disp_b, min_dp=2, max_dp=8),
                "open_basis_usd": _fmt_dec(open_b, min_dp=2, max_dp=8),
                "basis_diff_usd": _fmt_dec(b_diff, min_dp=2, max_dp=8),
            }

        unrealized = (
            self.unrealized_mtm(mark_prices, as_of=as_of)
            if mark_prices is not None
            else None
        )

        return {
            "method": self.method,
            "realized": {
                "short_term_gain_usd": _fmt_dec(st_total, min_dp=2, max_dp=8),
                "long_term_gain_usd": _fmt_dec(lt_total, min_dp=2, max_dp=8),
                "total_realized_gain_usd": _fmt_dec(st_total + lt_total, min_dp=2, max_dp=8),
                "total_proceeds_gross_usd": _fmt_dec(gross_proc_total, min_dp=2, max_dp=8),
                "total_exit_fees_usd": _fmt_dec(exit_fee_total, min_dp=2, max_dp=8),
                "total_proceeds_net_usd": _fmt_dec(net_proc_total, min_dp=2, max_dp=8),
                "total_cost_basis_disposed_usd": _fmt_dec(basis_disp_total, min_dp=2, max_dp=8),
                "disposal_count": len(self._disposals),
                "by_asset": {
                    sym: {
                        "qty_sold": _fmt_dec(b["qty_sold"], min_dp=0, max_dp=8),
                        "short_term_gain_usd": _fmt_dec(b["st"], min_dp=2, max_dp=8),
                        "long_term_gain_usd": _fmt_dec(b["lt"], min_dp=2, max_dp=8),
                        "total_realized_gain_usd": _fmt_dec(b["st"] + b["lt"], min_dp=2, max_dp=8),
                        "proceeds_gross_usd": _fmt_dec(b["gross"], min_dp=2, max_dp=8),
                        "exit_fees_usd": _fmt_dec(b["exit_fee"], min_dp=2, max_dp=8),
                        "proceeds_net_usd": _fmt_dec(b["net"], min_dp=2, max_dp=8),
                        "cost_basis_disposed_usd": _fmt_dec(b["basis"], min_dp=2, max_dp=8),
                    }
                    for sym, b in sorted(by_asset_realized.items())
                },
                "disposals": [r.to_dict() for r in self._disposals],
            },
            "income_ledger": {
                "funding_received_usd": _fmt_dec(funding_recv, min_dp=2, max_dp=8),
                "funding_paid_usd": _fmt_dec(funding_paid, min_dp=2, max_dp=8),
                "net_funding_usd": _fmt_dec(net_funding, min_dp=2, max_dp=8),
                "rebate_income_usd": _fmt_dec(rebate_total, min_dp=2, max_dp=8),
                "total_ordinary_income_usd": _fmt_dec(total_ordinary, min_dp=2, max_dp=8),
                "entry_count": len(self._income_entries),
                "entries": [e.to_dict() for e in self._income_entries],
            },
            "open_lots": self.open_lots(),
            "unrealized": unrealized,
            "conservation": {
                "qty_conserved": qty_conserved,
                "basis_conserved": basis_conserved,
                "by_asset": conservation_by_asset,
            },
        }

    def export_disposals_csv(self) -> str:
        """Export realized tax disposals as a formula-injection-safe CSV string (in-memory)."""
        fieldnames = [
            "disposal_id",
            "asset",
            "lot_id",
            "method",
            "acquisition_date",
            "disposal_date",
            "holding_days",
            "term",
            "qty",
            "unit_proceeds_price_usd",
            "proceeds_gross_usd",
            "exit_fee_usd",
            "proceeds_net_usd",
            "cost_basis_usd",
            "realized_gain_usd",
            "note",
        ]
        return export_safe_csv(self.realized_disposals(), fieldnames)

    def export_open_lots_csv(self) -> str:
        """Export open tax lots as a formula-injection-safe CSV string (in-memory)."""
        fieldnames = [
            "lot_id",
            "asset",
            "acquisition_date",
            "original_qty",
            "remaining_qty",
            "unit_price_usd",
            "entry_fee_usd",
            "original_cost_basis_usd",
            "remaining_cost_basis_usd",
            "unit_cost_basis_usd",
            "note",
        ]
        return export_safe_csv(self.open_lots(), fieldnames)


__all__ = [
    "CSV_FORMULA_PREFIXES",
    "FundAdminLedger",
    "IncomeLedgerEntry",
    "InvestorAccount",
    "RealizedDisposal",
    "SUPPORTED_TAX_METHODS",
    "ShareClassTerms",
    "ShareSeries",
    "TaxLot",
    "TaxLotEngine",
    "export_safe_csv",
    "safe_csv_cell",
]
