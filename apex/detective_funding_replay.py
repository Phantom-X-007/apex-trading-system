"""Detective File H6 and H8 replay harnesses over recorded funding (Pure Lane A, paper only).

Why this exists: ``apex.detective_funding_loops`` scores H6 (schedule-mismatch carry)
and H8 (first hours of new listings) at a single instant only. The W61 gap audit
(``docs/pending/W61_MEME_DETECTIVE_GAP_AUDIT.md`` E4/E6) asked for replay harnesses
like H5's and H7's. This module walks recorded settlement prints forward in time,
asks the *same* point-in-time evaluators for a decision using only prints already
settled, then books the funding that was actually paid afterwards.

Math spec (units: rates are per settlement, fractions of notional; P&L in bp of
one leg's notional; all clocks are exchange settlement stamps, UTC epoch ms):

H6 schedule-mismatch carry (leg A = CEX with discrete settlements, leg B = HL hourly)
  * Schedule, causally: after leg-A print ``a_k`` the next settlement is
    ``S = ts(a_k) + iv_k`` where ``iv_k`` is the gap ``ts(a_k) - ts(a_{k-1})`` in
    hours when it is 1, 4 or 8 (else the venue default). No future print is used
    to decide that a settlement will happen.
  * Decision at ``entry = S - lead``; exit at ``S + lag``. Forecasts: leg A = the
    last settled leg-A rate (``a_{k-L}`` with ``L`` the forecast lag, 0 or 1 for the
    late stress); leg B = the newest HL print available at ``entry`` (at most 2 h old).
    The pre-registered evaluator ``evaluate_h6_schedule_mismatch_carry`` returns the
    direction ``s`` of leg A (-1 short / +1 long) or SKIP.
  * Realised gross (bp) = ``s * (sum F_B - sum F_A) * 10_000`` over prints with
    ``entry < ts <= exit`` on each venue (a position pays/receives the settlements
    after entry and up to exit; GROUND_TRUTH §2). If the venue changed its clock
    the realised count follows the actual prints, not the forecast.
  * Costs: 4 legs at each venue's base fee, plus slippage and the registered 2 bp
    basis haircut (no basis tape is recorded, so basis drift is charged, not measured).

H8 first-hours listing carry (HL perp vs a hedge perp, default Binance)
  * A listing is known at ``known_ms`` (its first settled HL print when inferred
    from the archive). Decisions happen at each HL settlement ``t`` with
    ``known_ms <= t`` and age ``t - listing_ms < 72 h``; the forecast is the rate
    settled at ``t``; the hedge forecast is the newest hedge print at or before ``t``.
  * The pre-registered evaluator ``evaluate_h8_new_listing_carry`` gates on age,
    depth (caller-supplied per decision: none is recorded on this PC, so a missing
    depth is a skip, and an assumed depth is labelled in the output), borrow and
    net carry. Direction ``s`` is the HL leg sign.
  * Entry ``t + delay``; exit ``entry + floor(hold)`` hours. Realised gross (bp) =
    ``(-s * sum F_HL + s * sum F_hedge) * 10_000`` over ``(entry, exit]``.
  * Costs: 2 x (HL fee + hedge fee), the evaluator's slippage and hyperp haircut,
    plus a 10 bp listing basis haircut (new listings' cross-venue basis is not
    recorded; charged, not measured).
  * Control A: same rule in the mature window (72 h .. 30 d after listing).
    Control B (both harnesses): 200 seeded random-direction draws over the same events.

Registered-style verdicts (fixed here, before any real-data run; proposals only:
``docs/pending/W61_H6_H8_REPLAY_AND_MEME_OUTCOMES.md``; no trial is registered):
  * fewer than 30 closed trades: ``INSUFFICIENT_SAMPLE``
  * ``PASS`` needs every one of: H6 >= 100 trades, H8 >= 30; mean net (H6 maker,
    H8 taker) > 0; mean net at 2x cost > 0; one-step-late mean net > 0; z versus
    the random-direction control >= 2; daily DSR (firm trial count) >= 0.90; H6
    daily Sharpe >= 0.75; H8 listing-window mean net > mature-window mean net.
  * ``REAL_BUT_UNTRADEABLE``: mean gross > 0 with gross z >= 2, but mean net <= 0.
  * otherwise ``NO_EDGE``.

Real-data runs are refused without a registration reference (master hard line 4,
GROUND_TRUTH §5). ``--census`` reports data coverage only (no outcomes).

Hard invariants: ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``,
no ``apex.live`` import, no network, exact ``Decimal`` P&L.
"""
from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import random
import sys
from dataclasses import asdict, dataclass
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from apex import detective_funding_loops as dfl
from apex.detective_funding_loops import FundingPrint
from apex.trials import REGISTRY_TRIALS

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.detective_funding_replay.v1"

_D0 = Decimal("0")
_D2 = Decimal("2")
_BPS = Decimal("10000")
_HOUR_MS = 3_600_000
_DAY_MS = 24 * _HOUR_MS

# Fixed before any real-data run (see module docstring).
H6_DEFAULT_LEAD_MIN = 10
H6_DEFAULT_LAG_MIN = 10
H6_MAX_LEG_B_AGE_MS = 2 * _HOUR_MS
H6_MIN_PASS_TRADES = 100
H8_MIN_PASS_TRADES = 30
MIN_VERDICT_TRADES = 30
H8_LISTING_BASIS_HAIRCUT_BP = Decimal("10")
H8_DEFAULT_HOLD_HOURS = 12
H8_MATURE_WINDOW_START_H = 72
H8_MATURE_WINDOW_END_H = 30 * 24
H8_DEFAULT_NOTIONAL_USD = Decimal("10000")
CONTROL_DRAWS = 200
CONTROL_SEED = 20261204
PASS_DSR = Decimal("0.90")
PASS_SHARPE_H6 = Decimal("0.75")
PASS_Z = Decimal("2")

