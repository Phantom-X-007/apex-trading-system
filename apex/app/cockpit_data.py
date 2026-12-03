"""Read-only data adapters and plain-English executive narrator for the APEX Visual Intelligence Cockpit.

Why this module exists
----------------------
APEX Terminal combines multi-venue execution telemetry, regime & strategy sleeve
analytics, and portfolio risk state into an institutional visual cockpit that any
CIO, LP, or trader can grasp in five seconds. Every helper here is strictly pure,
read-only, Python-stdlib-only, and JSON-safe (no NaN, no +/-Inf, no disk I/O, no
network requests, no order execution paths).

Functions
---------
- ``build_venue_constellation(cross_venue_matrix=None, ccxt_summary=None, treasury_summary=None)``
- ``build_regime_dna_payload(port_analytics=None, strategy_inventory=None)``
- ``explain_portfolio_plain_english(snapshot)``
- ``build_stage1_fleet_summary(stage1_live_fleet=None)`` (Wave 59): compact, allowlisted Stage 1 live-fleet readiness taken
  from an already-built ``apex.app.war_room_data.build_stage1_live_fleet`` payload (or its ``summary``); attached to the brief
  as ``stage1_fleet_summary`` from ``snapshot["stage1_live_fleet"]``. Pure: it never reads disk itself, and without that
  payload it reports the static catalog counts with every runtime count ``None`` (never a guessed zero).
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

SCHEMA_VERSION = "1.0"
MAINNET_EXECUTION_POLICY_SCHEMA = "apex.mainnet_execution_policy.v1"

VALID_VENUE_STATUSES = ("LIVE", "SHADOW", "PAPER", "SIM_READY", "DISCOVERED")
_STATUS_RANK = {name: idx for idx, name in enumerate(VALID_VENUE_STATUSES)}

REGIME_ORDER: Tuple[str, ...] = (
    "CALM_CARRY",
    "TRENDING_MOMENTUM",
    "STRESS_LIQUIDATION",
    "CHOPPY_MEAN_REVERT",
)

_REGIME_META: Dict[str, Dict[str, str]] = {
    "CALM_CARRY": {
        "label": "Calm Carry",
        "short_label": "CARRY",
        "color_token": "acid",
        "plain_english": (
            "Low volatility and steady positive funding make market-neutral carry "
            "and tight market making the highest-quality income engines."
        ),
    },
    "TRENDING_MOMENTUM": {
        "label": "Trending Momentum",
        "short_label": "TREND",
        "color_token": "cyan",
        "plain_english": (
            "Persistent directional moves favor trend-following and momentum sleeves "
            "while volatility targeting keeps position sizes disciplined."
        ),
    },
    "STRESS_LIQUIDATION": {
        "label": "Stress & Liquidation",
        "short_label": "STRESS",
        "color_token": "down",
        "plain_english": (
            "Sharp selloffs and liquidation cascades activate tail defenses, cut "
            "leverage, and create selective mean-reversion opportunities."
        ),
    },
    "CHOPPY_MEAN_REVERT": {
        "label": "Choppy Mean-Revert",
        "short_label": "CHOP",
        "color_token": "warn",
        "plain_english": (
            "Sideways whipsaw markets reward relative-value stat-arb and orderbook "
            "spread capture while trend sleeves stay lighter."
        ),
    },
}

_DEFAULT_VENUES: Tuple[Dict[str, Any], ...] = (
    {
        "id": "hyperliquid",
        "label": "Hyperliquid",
        "short_label": "HL",
        "role": "Primary Perp DEX",
        "category": "perp_dex",
        "status": "LIVE",
        "latency_ms": 18.0,
        "margin_util_pct": 28.0,
        "best_funding_ann_pct": 18.4,
        "equity_usd": 0.0,
        "venue_count": 1,
        "plain_english": "Main on-chain perpetuals exchange running live hedged carry and trend books.",
    },
    {
        "id": "intafaced",
        "label": "Intafaced",
        "short_label": "IFX",
        "role": "House Market Maker",
        "category": "house_mm",
        "status": "PAPER",
        "latency_ms": 9.5,
        "margin_util_pct": 16.0,
        "best_funding_ann_pct": 14.8,
        "equity_usd": 0.0,
        "venue_count": 1,
        "plain_english": "Dedicated house market-making venue quoting two-sided books with inventory skew.",
    },
    {
        "id": "binance",
        "label": "Binance",
        "short_label": "BIN",
        "role": "Deepest CEX Liquidity",
        "category": "cex",
        "status": "SHADOW",
        "latency_ms": 24.0,
        "margin_util_pct": 21.0,
        "best_funding_ann_pct": 9.6,
        "equity_usd": 0.0,
        "venue_count": 1,
        "plain_english": "High-liquidity CEX venue used as a cross-venue funding and basis hedge leg.",
    },
    {
        "id": "bybit",
        "label": "Bybit",
        "short_label": "BYB",
        "role": "Perp & Basis CEX",
        "category": "cex",
        "status": "SHADOW",
        "latency_ms": 29.0,
        "margin_util_pct": 14.0,
        "best_funding_ann_pct": 11.2,
        "equity_usd": 0.0,
        "venue_count": 1,
        "plain_english": "Secondary perpetuals CEX tracked for funding dispersion and basis arbitrage.",
    },
    {
        "id": "okx",
        "label": "OKX",
        "short_label": "OKX",
        "role": "Multi-Asset CEX",
        "category": "cex",
        "status": "SHADOW",
        "latency_ms": 31.0,
        "margin_util_pct": 12.0,
        "best_funding_ann_pct": 10.4,
        "equity_usd": 0.0,
        "venue_count": 1,
        "plain_english": "Portfolio-margin CEX monitored for cross-venue spread and carry replication.",
    },
    {
        "id": "deribit",
        "label": "Deribit",
        "short_label": "DBT",
        "role": "Options & Vol Surface",
        "category": "options_cex",
        "status": "SIM_READY",
        "latency_ms": 34.0,
        "margin_util_pct": 8.0,
        "best_funding_ann_pct": 7.8,
        "equity_usd": 0.0,
        "venue_count": 1,
        "plain_english": "Crypto options and futures hub for volatility dispersion and tail hedging.",
    },
    {
        "id": "hyperevm",
        "label": "HyperEVM",
        "short_label": "HEVM",
        "role": "Cross-Domain EVM",
        "category": "evm_defi",
        "status": "SIM_READY",
        "latency_ms": 42.0,
        "margin_util_pct": 6.0,
        "best_funding_ann_pct": 12.6,
        "equity_usd": 0.0,
        "venue_count": 1,
        "plain_english": "On-chain EVM liquidity paired with HyperCore for atomic cross-domain arbitrage.",
    },
    {
        "id": "solana_jito",
        "label": "Solana Jito",
        "short_label": "SOL",
        "role": "Atomic Bundle DEX",
        "category": "mev_dex",
        "status": "SIM_READY",
        "latency_ms": 38.0,
        "margin_util_pct": 5.0,
        "best_funding_ann_pct": 15.1,
        "equity_usd": 0.0,
        "venue_count": 1,
        "plain_english": "Atomic bundle simulation route for zero-inventory DEX price dislocations.",
    },
    {
        "id": "ccxt_cluster",
        "label": "CCXT 100+ Cluster",
        "short_label": "CCXT",
        "role": "Global Venue Scanner",
        "category": "discovery_cluster",
        "status": "DISCOVERED",
        "latency_ms": 68.0,
        "margin_util_pct": 0.0,
        "best_funding_ann_pct": 16.5,
        "equity_usd": 0.0,
        "venue_count": 108,
        "plain_english": "Offline discovery catalog scanning 100+ exchanges for liquidity and carry gaps.",
    },
)

_VENUE_ALIASES: Dict[str, str] = {
    "apex": "apex_core",
    "apex_core": "apex_core",
    "core": "apex_core",
    "hl": "hyperliquid",
    "hyperliquid": "hyperliquid",
    "hypercore": "hyperliquid",
    "ifx": "intafaced",
    "intafaced": "intafaced",
    "binance": "binance",
    "bin": "binance",
    "bybit": "bybit",
    "byb": "bybit",
    "okx": "okx",
    "deribit": "deribit",
    "dbt": "deribit",
    "hyperevm": "hyperevm",
    "hyper_evm": "hyperevm",
    "hevm": "hyperevm",
    "solana": "solana_jito",
    "solana_jito": "solana_jito",
    "jito": "solana_jito",
    "sol": "solana_jito",
    "ccxt": "ccxt_cluster",
    "ccxt_cluster": "ccxt_cluster",
    "ccxt_100": "ccxt_cluster",
}

_DEFAULT_SLEEVES: Tuple[Dict[str, Any], ...] = (
    {
        "id": "funding_carry",
        "name": "Funding & Basis Carry",
        "status": "LIVE",
        "role": "Carry",
        "plain_english": "Collects steady perpetual funding payments while hedging market direction.",
        "risk_budget_share": 0.24,
        "regime_affinity": ["CALM_CARRY", "CHOPPY_MEAN_REVERT"],
        "sharpe": 1.85,
        "color_token": "acid",
    },
    {
        "id": "trend_vol_target",
        "name": "Trend & Vol-Targeted Momentum",
        "status": "LIVE",
        "role": "Trend",
        "plain_english": "Captures multi-day price trends and scales exposure down when volatility jumps.",
        "risk_budget_share": 0.20,
        "regime_affinity": ["TRENDING_MOMENTUM"],
        "sharpe": 1.42,
        "color_token": "cyan",
    },
    {
        "id": "intafaced_house_mm",
        "name": "Intafaced House Market Maker",
        "status": "PAPER",
        "role": "Market Making",
        "plain_english": "Quotes tight bid and ask prices with inventory skew to earn the spread safely.",
        "risk_budget_share": 0.14,
        "regime_affinity": ["CALM_CARRY", "CHOPPY_MEAN_REVERT"],
        "sharpe": 1.65,
        "color_token": "info",
    },
    {
        "id": "cross_venue_arb",
        "name": "Cross-Venue Funding & Basis Arb",
        "status": "SHADOW",
        "role": "Cross-Venue Arb",
        "plain_english": "Pairs long and short perpetuals across venues to harvest funding rate gaps.",
        "risk_budget_share": 0.14,
        "regime_affinity": ["CALM_CARRY", "TRENDING_MOMENTUM"],
        "sharpe": 1.72,
        "color_token": "warn",
    },
    {
        "id": "causal_pca_statarb",
        "name": "Causal PCA Stat-Arb",
        "status": "SHADOW",
        "role": "Stat Arb",
        "plain_english": "Trades relative mispricings across correlated coins while staying market-neutral.",
        "risk_budget_share": 0.10,
        "regime_affinity": ["CHOPPY_MEAN_REVERT", "CALM_CARRY"],
        "sharpe": 1.28,
        "color_token": "violet",
    },
    {
        "id": "atomic_cross_domain",
        "name": "HyperEVM & Solana Atomic Arb",
        "status": "SIM_READY",
        "role": "Atomic MEV",
        "plain_english": "Simulates zero-inventory atomic arbitrage across HyperEVM and Solana routes.",
        "risk_budget_share": 0.06,
        "regime_affinity": ["TRENDING_MOMENTUM", "STRESS_LIQUIDATION"],
        "sharpe": 1.55,
        "color_token": "amber",
    },
    {
        "id": "vol_dispersion_fade",
        "name": "Vol Dispersion & Liquidation Fade",
        "status": "SIM_READY",
        "role": "Vol Dispersion",
        "plain_english": "Steps into forced liquidation dislocations once panic selling exhausts itself.",
        "risk_budget_share": 0.06,
        "regime_affinity": ["STRESS_LIQUIDATION", "CHOPPY_MEAN_REVERT"],
        "sharpe": 1.35,
        "color_token": "down",
    },
    {
        "id": "tail_vol_defense",
        "name": "Tail Defense & Vol Overlay",
        "status": "LIVE",
        "role": "Tail Defense",
        "plain_english": "Cuts gross risk automatically during crash regimes to preserve account equity.",
        "risk_budget_share": 0.06,
        "regime_affinity": ["STRESS_LIQUIDATION"],
        "sharpe": 0.95,
        "color_token": "soft",
    },
)

DEFAULT_GLOSSARY: Tuple[Dict[str, str], ...] = (
    {
        "term": "Gross Leverage",
        "plain_english": (
            "Total size of all long and short positions divided by your equity. "
            "1.5x means $1.50 of total market exposure for every $1.00 of capital."
        ),
    },
    {
        "term": "Net Exposure",
        "plain_english": (
            "Long positions minus short positions. Near 0% means the portfolio is "
            "market-neutral and does not depend on crypto prices going up or down."
        ),
    },
    {
        "term": "Margin Utilization",
        "plain_english": (
            "How much of your collateral is currently locked to hold open trades. "
            "Keeping this under 50% leaves a thick safety buffer against volatility."
        ),
    },
    {
        "term": "Annualized Carry",
        "plain_english": (
            "Estimated yearly yield earned from perpetual funding and basis spreads "
            "if current rates persist, before price fluctuations."
        ),
    },
    {
        "term": "Max Drawdown",
        "plain_english": (
            "The largest peak-to-trough drop in account value over the measured window. "
            "Smaller drawdowns indicate tighter risk control."
        ),
    },
    {
        "term": "Sharpe Ratio",
        "plain_english": (
            "Return earned per unit of volatility. Above 1.0 is solid; above 2.0 is "
            "exceptional institutional consistency."
        ),
    },
    {
        "term": "Crash Exit",
        "plain_english": (
            "Automatic emergency de-risking threshold or share of positions moved to "
            "safety when tail-risk alarms trigger."
        ),
    },
    {
        "term": "Halt State",
        "plain_english": (
            "Master circuit breaker. When active, new risk-increasing orders are blocked "
            "until the operator verifies balances and explicitly clears the halt."
        ),
    },
)


# --------------------------------------------------------------------------- pure numeric helpers
def _finite_float(val: Any) -> Optional[float]:
    """Convert ``val`` to a finite Python float, rejecting bools, NaN, and +/-Inf."""
    if val is None or isinstance(val, bool):
        return None
    try:
        out = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(out):
        return None
    return 0.0 if out == 0.0 else out


def _clamp(val: float, lo: float, hi: float) -> float:
    return lo if val < lo else (hi if val > hi else val)


def _round_clean(val: Optional[float], ndigits: int = 2) -> Optional[float]:
    if val is None or not math.isfinite(val):
        return None
    r = round(val, ndigits)
    return 0.0 if r == 0.0 else r


def _slug(raw: Any) -> str:
    txt = str(raw or "").strip().lower()
    cleaned = "".join(ch if ch.isalnum() else "_" for ch in txt)
    while "__" in cleaned:
        cleaned = cleaned.replace("__", "_")
    return cleaned.strip("_")


def _canon_venue_id(raw: Any) -> str:
    key = _slug(raw)
    return _VENUE_ALIASES.get(key, key)


def _norm_status(raw: Any, default: str = "SHADOW") -> str:
    txt = str(raw or "").strip().upper().replace("-", "_").replace(" ", "_")
    mapping = {
        "LIVE": "LIVE",
        "CONNECTED": "LIVE",
        "ACTIVE": "LIVE",
        "MAINNET": "LIVE",
        "PRODUCTION": "LIVE",
        "SHADOW": "SHADOW",
        "MONITOR": "SHADOW",
        "READ_ONLY": "SHADOW",
        "PAPER": "PAPER",
        "TESTNET": "PAPER",
        "SANDBOX": "PAPER",
        "SIM": "SIM_READY",
        "SIM_READY": "SIM_READY",
        "SIMULATED": "SIM_READY",
        "READY": "SIM_READY",
        "DISCOVERED": "DISCOVERED",
        "CATALOG": "DISCOVERED",
        "SCANNER": "DISCOVERED",
    }
    if txt in mapping:
        return mapping[txt]
    return default if default in VALID_VENUE_STATUSES else "SHADOW"


def _norm_sleeve_status(raw: Any, default: str = "SHADOW") -> str:
    txt = str(raw or "").strip().upper().replace("-", "_").replace(" ", "_")
    mapping = {
        "LIVE": "LIVE",
        "ACTIVE": "LIVE",
        "RUNNING": "LIVE",
        "TESTNET": "TESTNET",
        "PAPER": "PAPER",
        "SHADOW": "SHADOW",
        "SIM": "SIM_READY",
        "SIM_READY": "SIM_READY",
        "SIMULATED": "SIM_READY",
        "PAUSED": "PAUSED",
        "HALTED": "PAUSED",
        "OFF": "PAUSED",
        "RESEARCH": "RESEARCH",
        "IDEA": "RESEARCH",
        "CANDIDATE": "RESEARCH",
    }
    return mapping.get(txt, default)


def _norm_pct_value(val: Any, assume_fraction_below_one: bool = False) -> Optional[float]:
    num = _finite_float(val)
    if num is None:
        return None
    if assume_fraction_below_one and -1.0 <= num <= 1.0:
        return num * 100.0
    return num


def _is_halted(halt_state: Any) -> Tuple[bool, str]:
    """Normalize diverse halt_state representations into ``(is_halted, label)``."""
    if halt_state is None or halt_state is False:
        return False, "ACTIVE"
    if halt_state is True:
        return True, "HALTED"
    if isinstance(halt_state, (int, float)) and not isinstance(halt_state, bool):
        return (halt_state != 0), ("HALTED" if halt_state != 0 else "ACTIVE")
    txt = str(halt_state).strip()
    up = txt.upper()
    if not up or up in ("OK", "NONE", "CLEAR", "NORMAL", "ACTIVE", "RUNNING", "FALSE", "0", "ARMED", "LIVE"):
        return False, "ACTIVE"
    return True, up


# --------------------------------------------------------------------------- 1. Venue Constellation
def _apply_venue_override(node: Dict[str, Any], raw: Mapping[str, Any]) -> None:
    """Merge safe telemetry overrides from an external mapping into a venue node."""
    if "label" in raw and isinstance(raw["label"], str) and raw["label"].strip():
        node["label"] = raw["label"].strip()
    if "role" in raw and isinstance(raw["role"], str) and raw["role"].strip():
        node["role"] = raw["role"].strip()
    if "plain_english" in raw and isinstance(raw["plain_english"], str) and raw["plain_english"].strip():
        node["plain_english"] = raw["plain_english"].strip()
    if "status" in raw and raw["status"] is not None:
        node["status"] = _norm_status(raw["status"], default=node["status"])

    lat = _finite_float(raw.get("latency_ms", raw.get("rtt_ms")))
    if lat is not None and lat >= 0.0:
        node["latency_ms"] = _round_clean(lat, 1)

    margin_raw = raw.get("margin_util_pct")
    if margin_raw is not None:
        mval = _finite_float(margin_raw)
    else:
        mval = _norm_pct_value(raw.get("margin_util"), assume_fraction_below_one=True)
    if mval is not None:
        node["margin_util_pct"] = _round_clean(_clamp(mval, 0.0, 100.0), 1)

    fund_pct = _finite_float(
        raw.get("best_funding_ann_pct", raw.get("funding_ann_pct", raw.get("funding_apr_pct")))
    )
    if fund_pct is None and "funding_ann" in raw:
        fund_pct = _norm_pct_value(raw.get("funding_ann"), assume_fraction_below_one=True)
    if fund_pct is not None:
        node["best_funding_ann_pct"] = _round_clean(_clamp(fund_pct, -500.0, 500.0), 2)

    eq = _finite_float(raw.get("equity_usd", raw.get("balance_usd", raw.get("equity"))))
    if eq is not None and eq >= 0.0:
        node["equity_usd"] = _round_clean(eq, 2)

    vc = _finite_float(raw.get("venue_count", raw.get("exchange_count", raw.get("discovered_count"))))
    if vc is not None and vc >= 1.0:
        node["venue_count"] = int(round(vc))


def _iter_venue_entries(container: Any) -> List[Tuple[str, Mapping[str, Any]]]:
    """Extract ``(venue_id, mapping)`` entries from dict or list inputs safely."""
    out: List[Tuple[str, Mapping[str, Any]]] = []
    if isinstance(container, Mapping):
        for k, v in container.items():
            if isinstance(v, Mapping):
                out.append((_canon_venue_id(v.get("id", v.get("venue", v.get("name", k)))), v))
    elif isinstance(container, Sequence) and not isinstance(container, (str, bytes)):
        for item in container:
            if isinstance(item, Mapping):
                vid = _canon_venue_id(item.get("id", item.get("venue", item.get("name", ""))))
                if vid:
                    out.append((vid, item))
    return out


def build_venue_constellation(
    cross_venue_matrix: Optional[Mapping[str, Any]] = None,
    ccxt_summary: Optional[Mapping[str, Any]] = None,
    treasury_summary: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a JSON-safe hub-and-spoke multi-venue constellation graph payload.

    Places ``"APEX / Intafaced Core"`` at the hub connected to Hyperliquid,
    Intafaced, Binance, Bybit, OKX, Deribit, HyperEVM, Solana Jito, and the
    CCXT 100+ Cluster, enriched with status, latency, margin utilization,
    annualized funding rates, and directed funding/basis arbitrage flow edges.
    """
    nodes_by_id: Dict[str, Dict[str, Any]] = {}
    ordered_ids: List[str] = []

    for base in _DEFAULT_VENUES:
        rec = dict(base)
        rec["is_hub"] = False
        nodes_by_id[rec["id"]] = rec
        ordered_ids.append(rec["id"])

    raw_edges: List[Dict[str, Any]] = []

    # 1. Merge cross_venue_matrix (venues + explicit opportunities/edges)
    if isinstance(cross_venue_matrix, Mapping):
        venue_container = cross_venue_matrix.get("venues")
        if venue_container is None:
            # Support direct {venue_name: {...}} maps when no wrapper key exists
            reserved = {"edges", "opportunities", "pairs", "flows", "summary", "hub"}
            direct = {k: v for k, v in cross_venue_matrix.items() if k not in reserved and isinstance(v, Mapping)}
            if direct:
                venue_container = direct
        for vid, vdata in _iter_venue_entries(venue_container):
            if not vid or vid == "apex_core":
                continue
            if vid not in nodes_by_id:
                label = str(vdata.get("label", vdata.get("name", vid))).strip() or vid
                nodes_by_id[vid] = {
                    "id": vid,
                    "label": label,
                    "short_label": label[:4].upper(),
                    "role": str(vdata.get("role", "Connected Venue")).strip() or "Connected Venue",
                    "category": str(vdata.get("category", "cex")).strip() or "cex",
                    "status": "SHADOW",
                    "latency_ms": 35.0,
                    "margin_util_pct": 0.0,
                    "best_funding_ann_pct": 0.0,
                    "equity_usd": 0.0,
                    "venue_count": 1,
                    "plain_english": "External execution venue linked to the APEX routing matrix.",
                    "is_hub": False,
                }
                ordered_ids.append(vid)
            _apply_venue_override(nodes_by_id[vid], vdata)

        for edge_key in ("edges", "opportunities", "pairs", "flows"):
            items = cross_venue_matrix.get(edge_key)
            if isinstance(items, Sequence) and not isinstance(items, (str, bytes)):
                for item in items:
                    if not isinstance(item, Mapping):
                        continue
                    src = _canon_venue_id(item.get("source", item.get("long_venue", item.get("buy_venue", ""))))
                    dst = _canon_venue_id(item.get("target", item.get("short_venue", item.get("sell_venue", ""))))
                    if not src or not dst or src == dst:
                        continue
                    if src not in nodes_by_id or dst not in nodes_by_id:
                        continue
                    spread = _finite_float(
                        item.get("spread_ann_pct", item.get("net_ann_pct", item.get("apr_pct")))
                    )
                    if spread is None:
                        dec_spread = _finite_float(
                            item.get("net_ann_edge", item.get("gross_ann_spread", item.get("spread_ann")))
                        )
                        if dec_spread is not None:
                            spread = dec_spread * 100.0 if abs(dec_spread) <= 3.0 else dec_spread
                    if spread is None:
                        continue
                    spread = _round_clean(_clamp(abs(spread), 0.0, 500.0), 2) or 0.0
                    src_label = nodes_by_id[src]["label"]
                    dst_label = nodes_by_id[dst]["label"]
                    coin = str(item.get("coin", item.get("symbol", ""))).strip()
                    kind = str(item.get("kind", "funding_arb")).strip() or "funding_arb"
                    prefix = f"{coin} " if coin else ""
                    default_dir = f"{prefix}Long {src_label} / Short {dst_label} (+{spread:.1f}% APR)"
                    dir_label = str(item.get("direction_label", "")).strip() or default_dir
                    raw_edges.append(
                        {
                            "source": src,
                            "target": dst,
                            "spread_ann_pct": spread,
                            "direction_label": dir_label,
                            "kind": kind,
                            "active": bool(item.get("active", item.get("accepted", spread >= 2.0))),
                        }
                    )

    # 2. Merge ccxt_summary into the CCXT 100+ Cluster node (and optional venue entries)
    if isinstance(ccxt_summary, Mapping):
        ccxt_node = nodes_by_id["ccxt_cluster"]
        count = _finite_float(
            ccxt_summary.get(
                "discovered_count",
                ccxt_summary.get("exchange_count", ccxt_summary.get("total_exchanges", ccxt_summary.get("count"))),
            )
        )
        if count is not None and count >= 1.0:
            n_exch = int(round(count))
            ccxt_node["venue_count"] = n_exch
            ccxt_node["label"] = f"CCXT {n_exch}+ Cluster" if n_exch >= 100 else f"CCXT {n_exch} Cluster"
        lat = _finite_float(ccxt_summary.get("avg_latency_ms", ccxt_summary.get("latency_ms")))
        if lat is not None and lat >= 0.0:
            ccxt_node["latency_ms"] = _round_clean(lat, 1)
        bf = _finite_float(ccxt_summary.get("best_funding_ann_pct", ccxt_summary.get("top_funding_ann_pct")))
        if bf is not None:
            ccxt_node["best_funding_ann_pct"] = _round_clean(_clamp(bf, -500.0, 500.0), 2)
        if "status" in ccxt_summary and ccxt_summary["status"] is not None:
            ccxt_node["status"] = _norm_status(ccxt_summary["status"], default="DISCOVERED")
        if "venues" in ccxt_summary:
            for vid, vdata in _iter_venue_entries(ccxt_summary["venues"]):
                if vid in nodes_by_id:
                    _apply_venue_override(nodes_by_id[vid], vdata)

    # 3. Merge treasury_summary (margin utilization & equity balances)
    core_margin_override: Optional[float] = None
    total_equity_override: Optional[float] = None
    if isinstance(treasury_summary, Mapping):
        total_equity_override = _finite_float(
            treasury_summary.get("total_equity_usd", treasury_summary.get("total_usd"))
        )
        cm = _finite_float(treasury_summary.get("margin_util_pct", treasury_summary.get("total_margin_util_pct")))
        if cm is None and "margin_util" in treasury_summary:
            cm = _norm_pct_value(treasury_summary.get("margin_util"), assume_fraction_below_one=True)
        if cm is not None:
            core_margin_override = _round_clean(_clamp(cm, 0.0, 100.0), 1)
        for vkey in ("venues", "allocations", "balances"):
            if vkey in treasury_summary:
                for vid, vdata in _iter_venue_entries(treasury_summary[vkey]):
                    if vid in nodes_by_id:
                        _apply_venue_override(nodes_by_id[vid], vdata)

    # 4. Derive realistic directed funding/basis arbitrage flow edges if none were supplied
    if not raw_edges:
        hl_f = nodes_by_id["hyperliquid"]["best_funding_ann_pct"]
        bin_f = nodes_by_id["binance"]["best_funding_ann_pct"]
        byb_f = nodes_by_id["bybit"]["best_funding_ann_pct"]
        okx_f = nodes_by_id["okx"]["best_funding_ann_pct"]
        ifx_f = nodes_by_id["intafaced"]["best_funding_ann_pct"]
        hevm_f = nodes_by_id["hyperevm"]["best_funding_ann_pct"]
        sol_f = nodes_by_id["solana_jito"]["best_funding_ann_pct"]
        dbt_f = nodes_by_id["deribit"]["best_funding_ann_pct"]

        candidate_pairs = (
            ("binance", "hyperliquid", abs(hl_f - bin_f) or 8.8, "funding_arb"),
            ("bybit", "hyperliquid", abs(hl_f - byb_f) or 7.2, "funding_arb"),
            ("okx", "intafaced", abs(ifx_f - okx_f) or 4.4, "mm_hedge"),
            ("hyperevm", "hyperliquid", abs(hl_f - hevm_f) or 5.8, "cross_domain"),
            ("deribit", "binance", abs(bin_f - dbt_f) or 3.6, "basis_arb"),
            ("solana_jito", "hyperliquid", abs(hl_f - sol_f) or 3.3, "basis_arb"),
        )
        for a, b, sp, kind in candidate_pairs:
            fa = nodes_by_id[a]["best_funding_ann_pct"]
            fb = nodes_by_id[b]["best_funding_ann_pct"]
            src, dst = (a, b) if fa <= fb else (b, a)
            spread_val = _round_clean(_clamp(sp, 0.5, 500.0), 2) or 0.5
            s_lbl = nodes_by_id[src]["label"]
            d_lbl = nodes_by_id[dst]["label"]
            if kind == "cross_domain":
                d_text = f"Atomic {s_lbl} -> {d_lbl} (+{spread_val:.1f}% APR)"
            elif kind == "mm_hedge":
                d_text = f"MM Hedge {s_lbl} -> {d_lbl} (+{spread_val:.1f}% APR)"
            else:
                d_text = f"Long {s_lbl} / Short {d_lbl} (+{spread_val:.1f}% APR)"
            raw_edges.append(
                {
                    "source": src,
                    "target": dst,
                    "spread_ann_pct": spread_val,
                    "direction_label": d_text,
                    "kind": kind,
                    "active": spread_val >= 3.0,
                }
            )

    # Deduplicate & sort edges by spread descending
    seen_pairs: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for edge in raw_edges:
        key = (edge["source"], edge["target"])
        prev = seen_pairs.get(key)
        if prev is None or edge["spread_ann_pct"] > prev["spread_ann_pct"]:
            seen_pairs[key] = edge
    edges = sorted(seen_pairs.values(), key=lambda e: (-e["spread_ann_pct"], e["source"], e["target"]))

    # 5. Build Hub node ("APEX / Intafaced Core")
    spoke_nodes = [nodes_by_id[vid] for vid in ordered_ids]
    active_margins = [n["margin_util_pct"] for n in spoke_nodes if n["status"] in ("LIVE", "PAPER", "SHADOW")]
    avg_margin = (
        core_margin_override
        if core_margin_override is not None
        else (_round_clean(sum(active_margins) / len(active_margins), 1) if active_margins else 0.0)
    )
    latencies = [n["latency_ms"] for n in spoke_nodes if n["latency_ms"] is not None]
    avg_lat = _round_clean(sum(latencies) / len(latencies), 1) if latencies else 0.0
    best_funding = max((n["best_funding_ann_pct"] for n in spoke_nodes), default=0.0)
    total_eq = (
        _round_clean(max(0.0, total_equity_override), 2)
        if total_equity_override is not None
        else _round_clean(sum(n["equity_usd"] for n in spoke_nodes), 2)
    )

    live_count = sum(1 for n in spoke_nodes if n["status"] == "LIVE")
    paper_count = sum(1 for n in spoke_nodes if n["status"] == "PAPER")
    shadow_count = sum(1 for n in spoke_nodes if n["status"] == "SHADOW")
    sim_count = sum(1 for n in spoke_nodes if n["status"] == "SIM_READY")
    disc_count = sum(1 for n in spoke_nodes if n["status"] == "DISCOVERED")

    hub_status = "LIVE" if live_count > 0 else ("PAPER" if paper_count > 0 else "SHADOW")
    hub_node: Dict[str, Any] = {
        "id": "apex_core",
        "label": "APEX / Intafaced Core",
        "short_label": "APEX",
        "role": "Unified Risk & Routing Hub",
        "category": "hub",
        "status": hub_status,
        "latency_ms": _round_clean(min((n["latency_ms"] for n in spoke_nodes if n["latency_ms"] > 0), default=10.0), 1),
        "margin_util_pct": avg_margin,
        "best_funding_ann_pct": _round_clean(best_funding, 2),
        "equity_usd": total_eq,
        "venue_count": len(spoke_nodes),
        "is_hub": True,
        "plain_english": (
            "Central APEX risk engine, smart order router, and Intafaced market-making core "
            "coordinating exposure across every connected venue."
        ),
    }

    best_spread = edges[0]["spread_ann_pct"] if edges else 0.0
    ccxt_exchanges = nodes_by_id["ccxt_cluster"]["venue_count"]
    summary_text = (
        f"{live_count} live, {paper_count} paper, {shadow_count} shadow, and {sim_count} sim-ready "
        f"venues linked to APEX Core (+{best_spread:.1f}% APR top cross-venue spread)."
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "hub": hub_node,
        "nodes": [hub_node] + spoke_nodes,
        "edges": edges,
        "summary": {
            "total_venues": len(spoke_nodes),
            "live_count": live_count,
            "paper_count": paper_count,
            "shadow_count": shadow_count,
            "sim_ready_count": sim_count,
            "discovered_count": disc_count,
            "ccxt_discovered_exchanges": ccxt_exchanges,
            "best_spread_ann_pct": _round_clean(best_spread, 2),
            "avg_latency_ms": avg_lat,
            "total_margin_util_pct": avg_margin,
            "plain_english": summary_text,
        },
    }


