"""APEX Max-Profit Turn-On Ladder (Pure Lane A, read-only): every max-profit engine, in the order the owner turns it on.

The owner's rule (2026-12-01): start with the zero-collateral engines (gas only), and switch each capital stage on only once the stages
before it make profit. This module puts every max-profit engine APEX has into that one order, grouped by stage, and says row by row what
is still unfinished and the next step. It composes three sealed artifacts the refresh already writes, re-verifies each seal with its own
module's verifier, and invents nothing:

  state/tomorrow_launch_manifest.json     Stage 51 (apex.tomorrow_launch_orchestrator): the 11 zero-collateral bots and their rollout
                                          phases, the 22 live-marked families with their promotion verdicts and Day-1 caps, and the HL
                                          mainnet capital ladder. Required: without a verified manifest the ladder is unavailable.
  state/max_profit_cherry_pick.json       Wave 35-C (apex.max_profit_cherry_pick_allocator): the out-of-sample ranked max-profit
                                          strategies. Only positive out-of-sample ones are placed; the others are counted, never hidden.
  state/strategy_performance_ledger.json  Wave 46-B (apex.strategy_performance_ledger): the estate's performance verdict counts, shown
                                          as the list of what is still unmeasured.

Stages, in turn-on order:
  S1 zero collateral, HyperEVM (Tokyo)     gas only, first        S2 zero collateral, Solana (EU/US VPS)   gas only
  S3 zero collateral, Week-2 expansion     gas only               S4 first capital: delta-neutral carry    funded from S1-S3 profit
  S5 core HL mainnet pilot                 after S4 is net positive  S6 scale ladder                       each step earned by clean days
  S7 incubating: promote on live evidence  one at a time          S8 venue expansion                       a new rail + owner decision

Invariants: PAPER_SHADOW_ONLY, LIVE_ORDER_CAPABLE = False, no apex.live import, no network, no writes; money and metrics as exact Decimal
strings (never floats); fail closed. A row's status is read from the manifest and the snapshots, never assumed.
"""
from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional

SCHEMA = "apex.max_profit_turn_on_ladder.v1"
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
MAX_SOURCE_BYTES = 8_000_000          # a sealed artifact larger than this is refused, never parsed

S1, S2, S3, S4 = "S1_ZERO_COLLATERAL_HYPEREVM", "S2_ZERO_COLLATERAL_SOLANA", "S3_ZERO_COLLATERAL_EXPANSION", "S4_FIRST_CAPITAL_CARRY"
S5, S6, S7, S8 = "S5_CORE_HL_MAINNET", "S6_SCALE_LADDER", "S7_INCUBATING_PROMOTE_ON_EVIDENCE", "S8_VENUE_EXPANSION"

# (stage_id, title, capital kind, unlock rule). The unlock rules restate the owner's rule and the manifest's own gates; they arm nothing.
STAGES: tuple[tuple[str, str, str, str], ...] = (
    (S1, "Zero collateral: HyperEVM atomic arb and keepers (Tokyo)", "GAS_ONLY",
     "Turn on first. Only the hot operator's gas is at risk. Needs the 24 h clean dry-run soak and the sealed launch lock 18/18, then "
     "the owner's arm flag."),
    (S2, "Zero collateral: Solana atomic arb and Jito (EU/US VPS)", "GAS_ONLY",
     "Turn on next, still gas only, once S1 runs clean. Each Solana bot needs its Lane B live path first."),
    (S3, "Zero collateral: Week-2 Sui and EVM keepers, hidden edges and watchdogs", "GAS_ONLY",
     "Gas only. Turn on one bot at a time once S1-S2 show realized profit after gas; each needs its Lane B live path."),
    (S4, "First capital: delta-neutral funding carry (Binance spot + HL perp)", "ACCOUNT_CAPITAL",
     "Fund the Day-1 pilot from S1-S3 realized profit, or the owner funds it directly. Needs the carry_exec Lane B promotion and "
     "the owner's signed ARMED record."),
    (S5, "Core HL mainnet book and HL-native launch-ready families", "ACCOUNT_CAPITAL",
     "Turn on once S4 is net positive over its pilot window: the owner types ARM MAINNET at the runbook cap. HL-native caps are "
     "per-ticket sub-limits inside the core pilot, not extra capital."),
    (S6, "Scale ladder", "LADDER_STEP", "Each step is earned by clean days on the step before it, then the owner raises cap_usd by name."),
    (S7, "Incubating: promote one at a time on live paper evidence", "ACCOUNT_CAPITAL",
     "Each promotes alone through the live-book gate (fresh evidence, net P&L > 0, bandit >= 1.00x, >= 2 closed trades or >= 50 USD "
     "funding) and then joins S5's book."),
    (S8, "Venue expansion: strategies without a rail yet", "NEW_VENUE",
     "Needs a new execution rail (a Lane B PR) and the owner's venue or jurisdiction decision; demo and tester only until then."),
)
STAGE_IDS = tuple(s[0] for s in STAGES)

PHASE_TO_STAGE = {"DAY_1_IMMEDIATE": S1, "WEEK_1_SOLANA": S2, "WEEK_2_EXPANSION": S3, "PASSIVE_WATCHDOG": S3}

