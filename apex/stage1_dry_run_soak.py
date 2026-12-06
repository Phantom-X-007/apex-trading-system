"""Stage 1 zero-collateral fleet: 24h DISARMED dry-run soak orchestrator, monitor and verdict (Wave 61 A5).

Pure Lane A, paper / shadow only. This module never signs, never holds a key, never talks to a venue and never
arms anything. It drives the existing Lane B supervisor (``deploy/fleet_supervisor.mjs --run``), which already forces
every child ``*_ARMED`` key to ``"0"``, and it only READS what the supervisor and the 14 sleeves write under
``state/paper/``.

Plans (one supervisor instance per host; the supervisor refuses the sealed v2.5 ``mev_bot`` and ``mev_bot_v3`` in the
same instance, so the 14 sleeves need two Tokyo windows or one window per arming path):

    tokyo-v25   supervisor profile ``tokyo``     9 sleeves  (sealed v2.5 mev_bot + 8 shared Tokyo sleeves)
    tokyo-v3    supervisor profile ``tokyo-v3`` 11 sleeves  (mev_bot_v3, mev_bot_felix_v3, mev_bot_atom + the same 8)
    eu-solana   supervisor profile ``solana``    2 sleeves  (sol_jito_bot, meme_jito_bot)

Subcommands::

    python -m apex.stage1_dry_run_soak preflight --plan tokyo-v3 [--root DIR] [--require-build] [--json]
    python -m apex.stage1_dry_run_soak run --plan tokyo-v3 [--duration-s 86400] [--interval-s 30] [--attach]
                                           [--run-dir DIR | --resume DIR] [--require-build] [--fake-fleet]
    python -m apex.stage1_dry_run_soak evaluate RUN_DIR
    python -m apex.stage1_dry_run_soak merge REPORT.json [REPORT.json ...] [--out FILE]

Exit codes: 0 PASS / PASS_WITH_WARNINGS, 1 FAIL / INCOMPLETE, 2 refused (armed, halted, coverage, usage).

Full window (W65, audit R-004): a real or attach run is always judged against the full 24h ``Thresholds()``; a shorter
``--duration-s`` reads INCOMPLETE. Only ``--fake-fleet`` may scale, and its report says HARNESS_SELF_TEST_NOT_A_SOAK.
``merge`` never counts a window under 86 400 s. A sleeve whose own pre-send gate accepted 0 plans while it had candidates
FAILS (R-117); zero opportunities and negative simulated net profit are WARNs, never a clean PASS.

DISARMED contract (any breach refuses the run before anything starts, or aborts it mid-soak):
  * no environment variable named ``*_ARMED`` / ``*_ALLOW_LIVE`` / ``*_OPT_IN`` (this covers ``*_TRANSPORT_ARMED`` and
    ``APEX_MT5_ALLOW_LIVE``), nor one of the explicitly listed arming gates that the pattern misses (``ARM_ENV_EXPLICIT``:
    ``APEX_O4_ALERT_WRITER_ARM``, ``APEX_LIVE_CONFIRM``, ...), may hold anything but ``""`` or ``"0"``, and
    ``APEX_MAINNET_MODE`` may not hold a ``LIVE*`` value (W62 D3). Code-level opt-ins (``allow_any_call=True`` style
    arguments) are not environment and are out of this check's reach;
  * no ``ARMED`` / ``*_ARMED`` latch file anywhere under ``state/`` (``state/mainnet/ARMED``, ``state/carry/ARMED``, ...);
  * the supervisor plan and every status sample must report ``fleet_live_armed`` false and every bot's
    ``live_armed_effective`` ``"0"``; a sleeve status reporting ``liveArmed: true`` is a breach too.
  The child environment handed to the supervisor additionally has every arming key forced to ``"0"``, the mode
  variables (``APEX_MAINNET_MODE``) removed, every
  secret-named variable (keys, mnemonics, keypairs, tokens, passwords) removed, and ``APEX_FLEET_ONLY`` /
  ``APEX_FLEET_PROFILE`` removed so the explicit ``--profile`` decides the sleeve set.

State root (W62 D3): the soak reads and the fleet writes ``--state-root`` (default ``state/soak/stage1/paper_state``),
never the checkout's real ``state/paper``, so a breaker or HALT latched during a soak cannot carry into go-live. The real
``state/paper`` is accepted only when it holds a ``SOAK_ROOT`` marker (a checkout used for soaking only). The real
supervisor takes a state root only once it offers ``--state-root`` (Lane B proposal, docs/pending/W62_OPS_LANE_B_FOLLOWUPS.md);
until then a non-attach real run refuses, and the mev_bot family (whose sealed code fixes ``<root>/state/paper/<id>``) can
only soak from a ``SOAK_ROOT`` checkout. Preflight also reads the host lease (``fleet_owner.json``, #577) and refuses a lease
held by another host id, which the supervisor would otherwise exit 2 on mid-soak.

Durability: every sample is one fsync'd JSONL line in ``<run_dir>/samples.jsonl`` (crash of this process loses at most
one tick; ``--resume`` continues the same run). Reports are written atomically (temp file + fsync + replace).
Clock: one clock only, this host's wall clock in ms (``clock: "pc_ms"``), the same clock the supervisor stamps.
Every string that reaches a sample or report passes ``apex.mev_ops_telemetry.redact_telemetry_str``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from apex.mev_ops_telemetry import compute_decimal_percentile, redact_telemetry_str

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"

SAMPLE_SCHEMA = "apex.stage1_dry_run_soak.sample.v1"
REPORT_SCHEMA = "apex.stage1_dry_run_soak.report.v1"
PREFLIGHT_SCHEMA = "apex.stage1_dry_run_soak.preflight.v1"
MATRIX_SCHEMA = "apex.stage1_dry_run_soak.matrix.v1"
PROFIT_GATE_SCHEMA = "apex.stage1_dry_run_soak.profit_gate.v1"
SOAK_METRICS_SCHEMA = "apex.soak_metrics.v1"  # per-bot block (W61 B10 #534), see docs/pending/W61_STAGE1_SOAK_LANE_B_GAPS.md
# Every soakMetrics schema this reader understands. v2 is accepted ahead of time: the cumulative fields read here are the
# same in both, so a Lane B bump never silently drops a sleeve back to snapshot metrics.
SOAK_METRICS_SCHEMAS: Tuple[str, ...] = ("apex.soak_metrics.v1", "apex.soak_metrics.v2")
VERSION = "w67.1"

# EARN-1 profit gate & anti-starvation constants (W67 Pure Lane A)
PROFIT_GATE_PASS = "PROFIT_GATE_PASS"
PROFIT_GATE_FAIL = "PROFIT_GATE_FAIL"
PROFIT_GATE_STARVED = "PROFIT_GATE_STARVED"
OPPORTUNITY_STARVED = "OPPORTUNITY_STARVED"

OUTCOME_WIN_FIRST = "WIN_FIRST"
OUTCOME_WIN_ON_BID = "WIN_ON_BID"
OUTCOME_LOST_TAKEN_BEFORE_SEEN = "LOST_TAKEN_BEFORE_WE_SAW_IT"
OUTCOME_LOST_TOO_SLOW = "LOST_TOO_SLOW"
OUTCOME_LOST_ON_BID = "LOST_ON_BID"
OUTCOME_SKIPPED_GAS_CAP = "SKIPPED_GAS_CAP"
OUTCOME_UNPROFITABLE = "UNPROFITABLE"
OUTCOME_NOT_TAKEN_IN_HORIZON = "NOT_TAKEN_IN_HORIZON"

# SPEED-8 active engine labels (reported truthfully in soak samples & reports)
ACTIVE_ENGINE_NATIVE = "native_rust_napi"
ACTIVE_ENGINE_JS_TWIN = "js_twin"

# meme_jito_bot main-loop heartbeat (W61 B10): the loop refreshes `heartbeat_ms` (= its last iteration, PC ms) in
# keeper_status.json every MEME_HEARTBEAT_CADENCE_S. Liveness is judged HERE, on this host's clock, as
# now - heartbeat_ms <= 3 x cadence; a persisted `loop.alive` flag (always true when written) is never read.
MEME_HEARTBEAT_CADENCE_S = 15
LOOP_HEARTBEAT_MAX_AGE_S = 3 * MEME_HEARTBEAT_CADENCE_S
LOOP_HEARTBEAT_SKEW_MS = 5_000  # a stamp up to 5 s in the future (same-host clock jitter) still counts
SIM_PROFIT_UPPER_BOUND_NOTE = (
    "Simulated net profit is an UPPER BOUND, never realised PnL: it is the bot's own per-cycle simulation summed or "
    "peaked over the window (a setup visible for N cycles counts N times), with no competition, inclusion, fill or "
    "latency loss modelled.")

EXIT_OK, EXIT_FAILED, EXIT_REFUSED = 0, 1, 2

PASS, WARN, FAIL, NA = "PASS", "WARN", "FAIL", "N/A"
V_PASS, V_WARN, V_FAIL, V_INCOMPLETE, V_NOT_SOAKED = "PASS", "PASS_WITH_WARNINGS", "FAIL", "INCOMPLETE", "NOT_SOAKED"

SUPERVISOR_ENTRY = "deploy/fleet_supervisor.mjs"
SUPERVISOR_STATUS = "state/paper/fleet_supervisor_status.json"
GLOBAL_HALT = "state/paper/GLOBAL_HALT"
MAX_STATUS_BYTES = 2 * 1024 * 1024


# --------------------------------------------------------------------------------------------------- sleeve catalog
@dataclass(frozen=True)
class Sleeve:
    """One Stage 1 sleeve exactly as ``deploy/fleet_supervisor.mjs`` runs it."""

    id: str  # supervisor id
    doc_name: str  # name in docs/APEX_WAVE59_FULL_APP_STATUS.md section 1.2
    state_dir: str  # under state/paper/
    status_file: str
    arm_keys: Tuple[str, ...]
    gas_asset: str
    host: str  # tokyo | eu
    lane: str  # A | B
    latency_p95_ceiling_ms: int
    heartbeat: bool = True  # False: status rewritten only on change (meme_jito_bot) -> no freshness gate
    idle_ok: bool = False  # True: IDLE_DISARMED counts as up (mev_bot_atom exits 0 when disarmed)
    loop_heartbeat_max_age_s: Optional[int] = None  # set: gate liveness on now - status heartbeat_ms (meme_jito_bot)
    opp_paths: Tuple[str, ...] = ()
    profit_usd_paths: Tuple[str, ...] = ()
    error_paths: Tuple[str, ...] = ()


_SHARED_ERR = ("rpcError", "scanner.error", "l1BlockError", "error", "lastError", "last_error")

SLEEVES: Tuple[Sleeve, ...] = (
    Sleeve("mev_bot", "mev_bot", "mev_bot", "keeper_status.json", ("APEX_MEV_LIVE_ARMED",), "HYPE", "tokyo", "B", 850,
           error_paths=_SHARED_ERR),
    Sleeve("mev_bot_v3", "mev_bot_v3", "mev_bot_v3", "keeper_status.json",
           ("APEX_MEV_V3_LIVE_ARMED", "APEX_MEV_LIVE_ARMED"), "HYPE", "tokyo", "B", 850, error_paths=_SHARED_ERR),
    Sleeve("mev_bot_felix_v3", "mev_bot_v3_felix", "mev_bot_v3", "felix_v3_keeper_status.json",
           ("APEX_FELIX_LIVE_ARMED", "APEX_MEV_V3_LIVE_ARMED"), "HYPE", "tokyo", "B", 850, error_paths=_SHARED_ERR),
    Sleeve("mev_bot_atom", "mev_bot_atom", "mev_bot_atom", "atom_status.json",
           ("APEX_ATOM_OEV_LIVE_ARMED", "APEX_MEV_V3_LIVE_ARMED"), "HYPE", "tokyo", "B", 1500, heartbeat=False,
           idle_ok=True, error_paths=_SHARED_ERR),
    Sleeve("sui_mev_bot", "sui_mev_bot", "sui_mev_bot", "keeper_status.json", ("SUI_MEV_LIVE_ARMED",), "SUI", "tokyo",
           "B", 1500, opp_paths=("profitable",), error_paths=_SHARED_ERR),
    Sleeve("keepers_evm", "keepers_evm", "keepers_evm", "keeper_status.json", ("KEEPER_LIVE_ARMED",), "ETH", "tokyo",
           "B", 3000, opp_paths=("keepers.curve_pegkeeper_v2.ready", "keepers.sky_bark_redo.ready",
                                 "keepers.avantis_base.ready"), error_paths=_SHARED_ERR),
    Sleeve("evm_hidden_edges_bot", "evm_hidden_edges_bot", "evm_hidden_edges_bot", "keeper_status.json",
           ("HIDDEN_EDGES_LIVE_ARMED",), "ETH", "tokyo", "B", 3000, error_paths=_SHARED_ERR),
    Sleeve("univ4_fluid_bot", "univ4_fluid_bot", "univ4_fluid_bot", "keeper_status.json", ("UNIV4_FLUID_LIVE_ARMED",),
           "ETH", "tokyo", "B", 3000,
           opp_paths=("engines.univ4.executableCount", "engines.fluid.executableCount",
                      "engines.redstoneOev.biddableCount"),
           profit_usd_paths=("engines.univ4.bestNetProfitUsd", "engines.fluid.bestNetProfitUsd",
                             "engines.redstoneOev.bestNetAfterBidUsd"), error_paths=_SHARED_ERR),
    Sleeve("oracle_rebase_bot", "oracle_rebase_bot", "oracle_rebase_bot", "keeper_status.json",
           ("ORACLE_REBASE_LIVE_ARMED",), "ETH", "tokyo", "B", 3000, error_paths=_SHARED_ERR),
    Sleeve("stablecoin_depeg_bot", "stablecoin_depeg_bot", "stablecoin_depeg_bot", "keeper_status.json",
           ("STABLE_DEPEG_LIVE_ARMED",), "ETH", "tokyo", "B", 3000, opp_paths=("scanner.summary.actionable",),
           profit_usd_paths=("scanner.summary.totalNetProfitUsd",), error_paths=_SHARED_ERR),
    Sleeve("sol_jito_bot", "sol_jito_bot", "sol_jito_bot", "keeper_status.json", ("SOL_JITO_LIVE_ARMED",), "SOL", "eu",
           "B", 1000,
           opp_paths=("engines.lendingLiquidations.executableCount", "engines.sanctumLstClmm.executableCount"),
           profit_usd_paths=("engines.lendingLiquidations.bestNetProfitUsd", "engines.sanctumLstClmm.bestNetProfitUsd"),
           error_paths=_SHARED_ERR),
    Sleeve("meme_jito_bot", "meme_jito_bot", "meme_jito_bot", "keeper_status.json", ("MEME_JITO_LIVE_ARMED",), "SOL",
           "eu", "B", 1000, heartbeat=False, loop_heartbeat_max_age_s=LOOP_HEARTBEAT_MAX_AGE_S,
           error_paths=_SHARED_ERR),
    Sleeve("pga_gas_optimizer", "pga_gas_optimizer", "pga_gas_optimizer", "fee_advisory.json", ("PGA_LIVE_ARMED",),
           "HYPE", "tokyo", "A", 2000, error_paths=_SHARED_ERR),
    Sleeve("hypercore_evm_arb", "hypercore_evm_arb", "hypercore_evm_arb", "keeper_status.json",
           ("HYPERCORE_ARB_LIVE_ARMED",), "HYPE", "tokyo", "A", 2000, opp_paths=("scanner.summary.track1Actionable",),
           error_paths=_SHARED_ERR),
)
SLEEVE_BY_ID: Dict[str, Sleeve] = {s.id: s for s in SLEEVES}

_SHARED_TOKYO = ("sui_mev_bot", "keepers_evm", "evm_hidden_edges_bot", "univ4_fluid_bot", "oracle_rebase_bot",
                 "pga_gas_optimizer", "stablecoin_depeg_bot", "hypercore_evm_arb")
PLANS: Dict[str, Dict[str, Any]] = {
    "tokyo-v25": {"profile": "tokyo", "host": "tokyo", "sleeves": ("mev_bot",) + _SHARED_TOKYO},
    "tokyo-v3": {"profile": "tokyo-v3", "host": "tokyo",
                 "sleeves": ("mev_bot_v3", "mev_bot_felix_v3", "mev_bot_atom") + _SHARED_TOKYO},
    "eu-solana": {"profile": "solana", "host": "eu", "sleeves": ("sol_jito_bot", "meme_jito_bot")},
}
# The two arming paths of Stage 1 (the owner arms one Tokyo mev path, never both on one key).
ARMING_PATHS: Dict[str, Tuple[str, ...]] = {
    "v25_path": PLANS["tokyo-v25"]["sleeves"] + PLANS["eu-solana"]["sleeves"],
    "v3_path": PLANS["tokyo-v3"]["sleeves"] + PLANS["eu-solana"]["sleeves"],
}
assert len(SLEEVES) == 14 and len({s for p in PLANS.values() for s in p["sleeves"]}) == 14


# --------------------------------------------------------------------------------------------------- thresholds
@dataclass(frozen=True)
class Thresholds:
    """Explicit per-sleeve pass/fail thresholds. Ratios are fractions of samples."""

    min_duration_s: int = 86_400  # 24h window
    min_uptime_ratio: Decimal = Decimal("0.98")  # supervisor cumulative_uptime_ms delta / window, else RUNNING samples
    min_fresh_ratio: Decimal = Decimal("0.98")  # sleeve status heartbeat within status_stale_s
    status_stale_s: int = 180
    max_restarts_per_24h: int = 6  # supervisor restarts_total delta (else failures); scaled to the window, min 1
    rpc_error_pass_ratio: Decimal = Decimal("0.01")  # <= PASS
    rpc_error_warn_ratio: Decimal = Decimal("0.05")  # <= WARN, above FAIL
    latency_warn_factor: Decimal = Decimal("1.5")  # p95 <= ceiling PASS, <= ceiling*factor WARN, else FAIL
    min_status_updates_per_hour: int = 4  # distinct status contents (heartbeat sleeves only)
    min_supervisor_fresh_ratio: Decimal = Decimal("0.98")
    supervisor_stale_s: int = 60
    min_monitor_coverage: Decimal = Decimal("0.95")  # samples * interval / window, WARN below
    min_free_disk_bytes: int = 1 << 30

    def scaled(self, duration_s: int) -> "Thresholds":
        """Harness self-test only (--fake-fleet): a real run is always judged against the full 24h window."""
        return replace(self, min_duration_s=int(duration_s))

    def as_dict(self) -> Dict[str, Any]:
        return {k: (str(v) if isinstance(v, Decimal) else v) for k, v in asdict(self).items()}


# W65 (audit R-004 / FLEET-1 / ALARM-5): the one window that counts as a soak. Shorter real runs read INCOMPLETE, a fake
# fleet may scale but its report is labelled HARNESS_SELF_TEST_NOT_A_SOAK, and merge never counts either as soaked.
SOAK_MIN_DURATION_S = 86_400
EVIDENCE_SOAK, EVIDENCE_SHORT, EVIDENCE_SELF_TEST = ("FULL_24H_WINDOW", "SHORT_WINDOW_NOT_A_SOAK",
                                                     "HARNESS_SELF_TEST_NOT_A_SOAK")


# --------------------------------------------------------------------------------------------------- small helpers
def _now_ms() -> int:
    return int(time.time() * 1000)


def _iso(ms: Optional[int]) -> Optional[str]:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _red(value: Any, limit: int = 160) -> Optional[str]:
    if value is None:
        return None
    try:
        text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
    except (TypeError, ValueError):
        text = str(value)
    return redact_telemetry_str(text)[:limit]


def _dec(value: Any) -> Optional[Decimal]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        d = Decimal(str(value)) if not isinstance(value, Decimal) else value
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def _dget(obj: Any, dotted: str) -> Any:
    cur = obj
    for part in dotted.split("."):
        if not isinstance(cur, Mapping) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _int_or_none(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _truthy_armed(value: Any) -> bool:
    return value is True or value == 1 or (isinstance(value, str) and value.strip() not in ("", "0", "false", "False"))


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def append_durable(path: Path, obj: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(obj, sort_keys=True, separators=(",", ":")) + "\n"
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def read_json_file(path: Path, max_bytes: int = MAX_STATUS_BYTES) -> Tuple[Optional[Any], str, Optional[float]]:
    """(obj, state, mtime): state OK | MISSING | TOO_LARGE | CORRUPT | UNREADABLE. Never raises."""
    try:
        st = path.stat()
    except FileNotFoundError:
        return None, "MISSING", None
    except OSError:
        return None, "UNREADABLE", None
    if st.st_size > max_bytes:
        return None, "TOO_LARGE", st.st_mtime
    try:
        raw = path.read_bytes()
        obj = json.loads(raw.decode("utf-8"), parse_constant=lambda c: None)
    except (OSError, UnicodeDecodeError, ValueError):
        return None, "CORRUPT", st.st_mtime
    return obj, "OK", st.st_mtime


# --------------------------------------------------------------------------------------------------- DISARMED checks
ARM_ENV_RE = re.compile(r"(?:^|_)(?:ARMED|ALLOW_LIVE|OPT_IN)$")
# Arming gates the pattern above misses (W62 D3 audit). Each is read by live-capable code as "anything set means go":
#   APEX_O4_ALERT_WRITER_ARM (apex/liq_desk/o4_alert_writer.py), APEX_LIVE_CONFIRM (apex/cli.py `apex live`).
# APEX_MT5_ALLOW_LIVE, APEX_CCXT_ALLOW_LIVE and every *_TRANSPORT_ARMED already match the pattern; they are listed so a
# future pattern edit cannot drop them silently.
ARM_ENV_EXPLICIT: Tuple[str, ...] = ("APEX_O4_ALERT_WRITER_ARM", "APEX_LIVE_CONFIRM", "APEX_MT5_ALLOW_LIVE",
                                     "APEX_CCXT_ALLOW_LIVE", "APEX_POLYMARKET_TRANSPORT_ARMED",
                                     "APEX_KALSHI_TRANSPORT_ARMED", "APEX_DERIBIT_TRANSPORT_ARMED")
# Mode variables: refused when the value selects a live mode, always removed from the child environment.
ARM_ENV_MODES: Tuple[str, ...] = ("APEX_MAINNET_MODE",)


def is_arming_name(name: str) -> bool:
    ku = name.upper()
    return bool(ARM_ENV_RE.search(ku)) or ku in ARM_ENV_EXPLICIT


def _live_mode_value(value: Any) -> bool:
    return str(value).strip().upper().startswith("LIVE")
SECRET_ENV_RE = re.compile(
    r"(PRIVATE_?KEY|SECRET|MNEMONIC|SEED_?PHRASE|KEYPAIR|PASSWORD|PASSPHRASE|API_?KEY|AUTH_?TOKEN|BOT_TOKEN|"
    r"_TOKEN$|SIGNER_KEY|DEPLOYER_KEY|OPERATOR_KEY|SOLVER_KEY|^TELEGRAM_)", re.IGNORECASE)
STRIP_SELECTION_ENV = ("APEX_FLEET_ONLY", "APEX_FLEET_PROFILE")
# Variables that name a key FILE (SUI_KEY_FILE, SOL_KEYPAIR_PATH, ...). The soak needs no key: such a variable must be
# unset or name a path that does not exist. Checked by name and existence only; the file is never opened or printed.
KEY_FILE_ENV_RE = re.compile(r"(?:KEY_?FILE|KEYPAIR_?(?:PATH|FILE)|KEY_?PATH|KEYSTORE(?:_?(?:PATH|FILE))?)$",
                             re.IGNORECASE)
# Go-live state of a checkout: a soak never writes its run folder (or, outside a SOAK_ROOT checkout, its state) there.
GO_LIVE_STATE_DIRS = ("state/paper", "state/mainnet", "state/testnet")


def key_file_env_present(env: Mapping[str, str]) -> List[str]:
    """Names (never values) of key-file variables whose path exists. Existence only; an unreadable path counts."""
    out = []
    for k, v in env.items():
        val = str(v).strip()
        if not val or not KEY_FILE_ENV_RE.search(k):
            continue
        try:
            exists = os.path.lexists(os.path.expanduser(val))
        except (OSError, ValueError):
            exists = True  # fail closed
        if exists:
            out.append(k)
    return sorted(out)


def run_dir_problems(root: Path, run_dir: Path) -> List[str]:
    """Refusals for a run folder inside the checkout's go-live state (N-005)."""
    return [f"RUN_DIR_IN_GO_LIVE_STATE:{d}" for d in GO_LIVE_STATE_DIRS if _same_or_inside(Path(run_dir), root / d)]


