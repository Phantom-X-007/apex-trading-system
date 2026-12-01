"""APEX Wave 46-A — Tomorrow Real-Money & Zero-Collateral Launch Orchestrator (Pure Lane A, read-only).

One sealed, deterministic launch manifest (`SCHEMA = "apex.tomorrow_launch_manifest.v1"`) that organizes every
zero-collateral bot and every live-marked execution-book family for the owner's go-live, without arming anything:

  1. `zero_collateral_launch_fleet`   the 11 standalone bots of `deploy/fleet_supervisor.mjs`, grouped by VPS host
                                      (TOKYO_VPS_1: 9 EVM / Sui / HyperCore bots, EU_US_VPS_2: the 2 Solana bots), the sealed
                                      `mev_bot/launch_lock.json` audit, default arm flags, env var NAMES, gas floors, rollout
                                      phase, the exact `APEX_FLEET_ONLY=...` supervisor commands and the kill-switch wiring.
  2. `twenty_family_launch_book`      one record for EVERY family the live-marked book can trade
                                      (`apex/fund/live_edge_paper_trader.py` + `apex/fund/multi_venue_router.py`): active
                                      families from `state/paper/live_edge_book/book_state.json` AND idle families, each run
                                      through the deterministic promotion gate `classify_family_for_live_launch`.
                                      Honest count: the book's "20-Family" label predates the Shizu D1 pair; the source
                                      defines 22 tradable families (+1 router-only MT5 gold sleeve, routed to section 4).
  3. `core_funded_mainnet_track`      Track 2 HL mainnet ($30k -> $60k -> $100k): `state/tuesday_golive.json` (seal
                                      re-verified), the 21 OMS switches (AST only, 12 DR-required), runner alignment,
                                      weekend-fade Step 1, carry_sameday and the ARM MAINNET owner checklist.
  4. `multi_venue_and_demo_expansion` MT5 demo EA (demo/tester only), Deribit R1/R2 + cat-bond, Polymarket/Kalshi weather.
  5. `launch_sequence_checklist` + `summary`, sealed by `snapshot_sha256` (`verify_tomorrow_launch_manifest`).

Safety & Lane A invariants:
  - `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`, `LIVE_ORDER_CAPABLE = False`; zero `apex.live` imports (Lane B files such as
    `apex/live/oms_switches.py`, `apex/live/mainnet.py` and `apex/carry_exec/gate.py` are read as source text via `ast`).
  - Never reads, stores or prints a secret value: env vars appear by NAME only; presence is checked on the host by
    `deploy/tomorrow_golive_launch.mjs`, never here. Never writes under `state/mainnet`. Sends nothing.
  - Exact `Decimal` strings for every money / metric field (no floats anywhere in the manifest), NaN/Inf rejected,
    duplicate JSON keys rejected, no `0x` addresses and no OS host paths in the sealed snapshot.
  - Fail closed: a missing, stale, future-dated, tampered or malformed book never promotes a family.

CLI:
  python -m apex.tomorrow_launch_orchestrator --json
  python -m apex.tomorrow_launch_orchestrator --json --state-dir <dir holding paper/, tuesday_golive.json, ...>
  python -m apex.tomorrow_launch_orchestrator --out state/tomorrow_launch_manifest.json
"""
from __future__ import annotations

import argparse
import ast
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any

from apex.telegram_killswitch_bot import MANAGED_HALT_TARGETS, ZERO_CAP_BOTS as TELEGRAM_MANAGED_BOTS
from apex.tuesday_golive_preflight import audit_oms_switches_ast, verify_tuesday_golive_snapshot
from apex.zero_cap_fleet_ops import LAUNCH_LOCK_BYTECODE_SHA256, audit_launch_lock

# ---------------------------------------------------------------------------------------------------------------------
# Lane A invariants & enums
# ---------------------------------------------------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.tomorrow_launch_manifest.v1"
ENGINE_VERSION: str = "46.0.0"

TIER_ZERO_COLLATERAL_ATOMIC = "ZERO_COLLATERAL_ATOMIC"
TIER_CROSS_VENUE_DELTA_NEUTRAL = "CROSS_VENUE_DELTA_NEUTRAL"
TIER_HL_NATIVE_ALPHA = "HL_NATIVE_ALPHA"
TIER_PREDICTION_INCUBATING = "PREDICTION_INCUBATING"
VALID_TIERS = frozenset({TIER_ZERO_COLLATERAL_ATOMIC, TIER_CROSS_VENUE_DELTA_NEUTRAL, TIER_HL_NATIVE_ALPHA,
                         TIER_PREDICTION_INCUBATING})

VERDICT_READY_ZERO_COLLATERAL = "LAUNCH_READY_ZERO_COLLATERAL"
VERDICT_READY_ON_ACCOUNT = "LAUNCH_READY_ON_ACCOUNT"
VERDICT_INCUBATING = "INCUBATING_SHADOW_ONLY"
VERDICT_BLOCKED = "AUTO_BLOCKED_BLEEDER"
VALID_VERDICTS = (VERDICT_READY_ZERO_COLLATERAL, VERDICT_READY_ON_ACCOUNT, VERDICT_INCUBATING, VERDICT_BLOCKED)
LAUNCH_READY_VERDICTS = frozenset({VERDICT_READY_ZERO_COLLATERAL, VERDICT_READY_ON_ACCOUNT})

COLLATERAL_FLASHLOAN = "ZERO_COLLATERAL_FLASHLOAN"
COLLATERAL_MICRO_GAS = "MICRO_GAS_AND_CAP"
COLLATERAL_SPLIT_VENUE = "SPLIT_VENUE_MARGIN"
COLLATERAL_HL_UNIFIED = "HL_UNIFIED_MARGIN"
VALID_COLLATERAL_MODELS = frozenset({COLLATERAL_FLASHLOAN, COLLATERAL_MICRO_GAS, COLLATERAL_SPLIT_VENUE,
                                     COLLATERAL_HL_UNIFIED})
ZERO_COLLATERAL_MODELS = frozenset({COLLATERAL_FLASHLOAN, COLLATERAL_MICRO_GAS})

EVIDENCE_LIVE = "LIVE_BOOK"
EVIDENCE_ABSENT = "OFFLINE_FIXTURE_OR_NOT_RUN"
EVIDENCE_STALE = "STALE"
EVIDENCE_FUTURE = "FUTURE_DATED"
EVIDENCE_INVALID = "INVALID"

# Gate thresholds: the same bleeder rule the book's own bandit uses (<= -$200 net -> 0.00x).
BLEEDER_NET_PNL_USD = Decimal("-200")
MIN_CLOSED_FOR_PROMOTION = 2
MIN_FUNDING_FOR_PROMOTION_USD = Decimal("50")
BOOK_MAX_AGE_MS = 6 * 3_600_000
TELEMETRY_MAX_AGE_MS = 6 * 3_600_000
FUTURE_TOLERANCE_MS = 5 * 60_000

# A family observed bleeding to 0.00x stays blocked here even when a later book (or a clean CI checkout) shows no data:
# re-entry is an owner-reviewed re-registration, never an automatic promotion.
STICKY_BLEEDER_BLOCKLIST: Mapping[str, str] = {
    "LIQUIDATION_REBOUND": "Observed -222.78 USD net / 0.00x bandit (THROTTLED_BLEEDER) in the 2026-12-01 live-edge book",
}
# Unverified sleeves that this orchestrator never promotes, whatever their paper P&L.
PINNED_INCUBATING: Mapping[str, str] = {
    "POLYMARKET_EVENT_ALPHA": "No registered trial and no live rail; venue access is an owner jurisdiction decision",
    "HL_EXTREME_FUNDING_CARRY": "Negative live paper P&L at a throttled 0.40x bandit; unhedged single-leg carry",
}

PILOT_CAP_USD = Decimal("30000.00")           # docs/TUESDAY_GO_LIVE_RUNBOOK.md 2.3, ARM MAINNET $30,000
XARB_DAY1_PILOT_USD = Decimal("5000.00")
XARB_DAY1_CEILING_USD = Decimal("30000.00")
HYPEREVM_DAY1_HOT_FLOAT_USD = Decimal("100.00")  # DR1: active hot operator balance <= $100 on Day 1
SOLANA_DAY1_HOT_FLOAT_USD = Decimal("50.00")     # ~0.5 SOL searcher float, owner-set
MEME_DAY1_STAKE_USD = Decimal("15.00")           # MEME_JITO_STAKE_LAMPORTS=200000000 (0.2 SOL), owner-set
EXPECTED_LOCKED_FILE_COUNT = 18

Q2 = Decimal("0.01")
_ZERO = Decimal("0")
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MAX_JSON_BYTES = 16 * 1024 * 1024
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
_FAMILY_ID_RE = re.compile(r"^[A-Z0-9_]{1,64}$")
_RUNNER_RE = re.compile(r"^[a-z0-9_]{1,40}$")
_ETH_ADDR_RE = re.compile(r"(?<![0-9a-fA-F])0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")
_HOST_PATH_RES = (
    re.compile(r"(?<![A-Za-z])[A-Za-z]:[\\/]"),
    re.compile(r"\\\\[A-Za-z0-9]"),
    re.compile(r"(?:^|[\s\"'(=])/(?:Users|home|root|tmp|var|etc|opt|mnt|private)/"),
)
_ENV_ARMED_LINE = re.compile(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]*ARMED)\s*=\s*(.*?)\s*$")
_SUPERVISOR_SPEC_RE = re.compile(r'botSpec\(\{\s*id:\s*"([a-z0-9_]+)"(.*?)\}\),?\s*$', re.MULTILINE)


# ---------------------------------------------------------------------------------------------------------------------
# Registries
# ---------------------------------------------------------------------------------------------------------------------
HL_RAIL = "apex/live/hl_core_exec.py + apex/live/stack_exec.py"
HL_RAIL_STATUS = "STACK_OMNI_TESTNET_PAPER_ONLY_NOT_IN_MAINNET_RUNNERS"