# The positive out-of-sample max-profit strategies (max_profit_cherry_pick.json) and the rail each one would trade on. An id not listed
# here goes to S7 with "no rail mapped yet": a new strategy is never hidden and never placed on a rail it does not have.
MAX_PROFIT_RAILS: dict[str, tuple[str, str, str]] = {
    # strategy_id: (stage, status, rail in plain English)
    "SPOT_PERP_BASIS_CARRY_DN": (S4, "NEEDS_LANE_B_PROMOTION", "apex/carry_exec pair executor (Binance spot + HL perp), testnet-only build"),
    "FUNDING_CARRY_BINANCE_RANKED_FUSED": (S5, "TURNS_ON_WITH_CORE_PILOT", "the core HL mainnet book (stack_core carry sleeve)"),
    "XYZ_WEEKEND_GAP_FADE_FILTERED": (S5, "TURNS_ON_WITH_CORE_PILOT", "the core HL mainnet book (weekend-fade sleeve, Step 1 at 25 %)"),
    "GOLD_PAXG_TREND_CARRY": (S7, "INCUBATING", "the live-marked book's MACRO_GOLD_TREND family on HL (PAXG)"),
    "TOKEN_UNLOCK_CLIFF_SHORT_HEDGED": (S7, "NEEDS_PAPER_BOOK", "no live-marked family yet: HL perps, BTC/ETH hedged"),
    "CRYPTO_DONCHIAN_BREAKOUT_DAILY": (S7, "INCUBATING", "the live-marked book's MOMENTUM_BREAKOUT family on HL"),
    "BVOL_VRP_SHORT_STRADDLE_HEDGED": (S8, "NEEDS_VENUE_RAIL", "an options rail (no options execution in APEX yet)"),
    "MACRO_ETF_RISK_PARITY_TREND": (S8, "NEEDS_VENUE_RAIL", "an ETF rail (not tradable on Hyperliquid or Binance spot)"),
    "MACRO_ETF_DUAL_MOMENTUM_ROTATION": (S8, "NEEDS_VENUE_RAIL", "an ETF rail (not tradable on Hyperliquid or Binance spot)"),
}
POSITIVE_OOS_VERDICTS = ("STRONG_OOS_PASS", "POSITIVE_OOS_CANDIDATE")
SHARPE_BUG_THRESHOLD = Decimal("3")       # GROUND_TRUTH / AGENTS.md: "high Sharpe is a bug until proven"

# Family launch tiers and verdicts from the manifest's promotion gate (tomorrow_launch_orchestrator.classify_family_for_live_launch).
TIER_TO_STAGE = {"ZERO_COLLATERAL_ATOMIC": None, "CROSS_VENUE_DELTA_NEUTRAL": S4, "HL_NATIVE_ALPHA": None, "PREDICTION_INCUBATING": S8}
ZERO_COLLATERAL_FAMILY_STAGE = {"hyperevm": S1, "solana_dex": S2}

# Ledger performance verdicts that read as "not measured yet" on the Strategy page, with what finishing each one takes.
UNFINISHED_LEDGER_VERDICTS: dict[str, str] = {
    "AWAITING_EXTERNAL_VENUE_DATA": "Backtest once the venue's history is recorded (the row names the missing feed).",
    "LIVE_SCANNER_ACTIVE_NO_PAPER_PNL": "Book the scanner's signals into a paper ledger so it scores a P&L.",
    "SUBSYSTEM_STRUCTURAL_EDGE_ESTIMATE_ONLY": "Replace the structural estimate with a measured paper or replay result.",
    "MEASURED_MODEL_ONLY_NO_EDGE_CLAIMED": "Run the model as a strategy with costs to see if any edge survives.",
    "ARCHIVED_SHADOW_RUN_NO_PNL": "Re-run the archived shadow with P&L accounting, or leave it archived.",
    "UNINITIALIZED_NO_TELEMETRY_YET": "Start its telemetry job so it reports anything at all.",
}

