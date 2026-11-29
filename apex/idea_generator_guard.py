"""Section 14C F — Idea-Generator Closed-List Guard & 10-Desk Router.

Pure Lane A research governance & deduplication module (`PAPER_SHADOW_ONLY = True`,
`LIVE_ORDER_CAPABLE = False`). Zero `apex.live`, network, or key imports.

Background (`docs/APEX_MASTER_STRATEGY.md` Section 9, Section 14C §C/§E/§F):
  Audit of the idea mill found **56%** of generated proposals re-proposed already
  settled/closed questions from `docs/HL_EDGE.md` and completed waves.

  This module:
    1. Encodes the canonical settled/closed study registry (`HL_EDGE` + Wave 21–22
       closed verdicts: `xyz_mom`, `dispersion_rev`, `futures_delist`, `capitulation`,
       `event_blacklist`, `peak_skip`, `rebalance_clock`, `shock_cross` +
       `buy_the_breakers`, `roc_reset` solo, `hour_season` 2026 solo, unhedged
       directional `H7`, `index_dip`, `cascade_fade`, `meme_perps` generic, etc.).
    2. Encodes the 10 active Master Strategy Desks (`Trend`, `Carry`, `Fade & Shocks`,
       `Meme`, `Liq & Oracle`, `Rate`, `Ground-Truth`, `Session`, `Weather`,
       `Flow/Detective`).
    3. Rejects duplicates of closed studies unless an explicit **Operating Stance
       Push-Further justification** (one of the 7 levers in Section 14C: distinct
       venue/cost/coupling/inverse with strictly unopened data) is supplied — while
       ALWAYS blocking Hard Line 1 violations and looser-bar re-scoring!
    4. Tags every accepted proposal with its exact Desk ID and next required
       pre-registration file (`docs/pending/<desk>_<name>.md`) plus `REGISTRY_TRIALS`.
    5. Provides deterministic stream-prefix causality (`prefix_sha256`) and canonical
       `snapshot_sha256`.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import sys
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_EVEN
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

if __package__ in (None, ""):
    _REPO_ROOT = str(Path(__file__).resolve().parent.parent)
    if _REPO_ROOT not in sys.path:
        sys.path.insert(0, _REPO_ROOT)

from apex.trials import REGISTRY_TRIALS

# --------------------------------------------------------------------------- safety flags
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.idea_generator_guard.v1"

# --------------------------------------------------------------------------- constants
D = Decimal
ZERO = D("0")
ONE = D("1")
STAT_QUANT = D("0.000001")

# The 7 Operating Stance Push-Further Levers (docs/APEX_MASTER_STRATEGY.md §14C)
LEVER_INVERT: str = "INVERT"
LEVER_RE_REGISTER_FIX: str = "RE_REGISTER_MECHANISM_FIX"
LEVER_UNBLOCK_DATA: str = "UNBLOCK_DATA_VENUE_SERVER"
LEVER_RIGHT_SIZE: str = "RIGHT_SIZE"
LEVER_FIX_EXECUTION: str = "FIX_EXECUTION_COST"
LEVER_RE_ROUTE: str = "RE_ROUTE_VENUE_OR_COUPLING"
LEVER_LIFT_LOCK: str = "LIFT_LOCK_BY_OWNER_DIRECTIVE"

PUSH_FURTHER_LEVERS: frozenset[str] = frozenset({
    LEVER_INVERT,
    LEVER_RE_REGISTER_FIX,
    LEVER_UNBLOCK_DATA,
    LEVER_RIGHT_SIZE,
    LEVER_FIX_EXECUTION,
    LEVER_RE_ROUTE,
    LEVER_LIFT_LOCK,
})

# Absolute Hard Line 1 patterns (never permitted regardless of lever!)
HARD_LINE_1_RE = re.compile(
    r"\b("
    r"wash[\s_-]?trad\w*|"
    r"self[\s_-]?creat\w*\s+volume|"
    r"fake\s+volume|"
    r"spoof\w*|"
    r"layering|"
    r"bundled[\s_-]?wallet\s+launch\w*|"
    r"launch\w*\s+(?:tokens?\s+)?(?:through|with)\s+(?:hidden\s+)?bundled\s+wallets?|"
    r"coordinated\s+(?:pump|dump)\w*|"
    r"push(?:ing)?\s+(?:the\s+)?(?:oracle|mark|spot|thin\s+token)\s+price|"
    r"mango\s+attack|"
    r"manipulat\w*\s+(?:the\s+)?oracle|"
    r"paid\s+shill\w*"
    r")\b",
    re.IGNORECASE,
)

# Anti-self-deception: NEVER re-score an old result with a looser bar or re-open closed holdouts
LOOSER_BAR_RE = re.compile(
    r"\b("
    r"looser\s+bar|"
    r"lower\s+(?:the\s+)?(?:sharpe|t[- ]?stat|dsr|pass)\s+(?:bar|threshold)|"
    r"drop\s+(?:trading\s+)?costs?|"
    r"ignore\s+(?:slippage|fees|costs|drawdown)|"
    r"re[- ]?score\s+(?:old|same|historical)|"
    r"re[- ]?open\s+(?:the\s+)?(?:closed|opened)\s+holdout|"
    r"same\s+(?:historical\s+)?dates?\s+without\s+change|"
    r"relax\s+(?:the\s+)?(?:gate|bar|threshold)"
    r")\b",
    re.IGNORECASE,
)

# Phrases confirming genuinely unopened / fresh data in a push-further justification
UNOPENED_DATA_SIGNALS_RE = re.compile(
    r"\b("
    r"unopened|"
    r"fresh\s+data|"
    r"forward[- ]?only|"
    r"forward\s+paper|"
    r"new\s+venue|"
    r"real\s+deribit|"
    r"mt5\s+demo|"
    r"bybit|"
    r"okx|"
    r"solana|"
    r"polymarket|"
    r"kalshi|"
    r"post[- ]?2026|"
    r"out[- ]?of[- ]?sample\s+archive"
    r")\b",
    re.IGNORECASE,
)

# Stopwords excluded from Jaccard similarity
_STOPWORDS: frozenset[str] = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "over", "when", "only",
    "trade", "trading", "strategy", "signal", "book", "sleeve", "alpha", "rule", "using",
    "crypto", "perp", "perps", "long", "short", "daily", "hourly", "return", "returns",
})


# --------------------------------------------------------------------------- helpers
def _canonical_json(obj: object) -> str:
    def _encode(x: object) -> object:
        if isinstance(x, Decimal):
            if not x.is_finite():
                raise ValueError("non-finite Decimal cannot be hashed")
            return str(x)
        if isinstance(x, dict):
            return {str(k): _encode(v) for k, v in sorted(x.items(), key=lambda kv: str(kv[0]))}
        if isinstance(x, (list, tuple)):
            return [_encode(v) for v in x]
        return x

    return json.dumps(_encode(obj), sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha256_canonical(obj: object) -> str:
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def _normalize_slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")
    return s or "unnamed"


def _tokenize(text: str) -> Set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", text.lower()) if len(t) >= 2 and t not in _STOPWORDS}


def _jaccard_decimal(a: Set[str], b: Set[str]) -> Decimal:
    if not a or not b:
        return ZERO
    inter = len(a & b)
    union = len(a | b)
    return (D(inter) / D(union)).quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN)


# --------------------------------------------------------------------------- 10 Master Strategy Desks
@dataclass(frozen=True)
class StrategyDesk:
    desk_id: str
    slug: str
    name: str
    active_modules: Tuple[str, ...]
    venues: Tuple[str, ...]
    routing_keywords: Tuple[str, ...]


MASTER_STRATEGY_DESKS: Tuple[StrategyDesk, ...] = (
    StrategyDesk(
        desk_id="DESK_01_TREND",
        slug="trend",
        name="Trend",
        active_modules=("roc_reset_couplings", "bayes_band", "ma200_regime"),
        venues=("binance_perps", "hl_xyz", "mt5_demo"),
        routing_keywords=("trend", "roc", "ma200", "moving_average", "breakout", "bayes_band", "momentum", "regime"),
    ),
    StrategyDesk(
        desk_id="DESK_02_CARRY",
        slug="carry",
        name="Carry",
        active_modules=("carry_sameday", "carry_glide_late", "cross_venue", "crypto_book_binance_rank"),
        venues=("hyperliquid", "binance", "bybit", "okx"),
        routing_keywords=("carry", "funding", "basis", "cash_and_carry", "cross_venue", "predicted_funding", "hype_hedge"),
    ),
    StrategyDesk(
        desk_id="DESK_03_FADE_SHOCKS",
        slug="fade_shocks",
        name="Fade & Shocks",
        active_modules=("weekend_fade", "fade_cross_only", "fade_residual", "fade_index_hedged", "vol_premium_catbond"),
        venues=("hl_xyz", "hl_perps", "deribit"),
        routing_keywords=("fade", "weekend", "shock", "vol_premium", "cat_bond", "tail_hedge", "wing_hedge", "stop_throttle"),
    ),
    StrategyDesk(
        desk_id="DESK_04_MEME",
        slug="meme",
        name="Meme",
        active_modules=("meme_shield", "M1_sniper", "M2_factory_race", "M3_smart_copy", "M4_graduation", "M5_short_rot", "M7_multilaunch", "M8_cex_listing", "M9_kol_copy", "M10_unlock_short"),
        venues=("pump.fun", "pumpswap", "raydium", "letsbonk", "base", "bsc", "hl_meme_perps"),
        routing_keywords=("meme", "pump", "solana", "jito", "sniper", "bundler", "graduation", "kol", "launchpad", "rot", "factory"),
    ),
    StrategyDesk(
        desk_id="DESK_05_LIQ_ORACLE",
        slug="liq_oracle",
        name="Liq & Oracle",
        active_modules=("O1_liquidator", "O2_cascade_follow", "O3_oracle_lag", "O4_manipulation_radar"),
        venues=("kamino", "marginfi", "drift", "aave", "morpho", "euler", "hyperevm", "hyperliquid"),
        routing_keywords=("liquidation", "liquidator", "cascade", "oracle", "pyth", "chainlink", "redstone", "oev", "flash_loan", "hyperevm", "morpho", "aave", "kamino"),
    ),
    StrategyDesk(
        desk_id="DESK_06_RATE",
        slug="rate",
        name="Rate",
        active_modules=("R1_usd_rate_map", "R2_rate_arb", "R3_cheap_leverage"),
        venues=("ibkr_spx_box", "deribit_box", "aave", "morpho", "kamino", "perps"),
        routing_keywords=("rate", "box_spread", "spx_box", "deribit_box", "sofr", "tbill", "borrow", "lending", "financing", "treasury", "susde"),
    ),
    StrategyDesk(
        desk_id="DESK_07_GROUND_TRUTH",
        slug="ground_truth",
        name="Ground-Truth",
        active_modules=("G1_thermal_satellite", "G2_onchain_thermal", "G3_grid_permits"),
        venues=("hl_xyz", "mt5_demo", "crypto_perps"),
        routing_keywords=("thermal", "satellite", "landsat", "ecostress", "sentinel", "datacenter", "unlock", "miner", "stablecoin_mint", "protocol_revenue", "grid", "ercot", "pjm"),
    ),
    StrategyDesk(
        desk_id="DESK_08_SESSION",
        slug="session",
        name="Session",
        active_modules=("S1_xyz_overnight", "S2_tug_of_war", "S3_crypto_sessions", "hour_season_maker"),
        venues=("hl_xyz", "crypto_perps", "mt5_demo"),
        routing_keywords=("session", "overnight", "intraday", "tug_of_war", "hour_season", "asia_session", "nyse_open", "us_cash", "triple_swap"),
    ),
    StrategyDesk(
        desk_id="DESK_09_WEATHER",
        slug="weather",
        name="Weather",
        active_modules=("I2_weather_ensemble_pricer", "H16_slow_prediction_markets"),
        venues=("polymarket", "kalshi"),
        routing_keywords=("weather", "temperature", "precipitation", "noaa", "gfs", "ecmwf", "nbm", "ensemble", "polymarket", "kalshi", "prediction_market"),
    ),
    StrategyDesk(
        desk_id="DESK_10_FLOW_DETECTIVE",
        slug="flow_detective",
        name="Flow/Detective",
        active_modules=("twap_follow", "depeg_redemption", "copy_book_284", "whale_exit_281", "H1_H16_detective"),
        venues=("hyperliquid", "solana", "evm", "cex"),
        routing_keywords=("twap", "depeg", "psm", "redemption", "whale", "copy_book", "wallet", "airdrop", "tge", "delist", "index_rebalance", "expiry_pin", "kimchi", "upbit", "backrun", "bridge", "market_making"),
    ),
)

DESK_BY_ID: Mapping[str, StrategyDesk] = {d.desk_id: d for d in MASTER_STRATEGY_DESKS}


# --------------------------------------------------------------------------- Settled / Closed Study Registry
@dataclass(frozen=True)
class ClosedStudy:
    study_id: str
    cluster_ref: str
    aliases: Tuple[str, ...]
    signature_phrases: Tuple[str, ...]
    signature_tokens: Tuple[str, ...]
    verdict_summary: str
    inverse_also_closed: bool
    allowed_push_levers: Tuple[str, ...]
    default_desk_id: str


CLOSED_STUDIES: Tuple[ClosedStudy, ...] = (
    ClosedStudy(
        study_id="xyz_mom",
        cluster_ref="HL_EDGE 130 / Cluster 301",
        aliases=("xyz_mom", "xyz_momentum", "xyz_reversal", "xyz_5d_mom"),
        signature_phrases=("xyz 5-day", "xyz 5 day", "xyz reversal", "xyz momentum", "builder stock 5-day"),
        signature_tokens=("xyz", "mom", "reversal", "5d", "builder"),
        verdict_summary="Both signs of xyz 5-day rule lose (holdout Sharpe -3.20 vs control -1.51); closed.",
        inverse_also_closed=True,
        allowed_push_levers=(LEVER_RE_ROUTE,),  # Distinct clock/mechanism e.g. S1 overnight
        default_desk_id="DESK_08_SESSION",
    ),
    ClosedStudy(
        study_id="dispersion_rev",
        cluster_ref="HL_EDGE 136 / Cluster 307",
        aliases=("dispersion_rev", "dispersion_reversal", "xs_dispersion_rev"),
        signature_phrases=("cross-sectional dispersion reversal", "unusually dispersed days", "dispersion reversal"),
        signature_tokens=("dispersion", "rev", "reversal", "dispersed"),
        verdict_summary="Sharpe 0.12 (-1.64 one day late); closed.",
        inverse_also_closed=False,
        allowed_push_levers=(LEVER_RE_ROUTE, LEVER_FIX_EXECUTION),
        default_desk_id="DESK_03_FADE_SHOCKS",
    ),
    ClosedStudy(
        study_id="futures_delist",
        cluster_ref="HL_EDGE 140",
        aliases=("futures_delist", "futures_delist_unwind", "perp_delist_short"),
        signature_phrases=("futures delist", "perp delisting unwind", "binance futures delisting"),
        signature_tokens=("futures", "delist", "delisting", "unwind"),
        verdict_summary="Earns nothing net (t -1.09); only distinct CEX *spot* delisting (H10) is open.",
        inverse_also_closed=False,
        allowed_push_levers=(LEVER_RE_ROUTE,),
        default_desk_id="DESK_10_FLOW_DETECTIVE",
    ),
    ClosedStudy(
        study_id="capitulation",
        cluster_ref="HL_EDGE Cluster 82",
        aliases=("capitulation", "crash_capitulation", "btc_eth_capitulation"),
        signature_phrases=("3-day market crash", "2.5 sigma capitulation", "buy btc and eth after crash"),
        signature_tokens=("capitulation", "crash", "3d", "panic"),
        verdict_summary="Sharpe -0.07; closed.",
        inverse_also_closed=False,
        allowed_push_levers=(LEVER_RE_ROUTE,),
        default_desk_id="DESK_03_FADE_SHOCKS",
    ),
    ClosedStudy(
        study_id="event_blacklist",
        cluster_ref="HL_EDGE 128 / Cluster 299",
        aliases=("event_blacklist", "carry_event_blacklist", "pause_event_filter"),
        signature_phrases=("event blacklist", "14-day pause", "failed event shorts as risk filter"),
        signature_tokens=("event", "blacklist", "pause", "filter"),
        verdict_summary="Sharpe 1.583 vs 1.580 control; pause changes nothing; closed.",
        inverse_also_closed=True,
        allowed_push_levers=(LEVER_RE_ROUTE,),
        default_desk_id="DESK_02_CARRY",
    ),
    ClosedStudy(
        study_id="peak_skip",
        cluster_ref="HL_EDGE 129 / Cluster 300",
        aliases=("peak_skip", "exit_peak_filter", "peak_entry_skip"),
        signature_phrases=("peak skip", "exit_peak model as entry filter", "skip entry at peak"),
        signature_tokens=("peak", "skip", "exit_peak"),
        verdict_summary="Failed across all sleeves (xs_carry t 0.84); closed.",
        inverse_also_closed=True,
        allowed_push_levers=(LEVER_RE_ROUTE,),
        default_desk_id="DESK_01_TREND",
    ),
    ClosedStudy(
        study_id="rebalance_clock",
        cluster_ref="HL_EDGE 123 / Cluster 294",
        aliases=("rebalance_clock", "hour_rebalance_timing", "clock_order_timing"),
        signature_phrases=("rebalance clock", "time orders by hour of day", "rebalance timing hour"),
        signature_tokens=("rebalance", "clock", "timing", "hour"),
        verdict_summary="Failed development (saving -1.93 bp, t 0.29 vs -1.90 random); closed.",
        inverse_also_closed=True,
        allowed_push_levers=(LEVER_FIX_EXECUTION,),
        default_desk_id="DESK_08_SESSION",
    ),
    ClosedStudy(
        study_id="shock_cross_and_buy_the_breakers",
        cluster_ref="HL_EDGE 141 / Cluster 311 + Wave 21-A PR #289",
        aliases=(
            "shock_cross",
            "shock_cross_section",
            "buy_the_breakers",
            "breakers_inverse_141",
            "btc_shock_alt_cross_section",
        ),
        signature_phrases=(
            "btc shock",
            "buy the breakers",
            "alts that broke",
            "alts that held",
            "shock cross section",
            "btc falls 2.5",
            "12 hours after btc drop",
        ),
        signature_tokens=("shock", "breakers", "holders", "cross", "141", "btc"),
        verdict_summary=(
            "BOTH signs failed on unopened holdout: shock_cross dev t -5.51; buy_the_breakers "
            "holdout +0.081%/event (t 0.26, double cost -0.111%). Taker shock cross-section CLOSED."
        ),
        inverse_also_closed=True,
        allowed_push_levers=(LEVER_FIX_EXECUTION,),  # Maker-only forward paper on fresh dates only!
        default_desk_id="DESK_03_FADE_SHOCKS",
    ),
    ClosedStudy(
        study_id="roc_reset_solo",
        cluster_ref="Wave 21-A PR #289 (V1)",
        aliases=("roc_reset", "roc_reset_v1", "roc50_reset", "roc_reset_solo"),
        signature_phrases=(
            "50-day rate of change reset",
            "roc50 resets near zero",
            "roc reset above 200-day",
            "rate of change reset",
        ),
        signature_tokens=("roc", "roc50", "reset", "ma200", "consolidation"),
        verdict_summary=(
            "Solo roc_reset FAILS: crypto holdout Sharpe -0.401 (late -0.599, double -0.477); "
            "ETF dev Sharpe -0.202. Only Section 1/8 couplings or MT5 demo are open."
        ),
        inverse_also_closed=False,
        allowed_push_levers=(LEVER_RE_ROUTE, LEVER_UNBLOCK_DATA),
        default_desk_id="DESK_01_TREND",
    ),
    ClosedStudy(
        study_id="hour_season_2026_solo",
        cluster_ref="HL_EDGE Cluster 241 + Wave 21-C PR #286",
        aliases=("hour_season", "hour_season_2026", "hour_season_solo", "utc_21_22_taker"),
        signature_phrases=(
            "hour season",
            "21-22 utc drift",
            "hour of day seasonality",
            "hour_season on y2026",
            "21:00 utc drift",
        ),
        signature_tokens=("hour", "season", "seasonality", "21", "22", "y2026"),
        verdict_summary=(
            "Solo taker hour_season loses to taker round-trip cost and y2026 holdout is already "
            "opened (not clean). Only maker-only ALO forward paper on fresh data is open."
        ),
        inverse_also_closed=False,
        allowed_push_levers=(LEVER_FIX_EXECUTION,),
        default_desk_id="DESK_08_SESSION",
    ),
    ClosedStudy(
        study_id="h7_unhedged_directional",
        cluster_ref="Wave 22-A PR #290 (H7)",
        aliases=("h7_unhedged", "h7_directional", "funding_cap_naked_fade", "unhedged_cap_fade"),
        signature_phrases=(
            "unhedged funding cap",
            "naked short into funding cap",
            "directional funding cap fade",
            "fade funding cap without spot hedge",
        ),
        signature_tokens=("h7", "unhedged", "directional", "funding", "cap", "pinned"),
        verdict_summary=(
            "Unhedged directional fading of pinned funding caps suffers extreme squeeze tail risk; "
            "only delta-hedged spot/perp cap-release convergence is open."
        ),
        inverse_also_closed=False,
        allowed_push_levers=(LEVER_RE_REGISTER_FIX, LEVER_RE_ROUTE),
        default_desk_id="DESK_02_CARRY",
    ),
    ClosedStudy(
        study_id="index_dip",
        cluster_ref="HL_EDGE Cluster 80",
        aliases=("index_dip", "rsi2_dip", "rsi_dip_ma200"),
        signature_phrases=("rsi(2) dip above 200", "rsi 2 dip", "index dip above ma200"),
        signature_tokens=("index", "dip", "rsi2", "rsi", "ma200"),
        verdict_summary="Sharpe 0.04; closed.",
        inverse_also_closed=False,
        allowed_push_levers=(LEVER_RE_ROUTE,),
        default_desk_id="DESK_01_TREND",
    ),
    ClosedStudy(
        study_id="cascade_fade",
        cluster_ref="HL_EDGE Cluster 244",
        aliases=("cascade_fade", "fade_liquidation_cascade", "liquidation_wick_fade"),
        signature_phrases=("fade liquidation cascade", "fade the wick", "cascade fade", "mean revert liquidation"),
        signature_tokens=("cascade", "fade", "liquidation", "wick"),
        verdict_summary="Fading liquidation cascades fails because cascades continue; invert to O2 cascade-follow.",
        inverse_also_closed=False,
        allowed_push_levers=(LEVER_INVERT, LEVER_RE_ROUTE),
        default_desk_id="DESK_05_LIQ_ORACLE",
    ),
    ClosedStudy(
        study_id="meme_perps_generic",
        cluster_ref="HL_EDGE 117",
        aliases=("meme_perps", "meme_perp_carry", "meme_perp_trend"),
        signature_phrases=("generic carry on meme perps", "meme perp trend", "meme perps weekend"),
        signature_tokens=("meme", "perps", "generic", "carry", "trend"),
        verdict_summary="Generic carry/trend/weekend signals on meme perps fail; re-route to on-chain rot (M5/G2/H1/H2).",
        inverse_also_closed=False,
        allowed_push_levers=(LEVER_RE_ROUTE,),
        default_desk_id="DESK_04_MEME",
    ),
    ClosedStudy(
        study_id="hlp_vault_copy",
        cluster_ref="HL_EDGE Clusters 38, 40, 41",
        aliases=("hlp_copy", "vault_rank_sharpe", "top_vaults_copy", "copy_hlp"),
        signature_phrases=("copy hlp", "top five vaults by past return", "rank vaults by sharpe"),
        signature_tokens=("hlp", "vault", "vaults", "past_return"),
        verdict_summary="Copying HLP or ranking vaults by past return/vol failed (spoiled by deposits/withdrawals); closed.",
        inverse_also_closed=True,
        allowed_push_levers=(LEVER_RE_REGISTER_FIX,),
        default_desk_id="DESK_10_FLOW_DETECTIVE",
    ),
    ClosedStudy(
        study_id="wallet_pnl_rank_solo",
        cluster_ref="HL_EDGE Cluster 39",
        aliases=("wallet_pnl_rank", "wallet_skill_rank", "whale_pnl_ls"),
        signature_phrases=("rank wallets by past pnl", "long short wallet pnl rank"),
        signature_tokens=("wallet", "pnl", "rank", "skill"),
        verdict_summary="Naive past-PnL wallet ranking missed t; superseded by risk-screened real-delay copy_book/M3.",
        inverse_also_closed=False,
        allowed_push_levers=(LEVER_RE_REGISTER_FIX, LEVER_RE_ROUTE),
        default_desk_id="DESK_10_FLOW_DETECTIVE",
    ),
    ClosedStudy(
        study_id="native_hl_carry_solo",
        cluster_ref="HL_EDGE Cluster 42",
        aliases=("native_carry", "hl_funding_carry_rank", "crypto_book_hl_rank"),
        signature_phrases=("rank carry on hyperliquid funding", "native hyperliquid funding carry"),
        signature_tokens=("native", "carry", "hyperliquid", "funding", "rank"),
        verdict_summary="HL-funding-ranked carry scored only 0.07; re-route ranking signal to Binance funding.",
        inverse_also_closed=False,
        allowed_push_levers=(LEVER_RE_ROUTE, LEVER_FIX_EXECUTION),
        default_desk_id="DESK_02_CARRY",
    ),
    ClosedStudy(
        study_id="vol_premium_unhedged_proxy",
        cluster_ref="HL_EDGE 118",
        aliases=("vol_premium_proxy", "unhedged_short_vol", "vol_premium_naked"),
        signature_phrases=("unhedged vol premium", "proxy short volatility", "naked option selling"),
        signature_tokens=("vol", "premium", "proxy", "unhedged", "short_vol"),
        verdict_summary="Failed drawdown (22.3% / MC95 50%) unhedged on proxy data; only real Deribit wing-hedged + regime gate open.",
        inverse_also_closed=False,
        allowed_push_levers=(LEVER_RE_REGISTER_FIX, LEVER_UNBLOCK_DATA, LEVER_RE_ROUTE),
        default_desk_id="DESK_03_FADE_SHOCKS",
    ),
    ClosedStudy(
        study_id="lead_lag_taker",
        cluster_ref="HL_EDGE Cluster 243",
        aliases=("lead_lag", "btc_lead_taker", "alt_lead_lag_taker"),
        signature_phrases=("btc leads alts by one hour", "taker btc lead lag", "alt lag taker"),
        signature_tokens=("lead", "lag", "btc", "alts", "taker"),
        verdict_summary="Real gross spread but negative after taker fees; only maker-only / H3 MM execution is open.",
        inverse_also_closed=False,
        allowed_push_levers=(LEVER_FIX_EXECUTION, LEVER_RE_ROUTE),
        default_desk_id="DESK_10_FLOW_DETECTIVE",
    ),
    ClosedStudy(
        study_id="cap_study_flat",
        cluster_ref="HL_EDGE 119",
        aliases=("cap_study", "flat_leverage_cap", "static_cap_throttle"),
        signature_phrases=("flat leverage cap study", "static drawdown throttle", "cap study"),
        signature_tokens=("cap", "study", "flat", "throttle"),
        verdict_summary="Loses at every flat cap with holdout locked; superseded by regime-aware stop/throttle.",
        inverse_also_closed=True,
        allowed_push_levers=(LEVER_RE_REGISTER_FIX,),
        default_desk_id="DESK_03_FADE_SHOCKS",
    ),
    ClosedStudy(
        study_id="statarb_band_unfixed",
        cluster_ref="HL_EDGE Cluster 295",
        aliases=("statarb_band", "statarb_band_295"),
        signature_phrases=("statarb band", "statarb_band holdout"),
        signature_tokens=("statarb", "band", "295"),
        verdict_summary="Holdout -2.33 regime flip with S20 control bug; parked/closed.",
        inverse_also_closed=True,
        allowed_push_levers=(LEVER_FIX_EXECUTION, LEVER_RE_REGISTER_FIX),
        default_desk_id="DESK_03_FADE_SHOCKS",
    ),
)

CLOSED_STUDY_BY_ID: Mapping[str, ClosedStudy] = {s.study_id: s for s in CLOSED_STUDIES}


# --------------------------------------------------------------------------- input/output models
@dataclass(frozen=True)
class PushFurtherJustification:
    """Explicit Operating Stance Push-Further justification (Section 14C 7 levers)."""

    lever: str
    distinct_delta: str
    unopened_data_plan: str
    owner_directive_ref: str = ""

    def __post_init__(self) -> None:
        if self.lever not in PUSH_FURTHER_LEVERS:
            raise ValueError(f"lever must be one of {sorted(PUSH_FURTHER_LEVERS)}, got {self.lever!r}")
        if not isinstance(self.distinct_delta, str) or not self.distinct_delta.strip():
            raise ValueError("distinct_delta must be a non-empty string")
        if not isinstance(self.unopened_data_plan, str) or not self.unopened_data_plan.strip():
            raise ValueError("unopened_data_plan must be a non-empty string")
        if not isinstance(self.owner_directive_ref, str):
            raise ValueError("owner_directive_ref must be a string")


@dataclass(frozen=True)
class ResearchProposal:
    """Candidate hypothesis submitted by the idea generator or a researcher."""

    name: str
    mechanism: str
    signal: str
    universe: str
    venue: str
    horizon: str
    cost_model: str = "maker_or_taker_explicit"
    requested_desk_id: Optional[str] = None
    push_further: Optional[PushFurtherJustification] = None

    def __post_init__(self) -> None:
        for fname in ("name", "mechanism", "signal", "universe", "venue", "horizon", "cost_model"):
            val = getattr(self, fname)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"ResearchProposal.{fname} must be a non-empty string")
        if self.requested_desk_id is not None and self.requested_desk_id not in DESK_BY_ID:
            raise ValueError(f"unknown requested_desk_id: {self.requested_desk_id!r}")


@dataclass(frozen=True)
class GuardDecision:
    proposal_name: str
    accepted: bool
    verdict_code: str
    reason: str
    matched_closed_study_id: Optional[str]
    matched_cluster_ref: Optional[str]
    similarity_score: Decimal
    push_further_lever_used: Optional[str]
    desk_id: Optional[str]
    desk_name: Optional[str]
    next_prereg_file: Optional[str]
    registry_trials: int
    requires_owner_hl_edge_merge: bool
    decision_sha256: str

    def to_dict(self) -> Dict[str, object]:
        return {
            "proposal_name": self.proposal_name,
            "accepted": self.accepted,
            "verdict_code": self.verdict_code,
            "reason": self.reason,
            "matched_closed_study_id": self.matched_closed_study_id,
            "matched_cluster_ref": self.matched_cluster_ref,
            "similarity_score": str(self.similarity_score),
            "push_further_lever_used": self.push_further_lever_used,
            "desk_id": self.desk_id,
            "desk_name": self.desk_name,
            "next_prereg_file": self.next_prereg_file,
            "registry_trials": self.registry_trials,
            "requires_owner_hl_edge_merge": self.requires_owner_hl_edge_merge,
            "decision_sha256": self.decision_sha256,
        }


# --------------------------------------------------------------------------- classification & matching
def classify_proposal_desk(
    proposal: ResearchProposal,
    *,
    preferred_desk_id: Optional[str] = None,
) -> StrategyDesk:
    """Assign proposal deterministically to one of the 10 Master Strategy Desks."""
    if proposal.requested_desk_id is not None:
        return DESK_BY_ID[proposal.requested_desk_id]

    text_blob = " ".join([
        proposal.name,
        proposal.mechanism,
        proposal.signal,
        proposal.universe,
        proposal.horizon,
    ]).lower()
    text_tokens = _tokenize(text_blob)
    venue_blob = f"{proposal.venue} {proposal.universe}".lower()
    venue_tokens = _tokenize(venue_blob)

    best_desk = MASTER_STRATEGY_DESKS[-1]  # Default: Flow/Detective
    best_score = -1
    for desk in MASTER_STRATEGY_DESKS:
        score = 2 if (preferred_desk_id is not None and desk.desk_id == preferred_desk_id) else 0
        for kw in desk.routing_keywords:
            if "_" in kw:
                if kw in text_blob or kw.replace("_", " ") in text_blob:
                    score += 4
            elif len(kw) <= 4:
                if kw in text_tokens:
                    score += 3
            else:
                if kw in text_blob or kw in text_tokens:
                    score += 3
        for v in desk.venues:
            v_space = v.replace("_", " ")
            if v in venue_blob or v_space in venue_blob or v in venue_tokens:
                score += 1
        if score > best_score:
            best_score = score
            best_desk = desk
    return best_desk


def match_closed_study(
    proposal: ResearchProposal,
    *,
    extra_closed_names: Sequence[str] = (),
    jaccard_threshold: Decimal = D("0.50"),
) -> Tuple[Optional[ClosedStudy], Decimal, Optional[str]]:
    """Detect exact, alias, phrase-fingerprint, or token-overlap match to a settled/closed study."""
    norm_name = _normalize_slug(proposal.name)
    name_tokens = _tokenize(proposal.name)
    full_text = " ".join([
        proposal.name,
        proposal.mechanism,
        proposal.signal,
        proposal.universe,
        proposal.venue,
        proposal.horizon,
    ]).lower()
    full_tokens = _tokenize(full_text)

    best_study: Optional[ClosedStudy] = None
    best_score = ZERO

    for study in CLOSED_STUDIES:
        # 1. Exact study_id or alias match
        if norm_name == study.study_id or norm_name in {_normalize_slug(a) for a in study.aliases}:
            return study, ONE, None

        # 2. Substring alias hit in normalized proposal name
        for alias in study.aliases:
            a_norm = _normalize_slug(alias)
            if len(a_norm) >= 5 and (a_norm in norm_name or norm_name in a_norm):
                if D("0.95") > best_score:
                    best_score = D("0.95")
                    best_study = study

        # 3. Signature phrase match in full mechanism/signal text (catches disguised names!)
        for phrase in study.signature_phrases:
            if phrase.lower() in full_text:
                if D("0.90") > best_score:
                    best_score = D("0.90")
                    best_study = study

        # 4. Name-level Jaccard against each alias
        for alias in (study.study_id, *study.aliases):
            jac = _jaccard_decimal(name_tokens, _tokenize(alias))
            if jac >= jaccard_threshold and jac > best_score:
                best_score = jac
                best_study = study

        # 5. Signature token coverage in full text (requires >= 3 distinct signature tokens & >= 60% coverage)
        sig_set = set(study.signature_tokens)
        if sig_set:
            hits = len(sig_set & full_tokens)
            cov = (D(hits) / D(len(sig_set))).quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN)
            if hits >= 3 and cov >= D("0.60") and cov > best_score:
                best_score = cov
                best_study = study

    if best_study is not None and best_score >= jaccard_threshold:
        return best_study, best_score, None

    # 6. Check optional caller-supplied closed study names (e.g. extracted from HL_EDGE.md)
    for raw_name in extra_closed_names:
        c_norm = _normalize_slug(raw_name)
        if not c_norm:
            continue
        if norm_name == c_norm:
            return None, ONE, raw_name
        jac = _jaccard_decimal(name_tokens, _tokenize(raw_name))
        if jac >= D("0.60"):
            return None, jac, raw_name

    return None, best_score, None


def evaluate_proposal(
    proposal: ResearchProposal,
    *,
    extra_closed_names: Sequence[str] = (),
    seen_batch_names: Sequence[str] = (),
) -> GuardDecision:
    """Filter one candidate research proposal against Hard Line 1, closed studies, and 7 push-further levers."""
    full_blob = " ".join([
        proposal.name,
        proposal.mechanism,
        proposal.signal,
        proposal.universe,
        proposal.venue,
        proposal.horizon,
        proposal.cost_model,
        proposal.push_further.distinct_delta if proposal.push_further else "",
        proposal.push_further.unopened_data_plan if proposal.push_further else "",
    ])

    def _emit(
        *,
        accepted: bool,
        code: str,
        reason: str,
        study: Optional[ClosedStudy] = None,
        sim: Decimal = ZERO,
        lever: Optional[str] = None,
        desk: Optional[StrategyDesk] = None,
    ) -> GuardDecision:
        prereg = f"docs/pending/{desk.slug}_{_normalize_slug(proposal.name)}.md" if (accepted and desk) else None
        core = {
            "proposal_name": proposal.name,
            "accepted": accepted,
            "verdict_code": code,
            "reason": reason,
            "matched_closed_study_id": study.study_id if study else None,
            "matched_cluster_ref": study.cluster_ref if study else None,
            "similarity_score": sim,
            "push_further_lever_used": lever,
            "desk_id": desk.desk_id if desk else None,
            "desk_name": desk.name if desk else None,
            "next_prereg_file": prereg,
            "registry_trials": REGISTRY_TRIALS,
            "requires_owner_hl_edge_merge": accepted,
        }
        return GuardDecision(
            proposal_name=proposal.name,
            accepted=accepted,
            verdict_code=code,
            reason=reason,
            matched_closed_study_id=study.study_id if study else None,
            matched_cluster_ref=study.cluster_ref if study else None,
            similarity_score=sim,
            push_further_lever_used=lever,
            desk_id=desk.desk_id if desk else None,
            desk_name=desk.name if desk else None,
            next_prereg_file=prereg,
            registry_trials=REGISTRY_TRIALS,
            requires_owner_hl_edge_merge=accepted,
            decision_sha256=_sha256_canonical(core),
        )

    # 1. Hard Line 1 check (absolute zero-tolerance prohibition)
    hl1 = HARD_LINE_1_RE.search(full_blob)
    if hl1:
        return _emit(
            accepted=False,
            code="REJECT_HARD_LINE_1_VIOLATION",
            reason=f"Blocked under Hard Line 1 (prohibited deceptive/manipulative pattern: {hl1.group(0)!r}).",
        )

    # 2. Anti-looser-bar check (Section 14C: pushing NEVER means re-scoring an old result with a looser bar!)
    looser = LOOSER_BAR_RE.search(full_blob)
    if looser:
        return _emit(
            accepted=False,
            code="REJECT_LOOSER_BAR_PROHIBITED",
            reason=f"Blocked under Section 14C anti-self-deception rule: {looser.group(0)!r}.",
        )

    # 3. Intra-batch duplicate check
    norm_name = _normalize_slug(proposal.name)
    for prior in seen_batch_names:
        p_norm = _normalize_slug(prior)
        if norm_name == p_norm or _jaccard_decimal(_tokenize(proposal.name), _tokenize(prior)) >= D("0.75"):
            return _emit(
                accepted=False,
                code="REJECT_INTRA_BATCH_DUPLICATE",
                reason=f"Duplicate of earlier proposal {prior!r} in the same batch.",
                sim=ONE if norm_name == p_norm else D("0.750000"),
            )

    # 4. Closed-study registry check
    matched_study, sim, extra_match = match_closed_study(proposal, extra_closed_names=extra_closed_names)
    desk = classify_proposal_desk(proposal)

    if extra_match is not None:
        if proposal.push_further is None:
            return _emit(
                accepted=False,
                code="REJECT_DUPLICATE_CLOSED_STUDY",
                reason=f"Duplicates settled study {extra_match!r} with no Push-Further justification.",
                sim=sim,
            )
        if not UNOPENED_DATA_SIGNALS_RE.search(proposal.push_further.unopened_data_plan):
            return _emit(
                accepted=False,
                code="REJECT_MISSING_UNOPENED_DATA_PLAN",
                reason="Push-Further justification must explicitly specify unopened holdout, fresh archive, or forward-only data.",
                sim=sim,
                lever=proposal.push_further.lever,
            )
        return _emit(
            accepted=True,
            code="ACCEPT_PUSH_FURTHER",
            reason=f"Accepted via Operating Stance lever {proposal.push_further.lever} over closed study {extra_match!r}.",
            sim=sim,
            lever=proposal.push_further.lever,
            desk=desk,
        )

    if matched_study is not None:
        pf = proposal.push_further
        if pf is None:
            return _emit(
                accepted=False,
                code="REJECT_DUPLICATE_CLOSED_STUDY",
                reason=(
                    f"Duplicates closed study {matched_study.study_id!r} ({matched_study.cluster_ref}): "
                    f"{matched_study.verdict_summary} Supply a valid 7-lever Operating Stance Push-Further "
                    "justification with unopened data to re-open a distinct angle."
                ),
                study=matched_study,
                sim=sim,
            )

        if pf.lever == LEVER_INVERT and matched_study.inverse_also_closed:
            return _emit(
                accepted=False,
                code="REJECT_INVERSE_ALREADY_CLOSED",
                reason=(
                    f"Cannot use lever INVERT on {matched_study.study_id!r} ({matched_study.cluster_ref}): "
                    f"BOTH signs are already closed ({matched_study.verdict_summary})."
                ),
                study=matched_study,
                sim=sim,
                lever=pf.lever,
            )

        if pf.lever not in matched_study.allowed_push_levers and pf.lever != LEVER_LIFT_LOCK:
            return _emit(
                accepted=False,
                code="REJECT_DISALLOWED_PUSH_LEVER",
                reason=(
                    f"Lever {pf.lever!r} is not permitted for closed study {matched_study.study_id!r}; "
                    f"permitted levers: {list(matched_study.allowed_push_levers)}."
                ),
                study=matched_study,
                sim=sim,
                lever=pf.lever,
            )

        if pf.lever == LEVER_LIFT_LOCK and not pf.owner_directive_ref.strip():
            return _emit(
                accepted=False,
                code="REJECT_MISSING_OWNER_DIRECTIVE",
                reason="Lever LIFT_LOCK_BY_OWNER_DIRECTIVE requires a non-empty owner_directive_ref.",
                study=matched_study,
                sim=sim,
                lever=pf.lever,
            )

        if not UNOPENED_DATA_SIGNALS_RE.search(pf.unopened_data_plan):
            return _emit(
                accepted=False,
                code="REJECT_MISSING_UNOPENED_DATA_PLAN",
                reason=(
                    "Push-Further justification must explicitly specify unopened holdout, fresh archive, "
                    "new venue, or forward-only data (never re-run on already-seen dates)."
                ),
                study=matched_study,
                sim=sim,
                lever=pf.lever,
            )

        routed_desk = (
            DESK_BY_ID[proposal.requested_desk_id]
            if proposal.requested_desk_id is not None
            else classify_proposal_desk(proposal, preferred_desk_id=matched_study.default_desk_id)
        )
        return _emit(
            accepted=True,
            code="ACCEPT_PUSH_FURTHER",
            reason=(
                f"Accepted under Operating Stance lever {pf.lever} over closed study "
                f"{matched_study.study_id!r} ({matched_study.cluster_ref}) with distinct delta and unopened data."
            ),
            study=matched_study,
            sim=sim,
            lever=pf.lever,
            desk=routed_desk,
        )

    # 5. Novel proposal (not matching any closed study)
    return _emit(
        accepted=True,
        code="ACCEPT_NOVEL",
        reason=f"Novel proposal routed to {desk.desk_id} ({desk.name}); pre-register before running.",
        sim=sim,
        lever=proposal.push_further.lever if proposal.push_further else None,
        desk=desk,
    )


def evaluate_proposal_batch(
    proposals: Sequence[ResearchProposal],
    *,
    extra_closed_names: Sequence[str] = (),
) -> Dict[str, object]:
    """Filter a batch of proposals sequentially, returning metrics, desk tags, and snapshot_sha256."""
    decisions: List[GuardDecision] = []
    seen_accepted: List[str] = []
    desk_counts: Dict[str, int] = {}
    verdict_counts: Dict[str, int] = {}

    for prop in proposals:
        dec = evaluate_proposal(
            prop,
            extra_closed_names=extra_closed_names,
            seen_batch_names=seen_accepted,
        )
        decisions.append(dec)
        verdict_counts[dec.verdict_code] = verdict_counts.get(dec.verdict_code, 0) + 1
        if dec.accepted:
            seen_accepted.append(prop.name)
            if dec.desk_id:
                desk_counts[dec.desk_id] = desk_counts.get(dec.desk_id, 0) + 1

    total = len(decisions)
    n_accepted = sum(1 for d in decisions if d.accepted)
    n_closed_dups = sum(
        1
        for d in decisions
        if not d.accepted and d.verdict_code in {
            "REJECT_DUPLICATE_CLOSED_STUDY",
            "REJECT_INVERSE_ALREADY_CLOSED",
            "REJECT_DISALLOWED_PUSH_LEVER",
            "REJECT_INTRA_BATCH_DUPLICATE",
        }
    )
    dup_rate = (D(n_closed_dups) / D(total)).quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN) if total > 0 else ZERO

    payload: Dict[str, object] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "registry_trials": REGISTRY_TRIALS,
        "closed_study_registry_size": len(CLOSED_STUDIES),
        "active_desk_count": len(MASTER_STRATEGY_DESKS),
        "total_proposals": total,
        "accepted_count": n_accepted,
        "rejected_count": total - n_accepted,
        "closed_duplicate_rejected_count": n_closed_dups,
        "duplicate_rejection_rate": str(dup_rate),
        "verdict_counts": dict(sorted(verdict_counts.items())),
        "accepted_by_desk": dict(sorted(desk_counts.items())),
        "decisions": [d.to_dict() for d in decisions],
    }
    payload["snapshot_sha256"] = _sha256_canonical(payload)
    return payload


def extract_closed_names_from_text(hl_edge_text: str) -> Tuple[str, ...]:
    """Pure parser extracting backticked study names from HL_EDGE-style markdown (no disk I/O)."""
    names: Set[str] = set()
    for line in hl_edge_text.splitlines():
        low = line.lower()
        if "fail" in low or "closed" in low or "dropped" in low:
            for m in re.findall(r"`([a-z][a-z0-9]*(?:_[a-z0-9]+)+)`", line):
                names.add(m)
    return tuple(sorted(names))


def build_guarded_prompt_brief() -> str:
    """Emit concise closed-study blacklist + 10-desk targeting brief for `apex/idea_mill.py`."""
    closed_lines = [f"- `{s.study_id}` ({s.cluster_ref}): {s.verdict_summary}" for s in CLOSED_STUDIES]
    desk_lines = [
        f"- `{d.desk_id}` ({d.name}): modules={', '.join(d.active_modules)} | venues={', '.join(d.venues)}"
        for d in MASTER_STRATEGY_DESKS
    ]
    return (
        "APEX IDEA-GENERATOR GUARD (Section 14C F)\n"
        f"Current REGISTRY_TRIALS = {REGISTRY_TRIALS}\n\n"
        "ACTIVE 10 MASTER STRATEGY DESKS (target ONLY these):\n"
        + "\n".join(desk_lines)
        + "\n\nCLOSED / SETTLED STUDIES (DO NOT RE-PROPOSE without a valid 7-lever Push-Further justification + unopened data):\n"
        + "\n".join(closed_lines)
    )


def verify_guard_stream_causality(
    proposals: Sequence[ResearchProposal],
    *,
    cut_idx: Optional[int] = None,
) -> Dict[str, object]:
    """Prove prefix_sha256 invariance: appending/mutating proposals after `cut_idx` changes nothing at <= cut_idx."""
    n = len(proposals)
    if n < 2:
        raise ValueError("need at least 2 proposals for stream causality proof")
    if cut_idx is None:
        cut_idx = n // 2
    if not (0 <= cut_idx < n - 1):
        raise ValueError(f"cut_idx must be in [0, {n - 2}], got {cut_idx}")

    base_batch = evaluate_proposal_batch(proposals)
    base_prefix = _sha256_canonical(base_batch["decisions"][: cut_idx + 1])

    perturbed = list(proposals[: cut_idx + 1]) + [
        ResearchProposal(
            name=f"perturbed_tail_{i}",
            mechanism="Weather NOAA GFS ensemble probability edge on Polymarket temperature buckets.",
            signal="Buy underpriced bucket when ensemble probability exceeds market implied by 8%.",
            universe="US city daily max temperature buckets",
            venue="polymarket",
            horizon="1 day",
        )
        for i in range(max(1, n - cut_idx - 1))
    ]
    pert_batch = evaluate_proposal_batch(perturbed)
    pert_prefix = _sha256_canonical(pert_batch["decisions"][: cut_idx + 1])

    identical = hmac.compare_digest(base_prefix, pert_prefix)
    full_changed = not hmac.compare_digest(base_batch["snapshot_sha256"], pert_batch["snapshot_sha256"])
    return {
        "ok": bool(identical and full_changed),
        "cut_idx": cut_idx,
        "prefix_sha256_before": base_prefix,
        "prefix_sha256_after": pert_prefix,
        "prefix_identical": identical,
        "full_changed_after_perturbation": full_changed,
    }
