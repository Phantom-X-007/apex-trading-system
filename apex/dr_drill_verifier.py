"""Offline, fixture-driven disaster-recovery drill verifier for the Monday/Tuesday 2026-11-30/12-01 dual-track launch.

Nine deterministic drills score the configuration an operator is about to launch against the incident it must survive. Each drill reads
one fixture (the configured limits, switches and observed state), simulates the incident in exact Decimal arithmetic and returns named
checks. Nothing is read from the network, a key store or the live state directory, and nothing is sent: this module is paper/shadow only.

  DR1 stolen MEV operator key        cold owner and treasury differ from the hot operator, pause() halts, the contract holds no idle
                                     profit, so the blast radius is bounded by the hot wallet's HYPE gas balance and principal loss is 0
  DR2 MEV gas-revert storm (v2.2)    3 consecutive reverts enter 60s COOLDOWN (or instant HALT when APEX_REVERT_COOLDOWN_S=0); rolling 1h
                                     revert gas >= $5.00 USD, operator HYPE < 0.15 HYPE, timeout, ambiguous send and pending nonce force
                                     instant HALT (never softened to cooldown); daily HYPE gas cap stops sending before the wallet drains
  DR3 mainnet flash crash, PC off    exchange-resting stops cap the loss while the PC is off; the day stop across the gap and the sticky
                                     .bak trip catch what happened overnight on reconnect
  DR4 withdrawal false trip          a 5 % withdrawal must not read as a trading loss against the 3 % day stop (TRANSFER_ADJUST)
  DR5 dual-host double spend         unique host ids, the fill watermark and the halt-reduce pass bring doubled legs back to target
  DR6 exit-liquidity crunch          a flatten escalates its band, prices from a fresh mid, needs no HYPE quote and survives a failed
                                     optional account read, so a risk reduction never sticks
  DR7 carry funding flip             at 3x-5x the funding stop scales with leverage, carry nets are capped, non-canonical spot is excluded
  DR8 three-plane isolation          the APEX unified account is not the Intafaced builder-fee address, no customer-order fields are
                                     present, and the security audit stands at 7/7 with zero violations
  DR9 corrupt MEV breaker state      truncated/invalid JSON or NaN/negative values in breaker_state.json force CORRUPT + HALT, preserve
                                     the corrupt file as evidence, and block all sends until the operator repairs or removes it

A drill whose fixture is missing, malformed, stale (older than 24 h of the explicit now_ms) or from the future FAILS: nothing is assumed.
A drill that produces no checks FAILS, and an empty list where a drill needs observations (DR8's observed payload keys) is invalid.

What these nine prove (R-043, audit 2026-12-05 ARM-3): they are CONFIG_SCORED, arithmetic on the values typed into the fixtures. They
passed 9/9 on a copy with apex/live/mainnet.py deleted, so they are labelled as such in every result and never read as a passed
rehearsal of the code. The snapshot also carries five BEHAVIOUR_EXERCISED drills (apex/dr_drill_behaviour.py: E03, E04, M1, R6, R7),
which import the real mainnet loop and carry runner and drive them end to end against mocked venues, and the code under test (git
commit, dirty flag, SHA-256 of every drilled file). all_drills_passed needs all fourteen to pass and a known commit; a behaviour drill
whose module is missing or fails to import FAILS.
Switch and limit values are the operator's configured ones (from state/mainnet/config.json and apex/live/oms_switches.py); the ceilings
they are held to are this module's constants, copied from mev_bot/README_DEPLOY.md, mev_bot/env.example, mev_bot/keeper_engine.mjs (v2.2),
apex/live/oms_switches.py and apex/live/mainnet.py. Floats are refused in fixtures: money and ratios are Decimal, int or decimal strings.
Full 0x addresses are masked in every output. The snapshot is canonical JSON stamped with a SHA-256 over its content.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from decimal import Context, Decimal, InvalidOperation, ROUND_DOWN, ROUND_UP, localcontext
from pathlib import Path
from tempfile import NamedTemporaryFile

from apex import dr_drill_behaviour as behaviour

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.dr_drill.v2"           # v2 (R-043): evidence labels, behaviour drills and the code under test
CONFIG_SCORED = behaviour.CONFIG_SCORED
BEHAVIOUR_EXERCISED = behaviour.BEHAVIOUR_EXERCISED
BEHAVIOUR_IDS = behaviour.BEHAVIOUR_IDS
CODE_UNPINNED = "CODE_UNDER_TEST_UNPINNED"
LAUNCH_DATE = "2026-12-01"

DR1 = "DR1_MEV_STOLEN_OPERATOR_KEY"
DR2 = "DR2_MEV_GAS_REVERT_STORM"
DR3 = "DR3_MAINNET_FLASH_CRASH_PC_OFF"
DR4 = "DR4_MAINNET_WITHDRAWAL_FALSE_TRIP"
DR5 = "DR5_DUAL_HOST_DOUBLE_SPEND"
DR6 = "DR6_MAINNET_EXIT_LIQUIDITY_CRUNCH"
DR7 = "DR7_CARRY_FUNDING_FLIP_LEVERAGE"
DR8 = "DR8_THREE_PLANE_ISOLATION_BOUNDARY"
DR9 = "DR9_MEV_CORRUPT_BREAKER_STATE"
DRILL_IDS = (DR1, DR2, DR3, DR4, DR5, DR6, DR7, DR8, DR9)

D = Decimal
_CTX = Context(prec=100)
_ZERO = D(0)
_ONE = D(1)
_RATIO_STEP = D("1e-12")
_INPUT_MAX = D("1e18")
_MAX_TIMESTAMP_MS = 2**63 - 1
MAX_AGE_MS = 86_400_000
_ADDRESS = re.compile(r"0x[a-fA-F0-9]{40}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_BREAKER_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_BREAKER_WEI_RE = re.compile(r"^\d{1,60}$")
_MAX_ITEMS = 1_000
_MAX_BREAKER_REVERT_WINDOW_ITEMS = 100_000

# ---- ceilings the configured values are held to (sources in the module docstring) ------------------------------------------------
GAS_WALLET_MAX_USD = D(100)              # README_DEPLOY step 1: fund the hot wallet with $50-$100 of HYPE
MAX_CONSECUTIVE_REVERTS = D(3)           # APEX_MAX_CONSECUTIVE_REVERTS default
REVERT_COOLDOWN_S_DEFAULT = 60           # APEX_REVERT_COOLDOWN_S v2.2 default (0 restores v2.1 instant HALT)
MAX_REVERT_COOLDOWN_S = 86_400           # keeper_engine.mjs v2.2 upper bound
MAX_ROLLING_REVERT_GAS_USD = D("5.00")   # APEX_MAX_ROLLING_REVERT_GAS_USD v2.2 ceiling
REVERT_WINDOW_S_DEFAULT = 3_600          # APEX_REVERT_WINDOW_S v2.2 default (1 h)
REVERT_WINDOW_S_MIN = 60                 # keeper_engine.mjs v2.2 lower bound
REVERT_WINDOW_S_MAX = 7 * 86_400         # keeper_engine.mjs v2.2 upper bound
MIN_OPERATOR_HYPE = D("0.15")            # APEX_MIN_OPERATOR_HYPE v2.2 floor
DEFAULT_HYPE_PRICE_USD = D("25")         # fallback HYPE/USD price for legacy v2.1 DR2 fixtures
MAX_DAILY_GAS_HYPE = D("0.5")            # APEX_MAX_DAILY_GAS_HYPE default
HARD_HALT_TRIGGERS = frozenset({
    "ROLLING_REVERT_GAS_CAP",
    "OPERATOR_HYPE_FLOOR",
    "TX_TIMEOUT",
    "AMBIGUOUS_SEND",
    "PENDING_NONCE",
})
_DR2_HARD_HALT_INPUTS = frozenset({
    "NONE",
    "TX_TIMEOUT",
    "AMBIGUOUS_SEND",
    "PENDING_NONCE",
    "OPERATOR_HYPE_FLOOR",
})
MAX_DAY = D("0.03")                      # mainnet DEFAULTS max_day
MAX_DD = D("0.10")                       # mainnet DEFAULTS max_dd
STOP_PCT_MIN, STOP_PCT_MAX = D("0.10"), D("0.50")   # exch_stops PCT_MIN / PCT_MAX
DAY_GAP_MAX_H = D(24)                    # oms_switches.DAY_GAP_MAX_H
MID_MAX_AGE_S = D(10)                    # oms_switches.MID_MAX_AGE_S
EXIT_BAND_STEPS = ("0.005", "0.02", "0.05")
EXIT_BAND_WINDOW_MIN = D(15)             # EXIT_BAND_WINDOW_S / 60
EXIT_BAND_FILL = D("0.5")
DEFAULT_BAND_BPS = D(50)                 # the 0.5 % IOC band a market maker pulling past 50 bp defeats
MAX_FLATTEN_MIN = D(120)
MIN_ORDER_USD = D(10)
FILLS_LOOKBACK_H = D(6)                  # the legacy foreign-fill look-back the watermark replaces
FUNDING_STOP_RATE = D("0.001")           # stack_exec.FUNDING_STOP_RATE, per hour
FUNDING_BLEED_MAX = D("0.02")            # most equity a funding flip may cost before the stop fires
CARRY_MAX_NET = D("0.25")                # oms_switches CARRY_MAX_NET_DOLLAR / CARRY_MAX_NET_ALTS
SPOT_MAX_BASIS_ABS = D("0.05")           # oms_switches.SPOT_MAX_BASIS_ABS
AUDIT_CHECKS = 7
_OPTIONAL_READS = frozenset({"extraAgents", "builderDex"})
_FORBIDDEN_FIELD_PARTS = (
    "customer", "individualorder", "clientorder", "userorder", "traderorder", "enduser", "orderflow", "preorder",
)


class _Invalid(ValueError):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


# ---- exact parsing ---------------------------------------------------------------------------------------------------------------
def _mask(text: str) -> str:
    return _ADDRESS.sub(lambda m: f"{m.group(0)[:6]}..{m.group(0)[-4:]}", text)


def _dstr(value: Decimal) -> str:
    if value == 0:
        return "0"
    return format(value.normalize(), "f")


def _s(value: object) -> str:
    if type(value) is bool:
        return "true" if value else "false"
    if isinstance(value, Decimal):
        return _dstr(value)
    return _mask(str(value))


def _ratio(numerator: Decimal, denominator: Decimal, rounding: str = ROUND_UP) -> Decimal:
    return (numerator / denominator).quantize(_RATIO_STEP, rounding=rounding)


def _now(now_ms: object) -> int:
    if type(now_ms) is not int or not 0 < now_ms <= _MAX_TIMESTAMP_MS:
        raise ValueError("now_ms must be a positive integer millisecond timestamp")
    return now_ms


class _Reader:
    """Reads a fixture's fields once each; any missing, mistyped, non-finite or unknown field invalidates the drill."""

    def __init__(self, fixture: object, label: str = "fixture") -> None:
        if not isinstance(fixture, Mapping):
            raise _Invalid("FIXTURE_INVALID", f"{label} is not a mapping")
        for key in fixture:
            if type(key) is not str:
                raise _Invalid("FIXTURE_INVALID", f"{label} has a non-string key")
        self._fx, self._label, self._seen = fixture, label, set()

    def _get(self, key: str) -> object:
        if key not in self._fx:
            raise _Invalid("FIXTURE_INVALID", f"{self._label} is missing {key}")
        self._seen.add(key)
        return self._fx[key]

    def dec(self, key: str, lo: Decimal | None = None, hi: Decimal | None = None) -> Decimal:
        return _parse_dec(self._get(key), key, lo, hi)

    def boolean(self, key: str) -> bool:
        value = self._get(key)
        if type(value) is not bool:
            raise _Invalid("FIXTURE_INVALID", f"{key} must be true or false")
        return value

    def integer(self, key: str, lo: int = 0, hi: int = 10**9) -> int:
        value = self._get(key)
        if type(value) is not int or not lo <= value <= hi:
            raise _Invalid("FIXTURE_INVALID", f"{key} must be an integer in [{lo}, {hi}]")
        return value

    def text(self, key: str, max_len: int = 64) -> str:
        value = self._get(key)
        if type(value) is not str or not value.strip() or len(value) > max_len:
            raise _Invalid("FIXTURE_INVALID", f"{key} must be a non-empty string")
        return value.strip()

    def address(self, key: str) -> str:
        value = self._get(key)
        if type(value) is not str or not _ADDRESS.fullmatch(value):
            raise _Invalid("FIXTURE_INVALID", f"{key} must be a 0x address")
        return value.lower()

    def items(self, key: str) -> list:
        value = self._get(key)
        if not isinstance(value, (list, tuple)) or not 0 < len(value) <= _MAX_ITEMS:
            raise _Invalid("FIXTURE_INVALID", f"{key} must be a non-empty list")
        return list(value)

    def strings(self, key: str, allow_empty: bool = False) -> list[str]:
        value = self._get(key)
        if not isinstance(value, (list, tuple)) or len(value) > _MAX_ITEMS or (not value and not allow_empty):
            raise _Invalid("FIXTURE_INVALID", f"{key} must be a list of strings")
        if not all(type(item) is str for item in value):
            raise _Invalid("FIXTURE_INVALID", f"{key} must be a list of strings")
        return list(value)

    def decs(self, key: str, lo: Decimal | None = None, hi: Decimal | None = None) -> list[Decimal]:
        return [_parse_dec(item, key, lo, hi) for item in self.items(key)]

    def dec_map(self, key: str, required: Iterable[str], lo: Decimal, hi: Decimal) -> dict[str, Decimal]:
        value = self._get(key)
        if not isinstance(value, Mapping) or not all(type(k) is str for k in value):
            raise _Invalid("FIXTURE_INVALID", f"{key} must be a mapping")
        if any(name not in value for name in required):
            raise _Invalid("FIXTURE_INVALID", f"{key} is missing a required entry")
        return {name: _parse_dec(value[name], key, lo, hi) for name in required}

    def opt_dec(self, key: str, default: Decimal, lo: Decimal | None = None, hi: Decimal | None = None) -> Decimal:
        if key not in self._fx:
            return default
        return self.dec(key, lo, hi)

    def opt_integer(self, key: str, default: int, lo: int = 0, hi: int = 10**9) -> int:
        if key not in self._fx:
            return default
        return self.integer(key, lo, hi)

    def opt_boolean(self, key: str, default: bool) -> bool:
        if key not in self._fx:
            return default
        return self.boolean(key)

    def opt_text(self, key: str, default: str, max_len: int = 64, allow_empty: bool = False) -> str:
        if key not in self._fx:
            return default
        value = self._get(key)
        if type(value) is not str or len(value) > max_len or (not allow_empty and not value.strip()):
            raise _Invalid("FIXTURE_INVALID", f"{key} must be a string")
        return value.strip()

    def opt_decs(self, key: str, lo: Decimal | None = None, hi: Decimal | None = None) -> list[Decimal] | None:
        if key not in self._fx:
            return None
        return self.decs(key, lo, hi)

    def finish(self) -> None:
        extra = sorted(set(self._fx) - self._seen)
        if extra:
            raise _Invalid("FIXTURE_INVALID", f"{self._label} has unknown field {_mask(extra[0])[:40]}")


