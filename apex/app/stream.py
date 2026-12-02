"""The live stream of the Control Center 2.0 page: GET /api/stream (Server-Sent Events) and GET /api/stream?once=1 (one snapshot as JSON).

Why (owner, 2026-11-20: the new page "feels too static"): the page read each route every 20 s, so prices, open P&L and fills sat still
between reads. Asking every route every 2 s instead would multiply the exchange reads by the number of tabs and phones open. So one
poller per process reads what moves, every POLL_S, and every open stream is handed the same snapshot: N tabs make one set of reads, and
no tab makes none (the poller stops IDLE_STOP_S after the last stream closed or the last once=1 poll).

What it reads, all through the helpers the desk already uses and nothing else:
- mids: testnet allMids (trading._info, the desk's own info call) and mainnet's (trading.mainnet_mids: its kept connection, 5 s cache and
  single flight). Never more than one allMids per MIDS_MIN_S per network and dex, whatever the number of streams;
- 24 h context: metaAndAssetCtxs (prevDayPx, day volume, funding, open interest), once every CTX_EVERY_S per network;
- the accounts: trading.live_account, served from its 20 s (testnet) / 60 s (mainnet) cache, which the warm thread keeps built;
- status: data.overview through data.CACHE (20 s), for alerts, flags, notices, the loops and the hourly tick's age.

Each position's mark and open P&L are restated at the live mid: open P&L as the account read it plus size x (mid - the read's mark), and
the account's equity and P&L since the reset move by the same sum. Every figure says so ("_live" fields, "read_ms", "mids_at"); the
exchange's own figures are sent beside them unchanged.

Read-only. Every failure backs off (BACKOFF_BASE_S doubling to BACKOFF_MAX_S) and is named in "errors"; a stale figure keeps its time.
Each stream holds one server thread, so at most MAX_STREAMS are open at once (more get 503 and the page polls once=1 instead), each
closes after STREAM_MAX_S (the page reconnects at once; a phone that vanished without closing frees its slot), and a keep-alive comment
goes out every KEEPALIVE_S so proxies (tailscale serve) keep the connection.
"""
from __future__ import annotations

from collections import deque
import datetime as _dt
import hashlib
import json
import math
import re
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Mapping, Optional, Sequence, Tuple

POLL_S = 3.0                # one round of reads; the snapshot moves this often
MIDS_MIN_S = 3.0            # the least time between two allMids reads of one network (and dex)
CTX_EVERY_S = 60.0          # metaAndAssetCtxs: the 24 h context changes slowly
OVERVIEW_TTL_S = 20.0
ENGINE_EVERY_S = 10.0
BACKOFF_BASE_S = 3.0
BACKOFF_MAX_S = 60.0
MAX_STREAMS = 8
OWNER_RESERVED_SLOTS = 2    # Audit A15: reserve 2 of 8 SSE slots so viewer tabs can never push the owner to polling
KEEPALIVE_S = 15.0
STREAM_MAX_S = 600.0
IDLE_STOP_S = 60.0
RING_BUFFER_SIZE = 128      # bounded missed-event replay ring buffer for Last-Event-ID reconnects
FILLS_SENT = 15             # the newest fills of each account in every snapshot: the page toasts the ones it has not seen
TOP_N = 12                  # top coins by mainnet day volume, beside the coins held
MOVERS_N = 6
MOVERS_MIN_VOL = 1_000_000  # a coin trading less than this a day is left out of the 24 h movers (a thin book's jump is not news)
TOP_FALLBACK = ("BTC", "ETH", "SOL", "HYPE", "XRP", "DOGE", "BNB", "SUI", "AVAX", "LINK", "ENA", "kPEPE")
TOPICS: Tuple[str, ...] = ("pnl", "fleet", "risk", "alerts", "carry", "meme_shield")
_TOPIC_SET: frozenset[str] = frozenset(TOPICS)
# The hourly passes, as scripts/install_all_tasks.ps1 schedules them on the PC's clock.
PASSES = (("fund", 6, 30, "APEX fund task, hourly at HH:06:30 on the PC's clock (scripts/install_all_tasks.ps1)"),
          ("paper", 1, 30, "Paper book task, hourly at HH:01:30 on the PC's clock (scripts/install_all_tasks.ps1)"))

# Role-based SSE redaction constants (defense in depth beside server.py)
_OWNER_ONLY_KEYS: frozenset[str] = frozenset({
    "live_launch_hub",
    "tomorrow_launch_manifest",
    "owner_controls",
    "vault_secrets",
    "private_rpc",
    "signer_key",
    "bot_token",
    "webhook_secret",
})
_VIEWER_DROP_KEYS: frozenset[str] = frozenset({"raw", "closed_all", "transfers", "history"}) | _OWNER_ONLY_KEYS
_TERMINAL_SNAP_KEEP: Tuple[str, ...] = ("v", "ok", "at", "seq", "poll_s", "app_version", "movers24", "top")
_TERMINAL_PUBLIC_TOPICS: frozenset[str] = frozenset({"carry"})

_RE_HEX64 = re.compile(r"\b0x[0-9a-fA-F]{64}\b")
_RE_ADDR40 = re.compile(r"\b0x([0-9a-fA-F]{4})[0-9a-fA-F]{32}([0-9a-fA-F]{4})\b")
_RE_TG_TOKEN = re.compile(r"\b[0-9]{6,14}:[A-Za-z0-9_-]{20,80}\b")
_RE_BEARER = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_RE_ABS_PATH = re.compile(r"(?:[A-Za-z]:\\[^\s\"'<>|]+|/(?:Users|home|root|var|etc)/[^\s\"'<>|]+)")


def normalize_role(role: Any) -> str:
    """Normalize SSE caller role into OWNER | VIEWER | TERMINAL (unknown fails closed to TERMINAL)."""
    r = str(role or "").strip().upper()
    if r == "OWNER":
        return "OWNER"
    if r in ("VIEWER", "TEAM"):
        return "VIEWER"
    if r in ("TERMINAL", "LICENSED"):
        return "TERMINAL"
    return "TERMINAL"


def _scrub_str(text: str, *, strip_paths: bool = False) -> str:
    s = _RE_HEX64.sub("[REDACTED_HEX64]", text)
    s = _RE_ADDR40.sub(r"0x\1…\2", s)
    s = _RE_TG_TOKEN.sub("[REDACTED_TG_TOKEN]", s)
    s = _RE_BEARER.sub("Bearer [REDACTED]", s)
    if strip_paths:
        s = _RE_ABS_PATH.sub("<path>", s)
    return s


def _scrub_deep(obj: Any, *, drop_keys: frozenset[str] = frozenset(), strip_paths: bool = False) -> Any:
    if isinstance(obj, str):
        return _scrub_str(obj, strip_paths=strip_paths)
    if isinstance(obj, Mapping):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if ks in drop_keys:
                continue
            out[ks] = _scrub_deep(v, drop_keys=drop_keys, strip_paths=strip_paths)
        return out
    if isinstance(obj, list):
        return [_scrub_deep(item, drop_keys=drop_keys, strip_paths=strip_paths) for item in obj]
    if isinstance(obj, tuple):
        return [_scrub_deep(item, drop_keys=drop_keys, strip_paths=strip_paths) for item in obj]
    return obj


