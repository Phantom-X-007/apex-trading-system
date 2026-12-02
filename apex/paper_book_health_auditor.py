"""APEX Wave 33-I (Pure Lane A): Plain-English Live Paper-Book & Runner Health Auditor.

Strictly read-only, offline, zero-secret, viewer-safe observability module that scans
`state/paper/*` and classifies every discovered paper book into four crystal-clear buckets
so Control Center (`v21.14.0`) never flashes noisy false alarms over completed historical
studies, scheduled daily/weekly cadence books, or uninitialized staging folders:

1. ``ACTIVE_LIVE_TICKING`` (updated within ``<= 120`` minutes)
   - Healthy live forward paper books, scanners, routers, and shadow indexers.
2. ``PAUSED_OR_SCHEDULED`` (updated ``2h..48h`` ago)
   - Daily/weekly cadence books (e.g. weekend fade, Monday rebalance) or paused runners.
3. ``HISTORICAL_ARCHIVE`` (older than ``> 48h``)
   - Completed past research studies or parked archive snapshots — NOT a system failure.
4. ``UNINITIALIZED_OR_CORRUPT``
   - Empty/uninitialized folders (no telemetry files yet) OR corrupt/unreadable/NaN/
     duplicate-key JSON/CSV/JSONL — genuine actionable issues surfaced transparently.

Computes an honest, noise-free ``active_fleet_health`` verdict:
  - ``HEALTHY_LIVE``           : active ticking books are fresh and zero books are corrupt
  - ``WARNING_STALE_ACTIVE``   : no active ticking books (or a continuous 15m runner stalled)
  - ``CORRUPT_BOOK_DETECTED``  : one or more books failed closed on corrupt telemetry
  - ``OFFLINE_NO_BOOKS``       : ``state/paper/`` is absent or has no populated books yet

Safety Posture:
  - ``PAPER_SHADOW_ONLY = True``
  - ``LIVE_ORDER_CAPABLE = False``
  - ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``
  - Strictly read-only (never creates, modifies, or deletes user data)
  - Never opens ``run.ps1``, ``.env*``, keys, tokens, scripts, symlinks, or ``state/mainnet``
  - Zero ``apex.live.*`` imports
  - Exact ``decimal.Decimal`` arithmetic for all equity, PnL, return %, and age math
  - Canonical SHA-256 sealed viewer-safe snapshot (``schema = "apex.paper_book_health_audit.v1"``)
"""
from __future__ import annotations

import argparse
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
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

# ---------------------------------------------------------------------------
# Constitutional Safety, Schema & Threshold Constants
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.paper_book_health_audit.v1"
TARGET_CONTROL_CENTER_VERSION: str = "21.14.0"

DEFAULT_ACTIVE_MAX_AGE_MINUTES: Decimal = Decimal("120.00")   # <= 2 hours
DEFAULT_PAUSED_MAX_AGE_MINUTES: Decimal = Decimal("2880.00")  # <= 48 hours
MAX_FUTURE_SKEW_MINUTES: Decimal = Decimal("5.00")
DEFAULT_SCALE_ANOMALY_JUMP_PCT: Decimal = Decimal("25.00")    # single-day |ret| > 25% spot-identity / scale jump guard
DEFAULT_ADVERSE_DEPEG_DROP_PCT: Decimal = Decimal("-10.00")   # single-day <= -10% depeg / dislocation guard (e.g. XMR1 -12.25%)
FRESH_FADE_DEFINED_FROM_UTC: str = "2026-12-04T00:00:00Z"     # HL_EDGE §56: fresh_flow 28-day tape warm-up gate
MAX_TELEMETRY_FILE_BYTES: int = 16 * 1024 * 1024

_Q1 = Decimal("0.1")
_Q2 = Decimal("0.01")
_Q4 = Decimal("0.0001")
_ZERO = Decimal("0")
_SIXTY = Decimal("60")
_HUNDRED = Decimal("100")
_MINUTES_PER_DAY = Decimal("1440")

# Four crystal-clear paper-book classification buckets
BUCKET_ACTIVE_LIVE_TICKING: str = "ACTIVE_LIVE_TICKING"
BUCKET_PAUSED_OR_SCHEDULED: str = "PAUSED_OR_SCHEDULED"
BUCKET_HISTORICAL_ARCHIVE: str = "HISTORICAL_ARCHIVE"
BUCKET_UNINITIALIZED_OR_CORRUPT: str = "UNINITIALIZED_OR_CORRUPT"

ALL_BUCKETS: Tuple[str, ...] = (
    BUCKET_ACTIVE_LIVE_TICKING,
    BUCKET_PAUSED_OR_SCHEDULED,
    BUCKET_HISTORICAL_ARCHIVE,
    BUCKET_UNINITIALIZED_OR_CORRUPT,
)

_BUCKET_SORT_RANK: Dict[str, int] = {
    BUCKET_ACTIVE_LIVE_TICKING: 0,
    BUCKET_PAUSED_OR_SCHEDULED: 1,
    BUCKET_UNINITIALIZED_OR_CORRUPT: 2,
    BUCKET_HISTORICAL_ARCHIVE: 3,
}

# Noise-free fleet health verdicts
FLEET_HEALTH_HEALTHY_LIVE: str = "HEALTHY_LIVE"
FLEET_HEALTH_WARNING_STALE_ACTIVE: str = "WARNING_STALE_ACTIVE"
FLEET_HEALTH_CORRUPT_BOOK_DETECTED: str = "CORRUPT_BOOK_DETECTED"
FLEET_HEALTH_OFFLINE_NO_BOOKS: str = "OFFLINE_NO_BOOKS"

ALL_FLEET_HEALTH_STATES: Tuple[str, ...] = (
    FLEET_HEALTH_HEALTHY_LIVE,
    FLEET_HEALTH_WARNING_STALE_ACTIVE,
    FLEET_HEALTH_CORRUPT_BOOK_DETECTED,
    FLEET_HEALTH_OFFLINE_NO_BOOKS,
)

# Cadence categories
CADENCE_CONTINUOUS_15M: str = "continuous_15m"
CADENCE_SCHEDULED_DAILY_WEEKLY: str = "scheduled_daily_weekly"
CADENCE_HISTORICAL_STUDY: str = "historical_study"
CADENCE_AUDIT_SNAPSHOT: str = "audit_snapshot"
CADENCE_CUSTOM: str = "custom"

# ---------------------------------------------------------------------------
# Strict Read-Only Safety Exclusions (NEVER open scripts, env files, or keys)
# ---------------------------------------------------------------------------
SAFE_TELEMETRY_SUFFIXES: frozenset[str] = frozenset({".json", ".jsonl", ".csv"})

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
    "key.json",
    "keys.json",
    "wallet.json",
    "keypair.json",
    "id.json",
    "launch_lock.json",
    "pid.txt",
})

_FORBIDDEN_NAME_MARKERS: Tuple[str, ...] = (
    "secret",
    "credential",
    "private_key",
    "privkey",
    "mnemonic",
    "seed_phrase",
    "keypair",
    "api_key",
    "auth_token",
    "passwd",
    "password",
)

_FORBIDDEN_KEY_FILENAME_RE = re.compile(r"(?:^|[._-])keys?(?:[._-]|$)", re.IGNORECASE)

# Primary telemetry filenames ranked by authority inside state/paper/<book>/
_BOOK_PRIMARY_TELEMETRY_PRIORITY: Tuple[str, ...] = (
    "summary.json",
    "book_state.json",
    "paper_book_state.json",
    "forward_shadow_latest.json",
    "latest.json",
    "latest_plan.json",
    "marathon_summary.json",
    "omni_stack_summary.json",
    "unified_stack_summary.json",
    "grand_main_summary.json",
    "specialist_matrix_summary.json",
    "keeper_status.json",
    "status.json",
    "paper_venue.json",
    "sessions.json",
    "last_run.json",
)

# ---------------------------------------------------------------------------
# Plain-English Book Metadata Registry
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BookProfile:
    human_title: str
    what_it_tests: str
    expected_cadence: str
    book_kind: str


KNOWN_PAPER_BOOK_CATALOG: Dict[str, BookProfile] = {
    # Active ~15m live forward paper books, planners & scanners
    "live_edge_book": BookProfile(
        human_title="Live Edge Paper Book",
        what_it_tests="Forward paper portfolio executing 22 live public-signal alpha families with exact Decimal NAV tracking.",
        expected_cadence=CADENCE_CONTINUOUS_15M,
        book_kind="paper_nav_book",
    ),
    "carry_book": BookProfile(
        human_title="Cross-Venue Carry Forward Book",
        what_it_tests="Forward paper spot-perp funding carry across Hyperliquid and Binance sleeves (CC_HL and CC_BX).",
        expected_cadence=CADENCE_CONTINUOUS_15M,
        book_kind="paper_nav_book",
    ),
    "master_all_stacks": BookProfile(
        human_title="Master All-Stacks Orchestrator",
        what_it_tests="Live shadow orchestrator aggregating all active paper stacks, strategy census, and cross-venue opportunities.",
        expected_cadence=CADENCE_CONTINUOUS_15M,
        book_kind="live_scanner",
    ),
    "multi_venue_router": BookProfile(
        human_title="Multi-Venue Execution Router",
        what_it_tests="Shadow multi-venue router building institutional, concentrated, and prop ticket plans across 7 venues.",
        expected_cadence=CADENCE_CONTINUOUS_15M,
        book_kind="dry_run_planner",
    ),
    "xarb_engine": BookProfile(
        human_title="Cross-Venue Funding Arb Planner",
        what_it_tests="Dry-run delta-neutral planner sizing cross-exchange funding-rate spread pairs between Hyperliquid and CEXs.",
        expected_cadence=CADENCE_CONTINUOUS_15M,
        book_kind="dry_run_planner",
    ),
    "edge_scanner": BookProfile(
        human_title="Live Public Edge Scanner",
        what_it_tests="Read-only 15-minute public scanner tracking HL funding, oracle dislocations, spot-perp basis, and Polymarket catalysts.",
        expected_cadence=CADENCE_CONTINUOUS_15M,
        book_kind="live_scanner",
    ),
    "bubblemap_alpha": BookProfile(
        human_title="Bubblemap Cluster Alpha Shield",
        what_it_tests="Read-only on-chain token launch and wallet-cluster analyzer flagging rug risks across Solana and HL meme perps.",
        expected_cadence=CADENCE_CONTINUOUS_15M,
        book_kind="live_scanner",
    ),
    "hyperlend_keeper": BookProfile(
        human_title="HyperLend Liquidation Indexer",
        what_it_tests="Read-only HyperEVM lending monitor tracking borrower health factors and staged liquidation capacity.",
        expected_cadence=CADENCE_CONTINUOUS_15M,
        book_kind="live_scanner",
    ),
    "onchain_mev": BookProfile(
        human_title="On-Chain Atomic MEV Scanner",
        what_it_tests="Read-only multi-chain RPC scanner detecting atomic DEX arbitrage and OEV candidates across HyperEVM, Base, Arbitrum, and Solana.",
        expected_cadence=CADENCE_CONTINUOUS_15M,
        book_kind="live_scanner",
    ),
    "solana_jito_extractor": BookProfile(
        human_title="Solana Jito Atomic Extractor",
        what_it_tests="Dry-run Solana Jupiter/Jito bundle simulator quoting atomic arbitrage cycles against live tip floors.",
        expected_cadence=CADENCE_CONTINUOUS_15M,
        book_kind="dry_run_planner",
    ),
    "max_profit_blueprint": BookProfile(
        human_title="Max-Profit Live Blueprint",
        what_it_tests="Master read-only aggregator compiling capital allocation tiers, HLP vault skew, and strategy readiness.",
        expected_cadence=CADENCE_CONTINUOUS_15M,
        book_kind="live_scanner",
    ),
    # Scheduled daily/weekly cadence books
    "weekend_fade": BookProfile(
        human_title="Weekend Gap Fade Paper Book",
        what_it_tests="Scheduled weekly HIP-3 weekend gap-convergence paper book trading Monday open dislocations.",
        expected_cadence=CADENCE_SCHEDULED_DAILY_WEEKLY,
        book_kind="paper_nav_book",
    ),
    "monday_rebalance": BookProfile(
        human_title="Monday Rebalance Paper Book",
        what_it_tests="Scheduled weekly Monday portfolio rebalance book refreshing cross-asset risk-parity sleeve weights.",
        expected_cadence=CADENCE_SCHEDULED_DAILY_WEEKLY,
        book_kind="paper_nav_book",
    ),
    "usd_rate_map": BookProfile(
        human_title="USD Funding & Rate Map",
        what_it_tests="Scheduled cross-venue USD funding, borrow rate, and stablecoin carry telemetry book.",
        expected_cadence=CADENCE_SCHEDULED_DAILY_WEEKLY,
        book_kind="live_scanner",
    ),
    "weather_markets": BookProfile(
        human_title="Weather Prediction Markets Book",
        what_it_tests="Scheduled shadow research book evaluating weather forecast dislocations on prediction markets.",
        expected_cadence=CADENCE_SCHEDULED_DAILY_WEEKLY,
        book_kind="paper_nav_book",
    ),
    # Historical completed studies & parked archive books
    "grand_main_stack": BookProfile(
        human_title="Grand Main Multi-Wave Stack",
        what_it_tests="Combined multi-pillar paper stack testing 34+ engines across crypto, metals, FX, and HIP-3 builder sleeves.",
        expected_cadence=CADENCE_HISTORICAL_STUDY,
        book_kind="historical_study",
    ),
    "live_marathon": BookProfile(
        human_title="Live Marathon 4-Tier Study",
        what_it_tests="Completed 90-tick multi-tier paper marathon comparing 10v LP, 35v Prop, 50v MaxProp, and Dynamic Ratchet tiers.",
        expected_cadence=CADENCE_HISTORICAL_STUDY,
        book_kind="historical_study",
    ),
    "omni_market_stack": BookProfile(
        human_title="Omni-Market Unified Stack Study",
        what_it_tests="Completed multi-asset research study spanning 35 sleeves across crypto, TradFi, FX, and DeFi verticals.",
        expected_cadence=CADENCE_HISTORICAL_STUDY,
        book_kind="historical_study",
    ),
    "unified_real_stack": BookProfile(
        human_title="Unified Real-Tape Stack Study",
        what_it_tests="Completed real-tape validation study testing multi-venue netting, DSR/PBO, and purged walk-forward OOS.",
        expected_cadence=CADENCE_HISTORICAL_STUDY,
        book_kind="historical_study",
    ),
    "specialist_matrix": BookProfile(
        human_title="Market-Regime Specialist Matrix Study",
        what_it_tests="Completed study benchmarking cluster-specialized and per-market specialist rules against uniform baselines.",
        expected_cadence=CADENCE_HISTORICAL_STUDY,
        book_kind="historical_study",
    ),
    "multi_sleeve_stack": BookProfile(
        human_title="Multi-Sleeve Paper Stack",
        what_it_tests="Multi-sleeve shadow portfolio testing cross-strategy allocation, netting, and drawdown limits.",
        expected_cadence=CADENCE_HISTORICAL_STUDY,
        book_kind="paper_nav_book",
    ),
    "mev_bot": BookProfile(
        human_title="HyperEVM MEV Bot Preflight",
        what_it_tests="Historical HyperEVM MEV preflight manifest and dry-run WebSocket/Jito shadow event archive.",
        expected_cadence=CADENCE_HISTORICAL_STUDY,
        book_kind="mev_keeper_run",
    ),
    "mev_bot_run3": BookProfile(
        human_title="HyperEVM MEV Keeper (Run 3 Archive)",
        what_it_tests="Completed dry-run virtual-executor soak session #3 measuring HyperEVM liquidation and arb scans.",
        expected_cadence=CADENCE_HISTORICAL_STUDY,
        book_kind="mev_keeper_run",
    ),
    "mev_bot_run4": BookProfile(
        human_title="HyperEVM MEV Keeper (Run 4 Archive)",
        what_it_tests="Completed dry-run virtual-executor soak session #4 tracking HyperEVM pool and borrower coverage.",
        expected_cadence=CADENCE_HISTORICAL_STUDY,
        book_kind="mev_keeper_run",
    ),
    "mev_bot_run5": BookProfile(
        human_title="HyperEVM MEV Keeper (Run 5 Archive)",
        what_it_tests="Completed dry-run virtual-executor soak session #5 with Morpho Blue oracle watch and circuit-breaker checks.",
        expected_cadence=CADENCE_HISTORICAL_STUDY,
        book_kind="mev_keeper_run",
    ),
    "mev_measured": BookProfile(
        human_title="MEV Measured Capture Sessions",
        what_it_tests="Historical archive of measured HyperEVM dry-run capture sessions and RPC latency benchmarks.",
        expected_cadence=CADENCE_HISTORICAL_STUDY,
        book_kind="mev_keeper_run",
    ),
    "morpho_keeper": BookProfile(
        human_title="Morpho Blue Position Cache",
        what_it_tests="Historical HyperEVM Morpho Blue borrower position index cache from keeper soak sessions.",
        expected_cadence=CADENCE_HISTORICAL_STUDY,
        book_kind="mev_keeper_run",
    ),
    "sol_jito_bot": BookProfile(
        human_title="Solana Jito Bot Replay Staging",
        what_it_tests="Local staging directory for Solana Jito atomic bot shadow telemetry and deterministic account replays.",
        expected_cadence=CADENCE_HISTORICAL_STUDY,
        book_kind="mev_keeper_run",
    ),
    "meme_jito_bot": BookProfile(
        human_title="Solana Meme Jito Bot",
        what_it_tests="Dry-run Solana meme-speed Jito shadow book gated by Bubblemap cluster rug-shield checks.",
        expected_cadence=CADENCE_HISTORICAL_STUDY,
        book_kind="mev_keeper_run",
    ),
    "hygiene_audit": BookProfile(
        human_title="Workspace Hygiene Audit Snapshot",
        what_it_tests="Read-only disk hygiene audit cataloging cold archive candidates and rebuildable cache footprints.",
        expected_cadence=CADENCE_AUDIT_SNAPSHOT,
        book_kind="audit_snapshot",
    ),
    # Core stack runner book profiles
    "paper": BookProfile(
        human_title="HL Core Paper Book",
        what_it_tests="Hyperliquid core paper-trading book validating early-Nov multi-sleeve signals with live fills simulation.",
        expected_cadence=CADENCE_CONTINUOUS_15M,
        book_kind="paper_nav_book",
    ),
    "stack_omni": BookProfile(
        human_title="Stack Omni Paper Book",
        what_it_tests="Full omni-sleeve paper runner combining core carry, trend, and overlay sleeves.",
        expected_cadence=CADENCE_CONTINUOUS_15M,
        book_kind="paper_nav_book",
    ),
    "stack_core": BookProfile(
        human_title="Stack Core Paper Book",
        what_it_tests="Core baseline paper runner executing primary trend and carry sleeves.",
        expected_cadence=CADENCE_CONTINUOUS_15M,
        book_kind="paper_nav_book",
    ),
    "stack_dyn": BookProfile(
        human_title="Stack Dynamic Regime Paper Book",
        what_it_tests="Dynamic regime-weighted paper runner adapting sleeve sizing across volatility regimes.",
        expected_cadence=CADENCE_CONTINUOUS_15M,
        book_kind="paper_nav_book",
    ),
}

