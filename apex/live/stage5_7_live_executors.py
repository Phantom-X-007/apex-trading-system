"""Wave 60 PR-B5 (Lane B): Stage 5, 6 and 7 real-money execution workflows on top of the Wave 51/52 rails and transports.
DISARMED BY DEFAULT, MAINNET ONLY, NOT WIRED INTO ANY LIVE ENTRY POINT.

  Stage 5  DeribitVolLiveExecutor     a Deribit option leg plus its perp delta hedge, executed as one unit: the hedge goes the moment the
                                      option fills (partial fills included), and a hedge that fails or cannot be confirmed halts the rail
                                      and unwinds the filled option contracts reduce-only.
  Stage 6  PredictionArbLiveExecutor  a Dutch-book / cross-venue pair on Polymarket and Kalshi: both legs priced with their exact fees and
                                      the edge proven BEFORE either transport is touched; the thinner leg first, leg 2 sized to what leg
                                      1 actually filled, and any unhedged surplus sold back reduce-only (RAIL_HALT when that exit is not
                                      confirmed). Settlement P&L and per-market / total notional caps are tracked here.
  Stage 7  DefiClmmYieldLiveExecutor  on-chain lending / yield / CLMM transactions through the DeFi rail, an injected EIP-1559 signer, a
                                      mandatory pre-broadcast eth_call simulation and the EVM private relay (never the public mempool);
                                      a health-factor watchdog that deleverages even while disarmed and halted; an out-of-range CLMM
                                      rebalance that is one all-or-nothing bundle (decreaseLiquidity -> collect -> mint).

What it is not. It holds no key and opens no socket: every byte leaves through a transport the caller built and injected (Deribit V2,
Polymarket CLOB, Kalshi REST, EVM private relay, the HL router or any delta-hedge callable), and each of those carries its own arming and
allow_network gates. No live entry point imports this module (tests/test_live_reachability.py), so LIVE_ORDER_CAPABLE is False; wiring
an executor into a runner, and flipping the constant, is the owner's Lane B promotion.

Gates (all executors). An OPENING needs, on top of everything its rail and transport already require:
  - this executor's own arming flag exactly "1" (APEX_STAGE5_DERIBIT_VOL_ARMED, APEX_STAGE6_PREDICTION_ARB_ARMED,
    APEX_DEFI_YIELD_LIVE_ARMED; unset by default), and no HALT (the executor's latch or the rail's);
  - STRICT_MAINNET_ONLY: a transport that says it is not strict-mainnet, or points at a host other than the venue's production host,
    is refused at construction; Stage 7 refuses any chain id outside MAINNET_CHAIN_IDS, at construction and on every transaction.
A RISK REDUCTION (unwind, exit, flatten, repay, withdraw, deleverage) is never held by arming, HALT, quotes, margin or caps; only a
malformed order (or, for Stage 7, a forbidden calldata pattern) stops it, and it always goes out reduce-only.

Money is exact Decimal end to end (floats, bools, NaN and Inf refused; arithmetic in an 80-digit context that traps any rounding).
Every order keeps its rail's deterministic, lookup-first client id: the executors derive leg tags deterministically from the caller's
cycle / intent key, so a crashed and restarted pass rebuilds the same ids and the rails find them at the venue instead of resending.

STATE TRANSITIONS
  Stage 5 execute_option_with_hedge
    PLAN -(gates fail)-> REFUSED
         -(option REJECTED / not accepted)-> OPTION_NOT_PLACED | -(filled 0)-> OPTION_NOT_FILLED
         -(option fill unknown after a second lookup by cloid)-> HALT + reduce-only unwind capped at (venue position - booked
           position on the instrument), nothing without a position read -> OPTION_FILL_UNKNOWN_UNWIND_INCOMPLETE (RECONCILE_REQUIRED)
         -(filled f > 0)-> hedge -(an unknown answer, ALREADY_AT_VENUE included, is looked up by its nonce first)
                                 -(confirmed within max_unhedged_delta)-> HEDGED
                                 -(refused / UNKNOWN / RESTING / partial / timed out)-> HALT, option unwind (f contracts, reduce-only,
                                   market) + hedge take-back (the confirmed fill; unknown: capped at venue net - booked hedges, or
                                   nothing and RECONCILE_REQUIRED)
                                   -> HEDGE_FAILED_UNWOUND | HEDGE_FAILED_UNWIND_INCOMPLETE  (unhedged_delta_residual recorded)
  Stage 6 execute_dutch_book_pair
    PLAN -(price / fee / edge / caps / gates fail)-> REFUSED (no transport touched)
         -> leg1 (thinner) -(nothing filled)-> LEG1_NOT_FILLED
                           -(fill unknown after a second lookup)-> RAIL_HALT, reduce-only exit of leg 1 capped at (shares held
                             - shares booked on that market / outcome), none without a position read -> LEG1_UNKNOWN_EXITED | RAIL_HALT
                           -(filled f1)-> leg2 sized floor(f1, common step)
                               -(filled in full)-> PAIR_HEDGED
                               -(partial / refused)-> reduce-only exit of each leg's surplus -> PAIR_PARTIAL_SURPLUS_EXITED | RAIL_HALT
                               -(unknown after a second lookup)-> RAIL_HALT, exit of leg 1's confirmed f1 and of leg 2 capped as
                                 above -> LEG2_UNKNOWN_EXITED | RAIL_HALT   (every unknown fill: RECONCILE_REQUIRED)
  Stage 7 open / reduction / deleverage / rebalance
    CHECK (executor gates, calldata, chain) -> rail.execute -> bridge: sign -> relay bundle -> eth_call simulation (must return ok and
    the exact bundle_id and tx hashes) -> relay eth_callBundle -> relay eth_sendBundle -> SENT | SEND_UNCONFIRMED | SEND_FAILED.
    An opening whose simulation fails is never broadcast (SIMULATION_REFUSED); a reduction's simulation failure is a warning only
    (the relay still simulates, and a reverting bundle is dropped whole: revertingTxHashes is always empty).
    Watchdog retry: an attempt whose journalled RESULT says broadcast False is dead; the next tick uses intent_key + ".r<n>" and must
    target a later block (a new bundle id), else DELEVERAGE_RETRY_NEEDS_NEW_TARGET_BLOCK. An attempt that may have been broadcast
    (no RESULT, or broadcast True / UNKNOWN) keeps its key: DUPLICATE_LOOKUP_REQUIRED, never resent, UNTIL the injected chain_probe
    answers, for this chain id and signer, read at one block that is at least EXPIRY_CONFIRMATIONS past the attempt's target block:
    the signer's on-chain nonce (REQUIRED) not past the attempt's lowest nonce AND "no receipt" for every one of its tx hashes. Then
    a RESULT EXPIRED_NOT_INCLUDED (broadcast False) is journalled and the next attempt must reuse EXACTLY the expired attempt's
    (nonce, to, selector) slots (DELEVERAGE_RETRY_NONCE_MISMATCH otherwise). No probe, a probe error, a missing nonce, an unbound
    or malformed answer, or an attempt with more than one possibly-broadcast RESULT: lookup first, as before.
    At most one attempt can ever land PROVIDED every attempt of one emergency deleverage carries the same caller intent_key (a
    missing / invalid key is refused with DELEVERAGE_INTENT_KEY_REQUIRED, never derived per target block) and the probe reports
    true chain state: every attempt after the first broadcast one then signs the same nonces, so they are mutually exclusive.
    CLMM rebalance: decreaseLiquidity / collect / mint calldata is ABI-decoded and bound to the plan (token id, ticks, deadlines,
    slippage-bounded mins, recipient == signer) before anything is signed.

INVARIANTS
  I1 no opening unless every arming flag (executor, rail, transport) is exactly "1" and nothing is halted;
  I2 a naked short option is refused by this executor before the rail sees it (the rail refuses it again: two independent blocks);
  I3 a CONFIRMED filled option contract is never left both unhedged and open: either the hedge confirms or the rail is halted and
     the filled contracts are unwound reduce-only, and the receipt says whether the unwind was confirmed; a fill nobody can confirm
     is never torn down blind (a reduce-only on a shared instrument is bounded by the NET position, which holds earlier hedged
     trades): it is capped by a position read or left to reconciliation with the rail halted;
  I4 a Dutch-book pair is only started when sum(p_i + fee_i / shares) < 1 - min_edge_buffer at the exact fee schedules, and both rails'
     own edge gates would pass; leg 2 never exceeds what leg 1 filled;
  I5 a Stage 7 opening is broadcast only after a passing eth_call simulation of exactly the bundle being sent;
  I6 an approve / increaseAllowance of MAX_UINT256 (or any amount >= 2**255) and any non-mainnet chain id are never signed or sent;
  I7 flatten_all / check_and_deleverage are never blocked by arming, HALT or stale data. Stage 7: the relay waives its own arming
     and halt latch only for a reduction it PROVES from the signed bytes (relay I9, W62 C1), so the executor refuses to boot
     (ExecutorConfigError) unless its relay proves the repay / withdraw / LP-unwind shapes for every pool and position manager
     the executor is configured with (the rail's contract_allowlist, else the relay's own reduction_targets).
     W65 N-006: the shape proof is necessary, not sufficient. Under HALT / disarmed the relay delivers repay and LP-exit steps from the
     bytes alone; a WITHDRAW / withdrawCollateral step (and any owner-allowlisted extra) goes out only when the relay's own-RPC
     health_reader reads NO debt on that position. With debt open it is refused (BLOCKED HALTED / NOT_ARMED,
     reduction_health_unproven): REPAY first, withdraw after the debt is gone.
  I8 R-207 canary: unless APEX_MAINNET_MODE is exactly LIVE_MAINNET_FULL (LIVE_MAINNET_CANARY, unset, a typo, an unreadable
     environment: full size is only ever an explicit owner setting), no opening is BUILT whose worst-case USD exceeds
     mainnet_fleet_wiring.HARD_MAX_CANARY_ORDER_USD: Stage 5 the option's premium + fee (BUY) or structure loss (SELL) AND the
     hedge's qty x the dearest of price / bid / ask; Stage 6 each leg's cost + fee; Stage 7 amount_usd x (1 + slippage), and any
     native value is refused (it has no USD price here). A worst case that cannot be computed is refused too
     (CANARY_NOTIONAL_UNKNOWN). Refused, never clamped; reductions are never capped.
  I9 R-210 Stage 5 owns its Hyperliquid account: a hedge router that is neither an HLRouterDeltaHedge nor declared non-HL
     (hedge_venue in NON_HL_HEDGE_VENUES) is refused at construction (a lambda wrapping an HL router cannot be checked), and so is
     an HL router whose account or API wallet is Stage 2's (state/mainnet/config.json address / agent_address, or
     HL_MAINNET_ADDRESS), or whose account / signer cannot be read, and a hedge position reader that does not expose the account
     it reads or reads another one. A take-back is then sized from Stage 5's own net. _fail_hedge cancels the hedge's exchange
     stop (child_cloid "sl") once the hedge is known flat, never while some of it may still be open.
  I9b with an HL hedge router every opening needs APEX_STAGE5_HL_ACCOUNT (owner-set) equal to the router transport's user_address,
     lower-case (STAGE5_HL_ACCOUNT_UNSET / _MISMATCH). It works where the I9 Stage 2 check cannot (an empty Stage 2 config.json).
  I10 canary session: in the canary each executor also holds the fleet canary's per-rail session limits (mainnet_fleet_wiring
     DEFAULT_CANARY_ORDERS_PER_RAIL openings, DEFAULT_CANARY_SESSION_USD of worst-case USD; imported). Every opening that passed
     its gates is counted before its first send and never freed (Stage 6 uses the larger of that sum and total_notional()), in
     FULL mode too. Reductions never count and are never refused by it. In memory: a restart is a new session.

FAILURE MODES
  crash mid-workflow   every leg's id is deterministic (rail cloid from cycle + tag; Stage 7 cloid from intent_key): the next pass rebuilds
                       the same ids and the rails' lookup-first returns DUPLICATE instead of sending again.
  disconnect / timeout a send that raised is SEND_UNKNOWN at the rail; the executor looks it up by its deterministic id (twice) and
                       otherwise unwinds only what a venue position read shows this trade can have added, or nothing (HALT +
                       RECONCILE_REQUIRED): never the whole order blind, which could close an earlier hedged trade.
  partial fill         the working remainder of a partly filled leg is cancelled before anything is sized from it; a cancel that cannot
                       be confirmed halts the rail.
  stale book / margin  openings refuse on a stale mark (rail), stale portfolio margin (Stage 5), stale HF telemetry (Stage 7 openings);
                       stale HF telemetry TRIGGERS the deleverage watchdog (fail toward reduction).
  journal              executor events go into the rail's own hash-chained journal; an opening whose write-ahead PLAN record cannot be
                       written is refused; a reduction never waits on the journal.
Clock: now_ms is this PC's clock (the one the rails use); exchange and block times travel inside payloads, labelled, never mixed.
"""
from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from decimal import (ROUND_FLOOR, ROUND_HALF_EVEN, Context, Decimal, DecimalException, DivisionByZero, Inexact, InvalidOperation,
                     Overflow, Rounded)
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from . import defi_yield_clmm_exec as defi
from . import live_status_feeds as status_feeds
from . import deribit_options_exec as drb
from . import host_stamp
from . import prediction_markets_exec as pmx
from .deribit_mt5_pred_transports import (DERIBIT_PRODUCTION_HOST, KALSHI_FEE_RATE, KALSHI_PRODUCTION_HOST,
                                          POLYMARKET_PRODUCTION_HOST, kalshi_fee_cents)
from .hl_universal_router import EXIT_SLIPPAGE, FLATTEN, OPEN, REDUCE, VENUE_HL, HLUniversalOrderIntent, child_cloid
from .hl_universal_router import _TERMINAL as HL_TERMINAL
from .hl_universal_router import _answer as hl_answer
from .mainnet_fleet_wiring import (DEFAULT_CANARY_ORDERS_PER_RAIL, DEFAULT_CANARY_SESSION_USD, HARD_MAX_CANARY_ORDER_USD,
                                   MAINNET_MODE_ENV, MODE_LIVE_MAINNET_FULL)
from .onchain_relay_transports import (EVM_CHAINS, SEL_AAVE_REPAY, SEL_AAVE_WITHDRAW, SEL_MORPHO_REPAY, SEL_MORPHO_WITHDRAW_COLLATERAL,
                                       STATE_SEND_FAILED, STATE_SEND_UNCONFIRMED, STATE_SENDING, STATE_SENT, STATE_SIMULATED_OK,
                                       evm_reduction_health_reads, validate_evm_raw_tx)
from .onchain_relay_transports import TransportBlocked as RelayBlocked

LIVE_ORDER_CAPABLE = False            # no live entry point imports this module; flipping it is the owner's Lane B promotion
EXECUTION_MODE = "DISARMED_EXECUTOR"
STRICT_MAINNET_ONLY = True            # owner directive 2026-12-02: nothing is testnet apart from PAPER

STAGE5_ARM_ENV = "APEX_STAGE5_DERIBIT_VOL_ARMED"
STAGE6_ARM_ENV = "APEX_STAGE6_PREDICTION_ARB_ARMED"
STAGE7_ARM_ENV = "APEX_DEFI_YIELD_LIVE_ARMED"

MAINNET_CHAIN_IDS: frozenset = frozenset(int(spec["chain_id"]) for spec in EVM_CHAINS.values())   # 1, 42161, 8453, 10, 999
MAX_UINT256 = 2 ** 256 - 1
INFINITE_APPROVAL_FLOOR = 2 ** 255    # MAX_UINT256 and the "effectively infinite" sentinels near it
SEL_APPROVE = "0x095ea7b3"            # approve(address,uint256)
SEL_INCREASE_ALLOWANCE = "0x39509351"  # increaseAllowance(address,uint256)
SEL_DECREASE_LIQUIDITY = "0x0c49ccbe"  # NonfungiblePositionManager.decreaseLiquidity((uint256,uint128,uint256,uint256,uint256))
SEL_COLLECT = "0xfc6f7865"            # collect((uint256,address,uint128,uint128))
SEL_MINT = "0x88316456"               # mint((address,address,uint24,int24,int24,uint256,uint256,uint256,uint256,address,uint256))
SEL_INCREASE_LIQUIDITY = "0x219f5d17"  # increaseLiquidity((uint256,uint256,uint256,uint256,uint256,uint256))
EVM_CLMM_PROTOCOLS: frozenset = frozenset({"hyperswap_v3"})
# The deleverage family each lending protocol is reduced by (the Stage 7 boot check samples exactly these); a protocol missing here
# (pendle, hlp_vault, any future one) has no built-in reduction shape: only the owner's relay reduction_allowlist can prove it.
EVM_REDUCTION_FAMILY: Mapping[str, str] = {"aave_v3": "aave", "hyperlend": "aave", "morpho_blue": "morpho"}
EVM_PROTOCOLS: frozenset = defi.ALLOWED_PROTOCOLS - defi.SOLANA_PROTOCOLS
DELEVERAGE_ACTIONS: frozenset = frozenset({"REPAY", "WITHDRAW", "DELEVERAGE"})
# I10 (R-209): the selectors each reduction action may sign; the relay's call policy then binds targets and arguments.
COLLATERAL_WITHDRAW_SELECTORS: frozenset = frozenset({SEL_AAVE_WITHDRAW, SEL_MORPHO_WITHDRAW_COLLATERAL})
_REPAY_CALLS = frozenset({SEL_APPROVE, SEL_AAVE_REPAY, SEL_MORPHO_REPAY})
_EXIT_CALLS = COLLATERAL_WITHDRAW_SELECTORS | {SEL_DECREASE_LIQUIDITY, SEL_COLLECT}
REDUCTION_CALL_POLICY: Mapping[str, frozenset] = {"REPAY": _REPAY_CALLS, "WITHDRAW": _EXIT_CALLS,
                                                   "DELEVERAGE": _REPAY_CALLS | _EXIT_CALLS}
# never a reduction, even as an owner allowlist extra: Aave borrow / supply, Morpho borrow / supply / supplyCollateral, NPM mint /
# increaseLiquidity
NEVER_A_REDUCTION: frozenset = frozenset({"0xa415bcad", "0x617ba037", "0x50d8cd4b", "0xa99aad89", "0x238d6579", SEL_MINT,
                                          SEL_INCREASE_LIQUIDITY})
DEFAULT_EMERGENCY_HF_FLOOR = Decimal("1.35")
DEFAULT_MAX_FEE_PER_GAS_WEI = 500 * 10 ** 9          # 500 gwei: a local ceiling, not a venue rule
MIN_GAS_LIMIT, MAX_GAS_LIMIT = 21_000, 30_000_000
CLOCK_SLACK_MS = 1_000
MAX_DELEVERAGE_ATTEMPTS = 32          # per intent key: attempt 0 is the key itself, attempt n the key + ".r<n>"
EXPIRED_NOT_INCLUDED = "EXPIRED_NOT_INCLUDED"
# Blocks the probe's read block must be past a bundle's target block before its absence is believed: a 1-2 block reorg can still
# re-include a bundle at its target block, and a load-balanced RPC can answer from a node a block or two behind.
EXPIRY_CONFIRMATIONS = 2
MAX_UINT128 = 2 ** 128 - 1