def redact_for_role(obj: Any, role: str = "VIEWER", *, is_topic_envelope: bool = False) -> Any:
    """Apply strict per-role SSE redaction (OWNER vs VIEWER vs TERMINAL) without mutating input."""
    norm = normalize_role(role)
    if norm == "OWNER":
        return _scrub_deep(obj, drop_keys=frozenset(), strip_paths=False)
    if norm == "VIEWER":
        return _scrub_deep(obj, drop_keys=_VIEWER_DROP_KEYS, strip_paths=True)

    # TERMINAL (strict allowlist: public market data only; zero accounts, alerts, live_launch_hub, or 0x leaks)
    if not isinstance(obj, Mapping):
        return _scrub_deep(obj, drop_keys=_VIEWER_DROP_KEYS, strip_paths=True)
    if is_topic_envelope:
        topic = str(obj.get("topic") or "")
        base = {
            "v": obj.get("v", 1),
            "seq": obj.get("seq"),
            "at": obj.get("at"),
            "topic": topic,
            "role": "TERMINAL",
        }
        if topic not in _TERMINAL_PUBLIC_TOPICS:
            return {**base, "changed": False, "restricted": True, "payload": {}, "delta": {}}
        raw_payload = obj.get("payload") if isinstance(obj.get("payload"), Mapping) else {}
        pub_payload = {
            "funding_next_ms": raw_payload.get("funding_next_ms"),
            "public_funding_rates": _scrub_deep(raw_payload.get("public_funding_rates") or {}, drop_keys=_VIEWER_DROP_KEYS, strip_paths=True),
        }
        return {**base, "changed": bool(obj.get("changed")), "restricted": False, "payload": pub_payload, "delta": pub_payload}

    top = [str(c) for c in (obj.get("top") or []) if isinstance(c, str)][:TOP_N]
    mids_mn = (obj.get("mids") or {}).get("mainnet") if isinstance(obj.get("mids"), Mapping) else {}
    ctx_mn = (obj.get("ctx") or {}).get("mainnet") if isinstance(obj.get("ctx"), Mapping) else {}
    pub_mids = {c: mids_mn[c] for c in top if isinstance(mids_mn, Mapping) and c in mids_mn}
    pub_ctx = {c: ctx_mn[c] for c in top if isinstance(ctx_mn, Mapping) and c in ctx_mn}
    clk = obj.get("clock") if isinstance(obj.get("clock"), Mapping) else {}
    projected: Dict[str, Any] = {k: obj[k] for k in _TERMINAL_SNAP_KEEP if k in obj}
    projected["mids"] = {"mainnet": pub_mids}
    projected["mids_at"] = {"mainnet": (obj.get("mids_at") or {}).get("mainnet") if isinstance(obj.get("mids_at"), Mapping) else None}
    projected["ctx"] = {"mainnet": pub_ctx}
    projected["ctx_at"] = {"mainnet": (obj.get("ctx_at") or {}).get("mainnet") if isinstance(obj.get("ctx_at"), Mapping) else None}
    projected["clock"] = {"funding_next_ms": clk.get("funding_next_ms")}
    projected["edition"] = "terminal"
    return _scrub_deep(projected, drop_keys=_VIEWER_DROP_KEYS, strip_paths=True)


def parse_last_event_id(raw: Any) -> Optional[int]:
    """Parse SSE Last-Event-ID safely into a positive integer, or None when absent/invalid."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or not re.fullmatch(r"[0-9]{1,12}", s):
        return None
    val = int(s)
    return val if val > 0 else None


def parse_topics_param(raw: Any) -> Tuple[str, ...]:
    """Parse comma-separated topic names filtered strictly against TOPICS."""
    if raw is None:
        return ()
    if isinstance(raw, (list, tuple)):
        items = [str(x).strip().lower() for x in raw]
    else:
        items = [x.strip().lower() for x in str(raw).split(",")]
    out: List[str] = []
    for item in items:
        if item in _TOPIC_SET and item not in out:
            out.append(item)
    return tuple(out)


def _extract_query_params(path: str) -> Dict[str, str]:
    """Minimal zero-urllib query parser (stream.py AST test forbids urllib imports)."""
    if not isinstance(path, str) or "?" not in path:
        return {}
    qs = path.split("?", 1)[1].split("#", 1)[0]
    out: Dict[str, str] = {}
    for pair in qs.split("&"):
        if not pair:
            continue
        k, _, v = pair.partition("=")
        if k:
            out[k.strip().lower()] = v.strip()
    return out


def _dict_delta(prev: Mapping[str, Any], cur: Mapping[str, Any]) -> Dict[str, Any]:
    diff: Dict[str, Any] = {}
    for k, v in cur.items():
        if k not in prev or prev[k] != v:
            diff[k] = v
    return diff


def build_topic_envelopes(
    snap: Mapping[str, Any],
    prev_snap: Optional[Mapping[str, Any]] = None,
    *,
    prev_envelopes: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Build topic-aware delta envelopes for pnl, fleet, risk, alerts, carry, and meme_shield."""
    seq = snap.get("seq", 0)
    at = snap.get("at")
    accounts = snap.get("accounts") if isinstance(snap.get("accounts"), Mapping) else {}
    tn = accounts.get("testnet") if isinstance(accounts.get("testnet"), Mapping) else {}
    mn = accounts.get("mainnet") if isinstance(accounts.get("mainnet"), Mapping) else {}
    gm = snap.get("grand_main") if isinstance(snap.get("grand_main"), Mapping) else {}
    loops = snap.get("loops") if isinstance(snap.get("loops"), list) else []
    al_list = snap.get("alerts") if isinstance(snap.get("alerts"), list) else []
    tri = snap.get("alert_triage_counts") if isinstance(snap.get("alert_triage_counts"), Mapping) else {}
    clk = snap.get("clock") if isinstance(snap.get("clock"), Mapping) else {}
    ctx_mn = (snap.get("ctx") or {}).get("mainnet") if isinstance(snap.get("ctx"), Mapping) else {}
    top = [str(c) for c in (snap.get("top") or []) if isinstance(c, str)][:TOP_N]
    errs = snap.get("errors") if isinstance(snap.get("errors"), Mapping) else {}
    fleet_meta = snap.get("fleet_summary") if isinstance(snap.get("fleet_summary"), Mapping) else {}
    meme_meta = snap.get("meme_shield") if isinstance(snap.get("meme_shield"), Mapping) else {}
    carry_meta = snap.get("carry_summary") if isinstance(snap.get("carry_summary"), Mapping) else {}

    def _acct_pnl(a: Mapping[str, Any]) -> Dict[str, Any]:
        return {
            "ok": bool(a.get("ok")),
            "equity_live": a.get("equity_live"),
            "pnl_live": a.get("pnl_live"),
            "day_live": a.get("day_live"),
            "upnl_live": a.get("upnl_live"),
            "drawdown_live": a.get("drawdown_live"),
            "positions_count": len(a.get("positions") or []),
            "fills_count": len(a.get("fills") or []),
        }

    pub_funding = {
        c: (ctx_mn[c].get("fr") if isinstance(ctx_mn.get(c), Mapping) else None)
        for c in top
        if isinstance(ctx_mn, Mapping) and c in ctx_mn
    }

    payloads: Dict[str, Dict[str, Any]] = {
        "pnl": {
            "testnet": _acct_pnl(tn),
            "mainnet": _acct_pnl(mn),
            "grand_main_nav_usd": gm.get("nav_usd"),
            "mids_at": dict(snap.get("mids_at") or {}) if isinstance(snap.get("mids_at"), Mapping) else {},
        },
        "fleet": {
            "bots_total": int(fleet_meta.get("bots_total", 11)),
            "bots_halted": int(fleet_meta.get("bots_halted", 0)),
            "bots_running": int(fleet_meta.get("bots_running", 0)),
            "bots_unknown": int(fleet_meta.get("bots_unknown", 0)),
            "global_halt_active": bool(fleet_meta.get("global_halt_active", False)),
            "rust_kernels_active": fleet_meta.get("rust_kernels_active"),
            "rust_kernels_total": fleet_meta.get("rust_kernels_total"),
            "engines_active": ((gm.get("unified_engines_status") or {}).get("active_count") if isinstance(gm.get("unified_engines_status"), Mapping) else None),
            "engines_total": ((gm.get("unified_engines_status") or {}).get("total_count") if isinstance(gm.get("unified_engines_status"), Mapping) else None),
        },
        "risk": {
            "mainnet_drawdown_live": mn.get("drawdown_live"),
            "testnet_drawdown_live": tn.get("drawdown_live"),
            "loops_running": sum(1 for lp in loops if isinstance(lp, Mapping) and lp.get("running") is True),
            "loops_total": len(loops),
            "error_sources": sorted(str(k) for k in errs.keys()),
            "error_count": len(errs),
            "kill_severity": str(fleet_meta.get("overall_severity") or "ok"),
            "global_halt_active": bool(fleet_meta.get("global_halt_active", False)),
        },
        "alerts": {
            "triage_counts": dict(tri),
            "active_count": len(al_list),
            "alert_ids": [str(a.get("id")) for a in al_list if isinstance(a, Mapping) and a.get("id")],
            "items": list(al_list),
        },
        "carry": {
            "funding_next_ms": clk.get("funding_next_ms"),
            "public_funding_rates": pub_funding,
            "carry_exec_state": str(carry_meta.get("state") or "disarmed"),
            "carry_halt_active": bool(carry_meta.get("halt_active", False)),
            "carry_flatten_active": bool(carry_meta.get("flatten_active", False)),
        },
        "meme_shield": {
            "status": str(meme_meta.get("status") or "PAPER_SHADOW_ONLY"),
            "live_order_capable": False,
            "deny_count": int(meme_meta.get("deny_count", 0)),
            "warnings_count": int(meme_meta.get("warnings_count", 0)),
            "bot_halted": bool(meme_meta.get("bot_halted", False)),
        },
    }

    prev_payloads: Dict[str, Mapping[str, Any]] = {}
    if prev_envelopes is not None:
        prev_payloads = {k: v["payload"] for k, v in prev_envelopes.items() if isinstance(v, Mapping) and isinstance(v.get("payload"), Mapping)}
    elif prev_snap is not None:
        prev_env = build_topic_envelopes(prev_snap, None)
        prev_payloads = {k: v["payload"] for k, v in prev_env.items()}

    out: Dict[str, Dict[str, Any]] = {}
    for topic in TOPICS:
        cur_p = payloads[topic]
        prev_p = prev_payloads.get(topic)
        if prev_p is None:
            delta = dict(cur_p)
            changed = True
        else:
            delta = _dict_delta(prev_p, cur_p)
            changed = bool(delta)
        out[topic] = {
            "v": 1,
            "seq": seq,
            "at": at,
            "topic": topic,
            "changed": changed,
            "payload": cur_p,
            "delta": delta,
        }
    return out