_HL_NATIVE_UNBLOCKS = (
    # The 12 DR-required OMS switches are ON since the owner's signed launch posture of 2026-12-01 (PR #424): no longer an unblock. The
    # T6 go/no-go and core_funded_mainnet_track.oms_switches still check them on every build.
    "exch_stops=true, 24h clean testnet soak, fresh dry run (< 24h) and DR1-DR8 PASS",
    "Lane B PR routing live-edge book families into a MAINNET_RUNNERS runner (stack_omni is testnet/paper only)",
    "Owner types ARM MAINNET $30,000 in the app (state/mainnet/ARMED ships absent)",
)
_XARB_UNBLOCKS = (
    "Binance (or Bybit) production account + API key, withdrawals disabled (env names APEX_BN_API_KEY / APEX_BN_API_SECRET)",
    "Hyperliquid pair agent key on the APEX unified-mode account (env name APEX_PAIR_HL_AGENT_KEY)",
    "Lane B PR promoting apex/carry_exec to production (gate.LIVE_ORDER_CAPABLE is False: testnet-only build)",
    "Owner ARMED record with cap_usdc / pair_cap_usdc (production hard cap 100000; Day-1 pilot 5000)",
    "Tokyo VPS host for the pair executor",
)
_MEV_UNBLOCKS = (
    "Tokyo VPS + private HyperEVM RPC (APEX_HYPEREVM_RPC_URLS; keep APEX_HYPEREVM_INDEX_RPC_URL separate)",
    "Separate hot deployer (0.05-0.10 HYPE) and hot operator (1.5-2.0 HYPE; <= $100 active on Day 1)",
    "Deploy ApexAtomicFlashExecutor through the sealed mev_bot deploy flow (owner sets APEX_DEPLOY_ARMED=1 once)",
    "24h clean dry-run soak, then the owner sets APEX_MEV_LIVE_ARMED=1",
)
_SOL_UNBLOCKS = (
    "EU/US VPS #2 (Frankfurt / Amsterdam / New York)",
    "Private Solana RPC (SOL_RPC_PRIMARY_URL, SOL_RPC_FALLBACK_URL) + JITO_BLOCK_ENGINE_URL",
    "Dedicated searcher wallet (~0.5 SOL)",
    "Lane B promotion PR: sol_jito_bot refuses SOL_JITO_LIVE_ARMED != 0 in this build (read-only scanner)",
)
_MEME_UNBLOCKS = (
    "EU/US VPS #2 (Frankfurt / Amsterdam / New York) + MEME_JITO_RPC_URLS",
    "Realized (closed) positive evidence: the book holds open, unrealized meme legs only",
    "Lane B promotion PR: meme_jito_bot is shadow-only and refuses MEME_JITO_LIVE_ARMED != 0",
)
_POLY_UNBLOCKS = (
    "Owner jurisdiction decision (Polymarket country limits; Kalshi needs a US entity)",
    "Polygon USDC account + CLOB API key",
    "Registered trial with positive realized evidence (pinned incubating today)",
    "A live execution rail (none exists in the repo)",
)

_EXTRACTION = {
    "DIRECTIONAL": {
        "partial_harvest": "50% at +220bp when notional >= 2000 USD",
        "trail": "Chandelier: peak >= +150bp, exit on a 45bp giveback",
        "breakeven_lock": "peak >= +75bp, exit at <= +15bp",
        "cash_vault_sweep_pct": "30",
        "source": "apex/fund/live_edge_paper_trader.py",
    },
    "HEDGED": {
        "partial_harvest": "NONE (hedged legs skip partial harvest and the Chandelier trail)",
        "trail": "NONE",
        "breakeven_lock": "NONE",
        "exit_rules": "funding spread converged below 5%/yr after 1h, or the 150bp basis stop; otherwise the 300bp hard stop",
        "cash_vault_sweep_pct": "30",
        "source": "apex/fund/live_edge_paper_trader.py",
    },
    "ATOMIC": {
        "partial_harvest": "N/A (same-block atomic settle; an unprofitable path reverts)",
        "trail": "N/A",
        "breakeven_lock": "N/A",
        "on_chain_sweep": "profit leaves the executor in the same transaction (mev_bot executor sweeps to the cold treasury)",
        "cash_vault_sweep_pct": "30",
        "source": "apex/fund/live_edge_paper_trader.py + contracts/ApexAtomicFlashExecutor.sol",
    },
}


def _family(fid, tier, collateral, rail, rail_status, armable, venue, style, day1_basis, unblocks, disclosure,
            size_fraction=None):
    if size_fraction is not None:
        day1 = (PILOT_CAP_USD * Decimal(size_fraction)).quantize(Q2, rounding=ROUND_HALF_UP)
        basis = f"PILOT_CAP_30000_x_BOOK_SIZE_FRACTION_{size_fraction}_PER_TICKET"
    else:
        day1, basis = day1_basis
    return {
        "family_id": fid, "launch_tier": tier, "collateral_model": collateral, "live_execution_rail": rail,
        "rail_status": rail_status, "rail_live_armable_in_this_build": armable, "venue": venue,
        "extraction_style": style, "day1_cap_if_ready_usd": day1, "day1_cap_basis": basis,
        "required_owner_unblocks": tuple(unblocks), "honest_risk_disclosure": disclosure,
    }


_SHIZU_NOTE = ("Dev-window evidence only (dev SR {sr}); the sealed 2026-09-01..11-22 holdout is unopened, so this is "
               "not holdout-certified. D1 bars from live HL disk feeds; stale feeds skip the signal.")

FAMILY_REGISTRY: tuple[dict[str, Any], ...] = (
    _family("HYPEREVM_ATOMIC_FLASH_ARB", TIER_ZERO_COLLATERAL_ATOMIC, COLLATERAL_FLASHLOAN, "mev_bot/",
            "SEALED_KIT_OWNER_ARMABLE", True, "hyperevm", "ATOMIC",
            (HYPEREVM_DAY1_HOT_FLOAT_USD, "DR1_HOT_OPERATOR_FLOAT_CAP"), _MEV_UNBLOCKS,
            "Zero trading collateral: 0-bp Morpho flash loan, atomic revert on any loss. Worst case is gas burned in the hot "
            "operator wallet. Paper fills are scanner quotes; RedStone/Atom searchers win most HyperEVM liquidations."),
    _family("SOLANA_DEX_ATOMIC_ARB", TIER_ZERO_COLLATERAL_ATOMIC, COLLATERAL_FLASHLOAN, "sol_jito_bot/",
            "BOT_REFUSES_ARMING_LANE_B_PROMOTION_REQUIRED", False, "solana_dex", "ATOMIC",
            (SOLANA_DAY1_HOT_FLOAT_USD, "SEARCHER_WALLET_SOL_FLOAT"), _SOL_UNBLOCKS,
            "Paper P&L assumes the scanned pool spread is fillable at an 18bp atomic hurdle once per hour per coin; real "
            "Jito bundles compete on tips and lose most auctions. Failed bundles cost no fee, landed ones pay the tip."),
    _family("BUBBLEMAP_CLUSTER_ALPHA", TIER_ZERO_COLLATERAL_ATOMIC, COLLATERAL_MICRO_GAS, "meme_jito_bot/",
            "BOT_SHADOW_ONLY_REFUSES_ARMING", False, "solana / hyperliquid", "DIRECTIONAL",
            (MEME_DAY1_STAKE_USD, "MEME_JITO_STAKE_LAMPORTS_0.2_SOL"), _MEME_UNBLOCKS,
            "NOT atomic: directional micro-cap memecoin exposure (launch velocity longs, HL blow-off fade shorts). Rug and "
            "liquidity-gap risk; worst case is the stake cap plus the 1 SOL daily loss cap."),
    _family("CROSS_VENUE_FUNDING_ARB", TIER_CROSS_VENUE_DELTA_NEUTRAL, COLLATERAL_SPLIT_VENUE, "apex/carry_exec/",
            "TESTNET_ONLY_BUILD_LANE_B_PROMOTION_REQUIRED", False, "hyperliquid + binance/bybit", "HEDGED",
            (XARB_DAY1_PILOT_USD, "DAY1_PILOT_5000_CEILING_30000_SPLIT_50_50"), _XARB_UNBLOCKS,
            "PAPER_VS_LIVE"),  # filled with live book numbers at build time
    _family("HL_SPOT_PERP_BASIS", TIER_HL_NATIVE_ALPHA, COLLATERAL_HL_UNIFIED, HL_RAIL, HL_RAIL_STATUS, False,
            "hyperliquid", "HEDGED", None, _HL_NATIVE_UNBLOCKS,
            "Spot leg needs the unified-mode HYPE spot hedge (off until owner switch + hedge_share). The paper book codes no "
            "convergence exit for this family, only the 300bp hard stop.", size_fraction="0.04"),
    _family("HL_ORACLE_MARK_MEANREV", TIER_HL_NATIVE_ALPHA, COLLATERAL_HL_UNIFIED, HL_RAIL, HL_RAIL_STATUS, False,
            "hyperliquid", "DIRECTIONAL", None, _HL_NATIVE_UNBLOCKS,
            "Mark-vs-oracle dislocations close fast; paper fills cross 2bp half-spread + taker fee at the tick mark, live "
            "queue and latency slippage can erase a 6-15bp edge.", size_fraction="0.03"),
    _family("HL_EXTREME_FUNDING_CARRY", TIER_HL_NATIVE_ALPHA, COLLATERAL_HL_UNIFIED, HL_RAIL, HL_RAIL_STATUS, False,
            "hyperliquid", "DIRECTIONAL", None, _HL_NATIVE_UNBLOCKS,
            "Unhedged single-leg carry: price moves dominate the funding collected; negative live paper P&L. Pinned "
            "incubating.", size_fraction="0.04"),
    _family("MOMENTUM_BREAKOUT", TIER_HL_NATIVE_ALPHA, COLLATERAL_HL_UNIFIED, HL_RAIL, HL_RAIL_STATUS, False,
            "hyperliquid", "DIRECTIONAL", None, _HL_NATIVE_UNBLOCKS,
            "Directional 24h momentum; gap and reversal risk, 250bp stop.", size_fraction="0.04"),
    _family("LIQUIDATION_REBOUND", TIER_HL_NATIVE_ALPHA, COLLATERAL_HL_UNIFIED, HL_RAIL, HL_RAIL_STATUS, False,
            "hyperliquid", "DIRECTIONAL", None, _HL_NATIVE_UNBLOCKS,
            "Catching falling knives: observed bleeder, auto-paused by the book bandit (0.00x). Sticky-blocked.",
            size_fraction="0.035"),
    _family("FACTOR_RV_DISPERSION", TIER_HL_NATIVE_ALPHA, COLLATERAL_HL_UNIFIED, HL_RAIL, HL_RAIL_STATUS, False,
            "hyperliquid", "DIRECTIONAL", None, _HL_NATIVE_UNBLOCKS,
            "Dollar-neutral pair, not beta-neutral: leader/laggard legs can both move against the pair.",
            size_fraction="0.035"),
    _family("OI_CROWDING_SQUEEZE", TIER_HL_NATIVE_ALPHA, COLLATERAL_HL_UNIFIED, HL_RAIL, HL_RAIL_STATUS, False,
            "hyperliquid", "DIRECTIONAL", None, _HL_NATIVE_UNBLOCKS,
            "Fades crowded leverage; a squeeze can run far past the 220bp stop on thin books.", size_fraction="0.035"),
    _family("MACRO_GOLD_TREND", TIER_HL_NATIVE_ALPHA, COLLATERAL_HL_UNIFIED, HL_RAIL, HL_RAIL_STATUS, False,
            "hyperliquid (PAXG)", "DIRECTIONAL", None, _HL_NATIVE_UNBLOCKS,
            "PAXG perp liquidity is thin versus spot gold; weekend gaps.", size_fraction="0.05"),
    _family("VOL_TAIL_OVERLAY", TIER_HL_NATIVE_ALPHA, COLLATERAL_HL_UNIFIED, HL_RAIL, HL_RAIL_STATUS, False,
            "hyperliquid", "DIRECTIONAL", None, _HL_NATIVE_UNBLOCKS,
            "Short-BTC crash overlay is a hedge, expected to lose in rallies.", size_fraction="0.04"),
    _family("KALMAN_ECOSYSTEM_PAIRS", TIER_HL_NATIVE_ALPHA, COLLATERAL_HL_UNIFIED, HL_RAIL, HL_RAIL_STATUS, False,
            "hyperliquid", "DIRECTIONAL", None, _HL_NATIVE_UNBLOCKS,
            "Ecosystem spread mean reversion; spreads can trend for days (72h rotation).", size_fraction="0.03"),
    _family("LEAD_LAG_CATCHUP", TIER_HL_NATIVE_ALPHA, COLLATERAL_HL_UNIFIED, HL_RAIL, HL_RAIL_STATUS, False,
            "hyperliquid", "DIRECTIONAL", None, _HL_NATIVE_UNBLOCKS,
            "Laggards can stay lagging; directional beta to the BTC/ETH leader.", size_fraction="0.03"),
    _family("INTRADAY_BREADTH_THRUST", TIER_HL_NATIVE_ALPHA, COLLATERAL_HL_UNIFIED, HL_RAIL, HL_RAIL_STATUS, False,
            "hyperliquid", "DIRECTIONAL", None, _HL_NATIVE_UNBLOCKS,
            "Breadth extremes on 24h returns; ETH/SOL beta exposure.", size_fraction="0.035"),
    _family("SMC_LIQUIDITY_SWEEP", TIER_HL_NATIVE_ALPHA, COLLATERAL_HL_UNIFIED, HL_RAIL, HL_RAIL_STATUS, False,
            "hyperliquid", "DIRECTIONAL", None, _HL_NATIVE_UNBLOCKS,
            "Reversal after extreme sweeps; continuation risk in cascades.", size_fraction="0.03"),
    _family("FUNDING_PERSISTENCE_CARRY", TIER_HL_NATIVE_ALPHA, COLLATERAL_HL_UNIFIED, HL_RAIL, HL_RAIL_STATUS, False,
            "hyperliquid", "DIRECTIONAL", None, _HL_NATIVE_UNBLOCKS,
            "Single-leg carry: the paper book accrues no funding for this family (only mark P&L), so carry is unproven.",
            size_fraction="0.035"),
    _family("VOL_DISPERSION_RV", TIER_HL_NATIVE_ALPHA, COLLATERAL_HL_UNIFIED, HL_RAIL, HL_RAIL_STATUS, False,
            "hyperliquid", "DIRECTIONAL", None, _HL_NATIVE_UNBLOCKS,
            "Shorts the hottest mover; parabolic continuation risk.", size_fraction="0.03"),
    _family("SHIZU_D1_WICK_CONT", TIER_HL_NATIVE_ALPHA, COLLATERAL_HL_UNIFIED, HL_RAIL, HL_RAIL_STATUS, False,
            "hyperliquid", "DIRECTIONAL", None, _HL_NATIVE_UNBLOCKS, _SHIZU_NOTE.format(sr="+0.69"),
            size_fraction="0.032"),
    _family("SHIZU_D1_EFFICIENT_TREND_5D", TIER_HL_NATIVE_ALPHA, COLLATERAL_HL_UNIFIED, HL_RAIL, HL_RAIL_STATUS, False,
            "hyperliquid", "DIRECTIONAL", None, _HL_NATIVE_UNBLOCKS, _SHIZU_NOTE.format(sr="+0.53"),
            size_fraction="0.032"),
    _family("POLYMARKET_EVENT_ALPHA", TIER_PREDICTION_INCUBATING, COLLATERAL_SPLIT_VENUE,
            "NONE (apex/strategies/prediction_market_arb.py research only)", "NO_LIVE_RAIL_RESEARCH_ONLY", False,
            "polymarket", "DIRECTIONAL", (_ZERO, "NO_LIVE_RAIL"), _POLY_UNBLOCKS,
            "Binary event exposure priced at mid; no registered trial; uncorrelated but unverified. Pinned incubating."),
)
FAMILY_IDS: tuple[str, ...] = tuple(f["family_id"] for f in FAMILY_REGISTRY)
_FAMILY_BY_ID: Mapping[str, Mapping[str, Any]] = {f["family_id"]: f for f in FAMILY_REGISTRY}
LEGACY_FAMILY_LABEL_COUNT = 20
# Routed by apex/fund/multi_venue_router.py on venue "mt5"; the book never marks XAUUSD, and MT5 is demo/tester only.
ROUTER_ONLY_FAMILIES: tuple[str, ...] = ("MACRO_GOLD_SUPERATR",)

