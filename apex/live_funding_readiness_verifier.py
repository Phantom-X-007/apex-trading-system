"""Read-only pre-funding verification gate for the live Hyperliquid account (Wave 36-C, Lane A).

The owner provisions gas-only wallets and private RPCs first, then funds Hyperliquid and yield rails ($10k-$30k+). This gate says,
from local evidence only, which of three stages could be put in front of the owner and which cannot, and audits all 21 order-path
switches of ``apex/live/oms_switches.py`` without touching them.

Stages
    1. Zero-collateral atomic, gas only. Needs a clean security audit and operational plane isolation. Hyperliquid dry runs, OMS
       switches and testnet loops do not gate it: no Hyperliquid account funds are involved. Per-module launch evidence (private RPC,
       gas reserve, executor seal, disarmed soak) comes from ``apex.zero_collateral_golive_readiness`` and is not re-verified here.
    2. Delta-neutral yield. Research and shadow only today: no live-capable execution path exists for it, so this gate never reports
       it launchable.
    3. Funded Hyperliquid core. Needs every check below. "First dollar" requires the Tier 1 switches ON; the $10k-$30k step also
       requires Tier 2.

Wave 38-B adds a pre-account split. Checks the repository can prove alone are engineering checks; the account facts, the
dry run's per-coin leverage read and the OMS sign-offs wait on the owner's real Hyperliquid account. A sealed
``state/pre_account_verification_receipt.json`` may supply the security audit and operational isolation facts when the caller
supplies none. The receipt is verified (schema, posture, provenance, disarmed, age, SHA-256) and is never trusted otherwise.

Verdicts are ordered FAIL > UNVERIFIED > OWNER_ACTION > PASS per check. A stage is READY_FOR_OWNER_REVIEW at best. This module never
authorizes capital, never arms mainnet and never edits a switch: ``authorizes_capital`` is always False.

Safety contract
    * Pure Lane A. It does not import ``apex.live`` (or any runtime module). ``oms_switches.py`` and the constants it needs from
      ``stack_exec.py``, ``mainnet.py`` and ``execution.py`` are read as source text and parsed with ``ast``, never imported or run.
    * ``state/mainnet/ARMED`` is only stat-ed, never opened. No ``.env``, key file or launcher script is read. Files are read only when
      they are regular, unaliased, size-capped and strict JSON (duplicate keys, NaN and Infinity are rejected).
    * Every output string comes from this module's catalog. Telemetry contributes typed, bounded values only (booleans, integers,
      Decimals, fixed codes). Addresses are compared in memory and discarded. Hex addresses, Base58 strings, URLs and host paths
      are redacted from any string as a second line of defence.
    * Money and limits are ``decimal.Decimal``. Floats appear only if the caller passes them in, and are converted from their
      shortest representation. The snapshot hash (``snapshot_sha256``) covers sorted compact ASCII JSON, with Decimals encoded as
      strings and the seal omitted. Use a fixed ``now_ms`` to reproduce a snapshot.

The three-plane rule (docs/INTAFACED_APEX.md section 4): APEX's unified-mode trading account stays separate from Intafaced's
standard-mode builder-fee address; APEX never reads customer orders and holds no customer funds.

W65 R-103 (audit ISO-4): two different address strings can be one Hyperliquid entity, so C04 also needs the public linkage of
the APEX trading master: ``userRole`` (a plain user, not a sub-account, agent or vault), ``subAccounts`` (none beyond an
owner-listed ``expected_sub_accounts``), ``extraAgents`` (none beyond the configured API wallet ``agent_address``),
``approvedBuilders`` (none), and the builder's own ``userRole`` (a plain user, not linked to the APEX master). The library reads
them only through an injected ``linkage_reader`` and never opens a socket; the CLI builds one from a captured
``apex.hl_linkage_capture.v1`` file (``--hl-linkage``, read like every other evidence file, at most 24 hours old).
Without a reader, or with an unreadable answer, those facts stay UNVERIFIED and C04 cannot PASS. It reads APEX's own linkage
only: it never asks who else approved a builder.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import hmac
import json
import os
import re
import stat
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Mapping, NamedTuple, Sequence

SCHEMA = "apex.live_funding_readiness.v1"
PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"

# ---------------------------------------------------------------------------------------------------------------- statuses
PASS = "PASS"
FAIL = "FAIL"
UNVERIFIED = "UNVERIFIED"
OWNER_ACTION = "OWNER_ACTION"
_ORDER = (FAIL, UNVERIFIED, OWNER_ACTION, PASS)

BLOCKED = "BLOCKED_BY_FAILED_CHECK"
NEEDS_EVIDENCE = "UNVERIFIED_MISSING_EVIDENCE"
HOLD_OWNER = "HOLD_OWNER_APPROVAL"
READY_FOR_OWNER = "READY_FOR_OWNER_REVIEW"
RESEARCH_ONLY = "RESEARCH_ONLY_NOT_LAUNCHABLE"
_VERDICT_BY_STATUS = {FAIL: BLOCKED, UNVERIFIED: NEEDS_EVIDENCE, OWNER_ACTION: HOLD_OWNER, PASS: READY_FOR_OWNER}

# --------------------------------------------------------------------------------------------------------- policy numbers
PILOT_CAP_USD_MAX = Decimal("30000")        # owner-approved pilot ceiling; mainnet.HARD_CAP_USD (250,000) is only the code ceiling
TIER2_FROM_USD = Decimal("10000")           # the step at which Tier 2 switches must already be ON
MAX_DD_LIMIT = Decimal("0.10")
MAX_DAY_LIMIT = Decimal("0.03")
NET_XYZ_CAP_EXPECTED = Decimal("0.10")
FADE_STEP_1_SHARE = Decimal("0.25")
MAX_GROSS_LIMIT = Decimal("2.0")
MAX_COIN_LIMIT = Decimal("0.05")
CAP_TOLERANCE = Decimal("0.000001")

_SECOND_MS = 1000
_HOUR_MS = 3_600_000
DRY_RUN_MAX_AGE_MS = 24 * _HOUR_MS
FUTURE_TOLERANCE_MS = 60 * _SECOND_MS
# Freshness windows for the four testnet-side loops. They are this gate's policy, not the loops' own cadence.
RUNNER_MAX_AGE_MS = {
    "stack_testnet": 2 * _HOUR_MS,
    "fast_watch": 30 * 60 * _SECOND_MS,
    "quiet_alert": 15 * 60 * _SECOND_MS,
    "twin_exec": 2 * _HOUR_MS,
}

RECEIPT_SCHEMA = "apex.pre_account_verification_receipt.v1"
RECEIPT_PROVENANCE = "OPERATOR_DRY_RUN"
RECEIPT_MAX_AGE_MS = 24 * _HOUR_MS
ACTIVE_RUNNER_PASS_STATUSES = ("traded", "resized", "ok", "flattened")

_MAX_JSON_BYTES = 4 * 1024 * 1024
_MAX_SOURCE_BYTES = 4 * 1024 * 1024
_SHA256 = re.compile(r"[0-9a-f]{64}")
_RUNNER_NAME = re.compile(r"[a-z0-9_]{1,40}")
_EVM_ADDRESS = re.compile(r"0x[0-9a-f]{40}")

CORE_FILES: tuple[str, ...] = (
    "apex/live/mainnet.py", "apex/live/stack_testnet.py", "apex/live/stack_exec.py", "apex/live/hl_core_exec.py",
    "apex/live/order_gate.py", "apex/live/inflight.py", "apex/live/reconcile.py", "apex/live/exch_stops.py",
    "apex/live/dynamic.py", "apex/live/restart_on_boot.py", "apex/desk/execution.py", "apex/ratelimit.py",
    "apex/risk_guardrails.py", "apex/fsutil.py", "apex/fund/ledger.py", "apex/fund/ledger_verify.py",
)
OMS_SWITCHES_PATH = "apex/live/oms_switches.py"
_STACK_EXEC = "apex/live/stack_exec.py"
_MAINNET = "apex/live/mainnet.py"
_EXECUTION = "apex/desk/execution.py"

TIER_1 = "TIER_1_ON_BEFORE_FIRST_FUNDED_DOLLAR"
TIER_2 = "TIER_2_ON_BEFORE_10K_30K_STEP"
KEEP_OFF = "KEEP_OFF"

# Switches the verifier knows about outside the 21: absent means off, present is reported but never counted.
OPTIONAL_KNOWN_SWITCHES: tuple[str, ...] = ("MAINNET_SPOT_HEDGE",)


class Switch(NamedTuple):
    """One order-path switch, in the order it appears in oms_switches.py."""

    name: str
    tier: str
    scope: str            # MAINNET | MAINNET_AND_TESTNET | TESTNET_ONLY | MULTI_HOST
    guards: str           # what turning it ON protects
    friction: str         # what turning it ON costs: self-sabotage or extraction friction
    friction_level: str   # NONE | LOW | MEDIUM
    drill: str            # the go-live drill that fails if it stays off, or n/a
    runbook: str          # the sign-off in docs/TUESDAY_GO_LIVE_RUNBOOK.md section 2.1
    source: str           # the review or audit item it came from
    requires: tuple[str, ...] = ()


OMS_SWITCH_CATALOG: tuple[Switch, ...] = (
    Switch("FRESH_MID", TIER_1, "MAINNET",
           "Orders priced from an allMids read about 2 minutes old in a long pass; a close can miss its fill band after a fall of more than 0.5 percent.",
           "One extra allMids read (weight 2 of 1,200 a minute) every 2 to 8 orders. If no new price can be read an opening is skipped and retried next pass, never a loss; a close keeps the old price as today.",
           "LOW", "DR6", "ON", "OMS review M1"),
    Switch("EXIT_BAND", TIER_1, "MAINNET",
           "A drawdown flatten or operator FLATTEN that fills nothing when market makers pull quotes past 50 bp.",
           "Only a flatten's reduce-only closes widen, 0.5 then 2 then 5 percent, one step per 15 minutes in which under half of the open gross closed. Up to 5 percent slippage on that notional is the price of getting flat. Openings and every other reduction keep the 0.5 percent band.",
           "LOW", "DR6", "ON", "Risk committee 1.3, audit E12"),
    Switch("FUNDING_STOP_BY_LEVERAGE", TIER_1, "MAINNET_AND_TESTNET",
           "Funding bleed at 3x to 5x carry: the 1x funding stop drains k times the equity at k times carry (about 5 percent a day at 5x with no stop firing).",
           "The stop threshold is divided by the pass's carry multiplier (never below 1x), so every covered leg, unlevered ones included, stops earlier than in the 1x backtest. Expect more funding-stop exits in noisy funding weeks; watch the stop-out count for the first two weeks.",
           "MEDIUM", "DR7", "ON", "Risk committee guardrail 3, audit section 5"),
    Switch("TRANSFER_ADJUST", TIER_1, "MAINNET",
           "A withdrawal read as a trading loss (a 3 percent withdrawal flattens the book) and a deposit masking a real loss.",
           "One extra ledger read per pass; a sticky trip is never cleared. It must be ON before the first deposit step of a staged funding plan, or each step moves the risk baseline the wrong way.",
           "LOW", "DR3, DR4", "ON", "Audit E09"),
    Switch("FOREIGN_WATERMARK", TIER_1, "MAINNET",
           "Foreign fills unseen after a PC outage longer than the 6 hour look-back, and a read error silently treated as no fills.",
           "Fails closed: when fills are unreadable the pass holds (limits only, no new openings). Applies the measured PC clock skew, so clock sync must be healthy or the watermark is wrong.",
           "LOW", "DR5", "ON", "Audit E17 and L3"),
    Switch("MARGIN_INCLUDE_ORDER", TIER_1, "MAINNET_AND_TESTNET",
           "The margin ceiling checked before adding the order's own margin, so the last order of a pass can breach the 80 percent ceiling.",
           "An opening whose own margin would pass the ceiling is skipped as a margin skip and retried at the next full pass; a book built right up to the ceiling may leave its last order unsent. Reductions are never blocked.",
           "LOW", "n/a", "owner call", "OMS review M2"),
    Switch("SUBMIN_VENUE_SKIP", TIER_1, "MAINNET",
           "A sub-$10 opening after venue rounding counted as a failed order, which fails dry runs and readiness at small caps.",
           "None on capital: that order was never sendable. It removes false failure counts, which matters for any small staged pilot.",
           "NONE", "n/a", "owner call", "OMS review M7"),
    Switch("FOREIGN_HALT_REDUCE", TIER_1, "MAINNET",
           "Two armed machines running the same pass and HALT then freezing the book doubled.",
           "Runs an only-reduce pass after a foreign-fill HALT: reductions only, it never opens. It cannot fire with one armed host.",
           "NONE", "DR5", "ON", "Audit E10"),
    Switch("STAGGER_FULL_PASS", KEEP_OFF, "MULTI_HOST",
           "Two armed hosts running their hourly full pass in the same minute.",
           "Delays this host's hourly pass by a deterministic 0 to 19 minutes after the :25 start, so targets act on older prices than the registered timing, with no benefit while one host is armed. Use it only while two armed hosts must coexist; the better fix is to disarm one first.",
           "MEDIUM", "n/a", "owner call", "Audit E10"),
    Switch("OWNED_RETRY", KEEP_OFF, "TESTNET_ONLY",
           "Late-listed testnet fills making save_owned refuse and mark a pass unsnapshotted.",
           "Testnet only: zero mainnet capital effect. ON adds up to three 2 second waits on a mismatched pass. Changing it needs a restart of the active testnet twin, so do it only at a planned restart or the 24 hour soak clock resets.",
           "LOW", "n/a", "testnet only", "DST-1"),
    Switch("PRUNE_ACCOUNTED_FILLS", KEEP_OFF, "TESTNET_ONLY",
           "owned.json on the testnet copy growing past 5,000 fill ids.",
           "Testnet housekeeping: zero mainnet capital effect. It changes the testnet state file's contents, so leave it OFF until a planned testnet restart.",
           "LOW", "n/a", "owner call", "OMS review M6"),
    Switch("TESTNET_HALT_PER_ORDER", KEEP_OFF, "TESTNET_ONLY",
           "The testnet copy not checking HALT before each opening order, as mainnet does.",
           "Testnet only: zero mainnet capital effect. It closes a testnet-to-mainnet parity gap that this gate reports; there is no capital reason to hurry, so take it at the next planned testnet restart.",
           "LOW", "n/a", "testnet only", "OMS review L2"),
    Switch("CYCLE_ID_SUFFIX", TIER_2, "MAINNET",
           "A second intended pass in the same UTC hour (late start, partial retry, handoff, readmit) reusing the hour's cycle id and client order ids, so the venue drops the repeats and the book stalls short of target.",
           "Changes how client order ids are formed. The failure it fixes is a missed order (the safe side); a mistake in it could double-send (the risk side). Prove no duplicate cloid across a testnet soak, then turn it ON before the $10k to $30k step.",
           "MEDIUM", "n/a", "owner call", "DST-4"),
    Switch("TURNOVER_ALLOW_EXITS", TIER_1, "MAINNET_AND_TESTNET",
           "A turnover hold blocking due exits such as the weekend fade exit and the funding stop.",
           "Only lets due exits through on a non-paused hold and keeps the hold reason. It never opens anything.",
           "NONE", "n/a", "owner call", "OMS review M5"),
    Switch("FLATTEN_WITHOUT_HYPE", TIER_1, "MAINNET",
           "FLATTEN or an unhedged halt blocked with no HYPE price when HYPE is missing from the mid feed.",
           "None: it only matters for a book that holds no spot HYPE.",
           "NONE", "DR6", "ON", "OMS review L1"),
    Switch("BAK_TRIP_STICKY", TIER_1, "MAINNET_AND_TESTNET",
           "A trip written to risk.json.bak but not yet to risk.json (crash or locked replace) read as untripped.",
           "Fails toward flat, never toward open. After a trip the reset must leave risk.json.bak untripped as well, or a hand-edited risk.json alone can still read as tripped.",
           "LOW", "DR3", "ON", "OMS review L7"),
    Switch("DAY_STOP_ACROSS_GAP", TIER_1, "MAINNET_AND_TESTNET",
           "A loss taken while the PC is off (about 13:00 to 01:30 UTC most nights) never judged against the 3 percent day stop; 6 percent in 12.5 hours did not trip.",
           "More trips after PC-off nights: a 3 percent loss spread over a gap now flattens and holds flat until the owner resets, the same limit that already applies inside an uninterrupted day. An always-on host removes most of it. Needs TRANSFER_ADJUST ON, or a withdrawal made during the gap trips the book.",
           "MEDIUM", "DR3", "ON", "Day stop across a PC outage, review 2026-11-23", ("TRANSFER_ADJUST",)),
    Switch("CARRY_NET_CAPS", TIER_2, "MAINNET_AND_TESTNET",
           "Carry net dollar and net alt exposure left uncapped (net -0.56 at 5x).",
           "Changes target weights: clamps carry net dollar and net alts to 0.25 each before the margin fit, so the carry sleeve holds less than the registered uncapped book and its return can fall. Compare held weights and P&L on the testnet twin first, then turn it ON before the $10k to $30k step.",
           "MEDIUM", "DR7", "ON", "Guardrail B6"),
    Switch("STEPPED_REENTRY", TIER_2, "MAINNET_AND_TESTNET",
           "A flat book held flat indefinitely under the turnover cap after a flatten or cold start.",
           "Scales the first move to 95 percent of the turnover cap, so a re-entry takes several passes and exposure lags the signal after a flatten. It only shrinks moves; it never adds exposure beyond the targets.",
           "MEDIUM", "n/a", "owner call", "Guardrail B8"),
    Switch("CANONICAL_SPOT_ONLY", TIER_2, "MAINNET_AND_TESTNET",
           "A non-canonical or depegged spot pair picked as the spot leg (XMR1 fell 99.86 percent on 2026-11-20).",
           "Changes the spot-perp data universe: non-canonical pairs and pairs beyond 5 percent spot-perp basis are dropped, so a legitimate high-volume non-canonical pair is lost. Compare the filtered pair list with the unfiltered one for a week, then turn it ON before the $10k to $30k step.",
           "LOW", "DR7", "ON", "Guardrail S10"),
    Switch("PARTIAL_ACCOUNT_READ", TIER_1, "MAINNET",
           "One failed side read (approved agents, builder dex, spot outside a unified account) blocking the owner's FLATTEN, leaving a 20 percent fall untripped.",
           "While a side read fails the pass holds (limits only, nothing opens) and the owner is told; builder-dex positions are closed at the next pass that reads them. Fails toward not opening.",
           "LOW", "DR6", "ON", "Review 2026-11-23"),
)
CATALOG_NAMES: tuple[str, ...] = tuple(s.name for s in OMS_SWITCH_CATALOG)
_CATALOG = {s.name: s for s in OMS_SWITCH_CATALOG}
TIER_1_NAMES = tuple(s.name for s in OMS_SWITCH_CATALOG if s.tier == TIER_1)
TIER_2_NAMES = tuple(s.name for s in OMS_SWITCH_CATALOG if s.tier == TIER_2)
KEEP_OFF_NAMES = tuple(s.name for s in OMS_SWITCH_CATALOG if s.tier == KEEP_OFF)

# --------------------------------------------------------------------------------------------------------- reason catalog
REASON_TEXT: dict[str, str] = {
    "FILE_ABSENT": "A required file is not present.",
    "FILE_UNSAFE": "A file was skipped because it is aliased, a hard link, a special file or outside the repository.",
    "FILE_OVERSIZED": "A file exceeded the read limit and was skipped.",
    "FILE_UNREADABLE": "A file could not be read or decoded.",
    "SOURCE_SYNTAX_ERROR": "A source file does not parse.",
    "CORE_FILE_MISSING": "One or more of the 16 Lane B core files is missing or unreadable.",
    "CORE_MANIFEST_DRIFT": "The core file manifest differs from the pinned digest.",
    "CORE_MANIFEST_UNPINNED": "No pinned core manifest digest was supplied; the digest is reported for the owner to record.",
    "SECURITY_AUDIT_NOT_SUPPLIED": "No security audit result was supplied.",
    "SECURITY_AUDIT_SHAPE": "The security audit result does not have the expected 7 checks.",
    "SECURITY_AUDIT_FAILED": "The security audit reports a failed check or a violation.",
    "STATE_DIR_ABSENT": "The state directory is not present on this host, so runtime state cannot be verified here.",
    "ARMED_PRESENT": "state/mainnet/ARMED exists. Mainnet must ship disarmed before the funding gate.",
    "ARMED_STAT_ERROR": "state/mainnet/ARMED could not be inspected.",
    "ISOLATION_FACT_MISSING": "A three-plane isolation fact was not supplied.",
    "ISOLATION_VIOLATED": "A three-plane isolation fact is violated.",
    "ADDRESSES_IDENTICAL": "The APEX trading address and the Intafaced builder address are the same.",
    "ADDRESS_INVALID": "An address was supplied in an unusable form.",
    "LINKAGE_UNVERIFIED": "A Hyperliquid entity-linkage fact (userRole, subAccounts, extraAgents, approvedBuilders) was not read or was unreadable.",
    "LINKAGE_VIOLATED": "Hyperliquid links the APEX trading master to another entity: a builder approval, an unexpected sub-account, vault or agent, or the builder address.",
    "BUILDER_FEE_STATIC_UNVERIFIED": "The static builder-fee setting could not be read from the source.",
    "RUNNER_MISSING": "A testnet-side loop has no readable status.",
    "RUNNER_STALE": "A testnet-side loop status is older than its freshness window.",
    "RUNNER_TIMESTAMP_INVALID": "A testnet-side loop status has no valid timestamp.",
    "RUNNER_UNHEALTHY": "A testnet-side loop reports an unhealthy, refused, halted or disconnected state.",
    "RUNNER_TWIN_MISMATCH": "The twin execution loop reports that its book does not match the venue.",
    "RUNNER_NAME_INVALID": "The configured runner name is not usable for a status path.",
    "RUNNER_LAST_RUN_FAILED": "The active testnet runner's last pass recorded failed orders or an unrecognised status.",
    "DRY_RUN_ABSENT": "No dry run record is present.",
    "DRY_RUN_UNREADABLE": "The dry run record is unreadable or malformed.",
    "DRY_RUN_TIMESTAMP_INVALID": "The dry run has no valid timestamp, or it is in the future.",
    "DRY_RUN_STALE": "The dry run is older than 24 hours.",
    "DRY_RUN_NOT_OK": "The dry run did not record ok = true.",
    "DRY_RUN_PREVIEW_ONLY": "The dry run was a preview with shares not approved.",
    "DRY_RUN_ZERO_ORDERS": "The dry run recorded no orders.",
    "DRY_RUN_FAILED_ORDERS": "The dry run recorded failed orders.",
    "DRY_RUN_HELD_BACK": "The dry run held back orders.",
    "DRY_RUN_AWAITING_ACCOUNT_ADDRESS_LEVERAGE": "The dry run is fresh with zero failed orders; orders were held back only because no Hyperliquid account address is connected, so per-coin leverage fell back to 1x.",
    "PRE_ACCOUNT_RECEIPT_STALE": "The pre-account verification receipt is older than 24 hours.",
    "PRE_ACCOUNT_RECEIPT_INVALID": "The pre-account verification receipt failed verification and was not used.",
    "PRE_ACCOUNT_RECEIPT_CHECK_FAILED": "The verified pre-account receipt reports this check as not passing.",
    "DRY_RUN_CAP_MISMATCH": "The dry run cap differs from the configured cap.",
    "CONFIG_ABSENT": "No mainnet config is present, so cap and limits are unverified here.",
    "CAP_INVALID": "cap_usd is missing, non-finite or not positive.",
    "CAP_ABOVE_PILOT": "cap_usd is above the 30,000 dollar pilot ceiling.",
    "MAX_DD_ABOVE_LIMIT": "max_dd is above 10 percent or not usable.",
    "MAX_DAY_ABOVE_LIMIT": "max_day is above 3 percent or not usable.",
    "EXCH_STOPS_OFF": "Exchange stops are not enabled in the config; the runbook requires them for DR3.",
    "CODE_CONSTANT_MISSING": "A required code constant was not found in the source.",
    "NET_XYZ_CAP_CHANGED": "NET_XYZ_CAP is not 0.10.",
    "FADE_STEP_1_CHANGED": "The weekend fade default step is not Step 1 at 25 percent of scored size.",
    "MAX_GROSS_ABOVE_LIMIT": "MAX_GROSS is above 2.0.",
    "MAX_COIN_ABOVE_LIMIT": "MAX_COIN is above 5 percent.",
    "DEFAULT_LIMIT_ABOVE": "A shipped default for max_dd or max_day is above its limit.",
    "OMS_FILE_MISSING": "apex/live/oms_switches.py is missing.",
    "OMS_SYNTAX_ERROR": "apex/live/oms_switches.py does not parse.",
    "OMS_SWITCH_MISSING": "A catalogued switch is missing from the file.",
    "OMS_SWITCH_NOT_BOOLEAN": "A switch is not a boolean literal.",
    "OMS_SWITCH_DUPLICATE": "A switch is assigned more than once.",
    "OMS_SWITCH_UNCLASSIFIED": "The file has a boolean switch this verifier does not classify.",
    "OMS_RUNTIME_IMPORT": "The switch module imports something other than __future__.",
    "OMS_DEPENDENCY_VIOLATED": "DAY_STOP_ACROSS_GAP is ON while TRANSFER_ADJUST is OFF.",
    "OMS_TIER_1_OFF": "Tier 1 switches are still OFF.",
    "OMS_KEEP_OFF_ENABLED": "A Keep OFF switch is ON and needs owner review.",
    "OMS_TIER_2_OFF": "Tier 2 switches are still OFF.",
    "OMS_OPTIONAL_SWITCH_ON": "An optional switch outside the 21 is ON and needs owner review.",
}

REMEDIATION: dict[str, str] = {
    "C01_CORE_FILES_16": "Restore or review the 16 Lane B core files against the approved commit; do not edit them without Lane B approval. Record the core manifest digest at sign-off and pin it with expected_core_manifest_sha256.",
    "C02_SECURITY_AUDIT_7_OF_7": "Run python -m apex.security_audit --root . and fix every violation. The funding gate needs 7 of 7 checks PASS and 0 violations.",
    "C03_MAINNET_DISARMED": "Confirm on the owner host that state/mainnet/ARMED is absent. If it exists, the owner disarms through the Control Center. Arming is an owner-only step after this gate.",
    "C04_THREE_PLANE_ACCOUNT_ISOLATION": "Supply the sanitized account facts: APEX trading account in unified mode, Intafaced builder-fee address in standard mode, and two different addresses. Then capture the public info answers (userRole, subAccounts, extraAgents, approvedBuilders of the APEX master; userRole of the builder) at arm time into an apex.hl_linkage_capture.v1 file and pass it with --hl-linkage: the APEX master must be a plain user with no approved builder, no sub-account or vault, and no agent other than its configured API wallet, and the builder must be an independent user (INTAFACED generates, holds and funds the builder key).",
    "C05_THREE_PLANE_OPERATIONAL_ISOLATION": "Confirm APEX never pays a builder fee, never reads customer orders, and shares no keys, host or state directory with Intafaced or the zero-collateral hosts.",
    "C06_TESTNET_RUNNERS_HEALTH_PARITY": "Bring the testnet twin, fast watch, quiet alert and twin execution loops to a fresh healthy state on the owner host. Do not restart active runners without owner approval.",
    "C07_DRY_RUN_FRESH_PASSING": "Run python -m apex.live.mainnet --dry-run on the owner host at the intended cap_usd with approved shares (it sends nothing). Repeat until it records ok, not preview, at least one order, zero failed, zero held back, within 24 hours.",
    "C08_RISK_LIMITS_AND_STEP_RAMP": "Set cap_usd at or below 30,000, max_dd at or below 10 percent, max_day at or below 3 percent and exch_stops on through the Control Center. Any changed code constant goes back through a Lane B PR.",
    "C09_OMS_SWITCH_STRUCTURE_21": "Repair apex/live/oms_switches.py through a Lane B PR: all 21 switches as boolean literals, no runtime imports, DAY_STOP_ACROSS_GAP only with TRANSFER_ADJUST. If a switch was added on purpose, update this verifier's catalog first.",
    "C10_OMS_TIER_1_SIGNOFF": "Owner signs off the Tier 1 list; a dedicated Lane B PR (lane-b label, under 300 lines) then turns those switches ON. Agents never edit oms_switches.py.",
    "C11_OMS_TIER_2_SCALE_SIGNOFF": "Before cap_usd reaches 10,000 to 30,000: prove no duplicate cloid for CYCLE_ID_SUFFIX across a testnet soak, compare CARRY_NET_CAPS, STEPPED_REENTRY and CANONICAL_SPOT_ONLY on the twin, then enable Tier 2 in a Lane B PR.",
}

# Remediation text for a check that is OWNER_ACTION only because the real account is not connected yet.
ACCOUNT_CONNECTION_REMEDIATION: dict[str, str] = {
    "C07_DRY_RUN_FRESH_PASSING": "Connect the real Hyperliquid account address in the Control Center (state/mainnet/config.json). Then re-run python -m apex.live.mainnet --dry-run so it reads live per-coin leverage; the held-back openings should clear. Nothing is sent.",
}

_TITLES = {
    "C01_CORE_FILES_16": "16 Lane B core files present, parseable and fingerprinted",
    "C02_SECURITY_AUDIT_7_OF_7": "Security audit 7 of 7 PASS with 0 violations",
    "C03_MAINNET_DISARMED": "Mainnet ships disarmed (ARMED absent)",
    "C04_THREE_PLANE_ACCOUNT_ISOLATION": "Three-plane isolation: unified APEX account distinct from the standard-mode builder address",
    "C05_THREE_PLANE_OPERATIONAL_ISOLATION": "Three-plane isolation: no builder fee, no customer orders, no shared keys, host or state",
    "C06_TESTNET_RUNNERS_HEALTH_PARITY": "Testnet loops healthy and in parity (stack_testnet, fast_watch, quiet_alert, twin_exec)",
    "C07_DRY_RUN_FRESH_PASSING": "Mainnet dry run fresh (24 hours or less) and passing",
    "C08_RISK_LIMITS_AND_STEP_RAMP": "Risk limits, pilot cap and weekend fade Step 1",
    "C09_OMS_SWITCH_STRUCTURE_21": "oms_switches.py structure: exactly the 21 catalogued switches",
    "C10_OMS_TIER_1_SIGNOFF": "OMS Tier 1 switches ON before the first funded dollar",
    "C11_OMS_TIER_2_SCALE_SIGNOFF": "OMS Tier 2 switches ON before the 10k to 30k step",
}

STAGE_1_CHECKS = ("C02_SECURITY_AUDIT_7_OF_7", "C05_THREE_PLANE_OPERATIONAL_ISOLATION")
STAGE_3_FIRST_DOLLAR_CHECKS = tuple(c for c in _TITLES if c != "C11_OMS_TIER_2_SCALE_SIGNOFF")
STAGE_3_SCALE_CHECKS = tuple(_TITLES)
STAGE_2_COMMON_CHECKS = ("C02_SECURITY_AUDIT_7_OF_7", "C04_THREE_PLANE_ACCOUNT_ISOLATION",
                         "C05_THREE_PLANE_OPERATIONAL_ISOLATION", "C08_RISK_LIMITS_AND_STEP_RAMP")

_STAGE_1_NOTES = (
    "Hyperliquid dry runs, OMS switches and the testnet loops do not gate Stage 1: it moves no Hyperliquid account funds.",
    "Per-module launch evidence (private RPC, gas reserve, executor seal, disarmed soak) comes from apex.zero_collateral_golive_readiness and is not re-verified here.",
    "Atomic settlement limits principal exposure; failed transactions can still burn gas, so the gas reserve is the worst case.",
)
_STAGE_2_BLOCKERS = (
    "No live-capable delta-neutral execution path exists on the AGENTS.md money-path map: the cross-venue funding, T-bill, sUSDe and Pendle rails are PAPER_SHADOW_ONLY research modules.",
    "The only live-capable neutral component, the HYPE spot-and-short sleeve in mainnet.py, needs MAINNET_SPOT_HEDGE (not present in oms_switches.py, so off) and a hedge_share in the config.",
    "Compliant venue accounts, margin eligibility, redemption terms and counsel clearance are owner decisions that code cannot supply.",
)
_STAGE_3_NOTES = (
    "A fresh passing dry run, explicit owner arming naming the exact cap, and the approved OMS switches are all required; this gate authorizes none of them.",
    "In net-capped runners the 0.10 net builder cap still binds the weekend fade; a larger fade needs the owner's sign-off on NET_XYZ_CAP.",
    "The 10k to 30k step is a separate owner decision from the first funded dollar and needs Tier 2.",
)
_HEADLINES = {
    BLOCKED: "Do not fund the Hyperliquid account: at least one required check failed. Gas-only Stage 1 is judged separately.",
    NEEDS_EVIDENCE: "Funding cannot be judged: required evidence is missing on this host. Run the gate on the owner host with the state directory.",
    HOLD_OWNER: "Every automated check passes; the remaining items are owner approvals and Lane B switch changes.",
    READY_FOR_OWNER: "All checks pass. This is a review package, not an authorization: the owner must still approve and arm.",
}

# ------------------------------------------------------------------------------------------------------------- primitives


def _wire(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str).encode("ascii")


def _seal(value: Any) -> str:
    return hashlib.sha256(_wire(value)).hexdigest()


_HEX_ADDRESS_TEXT = re.compile(r"0[xX][0-9a-fA-F]{8,}")
_BASE58_TEXT = re.compile(r"(?<![A-Za-z0-9_])[1-9A-HJ-NP-Za-km-z]{32,44}(?![A-Za-z0-9_])")
_URL_TEXT = re.compile(r"\b(?:https?|wss?)://\S+", re.IGNORECASE)
_WIN_PATH_TEXT = re.compile(r"\b[A-Za-z]:[\\/]\S*")
_POSIX_PATH_TEXT = re.compile(r"(?<![\w.])/(?:home|Users|root|etc|var|tmp|opt|mnt|private)/\S*")


def redact_text(text: str) -> str:
    """Second line of defence: nothing that looks like an address, a URL or a host path leaves this module."""
    if _SHA256.fullmatch(text):
        return text
    for pattern in (_URL_TEXT, _WIN_PATH_TEXT, _POSIX_PATH_TEXT, _HEX_ADDRESS_TEXT, _BASE58_TEXT):
        text = pattern.sub("[REDACTED]", text)
    return text


def _scrub(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {_scrub(k) if isinstance(k, str) else k: _scrub(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(v) for v in value]
    return value


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(_: str) -> None:
    raise ValueError("non-finite JSON number")


def _decimal(value: Any) -> Decimal | None:
    """Bounded finite Decimal from an int, Decimal, short str or float; bool and everything else is None."""
    if type(value) is float:
        if value != value or value in (float("inf"), float("-inf")):
            return None
        value = repr(value)
    if type(value) not in (str, int, Decimal) or len(str(value)) > 64:
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    if number.is_finite() and -24 <= number.as_tuple().exponent <= 10 and -10**12 <= number <= 10**12:
        return number
    return None


def _count(value: Any, maximum: int = 1_000_000) -> int | None:
    return value if type(value) is int and 0 <= value <= maximum else None


def _bool(value: Any) -> bool | None:
    return value if type(value) is bool else None


def _iso_ms(value: Any) -> int | None:
    """Epoch milliseconds from an ISO 8601 string; a naive time is UTC (the runners write naive UTC)."""
    if not isinstance(value, str) or not 10 <= len(value) <= 40:
        return None
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (moment - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(milliseconds=1)


def _age_hours(age_ms: int) -> Decimal:
    return (Decimal(age_ms) / Decimal(_HOUR_MS)).quantize(Decimal("0.01"))


def _worst(statuses: Sequence[str]) -> str:
    for status in _ORDER:
        if status in statuses:
            return status
    return PASS


def _regular(path: Path) -> bool:
    """Reject links, special files and hard-linked aliases before a file is opened."""
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def _inside(root: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def _read_bytes(root: Path, path: Path, limit: int) -> tuple[bytes | None, str]:
    """(bytes, "OK") or (None, reason code). Never reads outside root, never follows an alias."""
    try:
        if not _inside(root, path) or not _regular(path):
            return None, "FILE_UNSAFE"
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
    except FileNotFoundError:
        return None, "FILE_ABSENT"
    except OSError:
        return None, "FILE_UNREADABLE"
    if len(data) > limit:
        return None, "FILE_OVERSIZED"
    return data, "OK"


def _read_json(root: Path, path: Path) -> tuple[dict[str, Any] | None, str]:
    data, reason = _read_bytes(root, path, _MAX_JSON_BYTES)
    if data is None:
        return None, reason
    try:
        doc = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_object, parse_float=Decimal, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return None, "FILE_UNREADABLE"
    return (doc, "OK") if isinstance(doc, dict) else (None, "FILE_UNREADABLE")


def _read_source(root: Path, relative: str) -> tuple[str | None, str]:
    data, reason = _read_bytes(root, root / relative, _MAX_SOURCE_BYTES)
    if data is None:
        return None, reason
    try:
        return data.decode("utf-8-sig"), "OK"
    except UnicodeDecodeError:
        return None, "FILE_UNREADABLE"


def _module_assignments(text: str) -> dict[str, tuple[ast.expr, str]]:
    """Module-level ``NAME = value`` and ``A, B = x, y`` -> {name: (value node, its source text)}. Parsed, never run."""
    tree = ast.parse(text)
    found: dict[str, tuple[ast.expr, str]] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target, value = node.targets[0], node.value
        if isinstance(target, ast.Name):
            found[target.id] = (value, ast.get_source_segment(text, value) or "")
        elif isinstance(target, ast.Tuple) and isinstance(value, ast.Tuple) and len(target.elts) == len(value.elts):
            for name_node, value_node in zip(target.elts, value.elts):
                if isinstance(name_node, ast.Name):
                    found[name_node.id] = (value_node, ast.get_source_segment(text, value_node) or "")
    return found


def _literal_decimal(entry: tuple[ast.expr, str] | None) -> Decimal | None:
    if entry is None:
        return None
    node, source = entry
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return _decimal(source.strip())
    return None


def _literal_decimals(entry: tuple[ast.expr, str] | None, text: str) -> tuple[Decimal | None, ...] | None:
    if entry is None or not isinstance(entry[0], ast.Tuple):
        return None
    return tuple(_literal_decimal((el, ast.get_source_segment(text, el) or "")) for el in entry[0].elts)


# ------------------------------------------------------------------------------------------ pre-account receipt, active runner


def _active_runner(state: Path) -> str | None:
    """The active testnet runner named by state/testnet/runner.txt, or None when it is absent, unreadable or not a safe name."""
    data, _ = _read_bytes(state, state / "testnet" / "runner.txt", 256)
    if data is None:
        return None
    try:
        name = data.decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        return None
    return name if _RUNNER_NAME.fullmatch(name) else None


def _load_pre_account_receipt(state: Path, now_ms: int) -> tuple[dict[str, Any] | None, str]:
    """(receipt, status) with status VERIFIED, ABSENT, STALE or INVALID. Only a VERIFIED receipt is ever returned.

    Verified means: a regular unaliased file, strict JSON, the pinned schema, paper-shadow posture, operator dry-run provenance,
    disarmed, an observation time that is neither in the future nor older than 24 hours, and a matching canonical SHA-256 seal."""
    data, reason = _read_bytes(state, state / "pre_account_verification_receipt.json", _MAX_JSON_BYTES)
    if data is None:
        return None, "ABSENT" if reason == "FILE_ABSENT" else "INVALID"
    try:
        doc = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_object, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return None, "INVALID"
    if not isinstance(doc, dict):
        return None, "INVALID"
    claimed = doc.pop("snapshot_sha256", None)
    try:
        sealed = _seal(doc)
    except (TypeError, ValueError, RecursionError):
        return None, "INVALID"
    if not isinstance(claimed, str) or not _SHA256.fullmatch(claimed) or not hmac.compare_digest(claimed, sealed):
        return None, "INVALID"
    if (doc.get("schema") != RECEIPT_SCHEMA or doc.get("paper_shadow_only") is not True or doc.get("live_order_capable") is not False
            or doc.get("provenance") != RECEIPT_PROVENANCE or doc.get("disarmed") is not True):
        return None, "INVALID"
    at = doc.get("observed_at_ms")
    if type(at) is not int or not 0 < at <= now_ms:
        return None, "INVALID"
    if now_ms - at > RECEIPT_MAX_AGE_MS:
        return None, "STALE"
    return doc, "VERIFIED"


def _receipt_block(receipt: Mapping[str, Any] | None, name: str) -> Mapping[str, Any] | None:
    checks = receipt.get("checks") if receipt is not None else None
    block = checks.get(name) if isinstance(checks, Mapping) else None
    return block if isinstance(block, Mapping) else None


_RECEIPT_CODE = {"STALE": ["PRE_ACCOUNT_RECEIPT_STALE"], "INVALID": ["PRE_ACCOUNT_RECEIPT_INVALID"]}

# --------------------------------------------------------------------------------------------------------------- results


def _required_for(check_id: str) -> list[str]:
    return [label for label, ids in (("stage_1", STAGE_1_CHECKS), ("stage_2", STAGE_2_COMMON_CHECKS),
                                     ("stage_3", STAGE_3_SCALE_CHECKS)) if check_id in ids]


def _result(check_id: str, status: str, codes: Sequence[str], evidence: Mapping[str, Any],
            remediation: str | None = None) -> dict[str, Any]:
    codes = list(dict.fromkeys(codes))
    for code in codes:
        if code not in REASON_TEXT:
            raise KeyError(code)          # a code without catalog text is a bug in this module, caught by the tests
    return {
        "check_id": check_id, "title": _TITLES[check_id], "status": status,
        "required_for": _required_for(check_id), "reason_codes": codes, "reasons": [REASON_TEXT[c] for c in codes],
        "remediation": "" if status == PASS else (REMEDIATION[check_id] if remediation is None else remediation),
        "evidence": dict(evidence),
    }


# ------------------------------------------------------------------------------------------------------------------ C01


def core_manifest_sha256(files: Mapping[str, bytes]) -> str:
    """SHA-256 over sorted ``path NUL sha256(LF-normalized bytes)`` lines. Line endings do not move it between checkouts."""
    lines = []
    for path in sorted(files):
        lines.append(f"{path}\0{hashlib.sha256(files[path].replace(b'\r\n', b'\n')).hexdigest()}\n")
    return hashlib.sha256("".join(lines).encode("ascii")).hexdigest()


def _check_core_files(root: Path, evidence: Mapping[str, Any]) -> dict[str, Any]:
    present: dict[str, bytes] = {}
    codes: list[str] = []
    for relative in CORE_FILES:
        data, reason = _read_bytes(root, root / relative, _MAX_SOURCE_BYTES)
        if data is None or not data.strip():
            codes.append("CORE_FILE_MISSING")
            continue
        try:
            ast.parse(data.decode("utf-8-sig"))
        except (SyntaxError, ValueError, RecursionError):
            codes.append("SOURCE_SYNTAX_ERROR")
            continue
        present[relative] = data
    manifest = core_manifest_sha256(present) if len(present) == len(CORE_FILES) else None
    pinned = evidence.get("expected_core_manifest_sha256")
    pinned = pinned if isinstance(pinned, str) and _SHA256.fullmatch(pinned) else None
    status = FAIL if codes else PASS
    if not codes and pinned is not None and not hmac.compare_digest(pinned, manifest or ""):
        status, codes = FAIL, ["CORE_MANIFEST_DRIFT"]
    elif not codes and pinned is None:
        codes = ["CORE_MANIFEST_UNPINNED"]
    return _result("C01_CORE_FILES_16", status, codes, {
        "expected_files": len(CORE_FILES), "files_present_and_parseable": len(present),
        "core_manifest_sha256": manifest, "pinned_manifest_matches": None if pinned is None or manifest is None else manifest == pinned,
    })


# ------------------------------------------------------------------------------------------------------------------ C02


def _check_security_audit(report: Any) -> dict[str, Any]:
    if not isinstance(report, Mapping):
        return _result("C02_SECURITY_AUDIT_7_OF_7", UNVERIFIED, ["SECURITY_AUDIT_NOT_SUPPLIED"],
                       {"checks_reported": None, "checks_passed": None, "violations": None})
    checks = report.get("checks")
    rows = list(checks.values()) if isinstance(checks, Mapping) else []
    shaped = len(rows) == 7 and all(isinstance(r, Mapping) for r in rows)
    if not shaped:
        return _result("C02_SECURITY_AUDIT_7_OF_7", FAIL, ["SECURITY_AUDIT_SHAPE"],
                       {"checks_reported": len(rows), "checks_passed": None, "violations": None})
    passed = sum(r.get("passed") is True for r in rows)
    violation_counts = [_count(r.get("violations")) for r in rows]
    violations = None if any(v is None for v in violation_counts) else sum(violation_counts)
    clean = passed == 7 and violations == 0 and report.get("ok") is True
    return _result("C02_SECURITY_AUDIT_7_OF_7", PASS if clean else FAIL, [] if clean else ["SECURITY_AUDIT_FAILED"],
                   {"checks_reported": 7, "checks_passed": passed, "violations": violations})


def _check_security_audit_from_receipt(receipt: Mapping[str, Any] | None, status: str) -> dict[str, Any]:
    """C02 when the caller supplied no audit: a verified pre-account receipt's own 7 of 7 audit block, else UNVERIFIED."""
    blank = {"checks_reported": None, "checks_passed": None, "violations": None}
    audit = _receipt_block(receipt, "security_audit") if status == "VERIFIED" else None
    if audit is None:
        return _result("C02_SECURITY_AUDIT_7_OF_7", UNVERIFIED, ["SECURITY_AUDIT_NOT_SUPPLIED", *_RECEIPT_CODE.get(status, [])], blank)
    total, passed, violations = _count(audit.get("total"), 100), _count(audit.get("passed"), 100), _count(audit.get("violations"))
    if total != 7 or passed is None or violations is None:
        return _result("C02_SECURITY_AUDIT_7_OF_7", FAIL, ["SECURITY_AUDIT_SHAPE"],
                       {"checks_reported": total, "checks_passed": None, "violations": None, "evidence_source": "pre_account_receipt"})
    clean = audit.get("ok") is True and passed == 7 and violations == 0
    return _result("C02_SECURITY_AUDIT_7_OF_7", PASS if clean else FAIL, [] if clean else ["SECURITY_AUDIT_FAILED"],
                   {"checks_reported": 7, "checks_passed": passed, "violations": violations, "evidence_source": "pre_account_receipt"})