def _num(v) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return 0.0 if f == 0.0 else f


def _reject_nonfinite(tok: str) -> None:
    raise ValueError(f"non-finite JSON constant: {tok}")


def _sval(v: Any, max_len: int = 128) -> Optional[str]:
    if not isinstance(v, str):
        return None
    s = v.strip()
    return s[:max_len] if s else None


def _inum(v: Any) -> Optional[int]:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v) if (math.isfinite(v) and v.is_integer()) else None
    return None


_GM_LOCK = threading.Lock()
_GM_CACHE: Dict[str, Any] = {"sig": None, "val": None}


def _grand_main(*, direct: bool = True) -> Optional[dict]:
    """Read the cached summary. SSE disables synchronous suite computation."""
    try:
        from . import apex2_data as A2
        from . import data as D
    except Exception:
        return None
    base_gm = D.ROOT / "state" / "paper" / "grand_main_stack"
    fwd_p = base_gm / "forward_shadow_latest.json"
    sum_p = base_gm / "grand_main_summary.json"
    try:
        st = fwd_p.stat()
    except OSError:
        with _GM_LOCK:
            _GM_CACHE["sig"] = None
            _GM_CACHE["val"] = None
        return None
    try:
        st_sum = sum_p.stat()
        sum_sig = (st_sum.st_mtime_ns, st_sum.st_size)
    except OSError:
        sum_sig = None
    with A2._SUITE_LOCK:
        suite_sig = (id(A2._TOTAL_SYSTEM_CACHE.get("payload")), id(A2._FLASHLOAN_MEV_CACHE.get("payload")),
                     time.monotonic() < A2._FLASHLOAN_RETRY_AT)
    sig = (str(fwd_p), st.st_mtime_ns, st.st_size, sum_sig, suite_sig, direct)
    with _GM_LOCK:
        if _GM_CACHE["sig"] == sig:
            cached = _GM_CACHE["val"]
            return dict(cached) if isinstance(cached, dict) else None
    summary: Optional[dict] = None
    try:
        raw = json.loads(fwd_p.read_text(encoding="utf-8"), parse_constant=_reject_nonfinite)
        if isinstance(raw, dict):
            status = _sval(raw.get("status"), 64)
            if (
                status
                and raw.get("execution_mode") == "PAPER_SHADOW_ONLY"
                and raw.get("live_order_capable") is False
            ):
                gm_c = A2._load_grand_main_live_cockpit(
                    D.ROOT, role="viewer", total_system_wait_s=None if direct else 0.0, fwd_preloaded=raw,
                )
                cap_keys = [k for k in gm_c if k.startswith("live_") and k.endswith("_capable")]
                cap_k = cap_keys[0] if cap_keys else None
                if cap_k and raw.get(cap_k) is False:
                    sep = raw.get("all_exchanges_separate_snapshot")
                    sep_d = sep if isinstance(sep, dict) else {}
                    lv = raw.get("ledger_verification")
                    lv_d = lv if isinstance(lv, dict) else {}
                    nav_raw = _num(sep_d.get("ending_nav_usd"))
                    gross_raw = _num(sep_d.get("gross_leverage"))
                    nav_usd = round(nav_raw, 2) if nav_raw is not None else None
                    gross_lev = round(gross_raw, 4) if gross_raw is not None else None
                    fpb_src = gm_c.get("forward_paper_book") if isinstance(gm_c.get("forward_paper_book"), dict) else {}
                    fpb_compact = {
                        "available": bool(fpb_src.get("available") is True),
                        "provenance_tier": _sval(fpb_src.get("provenance_tier"), 64) or "NOT_INITIALIZED",
                        "execution_mode": "PAPER_SHADOW_ONLY",
                        "live_order_capable": False,
                        "starting_nav_usd": fpb_src.get("starting_nav_usd"),
                        "nav_usd": fpb_src.get("nav_usd"),
                        "cumulative_pnl_usd": fpb_src.get("cumulative_pnl_usd"),
                        "daily_pnl_usd": fpb_src.get("daily_pnl_usd"),
                        "return_pct": _num(fpb_src.get("return_pct")),
                        "ticks": _inum(fpb_src.get("ticks")),
                        "as_of_utc": _sval(fpb_src.get("as_of_utc"), 64),
                    }
                    ues_src = gm_c.get("unified_engines_status") if isinstance(gm_c.get("unified_engines_status"), dict) else {}
                    ues_items = []
                    for eng in (ues_src.get("engines") if isinstance(ues_src.get("engines"), list) else [])[:16]:
                        if not isinstance(eng, dict):
                            continue
                        eid = _sval(eng.get("id"), 64)
                        if not eid:
                            continue
                        ues_items.append({
                            "id": eid,
                            "label": _sval(eng.get("label"), 80) or eid,
                            "status": _sval(eng.get("status"), 64) or "UNKNOWN",
                            "tone": _sval(eng.get("tone"), 16) or "muted",
                            "active": bool(eng.get("active") is True),
                            "provenance_tier": _sval(eng.get("provenance_tier"), 64) or "PAPER_SHADOW_ONLY",
                            "live_order_capable": False,
                        })
                    ues_compact = {
                        "active_count": sum(1 for x in ues_items if x["active"]),
                        "total_count": len(ues_items),
                        "engines": ues_items,
                    }
                    ts_src = gm_c.get("total_system_12pillar_suite") if isinstance(gm_c.get("total_system_12pillar_suite"), dict) else {}
                    ts_hl = ts_src.get("headline") if isinstance(ts_src.get("headline"), dict) else {}
                    ts_compact = {
                        "available": bool(ts_src.get("available") is True),
                        "status": _sval(ts_src.get("status"), 48) or "UNAVAILABLE",
                        "provenance_tier": "OFFLINE_CALIBRATED_12PILLAR_MODEL",
                        "execution_mode": "PAPER_SHADOW_ONLY",
                        "live_order_capable": False,
                        "is_live_data": False,
                        "live_claims": False,
                        "max_prop_50v_cagr_pct": _num(ts_hl.get("max_prop_50v_cagr_pct")),
                        "dynamic_ratchet_cagr_pct": _num(ts_hl.get("dynamic_ratchet_cagr_pct")),
                        "max_prop_50v_sharpe": _num(ts_hl.get("max_prop_50v_sharpe")),
                        "max_prop_50v_max_dd_pct": _num(ts_hl.get("max_prop_50v_max_dd_pct")),
                        "crises_survived": _inum(ts_hl.get("crises_survived")),
                        "crises_total": _inum(ts_hl.get("crises_total")) or 7,
                        "pillar_count": _inum(ts_hl.get("pillar_count")) or _inum(ts_src.get("pillar_count")) or 12,
                    }
                    fl_src = gm_c.get("flashloan_mev_suite") if isinstance(gm_c.get("flashloan_mev_suite"), dict) else {}
                    fl_sv = fl_src.get("safety_verifier") if isinstance(fl_src.get("safety_verifier"), dict) else {}
                    fl_alloc = fl_src.get("allocator_summary") if isinstance(fl_src.get("allocator_summary"), dict) else {}
                    fl_compact = {
                        "available": bool(fl_src.get("available") is True),
                        "mode": "DRY_RUN_PLAN_ONLY",
                        "execution_mode": "DRY_RUN_PLAN_ONLY",
                        "provenance_tier": "OFFLINE_DRY_RUN_PLAN_ONLY",
                        "live_order_capable": False,
                        "is_live_data": False,
                        "live_claims": False,
                        "vectors_count": _inum(fl_src.get("vectors_count")) or 0,
                        "executable_count": _inum(fl_alloc.get("executable_count")),
                        "verdict": _sval(fl_sv.get("verdict"), 64),
                        "gates_passed": _inum(fl_sv.get("gates_passed")),
                        "gates_total": _inum(fl_sv.get("gates_total")) or 8,
                    }
                    cand = {
                        "status": status,
                        "as_of_utc": _sval(raw.get("as_of_utc"), 64),
                        "latest_bar_date": _sval(raw.get("latest_bar_date"), 32),
                        "nav_usd": (0.0 if nav_usd == 0.0 else nav_usd) if nav_usd is not None else None,
                        "gross_leverage": (0.0 if gross_lev == 0.0 else gross_lev) if gross_lev is not None else None,
                        "regime": _sval(sep_d.get("regime"), 64),
                        "ledger_entries": _inum(lv_d.get("entries")),
                        "ledger_valid": lv_d.get("valid") is True,
                        "execution_mode": "PAPER_SHADOW_ONLY",
                        cap_k: False,
                        "forward_paper_book": fpb_compact,
                        "unified_engines_status": ues_compact,
                        "total_system_12pillar_suite": ts_compact,
                        "flashloan_mev_suite": fl_compact,
                    }
                    json.dumps(cand, allow_nan=False)
                    summary = cand
    except Exception:
        summary = None
    with _GM_LOCK:
        _GM_CACHE["sig"] = sig
        _GM_CACHE["val"] = dict(summary) if isinstance(summary, dict) else None
    return summary