# Wave 49 Capstone (v23.0.0): docs/APEX_COMPLETE_TRADE_PLAN.md Rungs 0-4, Profit Waterfall Priorities 1-4,
# and 11/11 Zero-Cap Bot Fleet gas-floor & Rust N-API kernel mapping (exact Decimal strings, zero floats).
ZERO_CAP_FLEET_11_SPEC: tuple[dict[str, Any], ...] = (
    {"bot_id": "mev_bot", "rung": "RUNG_0", "vps_profile": "tokyo-mev", "region": "ap-northeast-1",
     "chain": "hyperevm", "gas_symbol": "HYPE", "gas_floor_native": Decimal("0.50"), "gas_target_native": Decimal("1.00"),
     "napi_group": "core_13", "rollout_stage": S1},
    {"bot_id": "hypercore_evm_arb", "rung": "RUNG_0", "vps_profile": "tokyo-mev", "region": "ap-northeast-1",
     "chain": "hyperevm", "gas_symbol": "HYPE", "gas_floor_native": Decimal("0.50"), "gas_target_native": Decimal("1.00"),
     "napi_group": "fleet_kernels_1", "rollout_stage": S1},
    {"bot_id": "pga_gas_optimizer", "rung": "RUNG_0", "vps_profile": "tokyo-mev", "region": "ap-northeast-1",
     "chain": "hyperevm", "gas_symbol": "HYPE", "gas_floor_native": Decimal("0.50"), "gas_target_native": Decimal("1.00"),
     "napi_group": "fleet_kernels_1", "rollout_stage": S1},
    {"bot_id": "sui_mev_bot", "rung": "RUNG_1", "vps_profile": "tokyo-sui", "region": "ap-northeast-1",
     "chain": "sui", "gas_symbol": "SUI", "gas_floor_native": Decimal("2.00"), "gas_target_native": Decimal("4.00"),
     "napi_group": "core_13", "rollout_stage": S3},
    {"bot_id": "keepers_evm", "rung": "RUNG_1", "vps_profile": "tokyo-mev", "region": "ap-northeast-1",
     "chain": "evm", "gas_symbol": "ETH", "gas_floor_native": Decimal("0.05"), "gas_target_native": Decimal("0.10"),
     "napi_group": "fleet_kernels_1", "rollout_stage": S3},
    {"bot_id": "univ4_fluid_bot", "rung": "RUNG_1", "vps_profile": "tokyo-mev", "region": "ap-northeast-1",
     "chain": "evm", "gas_symbol": "ETH", "gas_floor_native": Decimal("0.05"), "gas_target_native": Decimal("0.10"),
     "napi_group": "core_13", "rollout_stage": S3},
    {"bot_id": "oracle_rebase_bot", "rung": "RUNG_1", "vps_profile": "tokyo-mev", "region": "ap-northeast-1",
     "chain": "evm", "gas_symbol": "ETH", "gas_floor_native": Decimal("0.05"), "gas_target_native": Decimal("0.10"),
     "napi_group": "fleet_kernels_1", "rollout_stage": S3},
    {"bot_id": "stablecoin_depeg_bot", "rung": "RUNG_1", "vps_profile": "tokyo-mev", "region": "ap-northeast-1",
     "chain": "evm", "gas_symbol": "ETH", "gas_floor_native": Decimal("0.05"), "gas_target_native": Decimal("0.10"),
     "napi_group": "core_13", "rollout_stage": S3},
    {"bot_id": "evm_hidden_edges_bot", "rung": "RUNG_1", "vps_profile": "tokyo-mev", "region": "ap-northeast-1",
     "chain": "evm", "gas_symbol": "ETH", "gas_floor_native": Decimal("0.05"), "gas_target_native": Decimal("0.10"),
     "napi_group": "fleet_kernels_1", "rollout_stage": S3},
    {"bot_id": "sol_jito_bot", "rung": "RUNG_3", "vps_profile": "eu-solana-meme", "region": "eu-central-1",
     "chain": "solana", "gas_symbol": "SOL", "gas_floor_native": Decimal("0.50"), "gas_target_native": Decimal("1.00"),
     "napi_group": "core_13", "rollout_stage": S2},
    {"bot_id": "meme_jito_bot", "rung": "RUNG_3", "vps_profile": "eu-solana-meme", "region": "eu-central-1",
     "chain": "solana", "gas_symbol": "SOL", "gas_floor_native": Decimal("0.50"), "gas_target_native": Decimal("1.00"),
     "napi_group": "core_13", "rollout_stage": S2},
)
ZERO_CAP_BOT_RUNG_BY_ID: dict[str, dict[str, Any]] = {b["bot_id"]: b for b in ZERO_CAP_FLEET_11_SPEC}

TRADE_PLAN_RUNGS_SPEC: tuple[dict[str, Any], ...] = (
    {
        "rung_id": "RUNG_0", "rung_index": 0, "title": "Rung 0 — $0 Collateral HyperEVM Foundation (Tokyo VPS)",
        "collateral_min_usd": Decimal("0.00"), "collateral_max_usd": Decimal("0.00"), "collateral_kind": "GAS_ONLY",
        "primary_region": "Tokyo (ap-northeast-1, profile tokyo-mev)",
        "bots_and_sleeves": ("mev_bot", "hypercore_evm_arb", "pga_gas_optimizer"),
        "linked_stages": (S1,),
        "entry_gate": "verify_launch_lock.mjs 18/18 PASS, HTTPS-only RPC audit, HYPE >= 0.50 gas floor (target 1.00), shadow parity green.",
        "risk_cap": "Atomic tx revert only (gas-only exposure); rolling revert gas breaker; never run v2.5 and v3 on the same nonce.",
    },
    {
        "rung_id": "RUNG_1", "rung_index": 1, "title": "Rung 1 — Multi-Chain Zero-Collateral Fleet (Tokyo VPS)",
        "collateral_min_usd": Decimal("0.00"), "collateral_max_usd": Decimal("0.00"), "collateral_kind": "GAS_ONLY",
        "primary_region": "Tokyo (ap-northeast-1, profiles tokyo-sui, tokyo-mev)",
        "bots_and_sleeves": ("sui_mev_bot", "keepers_evm", "univ4_fluid_bot", "oracle_rebase_bot", "stablecoin_depeg_bot", "evm_hidden_edges_bot"),
        "linked_stages": (S3,),
        "entry_gate": "11/11 bot soak report green, SUI >= 2.00 & ETH >= 0.05 gas floors, per-bot allowLive opt-in.",
        "risk_cap": "Atomic revert / zero principal at risk; isolated crash-loop quarantine (5 crashes in 5m).",
    },
    {
        "rung_id": "RUNG_2", "rung_index": 2, "title": "Rung 2 — Funded Hyperliquid Mainnet Pilot ($5k-$10k -> $30k, Tokyo VPS)",
        "collateral_min_usd": Decimal("5000.00"), "collateral_max_usd": Decimal("30000.00"), "collateral_kind": "FUNDED_PILOT",
        "primary_region": "Tokyo (ap-northeast-1, profile tokyo-hl-core)",
        "bots_and_sleeves": ("stack_core (trend_vt, frama_regime, fast_hull, asia_breakout)", "carry_sameday", "weekend_fade Step-1 (25% cap)"),
        "linked_stages": (S4, S5, S6),
        "entry_gate": "19/21 signed OMS switches ON, DR1-DR9 drills passed, HL_MAINNET_* in external mode-600 env file, owner arming.",
        "risk_cap": "Pilot cap $5,000-$30,000 (hard ceiling $250,000), max_day 3.00%, max_dd 10.00%, gross lev <= 2.00x, single coin <= 5.00%.",
    },
    {
        "rung_id": "RUNG_3", "rung_index": 3, "title": "Rung 3 — EU / US Solana Speed Stack (Shadow -> Gated Small Pilot)",
        "collateral_min_usd": Decimal("0.00"), "collateral_max_usd": Decimal("5000.00"), "collateral_kind": "SURPLUS_FUNDED_SHADOW_FIRST",
        "primary_region": "Frankfurt / Amsterdam / New York (eu-central-1, profile eu-solana-meme)",
        "bots_and_sleeves": ("sol_jito_bot", "meme_jito_bot (M1-M4, M7-M9 shadow-gated)"),
        "linked_stages": (S2,),
        "entry_gate": "Shadow proof + Rust apex-napi 13-kernel parity green + eval_meme_shield_bitmask & eval_jito_ev_lamports + SOL >= 0.50.",
        "risk_cap": "Strict per-bundle net EV > 0 lamports; Meme Shield 10-bit hard refusal; meme_jito_bot stays shadow-only until owner unlock.",
    },
    {
        "rung_id": "RUNG_4", "rung_index": 4, "title": "Rung 4 — Multi-Venue Institutional Expansion ($30k+ Funded)",
        "collateral_min_usd": Decimal("30000.00"), "collateral_max_usd": Decimal("250000.00"), "collateral_kind": "INSTITUTIONAL_MULTI_VENUE",
        "primary_region": "Multi-Region (Tokyo + EU/US + Commercial TLS Edge)",
        "bots_and_sleeves": ("carry_exec", "M5/M10 (post-shadow)", "Options O2/O4 + Deribit vol_premium", "R1-R3 box financing", "Weather/Physical I2", "MT5 DEMO_ONLY"),
        "linked_stages": (S7, S8),
        "entry_gate": "10-pillar DSR/PBO/purged walk-forward certification (benchmark_certifier.py), real-data evidence seal, explicit owner promotion.",
        "risk_cap": "Portfolio max_dd 10.00%, cross-venue reconciliation, Drift PERMANENTLY_BLOCKED, MT5 DEMO_ONLY, three-plane Intafaced isolation.",
    },
)