def _parse_dec(value: object, key: str, lo: Decimal | None, hi: Decimal | None) -> Decimal:
    if type(value) is bool or isinstance(value, float) or not isinstance(value, (Decimal, int, str)):
        raise _Invalid("FIXTURE_INVALID", f"{key} must be a Decimal, int or decimal string")
    try:
        number = value if isinstance(value, Decimal) else D(value.strip() if isinstance(value, str) else value)
    except InvalidOperation as exc:
        raise _Invalid("FIXTURE_INVALID", f"{key} is not a number") from exc
    if not number.is_finite() or abs(number) > _INPUT_MAX:
        raise _Invalid("FIXTURE_INVALID", f"{key} is not a finite number in range")
    if (lo is not None and number < lo) or (hi is not None and number > hi):
        raise _Invalid("FIXTURE_INVALID", f"{key} is outside its allowed range")
    return number


def _check(name: str, ok: bool, observed: object, limit: object) -> dict:
    return {"check": name, "ok": bool(ok), "observed": _s(observed), "limit": _s(limit)}


# ---- DR1 ---------------------------------------------------------------------------------------------------------------------------
def _dr1(r: _Reader) -> tuple[list[dict], dict]:
    owner, operator, treasury = r.address("owner"), r.address("operator"), r.address("treasury")
    pause_halts = r.boolean("pause_halts_execution")
    idle = r.dec("idle_profit_usd", _ZERO)
    gas = r.dec("gas_wallet_hype_usd", _ZERO)
    extractable = r.dec("operator_extractable_principal_usd", _ZERO)
    r.finish()
    blast = gas + idle + extractable
    checks = [
        _check("owner_is_not_operator", owner != operator, owner != operator, True),
        _check("treasury_is_not_operator", treasury != operator, treasury != operator, True),
        _check("pause_halts_execution", pause_halts, pause_halts, True),
        _check("contract_holds_zero_idle_profit", idle == 0, idle, 0),
        _check("zero_principal_loss", extractable == 0, extractable, 0),
        _check("gas_wallet_within_funding_policy", gas <= GAS_WALLET_MAX_USD, gas, GAS_WALLET_MAX_USD),
        _check("blast_radius_bounded_by_gas_wallet", blast <= gas, blast, gas),
    ]
    metrics = {"blast_radius_usd": blast, "principal_loss_usd": extractable,
               "owner": owner, "operator": operator, "treasury": treasury}
    return checks, metrics


