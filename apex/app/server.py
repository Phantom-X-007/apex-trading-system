"""The Control Center's local web server. Standard library only; listens on 127.0.0.1 and nowhere else.

Access: a random token in state/app/token (created on first start, git-ignored with the rest of state/). The launcher opens
the page with it once; the server then keeps it in a same-site cookie. Every API call also needs the token in a header, so
no other web page can drive the controls (cross-site requests cannot set it), and only the local host names are answered.

Phones (remote.py, HL_EDGE section 83): while the owner has phone access on, the server also answers this PC's Tailscale
name, which `tailscale serve` forwards from inside the owner's private network. Team links open every page and no control:
their posts are refused here, whatever the page shows.
"""
from __future__ import annotations

import argparse
import hmac
import html
import json
import math
import mimetypes
import os
import re
import secrets
import socket
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
from pathlib import Path

from . import controls as C
from . import data as D
from . import remote as R
from . import trading as T
from . import portfolio as PF
from . import apex2_data as A2
from . import guide as GD
from . import kill_status as KS
from . import stream as ST
from . import war_room_data as WRD
from . import ddq_packager as DDQ
from .version import SHELL, VERSION
from apex.live import live_status_feeds as LSF      # Wave 61 B8: read-only live stack status readers (stdlib only at import)
from apex.live import desk_status_feeds as DSF     # Wave 61 B13: read-only liq / oracle / rate desk readers (stdlib only at import)

STATIC = Path(__file__).resolve().parent / "static"
TOKEN_FILE = D.APP / "token"
DEFAULT_PORT = 8765
COOKIE = "apex_cc"
# W63 E8: how long a browser keeps a link's cookie. The owner's is short and renewed on every owner page load (sliding), so a PC or phone
# in use stays signed in while a lost or idle one drops the owner session after this long without opening the app; opening the owner's
# link again signs it back in. A team link (view only, revocable from Phones) keeps a year.
OWNER_COOKIE_MAX_AGE_S = 14 * 24 * 3600
# Remote (HTTPS, Secure) owner sessions keep 90 days: an installed iOS web app has its own cookie store and its LOCKED page has no
# sign-in, so a 14-day idle expiry there would take HALT off the owner's phone until the app is re-added (W63 review).
OWNER_COOKIE_REMOTE_MAX_AGE_S = 90 * 24 * 3600
TEAM_COOKIE_MAX_AGE_S = 365 * 24 * 3600
OWNER_ONLY = (
    "/api/log",
    "/api/logs",
    "/api/audit",
    "/api/account/raw",
    "/api/latency",
    "/api/docs",
    "/api/doc",
    "/api/services",
    "/api/admin/control-plane",
    "/api/live/liquidation_shadow",
)   # raw logs, log/doc listings, host service diagnostics, the control audit trail, the exchange's raw answer,
    # owner-only super-admin multi-tenant control plane and exchange probes: never for view-only/licensee links
TELEGRAM_HALT_PATH = "/api/controls/telegram-halt"     # POST only, so owner only by _post's guard (controls.telegram_halt); no GET route
MAX_CONCURRENT_REQUESTS = 64
# Red-team finding #2 (slowloris on the kill switch): of those 64, a request without the owner's token keeps at most 48 once its headers are
# in, so 16 stay the owner's; a connection still sending its request line and headers holds a slot for at most PREAUTH_DEADLINE_S and is
# cut whenever a new connection needs its slot; and when every slot is busy with real work, KILL_SWITCH_OVERFLOW more connections are let in
# that answer nothing but the owner's risk reductions (HALT, FLATTEN, disarm). Risk reductions are never blocked (AGENTS.md).
OWNER_RESERVED_REQUESTS = 16
KILL_SWITCH_OVERFLOW = 4
PREAUTH_DEADLINE_S = 5.0
RISK_REDUCTIONS = ("mainnet.halt", "mainnet.flatten", "runner.halt", "runner.flatten")     # with value true; mainnet.disarm always
BUSY = b"server busy"
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_CSV_PURE_NUM = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
# What a view-only (team) link is not shown of an account the desk reads: the exchange's raw answer, every closed position at original
# entries (the accounting export's), the deposits and withdrawals, and the exchange's full value history (2026-11-18 review: the desk
# handed a team link what /api/account/raw refuses it).
VIEWER_DROP = ("raw", "closed_all", "transfers", "history")
# What only the owner is shown of the Grand Main cockpit (apex2_data._load_grand_main_live_cockpit adds these only for an owner). Both of
# the data layer's role checks treat an unknown role as the owner, so every viewer answer drops them again here (defense in depth):
# live_launch_hub is the owner's MEV launch panel (executor address, keeper logs, wallet and launch state). Drop them at the cockpit's top
# level too. tests/test_server_viewer_hardening.py fails if the loader gains an out["..."] key this list does not name.
GM_OWNER_ONLY = ("owner_mainnet_cap_usd", "internal_prop_lab", "live_edge_book", "onchain_mev", "bubblemap_alpha", "wave25_extraction",
                 "max_profit_blueprint", "live_launch_hub")
_ADDR = re.compile(r"0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")      # an address, not the start of a 64-digit hash
_ARM_PHRASE = re.compile(r"ARM MAINNET \$[\d,]+(?:\.\d+)?")
# Wave 42-A: the commercial APEX TERMINAL edition on the wire. A licensed link (a team link whose viewers.json record has role "licensed"
# or edition "terminal"), or any link asking for the edition (?edition=terminal or X-APEX-Edition: terminal), is answered only these GET
# routes, each through for_licensed(); a licensed link's POSTs are refused. The edition never touches a POST, and the owner's requests
# without it are unchanged, so HALT, FLATTEN and disarm are never blocked (AGENTS.md). /api/predictions and /api/venues/connectivity stay
# out: neither the terminal page nor client_sdk.TerminalEditionClient reads them, and they carry forward-desk equity and account reads.
LICENSED_ALLOWED_GET_PATHS: frozenset = frozenset({"/api/ping", "/api/candles", "/api/depth", "/api/options", "/api/stream", "/api/apex2",
                                                   "/api/overview"})
LICENSED_DROP_KEYS: frozenset = frozenset(VIEWER_DROP) | frozenset(GM_OWNER_ONLY) | {
    "frontier_engines_v22_1", "cross_desk_alpha_bridge", "intafaced_mm_desk", "detective_file", "detective_file_h1_h16",
    "missed_frontiers_f01_f08", "sweep_14c_closure", "meme_m7_m10_expansion", "hl_kalman_statarb", "frontier_ml_ensemble", "mt5_demo_desk",
    "tail_hedge_plan", "ledger", "master_couplings", "secrets_frontier_live", "neural_meshes_live", "composable_pod_stack",
    "unified_opportunity_radar", "retired_resurrection_lab", "max_profit_cherry_pick", "strategy_performance_ledger", "zero_collateral_golive",
    "tuesday_golive", "fleet_live_audit", "paper_book_health_audit", "total_estate_catalog", "universal_strategy_registry",
    "pre_account_verification_receipt", "zero_cap_4chain_preflight", "live_funding_readiness", "alert_triage", "alerts", "runners", "testnet",
    "mainnet", "services", "tickets", "keepalive", "loop_log", "file_path", "state_path", "cap_usd"}
# What a composite route keeps for a licensee (default deny: a key added upstream later stays private). /api/stream's mids and ctx are
# rebuilt from the public top-volume list, and the overview and apex2 pages add the public USD rate map (_rate_map).
LICENSED_KEEP = {
    "/api/overview": ("now",),
    "/api/apex2": ("at", "cross_venue_matrix", "themes"),
    "/api/stream": ("v", "ok", "at", "seq", "poll_s", "app_version", "movers24", "top"),
    "/api/options": ("available", "schema_version", "tab", "mode", "execution_mode", "paper_shadow_only", "live_order_capable", "venue",
                     "venue_fee_verified", "honest_banner", "underlying", "spot", "as_of_ms", "as_of_utc", "surface_grid", "term_structure",
                     "static_arbitrage", "safety_invariants"),
}
# Inside those, default deny too: the public USD rate quotes only (never the desk's borrowing / lending policy, leverage, cost model or
# rate-arb gate), and the options page's own no-order flags only (never the tail hedge's funding allocation).
_LICENSED_RATE_MAP_KEEP = ("status", "feed_backed", "cheapest_borrow_venue", "cheapest_borrow_instrument", "cheapest_borrow_apr_pct",
                           "highest_yield_venue", "highest_yield_instrument", "highest_yield_apr_pct", "as_of_ms")
_LICENSED_RATE_ROW_KEEP = ("rank", "category", "venue", "instrument", "tenor", "mid_apr_pct", "borrow_apr_pct", "lend_carry_apr_pct",
                           "available_liquidity_usd", "is_offshore")
_LICENSED_SAFETY_KEEP = ("paper_shadow_only", "live_order_capable", "no_mid_fills", "zero_network_io")
# Wave 50 S6-B: which /api/stream topics (?topics=a,b) a link may ask for, default deny per role. stream.py builds the envelopes and
# redacts them again per role; this decides which names reach it at all, so a topic stream.py adds later is the owner's until listed
# here. A licensed link gets the public funding rates only (before this, a licensed link without the edition header was handed the
# viewer's pnl, risk and alerts envelopes). Owner-only names never reach a team or licensed link whatever the lists say.
SSE_TOPIC_MAX = 8
SSE_TOPIC_ALIASES = {"waterfall": "pnl"}                # the War Room's P&L waterfall reads the pnl envelope
SSE_TOPICS_FOR = {"owner": frozenset(ST.TOPICS),
                  "viewer": frozenset({"pnl", "fleet", "risk", "alerts", "carry", "meme_shield"}),
                  "licensed": frozenset({"carry"})}
SSE_OWNER_ONLY_TOPICS = frozenset({"live", "live_launch_hub", "tomorrow_launch_manifest", "owner_controls", "vault_secrets", "private_rpc",
                                   "signer_key", "bot_token", "webhook_secret"})
_SSE_TOPIC_NAME = re.compile(r"[a-z0-9_]{1,32}")
_SSE_GAP_HEAD = re.compile(rb"(?:id: \d{1,20}\n)?event: replay_gap\n")     # stream.py's replay_gap frame, which carries an id line
SSE_CLIENT_MAX_FRAMES = 256                             # one SSE client's unsent frames at most, and their bytes at most (BoundedFrames)
SSE_CLIENT_MAX_BYTES = 1 << 20
LATENCY_RING_SIZE = 512
_STATE_PATH = re.compile(r"(?<![\w-])state[\\/][^\s\"'<>|,;]*")
_ABS_PATH = re.compile(r"(?:\b[A-Za-z]:[\\/]|\\\\[\w.$-]+\\|(?<![\w.:/~-])/(?:home|Users|root|var|tmp|opt|etc|usr|mnt|srv|private|Volumes|Library|media)/)"
                       r"[^\s\"'<>|,;]*")      # any other absolute path on a PC or server: a Windows drive, a share, a Unix home or system folder


