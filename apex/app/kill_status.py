"""Operator kill-path verification (Audit A9 — blocks mainnet, Wave 49 unified kill status).

Why
  Pressing HALT or FLATTEN in the Control Center only writes a flag file. On a phone the owner could not tell whether the executing loop
  was alive, whether it had actually picked up the flag, or whether any positions were still open (A9). And if the PC or app is down,
  manually closing positions on Hyperliquid is undone by the next pass unless the API wallet is revoked first.

What
  Read-only, pure, fail-closed snapshot of:
  - Mainnet loop liveness (`state/mainnet/alive.json`, stale past MAINNET_ALIVE_STALE_S = 600 s).
  - Mainnet HALT and FLATTEN flag-to-effect status: compares each flag file's mtime against the latest valid pass in
    `state/mainnet/book/journal.jsonl` (half-line tolerant), flagging `unacknowledged_alarm` past UNACK_ALARM_S (600 s) or `incomplete`
    when `flatten_incomplete` leaves open positions.
  - Testnet active runner liveness (`state/testnet/runner.txt`, `testnet_status.json`, `fast_watch.json`) and its HALT/FLATTEN flags.
  - Carry executor (`carry_exec`) production + testnet kill switches (`state/bn_hl_pair/<env>/HALT`, `FLATTEN`, `ARMED`, `status.json`,
    `journal.jsonl`) and paper mirror (`state/paper/carry_exec/HALT`).
  - All 11/11 zero-capital bots (`mev_bot` v2.5/v3 + 10 standalone bots matching `deploy/fleet_supervisor.mjs`) plus
    `state/paper/GLOBAL_HALT`, with exact UTC timestamps and fail-closed `unknown` state whenever kill state or telemetry is corrupt,
    symlinked, unreadable, or future-dated.
  - Off-machine emergency runbook steps (revoke API wallet on app.hyperliquid.xyz -> API, then close positions manually).
"""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

MAINNET_ALIVE_STALE_S = 600.0        # mainnet checks limits every 5 min; >10 min silent is dead/stale
TESTNET_ALIVE_STALE_S = 4500.0       # testnet runs hourly; >75 min silent is stale
FAST_WATCH_STALE_S = 1200.0          # fast_watch runs every 5 min; >20 min silent is stale
CARRY_EXEC_ALIVE_STALE_S = 180.0     # carry_exec default pass interval 20s; >3 min silent is stale
BOT_HEARTBEAT_STALE_S = 300.0        # zero-cap bots tick every 1-3s; >5 min silent is stale
UNACK_ALARM_S = 600.0                # HALT or FLATTEN sitting >10 min with no subsequent pass -> critical alarm
FUTURE_SKEW_S = 300.0                # timestamps >5 min in the future fail closed as unknown
_MAX_STATE_BYTES = 4 * 1024 * 1024

ZERO_CAP_BOT_SPECS: Tuple[Dict[str, str], ...] = (
    {"id": "mev_bot", "label": "HyperEVM MEV Keeper (v2.5 / v3)", "family": "mev_v2_5_v3", "status_file": "keeper_status.json", "host_profile": "tokyo"},
    {"id": "sui_mev_bot", "label": "Sui PTB Keeper", "family": "standalone", "status_file": "keeper_status.json", "host_profile": "tokyo"},
    {"id": "keepers_evm", "label": "EVM Protocol Keepers", "family": "standalone", "status_file": "keeper_status.json", "host_profile": "tokyo"},
    {"id": "evm_hidden_edges_bot", "label": "EVM Hidden Edges", "family": "standalone", "status_file": "keeper_status.json", "host_profile": "tokyo"},
    {"id": "univ4_fluid_bot", "label": "Uniswap v4 / Fluid / OEV", "family": "standalone", "status_file": "keeper_status.json", "host_profile": "tokyo"},
    {"id": "oracle_rebase_bot", "label": "Oracle-Lag & Pendle Rebase", "family": "standalone", "status_file": "keeper_status.json", "host_profile": "tokyo"},
    {"id": "pga_gas_optimizer", "label": "PGA Gas-Auction Calibrator", "family": "standalone", "status_file": "fee_advisory.json", "host_profile": "tokyo"},
    {"id": "sol_jito_bot", "label": "Solana Jito Atomic Bot", "family": "standalone", "status_file": "keeper_status.json", "host_profile": "solana"},
    {"id": "stablecoin_depeg_bot", "label": "Stablecoin Depeg & PSM", "family": "standalone", "status_file": "keeper_status.json", "host_profile": "tokyo"},
    {"id": "hypercore_evm_arb", "label": "HyperCore <-> HyperEVM Arb", "family": "standalone", "status_file": "keeper_status.json", "host_profile": "tokyo"},
    {"id": "meme_jito_bot", "label": "Solana Meme-Launch Jito Shadow", "family": "standalone", "status_file": "keeper_status.json", "host_profile": "solana"},
)

