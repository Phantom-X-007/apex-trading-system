"""F08 — L2 Bridge Liquidity-Imbalance & Intent-Solver Fill Capture Engine (Wave 49-S5, Pure Lane A).

Aligned directly with ``deploy/ofa_intent_solver_router.mjs``:
  - Enforces Hard Line 1 clean-only allowlist (``clean_backrun``, ``cow_p2p_match``,
    ``dutch_auction_fill``, ``atomic_arbitrage``, ``corewriter_delayed_arb``,
    ``bridge_rebalance_fill``) and structurally refuses any sandwich, frontrun, pre-swap,
    or toxic bundle.
  - Enforces the Drift hard-blocklist (`dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH` and
    any ``drift*`` identifier).
  - Exact Decimal net-spread & fill-rate model across Across, Stargate, CoW Swap, and UniswapX
    plus exact 2-way CoW uniform-clearing surplus share (`<= 5000` bps solver cap).
"""
from __future__ import annotations

import math
import re
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Sequence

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
    TWO,
    ZERO,
    dec,
    nonneg_dec,
    pos_dec,
    prove_prefix_causality,
    q,
    seal_frontier_envelope,
    unit_dec,
    validate_now_ms,
)

FRONTIER_ID: str = "F08"
SCHEMA: str = "apex.frontiers.f08_bridge_intent_solver.v2"
PILLARS_LIFTED: tuple[str, ...] = ("P09", "P15")

# Parity constants with deploy/ofa_intent_solver_router.mjs
DRIFT_PROGRAM_ID: str = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
MAX_COW_SOLVER_SURPLUS_SHARE_BPS: Decimal = Decimal("5000")
MIN_MEV_SHARE_USER_REBATE_BPS: Decimal = Decimal("5000")

CLEAN_OFA_STRATEGIES: frozenset[str] = frozenset(
    {
        "clean_backrun",
        "cow_p2p_match",
        "dutch_auction_fill",
        "atomic_arbitrage",
        "corewriter_delayed_arb",
        "bridge_rebalance_fill",
    }
)
_TOXIC_STRATEGY_RE = re.compile(
    r"(?:sandwich|front[\s_-]?run|pre[\s_-]?swap|victim[\s_-]?squeeze|toxic|"
    r"uncle[\s_-]?bandit|time[\s_-]?bandit|jit[\s_-]?sandwich|slippage[\s_-]?extract|back[\s_-]?and[\s_-]?front)",
    re.IGNORECASE,
)

# Protocol economics parameters (explicitly tagged ASSUMED_NOT_MEASURED until live auction history is recorded)
SOLVER_PROTOCOLS: Dict[str, Dict[str, Any]] = {
    "ACROSS": {
        "strategy_class": "bridge_rebalance_fill",
        "base_fee_bp": Decimal("4.0"),
        "imbalance_slope_bp": Decimal("60.0"),
        "dst_gas_usd": Decimal("0.35"),
        "src_gas_usd": Decimal("0.05"),
        "rebalance_bp": Decimal("1.5"),
        "inventory_days": Decimal("1.5"),
        "failure_prob": Decimal("0.0005"),
        "failure_loss_bp": Decimal("40"),
        "base_win_rate": Decimal("0.32"),
    },
    "STARGATE": {
        "strategy_class": "bridge_rebalance_fill",
        "base_fee_bp": Decimal("6.0"),
        "imbalance_slope_bp": Decimal("50.0"),
        "dst_gas_usd": Decimal("0.55"),
        "src_gas_usd": Decimal("0.35"),
        "rebalance_bp": Decimal("2.2"),
        "inventory_days": Decimal("2.5"),
        "failure_prob": Decimal("0.0004"),
        "failure_loss_bp": Decimal("40"),
        "base_win_rate": Decimal("0.28"),
    },
    "COW": {
        "strategy_class": "cow_p2p_match",
        "base_fee_bp": Decimal("5.5"),
        "imbalance_slope_bp": Decimal("0"),
        "dst_gas_usd": Decimal("3.20"),
        "src_gas_usd": Decimal("0"),
        "rebalance_bp": Decimal("1.0"),
        "inventory_days": Decimal("0.25"),
        "failure_prob": Decimal("0.0010"),
        "failure_loss_bp": Decimal("30"),
        "base_win_rate": Decimal("0.22"),
    },
    "UNISWAPX": {
        "strategy_class": "dutch_auction_fill",
        "base_fee_bp": Decimal("6.0"),
        "imbalance_slope_bp": Decimal("0"),
        "dst_gas_usd": Decimal("2.80"),
        "src_gas_usd": Decimal("0"),
        "rebalance_bp": Decimal("1.0"),
        "inventory_days": Decimal("0.25"),
        "failure_prob": Decimal("0.0010"),
        "failure_loss_bp": Decimal("30"),
        "base_win_rate": Decimal("0.26"),
    },
}
COST_OF_CAPITAL_APR: Decimal = Decimal("0.08")
FIXED_INFRA_COST_USD_PER_DAY: Decimal = Decimal("40.00")


