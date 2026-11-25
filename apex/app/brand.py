"""White-label branding, workspace modes, and commercial licensing metadata for APEX Terminal.

READ ONLY: reads an optional non-secret `state/app/brand.json` file if present; never writes state,
never reads keys/tokens, and strictly validates any color override so CSS injection is impossible.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

BRAND_FILE = Path("state/app/brand.json")
_HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")

DEFAULT_BRAND: Dict[str, Any] = {
    "product_name": "APEX Terminal",
    "short_name": "APEX",
    "tagline": "Systematic Trading · Capital in Motion",
    "organization": "APEX Systematic Trading",
    "edition": "Institutional Quantitative Platform",
    "accent": "#ff6a2b",
    "accent_alt": "#34d399",
    "default_theme": "apex-ember",
    "white_label_ready": True,
    "intafaced_role": "House Market-Maker & Multi-Venue Liquidity Router",
    "workspaces": [
        {"id": "terminal", "label": "Pro Terminal", "desc": "TradingView-class interactive chart, live watchlist, fills & cross-venue spreads"},
        {"id": "desk", "label": "Fund & OMS Desk", "desc": "Portfolio NAV, runners, strategies, risk gauges & kill-switch governance"},
        {"id": "arb", "label": "Cross-Venue & MM", "desc": "Multi-venue annualised funding matrix, basis arb & Intafaced MM readiness"},
        {"id": "investor", "label": "LP & Licensing", "desc": "Verified forward ledger tear sheet, Evidence-to-Size Governor & white-label config"},
    ],
    "editions_catalog": [
        {
            "tier": "Proprietary & Intafaced MM Desk",
            "audience": "Internal trading desk & Intafaced Exchange liquidity ops",
            "capabilities": [
                "House market-making engine (Avellaneda-Stoikov, inventory skew, toxicity gate)",
                "Multi-venue OMS spine with idempotent SentJournal & exchange-side stops",
                "Hardware-free kill switches, 24 audit guardrails & tamper-evident ledger",
            ],
            "status": "Active Core",
        },
        {
            "tier": "Hedge Fund & Family Office Suite",
            "audience": "External quant funds, multi-strategy desks & family offices",
            "capabilities": [
                "White-label branding (`state/app/brand.json`) + role-scoped LP view-only links",
                "Cross-venue funding/basis arbitrage matrix & Evidence-to-Size Governor",
                "Cryptographically timestamped track-record pack & accounting CSV exports",
            ],
            "status": "Packaging Ready",
        },
        {
            "tier": "Pro Individual Terminal",
            "audience": "Independent systematic & discretionary crypto/FX traders",
            "capabilities": [
                "Zero-CDN TradingView-class canvas charting (EMA, VWAP, BB, fill & stop overlays)",
                "Bloomberg-style Ctrl+K command bar, live SSE tape & mobile Tailscale PWA",
                "Self-hosted on local PC or Tokyo VPS with zero third-party custody",
            ],
            "status": "Packaging Ready",
        },
    ],
}


def _safe_str(val: Any, fallback: str, max_len: int = 120) -> str:
    if not isinstance(val, str):
        return fallback
    cleaned = val.strip()
    return cleaned[:max_len] if cleaned else fallback


def config(path: Optional[Path] = None) -> Dict[str, Any]:
    """Return validated branding & commercial packaging config without raising on missing/malformed files."""
    out = {**DEFAULT_BRAND, "source": "default", "custom_loaded": False}
    p = Path(path) if path is not None else BRAND_FILE
    if not p.is_file():
        return out
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return out
    if not isinstance(raw, dict):
        return out
    out["product_name"] = _safe_str(raw.get("product_name"), out["product_name"], 60)
    out["short_name"] = _safe_str(raw.get("short_name"), out["short_name"], 16)
    out["tagline"] = _safe_str(raw.get("tagline"), out["tagline"], 120)
    out["organization"] = _safe_str(raw.get("organization"), out["organization"], 80)
    out["edition"] = _safe_str(raw.get("edition"), out["edition"], 80)
    accent = str(raw.get("accent") or "").strip()
    if _HEX_COLOR.match(accent):
        out["accent"] = accent
    accent_alt = str(raw.get("accent_alt") or "").strip()
    if _HEX_COLOR.match(accent_alt):
        out["accent_alt"] = accent_alt
    out["source"] = p.as_posix()
    out["custom_loaded"] = True
    return out
