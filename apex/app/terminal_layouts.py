"""Institutional Workspace Layout Presets, Read-Only Smart Alert Evaluator, and Plain-English Glossary.

Why
---
APEX Terminal serves distinct institutional roles — managing partners checking 5-second health,
active multi-chart traders, Intafaced market-making & cross-venue arb quants, risk/governance
officers, and strictly read-only family-office / LP investors. Each role needs a clean one-click
workspace preset, deterministic read-only telemetry alerts, and crisp 1-sentence human explanations
of institutional concepts.

Safety & architecture contract (stdlib-only, strictly read-only, offline)
-------------------------------------------------------------------------
- Pure Python standard library only (zero third-party imports, zero network or disk I/O).
- Strictly read-only: ``evaluate_alert_rules`` NEVER submits, modifies, or cancels orders.
  Every evaluation record explicitly carries ``"action_taken": "none_read_only"``.
- Deterministic & JSON-safe: no wall-clock ``time.time()`` calls inside the evaluator,
  defensive copies on preset/glossary accessors, and zero ``NaN`` / ``±Inf`` outputs.

Smart Alert Rule Evaluator specification
----------------------------------------
Supported condition types (``SUPPORTED_ALERT_TYPES``):
  1. ``price_above``       : ``observed > threshold`` (clears when ``observed <= threshold - hysteresis``)
  2. ``price_below``       : ``observed < threshold`` (clears when ``observed >= threshold + hysteresis``)
  3. ``funding_ann_above`` : ``observed > threshold`` (annualised funding rate, decimal or pct consistent with snapshot)
  4. ``funding_ann_below`` : ``observed < threshold``
  5. ``spread_bp_above``   : ``observed > threshold`` (cross-venue or bid-ask spread in basis points)
  6. ``drawdown_above``    : ``abs(observed) > abs(threshold)`` (handles both ``-0.08`` and ``0.08`` drawdown conventions)
  7. ``obi_extreme``       : ``abs(observed) >= abs(threshold)`` (order-book imbalance in ``[-1, 1]``)
  8. ``adl_high``          : ``observed >= threshold`` (ADL priority quantile/rank, e.g. 0..5 or 0..1)

Hysteresis & cooldown state machine:
  - ``hysteresis`` (>= 0, default 0): deadband that latches an active alert until the observed value
    recovers cleanly past ``threshold ∓ hysteresis``. While latched inside the deadband or re-breaching
    without clearing, duplicate edge alerts are suppressed (``status="hysteresis_hold"``).
  - ``cooldown_s`` (>= 0, default 0): minimum seconds after ``last_triggered_ts`` before the rule
    may trigger another notification (``status="cooldown"`` with ``cooldown_remaining_s``).
"""
from __future__ import annotations

import copy
import math
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- 1. Institutional Workspace Layout Presets
WORKSPACE_PRESET_IDS: Tuple[str, ...] = (
    "executive",
    "pro_trader",
    "mm_arb_desk",
    "risk_officer",
    "family_office_lp",
)

DEFAULT_WORKSPACE = "executive"

