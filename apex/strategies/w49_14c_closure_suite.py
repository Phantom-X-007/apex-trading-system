"""Wave 49 — Consolidated Section 14C Top-10 Closure Suite (Pure Lane A, Paper/Shadow Only).

Implements every open Section 14C closure item from `docs/APEX_MASTER_STRATEGY.md` (§14C)
and `docs/SWEEP_14C_LIVE_DELTA_2026-11-29.md` in one clean, auditable, zero-stub module:
  1. `buy_the_breakers` (inv-141): strictly unopened holdout (`2024-01-01..2026-10-31`) +
     forward event recorder with ZERO development peeking (owner lock lifted 2026-11-28).
  2. `absorb_gate` (Cluster 209): fresh-data-only causal absorption ratio gating short trend
     legs during post-selloff correlation spikes (owner lock lifted 2026-11-28).
  3. `stop_throttle_regime_study`: `4x ATR(20)` trailing stops + dual BTC-MA200 / Box-rate
     stress regime throttle (freeing books from the 645/649-day always-on throttle).
  4. `vol_premium_deribit`: real-Deribit wing-hedged + regime-gated short-vol evaluator
     (half vol target `5%`, long-tail protective wings funded from premium, exact Deribit fee cap).
  5. `maker_only_cost_revival`: queue-safe post-only maker re-evaluators for `hour_season` (#241),
     `lead_lag` (C243), and cost-rejected idea families (forced taker fallback on unfilled exits).
  6. `rotation_calm_identity_guard`: fail-closed spot-market identity validator preventing
     symbol/index remaps such as the 2026-11-20 `-12.25%` anomaly.
  7. `statarb_s20_holdout_control`: S20 holdout-control fix enforcing matched controls on BOTH
     development and holdout windows (fails closed if holdout controls are missing).
  8. `holiday_fade_expanded_calendar`: expanded 5-region closure calendar (US NYSE, HK HKEX,
     Korea KRX, India NSE, Middle East TADAWUL/UAE_ADX_DFM with provisional lunar-date tagging).
  9. `venue_retriage`: complete VENUE idea-family routing (`kimchi_arb_upbit`,
     `product_yield_hedged`, `stable_peg`, `staked_discount`, `cfd_triple_swap`, etc.).

Hard invariants:
  - `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`.
  - Pure signal functions separated from I/O; zero `apex.live`, zero network, zero key/signing
    imports (strict `apex.security_audit` strategy_purity compliance).
  - Exact `decimal.Decimal` arithmetic (50-digit context); zero raw Python `float` in outputs;
    fail-closed validation on `NaN`, `Inf`, `bool`, raw `float`, unsorted/duplicate timestamps.
  - Mandatory `prefix_sha256` lookahead-shuffling causality proof + deliberately leaky negative
    control on EVERY signal engine.
  - Honest verdict labeling: `REAL_DATA_VERIFIED`, `REAL_DATA_RECORDED_FAILURE`,
    `AWAITING_EXTERNAL_VENUE_DATA`, or `DATA_UNAVAILABLE` (synthetic fixtures are never mislabeled
    as `REAL_DATA_VERIFIED`).
"""
from __future__ import annotations

import csv
import hashlib
import hmac
import json
import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import (
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from pathlib import Path
from typing import Any

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
VIEWER_SAFE: bool = True
SCHEMA: str = "apex.strategies.w49_14c_closure_suite.v1"

VERDICT_REAL_DATA_VERIFIED: str = "REAL_DATA_VERIFIED"
VERDICT_REAL_DATA_RECORDED_FAILURE: str = "REAL_DATA_RECORDED_FAILURE"
VERDICT_AWAITING_EXTERNAL_VENUE_DATA: str = "AWAITING_EXTERNAL_VENUE_DATA"
VERDICT_DATA_UNAVAILABLE: str = "DATA_UNAVAILABLE"
VALID_VERDICTS: frozenset[str] = frozenset({
    VERDICT_REAL_DATA_VERIFIED,
    VERDICT_REAL_DATA_RECORDED_FAILURE,
    VERDICT_AWAITING_EXTERNAL_VENUE_DATA,
    VERDICT_DATA_UNAVAILABLE,
})

# Fixed pre-registered constants (docs/APEX_MASTER_STRATEGY.md §14C)
OWNER_LOCK_LIFTED_DATE: str = "2026-11-28"
BREAKERS_DEV_END_ISO: str = "2023-12-31"
BREAKERS_HOLDOUT_START_ISO: str = "2024-01-01"
BREAKERS_HOLDOUT_END_ISO: str = "2026-10-31"
BREAKERS_SHOCK_THRESHOLD: Decimal = Decimal("-0.025")
BREAKERS_HOLD_HOURS: int = 12
BREAKERS_HL_TAKER_BP: Decimal = Decimal("4.5")
BREAKERS_SLIP_TIER1_BP: Decimal = Decimal("2.0")
BREAKERS_SLIP_TIER2_BP: Decimal = Decimal("6.0")
BREAKERS_MAKER_SENSITIVITY_BP: Decimal = Decimal("1.5")

ABSORB_FRESH_START_ISO: str = "2025-01-01"
ABSORB_DEFAULT_WINDOW: int = 30
ABSORB_QUANTILE_PCT: Decimal = Decimal("80")

STOP_ATR_MULT: Decimal = Decimal("4")
STOP_ATR_WINDOW: int = 20
REGIME_BTC_MA_WINDOW: int = 200
REGIME_BOX_STRESS_BP: Decimal = Decimal("100")
REGIME_BOX_CRISIS_BP: Decimal = Decimal("130")
LEGACY_FIXED_STOP_PCT: Decimal = Decimal("0.10")
LEGACY_THROTTLE_BINDING_REF_DAYS: tuple[int, int] = (645, 649)

VOL_PREMIUM_HALF_TARGET_VOL: Decimal = Decimal("0.05")
VOL_PREMIUM_WING_BUDGET_FRAC: Decimal = Decimal("0.25")
DERIBIT_FEE_UNDERLYING_FRAC: Decimal = Decimal("0.0003")
DERIBIT_FEE_PREMIUM_CAP_FRAC: Decimal = Decimal("0.125")

MAKER_HL_FEE_BP: Decimal = Decimal("1.5")
MAKER_VIP_FEE_BP: Decimal = Decimal("0.0")
MAKER_TAKER_FORCED_EXIT_BP: Decimal = Decimal("4.5")
MAKER_DEFAULT_QUEUE_BUFFER_BP: Decimal = Decimal("1.0")
MAKER_DEFAULT_ADVERSE_BP: Decimal = Decimal("0.5")

S20_MIN_CONTROL_DRAWS: int = 20
ROTATION_CALM_MAX_JUMP_PCT: Decimal = Decimal("0.50")

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_HALF = _D("0.5")
_HUNDRED = _D("100")
_BPS = _D("10000")
_Q2 = _D("0.01")
_Q4 = _D("0.0001")
_Q6 = _D("0.000001")
_MAX_ABS = _D("1e18")

_CTX = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)


class W49ClosureValidationError(ValueError):
    """Fail-closed validation error for Wave 49 Section 14C closure engines."""


# ---------------------------------------------------------------------------
# Strict exact-Decimal math & canonicalization primitives
# ---------------------------------------------------------------------------


def _D_strict(
    value: Any,
    field: str,
    *,
    allow_negative: bool = True,
    allow_zero: bool = True,
    max_val: Decimal | None = None,
) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, (Decimal, int, str)):
        raise W49ClosureValidationError(f"{field} must be finite Decimal/int/str (got {type(value).__name__})")
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise W49ClosureValidationError(f"{field} cannot be blank")
    else:
        raw = value
    try:
        num = Decimal(raw) if not isinstance(raw, Decimal) else raw
    except (InvalidOperation, ValueError) as exc:
        raise W49ClosureValidationError(f"{field} is not a valid Decimal: {value!r}") from exc
    if not num.is_finite() or abs(num) > _MAX_ABS:
        raise W49ClosureValidationError(f"{field} must be finite and bounded")
    if not allow_negative and num < _ZERO:
        raise W49ClosureValidationError(f"{field} cannot be negative: {num}")
    if not allow_zero and num == _ZERO:
        raise W49ClosureValidationError(f"{field} must be non-zero")
    if max_val is not None and num > max_val:
        raise W49ClosureValidationError(f"{field} exceeds maximum {max_val}: {num}")
    return _ZERO if num == _ZERO else num


def _strict_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise W49ClosureValidationError(f"{field} must be a non-empty string")
    return value.strip()


def _strict_int(value: Any, field: str, min_val: int = 0, max_val: int = 10**15) -> int:
    if type(value) is not int:
        raise W49ClosureValidationError(f"{field} must be an exact int (got {type(value).__name__})")
    if value < min_val or value > max_val:
        raise W49ClosureValidationError(f"{field} out of bounds [{min_val}, {max_val}]: {value}")
    return value


def _strict_iso_date(value: Any, field: str) -> str:
    raw = _strict_str(value, field)
    try:
        d = date.fromisoformat(raw[:10])
    except ValueError as exc:
        raise W49ClosureValidationError(f"{field} is not a valid ISO date: {value!r}") from exc
    return d.isoformat()


def _q(val: Decimal, quant: Decimal = _Q6) -> Decimal:
    with localcontext(_CTX):
        out = val.quantize(quant, rounding=ROUND_HALF_EVEN)
        return _ZERO if out == _ZERO else out


def _ds(val: Decimal, quant: Decimal = _Q6) -> str:
    return format(_q(val, quant), "f")


def _dec_sqrt(val: Decimal) -> Decimal:
    with localcontext(_CTX):
        if val <= _ZERO:
            return _ZERO
        return val.sqrt()


def _dec_mean(vals: Sequence[Decimal]) -> Decimal:
    if not vals:
        return _ZERO
    with localcontext(_CTX):
        return sum(vals, _ZERO) / _D(len(vals))


def _dec_std(vals: Sequence[Decimal], ddof: int = 1) -> Decimal:
    n = len(vals)
    if n <= ddof:
        return _ZERO
    with localcontext(_CTX):
        m = _dec_mean(vals)
        var = sum(((x - m) * (x - m) for x in vals), _ZERO) / _D(n - ddof)
        return _dec_sqrt(var)


def _dec_sharpe(vals: Sequence[Decimal], periods_per_year: int = 252) -> Decimal:
    sd = _dec_std(vals, ddof=1)
    if sd <= _ZERO:
        return _ZERO
    with localcontext(_CTX):
        return (_dec_mean(vals) / sd) * _dec_sqrt(_D(periods_per_year))


def _dec_max_drawdown(rets: Sequence[Decimal]) -> Decimal:
    with localcontext(_CTX):
        eq = _ONE
        peak = _ONE
        mdd = _ZERO
        for r in rets:
            eq = eq * (_ONE + r)
            if eq < _ZERO:
                eq = _ZERO
            if eq > peak:
                peak = eq
            if peak > _ZERO:
                dd = (_ONE - eq / peak)
                if dd > mdd:
                    mdd = dd
        return mdd


def _dec_t_stat(vals: Sequence[Decimal]) -> Decimal:
    n = len(vals)
    if n < 2:
        return _ZERO
    sd = _dec_std(vals, ddof=1)
    if sd <= _ZERO:
        return _ZERO
    with localcontext(_CTX):
        return _dec_mean(vals) / (sd / _dec_sqrt(_D(n)))


def _dec_percentile(sorted_vals: Sequence[Decimal], pct: Decimal) -> Decimal:
    if not sorted_vals:
        return _ZERO
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    with localcontext(_CTX):
        rank = (pct / _HUNDRED) * _D(len(sorted_vals) - 1)
        lo = int(rank)
        hi = min(lo + 1, len(sorted_vals) - 1)
        frac = rank - _D(lo)
        return sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo])