# --------------------------------------------------------------------------- 2. Regime & Strategy DNA
def _infer_regime_probs(port_analytics: Optional[Mapping[str, Any]]) -> Dict[str, float]:
    """Resolve or causally infer a normalized 4-state regime probability distribution."""
    # Explicit probability dictionary takes priority
    if isinstance(port_analytics, Mapping):
        raw_probs = port_analytics.get("regime_probs") or port_analytics.get("regimes")
        if isinstance(raw_probs, Mapping):
            parsed: Dict[str, float] = {}
            for r_id in REGIME_ORDER:
                val = _finite_float(raw_probs.get(r_id, raw_probs.get(r_id.lower())))
                parsed[r_id] = max(0.0, val) if val is not None else 0.0
            total = sum(parsed.values())
            if total > 1e-12:
                return {k: parsed[k] / total for k in REGIME_ORDER}

    # Baseline calm institutional mix when no telemetry is supplied
    if not isinstance(port_analytics, Mapping) or not port_analytics:
        return {
            "CALM_CARRY": 0.48,
            "TRENDING_MOMENTUM": 0.24,
            "CHOPPY_MEAN_REVERT": 0.19,
            "STRESS_LIQUIDATION": 0.09,
        }

    # Causal heuristic inference from portfolio/market telemetry
    ann_vol = _finite_float(port_analytics.get("ann_vol", port_analytics.get("realized_vol")))
    if ann_vol is not None and ann_vol > 3.0:
        ann_vol = ann_vol / 100.0
    ann_vol = 0.22 if ann_vol is None else _clamp(abs(ann_vol), 0.0, 3.0)

    dd = _finite_float(port_analytics.get("current_dd", port_analytics.get("max_dd")))
    if dd is not None and abs(dd) > 1.0:
        dd = dd / 100.0
    dd_mag = 0.03 if dd is None else _clamp(abs(dd), 0.0, 1.0)

    sharpe = _finite_float(port_analytics.get("sharpe"))
    sharpe = 1.4 if sharpe is None else _clamp(sharpe, -5.0, 10.0)

    trend_strength = _finite_float(port_analytics.get("trend_strength", port_analytics.get("momentum_score")))
    trend_strength = 0.35 if trend_strength is None else _clamp(abs(trend_strength), 0.0, 1.0)

    liq_stress = _finite_float(port_analytics.get("liq_stress", port_analytics.get("vpin")))
    liq_stress = 0.15 if liq_stress is None else _clamp(liq_stress, 0.0, 1.0)

    stress_score = 0.08 + 2.4 * max(0.0, dd_mag - 0.06) + 0.9 * max(0.0, ann_vol - 0.40) + 0.65 * max(0.0, liq_stress - 0.45)
    calm_score = 0.45 + 0.8 * max(0.0, 0.30 - ann_vol) + 0.12 * max(0.0, sharpe) - 1.2 * dd_mag
    trend_score = 0.22 + 0.75 * trend_strength + 0.08 * max(0.0, sharpe - 0.5)
    chop_score = 0.20 + 0.55 * max(0.0, 0.45 - trend_strength) + 0.35 * _clamp(ann_vol - 0.15, 0.0, 0.35)

    # Boost explicitly named active regime hint if supplied
    hint = str(port_analytics.get("active_regime", port_analytics.get("regime", ""))).strip().upper()
    scores = {
        "CALM_CARRY": max(0.02, calm_score),
        "TRENDING_MOMENTUM": max(0.02, trend_score),
        "STRESS_LIQUIDATION": max(0.02, stress_score),
        "CHOPPY_MEAN_REVERT": max(0.02, chop_score),
    }
    if hint in scores:
        scores[hint] += 1.25

    total = sum(scores.values())
    return {k: scores[k] / total for k in REGIME_ORDER}