TOKYO = "TOKYO_VPS_1"
EU_US = "EU_US_VPS_2"
PHASE_DAY1 = "DAY_1_IMMEDIATE"
PHASE_SOLANA = "WEEK_1_SOLANA"
PHASE_EXPANSION = "WEEK_2_EXPANSION"
PHASE_WATCHDOG = "PASSIVE_WATCHDOG"
VALID_PHASES = (PHASE_DAY1, PHASE_SOLANA, PHASE_EXPANSION, PHASE_WATCHDOG)
LIVE_PATH_SEALED = "SEALED_KIT_OWNER_ARMABLE_AFTER_SOAK"
LIVE_PATH_REFUSES = "REFUSES_ARMING_DRY_RUN_ONLY_LANE_B_PROMOTION_REQUIRED"
LIVE_PATH_ADVISORY = "ADVISORY_READ_ONLY_NEVER_SIGNS"


def _bot(bot_id, label, entry, host, phase, chain, armed_key, rpc_env, live_path, gas, families, feeds, secrets=()):
    return {
        "bot_id": bot_id, "label": label, "entry": entry, "vps_host": host, "rollout_phase": phase, "chain": chain,
        "live_armed_key": armed_key, "required_rpc_env": tuple(rpc_env), "owner_secret_env_names": tuple(secrets),
        "live_path_in_this_build": live_path, "gas": gas, "serves_families": tuple(families),
        "paper_telemetry_feeds": tuple(feeds),
    }


def _gas(symbol, floor, recommended, source):
    return {"native_symbol": symbol, "operator_floor_native": floor, "recommended_float": recommended, "source": source}


_NOT_PINNED = "NOT_PINNED_IN_REPO"
FLEET_BOTS: tuple[dict[str, Any], ...] = (
    _bot("mev_bot", "HyperEVM MEV keeper (sealed kit v2.5)", "mev_bot/hyperevm_ws_keeper.mjs", TOKYO, PHASE_DAY1,
         "hyperevm (999)", "APEX_MEV_LIVE_ARMED",
         ("APEX_HYPEREVM_RPC_URLS", "APEX_HYPEREVM_WS_URL", "APEX_HYPEREVM_INDEX_RPC_URL"), LIVE_PATH_SEALED,
         _gas("HYPE", "0.15", "1.5-2.0 HYPE operator + 0.05-0.10 HYPE deployer", "mev_bot/env.example APEX_MIN_OPERATOR_HYPE"),
         ("HYPEREVM_ATOMIC_FLASH_ARB",), ("onchain_mev", "hyperlend_keeper"),
         ("APEX_OPERATOR_KEY", "APEX_DEPLOYER_KEY")),
    _bot("pga_gas_optimizer", "PGA gas-auction calibrator", "pga_gas_optimizer/pga_runner.mjs", TOKYO, PHASE_DAY1,
         "hyperevm (999) first", "PGA_LIVE_ARMED", ("PGA_RPC_URLS_999",), LIVE_PATH_ADVISORY,
         _gas("NONE", "0", "0 (read-only fee advisory)", "pga_gas_optimizer/pga_runner.mjs"), (), ()),
    _bot("hypercore_evm_arb", "HyperEVM <-> HyperCore precompile and cross-pool lag arb radar",
         "hypercore_evm_arb/hypercore_arb_runner.mjs", TOKYO, PHASE_DAY1, "hyperevm (999)",
         "HYPERCORE_ARB_LIVE_ARMED", ("HYPERCORE_ARB_RPC_URLS",), LIVE_PATH_REFUSES,
         _gas("HYPE", "0.15", "0.15 HYPE floor", "apex/zero_cap_fleet_ops.py CHAIN_SPECS hyperevm"),
         ("HYPEREVM_ATOMIC_FLASH_ARB",), ("onchain_mev",)),
    _bot("sui_mev_bot", "Sui PTB keeper", "sui_mev_bot/sui_keeper.mjs", TOKYO, PHASE_EXPANSION, "sui",
         "SUI_MEV_LIVE_ARMED", ("APEX_SUI_RPC_URLS",), LIVE_PATH_REFUSES,
         _gas("SUI", "1.00", "1.00 SUI floor", "sui_mev_bot/env.example SUI_MEV_MIN_OPERATOR_MIST"), (), ()),
    _bot("keepers_evm", "EVM protocol keepers (PegKeeper, Sky, Avantis)", "keepers_evm/keeper_runner.mjs", TOKYO,
         PHASE_EXPANSION, "ethereum + base", "KEEPER_LIVE_ARMED", ("KEEPER_ETH_RPC_URLS", "KEEPER_BASE_RPC_URLS"),
         LIVE_PATH_REFUSES, _gas("ETH", _NOT_PINNED, "owner-set per chain", "keepers_evm/env.example"), (), ()),
    _bot("evm_hidden_edges_bot", "EVM hidden edges (Firepit, Morpho PreLiq, Euler EVC)",
         "evm_hidden_edges_bot/hidden_edges_runner.mjs", TOKYO, PHASE_EXPANSION, "ethereum / base (configurable)",
         "HIDDEN_EDGES_LIVE_ARMED", ("HIDDEN_EDGES_RPC_URLS",), LIVE_PATH_REFUSES,
         _gas("ETH", _NOT_PINNED, "owner-set per chain", "evm_hidden_edges_bot/env.example"), (), ()),
    _bot("univ4_fluid_bot", "Uniswap v4 / Fluid / OEV bot", "univ4_fluid_bot/univ4_fluid_runner.mjs", TOKYO,
         PHASE_EXPANSION, "ethereum / arbitrum", "UNIV4_FLUID_LIVE_ARMED", ("UNIV4_FLUID_RPC_URLS",), LIVE_PATH_REFUSES,
         _gas("ETH", _NOT_PINNED, "owner-set per chain", "univ4_fluid_bot/env.example"), (), ()),
    _bot("oracle_rebase_bot", "Oracle-lag, rebase and Pendle bot", "oracle_rebase_bot/oracle_rebase_runner.mjs", TOKYO,
         PHASE_EXPANSION, "evm (configurable)", "ORACLE_REBASE_LIVE_ARMED", ("ORACLE_REBASE_RPC_URLS",),
         LIVE_PATH_REFUSES, _gas("ETH", _NOT_PINNED, "owner-set per chain", "oracle_rebase_bot/env.example"), (), ()),
    _bot("stablecoin_depeg_bot", "Stablecoin depeg, StableSwap-NG and PSM scanner", "stablecoin_depeg_bot/depeg_runner.mjs",
         TOKYO, PHASE_WATCHDOG, "multi-chain (Plasma passive only)", "STABLE_DEPEG_LIVE_ARMED", ("STABLE_DEPEG_RPC_URLS",),
         LIVE_PATH_REFUSES, _gas("MULTI", _NOT_PINNED, "per chain (AVAX 0.50, OKB 0.10, HYPE 0.15 floors)",
                                 "apex/zero_cap_fleet_ops.py CHAIN_SPECS"), (), ()),
    _bot("sol_jito_bot", "Solana Jito flash-liq and LST scanner", "sol_jito_bot/sol_jito_runner.mjs", EU_US, PHASE_SOLANA,
         "solana", "SOL_JITO_LIVE_ARMED", ("SOL_RPC_PRIMARY_URL", "SOL_RPC_FALLBACK_URL", "JITO_BLOCK_ENGINE_URL"),
         LIVE_PATH_REFUSES, _gas("SOL", _NOT_PINNED, "~0.5 SOL searcher float", "apex/fund/max_profit_live_blueprint.py"),
         ("SOLANA_DEX_ATOMIC_ARB",), ("sol_jito_bot", "solana_jito_extractor")),
    _bot("meme_jito_bot", "Solana meme-launch Jito shadow bot (shadow only)", "meme_jito_bot/meme_jito_runner.mjs", EU_US,
         PHASE_SOLANA, "solana", "MEME_JITO_LIVE_ARMED", ("MEME_JITO_RPC_URLS",), LIVE_PATH_REFUSES,
         _gas("SOL", "0.2", "0.2 SOL stake cap, 1 SOL daily loss cap", "meme_jito_bot/env.example MEME_JITO_STAKE_LAMPORTS"),
         ("BUBBLEMAP_CLUSTER_ALPHA",), ("bubblemap_alpha",)),
)
FLEET_BOT_IDS: tuple[str, ...] = tuple(b["bot_id"] for b in FLEET_BOTS)

