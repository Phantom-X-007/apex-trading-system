"""APEX Wave 29-D (Pure Lane A): Total-Estate 550+ Engine Catalog & Live `state/paper/*` 22-Book Telemetry Harvester.

Strictly read-only, offline, zero-secret, viewer-safe observability engine that eliminates
visibility gaps across APEX's entire codebase and live paper-book estate:

1. **Full-Estate AST Module Cataloger (`catalog_apex_estate(repo_root)`):**
   - Walks `apex/` (excluding vendored 3rd-party code under `apex/vendor/`), all 11
     standalone bot directories, and `rust/` (`rust_speed_stack`) via pure AST / static
     inspection — NEVER executes arbitrary files, NEVER imports `apex.live.*`, and NEVER
     reads secret files, `.env*`, keys, or PowerShell launchers (`run.ps1`).
   - Classifies ALL 550+ modules across the 15 canonical estate domains:
     `strategies`, `fund`, `alpha`, `micro`, `options`, `rates`, `sessions`, `liq_desk`,
     `meme_desk`, `ground_truth`, `risk`, `execution`, `live_lane_b_readonly_count`,
     `standalone_bots`, `rust_speed_stack` (plus `core_platform` for non-Lane-B app/data/ops
     support modules so zero modules are ever dropped).
   - Detects `PAPER_SHADOW_ONLY`, `LIVE_ORDER_CAPABLE`, `EXECUTION_MODE`, `SCHEMA`,
     `decimal.Decimal` usage, and computes the full cross-module AST import connectivity graph.

2. **Live `state/paper/*` 22-Book Telemetry Harvester (`harvest_live_paper_books(state_dir, now_utc=None)`):**
   - Strictly read-only scan of `state/paper/*` JSON, JSONL, and CSV summaries/books.
   - NEVER reads `.ps1`, `.env*`, keys, certificates, locks, or secret files, and refuses
     any path resolving into `state/mainnet`.
   - Parses all money, equity, PnL, return %, and age figures with exact `decimal.Decimal`
     (fail-closed on corrupt JSON, duplicate keys, `NaN`/`Infinity`, or malformed types).
   - Classifies every book as `LIVE_FRESH`, `STALE`, `EMPTY_OR_OFFLINE`, or `DATA_CORRUPT`.
   - Masks any `0x` EVM addresses, Base58 Solana addresses, URLs, tokens, or raw host paths.
   - Degrades gracefully on clean CI environments where `state/paper/` does not exist.

3. **Canonical Viewer-Safe Snapshot (`build_total_estate_snapshot(repo_root=None, state_dir=None)`):**
   - Emits schema `"apex.total_estate_catalog.v1"` sealed with a deterministic SHA-256
     digest (`integrity_sha256` / `snapshot_sha256`), ready for Control Center `v21.12.0`.

Safety Posture:
  - `PAPER_SHADOW_ONLY = True`
  - `LIVE_ORDER_CAPABLE = False`
  - `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`
"""
from __future__ import annotations

import argparse
import ast
import csv
import hashlib
import hmac
import io
import json
import math
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

# ---------------------------------------------------------------------------
# Constitutional Safety & Schema Constants
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.total_estate_catalog.v1"
TARGET_CONTROL_CENTER_VERSION: str = "21.12.0"

EXPECTED_PAPER_BOOK_COUNT: int = 22
DEFAULT_STALE_AFTER_MINUTES: Decimal = Decimal("120.00")
MAX_FUTURE_SKEW_MINUTES: Decimal = Decimal("5.00")
MAX_TELEMETRY_FILE_BYTES: int = 16 * 1024 * 1024
MAX_SOURCE_FILE_BYTES: int = 8 * 1024 * 1024

_Q2 = Decimal("0.01")
_Q4 = Decimal("0.0001")
_ZERO = Decimal("0")
_HUNDRED = Decimal("100")

# Canonical 15 estate domains required by Wave 29-D (+ core_platform for app/data/ops glue)
ESTATE_DOMAINS: Tuple[str, ...] = (
    "strategies",
    "fund",
    "alpha",
    "micro",
    "options",
    "rates",
    "sessions",
    "liq_desk",
    "meme_desk",
    "ground_truth",
    "risk",
    "execution",
    "live_lane_b_readonly_count",
    "standalone_bots",
    "rust_speed_stack",
)

ALL_ESTATE_DOMAINS: Tuple[str, ...] = ESTATE_DOMAINS + ("core_platform",)

HEALTH_LIVE_FRESH: str = "LIVE_FRESH"
HEALTH_STALE: str = "STALE"
HEALTH_EMPTY_OR_OFFLINE: str = "EMPTY_OR_OFFLINE"
HEALTH_DATA_CORRUPT: str = "DATA_CORRUPT"

ALL_HEALTH_STATUSES: Tuple[str, ...] = (
    HEALTH_LIVE_FRESH,
    HEALTH_STALE,
    HEALTH_EMPTY_OR_OFFLINE,
    HEALTH_DATA_CORRUPT,
)

# Canonical 22 APEX paper books under state/paper/*
CANONICAL_PAPER_BOOKS: Tuple[str, ...] = (
    "grand_main_stack",
    "live_edge_book",
    "carry_book",
    "omni_market_stack",
    "unified_real_stack",
    "live_marathon",
    "multi_sleeve_stack",
    "master_all_stacks",
    "specialist_matrix",
    "edge_scanner",
    "xarb_engine",
    "onchain_mev",
    "hyperlend_keeper",
    "solana_jito_extractor",
    "bubblemap_alpha",
    "max_profit_blueprint",
    "mev_bot",
    "mev_measured",
    "sol_jito_bot",
    "meme_jito_bot",
    "usd_rate_map",
    "weather_markets",
)

# Standalone bot directories (all 11 bots)
STANDALONE_BOT_DIRS: Tuple[str, ...] = (
    "mev_bot",
    "sui_mev_bot",
    "keepers_evm",
    "evm_hidden_edges_bot",
    "univ4_fluid_bot",
    "oracle_rebase_bot",
    "pga_gas_optimizer",
    "sol_jito_bot",
    "meme_jito_bot",
    "stablecoin_depeg_bot",
    "hypercore_evm_arb",
)

# Read-only mirror of Lane B boundaries from scripts/check_lane_guard.py
LANE_B_EXACT: frozenset[str] = frozenset({
    # 16 live money, execution, risk, durable I/O & ledger files
    "apex/live/mainnet.py",
    "apex/live/stack_testnet.py",
    "apex/live/stack_exec.py",
    "apex/live/hl_core_exec.py",
    "apex/live/order_gate.py",
    "apex/live/inflight.py",
    "apex/live/reconcile.py",
    "apex/live/exch_stops.py",
    "apex/live/dynamic.py",
    "apex/live/restart_on_boot.py",
    "apex/desk/execution.py",
    "apex/desk/risk.py",               # imported directly by hl_core_exec.py, mainnet.py & desk/execution.py
    "apex/ratelimit.py",
    "apex/risk_guardrails.py",
    "apex/fsutil.py",
    "apex/fund/ledger.py",
    "apex/fund/ledger_verify.py",
    # Live runner registry, switches, security, auth & protected research gates
    "apex/live/oms_switches.py",
    "apex/execution/brokers.py",       # CCXT/MT5 order & protective stop execution
    "apex/singleton.py",               # OS process locks for mainnet/testnet/keepalive loops
    "apex/core_bridge.py",             # FFI bridge to rust/apex-core rounding & order kernels
    "apex/version_guard.py",           # refuses to sign with an untested ccxt (mainnet signer)
    "apex/compact.py",                 # rewrites recorded tape/outcome data in place
    "requirements.lock",               # pinned dependency supply chain (moves with TESTED_CCXT)
    "apex/runner_names.py",
    "apex/app/server.py",
    "apex/app/controls.py",            # arms mainnet, sets cap_usd, writes HALT/FLATTEN
    "apex/security_audit.py",
    "apex/trials.py",
    "docs/HL_EDGE.md",
    # Protected active runners & launchers (AGENTS.md)
    "scripts/fund_tick.py",
    "scripts/keepalive.ps1",
    "scripts/install_all_tasks.ps1",
    "apex/research_jobs.py",
    # Production/mainnet deployment artifacts & desktop launcher
    "deploy/mainnet_start.py",
    "deploy/compose.yml",
    "deploy/Dockerfile",
    ".dockerignore",
    "deploy/caddy_apex_terminal.Caddyfile",
    "APEX Mainnet.bat",
    "deploy/fleet_supervisor.mjs",     # armed gas-floor watchdog & GLOBAL_HALT supervisor for live MEV fleet
    "deploy/multichain_route_cache_engine.mjs",  # top-level import of 5 Stage 1 live-signing runners
    "deploy/multiregion_vps_orchestrator.mjs",   # dynamic import() of deploy/fleet_supervisor.mjs
    # The lane guard, global pytest hooks, and the tests that ARE the gates cannot be weakened in a Lane A PR
    "scripts/check_lane_guard.py",
    "tests/conftest.py",
    "tests/test_lane_guard.py",
    "tests/test_live_reachability.py",
    "tests/test_runner_names.py",
    "tests/test_evidence_laneD.py",
})

LANE_B_PREFIXES: Tuple[str, ...] = (
    "apex/live/",      # whole folder: fast_watch, twin_exec, testnet_check, ... drive testnet/paper order flow
    "apex/carry_exec/",  # cross-venue Binance/HL carry executor & margin defense
    "rust/",           # compiled Rust HL rounding oracle & order-size kernels
    ".github/",        # workflows, actions, CODEOWNERS, dependabot, ...
    "mev_bot/",
    "contracts/",
    "deploy/systemd/", # production systemd service/timer units
    # Wave 58 Stage 1 live-signing bot folders (real keypair/EOA/V3/Jito signers land in PR-B7..B9).
    # hypercore_evm_arb/ and pga_gas_optimizer/ stay Lane A: read-only scanner / fee advisory, non-signing.
    "sui_mev_bot/",
    "keepers_evm/",
    "evm_hidden_edges_bot/",
    "univ4_fluid_bot/",
    "oracle_rebase_bot/",
    "stablecoin_depeg_bot/",
    "sol_jito_bot/",
    "meme_jito_bot/",
)