def _normalize_sleeves(strategy_inventory: Any) -> List[Dict[str, Any]]:
    """Convert raw strategy inventory input into clean normalized DNA sleeve records."""
    palette = ("acid", "cyan", "info", "warn", "violet", "amber", "down", "soft")

    if strategy_inventory is None:
        raw_list: List[Mapping[str, Any]] = list(_DEFAULT_SLEEVES)
    elif isinstance(strategy_inventory, Mapping):
        if "sleeves" in strategy_inventory and isinstance(strategy_inventory["sleeves"], Sequence):
            raw_list = [x for x in strategy_inventory["sleeves"] if isinstance(x, Mapping)]
        elif "rows" in strategy_inventory and isinstance(strategy_inventory["rows"], Mapping):
            raw_list = [
                dict(v, id=k, name=v.get("name", k))
                for k, v in strategy_inventory["rows"].items()
                if isinstance(v, Mapping)
            ]
        else:
            raw_list = [
                dict(v, id=k, name=v.get("name", k))
                for k, v in strategy_inventory.items()
                if isinstance(v, Mapping)
            ]
    elif isinstance(strategy_inventory, Sequence) and not isinstance(strategy_inventory, (str, bytes)):
        raw_list = [x for x in strategy_inventory if isinstance(x, Mapping)]
    else:
        raw_list = list(_DEFAULT_SLEEVES)

    if not raw_list:
        return []

    sleeves: List[Dict[str, Any]] = []
    for idx, item in enumerate(raw_list):
        name = str(item.get("name", item.get("label", item.get("id", f"Sleeve {idx + 1}")))).strip()
        if not name:
            name = f"Sleeve {idx + 1}"
        sid = _slug(item.get("id", name)) or f"sleeve_{idx + 1}"
        status = _norm_sleeve_status(item.get("status", item.get("stage", "SHADOW")))
        role = str(item.get("role", item.get("family", item.get("category", "Alpha")))).strip() or "Alpha"
        summary = str(
            item.get(
                "plain_english",
                item.get("summary", item.get("description", f"{role} strategy sleeve managed under APEX risk limits.")),
            )
        ).strip()
        if not summary:
            summary = f"{role} strategy sleeve managed under APEX risk limits."

        share_raw = _finite_float(
            item.get("risk_budget_share", item.get("risk_share", item.get("weight", item.get("allocation"))))
        )
        if share_raw is None:
            pct_raw = _finite_float(item.get("risk_budget_pct", item.get("share_pct")))
            share_raw = (pct_raw / 100.0) if pct_raw is not None else 1.0
        share_raw = max(0.0, share_raw)

        sharpe = _finite_float(item.get("sharpe"))
        affinity_raw = item.get("regime_affinity", [])
        affinity = (
            [str(r).upper() for r in affinity_raw if str(r).upper() in REGIME_ORDER]
            if isinstance(affinity_raw, Sequence) and not isinstance(affinity_raw, (str, bytes))
            else []
        )
        color = str(item.get("color_token", "")).strip() or palette[idx % len(palette)]

        sleeves.append(
            {
                "id": sid,
                "name": name,
                "status": status,
                "role": role,
                "plain_english": summary,
                "risk_budget_share": share_raw,
                "risk_budget_pct": 0.0,
                "regime_affinity": affinity,
                "sharpe": _round_clean(sharpe, 2),
                "color_token": color,
            }
        )

    total_share = sum(s["risk_budget_share"] for s in sleeves)
    if total_share <= 1e-12:
        eq_share = 1.0 / len(sleeves)
        for s in sleeves:
            s["risk_budget_share"] = _round_clean(eq_share, 4) or 0.0
            s["risk_budget_pct"] = _round_clean(eq_share * 100.0, 1) or 0.0
    else:
        for s in sleeves:
            norm = s["risk_budget_share"] / total_share
            s["risk_budget_share"] = _round_clean(norm, 4) or 0.0
            s["risk_budget_pct"] = _round_clean(norm * 100.0, 1) or 0.0

    return sleeves


