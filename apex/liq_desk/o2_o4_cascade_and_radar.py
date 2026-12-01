"""APEX Liquidation & Oracle Desk — Unified O2 (Two Registered Trials) + O4 Self-Defence Module.

Pure Lane A facade & trial-registration upgrade over `apex.liq_desk.cascade_and_radar`:
  - Explicitly registers and evaluates BOTH O2 Hyperliquid liquidation-cascade continuation trials
    (inverting failed C244 `cascade_fade`):
      1. `o2_front_run_magnet`: short/long into dense public HL liquidation cluster magnet
         with matched-distance random-level control.
      2. `o2_ride_chain`: ride continuation from a fired liquidation cluster toward the next
         dense cluster with matched-distance random-level control.
  - Enforces O4 Mango/JELLY manipulation radar immediate self-defence rule
    (`APEX_SELF_DEFENCE_NO_HOLD`: ZERO size held in any attacked HL market, vetoing both O2
    trials and Coupling #11 weekend fades immediately; never blocks risk reductions).
  - Emits canonically sealed `content_sha256` & `snapshot_sha256` snapshots with zero raw floats.
"""
from __future__ import annotations

import hmac
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from .cascade_and_radar import (
    APEX_SELF_DEFENCE_NO_HOLD,
    EXECUTION_MODE,
    LIVE_ORDER_CAPABLE,
    PAPER_SHADOW_ONLY,
    PROHIBITS_PRICE_PUSHING,
    SCHEMA as BASE_SCHEMA,
    LiqDeskValidationError,
    LiquidationCluster,
    MarketMomentumSnapshot,
    O2CascadeConfig,
    O2ControlEpisode,
    O4RadarConfig,
    OracleSourceMarketState,
    PublicLeveragedPosition,
    _canonicalize,
    _sha256_canonical,
    build_hl_liquidation_map,
    build_offline_sample_timeline,
    causal_liq_desk_series,
    evaluate_front_run_magnet,
    evaluate_liq_desk_snapshot,
    evaluate_o2_random_level_control,
    evaluate_o4_manipulation_radar,
    evaluate_ride_chain,
    prove_causality,
    verify_liq_desk_snapshot,
    weekend_fade_cascade_veto,
)

SCHEMA: str = "apex.liq_desk.o2_o4_cascade_and_radar.v1"
O2_REGISTERED_TRIAL_IDS: tuple[str, str] = ("o2_front_run_magnet", "o2_ride_chain")
INVERTS_C244_CASCADE_FADE: bool = True


def evaluate_o2_registered_trials(
    *,
    magnet_episodes: Sequence[O2ControlEpisode | Mapping[str, Any]],
    ride_chain_episodes: Sequence[O2ControlEpisode | Mapping[str, Any]],
    now_ms: int,
    price_series: Sequence[Decimal] | None = None,
    cfg: O2CascadeConfig | None = None,
    seed: int = 20261202,
    o4_vetoed_tokens: Sequence[str] = (),
) -> dict[str, Any]:
    """Evaluate both O2 registered trials against matched-distance random-level controls."""
    if type(now_ms) is not int or now_ms <= 0:
        raise LiqDeskValidationError("now_ms must be a positive int")
    vetoed = {str(t).strip().upper() for t in o4_vetoed_tokens if str(t).strip()}

    magnet_ctrl = evaluate_o2_random_level_control(
        magnet_episodes, price_series=price_series, cfg=cfg, seed=seed
    )
    ride_ctrl = evaluate_o2_random_level_control(
        ride_chain_episodes, price_series=price_series, cfg=cfg, seed=seed + 1
    )

    report: dict[str, Any] = _canonicalize({
        "schema": f"{SCHEMA}.trials",
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "prohibits_price_pushing": PROHIBITS_PRICE_PUSHING,
        "inverts_c244_cascade_fade": INVERTS_C244_CASCADE_FADE,
        "now_ms": now_ms,
        "registered_trial_ids": list(O2_REGISTERED_TRIAL_IDS),
        "o4_self_defence_rule": APEX_SELF_DEFENCE_NO_HOLD,
        "o4_vetoed_tokens": sorted(vetoed),
        "trials": {
            "o2_front_run_magnet": {
                "trial_id": "o2_front_run_magnet",
                "mechanism": "short_or_long_into_dense_public_hl_liquidation_magnet_cover_at_cluster",
                "control_type": "matched_distance_random_level",
                "result": magnet_ctrl,
            },
            "o2_ride_chain": {
                "trial_id": "o2_ride_chain",
                "mechanism": "ride_continuation_after_cluster_fire_toward_next_dense_cluster",
                "control_type": "matched_distance_random_level",
                "result": ride_ctrl,
            },
        },
    })
    digest = _sha256_canonical(report)
    report["snapshot_sha256"] = digest
    report["content_sha256"] = digest
    return report