# ------------------------------------------------------------------------------------------------------------------ C03


def _check_disarmed(state: Path, evidence: Mapping[str, Any]) -> dict[str, Any]:
    override = _bool(evidence.get("armed_present"))
    if override is not None:
        armed, codes, status = override, (["ARMED_PRESENT"] if override else []), (FAIL if override else PASS)
        return _result("C03_MAINNET_DISARMED", status, codes, {"armed_file_present": armed, "inspected_by": "SUPPLIED_FACT"})
    mainnet = state / "mainnet"
    if not mainnet.is_dir():
        return _result("C03_MAINNET_DISARMED", UNVERIFIED, ["STATE_DIR_ABSENT"], {"armed_file_present": None, "inspected_by": "NOT_INSPECTED"})
    try:
        os.lstat(mainnet / "ARMED")          # stat only: the file is never opened
    except FileNotFoundError:
        return _result("C03_MAINNET_DISARMED", PASS, [], {"armed_file_present": False, "inspected_by": "STAT_ONLY"})
    except OSError:
        return _result("C03_MAINNET_DISARMED", UNVERIFIED, ["ARMED_STAT_ERROR"], {"armed_file_present": None, "inspected_by": "STAT_ONLY"})
    return _result("C03_MAINNET_DISARMED", FAIL, ["ARMED_PRESENT"], {"armed_file_present": True, "inspected_by": "STAT_ONLY"})


