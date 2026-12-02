"""White-label terminal themes, commercial licensing resolver, and LP tear-sheet generator.

Why
---
APEX commercial deployments serve distinct institutional audiences — proprietary desks,
hedge funds, family offices, individual pro operators, and read-only LP viewers — each
requiring strict capability scoping, validated white-label visual presets, and
shareable, self-contained executive tear sheets.

Security & safety guarantees (read-only, offline, zero external assets)
-----------------------------------------------------------------------
1. Theme CSS injection defense:
   Only allowlisted CSS custom property names (``ALLOWED_CSS_VARS``) and strict
   3- or 6-digit hex color strings (``#RGB`` or ``#RRGGBB``) are accepted. Any
   semicolon, brace, ``url(...)``, ``@import``, ``expression(...)``, or non-hex
   value is rejected.
2. Fail-closed commercial capability resolution:
   ``resolve_workspace(license_cfg, role)`` strictly enforces ``can_control=False``
   for ANY viewer or LP role (including ``viewer``, ``lp``, ``lp_viewer``,
   ``auditor``, ``readonly``, empty/unknown roles, or any role name containing
   ``viewer`` or ``lp``) regardless of tier, AND for ``tier="lp_viewer"`` regardless
   of role or config overrides.
3. Zero-leakage, print/PDF-ready LP tear sheet:
   ``render_tearsheet_html`` HTML-escapes every interpolated string, scrubs every
   ``0x[0-9a-fA-F]{40}`` wallet/account address (and longer ``0x`` hex hashes) to
   ``[REDACTED]``, strips external URLs (``http://``, ``https://``, ``ftp://``,
   protocol-relative ``//``, ``javascript:``, ``data:``), and embeds zero external
   CDNs, fonts, links, images, or scripts.
4. Three canonical editions (Wave 40-K): ``APEX_EDITIONS`` mirrors the Terminal's edition registry (APEX PRIME internal
   full-fund OS, APEX INTAFACED in-house MM / native exchange desk with 3-plane isolation, APEX TERMINAL commercial
   licensed terminal behind a strict IP firewall: zero proprietary alpha or live-execution models). Editions only
   narrow what ``resolve_workspace`` grants; they never widen it and never grant control to a viewer/LP role.
"""
from __future__ import annotations

import html
import math
import re
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- CSS theme validation & presets
_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_CSS_VAR_RE = re.compile(r"^--[a-z][a-z0-9-]{0,30}$")

# Strictly allowlisted CSS custom properties compatible with Control Center 2.0 (static/v2/app.css).
ALLOWED_CSS_VARS: Tuple[str, ...] = (
    "--bg",
    "--card",
    "--raise",
    "--hover",
    "--line",
    "--line2",
    "--edge",
    "--text",
    "--text2",
    "--soft",
    "--muted",
    "--acid",
    "--acid2",
    "--accent",
    "--accent2",
    "--up",
    "--down",
    "--warn",
    "--info",
    "--danger",
    "--amber",
    "--ok-bg",
    "--warn-bg",
    "--bad-bg",
    "--info-bg",
    "--muted-bg",
    "--halt",
)
_ALLOWED_CSS_VAR_SET = frozenset(ALLOWED_CSS_VARS)

THEME_PRESETS: Dict[str, Dict[str, Any]] = {
    "apex-ember": {
        "id": "apex-ember",
        "label": "APEX Ember (Locked Brand)",
        "description": "Locked APEX Systematic Trading obsidian carbon canvas with molten signal-orange telemetry and architectural precision.",
        "color_scheme": "dark",
        "css_vars": {
            "--bg": "#07080a",
            "--card": "#0d0f13",
            "--raise": "#13161c",
            "--hover": "#191d25",
            "--line": "#1f242e",
            "--line2": "#161a22",
            "--edge": "#2b313e",
            "--text": "#f4f5f7",
            "--text2": "#cfd4dc",
            "--soft": "#9ca3b0",
            "--muted": "#8e96a4",
            "--acid": "#ff6a2b",
            "--acid2": "#ff925c",
            "--accent": "#ff6a2b",
            "--accent2": "#ff925c",
            "--up": "#34d399",
            "--down": "#ff7080",
            "--warn": "#ffc65c",
            "--info": "#8fc0ff",
            "--danger": "#ff6170",
            "--amber": "#ffa83d",
            "--ok-bg": "#1e120b",
            "--warn-bg": "#271d0c",
            "--bad-bg": "#291014",
            "--info-bg": "#0e1a2b",
            "--muted-bg": "#181c24",
            "--halt": "#c08cff",
        },
    },
    "obsidian-acid": {
        "id": "obsidian-acid",
        "label": "Obsidian Acid",
        "description": "APEX native obsidian surface with high-contrast acid lime telemetry.",
        "color_scheme": "dark",
        "css_vars": {
            "--bg": "#060706",
            "--card": "#0d0f0d",
            "--raise": "#111410",
            "--hover": "#151915",
            "--line": "#1f241d",
            "--line2": "#151915",
            "--edge": "#272d24",
            "--text": "#e4e9dc",
            "--text2": "#c9d1c0",
            "--soft": "#a3ad9b",
            "--muted": "#8d9686",
            "--acid": "#d6fb3e",
            "--acid2": "#ecffa0",
            "--accent": "#d6fb3e",
            "--accent2": "#ecffa0",
            "--up": "#d6fb3e",
            "--down": "#ff8a94",
            "--warn": "#ffcf70",
            "--info": "#9cc3ff",
            "--danger": "#ff4f5e",
            "--amber": "#ffb224",
            "--ok-bg": "#1d2a0c",
            "--warn-bg": "#2a2410",
            "--bad-bg": "#2a1013",
            "--info-bg": "#0f1a2a",
            "--muted-bg": "#1a1d19",
            "--halt": "#c08cff",
        },
    },
    "bloomberg-amber": {
        "id": "bloomberg-amber",
        "label": "Bloomberg Amber",
        "description": "Classic institutional terminal black with amber execution highlights.",
        "color_scheme": "dark",
        "css_vars": {
            "--bg": "#070708",
            "--card": "#101114",
            "--raise": "#16181d",
            "--hover": "#1c1f26",
            "--line": "#282b33",
            "--line2": "#1c1e24",
            "--edge": "#353944",
            "--text": "#f3f0e8",
            "--text2": "#d6d0c4",
            "--soft": "#aea79a",
            "--muted": "#8f8a80",
            "--acid": "#ff9f1c",
            "--acid2": "#ffc46b",
            "--accent": "#ff9f1c",
            "--accent2": "#ffc46b",
            "--up": "#4ade80",
            "--down": "#ff6b6b",
            "--warn": "#ffd166",
            "--info": "#60a5fa",
            "--danger": "#ff4757",
            "--amber": "#ff9f1c",
            "--ok-bg": "#10281a",
            "--warn-bg": "#2e220c",
            "--bad-bg": "#2f1116",
            "--info-bg": "#102038",
            "--muted-bg": "#1b1d22",
            "--halt": "#c084fc",
        },
    },
    "institutional-slate": {
        "id": "institutional-slate",
        "label": "Institutional Slate",
        "description": "Private-bank deep slate canvas with restrained gold and steel accents.",
        "color_scheme": "dark",
        "css_vars": {
            "--bg": "#0b1017",
            "--card": "#121923",
            "--raise": "#182230",
            "--hover": "#1e2a3b",
            "--line": "#263447",
            "--line2": "#1b2636",
            "--edge": "#32445c",
            "--text": "#edf2f7",
            "--text2": "#cbd5e1",
            "--soft": "#9fb0c4",
            "--muted": "#8496ab",
            "--acid": "#d4af37",
            "--acid2": "#ecd078",
            "--accent": "#d4af37",
            "--accent2": "#ecd078",
            "--up": "#34d399",
            "--down": "#f87171",
            "--warn": "#fbbf24",
            "--info": "#7dd3fc",
            "--danger": "#ef4444",
            "--amber": "#f59e0b",
            "--ok-bg": "#0e2920",
            "--warn-bg": "#2b220d",
            "--bad-bg": "#2e1316",
            "--info-bg": "#0f2336",
            "--muted-bg": "#1b2430",
            "--halt": "#a78bfa",
        },
    },
    "midnight-cyan": {
        "id": "midnight-cyan",
        "label": "Midnight Cyan",
        "description": "Quantitative desk midnight indigo palette with crisp cyan signals.",
        "color_scheme": "dark",
        "css_vars": {
            "--bg": "#050912",
            "--card": "#0b1220",
            "--raise": "#101a2e",
            "--hover": "#15233d",
            "--line": "#1d2e4c",
            "--line2": "#142038",
            "--edge": "#263c63",
            "--text": "#e6f1ff",
            "--text2": "#c2d7f0",
            "--soft": "#94b0d1",
            "--muted": "#7e98b8",
            "--acid": "#22d3ee",
            "--acid2": "#67e8f9",
            "--accent": "#22d3ee",
            "--accent2": "#67e8f9",
            "--up": "#2dd4bf",
            "--down": "#fb7185",
            "--warn": "#fcd34d",
            "--info": "#38bdf8",
            "--danger": "#f43f5e",
            "--amber": "#f59e0b",
            "--ok-bg": "#0b2826",
            "--warn-bg": "#29220e",
            "--bad-bg": "#2e101b",
            "--info-bg": "#0b2238",
            "--muted-bg": "#141f33",
            "--halt": "#c084fc",
        },
    },
}