def _app_version() -> str:
    try:
        from . import server as _S
        v = getattr(_S, "VERSION", None)
        if isinstance(v, str) and v.strip():
            return v.strip()
    except Exception:
        pass
    return "20.0.0"


def _short(e: BaseException) -> str:
    try:
        from . import data as D
        return D.redact(f"{type(e).__name__}: {str(e)[:160]}")
    except Exception:
        return type(e).__name__


def next_funding_ms(now_s: float) -> int:
    """Hyperliquid settles funding every hour on the hour (UTC)."""
    return int((math.floor(now_s / 3600) + 1) * 3600 * 1000)


def next_pass_ms(now_s: float, minute: int, second: int) -> int:
    """The next HH:mm:ss on the PC's own clock (Task Scheduler runs the passes in local time)."""
    now = _dt.datetime.fromtimestamp(now_s).astimezone()
    t = now.replace(minute=minute, second=second, microsecond=0)
    if t <= now:
        t += _dt.timedelta(hours=1)
    return int(t.timestamp() * 1000)


# ------------------------------------------------------------------------------------------------ sources (injected in tests)
class Sources:
    """The reads, each one callable. The defaults are the desk's own helpers; tests pass fakes and nothing touches the network."""

    def __init__(self, testnet_mids: Callable = None, mainnet_mids: Callable = None, ctxs: Callable = None, account: Callable = None,
                 overview: Callable = None, engine: Callable = None, grand_main: Callable = None):
        self.testnet_mids = testnet_mids or _tn_mids
        self.mainnet_mids = mainnet_mids or _mn_mids
        self.ctxs = ctxs or _ctxs
        self.account = account or _account
        self.overview = overview or _overview
        self.engine = engine or _engine
        self.grand_main = grand_main or (lambda: _grand_main(direct=False))


def _tn_mids(dex: str = "") -> Dict[str, float]:
    from . import trading as T
    body = {"type": "allMids", **({"dex": dex} if dex else {})}
    return {k: f for k, v in (T._info(body, True, timeout=5) or {}).items() if (f := _num(v)) is not None}