def evaluate_o2_o4_sealed_snapshot(
    positions: Sequence[PublicLeveragedPosition | Mapping[str, Any]],
    market: MarketMomentumSnapshot | Mapping[str, Any],
    now_ms: int,
    *,
    oracle_states: Sequence[OracleSourceMarketState | Mapping[str, Any]] = (),
    fade_side: str | None = None,
    o2_cfg: O2CascadeConfig | None = None,
    o4_cfg: O4RadarConfig | None = None,
) -> dict[str, Any]:
    """Build a canonical, zero-float O2+O4 snapshot with explicit self-defence veto summary."""
    base = evaluate_liq_desk_snapshot(
        positions,
        market,
        now_ms,
        oracle_states=oracle_states,
        fade_side=fade_side,
        o2_cfg=o2_cfg,
        o4_cfg=o4_cfg,
    )
    coin_upper = str(base["coin"]).upper()
    vetoed_set = {str(t).upper() for t in base["o4_vetoed_tokens"]}
    self_defence_active = coin_upper in vetoed_set

    payload: dict[str, Any] = _canonicalize({
        "schema": SCHEMA,
        "base_schema": BASE_SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "prohibits_price_pushing": PROHIBITS_PRICE_PUSHING,
        "inverts_c244_cascade_fade": INVERTS_C244_CASCADE_FADE,
        "o4_self_defence_rule": APEX_SELF_DEFENCE_NO_HOLD,
        "o4_self_defence_active_for_coin": self_defence_active,
        "max_allowed_hl_size_for_coin": "0" if self_defence_active else "UNRESTRICTED_BY_O4",
        "risk_reductions_always_allowed": True,
        "now_ms": base["now_ms"],
        "coin": base["coin"],
        "o2_liquidation_map": base["o2_liquidation_map"],
        "o2_front_run_magnet": base["o2_front_run_magnet"],
        "o2_ride_chain": base["o2_ride_chain"],
        "coupling_11_weekend_fade_veto": base["coupling_11_weekend_fade_veto"],
        "o4_manipulation_radar": base["o4_manipulation_radar"],
        "o4_vetoed_tokens": base["o4_vetoed_tokens"],
    })
    digest = _sha256_canonical(payload)
    payload["snapshot_sha256"] = digest
    payload["content_sha256"] = digest
    return payload


def verify_o2_o4_sealed_snapshot(report: Any) -> bool:
    """Verify canonical O2+O4 snapshot flags, zero floats, and SHA-256 digests in constant time."""
    if not isinstance(report, Mapping):
        return False
    if report.get("schema") not in {SCHEMA, f"{SCHEMA}.trials"}:
        return False
    if (
        report.get("paper_shadow_only") is not True
        or report.get("live_order_capable") is not False
        or report.get("execution_mode") != EXECUTION_MODE
        or report.get("prohibits_price_pushing") is not True
    ):
        return False
    snap = report.get("snapshot_sha256")
    cont = report.get("content_sha256")
    if not isinstance(snap, str) or len(snap) != 64 or not isinstance(cont, str) or len(cont) != 64:
        return False
    try:
        expected = _sha256_canonical(report)
    except LiqDeskValidationError:
        return False
    return hmac.compare_digest(snap, expected) and hmac.compare_digest(cont, expected)


__all__ = [
    "APEX_SELF_DEFENCE_NO_HOLD",
    "BASE_SCHEMA",
    "EXECUTION_MODE",
    "INVERTS_C244_CASCADE_FADE",
    "LIVE_ORDER_CAPABLE",
    "O2_REGISTERED_TRIAL_IDS",
    "PAPER_SHADOW_ONLY",
    "PROHIBITS_PRICE_PUSHING",
    "SCHEMA",
    "LiqDeskValidationError",
    "LiquidationCluster",
    "MarketMomentumSnapshot",
    "O2CascadeConfig",
    "O2ControlEpisode",
    "O4RadarConfig",
    "OracleSourceMarketState",
    "PublicLeveragedPosition",
    "build_hl_liquidation_map",
    "build_offline_sample_timeline",
    "causal_liq_desk_series",
    "evaluate_front_run_magnet",
    "evaluate_liq_desk_snapshot",
    "evaluate_o2_o4_sealed_snapshot",
    "evaluate_o2_random_level_control",
    "evaluate_o2_registered_trials",
    "evaluate_o4_manipulation_radar",
    "evaluate_ride_chain",
    "prove_causality",
    "verify_liq_desk_snapshot",
    "verify_o2_o4_sealed_snapshot",
    "weekend_fade_cascade_veto",
]