CORE_LIVE_16_FILES: frozenset[str] = frozenset({
    "apex/live/mainnet.py",
    "apex/live/stack_testnet.py",
    "apex/live/stack_exec.py",
    "apex/live/hl_core_exec.py",
    "apex/live/order_gate.py",
    "apex/live/inflight.py",
    "apex/live/reconcile.py",
    "apex/live/exch_stops.py",
    "apex/live/dynamic.py",
    "apex/live/restart_on_boot.py",
    "apex/desk/execution.py",
    "apex/ratelimit.py",
    "apex/risk_guardrails.py",
    "apex/fsutil.py",
    "apex/fund/ledger.py",
    "apex/fund/ledger_verify.py",
})

# Strict safety exclusions: NEVER read secrets, scripts, state, binaries, or vendored 3rd-party libs
EXCLUDED_DIR_NAMES: frozenset[str] = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "node_modules",
    "target",
    "artifacts",
    "cache",
    "out",
    "dist",
    "build",
    "state",
    "data",
    "logs",
    "reports",
    "test",
    "tests",
    "vendor",
})

EXCLUDED_FILE_NAMES: frozenset[str] = frozenset({
    "run.ps1",
    "viewers.json",
    "remote.json",
    "mainnet.env",
    "testnet.env",
    "package-lock.json",
    "cargo.lock",
    "global_halt",
    "halt",
    "flatten",
    "armed",
    "enabled",
    "token",
    "token.txt",
    "token.json",
    "secrets.json",
    "credentials.json",
})

FORBIDDEN_SUFFIXES: frozenset[str] = frozenset({
    ".ps1",
    ".bat",
    ".cmd",
    ".sh",
    ".env",
    ".key",
    ".pem",
    ".p12",
    ".pfx",
    ".jks",
    ".der",
    ".crt",
    ".cer",
    ".lock",
    ".parquet",
    ".joblib",
    ".pkl",
    ".pickle",
    ".sqlite",
    ".sqlite3",
    ".db",
    ".pyc",
    ".pyo",
    ".so",
    ".dll",
    ".exe",
})

BOT_SOURCE_SUFFIXES: frozenset[str] = frozenset({".mjs", ".js", ".cjs", ".py"})
SAFE_TELEMETRY_SUFFIXES: frozenset[str] = frozenset({".json", ".jsonl", ".csv"})

# Top-level apex/*.py domain classification maps
_DOMAIN_TOP_LEVEL_HINTS: Dict[str, Tuple[str, ...]] = {
    "options": (
        "options_hedger_engine",
        "options_ql",
        "vol_surface_engine",
        "vol_premium",
        "vol_premium_catbond",
        "vol_band",
        "vol_band_matched",
    ),
    "rates": (
        "treasury_yield_engine",
        "quiet_day_yield_extractors",
        "funding_basis_engine",
        "funding_monitor",
        "fullrate",
        "fullrate_study",
    ),
    "sessions": (
        "hour_season",
        "holiday_fade",
        "holiday_calendars_global",
        "rebalance_clock",
        "venue_calendar",
    ),
    "liq_desk": (
        "liq_squeeze_radar",
        "mev_liquidation_queue",
        "felix_cdp_liquidation_watcher",
        "cascade_fade",
        "oev_oracle_engine",
        "redstone_atom_bid_optimizer",
        "redstone_atom_oev_sim",
        "oracle_lag_and_rebase_arb_engine",
        "oracle_lead",
        "firepit_preliq_evc_engine",
        "hyperevm_arb_telemetry",
        "mev_gas_and_pga_game_theory",
        "mev_ops_telemetry",
        "mev_profit_optimizer",
        "multichain_dropin_pack",
        "multichain_mev_venue_scorer",
        "sui_ptb_zero_contract_engine",
        "univ4_and_fluid_flash_engine",
        "avalanche_xlayer_scanner",
        "zero_cap_fleet_ops",
        "zero_cap_meta_orchestrator",
        "zero_capital_orchestrator",
    ),
    "meme_desk": (
        "meme_shield",
        "meme_perps",
        "wallet_vetting_unified",
        "wallet_book",
        "copy_book",
        "whale_exit",
    ),
    "ground_truth": (
        "weather_markets",
        "prediction_arb_engine",
        "onchain_flow_engine",
        "flow_calendar_desk",
        "detective_funding_loops",
        "twap_lifecycle",
        "macro_event_vol_treasury_mesh",
        "intel_aggregator",
        "live_public_feeds",
        "live_recorders_suite",
    ),
    "risk": (
        "margin_tier_engine",
        "counterparty_credit_engine",
        "compliance_surveillance",
        "stress_committee",
        "factor_hedge_engine",
        "capital_scaling_engine",
        "stop_throttle_study",
        "regime_detector_engine",
        "regime_gate",
        "crowd_gate",
        "absorb_gate",
        "clone_guard",
        "profit_lock",
        "recovery",
        "adl",
        "event_blacklist",
        "dr_drill_verifier",
        "tuesday_golive_preflight",
        "tuesday_strategy_certifier",
        "telegram_killswitch_bot",
        "infra_resilience_monitor",
        "ops_incident_sentinel",
        "ops_sentinel",
        "ops_failover_manager",
    ),
    "execution": (
        "execution_alpha_optimizer",
        "tuesday_execution_alpha_engine",
        "tca_microstructure",
        "mm_quoting_engine",
        "maker_exec",
        "maker_46_243",
        "real_mm_and_speed_holes",
        "arb_router",
        "venue_sla_engine",
        "venue_profiles",
        "venue_recorder",
        "venue_measurement_recorders",
        "venues",
        "mt5_demo_desks",
        "exec_meter",
        "flow_mm",
        "xyz_mm",
        "leg_exits",
        "ops_reconcile",
        "telemetry_spine",
    ),
    "micro": (
        "tape_micro",
        "tape_timing",
        "tape_lab",
        "tape_learner",
        "tape_io",
        "twin_tape",
        "hl_depth",
        "hl_absorb",
        "hl_refill",
        "hl_flow",
        "hl_inflow",
        "hl_maker",
        "vp_delta",
        "lvn_reject",
        "scalp1m",
        "deep1m",
        "m1search",
        "round_numbers_maker_study",
        "lead_lag_maker_study",
    ),
    "alpha": (
        "alpha_combiner_engine",
        "factor_zoo",
        "factor_loop",
        "factors",
        "roc_reset",
        "buy_the_breakers",
        "shock_cross",
        "shocks",
        "lead_lag",
        "oi_div",
        "smc",
        "smc_confluence",
        "vwap_ema",
        "bayes_v2",
        "bayes_band_audit",
        "bayes_fresh2",
        "bayes_nonc",
        "lstm_v2",
        "throne_lstm",
        "kronos_fwd",
        "dispersion_rev",
        "move_fade",
        "listing_long",
        "lockup_short",
        "futures_delist",
        "fresh_flow",
        "declared_flow",
        "positioning",
        "trend_spread",
        "pairs_arb",
        "statarb",
        "statarb_band",
        "xyz_mom",
        "xyz_orb",
        "tv_gold",
    ),
    "fund": (
        "portfolio",
        "meta_alloc",
        "band_sizing",
        "evidence_sizing",
        "pyramid",
        "desk_books",
        "perp_book",
        "vault_book",
        "master_fund_compound_study",
        "master_couplings_engine",
        "estate_screen",
        "estate_full_telemetry_harvester",
        "stack_admission_calibrator",
        "ops_paper_marathon",
        "ops_go_live",
        "ops_audit",
    ),
}

_STEM_TO_DOMAIN: Dict[str, str] = {
    stem: dom
    for dom, stems in _DOMAIN_TOP_LEVEL_HINTS.items()
    for stem in stems
}

_SUBPKG_TO_DOMAIN: Dict[str, str] = {
    "strategies": "strategies",
    "fund": "fund",
    "alpha": "alpha",
    "micro": "micro",
    "options": "options",
    "rates": "rates",
    "sessions": "sessions",
    "liq_desk": "liq_desk",
    "meme_desk": "meme_desk",
    "ground_truth": "ground_truth",
    "risk": "risk",
    "execution": "execution",
    "desk": "execution",
    "trade": "execution",
    "live": "live_lane_b_readonly_count",
    "carry_exec": "live_lane_b_readonly_count",
    "backtest": "strategies",
    "sim": "strategies",
    "throne": "strategies",
    "gold_sar": "strategies",
    "nautilus_trial": "strategies",
    "ensemble": "alpha",
    "features": "alpha",
    "ml": "alpha",
    "validation": "risk",
    "research": "strategies",
    "app": "core_platform",
    "data": "core_platform",
    "core": "core_platform",
}

# Primary telemetry filenames ranked by authority inside state/paper/<book>/
_BOOK_PRIMARY_JSON_PRIORITY: Tuple[str, ...] = (
    "book_state.json",
    "paper_book_state.json",
    "summary.json",
    "latest.json",
    "forward_shadow_latest.json",
    "marathon_summary.json",
    "omni_stack_summary.json",
    "unified_stack_summary.json",
    "grand_main_summary.json",
    "specialist_matrix_summary.json",
    "status.json",
    "keeper_status.json",
    "paper_venue.json",
    "last_run.json",
)

# ---------------------------------------------------------------------------
# Redaction & Zero-Secret Viewer-Safe Patterns
# ---------------------------------------------------------------------------
_URL_RE = re.compile(r"""(?:https?|wss?|ftp)://[^\s<>"'\x60\\)\]}]+""", re.IGNORECASE)
_HEX64_RE = re.compile(r"\b0x[0-9a-fA-F]{64}\b")
_EVM_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]{40}\b")
_PEM_RE = re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END\s+[A-Z0-9 ]*PRIVATE KEY-----|$)")
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE)
_API_TOKEN_RE = re.compile(
    r"(?:\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b|\bgh[pousr]_[A-Za-z0-9]{16,}\b|\bAKIA[0-9A-Z]{16}\b)"
)
_KV_SECRET_RE = re.compile(
    r"""(?i)\b((?:[A-Z0-9_]*_)?(?:PRIVATE_KEY|API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|MNEMONIC|SEED_PHRASE|AUTH_HEADER))\s*([:=])\s*(['"]?)[^\s"',;}{]{6,}\3"""
)
# Base58 Solana/crypto public key / address pattern (32..44 Base58 chars, excluding snake/path tokens)
_BASE58_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9_/-])[1-9A-HJ-NP-Za-km-z]{32,44}(?![A-Za-z0-9_/-])")
_HOST_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\{1,2}(?:Users|Windows|Program Files|Temp)\\[^\s\"']+|"
    r"[A-Za-z]:/(?:Users|Windows|Program Files|Temp)/[^\s\"']+|"
    r"/(?:Users|home|root|var/tmp|tmp)/[^\s\"']+)"
)
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:private[_-]?key|secret|password|passwd|api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"auth[_-]?token|bearer|mnemonic|seed[_-]?phrase|cookie|rpc[_-]?url|ws[_-]?url|webhook|"
    r"wallet[_-]?addr|pubkey|signer|deployer[_-]?key|operator[_-]?key|agent[_-]?key|raw[_-]?url)"
)
_WALLET_KEY_HINT_RE = re.compile(r"(?i)(?:wallet|address|addr|pubkey|mint|owner|account|signer|deployer|operator)")