WORKSPACE_PRESETS: Dict[str, Dict[str, Any]] = {
    "executive": {
        "id": "executive",
        "label": "Executive Brief",
        "short_label": "Executive",
        "audience": "Founders, CIOs & Managing Partners",
        "summary": (
            "Plain-English 5-second health check, portfolio NAV, P&L trajectory, "
            "what needs attention right now, and one-click LP tear sheet."
        ),
        "default_route": "#/home/overview",
        "default_theme": "obsidian-acid",
        "read_only_friendly": True,
        "force_read_only": False,
        "density": "comfortable",
        "layout_grid": "executive-brief",
        "panes": [
            {
                "id": "health_5s",
                "title": "5-Second System Health",
                "widget": "health_strip",
                "route": "#/home/overview",
                "span": "full",
                "plain_help": "Green/amber/red summary of feeds, runners, and risk limits in plain English.",
            },
            {
                "id": "nav_pnl",
                "title": "NAV & Live P&L",
                "widget": "nav_kpi_strip",
                "route": "#/home/overview",
                "span": "wide",
                "plain_help": "Total capital, 24h/7d/YTD return, and active capital deployed across books.",
            },
            {
                "id": "attention",
                "title": "What Needs Attention",
                "widget": "attention_queue",
                "route": "#/home/overview",
                "span": "side",
                "plain_help": "Actionable exceptions only — quiet when every guard and venue is healthy.",
            },
            {
                "id": "port_strip",
                "title": "Institutional PORT Metrics",
                "widget": "port_metrics_grid",
                "route": "#/trade/performance",
                "span": "full",
                "plain_help": "CAGR, Sharpe, Sortino, Calmar, Max DD, VaR/CVaR 95%, Profit Factor, Win Rate, and Beta.",
            },
            {
                "id": "lp_tearsheet",
                "title": "Monthly Returns & LP Tear Sheet",
                "widget": "monthly_heatmap",
                "route": "#/treasury/licensing",
                "span": "full",
                "plain_help": "Calendar return heatmap and print/PDF-ready executive tear sheet export.",
            },
        ],
        "shortcuts": [
            "#/home/overview",
            "#/trade/performance",
            "#/risk",
            "#/treasury/licensing",
        ],
    },
    "pro_trader": {
        "id": "pro_trader",
        "label": "Pro Multi-Chart Trader",
        "short_label": "Pro Trader",
        "audience": "Active Execution & Discretionary Traders",
        "summary": (
            "TradingView multi-symbol split chart grid, L2 order-book depth ladder, "
            "live ticker watchlist, and real-time execution fills tape."
        ),
        "default_route": "#/terminal",
        "default_theme": "obsidian-acid",
        "read_only_friendly": False,
        "force_read_only": False,
        "density": "compact",
        "layout_grid": "terminal-3-pane",
        "panes": [
            {
                "id": "watchlist",
                "title": "Live Watchlist",
                "widget": "watchlist",
                "route": "#/terminal",
                "span": "left",
                "plain_help": "Live mark prices, 24h moves, funding rates, and open-position indicators.",
            },
            {
                "id": "tv_multi_chart",
                "title": "Multi-Symbol Split Chart Grid",
                "widget": "tv_multi_chart",
                "route": "#/terminal",
                "span": "center",
                "plain_help": "Interactive candlesticks with causal EMA/VWAP/Bollinger overlays and normalized multi-asset compare.",
            },
            {
                "id": "multi_compare",
                "title": "Multi-Asset Relative % Compare",
                "widget": "multi_chart_compare",
                "route": "#/terminal",
                "span": "center",
                "plain_help": "Normalized percentage return overlay comparing up to 4 symbols side by side.",
            },
            {
                "id": "l2_depth",
                "title": "L2 Depth Ladder & Imbalance",
                "widget": "l2_depth_ladder",
                "route": "#/terminal",
                "span": "right",
                "plain_help": "Cumulative bid/ask liquidity wall, micro-price, OBI, and walk-the-book slippage impact.",
            },
            {
                "id": "live_fills",
                "title": "Live Positions & Fills Tape",
                "widget": "live_fills",
                "route": "#/trade/positions",
                "span": "full",
                "plain_help": "Recent execution fills, entry/stop levels, and per-coin unrealized P&L.",
            },
        ],
        "shortcuts": [
            "#/terminal",
            "#/trade/positions",
            "#/markets/moving",
            "#/trade/closed",
        ],
    },
    "mm_arb_desk": {
        "id": "mm_arb_desk",
        "label": "Intafaced MM & Cross-Venue Arb Desk",
        "short_label": "MM & Arb",
        "audience": "Market-Making & Cross-Venue Arbitrage Quants",
        "summary": (
            "House two-sided quotes, Avellaneda-Stoikov inventory skew, cross-venue annualised spreads, "
            "smart order router, and flashloan / HyperEVM / Solana simulators."
        ),
        "default_route": "#/treasury/desk",
        "default_theme": "midnight-cyan",
        "read_only_friendly": False,
        "force_read_only": False,
        "density": "compact",
        "layout_grid": "desk-matrix",
        "panes": [
            {
                "id": "house_quotes",
                "title": "House Quotes & Inventory Skew",
                "widget": "mm_quotes_skew",
                "route": "#/treasury/desk",
                "span": "wide",
                "plain_help": "Two-sided bid/ask quotes adjusted by Avellaneda-Stoikov inventory skew and volatility.",
            },
            {
                "id": "cross_venue_spreads",
                "title": "Cross-Venue Annualised Spreads",
                "widget": "cross_venue_spreads",
                "route": "#/markets/arb",
                "span": "wide",
                "plain_help": "Net fee-adjusted funding carry and basis spreads annualised across venues.",
            },
            {
                "id": "smart_router",
                "title": "Smart Order Router & NBBO",
                "widget": "smart_router_nbbo",
                "route": "#/treasury/desk",
                "span": "half",
                "plain_help": "Consolidated multi-venue best bid/offer, liquidity share, and expected execution slippage.",
            },
            {
                "id": "chain_simulators",
                "title": "Flashloan / HyperEVM / Solana Simulators",
                "widget": "chain_arb_simulators",
                "route": "#/treasury/desk",
                "span": "half",
                "plain_help": "Read-only dry-run profit simulators accounting for gas, priority fees, and flash accounting.",
            },
            {
                "id": "spread_compare",
                "title": "Cross-Asset Relative Move Overlay",
                "widget": "multi_chart_compare",
                "route": "#/markets/arb",
                "span": "full",
                "plain_help": "Compare up to 4 correlated legs in normalized % space to spot temporary dislocations.",
            },
        ],
        "shortcuts": [
            "#/treasury/desk",
            "#/markets/arb",
            "#/terminal",
            "#/strategies/statarb",
        ],
    },
    "risk_officer": {
        "id": "risk_officer",
        "label": "Risk & Governance Officer",
        "short_label": "Risk",
        "audience": "CRO, Risk Committee & Security Engineers",
        "summary": (
            "Drawdown and margin utilization gauges, liquidation & ADL priority watch, "
            "24 OMS safety switches, kill-path acknowledgment, and cybersecurity posture."
        ),
        "default_route": "#/risk",
        "default_theme": "bloomberg-amber",
        "read_only_friendly": True,
        "force_read_only": False,
        "density": "comfortable",
        "layout_grid": "risk-governance",
        "panes": [
            {
                "id": "dd_margin_gauges",
                "title": "Drawdown & Margin Gauges",
                "widget": "drawdown_margin_gauges",
                "route": "#/risk",
                "span": "wide",
                "plain_help": "Live drawdown distance to throttle/halt caps and cross-margin utilization headroom.",
            },
            {
                "id": "liq_adl_watch",
                "title": "Liquidation & ADL Priority Watch",
                "widget": "liquidation_adl_watch",
                "route": "#/risk",
                "span": "side",
                "plain_help": "Distance to liquidation price and Hyperliquid ADL deleveraging priority per open leg.",
            },
            {
                "id": "oms_switches",
                "title": "24 OMS Safety Switches",
                "widget": "oms_safety_switches",
                "route": "#/risk",
                "span": "wide",
                "plain_help": "Status of all 24 pre-trade, rate-limit, reconciliation, and circuit-breaker guards.",
            },
            {
                "id": "kill_path_ack",
                "title": "Kill-Path Acknowledgment (HALT / FLATTEN)",
                "widget": "kill_path_ack",
                "route": "#/risk",
                "span": "side",
                "plain_help": "Verified HALT and FLATTEN flag status, acknowledgment timestamps, and audit trail.",
            },
            {
                "id": "cyber_posture",
                "title": "Cybersecurity & Access Posture",
                "widget": "cybersecurity_posture",
                "route": "#/system/status",
                "span": "full",
                "plain_help": "Token hygiene, read-only viewer isolation, CSP enforcement, and agent-wallet separation.",
            },
        ],
        "shortcuts": [
            "#/risk",
            "#/system/control",
            "#/system/status",
            "#/treasury/golive",
        ],
    },
    "family_office_lp": {
        "id": "family_office_lp",
        "label": "Family Office / LP Investor",
        "short_label": "LP",
        "audience": "Limited Partners, Family Offices & External Auditors",
        "summary": (
            "Strictly read-only verified ledger track record, Bloomberg PORT institutional metrics, "
            "12-month return heatmap, and printable executive tear sheet."
        ),
        "default_route": "#/treasury/licensing",
        "default_theme": "institutional-slate",
        "read_only_friendly": True,
        "force_read_only": True,
        "density": "spacious",
        "layout_grid": "lp-investor-report",
        "panes": [
            {
                "id": "verified_ledger",
                "title": "Verified Ledger Track Record",
                "widget": "verified_ledger_track",
                "route": "#/treasury/licensing",
                "span": "full",
                "plain_help": "Read-only reconciled NAV history with zero execution controls exposed.",
            },
            {
                "id": "port_metrics",
                "title": "Bloomberg PORT Risk & Return Metrics",
                "widget": "port_metrics_grid",
                "route": "#/treasury/licensing",
                "span": "full",
                "plain_help": "Auditable CAGR, Sharpe, Sortino, Calmar, Max DD, VaR/CVaR, Profit Factor, Win Rate, and Beta.",
            },
            {
                "id": "monthly_heatmap",
                "title": "Monthly Return Heatmap",
                "widget": "monthly_heatmap",
                "route": "#/treasury/licensing",
                "span": "full",
                "plain_help": "Color-coded 12-month plus YTD compounded calendar return table.",
            },
            {
                "id": "benchmark_compare",
                "title": "Strategy vs Benchmark Overlay",
                "widget": "multi_chart_compare",
                "route": "#/trade/performance",
                "span": "wide",
                "plain_help": "Normalized percentage growth comparing the fund against major crypto benchmarks.",
            },
            {
                "id": "printable_tearsheet",
                "title": "Printable Executive Tear Sheet",
                "widget": "printable_tearsheet",
                "route": "#/treasury/licensing",
                "span": "side",
                "plain_help": "Self-contained, redacted, print/PDF-ready investor summary.",
            },
        ],
        "shortcuts": [
            "#/treasury/licensing",
            "#/home/overview",
            "#/trade/performance",
            "#/system/guide",
        ],
    },
}

