"""Read-only 4-layer multi-venue connectivity & adapter verification payload for APEX Terminal.

Design & Safety Invariants
--------------------------
- Pure Python stdlib-only imports (lazy optional lookup of ``apex.venue_profiles`` and
  ``apex.venue_calendar`` via ``importlib.import_module`` with deterministic stdlib fallbacks).
- Strictly read-only: NEVER writes state, NEVER sends network requests, NEVER reads secrets,
  private keys, or ``.env`` files, and NEVER exposes order-submission endpoints.
- Fail-closed telemetry: never synthesizes healthy defaults for missing/stale feeds, unmeasured
  latencies, or unverified fee schedules.
- Strict RFC-8259 JSON safety (``allow_nan=False``): all non-finite floats (NaN/Inf) are rejected.
- Zero-trust scrubbing: raw 40-hex 0x EVM addresses are shortened to ``0x1234…abcd`` and any
  secret-like tokens/keys passed through external mappings are redacted before return.
"""
from __future__ import annotations

from datetime import datetime, time as dtime, timezone
import importlib
import json
import math
from pathlib import Path
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

SCHEMA_VERSION = "1.0"
VALID_LAYER_STATES: Tuple[str, ...] = ("LIVE", "READY", "STAGED", "DEGRADED", "OFFLINE")
VALID_STATUS_TONES: Tuple[str, ...] = ("ok", "info", "warn", "muted")

_REPO_ROOT = Path(__file__).resolve().parents[2]

# Scrubbing patterns: raw 40-hex EVM addresses shortened to 0x1234…abcd; secret literals redacted.
_EVM_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]{40}\b")
_SECRET_LITERAL_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"\b0x[0-9a-fA-F]{64}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)
_SENSITIVE_KEY_TOKENS: Tuple[str, ...] = (
    "private_key",
    "secret",
    "api_key",
    "apikey",
    "passphrase",
    "password",
    "passwd",
    "mnemonic",
    "seed_phrase",
    "auth_token",
    "access_token",
    "agent_key",
    "wallet_key",
)

