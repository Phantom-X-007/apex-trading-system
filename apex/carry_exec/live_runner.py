"""Stage 2 live cross-venue carry runner: the multi-coin Hyperliquid perp <-> Binance spot pair executor as one daemon, disarmed by default.

It wraps, never re-implements: executor.PairExecutor (journal, replay, reconcile, the pass loop), engine (the pure decision, the
GREEN/AMBER/RED/BLACK margin defense, the caps), ws_book_cache.BookCache (zero-round-trip books) and gate.production_grant() (the owner's
production gate). What it adds is the mode a run is in, the boot reconciliation, the fleet-wide kill switch and the status telemetry.

Modes (MODES; CLI --mode paper|canary|live)
  PAPER_SHADOW         the default. $0 live risk: every pass reads the venues, runs the whole engine (caps, margin defense, funding stop,
                       book freshness, the cache's books) and journals what it WOULD send to shadow_decisions.jsonl; nothing is sent. Two
                       locks: PairExecutor.run_pass(send=False), and venue legs wrapped in ShadowLeg, whose send() never reaches a venue.
                       It refuses a state folder whose journal is a live book (intent or production records), and its lookup()
                       answers UNKNOWN, so a paper run never settles a real pending order as unsent.
  LIVE_MAINNET_CANARY  STRICT_MAINNET_ONLY: the production hosts, only through gate.production_grant(). The book is capped at
                       CANARY_CAP_USDC (5,000, the Day-1 pilot) and every opening clip at CANARY_CLIP_CEILING_USDC, whatever the config
                       or the ARMED record say (the tighter wins), and a CapGuardLeg refuses any opening lead above it at the send.
  LIVE_MAINNET_FULL    up to min(ARMED cap, gate.PRODUCTION_HARD_CAP_USDC), and only while gate.production_open() AND the owner's Ed25519
                       signed ARMED record verifies AND the env opt-in (gate.OPT_IN_ENV) holds. Anything less is reduce-only.
  In this build gate.LIVE_ORDER_CAPABLE is False, so production_grant() refuses and a live mode does not start: the runner is written,
  tested against the deterministic simulator, and waits for the owner's Lane B promotion (flipping the gate constant, pinning the owner's
  arming key and registering this module in tests/test_live_reachability.py).

State transitions of one run
  construct  resolve_posture(): PAPER_SHADOW, or a production grant -> (reduce_only | canary caps | full caps); refusal raises GateRefused.
  start      the state lock, the journal replayed, the baseline taken on a first start (PairExecutor.start), then reconcile_on_boot().
  boot       reconcile_on_boot() compares the journal's book (baseline + every pair) with what Binance and Hyperliquid hold now:
               match                 -> boot_ok: openings may go (subject to every other check)
               drift                 -> a durable HALT file (the owner clears it, after REBASELINE if the drift is foreign) and a
                                        BOOT_RECONCILE_DRIFT journal event; the DRIFT HOLD starts (R7). Every leg the journal holds
                                        beyond the venue is clamped to the venue (venue_clamp: journal-only legs are closed) once
                                        two reads at least one pass apart agree on the venue legs (the first only proposes it,
                                        drift_hold["clamp"]); then a BOOT_DRIFT_CLAMP record replay applies, with a seq past any a
                                        lost backlog used. Reductions, unwinds and FLATTEN still go; while a clamp is unconfirmed,
                                        none on that coin beyond what the last read shows
               venue unread, pending -> reduce-only until a later pass reconciles cleanly (pending intents are looked up first). An
                                        answer missing its assetPositions / balances list is unread (DataError), never flat
  drift hold the boot check re-runs every pass while it holds. HALT that could not be written is retried every pass; the hold lifts
             only once HALT was SEEN, is gone again, the boot check is clean and no clamp is pending (the owner reconciled:
             REBASELINE for foreign holdings, then HALT removed). DRIFT_HOLD_CLEARED is journaled; a drift or clamp record without one
             rebuilds the hold at the next start (drift_hold_from_journal), with HALT written again if missing.
  pass       flags = the executor's own (HALT, FLATTEN, ARMED re-verified every pass) OR GLOBAL_HALT OR not boot_ok OR reduce-only
             posture; the engine decides; live modes send, paper journals; the status file is rewritten atomically.
Invariants
  R1 PAPER_SHADOW sends nothing, ever: zero calls reach a venue's send() (ShadowLeg) and run_pass never executes (send=False).
  R2 GLOBAL_HALT, HALT and FLATTEN are honoured in every mode, and never block a reduction: they set engine flags, and the engine
     places reductions, unwinds and FLATTEN before anything that blocks openings (engine.decide).
  R3 RED/BLACK margin defense deleverages in every live posture, the disarmed (reduce-only) one included: a reduce-only grant blocks
     openings only (engine.open_blockers), never engine.desired_qty's trims.
  R4 no opening before a clean boot reconciliation; no opening clip above the posture's clip cap (CapGuardLeg, defense in depth).
  R5 the status file holds no key, secret or account address: names only, and every value of a gate.ENV_KEYS variable is scrubbed.
  R6 a journal that cannot be written (journal_fault: disk full, quota, I/O error, read-only volume, a file held open) never stops the
     runner and never lets an order add exposure: the run drops to JOURNAL-LESS REDUCE-ONLY (flags.reduce_only; CapGuardLeg refuses any
     Binance buy or HL sell), so margin defense (RED/BLACK), FLATTEN, funding stops and re-hedge reductions still go. The unwritten
     records wait in memory, in order, and are written first by the next write that succeeds (each pass probes); then a
     JOURNAL_RESUMED event lands and the reduce-only drop lifts. One alert line when it drops, one when it resumes; status "journal".
     Any other OSError (a missing folder, a bad handle: a bug) still stops the run.
  R7 after boot drift nothing that adds exposure leaves until the owner reconciles (N-001): while the boot check is not clean or the
     drift hold stands, CapGuardLeg refuses every Binance buy and HL sell (whatever its role), so a journal older than the venues can
     never grow the short or buy spot; and no reduction is sized off a leg the venue does not hold (venue_clamp only moves a leg
     toward zero, never away: holdings beyond the journal stay drift, for the owner's REBASELINE).
Failure modes
  crash      the journal is fsync'd before every send (executor); a restart replays it, looks up every unanswered client id, and boots
             through reconcile_on_boot again. Disconnect or stale book: the engine prices no order off a stale book (engine.fresh).
  partial    the engine hedges or unwinds the excess leg of a partial fill (engine._resolve); the boot check skips coins still pending.
  telemetry  a status write or a lock heartbeat that fails is logged once and the pass goes on (it is a view).
  disk full  journal-less reduce-only (R6). The in-memory book stays exact and its client ids are never re-sent in this process. A crash
             before the backlog is written restarts from an older journal (NF-1: the old book's re-hedge sold 3 SOL short on an
             account a journal-less FLATTEN had left flat, 141 orders in 12 passes): the boot check finds the drift (HALT; an empty
             HALT file when even that cannot be written), clamps the replayed legs to the venues' (venue_clamp) and holds (R7), so
             the restart sends nothing for legs already closed and nothing that adds exposure. What is still sent is bounded at the
             venue: an HL buy is reduce-only, a Binance sell is capped by the coins held above the baseline (engine.bn_sellable). A
             re-derived client id is NOT always refused at the venue: Binance spot rejects a duplicate newClientOrderId only while
             the earlier order is still open (binance_spot.py header), so a re-sent IOC may execute again; it is still a sell capped
             by the holdings above the baseline. A restart on a still-full disk starts journal-less as well: the state lock's
             directory entry suffices, and its modification time is its heartbeat (an empty lock younger than lock_stale_ms is held).
  lock lost  every heartbeat first reads the lock back (reads work on a full disk): a lock that is gone or carries another
             runner's token (or, unparseable, is another file: executor.lock_ident, which an inode number reused by ext4 does not
             fool) means a second runner took the state folder over. This one sends
             nothing more and exits (LockLost, ALERT LOCK LOST); it never writes that runner's journal or status. Nothing restarts
             it, so the loss, and every state fault that concerns the lock (a heartbeat or stamp the volume refused), also goes to the
             owner's phone (phone_alert, wired by the CLI): once per loss or fault episode, from a background thread started after
             the stop is already in force, so the alert never blocks or delays it.
  stamp race the heartbeat stamp opens the lock once, proves it is this runner's on that handle (its token in the bytes read there,
             or executor.lock_ident of os.fstat equal to the recorded one) and stamps the same handle (os.utime(fd) where
             os.supports_fd has it: POSIX). A takeover between the check and the stamp then stamps at most this runner's own
             unlinked file, never the new holder's, and the next check reports LockLost. Windows has no descriptor utime: the stamp
             goes by path while the checked handle is held open; Python opens it without FILE_SHARE_DELETE, so a takeover's unlink or
             replace of that file is refused until the handle closes. The residual window (a rename onto the path by a writer that
             ignores the share mode) is documented, not closed by construction.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import errno
import hashlib
import json
import os
import sys
import threading
import time
from dataclasses import asdict, dataclass, replace
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from apex import fsutil
from apex.fund import carry_forward_book as cfb

from . import engine as E
from . import executor as X
from . import gate
from . import ws_book_cache as W

LIVE_ORDER_CAPABLE = False
STRICT_MAINNET_ONLY = True                      # a live mode runs on the production hosts only, never a testnet, never a fallback
EXECUTION_MODE = "PAPER_SHADOW_DEFAULT_DISARMED"

PAPER_SHADOW, LIVE_MAINNET_CANARY, LIVE_MAINNET_FULL = "PAPER_SHADOW", "LIVE_MAINNET_CANARY", "LIVE_MAINNET_FULL"
MODES = (PAPER_SHADOW, LIVE_MAINNET_CANARY, LIVE_MAINNET_FULL)
CLI_MODES = {"paper": PAPER_SHADOW, "canary": LIVE_MAINNET_CANARY, "live": LIVE_MAINNET_FULL}
CANARY_CAP_USDC = gate.PILOT_CAP_USDC           # 5,000: the whole canary book
CANARY_CLIP_CEILING_USDC = gate.PILOT_CAP_USDC  # and no single opening clip above it either
CLIP_SIZING_BAND = Decimal("0.02")              # config clips sized this far under the guard's strict ceiling: the engine
                                                # values a clip at the Binance mid / fx, the guard at the lead's own price
                                                # (HL mid with its basis, <= 100 bp in production; Binance touch, <= 30 bp)

STATUS_NAME = "carry_live_status.json"
DEFAULT_STATUS_PATH = Path("state/paper") / STATUS_NAME
DEFAULT_GLOBAL_HALT = Path("state/paper/GLOBAL_HALT")
GLOBAL_HALT = "GLOBAL_HALT"
SHADOW_JOURNAL = "shadow_decisions.jsonl"
DEFAULT_STATE_DIRS = {PAPER_SHADOW: Path("state/carry_live/paper"), LIVE_MAINNET_CANARY: Path("state/carry_live/production"),
                      LIVE_MAINNET_FULL: Path("state/carry_live/production")}
JOURNAL_FAULT_ERRNOS = frozenset(n for n in (errno.ENOSPC, getattr(errno, "EDQUOT", None), errno.EIO, errno.EROFS, errno.EFBIG)
                                  if n is not None)
JOURNAL_FAULT_WINERRORS = frozenset({112, 39, 32, 33})   # disk full, handle disk full, sharing / lock violation (a file held open)
# R6 backlog bound: events no replay reads (engine.apply_event reads only BROKEN and MARGIN_DEFENSE_BLACK) that a journal-less run
# repeats every pass. At most BACKLOG_REPEAT_KEEP identical copies (all fields but "wall") are held, and at most BACKLOG_DROPPABLE_MAX of
# them in all; the rest are counted, not held, and the counts land in JOURNAL_RESUMED. Intent, outcome, clip, clip_end, baseline, start
# and every other record are always held.
BACKLOG_COALESCE_EVENTS = frozenset({"INVARIANT", "DUPLICATE_ID_REFUSED", "I2_BREACH", "NEUTRALIZE_FALLBACK", "FUNDING_STOP",
                                     "MARGIN_DEFENSE_RED"})
BACKLOG_REPEAT_KEEP = 3
BACKLOG_DROPPABLE_MAX = 500
BOOT_DEFAULT_STEP = Decimal("1e-8")             # the boot check's tolerance when a venue's lot step cannot be read
REDACTED = "[REDACTED]"
_MIN_SECRET_LEN = 6
LOCK_FAULT_PREFIX = "state lock"                # _state_fault places that concern the lock: they reach the phone too
FD_UTIME = os.utime in os.supports_fd           # stamp through the checked handle (POSIX); False on Windows: by path, handle held
AlertFn = Callable[[str, str], Any]             # (text, notice id) -> anything; must not need the caller to wait


def phone_alert(text: str, nid: str) -> bool:
    """The repo's real-money phone path, not a new one: mainnet's durable outbox (apex.live.mainnet.notice, deduplicated by id while it
    waits, retried by every mainnet pass and by the hourly hl_status.alert -> _flush_mainnet_outbox), then one immediate flush through
    hl_status.popup (ntfy, with alert_config.ntfy_headers' access token). When the outbox cannot be written: one direct strict popup.
    Both modules are already in tests/test_live_reachability.py's live graph (apex/live/mainnet.py is an entry point and imports
    hl_status.popup), so this adds no module to it. Never raises, prints nothing: the topic URL and its token never pass through here."""
    try:
        from apex.live import mainnet
        queued = bool(mainnet.notice(text, nid))
    except Exception:
        queued = False
    if queued:
        try:
            mainnet.flush_outbox()
        except Exception:
            pass
        return True
    try:
        from apex.hl_status import popup
        popup(text, strict=True)
        return True
    except Exception:
        return False


# ------------------------------------------------------------------------------------------------ posture
@dataclass(frozen=True)
class Posture:
    """What a run may do. sends: orders leave the process at all (False in PAPER_SHADOW). reduce_only: openings blocked."""
    mode: str
    sends: bool
    reduce_only: bool
    cap_usdc: Decimal = Decimal(0)
    pair_cap_usdc: Decimal = Decimal(0)
    clip_cap_usdc: Decimal = Decimal(0)
    reasons: Tuple[str, ...] = ()
    grant: Optional[gate.Grant] = None

    def to_json(self) -> Dict[str, Any]:
        return {"mode": self.mode, "sends": self.sends, "reduce_only": self.reduce_only, "cap_usdc": str(self.cap_usdc),
                "pair_cap_usdc": str(self.pair_cap_usdc), "clip_cap_usdc": str(self.clip_cap_usdc), "reasons": list(self.reasons),
                "stage": None if self.grant is None else self.grant.stage}


GrantFn = Callable[[Mapping[str, str], Path, int, bool], gate.Grant]


def resolve_posture(mode: str, env: Mapping[str, str], state_dir: Path, wall_ms: int,
                    grant_fn: Optional[GrantFn] = None) -> Posture:
    """The posture a run starts in. Live modes ask gate.production_grant (GateRefused propagates: the start is refused) and come back
    reduce-only whenever the grant is, or (FULL) whenever production_open() or the env opt-in does not hold."""
    if mode not in MODES:
        raise gate.GateRefused(f"unknown mode {mode!r}; one of {', '.join(MODES)}")
    if mode == PAPER_SHADOW:
        return Posture(PAPER_SHADOW, sends=False, reduce_only=False, reasons=("paper shadow: decisions are journaled, nothing is sent",))
    fn = grant_fn or gate.production_grant
    grant = fn(env, Path(state_dir), int(wall_ms), True)
    if not isinstance(grant, gate.Grant) or grant.env != gate.PRODUCTION:
        raise gate.GateRefused("STRICT_MAINNET_ONLY: a live mode needs a production grant")
    why: List[str] = []
    if grant.reduce_only:
        why.append(grant.why or "the grant is reduce-only")
    if mode == LIVE_MAINNET_FULL:
        if not gate.production_open():
            why.append("gate.production_open() is False")
        if not gate.opted_in(env):
            why.append(f"{gate.OPT_IN_ENV} is not set to the opt-in phrase")
    if grant.cap_usdc <= 0 or grant.pair_cap_usdc <= 0:
        why.append("the ARMED caps are zero")
    if why:
        return Posture(mode, sends=True, reduce_only=True, reasons=tuple(why) + ("reductions, unwinds and FLATTEN only",), grant=grant)
    if mode == LIVE_MAINNET_CANARY:
        cap = min(grant.cap_usdc, CANARY_CAP_USDC, gate.PRODUCTION_HARD_CAP_USDC)
        pair = min(grant.pair_cap_usdc, cap)
        clip = min(pair, CANARY_CLIP_CEILING_USDC)
        return Posture(mode, True, False, cap, pair, clip, (f"canary: book <= {cap} USDC, clip <= {clip} USDC",), grant)
    cap = min(grant.cap_usdc, gate.PRODUCTION_HARD_CAP_USDC)
    pair = min(grant.pair_cap_usdc, cap)
    return Posture(mode, True, False, cap, pair, pair, (f"full: book <= {cap} USDC (ARMED stage {grant.stage})",), grant)


def config_for(cfg: E.Config, posture: Posture) -> E.Config:
    """The engine config this posture runs: paper on the testnet-env checks; live on production's, with the caps clamped to the posture."""
    if not posture.sends:
        return replace(cfg, env=gate.TESTNET)
    out = replace(cfg, env=gate.PRODUCTION)
    if posture.reduce_only:
        return out
    total = min(out.total_cap_usdc, posture.cap_usdc)
    pair = min(out.pair_cap_usdc, posture.pair_cap_usdc, total)
    clip = min(out.clip_usdc, (posture.clip_cap_usdc / (1 + CLIP_SIZING_BAND)).quantize(Decimal("0.01"), rounding=ROUND_FLOOR), pair)
    return replace(out, total_cap_usdc=total, pair_cap_usdc=pair, clip_usdc=clip, min_clip_usdc=min(out.min_clip_usdc, clip))


