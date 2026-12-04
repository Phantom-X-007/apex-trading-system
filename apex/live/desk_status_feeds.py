"""Wave 61 B13: read-only status feeds over the files the Lane A liq / oracle / rate desks already write (GET /api/desk/*).

Readers send no order, open no socket and write nothing. They import only the stdlib and live_status_feeds (itself stdlib only), so the
app server never loads trading or research code. Seals are recomputed here with hashlib over the same canonical JSON the writers use
(sorted keys, compact separators, ASCII; Decimals are already strings on disk), and a test pins each check to the writer's own verify.

Fail closed, as live_status_feeds: a missing, unreadable, corrupt, oversized, symlinked, unsealed, tampered, stale or future-dated
source answers UNKNOWN with a reason and its age, and an UNKNOWN answer carries none of the keys a panel would draw green (no veto list,
no actions, no rates). Owner-only figures (paper P&L, per-coin metrics, ladders, error detail) go under OWNER_DETAIL, which
server.for_viewer drops for team links before masking addresses and paths. Answers name source files, never paths or env values.
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

from apex.live import live_status_feeds as L
from apex.live.live_status_feeds import OK, OWNER_DETAIL, UNKNOWN

PAPER = Path("state") / "paper"
O4_ALERT, O4_STATUS = PAPER / "o4_manipulation_alert.json", PAPER / "o4_manipulation_alert_status.json"
O4_SCHEMA = "apex.liq_desk.o4_manipulation_alert.v1"          # o4_alert_writer.SCHEMA
O4_ARM_ENV, O4_GATE_PATH_ENV = "APEX_O4_ALERT_WRITER_ARM", "APEX_MANIPULATION_ALERT_PATH"
O4_STALE_S = 30.0                                             # order_gate's O4_MAX_ALERT_AGE_MS: the gate's own limit on now_ms
O2_LATEST = PAPER / "o2_liq_map_engine.json"
O2_SCHEMA = "apex.liq_desk.o2_liq_map_adapter.v1"
O2_STALE_S = 3 * 3600.0                                       # hourly snapshots: two missed runs
O1_DAILY = PAPER / "o1_liquidation_shadow_daily.json"
O1_SCHEMA = "apex.liq_desk.o1_liquidation_shadow.v1.daily"
O1_STALE_S = 1800.0                                           # the log loops every 300 s
O3_SNAPSHOT, O3_STATUS = PAPER / "o3_oracle_lag.json", PAPER / "o3_oracle_lag_status.json"
O3_SCHEMA = "apex.liq_desk.o3_oracle_lag_recorder.v1"
O3_STALE_S = 900.0
R1_SNAPSHOT = PAPER / "usd_rate_map.json"
R1_SCHEMA = "apex.usd_rate_map.v1"
R1_STALE_S = 3 * 3600.0                                       # hourly recorder: two missed runs
R2_REPORT = PAPER / "r2_paper_book.json"
R2_SCHEMA = "apex.rates.r2_paper_book.v1"
R2_PENDING, R2_NO_VERDICT = "PENDING_NOT_IN_HL_EDGE", "UNREGISTERED_NO_VERDICT"
R2_VERDICT_NOTE = "no verdict until the R2 trial is registered in docs/HL_EDGE.md; figures are paper telemetry"
MAX_COINS, MAX_DAYS, MAX_ROWS, MAX_ERRORS = 64, 14, 10, 50
ROUTES = ("/api/desk/o4_alert", "/api/desk/o2_liq_map_engine", "/api/desk/o1_liquidation_shadow", "/api/desk/o3_oracle_lag",
          "/api/desk/r1_rate_map")

_SEAL_MEMO: Dict[Tuple[str, str], Tuple[Any, Tuple[bool, str]]] = {}
_SEAL_LOCK = threading.Lock()


# ------------------------------------------------------------------------------------------------ shared helpers
def _s(v: Any, n: int = 64) -> Optional[str]:
    return None if v is None or isinstance(v, (dict, list)) else str(v)[:n]


def _int(v: Any) -> Optional[int]:
    return v if type(v) is int else None


def _scalars(d: Any, n: int = 24) -> Dict[str, Any]:
    """The plain (str / int / bool / None) fields of a mapping, strings cut short: what an owner table needs, nothing nested."""
    if not isinstance(d, dict):
        return {}
    out: Dict[str, Any] = {}
    for k, v in list(d.items())[:n]:
        if v is None or type(v) in (bool, int):
            out[str(k)[:48]] = v
        elif isinstance(v, str):
            out[str(k)[:48]] = v[:80]
    return out


def seal_ok(doc: Any, key: str, schema: str, *, also_exclude: Tuple[str, ...] = (), shadow: bool = True) -> Tuple[bool, str]:
    """The writer's sha256 seal over its canonical JSON less the seal, plus the schema and its no-order flag. Unkeyed, like every
    recorder seal: it catches a damaged, hand-edited or unsealed file, not a writer that reseals. Memoised per parsed doc object."""
    if not isinstance(doc, dict):
        return False, "NOT_A_MAPPING"
    memo_key = (key, schema)
    with _SEAL_LOCK:
        hit = _SEAL_MEMO.get(memo_key)
    if hit is not None and hit[0] is doc:
        return hit[1]
    seal = doc.get(key)
    if not isinstance(seal, str) or not L._SHA_RE.fullmatch(seal):
        res = (False, "MISSING_OR_MALFORMED_SEAL")
    elif doc.get("schema") != schema or (shadow and doc.get("live_order_capable") is not False):
        res = (False, "SCHEMA_MISMATCH")
    else:
        try:
            digest = hashlib.sha256(L._canon({k: v for k, v in doc.items() if k != key and k not in also_exclude})).hexdigest()
            res = (True, OK) if digest == seal else (False, "SEAL_MISMATCH")
        except (TypeError, ValueError):
            res = (False, "UNSERIALIZABLE")
    with _SEAL_LOCK:
        _SEAL_MEMO[memo_key] = (doc, res)
    return res


def _read_sealed(path: Path, key: str, schema: str, ts_field: str, stale_s: float, now: float,
                 **seal_kw: Any) -> Tuple[str, Optional[dict], Optional[float]]:
    """(reason, doc, age_s): reason OK only for a regular, sealed, fresh file. Ages run from the writer's own ms stamp (PC clock)."""
    code, doc, mtime = L.read_json(path, floats=False)
    if code != OK:
        return code, None, L._age(mtime, now)
    ok, why = seal_ok(doc, key, schema, **seal_kw)
    if not ok:
        return f"SEAL_{why}", None, L._age(mtime, now)
    ms = doc.get(ts_field)
    reason, age = L._freshness(ms / 1000.0 if type(ms) is int and ms > 0 else None, now, stale_s)
    return reason, (doc if reason == OK else None), age