ZERO_CAP_BOT_IDS: Tuple[str, ...] = tuple(spec["id"] for spec in ZERO_CAP_BOT_SPECS)

EMERGENCY_RUNBOOK: Tuple[str, ...] = (
    "1. If the app, PC, or server is unreachable while armed: open https://app.hyperliquid.xyz -> API and remove/revoke the APEX API wallet immediately (this stops any loop from signing new orders).",
    "2. Close all open perp positions manually on app.hyperliquid.xyz.",
    "3. Do not re-arm on any machine until the outage is diagnosed and recorded in docs/CONTROL_ACCEPTANCE.md.",
)


def _utc_ts(x: Any) -> Optional[pd.Timestamp]:
    if x is None or x == "" or isinstance(x, bool):
        return None
    try:
        if isinstance(x, (int, float)):
            if pd.isna(x) or not (-1e15 < float(x) < 1e15):
                return None
            # Heuristically distinguish milliseconds vs seconds epoch
            unit = "ms" if abs(float(x)) >= 1e11 else "s"
            t = pd.Timestamp(float(x), unit=unit, tz="UTC")
            return t.tz_localize(None)
        t = pd.Timestamp(x)
        if pd.isna(t):
            return None
        return t.tz_convert("UTC").tz_localize(None) if t.tzinfo is not None else t
    except (ValueError, TypeError, OverflowError):
        return None


def _iso_utc(ts: Optional[pd.Timestamp]) -> Optional[str]:
    if ts is None:
        return None
    return ts.isoformat(timespec="seconds") + "Z"


def _reject_nonfinite(_val: str) -> Any:
    raise ValueError("Non-finite JSON constant")


def _reject_dup_keys(pairs: List[Tuple[str, Any]]) -> dict:
    out: dict = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("Duplicate JSON key")
        out[k] = v
    return out


def _read_json(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _read_json_strict(path: Path) -> Tuple[str, Optional[dict], Optional[str]]:
    """Fail-closed regular JSON reader: returns ('absent'|'ok'|'corrupt', doc_or_none, error_code)."""
    try:
        if not os.path.lexists(path):
            return "absent", None, None
        if path.is_symlink():
            return "corrupt", None, "SYMLINK_FORBIDDEN"
        st = path.stat()
        if not stat.S_ISREG(st.st_mode):
            return "corrupt", None, "NON_REGULAR_FILE"
        if st.st_size > _MAX_STATE_BYTES:
            return "corrupt", None, "OVERSIZED_JSON"
        raw = path.read_bytes()
        doc = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_reject_dup_keys,
            parse_constant=_reject_nonfinite,
        )
        if not isinstance(doc, dict):
            return "corrupt", None, "EXPECTED_JSON_OBJECT"
        return "ok", doc, None
    except Exception:
        return "corrupt", None, "UNREADABLE_JSON"


def _probe_flag_strict(path: Path) -> Tuple[str, Optional[pd.Timestamp], Optional[dict], Optional[str]]:
    """Fail-closed flag probe: returns ('absent'|'active'|'unknown', mtime_ts, optional_json, error_code)."""
    try:
        if not os.path.lexists(path):
            return "absent", None, None, None
        if path.is_symlink():
            return "unknown", None, None, "SYMLINK_FORBIDDEN"
        st = path.stat()
        if not stat.S_ISREG(st.st_mode):
            return "unknown", None, None, "NON_REGULAR_FLAG"
        ts = pd.Timestamp(st.st_mtime, unit="s")
        meta: Optional[dict] = None
        if 0 < st.st_size <= 65536:
            try:
                parsed = json.loads(path.read_text(encoding="utf-8"), parse_constant=_reject_nonfinite)
                if isinstance(parsed, dict):
                    meta = parsed
            except Exception:
                meta = None
        return "active", ts, meta, None
    except OSError:
        return "unknown", None, None, "FLAG_PROBE_ERROR"


def _flag_mtime(path: Path) -> Optional[pd.Timestamp]:
    try:
        st = path.stat()
        return pd.Timestamp(st.st_mtime, unit="s")
    except OSError:
        return None


def _latest_journal_pass(path: Path) -> dict:
    """Read the last valid JSON record from a journal.jsonl, tolerating a torn tail line."""
    try:
        raw = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    for ln in reversed(raw[-50:]):
        ln = ln.strip()
        if not ln:
            continue
        try:
            rec = json.loads(ln)
            if isinstance(rec, dict) and (rec.get("ran") or rec.get("ts_ms") or rec.get("at")):
                return rec
        except ValueError:
            continue
    return {}