VPS_HOSTS: Mapping[str, Mapping[str, Any]] = {
    TOKYO: {
        "region": "Tokyo (ap-northeast-1)", "supervisor_host_profile": "tokyo",
        "role": "HyperEVM / HyperCore / EVM / Sui sleeves, co-located with Hyperliquid",
        "budget": {"tier0_all_in_usd_min": "171.00", "tier0_all_in_usd_max": "211.00",
                   "fixed_infra_usd_per_month": "69.00-73.00", "gas_float": "1.55-2.10 HYPE",
                   "trading_collateral_usd": "0.00", "source": "docs/MONDAY_ZERO_CAPITAL_LAUNCH.md section 1"},
    },
    EU_US: {
        "region": "Frankfurt / Amsterdam / New York (explicitly not Tokyo)", "supervisor_host_profile": "solana",
        "role": "Solana speed stack close to Jito block engines and leaders",
        "budget": {"tier0_all_in_usd_min": _NOT_PINNED, "tier0_all_in_usd_max": _NOT_PINNED,
                   "fixed_infra_usd_per_month": "OWNER_QUOTE_REQUIRED (VPS + private Solana RPC)",
                   "gas_float": "~0.5 SOL searcher + 0.2 SOL meme stake cap", "trading_collateral_usd": "0.00",
                   "source": "deploy/README_VPS_FLEET.md (measure RTT to RPC and Jito before paying)"},
    },
}

TELEMETRY_FEEDS: Mapping[str, tuple[str, ...]] = {
    "hyperlend_keeper": ("cached_borrowers_total", "at_risk_hf_le_125", "liquidatable_now", "total_monitored_debt_usd"),
    "solana_jito_extractor": ("jupiter_cycles_quoted", "executable_atomic_bundles", "instant_jito_net_profit_usd"),
    "onchain_mev": ("hyperevm_pools_scanned", "executable_atomic_now", "instant_est_net_profit_usd"),
    "bubblemap_alpha": ("launches_scanned", "extraction_targets", "rug_vetoes"),
    "sol_jito_bot": (),
}

DR_REQUIRED_SWITCHES: tuple[str, ...] = (
    "FRESH_MID", "EXIT_BAND", "FUNDING_STOP_BY_LEVERAGE", "TRANSFER_ADJUST", "FOREIGN_WATERMARK", "FOREIGN_HALT_REDUCE",
    "FLATTEN_WITHOUT_HYPE", "BAK_TRIP_STICKY", "DAY_STOP_ACROSS_GAP", "CARRY_NET_CAPS", "CANONICAL_SPOT_ONLY",
    "PARTIAL_ACCOUNT_READ",
)


# ---------------------------------------------------------------------------------------------------------------------
# Low-level helpers (strict JSON, Decimal, clocks, privacy)
# ---------------------------------------------------------------------------------------------------------------------
def _reject_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate JSON key")
        out[key] = value
    return out


def _reject_constant(_token: str) -> Any:
    raise ValueError("non-finite JSON constant")


def _read_json_strict(path: Path) -> tuple[str, Any]:
    """('ABSENT' | 'INVALID' | 'PRESENT', data). Symlinks, oversize, NaN/Inf and duplicate keys are INVALID."""
    try:
        if path.is_symlink():
            return "INVALID", None
        if not path.exists():
            return "ABSENT", None
        if not path.is_file():
            return "INVALID", None
        with path.open("rb") as fh:
            raw = fh.read(_MAX_JSON_BYTES + 1)
        if len(raw) > _MAX_JSON_BYTES:
            return "INVALID", None
        return "PRESENT", json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_dupes,
                                     parse_constant=_reject_constant)
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return "INVALID", None


def _to_dec(value: Any) -> Decimal | None:
    """Finite Decimal from int / finite float / numeric string; None for anything else (bool, NaN, Inf, text)."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        if isinstance(value, Decimal):
            d = value
        elif isinstance(value, int):
            d = Decimal(value)
        elif isinstance(value, float):
            if not math.isfinite(value):
                return None
            d = Decimal(repr(value))
        elif isinstance(value, str) and 0 < len(value) <= 64:
            d = Decimal(value.strip())
        else:
            return None
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite() or d.adjusted() > 30:
        return None
    return d


def _to_count(value: Any) -> int | None:
    if type(value) is int and 0 <= value < 10**12:
        return value
    return None


def _d2(value: Decimal) -> str:
    return format(value.quantize(Q2, rounding=ROUND_HALF_UP), "f")


def _ms_to_iso(ms: int) -> str:
    return (_EPOCH_UTC + timedelta(milliseconds=ms)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_to_ms(value: Any) -> int | None:
    if not isinstance(value, str) or not 10 <= len(value) <= 40:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None or stamp.utcoffset() != timedelta(0):
        return None
    delta = stamp - _EPOCH_UTC
    return delta.days * 86_400_000 + delta.seconds * 1000 + delta.microseconds // 1000


def _freshness(as_of_ms: int | None, now_ms: int, max_age_ms: int) -> tuple[str, str | None]:
    if as_of_ms is None:
        return EVIDENCE_INVALID, None
    age_ms = now_ms - as_of_ms
    if age_ms < -FUTURE_TOLERANCE_MS:
        return EVIDENCE_FUTURE, str(age_ms // 1000)
    if age_ms > max_age_ms:
        return EVIDENCE_STALE, str(age_ms // 1000)
    return EVIDENCE_LIVE, str(max(0, age_ms) // 1000)


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _sha256(payload: Any) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _assert_clean(obj: Any, where: str = "$") -> None:
    """Raise unless the tree holds only str / int / bool / None / list / dict with no float, 0x address or host path."""
    if obj is None or isinstance(obj, bool):
        return
    if isinstance(obj, int):
        return
    if isinstance(obj, float):
        raise ValueError(f"raw float at {where}")
    if isinstance(obj, str):
        if _ETH_ADDR_RE.search(obj):
            raise ValueError(f"0x address at {where}")
        for pat in _HOST_PATH_RES:
            if pat.search(obj):
                raise ValueError(f"host path at {where}")
        return
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            if not isinstance(key, str):
                raise ValueError(f"non-string key at {where}")
            _assert_clean(key, f"{where}.<key>")
            _assert_clean(value, f"{where}.{key}")
        return
    if isinstance(obj, (list, tuple)):
        for idx, value in enumerate(obj):
            _assert_clean(value, f"{where}[{idx}]")
        return
    raise ValueError(f"unsupported type {type(obj).__name__} at {where}")


def _plain(obj: Any) -> Any:
    """Tuples -> lists, Decimals -> exact strings, mappings -> dicts (manifest is pure JSON types)."""
    if isinstance(obj, Decimal):
        return format(obj, "f")
    if isinstance(obj, Mapping):
        return {str(k): _plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_plain(v) for v in obj]
    return obj


def _ast_constant(path: Path, name: str) -> tuple[bool, Any]:
    """(found, literal value) of a module-level `NAME = <literal>` read from source text only (never imported)."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError, UnicodeDecodeError):
        return False, None
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            targets = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
            value = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            targets, value = [stmt.target.id], stmt.value
        else:
            continue
        if name in targets:
            try:
                return True, ast.literal_eval(value)
            except (ValueError, TypeError, SyntaxError, RecursionError):
                return False, None
    return False, None


def _sha256_text_lf(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_text(encoding="utf-8").replace("\r\n", "\n").encode("utf-8")).hexdigest()
    except (OSError, UnicodeDecodeError):
        return None


# ---------------------------------------------------------------------------------------------------------------------
# Promotion gate
# ---------------------------------------------------------------------------------------------------------------------
def classify_family_for_live_launch(
    family_id: str,
    *,
    net_pnl_usd: Decimal | None,
    bandit_scale: Decimal | None,
    open_count: int,
    closed_count: int,
    funding_usd: Decimal | None,
    evidence_state: str,
    collateral_model: str,
) -> tuple[str, str]:
    """Deterministic, fail-closed promotion gate. Returns (promotion_verdict, reason_code).

    Order: sticky bleeder block -> no fresh evidence -> non-finite telemetry -> bleeder (bandit 0.00x or net <= -200)
    -> pinned incubating -> negative / throttled -> idle -> flat -> thin (unrealized-only) evidence -> launch-ready.
    A family is LAUNCH_READY only with fresh live-book evidence, net P&L > 0, bandit >= 1.00x and realized evidence
    (>= 2 closed trades or >= 50 USD funding collected). Launch-ready never means armed: see rail_status.
    """
    if family_id in STICKY_BLEEDER_BLOCKLIST:
        return VERDICT_BLOCKED, "STICKY_OBSERVED_BLEEDER"
    if evidence_state != EVIDENCE_LIVE:
        return VERDICT_INCUBATING, f"NO_FRESH_LIVE_PAPER_EVIDENCE_{evidence_state}"
    if net_pnl_usd is None or bandit_scale is None or funding_usd is None:
        return VERDICT_INCUBATING, "NON_FINITE_OR_INVALID_TELEMETRY"
    if bandit_scale <= _ZERO or net_pnl_usd <= BLEEDER_NET_PNL_USD:
        return VERDICT_BLOCKED, "THROTTLED_BLEEDER_BANDIT_ZERO_OR_NET_LE_MINUS_200"
    if family_id in PINNED_INCUBATING:
        return VERDICT_INCUBATING, "PINNED_INCUBATING_UNVERIFIED"
    if net_pnl_usd < _ZERO or bandit_scale < Decimal("1"):
        return VERDICT_INCUBATING, "NEGATIVE_OR_THROTTLED"
    if open_count + closed_count == 0:
        return VERDICT_INCUBATING, "IDLE_NO_LIVE_ACTIVITY"
    if net_pnl_usd == _ZERO:
        return VERDICT_INCUBATING, "FLAT_NO_EDGE"
    if closed_count < MIN_CLOSED_FOR_PROMOTION and funding_usd < MIN_FUNDING_FOR_PROMOTION_USD:
        return VERDICT_INCUBATING, "UNREALIZED_ONLY_THIN_EVIDENCE"
    if collateral_model in ZERO_COLLATERAL_MODELS:
        return VERDICT_READY_ZERO_COLLATERAL, "POSITIVE_REALIZED_LIVE_PAPER_EVIDENCE"
    return VERDICT_READY_ON_ACCOUNT, "POSITIVE_REALIZED_LIVE_PAPER_EVIDENCE"


# ---------------------------------------------------------------------------------------------------------------------
# Readers
# ---------------------------------------------------------------------------------------------------------------------
_BOOK_PROMO = frozenset({"OUTPERFORMING", "THROTTLED_BLEEDER", "POSITIVE_LIVE", "INCUBATING"})