_TITLE_TOKEN_OVERRIDES: Dict[str, str] = {
    "hl": "HL",
    "mev": "MEV",
    "oev": "OEV",
    "sol": "Solana",
    "btc": "BTC",
    "eth": "ETH",
    "usd": "USD",
    "usdc": "USDC",
    "usdt": "USDT",
    "fx": "FX",
    "mt5": "MT5",
    "cex": "CEX",
    "dex": "DEX",
    "lp": "LP",
    "mm": "MM",
    "evm": "EVM",
    "hyperevm": "HyperEVM",
    "hyperlend": "HyperLend",
    "hip3": "HIP-3",
    "xarb": "Cross-Arb",
    "jito": "Jito",
    "defi": "DeFi",
    "tradfi": "TradFi",
    "svi": "SVI",
    "gex": "GEX",
    "var": "VaR",
    "twap": "TWAP",
    "vwap": "VWAP",
    "orb": "ORB",
    "roc": "ROC",
    "atr": "ATR",
    "smc": "SMC",
    "ai": "AI",
    "pm": "PM",
    "api": "API",
    "rpc": "RPC",
}

_SCHEDULED_NAME_HINTS: Tuple[str, ...] = (
    "weekend",
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "weekly",
    "daily",
    "rebalance",
    "scheduled",
    "cadence",
)

# ---------------------------------------------------------------------------
# Viewer-Safe Zero-Secret Redaction Patterns
# ---------------------------------------------------------------------------
_URL_RE = re.compile(r"""(?:https?|wss?|ftp)://[^\s<>"'\x60\\)\]}]+""", re.IGNORECASE)
_HEX64_RE = re.compile(r"\b0x[0-9a-fA-F]{64}\b")
_EVM_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]{40}\b")
_PEM_RE = re.compile(
    r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END\s+[A-Z0-9 ]*PRIVATE KEY-----|$)"
)
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE)
_API_TOKEN_RE = re.compile(
    r"(?:\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b|\bgh[pousr]_[A-Za-z0-9]{16,}\b|\bAKIA[0-9A-Z]{16}\b)"
)
_KV_SECRET_RE = re.compile(
    r"""(?i)\b((?:[A-Z0-9_]*_)?(?:PRIVATE_KEY|API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|MNEMONIC|SEED_PHRASE|AUTH_HEADER))\s*([:=])\s*(['"]?)[^\s"',;}{]{6,}\3"""
)
_BASE58_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9_/-])[1-9A-HJ-NP-Za-km-z]{32,44}(?![A-Za-z0-9_/-])")
_WIN_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])[A-Za-z]:(?:\\\\|\\|/)[^\s"'<>|]+""")
_UNC_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])\\\\[A-Za-z0-9._-]+\\[^\s"'<>|]+""")
_UNIX_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])/(?:Users|home|root|var|tmp|etc|opt|srv|mnt)/[^\s"'<>|]+""")
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:private[_-]?key|secret|password|passwd|api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"auth[_-]?token|bearer|mnemonic|seed[_-]?phrase|cookie|rpc[_-]?url|ws[_-]?url|webhook|"
    r"wallet[_-]?addr|pubkey|signer|deployer[_-]?key|operator[_-]?key|agent[_-]?key|raw[_-]?url)"
)
_WALLET_KEY_HINT_RE = re.compile(r"(?i)(?:wallet|address|addr|pubkey|mint|owner|account|signer|deployer|operator)")


def _looks_like_base58_address(token: str) -> bool:
    """Return True if token looks like a Base58 Solana/crypto address (32..44 chars)."""
    n = len(token)
    if n < 32 or n > 44:
        return False
    has_digit = any(ch.isdigit() for ch in token)
    has_upper = any("A" <= ch <= "Z" for ch in token)
    has_lower = any("a" <= ch <= "z" for ch in token)
    if has_digit and (has_upper or has_lower):
        return True
    if n >= 40 and has_upper and has_lower:
        return True
    return False


def redact_viewer_text(text: str) -> str:
    """Strip URLs, private keys, tokens, raw host paths, and mask 0x & Base58 addresses."""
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
    out = _UNC_PATH_RE.sub("<redacted-path>", out)
    out = _WIN_PATH_RE.sub("<redacted-path>", out)
    out = _UNIX_PATH_RE.sub("<redacted-path>", out)
    return out


def sanitize_viewer_payload(obj: Any, *, _key_hint: str = "") -> Any:
    """Recursively sanitize arbitrary objects into viewer-safe JSON primitives."""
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
    if _WIN_PATH_RE.search(raw) or _UNC_PATH_RE.search(raw) or _UNIX_PATH_RE.search(raw):
        raise ValueError("Viewer safety violation: raw OS host path detected in snapshot output")
    for m in _BASE58_CANDIDATE_RE.finditer(raw):
        tok = m.group(0)
        if _looks_like_base58_address(tok):
            raise ValueError("Viewer safety violation: unmasked Base58 address detected in snapshot output")


# ---------------------------------------------------------------------------
# Exact Decimal, Timestamp, Canonical JSON & SHA-256 Sealing Helpers
# ---------------------------------------------------------------------------
def _decimal_str(val: Decimal, *, places: Optional[Decimal] = None) -> str:
    if not isinstance(val, Decimal) or not val.is_finite():
        raise ValueError(f"Non-finite Decimal: {val!r}")
    q = val.quantize(places, rounding=ROUND_HALF_UP) if places is not None else val
    if q == _ZERO:
        if places == _Q1:
            return "0.0"
        if places == _Q2:
            return "0.00"
        if places == _Q4:
            return "0.0000"
        return "0"
    return format(q, "f")


def _fmt_usd(val: Decimal) -> str:
    q = val.quantize(_Q2, rounding=ROUND_HALF_UP)
    if q == _ZERO:
        return "$0.00"
    if q < _ZERO:
        return f"-${abs(q):,.2f}"
    return f"${q:,.2f}"


def _fmt_signed_usd(val: Decimal) -> str:
    q = val.quantize(_Q2, rounding=ROUND_HALF_UP)
    if q == _ZERO:
        return "$0.00"
    if q < _ZERO:
        return f"-${abs(q):,.2f}"
    return f"+${q:,.2f}"


def _fmt_age_human(age_minutes: Decimal) -> str:
    if age_minutes < _SIXTY:
        return f"{_decimal_str(age_minutes, places=_Q1)}m"
    if age_minutes < DEFAULT_PAUSED_MAX_AGE_MINUTES:
        hours = age_minutes / _SIXTY
        return f"{_decimal_str(hours, places=_Q1)}h"
    days = age_minutes / _MINUTES_PER_DAY
    return f"{_decimal_str(days, places=_Q1)}d"


def _parse_decimal_strict(val: Any) -> Optional[Decimal]:
    """Parse exact finite Decimal; returns None for absent/blank values and raises ValueError on corrupt data."""
    if val is None:
        return None
    if isinstance(val, bool):
        raise ValueError("Boolean is not a valid Decimal number")
    if isinstance(val, Decimal):
        if not val.is_finite():
            raise ValueError("Non-finite Decimal")
        return _ZERO if val == _ZERO else val
    if isinstance(val, int):
        return Decimal(val)
    if isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError("Non-finite float")
        d = Decimal(repr(float(val)))      # W53: numpy 2 reprs np.float64 as "np.float64(x)" (InvalidOperation on parquet values)
        return _ZERO if d == _ZERO else d
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        cleaned = s.replace(",", "")
        if cleaned.startswith("+$"):
            cleaned = cleaned[2:].strip()
        elif cleaned.startswith("-$"):
            cleaned = "-" + cleaned[2:].strip()
        elif cleaned.startswith("$"):
            cleaned = cleaned[1:].strip()
        if cleaned.endswith("%"):
            cleaned = cleaned[:-1].strip()
        try:
            d = Decimal(cleaned)
        except InvalidOperation as exc:
            raise ValueError("Malformed numeric string") from exc
        if not d.is_finite():
            raise ValueError("Non-finite Decimal string")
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
            raise ValueError("Non-finite float in canonical JSON")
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
    if not isinstance(snapshot, Mapping):
        return False
    if snapshot.get("schema") != SCHEMA:
        return False
    ih = snapshot.get("integrity_sha256")
    sh = snapshot.get("snapshot_sha256")
    expected = ih or sh
    if not isinstance(expected, str) or len(expected) != 64:
        return False
    if ih is not None and sh is not None and not hmac.compare_digest(str(ih), str(sh)):
        return False
    try:
        actual = compute_snapshot_sha256(snapshot)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def _coerce_utc_datetime(val: Any) -> Optional[datetime]:
    """Parse UTC datetime from datetime, ISO-8601 string, or epoch seconds/ms/us/ns."""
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
        if not math.isfinite(f) or f < 946_684_800:  # before 2000-01-01T00:00:00Z
            raise ValueError("Invalid epoch timestamp")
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
                raise ValueError("Malformed ISO timestamp") from exc
        return dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    raise ValueError(f"Unsupported timestamp type: {type(val).__name__}")


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Strict Read-Only Path & File Safety Guards
# ---------------------------------------------------------------------------
def _is_inside_forbidden_state(path: Path) -> bool:
    """Return True if path enters state/mainnet or state/testnet."""
    parts = [p.lower() for p in path.parts]
    for i in range(len(parts) - 1):
        if parts[i] == "state" and parts[i + 1] in ("mainnet", "testnet"):
            return True
    return False


def _is_forbidden_telemetry_file(path: Path) -> bool:
    """Check filename strictly BEFORE any open() or stat() call."""
    name = path.name.lower()
    if name in EXCLUDED_FILE_NAMES:
        return True
    if name.startswith(".") or name.startswith("_"):
        return True
    if ".env" in name or name.endswith(".env"):
        return True
    if name.startswith("token"):
        return True
    if any(marker in name for marker in _FORBIDDEN_NAME_MARKERS):
        return True
    if _FORBIDDEN_KEY_FILENAME_RE.search(name):
        return True
    if path.suffix.lower() not in SAFE_TELEMETRY_SUFFIXES:
        return True
    return False


def _read_bounded_text(path: Path, max_bytes: int = MAX_TELEMETRY_FILE_BYTES) -> str:
    size = path.stat().st_size
    if size > max_bytes:
        raise ValueError(f"FILE_TOO_LARGE:{size}>{max_bytes}")
    with path.open("rb") as fh:
        raw = fh.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError("FILE_TOO_LARGE")
    return raw.decode("utf-8", errors="replace")


def _strict_json_loads(raw_text: str) -> Any:
    def _no_dup_pairs(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f"DUPLICATE_JSON_KEY:{k}")
            out[k] = v
        return out

    def _reject_const(token: str) -> Any:
        raise ValueError(f"NON_FINITE_JSON_CONSTANT:{token}")

    return json.loads(raw_text, object_pairs_hook=_no_dup_pairs, parse_constant=_reject_const)


# ---------------------------------------------------------------------------
# Plain-English Book Description Helper
# ---------------------------------------------------------------------------
def describe_paper_book(
    book_name: str,
    rec: Optional[Mapping[str, Any]] = None,
) -> BookProfile:
    """Resolve clean plain-English title, 1-line explanation, cadence, and book kind."""
    clean_name = redact_viewer_text(book_name).strip()
    key = clean_name.lower()

    if key in KNOWN_PAPER_BOOK_CATALOG:
        return KNOWN_PAPER_BOOK_CATALOG[key]

    # Dynamic match for versioned keeper runs (e.g., mev_bot_run6)
    run_match = re.fullmatch(r"mev_bot_run(\d+)", key)
    if run_match:
        run_num = run_match.group(1)
        return BookProfile(
            human_title=f"HyperEVM MEV Keeper (Run {run_num} Archive)",
            what_it_tests=f"Historical dry-run virtual-executor soak session #{run_num} for HyperEVM MEV monitoring.",
            expected_cadence=CADENCE_HISTORICAL_STUDY,
            book_kind="mev_keeper_run",
        )

    # Smart Title-Case formatting for any custom/new book folder
    tokens = [tok for tok in re.split(r"[_\-\s]+", clean_name) if tok]
    pretty_tokens = [_TITLE_TOKEN_OVERRIDES.get(t.lower(), t.capitalize()) for t in tokens]
    human_title = " ".join(pretty_tokens) if pretty_tokens else "Unnamed Paper Book"
    if not any(w in key for w in ("book", "stack", "scanner", "router", "keeper", "engine", "bot", "audit", "matrix", "blueprint")):
        human_title = f"{human_title} Paper Book"

    is_scheduled = any(hint in key for hint in _SCHEDULED_NAME_HINTS)
    cadence = CADENCE_SCHEDULED_DAILY_WEEKLY if is_scheduled else CADENCE_CUSTOM

    role = ""
    if isinstance(rec, Mapping):
        raw_role = rec.get("engine_role") or rec.get("mode") or rec.get("engine_id")
        if isinstance(raw_role, str) and raw_role.strip():
            role = redact_viewer_text(raw_role.strip()).replace("_", " ").lower()

    if is_scheduled:
        what_it_tests = (
            f"Scheduled daily/weekly cadence paper book testing {human_title.lower()} rules in shadow mode."
        )
        book_kind = "paper_nav_book"
    elif "scanner" in role or "indexer" in role or "scanner" in key:
        what_it_tests = f"Read-only live market scanner ({role or 'public shadow telemetry'})."
        book_kind = "live_scanner"
    elif "planner" in role or "router" in key or "builder" in role:
        what_it_tests = f"Dry-run execution planner ({role or 'shadow routing simulation'})."
        book_kind = "dry_run_planner"
    elif role:
        what_it_tests = f"Paper/shadow telemetry book running in {role} mode."
        book_kind = "paper_book"
    else:
        what_it_tests = "Paper/shadow research book tracking simulated portfolio state and execution telemetry."
        book_kind = "paper_book"

    return BookProfile(
        human_title=human_title,
        what_it_tests=what_it_tests,
        expected_cadence=cadence,
        book_kind=book_kind,
    )