def _unclosed(rec: dict) -> List[str]:
    """The coins a flatten left open. hl_core_exec.cycle journals them as "flatten_left" (a list) and "unclosed" as their COUNT (an int):
    list(2) raised TypeError, so an incomplete FLATTEN, the case that matters most, broke the snapshot. A list under "unclosed" still reads."""
    left = rec.get("flatten_left")
    if isinstance(left, (list, tuple)) and left:
        return [str(c) for c in left]
    u = rec.get("unclosed")
    if isinstance(u, (list, tuple)):
        return [str(c) for c in u]
    if isinstance(u, (int, float)) and not isinstance(u, bool) and u > 0:
        return [f"{int(u)} position(s)"]
    return []


def _eval_flag(flag_at: Optional[pd.Timestamp], last_pass: dict, now: pd.Timestamp, *, kind: str) -> dict:
    if flag_at is None:
        return {
            "active": False, "set_at": None, "acknowledged": False,
            "ack_pass_at": None, "ack_status": None, "unclosed": [],
            "stale_unack_s": None, "status": "inactive",
        }
    pass_at = _utc_ts(last_pass.get("ran") or last_pass.get("ts_ms") or last_pass.get("at"))
    pass_status = str(last_pass.get("status") or last_pass.get("k") or "")
    unclosed = _unclosed(last_pass)
    acked = pass_at is not None and pass_at >= flag_at - pd.Timedelta(seconds=2)
    wait_s = max(0.0, (now - flag_at) / pd.Timedelta(seconds=1))
    if acked:
        if kind == "flatten":
            if pass_status == "flatten_incomplete" or unclosed:
                st = "incomplete"
            elif pass_status == "flattened":
                st = "flattened"
            else:
                st = "acknowledged"
        else:
            st = "acknowledged"
        return {
            "active": True, "set_at": flag_at.isoformat(timespec="seconds"),
            "acknowledged": True, "ack_pass_at": pass_at.isoformat(timespec="seconds"),
            "ack_status": pass_status, "unclosed": unclosed,
            "stale_unack_s": 0.0, "status": st,
        }
    st = "unacknowledged_alarm" if wait_s >= UNACK_ALARM_S else "pending"
    return {
        "active": True, "set_at": flag_at.isoformat(timespec="seconds"),
        "acknowledged": False, "ack_pass_at": None, "ack_status": None,
        "unclosed": [], "stale_unack_s": round(wait_s, 1), "status": st,
    }


def _mainnet_block(root: Path, now: pd.Timestamp) -> dict:
    mn = root / "state" / "mainnet"
    armed_rec = _read_json(mn / "ARMED")
    armed = bool(armed_rec)
    alive = _read_json(mn / "alive.json")
    alive_at = _utc_ts(alive.get("ran") or alive.get("at"))     # mainnet.one_pass writes "ran" (mainnet.py ALIVE); "at" kept for older readers
    loop_age_s = round(max(0.0, (now - alive_at) / pd.Timedelta(seconds=1)), 1) if alive_at is not None else None
    loop_alive = loop_age_s is not None and loop_age_s <= MAINNET_ALIVE_STALE_S

    last_pass = _latest_journal_pass(mn / "book" / "journal.jsonl")
    halt_at = _flag_mtime(mn / "HALT")
    halt = _eval_flag(halt_at, last_pass, now, kind="halt")
    # A pass under HALT with nothing to close journals nothing (stack_exec.run returns "watched" first), so the journal alone left every
    # HALT "not picked up" after 10 minutes: a false ALARM while the loop was obeying it, after every restart under HALT (audit Y13). The
    # sign of life says it: a pass that STARTED after HALT was written, read it ("halt": true) and completed.
    started = _utc_ts(alive.get("started"))
    if halt["active"] and not halt["acknowledged"] and halt_at is not None and started is not None and alive.get("halt") is True \
            and started >= halt_at - pd.Timedelta(seconds=2):
        halt.update(acknowledged=True, ack_pass_at=started.isoformat(timespec="seconds"), ack_status=str(alive.get("status") or ""),
                    stale_unack_s=0.0, status="acknowledged")
    flatten = _eval_flag(_flag_mtime(mn / "book" / "FLATTEN"), last_pass, now, kind="flatten")

    reasons: List[str] = []
    severity = "ok"
    if flatten["status"] == "unacknowledged_alarm":
        severity = "critical"
        reasons.append(f"ALARM: FLATTEN written {flatten['set_at']} not picked up for {flatten['stale_unack_s']:.0f}s")
    elif flatten["status"] == "incomplete":
        severity = "critical"
        reasons.append(f"ALARM: FLATTEN incomplete at {flatten['ack_pass_at']}; still open: {', '.join(flatten['unclosed'])}")
    elif halt["status"] == "unacknowledged_alarm":
        severity = "critical"
        reasons.append(f"ALARM: HALT written {halt['set_at']} not picked up for {halt['stale_unack_s']:.0f}s")
    if armed and not loop_alive:
        severity = "critical"
        age_txt = "never seen" if loop_age_s is None else f"{loop_age_s / 60:.1f} min old"
        reasons.append(f"ALARM: mainnet is ARMED but loop heartbeat is dead/stale ({age_txt})")

    if reasons:
        summary = " | ".join(reasons)
    elif flatten["status"] == "flattened":
        summary = f"FLATTEN written {flatten['set_at']} · mainnet pass {flatten['ack_pass_at']} flattened all positions"
    elif flatten["status"] == "pending":
        severity = "warn"
        summary = f"FLATTEN written {flatten['set_at']} · waiting for next 5-min mainnet pass ({flatten['stale_unack_s']:.0f}s)"
    elif halt["status"] == "acknowledged":
        summary = f"HALT written {halt['set_at']} · acknowledged by pass {halt['ack_pass_at']} ({halt['ack_status']})"
    elif halt["status"] == "pending":
        severity = "warn"
        summary = f"HALT written {halt['set_at']} · waiting for next 5-min mainnet pass ({halt['stale_unack_s']:.0f}s)"
    elif armed:
        summary = f"Mainnet ARMED on {armed_rec.get('host', '?')} · loop alive ({loop_age_s:.0f}s ago)"
    else:
        summary = "Mainnet disarmed"

    return {
        "armed": armed,
        "armed_host": armed_rec.get("host"),
        "armed_at": _iso_utc(_utc_ts(armed_rec.get("at"))) if armed else None,
        "loop_alive": loop_alive,
        "loop_age_s": loop_age_s,
        "loop_pid": alive.get("pid"),
        "loop_host": alive.get("host"),
        "halt": halt,
        "flatten": flatten,
        "last_pass": {
            "ran": last_pass.get("ran"),
            "status": last_pass.get("status"),
            "trigger": last_pass.get("trigger"),
            "unclosed": _unclosed(last_pass),
        },
        "severity": severity,
        "summary": summary,
    }