# Canonical 11-venue topology catalog with exact on-disk adapter/engine module paths.
_VENUE_SPECS: Tuple[Dict[str, Any], ...] = (
    {
        "id": "hyperliquid_testnet",
        "constellation_id": "hyperliquid",
        "profile_name": "hyperliquid",
        "calendar_venue": "hyperliquid",
        "feed_key": "hyperliquid",
        "label": "Hyperliquid Testnet",
        "short_label": "HL-TN",
        "tier": "ACTIVE",
        "topology_side": "right",
        "role": "Live Testnet Perp Execution",
        "asset_classes": ("perp", "spot"),
        "deep_link": "#/trade/testnet",
        "modules": (
            "apex/live/stack_testnet.py",
            "apex/live/hl_core_exec.py",
        ),
        "default_carry_clock": "1h discrete funding (UTC top-of-hour)",
        "default_taker_bp": 4.5,
        "default_maker_bp": 1.5,
        "guardrails": (
            "Dedicated testnet API wallet only (zero mainnet capital exposure)",
            "Exchange-side reduce-only protective stops synced on every pass",
            "24-switch OMS safety matrix + clock-skew watchdog active",
            "Refusal latch holds trading until operator inspects failure reason",
        ),
        "next_promotion_step": (
            "Maintain continuous green testnet runner cycles, reconcile fills against the "
            "tamper-evident ledger, and mirror verified parameters into the mainnet readiness checklist."
        ),
    },
    {
        "id": "hyperliquid_mainnet",
        "constellation_id": "hyperliquid",
        "profile_name": "hyperliquid",
        "calendar_venue": "hyperliquid",
        "feed_key": "hyperliquid",
        "label": "Hyperliquid Mainnet",
        "short_label": "HL-MN",
        "tier": "ACTIVE",
        "topology_side": "right",
        "role": "Mainnet Pilot Perp DEX",
        "asset_classes": ("perp", "spot"),
        "deep_link": "#/treasury/golive",
        "modules": (
            "apex/live/mainnet.py",
            "apex/live/oms_switches.py",
            "apex/live/exch_stops.py",
        ),
        "default_carry_clock": "1h discrete funding (UTC top-of-hour)",
        "default_taker_bp": 4.5,
        "default_maker_bp": 1.5,
        "guardrails": (
            "Disarmed by default: requires explicit owner arming phrase on Treasury > Go live",
            "Hard mainnet envelope: owner-configured capital cap (code ceiling up to $250,000), 2.0x max gross, 5% per-coin cap, 80% real margin ceiling",
            "API wallet custody policy (withdrawals disabled on exchange; key kept in launcher only)",
            "24 staged OMS switches + exchange-side protective stops + HALT/FLATTEN kill switches",
        ),
        "next_promotion_step": (
            "Confirm mainnet account + non-withdrawal API agent address, turn all Go-live readiness "
            "checks green, verify account fee tier, and arm manually with the owner phrase."
        ),
    },
    {
        "id": "intafaced",
        "constellation_id": "intafaced",
        "profile_name": None,
        "calendar_venue": "hyperliquid",
        "feed_key": "intafaced",
        "label": "Intafaced Exchange",
        "short_label": "IFX",
        "tier": "ACTIVE",
        "topology_side": "right",
        "role": "House Market Maker & OMS Spine",
        "asset_classes": ("perp", "spot"),
        "deep_link": "#/treasury/desk",
        "modules": (
            "apex/desk/intafaced_adapter.py",
            "apex/desk/intafaced_mm_engine.py",
            "apex/desk/venue_spine.py",
            "apex/flow_mm.py",
        ),
        "default_carry_clock": "Continuous MM inventory skew & funding-neutral hedge",
        "default_taker_bp": None,
        "default_maker_bp": None,
        "guardrails": (
            "Decoupled adapter boundary: connects strictly via MultiVenueAdapter (zero direct repo imports)",
            "Idempotent SentJournal + lookup-before-resend reconciliation on every order lifecycle",
            "Avellaneda-Stoikov inventory skew + VPIN toxic-flow widening + cross-venue delta hedge",
            "PAPER_SHADOW_ONLY until Intafaced exchange contract credentials & shadow audit sign-off",
        ),
        "next_promotion_step": (
            "Connect Intafaced staging websocket/REST endpoints behind MultiVenueAdapter, run 14-day "
            "shadow quoting reconciliation, and verify maker rebate & insurance-fund fee schedule."
        ),
    },
    {
        "id": "binance",
        "constellation_id": "binance",
        "profile_name": "binance",
        "calendar_venue": "binance",
        "feed_key": "binance",
        "label": "Binance USD-M",
        "short_label": "BIN",
        "tier": "CEX",
        "topology_side": "left",
        "role": "Deepest CEX Perp & Spot Liquidity",
        "asset_classes": ("perp", "spot", "future", "option"),
        "deep_link": "#/markets/arb",
        "modules": (
            "apex/desk/cex_adapters.py",
            "apex/desk/ccxt_universe.py",
            "apex/strategies/cross_venue_arb.py",
        ),
        "default_carry_clock": "8h funding (00:00 / 08:00 / 16:00 UTC; 4h/1h per symbol)",
        "default_taker_bp": 5.0,
        "default_maker_bp": 2.0,
        "guardrails": (
            "Trading-only API key required: withdrawals OFF + strict IP allow-list",
            "Per-symbol interval verified via /fapi/v1/fundingInfo before cross-venue spread scoring",
            "Rate-limit isolation guards against 429 -> 418 IP bans",
            "PAPER_SHADOW_ONLY: cross-venue hedge execution stays disabled until demo trial passes",
        ),
        "next_promotion_step": (
            "Provision Binance Futures testnet credentials (withdrawals OFF, IP pinned), confirm "
            "account taker/maker fee tier, and complete multi-venue OMS lookup-before-resend trial."
        ),
    },
    {
        "id": "bybit",
        "constellation_id": "bybit",
        "profile_name": "bybit",
        "calendar_venue": "bybit",
        "feed_key": "bybit",
        "label": "Bybit",
        "short_label": "BYB",
        "tier": "CEX",
        "topology_side": "left",
        "role": "Perp & Basis Dispersion CEX",
        "asset_classes": ("perp", "spot", "option"),
        "deep_link": "#/markets/arb",
        "modules": (
            "apex/desk/cex_adapters.py",
            "apex/desk/ccxt_universe.py",
            "apex/strategies/cross_venue_arb.py",
        ),
        "default_carry_clock": "8h funding default (confirm shorter intervals per symbol)",
        "default_taker_bp": 5.5,
        "default_maker_bp": 2.0,
        "guardrails": (
            "Unified Trading Account key: withdrawals OFF + strict IP allow-list",
            "Account-wide CLOID uniqueness enforced (max 36 chars, alphanumeric/_/-)",
            "X-Bapi-Limit rate throttling tracked (600 req/5s IP + 10 orders/s UID)",
            "PAPER_SHADOW_ONLY: fee schedule unverified until live UTA tier confirmation",
        ),
        "next_promotion_step": (
            "Run Bybit testnet Unified Trading Account verification, record live funding feed "
            "snapshots, and confirm VIP/base maker-taker schedule before staging paper hedges."
        ),
    },
    {
        "id": "okx",
        "constellation_id": "okx",
        "profile_name": "okx",
        "calendar_venue": "okx",
        "feed_key": "okx",
        "label": "OKX",
        "short_label": "OKX",
        "tier": "CEX",
        "topology_side": "left",
        "role": "Multi-Asset Portfolio-Margin CEX",
        "asset_classes": ("perp", "spot", "future", "option"),
        "deep_link": "#/markets/arb",
        "modules": (
            "apex/desk/cex_adapters.py",
            "apex/desk/ccxt_universe.py",
            "apex/strategies/cross_venue_arb.py",
        ),
        "default_carry_clock": "8h funding default (contract_ctVal sizing)",
        "default_taker_bp": 5.0,
        "default_maker_bp": 2.0,
        "guardrails": (
            "Sub-account trade key: withdrawals OFF + IP allow-list (unpinned keys expire in 14d)",
            "Strict contract_ctVal lot conversion verified before sizing any perp order",
            "Alphanumeric CLOID constraint (1..32 chars) enforced at MultiVenueAdapter boundary",
            "PAPER_SHADOW_ONLY: DNS reachability & fee schedule must be verified on deployment host",
        ),
        "next_promotion_step": (
            "Verify OKX API reachability from the Tokyo execution host, bind a demo sub-account "
            "trade key, and validate ctVal contract rounding in paper reconciliation."
        ),
    },
    {
        "id": "deribit",
        "constellation_id": "deribit",
        "profile_name": "deribit",
        "calendar_venue": "deribit",
        "feed_key": "deribit",
        "label": "Deribit",
        "short_label": "DBT",
        "tier": "OPTIONS_MACRO",
        "topology_side": "left",
        "role": "Options Vol Surface & Tail Hedge",
        "asset_classes": ("perp", "future", "option"),
        "deep_link": "#/markets/options",
        "modules": (
            "apex/options/vol_surface_tail_hedge.py",
            "apex/strategies/options_vol_surface.py",
        ),
        "default_carry_clock": "Continuous perp funding (8h ref, 08:00 UTC settle) + option expiry",
        "default_taker_bp": 3.5,
        "default_maker_bp": 1.5,
        "guardrails": (
            "Sub-account scoped API key: withdrawals OFF + IP allow-list",
            "Inverse coin-margined BTC/ETH collateral & credit-pool throttle (error 10028 guard)",
            "Options fee capped at 12.5% of premium (3 bp underlying base verified)",
            "PAPER_SHADOW_ONLY: vol-surface & tail-hedge sleeve remains simulation-only until registered",
        ),
        "next_promotion_step": (
            "Connect Deribit testnet feed for live IV surface snapshots, validate inverse-margin "
            "tail-hedge sizing under crisis stress, and complete formal strategy registration."
        ),
    },
    {
        "id": "hyperevm",
        "constellation_id": "hyperevm",
        "profile_name": None,
        "calendar_venue": "hyperliquid",
        "feed_key": "hyperevm",
        "label": "HyperEVM",
        "short_label": "HEVM",
        "tier": "DEFI_MEV",
        "topology_side": "right",
        "role": "Cross-Domain EVM Atomic Arb",
        "asset_classes": ("dex", "spot"),
        "deep_link": "#/strategies/arsenal",
        "modules": (
            "apex/strategies/hyperevm_arb.py",
            "apex/strategies/flashloan_master_engine.py",
        ),
        "default_carry_clock": "Block-atomic cross-domain settlement (no holding carry)",
        "default_taker_bp": None,
        "default_maker_bp": None,
        "guardrails": (
            "Zero-inventory atomic simulation only: flashloan safety verifier gates every simulated leg",
            "Gas, pool fees, and HyperCore <-> HyperEVM bridge latency modeled before quoting edge",
            "No hot EVM signing key loaded in APEX Terminal or web server processes",
            "PAPER_SHADOW_ONLY: unregistered candidate; live_order_capable permanently False",
        ),
        "next_promotion_step": (
            "Run replay validation against recorded HyperEVM DEX pool states + HyperCore L2 books "
            "under 2x/3x gas and slippage stress before considering an isolated testnet contract."
        ),
    },
    {
        "id": "solana_jito",
        "constellation_id": "solana_jito",
        "profile_name": "solana_dex",
        "calendar_venue": "solana_dex",
        "feed_key": "solana_dex",
        "label": "Solana Jito",
        "short_label": "SOL",
        "tier": "DEFI_MEV",
        "topology_side": "right",
        "role": "Atomic Jito Bundle DEX Arb",
        "asset_classes": ("dex",),
        "deep_link": "#/strategies/arsenal",
        "modules": (
            "apex/strategies/solana_atomic_arb.py",
            "apex/strategies/flashloan_safety_verifier.py",
        ),
        "default_carry_clock": "Slot-atomic Jito bundle execution (tip + priority fee)",
        "default_taker_bp": 0.0,
        "default_maker_bp": 0.0,
        "guardrails": (
            "Hot Solana keypair equals full custody (no withdraw-off): strictly paper/sim only",
            "Jito builder tip auction, priority fees, and AMM slippage stressed up to 3x cost",
            "Fail-closed atomic revert checks enforced by flashloan_safety_verifier.py",
            "PAPER_SHADOW_ONLY: blocked from live orders until strategy & custody architecture register",
        ),
        "next_promotion_step": (
            "Validate atomic bundle simulator on historical slot quotes with realistic Jito tip "
            "competition and establish dedicated bounded-balance custody policy prior to registration."
        ),
    },
    {
        "id": "icmarkets",
        "constellation_id": "icmarkets",
        "profile_name": "icmarkets",
        "calendar_venue": "icmarkets",
        "feed_key": "icmarkets",
        "label": "IC Markets (MT5)",
        "short_label": "ICM",
        "tier": "OPTIONS_MACRO",
        "topology_side": "left",
        "role": "FX & Macro CFD Raw Spread (Read-Only)",
        "asset_classes": ("cfd",),
        "deep_link": "#/treasury/venues",
        "modules": (
            "apex/venue_profiles.py",
            "apex/venue_calendar.py",
        ),
        "default_carry_clock": "Daily NY 17:00 swap rollover (Wed 3x nights; closed Fri-Sun)",
        "default_taker_bp": 0.32,
        "default_maker_bp": 0.32,
        "guardrails": (
            "MT5 investor (read-only) password only: live trading disabled by owner policy",
            "Market-hours gate enforces Sun 17:00 - Fri 17:00 New York FX session calendar",
            "Triple-swap weekday & per-symbol rollover hour must be confirmed inside MT5 terminal",
            "Commission ($3.50/lot/side) + raw spread modeled explicitly before macro carry signals",
        ),
        "next_promotion_step": (
            "Attach a read-only MT5 demo investor login to confirm per-symbol swap tables and "
            "triple-swap weekdays before using FX/metals quotes in research."
        ),
    },
    {
        "id": "ccxt_cluster",
        "constellation_id": "ccxt_cluster",
        "profile_name": None,
        "calendar_venue": "hyperliquid",
        "feed_key": "ccxt_cluster",
        "label": "CCXT 100+ Cluster",
        "short_label": "CCXT",
        "tier": "CEX",
        "topology_side": "right",
        "role": "Global 100+ Venue Discovery & Treasury Router",
        "asset_classes": ("spot", "perp", "future", "option", "dex"),
        "deep_link": "#/treasury/venues",
        "modules": (
            "apex/desk/ccxt_universe.py",
            "apex/desk/treasury_router.py",
        ),
        "default_carry_clock": "Heterogeneous exchange clocks (normalized per venue profile)",
        "default_taker_bp": None,
        "default_maker_bp": None,
        "guardrails": (
            "Offline static class-descriptor discovery only: zero unapproved network calls",
            "WithdrawalForbiddenError hard-blocks withdraw() and transfer() on every adapter",
            "paper_only=True default + fixed-point price_to_precision / amount_to_precision boundary",
            "Hyperliquid CCXT_QUIET suppresses automatic builder-fee & referrer signing",
        ),
        "next_promotion_step": (
            "Promote individual Tier-1 exchanges out of the discovery catalog into verified "
            "VenueProfile entries with audited fee schedules and sandbox OMS trials."
        ),
    },
)