def is_blocked_drift(identifier: Any) -> bool:
    if identifier is None:
        return False
    low = str(identifier).strip().lower()
    if not low:
        return False
    if DRIFT_PROGRAM_ID.lower() in low:
        return True
    return bool(re.search(r"(?:^|[^a-z0-9])drift(?:[^a-z0-9]|v\d|lend|perp|spot|amm|vault|protocol|$)", low))


def enforce_hard_line_1_clean_intent(
    *,
    strategy_class: str,
    protocol: str = "",
    is_sandwich: bool = False,
    is_frontrun: bool = False,
    extracts_user_slippage: bool = False,
    tx_index: Optional[int] = None,
    target_tx_index: Optional[int] = None,
) -> Dict[str, Any]:
    """Fail-closed Hard Line 1 & Drift guard aligned with deploy/ofa_intent_solver_router.mjs."""
    if is_blocked_drift(protocol) or is_blocked_drift(strategy_class):
        raise FrontierError("BLOCKED_PROTOCOL_DRIFT: Drift protocol/account is permanently blocked")
    if is_sandwich:
        raise FrontierError("SANDWICH_FORBIDDEN: Hard Line 1 prohibits sandwich bundles")
    if is_frontrun:
        raise FrontierError("FRONTRUN_FORBIDDEN: Hard Line 1 prohibits frontrunning")
    if extracts_user_slippage:
        raise FrontierError("TOXIC_SLIPPAGE_EXTRACTION_FORBIDDEN: Hard Line 1 prohibits user slippage extraction")
    s_clean = str(strategy_class).strip().lower()
    if _TOXIC_STRATEGY_RE.search(s_clean):
        raise FrontierError(f"TOXIC_STRATEGY_FORBIDDEN: Hard Line 1 rejected {s_clean!r}")
    if s_clean not in CLEAN_OFA_STRATEGIES:
        raise FrontierError(f"UNAPPROVED_STRATEGY_CLASS: {s_clean!r} is not in Hard Line 1 clean allowlist")
    if tx_index is not None and target_tx_index is not None and tx_index <= target_tx_index:
        raise FrontierError("FRONTRUN_FORBIDDEN: backrun tx_index must be strictly greater than target_tx_index")
    return {"compliant": True, "strategy_class": s_clean, "code": "OK"}


def bridge_imbalance_fee_bp(
    balance_ratio: Any,
    *,
    base_bp: Any = Decimal("4.0"),
    slope_bp: Any = Decimal("60.0"),
) -> Decimal:
    """Exact Decimal bridge imbalance fee curve: base + slope * max(0, 1 - ratio)^2."""
    r = dec(balance_ratio, "balance_ratio")
    if r < ZERO or r > Decimal("3"):
        raise FrontierError("balance_ratio must be in [0, 3]")
    shortfall = max(ZERO, ONE - r)
    return q(nonneg_dec(base_bp, "base_bp") + nonneg_dec(slope_bp, "slope_bp") * shortfall * shortfall, Q4)