def _testnet_block(root: Path, now: pd.Timestamp) -> dict:
    tn_root = root / "state" / "testnet"
    runner = ""
    try:
        runner = (tn_root / "runner.txt").read_text(encoding="utf-8").strip()
    except OSError:
        runner = ""
    book_dir = root / "state" / "hl_core_exec" / runner / "testnet" if runner else None
    st_json = _read_json(book_dir / "testnet_status.json") if book_dir else {}
    last_pass = _latest_journal_pass(book_dir / "journal.jsonl") if book_dir else {}
    ran_at = _utc_ts(st_json.get("ran") or last_pass.get("ran"))
    age_s = round(max(0.0, (now - ran_at) / pd.Timedelta(seconds=1)), 1) if ran_at is not None else None
    fw = _read_json(root / "state" / "hl_core_exec" / "fast_watch.json")
    fw_at = _utc_ts(fw.get("ran"))
    fw_age_s = round(max(0.0, (now - fw_at) / pd.Timedelta(seconds=1)), 1) if fw_at is not None else None

    halt = _eval_flag(_flag_mtime(book_dir / "HALT") if book_dir else None, last_pass, now, kind="halt")
    flatten = _eval_flag(_flag_mtime(book_dir / "FLATTEN") if book_dir else None, last_pass, now, kind="flatten")
    return {
        "runner": runner or None,
        "loop_alive": age_s is not None and age_s <= TESTNET_ALIVE_STALE_S,
        "loop_age_s": age_s,
        "fast_watch_alive": fw_age_s is not None and fw_age_s <= FAST_WATCH_STALE_S,
        "fast_watch_age_s": fw_age_s,
        "halt": halt,
        "flatten": flatten,
    }