# ------------------------------------------------------------------------------------------------------------- C04 / C05


def _normal_address(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip().lower()
    return candidate if _EVM_ADDRESS.fullmatch(candidate) else None


def _mode_fact(value: Any, expected: str) -> bool | None:
    if not isinstance(value, str):
        return None
    return value.strip().lower() == expected


def _builder_fee_fact(root: Path) -> bool | None:
    """True when execution.CCXT_QUIET sets builderFee to False, so the APEX trading account never pays a builder fee."""
    text, _ = _read_source(root, _EXECUTION)
    if text is None:
        return None
    try:
        entry = _module_assignments(text).get("CCXT_QUIET")
        value = ast.literal_eval(entry[0]) if entry is not None else None
    except (SyntaxError, ValueError, RecursionError):
        return None
    if not isinstance(value, dict) or "builderFee" not in value:
        return None
    return value["builderFee"] is False


# W65 R-103 (audit ISO-4): two different address strings can still be ONE Hyperliquid entity (master and sub-account, an agent
# signing for a master, a vault, an approved builder). At arm time C04 reads the public linkage of the APEX trading master
# through an injected reader (``linkage_reader(body) -> parsed JSON``; tests mock it, the library never opens a socket) and
# passes only when every linkage fact was read and clean. This module never opens a socket: the CLI reads a captured file. Unread or malformed answers stay None (UNVERIFIED, never PASS).
# Addresses are compared in memory and never written to the report: only booleans and counts leave this function.
LinkageReader = Callable[[Mapping[str, Any]], Any]
LINKAGE_CAPTURE_SCHEMA = "apex.hl_linkage_capture.v1"
LINKAGE_CAPTURE_MAX_AGE_MS = 24 * _HOUR_MS
_HL_ROLES = frozenset({"user", "agent", "vault", "subAccount", "missing"})
_UNREAD = object()


def _linkage_read(reader: LinkageReader | None, body: Mapping[str, Any]) -> Any:
    if reader is None:
        return _UNREAD
    try:
        return reader(dict(body))
    except Exception:                    # any read or parse failure is a missing fact, never a pass
        return _UNREAD


def _hl_role(reader: LinkageReader | None, address: str) -> tuple[str | None, str | None]:
    """(role, the master or user it is linked to) from the public userRole answer; (None, None) when unread or malformed."""
    doc = _linkage_read(reader, {"type": "userRole", "user": address})
    if not isinstance(doc, Mapping) or doc.get("role") not in _HL_ROLES:
        return None, None
    data = doc.get("data")
    data = data if isinstance(data, Mapping) else {}
    linked_raw = data.get("master") if doc["role"] == "subAccount" else data.get("user") if doc["role"] == "agent" else None
    linked = _normal_address(linked_raw)
    if doc["role"] in ("subAccount", "agent") and linked is None:
        return None, None
    return doc["role"], linked


def _hl_address_list(reader: LinkageReader | None, body: Mapping[str, Any], key: str | None) -> list[str] | None:
    """Addresses in a public list answer (null means none); None when unread or any entry is malformed."""
    doc = _linkage_read(reader, body)
    if doc is None:
        return []
    if not isinstance(doc, list):
        return None
    out: list[str] = []
    for entry in doc:
        raw = entry.get(key) if (key is not None and isinstance(entry, Mapping)) else (entry if key is None else None)
        addr = _normal_address(raw)
        if addr is None:
            return None
        out.append(addr)
    return out


def _linkage_facts(reader: LinkageReader | None, apex: str | None, builder: str | None, agent: str | None,
                   expected_subs: frozenset[str]) -> dict[str, Any]:
    """Booleans and counts only. True is a clean read, False a link that must block arming, None an unread fact."""
    facts: dict[str, Any] = {"linkage_read": reader is not None, "apex_master_plain_user": None,
                             "apex_no_approved_builder": None, "apex_no_unexpected_sub_account": None,
                             "apex_no_extra_agent": None, "builder_independent_user": None}
    if apex is None:
        return facts
    role, _ = _hl_role(reader, apex)
    facts["apex_master_plain_user"] = None if role is None else role == "user"
    subs = _hl_address_list(reader, {"type": "subAccounts", "user": apex}, "subAccountUser")
    agents = _hl_address_list(reader, {"type": "extraAgents", "user": apex}, "address")
    builders = _hl_address_list(reader, {"type": "approvedBuilders", "user": apex}, None)
    facts["apex_no_approved_builder"] = None if builders is None else len(builders) == 0
    facts["apex_no_unexpected_sub_account"] = None if subs is None else all(
        s in expected_subs and s != builder for s in subs)
    facts["apex_no_extra_agent"] = None if agents is None else all(a == agent and a != builder for a in agents)
    if builder is not None:
        b_role, b_linked = _hl_role(reader, builder)
        # "missing" (no such account yet) proves nothing either way; any role but a plain user is a link
        facts["builder_independent_user"] = None if b_role in (None, "missing") else (b_role == "user" and b_linked != apex)
    facts["sub_account_count"] = len(subs) if subs is not None else None
    facts["extra_agent_count"] = len(agents) if agents is not None else None
    facts["approved_builder_count"] = len(builders) if builders is not None else None
    return facts


def _check_account_isolation(config: Mapping[str, Any] | None, evidence: Mapping[str, Any],
                             linkage_reader: LinkageReader | None = None) -> dict[str, Any]:
    plane = evidence.get("three_plane")
    plane = plane if isinstance(plane, Mapping) else {}
    apex_raw = plane.get("apex_address", (config or {}).get("address"))
    builder_raw = plane.get("builder_address")
    apex, builder = _normal_address(apex_raw), _normal_address(builder_raw)
    unusable = (apex_raw not in (None, "") and apex is None) or (builder_raw not in (None, "") and builder is None)
    distinct = None if apex is None or builder is None else apex != builder
    facts = {
        "apex_account_unified": _mode_fact(plane.get("apex_account_mode"), "unified"),
        "builder_account_standard": _mode_fact(plane.get("builder_account_mode"), "standard"),
        "addresses_distinct": distinct,
    }
    agent = _normal_address(plane.get("apex_agent_address", (config or {}).get("agent_address")))
    expected_raw = plane.get("expected_sub_accounts")
    expected = frozenset(a for a in (_normal_address(x) for x in expected_raw) if a) if isinstance(expected_raw, list) else frozenset()
    linkage = _linkage_facts(linkage_reader, apex, builder, agent, expected)
    link_keys = ("apex_master_plain_user", "apex_no_approved_builder", "apex_no_unexpected_sub_account",
                 "apex_no_extra_agent", "builder_independent_user")
    codes: list[str] = []
    if distinct is False:
        codes.append("ADDRESSES_IDENTICAL")
    if any(v is False for k, v in facts.items() if k != "addresses_distinct"):
        codes.append("ISOLATION_VIOLATED")
    if any(linkage[k] is False for k in link_keys):
        codes.append("LINKAGE_VIOLATED")
    if unusable:
        codes.append("ADDRESS_INVALID")
    if any(v is None for v in facts.values()):
        codes.append("ISOLATION_FACT_MISSING")
    if any(linkage[k] is None for k in link_keys):
        codes.append("LINKAGE_UNVERIFIED")
    red = ("ADDRESSES_IDENTICAL" in codes or "ISOLATION_VIOLATED" in codes or "LINKAGE_VIOLATED" in codes)
    status = FAIL if red else (UNVERIFIED if codes else PASS)
    return _result("C04_THREE_PLANE_ACCOUNT_ISOLATION", status, codes, {**facts, "linkage": linkage})


def linkage_reader_from_capture(doc: Any, now_ms: int) -> LinkageReader | None:
    """Reader over a captured ``apex.hl_linkage_capture.v1`` file: the owner's raw public info answers at arm time.

    Shape: ``{"schema", "observed_at_ms", "answers": {address: {"userRole": ..., "subAccounts": ..., "extraAgents": ...,
    "approvedBuilders": ...}}}`` (addresses in any case). A wrong schema, or a capture older than 24 hours or from the future,
    gives no reader (UNVERIFIED). A request the capture does not answer raises inside the reader, so that fact is UNVERIFIED.
    """
    if not isinstance(doc, Mapping) or doc.get("schema") != LINKAGE_CAPTURE_SCHEMA:
        return None
    observed = doc.get("observed_at_ms")
    answers = doc.get("answers")
    if type(observed) is not int or not isinstance(answers, Mapping):
        return None
    if not (now_ms - LINKAGE_CAPTURE_MAX_AGE_MS <= observed <= now_ms + 5 * 60 * 1000):
        return None
    table = {str(k).strip().lower(): v for k, v in answers.items() if isinstance(v, Mapping)}

    def read(body: Mapping[str, Any]) -> Any:
        return table[str(body["user"]).lower()][body["type"]]

    return read


def _check_operational_isolation(root: Path, evidence: Mapping[str, Any], receipt: Mapping[str, Any] | None = None,
                                 receipt_status: str = "ABSENT") -> dict[str, Any]:
    plane = evidence.get("three_plane")
    supplied = isinstance(plane, Mapping)
    plane = plane if supplied else {}

    def negative(key: str) -> bool | None:       # a fact stated as "this bad thing is False"
        value = _bool(plane.get(key))
        return None if value is None else not value

    fee = _builder_fee_fact(root)
    facts = {
        "apex_pays_no_builder_fee": fee,
        "no_customer_order_reads": negative("customer_order_fields_read"),
        "no_shared_keys_hosts_state": negative("shared_keys_hosts_state"),
    }
    codes: list[str] = []
    from_receipt = False
    # A verified receipt fills only the operational facts the caller left out. A supplied fact always stands, and the
    # builder fee stays a static source fact either way. A receipt that is not ok states both facts as violated.
    block = _receipt_block(receipt, "three_plane_operational_isolation") if receipt_status == "VERIFIED" else None
    if block is not None:
        trusted = block.get("ok") is True
        stated = {
            "no_customer_order_reads": _bool(block.get("no_customer_order_reads")) if trusted else False,
            "no_shared_keys_hosts_state": _bool(block.get("apex_unified_isolated_from_intafaced")) if trusted else False,
        }
        for key, value in stated.items():
            if facts[key] is None and value is not None:
                facts[key] = value
                from_receipt = True
    elif receipt_status in _RECEIPT_CODE and (facts["no_customer_order_reads"] is None or facts["no_shared_keys_hosts_state"] is None):
        codes.extend(_RECEIPT_CODE[receipt_status])
    if fee is None:
        codes.append("BUILDER_FEE_STATIC_UNVERIFIED")
    if any(v is False for v in facts.values()):
        codes.append("ISOLATION_VIOLATED")
    if facts["no_customer_order_reads"] is None or facts["no_shared_keys_hosts_state"] is None:
        codes.append("ISOLATION_FACT_MISSING")
    status = FAIL if "ISOLATION_VIOLATED" in codes else (UNVERIFIED if codes else PASS)
    return _result("C05_THREE_PLANE_OPERATIONAL_ISOLATION", status, codes, {**facts, "facts_from_receipt": from_receipt})


# ------------------------------------------------------------------------------------------------------------------ C06

_RUNNER_IDS = ("stack_testnet", "fast_watch", "quiet_alert", "twin_exec")


def _runner_from_files(root: Path, state: Path, runner_name: str | None, active: bool = False) -> dict[str, dict[str, Any]]:
    """Normalized readings {id: {"at_ms", "healthy", "twin_mismatch"}} from the loops' own status files; a missing file reads None.

    ``active`` is True when the name came from state/testnet/runner.txt. That runner's last_run.json is read too: a last pass
    that failed orders, or ended in a status outside traded, resized, ok and flattened, makes the runner unhealthy. A pass that
    flattened the demo book is a healthy pass on the testnet, not a dead runner."""
    out: dict[str, dict[str, Any]] = {
        rid: {"at_ms": None, "healthy": None, "twin_mismatch": None, "path_error": None, "last_run_failed": False} for rid in _RUNNER_IDS}
    if runner_name is None:
        out["stack_testnet"]["path_error"] = "RUNNER_NAME_INVALID"
    else:
        folder = state / "hl_core_exec" / runner_name / "testnet"
        doc, _ = _read_json(state, folder / "testnet_status.json")
        refused = (folder / "REFUSED").exists()
        if doc is not None:
            out["stack_testnet"].update(at_ms=_iso_ms(doc.get("ran")), healthy=doc.get("status") == "ok" and not refused)
        elif refused:
            out["stack_testnet"]["healthy"] = False
        last, _ = _read_json(state, folder / "last_run.json") if active else (None, "")
        if last is not None:
            clean = last.get("status") in ACTIVE_RUNNER_PASS_STATUSES and _count(last.get("failed")) == 0
            if doc is None:
                out["stack_testnet"].update(at_ms=_iso_ms(last.get("ran")), healthy=clean and not refused)
            elif not clean:
                out["stack_testnet"]["healthy"] = False
            out["stack_testnet"]["last_run_failed"] = not clean
    doc, _ = _read_json(state, state / "hl_core_exec" / "fast_watch.json")
    if doc is not None:
        out["fast_watch"].update(at_ms=_iso_ms(doc.get("ran")), healthy=doc.get("status") == "ok")
    doc, _ = _read_json(state, state / "mainnet" / "quiet_alert.json")
    if doc is not None:
        out["quiet_alert"].update(at_ms=_iso_ms(doc.get("checked")), healthy=doc.get("status") in ("off", "ok"))
    doc, _ = _read_json(state, state / "twin_exec" / "status.json")
    if doc is not None:
        mismatch = bool(doc.get("mismatch"))
        out["twin_exec"].update(
            at_ms=_iso_ms(doc.get("ran")), twin_mismatch=mismatch,
            healthy=doc.get("connected") is True and not doc.get("halt") and not mismatch)
    return out


def _runner_from_evidence(raw: Any) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for rid in _RUNNER_IDS:
        row = raw.get(rid) if isinstance(raw, Mapping) else None
        row = row if isinstance(row, Mapping) else {}
        at = row.get("at_ms")
        out[rid] = {"at_ms": at if type(at) is int else None, "healthy": _bool(row.get("healthy")),
                    "twin_mismatch": _bool(row.get("twin_mismatch")), "path_error": None, "last_run_failed": False}
    return out


def _check_testnet_runners(root: Path, state: Path, config: Mapping[str, Any] | None, evidence: Mapping[str, Any],
                           now_ms: int, switches: Mapping[str, bool]) -> dict[str, Any]:
    config_name = (config or {}).get("runner", "stack_combo")
    config_name = config_name if isinstance(config_name, str) and _RUNNER_NAME.fullmatch(config_name) else None
    active_name = None
    if isinstance(evidence.get("testnet_runners"), Mapping):
        readings = _runner_from_evidence(evidence["testnet_runners"])
        source = "supplied"
    else:
        # The active copy is the one state/testnet/runner.txt names. The config's runner can be a retired copy that handed over.
        active_name = _active_runner(state)
        readings = _runner_from_files(root, state, active_name if active_name is not None else config_name, active_name is not None)
        source = "runner_txt" if active_name is not None else "config"
    codes: list[str] = []
    rows = []
    statuses = []
    for rid in _RUNNER_IDS:
        r = readings[rid]
        row_codes: list[str] = []
        at = r["at_ms"]
        if r["path_error"]:
            row_codes.append(r["path_error"])
        if r["last_run_failed"]:
            row_codes.append("RUNNER_LAST_RUN_FAILED")
        if at is None and r["healthy"] is None:
            row_codes.append("RUNNER_MISSING")
        elif at is None or not 0 < at <= now_ms + FUTURE_TOLERANCE_MS:
            row_codes.append("RUNNER_TIMESTAMP_INVALID")
        elif now_ms - at > RUNNER_MAX_AGE_MS[rid]:
            row_codes.append("RUNNER_STALE")
        if r["healthy"] is False:
            row_codes.append("RUNNER_UNHEALTHY")
        if r["twin_mismatch"] is True:
            row_codes.append("RUNNER_TWIN_MISMATCH")
        if row_codes and all(c in ("RUNNER_MISSING", "RUNNER_NAME_INVALID") for c in row_codes):
            status = UNVERIFIED
        elif row_codes:
            status = FAIL
        else:
            status = PASS
        age = None if at is None or now_ms < at else _age_hours(now_ms - at)
        rows.append({"runner": rid, "status": status, "age_hours": age,
                     "max_age_hours": (Decimal(RUNNER_MAX_AGE_MS[rid]) / Decimal(_HOUR_MS)).quantize(Decimal("0.01")),
                     "reason_codes": list(dict.fromkeys(row_codes))})
        statuses.append(status)
        codes.extend(row_codes)
    twin = readings["twin_exec"]["twin_mismatch"]
    halt_parity = switches.get("TESTNET_HALT_PER_ORDER")
    parity = {
        "twin_book_matches_venue": None if twin is None else not twin,
        "testnet_checks_halt_per_order": halt_parity,
        "halt_parity_gap_vs_mainnet": None if halt_parity is None else not halt_parity,
    }
    matches = None if active_name is None or config is None or config_name is None else config_name == active_name
    return _result("C06_TESTNET_RUNNERS_HEALTH_PARITY", _worst(statuses), codes,
                   {"runners": rows, "parity": parity,
                    "active_runner": {"source": source, "config_runner_matches_active": matches}})


# ------------------------------------------------------------------------------------------------------------------ C07


def _awaiting_account_address(dry: Mapping[str, Any], config: Mapping[str, Any] | None, ev: Mapping[str, Any]) -> bool:
    """True only when the dry run's one defect is the missing Hyperliquid account address.

    With no address the dry run cannot read a coin's cross leverage, so every read is skipped and leverage falls back to 1x. That
    overstates margin use, and the venue model then holds back openings it would send on the real account. It qualifies only when
    the run was a traded or resized, non-preview run with orders, zero failed orders and gross within the pilot limit; every leverage
    read was skipped and none was read or failed; and the config holds no address. Any other held-back run is a real failure."""
    reads = dry.get("leverage_reads")
    if not isinstance(reads, Mapping) or config is None:
        return False
    address = config.get("address")
    if not (address is None or (isinstance(address, str) and not address.strip())):
        return False
    orders, skipped = ev["orders"], _count(reads.get("skipped"))
    gross = _decimal(dry.get("gross"))
    return (dry.get("ok") is False and dry.get("status") in ("traded", "resized") and dry.get("preview") is False
            and orders is not None and orders >= 1 and ev["failed"] == 0
            and ev["held_back_count"] is not None and ev["held_back_count"] > 0
            and gross is not None and 0 <= gross <= MAX_GROSS_LIMIT
            and skipped is not None and skipped >= orders and _count(reads.get("read")) == 0 and _count(reads.get("failed")) == 0)


def _check_dry_run(dry: Mapping[str, Any] | None, load_reason: str, config_cap: Decimal | None, now_ms: int,
                   config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    blank = {"age_hours": None, "max_age_hours": Decimal(24), "ok": None, "preview": None, "orders": None,
             "failed": None, "held_back_count": None, "cap_usd": None, "cap_matches_config": None, "stale": None,
             "awaiting_account_address_leverage": None, "leverage_reads": None}
    if dry is None:
        if load_reason == "FILE_ABSENT":
            return _result("C07_DRY_RUN_FRESH_PASSING", UNVERIFIED, ["DRY_RUN_ABSENT"], blank)
        return _result("C07_DRY_RUN_FRESH_PASSING", FAIL, ["DRY_RUN_UNREADABLE"], blank)
    codes: list[str] = []
    ran = _iso_ms(dry.get("ran"))
    ev = dict(blank)
    if ran is None or ran > now_ms + FUTURE_TOLERANCE_MS:
        codes.append("DRY_RUN_TIMESTAMP_INVALID")
    else:
        age = max(0, now_ms - ran)
        ev["age_hours"] = _age_hours(age)
        ev["stale"] = age > DRY_RUN_MAX_AGE_MS
        if ev["stale"]:
            codes.append("DRY_RUN_STALE")
    ev["ok"] = dry.get("ok") is True
    if not ev["ok"]:
        codes.append("DRY_RUN_NOT_OK")
    ev["preview"] = dry.get("preview") is True
    if ev["preview"]:
        codes.append("DRY_RUN_PREVIEW_ONLY")
    orders, failed = _count(dry.get("orders")), _count(dry.get("failed"))
    ev["orders"], ev["failed"] = orders, failed
    if orders is None or orders < 1:
        codes.append("DRY_RUN_ZERO_ORDERS")
    if failed is None or failed > 0:
        codes.append("DRY_RUN_FAILED_ORDERS")
    held = dry.get("held_back")
    ev["held_back_count"] = len(held) if isinstance(held, list) else (0 if held in (None, False) else None)
    if ev["held_back_count"] is None or ev["held_back_count"] > 0:
        codes.append("DRY_RUN_HELD_BACK")
    cap = _decimal(dry.get("cap_usd") if dry.get("cap_usd") is not None else dry.get("equity"))
    ev["cap_usd"] = cap
    if config_cap is not None:
        ev["cap_matches_config"] = cap is not None and abs(cap - config_cap) <= CAP_TOLERANCE
        if not ev["cap_matches_config"]:
            codes.append("DRY_RUN_CAP_MISMATCH")
    reads = dry.get("leverage_reads")
    ev["leverage_reads"] = None if not isinstance(reads, Mapping) else {k: _count(reads.get(k)) for k in ("cached", "read", "failed", "skipped")}
    # ok is False and orders are held back for no other reason than the missing address: the engineering is done, the owner
    # connects the account. Any other defect in the run keeps this a FAIL.
    awaiting = (bool(codes) and set(codes) <= {"DRY_RUN_NOT_OK", "DRY_RUN_HELD_BACK"} and "DRY_RUN_HELD_BACK" in codes
                and _awaiting_account_address(dry, config, ev))
    ev["awaiting_account_address_leverage"] = awaiting
    if awaiting:
        return _result("C07_DRY_RUN_FRESH_PASSING", OWNER_ACTION, ["DRY_RUN_AWAITING_ACCOUNT_ADDRESS_LEVERAGE"], ev,
                       remediation=ACCOUNT_CONNECTION_REMEDIATION["C07_DRY_RUN_FRESH_PASSING"])
    return _result("C07_DRY_RUN_FRESH_PASSING", FAIL if codes else PASS, codes, ev)


# ------------------------------------------------------------------------------------------------------------------ C08


def _code_limits(root: Path) -> tuple[dict[str, Any], list[str]]:
    """Registered limits read from source with ast: stack_exec ramp and net cap, mainnet gross, coin cap and shipped defaults."""
    values: dict[str, Any] = {"net_xyz_cap": None, "fade_default_step": None, "fade_step_1_share": None, "max_gross": None,
                              "max_coin": None, "default_max_dd": None, "default_max_day": None}
    codes: list[str] = []
    stack_text, _ = _read_source(root, _STACK_EXEC)
    main_text, _ = _read_source(root, _MAINNET)
    try:
        if stack_text is not None:
            names = _module_assignments(stack_text)
            values["net_xyz_cap"] = _literal_decimal(names.get("NET_XYZ_CAP"))      # "NET_CRYPTO_CAP, NET_XYZ_CAP = 0.10, 0.10" unpacks by name
            step = _literal_decimal(names.get("FADE_RAMP_DEFAULT_STEP"))
            steps = _literal_decimals(names.get("FADE_RAMP_STEPS"), stack_text)
            values["fade_default_step"] = step
            if step is not None and steps is not None and step == step.to_integral_value() and 0 <= int(step) < len(steps):
                values["fade_step_1_share"] = steps[int(step)]
        if main_text is not None:
            names = _module_assignments(main_text)
            values["max_gross"] = _literal_decimal(names.get("MAX_GROSS"))
            values["max_coin"] = _literal_decimal(names.get("MAX_COIN"))
            defaults = names.get("DEFAULTS")
            if defaults is not None and isinstance(defaults[0], ast.Dict):
                for key, node in zip(defaults[0].keys, defaults[0].values):
                    if isinstance(key, ast.Constant) and key.value in ("max_dd", "max_day"):
                        values["default_max_dd" if key.value == "max_dd" else "default_max_day"] = _literal_decimal(
                            (node, ast.get_source_segment(main_text, node) or ""))
    except (SyntaxError, ValueError, RecursionError):
        codes.append("SOURCE_SYNTAX_ERROR")
    if any(v is None for v in values.values()):
        codes.append("CODE_CONSTANT_MISSING")
    if values["net_xyz_cap"] is not None and values["net_xyz_cap"] != NET_XYZ_CAP_EXPECTED:
        codes.append("NET_XYZ_CAP_CHANGED")
    if values["fade_default_step"] is not None and (values["fade_default_step"] != 1 or values["fade_step_1_share"] != FADE_STEP_1_SHARE):
        codes.append("FADE_STEP_1_CHANGED")
    if values["max_gross"] is not None and values["max_gross"] > MAX_GROSS_LIMIT:
        codes.append("MAX_GROSS_ABOVE_LIMIT")
    if values["max_coin"] is not None and values["max_coin"] > MAX_COIN_LIMIT:
        codes.append("MAX_COIN_ABOVE_LIMIT")
    if (values["default_max_dd"] is not None and values["default_max_dd"] > MAX_DD_LIMIT) or (
            values["default_max_day"] is not None and values["default_max_day"] > MAX_DAY_LIMIT):
        codes.append("DEFAULT_LIMIT_ABOVE")
    return values, codes


def _check_risk_limits(root: Path, config: Mapping[str, Any] | None, config_reason: str) -> tuple[dict[str, Any], Decimal | None]:
    values, code_codes = _code_limits(root)
    codes = list(code_codes)
    cap = max_dd = max_day = None
    stops = None
    config_status = PASS
    if config is None:
        codes.append("CONFIG_ABSENT")
        config_status = UNVERIFIED if config_reason == "FILE_ABSENT" else FAIL
    else:
        cap = _decimal(config.get("cap_usd"))
        if cap is None or cap <= 0:
            codes.append("CAP_INVALID")
            config_status = FAIL
        elif cap > PILOT_CAP_USD_MAX:
            codes.append("CAP_ABOVE_PILOT")
            config_status = FAIL
        max_dd = _decimal(config["max_dd"]) if "max_dd" in config else values["default_max_dd"]
        max_day = _decimal(config["max_day"]) if "max_day" in config else values["default_max_day"]
        if max_dd is None or not 0 < max_dd <= MAX_DD_LIMIT:
            codes.append("MAX_DD_ABOVE_LIMIT")
            config_status = FAIL
        if max_day is None or not 0 < max_day <= MAX_DAY_LIMIT:
            codes.append("MAX_DAY_ABOVE_LIMIT")
            config_status = FAIL
        stops = config.get("exch_stops") is True
        if not stops:
            codes.append("EXCH_STOPS_OFF")
            config_status = _worst([config_status, OWNER_ACTION])
    hard = {"CODE_CONSTANT_MISSING", "NET_XYZ_CAP_CHANGED", "FADE_STEP_1_CHANGED", "MAX_GROSS_ABOVE_LIMIT", "MAX_COIN_ABOVE_LIMIT",
            "DEFAULT_LIMIT_ABOVE", "SOURCE_SYNTAX_ERROR"}
    code_status = FAIL if hard.intersection(code_codes) else PASS
    evidence = {
        "cap_usd": cap, "pilot_cap_usd_max": PILOT_CAP_USD_MAX, "max_dd": max_dd, "max_dd_limit": MAX_DD_LIMIT,
        "max_day": max_day, "max_day_limit": MAX_DAY_LIMIT, "exch_stops_enabled": stops,
        "net_xyz_cap": values["net_xyz_cap"], "net_xyz_cap_expected": NET_XYZ_CAP_EXPECTED,
        "weekend_fade_default_step": values["fade_default_step"],
        "weekend_fade_step_1_share_pct": None if values["fade_step_1_share"] is None else values["fade_step_1_share"] * 100,
        "max_gross": values["max_gross"], "max_coin": values["max_coin"],
        "limits_source": "SOURCE_AST_AND_CONFIG",
    }
    return _result("C08_RISK_LIMITS_AND_STEP_RAMP", _worst([code_status, config_status]), codes, evidence), cap


# ------------------------------------------------------------------------------------------------------- C09 / C10 / C11


def audit_oms_switches_source(text: str | None) -> dict[str, Any]:
    """Audit oms_switches.py source text with ast.parse only. The file is never imported or executed."""
    empty = {"file_present": text is not None, "parse_ok": False, "switches": {}, "optional": {}, "issues": [], "missing": [],
             "invalid_type": [], "duplicates": [], "unclassified": [], "dependency_violations": []}
    if text is None:
        empty["issues"].append("OMS_FILE_MISSING")
        return empty
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        empty["issues"].append("OMS_SYNTAX_ERROR")
        return empty
    values: dict[str, bool] = {}
    invalid: list[str] = []
    duplicates: list[str] = []
    unclassified: list[str] = []
    runtime_import = False
    known = set(CATALOG_NAMES) | set(OPTIONAL_KNOWN_SWITCHES)
    for node in tree.body:
        if isinstance(node, ast.Import) or (isinstance(node, ast.ImportFrom) and node.module != "__future__"):
            runtime_import = True
        names: list[str] = []
        value: ast.AST | None = None
        if isinstance(node, ast.Assign):
            names, value = [t.id for t in node.targets if isinstance(t, ast.Name)], node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            names, value = [node.target.id], node.value
        for name in names:
            is_bool = isinstance(value, ast.Constant) and type(value.value) is bool
            if name in values or (name in invalid):
                duplicates.append(name)
            if is_bool:
                values[name] = value.value                       # type: ignore[union-attr]
                if name not in known:
                    unclassified.append(name)
            elif name in known:
                invalid.append(name)
    missing = [n for n in CATALOG_NAMES if n not in values and n not in invalid]
    switches = {n: values[n] for n in CATALOG_NAMES if n in values}
    optional = {n: values[n] for n in OPTIONAL_KNOWN_SWITCHES if n in values}
    dependency = []
    for s in OMS_SWITCH_CATALOG:
        if switches.get(s.name) is True and any(switches.get(r) is not True for r in s.requires):
            dependency.append(s.name)
    issues: list[str] = []
    for code, bad in (("OMS_SWITCH_MISSING", missing), ("OMS_SWITCH_NOT_BOOLEAN", invalid), ("OMS_SWITCH_DUPLICATE", duplicates),
                      ("OMS_SWITCH_UNCLASSIFIED", unclassified), ("OMS_DEPENDENCY_VIOLATED", dependency)):
        if bad:
            issues.append(code)
    if runtime_import:
        issues.append("OMS_RUNTIME_IMPORT")
    return {"file_present": True, "parse_ok": True, "switches": switches, "optional": optional, "issues": issues,
            "missing": missing, "invalid_type": sorted(set(invalid)), "duplicates": sorted(set(duplicates)),
            "unclassified": sorted(set(unclassified)), "dependency_violations": dependency}


def _owner_signed_on() -> frozenset[str]:
    """The switches the owner's signed launch posture turns ON (sign-off 2026-12-01; tuesday_golive_preflight.LAUNCH_POSTURE_ON). This
    catalog keeps its own recommendations (the pending doc embeds them verbatim), so a Keep OFF switch the owner signed ON (OWNED_RETRY,
    PRUNE_ACCOUNTED_FILLS: testnet copy only) is reported as signed, not as a Keep OFF breach. Imported lazily (no top-level apex
    import); if it cannot be read, nothing counts as signed and the gate stays strict."""
    try:
        from apex.tuesday_golive_preflight import LAUNCH_POSTURE_ON
    except Exception:                                        # the gate never fails open on an import problem
        return frozenset()
    return frozenset(LAUNCH_POSTURE_ON)


def _switch_rows(current: Mapping[str, bool]) -> list[dict[str, Any]]:
    rows = []
    signed = _owner_signed_on()
    for s in OMS_SWITCH_CATALOG:
        state = current.get(s.name)
        first = s.tier == TIER_1
        scale = s.tier in (TIER_1, TIER_2)
        if state is None:
            action = "UNKNOWN"
        elif s.tier == TIER_1 and not state:
            action = "ENABLE_BEFORE_FIRST_FUNDED_DOLLAR"
        elif s.tier == TIER_2 and not state:
            action = "ENABLE_BEFORE_10K_30K_STEP"
        elif s.tier == KEEP_OFF and state:
            action = "NONE_OWNER_SIGNED_ON" if s.name in signed else "REVIEW_THEN_DISABLE"
        else:
            action = "NONE"
        rows.append({
            "name": s.name, "current_state": "UNKNOWN" if state is None else ("ON" if state else "OFF"), "tier": s.tier,
            "scope": s.scope, "recommended_before_first_dollar": "ON" if first else "OFF",
            "recommended_at_10k_30k": "ON" if scale else "OFF", "action_needed": action, "friction_level": s.friction_level,
            "guards_against": s.guards, "friction_if_on": s.friction, "drill": s.drill, "runbook_signoff": s.runbook,
            "requires": list(s.requires), "source_ref": s.source,
        })
    return rows


def _oms_audit_block(audit: Mapping[str, Any]) -> dict[str, Any]:
    cur = audit["switches"]

    def tier(names: Sequence[str]) -> dict[str, Any]:
        return {"total": len(names), "enabled": sum(cur.get(n) is True for n in names),
                "disabled": [n for n in names if cur.get(n) is not True]}

    return {
        "source": OMS_SWITCHES_PATH, "inspected_by": "AST_ONLY_NO_IMPORT", "edited_by_verifier": False,
        "total_expected": len(CATALOG_NAMES), "total_found": len(cur), "enabled_count": sum(v is True for v in cur.values()),
        "disabled_count": sum(v is False for v in cur.values()), "structure_issue_codes": list(audit["issues"]),
        "missing": list(audit["missing"]), "invalid_type": list(audit["invalid_type"]), "duplicates": list(audit["duplicates"]),
        "unclassified": list(audit["unclassified"]), "dependency_violations": list(audit["dependency_violations"]),
        "tier_1": tier(TIER_1_NAMES), "tier_2": tier(TIER_2_NAMES),
        "keep_off": {"total": len(KEEP_OFF_NAMES), "enabled": [n for n in KEEP_OFF_NAMES if cur.get(n) is True],
                     "owner_signed_on": [n for n in KEEP_OFF_NAMES if cur.get(n) is True and n in _owner_signed_on()]},
        "optional_switches": {n: ("ON" if audit["optional"].get(n) else "OFF") if n in audit["optional"] else "ABSENT_MEANS_OFF"
                              for n in OPTIONAL_KNOWN_SWITCHES},
        "switches": _switch_rows(cur),
    }


def _check_oms(audit: Mapping[str, Any], cap: Decimal | None) -> list[dict[str, Any]]:
    cur = audit["switches"]
    structural = list(audit["issues"])
    structure = _result("C09_OMS_SWITCH_STRUCTURE_21", FAIL if structural else PASS, structural, {
        "total_expected": len(CATALOG_NAMES), "total_found": len(cur), "missing": list(audit["missing"]),
        "invalid_type": list(audit["invalid_type"]), "duplicates": list(audit["duplicates"]),
        "unclassified": list(audit["unclassified"]), "dependency_violations": list(audit["dependency_violations"]),
    })
    tier1_off = [n for n in TIER_1_NAMES if cur.get(n) is not True]
    signed = _owner_signed_on()
    keep_signed = [n for n in KEEP_OFF_NAMES if cur.get(n) is True and n in signed]      # ON by the owner's signed launch posture
    keep_on = [n for n in KEEP_OFF_NAMES if cur.get(n) is True and n not in signed]
    optional_on = [n for n, v in audit["optional"].items() if v]
    codes1 = (["OMS_TIER_1_OFF"] if tier1_off else []) + (["OMS_KEEP_OFF_ENABLED"] if keep_on else []) + (
        ["OMS_OPTIONAL_SWITCH_ON"] if optional_on else [])
    if structural:
        status1 = UNVERIFIED
    else:
        status1 = OWNER_ACTION if codes1 else PASS
    tier1 = _result("C10_OMS_TIER_1_SIGNOFF", status1, codes1 if not structural else [], {
        "tier_1_total": len(TIER_1_NAMES), "tier_1_enabled": len(TIER_1_NAMES) - len(tier1_off), "tier_1_disabled": tier1_off,
        "keep_off_enabled": keep_on, "keep_off_owner_signed_on": keep_signed, "optional_enabled": optional_on,
    })
    tier2_off = [n for n in TIER_2_NAMES if cur.get(n) is not True]
    status2 = UNVERIFIED if structural else (OWNER_ACTION if tier2_off else PASS)
    tier2 = _result("C11_OMS_TIER_2_SCALE_SIGNOFF", status2, ["OMS_TIER_2_OFF"] if tier2_off and not structural else [], {
        "tier_2_total": len(TIER_2_NAMES), "tier_2_enabled": len(TIER_2_NAMES) - len(tier2_off), "tier_2_disabled": tier2_off,
        "configured_cap_reaches_tier_2_step": None if cap is None else cap >= TIER2_FROM_USD,
        "tier_2_step_usd": TIER2_FROM_USD,
    })
    return [structure, tier1, tier2]


# ------------------------------------------------------------------------------------------------------------- stages


def _stage(stage: str, name: str, capital: str, required: Sequence[str], checks: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    statuses = {cid: checks[cid]["status"] for cid in required}
    verdict = _VERDICT_BY_STATUS[_worst(list(statuses.values()))]
    return {
        "stage": stage, "name": name, "capital": capital, "required_check_ids": list(required), "verdict": verdict,
        "failed_check_ids": [c for c, s in statuses.items() if s == FAIL],
        "unverified_check_ids": [c for c, s in statuses.items() if s == UNVERIFIED],
        "owner_action_check_ids": [c for c, s in statuses.items() if s == OWNER_ACTION],
        "exact_remaining_blockers": [{"check_id": c, "status": s, "action": REMEDIATION[c]} for c, s in statuses.items() if s != PASS],
    }


def _stages(checks: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    one = _stage("stage_1", "Zero-Collateral Atomic Launch (gas only)", "No directional collateral; a gas reserve only.",
                 STAGE_1_CHECKS, checks) | {"notes": list(_STAGE_1_NOTES), "per_module_evidence_source": "apex.zero_collateral_golive_readiness"}
    two = _stage("stage_2", "Delta-Neutral Yield (10k to 30k)", "10,000 to 30,000 dollars of margin and collateral.",
                 STAGE_2_COMMON_CHECKS, checks)
    two |= {"verdict": RESEARCH_ONLY, "structural_blockers": list(_STAGE_2_BLOCKERS), "live_capable_execution_path": False}
    first = _stage("stage_3", "Funded Hyperliquid Core", "10,000 to 30,000 dollars on Hyperliquid.", STAGE_3_FIRST_DOLLAR_CHECKS, checks)
    scale = _stage("stage_3", "Funded Hyperliquid Core", "10,000 to 30,000 dollars on Hyperliquid.", STAGE_3_SCALE_CHECKS, checks)
    three = scale | {"first_funded_dollar_verdict": first["verdict"], "first_funded_dollar_required_check_ids": list(STAGE_3_FIRST_DOLLAR_CHECKS),
                     "first_funded_dollar_blockers": first["exact_remaining_blockers"], "notes": list(_STAGE_3_NOTES)}
    return {"stage_1_zero_collateral_atomic": one, "stage_2_delta_neutral_yield": two, "stage_3_funded_hyperliquid_core": three}


# ------------------------------------------------------------------------------------------------- pre-account readiness

# Checks this repository can prove on its own. An OWNER_ACTION here means the engineering passed and only an owner setting is left.
ENGINEERING_CHECK_IDS = ("C01_CORE_FILES_16", "C02_SECURITY_AUDIT_7_OF_7", "C03_MAINNET_DISARMED",
                         "C05_THREE_PLANE_OPERATIONAL_ISOLATION", "C06_TESTNET_RUNNERS_HEALTH_PARITY", "C07_DRY_RUN_FRESH_PASSING",
                         "C08_RISK_LIMITS_AND_STEP_RAMP", "C09_OMS_SWITCH_STRUCTURE_21")
# Checks that wait on the owner's real account facts or on owner sign-off of Lane B switches.
OWNER_ACCOUNT_CHECK_IDS = ("C04_THREE_PLANE_ACCOUNT_ISOLATION", "C10_OMS_TIER_1_SIGNOFF", "C11_OMS_TIER_2_SCALE_SIGNOFF")
CONFIG_RUNNER_STEP = "CONFIG_RUNNER_ALIGNMENT"
CONFIG_RUNNER_ACTION = ("state/mainnet/config.json names a testnet runner that is no longer the active copy in state/testnet/runner.txt. "
                        "Mainnet's own readiness check reads the config's runner, so the owner sets runner to the active copy before arming.")
_PRE_ACCOUNT_HEADLINES = {
    True: "All engineering checks pass. Only the real Hyperliquid account connection and owner approvals remain.",
    False: "Engineering checks are still open. Close them before the real account is connected.",
}


def _pre_account_metrics(ordered: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    by_id = {c["check_id"]: c for c in ordered}
    done = sum(by_id[cid]["status"] in (PASS, OWNER_ACTION) for cid in ENGINEERING_CHECK_IDS)
    total = len(ENGINEERING_CHECK_IDS)
    pct = (Decimal(done) * Decimal(100) / Decimal(total)).quantize(Decimal("0.01"))
    steps = [{"step_id": cid, "status": by_id[cid]["status"], "action": by_id[cid]["remediation"]}
             for cid in (*ENGINEERING_CHECK_IDS, *OWNER_ACCOUNT_CHECK_IDS)
             if by_id[cid]["status"] == OWNER_ACTION or (cid in OWNER_ACCOUNT_CHECK_IDS and by_id[cid]["status"] != PASS)]
    active = by_id["C06_TESTNET_RUNNERS_HEALTH_PARITY"]["evidence"].get("active_runner")
    if isinstance(active, Mapping) and active.get("config_runner_matches_active") is False:
        steps.append({"step_id": CONFIG_RUNNER_STEP, "status": OWNER_ACTION, "action": CONFIG_RUNNER_ACTION})
    return {
        "pre_account_engineering_checks_passed": done,
        "pre_account_engineering_checks_total": total,
        "pre_account_engineering_readiness_pct": str(pct),
        "pre_account_headline": _PRE_ACCOUNT_HEADLINES[done == total],
        "remaining_owner_account_steps": steps,
    }


# ------------------------------------------------------------------------------------------------------------ public API


def render_oms_switch_table() -> str:
    """The 21-switch recommendation table as Markdown, generated from the catalog so the pending doc cannot drift from it."""
    labels = {TIER_1: "Tier 1: ON before the first funded dollar", TIER_2: "Tier 2: ON before the 10k to 30k step", KEEP_OFF: "Keep OFF"}
    lines = ["| # | Switch | Recommendation | Scope | Guards against | Friction if ON | Level | Drill | Runbook sign-off |",
             "|---|---|---|---|---|---|---|---|---|"]
    for i, s in enumerate(OMS_SWITCH_CATALOG, start=1):
        lines.append(f"| {i} | `{s.name}` | {labels[s.tier]} | {s.scope} | {s.guards} | {s.friction} | {s.friction_level} | {s.drill} | {s.runbook} |")
    return "\n".join(lines)


def build_live_funding_readiness_snapshot(
    repo_root: str | Path | None = None,
    state_dir: str | Path | None = None,
    *,
    now_ms: int | None = None,
    evidence: Mapping[str, Any] | None = None,
    linkage_reader: LinkageReader | None = None,
) -> dict[str, Any]:
    """Build the sealed, viewer-safe pre-funding report from local source, allowlisted state files and sanitized evidence.

    ``evidence`` may carry (all optional, all validated): ``security_audit`` (the ``run_audit`` or ``--json`` result),
    ``expected_core_manifest_sha256``, ``armed_present``, ``mainnet_config``, ``dry_run``, ``testnet_runners``
    ({id: {at_ms, healthy, twin_mismatch}}) and ``three_plane`` (apex_account_mode, builder_account_mode, apex_address,
    builder_address, customer_order_fields_read, shared_keys_hosts_state, optional apex_agent_address and
    expected_sub_accounts). Supplied facts replace what the files would say.

    ``linkage_reader`` (W65 R-103) answers public Hyperliquid info bodies (``{"type": "userRole", "user": ...}`` and
    subAccounts / extraAgents / approvedBuilders). Without it C04 can never PASS: the linkage stays UNVERIFIED.
    """
    clock = time.time_ns() // 1_000_000 if now_ms is None else now_ms
    if type(clock) is not int or clock <= 0:
        raise ValueError("now_ms must be a positive integer epoch millisecond")
    root = Path(__file__).resolve().parents[1] if repo_root is None else Path(repo_root).absolute()
    state = root / "state" if state_dir is None else Path(state_dir).absolute()
    ev: Mapping[str, Any] = evidence if isinstance(evidence, Mapping) else {}

    config_reason = "OK"
    config: Mapping[str, Any] | None = ev.get("mainnet_config") if isinstance(ev.get("mainnet_config"), Mapping) else None
    if config is None:
        config, config_reason = _read_json(state, state / "mainnet" / "config.json")
    dry: Mapping[str, Any] | None = ev.get("dry_run") if isinstance(ev.get("dry_run"), Mapping) else None
    dry_reason = "OK"
    if dry is None:
        dry, dry_reason = _read_json(state, state / "mainnet" / "dry_run.json")

    receipt, receipt_status = _load_pre_account_receipt(state, clock)

    oms_text, _ = _read_source(root, OMS_SWITCHES_PATH)
    oms = audit_oms_switches_source(oms_text)
    if oms_text is None:
        oms["issues"] = ["OMS_FILE_MISSING"]

    risk, cap = _check_risk_limits(root, config, config_reason)
    config_cap = _decimal(config.get("cap_usd")) if config is not None else None
    audit_supplied = isinstance(ev.get("security_audit"), Mapping)
    ordered = [
        _check_core_files(root, ev),
        _check_security_audit(ev.get("security_audit")) if audit_supplied else _check_security_audit_from_receipt(receipt, receipt_status),
        _check_disarmed(state, ev),
        _check_account_isolation(config, ev, linkage_reader),
        _check_operational_isolation(root, ev, receipt, receipt_status),
        _check_testnet_runners(root, state, config, ev, clock, oms["switches"]),
        _check_dry_run(dry, dry_reason, config_cap, clock, config),
        risk,
        *_check_oms(oms, cap),
    ]
    checks = {c["check_id"]: c for c in ordered}
    stages = _stages(checks)
    three = stages["stage_3_funded_hyperliquid_core"]
    receipt_used = [c["check_id"] for c in ordered if receipt_status == "VERIFIED" and (
        (c["check_id"].startswith("C02") and not audit_supplied and c["evidence"].get("evidence_source") == "pre_account_receipt")
        or (c["check_id"].startswith("C05") and c["evidence"].get("facts_from_receipt") is True))]
    snapshot = {
        "schema": SCHEMA, "execution_mode": EXECUTION_MODE, "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE, "viewer_safe": True, "as_of_ms": clock,
        "authorizes_capital": False, "arming_performed": False, "oms_switches_edited": False,
        "overall": {
            "gas_only_stage_1_verdict": stages["stage_1_zero_collateral_atomic"]["verdict"],
            "delta_neutral_stage_2_verdict": stages["stage_2_delta_neutral_yield"]["verdict"],
            "funded_stage_3_first_dollar_verdict": three["first_funded_dollar_verdict"],
            "funded_stage_3_10k_30k_verdict": three["verdict"],
            "headline": _HEADLINES[three["verdict"]],
            "failed_check_ids": [c["check_id"] for c in ordered if c["status"] == FAIL],
            "unverified_check_ids": [c["check_id"] for c in ordered if c["status"] == UNVERIFIED],
            "owner_action_check_ids": [c["check_id"] for c in ordered if c["status"] == OWNER_ACTION],
            **_pre_account_metrics(ordered),
        },
        "pre_account_receipt": {
            "schema": RECEIPT_SCHEMA, "status": receipt_status,
            "observed_at_ms": receipt["observed_at_ms"] if receipt is not None else None,
            "age_hours": _age_hours(clock - receipt["observed_at_ms"]) if receipt is not None else None,
            "used_for_check_ids": receipt_used,
        },
        "checks": ordered,
        "stages": stages,
        "oms_switch_audit": _oms_audit_block(oms),
    }
    snapshot = _scrub(snapshot)
    return snapshot | {"snapshot_sha256": _seal(snapshot)}


def _run_security_audit(root: Path) -> dict[str, Any]:
    """CLI convenience: the repository's own offline static audit. Imported here so the library path stays import-free."""
    from apex.security_audit import run_audit
    return run_audit(root)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m apex.live_funding_readiness_verifier",
                                     description="Read-only pre-funding verification gate. Sends nothing, arms nothing, edits nothing.")
    parser.add_argument("--repo-root", type=Path, default=None, help="Repository root (default: this checkout).")
    parser.add_argument("--state-dir", type=Path, default=None, help="State directory (default: <repo-root>/state).")
    parser.add_argument("--now-ms", type=int, default=None, help="Fixed epoch milliseconds, to reproduce a snapshot.")
    parser.add_argument("--evidence", type=Path, default=None, help="Sanitized evidence JSON file (see build_live_funding_readiness_snapshot).")
    parser.add_argument("--security-audit-report", type=Path, default=None, help="Saved output of python -m apex.security_audit --json.")
    parser.add_argument("--run-security-audit", action="store_true", help="Run the offline static security audit now.")
    parser.add_argument("--hl-linkage", type=Path, default=None,
                        help="Captured public Hyperliquid linkage answers (apex.hl_linkage_capture.v1, 24 hours or newer) for C04.")
    parser.add_argument("--oms-table", action="store_true", help="Print the 21-switch Markdown table and exit.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print the full snapshot as JSON.")
    args = parser.parse_args(argv)
    if args.oms_table:
        print(render_oms_switch_table())
        return 0
    root = Path(__file__).resolve().parents[1] if args.repo_root is None else args.repo_root.absolute()
    evidence: dict[str, Any] = {}
    if args.evidence is not None:
        doc, _ = _read_json(args.evidence.absolute().parent, args.evidence.absolute())
        evidence.update(doc or {})
    if args.security_audit_report is not None:
        doc, _ = _read_json(args.security_audit_report.absolute().parent, args.security_audit_report.absolute())
        evidence["security_audit"] = doc
    elif args.run_security_audit:
        evidence["security_audit"] = _run_security_audit(root)
    reader = None
    if args.hl_linkage is not None:
        capture, _ = _read_json(args.hl_linkage.absolute().parent, args.hl_linkage.absolute())
        reader = linkage_reader_from_capture(capture, time.time_ns() // 1_000_000 if args.now_ms is None else args.now_ms)
    snapshot = build_live_funding_readiness_snapshot(root, args.state_dir, now_ms=args.now_ms, evidence=evidence,
                                                     linkage_reader=reader)
    if args.as_json:
        print(json.dumps(snapshot, indent=2, sort_keys=True, default=str))
    else:
        overall = snapshot["overall"]
        print(f"Live funding readiness ({SCHEMA}), snapshot {snapshot['snapshot_sha256'][:12]}")
        print(f"  Stage 1 gas-only atomic      : {overall['gas_only_stage_1_verdict']}")
        print(f"  Stage 2 delta-neutral yield  : {overall['delta_neutral_stage_2_verdict']}")
        print(f"  Stage 3 first funded dollar  : {overall['funded_stage_3_first_dollar_verdict']}")
        print(f"  Stage 3 10k-30k step         : {overall['funded_stage_3_10k_30k_verdict']}")
        for check in snapshot["checks"]:
            print(f"  [{check['status']:<12}] {check['check_id']}")
        print(f"  {overall['headline']}")
        print("  This report authorizes nothing: owner approval and arming stay with the owner.")
    return 0 if snapshot["overall"]["funded_stage_3_10k_30k_verdict"] == READY_FOR_OWNER else 2


if __name__ == "__main__":
    sys.exit(main())