DepthLookup = Callable[[str, int], Optional[Tuple[Decimal, Decimal]]]


# --------------------------------------------------------------------------- helpers
def _sorted_prints(prints: Sequence[FundingPrint]) -> List[FundingPrint]:
    by_ts: Dict[int, FundingPrint] = {}
    for p in prints:
        if not isinstance(p, FundingPrint):
            raise ValueError("expected FundingPrint rows")
        if p.timestamp_ms in by_ts and by_ts[p.timestamp_ms] != p:
            raise ValueError(f"conflicting duplicate funding print at {p.timestamp_ms}")
        by_ts[p.timestamp_ms] = p
    return [by_ts[k] for k in sorted(by_ts)]


def _last_available(prints: Sequence[FundingPrint], times: Sequence[int], at_ms: int) -> Optional[FundingPrint]:
    """Newest print whose settlement and availability are both at or before ``at_ms``."""
    i = bisect.bisect_right(times, at_ms) - 1
    while i >= 0:
        if prints[i].available_ms <= at_ms:
            return prints[i]
        i -= 1
    return None


def _sum_window(prints: Sequence[FundingPrint], times: Sequence[int], start_ms: int, end_ms: int) -> Tuple[Decimal, int]:
    """Sum of rates settled in the half-open window ``(start_ms, end_ms]``."""
    lo = bisect.bisect_right(times, start_ms)
    hi = bisect.bisect_right(times, end_ms)
    total = _D0
    for p in prints[lo:hi]:
        total += p.rate
    return total, hi - lo


def _mean(values: Sequence[Decimal]) -> Decimal:
    if not values:
        return _D0
    with localcontext(dfl._CALC_CTX):
        return sum(values, _D0) / Decimal(len(values))


def _sign_shuffle_control(raw_long_bp: Sequence[Decimal], costs_bp: Sequence[Decimal], *,
                          draws: int, seed: int) -> Tuple[Decimal, Decimal, Decimal, Decimal]:
    """Random-direction control: mean/sd of mean gross and mean net over seeded sign draws."""
    if not raw_long_bp:
        return _D0, _D0, _D0, _D0
    rng = random.Random(seed)
    n = Decimal(len(raw_long_bp))
    g_means: List[Decimal] = []
    n_means: List[Decimal] = []
    with localcontext(dfl._CALC_CTX):
        for _ in range(draws):
            g = _D0
            net = _D0
            for raw, cost in zip(raw_long_bp, costs_bp):
                s = 1 if rng.random() < 0.5 else -1
                g += s * raw
                net += s * raw - cost
            g_means.append(g / n)
            n_means.append(net / n)

        def _ms(vals: List[Decimal]) -> Tuple[Decimal, Decimal]:
            m = sum(vals, _D0) / Decimal(len(vals))
            if len(vals) < 2:
                return m, _D0
            var = sum(((x - m) ** 2 for x in vals), _D0) / Decimal(len(vals) - 1)
            return m, (var.sqrt() if var > _D0 else _D0)

        gm, gs = _ms(g_means)
        nm, ns = _ms(n_means)
    return gm, gs, nm, ns


def _z(value: Decimal, mean: Decimal, sd: Decimal) -> Decimal:
    if sd <= _D0:
        return _D0
    with localcontext(dfl._CALC_CTX):
        return (value - mean) / sd