def _mn_mids(coins: List[str]) -> Dict[str, float]:
    from . import trading as T
    return dict(T.mainnet_mids(coins))                 # its own 5 s cache and single flight; xyz markets when one is asked for


def _ctxs(testnet: bool):
    from . import trading as T
    body = {"type": "metaAndAssetCtxs"}
    return T._info(body, True, timeout=8) if testnet else T._mn_post(body, timeout=6)


def _account(testnet: bool) -> dict:
    from . import trading as T
    if testnet:
        return T.live_account()
    addr = T.mainnet_address()
    if not addr:
        return {"ok": False, "venue": "Hyperliquid mainnet", "error": "not connected yet: enter the account address on Go live"}
    return T.live_account(addr, testnet=False)


def _overview() -> dict:
    from . import data as D
    return D.CACHE.get("stream:overview", OVERVIEW_TTL_S, D.overview)


def _engine() -> dict:
    from . import trading as T
    return T.engine()


# ------------------------------------------------------------------------------------------------ the shared poller
class Poller:
    """One per process (POLLER). round() is one pass of reads; the thread runs it every poll_s while anyone watches."""

    def __init__(self, src: Optional[Sources] = None, clock: Callable[[], float] = time.time, poll_s: float = POLL_S,
                 mids_min_s: float = MIDS_MIN_S, ctx_every_s: float = CTX_EVERY_S, max_streams: int = MAX_STREAMS,
                 keepalive_s: float = KEEPALIVE_S, stream_max_s: float = STREAM_MAX_S, idle_stop_s: float = IDLE_STOP_S,
                 ring_size: int = RING_BUFFER_SIZE):
        self.src = src or Sources()
        self.clock = clock
        self.poll_s, self.mids_min_s, self.ctx_every_s = poll_s, mids_min_s, ctx_every_s
        self.max_streams, self.keepalive_s, self.stream_max_s, self.idle_stop_s = max_streams, keepalive_s, stream_max_s, idle_stop_s
        self.ring_size = max(1, int(ring_size))
        self.cond = threading.Condition()
        self.subs = 0
        self.wanted = 0.0                  # the last moment anyone asked (a stream open counts as asking all along)
        self.thread: Optional[threading.Thread] = None
        self.seq = 0
        self.snap: Optional[dict] = None
        self.frame: bytes = b""            # the snapshot as one SSE event, encoded once for every stream
        self.envelopes: Dict[str, Dict[str, Any]] = {}
        self._ring: Deque[Tuple[int, dict, Dict[str, Dict[str, Any]]]] = deque(maxlen=self.ring_size)
        self.last: Dict[str, float] = {}   # source -> when it was last asked
        self.next_ok: Dict[str, float] = {}
        self.fails: Dict[str, int] = {}
        self.errors: Dict[str, dict] = {}
        self.mids: Dict[str, Dict[str, float]] = {"testnet": {}, "mainnet": {}}
        self.mids_at: Dict[str, Optional[int]] = {"testnet": None, "mainnet": None}
        self.ctx: Dict[str, Dict[str, dict]] = {"testnet": {}, "mainnet": {}}
        self.ctx_at: Dict[str, Optional[int]] = {"testnet": None, "mainnet": None}
        self.accounts: Dict[str, dict] = {}
        self.overview: dict = {}
        self.overview_at: Optional[int] = None
        self.engine: dict = {}
        self.grand_main: Optional[dict] = None
        self.reads: Dict[str, int] = {}    # how many times each source was asked (tests, and /api/stream's own "reads")

    # -------------------------------------------------------------- who is watching
    def acquire(self, role: str = "owner") -> bool:
        """A stream opens: False when MAX_STREAMS are open already, or when a viewer hits the owner-reserved floor (Audit A15)."""
        with self.cond:
            if self.subs >= self.max_streams:
                return False
            if role != "owner" and self.max_streams > OWNER_RESERVED_SLOTS and self.subs >= self.max_streams - OWNER_RESERVED_SLOTS:
                return False
            self.subs += 1
            self.wanted = self.clock()
        self._ensure_thread()
        return True

    def release(self) -> None:
        with self.cond:
            self.subs = max(0, self.subs - 1)
            self.wanted = self.clock()

    def touch(self) -> None:
        with self.cond:
            self.wanted = self.clock()
        self._ensure_thread()

    def _ensure_thread(self) -> None:
        with self.cond:
            if self.thread is not None and self.thread.is_alive():
                return
            self.thread = threading.Thread(target=self._run, daemon=True, name="live-stream")
            self.thread.start()

    def _idle(self) -> bool:
        with self.cond:
            return self.subs == 0 and self.clock() - self.wanted > self.idle_stop_s

    def _run(self) -> None:
        while not self._idle():
            t0 = time.monotonic()
            try:
                self.round()
            except Exception as e:                       # nothing may end this thread while someone watches
                self._fail("round", e)
            time.sleep(max(0.05, self.poll_s - (time.monotonic() - t0)) + 0.01)
        with self.cond:
            self.thread = None

    def wait(self, after_seq: int, timeout: float) -> Optional[tuple]:
        """(number, SSE frame) of the latest snapshot once its number passes after_seq, or None when timeout passes first (send a
        keep-alive). A stream that fell behind gets the latest, never a queue of old ones."""
        end = time.monotonic() + timeout
        with self.cond:
            while self.seq <= after_seq:
                left = end - time.monotonic()
                if left <= 0:
                    return None
                self.cond.wait(left)
            return self.seq, self.frame

    def once(self, timeout: float = 8.0) -> dict:
        """One snapshot for the page's fallback poll (and the first paint): the latest, waiting up to timeout for the first one."""
        self.touch()
        end = time.monotonic() + timeout
        with self.cond:
            while self.snap is None and time.monotonic() < end:
                self.cond.wait(max(0.01, end - time.monotonic()))
            return self.snap or {"v": 1, "ok": False, "seq": 0, "error": "the live poller has not finished its first round yet"}

    # -------------------------------------------------------------- gates
    def _due(self, name: str, gap: float) -> bool:
        now = self.clock()
        if now < self.next_ok.get(name, 0.0):
            return False
        if name in self.last and now - self.last[name] < gap:
            return False
        self.last[name] = now
        self.reads[name] = self.reads.get(name, 0) + 1
        return True

    def _ok(self, name: str) -> None:
        self.fails.pop(name, None)
        self.next_ok.pop(name, None)
        self.errors.pop(name, None)

    def _fail(self, name: str, e: BaseException) -> None:
        n = self.fails[name] = self.fails.get(name, 0) + 1
        wait = min(BACKOFF_MAX_S, BACKOFF_BASE_S * 2 ** (n - 1))
        self.next_ok[name] = self.clock() + wait
        self.errors[name] = {"error": _short(e), "fails": n, "retry_in_s": round(wait, 1), "at": int(self.clock() * 1000)}

    # -------------------------------------------------------------- one round
    def held(self, net: str) -> List[str]:
        a = self.accounts.get(net) or {}
        return [str(p.get("coin")) for p in (a.get("open") or []) if p.get("coin") and "spot" not in str(p.get("coin"))]

    def top(self) -> List[str]:
        ctx = self.ctx.get("mainnet") or {}
        ranked = sorted((c for c in ctx if ":" not in c and (ctx[c].get("vol") or 0) > 0), key=lambda c: -(ctx[c].get("vol") or 0))
        return ranked[:TOP_N] if ranked else list(TOP_FALLBACK)

    def round(self) -> dict:
        now = self.clock()
        for net, testnet in (("testnet", True), ("mainnet", False)):
            if self._due(f"account:{net}", 0.0):
                try:
                    self.accounts[net] = self.src.account(testnet) or {}
                    self._ok(f"account:{net}")
                except Exception as e:
                    self._fail(f"account:{net}", e)
            if self._due(f"ctx:{net}", self.ctx_every_s):
                try:
                    self.ctx[net] = parse_ctxs(self.src.ctxs(testnet))
                    self.ctx_at[net] = int(self.clock() * 1000)
                    self._ok(f"ctx:{net}")
                except Exception as e:
                    self._fail(f"ctx:{net}", e)
        top = self.top()
        tn_held, mn_held = self.held("testnet"), self.held("mainnet")
        if self._due("mids:testnet", self.mids_min_s):
            try:
                got = dict(self.src.testnet_mids(""))
                if any(c.startswith("xyz:") for c in tn_held) and self._due("mids:testnet:xyz", self.mids_min_s):
                    try:
                        got.update({k: v for k, v in self.src.testnet_mids("xyz").items() if k.startswith("xyz:")})
                        self._ok("mids:testnet:xyz")
                    except Exception as e:
                        self._fail("mids:testnet:xyz", e)
                self.mids["testnet"] = got
                self.mids_at["testnet"] = int(self.clock() * 1000)
                self._ok("mids:testnet")
            except Exception as e:
                self._fail("mids:testnet", e)
        want_mn = sorted(set(mn_held) | set(top) | set(tn_held))
        if self._due("mids:mainnet", self.mids_min_s):
            try:
                self.mids["mainnet"] = dict(self.src.mainnet_mids(want_mn))
                self.mids_at["mainnet"] = int(self.clock() * 1000)
                self._ok("mids:mainnet")
            except Exception as e:
                self._fail("mids:mainnet", e)
        if self._due("overview", OVERVIEW_TTL_S / 4):       # served from the 20 s cache: asking it more often costs nothing
            try:
                self.overview = self.src.overview() or {}
                self.overview_at = int(self.clock() * 1000)
                self._ok("overview")
            except Exception as e:
                self._fail("overview", e)
        if self._due("engine", ENGINE_EVERY_S):
            try:
                self.engine = self.src.engine() or {}
                self._ok("engine")
            except Exception as e:
                self._fail("engine", e)
        try:
            gm_val = self.src.grand_main()
            self.grand_main = gm_val if isinstance(gm_val, dict) else None
        except Exception:
            self.grand_main = None
        return self._publish(self.build(now, top, tn_held, mn_held))

    def build(self, now: float, top: List[str], tn_held: List[str], mn_held: List[str]) -> dict:
        tn_coins = list(dict.fromkeys(tn_held + top))
        mn_coins = list(dict.fromkeys(mn_held + top + tn_held))
        pick = lambda d, coins: {c: d[c] for c in coins if c in d}
        o = self.overview or {}
        ticks = (o.get("ticks") or {}).get("fund") or {}
        eng = self.engine or {}
        return {
            "v": 1, "ok": True, "at": int(now * 1000), "poll_s": self.poll_s,
            "app_version": _app_version(),
            "grand_main": dict(self.grand_main) if isinstance(self.grand_main, dict) else None,
            "mids": {"testnet": pick(self.mids["testnet"], tn_coins), "mainnet": pick(self.mids["mainnet"], mn_coins)},
            "mids_at": dict(self.mids_at),
            "ctx": {"testnet": pick(self.ctx["testnet"], tn_coins), "mainnet": pick(self.ctx["mainnet"], mn_coins)},
            "ctx_at": dict(self.ctx_at),
            "movers24": movers(self.ctx["mainnet"]),
            "top": top,
            "accounts": {net: account_view(self.accounts.get(net), self.mids[net], net) for net in ("testnet", "mainnet")},
            "alerts": alerts(o),
            "alert_triage_counts": triage_counts((o or {}).get("alert_triage")),
            "loops": [{"name": l.get("name"), "label": l.get("label"), "running": l.get("running"), "note": l.get("note")} for l in o.get("loops") or []],
            "heart": {"overview_at": self.overview_at, "health_at": (o.get("health") or {}).get("at"),
                      "fund": {"last_ok": ticks.get("last_ok"), "age_s": ticks.get("age_s"), "errors": ticks.get("errors"), "running": ticks.get("running")},
                      "engine": {"at": eng.get("at"), "status": eng.get("status"), "age_s": eng.get("age_s"), "failed": eng.get("failed")}},
            "clock": {"funding_next_ms": next_funding_ms(now), "funding_rule": "Hyperliquid settles funding every hour on the hour (UTC)",
                      "passes": [{"name": n, "next_ms": next_pass_ms(now, m, s), "rule": r} for n, m, s, r in PASSES]},
            "errors": dict(self.errors),
            "streams": self.subs,
        }

    def _publish(self, snap: dict) -> dict:
        with self.cond:
            self.seq += 1
            snap["seq"] = self.seq
            clean_snap = redact_for_role(snap, "OWNER")
            envelopes = build_topic_envelopes(clean_snap, prev_envelopes=self.envelopes or None)
            self.snap = clean_snap
            self.envelopes = envelopes
            self.frame = sse("tick", clean_snap, self.seq)
            self._ring.append((self.seq, clean_snap, envelopes))
            self.cond.notify_all()
        return clean_snap

    def replay_since(
        self,
        last_event_id: int,
        *,
        role: str = "OWNER",
        topics: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Replay missed buffered ticks/topic envelopes strictly after last_event_id, redacted for role."""
        norm_role = normalize_role(role)
        want_topics = parse_topics_param(topics) if topics else ()
        with self.cond:
            ring_copy = list(self._ring)
            latest_seq = self.seq
        oldest_seq = ring_copy[0][0] if ring_copy else None
        gap = bool(
            last_event_id is not None
            and last_event_id > 0
            and oldest_seq is not None
            and last_event_id < oldest_seq - 1
        )
        items: List[Dict[str, Any]] = []
        for entry_seq, entry_snap, entry_envs in ring_copy:
            if entry_seq <= last_event_id:
                continue
            item: Dict[str, Any] = {
                "seq": entry_seq,
                "tick": redact_for_role(entry_snap, norm_role),
            }
            if want_topics:
                item["topics"] = {
                    t: redact_for_role(entry_envs[t], norm_role, is_topic_envelope=True)
                    for t in want_topics
                    if t in entry_envs
                }
            items.append(item)
        return {
            "role": norm_role,
            "last_event_id": last_event_id,
            "oldest_seq": oldest_seq,
            "latest_seq": latest_seq,
            "gap": gap,
            "replayed": items,
        }

    def topic_frames_for(
        self,
        entry_envs: Mapping[str, Mapping[str, Any]],
        *,
        role: str = "OWNER",
        topics: Sequence[str] = (),
        only_changed: bool = False,
    ) -> List[bytes]:
        """Encode redacted SSE topic envelopes for the requested topics."""
        norm_role = normalize_role(role)
        frames: List[bytes] = []
        for topic in topics:
            env = entry_envs.get(topic)
            if not isinstance(env, Mapping):
                continue
            if only_changed and not env.get("changed"):
                continue
            red = redact_for_role(env, norm_role, is_topic_envelope=True)
            if norm_role == "TERMINAL" and red.get("restricted") is True:
                continue
            frames.append(sse(topic, red, red.get("seq")))
        return frames

    def replay_frames(
        self,
        last_event_id: int,
        *,
        role: str = "OWNER",
        view: Optional[Callable[[dict], Any]] = None,
        topics: Sequence[str] = (),
    ) -> Tuple[int, List[bytes], bool]:
        """Build ordered SSE wire frames for every buffered event strictly newer than last_event_id."""
        norm_role = normalize_role(role)
        with self.cond:
            ring_copy = list(self._ring)
        oldest_seq = ring_copy[0][0] if ring_copy else None
        gap = bool(oldest_seq is not None and last_event_id < oldest_seq - 1)
        out: List[bytes] = []
        last_seq = last_event_id
        if gap and ring_copy:
            out.append(sse("replay_gap", {
                "v": 1,
                "requested_after": last_event_id,
                "oldest_available": oldest_seq,
                "latest_seq": ring_copy[-1][0],
            }, ring_copy[0][0]))
        for entry_seq, entry_snap, entry_envs in ring_copy:
            if entry_seq <= last_event_id:
                continue
            payload = view(entry_snap) if view is not None else entry_snap
            payload = redact_for_role(payload, norm_role)
            out.append(sse("tick", payload, entry_seq))
            if topics:
                out.extend(self.topic_frames_for(entry_envs, role=norm_role, topics=topics, only_changed=False))
            last_seq = entry_seq
        return last_seq, out, gap


# ------------------------------------------------------------------------------------------------ the parts of a snapshot
def parse_ctxs(raw) -> Dict[str, dict]:
    """metaAndAssetCtxs -> {coin: {prev, mark, vol, fr, oi}}: yesterday's price, the mark, the day's traded value, the hourly funding
    rate and the open interest, as the exchange gives them."""
    if not isinstance(raw, (list, tuple)) or len(raw) < 2:
        raise ValueError("metaAndAssetCtxs: unexpected answer")
    uni, ctxs = (raw[0] or {}).get("universe") or [], raw[1] or []
    out = {}
    for u, c in zip(uni, ctxs):
        name = (u or {}).get("name")
        if not name or not isinstance(c, dict):
            continue
        out[str(name)] = {"prev": _num(c.get("prevDayPx")), "mark": _num(c.get("markPx")), "vol": _num(c.get("dayNtlVlm")),
                          "fr": _num(c.get("funding")), "oi": _num(c.get("openInterest"))}
    return out


def movers(ctx: Dict[str, dict], n: int = MOVERS_N) -> dict:
    """The whole mainnet market's biggest 24 h moves (mark against prevDayPx), coins trading at least MOVERS_MIN_VOL a day."""
    rows = []
    for c, x in (ctx or {}).items():
        if x.get("prev") and x.get("mark") and (x.get("vol") or 0) >= MOVERS_MIN_VOL:
            rows.append({"coin": c, "ch": x["mark"] / x["prev"] - 1, "px": x["mark"], "vol": x["vol"]})
    rows.sort(key=lambda r: -r["ch"])
    return {"up": rows[:n], "down": rows[::-1][:n], "of": len(rows)}


def _fill_id(f: dict) -> str:
    return "|".join(str(f.get(k)) for k in ("t", "coin", "side", "px", "qty"))


def account_view(a: Optional[dict], mids: Dict[str, float], net: str) -> dict:
    """The account as last read, with each perp position restated at the live mid and the account's figures moved by the same sum."""
    venue = "Hyperliquid testnet" if net == "testnet" else "Hyperliquid mainnet"
    if not a:
        return {"ok": False, "venue": venue, "error": "not read yet"}
    if not a.get("ok"):
        return {"ok": False, "venue": a.get("venue") or venue, "error": _short_text(a.get("error"))}
    rows, delta, moved = [], 0.0, 0
    for p in a.get("open") or []:
        coin = str(p.get("coin"))
        sgn = 1 if p.get("side") == "long" else -1
        q, mark, upnl, entry = _num(p.get("qty")) or 0.0, _num(p.get("mark")), _num(p.get("upnl")), _num(p.get("entry"))
        mid = None if "spot" in coin else _num(mids.get(coin))
        upnl_live = upnl
        if mid is not None and mark is not None and upnl is not None:
            upnl_live = upnl + sgn * q * (mid - mark)
            delta += upnl_live - upnl
            moved += 1
        m = mid if mid is not None else mark
        rows.append({"coin": coin, "side": p.get("side"), "qty": q, "entry": entry, "mark": mark, "mark_live": mid, "upnl": upnl,
                     "upnl_live": upnl_live, "value": _num(p.get("value")), "value_live": abs(q) * m if m is not None else _num(p.get("value")),
                     "pct": (sgn * (m / entry - 1)) if (m is not None and entry) else None, "liq": _num(p.get("liq")),
                     "liq_dist": (abs(m - _num(p.get("liq"))) / m) if (m and _num(p.get("liq")) is not None) else None})
    w = a.get("windows") or {}
    tot, day = _num((w.get("track") or {}).get("total_pnl")), _num((w.get("1d") or {}).get("total_pnl"))
    eq, up, peak = _num(a.get("equity")), _num(a.get("upnl")), _num(a.get("peak"))
    plus = lambda v: (v + delta) if v is not None else None
    eq_live = plus(eq)
    dd_live = max(0.0, 1.0 - eq_live / max(peak, eq_live)) if (peak is not None and peak > 0 and eq_live is not None) else None
    return {"ok": True, "venue": a.get("venue") or venue, "read_ms": a.get("read_ms"), "track_since": a.get("track_since"),
            "equity": eq, "equity_live": eq_live, "pnl": tot, "pnl_live": plus(tot), "day": day, "day_live": plus(day),
            "upnl": up, "upnl_live": plus(up), "drawdown_live": dd_live, "delta": delta, "priced_live": moved, "positions_known": a.get("open") is not None,
            "positions": rows, "fills": [{"id": _fill_id(f), **{k: f.get(k) for k in ("t", "coin", "side", "dir", "qty", "px", "usd", "pnl")}}
                                         for f in (a.get("feed") or [])[:FILLS_SENT]]}


def _short_text(s) -> str:
    try:
        from . import data as D
        return D.redact(str(s or "the account could not be read"))[:200]
    except Exception:
        return str(s or "")[:200]


def _aid(kind: str, text: str) -> str:
    return kind + ":" + hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:12]