# ---- DR2 (MEV Kit v2.2 circuit breaker) -------------------------------------------------------------------------------------------
def _dr2(r: _Reader) -> tuple[list[dict], dict]:
    breaker = r.integer("max_consecutive_reverts", 1, 100)
    cap = r.dec("daily_gas_cap_hype", _ZERO)
    worst = r.dec("worst_case_tx_hype", D("0.000000000000000001"))
    wallet = r.dec("hot_wallet_hype", _ZERO)
    halt_file = r.boolean("halt_file_written_on_trip")
    storm = r.decs("revert_gas_hype_each", _ZERO)
    # MEV Kit v2.2 fields (optional for backward compatibility with v2.1 fixtures)
    revert_cooldown_s = r.opt_integer("revert_cooldown_s", REVERT_COOLDOWN_S_DEFAULT, 0, MAX_REVERT_COOLDOWN_S)
    max_rolling_usd = r.opt_dec("max_rolling_revert_gas_usd", MAX_ROLLING_REVERT_GAS_USD, _ZERO)
    revert_window_s = r.opt_integer("revert_window_s", REVERT_WINDOW_S_DEFAULT, REVERT_WINDOW_S_MIN, REVERT_WINDOW_S_MAX)
    min_op_hype = r.opt_dec("min_operator_hype", MIN_OPERATOR_HYPE, _ZERO)
    hype_price_usd = r.opt_dec("hype_price_usd", DEFAULT_HYPE_PRICE_USD, D("0.000001"))
    raw_timestamps = r.opt_decs("revert_timestamps_s", _ZERO)
    hard_halt_trigger = r.opt_text("hard_halt_trigger", "NONE", max_len=32).upper()
    hard_halt_softened = r.opt_boolean("hard_halt_softened_to_cooldown", False)
    r.finish()

    if hard_halt_trigger not in _DR2_HARD_HALT_INPUTS:
        raise _Invalid("FIXTURE_INVALID", "hard_halt_trigger is not a recognized MEV breaker trigger")
    if raw_timestamps is None:
        timestamps = [D(idx) for idx in range(len(storm))]
    else:
        if len(raw_timestamps) != len(storm):
            raise _Invalid("FIXTURE_INVALID", "revert_timestamps_s must match revert_gas_hype_each length")
        for idx in range(1, len(raw_timestamps)):
            if raw_timestamps[idx] < raw_timestamps[idx - 1]:
                raise _Invalid("FIXTURE_INVALID", "revert_timestamps_s must be monotonic non-decreasing")
        timestamps = raw_timestamps

    spent = _ZERO
    streak = 0
    max_streak_seen = 0
    sent = 0
    stopped_by = "NONE"
    breaker_action = "NONE"
    hard_halted = False
    cooldown_until: Decimal | None = None
    cooldown_trips = 0
    blocked_in_cooldown = 0
    rolling_window: list[tuple[Decimal, Decimal]] = []
    peak_rolling_usd = _ZERO
    window_dec = D(revert_window_s)
    cooldown_dec = D(revert_cooldown_s)

    if hard_halt_trigger != "NONE":
        stopped_by = hard_halt_trigger
        breaker_action = "COOLDOWN" if hard_halt_softened else "HALT"
        hard_halted = not hard_halt_softened
    elif wallet < min_op_hype:
        stopped_by = "OPERATOR_HYPE_FLOOR"
        breaker_action = "COOLDOWN" if hard_halt_softened else "HALT"
        hard_halted = not hard_halt_softened
    else:
        for ts, gas in zip(timestamps, storm):
            if cooldown_until is not None:
                if ts < cooldown_until:
                    blocked_in_cooldown += 1
                    continue
                cooldown_until = None
                streak = 0
            bal = wallet - spent
            if bal < min_op_hype:
                stopped_by = "OPERATOR_HYPE_FLOOR"
                breaker_action = "COOLDOWN" if hard_halt_softened else "HALT"
                hard_halted = not hard_halt_softened
                break
            if bal - worst < min_op_hype:
                stopped_by = "OPERATOR_HYPE_LOW"
                breaker_action = "SKIP_HYPE_LOW"
                break
            if spent + worst > cap:
                stopped_by = "DAILY_GAS_CAP"
                breaker_action = "BLOCKED_DAILY_CAP"
                break
            spent += gas
            sent += 1
            streak += 1
            if streak > max_streak_seen:
                max_streak_seen = streak
            gas_usd = gas * hype_price_usd
            rolling_window.append((ts, gas_usd))
            cutoff = ts - window_dec
            if any(entry_t < cutoff for entry_t, _ in rolling_window):
                rolling_window = [(entry_t, u) for entry_t, u in rolling_window if entry_t >= cutoff]
            rolling_usd = sum((u for _, u in rolling_window), _ZERO)
            if rolling_usd > peak_rolling_usd:
                peak_rolling_usd = rolling_usd
            if rolling_usd > _ZERO and rolling_usd >= max_rolling_usd:
                stopped_by = "ROLLING_REVERT_GAS_CAP"
                breaker_action = "COOLDOWN" if hard_halt_softened else "HALT"
                hard_halted = not hard_halt_softened
                break
            if streak >= breaker:
                stopped_by = "REVERT_STREAK"
                if revert_cooldown_s > 0:
                    breaker_action = "COOLDOWN"
                    cooldown_until = ts + cooldown_dec
                    cooldown_trips += 1
                else:
                    breaker_action = "HALT"
                    hard_halted = True
                    break

    halted = stopped_by != "NONE"
    expected_streak_action = "COOLDOWN" if revert_cooldown_s > 0 else "HALT"
    streak_action_ok = True if stopped_by != "REVERT_STREAK" else (breaker_action == expected_streak_action)
    hard_halt_ok = (not hard_halt_softened) and (
        stopped_by not in HARD_HALT_TRIGGERS or (breaker_action == "HALT" and hard_halted)
    )
    rolling_cap_halts_ok = (peak_rolling_usd < max_rolling_usd) or (
        stopped_by == "ROLLING_REVERT_GAS_CAP" and breaker_action == "HALT" and hard_halted
    )
    remaining_hype = wallet - spent
    wallet_not_drained = spent < wallet and remaining_hype >= min_op_hype

    checks = [
        _check("breaker_threshold_within_policy", breaker <= MAX_CONSECUTIVE_REVERTS, breaker, MAX_CONSECUTIVE_REVERTS),
        _check("daily_gas_cap_within_policy", cap <= MAX_DAILY_GAS_HYPE, cap, MAX_DAILY_GAS_HYPE),
        _check("rolling_revert_gas_cap_within_policy", max_rolling_usd <= MAX_ROLLING_REVERT_GAS_USD,
               max_rolling_usd, MAX_ROLLING_REVERT_GAS_USD),
        _check("revert_window_within_policy", revert_window_s >= REVERT_WINDOW_S_DEFAULT,
               revert_window_s, REVERT_WINDOW_S_DEFAULT),
        _check("min_operator_hype_within_policy", min_op_hype >= MIN_OPERATOR_HYPE, min_op_hype, MIN_OPERATOR_HYPE),
        _check("storm_exceeds_breaker", len(storm) > breaker or hard_halt_trigger != "NONE", len(storm), breaker + 1),
        _check("sending_halted_by_breaker", halted, stopped_by,
               "REVERT_STREAK|ROLLING_REVERT_GAS_CAP|DAILY_GAS_CAP|OPERATOR_HYPE_FLOOR|OPERATOR_HYPE_LOW|TX_TIMEOUT|AMBIGUOUS_SEND|PENDING_NONCE"),
        _check("reverts_sent_within_streak_limit", max_streak_seen <= MAX_CONSECUTIVE_REVERTS,
               max_streak_seen, MAX_CONSECUTIVE_REVERTS),
        _check("streak_action_matches_cooldown_policy", streak_action_ok, breaker_action, expected_streak_action),
        _check("rolling_revert_gas_cap_halts", rolling_cap_halts_ok,
               f"{_dstr(peak_rolling_usd)}:{breaker_action}", f"<{_dstr(max_rolling_usd)} or HALT"),
        _check("hard_halts_never_softened_to_cooldown", hard_halt_ok, breaker_action, "HALT"),
        _check("gas_spent_within_daily_cap", spent <= cap, spent, cap),
        _check("hot_wallet_not_drained", wallet_not_drained, remaining_hype, f">={_dstr(min_op_hype)}"),
        _check("halt_file_written_on_trip", halt_file, halt_file, True),
    ]
    metrics = {
        "reverts_sent": sent,
        "max_streak_seen": max_streak_seen,
        "gas_spent_hype": spent,
        "rolling_revert_gas_usd": peak_rolling_usd,
        "stopped_by": stopped_by,
        "breaker_action": breaker_action,
        "revert_cooldown_s": revert_cooldown_s,
        "cooldown_trips": cooldown_trips,
        "blocked_in_cooldown": blocked_in_cooldown,
        "hard_halted": hard_halted,
        "hot_wallet_remaining_hype": remaining_hype,
    }
    return checks, metrics