def _unknown(feed: str, reason: str, now: float, age: Optional[float], stale_s: float, source: str, **fields: Any) -> Dict[str, Any]:
    return L.envelope(feed, UNKNOWN, reason, now, age_s=age, stale_after_s=stale_s, source=source, **fields)


def _utc_ms(ms: Any) -> Optional[str]:
    return L._utc(ms / 1000.0) if type(ms) is int and ms > 0 else None


def _errors(errs: Any) -> list:
    return [{"source": _s(e.get("source"), 48), "code": _s(e.get("code"), 48)} for e in errs[:MAX_ERRORS] if isinstance(e, dict)] \
        if isinstance(errs, list) else []


def _status_doc(path: Path) -> Optional[dict]:
    code, doc, _ = L.read_json(path, floats=False)
    return doc if code == OK and isinstance(doc, dict) else None


def _last_poll(doc: Optional[dict], ts_field: str) -> Optional[Dict[str, Any]]:
    """The writer's unsealed per-poll status file, as information only (it never turns an answer green)."""
    if doc is None:
        return None
    errs = doc.get("errors")
    return {"status": _s(doc.get("status"), 32), "at_utc": _utc_ms(doc.get(ts_field)),
            "errors": len(errs) if isinstance(errs, list) else None}


# ------------------------------------------------------------------------------------------------ O4 manipulation alert
def o4_alert(root: Path, *, env: Optional[Mapping[str, str]] = None, now: Optional[float] = None) -> Dict[str, Any]:
    """The O4 alert the order gate reads. armed is True only as an observed fact: the gate-path file is fresh, sealed and written
    ARMED_LIVE. The owner also sees env PRESENCE in this app process (never a value or a path). When the gate path is set here, that
    file decides the answer (a stale one means the gate is blocking every opening, so the shadow file must not show green); otherwise the shadow file
    does and armed stays None. An UNKNOWN answer has no vetoed_tokens key: an empty list would read as a fresh CLEAR."""
    now = time.time() if now is None else now
    env = os.environ if env is None else env
    root = Path(root)
    arm_env, gate_env = bool(str(env.get(O4_ARM_ENV) or "").strip()), str(env.get(O4_GATE_PATH_ENV) or "").strip()
    args = ("alert_sha256", O4_SCHEMA, "now_ms", O4_STALE_S, now)
    s_reason, s_doc, s_age = _read_sealed(root / O4_ALERT, *args)
    if gate_env:
        gp = Path(gate_env)
        l_reason, l_doc, l_age = _read_sealed(gp if gp.is_absolute() else root / gp, *args)
        if l_doc is not None and l_doc.get("writer_mode") != "ARMED_LIVE":
            l_reason, l_doc = "NOT_ARMED_LIVE_WRITER", None
        doc, reason, age, src = l_doc, l_reason, l_age, "gate path (APEX_MANIPULATION_ALERT_PATH)"
    else:
        l_reason, l_doc, l_age = "GATE_PATH_ENV_NOT_SET_IN_APP", None, None
        doc, reason, age, src = s_doc, s_reason, s_age, O4_ALERT.name
    pdoc = _status_doc(root / O4_STATUS)
    p_action = (pdoc or {}).get("action") if isinstance(pdoc, dict) else None
    p_live = p_action.get("live") if isinstance(p_action, dict) else None
    # The writer's own (unsealed) status says it is armed, but the gate path is not visible in this app process: the runners'
    # gate file may be stale and blocking every opening order, so the shadow file must not show green. This can only move the
    # answer AWAY from green, so an unsealed source is acceptable here.
    armed_elsewhere = not gate_env and p_live is not None and p_live != "not_armed"
    if armed_elsewhere:
        doc, reason, age, src = None, "ARMED_WRITER_GATE_PATH_NOT_VISIBLE_IN_APP", None, O4_STATUS.name
    env_info = {"arm_env_present": arm_env, "gate_path_env_present": bool(gate_env),
                "env_scope": "this app process only; the writer and the runners may run with another environment"}
    common = {"armed": True if l_doc is not None else None,
              "mode": "ARMED_LIVE" if l_doc is not None else ("SHADOW" if not gate_env and not armed_elsewhere and s_doc is not None else None),
              "shadow": {"status": OK if s_doc is not None else UNKNOWN, "reason": s_reason, "age_s": s_age},
              "live": {"status": OK if l_doc is not None else UNKNOWN, "reason": l_reason, "age_s": l_age},
              "last_poll": _last_poll(pdoc, "evaluated_at_ms"), "blocks": "OPENING_ORDERS_ONLY_REDUCTIONS_NEVER_BLOCKED"}
    tokens = doc.get("o4_vetoed_tokens") if doc is not None else None
    if doc is None or not isinstance(tokens, list) or not all(isinstance(t, str) and t and t == t.strip() for t in tokens)             or not isinstance(doc.get("coins"), dict):
        return _unknown("o4_alert", reason if doc is None else "SHAPE_INVALID", now, age, O4_STALE_S, src, **common,
                        owner_detail={"env": env_info})
    coins = doc["coins"]
    reasons = {t[:24]: [_s(r, 48) for r in (coins.get(t) or {}).get("reasons", [])][:8] for t in tokens[:MAX_COINS]
               if isinstance(coins.get(t), dict)}
    detail = {c[:24]: {"veto": v.get("veto") is True, "watched": v.get("watched") is True, "metrics": _scalars(v.get("metrics"))}
              for c, v in list(coins.items())[:MAX_COINS] if isinstance(v, dict)}
    return L.envelope("o4_alert", OK, OK, now, age_s=age, stale_after_s=O4_STALE_S, source=src, **common,
                      vetoed_tokens=[t[:24] for t in tokens[:MAX_COINS]], veto_reasons=reasons,
                      watch=[_s(w, 24) for w in (doc.get("watch") or [])[:MAX_COINS]] if isinstance(doc.get("watch"), list) else [],
                      input_age_s=age, evaluated_at_utc=_utc_ms(doc.get("evaluated_at_ms")),
                      owner_detail={"env": env_info, "coins": detail, "config": _scalars(doc.get("config"), 32),
                                    "last_poll_errors": _errors((pdoc or {}).get("errors")),
                                    "last_poll_action": _scalars((pdoc or {}).get("action"))})