def _hash(rows: Any) -> str:
    return hashlib.sha256(dfl.canonical_json(rows).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- H6
@dataclass(frozen=True)
class H6ReplayTrade:
    coin: str
    leg_a_venue: str
    settlement_ms: int
    entry_ms: int
    exit_ms: int
    active_interval_a_h: int
    interval_shortened: bool
    direction_leg_a: int
    forecast_rate_a: Decimal
    forecast_rate_b: Decimal
    expected_net_maker_bp: Decimal
    realized_rate_a_sum: Decimal
    realized_rate_b_sum: Decimal
    n_a_settlements: int
    n_b_settlements: int
    raw_long_a_bp: Decimal
    gross_bp: Decimal
    cost_maker_bp: Decimal
    cost_taker_bp: Decimal
    net_maker_bp: Decimal
    net_taker_bp: Decimal
    net_maker_2x_bp: Decimal
    net_taker_2x_bp: Decimal


def _h6_coin(coin: str, prints_a: Sequence[FundingPrint], prints_b: Sequence[FundingPrint], *,
             leg_a_venue: str, leg_b_venue: str, lead_min: int, lag_min: int, base_interval_a_h: int,
             forecast_lag: int, slippage_a_rt_bp: Decimal, slippage_b_rt_bp: Decimal,
             basis_haircut_bp: Decimal, min_net_bp: Decimal) -> Tuple[List[Dict[str, Any]], List[H6ReplayTrade]]:
    a = _sorted_prints(prints_a)
    b = _sorted_prints(prints_b)
    a_times = [p.timestamp_ms for p in a]
    b_times = [p.timestamp_ms for p in b]
    data_end = min(a_times[-1] if a_times else -1, b_times[-1] if b_times else -1)
    decisions: List[Dict[str, Any]] = []
    trades: List[H6ReplayTrade] = []
    next_allowed = -1
    for k, a_k in enumerate(a):
        iv = dfl._infer_causal_interval_h(a_times, k, default_interval_h=dfl.VENUE_DEFAULT_INTERVAL_H[leg_a_venue])
        settle = a_k.timestamp_ms + iv * _HOUR_MS
        entry = settle - lead_min * 60_000
        exit_ = settle + lag_min * 60_000
        if entry < a_k.available_ms or entry < next_allowed or k - forecast_lag < 0:
            continue
        fa = a[k - forecast_lag].rate
        b_last = _last_available(b, b_times, entry)
        row: Dict[str, Any] = {"coin": coin, "settlement_ms": settle, "entry_ms": entry, "interval_h": iv,
                               "forecast_a": fa}
        if b_last is None or entry - b_last.timestamp_ms > H6_MAX_LEG_B_AGE_MS:
            row.update(action="SKIP", reason="LEG_B_FORECAST_MISSING_OR_STALE", direction=0)
            decisions.append(row)
            continue
        try:
            dec = dfl.evaluate_h6_schedule_mismatch_carry(
                coin=coin, now_ms=entry, telemetry_timestamp_ms=b_last.timestamp_ms,
                leg_a_venue=leg_a_venue, leg_b_venue=leg_b_venue, leg_a_settlement_ms=settle,
                entry_lead_minutes=lead_min, exit_lag_minutes=lag_min, rate_a=fa, rate_b=b_last.rate,
                base_interval_a_h=base_interval_a_h, active_interval_a_h=iv, interval_b_h=1,
                slippage_a_rt_bp=slippage_a_rt_bp, slippage_b_rt_bp=slippage_b_rt_bp,
                basis_drift_haircut_bp=basis_haircut_bp, min_net_capture_bp=min_net_bp,
                use_maker_for_gate=True, max_age_ms=H6_MAX_LEG_B_AGE_MS,
            )
        except ValueError as exc:
            row.update(action="SKIP", reason=f"EVALUATOR_REFUSED:{exc}", direction=0, forecast_b=b_last.rate)
            decisions.append(row)
            continue
        row.update(action=dec.action, reason=",".join(dec.reject_reasons), direction=dec.direction_leg_a,
                   forecast_b=b_last.rate, expected_net_maker_bp=dec.net_maker_bp)
        decisions.append(row)
        if dec.action != "ENTER_SCHEDULE_CARRY":
            continue
        next_allowed = exit_
        if exit_ > data_end:
            continue  # outcome not recorded yet (censored); the decision stays in the hash
        sum_a, n_a = _sum_window(a, a_times, entry, exit_)
        sum_b, n_b = _sum_window(b, b_times, entry, exit_)
        s = dec.direction_leg_a
        with localcontext(dfl._CALC_CTX):
            raw_long = (sum_b - sum_a) * _BPS
            gross = Decimal(s) * raw_long
            c_m = dec.maker_4leg_fee_bp + dec.slippage_and_basis_haircut_bp
            c_t = dec.taker_4leg_fee_bp + dec.slippage_and_basis_haircut_bp
            trades.append(H6ReplayTrade(
                coin=coin, leg_a_venue=leg_a_venue, settlement_ms=settle, entry_ms=entry, exit_ms=exit_,
                active_interval_a_h=iv, interval_shortened=dec.interval_shortened, direction_leg_a=s,
                forecast_rate_a=fa, forecast_rate_b=b_last.rate, expected_net_maker_bp=dec.net_maker_bp,
                realized_rate_a_sum=sum_a, realized_rate_b_sum=sum_b, n_a_settlements=n_a, n_b_settlements=n_b,
                raw_long_a_bp=dfl._q(raw_long), gross_bp=dfl._q(gross), cost_maker_bp=c_m, cost_taker_bp=c_t,
                net_maker_bp=dfl._q(gross - c_m), net_taker_bp=dfl._q(gross - c_t),
                net_maker_2x_bp=dfl._q(gross - _D2 * c_m), net_taker_2x_bp=dfl._q(gross - _D2 * c_t),
            ))
    return decisions, trades


def _h6_all(leg_a_by_coin: Mapping[str, Sequence[FundingPrint]], leg_b_by_coin: Mapping[str, Sequence[FundingPrint]],
            *, forecast_lag: int, **kw: Any) -> Tuple[List[Dict[str, Any]], List[H6ReplayTrade]]:
    decisions: List[Dict[str, Any]] = []
    trades: List[H6ReplayTrade] = []
    b_map = {dfl._validate_coin(k): v for k, v in leg_b_by_coin.items()}
    for raw in sorted(leg_a_by_coin, key=lambda c: dfl._validate_coin(c)):
        coin = dfl._validate_coin(raw)
        if coin not in b_map:
            continue
        d, t = _h6_coin(coin, leg_a_by_coin[raw], b_map[coin], forecast_lag=forecast_lag, **kw)
        decisions.extend(d)
        trades.extend(t)
    decisions.sort(key=lambda r: (r["entry_ms"], r["coin"]))
    trades.sort(key=lambda t: (t.entry_ms, t.coin))
    return decisions, trades


def h6_decision_prefix_sha256(leg_a_by_coin: Mapping[str, Sequence[FundingPrint]],
                              leg_b_by_coin: Mapping[str, Sequence[FundingPrint]], *, cutoff_ms: int,
                              leg_a_venue: str = "binance", lead_min: int = H6_DEFAULT_LEAD_MIN,
                              lag_min: int = H6_DEFAULT_LAG_MIN) -> str:
    """SHA-256 of every H6 decision with ``entry_ms <= cutoff_ms``; prints after the cutoff cannot move it."""
    cut = dfl._timestamp_ms(cutoff_ms, "cutoff_ms")
    decisions, _ = _h6_all(leg_a_by_coin, leg_b_by_coin, forecast_lag=0, leg_a_venue=dfl._validate_venue(leg_a_venue),
                           leg_b_venue="hyperliquid", lead_min=lead_min, lag_min=lag_min, base_interval_a_h=8,
                           slippage_a_rt_bp=_D0, slippage_b_rt_bp=_D0,
                           basis_haircut_bp=dfl.H6_DEFAULT_BASIS_HAIRCUT_BP, min_net_bp=dfl.H6_DEFAULT_MIN_NET_BP)
    return _hash([d for d in decisions if d["entry_ms"] <= cut])


def replay_h6_schedule_mismatch(
    leg_a_by_coin: Mapping[str, Sequence[FundingPrint]],
    leg_b_by_coin: Mapping[str, Sequence[FundingPrint]],
    *,
    leg_a_venue: str = "binance",
    lead_min: int = H6_DEFAULT_LEAD_MIN,
    lag_min: int = H6_DEFAULT_LAG_MIN,
    base_interval_a_h: int = 8,
    slippage_a_rt_bp: Decimal = _D0,
    slippage_b_rt_bp: Decimal = _D0,
    basis_haircut_bp: Decimal = dfl.H6_DEFAULT_BASIS_HAIRCUT_BP,
    min_net_bp: Decimal = dfl.H6_DEFAULT_MIN_NET_BP,
    control_draws: int = CONTROL_DRAWS,
    seed: int = CONTROL_SEED,
    registration_ref: Optional[str] = None,
) -> Dict[str, Any]:
    """Replay H6 over recorded leg-A (CEX) and leg-B (HL hourly) settlement prints."""
    venue_a = dfl._validate_venue(leg_a_venue, "leg_a_venue")
    if venue_a == "hyperliquid":
        raise ValueError("leg A must be a discrete-settlement CEX venue")
    kw = dict(leg_a_venue=venue_a, leg_b_venue="hyperliquid",
              lead_min=dfl._integer(lead_min, "lead_min", minimum=1, maximum=240),
              lag_min=dfl._integer(lag_min, "lag_min", minimum=1, maximum=240),
              base_interval_a_h=dfl._validate_interval_h(base_interval_a_h, "base_interval_a_h"),
              slippage_a_rt_bp=dfl._non_negative(slippage_a_rt_bp, "slippage_a_rt_bp"),
              slippage_b_rt_bp=dfl._non_negative(slippage_b_rt_bp, "slippage_b_rt_bp"),
              basis_haircut_bp=dfl._non_negative(basis_haircut_bp, "basis_haircut_bp"),
              min_net_bp=dfl._non_negative(min_net_bp, "min_net_bp"))
    draws = dfl._integer(control_draws, "control_draws", minimum=2, maximum=5000)
    decisions, trades = _h6_all(leg_a_by_coin, leg_b_by_coin, forecast_lag=0, **kw)
    _, late = _h6_all(leg_a_by_coin, leg_b_by_coin, forecast_lag=1, **kw)
    n = len(trades)
    mean_gross = _mean([t.gross_bp for t in trades])
    mean_m = _mean([t.net_maker_bp for t in trades])
    mean_t = _mean([t.net_taker_bp for t in trades])
    mean_m2 = _mean([t.net_maker_2x_bp for t in trades])
    mean_late = _mean([t.net_maker_bp for t in late])
    sr_m, psr_m, dsr_m = dfl._daily_series_stats(trades, "net_maker_bp")
    cg_m, cg_s, cn_m, cn_s = _sign_shuffle_control([t.raw_long_a_bp for t in trades],
                                                   [t.cost_maker_bp for t in trades], draws=draws, seed=seed)
    z_net = _z(mean_m, cn_m, cn_s)
    z_gross = _z(mean_gross, cg_m, cg_s)
    if n < MIN_VERDICT_TRADES:
        verdict = "INSUFFICIENT_SAMPLE"
    elif (n >= H6_MIN_PASS_TRADES and mean_m > _D0 and mean_m2 > _D0 and mean_late > _D0
          and z_net >= PASS_Z and dsr_m >= PASS_DSR and sr_m >= PASS_SHARPE_H6):
        verdict = "PASS"
    elif mean_gross > _D0 and z_gross >= PASS_Z and mean_m <= _D0:
        verdict = "REAL_BUT_UNTRADEABLE"
    else:
        verdict = "NO_EDGE"
    out: Dict[str, Any] = {
        "schema": SCHEMA, "hole": "H6", "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE, "registry_trials_used": int(REGISTRY_TRIALS),
        "registration_ref": registration_ref, "leg_a_venue": venue_a, "leg_b_venue": "hyperliquid",
        "lead_min": kw["lead_min"], "lag_min": kw["lag_min"],
        "n_decisions": len(decisions), "n_enter_decisions": sum(1 for d in decisions if d["action"] == "ENTER_SCHEDULE_CARRY"),
        "n_trades": n, "n_shortened_interval_trades": sum(1 for t in trades if t.interval_shortened),
        "n_late_trades": len(late),
        "mean_gross_bp": dfl._q(mean_gross), "mean_net_maker_bp": dfl._q(mean_m), "mean_net_taker_bp": dfl._q(mean_t),
        "mean_net_maker_2x_bp": dfl._q(mean_m2), "late_1step_mean_net_maker_bp": dfl._q(mean_late),
        "sharpe_maker_daily": sr_m, "psr_maker": psr_m, "dsr_maker": dsr_m,
        "control": {"kind": "random_direction", "draws": draws, "seed": seed,
                    "mean_gross_bp": dfl._q(cg_m), "sd_gross_bp": dfl._q(cg_s),
                    "mean_net_bp": dfl._q(cn_m), "sd_net_bp": dfl._q(cn_s)},
        "z_vs_control_net": dfl._q(z_net), "z_vs_control_gross": dfl._q(z_gross),
        "basis_drift": "charged as registered haircut, not measured (no cross-venue basis tape recorded)",
        "verdict": verdict,
        "prefix_sha256_full": _hash(decisions),
        "trades_sample": [asdict(t) for t in trades[:20]],
    }
    out["snapshot_sha256"] = dfl.compute_snapshot_sha256(out)
    return out


# --------------------------------------------------------------------------- H8
@dataclass(frozen=True)
class ListingEvent:
    """A perp listing. ``known_ms``: when APEX could first know it (>= ``listing_ms``)."""

    coin: str
    listing_ms: int
    known_ms: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "coin", dfl._validate_coin(self.coin))
        lm = dfl._timestamp_ms(self.listing_ms, "listing_ms")
        km = dfl._timestamp_ms(self.known_ms, "known_ms")
        if km < lm:
            raise ValueError("known_ms cannot precede listing_ms")