def _carry_exec_env_block(env_dir: Path, env_name: str, now: pd.Timestamp, *, paper_halt_state: Tuple[str, Optional[pd.Timestamp], Optional[dict], Optional[str]],
                          paper_flatten_state: Tuple[str, Optional[pd.Timestamp], Optional[dict], Optional[str]]) -> dict:
    """Fail-closed kill-switch status for one carry_exec environment (`production` or `testnet`)."""
    armed_state, armed_ts, armed_meta, armed_err = _probe_flag_strict(env_dir / "ARMED")
    halt_state, halt_ts, _halt_meta, halt_err = _probe_flag_strict(env_dir / "HALT")
    flat_state, flat_ts, _flat_meta, flat_err = _probe_flag_strict(env_dir / "FLATTEN")
    st_kind, st_doc, st_err = _read_json_strict(env_dir / "status.json")

    unknown_errors: List[str] = []
    if armed_state == "unknown":
        unknown_errors.append(f"ARMED:{armed_err or 'UNKNOWN'}")
    if halt_state == "unknown":
        unknown_errors.append(f"HALT:{halt_err or 'UNKNOWN'}")
    if flat_state == "unknown":
        unknown_errors.append(f"FLATTEN:{flat_err or 'UNKNOWN'}")
    if st_kind == "corrupt":
        unknown_errors.append(f"STATUS:{st_err or 'CORRUPT'}")
    if env_name == "testnet" and paper_halt_state[0] == "unknown":
        unknown_errors.append(f"PAPER_HALT:{paper_halt_state[3] or 'UNKNOWN'}")
    if env_name == "testnet" and paper_flatten_state[0] == "unknown":
        unknown_errors.append(f"PAPER_FLATTEN:{paper_flatten_state[3] or 'UNKNOWN'}")

    last_pass = _latest_journal_pass(env_dir / "journal.jsonl")
    st_ts_raw = None if st_doc is None else (st_doc.get("wall_ms") or st_doc.get("updated_at_ms") or st_doc.get("as_of_utc") or st_doc.get("ran") or st_doc.get("at"))
    st_at = _utc_ts(st_ts_raw)
    if st_at is not None and (st_at - now) / pd.Timedelta(seconds=1) > FUTURE_SKEW_S:
        unknown_errors.append("STATUS:FUTURE_TIMESTAMP")
        st_at = None

    effective_halt_ts = halt_ts
    if effective_halt_ts is None and env_name == "testnet" and paper_halt_state[0] == "active":
        effective_halt_ts = paper_halt_state[1]
    effective_flat_ts = flat_ts
    if effective_flat_ts is None and env_name == "testnet" and paper_flatten_state[0] == "active":
        effective_flat_ts = paper_flatten_state[1]

    # Combine status.json timestamp into pass evaluation if newer than journal
    pass_for_eval = dict(last_pass)
    if st_at is not None:
        j_at = _utc_ts(last_pass.get("ran") or last_pass.get("ts_ms") or last_pass.get("at"))
        if j_at is None or st_at >= j_at:
            pass_for_eval["ran"] = st_at.isoformat(timespec="seconds")
            if st_doc and st_doc.get("state"):
                pass_for_eval["status"] = str(st_doc.get("state"))

    halt = _eval_flag(effective_halt_ts, pass_for_eval, now, kind="halt")
    flatten = _eval_flag(effective_flat_ts, pass_for_eval, now, kind="flatten")
    if halt_state == "unknown":
        halt["status"] = "unknown"
    if flat_state == "unknown":
        flatten["status"] = "unknown"

    age_s = round(max(0.0, (now - st_at) / pd.Timedelta(seconds=1)), 1) if st_at is not None else None
    loop_alive: Optional[bool] = None if (st_kind == "corrupt" or unknown_errors) else (age_s is not None and age_s <= CARRY_EXEC_ALIVE_STALE_S)
    armed = armed_state == "active"

    if unknown_errors:
        state = "unknown"
        severity = "critical" if armed else "warn"
        summary = f"carry_exec ({env_name}) UNKNOWN fail-closed: {', '.join(unknown_errors)}"
    elif flatten["status"] == "unacknowledged_alarm":
        state = "flattening"
        severity = "critical"
        summary = f"carry_exec ({env_name}) ALARM: FLATTEN written {flatten['set_at']} unacknowledged for {flatten['stale_unack_s']:.0f}s"
    elif halt["status"] == "unacknowledged_alarm":
        state = "halted"
        severity = "critical"
        summary = f"carry_exec ({env_name}) ALARM: HALT written {halt['set_at']} unacknowledged for {halt['stale_unack_s']:.0f}s"
    elif armed and not loop_alive:
        state = "armed"
        severity = "critical"
        summary = f"carry_exec ({env_name}) ARMED but heartbeat stale/missing"
    elif flatten["active"]:
        state = "flattening"
        severity = "warn" if flatten["status"] == "pending" else "ok"
        summary = f"carry_exec ({env_name}) FLATTEN {flatten['status']} ({flatten['set_at']})"
    elif halt["active"]:
        state = "halted"
        severity = "warn" if halt["status"] == "pending" else "ok"
        summary = f"carry_exec ({env_name}) HALT {halt['status']} ({halt['set_at']})"
    elif armed:
        state = "armed"
        severity = "ok"
        summary = f"carry_exec ({env_name}) ARMED · loop alive ({age_s:.0f}s ago)"
    else:
        state = "disarmed"
        severity = "ok"
        summary = f"carry_exec ({env_name}) disarmed"

    return {
        "env": env_name,
        "armed": armed,
        "armed_at": _iso_utc(_utc_ts((armed_meta or {}).get("at")) or armed_ts) if armed else None,
        "loop_alive": loop_alive,
        "status_at": _iso_utc(st_at),
        "status_age_s": age_s,
        "halt": halt,
        "flatten": flatten,
        "state": state,
        "fail_closed_unknown": bool(unknown_errors),
        "errors": unknown_errors,
        "severity": severity,
        "summary": summary,
    }