def _book_sha_ok(book: Mapping[str, Any]) -> bool:
    claimed = book.get("book_sha256")
    if not isinstance(claimed, str) or not _SHA256_HEX.fullmatch(claimed):
        return False
    body = {k: v for k, v in book.items() if k != "book_sha256"}
    try:
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
                                .encode("utf-8")).hexdigest()
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(claimed, digest)


def _read_live_edge_book(state_dir: Path, now_ms: int) -> dict[str, Any]:
    rel = "state/paper/live_edge_book/book_state.json"
    status, book = _read_json_strict(state_dir / "paper" / "live_edge_book" / "book_state.json")
    header: dict[str, Any] = {"path": rel, "evidence_state": EVIDENCE_ABSENT, "as_of_utc": None, "age_s": None,
                              "book_sha256_verified": False, "invalid_reason": None}
    families: dict[str, dict[str, Any]] = {}
    unregistered: list[str] = []
    if status == "ABSENT":
        return {"header": header, "families": families, "unregistered": unregistered}

    def invalid(reason: str) -> dict[str, Any]:
        return {"header": header | {"evidence_state": EVIDENCE_INVALID, "invalid_reason": reason},
                "families": {}, "unregistered": []}

    if status != "PRESENT" or not isinstance(book, dict):
        return invalid("UNREADABLE_OR_MALFORMED_JSON")
    if book.get("live_order_capable") is not False or book.get("execution_mode") != "PAPER_SHADOW_ONLY":
        return invalid("NOT_A_PAPER_SHADOW_BOOK")
    if not str(book.get("schema_version") or "").startswith("APEX_LIVE_EDGE_BOOK_"):
        return invalid("UNKNOWN_SCHEMA")
    if not _book_sha_ok(book):
        return invalid("BOOK_SHA256_MISMATCH")
    if _to_dec(book.get("exact_conservation_residual_usd")) != _ZERO:
        return invalid("DECIMAL_CONSERVATION_RESIDUAL_NONZERO")
    as_of_ms = _iso_to_ms(book.get("as_of_utc"))
    state, age_s = _freshness(as_of_ms, now_ms, BOOK_MAX_AGE_MS)
    if as_of_ms is None:
        return invalid("UNPARSABLE_AS_OF_UTC")
    header.update(evidence_state=state, as_of_utc=_ms_to_iso(as_of_ms), age_s=age_s, book_sha256_verified=True)

    money = {k: _to_dec(book.get(k)) for k in ("starting_capital_usd", "nav_usd", "net_pnl_usd", "gross_notional_usd",
                                               "realized_pnl_usd", "accrued_funding_usd", "unrealized_pnl_usd",
                                               "total_fees_usd", "extracted_profit_vault_usd")}
    if any(v is None for v in money.values()):
        return invalid("NON_FINITE_BOOK_TOTALS")
    for key, value in money.items():
        header[key] = _d2(value)
    header["gross_leverage_x"] = _d2(money["gross_notional_usd"] / money["nav_usd"]) if money["nav_usd"] > 0 else "0.00"
    for key in ("open_positions_count", "closed_trades_count", "fills_total", "wins", "losses",
                "partial_harvests_count", "active_families_count", "ticks"):
        header[key] = _to_count(book.get(key))

    rows = book.get("by_family")
    if not isinstance(rows, list):
        return invalid("BY_FAMILY_NOT_A_LIST")
    for row in rows:
        if not isinstance(row, dict):
            return invalid("BY_FAMILY_ROW_NOT_AN_OBJECT")
        fid = row.get("family")
        if not isinstance(fid, str) or not _FAMILY_ID_RE.fullmatch(fid):
            return invalid("BY_FAMILY_BAD_ID")
        if fid in families or fid in unregistered:
            return invalid("BY_FAMILY_DUPLICATE_ID")
        if fid not in _FAMILY_BY_ID:
            unregistered.append(fid)
            continue
        promo = row.get("promotion_status")
        families[fid] = {
            "open_count": _to_count(row.get("open_count")),
            "closed_count": _to_count(row.get("closed_count")),
            "open_notional_usd": _to_dec(row.get("open_notional_usd")),
            "funding_usd": _to_dec(row.get("funding_usd")),
            "net_pnl_usd": _to_dec(row.get("net_pnl_usd")),
            "bandit_scale": _to_dec(row.get("bandit_scale")),
            "book_promotion_status": promo if promo in _BOOK_PROMO else "UNKNOWN",
        }
    return {"header": header, "families": families, "unregistered": sorted(unregistered)}


def _read_engine_summary(state_dir: Path, sub: str, fields: Sequence[str], now_ms: int) -> dict[str, Any]:
    """Allowlisted numeric/boolean summary fields of a paper engine snapshot (never free text)."""
    rel = f"state/paper/{sub}/latest.json"
    status, data = _read_json_strict(state_dir / "paper" / sub / "latest.json")
    out: dict[str, Any] = {"path": rel, "state": EVIDENCE_ABSENT, "as_of_utc": None, "age_s": None, "metrics": {}}
    if status == "ABSENT":
        return out
    if status != "PRESENT" or not isinstance(data, dict) or data.get("live_order_capable") is not False:
        return out | {"state": EVIDENCE_INVALID}
    as_of_ms = _iso_to_ms(data.get("as_of_utc"))
    state, age_s = _freshness(as_of_ms, now_ms, TELEMETRY_MAX_AGE_MS)
    summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
    counts = data.get("counts") if isinstance(data.get("counts"), dict) else {}
    metrics: dict[str, Any] = {}
    for field in fields:
        raw = summary.get(field, counts.get(field, data.get(field)))
        if isinstance(raw, bool):
            metrics[field] = raw
            continue
        dec = _to_dec(raw)
        metrics[field] = None if dec is None else format(dec, "f")
    label = "FRESH" if state == EVIDENCE_LIVE else state
    return out | {"state": label, "as_of_utc": None if as_of_ms is None else _ms_to_iso(as_of_ms), "age_s": age_s,
                  "metrics": metrics}