@dataclass(frozen=True)
class H8ReplayTrade:
    coin: str
    listing_ms: int
    decision_ms: int
    entry_ms: int
    exit_ms: int
    age_hours_at_decision: Decimal
    direction_hl: int
    forecast_hl_rate: Decimal
    realized_hl_sum: Decimal
    realized_hedge_sum: Decimal
    n_hl_settlements: int
    n_hedge_settlements: int
    raw_long_hl_bp: Decimal
    gross_bp: Decimal
    cost_taker_bp: Decimal
    net_taker_bp: Decimal
    net_taker_2x_bp: Decimal
    depth_assumed: bool


def infer_listings_from_archive(hl_by_coin: Mapping[str, Sequence[FundingPrint]], *,
                                min_gap_after_archive_start_ms: int = 7 * _DAY_MS) -> List[ListingEvent]:
    """Listings inferred from the first HL print, only when the archive began well before it.

    A coin whose first print is within ``min_gap_after_archive_start_ms`` of the archive's
    first print could be older than the archive, so it is left out (censored). The listing is
    placed one hour before its first settlement (HL settles hourly) and known at that print.
    """
    firsts = {}
    for raw, prints in hl_by_coin.items():
        ps = _sorted_prints(prints)
        if ps:
            firsts[dfl._validate_coin(raw)] = ps[0]
    if not firsts:
        return []
    archive_start = min(p.timestamp_ms for p in firsts.values())
    out = []
    for coin in sorted(firsts):
        p = firsts[coin]
        if p.timestamp_ms - archive_start < min_gap_after_archive_start_ms:
            continue
        out.append(ListingEvent(coin, max(0, p.timestamp_ms - _HOUR_MS), p.available_ms))
    return out