# ---------------------------------------------------------------------------
# Paper Book Telemetry Record & Multi-Format Exact Decimal Extractor
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class PaperBookCard:
    book_name: str
    human_title: str
    what_it_tests: str
    bucket: str
    status_badge: str
    plain_english_status: str
    expected_cadence: str
    book_kind: str
    equity_usd: Optional[str]
    pnl_usd: Optional[str]
    return_pct: Optional[str]
    open_positions_count: int
    last_updated_utc: Optional[str]
    age_minutes: Optional[str]
    age_human: Optional[str]
    halted: bool
    is_corrupt: bool
    is_uninitialized: bool
    issue_kind: Optional[str]
    issue_detail: Optional[str]
    source_file: Optional[str]
    source_format: Optional[str]
    notes: Tuple[str, ...]
    scale_anomaly_flagged: bool = False
    scale_anomaly_detail: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["notes"] = list(self.notes)
        return d


_EQUITY_KEYS: Tuple[str, ...] = (
    "equity_usd",
    "nav_usd",
    "ending_nav_usd",
    "final_nav_usd",
    "current_nav_usd_dec",
    "current_nav_usd",
    "total_equity_usd",
    "account_value_usd",
    "portfolio_value_usd",
    "equity",
    "balance_usd",
)

_STARTING_CAPITAL_KEYS: Tuple[str, ...] = (
    "starting_capital_usd",
    "starting_nav_usd",
    "initial_nav_usd",
    "start_equity_usd",
    "initial_capital_usd",
    "initial_equity_usd",
    "capital_usd",
)

_PNL_KEYS: Tuple[str, ...] = (
    "pnl_usd",
    "net_pnl_usd",
    "total_pnl_usd",
    "cum_net_pnl_usd",
    "cum_pnl_usd",
    "pnl",
    "wouldCaptureUsd",
)

_RETURN_PCT_KEYS: Tuple[str, ...] = (
    "return_pct",
    "total_return_pct",
    "net_return_pct",
    "cum_return_pct",
)

_RETURN_FRAC_KEYS: Tuple[str, ...] = (
    "total_return",
    "cumulative_return",
    "return",
)

_SINGLE_LEVEL_CONTAINERS: Tuple[str, ...] = (
    "summary",
    "book",
    "account",
    "totals",
    "metrics",
    "decimal_nav_accounting",
    "nav_accounting",
    "paper_book",
    "forward_paper_book",
    "state",
)

_FLAGSHIP_CONTAINERS: Tuple[str, ...] = (
    "flagship_omni_stack",
    "flagship_unified_stack",
    "flagship_specialist",
    "flagship_grand_stack",
    "all_exchanges_separate_snapshot",
)

_TIMESTAMP_KEYS: Tuple[str, ...] = (
    "last_updated_utc",
    "updated_utc",
    "as_of_utc",
    "asOfUtc",
    "timestamp_utc",
    "ts_utc",
    "generated_at_utc",
    "audited_at_utc",
    "checked_utc",
    "last_tick_utc",
    "ran",
    "ts",
    "timestamp",
    "as_of_ms",
    "updated_ms",
    "heartbeat_ms",
    "ts_ms",
    "last_tick_ms",
    "date",
)