def alert_scope(runner: Any) -> str:
    """Which book an alert is about: testnet, mainnet or paper (a runner or book name from the overview's flag rows)."""
    from . import data as D

    return D._flag_scope(runner)


def alerts(o: dict) -> List[dict]:
    """What needs looking at now, each with an id that stays the same while the thing stays true (the page toasts new ids only).

    Every alert also says what it is about (`scope`: testnet | mainnet | paper | system), whether it comes from an aged snapshot
    (`stale`) and where it was raised (`source`), so a page showing the live or the paper book can leave testnet-only flags alone."""
    from . import data as D

    kinds = {"health": ("health", "health"), "runner_flag": ("limit", "flag"),
             "testnet_refused": ("limit", "refused"), "loop": ("loop", "loop")}
    out = []
    with D._redaction_topics():
        for source, scope, severity, _, message, _, key, runner in D._operational_alerts(o or {}):
            kind, prefix = kinds[source]
            row = {"id": _aid(prefix, key), "kind": kind, "level": "bad" if severity == "CRIT" else "warn",
                   "text": D._safe_telemetry_str(message), "scope": scope, "stale": False,
                   "source": "loop_watch" if source == "loop" else source}
            if runner is not None:
                row["runner"] = runner
            out.append(row)
        for n in (o or {}).get("notices") or []:
            t = D._safe_telemetry_str(n.get("text"))
            if t:
                out.append({"id": _aid("notice", t), "kind": "notice", "level": "info", "text": t,
                            "scope": "system", "stale": False, "source": "strategy_notice"})
    return out