DEFAULT_THEME = "apex-ember"


def validate_theme_vars(vars_map: Mapping[str, Any]) -> Dict[str, str]:
    """Validate CSS custom properties strictly: allowlisted keys and hex colors only.

    Raises ``ValueError`` on any unknown property name, non-hex color, or CSS injection payload.
    """
    if not isinstance(vars_map, Mapping):
        raise ValueError("theme css_vars must be a mapping")
    cleaned: Dict[str, str] = {}
    for raw_k, raw_v in vars_map.items():
        if not isinstance(raw_k, str) or not _CSS_VAR_RE.fullmatch(raw_k) or raw_k not in _ALLOWED_CSS_VAR_SET:
            raise ValueError(f"disallowed CSS custom property: {raw_k!r}")
        if not isinstance(raw_v, str) or not _HEX_COLOR_RE.fullmatch(raw_v):
            raise ValueError(f"invalid hex color for {raw_k}: {raw_v!r}")
        cleaned[raw_k] = raw_v.lower()
    return cleaned


def get_theme_preset(name: str, overrides: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Return a validated copy of a named theme preset with optional hex-only overrides."""
    key = str(name or "").strip().lower()
    if key not in THEME_PRESETS:
        raise ValueError(f"unknown theme preset: {name!r}; expected one of {sorted(THEME_PRESETS)}")
    preset = THEME_PRESETS[key]
    merged = dict(preset["css_vars"])
    if overrides:
        merged.update(validate_theme_vars(overrides))
    validated = validate_theme_vars(merged)
    return {
        "id": preset["id"],
        "label": preset["label"],
        "description": preset["description"],
        "color_scheme": preset["color_scheme"],
        "css_vars": validated,
    }


def render_theme_css(preset_name: str = DEFAULT_THEME, overrides: Optional[Mapping[str, Any]] = None) -> str:
    """Render a strictly validated ``:root { ... }`` CSS block with hex-only custom properties."""
    theme = get_theme_preset(preset_name, overrides=overrides)
    decls = "\n".join(f"  {k}: {v};" for k, v in theme["css_vars"].items())
    return f":root {{\n{decls}\n  color-scheme: {theme['color_scheme']};\n}}"


_WHITE_LABEL_UNSAFE_RE = re.compile(
    r"<\s*/?\s*script|[<>\\;{}]|url\s*\(|https?\s*:|//|javascript\s*:|data\s*:|expression\s*\(|@import|"
    r"on[a-z]+\s*=|0x[0-9a-fA-F]{40}",
    re.IGNORECASE,
)


def validate_white_label_theme(theme_cfg: Mapping[str, Any]) -> Dict[str, Any]:
    """Strict CSP-safe white-label theme validator (Wave 49 / S7-A).

    Rejects any ``url(http...)``, ``url(...)``, ``<script>``, ``javascript:``, ``expression(``,
    ``@import``, CSS delimiter injection, raw ``0x`` address, unknown CSS variable, or non-hex color.
    Returns a clean validated dict including rendered ``theme_css`` safe under strict ``CSP 'self'``.
    """
    if not isinstance(theme_cfg, Mapping):
        raise ValueError("white-label theme config must be a mapping")

    preset_name = str(theme_cfg.get("theme") or theme_cfg.get("preset") or DEFAULT_THEME).strip().lower()
    if preset_name not in THEME_PRESETS:
        raise ValueError(f"unknown white-label theme preset: {preset_name!r}")

    clean_labels: Dict[str, str] = {}
    for field in ("brand_name", "firm_name", "product_name", "tagline", "logo_text"):
        if field not in theme_cfg or theme_cfg[field] is None:
            continue
        raw = theme_cfg[field]
        if not isinstance(raw, str):
            raise ValueError(f"{field} must be a string")
        trimmed = raw.strip()
        if not trimmed or len(trimmed) > 120 or not trimmed.isprintable():
            raise ValueError(f"{field} must be printable text (1..120 chars)")
        if _WHITE_LABEL_UNSAFE_RE.search(trimmed):
            raise ValueError(f"{field} rejected by CSP white-label policy (unsafe markup, URL, or CSS injection)")
        clean_labels[field] = trimmed

    raw_overrides: Dict[str, Any] = {}
    if "css_vars" in theme_cfg and theme_cfg["css_vars"] is not None:
        if not isinstance(theme_cfg["css_vars"], Mapping):
            raise ValueError("css_vars must be a mapping")
        raw_overrides.update(theme_cfg["css_vars"])

    shorthand_map = {
        "accent": "--accent",
        "accent_hex": "--accent",
        "accent_alt": "--accent2",
        "bg_hex": "--bg",
        "surface_hex": "--panel",
    }
    for key, css_var in shorthand_map.items():
        if key in theme_cfg and theme_cfg[key] is not None:
            val = theme_cfg[key]
            if not isinstance(val, str) or not _HEX_COLOR_RE.fullmatch(val):
                raise ValueError(f"{key} must be a strict #RGB or #RRGGBB hex color")
            raw_overrides[css_var] = val

    validated_overrides = validate_theme_vars(raw_overrides) if raw_overrides else {}
    resolved = get_theme_preset(preset_name, overrides=validated_overrides or None)
    rendered_css = render_theme_css(preset_name, overrides=validated_overrides or None)
    # Defense-in-depth post-render CSP check
    if re.search(r"url\s*\(|<\s*script|https?://|@import|expression\s*\(", rendered_css, re.IGNORECASE):
        raise ValueError("rendered CSS failed post-render CSP safety check")

    return {
        "preset": resolved["id"],
        "label": resolved["label"],
        "color_scheme": resolved["color_scheme"],
        "labels": clean_labels,
        "css_vars": dict(resolved["css_vars"]),
        "theme_css": rendered_css,
        "csp_safe": True,
    }


# Self-verify built-in presets at import time.
for _preset_key, _preset_obj in THEME_PRESETS.items():
    validate_theme_vars(_preset_obj["css_vars"])


# --------------------------------------------------------------------------- Commercial license & workspace resolver
TIERS: Tuple[str, ...] = (
    "proprietary_desk",
    "hedge_fund",
    "family_office",
    "individual_pro",
    "lp_viewer",
)

# Only explicitly authorized operator roles may ever hold can_control=True,
# and ONLY on non-LP tiers with an active license.
_CONTROL_ROLES = frozenset({"owner", "admin", "operator"})
_VIEWER_OR_LP_ROLES = frozenset({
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

_TIER_MATRIX: Dict[str, Dict[str, Any]] = {
    "proprietary_desk": {
        "tier_allows_control": True,
        "can_view_analytics_pro": True,
        "can_export_tearsheet": True,
        "can_white_label": True,
        "can_multi_account": True,
        "can_view_governance": True,
        "can_view_audit": True,
        "can_view_treasury_ledger": True,
        "can_manage_licenses": True,
        "max_accounts": 25,
        "max_viewers": 50,
    },
    "hedge_fund": {
        "tier_allows_control": True,
        "can_view_analytics_pro": True,
        "can_export_tearsheet": True,
        "can_white_label": True,
        "can_multi_account": True,
        "can_view_governance": True,
        "can_view_audit": True,
        "can_view_treasury_ledger": True,
        "can_manage_licenses": True,
        "max_accounts": 50,
        "max_viewers": 200,
    },
    "family_office": {
        "tier_allows_control": True,
        "can_view_analytics_pro": True,
        "can_export_tearsheet": True,
        "can_white_label": True,
        "can_multi_account": True,
        "can_view_governance": True,
        "can_view_audit": True,
        "can_view_treasury_ledger": True,
        "can_manage_licenses": True,
        "max_accounts": 15,
        "max_viewers": 25,
    },
    "individual_pro": {
        "tier_allows_control": True,
        "can_view_analytics_pro": True,
        "can_export_tearsheet": True,
        "can_white_label": False,
        "can_multi_account": False,
        "can_view_governance": True,
        "can_view_audit": True,
        "can_view_treasury_ledger": True,
        "can_manage_licenses": False,
        "max_accounts": 2,
        "max_viewers": 3,
    },
    "lp_viewer": {
        "tier_allows_control": False,
        "can_view_analytics_pro": True,
        "can_export_tearsheet": True,
        "can_white_label": False,
        "can_multi_account": False,
        "can_view_governance": True,
        "can_view_audit": False,
        "can_view_treasury_ledger": False,
        "can_manage_licenses": False,
        "max_accounts": 1,
        "max_viewers": 1,
    },
}


def _is_viewer_or_lp_role(norm_role: str) -> bool:
    """True for any viewer/LP/read-only role token (fail-closed)."""
    if not norm_role:
        return True
    if norm_role in _VIEWER_OR_LP_ROLES:
        return True
    tokens = [t for t in re.split(r"[^a-z0-9]+", norm_role) if t]
    if any(t in {"viewer", "lp", "readonly", "investor", "guest"} for t in tokens):
        return True
    if "viewer" in norm_role or norm_role.startswith("lp"):
        return True
    return False


def _is_expired(expires_at: Any, now: Optional[datetime] = None) -> bool:
    """Check ISO-8601 expiry timestamp strictly (unparseable expiry fails closed as expired)."""
    if expires_at is None or expires_at == "":
        return False
    if not isinstance(expires_at, str):
        return True
    try:
        dt = datetime.fromisoformat(expires_at.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    ref = now or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    return dt < ref


def resolve_workspace(
    license_cfg: Optional[Mapping[str, Any]],
    role: Optional[str],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Resolve commercial workspace capabilities for ``(license_cfg, role)``.

    Fail-closed invariants
    ----------------------
    - ``can_control`` is strictly ``False`` for ANY viewer/LP role regardless of tier
      or any config override.
    - ``can_control`` is strictly ``False`` for ``tier="lp_viewer"`` regardless of role.
    - Missing, unknown, inactive, or expired licenses fail closed to read-only.
    """
    cfg = dict(license_cfg) if isinstance(license_cfg, Mapping) else {}
    reasons: List[str] = []

    raw_tier = str(cfg.get("tier") or "").strip().lower()
    tier_valid = raw_tier in _TIER_MATRIX
    if not tier_valid:
        tier = "lp_viewer"
        reasons.append(f"unrecognized or missing tier {raw_tier!r}; downgraded to lp_viewer")
    else:
        tier = raw_tier

    norm_role = str(role or "").strip().lower() or "viewer"
    is_viewer_lp = _is_viewer_or_lp_role(norm_role)
    is_control_role = (norm_role in _CONTROL_ROLES) and not is_viewer_lp

    active = cfg.get("active", True) is True
    expired = _is_expired(cfg.get("expires_at"), now=now)
    valid = tier_valid and active and not expired
    if not active:
        reasons.append("license is inactive; control and commercial features locked")
    if expired:
        reasons.append("license is expired; control and commercial features locked")

    spec = _TIER_MATRIX[tier]

    # Hard lock: viewer/LP roles and lp_viewer tier NEVER receive control permission.
    can_control = bool(
        valid
        and tier != "lp_viewer"
        and spec["tier_allows_control"]
        and is_control_role
        and not is_viewer_lp
    )
    if is_viewer_lp or tier == "lp_viewer":
        can_control = False
        if not any("read-only" in r for r in reasons):
            reasons.append("read-only viewer/LP hard lock enforced (can_control=False)")

    is_privileged_internal = valid and not is_viewer_lp and tier != "lp_viewer" and (
        norm_role in _CONTROL_ROLES or norm_role in {"pm", "portfolio_manager", "trader", "risk", "risk_officer"}
    )
    is_auditor = valid and norm_role == "auditor" and tier != "lp_viewer"

    capabilities: Dict[str, bool] = {
        "can_control": can_control,
        "can_view_analytics_pro": bool(valid and spec["can_view_analytics_pro"]),
        "can_export_tearsheet": bool(valid and spec["can_export_tearsheet"]),
        "can_white_label": bool(valid and spec["can_white_label"] and is_control_role and tier != "lp_viewer"),
        "can_multi_account": bool(valid and spec["can_multi_account"] and (is_privileged_internal or is_auditor)),
        "can_view_governance": bool(valid and spec["can_view_governance"]),
        "can_view_audit": bool(valid and spec["can_view_audit"] and (is_privileged_internal or is_auditor)),
        "can_view_treasury_ledger": bool(valid and spec["can_view_treasury_ledger"] and is_control_role and tier != "lp_viewer"),
        "can_manage_licenses": bool(valid and spec["can_manage_licenses"] and is_control_role and tier != "lp_viewer"),
    }

    # Resolve theme safely (fall back to default preset if invalid).
    req_theme = str(cfg.get("theme") or DEFAULT_THEME).strip().lower()
    theme_id = req_theme if req_theme in THEME_PRESETS else DEFAULT_THEME

    brand_name = _scrub_text(str(cfg.get("brand_name") or cfg.get("firm_name") or "APEX"))[:80]
    if not spec["can_white_label"] and tier != "lp_viewer":
        brand_name = "APEX"

    return {
        "tier": tier,
        "role": norm_role,
        "valid": valid,
        "read_only": not can_control,
        "can_control": can_control,
        "capabilities": capabilities,
        "limits": {
            "max_accounts": int(spec["max_accounts"]) if valid else 0,
            "max_viewers": int(spec["max_viewers"]) if valid else 0,
        },
        "theme": theme_id,
        "brand_name": brand_name,
        "reasons": reasons,
    }


# --------------------------------------------------------------------------- Wave 40-K: the 3 canonical APEX editions
# Mirrors the registry the Terminal ships in ``static/v2/edition_studio.js`` (EDITIONS) so the backend, the licensing
# resolver and the UI agree on one definition. Editions are a presentation + commercial-scope layer ON TOP of the five
# license tiers above: they never widen what ``resolve_workspace`` allows, and they never grant control.
EDITION_IDS: Tuple[str, ...] = ("prime", "intafaced", "terminal")
DEFAULT_EDITION = "prime"

# Code surfaces that must never ship inside, or be named by, the commercial APEX TERMINAL edition.
_TERMINAL_EXCLUDED_CODE_PREFIXES: Tuple[str, ...] = (
    "apex/strategies/",
    "apex/alpha/",
    "apex/live/",
    "apex/fund/",
    "apex/options/",
    "apex/risk_guardrails",
    "mev_bot/",
    "contracts/",
    "state/mainnet",
    "state/testnet",
    "state/paper",
)
_TERMINAL_HIDDEN_SURFACES: Tuple[str, ...] = (
    "Proprietary alpha engines and the strategy library",
    "Private paper, testnet and mainnet execution books",
    "Live trading controls (HALT, FLATTEN, ARM)",
    "Go-Live admin and arming",
    "System logs, phones and jobs",
    "Super-Admin console",
)

APEX_EDITIONS: Dict[str, Dict[str, Any]] = {
    "prime": {
        "id": "prime",
        "name": "APEX PRIME",
        "short_name": "PRIME",
        "index": "01",
        "kind": "internal_full_fund_os",
        "tagline": "Internal Full Fund OS",
        "audience": "Owner, founders and the internal fund desk (read-only investor view for LPs)",
        "purpose": "Everything we run in-house to manage assets: every desk, engine, book and control.",
        "accent": "#ff6a2b",
        "accent_name": "Ember",
        "default_theme": "apex-ember",
        "commercial": False,
        "owner_only": False,
        "viewer_allowed": True,
        "viewer_read_only": True,
        "control_allowed": True,
        "execution_authority": "OWNER_ARMED_ONLY",
        "license_tiers": ("proprietary_desk",),
        "default_route": "#/home",
        "viewer_default_route": "#/home",
        "includes": (
            "All internal desks", "Full module estate", "Strategy library", "Neural Command", "War Room", "Risk",
            "Capital & Go-Live", "System & Super-Admin",
        ),
        "ip_firewall": {
            "enforced": False,
            "proprietary_alpha_models_included": True,
            "live_execution_models_included": True,
            "strategy_source_exposed": True,
            "execution_authority": "OWNER_ARMED_ONLY",
            "hidden_surfaces": (),
            "excluded_code_prefixes": (),
        },
        "three_plane_isolation": {"enforced": False},
    },
    "intafaced": {
        "id": "intafaced",
        "name": "APEX INTAFACED",
        "short_name": "INTAFACED",
        "index": "02",
        "kind": "in_house_mm_native_exchange_desk",
        "tagline": "In-House MM & Native Exchange Desk",
        "audience": "Owner only: in-house market-making next to the 14 execution venues and the native Intafaced desk",
        "purpose": "Quote, hedge and guard our own market-making book on Intafaced, alongside the 14 execution venues.",
        "accent": "#22e6d6",
        "accent_name": "Electric Cyan",
        "default_theme": "midnight-cyan",
        "commercial": False,
        "owner_only": True,
        "viewer_allowed": False,
        "viewer_read_only": True,
        "control_allowed": True,
        "execution_authority": "OWNER_ARMED_ONLY",
        "license_tiers": ("proprietary_desk",),
        "default_route": "#/intafaced",
        "viewer_default_route": "#/licensed",
        "includes": ("MM quote planner", "Inventory skew", "14-venue hedge network", "Toxic-flow guards", "Launch rules"),
        "ip_firewall": {
            "enforced": False,
            "proprietary_alpha_models_included": True,
            "live_execution_models_included": True,
            "strategy_source_exposed": False,
            "execution_authority": "OWNER_ARMED_ONLY",
            "hidden_surfaces": (),
            "excluded_code_prefixes": (),
        },
        "three_plane_isolation": {
            "enforced": True,
            "planes": ("apex_proprietary_account", "intafaced_builder_fee_address", "customer_plane"),
            "apex_account_mode": "unified",
            "intafaced_builder_mode": "standard",
            "apex_reads_customer_orders": False,
            "apex_holds_customer_funds": False,
            "shares_builder_fee_address": False,
            "apex_pays_builder_fee": False,
        },
    },
    "terminal": {
        "id": "terminal",
        "name": "APEX TERMINAL",
        "short_name": "TERMINAL",
        "index": "03",
        "kind": "commercial_licensed_terminal",
        "tagline": "Commercial Licensed Bloomberg-Better Terminal",
        "audience": "Licensed hedge funds, family offices, pro traders and read-only LPs",
        "purpose": "Execution algos, cost-saving tooling and pro charting for clients, with zero proprietary alpha.",
        "accent": "#f5b544",
        "accent_name": "Sovereign Gold",
        "default_theme": "bloomberg-amber",
        "commercial": True,
        "owner_only": False,
        "viewer_allowed": True,
        "viewer_read_only": True,
        "control_allowed": False,
        "execution_authority": "NONE",
        "license_tiers": ("hedge_fund", "family_office", "individual_pro", "lp_viewer"),
        "default_route": "#/licensed",
        "viewer_default_route": "#/licensed",
        "includes": (
            "6 execution algos", "TCA & toxicity guard", "Cost & netting toolkit", "Pro charts & L2 depth", "Markets & rates",
        ),
        "ip_firewall": {
            "enforced": True,
            "proprietary_alpha_models_included": False,
            "live_execution_models_included": False,
            "strategy_source_exposed": False,
            "execution_authority": "NONE",
            "hidden_surfaces": _TERMINAL_HIDDEN_SURFACES,
            "excluded_code_prefixes": _TERMINAL_EXCLUDED_CODE_PREFIXES,
        },
        "three_plane_isolation": {"enforced": False},
    },
}

EDITION_TIER_MAP: Dict[str, str] = {
    "proprietary_desk": "prime",
    "hedge_fund": "terminal",
    "family_office": "terminal",
    "individual_pro": "terminal",
    "lp_viewer": "terminal",
}


def _jsonable_edition(spec: Mapping[str, Any]) -> Dict[str, Any]:
    """Deep copy with tuples as lists so every edition payload is plain-JSON safe and mutation-proof."""

    def _conv(obj: Any) -> Any:
        if isinstance(obj, Mapping):
            return {str(k): _conv(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [_conv(v) for v in obj]
        return obj

    return _conv(spec)


def get_edition(edition_id: Optional[str]) -> Dict[str, Any]:
    """Return a defensive copy of one canonical edition (``prime`` | ``intafaced`` | ``terminal``)."""
    key = str(edition_id or "").strip().lower()
    if key not in APEX_EDITIONS:
        raise ValueError(f"unknown APEX edition: {edition_id!r}; expected one of {list(EDITION_IDS)}")
    return _jsonable_edition(APEX_EDITIONS[key])


def list_editions(role: Optional[str] = None) -> List[Dict[str, Any]]:
    """The editions visible to ``role``: viewer/LP roles never see the owner-only INTAFACED desk and are read-only."""
    viewer = role is not None and _is_viewer_or_lp_role(str(role).strip().lower())
    out: List[Dict[str, Any]] = []
    for eid in EDITION_IDS:
        spec = APEX_EDITIONS[eid]
        if viewer and not spec["viewer_allowed"]:
            continue
        item = _jsonable_edition(spec)
        if role is not None:
            item["read_only"] = bool(viewer or not spec["control_allowed"])
        out.append(item)
    return out


def edition_for_tier(tier: Optional[str]) -> str:
    """Canonical edition for a license tier (unknown tiers fail closed to the IP-firewalled TERMINAL edition)."""
    return EDITION_TIER_MAP.get(str(tier or "").strip().lower(), "terminal")


def resolve_edition_access(
    license_cfg: Optional[Mapping[str, Any]],
    role: Optional[str],
    edition_id: Optional[str] = None,
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Resolve whether ``(license, role)`` may open ``edition_id`` and what it may do there (fail-closed).

    Layered on ``resolve_workspace``: an edition can only narrow ``can_control`` (TERMINAL has no execution authority,
    INTAFACED is owner-only, LP/viewer roles are always read-only) and never widen it.
    """
    ws = resolve_workspace(license_cfg, role, now=now)
    requested = str(edition_id or "").strip().lower()
    fallback = edition_for_tier(ws["tier"])
    eid = requested if requested in APEX_EDITIONS else fallback
    reasons: List[str] = list(ws["reasons"])
    if requested and requested not in APEX_EDITIONS:
        reasons.append(f"unknown edition {requested!r}; falling back to {fallback}")
    is_internal = ws["tier"] == "proprietary_desk"
    if eid == "terminal":
        allowed = bool(ws["valid"])
    elif eid == "prime":
        allowed = bool(ws["valid"] and is_internal)
    else:  # intafaced: owner-only desk on the proprietary tier, never for viewer/LP roles
        allowed = bool(ws["valid"] and is_internal and ws["can_control"])
    if not allowed:
        if eid != "terminal":
            reasons.append(f"{APEX_EDITIONS[eid]['name']} is not available to this license/role; IP-firewalled TERMINAL served")
        eid = "terminal"
    spec = APEX_EDITIONS[eid]
    can_control = bool(allowed and ws["can_control"] and spec["control_allowed"])
    return {
        "edition": eid,
        "name": spec["name"],
        "allowed": allowed,
        "requested": requested or None,
        "tier": ws["tier"],
        "role": ws["role"],
        "can_control": can_control,
        "read_only": not can_control,
        "ip_firewall_enforced": bool(spec["ip_firewall"]["enforced"]),
        "execution_authority": spec["execution_authority"] if can_control else "NONE",
        "default_theme": spec["default_theme"],
        "default_route": spec["default_route"] if can_control else spec["viewer_default_route"],
        "reasons": reasons,
    }


def ip_firewall_violations(payload: Any, edition_id: str = "terminal") -> List[str]:
    """Every proprietary code/state path or hidden-surface label found inside ``payload`` (empty when it is clean).

    Intended as a release gate for anything served under the commercial TERMINAL edition: it scans all keys and string
    values for the edition's excluded code prefixes and firewalled surface names.
    """
    spec = APEX_EDITIONS.get(str(edition_id or "").strip().lower())
    if spec is None or not spec["ip_firewall"]["enforced"]:
        return []
    needles = tuple(spec["ip_firewall"]["excluded_code_prefixes"]) + tuple(spec["ip_firewall"]["hidden_surfaces"])
    found: List[str] = []

    def _walk(obj: Any) -> None:
        if isinstance(obj, Mapping):
            for k, v in obj.items():
                _walk(str(k))
                _walk(v)
        elif isinstance(obj, (list, tuple, set, frozenset)):
            for v in obj:
                _walk(v)
        elif isinstance(obj, str):
            low = obj.lower().replace("\\", "/")
            for needle in needles:
                if needle.lower() in low and needle not in found:
                    found.append(needle)

    _walk(payload)
    return found


# --------------------------------------------------------------------------- Sensitive data & URL scrubbing
# Scrub any EVM / Hyperliquid 0x wallet address (40+ hex chars) completely.
_EVM_ADDR_RE = re.compile(r"0[xX][0-9a-fA-F]{40,}")
# Scrub any external or executable URL scheme so zero external URLs ever appear in tear sheets.
_URL_SCHEME_RE = re.compile(
    r"(?:https?|ftp|ftps|ws|wss|file|javascript|vbscript|data)\s*:\s*[^\s<>\"'`)]*",
    re.IGNORECASE,
)
_PROTO_REL_URL_RE = re.compile(r"(?<![A-Za-z0-9:])//[A-Za-z0-9][A-Za-z0-9.-]+\.[A-Za-z]{2,}[^\s<>\"'`)]*")


def scrub_sensitive_text(value: Any) -> str:
    """Scrub 0x addresses and external/executable URLs from a string value (pre-escaping)."""
    if value is None:
        return ""
    text = str(value)
    text = _EVM_ADDR_RE.sub("[REDACTED]", text)
    text = _URL_SCHEME_RE.sub("[URL REMOVED]", text)
    text = _PROTO_REL_URL_RE.sub("[URL REMOVED]", text)
    return text


_scrub_text = scrub_sensitive_text


def _esc(value: Any) -> str:
    """Scrub addresses/URLs and HTML-escape (including quotes) for safe HTML text/attribute output."""
    return html.escape(scrub_sensitive_text(value), quote=True)


def _finite(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if math.isfinite(f) else None


def _fmt_pct(val: Any, signed: bool = True, decimals: int = 2) -> str:
    f = _finite(val)
    if f is None:
        return "&mdash;"
    pct = f * 100.0
    if signed:
        sign = "+" if pct > 0 else ""
        return f"{sign}{pct:.{decimals}f}%"
    return f"{pct:.{decimals}f}%"


def _fmt_ratio(val: Any, decimals: int = 2, suffix: str = "") -> str:
    f = _finite(val)
    if f is None:
        return "&mdash;"
    return f"{f:.{decimals}f}{suffix}"


def _fmt_int(val: Any) -> str:
    f = _finite(val)
    if f is None:
        return "&mdash;"
    return f"{int(round(f)):,}"


def _tone_cls(val: Any, higher_is_better: bool = True) -> str:
    f = _finite(val)
    if f is None or abs(f) < 1e-12:
        return "neu"
    good = (f > 0) if higher_is_better else (f < 0)
    return "pos" if good else "neg"


def _heat_cls(val: Any) -> str:
    f = _finite(val)
    if f is None:
        return "hm-empty"
    if f >= 0.03:
        return "hm-pos-hi"
    if f > 0.0:
        return "hm-pos-lo"
    if f <= -0.03:
        return "hm-neg-hi"
    if f < 0.0:
        return "hm-neg-lo"
    return "hm-flat"


# Strictly allowlisted LP-safe export fields for external tear-sheet summaries.
# Any field outside these explicit allowlists (e.g., operator_email, hostname,
# private_ip, internal_notes, debug_dump, credentials, etc.) is dropped outright.
LP_SAFE_LEDGER_FIELDS: Tuple[str, ...] = (
    "verified",
    "chain_valid",
    "status",
    "lines",
    "entries",
    "ledger_present",
    "ledger_lines",
    "ledger_books",
    "registered_books",
    "books",
    "ledger_first_t",
    "ledger_last_t",
    "first_entry",
    "last_entry",
    "as_of",
    "at",
    "head_hash",
    "head_prefix",
    "ledger_head_prefix",
    "fills_chaining_on",
    "anchors",
    "timestamp_anchors",
    "custody",
    "audit_status",
    "verification_mode",
    "merkle_root",
)
_LP_SAFE_LEDGER_SET = frozenset(LP_SAFE_LEDGER_FIELDS)

LP_SAFE_GOVERNANCE_FIELDS: Tuple[str, ...] = (
    "max_dd_stop",
    "max_day_loss",
    "max_dd",
    "max_day",
    "drawdown_limit",
    "daily_loss_limit",
    "hard_cap_usd",
    "cap_usd",
    "max_gross_leverage",
    "max_gross",
    "max_net_exposure",
    "max_coin_exposure",
    "max_coin",
    "margin_max",
    "audit_switches_on",
    "safety_switches",
    "kill_switch_status",
    "kill_switch_armed",
    "risk_mode",
    "governance_mode",
    "custody_model",
    "custody",
    "withdrawal_lock",
    "withdrawals_disabled",
    "reconciliation_status",
    "execution_mode",
    "venues",
    "reporting_frequency",
)
_LP_SAFE_GOVERNANCE_SET = frozenset(LP_SAFE_GOVERNANCE_FIELDS)


def _render_kv_rows(
    summary: Any,
    empty_label: str,
    *,
    allowed_keys: frozenset[str],
) -> str:
    """Render strictly allowlisted LP-safe summary fields as scrubbed, escaped table rows."""
    if not isinstance(summary, Mapping) or not summary:
        return f'<tr><td colspan="2" class="muted">{_esc(empty_label)}</td></tr>'
    rows: List[str] = []
    dropped_count = 0
    for raw_k, raw_v in summary.items():
        k_str = str(raw_k).strip()
        if not k_str:
            continue
        if k_str.lower() not in allowed_keys:
            dropped_count += 1
            continue
        label = k_str.replace("_", " ").strip().title()
        if isinstance(raw_v, bool):
            val_html = '<span class="badge ok">YES</span>' if raw_v else '<span class="badge muted-b">NO</span>'
        elif isinstance(raw_v, (int, float)):
            f = _finite(raw_v)
            val_html = "&mdash;" if f is None else _esc(f"{raw_v:,}" if isinstance(raw_v, int) else f"{f:.4g}")
        elif isinstance(raw_v, (list, tuple)):
            joined = ", ".join(
                scrub_sensitive_text(item)
                for item in raw_v[:12]
                if not isinstance(item, Mapping)
            )
            val_html = _esc(joined) if joined else "&mdash;"
        elif isinstance(raw_v, Mapping):
            parts = [
                f"{scrub_sensitive_text(sk)}: {scrub_sensitive_text(sv)}"
                for sk, sv in list(raw_v.items())[:8]
                if str(sk).strip().lower() in allowed_keys and not isinstance(sv, Mapping)
            ]
            val_html = _esc("; ".join(parts)) if parts else "&mdash;"
        else:
            s = scrub_sensitive_text(raw_v).strip()
            val_html = _esc(s) if s else "&mdash;"
        rows.append(f"<tr><th>{_esc(label)}</th><td class=\"num\">{val_html}</td></tr>")
    if not rows:
        if dropped_count > 0:
            return '<tr><td colspan="2" class="muted">Internal / non-LP fields omitted ([REDACTED]).</td></tr>'
        return f'<tr><td colspan="2" class="muted">{_esc(empty_label)}</td></tr>'
    return "\n".join(rows)


def render_tearsheet_html(
    brand_cfg: Optional[Mapping[str, Any]],
    metrics: Optional[Mapping[str, Any]],
    monthly_matrix: Optional[Sequence[Mapping[str, Any]]],
    ledger_summary: Optional[Mapping[str, Any]],
    governance_summary: Optional[Mapping[str, Any]],
) -> str:
    """Render a self-contained, print/PDF-ready LP / Family Office executive tear sheet HTML document.

    Security guarantees
    -------------------
    - Zero external CDNs, fonts, images, links, or scripts (100% inline CSS, system fonts).
    - Every string is scrubbed of ``0x[0-9a-fA-F]{40}`` addresses and external URLs, then HTML-escaped.
    - Theme overrides are strictly validated as hex-only allowlisted CSS custom properties.
    """
    bcfg = dict(brand_cfg) if isinstance(brand_cfg, Mapping) else {}
    m = dict(metrics) if isinstance(metrics, Mapping) else {}
    mm = list(monthly_matrix) if isinstance(monthly_matrix, Sequence) and not isinstance(monthly_matrix, (str, bytes)) else []

    # Resolve theme strictly (silently ignore non-hex / disallowed overrides in tear sheet rendering).
    req_theme = str(bcfg.get("theme") or DEFAULT_THEME).strip().lower()
    theme_id = req_theme if req_theme in THEME_PRESETS else DEFAULT_THEME
    safe_overrides: Dict[str, str] = {}
    raw_overrides = bcfg.get("css_vars")
    if isinstance(raw_overrides, Mapping):
        for rk, rv in raw_overrides.items():
            if isinstance(rk, str) and rk in _ALLOWED_CSS_VAR_SET and isinstance(rv, str) and _HEX_COLOR_RE.fullmatch(rv):
                safe_overrides[rk] = rv.lower()
    theme_css_block = render_theme_css(theme_id, overrides=safe_overrides or None)

    firm_name = _esc(bcfg.get("firm_name") or bcfg.get("name") or "APEX Institutional")
    strategy_name = _esc(bcfg.get("strategy_name") or bcfg.get("subtitle") or "Systematic Market-Neutral Portfolio")
    classification = _esc(bcfg.get("classification") or "CONFIDENTIAL — LP / FAMILY OFFICE TEAR SHEET")
    as_of = _esc(bcfg.get("as_of") or "Snapshot")
    currency = _esc(bcfg.get("currency") or "USD")
    disclaimer = _esc(
        bcfg.get("disclaimer")
        or (
            "Read-only informational report prepared for qualified institutional and family-office recipients. "
            "Past performance is not indicative of future results. Figures are net of modelled fees and funding "
            "where stated and do not constitute an offer to sell or a solicitation to buy any instrument."
        )
    )

    # Headline KPI cards
    kpis = [
        ("CAGR", _fmt_pct(m.get("cagr"), signed=True), _tone_cls(m.get("cagr"), True), "Annualized compound"),
        ("Ann. Volatility", _fmt_pct(m.get("ann_vol"), signed=False), "neu", "Sample stdev (ann.)"),
        ("Sharpe Ratio", _fmt_ratio(m.get("sharpe")), _tone_cls(m.get("sharpe"), True), "Risk-adjusted return"),
        ("Sortino Ratio", _fmt_ratio(m.get("sortino")), _tone_cls(m.get("sortino"), True), "Downside risk-adj."),
        ("Max Drawdown", _fmt_pct(m.get("max_dd"), signed=True), "neg" if (_finite(m.get("max_dd")) or 0.0) < 0 else "neu", f"Current: {_fmt_pct(m.get('current_dd'), signed=True)}"),
        ("Calmar Ratio", _fmt_ratio(m.get("calmar")), _tone_cls(m.get("calmar"), True), f"Sample: {_fmt_int(m.get('days'))} days"),
    ]
    kpi_html = "\n".join(
        f'<div class="kpi">'
        f'<div class="kpi-lbl">{lbl}</div>'
        f'<div class="kpi-val num {tone}">{val}</div>'
        f'<div class="kpi-sub">{sub}</div>'
        f"</div>"
        for lbl, val, tone, sub in kpis
    )

    # Risk & Distribution table rows
    risk_rows = [
        ("Daily VaR (95%)", _fmt_pct(m.get("var_95"), signed=True)),
        ("Daily CVaR / ES (95%)", _fmt_pct(m.get("cvar_95"), signed=True)),
        ("Daily VaR (99%)", _fmt_pct(m.get("var_99"), signed=True)),
        ("Daily CVaR / ES (99%)", _fmt_pct(m.get("cvar_99"), signed=True)),
        ("Best Single Day", _fmt_pct(m.get("best_day"), signed=True)),
        ("Worst Single Day", _fmt_pct(m.get("worst_day"), signed=True)),
        ("Tail Ratio (95/05)", _fmt_ratio(m.get("tail_ratio"))),
    ]
    dist_rows = [
        ("Win Rate (Daily)", _fmt_pct(m.get("win_rate"), signed=False)),
        ("Profit Factor", _fmt_ratio(m.get("profit_factor"))),
        ("Omega Ratio", _fmt_ratio(m.get("omega"))),
        ("Skewness", _fmt_ratio(m.get("skew"))),
        ("Excess Kurtosis", _fmt_ratio(m.get("kurtosis"))),
        ("Benchmark Beta", _fmt_ratio(m.get("benchmark_beta"))),
        ("Benchmark Corr / IR", f"{_fmt_ratio(m.get('benchmark_corr'))} / {_fmt_ratio(m.get('information_ratio'))}"),
    ]

    risk_table_html = "\n".join(f'<tr><th>{k}</th><td class="num">{v}</td></tr>' for k, v in risk_rows)
    dist_table_html = "\n".join(f'<tr><th>{k}</th><td class="num">{v}</td></tr>' for k, v in dist_rows)

    # Monthly returns heatmap
    month_names = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    hm_rows_html: List[str] = []
    for row in mm:
        if not isinstance(row, Mapping):
            continue
        yr = _esc(row.get("year", ""))
        months_map = row.get("months") if isinstance(row.get("months"), Mapping) else {}
        cells: List[str] = [f'<th class="yr num">{yr}</th>']
        for idx_m in range(1, 13):
            mv = months_map.get(idx_m) if idx_m in months_map else months_map.get(str(idx_m))
            cls = _heat_cls(mv)
            cells.append(f'<td class="num {cls}">{_fmt_pct(mv, signed=True, decimals=2)}</td>')
        ytd_v = row.get("ytd")
        ytd_cls = _heat_cls(ytd_v)
        cells.append(f'<td class="num ytd {ytd_cls}">{_fmt_pct(ytd_v, signed=True, decimals=2)}</td>')
        hm_rows_html.append("<tr>" + "".join(cells) + "</tr>")

    if not hm_rows_html:
        hm_rows_html.append('<tr><td colspan="14" class="muted center">No monthly return history available.</td></tr>')

    ledger_rows_html = _render_kv_rows(
        ledger_summary,
        "No cryptographic ledger summary provided.",
        allowed_keys=_LP_SAFE_LEDGER_SET,
    )
    gov_rows_html = _render_kv_rows(
        governance_summary,
        "No risk governance summary provided.",
        allowed_keys=_LP_SAFE_GOVERNANCE_SET,
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{firm_name} — {strategy_name}</title>
<style>
{theme_css_block}
* {{ box-sizing: border-box; }}
@page {{ size: A4 portrait; margin: 11mm; }}
html, body {{
  margin: 0;
  padding: 0;
  background: var(--bg);
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  font-size: 12px;
  line-height: 1.42;
  -webkit-print-color-adjust: exact;
  print-color-adjust: exact;
}}
.sheet {{
  max-width: 960px;
  margin: 0 auto;
  padding: 20px 24px 24px;
}}
.masthead {{
  display: flex;
  justify-content: space-between;
  align-items: flex-end;
  gap: 16px;
  padding-bottom: 12px;
  border-bottom: 2px solid var(--accent);
  margin-bottom: 14px;
}}
.brand-kicker {{
  font-size: 10px;
  font-weight: 700;
  letter-spacing: 0.14em;
  text-transform: uppercase;
  color: var(--accent);
  margin-bottom: 3px;
}}
.firm-title {{
  margin: 0;
  font-size: 22px;
  font-weight: 700;
  letter-spacing: -0.01em;
  color: var(--text);
}}
.strat-sub {{
  margin: 2px 0 0;
  font-size: 13px;
  color: var(--soft);
}}
.meta-right {{
  text-align: right;
  font-size: 11px;
  color: var(--muted);
  white-space: nowrap;
}}
.meta-right b {{
  color: var(--text2);
}}
.kpi-grid {{
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 8px;
  margin-bottom: 14px;
}}
.kpi {{
  background: var(--card);
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 10px 11px;
}}
.kpi-lbl {{
  font-size: 9.5px;
  font-weight: 700;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--muted);
}}
.kpi-val {{
  font-size: 18px;
  font-weight: 700;
  margin: 4px 0 2px;
  color: var(--text);
}}
.kpi-sub {{
  font-size: 10px;
  color: var(--soft);
}}
.pos {{ color: var(--up); }}
.neg {{ color: var(--down); }}
.neu {{ color: var(--text); }}
.num {{
  font-variant-numeric: tabular-nums;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}}
.two-col {{
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
  margin-bottom: 14px;
}}
.panel {{
  background: var(--card);
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 12px 14px;
  margin-bottom: 14px;
  break-inside: avoid;
}}
.two-col .panel {{
  margin-bottom: 0;
}}
.panel h2 {{
  margin: 0 0 8px;
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.1em;
  text-transform: uppercase;
  color: var(--accent);
  border-bottom: 1px solid var(--line);
  padding-bottom: 5px;
}}
table {{
  width: 100%;
  border-collapse: collapse;
}}
.kv th, .kv td {{
  padding: 4px 4px;
  border-bottom: 1px solid var(--line2);
  font-size: 11.5px;
}}
.kv tr:last-child th, .kv tr:last-child td {{
  border-bottom: 0;
}}
.kv th {{
  text-align: left;
  font-weight: 500;
  color: var(--soft);
}}
.kv td {{
  text-align: right;
  color: var(--text);
  word-break: break-word;
}}
.hm th, .hm td {{
  padding: 5px 4px;
  text-align: right;
  border: 1px solid var(--line2);
  font-size: 10.5px;
}}
.hm thead th {{
  background: var(--raise);
  color: var(--muted);
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  text-align: center;
}}
.hm th.yr {{
  text-align: center;
  background: var(--raise);
  color: var(--text2);
  font-weight: 700;
}}
.hm td.ytd {{
  font-weight: 700;
  border-left: 2px solid var(--edge);
}}
.hm-pos-hi {{ background: var(--ok-bg); color: var(--up); }}
.hm-pos-lo {{ background: var(--raise); color: var(--up); }}
.hm-neg-hi {{ background: var(--bad-bg); color: var(--down); }}
.hm-neg-lo {{ background: var(--raise); color: var(--down); }}
.hm-flat {{ background: var(--card); color: var(--soft); }}
.hm-empty {{ background: var(--card); color: var(--muted); text-align: center; }}
.badge {{
  display: inline-block;
  padding: 1px 6px;
  border-radius: 4px;
  font-size: 10px;
  font-weight: 700;
  letter-spacing: 0.05em;
}}
.badge.ok {{ background: var(--ok-bg); color: var(--up); }}
.badge.muted-b {{ background: var(--muted-bg); color: var(--muted); }}
.muted {{ color: var(--muted); }}
.center {{ text-align: center; }}
.footer {{
  margin-top: 10px;
  padding-top: 8px;
  border-top: 1px solid var(--line);
  font-size: 9.5px;
  color: var(--muted);
  line-height: 1.45;
}}
@media print {{
  html, body {{
    background: #ffffff;
    color: #111827;
    font-size: 10.5px;
  }}
  .sheet {{
    max-width: 100%;
    padding: 0;
  }}
  .masthead {{
    border-bottom-color: #111827;
  }}
  .brand-kicker, .panel h2 {{
    color: #111827;
  }}
  .firm-title, .kpi-val, .kv td, .hm th.yr {{
    color: #111827;
  }}
  .strat-sub, .kpi-lbl, .kpi-sub, .kv th, .meta-right, .footer {{
    color: #4b5563;
  }}
  .kpi, .panel {{
    background: #ffffff;
    border-color: #d1d5db;
  }}
  .kv th, .kv td, .hm th, .hm td {{
    border-color: #e5e7eb;
  }}
  .hm thead th, .hm th.yr {{
    background: #f3f4f6;
    color: #111827;
  }}
  .pos, .hm-pos-hi, .hm-pos-lo {{
    color: #065f46;
  }}
  .hm-pos-hi {{ background: #d1fae5; }}
  .hm-pos-lo {{ background: #ecfdf5; }}
  .neg, .hm-neg-hi, .hm-neg-lo {{
    color: #991b1b;
  }}
  .hm-neg-hi {{ background: #fee2e2; }}
  .hm-neg-lo {{ background: #fef2f2; }}
}}
</style>
</head>
<body>
<main class="sheet">
  <header class="masthead">
    <div>
      <div class="brand-kicker">{classification}</div>
      <h1 class="firm-title">{firm_name}</h1>
      <p class="strat-sub">{strategy_name}</p>
    </div>
    <div class="meta-right">
      <div>As of: <b>{as_of}</b></div>
      <div>Reporting Currency: <b>{currency}</b></div>
      <div>Mode: <b>Read-Only Executive Tear Sheet</b></div>
    </div>
  </header>

  <section class="kpi-grid" aria-label="Headline Performance">
    {kpi_html}
  </section>

  <section class="two-col">
    <div class="panel">
      <h2>Tail Risk &amp; Extreme Returns</h2>
      <table class="kv">
        <tbody>
          {risk_table_html}
        </tbody>
      </table>
    </div>
    <div class="panel">
      <h2>Distribution &amp; Benchmark Attribution</h2>
      <table class="kv">
        <tbody>
          {dist_table_html}
        </tbody>
      </table>
    </div>
  </section>

  <section class="panel">
    <h2>Monthly Returns Matrix (Compounded Net)</h2>
    <table class="hm">
      <thead>
        <tr>
          <th>Year</th>
          {"".join(f"<th>{mn}</th>" for mn in month_names)}
          <th>YTD</th>
        </tr>
      </thead>
      <tbody>
        {"".join(hm_rows_html)}
      </tbody>
    </table>
  </section>

  <section class="two-col">
    <div class="panel">
      <h2>Forward Cryptographic Ledger</h2>
      <table class="kv">
        <tbody>
          {ledger_rows_html}
        </tbody>
      </table>
    </div>
    <div class="panel">
      <h2>Risk Governance &amp; Controls</h2>
      <table class="kv">
        <tbody>
          {gov_rows_html}
        </tbody>
      </table>
    </div>
  </section>

  <footer class="footer">
    {disclaimer}
  </footer>
</main>
</body>
</html>
"""