def _carry_exec_block(root: Path, now: pd.Timestamp) -> dict:
    base = root / "state" / "bn_hl_pair"
    paper_base = root / "state" / "paper" / "carry_exec"
    paper_halt = _probe_flag_strict(paper_base / "HALT")
    paper_flatten = _probe_flag_strict(paper_base / "FLATTEN")
    prod = _carry_exec_env_block(base / "production", "production", now, paper_halt_state=paper_halt, paper_flatten_state=paper_flatten)
    test = _carry_exec_env_block(base / "testnet", "testnet", now, paper_halt_state=paper_halt, paper_flatten_state=paper_flatten)
    unknown = prod["fail_closed_unknown"] or test["fail_closed_unknown"]
    sev_rank = {"ok": 0, "warn": 1, "critical": 2}
    severity = prod["severity"] if sev_rank[prod["severity"]] >= sev_rank[test["severity"]] else test["severity"]
    if unknown and severity == "ok":
        severity = "warn"
    state = "unknown" if unknown else ("halted" if (prod["halt"]["active"] or test["halt"]["active"]) else ("flattening" if (prod["flatten"]["active"] or test["flatten"]["active"]) else ("armed" if (prod["armed"] or test["armed"]) else "disarmed")))
    return {
        "production": prod,
        "testnet": test,
        "paper_halt_active": paper_halt[0] == "active",
        "paper_halt_at": _iso_utc(paper_halt[1]) if paper_halt[0] == "active" else None,
        "paper_flatten_active": paper_flatten[0] == "active",
        "paper_flatten_at": _iso_utc(paper_flatten[1]) if paper_flatten[0] == "active" else None,
        "armed": bool(prod["armed"]),
        "halt_active": bool(prod["halt"]["active"] or test["halt"]["active"] or paper_halt[0] == "active"),
        "flatten_active": bool(prod["flatten"]["active"] or test["flatten"]["active"] or paper_flatten[0] == "active"),
        "state": state,
        "fail_closed_unknown": unknown,
        "severity": severity,
        "summary": prod["summary"] if prod["severity"] != "ok" else test["summary"],
    }


def _extract_bot_heartbeat(doc: Optional[dict]) -> Optional[pd.Timestamp]:
    if not isinstance(doc, dict):
        return None
    for key in ("updated_at_utc", "heartbeat_utc", "as_of_utc", "timestamp_utc", "ran", "at", "updated_at_ms", "as_of_ms", "ts_ms"):
        val = doc.get(key)
        if val is not None:
            ts = _utc_ts(val)
            if ts is not None:
                return ts
    return None