def triage_counts(tri: Any) -> dict:
    """The compact alert-triage figures the live HUD needs (the full lists stay on /api/overview). UNKNOWN when the overview carries none."""
    t = tri if isinstance(tri, dict) else {}

    def n(k: str) -> int:
        v = t.get(k)
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0 else 0
    status = t.get("status")
    return {"status": status if isinstance(status, str) and status else "UNKNOWN", "actionable_live_count": n("actionable_live_count"),
            "stale_feed_count": n("stale_feed_count"), "simulated_fixture_count": n("simulated_fixture_count")}


# ------------------------------------------------------------------------------------------------ the wire
def sse(event: str, data: Any, eid: Optional[int] = None) -> bytes:
    """One Server-Sent Event: the JSON on one data line (json.dumps writes no newline), ended by a blank line."""
    body = json.dumps(data, default=str, allow_nan=False, separators=(",", ":"))
    head = (f"id: {eid}\n" if eid is not None else "") + f"event: {event}\n"
    return (head + "data: " + body + "\n\n").encode("utf-8")


KEEPALIVE = b": keep-alive\n\n"
POLLER = Poller()


def _detect_effective_role(h: Any, role: str, view: Optional[Callable[[dict], Any]], qs: Mapping[str, str]) -> str:
    """Resolve effective SSE redaction role (OWNER | VIEWER | TERMINAL), strictly downgrade-only."""
    hdrs = getattr(h, "headers", None)
    ed_hdr = (hdrs.get("X-APEX-Edition") if hdrs and hasattr(hdrs, "get") else None) or ""
    va_hdr = (hdrs.get("X-APEX-View-As") if hdrs and hasattr(hdrs, "get") else None) or ""
    norm = normalize_role(role)
    if norm == "TERMINAL" or str(ed_hdr).strip().lower() == "terminal" or qs.get("edition", "").lower() == "terminal":
        return "TERMINAL"
    if norm == "VIEWER" or str(va_hdr).strip().lower() == "viewer" or qs.get("view_as", "").lower() == "viewer" or view is not None:
        return "VIEWER"
    return "OWNER"