# ------------------------------------------------------------------------------------------------ O2 liquidation-map engine
def _cluster(c: Any, owner: bool) -> Optional[Dict[str, Any]]:
    if not isinstance(c, dict):
        return None
    keys = ("side", "distance_pct") + (("center_px", "total_notional_usd", "position_count", "oi_share", "depth_ratio", "density_score")
                                       if owner else ())
    return {k: _s(c.get(k), 40) if not isinstance(c.get(k), (int, bool)) else c.get(k) for k in keys}


def o2_liq_map_engine(root: Path, *, now: Optional[float] = None) -> Dict[str, Any]:
    """The newest O2 adapter snapshot: per coin the engine's status and, for an OK coin, the front-run-magnet and ride-chain actions,
    the O4 veto and the nearest dense liquidation clusters. A coin that failed closed (no market context, engine rejected) shows its
    status only. Paper evidence; no order path reads it."""
    now = time.time() if now is None else now
    reason, doc, age = _read_sealed(Path(root) / O2_LATEST, "snapshot_sha256", O2_SCHEMA, "t_ms", O2_STALE_S, now)
    if doc is None or not isinstance(doc.get("coins"), dict):
        return _unknown("o2_liq_map_engine", reason if doc is None else "SHAPE_INVALID", now, age, O2_STALE_S, O2_LATEST.name)
    coins, detail, counts = {}, {}, {}
    for coin, res in list(doc["coins"].items())[:MAX_COINS]:
        if not isinstance(res, dict):
            continue
        st = str(res.get("status") or "UNKNOWN")
        counts[st.split(":")[0][:40]] = counts.get(st.split(":")[0][:40], 0) + 1
        if st != OK:
            coins[coin[:24]] = {"status": st[:80]}
            continue
        lm, mag, ride = (res.get(k) if isinstance(res.get(k), dict) else {} for k in
                         ("o2_liquidation_map", "o2_front_run_magnet", "o2_ride_chain"))
        coins[coin[:24]] = {"status": OK, "magnet_action": _s(mag.get("action"), 40), "ride_chain_action": _s(ride.get("action"), 40),
                            "o4_self_defence_veto": res.get("o4_self_defence_veto") is True,
                            "dense_long_count": _int(lm.get("dense_long_count")), "dense_short_count": _int(lm.get("dense_short_count")),
                            "nearest_dense_long": _cluster(lm.get("nearest_dense_long"), False),
                            "nearest_dense_short": _cluster(lm.get("nearest_dense_short"), False)}
        prov = ((res.get("market_context") or {}).get("provenance") or {}) if isinstance(res.get("market_context"), dict) else {}
        detail[coin[:24]] = {"nearest_dense_long": _cluster(lm.get("nearest_dense_long"), True),
                             "nearest_dense_short": _cluster(lm.get("nearest_dense_short"), True),
                             "momentum_pct": _s(lm.get("momentum_pct"), 40), "o4_alert": _s(res.get("o4_alert"), 40),
                             "depth_truncated": prov.get("depth_truncated") if isinstance(prov, dict) else None}
    active = sorted(c for c, v in coins.items() if v.get("magnet_action") not in (None, "FLAT") or
                    v.get("ride_chain_action") not in (None, "FLAT"))
    return L.envelope("o2_liq_map_engine", OK, OK, now, age_s=age, stale_after_s=O2_STALE_S, source=O2_LATEST.name,
                      snapshot=_s(doc.get("snapshot"), 64), snapshot_at_utc=_utc_ms(doc.get("t_ms")), coins=coins,
                      status_counts=counts, non_flat_coins=active, owner_detail={"coins": detail})