def _parse_env_example_armed(path: Path) -> tuple[bool, dict[str, str]]:
    """(file present, {ARMED key: default value}). Only *ARMED lines are kept; nothing else is retained."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False, {}
    flags: dict[str, str] = {}
    for line in text.splitlines():
        m = _ENV_ARMED_LINE.match(line)
        if not m:
            continue
        value = m.group(2).split(" #", 1)[0].strip().strip("'\"")
        flags[m.group(1)] = value if re.fullmatch(r"[0-9A-Za-z]{0,8}", value) else "NON_NUMERIC"
    return True, flags


def _parse_supervisor_fleet(path: Path) -> list[dict[str, str]] | None:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    fleet = []
    for m in _SUPERVISOR_SPEC_RE.finditer(text):
        body = m.group(2)
        entry = re.search(r'entry:\s*"([^"]+)"', body)
        key = re.search(r'liveArmedKey:\s*"([A-Z0-9_]+)"', body)
        profile = re.search(r'hostProfile:\s*"([a-z]+)"', body)
        fleet.append({"bot_id": m.group(1), "entry": entry.group(1) if entry else "",
                      "live_armed_key": key.group(1) if key else "",
                      "host_profile": profile.group(1) if profile else "tokyo"})
    return fleet


# ---------------------------------------------------------------------------------------------------------------------
# Section builders
# ---------------------------------------------------------------------------------------------------------------------
def _launch_lock_section(repo_root: Path) -> dict[str, Any]:
    audit = audit_launch_lock(repo_root)
    status, lock = _read_json_strict(repo_root / "mev_bot" / "launch_lock.json")
    count = lock.get("lockedFileCount") if status == "PRESENT" and isinstance(lock, dict) else None
    pinned = lock.get("expectedBytecodeSha256") if status == "PRESENT" and isinstance(lock, dict) else None
    count_ok = type(count) is int and count == EXPECTED_LOCKED_FILE_COUNT
    return {
        "path": "mev_bot/launch_lock.json",
        "status": "VERIFIED" if audit.get("status") == "VERIFIED" and count_ok else "INVALID",
        "audit_code": audit.get("code"),
        "locked_file_count": count if type(count) is int else None,
        "expected_locked_file_count": EXPECTED_LOCKED_FILE_COUNT,
        "checked_files": audit.get("checked_files", 0),
        "bytecode_sha256_pinned": pinned == LAUNCH_LOCK_BYTECODE_SHA256,
        "expected_bytecode_sha256": LAUNCH_LOCK_BYTECODE_SHA256,
        "compiled_artifact": audit.get("artifact", "UNCHECKED"),
        "compiled_artifact_note": "MISSING is expected on a clean checkout: compile on the Tokyo VPS, then re-verify",
        "kit_version": "v2.5 (sealed, owner consent required for any edit or reseal)",
    }


def _fleet_section(repo_root: Path, state_dir: Path, now_ms: int) -> dict[str, Any]:
    supervisor_path = repo_root / "deploy" / "fleet_supervisor.mjs"
    parsed = _parse_supervisor_fleet(supervisor_path)
    sup_by_id = {b["bot_id"]: b for b in (parsed or [])}
    telemetry = {name: _read_engine_summary(state_dir, name, fields, now_ms) for name, fields in TELEMETRY_FEEDS.items()}

    bots = []
    for spec in FLEET_BOTS:
        bot_id = spec["bot_id"]
        env_present, flags = _parse_env_example_armed(repo_root / bot_id / "env.example")
        sup = sup_by_id.get(bot_id, {})
        expected_profile = "solana" if spec["vps_host"] == EU_US else "tokyo"
        bots.append({
            **{k: _plain(v) for k, v in spec.items()},
            "entry_present": (repo_root / spec["entry"]).is_file(),
            "env_example_present": env_present,
            "default_armed_flags": dict(sorted(flags.items())),
            "default_armed_all_zero": env_present and bool(flags) and spec["live_armed_key"] in flags
                                      and all(v == "0" for v in flags.values()),
            "supervisor_entry_matches": sup.get("entry") == spec["entry"]
                                        and sup.get("live_armed_key") == spec["live_armed_key"]
                                        and sup.get("host_profile") == expected_profile,
            "halt_file_present": (state_dir / "paper" / bot_id / "HALT").exists(),
            "telemetry_state": {feed: telemetry[feed]["state"] for feed in spec["paper_telemetry_feeds"]},
            "env_presence_check": "run deploy/tomorrow_golive_launch.mjs on the host (names only, values never read here)",
        })

    hosts = []
    for host_id, meta in VPS_HOSTS.items():
        ids = [b["bot_id"] for b in FLEET_BOTS if b["vps_host"] == host_id]
        day1 = [b["bot_id"] for b in FLEET_BOTS if b["vps_host"] == host_id and b["rollout_phase"] in (PHASE_DAY1, PHASE_SOLANA)]
        host_flag = "tokyo" if host_id == TOKYO else "eu-us"
        hosts.append({
            "host_id": host_id, **_plain(meta), "bot_count": len(ids), "bot_ids": ids,
            "preflight_command": f"node deploy/tomorrow_golive_launch.mjs --dry-run-manifest --host {host_flag}",
            "plan_command": f"APEX_FLEET_ONLY={','.join(day1)} node deploy/fleet_supervisor.mjs --dry-run-plan",
            "day1_supervisor_command": f"APEX_FLEET_ONLY={','.join(day1)} node deploy/fleet_supervisor.mjs --run",
            "full_host_dry_run_command": f"APEX_FLEET_ONLY={','.join(ids)} node deploy/fleet_supervisor.mjs --run",
            "arming_note": ("Supervisor forces every *_LIVE_ARMED to 0 unless APEX_FLEET_LIVE_ARMED=1 AND the bot has "
                            "allowLive:true in --config AND the owner's own shell sets that bot's key to 1. Owner-only."),
        })

    telegram_ok = (tuple(sorted(TELEGRAM_MANAGED_BOTS)) == tuple(sorted(FLEET_BOT_IDS))
                   and all(MANAGED_HALT_TARGETS.get(b) == f"{b}/HALT" for b in FLEET_BOT_IDS))
    try:
        sup_text = supervisor_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        sup_text = ""
    global_halt_wired = 'path.join(stateRoot, "GLOBAL_HALT")' in sup_text
    supervisor_matches = parsed is not None and sorted(sup_by_id) == sorted(FLEET_BOT_IDS) and len(parsed) == len(FLEET_BOTS)
    kill_switch = {
        "global_halt_path": "state/paper/GLOBAL_HALT",
        "global_halt_present_now": (state_dir / "paper" / "GLOBAL_HALT").exists(),
        "supervisor_probes_global_halt": global_halt_wired,
        "telegram_halt_all_covers_all_11_bots": telegram_ok,
        "telegram_command": "/halt all (apex/telegram_killswitch_bot.py; owner chat id only)",
        "telegram_env_names": ["APEX_TELEGRAM_BOT_TOKEN", "APEX_TELEGRAM_OWNER_CHAT_ID"],
        "manual_command": "create the empty file state/paper/GLOBAL_HALT on each VPS",
        "verdict": "KILL_SWITCH_VERIFIED" if (global_halt_wired and telegram_ok and supervisor_matches) else "KILL_SWITCH_UNVERIFIED",
    }
    return {
        "bots": bots,
        "bot_count": len(bots),
        "hosts": hosts,
        "launch_lock": _launch_lock_section(repo_root),
        "supervisor": {"path": "deploy/fleet_supervisor.mjs", "present": supervisor_path.is_file(),
                       "fleet_matches_registry": supervisor_matches},
        "kill_switch": kill_switch,
        "paper_telemetry": telemetry,
        "live_today_note": ("Only mev_bot has a sealed, owner-armable live path in this build (after a 24h clean soak). "
                            "The other 10 bots refuse any non-0 arm flag (exit 2): they run as dry-run telemetry until a "
                            "Lane B promotion PR per bot."),
    }


def _xarb_disclosure(metrics: Mapping[str, Any], header: Mapping[str, Any]) -> str:
    return (
        f"Paper book runs {metrics['open_count']} open legs / {metrics['open_notional_usd']} USD gross on "
        f"{header.get('starting_capital_usd') or '200000.00'} USD paper capital (book gross "
        f"{header.get('gross_leverage_x') or '0.00'}x). Real Day-1 launch enforces an independent per-venue margin cap "
        "<= 80% (MAX_VENUE_MARGIN_PCT, apex/fund/multi_venue_router.py), a 5000-30000 USD Day-1 pilot, the 4-state "
        "GREEN/AMBER/RED/BLACK margin defense (apex/carry_exec/engine.py) and the 0.40%/h HL funding emergency stop "
        "(HL_FUNDING_EMERGENCY_BP_PER_HOUR). Paper funding accrues scanner spreads split across legs; live legging, "
        "basis and borrow risk are not modeled."
    )


def _family_section(state_dir: Path, now_ms: int) -> dict[str, Any]:
    book = _read_live_edge_book(state_dir, now_ms)
    header, rows = book["header"], book["families"]
    evidence = header["evidence_state"]
    records = []
    for spec in FAMILY_REGISTRY:
        fid = spec["family_id"]
        row = rows.get(fid)
        if row is None:
            open_c, closed_c = 0, 0
            has_book = evidence not in (EVIDENCE_ABSENT, EVIDENCE_INVALID)
            # The book sizes an unlisted family at 1.00x; with no (valid) book there is no allocation to report.
            notional, funding, net, bandit = _ZERO, _ZERO, _ZERO, Decimal("1.00") if has_book else _ZERO
            book_status = "IDLE_NOT_IN_BOOK" if has_book else evidence
        else:
            open_c, closed_c = row["open_count"], row["closed_count"]
            notional, funding, net, bandit = (row["open_notional_usd"], row["funding_usd"], row["net_pnl_usd"],
                                              row["bandit_scale"])
            book_status = row["book_promotion_status"]
        counts_ok = open_c is not None and closed_c is not None
        verdict, reason = classify_family_for_live_launch(
            fid, net_pnl_usd=net if counts_ok else None, bandit_scale=bandit, open_count=open_c or 0,
            closed_count=closed_c or 0, funding_usd=funding, evidence_state=evidence,
            collateral_model=spec["collateral_model"])
        metrics = {
            "open_count": str(open_c if open_c is not None else 0),
            "closed_count": str(closed_c if closed_c is not None else 0),
            "open_notional_usd": _d2(notional) if notional is not None else "0.00",
            "funding_usd": _d2(funding) if funding is not None else "0.00",
            "net_pnl_usd": _d2(net) if net is not None else "0.00",
            "bandit_scale": _d2(bandit) if bandit is not None else "0.00",
            "metrics_finite": all(v is not None for v in (notional, funding, net, bandit)) and counts_ok,
            "book_promotion_status": book_status,
            "evidence_state": evidence,
        }
        disclosure = spec["honest_risk_disclosure"]
        if disclosure == "PAPER_VS_LIVE":
            disclosure = _xarb_disclosure(metrics, header)
        ready = verdict in LAUNCH_READY_VERDICTS
        record = {
            "family_id": fid,
            "launch_tier": spec["launch_tier"],
            "promotion_verdict": verdict,
            "promotion_reason": reason,
            "collateral_model": spec["collateral_model"],
            "live_execution_rail": spec["live_execution_rail"],
            "rail_status": spec["rail_status"],
            "rail_live_armable_in_this_build": spec["rail_live_armable_in_this_build"],
            "owner_armable_after_soak": ready and spec["rail_live_armable_in_this_build"],
            "live_today": False,
            "venue": spec["venue"],
            "live_paper_metrics": metrics,
            "day1_risk_cap_usd": _d2(spec["day1_cap_if_ready_usd"]) if ready else "0.00",
            "day1_cap_basis": spec["day1_cap_basis"] if ready else "NOT_LAUNCH_READY_ZERO_LIVE_CAPITAL",
            "profit_extraction_policy": dict(_EXTRACTION[spec["extraction_style"]]),
            "required_owner_unblocks": list(spec["required_owner_unblocks"]),
            "honest_risk_disclosure": disclosure,
            "sticky_block_reason": STICKY_BLEEDER_BLOCKLIST.get(fid),
            "pinned_incubating_reason": PINNED_INCUBATING.get(fid),
        }
        if fid == "CROSS_VENUE_FUNDING_ARB":
            record["paper_vs_live_limits"] = {
                "paper_open_legs": metrics["open_count"],
                "paper_gross_notional_usd": metrics["open_notional_usd"],
                "paper_capital_usd": header.get("starting_capital_usd") or "200000.00",
                "paper_book_gross_leverage_x": header.get("gross_leverage_x") or "0.00",
                "live_per_venue_margin_cap_pct": "80.00",
                "live_day1_pilot_usd": _d2(XARB_DAY1_PILOT_USD),
                "live_day1_ceiling_usd": _d2(XARB_DAY1_CEILING_USD),
                "live_margin_defense_states": ["GREEN", "AMBER", "RED", "BLACK"],
                "live_hl_funding_emergency_stop_pct_per_hour": "0.40",
                "live_rail": "apex/carry_exec/ (testnet-only build; production is an owner-approved Lane B promotion)",
            }
        records.append(record)

    xarb = _read_engine_summary(state_dir, "xarb_engine", ("active_delta_neutral_pairs", "est_daily_funding_usd",
                                "est_monthly_funding_usd", "est_haircutted_ann_yield_pct", "total_gross_notional_usd",
                                "net_portfolio_delta_usd"), now_ms)
    blueprint = _read_engine_summary(state_dir, "max_profit_blueprint", ("total_master_engines",
                                     "live_xarb_monthly_est_usd", "live_extracted_vault_usd", "mainnet_armed"), now_ms)
    return {
        "legacy_label": "20-Family Live-Marked Execution Book",
        "legacy_label_family_count": LEGACY_FAMILY_LABEL_COUNT,
        "family_count": len(records),
        "family_count_note": ("The '20-Family' label predates the Shizu D1 pair: live_edge_paper_trader.py + "
                              "multi_venue_router.py define 22 tradable book families (all listed here, active and idle). "
                              "MACRO_GOLD_SUPERATR is router-only (venue mt5, never marked by the book) and is covered "
                              "in multi_venue_and_demo_expansion."),
        "router_only_families": list(ROUTER_ONLY_FAMILIES),
        "book": header,
        "unregistered_book_families": [{"family_id": f, "promotion_verdict": VERDICT_INCUBATING,
                                        "promotion_reason": "UNREGISTERED_FAMILY_NEEDS_REVIEW"} for f in book["unregistered"]],
        "families": records,
        "xarb_engine": xarb,
        "max_profit_blueprint": blueprint,
        "promotion_gate": {
            "function": "classify_family_for_live_launch",
            "launch_ready_requires": ("fresh LIVE_BOOK evidence (<= 6h, sha256 + Decimal conservation verified), net P&L > 0, "
                                      "bandit >= 1.00x, and >= 2 closed trades or >= 50 USD funding collected"),
            "auto_blocked_when": "sticky blocklist, bandit 0.00x, or net P&L <= -200 USD",
            "sticky_bleeder_blocklist": dict(STICKY_BLEEDER_BLOCKLIST),
            "pinned_incubating": dict(PINNED_INCUBATING),
        },
    }


def _core_mainnet_section(repo_root: Path, state_dir: Path, now_ms: int) -> dict[str, Any]:
    status, tg = _read_json_strict(state_dir / "tuesday_golive.json")
    if status == "ABSENT":
        tuesday: dict[str, Any] = {"path": "state/tuesday_golive.json", "state": EVIDENCE_ABSENT}
    elif status != "PRESENT" or not isinstance(tg, dict) or not verify_tuesday_golive_snapshot(tg):
        tuesday = {"path": "state/tuesday_golive.json", "state": EVIDENCE_INVALID, "seal_verified": False}
    else:
        summ = tg.get("summary") if isinstance(tg.get("summary"), dict) else {}
        pct = _to_dec(summ.get("readiness_pct"))
        tuesday = {
            "path": "state/tuesday_golive.json", "state": "PRESENT", "seal_verified": True,
            "as_of_utc": tg.get("now_utc") if _iso_to_ms(tg.get("now_utc")) is not None else None,
            "age_s": _freshness(_iso_to_ms(tg.get("now_utc")), now_ms, 10**15)[1],
            "refresh_command": "python -m apex.tuesday_golive_preflight --root . --out state/tuesday_golive.json",
            "overall_verdict": tg.get("overall_verdict"),
            "readiness_state": str(summ.get("readiness_state") or "")[:64] or None,
            "readiness_pct": None if pct is None else _d2(pct),
            "system_blocker_count": _to_count(summ.get("system_blocker_count")),
            "owner_action_count": _to_count(summ.get("owner_action_count")),
            "total_gates": _to_count(summ.get("total_gates")),
            "owner_checklist_gate_ids": [str(i.get("gate_id"))[:64] for i in (tg.get("owner_checklist") or [])
                                         if isinstance(i, dict) and isinstance(i.get("gate_id"), str)
                                         and re.fullmatch(r"[a-z0-9_]{1,64}", i["gate_id"])],
        }

    oms = audit_oms_switches_ast(repo_root / "apex" / "live" / "oms_switches.py")
    switches = oms.get("switches") or {}
    enabled = sorted(k for k, v in switches.items() if v is True)
    all_21_false = bool(oms.get("ok")) and oms.get("total_found") == 21 and not enabled

    def _runner(path: Path) -> str | None:
        try:
            text = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return None
        return text if _RUNNER_RE.fullmatch(text) else None

    cfg_status, cfg = _read_json_strict(state_dir / "mainnet" / "config.json")
    cfg = cfg if cfg_status == "PRESENT" and isinstance(cfg, dict) else {}
    cfg_runner = cfg.get("runner") if isinstance(cfg.get("runner"), str) and _RUNNER_RE.fullmatch(cfg["runner"]) else None
    testnet_runner = _runner(state_dir / "testnet" / "runner.txt")
    found, mainnet_runners = _ast_constant(repo_root / "apex" / "live" / "mainnet.py", "MAINNET_RUNNERS")
    mainnet_runners = [r for r in mainnet_runners if isinstance(r, str)] if found and isinstance(mainnet_runners, tuple) else []
    if cfg_runner is None or testnet_runner is None:
        alignment = "UNKNOWN_STATE_NOT_PRESENT"
    elif cfg_runner == testnet_runner:
        alignment = "ALIGNED"
    else:
        alignment = "MISALIGNED_OWNER_DECISION_REQUIRED"
    cap = _to_dec(cfg.get("cap_usd"))
    armed_present = (state_dir / "mainnet" / "ARMED").exists()

    return {
        "track": "TRACK_2_HL_MAINNET",
        "capital_ladder": [
            {"step": "PILOT", "cap_usd": "30000.00", "earn_it_with": "every gate in the runbook + owner types ARM MAINNET $30,000"},
            {"step": "TIER_2", "cap_usd": "60000.00", "earn_it_with": "7 clean days: no HALT/FLATTEN trip, ledger verifies, live fills within paper TCA tolerance, exchange stops reconciled"},
            {"step": "TIER_3", "cap_usd": "100000.00", "earn_it_with": "14 more clean days, DR1-DR8 re-run PASS on new numbers, a rehearsed FLATTEN"},
        ],
        "hard_ceiling_usd": "250000.00",
        "step_down_rules": [
            "Never raise the cap during a trip, a HALT or a stale clock; each step needs the owner's explicit approval naming the new cap_usd",
            "3% day stop and 10% max drawdown trips are sticky (HALT / FLATTEN; reductions and exchange stops are never blocked)",
            "Tripped stop: do not clear it to resume; find the cause, then the owner decides",
        ],
        "ladder_source": "docs/TUESDAY_GO_LIVE_RUNBOOK.md 2.3",
        "tuesday_golive": tuesday,
        "oms_switches": {
            "path": "apex/live/oms_switches.py (protected Lane B, audited by ast only)",
            "total_found": oms.get("total_found"),
            "structural_ok": bool(oms.get("ok")),
            "all_21_currently_false": all_21_false,
            "launch_posture_match": (oms.get("launch_posture") or {}).get("matches") is True,
            "enabled_switches": enabled,
            "dr_required_switches": [{"switch": s, "currently_enabled": switches.get(s) is True} for s in DR_REQUIRED_SWITCHES],
            "dr_required_enabled_count": sum(1 for s in DR_REQUIRED_SWITCHES if switches.get(s) is True),
            "owner_signoff_required": "Flipping any switch is a Lane B PR with explicit owner sign-off",
        },
        "runners": {
            "mainnet_config_runner": cfg_runner,
            "active_testnet_runner": testnet_runner,
            "mainnet_runners_allowed": mainnet_runners,
            "alignment": alignment,
            "stack_omni_in_mainnet_runners": "stack_omni" in mainnet_runners,
            "note": ("The live-edge book families reach a venue only through stack_omni (testnet/paper). Day-1 mainnet "
                     "runs stack_core: align the testnet soak runner with the mainnet runner before arming."),
        },
        "mainnet_config": {"cap_usd": None if cap is None else _d2(cap),
                           "exch_stops": cfg.get("exch_stops") if isinstance(cfg.get("exch_stops"), bool) else None},
        "mainnet_armed_file_present": armed_present,
        "weekend_fade": {
            "status": "OWNER_APPROVED_2026-11-28_STEP_1_NOT_APPLIED",
            "current_size_pct_of_scored": "7", "step_1_pct": "25",
            "ramp": "25% -> 50% at 6 weeks -> 100% at 12 weeks",
            "automatic_step_down": "two weeks below -2% or drawdown above 10%",
            "unblock": "Dedicated Lane B config PR + owner go (paired with the O2 cascade and TWAP vetoes)",
        },
        "carry_sameday": {
            "status": "PHASE_A_GATE_BUILT_SWITCH_NOT_APPLIED",
            "module": "apex/carry_sameday_and_glide_study.py",
            "unblock": "Owner go + Lane B PR switching live carry to carry_sameday; Tokyo VPS",
        },
        "arm_mainnet_owner_checklist": [
            "Fund the APEX unified-mode HL account (three-plane isolation: never the Intafaced builder address)",
            "Approve an HL API agent wallet (agent can trade, cannot withdraw)",
            ("Sign off the 12 DR-required OMS switches (Lane B PR)"
             if sum(1 for s in DR_REQUIRED_SWITCHES if switches.get(s) is True) < len(DR_REQUIRED_SWITCHES) else
             "Done: the 12 DR-required OMS switches ship ON in the owner's signed launch posture (2026-12-01, PR #424)"),
            "Set exch_stops=true and confirm resting exchange stops on testnet",
            "Align runner: testnet soak runner == mainnet config runner (stack_core)",
            "24h clean testnet soak",
            "Fresh dry run (< 24h): python -m apex.live.mainnet --dry-run",
            "Readiness green: python -m apex.live.mainnet --check",
            "DR gate: DR1-DR8 all PASS",
            "Owner types ARM MAINNET $30,000 in the app, then starts the mainnet loop",
        ],
    }


def _expansion_section(repo_root: Path) -> dict[str, Any]:
    ea = repo_root / "mt5" / "APEX_Demo_ROC_Session_TripleSwap.mq5"

    def present(rel: str) -> bool:
        return (repo_root / rel).is_file()

    return {
        "mt5_demo": {
            "ea_path": "mt5/APEX_Demo_ROC_Session_TripleSwap.mq5",
            "ea_present": ea.is_file(),
            "ea_sha256_lf": _sha256_text_lf(ea),
            "venue": "IC Markets MT5 demo / MetaQuotes tester",
            "mode": "DEMO_TESTER_ONLY_NEVER_LIVE",
            "runbook": "docs/MT5_DEMO_GOLIVE_RUNBOOK.md",
            "router_only_sleeve": {"family_id": "MACRO_GOLD_SUPERATR", "venue": "mt5", "verdict": VERDICT_INCUBATING,
                                   "reason": "MT5 is demo/tester only; the live-edge book never marks XAUUSD"},
        },
        "deribit_rates_and_catbond": [
            {"id": "R1_USD_RATE_MAP", "module": "apex/rates/usd_rate_map.py", "present": present("apex/rates/usd_rate_map.py"),
             "status": "RECORDER_FIRST_TWO_WEEKS", "verdict": VERDICT_INCUBATING},
            {"id": "R2_DERIBIT_BOX_RATE_ARB", "module": "apex/strategies/synthetic_parity_arb.py",
             "present": present("apex/strategies/synthetic_parity_arb.py"),
             "status": "REGISTER_TRIAL_WITH_4_LEG_COST_MODEL_PAPER_FIRST", "verdict": VERDICT_INCUBATING},
            {"id": "VOL_PREMIUM_CATBOND", "module": "apex/vol_premium_catbond.py", "present": present("apex/vol_premium_catbond.py"),
             "status": "RE_REGISTER_ON_REAL_DERIBIT_DATA_WITH_WING_HEDGE", "verdict": VERDICT_INCUBATING},
        ],
        "deribit_owner_unblocks": ["Deribit account (offshore, not OCC-cleared: cap counterparty exposure)",
                                   "Two weeks of R1 recorder data before any R2 trial"],
        "prediction_weather": [
            {"id": "WEATHER_MARKETS", "module": "apex/weather_markets.py", "present": present("apex/weather_markets.py"),
             "status": "RESEARCH_CALIBRATION_AGAINST_FORECAST_ENSEMBLES", "verdict": VERDICT_INCUBATING},
            {"id": "PREDICTION_WEATHER_LIVE_EDGE", "module": "apex/prediction_weather_live_edge.py",
             "present": present("apex/prediction_weather_live_edge.py"),
             "status": "SHADOW_ONLY", "verdict": VERDICT_INCUBATING},
        ],
        "prediction_owner_unblocks": ["Kalshi needs a US entity; Polymarket has country limits: owner jurisdiction decision"],
    }


def _launch_sequence(fleet: Mapping[str, Any], families: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    tokyo = next(h for h in fleet["hosts"] if h["host_id"] == TOKYO)
    euus = next(h for h in fleet["hosts"] if h["host_id"] == EU_US)
    hl_ready = [f["family_id"] for f in families
                if f["launch_tier"] == TIER_HL_NATIVE_ALPHA and f["promotion_verdict"] in LAUNCH_READY_VERDICTS]
    return [
        {"order": 1, "t_offset_h": 0, "step_id": "T0_ZERO_CAP_TOKYO", "host": TOKYO,
         "title": "Zero-collateral Tokyo: sealed MEV kit + Day-1 HyperEVM bots (dry-run soak starts)",
         "commands": [tokyo["preflight_command"], tokyo["plan_command"], tokyo["day1_supervisor_command"]],
         "go_no_go": ["launch lock VERIFIED 18/18 + pinned bytecode", "all default *_ARMED = 0", "GLOBAL_HALT absent",
                      "Telegram /halt all tested end to end"],
         "owner_actions": list(_MEV_UNBLOCKS), "requires_owner_approval": True},
        {"order": 2, "t_offset_h": 2, "step_id": "T2_ZERO_CAP_SOLANA_EU_US", "host": EU_US,
         "title": "Zero-collateral Solana speed stack on EU/US VPS (dry-run shadow; no live path in this build)",
         "commands": [euus["preflight_command"], euus["plan_command"], euus["day1_supervisor_command"]],
         "go_no_go": ["SOL RPC + Jito env names SET", "SOL_JITO_LIVE_ARMED=0 and MEME_JITO_LIVE_ARMED=0"],
         "owner_actions": list(_SOL_UNBLOCKS), "requires_owner_approval": True},
        {"order": 3, "t_offset_h": 4, "step_id": "T4_CROSS_VENUE_FUNDING_ARB", "host": TOKYO,
         "title": "Cross-venue funding arb HL + Binance/Bybit (Day-1 pilot 5000 USD, ceiling 30000 USD)",
         "commands": ["python -m apex.tomorrow_launch_orchestrator --json"],
         "go_no_go": ["per-venue margin <= 80%", "margin defense GREEN", "HL funding below the 0.40%/h emergency stop",
                      "carry_exec production promotion merged (Lane B) and owner ARMED record present"],
         "owner_actions": list(_XARB_UNBLOCKS), "requires_owner_approval": True},
        {"order": 4, "t_offset_h": 6, "step_id": "T6_HL_NATIVE_AND_CORE_MAINNET", "host": TOKYO,
         "title": "Core HL mainnet $30,000 pilot (stack_core) + HL-native launch-ready families after Lane B routing",
         "launch_ready_hl_native_families": hl_ready,
         "commands": ["python -m apex.live.mainnet --dry-run", "python -m apex.live.mainnet --check"],
         "go_no_go": ["12 DR-required switches signed off", "exch_stops=true", "24h clean testnet soak",
                      "DR1-DR8 PASS", "runner aligned"],
         "owner_actions": list(_HL_NATIVE_UNBLOCKS), "requires_owner_approval": True},
        {"order": 5, "t_offset_h": 24, "step_id": "T24_MT5_DEMO_AND_MULTICHAIN", "host": "BOTH",
         "title": "MT5 demo EA (tester/demo only) + Week-2 Sui/EVM expansion bots in dry-run + Deribit R1 recorder",
         "commands": [tokyo["full_host_dry_run_command"]],
         "go_no_go": ["24h of clean Day-1 telemetry", "no breaker or HALT trips"],
         "owner_actions": ["Per-chain private RPCs for Week-2 bots", "Deribit account", "MT5 demo login only"],
         "requires_owner_approval": True},
    ]


# ---------------------------------------------------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------------------------------------------------
def _disarm_evidence(repo_root: Path, core: Mapping[str, Any], fleet: Mapping[str, Any]) -> dict[str, Any]:
    # Only what arms a live path counts here. The OMS switches arm nothing (mainnet trades only with state/mainnet/ARMED) and since the
    # owner's launch posture of 2026-12-01 19 of 21 ship ON, so "all 21 OFF" is no disarm evidence (core.oms_switches reports them).
    found, carry_capable = _ast_constant(repo_root / "apex" / "carry_exec" / "gate.py", "LIVE_ORDER_CAPABLE")
    evidence = {
        "mainnet_armed_file_absent": core["mainnet_armed_file_present"] is False,
        "fleet_default_armed_flags_all_zero": all(b["default_armed_all_zero"] for b in fleet["bots"]),
        "carry_exec_live_order_capable_false": found and carry_capable is False,
        "orchestrator_live_order_capable_false": LIVE_ORDER_CAPABLE is False,
    }
    return evidence


def build_tomorrow_launch_manifest(
    repo_root: Path | str | None = None,
    state_dir: Path | str | None = None,
    *,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Build the sealed launch manifest. Deterministic for a fixed repo, state directory and `now_ms`.

    `state_dir` is the directory that holds `paper/`, `tuesday_golive.json`, `mainnet/` and `testnet/` (default
    `<repo_root>/state`). Nothing is written and nothing is sent; `now_ms` defaults to the host wall clock.
    """
    root = Path(repo_root).resolve() if repo_root is not None else Path(__file__).resolve().parents[1]
    sdir = Path(state_dir).resolve() if state_dir is not None else root / "state"
    if now_ms is None:
        now_ms = time.time_ns() // 1_000_000
    if type(now_ms) is not int or now_ms < 0:
        raise ValueError("now_ms must be a non-negative int")

    fleet = _fleet_section(root, sdir, now_ms)
    book = _family_section(sdir, now_ms)
    core = _core_mainnet_section(root, sdir, now_ms)
    expansion = _expansion_section(root)
    families = book["families"]
    sequence = _launch_sequence(fleet, families)
    disarm = _disarm_evidence(root, core, fleet)

    counts = {v: sum(1 for f in families if f["promotion_verdict"] == v) for v in VALID_VERDICTS}
    profitable = [f["family_id"] for f in families
                  if f["live_paper_metrics"]["evidence_state"] in (EVIDENCE_LIVE, EVIDENCE_STALE)
                  and Decimal(f["live_paper_metrics"]["net_pnl_usd"]) > _ZERO]
    cap_sum = sum((Decimal(f["day1_risk_cap_usd"]) for f in families), _ZERO)
    summary = {
        "family_count": len(families),
        "legacy_label_family_count": LEGACY_FAMILY_LABEL_COUNT,
        "verdict_counts": counts,
        "zero_collateral_launch_ready_count": counts[VERDICT_READY_ZERO_COLLATERAL],
        "on_account_launch_ready_count": counts[VERDICT_READY_ON_ACCOUNT],
        "incubating_shadow_only_count": counts[VERDICT_INCUBATING],
        "auto_blocked_bleeder_count": counts[VERDICT_BLOCKED],
        "profitable_family_count": len(profitable),
        "profitable_families": profitable,
        "owner_armable_after_soak_families": [f["family_id"] for f in families if f["owner_armable_after_soak"]],
        "zero_collateral_bot_count": fleet["bot_count"],
        "tokyo_bot_count": sum(1 for b in fleet["bots"] if b["vps_host"] == TOKYO),
        "eu_us_bot_count": sum(1 for b in fleet["bots"] if b["vps_host"] == EU_US),
        "bots_with_live_path_in_this_build": [b["bot_id"] for b in fleet["bots"]
                                              if b["live_path_in_this_build"] == LIVE_PATH_SEALED],
        "launch_lock_status": fleet["launch_lock"]["status"],
        "kill_switch_verdict": fleet["kill_switch"]["verdict"],
        "book_evidence_state": book["book"]["evidence_state"],
        "sum_family_day1_risk_caps_usd": _d2(cap_sum),
        "day1_caps_note": "HL-native caps are per-ticket sub-limits inside the 30000 USD core pilot, not extra capital",
        "all_live_paths_currently_disarmed": all(disarm.values()),
        "disarm_evidence": disarm,
    }
    manifest: dict[str, Any] = {
        "schema": SCHEMA,
        "engine_version": ENGINE_VERSION,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "now_ms": now_ms,
        "now_utc": _ms_to_iso(now_ms),
        "zero_collateral_launch_fleet": fleet,
        "twenty_family_launch_book": book,
        "core_funded_mainnet_track": core,
        "multi_venue_and_demo_expansion": expansion,
        "launch_sequence_checklist": sequence,
        "summary": summary,
    }
    manifest = _plain(manifest)
    _assert_clean(manifest)
    manifest["snapshot_sha256"] = _sha256(manifest)
    return manifest


