"""All-7-rail real-money mainnet wiring with a fail-closed micro-canary guard (Wave 53-1, Lane B, standalone; ships PAPER_SHADOW).

Owner directive 2026-12-02: NOTHING IS TESTNET APART FROM PAPER; everything else is real live mainnet money. So there are two tiers and
three runtime modes, and no testnet mode at all:

  PAPER_SHADOW (default)   tier PAPER. $0.00 live capital at risk. Every intent runs through the same spec checks (the rail's payload
                           builder, payload checks and the transport's own pure venue validator), the launcher's Center Book netting,
                           slippage metering and hash-chained journal. No transport send path is ever called: submit() raises
                           PaperModeNeverSends even if something calls it.
  LIVE_MAINNET_CANARY      tier LIVE_MAINNET. Real money under MicroCanaryPolicy: <= $25 per order by default (hard ceiling $50),
                           <= $100 per rail per session, <= 2 openings per rail (counted DURABLY under state_dir), and the first
                           surprise (a venue refusal, a partial fill, an unsettled or unconfirmed send) latches that rail's halt
                           (DURABLY: RAIL_HALT_<rail>) and starts its reduce-only unwind.
  LIVE_MAINNET_FULL        tier LIVE_MAINNET. Real money under the owner's per-rail caps (UniversalFleetLauncher venue caps, a per-cycle
                           rate) AND the launcher's FULL walls: a durable per-rail open-notional budget and a per-rail day-loss latch
                           (owner_open_budgets_usd / owner_day_loss_limits_usd, no defaults; a capped rail without both refuses to
                           start). The owner's runner feeds launcher.update_day_pnl(rail, realised, marked, as_of_utc) and
                           sync_venue_open_notional(rail, {symbol: usd}) (R-049 / CEIL-4). A reduction frees budget only for its
                           venue-reported fill on its own symbol, after every reduction of the cycle was sent (PR #666 review).

What it wires. MainnetFleetRuntime owns one UniversalFleetLauncher and registers one MainnetRailHandler per wired rail. A RailBinding
hands a handler the rail's concrete signed mainnet transport (PR #461 HLUniversalTransport / CEX transports, PR #462 Deribit / MT5 bridge /
Polymarket / Kalshi, PR #457 private-relay bundle transports), a payload builder (fleet order -> venue payload, owner / strategy code),
an optional notional estimator and an optional unwind provider. No live entry point imports this module, so LIVE_ORDER_CAPABLE is False:
nothing here can trade until an armed entry point wires it in through its own Lane B review with owner sign-off.

ARMING (live modes; exact values, read on every cycle; any other value is "not armed")
  APEX_MAINNET_MODE == the runtime's own mode name ("LIVE_MAINNET_CANARY" or "LIVE_MAINNET_FULL"): a canary runtime cannot run under a
                        FULL environment and the other way round.
  APEX_UNIVERSAL_FLEET_MASTER_ARMED == "1" and APEX_<RAIL>_LIVE_ARMED == "1" (the launcher's gates), and
  the transport's own flag == "1" (APEX_HL_UNIVERSAL_LIVE_ARMED, APEX_CEX_MULTI_VENUE_LIVE_ARMED, APEX_DERIBIT_TRANSPORT_ARMED,
                        APEX_MT5_BRIDGE_ARMED, APEX_POLYMARKET_TRANSPORT_ARMED / APEX_KALSHI_TRANSPORT_ARMED,
                        APEX_EVM_PRIVATE_RELAY_LIVE_ARMED / APEX_SOLANA_JITO_LIVE_ARMED / APEX_SUI_PTB_LIVE_ARMED).
  Nothing in this module sets any of them.

DURABLE STATE (under state_dir, beside the launcher's journal and GLOBAL_HALT)
  mainnet_canary/<RAIL>.json   {"schema", "rail_id", "orders_sent", "session_notional_usd"}: re-read under the OS lock
                               mainnet_canary/<RAIL>.lock and rewritten with fsutil.write_durable BEFORE every opening is sent. A new
                               canary session is the owner archiving these files by hand (or a new state_dir).
  RAIL_HALT_<RAIL>             the rail's halt latch: written on the first halt (its reason is kept), read on start and on every
                               opening. The owner removes it by hand and restarts to re-arm the rail.
  RAIL_HOLD_<RAIL>             fleet_reconciler's own recoverable hold (a venue read or pending-lookup error, an open or half-open
                               slippage breaker): only the reconciler writes and removes it; this module only reads it, refusing
                               openings while it is present (re-read on every opening, never latched in memory). The reconciler never
                               removes RAIL_HALT_<RAIL>, so a halt written here cannot be lifted by a clean reconcile pass.
  A state file or marker that is a symlink / junction, sits under a linked folder, is not a regular file, or cannot be read or parsed
  fails closed: openings on that rail are refused (reductions still go).

STATE TRANSITIONS (per live cycle)
  intents -> duplicate check -> reductions split off and sent FIRST, before any opening is admitted (risk comes down before new risk
  goes on, and a reduction's surprise halts the rail before its openings are judged) -> openings: runtime gates (mode env, wired rail,
  transport flag, durable rail halt, MT5 REAL account / fresh heartbeat / margin mode, durable canary caps reserved in rail / intent
  order) -> UniversalFleetLauncher.run_cycle (master / rail flags, proof gate, caps, Center Book, write-ahead journal, halt re-checks)
  -> handler.submit: payload built and checked (cloid, side, reduce_only, venue validator, payload notional) -> durable canary
  reservation under the OS lock -> transport -> outcome VENUE_ACCEPTED | VENUE_REJECTED | PARTIAL_FILL_ANOMALY | UNSETTLED |
  SEND_UNCONFIRMED -> a canary opening's mismatch latches RAIL_HALTED and runs flatten -> outcomes journaled (MAINNET_RUNTIME_CYCLE).
  reductions: write-ahead journal (bounded wait) -> handler.reduce -> transport, whatever the arming, caps or halts; a mismatch here
  latches the rail but never re-runs flatten.
  flatten: cancel this rail's tracked openings (cancel_by_cloid / cancel) and every bundle that may be live (remote cancel retried) ->
  the unwind provider's reduce-only orders (bundles with risk_reducing=True) -> a positionless bundle rail latches its transport.
  emergency_global_halt: launcher latch + GLOBAL_HALT file -> halt() + flatten() on every wired rail -> journal.

INVARIANTS
  W1  PAPER_SHADOW never calls a transport's submit / send / simulate.
  W2  An opening reaches a transport only in a live mode with every gate above true, a payload whose cloid is the deterministic
      venue_cloid(rail, client_id), whose side and reduce_only match the intent, which passes the transport's own pure venue
      validator (order_wire / prepare / build_*: tick, lot, min size, cloid form), and whose notional was VERIFIED > 0 (an exact default
      estimator for HL perps, USDT / USDC-quoted CEX pairs and prediction markets, the owner's USD estimator otherwise; none ->
      PAYLOAD_NOTIONAL_UNVERIFIABLE) to be within the intent's notional plus its slippage allowance and, in the canary, the caps.
  W3  Reductions (reduce_only True), HALT and FLATTEN are never blocked by canary caps, order counts, arming flags or halt latches, and
      a position-holding bundle rail's transport is never latched by a halt (its unwind uses risk_reducing=True). A payload builder can
      never turn a reduction into an opening and an unwind provider can only send reduce-only orders. On a bundle rail the relay waives
      arming / halts only for a PROVEN reduction (onchain_relay_transports I9, W62 C1): EVM bundles prove it from their bytes (built-in
      reduction rules over the transport's reduction_targets); for a Jito / Sui rail with an unwind provider the handler claims the
      transport's one-time reduction minter at construction (a claim that fails refuses the wiring) and mints a proof ONLY inside
      reduce() and flatten(). Anything else (an opening, a reduce-only order through submit()) is judged by the relay as an opening.
  W4  The canary counts every opening that reached a transport (refused or not) against its DURABLE order count and session notional
      (the larger of the intent's and the payload's notional), reserved under the OS lock before the send, so neither a refusal nor a
      restart can retry past the caps. MicroCanaryPolicy refuses a per-order cap above $50 or at / below $0, any non-Decimal, NaN,
      Infinity or out-of-range exponent, and auto_halt_on_first_mismatch False.
  W5  Mainnet only: every URL a transport holds must be a production host (MAINNET_HOST_ALLOWLIST or an owner-validated host) with no
      testnet marker; OKX simulated trading, any EVM chain id off MAINNET_EVM_CHAIN_IDS and MT5 CONTEST accounts are refused in every
      mode, MT5 DEMO accounts in both live modes (a live MT5 transport must have require_real_account=True). TESTNET_ALLOWED is False.
  W6  Money is exact Decimal (no float, no bool); every order carries the intent's deterministic client id.
  W7  A rail halt is durable and keeps its first reason; a second halt never overwrites it.

FAILURE MODES
  transport raises / times out / answers unknown -> SEND_UNCONFIRMED: rail halted, flatten started (canary), the launcher records
      DISPATCH_ERROR_UNCONFIRMED (capital at risk) and the intent id is never sent again (journal + in-process cloid set).
  venue refusal, partial fill (including a dead order that filled some) or unsettled IOC in the canary -> rail halted + cancels +
      reduce-only unwind; the cycle's later openings on that rail are blocked.
  LIVE_MAINNET_FULL -> only an unconfirmed send latches the rail (openings); no automatic flatten: the owner decides.
  no unwind provider on a rail that holds positions -> flatten still halts and cancels, then raises FlattenUnwinderMissing so the halt
      report shows HANDLER_ERROR for that rail (the owner unwinds by hand).
  canary state or rail-halt marker unreadable / symlinked / malformed, or its lock busy -> openings refused on that rail.
  journal busy or broken -> openings blocked by the launcher; reductions still go after at most JOURNAL_LOCK_TIMEOUT_S.
  crash mid-cycle -> the launcher's write-ahead record and the durable canary reservation survive: an intent id is never resent and the
      canary budget it took stays spent after a restart.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Context, Decimal, DivisionByZero, Inexact, InvalidOperation, Overflow, Rounded
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

from apex.compact import _try_lock, _unlock
from apex.fsutil import write_durable
from apex.live import universal_fleet_launcher as fleet
from apex.live.cex_signed_transports import CexRoutingTransport, CexSignedTransport
from apex.live.deribit_mt5_pred_transports import (DeribitV2SignedTransport, KalshiRestTransport, Mt5BridgeTransport,
                                                   PolymarketClobTransport, build_deribit_order_params, build_kalshi_order_body,
                                                   build_mt5_command)
from apex.live.hl_universal_transport import VENUE_HL, HLUniversalTransport
from apex.live.mainnet_http_and_probe import (MAINNET_EVM_CHAIN_IDS, TESTNET_CHAIN_IDS, MainnetSpecProbe, StrictMainnetHttpClient,
                                              TestnetRejectedError, check_mainnet_url, is_testnet_url, owner_hosts, scrub_text)
from apex.live.onchain_relay_transports import EvmPrivateRelayTransport, SolanaJitoBundleTransport, SuiPtbTransport

LIVE_ORDER_CAPABLE = False
STRICT_MAINNET_ONLY = True
TESTNET_ALLOWED = False
MODULE_ID = "apex.live.mainnet_fleet_wiring"

MODE_PAPER_SHADOW = "PAPER_SHADOW"
MODE_LIVE_MAINNET_CANARY = "LIVE_MAINNET_CANARY"
MODE_LIVE_MAINNET_FULL = "LIVE_MAINNET_FULL"
RUNTIME_MODES: Tuple[str, ...] = (MODE_PAPER_SHADOW, MODE_LIVE_MAINNET_CANARY, MODE_LIVE_MAINNET_FULL)
LIVE_MODES: Tuple[str, ...] = (MODE_LIVE_MAINNET_CANARY, MODE_LIVE_MAINNET_FULL)
TIER_PAPER = "PAPER"
TIER_LIVE_MAINNET = "LIVE_MAINNET"
MODE_TIERS: Dict[str, str] = {MODE_PAPER_SHADOW: TIER_PAPER, MODE_LIVE_MAINNET_CANARY: TIER_LIVE_MAINNET,
                              MODE_LIVE_MAINNET_FULL: TIER_LIVE_MAINNET}
CLI_MODES: Dict[str, str] = {"paper": MODE_PAPER_SHADOW, "live-canary": MODE_LIVE_MAINNET_CANARY, "live-full": MODE_LIVE_MAINNET_FULL}
MAINNET_MODE_ENV = "APEX_MAINNET_MODE"
DEFAULT_STATE_DIR = Path("state") / "mainnet_fleet"

HARD_MAX_CANARY_ORDER_USD = Decimal("50")
DEFAULT_CANARY_ORDER_USD = Decimal("25")
DEFAULT_CANARY_SESSION_USD = Decimal("100")
DEFAULT_CANARY_ORDERS_PER_RAIL = 2
MAX_CANARY_ORDERS_PER_RAIL = 20
MAX_CANARY_SESSION_USD = HARD_MAX_CANARY_ORDER_USD * MAX_CANARY_ORDERS_PER_RAIL

CANARY_STATE_SUBDIR = "mainnet_canary"
CANARY_STATE_SCHEMA = "apex.mainnet.rail_canary_state.v1"
RAIL_HALT_PREFIX = "RAIL_HALT_"
RAIL_HOLD_PREFIX = "RAIL_HOLD_"
MAX_STATE_BYTES = 64 * 1024
STATE_LOCK_TIMEOUT_S = 5
_LOCK_POLL_S = 0.02                       # timing only, not money

STYLE_SUBMIT = "SUBMIT"        # transport.submit(order) -> {"status": ...}          (HL, CEX)
STYLE_SEND = "SEND"            # transport.send(payload) -> {"accepted": ..., ...}   (Deribit, MT5 bridge, Polymarket, Kalshi)
STYLE_BUNDLE = "BUNDLE"        # transport.simulate(bundle_id) then send(bundle_id)  (EVM private relay, Jito, Sui PTB)
RAIL_STYLES: Dict[str, str] = {
    "HL_UNIVERSAL_PERP_HIP3": STYLE_SUBMIT,
    "CEX_MULTI_VENUE_PERP_SPOT": STYLE_SUBMIT,
    "DERIBIT_OPTIONS_VOL_SURFACE": STYLE_SEND,
    "MT5_GOLD_FX_BRIDGE": STYLE_SEND,
    "PREDICTION_MARKETS_WEATHER": STYLE_SEND,
    "DEFI_YIELD_ACTIVE_CLMM_LP": STYLE_BUNDLE,
    "ZERO_CAP_MEV_FLASHLOAN_11BOTS": STYLE_BUNDLE,
}
_BUNDLE_TYPES = (EvmPrivateRelayTransport, SolanaJitoBundleTransport, SuiPtbTransport)
RAIL_TRANSPORT_TYPES: Dict[str, Tuple[type, ...]] = {
    "HL_UNIVERSAL_PERP_HIP3": (HLUniversalTransport,),
    "CEX_MULTI_VENUE_PERP_SPOT": (CexRoutingTransport, CexSignedTransport),
    "DERIBIT_OPTIONS_VOL_SURFACE": (DeribitV2SignedTransport,),
    "MT5_GOLD_FX_BRIDGE": (Mt5BridgeTransport,),
    "PREDICTION_MARKETS_WEATHER": (PolymarketClobTransport, KalshiRestTransport),
    "DEFI_YIELD_ACTIVE_CLMM_LP": _BUNDLE_TYPES,
    "ZERO_CAP_MEV_FLASHLOAN_11BOTS": _BUNDLE_TYPES,
}
# The payload field that carries each rail's ordered size (compared with the venue's reported fill).
RAIL_SIZE_FIELDS: Dict[str, str] = {
    "HL_UNIVERSAL_PERP_HIP3": "qty", "CEX_MULTI_VENUE_PERP_SPOT": "qty", "DERIBIT_OPTIONS_VOL_SURFACE": "amount",
    "MT5_GOLD_FX_BRIDGE": "volume", "PREDICTION_MARKETS_WEATHER": "size",
}
POSITIONLESS_RAILS = frozenset({"ZERO_CAP_MEV_FLASHLOAN_11BOTS"})     # atomic flash-loan bundles hold nothing to unwind
assert set(RAIL_STYLES) == set(fleet.VENUE_RAILS) == set(RAIL_TRANSPORT_TYPES)

OUTCOME_ACCEPTED = "VENUE_ACCEPTED"
OUTCOME_REJECTED = "VENUE_REJECTED"
OUTCOME_PARTIAL = "PARTIAL_FILL_ANOMALY"
OUTCOME_UNSETTLED = "UNSETTLED"
OUTCOME_UNCONFIRMED = "SEND_UNCONFIRMED"
OUTCOME_BLOCKED = "BLOCKED_AT_HANDLER"
_AT_RISK_OUTCOMES = frozenset({OUTCOME_ACCEPTED, OUTCOME_PARTIAL, OUTCOME_UNSETTLED, OUTCOME_UNCONFIRMED})
_REJECT_STATUSES = frozenset({"rejected", "canceled", "cancelled", "expired", "error", "err", "refused", "dry_run"})
_OPEN_STATUSES = frozenset({"open", "resting", "live", "new", "untriggered"})
# A bundle in these states never reached a venue: nothing to cancel. Every other state (SENT, SENDING, SEND_UNCONFIRMED, CANCELLED
# with a remote cancel still unacknowledged, ...) is cancelled again on every flatten (review P0-2).
_CANCEL_SKIP_STATES = frozenset({"SEND_FAILED", "SIMULATION_FAILED"})
# CEX pairs whose qty x price is a USD notional: linear, USDT- or USDC-quoted. "ETHBTC", "BTC-USD-SWAP" (inverse) and the like need
# the owner's USD estimator (review P0-4).
_CEX_USD_LINEAR_RE = re.compile(r"[A-Z0-9]{2,20}(?:USDT|USDC)|[A-Z0-9]{2,20}-(?:USDT|USDC)(?:-SWAP)?")
_MT5_USD_QUOTED_RE = re.compile(r"[A-Z0-9]{3,16}USD")
_CEX_VENUES = frozenset({"binance", "bybit", "okx"})
_CLIENT_ID_RE = re.compile(r"0x[0-9a-f]{32}")
_BUNDLE_ID_RE = re.compile(r"[0-9a-f]{64}")
_ENV_NAME_RE = re.compile(r"APEX_[A-Z0-9_]{1,80}")
_EXACT = Context(prec=80, traps=[InvalidOperation, DivisionByZero, Overflow, Inexact, Rounded])
_BPS = Decimal(10000)
_MAX_ABS_EXPONENT = 40


class MainnetWiringError(ValueError):
    """A wiring or configuration refusal with a stable code."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        super().__init__(f"{code}: {detail}" if detail else code)


