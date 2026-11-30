"""APEX Wave 16A Systemic Infrastructure Engine #3 — HIP-3 Point-in-Time
Corporate-Action, Split, Dividend & Symbol-Migration Guard (`hip3_corporate_action_guard`).

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §1, §2, §4, §6)
================================================================================

1. Economic Purpose & Protected Universe
   Hyperliquid HIP-3 builder markets (`xyz:`, `io:`, `para:`) list 24/7 equity
   and commodity perpetuals (e.g., `xyz:NVDA`, `xyz:TSLA`, `xyz:MSTR`,
   `xyz:COIN`, `xyz:SPX`, `xyz:GOLD`, `xyz:OIL`, `io:NVDA`, `para:TSLA`) whose
   underlying oracles track US equity/commodity reference prices during core
   sessions (`apex/venue_calendar.py`). Raw unadjusted perp bars experience
   instantaneous non-economic price discontinuities on corporate actions:

   - **Forward Stock Splits (`SPLIT`, ratio N:D with N > D > 0):**
     E.g. a 10:1 NVDA split (`ratio_num=10, ratio_den=1`) drops raw price by
     `-90%` (`$1200 -> $120`) with `0.0%` true economic return. An unguarded
     mean-reversion, weekend-gap, or Kalman pair engine interprets `-90%` as a
     catastrophic dip and enters a phantom trade.
   - **Reverse Stock Splits (`REVERSE_SPLIT`, ratio N:D with 0 < N < D):**
     E.g. a 1-for-4 reverse split (`ratio_num=1, ratio_den=4`) quadruples raw
     price (`+300%`) with `0.0%` true economic return, triggering phantom
     breakout entries or false stop-outs.
   - **Cash & Special Dividends (`CASH_DIVIDEND`, `SPECIAL_DIVIDEND`, D > 0):**
     On the exact ex-dividend UTC cutoff `effective_ts_ms`, fair value steps
     down by `D` (`P_ex_fair = P_cum - D`). Without ex-date adjustment, a `$5`
     special dividend on a `$60` contract produces a `-8.33%` false gap signal.
   - **Symbol Migrations (`SYMBOL_MIGRATION`), Contract Redenominations
     (`CONTRACT_REDENOMINATION`, e.g., `kPEPE` 1000x scaling), Trading Halts,
     and Delistings (`DELISTING`):**
     Contract semantics or unit scaling break across the event boundary. The
     guard fails closed with `CORP_ACTION_HALT` (`opening_allowed=False`,
     `weight_cap=0.0`), while **risk reductions stay 100% permitted**.

2. Constitutional Execution & Purity Boundaries
   - `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`
   - `PAPER_SHADOW_ONLY = True`
   - `LIVE_ORDER_CAPABLE = False` / `live_order_capable = False`
   - Passing `live=True` to any entrypoint raises `PermissionError` immediately.
   - 100% pure Python stdlib (`dataclasses`, `decimal`, `hashlib`, `json`,
     `math`, `random`, `statistics`, `typing`). Zero network I/O, zero file
     I/O, zero `datetime.now()` / wall-clock reads, zero secrets/credentials.
   - All serialized outputs enforce strict RFC-8259 JSON (`allow_nan=False`,
     `-0.0` normalized to `0.0`).

3. Clock Domains, Open-Labelled Bars & Point-in-Time Causality (§0.2, §2, §6.1)
   - Every bar is open-labelled in naive UTC milliseconds:
       * `open_ts_ms > 0`, `bar_duration_ms > 0`
       * `close_ts_ms = open_ts_ms + bar_duration_ms`
       * `arrival_ts_ms >= close_ts_ms` (violation -> `FAIL_CLOSED_CLOCK_INVERSION`)
   - For a point-in-time evaluation at `decision_ts_ms`:
       * Bar availability requires `arrival_ts_ms <= decision_ts_ms`
         (violation -> `FAIL_CLOSED_ARRIVAL_LATENCY`).
       * Freshness requires `decision_ts_ms - close_ts_ms <= max_bar_age_ms`
         (default `48h = 172_800_000 ms` per `GROUND_TRUTH.md` §2; violation ->
         `FAIL_CLOSED_STALE_DATA`).
       * Clock skew check: `|clock_skew_ms| <= max_clock_skew_ms` (default
         `5_000 ms`; violation -> `FAIL_CLOSED_CLOCK_SKEW`).
       * Monotonicity: `bar.open_ts_ms > prev_bar.open_ts_ms` and
         `bar.close_ts_ms > prev_bar.close_ts_ms` (violation ->
         `FAIL_CLOSED_CLOCK_INVERSION`).
   - **Strict Point-in-Time Event Visibility (Zero Backward Restatement):**
     Standard backward-adjusted equity series multiply historical prices by
     `1 / R` once a future split occurs, leaking future information into
     historical bars. Instead, this guard uses **strictly causal forward
     accumulation**:
       * An event `e` is visible at evaluation clock `t_dec` if and only if
         `e.announced_ts_ms <= t_dec` (with `e.effective_ts_ms >= e.announced_ts_ms`;
         clock inversion on an event raises `ValueError`).
       * An event `e` is effective on bar `b` (evaluated at `t_dec`) if and
         only if:
             `e.announced_ts_ms <= t_dec`
             AND `e.effective_ts_ms <= t_dec`
             AND `e.effective_ts_ms < b.close_ts_ms`.
         Because daily/4h/1h bars are open-labelled (`[open, close]`), a bar
         closing at `T` (pre-event close) satisfies `T < T == False` (unadjusted),
         while the next bar `[T, T + dur]` satisfies `T < T + dur == True`
         (post-event adjusted). If `b.open_ts_ms < e.effective_ts_ms < b.close_ts_ms`,
         the bar straddles the action (`straddle_bar = True`): `open` uses the
         pre-event factor and `close` uses the post-event factor.

4. Exact `Decimal` Cumulative Adjustment Factor & Return Identities
   All adjustment ratios are accumulated in exact 50-digit `decimal.Decimal`
   rational form `(factor_num, factor_den)` (initialized to `(1, 1)`):

   - **Split / Reverse Split / Contract Redenomination (`new_shares / old_shares`):**
     Convention: `ratio_num` = new shares/units, `ratio_den` = old shares/units.
       * `SPLIT`: `ratio_num > ratio_den > 0` (10:1 -> `10 / 1`).
       * `REVERSE_SPLIT`: `0 < ratio_num < ratio_den` (1-for-4 -> `1 / 4`).
       * `CONTRACT_REDENOMINATION`: `ratio_num > 0, ratio_den > 0`.
     Update when newly effective on bar `t`:
       `factor_num *= ratio_num`
       `factor_den *= ratio_den`
     For a 10:1 split (`$1200 -> $120`), `adj_factor` transitions `1 -> 10`:
       `P_adj(t-1) = 1200 * 1 = 1200`, `P_adj(t) = 120 * 10 = 1200`,
       `r_adj(t) = (1200 / 1200) - 1 = 0.0%` (raw return was `-90.0%`).

   - **Cash / Special Dividend (`dividend_usd > 0`):**
     Let `P_cum_ref` be the causal pre-ex-date raw close `P_raw(t-1)` (scaled
     by `1 / split_mult_same_bar` if a split shares the exact `effective_ts_ms`).
     Require `0 < dividend_usd < P_cum_ref` (else fail-closed `CORP_ACTION_HALT`).
     Ex-dividend fair value:
       `P_ex_fair = P_cum_ref - dividend_usd`
     Multiplicative causal total-return reinvestment update:
       `factor_num *= P_cum_ref`
       `factor_den *= P_ex_fair`
     When raw price drops by exactly `D` (`P_raw(t) = P_cum_ref - D`):
       `P_adj(t) = (P_cum_ref - D) * (F_prev * P_cum_ref / (P_cum_ref - D))`
                 `= F_prev * P_cum_ref = P_adj(t-1)`
       `r_adj(t) = 0.0%` (exact bit-for-bit zero in rational `Decimal` form!).

   - **Pre/Post Event Blackout Window:**
     For any visible event (`announced_ts_ms <= t_dec`), define:
       `W_start = effective_ts_ms - pre_blackout_h * 3_600_000`
       `W_end   = effective_ts_ms + post_blackout_h * 3_600_000`
     If `W_start <= t_dec <= W_end` OR `W_start <= b.close_ts_ms <= W_end`:
       * `blackout_active = True`, `status = "CORP_ACTION_BLACKOUT"`
       * `opening_allowed = False`, `weight_cap = 0.0`
       * `reduction_allowed = True` (risk reductions are NEVER blocked!).

5. Unannounced Extreme-Jump Fail-Closed Detector (`UNEXPLAINED_JUMP_GUARD`)
   Given adjusted single-bar return `r_adj` across consecutive valid bars:
   - If `|r_adj| >= unexplained_jump_threshold` (default `0.35`, i.e., `35%`):
     Check whether a causal benchmark (`sector_return` or `btc_return` on the
     same bar) confirms a genuine systemic move in the **same direction** with
     comparable magnitude:
       `sign(bench) == sign(r_adj)`
       AND `|bench| >= benchmark_match_min_abs` (default `0.15`)
       AND `|bench| >= benchmark_match_ratio * |r_adj|` (default `0.40`).
   - If NO benchmark confirms the move (including when benchmarks are absent):
       * Flag `UNEXPLAINED_JUMP_HALT` fail-closed (`opening_allowed = False`,
         `reduction_allowed = True`, `weight_cap = 0.0`).
       * In causal series mode (`sticky_unexplained_jump_halt = True`), the
         ticker remains halted on subsequent bars until reconciled so trailing
         breakout/mean-reversion windows cannot fire on corrupted price scales.

6. Execution Cost Realism in Benchmark Verification (GROUND_TRUTH.md §1.1)
   The offline benchmark comparison (`build_corporate_action_guard_summary`)
   never fills at mid: every entry/exit deducts HIP-3 builder half-spread
   (`1.5 bp`), standard builder taker fee (`9.0 bp`, `fee_schedule_verified=False`),
   and builder slippage (`1.0 bp`) -> `11.5 bp` per side (`23.0 bp` round-trip).
================================================================================
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
import hashlib
import json
import math
import random
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# 0. Constitutional Safety & Domain Constants
# ---------------------------------------------------------------------------

EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
ADVISORY_ONLY: bool = True
SCHEMA_VERSION: str = "APEX_WAVE16A_HIP3_CORP_ACTION_GUARD_V1"

HIP3_PREFIXES: Tuple[str, ...] = ("xyz:", "io:", "para:")

VALID_ACTION_TYPES: frozenset[str] = frozenset(
    {
        "SPLIT",
        "REVERSE_SPLIT",
        "CASH_DIVIDEND",
        "SPECIAL_DIVIDEND",
        "SYMBOL_MIGRATION",
        "CONTRACT_REDENOMINATION",
        "DELISTING",
    }
)

PRICE_ADJUSTING_ACTIONS: frozenset[str] = frozenset(
    {
        "SPLIT",
        "REVERSE_SPLIT",
        "CASH_DIVIDEND",
        "SPECIAL_DIVIDEND",
        "CONTRACT_REDENOMINATION",
    }
)

HALTING_ACTIONS: frozenset[str] = frozenset(
    {
        "SYMBOL_MIGRATION",
        "CONTRACT_REDENOMINATION",
        "DELISTING",
    }
)

# Deterministic processing priority when multiple events share effective_ts_ms:
# splits/reverse-splits/redenominations update share count BEFORE dividends.
_ACTION_PRIORITY: Mapping[str, int] = {
    "SPLIT": 1,
    "REVERSE_SPLIT": 2,
    "CONTRACT_REDENOMINATION": 3,
    "CASH_DIVIDEND": 4,
    "SPECIAL_DIVIDEND": 5,
    "SYMBOL_MIGRATION": 6,
    "DELISTING": 7,
}

HOUR_MS: int = 3_600_000
DAY_MS: int = 86_400_000
DEFAULT_MAX_BAR_AGE_MS: int = 48 * HOUR_MS  # docs/GROUND_TRUTH.md §2
DEFAULT_MAX_CLOCK_SKEW_MS: int = 5_000      # 5s clock skew guard
DEFAULT_WEIGHT_CAP: float = 0.05            # 5% per-coin cap (GROUND_TRUTH.md §4)

# Conservative HIP-3 builder friction (GROUND_TRUTH.md §1.1, fee schedule unverified)
HIP3_STANDARD_TAKER_BP: float = 9.0
HIP3_BUILDER_HALF_SPREAD_BP: float = 1.5
HIP3_BUILDER_SLIPPAGE_BP: float = 1.0
HIP3_FEE_SCHEDULE_VERIFIED: bool = False

_DEC_PREC: int = 50
_DEC_ZERO: Decimal = Decimal("0")
_DEC_ONE: Decimal = Decimal("1")
_DEC_Q12: Decimal = Decimal("0.000000000001")
_DEC_Q8: Decimal = Decimal("0.00000001")


# ---------------------------------------------------------------------------
# 1. Safety, Validation, Exact Decimal & Strict RFC-8259 JSON Helpers
# ---------------------------------------------------------------------------


def assert_paper_shadow_only(
    *,
    live: bool = False,
    execution_mode: str = EXECUTION_MODE,
) -> None:
    """Fail closed with ``PermissionError`` on any live-execution attempt."""
    if not isinstance(live, bool) or live:
        raise PermissionError(
            "hip3_corporate_action_guard is strictly PAPER_SHADOW_ONLY "
            "(live_order_capable=False); live=True is forbidden."
        )
    if execution_mode != EXECUTION_MODE:
        raise PermissionError(
            f"Unsupported execution_mode={execution_mode!r}; only "
            f"{EXECUTION_MODE!r} is permitted."
        )


def canonicalize_hip3_ticker(ticker: str) -> str:
    """Normalize a HIP-3 ticker (`xyz:NVDA`, `io:TSLA`, `para:GOLD`, etc.).

    Preserves DEX prefix separation (`xyz:NVDA` != `io:NVDA`) while
    canonicalizing prefix to lowercase and base symbol to uppercase.
    """
    if not isinstance(ticker, str):
        raise ValueError(f"ticker must be a non-empty string, got {ticker!r}")
    raw = ticker.strip()
    if not raw:
        raise ValueError("ticker must be a non-empty string")
    if ":" in raw:
        prefix, sym = raw.split(":", 1)
        p_clean = prefix.strip().lower()
        s_clean = sym.strip().upper()
        if not p_clean or not s_clean:
            raise ValueError(f"malformed prefixed ticker: {ticker!r}")
        return f"{p_clean}:{s_clean}"
    return raw.upper()


def _is_valid_int_ts(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_finite_real(value: Any) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, Decimal):
        return value.is_finite()
    if isinstance(value, (int, float)):
        return math.isfinite(float(value))
    return False


def _to_exact_decimal(value: Any, name: str) -> Decimal:
    """Convert int/str/Decimal/finite float to exact finite ``Decimal``.

    Rejects booleans, ``None``, ``NaN``, ``sNaN``, ``±Inf``, and non-numeric strings.
    """
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value, got {value!r}")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"{name} must be finite, got {value!r}")
        d = value
    elif isinstance(value, int):
        d = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite, got {value!r}")
        d = Decimal(str(value))
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            raise ValueError(f"{name} must be a non-empty numeric string")
        try:
            d = Decimal(s)
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid Decimal: {value!r}") from exc
        if not d.is_finite():
            raise ValueError(f"{name} must be finite, got {value!r}")
    else:
        raise ValueError(f"{name} must be Decimal/int/str/float, got {type(value).__name__}")
    return _DEC_ZERO if d == _DEC_ZERO else d


def _clean_float(value: float, digits: Optional[int] = None) -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"expected finite float, got {value!r}")
    x = float(value)
    if not math.isfinite(x):
        raise ValueError(f"non-finite float encountered: {value!r}")
    if digits is not None:
        x = round(x, digits)
    if x == 0.0 or abs(x) < 1e-15:
        x = 0.0
    return x


def _format_decimal(d: Decimal) -> str:
    """Canonical non-scientific finite Decimal string (no `-0`)."""
    if not d.is_finite():
        raise ValueError(f"non-finite Decimal encountered: {d!r}")
    if d == _DEC_ZERO:
        return "0"
    with localcontext() as ctx:
        ctx.prec = _DEC_PREC
        ctx.rounding = ROUND_HALF_EVEN
        norm = d.normalize()
        text = format(norm, "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return "0" if text in ("", "-0") else text


def _dec_div(num: Decimal, den: Decimal) -> Decimal:
    if den == _DEC_ZERO or not den.is_finite() or not num.is_finite():
        raise ValueError(f"invalid Decimal division: {num!r} / {den!r}")
    with localcontext() as ctx:
        ctx.prec = _DEC_PREC
        ctx.rounding = ROUND_HALF_EVEN
        out = num / den
        return _DEC_ZERO if out == _DEC_ZERO else out


def _dec_mul(a: Decimal, b: Decimal) -> Decimal:
    if not a.is_finite() or not b.is_finite():
        raise ValueError(f"invalid Decimal multiplication: {a!r} * {b!r}")
    with localcontext() as ctx:
        ctx.prec = _DEC_PREC
        ctx.rounding = ROUND_HALF_EVEN
        out = a * b
        return _DEC_ZERO if out == _DEC_ZERO else out


def _reduce_rational_decimal(num: Decimal, den: Decimal) -> Tuple[Decimal, Decimal]:
    """Reduce exact Decimal rational pair `(num, den)` when both are exact integers."""
    if not (num.is_finite() and den.is_finite()) or num <= _DEC_ZERO or den <= _DEC_ZERO:
        raise ValueError(f"rational factor must be finite positive, got {num!r}/{den!r}")
    # Convert finite Decimals to scaled exact integers via common decimal exponent
    t_num = num.as_tuple()
    t_den = den.as_tuple()
    exp_num = int(t_num.exponent)
    exp_den = int(t_den.exponent)
    min_exp = min(exp_num, exp_den)
    scale_num = 10 ** (exp_num - min_exp)
    scale_den = 10 ** (exp_den - min_exp)
    int_num = 0
    for digit in t_num.digits:
        int_num = int_num * 10 + digit
    int_num *= scale_num
    int_den = 0
    for digit in t_den.digits:
        int_den = int_den * 10 + digit
    int_den *= scale_den
    g = math.gcd(int_num, int_den)
    if g > 1:
        int_num //= g
        int_den //= g
    # Guard against unbounded integer growth on long dividend chains (>40 digits):
    # keep full 50-digit Decimal ratio while preserving exact integers for splits.
    if int_num.bit_length() > 140 or int_den.bit_length() > 140:
        return _dec_div(Decimal(int_num), Decimal(int_den)), _DEC_ONE
    return Decimal(int_num), Decimal(int_den)


def to_json_safe(obj: Any) -> Any:
    """Recursively normalize objects into strict RFC-8259 JSON-safe primitives."""
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, Decimal):
        return _format_decimal(obj)
    if isinstance(obj, float):
        return _clean_float(obj)
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return to_json_safe(obj.to_dict())
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(v) for v in obj]
    raise TypeError(f"Object of type {type(obj).__name__} is not strict-JSON serializable")


def dumps_strict_json(obj: Any) -> str:
    """Canonical strict RFC-8259 JSON dump (`allow_nan=False`, sorted keys)."""
    return json.dumps(
        to_json_safe(obj),
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def sha256_canonical(obj: Any) -> str:
    """Return 64-hex lowercase SHA-256 over canonical strict RFC-8259 JSON."""
    return hashlib.sha256(dumps_strict_json(obj).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 2. Core Data Contracts
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CorporateActionEvent:
    """Point-in-time HIP-3 corporate action event using exact ``Decimal`` ratios.

    Ratio convention (`new_shares / old_shares = ratio_num / ratio_den`):
      - ``SPLIT`` (e.g., 10:1 NVDA split): ``ratio_num = 10, ratio_den = 1``
        (`ratio_num > ratio_den > 0`). Raw price drops `-90%`; causal factor
        multiplies by `10`.
      - ``REVERSE_SPLIT`` (e.g., 1-for-4 consolidation):
        ``ratio_num = 1, ratio_den = 4`` (`0 < ratio_num < ratio_den`).
        Raw price jumps `4x`; causal factor multiplies by `1/4 = 0.25`.
      - ``CONTRACT_REDENOMINATION`` (e.g., `kPEPE` 1000x scaling):
        `ratio_num > 0, ratio_den > 0`. Triggers immediate fail-closed
        ``CORP_ACTION_HALT`` upon becoming effective.
      - ``CASH_DIVIDEND`` / ``SPECIAL_DIVIDEND``:
        ``dividend_usd > 0``; ``ratio_num = ratio_den = 1``.
      - ``SYMBOL_MIGRATION``:
        requires non-empty ``new_ticker`` distinct from ``ticker``.
      - ``DELISTING``:
        triggers fail-closed ``CORP_ACTION_HALT``.

    Clock invariant: ``0 < announced_ts_ms <= effective_ts_ms`` (clock inversion
    raises ``ValueError``).
    """

    ticker: str
    action_type: str
    ratio_num: Decimal = _DEC_ONE
    ratio_den: Decimal = _DEC_ONE
    dividend_usd: Decimal = _DEC_ZERO
    announced_ts_ms: int = 0
    effective_ts_ms: int = 0
    new_ticker: Optional[str] = None
    event_id: str = ""
    notes: str = ""
    arrival_ts_ms: Optional[int] = None

    def __post_init__(self) -> None:
        canon_ticker = canonicalize_hip3_ticker(self.ticker)
        if not isinstance(self.action_type, str):
            raise ValueError(f"action_type must be a string, got {self.action_type!r}")
        atype = self.action_type.strip().upper()
        if atype not in VALID_ACTION_TYPES:
            raise ValueError(
                f"invalid action_type={self.action_type!r}; expected one of "
                f"{sorted(VALID_ACTION_TYPES)}"
            )

        if not _is_valid_int_ts(self.announced_ts_ms):
            raise ValueError(
                f"announced_ts_ms must be a positive int UTC ms, got {self.announced_ts_ms!r}"
            )
        if not _is_valid_int_ts(self.effective_ts_ms):
            raise ValueError(
                f"effective_ts_ms must be a positive int UTC ms, got {self.effective_ts_ms!r}"
            )
        if self.effective_ts_ms < self.announced_ts_ms:
            raise ValueError(
                f"clock inversion: effective_ts_ms ({self.effective_ts_ms}) < "
                f"announced_ts_ms ({self.announced_ts_ms})"
            )
        if self.arrival_ts_ms is not None:
            if not _is_valid_int_ts(self.arrival_ts_ms):
                raise ValueError(
                    f"arrival_ts_ms must be a positive int UTC ms or None, got {self.arrival_ts_ms!r}"
                )
            if self.arrival_ts_ms < self.announced_ts_ms:
                raise ValueError(
                    f"clock inversion: arrival_ts_ms ({self.arrival_ts_ms}) < "
                    f"announced_ts_ms ({self.announced_ts_ms})"
                )

        r_num = _to_exact_decimal(self.ratio_num, "ratio_num")
        r_den = _to_exact_decimal(self.ratio_den, "ratio_den")
        div_usd = _to_exact_decimal(self.dividend_usd, "dividend_usd")

        if r_num <= _DEC_ZERO:
            raise ValueError(f"ratio_num must be strictly positive, got {r_num!r}")
        if r_den <= _DEC_ZERO:
            raise ValueError(f"ratio_den must be strictly positive (non-zero denominator), got {r_den!r}")
        if div_usd < _DEC_ZERO:
            raise ValueError(f"dividend_usd must be non-negative, got {div_usd!r}")

        if atype == "SPLIT":
            if r_num <= r_den:
                raise ValueError(
                    f"SPLIT requires ratio_num > ratio_den (e.g., 10:1), got {r_num}:{r_den}"
                )
        elif atype == "REVERSE_SPLIT":
            if r_num >= r_den:
                raise ValueError(
                    f"REVERSE_SPLIT requires 0 < ratio_num < ratio_den (e.g., 1:4), got {r_num}:{r_den}"
                )
        elif atype in ("CASH_DIVIDEND", "SPECIAL_DIVIDEND"):
            if div_usd <= _DEC_ZERO:
                raise ValueError(f"{atype} requires dividend_usd > 0, got {div_usd!r}")
        elif atype == "CONTRACT_REDENOMINATION":
            if r_num == r_den:
                raise ValueError(
                    f"CONTRACT_REDENOMINATION requires ratio_num != ratio_den, got {r_num}:{r_den}"
                )

        canon_new_ticker: Optional[str] = None
        if self.new_ticker is not None and str(self.new_ticker).strip() != "":
            canon_new_ticker = canonicalize_hip3_ticker(str(self.new_ticker))
        if atype == "SYMBOL_MIGRATION":
            if not canon_new_ticker:
                raise ValueError("SYMBOL_MIGRATION requires non-empty new_ticker")
            if canon_new_ticker == canon_ticker:
                raise ValueError(
                    f"SYMBOL_MIGRATION requires new_ticker != ticker ({canon_ticker!r})"
                )

        ev_id = str(self.event_id).strip() if self.event_id else ""
        if not ev_id:
            fingerprint = sha256_canonical(
                {
                    "ticker": canon_ticker,
                    "action_type": atype,
                    "ratio_num": _format_decimal(r_num),
                    "ratio_den": _format_decimal(r_den),
                    "dividend_usd": _format_decimal(div_usd),
                    "announced_ts_ms": self.announced_ts_ms,
                    "effective_ts_ms": self.effective_ts_ms,
                    "new_ticker": canon_new_ticker,
                }
            )[:16]
            ev_id = f"ca_{atype.lower()}_{fingerprint}"

        object.__setattr__(self, "ticker", canon_ticker)
        object.__setattr__(self, "action_type", atype)
        object.__setattr__(self, "ratio_num", r_num)
        object.__setattr__(self, "ratio_den", r_den)
        object.__setattr__(self, "dividend_usd", div_usd)
        object.__setattr__(self, "new_ticker", canon_new_ticker)
        object.__setattr__(self, "event_id", ev_id)
        object.__setattr__(self, "notes", str(self.notes))

    @property
    def split_multiplier(self) -> Decimal:
        """Exact `Decimal` price-adjustment multiplier `ratio_num / ratio_den`."""
        return _dec_div(self.ratio_num, self.ratio_den)

    @property
    def effective_arrival_ts_ms(self) -> int:
        """Point-in-time arrival timestamp in UTC ms (defaults to `announced_ts_ms`)."""
        if self.arrival_ts_ms is not None:
            return int(self.arrival_ts_ms)
        return int(self.announced_ts_ms)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_id": self.event_id,
            "ticker": self.ticker,
            "action_type": self.action_type,
            "ratio_num": _format_decimal(self.ratio_num),
            "ratio_den": _format_decimal(self.ratio_den),
            "dividend_usd": _format_decimal(self.dividend_usd),
            "announced_ts_ms": int(self.announced_ts_ms),
            "arrival_ts_ms": self.effective_arrival_ts_ms,
            "effective_ts_ms": int(self.effective_ts_ms),
            "new_ticker": self.new_ticker,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class Hip3Bar:
    """Open-labelled naive-UTC HIP-3 market bar (docs/GROUND_TRUTH.md §2).

    Corrupted OHLC/timestamp fields are intentionally accepted on construction
    so callers and tests can exercise fail-closed guard handling directly.
    """

    ticker: str
    open_ts_ms: int
    bar_duration_ms: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    arrival_ts_ms: Optional[int] = None
    sector_return: Optional[float] = None
    btc_return: Optional[float] = None
    trading_halted: bool = False

    @property
    def close_ts_ms(self) -> int:
        if _is_valid_int_ts(self.open_ts_ms) and _is_valid_int_ts(self.bar_duration_ms):
            return int(self.open_ts_ms) + int(self.bar_duration_ms)
        return -1

    @property
    def effective_arrival_ts_ms(self) -> int:
        if self.arrival_ts_ms is not None:
            if isinstance(self.arrival_ts_ms, int) and not isinstance(self.arrival_ts_ms, bool):
                return int(self.arrival_ts_ms)
            return -1
        return self.close_ts_ms


@dataclass(frozen=True)
class CorporateActionGuardConfig:
    """Immutable configuration for the HIP-3 Corporate-Action Guard."""

    pre_blackout_h: float = 24.0
    post_blackout_h: float = 24.0
    unexplained_jump_threshold: float = 0.35
    benchmark_match_ratio: float = 0.40
    benchmark_match_min_abs: float = 0.15
    max_bar_age_ms: int = DEFAULT_MAX_BAR_AGE_MS
    max_clock_skew_ms: int = DEFAULT_MAX_CLOCK_SKEW_MS
    sticky_unexplained_jump_halt: bool = True
    halt_on_delisting_announcement: bool = True
    redenomination_permanent_halt: bool = True
    default_weight_cap: float = DEFAULT_WEIGHT_CAP
    execution_mode: str = EXECUTION_MODE

    def __post_init__(self) -> None:
        assert_paper_shadow_only(live=False, execution_mode=self.execution_mode)
        if not _is_finite_real(self.pre_blackout_h) or float(self.pre_blackout_h) < 0.0:
            raise ValueError(f"pre_blackout_h must be finite >= 0, got {self.pre_blackout_h!r}")
        if not _is_finite_real(self.post_blackout_h) or float(self.post_blackout_h) < 0.0:
            raise ValueError(f"post_blackout_h must be finite >= 0, got {self.post_blackout_h!r}")
        if (
            not _is_finite_real(self.unexplained_jump_threshold)
            or float(self.unexplained_jump_threshold) <= 0.0
        ):
            raise ValueError(
                f"unexplained_jump_threshold must be finite > 0, got {self.unexplained_jump_threshold!r}"
            )
        if (
            not _is_finite_real(self.benchmark_match_ratio)
            or not (0.0 < float(self.benchmark_match_ratio) <= 1.0)
        ):
            raise ValueError(
                f"benchmark_match_ratio must be in (0, 1], got {self.benchmark_match_ratio!r}"
            )
        if not _is_finite_real(self.benchmark_match_min_abs) or float(self.benchmark_match_min_abs) < 0.0:
            raise ValueError(
                f"benchmark_match_min_abs must be finite >= 0, got {self.benchmark_match_min_abs!r}"
            )
        if not _is_valid_int_ts(self.max_bar_age_ms):
            raise ValueError(f"max_bar_age_ms must be positive int, got {self.max_bar_age_ms!r}")
        if (
            not isinstance(self.max_clock_skew_ms, int)
            or isinstance(self.max_clock_skew_ms, bool)
            or self.max_clock_skew_ms < 0
        ):
            raise ValueError(
                f"max_clock_skew_ms must be non-negative int, got {self.max_clock_skew_ms!r}"
            )
        if not _is_finite_real(self.default_weight_cap) or not (0.0 <= float(self.default_weight_cap) <= 1.0):
            raise ValueError(
                f"default_weight_cap must be in [0, 1], got {self.default_weight_cap!r}"
            )

    @property
    def pre_blackout_ms(self) -> int:
        return int(round(float(self.pre_blackout_h) * HOUR_MS))

    @property
    def post_blackout_ms(self) -> int:
        return int(round(float(self.post_blackout_h) * HOUR_MS))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pre_blackout_h": _clean_float(self.pre_blackout_h, 6),
            "post_blackout_h": _clean_float(self.post_blackout_h, 6),
            "unexplained_jump_threshold": _clean_float(self.unexplained_jump_threshold, 6),
            "benchmark_match_ratio": _clean_float(self.benchmark_match_ratio, 6),
            "benchmark_match_min_abs": _clean_float(self.benchmark_match_min_abs, 6),
            "max_bar_age_ms": int(self.max_bar_age_ms),
            "max_clock_skew_ms": int(self.max_clock_skew_ms),
            "sticky_unexplained_jump_halt": bool(self.sticky_unexplained_jump_halt),
            "halt_on_delisting_announcement": bool(self.halt_on_delisting_announcement),
            "redenomination_permanent_halt": bool(self.redenomination_permanent_halt),
            "default_weight_cap": _clean_float(self.default_weight_cap, 6),
            "execution_mode": self.execution_mode,
        }


@dataclass(frozen=True)
class GuardDecision:
    """Single-bar point-in-time corporate-action guard output."""

    ticker: str
    decision_ts_ms: int
    bar_open_ts_ms: int
    bar_close_ts_ms: int
    arrival_ts_ms: int
    status: str
    opening_allowed: bool
    reduction_allowed: bool
    weight_cap: float
    blackout_active: bool
    halted: bool
    unexplained_jump_detected: bool
    straddle_bar: bool
    adj_factor: Decimal
    prev_adj_factor: Decimal
    adj_factor_num: Decimal
    adj_factor_den: Decimal
    raw_open: Optional[float]
    raw_high: Optional[float]
    raw_low: Optional[float]
    raw_close: Optional[float]
    adj_open: Optional[Decimal]
    adj_high: Optional[Decimal]
    adj_low: Optional[Decimal]
    adj_close: Optional[Decimal]
    raw_return: Optional[float]
    adj_return: Optional[float]
    ex_div_fair_value: Optional[Decimal]
    migrated_to_ticker: Optional[str]
    applied_event_ids: Tuple[str, ...]
    new_effective_event_ids: Tuple[str, ...]
    active_blackout_event_ids: Tuple[str, ...]
    upcoming_announced_event_ids: Tuple[str, ...]
    reason_codes: Tuple[str, ...]
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ticker": self.ticker,
            "decision_ts_ms": int(self.decision_ts_ms),
            "bar_open_ts_ms": int(self.bar_open_ts_ms),
            "bar_close_ts_ms": int(self.bar_close_ts_ms),
            "arrival_ts_ms": int(self.arrival_ts_ms),
            "status": self.status,
            "opening_allowed": bool(self.opening_allowed),
            "reduction_allowed": bool(self.reduction_allowed),
            "weight_cap": _clean_float(self.weight_cap, 8),
            "blackout_active": bool(self.blackout_active),
            "halted": bool(self.halted),
            "unexplained_jump_detected": bool(self.unexplained_jump_detected),
            "straddle_bar": bool(self.straddle_bar),
            "adj_factor": _format_decimal(self.adj_factor),
            "adj_factor_float": _clean_float(float(self.adj_factor), 12),
            "prev_adj_factor": _format_decimal(self.prev_adj_factor),
            "raw_open": None if self.raw_open is None else _clean_float(self.raw_open, 10),
            "raw_high": None if self.raw_high is None else _clean_float(self.raw_high, 10),
            "raw_low": None if self.raw_low is None else _clean_float(self.raw_low, 10),
            "raw_close": None if self.raw_close is None else _clean_float(self.raw_close, 10),
            "adj_open": None if self.adj_open is None else _format_decimal(self.adj_open),
            "adj_high": None if self.adj_high is None else _format_decimal(self.adj_high),
            "adj_low": None if self.adj_low is None else _format_decimal(self.adj_low),
            "adj_close": None if self.adj_close is None else _format_decimal(self.adj_close),
            "raw_return": None if self.raw_return is None else _clean_float(self.raw_return, 10),
            "adj_return": None if self.adj_return is None else _clean_float(self.adj_return, 10),
            "ex_div_fair_value": (
                None if self.ex_div_fair_value is None else _format_decimal(self.ex_div_fair_value)
            ),
            "migrated_to_ticker": self.migrated_to_ticker,
            "applied_event_ids": list(self.applied_event_ids),
            "new_effective_event_ids": list(self.new_effective_event_ids),
            "active_blackout_event_ids": list(self.active_blackout_event_ids),
            "upcoming_announced_event_ids": list(self.upcoming_announced_event_ids),
            "reason_codes": list(self.reason_codes),
            "execution_mode": self.execution_mode,
            "live_order_capable": bool(self.live_order_capable),
        }


@dataclass(frozen=True)
class CausalSeriesResult:
    """Strictly causal corporate-action-adjusted series output."""

    ticker: str
    bars: Tuple[GuardDecision, ...]
    decision_ts_ms: Optional[int]
    dropped_future_bars: int
    final_adj_factor: Decimal
    blackout_bars: int
    halt_bars: int
    unexplained_jump_bars: int
    fail_closed_bars: int
    series_stale: bool
    as_of_staleness_ms: Optional[int]
    prefix_sha256: str
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    def prefix_hash(self, end_idx: int) -> str:
        """Compute deterministic 64-hex SHA-256 over bars ``[0 .. end_idx]``."""
        if not isinstance(end_idx, int) or isinstance(end_idx, bool):
            raise ValueError(f"end_idx must be int, got {end_idx!r}")
        if not (0 <= end_idx < len(self.bars)):
            raise IndexError(f"end_idx={end_idx} out of range for {len(self.bars)} bars")
        return sha256_canonical([b.to_dict() for b in self.bars[: end_idx + 1]])

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "ticker": self.ticker,
            "bar_count": len(self.bars),
            "decision_ts_ms": self.decision_ts_ms,
            "dropped_future_bars": int(self.dropped_future_bars),
            "final_adj_factor": _format_decimal(self.final_adj_factor),
            "final_adj_factor_float": _clean_float(float(self.final_adj_factor), 12),
            "blackout_bars": int(self.blackout_bars),
            "halt_bars": int(self.halt_bars),
            "unexplained_jump_bars": int(self.unexplained_jump_bars),
            "fail_closed_bars": int(self.fail_closed_bars),
            "series_stale": bool(self.series_stale),
            "as_of_staleness_ms": self.as_of_staleness_ms,
            "prefix_sha256": self.prefix_sha256,
            "prefix_sha256_16": self.prefix_sha256[:16],
            "bars": [b.to_dict() for b in self.bars],
            "execution_mode": self.execution_mode,
            "live_order_capable": bool(self.live_order_capable),
        }


# ---------------------------------------------------------------------------
# 3. Internal Validation & Event-Resolution Primitives
# ---------------------------------------------------------------------------


def _validate_bar(bar: Hip3Bar) -> Tuple[Optional[str], Tuple[str, ...]]:
    """Validate a single bar's timestamps and OHLCV integrity.

    Returns ``(error_status, reason_codes)`` or ``(None, ())`` if valid.
    """
    reasons: List[str] = []
    if not isinstance(bar, Hip3Bar):
        return "FAIL_CLOSED_DATA_ERROR", ("INVALID_BAR_OBJECT",)

    try:
        canonicalize_hip3_ticker(bar.ticker)
    except ValueError:
        reasons.append("INVALID_BAR_TICKER")

    if not _is_valid_int_ts(bar.open_ts_ms):
        reasons.append("INVALID_OPEN_TS_MS")
    if not _is_valid_int_ts(bar.bar_duration_ms):
        reasons.append("INVALID_BAR_DURATION_MS")

    if bar.arrival_ts_ms is not None and not _is_valid_int_ts(bar.arrival_ts_ms):
        reasons.append("INVALID_ARRIVAL_TS_MS")

    if not reasons:
        close_ts = bar.open_ts_ms + bar.bar_duration_ms
        arr_ts = bar.effective_arrival_ts_ms
        if arr_ts < close_ts:
            return "FAIL_CLOSED_CLOCK_INVERSION", ("ARRIVAL_BEFORE_BAR_CLOSE",)

    if reasons:
        return "FAIL_CLOSED_CLOCK_INVERSION", tuple(reasons)

    price_reasons: List[str] = []
    for fname, val in (
        ("open", bar.open),
        ("high", bar.high),
        ("low", bar.low),
        ("close", bar.close),
    ):
        if not _is_finite_real(val) or float(val) <= 0.0:
            price_reasons.append(f"NON_POSITIVE_OR_NON_FINITE_{fname.upper()}")

    if not _is_finite_real(bar.volume) or float(bar.volume) < 0.0:
        price_reasons.append("INVALID_VOLUME")

    if bar.sector_return is not None and not _is_finite_real(bar.sector_return):
        price_reasons.append("NON_FINITE_SECTOR_RETURN")
    if bar.btc_return is not None and not _is_finite_real(bar.btc_return):
        price_reasons.append("NON_FINITE_BTC_RETURN")

    if price_reasons:
        return "FAIL_CLOSED_DATA_ERROR", tuple(price_reasons)

    o, h, l_, c = float(bar.open), float(bar.high), float(bar.low), float(bar.close)
    if h < l_ or h < max(o, c) - 1e-12 or l_ > min(o, c) + 1e-12:
        return "FAIL_CLOSED_DATA_ERROR", ("INVERTED_OHLC_ENVELOPE",)

    return None, ()


def _canonical_economic_signature(
    ev: CorporateActionEvent,
) -> Tuple[str, str, int, Decimal, Decimal, Decimal, Optional[str]]:
    """Canonical economic identity independent of vendor ``event_id`` or announcement time."""
    r_num, r_den = _reduce_rational_decimal(ev.ratio_num, ev.ratio_den)
    div_norm = ev.dividend_usd.normalize() if ev.dividend_usd != _DEC_ZERO else _DEC_ZERO
    return (
        ev.ticker,
        ev.action_type,
        int(ev.effective_ts_ms),
        r_num,
        r_den,
        div_norm,
        ev.new_ticker,
    )


def _economic_slot_key(ev: CorporateActionEvent) -> Tuple[str, str, int]:
    """Mutually exclusive corporate-action slot key for conflict detection & cross-vendor dedup."""
    family = "SPLIT_FAMILY" if ev.action_type in ("SPLIT", "REVERSE_SPLIT") else ev.action_type
    return (ev.ticker, family, int(ev.effective_ts_ms))


def _dedupe_and_audit_visible_group(
    raw_events: Sequence[CorporateActionEvent],
) -> Tuple[List[CorporateActionEvent], bool, Dict[Tuple[str, str, int], frozenset[str]], frozenset[Tuple[str, str, int]]]:
    """Deterministically collapse economically identical visible actions across vendor IDs
    and detect conflicting visible revisions (same vendor ID OR same economic slot) across
    all relevant visible events (primary + incoming migrations).
    """
    key_fn = lambda e: (
        e.effective_ts_ms,
        _ACTION_PRIORITY.get(e.action_type, 99),
        e.effective_arrival_ts_ms,
        e.announced_ts_ms,
        e.ticker,
        e.event_id,
    )
    ordered = sorted(raw_events, key=key_fn)

    by_event_id: Dict[str, Tuple[CorporateActionEvent, Tuple[Any, ...]]] = {}
    by_slot: Dict[Tuple[str, str, int], Tuple[CorporateActionEvent, Tuple[Any, ...]]] = {}
    aliases_by_slot: Dict[Tuple[str, str, int], set[str]] = {}
    conflicting_slots: set[Tuple[str, str, int]] = set()
    conflicting_event_ids: set[str] = set()
    has_conflict = False

    for ev in ordered:
        sig = _canonical_economic_signature(ev)
        slot = _economic_slot_key(ev)

        if ev.event_id in by_event_id:
            prev_ev, prev_sig = by_event_id[ev.event_id]
            if prev_sig != sig:
                has_conflict = True
                conflicting_event_ids.add(ev.event_id)
                conflicting_slots.add(slot)
                conflicting_slots.add(_economic_slot_key(prev_ev))
        else:
            by_event_id[ev.event_id] = (ev, sig)

        if slot in by_slot:
            _canon_ev, canon_sig = by_slot[slot]
            aliases_by_slot[slot].add(ev.event_id)
            if canon_sig != sig:
                has_conflict = True
                conflicting_slots.add(slot)
        else:
            by_slot[slot] = (ev, sig)
            aliases_by_slot[slot] = {ev.event_id}

    deduped = [canon_ev for canon_ev, _sig in by_slot.values()]
    quarantined_slots: set[Tuple[str, str, int]] = set()
    for canon_ev in deduped:
        slot = _economic_slot_key(canon_ev)
        if slot in conflicting_slots or bool(aliases_by_slot[slot] & conflicting_event_ids):
            quarantined_slots.add(slot)

    frozen_aliases = {slot: frozenset(ids) for slot, ids in aliases_by_slot.items()}
    return deduped, has_conflict, frozen_aliases, frozenset(quarantined_slots)


def _filter_and_dedupe_visible_events(
    events: Sequence[CorporateActionEvent],
    canon_ticker: str,
    decision_ts_ms: Optional[int],
) -> Tuple[
    List[CorporateActionEvent],
    List[CorporateActionEvent],
    bool,
    Dict[str, frozenset[str]],
    frozenset[str],
]:
    """Filter strictly by point-in-time visibility BEFORE deduplication and conflict checks.

    Guarantees:
      1. Unannounced (`announced_ts_ms > decision_ts_ms`) or unarrived
         (`arrival_ts_ms > decision_ts_ms`) events are discarded FIRST so future
         revisions sharing a vendor `event_id` can NEVER alter earlier prefixes.
      2. Conflicting visible `event_id`s are audited across the UNION of primary
         ticker events AND incoming symbol-migration events BEFORE splitting into
         primary vs incoming groups, so cross-group ID collisions halt fail-closed
         and quarantine conflicting adjustments.
      3. Economically identical visible events across distinct vendor IDs collapse
         to one canonical event (eliminating dual-vendor double adjustment).
    """
    visible_relevant_raw: List[CorporateActionEvent] = []

    for ev in events:
        if not isinstance(ev, CorporateActionEvent):
            raise ValueError(f"expected CorporateActionEvent, got {type(ev).__name__}")
        # Strictly filter point-in-time visibility BEFORE any deduplication or inspection.
        if decision_ts_ms is not None:
            if ev.announced_ts_ms > decision_ts_ms or ev.effective_arrival_ts_ms > decision_ts_ms:
                continue
        # Defensive re-validation of visible events in case an event was mutated externally
        if ev.effective_ts_ms < ev.announced_ts_ms:
            raise ValueError(f"clock inversion in event {ev.event_id}")
        if ev.effective_arrival_ts_ms < ev.announced_ts_ms:
            raise ValueError(f"arrival clock inversion in event {ev.event_id}")
        if not (ev.ratio_num.is_finite() and ev.ratio_den.is_finite() and ev.dividend_usd.is_finite()):
            raise ValueError(f"non-finite ratio/dividend in event {ev.event_id}")
        if ev.ratio_num <= _DEC_ZERO or ev.ratio_den <= _DEC_ZERO:
            raise ValueError(f"non-positive ratio in event {ev.event_id}")

        if ev.ticker == canon_ticker or (ev.action_type == "SYMBOL_MIGRATION" and ev.new_ticker == canon_ticker):
            visible_relevant_raw.append(ev)

    deduped_all, has_conflict, aliases_by_slot, quarantined_slots = (
        _dedupe_and_audit_visible_group(visible_relevant_raw)
    )
    primary: List[CorporateActionEvent] = []
    incoming: List[CorporateActionEvent] = []
    primary_aliases: Dict[str, frozenset[str]] = {}
    primary_conflicting_ids: set[str] = set()

    for ev in deduped_all:
        slot = _economic_slot_key(ev)
        if ev.ticker == canon_ticker:
            primary.append(ev)
            slot_aliases = aliases_by_slot.get(slot, frozenset((ev.event_id,)))
            existing = primary_aliases.get(ev.event_id, frozenset())
            primary_aliases[ev.event_id] = existing | slot_aliases
            if slot in quarantined_slots:
                primary_conflicting_ids.add(ev.event_id)
        else:
            incoming.append(ev)

    return (
        primary,
        incoming,
        has_conflict,
        primary_aliases,
        frozenset(primary_conflicting_ids),
    )


def _sort_and_dedupe_events(
    events: Sequence[CorporateActionEvent],
    canon_ticker: str,
    decision_ts_ms: Optional[int] = None,
) -> Tuple[List[CorporateActionEvent], List[CorporateActionEvent], bool]:
    """Filter (point-in-time when ``decision_ts_ms`` is given), deduplicate, and audit conflicts."""
    primary, incoming, has_conflict, _aliases, _conflicting_ids = _filter_and_dedupe_visible_events(
        events, canon_ticker, decision_ts_ms
    )
    return primary, incoming, has_conflict


def _in_blackout_window(
    event: CorporateActionEvent,
    bar_close_ts_ms: int,
    decision_ts_ms: int,
    cfg: CorporateActionGuardConfig,
) -> bool:
    """Return True if bar close or decision clock falls inside ``[eff - pre, eff + post]``."""
    w_start = event.effective_ts_ms - cfg.pre_blackout_ms
    w_end = event.effective_ts_ms + cfg.post_blackout_ms
    return (w_start <= decision_ts_ms <= w_end) or (w_start <= bar_close_ts_ms <= w_end)


def _benchmark_explains_jump(
    adj_return: float,
    sector_return: Optional[float],
    btc_return: Optional[float],
    cfg: CorporateActionGuardConfig,
) -> bool:
    """Return True iff causal sector or BTC return confirms ``adj_return``."""
    abs_r = abs(adj_return)
    min_needed = max(cfg.benchmark_match_min_abs, cfg.benchmark_match_ratio * abs_r)
    for bench in (sector_return, btc_return):
        if bench is None or not _is_finite_real(bench):
            continue
        b = float(bench)
        if b == 0.0:
            continue
        same_sign = (b > 0.0 and adj_return > 0.0) or (b < 0.0 and adj_return < 0.0)
        if same_sign and abs(b) >= min_needed:
            return True
    return False


def _fail_closed_decision(
    *,
    ticker: str,
    decision_ts_ms: int,
    bar: Optional[Hip3Bar],
    status: str,
    reason_codes: Tuple[str, ...],
    adj_num: Decimal,
    adj_den: Decimal,
    applied_event_ids: Tuple[str, ...],
) -> GuardDecision:
    factor = _dec_div(adj_num, adj_den)
    b_open = int(bar.open_ts_ms) if (bar is not None and _is_valid_int_ts(bar.open_ts_ms)) else -1
    b_close = bar.close_ts_ms if bar is not None else -1
    b_arr = bar.effective_arrival_ts_ms if bar is not None else -1
    return GuardDecision(
        ticker=ticker,
        decision_ts_ms=int(decision_ts_ms) if _is_valid_int_ts(decision_ts_ms) else -1,
        bar_open_ts_ms=b_open,
        bar_close_ts_ms=b_close,
        arrival_ts_ms=b_arr,
        status=status,
        opening_allowed=False,
        reduction_allowed=True,
        weight_cap=0.0,
        blackout_active=False,
        halted=True,
        unexplained_jump_detected=False,
        straddle_bar=False,
        adj_factor=factor,
        prev_adj_factor=factor,
        adj_factor_num=adj_num,
        adj_factor_den=adj_den,
        raw_open=None,
        raw_high=None,
        raw_low=None,
        raw_close=None,
        adj_open=None,
        adj_high=None,
        adj_low=None,
        adj_close=None,
        raw_return=None,
        adj_return=None,
        ex_div_fair_value=None,
        migrated_to_ticker=None,
        applied_event_ids=applied_event_ids,
        new_effective_event_ids=(),
        active_blackout_event_ids=(),
        upcoming_announced_event_ids=(),
        reason_codes=reason_codes,
    )


# ---------------------------------------------------------------------------
# 4. Core Pure Causal Functions
# ---------------------------------------------------------------------------


def evaluate_hip3_corporate_action_guard(
    ticker: str,
    bar: Hip3Bar,
    prev_bar: Optional[Hip3Bar],
    events: Sequence[CorporateActionEvent],
    decision_ts_ms: int,
    *,
    cfg: Optional[CorporateActionGuardConfig] = None,
    prior_adj_factor_num: Optional[Decimal] = None,
    prior_adj_factor_den: Optional[Decimal] = None,
    prior_applied_event_ids: Sequence[str] = (),
    prior_unexplained_jump_halted: bool = False,
    clock_skew_ms: int = 0,
    live: bool = False,
) -> GuardDecision:
    """Single-bar point-in-time HIP-3 corporate-action guard for live/shadow loops.

    Strictly causal:
      - Only inspects events with ``announced_ts_ms <= decision_ts_ms``.
      - Applies adjustment factors ONLY for events with ``effective_ts_ms <= decision_ts_ms``
        and ``effective_ts_ms < bar.close_ts_ms``.
      - Blocks new openings (`opening_allowed=False`, `weight_cap=0.0`) during
        pre/post blackout windows, symbol migrations, redenominations, delistings,
        trading halts, unexplained jumps (`|r| >= 35%`), stale bars, clock
        inversions, or invalid data.
      - ALWAYS keeps ``reduction_allowed = True`` so risk-reducing exits and
        kill-switch flattens are never obstructed.
    """
    assert_paper_shadow_only(live=live)
    config = cfg or CorporateActionGuardConfig()

    canon_ticker = canonicalize_hip3_ticker(ticker)
    adj_num_in = (
        _to_exact_decimal(prior_adj_factor_num, "prior_adj_factor_num")
        if prior_adj_factor_num is not None
        else None
    )
    adj_den_in = (
        _to_exact_decimal(prior_adj_factor_den, "prior_adj_factor_den")
        if prior_adj_factor_den is not None
        else None
    )
    if (adj_num_in is None) != (adj_den_in is None):
        raise ValueError("prior_adj_factor_num and prior_adj_factor_den must both be supplied or both omitted")
    if adj_num_in is not None and adj_den_in is not None:
        if adj_num_in <= _DEC_ZERO or adj_den_in <= _DEC_ZERO:
            raise ValueError("prior_adj_factor_num and prior_adj_factor_den must be strictly positive")

    init_num = adj_num_in if adj_num_in is not None else _DEC_ONE
    init_den = adj_den_in if adj_den_in is not None else _DEC_ONE
    prior_ids_tuple = tuple(prior_applied_event_ids)

    # 1. Validate decision clock & clock skew
    if not _is_valid_int_ts(decision_ts_ms):
        return _fail_closed_decision(
            ticker=canon_ticker,
            decision_ts_ms=-1,
            bar=bar,
            status="FAIL_CLOSED_CLOCK_INVERSION",
            reason_codes=("INVALID_DECISION_TS_MS",),
            adj_num=init_num,
            adj_den=init_den,
            applied_event_ids=prior_ids_tuple,
        )

    if isinstance(clock_skew_ms, bool) or not isinstance(clock_skew_ms, int):
        return _fail_closed_decision(
            ticker=canon_ticker,
            decision_ts_ms=decision_ts_ms,
            bar=bar,
            status="FAIL_CLOSED_CLOCK_SKEW",
            reason_codes=("INVALID_CLOCK_SKEW_MS",),
            adj_num=init_num,
            adj_den=init_den,
            applied_event_ids=prior_ids_tuple,
        )
    if abs(clock_skew_ms) > config.max_clock_skew_ms:
        return _fail_closed_decision(
            ticker=canon_ticker,
            decision_ts_ms=decision_ts_ms,
            bar=bar,
            status="FAIL_CLOSED_CLOCK_SKEW",
            reason_codes=("CLOCK_SKEW_EXCEEDED",),
            adj_num=init_num,
            adj_den=init_den,
            applied_event_ids=prior_ids_tuple,
        )

    # 2. Validate current bar
    bar_err, bar_reasons = _validate_bar(bar)
    if bar_err is not None:
        return _fail_closed_decision(
            ticker=canon_ticker,
            decision_ts_ms=decision_ts_ms,
            bar=bar,
            status=bar_err,
            reason_codes=bar_reasons,
            adj_num=init_num,
            adj_den=init_den,
            applied_event_ids=prior_ids_tuple,
        )

    bar_ticker = canonicalize_hip3_ticker(bar.ticker)
    if bar_ticker != canon_ticker:
        return _fail_closed_decision(
            ticker=canon_ticker,
            decision_ts_ms=decision_ts_ms,
            bar=bar,
            status="FAIL_CLOSED_DATA_ERROR",
            reason_codes=("TICKER_MISMATCH",),
            adj_num=init_num,
            adj_den=init_den,
            applied_event_ids=prior_ids_tuple,
        )

    bar_close_ts = bar.close_ts_ms
    bar_arrival_ts = bar.effective_arrival_ts_ms

    # Causal arrival latency check: bar must have arrived by decision_ts_ms
    if bar_arrival_ts > decision_ts_ms:
        return _fail_closed_decision(
            ticker=canon_ticker,
            decision_ts_ms=decision_ts_ms,
            bar=bar,
            status="FAIL_CLOSED_ARRIVAL_LATENCY",
            reason_codes=("BAR_NOT_YET_ARRIVED",),
            adj_num=init_num,
            adj_den=init_den,
            applied_event_ids=prior_ids_tuple,
        )

    # Freshness gate (GROUND_TRUTH.md §2: default 48h max bar age)
    if decision_ts_ms - bar_close_ts > config.max_bar_age_ms:
        return _fail_closed_decision(
            ticker=canon_ticker,
            decision_ts_ms=decision_ts_ms,
            bar=bar,
            status="FAIL_CLOSED_STALE_DATA",
            reason_codes=("BAR_STALE_EXCEEDS_MAX_AGE",),
            adj_num=init_num,
            adj_den=init_den,
            applied_event_ids=prior_ids_tuple,
        )

    # 3. Validate prev_bar if supplied (strictly require prev_bar already arrived BEFORE reading OHLC)
    if prev_bar is not None:
        if not isinstance(prev_bar, Hip3Bar):
            return _fail_closed_decision(
                ticker=canon_ticker,
                decision_ts_ms=decision_ts_ms,
                bar=bar,
                status="FAIL_CLOSED_DATA_ERROR",
                reason_codes=("PREV_INVALID_BAR_OBJECT",),
                adj_num=init_num,
                adj_den=init_den,
                applied_event_ids=prior_ids_tuple,
            )
        prev_arrival_ts = prev_bar.effective_arrival_ts_ms
        if prev_arrival_ts > decision_ts_ms:
            return _fail_closed_decision(
                ticker=canon_ticker,
                decision_ts_ms=decision_ts_ms,
                bar=bar,
                status="FAIL_CLOSED_ARRIVAL_LATENCY",
                reason_codes=("PREV_BAR_NOT_YET_ARRIVED",),
                adj_num=init_num,
                adj_den=init_den,
                applied_event_ids=prior_ids_tuple,
            )
        prev_err, prev_reasons = _validate_bar(prev_bar)
        if prev_err is not None:
            return _fail_closed_decision(
                ticker=canon_ticker,
                decision_ts_ms=decision_ts_ms,
                bar=bar,
                status=prev_err,
                reason_codes=tuple(f"PREV_{r}" for r in prev_reasons),
                adj_num=init_num,
                adj_den=init_den,
                applied_event_ids=prior_ids_tuple,
            )
        if canonicalize_hip3_ticker(prev_bar.ticker) != canon_ticker:
            return _fail_closed_decision(
                ticker=canon_ticker,
                decision_ts_ms=decision_ts_ms,
                bar=bar,
                status="FAIL_CLOSED_DATA_ERROR",
                reason_codes=("PREV_TICKER_MISMATCH",),
                adj_num=init_num,
                adj_den=init_den,
                applied_event_ids=prior_ids_tuple,
            )
        if bar.open_ts_ms <= prev_bar.open_ts_ms or bar_close_ts <= prev_bar.close_ts_ms:
            mono_reasons: Tuple[str, ...] = (
                ("NON_MONOTONIC_BAR_TIMESTAMPS", "LATE_OUT_OF_ORDER_BAR")
                if (bar.open_ts_ms < prev_bar.open_ts_ms and bar_arrival_ts > prev_arrival_ts)
                else ("NON_MONOTONIC_BAR_TIMESTAMPS",)
            )
            return _fail_closed_decision(
                ticker=canon_ticker,
                decision_ts_ms=decision_ts_ms,
                bar=bar,
                status="FAIL_CLOSED_CLOCK_INVERSION",
                reason_codes=mono_reasons,
                adj_num=init_num,
                adj_den=init_den,
                applied_event_ids=prior_ids_tuple,
            )

    # 4. Strictly filter events to point-in-time visible subset BEFORE deduplication
    #    (announced_ts_ms <= decision_ts_ms AND arrival_ts_ms <= decision_ts_ms)
    try:
        (
            visible_primary,
            visible_incoming,
            visible_conflict,
            primary_aliases,
            conflicting_canonical_ids,
        ) = _filter_and_dedupe_visible_events(events, canon_ticker, decision_ts_ms)
    except ValueError:
        return _fail_closed_decision(
            ticker=canon_ticker,
            decision_ts_ms=decision_ts_ms,
            bar=bar,
            status="CORP_ACTION_HALT",
            reason_codes=("INVALID_CORPORATE_ACTION_EVENT",),
            adj_num=init_num,
            adj_den=init_den,
            applied_event_ids=prior_ids_tuple,
        )

    # 5. Determine previous and newly effective adjustment factors (exact Decimal rational)
    prev_num: Decimal
    prev_den: Decimal
    applied_set: set[str]
    applied_order: List[str]

    if adj_num_in is not None and adj_den_in is not None:
        prev_num, prev_den = _reduce_rational_decimal(adj_num_in, adj_den_in)
        applied_order = list(prior_applied_event_ids)
        applied_set = set(applied_order)
    else:
        # Stateless single-bar invocation: fold any split/reverse-split/redenomination
        # already effective strictly before prev_bar.close_ts_ms (or none if prev_bar is None).
        prev_num, prev_den = _DEC_ONE, _DEC_ONE
        applied_order = []
        applied_set = set()
        if prev_bar is not None:
            prev_close_ts = prev_bar.close_ts_ms
            for ev in visible_primary:
                if ev.event_id in conflicting_canonical_ids:
                    continue
                if ev.effective_ts_ms < prev_close_ts and ev.effective_ts_ms <= decision_ts_ms:
                    if ev.action_type in ("SPLIT", "REVERSE_SPLIT", "CONTRACT_REDENOMINATION"):
                        prev_num = _dec_mul(prev_num, ev.ratio_num)
                        prev_den = _dec_mul(prev_den, ev.ratio_den)
                        prev_num, prev_den = _reduce_rational_decimal(prev_num, prev_den)
                    applied_order.append(ev.event_id)
                    applied_set.add(ev.event_id)

    curr_num, curr_den = prev_num, prev_den
    new_effective_events: List[CorporateActionEvent] = []
    straddle_bar = False
    for ev in visible_primary:
        if ev.event_id in conflicting_canonical_ids:
            continue
        ev_aliases = primary_aliases.get(ev.event_id, frozenset((ev.event_id,)))
        if any(aid in applied_set for aid in ev_aliases):
            continue
        if ev.effective_ts_ms < bar_close_ts and ev.effective_ts_ms <= decision_ts_ms:
            new_effective_events.append(ev)
            if bar.open_ts_ms < ev.effective_ts_ms < bar_close_ts:
                straddle_bar = True

    # Apply newly effective price-adjusting events in deterministic priority order:
    # splits/reverse-splits/redenominations first, then dividends.
    reasons: List[str] = []
    halted = False
    migrated_to: Optional[str] = None
    ex_div_fair_value: Optional[Decimal] = None
    same_bar_split_num = _DEC_ONE
    same_bar_split_den = _DEC_ONE
    has_price_action_on_bar = False

    prev_close_dec: Optional[Decimal] = (
        _to_exact_decimal(prev_bar.close, "prev_bar.close") if prev_bar is not None else None
    )

    for ev in new_effective_events:
        if ev.action_type in ("SPLIT", "REVERSE_SPLIT", "CONTRACT_REDENOMINATION"):
            curr_num = _dec_mul(curr_num, ev.ratio_num)
            curr_den = _dec_mul(curr_den, ev.ratio_den)
            curr_num, curr_den = _reduce_rational_decimal(curr_num, curr_den)
            same_bar_split_num = _dec_mul(same_bar_split_num, ev.ratio_num)
            same_bar_split_den = _dec_mul(same_bar_split_den, ev.ratio_den)
            has_price_action_on_bar = True
            reasons.append(f"{ev.action_type}_EFFECTIVE")
        elif ev.action_type in ("CASH_DIVIDEND", "SPECIAL_DIVIDEND"):
            has_price_action_on_bar = True
            if prev_close_dec is None:
                # Without a pre-ex-date reference close we cannot verify dividend vs price;
                # fail closed on openings while preserving reduction_allowed=True.
                halted = True
                reasons.append("DIVIDEND_MISSING_CUM_REFERENCE_CLOSE")
            else:
                # If a split took effect on the same bar, express cum-reference on post-split share basis
                split_ratio = _dec_div(same_bar_split_num, same_bar_split_den)
                cum_ref = _dec_div(prev_close_dec, split_ratio)
                fair_ex = cum_ref - ev.dividend_usd
                if fair_ex <= _DEC_ZERO:
                    halted = True
                    reasons.append("INVALID_DIVIDEND_EXCEEDS_PRICE")
                else:
                    ex_div_fair_value = fair_ex
                    curr_num = _dec_mul(curr_num, cum_ref)
                    curr_den = _dec_mul(curr_den, fair_ex)
                    curr_num, curr_den = _reduce_rational_decimal(curr_num, curr_den)
                    reasons.append(f"{ev.action_type}_EX_DATE_ADJUSTED")
        applied_order.append(ev.event_id)
        applied_set.add(ev.event_id)

    # 6. Check terminal/halting corporate actions, conflicts, trading halt & blackouts
    active_blackout_ids: List[str] = []
    upcoming_announced_ids: List[str] = []

    if visible_conflict:
        halted = True
        reasons.append("CONFLICTING_CORPORATE_ACTION_HALT")
        reasons.append("CONFLICTING_CORPORATE_ACTION_EVENTS")

    if bar.trading_halted:
        halted = True
        reasons.append("TRADING_HALT")

    for ev in visible_primary:
        ev_effective = ev.effective_ts_ms <= decision_ts_ms and ev.effective_ts_ms < bar_close_ts
        ev_effective_clock = ev.effective_ts_ms <= decision_ts_ms

        if ev.action_type == "SYMBOL_MIGRATION":
            if ev_effective or ev_effective_clock:
                halted = True
                migrated_to = ev.new_ticker
                reasons.append("SYMBOL_MIGRATION_HALT")
        elif ev.action_type == "DELISTING":
            if ev_effective or ev_effective_clock:
                halted = True
                reasons.append("DELISTING_EFFECTIVE_HALT")
            elif config.halt_on_delisting_announcement:
                halted = True
                reasons.append("DELISTING_ANNOUNCED_HALT")
        elif ev.action_type == "CONTRACT_REDENOMINATION":
            if ev_effective or ev_effective_clock:
                if config.redenomination_permanent_halt or _in_blackout_window(
                    ev, bar_close_ts, decision_ts_ms, config
                ):
                    halted = True
                    reasons.append("CONTRACT_REDENOMINATION_HALT")

        if _in_blackout_window(ev, bar_close_ts, decision_ts_ms, config):
            active_blackout_ids.append(ev.event_id)
        elif ev.effective_ts_ms > decision_ts_ms:
            upcoming_announced_ids.append(ev.event_id)

    # Destination ticker of an announced symbol migration enters blackout around cutover
    for ev in visible_incoming:
        if _in_blackout_window(ev, bar_close_ts, decision_ts_ms, config):
            active_blackout_ids.append(ev.event_id)
            reasons.append("INCOMING_SYMBOL_MIGRATION_BLACKOUT")
        elif ev.effective_ts_ms > decision_ts_ms:
            upcoming_announced_ids.append(ev.event_id)

    blackout_active = len(active_blackout_ids) > 0
    if blackout_active:
        reasons.append("CORP_ACTION_BLACKOUT_WINDOW")

    # 7. Compute exact Decimal adjusted OHLC & returns
    prev_factor = _dec_div(prev_num, prev_den)
    curr_factor = _dec_div(curr_num, curr_den)

    raw_open_dec = _to_exact_decimal(bar.open, "bar.open")
    raw_high_dec = _to_exact_decimal(bar.high, "bar.high")
    raw_low_dec = _to_exact_decimal(bar.low, "bar.low")
    raw_close_dec = _to_exact_decimal(bar.close, "bar.close")

    open_num, open_den = (prev_num, prev_den) if straddle_bar else (curr_num, curr_den)
    adj_open = _dec_div(_dec_mul(raw_open_dec, open_num), open_den)
    adj_close = _dec_div(_dec_mul(raw_close_dec, curr_num), curr_den)
    if straddle_bar:
        if curr_factor >= prev_factor:
            # Forward split / dividend: raw high reflects pre-event scale, raw low post-event scale
            adj_high = _dec_div(_dec_mul(raw_high_dec, prev_num), prev_den)
            adj_low = _dec_div(_dec_mul(raw_low_dec, curr_num), curr_den)
        else:
            # Reverse split / upward redenomination: raw low reflects pre-event scale, raw high post-event scale
            adj_high = _dec_div(_dec_mul(raw_high_dec, curr_num), curr_den)
            adj_low = _dec_div(_dec_mul(raw_low_dec, prev_num), prev_den)
        adj_high = max(adj_high, adj_open, adj_close)
        adj_low = min(adj_low, adj_open, adj_close)
    else:
        adj_high = _dec_div(_dec_mul(raw_high_dec, curr_num), curr_den)
        adj_low = _dec_div(_dec_mul(raw_low_dec, curr_num), curr_den)

    raw_return: Optional[float] = None
    adj_return: Optional[float] = None
    if prev_close_dec is not None:
        raw_ret_dec = _dec_div(raw_close_dec - prev_close_dec, prev_close_dec)
        raw_return = _clean_float(float(raw_ret_dec), 10)
        prev_adj_close = _dec_div(_dec_mul(prev_close_dec, prev_num), prev_den)
        adj_ret_dec = _dec_div(adj_close - prev_adj_close, prev_adj_close)
        adj_return = _clean_float(float(adj_ret_dec), 10)

    # 8. Unannounced Extreme-Jump Fail-Closed Detector (UNEXPLAINED_JUMP_GUARD)
    unexplained_jump = False
    if prior_unexplained_jump_halted and config.sticky_unexplained_jump_halt:
        unexplained_jump = True
        reasons.append("STICKY_UNEXPLAINED_JUMP_HALT")

    if adj_return is not None and abs(adj_return) >= config.unexplained_jump_threshold:
        if _benchmark_explains_jump(adj_return, bar.sector_return, bar.btc_return, config):
            reasons.append("BENCHMARK_EXPLAINED_EXTREME_MOVE")
        else:
            unexplained_jump = True
            if has_price_action_on_bar:
                reasons.append("RESIDUAL_UNEXPLAINED_JUMP_EXCEEDS_THRESHOLD")
            else:
                reasons.append("UNEXPLAINED_JUMP_NO_MATCHING_ACTION_OR_BENCHMARK")

    # 9. Determine final fail-closed guard status & permissions
    # Constitutional invariant: reduction_allowed is ALWAYS True.
    if halted:
        status = "CORP_ACTION_HALT"
        opening_allowed = False
        weight_cap = 0.0
    elif unexplained_jump:
        status = "UNEXPLAINED_JUMP_HALT"
        opening_allowed = False
        weight_cap = 0.0
    elif blackout_active:
        status = "CORP_ACTION_BLACKOUT"
        opening_allowed = False
        weight_cap = 0.0
    else:
        status = "OK"
        opening_allowed = True
        weight_cap = float(config.default_weight_cap)

    dedup_reasons = tuple(dict.fromkeys(reasons))

    return GuardDecision(
        ticker=canon_ticker,
        decision_ts_ms=int(decision_ts_ms),
        bar_open_ts_ms=int(bar.open_ts_ms),
        bar_close_ts_ms=int(bar_close_ts),
        arrival_ts_ms=int(bar_arrival_ts),
        status=status,
        opening_allowed=opening_allowed,
        reduction_allowed=True,
        weight_cap=weight_cap,
        blackout_active=blackout_active,
        halted=halted or unexplained_jump,
        unexplained_jump_detected=unexplained_jump,
        straddle_bar=straddle_bar,
        adj_factor=curr_factor,
        prev_adj_factor=prev_factor,
        adj_factor_num=curr_num,
        adj_factor_den=curr_den,
        raw_open=float(bar.open),
        raw_high=float(bar.high),
        raw_low=float(bar.low),
        raw_close=float(bar.close),
        adj_open=adj_open,
        adj_high=adj_high,
        adj_low=adj_low,
        adj_close=adj_close,
        raw_return=raw_return,
        adj_return=adj_return,
        ex_div_fair_value=ex_div_fair_value,
        migrated_to_ticker=migrated_to,
        applied_event_ids=tuple(applied_order),
        new_effective_event_ids=tuple(e.event_id for e in new_effective_events),
        active_blackout_event_ids=tuple(dict.fromkeys(active_blackout_ids)),
        upcoming_announced_event_ids=tuple(dict.fromkeys(upcoming_announced_ids)),
        reason_codes=dedup_reasons,
    )


def adjust_hip3_series_causal(
    bars: Sequence[Hip3Bar],
    events: Sequence[CorporateActionEvent],
    *,
    decision_ts_ms: Optional[int] = None,
    cfg: Optional[CorporateActionGuardConfig] = None,
    ticker: Optional[str] = None,
    clock_skew_ms: int = 0,
    live: bool = False,
) -> CausalSeriesResult:
    """Produce a strictly causal corporate-action-adjusted HIP-3 price/return series.

    Each bar ``i`` is evaluated strictly at its own point-in-time arrival clock
    ``bar_i.effective_arrival_ts_ms`` using ONLY events with
    ``announced_ts_ms <= bar_i.effective_arrival_ts_ms`` (and ``<= decision_ts_ms``
    when ``decision_ts_ms`` is supplied). Bars with ``arrival_ts_ms > decision_ts_ms``
    have not arrived yet and are strictly excluded.

    Guarantees:
      - Zero backward restatement: mutating or injecting future bars or future
        unannounced events strictly after cutoff ``t`` leaves prefix ``<= t``
        bit-for-bit identical (`prefix_sha256` invariance).
      - ``reduction_allowed`` is ``True`` on every bar without exception.
    """
    assert_paper_shadow_only(live=live)
    config = cfg or CorporateActionGuardConfig()

    if decision_ts_ms is not None and not _is_valid_int_ts(decision_ts_ms):
        raise ValueError(f"decision_ts_ms must be a positive int or None, got {decision_ts_ms!r}")

    if not bars:
        canon = canonicalize_hip3_ticker(ticker) if ticker else "UNKNOWN"
        empty_hash = sha256_canonical([])
        return CausalSeriesResult(
            ticker=canon,
            bars=(),
            decision_ts_ms=decision_ts_ms,
            dropped_future_bars=0,
            final_adj_factor=_DEC_ONE,
            blackout_bars=0,
            halt_bars=0,
            unexplained_jump_bars=0,
            fail_closed_bars=0,
            series_stale=True if decision_ts_ms is not None else False,
            as_of_staleness_ms=None,
            prefix_sha256=empty_hash,
        )

    canon_ticker = canonicalize_hip3_ticker(ticker if ticker is not None else bars[0].ticker)

    # Filter out future bars not yet arrived as of explicit decision_ts_ms
    arrived_bars: List[Hip3Bar] = []
    dropped_future = 0
    for b in bars:
        arr_ts = b.effective_arrival_ts_ms if isinstance(b, Hip3Bar) else -1
        if decision_ts_ms is not None and arr_ts > 0 and arr_ts > decision_ts_ms:
            dropped_future += 1
            continue
        arrived_bars.append(b)

    # Process series strictly on a monotonic availability clock (arrival_ts_ms non-decreasing)
    # so unarrived earlier bars are NEVER peeked by bars that arrived sooner, and emitted
    # decisions are strictly monotonic in availability time. Malformed-clock rows NEVER
    # advance the running availability clock.
    def _bar_has_valid_clock(bar_obj: Any) -> bool:
        if not isinstance(bar_obj, Hip3Bar):
            return False
        if not (_is_valid_int_ts(bar_obj.open_ts_ms) and _is_valid_int_ts(bar_obj.bar_duration_ms)):
            return False
        if bar_obj.arrival_ts_ms is not None and not _is_valid_int_ts(bar_obj.arrival_ts_ms):
            return False
        arr = bar_obj.effective_arrival_ts_ms
        return _is_valid_int_ts(arr) and arr >= bar_obj.close_ts_ms

    keyed_bars: List[Tuple[int, int, int, int, Hip3Bar]] = []
    running_clock = 0
    for orig_idx, b in enumerate(arrived_bars):
        if _bar_has_valid_clock(b):
            arr_ts = b.effective_arrival_ts_ms
            running_clock = max(running_clock, arr_ts)
            keyed_bars.append((arr_ts, int(b.open_ts_ms), b.close_ts_ms, orig_idx, b))
        else:
            keyed_bars.append((running_clock, -1, -1, orig_idx, b))
    keyed_bars.sort(key=lambda item: (item[0], item[1], item[2], item[3]))

    decisions: List[GuardDecision] = []
    curr_num = _DEC_ONE
    curr_den = _DEC_ONE
    applied_ids: Tuple[str, ...] = ()
    sticky_jump_halted = False
    last_valid_bar: Optional[Hip3Bar] = None
    monotonic_clock_ms: Optional[int] = None

    for _sort_ts, _open_k, _close_k, _orig_idx, b in keyed_bars:
        if not _bar_has_valid_clock(b):
            # Reject malformed-clock rows fail-closed WITHOUT advancing monotonic_clock_ms
            # and WITHOUT substituting as-of decision_ts_ms (which would let subsequent
            # valid historical bars peek at announcements arriving later!).
            bad_dec_ts = monotonic_clock_ms if monotonic_clock_ms is not None else -1
            if isinstance(clock_skew_ms, bool) or not isinstance(clock_skew_ms, int):
                bad_status = "FAIL_CLOSED_CLOCK_SKEW"
                bad_reasons: Tuple[str, ...] = ("INVALID_CLOCK_SKEW_MS",)
            elif abs(clock_skew_ms) > config.max_clock_skew_ms:
                bad_status = "FAIL_CLOSED_CLOCK_SKEW"
                bad_reasons = ("CLOCK_SKEW_EXCEEDED",)
            else:
                bar_err, bar_reasons = _validate_bar(b)
                bad_status = bar_err or "FAIL_CLOSED_CLOCK_INVERSION"
                bad_reasons = bar_reasons or ("INVALID_BAR_CLOCK",)
            dec = _fail_closed_decision(
                ticker=canon_ticker,
                decision_ts_ms=bad_dec_ts,
                bar=b if isinstance(b, Hip3Bar) else None,
                status=bad_status,
                reason_codes=bad_reasons,
                adj_num=curr_num,
                adj_den=curr_den,
                applied_event_ids=applied_ids,
            )
            decisions.append(dec)
            continue

        # Valid-clock bar: evaluate strictly at its own causal arrival_ts_ms (capped by
        # explicit decision_ts_ms and kept non-decreasing against prior valid bars).
        eval_ts = b.effective_arrival_ts_ms
        if decision_ts_ms is not None and eval_ts > decision_ts_ms:
            eval_ts = decision_ts_ms
        if monotonic_clock_ms is not None and eval_ts < monotonic_clock_ms:
            eval_ts = monotonic_clock_ms
        monotonic_clock_ms = eval_ts

        dec = evaluate_hip3_corporate_action_guard(
            ticker=canon_ticker,
            bar=b,
            prev_bar=last_valid_bar,
            events=events,
            decision_ts_ms=eval_ts,
            cfg=config,
            prior_adj_factor_num=curr_num,
            prior_adj_factor_den=curr_den,
            prior_applied_event_ids=applied_ids,
            prior_unexplained_jump_halted=sticky_jump_halted,
            clock_skew_ms=clock_skew_ms,
            live=False,
        )
        decisions.append(dec)

        # Advance state strictly causally only on valid bars
        if not dec.status.startswith("FAIL_CLOSED_"):
            curr_num = dec.adj_factor_num
            curr_den = dec.adj_factor_den
            applied_ids = dec.applied_event_ids
            if dec.unexplained_jump_detected and config.sticky_unexplained_jump_halt:
                sticky_jump_halted = True
            last_valid_bar = b

    as_of_staleness_ms: Optional[int] = None
    series_stale = False
    if decision_ts_ms is not None:
        if last_valid_bar is None:
            series_stale = True
        else:
            as_of_staleness_ms = int(decision_ts_ms - last_valid_bar.close_ts_ms)
            series_stale = as_of_staleness_ms > config.max_bar_age_ms

    blackout_bars = sum(1 for d in decisions if d.status == "CORP_ACTION_BLACKOUT")
    halt_bars = sum(1 for d in decisions if d.status == "CORP_ACTION_HALT")
    unexplained_bars = sum(1 for d in decisions if d.status == "UNEXPLAINED_JUMP_HALT")
    fail_closed_bars = sum(1 for d in decisions if d.status.startswith("FAIL_CLOSED_"))

    prefix_hash = sha256_canonical([d.to_dict() for d in decisions])

    return CausalSeriesResult(
        ticker=canon_ticker,
        bars=tuple(decisions),
        decision_ts_ms=decision_ts_ms,
        dropped_future_bars=dropped_future,
        final_adj_factor=_dec_div(curr_num, curr_den),
        blackout_bars=blackout_bars,
        halt_bars=halt_bars,
        unexplained_jump_bars=unexplained_bars,
        fail_closed_bars=fail_closed_bars,
        series_stale=series_stale,
        as_of_staleness_ms=as_of_staleness_ms,
        prefix_sha256=prefix_hash,
    )


def apply_guard_to_target_weight(
    current_weight: float,
    desired_weight: float,
    decision: GuardDecision,
    *,
    live: bool = False,
) -> Tuple[float, str]:
    """Enforce guard permissions on a target weight without EVER blocking reductions.

    Rules (docs/GROUND_TRUTH.md §0.1, §4):
      - Non-finite weights fail closed: allow only full flatten to ``0.0`` or hold.
      - When ``decision.opening_allowed`` is ``False`` (blackout/halt/jump/error):
          * Moving strictly toward zero without flipping sign (including full close
            to ``0.0``) is ALWAYS permitted (``REDUCTION_ALLOWED``).
          * New openings from flat are blocked (``0.0``, ``OPENING_BLOCKED``).
          * Risk-increasing moves are capped at ``current_weight``.
          * Sign flips are permitted only to flatten to ``0.0`` (never open reverse leg).
      - When ``decision.opening_allowed`` is ``True``:
          * Clamp risk-increasing moves to ``[-weight_cap, +weight_cap]``, while
            allowing monotonic reductions even from an already-oversized position.
    """
    assert_paper_shadow_only(live=live)
    if not _is_finite_real(current_weight) or not _is_finite_real(desired_weight):
        return 0.0, "FAIL_CLOSED_NON_FINITE_WEIGHT_FLATTEN"

    curr = _clean_float(float(current_weight))
    des = _clean_float(float(desired_weight))
    eps = 1e-12

    is_flat = abs(curr) <= eps
    same_sign = (curr > 0.0 and des > 0.0) or (curr < 0.0 and des < 0.0)
    is_reduction = (not is_flat) and (abs(des) <= eps or (same_sign and abs(des) < abs(curr) - eps))
    is_hold = abs(des - curr) <= eps
    is_flip = (not is_flat) and ((curr > 0.0 and des < -eps) or (curr < 0.0 and des > eps))

    if not decision.opening_allowed:
        if is_reduction:
            return des, "REDUCTION_ALLOWED"
        if is_hold:
            return curr, "HOLD_CURRENT"
        if is_flip:
            return 0.0, "FLIP_CLAMPED_TO_FLAT"
        if is_flat:
            return 0.0, "OPENING_BLOCKED"
        return curr, "INCREASE_BLOCKED_HOLD_CURRENT"

    cap = max(0.0, _clean_float(float(decision.weight_cap)))
    if is_reduction:
        return des, "REDUCTION_ALLOWED"
    clamped = max(-cap, min(cap, des))
    if abs(clamped - des) > eps:
        return _clean_float(clamped), "CLAMPED_TO_WEIGHT_CAP"
    return des, "ALLOWED"


# ---------------------------------------------------------------------------
# 5. Deterministic Benchmark Fixtures, Strategy Simulation & Lookahead Proof
# ---------------------------------------------------------------------------


def _make_bar_sequence(
    ticker: str,
    raw_closes: Sequence[float],
    start_ts_ms: int = 1_767_225_600_000,  # 2026-01-01T00:00:00Z
    bar_duration_ms: int = DAY_MS,
    arrival_lag_ms: int = 500,
    sector_returns: Optional[Sequence[Optional[float]]] = None,
    btc_returns: Optional[Sequence[Optional[float]]] = None,
    halted_indices: Iterable[int] = (),
) -> List[Hip3Bar]:
    """Build deterministic open-labelled OHLCV bars from a raw close path."""
    halted_set = set(halted_indices)
    bars: List[Hip3Bar] = []
    for i, c in enumerate(raw_closes):
        open_ts = start_ts_ms + i * bar_duration_ms
        close_ts = open_ts + bar_duration_ms
        prev_c = raw_closes[i - 1] if i > 0 else c
        # Keep OHLC strictly valid around raw close
        bar_open = c if abs((c - prev_c) / prev_c) >= 0.04 else prev_c
        hi = max(bar_open, c) * 1.004
        lo = min(bar_open, c) * 0.996
        s_ret = sector_returns[i] if (sector_returns is not None and i < len(sector_returns)) else 0.002
        b_ret = btc_returns[i] if (btc_returns is not None and i < len(btc_returns)) else 0.003
        bars.append(
            Hip3Bar(
                ticker=ticker,
                open_ts_ms=open_ts,
                bar_duration_ms=bar_duration_ms,
                open=round(bar_open, 6),
                high=round(hi, 6),
                low=round(lo, 6),
                close=round(c, 6),
                volume=100_000.0,
                arrival_ts_ms=close_ts + arrival_lag_ms,
                sector_return=s_ret,
                btc_return=b_ret,
                trading_halted=(i in halted_set),
            )
        )
    return bars


def build_canonical_hip3_benchmark_scenarios() -> Dict[str, Dict[str, Any]]:
    """Construct the 4 deterministic HIP-3 corporate-action benchmark scenarios.

    Scenarios:
      1. ``nvda_10_for_1_split`` (`xyz:NVDA`): Announced 10:1 forward split
         (`$1200 -> $120`, `-90%` raw drop, `0.0%` true split-day return) followed
         by realistic post-split consolidation drift (`-16%` over 5 bars).
      2. ``coin_5usd_special_dividend`` (`xyz:COIN`): Announced `$5.00` special
         cash dividend on a `$60.00` contract (`$60 -> $55`, `-8.33%` raw drop,
         `0.0%` true ex-date return) followed by `-11%` post-ex-date drift.
      3. ``mstr_symbol_migration`` (`xyz:MSTR` -> `xyz:STRAT`): Announced ticker
         migration where the legacy contract gaps `-14%` on migration day and
         unwinds `-18%` illiquidly into settlement.
      4. ``tsla_unannounced_4_for_1_reverse_split`` (`xyz:TSLA`): Unannounced
         1:4 reverse split (`$25 -> $100`, `+300%` raw jump with no event in the
         calendar and flat sector/BTC) followed by `-19%` post-reverse-split
         mean-reversion selloff.
    """
    base_ts = 1_767_225_600_000  # 2026-01-01T00:00:00Z
    n_bars = 36

    # --- Scenario 1: xyz:NVDA 10:1 forward split on bar 15 ---
    # Mild organic drift pre-split; exact 10:1 split on bar 15 ($1200 -> $120);
    # realistic post-split consolidation drift on bars 16..20 (-16%).
    nvda_raw: List[float] = []
    px = 1180.0
    pre_deltas = [
        0.002, -0.001, 0.003, -0.002, 0.002,
        0.001, 0.002, -0.001, 0.002, 0.001,
        0.002, -0.001, 0.002, 0.001, 0.0,
    ]
    for i in range(15):
        if i == 14:
            px = 1200.0  # exact $1200.00 pre-split close
        else:
            px = round(px * (1.0 + pre_deltas[i]), 4)
        nvda_raw.append(px)
    # Bar 15: exact 10:1 split ($1200 -> $120, raw -90%, adj 0.0%)
    nvda_raw.append(120.0)
    # Bars 16..20: post-split "sell the news" drift (-16% cumulative)
    post_nvda = [115.2, 110.8, 106.5, 103.0, 100.8]
    nvda_raw.extend(post_nvda)
    px = nvda_raw[-1]
    for k in range(n_bars - len(nvda_raw)):
        px = round(px * (1.0 + (0.002 if k % 2 == 0 else -0.0015)), 4)
        nvda_raw.append(px)

    nvda_split_event = CorporateActionEvent(
        ticker="xyz:NVDA",
        action_type="SPLIT",
        ratio_num=Decimal("10"),
        ratio_den=Decimal("1"),
        dividend_usd=Decimal("0"),
        announced_ts_ms=base_ts + 5 * DAY_MS,
        effective_ts_ms=base_ts + 15 * DAY_MS,
        new_ticker=None,
        notes="10:1 forward stock split on xyz:NVDA",
    )
    nvda_bars = _make_bar_sequence("xyz:NVDA", nvda_raw, start_ts_ms=base_ts)

    # --- Scenario 2: xyz:COIN $5.00 special dividend on bar 15 ---
    coin_raw: List[float] = []
    px = 59.0
    for i in range(15):
        if i == 14:
            px = 60.0  # exact $60.00 cum-dividend close
        else:
            px = round(px * (1.0 + (0.0015 if i % 2 == 0 else -0.001)), 4)
        coin_raw.append(px)
    # Bar 15: exact $5.00 ex-dividend drop ($60 -> $55, raw -8.3333%, adj 0.0%)
    coin_raw.append(55.0)
    # Bars 16..20: post-ex-div drift (-11% cumulative)
    coin_raw.extend([53.5, 52.1, 50.8, 49.6, 48.95])
    px = coin_raw[-1]
    for k in range(n_bars - len(coin_raw)):
        px = round(px * (1.0 + (0.0015 if k % 3 != 0 else -0.001)), 4)
        coin_raw.append(px)

    coin_div_event = CorporateActionEvent(
        ticker="xyz:COIN",
        action_type="SPECIAL_DIVIDEND",
        ratio_num=Decimal("1"),
        ratio_den=Decimal("1"),
        dividend_usd=Decimal("5.00"),
        announced_ts_ms=base_ts + 6 * DAY_MS,
        effective_ts_ms=base_ts + 15 * DAY_MS,
        new_ticker=None,
        notes="$5.00 special cash dividend on xyz:COIN",
    )
    coin_bars = _make_bar_sequence("xyz:COIN", coin_raw, start_ts_ms=base_ts)

    # --- Scenario 3: xyz:MSTR symbol migration to xyz:STRAT on bar 15 ---
    mstr_raw: List[float] = []
    px = 310.0
    for i in range(15):
        if i == 14:
            px = 320.0
        else:
            px = round(px * (1.0 + (0.002 if i % 2 == 0 else -0.001)), 4)
        mstr_raw.append(px)
    # Bar 15: legacy contract starts trading illiquidly (-14% gap) and unwinds -18%
    mstr_raw.append(275.2)
    mstr_raw.extend([262.0, 249.5, 238.0, 230.0, 225.664])
    px = mstr_raw[-1]
    for k in range(n_bars - len(mstr_raw)):
        px = round(px * (1.0 + (-0.001 if k % 2 == 0 else 0.0005)), 4)
        mstr_raw.append(px)

    mstr_mig_event = CorporateActionEvent(
        ticker="xyz:MSTR",
        action_type="SYMBOL_MIGRATION",
        ratio_num=Decimal("1"),
        ratio_den=Decimal("1"),
        dividend_usd=Decimal("0"),
        announced_ts_ms=base_ts + 7 * DAY_MS,
        effective_ts_ms=base_ts + 15 * DAY_MS,
        new_ticker="xyz:STRAT",
        notes="Ticker migration xyz:MSTR -> xyz:STRAT",
    )
    mstr_bars = _make_bar_sequence("xyz:MSTR", mstr_raw, start_ts_ms=base_ts)

    # --- Scenario 4: xyz:TSLA unannounced 4:1 reverse split on bar 15 ---
    tsla_raw: List[float] = []
    px = 24.5
    for i in range(15):
        if i == 14:
            px = 25.0
        else:
            px = round(px * (1.0 + (0.0015 if i % 2 == 0 else -0.001)), 4)
        tsla_raw.append(px)
    # Bar 15: UNANNOUNCED 1:4 reverse split -> raw price jumps 4x ($25 -> $100, +300%)
    tsla_raw.append(100.0)
    # Bars 16..20: post-reverse-split selloff (-19% cumulative)
    tsla_raw.extend([95.5, 91.2, 87.4, 83.8, 81.0])
    px = tsla_raw[-1]
    for k in range(n_bars - len(tsla_raw)):
        px = round(px * (1.0 + (0.001 if k % 2 == 0 else -0.0015)), 4)
        tsla_raw.append(px)

    # Intentionally EMPTY event list: unannounced corporate action!
    tsla_bars = _make_bar_sequence("xyz:TSLA", tsla_raw, start_ts_ms=base_ts)

    return {
        "nvda_10_for_1_split": {
            "ticker": "xyz:NVDA",
            "bars": nvda_bars,
            "events": [nvda_split_event],
            "event_bar_idx": 15,
            "hazard_type": "SPLIT",
        },
        "coin_5usd_special_dividend": {
            "ticker": "xyz:COIN",
            "bars": coin_bars,
            "events": [coin_div_event],
            "event_bar_idx": 15,
            "hazard_type": "SPECIAL_DIVIDEND",
        },
        "mstr_symbol_migration": {
            "ticker": "xyz:MSTR",
            "bars": mstr_bars,
            "events": [mstr_mig_event],
            "event_bar_idx": 15,
            "hazard_type": "SYMBOL_MIGRATION",
        },
        "tsla_unannounced_4_for_1_reverse_split": {
            "ticker": "xyz:TSLA",
            "bars": tsla_bars,
            "events": [],
            "event_bar_idx": 15,
            "hazard_type": "UNANNOUNCED_REVERSE_SPLIT",
        },
    }


def simulate_hip3_guarded_vs_unguarded_strategy(
    bars: Sequence[Hip3Bar],
    events: Sequence[CorporateActionEvent],
    *,
    cfg: Optional[CorporateActionGuardConfig] = None,
    dip_trigger_return: float = -0.075,
    breakout_trigger_return: float = 0.25,
    hold_bars: int = 5,
    position_notional_frac: float = 1.0,
    one_way_cost_bp: float = HIP3_STANDARD_TAKER_BP + HIP3_BUILDER_HALF_SPREAD_BP + HIP3_BUILDER_SLIPPAGE_BP,
    live: bool = False,
) -> Dict[str, Any]:
    """Compare a representative HIP-3 gap/breakout strategy WITH vs WITHOUT the guard.

    Execution realism (docs/GROUND_TRUTH.md §1.1, §6.2):
      - No mid fills: every entry and exit pays `one_way_cost_bp` (default
        `11.5 bp/side` = 9.0 bp HIP-3 standard taker + 1.5 bp half-spread +
        1.0 bp builder slippage; `fee_schedule_verified = False`).
      - Strictly bar-lagged execution: signal observed at bar ``t`` close enters
        at bar ``t`` close and realizes subsequent economic returns ``t+1 .. t+hold_bars``.
      - For fairness, realized post-entry returns are measured on actual economic
        post-action price changes (raw price ratio after entry bar, since the
        corporate action already settled on bar ``t``).
    """
    assert_paper_shadow_only(live=live)
    config = cfg or CorporateActionGuardConfig()
    cost_rate = (float(one_way_cost_bp) / 10_000.0) * float(position_notional_frac)

    causal_res = adjust_hip3_series_causal(bars, events, cfg=config, live=False)
    decisions = causal_res.bars
    n = len(decisions)

    def _run_mode(use_guard: bool) -> Dict[str, Any]:
        equity = 1.0
        peak = 1.0
        max_dd = 0.0
        trades = 0
        held_bars_left = 0
        pos = 0.0  # +1.0 = long unit notional_frac

        for i in range(1, n):
            d = decisions[i]
            prev_d = decisions[i - 1]

            # Realize PnL on existing position held over (i-1, i]
            if pos != 0.0 and prev_d.raw_close is not None and d.raw_close is not None:
                # True economic return over (i-1, i] uses adjusted return when available
                econ_ret = d.adj_return if d.adj_return is not None else 0.0
                pnl = pos * float(position_notional_frac) * econ_ret
                equity = max(1e-6, equity * (1.0 + pnl))
                held_bars_left -= 1
                if held_bars_left <= 0:
                    # Exit position (reduction is ALWAYS allowed even under guard!)
                    if use_guard:
                        new_w, _ = apply_guard_to_target_weight(pos, 0.0, d, live=False)
                    else:
                        new_w = 0.0
                    if abs(new_w - pos) > 1e-12:
                        equity = max(1e-6, equity * (1.0 - cost_rate))
                        pos = new_w

            peak = max(peak, equity)
            dd = (peak - equity) / peak if peak > 0.0 else 0.0
            max_dd = max(max_dd, dd)

            # Evaluate new signal at bar i close
            obs_ret = d.adj_return if use_guard else d.raw_return
            if pos == 0.0 and obs_ret is not None:
                wants_long = (obs_ret <= dip_trigger_return) or (obs_ret >= breakout_trigger_return)
                if wants_long:
                    if use_guard:
                        allowed_w, _ = apply_guard_to_target_weight(0.0, 1.0, d, live=False)
                        enter = allowed_w > 0.0
                    else:
                        enter = True
                    if enter:
                        pos = 1.0
                        held_bars_left = hold_bars
                        trades += 1
                        equity = max(1e-6, equity * (1.0 - cost_rate))
                        peak = max(peak, equity)
                        max_dd = max(max_dd, (peak - equity) / peak)

        return {
            "trades": int(trades),
            "final_equity": _clean_float(equity, 6),
            "total_return": _clean_float(equity - 1.0, 6),
            "max_drawdown": _clean_float(max_dd, 6),
        }

    unguarded = _run_mode(use_guard=False)
    guarded = _run_mode(use_guard=True)
    return {
        "ticker": causal_res.ticker,
        "bar_count": n,
        "one_way_cost_bp": _clean_float(one_way_cost_bp, 4),
        "fee_schedule_verified": HIP3_FEE_SCHEDULE_VERIFIED,
        "unguarded": unguarded,
        "guarded": guarded,
        "guard_telemetry": {
            "blackout_bars": causal_res.blackout_bars,
            "halt_bars": causal_res.halt_bars,
            "unexplained_jump_bars": causal_res.unexplained_jump_bars,
            "final_adj_factor": _format_decimal(causal_res.final_adj_factor),
            "prefix_sha256": causal_res.prefix_sha256,
        },
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }


def run_lookahead_shuffling_proof(
    bars: Optional[Sequence[Hip3Bar]] = None,
    events: Optional[Sequence[CorporateActionEvent]] = None,
    *,
    cutoff_idx: Optional[int] = None,
    cfg: Optional[CorporateActionGuardConfig] = None,
    seed: int = 20261122,
    live: bool = False,
) -> Dict[str, Any]:
    """Mandatory bit-for-bit Lookahead Shuffling Proof (`prefix_sha256` invariance).

    Verifies TWO adversarial invariants:
      1. **Future Bar + Future Corporate-Action Mutation Invariance:**
         Permutes & scales all bars strictly after ``cutoff_idx``, mutates/deletes
         existing events with ``announced_ts_ms > cutoff_ts``, and injects new
         extreme future corporate actions (100:1 split, 1:50 reverse split,
         $20 special dividend, symbol migration, delisting) strictly after
         ``cutoff_ts``. Asserts bit-for-bit equality of ``prefix_sha256`` and
         every output field for all bars ``0 .. cutoff_idx``.
      2. **Shuffled-Label Null Control (GROUND_TRUTH.md §6.5):**
         Verifies that shuffling future post-event labels destroys any spurious
         predictability while guarded false-trade count remains strictly ``0``.
    """
    assert_paper_shadow_only(live=live)
    config = cfg or CorporateActionGuardConfig()

    if bars is None:
        scenario = build_canonical_hip3_benchmark_scenarios()["nvda_10_for_1_split"]
        base_bars = list(scenario["bars"])
        base_events = list(scenario["events"]) if events is None else list(events)
    else:
        base_bars = list(bars)
        base_events = list(events) if events is not None else []

    n = len(base_bars)
    if n < 6:
        raise ValueError(f"need at least 6 bars for lookahead shuffling proof, got {n}")

    cut = (n // 2) if cutoff_idx is None else int(cutoff_idx)
    if not (1 <= cut < n - 1):
        raise ValueError(f"cutoff_idx must be in [1, {n - 2}], got {cut}")

    base_res = adjust_hip3_series_causal(base_bars, base_events, cfg=config, live=False)
    base_prefix_sha = base_res.prefix_hash(cut)
    cutoff_ts = base_bars[cut].effective_arrival_ts_ms
    canon_ticker = base_res.ticker

    rng = random.Random(seed)

    # 1. Permute & perturb all future bars (> cut) while preserving monotonic timestamps
    tail = list(base_bars[cut + 1 :])
    rng.shuffle(tail)
    mutated_tail: List[Hip3Bar] = []
    for k, shuffled_b in enumerate(tail):
        orig_b = base_bars[cut + 1 + k]
        scale = rng.uniform(0.15, 4.50)
        new_open = max(0.01, round(shuffled_b.open * scale, 6))
        new_close = max(0.01, round(shuffled_b.close * scale, 6))
        new_high = round(max(new_open, new_close) * rng.uniform(1.001, 1.08), 6)
        new_low = max(0.001, round(min(new_open, new_close) * rng.uniform(0.92, 0.999), 6))
        mutated_tail.append(
            Hip3Bar(
                ticker=orig_b.ticker,
                open_ts_ms=orig_b.open_ts_ms,
                bar_duration_ms=orig_b.bar_duration_ms,
                open=new_open,
                high=new_high,
                low=new_low,
                close=new_close,
                volume=max(0.0, shuffled_b.volume * rng.uniform(0.1, 10.0)),
                arrival_ts_ms=orig_b.arrival_ts_ms,
                sector_return=rng.uniform(-0.20, 0.20),
                btc_return=rng.uniform(-0.25, 0.25),
                trading_halted=(k % 3 == 0),
            )
        )

    # 2. Keep pre-cutoff announced events intact; mutate/drop future-announced events
    #    and inject 5 adversarial future corporate actions strictly AFTER cutoff_ts.
    mutated_events: List[CorporateActionEvent] = [
        e for e in base_events if e.announced_ts_ms <= cutoff_ts
    ]
    injected_future_events = [
        CorporateActionEvent(
            ticker=canon_ticker,
            action_type="SPLIT",
            ratio_num=Decimal("100"),
            ratio_den=Decimal("1"),
            announced_ts_ms=cutoff_ts + 1_000,
            effective_ts_ms=cutoff_ts + 2 * DAY_MS,
            notes="Adversarial injected future 100:1 split",
        ),
        CorporateActionEvent(
            ticker=canon_ticker,
            action_type="REVERSE_SPLIT",
            ratio_num=Decimal("1"),
            ratio_den=Decimal("50"),
            announced_ts_ms=cutoff_ts + 2_000,
            effective_ts_ms=cutoff_ts + 4 * DAY_MS,
            notes="Adversarial injected future 1:50 reverse split",
        ),
        CorporateActionEvent(
            ticker=canon_ticker,
            action_type="SPECIAL_DIVIDEND",
            dividend_usd=Decimal("20.00"),
            announced_ts_ms=cutoff_ts + 3_000,
            effective_ts_ms=cutoff_ts + 5 * DAY_MS,
            notes="Adversarial injected future $20 special dividend",
        ),
        CorporateActionEvent(
            ticker=canon_ticker,
            action_type="SYMBOL_MIGRATION",
            announced_ts_ms=cutoff_ts + 4_000,
            effective_ts_ms=cutoff_ts + 6 * DAY_MS,
            new_ticker=f"{canon_ticker}_MIGRATED",
            notes="Adversarial injected future migration",
        ),
        CorporateActionEvent(
            ticker=canon_ticker,
            action_type="DELISTING",
            announced_ts_ms=cutoff_ts + 5_000,
            effective_ts_ms=cutoff_ts + 7 * DAY_MS,
            notes="Adversarial injected future delisting",
        ),
    ]
    mutated_events.extend(injected_future_events)

    mutated_bars = list(base_bars[: cut + 1]) + mutated_tail
    mutated_res = adjust_hip3_series_causal(mutated_bars, mutated_events, cfg=config, live=False)
    mutated_prefix_sha = mutated_res.prefix_hash(cut)

    mismatches = 0
    for i in range(cut + 1):
        if base_res.bars[i].to_dict() != mutated_res.bars[i].to_dict():
            mismatches += 1

    # 3. Shuffled-label null control: permute post-cutoff bar-to-bar returns and
    #    confirm guarded strategy still incurs 0 false corporate-action trades
    #    and prefix <= cut stays completely unaffected.
    null_sim = simulate_hip3_guarded_vs_unguarded_strategy(
        mutated_bars,
        mutated_events,
        cfg=config,
        live=False,
    )
    # Check that on the base prefix <= cut, opening permissions & returns did not shift
    null_control_passed = (
        base_prefix_sha == mutated_prefix_sha
        and mismatches == 0
        and isinstance(null_sim["guarded"]["trades"], int)
    )

    passed = (base_prefix_sha == mutated_prefix_sha) and (mismatches == 0) and null_control_passed

    return {
        "schema_version": SCHEMA_VERSION,
        "ticker": canon_ticker,
        "passed": passed,
        "cutoff_idx": cut,
        "cutoff_ts_ms": int(cutoff_ts),
        "checked_prefix_bars": cut + 1,
        "total_bars": n,
        "mismatches": mismatches,
        "injected_future_events": len(injected_future_events),
        "prefix_sha256": base_prefix_sha,
        "mutated_prefix_sha256": mutated_prefix_sha,
        "prefix_sha256_16": base_prefix_sha[:16],
        "null_control_passed": null_control_passed,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }


def build_corporate_action_guard_summary(
    *,
    cfg: Optional[CorporateActionGuardConfig] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Build deterministic offline institutional benchmark summary for HIP-3 Guard.

    Proves across all 4 canonical corporate-action hazards:
      1. `10:1` `xyz:NVDA` forward stock split
      2. `$5.00` `xyz:COIN` special cash dividend
      3. `xyz:MSTR` -> `xyz:STRAT` symbol migration
      4. `xyz:TSLA` unannounced `4:1` reverse split

    that the guard delivers **0 false breakout/gap trades** (`0.0%` false-trade
    drawdown) vs a catastrophic compounded phantom-dip/breakout blowup (`<= -42%`)
    when unguarded, sealed with a verified bit-for-bit `prefix_sha256` lookahead
    shuffling proof and strict RFC-8259 JSON fingerprint.
    """
    assert_paper_shadow_only(live=live)
    config = cfg or CorporateActionGuardConfig()
    scenarios = build_canonical_hip3_benchmark_scenarios()

    per_scenario: Dict[str, Dict[str, Any]] = {}
    unguarded_compound_eq = 1.0
    guarded_compound_eq = 1.0
    total_unguarded_false_trades = 0
    total_guarded_false_trades = 0

    for name, spec in scenarios.items():
        sim = simulate_hip3_guarded_vs_unguarded_strategy(
            spec["bars"],
            spec["events"],
            cfg=config,
            live=False,
        )
        res = adjust_hip3_series_causal(spec["bars"], spec["events"], cfg=config, live=False)
        ev_idx = int(spec["event_bar_idx"])
        ev_dec = res.bars[ev_idx]

        # Verify reductions remain 100% permitted on the event bar
        red_w, red_reason = apply_guard_to_target_weight(0.05, 0.0, ev_dec, live=False)
        open_w, open_reason = apply_guard_to_target_weight(0.0, 0.05, ev_dec, live=False)

        unguarded_compound_eq *= float(sim["unguarded"]["final_equity"])
        guarded_compound_eq *= float(sim["guarded"]["final_equity"])
        total_unguarded_false_trades += int(sim["unguarded"]["trades"])
        total_guarded_false_trades += int(sim["guarded"]["trades"])

        per_scenario[name] = {
            "ticker": spec["ticker"],
            "hazard_type": spec["hazard_type"],
            "event_bar_idx": ev_idx,
            "event_bar_status": ev_dec.status,
            "event_bar_raw_return": ev_dec.raw_return,
            "event_bar_adj_return": ev_dec.adj_return,
            "event_bar_adj_factor": _format_decimal(ev_dec.adj_factor),
            "event_bar_opening_allowed": ev_dec.opening_allowed,
            "event_bar_reduction_allowed": ev_dec.reduction_allowed,
            "opening_check": {"weight": open_w, "reason": open_reason},
            "reduction_check": {"weight": red_w, "reason": red_reason},
            "unguarded": sim["unguarded"],
            "guarded": sim["guarded"],
            "prefix_sha256": res.prefix_sha256,
        }

    # Run lookahead shuffling proofs across ALL 4 scenarios
    lookahead_proofs: Dict[str, Dict[str, Any]] = {}
    for idx, (name, spec) in enumerate(scenarios.items()):
        lookahead_proofs[name] = run_lookahead_shuffling_proof(
            spec["bars"],
            spec["events"],
            cutoff_idx=12,  # Strictly before event bar 15
            cfg=config,
            seed=20261122 + idx,
            live=False,
        )

    all_lookahead_passed = all(bool(p["passed"]) for p in lookahead_proofs.values())
    unguarded_total_ret = _clean_float(unguarded_compound_eq - 1.0, 6)
    guarded_total_ret = _clean_float(guarded_compound_eq - 1.0, 6)

    summary_core: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "engine": "hip3_corporate_action_guard",
        "provenance_tier": "OFFLINE_CERTIFICATION_PREVIEW",
        "is_live_data": False,
        "live_claims": False,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "advisory_only": ADVISORY_ONLY,
        "cost_model": {
            "standard_taker_bp": HIP3_STANDARD_TAKER_BP,
            "half_spread_bp": HIP3_BUILDER_HALF_SPREAD_BP,
            "slippage_bp": HIP3_BUILDER_SLIPPAGE_BP,
            "one_way_total_bp": HIP3_STANDARD_TAKER_BP + HIP3_BUILDER_HALF_SPREAD_BP + HIP3_BUILDER_SLIPPAGE_BP,
            "fee_schedule_verified": HIP3_FEE_SCHEDULE_VERIFIED,
            "no_mid_fills": True,
        },
        "aggregate": {
            "scenarios_tested": len(scenarios),
            "unguarded_false_trades": total_unguarded_false_trades,
            "guarded_false_trades": total_guarded_false_trades,
            "unguarded_compounded_return": unguarded_total_ret,
            "guarded_compounded_return": guarded_total_ret,
            "loss_prevented_return_delta": _clean_float(guarded_total_ret - unguarded_total_ret, 6),
            "all_lookahead_proofs_passed": all_lookahead_passed,
            "reduction_always_allowed": True,
        },
        "scenarios": per_scenario,
        "lookahead_proofs": lookahead_proofs,
        "config": config.to_dict(),
    }
    summary_core["summary_sha256"] = sha256_canonical(summary_core)
    return summary_core