_X = Context(prec=80, rounding=ROUND_HALF_EVEN, traps=[InvalidOperation, DivisionByZero, Overflow, Inexact, Rounded])
_ZERO, _ONE = Decimal(0), Decimal(1)
_USDC_UNIT = Decimal("0.000001")
_ADDR_RE = re.compile(r"0x[0-9a-fA-F]{40}")
_HEX_DATA_RE = re.compile(r"0x(?:[0-9a-fA-F]{2})*")
_TX_HASH_RE = re.compile(r"0x[0-9a-fA-F]{64}")
_KEY_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


class ExecutorInputError(ValueError):
    """A number or field the executor refuses before anything is sent. The message is a stable reason code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _published(fn):
    """Wave 61 B8: after a public workflow returns (or raises), note its receipt on the executor's status board, if it has one. It
    runs after the sends, does no I/O (the board's writer thread does) and never raises into the trading path: faults are counted."""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        try:
            out = fn(self, *args, **kwargs)
        except Exception as e:
            _note_status(self, fn.__name__, None, f"RAISED:{type(e).__name__}")
            raise
        _note_status(self, fn.__name__, out)
        return out
    return wrapper


def _note_status(ex: Any, op: str, receipt: Any, error: Optional[str] = None) -> None:
    try:
        st = getattr(ex, "_status", None)
        if st is not None:
            st.note(op, receipt, error)
    except Exception:
        status_feeds.PUBLISHER.count("errors")


def _attach_status(ex: Any, rail: str, status_path: Any) -> None:
    """status_path (opt-in; the Control Center reads ROOT/state/live/stage5_7_status.json): publish this executor's rail there."""
    ex._status = None
    try:
        board = status_feeds.board_for(status_path, status_feeds.STAGE5_7_SCHEMA)
        ex._status = None if board is None else status_feeds.RailStatus(rail, ex, board)
    except Exception:
        status_feeds.PUBLISHER.count("errors")


class ExecutorConfigError(ValueError):
    """A construction the executor refuses (testnet transport, wrong chain, rail and transport not wired together)."""


# ================================================================================================================ shared helpers
def num(value: Any, name: str) -> Decimal:
    """Exact Decimal (Decimal, int or numeric str). float, bool, NaN, Inf and out-of-range numbers raise ExecutorInputError."""
    try:
        return drb.dec(value, name)
    except drb.RailInputError:
        raise ExecutorInputError(f"{name.upper()}_INVALID") from None


def exact(fn: Callable[..., Decimal], *args: Decimal) -> Decimal:
    """One exact operation in the 80-digit trapping context: a result that would round raises ExecutorInputError."""
    try:
        return fn(*args)
    except DecimalException:
        raise ExecutorInputError("ARITHMETIC_NOT_EXACT") from None


def add(*xs: Decimal) -> Decimal:
    out = _ZERO
    for x in xs:
        out = exact(_X.add, out, x)
    return out


def sub(a: Decimal, b: Decimal) -> Decimal:
    return exact(_X.subtract, a, b)


def mul(*xs: Decimal) -> Decimal:
    out = _ONE
    for x in xs:
        out = exact(_X.multiply, out, x)
    return out


def div(a: Decimal, b: Decimal) -> Decimal:
    return exact(_X.divide, a, b)


_FLOOR = Context(prec=60, rounding=ROUND_FLOOR, traps=[InvalidOperation, DivisionByZero, Overflow])
_IMPLIED_QUANTUM = Decimal("1e-12")


def div_floor(a: Decimal, b: Decimal) -> Decimal:
    """a / b rounded DOWN to 1e-12: for reporting and for a probability that must never be overstated (never for a money amount)."""
    try:
        return _FLOOR.divide(a, b).quantize(_IMPLIED_QUANTUM, rounding=ROUND_FLOOR, context=_FLOOR)
    except DecimalException:
        raise ExecutorInputError("ARITHMETIC_NOT_EXACT") from None


def implied_prob(p_other: Decimal, fee_other: Decimal, shares: Decimal) -> Decimal:
    """The no-arbitrage probability of a leg given the other leg's all-in price: 1 - (p_other + fee_other / shares), rounded DOWN to
    1e-12 so the rail's edge gate is never handed more edge than exists."""
    return sub(_ONE, add(p_other, ceil_div(fee_other, shares)))


def ceil_div(a: Decimal, b: Decimal) -> Decimal:
    q = div_floor(a, b)
    return q if mul(q, b) == a else add(q, _IMPLIED_QUANTUM)


def floor_step(x: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        raise ExecutorInputError("STEP_NOT_POSITIVE")
    try:
        return drb.floor_to_step(x, step) if x > 0 else _ZERO
    except drb.RailInputError:
        raise ExecutorInputError("STEP_ROUNDING_OUT_OF_RANGE") from None


def ceil_step(x: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        raise ExecutorInputError("STEP_NOT_POSITIVE")
    try:
        return drb.ceil_to_step(x, step) if x > 0 else _ZERO
    except drb.RailInputError:
        raise ExecutorInputError("STEP_ROUNDING_OUT_OF_RANGE") from None


def on_step(x: Decimal, step: Decimal) -> bool:
    return floor_step(x, step) == x


def arm_flag(env: Optional[Mapping[str, str]], name: str) -> bool:
    """True only when the flag is exactly "1" (" 1", "true", "yes" stay disarmed); a broken mapping is disarmed."""
    src = os.environ if env is None else env
    try:
        return src.get(name, "0") == "1"
    except Exception:
        return False


def canary_mode(env: Optional[Mapping[str, str]]) -> bool:
    """I8: True unless APEX_MAINNET_MODE is exactly LIVE_MAINNET_FULL. Unset, a typo or an unreadable environment is the canary:
    full size is an explicit owner setting, never a default (these executors have no runtime mode of their own to compare with)."""
    src = os.environ if env is None else env
    try:
        mode = src.get(MAINNET_MODE_ENV)
    except Exception:
        return True
    return mode != MODE_LIVE_MAINNET_FULL


# I10: the fleet canary's per-rail session limits (MicroCanaryPolicy defaults), imported, never copied
CANARY_SESSION_USD: Decimal = DEFAULT_CANARY_SESSION_USD
CANARY_SESSION_OPENINGS: int = DEFAULT_CANARY_ORDERS_PER_RAIL


class CanarySession:
    """I10: one executor's canary session, mirroring the fleet canary per rail: at most CANARY_SESSION_OPENINGS openings and
    CANARY_SESSION_USD of worst-case USD. An opening is counted (under the executor's lock) before its first send and never freed;
    it is counted in FULL mode too, so a later switch to the canary cannot forget it. Reductions never count and never ask."""

    def __init__(self) -> None:
        self.openings = 0
        self.notional = _ZERO
        self.unknown = False                                  # an opening of unknown worst case was counted (FULL mode only)

    def refusals(self, env: Optional[Mapping[str, str]], worst_usd: Optional[Decimal], open_usd: Decimal = _ZERO) -> List[str]:
        """Why the canary session refuses one more opening of this worst-case USD ([] outside the canary). open_usd: the executor's
        live open notional where it has one (Stage 6); the larger of it and the counted sum is used."""
        if not canary_mode(env):
            return []
        if self.unknown or not isinstance(worst_usd, Decimal) or not worst_usd.is_finite():
            return ["CANARY_NOTIONAL_UNKNOWN"]
        out = []
        if self.openings + 1 > CANARY_SESSION_OPENINGS:
            out.append("CANARY_ORDER_COUNT_EXCEEDED")
        if add(max(self.notional, open_usd), worst_usd) > CANARY_SESSION_USD:
            out.append("CANARY_SESSION_CAP_EXCEEDED")
        return out

    def count(self, worst_usd: Optional[Decimal]) -> None:
        self.openings += 1
        if isinstance(worst_usd, Decimal) and worst_usd.is_finite():
            self.notional = add(self.notional, worst_usd)
        else:
            self.unknown = True

    def to_dict(self) -> Dict[str, Any]:
        return {"openings": self.openings, "notional_usd": str(self.notional), "unknown": self.unknown,
                "max_openings": CANARY_SESSION_OPENINGS, "max_notional_usd": str(CANARY_SESSION_USD)}


def _sum_or_none(*xs: Optional[Decimal]) -> Optional[Decimal]:
    if any(not isinstance(x, Decimal) or not x.is_finite() for x in xs):
        return None
    return add(*xs)


def canary_reasons(env: Optional[Mapping[str, str]], *worst_usd: Optional[Decimal]) -> List[str]:
    """I8: why a canary run refuses to build an opening of these worst-case USD amounts ([] outside the canary)."""
    if not canary_mode(env):
        return []
    if any(not isinstance(w, Decimal) or not w.is_finite() for w in worst_usd):
        return ["CANARY_NOTIONAL_UNKNOWN"]
    return ["CANARY_ORDER_ABOVE_CAP"] if any(w > HARD_MAX_CANARY_ORDER_USD for w in worst_usd) else []


STAGE2_HL_CONFIG = Path("state") / "mainnet" / "config.json"    # Stage 2's HL account (address) and API wallet (agent_address)
STAGE2_HL_ADDRESS_ENV = "HL_MAINNET_ADDRESS"
STAGE5_HL_ACCOUNT_ENV = "APEX_STAGE5_HL_ACCOUNT"     # I9b: the owner names Stage 5's own HL (sub-)account; unset refuses openings
NON_HL_HEDGE_VENUES = frozenset({"deribit"})          # I9: a hedge router that is not HLRouterDeltaHedge must declare one of these


def stage2_hl_identities(config_path: Any, env: Optional[Mapping[str, str]]) -> frozenset:
    """I9: Stage 2's Hyperliquid account and API wallet, lower-case: config.json address / agent_address (addresses only, never a
    key) and HL_MAINNET_ADDRESS. A missing file adds nothing; an unreadable or malformed one raises ExecutorConfigError."""
    out = set()
    try:
        vals = [(os.environ if env is None else env).get(STAGE2_HL_ADDRESS_ENV)]
        p = Path(config_path) if config_path is not None else None
        if p is not None and p.exists():
            cfg = json.loads(p.read_text(encoding="utf-8"))
            vals += [cfg.get("address"), cfg.get("agent_address")]
    except Exception as e:
        raise ExecutorConfigError(f"STAGE2_HL_ACCOUNT_UNREADABLE: {type(e).__name__}") from None
    for v in vals:
        if v not in (None, ""):
            if not (isinstance(v, str) and _ADDR_RE.fullmatch(v.strip())):
                raise ExecutorConfigError("STAGE2_HL_ACCOUNT_UNREADABLE: not an address")
            out.add(v.strip().lower())
    return frozenset(out)


def derived_tag(prefix: str, base: str) -> str:
    """A rail tag for a derived leg: prefix.base when that is a valid label, else prefix.<sha256(base)[:24]>. Deterministic."""
    tag = f"{prefix}.{base}"
    if drb.label_ok(tag):
        return tag
    return f"{prefix}.{hashlib.sha256(str(base).encode('utf-8', 'surrogatepass')).hexdigest()[:24]}"


def _host(url: Any) -> Optional[str]:
    try:
        return urlsplit(url).hostname if isinstance(url, str) else None
    except ValueError:
        return None


def require_mainnet_transport(transport: Any, production_host: str, what: str) -> None:
    """STRICT_MAINNET_ONLY at construction: a transport that declares strict_mainnet_only must declare it True, and one that carries
    a base_url must point at the venue's production host. A test double that declares neither passes (it reaches no venue)."""
    flag = getattr(transport, "strict_mainnet_only", True)
    if flag is not True:
        raise ExecutorConfigError(f"{what}: strict_mainnet_only must be True (MAINNET ONLY)")
    base = getattr(transport, "base_url", None)
    if base is not None and _host(base) != production_host:
        raise ExecutorConfigError(f"{what}: base_url host is not {production_host} (MAINNET ONLY)")


def _status(rec: Mapping[str, Any]) -> str:
    return str(rec.get("status", rec.get("order_state", ""))).strip().lower()


_WORKING_STATUSES = frozenset({"open", "untriggered", "live", "resting", "new", "partially_filled", "unmatched", "delayed"})


JOURNAL_WRITER = "stage5_7_live_executors"


def _journal(rail: Any, event: str, ref: str, ts_ms: int, data: Mapping[str, Any], *, opening: bool = False) -> Optional[str]:
    """Executor event in the rail's own hash-chained journal (drb / pmx journal API), stamped inside the hash with the machine that
    wrote it (host_stamp, as the rail's own records are), so a restart on this machine owns its Stage 5 / 6 rows and a copy of the
    journal on another machine does not (w60_wiring_providers.record_ids). None when written, else why not.

    A stamp fault (no name of its own, a shared or unreadable host id) is never quiet: host_stamp.record_fault alerts. An opening's
    plan row (opening=True) is then NOT written and the caller refuses the opening (HOST_STAMP_FAILED, fail closed). Every other row
    records what already went out (results, hedges, unwinds, FLATTEN): it is written unstamped with host_stamp.FAULT_FIELD naming the
    fault, so a reduction is never blocked by the stamp. A failed journal write alerts too (JOURNAL_WRITE_FAILED)."""
    try:
        st: Dict[str, str] = host_stamp.stamp_checked()
    except Exception as e:
        code = getattr(e, "code", host_stamp.HOST_ID_UNREADABLE)
        host_stamp.record_fault(code, writer=JOURNAL_WRITER, event=event, detail=getattr(e, "detail", type(e).__name__))
        if opening:
            return "HOST_STAMP_FAILED"
        st = {host_stamp.FAULT_FIELD: code}
    try:
        rail.journal.append(event, ref, ts_ms, {**data, **st})
        return None
    except Exception as e:
        host_stamp.record_fault("JOURNAL_WRITE_FAILED", writer=JOURNAL_WRITER, event=event, detail=type(e).__name__,
                                alert="JOURNAL_WRITE_FAILED")
        return "JOURNAL_WRITE_FAILED"


def _venue_fill(res: drb.ExecResult, transport: Any) -> Tuple[Optional[Decimal], str]:
    """(filled amount, venue status) of a rail result. ACCEPTED / DUPLICATE read the venue record; SEND_UNKNOWN or a record without a
    fill asks the venue once (transport.lookup). (None, ...) means the fill cannot be known; REJECTED / NOT_ACCEPTED fill nothing."""
    if res.status in (drb.REJECTED, drb.NOT_ACCEPTED, drb.NOTHING_TO_REDUCE):
        return _ZERO, res.status
    rec: Any = dict(res.venue or {}) if res.status in (drb.ACCEPTED, drb.DUPLICATE) else None
    if rec is None or rec.get("filled_amount") is None:
        try:
            rec = transport.lookup(res.cloid) if res.cloid else None
        except Exception:
            return None, "LOOKUP_FAILED"
        if not isinstance(rec, Mapping):
            # no venue record yet is NOT "nothing filled": a send that raised may still land, so the fill stays unknown
            return None, "NO_VENUE_RECORD"
    try:
        filled = num(rec.get("filled_amount"), "filled_amount")
    except ExecutorInputError:
        return None, "FILL_UNREADABLE"
    return (filled if filled >= 0 else None), _status(rec)


def _cancel_rest(transport: Any, cloid: str) -> Tuple[bool, Optional[Decimal]]:
    """Cancel what still rests of an order, then read its final fill. (confirmed, final filled amount or None)."""
    cancel = getattr(transport, "cancel", None)
    if not callable(cancel):
        return False, None
    try:
        cancel(cloid)
        rec = transport.lookup(cloid)
    except Exception:
        return False, None
    if not isinstance(rec, Mapping):
        return False, None
    try:
        filled = num(rec.get("filled_amount"), "filled_amount")
    except ExecutorInputError:
        return False, None
    return _status(rec) not in _WORKING_STATUSES, filled


def read_position(reader: Optional[Callable[..., Any]], *args: Any) -> Optional[Decimal]:
    """A venue position read through an injected reader: a number, or a mapping carrying "size" (signed, long > 0) or "shares".
    None when there is no reader, it raised, or the answer is not an exact number (the caller then refuses to guess)."""
    if reader is None:
        return None
    try:
        ans = reader(*args)
        if isinstance(ans, Mapping):
            ans = ans.get("size", ans.get("shares"))
        return num(ans, "position")
    except Exception:
        return None


def _closed(res: drb.ExecResult, size: Decimal, transport: Any) -> bool:
    """A reduce-only close the venue confirms done for at least size."""
    if res.status == drb.NOTHING_TO_REDUCE:
        return True
    if res.status not in (drb.ACCEPTED, drb.DUPLICATE, drb.SEND_UNKNOWN):
        return False
    filled, status = _venue_fill(res, transport)
    return filled is not None and filled >= size and status not in _WORKING_STATUSES


# ================================================================================================= Stage 5: Deribit vol + delta hedge
@dataclass(frozen=True)
class PortfolioMargin:
    """A Deribit portfolio-margin read, USD, received at recv_ms on THIS PC's clock (never the exchange's stamp)."""
    equity_usd: Any
    initial_margin_usd: Any
    maintenance_margin_usd: Any
    recv_ms: Optional[int]


@dataclass(frozen=True)
class HedgeSpec:
    """How to hedge on the perp: symbol, lot step (hedge qty is rounded DOWN onto it), the book it is priced on (received on this PC's
    clock), the IOC limit (price) and the stop distance an opening hedge carries (a fraction of price)."""
    symbol: str
    qty_step: Any
    price: Any
    bid: Any
    ask: Any
    quote_recv_ms: Optional[int]
    stop_distance_frac: Any = Decimal("0.05")
    strategy_id: str = "stage5_delta_hedge"


@dataclass(frozen=True)
class HedgeOrder:
    """What a delta-hedge router is asked to do. side BUY / SELL; nonce names the decision (deterministic, from the option's cloid)."""
    symbol: str
    side: str
    qty: Decimal
    nonce: str
    reduce_only: bool
    risk_action: Optional[str]
    spec: HedgeSpec


@dataclass(frozen=True)
class HedgePosition:
    symbol: str
    side: str                     # the position's side: BUY (long perp) or SELL (short perp)
    qty: Decimal
    spec: HedgeSpec


@dataclass(frozen=True)
class HedgeFill:
    status: str                   # FILLED | PARTIAL | RESTING | REJECTED | UNKNOWN (anything else read as UNKNOWN)
    filled_qty: Optional[Decimal]
    raw: Mapping[str, Any] = field(default_factory=dict)

    @property
    def known(self) -> bool:
        return self.filled_qty is not None and self.status in ("FILLED", "PARTIAL", "REJECTED")


def read_hedge_answer(ans: Any) -> HedgeFill:
    """A router's answer as a HedgeFill. Unreadable, RESTING (the rest may still fill), DUPLICATE / ALREADY_AT_VENUE and a fill without
    its size are UNKNOWN: never taken as filled and never as refused."""
    if not isinstance(ans, Mapping):
        return HedgeFill("UNKNOWN", None, {})
    status = str(ans.get("status", "")).strip().upper()
    raw = {str(k): (str(v) if isinstance(v, Decimal) else v) for k, v in ans.items() if isinstance(v, (str, int, bool, Decimal))
           or v is None}
    try:
        filled: Optional[Decimal] = num(ans.get("filled_qty"), "filled_qty") if ans.get("filled_qty") is not None else None
    except ExecutorInputError:
        filled = None
    if filled is not None and filled < 0:
        filled = None
    if status in ("REJECTED", "BLOCKED", "INVALID", "DRY_RUN_DISARMED", "DRY_RUN"):
        return HedgeFill("REJECTED" if not filled else "PARTIAL", filled if filled is not None else _ZERO, raw)
    if status == "FILLED" and filled is not None and filled > 0:
        return HedgeFill("FILLED", filled, raw)
    if status == "PARTIAL" and filled is not None and filled > 0:
        return HedgeFill("PARTIAL", filled, raw)
    return HedgeFill("UNKNOWN", None, raw)


class HLRouterDeltaHedge:
    """Adapter: a HedgeOrder as an HLUniversalRouter intent (perp, taker IOC). An opening hedge carries its exchange-side stop
    (stop_distance_frac beyond price) and needs the router's own arming, proof gate, caps, fresh quote and margin; a reducing hedge
    (unwind / flatten) is priced through the book by EXIT_SLIPPAGE and skips every router gate (HLUniversalRouter I2)."""

    def __init__(self, router: Any) -> None:
        if not callable(getattr(router, "execute", None)):
            raise ExecutorConfigError("HLRouterDeltaHedge needs an HLUniversalRouter (execute)")
        self.router = router
        self._cloids: Dict[str, str] = {}

    def lookup(self, order: HedgeOrder, answer: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
        """The venue's record of a hedge order, by the cloid the router answered with (or the one it gave this nonce before), read
        with the router's own parser. None when there is no cloid to ask about or the venue has no record."""
        cloid = answer.get("cloid") if isinstance(answer, Mapping) else None
        cloid = cloid if isinstance(cloid, str) and cloid else self._cloids.get(order.nonce)
        ask = getattr(getattr(self.router, "transport", None), "lookup_order_by_cloid", None)
        if not cloid or not callable(ask):
            return None
        rec = ask(VENUE_HL, order.symbol, cloid)
        if not isinstance(rec, Mapping):
            return None
        status, filled = hl_answer(rec)
        return {"status": status, "filled_qty": filled, "cloid": cloid}

    def hl_identity(self) -> Tuple[Optional[str], Optional[str], bool]:
        """I9: (traded account, API wallet that signs, whether it signs at all), lower-case; None where it cannot be read (a wrapper
        such as a lambda hides the signer)."""
        t = getattr(self.router, "transport", None)
        user = getattr(t, "user_address", None)
        sign = getattr(t, "_sign", None)
        agent = getattr(getattr(sign, "__self__", sign), "address", None) if sign is not None else None
        low = lambda a: a.lower() if isinstance(a, str) and _ADDR_RE.fullmatch(a) else None   # noqa: E731
        return low(user), low(agent), sign is not None

    def cancel_stop(self, order: HedgeOrder, answer: Mapping[str, Any]) -> bool:
        """I9: cancel the reduce-only stop the router rested for this opening hedge (child_cloid(VENUE_HL, cloid, "sl")), then read
        it back. True only when the venue no longer shows it resting (no record, or a terminal status)."""
        cloid = answer.get("cloid") if isinstance(answer, Mapping) else None
        cloid = cloid if isinstance(cloid, str) and cloid else self._cloids.get(order.nonce)
        t = getattr(self.router, "transport", None)
        if not cloid or t is None:
            return False
        stop = child_cloid(VENUE_HL, cloid, "sl")
        try:
            t.cancel_by_cloid(VENUE_HL, order.symbol, stop)
        except Exception:
            pass                                                  # already gone or not reachable: the read-back decides
        try:
            rec = t.lookup_order_by_cloid(VENUE_HL, order.symbol, stop)
        except Exception:
            return False
        return rec is None or (isinstance(rec, Mapping) and str(rec.get("status", "")).strip().lower() in HL_TERMINAL)

    def __call__(self, order: HedgeOrder) -> Mapping[str, Any]:
        s = order.spec
        price, bid, ask = num(s.price, "hedge_price"), num(s.bid, "hedge_bid"), num(s.ask, "hedge_ask")
        buy = order.side == "BUY"
        stop = None
        if order.reduce_only:
            price = mul(ask, add(_ONE, EXIT_SLIPPAGE)) if buy else mul(bid, sub(_ONE, EXIT_SLIPPAGE))
            action = FLATTEN if order.risk_action == "FLATTEN" else REDUCE
        else:
            d = num(s.stop_distance_frac, "stop_distance_frac")
            stop = mul(price, sub(_ONE, d)) if buy else mul(price, add(_ONE, d))
            action = OPEN
        intent = HLUniversalOrderIntent(strategy_id=s.strategy_id, symbol=order.symbol, side="buy" if buy else "sell", qty=order.qty,
                                        price=price, nonce_bucket=order.nonce, action=action, reduce_only=order.reduce_only,
                                        stop_loss_trigger=stop, bid=bid, ask=ask, quote_recv_ms=s.quote_recv_ms)
        res = self.router.execute(intent)
        if isinstance(res.cloid, str) and res.cloid:
            self._cloids[order.nonce] = res.cloid
        return {"status": res.status, "filled_qty": res.filled_qty, "cloid": res.cloid, "reasons": ",".join(res.reasons)}


@dataclass(frozen=True)
class VolExecReceipt:
    status: str
    reasons: Tuple[str, ...] = ()
    option: Optional[drb.ExecResult] = None
    filled_contracts: Optional[Decimal] = None
    position_delta: Optional[Decimal] = None
    hedge_qty: Optional[Decimal] = None
    hedge_side: Optional[str] = None
    hedge: Optional[HedgeFill] = None
    unhedged_delta_residual: Optional[Decimal] = None
    hedge_fill_known: bool = True
    halted: bool = False
    unwind: Tuple[Any, ...] = ()
    unwind_confirmed: Optional[bool] = None


@dataclass(frozen=True)
class FlattenReceipt:
    options: Tuple[drb.ExecResult, ...]
    hedges: Tuple[Tuple[HedgePosition, HedgeFill], ...]
    errors: Tuple[str, ...] = ()


class DeribitVolLiveExecutor:
    """Stage 5. A Deribit option opening and its perp delta hedge as one unit (module docstring: states, invariants, failures).

    rail: a DeribitOptionsRail; transport: its DeribitV2SignedTransport (or a double with lookup / send / cancel). The rail must send
    through this transport: a rail on the default DisarmedTransport is wired to it here, any other transport is refused.
    hedge_router: callable(HedgeOrder) -> {"status", "filled_qty"} (HLRouterDeltaHedge, or a Deribit perp hedge callable).
    hedge_lookup: callable(HedgeOrder, answer) -> the venue's record of that hedge (default: hedge_router.lookup when it has one).
    hedge_position_reader: callable(symbol) -> the venue's signed net perp position (long > 0); option_position_reader:
    callable(instrument_name) -> the signed net option position (default: transport.position, Deribit private/get_position).

    Unknown fills are never torn down blind. A reduce-only order on a shared instrument is bounded by the account's NET position,
    which holds every earlier hedged trade too, so an unwind sized from a fill nobody confirmed could close another trade's leg.
    Order: look the order up by its deterministic id; if it is still unknown, unwind at most (venue position - what this executor
    has booked on that instrument), capped at this trade's size; with no position read, send nothing and flag RECONCILE_REQUIRED
    (the rail stays halted either way)."""

    def __init__(self, rail: drb.DeribitOptionsRail, transport: Any, hedge_router: Optional[Callable[[HedgeOrder], Any]], *,
                 env: Optional[Mapping[str, str]] = None, now_ms: Optional[Callable[[], int]] = None,
                 max_margin_age_ms: int = 15_000, max_im_utilization: Any = Decimal("0.50"),
                 max_mm_utilization: Any = Decimal("0.35"), contract_multiplier: Any = Decimal("1"),
                 max_unhedged_delta: Any = Decimal("0"), max_hedge_qty: Any = Decimal("50"), hedge_timeout_ms: int = 5_000,
                 hedge_lookup: Optional[Callable[[HedgeOrder, Mapping[str, Any]], Any]] = None,
                 hedge_position_reader: Optional[Callable[[str], Any]] = None,
                 option_position_reader: Optional[Callable[[str], Any]] = None, status_path: Any = None,
                 stage2_config: Any = STAGE2_HL_CONFIG) -> None:
        if not isinstance(rail, drb.DeribitOptionsRail):
            raise ExecutorConfigError("rail must be a DeribitOptionsRail")
        require_mainnet_transport(transport, DERIBIT_PRODUCTION_HOST, "deribit transport")
        if isinstance(rail.transport, drb.DisarmedTransport):
            rail.transport = transport
        elif rail.transport is not transport:
            raise ExecutorConfigError("the rail sends through another transport")
        if hedge_router is not None and not callable(hedge_router):
            raise ExecutorConfigError("hedge_router must be callable")
        if any(type(v) is not int or v <= 0 for v in (max_margin_age_ms, hedge_timeout_ms)):
            raise ExecutorConfigError("max_margin_age_ms and hedge_timeout_ms must be positive integers (ms)")
        self.rail = rail
        self.transport = transport
        self.hedge_router = hedge_router
        self._env = env
        self._now_ms = now_ms if now_ms is not None else (lambda: time.time_ns() // 1_000_000)
        self.max_margin_age_ms = max_margin_age_ms
        self.max_im_utilization = num(max_im_utilization, "max_im_utilization")
        self.max_mm_utilization = num(max_mm_utilization, "max_mm_utilization")
        self.contract_multiplier = num(contract_multiplier, "contract_multiplier")
        self.max_unhedged_delta = num(max_unhedged_delta, "max_unhedged_delta")
        self.max_hedge_qty = num(max_hedge_qty, "max_hedge_qty")
        self.hedge_timeout_ms = hedge_timeout_ms
        if self.contract_multiplier <= 0 or self.max_unhedged_delta < 0 or self.max_hedge_qty <= 0:
            raise ExecutorConfigError("contract_multiplier and max_hedge_qty must be > 0, max_unhedged_delta >= 0")
        hedge_lookup = hedge_lookup if hedge_lookup is not None else getattr(hedge_router, "lookup", None)
        option_position_reader = (option_position_reader if option_position_reader is not None
                                  else getattr(transport, "position", None))
        for f in (hedge_lookup, hedge_position_reader, option_position_reader):
            if f is not None and not callable(f):
                raise ExecutorConfigError("hedge_lookup and the position readers must be callable")
        self.hedge_lookup = hedge_lookup
        self.hedge_position_reader = hedge_position_reader
        self.option_position_reader = option_position_reader
        self._own_hl_account(hedge_router, hedge_position_reader, stage2_config)
        self.canary_session = CanarySession()
        self._lock = threading.RLock()
        self._halted = False
        self._options: Dict[Tuple[str, str], drb.OptionPosition] = {}
        self._hedges: Dict[Tuple[str, str], HedgePosition] = {}
        _attach_status(self, "DERIBIT_OPTIONS_VOL_SURFACE", status_path)

    def _own_hl_account(self, hedge_router: Any, reader: Any, stage2_config: Any) -> None:
        """I9 (R-210): a reduce-only take-back or flatten on a netted account Stage 2 also trades would close Stage 2's position, so
        an HL hedge router must trade an account of Stage 5's own, signed by an API wallet that is not Stage 2's, and the hedge
        position reader must expose and read that same account. Refused at construction otherwise. A router that is not an
        HLRouterDeltaHedge must declare its venue (hedge_venue in NON_HL_HEDGE_VENUES): a lambda or partial wrapping one is refused,
        never skipped, because its HL account cannot be checked."""
        self._hl_user: Optional[str] = None
        if hedge_router is None:
            return                                                # every opening is refused NO_HEDGE_ROUTER
        if not isinstance(hedge_router, HLRouterDeltaHedge):
            venue = getattr(hedge_router, "hedge_venue", None)
            if isinstance(venue, str) and venue in NON_HL_HEDGE_VENUES:
                return                                            # declared non-HL (a Deribit perp hedge): no HL account to share
            raise ExecutorConfigError("HEDGE_ROUTER_UNDECLARED: use HLRouterDeltaHedge, or declare hedge_venue in "
                                      f"{sorted(NON_HL_HEDGE_VENUES)}")
        user, agent, signs = hedge_router.hl_identity()
        if user is None or (signs and agent is None):
            raise ExecutorConfigError("STAGE5_HL_ACCOUNT_UNVERIFIABLE: the hedge's HL account or API wallet cannot be read")
        stage2 = stage2_hl_identities(stage2_config, self._env)
        if user in stage2 or agent in stage2:
            raise ExecutorConfigError("STAGE5_ON_STAGE2_HL_ACCOUNT: Stage 5 needs its own HL sub-account and API wallet")
        if reader is not None:
            named = getattr(reader, "user", None)
            named = named if named is not None else getattr(reader, "user_address", None)
            if not (isinstance(named, str) and _ADDR_RE.fullmatch(named)):
                raise ExecutorConfigError("HEDGE_POSITION_READER_ACCOUNT_UNKNOWN: the reader must expose the account it reads")
            if named.lower() != user:
                raise ExecutorConfigError("HEDGE_POSITION_READER_NOT_STAGE5_ACCOUNT: the take-back would be sized from another book")
        self._hl_user = user

    def declared_account_reasons(self) -> List[str]:
        """I9b: with an HL hedge router, an opening needs APEX_STAGE5_HL_ACCOUNT (set by the owner) equal to the router transport's
        user_address, compared lower-case. Reductions never ask."""
        if self._hl_user is None:
            return []
        try:
            declared = (os.environ if self._env is None else self._env).get(STAGE5_HL_ACCOUNT_ENV)
        except Exception:
            declared = None
        if not isinstance(declared, str) or not declared.strip():
            return ["STAGE5_HL_ACCOUNT_UNSET"]
        return [] if declared.strip().lower() == self._hl_user else ["STAGE5_HL_ACCOUNT_MISMATCH"]

    # -- state
    def armed(self) -> bool:
        return arm_flag(self._env, STAGE5_ARM_ENV)

    @_published
    def halt(self) -> None:
        """No new risk from this executor or its rail; reductions and flatten_all still go."""
        with self._lock:
            self._halted = True
            self.rail.halt()

    def halted(self) -> bool:
        return self._halted or self.rail.halted()

    def book(self) -> Tuple[Tuple[drb.OptionPosition, ...], Tuple[HedgePosition, ...]]:
        with self._lock:
            return tuple(self._options.values()), tuple(self._hedges.values())

    # -- checks
    def margin_reasons(self, margin: Optional[PortfolioMargin]) -> List[str]:
        """Live portfolio margin: present, exact, fresh (max_margin_age_ms on this PC's clock), and IM / MM within the utilization caps."""
        if not isinstance(margin, PortfolioMargin):
            return ["MARGIN_MISSING"]
        if type(margin.recv_ms) is not int:
            return ["MARGIN_TIME_MISSING"]
        age = self._now_ms() - margin.recv_ms
        if age > self.max_margin_age_ms:
            return ["MARGIN_STALE"]
        if age < -CLOCK_SLACK_MS:
            return ["MARGIN_CLOCK"]
        try:
            eq, im, mm = (num(margin.equity_usd, "equity_usd"), num(margin.initial_margin_usd, "initial_margin_usd"),
                          num(margin.maintenance_margin_usd, "maintenance_margin_usd"))
        except ExecutorInputError as e:
            return [e.code]
        if eq <= 0 or im < 0 or mm < 0:
            return ["MARGIN_INVALID"]
        out = []
        if im > mul(eq, self.max_im_utilization):
            out.append("IM_UTILIZATION_CAP")
        if mm > mul(eq, self.max_mm_utilization):
            out.append("MM_UTILIZATION_CAP")
        return out

    def _pre_reasons(self, order: drb.OptionOrder, option_delta: Any, hedge: HedgeSpec,
                     margin: Optional[PortfolioMargin]) -> Tuple[List[str], Optional[Decimal]]:
        reasons: List[str] = []
        if not self.armed():
            reasons.append(f"EXECUTOR_DISARMED:{STAGE5_ARM_ENV}!=1")
        if self.halted():
            reasons.append("HALTED")
        if not isinstance(order, drb.OptionOrder):
            return reasons + ["ORDER_INVALID"], None
        if drb.is_reducing(order.reduce_only, order.risk_action):
            reasons.append("OPENINGS_ONLY_USE_FLATTEN_ALL")
        if order.side == "SELL" and (not isinstance(order.wing, drb.OptionLeg) or not drb.label_ok(order.defined_risk_wing_id)):
            reasons.append("NAKED_SHORT_BLOCKED")                    # unconditional: arming never lifts it
        if order.side not in drb.SIDES:
            reasons.append("SIDE_INVALID")
        if self.hedge_router is None:
            reasons.append("NO_HEDGE_ROUTER")
        if not isinstance(hedge, HedgeSpec) or not isinstance(hedge.symbol, str) or not hedge.symbol:
            reasons.append("HEDGE_SPEC_INVALID")
        delta: Optional[Decimal] = None
        try:
            delta = num(option_delta, "option_delta")
            if not -_ONE <= delta <= _ONE:
                reasons.append("OPTION_DELTA_OUT_OF_RANGE")
            if isinstance(hedge, HedgeSpec):
                if num(hedge.qty_step, "hedge_qty_step") <= 0:
                    reasons.append("HEDGE_QTY_STEP_INVALID")
                amount = num(order.amount, "amount")
                worst = abs(mul(delta, amount, self.contract_multiplier))
                if worst > self.max_hedge_qty:
                    reasons.append("HEDGE_QTY_ABOVE_CAP")
        except ExecutorInputError as e:
            reasons.append(e.code)
        reasons += self.declared_account_reasons()
        if canary_mode(self._env):
            worst = self._canary_worst_usd(order, delta, hedge)
            reasons += canary_reasons(self._env, *worst)
            reasons += self.canary_session.refusals(self._env, _sum_or_none(*worst))
        reasons += self.margin_reasons(margin)
        return reasons, delta

    def _canary_worst_usd(self, order: drb.OptionOrder, delta: Optional[Decimal], hedge: Any) -> Tuple[Optional[Decimal], ...]:
        """I8: (the option leg's worst USD loss, the hedge's worst USD notional) at the order's own limit and the dearest hedge quote;
        (None,) when either cannot be computed. The rail floors the amount and rounds a BUY limit down, so these are upper bounds."""
        try:
            amount, und = num(order.amount, "amount"), num(order.underlying_price_usd, "underlying_price_usd")
            if order.side == "BUY":
                limit = num(order.limit_price, "limit_price")
                option_usd = mul(add(mul(limit, amount), drb.leg_fee_coin(limit, amount)), und)
            else:                                                 # strike width x amount + both legs' fees (the rail's bound)
                width = abs(sub(num(order.leg.strike, "strike"), num(order.wing.strike, "strike")))
                option_usd = add(mul(width, amount), mul(Decimal(2), drb.FEE_RATE_UNDERLYING, amount, und))
            px = max(num(hedge.price, "hedge_price"), num(hedge.bid, "hedge_bid"), num(hedge.ask, "hedge_ask"))
            return option_usd, mul(abs(mul(delta, amount, self.contract_multiplier)), px)
        except Exception:                                         # a missing quote, wing or delta: not provably inside the canary
            return (None,)

    # -- the workflow
    @_published
    def execute_option_with_hedge(self, order: drb.OptionOrder, *, option_delta: Any, hedge: HedgeSpec,
                                  margin: Optional[PortfolioMargin]) -> VolExecReceipt:
        """Open one option leg and delta-hedge exactly what fills. option_delta: per-contract delta of the instrument (a call > 0, a put
        < 0). hedge_qty = -option_delta x signed filled contracts x contract_multiplier, signed filled = +filled for a BUY, -filled for a
        SELL; rounded DOWN in size onto hedge.qty_step."""
        with self._lock:
            reasons, delta = self._pre_reasons(order, option_delta, hedge, margin)
            if reasons or delta is None:
                return VolExecReceipt("REFUSED", tuple(reasons))
            try:
                plan_ref = self.rail.cloid(order)
            except drb.RailInputError:
                return VolExecReceipt("REFUSED", ("INSTRUMENT_INVALID",))
            why = _journal(self.rail, "EXEC5_PLAN", plan_ref, self._now_ms(),
                           {"option_delta": delta, "hedge_symbol": hedge.symbol, "multiplier": self.contract_multiplier}, opening=True)
            if why:
                return VolExecReceipt("REFUSED", (why,))
            self.canary_session.count(_sum_or_none(*self._canary_worst_usd(order, delta, hedge)))   # I10: before the first send
            res = self.rail.submit(order)
            if res.status in (drb.REJECTED, drb.NOT_ACCEPTED):
                return VolExecReceipt("OPTION_NOT_PLACED", res.reasons, res)
            filled = self._option_fill(res)
            if filled is None:                                    # one more lookup by the deterministic cloid before giving up
                filled = self._option_fill(res)
            if filled is None:
                return self._fail_unknown_option(order, res, delta)
            if filled <= 0:
                return VolExecReceipt("OPTION_NOT_FILLED", res.reasons, res, _ZERO)
            return self._hedge_fill(order, res, filled, delta, hedge)

    def _option_fill(self, res: drb.ExecResult) -> Optional[Decimal]:
        """The option's final fill (venue record or one lookup; a resting remainder cancelled first), or None when unknowable."""
        filled, vstatus = _venue_fill(res, self.transport)
        if filled is not None and vstatus in _WORKING_STATUSES:   # the rest could fill later, unhedged: cancel it first
            confirmed, final = _cancel_rest(self.transport, res.cloid)
            filled = final if confirmed else None
        return filled

    def _signed(self, side: str, amount: Decimal) -> Decimal:
        return amount if side == "BUY" else amount.copy_negate()

    def _added_by_trade(self, venue_signed: Optional[Decimal], booked_signed: Decimal, side: str, cap: Decimal) -> Optional[Decimal]:
        """How much of `side` this trade can have added: venue net - this executor's booked net, in the trade's direction, within
        [0, cap]. None when the venue position could not be read."""
        if venue_signed is None:
            return None
        added = sub(venue_signed, booked_signed)
        added = added if side == "BUY" else added.copy_negate()
        return min(cap, max(_ZERO, added))

    def _booked_option(self, instrument: str) -> Decimal:
        return add(*[self._signed(p.side, p.amount) for (name, _), p in self._options.items() if name == instrument])

    def _booked_hedge(self, symbol: str) -> Decimal:
        return add(*[self._signed(p.side, p.qty) for (sym, _), p in self._hedges.items() if sym == symbol])

    def _lookup_hedge(self, horder: HedgeOrder, fill: HedgeFill) -> HedgeFill:
        """An unknown hedge answer (a raise, a timeout, DUPLICATE / ALREADY_AT_VENUE on a crash-retry) is looked up by its
        deterministic nonce / cloid before anything is decided from it. A known answer from the lookup replaces it."""
        if fill.known or self.hedge_lookup is None:
            return fill
        try:
            got = read_hedge_answer(self.hedge_lookup(horder, dict(fill.raw)))
        except Exception:
            return fill
        return HedgeFill(got.status, got.filled_qty, dict(got.raw, resolved_by_lookup=True)) if got.known else fill

    def _hedge_fill(self, order: drb.OptionOrder, res: drb.ExecResult, filled: Decimal, delta: Decimal,
                    hedge: HedgeSpec) -> VolExecReceipt:
        position_delta = mul(delta, self._signed(order.side, filled), self.contract_multiplier)
        target = position_delta.copy_negate()                     # exact hedge_qty = -option_delta x filled x multiplier
        step = num(hedge.qty_step, "hedge_qty_step")
        size = floor_step(abs(target), step)
        side = "BUY" if target > 0 else "SELL"
        if size <= 0:                                             # below one lot: nothing to send, the residual is recorded
            self._book_option(order, filled)
            _journal(self.rail, "EXEC5_HEDGED", res.cloid, self._now_ms(),
                     {"filled": filled, "hedge_qty": _ZERO, "residual": position_delta})
            return VolExecReceipt("HEDGED", ("HEDGE_BELOW_LOT_STEP",) if target else (), res, filled, position_delta, _ZERO, None,
                                  HedgeFill("FILLED", _ZERO), position_delta)
        horder = HedgeOrder(hedge.symbol, side, size, f"{res.cloid}|hedge", False, None, hedge)
        t0 = self._now_ms()
        try:
            fill = read_hedge_answer(self.hedge_router(horder))
        except Exception as e:                                    # a raising router may still have sent: unknown, never refused
            fill = HedgeFill("UNKNOWN", None, {"error": type(e).__name__})
        if self._now_ms() - t0 > self.hedge_timeout_ms and fill.status != "FILLED":
            fill = HedgeFill("UNKNOWN", None, dict(fill.raw, timed_out=True))
        fill = self._lookup_hedge(horder, fill)
        signed_hedge = self._signed(side, fill.filled_qty) if fill.filled_qty is not None else _ZERO
        residual = add(position_delta, signed_hedge)              # what stays unhedged (the lot-step remainder at best)
        got = fill.filled_qty if fill.known else None
        if got is not None and got > 0 and fill.status in ("FILLED", "PARTIAL") \
                and (got == size or abs(residual) <= self.max_unhedged_delta):
            self._book_option(order, filled)
            self._book_hedge(HedgePosition(hedge.symbol, side, got, hedge))
            _journal(self.rail, "EXEC5_HEDGED", res.cloid, self._now_ms(),
                     {"filled": filled, "hedge_qty": size, "hedge_filled": got, "hedge_side": side, "residual": residual})
            why = () if got == size else ("PARTIAL_WITHIN_TOLERANCE",)
            return VolExecReceipt("HEDGED", why, res, filled, position_delta, size, side, fill, residual)
        return self._fail_hedge(order, res, filled, position_delta, size, side, fill, residual, hedge)

    def _fail_hedge(self, order: drb.OptionOrder, res: drb.ExecResult, filled: Decimal, position_delta: Decimal, size: Decimal,
                    side: str, fill: HedgeFill, residual: Decimal, hedge: HedgeSpec) -> VolExecReceipt:
        """The hedge failed or cannot be confirmed: HALT, unwind the filled option contracts reduce-only (market), and take back the
        part of the hedge this trade added (reduce-only, so it can never open): the confirmed fill, else at most what the venue
        position shows above this executor's booked hedges; with neither, nothing is sent and the receipt asks for reconciliation."""
        self.halt()
        unwinds: List[Any] = []
        why: List[str] = [f"HEDGE_{fill.status}"]
        opt_res = self._unwind_option(order, filled)
        unwinds.append(opt_res)
        confirmed = _closed(opt_res, filled, self.transport)
        if fill.known:
            exposure: Optional[Decimal] = fill.filled_qty
        else:
            exposure = self._added_by_trade(read_position(self.hedge_position_reader, hedge.symbol),
                                            self._booked_hedge(hedge.symbol), side, size)
            if exposure is not None:
                exposure = floor_step(exposure, num(hedge.qty_step, "hedge_qty_step"))
            why += ["HEDGE_TAKEBACK_CAPPED_BY_POSITION" if exposure is not None else "HEDGE_POSITION_UNREADABLE",
                    "RECONCILE_REQUIRED"]
            confirmed = False                                     # a fill nobody confirmed may still land: never "unwound"
        back_ok = True
        if exposure and exposure > 0:
            back = self._send_hedge(HedgeOrder(hedge.symbol, "SELL" if side == "BUY" else "BUY", exposure, f"{res.cloid}|hedge-unwind",
                                               True, "HALT", hedge))
            unwinds.append(back)
            back_ok = back.known and back.filled_qty is not None and back.filled_qty >= exposure and back.status == "FILLED"
            confirmed = confirmed and back_ok
        cancel_stop = getattr(self.hedge_router, "cancel_stop", None)
        if exposure is not None and back_ok and callable(cancel_stop):
            # I9: this hedge is known flat, so its exchange stop must not outlive it (a stop left resting cuts whatever the account
            # holds next). With a fill nobody can account for, the stop stays: it only ever reduces Stage 5's own account.
            try:
                gone = cancel_stop(HedgeOrder(hedge.symbol, side, size, f"{res.cloid}|hedge", False, None, hedge), dict(fill.raw))
            except Exception:
                gone = False
            why.append("HEDGE_STOP_CANCELLED" if gone is True else "HEDGE_STOP_CANCEL_UNCONFIRMED")
            confirmed = confirmed and gone is True
        status = "HEDGE_FAILED_UNWOUND" if confirmed else "HEDGE_FAILED_UNWIND_INCOMPLETE"
        _journal(self.rail, "EXEC5_HEDGE_FAILED", res.cloid, self._now_ms(),
                 {"filled": filled, "hedge_status": fill.status, "hedge_filled": fill.filled_qty,
                  "unhedged_delta_residual": residual, "hedge_fill_known": fill.known, "hedge_takeback": exposure,
                  "unwind_confirmed": confirmed, "reasons": list(why)})
        return VolExecReceipt(status, tuple(why), res, filled, position_delta, size, side, fill, residual, fill.known,
                              True, tuple(unwinds), confirmed)

    def _fail_unknown_option(self, order: drb.OptionOrder, res: drb.ExecResult, delta: Decimal) -> VolExecReceipt:
        """The option's fill cannot be known even after a second lookup by its cloid: HALT, nothing is hedged against a number nobody
        knows, and the unwind is capped at what this trade can have added (venue position - this executor's booked position on the
        instrument, at most the order amount). A reduce-only of the whole order could close an earlier, hedged trade's contracts and
        leave its hedge naked. No position read: nothing is sent, RECONCILE_REQUIRED. The receipt is never "unwound" (the order may
        still fill)."""
        self.halt()
        amount = num(order.amount, "amount")
        why = ["OPTION_FILL_UNKNOWN"]
        try:
            instrument = drb.instrument_name(order.leg)
            cap = self._added_by_trade(read_position(self.option_position_reader, instrument), self._booked_option(instrument),
                                       order.side, amount)
        except drb.RailInputError:
            cap = None
        why += ["OPTION_UNWIND_CAPPED_BY_POSITION" if cap is not None else "OPTION_POSITION_UNREADABLE", "RECONCILE_REQUIRED"]
        unwinds: Tuple[Any, ...] = ()
        if cap is not None and cap > 0:
            unwinds = (self._unwind_option(order, cap),)
        _journal(self.rail, "EXEC5_OPTION_UNKNOWN", res.cloid, self._now_ms(),
                 {"amount": amount, "unwind_amount": cap, "reasons": list(why)})
        return VolExecReceipt("OPTION_FILL_UNKNOWN_UNWIND_INCOMPLETE", tuple(why), res, None, None, None, None, None, None, False,
                              True, unwinds, False)

    def _unwind_option(self, order: drb.OptionOrder, amount: Decimal) -> drb.ExecResult:
        close = "BUY" if order.side == "SELL" else "SELL"
        return self.rail.submit(drb.OptionOrder(leg=order.leg, side=close, amount=amount, cycle=order.cycle,
                                                tag=derived_tag("uw", order.tag), strategy_id=order.strategy_id, reduce_only=True,
                                                risk_action="HALT"))

    def _send_hedge(self, horder: HedgeOrder) -> HedgeFill:
        if self.hedge_router is None:
            return HedgeFill("UNKNOWN", None, {"error": "NO_HEDGE_ROUTER"})
        try:
            return read_hedge_answer(self.hedge_router(horder))
        except Exception as e:
            return HedgeFill("UNKNOWN", None, {"error": type(e).__name__})

    def _book_option(self, order: drb.OptionOrder, filled: Decimal) -> None:
        key = (drb.instrument_name(order.leg), order.side)
        prev = self._options.get(key)
        amount = add(prev.amount, filled) if prev is not None else filled
        self._options[key] = drb.OptionPosition(order.leg, order.side, amount)

    def _book_hedge(self, pos: HedgePosition) -> None:
        key = (pos.symbol, pos.side)
        prev = self._hedges.get(key)
        self._hedges[key] = HedgePosition(pos.symbol, pos.side, add(prev.qty, pos.qty) if prev is not None else pos.qty, pos.spec)

    @_published
    def flatten_all(self, cycle: str, *, option_positions: Optional[Sequence[drb.OptionPosition]] = None,
                    hedge_positions: Optional[Sequence[HedgePosition]] = None,
                    hedge_quotes: Optional[Mapping[str, HedgeSpec]] = None, strategy_id: str = "apex") -> FlattenReceipt:
        """HALT, then unwind every option (the rail's flatten: shorts bought back first, a wing kept while its short is open) AND every
        perp hedge (reduce-only, FLATTEN), from the positions given (reconciliation) or this executor's own book. Never blocked by
        arming, HALT, margin or quotes; one leg failing never stops the others. hedge_quotes refreshes a hedge's book by symbol."""
        with self._lock:
            errors: List[str] = []
            try:
                self.halt()
            except Exception as e:
                errors.append(f"HALT_{type(e).__name__}")
            opts = list(option_positions) if option_positions is not None else list(self._options.values())
            hedges = list(hedge_positions) if hedge_positions is not None else list(self._hedges.values())
            try:
                opt_results = tuple(self.rail.flatten(opts, cycle, strategy_id))
            except Exception as e:
                opt_results = ()
                errors.append(f"OPTION_FLATTEN_{type(e).__name__}")
            hedge_results: List[Tuple[HedgePosition, HedgeFill]] = []
            for pos in hedges:
                spec = (hedge_quotes or {}).get(pos.symbol, pos.spec)
                fill = self._send_hedge(HedgeOrder(pos.symbol, "SELL" if pos.side == "BUY" else "BUY", pos.qty,
                                                   f"{cycle}|flatten|{pos.symbol}|{pos.side}", True, "FLATTEN", spec))
                hedge_results.append((pos, fill))
                if fill.status == "FILLED" and fill.filled_qty is not None and fill.filled_qty >= pos.qty:
                    self._hedges.pop((pos.symbol, pos.side), None)
            for o, r in zip(opts, opt_results):
                if drb.closed_in_full(r):
                    try:
                        self._options.pop((drb.instrument_name(o.leg), o.side), None)
                    except drb.RailInputError:
                        pass
            _journal(self.rail, "EXEC5_FLATTEN_ALL", "flatten", self._now_ms(),
                     {"options": len(opts), "hedges": len(hedges), "errors": errors})
            return FlattenReceipt(opt_results, tuple(hedge_results), tuple(errors))


# ====================================================================================== Stage 6: prediction-market Dutch-book pairs
@dataclass(frozen=True)
class ArbLeg:
    """One leg of a pair: BUY outcome on venue / market at limit_price (exact, on the venue's tick). depth_shares is what the book
    shows at that price (the thinner leg goes first); exit_price is the limit a reduce-only exit of this leg sells at."""
    venue: str
    market_id: str
    outcome: str
    limit_price: Any
    depth_shares: Any
    exit_price: Any
    time_to_expiry_s: Any


@dataclass(frozen=True)
class ArbPlan:
    shares: Decimal
    first: ArbLeg
    second: ArbLeg
    fees: Tuple[Decimal, Decimal]                 # (first, second) at the planned size
    cost_usd: Decimal
    net_edge_usd: Decimal
    per_share_cost: Decimal


@dataclass(frozen=True)
class ArbPosition:
    venue: str
    market_id: str
    outcome: str
    shares: Decimal
    cost_usd: Decimal
    fee_usd: Decimal
    event_key: str


@dataclass(frozen=True)
class ArbReceipt:
    status: str
    reasons: Tuple[str, ...] = ()
    plan: Optional[ArbPlan] = None
    leg1: Optional[drb.ExecResult] = None
    leg1_filled: Optional[Decimal] = None
    leg2: Optional[drb.ExecResult] = None
    leg2_filled: Optional[Decimal] = None
    hedged_shares: Decimal = _ZERO
    exits: Tuple[drb.ExecResult, ...] = ()
    rail_halted: bool = False


@dataclass(frozen=True)
class SettlementReceipt:
    venue: str
    market_id: str
    resolved_outcome: str
    payout_usd: Decimal
    cost_usd: Decimal
    pnl_usd: Decimal
    positions: int


def polymarket_fee(price: Decimal, shares: Decimal, bps: Decimal) -> Decimal:
    """bps of the notional (price x shares), rounded UP to one USDC base unit (0.000001). bps = 0 gives 0 exactly."""
    if bps == 0:
        return _ZERO
    return ceil_step(div(mul(bps, price, shares), Decimal(10_000)), _USDC_UNIT)


def kalshi_fee_usd(price: Decimal, shares: Decimal, rate: Decimal = KALSHI_FEE_RATE) -> Decimal:
    """Kalshi's general fee ceil(rate x C x P x (1 - P)) to the cent, in dollars, via the transport's exact integer-cent formula."""
    if shares != shares.to_integral_value() or shares < 1:
        raise ExecutorInputError("KALSHI_CONTRACTS_NOT_WHOLE")
    cents = mul(price, Decimal(100))
    if cents != cents.to_integral_value():
        raise ExecutorInputError("KALSHI_PRICE_NOT_WHOLE_CENT")
    try:
        return div(Decimal(kalshi_fee_cents(int(shares), int(cents), rate=rate)), Decimal(100))
    except Exception:
        raise ExecutorInputError("KALSHI_FEE_INPUT_INVALID") from None


class PredictionVenueRouter:
    """The transport a PredictionMarketsRail sends through: each payload goes to the transport of its own venue; lookup asks the venue
    a cloid was routed to (or, for an id it has not seen, every venue: first record wins); any venue error propagates (fail closed)."""

    def __init__(self, polymarket: Any, kalshi: Any) -> None:
        self.venues = {"polymarket": polymarket, "kalshi": kalshi}
        self._routes: Dict[str, str] = {}
        self._lock = threading.Lock()

    def for_venue(self, venue: str) -> Any:
        return self.venues.get(venue)

    def send(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        venue = payload.get("venue")
        t = self.venues.get(venue) if isinstance(venue, str) else None
        if t is None:
            return {"accepted": False, "status": "VENUE_NOT_ROUTED"}
        with self._lock:
            self._routes[str(payload.get("cloid"))] = venue
        return t.send(payload)

    def lookup(self, cloid: str) -> Optional[Mapping[str, Any]]:
        with self._lock:
            venue = self._routes.get(cloid)
        order = [venue] if venue else list(self.venues)
        for v in order:
            rec = self.venues[v].lookup(cloid)
            if rec:
                return rec
        return None

    def cancel(self, cloid: str) -> Mapping[str, Any]:
        with self._lock:
            venue = self._routes.get(cloid)
        if venue is None:
            raise LookupError("CLOID_NOT_ROUTED")
        return self.venues[venue].cancel(cloid)


class PredictionArbLiveExecutor:
    """Stage 6. Dutch-book / cross-venue pairs on the binary-markets rail (module docstring: states, invariants, failures).

    The rail must send through a PredictionVenueRouter over the two transports given: a rail on the default DisarmedTransport is
    wired to one here; a rail on any other transport is refused.

    position_reader: callable(venue, market_id, outcome) -> shares held at the venue. A leg whose fill stays unknown after a second
    lookup by its cloid is exited only up to (shares held - shares this executor has booked on that market / outcome), at most the
    leg's size: a reduce-only SELL of the whole leg could sell an earlier hedged pair's shares. No reader: no exit, the rail halts
    and the receipt says RECONCILE_REQUIRED."""

    def __init__(self, rail: pmx.PredictionMarketsRail, polymarket: Any, kalshi: Any, *, env: Optional[Mapping[str, str]] = None,
                 now_ms: Optional[Callable[[], int]] = None, min_edge_buffer: Any = Decimal("0.01"),
                 polymarket_fee_bps: Any = Decimal("0"), kalshi_fee_rate: Any = KALSHI_FEE_RATE,
                 max_market_notional_usd: Any = Decimal("500"), max_total_notional_usd: Any = Decimal("2000"),
                 position_reader: Optional[Callable[[str, str, str], Any]] = None, status_path: Any = None) -> None:
        if position_reader is not None and not callable(position_reader):
            raise ExecutorConfigError("position_reader must be callable")
        self.position_reader = position_reader
        if not isinstance(rail, pmx.PredictionMarketsRail):
            raise ExecutorConfigError("rail must be a PredictionMarketsRail")
        require_mainnet_transport(polymarket, POLYMARKET_PRODUCTION_HOST, "polymarket transport")
        require_mainnet_transport(kalshi, KALSHI_PRODUCTION_HOST, "kalshi transport")
        if isinstance(rail.transport, pmx.DisarmedTransport):
            rail.transport = PredictionVenueRouter(polymarket, kalshi)
        elif not (isinstance(rail.transport, PredictionVenueRouter) and rail.transport.venues["polymarket"] is polymarket
                  and rail.transport.venues["kalshi"] is kalshi):
            raise ExecutorConfigError("the rail sends through another transport")
        self.rail = rail
        self.router: PredictionVenueRouter = rail.transport
        self._env = env
        self._now_ms = now_ms if now_ms is not None else (lambda: time.time_ns() // 1_000_000)
        self.min_edge_buffer = num(min_edge_buffer, "min_edge_buffer")
        self.polymarket_fee_bps = num(polymarket_fee_bps, "polymarket_fee_bps")
        self.kalshi_fee_rate = num(kalshi_fee_rate, "kalshi_fee_rate")
        self.max_market_notional_usd = num(max_market_notional_usd, "max_market_notional_usd")
        self.max_total_notional_usd = num(max_total_notional_usd, "max_total_notional_usd")
        if not (_ZERO <= self.min_edge_buffer < _ONE and self.polymarket_fee_bps >= 0 and _ZERO <= self.kalshi_fee_rate <= _ONE
                and self.max_market_notional_usd > 0 and self.max_total_notional_usd > 0):
            raise ExecutorConfigError("edge buffer, fee schedule or notional caps out of range")
        self.canary_session = CanarySession()
        self._lock = threading.RLock()
        self._halted = False
        self._positions: List[ArbPosition] = []
        self.realized_pnl_usd = _ZERO
        _attach_status(self, "PREDICTION_MARKETS_WEATHER", status_path)

    # -- state
    def armed(self) -> bool:
        return arm_flag(self._env, STAGE6_ARM_ENV)

    @_published
    def halt(self) -> None:
        with self._lock:
            self._halted = True
            self.rail.halt()

    def halted(self) -> bool:
        return self._halted or self.rail.halted()

    def positions(self) -> Tuple[ArbPosition, ...]:
        with self._lock:
            return tuple(self._positions)

    def market_notional(self, venue: str, market_id: str) -> Decimal:
        with self._lock:
            return add(*[add(p.cost_usd, p.fee_usd) for p in self._positions if p.venue == venue and p.market_id == market_id])

    def total_notional(self) -> Decimal:
        with self._lock:
            return add(*[add(p.cost_usd, p.fee_usd) for p in self._positions])

    # -- pricing
    def fee(self, venue: str, price: Decimal, shares: Decimal) -> Decimal:
        if venue == "kalshi":
            return kalshi_fee_usd(price, shares, self.kalshi_fee_rate)
        if venue == "polymarket":
            return polymarket_fee(price, shares, self.polymarket_fee_bps)
        raise ExecutorInputError("VENUE_NOT_ALLOWLISTED")

    def _rule(self, venue: str) -> pmx.VenueRule:
        rule = self.rail.venues.get(venue) if venue in pmx.VENUES else None
        if rule is None:
            raise ExecutorInputError("VENUE_NOT_ALLOWLISTED")
        return rule

    def plan_pair(self, leg_a: ArbLeg, leg_b: ArbLeg, shares: Any) -> Tuple[List[str], Optional[ArbPlan]]:
        """Every check that needs no transport: legs, exact prices on tick, sizes on both steps within the thinner book, exact fees,
        sum(p_i + fee_i / shares) < 1 - min_edge_buffer, both rails' edge gates, and the per-market / total notional caps."""
        reasons: List[str] = []
        try:
            for leg in (leg_a, leg_b):
                if not isinstance(leg, ArbLeg):
                    return ["LEG_INVALID"], None
                if leg.outcome not in pmx.OUTCOMES:
                    reasons.append("OUTCOME_INVALID")
            if reasons:
                return reasons, None
            if {leg_a.outcome, leg_b.outcome} != {"YES", "NO"}:
                reasons.append("LEGS_NOT_COMPLEMENTARY")
            if (leg_a.venue, leg_a.market_id) == (leg_b.venue, leg_b.market_id) and leg_a.outcome == leg_b.outcome:
                reasons.append("LEGS_IDENTICAL")
            rule_a, rule_b = self._rule(leg_a.venue), self._rule(leg_b.venue)
            px: Dict[int, Decimal] = {}
            for i, (leg, rule) in enumerate(((leg_a, rule_a), (leg_b, rule_b))):
                p = num(leg.limit_price, "limit_price")
                if not pmx.PRICE_MIN <= p <= pmx.PRICE_MAX:
                    reasons.append("PRICE_OUT_OF_BOUNDS")
                elif not on_step(p, rule.price_tick):
                    reasons.append("PRICE_OFF_TICK")
                num(leg.exit_price, "exit_price")
                px[i] = p
            step = max(rule_a.size_step, rule_b.size_step)
            depth = min(num(leg_a.depth_shares, "depth_shares"), num(leg_b.depth_shares, "depth_shares"))
            size = floor_step(min(num(shares, "shares"), depth), step)
            if size <= 0 or size < rule_a.min_size or size < rule_b.min_size:
                reasons.append("SIZE_BELOW_MIN_OR_DEPTH")
            if reasons:
                return reasons, None
            fee_a, fee_b = self.fee(leg_a.venue, px[0], size), self.fee(leg_b.venue, px[1], size)
            cost_a, cost_b = add(mul(px[0], size), fee_a), add(mul(px[1], size), fee_b)
            cost = add(cost_a, cost_b)
            per_share = div_floor(cost, size)                     # reported only; the gate below is exact
            if not cost < mul(size, sub(_ONE, self.min_edge_buffer)):   # sum(p_i + fee_i / shares) < 1 - min_edge_buffer, x shares
                reasons.append("ARB_EDGE_NOT_POSITIVE")
            net = sub(size, cost)
            if add(self.market_notional(leg_a.venue, leg_a.market_id), cost_a) > self.max_market_notional_usd \
                    or add(self.market_notional(leg_b.venue, leg_b.market_id), cost_b) > self.max_market_notional_usd:
                reasons.append("MARKET_NOTIONAL_CAP")
            if add(self.total_notional(), cost) > self.max_total_notional_usd:
                reasons.append("TOTAL_NOTIONAL_CAP")
            reasons += canary_reasons(self._env, cost_a, cost_b)  # I8: each leg is one order (a BUY limit: price x size + fee)
            reasons += self.canary_session.refusals(self._env, cost, self.total_notional())   # I10: the session, both legs
            (first, f_first, p_first), (second, f_second, p_second) = sorted(
                ((leg_a, fee_a, px[0]), (leg_b, fee_b, px[1])),
                key=lambda t: (num(t[0].depth_shares, "depth_shares"), t[0].venue, t[0].market_id))
            # The rail re-checks each leg on its own (model_prob = the no-arbitrage implied probability: leg 1 against leg 2's
            # all-in price, leg 2 against leg 1's price with leg 1's fee sunk). Mirror its gates here so a predictable leg-2 refusal
            # never strands leg 1.
            for leg, p_own, implied in ((first, p_first, implied_prob(p_second, f_second, size)),
                                        (second, p_second, implied_prob(p_first, _ZERO, size))):
                reasons += self._rail_leg_reasons(leg, p_own, size, implied)
            plan = ArbPlan(size, first, second, (f_first, f_second), cost, net, per_share)
            return list(dict.fromkeys(reasons)), plan
        except ExecutorInputError as e:
            return reasons + [e.code], None

    def _rail_leg_reasons(self, leg: ArbLeg, price: Decimal, size: Decimal, implied: Decimal) -> List[str]:
        """The rail's opening gates for one leg, with the rail's own fee function and caps (prediction_markets_exec._open)."""
        out: List[str] = []
        rule = self._rule(leg.venue)
        if not _ZERO < implied < _ONE:
            return ["ARB_IMPLIED_PROB_OUT_OF_BOUNDS"]
        fee = rule.fee(price, size)
        max_loss = add(mul(price, size), fee)
        edge = sub(sub(mul(implied, size), mul(price, size)), fee)
        if not mul(edge, Decimal(10_000)) > mul(self.rail.min_edge_bp, max_loss):     # edge_bp > min_edge_bp, without a division
            out.append("ARB_EDGE_BELOW_RAIL_MIN")
        if add(self.market_notional(leg.venue, leg.market_id), max_loss) > self.rail.max_market_loss_usd:
            out.append("RAIL_MARKET_LOSS_CAP")
        if num(leg.time_to_expiry_s, "time_to_expiry_s") < self.rail.min_expiry_buffer_s:
            out.append("EXPIRY_TOO_NEAR")
        return out

    # -- the workflow
    @_published
    def execute_dutch_book_pair(self, leg_a: ArbLeg, leg_b: ArbLeg, *, shares: Any, cycle: str, event_key: str,
                                strategy_id: str = "arb") -> ArbReceipt:
        with self._lock:
            reasons: List[str] = []
            if not self.armed():
                reasons.append(f"EXECUTOR_DISARMED:{STAGE6_ARM_ENV}!=1")
            if self.halted():
                reasons.append("HALTED")
            reasons += [r for r in self.rail.entry_gates() if r not in ("HALTED",)]
            if not (drb.label_ok(cycle) and drb.label_ok(event_key) and drb.label_ok(strategy_id)):
                reasons.append("LABEL_INVALID")
            plan_reasons, plan = self.plan_pair(leg_a, leg_b, shares)
            reasons += plan_reasons
            if reasons or plan is None:
                return ArbReceipt("REFUSED", tuple(dict.fromkeys(reasons)), plan)
            why = _journal(self.rail, "EXEC6_PLAN", f"arb:{event_key}:{cycle}", self._now_ms(),
                           {"shares": plan.shares, "cost_usd": plan.cost_usd, "net_edge_usd": plan.net_edge_usd,
                            "first": plan.first.venue, "second": plan.second.venue}, opening=True)
            if why:
                return ArbReceipt("REFUSED", (why,), plan)
            self.canary_session.count(plan.cost_usd)              # I10: counted before the first leg is sent
            return self._run_pair(plan, cycle, event_key, strategy_id)

    def _order(self, leg: ArbLeg, shares: Decimal, cycle: str, tag: str, strategy_id: str, implied: Decimal) -> pmx.BinaryOrder:
        return pmx.BinaryOrder(venue=leg.venue, market_id=leg.market_id, outcome=leg.outcome, side="BUY", shares=shares,
                               limit_price=leg.limit_price, cycle=cycle, tag=tag, strategy_id=strategy_id, model_prob=implied,
                               brier_ece_calibrated=True,       # the no-arbitrage identity is exact, not a fitted model
                               time_to_expiry_s=leg.time_to_expiry_s,
                               market_exposure_usd=self.market_notional(leg.venue, leg.market_id))

    def _leg_fill(self, res: drb.ExecResult, venue: str) -> Tuple[Optional[Decimal], bool]:
        """(final filled shares or None when unknowable, remainder cancel confirmed)."""
        t = self.router.for_venue(venue)
        filled, vstatus = _venue_fill(res, t)
        if filled is not None and vstatus in _WORKING_STATUSES:
            confirmed, final = _cancel_rest(t, res.cloid)
            if not confirmed:
                return None, False
            return final, True
        return filled, True

    def _exit(self, leg: ArbLeg, shares: Decimal, cycle: str, tag: str, strategy_id: str) -> Tuple[drb.ExecResult, bool]:
        res = self.rail.submit(pmx.BinaryOrder(venue=leg.venue, market_id=leg.market_id, outcome=leg.outcome, side="SELL",
                                               shares=shares, limit_price=leg.exit_price, cycle=cycle, tag=tag,
                                               strategy_id=strategy_id, reduce_only=True))
        return res, _closed(res, shares, self.router.for_venue(leg.venue))

    def _resolve_leg(self, res: drb.ExecResult, venue: str) -> Optional[Decimal]:
        """A leg's final fill; one more lookup by its deterministic cloid before it is called unknown."""
        f, _ = self._leg_fill(res, venue)
        return f if f is not None else self._leg_fill(res, venue)[0]

    def _unknown_exit_cap(self, leg: ArbLeg, size: Decimal) -> Optional[Decimal]:
        """What a leg whose fill is unknown can have added: venue shares held - shares booked here on that market / outcome, within
        [0, size] and on the venue's size step. None without a usable position read (then nothing is sold)."""
        held = read_position(self.position_reader, leg.venue, leg.market_id, leg.outcome)
        if held is None:
            return None
        booked = add(*[p.shares for p in self._positions
                       if (p.venue, p.market_id, p.outcome) == (leg.venue, leg.market_id, leg.outcome)])
        return floor_step(min(size, max(_ZERO, sub(held, booked))), self._rule(leg.venue).size_step)

    def _exit_unknown(self, leg: ArbLeg, size: Decimal, cycle: str, tag: str,
                      strategy_id: str) -> Tuple[Optional[drb.ExecResult], bool, str]:
        """(exit result or None, nothing left open that this leg can have added, reason) for a leg whose fill is unknown."""
        cap = self._unknown_exit_cap(leg, size)
        if cap is None:
            return None, False, "POSITION_UNREADABLE"
        if cap <= 0:
            return None, True, "EXIT_CAPPED_BY_POSITION"
        ex, ok = self._exit(leg, cap, cycle, tag, strategy_id)
        return ex, ok, "EXIT_CAPPED_BY_POSITION"

    def _run_pair(self, plan: ArbPlan, cycle: str, event_key: str, strategy_id: str) -> ArbReceipt:
        l1, l2 = plan.first, plan.second
        p1, p2 = num(l1.limit_price, "limit_price"), num(l2.limit_price, "limit_price")
        res1 = self.rail.submit(self._order(l1, plan.shares, cycle, derived_tag("arb1", event_key), strategy_id,
                                            implied_prob(p2, plan.fees[1], plan.shares)))
        if res1.status in (drb.REJECTED, drb.NOT_ACCEPTED):
            return ArbReceipt("LEG1_NOT_PLACED", res1.reasons, plan, res1, _ZERO)
        f1 = self._resolve_leg(res1, l1.venue)
        if f1 is None:                                            # unknown: halt; sell back only what leg 1 can have added
            self.halt()
            ex, ok, why = self._exit_unknown(l1, plan.shares, cycle, derived_tag("arbx1", event_key), strategy_id)
            _journal(self.rail, "EXEC6_RESULT", f"arb:{event_key}:{cycle}", self._now_ms(),
                     {"status": "LEG1_FILL_UNKNOWN", "exit": why, "exit_confirmed": ok})
            return ArbReceipt("LEG1_UNKNOWN_EXITED" if ok else "RAIL_HALT", ("LEG1_FILL_UNKNOWN", why, "RECONCILE_REQUIRED"), plan,
                              res1, None, exits=(ex,) if ex is not None else (), rail_halted=True)
        if f1 <= 0:
            return ArbReceipt("LEG1_NOT_FILLED", res1.reasons, plan, res1, _ZERO)
        step = max(self._rule(l1.venue).size_step, self._rule(l2.venue).size_step)
        q2 = floor_step(f1, step)
        if q2 < self._rule(l2.venue).min_size:
            q2 = _ZERO
        res2: Optional[drb.ExecResult] = None
        f2: Optional[Decimal] = _ZERO
        if q2 > 0:
            res2 = self.rail.submit(self._order(l2, q2, cycle, derived_tag("arb2", event_key), strategy_id,
                                                implied_prob(p1, _ZERO, q2)))
            f2 = _ZERO if res2.status in (drb.REJECTED, drb.NOT_ACCEPTED) else self._resolve_leg(res2, l2.venue)
        if f2 is None:                                            # leg 2 unknown: halt, exit leg 1's confirmed fill, leg 2 capped
            self.halt()
            ex1, ok1 = self._exit(l1, f1, cycle, derived_tag("arbx1", event_key), strategy_id)
            ex2, ok2, why = self._exit_unknown(l2, q2, cycle, derived_tag("arbx2", event_key), strategy_id)
            _journal(self.rail, "EXEC6_RESULT", f"arb:{event_key}:{cycle}", self._now_ms(),
                     {"status": "LEG2_FILL_UNKNOWN", "leg1_filled": f1, "exit": why, "exit_confirmed": ok1 and ok2})
            return ArbReceipt("LEG2_UNKNOWN_EXITED" if ok1 and ok2 else "RAIL_HALT", ("LEG2_FILL_UNKNOWN", why, "RECONCILE_REQUIRED"),
                              plan, res1, f1, res2, None, exits=tuple(e for e in (ex1, ex2) if e is not None), rail_halted=True)
        hedged = min(floor_step(f2, step), f1) if f2 > 0 else _ZERO
        surplus1, surplus2 = sub(f1, hedged), sub(f2, hedged)
        exits: List[drb.ExecResult] = []
        all_ok = True
        if surplus1 > 0:
            ex, ok = self._exit(l1, surplus1, cycle, derived_tag("arbx1", event_key), strategy_id)
            exits.append(ex)
            all_ok = all_ok and ok
        if surplus2 > 0:
            ex, ok = self._exit(l2, surplus2, cycle, derived_tag("arbx2", event_key), strategy_id)
            exits.append(ex)
            all_ok = all_ok and ok
        if hedged > 0:                                            # hedged is on the common step, so on both venues' grids
            for leg, p in ((l1, p1), (l2, p2)):
                self._positions.append(ArbPosition(leg.venue, leg.market_id, leg.outcome, hedged, mul(p, hedged),
                                                   self.fee(leg.venue, p, hedged), event_key))
        if not all_ok:
            self.halt()
        if not exits:                                             # both legs match exactly (a smaller pair when leg 1 part-filled)
            status, why = "PAIR_HEDGED", (() if hedged == plan.shares else ("PAIR_SMALLER_THAN_PLAN",))
        else:
            status, why = ("PAIR_PARTIAL_SURPLUS_EXITED" if all_ok else "RAIL_HALT"), ("LEG2_SHORT_OF_LEG1",)
        _journal(self.rail, "EXEC6_RESULT", f"arb:{event_key}:{cycle}", self._now_ms(),
                 {"status": status, "leg1_filled": f1, "leg2_filled": f2, "hedged": hedged, "surplus1": surplus1,
                  "surplus2": surplus2, "exits_confirmed": all_ok})
        return ArbReceipt(status, why, plan, res1, f1, res2, f2, hedged, tuple(exits), not all_ok)

    @_published
    def settle_market(self, venue: str, market_id: str, resolved_outcome: str) -> SettlementReceipt:
        """Market resolution: each position on (venue, market) pays $1 a share when its outcome won, $0 otherwise. Exact P&L = payout -
        cost - fees; the positions are removed and their notional released."""
        if resolved_outcome not in pmx.OUTCOMES:
            raise ExecutorInputError("RESOLVED_OUTCOME_INVALID")
        with self._lock:
            hit = [p for p in self._positions if p.venue == venue and p.market_id == market_id]
            payout = add(*[p.shares for p in hit if p.outcome == resolved_outcome])
            cost = add(*[add(p.cost_usd, p.fee_usd) for p in hit])
            pnl = sub(payout, cost)
            self._positions = [p for p in self._positions if not (p.venue == venue and p.market_id == market_id)]
            self.realized_pnl_usd = add(self.realized_pnl_usd, pnl)
            _journal(self.rail, "EXEC6_SETTLE", f"settle:{venue}:{market_id}", self._now_ms(),
                     {"resolved": resolved_outcome, "payout_usd": payout, "cost_usd": cost, "pnl_usd": pnl})
            return SettlementReceipt(venue, market_id, resolved_outcome, payout, cost, pnl, len(hit))


# ===================================================================================================== Stage 7: DeFi on-chain executor
@dataclass(frozen=True)
class EvmTx:
    """One unsigned EIP-1559 (type 2) transaction. Integers only (wei, gas, nonce); data is 0x-prefixed even-length hex calldata."""
    chain_id: int
    to: str
    data: str
    value_wei: int
    nonce: int
    gas_limit: int
    max_fee_per_gas_wei: int
    max_priority_fee_per_gas_wei: int


@dataclass(frozen=True)
class BundleWindow:
    target_block: int
    min_timestamp: int
    max_timestamp: int


@dataclass(frozen=True)
class HealthTelemetry:
    protocol: str
    contract: str
    health_factor: Any
    recv_ms: Optional[int]
    liquidation_proximity: bool = False


@dataclass(frozen=True)
class DeleveragePlan:
    action: str                   # REPAY | WITHDRAW | DELEVERAGE
    amount_usd: Any
    intent_key: str
    txs: Tuple[EvmTx, ...]
    window: BundleWindow
    max_slippage_bp: Any = None
    deadline_s: Any = None


@dataclass(frozen=True)
class ClmmPosition:
    protocol: str
    contract: str                 # the NonfungiblePositionManager every step calls
    token_id: int
    tick_lower: int
    tick_upper: int
    tick_spacing: int
    current_tick: int
    telemetry_recv_ms: Optional[int]


@dataclass(frozen=True)
class RebalancePlan:
    new_tick_lower: int
    new_tick_upper: int
    amount_usd: Any
    max_slippage_bp: Any
    deadline_unix_s: int
    now_unix_s: int
    uncollected_fees_usd: Any
    expected_fee_usd: Any
    expected_lvr_usd: Any
    gas_usd: Any
    hedge_verified: bool
    hedge_ref: str
    residual_delta_frac: Any
    intent_key: str
    txs: Tuple[EvmTx, ...]        # (decreaseLiquidity, collect, mint)
    window: BundleWindow
    expected_amounts_out: Any = None   # (token0, token1) base units decreaseLiquidity is expected to free; binds its amount mins


@dataclass(frozen=True)
class DefiReceipt:
    status: str
    reasons: Tuple[str, ...] = ()
    warnings: Tuple[str, ...] = ()
    decision: Optional[defi.RailDecision] = None
    transport_result: Mapping[str, Any] = field(default_factory=dict)
    bundle_id: Optional[str] = None
    triggered_by: Tuple[str, ...] = ()


def _int(v: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise ExecutorInputError(f"{name.upper()}_INVALID")
    return v


def _intent_key_ok(key: Any) -> bool:
    try:
        defi.check_ref(key, "intent_key")
        return True
    except defi.FieldError:
        return False


def calldata_problem(data: str) -> Optional[str]:
    """INFINITE_APPROVAL_BLOCKED for approve / increaseAllowance of MAX_UINT256 (or any amount >= 2**255); APPROVE_CALLDATA_MALFORMED
    when such a call is too short to read; None otherwise."""
    sel = data[:10].lower()
    if sel not in (SEL_APPROVE, SEL_INCREASE_ALLOWANCE):
        return None
    if len(data) < 138:
        return "APPROVE_CALLDATA_MALFORMED"
    amount = int(data[74:138], 16)
    return "INFINITE_APPROVAL_BLOCKED" if amount >= INFINITE_APPROVAL_FLOOR else None


def abi_words(data: str, n: int) -> Optional[List[int]]:
    """The n 32-byte words of a call whose only argument is a static tuple of n fields; None unless the calldata is exactly
    selector + n words (no trailing bytes)."""
    body = data[10:] if isinstance(data, str) else ""
    if len(body) != 64 * n:
        return None
    try:
        return [int(body[64 * i:64 * (i + 1)], 16) for i in range(n)]
    except ValueError:
        return None


def abi_address(word: int) -> Optional[str]:
    return None if word >> 160 else f"0x{word:040x}"


def abi_int24(word: int) -> Optional[int]:
    """A sign-extended int24 word (two's complement over 256 bits); None when it is not one."""
    v = word - 2 ** 256 if word >= 2 ** 255 else word
    return v if -2 ** 23 <= v < 2 ** 23 and (v if v >= 0 else v + 2 ** 256) == word else None


def min_within_slippage(amount_min: int, expected: int, slippage_bp: Decimal) -> bool:
    """expected x (1 - slippage_bp / 10000) <= amount_min <= expected, in exact integers (a zero expectation needs a zero min)."""
    s = Fraction(slippage_bp)
    return 0 <= amount_min <= expected and amount_min * 10_000 * s.denominator >= expected * (10_000 * s.denominator - s.numerator)


def _tx_slots(txs: Sequence[EvmTx]) -> Tuple[Tuple[int, str, str], ...]:
    """(nonce, to, selector) per tx, sorted by nonce: what an expired deleverage attempt pins, so a retry can neither move to new
    nonces nor swap which call sits at which nonce (leaked raw txs of two attempts must never combine into a different bundle)."""
    return tuple(sorted((t.nonce, str(t.to).lower(), str(t.data)[:10].lower()) for t in txs))


def _slots_from_journal(v: Any) -> Optional[Tuple[Tuple[int, str, str], ...]]:
    """The journalled slots as a comparable tuple; None when absent or malformed (the caller then answers lookup first)."""
    if not isinstance(v, (list, tuple)) or not v:
        return None
    out = []
    for s in v:
        if not (isinstance(s, (list, tuple)) and len(s) == 3 and type(s[0]) is int and s[0] >= 0
                and isinstance(s[1], str) and isinstance(s[2], str)):
            return None
        out.append((s[0], s[1], s[2]))
    return tuple(sorted(out))


def _attempt_key(base: str, n: int) -> str:
    """Attempt n of a deterministic intent key: the key itself for attempt 0, key + ".r<n>" after (hashed when that is too long)."""
    if n == 0:
        return base
    key = f"{base}.r{n}"
    return key if _intent_key_ok(key) else f"r{n}.{hashlib.sha256(base.encode('utf-8', 'surrogatepass')).hexdigest()[:48]}"


class _RelayBridge:
    """The DefiYieldClmmRail transport: rail intent -> sign -> bundle -> eth_call simulation -> relay simulate -> relay send."""

    name = "stage7_relay_bridge"

    def __init__(self, executor: "DefiClmmYieldLiveExecutor") -> None:
        self._x = executor

    def submit(self, intent: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._x._broadcast(intent)


class DefiClmmYieldLiveExecutor:
    """Stage 7. On-chain yield / lending / CLMM execution through DefiYieldClmmRail and EvmPrivateRelayTransport (module docstring).

    tx_signer: callable(EvmTx) -> {"raw_tx": "0x02...", "tx_hash": "0x" + 64 hex} (the key lives in the signer, never here).
    eth_call_simulator: callable(request) -> {"ok": True, "bundle_id": <the bundle's id>, "tx_hashes": [...], "error": None}.
    signer_address: the account the signer signs for (default tx_signer.address, else the relay's sender_address); CLMM collect /
    mint recipients must be exactly this address.
    debt_reader: optional callable(kind "aave" | "morpho", pool, Morpho market id hex ("" for Aave), signer address) -> the open
    debt as an int (Aave getUserAccountData totalDebtBase, Morpho position borrowShares), read through OUR OWN RPC (the same host as
    the relay's health_reader); without it a reduction that withdraws lending collateral is never signed (I10).

    I10 (R-209) a reduction is bound to its ACTION before anything is signed (the path arming and HALT never hold must never carry
    new risk): every selector is in REDUCTION_CALL_POLICY[action] (REPAY: approve + repay; WITHDRAW, after repay: withdraw /
    withdrawCollateral / LP exit; DELEVERAGE: all of these; WITHDRAW / DELEVERAGE may also use the relay's owner (to, selector)
    reduction_allowlist), never a borrow / supply / mint (NEVER_A_REDUCTION); the bundle passes the relay's own call policy
    (relay.reduction_problem: targets, onBehalfOf / recipient == signer, approval < 2**128 to a pool the bundle then calls); and a
    lending collateral withdrawal needs debt_reader to read exactly 0 debt on every position it withdraws from. Else
    TX_NOT_A_REDUCTION, never signed: a REPAY that borrows, a full withdrawal with debt open, an unprovable withdrawal. A signer
    exposing a call_policy must not allow_any_call and must list its allowed_calls (refused at construction).
    chain_probe: optional callable({"chain_id", "address", "tx_hashes"}) -> {"chain_id": echoed, "address": echoed,
    "head_block": int, "read_block": int (the block nonce and receipts were read at; must equal head_block), "head_timestamp": int,
    "nonce": the signer's on-chain nonce at read_block (int), "receipts": {tx_hash: bool}}; read-only chain state the deleverage
    watchdog uses to retire a broadcast bundle that expired without inclusion (module docstring)."""

    def __init__(self, rail: defi.DefiYieldClmmRail, relay: Any, *, tx_signer: Callable[[EvmTx], Any],
                 eth_call_simulator: Callable[[Mapping[str, Any]], Any], env: Optional[Mapping[str, str]] = None,
                 clock_ms: Optional[Callable[[], int]] = None, emergency_hf_floor: Any = DEFAULT_EMERGENCY_HF_FLOOR,
                 max_hf_telemetry_age_ms: int = 30_000, max_fee_per_gas_wei: int = DEFAULT_MAX_FEE_PER_GAS_WEI,
                 max_slippage_bp: Any = defi.MAX_SLIPPAGE_BP, signer_address: Optional[str] = None,
                 status_path: Any = None, chain_probe: Optional[Callable[[Mapping[str, Any]], Any]] = None,
                 debt_reader: Optional[Callable[[str, str, str, str], Any]] = None) -> None:
        if not isinstance(rail, defi.DefiYieldClmmRail):
            raise ExecutorConfigError("rail must be a DefiYieldClmmRail")
        chain_id = getattr(relay, "chain_id", None)
        if type(chain_id) is not int or chain_id not in MAINNET_CHAIN_IDS:
            raise ExecutorConfigError("relay chain is not an allowlisted mainnet (MAINNET ONLY)")
        for name in ("build_bundle", "simulate", "send", "cancel", "halt"):
            if not callable(getattr(relay, name, None)):
                raise ExecutorConfigError(f"relay lacks {name}()")
        if not callable(tx_signer) or not callable(eth_call_simulator):
            raise ExecutorConfigError("tx_signer and eth_call_simulator must be callable")
        if chain_probe is not None and not callable(chain_probe):
            raise ExecutorConfigError("chain_probe must be callable or None")
        if debt_reader is not None and not callable(debt_reader):
            raise ExecutorConfigError("debt_reader must be callable or None")
        policy = getattr(tx_signer, "call_policy", None)
        if policy is not None and (getattr(policy, "allow_any_call", True) is not False or not getattr(policy, "allowed_calls", None)):
            raise ExecutorConfigError("tx_signer call_policy must not allow_any_call and must list allowed_calls (I10)")
        self._chain_probe = chain_probe
        self._debt_reader = debt_reader
        self._bridge = _RelayBridge(self)
        if not isinstance(rail.transport, defi.DisarmedNoopTransport):
            raise ExecutorConfigError("the rail already sends through another transport")
        self.rail = rail
        self.relay = relay
        self.chain_id = chain_id
        self._signer = tx_signer
        self._simulator = eth_call_simulator
        self._env = env
        self._clock_ms = clock_ms if clock_ms is not None else (lambda: time.time_ns() // 1_000_000)
        self.emergency_hf_floor = num(emergency_hf_floor, "emergency_hf_floor")
        if not _ONE < self.emergency_hf_floor <= defi.MIN_POST_HF:
            raise ExecutorConfigError("emergency_hf_floor must be above 1 and at most the rail's MIN_POST_HF")
        if type(max_hf_telemetry_age_ms) is not int or max_hf_telemetry_age_ms <= 0:
            raise ExecutorConfigError("max_hf_telemetry_age_ms must be a positive integer")
        self.max_hf_telemetry_age_ms = max_hf_telemetry_age_ms
        self.max_fee_per_gas_wei = _int(max_fee_per_gas_wei, "max_fee_per_gas_wei", 1, MAX_UINT256)
        self.max_slippage_bp = num(max_slippage_bp, "max_slippage_bp")
        if not _ZERO <= self.max_slippage_bp <= defi.MAX_SLIPPAGE_BP:
            raise ExecutorConfigError("max_slippage_bp must be within the rail's ceiling")
        if signer_address is not None and not (isinstance(signer_address, str) and _ADDR_RE.fullmatch(signer_address)):
            raise ExecutorConfigError("signer_address must be a 0x address")
        owner = signer_address if signer_address is not None else getattr(tx_signer, "address", None)
        owner = owner if owner is not None else getattr(relay, "sender_address", None)
        self.signer_address: Optional[str] = (owner.lower() if isinstance(owner, str) and _ADDR_RE.fullmatch(owner)
                                              and int(owner, 16) != 0 else None)
        self._reduction_self_check(rail, relay)
        rail.transport = self._bridge                             # bound only once every boot check passed
        self.canary_session = CanarySession()
        self._lock = threading.RLock()
        self._jobs: Dict[str, Tuple[Tuple[EvmTx, ...], BundleWindow, str]] = {}
        self._halted = False
        _attach_status(self, "DEFI_YIELD_ACTIVE_CLMM_LP", status_path)

    def _reduction_self_check(self, rail: defi.DefiYieldClmmRail, relay: Any) -> None:
        """Boot check (I7): the HF watchdog halts the relay before it deleverages, so the relay must PROVE the deleverage from its
        bytes (relay I9). Every pinned contract is sampled with the deleverage calls OF ITS PROTOCOL (EVM_REDUCTION_FAMILY: Aave v3 /
        HyperLend repay + withdraw, Morpho Blue repay + withdrawCollateral, the CLMM NPM decreaseLiquidity + collect); a pinned
        protocol without a built-in shape (pendle, hlp_vault) is provable only through the owner's (contract, selector)
        reduction_allowlist on the relay, else NO_PROVEN_REDUCTION_SHAPE. With no lending pin the relay's pools are sampled with
        EVERY lending shape (their protocol is unknown). Every sample must pass relay.reduction_problem; a gap fails here, never
        during an emergency."""
        problem = getattr(relay, "reduction_problem", None)
        if not callable(problem):
            raise ExecutorConfigError("relay cannot prove a reduction from the bytes (I9): an HF deleverage would be refused")
        me = self.signer_address
        if me is None or str(getattr(relay, "sender_address", "")).lower() != me:
            raise ExecutorConfigError("signer_address must equal the relay sender_address: other legs are never a proven reduction")
        pinned = getattr(rail, "_allow", {}) or {}
        targets = getattr(relay, "reduction_targets", None) or {}
        owner = {(str(to).lower(), str(sel).lower()) for to, sel in (getattr(relay, "reduction_allowlist", None) or ())}
        word = lambda v: format(v, "064x")                                            # noqa: E731
        addr = lambda a: word(int(a, 16))                                             # noqa: E731
        token = min(targets.get("tokens", ()) or ("0x" + "00" * 19 + "01",))
        market = addr(token) + addr(token) + addr("0x" + "0d" * 20) + addr("0x" + "0e" * 20) + word(86 * 10 ** 16)

        def shapes(family: str, c: str) -> List[List[Tuple[str, int, str]]]:
            if family == "aave":
                return [[(token, 0, SEL_APPROVE + addr(c) + word(1)),
                         (c, 0, SEL_AAVE_REPAY + addr(token) + word(1) + word(2) + addr(me))],                # repay(.., onBehalfOf=me)
                        [(c, 0, SEL_AAVE_WITHDRAW + addr(token) + word(1) + addr(me))]]                     # withdraw(.., to=me)
            if family == "morpho":
                return [[(token, 0, SEL_APPROVE + addr(c) + word(1)),                           # repay(market, assets, 0, me, "")
                         (c, 0, SEL_MORPHO_REPAY + market + word(1) + word(0) + addr(me) + word(9 * 32) + word(0))],
                        [(c, 0, SEL_MORPHO_WITHDRAW_COLLATERAL + market + word(1) + addr(me) + addr(me))]]  # (.., onBehalf=me, to=me)
            return [[(c, 0, SEL_DECREASE_LIQUIDITY + word(1) + word(1) + word(0) + word(0) + word(2 ** 32)),
                     (c, 0, SEL_COLLECT + word(1) + addr(me) + word(MAX_UINT128) + word(MAX_UINT128))]]

        samples: List[Tuple[str, List[Tuple[str, int, str]]]] = []
        lending = False
        for proto in sorted(EVM_PROTOCOLS):
            for c in sorted({str(a).lower() for a in pinned.get(proto, ())}):
                family = "npm" if proto in EVM_CLMM_PROTOCOLS else EVM_REDUCTION_FAMILY.get(proto)
                if family is None:
                    sels = sorted(sel for to, sel in owner if to == c)
                    if not sels:
                        raise ExecutorConfigError(f"NO_PROVEN_REDUCTION_SHAPE: {proto} has no built-in reduction shape and the relay's "
                                                  f"reduction_allowlist proves none for {c}: a position there could never be reduced")
                    samples += [(c, [(c, 0, sel + word(0))]) for sel in sels]
                    continue
                lending = lending or family != "npm"
                samples += [(c, calls) for calls in shapes(family, c)]
        if not lending:
            for pool in sorted({str(a).lower() for a in targets.get("pools", ())}):      # protocol unknown: every lending shape
                samples += [(pool, calls) for fam in ("aave", "morpho") for calls in shapes(fam, pool)]
        if not any(p in EVM_CLMM_PROTOCOLS and pinned.get(p) for p in EVM_PROTOCOLS):
            for npm in sorted({str(a).lower() for a in targets.get("position_managers", ())}):
                samples += [(npm, calls) for calls in shapes("npm", npm)]
        if not samples:
            raise ExecutorConfigError("no pool / position manager configured: the relay could never prove a deleverage")
        for contract, calls in samples:
            try:
                why = problem(calls)
            except Exception as e:
                why = f"RAISED:{type(e).__name__}"
            if why is not None:
                raise ExecutorConfigError(f"relay cannot prove the deleverage for {contract}: {str(why)[:80]}")

    # -- state
    def armed(self) -> bool:
        return arm_flag(self._env, STAGE7_ARM_ENV)

    def halted(self) -> bool:
        return self._halted or self.rail.halted()[0]

    @_published
    def halt(self, reason: str = "operator") -> DefiReceipt:
        """Latch HALT on the executor, the rail (journalled rail-wide HALT) and the relay. Never blocked."""
        with self._lock:
            self._halted = True
            try:
                self.relay.halt(reason)
            except Exception:
                pass
            d = self.rail.execute({"action": "HALT", "intent_key": derived_tag("halt", f"{reason}.{self._clock_ms()}")})
            return DefiReceipt("HALTED", (), d.warnings, d, d.transport_result)

    # -- checks
    def tx_problems(self, txs: Sequence[EvmTx], *, opening: bool) -> List[str]:
        """Malformed, non-mainnet or forbidden transactions. These stop reductions too: they are never signed."""
        if isinstance(txs, (str, bytes)) or not isinstance(txs, (list, tuple)) or not txs:
            return ["TX_PLAN_MISSING"]
        out: List[str] = []
        for tx in txs:
            if not isinstance(tx, EvmTx):
                out.append("TX_INVALID")
                continue
            try:
                cid = _int(tx.chain_id, "chain_id", 1, 2 ** 63)
                if cid not in MAINNET_CHAIN_IDS:
                    out.append("NON_MAINNET_CHAIN_ID")
                elif cid != self.chain_id:
                    out.append("CHAIN_ID_NOT_RELAY_CHAIN")
                if not (isinstance(tx.to, str) and _ADDR_RE.fullmatch(tx.to)) or int(tx.to, 16) == 0:
                    out.append("TX_TO_INVALID")
                if not (isinstance(tx.data, str) and _HEX_DATA_RE.fullmatch(tx.data)):
                    out.append("TX_DATA_INVALID")
                else:
                    bad = calldata_problem(tx.data)
                    if bad:
                        out.append(bad)
                _int(tx.value_wei, "value_wei", 0, MAX_UINT256)
                _int(tx.nonce, "nonce", 0, 2 ** 63)
                _int(tx.gas_limit, "gas_limit", MIN_GAS_LIMIT, MAX_GAS_LIMIT)
                fee = _int(tx.max_fee_per_gas_wei, "max_fee_per_gas_wei", 1, MAX_UINT256)
                tip = _int(tx.max_priority_fee_per_gas_wei, "max_priority_fee_per_gas_wei", 0, MAX_UINT256)
                if tip > fee:
                    out.append("PRIORITY_FEE_ABOVE_MAX_FEE")
                if opening and fee > self.max_fee_per_gas_wei:
                    out.append("MAX_FEE_PER_GAS_ABOVE_CAP")
            except ExecutorInputError as e:
                out.append(e.code)
        if len({tx.nonce for tx in txs if isinstance(tx, EvmTx)}) != len(txs):
            out.append("DUPLICATE_NONCE")
        return list(dict.fromkeys(out))

    def reduction_call_reasons(self, action: str, txs: Sequence[EvmTx]) -> List[str]:
        """I10 (R-209), for well-formed txs: [] when the bundle IS the named reduction, else [TX_NOT_A_REDUCTION:<why>]."""
        allowed = REDUCTION_CALL_POLICY.get(action, frozenset())
        extras = frozenset(getattr(self.relay, "reduction_allowlist", None) or ()) if action != "REPAY" else frozenset()
        calls = [(t.to.lower(), t.value_wei, t.data.lower()) for t in txs]
        for i, (to, _, data) in enumerate(calls):
            if data[:10] in NEVER_A_REDUCTION or (data[:10] not in allowed and (to, data[:10]) not in extras):
                return [f"TX_NOT_A_REDUCTION:{action}:{i}:{data[:10]}"]
        try:
            why = self.relay.reduction_problem(calls)             # the relay's own call policy: targets, recipients, approvals
        except Exception as e:
            why = f"RAISED:{type(e).__name__}"
        if why is None and any(d[:10] in COLLATERAL_WITHDRAW_SELECTORS for _, _, d in calls):
            why = self._debt_open(calls)
        return [] if why is None else [f"TX_NOT_A_REDUCTION:{str(why)[:80]}"]

    def _debt_open(self, calls: Sequence[Tuple[str, int, str]]) -> Optional[str]:
        """None only when debt_reader reads exactly int 0 debt on every position the bundle withdraws collateral from (the relay's
        own N-006 reads); a withdrawal is never proven safe by the caller's word, the relay's reply or a missing reader."""
        if self._debt_reader is None:
            return "WITHDRAW_DEBT_UNPROVEN:NO_DEBT_READER"
        me = self.signer_address
        reads = evm_reduction_health_reads([(to, v, bytes.fromhex(d[2:])) for to, v, d in calls], str(me),
                                           getattr(self.relay, "reduction_targets", None) or {})
        if not reads:
            return "WITHDRAW_DEBT_UNPROVEN:NO_POSITION_READ"
        for kind, contract, market in reads:
            try:
                debt = self._debt_reader(kind, contract, market, me)
            except Exception:
                return "WITHDRAW_DEBT_UNPROVEN:READ_FAILED"
            if type(debt) is not int or debt < 0:
                return "WITHDRAW_DEBT_UNPROVEN:READ_MALFORMED"
            if debt:
                return "WITHDRAW_WITH_DEBT_OPEN"                  # REPAY first, withdraw after the debt is gone
        return None

    def _window_ok(self, window: Any) -> bool:
        return isinstance(window, BundleWindow) and all(type(v) is int for v in (window.target_block, window.min_timestamp,
                                                                                  window.max_timestamp))

    # -- execution
    @_published
    def execute_open(self, req: Mapping[str, Any], txs: Sequence[EvmTx], window: BundleWindow) -> DefiReceipt:
        """An opening (SUPPLY, BORROW, DEPOSIT, LOOP, ROTATE_COLLATERAL, BUY_PT / BUY_YT, ADD_LIQUIDITY, REBALANCE_RANGE)."""
        with self._lock:
            reasons: List[str] = []
            if not self.armed():
                reasons.append(f"EXECUTOR_DISARMED:{STAGE7_ARM_ENV}!=1")
            if self.halted():
                reasons.append("HALTED")
            action = str(req.get("action", "")).strip().upper() if isinstance(req, Mapping) else ""
            protocol = str(req.get("protocol", "")).strip().lower() if isinstance(req, Mapping) else ""
            if action not in defi.OPEN_ACTIONS:
                reasons.append("NOT_AN_OPENING")
            if protocol not in EVM_PROTOCOLS:
                reasons.append("PROTOCOL_NOT_EVM")
            if not _intent_key_ok(req.get("intent_key") if isinstance(req, Mapping) else None):
                reasons.append("INTENT_KEY_INVALID")
            if not self._window_ok(window):
                reasons.append("BUNDLE_WINDOW_INVALID")
            reasons += self.tx_problems(txs, opening=True)
            worst = self._canary_worst_usd(req, txs) if isinstance(req, Mapping) and isinstance(txs, (list, tuple)) else None
            if canary_mode(self._env):
                if isinstance(txs, (list, tuple)) and any(getattr(t, "value_wei", 0) != 0 for t in txs):
                    reasons.append("CANARY_NATIVE_VALUE_UNPRICED")   # native value has no USD price here
                reasons += canary_reasons(self._env, worst)
                reasons += self.canary_session.refusals(self._env, worst)          # I10
            if reasons:
                return DefiReceipt("REFUSED", tuple(dict.fromkeys(reasons)))
            return self._run(dict(req), tuple(txs), window, opening=True, canary_usd=worst)

    def _canary_worst_usd(self, req: Mapping[str, Any], txs: Sequence[Any]) -> Optional[Decimal]:
        """I8: amount_usd x (1 + max_slippage_bp, else this executor's ceiling); None when it cannot be computed or any native value
        rides along (it has no USD price here)."""
        if any(getattr(t, "value_wei", 0) != 0 for t in txs):
            return None
        try:
            slip = num(req.get("max_slippage_bp", self.max_slippage_bp), "max_slippage_bp")
            return mul(num(req.get("amount_usd"), "amount_usd"), add(_ONE, div(slip, Decimal(10_000))))
        except ExecutorInputError:
            return None

    @_published
    def execute_reduction(self, req: Mapping[str, Any], txs: Sequence[EvmTx], window: BundleWindow) -> DefiReceipt:
        """REPAY / WITHDRAW / DELEVERAGE: never held by arming, HALT or telemetry; only malformed or forbidden transactions stop it."""
        with self._lock:
            action = str(req.get("action", "")).strip().upper() if isinstance(req, Mapping) else ""
            reasons = [] if action in DELEVERAGE_ACTIONS else ["NOT_A_REDUCTION"]
            if not _intent_key_ok(req.get("intent_key") if isinstance(req, Mapping) else None):
                reasons.append("INTENT_KEY_INVALID")              # a deterministic cloid needs the caller's key
            if not self._window_ok(window):
                reasons.append("BUNDLE_WINDOW_INVALID")
            reasons += self.tx_problems(txs, opening=False)
            if not reasons:
                reasons += self.reduction_call_reasons(action, txs)
            if reasons:
                return DefiReceipt("REFUSED", tuple(reasons))
            return self._run(dict(req), tuple(txs), window, opening=False)

    def _run(self, req: Dict[str, Any], txs: Tuple[EvmTx, ...], window: BundleWindow, *, opening: bool,
             triggered_by: Tuple[str, ...] = (), canary_usd: Optional[Decimal] = None) -> DefiReceipt:
        d = self.rail.evaluate(req)
        if not d.allowed:
            d = self.rail.execute(req)                            # journals the refusal
            return DefiReceipt("REFUSED", d.reasons, d.warnings, d, triggered_by=triggered_by)
        if opening:
            self.canary_session.count(canary_usd)                 # I10: counted before the bundle is signed or sent
        cloid = d.cloid                                           # deterministic: the caller's intent_key (checked above)
        self._jobs[cloid] = (txs, window, "OPEN" if opening else "REDUCE")
        try:
            d = self.rail.execute(req)
        finally:
            self._jobs.pop(cloid, None)
        tr = dict(d.transport_result or {})
        status = d.verdict if not d.handed_to_transport else str(tr.get("status", "UNKNOWN"))
        return DefiReceipt(status, d.reasons, tuple(d.warnings) + tuple(tr.get("warnings") or ()), d, tr, tr.get("bundle_id"),
                           triggered_by)

    def _broadcast(self, intent: Mapping[str, Any]) -> Mapping[str, Any]:
        """Called by the rail (under the executor's lock) after its gates and write-ahead journal: the send pipeline."""
        kind = intent.get("kind")
        if kind in ("HALT", "FLATTEN"):
            return {"status": "LATCHED", "broadcast": False}
        job = self._jobs.get(str(intent.get("cloid")))
        if job is None:
            return {"status": "NO_TX_PLAN", "broadcast": False}
        txs, window, mode = job
        reducing = mode == "REDUCE"
        # journalled with every result: a retry must target a later block, and an expired broadcast is judged (and its retry pinned)
        # by these nonces, hashes and window
        meta: Dict[str, Any] = {"target_block": window.target_block, "max_timestamp": window.max_timestamp,
                                "nonces": [tx.nonce for tx in txs], "slots": [list(s) for s in _tx_slots(txs)]}
        warnings: List[str] = []
        signed: List[str] = []
        hashes: List[str] = []
        for tx in txs:
            try:
                out = self._signer(tx)
                raw, h = out.get("raw_tx"), out.get("tx_hash")
                raw = validate_evm_raw_tx(raw)
            except Exception as e:
                return {"status": "SIGNER_FAILED", "broadcast": False, "error": type(e).__name__, **meta}
            if not raw.startswith("0x02") or not (isinstance(h, str) and _TX_HASH_RE.fullmatch(h)):
                return {"status": "SIGNED_TX_INVALID", "broadcast": False, **meta}
            signed.append(raw)
            hashes.append(h.lower())
        if len(set(hashes)) != len(hashes):
            return {"status": "SIGNED_TX_INVALID", "broadcast": False, **meta}
        meta["tx_hashes"] = hashes
        try:
            bundle = self.relay.build_bundle(signed, target_block=window.target_block, min_timestamp=window.min_timestamp,
                                             max_timestamp=window.max_timestamp)
        except RelayBlocked as e:
            return {"status": "BUNDLE_INVALID", "broadcast": False, "code": e.code, **meta}
        bid = bundle.bundle_id
        sim_ok, sim_why = self._eth_call(bid, signed, hashes, window)
        if not sim_ok:
            if not reducing:                                      # I5: an opening is never broadcast without a passing simulation
                try:
                    self.relay.cancel(bid, "SIMULATION_REFUSED")
                except Exception:
                    pass
                return {"status": "SIMULATION_REFUSED", "broadcast": False, "bundle_id": bid, "code": sim_why, **meta}
            warnings.append(f"ETH_CALL_{sim_why}:REDUCTION_NOT_BLOCKED")
        rs = self.relay.simulate(bid, risk_reducing=reducing)
        if rs.status != STATE_SIMULATED_OK:
            # a bundle the relay already holds as sending / sent is not "not broadcast", whatever this call did
            on_wire = rs.code in (f"STATE_{STATE_SENDING}", f"STATE_{STATE_SENT}", f"STATE_{STATE_SEND_UNCONFIRMED}")
            return {"status": "RELAY_SIMULATION_FAILED", "broadcast": "UNKNOWN" if on_wire else False, "bundle_id": bid,
                    "code": rs.code, "warnings": warnings, **meta}
        sent = self.relay.send(bid, risk_reducing=reducing)
        if sent.status == STATE_SENT:
            broadcast: Any = True
        elif sent.status == STATE_SEND_FAILED or (sent.status == "BLOCKED" and sent.code != "DUPLICATE_SEND_REFUSED") \
                or (sent.status == "CANCELLED" and sent.code == "CANCELLED_BEFORE_WIRE"):
            broadcast = False                                     # refused before the wire, or explicitly rejected by the relay
        else:
            broadcast = "UNKNOWN"                                 # unconfirmed, a duplicate of a sent bundle, or anything unread
        return {"status": sent.status, "broadcast": broadcast, "bundle_id": bid, "code": sent.code, "warnings": warnings, **meta}

    def _eth_call(self, bundle_id: str, raw: List[str], hashes: List[str], window: BundleWindow) -> Tuple[bool, str]:
        req = {"chain_id": self.chain_id, "bundle_id": bundle_id, "raw_txs": list(raw), "tx_hashes": list(hashes),
               "target_block": window.target_block}
        try:
            ans = self._simulator(req)
        except Exception as e:
            return False, f"SIMULATOR_RAISED_{type(e).__name__}"
        if not isinstance(ans, Mapping) or ans.get("ok") is not True:
            return False, "SIMULATION_NOT_OK"
        if ans.get("error") is not None or ans.get("revert") is not None:
            return False, "SIMULATION_REVERTED"
        if ans.get("bundle_id") != bundle_id:
            return False, "SIMULATION_BUNDLE_ID_MISMATCH"
        got = ans.get("tx_hashes")
        if not isinstance(got, (list, tuple)) or [str(h).lower() for h in got] != hashes:
            return False, "SIMULATION_TX_HASH_MISMATCH"
        return True, "OK"

    # -- health-factor watchdog
    def hf_triggers(self, t: HealthTelemetry) -> List[str]:
        """Why the watchdog fires: HF under the emergency floor, liquidation proximity, or telemetry that is missing, stale, from the
        future or unreadable (fail toward reduction)."""
        if not isinstance(t, HealthTelemetry):
            return ["HF_TELEMETRY_INVALID"]
        out: List[str] = []
        if t.liquidation_proximity is True:
            out.append("LIQUIDATION_PROXIMITY")
        if type(t.recv_ms) is not int:
            out.append("HF_TELEMETRY_TIME_MISSING")
        else:
            age = self._clock_ms() - t.recv_ms
            if age > self.max_hf_telemetry_age_ms:
                out.append("HF_TELEMETRY_STALE")
            elif age < -CLOCK_SLACK_MS:
                out.append("HF_TELEMETRY_CLOCK")
        try:
            hf = num(t.health_factor, "health_factor")
            if hf < self.emergency_hf_floor:
                out.append("HF_BELOW_EMERGENCY_FLOOR")
        except ExecutorInputError:
            out.append("HF_TELEMETRY_INVALID")
        return out

    @_published
    def check_and_deleverage(self, telemetry: HealthTelemetry, plan: DeleveragePlan) -> DefiReceipt:
        """The emergency watchdog. When it fires: latch HALT on the rail (no new risk) and dispatch plan.action (REPAY / WITHDRAW /
        DELEVERAGE) through the rail as a risk reduction: NEVER blocked by APEX_DEFI_YIELD_LIVE_ARMED=0 or by HALT."""
        with self._lock:
            why = self.hf_triggers(telemetry)
            if not why:
                return DefiReceipt("NO_ACTION", ("HF_HEALTHY",))
            self.halt("HF_EMERGENCY")                             # no new risk; HALT never holds the reduction below
            if not isinstance(plan, DeleveragePlan) or plan.action not in DELEVERAGE_ACTIONS:
                return DefiReceipt("DELEVERAGE_PLAN_INVALID", ("PLAN_INVALID",), triggered_by=tuple(why))
            if not self._window_ok(plan.window):
                return DefiReceipt("DELEVERAGE_PLAN_INVALID", ("BUNDLE_WINDOW_INVALID",), triggered_by=tuple(why))
            problems = self.tx_problems(plan.txs, opening=False)
            if problems:
                return DefiReceipt("DELEVERAGE_PLAN_INVALID", tuple(problems), triggered_by=tuple(why))
            if not _intent_key_ok(plan.intent_key):
                # Every attempt of one deleverage must share the caller's key: that is what finds an earlier broadcast attempt and pins
                # its nonces. A key derived per target block (or per telemetry tick) would make each retry look new, and two bundles
                # at different nonces could both land.
                return DefiReceipt("DELEVERAGE_INTENT_KEY_REQUIRED", ("INTENT_KEY_INVALID",), triggered_by=tuple(why))
            base = plan.intent_key
            req: Dict[str, Any] = {"action": plan.action, "protocol": telemetry.protocol, "contract": telemetry.contract,
                                   "amount_usd": plan.amount_usd}
            if plan.max_slippage_bp is not None:
                req["max_slippage_bp"] = plan.max_slippage_bp
            if plan.deadline_s is not None:
                req["deadline_s"] = plan.deadline_s
            key, dead_block, pinned = self._deleverage_attempt(req, base)
            if key is None:
                return DefiReceipt("DELEVERAGE_ATTEMPTS_EXHAUSTED", (f"ATTEMPTS:{MAX_DELEVERAGE_ATTEMPTS}", "RECONCILE_REQUIRED"),
                                   triggered_by=tuple(why))
            if dead_block is not None and plan.window.target_block <= dead_block:
                # the same txs at the same block and timestamps are the same bundle id, which the relay may hold as failed
                return DefiReceipt("DELEVERAGE_RETRY_NEEDS_NEW_TARGET_BLOCK",
                                   (f"PRIOR_ATTEMPT_NOT_BROADCAST:target_block={dead_block}",), triggered_by=tuple(why))
            if pinned is not None and _tx_slots(plan.txs) != pinned:
                # a broadcast attempt expired: only its exact (nonce, to, selector) slots may be retried, so the attempts stay
                # mutually exclusive on chain
                return DefiReceipt("DELEVERAGE_RETRY_NONCE_MISMATCH",
                                   (f"EXPIRED_ATTEMPT_NONCES:{','.join(str(s[0]) for s in pinned)}",), triggered_by=tuple(why))
            bound = self.reduction_call_reasons(plan.action, plan.txs)     # I10: never signed unless the bytes ARE plan.action
            if bound:
                return DefiReceipt("DELEVERAGE_PLAN_INVALID", tuple(bound), triggered_by=tuple(why))
            req["intent_key"] = key
            return self._run(req, tuple(plan.txs), plan.window, opening=False, triggered_by=tuple(why))

    def _deleverage_attempt(self, req: Mapping[str, Any], base: str) -> Tuple[Optional[str], Optional[int], Optional[tuple]]:
        """(the intent key this deleverage uses, the highest target block an earlier attempt of the same key built WITHOUT
        broadcasting or saw expire, the (nonce, to, selector) slots a retry must reuse). Read from the rail's durable journal, so it
        survives a crash: attempt n is skipped only when every RESULT it journalled says broadcast is False (failed before the wire:
        relay simulation network error, signer error, gas-floor block) or its one possibly-broadcast RESULT is matched by an
        EXPIRED_NOT_INCLUDED RESULT. An attempt with an INTENT and no RESULT (crash mid-send) may have been broadcast: its key is
        reused, and the rail answers DUPLICATE_LOOKUP_REQUIRED (lookup first, never a blind resend); so does one with more than one
        possibly-broadcast RESULT, and one whose possibly-broadcast RESULT _expire_if_not_included cannot prove dead. (None, block,
        slots) when every attempt is used up."""
        dead_block: Optional[int] = None
        pinned: Optional[tuple] = None
        for n in range(MAX_DELEVERAGE_ATTEMPTS):
            key = _attempt_key(base, n)
            try:
                cloid = self.rail.evaluate(dict(req, intent_key=key)).cloid
                rows = self.rail.journal.lookup(cloid) if cloid else []
            except Exception:
                return key, dead_block, pinned                    # unreadable: the rail's own lookup-first decides
            intents = [r for r in rows if r.get("kind") == "INTENT"]
            if not intents:
                return key, dead_block, pinned                    # never journalled: a genuinely new attempt
            results = [r.get("payload") for r in rows if r.get("kind") == "RESULT"]
            if len(results) < len(intents):
                return key, None, None                            # crashed mid-send: may be on chain, lookup first
            expired = [p for p in results if isinstance(p, Mapping) and p.get("status") == EXPIRED_NOT_INCLUDED
                       and p.get("broadcast") is False]
            live = [p for p in results if not (isinstance(p, Mapping) and p.get("broadcast") is False)]
            if len(live) > 1 or len(expired) > 1:
                return key, None, None                            # several possibly-broadcast bundles: lookup first, never guess
            if live:
                if not expired:
                    gone = self._expire_if_not_included(cloid, live[0])
                    if gone is None:
                        return key, None, None                    # may be on chain: lookup first
                    expired, results = [gone], results + [gone]
                elif not (isinstance(live[0], Mapping) and expired[0].get("tx_hashes") == live[0].get("tx_hashes")):
                    return key, None, None                        # the expiry does not cover this broadcast: lookup first
            for p in expired:
                slots = _slots_from_journal(p.get("slots"))
                if slots is None or (pinned is not None and slots != pinned):
                    return key, None, None                        # unpinnable or inconsistent history: lookup first, never guess
                pinned = slots
            for p in results:
                b = p.get("target_block") if isinstance(p, Mapping) else None
                if type(b) is int:
                    dead_block = b if dead_block is None else max(dead_block, b)
        return None, dead_block, pinned

    def _expire_if_not_included(self, cloid: str, last: Any) -> Optional[Dict[str, Any]]:
        """Journals and returns a RESULT EXPIRED_NOT_INCLUDED (broadcast False) for an attempt's one possibly-broadcast RESULT only when
        the probe answers for this chain id and signer, read at its head block, that head is at least EXPIRY_CONFIRMATIONS past the
        attempt's target block, the signer's on-chain nonce there (REQUIRED: receipts alone can be missing from an unsynced or
        pruned index) has not passed the attempt's lowest nonce, and every one of its tx hashes answered "no receipt". None (lookup
        first) on any doubt: no probe, no signer address, an attempt journalled without nonces / slots / hashes / window, a probe
        error, an unbound or malformed answer, or a journal write failure. Never on a timestamp alone."""
        if self._chain_probe is None or self.signer_address is None or not isinstance(last, Mapping):
            return None
        nonces, hashes, blk, max_ts = last.get("nonces"), last.get("tx_hashes"), last.get("target_block"), last.get("max_timestamp")
        slots = _slots_from_journal(last.get("slots"))
        if not (isinstance(nonces, list) and isinstance(hashes, list) and nonces and len(nonces) == len(hashes)
                and all(type(x) is int and x >= 0 for x in nonces) and type(blk) is int and type(max_ts) is int
                and slots is not None and sorted(nonces) == [s[0] for s in slots]
                and all(isinstance(h, str) and _TX_HASH_RE.fullmatch(h) for h in hashes)):
            return None
        address = str(self.signer_address).lower()
        try:
            ans = self._chain_probe({"chain_id": self.chain_id, "address": address, "tx_hashes": list(hashes)})
        except Exception:
            return None
        if not isinstance(ans, Mapping):
            return None
        head, read_at, head_ts = ans.get("head_block"), ans.get("read_block"), ans.get("head_timestamp")
        onchain_nonce, receipts = ans.get("nonce"), ans.get("receipts")
        if type(ans.get("chain_id")) is not int or ans.get("chain_id") != self.chain_id:
            return None                                           # an answer from another chain (or none named): unbound
        if not (isinstance(ans.get("address"), str) and ans["address"].lower() == address):
            return None                                           # a nonce for some other account
        if type(head) is not int or type(read_at) is not int or read_at != head:
            return None                                           # nonce / receipts not read at the head it reports
        if head < blk + EXPIRY_CONFIRMATIONS:
            return None                                           # target block still open or too shallow to trust
        if type(onchain_nonce) is not int or onchain_nonce < 0 or onchain_nonce > min(nonces):
            return None                                           # nonce unknown or consumed: maybe ours landed
        if not isinstance(receipts, Mapping) or any(receipts.get(h) is not False for h in hashes):
            return None                                           # a receipt, or a hash not answered: maybe landed
        payload = {"status": EXPIRED_NOT_INCLUDED, "broadcast": False, "target_block": blk, "max_timestamp": max_ts,
                   "nonces": list(nonces), "slots": [list(s) for s in slots], "tx_hashes": list(hashes),
                   "bundle_id": last.get("bundle_id"),
                   "evidence": {"chain_id": self.chain_id, "head_block": head, "read_block": read_at,
                                "head_timestamp": head_ts if type(head_ts) is int else None, "signer_nonce": onchain_nonce,
                                "receipts_checked": len(hashes), "confirmations": head - blk}}
        try:
            self.rail.journal.append("RESULT", cloid, payload)
        except Exception:
            return None                                           # unrecorded expiry: never retried
        return payload

    # -- CLMM out-of-range rebalance and fee harvest
    def rebalance_reasons(self, pos: ClmmPosition, plan: RebalancePlan) -> Tuple[List[str], Optional[str]]:
        """(refusal reasons, NO_ACTION reason). Enforces: EVM CLMM protocol, position out of range, the new range on the tick grid and
        around the current tick, slippage ceiling, deadline freshness, telemetry freshness, a verified perp hedge, positive net-of-gas
        EV, and the three steps decreaseLiquidity -> collect -> mint against the position manager, their calldata bound to the
        plan (rebalance_calldata_reasons). increaseLiquidity is refused: its ticks are not in its calldata, so it cannot be bound."""
        if not isinstance(pos, ClmmPosition) or not isinstance(plan, RebalancePlan):
            return ["REBALANCE_INPUT_INVALID"], None
        reasons: List[str] = []
        if pos.protocol not in EVM_CLMM_PROTOCOLS:
            reasons.append("CLMM_PROTOCOL_NOT_EVM")
        try:
            spacing = _int(pos.tick_spacing, "tick_spacing", 1, 16_384)
            lo, hi, cur = (_int(pos.tick_lower, "tick_lower", defi.UNIV3_MIN_TICK, defi.UNIV3_MAX_TICK),
                           _int(pos.tick_upper, "tick_upper", defi.UNIV3_MIN_TICK, defi.UNIV3_MAX_TICK),
                           _int(pos.current_tick, "current_tick", defi.UNIV3_MIN_TICK, defi.UNIV3_MAX_TICK))
            if lo <= cur < hi:
                return [], "IN_RANGE_NO_REBALANCE"
            nlo = _int(plan.new_tick_lower, "new_tick_lower", defi.UNIV3_MIN_TICK, defi.UNIV3_MAX_TICK)
            nhi = _int(plan.new_tick_upper, "new_tick_upper", defi.UNIV3_MIN_TICK, defi.UNIV3_MAX_TICK)
            if nlo % spacing or nhi % spacing:
                reasons.append("TICK_NOT_ON_GRID")
            if not nlo < nhi:
                reasons.append("TICK_RANGE_EMPTY")
            elif not nlo <= cur < nhi:
                reasons.append("NEW_RANGE_EXCLUDES_PRICE")
            slip = num(plan.max_slippage_bp, "max_slippage_bp")
            if not _ZERO <= slip <= self.max_slippage_bp:
                reasons.append("SLIPPAGE_ABOVE_CEILING")
            left = _int(plan.deadline_unix_s, "deadline_unix_s", 0, 2 ** 40) - _int(plan.now_unix_s, "now_unix_s", 0, 2 ** 40)
            pc_s = self._clock_ms() // 1000
            if abs(plan.now_unix_s - pc_s) > 5:
                reasons.append("NOW_NOT_PC_CLOCK")
            if not 0 < left <= int(defi.MAX_DEADLINE_S):
                reasons.append("DEADLINE_NOT_FRESH")
            if type(pos.telemetry_recv_ms) is not int:
                reasons.append("TELEMETRY_TIME_MISSING")
            elif not -CLOCK_SLACK_MS <= self._clock_ms() - pos.telemetry_recv_ms <= int(defi.MAX_TELEMETRY_AGE_S) * 1000:
                reasons.append("TELEMETRY_STALE")
            if plan.hedge_verified is not True:
                reasons.append("PERP_HEDGE_NOT_VERIFIED")
            if abs(num(plan.residual_delta_frac, "residual_delta_frac")) > defi.MAX_RESIDUAL_DELTA_FRAC:
                reasons.append("PERP_HEDGE_RESIDUAL_TOO_LARGE")
            costs = [num(plan.expected_lvr_usd, "expected_lvr_usd"), num(plan.gas_usd, "gas_usd")]
            gains = [num(plan.uncollected_fees_usd, "uncollected_fees_usd"), num(plan.expected_fee_usd, "expected_fee_usd")]
            if any(v < 0 for v in costs + gains):
                reasons.append("EV_INPUT_NEGATIVE")
            elif not sub(add(*gains), add(*costs)) > 0:
                reasons.append("NET_OF_GAS_EV_NOT_POSITIVE")
            txs = plan.txs
            if not isinstance(txs, (list, tuple)) or len(txs) != 3 or not all(isinstance(t, EvmTx) for t in txs):
                reasons.append("REBALANCE_NEEDS_3_STEPS")
            else:
                sels = [t.data[:10].lower() if isinstance(t.data, str) else "" for t in txs]
                if sels[0] != SEL_DECREASE_LIQUIDITY or sels[1] != SEL_COLLECT or sels[2] not in (SEL_MINT, SEL_INCREASE_LIQUIDITY):
                    reasons.append("REBALANCE_STEP_ORDER_INVALID")
                elif sels[2] == SEL_INCREASE_LIQUIDITY:
                    reasons.append("REBALANCE_INCREASE_LIQUIDITY_CANNOT_BIND_RANGE")   # its ticks are not in its calldata
                else:
                    reasons += self.rebalance_calldata_reasons(pos, plan, slip)
                if any(not isinstance(t.to, str) or t.to.lower() != str(pos.contract).lower() for t in txs):
                    reasons.append("REBALANCE_TARGET_NOT_POSITION_MANAGER")
        except ExecutorInputError as e:
            reasons.append(e.code)
        return reasons, None

    def rebalance_calldata_reasons(self, pos: ClmmPosition, plan: RebalancePlan, slip: Decimal) -> List[str]:
        """Binds the signed calldata to the plan (the selectors alone would let any params through):
          decreaseLiquidity(tokenId, liquidity, amount0Min, amount1Min, deadline): tokenId == pos.token_id, 0 < liquidity <= uint128,
            each min within max_slippage_bp of plan.expected_amounts_out (so a min is > 0 wherever an amount is expected), and
            now < deadline <= plan.deadline_unix_s;
          collect(tokenId, recipient, amount0Max, amount1Max): same tokenId, recipient == the signer, maxes within uint128 and at least
            the expected amounts (fees come on top);
          mint(token0, token1, fee, tickLower, tickUpper, amount0Desired, amount1Desired, amount0Min, amount1Min, recipient,
            deadline): token0 < token1, ticks == the plan's new range, some amount desired, each min within max_slippage_bp of its
            desired amount, recipient == the signer, deadline as above.
        Every step carries value 0 (no native value is ever sent to the position manager)."""
        out: List[str] = []
        txs = plan.txs
        owner = self.signer_address
        if owner is None:
            out.append("SIGNER_ADDRESS_UNKNOWN")
        if any(t.value_wei != 0 for t in txs):
            out.append("REBALANCE_TX_VALUE_NOT_ZERO")
        exp = plan.expected_amounts_out
        if not (isinstance(exp, (tuple, list)) and len(exp) == 2
                and all(not isinstance(v, bool) and isinstance(v, int) and 0 <= v <= MAX_UINT256 for v in exp) and any(exp)):
            out.append("EXPECTED_AMOUNTS_OUT_INVALID")
            exp = None
        now_s, last_s = plan.now_unix_s, plan.deadline_unix_s
        dec_w, col_w, mint_w = abi_words(txs[0].data, 5), abi_words(txs[1].data, 4), abi_words(txs[2].data, 11)
        if dec_w is None or col_w is None or mint_w is None:
            return out + ["REBALANCE_CALLDATA_MALFORMED"]
        token, liquidity, a0min, a1min, deadline = dec_w
        if token != pos.token_id:
            out.append("DECREASE_TOKEN_ID_MISMATCH")
        if not 0 < liquidity <= MAX_UINT128:
            out.append("DECREASE_LIQUIDITY_INVALID")
        if not now_s < deadline <= last_s:
            out.append("DECREASE_DEADLINE_OUTSIDE_PLAN")
        if exp is not None and not (min_within_slippage(a0min, exp[0], slip) and min_within_slippage(a1min, exp[1], slip)):
            out.append("DECREASE_AMOUNT_MIN_OUTSIDE_SLIPPAGE")
        token, recipient, a0max, a1max = col_w
        if token != pos.token_id:
            out.append("COLLECT_TOKEN_ID_MISMATCH")
        if owner is not None and abi_address(recipient) != owner:
            out.append("COLLECT_RECIPIENT_NOT_SIGNER")
        if a0max > MAX_UINT128 or a1max > MAX_UINT128 or (exp is not None and (a0max < exp[0] or a1max < exp[1])):
            out.append("COLLECT_MAX_INVALID")
        t0, t1, fee, lo, hi, d0, d1, m0, m1, recipient, deadline = mint_w
        a0, a1 = abi_address(t0), abi_address(t1)
        if a0 is None or a1 is None or not 0 < t0 < t1 or fee >= 2 ** 24:
            out.append("MINT_POOL_INVALID")
        if abi_int24(lo) != plan.new_tick_lower or abi_int24(hi) != plan.new_tick_upper:
            out.append("MINT_TICKS_NOT_PLAN_RANGE")
        if owner is not None and abi_address(recipient) != owner:
            out.append("MINT_RECIPIENT_NOT_SIGNER")
        if not now_s < deadline <= last_s:
            out.append("MINT_DEADLINE_OUTSIDE_PLAN")
        if not (d0 or d1) or not (min_within_slippage(m0, d0, slip) and min_within_slippage(m1, d1, slip)):
            out.append("MINT_AMOUNT_MIN_OUTSIDE_SLIPPAGE")
        return out

    @_published
    def rebalance_clmm_position(self, pos: ClmmPosition, plan: RebalancePlan) -> DefiReceipt:
        """Pull an out-of-range position, harvest its fees and re-mint it around the price, as ONE all-or-nothing bundle
        (decreaseLiquidity -> collect -> mint). An opening: armed, unhalted, simulated before broadcast."""
        with self._lock:
            reasons, no_action = self.rebalance_reasons(pos, plan)
            if no_action:
                return DefiReceipt("NO_ACTION", (no_action,))
            if reasons:
                return DefiReceipt("REFUSED", tuple(reasons))
            age_ms = self._clock_ms() - int(pos.telemetry_recv_ms or 0)
            req = {"action": "REBALANCE_RANGE", "protocol": pos.protocol, "contract": pos.contract, "intent_key": plan.intent_key,
                   "amount_usd": plan.amount_usd, "max_slippage_bp": plan.max_slippage_bp,
                   "deadline_s": Decimal(plan.deadline_unix_s - plan.now_unix_s),
                   "telemetry_age_s": div(Decimal(max(age_ms, 0)), Decimal(1000)),
                   "hedge_verified": plan.hedge_verified, "hedge_ref": plan.hedge_ref,
                   "residual_delta_frac": plan.residual_delta_frac, "tick_lower": plan.new_tick_lower,
                   "tick_upper": plan.new_tick_upper,
                   "expected_fee_usd": add(num(plan.uncollected_fees_usd, "uncollected_fees_usd"),
                                           num(plan.expected_fee_usd, "expected_fee_usd")),
                   "expected_lvr_usd": plan.expected_lvr_usd, "gas_usd": plan.gas_usd}
            return self.execute_open(req, plan.txs, plan.window)


__all__ = [
    "ArbLeg", "ArbPlan", "ArbPosition", "ArbReceipt", "BundleWindow", "ClmmPosition", "DefiClmmYieldLiveExecutor", "DefiReceipt",
    "DeleveragePlan", "DeribitVolLiveExecutor", "EvmTx", "ExecutorConfigError", "ExecutorInputError", "FlattenReceipt", "HedgeFill",
    "HedgeOrder", "HedgePosition", "HedgeSpec", "HealthTelemetry", "HLRouterDeltaHedge", "LIVE_ORDER_CAPABLE", "MAINNET_CHAIN_IDS",
    "PortfolioMargin", "PredictionArbLiveExecutor", "PredictionVenueRouter", "RebalancePlan", "STRICT_MAINNET_ONLY",
    "SettlementReceipt", "VolExecReceipt", "calldata_problem", "kalshi_fee_usd", "polymarket_fee", "read_hedge_answer",
]
