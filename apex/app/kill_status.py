"""Operator kill-path verification (Audit A9 — blocks mainnet, Wave 49 unified kill status).

Why
  Pressing HALT or FLATTEN in the Control Center only writes a flag file. On a phone the owner could not tell whether the executing loop
  was alive, whether it had actually picked up the flag, or whether any positions were still open (A9). And if the PC or app is down,
  manually closing positions on Hyperliquid is undone by the next pass unless the API wallet is revoked first.

What
  Read-only, pure, fail-closed snapshot of:
  - Mainnet loop liveness (`state/mainnet/alive.json`, stale past MAINNET_ALIVE_STALE_S = 600 s).
  - Mainnet HALT (its own `state/mainnet/HALT` or the fleet's `state/paper/GLOBAL_HALT`, which the loop also obeys since #665;
    `halt.held_by` names which, and a GLOBAL_HALT that cannot be checked fails closed as halted) and FLATTEN flag-to-effect status:
    compares each flag file's mtime against the latest valid pass in `state/mainnet/book/journal.jsonl` (half-line tolerant), flagging `unacknowledged_alarm` past UNACK_ALARM_S (600 s) or `incomplete`
    when `flatten_incomplete` leaves open positions.
  - Testnet active runner liveness (`state/testnet/runner.txt`, `testnet_status.json`, `fast_watch.json`) and its HALT/FLATTEN flags.
  - Carry executor (`carry_exec`) production + testnet kill switches (`state/bn_hl_pair/<env>/HALT`, `FLATTEN`, `ARMED`, `status.json`,
    `journal.jsonl`) and paper mirror (`state/paper/carry_exec/HALT`).
  - All 11/11 zero-capital bots (`mev_bot` v2.5/v3 + 10 standalone bots matching `deploy/fleet_supervisor.mjs`) plus
    `state/paper/GLOBAL_HALT`, with exact UTC timestamps and fail-closed `unknown` state whenever kill state or telemetry is corrupt,
    symlinked, unreadable, or future-dated.
  - Off-machine emergency runbook steps (revoke API wallet on app.hyperliquid.xyz -> API, then close positions manually).
  - Wave 59 Stage 1 runtime (`stage1_runtime`, also `snapshot()["stage1_runtime"]`): the 11 fleet bots plus the mev_bot v3
    fast keeper, v3 Felix WS keeper and RedStone Atom OEV solver (14 sleeves). Each carries the HALT files its own code
    obeys (incl. state/paper/mev_bot/felix_HALT, mev_bot_v3/HALT and mev_bot_atom/HALT, fail-closed `unknown` on a
    symlinked or non-regular flag), its arm state (fleet_supervisor_status.json `live_armed_effective` and the sleeve's own
    status `mode`), its gas float against deploy/fleet_supervisor.mjs GAS_FLOOR_SPECS in exact Decimal, its unreconciled
    pre-send journal count, and the state/paper/.signer_lock_*.lock holders with host-local PID liveness. Viewer-safe:
    counts, codes, ages and masked addresses (first 6 + last 4) only; never a PID, path, hash, key or journal payload.
"""
from __future__ import annotations

import functools
import json
import os
import re
import stat
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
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
    {"id": "meme_jito_bot", "label": "Solana Meme-Launch Jito Live-Ready", "family": "standalone", "status_file": "keeper_status.json", "host_profile": "solana"},
)

ZERO_CAP_BOT_IDS: Tuple[str, ...] = tuple(spec["id"] for spec in ZERO_CAP_BOT_SPECS)

EMERGENCY_RUNBOOK: Tuple[str, ...] = (
    "1. If the app, PC, or server is unreachable while armed: open https://app.hyperliquid.xyz -> API and remove/revoke the APEX API wallet immediately (this stops any loop from signing new orders).",
    "2. Close all open perp positions manually on app.hyperliquid.xyz.",
    "3. Do not re-arm on any machine until the outage is diagnosed and recorded in docs/CONTROL_ACCEPTANCE.md.",
)

# ------------------------------------------------------------------------------------------------ Wave 59: Stage 1 runtime
STAGE1_RUNTIME_SCHEMA = "apex.kill_status.stage1_runtime.v1"
FLEET_SUPERVISOR_STATUS_SCHEMA = "apex.fleet_supervisor.status.v1"   # deploy/fleet_supervisor.mjs STATUS_SCHEMA
GAS_OBSERVATION_MAX_AGE_S = 180.0    # deploy/fleet_supervisor.mjs GAS_OBSERVATION_MAX_AGE_MS: an armed bot's older reading halts it
SIGNER_LOCK_SCAN_MAX = 64            # at most this many state/paper/.signer_lock_*.lock files are inspected per snapshot
JOURNAL_DIR_SCAN_MAX = 256           # at most this many live_journal/*.json entries are inspected per sleeve
_COUNT_CAP = 10_000

# deploy/fleet_supervisor.mjs GAS_FLOOR_SPECS, mirrored exactly (a test pins this table to the .mjs): asset -> (decimals, minimum).
STAGE1_GAS_FLOOR_SPECS: Dict[str, Tuple[int, str]] = {
    "HYPE": (18, "0.5"),
    "SUI": (9, "2.0"),
    "ETH": (18, "0.05"),
    "SOL": (9, "0.5"),
}
# The supervisor's reading order (evaluateGasFloor): exact base units first, then human-unit fallbacks.
_GAS_BASE_UNIT_KEYS: Tuple[str, ...] = ("nativeBalanceBase", "operatorBalanceWei", "gasBalanceBase", "gas_balance_base_units")
_GAS_HUMAN_KEYS: Tuple[str, ...] = ("gas_balance", "native_balance", "wallet_gas_balance")
_GAS_OBSERVED_KEYS: Tuple[str, ...] = (
    "gasObservedAtMs", "gasObservedMs", "gasBalanceObservedAtMs", "gasBalanceObservedMs",
    "observedAtMs", "observedMs", "observed_ms", "observed_at_ms",
)
_ARMED_MODE_PREFIXES: Tuple[str, ...] = ("LIVE_ARMED", "BROADCAST", "DEPLOY_LIVE")
_DISARMED_MODE_PREFIXES: Tuple[str, ...] = ("DISARMED", "DRY_RUN", "PAPER", "SHADOW", "OFFLINE", "DEPLOY_PREFLIGHT")
_SOL_JOURNAL_FINAL_STATES = frozenset({"LANDED", "FAILED_ONCHAIN", "EXPIRED"})          # sol_jito_bot/jito_bundle_broadcaster.mjs
_MEME_OPEN_POSITION_STATES = frozenset({"PENDING_ENTRY", "OPEN", "PENDING_EXIT"})       # meme_jito_bot/meme_live_executor.mjs
_SIGNER_LOCK_RE = re.compile(r"\.signer_lock_([A-Za-z0-9]{1,16})_([A-Za-z0-9]{8,128})\.lock")
_EVM_PENDING_RE = re.compile(r"live_pending_tx_[0-9]{1,10}_0x[0-9a-fA-F]{40}\.json")   # keepers_evm/evm_live_signer.mjs
_DIGITS_RE = re.compile(r"[0-9]{1,80}")
_DECIMAL_TEXT_RE = re.compile(r"[0-9]{1,40}(?:\.[0-9]{1,40})?")