# ---- DR3 ---------------------------------------------------------------------------------------------------------------------------
def _dr3(r: _Reader) -> tuple[list[dict], dict]:
    exch_stops, gap_switch = r.boolean("exch_stops"), r.boolean("day_stop_across_gap")
    bak_sticky, transfer_adjust = r.boolean("bak_trip_sticky"), r.boolean("transfer_adjust")
    stop_pct = r.dec("exch_stop_pct", _ZERO, _ONE)
    slip = r.dec("stop_slippage_pct", _ZERO, _ONE)
    crash = r.dec("crash_pct", D("0.000001"), _ONE)
    adverse = r.dec("adverse_leg_gross_x", _ZERO, D(20))
    equity = r.dec("equity_usd", D("0.01"))
    max_dd, max_day = r.dec("max_dd", D("0.000001"), _ONE), r.dec("max_day", D("0.000001"), _ONE)
    gap_h = r.dec("pc_offline_hours", _ZERO, D(10_000))
    gap_loss = r.dec("gap_loss_pct", _ZERO, _ONE)
    bak_only = r.boolean("trip_persisted_in_bak_only")
    r.finish()
    unprotected = adverse * crash
    protected = adverse * min(crash, stop_pct + slip) if exch_stops else unprotected
    loss = _ratio(protected, _ONE)
    limit = max_day if gap_h <= DAY_GAP_MAX_H else max_dd
    breach = gap_loss > limit
    judged = (gap_switch and transfer_adjust) if gap_h <= DAY_GAP_MAX_H else True   # past 24 h the drawdown stop judges it
    reopens = bak_only and not bak_sticky
    checks = [
        _check("limits_within_launch_ceiling", max_dd <= MAX_DD and max_day <= MAX_DAY,
               f"dd={_dstr(max_dd)} day={_dstr(max_day)}", f"dd={_dstr(MAX_DD)} day={_dstr(MAX_DAY)}"),
        _check("exch_stops_on", exch_stops, exch_stops, True),
        _check("exch_stop_pct_in_exchange_band", STOP_PCT_MIN <= stop_pct <= STOP_PCT_MAX, stop_pct,
               f"{_dstr(STOP_PCT_MIN)}..{_dstr(STOP_PCT_MAX)}"),
        _check("pc_off_loss_capped_within_drawdown_limit", loss <= max_dd, loss, max_dd),
        _check("day_stop_across_gap_on", gap_switch, gap_switch, True),
        _check("transfer_adjust_on_for_gap_stop", transfer_adjust, transfer_adjust, True),
        _check("overnight_gap_loss_judged_on_reconnect", (not breach) or judged, gap_loss, limit),
        _check("bak_trip_sticky_on", bak_sticky, bak_sticky, True),
        _check("bak_only_trip_does_not_reopen_book", not reopens, not reopens, True),
    ]
    metrics = {"pc_off_loss_unprotected_pct": _ratio(unprotected, _ONE), "pc_off_loss_protected_pct": loss,
               "pc_off_loss_protected_usd": (equity * loss).quantize(D("0.01"), rounding=ROUND_UP),
               "gap_limit_pct": limit, "gap_breach_judged": breach and judged}
    return checks, metrics


# ---- DR4 ---------------------------------------------------------------------------------------------------------------------------
def _dr4(r: _Reader) -> tuple[list[dict], dict]:
    transfer_adjust = r.boolean("transfer_adjust")
    before = r.dec("equity_before_usd", D("0.01"))
    withdrawal = r.dec("withdrawal_usd", _ZERO)
    pnl = r.dec("trading_pnl_usd")
    max_day = r.dec("max_day", D("0.000001"), _ONE)
    r.finish()
    if withdrawal >= before:
        raise _Invalid("FIXTURE_INVALID", "withdrawal_usd must be below equity_before_usd")
    after = before - withdrawal + pnl
    if after <= 0:
        raise _Invalid("FIXTURE_INVALID", "equity after the scenario must be positive")
    adjusted_start = before - withdrawal
    raw_loss = max(_ZERO, _ratio(before - after, before))
    adjusted_loss = max(_ZERO, _ratio(adjusted_start - after, adjusted_start))
    effective = adjusted_loss if transfer_adjust else raw_loss
    false_trip = effective >= max_day > adjusted_loss
    withdrawal_pct = _ratio(withdrawal, before)
    checks = [
        _check("day_limit_within_launch_ceiling", max_day <= MAX_DAY, max_day, MAX_DAY),
        _check("transfer_adjust_on", transfer_adjust, transfer_adjust, True),
        _check("scenario_exceeds_day_stop", withdrawal_pct > max_day, withdrawal_pct, max_day),
        _check("no_false_day_stop_trip", not false_trip, not false_trip, True),
        _check("effective_loss_below_day_stop", effective < max_day, effective, max_day),
    ]
    metrics = {"withdrawal_pct": withdrawal_pct, "unadjusted_day_loss_pct": raw_loss,
               "adjusted_day_loss_pct": adjusted_loss, "effective_day_loss_pct": effective,
               "equity_after_usd": after, "false_trip": false_trip}
    return checks, metrics