# ------------------------------------------------------------------------------------------------ O1 realized-liquidation shadow
def _latency_label(sources: Mapping[str, Any]) -> Dict[str, str]:
    """{latency input: MEASURED | ASSUMED | MIXED} from the summary's 'key:SOURCE' counts (MEASURED_* counts as measured)."""
    seen: Dict[str, set] = {}
    for ks, n in sources.items():
        key, _, src = str(ks).partition(":")
        if type(n) is int and n > 0:
            seen.setdefault(key[:32], set()).add("MEASURED" if src.startswith("MEASURED") else "ASSUMED")
    return {k: (next(iter(v)) if len(v) == 1 else "MIXED") for k, v in sorted(seen.items())}


def o1_liquidation_shadow(root: Path, *, now: Optional[float] = None) -> Dict[str, Any]:
    """The sealed daily summary of the O1 realized-liquidation shadow log: per UTC day (chain clock) the landing verdict counts and
    whether each latency input was measured or assumed, plus the trailing 7-day block. Bonus figures (paper USD) are the owner's."""
    now = time.time() if now is None else now
    reason, doc, age = _read_sealed(Path(root) / O1_DAILY, "summary_sha256", O1_SCHEMA, "generated_ms", O1_STALE_S, now)
    if doc is None or not isinstance(doc.get("days"), dict) or not isinstance(doc.get("week"), dict):
        return _unknown("o1_liquidation_shadow", reason if doc is None else "SHAPE_INVALID", now, age, O1_STALE_S, O1_DAILY.name)
    days, money, all_src = [], {}, {}
    for day in sorted((k for k in doc["days"] if isinstance(k, str)), reverse=True)[:MAX_DAYS]:
        d = doc["days"][day]
        if not isinstance(d, dict):
            continue
        src = d.get("latency_sources") if isinstance(d.get("latency_sources"), dict) else {}
        for k, n in src.items():
            if type(n) is int:
                all_src[k] = all_src.get(k, 0) + n
        verdicts = d.get("verdicts") if isinstance(d.get("verdicts"), dict) else {}
        days.append({"utc_day": day[:10], "events": _int(d.get("events")), "won_events": _int(d.get("won_events")),
                     "verdicts": {str(k)[:48]: v for k, v in verdicts.items() if type(v) is int}, "latency": _latency_label(src)})
        money[day[:10]] = {k: _s(d.get(k), 40) for k in ("gross_bonus_usd", "net_bonus_usd", "won_net_bonus_usd")}
    w = doc["week"]
    week = {"days": [str(x)[:10] for x in (w.get("days") or [])[:7]] if isinstance(w.get("days"), list) else [],
            "week_complete": w.get("week_complete") is True, "events": _int(w.get("events")), "won_events": _int(w.get("won_events"))}
    return L.envelope("o1_liquidation_shadow", OK, OK, now, age_s=age, stale_after_s=O1_STALE_S, source=O1_DAILY.name,
                      generated_at_utc=_utc_ms(doc.get("generated_ms")), events_logged=_int(doc.get("events_logged")),
                      tampered_rows_ignored=_int(doc.get("tampered_rows_ignored")), days=days, week=week,
                      latency_labels=_latency_label(all_src),
                      owner_detail={"days": money, "week_won_net_bonus_usd": _s(w.get("won_net_bonus_usd"), 40)})


