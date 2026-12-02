"""Pure-stdlib fail-closed semantic verifier for ``state/live_rail_promotion_matrix.json``.

Zero ``apex.*`` imports and zero live-reachability paper markers so live-reachable
``apex/app/data.py`` and offline ``apex/fund/live_rail_promotion_matrix.py`` share
one exact verifier without leaking offline research into the live AST import graph.
"""
from __future__ import annotations

from collections.abc import Mapping
import hashlib
import hmac
import json
import re
from types import MappingProxyType
from typing import Any

SCHEMA = "apex.live_rail_promotion_matrix.v1"
EXPECTED_EXECUTION_MODE = "PAPER_SHADOW_ONLY"
ARMING_STATE_DISARMED = "DISARMED_BY_DEFAULT"
EXPECTED_EXECUTION_MODES = ("PAPER", "LIVE_MAINNET")
MICRO_CANARY_DEFAULT_USD = "25.00"
MICRO_CANARY_MAX_USD = "50.00"

LIVE_RAIL_STATUS_BUILT_DISARMED = "LIVE_RAIL_BUILT_DISARMED"
LIVE_RAIL_STATUS_HELPER_ONLY = "HELPER_ONLY"
LIVE_RAIL_STATUS_RETIRED_PERMANENTLY = "RETIRED_PERMANENTLY"

QUANT_PROOF_PROVEN_READY = "PROVEN_READY_FOR_OWNER_ARMING"
QUANT_PROOF_COLLECTING = "COLLECTING_FORWARD_PROOF"
QUANT_PROOF_RETIRED_FAILED = "RETIRED_FAILED_PROOF"
QUANT_PROOF_HELPER_NA = "NOT_APPLICABLE_HELPER"

VALID_QUANT_PROOF_GATES: frozenset[str] = frozenset({
    QUANT_PROOF_PROVEN_READY,
    QUANT_PROOF_COLLECTING,
    QUANT_PROOF_RETIRED_FAILED,
    QUANT_PROOF_HELPER_NA,
})

DESK_IDS: tuple[str, ...] = (
    "TREND",
    "CARRY",
    "FADE_SHOCKS",
    "MEME",
    "LIQUIDATION_ORACLE",
    "RATE",
    "GROUND_TRUTH",
    "SESSION",
    "PREDICTION_MARKETS",
    "FLOW_DISTRESS",
)

# Canonical 7 Lane B live-rail metadata: rail_id -> (module_path, arming_env)
CANONICAL_RAIL_META: Mapping[str, tuple[str, str]] = MappingProxyType({
    "HL_UNIVERSAL_PERP_HIP3": ("apex/live/hl_universal_router.py", "APEX_HL_UNIVERSAL_LIVE_ARMED"),
    "ZERO_CAP_MEV_FLASHLOAN_11BOTS": ("apex/live/flashloan_mev_coordinator.py", "APEX_FLASHLOAN_MEV_LIVE_ARMED"),
    "CEX_MULTI_VENUE_PERP_SPOT": ("apex/live/cex_multi_venue_exec.py", "APEX_CEX_MULTI_VENUE_LIVE_ARMED"),
    "MT5_GOLD_FX_BRIDGE": ("apex/live/mt5_gold_fx_exec.py", "APEX_MT5_LIVE_ARMED"),
    "DERIBIT_OPTIONS_VOL_SURFACE": ("apex/live/deribit_options_exec.py", "APEX_DERIBIT_LIVE_ARMED"),
    "PREDICTION_MARKETS_WEATHER": ("apex/live/prediction_markets_exec.py", "APEX_PREDICTION_LIVE_ARMED"),
    "DEFI_YIELD_ACTIVE_CLMM_LP": ("apex/live/defi_yield_clmm_exec.py", "APEX_DEFI_CLMM_LIVE_ARMED"),
})
LIVE_RAIL_IDS: tuple[str, ...] = tuple(CANONICAL_RAIL_META.keys())