# The halt file every EVM-family signer also obeys: state/paper/mev_bot/HALT (v3, v3 Felix, Atom, the PGA calibrator and the
# shared keepers_evm/evm_live_signer.mjs all read it).
_MEV_FAMILY_HALT = ("mev_bot/HALT", "MEV_FAMILY")


def _stage1_spec(sid: str, *, state_dir: str, fleet_bot: bool, gas_asset: str, halt_files: Tuple[Tuple[str, str], ...],
                 status_files: Tuple[str, ...], journals: Tuple[Tuple[str, str], ...] = (), lock_families: Tuple[str, ...] = (),
                 positions_file: Optional[str] = None, bid_ledger: Optional[str] = None) -> Dict[str, Any]:
    return {
        "id": sid, "state_dir": state_dir, "fleet_bot": fleet_bot, "gas_asset": gas_asset, "halt_files": halt_files,
        "status_files": status_files, "journals": journals, "lock_families": lock_families,
        "positions_file": positions_file, "bid_ledger": bid_ledger,
    }


def _evm_signer_spec(sid: str) -> Dict[str, Any]:
    """One of the five EVM bots armed through the shared keepers_evm/evm_live_signer.mjs (one pending journal per chain and key)."""
    return _stage1_spec(sid, state_dir=sid, fleet_bot=True, gas_asset="ETH", halt_files=((f"{sid}/HALT", "OWN"), _MEV_FAMILY_HALT),
                        status_files=("keeper_status.json",), journals=(("live_pending_tx_*.json", "evm_glob"),),
                        lock_families=("evm",))