def infer_listings_from_caches(caches: Sequence[Mapping[str, Sequence[FundingPrint]]]) -> List[ListingEvent]:
    """Listings across caches that start at different dates: each coin is judged in the cache
    holding its earliest print, against that cache's own start (a coin first seen on a cache's
    start date is not a listing)."""
    earliest: Dict[str, Tuple[int, int]] = {}
    for idx, cache in enumerate(caches):
        for raw, prints in cache.items():
            if prints:
                coin, first = dfl._validate_coin(raw), min(p.timestamp_ms for p in prints)
                if coin not in earliest or first < earliest[coin][0]:
                    earliest[coin] = (first, idx)
    per_cache = [{e.coin: e for e in infer_listings_from_archive(c)} for c in caches]
    return [per_cache[idx][coin] for coin, (_, idx) in sorted(earliest.items()) if coin in per_cache[idx]]


def _h8_coin(ev: ListingEvent, hl: Sequence[FundingPrint], hedge: Sequence[FundingPrint], *,
             depth_lookup: DepthLookup, depth_assumed: bool, hedge_venue: str, hold_hours: int,
             delay_hours: int, window: Tuple[int, int], notional: Decimal, basis_haircut_bp: Decimal,
             ) -> Tuple[List[Dict[str, Any]], List[H8ReplayTrade]]:
    hl_s = _sorted_prints(hl)
    hd_s = _sorted_prints(hedge)
    hl_t = [p.timestamp_ms for p in hl_s]
    hd_t = [p.timestamp_ms for p in hd_s]
    hl_end = hl_t[-1] if hl_t else -1
    hd_end = hd_t[-1] if hd_t else -1
    lo_h, hi_h = window
    decisions: List[Dict[str, Any]] = []
    trades: List[H8ReplayTrade] = []
    next_allowed = -1
    for p in hl_s:
        t = p.available_ms
        age_ms = t - ev.listing_ms
        if t < ev.known_ms or age_ms < lo_h * _HOUR_MS or age_ms >= hi_h * _HOUR_MS or t < next_allowed:
            continue
        row: Dict[str, Any] = {"coin": ev.coin, "decision_ms": t, "forecast_hl": p.rate}
        depth = depth_lookup(ev.coin, t)
        if depth is None:
            row.update(action="SKIP", reason="DEPTH_NOT_RECORDED", direction=0)
            decisions.append(row)
            continue
        h_last = _last_available(hd_s, hd_t, t)
        hedge_ok = h_last is not None and t - h_last.timestamp_ms <= 8 * _HOUR_MS
        hedge_apr = dfl.annualize_funding_rate(h_last.rate, h_last.interval_h) if hedge_ok else _D0
        try:
            dec = dfl.evaluate_h8_new_listing_carry(
                coin=ev.coin, now_ms=t, telemetry_timestamp_ms=p.timestamp_ms,
                listing_timestamp_ms=ev.listing_ms, hl_funding_rate_hourly=p.rate,
                hl_orderbook_depth_usd=depth[0], hedge_venue=hedge_venue,
                hedge_orderbook_depth_usd=depth[1], desired_notional_usd=notional,
                hedge_venue_available=hedge_ok, hedge_funding_rate_apr=hedge_apr,
                expected_hold_hours=Decimal(hold_hours), max_listing_age_hours=Decimal(hi_h),
            )
        except ValueError as exc:
            row.update(action="SKIP", reason=f"EVALUATOR_REFUSED:{exc}", direction=0)
            decisions.append(row)
            continue
        row.update(action=dec.action, reason=",".join(dec.reject_reasons), direction=dec.direction_hl,
                   expected_net_taker_bp=dec.expected_net_taker_bp)
        decisions.append(row)
        if dec.action != "ENTER_HEDGED_CARRY":
            continue
        hold = max(1, int(dec.expected_hold_hours))
        entry = t + delay_hours * _HOUR_MS
        exit_ = entry + hold * _HOUR_MS
        next_allowed = exit_
        if exit_ > hl_end or exit_ > hd_end:
            continue  # censored: outcome not in the recorded data
        sum_hl, n_hl = _sum_window(hl_s, hl_t, entry, exit_)
        sum_hd, n_hd = _sum_window(hd_s, hd_t, entry, exit_)
        s = dec.direction_hl
        with localcontext(dfl._CALC_CTX):
            raw_long = (-sum_hl + sum_hd) * _BPS
            gross = Decimal(s) * raw_long
            cost = dec.taker_fees_bp + dec.slippage_bp + dec.hyperp_haircut_bp + basis_haircut_bp
            trades.append(H8ReplayTrade(
                coin=ev.coin, listing_ms=ev.listing_ms, decision_ms=t, entry_ms=entry, exit_ms=exit_,
                age_hours_at_decision=dec.hours_since_listing, direction_hl=s, forecast_hl_rate=p.rate,
                realized_hl_sum=sum_hl, realized_hedge_sum=sum_hd, n_hl_settlements=n_hl,
                n_hedge_settlements=n_hd, raw_long_hl_bp=dfl._q(raw_long), gross_bp=dfl._q(gross),
                cost_taker_bp=cost, net_taker_bp=dfl._q(gross - cost), net_taker_2x_bp=dfl._q(gross - _D2 * cost),
                depth_assumed=depth_assumed,
            ))
    return decisions, trades


