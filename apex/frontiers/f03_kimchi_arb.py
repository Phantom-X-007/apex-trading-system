"""F03 — KRW/USD Regulated Kimchi Premium Arbitrage Engine (Wave 49-S5, Pure Lane A).

Covers:
  - Dual Korean venue scorer: Upbit AND Bithumb KRW spot vs global USD perp reference.
  - Exact Decimal FX / transfer-cost & capital-velocity model (annual remittance cap, transit/dwell
    capital lock, perp hedge funding in transit, break-even premium bps, annualized ROC).
  - Explicit fail-closed rail-readiness compliance flags (onshore KYC, real-name KRW bank rail,
    FX repatriation approval, Travel Rule VASP whitelist, venue API provisioning).
  - Consumes live public ``state/stable_depeg_kimchi_live.json`` & ``state/venue_measurements/``
    when fresh; stale or missing fails closed.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

import numpy as np

from apex.frontiers.common import (
    BP_SCALE,
    EXECUTION_MODE,
    FrontierError,
    HUNDRED,
    LIVE_ORDER_CAPABLE,
    ONE,
    PAPER_SHADOW_ONLY,
    Q2,
    Q4,
    Q6,
    STATUS_AWAITING_EXTERNAL_VENUE_DATA,
    ZERO,
    dec,
    dec_from_float,
    discover_local_state_dir,
    nonneg_dec,
    pos_dec,
    prove_prefix_causality,
    q,
    read_strict_json,
    seal_frontier_envelope,
    validate_now_ms,
)

FRONTIER_ID: str = "F03"
SCHEMA: str = "apex.frontiers.f03_kimchi_arb.v2"
PILLARS_LIFTED: tuple[str, ...] = ("P15",)

KOREAN_VENUE_PROFILES: Dict[str, Dict[str, Decimal]] = {
    "UPBIT": {
        "taker_bp": Decimal("5.0"),
        "maker_bp": Decimal("5.0"),
        "withdrawal_usd": Decimal("25.00"),
        "travel_rule_dwell_hours": Decimal("4"),
    },
    "BITHUMB": {
        "taker_bp": Decimal("4.0"),
        "maker_bp": Decimal("4.0"),
        "withdrawal_usd": Decimal("28.00"),
        "travel_rule_dwell_hours": Decimal("6"),
    },
}

DEFAULT_KIMCHI_RAIL: Dict[str, Decimal] = {
    "transfer_notional_usd": Decimal("10000"),
    "global_spot_buy_bp": Decimal("9.0"),
    "perp_hedge_roundtrip_bp": Decimal("13.0"),
    "fx_conversion_spread_bp": Decimal("25.0"),
    "stable_ramp_spread_bp": Decimal("10.0"),
    "wire_fee_usd": Decimal("15.00"),
    "transit_hours": Decimal("48"),
    "annual_remittance_cap_usd": Decimal("50000"),
    "hedge_funding_apr_pct": Decimal("0"),
}


def score_kimchi_premium(
    *,
    upbit_krw_px: Any,
    global_perp_usd_px: Any,
    fx_krw_per_usd: Any,
    bithumb_krw_px: Any = None,
    global_perp_basis_bp: Any = ZERO,
) -> Dict[str, Any]:
    """Exact Decimal Upbit & Bithumb kimchi premium vs global USD perp reference."""
    up_krw = pos_dec(upbit_krw_px, "upbit_krw_px")
    glob_usd = pos_dec(global_perp_usd_px, "global_perp_usd_px")
    fx = pos_dec(fx_krw_per_usd, "fx_krw_per_usd")
    perp_basis = dec(global_perp_basis_bp, "global_perp_basis_bp")

    up_usd = up_krw / fx
    up_prem_bp = (up_usd / glob_usd - ONE) * BP_SCALE
    implied_fx_upbit = up_krw / glob_usd

    out: Dict[str, Any] = {
        "fx_krw_per_usd": q(fx, Q4),
        "global_perp_usd_px": q(glob_usd, Q4),
        "upbit_implied_usd_px": q(up_usd, Q4),
        "upbit_implied_fx_krw_per_usd": q(implied_fx_upbit, Q4),
        "upbit_premium_bp": q(up_prem_bp, Q4),
        "upbit_perp_adjusted_premium_bp": q(up_prem_bp - perp_basis, Q4),
        "best_korean_venue": "UPBIT",
        "best_premium_bp": q(up_prem_bp, Q4),
    }
    if bithumb_krw_px is not None:
        bi_krw = pos_dec(bithumb_krw_px, "bithumb_krw_px")
        bi_usd = bi_krw / fx
        bi_prem_bp = (bi_usd / glob_usd - ONE) * BP_SCALE
        out["bithumb_implied_usd_px"] = q(bi_usd, Q4)
        out["bithumb_premium_bp"] = q(bi_prem_bp, Q4)
        out["bithumb_perp_adjusted_premium_bp"] = q(bi_prem_bp - perp_basis, Q4)
        out["upbit_minus_bithumb_bp"] = q(up_prem_bp - bi_prem_bp, Q4)
        if bi_prem_bp > up_prem_bp:
            out["best_korean_venue"] = "BITHUMB"
            out["best_premium_bp"] = q(bi_prem_bp, Q4)
    return out


def evaluate_kimchi_rail_economics(
    premium_bp: Any,
    *,
    venue: str = "UPBIT",
    rail_overrides: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Exact Decimal FX, transfer, remittance-cap, and capital-efficiency model for one kimchi loop."""
    vkey = str(venue).upper().strip()
    if vkey not in KOREAN_VENUE_PROFILES:
        raise FrontierError(f"unsupported Korean venue {venue!r}; expected UPBIT or BITHUMB")
    vprof = KOREAN_VENUE_PROFILES[vkey]
    r = dict(DEFAULT_KIMCHI_RAIL)
    if rail_overrides:
        for k, v in rail_overrides.items():
            r[k] = dec(v, k)

    prem = dec(premium_bp, "premium_bp")
    notional = pos_dec(r["transfer_notional_usd"], "transfer_notional_usd")
    cap = pos_dec(r["annual_remittance_cap_usd"], "annual_remittance_cap_usd")
    transit_h = pos_dec(r["transit_hours"], "transit_hours")
    dwell_h = nonneg_dec(vprof["travel_rule_dwell_hours"], "travel_rule_dwell_hours")

    var_bp = (
        nonneg_dec(r["global_spot_buy_bp"], "global_spot_buy_bp")
        + nonneg_dec(r["perp_hedge_roundtrip_bp"], "perp_hedge_roundtrip_bp")
        + vprof["taker_bp"]
        + nonneg_dec(r["fx_conversion_spread_bp"], "fx_conversion_spread_bp")
        + nonneg_dec(r["stable_ramp_spread_bp"], "stable_ramp_spread_bp")
    )
    fixed_usd = vprof["withdrawal_usd"] + nonneg_dec(r["wire_fee_usd"], "wire_fee_usd")
    fixed_bp = fixed_usd / notional * BP_SCALE
    cycle_days = (transit_h + dwell_h) / Decimal("24")
    # Short perp hedge receives positive funding during transit
    funding_bp = dec(r["hedge_funding_apr_pct"], "hedge_funding_apr_pct") * (transit_h / Decimal("24")) / Decimal("365") * HUNDRED
    total_cost_bp = var_bp + fixed_bp
    break_even_bp = total_cost_bp - funding_bp
    net_bp = prem - total_cost_bp + funding_bp

    loops_uncapped = Decimal("365") / cycle_days
    loops_capped = cap / notional
    loops_effective = min(loops_uncapped, loops_capped)
    # Capital locked = 1x spot notional + 0.20x perp hedge margin (5x isolated cap)
    capital_locked_usd = notional * Decimal("1.20")
    annual_profit_usd = max(ZERO, net_bp) / BP_SCALE * notional * loops_effective
    annual_roc_pct = (net_bp / BP_SCALE * notional * loops_effective) / capital_locked_usd * HUNDRED

    return {
        "venue": vkey,
        "premium_bp": q(prem, Q4),
        "variable_cost_bp": q(var_bp, Q4),
        "fixed_cost_bp": q(fixed_bp, Q4),
        "total_cost_bp": q(total_cost_bp, Q4),
        "transit_funding_bp": q(funding_bp, Q4),
        "break_even_premium_bp": q(break_even_bp, Q4),
        "net_bp_per_loop": q(net_bp, Q4),
        "cycle_days": q(cycle_days, Q4),
        "loops_per_year_uncapped": q(loops_uncapped, Q4),
        "loops_per_year_effective": q(loops_effective, Q4),
        "remittance_cap_binding": bool(loops_capped < loops_uncapped),
        "capital_locked_usd": q(capital_locked_usd, Q2),
        "annual_profit_usd": q(annual_profit_usd, Q2),
        "annualized_roc_pct": q(annual_roc_pct, Q4),
        "positive_net_edge": bool(net_bp > ZERO),
    }