def _iter_metric_containers(data: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    """Return ordered flat, 1-level, flagship, and marathon-tier sub-mappings to search."""
    containers: List[Mapping[str, Any]] = [data]
    for key in _SINGLE_LEVEL_CONTAINERS:
        sub = data.get(key)
        if isinstance(sub, Mapping):
            containers.append(sub)
    for fkey in _FLAGSHIP_CONTAINERS:
        fsub = data.get(fkey)
        if isinstance(fsub, Mapping):
            containers.append(fsub)
            for inner_key in ("decimal_nav_accounting", "nav_accounting", "metrics"):
                inner = fsub.get(inner_key)
                if isinstance(inner, Mapping):
                    containers.append(inner)
    tiers = data.get("tiers")
    if isinstance(tiers, Mapping) and tiers:
        preferred = None
        if isinstance(tiers.get("prime_dynamic_ratchet"), Mapping):
            preferred = tiers["prime_dynamic_ratchet"]
        else:
            tier_order = data.get("tier_order")
            if isinstance(tier_order, list):
                for tname in tier_order:
                    if isinstance(tname, str) and isinstance(tiers.get(tname), Mapping):
                        preferred = tiers[tname]
                        break
            if preferred is None:
                for tname in sorted(tiers.keys()):
                    if isinstance(tiers[tname], Mapping):
                        preferred = tiers[tname]
                        break
        if preferred is not None:
            containers.append(preferred)
    return containers


def _extract_first_decimal(
    containers: Sequence[Mapping[str, Any]],
    keys: Sequence[str],
) -> Tuple[bool, Optional[Decimal]]:
    for mapping in containers:
        for key in keys:
            if key in mapping and mapping[key] is not None:
                parsed = _parse_decimal_strict(mapping[key])
                if parsed is not None:
                    return True, parsed
    return False, None


def _count_positions_value(val: Any) -> Optional[int]:
    if val is None:
        return None
    if isinstance(val, bool):
        raise ValueError("Boolean is not a valid open_positions_count")
    if isinstance(val, int):
        if val < 0:
            raise ValueError("Negative open_positions_count")
        return val
    if isinstance(val, float):
        if not math.isfinite(val) or val < 0 or val != int(val):
            raise ValueError("Invalid float open_positions_count")
        return int(val)
    if isinstance(val, Decimal):
        if not val.is_finite() or val < _ZERO or val != int(val):
            raise ValueError("Invalid Decimal open_positions_count")
        return int(val)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        if re.fullmatch(r"\d+", s):
            return int(s)
        raise ValueError("Malformed open_positions_count string")
    if isinstance(val, list):
        return len(val)
    if isinstance(val, Mapping):
        non_zero = 0
        for _k, item in val.items():
            if isinstance(item, Mapping):
                status = str(item.get("status") or "").strip().lower()
                if status == "closed":
                    continue
                q_found = False
                for qk in ("qty", "size", "perp_qty", "spot_qty", "notional_usd", "weight"):
                    if qk in item and item[qk] is not None:
                        q_found = True
                        qd = _parse_decimal_strict(item[qk])
                        if qd is not None and qd != _ZERO:
                            non_zero += 1
                            break
                if not q_found:
                    non_zero += 1
            else:
                qd = _parse_decimal_strict(item)
                if qd is None or qd != _ZERO:
                    non_zero += 1
        return non_zero
    raise ValueError(f"Invalid open_positions type: {type(val).__name__}")


def _extract_sleeve_aggregates(
    data: Mapping[str, Any],
) -> Tuple[Optional[Decimal], Optional[Decimal], Optional[int], Optional[datetime]]:
    """Aggregate exact Decimal NAV, capital, open positions, and latest tick across `sleeves` dicts (e.g. carry_book)."""
    sleeves = data.get("sleeves")
    if not isinstance(sleeves, Mapping) or not sleeves:
        return None, None, None, None

    total_nav = _ZERO
    total_cap = _ZERO
    nav_hits = 0
    cap_hits = 0
    pos_hits = 0
    total_pos = 0
    latest_ts: Optional[datetime] = None

    for _sname, sval in sleeves.items():
        if not isinstance(sval, Mapping):
            continue
        for nav_k in ("nav_usdc", "nav_usd", "last_nav_usdc", "last_nav_usd", "equity_usd", "equity"):
            if nav_k in sval and sval[nav_k] is not None:
                d = _parse_decimal_strict(sval[nav_k])
                if d is not None:
                    total_nav += d
                    nav_hits += 1
                    break
        for cap_k in ("capital_usdc", "capital_usd", "starting_capital_usd", "starting_nav_usd"):
            if cap_k in sval and sval[cap_k] is not None:
                d = _parse_decimal_strict(sval[cap_k])
                if d is not None:
                    total_cap += d
                    cap_hits += 1
                    break
        if "positions" in sval and sval["positions"] is not None:
            cnt = _count_positions_value(sval["positions"])
            if cnt is not None:
                total_pos += cnt
                pos_hits += 1
        for ts_k in ("last_tick_utc", "last_updated_utc", "as_of_utc", "last_tick_ms"):
            if ts_k in sval and sval[ts_k] is not None:
                dt = _coerce_utc_datetime(sval[ts_k])
                if dt is not None and (latest_ts is None or dt > latest_ts):
                    latest_ts = dt
                break

    return (
        total_nav if nav_hits > 0 else None,
        total_cap if cap_hits > 0 else None,
        total_pos if pos_hits > 0 else None,
        latest_ts,
    )


def _extract_open_positions_count(containers: Sequence[Mapping[str, Any]]) -> Optional[int]:
    keys = (
        "open_positions_count",
        "open_position_count",
        "positions_count",
        "open_positions",
        "active_positions",
        "positions",
        "held_weights",
        "active_sleeves",
        "active_delta_neutral_pairs",
    )
    for mapping in containers:
        for key in keys:
            if key in mapping and mapping[key] is not None:
                cnt = _count_positions_value(mapping[key])
                if cnt is not None:
                    return cnt
    return None


def _extract_timestamp(data: Mapping[str, Any], containers: Sequence[Mapping[str, Any]]) -> Optional[datetime]:
    extra: List[Mapping[str, Any]] = list(containers)
    for k in ("meta", "freshness", "freshness_audit"):
        sub = data.get(k)
        if isinstance(sub, Mapping):
            extra.append(sub)
    for mapping in extra:
        for key in _TIMESTAMP_KEYS:
            if key in mapping and mapping[key] is not None:
                dt = _coerce_utc_datetime(mapping[key])
                if dt is not None:
                    return dt
    return None


def _extract_notes(data: Mapping[str, Any]) -> List[str]:
    out: List[str] = []
    for key in ("status", "mode", "verdict", "engine_role", "note", "message", "warning", "error", "wallet", "endpoint", "rpc"):
        if key in data and data[key] is not None:
            val = data[key]
            if isinstance(val, (str, int, Decimal)):
                cleaned = redact_viewer_text(str(val).strip())
                if cleaned:
                    if _WALLET_KEY_HINT_RE.search(key) and len(cleaned) >= 20 and "..." not in cleaned and not cleaned.startswith("[REDACTED"):
                        cleaned = cleaned[:4] + "..." + cleaned[-4:]
                    out.append(f"{key}={cleaned[:140]}")
    raw_notes = data.get("notes")
    if isinstance(raw_notes, list):
        for item in raw_notes[:4]:
            cleaned = redact_viewer_text(str(item).strip())
            if cleaned:
                out.append(cleaned[:140])
    return out[:6]


def _read_telemetry_record(file_path: Path) -> Tuple[Optional[Mapping[str, Any]], str]:
    """Read one safe JSON, JSONL, or CSV telemetry file into a single latest mapping."""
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
                raise ValueError("JSON_LIST_TAIL_NOT_OBJECT")
            return last, "json"
        raise ValueError("JSON_ROOT_NOT_OBJECT")

    if suffix == ".jsonl":
        lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
        if not lines:
            return None, "jsonl"
        obj = _strict_json_loads(lines[-1])
        if not isinstance(obj, Mapping):
            raise ValueError("JSONL_LAST_LINE_NOT_OBJECT")
        return obj, "jsonl"

    if suffix == ".csv":
        reader = csv.DictReader(io.StringIO(raw_text))
        if not reader.fieldnames or not any(str(f or "").strip() for f in reader.fieldnames):
            raise ValueError("CSV_MISSING_HEADER")
        last_row: Optional[Dict[str, Any]] = None
        for row in reader:
            if None in row and any(str(x).strip() for x in (row[None] or [])):
                raise ValueError("CSV_EXTRA_UNHEADED_COLUMNS")
            if row and any(v is not None and str(v).strip() != "" for k, v in row.items() if k is not None):
                last_row = {str(k).strip(): v for k, v in row.items() if k is not None}
        return last_row, "csv"

    raise ValueError(f"UNSUPPORTED_FORMAT:{suffix}")


def _pick_book_telemetry_file(book_dir: Path) -> Optional[Path]:
    """Select the primary safe telemetry file inside state/paper/<book>/ without opening secrets."""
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
    for pref in _BOOK_PRIMARY_TELEMETRY_PRIORITY:
        if pref in by_name:
            return by_name[pref]

    jsons = [p for p in candidates if p.suffix.lower() == ".json"]
    non_breaker = [p for p in jsons if "breaker" not in p.name.lower() and "aborted" not in p.name.lower()]
    if non_breaker:
        return non_breaker[0]
    if jsons:
        return jsons[0]

    jsonls = [p for p in candidates if p.suffix.lower() == ".jsonl"]
    non_aborted_jsonls = [p for p in jsonls if "aborted" not in p.name.lower()]
    if non_aborted_jsonls:
        return non_aborted_jsonls[0]
    if jsonls:
        return jsonls[0]

    csvs = [p for p in candidates if p.suffix.lower() == ".csv"]
    if csvs:
        return csvs[0]
    return None


# ---------------------------------------------------------------------------
# 4-Bucket Classifier & Fleet Health Verdict Engine
# ---------------------------------------------------------------------------
def classify_paper_book_bucket(
    age_minutes: Optional[Decimal],
    *,
    is_uninitialized: bool = False,
    is_corrupt: bool = False,
    active_max_age_minutes: Decimal = DEFAULT_ACTIVE_MAX_AGE_MINUTES,
    paused_max_age_minutes: Decimal = DEFAULT_PAUSED_MAX_AGE_MINUTES,
) -> str:
    """Classify one paper book into one of the 4 crystal-clear buckets."""
    if is_corrupt or is_uninitialized or age_minutes is None:
        return BUCKET_UNINITIALIZED_OR_CORRUPT
    if not age_minutes.is_finite() or age_minutes < _ZERO:
        return BUCKET_UNINITIALIZED_OR_CORRUPT
    if age_minutes <= active_max_age_minutes:
        return BUCKET_ACTIVE_LIVE_TICKING
    if age_minutes <= paused_max_age_minutes:
        return BUCKET_PAUSED_OR_SCHEDULED
    return BUCKET_HISTORICAL_ARCHIVE


def _build_book_plain_english_status(
    *,
    bucket: str,
    age_human: Optional[str],
    expected_cadence: str,
    halted: bool,
    is_corrupt: bool,
    is_uninitialized: bool,
    issue_kind: Optional[str],
) -> Tuple[str, str]:
    """Return `(status_badge, plain_english_status)` for a single book card."""
    if is_corrupt:
        return (
            "CORRUPT",
            f"Action needed: telemetry failed closed ({issue_kind or 'CORRUPT_DATA'}) and is excluded from live totals.",
        )
    if is_uninitialized:
        return (
            "UNINITIALIZED",
            "Empty or uninitialized book folder — no telemetry records written yet.",
        )
    age_txt = age_human or "unknown age"
    if halted:
        return (
            "HALTED",
            f"HALT flag is active — last updated {age_txt} ago; risk-reduction posture enforced.",
        )
    if bucket == BUCKET_ACTIVE_LIVE_TICKING:
        return (
            "LIVE",
            f"Actively ticking — updated {age_txt} ago (healthy live forward paper book).",
        )
    if bucket == BUCKET_PAUSED_OR_SCHEDULED:
        if expected_cadence == CADENCE_CONTINUOUS_15M:
            return (
                "STALE_ACTIVE",
                f"Continuous 15m runner has not ticked in {age_txt} — check paper keepalive runner.",
            )
        return (
            "SCHEDULED",
            f"Paused or scheduled cadence book — updated {age_txt} ago (within 2h..48h window).",
        )
    return (
        "ARCHIVE",
        f"Historical study or parked research archive — last updated {age_txt} ago (not a system failure).",
    )


def _audit_single_book(
    book_name: str,
    target_path: Path,
    *,
    now_dt: datetime,
    active_max_age_minutes: Decimal,
    paused_max_age_minutes: Decimal,
    halted: bool,
) -> PaperBookCard:
    safe_source = redact_viewer_text(target_path.name) if target_path.is_file() else None

    if target_path.is_dir():
        primary = _pick_book_telemetry_file(target_path)
        if primary is None:
            profile = describe_paper_book(book_name, None)
            badge, status_text = _build_book_plain_english_status(
                bucket=BUCKET_UNINITIALIZED_OR_CORRUPT,
                age_human=None,
                expected_cadence=profile.expected_cadence,
                halted=halted,
                is_corrupt=False,
                is_uninitialized=True,
                issue_kind="UNINITIALIZED_EMPTY",
            )
            return PaperBookCard(
                book_name=book_name,
                human_title=profile.human_title,
                what_it_tests=profile.what_it_tests,
                bucket=BUCKET_UNINITIALIZED_OR_CORRUPT,
                status_badge=badge,
                plain_english_status=status_text,
                expected_cadence=profile.expected_cadence,
                book_kind=profile.book_kind,
                equity_usd=None,
                pnl_usd=None,
                return_pct=None,
                open_positions_count=0,
                last_updated_utc=None,
                age_minutes=None,
                age_human=None,
                halted=halted,
                is_corrupt=False,
                is_uninitialized=True,
                issue_kind="UNINITIALIZED_EMPTY",
                issue_detail="NO_TELEMETRY_FILES_FOUND",
                source_file=None,
                source_format=None,
                notes=("NO_TELEMETRY_FILES_FOUND",),
            )
        file_to_read = primary
        safe_source = redact_viewer_text(primary.name)
    else:
        file_to_read = target_path

    try:
        rec, fmt = _read_telemetry_record(file_to_read)
    except (json.JSONDecodeError, csv.Error, ValueError, TypeError, OSError) as exc:
        profile = describe_paper_book(book_name, None)
        if isinstance(exc, OSError):
            issue_kind = "READ_ERROR"
            detail = f"READ_ERROR:{type(exc).__name__}"
        elif "FILE_TOO_LARGE" in str(exc):
            issue_kind = "FILE_TOO_LARGE"
            detail = redact_viewer_text(str(exc))[:120]
        else:
            issue_kind = "CORRUPT_JSON" if file_to_read.suffix.lower() in (".json", ".jsonl") else "CORRUPT_CSV"
            detail = redact_viewer_text(f"{type(exc).__name__}:{exc}")[:120]
        badge, status_text = _build_book_plain_english_status(
            bucket=BUCKET_UNINITIALIZED_OR_CORRUPT,
            age_human=None,
            expected_cadence=profile.expected_cadence,
            halted=halted,
            is_corrupt=True,
            is_uninitialized=False,
            issue_kind=issue_kind,
        )
        return PaperBookCard(
            book_name=book_name,
            human_title=profile.human_title,
            what_it_tests=profile.what_it_tests,
            bucket=BUCKET_UNINITIALIZED_OR_CORRUPT,
            status_badge=badge,
            plain_english_status=status_text,
            expected_cadence=profile.expected_cadence,
            book_kind=profile.book_kind,
            equity_usd=None,
            pnl_usd=None,
            return_pct=None,
            open_positions_count=0,
            last_updated_utc=None,
            age_minutes=None,
            age_human=None,
            halted=halted,
            is_corrupt=True,
            is_uninitialized=False,
            issue_kind=issue_kind,
            issue_detail=detail,
            source_file=safe_source,
            source_format=file_to_read.suffix.lower().lstrip("."),
            notes=(detail,),
        )

    profile = describe_paper_book(book_name, rec)

    if rec is None or len(rec) == 0:
        badge, status_text = _build_book_plain_english_status(
            bucket=BUCKET_UNINITIALIZED_OR_CORRUPT,
            age_human=None,
            expected_cadence=profile.expected_cadence,
            halted=halted,
            is_corrupt=False,
            is_uninitialized=True,
            issue_kind="UNINITIALIZED_EMPTY",
        )
        return PaperBookCard(
            book_name=book_name,
            human_title=profile.human_title,
            what_it_tests=profile.what_it_tests,
            bucket=BUCKET_UNINITIALIZED_OR_CORRUPT,
            status_badge=badge,
            plain_english_status=status_text,
            expected_cadence=profile.expected_cadence,
            book_kind=profile.book_kind,
            equity_usd=None,
            pnl_usd=None,
            return_pct=None,
            open_positions_count=0,
            last_updated_utc=None,
            age_minutes=None,
            age_human=None,
            halted=halted,
            is_corrupt=False,
            is_uninitialized=True,
            issue_kind="UNINITIALIZED_EMPTY",
            issue_detail="EMPTY_TELEMETRY_RECORD",
            source_file=safe_source,
            source_format=fmt,
            notes=("EMPTY_TELEMETRY_RECORD",),
        )

    try:
        containers = _iter_metric_containers(rec)
        sleeve_nav, sleeve_cap, sleeve_pos, sleeve_ts = _extract_sleeve_aggregates(rec)

        has_eq, eq_dec = _extract_first_decimal(containers, _EQUITY_KEYS)
        if not has_eq and sleeve_nav is not None:
            has_eq, eq_dec = True, sleeve_nav

        has_start, start_dec = _extract_first_decimal(containers, _STARTING_CAPITAL_KEYS)
        if not has_start and sleeve_cap is not None:
            has_start, start_dec = True, sleeve_cap

        has_pnl, pnl_dec = _extract_first_decimal(containers, _PNL_KEYS)
        has_ret_pct, ret_pct_dec = _extract_first_decimal(containers, _RETURN_PCT_KEYS)
        has_ret_frac, ret_frac_dec = (False, None)
        if not has_ret_pct:
            has_ret_frac, ret_frac_dec = _extract_first_decimal(containers, _RETURN_FRAC_KEYS)

        # Deterministic exact Decimal derivations
        if not has_pnl:
            if eq_dec is not None and start_dec is not None:
                pnl_dec = eq_dec - start_dec
            else:
                has_real, real_d = _extract_first_decimal(containers, ("realized_pnl_usd",))
                has_unreal, unreal_d = _extract_first_decimal(containers, ("unrealized_pnl_usd",))
                has_fund, fund_d = _extract_first_decimal(containers, ("accrued_funding_usd", "funding_pnl_usd"))
                has_fees, fees_d = _extract_first_decimal(containers, ("total_fees_usd", "fees_usd"))
                if has_real or has_unreal:
                    pnl_dec = (real_d or _ZERO) + (unreal_d or _ZERO) + (fund_d or _ZERO) - (fees_d or _ZERO)

        if not has_eq and start_dec is not None and pnl_dec is not None:
            eq_dec = start_dec + pnl_dec
            has_eq = True

        if not has_ret_pct:
            if has_ret_frac and ret_frac_dec is not None:
                ret_pct_dec = ret_frac_dec * _HUNDRED
            elif pnl_dec is not None and start_dec is not None and start_dec > _ZERO:
                ret_pct_dec = (pnl_dec / start_dec) * _HUNDRED
            elif eq_dec is not None and pnl_dec is not None and (eq_dec - pnl_dec) > _ZERO:
                inferred_start = eq_dec - pnl_dec
                ret_pct_dec = (pnl_dec / inferred_start) * _HUNDRED

        pos_cnt = _extract_open_positions_count(containers)
        if pos_cnt is None:
            pos_cnt = sleeve_pos if sleeve_pos is not None else 0

        ts_dt = _extract_timestamp(rec, containers)
        if ts_dt is None and sleeve_ts is not None:
            ts_dt = sleeve_ts
        if ts_dt is None:
            ts_dt = datetime.fromtimestamp(file_to_read.stat().st_mtime, tz=timezone.utc)

        age_sec_dec = Decimal(str((now_dt - ts_dt).total_seconds()))
        age_min_raw = age_sec_dec / _SIXTY
        if age_min_raw < -MAX_FUTURE_SKEW_MINUTES:
            raise ValueError("FUTURE_TIMESTAMP_SKEW")
        age_min_dec = max(_ZERO, age_min_raw)
    except (ValueError, TypeError, InvalidOperation, ZeroDivisionError, OSError) as exc:
        msg = redact_viewer_text(str(exc))
        issue_kind = "CORRUPT_TIMESTAMP" if ("timestamp" in msg.lower() or "skew" in msg.lower()) else "CORRUPT_METRIC"
        detail = f"{issue_kind}:{msg[:100]}" if not isinstance(exc, OSError) else f"READ_ERROR:{type(exc).__name__}"
        badge, status_text = _build_book_plain_english_status(
            bucket=BUCKET_UNINITIALIZED_OR_CORRUPT,
            age_human=None,
            expected_cadence=profile.expected_cadence,
            halted=halted,
            is_corrupt=True,
            is_uninitialized=False,
            issue_kind=issue_kind,
        )
        return PaperBookCard(
            book_name=book_name,
            human_title=profile.human_title,
            what_it_tests=profile.what_it_tests,
            bucket=BUCKET_UNINITIALIZED_OR_CORRUPT,
            status_badge=badge,
            plain_english_status=status_text,
            expected_cadence=profile.expected_cadence,
            book_kind=profile.book_kind,
            equity_usd=None,
            pnl_usd=None,
            return_pct=None,
            open_positions_count=0,
            last_updated_utc=None,
            age_minutes=None,
            age_human=None,
            halted=halted,
            is_corrupt=True,
            is_uninitialized=False,
            issue_kind=issue_kind,
            issue_detail=detail,
            source_file=safe_source,
            source_format=fmt,
            notes=(detail,),
        )

    raw_status = str(rec.get("status") or "").strip().upper()
    is_uninitialized = (
        not has_eq
        and pnl_dec is None
        and pos_cnt == 0
        and raw_status in ("DISABLED", "DISABLED_OFF_BY_DEFAULT", "OFFLINE", "EMPTY", "NOT_STARTED", "UNINITIALIZED")
    )

    bucket = classify_paper_book_bucket(
        age_min_dec,
        is_uninitialized=is_uninitialized,
        is_corrupt=False,
        active_max_age_minutes=active_max_age_minutes,
        paused_max_age_minutes=paused_max_age_minutes,
    )
    age_human = _fmt_age_human(age_min_dec)
    issue_kind_out = "UNINITIALIZED_EMPTY" if is_uninitialized else None
    issue_detail_out = f"STATUS_{raw_status}" if is_uninitialized else None

    badge, status_text = _build_book_plain_english_status(
        bucket=bucket,
        age_human=age_human,
        expected_cadence=profile.expected_cadence,
        halted=halted,
        is_corrupt=False,
        is_uninitialized=is_uninitialized,
        issue_kind=issue_kind_out,
    )

    notes = _extract_notes(rec)
    if halted:
        notes.append("HALT_FLAG_PRESENT")

    scale_flagged, scale_detail = _check_record_scale_anomaly(rec)
    if scale_flagged and scale_detail:
        notes.append(f"SCALE_ANOMALY:{scale_detail}"[:140])

    return PaperBookCard(
        book_name=book_name,
        human_title=profile.human_title,
        what_it_tests=profile.what_it_tests,
        bucket=bucket,
        status_badge=badge,
        plain_english_status=status_text,
        expected_cadence=profile.expected_cadence,
        book_kind=profile.book_kind,
        equity_usd=_decimal_str(eq_dec, places=_Q2) if eq_dec is not None else None,
        pnl_usd=_decimal_str(pnl_dec, places=_Q2) if pnl_dec is not None else None,
        return_pct=_decimal_str(ret_pct_dec, places=_Q4) if ret_pct_dec is not None else None,
        open_positions_count=int(pos_cnt),
        last_updated_utc=_iso_utc(ts_dt),
        age_minutes=_decimal_str(age_min_dec, places=_Q2),
        age_human=age_human,
        halted=halted,
        is_corrupt=False,
        is_uninitialized=is_uninitialized,
        issue_kind=issue_kind_out,
        issue_detail=issue_detail_out,
        source_file=safe_source,
        source_format=fmt,
        notes=tuple(notes[:8]),
        scale_anomaly_flagged=scale_flagged,
        scale_anomaly_detail=scale_detail,
    )


# ---------------------------------------------------------------------------
# Wave 50-4 Forward-Book Scale-Anomaly & Eligibility Audit (Strictly Read-Only)
# ---------------------------------------------------------------------------
def detect_daily_return_scale_anomalies(
    dates: Sequence[Any],
    daily_returns: Sequence[Any],
    *,
    scale_jump_threshold_pct: Decimal | int | str = DEFAULT_SCALE_ANOMALY_JUMP_PCT,
    adverse_drop_threshold_pct: Decimal | int | str = DEFAULT_ADVERSE_DEPEG_DROP_PCT,
) -> Dict[str, Any]:
    """Deterministic exact-Decimal single-day outlier / spot-identity scale-jump detector.

    Inputs:
      - `dates`: sequence of day labels (ISO date strings or timestamps)
      - `daily_returns`: sequence of fractional daily returns (e.g. `0.6131` = `+61.31%`, `-0.1225` = `-12.25%`)

    Flags `scale_anomaly_flagged=True` whenever any single day exhibits `|return_pct| > 25.00%`
    (default `DEFAULT_SCALE_ANOMALY_JUMP_PCT`) or contains non-finite/unreadable values.
    Also records severe single-day adverse depeg drops (`<= -10.00%`, e.g. XMR1 `-12.25%` on 2026-11-20).
    Returns strictly viewer-safe JSON primitives with ZERO raw floats (all rates formatted as exact Decimal strings).
    """
    jump_lim = _parse_decimal_strict(scale_jump_threshold_pct)
    drop_lim = _parse_decimal_strict(adverse_drop_threshold_pct)
    if jump_lim is None or jump_lim <= _ZERO:
        raise ValueError("scale_jump_threshold_pct must be a positive finite Decimal")
    if drop_lim is None or drop_lim >= _ZERO:
        raise ValueError("adverse_drop_threshold_pct must be a negative finite Decimal")

    valid_rows: List[Tuple[str, Decimal, Decimal]] = []
    unreadable_days: List[str] = []
    scale_jump_days: List[Dict[str, str]] = []
    adverse_drop_days: List[Dict[str, str]] = []
    flagged_day_keys: Set[str] = set()

    for idx, (raw_day, raw_ret) in enumerate(zip(dates, daily_returns)):
        day_lbl = redact_viewer_text(str(raw_day if raw_day is not None else f"day_{idx}")).strip()[:24]
        if not day_lbl:
            day_lbl = f"day_{idx}"
        try:
            ret_frac = _parse_decimal_strict(raw_ret)
        except ValueError:
            unreadable_days.append(day_lbl)
            continue
        if ret_frac is None:
            unreadable_days.append(day_lbl)
            continue
        ret_pct = ret_frac * _HUNDRED
        valid_rows.append((day_lbl, ret_frac, ret_pct))
        if abs(ret_pct) > jump_lim:
            scale_jump_days.append({
                "day": day_lbl,
                "return_pct": _decimal_str(ret_pct, places=_Q2),
                "direction": "POSITIVE_SPIKE" if ret_pct > _ZERO else "NEGATIVE_CRASH",
            })
            flagged_day_keys.add(day_lbl)
        if ret_pct <= drop_lim:
            adverse_drop_days.append({
                "day": day_lbl,
                "return_pct": _decimal_str(ret_pct, places=_Q2),
            })
            flagged_day_keys.add(day_lbl)

    def _compound_pct(rows: Sequence[Tuple[str, Decimal, Decimal]]) -> Decimal:
        eq = Decimal("1")
        for _d, rf, _rp in rows:
            eq *= (Decimal("1") + rf)
            if eq < _ZERO:
                eq = _ZERO
        return (eq - Decimal("1")) * _HUNDRED

    comp_raw_pct = _compound_pct(valid_rows) if valid_rows else _ZERO
    clean_rows = [r for r in valid_rows if r[0] not in flagged_day_keys]
    comp_clean_pct = _compound_pct(clean_rows) if clean_rows else _ZERO

    max_abs_pct: Optional[Decimal] = max((abs(r[2]) for r in valid_rows), default=None)
    worst_pct: Optional[Decimal] = min((r[2] for r in valid_rows), default=None)
    best_pct: Optional[Decimal] = max((r[2] for r in valid_rows), default=None)

    scale_flagged = bool(scale_jump_days or unreadable_days)
    adverse_flagged = bool(adverse_drop_days)
    return {
        "days_observed": len(valid_rows),
        "scale_jump_threshold_pct": _decimal_str(jump_lim, places=_Q2),
        "adverse_drop_threshold_pct": _decimal_str(drop_lim, places=_Q2),
        "scale_anomaly_flagged": scale_flagged,
        "adverse_depeg_flagged": adverse_flagged,
        "restatement_recommended": bool(scale_flagged or adverse_flagged),
        "scale_jump_days": scale_jump_days[:12],
        "adverse_drop_days": adverse_drop_days[:12],
        "unreadable_days": unreadable_days[:12],
        "max_abs_daily_return_pct": _decimal_str(max_abs_pct, places=_Q2) if max_abs_pct is not None else None,
        "worst_day_return_pct": _decimal_str(worst_pct, places=_Q2) if worst_pct is not None else None,
        "best_day_return_pct": _decimal_str(best_pct, places=_Q2) if best_pct is not None else None,
        "compounded_raw_return_pct": _decimal_str(comp_raw_pct, places=_Q2),
        "compounded_excluding_anomalies_pct": _decimal_str(comp_clean_pct, places=_Q2),
    }


def _check_record_scale_anomaly(
    rec: Mapping[str, Any],
    *,
    scale_jump_threshold_pct: Decimal = DEFAULT_SCALE_ANOMALY_JUMP_PCT,
) -> Tuple[bool, Optional[str]]:
    """Inspect embedded `equity_curve` or `daily_returns` inside an already-read telemetry record for >25% single-step jumps."""
    dates: List[str] = []
    rets: List[Decimal] = []

    raw_dr = rec.get("daily_returns")
    if isinstance(raw_dr, list) and raw_dr:
        for i, item in enumerate(raw_dr[-120:]):
            if isinstance(item, Mapping):
                d_lbl = str(item.get("day") or item.get("date") or item.get("t") or f"d{i}")
                val = item.get("net") if item.get("net") is not None else item.get("return")
            else:
                d_lbl, val = f"d{i}", item
            try:
                rv = _parse_decimal_strict(val)
            except ValueError:
                return True, f"UNREADABLE_DAILY_RETURN:{redact_viewer_text(d_lbl)[:20]}"
            if rv is not None:
                dates.append(d_lbl)
                rets.append(rv)

    if not rets:
        curve = rec.get("equity_curve")
        if isinstance(curve, list) and len(curve) >= 2:
            prev_nav: Optional[Decimal] = None
            for i, pt in enumerate(curve[-120:]):
                if not isinstance(pt, Mapping):
                    continue
                nav_raw = pt.get("nav_usd") if pt.get("nav_usd") is not None else pt.get("equity_usd")
                try:
                    nav = _parse_decimal_strict(nav_raw)
                except ValueError:
                    return True, f"UNREADABLE_CURVE_POINT:{i}"
                if nav is None or nav <= _ZERO:
                    continue
                if prev_nav is not None and prev_nav > _ZERO:
                    step_frac = (nav - prev_nav) / prev_nav
                    dates.append(str(pt.get("t") or pt.get("day") or f"pt_{i}")[:20])
                    rets.append(step_frac)
                prev_nav = nav

    if not rets:
        return False, None
    res = detect_daily_return_scale_anomalies(dates, rets, scale_jump_threshold_pct=scale_jump_threshold_pct)
    if res["scale_anomaly_flagged"]:
        if res["scale_jump_days"]:
            top = res["scale_jump_days"][0]
            return True, f"SINGLE_STEP_JUMP_{top['return_pct']}PCT_ON_{top['day']}"
        return True, "UNREADABLE_RETURN_SERIES"
    return False, None


def _safe_read_daily_series_file(path: Path) -> Optional[Tuple[List[str], List[Any]]]:
    """Read a strictly read-only daily return series from `.parquet`, `.json`, or `.csv` without ever modifying it."""
    if not path.is_file() or path.is_symlink() or _is_inside_forbidden_state(path):
        return None
    suf = path.suffix.lower()
    if suf == ".parquet":
        try:
            import pandas as pd  # optional local import
            df = pd.read_parquet(path)
        except Exception:
            return None
        if df is None or len(df) == 0:
            return [], []
        col = "net" if "net" in df.columns else df.columns[0]
        day_list: List[str] = []
        ret_list: List[Any] = []
        for idx_val, val in zip(df.index, df[col]):
            day_list.append(str(getattr(idx_val, "date", lambda: idx_val)())[:10])
            try:
                if val is None or (isinstance(val, float) and not math.isfinite(val)) or pd.isna(val):
                    ret_list.append(None)
                else:
                    ret_list.append(val)
            except Exception:
                ret_list.append(None)
        return day_list, ret_list
    if suf == ".json":
        try:
            obj = _strict_json_loads(_read_bounded_text(path, MAX_TELEMETRY_FILE_BYTES))
        except Exception:
            return None
        if isinstance(obj, list):
            days_j: List[str] = []
            rets_j: List[Any] = []
            for i, row in enumerate(obj):
                if isinstance(row, Mapping):
                    days_j.append(str(row.get("day") or row.get("date") or f"d{i}")[:10])
                    rets_j.append(row.get("net") if row.get("net") is not None else row.get("return"))
            return days_j, rets_j
        if isinstance(obj, Mapping) and isinstance(obj.get("daily"), list):
            days_j = []
            rets_j = []
            for i, row in enumerate(obj["daily"]):
                if isinstance(row, Mapping):
                    days_j.append(str(row.get("day") or row.get("date") or f"d{i}")[:10])
                    rets_j.append(row.get("net") if row.get("net") is not None else row.get("return"))
            return days_j, rets_j
        return None
    if suf == ".csv":
        try:
            raw_text = _read_bounded_text(path, MAX_TELEMETRY_FILE_BYTES)
            reader = csv.DictReader(io.StringIO(raw_text))
            days_c: List[str] = []
            rets_c: List[Any] = []
            for i, row in enumerate(reader):
                if not row:
                    continue
                d_val = row.get("day") or row.get("date") or row.get("ts") or f"d{i}"
                r_val = row.get("net") if row.get("net") is not None else row.get("return")
                days_c.append(str(d_val)[:10])
                rets_c.append(r_val)
            return days_c, rets_c
        except Exception:
            return None
    return None


def _safe_read_json_mapping(path: Path) -> Optional[Mapping[str, Any]]:
    if not path.is_file() or path.is_symlink() or _is_inside_forbidden_state(path):
        return None
    try:
        obj = _strict_json_loads(_read_bounded_text(path, MAX_TELEMETRY_FILE_BYTES))
    except Exception:
        return None
    return obj if isinstance(obj, Mapping) else None


def _resolve_state_root_from(state_dir: Optional[Path | str]) -> Path:
    if state_dir is None:
        return Path(__file__).resolve().parents[1] / "state"
    p = Path(state_dir)
    if p.name.lower() == "paper":
        return p.parent
    return p


def audit_forward_books(
    state_dir: Optional[Path | str] = None,
    now_utc: Optional[datetime | str | int | float | Decimal] = None,
    *,
    scale_jump_threshold_pct: Decimal | int | str = DEFAULT_SCALE_ANOMALY_JUMP_PCT,
    adverse_drop_threshold_pct: Decimal | int | str = DEFAULT_ADVERSE_DEPEG_DROP_PCT,
) -> Dict[str, Any]:
    """Strictly read-only deterministic audit of forward-scored books (`rotation_calm`, `ts_trend`, `fresh_fade`).

    Never modifies or overwrites any historical parquet/JSON/JSONL file. Produces viewer-safe,
    zero-raw-float diagnostics explaining:
      1. `rotation_calm` single-day >25% spot-identity scale jumps & XMR1 depeg (`scale_anomaly_flagged`).
      2. `ts_trend` exact forward-record & summary-mapping status (why UI may show `"no forward record yet"`
         when `hl_shadow.score_multi()` writes `trend_daily.parquet` without a `summary["ts_trend"]` key).
      3. `fresh_fade` exact HL_EDGE §56 `DEFINED_FROM = 2026-12-04T00:00:00Z` 28-day warm-up eligibility status.
    """
    now_dt = _coerce_utc_datetime(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    jump_lim = _parse_decimal_strict(scale_jump_threshold_pct)
    drop_lim = _parse_decimal_strict(adverse_drop_threshold_pct)
    if jump_lim is None or jump_lim <= _ZERO:
        raise ValueError("scale_jump_threshold_pct must be positive")
    if drop_lim is None or drop_lim >= _ZERO:
        raise ValueError("adverse_drop_threshold_pct must be negative")

    state_root = _resolve_state_root_from(state_dir)
    if _is_inside_forbidden_state(state_root):
        raise PermissionError("Refusing to read state/mainnet or state/testnet in forward book auditor")

    hl_shadow_dir = state_root / "fund" / "hl_shadow"
    hl_summary = _safe_read_json_mapping(hl_shadow_dir / "summary.json") if hl_shadow_dir.is_dir() else None

    # ---- 1. rotation_calm spot-identity & >25% single-day scale-jump anomaly audit ----
    rc_series: Optional[Tuple[List[str], List[Any]]] = None
    rc_source = None
    if hl_shadow_dir.is_dir():
        for fname in ("rotation_calm_daily.parquet", "rotation_calm_daily.json", "rotation_calm_daily.csv"):
            cand = hl_shadow_dir / fname
            if cand.is_file() and not cand.is_symlink():
                rc_series = _safe_read_daily_series_file(cand)
                if rc_series is not None:
                    rc_source = f"state/fund/hl_shadow/{fname}"
                    break

    rc_summary_raw = hl_summary.get("rotation_calm") if isinstance(hl_summary, Mapping) and isinstance(hl_summary.get("rotation_calm"), Mapping) else None
    rc_verdict = str(rc_summary_raw.get("verdict") or "UNKNOWN").upper() if rc_summary_raw else "UNRECORDED"
    rc_weeks = int(rc_summary_raw.get("weeks") or 0) if rc_summary_raw and not isinstance(rc_summary_raw.get("weeks"), bool) else 0
    rc_sum_total_pct: Optional[Decimal] = None
    rc_sum_worst_pct: Optional[Decimal] = None
    if rc_summary_raw is not None:
        try:
            tr = _parse_decimal_strict(rc_summary_raw.get("total_return"))
            wd = _parse_decimal_strict(rc_summary_raw.get("worst_day"))
            rc_sum_total_pct = (tr * _HUNDRED) if tr is not None else None
            rc_sum_worst_pct = (wd * _HUNDRED) if wd is not None else None
        except ValueError:
            pass

    if rc_series is not None:
        rc_anomaly = detect_daily_return_scale_anomalies(
            rc_series[0],
            rc_series[1],
            scale_jump_threshold_pct=jump_lim,
            adverse_drop_threshold_pct=drop_lim,
        )
    else:
        rc_anomaly = detect_daily_return_scale_anomalies(
            (),
            (),
            scale_jump_threshold_pct=jump_lim,
            adverse_drop_threshold_pct=drop_lim,
        )

    # Also catch summary-level contradiction (e.g. +61.31% week 3 FAILED with worst_day <= -1% when daily file is absent)
    summary_contradiction = bool(
        rc_verdict == "FAILED"
        and rc_sum_total_pct is not None
        and rc_sum_total_pct > jump_lim
        and rc_sum_worst_pct is not None
        and rc_sum_worst_pct <= Decimal("-1.00")
    )
    rc_scale_flagged = bool(rc_anomaly["scale_anomaly_flagged"] or summary_contradiction)
    if summary_contradiction and not rc_anomaly["scale_anomaly_flagged"]:
        rc_anomaly["scale_anomaly_flagged"] = True
        rc_anomaly["restatement_recommended"] = True

    spot_pin_doc = _safe_read_json_mapping(hl_shadow_dir / "spot_identity.json") if hl_shadow_dir.is_dir() else None
    spot_pin_present = spot_pin_doc is not None
    spot_pin_blocking = 0
    if isinstance(spot_pin_doc, Mapping) and isinstance(spot_pin_doc.get("last"), Mapping):
        blk = spot_pin_doc["last"].get("blocking")
        if isinstance(blk, Mapping):
            spot_pin_blocking = len(blk)
    restatement_present = (
        (hl_shadow_dir / "rotation_calm_restatement_seen_dates_NOT_EVIDENCE.parquet").is_file()
        if hl_shadow_dir.is_dir()
        else False
    )

    if rc_scale_flagged:
        rc_status = "SCALE_ANOMALY_FLAGGED_RESTATEMENT_NEEDED"
        rc_diag = (
            "rotation_calm daily record contains an anomalous single-day >25% spot-identity scale jump "
            "or failed/outlier contradiction (historical append-only series kept strictly read-only & untampered; "
            "owner action: enable CANONICAL_SPOT_ONLY and run hl_shadow.restate_rotation_calm)."
        )
    elif rc_anomaly["adverse_depeg_flagged"]:
        rc_status = "ADVERSE_DEPEG_FLAGGED_RESTATEMENT_NEEDED"
        rc_diag = (
            "rotation_calm daily record contains a severe single-day adverse depeg drop (<= -10%, e.g. XMR1 non-canonical "
            "spot depeg); historical file kept read-only & untampered."
        )
    elif rc_series is not None or rc_summary_raw is not None:
        rc_status = "CLEAN_RECORD"
        rc_diag = "rotation_calm forward record has no single-day >25% scale jumps or <= -10% depeg outliers."
    else:
        rc_status = "DATA_ABSENT_CLEAN_CI"
        rc_diag = "No local state/fund/hl_shadow/rotation_calm record present in this checkout."

    rotation_calm_diag: Dict[str, Any] = {
        "book": "rotation_calm",
        "status": rc_status,
        "scale_anomaly_flagged": rc_scale_flagged,
        "adverse_depeg_flagged": bool(rc_anomaly["adverse_depeg_flagged"]),
        "summary_contradiction_flagged": summary_contradiction,
        "recorded_verdict": rc_verdict,
        "recorded_weeks": rc_weeks,
        "recorded_total_return_pct": _decimal_str(rc_sum_total_pct, places=_Q2) if rc_sum_total_pct is not None else None,
        "recorded_worst_day_pct": _decimal_str(rc_sum_worst_pct, places=_Q2) if rc_sum_worst_pct is not None else None,
        "source_file": rc_source,
        "spot_identity_pin_present": spot_pin_present,
        "spot_identity_blocking_count": spot_pin_blocking,
        "restatement_file_present": restatement_present,
        "historical_files_untampered": True,
        "anomaly_audit": rc_anomaly,
        "plain_english_diagnosis": rc_diag,
    }

    # ---- 2. ts_trend forward-record & summary-mapping eligibility diagnostics ----
    trend_series: Optional[Tuple[List[str], List[Any]]] = None
    trend_source = None
    if hl_shadow_dir.is_dir():
        for fname in ("trend_daily.parquet", "trend_daily.json", "trend_daily.csv", "ts_trend_daily.parquet"):
            cand = hl_shadow_dir / fname
            if cand.is_file() and not cand.is_symlink():
                trend_series = _safe_read_daily_series_file(cand)
                if trend_series is not None:
                    trend_source = f"state/fund/hl_shadow/{fname}"
                    break
    trend_targets_doc = _safe_read_json_mapping(hl_shadow_dir / "trend_targets.json") if hl_shadow_dir.is_dir() else None
    trend_targets_as_of = redact_viewer_text(str(trend_targets_doc.get("as_of") or "")).strip()[:20] if isinstance(trend_targets_doc, Mapping) else None
    if not trend_targets_as_of:
        trend_targets_as_of = None
    summary_has_ts_trend = isinstance(hl_summary, Mapping) and isinstance(hl_summary.get("ts_trend"), Mapping)
    summary_has_trend = isinstance(hl_summary, Mapping) and isinstance(hl_summary.get("trend"), Mapping)

    alloc_dir = state_root / "fund" / "dynamic"
    alloc_doc = _safe_read_json_mapping(alloc_dir / "allocation.json") if alloc_dir.is_dir() else None
    dyn_sleeves = alloc_doc.get("sleeves") if isinstance(alloc_doc, Mapping) and isinstance(alloc_doc.get("sleeves"), Mapping) else {}
    dyn_alias_present = "trend" in dyn_sleeves or "ts_trend" in dyn_sleeves

    trend_days = len(trend_series[0]) if trend_series is not None else 0
    trend_weeks = trend_days // 7
    trend_first = trend_series[0][0] if (trend_series is not None and trend_series[0]) else None
    trend_last = trend_series[0][-1] if (trend_series is not None and trend_series[0]) else None
    trend_anomaly = (
        detect_daily_return_scale_anomalies(trend_series[0], trend_series[1], scale_jump_threshold_pct=jump_lim, adverse_drop_threshold_pct=drop_lim)
        if trend_series is not None
        else None
    )

    if summary_has_ts_trend:
        ts_status = "SUMMARY_RECORDED"
        ts_diag = f"ts_trend forward record is present in hl_shadow/summary.json ({trend_days} daily rows, {trend_weeks} weeks)."
    elif trend_days > 0:
        ts_status = "DAILY_PARQUET_PRESENT_UNMAPPED_IN_SUMMARY"
        ts_diag = (
            f"ts_trend has {trend_days} scored daily rows ({trend_weeks} weeks, {trend_first}..{trend_last}) in "
            f"{trend_source}, but hl_shadow/summary.json and hl_status.BOOKS omit the 'ts_trend' key (it is stored "
            "under alias 'trend' for multi_10/20/30 and dynamic allocation), causing UI 'no forward record yet'."
        )
    elif trend_targets_doc is not None or dyn_alias_present:
        ts_status = "TARGETS_ACTIVE_AWAITING_DAILY_RECORD"
        ts_diag = "ts_trend targets/allocation exist under alias 'trend', awaiting scored daily returns in trend_daily.parquet."
    else:
        ts_status = "NO_FORWARD_RECORD_YET"
        ts_diag = (
            "No local state/fund/hl_shadow/trend_daily.parquet or summary['ts_trend'] record found yet "
            "(hl_shadow.score_multi requires >=120d history warmup before emitting trend_daily.parquet)."
        )

    ts_trend_diag: Dict[str, Any] = {
        "book": "ts_trend",
        "eligibility_status": ts_status,
        "trend_daily_present": trend_series is not None and trend_days > 0,
        "trend_daily_days": trend_days,
        "trend_daily_weeks": trend_weeks,
        "trend_daily_first_day": trend_first,
        "trend_daily_last_day": trend_last,
        "source_file": trend_source,
        "trend_targets_present": trend_targets_doc is not None,
        "trend_targets_as_of": trend_targets_as_of,
        "summary_has_ts_trend_key": summary_has_ts_trend,
        "summary_has_trend_key": summary_has_trend,
        "dynamic_allocation_alias_present": dyn_alias_present,
        "scale_anomaly_flagged": bool(trend_anomaly["scale_anomaly_flagged"]) if trend_anomaly else False,
        "plain_english_diagnosis": ts_diag,
    }

    # ---- 3. fresh_fade HL_EDGE §56 DEFINED_FROM warm-up & desk_books eligibility diagnostics ----
    defined_from_dt = _coerce_utc_datetime(FRESH_FADE_DEFINED_FROM_UTC)
    assert defined_from_dt is not None
    rem_sec = max(Decimal("0"), Decimal(str((defined_from_dt - now_dt).total_seconds())))
    days_until_defined = (rem_sec / Decimal("86400")).quantize(_Q2, rounding=ROUND_HALF_UP)
    is_past_defined = now_dt >= defined_from_dt

    ff_done_doc = _safe_read_json_mapping(state_root / "fresh_flow" / "done.json") if (state_root / "fresh_flow").is_dir() else None
    ff_done_hour = redact_viewer_text(str(ff_done_doc.get("hour") or "")).strip()[:25] if isinstance(ff_done_doc, Mapping) else None
    if not ff_done_hour:
        ff_done_hour = None

    ff_journal_entries = 0
    ff_scored_days = 0
    ff_nonzero_weight_days = 0
    ff_last_day: Optional[str] = None
    db_journal = state_root / "desk_books" / "journal.jsonl"
    if db_journal.is_file() and not db_journal.is_symlink() and not _is_inside_forbidden_state(db_journal):
        try:
            raw_j = _read_bounded_text(db_journal, MAX_TELEMETRY_FILE_BYTES)
            for ln in raw_j.splitlines():
                s = ln.strip()
                if not s:
                    continue
                try:
                    row = _strict_json_loads(s)
                except ValueError:
                    continue
                if isinstance(row, Mapping) and str(row.get("book") or "") == "fresh_fade":
                    ff_journal_entries += 1
                    if row.get("scored") is True:
                        ff_scored_days += 1
                    w = row.get("weights")
                    if isinstance(w, Mapping) and len(w) > 0:
                        ff_nonzero_weight_days += 1
                    d_str = str(row.get("day") or "").strip()[:10]
                    if d_str:
                        ff_last_day = d_str
        except (OSError, ValueError):
            pass

    if ff_scored_days > 0:
        ff_status = "ACTIVE_SCORING"
        ff_diag = f"fresh_fade is actively scoring ({ff_scored_days} scored day(s) recorded through {ff_last_day or 'latest'})."
    elif not is_past_defined:
        ff_status = "WAITING_FOR_DEFINED_FROM_WARMUP"
        ff_diag = (
            f"0 scored days is expected by design (HL_EDGE s56): fresh_flow requires a 28-day tape baseline and is "
            f"undefined before {FRESH_FADE_DEFINED_FROM_UTC} ({_decimal_str(days_until_defined, places=_Q2)} day(s) remaining; "
            "first scored day occurs the UTC day after the first non-empty post-gate decision)."
        )
    else:
        ff_status = "ELIGIBLE_AWAITING_FIRST_SCORED_DAY"
        ff_diag = (
            f"fresh_fade passed DEFINED_FROM ({FRESH_FADE_DEFINED_FROM_UTC}) with {ff_nonzero_weight_days} non-empty decision day(s) "
            "and 0 scored days yet; requires >=12 fresh_flow hours and >=12 eligible crypto coins at the 23:00 UTC reading."
        )

    fresh_fade_diag: Dict[str, Any] = {
        "book": "fresh_fade",
        "eligibility_status": ff_status,
        "defined_from_utc": FRESH_FADE_DEFINED_FROM_UTC,
        "is_past_defined_from": is_past_defined,
        "days_until_defined": _decimal_str(days_until_defined, places=_Q2),
        "fresh_flow_done_hour_utc": ff_done_hour,
        "journal_entries_count": ff_journal_entries,
        "scored_days": ff_scored_days,
        "nonzero_weight_days": ff_nonzero_weight_days,
        "last_journal_day": ff_last_day,
        "plain_english_diagnosis": ff_diag,
    }

    flagged_forward_books = [
        name
        for name, item in (("rotation_calm", rotation_calm_diag), ("ts_trend", ts_trend_diag))
        if item.get("scale_anomaly_flagged") is True
    ]
    return {
        "as_of_utc": _iso_utc(now_dt),
        "read_only": True,
        "historical_files_untampered": True,
        "scale_jump_threshold_pct": _decimal_str(jump_lim, places=_Q2),
        "scale_anomalies_flagged_count": len(flagged_forward_books),
        "scale_anomaly_books": flagged_forward_books,
        "rotation_calm": rotation_calm_diag,
        "ts_trend": ts_trend_diag,
        "fresh_fade": fresh_fade_diag,
    }


# ---------------------------------------------------------------------------
# W53: whole-estate strategy truth audit (deterministic, read-only, one pass)
# ---------------------------------------------------------------------------
TRUTH_AUDIT_SCHEMA: str = "apex.strategy_truth_audit.v1"
TRUTH_TRUTHFUL: str = "TRUTHFUL"
TRUTH_FLAT_OR_NO_SIGNALS: str = "FLAT_OR_NO_SIGNALS"
TRUTH_BASE_EQUITY_DRIFT: str = "BASE_EQUITY_DRIFT_CAP_CHANGE"
TRUTH_POISONED_GLITCH: str = "POISONED_GLITCH_QUARANTINED"
TRUTH_SUSPECT_SPIKES: str = "SUSPECT_SPIKES_FLAGGED"
TRUTH_SCALE_ANOMALY: str = "SCALE_ANOMALY_FLAGGED"
TRUTH_INFLATED_BOOK: str = "PRE_FIX_INFLATED_NEEDS_CLEAN_RESET"
TRUTH_BACKTEST_NOT_PROMOTABLE: str = "BACKTEST_NOT_PROMOTABLE"
TRUTH_BACKTEST_PASSES: str = "BACKTEST_PASSES_OVERFIT_AUDIT"
TRUTH_UNREADABLE: str = "UNREADABLE"
TRUTH_NO_RECORD: str = "NO_RECORD"
# Mirrors hl_shadow's hedged-carry quarantine (HEDGED_CARRY_MAX_ABS_DAILY_RET / _SUSPECT_ABS_DAILY_RET) without importing it
HEDGED_CARRY_TRUTH_BOOKS: frozenset[str] = frozenset({"rotation_calm", "hype_carry", "floor_carry"})
HEDGED_CARRY_GLITCH_ABS_PCT: Decimal = Decimal("10.00")
HEDGED_CARRY_SUSPECT_ABS_PCT: Decimal = Decimal("5.00")
BASE_EQUITY_DRIFT_DROP_PCT: Decimal = Decimal("-50.00")
TRUTH_HIGH_SHARPE_UNPROVEN: Decimal = Decimal("3.0")     # "high Sharpe is a bug until proven" (GROUND_TRUTH section 6)
TRUTH_DSR_PROMOTION_MIN: Decimal = Decimal("0.95")
_TRUTH_SEVERITY: Dict[str, int] = {
    TRUTH_UNREADABLE: 0,
    TRUTH_INFLATED_BOOK: 1,
    TRUTH_BASE_EQUITY_DRIFT: 2,
    TRUTH_POISONED_GLITCH: 3,
    TRUTH_SCALE_ANOMALY: 4,
    TRUTH_SUSPECT_SPIKES: 5,
    TRUTH_FLAT_OR_NO_SIGNALS: 6,
    TRUTH_BACKTEST_NOT_PROMOTABLE: 7,
    TRUTH_NO_RECORD: 8,
    TRUTH_BACKTEST_PASSES: 9,
    TRUTH_TRUTHFUL: 10,
}


def _compound_return_pct(rets: Sequence[Decimal]) -> Decimal:
    eq = Decimal("1")
    for r in rets:
        eq *= (Decimal("1") + r)
        if eq < _ZERO:
            eq = _ZERO
    return (eq - Decimal("1")) * _HUNDRED


def _read_parquet_last_equity(path: Path) -> Optional[Decimal]:
    """The last finite positive `equity` of a daily parquet (pilot_twin's record keeps one), else None. Read only."""
    try:
        import pandas as pd  # optional local import
        df = pd.read_parquet(path)
    except Exception:
        return None
    if df is None or "equity" not in df.columns or not len(df):
        return None
    for val in reversed(list(df["equity"])):
        try:
            d = _parse_decimal_strict(val)
        except (ValueError, ArithmeticError):
            continue
        if d is not None and d > _ZERO:
            return d
    return None


def _earliest_mark_equity(marks_path: Path) -> Optional[Decimal]:
    """The earliest finite positive mark equity in a `<book>_marks.jsonl` (bounded read, read only)."""
    if not marks_path.is_file() or marks_path.is_symlink() or _is_inside_forbidden_state(marks_path):
        return None
    try:
        text = _read_bounded_text(marks_path, MAX_TELEMETRY_FILE_BYTES)
    except Exception:
        return None
    best: Optional[Tuple[str, Decimal]] = None
    for line in text.splitlines():
        try:
            rec = json.loads(line)
            eq = _parse_decimal_strict(rec.get("equity")) if isinstance(rec, dict) else None
        except (ValueError, ArithmeticError):
            continue
        at = str(rec.get("at") or "")
        if eq is None or eq <= _ZERO or not at:
            continue
        if best is None or at < best[0]:
            best = (at, eq)
    return best[1] if best else None


def audit_daily_series_truth(
    book: str,
    dates: Sequence[Any],
    daily_returns: Sequence[Any],
    *,
    hedged_carry: bool = False,
    rebase_equity: Optional[Tuple[Decimal, Decimal]] = None,
) -> Dict[str, Any]:
    """Pure truth verdict on one daily return record. Precedence: UNREADABLE > BASE_EQUITY_DRIFT_CAP_CHANGE (a single day <= -50 %) >
    POISONED_GLITCH_QUARANTINED (hedged carry, |day| > 10 %) / SCALE_ANOMALY_FLAGGED (other books, |day| > 25 %) > SUSPECT_SPIKES_FLAGGED
    (hedged carry, 5-10 %) > FLAT_OR_NO_SIGNALS (STALE_ZERO_FEED_GUARD) > TRUTHFUL. `clean_return_pct` compounds the record without its
    flagged days; with a base-equity drift and `rebase_equity` = (earliest mark equity, last equity) it is the equity path instead."""
    from apex.fund import forward_books_universal_scorer as fbu   # stdlib-only module: the same stale-zero thresholds

    days_lbl: List[str] = []
    rets: List[Decimal] = []
    unreadable: List[str] = []
    for idx, (raw_day, raw_ret) in enumerate(zip(dates, daily_returns)):
        lbl = redact_viewer_text(str(raw_day if raw_day is not None else f"day_{idx}")).strip()[:24] or f"day_{idx}"
        try:
            r = _parse_decimal_strict(raw_ret)
        except (ValueError, ArithmeticError):
            unreadable.append(lbl)
            continue
        if r is None:
            unreadable.append(lbl)
            continue
        days_lbl.append(lbl)
        rets.append(r)

    drift = [i for i, r in enumerate(rets) if r * _HUNDRED <= BASE_EQUITY_DRIFT_DROP_PCT]
    glitch_lim = HEDGED_CARRY_GLITCH_ABS_PCT if hedged_carry else DEFAULT_SCALE_ANOMALY_JUMP_PCT
    glitch = [i for i, r in enumerate(rets) if abs(r * _HUNDRED) > glitch_lim and i not in drift]
    suspect = ([i for i, r in enumerate(rets) if HEDGED_CARRY_SUSPECT_ABS_PCT < abs(r * _HUNDRED) <= HEDGED_CARRY_GLITCH_ABS_PCT]
               if hedged_carry else [])
    flagged = set(drift) | set(glitch) | set(suspect)

    zeros = sum(1 for r in rets if r == _ZERO)
    trailing = 0
    for r in reversed(rets):
        if r != _ZERO:
            break
        trailing += 1
    share = (Decimal(zeros) / Decimal(len(rets))) if rets else _ZERO
    stale = bool(rets) and (trailing >= fbu.STALE_ZERO_TRAILING_DAYS or share > fbu.STALE_ZERO_MAX_SHARE)

    issues: List[str] = []
    if unreadable:
        issues.append(f"UNREADABLE_DAYS:{len(unreadable)}")
    if drift:
        issues.append("BASE_EQUITY_DRIFT:" + ",".join(f"{days_lbl[i]}={_decimal_str(rets[i] * _HUNDRED, places=_Q2)}%" for i in drift))
    if glitch:
        tag = "HEDGED_CARRY_GLITCH" if hedged_carry else "SCALE_JUMP"
        issues.append(f"{tag}:" + ",".join(f"{days_lbl[i]}={_decimal_str(rets[i] * _HUNDRED, places=_Q2)}%" for i in glitch))
    if suspect:
        issues.append("SUSPECT_SPIKE:" + ",".join(f"{days_lbl[i]}={_decimal_str(rets[i] * _HUNDRED, places=_Q2)}%" for i in suspect))
    if stale:
        issues.append(f"STALE_ZERO_FEED:trailing={trailing},zero_share={_decimal_str(share * _HUNDRED, places=_Q2)}%")

    if not rets and not unreadable:
        status = TRUTH_NO_RECORD
    elif unreadable:
        status = TRUTH_UNREADABLE
    elif drift:
        status = TRUTH_BASE_EQUITY_DRIFT
    elif glitch:
        status = TRUTH_POISONED_GLITCH if hedged_carry else TRUTH_SCALE_ANOMALY
    elif suspect:
        status = TRUTH_SUSPECT_SPIKES
    elif stale:
        status = TRUTH_FLAT_OR_NO_SIGNALS
    else:
        status = TRUTH_TRUTHFUL

    raw_pct = _compound_return_pct(rets)
    clean_basis = "EXCLUDING_FLAGGED_DAYS" if flagged else "FULL_RECORD"
    clean_pct = _compound_return_pct([r for i, r in enumerate(rets) if i not in flagged])
    if drift and rebase_equity is not None and rebase_equity[0] > _ZERO and rebase_equity[1] > _ZERO:
        clean_pct = (rebase_equity[1] / rebase_equity[0] - Decimal("1")) * _HUNDRED
        clean_basis = "EQUITY_PATH_FROM_EARLIEST_MARK"
    summary_map = {
        TRUTH_TRUTHFUL: "clean record",
        TRUTH_NO_RECORD: "no scored days yet",
        TRUTH_UNREADABLE: "unreadable values: the record cannot be scored",
        TRUTH_BASE_EQUITY_DRIFT: "a cap/base-equity change was booked as a loss; repair with python -m apex.fund.pilot_twin --recompute-daily",
        TRUTH_POISONED_GLITCH: "single-day glitch(es) a hedged carry book cannot make: raw compounded return is not carry evidence",
        TRUTH_SCALE_ANOMALY: "single-day scale jump(s) above 25 %: raw compounded return is not evidence",
        TRUTH_SUSPECT_SPIKES: "suspect single-day spike(s) for a hedged carry book: excluded from the clean return",
        TRUTH_FLAT_OR_NO_SIGNALS: "flat feed or no signals: zero days dominate the record, nothing is being tested",
    }
    return {
        "book": book,
        "truth_status": status,
        "days": len(rets),
        "raw_return_pct": _decimal_str(raw_pct, places=_Q2),
        "clean_return_pct": _decimal_str(clean_pct, places=_Q2),
        "clean_return_basis": clean_basis,
        "flagged_issues": issues,
        "flagged_days": sorted(days_lbl[i] for i in flagged),
        "trailing_zero_days": trailing,
        "zero_day_share_pct": _decimal_str(share * _HUNDRED, places=_Q2),
        "honest_summary": f"{book}: {summary_map[status]} (raw {_decimal_str(raw_pct, places=_Q2)}%, "
                          f"clean {_decimal_str(clean_pct, places=_Q2)}% [{clean_basis}]).",
    }


def _audit_live_edge_book_truth(path: Path, rel: str) -> Dict[str, Any]:
    rec = _safe_read_json_mapping(path)
    if rec is None:
        return {"book": "live_edge_book", "source": rel, "kind": "paper_book_state", "truth_status": TRUTH_UNREADABLE,
                "days": 0, "raw_return_pct": None, "clean_return_pct": None, "clean_return_basis": None,
                "flagged_issues": ["UNREADABLE_BOOK_STATE"], "flagged_days": [],
                "honest_summary": "live_edge_book: book_state.json unreadable."}
    from apex.fund import live_edge_paper_trader as lept      # read-only pure audit (no network, no writes)
    a = lept.audit_book_state_integrity(rec)
    inflated = a["integrity_status"] != lept.INTEGRITY_STATUS_CLEAN
    return {
        "book": "live_edge_book",
        "source": rel,
        "kind": "paper_book_state",
        "truth_status": TRUTH_INFLATED_BOOK if inflated else TRUTH_TRUTHFUL,
        "days": None,
        "raw_return_pct": a["return_pct_reported"],
        "clean_return_pct": a["return_pct_excluding_accrued_funding"] if inflated else a["return_pct_reported"],
        "clean_return_basis": "EXCLUDING_BOOKED_FUNDING" if inflated else "FULL_RECORD",
        "flagged_issues": [f"{i['code']}:{redact_viewer_text(str(i['detail']))[:240]}" for i in a["issues"]],
        "flagged_days": [],
        "open_positions_count": a["open_positions_count"],
        "gross_leverage": a["gross_leverage"],
        "accrued_funding_usd": a["accrued_funding_usd"],
        "honest_summary": "live_edge_book: " + redact_viewer_text(a["honest_summary"])[:400],
    }


def _audit_cherry_pick_truth(path: Path, rel: str) -> Dict[str, Any]:
    rec = _safe_read_json_mapping(path)
    base = {"book": "max_profit_cherry_pick", "source": rel, "kind": "backtest_snapshot", "days": None, "flagged_days": []}
    if rec is None:
        return {**base, "truth_status": TRUTH_UNREADABLE, "raw_return_pct": None, "clean_return_pct": None, "clean_return_basis": None,
                "flagged_issues": ["UNREADABLE_SNAPSHOT"], "honest_summary": "max_profit_cherry_pick: snapshot unreadable."}
    oa = rec.get("overfit_audit") if isinstance(rec.get("overfit_audit"), Mapping) else {}
    issues: List[str] = ["BACKTEST_NOT_FORWARD_EVIDENCE"]
    verdict = str(oa.get("honest_promotion_verdict") or "UNKNOWN")
    if "NOT" in verdict.upper() or verdict == "UNKNOWN":
        issues.append(f"PROMOTION_VERDICT:{redact_viewer_text(verdict)[:80]}")
    if oa.get("cost_stress_2x_survives") is False:
        issues.append("FAILS_2X_COST_STRESS")
    try:
        dsr = _parse_decimal_strict(oa.get("firm_trial_dsr"))
    except (ValueError, ArithmeticError):
        dsr = None
    if dsr is None or dsr < TRUTH_DSR_PROMOTION_MIN:
        issues.append(f"FIRM_TRIAL_DSR_BELOW_{_decimal_str(TRUTH_DSR_PROMOTION_MIN, places=_Q2)}:"
                      f"{_decimal_str(dsr, places=_Q4) if dsr is not None else 'MISSING'}")
    high = []
    for s in rec.get("individual_strategies") or []:
        if not isinstance(s, Mapping):
            continue
        try:
            sh = _parse_decimal_strict(s.get("oos_sharpe"))
        except (ValueError, ArithmeticError):
            continue
        if sh is not None and sh > TRUTH_HIGH_SHARPE_UNPROVEN:
            high.append(f"{redact_viewer_text(str(s.get('strategy_id') or '?'))[:48]}={_decimal_str(sh, places=_Q2)}")
    if high:
        issues.append("HIGH_SHARPE_UNPROVEN:" + ",".join(sorted(high)))
    p2 = (rec.get("portfolios") or {}).get("P2_OOS_CHERRY_PICKED_ALPHA_1X") if isinstance(rec.get("portfolios"), Mapping) else None
    try:
        p2_ret = _parse_decimal_strict(p2.get("total_return_pct")) if isinstance(p2, Mapping) else None
    except (ValueError, ArithmeticError):
        p2_ret = None
    promotable = len(issues) == 1
    return {
        **base,
        "truth_status": TRUTH_BACKTEST_PASSES if promotable else TRUTH_BACKTEST_NOT_PROMOTABLE,
        "raw_return_pct": _decimal_str(p2_ret, places=_Q2) if p2_ret is not None else None,
        "clean_return_pct": None,
        "clean_return_basis": "BACKTEST_ONLY_NO_FORWARD_RETURN",
        "flagged_issues": issues,
        "honest_summary": (f"max_profit_cherry_pick: a backtest (P2 {(_decimal_str(p2_ret, places=_Q2) + '%') if p2_ret is not None else 'n/a'}), "
                           f"not forward evidence; verdict {redact_viewer_text(verdict)[:80]}."),
    }


def audit_all_strategy_truth(root: Path | str) -> Dict[str, Any]:
    """W53 whole-estate truth audit in one deterministic, strictly read-only pass over ``<root>/state``:
    every ``*_daily.parquet`` under ``state/fund/`` (stale-zero feeds, base-equity drift, hedged-carry glitches, scale jumps),
    ``state/paper/live_edge_book/book_state.json`` (live_edge_paper_trader.audit_book_state_integrity) and
    ``state/max_profit_cherry_pick.json`` (overfit audit). Returns per-book ``truth_status``, exact ``clean_return_pct``,
    ``flagged_issues`` and ``honest_summary``. Never writes, never reads state/mainnet or state/testnet, no clock."""
    base = Path(root)
    state = base / "state"
    books: List[Dict[str, Any]] = []
    fund = state / "fund"
    if fund.is_dir() and not fund.is_symlink():
        for p in sorted(fund.rglob("*_daily.parquet"), key=lambda x: x.as_posix()):
            if p.is_symlink() or _is_inside_forbidden_state(p):
                continue
            rel = p.relative_to(base).as_posix()
            name = p.name[: -len("_daily.parquet")]
            series = _safe_read_daily_series_file(p)
            if series is None:
                rec = audit_daily_series_truth(name, ["file"], ["unreadable-file"])     # parquet could not be read: UNREADABLE
            else:
                rebase = None
                eq_last = _read_parquet_last_equity(p)
                if eq_last is not None:
                    eq_first = _earliest_mark_equity(p.parent / f"{name}_marks.jsonl")
                    rebase = (eq_first, eq_last) if eq_first is not None else None
                rec = audit_daily_series_truth(name, series[0], series[1], hedged_carry=name in HEDGED_CARRY_TRUTH_BOOKS,
                                               rebase_equity=rebase)
            books.append({**rec, "source": rel, "kind": "daily_parquet"})
    le = state / "paper" / "live_edge_book" / "book_state.json"
    if le.is_file():
        books.append(_audit_live_edge_book_truth(le, le.relative_to(base).as_posix()))
    cp = state / "max_profit_cherry_pick.json"
    if cp.is_file():
        books.append(_audit_cherry_pick_truth(cp, cp.relative_to(base).as_posix()))

    books.sort(key=lambda b: (_TRUTH_SEVERITY.get(b["truth_status"], 99), b["source"]))
    counts: Dict[str, int] = {}
    for b in books:
        counts[b["truth_status"]] = counts.get(b["truth_status"], 0) + 1
    truthful = counts.get(TRUTH_TRUTHFUL, 0)
    flagged = [b["book"] for b in books if b["truth_status"] not in (TRUTH_TRUTHFUL, TRUTH_NO_RECORD, TRUTH_BACKTEST_PASSES)]
    payload: Dict[str, Any] = {
        "schema": TRUTH_AUDIT_SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "read_only": True,
        "state_dir_exists": state.is_dir(),
        "books_total": len(books),
        "truthful_count": truthful,
        "flagged_count": len(flagged),
        "truth_status_counts": dict(sorted(counts.items())),
        "flagged_books": flagged,
        "books": books,
        "honest_summary": (f"{len(books)} strategy records audited: {truthful} truthful, {len(flagged)} flagged "
                           f"({', '.join(f'{k}={v}' for k, v in sorted(counts.items()) if k != TRUTH_TRUTHFUL) or 'none'})."),
    }
    payload = sanitize_viewer_payload(payload)
    payload["snapshot_sha256"] = compute_snapshot_sha256(payload)
    return payload


def _compute_fleet_health_and_bullets(
    *,
    state_dir_exists: bool,
    cards: Sequence[PaperBookCard],
    bucket_counts: Mapping[str, int],
    corrupt_books: Sequence[str],
    uninitialized_books: Sequence[str],
    stale_continuous_books: Sequence[str],
    halted_books: Sequence[str],
    global_halt_present: bool,
    active_equity: Decimal,
    active_pnl: Decimal,
    active_positions: int,
    active_books_with_equity: int,
    active_max_age_minutes: Decimal,
    paused_max_age_minutes: Decimal,
) -> Tuple[str, str, List[str]]:
    active_n = bucket_counts[BUCKET_ACTIVE_LIVE_TICKING]
    paused_n = bucket_counts[BUCKET_PAUSED_OR_SCHEDULED]
    hist_n = bucket_counts[BUCKET_HISTORICAL_ARCHIVE]
    corrupt_n = len(corrupt_books)
    uninit_n = len(uninitialized_books)
    total_n = len(cards)
    active_window_min = int(active_max_age_minutes)
    paused_window_h = int((paused_max_age_minutes / _SIXTY).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    if corrupt_n > 0:
        verdict = FLEET_HEALTH_CORRUPT_BOOK_DETECTED
        headline = (
            f"Corrupt telemetry detected in {corrupt_n} paper book(s): "
            f"{', '.join(corrupt_books[:5])}. Failed closed and excluded from live totals."
        )
    elif not state_dir_exists or total_n == 0 or (active_n == 0 and paused_n == 0 and hist_n == 0):
        verdict = FLEET_HEALTH_OFFLINE_NO_BOOKS
        if not state_dir_exists:
            headline = "No state/paper directory mounted (clean CI or fresh checkout) — 0 paper books audited."
        elif total_n == 0:
            headline = "state/paper directory is empty — no paper books have been initialized yet."
        else:
            headline = f"{uninit_n} uninitialized paper book folder(s) found, with zero recorded telemetry yet."
    elif active_n == 0:
        verdict = FLEET_HEALTH_WARNING_STALE_ACTIVE
        headline = (
            f"No paper books ticked in the last {active_window_min} minutes "
            f"({paused_n} paused/scheduled, {hist_n} historical archive)."
        )
    elif stale_continuous_books:
        verdict = FLEET_HEALTH_WARNING_STALE_ACTIVE
        headline = (
            f"{active_n} live paper book(s) ticking, but {len(stale_continuous_books)} continuous runner(s) "
            f"exceeded {active_window_min}m freshness: {', '.join(stale_continuous_books[:5])}."
        )
    else:
        verdict = FLEET_HEALTH_HEALTHY_LIVE
        headline = (
            f"Live paper fleet is healthy: {active_n} book(s) actively ticking within "
            f"{active_window_min}m with zero corrupt files."
        )

    bullets: List[str] = [headline]

    if active_n > 0:
        if active_books_with_equity > 0:
            bullets.append(
                f"Active live books ({active_n} ticking; {active_books_with_equity} with tracked NAV): "
                f"{_fmt_usd(active_equity)} combined equity, {_fmt_signed_usd(active_pnl)} net PnL, "
                f"{active_positions} open position(s)."
            )
        else:
            bullets.append(
                f"Active live books ({active_n} ticking): live read-only scanners/planners running cleanly "
                f"({active_positions} tracked signal position(s))."
            )

    if paused_n > 0:
        if stale_continuous_books:
            scheduled_only = paused_n - len(stale_continuous_books)
            msg = (
                f"Paused/scheduled ({paused_n} book(s), {active_window_min}m..{paused_window_h}h old): "
                f"{len(stale_continuous_books)} continuous runner(s) stale ({', '.join(stale_continuous_books[:5])})"
            )
            if scheduled_only > 0:
                msg += f" and {scheduled_only} daily/weekly cadence book(s)."
            else:
                msg += "."
            bullets.append(msg)
        else:
            bullets.append(
                f"Paused/scheduled ({paused_n} book(s), {active_window_min}m..{paused_window_h}h old): "
                f"expected daily/weekly cadence or intentionally paused books — no live fault."
            )

    if hist_n > 0:
        bullets.append(
            f"Historical archives ({hist_n} book(s), >{paused_window_h}h old): "
            f"completed past research studies or parked soak runs — NOT a system failure."
        )

    if corrupt_n > 0:
        bullets.append(
            f"Actionable corrupt books ({corrupt_n}): {', '.join(corrupt_books[:8])} — "
            f"inspect malformed JSON/CSV or non-finite values."
        )

    if uninit_n > 0:
        bullets.append(
            f"Uninitialized/empty folders ({uninit_n}): {', '.join(uninitialized_books[:8])} — "
            f"no telemetry files written yet (safe to initialize or archive)."
        )

    if global_halt_present:
        bullets.append(
            "Safety flag: state/paper/GLOBAL_HALT is present — paper fleet risk-reduction posture is active."
        )
    elif halted_books:
        bullets.append(
            f"Per-book HALT flags active on {len(halted_books)} book(s): {', '.join(halted_books[:8])}."
        )

    if not state_dir_exists:
        bullets.append(
            "Clean CI mode: state/paper/ does not exist in this checkout; empty audit returned honestly without synthetic data."
        )

    return verdict, headline, bullets


# ---------------------------------------------------------------------------
# Public Auditor & Canonical Viewer-Safe Snapshot Builder
# ---------------------------------------------------------------------------
def audit_paper_books(
    state_dir: Optional[Path | str] = None,
    now_utc: Optional[datetime | str | int | float | Decimal] = None,
    *,
    active_max_age_minutes: Decimal | int | str = DEFAULT_ACTIVE_MAX_AGE_MINUTES,
    paused_max_age_minutes: Decimal | int | str = DEFAULT_PAUSED_MAX_AGE_MINUTES,
) -> Dict[str, Any]:
    """Strictly read-only scan and 4-bucket classification of `state/paper/*`."""
    now_dt = _coerce_utc_datetime(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)

    active_limit = _parse_decimal_strict(active_max_age_minutes)
    paused_limit = _parse_decimal_strict(paused_max_age_minutes)
    if active_limit is None or active_limit < _ZERO:
        raise ValueError("active_max_age_minutes must be a non-negative finite Decimal")
    if paused_limit is None or paused_limit < active_limit:
        raise ValueError("paused_max_age_minutes must be >= active_max_age_minutes")

    if state_dir is None:
        repo_default = Path(__file__).resolve().parents[1]
        paper_dir = repo_default / "state" / "paper"
    else:
        raw_path = Path(state_dir)
        if raw_path.name.lower() != "paper" and (raw_path / "paper").is_dir():
            paper_dir = raw_path / "paper"
        else:
            paper_dir = raw_path

    if _is_inside_forbidden_state(paper_dir):
        raise PermissionError("Refusing to read state/mainnet or state/testnet — paper auditor is state/paper only")

    forward_books_audit = audit_forward_books(state_dir=paper_dir, now_utc=now_dt)

    bucket_counts: Dict[str, int] = {b: 0 for b in ALL_BUCKETS}
    buckets: Dict[str, List[str]] = {b: [] for b in ALL_BUCKETS}

    if not paper_dir.exists() or not paper_dir.is_dir() or paper_dir.is_symlink():
        verdict, headline, bullets = _compute_fleet_health_and_bullets(
            state_dir_exists=False,
            cards=(),
            bucket_counts=bucket_counts,
            corrupt_books=(),
            uninitialized_books=(),
            stale_continuous_books=(),
            halted_books=(),
            global_halt_present=False,
            active_equity=_ZERO,
            active_pnl=_ZERO,
            active_positions=0,
            active_books_with_equity=0,
            active_max_age_minutes=active_limit,
            paused_max_age_minutes=paused_limit,
        )
        return {
            "as_of_utc": _iso_utc(now_dt),
            "now_ms": int(now_dt.timestamp() * 1000),
            "state_dir_exists": False,
            "degraded_clean_ci": True,
            "global_halt_present": False,
            "active_fleet_health": verdict,
            "active_fleet_health_headline": headline,
            "thresholds": {
                "active_max_age_minutes": _decimal_str(active_limit, places=_Q2),
                "paused_max_age_minutes": _decimal_str(paused_limit, places=_Q2),
                "max_future_skew_minutes": _decimal_str(MAX_FUTURE_SKEW_MINUTES, places=_Q2),
                "scale_anomaly_jump_pct": _decimal_str(DEFAULT_SCALE_ANOMALY_JUMP_PCT, places=_Q2),
            },
            "summary": {
                "total_books_discovered": 0,
                "active_live_ticking_count": 0,
                "paused_or_scheduled_count": 0,
                "historical_archive_count": 0,
                "uninitialized_or_corrupt_count": 0,
                "uninitialized_empty_count": 0,
                "corrupt_books_count": 0,
                "halted_books_count": 0,
                "stale_continuous_active_count": 0,
                "stale_continuous_active_books": [],
                "scale_anomalies_flagged_count": int(forward_books_audit["scale_anomalies_flagged_count"]),
                "skipped_secret_or_script_files": 0,
                "active_equity_usd": "0.00",
                "active_pnl_usd": "0.00",
                "active_open_positions_count": 0,
                "active_books_with_equity": 0,
                "active_books_with_pnl": 0,
                "all_valid_equity_usd": "0.00",
                "all_valid_pnl_usd": "0.00",
                "all_valid_open_positions_count": 0,
                "degraded_clean_ci": True,
            },
            "bucket_counts": bucket_counts,
            "buckets": buckets,
            "summary_bullets": bullets,
            "book_cards": [],
            "forward_books_audit": forward_books_audit,
        }

    resolved_root = paper_dir.resolve()
    if _is_inside_forbidden_state(resolved_root):
        raise PermissionError("Resolved state path enters state/mainnet or state/testnet — refused fail-closed")

    global_halt_present = (resolved_root / "GLOBAL_HALT").exists()
    skipped_secret_files = 0
    cards: List[PaperBookCard] = []
    seen_names: Set[str] = set()

    for entry in sorted(resolved_root.iterdir(), key=lambda p: p.name.lower()):
        if entry.is_symlink():
            skipped_secret_files += 1
            continue
        name = entry.name
        low = name.lower()
        if low.startswith(".") or low.startswith("_"):
            if ".env" in low or any(m in low for m in _FORBIDDEN_NAME_MARKERS):
                skipped_secret_files += 1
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
            for child in entry.iterdir():
                if child.is_symlink():
                    skipped_secret_files += 1
                elif child.is_file() and _is_forbidden_telemetry_file(child):
                    if child.name.lower() not in ("enabled", "halt", "flatten"):
                        skipped_secret_files += 1
            halted = (entry / "HALT").exists() or global_halt_present
            book_name = redact_viewer_text(name)
            if not book_name or book_name in seen_names:
                continue
            seen_names.add(book_name)
            cards.append(
                _audit_single_book(
                    book_name,
                    entry,
                    now_dt=now_dt,
                    active_max_age_minutes=active_limit,
                    paused_max_age_minutes=paused_limit,
                    halted=halted,
                )
            )
        elif entry.is_file():
            if _is_forbidden_telemetry_file(entry):
                skipped_secret_files += 1
                continue
            book_name = redact_viewer_text(entry.stem)
            if not book_name or book_name in seen_names:
                continue
            seen_names.add(book_name)
            cards.append(
                _audit_single_book(
                    book_name,
                    entry,
                    now_dt=now_dt,
                    active_max_age_minutes=active_limit,
                    paused_max_age_minutes=paused_limit,
                    halted=global_halt_present,
                )
            )

    cards.sort(key=lambda c: (_BUCKET_SORT_RANK.get(c.bucket, 99), c.book_name.lower()))

    active_equity = _ZERO
    active_pnl = _ZERO
    active_positions = 0
    active_books_with_eq = 0
    active_books_with_pnl = 0

    all_valid_equity = _ZERO
    all_valid_pnl = _ZERO
    all_valid_positions = 0

    corrupt_books: List[str] = []
    uninitialized_books: List[str] = []
    stale_continuous_books: List[str] = []
    halted_books: List[str] = []

    for card in cards:
        bucket_counts[card.bucket] = bucket_counts.get(card.bucket, 0) + 1
        buckets[card.bucket].append(card.book_name)

        if card.halted:
            halted_books.append(card.book_name)
        if card.is_corrupt:
            corrupt_books.append(card.book_name)
        elif card.is_uninitialized:
            uninitialized_books.append(card.book_name)

        if card.bucket == BUCKET_PAUSED_OR_SCHEDULED and card.expected_cadence == CADENCE_CONTINUOUS_15M:
            stale_continuous_books.append(card.book_name)

        if card.bucket == BUCKET_ACTIVE_LIVE_TICKING:
            if card.equity_usd is not None:
                active_equity += Decimal(card.equity_usd)
                active_books_with_eq += 1
            if card.pnl_usd is not None:
                active_pnl += Decimal(card.pnl_usd)
                active_books_with_pnl += 1
            active_positions += card.open_positions_count

        if not card.is_corrupt and not card.is_uninitialized:
            if card.equity_usd is not None:
                all_valid_equity += Decimal(card.equity_usd)
            if card.pnl_usd is not None:
                all_valid_pnl += Decimal(card.pnl_usd)
            all_valid_positions += card.open_positions_count

    corrupt_books.sort()
    uninitialized_books.sort()
    stale_continuous_books.sort()
    halted_books.sort()

    verdict, headline, bullets = _compute_fleet_health_and_bullets(
        state_dir_exists=True,
        cards=cards,
        bucket_counts=bucket_counts,
        corrupt_books=corrupt_books,
        uninitialized_books=uninitialized_books,
        stale_continuous_books=stale_continuous_books,
        halted_books=halted_books,
        global_halt_present=global_halt_present,
        active_equity=active_equity,
        active_pnl=active_pnl,
        active_positions=active_positions,
        active_books_with_equity=active_books_with_eq,
        active_max_age_minutes=active_limit,
        paused_max_age_minutes=paused_limit,
    )

    card_scale_anomalies = sum(1 for c in cards if c.scale_anomaly_flagged)
    total_scale_anomalies = card_scale_anomalies + int(forward_books_audit["scale_anomalies_flagged_count"])

    return {
        "as_of_utc": _iso_utc(now_dt),
        "now_ms": int(now_dt.timestamp() * 1000),
        "state_dir_exists": True,
        "degraded_clean_ci": False,
        "global_halt_present": global_halt_present,
        "active_fleet_health": verdict,
        "active_fleet_health_headline": headline,
        "thresholds": {
            "active_max_age_minutes": _decimal_str(active_limit, places=_Q2),
            "paused_max_age_minutes": _decimal_str(paused_limit, places=_Q2),
            "max_future_skew_minutes": _decimal_str(MAX_FUTURE_SKEW_MINUTES, places=_Q2),
            "scale_anomaly_jump_pct": _decimal_str(DEFAULT_SCALE_ANOMALY_JUMP_PCT, places=_Q2),
        },
        "summary": {
            "total_books_discovered": len(cards),
            "active_live_ticking_count": bucket_counts[BUCKET_ACTIVE_LIVE_TICKING],
            "paused_or_scheduled_count": bucket_counts[BUCKET_PAUSED_OR_SCHEDULED],
            "historical_archive_count": bucket_counts[BUCKET_HISTORICAL_ARCHIVE],
            "uninitialized_or_corrupt_count": bucket_counts[BUCKET_UNINITIALIZED_OR_CORRUPT],
            "uninitialized_empty_count": len(uninitialized_books),
            "corrupt_books_count": len(corrupt_books),
            "halted_books_count": len(halted_books),
            "stale_continuous_active_count": len(stale_continuous_books),
            "stale_continuous_active_books": stale_continuous_books,
            "scale_anomalies_flagged_count": total_scale_anomalies,
            "skipped_secret_or_script_files": skipped_secret_files,
            "active_equity_usd": _decimal_str(active_equity, places=_Q2),
            "active_pnl_usd": _decimal_str(active_pnl, places=_Q2),
            "active_open_positions_count": active_positions,
            "active_books_with_equity": active_books_with_eq,
            "active_books_with_pnl": active_books_with_pnl,
            "all_valid_equity_usd": _decimal_str(all_valid_equity, places=_Q2),
            "all_valid_pnl_usd": _decimal_str(all_valid_pnl, places=_Q2),
            "all_valid_open_positions_count": all_valid_positions,
            "degraded_clean_ci": False,
        },
        "bucket_counts": bucket_counts,
        "buckets": buckets,
        "summary_bullets": bullets,
        "book_cards": [card.to_dict() for card in cards],
        "forward_books_audit": forward_books_audit,
    }


def build_paper_book_health_snapshot(
    state_dir: Optional[Path | str] = None,
    now_utc: Optional[datetime | str | int | float | Decimal] = None,
    *,
    active_max_age_minutes: Decimal | int | str = DEFAULT_ACTIVE_MAX_AGE_MINUTES,
    paused_max_age_minutes: Decimal | int | str = DEFAULT_PAUSED_MAX_AGE_MINUTES,
    live: bool = False,
) -> Dict[str, Any]:
    """Build the canonical viewer-safe, SHA-256-sealed Paper Book Health Audit snapshot.

    Schema: ``"apex.paper_book_health_audit.v1"`` ready for Control Center ``v21.14.0``.
    """
    if live is not False:
        raise PermissionError(
            "PAPER_SHADOW_ONLY: build_paper_book_health_snapshot is strictly read-only and offline"
        )

    audit = audit_paper_books(
        state_dir=state_dir,
        now_utc=now_utc,
        active_max_age_minutes=active_max_age_minutes,
        paused_max_age_minutes=paused_max_age_minutes,
    )

    payload: Dict[str, Any] = {
        "schema": SCHEMA,
        "target_control_center_version": TARGET_CONTROL_CENTER_VERSION,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "read_only": True,
        "viewer_safe": True,
        "as_of_utc": audit["as_of_utc"],
        "generated_at_utc": audit["as_of_utc"],
        "now_ms": audit["now_ms"],
        "state_dir_exists": audit["state_dir_exists"],
        "degraded_clean_ci": audit["degraded_clean_ci"],
        "global_halt_present": audit["global_halt_present"],
        "active_fleet_health": audit["active_fleet_health"],
        "active_fleet_health_headline": audit["active_fleet_health_headline"],
        "thresholds": audit["thresholds"],
        "summary": audit["summary"],
        "bucket_counts": audit["bucket_counts"],
        "buckets": audit["buckets"],
        "summary_bullets": audit["summary_bullets"],
        "book_cards": audit["book_cards"],
        "forward_books_audit": audit["forward_books_audit"],
    }

    _assert_viewer_safe_payload(payload)
    digest = compute_snapshot_sha256(payload)
    payload["integrity_sha256"] = digest
    payload["snapshot_sha256"] = digest
    # Final RFC-8259 ASCII JSON verification
    _ = canonical_json(payload)
    return payload


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.paper_book_health_auditor",
        description="APEX Wave 33-I Plain-English Live Paper-Book & Runner Health Auditor (strictly read-only).",
    )
    parser.add_argument("--state-dir", type=Path, default=None, help="Path to state/paper directory.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print full canonical JSON snapshot.")
    args = parser.parse_args(argv)

    snap = build_paper_book_health_snapshot(state_dir=args.state_dir)
    if args.as_json:
        print(json.dumps(snap, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False))
    else:
        s = snap["summary"]
        bc = snap["bucket_counts"]
        print(f"APEX Paper-Book Health Auditor ({snap['schema']})")
        print(f"  fleet_health     : {snap['active_fleet_health']}")
        print(f"  integrity_sha256 : {snap['integrity_sha256']}")
        print(
            f"  buckets          : active={bc[BUCKET_ACTIVE_LIVE_TICKING]}, "
            f"paused/scheduled={bc[BUCKET_PAUSED_OR_SCHEDULED]}, "
            f"historical={bc[BUCKET_HISTORICAL_ARCHIVE]}, "
            f"uninit/corrupt={bc[BUCKET_UNINITIALIZED_OR_CORRUPT]} "
            f"(empty={s['uninitialized_empty_count']}, corrupt={s['corrupt_books_count']})"
        )
        print(
            f"  active_totals    : equity=${s['active_equity_usd']} pnl=${s['active_pnl_usd']} "
            f"open_positions={s['active_open_positions_count']}"
        )
        for bullet in snap["summary_bullets"]:
            print(f"  * {bullet}")
    return 0


__all__ = [
    "ALL_BUCKETS",
    "ALL_FLEET_HEALTH_STATES",
    "BUCKET_ACTIVE_LIVE_TICKING",
    "BUCKET_HISTORICAL_ARCHIVE",
    "BUCKET_PAUSED_OR_SCHEDULED",
    "BUCKET_UNINITIALIZED_OR_CORRUPT",
    "BookProfile",
    "CADENCE_AUDIT_SNAPSHOT",
    "CADENCE_CONTINUOUS_15M",
    "CADENCE_CUSTOM",
    "CADENCE_HISTORICAL_STUDY",
    "CADENCE_SCHEDULED_DAILY_WEEKLY",
    "DEFAULT_ACTIVE_MAX_AGE_MINUTES",
    "DEFAULT_ADVERSE_DEPEG_DROP_PCT",
    "DEFAULT_PAUSED_MAX_AGE_MINUTES",
    "DEFAULT_SCALE_ANOMALY_JUMP_PCT",
    "EXECUTION_MODE",
    "FLEET_HEALTH_CORRUPT_BOOK_DETECTED",
    "FLEET_HEALTH_HEALTHY_LIVE",
    "FLEET_HEALTH_OFFLINE_NO_BOOKS",
    "FLEET_HEALTH_WARNING_STALE_ACTIVE",
    "FRESH_FADE_DEFINED_FROM_UTC",
    "KNOWN_PAPER_BOOK_CATALOG",
    "LIVE_ORDER_CAPABLE",
    "MAX_FUTURE_SKEW_MINUTES",
    "PAPER_SHADOW_ONLY",
    "PaperBookCard",
    "SCHEMA",
    "TARGET_CONTROL_CENTER_VERSION",
    "audit_forward_books",
    "audit_paper_books",
    "build_paper_book_health_snapshot",
    "canonical_json",
    "classify_paper_book_bucket",
    "compute_snapshot_sha256",
    "describe_paper_book",
    "detect_daily_return_scale_anomalies",
    "main",
    "redact_viewer_text",
    "sanitize_viewer_payload",
    "verify_snapshot_integrity",
]


if __name__ == "__main__":
    raise SystemExit(main())