def verify_tomorrow_launch_manifest(manifest: Any) -> bool:
    """True only for an untampered manifest whose safety invariants and promotion verdicts are consistent."""
    try:
        if not isinstance(manifest, Mapping):
            return False
        payload = dict(manifest)
        claimed = payload.pop("snapshot_sha256", None)
        if not isinstance(claimed, str) or not _SHA256_HEX.fullmatch(claimed):
            return False
        if (payload.get("schema") != SCHEMA or payload.get("execution_mode") != EXECUTION_MODE
                or payload.get("paper_shadow_only") is not True or payload.get("live_order_capable") is not False):
            return False
        _assert_clean(payload)
        families = payload["twenty_family_launch_book"]["families"]
        ids = [f["family_id"] for f in families]
        if ids != list(FAMILY_IDS):
            return False
        for fam in families:
            verdict = fam["promotion_verdict"]
            if verdict not in VALID_VERDICTS or fam["live_today"] is not False:
                return False
            metrics = fam["live_paper_metrics"]
            if verdict in LAUNCH_READY_VERDICTS:
                if (fam["family_id"] in STICKY_BLEEDER_BLOCKLIST or fam["family_id"] in PINNED_INCUBATING
                        or Decimal(metrics["net_pnl_usd"]) <= _ZERO or Decimal(metrics["bandit_scale"]) < Decimal("1")
                        or metrics["evidence_state"] != EVIDENCE_LIVE):
                    return False
            elif fam["day1_risk_cap_usd"] != "0.00":
                return False
            if fam["family_id"] in STICKY_BLEEDER_BLOCKLIST and verdict != VERDICT_BLOCKED:
                return False
        summary = payload["summary"]
        for verdict in VALID_VERDICTS:
            if summary["verdict_counts"][verdict] != sum(1 for f in families if f["promotion_verdict"] == verdict):
                return False
        if summary["all_live_paths_currently_disarmed"] is not all(summary["disarm_evidence"].values()):
            return False
        if [b["bot_id"] for b in payload["zero_collateral_launch_fleet"]["bots"]] != list(FLEET_BOT_IDS):
            return False
        return hmac.compare_digest(claimed, _sha256(payload))
    except (KeyError, TypeError, ValueError, AttributeError, InvalidOperation, RecursionError):
        return False