# Canonical 22 family bindings: (family_id, target_live_rail_id, quant_proof_gate, sticky_bleeder_blocked)
CANONICAL_FAMILY_GATES: tuple[tuple[str, str, str, bool], ...] = (
    ("HYPEREVM_ATOMIC_FLASH_ARB", "ZERO_CAP_MEV_FLASHLOAN_11BOTS", QUANT_PROOF_PROVEN_READY, False),
    ("SOLANA_DEX_ATOMIC_ARB", "ZERO_CAP_MEV_FLASHLOAN_11BOTS", QUANT_PROOF_COLLECTING, False),
    ("BUBBLEMAP_CLUSTER_ALPHA", "ZERO_CAP_MEV_FLASHLOAN_11BOTS", QUANT_PROOF_COLLECTING, False),
    ("CROSS_VENUE_FUNDING_ARB", "CEX_MULTI_VENUE_PERP_SPOT", QUANT_PROOF_PROVEN_READY, False),
    ("HL_SPOT_PERP_BASIS", "HL_UNIVERSAL_PERP_HIP3", QUANT_PROOF_COLLECTING, False),
    ("HL_ORACLE_MARK_MEANREV", "HL_UNIVERSAL_PERP_HIP3", QUANT_PROOF_COLLECTING, False),
    ("HL_EXTREME_FUNDING_CARRY", "HL_UNIVERSAL_PERP_HIP3", QUANT_PROOF_COLLECTING, False),
    ("MOMENTUM_BREAKOUT", "HL_UNIVERSAL_PERP_HIP3", QUANT_PROOF_PROVEN_READY, False),
    ("LIQUIDATION_REBOUND", "HL_UNIVERSAL_PERP_HIP3", QUANT_PROOF_RETIRED_FAILED, True),
    ("FACTOR_RV_DISPERSION", "HL_UNIVERSAL_PERP_HIP3", QUANT_PROOF_COLLECTING, False),
    ("OI_CROWDING_SQUEEZE", "HL_UNIVERSAL_PERP_HIP3", QUANT_PROOF_PROVEN_READY, False),
    ("MACRO_GOLD_TREND", "HL_UNIVERSAL_PERP_HIP3", QUANT_PROOF_COLLECTING, False),
    ("VOL_TAIL_OVERLAY", "DERIBIT_OPTIONS_VOL_SURFACE", QUANT_PROOF_COLLECTING, False),
    ("KALMAN_ECOSYSTEM_PAIRS", "HL_UNIVERSAL_PERP_HIP3", QUANT_PROOF_COLLECTING, False),
    ("LEAD_LAG_CATCHUP", "HL_UNIVERSAL_PERP_HIP3", QUANT_PROOF_COLLECTING, False),
    ("INTRADAY_BREADTH_THRUST", "HL_UNIVERSAL_PERP_HIP3", QUANT_PROOF_COLLECTING, False),
    ("SMC_LIQUIDITY_SWEEP", "HL_UNIVERSAL_PERP_HIP3", QUANT_PROOF_COLLECTING, False),
    ("FUNDING_PERSISTENCE_CARRY", "HL_UNIVERSAL_PERP_HIP3", QUANT_PROOF_COLLECTING, False),
    ("VOL_DISPERSION_RV", "DERIBIT_OPTIONS_VOL_SURFACE", QUANT_PROOF_COLLECTING, False),
    ("SHIZU_D1_WICK_CONT", "HL_UNIVERSAL_PERP_HIP3", QUANT_PROOF_COLLECTING, False),
    ("SHIZU_D1_EFFICIENT_TREND_5D", "HL_UNIVERSAL_PERP_HIP3", QUANT_PROOF_COLLECTING, False),
    ("POLYMARKET_EVENT_ALPHA", "PREDICTION_MARKETS_WEATHER", QUANT_PROOF_COLLECTING, False),
)
CANONICAL_FAMILY_BY_ID: Mapping[str, tuple[str, str, bool]] = MappingProxyType({
    fid: (rid, gate, sticky) for fid, rid, gate, sticky in CANONICAL_FAMILY_GATES
})
CANONICAL_FAMILY_IDS: tuple[str, ...] = tuple(fid for fid, _, _, _ in CANONICAL_FAMILY_GATES)
CANONICAL_STICKY_BLEEDERS: tuple[str, ...] = tuple(
    fid for fid, _, _, sticky in CANONICAL_FAMILY_GATES if sticky
)