def evaluate_intent_solver_fill(
    *,
    fill_usd: Any,
    protocol: str,
    balance_ratio: Any = ONE,
    competing_solvers: int = 3,
    strategy_class: Optional[str] = None,
    cost_of_capital_apr: Any = COST_OF_CAPITAL_APR,
) -> Dict[str, Any]:
    """Exact Decimal net-spread & fill-rate model for Across / Stargate / CoW Swap / UniswapX."""
    pkey = str(protocol).upper().strip()
    if is_blocked_drift(pkey):
        raise FrontierError("BLOCKED_PROTOCOL_DRIFT: Drift protocol is permanently blocked")
    if pkey not in SOLVER_PROTOCOLS:
        raise FrontierError(f"unsupported F08 protocol {protocol!r}")
    if isinstance(competing_solvers, bool) or not isinstance(competing_solvers, int) or competing_solvers < 1:
        raise FrontierError("competing_solvers must be an int >= 1")

    prof = SOLVER_PROTOCOLS[pkey]
    strat = strategy_class if strategy_class is not None else prof["strategy_class"]
    enforce_hard_line_1_clean_intent(strategy_class=strat, protocol=pkey)

    notional = pos_dec(fill_usd, "fill_usd")
    coc = nonneg_dec(cost_of_capital_apr, "cost_of_capital_apr")

    gross_fee_bp = (
        bridge_imbalance_fee_bp(balance_ratio, base_bp=prof["base_fee_bp"], slope_bp=prof["imbalance_slope_bp"])
        if prof["imbalance_slope_bp"] > ZERO
        else prof["base_fee_bp"]
    )
    carry_bp = coc * prof["inventory_days"] / Decimal("365") * BP_SCALE
    fail_bp = prof["failure_prob"] * prof["failure_loss_bp"]
    net_bp_before_gas = gross_fee_bp - prof["rebalance_bp"] - carry_bp - fail_bp
    gas_usd = prof["dst_gas_usd"] + prof["src_gas_usd"]
    net_usd_if_won = notional * net_bp_before_gas / BP_SCALE - gas_usd
    net_bp_if_won = net_usd_if_won / notional * BP_SCALE

    # Auction competition fill-rate probability: scales inversely with competing solver density
    fill_rate = min(ONE, prof["base_win_rate"] * Decimal("3") / Decimal(competing_solvers + 2))
    # Expected value per auction bid (gas paid only on fill for CoW/UniswapX/Across relayer success;
    # include small revert gas risk via failure_prob * dst_gas_usd)
    expected_net_usd_per_bid = fill_rate * net_usd_if_won - prof["failure_prob"] * prof["dst_gas_usd"]
    breakeven_usd = (
        q(gas_usd / (net_bp_before_gas / BP_SCALE), Q2)
        if net_bp_before_gas > ZERO
        else None
    )

    return {
        "protocol": pkey,
        "strategy_class": strat,
        "fill_usd": q(notional, Q2),
        "gross_fee_bp": q(gross_fee_bp, Q4),
        "rebalance_bp": q(prof["rebalance_bp"], Q4),
        "inventory_carry_bp": q(carry_bp, Q4),
        "failure_expected_bp": q(fail_bp, Q4),
        "net_bp_before_gas": q(net_bp_before_gas, Q4),
        "gas_usd": q(gas_usd, Q2),
        "net_usd_if_won": q(net_usd_if_won, Q4),
        "net_bp_after_gas": q(net_bp_if_won, Q4),
        "fill_rate_prob": q(fill_rate, Q6),
        "expected_net_usd_per_bid": q(expected_net_usd_per_bid, Q4),
        "break_even_fill_usd": breakeven_usd,
        "profitable": bool(net_usd_if_won > ZERO and expected_net_usd_per_bid > ZERO),
    }


def match_cow_two_way_exact(
    *,
    sell_a: Any,
    min_buy_b: Any,
    sell_b: Any,
    min_buy_a: Any,
    solver_surplus_share_bps: Any = Decimal("2500"),
) -> Dict[str, Any]:
    """Exact Decimal mirror of ``tryBuildTwoWayCowMatch`` in ``deploy/ofa_intent_solver_router.mjs``.

    Zero AMM fee; uniform midpoint clearing price; solver surplus share capped at 5000 bps (50%).
    """
    S1 = pos_dec(sell_a, "sell_a")
    B1 = pos_dec(min_buy_b, "min_buy_b")
    S2 = pos_dec(sell_b, "sell_b")
    B2 = pos_dec(min_buy_a, "min_buy_a")
    share_bps = nonneg_dec(solver_surplus_share_bps, "solver_surplus_share_bps")
    if share_bps > MAX_COW_SOLVER_SURPLUS_SHARE_BPS:
        raise FrontierError("solver_surplus_share_bps exceeds MAX_COW_SOLVER_SURPLUS_SHARE_BPS (5000)")

    # Crossability: B1 / S1 <= S2 / B2  <=>  B1 * B2 <= S1 * S2
    if B1 * B2 > S1 * S2:
        return {"matched": False, "reason": "LIMIT_PRICES_DO_NOT_CROSS"}

    p_mid = (B1 / S1 + S2 / B2) / TWO  # B per A
    a_fill = min(S1, S2 / p_mid)
    b_fill = a_fill * p_mid
    req_b1 = a_fill * (B1 / S1)
    req_a2 = b_fill * (B2 / S2)
    gross_surplus_b = max(ZERO, b_fill - req_b1)
    gross_surplus_a = max(ZERO, a_fill - req_a2)
    solver_fee_b = gross_surplus_b * share_bps / BP_SCALE
    solver_fee_a = gross_surplus_a * share_bps / BP_SCALE
    return {
        "matched": True,
        "amm_fee_paid": ZERO,
        "clearing_price_b_per_a": q(p_mid, Q6),
        "a_filled": q(a_fill, Q6),
        "b_filled": q(b_fill, Q6),
        "user1_surplus_b": q(gross_surplus_b - solver_fee_b, Q6),
        "user2_surplus_a": q(gross_surplus_a - solver_fee_a, Q6),
        "solver_fee_b": q(solver_fee_b, Q6),
        "solver_fee_a": q(solver_fee_a, Q6),
    }


