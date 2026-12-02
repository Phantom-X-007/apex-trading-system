"""Unified Wave 49-S5 F01-F08 Frontiers Suite Runner, Verifier & Center Book Intent Bridge (Pure Lane A)."""
from __future__ import annotations

import hmac
from decimal import Decimal, ROUND_DOWN
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from apex.frontiers.common import (
    ALL_HONEST_STATUSES,
    EXECUTION_MODE,
    LIVE_ORDER_CAPABLE,
    ONE,
    PAPER_SHADOW_ONLY,
    Q8,
    STATUS_AWAITING_EXTERNAL_VENUE_DATA,
    STATUS_REAL_DATA_RECORDED_FAILURE,
    STATUS_REAL_DATA_VERIFIED,
    WAVE,
    ZERO,
    assert_viewer_safe,
    canonical_json,
    compute_content_sha256,
    pos_dec,
    validate_now_ms,
    verify_frontier_envelope,
)
from apex.frontiers.f01_portfolio_margin import run_f01_engine
from apex.frontiers.f02_microstructure_l2 import run_f02_engine
from apex.frontiers.f03_kimchi_arb import run_f03_engine
from apex.frontiers.f04_cme_weekend_gap import run_f04_engine
from apex.frontiers.f05_pendle_yield_rotator import run_f05_engine
from apex.frontiers.f06_launchpool_premarket import run_f06_engine
from apex.frontiers.f07_options_skew_gex import run_f07_engine
from apex.frontiers.f08_bridge_intent_solver import run_f08_engine
from apex.fund.portfolio_router import SleeveIntent

SCHEMA: str = "apex.frontiers.suite.v2"
FRONTIER_IDS: Tuple[str, ...] = ("F01", "F02", "F03", "F04", "F05", "F06", "F07", "F08")


def build_frontiers_v2_suite_snapshot(
    *,
    data_dir: Any = None,
    state_dir: Any = None,
    now_ms: Optional[int] = None,
    max_m1_rows: int = 80_000,
) -> Dict[str, Any]:
    """Run all 8 upgraded causal F01-F08 frontier engines and return a sealed viewer-safe suite snapshot."""
    now = validate_now_ms(now_ms)
    records: List[Dict[str, Any]] = [
        run_f01_engine(data_dir=data_dir, state_dir=state_dir, now_ms=now),
        run_f02_engine(data_dir=data_dir, now_ms=now, max_m1_rows=max_m1_rows),
        run_f03_engine(state_dir=state_dir, now_ms=now),
        run_f04_engine(data_dir=data_dir, now_ms=now),
        run_f05_engine(data_dir=data_dir, state_dir=state_dir, now_ms=now),
        run_f06_engine(data_dir=data_dir, now_ms=now),
        run_f07_engine(data_dir=data_dir, state_dir=state_dir, now_ms=now),
        run_f08_engine(now_ms=now),
    ]
    by_status = {st: 0 for st in ALL_HONEST_STATUSES}
    for rec in records:
        by_status[rec["honest_status"]] += 1

    proofs_passed = sum(1 for rec in records if rec["causal_proof_passed"])
    doc: Dict[str, Any] = {
        "schema": SCHEMA,
        "wave": WAVE,
        "generated_at_ms": now,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "viewer_safe": True,
        "hard_lines_1_5_clean": True,
        "frontiers": records,
        "summary": {
            "frontiers_total": len(FRONTIER_IDS),
            "frontiers_built": len(records),
            "causal_proofs_passed": proofs_passed,
            "by_honest_status": by_status,
            "real_data_verified_ids": [r["frontier_id"] for r in records if r["honest_status"] == STATUS_REAL_DATA_VERIFIED],
            "real_data_recorded_failure_ids": [
                r["frontier_id"] for r in records if r["honest_status"] == STATUS_REAL_DATA_RECORDED_FAILURE
            ],
            "awaiting_external_venue_data_ids": [
                r["frontier_id"] for r in records if r["honest_status"] == STATUS_AWAITING_EXTERNAL_VENUE_DATA
            ],
        },
    }
    assert_viewer_safe(doc)
    doc["content_sha256"] = compute_content_sha256(doc)
    return doc