# Canonical 12 master engine bindings: (engine_id, target_live_rail_id, quant_proof_gate)
CANONICAL_MASTER_ENGINE_GATES: tuple[tuple[str, str, str], ...] = (
    ("V2_HYPERLEND_LIQ_KEEPER", "ZERO_CAP_MEV_FLASHLOAN_11BOTS", QUANT_PROOF_PROVEN_READY),
    ("V1_SOLANA_KAMINO_JITO_ARB", "ZERO_CAP_MEV_FLASHLOAN_11BOTS", QUANT_PROOF_COLLECTING),
    ("V3_LST_PEG_FLASH_ARB", "ZERO_CAP_MEV_FLASHLOAN_11BOTS", QUANT_PROOF_COLLECTING),
    ("V6_HYPEREVM_CORE_SOLVER", "ZERO_CAP_MEV_FLASHLOAN_11BOTS", QUANT_PROOF_COLLECTING),
    ("V4_V5_CLMM_JIT_REFI", "DEFI_YIELD_ACTIVE_CLMM_LP", QUANT_PROOF_COLLECTING),
    ("XARB_DELTA_NEUTRAL", "CEX_MULTI_VENUE_PERP_SPOT", QUANT_PROOF_PROVEN_READY),
    ("NATIVE_CARRY_ALO_MAKER", "HL_UNIVERSAL_PERP_HIP3", QUANT_PROOF_COLLECTING),
    ("HLP_WHALE_TWAP_FLOW", "HL_UNIVERSAL_PERP_HIP3", QUANT_PROOF_COLLECTING),
    ("POLYMARKET_DUTCH_BOOK", "PREDICTION_MARKETS_WEATHER", QUANT_PROOF_COLLECTING),
    ("STACK_OMNI_ALL_PILLARS", "HL_UNIVERSAL_PERP_HIP3", QUANT_PROOF_PROVEN_READY),
    ("SHIZU_D1_SMART_EXTRACTOR", "HL_UNIVERSAL_PERP_HIP3", QUANT_PROOF_COLLECTING),
    ("BUBLOO_CLUSTER_AND_TAIL_PUTS", "DERIBIT_OPTIONS_VOL_SURFACE", QUANT_PROOF_COLLECTING),
)
CANONICAL_ENGINE_BY_ID: Mapping[str, tuple[str, str]] = MappingProxyType({
    eid: (rid, gate) for eid, rid, gate in CANONICAL_MASTER_ENGINE_GATES
})
CANONICAL_ENGINE_IDS: tuple[str, ...] = tuple(eid for eid, _, _ in CANONICAL_MASTER_ENGINE_GATES)

# Canonical honest proven-ready active strategy IDs (mirrors universal_strategy_infra_adapter.PROVEN_READY_STRATEGY_IDS)
CANONICAL_PROVEN_READY_STRATEGY_IDS: frozenset[str] = frozenset({
    "alpha.fast_hull",
    "alpha.trend_vt",
    "carry_exec.engine",
    "strategies.cross_venue_arb",
    "strategies.defi_liquidation_keeper",
    "strategies.flashloan_arb",
    "strategies.hyperevm_arb",
})

CANONICAL_CLOSED_STRATEGY_IDS: frozenset[str] = frozenset({
    "gold_sar.engine",
    "gold_sar.study",
    "strategies.carry_maker24",
    "strategies.carry_maker_bounded",
    "strategies.funding_dispersion_carry",
    "strategies.funding_persistence",
    "strategies.hl_mm.paper",
    "strategies.hl_mm.policy",
    "strategies.hl_mm.study",
    "strategies.l1_qp_optimizer",
    "strategies.low_turnover_blend",
    "strategies.orthogonal_factors",
    "strategies.spot_perp_basis",
    "strategies.stopgrid",
    "strategies.stopgrid_study",
    "strategies.xyz_clientele_tug",
    "throne.strategies.breakout_strategy",
    "throne.strategies.liquidity_sweep",
    "throne.strategies.mean_reversion_strategy",
    "throne.strategies.momentum_strategy",
    "throne.strategies.scalping_strategy",
    "throne.strategies.sr_fibo_wrapper",
    "throne.strategies.trend_continuation",
})

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_VIEWER_UNSAFE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"0x[0-9a-fA-F]{40}"),
    re.compile(r"(?:https?|wss?)://", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z])[A-Za-z]:[\\/]|\\\\|(?:^|[\s\"'])/(?:Users|home|root|var|etc|tmp|opt|srv|mnt)/"),
    re.compile(r"\b(?:Bearer\s+\S+|sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{16})\b", re.IGNORECASE),
)