# Every path below is relative to state/paper and is exactly what the sleeve's own code reads or writes (Wave 58 sources).
STAGE1_RUNTIME_SPECS: Tuple[Dict[str, Any], ...] = (
    _stage1_spec("mev_bot", state_dir="mev_bot", fleet_bot=True, gas_asset="HYPE", halt_files=(("mev_bot/HALT", "OWN"),),
                 status_files=("keeper_status.json",), journals=(("felix_pending_tx.json", "file"),)),
    _stage1_spec("sui_mev_bot", state_dir="sui_mev_bot", fleet_bot=True, gas_asset="SUI", halt_files=(("sui_mev_bot/HALT", "OWN"),),
                 status_files=("keeper_status.json",), journals=(("submission_pending", "file"),), lock_families=("sui",)),
    _evm_signer_spec("keepers_evm"),
    _evm_signer_spec("evm_hidden_edges_bot"),
    _evm_signer_spec("univ4_fluid_bot"),
    _evm_signer_spec("oracle_rebase_bot"),
    _stage1_spec("pga_gas_optimizer", state_dir="pga_gas_optimizer", fleet_bot=True, gas_asset="HYPE",
                 halt_files=(("pga_gas_optimizer/HALT", "OWN"), _MEV_FAMILY_HALT), status_files=("fee_advisory.json",)),
    _stage1_spec("sol_jito_bot", state_dir="sol_jito_bot", fleet_bot=True, gas_asset="SOL", halt_files=(("sol_jito_bot/HALT", "OWN"),),
                 status_files=("keeper_status.json",), journals=(("live_journal", "sol_dir"),), lock_families=("sol",)),
    _evm_signer_spec("stablecoin_depeg_bot"),
    _stage1_spec("hypercore_evm_arb", state_dir="hypercore_evm_arb", fleet_bot=True, gas_asset="HYPE",
                 halt_files=(("hypercore_evm_arb/HALT", "OWN"),), status_files=("keeper_status.json",)),
    _stage1_spec("meme_jito_bot", state_dir="meme_jito_bot", fleet_bot=True, gas_asset="SOL", halt_files=(("meme_jito_bot/HALT", "OWN"),),
                 status_files=("keeper_status.json",), journals=(("live_journal", "sol_dir"),), lock_families=("sol",),
                 positions_file="live_positions.json"),
    # Not in the supervisor's FLEET table: started on their own, stopped by their own HALT, mev_bot/HALT and GLOBAL_HALT.
    _stage1_spec("mev_bot_v3", state_dir="mev_bot_v3", fleet_bot=False, gas_asset="HYPE",
                 halt_files=(("mev_bot_v3/HALT", "OWN"), _MEV_FAMILY_HALT), status_files=("v3_keeper_status.json", "keeper_status.json"),
                 journals=(("v3_pending_tx.json", "file"),), lock_families=("evm:999",)),
    _stage1_spec("mev_bot_felix_v3", state_dir="mev_bot_v3", fleet_bot=False, gas_asset="HYPE",
                 halt_files=(("mev_bot_v3/HALT", "OWN"), _MEV_FAMILY_HALT), status_files=("felix_v3_keeper_status.json",),
                 journals=(("felix_pending_tx.json", "file"),), lock_families=("evm:999",)),
    _stage1_spec("mev_bot_atom", state_dir="mev_bot_atom", fleet_bot=False, gas_asset="HYPE",
                 halt_files=(("mev_bot_atom/HALT", "OWN"), _MEV_FAMILY_HALT), status_files=("atom_status.json",),
                 bid_ledger="atom_bid_journal.json"),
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


def _probe_global_halt(path: Path) -> Tuple[str, Optional[pd.Timestamp], Optional[str]]:
    """('absent'|'active'|'unknown', mtime, error) of the fleet's GLOBAL_HALT as the mainnet loop reads it (mainnet._flag_present).

    Only "no such file" or "not a folder" is absent. Any other error, or a symlink (whether the loop holds depends on its target), is
    'unknown', which the mainnet block shows as halted (fail closed). Any other entry, a folder included, holds the loop: 'active'.
    """
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return "absent", None, None
    except OSError:
        return "unknown", None, "GLOBAL_HALT_PROBE_ERROR"
    if stat.S_ISLNK(st.st_mode):
        return "unknown", None, "SYMLINK_FORBIDDEN"
    try:
        return "active", pd.Timestamp(st.st_mtime, unit="s"), None
    except (OverflowError, ValueError):
        return "unknown", None, "GLOBAL_HALT_BAD_MTIME"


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
    own_at = _flag_mtime(mn / "HALT")
    # W67: since #665 the loop holds on the fleet's GLOBAL_HALT as on its own HALT (apex.live.mainnet.halt_in_place). The block shows the
    # loop halted while either is there; a GLOBAL_HALT path that cannot be looked at fails closed (halt shown, state "unknown").
    gh_state, gh_at, gh_err = _probe_global_halt(root / "state" / "paper" / "GLOBAL_HALT")
    held_by: List[str] = (["mainnet HALT"] if own_at is not None else []) + (["fleet GLOBAL_HALT"] if gh_state != "absent" else [])
    present = [t for t in (own_at, gh_at) if t is not None]
    halt_at = min(present) if present else None
    halt = _eval_flag(halt_at, last_pass, now, kind="halt")
    # A pass under HALT with nothing to close journals nothing (stack_exec.run returns "watched" first), so the journal alone left every
    # HALT "not picked up" after 10 minutes: a false ALARM while the loop was obeying it, after every restart under HALT (audit Y13). The
    # sign of life says it: a pass that STARTED after HALT was written, read it ("halt": true) and completed.
    started = _utc_ts(alive.get("started"))
    if halt["active"] and not halt["acknowledged"] and halt_at is not None and started is not None and alive.get("halt") is True \
            and started >= halt_at - pd.Timedelta(seconds=2):
        halt.update(acknowledged=True, ack_pass_at=started.isoformat(timespec="seconds"), ack_status=str(alive.get("status") or ""),
                    stale_unack_s=0.0, status="acknowledged")
    gh_unknown = gh_state == "unknown"
    if gh_unknown:
        held_by[-1] = "fleet GLOBAL_HALT (cannot be checked: fail closed)"
        if not halt["active"]:
            halt.update(active=True, status="unknown")
    halt["held_by"] = list(held_by)
    by = " + ".join(held_by)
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
        reasons.append(f"ALARM: HALT ({by}) written {halt['set_at']} not picked up for {halt['stale_unack_s']:.0f}s")
    if armed and not loop_alive:
        severity = "critical"
        age_txt = "never seen" if loop_age_s is None else f"{loop_age_s / 60:.1f} min old"
        reasons.append(f"ALARM: mainnet is ARMED but loop heartbeat is dead/stale ({age_txt})")

    if gh_unknown and severity == "ok":
        severity = "warn"
    if reasons:
        summary = " | ".join(reasons)
    elif flatten["status"] == "flattened":
        summary = f"FLATTEN written {flatten['set_at']} · mainnet pass {flatten['ack_pass_at']} flattened all positions"
    elif flatten["status"] == "pending":
        severity = "warn"
        summary = f"FLATTEN written {flatten['set_at']} · waiting for next 5-min mainnet pass ({flatten['stale_unack_s']:.0f}s)"
    elif halt["status"] == "acknowledged":
        summary = f"HALT ({by}) written {halt['set_at']} · acknowledged by pass {halt['ack_pass_at']} ({halt['ack_status']})"
    elif halt["status"] == "pending":
        severity = "warn"
        summary = f"HALT ({by}) written {halt['set_at']} · waiting for next 5-min mainnet pass ({halt['stale_unack_s']:.0f}s)"
    elif halt["status"] == "unknown":
        severity = "warn"
        summary = f"HALT UNKNOWN, shown as halted: the fleet GLOBAL_HALT cannot be checked ({gh_err}); the loop treats it as in place"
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
        "halt_held_by": list(held_by),
        "global_halt": {"state": gh_state, "set_at": _iso_utc(gh_at), "error": gh_err},
        "fail_closed_unknown": gh_unknown,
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


def _carry_exec_env_block(env_dir: Path, env_name: str, now: pd.Timestamp) -> dict:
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

    last_pass = _latest_journal_pass(env_dir / "journal.jsonl")
    st_ts_raw = None if st_doc is None else (st_doc.get("wall_ms") or st_doc.get("updated_at_ms") or st_doc.get("as_of_utc") or st_doc.get("ran") or st_doc.get("at"))
    st_at = _utc_ts(st_ts_raw)
    if st_at is not None and (st_at - now) / pd.Timedelta(seconds=1) > FUTURE_SKEW_S:
        unknown_errors.append("STATUS:FUTURE_TIMESTAMP")
        st_at = None

    # Compute HALT / FLATTEN strictly from bn_hl_pair/<env> executor flags (never fall back to state/paper/carry_exec).
    effective_halt_ts = halt_ts
    effective_flat_ts = flat_ts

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
    prod = _carry_exec_env_block(base / "production", "production", now)
    test = _carry_exec_env_block(base / "testnet", "testnet", now)
    unknown = prod["fail_closed_unknown"] or test["fail_closed_unknown"]
    sev_rank = {"ok": 0, "warn": 1, "critical": 2}
    severity = prod["severity"] if sev_rank[prod["severity"]] >= sev_rank[test["severity"]] else test["severity"]
    if unknown and severity == "ok":
        severity = "warn"
    exec_halt_active = bool(prod["halt"]["active"] or test["halt"]["active"])
    exec_flatten_active = bool(prod["flatten"]["active"] or test["flatten"]["active"])
    state = "unknown" if unknown else ("halted" if exec_halt_active else ("flattening" if exec_flatten_active else ("armed" if (prod["armed"] or test["armed"]) else "disarmed")))
    return {
        "production": prod,
        "testnet": test,
        "paper_halt_active": paper_halt[0] == "active",
        "paper_halt_at": _iso_utc(paper_halt[1]) if paper_halt[0] == "active" else None,
        "paper_flatten_active": paper_flatten[0] == "active",
        "paper_flatten_at": _iso_utc(paper_flatten[1]) if paper_flatten[0] == "active" else None,
        "armed": bool(prod["armed"]),
        "halt_active": exec_halt_active,
        "flatten_active": exec_flatten_active,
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

        # mev_bot spans v2.5 (`state/paper/mev_bot`) and v3 (legacy `state/paper/mev_bot/v3`). Wave 58 sleeves keep their own
        # HALT files: the v2.5 Felix keeper's trip file (`mev_bot/felix_HALT`), the v3 fast + v3 Felix keepers' state dir
        # (`mev_bot_v3/HALT`) and the RedStone Atom solver (`mev_bot_atom/HALT`). Each stops only its own sleeve, so it is
        # reported here (and fails the row closed when unreadable) but never marks the whole v2.5 row halted.
        is_mev = bot_id == "mev_bot"
        v3_halt_state = "absent"
        v3_halt_ts: Optional[pd.Timestamp] = None
        v3_halt_err: Optional[str] = None
        sub_halts: Dict[str, Tuple[str, Optional[str]]] = {}
        if is_mev:
            v3_halt_state, v3_halt_ts, _v3_meta, v3_halt_err = _probe_flag_strict(bdir / "v3" / "HALT")
            for code, sub_path in (
                ("V3_STATE_DIR_HALT", paper_root / "mev_bot_v3" / "HALT"),
                ("FELIX_HALT", bdir / "felix_HALT"),
                ("ATOM_HALT", paper_root / "mev_bot_atom" / "HALT"),
            ):
                sub_state, _sub_ts, _sub_meta, sub_err = _probe_flag_strict(sub_path)
                sub_halts[code] = (sub_state, sub_err)

        st_kind, st_doc, st_err = _read_json_strict(bdir / spec["status_file"])
        br_kind, br_doc, br_err = _read_json_strict(bdir / "breaker_state.json")

        errors: List[str] = []
        if global_halt_unknown:
            errors.append(f"GLOBAL_HALT:{gh_err or 'UNKNOWN'}")
        if halt_state == "unknown":
            errors.append(f"HALT:{halt_err or 'UNKNOWN'}")
        if v3_halt_state == "unknown":
            errors.append(f"V3_HALT:{v3_halt_err or 'UNKNOWN'}")
        for code, (sub_state, sub_err) in sub_halts.items():
            if sub_state == "unknown":
                errors.append(f"{code}:{sub_err or 'UNKNOWN'}")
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
            "v3_halt_active": (v3_halt_state == "active" or sub_halts["V3_STATE_DIR_HALT"][0] == "active") if is_mev else None,
            "v3_legacy_halt_active": v3_halt_state == "active" if is_mev else None,
            "v3_state_dir_halt_active": sub_halts["V3_STATE_DIR_HALT"][0] == "active" if is_mev else None,
            "felix_halt_active": sub_halts["FELIX_HALT"][0] == "active" if is_mev else None,
            "atom_halt_active": sub_halts["ATOM_HALT"][0] == "active" if is_mev else None,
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


@functools.lru_cache(maxsize=1)
def _win_kernel32() -> Any:
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes, k32.OpenProcess.restype = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD), wintypes.HANDLE
    k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.CloseHandle.argtypes, k32.CloseHandle.restype = (wintypes.HANDLE,), wintypes.BOOL
    return k32


def _pid_alive(pid: Any) -> Optional[bool]:
    """Host-local liveness of a signer-lock holder, without signalling it: True alive, False gone, None cannot be told.

    POSIX: kill(pid, 0) delivers no signal. Windows: os.kill(pid, 0) would send CTRL_C_EVENT, so the process is only opened for a
    limited query (OpenProcess + GetExitCodeProcess == STILL_ACTIVE), as apex/live/stack_exec.pid_alive does. A lock written in
    another container or on another host names a PID from another process table, so the answer holds on the same host only.
    """
    if type(pid) is not int or not 0 < pid < 2**31:
        return None
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            k32 = _win_kernel32()
            handle = k32.OpenProcess(0x1000, False, pid)            # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                err = ctypes.get_last_error()
                return True if err == 5 else (False if err == 87 else None)   # ACCESS_DENIED: exists; INVALID_PARAMETER: gone
            try:
                code = wintypes.DWORD()
                if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return None
                return code.value == 259                            # STILL_ACTIVE
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def _mask_key(raw: str) -> str:
    """A signer address or public key as its first 6 (0x form) or 4 (base58) characters, an ellipsis and its last 4: never whole."""
    s = str(raw)
    if s[:2].lower() == "0x" and len(s) > 10:
        return f"{s[:6]}…{s[-4:]}"
    return f"{s[:4]}…{s[-4:]}" if len(s) > 8 else "…"


def _age_s(now: pd.Timestamp, ts: Optional[pd.Timestamp]) -> Optional[float]:
    if ts is None or (ts - now) / pd.Timedelta(seconds=1) > FUTURE_SKEW_S:
        return None
    return round(max(0.0, (now - ts) / pd.Timedelta(seconds=1)), 1)


def _regular_stat(path: Path) -> Tuple[str, Optional[os.stat_result]]:
    """('absent'|'regular'|'irregular', stat): a symlink, a directory or an unreadable entry is 'irregular' (fail closed)."""
    try:
        if not os.path.lexists(path):
            return "absent", None
        if path.is_symlink():
            return "irregular", None
        st = path.stat()
        return ("regular", st) if stat.S_ISREG(st.st_mode) else ("irregular", None)
    except OSError:
        return "irregular", None


def _dir_names(path: Path) -> Tuple[str, List[str]]:
    """('absent'|'ok'|'irregular', sorted entry names) of a real (non-symlinked) directory; never follows a link."""
    try:
        if not os.path.lexists(path):
            return "absent", []
        if path.is_symlink() or not path.is_dir():
            return "irregular", []
        with os.scandir(path) as it:
            return "ok", sorted(entry.name for entry in it)
    except OSError:
        return "irregular", []


def _supervisor_view(paper_root: Path) -> Tuple[str, Dict[str, dict]]:
    """('absent'|'ok'|'corrupt', bots) from deploy/fleet_supervisor.mjs's state/paper/fleet_supervisor_status.json."""
    kind, doc, _err = _read_json_strict(paper_root / "fleet_supervisor_status.json")
    if kind != "ok" or doc is None:
        return kind, {}
    bots = doc.get("bots")
    if doc.get("schema") != FLEET_SUPERVISOR_STATUS_SCHEMA or not isinstance(bots, dict):
        return "corrupt", {}
    return "ok", {str(k): v for k, v in bots.items() if isinstance(v, dict)}


def _mode_arm_reading(doc: Optional[dict]) -> Optional[str]:
    mode = doc.get("mode") if isinstance(doc, dict) else None
    if not isinstance(mode, str):
        return None
    upper = mode.strip().upper()
    if upper.startswith(_ARMED_MODE_PREFIXES):
        return "armed"
    if upper.startswith(_DISARMED_MODE_PREFIXES):
        return "disarmed"
    return None


def _arm_eval(spec: Dict[str, Any], sup_kind: str, sup_bots: Dict[str, dict], docs: List[dict],
              status_corrupt: bool) -> Tuple[str, List[str]]:
    """('armed'|'disarmed'|'unreported'|'unknown', sources). An armed reading from any source is never hidden by another one."""
    armed_src: List[str] = []
    disarmed_src: List[str] = []
    supervisor_unknown = False
    if spec["fleet_bot"]:
        if sup_kind == "corrupt":
            supervisor_unknown = True
        elif sup_kind == "ok":
            effective = sup_bots.get(spec["id"], {}).get("live_armed_effective")
            if effective == "1":
                armed_src.append("SUPERVISOR")
            elif effective == "0":
                disarmed_src.append("SUPERVISOR")
    readings = {_mode_arm_reading(doc) for doc in docs}
    if "armed" in readings:
        armed_src.append("STATUS_MODE")
    elif "disarmed" in readings:
        disarmed_src.append("STATUS_MODE")
    if armed_src:
        return "armed", armed_src
    if supervisor_unknown or (status_corrupt and "SUPERVISOR" not in disarmed_src):
        return "unknown", []
    if disarmed_src:
        return "disarmed", disarmed_src
    return "unreported", []


def _gas_reading(doc: dict, asset: str) -> Tuple[Any, bool]:
    """(raw value, is_base_units) in deploy/fleet_supervisor.mjs evaluateGasFloor's order; a null reading is no reading."""
    for key in _GAS_BASE_UNIT_KEYS:
        if doc.get(key) is not None:
            return doc[key], True
    for key in _GAS_HUMAN_KEYS:
        if doc.get(key) is not None:
            return doc[key], False
    gas = doc.get("gas")
    if isinstance(gas, dict) and gas.get("balance") is not None:
        return gas["balance"], False
    balances = doc.get("gas_balances")
    if isinstance(balances, dict) and balances.get(asset) is not None:
        return balances[asset], False
    if doc.get(asset) is not None:
        return doc[asset], False
    return None, False


def _parse_base_units(raw: Any) -> Optional[int]:
    if type(raw) is int and raw >= 0:
        return raw
    if isinstance(raw, str) and _DIGITS_RE.fullmatch(raw.strip()):
        return int(raw.strip())
    return None                                                      # floats, negatives, decimals: INVALID_TELEMETRY


def _parse_human_units(raw: Any, decimals: int) -> Optional[int]:
    try:
        with localcontext(Context(prec=120)):
            if type(raw) is int:
                return raw * 10**decimals if raw >= 0 else None
            if isinstance(raw, float):
                if raw != raw or raw in (float("inf"), float("-inf")) or raw < 0:
                    return None
                value = Decimal(repr(raw)).quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)
            elif isinstance(raw, str) and _DECIMAL_TEXT_RE.fullmatch(raw.strip()):
                txt = raw.strip()
                if len(txt.partition(".")[2]) > decimals:
                    return None
                value = Decimal(txt)
            else:
                return None
            return int(value.scaleb(decimals))
    except (InvalidOperation, ValueError, OverflowError):
        return None