def env_arming_violations(env: Mapping[str, str]) -> List[str]:
    """Names (never values) of arming variables that are anything but empty or "0", and of mode variables set to LIVE*."""
    out = [k for k, v in env.items() if is_arming_name(k) and str(v).strip() not in ("", "0")]
    out += [k for k, v in env.items() if k.upper() in ARM_ENV_MODES and _live_mode_value(v)]
    return sorted(set(out))


def armed_latch_files(root: Path, max_depth: int = 5) -> List[str]:
    """Repository-relative paths of ARMED / *_ARMED latch files under state/ (depth-limited, symlinks not followed)."""
    base = root / "state"
    found: List[str] = []
    if not base.is_dir():
        return found
    base_depth = len(base.parts)
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        if len(Path(dirpath).parts) - base_depth >= max_depth:
            dirnames[:] = []
        dirnames[:] = [d for d in dirnames if d not in ("soak", "node_modules", ".git")]
        for name in filenames:
            upper = name.upper()
            if upper == "ARMED" or upper.endswith("_ARMED") or upper in ("ARMED.JSON", "ARMED.FLAG"):
                found.append(Path(dirpath, name).relative_to(root).as_posix())
    return sorted(found)


def armed_latch_files_at(root: Path, state_root: Path, max_depth: int = 5) -> List[str]:
    """armed_latch_files(root) plus a scan of the soak state root itself (which, under state/soak, the walk above skips)."""
    found = set(armed_latch_files(root, max_depth))
    if state_root.is_dir():
        base_depth = len(state_root.parts)
        for dirpath, dirnames, filenames in os.walk(state_root, followlinks=False):
            if len(Path(dirpath).parts) - base_depth >= max_depth:
                dirnames[:] = []
            dirnames[:] = [d for d in dirnames if d not in ("node_modules", ".git")]
            for name in filenames:
                upper = name.upper()
                if upper == "ARMED" or upper.endswith("_ARMED") or upper in ("ARMED.JSON", "ARMED.FLAG"):
                    p = Path(dirpath, name)
                    try:
                        found.add(p.relative_to(root).as_posix())
                    except ValueError:
                        found.add(p.as_posix())
    return sorted(found)


# --------------------------------------------------------------------------------------------------- state root + lease
SOAK_ROOT_MARKER = "SOAK_ROOT"   # in <root>/state/paper: this checkout's paper state is for soaking only
FLEET_OWNER_FILE = "fleet_owner.json"
FLEET_LEASE_MAX_BYTES = 4096
# Mirrors deploy/fleet_supervisor.mjs fleetHostId(): APEX_FLEET_HOST_ID, else the hostname; generic names are refused.
FLEET_HOST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
GENERIC_HOST_IDS = ("localhost", "localhost.localdomain", "localhost6", "ubuntu", "debian", "apex-server")
# Sleeves whose own (sealed) code writes <root>/state/paper/<dir>: the supervisor refuses any other state dir for them.
FIXED_STATE_DIR_SLEEVES = ("mev_bot", "mev_bot_v3", "mev_bot_felix_v3", "mev_bot_atom")


def default_state_root(root: Path) -> Path:
    return root / "state" / "soak" / "stage1" / "paper_state"


def live_paper_root(root: Path) -> Path:
    return root / "state" / "paper"


def _same_or_inside(path: Path, base: Path) -> bool:
    try:
        path.resolve().relative_to(base.resolve())
        return True
    except ValueError:
        return False


def supervisor_supports_state_root(root: Path) -> bool:
    """Read-only: does this checkout's supervisor take --state-root? (Lane B proposal; absent as of W62.)"""
    try:
        return '"--state-root"' in (root / SUPERVISOR_ENTRY).read_text(encoding="utf-8")
    except OSError:
        return False


def fleet_host_id(env: Mapping[str, str]) -> Tuple[Optional[str], Optional[str]]:
    """(host id, problem) exactly as the supervisor derives and refuses it. Never reads a secret."""
    import socket
    raw = str(env.get("APEX_FLEET_HOST_ID") or "").strip() or socket.gethostname().strip()
    if not raw:
        return None, "the fleet host id is empty: set APEX_FLEET_HOST_ID to this host's unique name"
    if not FLEET_HOST_ID_RE.match(raw):
        return None, "APEX_FLEET_HOST_ID / hostname does not match " + FLEET_HOST_ID_RE.pattern
    if raw.lower() in GENERIC_HOST_IDS:
        return None, f"the fleet host id {raw!r} is a generic default: set APEX_FLEET_HOST_ID to this host's unique name"
    return raw, None


def lease_check(paper: Path, env: Mapping[str, str]) -> Tuple[str, str, Optional[str]]:
    """(status, detail, refusal) for <paper>/fleet_owner.json against this host's fleet id. The supervisor exits 2 on a
    lease held by another host id or an unreadable lease; this finds it before anything starts."""
    host, problem = fleet_host_id(env)
    if problem:
        return FAIL, problem, "FLEET_HOST_ID_INVALID"
    f = paper / FLEET_OWNER_FILE
    try:
        st = f.lstat()
    except FileNotFoundError:
        return PASS, f"no host lease yet in {f.name}; this host ({host}) takes it", None
    except OSError as exc:
        return FAIL, f"host lease unreadable ({type(exc).__name__})", "FLEET_LEASE_UNREADABLE"
    import stat as _stat
    if not _stat.S_ISREG(st.st_mode) or st.st_size > FLEET_LEASE_MAX_BYTES:
        return FAIL, "host lease has an invalid file type or size; the owner must inspect and delete it", "FLEET_LEASE_UNREADABLE"
    try:
        lease = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        lease = None
    if not isinstance(lease, Mapping) or not isinstance(lease.get("host_id"), str):
        return FAIL, "host lease is unreadable; the owner must inspect and delete it", "FLEET_LEASE_UNREADABLE"
    held = lease["host_id"][:128]
    if held != host:
        return (FAIL, f"state root leased to fleet host {_red(held, 128)!r}, this host is {host!r}: the supervisor would "
                      f"exit 2 (SUPERVISOR_EXITED:2). If that host is retired, the owner deletes {f.name} there",
                "FLEET_HOST_LEASE_MISMATCH")
    return PASS, f"host lease held by this host ({host})", None


def state_root_problems(root: Path, state_root: Path, plan: str, supervisor: str,
                        supports_flag: Optional[bool] = None) -> List[str]:
    """Refusals for where the soak's fleet state would live. supervisor: real | attach | fake. A fake fleet starts no bot
    and its root is an isolated folder under the run dir (CLI), so nothing it writes can reach go-live."""
    if supervisor == "fake":
        return []
    if any(_same_or_inside(state_root, root / d) for d in GO_LIVE_STATE_DIRS[1:]):
        return ["STATE_ROOT_IS_GO_LIVE_STATE"]       # state/mainnet, state/testnet: never, SOAK_ROOT or not
    live = live_paper_root(root)
    if _same_or_inside(state_root, live):
        if not (live / SOAK_ROOT_MARKER).is_file():
            return ["STATE_ROOT_IS_LIVE_PAPER_STATE"]
        return []                                   # a checkout declared soak-only: its state/paper is the soak's own
    if supervisor != "real":
        return []
    out: List[str] = []
    fixed = [sid for sid in PLANS[plan]["sleeves"] if sid in FIXED_STATE_DIR_SLEEVES]
    if fixed:
        out.append("STATE_ROOT_FIXED_DIR_SLEEVES:" + ",".join(fixed))
    if not (supervisor_supports_state_root(root) if supports_flag is None else supports_flag):
        out.append("STATE_ROOT_UNSUPPORTED_BY_SUPERVISOR")
    return out