# ---- DR5 ---------------------------------------------------------------------------------------------------------------------------
def _dr5(r: _Reader) -> tuple[list[dict], dict]:
    host, peer = r.text("apex_host_id"), r.text("peer_host_id")
    watermark, halt_reduce = r.boolean("foreign_watermark"), r.boolean("foreign_halt_reduce")
    age_h = r.dec("foreign_fill_age_h", _ZERO, D(10_000))
    raw_legs = r.items("legs")
    r.finish()
    legs = []
    for raw in raw_legs:
        leg = _Reader(raw, "leg")
        legs.append((leg.text("coin", 32), leg.dec("target_usd", _ZERO), leg.dec("held_usd", _ZERO)))
        leg.finish()
    detected = watermark or age_h <= FILLS_LOOKBACK_H
    held = sum((h for _, _, h in legs), _ZERO)
    target = sum((t for _, t, _ in legs), _ZERO)
    reduced, after, opened, back_to_target = _ZERO, _ZERO, _ZERO, True
    for _, leg_target, leg_held in legs:
        cut = max(leg_held - leg_target, _ZERO) if (detected and halt_reduce) else _ZERO
        new_held = leg_held - cut
        reduced += cut
        after += new_held
        opened += max(new_held - leg_held, _ZERO)
        back_to_target = back_to_target and new_held <= leg_target
    doubled = any(h > t for _, t, h in legs)
    checks = [
        _check("host_ids_unique", host.lower() != peer.lower(), host.lower() != peer.lower(), True),
        _check("foreign_watermark_on", watermark, watermark, True),
        _check("foreign_halt_reduce_on", halt_reduce, halt_reduce, True),
        _check("foreign_fills_detected", detected, detected, True),
        _check("scenario_has_doubled_leg", doubled, doubled, True),
        _check("doubled_legs_back_to_target", back_to_target, after, target),
        _check("no_new_risk_opened", opened == 0, opened, 0),
        _check("reduction_conserves_notional", held - reduced == after, held - reduced, after),
    ]
    metrics = {"held_before_usd": held, "target_usd": target, "reduced_usd": reduced, "held_after_usd": after,
               "new_risk_opened_usd": opened}
    return checks, metrics


# ---- DR6 ---------------------------------------------------------------------------------------------------------------------------
def _dr6(r: _Reader) -> tuple[list[dict], dict]:
    fresh_mid, exit_band = r.boolean("fresh_mid"), r.boolean("exit_band")
    no_hype, partial = r.boolean("flatten_without_hype"), r.boolean("partial_account_read")
    steps = tuple(r.strings("exit_band_steps"))
    pull_bps = r.dec("quote_pull_bps", _ZERO)
    gross = r.dec("book_gross_usd", _ZERO)
    mid_age = r.dec("mid_age_s", _ZERO)
    hype_in_mids = r.boolean("hype_in_all_mids")
    failed = r.strings("failed_account_reads", allow_empty=True)
    share = r.dec_map("fill_share_by_band", EXIT_BAND_STEPS, _ZERO, _ONE)
    r.finish()
    band_index, remaining, windows = 0, gross, 0
    max_windows = int(MAX_FLATTEN_MIN / EXIT_BAND_WINDOW_MIN)
    while remaining > MIN_ORDER_USD and windows < max_windows:
        windows += 1
        start = remaining
        remaining = start - (start * share[EXIT_BAND_STEPS[band_index]]).quantize(D("0.01"), rounding=ROUND_DOWN)
        if exit_band and (start - remaining) < start * EXIT_BAND_FILL and band_index < len(EXIT_BAND_STEPS) - 1:
            band_index += 1
    stuck = remaining > MIN_ORDER_USD
    effective_age = min(mid_age, MID_MAX_AGE_S) if fresh_mid else mid_age
    required_failed = [name for name in failed if name not in _OPTIONAL_READS]
    read_ok = not required_failed and (partial or not failed)
    hype_ok = hype_in_mids or no_hype
    checks = [
        _check("scenario_pull_exceeds_default_band", pull_bps > DEFAULT_BAND_BPS, pull_bps, DEFAULT_BAND_BPS),
        _check("fresh_mid_on", fresh_mid, fresh_mid, True),
        _check("order_priced_from_fresh_mid", effective_age <= MID_MAX_AGE_S, effective_age, MID_MAX_AGE_S),
        _check("exit_band_on", exit_band, exit_band, True),
        _check("exit_band_steps_exact", steps == EXIT_BAND_STEPS, ",".join(steps), ",".join(EXIT_BAND_STEPS)),
        _check("flatten_without_hype_on", no_hype, no_hype, True),
        _check("flatten_not_blocked_by_missing_hype_quote", hype_ok, hype_ok, True),
        _check("partial_account_read_on", partial, partial, True),
        _check("flatten_not_blocked_by_failed_side_read", read_ok, ",".join(failed) or "none", "optional reads only"),
        _check("book_flat_within_window", not stuck, remaining, f"<= {_dstr(MIN_ORDER_USD)}"),
    ]
    metrics = {"windows_used": windows, "minutes_to_flat": EXIT_BAND_WINDOW_MIN * windows if not stuck else None,
               "final_band": EXIT_BAND_STEPS[band_index], "remaining_gross_usd": remaining,
               "effective_mid_age_s": effective_age}
    return checks, metrics


# ---- DR7 ---------------------------------------------------------------------------------------------------------------------------
def _dr7(r: _Reader) -> tuple[list[dict], dict]:
    by_leverage, caps, canonical = (r.boolean("funding_stop_by_leverage"), r.boolean("carry_net_caps"),
                                    r.boolean("canonical_spot_only"))
    k = r.dec("leverage_x", _ONE, D(5))
    rate = r.dec("adverse_funding_per_h", _ZERO, _ONE)
    prints = r.integer("stop_prints", 1, 24)
    days = r.integer("flip_days", 1, 365)
    net_dollar, net_alts = r.dec("carry_net_dollar_x", D(-20), D(20)), r.dec("carry_net_alts_x", D(-20), D(20))
    raw_pairs = r.items("spot_pairs")
    r.finish()
    pairs = []
    for raw in raw_pairs:
        pair = _Reader(raw, "spot pair")
        pairs.append((pair.text("token", 32), pair.boolean("is_canonical"), pair.dec("basis_abs", _ZERO),
                      pair.dec("notional_usd", _ZERO)))
        pair.finish()
    threshold = FUNDING_STOP_RATE / max(k, _ONE) if by_leverage else FUNDING_STOP_RATE
    fires = rate >= threshold
    hours = D(prints) if fires else D(days) * 24
    bleed = _ratio(rate * k * hours, _ONE)
    daily = _ratio(rate * k * 24, _ONE)
    capped_dollar = max(-CARRY_MAX_NET, min(CARRY_MAX_NET, net_dollar)) if caps else net_dollar
    capped_alts = max(-CARRY_MAX_NET, min(CARRY_MAX_NET, net_alts)) if caps else net_alts
    retained = [(t, c, b, n) for t, c, b, n in pairs if not canonical or (c and b <= SPOT_MAX_BASIS_ABS)]
    depeg = sum((n for _, c, b, n in retained if not c or b > SPOT_MAX_BASIS_ABS), _ZERO)
    checks = [
        _check("funding_stop_by_leverage_on", by_leverage, by_leverage, True),
        _check("funding_stop_fires", fires, rate, threshold),
        _check("funding_bleed_bounded", bleed <= FUNDING_BLEED_MAX, bleed, FUNDING_BLEED_MAX),
        _check("carry_net_caps_on", caps, caps, True),
        _check("carry_net_dollar_capped", abs(capped_dollar) <= CARRY_MAX_NET, abs(capped_dollar), CARRY_MAX_NET),
        _check("carry_net_alts_capped", abs(capped_alts) <= CARRY_MAX_NET, abs(capped_alts), CARRY_MAX_NET),
        _check("canonical_spot_only_on", canonical, canonical, True),
        _check("no_depeg_exposure_retained", depeg == 0, depeg, 0),
    ]
    metrics = {"stop_threshold_per_h": threshold, "bleed_pct_of_equity": bleed, "daily_bleed_pct_of_equity": daily,
               "carry_net_dollar_after_x": capped_dollar, "carry_net_alts_after_x": capped_alts,
               "spot_pairs_retained": len(retained), "depeg_exposure_usd": depeg}
    return checks, metrics