# ------------------------------------------------------------------------------------------------ O3 oracle lag
def o3_oracle_lag(root: Path, *, now: Optional[float] = None) -> Dict[str, Any]:
    """The sealed O3 oracle-lag snapshot (written only after a poll with a valid observation): per feed the lag distribution and its
    clock, the latest poll's counts and the history counts. The unsealed per-poll status file is shown as information only."""
    now = time.time() if now is None else now
    root = Path(root)
    reason, doc, age = _read_sealed(root / O3_SNAPSHOT, "snapshot_sha256", O3_SCHEMA, "recorded_at_ms", O3_STALE_S, now)
    last_poll = _last_poll(_status_doc(root / O3_STATUS), "recorded_at_ms")
    if doc is not None and doc.get("paper_shadow_only") is not True:
        reason, doc = "SEAL_SCHEMA_MISMATCH", None
    hist = doc.get("history") if doc is not None else None
    if doc is None or not isinstance(hist, dict) or not isinstance(hist.get("per_feed"), dict):
        return _unknown("o3_oracle_lag", reason if doc is None else "SHAPE_INVALID", now, age, O3_STALE_S, O3_SNAPSHOT.name,
                        last_poll=last_poll)
    per_feed = {str(k)[:64]: {**_scalars(v), "cex_venues": [_s(x, 24) for x in (v.get("cex_venues") or [])[:6]]
                              if isinstance(v.get("cex_venues"), list) else []}
                for k, v in list(hist["per_feed"].items())[:MAX_COINS] if isinstance(v, dict)}
    feeds = [{"feed_key": _s(f.get("feed_key")), "feed_kind": _s(f.get("feed_kind"), 32), "asset": _s(f.get("asset"), 16),
              "chain": _s(f.get("chain"), 32), "consumers": [_s(c, 32) for c in (f.get("consumers") or [])[:8]]
              if isinstance(f.get("consumers"), list) else []}
             for f in (doc.get("feeds") or [])[:MAX_COINS] if isinstance(f, dict)] if isinstance(doc.get("feeds"), list) else []
    lp = doc.get("latest_poll") if isinstance(doc.get("latest_poll"), dict) else {}
    summ = lp.get("summary") if isinstance(lp.get("summary"), dict) else {}
    hist_counts = {k: _int(hist.get(k)) for k in ("rows_read", "rows_verified", "rows_failed_verification", "observations_scored",
                                                   "observations_rejected", "actionable_observations",
                                                   "fillable_actionable_observations")}
    return L.envelope("o3_oracle_lag", OK, OK, now, age_s=age, stale_after_s=O3_STALE_S, source=O3_SNAPSHOT.name,
                      poll_status=_s(doc.get("status"), 32), recorded_at_utc=_utc_ms(doc.get("recorded_at_ms")), last_poll=last_poll,
                      feeds=feeds, per_feed=per_feed, history=hist_counts,
                      latest_poll={"total_observations": _int(summ.get("total_observations")),
                                   "actionable_count": _int(summ.get("actionable_count")),
                                   "data_verdict": _s(lp.get("data_verdict"), 32)},
                      errors=len(doc["errors"]) if isinstance(doc.get("errors"), list) else None,
                      owner_detail={"latest_poll": _scalars(summ), "errors": _errors(doc.get("errors"))})