def build_regime_dna_payload(
    port_analytics: Optional[Mapping[str, Any]] = None,
    strategy_inventory: Any = None,
) -> Dict[str, Any]:
    """Build the 4-state Market Regime ribbon and Strategy Sleeve DNA payload.

    Returns strictly JSON-safe probabilities summing to 1.0 across
    ``CALM_CARRY``, ``TRENDING_MOMENTUM``, ``STRESS_LIQUIDATION``, and
    ``CHOPPY_MEAN_REVERT``, plus every strategy sleeve's status, role,
    plain-English 1-line summary, and normalized risk budget share.
    """
    probs = _infer_regime_probs(port_analytics)
    active_regime = max(REGIME_ORDER, key=lambda r: probs[r])

    regimes: List[Dict[str, Any]] = []
    for r_id in REGIME_ORDER:
        meta = _REGIME_META[r_id]
        p = probs[r_id]
        regimes.append(
            {
                "id": r_id,
                "label": meta["label"],
                "short_label": meta["short_label"],
                "probability": _round_clean(p, 4) or 0.0,
                "pct": _round_clean(p * 100.0, 1) or 0.0,
                "color_token": meta["color_token"],
                "plain_english": meta["plain_english"],
                "active": r_id == active_regime,
            }
        )

    sleeves = _normalize_sleeves(strategy_inventory)
    active_count = sum(1 for s in sleeves if s["status"] in ("LIVE", "PAPER", "TESTNET", "SHADOW"))
    dominant_role = max(sleeves, key=lambda s: s["risk_budget_share"])["role"] if sleeves else "None"

    # Effective number of independent sleeves (inverse Herfindahl index normalized to 0..100)
    hhi = sum(s["risk_budget_share"] ** 2 for s in sleeves) if sleeves else 1.0
    eff_n = (1.0 / hhi) if hhi > 1e-12 else 0.0
    div_score = _round_clean(_clamp((eff_n / max(1, len(sleeves))) * 100.0, 0.0, 100.0), 1) if sleeves else 0.0

    active_meta = _REGIME_META[active_regime]
    conf_pct = _round_clean(probs[active_regime] * 100.0, 1) or 0.0

    return {
        "schema_version": SCHEMA_VERSION,
        "active_regime": active_regime,
        "regime_confidence_pct": conf_pct,
        "regime_headline": f"{active_meta['label']} ({conf_pct:.0f}%): {active_meta['plain_english']}",
        "regimes": regimes,
        "sleeves": sleeves,
        "sleeve_summary": {
            "total_sleeves": len(sleeves),
            "active_count": active_count,
            "total_risk_budget_pct": _round_clean(sum(s["risk_budget_pct"] for s in sleeves), 1) or 0.0,
            "dominant_role": dominant_role,
            "diversification_score": div_score,
        },
    }