def _fmt_units(units: int, decimals: int) -> str:
    """Exact human amount of `units` base units (no float ever touches it)."""
    with localcontext(Context(prec=200)):
        txt = format(Decimal(units).scaleb(-decimals), "f")
    if "." in txt:
        txt = txt.rstrip("0").rstrip(".")
    return txt or "0"


def _observed_ms(doc: dict) -> Tuple[bool, Optional[int]]:
    """(present, epoch ms) of the first gas observation stamp the supervisor reads; (True, None) when it is malformed."""
    for key in _GAS_OBSERVED_KEYS:
        val = doc.get(key)
        if val is None:
            continue
        if type(val) is int and val >= 0:
            return True, val
        if isinstance(val, str) and _DIGITS_RE.fullmatch(val.strip()):
            return True, int(val.strip())
        return True, None
    return False, None


def _gas_eval(spec: Dict[str, Any], docs: List[dict], status_corrupt: bool, armed: bool, now: pd.Timestamp) -> Dict[str, Any]:
    """Gas float vs the supervisor's floor: ok | breached | stale | unreported (+ an allowlisted gas_error code).

    Mirrors deploy/fleet_supervisor.mjs evaluateGasFloor, which is what halts a bot: an armed sleeve needs fresh (<= 180 s)
    exact base units or it reads breached. A disarmed reading that is old or carries no stamp reads stale (its floor is still
    checked). Corrupt telemetry, malformed values and future stamps fail closed as breached.
    """
    asset = spec["gas_asset"]
    decimals, floor_txt = STAGE1_GAS_FLOOR_SPECS.get(asset, STAGE1_GAS_FLOOR_SPECS["ETH"])
    with localcontext(Context(prec=120)):
        floor_units = int(Decimal(floor_txt).scaleb(decimals))
    out: Dict[str, Any] = {
        "gas_asset": asset, "gas_floor": floor_txt, "gas_balance": None,
        "gas_status": "unreported", "gas_error": None, "gas_observed_age_s": None,
    }
    raw: Any = None
    is_base = False
    used: Optional[dict] = None
    for doc in docs:
        raw, is_base = _gas_reading(doc, asset)
        if raw is not None:
            used = doc
            break
    if raw is None or used is None:
        if status_corrupt:
            out.update(gas_status="breached", gas_error="STATUS_CORRUPT")
        elif armed:
            out.update(gas_status="breached", gas_error="MISSING_TELEMETRY")
        return out
    units = _parse_base_units(raw) if is_base else _parse_human_units(raw, decimals)
    if units is None:
        out.update(gas_status="breached", gas_error="INVALID_TELEMETRY")
        return out
    out["gas_balance"] = _fmt_units(units, decimals)
    if armed and not is_base:
        out.update(gas_status="breached", gas_error="ARMED_NEEDS_BASE_UNITS")
        return out
    present, observed = _observed_ms(used)
    now_ms = int(now.value // 1_000_000)
    if present and (observed is None or observed - now_ms > FUTURE_SKEW_S * 1000):
        out.update(gas_status="breached", gas_error="INVALID_OBSERVED_AT")
        return out
    age_s = round(max(0.0, (now_ms - observed) / 1000.0), 1) if present and observed is not None else None
    out["gas_observed_age_s"] = age_s
    if units < floor_units:
        out.update(gas_status="breached", gas_error="BELOW_FLOOR")
    elif age_s is None:
        out.update(gas_status="breached" if armed else "stale", gas_error="MISSING_OBSERVED_AT" if armed else "NO_OBSERVED_AT")
    elif age_s > GAS_OBSERVATION_MAX_AGE_S:
        out.update(gas_status="breached" if armed else "stale", gas_error="STALE_TELEMETRY" if armed else "STALE_OBSERVATION")
    else:
        out["gas_status"] = "ok"
    return out


def _journal_eval(spec: Dict[str, Any], sdir: Path, now: pd.Timestamp) -> Dict[str, Any]:
    """Unreconciled pre-send records the sleeve's code would block on: counts and ages only, never a hash, key or payload.

    file      one durable record (v3_pending_tx.json, felix_pending_tx.json, Sui submission_pending): present = 1 pending.
    evm_glob  keepers_evm/evm_live_signer.mjs live_pending_tx_<chainId>_<address>.json, one per (chain, key).
    sol_dir   sol_jito / meme_jito live_journal/<txSignature>.json: pending until LANDED, FAILED_ONCHAIN or EXPIRED.
    A symlinked, non-regular or unparseable record counts as pending AND corrupt (the bots refuse every send on it too).
    """
    pending = corrupt = 0
    ages: List[float] = []
    truncated = False

    def _count_record(path: Path) -> None:
        nonlocal pending, corrupt
        kind, st = _regular_stat(path)
        if kind == "absent":
            return
        pending += 1
        if kind != "regular" or st is None or _read_json_strict(path)[0] != "ok":
            corrupt += 1
            return
        age = _age_s(now, pd.Timestamp(st.st_mtime, unit="s"))
        if age is not None:
            ages.append(age)

    for name, kind in spec["journals"]:
        if kind == "file":
            _count_record(sdir / name)
        elif kind == "evm_glob":
            dir_kind, names = _dir_names(sdir)
            if dir_kind == "irregular":
                pending += 1
                corrupt += 1
            for entry in names:
                if _EVM_PENDING_RE.fullmatch(entry):
                    _count_record(sdir / entry)
        elif kind == "sol_dir":
            jdir = sdir / name
            dir_kind, names = _dir_names(jdir)
            if dir_kind == "irregular":
                pending += 1
                corrupt += 1
                continue
            entries = [n for n in names if n.endswith(".json") and not n.startswith(".")]
            truncated = truncated or len(entries) > JOURNAL_DIR_SCAN_MAX
            for entry in entries[:JOURNAL_DIR_SCAN_MAX]:
                jkind, doc, _err = _read_json_strict(jdir / entry)
                state = doc.get("state") if (jkind == "ok" and doc is not None) else None
                if not isinstance(state, str):
                    pending += 1
                    corrupt += 1
                    continue
                if state in _SOL_JOURNAL_FINAL_STATES:
                    continue
                pending += 1
                created = doc.get("createdAtMs") if doc is not None else None
                age = _age_s(now, _utc_ts(created)) if type(created) is int else None
                if age is not None:
                    ages.append(age)
    return {
        "pending_journal_count": min(pending, _COUNT_CAP),
        "pending_journal_corrupt": min(corrupt, _COUNT_CAP),
        "oldest_pending_age_s": max(ages) if ages else None,
        "journal_scan_truncated": truncated,
    }


def _open_positions(sdir: Path, name: Optional[str]) -> Optional[int]:
    """meme_jito_bot live_positions.json: PENDING_ENTRY / OPEN / PENDING_EXIT positions (a count; None when absent or corrupt)."""
    if not name:
        return None
    kind, doc, _err = _read_json_strict(sdir / name)
    positions = doc.get("positions") if (kind == "ok" and doc is not None) else None
    if not isinstance(positions, dict):
        return None
    return min(sum(1 for p in positions.values() if isinstance(p, dict) and p.get("status") in _MEME_OPEN_POSITION_STATES), _COUNT_CAP)


def _bid_ledger_entries(sdir: Path, name: Optional[str]) -> Optional[int]:
    """mev_bot/v3/atom_oev_solver.mjs atom_bid_journal.json: single-use bid ids spent today (a ledger, never "pending")."""
    if not name:
        return None
    kind, doc, _err = _read_json_strict(sdir / name)
    ids = doc.get("bidIds") if (kind == "ok" and doc is not None) else None
    return min(len(ids), _COUNT_CAP) if isinstance(ids, list) else None


def _lock_candidates(chain: str, family: str) -> List[str]:
    """Stage 1 sleeves whose signer can hold a lock on `chain` (sui / sol / an EVM chain id)."""
    out: List[str] = []
    for spec in STAGE1_RUNTIME_SPECS:
        fams = spec["lock_families"]
        if family in ("sui", "sol"):
            if family in fams:
                out.append(spec["id"])
        elif family == "evm" and ("evm" in fams or f"evm:{chain}" in fams):
            out.append(spec["id"])
    return out


def _signer_locks_eval(paper_root: Path, now: pd.Timestamp, sup_bots: Dict[str, dict]) -> Dict[str, Any]:
    """state/paper/.signer_lock_<chain>_<key>.lock holders: chain, masked key, liveness and age (never the PID or the full key).

    A lock is attributed to a sleeve through the supervisor's PID table, else when only one sleeve signs on that chain.
    """
    out: Dict[str, Any] = {
        "count": 0, "held": 0, "stale": 0, "unverified": 0, "corrupt": 0, "unattributed": 0,
        "truncated": False, "scan_ok": True, "locks": [],
    }
    dir_kind, names = _dir_names(paper_root)
    if dir_kind == "irregular":
        out["scan_ok"] = False
        return out
    lock_names = [n for n in names if _SIGNER_LOCK_RE.fullmatch(n)]
    out["truncated"] = len(lock_names) > SIGNER_LOCK_SCAN_MAX
    pid_owner = {row["pid"]: bot for bot, row in sup_bots.items() if type(row.get("pid")) is int and row["pid"] > 0}
    for name in lock_names[:SIGNER_LOCK_SCAN_MAX]:
        match = _SIGNER_LOCK_RE.fullmatch(name)
        if match is None:
            continue
        chain = match.group(1).lower()
        family = chain if chain in ("sui", "sol") else ("evm" if chain.isdigit() else "other")
        kind, doc, _err = _read_json_strict(paper_root / name)
        pid = doc.get("pid") if (kind == "ok" and doc is not None) else None
        if type(pid) is not int or pid <= 0:
            state, alive, pid = "corrupt", None, None
        else:
            alive = _pid_alive(pid)
            state = "held" if alive is True else ("stale" if alive is False else "unverified")
        acquired = _utc_ts(doc.get("acquiredAtUtc")) if (kind == "ok" and doc is not None) else None
        candidates = _lock_candidates(chain, family)
        owner = pid_owner.get(pid) if pid is not None else None
        bot_id = owner if owner in candidates else (candidates[0] if len(candidates) == 1 else None)
        out[state] += 1
        if bot_id is None:
            out["unattributed"] += 1
        out["locks"].append({
            "chain": chain,
            "family": family,
            "address_masked": _mask_key(match.group(2)),
            "state": state,
            "pid_alive": alive,
            "age_s": _age_s(now, acquired),
            "bot_id": bot_id,
        })
    out["count"] = len(out["locks"])
    return out


def _stage1_sleeve_rows(paper_root: Path, now: pd.Timestamp) -> Tuple[List[dict], Dict[str, Any], Tuple[str, Optional[str]]]:
    """(rows, signer_locks, (global_halt_state, error)) for STAGE1_RUNTIME_SPECS. Read-only: nothing is created or changed."""
    cache: Dict[str, Tuple[str, Optional[str]]] = {}

    def probe(rel: str) -> Tuple[str, Optional[str]]:
        if rel not in cache:
            state, _ts, _meta, err = _probe_flag_strict(paper_root.joinpath(*rel.split("/")))
            cache[rel] = (state, err)
        return cache[rel]

    gh_state, gh_err = probe("GLOBAL_HALT")
    sup_kind, sup_bots = _supervisor_view(paper_root)
    locks = _signer_locks_eval(paper_root, now, sup_bots)
    active_lock_ids = {row["bot_id"] for row in locks["locks"] if row["bot_id"] and row["state"] in ("held", "unverified")}

    rows: List[dict] = []
    for spec in STAGE1_RUNTIME_SPECS:
        sdir = paper_root / spec["state_dir"]
        sources: List[str] = []
        errors: List[str] = []
        for rel, code in spec["halt_files"]:
            state, err = probe(rel)
            if state == "unknown":
                errors.append(f"{code}:{err or 'UNKNOWN'}")
            elif state == "active":
                sources.append(code)
        if gh_state == "unknown":
            errors.append(f"GLOBAL_HALT:{gh_err or 'UNKNOWN'}")
        elif gh_state == "active":
            sources.append("GLOBAL")
        if errors:
            halt_state = "unknown"
        elif "GLOBAL" in sources:
            halt_state = "global_halt"
        else:
            halt_state = "halted" if sources else "clear"

        docs: List[dict] = []
        status_corrupt = False
        for status_name in spec["status_files"]:
            kind, doc, _err = _read_json_strict(sdir / status_name)
            if kind == "ok" and doc is not None:
                docs.append(doc)
            elif kind == "corrupt":
                status_corrupt = True
        arm_state, arm_sources = _arm_eval(spec, sup_kind, sup_bots, docs, status_corrupt)
        felix_state = None
        if spec["id"] == "mev_bot":                       # the v2.5 Felix keeper's own trip file (it never stops the arb keeper)
            felix = probe("mev_bot/felix_HALT")[0]
            felix_state = {"active": "halted", "absent": "clear"}.get(felix, "unknown")
        rows.append({
            "id": spec["id"],
            "fleet_bot": spec["fleet_bot"],
            "halt_state": halt_state,
            "halt_sources": sources,
            "halt_errors": errors,
            "arm_state": arm_state,
            "armed": arm_state == "armed",
            "arm_sources": arm_sources,
            **_gas_eval(spec, docs, status_corrupt, arm_state == "armed", now),
            "signer_lock_active": spec["id"] in active_lock_ids,
            **_journal_eval(spec, sdir, now),
            "open_positions": _open_positions(sdir, spec["positions_file"]),
            "bid_ledger_entries": _bid_ledger_entries(sdir, spec["bid_ledger"]),
            "felix_halt_state": felix_state,
        })
    return rows, locks, (gh_state, gh_err)


def _stage1_gas_floors() -> Dict[str, Dict[str, Any]]:
    return {asset: {"decimals": dec, "floor": floor} for asset, (dec, floor) in STAGE1_GAS_FLOOR_SPECS.items()}


def stage1_runtime(root: Path, now: Optional[Any] = None) -> Dict[str, Any]:
    """Wave 59 Stage 1 runtime for the 14 live-fleet sleeves: read-only, viewer-safe, never raises (fails closed instead).

    Per sleeve: halt_state (clear | halted | global_halt | unknown) from the HALT files its own code obeys, arm_state (armed |
    disarmed | unreported | unknown), the gas float against the fleet supervisor's floor in exact Decimal (ok | breached | stale
    | unreported), whether it holds a signer lock, and its unreconciled pre-send journal count. Plus every signer lock under
    state/paper (chain, masked key, liveness, age) and fleet-level counts in `summary`.
    """
    now_ts = _utc_ts(now) if now is not None else None
    if now_ts is None:
        now_ts = pd.Timestamp.now(tz="UTC").tz_localize(None)
    paper_root = Path(root) / "state" / "paper"
    try:
        rows, locks, (gh_state, _gh_err) = _stage1_sleeve_rows(paper_root, now_ts)
    except Exception:          # an additive telemetry block must never take the kill-status snapshot down
        return {
            "schema": STAGE1_RUNTIME_SCHEMA,
            "as_of_utc": _iso_utc(now_ts),
            "available": False,
            "viewer_safe": True,
            "error": "STAGE1_RUNTIME_ERROR",
            "fail_closed_unknown": True,
            "global_halt_active": None,
            "global_halt_unknown": None,
            "gas_floors": _stage1_gas_floors(),
            "gas_max_observation_age_s": GAS_OBSERVATION_MAX_AGE_S,
            "sleeves": [],
            "signer_locks": {"count": 0, "held": 0, "stale": 0, "unverified": 0, "corrupt": 0, "unattributed": 0,
                             "truncated": False, "scan_ok": False, "locks": []},
            "summary": {
                "total_sleeves": len(STAGE1_RUNTIME_SPECS), "halted_count": None, "unknown_count": None, "armed_count": None,
                "arm_unknown_count": None, "gas": None, "pending_journal_total": None, "pending_journal_corrupt": None,
                "signer_locks_total": None, "signer_locks_active": None, "signer_locks_stale": None,
                "signer_locks_corrupt": None, "fail_closed_unknown": True,
            },
        }
    unknown = sum(1 for r in rows if r["halt_state"] == "unknown")
    arm_unknown = sum(1 for r in rows if r["arm_state"] == "unknown")
    fail_closed = bool(unknown or arm_unknown)
    return {
        "schema": STAGE1_RUNTIME_SCHEMA,
        "as_of_utc": _iso_utc(now_ts),
        "available": True,
        "viewer_safe": True,
        "fail_closed_unknown": fail_closed,
        "global_halt_active": gh_state == "active",
        "global_halt_unknown": gh_state == "unknown",
        "gas_floors": _stage1_gas_floors(),
        "gas_max_observation_age_s": GAS_OBSERVATION_MAX_AGE_S,
        "sleeves": rows,
        "signer_locks": locks,
        "summary": {
            "total_sleeves": len(rows),
            "halted_count": sum(1 for r in rows if r["halt_state"] in ("halted", "global_halt")),
            "unknown_count": unknown,
            "armed_count": sum(1 for r in rows if r["armed"]),
            "arm_unknown_count": arm_unknown,
            "gas": {k: sum(1 for r in rows if r["gas_status"] == k) for k in ("ok", "breached", "stale", "unreported")},
            "pending_journal_total": sum(r["pending_journal_count"] for r in rows),
            "pending_journal_corrupt": sum(r["pending_journal_corrupt"] for r in rows),
            "signer_locks_total": locks["count"],
            "signer_locks_active": locks["held"] + locks["unverified"],
            "signer_locks_stale": locks["stale"],
            "signer_locks_corrupt": locks["corrupt"],
            "fail_closed_unknown": fail_closed,
        },
    }


def _unified_summary(now: pd.Timestamp, mn: dict, tn: dict, ce: dict, zc: dict, s1: Optional[dict] = None) -> dict:
    unknown_targets: List[str] = []
    if mn.get("fail_closed_unknown"):
        unknown_targets.append("mainnet:GLOBAL_HALT")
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

    subsystems: Dict[str, Any] = {
        "mainnet": {"severity": mn["severity"], "armed": mn["armed"], "halt_active": mn["halt"]["active"], "flatten_active": mn["flatten"]["active"]},
        "testnet": {"loop_alive": tn["loop_alive"], "halt_active": tn["halt"]["active"], "flatten_active": tn["flatten"]["active"]},
        "carry_exec": {"severity": ce["severity"], "state": ce["state"], "armed": ce["armed"], "halt_active": ce["halt_active"], "flatten_active": ce["flatten_active"]},
        "zero_cap_bots": {"severity": zc["severity"], "total": zc["total"], "halted": zc["halted_count"], "unknown": zc["unknown_count"], "global_halt_active": zc["global_halt_active"]},
    }
    if s1 is not None:      # Wave 59: compact Stage 1 counts (display only; the unified severity is unchanged)
        s1_sum = s1.get("summary") if isinstance(s1.get("summary"), dict) else {}
        s1_gas = s1_sum.get("gas") if isinstance(s1_sum.get("gas"), dict) else {}
        subsystems["stage1_runtime"] = {
            "available": bool(s1.get("available")),
            "total": s1_sum.get("total_sleeves"),
            "halted": s1_sum.get("halted_count"),
            "unknown": s1_sum.get("unknown_count"),
            "armed": s1_sum.get("armed_count"),
            "gas_breached": s1_gas.get("breached"),
            "pending_journals": s1_sum.get("pending_journal_total"),
            "signer_locks_stale": s1_sum.get("signer_locks_stale"),
            "fail_closed_unknown": bool(s1.get("fail_closed_unknown")),
        }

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
        "subsystems": subsystems,
    }


def snapshot(root: Path, now: Optional[pd.Timestamp] = None) -> Dict[str, Any]:
    """Read-only unified kill-path status snapshot for the Control Center, Telegram bridge, and hl_status (Audit A9)."""
    now_ts = _utc_ts(now) if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    root_p = Path(root)
    mn = _mainnet_block(root_p, now_ts)
    tn = _testnet_block(root_p, now_ts)
    ce = _carry_exec_block(root_p, now_ts)
    zc = _zero_cap_bots_block(root_p, now_ts)
    s1 = stage1_runtime(root_p, now=now_ts)
    return {
        "at": now_ts.isoformat(timespec="seconds"),
        "as_of_utc": _iso_utc(now_ts),
        "mainnet": mn,
        "testnet": tn,
        "carry_exec": ce,
        "zero_cap_bots": zc,
        "stage1_runtime": s1,
        "unified": _unified_summary(now_ts, mn, tn, ce, zc, s1),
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