# ------------------------------------------------------------------------------------------------ R1 rate map + R2 paper book
def _rate_row(r: Any, apr_key: str, owner: bool) -> Optional[Dict[str, Any]]:
    if not isinstance(r, dict):
        return None
    keys = ("venue", "instrument", "tenor_label", "category", apr_key) + (("cost_drag_apr_pct", "available_liquidity_usd",
                                                                           "is_offshore") if owner else ())
    return {k: (r.get(k) if type(r.get(k)) is bool else _s(r.get(k), 48)) for k in keys}


def _r2(root: Path, now: float) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """(public block, owner block) of the R2 paper book. It carries no verdict until R2 is registered: any other registration state
    or verdict in the report reads UNKNOWN rather than being echoed."""
    reason, doc, age = _read_sealed(root / R2_REPORT, "report_sha256", R2_SCHEMA, "last_as_of_ms", R1_STALE_S, now)
    if doc is not None and (doc.get("registration_status") != R2_PENDING or doc.get("verdict") != R2_NO_VERDICT):
        reason, doc = "REGISTRATION_STATE_UNRECOGNISED", None
    base = {"source": R2_REPORT.name, "status": UNKNOWN, "reason": reason, "age_s": age, "stale_after_s": R1_STALE_S,
            "registration_status": R2_PENDING, "verdict": R2_NO_VERDICT, "verdict_note": R2_VERDICT_NOTE}
    if doc is None:
        return base, {}
    variants = doc.get("variants") if isinstance(doc.get("variants"), dict) else {}
    base.update({"status": OK, "reason": OK, "snapshots": _int(doc.get("snapshots")),
                 "first_as_of_utc": _utc_ms(doc.get("first_as_of_ms")), "last_as_of_utc": _utc_ms(doc.get("last_as_of_ms")),
                 "variants": sorted(str(k)[:32] for k in variants)[:8],
                 "dropped_records": {str(k)[:32]: v for k, v in (doc.get("dropped_records") or {}).items() if type(v) is int}
                 if isinstance(doc.get("dropped_records"), dict) else {}})
    owner = {"variants": {str(k)[:32]: _scalars(v) for k, v in list(variants.items())[:8]},
             "random_entry_control": _scalars(doc.get("random_entry_control")),
             "base_pnl_percentile_vs_control": _s(doc.get("base_pnl_percentile_vs_control"), 16), "config": _scalars(doc.get("config"))}
    return base, owner