def build_child_env(env: Mapping[str, str]) -> Tuple[Dict[str, str], Dict[str, List[str]]]:
    """Environment for the supervisor: arming forced to "0", secrets and sleeve-selection overrides removed."""
    child: Dict[str, str] = {}
    stripped_secrets: List[str] = []
    stripped_selection: List[str] = []
    stripped_modes: List[str] = []
    forced: List[str] = []
    for k, v in env.items():
        ku = k.upper()
        if ku in STRIP_SELECTION_ENV:
            stripped_selection.append(k)
            continue
        if ku in ARM_ENV_MODES:
            stripped_modes.append(k)
            continue
        if is_arming_name(ku):
            child[k] = "0"
            forced.append(k)
            continue
        if SECRET_ENV_RE.search(ku) or KEY_FILE_ENV_RE.search(ku):
            stripped_secrets.append(k)
            continue
        child[k] = v
    child["APEX_FLEET_LIVE_ARMED"] = "0"
    return child, {"secret_names_stripped": sorted(stripped_secrets),
                   "selection_vars_stripped": sorted(stripped_selection),
                   "mode_vars_stripped": sorted(stripped_modes),
                   "arming_vars_forced_zero": sorted(set(forced) | {"APEX_FLEET_LIVE_ARMED"})}


# --------------------------------------------------------------------------------------------------- preflight
def _check(name: str, status: str, detail: str, blocking: bool = False) -> Dict[str, Any]:
    return {"check": name, "status": status, "detail": _red(detail, 400), "blocking": bool(blocking and status == FAIL)}


def _node_major(node_bin: str) -> Optional[int]:
    exe = shutil.which(node_bin)
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=15, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.match(r"v(\d+)\.", out.strip())
    return int(m.group(1)) if m else None


NAPI_CANDIDATES = ("apex_napi.node", "apex_napi.linux-x64.node", "apex_napi.linux-arm64.node",
                   "target/release/apex_napi.node", "target/release/libapex_napi.so", "target/release/apex_napi.dll")


def build_checks(root: Path, plan: str, *, require_build: bool, node_major: Optional[int]) -> List[Dict[str, Any]]:
    sleeves = PLANS[plan]["sleeves"]
    out: List[Dict[str, Any]] = []
    if node_major is None:
        out.append(_check("node_runtime", FAIL, "node not found on PATH (Node 22 required)", True))
    elif node_major < 22:
        out.append(_check("node_runtime", FAIL, f"node major {node_major} < 22", True))
    else:
        out.append(_check("node_runtime", PASS, f"node major {node_major}"))
    out.append(_check("supervisor_entry", PASS if (root / SUPERVISOR_ENTRY).is_file() else FAIL,
                      SUPERVISOR_ENTRY, True))
    if any(s.startswith("mev_bot") for s in sleeves):
        has_ethers = (root / "mev_bot" / "node_modules" / "ethers" / "package.json").is_file()
        out.append(_check("mev_bot_node_modules", PASS if has_ethers else FAIL,
                          "mev_bot/node_modules/ethers present" if has_ethers else
                          "mev_bot/node_modules missing: npm --prefix mev_bot ci --omit=dev (or Docker fleet image); "
                          "the mev_bot sleeves cannot start without ethers", True))
        art = (root / "mev_bot" / "artifacts" / "ApexAtomicFlashExecutor.json").is_file()
        out.append(_check("mev_bot_artifact", PASS if art else (FAIL if require_build else WARN),
                          "compiled artifact present" if art else
                          "mev_bot/artifacts missing: npm --prefix mev_bot run compile && "
                          "node mev_bot/verify_launch_lock.mjs --require-artifact", require_build))
    napi = [c for c in NAPI_CANDIDATES if (root / "rust" / "apex-napi" / c).is_file()]
    if napi:
        out.append(_check("rust_apex_napi", PASS, f"native addon rust/apex-napi/{napi[0]}"))
    else:
        out.append(_check("rust_apex_napi", FAIL if require_build else WARN,
                          "no compiled addon (JS BigInt twins serve; native-only kernels fail closed): "
                          "cargo build --release --locked --manifest-path rust/apex-napi/Cargo.toml", require_build))
    return out


def preflight(root: Path, plan: str, env: Mapping[str, str], *, require_build: bool = False,
              node_major: Optional[int] = None, free_bytes: Optional[int] = None,
              thresholds: Thresholds = Thresholds(), build: bool = True, state_root: Optional[Path] = None,
              supervisor: Optional[str] = None, supports_state_root: Optional[bool] = None) -> Dict[str, Any]:
    """Read-only. Returns {refusals: [...], checks: [...], ok: bool}. Never prints a value of any env variable.
    state_root: where the fleet's paper state lives for this soak (None: the legacy <root>/state/paper).
    supervisor: real | attach | fake (None: fake when build is False, else real)."""
    if plan not in PLANS:
        raise ValueError(f"unknown plan {plan!r}; expected one of {sorted(PLANS)}")
    supervisor = supervisor or ("real" if build else "fake")
    paper = Path(state_root) if state_root is not None else live_paper_root(root)
    refusals: List[str] = []
    checks: List[Dict[str, Any]] = []
    armed_env = env_arming_violations(env)
    for name in armed_env:
        refusals.append(f"ENV_ARMED:{name}")
    checks.append(_check("env_disarmed", FAIL if armed_env else PASS,
                         f"{len(armed_env)} arming variable(s) not 0: {', '.join(armed_env)}" if armed_env
                         else "every *_ARMED / *_ALLOW_LIVE / *_OPT_IN / listed arming variable is unset or 0 and "
                              "no APEX_MAINNET_MODE is LIVE*", True))
    latches = armed_latch_files_at(root, paper)
    for rel in latches:
        refusals.append(f"ARMED_FILE:{rel}")
    checks.append(_check("armed_latch_files", FAIL if latches else PASS,
                         ("present: " + ", ".join(latches)) if latches else "no ARMED latch file under state/", True))
    sr_problems = state_root_problems(root, paper, plan, supervisor, supports_state_root)
    refusals.extend(sr_problems)
    checks.append(_check("state_root", FAIL if sr_problems else PASS,
                         (f"{paper}: " + ", ".join(sr_problems) + ". Use a dedicated --state-root (the default "
                          "state/soak/stage1/paper_state), or soak from a checkout whose state/paper holds "
                          f"{SOAK_ROOT_MARKER}; the real supervisor needs --state-root support (Lane B)")
                         if sr_problems else f"{paper} (dedicated to this soak)", True))
    if supervisor == "real":
        st, detail, refusal = lease_check(paper, env)
        if refusal:
            refusals.append(refusal)
        checks.append(_check("fleet_host_lease", st, detail, True))
        live = live_paper_root(root)
        if not _same_or_inside(paper, live) and (live / FLEET_OWNER_FILE).exists():
            st2, detail2, refusal2 = lease_check(live, env)
            checks.append(_check("fleet_host_lease_go_live", WARN if refusal2 else PASS,
                                 ("state/paper (go-live): " + detail2) if refusal2 else "state/paper lease is this host's"))
    if (paper / "GLOBAL_HALT").exists():
        refusals.append("GLOBAL_HALT_PRESENT")
        checks.append(_check("global_halt", FAIL, f"{paper / 'GLOBAL_HALT'} present: lift it before a soak", True))
    else:
        checks.append(_check("global_halt", PASS, "absent"))
    halted = [sid for sid in PLANS[plan]["sleeves"]
              if (paper / SLEEVE_BY_ID[sid].state_dir / "HALT").exists()]
    for sid in halted:
        refusals.append(f"SLEEVE_HALT:{sid}")
    checks.append(_check("sleeve_halt_files", FAIL if halted else PASS,
                         ("HALT present: " + ", ".join(halted)) if halted else "no sleeve HALT file", True))
    key_files = key_file_env_present(env)
    refusals.extend(f"KEY_FILE_PRESENT:{k}" for k in key_files)
    checks.append(_check("key_files_absent", FAIL if key_files else PASS,
                         (f"{len(key_files)} key-file variable(s) name an existing file (the soak needs no key; unset "
                          f"them): {', '.join(key_files)}") if key_files else
                         "no key-file variable names an existing file (checked by name and existence only)", True))
    secrets = sorted(k for k in env if SECRET_ENV_RE.search(k.upper()))
    checks.append(_check("secret_env", WARN if secrets else PASS,
                         (f"{len(secrets)} secret-named variable(s) in this shell will be withheld from the soak "
                          f"supervisor: {', '.join(secrets)}") if secrets else "no secret-named variable in this shell"))
    if free_bytes is None:
        try:
            free_bytes = shutil.disk_usage(root).free
        except OSError:
            free_bytes = 0
    disk_ok = free_bytes >= thresholds.min_free_disk_bytes
    if not disk_ok:
        refusals.append("DISK_LOW")
    checks.append(_check("free_disk", PASS if disk_ok else FAIL, f"{free_bytes // (1 << 20)} MiB free", True))
    if not build:  # --fake-fleet: the isolated fake root holds no checkout, so there is nothing to build
        checks.append(_check("build_checks", NA, "skipped: fake fleet (no supervisor or bot is started)"))
    elif node_major is None:
        node_major = _node_major("node")
    for c in (build_checks(root, plan, require_build=require_build, node_major=node_major) if build else []):
        checks.append(c)
        if c["blocking"]:
            refusals.append(f"BUILD:{c['check']}")
    return {"schema": PREFLIGHT_SCHEMA, "version": VERSION, "plan": plan, "profile": PLANS[plan]["profile"],
            "sleeves": list(PLANS[plan]["sleeves"]), "require_build": require_build, "state_root": str(paper),
            "supervisor": supervisor,
            "ok": not refusals, "refusals": sorted(set(refusals)), "checks": checks}


def plan_coverage(plan: str, supervisor_plan: Mapping[str, Any]) -> Dict[str, Any]:
    """Compare the supervisor's --dry-run-plan with the sleeves this soak plan must cover."""
    problems: List[str] = []
    if _truthy_armed(supervisor_plan.get("fleet_live_armed")):
        problems.append("SUPERVISOR_PLAN_FLEET_LIVE_ARMED")
    if (supervisor_plan.get("global_halt") or {}).get("present"):
        problems.append("SUPERVISOR_PLAN_GLOBAL_HALT")
    bots = {b.get("id"): b for b in supervisor_plan.get("bots") or [] if isinstance(b, Mapping)}
    covered, missing = [], []
    for sid in PLANS[plan]["sleeves"]:
        b = bots.get(sid)
        if b is None or not b.get("enabled") or not b.get("deployed"):
            reason = "absent" if b is None else ("not deployed" if not b.get("deployed") else "disabled")
            missing.append(f"{sid}:{reason}")
            continue
        if _truthy_armed(b.get("live_armed_effective")) or b.get("allow_live"):
            problems.append(f"SUPERVISOR_PLAN_ARMED:{sid}")
        covered.append(sid)
    for sid, b in bots.items():
        if sid not in PLANS[plan]["sleeves"] and b.get("enabled") and b.get("deployed"):
            problems.append(f"UNEXPECTED_SLEEVE:{sid}")
    return {"covered": covered, "missing": missing, "problems": sorted(problems),
            "ok": not missing and not problems}


# --------------------------------------------------------------------------------------------------- metric extraction
_GENERIC_OPP_KEYS = frozenset({"executableCount", "actionable", "track1Actionable", "profitable", "biddableCount",
                               "opportunitiesCount", "opportunityCount", "candidatesProfitable", "readyCount"})
_GENERIC_PROFIT_KEYS = re.compile(r"^(?:best|total|top)?NetProfitUsd$|^(?:best|total)NetAfterBidUsd$|"
                                  r"^(?:best|total|sim(?:ulated)?)_?net_?profit_?usd$", re.IGNORECASE)
_CUM_KEYS = ("cyclesTotal", "opportunitiesSeenTotal", "simulatedNetProfitUsdMicroTotal", "rpcCallsTotal",
             "rpcErrorsTotal", "errorsTotal")
_MONOTONE_CUM_KEYS = frozenset(_CUM_KEYS) - {"simulatedNetProfitUsdMicroTotal"}  # profit may legitimately go down
_EVALUATED_KEYS = frozenset({"evaluatedCount", "plannedCount"})
_ACCEPTED_KEYS = frozenset({"acceptedCount"})
_LATENCY_KEYS = ("latencyMs", "latency_ms", "scanLatencyMs", "scan_latency_ms", "lastScanMs", "cycleMs", "cycle_ms")
_HEARTBEAT_KEYS_MS = ("heartbeat_ms", "heartbeatMs", "updated_ms", "ts_ms", "timestampMs")
_HEARTBEAT_KEYS_ISO = ("asOfUtc", "updatedUtc")
_ACTIVE_ENGINE_BLOCKS = (
    "nativeHypercoreKernel",
    "nativePgaKernel",
    "nativeFleetKernel",
    "nativeKeeperKernels",
    "nativeSpeedKernels",
    "nativeKernel",
    "kernelStatus",
)