def _write_atomic(path: Path, text: str) -> None:
    lowered = path.as_posix().lower()
    if "/state/mainnet/" in lowered or lowered.startswith("state/mainnet/") or path.suffix != ".json":
        raise ValueError("refusing to write: output must be a .json file outside state/mainnet")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tomorrow_launch.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _text_summary(m: Mapping[str, Any]) -> str:
    s = m["summary"]
    lines = [
        f"APEX tomorrow launch manifest ({m['now_utc']}) sha256={m['snapshot_sha256'][:16]}",
        f"  families: {s['family_count']} (legacy label {s['legacy_label_family_count']}) | book evidence: {s['book_evidence_state']}",
        f"  verdicts: {json.dumps(s['verdict_counts'], sort_keys=True)}",
        f"  profitable: {s['profitable_family_count']} | owner-armable after soak: {', '.join(s['owner_armable_after_soak_families']) or 'none'}",
        f"  bots: {s['zero_collateral_bot_count']} (Tokyo {s['tokyo_bot_count']}, EU/US {s['eu_us_bot_count']}) | "
        f"launch lock: {s['launch_lock_status']} | kill switch: {s['kill_switch_verdict']}",
        f"  all live paths disarmed: {s['all_live_paths_currently_disarmed']}",
    ]
    for fam in m["twenty_family_launch_book"]["families"]:
        pm = fam["live_paper_metrics"]
        lines.append(f"    {fam['family_id']:<30} {fam['promotion_verdict']:<30} net={pm['net_pnl_usd']:>10} "
                     f"bandit={pm['bandit_scale']} cap={fam['day1_risk_cap_usd']}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m apex.tomorrow_launch_orchestrator",
                                     description="Read-only tomorrow launch manifest (never arms, never sends).")
    parser.add_argument("--json", action="store_true", help="print the full manifest as JSON")
    parser.add_argument("--root", default=None, help="repository root (default: this checkout)")
    parser.add_argument("--state-dir", default=None, help="state directory (default: <root>/state)")
    parser.add_argument("--now-ms", type=int, default=None, help="fixed clock in epoch ms (deterministic output)")
    parser.add_argument("--out", default=None, help="write the manifest JSON here (relative to --root)")
    args = parser.parse_args(argv)
    try:
        manifest = build_tomorrow_launch_manifest(args.root, args.state_dir, now_ms=args.now_ms)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not verify_tomorrow_launch_manifest(manifest):
        print("error: manifest failed its own verification", file=sys.stderr)
        return 1
    text = json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False) + "\n"
    if args.out:
        root = Path(args.root).resolve() if args.root else Path(__file__).resolve().parents[1]
        out = Path(args.out)
        try:
            _write_atomic(out if out.is_absolute() else root / out, text)
        except (OSError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    if args.json:
        sys.stdout.write(text)
    else:
        print(_text_summary(manifest))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