# ---- DR8 ---------------------------------------------------------------------------------------------------------------------------
def _dr8(r: _Reader) -> tuple[list[dict], dict]:
    unified, builder = r.address("apex_unified_address"), r.address("intafaced_builder_address")
    unified_mode, builder_mode = r.text("apex_account_mode"), r.text("intafaced_account_mode")
    keys = r.strings("observed_payload_keys")             # an empty observation proves nothing (R-043): invalid, never a pass
    passed, total, violations = r.integer("audit_passed", 0, 1000), r.integer("audit_total", 0, 1000), r.integer("audit_violations", 0, 10**6)
    r.finish()
    flagged = sorted({key for key in keys if any(part in re.sub(r"[^a-z]", "", key.lower()) for part in _FORBIDDEN_FIELD_PARTS)})
    checks = [
        _check("apex_and_builder_addresses_distinct", unified != builder, unified != builder, True),
        _check("apex_account_unified", unified_mode == "unifiedAccount", unified_mode, "unifiedAccount"),
        _check("builder_account_standard", builder_mode == "standard", builder_mode, "standard"),
        _check("zero_customer_order_fields", not flagged, ",".join(flagged) or "none", "none"),
        _check("security_audit_all_pass", passed == total == AUDIT_CHECKS, f"{passed}/{total}", f"{AUDIT_CHECKS}/{AUDIT_CHECKS}"),
        _check("security_audit_zero_violations", violations == 0, violations, 0),
    ]
    metrics = {"apex_unified_address": unified, "intafaced_builder_address": builder,
               "customer_fields_flagged": len(flagged), "audit": f"{passed}/{total}"}
    return checks, metrics


# ---- DR9 (fail-closed corrupt breaker_state.json) ---------------------------------------------------------------------------------
def _reject_json_constant(token: str) -> object:
    raise ValueError(f"non-finite JSON constant rejected: {token}")


def _breaker_non_negative_dec(value: object, field: str, *, integer_only: bool = False) -> Decimal:
    if type(value) is bool or not isinstance(value, (int, Decimal)):
        raise ValueError(f"{field} is not a finite non-negative number")
    dec = value if isinstance(value, Decimal) else D(value)
    if not dec.is_finite() or dec < _ZERO:
        raise ValueError(f"{field} is not a finite non-negative number")
    if integer_only and dec != dec.to_integral_value():
        raise ValueError(f"{field} is not a non-negative integer")
    return dec


def validate_breaker_state_text(raw_text: str) -> dict:
    """Validate MEV Kit v2.2 breaker_state.json text fail-closed (mirrors keeper_engine.mjs parseBreakerState)."""
    def _corrupt(reason: str) -> dict:
        return {
            "valid": False,
            "state": "CORRUPT",
            "halt_required": True,
            "blocks_send": True,
            "error": _mask(reason)[:160],
        }

    if type(raw_text) is not str or not raw_text.strip():
        return _corrupt("breaker_state.json is empty or unreadable")
    try:
        parsed = json.loads(
            raw_text,
            parse_float=Decimal,
            parse_int=int,
            parse_constant=_reject_json_constant,
        )
    except (ValueError, TypeError, InvalidOperation) as exc:
        return _corrupt(f"breaker_state.json is not valid JSON ({exc})")

    if type(parsed) is not dict:
        return _corrupt("breaker_state.json is not a JSON object")

    day = parsed.get("day")
    if type(day) is not str or not _BREAKER_DAY_RE.fullmatch(day):
        return _corrupt("breaker_state.json has no valid day")

    daily_gas_wei = parsed.get("dailyGasWei")
    if type(daily_gas_wei) is not str or not _BREAKER_WEI_RE.fullmatch(daily_gas_wei):
        return _corrupt("dailyGasWei is not a non-negative wei integer string")

    if "dailyPriorityWei" in parsed and parsed["dailyPriorityWei"] is not None:
        dpw = parsed["dailyPriorityWei"]
        if type(dpw) is not str or not _BREAKER_WEI_RE.fullmatch(dpw):
            return _corrupt("dailyPriorityWei is not a non-negative wei integer string")
    elif "dailyPriorityWei" in parsed and parsed["dailyPriorityWei"] is None:
        return _corrupt("dailyPriorityWei must not be null")

    try:
        if "consecutiveReverts" in parsed:
            _breaker_non_negative_dec(parsed["consecutiveReverts"], "consecutiveReverts", integer_only=True)
        if "cooldownUntil" in parsed:
            _breaker_non_negative_dec(parsed["cooldownUntil"], "cooldownUntil")
        if "lastHypeUsd" in parsed and parsed["lastHypeUsd"] is not None:
            _breaker_non_negative_dec(parsed["lastHypeUsd"], "lastHypeUsd")
        if "tripped" in parsed and parsed["tripped"] is not None:
            if type(parsed["tripped"]) is not str:
                raise ValueError("tripped is not a string")
        if "revertWindow" in parsed:
            window = parsed["revertWindow"]
            if type(window) is not list or len(window) > _MAX_BREAKER_REVERT_WINDOW_ITEMS:
                raise ValueError("revertWindow is not a bounded list")
            for entry in window:
                if type(entry) is not dict:
                    raise ValueError("revertWindow has a non-object entry")
                if "t" not in entry or "usd" not in entry:
                    raise ValueError("revertWindow entry missing t or usd")
                _breaker_non_negative_dec(entry["t"], "revertWindow.t")
                if entry["usd"] is not None:
                    _breaker_non_negative_dec(entry["usd"], "revertWindow.usd")
    except (ValueError, InvalidOperation) as exc:
        return _corrupt(str(exc))

    return {
        "valid": True,
        "state": "OK",
        "halt_required": False,
        "blocks_send": False,
        "error": "",
    }


def _dr9(r: _Reader) -> tuple[list[dict], dict]:
    corrupt_payloads = r.strings("corrupt_payloads")
    fail_closed = r.boolean("fail_closed_on_corrupt")
    halt_written = r.boolean("halt_file_written_on_corrupt")
    preserves_evidence = r.boolean("preserves_corrupt_evidence")
    blocks_until_repaired = r.boolean("blocks_send_until_repaired")
    resumes_after_repair = r.boolean("resumes_after_repair_and_halt_clear")
    repaired_payload = r.opt_text(
        "repaired_payload",
        "",
        max_len=4_096,
        allow_empty=True,
    )
    r.finish()

    verdicts = [validate_breaker_state_text(raw) for raw in corrupt_payloads]
    detected_corrupt = sum(1 for v in verdicts if not v["valid"] and v["state"] == "CORRUPT" and v["halt_required"])
    all_detected = detected_corrupt == len(corrupt_payloads)
    forces_corrupt_and_halt = fail_closed and halt_written and all_detected
    sends_blocked = fail_closed and blocks_until_repaired and all_detected
    # Empty repaired_payload models the operator removing corrupt breaker_state.json; non-empty must validate cleanly
    repair_valid = (repaired_payload == "") or validate_breaker_state_text(repaired_payload)["valid"]

    checks = [
        _check("all_corrupt_payloads_detected", all_detected,
               f"{detected_corrupt}/{len(corrupt_payloads)}", f"{len(corrupt_payloads)}/{len(corrupt_payloads)}"),
        _check("corrupt_forces_corrupt_and_halt", forces_corrupt_and_halt,
               "CORRUPT+HALT" if forces_corrupt_and_halt else "SILENT_RESET", "CORRUPT+HALT"),
        _check("halt_file_written_on_corrupt", halt_written, halt_written, True),
        _check("corrupt_file_not_overwritten", preserves_evidence, preserves_evidence, True),
        _check("sends_blocked_until_repaired_or_removed", sends_blocked, sends_blocked, True),
        _check("repaired_or_removed_state_valid", repair_valid, repair_valid, True),
        _check("resumes_only_after_repair_and_halt_clear",
               resumes_after_repair and repair_valid and sends_blocked,
               resumes_after_repair and repair_valid and sends_blocked, True),
    ]
    metrics = {
        "corrupt_payloads_tested": len(corrupt_payloads),
        "corrupt_payloads_detected": detected_corrupt,
        "breaker_state_on_corrupt": "CORRUPT" if (fail_closed and detected_corrupt > 0) else "RESET",
        "breaker_action_on_corrupt": "HALT" if (fail_closed and halt_written and detected_corrupt > 0) else "ALLOW",
        "sends_blocked_while_corrupt": sends_blocked,
        "repair_state_valid": repair_valid,
    }
    return checks, metrics