GAS_FLOOR_WATERFALL_TARGETS: tuple[dict[str, Any], ...] = (
    {"chain": "hyperevm", "symbol": "HYPE", "floor_native": Decimal("0.50"), "target_2x_native": Decimal("1.00"), "bots": ("mev_bot", "hypercore_evm_arb", "pga_gas_optimizer")},
    {"chain": "sui", "symbol": "SUI", "floor_native": Decimal("2.00"), "target_2x_native": Decimal("4.00"), "bots": ("sui_mev_bot",)},
    {"chain": "evm", "symbol": "ETH", "floor_native": Decimal("0.05"), "target_2x_native": Decimal("0.10"), "bots": ("keepers_evm", "evm_hidden_edges_bot", "univ4_fluid_bot", "oracle_rebase_bot", "stablecoin_depeg_bot")},
    {"chain": "solana", "symbol": "SOL", "floor_native": Decimal("0.50"), "target_2x_native": Decimal("1.00"), "bots": ("sol_jito_bot", "meme_jito_bot")},
)

PROFIT_WATERFALL_SPEC: tuple[dict[str, Any], ...] = (
    {"priority": 1, "id": "GAS_RESERVE_AUTO_TOP_UP", "label": "Gas Reserve Auto-Top-Up (Target 2.00x Watchdog Floor)",
     "allocation_pct": None, "rule": "First claim on Rung 0/1 atomic surplus: refill HYPE >= 1.00, SUI >= 4.00, ETH >= 0.10, SOL >= 1.00 before net distribution."},
    {"priority": 2, "id": "VPS_RPC_TAX_ESCROW", "label": "VPS Infrastructure, Private HTTPS RPC & Tax Escrow",
     "allocation_pct": Decimal("25.00"), "rule": "25.00% of net post-gas surplus funds dedicated Tokyo + EU VPS compute, private HTTPS RPCs, and tax escrow."},
    {"priority": 3, "id": "RUNG_2_HL_MAINNET_PILOT", "label": "Rung 2 Hyperliquid Mainnet Pilot Capitalization",
     "allocation_pct": Decimal("50.00"), "rule": "50.00% of net post-gas surplus seeds $5,000 -> $10,000 -> $30,000 HL pilot (requires DR1-DR9 + 14d clean pilot)."},
    {"priority": 4, "id": "RUNG_3_4_AND_COLD_TREASURY", "label": "Rung 3/4 Multi-Venue Margin & Cold-Storage Treasury",
     "allocation_pct": Decimal("25.00"), "rule": "25.00% of net post-gas surplus unlocks Rung 3/4 only after Rung 2 is funded & audited; excess swept to owner cold storage."},
)