def serve(h, poller: Optional[Poller] = None, view: Optional[Callable[[dict], Any]] = None,
          still_ok: Optional[Callable[[], bool]] = None, role: str = "owner", *,
          topics: Optional[Sequence[str]] = None, last_event_id: Optional[int] = None) -> None:
    """Answer one GET /api/stream on its own handler thread (ThreadingHTTPServer), until the client goes or STREAM_MAX_S passes.
    The caller has checked the host and the token.

    Supports monotonic `id: <seq>`, `Last-Event-ID` missed-event ring-buffer replay, optional topic-aware delta envelopes
    (`?topics=pnl,fleet,risk,alerts,carry,meme_shield`), and defense-in-depth per-role redaction (OWNER / VIEWER / TERMINAL).
    """
    p = poller or POLLER
    qs = _extract_query_params(getattr(h, "path", "") or "")
    eff_role = _detect_effective_role(h, role, view, qs)
    want_topics = parse_topics_param(topics if topics is not None else qs.get("topics"))
    hdrs = getattr(h, "headers", None)
    raw_lei = last_event_id if last_event_id is not None else (hdrs.get("Last-Event-ID") if hdrs and hasattr(hdrs, "get") else None)
    resume_after = parse_last_event_id(raw_lei)

    def frames_of(seq: int, frame: bytes, *, only_changed_topics: bool = True) -> List[bytes]:
        with p.cond:
            snap = p.snap
            envs = dict(p.envelopes)
        if not isinstance(snap, dict):
            return [KEEPALIVE]
        out: List[bytes] = []
        if view is None and eff_role == "OWNER":
            out.append(frame)
        else:
            payload = view(snap) if view is not None else snap
            payload = redact_for_role(payload, eff_role)
            out.append(sse("tick", payload, snap.get("seq", seq)))
        if want_topics and envs:
            out.extend(p.topic_frames_for(envs, role=eff_role, topics=want_topics, only_changed=only_changed_topics))
        return out

    if not p.acquire(role=role):
        body = json.dumps({"error": f"{p.max_streams} live streams are open already: the page reads /api/stream?once=1 instead"}).encode()
        h.send_response(503)
        h.send_header("Content-Type", "application/json; charset=utf-8")
        h.send_header("Content-Length", str(len(body)))
        h.send_header("Retry-After", "30")
        h.send_header("X-Content-Type-Options", "nosniff")
        h.send_header("X-Frame-Options", "DENY")
        h.send_header("Referrer-Policy", "no-referrer")
        h.end_headers()
        if h.command != "HEAD":
            h.wfile.write(body)
        return
    try:
        h.close_connection = True
        try:                                                # a write to a phone that vanished without closing would block for
            h.connection.settimeout(30)                     # minutes once its buffers fill: it fails after 30 s instead
        except Exception:
            pass
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream; charset=utf-8")
        h.send_header("Cache-Control", "no-store")
        h.send_header("X-Accel-Buffering", "no")
        h.send_header("X-Content-Type-Options", "nosniff")
        h.send_header("X-Frame-Options", "DENY")
        h.send_header("Referrer-Policy", "no-referrer")
        h.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
        h.send_header("Connection", "close")
        h.end_headers()
        if h.command == "HEAD":
            return
        w = h.wfile
        w.write(b"retry: 3000\n\n")
        seq = 0
        if p.snap is not None and (still_ok is None or still_ok()):
            if resume_after is not None:
                last_seq, replayed, _gap = p.replay_frames(
                    resume_after,
                    role=eff_role,
                    view=view,
                    topics=want_topics,
                )
                seq = last_seq
                for f in replayed:
                    w.write(f)
            else:
                with p.cond:
                    seq, frame = p.seq, p.frame
                for f in frames_of(seq, frame, only_changed_topics=False):
                    w.write(f)
        w.flush()
        start = time.monotonic()
        while time.monotonic() - start < p.stream_max_s:
            got = p.wait(seq, min(p.keepalive_s, max(0.05, p.stream_max_s - (time.monotonic() - start))))
            if still_ok is not None and not still_ok():
                break
            if got is None:
                w.write(KEEPALIVE)
            else:
                seq, frame = got
                for f in frames_of(seq, frame, only_changed_topics=True):
                    w.write(f)
            w.flush()
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError):
        pass                                                 # the tab closed or the phone went away: the slot is freed below
    finally:
        p.release()