# --------------------------------------------------------------------------- 3. Plain-English Brief
# Display ceiling for annualized carry; readings beyond it are clamped AND flagged (never presented as yield).
CARRY_DISPLAY_CEILING_PCT = 500.0
# Annualized carry above this magnitude is an annualized short-window funding spike, not a sustainable yield.
CARRY_PLAUSIBLE_MAX_PCT = 100.0
# docs/GROUND_TRUTH.md "high Sharpe is a bug until proven": headline Sharpe >= 3.0 is unverified without DSR/PBO.
HIGH_SHARPE_UNVERIFIED = 3.0
# Thin-sample floor (benchmark certifier CONDITIONAL cap below 30 bars).
MIN_SHARPE_WINDOW_DAYS = 30
# Any data-quality flag caps the health score below the "A" band (no A/A+ on clamped or unverified inputs).
FLAGGED_SCORE_CAP = 79
UNMEASURED_BOOK = "UNMEASURED"


def _brief_text(val: Any, max_len: int = 120) -> Optional[str]:
    if not isinstance(val, str):
        return None
    s = " ".join(val.split())
    return s[:max_len] if s else None


TOP_PROFIT_WAVE35C_WINNERS: Tuple[str, ...] = (
    "SPOT_PERP_BASIS_CARRY_DN",
    "XYZ_WEEKEND_GAP_FADE_FILTERED",
    "BVOL_VRP_SHORT_STRADDLE_HEDGED",
    "GOLD_PAXG_TREND_CARRY",
    "MACRO_ETF_RISK_PARITY_TREND",
    "TOKEN_UNLOCK_CLIFF_SHORT_HEDGED",
    "FUNDING_CARRY_BINANCE_RANKED_FUSED",
)