def _h8_all(listings: Sequence[ListingEvent], hl_by_coin: Mapping[str, Sequence[FundingPrint]],
            hedge_by_coin: Mapping[str, Sequence[FundingPrint]], **kw: Any) -> Tuple[List[Dict[str, Any]], List[H8ReplayTrade]]:
    hl_map = {dfl._validate_coin(k): v for k, v in hl_by_coin.items()}
    hd_map = {dfl._validate_coin(k): v for k, v in hedge_by_coin.items()}
    decisions: List[Dict[str, Any]] = []
    trades: List[H8ReplayTrade] = []
    for ev in sorted(listings, key=lambda e: (e.coin, e.listing_ms)):
        if ev.coin not in hl_map:
            continue
        d, t = _h8_coin(ev, hl_map[ev.coin], hd_map.get(ev.coin, ()), **kw)
        decisions.extend(d)
        trades.extend(t)
    decisions.sort(key=lambda r: (r["decision_ms"], r["coin"]))
    trades.sort(key=lambda t: (t.entry_ms, t.coin))
    return decisions, trades


def _no_depth(_coin: str, _t: int) -> Optional[Tuple[Decimal, Decimal]]:
    return None


def h8_decision_prefix_sha256(listings: Sequence[ListingEvent], hl_by_coin: Mapping[str, Sequence[FundingPrint]],
                              hedge_by_coin: Mapping[str, Sequence[FundingPrint]], *, cutoff_ms: int,
                              depth_lookup: DepthLookup = _no_depth, hedge_venue: str = "binance",
                              hold_hours: int = H8_DEFAULT_HOLD_HOURS) -> str:
    """SHA-256 of every H8 decision with ``decision_ms <= cutoff_ms``."""
    cut = dfl._timestamp_ms(cutoff_ms, "cutoff_ms")
    decisions, _ = _h8_all(listings, hl_by_coin, hedge_by_coin, depth_lookup=depth_lookup, depth_assumed=False,
                           hedge_venue=hedge_venue, hold_hours=hold_hours, delay_hours=0,
                           window=(0, int(dfl.H8_MAX_LISTING_AGE_HOURS)), notional=H8_DEFAULT_NOTIONAL_USD,
                           basis_haircut_bp=H8_LISTING_BASIS_HAIRCUT_BP)
    return _hash([d for d in decisions if d["decision_ms"] <= cut])