# ------------------------------------------------------------------------------------------------ venue leg wrappers
class _Forward:
    """Forwards every read to the wrapped venue leg; attributes the executor sets (need_resync) land on the leg itself."""
    _OWN = ("_inner", "_runner", "refused", "passed")

    def __init__(self, inner, runner: Optional["CarryLiveRunner"] = None):
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_runner", runner)
        object.__setattr__(self, "refused", 0)
        object.__setattr__(self, "passed", 0)

    def __getattr__(self, name: str):
        return getattr(object.__getattribute__(self, "_inner"), name)

    def __setattr__(self, name: str, value) -> None:
        if name in self._OWN:
            object.__setattr__(self, name, value)
        else:
            setattr(self._inner, name, value)

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self._inner!r})"


class ShadowLeg(_Forward):
    """PAPER_SHADOW's leg: reads go to the venue, orders never do. send() answers UNSENT; the WS order path cannot open. lookup()
    answers UNKNOWN: paper never asks a venue about an order and never settles one, so a pending intent it did not make is left
    pending (the executor records only established answers), never booked as unsent with zero fill."""

    def send(self, it: E.Intent) -> E.Outcome:
        self.refused += 1
        return E.Outcome(E.UNSENT, reason="paper shadow: never sent", via="shadow")

    def lookup(self, it: E.Intent) -> E.Outcome:
        return E.Outcome(E.UNKNOWN, reason="paper shadow: never looked up, left pending", via="shadow")

    def warm(self) -> bool:
        return False

    def enable_ws_orders(self, *a, **kw):
        raise gate.GateRefused("paper shadow: the Binance WS order path is never opened")