def build_mainnet_execution_policy(snapshot: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Viewer-safe 2026-12-02 Owner Directive policy block with honest wiring & cap truth.

    Exposes zero secret paths, zero filenames, zero wallet addresses, and zero external URLs.
    Distinguishes the active wired Hyperliquid mainnet loop (per-coin cap ``cap_usd * MAX_COIN``)
    from the 7 unwired Wave 51-53 multi-venue fleet rails (``BUILT · DISARMED · NOT WIRED TO A
    LIVE ENTRY POINT``, where the ``$15-$50`` micro-canary cap applies).
    """
    snap = snapshot if isinstance(snapshot, Mapping) else {}
    testnet_retired = bool(snap.get("testnet_retired", False))
    zero_testnet_detours = bool(snap.get("zero_testnet_detours", False))
    unwired_status = "BUILT · DISARMED · NOT WIRED TO A LIVE ENTRY POINT"
    return {
        "schema": MAINNET_EXECUTION_POLICY_SCHEMA,
        "policy_date": "2026-12-02",
        "execution_modes": ["PAPER", "LIVE_MAINNET"],
        "strict_paper_and_mainnet_only": True,
        "testnet_retired": testnet_retired,
        "zero_testnet_detours": zero_testnet_detours,
        "all_7_rails_mainnet_ready": False,
        "seven_rail_fleet_status": unwired_status,
        "live_rails_total": 7,
        "live_rails_wired_to_entry_point": 0,
        "all_16_pillars_mainnet_ready": False,
        "pillars_total": 16,
        "all_12_master_engines_mainnet_ready": False,
        "master_engines_total": 12,
        "active_wired_live_entry_points": ["hyperliquid_mainnet_loop"],
        "hl_mainnet_per_coin_cap_rule": "cap_usd * MAX_COIN",
        "micro_canary_scope": "UNWIRED_7_RAIL_FLEET_RUNTIME_ONLY",
        "mt5_live_authorized": True,
        "mt5_display_venue": "icmarkets_mt5",
        "mt5_display_label": "IC Markets MT5 (Live Real · Disarmed · Unwired)",
        "micro_canary_min_usd": 15,
        "micro_canary_default_usd": 25,
        "micro_canary_max_usd": 50,
        "all_rails_disarmed_by_default": True,
        "viewer_safe": True,
        "label": f"PAPER + LIVE MAINNET POLICY · 7 FLEET RAILS {unwired_status}",
        "top_profit_wave35c_winners": list(TOP_PROFIT_WAVE35C_WINNERS),
        "top_profit_wave35c_count": len(TOP_PROFIT_WAVE35C_WINNERS),
        "top_profit_status": (
            f"{unwired_status} ($15-$50 fleet runtime micro-canary; "
            "active HL mainnet loop per-coin cap is cap_usd * MAX_COIN)"
        ),
        "plain_english": (
            "Owner policy targets PAPER ($0 shadow dry-run) and LIVE MAINNET. All 7 multi-venue fleet rails "
            "(including IC Markets MT5), 16 pillars, 12 Master Profit Engines, and 7 Top-Profit Wave 35-C "
            f"winners are {unwired_status}. The $15-$50/order micro-canary applies only to the unwired "
            "7-rail fleet runtime; the active wired Hyperliquid mainnet loop caps each coin at "
            "cap_usd * MAX_COIN and ships disarmed."
        ),
    }


STAGE1_FLEET_SUMMARY_SCHEMA = "apex.cockpit.stage1_fleet_summary.v1"
# Static Stage 1 catalog facts (apex.app.war_room_data.STAGE1_FLEET_CATALOG; a test pins these two numbers to it).
STAGE1_CATALOG_TOTAL_SLEEVES = 14
STAGE1_CATALOG_LIVE_SIGNER_READY = 12
_STAGE1_COUNT_MAX = 10_000


def _s1_count(val: Any) -> Optional[int]:
    return val if type(val) is int and 0 <= val <= _STAGE1_COUNT_MAX else None


def _s1_flag(val: Any) -> Optional[bool]:
    return val if type(val) is bool else None


def build_stage1_fleet_summary(stage1_live_fleet: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Compact Executive-Cockpit view of the Wave 59 Stage 1 live fleet (pure, no I/O, viewer-safe).

    Accepts the payload of ``apex.app.war_room_data.build_stage1_live_fleet`` or its bare ``summary``. Only allowlisted
    integers and booleans are copied out; anything else (strings, floats, bools posing as counts, out-of-range values) reads
    ``None``, and the two catalog counts fall back to the static catalog. Without a payload the runtime counts are ``None``.
    """
    src = stage1_live_fleet if isinstance(stage1_live_fleet, Mapping) else None
    summary: Optional[Mapping[str, Any]] = None
    if src is not None:
        inner = src.get("summary")
        summary = inner if isinstance(inner, Mapping) else (src if "total_sleeves" in src else None)

    if summary is None:
        return {
            "schema": STAGE1_FLEET_SUMMARY_SCHEMA,
            "available": False,
            "source": "NOT_LOADED",
            "viewer_safe": True,
            "total_sleeves": STAGE1_CATALOG_TOTAL_SLEEVES,
            "live_signer_ready_count": STAGE1_CATALOG_LIVE_SIGNER_READY,
            "armed_count": None,
            "halted_count": None,
            "unknown_count": None,
            "global_halt_active": None,
            "gas_breached_count": None,
            "pending_journal_total": None,
            "signer_locks_active": None,
            "launch_lock_verified_files": None,
            "launch_lock_locked_file_count": None,
            "drift_blocked": None,
            "m2_preserved": None,
            "runtime_available": None,
            "status_tone": "info",
            "headline": (
                f"Stage 1 fleet telemetry is not loaded in this view; {STAGE1_CATALOG_LIVE_SIGNER_READY}/"
                f"{STAGE1_CATALOG_TOTAL_SLEEVES} sleeves carry a live signer in code and ship disarmed."
            ),
        }

    total = _s1_count(summary.get("total_sleeves")) or STAGE1_CATALOG_TOTAL_SLEEVES
    ready = _s1_count(summary.get("live_signer_ready_count"))
    if ready is None or ready > total:
        ready = STAGE1_CATALOG_LIVE_SIGNER_READY
    armed = _s1_count(summary.get("armed_count"))
    halted = _s1_count(summary.get("halted_count"))
    unknown = _s1_count(summary.get("unknown_count"))
    gas_breached = _s1_count(summary.get("gas_breached_count"))
    pending = _s1_count(summary.get("pending_journal_total"))
    global_halt = _s1_flag(summary.get("global_halt_active"))
    runtime_available = _s1_flag(summary.get("runtime_available"))

    measured = any(v is not None for v in (armed, halted, unknown, gas_breached))
    if runtime_available is False or unknown or gas_breached:
        tone = "bad"
    elif global_halt or halted or pending:
        tone = "warn"
    elif runtime_available is True and measured:
        tone = "ok"
    else:
        tone = "info"

    def _n(val: Optional[int]) -> str:
        return "?" if val is None else str(val)

    if runtime_available is False:
        headline = (f"Stage 1 runtime telemetry is unavailable (failed closed); {ready}/{total} sleeves carry a live "
                    f"signer in code.")
    elif global_halt:
        headline = (f"Stage 1: GLOBAL HALT active · {_n(halted)}/{total} sleeves halted · {_n(armed)} armed · "
                    f"{ready}/{total} live-signer ready.")
    else:
        headline = (f"Stage 1: {ready}/{total} sleeves live-signer ready · {_n(armed)} armed · {_n(halted)} halted · "
                    f"{_n(gas_breached)} gas-floor alerts.")
    return {
        "schema": STAGE1_FLEET_SUMMARY_SCHEMA,
        "available": True,
        "source": "war_room.stage1_live_fleet",
        "viewer_safe": True,
        "total_sleeves": total,
        "live_signer_ready_count": ready,
        "armed_count": armed,
        "halted_count": halted,
        "unknown_count": unknown,
        "global_halt_active": global_halt,
        "gas_breached_count": gas_breached,
        "pending_journal_total": pending,
        "signer_locks_active": _s1_count(summary.get("signer_locks_active")),
        "launch_lock_verified_files": _s1_count(summary.get("launch_lock_verified_files")),
        "launch_lock_locked_file_count": _s1_count(summary.get("launch_lock_locked_file_count")),
        "drift_blocked": _s1_flag(summary.get("drift_blocked")),
        "m2_preserved": _s1_flag(summary.get("m2_preserved")),
        "runtime_available": runtime_available,
        "status_tone": tone,
        "headline": headline,
    }


def explain_portfolio_plain_english(snapshot: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Transform technical portfolio/risk telemetry into a 5-second plain-English brief.

    Accepts ``gross``, ``net``, ``margin_util``, ``carry_ann_pct``, ``max_dd_pct``,
    ``sharpe``, ``halt_state``, and ``crash_exit_pct`` (plus common aliases) and
    returns a structured JSON-safe dict with ``headline``, ``health_grade``
    (``A+`` / ``A`` / ``B`` / ``C`` / ``D``, or ``N/A`` for an unmeasured book), ``bullets``, and ``next_action``.

    Honest-telemetry mode (v19): when the snapshot carries ``book_status`` the narrator never substitutes ``0.0``
    for an absent gauge. Missing gross / net / margin / drawdown / carry are reported as *not measured*, earn no
    score bonus, and are listed in ``metrics.unmeasured``. ``book_status == "UNMEASURED"`` (no active book) yields
    ``health_grade = "N/A"`` and ``health_score = None``. In every mode, carry beyond the +/-500 % display ceiling
    is flagged as clamped, carry beyond +/-100 % is flagged as a short-window outlier, and Sharpe >= 3.0 or measured
    over fewer than 30 days is flagged as unverified; any flag removes the matching bonus and caps the score at 79.
    """
    snap = snapshot if isinstance(snapshot, Mapping) else {}

    book_status = _brief_text(snap.get("book_status"), 48)
    book_status = book_status.upper() if book_status else None
    honest = book_status is not None
    book_label = _brief_text(snap.get("book_label"), 140)
    regime = _brief_text(snap.get("regime"), 48)
    carry_source = _brief_text(snap.get("carry_source"), 120)
    record_source = _brief_text(snap.get("record_source"), 96)
    unmeasured: List[str] = []

    gross_v = _finite_float(snap.get("gross", snap.get("gross_leverage", snap.get("leverage"))))
    gross_measured = gross_v is not None
    gross = 0.0 if gross_v is None else max(0.0, gross_v)

    net_v = _finite_float(snap.get("net", snap.get("net_exposure", snap.get("net_leverage"))))
    net_measured = net_v is not None
    net = 0.0 if net_v is None else net_v

    margin_measured = True
    if "margin_util_pct" in snap and _finite_float(snap.get("margin_util_pct")) is not None:
        margin_util_pct = _clamp(_finite_float(snap.get("margin_util_pct")) or 0.0, 0.0, 100.0)
    else:
        raw_mu = _finite_float(snap.get("margin_util", snap.get("margin_ratio")))
        if raw_mu is None:
            margin_util_pct = 0.0
            margin_measured = False
        elif 0.0 <= raw_mu <= 1.0:
            margin_util_pct = raw_mu * 100.0
        else:
            margin_util_pct = _clamp(raw_mu, 0.0, 100.0)

    carry_raw = _finite_float(snap.get("carry_ann_pct", snap.get("carry_apr", snap.get("funding_ann_pct"))))
    if carry_raw is None and "carry_ann" in snap:
        carry_raw = _norm_pct_value(snap.get("carry_ann"), assume_fraction_below_one=True)
    carry_measured = carry_raw is not None
    carry_ann_pct = 0.0 if carry_raw is None else _clamp(carry_raw, -CARRY_DISPLAY_CEILING_PCT, CARRY_DISPLAY_CEILING_PCT)
    carry_clamped = carry_raw is not None and abs(carry_raw) > CARRY_DISPLAY_CEILING_PCT
    carry_outlier = carry_raw is not None and abs(carry_raw) > CARRY_PLAUSIBLE_MAX_PCT

    raw_dd = _finite_float(snap.get("max_dd_pct"))
    if raw_dd is None and "max_dd" in snap:
        raw_dd = _norm_pct_value(snap.get("max_dd"), assume_fraction_below_one=True)
    dd_measured = raw_dd is not None
    max_dd_pct = 0.0 if raw_dd is None else _clamp(abs(raw_dd), 0.0, 100.0)

    sharpe_raw = _finite_float(snap.get("sharpe"))
    sharpe = _clamp(sharpe_raw, -20.0, 20.0) if sharpe_raw is not None else None
    win_v = _finite_float(snap.get("sharpe_window_days", snap.get("history_days")))
    sharpe_window_days = int(win_v) if (win_v is not None and win_v >= 0.0) else None
    sharpe_short_window = (
        sharpe is not None and sharpe_window_days is not None and sharpe_window_days < MIN_SHARPE_WINDOW_DAYS
    )
    sharpe_high = sharpe is not None and sharpe >= HIGH_SHARPE_UNVERIFIED
    sharpe_clamped = sharpe_raw is not None and abs(sharpe_raw) > 20.0
    sharpe_unverified = sharpe_short_window or sharpe_high or sharpe_clamped

    raw_crash = _finite_float(snap.get("crash_exit_pct", snap.get("crash_exit")))
    if raw_crash is None:
        crash_exit_pct = 0.0
    elif 0.0 < raw_crash <= 1.0 and "crash_exit_pct" not in snap:
        crash_exit_pct = raw_crash * 100.0
    else:
        crash_exit_pct = _clamp(abs(raw_crash), 0.0, 100.0)

    halted, halt_label = _is_halted(snap.get("halt_state", snap.get("halted")))

    if honest:
        for name, ok in (
            ("gross", gross_measured),
            ("net", net_measured),
            ("margin_util_pct", margin_measured),
            ("carry_ann_pct", carry_measured),
            ("max_dd_pct", dd_measured),
            ("sharpe", sharpe is not None),
        ):
            if not ok:
                unmeasured.append(name)

    data_origin_raw = _brief_text(snap.get("data_origin"), 48)
    data_origin_norm = data_origin_raw.lower() if data_origin_raw else None
    is_stale_snap = snap.get("is_stale") is True or snap.get("stale") is True
    stale_feed_v = _finite_float(snap.get("stale_feed_count"))
    stale_feed_count = max(0, int(stale_feed_v)) if stale_feed_v is not None else 0
    is_simulated_snap = (
        snap.get("is_simulated") is True
        or (data_origin_norm in ("offline_sample", "offline_fixture", "simulated", "sample", "fixture"))
    )
    sim_fix_v = _finite_float(snap.get("simulated_fixture_count"))
    simulated_fixture_count = max(0, int(sim_fix_v)) if sim_fix_v is not None else 0

    flags: List[str] = []
    if carry_clamped:
        flags.append("CARRY_CLAMPED_AT_DISPLAY_CEILING")
    elif carry_outlier:
        flags.append("CARRY_SHORT_WINDOW_OUTLIER")
    if sharpe_clamped:
        flags.append("SHARPE_CLAMPED")
    if sharpe_high:
        flags.append("SHARPE_UNVERIFIED_HIGH_SHARPE_IS_A_BUG")
    if sharpe_short_window:
        flags.append("SHARPE_SHORT_WINDOW")
    if is_stale_snap or stale_feed_count > 0:
        flags.append("STALE_FEED_SNAPSHOT")
    if is_simulated_snap:
        flags.append("SIMULATED_FIXTURE_SOURCE")

    # In honest mode an absent gauge earns no bonus and no penalty (it is not silently treated as "perfect").
    use_margin = margin_measured or not honest
    use_dd = dd_measured or not honest
    use_gross = gross_measured or not honest
    use_net = net_measured or not honest
    use_carry = carry_measured or not honest

    # --- Deterministic institutional scoring (0..100) ---
    score = 88.0

    # Margin utilization buffer
    if use_margin:
        if margin_util_pct < 30.0:
            score += 5.0
        elif margin_util_pct < 55.0:
            score += 0.0
        elif margin_util_pct < 75.0:
            score -= 16.0
        else:
            score -= 38.0

    # Drawdown discipline
    if use_dd:
        if max_dd_pct <= 5.0:
            score += 5.0
        elif max_dd_pct <= 10.0:
            score -= 6.0
        elif max_dd_pct <= 18.0:
            score -= 22.0
        else:
            score -= 42.0

    # Gross leverage discipline
    if use_gross:
        if gross <= 2.0:
            score += 3.0
        elif gross <= 3.5:
            score -= 7.0
        elif gross <= 5.0:
            score -= 20.0
        else:
            score -= 34.0

    # Net directional concentration
    abs_net = abs(net)
    if use_net:
        if abs_net <= 0.20:
            score += 2.0
        elif abs_net <= 0.50:
            score -= 5.0
        else:
            score -= 14.0

    # Risk-adjusted return consistency (Sharpe) — unverified Sharpe earns no bonus
    if sharpe is not None and not sharpe_unverified:
        if sharpe >= 1.8:
            score += 6.0
        elif sharpe >= 1.0:
            score += 2.0
        elif sharpe >= 0.3:
            score -= 5.0
        else:
            score -= 16.0

    # Carry tailwind vs funding drag — clamped / outlier carry earns no bonus
    if use_carry:
        if carry_ann_pct >= 8.0 and not carry_outlier:
            score += 3.0
        elif carry_ann_pct < 0.0:
            score -= 10.0

    # Active crash exit / defensive de-risking
    if crash_exit_pct >= 50.0:
        score -= 18.0
    elif crash_exit_pct >= 20.0:
        score -= 8.0

    health_score: Optional[int] = int(round(_clamp(score, 0.0, 100.0)))
    if flags and health_score is not None:
        health_score = min(health_score, FLAGGED_SCORE_CAP)

    book_unmeasured = book_status == UNMEASURED_BOOK

    if halted:
        health_score = min(health_score or 0, 25)
        grade = "D"
        tone = "bad"
    elif book_unmeasured:
        health_score = None
        grade = "N/A"
        tone = "info"
    elif health_score >= 92:
        grade = "A+"
        tone = "ok"
    elif health_score >= 80:
        grade = "A"
        tone = "ok"
    elif health_score >= 66:
        grade = "B"
        tone = "info"
    elif health_score >= 48:
        grade = "C"
        tone = "warn"
    else:
        grade = "D"
        tone = "bad"

    # --- Plain-English Headline ---
    if halted:
        headline = (
            f"Trading is paused ({halt_label}) to protect capital; no new risk-increasing "
            f"orders can fire until cleared."
        )
    elif book_unmeasured:
        headline = (
            "No active book is loaded, so leverage, margin and drawdown are unmeasured and no health "
            "grade is issued."
        )
    elif grade == "A+":
        headline = (
            "The desk is in peak institutional health: low leverage, deep margin cushion, "
            "and strong risk-adjusted carry."
        )
    elif grade == "A":
        headline = (
            "The desk is healthy and well-balanced with controlled drawdown and comfortable "
            "collateral headroom."
        )
    elif grade == "B":
        headline = (
            "The portfolio is operating normally with a couple of risk gauges worth keeping "
            "an eye on."
        )
    elif grade == "C":
        headline = (
            "Risk pressure is elevated — margin usage, leverage, or drawdown is stretched "
            "and should be trimmed."
        )
    else:
        headline = (
            "Critical risk stress detected — tighten exposure immediately and verify exchange "
            "protective stops."
        )
    if flags and not halted and not book_unmeasured:
        headline += " Some readings are flagged as clamped or unverified, so the grade is capped."

    # --- Crisp 1-Sentence Plain-English Bullets ---
    bullets: List[str] = []
    book_suffix = f" ({book_label})" if book_label else ""

    # 1. Exposure & Market Neutrality
    net_pct = net * 100.0 if abs(net) <= 2.0 else net
    if honest and not gross_measured:
        bullets.append(
            "Gross leverage is not measured because no active book is loaded, so no exposure claim is made."
            if book_unmeasured
            else "Gross leverage is not measured for this book, so no exposure claim is made."
        )
    elif honest and not net_measured:
        bullets.append(
            f"Positions total {gross:.2f}x gross leverage{book_suffix}; net directional exposure is not "
            f"measured for this book."
        )
    elif gross < 0.05:
        bullets.append(
            "The book is flat in cash right now (0.00x leverage), carrying zero active market risk."
        )
    elif abs_net <= 0.15:
        bullets.append(
            f"Positions total {gross:.2f}x gross leverage and are nearly market-neutral "
            f"({net_pct:+.1f}% net), so returns rely on strategy edge rather than guessing market direction."
        )
    elif net > 0.0:
        bullets.append(
            f"Positions total {gross:.2f}x gross leverage with a {net_pct:+.1f}% net long tilt, "
            f"meaning a broad market rally helps while a selloff creates drag."
        )
    else:
        bullets.append(
            f"Positions total {gross:.2f}x gross leverage with a {net_pct:+.1f}% net short tilt, "
            f"which cushions market drops but lags during sharp rallies."
        )

    # 2. Margin Buffer
    free_buffer = max(0.0, 100.0 - margin_util_pct)
    if honest and not margin_measured:
        bullets.append(
            "Margin utilization is not measured (no account margin feed for this book), so no "
            "collateral-buffer claim is made."
        )
    elif margin_util_pct < 35.0:
        bullets.append(
            f"Margin usage is a comfortable {margin_util_pct:.1f}%, leaving {free_buffer:.1f}% "
            f"free collateral as a thick shock absorber."
        )
    elif margin_util_pct < 65.0:
        bullets.append(
            f"Margin usage sits at {margin_util_pct:.1f}% ({free_buffer:.1f}% free buffer) — "
            f"healthy for normal markets, though large swings warrant watching."
        )
    else:
        bullets.append(
            f"Margin usage is stretched at {margin_util_pct:.1f}% (only {free_buffer:.1f}% free "
            f"buffer left), raising liquidation risk if volatility spikes."
        )

    # 3. Carry / Income Engine (clamped / outlier readings are flagged, never presented as yield)
    src_txt = f" from the {carry_source}" if carry_source else ""
    if honest and not carry_measured:
        bullets.append("Carry is not measured right now (no funding-spread reading on disk).")
    elif carry_clamped:
        bullets.append(
            f"The carry reading{src_txt} is {carry_raw:+.1f}% annualized, beyond the ±{CARRY_DISPLAY_CEILING_PCT:.0f}% "
            f"display ceiling, so it is shown clamped and flagged as a short-window funding spike, not a sustainable yield."
        )
    elif carry_outlier:
        bullets.append(
            f"The carry reading{src_txt} of {carry_ann_pct:+.1f}% annualized is an outlier (beyond "
            f"±{CARRY_PLAUSIBLE_MAX_PCT:.0f}%) from annualizing a short funding window; treat it as unverified, "
            f"not as expected income."
        )
    elif carry_ann_pct >= 5.0:
        bullets.append(
            f"Funding and basis carry are earning an estimated +{carry_ann_pct:.1f}% annualized "
            f"tailwind just for holding hedged inventory."
        )
    elif carry_ann_pct >= 0.0:
        bullets.append(
            f"Carry yield is modest at +{carry_ann_pct:.1f}% annualized, so directional and "
            f"spread strategies are doing most of the work."
        )
    else:
        bullets.append(
            f"Funding is currently a cost of {carry_ann_pct:.1f}% annualized — verify that "
            f"expected strategy alpha outweighs the negative carry drag."
        )

    # 4. Drawdown & Sharpe Quality
    if sharpe is None:
        sharpe_txt = "Sharpe pending more history"
    elif sharpe_unverified:
        reasons: List[str] = []
        if sharpe_high or sharpe_clamped:
            reasons.append(f"at or above the {HIGH_SHARPE_UNVERIFIED:.1f} high-Sharpe-is-a-bug bar")
        if sharpe_short_window:
            reasons.append(f"measured over only {sharpe_window_days} days (< {MIN_SHARPE_WINDOW_DAYS})")
        sharpe_txt = f"Sharpe {sharpe:.2f} UNVERIFIED: " + " and ".join(reasons) + ", pending DSR/PBO confirmation"
    else:
        sharpe_txt = f"Sharpe {sharpe:.2f}"
    if record_source:
        sharpe_txt += f"; source: {record_source}"
    if honest and not dd_measured:
        bullets.append(f"Drawdown is not measured for this book ({sharpe_txt}).")
    elif max_dd_pct <= 6.0:
        bullets.append(
            f"Peak-to-trough drawdown is tightly contained at -{max_dd_pct:.1f}% ({sharpe_txt}), "
            f"well inside institutional comfort limits."
        )
    elif max_dd_pct <= 14.0:
        bullets.append(
            f"Peak-to-trough drawdown stands at -{max_dd_pct:.1f}% ({sharpe_txt}); keep risk "
            f"scaling active until equity recovers toward highs."
        )
    else:
        bullets.append(
            f"Drawdown has reached -{max_dd_pct:.1f}% ({sharpe_txt}), signaling meaningful "
            f"strategy or regime stress that requires defensive sizing."
        )

    # 5. Circuit Breakers & Crash Exit Protection
    if halted:
        bullets.append(
            f"Master circuit breaker is engaged ({halt_label}), blocking new risk while "
            f"protective controls remain active."
        )
    elif crash_exit_pct >= 20.0:
        bullets.append(
            f"Crash-exit defense has de-risked {crash_exit_pct:.1f}% of exposure to shield "
            f"the account during turbulence."
        )
    elif crash_exit_pct > 0.0:
        bullets.append(
            f"Automated crash-exit protection is armed (currently {crash_exit_pct:.1f}% engaged) "
            f"with no trading halt active."
        )
    else:
        bullets.append(
            "All circuit breakers are green and automated crash-exit guards are standing by "
            "with zero emergency exits triggered."
        )

    # 6. Regime (honest mode only, when the allocator reports one)
    if honest and regime and not book_unmeasured:
        bullets.append(f"The allocator currently reads the market regime as {regime}.")

    # --- Clear Operational Next Action ---
    if halted:
        next_action = (
            "Inspect the halt reason, reconcile open exchange positions and stops, and clear "
            "the halt only after every check is green."
        )
    elif book_unmeasured:
        next_action = (
            "Load or start a book (paper shadow or testnet) so leverage, margin and drawdown can be measured "
            "before any health grade is issued."
        )
    elif (use_margin and margin_util_pct >= 70.0) or (use_gross and gross > 4.0):
        next_action = (
            "Scale gross leverage down until margin utilization drops below 45% to restore "
            "a wide safety buffer."
        )
    elif (use_dd and max_dd_pct >= 15.0) or crash_exit_pct >= 50.0:
        next_action = (
            "Stay in defensive sizing, review which strategy sleeve drove the drawdown, "
            "and wait for volatility to normalize before adding risk."
        )
    elif use_carry and carry_ann_pct < 0.0:
        next_action = (
            "Review negative-carry legs and rotate capital toward venues with positive "
            "net funding spreads."
        )
    elif flags:
        next_action = (
            "Treat the flagged carry / Sharpe readings as unverified until a longer forward window, DSR and "
            "PBO confirm them; do not size up on them."
        )
    elif grade in ("A+", "A"):
        next_action = (
            "Hold steady — keep automated stops and funding monitors running with no manual "
            "intervention needed."
        )
    else:
        next_action = (
            "Monitor margin utilization and regime shifts closely; trim the highest-volatility "
            "sleeve if drawdown widens."
        )

    def _m(val: float, ndigits: int, measured: bool) -> Optional[float]:
        return _round_clean(val, ndigits) if (measured or not honest) else None

    return {
        "schema_version": SCHEMA_VERSION,
        "headline": headline,
        "health_grade": grade,
        "health_score": health_score,
        "status_tone": tone,
        "bullets": bullets,
        "next_action": next_action,
        "book_status": book_status or "LEGACY_SNAPSHOT",
        "data_quality_flags": flags,
        "mainnet_execution_policy": build_mainnet_execution_policy(snapshot),
        "stage1_fleet_summary": build_stage1_fleet_summary(
            snap.get("stage1_live_fleet") if isinstance(snap.get("stage1_live_fleet"), Mapping) else snap.get("stage1_fleet_summary")
        ),
        "telemetry_health": {
            "data_origin": data_origin_norm or ("offline_sample" if is_simulated_snap else "unknown"),
            "is_stale": bool(is_stale_snap or stale_feed_count > 0),
            "stale_feed_count": stale_feed_count,
            "is_simulated": is_simulated_snap,
            "simulated_fixture_count": simulated_fixture_count,
            "quarantined_fixtures_separated": bool(simulated_fixture_count > 0 and not is_simulated_snap),
            "live_telemetry_verified": bool(
                not is_stale_snap and stale_feed_count == 0 and not is_simulated_snap and not book_unmeasured
            ),
        },
        "metrics": {
            "gross": _m(gross, 2, gross_measured),
            "net": _m(net, 3, net_measured),
            "margin_util_pct": _m(margin_util_pct, 1, margin_measured),
            "carry_ann_pct": _m(carry_ann_pct, 2, carry_measured),
            "carry_raw_ann_pct": _round_clean(carry_raw, 2) if carry_raw is not None else None,
            "carry_clamped": carry_clamped,
            "carry_outlier": carry_outlier,
            "max_dd_pct": _m(max_dd_pct, 2, dd_measured),
            "sharpe": _round_clean(sharpe, 2),
            "sharpe_window_days": sharpe_window_days,
            "sharpe_unverified": sharpe_unverified,
            "halt_state": halt_label,
            "halted": halted,
            "crash_exit_pct": _round_clean(crash_exit_pct, 1),
            "book_status": book_status or "LEGACY_SNAPSHOT",
            "book_label": book_label,
            "regime": regime,
            "unmeasured": unmeasured,
        },
        "glossary": [dict(item) for item in DEFAULT_GLOSSARY],
    }