def replay_h8_listing_carry(
    listings: Sequence[ListingEvent],
    hl_by_coin: Mapping[str, Sequence[FundingPrint]],
    hedge_by_coin: Mapping[str, Sequence[FundingPrint]],
    *,
    depth_lookup: DepthLookup = _no_depth,
    depth_assumed: bool = False,
    hedge_venue: str = "binance",
    hold_hours: int = H8_DEFAULT_HOLD_HOURS,
    notional_usd: Decimal = H8_DEFAULT_NOTIONAL_USD,
    basis_haircut_bp: Decimal = H8_LISTING_BASIS_HAIRCUT_BP,
    control_draws: int = CONTROL_DRAWS,
    seed: int = CONTROL_SEED,
    registration_ref: Optional[str] = None,
) -> Dict[str, Any]:
    """Replay H8 over recorded HL and hedge-venue settlement prints around listings."""
    if not isinstance(depth_assumed, bool):
        raise ValueError("depth_assumed must be bool")
    kw = dict(depth_lookup=depth_lookup, depth_assumed=depth_assumed,
              hedge_venue=dfl._validate_venue(hedge_venue, "hedge_venue"),
              hold_hours=dfl._integer(hold_hours, "hold_hours", minimum=1, maximum=72),
              notional=dfl._positive(notional_usd, "notional_usd"),
              basis_haircut_bp=dfl._non_negative(basis_haircut_bp, "basis_haircut_bp"))
    draws = dfl._integer(control_draws, "control_draws", minimum=2, maximum=5000)
    first_window = (0, int(dfl.H8_MAX_LISTING_AGE_HOURS))
    decisions, trades = _h8_all(listings, hl_by_coin, hedge_by_coin, delay_hours=0, window=first_window, **kw)
    _, late = _h8_all(listings, hl_by_coin, hedge_by_coin, delay_hours=1, window=first_window, **kw)
    _, mature = _h8_all(listings, hl_by_coin, hedge_by_coin, delay_hours=0,
                        window=(H8_MATURE_WINDOW_START_H, H8_MATURE_WINDOW_END_H), **kw)
    n = len(trades)
    mean_gross = _mean([t.gross_bp for t in trades])
    mean_net = _mean([t.net_taker_bp for t in trades])
    mean_2x = _mean([t.net_taker_2x_bp for t in trades])
    mean_late = _mean([t.net_taker_bp for t in late])
    mean_mature = _mean([t.net_taker_bp for t in mature])
    sr, psr, dsr = dfl._daily_series_stats(trades, "net_taker_bp")
    cg_m, cg_s, cn_m, cn_s = _sign_shuffle_control([t.raw_long_hl_bp for t in trades],
                                                   [t.cost_taker_bp for t in trades], draws=draws, seed=seed)
    z_net = _z(mean_net, cn_m, cn_s)
    z_gross = _z(mean_gross, cg_m, cg_s)
    beats_mature = bool(mature) and mean_net > mean_mature
    if n < MIN_VERDICT_TRADES:
        verdict = "INSUFFICIENT_SAMPLE"
    elif (n >= H8_MIN_PASS_TRADES and mean_net > _D0 and mean_2x > _D0 and mean_late > _D0
          and z_net >= PASS_Z and dsr >= PASS_DSR and beats_mature):
        verdict = "PASS"
    elif mean_gross > _D0 and z_gross >= PASS_Z and mean_net <= _D0:
        verdict = "REAL_BUT_UNTRADEABLE"
    else:
        verdict = "NO_EDGE"
    out: Dict[str, Any] = {
        "schema": SCHEMA, "hole": "H8", "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE, "registry_trials_used": int(REGISTRY_TRIALS),
        "registration_ref": registration_ref, "hedge_venue": kw["hedge_venue"], "hold_hours": kw["hold_hours"],
        "depth_assumed": depth_assumed, "n_listings": len(listings), "n_decisions": len(decisions),
        "n_enter_decisions": sum(1 for d in decisions if d["action"] == "ENTER_HEDGED_CARRY"),
        "skip_reasons": _count_reasons(decisions),
        "n_trades": n, "n_late_trades": len(late), "n_mature_trades": len(mature),
        "mean_gross_bp": dfl._q(mean_gross), "mean_net_taker_bp": dfl._q(mean_net),
        "mean_net_taker_2x_bp": dfl._q(mean_2x), "late_1h_mean_net_taker_bp": dfl._q(mean_late),
        "mature_window_mean_net_taker_bp": dfl._q(mean_mature), "listing_beats_mature": beats_mature,
        "sharpe_taker_daily": sr, "psr_taker": psr, "dsr_taker": dsr,
        "control": {"kind": "random_direction", "draws": draws, "seed": seed,
                    "mean_gross_bp": dfl._q(cg_m), "sd_gross_bp": dfl._q(cg_s),
                    "mean_net_bp": dfl._q(cn_m), "sd_net_bp": dfl._q(cn_s)},
        "z_vs_control_net": dfl._q(z_net), "z_vs_control_gross": dfl._q(z_gross),
        "basis_drift": "charged as a 10 bp listing haircut, not measured (no cross-venue basis tape recorded)",
        "verdict": verdict,
        "prefix_sha256_full": _hash(decisions),
        "trades_sample": [asdict(t) for t in trades[:20]],
    }
    out["snapshot_sha256"] = dfl.compute_snapshot_sha256(out)
    return out