def verify_frontiers_v2_suite_snapshot(doc: Any) -> bool:
    """Verify the suite seal, every child F01-F08 envelope seal, honest statuses, and viewer safety."""
    try:
        if not isinstance(doc, Mapping) or doc.get("schema") != SCHEMA:
            return False
        if doc.get("paper_shadow_only") is not True or doc.get("live_order_capable") is not False:
            return False
        if doc.get("execution_mode") != EXECUTION_MODE or doc.get("viewer_safe") is not True:
            return False
        if doc.get("hard_lines_1_5_clean") is not True:
            return False
        frs = doc.get("frontiers")
        if not isinstance(frs, list) or tuple(r.get("frontier_id") for r in frs) != FRONTIER_IDS:
            return False
        if not all(verify_frontier_envelope(r) for r in frs):
            return False
        summ = doc.get("summary")
        if not isinstance(summ, Mapping):
            return False
        if summ.get("frontiers_total") != len(FRONTIER_IDS) or summ.get("frontiers_built") != len(FRONTIER_IDS):
            return False
        if summ.get("causal_proofs_passed") != sum(1 for r in frs if r.get("causal_proof_passed") is True):
            return False
        claimed = doc.get("content_sha256")
        if not isinstance(claimed, str) or len(claimed) != 64:
            return False
        if not hmac.compare_digest(claimed, compute_content_sha256(doc)):
            return False
        assert_viewer_safe(doc)
        return True
    except Exception:  # noqa: BLE001
        return False


def generate_frontier_sleeve_intents(
    suite_snapshot: Mapping[str, Any],
    *,
    venue: str = "hyperliquid",
    symbol: str = "BTC",
    mid_px: Decimal = Decimal("61200"),
    base_notional_usd: Decimal = Decimal("1000"),
    slippage_guard: Decimal = Decimal("0.0010"),
    include_only_actionable: bool = False,
) -> List[SleeveIntent]:
    """Deterministically translate F01-F08 frontier signals into proprietary ``SleeveIntent`` records for Center Book crossing.

    Pure paper-shadow signal-to-intent bridge: every intent carries ``frontier_f01``..``frontier_f08``
    sleeve attribution, exact Decimal qty/limit/mid, and zero customer/secret metadata keys.
    """
    mid = pos_dec(mid_px, "mid_px")
    notional = pos_dec(base_notional_usd, "base_notional_usd")
    guard = pos_dec(slippage_guard, "slippage_guard")
    qty = (notional / mid).quantize(Q8, rounding=ROUND_DOWN)
    if qty <= ZERO:
        return []

    intents: List[SleeveIntent] = []
    for rec in suite_snapshot.get("frontiers") or []:
        fid = str(rec.get("frontier_id", "")).upper()
        if fid not in FRONTIER_IDS:
            continue
        sleeve = f"frontier_{fid.lower()}"
        res = rec.get("result") or {}
        side: Optional[str] = None
        if fid == "F01":
            side = "sell"  # spot-long + perp-short carry hedge leg
        elif fid == "F02":
            skew = (res.get("l2_microprice_reference") or {}).get("skew_bp", ZERO)
            side = "buy" if Decimal(str(skew)) >= ZERO else "sell"
        elif fid == "F03":
            if not include_only_actionable or (res.get("rail_readiness") or {}).get("lawful_rail_ready"):
                side = "sell"  # global perp hedge leg against onshore KRW sale
        elif fid == "F04":
            direction = (res.get("monday_basis_convergence_model") or {}).get("perp_direction", "flat")
            if direction == "long_perp":
                side = "buy"
            elif direction == "short_perp":
                side = "sell"
        elif fid == "F05":
            side = "buy"  # collateral yield deployment / hedge offset
        elif fid == "F06":
            hl_pm = (res.get("premarket_venue_models") or {}).get("HL_HYPERP") or {}
            if hl_pm.get("harvestable_short_perp") or not include_only_actionable:
                side = "sell"
        elif fid == "F07":
            h12_dir = (res.get("dealer_gex_pin_h12") or {}).get("h12_direction", 0)
            if h12_dir > 0:
                side = "buy"
            elif h12_dir < 0:
                side = "sell"
            elif not include_only_actionable:
                side = "buy"
        elif fid == "F08":
            if not include_only_actionable:
                side = "buy"

        if side is None:
            continue
        limit_px = mid * (ONE + guard) if side == "buy" else mid * (ONE - guard)
        intents.append(
            SleeveIntent(
                intent_id=f"{sleeve}-{venue}-{symbol}-{side}",
                sleeve=sleeve,
                venue=venue,
                symbol=symbol,
                side=side,
                qty=qty,
                limit_px=limit_px,
                mid_px=mid,
                reduce_only=False,
                reason=f"frontier_{fid}_signal",
                metadata={"source": f"frontiers.{fid.lower()}", "frontier_id": fid, "honest_status": str(rec.get("honest_status"))},
            )
        )
    return intents


__all__ = [
    "EXECUTION_MODE",
    "FRONTIER_IDS",
    "LIVE_ORDER_CAPABLE",
    "PAPER_SHADOW_ONLY",
    "SCHEMA",
    "build_frontiers_v2_suite_snapshot",
    "canonical_json",
    "generate_frontier_sleeve_intents",
    "verify_frontiers_v2_suite_snapshot",
]