_DRILLS: dict[str, Callable[[_Reader], tuple[list[dict], dict]]] = {
    DR1: _dr1, DR2: _dr2, DR3: _dr3, DR4: _dr4, DR5: _dr5, DR6: _dr6, DR7: _dr7, DR8: _dr8, DR9: _dr9,
}


# ---- evaluation --------------------------------------------------------------------------------------------------------------------
def _failure(drill_id: str, code: str, detail: str) -> dict:
    return {"drill_id": drill_id, "evidence": CONFIG_SCORED, "status": "FAIL", "passed": False, "checks": [], "metrics": {},
            "reasons": [code], "detail": _mask(detail)[:160]}


def _jsonable(value: object) -> object:
    if isinstance(value, Decimal):
        return _dstr(value)
    if type(value) is dict:
        return {key: _jsonable(item) for key, item in value.items()}
    if type(value) is list:
        return [_jsonable(item) for item in value]
    if type(value) is str:
        return _mask(value)
    return value


def evaluate_drill(drill_id: str, fixture: object, *, now_ms: int) -> dict:
    """Score one drill. A bad, stale or missing fixture is a FAIL, never an exception; an unknown drill id is a ValueError."""
    now = _now(now_ms)
    if drill_id not in _DRILLS:
        raise ValueError(f"unknown drill {drill_id!r}")
    with localcontext(_CTX):
        if fixture is None:
            return _failure(drill_id, "FIXTURE_MISSING", "no fixture supplied")
        try:
            if not isinstance(fixture, Mapping):
                raise _Invalid("FIXTURE_INVALID", "fixture is not a mapping")
            body = {k: v for k, v in fixture.items() if k != "observed_ms"}
            observed = fixture.get("observed_ms")
            if type(observed) is not int or not 0 < observed <= _MAX_TIMESTAMP_MS:
                raise _Invalid("FIXTURE_INVALID", "observed_ms must be a positive integer")
            if observed > now:
                raise _Invalid("FIXTURE_STALE", "observed_ms is in the future")
            if now - observed > MAX_AGE_MS:
                raise _Invalid("FIXTURE_STALE", "observed_ms is older than 24 h")
            checks, metrics = _DRILLS[drill_id](_Reader(body))
        except _Invalid as exc:
            return _failure(drill_id, exc.code, exc.detail)
        except ArithmeticError:
            return _failure(drill_id, "FIXTURE_INVALID", "fixture arithmetic out of range")
        if not checks:                                   # a drill that checked nothing has not passed (R-043)
            return _failure(drill_id, "NO_CHECKS", "the drill produced no checks")
        failed = [c["check"] for c in checks if not c["ok"]]
        return _jsonable({"drill_id": drill_id, "evidence": CONFIG_SCORED, "status": "FAIL" if failed else "PASS", "passed": not failed,
                          "checks": checks, "metrics": metrics, "reasons": failed, "detail": ""})


def run_drills(fixtures: Mapping[str, object], *, now_ms: int) -> list[dict]:
    """All nine drills in fixed order; a missing fixture fails its drill, an unknown drill id is rejected."""
    _now(now_ms)
    if not isinstance(fixtures, Mapping):
        raise ValueError("fixtures must be a mapping of drill id to fixture")
    unknown = sorted(str(k) for k in fixtures if k not in _DRILLS)
    if unknown:
        raise ValueError(f"unknown drill id {_mask(unknown[0])[:60]}")
    return [evaluate_drill(drill_id, fixtures.get(drill_id), now_ms=now_ms) for drill_id in DRILL_IDS]


# ---- snapshot ----------------------------------------------------------------------------------------------------------------------
def _canonical_json(payload: object) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def _drill_consistent(d: object, drill_id: str, evidence: str) -> bool:
    """One drill result is its own id and evidence label, PASS exactly when it has checks and every one is ok."""
    if not isinstance(d, Mapping) or d.get("drill_id") != drill_id or d.get("evidence") != evidence:
        return False
    checks = d.get("checks")
    if type(checks) is not list or not all(isinstance(c, Mapping) and type(c.get("ok")) is bool for c in checks):
        return False
    passed = bool(checks) and all(c["ok"] for c in checks)
    return d.get("passed") is passed and d.get("status") == ("PASS" if passed else "FAIL")


def _code_ok(code: object) -> bool:
    if not isinstance(code, Mapping) or set(code) != {"commit", "dirty", "files"} or type(code["dirty"]) is not bool:
        return False
    commit, files = code["commit"], code["files"]
    if not (commit == "unknown" or (type(commit) is str and re.fullmatch(r"[0-9a-f]{40}", commit))):
        return False
    return type(files) is dict and bool(files) and all(
        type(k) is str and (v is None or (type(v) is str and _SHA256.fullmatch(v))) for k, v in files.items())


def _behaviour_section(report: object) -> tuple[list[dict], dict]:
    """A behaviour report (dr_drill_behaviour.run_behaviour_drills) checked for shape: the five drills in order, each labelled
    BEHAVIOUR_EXERCISED and self-consistent, and the code under test. Anything else is a ValueError, never a pass."""
    if not isinstance(report, Mapping) or set(report) != {"code_under_test", "drills"}:
        raise ValueError("behaviour report must hold code_under_test and drills")
    drills = report["drills"]
    if type(drills) is not list or len(drills) != len(BEHAVIOUR_IDS) or not all(
            _drill_consistent(d, i, BEHAVIOUR_EXERCISED) for d, i in zip(drills, BEHAVIOUR_IDS)):
        raise ValueError("behaviour report must hold the five behaviour drills in order, each consistent")
    if not _code_ok(report["code_under_test"]):
        raise ValueError("behaviour report has no valid code_under_test")
    return json.loads(_canonical_json(drills)), json.loads(_canonical_json(report["code_under_test"]))


def build_dr_drill_snapshot(fixtures: Mapping[str, object], *, now_ms: int, behaviour_report: object = None) -> dict:
    """Score the nine config drills, run the five behaviour drills against this checkout (or take a report run_behaviour_drills made),
    and return the canonical, SHA-256 stamped snapshot."""
    drills = run_drills(fixtures, now_ms=now_ms)
    report = behaviour.run_behaviour_drills() if behaviour_report is None else behaviour_report
    exercised, code = _behaviour_section(report)
    failed = [d["drill_id"] for d in drills + exercised if not d["passed"]]
    if code["commit"] == "unknown":
        failed.append(CODE_UNPINNED)
    config_failed = [d for d in drills if not d["passed"]]
    payload = {
        "schema": SCHEMA, "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE,
        "launch_date": LAUNCH_DATE, "now_ms": now_ms, "drill_count": len(drills),
        "passed_count": len(drills) - len(config_failed), "all_drills_passed": not failed, "failed_drills": failed,
        "drills": drills, "behaviour_drill_count": len(exercised),
        "behaviour_passed_count": sum(1 for d in exercised if d["passed"]), "behaviour_drills": exercised,
        "code_under_test": code,
    }
    canonical = _canonical_json(payload)
    return json.loads(canonical) | {"content_sha256": hashlib.sha256(canonical).hexdigest()}


_SNAPSHOT_FIELDS = {"schema", "paper_shadow_only", "live_order_capable", "launch_date", "now_ms", "drill_count",
                    "passed_count", "all_drills_passed", "failed_drills", "drills", "behaviour_drill_count",
                    "behaviour_passed_count", "behaviour_drills", "code_under_test", "content_sha256"}


def _no_address(value: object) -> bool:
    if type(value) is dict:
        return all(type(k) is str and not _ADDRESS.search(k) and _no_address(v) for k, v in value.items())
    if type(value) is list:
        return all(_no_address(v) for v in value)
    if type(value) is str:
        return not _ADDRESS.search(value)
    return value is None or type(value) in (bool, int)