def evaluate_rail_readiness(flags: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Fail-closed compliance & operational rail-readiness evaluator for KRW/USD arbitrage."""
    required = (
        "korea_onshore_entity_kyc",
        "krw_bank_realname_account",
        "fx_repatriation_rail_approved",
        "travel_rule_vasp_whitelisted",
        "upbit_api_provisioned",
        "bithumb_api_provisioned",
        "counsel_signoff_recorded",
    )
    resolved: Dict[str, bool] = {}
    src = flags or {}
    for key in required:
        val = src.get(key, False)
        if not isinstance(val, bool):
            raise FrontierError(f"rail readiness flag {key!r} must be a bool")
        resolved[key] = val
    # Lawful rail requires onshore KYC, KRW bank rail, FX approval, Travel Rule, counsel signoff, and >=1 KR venue
    core_ok = all(
        resolved[k]
        for k in (
            "korea_onshore_entity_kyc",
            "krw_bank_realname_account",
            "fx_repatriation_rail_approved",
            "travel_rule_vasp_whitelisted",
            "counsel_signoff_recorded",
        )
    )
    venue_ok = resolved["upbit_api_provisioned"] or resolved["bithumb_api_provisioned"]
    blockers = [k for k in required if not resolved[k]]
    return {
        "flags": resolved,
        "lawful_rail_ready": bool(core_ok and venue_ok),
        "blockers": blockers,
        "compliance_status": "READY_OWNER_APPROVED" if (core_ok and venue_ok) else "BLOCKED_NO_LAWFUL_KRW_RAIL",
    }


def f03_kimchi_band_signal(
    premium_bp: np.ndarray,
    *,
    min_hist: int = 8,
    window: int = 336,
    q_entry: float = 0.85,
    q_exit: float = 0.35,
) -> np.ndarray:
    """Strictly causal trailing-quantile kimchi band signal (reads strictly indices < i)."""
    p = np.asarray(premium_bp, dtype=np.float64)
    out = np.zeros(p.shape[0], dtype=np.float64)
    for i in range(p.shape[0]):
        hist = p[max(0, i - window) : i]
        hist = hist[np.isfinite(hist)]
        if hist.size < min_hist or not np.isfinite(p[i]):
            continue
        if p[i] >= float(np.quantile(hist, q_entry)):
            out[i] = 1.0
        elif p[i] <= float(np.quantile(hist, q_exit)):
            out[i] = -1.0
    return out


def _read_live_kimchi_snapshot(state_dir: Optional[Path], now_ms: int) -> Dict[str, Any]:
    if state_dir is None:
        return {"status": "ABSENT", "samples": []}
    samples: List[Tuple[int, Decimal]] = []

    # 1. Wave 42-B public recorder snapshot
    live_doc = read_strict_json(state_dir / "stable_depeg_kimchi_live.json")
    if isinstance(live_doc, Mapping) and isinstance(live_doc.get("kimchi"), Mapping):
        rec_ts = live_doc.get("recorded_at_ms")
        prem_raw = live_doc["kimchi"].get("premium_bps")
        if isinstance(rec_ts, int) and not isinstance(rec_ts, bool) and prem_raw is not None:
            try:
                samples.append((rec_ts, dec(prem_raw, "premium_bps")))
            except FrontierError:
                pass

    # 2. Historical hourly venue_measurements samples
    vm_dir = state_dir / "venue_measurements"
    if vm_dir.is_dir():
        try:
            names = sorted(n for n in os.listdir(vm_dir) if n.startswith("kimchi_arb_upbit.") and n.endswith(".json"))
        except OSError:
            names = []
        for name in names:
            doc = read_strict_json(vm_dir / name)
            if not isinstance(doc, Mapping):
                continue
            try:
                hour_str = str(doc["hour_utc"])
                dt = datetime.fromisoformat(hour_str.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                ts_ms = int(dt.timestamp() * 1000)
                samples.append((ts_ms, dec(doc["premium_bp"], "premium_bp")))
            except (KeyError, ValueError, FrontierError):
                continue

    if not samples:
        return {"status": "ABSENT", "samples": []}
    dedup = sorted({ts: val for ts, val in samples}.items())
    last_ts, last_prem = dedup[-1]
    age_h = (now_ms - last_ts) / 3_600_000.0
    fresh = -1.0 <= age_h <= 72.0  # allow up to 72h for recorded snapshot freshness check
    return {
        "status": "FRESH_LIVE_PUBLIC" if fresh else "STALE_FAIL_CLOSED",
        "sample_count": len(dedup),
        "last_ts_ms": last_ts,
        "last_premium_bp": q(last_prem, Q4),
        "age_hours": dec_from_float(age_h, 2),
        "samples": dedup,
    }


def run_f03_engine(
    *,
    state_dir: Any = None,
    now_ms: Optional[int] = None,
    rail_readiness_flags: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Run upgraded F03 KRW/USD kimchi arbitrage engine (Upbit + Bithumb, exact Decimal, fail-closed rail flags)."""
    now = validate_now_ms(now_ms)
    spath = discover_local_state_dir(state_dir)

    rng = np.random.default_rng(49_003)
    ar = np.zeros(500, dtype=np.float64)
    for i in range(1, 500):
        ar[i] = 0.96 * ar[i - 1] + rng.normal(0.0, 14.0)
    fixture_prem = 135.0 + ar
    proof = prove_prefix_causality(
        lambda premium_bp: f03_kimchi_band_signal(premium_bp),
        {"premium_bp": fixture_prem},
        shuffle=("premium_bp",),
        origin="SYNTHETIC_FIXTURE",
    )

    live = _read_live_kimchi_snapshot(spath, now)
    readiness = evaluate_rail_readiness(rail_readiness_flags)
    dual_quote_example = score_kimchi_premium(
        upbit_krw_px=Decimal("87450000"),
        bithumb_krw_px=Decimal("87580000"),
        global_perp_usd_px=Decimal("61200"),
        fx_krw_per_usd=Decimal("1405"),
    )

    sweep_upbit = {str(p): evaluate_kimchi_rail_economics(p, venue="UPBIT") for p in (50, 100, 150, 250, 400)}
    sweep_bithumb = {str(p): evaluate_kimchi_rail_economics(p, venue="BITHUMB") for p in (50, 100, 150, 250, 400)}
    live_econ = (
        {
            "UPBIT": evaluate_kimchi_rail_economics(live["last_premium_bp"], venue="UPBIT"),
            "BITHUMB": evaluate_kimchi_rail_economics(live["last_premium_bp"], venue="BITHUMB"),
        }
        if live["status"] == "FRESH_LIVE_PUBLIC"
        else None
    )

    # Always honest: no long historical Upbit+Bithumb+official-FX tape exists on disk yet.
    honest_status = STATUS_AWAITING_EXTERNAL_VENUE_DATA
    data_origin = "LIVE_PUBLIC_STATE_SNAPSHOT" if live["status"] == "FRESH_LIVE_PUBLIC" else "OFFLINE_CI_FIXTURE"

    return seal_frontier_envelope(
        frontier_id=FRONTIER_ID,
        title="KRW/USD Regulated Kimchi Premium Arbitrage (Upbit & Bithumb)",
        pillars_lifted=PILLARS_LIFTED,
        now_ms=now,
        honest_status=honest_status,
        data_origin=data_origin,
        causal_proof=proof,
        result={
            "rail_readiness": readiness,
            "live_measurement": {
                "status": live["status"],
                "sample_count": live.get("sample_count", 0),
                "last_premium_bp": live.get("last_premium_bp"),
                "age_hours": live.get("age_hours"),
            },
            "dual_venue_scorer_reference": dual_quote_example,
            "economics_at_live_premium": live_econ,
            "premium_sweep_upbit": sweep_upbit,
            "premium_sweep_bithumb": sweep_bithumb,
            "parameter_provenance": "ASSUMED_RAIL_COSTS_OWNER_AND_COUNSEL_MUST_REPLACE",
        },
        hard_lines_note="CONDITIONAL: cross-border price differential is Hard Line 1 clean, but requires lawful Korean KYC/AML/FX rails and counsel sign-off.",
        verdict_summary={
            "oos_net_sharpe": None,
            "lawful_rail_ready": readiness["lawful_rail_ready"],
            "upbit_breakeven_bp": sweep_upbit["150"]["break_even_premium_bp"],
            "bithumb_breakeven_bp": sweep_bithumb["150"]["break_even_premium_bp"],
            "note": "Awaiting multi-year Upbit/Bithumb + official FX history and lawful owner-approved KRW rail.",
        },
        schema=SCHEMA,
    )


__all__ = [
    "DEFAULT_KIMCHI_RAIL",
    "EXECUTION_MODE",
    "FRONTIER_ID",
    "KOREAN_VENUE_PROFILES",
    "LIVE_ORDER_CAPABLE",
    "PAPER_SHADOW_ONLY",
    "PILLARS_LIFTED",
    "SCHEMA",
    "evaluate_kimchi_rail_economics",
    "evaluate_rail_readiness",
    "f03_kimchi_band_signal",
    "run_f03_engine",
    "score_kimchi_premium",
]