class RailStateError(RuntimeError):
    """The durable canary state or rail-halt marker cannot be trusted (missing lock, symlink, unreadable, malformed)."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class PaperModeNeverSends(RuntimeError):
    """W1: something asked a PAPER_SHADOW handler to send."""


class SendUnconfirmed(RuntimeError):
    """The transport may hold the order (raised, timed out, unknown answer): the launcher records DISPATCH_ERROR_UNCONFIRMED."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class FlattenUnwinderMissing(RuntimeError):
    """flatten() halted and cancelled, but no unwind provider is wired for a rail that can hold positions."""


def _clean(value: Any, limit: int = 160) -> str:
    txt = value if isinstance(value, str) else type(value).__name__
    return "".join(ch if 32 <= ord(ch) < 127 else "?" for ch in txt)[:limit]


def _in_range(d: Decimal) -> bool:
    return d.is_finite() and (d.is_zero() or abs(d.adjusted()) <= _MAX_ABS_EXPONENT)


def _money(value: Any, name: str) -> Decimal:
    """An exact, finite Decimal >= 0 with a bounded exponent from int / str / Decimal (never float, never bool)."""
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, (int, str, Decimal)):
        raise MainnetWiringError("NON_DECIMAL_AMOUNT", name)
    if isinstance(value, str) and len(value) > 96:
        raise MainnetWiringError("AMOUNT_OUT_OF_RANGE", name)
    try:
        d = Decimal(value.strip()) if isinstance(value, str) else Decimal(value)
    except (InvalidOperation, ValueError):
        raise MainnetWiringError("NON_DECIMAL_AMOUNT", name) from None
    if not _in_range(d) or d < 0:
        raise MainnetWiringError("AMOUNT_OUT_OF_RANGE", name)
    return d


def _dstr(d: Decimal) -> str:
    """Plain fixed-point text of an exact, range-checked Decimal (never "1E-8", never a runaway expansion)."""
    if not _in_range(d):
        raise MainnetWiringError("AMOUNT_OUT_OF_RANGE")
    return format(d, "f")


def venue_cloid(rail_id: str, client_id: str) -> str:
    """The venue's idempotent client id, derived only from the intent's deterministic client id (0x + 32 hex): HL, Deribit, Polymarket
    and Kalshi take it as is, the CEX rail takes "ax" + 30 hex, the MT5 bridge a 24-character "apx" + 21 hex comment."""
    if rail_id not in RAIL_STYLES:
        raise MainnetWiringError("UNKNOWN_RAIL", _clean(rail_id))
    if not isinstance(client_id, str) or not _CLIENT_ID_RE.fullmatch(client_id):
        raise MainnetWiringError("CLIENT_ID_INVALID")
    if rail_id == "CEX_MULTI_VENUE_PERP_SPOT":
        return "ax" + client_id[2:32]
    if rail_id == "MT5_GOLD_FX_BRIDGE":
        return "apx" + client_id[2:23]
    return client_id


def _leaf_transports(transport: Any) -> List[Any]:
    nested = getattr(transport, "transports", None)
    if isinstance(transport, CexRoutingTransport) and isinstance(nested, Mapping):
        return list(nested.values())
    return [transport]


def transport_arm_env(transport: Any) -> Optional[str]:
    """The transport's own arm flag name (ARMED_ENV, FLAG_ENV or ARM_ENV), one for every leaf of a routing transport."""
    names: Set[str] = set()
    for leaf in _leaf_transports(transport):
        for attr in ("ARMED_ENV", "FLAG_ENV", "ARM_ENV"):
            v = getattr(type(leaf), attr, None)
            if isinstance(v, str) and v:
                names.add(v)
                break
    return names.pop() if len(names) == 1 else None


def transport_urls(transport: Any) -> List[str]:
    """Every URL a transport (and each leaf of a routing transport) holds: plain URL strings and endpoint objects' .url."""
    out: List[str] = []
    for leaf in _leaf_transports(transport):
        for _name, value in sorted(vars(leaf).items()):
            if isinstance(value, str) and value.lower().startswith(("http://", "https://", "ws://", "wss://")):
                out.append(value)
            elif not callable(value) and isinstance(getattr(value, "url", None), str):
                out.append(value.url)
    return out