def _normalize_active_engine(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    low = s.lower()
    if low in ("native_rust_napi", "rust_napi", "native"):
        return ACTIVE_ENGINE_NATIVE
    if low in ("js_twin", "js"):
        return ACTIVE_ENGINE_JS_TWIN
    return _red(s, 40)


def _extract_active_engine(obj: Any) -> Optional[str]:
    """Extract the deciding compute engine (`native_rust_napi` | `js_twin`) from a sleeve status snapshot."""
    if not isinstance(obj, Mapping):
        return None
    for k in ("activeEngine", "active_engine"):
        eng = _normalize_active_engine(obj.get(k))
        if eng:
            return eng
    for blk_key in _ACTIVE_ENGINE_BLOCKS:
        blk = obj.get(blk_key)
        if not isinstance(blk, Mapping):
            continue
        for k in ("activeEngine", "active_engine", "engine"):
            eng = _normalize_active_engine(blk.get(k))
            if eng:
                return eng
    return None


def _walk_numeric(obj: Any, keys: Callable[[str], bool], depth: int = 0, max_depth: int = 4) -> List[Decimal]:
    out: List[Decimal] = []
    if depth > max_depth:
        return out
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if isinstance(v, (Mapping, list)):
                out.extend(_walk_numeric(v, keys, depth + 1, max_depth))
            elif isinstance(k, str) and keys(k):
                d = _dec(v)
                if d is not None:
                    out.append(d)
    elif isinstance(obj, list):
        for item in obj[:64]:
            if isinstance(item, Mapping):
                out.extend(_walk_numeric(item, keys, depth + 1, max_depth))
    return out


def status_stamp_ms(obj: Any, mtime: Optional[float]) -> Tuple[Optional[int], str]:
    if isinstance(obj, Mapping):
        for k in _HEARTBEAT_KEYS_MS:
            v = obj.get(k)
            if isinstance(v, int) and not isinstance(v, bool) and 1e12 < v < 1e14:
                return v, k
        for k in _HEARTBEAT_KEYS_ISO:
            v = obj.get(k)
            if isinstance(v, str):
                try:
                    return int(datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp() * 1000), k
                except ValueError:
                    pass
    if mtime is not None:
        return int(mtime * 1000), "mtime"
    return None, "none"


def extract_metrics(sleeve: Sleeve, obj: Any) -> Dict[str, Any]:
    """Opportunities seen, simulated net profit (USD), latency, RPC/error state and live flag from one status snapshot.

    Order of preference: the cumulative ``soakMetrics`` block (any of ``SOAK_METRICS_SCHEMAS``: v1 and v2), then the
    sleeve's verified explicit paths, then a documented generic key scan. ``source`` records which one answered.
    ``cumulative`` also carries the block's ``sinceMs`` (process start) so the evaluator can tell a bot restart (the
    counters start again from 0) from a counter that went down.
    """
    m: Dict[str, Any] = {"source": "none", "opportunities": None, "sim_profit_usd": None, "latency_ms": None,
                         "error": None, "rpc_ok": None, "live_flag": None, "cumulative": None,
                         "candidates_evaluated": None, "plans_accepted": None, "active_engine": None}
    if not isinstance(obj, Mapping):
        return m
    m["active_engine"] = _extract_active_engine(obj)
    for k in ("liveArmed", "live_armed", "liveOrderCapable"):
        if k in obj:
            m["live_flag"] = bool(obj[k] is True or obj[k] == 1 or obj[k] == "1")
            if m["live_flag"]:
                break
    sm = obj.get("soakMetrics")
    if isinstance(sm, Mapping) and sm.get("schema") in SOAK_METRICS_SCHEMAS:
        m["source"] = "soakMetrics"
        cum: Dict[str, Any] = {}
        for k in _CUM_KEYS + ("sinceMs",):
            d = _dec(sm.get(k))
            cum[k] = None if d is None or d != d.to_integral_value() else int(d)
        m["cumulative"] = cum
        lat = _dec((sm.get("scanLatencyMs") or {}).get("p95") if isinstance(sm.get("scanLatencyMs"), Mapping) else None)
        m["latency_ms"] = lat
    else:
        if sleeve.opp_paths:
            vals = [_dec(_dget(obj, p)) for p in sleeve.opp_paths]
            vals = [v for v in vals if v is not None]
            if vals:
                m["opportunities"] = int(sum(vals))
                m["source"] = "explicit"
        if sleeve.profit_usd_paths:
            vals = [_dec(_dget(obj, p)) for p in sleeve.profit_usd_paths]
            vals = [v for v in vals if v is not None]
            if vals:
                m["sim_profit_usd"] = sum(vals, Decimal(0))
                m["source"] = "explicit"
        if m["opportunities"] is None:
            vals = _walk_numeric(obj, lambda k: k in _GENERIC_OPP_KEYS)
            if vals:
                m["opportunities"] = int(sum(vals))
                m["source"] = "generic" if m["source"] == "none" else m["source"]
        if m["sim_profit_usd"] is None:
            vals = _walk_numeric(obj, lambda k: bool(_GENERIC_PROFIT_KEYS.match(k)))
            if vals:
                m["sim_profit_usd"] = max(vals)
                m["source"] = "generic" if m["source"] == "none" else m["source"]
        lat_samples = obj.get("latencySamplesMs") or obj.get("latency_samples_ms")
        if isinstance(lat_samples, list):
            vals = [d for d in (_dec(x) for x in lat_samples[-512:]) if d is not None and d >= 0]
            if vals:
                m["latency_ms"] = compute_decimal_percentile(vals, Decimal("95"))
        if m["latency_ms"] is None:
            for k in _LATENCY_KEYS:
                d = _dec(obj.get(k))
                if d is not None and d >= 0:
                    m["latency_ms"] = d
                    break
    # pre-send plan gate counts of this cycle (evaluatedCount / plannedCount, acceptedCount in the bots' gate blocks)
    ev = _walk_numeric(obj, lambda k: k in _EVALUATED_KEYS)
    acc = _walk_numeric(obj, lambda k: k in _ACCEPTED_KEYS)
    m["candidates_evaluated"] = int(sum(ev)) if ev else None
    m["plans_accepted"] = int(sum(acc)) if acc else None
    err = None
    for p in sleeve.error_paths:
        v = _dget(obj, p)
        if v not in (None, "", False, 0):
            err = f"{p}={_red(v, 120)}"
            break
    if err is None and str(obj.get("status", "")).lower() in ("error", "rpc_error", "failed", "degraded"):
        err = f"status={_red(obj.get('status'), 40)}"
    m["error"] = err
    m["rpc_ok"] = err is None
    return m


# --------------------------------------------------------------------------------------------------- sampling
def take_sample(root: Path, plan: str, seq: int, now_ms: int, thresholds: Thresholds,
                supervisor_exit: Optional[int] = None, state_root: Optional[Path] = None) -> Dict[str, Any]:
    """One durable observation of the supervisor and every sleeve of the plan. Read-only."""
    paper = Path(state_root) if state_root is not None else live_paper_root(root)
    sup_obj, sup_state, sup_mtime = read_json_file(paper / "fleet_supervisor_status.json")
    sup: Dict[str, Any] = {"file": sup_state, "fresh": False, "fleet_live_armed": None, "global_halt": None,
                           "state": None, "exit_code": supervisor_exit}
    bots: Mapping[str, Any] = {}
    if isinstance(sup_obj, Mapping):
        s = sup_obj.get("supervisor") or {}
        hb = s.get("heartbeat_ms") if isinstance(s.get("heartbeat_ms"), int) else None
        if hb is None and sup_mtime is not None:
            hb = int(sup_mtime * 1000)
        sup["fresh"] = hb is not None and 0 <= now_ms - hb <= thresholds.supervisor_stale_s * 1000 + 5_000
        sup["fleet_live_armed"] = bool(_truthy_armed(s.get("fleet_live_armed")))
        sup["global_halt"] = bool((sup_obj.get("global_halt") or {}).get("present"))
        sup["state"] = _red(s.get("state"), 40)
        bots = sup_obj.get("bots") or {}
    violations: List[str] = []
    if sup["fleet_live_armed"]:
        violations.append("SUPERVISOR_FLEET_LIVE_ARMED")
    latches = armed_latch_files_at(root, paper)
    violations.extend(f"ARMED_FILE:{p}" for p in latches)
    sleeves: Dict[str, Any] = {}
    for sid in PLANS[plan]["sleeves"]:
        sl = SLEEVE_BY_ID[sid]
        b = bots.get(sid) if isinstance(bots, Mapping) else None
        b = b if isinstance(b, Mapping) else {}
        live_eff = _truthy_armed(b.get("live_armed_effective"))
        path = paper / sl.state_dir / sl.status_file
        obj, fstate, mtime = read_json_file(path)
        stamp, stamp_src = status_stamp_ms(obj, mtime)
        fresh = stamp is not None and -5_000 <= now_ms - stamp <= thresholds.status_stale_s * 1000
        met = extract_metrics(sl, obj) if fstate == "OK" else extract_metrics(sl, None)
        fp = None
        if fstate == "OK":
            fp = hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:16]
        if live_eff:
            violations.append(f"BOT_LIVE_EFFECTIVE:{sid}")
        if met["live_flag"]:
            violations.append(f"STATUS_LIVE_ARMED:{sid}")
        failures = b.get("total_failures")
        loop_age = None
        if sl.loop_heartbeat_max_age_s is not None and isinstance(obj, Mapping):
            hb = _int_or_none(obj.get("heartbeat_ms"))  # the loop's last iteration; `loop.alive` is never read
            if hb is not None and 1e12 < hb < 1e14:
                loop_age = now_ms - hb
        sleeves[sid] = {
            "state": _red(b.get("state"), 32),
            "total_failures": failures if isinstance(failures, int) and not isinstance(failures, bool) else None,
            "live_effective": live_eff,
            "status_file": fstate,
            "status_fresh": bool(fresh),
            "status_stamp_source": stamp_src,
            "fingerprint": fp,
            "metric_source": met["source"],
            "opportunities": met["opportunities"],
            "sim_profit_usd": None if met["sim_profit_usd"] is None else str(met["sim_profit_usd"]),
            "latency_ms": None if met["latency_ms"] is None else str(met["latency_ms"]),
            "error": met["error"],
            "cumulative": met["cumulative"],
            "candidates_evaluated": met["candidates_evaluated"],
            "plans_accepted": met["plans_accepted"],
            "active_engine": met["active_engine"],
            "last_exit": _red(b.get("last_exit"), 120),
            # supervisor running totals (W61 B10 PR2, #536); None on a supervisor that does not publish them yet
            "cumulative_uptime_ms": _int_or_none(b.get("cumulative_uptime_ms")),
            "restarts_total": _int_or_none(b.get("restarts_total")),
            "deadman_stops_total": _int_or_none(b.get("deadman_stops_total")),
            "last_exit_code": _int_or_none(b.get("last_exit_code")),
        }
        if sl.loop_heartbeat_max_age_s is not None:
            sleeves[sid]["loop_heartbeat_age_ms"] = loop_age
            sleeves[sid]["loop_alive"] = loop_age is not None and \
                -LOOP_HEARTBEAT_SKEW_MS <= loop_age <= sl.loop_heartbeat_max_age_s * 1000
    return {"schema": SAMPLE_SCHEMA, "seq": seq, "t_ms": now_ms, "clock": "pc_ms", "plan": plan,
            "supervisor": sup, "armed_violations": sorted(set(violations)), "sleeves": sleeves}


def load_samples(path: Path) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if not path.exists():
        return out
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue  # a torn final line after a crash is skipped, never fatal
            if isinstance(obj, dict) and obj.get("schema") == SAMPLE_SCHEMA:
                out.append(obj)
    return out


# --------------------------------------------------------------------------------------------------- evaluation
def _ratio(n: int, d: int) -> Decimal:
    return (Decimal(n) / Decimal(d)).quantize(Decimal("0.0001")) if d else Decimal(0)


def _gate(name: str, status: str, measured: Any, threshold: Any, note: str = "") -> Dict[str, Any]:
    return {"gate": name, "status": status, "measured": measured, "threshold": threshold, "note": note}


def _positive_deltas(values: Sequence[Optional[int]]) -> int:
    total, prev = 0, None
    for v in values:
        if v is None:
            continue
        if prev is not None and v > prev:
            total += v - prev
        prev = v  # a supervisor restart resets counters: negative deltas are ignored
    return total


def _counter_delta(values: Sequence[Optional[int]]) -> Optional[int]:
    """Increase of a process-lifetime running total over the window (None when never published).

    A drop means the counter's owner restarted and counts from 0 again, so the new value itself is the increase since
    that restart (the old ``_positive_deltas`` dropped it).
    """
    total, prev = 0, None
    for v in values:
        if v is None:
            continue
        if prev is not None:
            total += v - prev if v >= prev else v
        prev = v
    return None if prev is None else total


def _cumulative_window(cums: Sequence[Mapping[str, Any]]) -> Tuple[Dict[str, Optional[int]], int]:
    """soakMetrics running totals -> increase over the window, restart-aware. Returns (deltas, bot restarts seen).

    A restart is a change of ``sinceMs`` (exact) or, for monotone counters, a drop. Net simulated profit can go down
    legitimately, so it only resets on a ``sinceMs`` change. Rows recorded before ``sinceMs`` was sampled fall back to
    the monotone rule.
    """
    out: Dict[str, Optional[int]] = {}
    restarts = 0
    prev_since = None
    for c in cums:
        since = _int_or_none(c.get("sinceMs"))
        if since is not None:
            if prev_since is not None and since != prev_since:
                restarts += 1
            prev_since = since
    keys = [k for k in _CUM_KEYS if any(k in c for c in cums)] + sorted(
        {k for c in cums for k in c} - set(_CUM_KEYS) - {"sinceMs"})
    for k in keys:
        total, prev, p_since, seen = 0, None, None, False
        for c in cums:
            v = _int_or_none(c.get(k))
            since = _int_or_none(c.get("sinceMs"))
            if v is None:
                continue
            if prev is not None:
                restarted = (since is not None and p_since is not None and since != p_since) or \
                    (k in _MONOTONE_CUM_KEYS and v < prev)
                total += v if restarted else v - prev
            prev, p_since, seen = v, since, True
        out[k] = total if seen else None
    return out, restarts