def mask_addresses(o):
    """Every full 0x address in o as the portfolio page shows it to anyone: its first six and last four characters."""
    if isinstance(o, str):
        return _ADDR.sub(lambda m: m.group(0)[:6] + "…" + m.group(0)[-4:], o)
    if isinstance(o, dict):
        return {(mask_addresses(k) if isinstance(k, str) else k): mask_addresses(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [mask_addresses(v) for v in o]
    return o


def _mask_root_paths(o, roots):
    if isinstance(o, str):
        for r in roots:
            if r and r in o:
                o = o.replace(r, "<apex>")
        return o
    if isinstance(o, dict):
        return {k: _mask_root_paths(v, roots) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_mask_root_paths(v, roots) for v in o]
    return o


def _drop_key(o, key: str):
    if isinstance(o, dict):
        return {k: _drop_key(v, key) for k, v in o.items() if k != key}
    if isinstance(o, (list, tuple)):
        return [_drop_key(v, key) for v in o]
    return o


def _drop_keys(o, keys: frozenset):
    """o without any of keys at any depth, in one walk. Never changes o."""
    if isinstance(o, dict):
        return {k: _drop_keys(v, keys) for k, v in o.items() if k not in keys}
    if isinstance(o, (list, tuple)):
        return [_drop_keys(v, keys) for v in o]
    return o


def _csv_safe_cell(val):
    """Neutralize spreadsheet formula injection (L-06) while keeping pure finite numbers numeric."""
    if not isinstance(val, str) or not val:
        return val
    if val[0] not in _CSV_FORMULA_PREFIXES:
        return val
    if _CSV_PURE_NUM.match(val):
        try:
            if math.isfinite(float(val)):
                return val
        except ValueError:
            pass
    return "'" + val


def _roots() -> tuple:
    return tuple(dict.fromkeys([str(D.ROOT), str(D.ROOT).replace("\\", "/"), str(D.ROOT).replace("/", "\\")]))


def _scrub_licensed_str(s: str, roots: tuple) -> str:
    for r in roots:
        if r and r in s:
            s = s.replace(r, "<apex>")
    s = _ABS_PATH.sub("<path>", _STATE_PATH.sub("<state>", s))
    return _ADDR.sub(lambda m: m.group(0)[:6] + "…" + m.group(0)[-4:], s)


def _scrub_licensed(o, roots: tuple):
    """Every string, dict keys included: full addresses shortened; the checkout folder, state/ paths and any other absolute path masked."""
    if isinstance(o, str):
        return _scrub_licensed_str(o, roots)
    if isinstance(o, dict):
        return {(_scrub_licensed_str(k, roots) if isinstance(k, str) else k): _scrub_licensed(v, roots) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_scrub_licensed(v, roots) for v in o]
    return o


def _finite_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _public_rate_map(rm):
    """The public USD rate quotes of a rate map (_LICENSED_RATE_MAP_KEEP, _LICENSED_RATE_ROW_KEEP), or None."""
    if not isinstance(rm, dict):
        return None
    rows = rm.get("rows") if isinstance(rm.get("rows"), list) else []
    return {**{k: rm[k] for k in _LICENSED_RATE_MAP_KEEP if k in rm},
            "rows": [{k: r[k] for k in _LICENSED_RATE_ROW_KEEP if k in r} for r in rows if isinstance(r, dict)]}


def _rate_map(o: dict):
    """The public USD rate map wherever a page carries it (client_sdk._resolve_rate_map's places), or None."""
    d = lambda v: v if isinstance(v, dict) else {}
    iw, isum = d(o.get("intel_workbench")), d(o.get("intel_summary"))
    for pool in (o, iw, d(iw.get("intel_summary")), isum, d(o.get("overview")), d(o.get("master_desks_board")),
                 d(d(iw.get("intel_summary")).get("master_desks_board")), d(isum.get("master_desks_board")), d(iw.get("master_desks_board"))):
        if isinstance(pool.get("usd_rate_map"), dict):
            return pool["usd_rate_map"]
    return None


def for_licensed(path: str, obj):
    """The answer the commercial APEX TERMINAL edition gets: a team link's (for_viewer), then only the route's public market part
    (LICENSED_KEEP), less every proprietary key at any depth (LICENSED_DROP_KEYS), with full addresses, the PC's folder and state/ paths
    masked. Never changes obj (it can be the owner's cached value); the same input always gives the same answer."""
    src = for_viewer(path, obj)
    if isinstance(src, dict):
        keep = LICENSED_KEEP.get(path)
        out = {k: v for k, v in src.items() if keep is None or k in keep}
        rm = _public_rate_map(_rate_map(src)) if path in ("/api/overview", "/api/apex2") else None
        if rm is not None:
            out["usd_rate_map"] = rm
        out = _drop_keys(out, LICENSED_DROP_KEYS)
        if path == "/api/stream":                              # the public mainnet market of the top-volume coins: no testnet, no held coin
            top = [c for c in (src.get("top") or []) if isinstance(c, str)]
            mn = lambda k: (src.get(k) if isinstance(src.get(k), dict) else {}).get("mainnet")
            for k in ("mids", "ctx"):
                out[k] = {"mainnet": {c: mn(k)[c] for c in top if c in mn(k)} if isinstance(mn(k), dict) else {}}
            for k in ("mids_at", "ctx_at"):                    # when they were read: the page's LIVE / NO PRICES pill (live.js)
                out[k] = {"mainnet": mn(k) if _finite_num(mn(k)) else None}
            nxt = (src.get("clock") if isinstance(src.get("clock"), dict) else {}).get("funding_next_ms")
            out["clock"] = {"funding_next_ms": nxt if _finite_num(nxt) else None}      # not the PC's own pass schedule
        if path == "/api/options" and isinstance(out.get("safety_invariants"), dict):
            out["safety_invariants"] = {k: v for k, v in out["safety_invariants"].items() if k in _LICENSED_SAFETY_KEEP}
        if path == "/api/overview":
            out["version"] = VERSION
        out["edition"] = "terminal"
    else:
        out = _drop_keys(src, LICENSED_DROP_KEYS)
    return _scrub_licensed(out, _roots())


def _link_role(tok: str, owner: str):
    """'owner', 'viewer', 'licensed' or None, from ONE read of viewers.json (as remote.role, constant-time): a licensed link revoked
    between two reads can never come back as a plain team link. Licensed: the record says role "licensed" or edition "terminal"."""
    if not tok:
        return None
    if hmac.compare_digest(tok.encode(), owner.encode()):
        return "owner"
    for v in R.viewers():
        if hmac.compare_digest(tok.encode(), str(v.get("token", "")).encode()):
            lic = str(v.get("role") or "").strip().lower() == "licensed" or str(v.get("edition") or "").strip().lower() == "terminal"
            return "licensed" if lic else "viewer"
    return None


def for_viewer(path: str, obj):
    """The answer a view-only link gets: the owner's, less what only the owner sees. Never changes obj (it can be a cached value)."""
    roots = _roots()
    if path == "/api/shocks":                                  # a shock can name the wallet that moved: shortened, as everywhere else
        return _mask_root_paths(mask_addresses(obj), roots)
    if not isinstance(obj, dict):
        return _mask_root_paths(mask_addresses(obj), roots)
    out = dict(obj)
    if path == "/api/desk":
        for k in ("live", "mainnet"):
            a = out.get(k)
            if isinstance(a, dict):
                a = {kk: v for kk, v in a.items() if kk not in VIEWER_DROP}
                if isinstance(a.get("flows"), dict):          # when money moved in or out, and how much: the ledger again
                    a["flows"] = {kk: v for kk, v in a["flows"].items() if kk != "events"}
                out[k] = a
        out = mask_addresses(out)
    elif path == "/api/controls" and isinstance(out.get("jobs"), list):   # W63 E7 (defense in depth): no job log path or pid
        out["jobs"] = [{**j, "last": ({k: j["last"][k] for k in C.JOB_LAST_VIEWER_KEYS if k in j["last"]} or None)}
                       if isinstance(j, dict) and isinstance(j.get("last"), dict) else j for j in out["jobs"]]
    elif path == "/api/testnet":                               # H-02: drop raw operational logs for view-only links
        for k in ("keepalive", "loop_log"):
            out.pop(k, None)
    elif path == "/api/runner":                                # H-02: drop order ticket logs for view-only links
        out.pop("tickets", None)
    elif path == "/api/portfolio":                             # H-02: drop nested exchange value history for view-only links
        out = _drop_key(out, "history")
    elif path == "/api/apex2":                                 # 2026-11-20 security review: the treasury ledger is the owner's, and
        out.pop("ledger", None)                                # exchange error text in the stops record can carry an address
    elif path == "/api/mainnet":                               # Wave 57 B3: strip owner-only cap_usd, arm_phrase, HMAC mac, dry_run sizing & journal rows
        phrase = out.pop("arm_phrase", None)
        # W66: a viewer sees only "halt"; which file holds it (the loop's own HALT or the fleet's GLOBAL_HALT) is the owner's
        out = _drop_keys(out, frozenset({"cap_usd", "arm_phrase", "halt_own", "global_halt", "halt_by"}))
        if isinstance(out.get("armed"), dict):
            out["armed"] = {k: v for k, v in out["armed"].items() if k != "mac"}
        if isinstance(out.get("dry_run"), dict):
            out["dry_run"] = {
                k: v for k, v in out["dry_run"].items()
                if k in ("ran", "ok", "preview", "status", "orders", "gross", "failed")
            }
        if isinstance(out.get("book"), dict):
            out["book"] = {k: v for k, v in out["book"].items() if k != "journal"}
        if isinstance(out.get("readiness"), dict) and isinstance(out["readiness"].get("items"), list):
            items = []
            for item in out["readiness"]["items"]:
                if not isinstance(item, dict):
                    items.append(item)
                    continue
                it = dict(item)
                if it.get("key") in ("armed", "limits", "funds", "within_cap", "dry_run"):
                    it.pop("todo", None)
                    it["detail"] = ""
                else:
                    for fld in ("detail", "todo"):
                        val = it.get(fld)
                        if isinstance(val, str):
                            if isinstance(phrase, str) and phrase and phrase in val:
                                val = val.replace(phrase, "[owner-only]")
                            val = _ARM_PHRASE.sub("[owner-only]", val)
                            it[fld] = val
                items.append(it)
            out["readiness"] = {**out["readiness"], "items": items}
    elif path == "/api/cockpit":                               # Sprint 13: viewer always gets read-only workspace preset posture
        out["role"] = "viewer"
        out["default_workspace"] = "family_office_lp"
        if isinstance(out.get("workspaces"), list):
            out["workspaces"] = [
                {**w, "can_control": False, "force_read_only": True, "recommended": (w.get("id") == "family_office_lp")}
                for w in out["workspaces"]
                if isinstance(w, dict)
            ]
        if "panel_modes" in out:
            pm = out.get("panel_modes")
            if isinstance(pm, list):
                if pm and all(isinstance(x, dict) for x in pm):
                    out["panel_modes"] = [
                        x for x in pm
                        if str(x.get("id") or x.get("mode") or "").strip().lower() == "investor"
                    ]
                else:
                    kept_pm = [
                        x for x in pm
                        if (isinstance(x, str) and x.strip().lower() == "investor")
                        or (isinstance(x, dict) and str(x.get("id") or x.get("mode") or "").strip().lower() == "investor")
                    ]
                    out["panel_modes"] = kept_pm if kept_pm else ["investor"]
            elif isinstance(pm, dict):
                out["panel_modes"] = {k: v for k, v in pm.items() if str(k).strip().lower() == "investor"}
            else:
                out["panel_modes"] = ["investor"]
        for k in GM_OWNER_ONLY:
            out.pop(k, None)
        gm = out.get("grand_main_stack")
        if isinstance(gm, dict):
            gm_v = _drop_keys(dict(gm), frozenset(GM_OWNER_ONLY) | {"cap_usd", "file_path", "state_path"})     # at any depth
            if isinstance(gm_v.get("venue_split_100k"), list):
                scrubbed_vs = []
                for row in gm_v["venue_split_100k"]:
                    if not isinstance(row, dict):
                        continue
                    r_v = dict(row)
                    vid = str(r_v.get("venue_id") or "")
                    if vid == "hyperliquid_perp":
                        r_v["execution_status"] = "PAPER_SHADOW_ONLY (HL live path gated on ARMED)"
                    elif vid == "hip3_builder":
                        r_v["execution_status"] = "PAPER_SHADOW_ONLY (HL unified path gated on ARMED)"
                    scrubbed_vs.append(r_v)
                gm_v["venue_split_100k"] = scrubbed_vs
            if isinstance(gm_v.get("master_all_stacks"), dict):
                ms_v = dict(gm_v["master_all_stacks"])
                if isinstance(ms_v.get("ambition_tiers"), list):
                    ms_v["ambition_tiers"] = [
                        t for t in ms_v["ambition_tiers"]
                        if isinstance(t, dict) and t.get("audience") != "INTERNAL_OWNER_ONLY"
                    ]
                ms_v.pop("repo_strategy_census", None)
                ms_v.pop("prop_lab_tickets_count", None)
                ms_v.pop("prop_lab_venues_active", None)
                ms_v.pop("prop_lab_planned_notional_usd", None)
                ms_v.pop("prop_lab_plan_sha16", None)
                gm_v["master_all_stacks"] = ms_v
            out["grand_main_stack"] = gm_v
    elif path == "/api/war-room":                              # Sprint 13: drop any internal trace/log blobs for viewers
        out.pop("trace", None)
        out.pop("raw_log", None)
    elif path == "/api/ddq":                                   # Sprint 13: scrub local folder root_name for external LP/viewers
        if "root_name" in out:
            out["root_name"] = "APEX"
        if isinstance(out.get("meta"), dict):
            out["meta"] = {**out["meta"], "root_name": "APEX"}
    elif path == "/api/admin/control-plane":                   # Sprint 14 defense-in-depth: never expose Super-Admin data to viewers
        return {"owner_only": False, "error": "SUPER_ADMIN_ONLY"}
    elif path.startswith("/api/live/"):                        # Wave 61 B8: balances, seals, caps and finding detail are the owner's
        out.pop(LSF.OWNER_DETAIL, None)
    elif path in DSF.ROUTES:                                   # Wave 61 B13: paper P&L, per-coin metrics, ladders and errors are the owner's
        out.pop(LSF.OWNER_DETAIL, None)
    out = mask_addresses(out)                                  # every viewer answer: no full address, whatever the route
    if isinstance(out.get("machine"), dict):                   # the PC's folder path (overview, services)
        out["machine"] = {k: v for k, v in out["machine"].items() if k != "root"}
    return _mask_root_paths(out, roots)



def app_build() -> int:
    """The newest modification time of the app's own code (apex/app/*.py, static/app.js, sw.js, and static/v2/*). Taken once when the
    process starts (APP_BUILD); a later, larger value means the files on disk are newer than the code this process is running."""
    here = Path(__file__).resolve().parent
    newest = 0.0
    v2_dir = here / "static" / "v2"
    files = list(here.glob("*.py")) + [here / "static" / "app.js", here / "static" / "sw.js"]
    if v2_dir.is_dir():
        files.extend(p for p in v2_dir.iterdir() if p.suffix in (".js", ".css", ".html"))
    for f in files:
        try:
            newest = max(newest, f.stat().st_mtime)
        except OSError:
            continue
    return int(newest)


APP_BUILD = app_build()


def ping() -> dict:
    """Open to anyone who can reach the port, so it carries no detail: the last error is its type only."""
    err = D.PROCESS.get("last_error") or {}
    return {"app": "apex-control-center", "version": VERSION, "now": D.iso_now(), "started": D.PROCESS.get("started"), "app_build": APP_BUILD,
            "code_changed_since_start": app_build() > APP_BUILD, "warm_last_ok": D.PROCESS.get("warm_last_ok"), "last_error": err.get("type")}


def warm_once() -> bool:
    """One round of what the warm thread keeps built. Every failure is logged once per distinct error (D.note_error) instead of being
    swallowed; warm_last_ok moves only when the whole round worked."""
    ok = True
    for name, fn in (("desk", lambda: T.desk()), ("overview", lambda: D.overview()), ("strategies", lambda: D.strategies()), ("portfolio", lambda: PF.page()),
                     ("gear_glide", lambda: C.gear_glide_tick())):       # last: the testnet gear, one step toward its target after each ok pass
        try:
            fn()
        except Exception as e:
            ok = False
            D.note_error(f"warm:{name}", e)
    if ok:
        D.PROCESS["warm_last_ok"] = D.iso_now()
    return ok


def warm_research() -> None:
    """Once on boot, on its own thread: start the War Room go-live and DDQ memo warm-ups (each on a daemon thread of its own, so the first
    page never pays for the static audit), then build the deterministic research pages. A failure is logged, never raised: a warm-up
    must never stop the server from starting."""
    for name, fn in (
        ("war_room_go_live", lambda: WRD.prewarm_go_live(D.ROOT)),
        ("ddq", lambda: DDQ.prewarm_ddq(D.ROOT)),
        ("arsenal", lambda: A2.arsenal(D.ROOT)),
        ("options", lambda: A2.options_surface(D.ROOT)),
        ("predictions", lambda: A2.predictions(D.ROOT)),
        ("venue_connectivity", lambda: A2.venue_connectivity(D.ROOT)),
        ("frontier_v20_suites", lambda: A2.warm_frontier_v20_suites(D.ROOT)),
    ):
        try:
            fn()
        except BaseException as e:
            D.note_error(f"warm:{name}", e)


_ACTIVE_SERVERS: list = []


def _write_token_file(path: Path, tok: str) -> None:
    """Write a secret token atomically with owner-only (0o600) permissions before placing it at path (M-07)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(tmp, flags, 0o600)
        try:
            f = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
        with f:
            f.write(tok)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def token() -> str:
    D.APP.mkdir(parents=True, exist_ok=True)
    try:
        t = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if len(t) >= 32:
            return t
    except OSError:
        pass
    t = secrets.token_urlsafe(32)
    _write_token_file(TOKEN_FILE, t)
    return t


def rotate_owner_token() -> dict:
    """Audit A10: replace state/app/token atomically and update active servers in memory so old phone links stop at once."""
    D.APP.mkdir(parents=True, exist_ok=True)
    new_tok = secrets.token_urlsafe(32)
    _write_token_file(TOKEN_FILE, new_tok)
    for srv in list(_ACTIVE_SERVERS):
        srv.token = new_tok
    return {"rotated": True, "at": D.iso_now(), "note": "owner link replaced: all previous owner sessions and Home Screen links are revoked; reopen APEX Control Center.bat on this PC for the new QR"}


def _json_default(o):
    if isinstance(o, (set, frozenset)):
        return sorted(o)
    if isinstance(o, Path):
        return str(o)
    if hasattr(o, "isoformat"):
        return o.isoformat()
    try:
        import numpy as np
        if isinstance(o, np.generic):
            return o.item()
    except ImportError:
        pass
    return str(o)


def _clean(o):
    """NaN and infinities are not JSON: they go out as null."""
    if isinstance(o, float):
        return o if o == o and o not in (float("inf"), float("-inf")) else None
    if isinstance(o, dict):
        return {str(k): _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    return o


# ------------------------------------------------------------------------------------------------ Wave 50 S6-B: stream topics, backpressure, latency
def stream_topics(raw, role: str) -> tuple:
    """The /api/stream topics a link gets for ?topics=raw: lower-cased, aliases resolved, deduplicated in order, at most SSE_TOPIC_MAX,
    and only those SSE_TOPICS_FOR[role] lists (an unknown role gets the licensed list). Never raises."""
    vals = raw if isinstance(raw, (list, tuple)) else ([] if raw is None else [raw])
    allowed = SSE_TOPICS_FOR.get(role, SSE_TOPICS_FOR["licensed"])
    out = []
    for part in ",".join(str(v) for v in vals)[:256].split(","):
        name = SSE_TOPIC_ALIASES.get(part.strip().lower(), part.strip().lower())
        if (_SSE_TOPIC_NAME.fullmatch(name) and name in allowed and name not in out
                and not (role != "owner" and name in SSE_OWNER_ONLY_TOPICS)):
            out.append(name)
    return tuple(out[:SSE_TOPIC_MAX])


class LatencyRing:
    """This process's last answer times in ms (end of a request's headers to its answer's headers), for the P50/P95 on /api/health.
    Numbers only: no path, client or token is kept."""

    def __init__(self, size: int = LATENCY_RING_SIZE):
        self._ms, self._lock, self.total = deque(maxlen=max(1, int(size))), threading.Lock(), 0

    def record(self, ms) -> None:
        if _finite_num(ms) and ms >= 0:
            with self._lock:
                self._ms.append(float(ms))
                self.total += 1

    def summary(self) -> dict:
        with self._lock:
            xs, total = sorted(self._ms), self.total
        rank = lambda p: round(xs[max(0, math.ceil(p * len(xs)) - 1)], 3) if xs else None      # nearest rank
        return {"window": self._ms.maxlen, "samples": len(xs), "total": total, "p50_ms": rank(0.50), "p95_ms": rank(0.95), "max_ms": rank(1.0)}


LATENCY = LatencyRing()
_SSE_LOCK = threading.Lock()
SSE_BACKPRESSURE = {"dropped_frames": 0}


def sse_backpressure() -> dict:
    with _SSE_LOCK:
        return {**SSE_BACKPRESSURE, "max_frames": SSE_CLIENT_MAX_FRAMES, "max_bytes": SSE_CLIENT_MAX_BYTES}


class BoundedFrames:
    """One SSE client's write queue, between stream.serve and the socket. stream.serve hands it whole frames (write) and sends them
    (flush); a burst past max_frames or max_bytes before a flush (a Last-Event-ID replay of up to 128 ticks and their topic envelopes)
    loses its oldest frames first. Every tick and topic envelope carries the full current state, so the newest still bring the page up
    to date (stream.py already hands a live stream that fell behind the latest tick only). The newest frame, the retry hint and the
    replay_gap notice are never dropped; the count dropped goes out as an SSE comment (EventSource and live.js ignore it) and into
    /api/health. A stalled reader holds at most this bound here, until the socket's 30 s write timeout ends its stream."""

    def __init__(self, raw, max_frames: int = None, max_bytes: int = None):
        self.raw = raw
        self.max_frames = max(1, int(SSE_CLIENT_MAX_FRAMES if max_frames is None else max_frames))
        self.max_bytes = max(1, int(SSE_CLIENT_MAX_BYTES if max_bytes is None else max_bytes))
        self.q, self.size, self.dropped = deque(), 0, 0

    def write(self, frame) -> int:
        b = bytes(frame)
        self.q.append((b, b.startswith(b"retry:") or _SSE_GAP_HEAD.match(b) is not None))
        self.size += len(b)
        while len(self.q) > self.max_frames or self.size > self.max_bytes:
            i = next((k for k in range(len(self.q) - 1) if not self.q[k][1]), None)
            if i is None:
                break
            self.size -= len(self.q[i][0])
            del self.q[i]
            self.dropped += 1
            with _SSE_LOCK:
                SSE_BACKPRESSURE["dropped_frames"] += 1
        return len(b)

    def flush(self) -> None:
        note, self.dropped = self.dropped, 0
        try:
            while self.q:
                b, keep = self.q.popleft()
                if note and not keep:                     # where the gap is: after the retry hint, before the frames kept
                    self.raw.write(b": backpressure: %d older frame(s) dropped\n\n" % note)
                    note = 0
                self.size -= len(b)
                self.raw.write(b)
            self.raw.flush()
        except BaseException:                             # a timed-out or vanished socket: nothing is kept to write to it again
            self.q.clear()
            self.size = self.dropped = 0
            raise

    def close(self) -> None:
        try:
            self.flush()
        except (OSError, ValueError):                     # the client went away: what was left is dropped with it
            self.q.clear()
            self.size = self.dropped = 0


class _EditionHeaders:
    """A request's headers that also say X-APEX-Edition: terminal, with http.client's case-insensitive get()."""

    def __init__(self, base):
        self._base = base

    def get(self, name, default=None):
        return "terminal" if str(name).lower() == "x-apex-edition" else self._base.get(name, default)


class _SSEClient:
    """The handler as stream.serve sees it: the handler itself, but writing through a BoundedFrames queue, with the topics granted
    (X-Apex-Topics, on a 200 only) and the time to headers (X-Apex-Latency-Ms) added to the stream's headers, and, when the server
    chose the APEX TERMINAL edition, headers that say so (stream.py reads only the raw query and header, which can differ)."""

    def __init__(self, h, topics: tuple, terminal: bool = False):
        object.__setattr__(self, "_h", h)
        object.__setattr__(self, "_topics", topics)
        object.__setattr__(self, "_code", None)
        object.__setattr__(self, "wfile", BoundedFrames(h.wfile))
        if terminal:
            object.__setattr__(self, "headers", _EditionHeaders(h.headers))

    def __getattr__(self, name):
        return getattr(object.__getattribute__(self, "_h"), name)

    def __setattr__(self, name, value):
        setattr(self._h, name, value)

    def send_response(self, code, message=None):
        object.__setattr__(self, "_code", code)
        self._h.send_response(code, message)

    def end_headers(self):
        if self._topics and self._code == 200:
            self._h.send_header("X-Apex-Topics", ",".join(self._topics))
        self._h._latency_header()
        self._h.end_headers()


def _liquidation_shadow():
    # Lane A ships independently. The route becomes available when its provider lands.
    try:
        provider = import_module(".liquidation_shadow_data", __package__)
    except ModuleNotFoundError as exc:
        if exc.name != f"{__package__}.liquidation_shadow_data":
            raise
        raise KeyError("liquidation shadow provider unavailable") from None
    return provider.snapshot(D.ROOT)


def routes():
    q1 = lambda q, k, d="": (q.get(k) or [d])[0]
    return {
        "/api/ping": lambda q: ping(),
        "/api/overview": lambda q: _overview(),
        "/api/health": lambda q: {**D.HEALTH.get(), "blocks": D.health_blocks(D.HEALTH.get().get("lines") or []),
                                  "server_latency": LATENCY.summary(), "sse_backpressure": sse_backpressure()},
        "/api/runners": lambda q: {"runners": D.runners_overview()},
        "/api/runner": lambda q: D.runner_detail(q1(q, "name")),
        "/api/testnet": lambda q: D.testnet(),
        "/api/testnet/live": lambda q: D.live_testnet_account(),
        "/api/book": lambda q: D.book(q1(q, "name")),
        "/api/papers": lambda q: D.paper_books(),
        "/api/estate": lambda q: D.estate(),
        "/api/statarb": lambda q: D.statarb(),
        "/api/attention": lambda q: {"growth_lost": D.growth_lost()},
        "/api/research": lambda q: D.research(),
        "/api/strategies": lambda q: D.strategies(),
        "/api/desk": lambda q: T.desk(),
        "/api/desk/timings": lambda q: dict(T.TIMINGS),
        "/api/liquidity": lambda q: T.liquidity(),
        "/api/mainnet/liquidity": lambda q: T.mainnet_liquidity(),
        "/api/testnet/markets": lambda q: T.testnet_markets(),
        "/api/builder/check": lambda q: T.builder_check(),
        "/api/latency": lambda q: D.CACHE.get("latency", 30, T.latency_probe),     # eight requests to the exchange: at most one probe in 30 s
        "/api/account/raw": lambda q: {"raw": (T.live_account() or {}).get("raw")},
        "/api/portfolio": lambda q: PF.page(),
        "/api/mainnet": lambda q: D.mainnet(),
        "/api/services": lambda q: D.services(),
        "/api/logs": lambda q: {"logs": D.logs_list()},
        "/api/log": lambda q: D.log_tail(q1(q, "name"), int(q1(q, "n", "400") or 400), q1(q, "grep")),
        "/api/docs": lambda q: {"docs": D.docs_list()},
        "/api/doc": lambda q: D.doc(q1(q, "name")),
        "/api/controls": lambda q: C.catalog(),          # the viewer projection by default; the GET handler passes the owner's role
        "/api/audit": lambda q: {"audit": C.audit_tail(int(q1(q, "n", "300") or 300))},
        "/api/apex2": lambda q: A2.page(),
        "/api/candles": lambda q: A2.candles(q1(q, "coin"), q1(q, "interval", "1h") or "1h"),   # one public mainnet read, cached 60 s
        "/api/depth": lambda q: A2.depth(q1(q, "coin")),                                        # one public mainnet L2 read, cached 15 s
        "/api/ideas": lambda q: A2.ideas(),
        "/api/shocks": lambda q: A2.shocks(),
        "/api/guide": lambda q: GD.v2_guide(),               # the plain-English help of the new app (guide.V2_GUIDE): fixed text, nothing read from state
        "/api/kill_status": lambda q: KS.snapshot(D.ROOT),   # Audit A9: mainnet loop heartbeat, HALT/FLATTEN flag-to-effect, off-machine runbook
        "/api/stream": lambda q: ST.POLLER.once(),           # ?once=1: one live snapshot (the page's fallback poll); without it, an event stream (ST.serve)
        "/api/cockpit": lambda q: A2.cockpit(D.ROOT),        # Sprint 13: Visual Intelligence Cockpit (Venue Constellation, Regime DNA, 5s Brief, Workspaces)
        "/api/sim-studio": lambda q: A2.sim_studio(D.ROOT),  # Sprint 13: Interactive Simulation & Strategy Studio (offline, zero orders)
        "/api/war-room": lambda q: A2.war_room(D.ROOT),      # Sprint 13: Executive War-Room (PnL Waterfall, Liquidation Magnet, AI Council, Go-Live 10-Gate)
        "/api/ddq": lambda q: A2.ddq(D.ROOT),                # Sprint 13: AIMA Institutional Investor DDQ JSON payload (zero secrets, address-scrubbed)
        "/api/admin/control-plane": lambda q: A2.admin_control_plane(D.ROOT, role="owner"),  # Sprint 14: Owner-only Super-Admin Control Plane (403 locked via OWNER_ONLY)
        "/api/arsenal": lambda q: A2.arsenal(D.ROOT),        # Sprint 15: Complete Old+New Strategy Arsenal, APEX Prime v3 Super-Stack & 10-Pillar Certifier
        "/api/options": lambda q: A2.options_surface(D.ROOT),  # Sprint 15: Arbitrage-Free Gatheral SVI Options Vol Surface & Funding-Financed Tail-Crash Insurance
        "/api/venues/connectivity": lambda q: A2.venue_connectivity(D.ROOT),  # Sprint 16: 4-Layer Multi-Venue Connectivity & Adapter Verification Hub
        "/api/predictions": lambda q: A2.predictions(D.ROOT),  # Sprint 16: Live Predictions, On-Disk Forward Desk & Multi-Stack Equity/Correlation Telemetry
        # Wave 61 B8: the Live stack panel's read-only status feeds; fail closed to UNKNOWN; owner_detail dropped for viewers (for_viewer)
        "/api/live/liquidation_shadow": lambda q: _liquidation_shadow(),
        "/api/live/mt5_bridge": lambda q: LSF.mt5_bridge(D.ROOT),
        "/api/live/fleet_reconcile": lambda q: LSF.fleet_reconcile(D.ROOT),
        "/api/live/carry_runner": lambda q: LSF.carry_runner(D.ROOT),
        "/api/live/kernels": lambda q: LSF.kernels(D.ROOT),
        "/api/live/stage5_7": lambda q: LSF.stage5_7(D.ROOT),
        "/api/live/ws_health": lambda q: LSF.ws_health(D.ROOT),
        "/api/live/relay_fanout": lambda q: LSF.relay_fanout(D.ROOT),
        # Wave 61 B13: the liq / oracle / rate desks' sealed paper files; fail closed to UNKNOWN; owner_detail dropped for viewers
        "/api/desk/o4_alert": lambda q: DSF.o4_alert(D.ROOT),
        "/api/desk/o2_liq_map_engine": lambda q: DSF.o2_liq_map_engine(D.ROOT),
        "/api/desk/o1_liquidation_shadow": lambda q: DSF.o1_liquidation_shadow(D.ROOT),
        "/api/desk/o3_oracle_lag": lambda q: DSF.o3_oracle_lag(D.ROOT),
        "/api/desk/r1_rate_map": lambda q: DSF.r1_rate_map(D.ROOT),
    }


def _overview() -> dict:
    """The overview, with the testnet account's figures as the exchange gives them. The runner's own day figure is equity against the
    day's opening balance, so money paid in reads as profit (2026-11-17: a top-up showed as +$201,835 'today')."""
    o = D.overview()
    if not isinstance(o.get("testnet"), dict):
        return o
    try:
        a = T.live_account()
        if a.get("ok"):
            return {**o, "testnet": {**o["testnet"], "equity": a.get("equity"), "day_pnl": ((a.get("windows") or {}).get("1d") or {}).get("total_pnl"),
                                     "equity_source": "exchange"}}
        why = D.redact(str(a.get("error") or "the exchange read did not succeed"))[:200]
    except Exception as e:
        D.note_error("overview:live_account", e)
        why = type(e).__name__
    # The exchange could not be read: what is shown is the runner's own last figure, and the page is told so instead of being left to
    # take it for the live one (through the outage of 2026-11-17/18 the equity simply stopped moving).
    return {**o, "testnet": {**o["testnet"], "equity_source": "runner", "equity_error": why}}


# What /v2/ and /static/ serve, by suffix: the Windows registry can map these wrongly, and internal docs (*.md, LICENSE-*) are never served (Audit A11).
V2_TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".woff2": "font/woff2"}
STATIC_SUFFIXES = frozenset({".js", ".css", ".html", ".svg", ".png", ".ico", ".woff2", ".webmanifest"})


class _Conn:
    """One accepted connection: still before its headers (pre: may be cut), on a kill-switch overflow slot, holding a shared slot."""
    __slots__ = ("sock", "kill", "t0", "pre", "shared")

    def __init__(self, sock, kill: bool):
        self.sock, self.kill, self.t0, self.pre, self.shared = sock, kill, time.monotonic(), True, False


def _risk_reduction(action: str, params) -> bool:
    """HALT / FLATTEN switched on, or mainnet disarmed: what an overflow slot answers, and nothing else."""
    if action == "mainnet.disarm":
        return True
    return action in RISK_REDUCTIONS and isinstance(params, dict) and params.get("value") is True


def _preview_risk_reduction(path: str, raw: bytes) -> bool:
    """An owner POST sent from the investor preview that is a risk reduction on /api/control (W63 E2): the only preview POST let through."""
    if path != "/api/control":
        return False
    try:
        body = json.loads(raw or b"{}")
    except (ValueError, json.JSONDecodeError):
        return False
    return isinstance(body, dict) and _risk_reduction(str(body.get("action", "")), body.get("params"))


class App(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128                           # W62 E4: listen() backlog; the default 5 could refuse a HALT connection under a burst
    allow_reuse_address = sys.platform != "win32"      # on Windows it would let a second server bind the same port

    def __init__(self, addr, tok: str, max_concurrent: int = MAX_CONCURRENT_REQUESTS, owner_reserved: int = None,
                 kill_overflow: int = KILL_SWITCH_OVERFLOW, preauth_s: float = PREAUTH_DEADLINE_S):
        super().__init__(addr, Handler)
        self.token = tok
        self.routes = routes()
        self.port = self.server_address[1]
        self._req_sem = threading.BoundedSemaphore(max_concurrent)          # every connection holds one of these (or a kill-switch one)
        if owner_reserved is None:
            owner_reserved = OWNER_RESERVED_REQUESTS * max_concurrent // MAX_CONCURRENT_REQUESTS
        owner_reserved = min(max(int(owner_reserved), 0), max_concurrent - 1)
        self._shared_sem = threading.BoundedSemaphore(max_concurrent - owner_reserved)   # ...and a request without the owner's token this too
        self._kill_sem = threading.BoundedSemaphore(max(int(kill_overflow), 1))
        self.preauth_s = float(preauth_s)
        self._conns, self._conns_lock = {}, threading.Lock()                # socket -> _Conn, while its thread runs
        _ACTIVE_SERVERS.append(self)

    def _evict(self, c: "_Conn"):
        """Under the lock: cut a connection that has not finished its headers, and hand its slot back now."""
        self._conns.pop(c.sock, None)
        (self._kill_sem if c.kill else self._req_sem).release()
        try:
            c.sock.shutdown(socket.SHUT_RDWR)                                # its thread reads end-of-stream and ends
        except OSError:
            pass

    def process_request(self, request, client_address):
        kill = False
        with self._conns_lock:
            now = time.monotonic()
            for c in [c for c in self._conns.values() if c.pre and now - c.t0 > self.preauth_s]:
                self._evict(c)                                               # a slow drip past the header deadline
            admitted = self._req_sem.acquire(blocking=False)
            if not admitted:
                pre = [c for c in self._conns.values() if c.pre]
                if pre:                                                      # full: the oldest unfinished request makes room
                    self._evict(min(pre, key=lambda c: (c.kill, c.t0)))
                admitted = self._req_sem.acquire(blocking=False)
            if not admitted:
                admitted = kill = self._kill_sem.acquire(blocking=False)
            if admitted:
                self._conns[request] = _Conn(request, kill)
        if not admitted:
            return self._busy(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._release(request)
            raise

    def _busy(self, request):
        try:
            request.settimeout(2)
            request.sendall(
                b"HTTP/1.1 503 Service Unavailable\r\n"
                b"Content-Type: text/plain\r\n"
                b"Content-Length: 11\r\n"
                b"Retry-After: 2\r\n"
                b"Connection: close\r\n\r\n" + BUSY
            )
        except OSError:
            pass
        finally:
            self.shutdown_request(request)

    def after_headers(self, sock, owner: bool, kill_ok: bool) -> str:
        """The request's headers are in: 'ok', 'kill' (an overflow slot: only a risk reduction may pass), 'busy' or 'gone' (cut)."""
        with self._conns_lock:
            c = self._conns.get(sock)
            if c is None:
                return "gone"
            c.pre = False                                                    # from here it is never cut
            if c.kill:
                return "kill" if kill_ok else "busy"
            if owner or c.shared:
                return "ok"
            c.shared = self._shared_sem.acquire(blocking=False)
            return "ok" if c.shared else "busy"

    def _release(self, request):
        with self._conns_lock:
            c = self._conns.pop(request, None)
            if c is None:                                                    # cut: its slot was handed back then
                return
            (self._kill_sem if c.kill else self._req_sem).release()
            if c.shared:
                self._shared_sem.release()

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release(request)

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], OSError):                       # a cut or vanished client is not an error
            super().handle_error(request, client_address)

    def server_close(self):
        try:
            _ACTIVE_SERVERS.remove(self)
        except ValueError:
            pass
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    server: App
    server_version = "APEX-CC/" + VERSION
    timeout = 15
    _kill_only = False                                        # on a kill-switch overflow slot: /api/control answers risk reductions only
    _t0 = None                                                # when this request's headers were in (X-Apex-Latency-Ms)

    # ------------------------------------------------------------------ plumbing
    def log_message(self, fmt, *args):
        pass

    def setup(self):
        super().setup()
        pre = getattr(self.server, "preauth_s", None)
        if pre:                                               # until the headers are in, every read waits at most this (finding #2)
            self.connection.settimeout(pre)

    def parse_request(self):
        if not super().parse_request():
            return False
        self._t0 = time.perf_counter()
        if not hasattr(self.server, "after_headers"):
            return True
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        owner = any(self._ok(t) for t in (self.headers.get("X-APEX-Token", ""), self._cookie_token(), (q.get("t") or [""])[0]))
        kill_ok = owner and self.command == "POST" and urllib.parse.urlparse(self.path).path in ("/api/control", TELEGRAM_HALT_PATH)
        slot = self.server.after_headers(self.connection, owner, kill_ok)
        self.close_connection = self.close_connection or slot != "ok"
        if slot == "gone":                                    # cut while its headers came in
            return False
        self.connection.settimeout(self.timeout)
        if slot == "busy":
            self._drain()
            self._send(503, BUSY, "text/plain", {"Retry-After": "2"})
            return False
        self._kill_only = slot == "kill"
        return True

    def _drain(self):
        """Read what body came (for at most about a second): answering over an unread body makes Windows abort the connection."""
        try:
            n = min(max(int(self.headers.get("Content-Length", "0")), 0), 65536)
            end = time.monotonic() + 1.0
            self.connection.settimeout(0.5)
            while n > 0 and time.monotonic() < end:
                b = self.rfile.read1(n)
                if not b:
                    break
                n -= len(b)
        except (OSError, ValueError):
            pass

    def _send(self, code: int, body: bytes, ctype: str, extra: dict = None, cache: str = "no-store"):
        if len(body) > 1024 and ctype.split(";")[0] in ("text/javascript", "text/css", "text/html", "application/json", "image/svg+xml") \
                and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            import gzip                                       # phones over the tailnet: the app's script goes from 215 KB to about 50 KB
            body = gzip.compress(body, 6)
            extra = {**(extra or {}), "Content-Encoding": "gzip", "Vary": "Accept-Encoding"}
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'",
        )
        self._latency_header()
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _latency_header(self):
        """X-Apex-Latency-Ms: milliseconds (3 decimals) from this request's headers to its answer's, also kept in LATENCY for the P95.
        Once per request: a second answer attempt (an error after a part-sent one) is neither timed nor counted again."""
        t0, self._t0 = self._t0, None
        if t0 is not None:
            ms = (time.perf_counter() - t0) * 1000.0
            LATENCY.record(ms)
            self.send_header("X-Apex-Latency-Ms", f"{ms:.3f}")

    def _json(self, code: int, obj):
        self._send(code, json.dumps(_clean(obj), default=_json_default).encode("utf-8"), "application/json; charset=utf-8")

    def _host(self) -> str:
        return (self.headers.get("Host") or "").lower()

    def _local_host(self) -> bool:
        return self._host() in (f"127.0.0.1:{self.server.port}", f"localhost:{self.server.port}")

    def _proxied_public(self) -> bool:
        """True when a reverse proxy (Caddy/public TLS edge) forwards an HTTPS or commercial terminal request to loopback."""
        xfp = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        if xfp == "https":
            return True
        fwd = self.headers.get("Forwarded") or ""
        if re.search(r'(?:^|[;,\s])proto="?https"?(?=$|[;,\s])', fwd, re.IGNORECASE):
            return True
        if (self.headers.get("X-APEX-Edition") or "").strip().lower() == "terminal":
            return True
        xfh = (self.headers.get("X-Forwarded-Host") or "").split(",")[0].strip().lower()
        if xfh and xfp != "http":
            host_only = xfh.rsplit(":", 1)[0] if (":" in xfh and not xfh.endswith("]")) else xfh
            if host_only not in ("", "127.0.0.1", "localhost", "[::1]"):
                return True
        return False

    def _local(self) -> bool:
        return self._local_host() and not self._proxied_public()

    def _host_ok(self) -> bool:
        h = self._host()
        return self._local_host() or h in R.hosts() or h.removesuffix(":443") in R.hosts()

    def _role(self, tok: str):
        """'owner', 'viewer', 'licensed' (a team link issued for the APEX TERMINAL licence) or None."""
        return _link_role(tok, self.server.token)

    def _terminal_edition_requested(self, q: dict) -> bool:
        """The request asks for the APEX TERMINAL projection (?edition=terminal or X-APEX-Edition: terminal): a downgrade, never more."""
        return "terminal" in ((self.headers.get("X-APEX-Edition") or "").strip().lower(), (q.get("edition") or [""])[0].strip().lower())

    def _who(self) -> str:
        """The audit's client. tailscale serve sets Tailscale-User-Login (which tailnet member is asking) on what it proxies, and that
        reaches us under the tailnet name; a direct call to 127.0.0.1 or localhost did not come through it, so the header there is only
        a claim and is audited as unverified (red-team finding #7). Kept to plain characters, so it cannot write a fake audit line."""
        ip = self.client_address[0]
        login = re.sub(r"[^\w.@+-]", "?", (self.headers.get("Tailscale-User-Login") or "").strip())[:120]
        if not login:
            return ip
        return f"{ip} {login}" if (self._host_ok() and not self._local_host()) else f"{ip} unverified:{login}"

    def _cookie_token(self) -> str:
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE:
                return v
        return ""

    def _same_session(self, header_tok: str) -> bool:
        """The page's token (the X-APEX-Token header) is the link this browser last opened (the cookie), when it carries one.
        Audit 2026-11-21, A3: the page embeds its token, and the phone's service worker serves a kept page when the PC is slow, so on a
        phone where the owner once opened the app and a team link was opened since, a kept owner page could act with the owner's token in
        a browser that now holds a team link. A page whose token is not the cookie's is answered 401: reopening the link fixes it."""
        ck = self._cookie_token()
        return not ck or hmac.compare_digest(ck.encode(), header_tok.encode())

    def _ok(self, t: str) -> bool:
        return bool(t) and hmac.compare_digest(t.encode(), self.server.token.encode())

    # ------------------------------------------------------------------ GET
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            return self._get()
        except Exception as e:                                # a missing static file, an export that failed: an answer, not a dropped connection
            D.note_error(f"GET {urllib.parse.urlparse(self.path).path[:80]}", e)
            try:
                return self._send(500, b"server error", "text/plain")
            except Exception:                                 # the client has gone, or the answer was already part sent
                return None

    def _view_as_viewer_requested(self, q: dict = None, *, allow_view_as_query: bool = False) -> bool:
        """True when an owner explicitly requests Investor Preview (strictly downgrade-only; never escalates)."""
        if (self.headers.get("X-APEX-View-As") or "").strip().lower() == "viewer":
            return True
        if q is not None:
            if (q.get("preview") or [""])[0].strip().lower() in ("investor", "viewer"):
                return True
            if allow_view_as_query and (q.get("view_as") or [""])[0].strip().lower() in ("viewer", "investor"):
                return True
        return False

    def _get(self):
        if not self._host_ok():
            return self._send(421, b"wrong host", "text/plain")
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        if url.path in ("/", "/v2", "/v2/") and "t" in q:    # first visit from a link: keep the token in a cookie (unified APEX Terminal by default)
            t = q["t"][0]
            role = self._role(t)
            if not role:
                return self._send(403, LOCKED.encode(), "text/html; charset=utf-8")
            want_classic = (q.get("classic") or [""])[0] == "1"
            is_v2 = not want_classic
            if role != "owner" and self._ok(self._cookie_token()):
                # Red-team finding #6: a team link opened in the owner's browser (one sent mid-drawdown) never replaces the owner's
                # session, which would leave HALT/FLATTEN refused. The owner sees that link's read-only view as the investor preview.
                # W63 E2: that preview is the owner's page in preview mode (_page preview=True), which keeps Exit and the kill controls and
                # sends X-APEX-View-As on its API calls; the preview lives in the unified terminal only, so the classic flag is dropped.
                C.audit({"action": "viewer_link.owner_session_kept", "ok": True, "client": self._who()})
                loc = "/v2/?preview=investor" if url.path in ("/v2", "/v2/") else "/?preview=investor"
                if role == "licensed" or self._terminal_edition_requested(q):
                    loc += "&edition=terminal"
                return self._send(303, b"", "text/plain", {"Location": loc})
            want_preview = role == "owner" and self._view_as_viewer_requested(q)
            edge_down = False
            if want_preview and self._view_as_viewer_requested():      # an edge (Caddy) downgrade by header: the read-only page, as before
                role, want_preview, edge_down = "viewer", False, True  # W64: and no owner token in it (see _page)
            # Desktop keeps SameSite=Strict; remote phones over Tailscale HTTPS use SameSite=Lax so iOS top-level links from Telegram/Notes/QR keep the session (every API/POST also requires X-APEX-Token).
            max_age = self._owner_cookie_age() if self._role(t) == "owner" else TEAM_COOKIE_MAX_AGE_S   # the token's own role, not an edge-downgraded one
            cookie = f"{COOKIE}={t}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}" if self._local() else f"{COOKIE}={t}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}; Secure"
            if self._local():                                # on the PC: drop it from the address bar
                loc = "/v2/" if url.path in ("/v2", "/v2/") else ("/?classic=1" if want_classic else "/")
                if want_preview:
                    loc += ("&preview=investor" if "?" in loc else "?preview=investor")
                if (q.get("edition") or [""])[0].strip().lower() == "terminal":
                    loc += ("&edition=terminal" if "?" in loc else "?edition=terminal")
                return self._send(303, b"", "text/plain", {"Location": loc, "Set-Cookie": cookie})
            ed_lock = "terminal" if (role == "licensed" or self._terminal_edition_requested(q)) else None
            return self._page("" if edge_down else t, role, {"Set-Cookie": cookie}, v2=(is_v2 or want_preview), edition_lock=ed_lock,
                              preview=want_preview)   # on a phone: keep the link, so Add to Home Screen saves one that opens
        tok = self._cookie_token() or self.headers.get("X-APEX-Token", "")
        real_role = self._role(tok)
        authed = real_role is not None
        downgraded = real_role == "owner" and self._view_as_viewer_requested(q)
        # W63 E2: the owner's own ?preview=investor gets the owner's page in preview mode; an X-APEX-View-As header on a page load can
        # only come from an edge proxy downgrading the session (the browser never sends it on a navigation): that stays the viewer page.
        owner_preview = downgraded and not self._view_as_viewer_requested()
        role = "viewer" if downgraded else real_role
        page_tok = "" if (downgraded and not owner_preview) else tok   # W64: an edge-downgraded page never carries the owner's token
        ed_lock = "terminal" if (real_role == "licensed" or self._terminal_edition_requested(q)) else None
        renew = None                                         # W63 E8: an owner page load renews the owner's short cookie (sliding)
        if real_role == "owner" and self._ok(self._cookie_token()):
            ck = self._cookie_token()
            renew = {"Set-Cookie": f"{COOKIE}={ck}; Path=/; HttpOnly; SameSite=Strict; Max-Age={self._owner_cookie_age()}" if self._local() else f"{COOKIE}={ck}; Path=/; HttpOnly; SameSite=Lax; Max-Age={self._owner_cookie_age()}; Secure"}
        if url.path in ("/", "/index.html"):
            if not authed:
                return self._send(401, LOCKED.encode(), "text/html; charset=utf-8")
            want_classic = (q.get("classic") or [""])[0] == "1"
            if owner_preview:                                # W63 E2: the owner's own page in preview mode (see _page)
                return self._page(tok, "owner", renew, v2=True, edition_lock=ed_lock, preview=True)
            return self._page(page_tok, role, renew, v2=(not want_classic), edition_lock=ed_lock)
        if url.path in ("/v2", "/v2/", "/v2/index.html"):      # alias to the same unified APEX Terminal
            if not authed:
                return self._send(401, LOCKED.encode(), "text/html; charset=utf-8")
            if owner_preview:
                return self._page(tok, "owner", renew, v2=True, edition_lock=ed_lock, preview=True)
            return self._page(page_tok, role, renew, v2=True, edition_lock=ed_lock)
        if url.path.startswith("/v2/"):                      # its script, style and bundled fonts, and nothing else in that folder
            p = (STATIC / "v2" / url.path[len("/v2/"):]).resolve()
            # .woff2 (2026-11-21): the type faces ship with the page (static/v2/fonts), since Inter and JetBrains Mono are not installed on
            # Windows and the page may fetch nothing from another host. The licence files beside them are not served.
            if (STATIC / "v2").resolve() not in p.parents or not p.is_file() or p.suffix not in V2_TYPES:
                return self._send(404, b"not found", "text/plain")
            ctype = V2_TYPES[p.suffix]
            return self._send(200, p.read_bytes(), ctype, cache="public, max-age=31536000, immutable" if "v" in q else "no-cache")
        if url.path == "/manifest.webmanifest":              # makes the page installable
            start_q = (q.get("start") or [""])[0]
            start_v2 = (start_q == "v2") or (not self._local() and start_q != "classic")
            base = "/v2/" if start_v2 else "/"
            # W63 E8: never the token. A start_url with ?t= puts the owner's link in the installed app's settings, the browser history and
            # every launch's address; the installed app opens on the cookie instead (Android shares the browser's; iOS 17+ copies Safari's
            # cookies at Add to Home Screen). If that cookie has expired, opening the link once signs the app back in.
            start = base
            man = {"name": "APEX Terminal", "short_name": "APEX", "start_url": start, "scope": "/", "display": "standalone",
                   "background_color": "#060706", "theme_color": "#060706",
                   "icons": [{"src": "/static/icons/apex-four-vane-192.png", "sizes": "192x192", "type": "image/png"},
                             {"src": "/static/icons/apex-four-vane-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}]}
            return self._send(200, json.dumps(man).encode("utf-8"), "application/manifest+json")
        if url.path == "/sw.js":                             # the app-shell cache (static/sw.js); served from the root so it covers every page
            return self._send(200, (STATIC / "sw.js").read_bytes(), "text/javascript; charset=utf-8", {"Service-Worker-Allowed": "/"}, cache="no-cache")
        if url.path.startswith("/static/"):
            name = url.path[len("/static/"):]
            p = (STATIC / name).resolve()
            if STATIC.resolve() not in p.parents or not p.is_file() or p.suffix.lower() not in STATIC_SUFFIXES:
                return self._send(404, b"not found", "text/plain")
            ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
            ctype = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".html": "text/html; charset=utf-8"}.get(p.suffix, ctype)   # the Windows registry can map these wrongly
            versioned = "v" in q                              # app.js?v=<mtime>: a new version has a new address, so this one never changes
            return self._send(200, p.read_bytes(), ctype, cache="public, max-age=31536000, immutable" if versioned else "public, max-age=3600")
        if url.path.startswith("/export/") and url.path.endswith(".csv"):      # accounting export: every fill, funding payment or closed position
            if not authed:
                return self._send(401, b"unauthorized", "text/plain")
            if role != "owner":                              # every fill and payment of the account: the owner's only
                return self._send(403, b"view-only link", "text/plain")
            kind = url.path[len("/export/"):-4].split("-")[0]
            if kind == "monthly_lp_pack":                    # owner-only (the role check above); every cell, the header row too, formula-safe
                import csv, io
                from . import lp_monthly_report as LP
                rows = [r for r in (LP.build_monthly_lp_csv_rows(D.ROOT) or []) if isinstance(r, dict)]
                fields = list(dict.fromkeys(k for r in rows for k in r))      # every row's columns: a row with an extra one is not a 500
                buf = io.StringIO()
                if rows:
                    w = csv.writer(buf)
                    w.writerow([_csv_safe_cell(str(k)) for k in fields])
                    w.writerows([_csv_safe_cell(r.get(k, "")) for k in fields] for r in rows)
                name = f"apex-monthly-lp-pack-{time.strftime('%Y-%m-%d')}.csv"
                return self._send(200, buf.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8", {"Content-Disposition": f'attachment; filename="{name}"'})
            if kind not in ("fills", "funding", "closed"):
                return self._send(404, b"not found", "text/plain")
            account = "mainnet" if (q.get("account") or [""])[0] == "mainnet" else "testnet"
            import csv, io
            rows = T.export_rows(kind, account)
            buf = io.StringIO()
            if rows:
                w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
                w.writeheader()
                w.writerows({k: _csv_safe_cell(v) for k, v in row.items()} for row in rows)
            name = f"apex-{account}-{kind}-{time.strftime('%Y-%m-%d')}.csv"
            return self._send(200, buf.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8", {"Content-Disposition": f'attachment; filename="{name}"'})
        if url.path == "/reports/dashboard.html":
            if not authed:
                return self._send(401, b"unauthorized", "text/plain")
            if role != "owner":
                return self._send(403, b"view-only link", "text/plain")
            p = D.ROOT / "reports" / "dashboard.html"
            return self._send(200, p.read_bytes(), "text/html; charset=utf-8") if p.exists() else self._send(404, b"run 'Rebuild static dashboard' first", "text/plain")
        if url.path == "/track_record.html":                 # the investor pack (apex.fund.track_record): this one file of state/app, nothing else there
            if not authed:
                return self._send(401, b"unauthorized", "text/plain")
            if role != "owner":                              # the owner decides who is handed it
                return self._send(403, b"view-only link", "text/plain")
            p = D.APP / "track_record.html"
            return self._send(200, p.read_bytes(), "text/html; charset=utf-8") if p.is_file() else self._send(404, b"run 'Build the track record pack' first", "text/plain")
        if real_role == "licensed" and url.path in ("/tearsheet.html", "/reports/ddq.html", "/reports/monthly_lp.html"):
            return self._send(403, b"not part of the APEX TERMINAL licence", "text/plain")    # the fund's LP reports: an investor's, not a licensee's
        if url.path == "/tearsheet.html":                    # self-contained, address-scrubbed, print/PDF-ready LP executive tear sheet
            if not authed:
                return self._send(401, b"unauthorized", "text/plain")
            return self._send(200, A2.tearsheet_html(D.ROOT).encode("utf-8"), "text/html; charset=utf-8")
        if url.path == "/reports/ddq.html":                  # self-contained, zero-CDN, address-scrubbed, print/PDF-ready AIMA Institutional Investor DDQ
            if not authed:
                return self._send(401, b"unauthorized", "text/plain")
            return self._send(200, A2.ddq_html(D.ROOT).encode("utf-8"), "text/html; charset=utf-8")
        if url.path == "/reports/monthly_lp.html":           # Wave 23: self-contained, zero-CDN, address-scrubbed Monthly LP Statement PDF/HTML
            if not authed:
                return self._send(401, b"unauthorized", "text/plain")
            from . import lp_monthly_report as LP
            return self._send(200, LP.render_monthly_lp_html(D.ROOT).encode("utf-8"), "text/html; charset=utf-8")
        if url.path.startswith("/api/"):
            if url.path == "/api/ping":
                return self._json(200, self.server.routes["/api/ping"](q))
            hdr_tok = self.headers.get("X-APEX-Token", "")
            if not hdr_tok and self._view_as_viewer_requested() and self._ok(self._cookie_token()):
                # W64: an edge-downgraded owner page carries no token (see _page), so its reads authenticate by the HttpOnly owner cookie,
                # only with the edge's X-APEX-View-As header (never the query), which forces the viewer projection below. POST is unchanged.
                hdr_tok = self._cookie_token()
            real_hrole = self._role(hdr_tok)
            if not real_hrole:
                return self._json(401, {"error": "unauthorized"})
            if not self._same_session(hdr_tok):
                return self._json(401, {"error": "another APEX link was opened in this browser since this page loaded: reload the page or open your link again"})
            # Frontier v19.0: strictly downgrade-only investor preview for authenticated owners (never elevates a viewer token)
            downgraded = real_hrole == "owner" and self._view_as_viewer_requested(
                q, allow_view_as_query=(url.path == "/api/stream")
            )
            # Wave 42-A: a licensed link, or any link asking for the APEX TERMINAL edition, gets the licensed routes and projection only
            terminal = real_hrole == "licensed" or self._terminal_edition_requested(q)
            hrole = "owner" if (real_hrole == "owner" and not downgraded and not terminal) else "viewer"
            if terminal and url.path not in LICENSED_ALLOWED_GET_PATHS:
                return self._json(403, {"ok": False, "error": "endpoint restricted in APEX TERMINAL licensed edition"})
            view = for_licensed if terminal else for_viewer
            if url.path == "/api/phone":                     # carries the links: owner only
                if hrole != "owner":
                    return self._json(403, {"error": "view-only link"})
                return self._json(200, R.page(self.server.token))
            if url.path in OWNER_ONLY and hrole != "owner":
                return self._json(403, {"error": "view-only link"})
            if url.path == "/api/candles":                   # Audit A15: owner keeps reserved candle quota separate from viewers
                res = A2.candles((q.get("coin") or [""])[0], (q.get("interval") or ["1h"])[0] or "1h", role=hrole)
                return self._json(200, for_licensed(url.path, res) if terminal else res)
            if url.path == "/api/depth":                     # Audit A15: owner keeps reserved L2 depth quota separate from viewers
                res = A2.depth((q.get("coin") or [""])[0], role=hrole)
                return self._json(200, for_licensed(url.path, res) if terminal else res)
            if url.path == "/api/stream" and "once" not in q:  # the live page's event stream: one thread per stream, capped (stream.py)
                # Wave 50 S6-B: the topics this link may have, Last-Event-ID read once here, a bounded write queue per client; stream.py
                # replays, filters and redacts again per role (a licensed link as TERMINAL, with or without the edition header).
                topics = stream_topics(q.get("topics"), "licensed" if terminal else hrole)
                lei = ST.parse_last_event_id(self.headers.get("Last-Event-ID"))
                if lei is not None:                           # an id past this process's last event (the server restarted): start
                    with ST.POLLER.cond:                      # fresh, or the stream would wait for the counter to catch up. 0, not
                        cur_seq = ST.POLLER.seq               # None: stream.py would re-read the raw header on None
                    if lei > cur_seq:
                        lei = 0
                sse = _SSEClient(self, topics, terminal=terminal)
                try:
                    if hrole == "owner":
                        return ST.serve(
                            sse,
                            still_ok=lambda: self._role(hdr_tok) == "owner",
                            role="owner",
                            topics=topics,
                            last_event_id=lei,
                        )
                    # Team link, licensed link, or owner previewing: masked by view, ended if the underlying token loses its role
                    return ST.serve(
                        sse,
                        view=lambda snap: view("/api/stream", snap),
                        still_ok=lambda: self._role(hdr_tok) == real_hrole,
                        role="licensed" if (terminal and real_hrole != "owner") else real_hrole,
                        topics=topics,
                        last_event_id=lei,
                    )
                finally:
                    sse.wfile.close()
            fn = self.server.routes.get(url.path)
            if fn is None:
                return self._json(404, {"error": "not found"})
            try:
                if url.path == "/api/cockpit":
                    try:
                        res = A2.cockpit(D.ROOT, role=hrole, total_system_wait_s=1.5)
                    except TypeError:
                        res = A2.cockpit(D.ROOT, role=hrole)
                elif url.path == "/api/controls":            # W63 E7: read only; job log paths and pids for the owner only
                    res = C.catalog(role=hrole)
                else:
                    res = fn(q)
                if terminal and url.path == "/api/apex2" and isinstance(res, dict) and _rate_map(res) is None:
                    res = {**res, "usd_rate_map": _rate_map(D.intel_summary_snapshot())}  # the overview's source: the licensee's rate map
                return self._json(200, res if hrole == "owner" else view(url.path, res))
            except KeyError as e:
                return self._json(404, {"error": "not found" if terminal else str(e).strip("'\"")})
            except Exception as e:
                D.note_error(f"GET {url.path}", e)
                if hrole != "owner":                         # a view-only link learns that it failed, not where in the code or why
                    return self._json(500, {"error": "server error" if terminal else f"server error ({type(e).__name__})"})
                tb = traceback.format_exc(limit=4)
                return self._json(500, {"error": D.redact(f"{type(e).__name__}: {e}"), "trace": D.redact(tb)})
        return self._send(404, b"not found", "text/plain")

    # ------------------------------------------------------------------ POST
    def do_POST(self):
        try:
            return self._post()
        except Exception as e:                                # a control that raised something unforeseen: an answer and a line, not a dropped connection
            D.note_error(f"POST {urllib.parse.urlparse(self.path).path[:80]}", e)
            try:
                C.audit({"action": "server.error", "path": self.path[:200], "ok": False, "error": type(e).__name__, "client": self._who()})
                return self._json(500, {"ok": False, "error": f"server error ({type(e).__name__})"})
            except Exception:
                return None

    def _post(self):
        try:                                                 # read the body first: answering before it is read makes Windows abort the connection
            n = min(max(int(self.headers.get("Content-Length", "0")), 0), 65536)
        except ValueError:
            n = 0
        raw = self.rfile.read(n) if n else b""
        if not self._host_ok():
            return self._send(421, b"wrong host", "text/plain")
        origin = self.headers.get("Origin")
        allowed = {f"http://127.0.0.1:{self.server.port}", f"http://localhost:{self.server.port}"} | {f"https://{h}" for h in R.hosts()}
        if origin and origin.lower() not in allowed:
            return self._json(403, {"ok": False, "error": "cross-origin request refused"})
        prole = self._role(self.headers.get("X-APEX-Token", ""))
        if not prole:
            return self._json(401, {"ok": False, "error": "unauthorized"})
        if not self._same_session(self.headers.get("X-APEX-Token", "")):
            C.audit({"action": "stale_page.refused", "path": self.path[:200], "ok": False, "error": "page token is not the browser's link", "client": self._who()})
            return self._json(401, {"ok": False, "error": "another APEX link was opened in this browser since this page loaded: reload the page or open your link again"})
        if prole != "owner":                                 # team links look, they never act
            if prole == "licensed":                          # Wave 42-A: the APEX TERMINAL licence has no execution authority at all
                C.audit({"action": "licensed.refused", "path": self.path[:200], "ok": False, "error": "licensed edition is read-only", "client": self._who()})
                return self._json(403, {"ok": False, "error": "licensed edition is read-only"})
            C.audit({"action": "view_only.refused", "path": self.path[:200], "ok": False, "error": "view-only link", "client": self._who()})
            return self._json(403, {"ok": False, "error": "This is a view-only link: only the owner can change anything."})
        if (self.headers.get("X-APEX-View-As") or "").strip().lower() == "viewer":
            # W63 E2: the investor preview is the owner's own page, so its risk reductions (HALT, FLATTEN, disarm on /api/control) go
            # through as the owner's: a preview never blocks the kill switch (AGENTS.md). Everything else stays refused.
            if not _preview_risk_reduction(urllib.parse.urlparse(self.path).path, raw):
                C.audit({"action": "investor_preview.refused", "path": self.path[:200], "ok": False, "error": "investor preview mode is read-only", "client": self._who()})
                return self._json(403, {"ok": False, "error": "Investor preview mode is read-only."})
            C.audit({"action": "investor_preview.risk_reduction", "path": self.path[:200], "ok": True, "client": self._who()})
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self._json(415, {"ok": False, "error": "json only"})
        url = urllib.parse.urlparse(self.path)
        try:
            body = json.loads(raw or b"{}")
            if not isinstance(body, dict):
                raise ValueError("not an object")
        except (ValueError, json.JSONDecodeError):
            return self._json(400, {"ok": False, "error": "bad json"})
        if url.path == "/api/control":
            params = body.get("params")                      # anything but an object is refused there with 400 and an audit line
            if self._kill_only and not _risk_reduction(str(body.get("action", "")), params):
                return self._json(503, {"ok": False, "error": "server busy: only HALT, FLATTEN and disarm get through right now"})
            res = C.execute(str(body.get("action", "")), {} if params is None else params, client=self._who())
            return self._json(200 if res.get("ok") else 400, res)
        if url.path == TELEGRAM_HALT_PATH:                   # Wave 50 S6-B: the owner's Telegram relay; HALT/FLATTEN/STATUS only, ships disarmed
            code, res = C.telegram_halt(body, self.headers.get("X-Telegram-Bot-Api-Secret-Token"), kill_only=self._kill_only, client=self._who())
            return self._json(code, res)
        if url.path == "/api/viewer/add":                    # Wave 44-E: the Seat Manager issues a team link or a licensed APEX TERMINAL seat
            if self._kill_only:                              # an overflow slot is for risk reductions only
                return self._json(503, {"ok": False, "error": "server busy: only HALT, FLATTEN and disarm get through right now"})
            return self._viewer_add(body)
        if url.path in ("/api/pods/control", "/api/shutdown") and self._kill_only:   # W62 E6: an overflow slot carries HALT/FLATTEN/disarm only
            return self._json(503, {"ok": False, "error": "server busy: only HALT, FLATTEN and disarm get through right now"})
        if url.path == "/api/pods/control":                  # Wave 23: owner-only independent pod pause/resume, allocation scaling & internal gate toggle (PAPER_SHADOW_ONLY)
            from apex.fund import pod_governance as PG
            try:
                res = PG.update_pod_control(
                    D.ROOT / "state" / "paper" / "grand_main_stack",
                    stack_id=str(body.get("stack_id") or "") or None,
                    halted=body.get("halted") if "halted" in body else None,
                    scale=body.get("scale") if "scale" in body else None,
                    gate_profile=body.get("gate_profile") if "gate_profile" in body else None,
                    actor=self._who(),
                    reason=str(body.get("reason") or ""),
                )
                C.audit({"action": "pod.control", "stack_id": res.get("stack_id"), "gate_profile": res.get("gate_profile"), "after": res.get("after"), "ok": True, "client": self._who()})
                A2._cache.clear()
                return self._json(200, res)
            except ValueError as e:
                C.audit({"action": "pod.control", "ok": False, "error": str(e), "client": self._who()})
                return self._json(400, {"ok": False, "error": str(e)})
        if url.path == "/api/shutdown":
            restart = body.get("restart") is True             # keepalive starts it again within 15 min; a plain stop stays stopped
            C.audit({"action": "app.shutdown", "ok": True, "restart": restart, "client": self._who()})
            if not restart:
                try:
                    (D.STATE / "app" / "APP_OFF").write_text("stopped from the Control Center; APEX Control Center.bat clears this", encoding="utf-8")
                except OSError as e:                          # without the flag keepalive would start it again: refuse the stop instead
                    return self._json(500, {"ok": False, "error": f"could not record the stop ({type(e).__name__}); the app keeps running"})
            self._json(200, {"ok": True, "restart": restart})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        return self._json(404, {"ok": False, "error": "not found"})

    def _viewer_add(self, body: dict):
        """Owner only (checked in _post). Strings only, refused with 400 and an audit line before viewers.json is touched; neither the
        new link's token nor its URL is ever answered or audited: the Seat Manager reads the URL from the owner's GET /api/phone."""
        name, role, edition = body.get("name"), body.get("role", "viewer"), body.get("edition")
        bad = ("name must be a non-empty string" if not isinstance(name, str) or not name.strip() else
               "role must be a string" if not isinstance(role, str) else
               "edition must be a string" if edition is not None and not isinstance(edition, str) else None)
        try:
            if bad:
                raise ValueError(bad)
            res = R.add_viewer(name, role=role, edition=edition)
        except ValueError as e:
            C.audit({"action": "viewer.add", "ok": False, "error": str(e)[:200], "client": self._who()})
            return self._json(400, {"ok": False, "error": str(e)})
        seat = {"id": res.get("id"), "name": res.get("name"), "role": res.get("role", "viewer"), "edition": res.get("edition")}
        C.audit({"action": "viewer.add", **seat, "ok": True, "client": self._who()})
        return self._json(200, {"ok": True, **seat})

    def _owner_cookie_age(self) -> int:
        return OWNER_COOKIE_MAX_AGE_S if self._local() else OWNER_COOKIE_REMOTE_MAX_AGE_S

    def _page(self, tok: str, role: str, extra: dict = None, v2: bool = False, edition_lock: str = None, preview: bool = False):
        """The app page for this token. preview (W63 E2): an owner asking for the investor preview (?preview=investor, or a team link
        opened in the owner's browser) gets the owner's page with <meta name="apex-preview" content="investor">, never a viewer page
        that carries the owner's token: the page then shows the viewer projection (its API calls carry X-APEX-View-As: viewer, which
        the API answers through for_viewer) while its Exit button and HALT/FLATTEN stay reachable. Only an owner page takes the flag;
        a team or licensed link's page is unchanged. W64: an owner session that an edge (Caddy) downgrades by the X-APEX-View-As header
        is rendered as the read-only viewer page with an empty tok: a page rendered as viewer by an edge downgrade never carries a token
        the API accepts as owner. Its reads authenticate by the HttpOnly cookie plus that header (viewer projection only, see _get)."""
        preview = bool(preview) and role == "owner" and v2
        name = R.viewer_name(tok) if role != "owner" else "owner"
        shown = "viewer" if role == "licensed" else role     # the page knows owner and viewer only: a licensed link gets the read-only one
        lock = edition_lock or ("terminal" if role == "licensed" else None)
        folder, prefix = (STATIC / "v2", "/v2/") if v2 else (STATIC, "/static/")
        base = folder.resolve()
        esc_ver = html.escape(VERSION, quote=True)

        def _ver_asset(m: re.Match) -> str:
            attr, rel = m.group(1), m.group(2)
            p = (folder / rel).resolve()
            try:
                ver = str(int(p.stat().st_mtime)) if (base in p.parents and p.is_file()) else esc_ver
            except OSError:
                ver = esc_ver
            return f'{attr}="{prefix}{rel}?v={ver}"'

        page = (folder / "index.html").read_text(encoding="utf-8")
        page = re.sub(rf'(?<![\w-])(src|href)="{re.escape(prefix)}([^"?#<>]+\.(?:js|css))"', _ver_asset, page)
        page = (
            page
            .replace("{{TOKEN}}", html.escape(tok, quote=True))
            .replace("{{VERSION}}", esc_ver)
            .replace("{{ROLE}}", html.escape(shown, quote=True))
            .replace("{{WHO}}", html.escape(name or "team", quote=True))
        )
        if preview:
            role_meta = f'<meta name="apex-role" content="{html.escape(shown, quote=True)}">'
            page = page.replace(role_meta, f'{role_meta}\n<meta name="apex-preview" content="investor">', 1)
        if lock:
            esc_lock = html.escape(lock, quote=True)
            role_meta = f'<meta name="apex-role" content="{html.escape(shown, quote=True)}">'
            page = page.replace(
                role_meta,
                f'{role_meta}\n<meta name="apex-edition-lock" content="{esc_lock}">',
                1,
            )
            page = page.replace("<body>", f'<body data-edition="{esc_lock}" data-edition-lock="{esc_lock}">', 1)
        return self._send(200, page.encode("utf-8"), "text/html; charset=utf-8", extra)


LOCKED = """<!doctype html><meta charset=utf-8><title>APEX Control Center</title>
<body style="background:#0b0e13;color:#c9d1d9;font:15px system-ui;display:grid;place-items:center;height:100vh;margin:0">
<div style="text-align:center"><h2 style="color:#e6edf3">APEX Control Center</h2>
<p>On the APEX PC, open it with <b>APEX Control Center.bat</b> (or the desktop shortcut).</p>
<p>On a phone, open the APEX link the owner sent you. If it stopped working, it was replaced or removed: ask for a new one.</p></div>"""


# ------------------------------------------------------------------------------------------------ start
def _already_running(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=2) as r:
            return json.loads(r.read()).get("app") == "apex-control-center"
    except Exception:
        return False


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="APEX Control Center: local dashboard and controls")
    ap.add_argument("--port", type=int, default=int(os.environ.get("APEX_APP_PORT", DEFAULT_PORT)))
    ap.add_argument("--open", action="store_true", help="open the page in the browser")
    ap.add_argument("--no-health", action="store_true", help="do not run the background status check (tests)")
    a = ap.parse_args(argv)
    if sys.stdout is None or sys.stderr is None:          # started by pythonw (the launcher): no console, so keep a log instead
        D.APP.mkdir(parents=True, exist_ok=True)
        log = open(D.APP / "server.log", "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stdout or log
        sys.stderr = sys.stderr or log
    os.chdir(D.ROOT)                                     # the system's modules read state/ and data/ relative to the checkout
    if str(D.ROOT) not in sys.path:
        sys.path.insert(0, str(D.ROOT))
    tok = token()
    url = f"http://127.0.0.1:{a.port}/?t={tok}"
    if _already_running(a.port):
        if a.open:
            webbrowser.open(url)
        print(f"APEX Control Center is already running on port {a.port}")
        return 0
    if not _port_free(a.port):
        print(f"port {a.port} is taken by another program; start with --port <n> or set APEX_APP_PORT", file=sys.stderr)
        return 2
    D.APP.mkdir(parents=True, exist_ok=True)
    srv = App(("127.0.0.1", a.port), tok)
    if not a.no_health:
        D.HEALTH.start()
        def warm():                                      # keep the busiest pages built, so a phone never waits on the exchange
            import time as _t
            while True:
                try:
                    warm_once()
                except BaseException as e:               # nothing may end this thread: the gear glide and every warm page ride on it
                    D.note_error("warm", e)
                _t.sleep(15)
        threading.Thread(target=warm, daemon=True, name="warm").start()
        threading.Thread(target=warm_research, daemon=True, name="warm-research").start()
    C.audit({"action": "app.start", "ok": True, "port": a.port, "pid": os.getpid()})
    print(f"APEX Control Center on http://127.0.0.1:{a.port}  (Ctrl+C to stop)", flush=True)
    if a.open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0