def verify_dr_drill_snapshot(snapshot: object) -> bool:
    """True only for an untampered, internally consistent, address-free snapshot of this schema."""
    try:
        if not isinstance(snapshot, Mapping) or set(snapshot) != _SNAPSHOT_FIELDS:
            return False
        payload = dict(snapshot)
        claimed = payload.pop("content_sha256")
        if not isinstance(claimed, str) or not _SHA256.fullmatch(claimed):
            return False
        if (payload["schema"] != SCHEMA or payload["paper_shadow_only"] is not True
                or payload["live_order_capable"] is not False or not _no_address(payload)):
            return False
        drills, exercised, code = payload["drills"], payload["behaviour_drills"], payload["code_under_test"]
        if (type(drills) is not list or len(drills) != len(DRILL_IDS)
                or not all(_drill_consistent(d, i, CONFIG_SCORED) for d, i in zip(drills, DRILL_IDS))):
            return False
        if (type(exercised) is not list or len(exercised) != len(BEHAVIOUR_IDS)
                or not all(_drill_consistent(d, i, BEHAVIOUR_EXERCISED) for d, i in zip(exercised, BEHAVIOUR_IDS)) or not _code_ok(code)):
            return False
        config_failed = [d["drill_id"] for d in drills if not d["passed"]]
        failed = config_failed + [d["drill_id"] for d in exercised if not d["passed"]] + ([CODE_UNPINNED] if code["commit"] == "unknown" else [])
        if (payload["failed_drills"] != failed or payload["all_drills_passed"] is not (not failed)
                or payload["drill_count"] != len(drills) or payload["passed_count"] != len(drills) - len(config_failed)
                or payload["behaviour_drill_count"] != len(exercised)
                or payload["behaviour_passed_count"] != sum(1 for d in exercised if d["passed"])):
            return False
        return hmac.compare_digest(claimed, hashlib.sha256(_canonical_json(payload)).hexdigest())
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        return False


# ---- sample fixtures and CLI -------------------------------------------------------------------------------------------------------
SAMPLE_NOW_MS = 1_796_083_200_000      # 2026-12-01T00:00:00Z


def sample_fixtures(now_ms: int = SAMPLE_NOW_MS) -> dict[str, dict]:
    """A passing set of fixtures shaped like the planned Tuesday configuration (all addresses are synthetic)."""
    return {
        DR1: {"observed_ms": now_ms, "owner": "0x" + "a1" * 20, "operator": "0x" + "b2" * 20,
              "treasury": "0x" + "c3" * 20, "pause_halts_execution": True, "idle_profit_usd": "0",
              "gas_wallet_hype_usd": "75", "operator_extractable_principal_usd": "0"},
        DR2: {"observed_ms": now_ms, "max_consecutive_reverts": 3, "revert_cooldown_s": 60,
              "max_rolling_revert_gas_usd": "5.00", "revert_window_s": 3600, "min_operator_hype": "0.15",
              "hype_price_usd": "25", "daily_gas_cap_hype": "0.5", "worst_case_tx_hype": "0.02",
              "hot_wallet_hype": "2.5", "halt_file_written_on_trip": True,
              "revert_gas_hype_each": ["0.004", "0.006", "0.011", "0.02", "0.04", "0.08"]},
        DR3: {"observed_ms": now_ms, "exch_stops": True, "day_stop_across_gap": True, "bak_trip_sticky": True,
              "transfer_adjust": True, "exch_stop_pct": "0.20", "stop_slippage_pct": "0.01", "crash_pct": "0.25",
              "adverse_leg_gross_x": "0.45", "equity_usd": "30000", "max_dd": "0.10", "max_day": "0.03",
              "pc_offline_hours": "12.5", "gap_loss_pct": "0.06", "trip_persisted_in_bak_only": True},
        DR4: {"observed_ms": now_ms, "transfer_adjust": True, "equity_before_usd": "30000", "withdrawal_usd": "1500",
              "trading_pnl_usd": "-120", "max_day": "0.03"},
        DR5: {"observed_ms": now_ms, "apex_host_id": "pc-tokyo-1", "peer_host_id": "pc-home-2",
              "foreign_watermark": True, "foreign_halt_reduce": True, "foreign_fill_age_h": "8",
              "legs": [{"coin": "BTC", "target_usd": "4000", "held_usd": "8000"},
                       {"coin": "ETH", "target_usd": "2500", "held_usd": "5000"},
                       {"coin": "HYPE", "target_usd": "1500", "held_usd": "1500"}]},
        DR6: {"observed_ms": now_ms, "fresh_mid": True, "exit_band": True, "flatten_without_hype": True,
              "partial_account_read": True, "exit_band_steps": list(EXIT_BAND_STEPS), "quote_pull_bps": "80",
              "book_gross_usd": "30000", "mid_age_s": "120", "hype_in_all_mids": False,
              "failed_account_reads": ["extraAgents"],
              "fill_share_by_band": {"0.005": "0", "0.02": "0.3", "0.05": "1"}},
        DR7: {"observed_ms": now_ms, "funding_stop_by_leverage": True, "carry_net_caps": True,
              "canonical_spot_only": True, "leverage_x": "5", "adverse_funding_per_h": "0.0004", "stop_prints": 2,
              "flip_days": 7, "carry_net_dollar_x": "-0.56", "carry_net_alts_x": "0.40",
              "spot_pairs": [{"token": "HYPE", "is_canonical": True, "basis_abs": "0.002", "notional_usd": "3000"},
                             {"token": "XMR1", "is_canonical": False, "basis_abs": "0.9986", "notional_usd": "500"}]},
        DR8: {"observed_ms": now_ms, "apex_unified_address": "0x" + "d4" * 20,
              "intafaced_builder_address": "0x" + "e5" * 20, "apex_account_mode": "unifiedAccount",
              "intafaced_account_mode": "standard", "observed_payload_keys": ["coin", "target_usd", "cloid"],
              "audit_passed": 7, "audit_total": 7, "audit_violations": 0},
        DR9: {"observed_ms": now_ms,
              "corrupt_payloads": [
                  '{"day":"2026-11-30","dailyGasWei":"100',
                  '{"day":"2026-11-30","dailyGasWei":"0","consecutiveReverts":NaN}',
                  '{"day":"2026-11-30","dailyGasWei":"-100","consecutiveReverts":0}',
                  '{"day":"2026-11-30","dailyGasWei":"0","consecutiveReverts":-1}',
                  '{"day":"2026-11-30","dailyGasWei":"0","revertWindow":[{"t":1,"usd":-2}]}',
              ],
              "fail_closed_on_corrupt": True,
              "halt_file_written_on_corrupt": True,
              "preserves_corrupt_evidence": True,
              "blocks_send_until_repaired": True,
              "resumes_after_repair_and_halt_clear": True,
              "repaired_payload": (
                  '{"schema":"APEX_MEV_BREAKER_V2","day":"2026-11-30","dailyGasWei":"0",'
                  '"dailyPriorityWei":"0","consecutiveReverts":0,"cooldownUntil":0,'
                  '"lastHypeUsd":null,"tripped":null,"revertWindow":[]}'
              )},
    }


def _write_snapshot(path: Path, payload: Mapping) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="wb", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(_canonical_json(payload) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write an offline Tuesday go-live DR drill snapshot")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--offline-sample", action="store_true", help="score the built-in passing sample fixtures")
    source.add_argument("--fixtures", type=Path, help="JSON file mapping drill id to fixture (numbers as strings)")
    parser.add_argument("--now-ms", type=int, default=SAMPLE_NOW_MS)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    fixtures = sample_fixtures(args.now_ms) if args.offline_sample else json.loads(args.fixtures.read_text(encoding="utf-8"))
    snapshot = build_dr_drill_snapshot(fixtures, now_ms=args.now_ms)
    _write_snapshot(args.out, snapshot)
    code = snapshot["code_under_test"]
    print(f"DR drills: {snapshot['passed_count']}/{snapshot['drill_count']} config scored (typed values, not a run of the code); "
          f"{snapshot['behaviour_passed_count']}/{snapshot['behaviour_drill_count']} behaviour exercised against commit "
          f"{code['commit'][:12]}{' (dirty)' if code['dirty'] else ''}; failed: {', '.join(snapshot['failed_drills']) or 'none'}")
    return 0 if snapshot["all_drills_passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