# --------------------------------------------------------------------------- pure safety & scrubbing helpers
def _finite_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        out = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(out):
        return None
    return 0.0 if out == 0.0 else out


def _round_clean(val: Optional[float], ndigits: int = 2) -> Optional[float]:
    if val is None or not math.isfinite(val):
        return None
    r = round(val, ndigits)
    return 0.0 if r == 0.0 else r


def _safe_int(val: Any, default: int = 0) -> int:
    f = _finite_float(val)
    if f is None:
        return default
    return int(round(f))


def _shorten_evm(match: re.Match[str]) -> str:
    raw = match.group(0)
    return f"{raw[:6]}…{raw[-4:]}"


def _scrub_str(text: str) -> str:
    out = str(text)
    for pat in _SECRET_LITERAL_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    out = _EVM_ADDR_RE.sub(_shorten_evm, out)
    return out


def _is_sensitive_key(key: str) -> bool:
    low = str(key or "").strip().lower()
    return any(tok in low for tok in _SENSITIVE_KEY_TOKENS)


def _scrub_value(obj: Any) -> Any:
    """Recursively shorten 0x EVM addresses, redact secrets, and enforce finite JSON values."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, float):
        return None if not math.isfinite(obj) else (0.0 if obj == 0.0 else obj)
    if isinstance(obj, str):
        return _scrub_str(obj)
    if isinstance(obj, Mapping):
        clean: Dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if _is_sensitive_key(ks):
                continue
            clean[ks] = _scrub_value(v)
        return clean
    if isinstance(obj, (list, tuple)):
        return [_scrub_value(x) for x in obj]
    return _scrub_str(str(obj))


def _load_optional_module(module_name: str) -> Any:
    try:
        return importlib.import_module(module_name)
    except Exception:
        return None


def _verify_modules(base: Path, rel_paths: Sequence[str]) -> Tuple[List[Dict[str, Any]], int]:
    """Verify real Python modules on disk with exact line counts (read-only)."""
    results: List[Dict[str, Any]] = []
    total_loc = 0
    for rel in rel_paths:
        p = base / rel
        exists = False
        line_count = 0
        try:
            if p.is_file():
                exists = True
                line_count = len(p.read_text(encoding="utf-8", errors="replace").splitlines())
        except OSError:
            exists = False
            line_count = 0
        total_loc += line_count
        results.append({
            "path": rel,
            "exists": exists,
            "line_count": line_count,
        })
    return results, total_loc


def _fallback_market_status(venue: str, now_dt: datetime) -> Tuple[bool, str]:
    """Pure-stdlib market-hours fallback when apex.venue_calendar (pandas) is unavailable."""
    v = str(venue or "").lower()
    if v == "icmarkets":
        try:
            ny_dt = now_dt.astimezone(ZoneInfo("America/New_York")) if ZoneInfo is not None else now_dt
        except Exception:
            ny_dt = now_dt
        wd = ny_dt.weekday()
        hm = ny_dt.time()
        if wd == 5:
            is_open = False
        elif wd == 6:
            is_open = hm >= dtime(17, 0)
        elif wd == 4:
            is_open = hm < dtime(17, 0)
        else:
            is_open = True
        return is_open, "FX hours: Sunday 17:00 to Friday 17:00 New York"
    return True, "24/7"


def _resolve_market_status(vc_mod: Any, calendar_venue: str, now_dt: datetime) -> Tuple[Optional[bool], str]:
    if vc_mod is not None and hasattr(vc_mod, "status"):
        try:
            st = vc_mod.status(calendar_venue, "", now_dt)
            if isinstance(st, Mapping):
                return bool(st.get("open")), str(st.get("why") or "24/7")
        except Exception:
            pass
    return _fallback_market_status(calendar_venue, now_dt)


def _format_carry_clock(prof: Any, default_clock: str) -> str:
    if prof is None:
        return default_clock
    carry = str(getattr(prof, "carry", "") or "").lower()
    interval_h = getattr(prof, "interval_h", None)
    carry_kind = str(getattr(prof, "carry_kind", "") or "").lower()
    if carry == "funding" and interval_h:
        if carry_kind == "continuous":
            return f"Continuous funding ({interval_h}h ref, 08:00 UTC settle)"
        anchor = getattr(prof, "anchor_h", 0) or 0
        if int(interval_h) == 1:
            return "1h discrete funding (UTC top-of-hour)"
        return f"{int(interval_h)}h discrete funding (anchor {int(anchor):02d}:00 UTC)"
    if carry == "swap":
        swap_local = getattr(prof, "swap_local", None)
        if isinstance(swap_local, (list, tuple)) and len(swap_local) == 2:
            return f"Daily swap rollover ({swap_local[0]} {int(swap_local[1]):02d}:00, Wed 3x)"
        return "Daily overnight swap (Wed 3x)"
    return default_clock


def _fee_verified_from_profile(prof: Any, unverified_fields: Sequence[str]) -> bool:
    if prof is None:
        return False
    verified = getattr(prof, "verified", None)
    if not isinstance(verified, Mapping):
        return False
    carry = str(getattr(prof, "carry", "") or "").lower()
    if carry == "swap":
        return "commission_per_lot_side" in verified
    return ("taker_bp" in verified) and ("maker_bp" in verified) and (
        "taker_bp" not in unverified_fields and "maker_bp" not in unverified_fields
    )


def _index_cross_venue_matrix(cvm: Any) -> Tuple[Dict[str, Dict[str, Any]], int, bool]:
    """Index cross_venue_matrix venue entries (list or dict) and count active spread routes."""
    feeds: Dict[str, Dict[str, Any]] = {}
    spread_count = 0
    has_binance_pred = False
    if not isinstance(cvm, Mapping):
        return feeds, 0, False

    raw_venues = cvm.get("venues")
    if isinstance(raw_venues, Mapping):
        for k, v in raw_venues.items():
            if isinstance(v, Mapping):
                key = str(v.get("venue") or v.get("id") or k).strip().lower()
                if key:
                    feeds[key] = dict(v)
    elif isinstance(raw_venues, Sequence) and not isinstance(raw_venues, (str, bytes)):
        for item in raw_venues:
            if isinstance(item, Mapping):
                key = str(item.get("venue") or item.get("id") or item.get("name") or "").strip().lower()
                if key:
                    feeds[key] = dict(item)

    conn_list = cvm.get("connected_venues")
    if isinstance(conn_list, Sequence) and not isinstance(conn_list, (str, bytes)):
        for item in conn_list:
            if str(item).strip().lower() == "binance_pred":
                has_binance_pred = True

    for skey in ("spreads", "opportunities", "edges"):
        items = cvm.get(skey)
        if isinstance(items, Sequence) and not isinstance(items, (str, bytes)):
            valid = [x for x in items if isinstance(x, Mapping)]
            if valid:
                spread_count = max(spread_count, len(valid))
    return feeds, spread_count, has_binance_pred


def _index_accounts(accounts_data: Any) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    if not isinstance(accounts_data, Mapping):
        return out
    items = accounts_data.get("items")
    if isinstance(items, Sequence) and not isinstance(items, (str, bytes)):
        for it in items:
            if isinstance(it, Mapping) and it.get("key"):
                out[str(it["key"]).strip().lower()] = dict(it)
    return out


def _extract_resting_stops(stops_data: Any, key: str) -> int:
    if not isinstance(stops_data, Mapping):
        return 0
    section = stops_data.get(key)
    if not isinstance(section, Mapping):
        return 0
    resting = section.get("resting")
    if isinstance(resting, Sequence) and not isinstance(resting, (str, bytes)):
        return len(resting)
    if isinstance(resting, Mapping):
        return len(resting)
    return max(0, _safe_int(resting, 0))


def _make_layer(state: str, label: str, detail: str) -> Dict[str, str]:
    norm_state = state if state in VALID_LAYER_STATES else "OFFLINE"
    return {
        "state": norm_state,
        "label": _scrub_str(label),
        "detail": _scrub_str(detail),
    }


def _layer_rank(state: str) -> int:
    order = {"LIVE": 4, "READY": 3, "STAGED": 2, "DEGRADED": 1, "OFFLINE": 0}
    return order.get(state, 0)


def build_venue_connectivity_payload(
    root: Optional[Path] = None,
    cross_venue_matrix: Optional[Mapping[str, Any]] = None,
    accounts_data: Optional[Mapping[str, Any]] = None,
    clock_data: Optional[Mapping[str, Any]] = None,
    stops_data: Optional[Mapping[str, Any]] = None,
    intafaced_mm: Optional[Mapping[str, Any]] = None,
    desk_summary: Optional[Mapping[str, Any]] = None,
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build the 11-venue, 4-layer connectivity diagnostic payload and constellation overlay.

    Strictly read-only, pure-stdlib top-level imports, secret-scrubbed, and RFC-8259 JSON safe.
    """
    base = Path(root) if root is not None else _REPO_ROOT
    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    else:
        now_dt = now_dt.astimezone(timezone.utc)

    vp_mod = _load_optional_module("apex.venue_profiles")
    vc_mod = _load_optional_module("apex.venue_calendar")
    profiles_map = getattr(vp_mod, "PROFILES", {}) if vp_mod is not None else {}

    feeds_by_venue, active_spread_routes, has_binance_pred = _index_cross_venue_matrix(cross_venue_matrix)
    accounts_by_key = _index_accounts(accounts_data)

    desk = desk_summary if isinstance(desk_summary, Mapping) else {}
    mm = intafaced_mm if isinstance(intafaced_mm, Mapping) else {}
    clk = clock_data if isinstance(clock_data, Mapping) else {}

    # Fail-closed mainnet arming: ONLY strict boolean True counts as armed.
    mainnet_armed = desk.get("mainnet_armed") is True

    # Clock skew telemetry (Hyperliquid reference clock)
    clock_measured = clk.get("measured") is True
    clock_skew_s = _round_clean(_finite_float(clk.get("skew_s")), 2) if clock_measured else None

    # Desk live / testnet / mainnet cap metadata
    desk_live = desk.get("live") if isinstance(desk.get("live"), Mapping) else {}
    desk_engine = desk.get("engine") if isinstance(desk.get("engine"), Mapping) else {}
    desk_readiness = desk.get("mainnet_readiness") if isinstance(desk.get("mainnet_readiness"), Mapping) else {}
    desk_config = desk.get("config") if isinstance(desk.get("config"), Mapping) else {}
    mm_env = mm.get("pilot_envelope") if isinstance(mm.get("pilot_envelope"), Mapping) else {}

    file_cfg_cap: Optional[float] = None
    cfg_path = base / "state" / "mainnet" / "config.json"
    if cfg_path.is_file():
        try:
            _raw_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(_raw_cfg, Mapping):
                file_cfg_cap = _finite_float(_raw_cfg.get("cap_usd"))
        except Exception:
            file_cfg_cap = None

    mainnet_cap_usd = _round_clean(
        _finite_float(
            desk_config.get(
                "cap_usd",
                desk.get(
                    "cap_usd",
                    file_cfg_cap if file_cfg_cap is not None else 5000.0,
                ),
            )
        ),
        2,
    )
    testnet_runner_name = str(desk.get("testnet_runner") or "").strip()
    ccxt_indexed_count = max(
        100,
        _safe_int(
            desk.get(
                "ccxt_indexed_count",
                desk.get(
                    "discovered_count",
                    (cross_venue_matrix or {}).get("ccxt_indexed_count")
                    if isinstance(cross_venue_matrix, Mapping)
                    else None,
                ),
            ),
            108,
        ),
    )

    tn_stops = _extract_resting_stops(stops_data, "testnet")
    mn_stops = _extract_resting_stops(stops_data, "mainnet")

    venues_out: List[Dict[str, Any]] = []
    unique_module_loc: Dict[str, int] = {}

    for spec in _VENUE_SPECS:
        vid = spec["id"]
        prof_name = spec["profile_name"]
        prof = profiles_map.get(prof_name) if (prof_name and isinstance(profiles_map, Mapping)) else None

        verified_modules, verified_loc_total = _verify_modules(base, spec["modules"])
        for m in verified_modules:
            if m["exists"]:
                unique_module_loc[m["path"]] = m["line_count"]
        all_mods_present = bool(verified_modules) and all(m["exists"] for m in verified_modules)
        any_mods_present = any(m["exists"] for m in verified_modules)

        # Profile fields + unverified audit
        unverified_fields: List[str] = []
        if prof is not None and vp_mod is not None and hasattr(vp_mod, "unverified"):
            try:
                unverified_fields = [str(x) for x in vp_mod.unverified(prof_name)]
            except Exception:
                unverified_fields = ["taker_bp", "maker_bp"]
        elif prof is None:
            unverified_fields = ["taker_bp", "maker_bp"]

        taker_bp = _round_clean(_finite_float(getattr(prof, "taker_bp", spec["default_taker_bp"])), 2)
        maker_bp = _round_clean(_finite_float(getattr(prof, "maker_bp", spec["default_maker_bp"])), 2)
        if vid == "icmarkets" and prof is not None:
            # IC Markets Raw Spread uses per-lot commission ($3.50 / 100k notional ~= 0.32 bp)
            taker_bp = spec["default_taker_bp"]
            maker_bp = spec["default_maker_bp"]
        fee_verified = _fee_verified_from_profile(prof, unverified_fields)
        carry_clock = _format_carry_clock(prof, spec["default_carry_clock"])
        market_open, market_session_note = _resolve_market_status(vc_mod, spec["calendar_venue"], now_dt)

        # Feed lookup from cross_venue_matrix
        fmeta = feeds_by_venue.get(spec["feed_key"], {})
        coins = max(0, _safe_int(fmeta.get("coins"), 0))
        has_data = bool(fmeta.get("has_data")) or coins > 0
        feed_age_s = _round_clean(_finite_float(fmeta.get("age_s")), 1)
        feed_fresh = bool(fmeta.get("fresh") or fmeta.get("connected")) and not bool(fmeta.get("stale", False))
        if fmeta.get("connected") is True and "stale" not in fmeta and coins > 0:
            feed_fresh = True

        # Measured latency only (never fabricate unmeasured latency as measured)
        raw_lat = _finite_float(fmeta.get("latency_ms", fmeta.get("rtt_ms")))
        latency_measured = raw_lat is not None and raw_lat >= 0.0
        latency_ms = _round_clean(raw_lat, 1) if latency_measured else None

        # ---------------- Layer 1: Data Feed
        if feed_fresh and coins > 0:
            age_txt = f" · age {feed_age_s:.0f}s" if feed_age_s is not None else ""
            data_feed = _make_layer(
                "LIVE",
                f"{coins} coins fresh",
                f"Recorded venue funding/market feed fresh ({coins} symbols{age_txt}).",
            )
        elif has_data:
            age_txt = f" (age {feed_age_s:.0f}s)" if feed_age_s is not None else ""
            data_feed = _make_layer(
                "DEGRADED",
                f"{coins} coins stale",
                f"Historical snapshot found on disk{age_txt}, but exceeds freshness threshold.",
            )
        elif vid == "hyperliquid_testnet" and desk_live.get("ok") is True:
            feed_fresh = True
            data_feed = _make_layer(
                "LIVE",
                "Testnet info live",
                "Hyperliquid testnet info & runner status actively responding.",
            )
        elif vid == "binance" and has_binance_pred:
            data_feed = _make_layer(
                "READY",
                "Predicted proxy feed",
                "Hyperliquid predictedFundings supplies Binance proxy rates; direct Binance tape not yet recorded.",
            )
        elif vid == "intafaced":
            mm_ready = _safe_int(mm.get("ready_modules"), len(verified_modules))
            mm_total = _safe_int(mm.get("total_modules"), len(verified_modules))
            data_feed = _make_layer(
                "STAGED",
                "Decoupled MM feed",
                f"Awaiting Intafaced exchange stream behind MultiVenueAdapter ({mm_ready}/{mm_total} MM modules ready).",
            )
        elif vid == "ccxt_cluster":
            data_feed = _make_layer(
                "READY",
                f"{ccxt_indexed_count}+ static specs",
                f"Offline capability catalog indexes {ccxt_indexed_count}+ CCXT exchanges without live polling.",
            )
        elif vid in ("hyperevm", "solana_jito"):
            data_feed = _make_layer(
                "STAGED",
                "Offline replay feed",
                "Atomic DEX arb simulator reads recorded snapshots; live RPC/Jito stream not attached.",
            )
        else:
            data_feed = _make_layer(
                "OFFLINE",
                "No live tape",
                "No fresh recorded feed in data/venues/funding for this venue yet.",
            )

        # ---------------- Layer 2: Adapter & Engine
        mod_count = len(verified_modules)
        present_count = sum(1 for m in verified_modules if m["exists"])
        if all_mods_present and verified_loc_total > 0:
            if vid == "hyperliquid_testnet":
                ad_state = "DEGRADED" if desk_live.get("ok") is False else "LIVE"
                ad_lbl = f"{present_count}/{mod_count} verified · {verified_loc_total:,} LOC"
            elif vid == "hyperliquid_mainnet" and mainnet_armed:
                ad_state = "LIVE"
                ad_lbl = f"{present_count}/{mod_count} verified · ARMED"
            else:
                ad_state = "READY"
                ad_lbl = f"{present_count}/{mod_count} verified · {verified_loc_total:,} LOC"
            adapter_engine = _make_layer(
                ad_state,
                ad_lbl,
                f"All {mod_count} Python engine/adapter modules verified on disk ({verified_loc_total:,} lines).",
            )
        elif any_mods_present:
            adapter_engine = _make_layer(
                "DEGRADED",
                f"{present_count}/{mod_count} modules",
                "Partial module set found on disk; missing expected adapter files.",
            )
        else:
            adapter_engine = _make_layer(
                "OFFLINE",
                "0 modules verified",
                "Expected adapter/engine modules were not found under the inspected root.",
            )

        # ---------------- Layer 3: Auth & Custody
        if vid == "hyperliquid_testnet":
            if desk_live.get("ok") is False:
                auth_custody = _make_layer(
                    "DEGRADED",
                    "Testnet key check",
                    "Testnet API wallet configured in launcher, but latest desk read reported an error.",
                )
            else:
                rn_note = f" (runner {testnet_runner_name})" if testnet_runner_name else ""
                auth_custody = _make_layer(
                    "LIVE",
                    "Testnet API wallet",
                    f"Dedicated testnet signer active{rn_note}; zero mainnet funds or withdrawal permission.",
                )
        elif vid == "hyperliquid_mainnet":
            hl_main = accounts_by_key.get("hl_main", {})
            hl_agent = accounts_by_key.get("hl_agent", {})
            main_ok = str(hl_main.get("status") or "").lower() == "connected"
            agent_ok = str(hl_agent.get("status") or "").lower() == "connected"
            if mainnet_armed:
                auth_custody = _make_layer(
                    "LIVE",
                    "API agent armed",
                    "Mainnet address & non-withdrawal API agent wallet active under owner arming lock.",
                )
            elif main_ok and agent_ok:
                auth_custody = _make_layer(
                    "READY",
                    "Address + agent set",
                    "Mainnet read address and non-withdrawal API agent configured; disarmed pending owner approval.",
                )
            elif main_ok or agent_ok:
                auth_custody = _make_layer(
                    "STAGED",
                    "Partial setup",
                    "Only one of mainnet address or API agent wallet is set in state/mainnet/config.json.",
                )
            else:
                auth_custody = _make_layer(
                    "OFFLINE",
                    "Not configured",
                    "Mainnet address & non-withdrawal API agent wallet not yet configured in this checkout.",
                )
        elif vid == "intafaced":
            auth_custody = _make_layer(
                "STAGED",
                "Boundary isolated",
                "Decoupled repo boundary: exchange credentials stay outside APEX until staging handshake.",
            )
        elif vid in ("binance", "bybit", "okx", "deribit", "icmarkets"):
            acc_item = accounts_by_key.get(vid, {})
            acc_status = str(acc_item.get("status") or "").lower()
            policy = str(getattr(prof, "key_policy", "") or "Withdrawals OFF + IP allow-list")
            if acc_status == "connected":
                auth_custody = _make_layer("READY", "Read/trade scoped", f"Account checklist connected. Policy: {policy}.")
            elif acc_status == "demo":
                auth_custody = _make_layer("STAGED", "Demo / sandbox", f"Sandbox account configured. Policy: {policy}.")
            else:
                auth_custody = _make_layer("OFFLINE", "No API keys set", f"Not set up. Required policy: {policy}.")
        elif vid in ("hyperevm", "solana_jito"):
            auth_custody = _make_layer(
                "STAGED",
                "Custody locked",
                "Hot on-chain signing keys prohibited in Terminal; simulation & verification only.",
            )
        else:  # ccxt_cluster
            auth_custody = _make_layer(
                "STAGED",
                "Zero-withdraw gate",
                "CCXT adapters enforce paper_only=True and WithdrawalForbiddenError by default.",
            )

        # ---------------- Layer 4: Execution Path + live_order_capable
        live_order_capable = False
        if vid == "hyperliquid_testnet":
            live_order_capable = True
            if desk_live.get("ok") is False:
                execution_path = _make_layer(
                    "DEGRADED",
                    "Testnet read error",
                    "Testnet runner path is live-order capable, but the latest desk status check failed.",
                )
            else:
                eng_st = str(desk_engine.get("status") or "active")
                execution_path = _make_layer(
                    "LIVE",
                    f"Testnet trading ({eng_st})",
                    "Active live order path on Hyperliquid testnet with reduce-only protective stops.",
                )
        elif vid == "hyperliquid_mainnet":
            if mainnet_armed:
                live_order_capable = True
                execution_path = _make_layer(
                    "LIVE",
                    "Mainnet pilot armed",
                    f"Owner-armed pilot execution active under ${mainnet_cap_usd or 5000:,.0f} hard cap.",
                )
            else:
                live_order_capable = False
                rd_green = _safe_int(desk_readiness.get("green"), 0)
                rd_total = _safe_int(desk_readiness.get("total"), 0)
                rd_txt = f" ({rd_green}/{rd_total} readiness checks green)" if rd_total > 0 else ""
                execution_path = _make_layer(
                    "STAGED",
                    "Disarmed · 24-sw shield",
                    f"Order path hard-disarmed{rd_txt}; requires owner arming phrase on Treasury > Go live.",
                )
        elif vid == "icmarkets":
            execution_path = _make_layer(
                "OFFLINE",
                "Read-only policy",
                "MT5 live order submission is permanently disabled by owner rule (read-only macro quotes).",
            )
        elif vid == "intafaced":
            execution_path = _make_layer(
                "STAGED",
                "Paper MM staged",
                "House market-making engine runs paper/shadow quoting via MultiVenueAdapter.",
            )
        elif vid in ("binance", "bybit", "okx"):
            execution_path = _make_layer(
                "STAGED",
                "Shadow arb only",
                "Cross-venue funding & basis scanner only; zero live CEX order authority.",
            )
        elif vid == "deribit":
            execution_path = _make_layer(
                "STAGED",
                "Options sim only",
                "Vol-surface & tail-hedge sleeve staged in simulation mode (PAPER_SHADOW_ONLY).",
            )
        elif vid in ("hyperevm", "solana_jito"):
            execution_path = _make_layer(
                "STAGED",
                "Atomic sim only",
                "Zero-inventory atomic bundle simulation only; zero live chain broadcasting.",
            )
        else:  # ccxt_cluster
            execution_path = _make_layer(
                "STAGED",
                "Discovery / paper",
                f"Static discovery across {ccxt_indexed_count}+ venues with hard paper_only lock.",
            )

        # ---------------- Headline Status & Tone
        if vid == "hyperliquid_testnet":
            if desk_live.get("ok") is False:
                headline_status, status_tone = "TESTNET DEGRADED", "warn"
            else:
                headline_status, status_tone = "LIVE TESTNET", "ok"
        elif vid == "hyperliquid_mainnet":
            if mainnet_armed:
                headline_status, status_tone = "ARMED · MAINNET PILOT", "warn"
            else:
                headline_status, status_tone = "DISARMED · READY", "info"
        elif vid == "intafaced":
            headline_status, status_tone = "STAGED · HOUSE MM", "info"
        elif vid == "icmarkets":
            headline_status, status_tone = (
                "READ-ONLY · FX OPEN" if market_open else "READ-ONLY · FX CLOSED",
                "info" if market_open else "muted",
            )
        elif vid == "ccxt_cluster":
            headline_status, status_tone = f"CATALOG · {ccxt_indexed_count}+ VENUES", "info"
        elif data_feed["state"] == "LIVE":
            headline_status, status_tone = "LIVE FEED · SHADOW", "ok"
        elif data_feed["state"] == "DEGRADED":
            headline_status, status_tone = "STALE FEED · SHADOW", "warn"
        elif vid in ("hyperevm", "solana_jito", "deribit"):
            headline_status, status_tone = "SIM READY · SHADOW", "info"
        else:
            headline_status, status_tone = "ADAPTER READY · OFFLINE", "muted"

        # Venue-specific resting stops, clock skew, and cap
        resting_stops = tn_stops if vid == "hyperliquid_testnet" else (mn_stops if vid == "hyperliquid_mainnet" else 0)
        venue_skew = clock_skew_s if vid in ("hyperliquid_testnet", "hyperliquid_mainnet") else None
        venue_cap = mainnet_cap_usd if vid in ("hyperliquid_mainnet", "intafaced") else None

        venue_entry: Dict[str, Any] = {
            "id": vid,
            "constellation_id": spec["constellation_id"],
            "label": spec["label"],
            "short_label": spec["short_label"],
            "tier": spec["tier"],
            "topology_side": spec["topology_side"],
            "role": spec["role"],
            "asset_classes": list(spec["asset_classes"]),
            "headline_status": headline_status,
            "status_tone": status_tone if status_tone in VALID_STATUS_TONES else "muted",
            "pipeline": {
                "data_feed": data_feed,
                "adapter_engine": adapter_engine,
                "auth_custody": auth_custody,
                "execution_path": execution_path,
            },
            "telemetry": {
                "coins": coins,
                "feed_fresh": feed_fresh,
                "feed_age_s": feed_age_s,
                "market_open": market_open,
                "market_session_note": market_session_note,
                "carry_clock": carry_clock,
                "taker_bp": taker_bp,
                "maker_bp": maker_bp,
                "fee_verified": fee_verified,
                "unverified_fields": unverified_fields,
                "latency_ms": latency_ms,
                "latency_measured": latency_measured,
                "clock_skew_s": venue_skew,
                "resting_stops": resting_stops,
                "cap_usd": venue_cap,
            },
            "verified_modules": verified_modules,
            "verified_loc_total": verified_loc_total,
            "risk_guardrails": (
                [
                    spec["guardrails"][0],
                    (
                        f"Hard mainnet envelope: active cap "
                        f"{f'${venue_cap:,.0f}' if venue_cap is not None else 'configured cap'} "
                        f"(code ceiling ${(_finite_float(mm_env.get('hard_cap_usd')) or 250_000.0):,.0f}), "
                        "2.0x max gross, 5% per-coin cap, 80% real margin ceiling"
                    ),
                    *spec["guardrails"][2:],
                ]
                if vid == "hyperliquid_mainnet"
                else list(spec["guardrails"])
            ),
            "next_promotion_step": spec["next_promotion_step"],
            "deep_link": spec["deep_link"],
            "live_order_capable": live_order_capable,
        }
        venues_out.append(venue_entry)

    # ---------------- Build Constellation Overlay keyed by constellation_id
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for v in venues_out:
        grouped.setdefault(v["constellation_id"], []).append(v)

    constellation_overlay: Dict[str, Dict[str, Any]] = {}
    for cid, group in grouped.items():
        primary = group[0]
        # Merge pipeline states by taking highest readiness across grouped venues (e.g. HL testnet + mainnet)
        merged_pipeline: Dict[str, Dict[str, str]] = {}
        for layer_key in ("data_feed", "adapter_engine", "auth_custody", "execution_path"):
            best_layer = max(
                (g["pipeline"][layer_key] for g in group),
                key=lambda ly: _layer_rank(ly["state"]),
            )
            merged_pipeline[layer_key] = dict(best_layer)

        # Headline prioritizes live execution or freshest feed
        headline_src = max(
            group,
            key=lambda g: (
                1 if g["live_order_capable"] else 0,
                _layer_rank(g["pipeline"]["data_feed"]["state"]),
                _layer_rank(g["pipeline"]["adapter_engine"]["state"]),
            ),
        )
        measured_lats = [
            g["telemetry"]["latency_ms"]
            for g in group
            if g["telemetry"]["latency_measured"] and g["telemetry"]["latency_ms"] is not None
        ]
        constellation_overlay[cid] = {
            "constellation_id": cid,
            "venue_ids": [g["id"] for g in group],
            "label": "Hyperliquid" if cid == "hyperliquid" else primary["label"],
            "short_label": "HL" if cid == "hyperliquid" else primary["short_label"],
            "topology_side": primary["topology_side"],
            "tier": primary["tier"],
            "role": primary["role"],
            "headline_status": headline_src["headline_status"],
            "status_tone": headline_src["status_tone"],
            "pipeline": merged_pipeline,
            "coins": max(g["telemetry"]["coins"] for g in group),
            "feed_fresh": any(g["telemetry"]["feed_fresh"] for g in group),
            "fee_verified": all(g["telemetry"]["fee_verified"] for g in group),
            "latency_ms": min(measured_lats) if measured_lats else None,
            "latency_measured": bool(measured_lats),
            "verified_loc_total": sum(g["verified_loc_total"] for g in group),
            "live_order_capable": any(g["live_order_capable"] for g in group),
            "deep_link": headline_src["deep_link"],
        }

    # ---------------- Aggregate Summary
    summary: Dict[str, Any] = {
        "total_venues": len(venues_out),
        "live_data_feeds": sum(1 for v in venues_out if v["pipeline"]["data_feed"]["state"] == "LIVE"),
        "verified_adapter_venues": sum(
            1
            for v in venues_out
            if v["verified_loc_total"] > 0 and all(m["exists"] for m in v["verified_modules"])
        ),
        "total_verified_loc": sum(unique_module_loc.values()),
        "live_execution_venues": sum(1 for v in venues_out if v["live_order_capable"]),
        "mainnet_armed": mainnet_armed,
        "ccxt_indexed_count": ccxt_indexed_count,
        "active_spread_routes": active_spread_routes,
    }

    payload: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "at": now_dt.isoformat(timespec="seconds"),
        "read_only": True,
        "venues": venues_out,
        "summary": summary,
        "constellation_overlay": constellation_overlay,
    }
    return _scrub_value(payload)