def _zero_cap_bots_block(root: Path, now: pd.Timestamp) -> dict:
    """Unified fail-closed kill-switch snapshot covering GLOBAL_HALT and all 11/11 zero-cap bots."""
    paper_root = root / "state" / "paper"
    gh_state, gh_ts, gh_meta, gh_err = _probe_flag_strict(paper_root / "GLOBAL_HALT")
    global_halt_unknown = gh_state == "unknown"
    global_halt_active = gh_state == "active"
    global_halt_at = _iso_utc(_utc_ts((gh_meta or {}).get("triggered_at_utc")) or gh_ts) if global_halt_active else None
    global_halt_source = str((gh_meta or {}).get("source") or "file")[:64] if global_halt_active else None

    bots_map: Dict[str, dict] = {}
    bots_list: List[dict] = []
    halted_count = 0
    running_count = 0
    stale_count = 0
    idle_count = 0
    unknown_count = 0
    unknown_bots: List[str] = []

    for spec in ZERO_CAP_BOT_SPECS:
        bot_id = spec["id"]
        bdir = paper_root / bot_id
        halt_state, halt_ts, halt_meta, halt_err = _probe_flag_strict(bdir / "HALT")

        # mev_bot spans v2.5 (`state/paper/mev_bot`) and v3 (`state/paper/mev_bot/v3`)
        v3_halt_state = "absent"
        v3_halt_ts: Optional[pd.Timestamp] = None
        v3_halt_err: Optional[str] = None
        if bot_id == "mev_bot":
            v3_halt_state, v3_halt_ts, _v3_meta, v3_halt_err = _probe_flag_strict(bdir / "v3" / "HALT")

        st_kind, st_doc, st_err = _read_json_strict(bdir / spec["status_file"])
        br_kind, br_doc, br_err = _read_json_strict(bdir / "breaker_state.json")

        errors: List[str] = []
        if global_halt_unknown:
            errors.append(f"GLOBAL_HALT:{gh_err or 'UNKNOWN'}")
        if halt_state == "unknown":
            errors.append(f"HALT:{halt_err or 'UNKNOWN'}")
        if v3_halt_state == "unknown":
            errors.append(f"V3_HALT:{v3_halt_err or 'UNKNOWN'}")
        if st_kind == "corrupt":
            errors.append(f"STATUS:{st_err or 'CORRUPT'}")
        if br_kind == "corrupt":
            errors.append(f"BREAKER:{br_err or 'CORRUPT'}")

        hb_ts = _extract_bot_heartbeat(st_doc) or _extract_bot_heartbeat(br_doc)
        if hb_ts is not None and (hb_ts - now) / pd.Timedelta(seconds=1) > FUTURE_SKEW_S:
            errors.append("HEARTBEAT:FUTURE_TIMESTAMP")
            hb_ts = None
        hb_age_s = round(max(0.0, (now - hb_ts) / pd.Timedelta(seconds=1)), 1) if hb_ts is not None else None

        eff_halt_ts = halt_ts or v3_halt_ts or (gh_ts if global_halt_active else None)
        own_halt_active = halt_state == "active" or v3_halt_state == "active"
        halt_active = global_halt_active or own_halt_active
        halt_at_utc = _iso_utc(_utc_ts((halt_meta or {}).get("triggered_at_utc")) or eff_halt_ts) if halt_active else None

        breaker_tripped: Optional[bool] = None
        if isinstance(br_doc, dict):
            if isinstance(br_doc.get("tripped"), bool):
                breaker_tripped = br_doc["tripped"]
            elif isinstance(br_doc.get("halted"), bool):
                breaker_tripped = br_doc["halted"]
            elif isinstance(br_doc.get("state"), str):
                breaker_tripped = br_doc["state"].upper() in {"TRIPPED", "HALTED", "OPEN"}

        if errors:
            state = "unknown"
            unknown_count += 1
            unknown_bots.append(bot_id)
        elif halt_active:
            state = "halted"
            halted_count += 1
        elif hb_ts is not None and hb_age_s is not None:
            if hb_age_s <= BOT_HEARTBEAT_STALE_S:
                state = "running"
                running_count += 1
            else:
                state = "stale"
                stale_count += 1
        else:
            state = "idle"
            idle_count += 1

        row = {
            "bot_id": bot_id,
            "label": spec["label"],
            "family": spec["family"],
            "host_profile": spec["host_profile"],
            "halt_active": halt_active,
            "own_halt_active": own_halt_active,
            "v3_halt_active": v3_halt_state == "active" if bot_id == "mev_bot" else None,
            "global_halt_propagated": global_halt_active,
            "halt_at": halt_at_utc,
            "heartbeat_at": _iso_utc(hb_ts),
            "heartbeat_age_s": hb_age_s,
            "breaker_tripped": breaker_tripped,
            "state": state,
            "fail_closed_unknown": bool(errors),
            "errors": errors,
        }
        bots_map[bot_id] = row
        bots_list.append(row)

    total = len(ZERO_CAP_BOT_SPECS)
    all_halted = halted_count == total and unknown_count == 0
    if global_halt_unknown or unknown_count > 0:
        severity = "warn"
        summary = f"Zero-cap fleet UNKNOWN fail-closed ({unknown_count}/{total} unknown: {', '.join(unknown_bots[:4])})"
    elif global_halt_active:
        severity = "ok"
        summary = f"GLOBAL_HALT active ({global_halt_at}) · {halted_count}/{total} zero-cap bots halted"
    elif halted_count > 0:
        severity = "ok"
        summary = f"{halted_count}/{total} zero-cap bots halted · {running_count} running · {idle_count} idle"
    elif running_count > 0:
        severity = "ok"
        summary = f"{running_count}/{total} zero-cap bots running · 0 halted · disarmed"
    else:
        severity = "ok"
        summary = f"0/{total} zero-cap bots halted · {idle_count}/{total} idle/disarmed"

    return {
        "total": total,
        "halted_count": halted_count,
        "running_count": running_count,
        "stale_count": stale_count,
        "idle_count": idle_count,
        "unknown_count": unknown_count,
        "unknown_bots": unknown_bots,
        "all_halted": all_halted,
        "global_halt_active": global_halt_active,
        "global_halt_unknown": global_halt_unknown,
        "global_halt_at": global_halt_at,
        "global_halt_source": global_halt_source,
        "bots": bots_map,
        "bot_rows": bots_list,
        "fail_closed_unknown": bool(global_halt_unknown or unknown_count > 0),
        "severity": severity,
        "summary": summary,
    }