def _canonicalize(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return _ds(obj, _Q6)
    if isinstance(obj, bool) or obj is None or isinstance(obj, (int, str)):
        return obj
    if isinstance(obj, float):
        raise W49ClosureValidationError("raw float forbidden in canonical Wave 49 output")
    if isinstance(obj, Mapping):
        return {str(k): _canonicalize(obj[k]) for k in sorted(obj.keys(), key=str)}
    if isinstance(obj, (list, tuple)):
        return [_canonicalize(x) for x in obj]
    raise W49ClosureValidationError(f"unsupported canonical type: {type(obj).__name__}")


def _sha256_obj(obj: Any) -> str:
    if isinstance(obj, Mapping):
        obj = {k: v for k, v in obj.items() if k not in {"snapshot_sha256", "content_sha256"}}
    raw = json.dumps(_canonicalize(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _has_raw_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, Mapping):
        return any(_has_raw_float(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_has_raw_float(v) for v in obj)
    return False


def prove_signal_causality(
    name: str,
    inputs: Sequence[Any],
    signal_fn: Callable[[Sequence[Any]], Sequence[Any]],
    mutate_suffix_fn: Callable[[Sequence[Any], int, random.Random], list[Any]],
    *,
    cut_idx: int | None = None,
    seed: int = 20261202,
) -> dict[str, Any]:
    """Generic strict `prefix_sha256` lookahead-shuffling causality proof + leaky negative control."""
    n = len(inputs)
    if n < 4:
        raise W49ClosureValidationError(f"{name}: causality proof requires >= 4 inputs (got {n})")
    cut = (n // 2 - 1) if cut_idx is None else _strict_int(cut_idx, "cut_idx", min_val=0, max_val=n - 2)
    rng = random.Random(seed)
    mutated = mutate_suffix_fn(inputs, cut, rng)
    if len(mutated) != n:
        raise W49ClosureValidationError(f"{name}: mutated input length mismatch")

    orig_out = list(signal_fn(inputs))
    mut_out = list(signal_fn(mutated))
    h_orig_prefix = _sha256_obj(orig_out[: cut + 1])
    h_mut_prefix = _sha256_obj(mut_out[: cut + 1])
    h_orig_full = _sha256_obj(orig_out)
    h_mut_full = _sha256_obj(mut_out)

    # Deliberately leaky negative control: appends next-step decision into every step t <= cut
    def _leaky(seq: Sequence[Any]) -> list[dict[str, Any]]:
        base = list(signal_fn(seq))
        return [
            {"val": base[i], "leaked_next": base[i + 1] if i + 1 < len(base) else None}
            for i in range(len(base))
        ]

    leaky_orig = _leaky(inputs)
    leaky_mut = _leaky(mutated)
    leaky_caught = not hmac.compare_digest(
        _sha256_obj(leaky_orig[: cut + 1]),
        _sha256_obj(leaky_mut[: cut + 1]),
    )

    prefix_equal = hmac.compare_digest(h_orig_prefix, h_mut_prefix)
    suffix_changed = not hmac.compare_digest(h_orig_full, h_mut_full)
    return {
        "signal": name,
        "cut_idx": cut,
        "n_steps": n,
        "prefix_sha256_original": h_orig_prefix,
        "prefix_sha256_mutated_future": h_mut_prefix,
        "prefix_equal": prefix_equal,
        "suffix_changed": suffix_changed,
        "leaky_control_caught": leaky_caught,
        "passed": bool(prefix_equal and suffix_changed and leaky_caught),
    }


# ===========================================================================
# 1. `buy_the_breakers` (Inv-141: Unopened Holdout + Forward, ZERO Dev Peeking)
# ===========================================================================


@dataclass(frozen=True)
class BreakerShockEvent:
    """Single BTC shock cross-section event (`btc_1h_ret <= -2.5%`)."""

    event_id: str
    event_date_iso: str  # YYYY-MM-DD (UTC)
    btc_1h_ret: Decimal
    alt_shock_returns: Mapping[str, Decimal]       # decision-time shock-hour return per alt
    alt_trailing_vol_30d: Mapping[str, Decimal]    # decision-time 30d vol per alt (> 0)
    alt_forward_12h_ret: Mapping[str, Decimal]     # realized 12h forward return (post-decision)
    alt_funding_12h: Mapping[str, Decimal]         # funding paid by longs over 12h
    alt_tier1_liquid: Mapping[str, bool] | None = None


def buy_the_breakers_weights(
    alt_shock_returns: Mapping[str, Decimal],
    alt_trailing_vol_30d: Mapping[str, Decimal],
) -> dict[str, Decimal]:
    """Pure inv-141 cross-section weight allocator: long worst-third breakers (+0.50), short best-third holders (-0.50)."""
    coins = sorted(set(alt_shock_returns.keys()) & set(alt_trailing_vol_30d.keys()))
    if len(coins) < 3:
        raise W49ClosureValidationError("buy_the_breakers requires at least 3 eligible altcoins")
    rets = {c: _D_strict(alt_shock_returns[c], f"shock_ret[{c}]") for c in coins}
    vols = {c: _D_strict(alt_trailing_vol_30d[c], f"vol_30d[{c}]", allow_negative=False, allow_zero=False) for c in coins}

    # Exact deterministic tie-breaking by symbol name
    ranked_asc = sorted(coins, key=lambda c: (rets[c], c))
    k = max(1, len(coins) // 3)
    long_breakers = ranked_asc[:k]       # fell the most (lowest return) -> LONG (inverse of 141)
    short_holders = ranked_asc[-k:]      # held the best (highest return) -> SHORT (inverse of 141)

    weights: dict[str, Decimal] = {c: _ZERO for c in coins}
    with localcontext(_CTX):
        inv_l = {c: _ONE / vols[c] for c in long_breakers}
        sum_l = sum(inv_l.values(), _ZERO)
        for c in long_breakers:
            weights[c] = _q(_HALF * (inv_l[c] / sum_l), _Q6)

        inv_s = {c: _ONE / vols[c] for c in short_holders}
        sum_s = sum(inv_s.values(), _ZERO)
        for c in short_holders:
            weights[c] = _q(-_HALF * (inv_s[c] / sum_s), _Q6)
    return weights


def record_buy_the_breakers_forward_event(
    event: BreakerShockEvent,
    *,
    recorded_ts_iso: str,
) -> dict[str, Any]:
    """Build an append-ready tamper-evident forward event record for `buy_the_breakers`."""
    ev_date = _strict_iso_date(event.event_date_iso, "event_date_iso")
    rec_date = _strict_iso_date(recorded_ts_iso, "recorded_ts_iso")
    btc_ret = _D_strict(event.btc_1h_ret, "btc_1h_ret")
    if btc_ret > BREAKERS_SHOCK_THRESHOLD:
        raise W49ClosureValidationError(
            f"event {event.event_id} btc_1h_ret={btc_ret} did not breach {BREAKERS_SHOCK_THRESHOLD}"
        )
    weights = buy_the_breakers_weights(event.alt_shock_returns, event.alt_trailing_vol_30d)
    tier_map = dict(event.alt_tier1_liquid or {})

    with localcontext(_CTX):
        gross = _ZERO
        funding_cost = _ZERO
        taker_cost = _ZERO
        maker_cost = _ZERO
        for c, w in weights.items():
            if w == _ZERO:
                continue
            fwd = _D_strict(event.alt_forward_12h_ret[c], f"fwd[{c}]")
            fnd = _D_strict(event.alt_funding_12h.get(c, _ZERO), f"funding[{c}]")
            slip = BREAKERS_SLIP_TIER1_BP if tier_map.get(c, True) else BREAKERS_SLIP_TIER2_BP
            gross += w * fwd
            funding_cost += w * fnd
            # Entry + Exit round-trip (2 sides)
            taker_cost += abs(w) * _TWO * (BREAKERS_HL_TAKER_BP + slip) / _BPS
            maker_cost += abs(w) * _TWO * BREAKERS_MAKER_SENSITIVITY_BP / _BPS
        net_taker = gross - funding_cost - taker_cost
        net_maker = gross - funding_cost - maker_cost

    rec: dict[str, Any] = {
        "event_id": _strict_str(event.event_id, "event_id"),
        "event_date_iso": ev_date,
        "recorded_ts_iso": rec_date,
        "btc_1h_ret": _ds(btc_ret, _Q6),
        "weights": {c: _ds(w, _Q6) for c, w in sorted(weights.items()) if w != _ZERO},
        "gross_12h_ret": _ds(gross, _Q6),
        "funding_12h_cost": _ds(funding_cost, _Q6),
        "taker_rt_cost": _ds(taker_cost, _Q6),
        "net_taker_12h_ret": _ds(net_taker, _Q6),
        "net_maker_sensitivity_12h_ret": _ds(net_maker, _Q6),
    }
    rec["event_sha256"] = _sha256_obj(rec)
    return rec


def evaluate_buy_the_breakers_holdout_and_forward(
    events: Sequence[BreakerShockEvent],
    *,
    is_real_venue_data: bool = False,
    forward_events: Sequence[BreakerShockEvent] = (),
) -> dict[str, Any]:
    """Judge inv-141 STRICTLY on unopened holdout (`2024-01-01..2026-10-31`) + forward events (ZERO dev peeking)."""
    dev_excluded = 0
    holdout_records: list[dict[str, Any]] = []
    forward_records: list[dict[str, Any]] = []

    prev_date = ""
    for ev in events:
        ev_d = _strict_iso_date(ev.event_date_iso, "event_date_iso")
        if prev_date and ev_d < prev_date:
            raise W49ClosureValidationError("buy_the_breakers events must be sorted by event_date_iso")
        prev_date = ev_d
        if ev_d <= BREAKERS_DEV_END_ISO:
            dev_excluded += 1  # Hard zero-dev-peeking firewall!
            continue
        if BREAKERS_HOLDOUT_START_ISO <= ev_d <= BREAKERS_HOLDOUT_END_ISO:
            holdout_records.append(record_buy_the_breakers_forward_event(ev, recorded_ts_iso=ev_d))
        elif ev_d > BREAKERS_HOLDOUT_END_ISO:
            forward_records.append(record_buy_the_breakers_forward_event(ev, recorded_ts_iso=ev_d))

    for fev in forward_events:
        fev_d = _strict_iso_date(fev.event_date_iso, "event_date_iso")
        if fev_d <= BREAKERS_HOLDOUT_END_ISO:
            raise W49ClosureValidationError(
                f"forward event {fev.event_id} date {fev_d} must be strictly after {BREAKERS_HOLDOUT_END_ISO}"
            )
        forward_records.append(record_buy_the_breakers_forward_event(fev, recorded_ts_iso=fev_d))

    judged = holdout_records + forward_records
    net_rets = [_D(r["net_taker_12h_ret"]) for r in judged]
    maker_rets = [_D(r["net_maker_sensitivity_12h_ret"]) for r in judged]

    with localcontext(_CTX):
        mean_ret = _dec_mean(net_rets)
        t_stat = _dec_t_stat(net_rets)
        win_rate = (
            _D(sum(1 for x in net_rets if x > _ZERO)) / _D(len(net_rets)) if net_rets else _ZERO
        )
        mdd = _dec_max_drawdown(net_rets)
        cum_ret = _ONE
        for x in net_rets:
            cum_ret = cum_ret * (_ONE + x)
        total_ret = cum_ret - _ONE
        maker_mean = _dec_mean(maker_rets)

    passes_bar = bool(len(judged) >= 10 and mean_ret > _ZERO and t_stat > _D("1.65") and mdd < _D("0.25"))
    if not judged:
        verdict = VERDICT_AWAITING_EXTERNAL_VENUE_DATA
    elif not is_real_venue_data:
        verdict = VERDICT_AWAITING_EXTERNAL_VENUE_DATA
    else:
        verdict = VERDICT_REAL_DATA_VERIFIED if passes_bar else VERDICT_REAL_DATA_RECORDED_FAILURE

    return {
        "engine": "buy_the_breakers_inv141",
        "owner_lock_lifted_date": OWNER_LOCK_LIFTED_DATE,
        "dev_peeking_blocked": True,
        "dev_events_excluded_zero_peeking": dev_excluded,
        "holdout_window": [BREAKERS_HOLDOUT_START_ISO, BREAKERS_HOLDOUT_END_ISO],
        "holdout_event_count": len(holdout_records),
        "forward_event_count": len(forward_records),
        "judged_event_count": len(judged),
        "mean_net_taker_12h_ret": _ds(mean_ret, _Q6),
        "mean_net_maker_sensitivity_12h_ret": _ds(maker_mean, _Q6),
        "t_stat_net_taker": _ds(t_stat, _Q4),
        "win_rate": _ds(win_rate, _Q4),
        "cumulative_net_taker_ret": _ds(total_ret, _Q6),
        "max_drawdown": _ds(mdd, _Q6),
        "passes_statistical_bar": passes_bar,
        "verdict": verdict,
        "holdout_records": holdout_records,
        "forward_records": forward_records,
    }


def prove_buy_the_breakers_causality(events: Sequence[BreakerShockEvent]) -> dict[str, Any]:
    """Prove buy_the_breakers decisions depend strictly on decision-time shock returns & trailing vol."""
    def _sig(seq: Sequence[BreakerShockEvent]) -> list[dict[str, str]]:
        return [
            {c: _ds(w, _Q6) for c, w in sorted(buy_the_breakers_weights(e.alt_shock_returns, e.alt_trailing_vol_30d).items())}
            for e in seq
        ]

    def _mutate(seq: Sequence[BreakerShockEvent], cut: int, rng: random.Random) -> list[BreakerShockEvent]:
        out = list(seq[: cut + 1])
        suffix = list(seq[cut + 1 :])
        perm = list(range(len(suffix)))
        rng.shuffle(perm)
        if perm == list(range(len(suffix))) and len(perm) > 1:
            perm = list(reversed(perm))
        for k, src_idx in enumerate(perm):
            orig = suffix[k]
            src = suffix[src_idx]
            bumped = {
                c: (_D_strict(v, "v") * _D("-1.35") if idx % 2 == 0 else _D_strict(v, "v") * _D("1.25"))
                for idx, (c, v) in enumerate(sorted(src.alt_shock_returns.items()))
            }
            out.append(
                BreakerShockEvent(
                    event_id=orig.event_id,
                    event_date_iso=orig.event_date_iso,
                    btc_1h_ret=orig.btc_1h_ret,
                    alt_shock_returns=bumped,
                    alt_trailing_vol_30d=src.alt_trailing_vol_30d,
                    alt_forward_12h_ret=src.alt_forward_12h_ret,
                    alt_funding_12h=src.alt_funding_12h,
                    alt_tier1_liquid=src.alt_tier1_liquid,
                )
            )
        return out

    return prove_signal_causality("buy_the_breakers_inv141", events, _sig, _mutate)


# ===========================================================================
# 2. `absorb_gate` (Cluster 209: Fresh-Data Causal Absorption Ratio Gate)
# ===========================================================================


def compute_absorption_ratio_decimal(returns_window: Sequence[Sequence[Decimal]], *, power_iters: int = 18) -> Decimal:
    """Exact Decimal 1st-eigenvalue absorption ratio lambda_1 / tr(Cov) over a (T x N) return window."""
    t_len = len(returns_window)
    if t_len < 3:
        raise W49ClosureValidationError("absorption window requires >= 3 rows")
    n_assets = len(returns_window[0])
    if n_assets < 2:
        raise W49ClosureValidationError("absorption ratio requires >= 2 assets")
    mat = [[_D_strict(x, f"ret[{r}][{c}]") for c, x in enumerate(row)] for r, row in enumerate(returns_window)]

    with localcontext(_CTX):
        means = [sum((mat[r][c] for r in range(t_len)), _ZERO) / _D(t_len) for c in range(n_assets)]
        centered = [[mat[r][c] - means[c] for c in range(n_assets)] for r in range(t_len)]
        denom = _D(t_len - 1)
        cov = [[_ZERO] * n_assets for _ in range(n_assets)]
        trace = _ZERO
        for i in range(n_assets):
            for j in range(i, n_assets):
                s = sum((centered[r][i] * centered[r][j] for r in range(t_len)), _ZERO) / denom
                cov[i][j] = s
                cov[j][i] = s
            trace += cov[i][i]
        if trace <= _ZERO:
            return _ZERO
        # Deterministic power iteration for dominant eigenvalue lambda_1 of symmetric PSD covariance matrix
        v = [_ONE / _dec_sqrt(_D(n_assets))] * n_assets
        lam = _ZERO
        for _ in range(power_iters):
            w = [sum((cov[i][j] * v[j] for j in range(n_assets)), _ZERO) for i in range(n_assets)]
            norm = _dec_sqrt(sum((x * x for x in w), _ZERO))
            if norm <= _ZERO:
                return _ZERO
            v = [x / norm for x in w]
            lam = sum((v[i] * sum((cov[i][j] * v[j] for j in range(n_assets)), _ZERO) for i in range(n_assets)), _ZERO)
        ratio = lam / trace
        if ratio < _ZERO:
            return _ZERO
        if ratio > _ONE:
            return _ONE
        return _q(ratio, _Q6)


def compute_absorb_gate_decisions(
    dates_iso: Sequence[str],
    asset_returns: Sequence[Sequence[Decimal]],
    raw_short_trend_weights: Sequence[Decimal],
    raw_long_trend_weights: Sequence[Decimal],
    *,
    window: int = 10,
    history_window: int = 30,
    min_history: int = 10,
    quantile_pct: Decimal = ABSORB_QUANTILE_PCT,
) -> list[dict[str, Any]]:
    """Pure causal Cluster 209 gate: sets short trend leg to 0 when absorption > trailing Q80 & 30d market < 0."""
    n = len(dates_iso)
    if not (len(asset_returns) == len(raw_short_trend_weights) == len(raw_long_trend_weights) == n):
        raise W49ClosureValidationError("absorb_gate input lengths must match")
    if n < window + min_history:
        raise W49ClosureValidationError("absorb_gate requires at least window + min_history rows")

    q_pct = _D_strict(quantile_pct, "quantile_pct", allow_negative=False, max_val=_HUNDRED)
    abs_hist: list[Decimal] = []
    decisions: list[dict[str, Any]] = []
    prev_d = ""

    with localcontext(_CTX):
        for t in range(n):
            d_iso = _strict_iso_date(dates_iso[t], f"dates[{t}]")
            if prev_d and d_iso <= prev_d:
                raise W49ClosureValidationError("absorb_gate dates must be strictly increasing")
            prev_d = d_iso
            w_short = _D_strict(raw_short_trend_weights[t], f"short_w[{t}]")
            w_long = _D_strict(raw_long_trend_weights[t], f"long_w[{t}]", allow_negative=False)
            if w_short > _ZERO:
                raise W49ClosureValidationError(f"raw_short_trend_weights[{t}] must be <= 0")

            if t + 1 < window:
                ar = None
                mkt_cum = _ZERO
                gate_active = False
                thresh = None
            else:
                win_slice = asset_returns[t - window + 1 : t + 1]
                ar = compute_absorption_ratio_decimal(win_slice)
                # Equal-weight market cumulative return over window
                mkt_cum = sum((_dec_mean(row) for row in win_slice), _ZERO)
                if len(abs_hist) >= min_history:
                    trailing = sorted(abs_hist[-history_window:])
                    thresh = _dec_percentile(trailing, q_pct)
                    gate_active = bool(ar > thresh and mkt_cum < _ZERO)
                else:
                    thresh = None
                    gate_active = False
                abs_hist.append(ar)

            eff_short = _ZERO if gate_active else w_short
            decisions.append({
                "date_iso": d_iso,
                "absorption_ratio": _ds(ar, _Q6) if ar is not None else None,
                "threshold_q80": _ds(thresh, _Q6) if thresh is not None else None,
                "window_market_ret": _ds(mkt_cum, _Q6),
                "gate_active": gate_active,
                "effective_short_weight": _ds(eff_short, _Q6),
                "effective_long_weight": _ds(w_long, _Q6),
            })
    return decisions


def evaluate_absorb_gate_fresh_trial(
    dates_iso: Sequence[str],
    asset_returns: Sequence[Sequence[Decimal]],
    raw_short_trend_weights: Sequence[Decimal],
    raw_long_trend_weights: Sequence[Decimal],
    forward_short_returns: Sequence[Decimal],
    forward_long_returns: Sequence[Decimal],
    *,
    fresh_start_iso: str = ABSORB_FRESH_START_ISO,
    window: int = 10,
    history_window: int = 30,
    min_history: int = 10,
    taker_bp: Decimal = _D("4.5"),
    is_real_venue_data: bool = False,
) -> dict[str, Any]:
    """Evaluate Cluster 209 absorb_gate strictly on fresh data >= fresh_start_iso."""
    fresh_cut = _strict_iso_date(fresh_start_iso, "fresh_start_iso")
    decisions = compute_absorb_gate_decisions(
        dates_iso,
        asset_returns,
        raw_short_trend_weights,
        raw_long_trend_weights,
        window=window,
        history_window=history_window,
        min_history=min_history,
    )
    fee = _D_strict(taker_bp, "taker_bp", allow_negative=False) / _BPS
    ungated_rets: list[Decimal] = []
    gated_rets: list[Decimal] = []
    pre_fresh_excluded = 0
    gated_days = 0
    prev_ug_s = _ZERO
    prev_g_s = _ZERO
    prev_l = _ZERO

    with localcontext(_CTX):
        for t, dec in enumerate(decisions):
            r_s = _D_strict(forward_short_returns[t], f"fwd_short[{t}]")
            r_l = _D_strict(forward_long_returns[t], f"fwd_long[{t}]")
            raw_s = _D_strict(raw_short_trend_weights[t], f"raw_s[{t}]")
            eff_s = _D(dec["effective_short_weight"])
            eff_l = _D(dec["effective_long_weight"])
            ug_cost = (abs(raw_s - prev_ug_s) + abs(eff_l - prev_l)) * fee
            g_cost = (abs(eff_s - prev_g_s) + abs(eff_l - prev_l)) * fee
            prev_ug_s, prev_g_s, prev_l = raw_s, eff_s, eff_l
            if dec["date_iso"] < fresh_cut:
                pre_fresh_excluded += 1
                continue
            if dec["gate_active"]:
                gated_days += 1
            ungated_rets.append(raw_s * r_s + eff_l * r_l - ug_cost)
            gated_rets.append(eff_s * r_s + eff_l * r_l - g_cost)

    sr_ungated = _dec_sharpe(ungated_rets, 365)
    sr_gated = _dec_sharpe(gated_rets, 365)
    dd_ungated = _dec_max_drawdown(ungated_rets)
    dd_gated = _dec_max_drawdown(gated_rets)
    improved = bool(len(gated_rets) >= 10 and (sr_gated > sr_ungated or dd_gated < dd_ungated))

    if not gated_rets or not is_real_venue_data:
        verdict = VERDICT_AWAITING_EXTERNAL_VENUE_DATA
    else:
        verdict = VERDICT_REAL_DATA_VERIFIED if improved else VERDICT_REAL_DATA_RECORDED_FAILURE

    return {
        "engine": "absorb_gate_209_fresh",
        "owner_lock_lifted_date": OWNER_LOCK_LIFTED_DATE,
        "fresh_start_iso": fresh_cut,
        "pre_fresh_bars_excluded": pre_fresh_excluded,
        "fresh_bars_evaluated": len(gated_rets),
        "gated_days": gated_days,
        "ungated_sharpe": _ds(sr_ungated, _Q4),
        "gated_sharpe": _ds(sr_gated, _Q4),
        "ungated_max_dd": _ds(dd_ungated, _Q6),
        "gated_max_dd": _ds(dd_gated, _Q6),
        "gate_improved_book": improved,
        "verdict": verdict,
    }


def prove_absorb_gate_causality(
    dates_iso: Sequence[str],
    asset_returns: Sequence[Sequence[Decimal]],
    raw_short_trend_weights: Sequence[Decimal],
    raw_long_trend_weights: Sequence[Decimal],
    *,
    window: int = 8,
    history_window: int = 20,
    min_history: int = 6,
) -> dict[str, Any]:
    rows = list(zip(dates_iso, asset_returns, raw_short_trend_weights, raw_long_trend_weights))

    def _sig(seq: Sequence[tuple[str, Sequence[Decimal], Decimal, Decimal]]) -> list[dict[str, Any]]:
        ds = [x[0] for x in seq]
        ar = [x[1] for x in seq]
        sw = [x[2] for x in seq]
        lw = [x[3] for x in seq]
        return compute_absorb_gate_decisions(
            ds, ar, sw, lw, window=window, history_window=history_window, min_history=min_history
        )

    def _mutate(seq: Sequence[tuple[str, Sequence[Decimal], Decimal, Decimal]], cut: int, rng: random.Random) -> list[Any]:
        out = list(seq[: cut + 1])
        suffix = list(seq[cut + 1 :])
        perm = list(range(len(suffix)))
        rng.shuffle(perm)
        if perm == list(range(len(suffix))) and len(perm) > 1:
            perm = list(reversed(perm))
        for k, src_idx in enumerate(perm):
            d_orig = suffix[k][0]
            _, ar_src, sw_src, lw_src = suffix[src_idx]
            mut_ar = [x * _D("-1.4") if (k + j) % 2 == 0 else x * _D("1.3") for j, x in enumerate(ar_src)]
            out.append((d_orig, mut_ar, sw_src, lw_src))
        return out

    return prove_signal_causality("absorb_gate_209_fresh", rows, _sig, _mutate, cut_idx=max(window + min_history + 1, len(rows) // 2))


# ===========================================================================
# 3. `stop_throttle_regime_study` (4x ATR(20) + BTC-MA200 / Box-Rate Throttle)
# ===========================================================================


@dataclass(frozen=True)
class RegimeBar:
    """Single daily bar for stop/throttle regime comparison."""

    date_iso: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    btc_close: Decimal
    box_spread_vs_tbill_bp: Decimal
    raw_signal_weight: Decimal  # intended strategy exposure in [-1, 1]


def compute_stop_throttle_regime_decisions(
    bars: Sequence[RegimeBar],
    *,
    atr_window: int = STOP_ATR_WINDOW,
    atr_mult: Decimal = STOP_ATR_MULT,
    btc_ma_window: int = REGIME_BTC_MA_WINDOW,
    box_stress_bp: Decimal = REGIME_BOX_STRESS_BP,
    box_crisis_bp: Decimal = REGIME_BOX_CRISIS_BP,
) -> list[dict[str, Any]]:
    """Pure causal 4x ATR(20) stop + dual BTC-MA200 / Box-rate stress regime throttle."""
    if not bars:
        raise W49ClosureValidationError("stop_throttle_regime_study requires non-empty bars")
    am = _D_strict(atr_mult, "atr_mult", allow_negative=False, allow_zero=False)
    bs = _D_strict(box_stress_bp, "box_stress_bp", allow_negative=False)
    bc = _D_strict(box_crisis_bp, "box_crisis_bp", allow_negative=False)
    if bc < bs:
        raise W49ClosureValidationError("box_crisis_bp must be >= box_stress_bp")

    trs: list[Decimal] = []
    btc_closes: list[Decimal] = []
    prev_close: Decimal | None = None
    prev_date = ""
    in_pos = False
    peak_close = _ZERO
    out: list[dict[str, Any]] = []

    with localcontext(_CTX):
        for t, bar in enumerate(bars):
            d_iso = _strict_iso_date(bar.date_iso, f"bars[{t}].date_iso")
            if prev_date and d_iso <= prev_date:
                raise W49ClosureValidationError("bars must have strictly increasing dates")
            prev_date = d_iso
            hi = _D_strict(bar.high, f"bars[{t}].high", allow_negative=False, allow_zero=False)
            lo = _D_strict(bar.low, f"bars[{t}].low", allow_negative=False, allow_zero=False)
            cl = _D_strict(bar.close, f"bars[{t}].close", allow_negative=False, allow_zero=False)
            _D_strict(bar.open, f"bars[{t}].open", allow_negative=False, allow_zero=False)
            if lo > hi:
                raise W49ClosureValidationError(f"bars[{t}] low > high")
            btc_c = _D_strict(bar.btc_close, f"bars[{t}].btc_close", allow_negative=False, allow_zero=False)
            box_bp = _D_strict(bar.box_spread_vs_tbill_bp, f"bars[{t}].box_spread_vs_tbill_bp")
            raw_w = _D_strict(bar.raw_signal_weight, f"bars[{t}].raw_signal_weight")

            tr = hi - lo if prev_close is None else max(hi - lo, abs(hi - prev_close), abs(lo - prev_close))
            trs.append(tr)
            prev_close = cl
            btc_closes.append(btc_c)

            atr20 = _dec_mean(trs[-atr_window:]) if len(trs) >= atr_window else None
            btc_ma = _dec_mean(btc_closes[-btc_ma_window:]) if len(btc_closes) >= btc_ma_window else None

            btc_stress = bool(btc_ma is not None and btc_c < btc_ma)
            box_stress = bool(box_bp >= bs)
            box_crisis = bool(box_bp >= bc)

            if box_crisis or (btc_stress and box_stress):
                regime_mult = _D("0.25")
                regime_state = "CRISIS_DELEVERAGE"
            elif btc_stress or box_stress:
                regime_mult = _D("0.50")
                regime_state = "STRESS_HALF_SCALE"
            else:
                regime_mult = _ONE
                regime_state = "CALM_UNTHROTTLED"

            stopped_out = False
            if in_pos:
                if cl > peak_close:
                    peak_close = cl
                if atr20 is not None and cl < (peak_close - am * atr20):
                    stopped_out = True
                    in_pos = False
                    peak_close = _ZERO
                elif raw_w == _ZERO:
                    in_pos = False
                    peak_close = _ZERO
            else:
                if raw_w != _ZERO and atr20 is not None:
                    in_pos = True
                    peak_close = cl

            eff_w = _ZERO if (stopped_out or not in_pos) else _q(raw_w * regime_mult, _Q6)
            out.append({
                "date_iso": d_iso,
                "atr20": _ds(atr20, _Q6) if atr20 is not None else None,
                "btc_ma": _ds(btc_ma, _Q4) if btc_ma is not None else None,
                "btc_stress": btc_stress,
                "box_stress": box_stress,
                "regime_state": regime_state,
                "regime_multiplier": _ds(regime_mult, _Q2),
                "atr4_stopped_out": stopped_out,
                "effective_weight": _ds(eff_w, _Q6),
            })
    return out


def evaluate_stop_throttle_regime_study(
    bars: Sequence[RegimeBar],
    *,
    atr_window: int = STOP_ATR_WINDOW,
    atr_mult: Decimal = STOP_ATR_MULT,
    btc_ma_window: int = REGIME_BTC_MA_WINDOW,
    box_stress_bp: Decimal = REGIME_BOX_STRESS_BP,
    box_crisis_bp: Decimal = REGIME_BOX_CRISIS_BP,
    legacy_stop_pct: Decimal = LEGACY_FIXED_STOP_PCT,
    legacy_flat_throttle_dd: Decimal = _D("0.015"),
    taker_bp: Decimal = _D("4.5"),
    slip_bp: Decimal = _D("2.0"),
    is_real_venue_data: bool = False,
) -> dict[str, Any]:
    """Compare 4x ATR(20) + dual BTC-MA200/Box-rate regime throttle vs legacy always-on 10% stop throttle."""
    decisions = compute_stop_throttle_regime_decisions(
        bars,
        atr_window=atr_window,
        atr_mult=atr_mult,
        btc_ma_window=btc_ma_window,
        box_stress_bp=box_stress_bp,
        box_crisis_bp=box_crisis_bp,
    )
    cost_rate = (_D_strict(taker_bp, "taker_bp", allow_negative=False) + _D_strict(slip_bp, "slip_bp", allow_negative=False)) / _BPS
    l_stop = _D_strict(legacy_stop_pct, "legacy_stop_pct", allow_negative=False, allow_zero=False)
    l_dd = _D_strict(legacy_flat_throttle_dd, "legacy_flat_throttle_dd", allow_negative=False)

    regime_rets: list[Decimal] = []
    legacy_rets: list[Decimal] = []
    atr4_stopouts = 0
    legacy_stopouts = 0
    regime_binding_days = 0
    legacy_binding_days = 0

    prev_reg_w = _ZERO
    prev_leg_w = _ZERO
    leg_in = False
    leg_peak = _ZERO
    leg_eq = _ONE
    leg_eq_peak = _ONE

    with localcontext(_CTX):
        for t in range(len(bars) - 1):
            dec = decisions[t]
            cur_bar = bars[t]
            nxt_bar = bars[t + 1]
            bar_ret = (nxt_bar.close - cur_bar.close) / cur_bar.close

            # Regime book
            reg_w = _D(dec["effective_weight"])
            if dec["atr4_stopped_out"]:
                atr4_stopouts += 1
            if _D(dec["regime_multiplier"]) < _ONE:
                regime_binding_days += 1
            reg_cost = abs(reg_w - prev_reg_w) * cost_rate
            regime_rets.append(reg_w * bar_ret - reg_cost)
            prev_reg_w = reg_w

            # Legacy book: fixed 10% stop + tight flat DD throttle
            if leg_in:
                if cur_bar.close > leg_peak:
                    leg_peak = cur_bar.close
                if cur_bar.close < leg_peak * (_ONE - l_stop):
                    legacy_stopouts += 1
                    leg_in = False
                    leg_peak = _ZERO
            elif cur_bar.raw_signal_weight != _ZERO:
                leg_in = True
                leg_peak = cur_bar.close

            dd_now = _ONE - (leg_eq / leg_eq_peak) if leg_eq_peak > _ZERO else _ZERO
            if dd_now >= l_dd:
                leg_scale = _D("0.25")
                legacy_binding_days += 1
            else:
                leg_scale = _ONE
            leg_w = _q(cur_bar.raw_signal_weight * leg_scale, _Q6) if leg_in else _ZERO
            leg_cost = abs(leg_w - prev_leg_w) * cost_rate
            l_ret = leg_w * bar_ret - leg_cost
            legacy_rets.append(l_ret)
            prev_leg_w = leg_w
            leg_eq = leg_eq * (_ONE + l_ret)
            if leg_eq > leg_eq_peak:
                leg_eq_peak = leg_eq

    n_eval = max(1, len(regime_rets))
    reg_bind_pct = _D(regime_binding_days) / _D(n_eval)
    leg_bind_pct = _D(legacy_binding_days) / _D(n_eval)
    reg_sr = _dec_sharpe(regime_rets, 365)
    leg_sr = _dec_sharpe(legacy_rets, 365)
    reg_dd = _dec_max_drawdown(regime_rets)
    leg_dd = _dec_max_drawdown(legacy_rets)
    freed = bool(reg_bind_pct < _D("0.85"))
    verdict = (
        (VERDICT_REAL_DATA_VERIFIED if (freed and reg_sr >= leg_sr) else VERDICT_REAL_DATA_RECORDED_FAILURE)
        if is_real_venue_data
        else VERDICT_AWAITING_EXTERNAL_VENUE_DATA
    )
    return {
        "engine": "stop_throttle_regime_study",
        "atr_stop_rule": f"{_ds(atr_mult, _Q2)}x_ATR({atr_window})",
        "btc_ma_window": btc_ma_window,
        "box_stress_threshold_bp": _ds(box_stress_bp, _Q2),
        "box_crisis_threshold_bp": _ds(box_crisis_bp, _Q2),
        "legacy_reference_binding_days": list(LEGACY_THROTTLE_BINDING_REF_DAYS),
        "bars_evaluated": len(regime_rets),
        "regime_throttle_binding_days": regime_binding_days,
        "regime_throttle_binding_pct": _ds(reg_bind_pct, _Q4),
        "legacy_throttle_binding_days": legacy_binding_days,
        "legacy_throttle_binding_pct": _ds(leg_bind_pct, _Q4),
        "atr4_stopouts": atr4_stopouts,
        "legacy_fixed_10pct_stopouts": legacy_stopouts,
        "regime_net_sharpe": _ds(reg_sr, _Q4),
        "legacy_net_sharpe": _ds(leg_sr, _Q4),
        "regime_max_dd": _ds(reg_dd, _Q6),
        "legacy_max_dd": _ds(leg_dd, _Q6),
        "freed_from_always_on_throttle": freed,
        "verdict": verdict,
    }


def prove_stop_throttle_causality(
    bars: Sequence[RegimeBar],
    *,
    atr_window: int = 5,
    btc_ma_window: int = 10,
) -> dict[str, Any]:
    def _sig(seq: Sequence[RegimeBar]) -> list[dict[str, Any]]:
        return compute_stop_throttle_regime_decisions(seq, atr_window=atr_window, btc_ma_window=btc_ma_window)

    def _mutate(seq: Sequence[RegimeBar], cut: int, rng: random.Random) -> list[RegimeBar]:
        out = list(seq[: cut + 1])
        suffix = list(seq[cut + 1 :])
        perm = list(range(len(suffix)))
        rng.shuffle(perm)
        if perm == list(range(len(suffix))) and len(perm) > 1:
            perm = list(reversed(perm))
        for k, src_idx in enumerate(perm):
            d_orig = suffix[k].date_iso
            s = suffix[src_idx]
            mult = _D("0.72") if k % 2 == 0 else _D("1.18")
            out.append(
                RegimeBar(
                    date_iso=d_orig,
                    open=_q(s.open * mult, _Q4),
                    high=_q(s.high * mult, _Q4),
                    low=_q(s.low * mult, _Q4),
                    close=_q(s.close * mult, _Q4),
                    btc_close=_q(s.btc_close * mult, _Q4),
                    box_spread_vs_tbill_bp=s.box_spread_vs_tbill_bp + _D("45"),
                    raw_signal_weight=s.raw_signal_weight,
                )
            )
        return out

    return prove_signal_causality("stop_throttle_regime_study", bars, _sig, _mutate, cut_idx=max(btc_ma_window + 2, len(bars) // 2))


# ===========================================================================
# 4. `vol_premium_deribit` (Wing-Hedged + Regime-Gated Real-Deribit Evaluator)
# ===========================================================================


@dataclass(frozen=True)
class DeribitOptionCycle:
    """Single weekly/monthly Deribit short-strangle + long-tail-wing cycle (NO mid fills)."""

    cycle_id: str
    entry_date_iso: str
    expiry_date_iso: str
    underlying_entry_px: Decimal
    underlying_expiry_px: Decimal
    short_put_strike: Decimal
    short_put_bid: Decimal          # executable SELL price (never mid)
    short_call_strike: Decimal
    short_call_bid: Decimal         # executable SELL price (never mid)
    wing_put_strike: Decimal
    wing_put_ask: Decimal           # executable BUY price (never mid)
    wing_call_strike: Decimal
    wing_call_ask: Decimal          # executable BUY price (never mid)
    implied_vol_annual: Decimal     # decision-time ATM IV for half-vol targeting
    btc_above_ma200: bool           # decision-time trend regime
    roc_reset_calm_ok: bool         # decision-time ROC-reset calm-uptrend gate
    box_spread_vs_tbill_bp: Decimal # decision-time rate stress signal


def _deribit_option_fee_usd(underlying_px: Decimal, option_px: Decimal) -> Decimal:
    """Deribit exact fee: min(3 bp of underlying, 12.5% of option premium)."""
    with localcontext(_CTX):
        return min(underlying_px * DERIBIT_FEE_UNDERLYING_FRAC, option_px * DERIBIT_FEE_PREMIUM_CAP_FRAC)


def score_deribit_vol_premium_cycle(
    cycle: DeribitOptionCycle,
    *,
    target_vol: Decimal = VOL_PREMIUM_HALF_TARGET_VOL,
    box_stress_bp: Decimal = REGIME_BOX_STRESS_BP,
) -> dict[str, Any]:
    """Score one Deribit wing-hedged + regime-gated vol-premium cycle with exact Decimal payoffs."""
    entry_d = _strict_iso_date(cycle.entry_date_iso, "entry_date_iso")
    exp_d = _strict_iso_date(cycle.expiry_date_iso, "expiry_date_iso")
    if exp_d <= entry_d:
        raise W49ClosureValidationError(f"cycle {cycle.cycle_id}: expiry must be after entry")
    s0 = _D_strict(cycle.underlying_entry_px, "underlying_entry_px", allow_negative=False, allow_zero=False)
    sT = _D_strict(cycle.underlying_expiry_px, "underlying_expiry_px", allow_negative=False, allow_zero=False)
    kp = _D_strict(cycle.short_put_strike, "short_put_strike", allow_negative=False, allow_zero=False)
    kc = _D_strict(cycle.short_call_strike, "short_call_strike", allow_negative=False, allow_zero=False)
    wp = _D_strict(cycle.wing_put_strike, "wing_put_strike", allow_negative=False, allow_zero=False)
    wc = _D_strict(cycle.wing_call_strike, "wing_call_strike", allow_negative=False, allow_zero=False)
    if not (wp < kp < kc < wc):
        raise W49ClosureValidationError(f"cycle {cycle.cycle_id}: strikes must satisfy wing_put < short_put < short_call < wing_call")

    sp_bid = _D_strict(cycle.short_put_bid, "short_put_bid", allow_negative=False)
    sc_bid = _D_strict(cycle.short_call_bid, "short_call_bid", allow_negative=False)
    wp_ask = _D_strict(cycle.wing_put_ask, "wing_put_ask", allow_negative=False)
    wc_ask = _D_strict(cycle.wing_call_ask, "wing_call_ask", allow_negative=False)
    iv = _D_strict(cycle.implied_vol_annual, "implied_vol_annual", allow_negative=False, allow_zero=False)
    box_bp = _D_strict(cycle.box_spread_vs_tbill_bp, "box_spread_vs_tbill_bp")
    tvol = _D_strict(target_vol, "target_vol", allow_negative=False, allow_zero=False)
    bs = _D_strict(box_stress_bp, "box_stress_bp", allow_negative=False)

    regime_open = bool(cycle.btc_above_ma200 and cycle.roc_reset_calm_ok and box_bp < bs)
    with localcontext(_CTX):
        # Half-vol target notional scale capped at 0.50x
        notional_scale = min(_HALF, tvol / iv) if regime_open else _ZERO
        gross_credit = sp_bid + sc_bid
        wing_debit = wp_ask + wc_ask
        net_credit = gross_credit - wing_debit
        fees = (
            _deribit_option_fee_usd(s0, sp_bid)
            + _deribit_option_fee_usd(s0, sc_bid)
            + _deribit_option_fee_usd(s0, wp_ask)
            + _deribit_option_fee_usd(s0, wc_ask)
        )
        # Iron condor bounded payoff at expiry per 1 underlying unit
        short_put_loss = max(_ZERO, kp - sT)
        short_call_loss = max(_ZERO, sT - kc)
        wing_put_gain = max(_ZERO, wp - sT)
        wing_call_gain = max(_ZERO, sT - wc)
        unhedged_payoff = gross_credit - short_put_loss - short_call_loss
        hedged_payoff = net_credit - short_put_loss - short_call_loss + wing_put_gain + wing_call_gain - fees
        max_bounded_loss = max(kp - wp, wc - kc) - net_credit + fees

        hedged_ret = (hedged_payoff / s0) * notional_scale if regime_open else _ZERO
        unhedged_ret = (unhedged_payoff / s0) * min(_ONE, (tvol * _TWO) / iv)

    return {
        "cycle_id": _strict_str(cycle.cycle_id, "cycle_id"),
        "entry_date_iso": entry_d,
        "expiry_date_iso": exp_d,
        "regime_open": regime_open,
        "notional_scale": _ds(notional_scale, _Q4),
        "gross_credit_usd": _ds(gross_credit, _Q4),
        "wing_debit_usd": _ds(wing_debit, _Q4),
        "deribit_fees_usd": _ds(fees, _Q4),
        "max_bounded_loss_per_unit_usd": _ds(max_bounded_loss, _Q4),
        "wing_hedged_net_ret": _ds(hedged_ret, _Q6),
        "legacy_unhedged_ret": _ds(unhedged_ret, _Q6),
    }


def evaluate_vol_premium_deribit(
    cycles: Sequence[DeribitOptionCycle],
    *,
    target_vol: Decimal = VOL_PREMIUM_HALF_TARGET_VOL,
    box_stress_bp: Decimal = REGIME_BOX_STRESS_BP,
    is_real_deribit_archive: bool = False,
) -> dict[str, Any]:
    """Evaluate wing-hedged + regime-gated Deribit vol premium across cycles."""
    scored = [score_deribit_vol_premium_cycle(c, target_vol=target_vol, box_stress_bp=box_stress_bp) for c in cycles]
    hedged_rets = [_D(r["wing_hedged_net_ret"]) for r in scored]
    unhedged_rets = [_D(r["legacy_unhedged_ret"]) for r in scored]
    active_cycles = sum(1 for r in scored if r["regime_open"])

    sr_h = _dec_sharpe(hedged_rets, 52)
    dd_h = _dec_max_drawdown(hedged_rets)
    dd_u = _dec_max_drawdown(unhedged_rets)
    passes = bool(active_cycles >= 4 and sr_h > _D("0.75") and dd_h < _D("0.15"))

    if not scored or not is_real_deribit_archive:
        verdict = VERDICT_AWAITING_EXTERNAL_VENUE_DATA
    else:
        verdict = VERDICT_REAL_DATA_VERIFIED if passes else VERDICT_REAL_DATA_RECORDED_FAILURE

    return {
        "engine": "vol_premium_deribit_wing_hedged",
        "half_vol_target": _ds(target_vol, _Q4),
        "cycles_total": len(scored),
        "cycles_traded_regime_open": active_cycles,
        "cycles_gated_flat": len(scored) - active_cycles,
        "wing_hedged_sharpe": _ds(sr_h, _Q4),
        "wing_hedged_max_dd": _ds(dd_h, _Q6),
        "legacy_unhedged_max_dd": _ds(dd_u, _Q6),
        "tail_dd_reduced": bool(dd_h <= dd_u),
        "risk_reductions_always_allowed": True,
        "verdict": verdict,
        "unblock_requirement": None if is_real_deribit_archive else "Deribit historical/live options archive feed",
        "cycles": scored,
    }


def prove_vol_premium_causality(cycles: Sequence[DeribitOptionCycle]) -> dict[str, Any]:
    """Prove vol_premium entry decisions (regime_open & notional_scale) use only decision-time inputs."""
    def _sig(seq: Sequence[DeribitOptionCycle]) -> list[dict[str, Any]]:
        out = []
        for c in seq:
            s = score_deribit_vol_premium_cycle(c)
            out.append({"cycle_id": s["cycle_id"], "regime_open": s["regime_open"], "notional_scale": s["notional_scale"]})
        return out

    def _mutate(seq: Sequence[DeribitOptionCycle], cut: int, rng: random.Random) -> list[DeribitOptionCycle]:
        out = list(seq[: cut + 1])
        suffix = list(seq[cut + 1 :])
        perm = list(range(len(suffix)))
        rng.shuffle(perm)
        if perm == list(range(len(suffix))) and len(perm) > 1:
            perm = list(reversed(perm))
        for k, src_idx in enumerate(perm):
            orig = suffix[k]
            s = suffix[src_idx]
            out.append(
                DeribitOptionCycle(
                    cycle_id=orig.cycle_id,
                    entry_date_iso=orig.entry_date_iso,
                    expiry_date_iso=orig.expiry_date_iso,
                    underlying_entry_px=s.underlying_entry_px,
                    underlying_expiry_px=s.underlying_expiry_px,
                    short_put_strike=s.short_put_strike,
                    short_put_bid=s.short_put_bid,
                    short_call_strike=s.short_call_strike,
                    short_call_bid=s.short_call_bid,
                    wing_put_strike=s.wing_put_strike,
                    wing_put_ask=s.wing_put_ask,
                    wing_call_strike=s.wing_call_strike,
                    wing_call_ask=s.wing_call_ask,
                    implied_vol_annual=s.implied_vol_annual + _D("0.15"),
                    btc_above_ma200=not s.btc_above_ma200,
                    roc_reset_calm_ok=s.roc_reset_calm_ok,
                    box_spread_vs_tbill_bp=s.box_spread_vs_tbill_bp + _D("60"),
                )
            )
        return out

    return prove_signal_causality("vol_premium_deribit", cycles, _sig, _mutate)


# ===========================================================================
# 5. Maker-Only Post-Only Re-Evaluators (`hour_season` #241, `lead_lag` C243,
#    and cost-rejected idea families)
# ===========================================================================


@dataclass(frozen=True)
class HourlyMakerBar:
    """Single 1h bar for queue-safe post-only maker evaluation."""

    ts_iso: str
    hour_utc: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    btc_prev_1h_ret: Decimal = _ZERO


def simulate_maker_only_trades(
    bars: Sequence[HourlyMakerBar],
    target_directions: Sequence[int],  # -1, 0, +1 decided at bar open (using data strictly < bar)
    *,
    maker_fee_bp: Decimal = MAKER_HL_FEE_BP,
    taker_fee_bp: Decimal = MAKER_TAKER_FORCED_EXIT_BP,
    taker_slip_bp: Decimal = _D("2.0"),
    queue_buffer_bp: Decimal = MAKER_DEFAULT_QUEUE_BUFFER_BP,
    adverse_selection_bp: Decimal = MAKER_DEFAULT_ADVERSE_BP,
) -> dict[str, Any]:
    """Queue-safe post-only maker execution simulator (NO mid fills; forced taker exit if exit limit misses)."""
    if len(bars) != len(target_directions):
        raise W49ClosureValidationError("bars and target_directions must have equal length")
    mf = _D_strict(maker_fee_bp, "maker_fee_bp") / _BPS
    tf = (_D_strict(taker_fee_bp, "taker_fee_bp", allow_negative=False) + _D_strict(taker_slip_bp, "taker_slip_bp", allow_negative=False)) / _BPS
    qb = _D_strict(queue_buffer_bp, "queue_buffer_bp", allow_negative=False) / _BPS
    adv = _D_strict(adverse_selection_bp, "adverse_selection_bp", allow_negative=False) / _BPS

    maker_rets: list[Decimal] = []
    taker_rets: list[Decimal] = []
    attempted = 0
    maker_filled = 0
    forced_taker_exits = 0

    with localcontext(_CTX):
        for i, (b, side) in enumerate(zip(bars, target_directions)):
            if side not in (-1, 0, 1):
                raise W49ClosureValidationError(f"target_directions[{i}] must be in (-1, 0, 1)")
            op = _D_strict(b.open, f"bars[{i}].open", allow_negative=False, allow_zero=False)
            hi = _D_strict(b.high, f"bars[{i}].high", allow_negative=False, allow_zero=False)
            lo = _D_strict(b.low, f"bars[{i}].low", allow_negative=False, allow_zero=False)
            cl = _D_strict(b.close, f"bars[{i}].close", allow_negative=False, allow_zero=False)
            if lo > hi:
                raise W49ClosureValidationError(f"bars[{i}] low > high")
            if side == 0:
                maker_rets.append(_ZERO)
                taker_rets.append(_ZERO)
                continue
            attempted += 1
            raw_bar_ret = _D(side) * ((cl - op) / op)
            # Taker benchmark (entry + exit taker + slippage)
            taker_rets.append(raw_bar_ret - _TWO * tf)

            if side == 1:
                entry_lim = op * (_ONE - qb)
                filled_entry = lo <= entry_lim
                exit_lim = cl * (_ONE + qb)
                filled_exit = hi >= exit_lim
            else:
                entry_lim = op * (_ONE + qb)
                filled_entry = hi >= entry_lim
                exit_lim = cl * (_ONE - qb)
                filled_exit = lo <= exit_lim

            if not filled_entry:
                maker_rets.append(_ZERO)
                continue
            maker_filled += 1
            gross_trade = _D(side) * ((exit_lim - entry_lim) / entry_lim) if filled_exit else _D(side) * ((cl - entry_lim) / entry_lim)
            if filled_exit:
                cost = _TWO * mf + adv
            else:
                forced_taker_exits += 1
                cost = mf + tf + adv
            maker_rets.append(gross_trade - cost)

    maker_mean_bp = _dec_mean(maker_rets) * _BPS
    taker_mean_bp = _dec_mean(taker_rets) * _BPS
    return {
        "bars": len(bars),
        "signals_attempted": attempted,
        "maker_entries_filled": maker_filled,
        "fill_rate": _ds(_D(maker_filled) / _D(attempted), _Q4) if attempted else "0.0000",
        "forced_taker_exits": forced_taker_exits,
        "maker_mean_ret_bp": _ds(maker_mean_bp, _Q4),
        "taker_mean_ret_bp": _ds(taker_mean_bp, _Q4),
        "maker_sharpe": _ds(_dec_sharpe(maker_rets, 8760), _Q4),
        "taker_sharpe": _ds(_dec_sharpe(taker_rets, 8760), _Q4),
        "maker_flips_positive": bool(maker_mean_bp > _ZERO and taker_mean_bp <= _ZERO),
    }


def evaluate_hour_season_and_lead_lag_maker(
    bars: Sequence[HourlyMakerBar],
    *,
    hour_season_hours_utc: Sequence[int] = (21, 22),
    lead_lag_btc_threshold: Decimal = _D("0.006"),
    is_real_venue_data: bool = False,
) -> dict[str, Any]:
    """Re-evaluate `hour_season` (#241) & `lead_lag` (C243) strictly under post-only maker execution."""
    hs_set = {_strict_int(h, "hour_utc", 0, 23) for h in hour_season_hours_utc}
    thr = _D_strict(lead_lag_btc_threshold, "lead_lag_btc_threshold", allow_negative=False, allow_zero=False)

    hs_dirs = [1 if b.hour_utc in hs_set else 0 for b in bars]
    ll_dirs = [
        (1 if b.btc_prev_1h_ret >= thr else (-1 if b.btc_prev_1h_ret <= -thr else 0))
        for b in bars
    ]

    hs_res = simulate_maker_only_trades(bars, hs_dirs)
    ll_res = simulate_maker_only_trades(bars, ll_dirs)
    verdict = (
        (
            VERDICT_REAL_DATA_VERIFIED
            if (_D(hs_res["maker_mean_ret_bp"]) > _ZERO or _D(ll_res["maker_mean_ret_bp"]) > _ZERO)
            else VERDICT_REAL_DATA_RECORDED_FAILURE
        )
        if is_real_venue_data
        else VERDICT_AWAITING_EXTERNAL_VENUE_DATA
    )
    return {
        "engine": "maker_only_cost_revival",
        "hour_season_241": hs_res,
        "lead_lag_c243": ll_res,
        "verdict": verdict,
    }


def retriage_cost_rejected_idea_families(
    rows_or_csv: Sequence[Mapping[str, Any]] | Path,
) -> dict[str, Any]:
    """Filter `REJECT` idea families from docs/idea_triage.csv whose failure was cost/fees/spread."""
    if isinstance(rows_or_csv, Path):
        if not rows_or_csv.is_file():
            return {"source_found": False, "cost_rejected_count": 0, "candidates": [], "verdict": VERDICT_DATA_UNAVAILABLE}
        with rows_or_csv.open(encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
    else:
        rows = list(rows_or_csv)

    cost_keywords = ("cost", "fee", "taker", "spread", "slippage", "turnover", "round trip", "round-trip", "friction")
    candidates: list[dict[str, Any]] = []
    for row in rows:
        cls = str(row.get("class", "")).strip().upper()
        if cls != "REJECT":
            continue
        reason = str(row.get("reason", ""))
        low = reason.lower()
        if any(kw in low for kw in cost_keywords):
            candidates.append({
                "family": str(row.get("family", "")).strip(),
                "score": str(row.get("score", "")).strip(),
                "reason": reason.strip()[:200],
                "revival_action": "MAKER_ONLY_POST_ONLY_RETEST",
                "target_desk": "S3_SESSION_OR_H3_MM",
            })
    candidates.sort(key=lambda r: r["family"])
    return {
        "source_found": True,
        "total_rows_scanned": len(rows),
        "cost_rejected_count": len(candidates),
        "candidates": candidates,
        "verdict": VERDICT_REAL_DATA_VERIFIED if candidates else VERDICT_DATA_UNAVAILABLE,
    }


def prove_maker_only_causality(bars: Sequence[HourlyMakerBar]) -> dict[str, Any]:
    def _sig(seq: Sequence[HourlyMakerBar]) -> list[dict[str, int]]:
        return [
            {
                "hs": 1 if b.hour_utc in (21, 22) else 0,
                "ll": 1 if b.btc_prev_1h_ret >= _D("0.006") else (-1 if b.btc_prev_1h_ret <= _D("-0.006") else 0),
            }
            for b in seq
        ]

    def _mutate(seq: Sequence[HourlyMakerBar], cut: int, rng: random.Random) -> list[HourlyMakerBar]:
        out = list(seq[: cut + 1])
        for k, b in enumerate(seq[cut + 1 :]):
            out.append(
                HourlyMakerBar(
                    ts_iso=b.ts_iso,
                    hour_utc=(b.hour_utc + 5) % 24,
                    open=b.open,
                    high=b.high,
                    low=b.low,
                    close=b.close,
                    btc_prev_1h_ret=-b.btc_prev_1h_ret + (_D("0.015") if k % 2 == 0 else _D("-0.015")),
                )
            )
        return out

    return prove_signal_causality("maker_only_hour_season_lead_lag", bars, _sig, _mutate)


# ===========================================================================
# 6. `rotation_calm` Spot-Market Identity Validator (14C #10a)
# ===========================================================================


def validate_spot_market_identity(
    prev_spot_meta: Sequence[Mapping[str, Any]],
    curr_spot_meta: Sequence[Mapping[str, Any]],
    *,
    observed_daily_returns: Mapping[str, Decimal] | None = None,
    max_single_day_jump_pct: Decimal = ROTATION_CALM_MAX_JUMP_PCT,
) -> dict[str, Any]:
    """Fail-closed guard preventing spot-pair symbol/index swaps (like 2026-11-20 `-12.25%`)."""
    max_jump = _D_strict(max_single_day_jump_pct, "max_single_day_jump_pct", allow_negative=False, allow_zero=False)
    required_keys = ("universe_index", "pair_name", "base_token_index", "base_token_id", "base_token_name", "quote_token_name", "sz_decimals")

    def _index_meta(items: Sequence[Mapping[str, Any]], label: str) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
        by_pair: dict[str, dict[str, Any]] = {}
        seen_idx: set[int] = set()
        errs: list[dict[str, Any]] = []
        for i, row in enumerate(items):
            if not isinstance(row, Mapping):
                raise W49ClosureValidationError(f"{label}[{i}] must be a mapping")
            for k in required_keys:
                if k not in row or row[k] is None:
                    raise W49ClosureValidationError(f"{label}[{i}] missing required field {k!r}")
            u_idx = _strict_int(row["universe_index"], f"{label}[{i}].universe_index", min_val=0)
            pair = _strict_str(row["pair_name"], f"{label}[{i}].pair_name")
            if u_idx in seen_idx:
                errs.append({"code": "DUPLICATE_UNIVERSE_INDEX", "pair": pair, "universe_index": u_idx})
            seen_idx.add(u_idx)
            by_pair[pair] = {
                "universe_index": u_idx,
                "pair_name": pair,
                "base_token_index": _strict_int(row["base_token_index"], f"{label}[{i}].base_token_index", min_val=0),
                "base_token_id": _strict_str(row["base_token_id"], f"{label}[{i}].base_token_id"),
                "base_token_name": _strict_str(row["base_token_name"], f"{label}[{i}].base_token_name"),
                "quote_token_name": _strict_str(row["quote_token_name"], f"{label}[{i}].quote_token_name"),
                "sz_decimals": _strict_int(row["sz_decimals"], f"{label}[{i}].sz_decimals", min_val=0, max_val=18),
            }
        return by_pair, errs

    prev_map, prev_errs = _index_meta(prev_spot_meta, "prev_spot_meta")
    curr_map, curr_errs = _index_meta(curr_spot_meta, "curr_spot_meta")
    violations: list[dict[str, Any]] = prev_errs + curr_errs

    for pair, p_rec in sorted(prev_map.items()):
        c_rec = curr_map.get(pair)
        if c_rec is None:
            violations.append({"code": "UNMAPPED_SPOT_SYMBOL", "pair": pair, "detail": "pair vanished from current spotMeta"})
            continue
        if c_rec["universe_index"] != p_rec["universe_index"]:
            violations.append({
                "code": "SPOT_INDEX_REMAPPED",
                "pair": pair,
                "prev_index": p_rec["universe_index"],
                "curr_index": c_rec["universe_index"],
            })
        if c_rec["base_token_id"] != p_rec["base_token_id"] or c_rec["base_token_index"] != p_rec["base_token_index"]:
            violations.append({
                "code": "BASE_TOKEN_ID_MISMATCH",
                "pair": pair,
                "prev_base_id": p_rec["base_token_id"],
                "curr_base_id": c_rec["base_token_id"],
            })
        if c_rec["quote_token_name"] != p_rec["quote_token_name"]:
            violations.append({
                "code": "QUOTE_TOKEN_MISMATCH",
                "pair": pair,
                "prev_quote": p_rec["quote_token_name"],
                "curr_quote": c_rec["quote_token_name"],
            })
        if c_rec["sz_decimals"] != p_rec["sz_decimals"]:
            violations.append({
                "code": "SZ_DECIMALS_CHANGED",
                "pair": pair,
                "prev_sz_decimals": p_rec["sz_decimals"],
                "curr_sz_decimals": c_rec["sz_decimals"],
            })

    if observed_daily_returns is not None:
        for pair, ret_raw in sorted(observed_daily_returns.items()):
            r = _D_strict(ret_raw, f"observed_daily_returns[{pair}]")
            if abs(r) > max_jump:
                violations.append({
                    "code": "PRICE_DISCONTINUITY_HALT",
                    "pair": pair,
                    "daily_return": _ds(r, _Q6),
                    "max_jump": _ds(max_jump, _Q6),
                })

    passed = len(violations) == 0
    return {
        "engine": "rotation_calm_spot_identity_guard",
        "pairs_checked": len(prev_map),
        "identity_valid": passed,
        "allow_new_rebalance": passed,
        "risk_reductions_blocked": False,  # HALT/FLATTEN are NEVER blocked!
        "violation_count": len(violations),
        "violations": violations,
        "verdict": VERDICT_REAL_DATA_VERIFIED if passed else VERDICT_REAL_DATA_RECORDED_FAILURE,
    }


# ===========================================================================
# 7. `statarb_band` S20 Holdout-Control Evaluator (14C #10b)
# ===========================================================================


def compute_statarb_zscore_positions(
    spread_series: Sequence[Decimal],
    *,
    lookback: int = 20,
    entry_z: Decimal = _D("2.0"),
    exit_z: Decimal = _D("0.5"),
) -> list[int]:
    """Strictly causal rolling z-score position series in {-1, 0, +1} (reads bars <= t only)."""
    if len(spread_series) < lookback + 2:
        raise W49ClosureValidationError("spread_series shorter than lookback + 2")
    ez = _D_strict(entry_z, "entry_z", allow_negative=False, allow_zero=False)
    xz = _D_strict(exit_z, "exit_z", allow_negative=False)
    vals = [_D_strict(x, f"spread[{i}]") for i, x in enumerate(spread_series)]
    pos = 0
    out: list[int] = []
    with localcontext(_CTX):
        for t in range(len(vals)):
            if t < lookback:
                out.append(0)
                continue
            win = vals[t - lookback : t]  # strictly trailing prior bars before t
            m = _dec_mean(win)
            sd = _dec_std(win, ddof=1)
            if sd <= _ZERO:
                out.append(pos)
                continue
            z = (vals[t] - m) / sd
            if pos == 0:
                if z >= ez:
                    pos = -1
                elif z <= -ez:
                    pos = 1
            elif pos == 1 and z >= -xz:
                pos = 0
            elif pos == -1 and z <= xz:
                pos = 0
            out.append(pos)
    return out


def _statarb_window_eval(
    spread_series: Sequence[Decimal],
    *,
    lookback: int,
    entry_z: Decimal,
    exit_z: Decimal,
    two_leg_cost_bp: Decimal,
    control_draws: int,
    seed: int,
) -> dict[str, Any]:
    if control_draws < S20_MIN_CONTROL_DRAWS:
        raise W49ClosureValidationError(
            f"MISSING_HOLDOUT_CONTROL: S20 requires control_draws >= {S20_MIN_CONTROL_DRAWS} on EVERY window (got {control_draws})"
        )
    vals = [_D_strict(x, f"spread[{i}]") for i, x in enumerate(spread_series)]
    pos = compute_statarb_zscore_positions(vals, lookback=lookback, entry_z=entry_z, exit_z=exit_z)
    cost = _D_strict(two_leg_cost_bp, "two_leg_cost_bp", allow_negative=False) / _BPS

    def _pnl(positions: Sequence[int]) -> list[Decimal]:
        rets: list[Decimal] = []
        with localcontext(_CTX):
            for t in range(len(vals) - 1):
                turn = abs(positions[t] - (positions[t - 1] if t > 0 else 0))
                d_spread = vals[t + 1] - vals[t]
                rets.append(_D(positions[t]) * d_spread - _D(turn) * cost)
        return rets

    strat_rets = _pnl(pos)
    strat_sr = _dec_sharpe(strat_rets, 252)

    # Matched circular time-shift control preserving exact spell structure & turnover
    rng = random.Random(seed)
    ctrl_sharpes: list[Decimal] = []
    n_p = len(pos)
    for _ in range(control_draws):
        shift = rng.randint(1, max(1, n_p - 1))
        shifted_pos = pos[shift:] + pos[:shift]
        ctrl_sharpes.append(_dec_sharpe(_pnl(shifted_pos), 252))

    ctrl_mean = _dec_mean(ctrl_sharpes)
    ctrl_sd = _dec_std(ctrl_sharpes, ddof=1)
    z_vs_ctrl = ((strat_sr - ctrl_mean) / ctrl_sd) if ctrl_sd > _ZERO else _ZERO
    return {
        "bars": len(vals),
        "strategy_sharpe": _ds(strat_sr, _Q4),
        "strategy_max_dd": _ds(_dec_max_drawdown(strat_rets), _Q6),
        "control_draws": control_draws,
        "control_mean_sharpe": _ds(ctrl_mean, _Q4),
        "control_sd_sharpe": _ds(ctrl_sd, _Q4),
        "z_vs_control": _ds(z_vs_ctrl, _Q4),
        "beats_control_2sd": bool(ctrl_sd > _ZERO and strat_sr > ctrl_mean + _TWO * ctrl_sd),
    }


def evaluate_statarb_s20_holdout_control(
    dev_spread: Sequence[Decimal],
    holdout_spread: Sequence[Decimal],
    *,
    lookback: int = 20,
    entry_z: Decimal = _D("2.0"),
    exit_z: Decimal = _D("0.5"),
    two_leg_cost_bp: Decimal = _D("13.0"),
    dev_control_draws: int = 50,
    holdout_control_draws: int = 50,
    seed: int = 20261202,
    is_real_venue_data: bool = False,
) -> dict[str, Any]:
    """S20 fix: enforce matched controls on BOTH dev and holdout windows; fail closed if omitted."""
    dev_res = _statarb_window_eval(
        dev_spread,
        lookback=lookback,
        entry_z=entry_z,
        exit_z=exit_z,
        two_leg_cost_bp=two_leg_cost_bp,
        control_draws=dev_control_draws,
        seed=seed,
    )
    hold_res = _statarb_window_eval(
        holdout_spread,
        lookback=lookback,
        entry_z=entry_z,
        exit_z=exit_z,
        two_leg_cost_bp=two_leg_cost_bp,
        control_draws=holdout_control_draws,
        seed=seed + 101,
    )
    both_pass = bool(
        dev_res["beats_control_2sd"]
        and hold_res["beats_control_2sd"]
        and _D(hold_res["strategy_sharpe"]) > _D("0.50")
    )
    verdict = (
        (VERDICT_REAL_DATA_VERIFIED if both_pass else VERDICT_REAL_DATA_RECORDED_FAILURE)
        if is_real_venue_data
        else VERDICT_AWAITING_EXTERNAL_VENUE_DATA
    )
    return {
        "engine": "statarb_s20_holdout_control",
        "s20_controls_enforced_both_windows": True,
        "development": dev_res,
        "holdout": hold_res,
        "passes_both_windows": both_pass,
        "verdict": verdict,
    }


def prove_statarb_s20_causality(spread_series: Sequence[Decimal], *, lookback: int = 10) -> dict[str, Any]:
    def _sig(seq: Sequence[Decimal]) -> list[int]:
        return compute_statarb_zscore_positions(seq, lookback=lookback)

    def _mutate(seq: Sequence[Decimal], cut: int, rng: random.Random) -> list[Decimal]:
        out = list(seq[: cut + 1])
        suffix = list(seq[cut + 1 :])
        for k, x in enumerate(suffix):
            out.append(_D_strict(x, "x") + (_D("0.18") if k % 2 == 0 else _D("-0.18")))
        return out

    return prove_signal_causality("statarb_s20_zscore", spread_series, _sig, _mutate, cut_idx=max(lookback + 3, len(spread_series) // 2))


# ===========================================================================
# 8. `holiday_fade` Expanded 5-Region Exchange-Closure Calendar (14C §D)
# ===========================================================================

EXPANDED_HOLIDAY_CALENDARS_2026: Mapping[str, tuple[str, ...]] = {
    "US_NYSE": (
        "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03",
        "2026-05-25", "2026-06-19", "2026-07-03", "2026-09-07",
        "2026-11-26", "2026-12-25",
    ),
    "HK_HKEX": (
        "2026-01-01", "2026-02-17", "2026-02-18", "2026-02-19",
        "2026-04-03", "2026-04-06", "2026-04-07", "2026-05-01",
        "2026-05-25", "2026-06-19", "2026-07-01", "2026-09-26",
        "2026-10-01", "2026-10-19", "2026-12-25",
    ),
    "KR_KRX": (
        "2026-01-01", "2026-02-16", "2026-02-17", "2026-02-18",
        "2026-03-02", "2026-05-01", "2026-05-05", "2026-05-25",
        "2026-08-17", "2026-09-24", "2026-09-25", "2026-10-05",
        "2026-10-09", "2026-12-25", "2026-12-31",
    ),
    "IN_NSE": (
        "2026-01-26", "2026-03-03", "2026-03-26", "2026-03-31",
        "2026-04-03", "2026-04-14", "2026-05-01", "2026-05-28",
        "2026-06-26", "2026-09-14", "2026-10-02", "2026-10-20",
        "2026-11-10", "2026-11-24", "2026-12-25",
    ),
    "ME_TADAWUL_UAE": (
        "2026-01-01", "2026-02-22", "2026-03-20", "2026-03-23",
        "2026-05-27", "2026-05-28", "2026-09-23", "2026-12-02",
        "2026-12-03",
    ),
}

PROVISIONAL_ISLAMIC_LUNAR_DATES: frozenset[str] = frozenset({
    "2026-03-20", "2026-03-23", "2026-05-27", "2026-05-28",
})


@dataclass(frozen=True)
class HolidayClosureEvent:
    """Single regional exchange-closure drift & reopen-fade event."""

    event_id: str
    region: str
    holiday_date_iso: str
    closed_session_drift: Decimal    # 24/7 perp/CFD drift observed BEFORE cash reopen
    reopen_return: Decimal           # realized return AFTER cash reopen (post-decision)
    funding_cost: Decimal = _ZERO
    lunar_moon_confirmed: bool = True


def compute_holiday_fade_signals(
    events: Sequence[HolidayClosureEvent],
    *,
    min_abs_drift: Decimal = _D("0.008"),
    allow_unconfirmed_lunar: bool = False,
) -> list[dict[str, Any]]:
    """Pure causal holiday fade signal: fade excessive closed-session drift at cash reopen."""
    thr = _D_strict(min_abs_drift, "min_abs_drift", allow_negative=False, allow_zero=False)
    out: list[dict[str, Any]] = []
    for ev in events:
        region = _strict_str(ev.region, "region").upper()
        if region not in EXPANDED_HOLIDAY_CALENDARS_2026:
            raise W49ClosureValidationError(f"unsupported holiday region: {region!r}")
        h_date = _strict_iso_date(ev.holiday_date_iso, "holiday_date_iso")
        drift = _D_strict(ev.closed_session_drift, "closed_session_drift")
        is_provisional = h_date in PROVISIONAL_ISLAMIC_LUNAR_DATES
        blocked_lunar = bool(is_provisional and not ev.lunar_moon_confirmed and not allow_unconfirmed_lunar)
        if blocked_lunar or abs(drift) < thr:
            direction = 0
        else:
            direction = -1 if drift > _ZERO else 1  # fade closed-session overshoot
        out.append({
            "event_id": _strict_str(ev.event_id, "event_id"),
            "region": region,
            "holiday_date_iso": h_date,
            "closed_session_drift": _ds(drift, _Q6),
            "provisional_lunar": is_provisional,
            "blocked_unconfirmed_lunar": blocked_lunar,
            "fade_direction": direction,
        })
    return out


def evaluate_holiday_fade_expanded(
    events: Sequence[HolidayClosureEvent],
    *,
    min_abs_drift: Decimal = _D("0.008"),
    round_trip_cost_bp: Decimal = _D("6.0"),
    is_real_venue_data: bool = False,
) -> dict[str, Any]:
    """Evaluate expanded 5-region holiday_fade sister trial (US, HK, Korea, India, Middle East)."""
    sigs = compute_holiday_fade_signals(events, min_abs_drift=min_abs_drift)
    rt_cost = _D_strict(round_trip_cost_bp, "round_trip_cost_bp", allow_negative=False) / _BPS
    trade_rets: list[Decimal] = []
    regions_traded: set[str] = set()

    with localcontext(_CTX):
        for ev, s in zip(events, sigs):
            d = s["fade_direction"]
            if d == 0:
                continue
            reopen_r = _D_strict(ev.reopen_return, f"reopen_return[{ev.event_id}]")
            f_cost = _D_strict(ev.funding_cost, f"funding_cost[{ev.event_id}]")
            net_r = _D(d) * reopen_r - rt_cost - f_cost
            trade_rets.append(net_r)
            regions_traded.add(s["region"])

    unique_calendar_dates = sorted({d for dates in EXPANDED_HOLIDAY_CALENDARS_2026.values() for d in dates})
    us_only_count = len(EXPANDED_HOLIDAY_CALENDARS_2026["US_NYSE"])
    mean_r = _dec_mean(trade_rets)
    t_st = _dec_t_stat(trade_rets)
    passes = bool(len(trade_rets) >= 15 and mean_r > _ZERO and t_st > _D("1.65"))
    verdict = (
        (VERDICT_REAL_DATA_VERIFIED if passes else VERDICT_REAL_DATA_RECORDED_FAILURE)
        if is_real_venue_data
        else VERDICT_AWAITING_EXTERNAL_VENUE_DATA
    )
    return {
        "engine": "holiday_fade_expanded_5regions",
        "regions_supported": sorted(EXPANDED_HOLIDAY_CALENDARS_2026.keys()),
        "us_only_annual_closures": us_only_count,
        "expanded_unique_annual_closures": len(unique_calendar_dates),
        "reaches_15_events_within_1_year": len(unique_calendar_dates) >= 15,
        "provisional_lunar_dates_tagged": sorted(PROVISIONAL_ISLAMIC_LUNAR_DATES),
        "events_evaluated": len(events),
        "trades_taken": len(trade_rets),
        "regions_traded": sorted(regions_traded),
        "mean_net_trade_ret": _ds(mean_r, _Q6),
        "t_stat": _ds(t_st, _Q4),
        "max_drawdown": _ds(_dec_max_drawdown(trade_rets), _Q6),
        "verdict": verdict,
    }


def prove_holiday_fade_causality(events: Sequence[HolidayClosureEvent]) -> dict[str, Any]:
    def _sig(seq: Sequence[HolidayClosureEvent]) -> list[dict[str, Any]]:
        return compute_holiday_fade_signals(seq)

    def _mutate(seq: Sequence[HolidayClosureEvent], cut: int, rng: random.Random) -> list[HolidayClosureEvent]:
        out = list(seq[: cut + 1])
        for k, ev in enumerate(seq[cut + 1 :]):
            out.append(
                HolidayClosureEvent(
                    event_id=ev.event_id,
                    region=ev.region,
                    holiday_date_iso=ev.holiday_date_iso,
                    closed_session_drift=-ev.closed_session_drift + (_D("0.015") if k % 2 == 0 else _D("-0.015")),
                    reopen_return=ev.reopen_return,
                    funding_cost=ev.funding_cost,
                    lunar_moon_confirmed=ev.lunar_moon_confirmed,
                )
            )
        return out

    return prove_signal_causality("holiday_fade_expanded_5regions", events, _sig, _mutate)


# ===========================================================================
# 9. VENUE Idea-Family Re-Triage (14C #9)
# ===========================================================================

VENUE_FAMILY_ROUTING: Mapping[str, dict[str, str]] = {
    "kimchi_arb_upbit": {
        "target_desk": "H13_KOREA_PREMIUM_AND_M8_LISTINGS",
        "unblock_owner": "owner_upbit_krw_or_public_feed",
        "status": VERDICT_AWAITING_EXTERNAL_VENUE_DATA,
        "notes": "Measure KRW/global premium sentiment + Upbit listing pop (feeds M8 sniper).",
    },
    "product_yield_hedged": {
        "target_desk": "R2_RATE_DESK_ARBITRAGE",
        "unblock_owner": "owner_deribit_and_cex_earn_accounts",
        "status": VERDICT_AWAITING_EXTERNAL_VENUE_DATA,
        "notes": "Route into R1-R3 USD rate map & delta-hedged yield capture.",
    },
    "stable_peg": {
        "target_desk": "I2_DISTRESSED_DEPEG_REDEMPTION",
        "unblock_owner": "owner_onchain_rpc_and_psm_scanner",
        "status": "READY_FOR_SHADOW",
        "notes": "Buy depeg < 0.97 ONLY with verified on-chain 1.00 redemption path within N days.",
    },
    "staked_discount": {
        "target_desk": "I2_DISTRESSED_DEPEG_REDEMPTION",
        "unblock_owner": "owner_onchain_lst_redemption_queue",
        "status": "READY_FOR_SHADOW",
        "notes": "LST discount-to-NAV arbitrage bounded by unstaking queue duration & carry.",
    },
    "cfd_triple_swap": {
        "target_desk": "MT5_DEMO_DESK_OWNER_APPROVED",
        "unblock_owner": "owner_ic_markets_mt5_demo",
        "status": "READY_FOR_SHADOW",
        "notes": "Owner approved MT5 demo trading 2026-11-28 (live MT5 remains read-only).",
    },
    "token_migration": {
        "target_desk": "H15_CROSS_CHAIN_AND_EVENT_DESK",
        "unblock_owner": "owner_cex_accounts_and_bridge_monitor",
        "status": VERDICT_AWAITING_EXTERNAL_VENUE_DATA,
        "notes": "Cross-venue token ticker/contract migration conversion spread.",
    },
    "binance_spot_basis": {
        "target_desk": "CROSS_VENUE_CARRY_AND_R1_R2",
        "unblock_owner": "owner_binance_account_and_tokyo_vps",
        "status": VERDICT_AWAITING_EXTERNAL_VENUE_DATA,
        "notes": "Binance spot vs quarterly/perp basis routed into R1 rate map & cross-venue carry.",
    },
    "okx_binance_gap": {
        "target_desk": "H15_CROSS_VENUE_FUNDING_AND_BASIS",
        "unblock_owner": "owner_counsel_okx_eligibility_and_accounts",
        "status": VERDICT_AWAITING_EXTERNAL_VENUE_DATA,
        "notes": "OKX blocked on this PC and never routed around; after counsel confirms eligibility, route its archive to H5-H7/H15.",
    },
    "delist_basis_binance": {
        "target_desk": "H10_SPOT_DELISTING_FLOW",
        "unblock_owner": "owner_binance_notice_feed",
        "status": "READY_FOR_SHADOW",
        "notes": "Spot delisting forced-selling flow while HL perp trades (distinct from failed 140 futures-delist).",
    },
}


def retriage_venue_idea_families(
    rows_or_csv: Sequence[Mapping[str, Any]] | Path,
) -> dict[str, Any]:
    """Re-triage EVERY VENUE-class family in docs/idea_triage.csv (14C #9)."""
    if isinstance(rows_or_csv, Path):
        if not rows_or_csv.is_file():
            return {"source_found": False, "venue_family_count": 0, "routed": [], "verdict": VERDICT_DATA_UNAVAILABLE}
        with rows_or_csv.open(encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
    else:
        rows = list(rows_or_csv)

    routed: list[dict[str, Any]] = []
    unmapped: list[str] = []
    for row in rows:
        cls = str(row.get("class", "")).strip().upper()
        if cls != "VENUE":
            continue
        fam = str(row.get("family", "")).strip()
        spec = VENUE_FAMILY_ROUTING.get(fam)
        if spec is None:
            unmapped.append(fam)
            spec = {
                "target_desk": "UNASSIGNED_VENUE_REVIEW",
                "unblock_owner": "owner_account_triage",
                "status": VERDICT_AWAITING_EXTERNAL_VENUE_DATA,
                "notes": "Flagged for owner venue/account routing.",
            }
        routed.append({
            "family": fam,
            "score": str(row.get("score", "")).strip(),
            "n_duplicates": str(row.get("n_duplicates", "")).strip(),
            "target_desk": spec["target_desk"],
            "unblock_owner": spec["unblock_owner"],
            "status": spec["status"],
            "notes": spec["notes"],
        })
    routed.sort(key=lambda r: r["family"])
    return {
        "engine": "venue_idea_family_retriage",
        "source_found": True,
        "venue_family_count": len(routed),
        "all_known_families_routed": len(unmapped) == 0 and len(routed) > 0,
        "unmapped_families": sorted(unmapped),
        "routed": routed,
        "verdict": VERDICT_REAL_DATA_VERIFIED if (len(routed) > 0 and len(unmapped) == 0) else VERDICT_DATA_UNAVAILABLE,
    }


# ===========================================================================
# 10. Consolidated Sealed Snapshot Builder & Verifier
# ===========================================================================


def build_w49_14c_closure_snapshot(
    *,
    as_of_ms: int,
    section_results: Mapping[str, Any],
    causality_proofs: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Assemble and seal the consolidated Wave 49 Section 14C closure snapshot."""
    ts = _strict_int(as_of_ms, "as_of_ms", min_val=1)
    all_proofs_passed = bool(causality_proofs) and all(bool(p.get("passed")) for p in causality_proofs.values())
    verdict_counts: dict[str, int] = {}
    for res in section_results.values():
        if isinstance(res, Mapping) and isinstance(res.get("verdict"), str):
            v = res["verdict"]
            if v not in VALID_VERDICTS:
                raise W49ClosureValidationError(f"invalid verdict label: {v!r}")
            verdict_counts[v] = verdict_counts.get(v, 0) + 1

    payload: dict[str, Any] = _canonicalize({
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "viewer_safe": VIEWER_SAFE,
        "as_of_ms": ts,
        "all_causality_proofs_passed": all_proofs_passed,
        "verdict_counts": verdict_counts,
        "causality_proofs": dict(causality_proofs),
        "sections": dict(section_results),
    })
    digest = _sha256_obj(payload)
    payload["snapshot_sha256"] = digest
    payload["content_sha256"] = digest
    return payload


def verify_w49_14c_closure_snapshot(doc: Any) -> bool:
    """Verify Wave 49 14C closure snapshot schema, shadow flags, zero raw floats, and SHA-256 digests."""
    if not isinstance(doc, Mapping):
        return False
    if doc.get("schema") != SCHEMA:
        return False
    if (
        doc.get("paper_shadow_only") is not True
        or doc.get("live_order_capable") is not False
        or doc.get("execution_mode") != EXECUTION_MODE
        or doc.get("viewer_safe") is not True
    ):
        return False
    if _has_raw_float(doc):
        return False
    snap = doc.get("snapshot_sha256")
    cont = doc.get("content_sha256")
    if not isinstance(snap, str) or len(snap) != 64 or not isinstance(cont, str) or len(cont) != 64:
        return False
    try:
        expected = _sha256_obj(doc)
    except W49ClosureValidationError:
        return False
    return hmac.compare_digest(snap, expected) and hmac.compare_digest(cont, expected)