# --------------------------------------------------------------------------------------------------- profit gate & waivers (EARN-1)
def _parse_iso_utc(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None  # fail closed on ambiguous naive timestamps
    return dt.astimezone(timezone.utc)


def _resolve_quiet_market_waiver(
    sid: str,
    waivers: Optional[Mapping[str, Any]],
    *,
    reference_utc: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Validate an owner-signed quiet-market waiver for ``sid``. Fail-closed on missing/blank/expired fields."""
    if not isinstance(waivers, Mapping):
        return None
    entry = waivers.get(sid)
    if not isinstance(entry, Mapping):
        return None
    signed_by = str(entry.get("signed_by") or "").strip()
    reason = str(entry.get("reason") or "").strip()
    signed_utc = str(entry.get("signed_utc") or "").strip()
    if not signed_by or not reason or _parse_iso_utc(signed_utc) is None:
        return None
    expires_raw = entry.get("expires_utc")
    expires_utc: Optional[str] = None
    if expires_raw is not None and str(expires_raw).strip() != "":
        expires_utc = str(expires_raw).strip()
        exp_dt = _parse_iso_utc(expires_utc)
        if exp_dt is None:
            return None
        ref_dt = _parse_iso_utc(reference_utc) if reference_utc else None
        if ref_dt is not None and exp_dt < ref_dt:
            return None
    out: Dict[str, Any] = {
        "sleeve": sid,
        "signed_by": _red(signed_by, 80),
        "signed_utc": signed_utc,
        "reason": _red(reason, 160),
    }
    if expires_utc is not None:
        out["expires_utc"] = expires_utc
    if entry.get("waiver_id") not in (None, ""):
        out["waiver_id"] = _red(str(entry["waiver_id"]).strip(), 80)
    return out


def _req_decimal(value: Any, name: str, *, allow_zero: bool = True, allow_negative: bool = False) -> Decimal:
    d = _dec(value)
    if d is None:
        raise ValueError(f"{name} must be a finite Decimal/int/str, got {value!r}")
    if not allow_negative and d < 0:
        raise ValueError(f"{name} must be >= 0, got {d}")
    if not allow_zero and d == 0:
        raise ValueError(f"{name} must be > 0, got {d}")
    return d


def _row_int(row: Mapping[str, Any], *keys: str) -> Optional[int]:
    for k in keys:
        if k in row and row[k] is not None:
            v = row[k]
            if isinstance(v, bool) or isinstance(v, float):
                return None
            if isinstance(v, int):
                return v
            if isinstance(v, str) and re.fullmatch(r"-?\d+", v.strip()):
                return int(v.strip())
            return None
    return None


def _row_dec_opt(row: Mapping[str, Any], *keys: str) -> Tuple[bool, Optional[Decimal]]:
    """Return ``(present, decimal_or_none)``; ``present=True, val=None`` means corrupt/NaN/Inf field."""
    for k in keys:
        if k in row and row[k] is not None:
            return True, _dec(row[k])
    return False, None


def _row_str(row: Mapping[str, Any], *keys: str) -> Optional[str]:
    for k in keys:
        v = row.get(k)
        if v is not None:
            s = str(v).strip()
            if s:
                return s
    return None


def _row_identity_keys(row: Mapping[str, Any]) -> Dict[str, str]:
    """Normalized identity keys for matching soak candidates against benchmark winners."""
    keys: Dict[str, str] = {}
    opp_id = _row_str(row, "opportunity_id", "opportunityId", "id")
    if opp_id:
        keys["id"] = f"id:{opp_id}"
    user = _row_str(row, "user", "borrower")
    market = _row_str(row, "market_id", "marketId", "pool")
    chain = _row_str(row, "chain", "chain_id", "chainId")
    if user:
        u = user.lower()
        keys["user"] = f"user:{u}"
        if market:
            m = market.lower()
            keys["mkt_user"] = f"mkt_user:{m}:{u}"
            if chain:
                keys["pos"] = f"pos:{chain.lower()}:{m}:{u}"
    return keys


def _primary_dedupe_key(row: Mapping[str, Any]) -> Optional[str]:
    keys = _row_identity_keys(row)
    for k in ("id", "pos", "mkt_user", "user"):
        if k in keys:
            return keys[k]
    return None


def _profit_gate_jsonable(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, Mapping):
        return {str(k): _profit_gate_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_profit_gate_jsonable(v) for v in obj]
    return obj


def evaluate_profit_gate(
    candidates: Optional[Sequence[Mapping[str, Any]]],
    benchmark_winners: Optional[Union[Sequence[Mapping[str, Any]], Mapping[str, Mapping[str, Any]]]],
    *,
    latency_blocks: int,
    max_gas_gwei: Any,
    monthly_infra_usd: Any,
    window_days: Any = Decimal("1"),
    min_wins: int = 1,
) -> Dict[str, Any]:
    """Deterministic counterfactual "would-have-won" profit gate (EARN-1, exact ``Decimal`` math, zero floats).

    Evaluates each deduplicated soak candidate against on-chain benchmark winners at ``latency_blocks`` inclusion
    delay and ``max_gas_gwei`` all-in gas cap (``base_fee_gwei + priority_gwei <= max_gas_gwei``), then checks
    whether captured net USD meets ``min_wins`` and covers ``monthly_infra_usd`` on a 30-day run-rate basis.

    Returns exact ``Decimal`` values for all monetary/rate outputs and verdict:
      * ``PROFIT_GATE_STARVED`` — zero candidate opportunities observed.
      * ``PROFIT_GATE_PASS``    — ``would_have_won_count >= min_wins`` and ``covers_infra_cost`` is True.
      * ``PROFIT_GATE_FAIL``    — opportunities existed, but wins or projected monthly net USD fell short.
    """
    if isinstance(latency_blocks, bool) or not isinstance(latency_blocks, int) or latency_blocks < 0:
        raise ValueError(f"latency_blocks must be a non-negative int, got {latency_blocks!r}")
    if isinstance(min_wins, bool) or not isinstance(min_wins, int) or min_wins < 1:
        raise ValueError(f"min_wins must be a positive int, got {min_wins!r}")
    max_gas = _req_decimal(max_gas_gwei, "max_gas_gwei", allow_zero=False, allow_negative=False)
    infra_usd = _req_decimal(monthly_infra_usd, "monthly_infra_usd", allow_zero=True, allow_negative=False)
    win_days = _req_decimal(window_days, "window_days", allow_zero=False, allow_negative=False)

    raw_cands = list(candidates or ())
    zero_usd = Decimal("0.000000")
    zero_rate = Decimal("0.0000")

    # Index benchmark winners cleanly by id / (chain, market, user) / (market, user) / unique user.
    winner_by_key: Dict[str, Optional[Mapping[str, Any]]] = {}
    ambiguous_keys: set[str] = set()
    winner_list: List[Mapping[str, Any]] = []
    any_winner_identity = False

    def _index_winner(w: Mapping[str, Any], explicit_key: Optional[str] = None) -> None:
        nonlocal any_winner_identity
        w_keys = _row_identity_keys(w)
        if explicit_key:
            w_keys.setdefault("explicit", explicit_key)
            w_keys.setdefault("id", f"id:{explicit_key}")
            any_winner_identity = True
        if w_keys:
            any_winner_identity = True
        for key in w_keys.values():
            if key in ambiguous_keys:
                continue
            if key in winner_by_key:
                # Duplicate non-unique key (e.g. same user across two distinct liquidations without id): fail closed.
                winner_by_key[key] = None
                ambiguous_keys.add(key)
            else:
                winner_by_key[key] = w

    if isinstance(benchmark_winners, Mapping):
        for k, v in benchmark_winners.items():
            if isinstance(v, Mapping):
                winner_list.append(v)
                _index_winner(v, explicit_key=str(k).strip())
    elif benchmark_winners is not None:
        for v in benchmark_winners:
            if isinstance(v, Mapping):
                winner_list.append(v)
                _index_winner(v)

    # Deduplicate candidates by identity key, keeping the earliest seen_block so multi-cycle sightings never double-count.
    deduped: List[Tuple[int, str, Any]] = []
    pos_by_key: Dict[str, int] = {}
    dup_count = 0
    any_cand_identity = False
    for idx, cand in enumerate(raw_cands):
        if isinstance(cand, Mapping):
            dkey = _primary_dedupe_key(cand)
        else:
            dkey = None
        if dkey is not None:
            any_cand_identity = True
            if dkey in pos_by_key:
                dup_count += 1
                prev_idx, _, prev_cand = deduped[pos_by_key[dkey]]
                prev_blk = _row_int(prev_cand, "seen_block", "seenBlock") if isinstance(prev_cand, Mapping) else None
                cur_blk = _row_int(cand, "seen_block", "seenBlock")
                if cur_blk is not None and (prev_blk is None or cur_blk < prev_blk):
                    deduped[pos_by_key[dkey]] = (prev_idx, dkey, cand)
                continue
            pos_by_key[dkey] = len(deduped)
            deduped.append((idx, dkey, cand))
        else:
            deduped.append((idx, f"__row_{idx}", cand))

    total_opportunities = len(deduped)
    if total_opportunities == 0:
        return {
            "schema": PROFIT_GATE_SCHEMA,
            "verdict": PROFIT_GATE_STARVED,
            "arm_eligible": False,
            "total_opportunities": 0,
            "raw_candidates_count": 0,
            "duplicate_candidates_collapsed": 0,
            "would_have_won_count": 0,
            "win_rate": zero_rate,
            "captured_net_usd": zero_usd,
            "annualized_or_monthly_net_usd": zero_usd,
            "monthly_net_usd": zero_usd,
            "annualized_net_usd": zero_usd,
            "monthly_infra_usd": infra_usd,
            "covers_infra_cost": False,
            "latency_blocks": latency_blocks,
            "max_gas_gwei": max_gas,
            "window_days": win_days,
            "min_wins": min_wins,
            "outcome_counts": {},
            "outcomes": [],
            "reason": f"{OPPORTUNITY_STARVED}: 0 candidate opportunities observed during soak",
        }

    positional_ok = (
        not isinstance(benchmark_winners, Mapping)
        and not any_cand_identity
        and not any_winner_identity
        and len(winner_list) == total_opportunities
    )

    def _match_winner(idx: int, cand: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
        if positional_ok:
            return winner_list[idx]
        ckeys = _row_identity_keys(cand)
        for slot in ("id", "pos", "mkt_user", "user"):
            k = ckeys.get(slot)
            if k is not None and k in winner_by_key:
                return winner_by_key[k]
        opp_raw = _row_str(cand, "opportunity_id", "opportunityId", "id")
        if opp_raw and opp_raw in winner_by_key:
            return winner_by_key[opp_raw]
        return None

    won_count = 0
    captured_net_usd = Decimal("0")
    outcome_counts: Dict[str, int] = {}
    outcomes: List[Dict[str, Any]] = []

    for row_idx, dkey, cand in deduped:
        if not isinstance(cand, Mapping):
            outcome = OUTCOME_UNPROFITABLE
            outcome_counts[outcome] = outcome_counts.get(outcome, 0) + 1
            outcomes.append({"key": dkey, "outcome": outcome, "won": False, "captured_usd": zero_usd})
            continue

        winner = _match_winner(row_idx, cand)
        seen_block = _row_int(cand, "seen_block", "seenBlock")

        # Resolve simulated net USD (exact Decimal, fail-closed on NaN/Inf/corrupt).
        net_present, sim_net_usd = _row_dec_opt(cand, "sim_net_usd", "simNetUsd", "net_usd", "netUsd")
        if not net_present:
            gross_present, gross_usd = _row_dec_opt(cand, "gross_bonus_usd", "grossBonusUsd", "gross_usd", "grossUsd")
            gas_present, gas_usd = _row_dec_opt(cand, "gas_cost_usd", "gasCostUsd")
            if gross_present and gross_usd is not None and (not gas_present or gas_usd is not None):
                sim_net_usd = gross_usd - (gas_usd if gas_present and gas_usd is not None else Decimal("0"))
            else:
                sim_net_usd = None

        # Resolve block base fee in gwei (candidate overrides, else winner, else 0).
        c_bf_present, c_bf = _row_dec_opt(cand, "base_fee_gwei", "baseFeeGwei")
        w_bf_present, w_bf = _row_dec_opt(winner, "base_fee_gwei", "baseFeeGwei") if winner is not None else (False, None)
        if c_bf_present:
            base_fee_gwei = c_bf
        elif w_bf_present:
            base_fee_gwei = w_bf
        else:
            base_fee_gwei = Decimal("0")

        outcome: str
        won = False
        row_captured = Decimal("0")
        our_land_block = (seen_block + latency_blocks) if seen_block is not None else None
        winner_block = _row_int(winner, "winner_block", "winnerBlock", "block_number", "blockNumber") if winner is not None else None
        our_eff_gwei: Optional[Decimal] = None
        winner_eff_gwei: Optional[Decimal] = None

        if seen_block is None or seen_block < 0 or sim_net_usd is None or sim_net_usd <= 0:
            outcome = OUTCOME_UNPROFITABLE
        elif base_fee_gwei is None or base_fee_gwei < 0 or base_fee_gwei > max_gas:
            outcome = OUTCOME_SKIPPED_GAS_CAP
        else:
            headroom_gwei = max_gas - base_fee_gwei
            eff_present, cand_eff = _row_dec_opt(cand, "our_effective_gas_gwei", "ourEffectiveGasGwei")
            bid_present, cand_bid = _row_dec_opt(
                cand, "our_bid_gwei", "ourBidGwei", "our_priority_gwei", "ourPriorityGwei"
            )
            bad_bid = False
            if eff_present:
                if cand_eff is None or cand_eff < base_fee_gwei:
                    bad_bid = True
                else:
                    our_eff_gwei = min(cand_eff, max_gas)
            elif bid_present:
                if cand_bid is None or cand_bid < 0:
                    bad_bid = True
                else:
                    our_eff_gwei = base_fee_gwei + min(cand_bid, headroom_gwei)
            else:
                our_eff_gwei = max_gas

            if bad_bid or our_eff_gwei is None:
                outcome = OUTCOME_SKIPPED_GAS_CAP
            elif winner is None or winner_block is None or winner_block < 0:
                outcome = OUTCOME_NOT_TAKEN_IN_HORIZON
            elif winner_block < seen_block or (winner_block == seen_block and our_land_block > winner_block):
                outcome = OUTCOME_LOST_TAKEN_BEFORE_SEEN
            elif our_land_block > winner_block:
                outcome = OUTCOME_LOST_TOO_SLOW
            elif our_land_block < winner_block:
                outcome = OUTCOME_WIN_FIRST
                won = True
                row_captured = sim_net_usd
            else:
                # Same-block PGA auction: must strictly beat winner's effective gas price under max_gas_gwei.
                weff_present, weff = _row_dec_opt(
                    winner, "winner_effective_gas_gwei", "winnerEffectiveGasGwei", "effective_gas_gwei", "effectiveGasGwei"
                )
                wprio_present, wprio = _row_dec_opt(
                    winner,
                    "winner_priority_gwei",
                    "winnerPriorityGwei",
                    "priority_gwei",
                    "priorityGwei",
                    "winner_bid_gwei",
                    "winnerBidGwei",
                )
                if weff_present and weff is not None and weff >= 0:
                    winner_eff_gwei = weff
                elif wprio_present and wprio is not None and wprio >= 0:
                    w_base = w_bf if (w_bf_present and w_bf is not None and w_bf >= 0) else base_fee_gwei
                    winner_eff_gwei = w_base + wprio
                else:
                    winner_eff_gwei = None

                if winner_eff_gwei is None:
                    outcome = OUTCOME_LOST_ON_BID
                elif our_eff_gwei > winner_eff_gwei:
                    outcome = OUTCOME_WIN_ON_BID
                    won = True
                    row_captured = sim_net_usd
                else:
                    outcome = OUTCOME_LOST_ON_BID

        if won:
            won_count += 1
            captured_net_usd += row_captured
        outcome_counts[outcome] = outcome_counts.get(outcome, 0) + 1
        outcomes.append({
            "key": _red(dkey, 120),
            "seen_block": seen_block,
            "our_land_block": our_land_block,
            "winner_block": winner_block,
            "our_effective_gas_gwei": our_eff_gwei,
            "winner_effective_gas_gwei": winner_eff_gwei,
            "outcome": outcome,
            "won": won,
            "captured_usd": row_captured.quantize(Decimal("0.000001")),
        })

    win_rate = (Decimal(won_count) / Decimal(total_opportunities)).quantize(Decimal("0.0001"))
    captured_q = captured_net_usd.quantize(Decimal("0.000001"))
    monthly_net_usd = (captured_net_usd * Decimal("30") / win_days).quantize(Decimal("0.000001"))
    annualized_net_usd = (captured_net_usd * Decimal("365") / win_days).quantize(Decimal("0.000001"))
    covers_infra_cost = (captured_net_usd > Decimal("0")) and (monthly_net_usd >= infra_usd)

    if won_count >= min_wins and covers_infra_cost:
        verdict = PROFIT_GATE_PASS
        reason = (
            f"would have won {won_count}/{total_opportunities} (${captured_q} over {win_days}d -> "
            f"${monthly_net_usd}/mo >= ${infra_usd}/mo infra)"
        )
    elif won_count < min_wins:
        verdict = PROFIT_GATE_FAIL
        reason = (
            f"insufficient counterfactual wins: {won_count}/{total_opportunities} < min_wins={min_wins} "
            f"(latency_blocks={latency_blocks}, max_gas_gwei={max_gas})"
        )
    else:
        verdict = PROFIT_GATE_FAIL
        reason = (
            f"projected ${monthly_net_usd}/mo < monthly_infra_usd=${infra_usd}/mo "
            f"({won_count}/{total_opportunities} wins, captured=${captured_q}; negative EV)"
        )

    return {
        "schema": PROFIT_GATE_SCHEMA,
        "verdict": verdict,
        "arm_eligible": verdict == PROFIT_GATE_PASS,
        "total_opportunities": total_opportunities,
        "raw_candidates_count": len(raw_cands),
        "duplicate_candidates_collapsed": dup_count,
        "would_have_won_count": won_count,
        "win_rate": win_rate,
        "captured_net_usd": captured_q,
        "annualized_or_monthly_net_usd": monthly_net_usd,
        "monthly_net_usd": monthly_net_usd,
        "annualized_net_usd": annualized_net_usd,
        "monthly_infra_usd": infra_usd,
        "covers_infra_cost": covers_infra_cost,
        "latency_blocks": latency_blocks,
        "max_gas_gwei": max_gas,
        "window_days": win_days,
        "min_wins": min_wins,
        "outcome_counts": dict(sorted(outcome_counts.items())),
        "outcomes": outcomes,
        "reason": reason,
    }


def evaluate_sleeve(
    sid: str,
    samples: Sequence[Mapping[str, Any]],
    window_s: int,
    interval_s: int,
    t: Thresholds,
    *,
    quiet_market_waivers: Optional[Mapping[str, Any]] = None,
    require_profit_gate: bool = False,
    profit_gate: Optional[Mapping[str, Any]] = None,
    reference_utc: Optional[str] = None,
) -> Dict[str, Any]:
    sl = SLEEVE_BY_ID[sid]
    timed = [(s["t_ms"], s["sleeves"][sid]) for s in samples if sid in (s.get("sleeves") or {})]
    rows = [r for _, r in timed]
    n = len(rows)
    base = {"sleeve": sid, "doc_name": sl.doc_name, "lane": sl.lane, "host": sl.host, "gas_asset": sl.gas_asset,
            "arm_keys": list(sl.arm_keys), "samples": n}
    if n == 0:
        return {
            **base,
            "verdict": V_NOT_SOAKED,
            "opportunity_starved": True,
            "arm_eligible": False,
            "arm_block_reasons": [f"VERDICT_{V_NOT_SOAKED}", OPPORTUNITY_STARVED],
            "quiet_market_waiver": None,
            "profit_gate": _profit_gate_jsonable(profit_gate) if profit_gate is not None else None,
            "gates": [],
            "metrics": {},
        }
    gates: List[Dict[str, Any]] = []
    armed = sorted({v for s in samples for v in s.get("armed_violations", []) if v.endswith(f":{sid}")})
    gates.append(_gate("disarmed_invariant", FAIL if armed else PASS, len(armed), 0, ", ".join(armed)))
    hours = Decimal(max(window_s, 1)) / Decimal(3600)
    gates.append(_gate("duration", PASS if window_s >= t.min_duration_s else "INCOMPLETE", window_s,
                       t.min_duration_s, "seconds observed"))
    up_states = {"RUNNING"} | ({"IDLE_DISARMED"} if sl.idle_ok else set())
    up_vals = [(ts, r["cumulative_uptime_ms"]) for ts, r in timed if _int_or_none(r.get("cumulative_uptime_ms")) is not None]
    up_span_ms = up_vals[-1][0] - up_vals[0][0] if len(up_vals) >= 2 else 0
    if not sl.idle_ok and up_span_ms > 0:
        # supervisor running total: time actually up between the first and last sample, not how often a sample hit it
        up_ms = _counter_delta([v for _, v in up_vals]) or 0
        up_ratio = min(Decimal(1), (Decimal(up_ms) / Decimal(up_span_ms)).quantize(Decimal("0.0001")))
        up_source = "supervisor_cumulative_uptime_ms"
        up_note = f"cumulative_uptime_ms delta {up_ms} ms over {up_span_ms} ms"
    else:
        up_ratio = _ratio(sum(1 for r in rows if r.get("state") in up_states), n)
        up_source = "sample_states"
        up_note = (f"states counted up: {sorted(up_states)}" + (" (idle sleeve: exits when disarmed, so its uptime "
                   "counter is not a health signal)" if sl.idle_ok else " (supervisor publishes no cumulative_uptime_ms)"))
    gates.append(_gate("uptime", PASS if up_ratio >= t.min_uptime_ratio else FAIL, str(up_ratio),
                       str(t.min_uptime_ratio), up_note))
    bad_states = sorted({r.get("state") for r in rows if r.get("state") in ("QUARANTINED", "BOT_HALTED",
                                                                            "GLOBAL_HALTED", "NOT_DEPLOYED")})
    gates.append(_gate("no_quarantine_or_halt", FAIL if bad_states else PASS, bad_states, [], ""))
    allowed = max(1, math.ceil(t.max_restarts_per_24h * window_s / 86_400))
    restarts_total = _counter_delta([_int_or_none(r.get("restarts_total")) for r in rows])
    if restarts_total is not None:
        restarts, restart_source = restarts_total, "supervisor_restarts_total"
    else:
        restarts, restart_source = _positive_deltas([r.get("total_failures") for r in rows]), "supervisor_total_failures"
    gates.append(_gate("restarts", PASS if restarts <= allowed else FAIL, restarts, allowed,
                       f"{t.max_restarts_per_24h}/24h scaled to the window; source {restart_source}"))
    deadman = _counter_delta([_int_or_none(r.get("deadman_stops_total")) for r in rows])
    if deadman is None:
        gates.append(_gate("deadman_stops", NA, None, 0, "supervisor publishes no deadman_stops_total"))
    else:
        gates.append(_gate("deadman_stops", PASS if deadman == 0 else WARN, deadman, 0,
                           "" if deadman == 0 else "stale-status kills by the supervisor deadman (hung loop)"))
    present = [r for r in rows if r.get("status_file") == "OK"]
    if sl.heartbeat:
        fresh_ratio = _ratio(sum(1 for r in rows if r.get("status_fresh")), n)
        gates.append(_gate("status_fresh", PASS if fresh_ratio >= t.min_fresh_ratio else FAIL, str(fresh_ratio),
                           str(t.min_fresh_ratio), f"status younger than {t.status_stale_s}s"))
        distinct = len({r.get("fingerprint") for r in present if r.get("fingerprint")})
        need = max(1, int(hours * t.min_status_updates_per_hour))
        gates.append(_gate("progress", PASS if distinct >= need else FAIL, distinct, need,
                           "distinct status contents (scan cycles advancing)"))
    else:
        present_ratio = _ratio(len(present), n)
        gates.append(_gate("status_present", PASS if present else FAIL, str(present_ratio), "> 0",
                           "status written on change only: presence, not age"))
    loop_ages: List[int] = []
    if sl.loop_heartbeat_max_age_s is not None:
        loop_ages = [a for a in (_int_or_none(r.get("loop_heartbeat_age_ms")) for r in rows) if a is not None]
        limit_s = sl.loop_heartbeat_max_age_s
        if not loop_ages:
            gates.append(_gate("loop_heartbeat", WARN, None, f"now - heartbeat_ms <= {limit_s} s",
                               "status carries no heartbeat_ms (pre-W61 B10 build): main-loop liveness unproven"))
        else:
            alive_ratio = _ratio(sum(1 for r in rows if r.get("loop_alive") is True), n)
            gates.append(_gate("loop_heartbeat", PASS if alive_ratio >= t.min_fresh_ratio else FAIL, str(alive_ratio),
                               f">= {t.min_fresh_ratio} of samples with now - heartbeat_ms <= {limit_s} s",
                               f"judged on this host's clock; max age seen {max(loop_ages)} ms; any persisted "
                               "loop.alive flag is ignored"))
    if present:
        err_rows = [r for r in present if r.get("error")]
        err_ratio = _ratio(len(err_rows), len(present))
        st = PASS if err_ratio <= t.rpc_error_pass_ratio else (WARN if err_ratio <= t.rpc_error_warn_ratio else FAIL)
        gates.append(_gate("rpc_errors", st, str(err_ratio), f"PASS<={t.rpc_error_pass_ratio} WARN<="
                           f"{t.rpc_error_warn_ratio}", err_rows[-1]["error"] if err_rows else ""))
    else:
        gates.append(_gate("rpc_errors", FAIL, None, "status readable", "no readable status during the soak"))
    lats = [d for d in (_dec(r.get("latency_ms")) for r in present) if d is not None]
    ceiling = Decimal(sl.latency_p95_ceiling_ms)
    if lats:
        p50 = compute_decimal_percentile(lats, Decimal(50)).quantize(Decimal("0.01"))
        p95 = compute_decimal_percentile(lats, Decimal(95)).quantize(Decimal("0.01"))
        st = PASS if p95 <= ceiling else (WARN if p95 <= ceiling * t.latency_warn_factor else FAIL)
        gates.append(_gate("latency_p95", st, {"p50_ms": str(p50), "p95_ms": str(p95)}, f"<= {ceiling} ms", ""))
    else:
        p50 = p95 = None
        gates.append(_gate("latency_p95", NA, None, f"<= {ceiling} ms", "sleeve publishes no latency field"))
    opps = [r["opportunities"] for r in present if isinstance(r.get("opportunities"), int)]
    profits = [d for d in (_dec(r.get("sim_profit_usd")) for r in present) if d is not None]
    cums = [r["cumulative"] for r in present if isinstance(r.get("cumulative"), Mapping)]
    cumulative = None
    bot_counter_restarts = None
    if cums:
        cumulative, bot_counter_restarts = _cumulative_window(cums)
    seen_any = bool(opps and max(opps) > 0) or bool(cumulative and (cumulative.get("opportunitiesSeenTotal") or 0) > 0)
    opportunity_starved = not seen_any
    waiver = _resolve_quiet_market_waiver(sid, quiet_market_waivers, reference_utc=reference_utc) if opportunity_starved else None
    if seen_any:
        opp_status, opp_note = PASS, ""
    elif waiver is not None:
        opp_status = WARN
        opp_note = f"{OPPORTUNITY_STARVED}_WAIVED (owner waiver by {waiver['signed_by']}: {waiver['reason']})"
    else:
        opp_status = FAIL if require_profit_gate else WARN
        opp_note = (
            f"{OPPORTUNITY_STARVED}: 0 opportunities observed over the soak (quiet market, empty target list, or "
            "missing telemetry; arm_eligible=False without owner-signed quiet_market_waivers entry)"
        )
    gates.append(_gate("opportunity_visibility", opp_status,
                       max(opps) if opps else (cumulative or {}).get("opportunitiesSeenTotal"), "> 0", opp_note))
    pg_verdict: Optional[str] = None
    if profit_gate is not None:
        pg_verdict = str(profit_gate.get("verdict") or PROFIT_GATE_FAIL)
        if pg_verdict == PROFIT_GATE_PASS:
            pg_st = PASS
        elif pg_verdict == PROFIT_GATE_STARVED and waiver is not None and (profit_gate.get("total_opportunities") or 0) == 0:
            pg_st = WARN
        else:
            pg_st = FAIL if require_profit_gate else WARN
        gates.append(_gate(
            "profit_gate",
            pg_st,
            {
                "verdict": pg_verdict,
                "would_have_won_count": profit_gate.get("would_have_won_count"),
                "total_opportunities": profit_gate.get("total_opportunities"),
                "captured_net_usd": str(profit_gate.get("captured_net_usd")),
                "covers_infra_cost": bool(profit_gate.get("covers_infra_cost")),
            },
            f"{PROFIT_GATE_PASS} (>= {profit_gate.get('min_wins', 1)} win & covers infra)",
            _red(profit_gate.get("reason") or pg_verdict, 200) or "",
        ))
    # Arming rule (audit R-117 / FLEET-1): a bot that saw something to act on but whose own pre-send gate accepted 0
    # plans over the window would never send once armed -> FAIL. "0 evaluated" (quiet or dead scanner) stays a WARN,
    # distinct from "N evaluated, 0 accepted"; a sleeve that publishes no gate counts can never read a clean PASS.
    evals = [r["candidates_evaluated"] for r in present if isinstance(r.get("candidates_evaluated"), int)]
    accs = [r["plans_accepted"] for r in present if isinstance(r.get("plans_accepted"), int)]
    evaluated, accepted = (sum(evals) if evals else None), (sum(accs) if accs else None)
    if evaluated is None and accepted is None:
        st, note = WARN, "ACCEPTED_PLANS_UNMEASURED (no evaluatedCount / acceptedCount in the status)"
    elif (accepted or 0) > 0:
        st, note = PASS, ""
    elif (evaluated or 0) > 0 or seen_any:
        st, note = FAIL, (f"ZERO_ACCEPTED_PLANS: {evaluated or 0} candidates evaluated, opportunities seen "
                          f"{'yes' if seen_any else 'no'}, 0 accepted: armed, this bot would never send")
    else:
        st, note = WARN, "0 evaluated, 0 accepted (quiet market or dead scanner)"
    gates.append(_gate("accepted_plans", st, {"evaluated": evaluated, "accepted": accepted}, "> 0 accepted", note))
    cum_profit = (cumulative or {}).get("simulatedNetProfitUsdMicroTotal")
    net = (Decimal(cum_profit) / Decimal(1_000_000)) if cum_profit is not None else (max(profits) if profits else None)
    if net is None:
        gates.append(_gate("sim_net_profit", NA, None, ">= 0", "sleeve publishes no simulated profit"))
    else:
        src = "cumulative" if cum_profit is not None else "peak snapshot"
        gates.append(_gate("sim_net_profit", WARN if net < 0 else PASS, str(net), ">= 0",
                           f"NEGATIVE_SIMULATED_NET_PROFIT ({src}, upper bound)" if net < 0 else src))
    coverage = _ratio(n * interval_s, max(window_s, 1)) if window_s else Decimal(1)
    gates.append(_gate("monitor_coverage", PASS if coverage >= t.min_monitor_coverage else WARN,
                       str(min(coverage, Decimal(1))), str(t.min_monitor_coverage), "samples x interval / window"))
    statuses = [g["status"] for g in gates]
    if FAIL in statuses:
        verdict = V_FAIL
    elif "INCOMPLETE" in statuses:
        verdict = V_INCOMPLETE
    elif WARN in statuses:
        verdict = V_WARN
    else:
        verdict = V_PASS
    sources = sorted({r.get("metric_source") for r in present if r.get("metric_source")})
    engines_seq = [r.get("active_engine") for r in present if isinstance(r.get("active_engine"), str) and r.get("active_engine")]
    engines_unique = sorted(set(engines_seq))
    active_engine = engines_seq[-1] if engines_seq else None
    arm_block_reasons: List[str] = []
    if verdict not in (V_PASS, V_WARN):
        arm_block_reasons.append(f"VERDICT_{verdict}")
    if opportunity_starved and waiver is None:
        arm_block_reasons.append(OPPORTUNITY_STARVED)
    if pg_verdict is not None:
        if pg_verdict == PROFIT_GATE_STARVED:
            if waiver is None:
                arm_block_reasons.append(PROFIT_GATE_STARVED)
        elif pg_verdict != PROFIT_GATE_PASS:
            arm_block_reasons.append(PROFIT_GATE_FAIL)
    arm_eligible = (verdict in (V_PASS, V_WARN)) and not arm_block_reasons
    metrics = {
        "metric_sources": sources,
        "active_engine": active_engine,
        "active_engines_observed": engines_unique,
        "opportunity_samples": sum(1 for o in opps if o > 0),
        "opportunities_peak_snapshot": max(opps) if opps else None,
        "opportunities_mean_snapshot": str((Decimal(sum(opps)) / len(opps)).quantize(Decimal("0.01"))) if opps else None,
        "sim_profit_usd_peak_snapshot": str(max(profits)) if profits else None,
        "sim_profit_is_upper_bound": True,
        "sim_profit_usd_mean_snapshot": str((sum(profits, Decimal(0)) / len(profits)).quantize(Decimal("0.000001")))
        if profits else None,
        "cumulative_delta": cumulative,
        "candidates_evaluated_sampled": evaluated,  # per-cycle gate counts summed over the samples (sampled, not total)
        "plans_accepted_sampled": accepted,
        "candidate_samples": sum(1 for e in evals if e > 0),
        "bot_counter_restarts": bot_counter_restarts,
        "latency_p50_ms": None if p50 is None else str(p50),
        "latency_p95_ms": None if p95 is None else str(p95),
        "restarts": restarts,
        "restart_source": restart_source,
        "uptime_source": up_source,
        "deadman_stops": deadman,
        "last_exit_code": next((r["last_exit_code"] for r in reversed(rows)
                                if _int_or_none(r.get("last_exit_code")) is not None), None),
        "loop_heartbeat_max_age_ms": max(loop_ages) if loop_ages else None,
        "last_error": next((r["error"] for r in reversed(present) if r.get("error")), None),
        "note": ("snapshot metrics are per-sample views of the bot's own status file, not cumulative totals; "
                 "cumulative totals need the soakMetrics block") if cumulative is None else "",
        "sim_profit_note": SIM_PROFIT_UPPER_BOUND_NOTE,
    }
    return {
        **base,
        "verdict": verdict,
        "opportunity_starved": opportunity_starved,
        "arm_eligible": arm_eligible,
        "arm_block_reasons": arm_block_reasons,
        "quiet_market_waiver": waiver,
        "profit_gate": _profit_gate_jsonable(profit_gate) if profit_gate is not None else None,
        "gates": gates,
        "metrics": metrics,
    }


def evaluate(
    samples: Sequence[Mapping[str, Any]],
    plan: str,
    *,
    interval_s: int,
    thresholds: Thresholds,
    meta: Optional[Mapping[str, Any]] = None,
    quiet_market_waivers: Optional[Mapping[str, Any]] = None,
    require_profit_gate: bool = False,
    profit_gates: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    self_test = bool((meta or {}).get("fake_fleet"))
    t = thresholds if self_test else replace(thresholds, min_duration_s=max(thresholds.min_duration_s,
                                                                            SOAK_MIN_DURATION_S))
    window_s = 0
    if len(samples) >= 2:
        window_s = int((samples[-1]["t_ms"] - samples[0]["t_ms"]) / 1000)
    ended_utc = _iso(samples[-1]["t_ms"]) if samples else None
    sleeves = {
        sid: evaluate_sleeve(
            sid,
            samples,
            window_s,
            interval_s,
            t,
            quiet_market_waivers=quiet_market_waivers,
            require_profit_gate=require_profit_gate,
            profit_gate=(profit_gates or {}).get(sid),
            reference_utc=ended_utc,
        )
        for sid in PLANS[plan]["sleeves"]
    }
    n = len(samples)
    sup_fresh = _ratio(sum(1 for s in samples if (s.get("supervisor") or {}).get("fresh")), n)
    plan_gates = [
        _gate("supervisor_fresh", PASS if n and sup_fresh >= t.min_supervisor_fresh_ratio else FAIL, str(sup_fresh),
              str(t.min_supervisor_fresh_ratio), "fleet_supervisor_status.json heartbeat"),
        _gate("global_halt_never", FAIL if any((s.get("supervisor") or {}).get("global_halt") for s in samples)
              else PASS, None, False, ""),
    ]
    armed_any = sorted({v for s in samples for v in s.get("armed_violations", [])})
    plan_gates.append(_gate("fleet_disarmed", FAIL if armed_any else PASS, armed_any, [], ""))
    aborted = (meta or {}).get("abort_reason")
    if aborted:
        plan_gates.append(_gate("run_not_aborted", FAIL if aborted.startswith("ARMED") or aborted.startswith(
            "SUPERVISOR") else "INCOMPLETE", aborted, None, ""))
    verdicts = [v["verdict"] for v in sleeves.values()]
    pg = [g["status"] for g in plan_gates]
    if FAIL in pg or V_FAIL in verdicts or V_NOT_SOAKED in verdicts:
        overall = V_FAIL
    elif "INCOMPLETE" in pg or V_INCOMPLETE in verdicts:
        overall = V_INCOMPLETE
    elif V_WARN in verdicts:
        overall = V_WARN
    else:
        overall = V_PASS
    evidence = EVIDENCE_SELF_TEST if self_test else (EVIDENCE_SOAK if window_s >= SOAK_MIN_DURATION_S else EVIDENCE_SHORT)
    starved_sleeves = sorted(sid for sid, s in sleeves.items() if s.get("opportunity_starved") and not s.get("quiet_market_waiver"))
    waived_sleeves = sorted(sid for sid, s in sleeves.items() if s.get("quiet_market_waiver"))
    arm_eligible_sleeves = {sid: bool(s.get("arm_eligible")) for sid, s in sleeves.items()}
    active_engines = {sid: s["metrics"].get("active_engine") for sid, s in sleeves.items()
                      if s.get("metrics", {}).get("active_engine")}
    return {
        "soak_evidence": evidence,
        "counts_as_soak": evidence == EVIDENCE_SOAK and overall in (V_PASS, V_WARN),
        "schema": REPORT_SCHEMA, "version": VERSION, "execution_mode": EXECUTION_MODE, "plan": plan,
        "profile": PLANS[plan]["profile"], "host": PLANS[plan]["host"], "clock": "pc_ms",
        "started_utc": _iso(samples[0]["t_ms"]) if samples else None,
        "ended_utc": ended_utc,
        "window_s": window_s, "interval_s": interval_s, "samples": n, "thresholds": t.as_dict(),
        "verdict": overall, "plan_gates": plan_gates, "sim_profit_note": SIM_PROFIT_UPPER_BOUND_NOTE,
        "require_profit_gate": bool(require_profit_gate),
        "starved_sleeves": starved_sleeves,
        "quiet_market_waivers_applied": waived_sleeves,
        "arm_eligible_sleeves": arm_eligible_sleeves,
        "all_sleeves_arm_eligible": bool(sleeves) and all(arm_eligible_sleeves.values()),
        "active_engines": active_engines,
        "sleeve_verdicts": {sid: v["verdict"] for sid, v in sleeves.items()},
        "sleeves": sleeves, "meta": dict(meta or {}),
    }


def _dash(v: Any) -> str:
    return "-" if v is None else str(v)


def render_markdown(report: Mapping[str, Any]) -> str:
    evidence = report.get("soak_evidence") or EVIDENCE_SHORT
    banner = {EVIDENCE_SELF_TEST: "**HARNESS SELF-TEST — NOT A SOAK** (fake fleet, thresholds scaled to the requested "
                                  "window): never evidence for arming.",
              EVIDENCE_SHORT: f"**NOT A SOAK**: window under {SOAK_MIN_DURATION_S} s; never evidence for arming."}
    lines = [f"# Stage 1 dry-run soak — {report['plan']} (`{report['profile']}`)", "",
             *([banner[evidence], ""] if evidence in banner else []),
             f"- Verdict: **{report['verdict']}** (evidence: {evidence})",
             f"- Window: {report['window_s']} s ({report['started_utc']} → {report['ended_utc']}), "
             f"{report['samples']} samples every {report['interval_s']} s, required {report['thresholds']['min_duration_s']} s",
             f"- Fake fleet: {bool((report.get('meta') or {}).get('fake_fleet'))}; attach: "
             f"{bool((report.get('meta') or {}).get('attach'))}",
             *([f"- **{OPPORTUNITY_STARVED} sleeves (arm_eligible=False):** {', '.join(report['starved_sleeves'])}"]
               if report.get("starved_sleeves") else []),
             *([f"- Active compute engines: {', '.join(f'{k}={v}' for k, v in sorted(report['active_engines'].items()))}"]
               if report.get("active_engines") else []),
             "",
             "| Plan gate | Status | Measured | Threshold |", "|---|---|---|---|"]
    for g in report["plan_gates"]:
        lines.append(f"| {g['gate']} | {g['status']} | {json.dumps(g['measured'])} | {json.dumps(g['threshold'])} |")
    lines += ["", "| Sleeve | Lane | Verdict | Arm eligible | Engine | Uptime | Restarts | RPC err | p95 ms | Opp peak | Evaluated / accepted | "
              "Sim profit USD (upper bound) | Failing / warning gates |", "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for sid, s in report["sleeves"].items():
        g = {x["gate"]: x for x in s.get("gates", [])}
        flagged = ", ".join(f"{x['gate']}={x['status']}" for x in s.get("gates", []) if x["status"] not in (PASS, NA))
        m = s.get("metrics", {})
        cum = m.get("cumulative_delta") or {}
        opp = m.get("opportunities_peak_snapshot")
        if opp is None and cum.get("opportunitiesSeenTotal") is not None:
            opp = f"sum {cum['opportunitiesSeenTotal']}"
        prof = m.get("sim_profit_usd_peak_snapshot")
        if prof is None and cum.get("simulatedNetProfitUsdMicroTotal") is not None:
            prof = f"sum {Decimal(cum['simulatedNetProfitUsdMicroTotal']) / Decimal(1_000_000)}"
        if prof is not None:
            prof = f"≤ {prof}"
        restarts_cell = m.get("restarts", "-")
        if m.get("deadman_stops"):
            restarts_cell = f"{restarts_cell} (deadman {m['deadman_stops']})"
        arm_cell = "yes" if s.get("arm_eligible") else ("no (" + ",".join(s.get("arm_block_reasons") or ["BLOCKED"]) + ")"
                                                        if s.get("arm_eligible") is False else "-")
        lines.append(
            f"| {sid} | {s['lane']} | **{s['verdict']}** | {arm_cell} | {m.get('active_engine') or '-'} | "
            f"{(g.get('uptime') or {}).get('measured', '-')} | "
            f"{restarts_cell} | {(g.get('rpc_errors') or {}).get('measured', '-')} | "
            f"{m.get('latency_p95_ms') or '-'} | {'-' if opp is None else opp} | "
            f"{_dash(m.get('candidates_evaluated_sampled'))} / {_dash(m.get('plans_accepted_sampled'))} | "
            f"{prof or '-'} | {flagged or '-'} |")
    lines += ["", "Opportunity / profit columns: peak per-sample snapshot of the bot's own status file, or `sum` = "
              "cumulative increase over the window (restart-aware) when the bot publishes the soakMetrics block. "
              + SIM_PROFIT_UPPER_BOUND_NOTE + " Uptime / restarts come from the supervisor's running totals "
              "(cumulative_uptime_ms, restarts_total) when it publishes them, else from sample states / failures. "
              "DISARMED throughout: every arming key forced to 0; the run refuses or aborts on any ARMED latch.", ""]
    return "\n".join(lines)


# --------------------------------------------------------------------------------------------------- launchers
class NodeSupervisorLauncher:
    """Runs the real Lane B supervisor. ``plan()`` uses ``--dry-run-plan`` (spawns and writes nothing)."""

    kind = "real"

    def __init__(self, root: Path, run_dir: Path, node_bin: str = "node", attach: bool = False,
                 state_root: Optional[Path] = None):
        self.root, self.run_dir, self.node, self.attach = root, run_dir, node_bin, attach
        self.state_root = state_root
        self.proc: Optional[subprocess.Popen] = None
        self._log = None
        if attach:
            self.kind = "attach"

    def supports_state_root(self) -> bool:
        return supervisor_supports_state_root(self.root)

    def _argv(self, mode: str, profile: str) -> List[str]:
        exe = shutil.which(self.node) or self.node
        argv = [exe, str(self.root / SUPERVISOR_ENTRY), mode, "--profile", profile, "--root", str(self.root)]
        if self.state_root is not None and not _same_or_inside(self.state_root, live_paper_root(self.root)):
            argv += ["--state-root", str(self.state_root)]      # preflight refused already if the supervisor lacks it
        return argv

    def plan(self, profile: str, env: Mapping[str, str]) -> Dict[str, Any]:
        cp = subprocess.run(self._argv("--dry-run-plan", profile), capture_output=True, text=True, timeout=120,
                            env=dict(env), cwd=str(self.root), check=False)
        if cp.returncode != 0:
            raise RuntimeError(f"supervisor --dry-run-plan exit {cp.returncode}: {_red(cp.stderr, 300)}")
        return json.loads(cp.stdout)

    def start(self, profile: str, env: Mapping[str, str]) -> None:
        if self.attach:
            return
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self._log = open(self.run_dir / "supervisor.log", "ab")
        self.proc = subprocess.Popen(self._argv("--run", profile), env=dict(env), cwd=str(self.root),
                                     stdout=self._log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)

    def poll(self, now_ms: int) -> Optional[int]:
        return None if self.proc is None else self.proc.poll()

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()  # SIGTERM: the supervisor stops every child gracefully (SIGKILL after its grace)
            try:
                self.proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)
        if self._log is not None:
            self._log.close()
            self._log = None


class FakeFleetLauncher:
    """Offline stand-in for the supervisor + 14 sleeves, for tests and the harness self-demo. No process, no network.

    It writes a supervisor status file and every sleeve's status file under ``<root>/state/paper`` on each poll,
    in shapes that mirror the real bots (verified explicit paths, generic keys and the proposed soakMetrics block).
    ``scenario`` knobs: ``crash`` {sid: every_n_polls}, ``rpc_error`` {sid: every_n_polls}, ``stale`` [sid],
    ``armed_at_poll`` int (supervisor reports fleet_live_armed), ``latency_ms`` {sid: ms}, ``quiet`` [sid],
    ``deadman`` {sid: every_n_polls} (a deadman stop + restart), ``hung_loop`` {sid: from_poll} (the loop heartbeat
    freezes while the writer keeps writing), ``legacy_supervisor`` bool (no #536 running totals), ``soak_schema`` str,
    ``bot_restart_at_poll`` int (soakMetrics counters restart from 0 with a new sinceMs), ``refuse_all`` [sid] (the
    bot's own pre-send gate evaluates plans but accepts none).
    """

    kind = "fake"

    def __init__(self, root: Path, plan: str, scenario: Optional[Mapping[str, Any]] = None,
                 state_root: Optional[Path] = None):
        self.root, self.plan_name, self.sc = root, plan, dict(scenario or {})
        self.paper = Path(state_root) if state_root is not None else live_paper_root(root)
        self.polls = 0
        self.failures = {sid: 0 for sid in PLANS[plan]["sleeves"]}
        self.restarts = {sid: 0 for sid in PLANS[plan]["sleeves"]}
        self.deadman = {sid: 0 for sid in PLANS[plan]["sleeves"]}
        self.uptime_ms = {sid: 0 for sid in PLANS[plan]["sleeves"]}
        self.last_ms: Optional[int] = None
        self.loop_ms: Dict[str, int] = {}
        self.started = False

    def plan(self, profile: str, env: Mapping[str, str]) -> Dict[str, Any]:
        bots = [{"id": sid, "enabled": True, "deployed": True, "live_armed_effective": "0", "allow_live": False}
                for sid in PLANS[self.plan_name]["sleeves"]]
        return {"schema": "apex.fleet_supervisor.plan.v1", "profile": profile, "fleet_live_armed": False,
                "global_halt": {"present": False}, "bots": bots}

    def start(self, profile: str, env: Mapping[str, str]) -> None:
        self.started = True

    def poll(self, now_ms: int) -> Optional[int]:
        if not self.started:
            return None
        self.polls += 1
        paper = self.paper
        armed = self.sc.get("armed_at_poll") is not None and self.polls >= int(self.sc["armed_at_poll"])
        bots: Dict[str, Any] = {}
        for i, sid in enumerate(PLANS[self.plan_name]["sleeves"]):
            sl = SLEEVE_BY_ID[sid]
            every = (self.sc.get("crash") or {}).get(sid)
            crashed = bool(every) and self.polls % int(every) == 0
            dm_every = (self.sc.get("deadman") or {}).get(sid)
            deadman = bool(dm_every) and self.polls % int(dm_every) == 0
            if crashed:
                self.failures[sid] += 1
            if crashed or deadman:
                self.restarts[sid] += 1
            if deadman:
                self.deadman[sid] += 1
            down = crashed or deadman
            if not down and not sl.idle_ok and self.last_ms is not None:  # the idle sleeve exits when disarmed
                self.uptime_ms[sid] += max(0, now_ms - self.last_ms)
            state = "BACKOFF" if down else ("IDLE_DISARMED" if sl.idle_ok else "RUNNING")
            bots[sid] = {"state": state, "total_failures": self.failures[sid], "live_armed_effective": "0",
                         "last_exit": {"code": 1} if down else None}
            if not self.sc.get("legacy_supervisor"):
                bots[sid].update({"cumulative_uptime_ms": self.uptime_ms[sid], "restarts_total": self.restarts[sid],
                                  "deadman_stops_total": self.deadman[sid],
                                  "last_exit_code": 1 if self.failures[sid] else None})
            if sid in (self.sc.get("stale") or []):
                continue
            rpc_every = (self.sc.get("rpc_error") or {}).get(sid)
            rpc_err = "eth_blockNumber timeout https://rpc.example.invalid/KEY" if rpc_every and \
                self.polls % int(rpc_every) == 0 else None
            quiet = sid in (self.sc.get("quiet") or [])
            opp = 0 if quiet else (self.polls + i) % 4
            lat = (self.sc.get("latency_ms") or {}).get(sid, 120 + (self.polls * 7 + i * 13) % 200)
            status: Dict[str, Any] = {"heartbeat_ms": now_ms, "cycle": self.polls, "liveArmed": False,
                                      "mode": "DISARMED_DRY_RUN_ONLY", "rpcError": rpc_err, "latencyMs": lat}
            if i % 3 == 0:  # cumulative soakMetrics block
                restart_at = self.sc.get("bot_restart_at_poll")
                k = self.polls if not restart_at or self.polls < int(restart_at) else self.polls - int(restart_at) + 1
                since = 1 if not restart_at or self.polls < int(restart_at) else 2
                status["soakMetrics"] = {"schema": self.sc.get("soak_schema", SOAK_METRICS_SCHEMA), "sinceMs": since,
                                         "cyclesTotal": k,
                                         "opportunitiesSeenTotal": 0 if quiet else k * 2,
                                         "simulatedNetProfitUsdMicroTotal": 0 if quiet else str(k * 1_250_000),
                                         "rpcCallsTotal": k * 10, "rpcErrorsTotal": 0, "errorsTotal": 0,
                                         "scanLatencyMs": {"p50": lat // 2, "p95": lat}}
            else:
                status["engines"] = {"x": {"executableCount": opp, "bestNetProfitUsd": f"{opp * 3.75:.2f}"}}
            refuse_all = sid in (self.sc.get("refuse_all") or [])  # the bot's own gate refuses every plan (R-117)
            status["planGate"] = {"evaluatedCount": 0 if quiet else 1 + opp,
                                  "acceptedCount": 0 if quiet or refuse_all else opp}
            if not sl.heartbeat:
                status.pop("heartbeat_ms")
            if sl.loop_heartbeat_max_age_s is not None:  # meme: stamp = last loop iteration, v2 block (no alive flag)
                hung_from = (self.sc.get("hung_loop") or {}).get(sid)
                if not hung_from or self.polls < int(hung_from):
                    self.loop_ms[sid] = now_ms
                status["heartbeat_ms"] = self.loop_ms[sid]
                # the writer still writes and a stale v1 writer would still claim alive: the reader must ignore it
                status["loop"] = {"iterations": self.polls, "lastLoopMs": self.loop_ms[sid], "writtenMs": now_ms,
                                  "alive": True}
            d = paper / sl.state_dir
            d.mkdir(parents=True, exist_ok=True)
            write_atomic(d / sl.status_file, json.dumps(status, sort_keys=True))
        sup = {"schema": "apex.fleet_supervisor.status.v1", "clock": "pc_ms",
               "supervisor": {"heartbeat_ms": now_ms, "state": "RUNNING", "fleet_live_armed": armed,
                              "profile": PLANS[self.plan_name]["profile"]},
               "global_halt": {"present": False}, "bots": bots}
        write_atomic(paper / "fleet_supervisor_status.json", json.dumps(sup, sort_keys=True))
        self.last_ms = now_ms
        return None

    def stop(self) -> None:
        self.started = False


# --------------------------------------------------------------------------------------------------- runner
@dataclass
class RunConfig:
    root: Path
    plan: str
    run_dir: Path
    duration_s: int = 86_400
    interval_s: int = 30
    attach: bool = False
    require_build: bool = False
    fake_fleet: bool = False
    resume: bool = False
    thresholds: Thresholds = field(default_factory=Thresholds)
    state_root: Optional[Path] = None  # None: the legacy <root>/state/paper (programmatic callers); the CLI passes one
    require_profit_gate: bool = False
    quiet_market_waivers: Optional[Mapping[str, Any]] = None
    profit_gates: Optional[Mapping[str, Mapping[str, Any]]] = None


def _write_reports(run_dir: Path, report: Mapping[str, Any]) -> None:
    write_atomic(run_dir / "report.json", json.dumps(report, indent=2, sort_keys=True, default=str) + "\n")
    write_atomic(run_dir / "report.md", render_markdown(report))


def run_soak(cfg: RunConfig, *, env: Mapping[str, str], launcher: Any,
             clock_ms: Optional[Callable[[], int]] = None, sleep: Optional[Callable[[float], None]] = None,
             stop_flag: Optional[Callable[[], bool]] = None, preflight_overrides: Optional[Mapping[str, Any]] = None,
             say: Callable[[str], None] = lambda m: print(m, file=sys.stderr)) -> Tuple[int, Dict[str, Any]]:
    """Preflight -> coverage -> start (or attach) -> sample until the window closes -> evaluate. Returns (exit, report)."""
    stop_flag = stop_flag or (lambda: False)
    clock_ms = clock_ms or _now_ms
    sleep = sleep or time.sleep
    run_dir = cfg.run_dir
    rd_problems = run_dir_problems(cfg.root, run_dir)
    if rd_problems:  # refused before anything is written
        say(f"REFUSED: {', '.join(rd_problems)}")
        return EXIT_REFUSED, {"schema": REPORT_SCHEMA, "verdict": "REFUSED", "refusals": rd_problems}
    # Only the harness self-test may scale the window; a real run is judged against the full 24h (evaluate enforces it).
    thresholds = cfg.thresholds.scaled(cfg.duration_s) if cfg.fake_fleet else cfg.thresholds
    run_dir.mkdir(parents=True, exist_ok=True)
    kind = "fake" if cfg.fake_fleet else ("attach" if cfg.attach else getattr(launcher, "kind", "real"))
    pf_kw: Dict[str, Any] = {"state_root": cfg.state_root, "supervisor": kind}
    if kind == "real" and hasattr(launcher, "supports_state_root"):
        pf_kw["supports_state_root"] = launcher.supports_state_root()
    pf_kw.update(dict(preflight_overrides or {}))
    pf = preflight(cfg.root, cfg.plan, env, require_build=cfg.require_build, thresholds=cfg.thresholds, **pf_kw)
    write_atomic(run_dir / "preflight.json", json.dumps(pf, indent=2, sort_keys=True) + "\n")
    if not pf["ok"]:
        say(f"REFUSED: {', '.join(pf['refusals'])}")
        return EXIT_REFUSED, {"schema": REPORT_SCHEMA, "verdict": "REFUSED", "refusals": pf["refusals"]}
    child_env, env_note = build_child_env(env)
    try:
        sup_plan = launcher.plan(PLANS[cfg.plan]["profile"], child_env)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        say(f"REFUSED: supervisor plan unavailable: {_red(str(exc), 200)}")
        return EXIT_REFUSED, {"schema": REPORT_SCHEMA, "verdict": "REFUSED", "refusals": ["SUPERVISOR_PLAN_ERROR"]}
    cov = plan_coverage(cfg.plan, sup_plan)
    write_atomic(run_dir / "coverage.json", json.dumps(cov, indent=2, sort_keys=True) + "\n")
    if not cov["ok"]:
        refusals = [f"COVERAGE:{m}" for m in cov["missing"]] + cov["problems"]
        say(f"REFUSED: {', '.join(refusals)}")
        return EXIT_REFUSED, {"schema": REPORT_SCHEMA, "verdict": "REFUSED", "refusals": refusals}
    samples_path = run_dir / "samples.jsonl"
    prior = load_samples(samples_path) if cfg.resume else []
    if not cfg.resume and samples_path.exists() and samples_path.stat().st_size:
        say("REFUSED: run dir already holds samples; use --resume DIR")
        return EXIT_REFUSED, {"schema": REPORT_SCHEMA, "verdict": "REFUSED", "refusals": ["RUN_DIR_NOT_EMPTY"]}
    if prior and prior[0].get("plan") != cfg.plan:
        say("REFUSED: --resume run dir belongs to another plan")
        return EXIT_REFUSED, {"schema": REPORT_SCHEMA, "verdict": "REFUSED", "refusals": ["RESUME_PLAN_MISMATCH"]}
    meta: Dict[str, Any] = {"plan": cfg.plan, "profile": PLANS[cfg.plan]["profile"], "attach": cfg.attach,
                            "fake_fleet": cfg.fake_fleet, "duration_s": cfg.duration_s, "interval_s": cfg.interval_s,
                            "child_env": env_note, "resumed_from_samples": len(prior), "abort_reason": None,
                            "state_root": str(cfg.state_root if cfg.state_root is not None else live_paper_root(cfg.root)),
                            "require_profit_gate": bool(cfg.require_profit_gate),
                            "harness_version": VERSION}
    if cfg.attach:
        meta["attach_note"] = ("attach mode: the running supervisor's environment is not under this tool's control; "
                               "the DISARMED invariant is still checked on every sample")
    write_atomic(run_dir / "meta.json", json.dumps(meta, indent=2, sort_keys=True) + "\n")
    launcher.start(PLANS[cfg.plan]["profile"], child_env)
    t0 = prior[0]["t_ms"] if prior else clock_ms()
    seq = (prior[-1]["seq"] + 1) if prior else 0
    deadline = t0 + cfg.duration_s * 1000
    samples: List[Dict[str, Any]] = list(prior)
    try:
        while True:
            now = clock_ms()
            exit_code = launcher.poll(now)
            sample = take_sample(cfg.root, cfg.plan, seq, now, cfg.thresholds, supervisor_exit=exit_code,
                                 state_root=cfg.state_root)
            append_durable(samples_path, sample)
            samples.append(sample)
            seq += 1
            if sample["armed_violations"]:
                meta["abort_reason"] = "ARMED_DURING_SOAK:" + ",".join(sample["armed_violations"])
                say(f"ABORT: {meta['abort_reason']}")
                break
            if exit_code is not None and not cfg.attach:
                meta["abort_reason"] = f"SUPERVISOR_EXITED:{exit_code}"
                say(f"ABORT: {meta['abort_reason']}")
                break
            if now >= deadline:
                break
            if stop_flag():
                meta["abort_reason"] = "STOPPED_BY_OPERATOR"
                break
            if seq % 20 == 0:
                interim = evaluate(
                    samples,
                    cfg.plan,
                    interval_s=cfg.interval_s,
                    thresholds=thresholds,
                    meta=meta,
                    quiet_market_waivers=cfg.quiet_market_waivers,
                    require_profit_gate=cfg.require_profit_gate,
                    profit_gates=cfg.profit_gates,
                )
                _write_reports(run_dir, interim)
            sleep(max(0.0, min(cfg.interval_s, (deadline - clock_ms()) / 1000)))
    finally:
        launcher.stop()
    report = evaluate(
        samples,
        cfg.plan,
        interval_s=cfg.interval_s,
        thresholds=thresholds,
        meta=meta,
        quiet_market_waivers=cfg.quiet_market_waivers,
        require_profit_gate=cfg.require_profit_gate,
        profit_gates=cfg.profit_gates,
    )
    _write_reports(run_dir, report)
    say(f"verdict {report['verdict']} -> {run_dir / 'report.json'}")
    return (EXIT_OK if report["verdict"] in (V_PASS, V_WARN) else EXIT_FAILED), report


# --------------------------------------------------------------------------------------------------- merge
def merge_reports(reports: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """14-sleeve Stage 1 matrix from one or more run reports (the latest complete report wins per sleeve)."""
    ok = {V_PASS, V_WARN}
    best: Dict[str, Dict[str, Any]] = {}
    for rep in sorted(reports, key=lambda r: r.get("ended_utc") or ""):
        if rep.get("schema") != REPORT_SCHEMA or "sleeves" not in rep:
            continue
        fake = bool((rep.get("meta") or {}).get("fake_fleet")) or rep.get("soak_evidence") == EVIDENCE_SELF_TEST
        window = _int_or_none(rep.get("window_s")) or 0
        for sid, s in rep["sleeves"].items():
            arm_ok = s["arm_eligible"] if isinstance(s.get("arm_eligible"), bool) else (
                s["verdict"] in ok and not bool(s.get("opportunity_starved"))
            )
            best[sid] = {
                "verdict": s["verdict"],
                "plan": rep["plan"],
                "ended_utc": rep.get("ended_utc"),
                "window_s": rep.get("window_s"),
                "fake_fleet": fake,
                # a window under 24h is never soaked, whatever verdict its (possibly scaled) report carries
                "soaked": not fake and window >= SOAK_MIN_DURATION_S,
                "arm_eligible": arm_ok,
                "opportunity_starved": bool(s.get("opportunity_starved")),
            }
    matrix = {sid: best.get(sid, {"verdict": V_NOT_SOAKED, "soaked": False, "arm_eligible": False, "opportunity_starved": False})
              for sid in SLEEVE_BY_ID}
    paths = {}
    for name, sids in ARMING_PATHS.items():
        missing = [s for s in sids if matrix[s]["verdict"] not in ok or not matrix[s]["soaked"]
                   or not matrix[s].get("arm_eligible", True)]
        fake = any(matrix[s].get("fake_fleet") for s in sids)
        paths[name] = {"ready_for_owner_arming_review": not missing and not fake, "blocking_sleeves": missing,
                       "fake_fleet_evidence": fake}
    complete = all(v["verdict"] in ok and v["soaked"] for v in matrix.values())
    all_arm_eligible = all(v["verdict"] in ok and v["soaked"] and v.get("arm_eligible", True) for v in matrix.values())
    return {"schema": MATRIX_SCHEMA, "version": VERSION, "sleeves": matrix, "arming_paths": paths,
            "stage1_all_14_soaked": complete,
            "stage1_all_14_arm_eligible": all_arm_eligible,
            "note": "A PASS is evidence for the owner's arming review, never an arming action. Fake-fleet runs, "
                    f"windows under {SOAK_MIN_DURATION_S} s, and unwaived {OPPORTUNITY_STARVED} sleeves never count."}


# --------------------------------------------------------------------------------------------------- CLI
def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m apex.stage1_dry_run_soak",
                                description="Stage 1 DISARMED 24h dry-run soak orchestrator (Lane A, read-only).")
    sub = p.add_subparsers(dest="cmd", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    common.add_argument("--plan", choices=sorted(PLANS), required=True)
    common.add_argument("--state-root", default=None,
                        help="paper state root of this soak (default <root>/state/soak/stage1/paper_state; the checkout's "
                             "own state/paper only with a SOAK_ROOT marker in it)")
    common.add_argument("--require-build", action="store_true",
                        help="treat missing mev_bot node_modules / artifact / apex-napi addon as blockers")
    pf = sub.add_parser("preflight", parents=[common])
    pf.add_argument("--json", action="store_true")
    run = sub.add_parser("run", parents=[common])
    run.add_argument("--duration-s", type=int, default=86_400)
    run.add_argument("--interval-s", type=int, default=30)
    run.add_argument("--attach", action="store_true", help="sample an already running supervisor (systemd/Docker)")
    run.add_argument("--run-dir", default=None)
    run.add_argument("--resume", default=None, help="continue an interrupted run in this run dir")
    run.add_argument("--fake-fleet", action="store_true",
                     help="harness self-test: offline fake supervisor + sleeves in an isolated root under the run dir")
    run.add_argument("--node", default="node")
    run.add_argument("--require-profit-gate", action="store_true",
                     help="fail unwaived OPPORTUNITY_STARVED sleeves and failing profit gates with exit 1")
    run.add_argument("--quiet-market-waivers", default=None,
                     help="JSON file mapping sleeve_id -> owner-signed quiet-market waiver")
    ev = sub.add_parser("evaluate")
    ev.add_argument("run_dir")
    ev.add_argument("--require-profit-gate", action="store_true",
                    help="fail unwaived OPPORTUNITY_STARVED sleeves and failing profit gates with exit 1")
    ev.add_argument("--quiet-market-waivers", default=None,
                    help="JSON file mapping sleeve_id -> owner-signed quiet-market waiver")
    mg = sub.add_parser("merge")
    mg.add_argument("reports", nargs="+")
    mg.add_argument("--out", default=None)
    return p


def _load_waivers_arg(raw_path: Optional[str]) -> Tuple[Optional[Mapping[str, Any]], Optional[str]]:
    if not raw_path:
        return None, None
    obj, state, _ = read_json_file(Path(raw_path))
    if state != "OK" or not isinstance(obj, Mapping):
        return None, f"QUIET_MARKET_WAIVERS_INVALID:{state}"
    return obj, None


def main(argv: Optional[Sequence[str]] = None, env: Optional[Mapping[str, str]] = None) -> int:
    args = _parser().parse_args(argv)
    env = dict(os.environ if env is None else env)
    if args.cmd == "preflight":
        root = Path(args.root).resolve()
        sr = Path(args.state_root).resolve() if args.state_root else default_state_root(root)
        rep = preflight(root, args.plan, env, require_build=args.require_build, state_root=sr)
        if args.json:
            print(json.dumps(rep, indent=2, sort_keys=True))
        else:
            for c in rep["checks"]:
                print(f"{c['status']:5} {c['check']:22} {c['detail']}")
            print("OK" if rep["ok"] else "REFUSED: " + ", ".join(rep["refusals"]))
        return EXIT_OK if rep["ok"] else EXIT_REFUSED
    if args.cmd == "run":
        if args.duration_s < 1 or args.interval_s < 1 or args.interval_s > args.duration_s:
            print("usage: --duration-s and --interval-s must be >= 1 and interval <= duration", file=sys.stderr)
            return EXIT_REFUSED
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        root = Path(args.root).resolve()
        run_dir = Path(args.resume or args.run_dir or root / "state" / "soak" / "stage1" / f"{args.plan}_{stamp}")
        rd_problems = run_dir_problems(root, run_dir)  # against the real checkout, before a fake root replaces it
        if rd_problems:
            print("REFUSED: " + ", ".join(rd_problems), file=sys.stderr)
            return EXIT_REFUSED
        overrides: Dict[str, Any] = {}
        if args.fake_fleet:
            root = run_dir / "fake_root"
            root.mkdir(parents=True, exist_ok=True)
        state_root = Path(args.state_root).resolve() if args.state_root else default_state_root(root)
        if args.fake_fleet:
            launcher: Any = FakeFleetLauncher(root, args.plan, state_root=state_root)
            overrides = {"build": False}
        else:
            launcher = NodeSupervisorLauncher(root, run_dir, node_bin=args.node, attach=args.attach,
                                              state_root=state_root)
        stop = {"flag": False}

        def _on_signal(signum, _frame):  # pragma: no cover - signal delivery
            stop["flag"] = True

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _on_signal)
            except (ValueError, OSError):  # pragma: no cover
                pass
        waivers, w_err = _load_waivers_arg(args.quiet_market_waivers)
        if w_err:
            print(f"REFUSED: {w_err}", file=sys.stderr)
            return EXIT_REFUSED
        cfg = RunConfig(root=root, plan=args.plan, run_dir=run_dir, duration_s=args.duration_s,
                        interval_s=args.interval_s, attach=args.attach, require_build=args.require_build,
                        fake_fleet=args.fake_fleet, resume=bool(args.resume), state_root=state_root,
                        require_profit_gate=bool(args.require_profit_gate), quiet_market_waivers=waivers)
        code, _ = run_soak(cfg, env=env, launcher=launcher, stop_flag=lambda: stop["flag"],
                           preflight_overrides=overrides)
        return code
    if args.cmd == "evaluate":
        waivers, w_err = _load_waivers_arg(args.quiet_market_waivers)
        if w_err:
            print(f"REFUSED: {w_err}", file=sys.stderr)
            return EXIT_REFUSED
        run_dir = Path(args.run_dir)
        meta_obj, _, _ = read_json_file(run_dir / "report.json")
        meta = (meta_obj or {}).get("meta") if isinstance(meta_obj, Mapping) else None
        if not meta:
            meta_file, _, _ = read_json_file(run_dir / "meta.json")
            meta = meta_file if isinstance(meta_file, Mapping) else {}
        plan = meta.get("plan")
        samples = load_samples(run_dir / "samples.jsonl")
        if plan not in PLANS:
            plan = samples[0]["plan"] if samples else None
        if plan not in PLANS:
            print("no samples / plan in run dir", file=sys.stderr)
            return EXIT_REFUSED
        rep = evaluate(samples, plan, interval_s=int(meta.get("interval_s", 30)),
                       thresholds=(Thresholds().scaled(int(meta.get("duration_s", SOAK_MIN_DURATION_S)))
                                   if meta.get("fake_fleet") else Thresholds()), meta=meta,
                       quiet_market_waivers=waivers,
                       require_profit_gate=bool(args.require_profit_gate or meta.get("require_profit_gate")))
        _write_reports(run_dir, rep)
        print(render_markdown(rep))
        return EXIT_OK if rep["verdict"] in (V_PASS, V_WARN) else EXIT_FAILED
    if args.cmd == "merge":
        reps = []
        for f in args.reports:
            obj, state, _ = read_json_file(Path(f))
            if state == "OK":
                reps.append(obj)
        mx = merge_reports(reps)
        text = json.dumps(mx, indent=2, sort_keys=True) + "\n"
        if args.out:
            write_atomic(Path(args.out), text)
        print(text)
        return EXIT_OK if mx["stage1_all_14_soaked"] else EXIT_FAILED
    return EXIT_REFUSED  # pragma: no cover


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