def _unified_summary(now: pd.Timestamp, mn: dict, tn: dict, ce: dict, zc: dict) -> dict:
    unknown_targets: List[str] = []
    if ce.get("fail_closed_unknown"):
        if ce["production"]["fail_closed_unknown"]:
            unknown_targets.append("carry_exec:production")
        if ce["testnet"]["fail_closed_unknown"]:
            unknown_targets.append("carry_exec:testnet")
    if zc.get("global_halt_unknown"):
        unknown_targets.append("zero_cap:GLOBAL_HALT")
    for b in zc.get("unknown_bots") or []:
        unknown_targets.append(f"bot:{b}")

    sev_rank = {"ok": 0, "warn": 1, "unknown": 2, "critical": 3}
    candidates = [mn["severity"], ce["severity"], zc["severity"]]
    if unknown_targets:
        candidates.append("unknown")
    overall = max(candidates, key=lambda s: sev_rank.get(s, 2))
    armed_targets: List[str] = []
    if mn.get("armed"):
        armed_targets.append("mainnet")
    if ce["production"].get("armed"):
        armed_targets.append("carry_exec:production")

    return {
        "schema": "apex.kill_status.unified.v2",
        "as_of_utc": _iso_utc(now),
        "overall_severity": overall,
        "fail_closed_unknown": bool(unknown_targets),
        "unknown_targets": unknown_targets,
        "armed_targets": armed_targets,
        "global_halt_active": bool(zc.get("global_halt_active")),
        "global_halt_at": zc.get("global_halt_at"),
        "zero_cap_bots_total": zc["total"],
        "zero_cap_bots_halted": zc["halted_count"],
        "zero_cap_bots_unknown": zc["unknown_count"],
        "subsystems": {
            "mainnet": {"severity": mn["severity"], "armed": mn["armed"], "halt_active": mn["halt"]["active"], "flatten_active": mn["flatten"]["active"]},
            "testnet": {"loop_alive": tn["loop_alive"], "halt_active": tn["halt"]["active"], "flatten_active": tn["flatten"]["active"]},
            "carry_exec": {"severity": ce["severity"], "state": ce["state"], "armed": ce["armed"], "halt_active": ce["halt_active"], "flatten_active": ce["flatten_active"]},
            "zero_cap_bots": {"severity": zc["severity"], "total": zc["total"], "halted": zc["halted_count"], "unknown": zc["unknown_count"], "global_halt_active": zc["global_halt_active"]},
        },
    }


def snapshot(root: Path, now: Optional[pd.Timestamp] = None) -> Dict[str, Any]:
    """Read-only unified kill-path status snapshot for the Control Center, Telegram bridge, and hl_status (Audit A9)."""
    now_ts = _utc_ts(now) if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    root_p = Path(root)
    mn = _mainnet_block(root_p, now_ts)
    tn = _testnet_block(root_p, now_ts)
    ce = _carry_exec_block(root_p, now_ts)
    zc = _zero_cap_bots_block(root_p, now_ts)
    return {
        "at": now_ts.isoformat(timespec="seconds"),
        "as_of_utc": _iso_utc(now_ts),
        "mainnet": mn,
        "testnet": tn,
        "carry_exec": ce,
        "zero_cap_bots": zc,
        "unified": _unified_summary(now_ts, mn, tn, ce, zc),
        "emergency_runbook": list(EMERGENCY_RUNBOOK),
    }


def status_lines(root: Path, now: Optional[pd.Timestamp] = None) -> Tuple[List[str], List[str]]:
    """(lines, problems) for hl_status: surfaces critical unacknowledged HALT/FLATTEN, dead armed loops, or fail-closed unknowns."""
    snap = snapshot(root, now=now)
    mn = snap["mainnet"]
    ce = snap["carry_exec"]
    zc = snap["zero_cap_bots"]
    lines: List[str] = []
    bad: List[str] = []
    if mn["armed"] or mn["halt"]["active"] or mn["flatten"]["active"]:
        lines.append(f"Kill path (mainnet): {mn['summary']}")
    if mn["severity"] == "critical":
        bad.append(mn["summary"])
    if ce["armed"] or ce["halt_active"] or ce["flatten_active"] or ce["fail_closed_unknown"]:
        lines.append(f"Kill path (carry_exec): {ce['summary']}")
    if ce["severity"] == "critical":
        bad.append(ce["summary"])
    if zc["global_halt_active"] or zc["fail_closed_unknown"]:
        lines.append(f"Kill path (zero_cap_bots): {zc['summary']}")
    if zc["fail_closed_unknown"]:
        bad.append(zc["summary"])
    return lines, bad