def _build_trade_plan_and_waterfall(fleet_bots: Sequence[Mapping[str, Any]], *, disarmed: bool) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """Build exact-Decimal Rungs 0-4, Profit Waterfall Priorities 1-4, and 11/11 fleet coverage (zero floats)."""
    manifest_by_id = {str(b.get("bot_id") or ""): b for b in fleet_bots if isinstance(b, Mapping) and b.get("bot_id")}
    rungs_out: list[dict[str, Any]] = []
    for rg in TRADE_PLAN_RUNGS_SPEC:
        rungs_out.append({
            "rung_id": rg["rung_id"],
            "rung_index": rg["rung_index"],
            "title": rg["title"],
            "collateral_min_usd": _dstr(rg["collateral_min_usd"], 2),
            "collateral_max_usd": _dstr(rg["collateral_max_usd"], 2),
            "collateral_kind": rg["collateral_kind"],
            "primary_region": rg["primary_region"],
            "bots_and_sleeves": list(rg["bots_and_sleeves"]),
            "linked_stages": list(rg["linked_stages"]),
            "entry_gate": rg["entry_gate"],
            "risk_cap": rg["risk_cap"],
            "status": "READY_FIRST_DISARMED" if (rg["rung_index"] == 0 and disarmed) else ("DISARMED_LOCKED" if disarmed else "CHECK_LIVE_LEDGER"),
        })

    surplus_pct_total = sum((p["allocation_pct"] for p in PROFIT_WATERFALL_SPEC if p["allocation_pct"] is not None), Decimal("0"))
    waterfall_out = {
        "source_doc": "docs/APEX_COMPLETE_TRADE_PLAN.md",
        "accounting_mode": "EXACT_DECIMAL_ZERO_FLOAT",
        "realized_net_surplus_usd": "0.00" if disarmed else None,
        "net_surplus_allocation_sum_pct": _dstr(surplus_pct_total, 2),
        "priorities": [
            {
                "priority": p["priority"],
                "id": p["id"],
                "label": p["label"],
                "allocation_pct": _dstr(p["allocation_pct"], 2) if p["allocation_pct"] is not None else None,
                "rule": p["rule"],
            }
            for p in PROFIT_WATERFALL_SPEC
        ],
        "gas_floor_targets": [
            {
                "chain": g["chain"],
                "symbol": g["symbol"],
                "floor_native": _dstr(g["floor_native"], 2),
                "target_2x_native": _dstr(g["target_2x_native"], 2),
                "bots": list(g["bots"]),
            }
            for g in GAS_FLOOR_WATERFALL_TARGETS
        ],
        "saas_mrr_plane_isolated": True,
    }

    fleet_rows: list[dict[str, Any]] = []
    matched = 0
    for spec in ZERO_CAP_FLEET_11_SPEC:
        bid = spec["bot_id"]
        mb = manifest_by_id.get(bid)
        in_manifest = mb is not None
        if in_manifest:
            matched += 1
        fleet_rows.append({
            "bot_id": bid,
            "rung": spec["rung"],
            "vps_profile": spec["vps_profile"],
            "region": spec["region"],
            "chain": spec["chain"],
            "gas_symbol": spec["gas_symbol"],
            "gas_floor_native": _dstr(spec["gas_floor_native"], 2),
            "gas_target_native": _dstr(spec["gas_target_native"], 2),
            "napi_group": spec["napi_group"],
            "rollout_stage": spec["rollout_stage"],
            "present_in_manifest": in_manifest,
            "default_armed_all_zero": bool(mb.get("default_armed_all_zero", True)) if in_manifest else True,
        })
    fleet_summary = {
        "total_bots": len(ZERO_CAP_FLEET_11_SPEC),
        "manifest_bots_matched": matched,
        "core_13_napi_bots": sum(1 for b in ZERO_CAP_FLEET_11_SPEC if b["napi_group"] == "core_13"),
        "fleet_kernels_1_napi_bots": sum(1 for b in ZERO_CAP_FLEET_11_SPEC if b["napi_group"] == "fleet_kernels_1"),
        "all_disarmed_default": all(r["default_armed_all_zero"] for r in fleet_rows),
        "bots": fleet_rows,
    }
    return rungs_out, waterfall_out, fleet_summary


# ------------------------------------------------------------------------------------------------ small strict helpers
def _dec(v: Any) -> Optional[Decimal]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        d = Decimal(str(v).strip())
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def _dstr(v: Any, places: Optional[int] = None) -> Optional[str]:
    d = _dec(v)
    if d is None:
        return None
    if places is not None:
        d = d.quantize(Decimal(1).scaleb(-places))
    return format(d, "f")


def _txt(v: Any, n: int = 240) -> str:
    s = " ".join(str(v).split()) if v is not None else ""
    return s[:n]


def _words(v: Any, n: int = 120) -> str:
    return _txt(v, n).replace("_", " ").lower()


# ------------------------------------------------------------------------------------------------ rows
def _bot_row(b: Mapping[str, Any]) -> dict[str, Any]:
    path = str(b.get("live_path_in_this_build") or "")
    unfinished: list[str] = []
    if path.startswith("SEALED_KIT_OWNER_ARMABLE"):
        status, nxt = "READY_TO_ARM_AFTER_SOAK", "Run the 24 h clean dry-run soak, then the owner sets the arm flag."
        unfinished += ["24 h clean dry-run soak", "owner arm flag (default 0)"]
    elif path.startswith("ADVISORY_READ_ONLY"):
        status, nxt = "ADVISORY_ONLY", "Nothing to arm: it calibrates the other bots' gas bids."
    else:
        status, nxt = "NEEDS_LANE_B_PROMOTION", "Lane B PR that gives the bot its live path, then the dry-run soak."
        unfinished.append("no live path in this build: the bot refuses arming")
    tel = b.get("telemetry_state") if isinstance(b.get("telemetry_state"), Mapping) else {}
    for feed, st in sorted(tel.items()):
        if str(st) != "FRESH":
            unfinished.append(f"telemetry {_words(feed, 40)}: {_words(st, 40)}")
    if b.get("default_armed_all_zero") is not True:
        unfinished.append("an arm flag is not 0 by default")
    gas = b.get("gas") if isinstance(b.get("gas"), Mapping) else {}
    floor = _dstr(gas.get("operator_floor_native"))
    sym = _txt(gas.get("native_symbol"), 10)
    return {"kind": "ZERO_COLLATERAL_BOT", "id": _txt(b.get("bot_id"), 48), "name": _txt(b.get("label"), 90),
            "venue": _txt(b.get("chain"), 48), "capital_usd": None,
            "capital_note": f"gas only: operator floor {floor} {sym}" if floor and sym and sym != "NONE" else "gas only",
            "status": status, "evidence": {"source": "tomorrow_launch_manifest zero_collateral_launch_fleet"},
            "unfinished": unfinished[:4], "next_step": nxt,
            "families": [_txt(f, 48) for f in (b.get("serves_families") or []) if isinstance(f, str)][:4]}