def _count_reasons(decisions: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for d in decisions:
        if d["action"] in ("ENTER_HEDGED_CARRY", "ENTER_SCHEDULE_CARRY"):
            continue
        for r in (d.get("reason") or "NONE").split(","):
            key = r.split(":")[0]
            out[key] = out.get(key, 0) + 1
    return dict(sorted(out.items()))


# --------------------------------------------------------------------------- local data (read-only)
def _read_rate_parquet(path: Path, time_col: Optional[str]) -> Dict[int, Decimal]:
    import pandas as pd

    df = pd.read_parquet(path)
    index = pd.DatetimeIndex(df[time_col]) if time_col else df.index
    out: Dict[int, Decimal] = {}
    for t_ms, raw in zip(dfl._index_to_hour_ms_list(index), df["rate"].tolist()):
        val = dfl._float_to_decimal_safe(raw)
        if val is not None:
            out[t_ms] = val
    return out


def _merge(base: Dict[str, List[FundingPrint]], extra: Dict[str, Dict[int, Decimal]], venue: str
           ) -> Dict[str, List[FundingPrint]]:
    """Add prints from a second cache; the first cache wins on a shared settlement stamp."""
    out = {k: list(v) for k, v in base.items()}
    for coin, pts in extra.items():
        have = {p.timestamp_ms: p.rate for p in out.get(coin, [])}
        for ts, rate in pts.items():
            have.setdefault(ts, rate)
        times = sorted(have)
        if venue == "hyperliquid":
            out[coin] = [FundingPrint(timestamp_ms=t, rate=have[t], venue=venue, interval_h=1) for t in times]
        else:
            out[coin] = [FundingPrint(timestamp_ms=t, rate=have[t], venue=venue,
                                      interval_h=dfl._infer_causal_interval_h(times, i, default_interval_h=8))
                         for i, t in enumerate(times)]
    return out


def load_recorded_funding(data_root: Path) -> Tuple[Dict[str, List[FundingPrint]], Dict[str, List[FundingPrint]],
                                                    List[ListingEvent]]:
    """Binance and HL settlement prints from every local cache (read-only), plus inferred HL listings.

    ``data/funding`` (via ``detective_funding_loops``), plus ``data/funding_raw/<SYM>USDT.parquet``
    (columns ``t``, ``rate``) and ``data/hl/funding_recent/<COIN>.parquet`` (index, ``rate``).
    """
    root = Path(data_root)
    _, _, bn, hl = dfl.load_local_funding_and_hl_data(root)
    raw_dir, recent_dir = root / "funding_raw", root / "hl" / "funding_recent"
    bn_extra = {p.stem[: -len("USDT")].upper(): _read_rate_parquet(p, "t")
                for p in sorted(raw_dir.glob("*USDT.parquet"))} if raw_dir.is_dir() else {}
    hl_extra = {p.stem.upper(): _read_rate_parquet(p, None)
                for p in sorted(recent_dir.glob("*.parquet"))} if recent_dir.is_dir() else {}
    bn_ok = {c: v for c, v in bn_extra.items() if dfl._COIN_RE.fullmatch(c)}
    hl_ok = {c: v for c, v in hl_extra.items() if dfl._COIN_RE.fullmatch(c)}
    hl_recent = _merge({}, hl_ok, "hyperliquid")
    listings = infer_listings_from_caches([hl, hl_recent])
    return _merge(bn, bn_ok, "binance"), _merge(hl, hl_ok, "hyperliquid"), listings


def coverage_census(data_root: Path) -> Dict[str, Any]:
    """Data coverage only: coins, date spans and overlaps. Reads no outcome and scores nothing."""
    bn, hl, listings = load_recorded_funding(Path(data_root))
    overlap = sorted(set(bn) & set(hl))
    shortened = sum(1 for c in overlap for p in bn[c] if p.interval_h < 8)
    return {
        "schema": SCHEMA, "kind": "coverage_census_no_outcomes",
        "binance_coins": len(bn), "hl_archive_coins": len(hl), "h6_overlap_coins": len(overlap),
        "h6_binance_settlements_in_overlap": sum(len(bn[c]) for c in overlap),
        "h6_settlements_interval_under_8h": shortened,
        "hl_archive_first_ms": min((v[0].timestamp_ms for v in hl.values() if v), default=None),
        "hl_archive_last_ms": max((v[-1].timestamp_ms for v in hl.values() if v), default=None),
        "h8_inferred_listings": len(listings),
        "h8_inferred_listings_with_binance_hedge": sum(1 for e in listings if e.coin in bn),
        "h8_depth_recorded": False,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="H6/H8 replay harness (paper only)")
    ap.add_argument("--data-root", default="data")
    ap.add_argument("--census", action="store_true", help="coverage only, no outcomes")
    ap.add_argument("--run", choices=("h6", "h8"), help="real-data replay; needs --registration-ref")
    ap.add_argument("--registration-ref", default=None, help="HL_EDGE section that registers this run")
    ap.add_argument("--assume-depth-usd", default=None, help="H8 only: constant book depth, labelled assumed")
    args = ap.parse_args(argv)
    if args.census:
        print(json.dumps(dfl._normalize_for_json(coverage_census(Path(args.data_root))), indent=2, sort_keys=True))
        return 0
    if not args.run:
        print(f"{SCHEMA}: pass --census, or --run h6|h8 --registration-ref <HL_EDGE section>.")
        return 0
    if not args.registration_ref:
        print("REFUSED: real-data replay needs --registration-ref (register in docs/HL_EDGE.md first; "
              "proposal: docs/pending/W61_H6_H8_REPLAY_AND_MEME_OUTCOMES.md).", file=sys.stderr)
        return 2
    bn, hl, listings = load_recorded_funding(Path(args.data_root))
    if args.run == "h6":
        report = replay_h6_schedule_mismatch(bn, hl, registration_ref=args.registration_ref)
    else:
        lookup: DepthLookup = _no_depth
        assumed = False
        if args.assume_depth_usd is not None:
            depth = dfl._positive(args.assume_depth_usd, "assume_depth_usd")
            lookup, assumed = (lambda _c, _t: (depth, depth)), True
        report = replay_h8_listing_carry(listings, hl, bn, depth_lookup=lookup,
                                         depth_assumed=assumed, registration_ref=args.registration_ref)
    print(json.dumps(dfl._normalize_for_json(report), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