def r1_rate_map(root: Path, *, now: Optional[float] = None) -> Dict[str, Any]:
    """The sealed R1 USD rate map (OKX funding included when the supplement recorder ran) and the R2 paper book's own status. The
    R1 status decides the answer; R2 has its own status and never makes the answer green."""
    now = time.time() if now is None else now
    root = Path(root)
    r2_pub, r2_owner = _r2(root, now)
    reason, doc, age = _read_sealed(root / R1_SNAPSHOT, "snapshot_sha256", R1_SCHEMA, "as_of_ms", R1_STALE_S, now,
                                    also_exclude=("content_sha256",))
    if doc is not None and doc.get("content_sha256") is not None and doc.get("content_sha256") != doc.get("snapshot_sha256"):
        reason, doc = "SEAL_CONTENT_MISMATCH", None
    if doc is None or not isinstance(doc.get("summary"), dict):
        return _unknown("r1_rate_map", reason if doc is None else "SHAPE_INVALID", now, age, R1_STALE_S, R1_SNAPSHOT.name, r2=r2_pub,
                        owner_detail={"r2": r2_owner})
    summ, quotes = doc["summary"], doc.get("rate_quotes") if isinstance(doc.get("rate_quotes"), list) else []
    venues: Dict[str, int] = {}
    for q in quotes:
        if isinstance(q, dict):
            v = str(q.get("venue") or "?").lower()[:24]
            venues[v] = venues.get(v, 0) + 1
    rejected = doc.get("rejected_inputs") if isinstance(doc.get("rejected_inputs"), list) else []
    codes: Dict[str, int] = {}
    for r in rejected[:500]:
        if isinstance(r, dict):
            c = str(r.get("code") or "?")[:48]
            codes[c] = codes.get(c, 0) + 1
    ladder = lambda k, apr: [_rate_row(r, apr, True) for r in (doc.get(k) or [])[:MAX_ROWS]] if isinstance(doc.get(k), list) else []
    return L.envelope("r1_rate_map", OK, OK, now, age_s=age, stale_after_s=R1_STALE_S, source=R1_SNAPSHOT.name,
                      as_of_utc=_utc_ms(doc.get("as_of_ms")),
                      counts={k: _int(summ.get(k)) for k in ("valid_rate_count", "valid_box_count", "rejected_count")},
                      cheapest_borrow=_rate_row(summ.get("cheapest_borrow"), "effective_borrow_apr_pct", False),
                      highest_carry_or_lend=_rate_row(summ.get("highest_carry_or_lend"), "effective_lend_carry_apr_pct", False),
                      headline_net_spread_pct=_s(summ.get("headline_net_spread_pct"), 32), quotes_by_venue=venues,
                      okx_funding_quotes=venues.get("okx", 0), r2=r2_pub,
                      owner_detail={"borrow_ladder": ladder("borrow_ladder", "effective_borrow_apr_pct"),
                                    "lend_carry_ladder": ladder("lend_carry_ladder", "effective_lend_carry_apr_pct"),
                                    "stress_gate": _scalars(doc.get("stress_gate")), "rejected_codes": codes, "r2": r2_owner})