class CapGuardLeg(_Forward):
    """A live leg behind the posture's clip cap: an opening lead above clip_cap_usdc, or any opening lead under a reduce-only posture,
    is refused here (UNSENT, nothing leaves the process). Hedges, unwinds, repairs and closes always pass: they bound risk."""

    def send(self, it: E.Intent) -> E.Outcome:
        why = self._runner.clip_guard(it) if self._runner is not None else "no runner"
        if why:
            self.refused += 1
            return E.Outcome(E.UNSENT, reason=f"cap guard: {why}", via="cap_guard")
        self.passed += 1
        return self._inner.send(it)


def live_journal_findings(recs: Sequence[Mapping[str, Any]]) -> List[str]:
    """Why a journal belongs to a run that sent orders (any intent record, or a start on the production env): PAPER_SHADOW refuses
    such a state folder, so a paper run can never replay, settle or reconcile a real book. Pure."""
    out: List[str] = []
    n_int = sum(1 for r in recs if r.get("k") == "intent")
    if n_int:
        out.append(f"{n_int} intent record(s): orders were sent from this state folder")
    if any(r.get("k") == "start" and r.get("env") == gate.PRODUCTION for r in recs):
        out.append("a production start record")
    return out


def refuse_paper_on_live_state(state_dir: Path) -> None:
    """GateRefused when state_dir's journal holds production or order-intent records (live_journal_findings)."""
    found = live_journal_findings(X.Journal(Path(state_dir) / X.JOURNAL).read())
    if found:
        raise gate.GateRefused(f"paper shadow refuses {Path(state_dir).name}: its journal is a live book ({'; '.join(found)}); "
                               "use a paper state folder")


# ------------------------------------------------------------------------------------------------ boot reconciliation (pure)
@dataclass(frozen=True)
class BootReconcile:
    ok: bool
    read_ok: bool
    findings: Tuple[str, ...] = ()
    pending: Tuple[str, ...] = ()
    wall_ms: int = 0

    def to_json(self) -> Dict[str, Any]:
        return {"ok": self.ok, "read_ok": self.read_ok, "findings": list(self.findings), "pending": list(self.pending),
                "wall_ms": self.wall_ms}


def reconcile_drift(pairs: Mapping[str, E.Pair], baseline: Mapping[str, Mapping[str, Decimal]], bn_total: Mapping[str, Decimal],
                    hl_pos: Mapping[str, Decimal], specs: Mapping[str, X.CoinSpec],
                    steps: Optional[Mapping[Tuple[str, str], Decimal]] = None) -> Tuple[List[str], List[str]]:
    """(findings, pending coins): every coin whose venue holding differs from the journal's baseline + pair by more than the venue's lot
    step. Coins with an unanswered intent are not judged (their lookup comes first). Pure: no clock, no I/O."""
    steps = steps or {}
    found: List[str] = []
    pending: List[str] = []
    for c in sorted(set(specs) | set(pairs)):
        p = pairs.get(c) or E.Pair(c)
        if p.pending:
            pending.append(c)
            continue
        s = specs.get(c) or X.CoinSpec(c, f"{c}USDT", c)
        tol_bn = steps.get((E.BN, c), BOOT_DEFAULT_STEP)
        tol_hl = steps.get((E.HL, c), BOOT_DEFAULT_STEP)
        exp_bn = E.D((baseline.get("bn") or {}).get(s.bn_base, Decimal(0))) + p.spot
        got_bn = E.D(bn_total.get(s.bn_base, Decimal(0)))
        if abs(got_bn - exp_bn) > tol_bn:
            found.append(f"{c}: Binance holds {cfb.S(got_bn)} {s.bn_base}, the journal expects {cfb.S(exp_bn)}")
        exp_hl = E.D((baseline.get("hl") or {}).get(c, Decimal(0))) + p.perp
        got_hl = E.D(hl_pos.get(c, Decimal(0)))
        if abs(got_hl - exp_hl) >= tol_hl:
            found.append(f"{c}: Hyperliquid holds {cfb.S(got_hl)}, the journal expects {cfb.S(exp_hl)}")
    return found, pending


def venue_legs(pairs: Mapping[str, E.Pair], baseline: Mapping[str, Mapping[str, Decimal]], bn_total: Mapping[str, Decimal],
               hl_pos: Mapping[str, Decimal], specs: Mapping[str, X.CoinSpec]) -> Dict[str, Tuple[Decimal, Decimal]]:
    """{coin: (spot, perp)} the venues hold above the baseline, for every pair of the book. Pure."""
    out: Dict[str, Tuple[Decimal, Decimal]] = {}
    for c in sorted(pairs):
        s = specs.get(c) or X.CoinSpec(c, f"{c}USDT", c)
        out[c] = (E.D(bn_total.get(s.bn_base, Decimal(0))) - E.D((baseline.get("bn") or {}).get(s.bn_base, Decimal(0))),
                  E.D(hl_pos.get(c, Decimal(0))) - E.D((baseline.get("hl") or {}).get(c, Decimal(0))))
    return out