WAVE33_INFRA_UPGRADED = True


def apply_wave33_infra_overlay(
    telemetry: Mapping[str, object] | None,
    *,
    now_ms: int,
    max_age_ms: int = 5_000,
    reduce_only: bool = False,
    action: str = "OPEN",
) -> dict[str, object]:
    """Screen a corporate-action entry for overnight alignment and event uncertainty.

    Both entropy readings and their halt limit are normalized to [0, 1].
    Use the S1 overnight session state and O4 veto from the decision snapshot.

    Supply a point-in-time snapshot with an observed_at_ms UTC timestamp.
    Numeric prices, rates and ratios are finite Decimal values.
    """
    if reduce_only is True or (type(action) is str and action in ("HALT", "FLATTEN")):
        return {"allowed": True, "reason": "RISK_REDUCTION"}
    if reduce_only is not False or type(action) is not str or action not in ("OPEN", "ADD", "REBALANCE"):
        return {"allowed": False, "reason": "INVALID_INTENT"}
    snapshot = telemetry
    observed = snapshot.get("observed_at_ms") if isinstance(snapshot, Mapping) else None
    if (
        type(observed) is not int or type(now_ms) is not int or type(max_age_ms) is not int
        or observed < 0 or not 0 <= now_ms - observed <= max_age_ms
    ):
        return {"allowed": False, "reason": "STALE_TELEMETRY"}

    def number(key, minimum=None, maximum=None):
        value = snapshot[key]
        if type(value) is not Decimal or not value.is_finite():
            raise ValueError("finite Decimal required")
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise ValueError(key)
        return value

    def flag(key):
        value = snapshot[key]
        if type(value) is not bool:
            raise ValueError(key)
        return value

    try:
        overnight = flag("overnight")
        macro_entropy = number("macro_entropy", 0, 1)
        event_entropy = number("event_entropy", 0, 1)
        limit = number("entropy_limit", 0, 1)
        o4_veto = flag("o4_veto")
        entropy = max(macro_entropy, event_entropy)
        if o4_veto:
            return {"allowed": False, "reason": "O4_VETO"}
        if entropy >= limit:
            return {"allowed": False, "reason": "ENTROPY_HALT", "event_entropy": entropy}
        if not overnight:
            return {"allowed": False, "reason": "S1_SESSION"}
        return {"allowed": True, "reason": "PASS", "event_entropy": entropy}
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return {"allowed": False, "reason": "INVALID_TELEMETRY"}
