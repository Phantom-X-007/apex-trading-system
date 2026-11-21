"""Operator kill-path verification (Audit A9 — blocks mainnet).

Why
  Pressing HALT or FLATTEN in the Control Center only writes a flag file. On a phone the owner could not tell whether the executing loop
  was alive, whether it had actually picked up the flag, or whether any positions were still open (A9). And if the PC or app is down,
  manually closing positions on Hyperliquid is undone by the next pass unless the API wallet is revoked first.

What
  Read-only, pure snapshot of:
  - Mainnet loop liveness (`state/mainnet/alive.json`, stale past MAINNET_ALIVE_STALE_S = 600 s).
  - Mainnet HALT and FLATTEN flag-to-effect status: compares each flag file's mtime against the latest valid pass in
    `state/mainnet/book/journal.jsonl` (half-line tolerant), flagging `unacknowledged_alarm` past UNACK_ALARM_S (600 s) or `incomplete`
    when `flatten_incomplete` leaves open positions.
  - Testnet active runner liveness (`state/testnet/runner.txt`, `testnet_status.json`, `fast_watch.json`) and its HALT/FLATTEN flags.
  - Off-machine emergency runbook steps (revoke API wallet on app.hyperliquid.xyz -> API, then close positions manually).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

MAINNET_ALIVE_STALE_S = 600.0        # mainnet checks limits every 5 min; >10 min silent is dead/stale
TESTNET_ALIVE_STALE_S = 4500.0       # testnet runs hourly; >75 min silent is stale
FAST_WATCH_STALE_S = 1200.0          # fast_watch runs every 5 min; >20 min silent is stale
UNACK_ALARM_S = 600.0                # HALT or FLATTEN sitting >10 min with no subsequent pass -> critical alarm

EMERGENCY_RUNBOOK: Tuple[str, ...] = (
    "1. If the app, PC, or server is unreachable while armed: open https://app.hyperliquid.xyz -> API and remove/revoke the APEX API wallet immediately (this stops any loop from signing new orders).",
    "2. Close all open perp positions manually on app.hyperliquid.xyz.",
    "3. Do not re-arm on any machine until the outage is diagnosed and recorded in docs/CONTROL_ACCEPTANCE.md.",
)


def _utc_ts(x: Any) -> Optional[pd.Timestamp]:
    if x is None or x == "":
        return None
    try:
        t = pd.Timestamp(x)
        if pd.isna(t):
            return None
        return t.tz_convert("UTC").tz_localize(None) if t.tzinfo is not None else t
    except (ValueError, TypeError):
        return None


def _read_json(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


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
            if isinstance(rec, dict) and rec.get("ran"):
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
    pass_at = _utc_ts(last_pass.get("ran"))
    pass_status = str(last_pass.get("status") or "")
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


def snapshot(root: Path, now: Optional[pd.Timestamp] = None) -> Dict[str, Any]:
    """Read-only kill-path status snapshot for the Control Center and hl_status (Audit A9)."""
    now_ts = _utc_ts(now) if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    return {
        "at": now_ts.isoformat(timespec="seconds"),
        "mainnet": _mainnet_block(Path(root), now_ts),
        "testnet": _testnet_block(Path(root), now_ts),
        "emergency_runbook": list(EMERGENCY_RUNBOOK),
    }


def status_lines(root: Path, now: Optional[pd.Timestamp] = None) -> Tuple[List[str], List[str]]:
    """(lines, problems) for hl_status: surfaces critical unacknowledged HALT/FLATTEN or dead armed mainnet loop."""
    snap = snapshot(root, now=now)
    mn = snap["mainnet"]
    lines: List[str] = []
    bad: List[str] = []
    if mn["armed"] or mn["halt"]["active"] or mn["flatten"]["active"]:
        lines.append(f"Kill path (mainnet): {mn['summary']}")
    if mn["severity"] == "critical":
        bad.append(mn["summary"])
    return lines, bad