def drift_hold_from_journal(recs: Sequence[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """The drift hold a restart inherits (#663 review P1-2): a BOOT_RECONCILE_DRIFT or BOOT_DRIFT_CLAMP record with no later
    DRIFT_HOLD_CLEARED. HALT is not yet seen by this process, so it is written again if missing and the owner lifts it once more. Pure."""
    hold: Optional[Dict[str, Any]] = None
    for r in recs:
        ev = r.get("event") if r.get("k") == "event" else None
        if ev in ("BOOT_RECONCILE_DRIFT", X.VENUE_CLAMP):
            if hold is None:
                hold = {"since_wall_ms": int(r.get("wall") or 0), "findings": [], "halt_seen": False, "clamp": None, "rebuilt": True}
            if ev == "BOOT_RECONCILE_DRIFT":
                hold["findings"] = [str(f) for f in r.get("findings") or ()]
        elif ev == "DRIFT_HOLD_CLEARED":
            hold = None
    return hold


def venue_clamp(pairs: Mapping[str, E.Pair], baseline: Mapping[str, Mapping[str, Decimal]], bn_total: Mapping[str, Decimal],
                hl_pos: Mapping[str, Decimal], specs: Mapping[str, X.CoinSpec],
                steps: Optional[Mapping[Tuple[str, str], Decimal]] = None) -> Dict[str, Tuple[Decimal, Decimal]]:
    """{coin: (spot, perp)} for every judged coin whose journal leg goes beyond what its venue holds above the baseline: that leg is cut
    to the venue's (a journal-only leg is closed), never past zero and never grown (more on the venue than in the journal is foreign or
    unexplained: it stays drift for the owner). Pending coins are skipped, as in reconcile_drift. Pure: no clock, no I/O."""
    steps = steps or {}
    legs = venue_legs(pairs, baseline, bn_total, hl_pos, specs)
    out: Dict[str, Tuple[Decimal, Decimal]] = {}
    for c, p in sorted(pairs.items()):
        if p.pending:
            continue
        v_spot, v_perp = legs[c]
        spot = min(p.spot, max(v_spot, Decimal(0))) if p.spot > 0 else p.spot
        perp = max(p.perp, min(v_perp, Decimal(0))) if p.perp < 0 else p.perp
        if p.spot - spot > steps.get((E.BN, c), BOOT_DEFAULT_STEP) or perp - p.perp >= steps.get((E.HL, c), BOOT_DEFAULT_STEP):
            out[c] = (spot, perp)
    return out


# ------------------------------------------------------------------------------------------------ telemetry helpers (pure)
def secret_values(env: Mapping[str, str]) -> List[str]:
    """Every value of a gate.ENV_KEYS variable (keys, secrets, key files, account addresses) present in env: what must never be written."""
    out = set()
    for names in gate.ENV_KEYS.values():
        for n in names.values():
            v = str(env.get(n, "") or "").strip()
            if len(v) >= _MIN_SECRET_LEN:
                out.add(v)
    return sorted(out, key=len, reverse=True)


def scrub(text: str, secrets: Sequence[str]) -> Tuple[str, int]:
    n = 0
    for s in secrets:
        if s in text:
            n += text.count(s)
            text = text.replace(s, REDACTED)
    return text, n


def utc_iso(wall_ms: int) -> str:
    return _dt.datetime.fromtimestamp(int(wall_ms) / 1000, tz=_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def coin_telemetry(p: E.Pair, cv: Optional[E.CoinView], fx: Optional[Decimal], md: Optional[E.MarginDefense], cfg: E.Config,
                   desired: Optional[Decimal]) -> Dict[str, Any]:
    """One coin's line: basis, funding yield (a short receives a positive rate; annualised x 8760 h), margin colour, leg balance."""
    basis = None
    if cv is not None and cv.bn is not None and cv.hl is not None and fx:
        try:
            basis = E.basis_bp(cv, fx).quantize(Decimal("0.01"))
        except (ArithmeticError, IndexError):
            basis = None
    rate = cv.hl_funding_h if cv is not None else None
    ok_rate = rate is not None and rate.is_finite()
    px = E.px_usdc(cv, fx) if cv is not None else None
    hl_mid = cv.hl.mid if cv is not None and cv.hl is not None else None
    spot_usdc = (p.spot * px).quantize(Decimal("0.01")) if px is not None else None
    perp_usdc = (-p.perp * hl_mid).quantize(Decimal("0.01")) if hl_mid is not None else None
    return {"basis_bp": basis,
            "funding": {"rate_h": rate if ok_rate else None,
                        "short_yield_ann_pct": (rate * 8760 * 100).quantize(Decimal("0.01")) if ok_rate else None,
                        "stop": E.funding_stop(cv, cfg)},
            "margin_health": {"color": md.state if md is not None else E.DEFENSE_GREEN,
                              "d_sigma": md.d_sigma.quantize(Decimal("0.01")) if md is not None and md.d_sigma is not None else None,
                              "reason": md.reason if md is not None else ""},
            "legs": {"spot": p.spot, "perp": p.perp, "imbalance": E.imbalance(p), "spot_usdc": spot_usdc, "perp_usdc": perp_usdc,
                     "balance_gap_bp": ((spot_usdc / perp_usdc - 1) * E.BP).quantize(Decimal("0.1")) if spot_usdc and perp_usdc else None,
                     "hedged": E.is_hedged(p, cv, fx, cfg)},
            "status": E.status_of(p, desired, cv, fx, cfg), "desired": desired, "broken": p.broken,
            "pending": sorted(p.pending), "orders": p.orders}


def write_status(path: Path, doc: Mapping[str, Any], env: Mapping[str, str]) -> Dict[str, Any]:
    """Atomic (fsutil.write_durable: temp, fsync, rename), secret-free (R5). Returns the document as written."""
    text = E.dumps(doc)
    text, n = scrub(text, secret_values(env))
    out = json.loads(text)
    out["secrets_redacted"] = n
    fsutil.write_durable(Path(path), out, indent=1, backup=False)
    return out


def journal_fault(e: BaseException) -> bool:
    """A state-folder write refused by the volume (R6), not by a bug: disk full, quota, I/O error, read-only, a file held open."""
    return isinstance(e, OSError) and (getattr(e, "winerror", None) in JOURNAL_FAULT_WINERRORS or e.errno in JOURNAL_FAULT_ERRNOS)


# ------------------------------------------------------------------------------------------------ the executor, with the runner's flags
class LockLost(gate.GateRefused):
    """Another runner holds this state folder now: this one sends nothing more and exits."""


class _RunnerLock(X.StateLock):
    """The state lock, tolerant of a full volume: a lock whose file was created but whose heartbeat could not be written is held, and a
    heartbeat that cannot be written stamps the file's modification time instead (metadata: it lands on a full volume), so another
    start sees a live heartbeat and is refused. Every heartbeat first checks the lock is still this runner's (LockLost otherwise)."""
    runner: Optional["CarryLiveRunner"] = None

    def acquire(self) -> None:
        try:
            super().acquire()
        except OSError as e:
            if self.runner is None or not journal_fault(e) or not self.path.exists():
                raise
            self.held = True                               # the O_EXCL directory entry is ours; only its heartbeat bytes are missing
            # a partial write moved the mtime after acquire() recorded the identity: re-read it, or our own fresh lock reads as
            # "another runner's" (#655 review P2). Safe: an O_EXCL lock younger than lock_stale_ms cannot have been taken over.
            self.ident = X.lock_ident(os.stat(self.path))
            self.stamp()
            self.runner._state_fault("state lock", e)

    def stamp(self) -> None:
        """As X.StateLock.stamp, but a stamp that fails (EROFS, EACCES) is reported, never silent (#651 review): an unstamped heartbeat
        goes stale while this runner trades, so another start could take the book over. And it never stamps another runner's lock
        (module docstring, stamp race): one handle is opened, proven this runner's (_mine_fd) and stamped (os.utime(fd) where FD_UTIME,
        else by path while that handle is held). A lock gone or not ours at that handle is a lock loss (LockLost), never a stamp."""
        try:
            fd = os.open(str(self.path), os.O_RDONLY | getattr(os, "O_BINARY", 0))
        except FileNotFoundError:
            self._lost("gone")
        except OSError as e:
            self._stamp_fault(e)
            return
        try:
            if not self._mine_fd(fd):
                self._lost("other")
            ns = int(self.wall_ms()) * 1_000_000
            os.utime(fd if FD_UTIME else self.path, ns=(ns, ns))
            self.ident = X.lock_ident(os.fstat(fd))      # the stamped file's own identity, read on the stamped handle
        except OSError as e:
            self._stamp_fault(e)
            return
        finally:
            os.close(fd)
        if self.runner is not None:
            self.runner._state_ok("state lock stamp")

    def _stamp_fault(self, e: OSError) -> None:
        if self.runner is not None:
            self.runner._state_fault("state lock stamp", e)

    def _mine_fd(self, fd: int) -> bool:
        """owner() == "mine", judged on one open handle: this runner's token in the bytes read through it, or (no token readable) the
        handle's file is the very one this runner created, wrote or stamped (X.lock_ident)."""
        st = os.fstat(fd)
        try:
            doc = json.loads(os.read(fd, 1 << 16).decode("utf-8"))
            tok = doc.get("token") if isinstance(doc, dict) else None
        except (OSError, ValueError):
            tok = None
        if tok is not None:
            return tok == self.token
        return self.ident is not None and X.lock_ident(st) == self.ident

    def _lost(self, who: str) -> None:
        """This runner no longer holds the lock: never touch (or later unlink) the other runner's, alert, and raise LockLost."""
        self.held = False
        why = f"state lock {self.path} {'is gone' if who == 'gone' else 'is held by another runner'}"
        if self.runner is not None:
            self.runner._lock_lost(why)
        raise LockLost(why)

    def verify(self) -> None:
        """LockLost unless this runner still holds the lock."""
        if not self.held:
            if self.runner is not None and self.runner.lock_lost is not None:
                raise LockLost(self.runner.lock_lost)
            return
        who = self.owner()
        if who != "mine":
            self._lost(who)                                # never release (unlink) the other runner's lock

    def _verify_mine(self) -> None:                        # X.StateLock.beat's check before the write: LockLost, the runner's stop
        self.verify()

    def _beat_unwritten(self, e: OSError) -> None:         # the stamp fallback is beat()'s own below (verify, fd-proven stamp, alert)
        pass

    def beat(self) -> None:
        if not self.held:
            return
        try:
            super().beat()                                 # verify() first (_verify_mine): never overwrite another runner's lock
        except OSError as e:
            if self.runner is None or not journal_fault(e):
                raise
            self.verify()                                  # the write failed: is the lock still ours? (a read works on a full volume)
            self.stamp()                                   # the heartbeat as the modification time
            self.runner._state_fault("state lock heartbeat", e)
        else:
            if self.runner is not None:
                self.runner._state_ok("state lock heartbeat")

    def release(self) -> None:
        if self.held:
            try:
                if self.owner() == "mine":
                    self.path.unlink()
            except OSError:
                pass
            self.held = False


class _RunnerExecutor(X.PairExecutor):
    runner: Optional["CarryLiveRunner"] = None

    def flags(self, rep: Optional[Dict[str, Any]] = None) -> E.Flags:
        fl = super().flags(rep)
        r = self.runner
        if r is None:
            return fl
        return E.Flags(halt=fl.halt or r.global_halt(), flatten=fl.flatten,
                       reduce_only=fl.reduce_only or r.posture.reduce_only or not r.boot.ok or r.journal_down is not None
                       or r.drift_hold is not None)

    def _journal(self, rec: Mapping[str, Any], sync: bool = True) -> None:
        if self.runner is None:
            super()._journal(rec, sync)
        else:
            self.runner.journal_append(rec, sync)

    def _state_fault(self, where: str, e: OSError) -> None:
        """A heartbeat or status.json the volume refused: the runner's alert path. Any other OSError is a bug and stops the run."""
        if self.runner is None:
            super()._state_fault(where, e)
        elif not journal_fault(e):
            raise e
        else:
            self.runner._state_fault(where, e)       # its lock reports its own recovery (_RunnerLock: a stamp is not a heartbeat)


# ------------------------------------------------------------------------------------------------ the runner
class CarryLiveRunner:
    def __init__(self, mode: str, state_dir: Path, *, bn, hl, targets_fn: Callable[[int], Optional[Dict[str, Decimal]]],
                 wall_ms: Callable[[], int], mono_ms: Callable[[], int], sleep: Callable[[float], None],
                 cfg: Optional[E.Config] = None, rc: Optional[X.RunConfig] = None, env: Optional[Mapping[str, str]] = None,
                 status_path: Optional[Path] = None, global_halt_paths: Optional[Sequence[Path]] = None,
                 books: Optional[W.BookCache] = None, grant_fn: Optional[GrantFn] = None, log: Callable[[str], None] = print,
                 alert: Optional[AlertFn] = None):
        self.mode = mode
        self.alert = alert                               # phone_alert from the CLI; None (library, tests): the log line only
        self._alert_seq = 0
        self._alert_threads: List[threading.Thread] = []
        self.dir = Path(state_dir)
        self.env: Mapping[str, str] = dict(os.environ if env is None else env)
        self.wall_ms, self.mono_ms, self.sleep, self.log = wall_ms, mono_ms, sleep, log
        self.status_path = Path(status_path) if status_path is not None else self.dir / STATUS_NAME
        self.global_halt_paths = tuple(Path(p) for p in (global_halt_paths if global_halt_paths is not None
                                                          else (DEFAULT_GLOBAL_HALT, self.dir / GLOBAL_HALT)))
        self.posture = resolve_posture(mode, self.env, self.dir, wall_ms(), grant_fn)
        if not self.posture.sends:
            refuse_paper_on_live_state(self.dir)          # before the executor takes the lock or writes a line
        rc = rc or X.RunConfig()
        if not self.posture.sends:
            rc = replace(rc, ws_orders=False)
        self.cfg = config_for(cfg or E.Config(), self.posture)
        wrap = ShadowLeg if not self.posture.sends else CapGuardLeg
        self.bn, self.hl = wrap(bn, self), wrap(hl, self)
        self._targets_fn = targets_fn
        self._last_targets: Optional[Dict[str, Decimal]] = None
        self.boot = BootReconcile(ok=False, read_ok=False, findings=("boot reconciliation not run yet",))
        self.passes = 0
        self.last_rep: Dict[str, Any] = {}
        self.ex = _RunnerExecutor(self.dir, self.cfg, rc, self.bn, self.hl, self._targets, wall_ms, mono_ms, sleep,
                                  grant=self.posture.grant, log=log, books=books)
        self.ex.runner = self
        self.ex.lock = _RunnerLock(self.dir / ".lock", wall_ms, rc.lock_stale_ms)
        self.ex.lock.runner = self
        self.journal_down: Optional[Dict[str, Any]] = None   # R6: set while journal-less reduce-only
        self._backlog: List[Dict[str, Any]] = []             # records not yet on disk, in order
        self._held_sigs: Dict[str, int] = {}                 # coalescible event signature -> copies held in the backlog
        self._held_droppable = 0
        self._coalesced: Dict[str, int] = {}                 # event name -> copies counted, not held
        self.drift_hold: Optional[Dict[str, Any]] = None     # R7: set by boot drift, lifted only by the owner's reconcile
        self.lock_lost: Optional[str] = None                 # set once another runner took the state folder over
        self._faulted: set = set()                           # state writes already alerted (logged once until they work again)
        self.started = False

    # -- inputs
    def _targets(self, wall_ms: int) -> Optional[Dict[str, Decimal]]:
        t = self._targets_fn(wall_ms)
        self._last_targets = None if t is None else {c: E.D(v) for c, v in t.items()}
        return None if t is None else dict(self._last_targets)

    def global_halt(self) -> bool:
        return any(p.exists() for p in self.global_halt_paths)

    def clip_guard(self, it: E.Intent) -> str:
        """Why this order may not leave (R4), or "". Only an opening lead is judged; everything that bounds risk passes."""
        if self.lock_lost is not None:                     # another runner owns the folder and its book: nothing leaves this one
            return f"lock lost: {self.lock_lost}"
        if (it.venue, it.side) in ((E.BN, E.BUY), (E.HL, E.SELL)):
            if self.journal_down is not None:
                return "journal down: journal-less reduce-only, nothing that adds exposure leaves"
            if self.drift_hold is not None or not self.boot.ok:
                return ("drift hold or no clean boot reconciliation: the journal may be older than the venues, nothing that adds "
                        "exposure leaves")
        clamp = (self.drift_hold or {}).get("clamp")
        if clamp is not None and it.coin in clamp["legs"]:   # an unconfirmed clamp: no reduction beyond what the last read shows
            v_spot, v_perp = clamp["legs"][it.coin]
            room = max(-v_perp, Decimal(0)) if (it.venue, it.side) == (E.HL, E.BUY) else max(v_spot, Decimal(0))
            if it.qty > room:
                return (f"drift clamp unconfirmed on {it.coin}: the last venue read shows {cfb.S(room)} to reduce there, the order is "
                        f"{cfb.S(it.qty)} (sized off the journal's legs; the next read confirms)")
        if it.kind != E.OPEN or it.role != E.LEAD:
            return ""
        if self.posture.reduce_only or (self.ex.grant is not None and self.ex.grant.reduce_only):
            return "opening lead under a reduce-only posture"
        if not self.boot.ok:
            return "opening lead before a clean boot reconciliation"
        fx = self.ex.mk.fx if self.ex.mk is not None and self.ex.mk.fx else Decimal(1)
        value = it.qty * it.ref_px / (fx if it.venue == E.BN else Decimal(1))
        if value > self.posture.clip_cap_usdc:
            return f"opening clip {value.quantize(Decimal('0.01'))} USDC above the {self.posture.clip_cap_usdc} USDC clip cap"
        return ""

    # -- the journal (R6)
    def journal_append(self, rec: Mapping[str, Any], sync: bool = True) -> None:
        """The executor's journal line. On a journal fault the record waits in the backlog and the run goes journal-less reduce-only;
        while down, every append first writes the backlog, in order, and the first full write lifts the drop."""
        snap = json.loads(E.dumps(rec))
        if self.journal_down is None:
            try:
                self.ex.journal.append(snap, sync=sync)
                return
            except OSError as e:
                if not journal_fault(e):
                    raise
                self._journal_fault(e)
                self._hold(snap)
                return
        self._hold(snap)
        self.flush_journal()

    def _hold(self, snap: Dict[str, Any]) -> None:
        """Into the backlog, bounded (BACKLOG_*): a coalescible event repeated beyond the bound is counted, not held."""
        ev = snap.get("event") if snap.get("k") == "event" else None
        if ev in BACKLOG_COALESCE_EVENTS:
            sig = E.dumps({k: v for k, v in snap.items() if k != "wall"})
            if self._held_sigs.get(sig, 0) >= BACKLOG_REPEAT_KEEP or self._held_droppable >= BACKLOG_DROPPABLE_MAX:
                self._coalesced[ev] = self._coalesced.get(ev, 0) + 1
                if self.journal_down is not None:
                    self.journal_down["coalesced"] = self.journal_down.get("coalesced", 0) + 1
                return
            self._held_sigs[sig] = self._held_sigs.get(sig, 0) + 1
            self._held_droppable += 1
        self._backlog.append(snap)

    def flush_journal(self) -> bool:
        """Writes the backlog, oldest first, one durable line at a time. True when it is all on disk and the run is journaled again."""
        if self.journal_down is None:
            return True
        while self._backlog:
            try:
                self.ex.journal.append(self._backlog[0], sync=True)
            except OSError as e:
                if not journal_fault(e):
                    raise
                self.journal_down["faults"] += 1
                return False
            self._backlog.pop(0)
            self.journal_down["written"] += 1
        down, self.journal_down = self.journal_down, None
        coalesced, self._coalesced, self._held_sigs, self._held_droppable = self._coalesced, {}, {}, 0
        self.log(f"[carry-live] JOURNAL RESUMED: {down['written']} held record(s) written, {sum(coalesced.values())} repeated "
                 "event(s) coalesced; reduce-only drop lifted")
        self.journal_append({"k": "event", "event": "JOURNAL_RESUMED", "since_wall_ms": down["since_wall_ms"], "reason": down["reason"],
                             "written": down["written"], "coalesced": dict(sorted(coalesced.items())), "wall": self.wall_ms()})
        return self.journal_down is None

    def _journal_fault(self, e: OSError) -> None:
        if self.journal_down is None:
            why = errno.errorcode.get(e.errno or 0, "") or f"winerror {getattr(e, 'winerror', None)}"
            self.journal_down = {"since_wall_ms": self.wall_ms(), "reason": why, "faults": 1, "written": 0}
            self.log(f"[carry-live] ALERT JOURNAL DOWN ({why}): journal-less REDUCE-ONLY; margin defense, FLATTEN, funding stop and "
                     "re-hedge reductions still go, nothing opens; it resumes by itself once a write succeeds")
        else:
            self.journal_down["faults"] += 1

    def _state_fault(self, where: str, e: OSError) -> None:
        if where not in self._faulted:
            self._faulted.add(where)
            self.log(f"[carry-live] {where} write failed ({type(e).__name__} {e.errno}); the run goes on")
            if where.startswith(LOCK_FAULT_PREFIX):        # once per episode, like the log line
                self._phone(f"carry_exec ({self.mode}) ALERT {where} write failed ({type(e).__name__} {e.errno}) on {self.dir}: "
                            "its heartbeat may go stale while this runner trades, so another start could take the book over. "
                            "The run goes on; free the volume or fix its permissions.")

    def _state_ok(self, where: str) -> None:
        self._faulted.discard(where)

    def _lock_lost(self, why: str) -> None:
        if self.lock_lost is None:
            self.lock_lost = why                           # the stop is in force before anything else here
            self.log(f"[carry-live] ALERT LOCK LOST ({why}): another runner owns this state folder; this one sends nothing more and "
                     "exits without writing its journal or status")
            self._phone(f"carry_exec ({self.mode}) ALERT LOCK LOST ({why}): this runner stopped and nothing restarts it. If no "
                        "other runner is alive on this state folder the book has no manager: check it and restart the right one.")

    def _phone(self, text: str) -> None:
        """text to the owner's phone through self.alert, on a background (non-daemon: the process waits for it at exit) thread, so the
        caller never waits on the network. Secrets scrubbed; a failure is logged by type only. No alert wired: the log line only."""
        if self.alert is None:
            return
        alert, log = self.alert, self.log

        def send(text: str, nid: str) -> None:
            try:
                alert(text, nid)
            except Exception as e:
                log(f"[carry-live] phone alert failed: {type(e).__name__}")
        try:                                               # nothing here may replace the caller's LockLost
            self._alert_seq += 1
            seed = f"{self.dir}|{os.getpid()}|{id(self)}|{self.wall_ms()}|{self._alert_seq}"     # unique per alert, no lock token
            nid = "carry_exec:" + hashlib.sha256(seed.encode()).hexdigest()[:16]
            t = threading.Thread(target=send, args=(scrub(text, secret_values(self.env))[0], nid), name="carry-live-alert",
                                 daemon=False)
            t.start()
            self._alert_threads.append(t)
        except Exception as e:                             # no thread: the log line stands; the stop is never blocked
            self.log(f"[carry-live] phone alert not started: {type(e).__name__}")

    def wait_alerts(self, timeout_s: float = 30.0) -> None:
        """Joins the alert threads started so far (tests; a caller that wants them out before it exits)."""
        for t in list(self._alert_threads):
            t.join(timeout_s)

    # -- lifecycle
    def start(self) -> None:
        if self.started:
            return
        self.ex.start()
        self.started = True
        if self.drift_hold is None:                        # a hold the owner never lifted survives the restart (#663 review P1-2)
            self.drift_hold = drift_hold_from_journal(self.ex.journal.read())
            if self.drift_hold is not None:
                self.log("[carry-live] ALERT DRIFT HOLD inherited from the journal: nothing that adds exposure leaves until the owner "
                         "reconciles and removes HALT")
        self.reconcile_on_boot()

    def stop(self) -> None:
        if self.started:
            self.ex.stop()
            self.started = False

    def _steps(self) -> Dict[Tuple[str, str], Decimal]:
        out: Dict[Tuple[str, str], Decimal] = {}
        for c, s in self.ex.specs.items():
            for venue, leg, sym in ((E.BN, self.bn, s.bn_symbol), (E.HL, self.hl, c)):
                try:
                    out[(venue, c)] = leg.rules(c, sym).step
                except Exception:                          # an unread step falls back to BOOT_DEFAULT_STEP (strict, fails toward drift)
                    continue
        return out

    def reconcile_on_boot(self) -> BootReconcile:
        """The journal's book against both venues (module docstring, boot). Drift writes a durable HALT; no read, or a pending intent,
        keeps the run reduce-only until a later pass reconciles cleanly."""
        wall = self.wall_ms()
        try:
            _, total = self.bn.balances()
            pos = self.hl.positions()
        except Exception as e:                             # unread venue: no openings, nothing guessed
            self.boot = BootReconcile(False, False, (f"venue read failed: {type(e).__name__}",), (), wall)
            self.log(f"[carry-live] boot reconcile: venue unread ({type(e).__name__}); reduce-only until it reads")
            return self.boot
        steps = self._steps()
        found, pending = reconcile_drift(self.ex.pairs, self.ex.baseline, total, pos, self.ex.specs, steps)
        if found and tuple(found) != self.boot.findings:      # journaled once per distinct drift, not on every retry
            self.ex._journal({"k": "event", "event": "BOOT_RECONCILE_DRIFT", "findings": found, "wall": wall})
        if found:
            if self.drift_hold is None:
                self.drift_hold = {"since_wall_ms": wall, "findings": list(found), "halt_seen": False, "clamp": None}
                self.log("[carry-live] ALERT DRIFT HOLD: the journal disagrees with the venues; nothing that adds exposure leaves "
                         "until the owner reconciles (REBASELINE if foreign) and removes HALT")
                self._phone(f"carry_exec ({self.mode}) ALERT DRIFT HOLD on {self.dir}: the journal disagrees with the venues "
                            f"({'; '.join(found[:2])}). Legs are sized from the venues; nothing that adds exposure leaves until you "
                            "reconcile (REBASELINE if foreign) and remove HALT.")
            self._clamp_step(total, pos, steps, wall)
            self.log("[carry-live] BOOT DRIFT -> HALT: " + "; ".join(found[:3]))
        elif self.drift_hold is not None:
            self.drift_hold["clamp"] = None                # the venues agree with the book: nothing left to clamp
        if self.drift_hold is not None:
            halt = self.dir / X.HALT
            if halt.exists():
                self.drift_hold["halt_seen"] = True
            elif found or not self.drift_hold["halt_seen"]:  # never written yet (full volume: retried every pass), or drift is back
                self._write_halt(list(found) or self.drift_hold["findings"], wall)
                self.drift_hold["halt_seen"] = halt.exists()
            elif not pending and self.drift_hold["clamp"] is None:   # HALT seen, now gone, the book matches: the owner reconciled
                self.ex._journal({"k": "event", "event": "DRIFT_HOLD_CLEARED", "since_wall_ms": self.drift_hold["since_wall_ms"],
                                  "wall": wall})
                self.drift_hold = None
                self.log("[carry-live] DRIFT HOLD cleared: the venues match the journal and the owner removed HALT")
        self.boot = BootReconcile(not found and not pending, True, tuple(found), tuple(pending), wall)
        return self.boot

    def _clamp_step(self, total: Mapping[str, Decimal], pos: Mapping[str, Decimal], steps: Mapping[Tuple[str, str], Decimal],
                    wall: int) -> None:
        """venue_clamp, confirmed (#663 review P1-1): a clamp is applied only once two reads at least one pass apart agree on the venue
        legs of every coin it cuts. The first read only proposes it (drift_hold["clamp"]); a read that disagrees replaces the proposal.
        Applied: journaled write-ahead (or held, journal down) with a seq past any a lost backlog used, then the book: replay agrees."""
        assert self.drift_hold is not None
        prop = venue_clamp(self.ex.pairs, self.ex.baseline, total, pos, self.ex.specs, steps)
        if not prop:
            self.drift_hold["clamp"] = None
            return
        legs = {c: v for c, v in venue_legs(self.ex.pairs, self.ex.baseline, total, pos, self.ex.specs).items() if c in prop}
        held = self.drift_hold.get("clamp")
        if held is None or held["passes"] >= self.passes or held["legs"] != legs:
            self.drift_hold["clamp"] = {"passes": self.passes, "wall": wall, "legs": legs, "proposal": prop}
            self.log(f"[carry-live] BOOT DRIFT CLAMP proposed for {sorted(prop)}; applied once a read a pass later agrees")
            return
        for c, (spot, perp) in prop.items():
            p = self.ex.pairs[c]
            seq = p.seq + X.CLAMP_SEQ_GAP
            self.ex._journal({"k": "event", "event": X.VENUE_CLAMP, "coin": c, "spot": spot, "perp": perp, "was_spot": p.spot,
                              "was_perp": p.perp, "seq": seq, "wall": wall})
            X.apply_venue_clamp(self.ex.pairs, c, spot, perp, seq)
            self.log(f"[carry-live] BOOT DRIFT CLAMP {c}: spot {cfb.S(p.spot)}, perp {cfb.S(p.perp)} (the venues' legs, read twice)")
        self.drift_hold["clamp"] = None

    def _write_halt(self, findings: Sequence[str], wall: int) -> None:
        halt = self.dir / X.HALT
        try:
            fsutil.write_durable(halt, {"by": "carry_live_runner", "why": "boot reconciliation drift", "findings": list(findings),
                                        "wall_ms": wall}, backup=False)
        except OSError as e:                               # a full volume: an empty HALT is still a HALT (only its existence counts)
            if not journal_fault(e):
                raise
            self._state_fault("HALT", e)
            try:
                halt.touch()
            except OSError:                                # unseen: the hold stands and the next pass writes it again
                pass

    # -- one pass
    def run_pass(self) -> Dict[str, Any]:
        if self.lock_lost is not None:
            raise LockLost(self.lock_lost)
        if not self.started:
            self.start()
        else:
            self.ex.lock.verify()                          # before the backlog flush or any read: the folder is still ours
            if not self.boot.ok or self.drift_hold is not None:
                self.reconcile_on_boot()
        if self.journal_down is not None:                  # R6: each pass probes the volume
            self.flush_journal()
        rep = self.ex.run_pass(send=self.posture.sends)
        rep["journal_down"] = None if self.journal_down is None else dict(self.journal_down, backlog=len(self._backlog))
        self.passes += 1
        would = None
        if not self.posture.sends:
            would = self._shadow_record(rep)
        rep["would_send"] = would
        self.last_rep = rep
        try:
            rep["status"] = self.write_status(rep)
            self._state_ok("status")
        except OSError as e:                               # the status file is a view: the pass stands
            self._state_fault("status", e)
        return rep

    def _shadow_record(self, rep: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The order PAPER_SHADOW would have sent this pass (engine.decide on the pass's own market view), journaled, never sent."""
        mk = self.ex.mk
        if mk is None:
            return None
        fl = self.ex.flags()
        d = E.decide(self.ex.pairs, mk, fl, self.cfg, self._last_targets, self.wall_ms())
        if d.kind != E.SEND or d.intent is None:
            return None
        rec = {"k": "shadow", "wall": self.wall_ms(), "mode": self.mode, "coin": d.coin, "reason": d.reason[:200],
               **d.intent.to_json()}
        try:
            X.Journal(self.dir / SHADOW_JOURNAL).append(rec)
        except OSError as e:                               # the shadow journal is a record of what was not sent
            if not journal_fault(e):
                raise
            self._state_fault("shadow journal", e)
        return json.loads(E.dumps(rec))

    def run(self, passes: Optional[int] = None) -> None:
        n = 0
        try:
            while passes is None or n < passes:
                try:
                    self.run_pass()
                except gate.GateRefused:
                    raise
                except OSError as e:                       # R6: a state write the volume refused costs this pass, never the runner
                    if not journal_fault(e):
                        raise
                    self._state_fault("pass", e)
                except Exception as e:                     # one pass's fault; the next starts from the journal's book
                    self.log(f"[carry-live] pass failed: {type(e).__name__}: {str(e)[:200]}")
                n += 1
                if passes is None or n < passes:
                    self.sleep(self.ex.rc.pass_interval_s)
        finally:
            self.stop()

    # -- telemetry
    def status_doc(self, rep: Mapping[str, Any]) -> Dict[str, Any]:
        mk = self.ex.mk
        fl = self.ex.flags()
        targets = self._last_targets
        coins = sorted(set(self.ex.pairs) | set(targets or {}))
        per: Dict[str, Any] = {}
        worst = None
        if mk is not None:
            want = E.desired_qty(coins, self.ex.pairs, mk, fl, self.cfg, targets)
            worst, per_def = E.book_margin_defense(self.ex.pairs, mk, self.cfg)
            for c in coins:
                per[c] = coin_telemetry(self.ex.pairs.get(c) or E.Pair(c), mk.coins.get(c), mk.fx, per_def.get(c), self.cfg, want.get(c))
        cache = None
        if self.ex.books is not None and mk is not None:
            cache = {"stats": self.ex.books.stats(), "coins": {}}
            for c in coins:
                s = self.ex.specs.get(c) or X.CoinSpec(c, f"{c}USDT", c)
                cache["coins"][c] = {E.BN: self.ex.books.lookup(E.BN, s.bn_symbol, self.mono_ms(), self.cfg.max_book_age_ms) is not None,
                                     E.HL: self.ex.books.lookup(E.HL, c, self.mono_ms(), self.cfg.max_book_age_ms) is not None}
        wall = self.wall_ms()
        return {"schema": "apex.carry_live_status.v1", "runner": "apex.carry_exec.live_runner", "mode": self.mode,
                "live_order_capable": LIVE_ORDER_CAPABLE, "strict_mainnet_only": STRICT_MAINNET_ONLY, "execution_mode": EXECUTION_MODE,
                "posture": self.posture.to_json(), "env": self.cfg.env,
                "effective": {"reduce_only": fl.reduce_only, "halt": fl.halt, "flatten": fl.flatten, "global_halt": self.global_halt(),
                              "sends": self.posture.sends, "journal_down": self.journal_down is not None,
                              "drift_hold": self.drift_hold},
                "heartbeat": {"wall_ms": wall, "utc": utc_iso(wall), "passes": self.passes},
                "boot_reconcile": self.boot.to_json(),
                "journal": {"down": self.journal_down is not None, "backlog": len(self._backlog),
                            **({} if self.journal_down is None else self.journal_down)},
                "production_gate": gate.production_readiness(),
                "caps": {"total_cap_usdc": self.cfg.total_cap_usdc, "pair_cap_usdc": self.cfg.pair_cap_usdc,
                         "clip_usdc": self.cfg.clip_usdc, "canary_cap_usdc": CANARY_CAP_USDC, "hard_cap_usdc": gate.PRODUCTION_HARD_CAP_USDC},
                "margin_defense": None if worst is None else {"color": worst.state, "coin": worst.coin, "reason": worst.reason},
                "fx": None if mk is None else mk.fx, "venue_ok": None if mk is None else dict(mk.venue_ok),
                "blockers": [] if mk is None else list(mk.blockers),
                "portfolio_leverage": None if mk is None else E.portfolio_leverage(self.ex.pairs, mk),
                "venue_utilization": None if mk is None else E.venue_utilization(self.ex.pairs, mk),
                "coins": per, "book_cache": cache,
                "targets": None if targets is None else {c: v for c, v in sorted(targets.items())},
                "invariants": list(rep.get("invariants", ())), "last_decisions": list(rep.get("decisions", ()))[-5:],
                "orders_this_pass": len(rep.get("orders", ())), "would_send": rep.get("would_send"),
                "legs": {"bn_refused": self.bn.refused, "hl_refused": self.hl.refused, "bn_passed": self.bn.passed,
                         "hl_passed": self.hl.passed}}

    def write_status(self, rep: Mapping[str, Any]) -> Dict[str, Any]:
        return write_status(self.status_path, self.status_doc(rep), self.env)


# ------------------------------------------------------------------------------------------------ offline status (zero network)
def offline_status(mode: str, state_dir: Path, status_path: Path, env: Mapping[str, str], wall_ms: int,
                   global_halt_paths: Sequence[Path] = (), grant_fn: Optional[GrantFn] = None) -> Dict[str, Any]:
    """A run without --network: the posture (a live mode asks the gate, which refuses in this build), the kill switches and the journal's
    book, written as the status file. No venue is read and no socket is opened."""
    d = Path(state_dir)
    refused = None
    try:
        posture = resolve_posture(mode, env, d, wall_ms, grant_fn).to_json()
    except gate.GateRefused as e:
        posture, refused = {"mode": mode, "sends": False, "reduce_only": True}, str(e)
    pairs, baseline, cloids = X.replay(X.Journal(d / X.JOURNAL).read(), E.Config())
    doc = {"schema": "apex.carry_live_status.v1", "runner": "apex.carry_exec.live_runner", "mode": mode, "offline": True,
           "live_order_capable": LIVE_ORDER_CAPABLE, "strict_mainnet_only": STRICT_MAINNET_ONLY, "execution_mode": EXECUTION_MODE,
           "posture": posture, "refused": refused, "heartbeat": {"wall_ms": wall_ms, "utc": utc_iso(wall_ms), "passes": 0},
           "venues": "not read: network not opted in (--network)",
           "effective": {"halt": (d / X.HALT).exists(), "flatten": (d / X.FLATTEN).exists(),
                         "global_halt": any(Path(p).exists() for p in global_halt_paths)},
           "boot_reconcile": {"ok": False, "read_ok": False, "findings": ["not run: no venue reads"]},
           "production_gate": gate.production_readiness(),
           "journal": {"pairs": {c: {"spot": p.spot, "perp": p.perp, "pending": sorted(p.pending), "broken": p.broken}
                                 for c, p in sorted(pairs.items())}, "client_ids": len(cloids)}}
    return write_status(status_path, doc, env)


# ------------------------------------------------------------------------------------------------ CLI
def _targets_arg(items: Optional[Sequence[str]]) -> Dict[str, Decimal]:
    out: Dict[str, Decimal] = {}
    for t in items or ():
        coin, _, usdc = t.partition("=")
        if not coin.strip() or not usdc.strip():
            raise SystemExit(f"--target wants COIN=USDC, got {t!r}")
        out[coin.strip().upper()] = E.D(usdc.strip())
    return out


def _network_runner(mode: str, a: argparse.Namespace, state: Path, status: Path, env: Mapping[str, str],
                    halts: Sequence[Path]) -> CarryLiveRunner:
    """--network: the venue clients. PAPER_SHADOW reads the testnets through the gate (testnet keys by name); a live mode asks the
    production gate first, which refuses in this build before any client is built."""
    wall = lambda: int(time.time() * 1000)
    if mode != PAPER_SHADOW:
        resolve_posture(mode, env, state, wall())
        raise gate.GateRefused("unreachable in this build: production_grant refuses before the production clients are built")
    gate.testnet_check(env)
    from . import binance_spot as B
    from . import hl_perp as H
    names = gate.ENV_KEYS[gate.TESTNET]
    if str(env.get(names["bn_ed25519"], "")).strip():
        signer = B.Ed25519Signer.from_file(str(env[names["bn_ed25519"]]).strip())
    else:
        signer = B.HmacSigner(str(env[names["bn_secret"]]).strip())
    bn = B.BinanceSpot(gate.BN_TESTNET_REST, str(env[names["bn_key"]]).strip(), signer)
    hl = H.HlPerp.testnet(str(env[names["hl_address"]]).strip(), str(env[names["hl_key"]]).strip(), meter=H.shared_meter("testnet"))
    cfg, rc = X.load_config(state / X.CONFIG, gate.TESTNET)
    tg = _targets_arg(a.target)
    if tg:
        rc = replace(rc, coins=tuple(sorted(set(rc.coins) | set(tg))))
    tfn = X.fixed_targets(tg) if tg else (lambda w: X.carry_targets(X.CARRY_STATE, w, rc))
    return CarryLiveRunner(mode, state, bn=bn, hl=hl, targets_fn=tfn, wall_ms=wall, mono_ms=lambda: int(time.monotonic() * 1000),
                           sleep=time.sleep, cfg=cfg, rc=rc, env=env, status_path=status, global_halt_paths=halts, alert=phone_alert)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Stage 2 live cross-venue carry runner (disarmed by default; paper shadow unless armed)")
    ap.add_argument("--mode", choices=sorted(CLI_MODES), default="paper")
    ap.add_argument("--once", action="store_true", help="one pass, then exit")
    ap.add_argument("--passes", type=int, help="this many passes, then exit (default: until stopped)")
    ap.add_argument("--state-dir", help="state folder (journal, HALT, FLATTEN, ARMED); default state/carry_live/<paper|production>")
    ap.add_argument("--status-path", help=f"status file; default {DEFAULT_STATUS_PATH}, or <state-dir>/{STATUS_NAME} with --state-dir")
    ap.add_argument("--json", action="store_true", help="print the status document")
    ap.add_argument("--network", action="store_true", help="explicit opt-in to venue reads; without it nothing opens a socket")
    ap.add_argument("--target", action="append", help="COIN=USDC (paper only); default the carry book's CC_BX selection")
    a = ap.parse_args(argv)
    mode = CLI_MODES[a.mode]
    state = Path(a.state_dir) if a.state_dir else DEFAULT_STATE_DIRS[mode]
    status = Path(a.status_path) if a.status_path else (state / STATUS_NAME if a.state_dir else DEFAULT_STATUS_PATH)
    halts = (DEFAULT_GLOBAL_HALT, state / GLOBAL_HALT)
    env = dict(os.environ)
    if not a.network:
        doc = offline_status(mode, state, status, env, int(time.time() * 1000), halts)
        if a.json:
            print(json.dumps(doc, indent=1, sort_keys=True))
        else:
            print(f"[carry-live] {mode}: offline status written to {status}" + (f" (refused: {doc['refused']})" if doc.get("refused") else ""))
        return 2 if doc.get("refused") else 0
    try:
        runner = _network_runner(mode, a, state, status, env, halts)
    except gate.GateRefused as e:
        print(f"[carry-live] REFUSED: {e}")
        return 2
    try:
        if a.once:
            runner.run_pass()
        else:
            runner.run(passes=a.passes)
            return 0
        if a.json:
            print(json.dumps(runner.last_rep.get("status") or {}, indent=1, sort_keys=True))
    except gate.GateRefused as e:
        print(f"[carry-live] REFUSED: {e}")
        return 2
    except KeyboardInterrupt:
        print("[carry-live] stopped by the operator")
    finally:
        runner.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