def assert_mainnet_transport(rail_id: str, transport: Any, *, mode: str, extra_hosts: Iterable[str] = ()) -> Dict[str, Any]:
    """W5: refuses a transport of the wrong type, any testnet / demo URL, a URL off the mainnet allowlist, OKX simulated trading, an
    EVM chain id off MAINNET_EVM_CHAIN_IDS, and (live modes) an MT5 bridge that is not pinned to a REAL account."""
    if rail_id not in RAIL_TRANSPORT_TYPES:
        raise MainnetWiringError("UNKNOWN_RAIL", _clean(rail_id))
    if not isinstance(transport, RAIL_TRANSPORT_TYPES[rail_id]):
        raise MainnetWiringError("TRANSPORT_TYPE_NOT_FOR_RAIL", f"{rail_id} <- {type(transport).__name__}")
    hosts = owner_hosts(extra_hosts)
    urls = transport_urls(transport)
    for url in urls:
        if is_testnet_url(url):
            raise TestnetRejectedError("TESTNET_TRANSPORT_URL_REFUSED", rail_id)
        check_mainnet_url(url, extra_hosts=hosts)
    for leaf in _leaf_transports(transport):
        if getattr(leaf, "simulated", False) is True:
            raise TestnetRejectedError("OKX_SIMULATED_TRADING_REFUSED", rail_id)
        chain_id = getattr(leaf, "chain_id", None)
        if chain_id is not None:
            if isinstance(chain_id, bool) or not isinstance(chain_id, int):
                raise MainnetWiringError("CHAIN_ID_INVALID", rail_id)
            if chain_id in TESTNET_CHAIN_IDS:
                raise TestnetRejectedError("TESTNET_CHAIN_ID_REFUSED", f"{rail_id}:{chain_id}")
            if chain_id not in MAINNET_EVM_CHAIN_IDS:
                raise TestnetRejectedError("CHAIN_ID_NOT_ON_MAINNET_ALLOWLIST", f"{rail_id}:{chain_id}")
    if isinstance(transport, Mt5BridgeTransport) and mode in LIVE_MODES:
        if getattr(transport, "require_real_account", False) is not True or getattr(transport, "require_demo_account", True):
            raise MainnetWiringError("MT5_LIVE_REQUIRES_REAL_ACCOUNT_POLICY", "require_real_account=True, require_demo_account=False")
    return {"rail_id": rail_id, "transport": type(transport).__name__, "endpoints": sorted({u.split("/")[2] for u in urls}),
            "arm_env": transport_arm_env(transport)}


# --------------------------------------------------------------------------------------------------------- durable rail state
def _refuse_json_float(token: str) -> Any:
    raise ValueError("no float or constant in canary state")