_READ_ONLY_ROLES = frozenset({
    "viewer",
    "lp",
    "lp_viewer",
    "investor",
    "family_viewer",
    "auditor",
    "readonly",
    "read_only",
    "guest",
})


def _is_read_only_role(role: Optional[str]) -> bool:
    if role is None:
        return False
    norm = str(role).strip().lower()
    if not norm:
        return True
    if norm in _READ_ONLY_ROLES:
        return True
    return ("viewer" in norm) or (norm == "lp") or norm.startswith("lp_") or norm.endswith("_lp")


def get_workspace_preset(preset_id: str) -> Dict[str, Any]:
    """Return a defensive deep copy of one named institutional workspace preset."""
    key = str(preset_id or "").strip().lower()
    if key not in WORKSPACE_PRESETS:
        raise ValueError(
            f"unknown workspace preset: {preset_id!r}; expected one of {list(WORKSPACE_PRESET_IDS)}"
        )
    return copy.deepcopy(WORKSPACE_PRESETS[key])


def list_workspace_presets(role: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return all 5 workspace presets in canonical display order, optionally annotated for a role."""
    ro = _is_read_only_role(role)
    out: List[Dict[str, Any]] = []
    for pid in WORKSPACE_PRESET_IDS:
        item = copy.deepcopy(WORKSPACE_PRESETS[pid])
        if role is not None:
            item["can_control"] = (not ro) and (not bool(item.get("force_read_only")))
            item["recommended"] = (pid == "family_office_lp") if ro else (pid == DEFAULT_WORKSPACE)
        out.append(item)
    return out


# --------------------------------------------------------------------------- 2. Plain-English Financial Glossary
REQUIRED_GLOSSARY_IDS: Tuple[str, ...] = (
    "funding_carry",
    "annualised_spread",
    "order_book_imbalance",
    "micro_price",
    "adl_priority",
    "dsr",
    "calmar_ratio",
    "var_cvar",
    "avellaneda_stoikov_skew",
    "flash_accounting",
    "kill_switch_halt_vs_flatten",
)

GLOSSARY: Dict[str, Dict[str, Any]] = {
    "funding_carry": {
        "id": "funding_carry",
        "term": "Funding Carry",
        "category": "strategy",
        "summary": (
            "Earning periodic funding payments by taking the less-crowded side of a perpetual futures "
            "contract while hedging out price movement so profit comes from the carry rate rather than direction."
        ),
        "aliases": ("carry", "funding rate carry", "perp carry"),
    },
    "annualised_spread": {
        "id": "annualised_spread",
        "term": "Annualised Spread",
        "category": "arb",
        "summary": (
            "The price or funding gap between two venues scaled to a yearly percentage rate so traders "
            "can compare short-term arbitrage opportunities on an apples-to-apples basis."
        ),
        "aliases": ("annualized spread", "apr spread", "cross-venue spread"),
    },
    "order_book_imbalance": {
        "id": "order_book_imbalance",
        "term": "Order-Book Imbalance",
        "category": "microstructure",
        "summary": (
            "A ratio from -1 to +1 comparing resting buy volume against resting sell volume near the "
            "top of the book to gauge immediate buying or selling pressure."
        ),
        "aliases": ("obi", "book imbalance", "orderbook imbalance"),
    },
    "micro_price": {
        "id": "micro_price",
        "term": "Micro-Price",
        "category": "microstructure",
        "summary": (
            "A size-weighted fair value between the best bid and best ask that tilts toward the thinner "
            "side of the order book, giving a sharper short-term estimate than the plain midpoint."
        ),
        "aliases": ("microprice", "weighted mid"),
    },
    "adl_priority": {
        "id": "adl_priority",
        "term": "ADL Priority",
        "category": "risk",
        "summary": (
            "Auto-Deleveraging rank showing how close a profitable, leveraged position is to being "
            "force-closed by an exchange if liquidated accounts exhaust the insurance fund."
        ),
        "aliases": ("adl", "auto-deleveraging", "adl quantile"),
    },
    "dsr": {
        "id": "dsr",
        "term": "DSR",
        "category": "analytics",
        "summary": (
            "Deflated Sharpe Ratio adjusts a backtest's Sharpe ratio for the number of strategy trials "
            "tested and return non-normality to estimate the odds that performance is genuine edge."
        ),
        "aliases": ("deflated sharpe ratio", "deflated sharpe"),
    },
    "calmar_ratio": {
        "id": "calmar_ratio",
        "term": "Calmar Ratio",
        "category": "analytics",
        "summary": (
            "Compound annual return divided by the worst peak-to-trough drawdown, measuring how much "
            "yearly growth a strategy delivers for every unit of worst-case pain."
        ),
        "aliases": ("calmar",),
    },
    "var_cvar": {
        "id": "var_cvar",
        "term": "VaR / CVaR",
        "category": "risk",
        "summary": (
            "Value at Risk estimates the daily loss threshold exceeded only on the worst 5% of days, "
            "while Conditional VaR measures the average loss when those extreme tail days actually hit."
        ),
        "aliases": ("var", "cvar", "expected shortfall", "value at risk"),
    },
    "avellaneda_stoikov_skew": {
        "id": "avellaneda_stoikov_skew",
        "term": "Avellaneda-Stoikov Skew",
        "category": "market_making",
        "summary": (
            "An optimal market-making adjustment that shifts bid and ask quotes away from accumulated "
            "inventory so the desk naturally sheds excess exposure without paying taker fees."
        ),
        "aliases": ("as skew", "inventory skew", "avellaneda stoikov"),
    },
    "flash_accounting": {
        "id": "flash_accounting",
        "term": "Flash Accounting",
        "category": "defi",
        "summary": (
            "A single-transaction settlement model that nets all intermediate token debits and credits "
            "in memory and transfers only the final balance delta when the transaction completes."
        ),
        "aliases": ("transient accounting", "uniswap v4 flash accounting", "flashloan accounting"),
    },
    "kill_switch_halt_vs_flatten": {
        "id": "kill_switch_halt_vs_flatten",
        "term": "Kill Switch HALT vs FLATTEN",
        "category": "safety",
        "summary": (
            "HALT freezes all new orders while leaving existing positions open for review, whereas "
            "FLATTEN actively sends reduce-only close orders to take every position back to zero."
        ),
        "aliases": ("halt vs flatten", "kill switch", "halt", "flatten"),
    },
}


def get_glossary_entry(query: str) -> Optional[Dict[str, Any]]:
    """Look up a glossary entry by canonical ID, display term, or alias (case-insensitive)."""
    needle = str(query or "").strip().lower()
    if not needle:
        return None
    if needle in GLOSSARY:
        return copy.deepcopy(GLOSSARY[needle])
    for entry in GLOSSARY.values():
        if entry["term"].lower() == needle:
            return copy.deepcopy(entry)
        for alias in entry.get("aliases", ()):
            if alias.lower() == needle:
                return copy.deepcopy(entry)
    return None


def list_glossary() -> List[Dict[str, Any]]:
    """Return all glossary entries in canonical order as JSON-safe dicts."""
    out: List[Dict[str, Any]] = []
    for gid, entry in GLOSSARY.items():
        item = copy.deepcopy(entry)
        item["aliases"] = list(entry.get("aliases", ()))
        out.append(item)
    return out


# --------------------------------------------------------------------------- 3. Smart Alert Rule Evaluator (Read-Only)
SUPPORTED_ALERT_TYPES: Tuple[str, ...] = (
    "price_above",
    "price_below",
    "funding_ann_above",
    "funding_ann_below",
    "spread_bp_above",
    "drawdown_above",
    "obi_extreme",
    "adl_high",
)
_SUPPORTED_ALERT_SET = frozenset(SUPPORTED_ALERT_TYPES)
_ALLOWED_SEVERITIES = frozenset({"info", "warn", "critical"})

_DEFAULT_SEVERITY: Dict[str, str] = {
    "price_above": "info",
    "price_below": "info",
    "funding_ann_above": "info",
    "funding_ann_below": "warn",
    "spread_bp_above": "warn",
    "drawdown_above": "critical",
    "obi_extreme": "warn",
    "adl_high": "critical",
}

_METRIC_FIELD_CANDIDATES: Dict[str, Tuple[str, ...]] = {
    "price_above": ("price", "mark_px", "mid", "last", "px"),
    "price_below": ("price", "mark_px", "mid", "last", "px"),
    "funding_ann_above": ("funding_ann", "funding_annualised", "funding_annualized", "funding_apr"),
    "funding_ann_below": ("funding_ann", "funding_annualised", "funding_annualized", "funding_apr"),
    "spread_bp_above": ("spread_bp", "spread_bps", "cross_venue_spread_bp", "arb_spread_bp"),
    "drawdown_above": ("drawdown", "current_dd", "drawdown_frac", "max_dd"),
    "obi_extreme": ("obi", "obi_1", "obi_5", "obi_20", "imbalance"),
    "adl_high": ("adl", "adl_quantile", "adl_priority", "adl_rank", "adl_score", "max_adl_quantile"),
}


def _finite_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(f):
        return None
    return 0.0 if f == 0.0 else f


def _fmt_price(v: float) -> str:
    a = abs(v)
    if a >= 1000.0:
        return f"${v:,.2f}"
    if a >= 1.0:
        return f"${v:,.4f}"
    return f"${v:.6f}"


def _fmt_pct_auto(v: float) -> str:
    """Format fractional rates (e.g. 0.08 -> 8.00%) or already-pct rates cleanly."""
    return f"{v * 100.0:.2f}%"


def _resolve_now_ts(market_snapshot: Any, now_ts: Optional[float]) -> float:
    explicit = _finite_float(now_ts)
    if explicit is not None:
        return explicit
    if isinstance(market_snapshot, Mapping):
        for k in ("ts", "timestamp", "now_ts", "as_of_ts"):
            cand = _finite_float(market_snapshot.get(k))
            if cand is not None:
                return cand
    return 0.0


def _lookup_symbol_bucket(snapshot: Mapping[str, Any], symbol: str) -> Optional[Mapping[str, Any]]:
    sym_upper = symbol.upper()
    for container_key in ("symbols", "markets", "assets", "coins"):
        bucket = snapshot.get(container_key)
        if isinstance(bucket, Mapping):
            direct = bucket.get(symbol)
            if isinstance(direct, Mapping):
                return direct
            for k, v in bucket.items():
                if isinstance(k, str) and k.upper() == sym_upper and isinstance(v, Mapping):
                    return v
    # Also accept direct top-level symbol keys like snapshot["BTC"] = {...}
    direct_top = snapshot.get(symbol)
    if isinstance(direct_top, Mapping):
        return direct_top
    for k, v in snapshot.items():
        if isinstance(k, str) and k.upper() == sym_upper and isinstance(v, Mapping):
            return v
    return None


def _extract_observed(rule_type: str, symbol: Optional[str], snapshot: Any) -> Optional[float]:
    if not isinstance(snapshot, Mapping):
        return None
    candidates = _METRIC_FIELD_CANDIDATES[rule_type]

    # When a symbol is specified, read strictly from that symbol's bucket to avoid
    # silently comparing a different asset's price or funding rate.
    if symbol:
        sym_bucket = _lookup_symbol_bucket(snapshot, symbol)
        if isinstance(sym_bucket, Mapping):
            for field in candidates:
                val = _finite_float(sym_bucket.get(field))
                if val is not None:
                    return val
        return None

    # Portfolio / global scope: check top-level snapshot, then portfolio/account/risk sub-dicts.
    for field in candidates:
        val = _finite_float(snapshot.get(field))
        if val is not None:
            return val
    for section_key in ("portfolio", "account", "risk", "metrics"):
        sec = snapshot.get(section_key)
        if isinstance(sec, Mapping):
            for field in candidates:
                val = _finite_float(sec.get(field))
                if val is not None:
                    return val
    return None


def _validate_threshold(rule_type: str, threshold: float) -> Optional[str]:
    if rule_type in ("price_above", "price_below") and threshold <= 0.0:
        return "price threshold must be strictly positive"
    if rule_type == "spread_bp_above" and threshold < 0.0:
        return "spread_bp_above threshold must be non-negative"
    if rule_type == "drawdown_above" and abs(threshold) <= 0.0:
        return "drawdown_above threshold must be non-zero"
    if rule_type == "obi_extreme":
        at = abs(threshold)
        if at <= 0.0 or at > 1.0:
            return "obi_extreme threshold must be in (0, 1]"
    if rule_type == "adl_high" and threshold < 0.0:
        return "adl_high threshold must be non-negative"
    return None


def _check_condition_and_clear(
    rule_type: str,
    observed: float,
    threshold: float,
    hysteresis: float,
) -> Tuple[bool, bool]:
    """Return ``(condition_met, cleared_hysteresis)`` for a validated rule and finite reading."""
    if rule_type in ("price_above", "funding_ann_above", "spread_bp_above"):
        met = observed > threshold
        cleared = observed <= (threshold - hysteresis)
        return met, cleared
    if rule_type in ("price_below", "funding_ann_below"):
        met = observed < threshold
        cleared = observed >= (threshold + hysteresis)
        return met, cleared
    if rule_type == "drawdown_above":
        obs_mag = abs(observed)
        thr_mag = abs(threshold)
        met = obs_mag > thr_mag
        cleared = obs_mag <= max(0.0, thr_mag - hysteresis)
        return met, cleared
    if rule_type == "obi_extreme":
        obs_mag = abs(observed)
        thr_mag = abs(threshold)
        met = obs_mag >= thr_mag
        cleared = obs_mag <= max(0.0, thr_mag - hysteresis)
        return met, cleared
    # adl_high
    met = observed >= threshold
    cleared = observed <= (threshold - hysteresis)
    return met, cleared


def _format_explanation(
    rule_type: str,
    symbol: Optional[str],
    observed: float,
    threshold: float,
    status: str,
    cooldown_remaining_s: float,
    hysteresis: float,
) -> str:
    subj = symbol if symbol else "Portfolio"

    if rule_type == "price_above":
        core = f"{subj} price {_fmt_price(observed)} vs above-{_fmt_price(threshold)} trigger"
    elif rule_type == "price_below":
        core = f"{subj} price {_fmt_price(observed)} vs below-{_fmt_price(threshold)} trigger"
    elif rule_type == "funding_ann_above":
        core = (
            f"{subj} annualised funding {_fmt_pct_auto(observed)} "
            f"vs above-{_fmt_pct_auto(threshold)} trigger"
        )
    elif rule_type == "funding_ann_below":
        core = (
            f"{subj} annualised funding {_fmt_pct_auto(observed)} "
            f"vs below-{_fmt_pct_auto(threshold)} trigger"
        )
    elif rule_type == "spread_bp_above":
        core = f"{subj} spread {observed:.2f} bps vs above-{threshold:.2f} bps trigger"
    elif rule_type == "drawdown_above":
        core = (
            f"{subj} drawdown {_fmt_pct_auto(abs(observed))} "
            f"vs {_fmt_pct_auto(abs(threshold))} limit"
        )
    elif rule_type == "obi_extreme":
        side = "bid-heavy" if observed > 0 else ("ask-heavy" if observed < 0 else "balanced")
        core = (
            f"{subj} order-book imbalance {observed:+.2f} ({side}) "
            f"vs ±{abs(threshold):.2f} extreme threshold"
        )
    else:  # adl_high
        core = f"{subj} ADL priority {observed:.2f} vs high-risk threshold {threshold:.2f}"

    if status == "triggered":
        return f"ALERT: {core} breached (read-only alert; no order sent)."
    if status == "cooldown":
        return (
            f"Cooldown active ({cooldown_remaining_s:.0f}s remaining): "
            f"{core} remains breached; duplicate notification suppressed."
        )
    if status == "hysteresis_hold":
        return (
            f"Hysteresis hold (deadband {hysteresis:g}): "
            f"{core} has not yet recovered past the reset band."
        )
    return f"Normal: {core} is within bounds."


def evaluate_alert_rules(
    rules: Any,
    market_snapshot: Any,
    *,
    now_ts: Optional[float] = None,
    prior_state: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Deterministically evaluate user-configured read-only alert rules against a market snapshot.

    Parameters
    ----------
    rules : Sequence[Mapping[str, Any]]
        List of alert rule dicts, e.g.::

            {
                "id": "btc-breakout",
                "type": "price_above",
                "symbol": "BTC",
                "threshold": 100000.0,
                "hysteresis": 500.0,
                "cooldown_s": 300.0,
                "severity": "info",
                "enabled": True,
            }

    market_snapshot : Mapping[str, Any]
        Read-only snapshot containing top-level portfolio/risk fields and/or a
        ``"symbols"`` / ``"markets"`` mapping of symbol telemetry dicts.
    now_ts : float, optional
        Explicit evaluation epoch seconds (or falls back to ``market_snapshot["ts"]``
        or ``0.0``). Never reads wall-clock time so results are 100% deterministic.
    prior_state : Mapping[str, Mapping[str, Any]], optional
        Previous evaluator ``result["state"]`` dictionary mapping ``rule_id`` to
        ``{"active": bool, "last_triggered_ts": float | None}``.

    Returns
    -------
    dict
        JSON-safe evaluation report with ``alerts`` (newly triggered only),
        ``results`` (all evaluated rules), ``state`` (next hysteresis/cooldown state),
        summary counts, and ``"read_only": True``.
    """
    ts = _resolve_now_ts(market_snapshot, now_ts)
    prev_map = prior_state if isinstance(prior_state, Mapping) else {}
    next_state: Dict[str, Dict[str, Any]] = {}

    if not isinstance(rules, Iterable) or isinstance(rules, (str, bytes, Mapping)):
        return {
            "evaluated_at": ts,
            "read_only": True,
            "total_rules": 0,
            "triggered_count": 0,
            "active_count": 0,
            "suppressed_count": 0,
            "invalid_count": 0 if rules is None else 1,
            "alerts": [],
            "results": []
            if rules is None
            else [
                {
                    "rule_id": "invalid_0",
                    "type": None,
                    "symbol": None,
                    "severity": "info",
                    "valid": False,
                    "enabled": False,
                    "status": "invalid",
                    "triggered": False,
                    "active": False,
                    "condition_met": False,
                    "suppressed_by_cooldown": False,
                    "suppressed_by_hysteresis": False,
                    "cooldown_remaining_s": 0.0,
                    "observed": None,
                    "threshold": None,
                    "hysteresis": 0.0,
                    "cooldown_s": 0.0,
                    "explanation": "Invalid alert rule list: expected a sequence of rule objects.",
                    "error": "rules must be a sequence of mappings",
                    "action_taken": "none_read_only",
                }
            ],
            "state": {},
        }

    results: List[Dict[str, Any]] = []
    alerts: List[Dict[str, Any]] = []
    triggered_count = 0
    active_count = 0
    suppressed_count = 0
    invalid_count = 0

    for idx, raw_rule in enumerate(rules):
        fallback_id = f"rule_{idx}"

        def _invalid(rid: str, rtype: Any, sym: Optional[str], err_msg: str) -> Dict[str, Any]:
            nonlocal invalid_count
            invalid_count += 1
            return {
                "rule_id": rid,
                "type": rtype if isinstance(rtype, str) else None,
                "symbol": sym,
                "severity": "info",
                "valid": False,
                "enabled": False,
                "status": "invalid",
                "triggered": False,
                "active": False,
                "condition_met": False,
                "suppressed_by_cooldown": False,
                "suppressed_by_hysteresis": False,
                "cooldown_remaining_s": 0.0,
                "observed": None,
                "threshold": None,
                "hysteresis": 0.0,
                "cooldown_s": 0.0,
                "explanation": f"Ignored malformed alert rule ({rid}): {err_msg}.",
                "error": err_msg,
                "action_taken": "none_read_only",
            }

        if not isinstance(raw_rule, Mapping):
            results.append(_invalid(fallback_id, None, None, "rule entry must be a mapping"))
            continue

        raw_id = raw_rule.get("id")
        rule_id = str(raw_id).strip() if raw_id is not None and str(raw_id).strip() else fallback_id

        raw_type = raw_rule.get("type") if "type" in raw_rule else raw_rule.get("condition")
        rule_type = raw_type.strip().lower() if isinstance(raw_type, str) else ""

        raw_sym = raw_rule.get("symbol")
        symbol = str(raw_sym).strip().upper() if isinstance(raw_sym, str) and raw_sym.strip() else None

        if rule_type not in _SUPPORTED_ALERT_SET:
            results.append(
                _invalid(
                    rule_id,
                    raw_type,
                    symbol,
                    f"unsupported rule type {raw_type!r}; expected one of {list(SUPPORTED_ALERT_TYPES)}",
                )
            )
            continue

        threshold = _finite_float(raw_rule.get("threshold"))
        if threshold is None:
            results.append(_invalid(rule_id, rule_type, symbol, "threshold must be a finite number"))
            continue

        thr_err = _validate_threshold(rule_type, threshold)
        if thr_err is not None:
            results.append(_invalid(rule_id, rule_type, symbol, thr_err))
            continue

        raw_hyst = raw_rule.get("hysteresis", 0.0)
        hysteresis = _finite_float(raw_hyst)
        if hysteresis is None or hysteresis < 0.0:
            results.append(_invalid(rule_id, rule_type, symbol, "hysteresis must be a non-negative finite number"))
            continue

        raw_cd = (
            raw_rule["cooldown_s"]
            if "cooldown_s" in raw_rule
            else raw_rule.get("cooldown_sec", raw_rule.get("cooldown", 0.0))
        )
        cooldown_s = _finite_float(raw_cd)
        if cooldown_s is None or cooldown_s < 0.0:
            results.append(_invalid(rule_id, rule_type, symbol, "cooldown_s must be a non-negative finite number"))
            continue

        raw_sev = raw_rule.get("severity")
        if isinstance(raw_sev, str) and raw_sev.strip().lower() in _ALLOWED_SEVERITIES:
            severity = raw_sev.strip().lower()
        else:
            severity = _DEFAULT_SEVERITY[rule_type]

        enabled = raw_rule.get("enabled", True)
        if not isinstance(enabled, bool):
            results.append(_invalid(rule_id, rule_type, symbol, "enabled must be a boolean"))
            continue

        prev_entry = prev_map.get(rule_id) if isinstance(prev_map.get(rule_id), Mapping) else {}
        prev_active = bool(
            prev_entry.get("active", raw_rule.get("was_active", raw_rule.get("active", False)))
        )
        last_trig = _finite_float(
            prev_entry.get("last_triggered_ts", raw_rule.get("last_triggered_ts"))
        )

        if not enabled:
            next_state[rule_id] = {"active": False, "last_triggered_ts": last_trig}
            results.append(
                {
                    "rule_id": rule_id,
                    "type": rule_type,
                    "symbol": symbol,
                    "severity": severity,
                    "valid": True,
                    "enabled": False,
                    "status": "disabled",
                    "triggered": False,
                    "active": False,
                    "condition_met": False,
                    "suppressed_by_cooldown": False,
                    "suppressed_by_hysteresis": False,
                    "cooldown_remaining_s": 0.0,
                    "observed": None,
                    "threshold": threshold,
                    "hysteresis": hysteresis,
                    "cooldown_s": cooldown_s,
                    "explanation": f"Alert rule '{rule_id}' is paused by user (read-only).",
                    "error": None,
                    "action_taken": "none_read_only",
                }
            )
            continue

        observed = _extract_observed(rule_type, symbol, market_snapshot)
        if observed is None:
            next_state[rule_id] = {"active": prev_active, "last_triggered_ts": last_trig}
            if prev_active:
                active_count += 1
            scope = f"{symbol} " if symbol else ""
            results.append(
                {
                    "rule_id": rule_id,
                    "type": rule_type,
                    "symbol": symbol,
                    "severity": severity,
                    "valid": True,
                    "enabled": True,
                    "status": "missing_data",
                    "triggered": False,
                    "active": prev_active,
                    "condition_met": False,
                    "suppressed_by_cooldown": False,
                    "suppressed_by_hysteresis": False,
                    "cooldown_remaining_s": 0.0,
                    "observed": None,
                    "threshold": threshold,
                    "hysteresis": hysteresis,
                    "cooldown_s": cooldown_s,
                    "explanation": f"Waiting for live {scope}{rule_type} telemetry (missing or non-finite reading).",
                    "error": None,
                    "action_taken": "none_read_only",
                }
            )
            continue

        condition_met, cleared = _check_condition_and_clear(rule_type, observed, threshold, hysteresis)

        cooldown_remaining_s = 0.0
        in_cooldown = False
        if cooldown_s > 0.0 and last_trig is not None:
            elapsed = ts - last_trig
            if elapsed < cooldown_s:
                in_cooldown = True
                cooldown_remaining_s = max(0.0, cooldown_s - elapsed)

        triggered = False
        active = False
        suppressed_by_cooldown = False
        suppressed_by_hysteresis = False
        status = "ok"
        new_last_trig = last_trig

        if condition_met:
            if in_cooldown:
                active = prev_active
                status = "cooldown"
                suppressed_by_cooldown = True
            elif prev_active and hysteresis > 0.0:
                active = True
                status = "hysteresis_hold"
                suppressed_by_hysteresis = True
            else:
                active = True
                status = "triggered"
                triggered = True
                new_last_trig = ts
        else:
            if prev_active and hysteresis > 0.0 and not cleared:
                active = True
                status = "hysteresis_hold"
                suppressed_by_hysteresis = True
            else:
                active = False
                status = "ok"

        next_state[rule_id] = {"active": active, "last_triggered_ts": new_last_trig}

        if triggered:
            triggered_count += 1
        if active:
            active_count += 1
        if suppressed_by_cooldown or suppressed_by_hysteresis:
            suppressed_count += 1

        record = {
            "rule_id": rule_id,
            "type": rule_type,
            "symbol": symbol,
            "severity": severity,
            "valid": True,
            "enabled": True,
            "status": status,
            "triggered": triggered,
            "active": active,
            "condition_met": condition_met,
            "suppressed_by_cooldown": suppressed_by_cooldown,
            "suppressed_by_hysteresis": suppressed_by_hysteresis,
            "cooldown_remaining_s": cooldown_remaining_s,
            "observed": observed,
            "threshold": threshold,
            "hysteresis": hysteresis,
            "cooldown_s": cooldown_s,
            "explanation": _format_explanation(
                rule_type=rule_type,
                symbol=symbol,
                observed=observed,
                threshold=threshold,
                status=status,
                cooldown_remaining_s=cooldown_remaining_s,
                hysteresis=hysteresis,
            ),
            "error": None,
            "action_taken": "none_read_only",
        }
        results.append(record)
        if triggered:
            alerts.append(record)

    return {
        "evaluated_at": ts,
        "read_only": True,
        "total_rules": len(results),
        "triggered_count": triggered_count,
        "active_count": active_count,
        "suppressed_count": suppressed_count,
        "invalid_count": invalid_count,
        "alerts": alerts,
        "results": results,
        "state": next_state,
    }


# --------------------------------------------------------------------------- 4. Audience Panel Modes (v19)
# A panel mode chooses which panels the Cockpit leads with for an audience. It is a pure presentation filter:
# it never grants control, never changes what trades, and is independent of the WORKSPACE_PRESETS contract.
PANEL_MODE_IDS: Tuple[str, ...] = ("founder", "investor", "operator")
DEFAULT_PANEL_MODE = "founder"
VIEWER_PANEL_MODE = "investor"

PANEL_MODES: Dict[str, Dict[str, Any]] = {
    "founder": {
        "id": "founder",
        "label": "Founder",
        "audience": "Owner / founder",
        "summary": (
            "Everything in one place: the Best Stack hero with its real equity curve, the honest 5-second brief, "
            "venue connectivity layers, accounting waterfall and what needs your approval."
        ),
        "lead_panels": [
            "grand_main_hero",
            "equity_curve",
            "desk_brief",
            "venue_constellation",
            "accounting_waterfall",
            "approvals",
        ],
        "default_workspace": "executive",
        "owner_only": True,
        "read_only": False,
    },
    "investor": {
        "id": "investor",
        "label": "Investor",
        "audience": "LPs, allocators & read-only viewers",
        "summary": (
            "Read-only evidence view: real equity curve, cost-stress ladder, 7-crisis stress, capacity, DSR / PBO "
            "and provenance tiers. No controls, no account identifiers, no owner caps."
        ),
        "lead_panels": [
            "equity_curve",
            "verified_study",
            "cost_stress_ladder",
            "seven_crisis_stress",
            "aum_capacity",
            "provenance_tiers",
        ],
        "default_workspace": "family_office_lp",
        "owner_only": False,
        "read_only": True,
    },
    "operator": {
        "id": "operator",
        "label": "Operator",
        "audience": "Desk operator / risk officer",
        "summary": (
            "Run-the-desk view: feed freshness (STALE flags), forward engines, live target sleeves, venue split, "
            "kill-switch state and reconciliation health."
        ),
        "lead_panels": [
            "feed_freshness",
            "forward_engines",
            "live_target_sleeves",
            "venue_split",
            "kill_switches",
            "sleeve_hygiene",
        ],
        "default_workspace": "risk_officer",
        "owner_only": True,
        "read_only": False,
    },
}


def list_panel_modes(role: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return deep copies of the panel modes allowed for ``role`` (viewers: ``investor`` only)."""
    ro = _is_read_only_role(role)
    allowed = (VIEWER_PANEL_MODE,) if ro else PANEL_MODE_IDS
    out: List[Dict[str, Any]] = []
    for mid in allowed:
        item = copy.deepcopy(PANEL_MODES[mid])
        if ro:
            item["read_only"] = True
        out.append(item)
    return out


# --------------------------------------------------------------------------- 5. Canonical Edition Workspaces (Wave 40-K)
# One default workspace per canonical APEX edition. These are presentation presets: they mirror the edition registry in
# ``static/v2/edition_studio.js`` and ``apex.app.licensing.APEX_EDITIONS`` (parity is asserted in tests), never grant
# control, and are kept separate from ``WORKSPACE_PRESETS`` so that 5-preset contract is unchanged.
EDITION_WORKSPACE_IDS: Tuple[str, ...] = ("prime", "intafaced", "terminal")
DEFAULT_EDITION_WORKSPACE = "prime"
VIEWER_EDITION_WORKSPACE = "terminal"

# Licensed edition: only these route roots exist; everything else is behind the IP firewall (mirrors the JS allow-list).
TERMINAL_ALLOWED_ROUTE_ROOTS: Tuple[str, ...] = (
    "#/licensed", "#/terminal", "#/markets/moving", "#/markets/options", "#/markets/outcomes",
    "#/strategies/research", "#/system/guide",
)
# Read-only viewers never reach owner pages, in any edition.
VIEWER_DENIED_ROUTE_ROOTS: Tuple[str, ...] = (
    "#/admin", "#/intafaced", "#/treasury/golive", "#/treasury/desk", "#/home/launch", "#/system/status",
    "#/system/jobs", "#/system/phones", "#/system/logs", "#/system/control", "#/system/docs",
)

EDITION_WORKSPACES: Dict[str, Dict[str, Any]] = {
    "prime": {
        "id": "prime",
        "edition_id": "prime",
        "label": "APEX PRIME · Fund Command",
        "short_label": "PRIME",
        "audience": "Owner, founders and the internal fund desk",
        "summary": "Full internal fund OS: pulse, strategies, risk, War Room and capital in one place.",
        "default_route": "#/home",
        "viewer_default_route": "#/home",
        "base_workspace": "executive",
        "viewer_base_workspace": "family_office_lp",
        "default_panel_mode": "founder",
        "owner_only": False,
        "viewer_allowed": True,
        "ip_firewall": False,
        "allowed_route_roots": [],
        "panes": [
            {"id": "fund_pulse", "title": "Fund Pulse & Go-Live", "widget": "health_strip", "route": "#/home", "span": "full",
             "plain_help": "One-glance health of feeds, runners, risk limits and the go-live gates."},
            {"id": "strategy_library", "title": "Strategy Library & Live Signals", "widget": "strategy_grid",
             "route": "#/strategies/stacks", "span": "wide",
             "plain_help": "Every desk and engine with its honest provenance tier."},
            {"id": "war_room", "title": "War Room", "widget": "war_room", "route": "#/risk/warroom", "span": "side",
             "plain_help": "PnL waterfall, liquidation magnets, AI council and the 10-gate board."},
            {"id": "capital", "title": "Capital, Venues & Custody", "widget": "venue_matrix", "route": "#/treasury/venues",
             "span": "full", "plain_help": "14-venue connectivity matrix and custody posture."},
        ],
        "shortcuts": ["#/home", "#/risk/warroom", "#/treasury/venues", "#/terminal"],
    },
    "intafaced": {
        "id": "intafaced",
        "edition_id": "intafaced",
        "label": "APEX INTAFACED · MM Command",
        "short_label": "INTAFACED",
        "audience": "Owner only: in-house market-making and the native Intafaced exchange desk",
        "summary": "Quote planner, inventory skew, 14-venue hedge network and toxic-flow guards with 3-plane isolation.",
        "default_route": "#/intafaced",
        "viewer_default_route": "#/licensed",
        "base_workspace": "mm_arb_desk",
        "viewer_base_workspace": "family_office_lp",
        "default_panel_mode": "operator",
        "owner_only": True,
        "viewer_allowed": False,
        "ip_firewall": False,
        "allowed_route_roots": [],
        "panes": [
            {"id": "mm_quote_planner", "title": "MM Quote Planner & Skew", "widget": "mm_quote_planner",
             "route": "#/intafaced", "span": "full",
             "plain_help": "Quotes, inventory skew and toxic-flow guards for the in-house market-making book."},
            {"id": "hedge_network", "title": "14-Venue Hedge Network", "widget": "venue_matrix", "route": "#/markets/arb",
             "span": "wide", "plain_help": "Cross-venue spreads and the hedge routes used to flatten MM inventory."},
            {"id": "guards", "title": "Risk & Guardrails", "widget": "risk_guards", "route": "#/risk/limits", "span": "side",
             "plain_help": "Limits, exchange-side stops and the owner-only kill switches."},
            {"id": "desk_capital", "title": "Intafaced Desk Capital", "widget": "treasury_desk", "route": "#/treasury/desk",
             "span": "full", "plain_help": "Capital rails for the market-making book; APEX never holds customer funds."},
        ],
        "shortcuts": ["#/intafaced", "#/markets/arb", "#/risk/limits", "#/treasury/desk"],
    },
    "terminal": {
        "id": "terminal",
        "edition_id": "terminal",
        "label": "APEX TERMINAL · Licensed Workspace",
        "short_label": "TERMINAL",
        "audience": "Licensed funds, family offices, pro traders and read-only LPs",
        "summary": "Pro charts and L2 depth, execution-algo cost planning, rates and market intelligence; zero proprietary alpha.",
        "default_route": "#/licensed",
        "viewer_default_route": "#/licensed",
        "base_workspace": "pro_trader",
        "viewer_base_workspace": "family_office_lp",
        "default_panel_mode": "investor",
        "owner_only": False,
        "viewer_allowed": True,
        "ip_firewall": True,
        "allowed_route_roots": list(TERMINAL_ALLOWED_ROUTE_ROOTS),
        "panes": [
            {"id": "terminal_hub", "title": "Terminal Hub", "widget": "market_pulse", "route": "#/licensed", "span": "full",
             "plain_help": "Market pulse, savings summary and launchpad for the licensed tools."},
            {"id": "pro_charts", "title": "Pro Charts & L2 Depth", "widget": "multi_chart", "route": "#/terminal", "span": "wide",
             "plain_help": "Multi-timeframe candles, EMA/VWAP/Bollinger overlays and order-book depth."},
            {"id": "execution_algos", "title": "Execution Algos & TCA", "widget": "algo_planner", "route": "#/licensed/algos",
             "span": "side", "plain_help": "Plan a parent order with TWAP, VWAP, IS, POV, Iceberg or SOR and see its cost first."},
            {"id": "markets_rates", "title": "Markets, Options & Outcomes", "widget": "markets_grid", "route": "#/markets/moving",
             "span": "full", "plain_help": "Movers, volatility, the options surface and prediction/weather markets."},
        ],
        "shortcuts": ["#/licensed", "#/terminal", "#/markets/options", "#/markets/outcomes"],
    },
}


def get_edition_workspace(edition_id: str) -> Dict[str, Any]:
    """Return a defensive deep copy of one canonical edition workspace."""
    key = str(edition_id or "").strip().lower()
    if key not in EDITION_WORKSPACES:
        raise ValueError(f"unknown edition workspace: {edition_id!r}; expected one of {list(EDITION_WORKSPACE_IDS)}")
    return copy.deepcopy(EDITION_WORKSPACES[key])


def list_edition_workspaces(role: Optional[str] = None) -> List[Dict[str, Any]]:
    """Edition workspaces visible to ``role``: read-only roles never see the owner-only INTAFACED desk and never control."""
    ro = _is_read_only_role(role)
    out: List[Dict[str, Any]] = []
    for eid in EDITION_WORKSPACE_IDS:
        item = copy.deepcopy(EDITION_WORKSPACES[eid])
        if ro and not item["viewer_allowed"]:
            continue
        if role is not None:
            item["can_control"] = (not ro) and eid != "terminal"
            item["read_only"] = not item["can_control"]
            item["recommended"] = (eid == VIEWER_EDITION_WORKSPACE) if ro else (eid == DEFAULT_EDITION_WORKSPACE)
        out.append(item)
    return out


def is_route_allowed_in_edition(edition_id: str, route: str, role: Optional[str] = None) -> bool:
    """Whether ``route`` exists in ``edition_id`` for ``role`` (the licensed edition is a strict allow-list)."""
    key = str(edition_id or "").strip().lower()
    spec = EDITION_WORKSPACES.get(key)
    if spec is None:
        return False
    path = str(route or "").strip()
    if not path.startswith("#/"):
        return False
    path = path.split("?", 1)[0].rstrip("/")

    def _under(root: str) -> bool:
        return path == root or path.startswith(root + "/")

    if _is_read_only_role(role):
        if not spec["viewer_allowed"] or any(_under(root) for root in VIEWER_DENIED_ROUTE_ROOTS):
            return False
    if key == "terminal":
        return any(_under(root) for root in TERMINAL_ALLOWED_ROUTE_ROOTS)
    return True


def build_terminal_ux_payload(role: Optional[str] = "owner") -> Dict[str, Any]:
    """Return a unified JSON-safe UX bundle (workspaces, panel modes, glossary, alert types) for APEX Terminal."""
    ro = _is_read_only_role(role)
    return {
        "default_workspace": "family_office_lp" if ro else DEFAULT_WORKSPACE,
        "read_only": ro,
        "workspaces": list_workspace_presets(role=role),
        "panel_modes": list_panel_modes(role=role),
        "default_mode": VIEWER_PANEL_MODE if ro else DEFAULT_PANEL_MODE,
        "glossary": list_glossary(),
        "alert_types": list(SUPPORTED_ALERT_TYPES),
        "edition_workspaces": list_edition_workspaces(role=role),
        "default_edition": VIEWER_EDITION_WORKSPACE if ro else DEFAULT_EDITION_WORKSPACE,
    }


__all__ = [
    "DEFAULT_EDITION_WORKSPACE",
    "DEFAULT_PANEL_MODE",
    "DEFAULT_WORKSPACE",
    "EDITION_WORKSPACES",
    "EDITION_WORKSPACE_IDS",
    "GLOSSARY",
    "PANEL_MODES",
    "PANEL_MODE_IDS",
    "REQUIRED_GLOSSARY_IDS",
    "SUPPORTED_ALERT_TYPES",
    "TERMINAL_ALLOWED_ROUTE_ROOTS",
    "VIEWER_DENIED_ROUTE_ROOTS",
    "VIEWER_EDITION_WORKSPACE",
    "VIEWER_PANEL_MODE",
    "WORKSPACE_PRESETS",
    "WORKSPACE_PRESET_IDS",
    "build_terminal_ux_payload",
    "evaluate_alert_rules",
    "get_edition_workspace",
    "get_glossary_entry",
    "get_workspace_preset",
    "is_route_allowed_in_edition",
    "list_edition_workspaces",
    "list_glossary",
    "list_panel_modes",
    "list_workspace_presets",
]