def plan_multichain_solver_fills(
    opportunities: Sequence[Mapping[str, Any]],
    inventory_usd_by_chain: Mapping[str, Any],
    *,
    turnover_cap_per_day: Any = Decimal("3"),
    min_net_usd: Any = Decimal("0.25"),
) -> Dict[str, Any]:
    """Deterministic inventory-bounded, Hard-Line-1-enforced multi-chain solver fill planner."""
    cap_mult = pos_dec(turnover_cap_per_day, "turnover_cap_per_day")
    min_net = nonneg_dec(min_net_usd, "min_net_usd")
    room: Dict[str, Decimal] = {
        str(ch).lower(): nonneg_dec(val, f"inventory[{ch}]") * cap_mult
        for ch, val in inventory_usd_by_chain.items()
    }
    scored = []
    for raw in opportunities:
        chain = str(raw["chain"]).lower().strip()
        if is_blocked_drift(chain) or is_blocked_drift(raw.get("protocol")):
            raise FrontierError("BLOCKED_PROTOCOL_DRIFT: Drift opportunity rejected")
        econ = evaluate_intent_solver_fill(
            fill_usd=raw["fill_usd"],
            protocol=str(raw["protocol"]),
            balance_ratio=raw.get("balance_ratio", ONE),
            competing_solvers=int(raw.get("competing_solvers", 3)),
            strategy_class=raw.get("strategy_class"),
        )
        scored.append((econ["net_bp_after_gas"], str(raw.get("id", "")), chain, econ))

    scored.sort(key=lambda t: (-t[0], t[1]))
    chosen: List[Dict[str, Any]] = []
    skipped = 0
    total_if_won = ZERO
    total_ev = ZERO
    for _, oid, chain, econ in scored:
        fill = econ["fill_usd"]
        if econ["net_usd_if_won"] < min_net or chain not in room or room[chain] < fill:
            skipped += 1
            continue
        room[chain] -= fill
        total_if_won += econ["net_usd_if_won"]
        total_ev += econ["expected_net_usd_per_bid"]
        chosen.append(
            {
                "id": oid,
                "protocol": econ["protocol"],
                "chain": chain,
                "fill_usd": fill,
                "net_usd_if_won": econ["net_usd_if_won"],
                "expected_net_usd": econ["expected_net_usd_per_bid"],
            }
        )
    return {
        "chosen": chosen,
        "skipped": skipped,
        "total_net_usd_if_won": q(total_if_won, Q2),
        "total_expected_net_usd": q(total_ev, Q2),
        "inventory_room_left_usd": {c: q(v, Q2) for c, v in sorted(room.items())},
    }


def f08_bridge_imbalance_signal(
    balance_ratio: np.ndarray,
    *,
    halflife: int = 12,
    enter_below: float = 0.85,
) -> np.ndarray:
    """Strictly causal EWMA of destination bridge pool balance ratio (reads strictly <= t)."""
    x = np.asarray(balance_ratio, dtype=np.float64)
    alpha = 1.0 - 0.5 ** (1.0 / halflife)
    out = np.zeros(x.shape[0], dtype=np.float64)
    ew = np.nan
    for i in range(x.shape[0]):
        v = x[i]
        if math.isfinite(v):
            ew = v if not math.isfinite(ew) else alpha * v + (1.0 - alpha) * ew
        out[i] = 1.0 if (math.isfinite(ew) and ew < enter_below) else 0.0
    return out