def _read_regular(path: Path, limit: int) -> Optional[bytes]:
    """None when cleanly absent (ENOENT); the bytes of a regular, non-linked file under no linked folder; RailStateError otherwise."""
    state, err = fleet.probe_flag(path)
    if state == "absent":
        return None
    if state != "active":
        raise RailStateError(f"STATE_FILE_{err or 'UNKNOWN'}")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    except OSError as exc:
        raise RailStateError(f"STATE_FILE_UNREADABLE:{type(exc).__name__}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            raise RailStateError("STATE_FILE_NOT_REGULAR_OR_TOO_LARGE")
        chunks: List[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise RailStateError("STATE_FILE_TOO_LARGE")
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError as exc:
        raise RailStateError(f"STATE_FILE_UNREADABLE:{type(exc).__name__}") from None
    finally:
        os.close(fd)


class DurableRailState:
    """One rail's canary counters and halt latch on disk (review P0-1). Counters change only under the in-process lock AND the OS lock
    on mainnet_canary/<RAIL>.lock, after re-reading the file, so two runtimes on one state_dir share one budget."""

    def __init__(self, state_dir: Any, rail_id: str) -> None:
        base = Path(state_dir)
        self.rail_id = rail_id
        self.counter_path = base / CANARY_STATE_SUBDIR / f"{rail_id}.json"
        self.lock_path = base / CANARY_STATE_SUBDIR / f"{rail_id}.lock"
        self.halt_path = base / f"{RAIL_HALT_PREFIX}{rail_id}"
        self.hold_path = base / f"{RAIL_HOLD_PREFIX}{rail_id}"
        self._tlock = threading.Lock()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        lock_state, err = fleet.probe_flag(self.lock_path)
        if lock_state == "unknown":
            raise RailStateError(f"STATE_LOCK_{err}")
        if not self._tlock.acquire(timeout=STATE_LOCK_TIMEOUT_S):
            raise RailStateError("STATE_LOCK_BUSY")
        try:
            try:
                self.lock_path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
            except OSError as exc:
                raise RailStateError(f"STATE_LOCK_OPEN_FAILED:{type(exc).__name__}") from None
            held = False
            try:
                deadline = time.monotonic() + STATE_LOCK_TIMEOUT_S
                while True:
                    try:
                        _try_lock(fd)
                        held = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise RailStateError("STATE_LOCK_BUSY") from None
                        time.sleep(_LOCK_POLL_S)
                yield
            finally:
                if held:
                    try:
                        _unlock(fd)
                    except OSError:
                        pass
                os.close(fd)
        finally:
            self._tlock.release()

    def _read_unlocked(self) -> Tuple[int, Decimal]:
        raw = _read_regular(self.counter_path, MAX_STATE_BYTES)
        if raw is None:
            return 0, Decimal(0)
        try:
            doc = json.loads(raw.decode("ascii"), parse_float=_refuse_json_float, parse_constant=_refuse_json_float)
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise RailStateError("CANARY_STATE_MALFORMED") from None
        if not isinstance(doc, dict) or set(doc) != {"schema", "rail_id", "orders_sent", "session_notional_usd"} \
                or doc["schema"] != CANARY_STATE_SCHEMA or doc["rail_id"] != self.rail_id:
            raise RailStateError("CANARY_STATE_MALFORMED")
        orders, session = doc["orders_sent"], doc["session_notional_usd"]
        if type(orders) is not int or not 0 <= orders <= 1_000_000 or not isinstance(session, str):
            raise RailStateError("CANARY_STATE_MALFORMED")
        try:
            return orders, _money(session, "session_notional_usd")
        except MainnetWiringError:
            raise RailStateError("CANARY_STATE_MALFORMED") from None

    def _write_unlocked(self, orders: int, session: Decimal) -> None:
        state, err = fleet.probe_flag(self.counter_path)
        if state == "unknown":
            raise RailStateError(f"STATE_FILE_{err}")
        doc = {"schema": CANARY_STATE_SCHEMA, "rail_id": self.rail_id, "orders_sent": orders, "session_notional_usd": _dstr(session)}
        try:
            write_durable(self.counter_path, json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("ascii"), backup=False)
        except OSError as exc:
            raise RailStateError(f"STATE_WRITE_FAILED:{type(exc).__name__}") from None

    def read(self) -> Tuple[int, Decimal]:
        """(orders_sent, session_notional_usd) re-read under the locks; RailStateError when it cannot be trusted."""
        with self._locked():
            return self._read_unlocked()

    def reserve(self, check: Callable[[int, Decimal], Optional[str]], add_notional: Decimal) -> Optional[str]:
        """Under the locks: re-read, ask check(orders, session) for a refusal, then durably write orders + 1 and session + add_notional
        BEFORE the caller sends (W4). Returns a refusal code, or None when the budget is reserved."""
        try:
            with self._locked():
                orders, session = self._read_unlocked()
                refusal = check(orders, session)
                if refusal:
                    return refusal
                self._write_unlocked(orders + 1, _EXACT.add(session, add_notional))
                return None
        except RailStateError as exc:
            return f"CANARY_STATE_UNAVAILABLE:{exc.code}"

    def halt_marker(self) -> Tuple[str, Optional[str]]:
        """('absent', None) | ('active', reason) | ('unknown', code). Unknown is a halt (fail closed)."""
        return self._marker_at(self.halt_path, "RAIL_HALT_MARKER")

    def hold_marker(self) -> Tuple[str, Optional[str]]:
        """RAIL_HOLD_<rail> (fleet_reconciler's own recoverable hold), answered like halt_marker; unknown is a hold (fail closed)."""
        return self._marker_at(self.hold_path, "RAIL_HOLD")

    @staticmethod
    def _marker_at(path: Path, tag: str) -> Tuple[str, Optional[str]]:
        state, err = fleet.probe_flag(path)
        if state == "absent":
            return "absent", None
        if state != "active":
            return "unknown", f"{tag}_{err}"
        try:
            raw = _read_regular(path, 4096)
            doc = json.loads((raw or b"").decode("ascii"), parse_float=_refuse_json_float, parse_constant=_refuse_json_float)
            reason = doc.get("reason") if isinstance(doc, dict) else None
            return "active", _clean(reason) if isinstance(reason, str) and reason else f"{tag}_PRESENT"
        except Exception:
            return "active", f"{tag}_UNREADABLE"

    def write_halt(self, reason: str, ts_utc: str) -> str:
        """Writes RAIL_HALT_<rail> once (the first reason is kept). Never raises; returns what happened."""
        try:
            state, err = fleet.probe_flag(self.halt_path)
            if state == "active":
                return "RAIL_HALT_MARKER_ALREADY_PRESENT"
            if state != "absent":
                return f"RAIL_HALT_MARKER_REFUSED:{err}"
            doc = {"rail_id": self.rail_id, "reason": _clean(reason), "triggered_at_utc": _clean(ts_utc, 40),
                   "source": MODULE_ID}
            write_durable(self.halt_path, json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("ascii"), backup=False)
            return "RAIL_HALT_MARKER_WRITTEN"
        except Exception as exc:
            return f"RAIL_HALT_MARKER_WRITE_FAILED:{type(exc).__name__}"


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="microseconds")


# --------------------------------------------------------------------------------------------------------- policy and bindings
@dataclass(frozen=True)
class MicroCanaryPolicy:
    """The live canary's hard, fail-closed limits (W4). Money fields must be Decimal instances."""
    max_order_notional_usd: Decimal = DEFAULT_CANARY_ORDER_USD
    max_session_notional_usd: Decimal = DEFAULT_CANARY_SESSION_USD
    max_orders_per_rail: int = DEFAULT_CANARY_ORDERS_PER_RAIL
    auto_halt_on_first_mismatch: bool = True
    halt_on_partial_fill: bool = True

    def __post_init__(self) -> None:
        for name in ("max_order_notional_usd", "max_session_notional_usd"):
            v = getattr(self, name)
            if type(v) is not Decimal or not v.is_finite():
                raise MainnetWiringError("CANARY_POLICY_NOT_DECIMAL", name)
            if v <= 0:
                raise MainnetWiringError("CANARY_POLICY_NOT_POSITIVE", name)
            if not _in_range(v):
                raise MainnetWiringError("CANARY_POLICY_OUT_OF_RANGE", name)
        if self.max_order_notional_usd > HARD_MAX_CANARY_ORDER_USD:
            raise MainnetWiringError("CANARY_ORDER_ABOVE_HARD_CEILING", f"> {HARD_MAX_CANARY_ORDER_USD}")
        if not self.max_order_notional_usd <= self.max_session_notional_usd <= MAX_CANARY_SESSION_USD:
            raise MainnetWiringError("CANARY_SESSION_CAP_INVALID", f"order cap .. {MAX_CANARY_SESSION_USD}")
        if type(self.max_orders_per_rail) is not int or not 1 <= self.max_orders_per_rail <= MAX_CANARY_ORDERS_PER_RAIL:
            raise MainnetWiringError("CANARY_ORDER_COUNT_INVALID", f"1..{MAX_CANARY_ORDERS_PER_RAIL}")
        if self.auto_halt_on_first_mismatch is not True:
            raise MainnetWiringError("CANARY_AUTO_HALT_IS_MANDATORY")
        if type(self.halt_on_partial_fill) is not bool:
            raise MainnetWiringError("CANARY_FLAG_NOT_BOOL", "halt_on_partial_fill")

    def to_dict(self) -> Dict[str, Any]:
        return {"max_order_notional_usd": _dstr(self.max_order_notional_usd),
                "max_session_notional_usd": _dstr(self.max_session_notional_usd), "max_orders_per_rail": self.max_orders_per_rail,
                "auto_halt_on_first_mismatch": self.auto_halt_on_first_mismatch, "halt_on_partial_fill": self.halt_on_partial_fill,
                "hard_max_order_usd": _dstr(HARD_MAX_CANARY_ORDER_USD)}


@dataclass(frozen=True)
class RailBinding:
    """One rail's concrete mainnet transport plus the owner / strategy callables that turn a fleet order into its venue payload.

    payload_builder(order) -> venue payload (a mapping; for a bundle rail the bundle_id the transport already built). The order is a
        read-only mapping of the launcher's order fields plus "venue_cloid", which the payload must carry as "cloid".
    payload_notional_usd(payload) -> Decimal USD notional (> 0) of the payload. Exact defaults exist for HL perps, USDT / USDC-quoted
        linear CEX pairs and prediction markets; every other payload (a BTC-quoted pair, an inverse contract, an option premium in coin,
        MT5 lots, a bundle) needs the owner's USD estimator or its openings are refused.
    unwind_orders(reason) -> reduce-only fleet orders (intent_id, symbol, side, reduce_only True, notional_usd optional) for flatten.
    arm_env: override for the transport's own arm flag name (default: read from the transport class)."""
    rail_id: str
    transport: Any
    payload_builder: Callable[[Mapping[str, Any]], Any]
    payload_notional_usd: Optional[Callable[[Any], Any]] = None
    unwind_orders: Optional[Callable[[str], Sequence[Mapping[str, Any]]]] = None
    arm_env: Optional[str] = None

    def __post_init__(self) -> None:
        if self.rail_id not in RAIL_STYLES:
            raise MainnetWiringError("UNKNOWN_RAIL", _clean(self.rail_id))
        if not isinstance(self.transport, RAIL_TRANSPORT_TYPES[self.rail_id]):
            raise MainnetWiringError("TRANSPORT_TYPE_NOT_FOR_RAIL", f"{self.rail_id} <- {type(self.transport).__name__}")
        if not callable(self.payload_builder):
            raise MainnetWiringError("PAYLOAD_BUILDER_NOT_CALLABLE", self.rail_id)
        for name in ("payload_notional_usd", "unwind_orders"):
            fn = getattr(self, name)
            if fn is not None and not callable(fn):
                raise MainnetWiringError(f"{name.upper()}_NOT_CALLABLE", self.rail_id)
        if self.arm_env is not None and (not isinstance(self.arm_env, str) or not _ENV_NAME_RE.fullmatch(self.arm_env)):
            raise MainnetWiringError("ARM_ENV_INVALID", self.rail_id)
        if (self.arm_env or transport_arm_env(self.transport)) is None:
            raise MainnetWiringError("TRANSPORT_ARM_ENV_UNKNOWN", self.rail_id)


def _default_payload_notional(rail_id: str, payload: Any, *, spec: Any = None) -> Optional[Decimal]:
    """Exact USD notional where the payload states it in USD: HL perps (USDC) qty x price, USDT / USDC-quoted linear CEX pairs
    qty x price, prediction markets size x price (USDC / dollars), and USD-quoted MT5 pairs volume x contract_size x price when
    contract_size (on payload or spec) and price are supplied (owner risk-to-stop estimators still override via RailBinding for
    MT5 micro-canary sizing). Anything else is None: the owner's estimator decides (P0-4)."""
    if not isinstance(payload, Mapping):
        return None
    if rail_id == "HL_UNIVERSAL_PERP_HIP3":
        if payload.get("price") is None:
            return None
        return _EXACT.multiply(_money(payload.get("qty"), "qty"), _money(payload.get("price"), "price"))
    if rail_id == "CEX_MULTI_VENUE_PERP_SPOT":
        symbol = payload.get("symbol")
        if payload.get("venue") not in _CEX_VENUES or not isinstance(symbol, str) or not _CEX_USD_LINEAR_RE.fullmatch(symbol) \
                or payload.get("price") is None:
            return None
        return _EXACT.multiply(_money(payload.get("qty"), "qty"), _money(payload.get("price"), "price"))
    if rail_id == "PREDICTION_MARKETS_WEATHER":
        return _EXACT.multiply(_money(payload.get("size"), "size"), _money(payload.get("price"), "price"))
    if rail_id == "MT5_GOLD_FX_BRIDGE":
        symbol = payload.get("symbol")
        if not isinstance(symbol, str) or not _MT5_USD_QUOTED_RE.fullmatch(symbol) or symbol[:-3] == "USD":
            return None
        spec_cs = getattr(spec, "contract_size", None) if spec is not None else None
        pay_cs = payload.get("contract_size")
        if spec_cs is not None and pay_cs is not None:
            if _money(pay_cs, "contract_size") != _money(spec_cs, "contract_size"):
                raise MainnetWiringError("CONTRACT_SIZE_MISMATCH", rail_id)
        raw_cs = spec_cs if spec_cs is not None else pay_cs
        if raw_cs is None or payload.get("price") is None or payload.get("volume") is None:
            return None
        vol = _money(payload.get("volume"), "volume")
        cs = _money(raw_cs, "contract_size")
        px = _money(payload.get("price"), "price")
        if vol <= 0 or cs <= 0 or px <= 0:
            return None
        return _EXACT.multiply(_EXACT.multiply(vol, cs), px)
    return None


def _ack_filled(ack: Mapping[str, Any]) -> Optional[Decimal]:
    """The fill a venue answer reports (filled_qty / filled_amount), or None when it reports none."""
    for key in ("filled_qty", "filled_amount"):
        v = ack.get(key)
        if v is not None:
            return _money(v, key)
    return None


def _classify_ack(ack: Any, style: str, ordered: Optional[Decimal] = None) -> Tuple[str, str]:
    """(outcome, venue status) for a SUBMIT / SEND answer. A dead order (refused, cancelled, expired) that filled anything, an open
    order filled part-way, and any fill above the ordered size are PARTIAL_FILL_ANOMALY: capital at risk (review P1-1)."""
    if not isinstance(ack, Mapping):
        return OUTCOME_UNCONFIRMED, "ACK_MALFORMED"
    status = _clean(str(ack.get("status", "")).strip().lower(), 48)
    try:
        filled = _ack_filled(ack)
    except MainnetWiringError:
        return OUTCOME_UNCONFIRMED, _clean(f"{status}:FILL_UNREADABLE", 96)
    dead = ack.get("accepted") is False or status in _REJECT_STATUSES
    if dead:
        if filled is not None and filled > 0:
            return OUTCOME_PARTIAL, _clean(f"{status}:DEAD_WITH_FILL:{_dstr(filled)}", 96)
        reasons = ack.get("reasons")
        first = reasons[0] if isinstance(reasons, list) and reasons and isinstance(reasons[0], str) else ""
        return OUTCOME_REJECTED, _clean(f"{status}:{first}" if first else status or "refused", 96)
    if filled is not None and ordered is not None and filled > ordered:
        return OUTCOME_PARTIAL, _clean(f"{status}:OVERFILL:{_dstr(filled)}", 96)
    if "partial" in status:
        return OUTCOME_PARTIAL, status
    if status in _OPEN_STATUSES and filled is not None and ordered is not None and 0 < filled < ordered:
        return OUTCOME_PARTIAL, _clean(f"{status}:PART_FILLED:{_dstr(filled)}", 96)
    if status in ("", "unknown"):
        return OUTCOME_UNCONFIRMED, status or "no_status"
    if status == "accepted" and style == STYLE_SUBMIT:          # an IOC still NEW after the settle lookups: fill unknown
        return OUTCOME_UNSETTLED, status
    return OUTCOME_ACCEPTED, status


# --------------------------------------------------------------------------------------------------------- one rail
class MainnetRailHandler:
    """What UniversalFleetLauncher calls for one wired rail: submit(order), halt(reason), flatten(reason); plus reduce(order) for the
    runtime's never-blocked reduction path."""

    targets_testnet = False                      # read by UniversalFleetLauncher.register_rail (TESTNET_ALLOWED is False)

    def __init__(self, binding: RailBinding, *, mode: str, policy: MicroCanaryPolicy, env: Mapping[str, str], state_dir: Any,
                 clock: Optional[Callable[[], Any]] = None) -> None:
        self.binding = binding
        self.rail_id = binding.rail_id
        self.style = RAIL_STYLES[binding.rail_id]
        self.transport = binding.transport
        self.mode = mode
        self.policy = policy
        self._env = env
        self._clock = clock
        self.arm_env: str = binding.arm_env or transport_arm_env(binding.transport) or ""
        self.endpoints: Tuple[str, ...] = tuple(transport_urls(binding.transport))
        self.state = DurableRailState(state_dir, binding.rail_id)
        self._lock = threading.RLock()            # serialises this rail's sends (openings and reductions)
        self._state_lock = threading.Lock()       # short, never held across network I/O
        self._halted = threading.Event()
        self.halt_reason: Optional[str] = None
        self._flattening = False
        self.outcomes: Dict[str, Dict[str, Any]] = {}
        self._sent_cloids: Set[str] = set()
        self._open_orders: Dict[str, Dict[str, Any]] = {}   # opening cloid -> venue, symbol, intent (cancelled by flatten)
        self._bundles: Dict[str, str] = {}
        self.last_flatten: Optional[Dict[str, Any]] = None
        self._minter: Any = None                  # W3 / relay I9: Jito / Sui unwind proofs, minted only in reduce() and flatten()
        if self.style == STYLE_BUNDLE and binding.unwind_orders is not None                 and not getattr(binding.transport, "REDUCTION_PROOF_FROM_BYTES", True):
            try:
                self._minter = binding.transport.claim_reduction_minter()
            except Exception as exc:              # claimed elsewhere: this handler could never prove its unwind
                raise MainnetWiringError("REDUCTION_MINTER_UNAVAILABLE",
                                         f"{self.rail_id}: {getattr(exc, 'code', type(exc).__name__)}") from None
        self._mismatch = (frozenset({OUTCOME_REJECTED, OUTCOME_UNCONFIRMED, OUTCOME_UNSETTLED}
                                    | ({OUTCOME_PARTIAL} if policy.halt_on_partial_fill else set()))
                          if mode == MODE_LIVE_MAINNET_CANARY else frozenset({OUTCOME_UNCONFIRMED}))
        self._adopt_disk_halt()

    def __repr__(self) -> str:
        return f"MainnetRailHandler({self.rail_id}, mode={self.mode}, transport={type(self.transport).__name__}, halted={self.halted})"

    # ---- gates
    def _env_get(self, name: str) -> Optional[str]:
        try:
            v = self._env.get(name)
        except Exception:
            return None
        return v if isinstance(v, str) else None

    def _ts(self) -> str:
        try:
            dt = self._clock() if self._clock is not None else None
            if isinstance(dt, datetime) and dt.tzinfo is not None:
                return dt.astimezone(timezone.utc).replace(tzinfo=None).isoformat(timespec="microseconds")
        except Exception:
            pass
        return _utc_now()

    def _adopt_disk_halt(self) -> None:
        """A RAIL_HALT_<rail> marker (or one that cannot be read) latches this rail in memory too, keeping the first reason."""
        state, why = self.state.halt_marker()
        if state == "absent":
            return
        with self._state_lock:
            if not self._halted.is_set():
                self.halt_reason = f"PERSISTED:{why}" if state == "active" else f"FAIL_CLOSED:{why}"
                self._halted.set()

    @property
    def halted(self) -> bool:
        if not self._halted.is_set():
            self._adopt_disk_halt()
        return self._halted.is_set()

    @property
    def transport_armed(self) -> bool:
        return bool(self.arm_env) and self._env_get(self.arm_env) == "1"

    @property
    def orders_sent(self) -> int:
        return self.state.read()[0]

    @property
    def session_notional_usd(self) -> Decimal:
        return self.state.read()[1]

    def _mt5_account_refusal(self) -> Optional[str]:
        if self.rail_id != "MT5_GOLD_FX_BRIDGE":
            return None
        t = self.transport
        if self.mode in LIVE_MODES and (getattr(t, "require_real_account", False) is not True or getattr(t, "require_demo_account", True)):
            return "MT5_LIVE_REQUIRES_REAL_ACCOUNT_POLICY"
        try:
            hb = t.heartbeat()
        except Exception:
            return "MT5_HEARTBEAT_UNREADABLE"
        trade_mode = hb.get("trade_mode") if isinstance(hb, Mapping) else None
        if trade_mode == "CONTEST":
            return "MT5_CONTEST_ACCOUNT_REFUSED"
        if self.mode in LIVE_MODES:
            if hb is None:
                return "MT5_HEARTBEAT_UNAVAILABLE"
            if trade_mode == "DEMO":
                return "MT5_DEMO_ACCOUNT_REFUSED_IN_LIVE"
            if trade_mode != "REAL":
                return "MT5_TRADE_MODE_UNKNOWN"
            try:
                age = t.heartbeat_age_ms()
            except Exception:
                return "MT5_HEARTBEAT_UNREADABLE"
            if age is None or type(age) is not int or age > t.max_heartbeat_age_ms or age < -1_000:
                return "MT5_HEARTBEAT_STALE"
            if hb.get("margin_mode") != ("HEDGING" if t.hedging_account else "NETTING"):
                return "MT5_MARGIN_MODE_MISMATCH"
        return None

    def opening_refusals(self, notional_usd: Decimal, *, reserved_orders: int = 0,
                         reserved_notional: Decimal = Decimal(0)) -> List[str]:
        """Why an opening of this notional may not go now (empty: it may). Reductions never ask this (W3)."""
        reasons: List[str] = []
        if self.mode not in LIVE_MODES:
            reasons.append("PAPER_MODE_NEVER_SENDS")
        if self.halted:
            reasons.append(f"RAIL_HALTED:{self.halt_reason}")
        hold, why = self.state.hold_marker()          # re-read every time: the reconciler lifts its own recoverable hold
        if hold != "absent":
            reasons.append(f"RAIL_HOLD:{why}")
        if self._env_get(MAINNET_MODE_ENV) != self.mode:
            reasons.append("MAINNET_MODE_ENV_MISMATCH")
        if not self.transport_armed:
            reasons.append("TRANSPORT_NOT_ARMED")
        mt5 = self._mt5_account_refusal()
        if mt5:
            reasons.append(mt5)
        if self.mode in LIVE_MODES:
            try:
                orders, session = self.state.read()
            except RailStateError as exc:
                reasons.append(f"CANARY_STATE_UNAVAILABLE:{exc.code}")
                return reasons
            if self.mode == MODE_LIVE_MAINNET_CANARY:
                if notional_usd > self.policy.max_order_notional_usd:
                    reasons.append("CANARY_ORDER_NOTIONAL_ABOVE_CAP")
                if _EXACT.add(_EXACT.add(session, reserved_notional), notional_usd) > self.policy.max_session_notional_usd:
                    reasons.append("CANARY_SESSION_CAP_EXCEEDED")
                if orders + reserved_orders >= self.policy.max_orders_per_rail:
                    reasons.append("CANARY_ORDER_COUNT_EXCEEDED")
        return reasons

    # ---- orders and payloads
    def _check_order(self, order: Any) -> Dict[str, Any]:
        if not isinstance(order, Mapping) or order.get("rail_id") != self.rail_id:
            raise MainnetWiringError("ORDER_NOT_FOR_THIS_RAIL", self.rail_id)
        if type(order.get("reduce_only")) is not bool or order.get("side") not in ("BUY", "SELL"):
            raise MainnetWiringError("ORDER_INVALID", self.rail_id)
        o = {k: order.get(k) for k in ("rail_id", "intent_id", "client_id", "strategy_id", "symbol", "side", "reduce_only")}
        if not isinstance(o["intent_id"], str) or not isinstance(o["client_id"], str) or not _CLIENT_ID_RE.fullmatch(o["client_id"]):
            raise MainnetWiringError("ORDER_INVALID", self.rail_id)
        o["notional_usd"] = _money(order.get("notional_usd", "0"), "notional_usd")
        if not o["reduce_only"] and o["notional_usd"] <= 0:
            raise MainnetWiringError("OPENING_NOTIONAL_NOT_POSITIVE", self.rail_id)
        o["max_slippage_bps"] = _money(order.get("max_slippage_bps", fleet.DEFAULT_MAX_SLIPPAGE_BPS), "max_slippage_bps")
        return o

    def _payload_refusal(self, o: Mapping[str, Any], payload: Any, cloid: str) -> Optional[str]:
        if self.style == STYLE_BUNDLE:
            if not isinstance(payload, str) or not _BUNDLE_ID_RE.fullmatch(payload):
                return "BUNDLE_ID_INVALID"
            try:
                if self.transport.bundle_state(payload) is None:
                    return "BUNDLE_UNKNOWN_TO_TRANSPORT"
            except Exception:
                return "BUNDLE_STATE_UNREADABLE"
            return None
        if not isinstance(payload, Mapping):
            return "PAYLOAD_NOT_MAPPING"
        if payload.get("reduce_only") is not o["reduce_only"]:
            return "PAYLOAD_REDUCE_ONLY_MISMATCH"
        if payload.get("cloid") != cloid:
            return "PAYLOAD_CLOID_MISMATCH"
        if str(payload.get("side", "")).upper() != o["side"]:
            return "PAYLOAD_SIDE_MISMATCH"
        if self.style == STYLE_SUBMIT and payload.get("kind", "order") != "order" and not o["reduce_only"]:
            return "PAYLOAD_KIND_NOT_ORDER"
        return None

    def _venue_spec_refusal(self, payload: Any) -> Optional[str]:
        """The transport's own pure builder / validator on the payload (venue grid, lot, tick, min size, cloid form). No I/O."""
        t = self.transport
        try:
            if isinstance(t, HLUniversalTransport):
                if payload.get("kind", "order") == "order":
                    t.order_wire(payload)
            elif isinstance(t, (CexRoutingTransport, CexSignedTransport)):
                leaf = t if isinstance(t, CexSignedTransport) else t.transports.get(payload.get("venue"))
                if leaf is None:
                    return "VENUE_SPEC_REFUSED:NO_TRANSPORT_FOR_VENUE"
                leaf.prepare(payload)
            elif isinstance(t, DeribitV2SignedTransport):
                build_deribit_order_params(payload, t.specs)
            elif isinstance(t, Mt5BridgeTransport):
                build_mt5_command(payload, now_ms=0, specs=t.specs, hedging_account=t.hedging_account, open_ttl_ms=t.open_ttl_ms)
            elif isinstance(t, KalshiRestTransport):
                build_kalshi_order_body(payload)
            elif isinstance(t, PolymarketClobTransport):
                t.build_order(payload)
        except Exception as exc:
            code = getattr(exc, "reason", None) or str(exc) or type(exc).__name__
            return _clean(scrub_text(f"VENUE_SPEC_REFUSED:{code}"), 120)
        return None

    def _payload_notional(self, payload: Any) -> Optional[Decimal]:
        fn = self.binding.payload_notional_usd
        spec = None
        if fn is None and self.rail_id == "MT5_GOLD_FX_BRIDGE" and isinstance(payload, Mapping):
            specs = getattr(self.transport, "specs", None)
            spec = specs.get(payload.get("symbol")) if isinstance(specs, Mapping) else None
        value = _default_payload_notional(self.rail_id, payload, spec=spec) if fn is None else fn(payload)
        if value is None and fn is None:
            return None
        if type(value) is not Decimal or not _in_range(value) or value <= 0:
            raise MainnetWiringError("PAYLOAD_NOTIONAL_NOT_POSITIVE_DECIMAL", self.rail_id)
        return value

    def _ordered_size(self, payload: Any) -> Optional[Decimal]:
        key = RAIL_SIZE_FIELDS.get(self.rail_id)
        if key is None or not isinstance(payload, Mapping):
            return None
        try:
            return _money(payload.get(key), key)
        except MainnetWiringError:
            return None

    def _prepare(self, o: Dict[str, Any]) -> Tuple[Any, str, Optional[Decimal], Optional[str]]:
        """(payload, venue cloid, verified payload notional, refusal). Pure: no transport send path and no durable state touched."""
        cloid = venue_cloid(self.rail_id, o["client_id"])
        try:
            payload = self.binding.payload_builder(MappingProxyType({**o, "venue_cloid": cloid}))
        except Exception as exc:
            return None, cloid, None, f"PAYLOAD_BUILD_FAILED:{type(exc).__name__}"
        refusal = self._payload_refusal(o, payload, cloid)
        if refusal:
            return payload, cloid, None, refusal
        if self.style != STYLE_BUNDLE:
            refusal = self._venue_spec_refusal(payload)
            if refusal:
                return payload, cloid, None, refusal
        if o["reduce_only"]:
            return payload, cloid, None, None
        try:
            notional = self._payload_notional(payload)
        except Exception as exc:
            return payload, cloid, None, f"PAYLOAD_NOTIONAL_UNREADABLE:{getattr(exc, 'code', type(exc).__name__)}"
        if notional is None:
            return payload, cloid, None, "PAYLOAD_NOTIONAL_UNVERIFIABLE"
        allowance = _EXACT.add(Decimal(1), _EXACT.divide(o["max_slippage_bps"], _BPS))
        if notional > _EXACT.multiply(o["notional_usd"], allowance):
            return payload, cloid, notional, "PAYLOAD_NOTIONAL_EXCEEDS_INTENT"
        if self.mode == MODE_LIVE_MAINNET_CANARY and notional > self.policy.max_order_notional_usd:
            return payload, cloid, notional, "CANARY_PAYLOAD_NOTIONAL_ABOVE_CAP"
        return payload, cloid, notional, None

    def _canary_check(self, counted: Decimal) -> Callable[[int, Decimal], Optional[str]]:
        def check(orders: int, session: Decimal) -> Optional[str]:
            if self.mode != MODE_LIVE_MAINNET_CANARY:
                return None
            if orders >= self.policy.max_orders_per_rail:
                return "CANARY_ORDER_COUNT_EXCEEDED"
            if _EXACT.add(session, counted) > self.policy.max_session_notional_usd:
                return "CANARY_SESSION_CAP_EXCEEDED"
            return None
        return check

    def dry_spec_check(self, order: Mapping[str, Any]) -> Dict[str, Any]:
        """PAPER_SHADOW: build and check the payload exactly as live would, never touching a send path or durable state (W1)."""
        try:
            o = self._check_order(order)
            _payload, cloid, notional, refusal = self._prepare(o)
        except MainnetWiringError as exc:
            return {"ok": False, "reasons": [exc.code], "venue_cloid": None, "payload_notional_usd": None}
        return {"ok": refusal is None, "reasons": [refusal] if refusal else [], "venue_cloid": cloid,
                "payload_notional_usd": _dstr(notional) if notional is not None else None}

    def _record(self, o: Mapping[str, Any], outcome: str, detail: Sequence[str], *, sent: bool, path: str,
                payload_notional: Optional[Decimal] = None, cloid: Optional[str] = None,
                filled_notional: Optional[Decimal] = None) -> Dict[str, Any]:
        rec = {"rail_id": self.rail_id, "intent_id": o["intent_id"], "client_id": o["client_id"], "venue_cloid": cloid,
               "reduce_only": o["reduce_only"], "rail_outcome": outcome, "detail": [_clean(d, 120) for d in detail], "sent": sent,
               "path": path, "notional_usd": _dstr(o["notional_usd"]),
               "payload_notional_usd": _dstr(payload_notional) if payload_notional is not None else None,
               "filled_notional_usd": _dstr(filled_notional) if filled_notional is not None else None}
        with self._state_lock:
            self.outcomes[o["intent_id"]] = rec
        return rec

    def _fill_notional(self, payload: Any, ack: Any) -> Optional[Decimal]:
        """A reduction's FILLED USD notional as the venue reports it: filled_notional_usd, or filled_qty x avg_px priced by this rail's
        own payload-notional rule. None when the venue reports no fill or no fill price (FULL then frees no budget, review P2-4)."""
        try:
            if not isinstance(ack, Mapping) or not isinstance(payload, Mapping):
                return None
            if ack.get("filled_notional_usd") is not None:
                value = _money(ack["filled_notional_usd"], "filled_notional_usd")
                return value if value > 0 else None
            key, qty, px = RAIL_SIZE_FIELDS.get(self.rail_id), ack.get("filled_qty"), ack.get("avg_px")
            if key is None or qty is None or px is None or _money(qty, "filled_qty") <= 0 or _money(px, "avg_px") <= 0:
                return None
            return self._payload_notional({**payload, key: _dstr(_money(qty, "filled_qty")), "price": _dstr(_money(px, "avg_px"))})
        except Exception:
            return None

    def _dispatch(self, payload: Any, intent_id: str, *, reduce_only: bool, ordered: Optional[Decimal],
                  prove: bool = False) -> Tuple[str, str, Optional[Decimal]]:
        """The one place a transport's send path is called: (outcome, status, a reduction's venue-reported fill). Never raises."""
        try:
            if self.style in (STYLE_SUBMIT, STYLE_SEND):
                ack = (self.transport.submit if self.style == STYLE_SUBMIT else self.transport.send)(dict(payload))
                outcome, status = _classify_ack(ack, self.style, ordered)
                return outcome, status, self._fill_notional(payload, ack) if reduce_only else None
            with self._state_lock:
                self._bundles[intent_id] = payload
            proof = {}
            if prove and reduce_only and self._minter is not None:
                try:                                      # unproven (raised): the relay judges it as an opening (I9)
                    proof = {"reduction_proof": self._minter.mint(payload)}
                except Exception:
                    proof = {}
            sim = self.transport.simulate(payload, risk_reducing=reduce_only, **proof)
            if not sim.ok:
                return OUTCOME_REJECTED, _clean(f"SIMULATION:{sim.status}:{sim.code}", 96), None
            res = self.transport.send(payload, risk_reducing=reduce_only, **proof)
            if res.status == "SENT":
                return OUTCOME_ACCEPTED, _clean(f"SENT:{res.code}", 96), None      # a relay reports no fill: nothing freed
            if res.status == "SEND_UNCONFIRMED":
                return OUTCOME_UNCONFIRMED, _clean(f"SEND_UNCONFIRMED:{res.code}", 96), None
            return OUTCOME_REJECTED, _clean(f"{res.status}:{res.code}", 96), None
        except Exception as exc:                          # the outcome is unknown: the venue may hold it
            return OUTCOME_UNCONFIRMED, f"TRANSPORT_RAISED:{type(exc).__name__}", None

    def _send(self, o: Dict[str, Any], *, path: str, prove: bool = False) -> Dict[str, Any]:
        """Prepare, durably reserve the canary budget (openings), dispatch once, classify, react to a mismatch. Never raises."""
        payload, cloid, notional, refusal = self._prepare(o)
        if refusal:
            return self._record(o, OUTCOME_BLOCKED, [refusal], sent=False, path=path, payload_notional=notional, cloid=cloid)
        with self._state_lock:
            duplicate = cloid in self._sent_cloids
        if duplicate:
            return self._record(o, OUTCOME_BLOCKED, ["CLOID_ALREADY_SENT_IN_PROCESS"], sent=False, path=path, cloid=cloid)
        if not o["reduce_only"]:
            assert notional is not None
            counted = max(notional, o["notional_usd"])
            refusal = self.state.reserve(self._canary_check(counted), counted)     # W4: durable, before the send
            if refusal:
                return self._record(o, OUTCOME_BLOCKED, [refusal], sent=False, path=path, payload_notional=notional, cloid=cloid)
        with self._state_lock:
            self._sent_cloids.add(cloid)
            if not o["reduce_only"] and self.style != STYLE_BUNDLE and isinstance(payload, Mapping):
                self._open_orders[cloid] = {"venue": payload.get("venue"), "symbol": payload.get("symbol"), "intent_id": o["intent_id"]}
        outcome, status, filled = self._dispatch(payload, o["intent_id"], reduce_only=o["reduce_only"],
                                                 ordered=self._ordered_size(payload), prove=prove)
        rec = self._record(o, outcome, [status], sent=True, path=path, payload_notional=notional, cloid=cloid,
                           filled_notional=filled)
        self._react(outcome, status, path)
        return rec

    def _react(self, outcome: str, status: str, path: str) -> None:
        """A mismatch latches the rail. Only a canary OPENING's mismatch also starts flatten: never an unwind's own (path FLATTEN), never
        a reduction's (path REDUCE_ONLY), never in FULL mode (review P1-2)."""
        if outcome not in self._mismatch or path == "FLATTEN":
            return
        self.halt(f"AUTO_HALT_FIRST_MISMATCH:{outcome}:{status}")
        if path == "LAUNCHER" and self.mode == MODE_LIVE_MAINNET_CANARY:
            try:
                self.flatten(f"AUTO_HALT_FIRST_MISMATCH:{outcome}:{status}")
            except Exception:                             # recorded in last_flatten; the halt latch already holds
                pass

    # ---- the launcher's protocol
    def submit(self, order: Mapping[str, Any]) -> Dict[str, Any]:
        if self.mode not in LIVE_MODES:
            raise PaperModeNeverSends("PAPER_SHADOW_NEVER_SENDS")
        with self._lock:
            try:
                o = self._check_order(order)
            except MainnetWiringError as exc:
                return {"sent": False, "rail_outcome": OUTCOME_BLOCKED, "detail": [exc.code]}
            if not o["reduce_only"]:
                reasons = self.opening_refusals(o["notional_usd"])
                if reasons:
                    return self._record(o, OUTCOME_BLOCKED, reasons, sent=False, path="LAUNCHER")
            rec = self._send(o, path="REDUCE_ONLY" if o["reduce_only"] else "LAUNCHER")
        if rec["rail_outcome"] == OUTCOME_UNCONFIRMED:
            raise SendUnconfirmed(rec["detail"][0] if rec["detail"] else OUTCOME_UNCONFIRMED)
        return dict(rec)

    def reduce(self, order: Mapping[str, Any]) -> Dict[str, Any]:
        """A reduce-only order: never blocked by canary caps, order counts, arming flags or halt latches (W3)."""
        if self.mode not in LIVE_MODES:
            raise PaperModeNeverSends("PAPER_SHADOW_NEVER_SENDS")
        with self._lock:
            try:
                o = self._check_order(order)
            except MainnetWiringError as exc:
                return {"sent": False, "rail_outcome": OUTCOME_BLOCKED, "detail": [exc.code]}
            if not o["reduce_only"]:
                raise MainnetWiringError("REDUCE_PATH_TAKES_REDUCE_ONLY_ONLY", self.rail_id)
            return self._send(o, path="REDUCE_ONLY", prove=True)

    def halt(self, reason: str) -> Dict[str, Any]:
        """Latches this rail in memory and on disk (RAIL_HALT_<rail>, first reason kept, W7) and disarms the transport's openings. A
        position-holding bundle rail's transport is NOT latched (its unwind must still go, W3). No send lock, never raises."""
        clean = _clean(reason) or "unspecified"
        with self._state_lock:
            if not self._halted.is_set():
                self.halt_reason = clean
                self._halted.set()
        actions: List[str] = [self.state.write_halt(self.halt_reason or clean, self._ts())]
        for leaf in _leaf_transports(self.transport):
            disarm = getattr(leaf, "disarm", None)
            if callable(disarm):
                try:
                    disarm()
                    actions.append("TRANSPORT_OPENINGS_DISARMED")
                except Exception as exc:
                    actions.append(f"DISARM_ERROR:{type(exc).__name__}")
        if self.style == STYLE_BUNDLE and self.rail_id in POSITIONLESS_RAILS:
            try:
                self.transport.halt(self.halt_reason or clean)
                actions.append("TRANSPORT_HALTED")
            except Exception as exc:
                actions.append(f"TRANSPORT_HALT_ERROR:{type(exc).__name__}")
        return {"rail_id": self.rail_id, "halted": True, "reason": self.halt_reason, "actions": actions}

    def _unwind_order(self, raw: Any) -> Dict[str, Any]:
        if not isinstance(raw, Mapping) or raw.get("reduce_only") is not True:
            raise MainnetWiringError("UNWIND_ORDER_NOT_REDUCE_ONLY", self.rail_id)
        it = fleet.StrategyIntent(intent_id=raw.get("intent_id"), rail_id=self.rail_id, strategy_id=raw.get("strategy_id", "flatten"),
                                  symbol=raw.get("symbol"), side=raw.get("side"), notional_usd=raw.get("notional_usd", "1"),
                                  proof_gate_passed=False, reduce_only=True)
        return self._check_order(_order_of(it))

    def _cancel_open_order(self, cloid: str, info: Mapping[str, Any]) -> Dict[str, Any]:
        t = self.transport
        if isinstance(t, HLUniversalTransport):
            ans = t.cancel_by_cloid(info.get("venue") or VENUE_HL, info.get("symbol"), cloid)
        elif isinstance(t, (CexRoutingTransport, CexSignedTransport)):
            ans = t.cancel_by_cloid(info.get("venue"), info.get("symbol"), cloid)
        elif isinstance(t, (DeribitV2SignedTransport, KalshiRestTransport, PolymarketClobTransport)):
            ans = t.cancel(cloid)
        else:
            return {"intent_id": info.get("intent_id"), "status": "NO_CANCEL_FOR_MARKET_DEAL"}
        status = ans.get("status") if isinstance(ans, Mapping) else type(ans).__name__
        return {"intent_id": info.get("intent_id"), "status": _clean(str(status), 48)}

    def flatten(self, reason: str) -> Dict[str, Any]:
        """Cancels this rail's tracked openings and every bundle that may be live (remote cancels retried), sends the unwind provider's
        reduce-only orders (never blocked, W3) and, for a positionless bundle rail only, latches the transport. Raises
        FlattenUnwinderMissing at the end when a position-holding rail has no unwind provider (the launcher reports HANDLER_ERROR)."""
        clean = _clean(reason) or "unspecified"
        report: Dict[str, Any] = {"rail_id": self.rail_id, "reason": clean, "cancelled_orders": [], "cancelled_bundles": [],
                                  "unwind": [], "errors": []}
        with self._state_lock:                            # atomic check-and-set, released before any network I/O
            if self._flattening:
                report["errors"].append("FLATTEN_ALREADY_RUNNING")
                return report
            self._flattening = True
        missing = False
        try:
            with self._state_lock:
                open_orders = list(self._open_orders.items())
                bundles = list(self._bundles.items())
            for cloid, info in open_orders:
                try:
                    report["cancelled_orders"].append(self._cancel_open_order(cloid, info))
                    with self._state_lock:
                        self._open_orders.pop(cloid, None)
                except Exception as exc:                  # kept: the next flatten tries again
                    report["errors"].append(f"CANCEL_ERROR:{type(exc).__name__}")
            if self.style == STYLE_BUNDLE:
                for iid, bid in bundles:
                    try:
                        if self.transport.bundle_state(bid) not in _CANCEL_SKIP_STATES:
                            res = self.transport.cancel(bid, clean)
                            report["cancelled_bundles"].append({"intent_id": iid, "status": res.status, "code": res.code})
                    except Exception as exc:
                        report["errors"].append(f"CANCEL_ERROR:{type(exc).__name__}")
            if self.binding.unwind_orders is not None:
                try:
                    raws = list(self.binding.unwind_orders(clean))
                except Exception as exc:
                    raws = []
                    report["errors"].append(f"UNWIND_PROVIDER_RAISED:{type(exc).__name__}")
                for raw in raws:
                    try:
                        o = self._unwind_order(raw)
                    except (MainnetWiringError, ValueError) as exc:
                        report["errors"].append(f"UNWIND_ORDER_REFUSED:{getattr(exc, 'code', type(exc).__name__)}")
                        continue
                    if self.mode in LIVE_MODES:
                        report["unwind"].append(self._send(o, path="FLATTEN", prove=True))
                    else:
                        report["unwind"].append({"intent_id": o["intent_id"], "rail_outcome": "PAPER_NOT_SENT"})
            elif self.rail_id not in POSITIONLESS_RAILS:
                missing = True
                report["errors"].append("NO_UNWIND_PROVIDER_OWNER_UNWINDS_BY_HAND")
            if self.style == STYLE_BUNDLE and self.rail_id in POSITIONLESS_RAILS:
                try:
                    self.transport.halt(clean)
                except Exception as exc:
                    report["errors"].append(f"TRANSPORT_HALT_ERROR:{type(exc).__name__}")
        finally:
            with self._state_lock:
                self._flattening = False
        self.last_flatten = report
        if missing:
            raise FlattenUnwinderMissing(self.rail_id)
        return report

    def posture(self) -> Dict[str, Any]:
        try:
            orders, session = self.state.read()
            budget: Dict[str, Any] = {"orders_sent": orders, "session_notional_usd": _dstr(session), "state_error": None}
        except RailStateError as exc:
            budget = {"orders_sent": None, "session_notional_usd": None, "state_error": exc.code}
        return {"wired": True, "style": self.style, "transport": type(self.transport).__name__, "transport_arm_env": self.arm_env,
                "transport_armed": self.transport_armed, "halted": self.halted, "halt_reason": self.halt_reason, **budget,
                "endpoint_hosts": sorted({u.split("/")[2] for u in self.endpoints if u.count("/") >= 2}),
                "unwind_provider": self.binding.unwind_orders is not None}


def _order_of(it: fleet.StrategyIntent) -> Dict[str, Any]:
    return {"rail_id": it.rail_id, "intent_id": it.intent_id, "client_id": it.client_id, "strategy_id": it.strategy_id,
            "symbol": it.symbol, "side": it.side, "notional_usd": it.notional_usd, "reduce_only": it.reduce_only,
            "max_slippage_bps": it.max_slippage_bps}


# --------------------------------------------------------------------------------------------------------- the runtime
class MainnetFleetRuntime:
    """PAPER_SHADOW / LIVE_MAINNET_CANARY / LIVE_MAINNET_FULL over all 7 rails. Ships PAPER_SHADOW; zero testnet."""

    def __init__(self, state_dir: Any, *, mode: str = MODE_PAPER_SHADOW, bindings: Sequence[RailBinding] = (),
                 canary_policy: Optional[MicroCanaryPolicy] = None, owner_caps_usd: Optional[Mapping[str, Any]] = None,
                 env: Optional[Mapping[str, str]] = None, clock: Optional[Callable[[], Any]] = None,
                 extra_mainnet_hosts: Iterable[str] = (), owner_open_budgets_usd: Optional[Mapping[str, Any]] = None,
                 owner_day_loss_limits_usd: Optional[Mapping[str, Any]] = None) -> None:
        if mode not in RUNTIME_MODES:
            raise MainnetWiringError("MODE_INVALID", f"one of {RUNTIME_MODES} (there is no testnet mode)")
        policy = MicroCanaryPolicy() if canary_policy is None else canary_policy
        if not isinstance(policy, MicroCanaryPolicy):
            raise MainnetWiringError("CANARY_POLICY_INVALID")
        if isinstance(bindings, (str, bytes)) or not isinstance(bindings, (list, tuple)):
            raise MainnetWiringError("BINDINGS_NOT_A_LIST")
        self.mode = mode
        self.tier = MODE_TIERS[mode]
        self.policy = policy
        self._env: Mapping[str, str] = os.environ if env is None else env
        self._clock = clock
        self.extra_mainnet_hosts = owner_hosts(extra_mainnet_hosts)
        caps: Dict[str, Any] = {}
        for rail, cap in dict(owner_caps_usd or {}).items():
            if rail not in RAIL_STYLES:
                raise MainnetWiringError("CAP_FOR_UNKNOWN_RAIL", _clean(rail))
            caps[rail] = _money(cap, f"cap[{rail}]")
        if mode != MODE_LIVE_MAINNET_FULL:                       # canary (and its paper preview): the canary session cap per rail
            caps = {r: min(caps.get(r, policy.max_session_notional_usd), policy.max_session_notional_usd) for r in RAIL_STYLES}
        launcher_mode = fleet.MODE_SHADOW_DRY_RUN if mode == MODE_PAPER_SHADOW else fleet.MODE_LIVE_OWNER_ARMED
        self.launcher = fleet.UniversalFleetLauncher(state_dir, mode=launcher_mode, venue_caps_usd=caps, env=self._env, clock=clock,
                                                     full_mode=mode == MODE_LIVE_MAINNET_FULL,
                                                     open_budget_usd=owner_open_budgets_usd,
                                                     day_loss_limit_usd=owner_day_loss_limits_usd)
        self.handlers: Dict[str, MainnetRailHandler] = {}
        self.wiring: Dict[str, Dict[str, Any]] = {}
        for b in bindings:
            if not isinstance(b, RailBinding):
                raise MainnetWiringError("BINDING_INVALID")
            if b.rail_id in self.handlers:
                raise MainnetWiringError("RAIL_WIRED_TWICE", b.rail_id)
            self.wiring[b.rail_id] = assert_mainnet_transport(b.rail_id, b.transport, mode=mode, extra_hosts=self.extra_mainnet_hosts)
            self.handlers[b.rail_id] = MainnetRailHandler(b, mode=mode, policy=policy, env=self._env, state_dir=state_dir,
                                                          clock=clock)
        for rail in fleet.VENUE_RAILS:
            if rail in self.handlers:
                self.launcher.register_rail(rail, self.handlers[rail])
        self._cycle_lock = threading.Lock()

    # ---- cycles
    def run_cycle(self, intents: Sequence[fleet.StrategyIntent]) -> Dict[str, Any]:
        if isinstance(intents, (str, bytes)) or not isinstance(intents, (list, tuple)):
            raise TypeError("intents must be a list of StrategyIntent")
        for it in intents:
            if not isinstance(it, fleet.StrategyIntent):
                raise TypeError("every intent must be a StrategyIntent")
        with self._cycle_lock:
            if self.mode == MODE_PAPER_SHADOW:
                return self._paper_cycle(list(intents))
            return self._live_cycle(list(intents))

    def _base_report(self) -> Dict[str, Any]:
        return {"module": MODULE_ID, "mode": self.mode, "tier": self.tier, "live_order_capable": LIVE_ORDER_CAPABLE,
                "strict_mainnet_only": STRICT_MAINNET_ONLY, "testnet_allowed": TESTNET_ALLOWED, "canary_policy": self.policy.to_dict()}

    def _ts(self) -> str:
        """UTC timestamp for the runtime's own journal records, from the same clock the launcher uses (naive ISO, microseconds)."""
        try:
            dt = self._clock() if self._clock is not None else datetime.now(timezone.utc)
            if not isinstance(dt, datetime) or dt.tzinfo is None:
                raise ValueError("clock must return an aware datetime")
        except Exception:
            dt = datetime.now(timezone.utc)
        return dt.astimezone(timezone.utc).replace(tzinfo=None).isoformat(timespec="microseconds")

    def _paper_cycle(self, intents: List[fleet.StrategyIntent]) -> Dict[str, Any]:
        launcher_rep = self.launcher.run_cycle(intents)                     # SHADOW_DRY_RUN: no handler is ever called
        spec_checks: Dict[str, Any] = {}
        for it in intents:
            h = self.handlers.get(it.rail_id)
            spec_checks[it.intent_id] = h.dry_spec_check(_order_of(it)) if h else {"ok": False, "reasons": ["RAIL_NOT_WIRED"]}
        return {**self._base_report(), "launcher": launcher_rep, "spec_checks": spec_checks, "decisions": launcher_rep["decisions"],
                "live_capital_at_risk_usd": "0"}

    def _live_cycle(self, intents: List[fleet.StrategyIntent]) -> Dict[str, Any]:
        ordered = sorted(intents, key=lambda i: (fleet.VENUE_RAILS.index(i.rail_id), i.intent_id))
        seen: Set[str] = set()
        pre_blocked: List[Dict[str, Any]] = []
        openings: List[fleet.StrategyIntent] = []
        reductions: List[fleet.StrategyIntent] = []
        for it in ordered:
            if it.intent_id in seen:
                pre_blocked.append(self._blocked(it, ["DUPLICATE_INTENT_ID_IN_BATCH"]))
                continue
            seen.add(it.intent_id)
            (reductions if it.reduce_only else openings).append(it)
        reduced = [self._reduce(it, self._ts()) for it in reductions]   # BEFORE any opening is admitted (review P1-3)
        if self.launcher.full_mode:              # FULL budget: only venue-reported fills, freed after EVERY reduction is sent (P2-2/4)
            for d in reduced:
                if d.get("filled_notional_usd") is not None:
                    d["open_budget"] = self.launcher.record_reduction(d["rail_id"], d["symbol"], d["filled_notional_usd"])
        admitted: List[fleet.StrategyIntent] = []
        reserved: Dict[str, Tuple[int, Decimal]] = {}
        for it in openings:
            h = self.handlers.get(it.rail_id)
            if h is None:
                pre_blocked.append(self._blocked(it, ["RAIL_NOT_WIRED"]))
                continue
            n, amt = reserved.get(it.rail_id, (0, Decimal(0)))
            reasons = h.opening_refusals(it.notional_usd, reserved_orders=n, reserved_notional=amt)
            if reasons:
                pre_blocked.append(self._blocked(it, reasons))
                continue
            reserved[it.rail_id] = (n + 1, _EXACT.add(amt, it.notional_usd))
            admitted.append(it)
        launcher_rep = self.launcher.run_cycle(admitted)
        decisions: List[Dict[str, Any]] = []
        for d in launcher_rep["decisions"]:
            h = self.handlers.get(d["rail_id"])
            handled = d["status"] in ("DISPATCHED", "DISPATCH_ERROR_UNCONFIRMED") or "BLOCKED_AT_HANDLER" in d["live_block_reasons"]
            rec = h.outcomes.get(d["intent_id"]) if h and handled else None
            decisions.append({**d, "path": "LAUNCHER", "rail_outcome": rec["rail_outcome"] if rec else None,
                              "rail_detail": rec["detail"] if rec else [],
                              "payload_notional_usd": rec["payload_notional_usd"] if rec else None})
        decisions += pre_blocked
        decisions += reduced
        at_risk = Decimal(0)
        for d in decisions:
            if not d.get("reduce_only") and d.get("rail_outcome") in _AT_RISK_OUTCOMES:
                amount = _money(d["notional_usd"], "notional_usd")
                if d.get("payload_notional_usd") is not None:
                    amount = max(amount, _money(d["payload_notional_usd"], "payload_notional_usd"))
                at_risk = _EXACT.add(at_risk, amount)
        journal_error = None
        try:
            self.launcher.journal.append("MAINNET_RUNTIME_CYCLE", {
                "mode": self.mode, "decisions": [{k: d.get(k) for k in ("intent_id", "rail_id", "status", "rail_outcome", "path")}
                                                 for d in decisions],
                "live_capital_at_risk_usd": _dstr(at_risk)}, launcher_rep["ts_utc"])
        except fleet.FleetJournalError as exc:
            journal_error = exc.code
        rails: Dict[str, Any] = {}
        for rail in fleet.VENUE_RAILS:
            handler = self.handlers.get(rail)
            rails[rail] = handler.posture() if handler is not None else {"wired": False}
        return {**self._base_report(), "launcher": launcher_rep, "decisions": decisions, "rails": rails,
                "live_capital_at_risk_usd": _dstr(at_risk), "runtime_journal_error": journal_error}

    @staticmethod
    def _blocked(it: fleet.StrategyIntent, reasons: List[str]) -> Dict[str, Any]:
        return {"intent_id": it.intent_id, "rail_id": it.rail_id, "strategy_id": it.strategy_id, "symbol": it.symbol, "side": it.side,
                "notional_usd": _dstr(it.notional_usd), "reduce_only": it.reduce_only, "client_id": it.client_id, "path": "RUNTIME_GATE",
                "status": "BLOCKED", "live_block_reasons": list(reasons), "would_dispatch_live": False, "rail_outcome": None,
                "rail_detail": [], "payload_notional_usd": None}

    def _reduce(self, it: fleet.StrategyIntent, ts: str) -> Dict[str, Any]:
        """W3: a reduction goes whatever the arming, caps or halts; only a proven earlier dispatch, LIVE_LOCKED_RAILS or unwired
        rail stops it."""
        if it.rail_id in fleet.LIVE_LOCKED_RAILS:
            return self._blocked(it, [f"RAIL_LIVE_LOCKED:{fleet.LIVE_LOCKED_RAILS[it.rail_id]}"])
        h = self.handlers.get(it.rail_id)
        if h is None:
            return self._blocked(it, ["RAIL_NOT_WIRED"])
        if self.launcher.journal.was_dispatched(it.intent_id) or it.intent_id in self.launcher._fallback_dispatched:
            return self._blocked(it, ["DUPLICATE_INTENT_ID_ALREADY_DISPATCHED"])
        order = _order_of(it)
        write_ahead = "OK"
        try:
            self.launcher.journal.append("LIVE_DISPATCH_INTENT", {**order, "path": "MAINNET_REDUCE_ONLY"}, ts,
                                         lock_timeout_s=fleet.JOURNAL_LOCK_TIMEOUT_S, require_new_intent=it.intent_id)
        except fleet.FleetJournalError as exc:
            if exc.code == "DUPLICATE_INTENT_ID_ALREADY_DISPATCHED":
                return self._blocked(it, [exc.code])
            write_ahead = f"WRITE_AHEAD_FAILED:{exc.code}"
            self.launcher._fallback_dispatched.add(it.intent_id)
        rec = h.reduce(order)
        try:
            self.launcher.journal.append("LIVE_DISPATCH_RESULT", {"intent_id": it.intent_id, "client_id": it.client_id,
                                                                  "status": rec["rail_outcome"], "path": "MAINNET_REDUCE_ONLY"}, ts,
                                         lock_timeout_s=fleet.JOURNAL_LOCK_TIMEOUT_S)
        except fleet.FleetJournalError:
            pass
        status = ("DISPATCH_ERROR_UNCONFIRMED" if rec["rail_outcome"] == OUTCOME_UNCONFIRMED
                  else ("DISPATCHED" if rec["sent"] else "BLOCKED"))
        return {"intent_id": it.intent_id, "rail_id": it.rail_id, "strategy_id": it.strategy_id, "symbol": it.symbol, "side": it.side,
                "notional_usd": _dstr(it.notional_usd), "reduce_only": True, "client_id": it.client_id, "path": "REDUCE_ONLY",
                "status": status, "live_block_reasons": [] if rec["sent"] else rec["detail"],
                "would_dispatch_live": rec["sent"], "rail_outcome": rec["rail_outcome"], "rail_detail": rec["detail"],
                "payload_notional_usd": None, "write_ahead": write_ahead,
                "filled_notional_usd": rec.get("filled_notional_usd") if rec["sent"] else None}

    # ---- halt and status
    def emergency_global_halt(self, reason: str) -> Dict[str, Any]:
        """Launcher latch + GLOBAL_HALT file, then halt() and flatten() on EVERY wired rail, unconditionally. Never raises."""
        try:
            rep = self.launcher.emergency_global_halt(reason)
        except Exception as exc:                                         # pragma: no cover - the launcher never raises here
            rep = {"halt_latched": False, "launcher_error": type(exc).__name__, "rails": {}}
            for rail, h in self.handlers.items():
                row = {"halt": "DISPATCHED", "flatten": "DISPATCHED"}
                try:
                    h.halt(reason)
                except Exception as e:
                    row["halt"] = f"HANDLER_ERROR:{type(e).__name__}"
                try:
                    h.flatten(reason)
                except Exception as e:
                    row["flatten"] = f"HANDLER_ERROR:{type(e).__name__}"
                rep["rails"][rail] = row
        wired = [r for r in fleet.VENUE_RAILS if r in self.handlers]
        rep["wired_rails"] = wired
        rep["unwired_rails"] = [r for r in fleet.VENUE_RAILS if r not in self.handlers]
        rep["flatten_reports"] = {r: h.last_flatten for r, h in self.handlers.items()}
        rep["runtime_mode"] = self.mode
        rails_rep = rep.get("rails") if isinstance(rep.get("rails"), Mapping) else {}

        def _rail_reduced(r: str) -> bool:
            row = rails_rep.get(r)
            fl_rep = rep["flatten_reports"].get(r)
            if not (isinstance(row, Mapping) and row.get("flatten") == "DISPATCHED" and isinstance(fl_rep, Mapping)):
                return False
            if fl_rep.get("errors"):
                return False
            unwind = fl_rep.get("unwind", ())
            return isinstance(unwind, (list, tuple)) and all(
                isinstance(u, Mapping) and u.get("rail_outcome") == OUTCOME_ACCEPTED for u in unwind
            )

        reduced = self.mode in LIVE_MODES and bool(wired) and all(_rail_reduced(r) for r in wired)
        rep["positions_reduced"] = reduced
        if not reduced:
            rep["flatten_warning"] = ("NO RAIL FLATTENED" if not wired or self.mode not in LIVE_MODES
                                      else "NO RAIL FLATTENED: WIRED RAIL FLATTEN FAILED OR MISSING")
        return rep

    def status(self) -> Dict[str, Any]:
        rails: Dict[str, Any] = {}
        for rail in fleet.VENUE_RAILS:
            h = self.handlers.get(rail)
            if h is None:
                rails[rail] = {"wired": False, "style": RAIL_STYLES[rail]}
                continue
            row = h.posture()
            row["live_gate_reasons"] = h.opening_refusals(Decimal(0)) if self.mode in LIVE_MODES else ["PAPER_MODE_NEVER_SENDS"]
            rails[rail] = row
        mode_env = self._env.get(MAINNET_MODE_ENV) if hasattr(self._env, "get") else None
        return {**self._base_report(), "mainnet_mode_env": mode_env if isinstance(mode_env, str) else None,
                "mainnet_mode_env_matches": mode_env == self.mode, "rails": rails, "launcher": self.launcher.status()}


# --------------------------------------------------------------------------------------------------------- CLI
def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="python -m apex.live.mainnet_fleet_wiring",
                                description="Mainnet fleet wiring: status, read-only mainnet spec probe, emergency halt. "
                                            "Defaults to --mode paper with the network off; there is no testnet mode.")
    p.add_argument("--status", action="store_true", help="print the runtime status (the default action)")
    p.add_argument("--probe-mainnet-specs", action="store_true", help="read-only public spec probe of the 7 venue groups")
    p.add_argument("--mode", choices=sorted(CLI_MODES), default="paper")
    p.add_argument("--allow-network", action="store_true", help="let the probe reach the mainnet hosts (default: off)")
    p.add_argument("--emergency-halt", metavar="REASON", default=None, help="latch the global halt and flatten every wired rail")
    p.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    p.add_argument("--polymarket-token-id", action="append", default=[], help="a Polymarket token id to probe (repeatable)")
    args = p.parse_args(argv)
    mode = CLI_MODES[args.mode]
    out: Dict[str, Any] = {"module": MODULE_ID, "mode": mode, "allow_network": bool(args.allow_network)}
    code = 0
    if args.emergency_halt is not None:
        halt = MainnetFleetRuntime(args.state_dir, mode=mode).emergency_global_halt(args.emergency_halt)
        out["emergency_halt"] = halt
        halt_file = halt.get("global_halt_file") if isinstance(halt, Mapping) else None
        if not (isinstance(halt_file, Mapping) and halt_file.get("written") is True):
            code = 1                                      # the latch is in memory only: the owner must know (review P1-6)
        elif not halt.get("positions_reduced"):
            sys.stderr.write(f"WARNING: {halt.get('flatten_warning', 'NO RAIL FLATTENED')}\n")
            code = 2                                      # GLOBAL_HALT written, but wired_rails empty or flatten failed
    if args.probe_mainnet_specs:
        probe = MainnetSpecProbe(StrictMainnetHttpClient(allow_network=bool(args.allow_network)),
                                 polymarket_token_ids=tuple(args.polymarket_token_id))
        report = probe.probe_all()
        out["probe"] = report.to_dict()
        if not report.ok and code == 0:
            code = 1
    if args.status or (args.emergency_halt is None and not args.probe_mainnet_specs):
        out["status"] = MainnetFleetRuntime(args.state_dir, mode=mode).status()
    sys.stdout.write(json.dumps(out, sort_keys=True, indent=2, default=str) + "\n")
    return code


__all__ = [
    "LIVE_ORDER_CAPABLE", "STRICT_MAINNET_ONLY", "TESTNET_ALLOWED", "MODE_PAPER_SHADOW", "MODE_LIVE_MAINNET_CANARY",
    "MODE_LIVE_MAINNET_FULL", "RUNTIME_MODES", "MAINNET_MODE_ENV", "HARD_MAX_CANARY_ORDER_USD", "MicroCanaryPolicy", "RailBinding",
    "MainnetRailHandler", "MainnetFleetRuntime", "MainnetWiringError", "RailStateError", "DurableRailState", "PaperModeNeverSends",
    "SendUnconfirmed", "FlattenUnwinderMissing", "venue_cloid", "transport_arm_env", "transport_urls", "assert_mainnet_transport",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