def _looks_like_base58_address(token: str) -> bool:
    """Return True if token matches a Base58 Solana/crypto address (32..44 chars)."""
    n = len(token)
    if n < 32 or n > 44:
        return False
    has_digit = any(ch.isdigit() for ch in token)
    has_upper = any("A" <= ch <= "Z" for ch in token)
    has_lower = any("a" <= ch <= "z" for ch in token)
    # Real Base58 pubkeys almost always mix digits & upper/lower; 43-44 chars with mixed case also qualify.
    if has_digit and (has_upper or has_lower):
        return True
    if n >= 40 and has_upper and has_lower:
        return True
    return False


def redact_viewer_text(text: str) -> str:
    """Strip URLs, private keys, API tokens, raw host paths, and mask 0x & Base58 addresses."""
    if not text:
        return ""
    out = _PEM_RE.sub("[REDACTED_PRIVATE_KEY]", text)
    out = _URL_RE.sub("[REDACTED_URL]", out)
    out = _BEARER_RE.sub("Bearer [REDACTED]", out)
    out = _API_TOKEN_RE.sub("[REDACTED_TOKEN]", out)
    out = _KV_SECRET_RE.sub(r"\1\2[REDACTED]", out)
    out = _HEX64_RE.sub("[REDACTED_HEX64]", out)
    out = _EVM_ADDR_RE.sub(lambda m: m.group(0)[:6] + "..." + m.group(0)[-4:], out)
    out = _BASE58_CANDIDATE_RE.sub(
        lambda m: (m.group(0)[:4] + "..." + m.group(0)[-4:]) if _looks_like_base58_address(m.group(0)) else m.group(0),
        out,
    )
    out = _HOST_PATH_RE.sub("<redacted-path>", out)
    return out