def _family_row(f: Mapping[str, Any], gate: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    verdict = str(f.get("promotion_verdict") or "")
    if verdict == "AUTO_BLOCKED_BLEEDER":
        return None                                             # a bleeder is never on a max-profit ladder; it is counted
    armable = f.get("rail_live_armable_in_this_build") is True or f.get("owner_armable_after_soak") is True
    unfinished: list[str] = []
    if verdict.startswith("LAUNCH_READY"):
        status = "READY_TO_ARM" if armable else "NEEDS_LANE_B_PROMOTION"
        if not armable:
            unfinished.append(f"rail {_txt(f.get('live_execution_rail'), 60) or 'not named'} is not live-armable in this build")
        nxt = "Owner arms it on its rail at the Day-1 cap." if armable else "Lane B promotion of its rail, then the owner's arm step."
    else:
        status = "INCUBATING"
        reason = f.get("pinned_incubating_reason") or f.get("promotion_reason")
        if reason:
            unfinished.append(_words(reason, 140))
        unfinished.append("promotion gate: " + _txt(gate.get("launch_ready_requires"), 170) if gate.get("launch_ready_requires")
                          else "promotion gate not reported")
        nxt = "Keep it on the live-marked paper book until the gate passes."
    for u in (f.get("required_owner_unblocks") or [])[:2]:
        if isinstance(u, str) and u.strip():
            unfinished.append(_txt(u, 140))
    m = f.get("live_paper_metrics") if isinstance(f.get("live_paper_metrics"), Mapping) else {}
    return {"kind": "FAMILY", "id": _txt(f.get("family_id"), 48), "name": _words(f.get("family_id"), 60),
            "venue": _txt(f.get("venue"), 48), "capital_usd": _dstr(f.get("day1_risk_cap_usd"), 2),
            "capital_note": _words(f.get("collateral_model"), 40), "status": status,
            "evidence": {"source": "tomorrow_launch_manifest twenty_family_launch_book", "verdict": verdict or None,
                         "paper_net_pnl_usd": _dstr(m.get("net_pnl_usd"), 2), "paper_closed_trades": _dstr(m.get("closed_count")),
                         "bandit_scale": _dstr(m.get("bandit_scale")), "evidence_state": _txt(m.get("evidence_state"), 24) or None},
            "unfinished": unfinished[:4], "next_step": nxt}


def _family_stage(f: Mapping[str, Any]) -> str:
    tier = str(f.get("launch_tier") or "")
    if tier == "ZERO_COLLATERAL_ATOMIC":
        return ZERO_COLLATERAL_FAMILY_STAGE.get(str(f.get("venue") or "").split(" ")[0], S2)
    if tier in TIER_TO_STAGE and TIER_TO_STAGE[tier]:
        return TIER_TO_STAGE[tier]
    return S5 if str(f.get("promotion_verdict") or "").startswith("LAUNCH_READY") else S7


def _max_profit_row(s: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    sid = _txt(s.get("strategy_id"), 64)
    stage, status, rail = MAX_PROFIT_RAILS.get(sid, (S7, "NEEDS_PAPER_BOOK", "no rail mapped yet"))
    oos = _dec(s.get("oos_sharpe"))
    unfinished: list[str] = []
    if status == "NEEDS_LANE_B_PROMOTION":
        unfinished.append("its rail is a testnet-only build: Lane B promotion first")
    elif status == "NEEDS_PAPER_BOOK":
        unfinished.append("no live-marked paper family trades it yet")
    elif status == "NEEDS_VENUE_RAIL":
        unfinished.append(f"needs {rail}")
    elif status == "INCUBATING":
        unfinished.append("incubating on the live-marked paper book")
    if oos is not None and oos > SHARPE_BUG_THRESHOLD:
        unfinished.append(f"out-of-sample Sharpe {format(oos.quantize(Decimal('0.01')), 'f')} is above 3: prove it is not a bug before "
                          "sizing it (live slippage, borrow and legging are not in the backtest)")
    nxt = {"NEEDS_LANE_B_PROMOTION": "Promote its rail (Lane B), then a Day-1 pilot from S1-S3 profit.",
           "TURNS_ON_WITH_CORE_PILOT": "Already a sleeve of the core book: it goes live when S5 is armed.",
           "INCUBATING": "Let its live-marked family earn the promotion gate.",
           "NEEDS_PAPER_BOOK": "Add it to the live-marked paper book as a family, then the promotion gate.",
           "NEEDS_VENUE_RAIL": "Owner venue decision, then a Lane B rail; demo or tester only until then."}[status]
    return stage, {"kind": "MAX_PROFIT_STRATEGY", "id": sid, "name": _txt(s.get("name"), 90), "venue": rail,
                   "capital_usd": None, "capital_note": f"vertical {_words(s.get('vertical'), 30)}", "status": status,
                   "evidence": {"source": "max_profit_cherry_pick (strictly causal walk-forward)", "verdict": _txt(s.get("verdict"), 40),
                                "oos_rank": _dstr(s.get("rank")), "oos_sharpe": _dstr(s.get("oos_sharpe"), 2),
                                "cagr_pct": _dstr(s.get("cagr_pct"), 2), "max_dd_pct": _dstr(s.get("max_dd_pct"), 2),
                                "dsr": _dstr(s.get("dsr"), 3), "pbo": _dstr(s.get("pbo"), 3),
                                "in_current_basket": s.get("currently_selected_latest_fold") is True},
                   "unfinished": unfinished[:4], "next_step": nxt}


def _capital_rows(core: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    out = []
    armed = core.get("mainnet_armed_file_present") is True
    for i, step in enumerate(core.get("capital_ladder") or []):
        if not isinstance(step, Mapping):
            continue
        name = _txt(step.get("step"), 24)
        stage = S5 if i == 0 else S6
        out.append((stage, {
            "kind": "CAPITAL_STEP", "id": f"HL_MAINNET_{name}", "name": f"HL mainnet core book: {_words(name, 24)} step",
            "venue": "hyperliquid (unified account, stack_core)", "capital_usd": _dstr(step.get("cap_usd"), 2), "capital_note": "account cap",
            "status": "ARMED" if armed and i == 0 else "LOCKED_UNTIL_EARNED",
            "evidence": {"source": "tomorrow_launch_manifest core_funded_mainnet_track"},
            "unfinished": [] if armed and i == 0 else [_txt(step.get("earn_it_with"), 180)],
            "next_step": "Owner types the arm phrase at this cap." if i == 0 else "Earn it on the step before, then raise cap_usd by name."}))
    return out


# ------------------------------------------------------------------------------------------------ the ladder
def build_turn_on_ladder(manifest: Mapping[str, Any], cherry: Optional[Mapping[str, Any]] = None,
                         ledger: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """The ordered ladder from already verified artifacts (pure: no I/O). cherry and ledger are optional evidence."""
    fleet = manifest.get("zero_collateral_launch_fleet") if isinstance(manifest.get("zero_collateral_launch_fleet"), Mapping) else {}
    book = manifest.get("twenty_family_launch_book") if isinstance(manifest.get("twenty_family_launch_book"), Mapping) else {}
    core = manifest.get("core_funded_mainnet_track") if isinstance(manifest.get("core_funded_mainnet_track"), Mapping) else {}
    summ = manifest.get("summary") if isinstance(manifest.get("summary"), Mapping) else {}
    gate = book.get("promotion_gate") if isinstance(book.get("promotion_gate"), Mapping) else {}
    placed: dict[str, list[dict[str, Any]]] = {s: [] for s in STAGE_IDS}

    for b in fleet.get("bots") or []:
        if isinstance(b, Mapping):
            placed[PHASE_TO_STAGE.get(str(b.get("rollout_phase") or ""), S3)].append(_bot_row(b))
    bleeders = 0
    for f in book.get("families") or []:
        if not isinstance(f, Mapping):
            continue
        row = _family_row(f, gate)
        if row is None:
            bleeders += 1
            continue
        placed[_family_stage(f)].append(row)
    for stage, row in _capital_rows(core):
        placed[stage].append(row)

    strategies = (cherry or {}).get("individual_strategies") if isinstance((cherry or {}).get("individual_strategies"), list) else []
    positive = [s for s in strategies if isinstance(s, Mapping) and s.get("verdict") in POSITIVE_OOS_VERDICTS]
    for s in sorted(positive, key=lambda s: (_dec(s.get("rank")) or Decimal(999))):
        stage, row = _max_profit_row(s)
        placed[stage].append(row)

    status_rank = {"ARMED": 0, "READY_TO_ARM_AFTER_SOAK": 1, "READY_TO_ARM": 1, "TURNS_ON_WITH_CORE_PILOT": 2, "ADVISORY_ONLY": 3,
                   "NEEDS_LANE_B_PROMOTION": 4, "LOCKED_UNTIL_EARNED": 5, "INCUBATING": 6, "NEEDS_PAPER_BOOK": 7, "NEEDS_VENUE_RAIL": 8}
    stages, order = [], 0
    disarmed = summ.get("all_live_paths_currently_disarmed") is True
    for i, (sid, title, kind, rule) in enumerate(STAGES):
        # within a stage: readiness first, then the strongest evidence (paper P&L for a family, out-of-sample rank for a strategy)
        rows = sorted(placed[sid], key=lambda r: (status_rank.get(r["status"], 9),
                                                    -(_dec((r["evidence"] or {}).get("paper_net_pnl_usd")) or Decimal(0)),
                                                    _dec((r["evidence"] or {}).get("oos_rank")) or Decimal(999), r["id"]))
        for r in rows:
            order += 1
            r["order"] = order
        counts: dict[str, int] = {}
        for r in rows:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        live = any(r["status"] == "ARMED" for r in rows)
        stages.append({"stage_id": sid, "position": i + 1, "title": title, "capital_kind": kind, "unlock_rule": rule,
                       "state": "LIVE" if live else ("FIRST_TO_TURN_ON" if i == 0 else
                                                     ("GAS_ONLY_NEXT" if kind == "GAS_ONLY" else "LOCKED_UNTIL_EARLIER_STAGES_PROFIT")),
                       "status_counts": dict(sorted(counts.items())), "rows": rows})

    rows_all = [r for st in stages for r in st["rows"]]
    by_status: dict[str, int] = {}
    for r in rows_all:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    led_counts = ((ledger or {}).get("summary") or {}).get("by_performance_verdict") if isinstance((ledger or {}).get("summary"), Mapping) else None
    unmeasured = []
    if isinstance(led_counts, Mapping):
        for v, how in UNFINISHED_LEDGER_VERDICTS.items():
            n = _dec(led_counts.get(v))
            if n is not None and n > 0:
                unmeasured.append({"verdict": v, "rows": format(n, "f"), "plain": _words(v, 60), "to_finish": how})
    failing = [s for s in strategies if isinstance(s, Mapping) and s.get("verdict") not in POSITIVE_OOS_VERDICTS]
    rungs_out, waterfall_out, fleet_11 = _build_trade_plan_and_waterfall(fleet.get("bots") or [], disarmed=disarmed)
    return {
        "schema": SCHEMA, "execution_mode": EXECUTION_MODE, "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE,
        "available": True, "owner_rule": "Zero-collateral engines first (gas only); each capital stage turns on only once the stages "
                                          "before it make realized profit. Nothing here arms anything.",
        "realized_live_profit_usd": "0.00" if disarmed else None,
        "realized_live_profit_note": ("Nothing is armed (state/mainnet/ARMED absent, every bot arm flag 0): realized live profit is 0 and "
                                      "every capital stage stays locked." if disarmed else
                                      "A live path is armed: read the realized profit from the live ledger, not from this ladder."),
        "current_stage": next((st["stage_id"] for st in stages if st["state"] != "LIVE"), None),
        "stages": stages,
        "complete_trade_plan_rungs": rungs_out,
        "profit_waterfall": waterfall_out,
        "zero_cap_fleet_11_bots": fleet_11,
        "summary": {"rows": len(rows_all), "by_status": dict(sorted(by_status.items())), "stage_count": len(stages),
                    "trade_plan_rung_count": len(rungs_out), "zero_cap_bots_total": fleet_11["total_bots"],
                    "positive_oos_max_profit_strategies": len(positive), "failing_oos_strategies_not_placed": len(failing),
                    "auto_blocked_bleeders_not_placed": bleeders, "ready_now": by_status.get("READY_TO_ARM_AFTER_SOAK", 0)
                    + by_status.get("READY_TO_ARM", 0)},
        "unmeasured_strategy_rows": unmeasured,
        "sources": {"tomorrow_launch_manifest": {"verified": True, "snapshot_sha256": _txt(manifest.get("snapshot_sha256"), 64)},
                    "max_profit_cherry_pick": {"verified": cherry is not None,
                                               "snapshot_sha256": _txt((cherry or {}).get("snapshot_sha256"), 64) or None},
                    "strategy_performance_ledger": {"verified": ledger is not None,
                                                    "snapshot_sha256": _txt((ledger or {}).get("snapshot_sha256"), 64) or None}},
    }


def _read_json(p: Path) -> Optional[Any]:
    try:
        if not p.is_file() or p.is_symlink() or p.stat().st_size > MAX_SOURCE_BYTES:
            return None
        return json.loads(p.read_text(encoding="utf-8"), parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return None


def load_turn_on_ladder(base: Path | str) -> dict[str, Any]:
    """The ladder from <base>/state, each artifact verified by its own module. Fail closed: no verified manifest, no ladder."""
    st = Path(base) / "state"
    mp = st / "tomorrow_launch_manifest.json"
    if not mp.is_file():
        return {"schema": SCHEMA, "available": False, "live_order_capable": False, "status": "not_built",
                "note": "Not built yet: the refresh's Stage 51 writes state/tomorrow_launch_manifest.json, which this order is read from."}
    from apex.tomorrow_launch_orchestrator import verify_tomorrow_launch_manifest
    man = _read_json(mp)
    if not isinstance(man, dict) or not verify_tomorrow_launch_manifest(man):
        return {"schema": SCHEMA, "available": False, "live_order_capable": False, "status": "manifest_not_verified",
                "note": "The launch manifest on disk does not verify (unreadable, tampered or a foreign build): nothing is shown from it."}
    cherry = _read_json(st / "max_profit_cherry_pick.json")
    if isinstance(cherry, dict):
        from apex.max_profit_cherry_pick_allocator import verify_snapshot_sha256
        cherry = cherry if verify_snapshot_sha256(cherry) else None
    else:
        cherry = None
    ledger = _read_json(st / "strategy_performance_ledger.json")
    if isinstance(ledger, dict):
        from apex.strategy_performance_ledger import verify_ledger_snapshot
        ledger = ledger if verify_ledger_snapshot(ledger) else None
    else:
        ledger = None
    return build_turn_on_ladder(man, cherry, ledger)


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m apex.max_profit_turn_on_ladder", description=__doc__.split("\n")[0])
    ap.add_argument("--root", default=".", help="repository root holding state/")
    a = ap.parse_args(argv)
    lad = load_turn_on_ladder(a.root)
    print(json.dumps(lad, indent=2, sort_keys=True))
    return 0 if lad.get("available") else 2


if __name__ == "__main__":
    raise SystemExit(main())