def _has_raw_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, Mapping):
        return any(_has_raw_float(k) or _has_raw_float(v) for k, v in obj.items())
    if isinstance(obj, (list, tuple)):
        return any(_has_raw_float(item) for item in obj)
    return False


def _has_viewer_unsafe_value(obj: Any) -> bool:
    if isinstance(obj, str):
        return any(rx.search(obj) for rx in _VIEWER_UNSAFE_PATTERNS)
    if isinstance(obj, Mapping):
        return any(_has_viewer_unsafe_value(k) or _has_viewer_unsafe_value(v) for k, v in obj.items())
    if isinstance(obj, (list, tuple)):
        return any(_has_viewer_unsafe_value(item) for item in obj)
    return False


def _canonical_sha256(obj: Mapping[str, Any]) -> str:
    wire = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(wire.encode("utf-8")).hexdigest()


def verify_live_rail_matrix_snapshot(
    snapshot: Mapping[str, Any],
    *,
    proven_ready_ids: frozenset[str] = CANONICAL_PROVEN_READY_STRATEGY_IDS,
    closed_ids: frozenset[str] = CANONICAL_CLOSED_STRATEGY_IDS,
    family_gates: Mapping[str, tuple[str, str, bool]] = CANONICAL_FAMILY_BY_ID,
    family_ids_order: tuple[str, ...] = CANONICAL_FAMILY_IDS,
    engine_gates: Mapping[str, tuple[str, str]] = CANONICAL_ENGINE_BY_ID,
    engine_ids_order: tuple[str, ...] = CANONICAL_ENGINE_IDS,
    sticky_bleeders_expected: tuple[str, ...] = CANONICAL_STICKY_BLEEDERS,
) -> bool:
    """Fail-closed constant-time dual-seal + semantic cross-check verifier."""
    if not isinstance(snapshot, Mapping):
        return False
    if snapshot.get("schema") != SCHEMA:
        return False
    if (
        snapshot.get("paper_shadow_only") is not True
        or snapshot.get("live_order_capable") is not False
        or snapshot.get("execution_mode") != EXPECTED_EXECUTION_MODE
        or snapshot.get("arming_state") != ARMING_STATE_DISARMED
        or snapshot.get("execution_modes") != list(EXPECTED_EXECUTION_MODES)
        or snapshot.get("testnet_retired") is not True
        or snapshot.get("mt5_live_authorized") is not True
        or snapshot.get("micro_canary_default_usd") != MICRO_CANARY_DEFAULT_USD
        or snapshot.get("micro_canary_max_usd") != MICRO_CANARY_MAX_USD
    ):
        return False
    if _has_raw_float(snapshot) or _has_viewer_unsafe_value(snapshot):
        return False

    snap_sha = snapshot.get("snapshot_sha256")
    cont_sha = snapshot.get("content_sha256")
    if (
        not isinstance(snap_sha, str)
        or not isinstance(cont_sha, str)
        or not _HEX64_RE.fullmatch(snap_sha)
        or not _HEX64_RE.fullmatch(cont_sha)
        or not hmac.compare_digest(snap_sha, cont_sha)
    ):
        return False

    unsigned = {k: v for k, v in snapshot.items() if k not in ("snapshot_sha256", "content_sha256")}
    try:
        expected_sha = _canonical_sha256(unsigned)
    except (TypeError, ValueError):
        return False
    if not hmac.compare_digest(expected_sha, snap_sha):
        return False

    rails = snapshot.get("live_rails")
    desks = snapshot.get("desks")
    families = snapshot.get("families")
    engines = snapshot.get("master_engines")
    strategies = snapshot.get("strategies")
    retired_block = snapshot.get("retired_permanently")
    summary = snapshot.get("summary")
    if not (
        isinstance(rails, list)
        and isinstance(desks, list)
        and isinstance(families, list)
        and isinstance(engines, list)
        and isinstance(strategies, list)
        and isinstance(retired_block, Mapping)
        and isinstance(summary, Mapping)
    ):
        return False

    # 1. Cross-check 22 families against FAMILY_LIVE_RAIL_SPECS (rail, gate, sticky_bleeder_blocked)
    if len(families) != len(family_ids_order):
        return False
    if [f.get("family_id") for f in families if isinstance(f, Mapping)] != list(family_ids_order):
        return False
    fam_count_by_rail: dict[str, int] = {rid: 0 for rid in LIVE_RAIL_IDS}
    sticky_found: list[str] = []
    for f in families:
        if not isinstance(f, Mapping):
            return False
        fid = str(f.get("family_id") or "")
        exp = family_gates.get(fid)
        if exp is None:
            return False
        exp_rail, exp_gate, exp_sticky = exp
        mod_path, arm_env = CANONICAL_RAIL_META[exp_rail]
        if (
            f.get("target_live_rail_id") != exp_rail
            or f.get("target_live_rail_module") != mod_path
            or f.get("target_arming_env") != arm_env
            or f.get("live_rail_status") != LIVE_RAIL_STATUS_BUILT_DISARMED
            or f.get("quant_proof_gate") != exp_gate
            or f.get("sticky_bleeder_blocked") is not exp_sticky
            or f.get("arming_state") != ARMING_STATE_DISARMED
            or f.get("live_order_capable") is not False
        ):
            return False
        fam_count_by_rail[exp_rail] += 1
        if exp_sticky:
            sticky_found.append(fid)

    # 2. Cross-check 12 master engines against MASTER_ENGINE_LIVE_RAIL_SPECS
    if len(engines) != len(engine_ids_order):
        return False
    if [e.get("engine_id") for e in engines if isinstance(e, Mapping)] != list(engine_ids_order):
        return False
    eng_count_by_rail: dict[str, int] = {rid: 0 for rid in LIVE_RAIL_IDS}
    for e in engines:
        if not isinstance(e, Mapping):
            return False
        eid = str(e.get("engine_id") or "")
        exp_e = engine_gates.get(eid)
        if exp_e is None:
            return False
        exp_rail, exp_gate = exp_e
        mod_path, arm_env = CANONICAL_RAIL_META[exp_rail]
        if (
            e.get("target_live_rail_id") != exp_rail
            or e.get("target_live_rail_module") != mod_path
            or e.get("target_arming_env") != arm_env
            or e.get("live_rail_status") != LIVE_RAIL_STATUS_BUILT_DISARMED
            or e.get("quant_proof_gate") != exp_gate
            or e.get("arming_state") != ARMING_STATE_DISARMED
            or e.get("live_order_capable") is not False
        ):
            return False
        eng_count_by_rail[exp_rail] += 1

    # 3. Cross-check strategies against PROVEN_READY_STRATEGY_IDS & CLOSED_STRATEGY_IDS and recompute tallies
    actual_active = 0
    actual_proven = 0
    actual_collecting = 0
    actual_helpers = 0
    actual_closed_ids: list[str] = []
    by_rail: dict[str, int] = {rid: 0 for rid in LIVE_RAIL_IDS}
    proven_by_rail: dict[str, int] = {rid: 0 for rid in LIVE_RAIL_IDS}
    collecting_by_rail: dict[str, int] = {rid: 0 for rid in LIVE_RAIL_IDS}
    by_lrs: dict[str, int] = {}
    by_qpg: dict[str, int] = {}
    desk_tallies: dict[str, dict[str, int]] = {
        did: {"total": 0, "active": 0, "proven": 0, "collecting": 0, "retired": 0, "helper": 0}
        for did in DESK_IDS
    }
    seen_sids: set[str] = set()
    for s in strategies:
        if not isinstance(s, Mapping):
            return False
        if s.get("live_order_capable") is not False or s.get("arming_state") != ARMING_STATE_DISARMED:
            return False
        sid = str(s.get("strategy_id") or "")
        if not sid or sid in seen_sids:
            return False
        seen_sids.add(sid)
        desk = str(s.get("desk") or "")
        if desk not in desk_tallies:
            return False
        desk_tallies[desk]["total"] += 1
        ls = s.get("lifecycle_status")
        lrs = s.get("live_rail_status")
        qpg = s.get("quant_proof_gate")
        if ls == "CLOSED_FAILED_ARCHIVED" or sid in closed_ids:
            if (
                s.get("is_active_strategy") is True
                or lrs != LIVE_RAIL_STATUS_RETIRED_PERMANENTLY
                or qpg != QUANT_PROOF_RETIRED_FAILED
                or s.get("target_live_rail_id") is not None
                or s.get("target_live_rail_module") is not None
                or s.get("target_arming_env") is not None
            ):
                return False
            actual_closed_ids.append(sid)
            desk_tallies[desk]["retired"] += 1
        elif ls == "SUPPORT_HELPER":
            if (
                s.get("is_active_strategy") is True
                or lrs != LIVE_RAIL_STATUS_HELPER_ONLY
                or qpg != QUANT_PROOF_HELPER_NA
                or s.get("target_live_rail_id") is not None
                or s.get("target_live_rail_module") is not None
                or s.get("target_arming_env") is not None
            ):
                return False
            actual_helpers += 1
            desk_tallies[desk]["helper"] += 1
        elif s.get("is_active_strategy") is True:
            rid = s.get("target_live_rail_id")
            if rid not in CANONICAL_RAIL_META:
                return False
            mod_path, arm_env = CANONICAL_RAIL_META[rid]
            expected_qpg = QUANT_PROOF_PROVEN_READY if sid in proven_ready_ids else QUANT_PROOF_COLLECTING
            if (
                s.get("target_live_rail_module") != mod_path
                or s.get("target_arming_env") != arm_env
                or lrs != LIVE_RAIL_STATUS_BUILT_DISARMED
                or qpg != expected_qpg
            ):
                return False
            actual_active += 1
            by_rail[rid] += 1
            desk_tallies[desk]["active"] += 1
            if qpg == QUANT_PROOF_PROVEN_READY:
                actual_proven += 1
                proven_by_rail[rid] += 1
                desk_tallies[desk]["proven"] += 1
            else:
                actual_collecting += 1
                collecting_by_rail[rid] += 1
                desk_tallies[desk]["collecting"] += 1
        else:
            return False
        by_lrs[str(lrs)] = by_lrs.get(str(lrs), 0) + 1
        by_qpg[str(qpg)] = by_qpg.get(str(qpg), 0) + 1

    # 4. Cross-check 7 rails against canonical metadata & recomputed counts
    if len(rails) != len(LIVE_RAIL_IDS):
        return False
    if [r.get("rail_id") for r in rails if isinstance(r, Mapping)] != list(LIVE_RAIL_IDS):
        return False
    for r in rails:
        if not isinstance(r, Mapping):
            return False
        rid = str(r.get("rail_id") or "")
        meta = CANONICAL_RAIL_META.get(rid)
        if meta is None:
            return False
        mod_path, arm_env = meta
        if (
            r.get("target_live_rail_module") != mod_path
            or r.get("target_arming_env") != arm_env
            or r.get("default_arming_value") != "0"
            or r.get("arming_state") != ARMING_STATE_DISARMED
            or r.get("live_rail_status") != LIVE_RAIL_STATUS_BUILT_DISARMED
            or r.get("active_strategy_count") != by_rail[rid]
            or r.get("proven_ready_strategy_count") != proven_by_rail[rid]
            or r.get("collecting_proof_strategy_count") != collecting_by_rail[rid]
            or r.get("family_count") != fam_count_by_rail[rid]
            or r.get("master_engine_count") != eng_count_by_rail[rid]
        ):
            return False

    # 5. Cross-check 10 desks against recomputed strategy tallies
    if len(desks) != len(DESK_IDS):
        return False
    if [d.get("desk_id") for d in desks if isinstance(d, Mapping)] != list(DESK_IDS):
        return False
    desks_fully_covered = 0
    for d in desks:
        if not isinstance(d, Mapping):
            return False
        did = str(d.get("desk_id") or "")
        t = desk_tallies[did]
        if (
            d.get("total_modules") != t["total"]
            or d.get("active_strategies") != t["active"]
            or d.get("active_with_live_rail") != t["active"]
            or d.get("active_missing_live_rail") != 0
            or d.get("proven_ready_count") != t["proven"]
            or d.get("collecting_proof_count") != t["collecting"]
            or d.get("retired_permanently") != t["retired"]
            or d.get("helper_only") != t["helper"]
            or d.get("arming_state") != ARMING_STATE_DISARMED
        ):
            return False
        if t["active"] > 0:
            desks_fully_covered += 1

    # 6. Companion families
    companions = snapshot.get("router_only_companion_families")
    if not isinstance(companions, list):
        return False
    for comp in companions:
        if (
            not isinstance(comp, Mapping)
            or comp.get("target_live_rail_id") not in CANONICAL_RAIL_META
            or comp.get("arming_state") != ARMING_STATE_DISARMED
            or comp.get("live_order_capable") is not False
        ):
            return False

    # 7. Retired & sticky bleeder block
    if retired_block.get("resurrection_permitted") is not False or retired_block.get("mapped_to_live_rail_count") != 0:
        return False
    if retired_block.get("sticky_bleeder_families") != list(sticky_bleeders_expected) or sticky_found != list(sticky_bleeders_expected):
        return False
    for bucket in ("universal_registry_retired", "estate_registry_retired"):
        items = retired_block.get(bucket)
        if not isinstance(items, list):
            return False
        for item in items:
            if not isinstance(item, Mapping):
                return False
            if (
                item.get("live_rail_status") != LIVE_RAIL_STATUS_RETIRED_PERMANENTLY
                or item.get("quant_proof_gate") != QUANT_PROOF_RETIRED_FAILED
                or item.get("target_live_rail_id") is not None
                or item.get("target_live_rail_module") is not None
                or item.get("target_arming_env") is not None
                or item.get("arming_state") != ARMING_STATE_DISARMED
                or item.get("live_order_capable") is not False
            ):
                return False

    actual_retired_u = len(retired_block["universal_registry_retired"])
    actual_retired_e = len(retired_block["estate_registry_retired"])
    if actual_retired_u != len(actual_closed_ids):
        return False
    rails_covered = sum(1 for c in by_rail.values() if c > 0)

    # 8. Cross-check ALL recomputed summary counts & breakdowns
    if (
        summary.get("total_modules_count") != len(strategies)
        or summary.get("active_strategies_count") != actual_active
        or summary.get("active_with_live_rail_count") != actual_active
        or summary.get("active_missing_live_rail_count") != 0
        or summary.get("proven_ready_active_count") != actual_proven
        or summary.get("collecting_proof_active_count") != actual_collecting
        or summary.get("helper_only_count") != actual_helpers
        or summary.get("desks_total_count") != len(desks)
        or summary.get("desks_fully_covered_count") != desks_fully_covered
        or summary.get("families_total_count") != len(families)
        or summary.get("families_with_live_rail_count") != len(families)
        or summary.get("families_missing_live_rail_count") != 0
        or summary.get("master_engines_total_count") != len(engines)
        or summary.get("master_engines_with_live_rail_count") != len(engines)
        or summary.get("master_engines_missing_live_rail_count") != 0
        or summary.get("live_rails_total_count") != len(rails)
        or summary.get("live_rails_covered_count") != rails_covered
        or summary.get("live_rails_disarmed_count") != len(rails)
        or summary.get("retired_universal_modules_count") != actual_retired_u
        or summary.get("retired_estate_registry_count") != actual_retired_e
        or summary.get("retired_permanently_total_count") != (actual_retired_u + actual_retired_e)
        or summary.get("retired_mapped_to_live_rail_count") != 0
        or summary.get("all_rails_disarmed_by_default") is not True
        or summary.get("zero_active_missing_live_rail") is not True
        or summary.get("retired_never_resurrected") is not True
    ):
        return False

    if isinstance(summary.get("by_quant_proof_gate"), Mapping):
        for gate_key, count_val in summary["by_quant_proof_gate"].items():
            if count_val != by_qpg.get(gate_key, 0):
                return False
    if isinstance(summary.get("by_live_rail_status"), Mapping):
        for lrs_key, count_val in summary["by_live_rail_status"].items():
            if count_val != by_lrs.get(lrs_key, 0):
                return False
    if isinstance(summary.get("by_live_rail"), Mapping):
        for rail_key, count_val in summary["by_live_rail"].items():
            if count_val != by_rail.get(rail_key, 0):
                return False

    return True