def sanitize_viewer_payload(obj: Any, *, _key_hint: str = "") -> Any:
    """Recursively sanitize arbitrary telemetry objects into viewer-safe JSON primitives."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"Non-finite Decimal in viewer payload: {obj!r}")
        return _decimal_str(obj)
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float in viewer payload: {obj!r}")
        return 0.0 if abs(obj) < 1e-15 else obj
    if isinstance(obj, str):
        cleaned = redact_viewer_text(obj)
        if _key_hint and _WALLET_KEY_HINT_RE.search(_key_hint):
            s = cleaned.strip()
            if len(s) >= 20 and "..." not in s and not s.startswith("[REDACTED"):
                cleaned = s[:4] + "..." + s[-4:]
        return cleaned
    if isinstance(obj, Mapping):
        clean_map: Dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if _SENSITIVE_KEY_RE.search(ks):
                continue
            clean_map[ks] = sanitize_viewer_payload(v, _key_hint=ks)
        return clean_map
    if isinstance(obj, (list, tuple)):
        return [sanitize_viewer_payload(item, _key_hint=_key_hint) for item in obj]
    return redact_viewer_text(str(obj))


def _assert_viewer_safe_payload(payload_without_hash: Mapping[str, Any]) -> None:
    """Fail closed if any secret, URL, full 0x/Base58 address, or raw host path remains."""
    raw = canonical_json(payload_without_hash)
    if _URL_RE.search(raw):
        raise ValueError("Viewer safety violation: raw URL detected in snapshot output")
    if _HEX64_RE.search(raw):
        raise ValueError("Viewer safety violation: 0x64 hex secret pattern detected in snapshot output")
    if _EVM_ADDR_RE.search(raw):
        raise ValueError("Viewer safety violation: unmasked 0x EVM address detected in snapshot output")
    if _PEM_RE.search(raw) or _API_TOKEN_RE.search(raw) or _BEARER_RE.search(raw):
        raise ValueError("Viewer safety violation: secret credential pattern detected in snapshot output")
    if _HOST_PATH_RE.search(raw):
        raise ValueError("Viewer safety violation: raw OS host path detected in snapshot output")
    for m in _BASE58_CANDIDATE_RE.finditer(raw):
        tok = m.group(0)
        if _looks_like_base58_address(tok):
            raise ValueError("Viewer safety violation: unmasked Base58 address detected in snapshot output")


# ---------------------------------------------------------------------------
# Strict Decimal, Timestamp & Canonical JSON Helpers
# ---------------------------------------------------------------------------
def _decimal_str(val: Decimal, *, places: Optional[Decimal] = None) -> str:
    if not isinstance(val, Decimal) or not val.is_finite():
        raise ValueError(f"Non-finite Decimal: {val!r}")
    q = val.quantize(places, rounding=ROUND_HALF_UP) if places is not None else val
    if q == _ZERO:
        if places == _Q2:
            return "0.00"
        if places == _Q4:
            return "0.0000"
        return "0"
    text = format(q, "f")
    return text


def _parse_decimal_strict(val: Any) -> Optional[Decimal]:
    """Parse exact finite Decimal; returns None for absent values and raises ValueError on corrupt values."""
    if val is None:
        return None
    if isinstance(val, bool):
        raise ValueError(f"Boolean is not a valid Decimal number: {val!r}")
    if isinstance(val, Decimal):
        if not val.is_finite():
            raise ValueError(f"Non-finite Decimal: {val!r}")
        return _ZERO if val == _ZERO else val
    if isinstance(val, int):
        return Decimal(val)
    if isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"Non-finite float: {val!r}")
        d = Decimal(repr(val))
        return _ZERO if d == _ZERO else d
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        # Strip optional leading $ or trailing % or thousands commas cautiously
        cleaned = s.replace(",", "")
        if cleaned.startswith("$"):
            cleaned = cleaned[1:].strip()
        if cleaned.endswith("%"):
            cleaned = cleaned[:-1].strip()
        try:
            d = Decimal(cleaned)
        except InvalidOperation as exc:
            raise ValueError(f"Malformed numeric string: {val!r}") from exc
        if not d.is_finite():
            raise ValueError(f"Non-finite Decimal string: {val!r}")
        return _ZERO if d == _ZERO else d
    raise ValueError(f"Unsupported numeric type: {type(val).__name__}")


def _to_json_clean(obj: Any) -> Any:
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, Decimal):
        return _decimal_str(obj)
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float in canonical JSON: {obj!r}")
        return 0.0 if abs(obj) < 1e-15 else obj
    if isinstance(obj, str):
        return obj
    if isinstance(obj, Mapping):
        return {str(k): _to_json_clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_json_clean(v) for v in obj]
    raise TypeError(f"Unsupported type for canonical JSON: {type(obj).__name__}")


def canonical_json(obj: Any) -> str:
    """Serialize deterministically to strict RFC-8259 ASCII JSON (`allow_nan=False`)."""
    return json.dumps(
        _to_json_clean(obj),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def compute_snapshot_sha256(snapshot: Mapping[str, Any]) -> str:
    body = {k: v for k, v in snapshot.items() if k not in ("integrity_sha256", "snapshot_sha256")}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def verify_snapshot_integrity(snapshot: Mapping[str, Any]) -> bool:
    expected = snapshot.get("integrity_sha256") or snapshot.get("snapshot_sha256")
    if not isinstance(expected, str) or len(expected) != 64:
        return False
    actual = compute_snapshot_sha256(snapshot)
    return hmac.compare_digest(actual, expected)


def _coerce_utc_datetime(val: Any) -> Optional[datetime]:
    """Parse UTC datetime from datetime, ISO-8601 string, or epoch seconds/ms."""
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.astimezone(timezone.utc) if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
    if isinstance(val, bool):
        raise ValueError("Boolean is not a valid timestamp")
    if isinstance(val, (int, float, Decimal)):
        num = _parse_decimal_strict(val)
        if num is None:
            return None
        f = float(num)
        if not math.isfinite(f) or f < 946_684_800:  # before 2000-01-01
            raise ValueError(f"Invalid epoch timestamp: {val!r}")
        if f >= 1e17:
            f = f / 1e9
        elif f >= 1e14:
            f = f / 1e6
        elif f >= 1e11:
            f = f / 1e3
        return datetime.fromtimestamp(f, tz=timezone.utc)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        # Numeric string timestamp
        if re.fullmatch(r"\d+(?:\.\d+)?", s):
            return _coerce_utc_datetime(Decimal(s))
        norm = s.replace("Z", "+00:00")
        if " " in norm and "T" not in norm:
            norm = norm.replace(" ", "T", 1)
        try:
            dt = datetime.fromisoformat(norm)
        except ValueError as exc:
            try:
                dt = datetime.fromisoformat(norm[:19])
            except ValueError:
                raise ValueError(f"Malformed ISO timestamp: {val!r}") from exc
        return dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    raise ValueError(f"Unsupported timestamp type: {type(val).__name__}")


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Strict Read-Only Path Guards
# ---------------------------------------------------------------------------
def _is_forbidden_source_rel(rel: Path) -> bool:
    parts = [p.lower() for p in rel.parts]
    if parts and parts[0] in {"data", "state", "logs", "reports", "tests", "test"}:
        return True
    # Allow Python package `apex/data/*` while excluding runtime data dirs anywhere else.
    inner_dirs = parts[:-1]
    if len(parts) >= 3 and parts[0] == "apex" and parts[1] == "data":
        inner_dirs = [parts[0], *parts[2:-1]]
    if any(part in EXCLUDED_DIR_NAMES for part in inner_dirs):
        return True
    name = rel.name.lower()
    if name in EXCLUDED_FILE_NAMES:
        return True
    if name.startswith(".env") or name.endswith(".env") or ".env." in name:
        return True
    if name.startswith("token") and rel.suffix.lower() in {"", ".txt", ".json", ".key", ".dat"}:
        return True
    if "secret" in name or "credential" in name or "private_key" in name:
        return True
    if rel.suffix.lower() in FORBIDDEN_SUFFIXES:
        return True
    return False


def _is_forbidden_telemetry_file(path: Path) -> bool:
    name = path.name.lower()
    if name in EXCLUDED_FILE_NAMES:
        return True
    if name.startswith(".") or name.startswith("_"):
        return True
    if name.startswith(".env") or name.endswith(".env") or ".env." in name:
        return True
    if name.startswith("token"):
        return True
    if "secret" in name or "credential" in name or "private_key" in name:
        return True
    if path.suffix.lower() not in SAFE_TELEMETRY_SUFFIXES:
        return True
    return False


def _is_inside_mainnet_state(path: Path) -> bool:
    parts = [p.lower() for p in path.parts]
    for i in range(len(parts) - 1):
        if parts[i] == "state" and parts[i + 1] == "mainnet":
            return True
    return False


def _read_bounded_text(path: Path, max_bytes: int) -> str:
    size = path.stat().st_size
    if size > max_bytes:
        raise ValueError(f"File exceeds safe size limit ({size} > {max_bytes})")
    with path.open("rb") as fh:
        raw = fh.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError("File grew beyond safe size limit")
    return raw.decode("utf-8", errors="replace")


def _strict_json_loads(raw_text: str) -> Any:
    def _no_dup_pairs(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f"Duplicate JSON key: {k!r}")
            out[k] = v
        return out

    def _reject_const(token: str) -> Any:
        raise ValueError(f"Non-finite JSON constant rejected: {token!r}")

    return json.loads(raw_text, object_pairs_hook=_no_dup_pairs, parse_constant=_reject_const)


# ---------------------------------------------------------------------------
# 1. Full-Estate AST Module Cataloger (`catalog_apex_estate`)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class EstateModuleRecord:
    module_name: str
    rel_path: str
    domain: str
    language: str
    lane: str
    paper_shadow_only: Optional[bool]
    live_order_capable: Optional[bool]
    execution_mode: Optional[str]
    schema: Optional[str]
    uses_decimal: bool
    imports_apex_live: bool
    parse_ok: bool
    line_count: int
    internal_imports: Tuple[str, ...]

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["internal_imports"] = list(self.internal_imports)
        return d


def _classify_lane(rel_posix: str) -> str:
    if rel_posix in LANE_B_EXACT or rel_posix.startswith(LANE_B_PREFIXES):
        return "LANE_B"
    return "LANE_A"


def _classify_domain(rel_posix: str, language: str) -> str:
    if language == "rust" or rel_posix.startswith("rust/"):
        return "rust_speed_stack"
    top_dir = rel_posix.split("/", 1)[0]
    if top_dir in STANDALONE_BOT_DIRS:
        return "standalone_bots"
    if rel_posix in LANE_B_EXACT or rel_posix.startswith(("apex/live/", "apex/carry_exec/")):
        return "live_lane_b_readonly_count"
    parts = rel_posix.split("/")
    if len(parts) >= 3 and parts[0] == "apex":
        sub = parts[1]
        return _SUBPKG_TO_DOMAIN.get(sub, "core_platform")
    if len(parts) == 2 and parts[0] == "apex":
        stem = Path(parts[1]).stem
        if stem in _STEM_TO_DOMAIN:
            return _STEM_TO_DOMAIN[stem]
        if any(tok in stem for tok in ("hl_", "fade_", "carry", "strat", "chassis", "combine", "broad", "cap_", "peak_")):
            return "strategies"
        if any(tok in stem for tok in ("audit", "report", "dashboard", "cli", "catalog", "workbench", "replay", "registry", "config", "system", "sysmem", "netfix", "http_", "runtime", "rust_build", "alert_", "bot_rules", "data_contracts", "provider_audit", "pit_audit", "rule_events", "idea_", "universe", "per_market", "corr_map", "netcause", "forward_bars", "gate_recorder", "volume_layer", "exit_learn", "outcome_")):
            return "core_platform"
        return "strategies"
    return "core_platform"


def _rel_path_to_module_name(rel_posix: str, language: str) -> str:
    if language == "python" and rel_posix.endswith(".py"):
        no_ext = rel_posix[:-3]
        if no_ext.endswith("/__init__"):
            no_ext = no_ext[: -len("/__init__")]
        return no_ext.replace("/", ".")
    return rel_posix


def _resolve_internal_apex_target(mod_name: str, known_modules: Set[str]) -> Optional[str]:
    if not mod_name.startswith("apex"):
        return None
    if mod_name in known_modules:
        return mod_name
    parts = mod_name.split(".")
    while len(parts) > 1:
        parts.pop()
        cand = ".".join(parts)
        if cand in known_modules:
            return cand
    return None


def _inspect_python_module_ast(
    src: str,
    rel_posix: str,
    module_name: str,
) -> Dict[str, Any]:
    """Static AST inspection of a Python file (zero code execution)."""
    lines = src.splitlines()
    facts: Dict[str, Any] = {
        "parse_ok": True,
        "paper_shadow_only": None,
        "live_order_capable": None,
        "execution_mode": None,
        "schema": None,
        "uses_decimal": False,
        "imports_apex_live": False,
        "raw_apex_imports": [],
        "line_count": len(lines),
    }
    try:
        tree = ast.parse(src, filename=rel_posix)
    except SyntaxError:
        facts["parse_ok"] = False
        return facts

    for stmt in tree.body:
        names: List[str] = []
        val: Optional[ast.AST] = None
        if isinstance(stmt, ast.Assign):
            names = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
            val = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            names = [stmt.target.id]
            val = stmt.value
        for name in names:
            low = name.lower()
            if isinstance(val, ast.Constant):
                if low == "paper_shadow_only" and isinstance(val.value, bool):
                    facts["paper_shadow_only"] = val.value
                elif low == "live_order_capable" and isinstance(val.value, bool):
                    facts["live_order_capable"] = val.value
                elif low == "execution_mode" and isinstance(val.value, str):
                    facts["execution_mode"] = val.value
                elif low in ("schema", "schema_version") and isinstance(val.value, str) and facts["schema"] is None:
                    facts["schema"] = val.value

    if facts["paper_shadow_only"] is None and facts["execution_mode"] == "PAPER_SHADOW_ONLY":
        facts["paper_shadow_only"] = True

    pkg_parts = module_name.split(".")[:-1] if not rel_posix.endswith("/__init__.py") else module_name.split(".")
    raw_imports: Set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                nm = alias.name
                if nm == "decimal":
                    facts["uses_decimal"] = True
                if nm == "apex.live" or nm.startswith("apex.live."):
                    facts["imports_apex_live"] = True
                if nm == "apex" or nm.startswith("apex."):
                    raw_imports.add(nm)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level and node.level > 0:
                base = pkg_parts[: max(0, len(pkg_parts) - node.level + 1)]
                resolved_mod = ".".join(base + ([mod] if mod else []))
            else:
                resolved_mod = mod
            if resolved_mod == "decimal" or any(a.name == "Decimal" for a in node.names):
                facts["uses_decimal"] = True
            if resolved_mod == "apex.live" or resolved_mod.startswith("apex.live."):
                facts["imports_apex_live"] = True
            if resolved_mod == "apex" or resolved_mod.startswith("apex."):
                raw_imports.add(resolved_mod)
                for alias in node.names:
                    if alias.name != "*":
                        raw_imports.add(f"{resolved_mod}.{alias.name}")

    facts["raw_apex_imports"] = sorted(raw_imports)
    return facts


def _inspect_non_python_static(src: str, language: str) -> Dict[str, Any]:
    """Static regex-only metadata extraction for JS/MJS standalone bots and Rust kernels."""
    lines = src.splitlines()
    if language == "javascript":
        uses_dec = bool(re.search(r"\bBigInt\b|\bDecimal\b", src))
        live_cap = False if re.search(r"LIVE_ORDER_CAPABLE\s*[:=]\s*false", src, re.IGNORECASE) else None
        paper_only = True if re.search(r"PAPER_SHADOW_ONLY\s*[:=]\s*true|DRY_RUN", src, re.IGNORECASE) else None
        exec_mode = "DISARMED_BOT_DRY_RUN"
    else:  # rust
        uses_dec = bool(re.search(r"\bDecimal\b|\bi128\b|\bu128\b|\bi64\b", src))
        live_cap = False
        paper_only = True
        exec_mode = "RUST_SPEED_STACK_KERNEL"
    return {
        "parse_ok": True,
        "paper_shadow_only": paper_only,
        "live_order_capable": live_cap,
        "execution_mode": exec_mode,
        "schema": None,
        "uses_decimal": uses_dec,
        "imports_apex_live": False,
        "raw_apex_imports": [],
        "line_count": len(lines),
    }


def catalog_apex_estate(repo_root: Optional[Path | str] = None) -> Dict[str, Any]:
    """Safely catalog ALL 550+ APEX Python modules, 11 standalone bots, and Rust speed-stack via AST.

    Strictly read-only; never executes code, never imports `apex.live.*`, and never reads
    `.ps1`, `.env*`, keys, secrets, or `state/` files.
    """
    root = Path(repo_root).resolve() if repo_root is not None else Path(__file__).resolve().parents[1]
    if not root.is_dir():
        raise ValueError("Repository root does not exist or is not a directory")

    discovered_files: List[Tuple[Path, str, str]] = []
    seen_rel: Set[str] = set()
    vendor_excluded_count = 0
    skipped_secret_or_script_count = 0

    def _consider(path: Path, language: str) -> None:
        nonlocal skipped_secret_or_script_count
        if path.is_symlink() or not path.is_file():
            return
        try:
            resolved = path.resolve()
            resolved.relative_to(root)
        except ValueError:
            return
        rel = path.relative_to(root)
        if _is_forbidden_source_rel(rel):
            skipped_secret_or_script_count += 1
            return
        rel_posix = rel.as_posix()
        if rel_posix in seen_rel:
            return
        seen_rel.add(rel_posix)
        discovered_files.append((path, rel_posix, language))

    # 1. All non-vendor Python modules under apex/
    apex_dir = root / "apex"
    if apex_dir.is_dir() and not apex_dir.is_symlink():
        for p in sorted(apex_dir.rglob("*")):
            if p.is_symlink() or not p.is_file():
                continue
            rel = p.relative_to(root)
            parts_low = [x.lower() for x in rel.parts]
            if "vendor" in parts_low:
                if p.suffix.lower() == ".py":
                    vendor_excluded_count += 1
                continue
            if p.suffix.lower() != ".py":
                if _is_forbidden_source_rel(rel):
                    skipped_secret_or_script_count += 1
                continue
            if p.name == "__init__.py":
                continue
            _consider(p, "python")

    # 2. Standalone bot directories (11 bots)
    for bot_dir_name in STANDALONE_BOT_DIRS:
        bot_dir = root / bot_dir_name
        if not bot_dir.is_dir() or bot_dir.is_symlink():
            continue
        for p in sorted(bot_dir.rglob("*")):
            if p.is_symlink() or not p.is_file():
                continue
            rel = p.relative_to(root)
            if p.suffix.lower() not in BOT_SOURCE_SUFFIXES:
                if _is_forbidden_source_rel(rel):
                    skipped_secret_or_script_count += 1
                continue
            if p.name == "__init__.py":
                continue
            lang = "python" if p.suffix.lower() == ".py" else "javascript"
            _consider(p, lang)

    # 3. Rust speed stack (rust/)
    rust_dir = root / "rust"
    if rust_dir.is_dir() and not rust_dir.is_symlink():
        for p in sorted(rust_dir.rglob("*.rs")):
            _consider(p, "rust")

    discovered_files.sort(key=lambda item: item[1])

    # First pass: parse AST / static metadata
    known_python_modules: Set[str] = {
        _rel_path_to_module_name(rel_posix, lang)
        for _p, rel_posix, lang in discovered_files
        if lang == "python" and rel_posix.startswith("apex/")
    }

    temp_records: List[Tuple[str, str, str, str, str, Dict[str, Any]]] = []
    for path, rel_posix, lang in discovered_files:
        mod_name = _rel_path_to_module_name(rel_posix, lang)
        domain = _classify_domain(rel_posix, lang)
        lane = _classify_lane(rel_posix)
        try:
            src = _read_bounded_text(path, MAX_SOURCE_FILE_BYTES)
        except (OSError, ValueError):
            facts = {
                "parse_ok": False,
                "paper_shadow_only": None,
                "live_order_capable": None,
                "execution_mode": None,
                "schema": None,
                "uses_decimal": False,
                "imports_apex_live": False,
                "raw_apex_imports": [],
                "line_count": 0,
            }
        else:
            if lang == "python":
                facts = _inspect_python_module_ast(src, rel_posix, mod_name)
            else:
                facts = _inspect_non_python_static(src, lang)
        temp_records.append((mod_name, rel_posix, domain, lang, lane, facts))

    # Second pass: resolve internal cross-module connectivity graph
    records: List[EstateModuleRecord] = []
    module_to_domain: Dict[str, str] = {}
    in_degree: Dict[str, int] = {}
    out_degree: Dict[str, int] = {}
    domain_edge_matrix: Dict[str, Dict[str, int]] = {d: {} for d in ALL_ESTATE_DOMAINS}

    for mod_name, rel_posix, domain, lang, lane, _facts in temp_records:
        module_to_domain[mod_name] = domain
        if lang == "python" and rel_posix.startswith("apex/"):
            in_degree[mod_name] = 0
            out_degree[mod_name] = 0

    total_edges = 0
    cross_domain_edges = 0
    lane_a_importing_apex_live: List[str] = []

    for mod_name, rel_posix, domain, lang, lane, facts in temp_records:
        resolved_targets: Set[str] = set()
        if lang == "python" and rel_posix.startswith("apex/"):
            for raw_imp in facts["raw_apex_imports"]:
                target = _resolve_internal_apex_target(raw_imp, known_python_modules)
                if target and target != mod_name:
                    resolved_targets.add(target)
        sorted_targets = tuple(sorted(resolved_targets))

        if lang == "python" and rel_posix.startswith("apex/"):
            out_degree[mod_name] = len(sorted_targets)
            for tgt in sorted_targets:
                in_degree[tgt] = in_degree.get(tgt, 0) + 1
                total_edges += 1
                tgt_dom = module_to_domain.get(tgt, "core_platform")
                domain_edge_matrix[domain][tgt_dom] = domain_edge_matrix[domain].get(tgt_dom, 0) + 1
                if tgt_dom != domain:
                    cross_domain_edges += 1

        if lane == "LANE_A" and facts["imports_apex_live"]:
            lane_a_importing_apex_live.append(rel_posix)

        records.append(
            EstateModuleRecord(
                module_name=mod_name,
                rel_path=rel_posix,
                domain=domain,
                language=lang,
                lane=lane,
                paper_shadow_only=facts["paper_shadow_only"],
                live_order_capable=facts["live_order_capable"],
                execution_mode=facts["execution_mode"],
                schema=facts["schema"],
                uses_decimal=bool(facts["uses_decimal"]),
                imports_apex_live=bool(facts["imports_apex_live"]),
                parse_ok=bool(facts["parse_ok"]),
                line_count=int(facts["line_count"]),
                internal_imports=sorted_targets,
            )
        )

    # Aggregate domain & flag metrics
    domain_counts: Dict[str, int] = {d: 0 for d in ALL_ESTATE_DOMAINS}
    domain_decimal_counts: Dict[str, int] = {d: 0 for d in ALL_ESTATE_DOMAINS}
    domain_paper_shadow_counts: Dict[str, int] = {d: 0 for d in ALL_ESTATE_DOMAINS}
    domain_live_capable_false_counts: Dict[str, int] = {d: 0 for d in ALL_ESTATE_DOMAINS}
    domain_modules: Dict[str, List[str]] = {d: [] for d in ALL_ESTATE_DOMAINS}

    language_counts: Dict[str, int] = {"python": 0, "javascript": 0, "rust": 0}
    lane_counts: Dict[str, int] = {"LANE_A": 0, "LANE_B": 0}
    paper_shadow_true = 0
    live_order_capable_false = 0
    live_order_capable_true = 0
    decimal_users = 0
    parse_errors = 0
    standalone_bot_file_counts: Dict[str, int] = {b: 0 for b in STANDALONE_BOT_DIRS}

    for rec in records:
        domain_counts[rec.domain] = domain_counts.get(rec.domain, 0) + 1
        domain_modules[rec.domain].append(rec.rel_path)
        language_counts[rec.language] = language_counts.get(rec.language, 0) + 1
        lane_counts[rec.lane] = lane_counts.get(rec.lane, 0) + 1
        if rec.uses_decimal:
            decimal_users += 1
            domain_decimal_counts[rec.domain] += 1
        if rec.paper_shadow_only is True:
            paper_shadow_true += 1
            domain_paper_shadow_counts[rec.domain] += 1
        if rec.live_order_capable is False:
            live_order_capable_false += 1
            domain_live_capable_false_counts[rec.domain] += 1
        elif rec.live_order_capable is True:
            live_order_capable_true += 1
        if not rec.parse_ok:
            parse_errors += 1
        if rec.domain == "standalone_bots":
            bot_top = rec.rel_path.split("/", 1)[0]
            if bot_top in standalone_bot_file_counts:
                standalone_bot_file_counts[bot_top] += 1

    # Connectivity statistics over apex Python modules
    py_total = len(in_degree)
    connected_py = sum(1 for m in in_degree if (in_degree[m] + out_degree.get(m, 0)) > 0)
    isolated_py = py_total - connected_py
    connected_ratio = (
        (Decimal(connected_py) / Decimal(py_total)).quantize(_Q4, rounding=ROUND_HALF_UP)
        if py_total > 0
        else Decimal("0.0000")
    )
    cross_domain_ratio = (
        (Decimal(cross_domain_edges) / Decimal(total_edges)).quantize(_Q4, rounding=ROUND_HALF_UP)
        if total_edges > 0
        else Decimal("0.0000")
    )
    active_edge_domains = {
        d for d in ALL_ESTATE_DOMAINS if any(v > 0 for k, v in domain_edge_matrix[d].items() if k != d)
    }
    domain_graph_breadth = (
        (Decimal(len(active_edge_domains)) / Decimal(len(ALL_ESTATE_DOMAINS))).quantize(_Q4, rounding=ROUND_HALF_UP)
    )
    # Composite connectivity index in [0, 1] combining module connection rate & cross-domain linkage
    connectivity_index = (
        (connected_ratio * Decimal("0.50") + cross_domain_ratio * Decimal("0.30") + domain_graph_breadth * Decimal("0.20"))
        .quantize(_Q4, rounding=ROUND_HALF_UP)
    )

    top_hubs = [
        {"module": m, "domain": module_to_domain[m], "in_degree": deg, "out_degree": out_degree.get(m, 0)}
        for m, deg in sorted(in_degree.items(), key=lambda kv: (-kv[1], kv[0]))[:15]
        if deg > 0
    ]
    top_orchestrators = [
        {"module": m, "domain": module_to_domain[m], "out_degree": deg, "in_degree": in_degree.get(m, 0)}
        for m, deg in sorted(out_degree.items(), key=lambda kv: (-kv[1], kv[0]))[:15]
        if deg > 0
    ]

    domain_breakdown: Dict[str, Dict[str, Any]] = {}
    for dom in ALL_ESTATE_DOMAINS:
        cnt = domain_counts[dom]
        dom_py = [m for m, d in module_to_domain.items() if d == dom and m in in_degree]
        dom_iso = sum(1 for m in dom_py if in_degree[m] == 0 and out_degree.get(m, 0) == 0)
        dom_out_total = sum(domain_edge_matrix[dom].values())
        dom_cross_out = sum(v for k, v in domain_edge_matrix[dom].items() if k != dom)
        domain_breakdown[dom] = {
            "module_count": cnt,
            "decimal_count": domain_decimal_counts[dom],
            "paper_shadow_only_count": domain_paper_shadow_counts[dom],
            "live_order_capable_false_count": domain_live_capable_false_counts[dom],
            "outbound_edges": dom_out_total,
            "cross_domain_outbound_edges": dom_cross_out,
            "isolated_python_modules": dom_iso,
        }

    core_live_16_present = sum(1 for rel in CORE_LIVE_16_FILES if (root / rel).is_file())
    lane_b_readonly_summary = {
        "total_lane_b_modules": lane_counts["LANE_B"],
        "live_lane_b_domain_count": domain_counts["live_lane_b_readonly_count"],
        "core_live_16_present": core_live_16_present,
        "core_live_16_expected": len(CORE_LIVE_16_FILES),
        "apex_live_folder_count": sum(1 for r in records if r.rel_path.startswith("apex/live/")),
        "apex_carry_exec_count": sum(1 for r in records if r.rel_path.startswith("apex/carry_exec/")),
        "rust_speed_stack_count": domain_counts["rust_speed_stack"],
        "mev_bot_files_count": standalone_bot_file_counts.get("mev_bot", 0),
        "strictly_readonly_metadata_only": True,
    }

    return {
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "total_modules": len(records),
        "apex_python_modules": py_total,
        "standalone_bot_files": domain_counts["standalone_bots"],
        "rust_speed_stack_files": domain_counts["rust_speed_stack"],
        "vendor_python_excluded_count": vendor_excluded_count,
        "skipped_secret_or_script_files": skipped_secret_or_script_count,
        "language_counts": language_counts,
        "lane_counts": lane_counts,
        "flags_summary": {
            "paper_shadow_only_true": paper_shadow_true,
            "live_order_capable_false": live_order_capable_false,
            "live_order_capable_true": live_order_capable_true,
            "uses_decimal": decimal_users,
            "ast_parse_errors": parse_errors,
            "lane_a_referencing_apex_live_count": len(lane_a_importing_apex_live),
        },
        "domain_counts": domain_counts,
        "domain_breakdown": domain_breakdown,
        "standalone_bot_counts": standalone_bot_file_counts,
        "live_lane_b_readonly_summary": lane_b_readonly_summary,
        "connectivity_graph": {
            "total_internal_edges": total_edges,
            "cross_domain_edges": cross_domain_edges,
            "connected_python_modules": connected_py,
            "isolated_python_modules": isolated_py,
            "connected_module_ratio": _decimal_str(connected_ratio, places=_Q4),
            "cross_domain_edge_ratio": _decimal_str(cross_domain_ratio, places=_Q4),
            "cross_domain_connectivity_index": _decimal_str(connectivity_index, places=_Q4),
            "domain_edge_matrix": {d: dict(sorted(edges.items())) for d, edges in sorted(domain_edge_matrix.items())},
            "top_hubs": top_hubs,
            "top_orchestrators": top_orchestrators,
        },
        "modules": [r.to_dict() for r in records],
    }


# ---------------------------------------------------------------------------
# 2. Live `state/paper/*` 22-Book Telemetry Harvester
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class PaperBookTelemetry:
    book_name: str
    is_canonical_22: bool
    equity_usd: Optional[str]
    pnl_usd: Optional[str]
    return_pct: Optional[str]
    open_positions: int
    last_updated_utc: Optional[str]
    age_minutes: Optional[str]
    health_status: str
    halted: bool
    source_file: Optional[str]
    source_format: Optional[str]
    notes: Tuple[str, ...]

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["notes"] = list(self.notes)
        return d


def _extract_first_decimal(data: Mapping[str, Any], keys: Sequence[str]) -> Tuple[bool, Optional[Decimal]]:
    """Search flat & 1-level nested dicts for the first present key; raises ValueError on corrupt value."""
    for key in keys:
        if key in data and data[key] is not None:
            return True, _parse_decimal_strict(data[key])
    for nested_key in ("summary", "book", "account", "totals", "metrics", "decimal_nav_accounting", "paper_book", "state"):
        sub = data.get(nested_key)
        if isinstance(sub, Mapping):
            for key in keys:
                if key in sub and sub[key] is not None:
                    return True, _parse_decimal_strict(sub[key])
    return False, None


def _extract_open_positions(data: Mapping[str, Any]) -> int:
    def _count_val(v: Any) -> Optional[int]:
        if v is None:
            return None
        if isinstance(v, bool):
            raise ValueError("Boolean is not a valid open_positions count")
        if isinstance(v, int):
            if v < 0:
                raise ValueError("Negative open_positions count")
            return v
        if isinstance(v, str) and v.strip().isdigit():
            return int(v.strip())
        if isinstance(v, list):
            return len(v)
        if isinstance(v, Mapping):
            # Count entries with non-zero quantity if numeric values, else key count
            non_zero = 0
            for _k, item in v.items():
                if isinstance(item, Mapping):
                    q = item.get("qty", item.get("size", item.get("notional_usd", 1)))
                    try:
                        qd = _parse_decimal_strict(q)
                        if qd is None or qd != _ZERO:
                            non_zero += 1
                    except ValueError:
                        non_zero += 1
                else:
                    try:
                        qd = _parse_decimal_strict(item)
                        if qd is None or qd != _ZERO:
                            non_zero += 1
                    except ValueError:
                        non_zero += 1
            return non_zero
        raise ValueError(f"Invalid open_positions value type: {type(v).__name__}")

    keys = ("open_positions", "open_position_count", "positions_count", "active_positions", "positions", "qty")
    for key in keys:
        if key in data and data[key] is not None:
            cnt = _count_val(data[key])
            if cnt is not None:
                return cnt
    for nested_key in ("summary", "book", "account", "paper_book", "state"):
        sub = data.get(nested_key)
        if isinstance(sub, Mapping):
            for key in keys:
                if key in sub and sub[key] is not None:
                    cnt = _count_val(sub[key])
                    if cnt is not None:
                        return cnt
    return 0


def _extract_timestamp(data: Mapping[str, Any]) -> Optional[datetime]:
    ts_keys = (
        "last_updated_utc",
        "updated_utc",
        "as_of_utc",
        "asOfUtc",
        "timestamp_utc",
        "ts_utc",
        "generated_at_utc",
        "ran",
        "ts",
        "timestamp",
        "heartbeat_ms",
        "updated_ms",
        "as_of_ms",
        "ts_ms",
        "date",
    )
    for key in ts_keys:
        if key in data and data[key] is not None:
            return _coerce_utc_datetime(data[key])
    for nested_key in ("summary", "meta", "book", "state"):
        sub = data.get(nested_key)
        if isinstance(sub, Mapping):
            for key in ts_keys:
                if key in sub and sub[key] is not None:
                    return _coerce_utc_datetime(sub[key])
    return None


def _extract_notes(data: Mapping[str, Any]) -> List[str]:
    out: List[str] = []
    for key in ("status", "mode", "verdict", "note", "message", "warning", "error", "wallet", "endpoint", "rpc"):
        if key in data and data[key] is not None:
            val = data[key]
            if isinstance(val, (str, int, Decimal)):
                cleaned = redact_viewer_text(str(val).strip())
                if cleaned:
                    # Mask any remaining raw wallet-like text on wallet keys
                    if _WALLET_KEY_HINT_RE.search(key) and len(cleaned) >= 20 and "..." not in cleaned and not cleaned.startswith("[REDACTED"):
                        cleaned = cleaned[:4] + "..." + cleaned[-4:]
                    out.append(f"{key}={cleaned[:160]}")
    raw_notes = data.get("notes")
    if isinstance(raw_notes, list):
        for item in raw_notes[:4]:
            cleaned = redact_viewer_text(str(item).strip())
            if cleaned:
                out.append(cleaned[:160])
    return out[:8]


def _read_telemetry_record(file_path: Path) -> Tuple[Optional[Mapping[str, Any]], str]:
    """Read one JSON, JSONL, or CSV telemetry file into a single latest mapping."""
    suffix = file_path.suffix.lower()
    raw_text = _read_bounded_text(file_path, MAX_TELEMETRY_FILE_BYTES)
    if not raw_text.strip():
        return None, suffix.lstrip(".")

    if suffix == ".json":
        obj = _strict_json_loads(raw_text)
        if isinstance(obj, Mapping):
            return obj, "json"
        if isinstance(obj, list):
            if not obj:
                return None, "json"
            last = obj[-1]
            if not isinstance(last, Mapping):
                raise ValueError("JSON list tail is not an object")
            return last, "json"
        raise ValueError("JSON root must be an object or non-empty list of objects")

    if suffix == ".jsonl":
        lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
        if not lines:
            return None, "jsonl"
        obj = _strict_json_loads(lines[-1])
        if not isinstance(obj, Mapping):
            raise ValueError("JSONL last record is not an object")
        return obj, "jsonl"

    if suffix == ".csv":
        reader = csv.DictReader(io.StringIO(raw_text))
        if not reader.fieldnames:
            raise ValueError("CSV missing header row")
        last_row: Optional[Dict[str, Any]] = None
        for row in reader:
            if row and any(v is not None and str(v).strip() != "" for v in row.values()):
                last_row = {str(k).strip(): v for k, v in row.items() if k is not None}
        return last_row, "csv"

    raise ValueError(f"Unsupported telemetry format: {suffix}")


def _pick_book_telemetry_file(book_dir: Path) -> Optional[Path]:
    """Select the primary safe telemetry file inside state/paper/<book>/ without reading secrets."""
    candidates: List[Path] = []
    for child in sorted(book_dir.iterdir(), key=lambda p: p.name.lower()):
        if child.is_symlink() or not child.is_file():
            continue
        if _is_forbidden_telemetry_file(child):
            continue
        candidates.append(child)
    if not candidates:
        return None

    by_name = {p.name.lower(): p for p in candidates}
    for pref in _BOOK_PRIMARY_JSON_PRIORITY:
        if pref in by_name:
            return by_name[pref]

    # Next prefer any .json (excluding breaker_state.json if another exists)
    jsons = [p for p in candidates if p.suffix.lower() == ".json"]
    non_breaker_jsons = [p for p in jsons if "breaker" not in p.name.lower()]
    if non_breaker_jsons:
        return non_breaker_jsons[0]
    if jsons:
        return jsons[0]

    # Next .jsonl, then .csv
    jsonls = [p for p in candidates if p.suffix.lower() == ".jsonl"]
    if jsonls:
        return jsonls[0]
    csvs = [p for p in candidates if p.suffix.lower() == ".csv"]
    if csvs:
        return csvs[0]
    return None


def _parse_single_book(
    book_name: str,
    target_path: Path,
    *,
    now_dt: datetime,
    stale_after_minutes: Decimal,
    halted: bool,
) -> PaperBookTelemetry:
    is_canon = book_name in CANONICAL_PAPER_BOOKS
    safe_source = target_path.name if target_path.is_file() else None

    if target_path.is_dir():
        primary = _pick_book_telemetry_file(target_path)
        if primary is None:
            return PaperBookTelemetry(
                book_name=book_name,
                is_canonical_22=is_canon,
                equity_usd=None,
                pnl_usd=None,
                return_pct=None,
                open_positions=0,
                last_updated_utc=None,
                age_minutes=None,
                health_status=HEALTH_EMPTY_OR_OFFLINE,
                halted=halted,
                source_file=None,
                source_format=None,
                notes=("NO_TELEMETRY_FILES_FOUND",),
            )
        file_to_read = primary
        safe_source = primary.name
    else:
        file_to_read = target_path

    try:
        rec, fmt = _read_telemetry_record(file_to_read)
    except (OSError, ValueError, TypeError, json.JSONDecodeError, csv.Error) as exc:
        return PaperBookTelemetry(
            book_name=book_name,
            is_canonical_22=is_canon,
            equity_usd=None,
            pnl_usd=None,
            return_pct=None,
            open_positions=0,
            last_updated_utc=None,
            age_minutes=None,
            health_status=HEALTH_DATA_CORRUPT,
            halted=halted,
            source_file=safe_source,
            source_format=file_to_read.suffix.lower().lstrip("."),
            notes=(f"CORRUPT_TELEMETRY:{type(exc).__name__}",),
        )

    if rec is None or len(rec) == 0:
        return PaperBookTelemetry(
            book_name=book_name,
            is_canonical_22=is_canon,
            equity_usd=None,
            pnl_usd=None,
            return_pct=None,
            open_positions=0,
            last_updated_utc=None,
            age_minutes=None,
            health_status=HEALTH_EMPTY_OR_OFFLINE,
            halted=halted,
            source_file=safe_source,
            source_format=fmt,
            notes=("EMPTY_TELEMETRY_RECORD",),
        )

    try:
        has_eq, eq_dec = _extract_first_decimal(
            rec,
            (
                "equity_usd",
                "nav_usd",
                "ending_nav_usd",
                "current_nav_usd",
                "total_equity_usd",
                "account_value_usd",
                "portfolio_value_usd",
                "equity",
                "balance_usd",
            ),
        )
        has_start, start_dec = _extract_first_decimal(
            rec,
            (
                "starting_capital_usd",
                "starting_nav_usd",
                "start_equity_usd",
                "initial_capital_usd",
                "initial_equity_usd",
                "capital_usd",
            ),
        )
        has_pnl, pnl_dec = _extract_first_decimal(
            rec,
            (
                "pnl_usd",
                "net_pnl_usd",
                "total_pnl_usd",
                "cum_pnl_usd",
                "pnl",
            ),
        )
        has_ret_pct, ret_pct_dec = _extract_first_decimal(
            rec,
            ("return_pct", "total_return_pct", "net_return_pct", "cum_return_pct"),
        )
        has_ret_frac, ret_frac_dec = (False, None)
        if not has_ret_pct:
            has_ret_frac, ret_frac_dec = _extract_first_decimal(rec, ("total_return", "return"))

        # Derive missing PnL / return_pct deterministically using exact Decimal
        if not has_pnl:
            if eq_dec is not None and start_dec is not None:
                pnl_dec = eq_dec - start_dec
            else:
                has_real, real_d = _extract_first_decimal(rec, ("realized_pnl_usd",))
                has_unreal, unreal_d = _extract_first_decimal(rec, ("unrealized_pnl_usd",))
                has_fund, fund_d = _extract_first_decimal(rec, ("accrued_funding_usd", "funding_pnl_usd"))
                has_fees, fees_d = _extract_first_decimal(rec, ("total_fees_usd", "fees_usd"))
                if has_real or has_unreal:
                    pnl_dec = (real_d or _ZERO) + (unreal_d or _ZERO) + (fund_d or _ZERO) - (fees_d or _ZERO)

        if not has_ret_pct:
            if has_ret_frac and ret_frac_dec is not None:
                ret_pct_dec = ret_frac_dec * _HUNDRED
            elif pnl_dec is not None and start_dec is not None and start_dec > _ZERO:
                ret_pct_dec = (pnl_dec / start_dec) * _HUNDRED
            elif eq_dec is not None and pnl_dec is not None and (eq_dec - pnl_dec) > _ZERO:
                inferred_start = eq_dec - pnl_dec
                ret_pct_dec = (pnl_dec / inferred_start) * _HUNDRED

        open_pos = _extract_open_positions(rec)
        ts_dt = _extract_timestamp(rec)
        if ts_dt is None:
            ts_dt = datetime.fromtimestamp(file_to_read.stat().st_mtime, tz=timezone.utc)

        age_sec_dec = Decimal(str((now_dt - ts_dt).total_seconds()))
        age_min_raw = age_sec_dec / Decimal("60")
        if age_min_raw < -MAX_FUTURE_SKEW_MINUTES:
            raise ValueError("FUTURE_TIMESTAMP_SKEW")
        age_min_dec = max(_ZERO, age_min_raw)
    except (ValueError, TypeError, InvalidOperation, ZeroDivisionError, OSError) as exc:
        return PaperBookTelemetry(
            book_name=book_name,
            is_canonical_22=is_canon,
            equity_usd=None,
            pnl_usd=None,
            return_pct=None,
            open_positions=0,
            last_updated_utc=None,
            age_minutes=None,
            health_status=HEALTH_DATA_CORRUPT,
            halted=halted,
            source_file=safe_source,
            source_format=fmt,
            notes=(f"INVALID_METRIC:{redact_viewer_text(str(exc))[:120]}",),
        )

    raw_status = str(rec.get("status") or "").strip().upper()
    if (
        not has_eq
        and pnl_dec is None
        and open_pos == 0
        and raw_status in ("DISABLED", "DISABLED_OFF_BY_DEFAULT", "OFFLINE", "EMPTY", "NOT_STARTED")
    ):
        health = HEALTH_EMPTY_OR_OFFLINE
    elif age_min_dec <= stale_after_minutes:
        health = HEALTH_LIVE_FRESH
    else:
        health = HEALTH_STALE

    notes = _extract_notes(rec)
    if halted:
        notes.append("HALT_FLAG_PRESENT")

    return PaperBookTelemetry(
        book_name=book_name,
        is_canonical_22=is_canon,
        equity_usd=_decimal_str(eq_dec, places=_Q2) if eq_dec is not None else None,
        pnl_usd=_decimal_str(pnl_dec, places=_Q2) if pnl_dec is not None else None,
        return_pct=_decimal_str(ret_pct_dec, places=_Q4) if ret_pct_dec is not None else None,
        open_positions=int(open_pos),
        last_updated_utc=_iso_utc(ts_dt),
        age_minutes=_decimal_str(age_min_dec, places=_Q2),
        health_status=health,
        halted=halted,
        source_file=safe_source,
        source_format=fmt,
        notes=tuple(notes),
    )


def harvest_live_paper_books(
    state_dir: Optional[Path | str] = None,
    now_utc: Optional[datetime | str | int | float | Decimal] = None,
    *,
    stale_after_minutes: Decimal | int | str = DEFAULT_STALE_AFTER_MINUTES,
) -> Dict[str, Any]:
    """Safely harvest viewer-safe per-book metrics across `state/paper/*`.

    Strictly read-only; never reads `.ps1`, keys, `.env*`, or `state/mainnet/*`.
    Degrades gracefully when `state/paper/` is absent (e.g., clean CI checkout).
    """
    now_dt = _coerce_utc_datetime(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)

    stale_limit = _parse_decimal_strict(stale_after_minutes)
    if stale_limit is None or stale_limit < _ZERO:
        raise ValueError("stale_after_minutes must be a non-negative finite Decimal")

    if state_dir is None:
        repo_default = Path(__file__).resolve().parents[1]
        paper_dir = repo_default / "state" / "paper"
    else:
        raw_path = Path(state_dir)
        # Allow callers to pass either `state/paper` OR parent `state/` containing `paper/`
        if raw_path.name.lower() != "paper" and (raw_path / "paper").is_dir():
            paper_dir = raw_path / "paper"
        else:
            paper_dir = raw_path

    if _is_inside_mainnet_state(paper_dir):
        raise PermissionError("Refusing to read state/mainnet — paper harvester is strictly state/paper only")

    health_counts: Dict[str, int] = {st: 0 for st in ALL_HEALTH_STATUSES}

    if not paper_dir.exists() or not paper_dir.is_dir() or paper_dir.is_symlink():
        return {
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "as_of_utc": _iso_utc(now_dt),
            "stale_after_minutes": _decimal_str(stale_limit, places=_Q2),
            "state_dir_exists": False,
            "degraded_clean_ci": True,
            "global_halt_present": False,
            "expected_book_count": EXPECTED_PAPER_BOOK_COUNT,
            "discovered_book_count": 0,
            "canonical_books_present_count": 0,
            "canonical_books_missing_count": EXPECTED_PAPER_BOOK_COUNT,
            "canonical_books_missing": list(CANONICAL_PAPER_BOOKS),
            "health_counts": health_counts,
            "totals": {
                "equity_usd": "0.00",
                "pnl_usd": "0.00",
                "open_positions": 0,
                "books_with_equity": 0,
                "books_with_pnl": 0,
            },
            "skipped_secret_or_script_files": 0,
            "warnings": ["STATE_PAPER_DIR_ABSENT_CLEAN_CI"],
            "books": [],
        }

    resolved_root = paper_dir.resolve()
    if _is_inside_mainnet_state(resolved_root):
        raise PermissionError("Resolved state path enters state/mainnet — refused fail-closed")

    global_halt_present = (resolved_root / "GLOBAL_HALT").exists()
    skipped_secret_files = 0
    books: List[PaperBookTelemetry] = []
    seen_names: Set[str] = set()

    for entry in sorted(resolved_root.iterdir(), key=lambda p: p.name.lower()):
        if entry.is_symlink():
            skipped_secret_files += 1
            continue
        name = entry.name
        low = name.lower()
        if low.startswith(".") or low.startswith("_"):
            continue
        if low in EXCLUDED_FILE_NAMES or low.startswith("fleet_supervisor"):
            if low in EXCLUDED_FILE_NAMES:
                skipped_secret_files += 1
            continue

        try:
            entry_resolved = entry.resolve()
            entry_resolved.relative_to(resolved_root)
        except ValueError:
            skipped_secret_files += 1
            continue

        if entry.is_dir():
            # Count any skipped forbidden files inside book dir without reading them
            for child in entry.iterdir():
                if child.is_symlink() or (child.is_file() and _is_forbidden_telemetry_file(child)):
                    if child.name.lower() not in ("enabled", "halt", "flatten"):
                        skipped_secret_files += 1
            halted = (entry / "HALT").exists() or global_halt_present
            book_name = redact_viewer_text(name)
            if book_name in seen_names:
                continue
            seen_names.add(book_name)
            books.append(
                _parse_single_book(
                    book_name,
                    entry,
                    now_dt=now_dt,
                    stale_after_minutes=stale_limit,
                    halted=halted,
                )
            )
        elif entry.is_file():
            if _is_forbidden_telemetry_file(entry):
                skipped_secret_files += 1
                continue
            book_name = redact_viewer_text(entry.stem)
            if book_name in seen_names:
                continue
            seen_names.add(book_name)
            books.append(
                _parse_single_book(
                    book_name,
                    entry,
                    now_dt=now_dt,
                    stale_after_minutes=stale_limit,
                    halted=global_halt_present,
                )
            )

    total_equity = _ZERO
    total_pnl = _ZERO
    total_open_pos = 0
    books_with_eq = 0
    books_with_pnl = 0
    present_canon: Set[str] = set()

    for bk in books:
        health_counts[bk.health_status] = health_counts.get(bk.health_status, 0) + 1
        if bk.is_canonical_22:
            present_canon.add(bk.book_name)
        if bk.health_status in (HEALTH_LIVE_FRESH, HEALTH_STALE):
            if bk.equity_usd is not None:
                total_equity += Decimal(bk.equity_usd)
                books_with_eq += 1
            if bk.pnl_usd is not None:
                total_pnl += Decimal(bk.pnl_usd)
                books_with_pnl += 1
            total_open_pos += bk.open_positions

    missing_canon = [b for b in CANONICAL_PAPER_BOOKS if b not in present_canon]
    warnings: List[str] = []
    if global_halt_present:
        warnings.append("GLOBAL_HALT_FILE_PRESENT")
    if health_counts[HEALTH_DATA_CORRUPT] > 0:
        warnings.append(f"DATA_CORRUPT_BOOKS:{health_counts[HEALTH_DATA_CORRUPT]}")
    if health_counts[HEALTH_STALE] > 0:
        warnings.append(f"STALE_BOOKS:{health_counts[HEALTH_STALE]}")

    return {
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "as_of_utc": _iso_utc(now_dt),
        "stale_after_minutes": _decimal_str(stale_limit, places=_Q2),
        "state_dir_exists": True,
        "degraded_clean_ci": False,
        "global_halt_present": global_halt_present,
        "expected_book_count": EXPECTED_PAPER_BOOK_COUNT,
        "discovered_book_count": len(books),
        "canonical_books_present_count": len(present_canon),
        "canonical_books_missing_count": len(missing_canon),
        "canonical_books_missing": missing_canon,
        "health_counts": health_counts,
        "totals": {
            "equity_usd": _decimal_str(total_equity, places=_Q2),
            "pnl_usd": _decimal_str(total_pnl, places=_Q2),
            "open_positions": total_open_pos,
            "books_with_equity": books_with_eq,
            "books_with_pnl": books_with_pnl,
        },
        "skipped_secret_or_script_files": skipped_secret_files,
        "warnings": warnings,
        "books": [bk.to_dict() for bk in books],
    }


# ---------------------------------------------------------------------------
# 3. Canonical Viewer-Safe Snapshot (`build_total_estate_snapshot`)
# ---------------------------------------------------------------------------
def build_total_estate_snapshot(
    repo_root: Optional[Path | str] = None,
    state_dir: Optional[Path | str] = None,
    *,
    now_utc: Optional[datetime | str | int | float | Decimal] = None,
    stale_after_minutes: Decimal | int | str = DEFAULT_STALE_AFTER_MINUTES,
    live: bool = False,
) -> Dict[str, Any]:
    """Compose the canonical viewer-safe Total-Estate Catalog & Live 22-Book Snapshot.

    Schema: `"apex.total_estate_catalog.v1"`, sealed with SHA-256 (`integrity_sha256` &
    `snapshot_sha256`), ready for Control Center `v21.12.0`.
    """
    if live is not False:
        raise PermissionError("PAPER_SHADOW_ONLY: build_total_estate_snapshot is strictly read-only and offline")

    resolved_repo = Path(repo_root).resolve() if repo_root is not None else Path(__file__).resolve().parents[1]
    resolved_state = state_dir if state_dir is not None else (resolved_repo / "state" / "paper")
    now_dt = _coerce_utc_datetime(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)

    catalog = catalog_apex_estate(resolved_repo)
    books_harvest = harvest_live_paper_books(
        resolved_state,
        now_utc=now_dt,
        stale_after_minutes=stale_after_minutes,
    )

    hc = books_harvest["health_counts"]
    summary = {
        "total_modules_cataloged": catalog["total_modules"],
        "apex_python_modules": catalog["apex_python_modules"],
        "standalone_bot_files": catalog["standalone_bot_files"],
        "rust_speed_stack_files": catalog["rust_speed_stack_files"],
        "lane_a_modules": catalog["lane_counts"]["LANE_A"],
        "lane_b_readonly_modules": catalog["lane_counts"]["LANE_B"],
        "paper_shadow_flagged_modules": catalog["flags_summary"]["paper_shadow_only_true"],
        "decimal_enabled_modules": catalog["flags_summary"]["uses_decimal"],
        "domain_counts": catalog["domain_counts"],
        "cross_domain_connectivity_index": catalog["connectivity_graph"]["cross_domain_connectivity_index"],
        "connected_module_ratio": catalog["connectivity_graph"]["connected_module_ratio"],
        "live_paper_books_expected": books_harvest["expected_book_count"],
        "live_paper_books_discovered": books_harvest["discovered_book_count"],
        "live_paper_books_fresh": hc[HEALTH_LIVE_FRESH],
        "live_paper_books_stale": hc[HEALTH_STALE],
        "live_paper_books_empty_or_offline": hc[HEALTH_EMPTY_OR_OFFLINE],
        "live_paper_books_corrupt": hc[HEALTH_DATA_CORRUPT],
        "total_paper_equity_usd": books_harvest["totals"]["equity_usd"],
        "total_paper_pnl_usd": books_harvest["totals"]["pnl_usd"],
        "total_paper_open_positions": books_harvest["totals"]["open_positions"],
        "degraded_clean_ci": books_harvest["degraded_clean_ci"],
    }

    payload: Dict[str, Any] = {
        "schema": SCHEMA,
        "target_control_center_version": TARGET_CONTROL_CENTER_VERSION,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "read_only": True,
        "viewer_safe": True,
        "generated_at_utc": _iso_utc(now_dt),
        "summary": summary,
        "estate_catalog": catalog,
        "live_paper_books": books_harvest,
    }

    _assert_viewer_safe_payload(payload)
    digest = compute_snapshot_sha256(payload)
    payload["integrity_sha256"] = digest
    payload["snapshot_sha256"] = digest
    # Final RFC-8259 check
    _ = canonical_json(payload)
    return payload


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.estate_full_telemetry_harvester",
        description="APEX Wave 29-D Total-Estate 550+ Engine Catalog & Live state/paper/* 22-Book Harvester (read-only).",
    )
    parser.add_argument("--root", type=Path, default=None, help="Repository root path.")
    parser.add_argument("--state-dir", type=Path, default=None, help="Path to state/paper directory.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print full canonical JSON snapshot.")
    args = parser.parse_args(argv)

    snap = build_total_estate_snapshot(repo_root=args.root, state_dir=args.state_dir)
    if args.as_json:
        print(json.dumps(snap, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False))
    else:
        s = snap["summary"]
        print(f"APEX Total-Estate Catalog & Paper Harvester ({snap['schema']})")
        print(f"  integrity_sha256 : {snap['integrity_sha256']}")
        print(
            f"  modules          : {s['total_modules_cataloged']} total "
            f"(apex_py={s['apex_python_modules']}, bots={s['standalone_bot_files']}, rust={s['rust_speed_stack_files']})"
        )
        print(
            f"  lanes            : LANE_A={s['lane_a_modules']}, LANE_B_readonly={s['lane_b_readonly_modules']} | "
            f"connectivity_index={s['cross_domain_connectivity_index']}"
        )
        print(
            f"  paper_books      : discovered={s['live_paper_books_discovered']}/{s['live_paper_books_expected']} "
            f"(fresh={s['live_paper_books_fresh']}, stale={s['live_paper_books_stale']}, "
            f"empty={s['live_paper_books_empty_or_offline']}, corrupt={s['live_paper_books_corrupt']}, "
            f"clean_ci={s['degraded_clean_ci']})"
        )
        print(
            f"  paper_totals     : equity=${s['total_paper_equity_usd']} pnl=${s['total_paper_pnl_usd']} "
            f"open_positions={s['total_paper_open_positions']}"
        )
    return 0


__all__ = [
    "ALL_ESTATE_DOMAINS",
    "ALL_HEALTH_STATUSES",
    "CANONICAL_PAPER_BOOKS",
    "DEFAULT_STALE_AFTER_MINUTES",
    "ESTATE_DOMAINS",
    "EXECUTION_MODE",
    "EXPECTED_PAPER_BOOK_COUNT",
    "EstateModuleRecord",
    "HEALTH_DATA_CORRUPT",
    "HEALTH_EMPTY_OR_OFFLINE",
    "HEALTH_LIVE_FRESH",
    "HEALTH_STALE",
    "LIVE_ORDER_CAPABLE",
    "PAPER_SHADOW_ONLY",
    "PaperBookTelemetry",
    "SCHEMA",
    "STANDALONE_BOT_DIRS",
    "TARGET_CONTROL_CENTER_VERSION",
    "build_total_estate_snapshot",
    "canonical_json",
    "catalog_apex_estate",
    "compute_snapshot_sha256",
    "harvest_live_paper_books",
    "redact_viewer_text",
    "sanitize_viewer_payload",
    "verify_snapshot_integrity",
]


if __name__ == "__main__":
    raise SystemExit(main())