def run_f08_engine(*, now_ms: Optional[int] = None) -> Dict[str, Any]:
    """Run upgraded F08 bridge imbalance & OFA intent-solver fill capture engine."""
    now = validate_now_ms(now_ms)
    rng = np.random.default_rng(49_008)
    ratio = np.clip(0.95 + 0.35 * np.sin(np.arange(700) / 30.0) + rng.normal(0.0, 0.03, 700), 0.25, 1.5)
    proof = prove_prefix_causality(
        lambda balance_ratio: f08_bridge_imbalance_signal(balance_ratio),
        {"balance_ratio": ratio},
        shuffle=("balance_ratio",),
        origin="SYNTHETIC_FIXTURE",
    )

    unit_econ = {
        proto: {
            "at_5k_balanced": evaluate_intent_solver_fill(fill_usd=Decimal("5000"), protocol=proto, balance_ratio=ONE),
            "at_25k_imbalanced_0p5": evaluate_intent_solver_fill(fill_usd=Decimal("25000"), protocol=proto, balance_ratio=Decimal("0.5")),
        }
        for proto in sorted(SOLVER_PROTOCOLS)
    }
    cow_match = match_cow_two_way_exact(
        sell_a=Decimal("10000"),
        min_buy_b=Decimal("9950"),
        sell_b=Decimal("10100"),
        min_buy_a=Decimal("9980"),
        solver_surplus_share_bps=Decimal("2500"),
    )
    sample_opps = [
        {"id": "across_base_1", "protocol": "ACROSS", "chain": "base", "fill_usd": Decimal("15000"), "balance_ratio": Decimal("0.55")},
        {"id": "stargate_arb_1", "protocol": "STARGATE", "chain": "arbitrum", "fill_usd": Decimal("20000"), "balance_ratio": Decimal("0.50")},
        {"id": "cow_eth_1", "protocol": "COW", "chain": "ethereum", "fill_usd": Decimal("35000")},
        {"id": "uniswapx_eth_1", "protocol": "UNISWAPX", "chain": "ethereum", "fill_usd": Decimal("30000")},
    ]
    plan = plan_multichain_solver_fills(
        sample_opps,
        {"base": Decimal("30000"), "arbitrum": Decimal("30000"), "ethereum": Decimal("40000")},
    )

    return seal_frontier_envelope(
        frontier_id=FRONTIER_ID,
        title="L2 Bridge Liquidity-Imbalance & Intent-Solver Fill Capture (Across / Stargate / CoW / UniswapX)",
        pillars_lifted=PILLARS_LIFTED,
        now_ms=now,
        honest_status=STATUS_AWAITING_EXTERNAL_VENUE_DATA,
        data_origin="OFFLINE_CI_FIXTURE",
        causal_proof=proof,
        result={
            "ofa_router_alignment": {
                "aligned_router_module": "deploy/ofa_intent_solver_router.mjs",
                "hard_line_1_clean_allowlist": sorted(CLEAN_OFA_STRATEGIES),
                "drift_hard_blocked": True,
                "max_cow_solver_surplus_share_bps": MAX_COW_SOLVER_SURPLUS_SHARE_BPS,
            },
            "protocol_unit_economics": unit_econ,
            "bridge_fee_curve_bp": {str(r): bridge_imbalance_fee_bp(r) for r in ("1.0", "0.8", "0.6", "0.4")},
            "cow_two_way_match_reference": cow_match,
            "scenario_fill_plan": plan,
            "fixed_infra_cost_usd_per_day": FIXED_INFRA_COST_USD_PER_DAY,
            "net_ev_minus_fixed_cost_usd_per_day": q(plan["total_expected_net_usd"] - FIXED_INFRA_COST_USD_PER_DAY, Q2),
            "parameter_provenance": "ASSUMED_NOT_MEASURED_NO_AUCTION_FILL_HISTORY_ON_DISK",
        },
        hard_lines_note="CLEAN against Hard Lines 1-5: clean OFA/CoW/Dutch-auction fills & bridge rebalancing only; sandwiches, frontruns, and Drift hard-blocked.",
        verdict_summary={
            "oos_net_sharpe": None,
            "scenario_expected_net_usd": plan["total_expected_net_usd"],
            "note": "Exact OFA/bridge solver fill-capture model aligned with deploy/ofa_intent_solver_router.mjs; awaiting recorded auction fill logs.",
        },
        schema=SCHEMA,
    )


__all__ = [
    "CLEAN_OFA_STRATEGIES",
    "COST_OF_CAPITAL_APR",
    "DRIFT_PROGRAM_ID",
    "EXECUTION_MODE",
    "FIXED_INFRA_COST_USD_PER_DAY",
    "FRONTIER_ID",
    "LIVE_ORDER_CAPABLE",
    "MAX_COW_SOLVER_SURPLUS_SHARE_BPS",
    "MIN_MEV_SHARE_USER_REBATE_BPS",
    "PAPER_SHADOW_ONLY",
    "PILLARS_LIFTED",
    "SCHEMA",
    "SOLVER_PROTOCOLS",
    "bridge_imbalance_fee_bp",
    "enforce_hard_line_1_clean_intent",
    "evaluate_intent_solver_fill",
    "f08_bridge_imbalance_signal",
    "is_blocked_drift",
    "match_cow_two_way_exact",
    "plan_multichain_solver_fills",
    "run_f08_engine",
]
