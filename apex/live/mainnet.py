"""The real-money copy on Hyperliquid mainnet (docs/HL_EDGE.md section 78). Disarmed until the owner arms it; nothing here moves funds.

What it is
  The combined stack (stack_combo, section 80: half stack_best fixed, half stack_dyn governed) on the owner's own mainnet account, with three differences from the testnet copy:
  - capital: the book is sized on min(account equity, cap_usd). The active cap is cap_usd in state/mainnet/config.json; a fresh install
    starts at DEFAULT_CAP_USD ($5,000, owner 2026-11-16). Raising it is the owner's decision in the app, up to HARD_CAP_USD ($250,000,
    owner 2026-11-24); above that it needs a code change. A cap change disarms.
  - shares: dynamic.mainnet_shares(): never above what the owner approved. A cut applies at once; an increase waits for the owner.
  - hedge: off by default. The HYPE spot-and-short sleeve (MainnetSpot, docs/design/mainnet_spot_leg.md) runs only on a unified account,
    with oms_switches.MAINNET_SPOT_HEDGE on and a hedge_share in config.json: spot bought first, the short never past the spot held.
  Its own limits: a 10 % drawdown from peak or a 3 % day flattens the book and holds it flat until the owner resets risk.json (owner,
  2026-11-16). Both are checked on the capped book and on the account's own value (limit_equity). A deposit or withdrawal in the
  account's ledger is taken out of the peak and the day's start (oms_switches.TRANSFER_ADJUST, _adjust_risk_for_transfers), so
  sweeping profits out does not read as a loss; with that switch off it does, and risk.json is reset by hand after moving money out. The venue refuses any order that would take real margin use past MARGIN_MAX.

Keys
  An API wallet (agent) the owner creates on app.hyperliquid.xyz and approves for the account. An agent can place and cancel orders and
  can never withdraw or transfer. The key lives only in the owner's launcher (state/mainnet/run.ps1, which this repository never reads)
  and in the loop's process. The exchange object is wrapped so nothing but an order or a cancel by client id can be signed.

Stops on the exchange (exch_stops.py; off unless exch_stops is set in state/mainnet/config.json)
  The limits above run on this PC. With the switch on, each pass also leaves one reduce-only stop order resting on Hyperliquid for every
  position, 20 % from the mid, which works while the PC is off. It changes nothing the loop decides.

Arming
  readiness() must be all green, then the owner types ARM MAINNET $<cap> in the app. state/mainnet/ARMED records who and when.
  Disarming, HALT and FLATTEN are always one click: they only take risk off.

  python -m apex.live.mainnet --check        the readiness list (public reads only, no key)
  python -m apex.live.mainnet --dry-run      what the first pass would send at the cap, on a paper copy: nothing is signed
  python -m apex.live.mainnet --loop         the armed loop (the owner's launcher only): a full pass hourly at :25, limits every 5 minutes
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import ROUND_FLOOR, Context, Decimal, DecimalException, Inexact, InvalidOperation, localcontext
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import pandas as pd
import requests

from ..desk.execution import (BATCH_MAX, CCXT_QUIET, LEG_FILLED, LEG_REFUSED, LEG_UNSENT, MARGIN_SKIP, MAX_SLIPPAGE, NOT_OPENABLE, STALE_SKIP,
                              VENUE_SKIP, BatchLeg, Fill, Order, Venue, price_band_breach, send_batch, sent_price)
from ..fsutil import is_corrupt, read_json_safe, replace_retry, write_durable
from . import exch_stops as xs
from . import hl_core_exec as hx
from . import inflight

MAINNET_API = "https://api.hyperliquid.xyz"
INFO_POST: Callable = hx.INFO_POST     # W62 G-2: default for every public info read here (http_keepalive.post; see hl_core_exec.INFO_POST)
STATE = Path("state/mainnet")
BOOK = STATE / "book"
CONFIG = STATE / "config.json"
ARMED = STATE / "ARMED"
HALT = STATE / "HALT"
# R-002 (audit 2026-12-05, CEIL-5): the fleet-wide phone kill (apex.telegram_killswitch_bot "/halt all") writes this file; the loop reads
# it as its own HALT (halt_in_place). Relative to the working directory, as STATE is; deploy/compose.yml mounts ../state into mainnet.
GLOBAL_HALT = Path("state/paper/GLOBAL_HALT")
FLATTEN = BOOK / "FLATTEN"                      # hl_core_exec.cycle's own operator flatten: closes everything and holds it flat
LAUNCHER = STATE / "run.ps1"                     # the owner's; its content is never read here
SERVER_KEY = STATE / "server_key.json"           # on a server, where there is no launcher: deploy/mainnet_start.py's record that the key check passed. No key in it
DRY = STATE / "dry_run.json"
READY = STATE / "readiness.json"
HARD_CAP_USD = 250_000.0                         # owner, 2026-11-24: raised from $5,000 to $250,000 ceiling for $100k+ multi-venue scaling; active cap stays in config.json
DEFAULT_CAP_USD = 5_000.0                        # safe fresh-install default; owner raises cap_usd in Go live up to HARD_CAP_USD
MIN_EQUITY_USD = 100.0
MIN_ORDER_USD = 10.0
MARGIN_MAX = 0.80
# The margin check before an opening order read the whole account each time: six reads, 1.3 s from this PC (measured 2026-11-17: 222 ms a
# read on a new connection), so a first pass of 70 orders took over two minutes and its last orders were priced from a two-minute-old mid.
# The account is now read at most every MARGIN_TTL_S; between readings each opening order sent is added to the figure at the margin it
# takes at its market's own leverage (activeAssetData, read once a pass for each market opened; 1x, the high side, when it cannot be read).
# At 1x for every order, as until 2026-11-18, a 2x book's first pass refused 7 of its 12 orders at "91% over 80%" (lane G).
MARGIN_TTL_S = 5.0
ALLOWED_ACTIONS = ("order", "cancelByCloid")
PLAIN_MODES = ("default", "disabled")
UNIFIED = "unifiedAccount"                       # one pot of dollars for spot and perps: read as measured on the testnet (account_read)
MODES_OK = PLAIN_MODES + (UNIFIED,)              # portfolio margin and anything else: not measured, not accepted
# A readiness item that can fail for a passing reason: the exchange did not answer, or the testnet twin missed its hour. Disarming on
# one of these ended the loop and left any open real positions with no stop running. They hold instead (one_pass).
SOFT_ITEMS = ("account", "testnet")
HELD = STATE / "held.json"
HOLD_ALERT_MIN = 15.0
DEFAULTS = {"cap_usd": DEFAULT_CAP_USD, "max_dd": 0.10, "max_day": 0.03, "runner": "stack_combo", "address": "", "agent_address": "", "hedge": False,
            "builder": True,
            # Protective stops resting on the exchange (exch_stops.py). Off: no trigger order is built, and the signer refuses one.
            "exch_stops": False, "exch_stop_pct": xs.STOP_PCT,
            # The audit's kill-path fixes (2026-11-21, docs/audit/pending_fixes). info_retry and exch_stop_trail are OFF until the owner
            # sets the JSON value true: info_retry (E02) asks a public read again when the venue did not answer; exch_stop_trail (E05) never
            # moves a stop away from the price. arm_signed (Y07) counts only an ARMED that arm() wrote as armed; flatten_keeps_stops (E03,
            # E04) leaves the reduce-only stops resting while a flatten closes the book. Both ON since the audit of 2026-12-05 (R-001,
            # R-017); Go live (arm()) sets both to true in config.json where a saved file holds them otherwise (ARM_REQUIRES), and a saved
            # arm_signed false is not honoured (ARM_SIGNED_ALWAYS).
            "info_retry": False, "flatten_keeps_stops": True, "exch_stop_trail": False, "arm_signed": True,
            # Latency and pilot-shape switches (2026-12-01), OFF until the owner sets the JSON value true: mainnet_batch_orders sends a pass's
            # orders as one signed action per group (MainnetVenue.submit_many); carry_sameday trades the same-day carry signal (carry_targets);
            # pilot_renorm scales the carry down so no leg passes MAX_COIN instead of clipping legs one by one (renorm_carry, S01).
            "mainnet_batch_orders": False, "carry_sameday": False, "pilot_renorm": False,
            # Three-plane isolation (AGENTS.md, W62 I-4), both set by hand in config.json, never by set_config:
            # forbidden_addresses lists addresses APEX must never trade as (Intafaced's standard-mode builder-fee address first); readiness
            # fails (arming is refused, and an armed loop goes close-only with its stops kept: policy_keys) when the account or the API
            # wallet is one of them, or when the list is not a list of 0x addresses. allow_non_unified_mode: APEX trades a unified account
            # only; a standard ("default") or "disabled" mode fails readiness the same way unless the owner sets this to the JSON value true.
            "forbidden_addresses": [], "allow_non_unified_mode": False,
            # R-047 (CEIL-1), set by hand like forbidden_addresses: the master's sub-accounts the owner accepts the API wallet can also trade.
            # Empty: any sub-account fails readiness (agent_scope), as does any API wallet on the account other than agent_address.
            "allowed_sub_accounts": []}
SWITCHES =("info_retry", "flatten_keeps_stops", "exch_stop_trail", "arm_signed", "mainnet_batch_orders", "carry_sameday", "pilot_renorm")
# The HYPE spot leg (docs/design/mainnet_spot_leg.md). config.json hedge_share is the owner's share of the book for it, set by hand (never by
# set_config); spot HYPE is not collateral on a unified account, so each buy leaves the account at most HEDGE_BUILD_MARGIN margin use after its
# short, 30 points under MARGIN_MAX for the rest of the book and a rally against the short. One buy a pass is at most one sweep (SLICE_USD).
HEDGE_SHARE_MAX = 0.5
HEDGE_BUILD_MARGIN = 0.50
HEDGE_BUY_MAX_USD = hx.SLICE_USD
HEDGE_FILE = "hedge.json"                        # in the book's folder: "outside", the spot HYPE the account held before the sleeve first ran
# W62 A-15: with HYPE held and no fresh HYPE mid, the spot leg is valued at the last good mid (kept with its time on the pass's exchange
# object, MainnetVenue._hype_price) while that mid is at most this many seconds old, and at 0 after that (or with none kept, as after a
# restart). Either way the pass is close-only (nothing new opens, the spot buy is refused); a missing price inside this window cannot
# by itself trip a limit or a FLATTEN, while a loss measured on a fresh or still-valid price trips as before.
HYPE_PX_MAX_AGE_S = 15 * 60.0


def hedge_share(cfg: Mapping) -> float:
    """The sleeve's share of the book: config hedge_share when it is a number in (0, HEDGE_SHARE_MAX], otherwise 0 (which unwinds it)."""
    v = cfg.get("hedge_share")
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return 0.0
    v = float(v)
    return v if math.isfinite(v) and 0.0 < v <= HEDGE_SHARE_MAX else 0.0
# Builder markets (commodities, indices, FX on the xyz dex; owner, 2026-11-17: "should be in the pilot if it checks out"). Checked that day
# against mainnet (trading.builder_check): all ten the stack holds are listed, quoted in USDC, with $63k to $6.8M resting within 0.5 % for
# legs of $57 to $290, and the installed ccxt lists them. They are traded only
#   - under a unified account, where one USDC balance backs Hyperliquid's own perps and the xyz dex alike. A standard account keeps a
#     separate balance on each dex, and moving money there is a transfer this loop can never make;
#   - in cross-margin markets (CL, SILVER, SP500, XYZ100 that day). An isolated-only one (EUR, JPY, COPPER, EWJ, NATGAS, TLT) opens at the
#     account's leverage for that market, up to 50x, and how a unified account reports isolated margin has not been measured, so the
#     equity the stops read could be wrong by that margin. They stay out until that is measured on the live account;
#   - until a builder order fails: the testnet's xyz books are empty, so the first live order is the first test of this path. A failed
#     opening order writes BUILDER_OFF, the owner is told, and no new builder market is opened until the file is removed.
BUILDER_DEX = "xyz"
BUILDER_OFF = STATE / "BUILDER_OFF"


def builder_markets(mode: Optional[str], cfg: Optional[dict] = None, modes: Optional[Dict[str, dict]] = None) -> set:
    """The builder markets this account may open now. Empty unless the account is unified, the switch is on and no builder order has failed."""
    cfg = cfg or config()
    if not cfg.get("builder") or mode != UNIFIED or BUILDER_OFF.exists():
        return set()
    if modes is None:
        from . import stack_exec as se
        modes = se.margin_modes()
    return {c for c, m in (modes or {}).items() if c.startswith(BUILDER_DEX + ":") and isinstance(m, dict) and m.get("mode") == "cross" and not m.get("delisted")}
TESTNET_MAX_AGE_H = 2.0
TESTNET_CLEAN_H = 24.0
DRY_MAX_AGE_H = 24.0
LOOP_MINUTE = 25                                 # after the testnet copy's :20 pass
MAX_GROSS, MAX_COIN, MAX_TURNOVER = 2.0, 0.05, 4.0   # the pilot's own risk officer limits: with no hedge there is no margin model to fit, so
                                                     # the book is scaled to 2x gross and 5 % a coin (owner, 2026-11-20: was 25 %; at a 10 % exchange stop one coin then loses at most 0.5 %), and the venue still refuses past MARGIN_MAX
WATCH_MIN = 5
LOCK = STATE / ".lock"                           # the mainnet book's own writer lock: never the testnet runners' (stack_exec.LOCK)
LOCK_WAIT_S = 120.0
FULL_PASS = STATE / "full_pass.json"             # the UTC hour of the last full pass: one a hour, the first look at or after :LOOP_MINUTE
# A unique name for each machine that may arm (APEX_HOST_ID). "apex-server" was deploy/compose.yml's default until 2026-11-18: two
# servers left at it would each take the other's ARMED, stops and orders for their own.
SHARED_HOST_IDS = ("apex-server",)
AGENT_EXPIRY_WARN_D = 14.0                       # a readiness line warns when the API wallet expires within this many days
# Order ids on mainnet carry this system's mark and the machine's tag (exch_stops.host_tag), so a fill under an id another machine made
# is seen: two loops on one account (review, 2026-11-18). The rest of the id is fixed by the planner's own id, so a retry still dedupes.
ORDER_PREFIX = "0x" + hashlib.sha256(b"apex.live.mainnet.order").hexdigest()[:8]
FOREIGN = STATE / "foreign_fills.json"
KEY_GUARD = STATE / "KEY_GUARD"                  # audit V03, the owner's switch (a file, OFF while absent): fills with no client id count as foreign
MANUAL = STATE / "MANUAL"                        # the owner: "I am trading by hand now". Under KEY_GUARD it keeps hand fills unflagged for MANUAL_H
MANUAL_H = 24.0
FILLS_LOOKBACK_H = 6.0                           # fills read each pass: the last 6 hours, and never from before the ARMED file's own time
# Every client order id this machine sends, appended BEFORE the order goes (so a crash cannot leave one of ours unrecorded), kept for
# SENT_KEEP_D days. A fill under an id that is neither in it nor one of this machine's stops is another loop's (review, 2026-11-18: a
# loop on the old code sends untagged ids, which the tag check alone cannot see). The first line holds when the record began.
SENT = STATE / "sent_cloids.jsonl"
SENT_KEEP_D = 7.0
# Legacy (pre-tag) stop ids this machine's stop record has held: remembered, as the sync drops a stop from the record once it filled or
# was cancelled, and its fill must not then read as another loop's (review of f896566, 2026-11-18). A legacy stop this machine's
# record never held is still judged: it is an older loop's.
LEGACY_SEEN = STATE / "legacy_stops.json"
FOREIGN_CHECK = STATE / "foreign_check.json"     # consecutive passes whose foreign-fill check could not run: told at FOREIGN_FAIL_TELL
FOREIGN_FAIL_TELL = 2
TRANSFER_WATERMARK = STATE / "transfer_watermark.json"     # E09 (oms_switches.TRANSFER_ADJUST): last processed non-funding transfer ms
DOCKERENV = Path("/.dockerenv")                  # inside a container the hostname changes at every rebuild: APEX_HOST_ID is required there
# Every notice to the owner goes through a durable outbox (lane E1, 2026-11-18): until then a notice whose sending failed was lost, and
# told.json recorded it as told anyway, so a DISARMED sent while the internet was down never reached the phone. A notice stays in
# OUTBOX until the phone (ntfy) took it, retried at every pass and by the hourly tick, with a backoff, at most OUTBOX_MAX_TRIES times;
# one past its tries stays in the file and hl_status reports it. Notices are deduplicated by id while they wait.
OUTBOX = STATE / "outbox.jsonl"
OUTBOX_LOCK = STATE / "outbox.lock"
OUTBOX_MAX_TRIES = 60
OUTBOX_BACKOFF_MAX_MIN = 60.0
OUTBOX_PER_FLUSH = 5                             # a pass offline must not spend minutes on timeouts: the rest wait for the next flush
OUTBOX_KEEP_D = 7.0
RISK = BOOK / "risk.json"
LEV_CACHE = STATE / "leverage.json"              # each market's leverage on the account, as activeAssetData last said (weight 20 a read)
LEV_TTL_H = 12.0
LEV_READS_PER_PASS = 10                          # the reads leverage() makes a pass by itself, outside the warm-up below
# The warm-up (Track 2 P1, 2026-11-27: at 10 reads a pass, a fresh 42-order pass held up to half back at the margin ceiling). Before a
# pass's first opening (its reductions sort first and have gone), every planned opening's market not in LEV_CACHE is read, paced as a read
# that yields to orders (ratelimit "research"), until LEV_WARM_MAX reads, LEV_WARM_S or LEV_WARM_FAILS failures in a row; the rest at 1x.
LEV_WARM_MAX = 45                                # 900 weight: ratelimit's CAPACITY less its trade RESERVE, never the whole minute
LEV_WARM_S = 30.0
LEV_WARM_FAILS = 3
LEV_READ_TIMEOUT_S = 5.0


def _hours_since(iso) -> Optional[float]:
    try:
        t = pd.Timestamp(str(iso))
        t = t.tz_localize("UTC") if t.tzinfo is None else t
        return float((pd.Timestamp.now(tz="UTC") - t) / pd.Timedelta(hours=1))
    except (ValueError, TypeError):
        return None


def _lev_of(entry) -> Optional[float]:
    """A LEV_CACHE entry's leverage while it is good: younger than LEV_TTL_H, finite and at least 1. None otherwise."""
    if not isinstance(entry, dict):
        return None
    age, v = _hours_since(entry.get("at")), _lev_num(entry.get("lev"))
    return v if age is not None and 0 <= age <= LEV_TTL_H and v is not None else None


def _lev_num(v) -> Optional[float]:
    """v as a leverage: a finite number of at least 1 (never a bool), else None."""
    try:
        x = None if isinstance(v, bool) else float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return x if x is not None and math.isfinite(x) and x >= 1.0 else None


def _lev_read(address: str, coin: str, post: Callable) -> Tuple[Optional[float], bool]:
    """One activeAssetData read (LEV_READ_TIMEOUT_S): (the market's cross leverage or None, whether the read itself failed). An answer
    that is not cross or not a leverage is None but no failure: an isolated market must not end the warm-up for the markets after it."""
    try:
        r = post(MAINNET_API + "/info", json={"type": "activeAssetData", "user": address, "coin": coin}, timeout=LEV_READ_TIMEOUT_S)
        r.raise_for_status()
        lev = r.json()["leverage"]
        if not isinstance(lev, dict):
            raise TypeError("leverage is not an object")
    except Exception:                                # requests and JSON raise many types: not read is 1x, the high side
        return None, True
    return (_lev_num(lev.get("value")) if lev.get("type") == "cross" else None), False


def warm_leverage(address: str, coins, post: Callable = INFO_POST, known: Optional[Mapping[str, float]] = None,
                  clock: Callable[[], float] = time.monotonic, sleep: Optional[Callable] = None) -> dict:
    """Each coin's leverage for the margin check before an opening order (see LEV_WARM_MAX): from known (this pass's own), LEV_CACHE, or
    a paced read. {"lev": every coin, 1.0 where not read, "cached", "read", "failed", "skipped"}. Writes the cache once. Never raises."""
    coins = sorted({str(x) for x in coins if x})
    if not address:                                  # no account: nothing to read, and a cached figure is no account's
        return {"lev": dict.fromkeys(coins, 1.0), "cached": 0, "read": 0, "failed": 0, "skipped": len(coins)}
    known, cache = known or {}, _load(LEV_CACHE)     # _load: {} when there is no cache or it does not read
    out: dict = {"lev": {}, "cached": 0, "read": 0, "failed": 0, "skipped": 0}
    try:
        from .. import ratelimit
    except ImportError:
        ratelimit = None
    fresh: Dict[str, dict] = {}
    start, fails = clock(), 0
    for c in coins:
        v = known.get(c) if c in known else _lev_of(cache.get(c))
        if v is not None:
            out["lev"][c], out["cached"] = v, out["cached"] + 1
            continue
        left = LEV_WARM_S - (clock() - start)
        go = fails < LEV_WARM_FAILS and out["read"] + out["failed"] < LEV_WARM_MAX and left > 0
        if go and ratelimit is not None:
            try:
                go = ratelimit.acquire(20, "research", max_wait=left, sleep=sleep)
            except Exception:                        # the budget is bookkeeping: its own fault never stops the read
                go = True
        x, hard = _lev_read(address, c, post) if go else (None, False)
        if not go:
            out["skipped"] += 1
        elif x is None:                              # only a failed read counts towards LEV_WARM_FAILS, not an isolated answer
            fails, out["failed"] = (fails + 1 if hard else 0), out["failed"] + 1
        else:
            fails, out["read"] = 0, out["read"] + 1
            fresh[c] = {"lev": x, "at": pd.Timestamp.now(tz="UTC").isoformat(timespec="seconds")}
        out["lev"][c] = 1.0 if x is None else x
    if fresh:
        try:
            _save(LEV_CACHE, {**_load(LEV_CACHE), **fresh})
        except OSError:
            pass
    return out
# The loop's sign of life for apex/live/quiet_alert.py, written at the END of every pass whose limit check completed. stack_exec.run's own
# book/last_watch.json is written before the pass trades, so a pass that crashed after its orders still looked alive (lane G, 2026-11-18).
ALIVE = STATE / "alive.json"


def is_mainnet_url(url) -> bool:
    """https, and the host exactly Hyperliquid's mainnet API. Until 2026-11-18 this was a prefix test, which
    https://api.hyperliquid.xyz.example.com also passed (security review; nothing in this code builds such a URL)."""
    from urllib.parse import urlsplit
    try:
        u = urlsplit(str(url).strip())
        return u.scheme == "https" and u.hostname == urlsplit(MAINNET_API).hostname and u.port in (None, 443) and not u.username
    except ValueError:
        return False


# ------------------------------------------------------------------------------------------------ config and flags
def _load(p: Path) -> dict:
    """The file's JSON object, {} when there is none. A damaged file falls back to its .bak and the owner hears once
    (fsutil.read_json_safe). A risk.json that does not read is never "not tripped": it reads as {"tripped": RISK_UNREADABLE}, whatever
    its .bak holds (fail closed, lane E1)."""
    if Path(p).name == "risk.json" and is_corrupt(p):
        return {"tripped": RISK_UNREADABLE}
    try:
        d = read_json_safe(Path(p), {})
    except OSError:
        return {}
    return d if isinstance(d, dict) else {}


def _save(p: Path, d: dict) -> None:
    """Durable and atomic, with a temporary name of its own (fsutil.write_durable: flushed to disk before the rename, the last good
    version kept as .bak): one_pass and the hourly tick (fund_tick's mainnet_readiness) both write readiness.json, and through one
    shared .tmp name one could move the other's half-written file into place (review, 2026-11-18)."""
    write_durable(Path(p), d, indent=1, default=str)


RISK_UNREADABLE = "state/mainnet/book/risk.json could not be read (damaged), so it counts as tripped"


def risk_tripped(path: Optional[Path] = None) -> str:
    """Why the mainnet book's limit tripped, "" when it has not. FAILS CLOSED: a risk.json that exists and does not read (zeros after
    a power cut, half a document) is RISK_UNREADABLE, never "not tripped" (lane E1 audit, 2026-11-18: it read as {} and so as clear)."""
    from . import oms_switches as sw
    p = Path(path or RISK)
    if is_corrupt(p):
        return RISK_UNREADABLE
    try:
        d = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except (OSError, ValueError):
        return RISK_UNREADABLE
    if not isinstance(d, dict):
        return RISK_UNREADABLE
    tripped = str(d.get("tripped") or "") or hx.unsaved_trip(p)     # review of #633: a trip acted on that could not be saved (a full disk)
    if not tripped and sw.BAK_TRIP_STICKY:
        try:
            bak = json.loads(p.with_name(p.name + ".bak").read_text(encoding="utf-8"))
            if isinstance(bak, dict) and bak.get("tripped"):
                tripped = str(bak["tripped"])
        except (OSError, ValueError):
            pass
    return tripped


def config(path: Path = CONFIG) -> dict:
    return {**DEFAULTS, **_load(path)}


def _addr(a) -> str:
    a = str(a or "").strip()
    if a and not (a.startswith("0x") and len(a) == 42 and all(c in "0123456789abcdefABCDEF" for c in a[2:])):
        raise ValueError(f"not an address: {a[:12]}...")
    return a


def set_config(updates: dict, path: Path = CONFIG) -> dict:
    """Only the account address, the agent's address, a cap at or under HARD_CAP_USD and the switch and distance of the stops that rest
    on the exchange can be set here. The limits are fixed by the owner's decision of 2026-11-16 and change only in code. A cap change
    disarms: the owner arms again at the new figure. The exchange stops can only take risk off, so changing them does not.
    Only the keys already in the file and the keys set here are written (review of #640): writing {**DEFAULTS, **file} back froze the
    defaults of the day into config.json, so a later safer default never reached a config the app had saved once."""
    from . import stack_exec as se
    lock_path = Path(path).parent / ".cfg.lock"
    with se.state_lock(wait_s=10.0, path=lock_path):
        raw = _load(path)
        c = {**DEFAULTS, **raw}
        allowed = {"address", "agent_address", "cap_usd", "exch_stops", "exch_stop_pct", "exch_stop_by_weight", "exch_stop_leg_loss", *SWITCHES}
        bad = set(updates) - allowed
        if bad:
            raise ValueError(f"not settable here: {', '.join(sorted(bad))}")
        if "address" in updates:
            c["address"] = _addr(updates["address"])
        if "agent_address" in updates:
            c["agent_address"] = _addr(updates["agent_address"])
        if c["address"] and c["agent_address"] and c["address"].lower() == c["agent_address"].lower():
            raise ValueError("the agent must be an API wallet, not the account itself: the account's own key can withdraw")
        if "exch_stops" in updates:
            if not isinstance(updates["exch_stops"], bool):
                raise ValueError("exch_stops is true or false")
            c["exch_stops"] = updates["exch_stops"]
        for k in SWITCHES:
            if k in updates:
                if not isinstance(updates[k], bool):
                    raise ValueError(f"{k} is true or false")
                c[k] = updates[k]
        if "exch_stop_pct" in updates:
            c["exch_stop_pct"] = xs.pct_of({"exch_stop_pct": updates["exch_stop_pct"]})       # 10 % to 50 %: see exch_stops.PCT_MIN
        if "exch_stop_by_weight" in updates:                 # the owner's switch (2026-11-20 decision list): each leg's stop sized to lose at most leg_loss
            if not isinstance(updates["exch_stop_by_weight"], bool):
                raise ValueError("exch_stop_by_weight is true or false")
            c["exch_stop_by_weight"] = updates["exch_stop_by_weight"]
        if "exch_stop_leg_loss" in updates:
            c["exch_stop_leg_loss"] = xs.leg_loss_of({"exch_stop_leg_loss": updates["exch_stop_leg_loss"]})
        if "cap_usd" in updates:
            message = f"cap must be between ${MIN_EQUITY_USD:,.0f} and ${HARD_CAP_USD:,.0f}"
            try:
                cap_d = _finite_dec(updates["cap_usd"], "cap_usd")
            except RuntimeError as e:
                raise ValueError(message) from e
            if not Decimal(MIN_EQUITY_USD) <= cap_d <= Decimal(HARD_CAP_USD):
                raise ValueError(message)
            cap = float(cap_d)
            if cap != float(c["cap_usd"]):
                disarm("cap changed")
            c["cap_usd"] = cap
        _save(path, {k: v for k, v in c.items() if k in raw or k in updates})
        return c


def arm_phrase(cfg: Optional[dict] = None) -> str:
    return f"ARM MAINNET ${float((cfg or config())['cap_usd']):,.0f}"


ARM_REQUIRES = ("flatten_keeps_stops", "arm_signed")     # Go live turns each on in config.json and never arms with one off (R-001, R-017)
ARM_KEY = "arm.key"                              # next to ARMED: the secret arm() signs the record with (audit Y07). Never shown or sent


def _arm_mac(rec: dict, key: bytes) -> str:
    body = json.dumps({k: v for k, v in rec.items() if k != "mac"}, sort_keys=True, separators=(",", ":"), default=str)
    return hmac.new(key, body.encode(), hashlib.sha256).hexdigest()


def _arm_key(folder: Path, create: bool = False) -> Optional[bytes]:
    """The signing secret, made on first use (owner-only file mode where the system has one). None when there is none and none is made."""
    p = Path(folder) / ARM_KEY
    if create and not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(secrets.token_hex(32))
        except FileExistsError:
            pass
    try:
        k = p.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return k.encode() if len(k) >= 32 else None


# R-001 (audit 2026-12-05, review of #640): only an ARMED that arm() signed counts, whatever config.json says. The app's saves had frozen
# arm_signed as false in the owner's config (set_config wrote the defaults of the day), and a saved false cannot be told from a chosen one,
# so a false there no longer lets a hand-written record arm. Code, not config: only a test of other behaviour sets it False (tests/conftest.py).
ARM_SIGNED_ALWAYS = True


def arm_signature_required(cfg: Optional[dict] = None) -> bool:
    return ARM_SIGNED_ALWAYS or switch_on("arm_signed", cfg)


def _flag_present(p: Path) -> bool:
    """A kill flag is there unless the OS says it is not: a path that cannot be looked at (a permission error, a broken mount) counts as
    present, so an entry fails closed. Only "no such file" or "not a folder" reads as absent."""
    try:
        os.stat(p)
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True


def halt_in_place() -> bool:
    """Every HALT check the loop makes: this loop's own state/mainnet/HALT, or the fleet-wide state/paper/GLOBAL_HALT (R-002). Either one:
    nothing new opens; the limits, a trip's or a FLATTEN's closes and the reductions still act, and the stops resting stay. Never raises."""
    return _flag_present(HALT) or _flag_present(GLOBAL_HALT)


def armed(path: Path = ARMED) -> Optional[dict]:
    """The ARMED record, or None. Only a record arm() signed counts (audit Y07, R-001: ARM_SIGNED_ALWAYS): one written by hand, by a
    script or copied in from elsewhere is not armed, which can only take risk off."""
    p = Path(path)
    if not p.exists():
        return None
    rec = _load(p)
    if arm_signature_required(config(p.parent / CONFIG.name)):
        key = _arm_key(p.parent)
        if key is None or not hmac.compare_digest(str(rec.get("mac") or ""), _arm_mac(rec, key)):
            return None
    return rec


def host_id(env: Mapping[str, str] = os.environ) -> str:
    """This machine, as ARMED records it: APEX_HOST_ID where it is set (a container's own hostname changes each time it is rebuilt, so
    deploy/compose.yml gives the app and the loop one name), otherwise the hostname. deploy/mainnet_start.py names the host the same way,
    and so does exch_stops.host_id, whose tag is in this machine's order and stop ids."""
    return xs.host_id(env)


def bad_host(host: str) -> Optional[str]:
    """Why this machine's name may not arm or run the loop, or None. A name another machine may share is no name: ARMED, the order ids
    and the stops would all read as this machine's on both."""
    h = str(host or "").strip()
    if not h:
        return "this machine has no name: set APEX_HOST_ID"
    if h.lower() in SHARED_HOST_IDS:
        return (f"this machine is named {h!r}, the old default every server shared: set APEX_HOST_ID in deploy/.env to a name no other "
                "machine uses, then recreate the services")
    return None


def host_problem(env: Mapping[str, str] = os.environ) -> Optional[str]:
    """bad_host, and in a container (DOCKERENV) an APEX_HOST_ID that is not set: the container's hostname is new at each rebuild, so its
    ARMED, order ids and stops would read as another machine's after every rebuild."""
    if DOCKERENV.exists() and not str(env.get("APEX_HOST_ID") or "").strip():
        return "set APEX_HOST_ID: in a container the hostname changes at every rebuild. Set it in deploy/.env to a name no other machine uses"
    return bad_host(host_id(env))


def agent_of(key: str) -> Optional[str]:
    """The public address a private key signs as (lower case), or None when it is not a private key. Nothing derived from the key but
    that public address leaves here: eth_account's message is dropped."""
    try:
        from eth_account import Account
        return str(Account.from_key(key).address).lower()
    except Exception:                                # eth_account raises several types; the message could carry the key
        return None


def key_refusal(key: str, cfg: dict) -> Optional[str]:
    """Why this key may not sign for the account, or None. It must be the API wallet the app checks (agent_address, which readiness
    finds approved on the account) and never the account's own key, which can withdraw. Never returns or prints the key."""
    account, agent = str(cfg.get("address") or "").lower(), str(cfg.get("agent_address") or "").lower()
    signer = agent_of(key)
    if signer is None:
        return "HL_MAINNET_AGENT_KEY is not a private key"
    if signer == account:
        return "HL_MAINNET_AGENT_KEY is the ACCOUNT'S OWN key, which can withdraw: remove it and use the API wallet's key"
    if not agent or signer != agent:
        return f"HL_MAINNET_AGENT_KEY belongs to {signer[:6]}..{signer[-4:]}, not the API wallet entered in the app ({agent[:6]}..{agent[-4:]})"
    return None


def order_cloid(cloid: str, host: Optional[str] = None) -> str:
    """The id a planned order goes out under on mainnet: ORDER_PREFIX, this machine's tag, then 64 bits fixed by the planner's id."""
    return ORDER_PREFIX + xs.host_tag(host) + hashlib.sha256(str(cloid).encode()).hexdigest()[:16]


def foreign_cloid(c, host: Optional[str] = None) -> bool:
    """An id this system makes (an order or a stop) under another machine's tag."""
    if not isinstance(c, str) or len(c) != 34:
        return False
    c = c.lower()
    for pre in (ORDER_PREFIX, xs.STOP_PREFIX_V2):
        if c.startswith(pre):
            return c[len(pre):len(pre) + 8] != xs.host_tag(host)
    return False


def armed_elsewhere(rec: Optional[dict] = None, env: Mapping[str, str] = os.environ) -> Optional[str]:
    """The machine ARMED was made on when that is not this one, else None. ARMED is a file in state/, and state/ is what gets copied from
    one machine to another: a loop started on a copy would trade the same account toward the same book a second time (2026-11-17, "never
    two armed loops on one account"). An ARMED with no host was made before arm() recorded one and is accepted as it always was."""
    rec = armed() if rec is None else rec
    host = str((rec or {}).get("host") or "").strip()
    return host if host and host != host_id(env) else None


REQUIRE_TESTNET_ENV = "APEX_REQUIRE_TESTNET_GATE"
_LAUNCHER_TEMPLATE = Path(__file__).resolve().parents[2] / "scripts" / "mainnet_run.ps1.template"
_LAUNCHER_PLACEHOLDER_RE = re.compile(
    r"""(?im)^\s*\$env:HL_MAINNET_(?:ADDRESS|AGENT_KEY)\s*=\s*["']\s*(?:|[^"']*(?:YOUR_|REPLACE_ME|PLACEHOLDER|CHANGEME)[^"']*)\s*["']"""
)


def require_testnet_gate(env: Mapping[str, str] = os.environ) -> bool:
    """Zero-Testnet posture (2026-12-02): retired testnet never blocks arm() or holds one_pass() unless opted in via APEX_REQUIRE_TESTNET_GATE=1."""
    return str(env.get(REQUIRE_TESTNET_ENV, "")).strip().lower() in ("1", "true", "yes", "on")


LAUNCHER_UNREADABLE = "state/mainnet/run.ps1 could not be read"
LAUNCHER_EMPTY = "state/mainnet/run.ps1 is empty: fill in your account address and API wallet key"
# R-170 (audit 2026-12-05): a launcher read that fails (a Windows file lock, an antivirus scan) or finds the file emptied (an editor's
# truncate-then-write save) is a passing state, not a broken identity: the running loop already holds the key in its environment. Soft:
# the armed loop holds (nothing opens; a FLATTEN and the limits still close) and reads it again next pass. arm() still refuses on it.
LAUNCHER_PASSING = (LAUNCHER_UNREADABLE, LAUNCHER_EMPTY)


def _launcher_is_unfilled(path: Path) -> Optional[str]:
    """Non-secret reason if run.ps1 is still an unfilled template or empty; None if filled. Never prints or returns secret values."""
    try:
        raw = path.read_bytes()
    except OSError:
        return LAUNCHER_UNREADABLE
    enc = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    text = raw.decode(enc, errors="ignore").replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        return LAUNCHER_EMPTY
    norm = text.encode("utf-8")
    for tpl in (Path("scripts/mainnet_run.ps1.template"), _LAUNCHER_TEMPLATE):
        try:
            if tpl.is_file():
                tpl_text = tpl.read_bytes().decode("utf-8-sig", errors="ignore").replace("\r\n", "\n").replace("\r", "\n")
                if hashlib.sha256(norm).digest() == hashlib.sha256(tpl_text.encode("utf-8")).digest():
                    return "state/mainnet/run.ps1 still matches the unfilled template: fill in your account address and API wallet key"
                break
        except OSError:
            pass
    if "0xYOUR_ACCOUNT_ADDRESS" in text or "0xYOUR_API_WALLET_PRIVATE_KEY" in text or _LAUNCHER_PLACEHOLDER_RE.search(text):
        return "state/mainnet/run.ps1 still has unfilled template placeholders: fill in your account address and API wallet key"
    return None


def key_in_place(cfg: Optional[dict] = None, env: Mapping[str, str] = os.environ) -> Tuple[bool, str]:
    """(whether the key step is done, what to show). No key value leaves here. On the PC the step is the owner's launcher file
    (checked against the unfilled template). A server has no launcher: its key sits in an env file, and deploy/mainnet_start.py
    writes SERVER_KEY while that key is the API wallet this config names, on the machine that checked it."""
    if LAUNCHER.exists():
        unfilled = _launcher_is_unfilled(LAUNCHER)
        if unfilled:
            return False, unfilled
        return True, "state/mainnet/run.ps1 (from scripts/mainnet_run.ps1.template, filled in by the owner)"
    k = _load(SERVER_KEY)
    if k.get("ok") is True:
        agent = str((cfg or config()).get("agent_address") or "").lower()
        if not agent or str(k.get("agent_address") or "").lower() != agent:
            return False, "the server's key was checked for another API wallet than the one entered here: restart the mainnet service"
        if str(k.get("host") or "") != host_id(env):
            return False, f"the key was checked on {k.get('host')!r} and this is {host_id(env)!r}: state/mainnet/server_key.json belongs to that machine"
        return True, f"the server's env file holds the key of the API wallet entered here (checked {k.get('checked', '')} by the mainnet service)"
    return False, "state/mainnet/run.ps1 (from scripts/mainnet_run.ps1.template, filled in by the owner); on a server, the env file of the mainnet service (deploy/README.md)"


def _arm_token(rec: Optional[dict]) -> Optional[tuple]:
    """Identity tuple binding a pass and its signer to the exact ARMED record that authorized it."""
    if not isinstance(rec, dict):
        return None
    return (rec.get("arm_id"), rec.get("at"), rec.get("cap_usd"), rec.get("runner"), rec.get("host"), rec.get("mac"))


def arm(phrase: str, now: Optional[pd.Timestamp] = None, by: str = "owner", post: Callable = INFO_POST, check: Optional[Callable] = None) -> dict:
    from . import stack_exec as se
    cfg = config()
    if phrase.strip() != arm_phrase(cfg):
        raise ValueError(f"type {arm_phrase(cfg)} to arm")
    r = (check or readiness)(now=now, post=post, cfg=cfg)
    ignored = {"armed"} if require_testnet_gate() else {"armed", "testnet"}
    blocking = [i for i in r["items"] if not i["ok"] and i["key"] not in ignored]
    if blocking:
        raise ValueError("not ready: " + "; ".join(i["label"] for i in blocking))
    # Re-verify config under the config lock before writing ARMED so a concurrent cap/account save cannot race with arming.
    with se.state_lock(wait_s=10.0, path=CONFIG.parent / ".cfg.lock"):
        latest = config()
        if (abs(float(latest["cap_usd"]) - float(cfg["cap_usd"])) > 1e-6
                or latest.get("runner") != cfg.get("runner")
                or str(latest.get("address") or "").lower() != str(cfg.get("address") or "").lower()
                or str(latest.get("agent_address") or "").lower() != str(cfg.get("agent_address") or "").lower()):
            raise ValueError(f"config changed while arming (cap now ${float(latest['cap_usd']):,.0f}); run readiness and arm again")
        # R-001 / R-017 (audit 2026-12-05, review of #640): Go live turns arm_signed and flatten_keeps_stops on in config.json. A config
        # the app saved before held both as false (set_config wrote the defaults of the day), and a saved false cannot be told from the
        # owner's own: arming is the owner's consent to the safer pair. Only those two keys are written, every other key kept as it is;
        # the record names what changed (config_turned_on). To undo flatten_keeps_stops, set it to false in config.json after arming
        # (the next Go live turns it on again); arm_signed false is no longer honoured (ARM_SIGNED_ALWAYS).
        raw = _load(CONFIG)
        if CONFIG.exists() and not raw:              # unreadable: never replaced by the two keys alone
            raise ValueError(f"not ready: {CONFIG} could not be read")
        turned_on = [k for k in ARM_REQUIRES if raw.get(k) is not True]
        if turned_on:
            _save(CONFIG, {**raw, **{k: True for k in turned_on}})
        off = [k for k in ARM_REQUIRES if not switch_on(k, config())]
        if off:                                      # the write did not take: never armed with them off
            raise ValueError(f"not ready: {' and '.join(off)} could not be set on in state/mainnet/config.json")
        # host: which machine armed. one_pass and the signer refuse an ARMED made on another one (armed_elsewhere).
        rec = {"arm_id": secrets.token_hex(16), "at": (now or pd.Timestamp.now(tz="UTC")).isoformat(), "by": by,
               "cap_usd": float(cfg["cap_usd"]), "runner": cfg["runner"], "host": host_id(),
               **({"config_turned_on": turned_on} if turned_on else {})}
        try:                                             # signed whatever arm_signed says, so switching it on later needs no new arming
            (ARMED.parent / ARM_KEY).unlink(missing_ok=True)       # a new secret at every arming: no earlier record (a disarmed one) verifies
            key = _arm_key(ARMED.parent, create=True)
        except OSError:
            key = None
        if key is not None:
            rec["mac"] = _arm_mac(rec, key)
        else:                                        # arm_signed is on from here (ARM_REQUIRES)
            raise ValueError(f"could not make or read {ARMED.parent / ARM_KEY}: with arm_signed on an unsigned ARMED would not count")
        _save(ARMED, rec)
        return rec


def disarm(why: str = "owner", expected_arm: Optional[dict] = None) -> bool:
    def _do_disarm() -> bool:
        if expected_arm is not None:
            cur = armed()
            if not cur or _arm_token(cur) != _arm_token(expected_arm):
                return False
        if not ARMED.exists():
            return False
        dst = ARMED.with_name(f"ARMED.disarmed_{pd.Timestamp.now(tz='UTC'):%Y%m%dT%H%M%S}")
        shutil.move(str(ARMED), str(dst))
        try:                                             # audit Y07: the disarmed record, copied back, must not verify
            (ARMED.parent / ARM_KEY).unlink(missing_ok=True)
        except OSError:
            pass
        with open(dst, "a", encoding="utf-8") as f:
            f.write(f"\n# disarmed: {why}\n")
        return True

    if expected_arm is not None:
        from . import stack_exec as se
        with se.state_lock(wait_s=10.0, path=CONFIG.parent / ".cfg.lock"):
            return _do_disarm()
    return _do_disarm()


# ------------------------------------------------------------------------------------------------ public reads (no key)
INFO_RETRY_S = (1.0, 3.0)        # audit E02 / OMS M3, with info_retry on: a read the venue did not answer is asked again after these pauses
NET_DOWN_S = 60.0                # once a read failed on the connection through every try, the next reads for this long are not retried
_net_down_until = 0.0            # time.monotonic(); while the line is down a pass fails as fast as before instead of 49 s a read


def switch_on(key: str, cfg: Optional[dict] = None) -> bool:
    """One of SWITCHES, on only as the JSON value true (as exch_stops.switched_on). A config that cannot be read counts as off."""
    try:
        return (cfg if cfg is not None else config()).get(key) is True
    except Exception:
        return False


def info(body: dict, post: Callable = INFO_POST, pause: Optional[Callable] = None):
    """A public read of the info endpoint (never an order: those go through ccxt and the signer). With info_retry on (audit E02), a 429,
    a 5xx, a timeout or a dropped connection is asked again after INFO_RETRY_S, so one lost answer no longer costs a limit or flatten
    pass five minutes (a FLATTEN made about 50 reads in a row before its first close). Another 4xx is never retried. The config is read
    only when a read fails: the answer that comes first time goes through exactly as before."""
    global _net_down_until
    for wait in INFO_RETRY_S + (None,):
        try:
            r = post(MAINNET_API + "/info", json=body, timeout=15)
            r.raise_for_status()
            return r.json()
        except requests.HTTPError as e:
            code = getattr(e.response, "status_code", None)
            if code is not None and code != 429 and code < 500:
                raise
            err, net = e, False
        except (requests.ConnectionError, requests.Timeout) as e:
            err, net = e, True
        if wait is None or not switch_on("info_retry") or (net and time.monotonic() < _net_down_until):
            if net and wait is None:
                _net_down_until = time.monotonic() + NET_DOWN_S
            raise err
        (pause or time.sleep)(wait)                  # looked up at the call, so a simulated clock applies


CLOCK_HEALTH = Path("state/fund/health.json")      # where hl_status.record_clock keeps its measure ("clock": skew_s, at)
LIQ_WARN = 0.20      # a held leg whose liquidation price is within this move of its mark is told to the owner (alert only, 2026-11-20)
LIQ_FILE = STATE / "liq_watch.json"


_VENUE_MAX = Decimal("1e15")


def _finite_dec(val, field: str, *, allow_empty: bool = False) -> Decimal:
    """Parse a venue numeric field into a finite, float-safe Decimal; fail closed on NaN, Inf, bool, overflow, or malformed input."""
    if isinstance(val, bool):
        raise RuntimeError(f"invalid boolean value for {field}: {val!r}")
    if val is None or (isinstance(val, str) and not val.strip()):
        if allow_empty:
            return Decimal("0")
        raise RuntimeError(f"missing {field}: not reading an equity from it")
    if isinstance(val, Decimal):
        d = val
    elif isinstance(val, int):
        d = Decimal(val)
    elif isinstance(val, float):
        if not math.isfinite(val):
            raise RuntimeError(f"non-finite {field}: {val!r}")
        d = Decimal(str(val))
    elif isinstance(val, str):
        try:
            d = Decimal(val.strip())
        except InvalidOperation:
            raise RuntimeError(f"malformed {field}: {val!r}") from None
    else:
        raise RuntimeError(f"unexpected type for {field}: {type(val).__name__}")
    if not d.is_finite():
        raise RuntimeError(f"non-finite {field}: {val!r}")
    if d.copy_abs() > _VENUE_MAX:
        raise RuntimeError(f"out-of-range {field}: {val!r}")
    return d


_FEE_BPS_MAX = Decimal("1000")


def hip3_effective_fee_bps(symbol: str, *, base_taker_bps: Decimal = Decimal("4.5"),
                           base_maker_bps: Decimal = Decimal("1.5"), growth_mode_active: bool = False,
                           is_maker: bool = False) -> Decimal:
    """Fee in bp for one side of a market. Builder (HIP-3, "dex:name") markets pay 2x the core schedule (9 bp taker,
    3 bp maker); growth mode takes 90 % off that (0.9 / 0.3). GROUND_TRUTH 1.1. Core symbols pay the base schedule."""
    if not isinstance(symbol, str) or not symbol.strip() or symbol != symbol.strip():
        raise ValueError("invalid fee symbol")
    if not isinstance(growth_mode_active, bool) or not isinstance(is_maker, bool):
        raise ValueError("fee mode flags must be booleans")
    taker = hx._to_finite_decimal(base_taker_bps)
    maker = hx._to_finite_decimal(base_maker_bps)
    if taker is None or maker is None or not 0 <= taker <= _FEE_BPS_MAX or not 0 <= maker <= _FEE_BPS_MAX:
        raise ValueError("base fees must be finite, nonnegative and within range")
    rate = maker if is_maker else taker
    if ":" not in symbol:
        return rate
    dex, _, name = symbol.partition(":")
    if not dex or dex != dex.strip() or not name or name != name.strip():
        raise ValueError("invalid builder market symbol")
    with localcontext(Context(prec=len(rate.as_tuple().digits) + 2)) as ctx:
        ctx.traps[Inexact] = True
        try:
            return rate * (Decimal("0.20") if growth_mode_active else Decimal(2))
        except DecimalException as exc:
            raise ValueError("builder fee is outside the Decimal range") from exc


def resolve_order_tif_with_alo_guard(requested_tif: str, *, is_reduce_only: bool = False,
                                     halt_active: bool = False, flatten_active: bool = False, rtt_ms=None,
                                     max_alo_rtt_ms: Decimal = Decimal("40"), measured_alo_edge_bps=None) -> dict:
    """Resolve a passive quote request before submission. Protective reductions (reduce-only or flatten) cross
    immediately as Ioc, whether they asked for Alo or Gtc. Under HALT a new entry is refused (tif None)."""
    tif = {"alo": "Alo", "ioc": "Ioc", "gtc": "Gtc"}.get(requested_tif.lower()) if isinstance(requested_tif, str) else None
    if tif is None:
        raise ValueError("invalid order time in force")
    if not all(isinstance(flag, bool) for flag in (is_reduce_only, halt_active, flatten_active)):
        raise ValueError("order risk flags must be booleans")
    urgent = tif in ("Alo", "Gtc") and (is_reduce_only or flatten_active)
    reason = f"{tif.upper()}_URGENT_EXIT" if urgent else None
    if halt_active and not (is_reduce_only or flatten_active):
        return {"tif": None, "allow_alo": False, "fallback_reason": "HALT_BLOCKS_NEW_ENTRY", "urgent_exit_alo_override": False}
    if not urgent and tif == "Alo":
        limit = hx._to_finite_decimal(max_alo_rtt_ms)
        rtt = hx._to_finite_decimal(rtt_ms)
        edge = hx._to_finite_decimal(measured_alo_edge_bps)
        if limit is None or limit < 0 or (rtt_ms is not None and (rtt is None or rtt < 0)):
            reason = "ALO_INVALID_RTT"
        elif rtt is not None and rtt > limit:
            reason = "ALO_RTT_TOO_HIGH"
        elif measured_alo_edge_bps is not None and edge is None:
            reason = "ALO_INVALID_TAPE_EDGE"
        elif edge is not None and edge <= 0:
            reason = "ALO_NEGATIVE_TAPE_EDGE"
        elif rtt is None or edge is None:
            reason = "ALO_MISSING_TELEMETRY"
    return {"tif": "Ioc" if reason else tif, "allow_alo": tif == "Alo" and reason is None,
            "fallback_reason": reason, "urgent_exit_alo_override": urgent}


def _dec_to_float(d: Decimal, field: str) -> float:
    """Convert a summed Decimal to a finite float, refusing overflow."""
    if not d.is_finite() or abs(d) > _VENUE_MAX:
        raise RuntimeError(f"out-of-range {field}: {d!r}")
    f = float(d)
    if not math.isfinite(f):
        raise RuntimeError(f"non-finite {field}: {d!r}")
    return f


def _liq_of(position: dict, out: Dict[str, dict]) -> None:
    """The exchange's own liquidation price for one position, its mark (position value / size) and the move between them. Skipped if missing."""
    try:
        q = float(position.get("szi") or 0.0)
        lp = position.get("liquidationPx")
        val = float(position.get("positionValue") or 0.0)
        if not math.isfinite(q) or not math.isfinite(val) or not q or lp in (None, "") or val <= 0:
            return
        lp, mark = float(lp), val / abs(q)
        if not (math.isfinite(lp) and math.isfinite(mark)) or mark <= 0 or lp <= 0:
            return
        out[str(position.get("coin"))] = {"liq_px": lp, "mark": mark, "dist": abs(mark - lp) / mark}
    except (TypeError, ValueError):
        return


def liq_near(liq: Dict[str, dict], warn: float = LIQ_WARN) -> List[str]:
    """Coins whose liquidation is within warn of the mark, nearest first, as "COIN 12%"."""
    near = sorted((v["dist"], c) for c, v in (liq or {}).items() if isinstance(v, dict) and v.get("dist") is not None and v["dist"] < warn)
    return [f"{c} {d:.0%}" for d, c in near]


# Latency audit 2026-12-01: account_read's five reads went one after another (five round trips, several times a pass). The four that do not
# need the first now go at once on ACCOUNT_READ_WORKERS kept threads (each keeps its own connection through http_keepalive) while this
# thread makes the first. Every answer, and every error, is taken in the order the reads were made before, so what is raised, what is named
# "unread" and what is returned are the same.
ACCOUNT_READ_WORKERS = 5
_READ_POOL: List[ThreadPoolExecutor] = []
_READ_POOL_LOCK = threading.Lock()


def _read_pool() -> ThreadPoolExecutor:
    with _READ_POOL_LOCK:
        if not _READ_POOL:
            _READ_POOL.append(ThreadPoolExecutor(max_workers=ACCOUNT_READ_WORKERS, thread_name_prefix="mainnet-read"))
        return _READ_POOL[0]


def _perp_state(st, where: str) -> Tuple[Decimal, Dict[str, float], Dict[str, dict]]:
    """R-247 (audit 2026-12-05): the margin used and the positions of one clearinghouseState answer. totalMarginUsed, the assetPositions
    list and every row's szi must be there: an answer missing any is a partial answer, raised, never read as a flat account."""
    ms = st.get("marginSummary") if isinstance(st, dict) else None
    if not isinstance(ms, dict):
        raise RuntimeError(f"the {where}answer carried no marginSummary: a partial answer is not a flat account")
    used_d = _finite_dec(ms.get("totalMarginUsed"), f"{where}marginSummary.totalMarginUsed")
    rows = st.get("assetPositions")
    if not isinstance(rows, list):
        raise RuntimeError(f"the {where}answer carried no assetPositions list: a partial answer is not a flat account")
    pos: Dict[str, float] = {}
    liq: Dict[str, dict] = {}
    for p in rows:
        if not isinstance(p, dict) or not isinstance(p.get("position"), dict):
            raise RuntimeError(f"malformed {where}assetPositions entry: {type(p).__name__}")
        pinfo = p["position"]
        coin = pinfo.get("coin")
        q_d = _finite_dec(pinfo.get("szi"), f"{where}position[{coin}].szi")
        if not isinstance(coin, str) or not coin:
            raise RuntimeError(f"malformed {where}assetPositions entry: no coin")
        if q_d != 0:
            pos[coin] = _dec_to_float(q_d, f"{where}position[{coin}].szi")
            _liq_of(pinfo, liq)
    return used_d, pos, liq


def account_read(address: str, post: Callable = INFO_POST) -> dict:
    """The mainnet account as anyone can read it: perp equity, positions, margin, its mode, spot USDC and its approved agents.
    With oms_switches.PARTIAL_ACCOUNT_READ on, a failed side read (the agents, the builder dex, the spot outside a unified account) is
    named in "unread" instead of raised; the reads the equity rests on still raise."""
    from . import oms_switches as sw
    partial = sw.PARTIAL_ACCOUNT_READ
    unread: List[str] = []
    bodies = {"mode": {"type": "userAbstraction", "user": address}, "spot": {"type": "spotClearinghouseState", "user": address},
              "builder_dex": {"type": "clearinghouseState", "user": address, "dex": BUILDER_DEX}, "agents": {"type": "extraAgents", "user": address},
              "sub_accounts": {"type": "subAccounts", "user": address}}
    pool = _read_pool()
    ahead = {k: pool.submit(info, b, post) for k, b in bodies.items()}

    def got(name: str):                              # the answer, or its error raised here, where the read used to be made
        return ahead[name].result()

    def side(name: str, default):
        if not partial:
            return got(name)
        try:
            return got(name)
        except Exception:                            # requests and JSON raise many types: named, and the pass holds on it
            unread.append(name)
            return default
    st = info({"type": "clearinghouseState", "user": address}, post)
    ms = st.get("marginSummary") if isinstance(st, dict) else None
    if not isinstance(ms, dict) or ms.get("accountValue") in (None, ""):
        # Read as $0 this was a "funds" failure, which disarms with positions open (review, 2026-11-18). An answer without the figure is no answer.
        raise RuntimeError("the account's answer carried no accountValue: not reading an equity from it")
    equity_d = _finite_dec(ms["accountValue"], "marginSummary.accountValue")
    used_d, pos, liq = _perp_state(st, "")           # raised: readiness's "account" item is soft, so the armed loop holds (R-247)
    mode = str(got("mode")).strip('"')
    if partial and mode != UNIFIED:                  # outside a unified account the spot wallet is not in the equity: reported only
        spot = side("spot", None)
    else:
        spot = got("spot")
    usdc_d = sum(
        (_finite_dec(b.get("total"), "spot.USDC.total", allow_empty=True) for b in (spot or {}).get("balances") or [] if isinstance(b, dict) and b.get("coin") == "USDC"),
        Decimal("0"),
    )
    if mode == UNIFIED:
        # Hyperliquid's unified account keeps the dollars in the spot wallet; the perp accountValue is only the margin posted from them
        # (measured on the testnet account, 2026-11-17: perp 37,994 = hold 37,954 + withdrawable 40, inside spot USDC 203,003, and that
        # USDC total moved one for one with the perp P&L). So the account's equity is the spot USDC, never the two added. If the spot
        # dollars do not cover the perp value this is not that picture, and the account is not read at all.
        if usdc_d + Decimal("1") < equity_d:
            raise RuntimeError(f"unified account: spot USDC {_dec_to_float(usdc_d, 'spot.USDC.total'):.2f} below the perp value {_dec_to_float(equity_d, 'marginSummary.accountValue'):.2f}; not reading an equity from it")
        equity_d = usdc_d
    # Positions on the builder dex are read whatever the mode, so one that is there is never invisible to the book or to the flat-start check.
    bx = side("builder_dex", None)
    if partial and "builder_dex" not in unread and not isinstance(bx, dict):
        # #660 review: no object at all (null, a list) is no answer from that dex: it is unread, so the main book still runs close-only
        # with the builder stops left resting, instead of the whole loop holding. An object missing fields still raises below (R-247).
        unread.append("builder_dex")
    if "builder_dex" not in unread:                  # an answer that came is read in full, or raised (R-247), as a NaN in it always was
        b_used, b_pos, b_liq = _perp_state(bx, "builder ")
        used_d += b_used
        pos.update(b_pos)
        liq.update(b_liq)
    if mode == UNIFIED:                              # the margin posted from the one USDC balance, as the exchange holds it (hold 37,954 of
        hold_d = sum(
            (_finite_dec(b.get("hold"), "spot.USDC.hold", allow_empty=True) for b in (spot or {}).get("balances") or [] if isinstance(b, dict) and b.get("coin") == "USDC"),
            Decimal("0"),
        )
        used_d = max(used_d, hold_d)
    if equity_d <= 0 and pos:                        # nothing of value behind positions held: a wrong reading, not an empty account
        raise RuntimeError(f"equity {_dec_to_float(equity_d, 'equity'):.2f} read while {len(pos)} positions are held: not reading an equity from it")
    agents = side("agents", []) or []
    until = {}
    for a in agents:
        try:
            if isinstance(a, dict) and a.get("validUntil") is not None:
                until[str(a.get("address", "")).lower()] = int(a["validUntil"])
        except (TypeError, ValueError):
            pass
    hype_d = sum(
        (_finite_dec(b.get("total"), f"spot.{hx.HEDGE_COIN}.total", allow_empty=True) for b in (spot or {}).get("balances") or [] if isinstance(b, dict) and b.get("coin") == hx.HEDGE_COIN),
        Decimal("0"),
    )
    out = {"equity": _dec_to_float(equity_d, "equity"), "margin_used": _dec_to_float(used_d, "margin_used"),
           "positions": pos, "liq": liq, "mode": mode, "spot_usdc": _dec_to_float(usdc_d, "spot_usdc"),
           "spot_hype": _dec_to_float(hype_d, "spot_hype"),
           "agents": [str(a.get("address", "")).lower() for a in agents if isinstance(a, dict)], "agent_valid_until": until,
           "sub_accounts": _address_list(lambda: got("sub_accounts"), "subAccountUser"),
           "agents_read": None if "agents" in unread else _address_list(lambda: agents, "address")}
    if partial:
        if "spot" in unread:
            out["spot_usdc"] = out["spot_hype"] = None      # not read is not $0
        out["unread"] = unread
    return out


# ------------------------------------------------------------------------------------------------ readiness
def _item(key: str, ok: bool, label: str, detail: str = "", soft: bool = False) -> dict:
    """soft: red for a passing reason (an answer that could not be read), so the armed loop holds on it instead of disarming."""
    return {"key": key, "ok": bool(ok), "label": label, "detail": detail, **({"soft": True} if soft and not ok else {})}


def is_soft(i: dict) -> bool:
    return i.get("key") in SOFT_ITEMS or bool(i.get("soft"))


# Who acts when a readiness item is red, and what to do, in plain words for the owner's phone. "owner": only the owner can do it.
# "system": it clears by itself at a later check. Wording only: nothing here arms, sends, or changes a limit or a check. {cap},
# {phrase} and {min} are filled in by ready_who from the config and the constants above.
READY_WHO: Dict[str, Dict[str, str]] = {
    "limits": {"who": "owner", "todo": "Set the capital cap on Go live to ${hard} or less; the loss stops stay at a 10% drawdown and a 3% day or tighter."},
    "address": {"who": "owner", "todo": "Paste your Hyperliquid mainnet account address (it starts with 0x) into Go live, under Account, and press Save."},
    "agent": {"who": "owner", "todo": "On app.hyperliquid.xyz, open API and create an API wallet, then paste its address (not your main account's) into Go live and press Save."},
    "launcher": {"who": "owner", "todo": "Copy scripts/mainnet_run.ps1.template to state/mainnet/run.ps1 on this PC and paste the named API wallet's private key where it says; the key never goes into the app."},
    "account": {"who": "system", "todo": "Nothing to do: Hyperliquid did not answer this check, and it reads the account again at the next hourly check. If it stays red, check the address you entered."},
    "account_partial": {"who": "system", "todo": "Nothing to do: Hyperliquid did not answer part of the account read. The limits and a FLATTEN still act; nothing new opens until it reads in full at a later check."},
    "mode": {"who": "owner", "todo": "On app.hyperliquid.xyz, set the account to a unified account: APEX trades unified only (W62 I-4). A standard account needs allow_non_unified_mode set to true in state/mainnet/config.json by the owner; portfolio margin is never supported."},
    "agent_approved": {"who": "owner", "todo": "On app.hyperliquid.xyz, open API and approve the API wallet entered here for this account; it can trade but can never withdraw."},
    "funds": {"who": "owner", "todo": "Send between ${min} and ${cap} in USDC to the mainnet account."},
    "within_cap": {"who": "owner", "todo": "Move everything above ${cap} out of the mainnet account; the stops only watch up to the cap."},
    "flat_start": {"who": "owner", "todo": "Close the open positions on app.hyperliquid.xyz yourself; the app only manages positions it opened."},
    "testnet": {"who": "system", "todo": "Usually nothing to do: it turns green by itself after a clean hourly testnet pass, with a trade and no failed orders in the last 24 hours. "
                "If it names a FLATTEN, a HALT or a handover, lift it on the testnet or set the mainnet runner to the one the testnet copy runs."},
    "approved": {"who": "owner", "todo": "Approve the strategy shares for real money on Go live, under Shares (Approve, or Approve all)."},
    "dry_run": {"who": "owner", "todo": "Press Dry run at the top of Go live once shares are approved; it only simulates and sends nothing. Repeat it if the last one is over 24 hours old."},
    "armed": {"who": "owner", "todo": "Arming is yours alone and comes last: when every other check is green, type {phrase} in the Arm box on Go live. The app never arms itself."},
    "halt": {"who": "owner", "todo": "Lift HALT or FLATTEN on Go live, under Emergency, once you are sure trading should go on. A phone "
                                     "/halt all leaves state/paper/GLOBAL_HALT, which holds this loop too: lift it where it was set."},
    "exch_stops": {"who": "system", "todo": "Nothing to do: this line is for information and never blocks arming."},
    "separation": {"who": "owner", "todo": "List Intafaced's builder-fee address (and any other address APEX must never trade as) under forbidden_addresses "
                   "in state/mainnet/config.json. If it names a match, enter a different APEX account or API wallet: the two must stay apart."},
    "agent_scope": {"who": "owner", "todo": "On app.hyperliquid.xyz remove every API wallet but the one entered here, and empty and remove the account's "
                    "sub-accounts (or list the ones you accept under allowed_sub_accounts in state/mainnet/config.json): the API wallet can trade them all."},
    "host": {"who": "owner", "todo": "Set APEX_HOST_ID in deploy/.env to a name no other machine uses (not apex-server), then recreate the services."},
    "agent_expiry": {"who": "owner", "todo": "Before the date shown, renew the API wallet on app.hyperliquid.xyz (or make a new one and enter its address). Once it has expired this blocks arming and the armed loop holds."},
    "foreign_stops": {"who": "owner", "todo": "Flatten on that machine, or cancel them on app.hyperliquid.xyz (open orders): disarming there leaves its protective stops resting. Then check again."},
    "open_orders": {"who": "system", "todo": "Nothing to change: Hyperliquid did not answer the read of the account's open orders. Check again in a minute; if it stays red, check the address you entered."},
    "liquidation": {"who": "system", "todo": "Nothing to do: this line is for information and never blocks arming. A leg near its liquidation price is also sent to your phone."},
    "clock": {"who": "owner", "todo": "Turn on Windows time sync (Settings, Time and language, Date and time, Sync now). It blocks arming while the PC's clock is off; a running loop is not stopped by it."},
}


def ready_who(key: str, cfg: Optional[dict] = None) -> dict:
    """{"who", "todo"} for one readiness item, its amounts and phrase filled in from the config. An unknown key gets neither."""
    w = READY_WHO.get(key)
    if not w:
        return {}
    cfg = cfg or config()
    cap = float(cfg.get("cap_usd") or HARD_CAP_USD)
    return {"who": w["who"], "todo": w["todo"].format(cap=f"{cap:,.0f}", min=f"{MIN_EQUITY_USD:,.0f}", hard=f"{HARD_CAP_USD:,.0f}", phrase=arm_phrase(cfg))}


THIN_BOOK = "could not immediately match"      # Hyperliquid's answer when no resting order is inside an order's limit
# The testnet's own limits, which mainnet does not share at the pilot's size: its thin books, and its small position-size tiers (about
# $10,000 at 10x on the testnet, 2026-11-17, against $3,000,000 or more on mainnet and a $5,000 cap).
TESTNET_LIMITS = (THIN_BOOK, "exceed maximum position size")


TESTNET_FUTURE_H = 0.1                           # a time more than 6 minutes ahead of this clock is from a wrong clock: not a fresh pass


TESTNET_TRADE_MAX_H = 26.0                       # a daily runner trades about every 24 h (00:20, then 00:25 the next day): 2 h of headroom


def _age_h(now, iso) -> float:
    """Hours from iso to now, both read as naive UTC; NaN when iso is not a time (NaT, "")."""
    n, t = pd.Timestamp(now), pd.Timestamp(str(iso))
    n, t = (x.tz_convert(None) if x.tzinfo else x for x in (n, t))
    return float((n - t) / pd.Timedelta(hours=1))


def testnet_health(now: pd.Timestamp, runner: str, root: Path = Path("state/hl_core_exec")) -> Tuple[bool, str]:
    """Green only for an active copy: an ok pass in TESTNET_MAX_AGE_H, no FLATTEN, HALT, flatten, error or handover, a testnet (not paper)
    trade in TESTNET_TRADE_MAX_H, no failed order in TESTNET_CLEAN_H. FAILS CLOSED on missing, damaged, undated or future telemetry."""
    from . import stack_testnet as tn
    t = root / runner / tn.SUB
    for f in (tn.STATUS, "last_run.json"):
        if is_corrupt(t / f):
            return False, f"testnet {f} unreadable"
    st = _load(t / tn.STATUS)
    if not st.get("ran"):
        return False, f"{runner} has no testnet copy yet"
    try:
        age = _age_h(now, st["ran"])
    except (ValueError, TypeError):
        age = float("nan")
    if not math.isfinite(age) or age < -TESTNET_FUTURE_H:
        return False, f"testnet status time {str(st['ran'])[:40]!r} is not a time in the past"
    if st.get("status") == "handed_over" or ((t / tn.HANDED_OVER).exists() and not (t / tn.OWNED).exists()):
        return False, f"{runner}'s testnet copy was handed over to {st.get('to') or 'another runner'}: it no longer runs {runner}"
    if st.get("status") not in ("ok",) or age > TESTNET_MAX_AGE_H:
        return False, f"testnet copy {st.get('status')} {age:.1f} h ago"
    if (t / "REFUSED").exists():
        return False, "testnet copy is refused"
    for flag in ("FLATTEN", "HALT"):
        if (t / flag).exists():
            return False, f"testnet copy is under {flag}: it is not trading"
    if str(st.get("cycle") or "").startswith("flatten") or st.get("cycle") == "error":
        return False, f"testnet copy's last pass {st['cycle']}"
    failed, torn, parsed, trades, last = 0, 0, 0, 0, None
    try:
        raw_lines = [ln for ln in (t / "journal.jsonl").read_text(encoding="utf-8", errors="replace").splitlines()[-200:] if ln.strip()]
    except OSError:
        return False, "testnet journal unreadable"
    for ln in raw_lines:
        try:
            j = json.loads(ln)
            if not isinstance(j, dict) or "ran" not in j:
                torn += 1
                continue
            h = _age_h(now, j["ran"])
            if not math.isfinite(h):                 # undated (NaT, ""): a torn line, never one that hides a failure or a flatten
                torn += 1
                continue
            parsed += 1
            flat = bool(j.get("flatten")) or str(j.get("status") or "").startswith("flatten")
            if h >= -TESTNET_FUTURE_H:               # a line dated ahead (a wrong clock) never stands for the latest cycle
                last = (flat, j.get("status"))
            if h <= TESTNET_CLEAN_H:
                n = int(j.get("failed") or 0)
                # An order that found nobody on a thin testnet book, or met the testnet's position-size tier, says nothing about the system or about mainnet (owner,
                # 2026-11-17: "failures shouldn't block go live"). Any other failed order (rejected, unconfirmed, an error) still counts.
                thin = sum(1 for f in j.get("fills") or [] if isinstance(f, dict) and not f.get("ok")
                           and any(x in str(f.get("error") or "").lower() for x in TESTNET_LIMITS))
                failed += max(0, n - thin)
            live = not flat and j.get("status") != "error" and not str(j.get("venue") or "").lower().startswith("paper")
            if -TESTNET_FUTURE_H <= h <= TESTNET_TRADE_MAX_H and live:     # a trade: a filled order on the testnet itself, in a pass
                trades += sum(1 for f in j.get("fills") or [] if isinstance(f, dict) and f.get("ok"))     # that was no flatten or error
        except (ValueError, KeyError, TypeError):
            torn += 1
    if raw_lines and parsed == 0:
        return False, "testnet journal unreadable"
    torn_note = f" ({torn} torn line(s) skipped)" if torn else ""
    if failed:
        return False, f"{failed} failed testnet orders in the last {TESTNET_CLEAN_H:.0f} h{torn_note}"
    if last is not None and last[0]:
        return False, f"testnet copy's last cycle was a flatten ({last[1]}): it is not trading{torn_note}"
    if not trades:
        return False, f"no testnet trade in the last {TESTNET_TRADE_MAX_H:.0f} h{torn_note}: the copy is not trading"
    return True, f"ran {age:.1f} h ago, {trades} trade(s) in {TESTNET_TRADE_MAX_H:.0f} h, no failed orders in {TESTNET_CLEAN_H:.0f} h{torn_note}"


def approved_detail(cfg: Mapping, ms: Mapping) -> str:
    """The "approved" line for the config's runner (run_kwargs), at the drawdown throttle: stack_combo the approved carry and sleeves,
    stack the approved carry alone (no sleeve), stack_core its own carry and bayes_band (approval still gates its dry run)."""
    from . import dynamic
    runner = str(cfg.get("runner") or "stack_combo")
    on = sorted(k for k, v in ms["sleeves"].items() if v > 0)
    try:
        t = float(dynamic.throttle(BOOK))
    except Exception:                                # a line for the owner: no throttle read is no throttle shown
        t = 1.0
    at = lambda m: f"{m:.2f}x" + (f", throttled to {m * t:.2f}x by the drawdown" if 0 <= t < 1 else "")
    waiting = f"; {len(ms['proposals'])} waiting"
    if runner == "stack_core":
        from . import stack_exec as se
        return (f"stack_core: carry at {at(MAINNET_CORE_CARRY_MULT)} and bayes_band at {se.CORE_BAND_WEIGHT:.2f}, the runner's own; "
                f"approved: carry {float(ms['carry']):.2f}x, {len(on)} sleeve(s)" + waiting)
    if runner == "stack":
        return f"stack: carry at {at(float(ms['carry']))} (owner-approved); the runner adds no sleeve" + (f", so {len(on)} approved are not traded" if on else "") + waiting
    return f"{runner}: carry at {at(float(ms['carry']))} (owner-approved), {len(on)} sleeve(s) approved" + (f" ({', '.join(on)})"[:200] if on else "") + waiting


PILOT_CLIP_WARN_FRACTION = Decimal("0.50")


def _clip_audit_result(status: str, warning: Optional[str], cap_val: Optional[Decimal] = None,
                       clipped_list: Optional[List[str]] = None, invalid_list: Optional[List[str]] = None, total_n: int = 0) -> dict:
    c_list = clipped_list or []
    return {"status": status, "clipped_count": len(c_list), "total_count": total_n,
            "clipped_fraction": (Decimal(len(c_list)) / Decimal(total_n)) if total_n else Decimal("0"),
            "per_coin_cap": cap_val, "clipped_coins": c_list, "invalid_coins": invalid_list or [],
            "advisory_warning": status != "OK", "warning": warning, "read_only": True}


def _read_targets_readonly(path: Path) -> Tuple[Optional[dict], Optional[str]]:
    """Strictly pure read-only JSON read for preflight audits: no .bak fallback, no .corrupt markers, no alerts."""
    def _no_const(tok: str):
        raise ValueError(f"non-finite JSON constant: {tok}")

    def _no_dups(pairs: List[Tuple[str, object]]) -> dict:
        out: dict = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f"duplicate JSON key: {k}")
            out[k] = v
        return out
    try:
        obj = json.loads(Path(path).read_text(encoding="utf-8"), parse_float=Decimal, parse_constant=_no_const, object_pairs_hook=_no_dups)
    except (OSError, UnicodeDecodeError, ValueError, ArithmeticError) as e:
        return None, f"{type(e).__name__}: {str(e)[:120]}"
    return (obj, None) if isinstance(obj, Mapping) else (None, "targets payload is not a JSON object")


def _audit_target_path(cfg: Mapping) -> Optional[Path]:
    """Resolve the active target file matching run_kwargs() for the configured mainnet runner."""
    return carry_targets(cfg)[0] if (cfg.get("runner") or "stack_combo") in MAINNET_RUNNERS else None


# carry_sameday (HL_EDGE 137; docs/pending/carry_sameday_phase_a_and_seven_tranche.md): the carry signal from the same-day Binance funding in
# place of the day-late one. OFF until the owner sets config carry_sameday to true (after the Phase-A gate reads READY_FOR_OWNER_LIVE_SWITCH).
# On, the stack and stack_core runners read CARRY_SAMEDAY_TARGETS, written in hl_core_targets.json's own format, only while it reads as
# targets of finite weights no older than the runners' data-age limit; otherwise the day-late file stays in use and readiness says why.
# Wave 49 S1-1: a content_sha256 seal it carries must match (hx.check_targets_seal), and the Phase-A coverage gate (_sameday_coverage_gate) must pass.
# stack_combo's netted file has no same-day twin, so it is unchanged.
CARRY_SAMEDAY_TARGETS = Path("state/fund/hl_shadow/hl_core_sameday_targets.json")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:[Zz]|[+-]\d{2}:?\d{2})?$")


def _parse_sameday_ts(raw, *, allow_date_only: bool) -> _dt.datetime:
    """Parse an explicit ISO-8601 UTC timestamp (or daily YYYY-MM-DD label when allow_date_only=True) into a UTC datetime."""
    if not isinstance(raw, str):
        raise ValueError("as_of timestamp must be a string")
    s = raw.strip()
    if not s:
        raise ValueError("as_of timestamp is empty")
    if allow_date_only and _DATE_ONLY_RE.fullmatch(s):
        d = _dt.date.fromisoformat(s)
        return _dt.datetime(d.year, d.month, d.day, tzinfo=_dt.timezone.utc)
    if not _ISO_TS_RE.fullmatch(s):
        raise ValueError(f"invalid ISO-8601 timestamp {s!r}")
    norm = s[:-1] + "+00:00" if s[-1] in ("Z", "z") else s
    dt = _dt.datetime.fromisoformat(norm)
    return dt.replace(tzinfo=_dt.timezone.utc) if dt.tzinfo is None else dt.astimezone(_dt.timezone.utc)


def _sameday_age_hours(t: Mapping, now: pd.Timestamp) -> Tuple[float, str]:
    """Freshness age in hours and display label for hl_core_sameday_targets.json.
    Prefers explicit ISO-8601 UTC timestamp `as_of_utc` when present; otherwise accepts either an ISO-8601
    timestamp or a daily `YYYY-MM-DD` label in `as_of` (measured from 00:00 UTC of that date so today's intraday
    targets have 0h <= age < 24h while targets past 48h are rejected rather than accepted up to 72h)."""
    now_ts = pd.Timestamp(now)
    now_utc = (now_ts.tz_localize("UTC") if now_ts.tzinfo is None else now_ts.tz_convert("UTC")).to_pydatetime()
    if t.get("as_of_utc") is not None:
        ref = _parse_sameday_ts(t["as_of_utc"], allow_date_only=False)
        if t.get("as_of") is not None:
            _parse_sameday_ts(t["as_of"], allow_date_only=True)
        label = str(t.get("as_of") or t["as_of_utc"])
    else:
        if "as_of" not in t:
            raise KeyError("as_of")
        ref = _parse_sameday_ts(t["as_of"], allow_date_only=True)
        label = str(t["as_of"])
    age = (now_utc - ref).total_seconds() / 3600.0
    return age, label


def carry_targets(cfg: Mapping, now: Optional[pd.Timestamp] = None) -> Tuple[Path, str]:
    """(the targets file the configured runner trades, why it is that one)."""
    from . import stack_exec as se
    runner = cfg.get("runner") or "stack_combo"
    late = se.TARGETS_N if runner == "stack_combo" else hx.TARGETS
    if not switch_on("carry_sameday", dict(cfg)):
        return late, "day-late carry signal (carry_sameday off)"
    if runner == "stack_combo":
        return late, "carry_sameday is on, but stack_combo has no same-day targets file: day-late carry in use"
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    try:
        t = hx.read_targets(CARRY_SAMEDAY_TARGETS)
        if not isinstance(t, Mapping):
            raise ValueError("targets payload is not an object")
        legs = t["binance_sleeve_perps"]
        hype = t.get("hype_sleeve")
        if not isinstance(hype, dict) or not isinstance(legs, dict) or not legs:
            raise ValueError("no carry legs")
        if "perp_HYPE" not in hype:
            raise ValueError("hype_sleeve missing perp_HYPE")
        _finite_dec(hype["perp_HYPE"], "hype_sleeve.perp_HYPE")
        if "spot_HYPE" in hype:
            _finite_dec(hype["spot_HYPE"], "hype_sleeve.spot_HYPE")
        for c, w in legs.items():
            _finite_dec(w, f"carry weight {c}")
        age, stamp_label = _sameday_age_hours(t, now)
        if not (math.isfinite(age) and 0.0 <= age <= se.LIMITS_MAX.max_data_age_h):
            raise ValueError(f"as_of {stamp_label} is {age:.1f} h old")
        hx.check_targets_seal(t)                     # a content_sha256 that is there must match: the writer's own seal (Wave 49 S1-1)
        _sameday_coverage_gate(t, cfg)
    except Exception as e:                           # missing, torn, stale or not targets: the proven day-late file, never no file
        return late, f"carry_sameday is on, but {CARRY_SAMEDAY_TARGETS.name} is not usable ({type(e).__name__}: {str(e)[:80]}): day-late carry in use"
    return CARRY_SAMEDAY_TARGETS, f"same-day carry signal ({CARRY_SAMEDAY_TARGETS.name}, as of {stamp_label})"


def _sameday_coverage_gate(t: Mapping, cfg: Mapping) -> None:
    """The Phase-A coverage gate on the same-day file. A coverage_ok the file states (top level or in provenance) must be the JSON value
    true; when config carry_sameday_require_coverage is present and anything other than JSON false (fail-closed on malformed values),
    a file that states no coverage_ok is refused too. Raises."""
    prov = t.get("provenance")
    stated = [d["coverage_ok"] for d in (t, prov if isinstance(prov, Mapping) else {}) if "coverage_ok" in d]
    if any(v is not True for v in stated):
        raise ValueError(f"Phase-A coverage_ok is {stated!r}, not true")
    req = cfg.get("carry_sameday_require_coverage", False)
    if not stated and req is not False:
        raise ValueError(f"Phase-A coverage gate required (carry_sameday_require_coverage={req!r}), but the file states no coverage_ok")


def _renorm_scale(legs: Mapping, scale: Decimal, cap: Decimal) -> Decimal:
    """S01: the largest scale, never above scale, at which no leg's |weight| x scale passes cap. Raises RuntimeError on a bad weight."""
    top = max((_finite_dec(w, f"carry weight {c}").copy_abs() for c, w in legs.items()), default=Decimal(0))
    if top <= 0 or scale * top <= cap:
        return scale
    with localcontext() as ctx:
        ctx.rounding = ROUND_FLOOR
        return cap / top


def renorm_carry(res: Tuple[float, str], path: Path) -> Tuple[float, str]:
    """pilot_renorm (S01, off by default): the carry multiplier lowered, never raised, so the largest carry leg (2 x k x weight, as
    stack_exec.stack_targets doubles the file) is at MAX_COIN, keeping the signal's shape where the per-coin clip flattens it to equal
    weights. Every leg ends at or under its clipped size, so no limit is weakened. Unreadable targets: k as given, the clip applies."""
    k, note = res
    try:
        kd, legs = _finite_dec(k, "carry multiplier"), hx.read_targets(path)["binance_sleeve_perps"]
        k2 = _renorm_scale(legs, Decimal(2) * kd, Decimal(str(MAX_COIN))) / Decimal(2)
        top = max(abs(float(w)) for w in legs.values())
    except Exception:                                # the runner's own read of the file decides, as without the switch
        return res
    if k2 >= kd:
        return res
    kf = float(k2)
    while kf > 0 and 2.0 * (top * kf) > MAX_COIN:    # exact in the runner's own float arithmetic (stack_targets: 2 x (w x k))
        kf = math.nextafter(kf, 0.0)
    return kf, f"{note}; S01 renorm: carry {kf:.2f}x, its largest leg at the {MAX_COIN:.0%} coin cap"


def _renormed(fn: Callable, cfg: Mapping, path: Path) -> Callable:
    """The carry hook with renorm_carry after it when pilot_renorm is on; the hook itself otherwise. Keeps the hook's own signature, which
    stack_exec._carry_kw reads (now, state=BOOK, equity=None, book=None)."""
    if not switch_on("pilot_renorm", dict(cfg)):
        return fn
    return lambda now, state=BOOK, equity=None, book=None: renorm_carry(fn(now, state=state, equity=equity, book=book), path)


def pilot_cap_clipping_audit(targets: Mapping, per_coin_cap: Decimal = Decimal("0.05"), *,
                             warn_fraction: Decimal = PILOT_CLIP_WARN_FRACTION, scale: Decimal = Decimal("1")) -> dict:
    """Strictly read-only S01 pilot-shape diagnostic vs `pilot_twin`; fails closed (`INVALID`) on bad inputs."""
    try:
        cap_d, warn_d, scale_d = _finite_dec(per_coin_cap, "per_coin_cap"), _finite_dec(warn_fraction, "warn_fraction"), _finite_dec(scale, "scale")
    except RuntimeError as e:
        return _clip_audit_result("INVALID", f"S01 pilot cap clipping audit invalid parameter: {e}")
    if cap_d <= 0 or not (Decimal("0") < warn_d <= Decimal("1")) or scale_d < 0:
        return _clip_audit_result("INVALID", "S01 pilot cap clipping audit invalid threshold", cap_d if cap_d > 0 else None)
    legs = (targets["binance_sleeve_perps"] if "binance_sleeve_perps" in targets else targets) if isinstance(targets, Mapping) else None
    if not isinstance(legs, Mapping):
        return _clip_audit_result("INVALID", "S01 pilot cap clipping audit expects a mapping of target weights", cap_d)
    clipped, invalid, total = [], [], 0
    for coin, raw_w in sorted(legs.items(), key=lambda kv: str(kv[0])):
        try:
            w = _finite_dec(raw_w, f"target[{coin}]") * scale_d
            if not w.is_finite():
                raise RuntimeError("non-finite")
        except (RuntimeError, ArithmeticError):
            invalid.append(str(coin))
            continue
        if w != 0:
            total += 1
            if w.copy_abs() > cap_d:
                clipped.append(str(coin))
    if invalid:
        return _clip_audit_result("INVALID", f"S01 pilot cap clipping audit failed closed on non-finite/malformed leg(s): {', '.join(invalid[:10])}",
                                  cap_d, clipped, invalid, total)
    warn = total > 0 and Decimal(len(clipped)) >= warn_d * Decimal(total)
    frac = (Decimal(len(clipped)) / Decimal(total)) if total else Decimal("0")
    msg = (f"S01 advisory: {len(clipped)}/{total} ({frac * Decimal('100'):.1f}%) carry legs exceed "
           f"{cap_d * Decimal('100'):.1f}% per-coin cap (equal-weight shape divergence; verify parity with pilot_twin)") if warn else None
    return _clip_audit_result("WARN" if warn else "OK", msg, cap_d, clipped, [], total)


def _mask(a: str) -> str:
    return f"{a[:6]}...{a[-4:]}" if len(a) > 12 else "0x..."


def separation(cfg: Mapping) -> Tuple[bool, str, bool]:
    """(ok, detail, warn) for the three-plane isolation check (W62 I-4): the account and API wallet addresses against config
    forbidden_addresses. Fails closed on a list that is not a list of 0x addresses. An empty list passes with a warning."""
    raw = cfg.get("forbidden_addresses", [])
    if not isinstance(raw, list):
        return False, "forbidden_addresses in config.json is not a list: fix it before arming", False
    forbidden = set()
    for a in raw:
        try:
            s = _addr(a) if isinstance(a, str) else ""
        except ValueError:
            s = ""
        if not s:
            return False, "forbidden_addresses in config.json holds an entry that is not a 0x address: fix it before arming", False
        forbidden.add(s.lower())
    ours = {str(cfg.get(k) or "").strip().lower(): k for k in ("address", "agent_address")}
    hits = sorted(f"{ours[a]} {_mask(a)}" for a in ours if a and a in forbidden)
    if hits:
        return False, ("forbidden address in use: " + ", ".join(hits) + ". APEX's trading account must stay apart from Intafaced's "
                       "builder-fee address (AGENTS.md three-plane isolation)"), False
    if not forbidden:
        return True, "no forbidden addresses configured: add Intafaced's builder-fee address to forbidden_addresses in config.json", True
    return True, f"account and API wallet are none of the {len(forbidden)} forbidden address(es)", False


def _address_list(read: Callable, key: str) -> Optional[List[str]]:
    """The lower-case addresses of a public list answer (null is none, as the venue answers for an account with none), or None when it
    did not read: an error, not a list, or any entry without a 0x address under key. Never raises."""
    try:
        doc = read()
        if doc is None:
            return []
        if not isinstance(doc, list):
            return None
        out = [_addr(e.get(key)).lower() if isinstance(e, dict) and isinstance(e.get(key), str) else "" for e in doc]
        return None if "" in out else out
    except Exception:                                # requests and JSON raise many types; a bad address raises ValueError
        return None


def agent_scope(cfg: Mapping, acct: Mapping) -> Tuple[bool, str, bool]:
    """(ok, detail, soft) for R-047 (audit 2026-12-05, CEIL-1): an API wallet can trade the master and every one of its sub-accounts and
    vaults, so the account must name no API wallet but the configured one and no sub-account the owner did not list in config.json
    allowed_sub_accounts. Red (hard) on either; unread (soft: the loop holds, arming is refused) when a list did not read; never a pass."""
    raw = cfg.get("allowed_sub_accounts", [])
    try:
        allowed = {_addr(a).lower() for a in raw} if isinstance(raw, list) and all(isinstance(a, str) and a.strip() for a in raw) else None
    except ValueError:
        allowed = None
    if allowed is None:
        return False, "allowed_sub_accounts in config.json is not a list of 0x addresses: fix it before arming", False
    agents, subs = acct.get("agents_read"), acct.get("sub_accounts")
    if agents is None or subs is None:
        return False, "not verified: the account's " + " and ".join(n for n, v in (("API wallets", agents), ("sub-accounts", subs)) if v is None) \
            + " did not read; nothing new opens until they do", True
    ours = str(cfg.get("agent_address") or "").strip().lower()
    extra = sorted({a for a in agents if a != ours})
    unlisted = sorted({s for s in subs if s not in allowed})
    if extra or unlisted:
        return False, ("; ".join(([f"{len(extra)} other API wallet(s) can trade this account ({', '.join(_mask(a) for a in extra)[:120]}): remove "
                                   "them on app.hyperliquid.xyz, API"] if extra else [])
                                 + ([f"{len(unlisted)} sub-account(s) the API wallet can also trade ({', '.join(_mask(s) for s in unlisted)[:120]}): "
                                     "empty and remove them, or list them under allowed_sub_accounts in config.json"] if unlisted else []))), False
    return True, f"only the configured API wallet; {len(subs)} sub-account(s), all listed", False


def mode_ok(mode: str, cfg: Mapping) -> bool:
    """A unified account, or a plain one only with the owner's allow_non_unified_mode set to true (W62 I-4). Anything else: never."""
    return mode == UNIFIED or (mode in PLAIN_MODES and cfg.get("allow_non_unified_mode") is True)


POLICY_KEYS = ("separation", "mode")


def policy_keys(mode: Optional[str]) -> Tuple[str, ...]:
    """The readiness keys that are the owner's policy (W62 I-4), not a broken identity, for an account read in this mode: separation
    always, and mode only for a plain standard/disabled account, which account_read can value (a portfolio-margin or unknown mode
    cannot be valued, so it stays an identity failure). An armed loop whose every hard failure is one of these goes close-only and keeps
    its stops (one_pass) rather than disarming; arm() refuses any red item either way."""
    return ("separation", "mode") if mode in PLAIN_MODES else ("separation",)


def _withdrawal_note() -> str:
    """What a withdrawal does to the limits (CEIL, audit 2026-12-05: the old text said it always reads as a loss, which kept profits
    on the venue): with oms_switches.TRANSFER_ADJUST on, the ledger's deposits and withdrawals move the peak and the day's start."""
    from . import oms_switches as sw
    if sw.TRANSFER_ADJUST:
        return ("a deposit or withdrawal is taken out of the peak and the day's start at the next pass, so sweeping profits off the "
                "venue does not read as a loss (the pass reports it as transfer_adjust_usd)")
    return "a withdrawal counts as a loss, so reset state/mainnet/book/risk.json after moving money out"


def readiness(now: Optional[pd.Timestamp] = None, post: Callable = INFO_POST, cfg: Optional[dict] = None, save: bool = True) -> dict:
    """Every check the armed loop also makes before each pass. Public reads only."""
    from . import dynamic
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    cfg = cfg or config()
    items: List[dict] = []
    items.append(_item("limits", cfg["max_dd"] <= 0.10 and cfg["max_day"] <= 0.03 and 0 < cfg["cap_usd"] <= HARD_CAP_USD,
                       "Limits set", f"cap ${cfg['cap_usd']:,.0f}, flatten at {cfg['max_dd']:.0%} drawdown or a {cfg['max_day']:.0%} day, on the capped book "
                       "and on the whole account; " + _withdrawal_note()))
    items.append(_item("address", bool(cfg["address"]), "Account address entered", cfg["address"] or "enter the mainnet account's address in the app"))
    items.append(_item("agent", bool(cfg["agent_address"]) and cfg["agent_address"].lower() != cfg["address"].lower(),
                       "API wallet (agent) address entered", cfg["agent_address"] or "create an API wallet on app.hyperliquid.xyz and enter its address"))
    sep_ok, sep_why, sep_warn = separation(cfg)
    items.append({**_item("separation", sep_ok, "Account kept apart from Intafaced's builder-fee address", sep_why),
                  **({"warn": True} if sep_warn else {})})
    key_ok, key_where = key_in_place(cfg)
    items.append(_item("launcher", key_ok, "Key launcher in place", key_where, soft=key_where in LAUNCHER_PASSING))
    try:                                             # the PC clock against Hyperliquid's (hl_status.clock_lines, from the hourly tick's measure)
        from .. import hl_status as _hs
        c_lines, c_bad = _hs.clock_lines(CLOCK_HEALTH, now)
        if c_lines or c_bad:
            items.append(_item("clock", not c_bad, "PC clock agrees with Hyperliquid's", (c_bad or c_lines)[0], soft=True))
    except Exception:                                # no measure yet is no line, never a red one
        pass
    acct = None
    if cfg["address"]:
        try:
            acct = account_read(cfg["address"], post)
        except Exception as e:                       # requests and JSON raise many types; no answer is not ready
            items.append(_item("account", False, "Mainnet account readable", f"{type(e).__name__}: {str(e)[:120]}"))
    if acct is not None:
        items.append(_item("account", True, "Mainnet account readable", f"equity ${acct['equity']:,.2f}, {len(acct['positions'])} positions"))
        if acct.get("unread"):                       # oms_switches.PARTIAL_ACCOUNT_READ: soft, so the loop holds (limits only) and never disarms
            items.append(_item("account_partial", False, "Mainnet account read in full", "not read: " + ", ".join(acct["unread"])
                               + ("; positions on the builder dex are not seen" if "builder_dex" in acct["unread"] else ""), soft=True))
        nb = len(builder_markets(acct["mode"], cfg))
        plain_refused = acct["mode"] in PLAIN_MODES and not mode_ok(acct["mode"], cfg)
        items.append(_item("mode", mode_ok(acct["mode"], cfg), "Account mode supported", f"mode {acct['mode']!r}" + (" (unified: equity is the spot USDC)" if acct["mode"] == UNIFIED else "")
                           + ("; APEX trades a unified account only (kept apart from Intafaced's standard-mode builder-fee address): switch the "
                              "account to unified, or set allow_non_unified_mode to true in config.json" if plain_refused else "")
                           + (f"; {nb} builder markets (commodities, indices) on" if nb else "; builder markets off after a failed order: see state/mainnet/BUILDER_OFF" if BUILDER_OFF.exists()
                              else "; builder markets (commodities, indices, FX) are skipped: they need a unified account" if cfg.get("builder") else "")))
        approved = bool(cfg["agent_address"]) and cfg["agent_address"].lower() in acct["agents"]
        # An empty list is what a failed or partial read also gives: it holds the loop (soft) rather than disarm it with positions open.
        # A list that names other wallets and not this one is a real answer: the wallet was removed.
        items.append(_item("agent_approved", approved, "API wallet approved on the account",
                           "it can trade and can never withdraw" if approved else ("the account named no API wallet at all: approve it on app.hyperliquid.xyz, "
                           "or the exchange's list was not read in full" if not acct["agents"] else "approve the API wallet on app.hyperliquid.xyz"),
                           soft=not acct["agents"]))
        sc_ok, sc_why, sc_soft = agent_scope(cfg, acct)
        items.append(_item("agent_scope", sc_ok, "No other API wallet or unlisted sub-account on the account", sc_why, soft=sc_soft))
        exp_line, exp_state = agent_expiry(cfg, acct, now)
        items.append({**_item("agent_expiry", exp_state != "expired", "API wallet not expired", exp_line, soft=True),
                      **({"warn": True} if exp_state == "soon" else {})})
        near = liq_near(acct.get("liq") or {})        # 2026-11-20 audit: the distance to the exchange's liquidation price, for information
        items.append({**_item("liquidation", True, "Distance to liquidation",
                              ("near: " + ", ".join(near[:6])) if near else (f"every leg more than {LIQ_WARN:.0%} from its liquidation price"
                                                                             if acct.get("liq") else "no leg has a liquidation price (no positions, or far away)")),
                      **({"warn": True} if near else {})})
        others, why_not = other_hosts_stops(address=cfg["address"], post=post)
        if why_not is not None:                      # not read is not "another machine's stops": its own line and to-do (review of f896566)
            items.append(_item("open_orders", False, "Open orders could not be read: check again", why_not, soft=True))
        else:
            items.append(_item("foreign_stops", not others, "No other machine's stops resting on the account",
                               (f"{len(others)} protective stop(s) placed by another machine rest on the account ({', '.join(sorted(others))[:120]}): "
                                "flatten on that machine, or cancel them on app.hyperliquid.xyz (disarming there leaves them resting), before arming here"
                                if others else "none")))
        items.append(_item("funds", acct["equity"] >= MIN_EQUITY_USD, "Funds in the account",
                           f"${acct['equity']:,.2f}; the book uses up to ${min(acct['equity'], cfg['cap_usd']):,.2f}"))
        # The book is sized on min(equity, cap). Its limits also read the whole account (limit_equity), so a fall from $6,000 to $5,000
        # is seen; but taking the money above the cap out would read as the same loss. Checked when arming only (profits may carry the
        # account past the cap later; that must not disarm it).
        items.append(_item("within_cap", acct["equity"] <= cfg["cap_usd"] * 1.02, "No more than the cap in the account",
                           f"${acct['equity']:,.2f} against a ${cfg['cap_usd']:,.0f} cap" + ("" if acct["equity"] <= cfg["cap_usd"] * 1.02 else
                           ": keep the rest elsewhere; " + _withdrawal_note())))
        items.append(_item("flat_start", not acct["positions"], "No positions it does not own", "the copy starts flat" if not acct["positions"] else
                           f"close {', '.join(sorted(acct['positions']))} first: the copy only manages what it opened"))
    ok, why = testnet_health(now, cfg["runner"])
    items.append(_item("testnet", ok, f"{cfg['runner']} healthy on the testnet", why))
    ms = None
    try:
        ms = dynamic.mainnet_shares()
        n = sum(1 for v in ms["sleeves"].values() if v > 0)
        items.append(_item("approved", n > 0 or ms["carry"] > 0, "Owner-approved shares", approved_detail(cfg, ms)))
    except Exception as e:                           # the shares could not be read: hold, as for an unread account; never disarm on it
        items.append(_item("approved", False, "Owner-approved shares", f"could not be read ({type(e).__name__})", soft=True))
    d = _load(DRY)
    try:
        dage = _age_h(now, d["ran"]) if d.get("ran") else None
    except (ValueError, TypeError):
        dage = float("nan")
    raw_dcap = d.get("cap_usd") if d.get("cap_usd") is not None else d.get("equity")
    try:
        dcap = float(raw_dcap) if raw_dcap is not None and not isinstance(raw_dcap, bool) else None
    except (TypeError, ValueError):
        dcap = None
    cfg_cap = float(cfg["cap_usd"])
    cap_ok = dcap is not None and math.isfinite(dcap) and abs(dcap - cfg_cap) <= 1e-6
    dage_ok = dage is not None and math.isfinite(dage) and 0.0 <= dage <= DRY_MAX_AGE_H
    dry_ok = bool(d.get("ok")) and dage_ok and cap_ok
    if not d.get("ran"):
        dry_detail = "run the dry run"
    elif d.get("preview"):
        dry_detail = f"preview only, nothing approved yet: {d.get('orders', 0)} orders, gross {d.get('gross', 0):.2f}x. Approve shares, then run it again"
    else:
        dry_detail = f"{d.get('orders', 0)} orders, gross {d.get('gross', 0):.2f}x"
        if dage is None or not math.isfinite(dage) or dage < 0.0:
            dry_detail += ", timestamp invalid or in the future: run it again"
        elif dage > DRY_MAX_AGE_H:
            dry_detail += f", {dage:.0f} h old: run it again"
        elif not cap_ok:
            if dcap is None or not math.isfinite(dcap):
                dry_detail += f", ran without recorded cap (current cap ${cfg_cap:,.0f}): run it again"
            else:
                dry_detail += f", ran at ${dcap:,.0f} (current cap ${cfg_cap:,.0f}): run it again"
    items.append(_item("dry_run", dry_ok, "Dry run passed in the last 24 h", dry_detail))
    a = armed()
    away = armed_elsewhere(a) if a else None
    items.append(_item("armed", a is not None and not away, "Armed by the owner", (f"since {a['at']}" + (f" on {a['host']}" if a.get("host") else "")
                       + (f". That is not this machine ({host_id()}): the loop here does not run on it. Disarm, then arm here if this machine is to trade" if away else ""))
                       if a else f"type {arm_phrase(cfg)} once everything above is green"))
    gh = _flag_present(GLOBAL_HALT)
    items.append(_item("halt", not halt_in_place() and not FLATTEN.exists(), "No HALT or FLATTEN",
                       ("GLOBAL_HALT (the phone / fleet kill) is in place: delete state/paper/GLOBAL_HALT on this host to lift it" if gh
                        else "HALT or FLATTEN is in place" if halt_in_place() or FLATTEN.exists() else "")))
    hp = host_problem()
    items.append(_item("host", hp is None, "This machine has a name of its own", hp or f"{host_id()}: its orders and stops carry this name"))
    stops_ok = xs.switched_on(cfg)
    if stops_ok:
        try:
            xs.pct_of(cfg)
            if xs.by_weight_on(cfg):
                xs.leg_loss_of(cfg)
        except ValueError:
            stops_ok = False
    items.append(_item("exch_stops", stops_ok, "Stops resting on the exchange", stops_line(cfg)))
    lev = None                                       # disarmed only (the hourly tick, the app): LEV_CACHE warm for the first live pass's
    if save and a is None and acct is not None and not acct.get("unread"):     # openings. Armed, the venue warms after its reductions
        legs = [x["coin"] for x in d["legs"] if isinstance(x, dict) and x.get("coin")] if isinstance(d.get("legs"), list) else []
        lev = {k: v for k, v in warm_leverage(cfg["address"], legs, post).items() if k != "lev"} if legs else None
    for i in items:                                  # who acts when it is red, and what to do: wording for the owner, saved with the check
        i.update(ready_who(i["key"], cfg))
    if save and acct is not None and not acct.get("unread"):     # a partial read is no picture to reconcile against
        try:                                         # REPORT ONLY (reconcile.py, 2026-11-20): state/mainnet/reconcile.json. No item, and not
            from . import reconcile                  # whether this is ready, depends on it; hl_status shows it and alerts once an episode
            reconcile.mainnet_readiness(cfg["address"], post, acct["positions"])
        except Exception:                            # a report: it must never stop the readiness check
            pass
    clip_audit = None                                # disarmed preflight/--check advisory only (S01); never blocks arming or HALT/FLATTEN
    if a is None:
        tpath = _audit_target_path(cfg)
        if tpath is not None and tpath.exists():
            cap_d = Decimal(str(MAX_COIN))
            raw_targets, read_err = _read_targets_readonly(tpath)
            if read_err is not None:
                clip_audit = _clip_audit_result("INVALID", f"S01 pilot cap clipping audit failed closed ({tpath.name}): {read_err}", cap_d)
            else:
                raw_carry = MAINNET_CORE_CARRY_MULT if cfg.get("runner") == "stack_core" else (None if ms is None else ms.get("carry"))
                try:
                    scale_d = Decimal("2") * _finite_dec(raw_carry, "carry")
                except (RuntimeError, ArithmeticError) as e:
                    clip_audit = _clip_audit_result("INVALID", f"S01 pilot cap clipping audit invalid carry multiplier: {e}", cap_d)
                else:
                    renorm = switch_on("pilot_renorm", cfg)
                    legs = raw_targets.get("binance_sleeve_perps", raw_targets)
                    try:                             # with pilot_renorm the book's own scale, which clips no leg (renorm_carry)
                        scale_d = _renorm_scale(legs, scale_d, cap_d) if renorm and isinstance(legs, Mapping) else scale_d
                    except RuntimeError:             # a bad weight: the audit below names it (INVALID)
                        pass
                    clip_audit = {**pilot_cap_clipping_audit(raw_targets, per_coin_cap=cap_d, scale=scale_d),
                                  "clip_mode": "renorm" if renorm else "clip", "scale": scale_d, "targets": tpath.name}
    c_path, c_why = carry_targets(cfg, now)          # for information: which carry signal the book trades (carry_sameday); never an item
    ready_all = all(i["ok"] for i in items if i["key"] != "testnet" or require_testnet_gate())
    out = {"ran": now.isoformat(timespec="seconds"), "ready": ready_all, "items": items, "account": acct, "cap_usd": cfg["cap_usd"],
          "carry_signal": {"sameday": c_path == CARRY_SAMEDAY_TARGETS, "targets": c_path.as_posix(), "detail": c_why},
          **({"leverage_reads": lev} if lev else {}),
          **({"pilot_clipping_audit": clip_audit} if clip_audit else {})}
    if save:
        try:                                         # a report: a full disk (or a reader holding it) must never stop the pass (R-016)
            _save(READY, out)
        except OSError as e:
            out["save_error"] = f"{type(e).__name__}: {str(e)[:120]}"
    return out


def agent_expiry(cfg: dict, acct: dict, now: pd.Timestamp) -> Tuple[str, str]:
    """(the line, its state): "expired" (red: no order can be signed; soft, so the armed loop holds and alerts rather than disarms),
    "soon" (amber, within AGENT_EXPIRY_WARN_D days), "ok", or "unknown" when the exchange does not say."""
    ms = (acct.get("agent_valid_until") or {}).get(str(cfg.get("agent_address") or "").lower())
    if ms is None:
        return "the exchange did not say when this API wallet expires", "unknown"
    try:
        until = pd.Timestamp(int(ms), unit="ms")
    except (TypeError, ValueError, OverflowError):
        return "the exchange's expiry date for this API wallet could not be read", "unknown"
    days = (until - (now.tz_convert(None) if now.tzinfo else now)) / pd.Timedelta(days=1)
    if days <= 0:
        return f"this API wallet EXPIRED on {until:%Y-%m-%d %H:%M} UTC: no order can be signed. Make a new one and enter its address", "expired"
    if days <= AGENT_EXPIRY_WARN_D:
        return f"WARNING: this API wallet expires in {days:.1f} days ({until:%Y-%m-%d %H:%M} UTC): renew it before then", "soon"
    return f"valid until {until:%Y-%m-%d} ({days:.0f} days)", "ok"


def other_hosts_stops(address: str, post: Callable = INFO_POST) -> Tuple[List[str], Optional[str]]:
    """(the coins with a protective stop another machine placed resting on the account, why they could not be read or None). A public
    read of the open orders. After a move from one machine to another the old machine's stops are not this one's to cancel (cancel_all
    touches only its own), so arming waits until they are gone (review, 2026-11-18)."""
    if not address:
        return [], None
    out = []
    try:
        for dex in xs.DEXES:
            rows = info({"type": "frontendOpenOrders", "user": address, **({"dex": dex} if dex else {})}, post) or []
            for o in rows if isinstance(rows, list) else []:
                c = o.get("cloid") if isinstance(o, dict) else None
                if xs.is_stop_cloid(c) and not xs.is_own_stop(c):
                    out.append(str(o.get("coin")))
    except Exception as e:                           # requests and JSON raise many types: not known, so not green
        return [], f"the account's open orders could not be read ({type(e).__name__})"
    return out, None


def stops_line(cfg: dict) -> str:
    """Where the exchange-side stops stand, in a sentence, from the record the loop keeps. No read of the exchange."""
    st = xs.status(STATE)
    n = len(st.get("resting") or {})
    if not xs.switched_on(cfg):
        return ("off: while this PC is off nothing closes a position. Set exch_stops in state/mainnet/config.json to rest a stop on Hyperliquid for each one"
                + (f". {n} still recorded as resting: the next pass cancels them" if n else ""))
    try:
        head = f"on: a reduce-only stop {xs.pct_of(cfg):.0%} from the mid for every position, working while this PC is off"
        if xs.by_weight_on(cfg):
            xs.leg_loss_of(cfg)
    except ValueError as e:
        return f"on, but {e}: no stop is placed"
    if not st.get("ran"):
        return head + "; none placed yet"
    bad = len(st.get("failed") or {})
    return (head + f"; {n} resting at {st['ran']}" + (f", {bad} not placed or not cancelled ({', '.join(sorted(st['failed']))[:80]})" if bad else "")
            + (f"; {st['error']}" if st.get("error") else ""))


# ------------------------------------------------------------------------------------------------ what the book holds
def mainnet_extras(now: pd.Timestamp) -> Tuple[Dict[str, float], List[str]]:
    """stack_combo's sleeves (section 80) at the owner-approved shares, never above what the testnet book holds."""
    from . import dynamic
    return dynamic._extras_at(now, dynamic.mainnet_shares()["sleeves"])


def mainnet_carry(now: pd.Timestamp, state: Path = BOOK, equity: Optional[float] = None, book: Optional[Path] = None) -> Tuple[float, str]:
    """equity, book: the asking pass's equity now and its folder (stack_exec.run passes them to a hook that takes them). The equity goes to
    the drawdown throttle only when it was read for this same book; a dynamic.throttle without an equity argument is called as before."""
    from . import dynamic
    m = float(dynamic.mainnet_shares()["carry"])
    same = book is None or os.path.normcase(os.path.abspath(state)) == os.path.normcase(os.path.abspath(book))
    eq = equity if same else None
    try:
        t = dynamic.throttle(state, equity=eq) if eq is not None else dynamic.throttle(state)
    except TypeError:                                # a throttle from before it took the pass's equity
        t = dynamic.throttle(state)
    return m * t, f"mainnet carry at {m:.2f}x (owner-approved)" + (f", throttled to {m * t:.2f}x" if t < 1 else "")


MAINNET_CORE_CARRY_MULT = 3.0     # the owner's pick for the $5k pilot (HL_EDGE 109); the paper and testnet stack_core run at stack_exec.CORE_CARRY_MULT


def no_extras(now: pd.Timestamp) -> Tuple[Dict[str, float], List[str]]:
    """The stack runner's added sleeves: none."""
    return {}, []


MAINNET_RUNNERS = ("stack_combo", "stack", "stack_core")
# stack_exec's own hedge (hedge=True: one times equity, sized by a portfolio-margin model) never runs on mainnet: against NoSpot it would short
# the perp with no spot behind it. The mainnet sleeve is MainnetSpot, given to stack_exec.run as hedge_share (sleeve_kwargs).


def run_kwargs(cfg: dict, preview: bool = False) -> dict:
    """preview: the testnet allocation in place of the owner-approved shares, for a dry run that shows what approving everything would send.
    runner "stack" (HL_EDGE 108, owner 2026-11-20): the core alone, as the stack runner and the testnet copy hold it: hl_core's carry targets
    and the weekend fade, no added sleeve, whatever sleeves were approved. The carry keeps the owner-approved multiplier and the throttle."""
    from . import dynamic
    from . import stack_exec as se
    from . import hl_core_exec as hx
    if (cfg.get("runner") or "stack_combo") not in MAINNET_RUNNERS:     # 2026-11-20 review: any other name fell through to the combo path
        raise ValueError(f"mainnet runner {cfg.get('runner')!r} is not one of {MAINNET_RUNNERS}")
    path = carry_targets(cfg)[0]                     # the day-late file unless carry_sameday is on and its file is usable
    ramp = {"fade_ramp_step": 0 if cfg["fade_ramp_step"] is None else cfg["fade_ramp_step"]} if "fade_ramp_step" in cfg else {}     # explicit null fails closed to step 0
    if cfg.get("runner") == "stack_core":
        from ..desk.risk import RiskLimits
        limits = RiskLimits(max_gross=MAX_GROSS, max_coin=MAX_COIN, max_turnover=MAX_TURNOVER, max_data_age_h=se.LIMITS_MAX.max_data_age_h)
        carry = _renormed(lambda now, state=BOOK, equity=None, book=None: se._core_carry(now, state=state, equity=equity, book=book, mult=MAINNET_CORE_CARRY_MULT), cfg, path)
        return dict(targets_path=path, extras=se._core_extras, carry_scale=carry, limits=limits, margin_target=se.MARGIN_TARGET,
                    net_cap=(se.NET_CRYPTO_CAP, se.NET_XYZ_CAP), cut_order=se.MAX_CUT_ORDER, hedge=False, max_dd=cfg["max_dd"], max_day=cfg["max_day"], **ramp)
    if cfg.get("runner") == "stack":
        from ..desk.risk import RiskLimits
        limits = RiskLimits(max_gross=MAX_GROSS, max_coin=MAX_COIN, max_turnover=MAX_TURNOVER, max_data_age_h=se.LIMITS_MAX.max_data_age_h)
        carry = (lambda now: (1.0, "preview: the stack runner's carry at 1x")) if preview else _renormed(mainnet_carry, cfg, path)
        return dict(targets_path=path, extras=no_extras, carry_scale=carry, limits=limits, margin_target=se.MARGIN_TARGET,
                    net_cap=(se.NET_CRYPTO_CAP, se.NET_XYZ_CAP), cut_order=se.MAX_CUT_ORDER, hedge=False, max_dd=cfg["max_dd"], max_day=cfg["max_day"], **ramp)
    extras = (lambda now: dynamic.combo_extras(now)) if preview else mainnet_extras
    carry = (lambda now: (dynamic.combo_shares(dynamic.allocate(now))[1], "preview: the testnet book's carry lever")) if preview else _renormed(mainnet_carry, cfg, path)
    from ..desk.risk import RiskLimits
    limits = RiskLimits(max_gross=MAX_GROSS, max_coin=MAX_COIN, max_turnover=MAX_TURNOVER, max_data_age_h=se.LIMITS_MAX.max_data_age_h)
    return dict(targets_path=path, extras=extras, carry_scale=carry, limits=limits, margin_target=se.MARGIN_TARGET,
                net_cap=(se.NET_CRYPTO_CAP, se.NET_XYZ_CAP), cut_order=se.MAX_CUT_ORDER, hedge=False, max_dd=cfg["max_dd"], max_day=cfg["max_day"], **ramp)


def sleeve_kwargs(cfg: Mapping, spot) -> dict:
    """stack_exec.run's hedge_share when the pass's spot leg is the real one, {} otherwise (the default: nothing changes)."""
    return {"hedge_share": hedge_share(cfg)} if isinstance(spot, MainnetSpot) else {}


def _dry_exchange(factory: Optional[Callable] = None):
    """A public ccxt Hyperliquid (no key: it cannot sign) pointed at mainnet, for the dry run's market list and precision."""
    if factory is None:
        import ccxt
        factory = ccxt.hyperliquid
    ex = factory({"options": dict(CCXT_QUIET)})
    _implode_hosts(ex)
    return ex


def _record_only(ex, sent: list) -> None:
    """The dry run's exchange: create_order records the order and answers it as filled at its price; nothing can be signed or sent."""
    def create_order(symbol, kind, side, amount, price=None, params=None):
        sent.append({"symbol": symbol, "type": kind, "side": side, "amount": float(amount), "price": None if price is None else float(price),
                     "params": dict(params or {})})
        return {"filled": float(amount), "average": float(price) if price is not None else None, "status": "closed"}

    def refuse(*a, **k):
        raise RuntimeError("refusing: the dry run sends nothing")

    def refuse_check(params) -> None:
        raise RuntimeError("refusing: the dry run sends nothing")
    ex.create_order = create_order
    for name in ("privatePostExchange", "private_post_exchange", "create_orders", "cancel_order", "cancel_orders", "edit_order", "set_leverage",
                 "set_margin_mode"):
        setattr(ex, name, refuse)
    _guard_exchange_path(ex, refuse_check)


def _dry_venue_class():
    """The live venue (MainnetVenue: its market list, precision, price band, margin line and minimums) on a simulated account that starts
    flat at the dry run's equity; orders are recorded by the exchange (_record_only), never signed or sent (lane G, 2026-11-18: the dry
    run used FundedPaperVenue and turned green on a path the live pass does not take). Defined late: MainnetVenue is below."""
    class _Dry(MainnetVenue):
        name = "hyperliquid-mainnet-dry"
        dry = True

        def __init__(self, ex, address, cap, post, builder, equity: float):
            super().__init__(ex, address, cap, post, builder)
            self.dry_eq, self.dry_pos = float(equity), {}
            self.held_back: List[str] = []           # openings the live venue would hold back at submit (margin ceiling, not openable)

        def openable(self) -> set:
            return self._listed_open()               # HALT ignored: the dry run shows what the first pass sends once HALT is lifted

        def real_account(self):
            m = self.mids()
            used = sum(abs(q) * float(m.get(c, 0.0)) / self.leverage(c) for c, q in self.dry_pos.items())
            self._held = dict(self.dry_pos)
            return self.dry_eq, dict(self.dry_pos), (used / self.dry_eq if self.dry_eq > 0 else float("inf"))

        def leverage(self, coin: str) -> float:
            return super().leverage(coin) if self.address else 1.0

        def recent_fills(self, since_ms: int) -> list:
            return []

        def submit(self, o: Order) -> Fill:
            from ..desk.execution import STALE_SKIP
            f = super().submit(o)
            if not f.ok and not o.reduce_only and str(f.error or "").startswith((MARGIN_SKIP, NOT_OPENABLE, STALE_SKIP)):
                self.held_back.append(o.coin)
            if f.ok:
                q = self.dry_pos.get(o.coin, 0.0) + o.side * float(f.filled_qty)
                self.dry_pos = {**self.dry_pos, o.coin: q} if abs(q) > 1e-12 else {k: v for k, v in self.dry_pos.items() if k != o.coin}
                self._use = None                     # the next margin reading includes it
            return f
    return _Dry


def dry_run(now: Optional[pd.Timestamp] = None, cfg: Optional[dict] = None, equity: Optional[float] = None, exchange=None,
            post: Callable = INFO_POST) -> dict:
    """The first live pass at the cap (or the account's equity when lower) through the live venue, on a simulated flat account in a fresh
    folder: the orders it would send, recorded by an exchange that sends nothing (DryMainnetVenue). Nothing is signed."""
    from . import stack_exec as se
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    cfg = cfg or config()
    eq = float(cfg["cap_usd"]) if equity is None else min(float(cfg["cap_usd"]), float(equity))
    tmp = STATE / "dry"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)
    from . import dynamic
    ms = dynamic.mainnet_shares()
    preview = not (ms["carry"] > 0 or any(v > 0 for v in ms["sleeves"].values()))     # nothing approved: show what approving everything would send
    sent: list = []
    ex = exchange if exchange is not None else _dry_exchange()
    _record_only(ex, sent)
    # Builder markets as a unified account would trade them; any other mode skips every builder market, as the live pass does.
    venue = _dry_venue_class()(ex, cfg.get("address") or "", eq, post, builder_markets(UNIFIED, cfg), equity=eq)
    share = hedge_share(cfg) if spot_on() else None    # the spot leg as a unified account runs it, on paper spot in the dry folder
    if share is not None:
        venue.first_open = hx.HEDGE_COIN
    rec = se.run(state=tmp, now=now, force=True, built=(venue, NoSpot(tmp) if share is None else _DrySpot(tmp, eq)),
                 **run_kwargs(cfg, preview=preview), **({} if share is None else {"hedge_share": share}))
    orders = rec.get("orders") or []
    builder = sorted(c for c, why in (rec.get("skipped") or {}).items() if ":" in c and "not listed" in str(why))
    small = [o["coin"] for o in orders if abs(float(o.get("qty", 0)) * float(o.get("mid", 0))) < MIN_ORDER_USD]
    gross = sum(abs(float(o.get("qty", 0)) * float(o.get("mid", 0))) for o in orders) / eq if eq else 0.0
    last = _load(tmp / "last_run.json")
    try:                                               # the stops that would rest on the exchange for this book: listed, never sent from here
        pct = xs.pct_of(cfg)
        m = venue.mids()
        book_eq, held = venue.account()
        pcts, over = xs.weighted_pcts(held, m, book_eq, pct, xs.leg_loss_of(cfg)) if xs.by_weight_on(cfg) else ({}, [])
        stops = {"on": xs.switched_on(cfg), "pct": pct, "by_weight": xs.by_weight_on(cfg), "over_leg_loss": over,
                 "stops": [{"coin": w.coin, "side": w.side, "qty": w.qty, "trigger": w.trigger, "usd": round(w.qty * m[w.coin], 2)} for w in xs.plan(held, m, pct, pcts)]}
    except ValueError as e:
        stops = {"on": xs.switched_on(cfg), "error": str(e), "stops": []}
    # Green only with orders to send and none held back at submit: under HALT, or with most openings over the margin ceiling, an
    # empty or cut first pass used to pass (review of lane E1).
    ok = (rec.get("status") in ("traded", "resized") and not rec.get("failed") and gross <= MAX_GROSS + (share or 0.0) + 1e-6 and not preview
          and len(orders) >= 1 and not venue.held_back)
    notes = (rec.get("notes") or [])[-5:]
    if halt_in_place():
        notes = ["HALT is in place: the dry run ignores it and shows what the first pass sends once HALT is lifted"] + notes
    if venue.held_back:
        notes = [f"{len(venue.held_back)} opening order(s) the live venue would hold back ({', '.join(sorted(set(venue.held_back)))[:120]})"] + notes
    out = {"ran": now.isoformat(timespec="seconds"), "ok": bool(ok), "preview": preview, "equity": eq, "cap_usd": float(cfg["cap_usd"]), "status": rec.get("status"), "orders": len(orders), "gross": round(gross, 3),
           "path": "the live venue, orders recorded and none sent", "sent": len(sent), "failed": rec.get("failed", 0), "held_back": sorted(set(venue.held_back)),
           "under_min": small, "builder_skipped": builder, "builder_traded": sorted({o["coin"] for o in orders if ":" in o["coin"]}), "margin_use_model": last.get("margin_use"), "notes": notes, "exch_stops": stops,
           "leverage_reads": venue.lev_warm,       # the warm-up before the first opening: cached, read, failed, skipped (at 1x)
           "legs": sorted(({"coin": o["coin"], "side": int(o["side"]), "usd": round(float(o["qty"]) * float(o["mid"]), 2)} for o in orders), key=lambda r: -r["usd"]),
           **({} if share is None else {"spot_leg": {"share": share, "spot_orders": rec.get("spot_orders") or [], "hedge": rec.get("hedge")}})}
    _save(DRY, out)
    return out


# ------------------------------------------------------------------------------------------------ the live venue (armed only)
def ccxt_refusal() -> Optional[str]:
    """Why the installed ccxt may not sign on mainnet, None when it may: apex.version_guard.assert_ccxt_ok (lane E2: a tested version, and
    a Hyperliquid class that signs through privatePostExchange alone, which the wrapper below guards). Fails closed if apex.version_guard
    is missing or broken: never sign unchecked on mainnet."""
    try:
        from ..version_guard import assert_ccxt_ok
    except Exception as e:                           # missing or broken version_guard MUST refuse rather than sign unchecked
        return f"the ccxt check could not be loaded ({type(e).__name__}: {getattr(e, 'name', '') or str(e)[:120]})"
    try:
        assert_ccxt_ok()
        return None
    except Exception as e:
        return f"{type(e).__name__}: {str(e)[:300]}"


def _implode_hosts(ex) -> None:
    """ccxt 4.5.45 keeps its API addresses as the template https://api.{hostname} until a request is signed, so require_mainnet refused
    every real exchange object and the armed loop could never build one (lane G, 2026-11-18). The hostname is filled in here, as ccxt
    itself would at the first request; the result is what require_mainnet then checks."""
    api = getattr(ex, "urls", {}).get("api") if isinstance(getattr(ex, "urls", None), dict) else None
    fill = getattr(ex, "implode_hostname", None)
    if not callable(fill) or api is None:
        return
    if isinstance(api, dict):
        ex.urls["api"] = {k: fill(v) if isinstance(v, str) else v for k, v in api.items()}
    elif isinstance(api, str):
        ex.urls["api"] = fill(api)


def make_exchange(address: str, key: str, factory: Optional[Callable] = None, expected_arm: Optional[dict] = None):
    """ccxt pointed at mainnet, with the signer wrapped: nothing but an order or a cancel by client id can leave this process, and of
    trigger orders only this loop's own protective stop (trigger_refusal). Refuses a ccxt the signer was not tested with (ccxt_refusal)."""
    if factory is None:
        why = ccxt_refusal()
        if why:
            raise RuntimeError(f"refusing to sign with this ccxt: {why}")
        import ccxt
        factory = ccxt.hyperliquid
    ex = factory({"walletAddress": address, "privateKey": key, "options": dict(CCXT_QUIET)})
    _implode_hosts(ex)
    require_mainnet(ex)
    raw = ex.privatePostExchange
    bound_token = _arm_token(expected_arm)

    def check(request) -> None:
        action = (request.get("action") or {}) if isinstance(request, dict) else {}
        kind = action.get("type")
        if kind not in ALLOWED_ACTIONS:
            raise RuntimeError(f"refusing to send a {kind!r} action on mainnet")
        why = (trigger_refusal(action) or own_order_refusal(action, request)) if kind == "order" else None
        if why:
            raise RuntimeError(f"refusing to send {why} on mainnet")
        require_mainnet(ex)
        cur = armed()
        if not cur:
            raise RuntimeError("refusing: mainnet is not armed")
        if armed_elsewhere(cur):
            raise RuntimeError("refusing: mainnet was armed on another machine, not this one")
        if bound_token is not None and _arm_token(cur) != bound_token:
            raise RuntimeError("refusing: mainnet arm record changed mid-pass")
        bound_attr = _arm_token(getattr(ex, "_apex_expected_arm", None))
        if bound_attr is not None and _arm_token(cur) != bound_attr:
            raise RuntimeError("refusing: mainnet arm record changed mid-pass")
        if getattr(ex, "_apex_close_only", False) and kind == "order":
            orders_in = action.get("orders") if isinstance(action.get("orders"), list) else []
            spot_mkt = (getattr(ex, "markets", None) or {}).get(hx.SPOT_SYMBOL)
            spot_aid = None
            if isinstance(spot_mkt, dict) and spot_mkt.get("spot") is True and not isinstance(spot_mkt.get("baseId"), bool):
                try:
                    aid = int(spot_mkt["baseId"])
                    spot_aid = aid if 10000 <= aid < 100000 else None
                except (KeyError, TypeError, ValueError):
                    pass
            ok = lambda o: isinstance(o, dict) and (
                o.get("r") is True or (spot_aid is not None and o.get("b") is False and xs.plain_order(o)
                                       and not isinstance(o.get("a"), bool) and o.get("a") == spot_aid)
            )
            if not orders_in or not all(ok(o) for o in orders_in):
                raise RuntimeError("refusing: close-only pass cannot send opening orders")

    def only_orders(request, *a, **k):
        check(request)
        return raw(request, *a, **k)
    ex.privatePostExchange = only_orders
    ex.private_post_exchange = only_orders           # the snake-case name is a second way in (review of lane E1)
    _guard_exchange_path(ex, check)
    return ex


# Latency audit 2026-12-01 (stack_testnet's B4): the --loop keeps one exchange object for its process instead of building one, and reading
# every market (load_markets), every five minutes. It is built by make_exchange, so it carries the same signer guard; it is kept only for the
# same address and key and for EX_MAX_AGE_H (the market list is then read again), and dropped after any pass that raised. one_pass still
# runs key_refusal and ccxt_refusal first at every pass and binds the pass's own arm record and close-only flag on it.
EX_MAX_AGE_H = 1.0
_EX: Dict[str, object] = {}                          # ex, address, key (a salted digest, never the key), built
_EX_SALT = secrets.token_bytes(16)


def drop_exchange() -> None:
    """Forget the loop's exchange object, so the next pass builds one; its pooled connections are closed."""
    ex = _EX.get("ex")
    _EX.clear()
    _fresh_connections(ex)


_MARKET_META_WORDS = (
    "invalid size",
    "order has invalid size",
    "size must be",
    "zero size",
    "invalid price",
    "order has invalid price",
    "tick size",
    "divisible by tick",
    "price must be divisible",
    "invalid tick",
    "precision",
    "unknown asset",
    "asset not found",
    "invalid asset",
    "unknown symbol",
    "bad symbol",
    "does not have market symbol",
    "market not found",
    "asset is delisted",
    "delisted",
    "not active",
    "market closed",
    "szdecimals",
    "sz decimals",
    "lot size",
    "step size",
    "min_size",
    "min size",
)


def _is_market_metadata_refusal(err) -> bool:
    """True when an order refusal or exception indicates stale cached market metadata (size/price/tick/precision/unknown-asset),
    so the cached shared_exchange should be dropped and markets reloaded on the next pass (protecting FLATTEN closes)."""
    if err is None:
        return False
    if isinstance(err, BaseException):
        try:
            from ccxt.base.errors import BadSymbol, MarketClosed, NetworkError
        except ImportError:
            BadSymbol = MarketClosed = NetworkError = ()
        if NetworkError and isinstance(err, NetworkError):
            return False
        if isinstance(err, KeyError) or (BadSymbol and isinstance(err, BadSymbol)) or (MarketClosed and isinstance(err, MarketClosed)):
            return True
        text = str(err).lower()
    else:
        text = str(err).lower()
    if not text or any(w in text for w in TRANSIENT_WORDS):
        return False
    return any(w in text for w in _MARKET_META_WORDS)


def _fresh_connections(ex) -> None:
    close = getattr(getattr(ex, "session", None), "close", None)
    if callable(close):
        try:
            close()
        except Exception:                            # closing pooled sockets is housekeeping: never a reason to stop a pass
            pass


def shared_exchange(addr: str, key: str, factory: Optional[Callable] = None) -> Tuple[object, str]:
    """(the loop's exchange object for this account and key, "built" or "reused")."""
    digest = hmac.new(_EX_SALT, key.encode("utf-8"), hashlib.sha256).hexdigest()
    ex = _EX.get("ex")
    if (ex is not None and _EX.get("address") == addr.lower() and hmac.compare_digest(str(_EX.get("key")), digest)
            and abs(time.time() - float(_EX["built"])) < EX_MAX_AGE_H * 3600):
        _fresh_connections(ex)                       # no pass starts on a socket that sat idle since the last one
        try:                                         # an earlier pass's flag never carries over: close-only (fail closed) until
            setattr(ex, "_apex_close_only", True)    # one_pass binds this pass's own flag and arm record on it
        except (AttributeError, TypeError):
            pass
        return ex, "reused"
    drop_exchange()
    ex = (factory or make_exchange)(addr, key)
    _EX.update(ex=ex, address=addr.lower(), key=digest, built=time.time())
    return ex, "built"


def _guard_exchange_path(ex, check: Callable[[dict], None]) -> None:
    """ccxt's request() and fetch2() reach the exchange endpoint too: a call for path "exchange" is checked as privatePostExchange is."""
    for name in ("request", "fetch2"):
        raw = getattr(ex, name, None)
        if not callable(raw):
            continue

        def guarded(path, api="public", method="GET", params=None, *a, _raw=raw, **k):
            if str(path).strip("/").endswith("exchange"):
                check(params if isinstance(params, dict) else {})
            return _raw(path, api, method, params if params is not None else {}, *a, **k)
        setattr(ex, name, guarded)


def trigger_refusal(action: dict) -> Optional[str]:
    """Why an order action must not be signed for what it carries besides plain orders, or None. Until 2026-11-17 any "order" action
    passed, a trigger order of any kind included. Now an entry that is not a plain limit or market order passes only as the protective
    stop exch_stops places: reduce-only, a stop loss, a market trigger, under a stop id, ungrouped, and only while exch_stops is on.
    A take-profit, a trigger that could open or add, one under another id, a TP/SL group: refused."""
    orders = action.get("orders")
    if "orders" in action and not isinstance(orders, list):      # a tuple is signed and sent exactly as a list is, and was not looked at (security review, 2026-11-18)
        return "an order action whose orders are not a list"
    odd = [o for o in (orders or []) if not xs.plain_order(o)]
    if not odd:
        return None
    if not xs.switched_on(config()):
        return "a trigger order while exch_stops is off"
    if action.get("grouping", "na") != "na":
        return "a grouped trigger order"
    if not all(xs.is_stop_order(o) for o in odd):
        return "a trigger order that is not this loop's reduce-only stop"
    return None


def own_order_refusal(action: dict, request: Optional[dict] = None) -> Optional[str]:
    """Why an order action must not be signed for whose order it is, or None (OMS review L4, audit E07, 2026-11-21). Every mainnet send path
    (MainnetVenue.submit through order_cloid, exch_stops through its stop ids) carries this machine's id, so this refuses nothing the loop
    sends: a plain order whose client id is missing or is not ORDER_PREFIX + this machine's tag (another system's order, or a resend under
    another machine's name), an action that adds a builder fee to every order (ccxt does so once its approvedBuilderFee option is set), and
    an order placed for a vault or sub-account. Stricter only: trigger orders keep trigger_refusal's own rule."""
    if "builder" in action:
        return "an order action that carries a builder fee"
    if isinstance(request, dict) and request.get("vaultAddress"):
        return "an order for a vault or sub-account"
    pre = (ORDER_PREFIX + xs.host_tag()).lower()
    for o in action.get("orders") or []:
        if xs.plain_order(o) and not str(o.get("c") or "").lower().startswith(pre):
            return "a plain order that does not carry this machine's client id"
    return None


def require_mainnet(ex) -> None:
    urls = ex.urls.get("api", {})
    vals = list(urls.values()) if isinstance(urls, dict) else [urls]
    if not vals or not all(is_mainnet_url(u) for u in vals):
        raise RuntimeError("refusing: exchange is not pointed at Hyperliquid mainnet")
    if (ex.options or {}).get("sandboxMode"):
        raise RuntimeError("refusing: sandbox mode is on")


# One account reading for the reads a pass makes back to back (2026-12-09, tests/hl_order_path_bench.py). A pass read the whole account
# 15 times, 12 of them one after another before its first order: six requests and weight 66 each (990 of the pass's 1,180), and each a
# round trip its first order waits for. With the owner's switch account_snapshot (OFF until the JSON value true)
# MainnetVenue.real_account returns a reading at most ACCOUNT_SNAPSHOT_S old again, as long as nothing has been sent and no new look
# was asked for since it was taken: anything sent (an order, a batch, a spot order) and refresh() (the second look before a limit
# trips, hl_core_exec.confirmed_halt) make the next call read the exchange. Off: every call reads, exactly as before.
ACCOUNT_SNAPSHOT_S = 1.0
DEFAULTS["account_snapshot"] = False
SWITCHES += ("account_snapshot",)


class MainnetVenue(Venue):
    """Real orders, sized on min(equity, cap). Market IOC within MAX_SLIPPAGE; an order is a success only with a confirmed size and price."""
    name = "hyperliquid-mainnet"
    min_order_usd = MIN_ORDER_USD
    dry = False                                      # the dry run's subclass: no ARMED needed, no id recorded, the exchange records only
    hedge = None                                     # MainnetSpot when the sleeve runs: its HYPE is valued in the book (account) and checked at submit
    first_open = None                                # set with it to the hedge coin: the short is the first opening of a pass (Executioner.plan)
    _acct: Optional[dict] = None                     # the last account_read, which the spot leg reads its balances from (one snapshot)
    _hype_sent = Decimal(0)                          # HYPE perp filled since that read, so the naked-short check sees this pass's own fills

    def __init__(self, ex, address: str, cap_usd: float, post: Callable = INFO_POST, builder: Optional[set] = None,
                 modes: Optional[Dict[str, dict]] = None):
        self.ex, self.address, self.cap, self._post = ex, address, float(cap_usd), post
        self.close_only: bool = False
        self.hype_unpriced: str = ""                 # W62 A-15: why this pass went close-only for want of a fresh HYPE mid ("" when it did not)
        require_mainnet(ex)
        self.ex.load_markets()
        self._m: Optional[Dict[str, float]] = None
        self._m_at: Optional[float] = None            # when _m was read (clock), for oms_switches.FRESH_MID
        self._mid_retry_at = 0.0                      # after a failed re-read, the old prices are not read again before this
        self._carried: set = set()                    # coins a re-read did not answer for: their kept price is not fresh
        self.clock: Callable[[], float] = time.monotonic
        self.exit_slippage: Optional[str] = None      # a flatten's closes, set by stack_exec.flatten_now (oms_switches.EXIT_BAND)
        self._held: Dict[str, float] = {}
        self.snapshot = switch_on("account_snapshot")      # the owner's switch, read once a pass
        self._snap: Optional[tuple] = None           # (when, equity, positions, margin use): the reading real_account may return again
        self._use: Optional[float] = None            # margin in use over equity: the last reading plus what was sent since (MARGIN_TTL_S)
        self._use_d = Decimal(0)
        self._use_at, self._use_eq = 0.0, 0.0
        self._group_margin_usd = Decimal(0)          # margin USD reserved by prepared-but-unsent openings in an active submit_many group
        self._last_order_margin_usd = Decimal(0)     # margin USD computed for the opening most recently prepared
        self._lev: Dict[str, float] = {}             # each market's cross leverage on this account, read once per venue (per pass)
        self._lev_reads, self._lev_cache = 0, None
        self._planned: set = set()                   # this pass's planned openings (venue_order), whose leverage warm() reads at once
        self.lev_warm: Optional[dict] = None         # what the last warm-up read: cached, read, failed, skipped
        self._modes = modes                          # each market's margin mode and delisting (stack_exec.margin_modes), read on first use
        from .stack_testnet import market_symbol
        self.builder = {c for c in (builder or set()) if market_symbol(ex, c) in ex.markets}      # see builder_markets: only those ccxt lists
        # stack_exec.run reads these of any venue (C1, review of 2026-11-18: without them every full pass raised after its orders had gone,
        # so last_run.json was never written and every 5-minute pass traded again). Funding on mainnet is the exchange's own and is in the
        # account's value, so nothing is accrued here; rates_fn feeds the funding stop and the weekend fade's emergency check.
        self.s: dict = {}

    def rates_fn(self) -> Dict[str, float]:
        """Each market's funding rate an hour, from mainnet: the reader the testnet copy's shadow uses, through this venue's post. A
        failure is raised as one stack_exec.run knows (a read that waits for the next pass), never as a type that would stop the pass."""
        from . import stack_exec as se
        try:
            return se.hourly_rates(self._post)
        except (requests.RequestException, ValueError, KeyError):
            raise
        except Exception as e:                       # a malformed answer: TypeError, AttributeError and the like
            raise ValueError(f"funding rates unreadable: {type(e).__name__}") from None

    def refresh(self) -> None:
        """Forget the prices kept for this pass: the second look before a limit trips (hl_core_exec.confirmed_halt) must be a new read."""
        self._m = None
        self._stale()

    def _builder(self) -> set:
        """Builder markets this pass may trade: the ones allowed to open, and any the account already holds, so a held one is always
        priced and can always be reduced or closed."""
        return self.builder | {c for c in self._held if ":" in c}

    def _mode_info(self) -> Dict[str, dict]:
        if self._modes is None:
            from . import stack_exec as se
            try:
                self._modes = se.margin_modes(post=self._post) or {}
            except Exception:                        # unknown modes: ccxt's own market flags still apply
                self._modes = {}
        return self._modes

    def openable(self) -> set:
        """Markets a new position may be opened or added to: listed, active, cross margin and not delisted, plus the builder markets
        allowed to open that pass the same checks. An isolated-only market opens at its own leverage outside the margin the loop reads,
        and a delisted one only reduces (review, 2026-11-18). Under HALT: none, so the planner skips every opening (NOT_OPENABLE) and no
        refusal reads as a failed order. Coins are Hyperliquid's own names (kPEPE), from the market's info, where ccxt's base is KPEPE."""
        return set() if (halt_in_place() or self.close_only) else self._listed_open()

    def _listed_open(self) -> set:
        """openable() without HALT: the markets this venue lists as open to new positions."""
        from .stack_exec import ISOLATED
        from .stack_testnet import market_symbol
        modes = self._mode_info()

        def shut(m: Optional[dict], coin: str) -> bool:
            if m is not None:
                info_ = m.get("info") if isinstance(m.get("info"), dict) else {}
                if not m.get("active", True) or info_.get("onlyIsolated") is True or info_.get("isDelisted") is True or info_.get("marginMode") in ISOLATED:
                    return True
            mm = modes.get(coin) if isinstance(modes, dict) else None
            return isinstance(mm, dict) and bool(mm.get("delisted") or mm.get("mode") in ISOLATED)
        out = set()
        for m in self.ex.markets.values():
            if not (m.get("swap") and m.get("quote") == "USDC"):
                continue
            info_ = m.get("info") if isinstance(m.get("info"), dict) else {}
            coin = str(info_.get("name") or m.get("base") or "")
            if not coin or ":" in coin or shut(m, coin):  # a builder market opens only through self.builder, below
                continue
            out.add(coin)
        for c in self.builder:
            if not shut(self.ex.markets.get(market_symbol(self.ex, c)), c):
                out.add(c)
        return out

    def tradable(self):
        """Openable markets and every coin the account holds: what is held can always be reduced or closed, whatever its market's state."""
        return self._listed_open() | self._builder() | {c for c, q in self._held.items() if q}

    def mids(self):
        if self._m is None:
            m = {k: float(v) for k, v in info({"type": "allMids"}, self._post).items() if not k.startswith("@")}
            want = self._builder()
            if want:
                try:                                 # no builder price this pass: those legs have no price and are left alone
                    m.update({k: float(v) for k, v in info({"type": "allMids", "dex": BUILDER_DEX}, self._post).items() if k in want})
                except (requests.RequestException, ValueError, TypeError, AttributeError):
                    pass
            self._m, self._m_at, self._carried = m, self.clock(), set()
        return self._m

    def _quick_mids(self, timeout: float) -> Dict[str, float]:
        """The prices mids() reads, each read given timeout seconds rather than info()'s 15: a close must not wait long on a re-read. A failed
        builder read gives no builder prices, as in mids(); fresh() keeps the old ones for the pass but never as fresh."""
        def read(body):
            r = self._post(MAINNET_API + "/info", json=body, timeout=timeout)
            r.raise_for_status()
            return r.json()
        m = {k: float(v) for k, v in read({"type": "allMids"}).items() if not k.startswith("@")}
        want = self._builder()
        if want:
            try:
                m.update({k: float(v) for k, v in read({"type": "allMids", "dex": BUILDER_DEX}).items() if k in want})
            except (requests.RequestException, ValueError, TypeError, AttributeError):
                pass
        return m

    def fresh(self, o: Order) -> Tuple[Order, str]:
        """OMS M1 (oms_switches.FRESH_MID): the order priced from a mid no older than MID_MAX_AGE_S, read again when it is older, and why it
        must not go ("" when it may). Off, or with a young mid, the order is returned as it came. An opening with no new price is a
        STALE_SKIP; a reduction then goes at the price it has, as a close must never wait on a read."""
        from . import oms_switches as sw
        from ..desk.execution import STALE_SKIP
        if not sw.FRESH_MID or self._m_at is None:
            return o, ""
        now = self.clock()
        age = now - self._m_at
        if age <= sw.MID_MAX_AGE_S and self._m is not None:   # prices forgotten since (real_account, refresh) are read again
            px = None if o.coin in self._carried else self._m.get(o.coin)     # a young read without this coin: not fresh for it
        else:
            px = None
            if now >= self._mid_retry_at:
                try:
                    m, old = self._quick_mids(sw.FRESH_READ_TIMEOUT_S), dict(self._m or {})
                    self._carried = set(old) - set(m)        # kept for the pass's other readers, never taken for fresh here
                    self._m, self._m_at = {**old, **m}, self.clock()
                    px = m.get(o.coin)
                except Exception:                    # requests and ccxt raise many types: the prices kept stay, and are not read for a
                    self._mid_retry_at = self.clock() + sw.MID_MAX_AGE_S     # while, counted from the failure (a hung read is one wait)
        try:
            ok = px is not None and math.isfinite(float(px)) and float(px) > 0
        except (TypeError, ValueError):
            ok = False
        if ok:
            return Order(o.coin, o.side, o.qty, o.reduce_only, float(px), o.cloid), ""
        if o.reduce_only:
            return o, ""
        return o, f"{STALE_SKIP}: {o.coin}'s mid is {age:.0f} s old and could not be read again; priced again next pass"

    def real_account(self) -> Tuple[float, Dict[str, float], float]:
        snap = self._snap                            # account_snapshot (above); None with the switch off
        if snap is not None and 0 <= self.clock() - snap[0] <= ACCOUNT_SNAPSHOT_S:
            return snap[1], dict(snap[2]), snap[3]
        a = account_read(self.address, self._post)
        self._acct, self._hype_sent = a, Decimal(0)
        if self.hedge is not None:                   # a fresh read is the spot leg's truth again (after a trade it may have held a lower bound)
            self.hedge.read_again()
        self.unread = list(a.get("unread") or [])    # oms_switches.PARTIAL_ACCOUNT_READ; always [] with it off
        try:                                         # the liquidation watch's picture, read by the owner notices and the app; never fails the read
            _save(LIQ_FILE, {"at": pd.Timestamp.now(tz="UTC").isoformat(), "liq": a.get("liq") or {}, "near": liq_near(a.get("liq") or {})})
        except Exception:
            pass
        if set(a["positions"]) != set(self._held):
            self._m = None                           # a builder market newly held (or gone) changes which prices are read
        self._held = dict(a["positions"])
        out = a["equity"], a["positions"], (a["margin_used"] / a["equity"] if a["equity"] > 0 else float("inf"))
        self._snap = (self.clock(), out[0], dict(out[1]), out[2]) if self.snapshot else None
        return out

    def _stale(self) -> None:
        """The next real_account reads the exchange: called before anything is sent, and when a new look is asked for (refresh)."""
        self._snap = None

    def account(self):
        eq, pos, _ = self.real_account()
        return min(eq + self._hedge_value(), self.cap), pos

    def limit_equity(self) -> float:
        """The account's own value, not capped: hl_core_exec._account_halt checks the drawdown and day limits on it as well as on the
        capped book, so a loss in money above the cap is seen (review, 2026-11-18). A deposit or withdrawal is taken out of the limits'
        baselines by _adjust_risk_for_transfers (TRANSFER_ADJUST), so it does not read as a loss or a gain. The spot leg's HYPE is in it: a buy turns USDC into HYPE, not into a loss.
        With HYPE held and no fresh HYPE price the leg is valued as _hedge_value says (W62 A-15): the check always runs, never skipped."""
        return self.real_account()[0] + self._hedge_value()

    def _hedge_value(self) -> float:
        """The spot leg's HYPE (0 with no leg), one valuation for the capped book (account) and the account's own limit check
        (limit_equity) alike, so the peak and the value now are never measured two ways. At the fresh HYPE mid; with none, at the last
        good mid while it is younger than HYPE_PX_MAX_AGE_S, then at 0 (W62 A-15). Without a fresh mid the pass turns close-only
        (hype_unpriced says why): nothing opens and the spot buy is refused, while reductions, a FLATTEN and the limits still act."""
        q = self.hedge.holding() if self.hedge is not None else 0.0
        if not q > 0:
            return 0.0
        px, fresh = self._hype_price()
        if not fresh:
            self.close_only = True
            self.hype_unpriced = ("no fresh HYPE mid: the spot leg is valued at the last good mid, "
                                  f"under {HYPE_PX_MAX_AGE_S / 60:.0f} min old" if px else
                                  f"no HYPE mid for over {HYPE_PX_MAX_AGE_S / 60:.0f} min (or none kept): the spot leg counts 0")
        v = q * px if px else 0.0
        return v if math.isfinite(v) and v > 0 else 0.0

    def _hype_price(self) -> Tuple[Optional[float], bool]:
        """(HYPE mid, fresh). A finite positive mid from this pass's read is fresh and is kept with its time on the exchange object, which the
        armed loop's passes share (shared_exchange); without one, the kept mid while it is at most HYPE_PX_MAX_AGE_S old (not fresh), else
        (None, False). A kept mid is never taken for fresh."""
        now = float(self.clock())
        try:
            px = float(self.mids().get(hx.HEDGE_COIN))
        except Exception:                            # no price (None), a malformed one, or the read itself failed: requests raise many types
            px = float("nan")
        mark = self._hype_mark()
        if math.isfinite(px) and px > 0:
            mark["px"], mark["at"] = px, now
            return px, True
        kept, at = mark.get("px"), mark.get("at")
        if isinstance(kept, float) and isinstance(at, float) and 0.0 <= now - at <= HYPE_PX_MAX_AGE_S:
            return kept, False
        return None, False

    def _hype_mark(self) -> dict:
        mark = getattr(self.ex, "_apex_hype_mark", None)
        if not isinstance(mark, dict):
            mark = {}
            try:
                setattr(self.ex, "_apex_hype_mark", mark)
            except (AttributeError, TypeError):      # an exchange object that takes no attribute: kept for this pass only
                mark = self.__dict__.setdefault("_hype_mark_local", {})
        return mark

    def _naked(self, o: Order) -> str:
        """Why this HYPE perp sell would take the short past the spot leg's HYPE plus the carry book's own MAX_COIN, "" when it would not
        (invariant I1: a backstop; hl_core_exec.perp_targets already sizes the short to the spot held)."""
        spot = _finite_dec(self.hedge.holding(), "spot_hype")
        px, qty = _finite_dec(o.mid, "mid"), _finite_dec(o.qty, "quantity")
        if spot < 0 or px <= 0 or qty <= 0:
            raise RuntimeError("invalid HYPE spot holding, mid or quantity")
        held = _finite_dec(self._held.get(o.coin, 0), "HYPE position")
        short = max(Decimal(0), qty - held - self._hype_sent)
        equity = _finite_dec((self._acct or {}).get("equity", 0), "equity")
        book = min(equity + spot * px, _finite_dec(self.cap, "cap"))
        room = spot + Decimal(str(MAX_COIN)) * book / px
        return "" if short <= room * Decimal("1.000001") else f"naked short refused: {o.coin} short {short:.4f} past spot {spot:.4f} plus the {MAX_COIN:.0%} coin cap"

    def recent_fills(self, since_ms: int) -> list:
        """The account's fills since since_ms, as the exchange lists them (public read). Raises when they cannot be read."""
        out = info({"type": "userFillsByTime", "user": self.address, "startTime": int(since_ms)}, self._post)
        if not isinstance(out, list):
            raise ValueError("the fills answer is not a list")
        return out

    def non_funding_ledger(self, since_ms: int) -> list:
        """The account's non-funding ledger updates (deposits, withdrawals, transfers) since since_ms (audit E09). Raises on bad shape."""
        out = info({"type": "userNonFundingLedgerUpdates", "user": self.address, "startTime": int(since_ms)}, self._post)
        if not isinstance(out, list):
            raise ValueError("the non-funding ledger answer is not a list")
        return out

    def margin_use(self) -> float:
        """Margin in use over equity for the check before an opening order: read from the exchange when the last reading is older than
        MARGIN_TTL_S, otherwise that reading plus every opening order sent since."""
        if self._use is None or time.monotonic() - self._use_at >= MARGIN_TTL_S:
            prev = self._acct
            eq, _, use = self.real_account()
            self._use_d = Decimal(str(use))
            if self._acct is not None and self._acct is not prev and eq > 0:
                self._use_d = _finite_dec(self._acct["margin_used"], "margin_used") / _finite_dec(eq, "equity")
            if self._group_margin_usd > 0:           # never drop prepared-but-unsent openings if TTL expires mid-prepare
                eq_d = _finite_dec(eq, "equity") if eq > 0 else Decimal(0)
                self._use_d = (self._use_d + self._group_margin_usd / eq_d) if eq_d > 0 else Decimal("Infinity")
                use = float(self._use_d)
            self._use, self._use_at, self._use_eq = use, time.monotonic(), eq
        return self._use

    def leverage(self, coin: str) -> float:
        """The leverage a new position in coin opens at on this account (its cross setting). Each read (activeAssetData, weight 20) is kept
        in LEV_CACHE for LEV_TTL_H and at most LEV_READS_PER_PASS are made a venue (pass); past that, or when a read fails or is not
        cross, 1.0: the most margin an order can take, so the margin figure runs high, never low (review of lane E1)."""
        if coin in self._lev:
            return self._lev[coin]
        v = _lev_of(self._lev_disk().get(coin))
        if v is not None:
            self._lev[coin] = v
            return v
        x, read = 1.0, False
        if self._lev_reads < LEV_READS_PER_PASS:
            self._lev_reads += 1
            try:
                try:
                    from .. import ratelimit
                except ImportError:
                    ratelimit = None
                if ratelimit is not None:
                    ratelimit.acquire(20, "trade")
                lev = (info({"type": "activeAssetData", "user": self.address, "coin": coin}, self._post) or {}).get("leverage") or {}
                v = _lev_num(lev.get("value"))
                if lev.get("type") == "cross" and v is not None:
                    x, read = v, True
            except Exception:
                pass
        self._lev[coin] = x
        if read:
            try:
                cache = {**self._lev_disk(), coin: {"lev": x, "at": pd.Timestamp.now(tz="UTC").isoformat(timespec="seconds")}}
                self._lev_cache = cache
                _save(LEV_CACHE, cache)
            except OSError:
                pass
        return x

    def _lev_disk(self) -> dict:
        if self._lev_cache is None:
            self._lev_cache = _load(LEV_CACHE)
        return self._lev_cache

    def venue_order(self, o: Order, pos: Mapping[str, float]) -> Tuple[Optional[Order], str]:
        """The Executioner's look at each planned order before the gate (execution._venue_checked). Nothing is read or changed here: an
        opening is noted, so the pass's first opening order reads every planned market's leverage at once (warm), after the reductions."""
        if not o.reduce_only:
            self._planned.add(o.coin)
        return o, ""

    def warm(self) -> None:
        """warm_leverage for the planned openings this venue has no leverage for yet. A reduction never calls it, so never waits on it."""
        todo = self._planned - set(self._lev)
        if todo:
            w = warm_leverage(self.address, todo, self._post, known=self._lev, clock=self.clock)
            self._lev.update(w.pop("lev"))
            self.lev_warm, self._lev_cache = w, None     # the file changed: leverage()'s own write must start from it, not from a stale copy

    def submit(self, o: Order) -> Fill:
        p = self._prepare(o)
        return p if isinstance(p, Fill) else self._send(p)

    def _prepare(self, o: Order):
        """submit's checks, in submit's order, up to and including the order's durable line in SENT: the Fill of an order that does not
        go, or (order, symbol, client id, amount, price, slippage, recorded) for _send or a batch."""
        require_mainnet(self.ex)
        if not armed() and not self.dry:
            return Fill(o.coin, False, error="not armed")
        if halt_in_place() and not o.reduce_only and not self.dry:      # HALT: nothing new; a trip's or a FLATTEN's closes still go
            return Fill(o.coin, False, error="halted: HALT refuses opening orders, reductions only")
        if self.close_only and not o.reduce_only and not self.dry:
            return Fill(o.coin, False, error="close_only: this pass refuses opening orders, reductions only")
        if getattr(self, "unread", None) and not o.reduce_only:     # oms_switches.PARTIAL_ACCOUNT_READ: part of the account went unread this
            return Fill(o.coin, False, error="partial account read: " + ", ".join(self.unread) + " not read; reductions only")    # pass
        if not o.reduce_only:                        # the first opening of a pass reads every planned market's leverage (LEV_WARM_MAX);
            try:                                     # the reductions sort first and have gone. A fault leaves leverage() as before
                self.warm()
            except Exception:
                pass
        from .stack_testnet import market_symbol
        sym = market_symbol(self.ex, o.coin)
        cid, recorded = None, False
        planned = o.mid                              # the decision's mid: the price band is measured from it (OMS M1)
        o, stale = self.fresh(o)
        if stale:
            return Fill(o.coin, False, error=stale)
        slippage = self.exit_slippage if o.reduce_only and self.exit_slippage else MAX_SLIPPAGE
        self._last_order_margin_usd = Decimal(0)
        from . import oms_switches as sw
        try:
            qty_d, mid_d = _finite_dec(o.qty, "quantity"), _finite_dec(o.mid, "mid")
            if not o.reduce_only:
                if o.coin not in self.openable():
                    return Fill(o.coin, False, error=NOT_OPENABLE + " (isolated-only, delisted or inactive)")
                naked = self._naked(o) if self.hedge is not None and o.coin == hx.HEDGE_COIN and o.side < 0 else ""
                if naked:
                    return Fill(o.coin, False, error=naked)
                if not sw.MARGIN_INCLUDE_ORDER:
                    use = self.margin_use()
                    if not self._use_d.is_finite() or not 0 <= self._use_d <= Decimal(str(MARGIN_MAX)):
                        return Fill(o.coin, False, error=f"{MARGIN_SKIP}: real margin use {use:.0%} of equity, over the {MARGIN_MAX:.0%} ceiling; "
                                                        "not sent, tried again at the next full pass")
            if qty_d <= 0 or mid_d <= 0:
                return Fill(o.coin, False, error="below venue minimum 10")
            with localcontext():                     # ccxt's decimal_to_precision mutates the thread-global Decimal context (ROUND_HALF_UP + Underflow trap)
                amount_d = _finite_dec(self.ex.amount_to_precision(sym, o.qty), "rounded quantity")
            amount = float(amount_d)
            if amount <= 0:
                return Fill(o.coin, False, error="below venue minimum 10")
            if not o.reduce_only:
                notional = amount_d * min(mid_d, _finite_dec(planned, "planned mid"))
                if notional < Decimal(MIN_ORDER_USD):
                    if sw.SUBMIN_VENUE_SKIP:
                        return Fill(o.coin, False, error=f"{VENUE_SKIP}: ${notional:.2f} after the venue's rounding")
                    return Fill(o.coin, False, error="below venue minimum 10")
            with localcontext():
                price = float(self.ex.price_to_precision(sym, o.mid))
                band = None if o.reduce_only else price_band_breach(planned, sent_price(self.ex, sym, o.mid, o.side))
            if band:
                return Fill(o.coin, False, error=band)
            cid = order_cloid(o.cloid)
            held = "" if self.dry else lookup_first(o.coin, cid, o.reduce_only)
            if held:                                 # lookup first: never sent twice, and no new opening over one nothing has answered for
                return Fill(o.coin, False, error=held)
            if not o.reduce_only and sw.MARGIN_INCLUDE_ORDER:
                self.margin_use()
            if not o.reduce_only and self._use is not None:      # counted before it goes, filled or not: the figure may only run high
                lev, eq = _finite_dec(self.leverage(o.coin), "leverage"), _finite_dec(self._use_eq, "equity")
                order_margin_usd = amount_d * mid_d / lev if lev > 0 else Decimal("Infinity")
                add_margin = order_margin_usd / eq if lev > 0 and eq > 0 else Decimal("Infinity")
                valid_use = self._use_d.is_finite() and self._use_d >= 0
                next_use = self._use_d + add_margin if valid_use else self._use_d
                if sw.MARGIN_INCLUDE_ORDER and (not valid_use or next_use > Decimal(str(MARGIN_MAX))):
                    return Fill(o.coin, False, error=f"{MARGIN_SKIP}: real margin use {self._use:.0%} + order {float(add_margin):.0%} of equity, over the {MARGIN_MAX:.0%} ceiling; "
                                                    "not sent, tried again at the next full pass")
                self._use_d, self._use = next_use, float(next_use)
                self._last_order_margin_usd = order_margin_usd
            try:
                if not self.dry:                     # before it goes: a fill under it is never taken for another loop's, and the line is its
                    record_sent(cid, order={"coin": o.coin, "side": o.side, "qty": amount, "pass": getattr(self, "pass_id", None)})
                    recorded = True                  # in-flight record (inflight.py), closed below once the answer establishes the outcome
            except OSError:                          # disk full, a file held open: an opening order is refused; a close still goes, as a
                if not o.reduce_only:                # trip's or a FLATTEN's close matters more than a false HALT later
                    raise
        except Exception as e:                       # ccxt raises many types; none may stop the other orders
            return self._failed(o, e, cid, recorded)
        return o, sym, cid, amount, price, slippage, recorded

    def _drop_if_stale_markets(self, err) -> None:
        if not self.dry and _is_market_metadata_refusal(err):
            drop_exchange()

    def _failed(self, o: Order, e: Exception, cid, recorded: bool) -> Fill:
        if ":" in o.coin and not o.reduce_only and refused_by_exchange(e):
            _builder_off(o.coin, e)
        self._drop_if_stale_markets(e)
        if recorded and refused_by_exchange(e):      # the exchange said no: closed. Anything else (a timeout) stays open for reconcile
            inflight.record_close(SENT, cid, inflight.REJECT, detail=f"{type(e).__name__}: {str(e)[:120]}")
        return Fill(o.coin, False, error=f"{type(e).__name__}: {str(e)[:200]}")

    def _send(self, p) -> Fill:
        """One prepared order on its own, as submit always sent it."""
        o, sym, cid, amount, price, slippage, recorded = p
        self._stale()
        try:
            with localcontext():
                r = self.ex.create_order(sym, "market", "buy" if o.side > 0 else "sell", amount, price,
                                         {"reduceOnly": o.reduce_only, "clientOrderId": cid, "slippage": slippage})
        except Exception as e:                       # ccxt raises many types; none may stop the other orders
            return self._failed(o, e, cid, recorded)
        if recorded:                                 # never raises; an answer that establishes nothing leaves the record open
            inflight.record_close(SENT, cid, inflight.outcome_of(r))
        return self._filled(o, r.get("filled"), r.get("average"))

    def _filled(self, o: Order, filled, avg) -> Fill:
        try:
            filled, avg = _finite_dec(filled, "filled quantity"), _finite_dec(avg, "average fill price")
            ok = float(filled) > 0 and float(avg) > 0
        except RuntimeError:
            ok = False
        if ok and o.coin == hx.HEDGE_COIN:
            self._hype_sent += o.side * filled
        return Fill(o.coin, True, float(filled), float(avg)) if ok else Fill(o.coin, False, error="unconfirmed fill: reconcile before retry")

    # ------------------------------------------------------------------ opt-in: a pass's orders in one signed action (execution.send_batch)
    # config mainnet_batch_orders (off: every order through submit, exactly as before). Each order still gets every check of submit, one at a
    # time and in order (_prepare: arming, HALT, close-only, partial read, fresh mid, openable, naked short, MARGIN_MAX, minimum, price band,
    # lookup_first) and its fsync'd SENT line before its action goes. Reductions go first, in actions of their own, so a close never shares an
    # action with an opening or waits on one; at most BATCH_MAX orders and one order a market an action, and a group is sent before an order
    # in a market it holds is prepared, so lookup_first sees the earlier order's record. The signer's own checks still run on every action.
    def batches(self) -> bool:
        return not self.dry and switch_on("mainnet_batch_orders")

    def submit_many(self, orders: Sequence[Order]) -> List[Fill]:
        orders = list(orders)
        if len(orders) < 2 or not self.batches():
            return [self.submit(o) for o in orders]
        out: List[Optional[Fill]] = [None] * len(orders)
        try:
            for reducing in (True, False):
                group: list = []
                for i, o in enumerate(orders):
                    if bool(o.reduce_only) is not reducing:
                        continue
                    if group and (
                        len(group) >= BATCH_MAX
                        or any(q[0].coin == o.coin for _, q in group)
                        or (not reducing and (self._use is None or time.monotonic() - self._use_at >= MARGIN_TTL_S))
                    ):
                        self._send_group(group, out, reducing)
                        group = []
                        self._group_margin_usd = Decimal(0)
                    p = self._prepare(o)
                    if isinstance(p, Fill):
                        out[i] = p
                    else:
                        group.append((i, p))
                        if not reducing and self._last_order_margin_usd.is_finite():
                            self._group_margin_usd += self._last_order_margin_usd
                self._send_group(group, out, reducing)
                self._group_margin_usd = Decimal(0)
        finally:
            self._group_margin_usd = Decimal(0)
        return out

    def _send_group(self, group: list, out: list, reducing: bool) -> None:
        if len(group) < 2:                           # one order: its own send, as submit
            for i, p in group:
                out[i] = self._send(p)
            return
        refused: list = []

        def guard() -> None:                         # just before the action is signed: the signer's arm checks, and HALT for openings
            try:
                require_mainnet(self.ex)
                cur = armed()
                if not cur or armed_elsewhere(cur):
                    raise RuntimeError("refusing: mainnet is not armed on this machine")
                bound = _arm_token(getattr(self.ex, "_apex_expected_arm", None))
                if bound is not None and _arm_token(cur) != bound:
                    raise RuntimeError("refusing: mainnet arm record changed mid-pass")
                if not reducing and (halt_in_place() or self.close_only):
                    raise RuntimeError("halted: HALT refuses opening orders, reductions only")
            except Exception as e:
                refused.append(e)
                raise
        legs = [BatchLeg(Order(o.coin, o.side, amount, o.reduce_only, o.mid, cid), sym, amount, price, slippage)
                for _, (o, sym, cid, amount, price, slippage, _r) in group]
        self._stale()
        try:
            with localcontext():
                res = send_batch(self.ex, legs, guard, lambda body: info(body, self._post), self.address)
        except Exception as e:                       # the guard refused (nothing signed or sent), or the outcome is not known
            self._drop_if_stale_markets(e)
            for i, (o, _s, cid, *_x, recorded) in group:
                if refused and recorded:
                    inflight.record_close(SENT, cid, inflight.UNSENT, detail=f"{type(e).__name__}: {str(e)[:120]}")
                out[i] = Fill(o.coin, False, error=str(e)[:200] if refused else f"unconfirmed fill: reconcile before retry: {type(e).__name__}: {str(e)[:160]}")
            return
        for (i, p), r in zip(group, res):
            out[i] = self._settle(p, r)

    def _settle(self, p, r) -> Fill:
        """One batch leg's result, closed in SENT as submit closes its own: filled, refused, or left open for reconcile."""
        o, cid, recorded = p[0], p[2], p[6]
        if r.state == LEG_UNSENT:                    # provably never reached the book
            if r.via == "unbuilt" and r.error:
                self._drop_if_stale_markets(r.error)
            if recorded:
                inflight.record_close(SENT, cid, inflight.UNSENT, via=r.via, detail=r.error[:120])
            if r.via != "unbuilt" and not o.reduce_only:     # an opening whose action expired unanswered is priced again next pass
                return Fill(o.coin, False, error=f"{STALE_SKIP}: its batch never reached the book; priced again next pass")
            if not o.reduce_only and (halt_in_place() or self.close_only):
                return Fill(o.coin, False, error="halted: HALT refuses opening orders, reductions only")
            try:                                     # its own send, under its id, with a new open record first
                record_sent(cid, order={"coin": o.coin, "side": o.side, "qty": p[3], "pass": getattr(self, "pass_id", None)})
                p = p[:6] + (True,)
            except OSError as e:
                if not o.reduce_only:
                    return Fill(o.coin, False, error=f"{type(e).__name__}: {str(e)[:200]}")
                p = p[:6] + (False,)
            return self._send(p)
        if r.state == LEG_REFUSED:
            if recorded:
                inflight.record_close(SENT, cid, inflight.REJECT, via=r.via, detail=r.error[:120])
            if ":" in o.coin and not o.reduce_only:
                _builder_off(o.coin, RuntimeError(r.error))
            self._drop_if_stale_markets(r.error)
            return Fill(o.coin, False, error=f"venue refused: {r.error[:200]}")
        f = self._filled(o, r.filled, r.avg) if r.state == LEG_FILLED else None
        if f is not None and f.ok:
            if recorded:
                inflight.record_close(SENT, cid, inflight.FILL, via=r.via)
            return f
        return Fill(o.coin, False, error="unconfirmed fill: reconcile before retry" + (f" ({r.error[:160]})" if r.error else ""))


TRANSIENT_WORDS = inflight.TRANSIENT_WORDS
DUPLICATE_SKIP = "duplicate cloid in SENT: reconcile before retry"
# Outcomes after which an order can trade no more. inflight.REST is not one: a resting order may still fill.
_TERMINAL_OUTCOMES = frozenset({inflight.FILL, inflight.REJECT, inflight.CANCEL, inflight.UNSENT, inflight.ABSENT})


def _coin_key(coin) -> str:
    """A perp coin as SENT and the planner name it, compared without case or ccxt's perp suffix. A spot pair (HYPE/USDC) stays its own."""
    c = str(coin or "").strip()
    if c.upper().endswith("/USDC:USDC"):
        c = c[:-len("/USDC:USDC")]
    return c.upper()


# Latency audit 2026-12-01: lookup_first parsed the whole of SENT before every order (a week of lines, again for each order of a pass). The
# parse is kept per file and only the lines appended since are read: a fold over the lines in file order, so the answer is the one a whole
# read gives. The file is read whole again when it is another file (device, inode), shrank, changed its time at the same size, or no longer
# has the kept first and last _SENT_CHECK bytes before the kept end (rewritten in place). A last line with no end yet is never kept.
_SENT_CHECK = 4096
_SENT_INDEX: Dict[str, dict] = {}


def _sent_fold(text: str, ids: set, recs: dict) -> bool:
    """SENT's lines folded into ids and recs (id -> [coin, outcome]), in file order. True when a line is damaged."""
    corrupt = "�" in text                       # bytes that are not UTF-8: some line is damaged
    for ln in text.splitlines():
        if not ln.strip():
            continue
        try:
            j = json.loads(ln)
        except (ValueError, RecursionError):
            corrupt = True
            continue
        if not isinstance(j, dict):
            corrupt = True
            continue
        c, ev = str(j.get("c") or "").strip().lower(), j.get("ev")
        if ev == inflight.OPEN and (not c or not str(j.get("coin") or "").strip()):
            corrupt = True
            continue
        if c:                                        # every id, the plain {"c", "t"} lines from before 2026-11-20 too
            ids.add(c)
        if ev == inflight.OPEN:                      # sent again under the same id: open again, as inflight.read
            recs[c] = [_coin_key(j["coin"]), None]
        elif ev == inflight.CLOSE and c in recs:
            recs[c][1] = j.get("outcome")
    return corrupt


def _sent_index(path: Path) -> Tuple[set, dict, bool]:
    """(ids, records, corrupt) as one whole read of SENT gives them. Raises OSError (FileNotFoundError: no file) as that read did."""
    key = os.path.normcase(os.path.abspath(path))
    with Path(path).open("rb") as f:
        st, k = os.fstat(f.fileno()), _SENT_INDEX.get(key)
        if k is not None:
            off = k["off"]
            ok = (k["dev"], k["ino"]) == (st.st_dev, st.st_ino) and (st.st_size > off or (st.st_size == off and st.st_mtime_ns == k["mtime"]))
            if ok:
                f.seek(0)
                head = f.read(min(off, _SENT_CHECK))
                f.seek(max(0, off - _SENT_CHECK))
                ok = head == k["head"] and f.read(min(off, _SENT_CHECK)) == k["tail"]
            if not ok:
                k = None
        if k is None:
            k = {"dev": st.st_dev, "ino": st.st_ino, "off": 0, "head": b"", "tail": b"", "ids": set(), "recs": {}, "corrupt": False}
        f.seek(k["off"])
        new = f.read()
        k["mtime"] = os.fstat(f.fileno()).st_mtime_ns
    cut = new.rfind(b"\n") + 1                       # whole lines only are kept; a torn last line is read again next time
    if cut:
        bad = _sent_fold(new[:cut].decode("utf-8", errors="replace"), k["ids"], k["recs"])
        k["corrupt"] = k["corrupt"] or bad
        k["head"], k["tail"] = (k["head"] + new[:cut])[:_SENT_CHECK], (k["tail"] + new[:cut])[-_SENT_CHECK:]
        k["off"] += cut
    _SENT_INDEX[key] = k
    if cut == len(new):
        return k["ids"], k["recs"], k["corrupt"]
    ids, recs = set(k["ids"]), {c: list(r) for c, r in k["recs"].items()}
    return ids, recs, _sent_fold(new[cut:].decode("utf-8", errors="replace"), ids, recs) or k["corrupt"]


def lookup_first(coin: str, cid: str, reduce_only: bool, sent: Optional[Path] = None) -> str:
    """Lookup first, never blindly resend: why an order must not go ("" when it may), from one read of SENT itself (not sent_ids or
    inflight.read, which skip what they cannot read) and, only when needed, the reconcile.json beside it. Nothing is sent or written.
    An id already in SENT never goes again, opening or close: the venue may hold its fill. A new opening is refused while its coin has
    an order with no terminal outcome (none, or REST: still on the book) in SENT or in reconcile.json's "resolved" (reconcile never
    writes SENT): an opening that timed out is not followed by a second one under a new id (the next hour, a limit pass, a
    CYCLE_ID_SUFFIX id) until reconcile has said what became of it. A SENT that cannot be read, or with a line that does not parse (a
    torn write, NUL bytes, an open line with no id or coin), refuses every opening: a record it hid could be the coin's. A reduction is
    never held by another order's record or by a damaged file: a trip's or a FLATTEN's close under a new id always goes."""
    from .reconcile import FILE
    path = SENT if sent is None else Path(sent)
    hold = f"unresolved order on {coin}: reconcile before retry"
    try:
        ids, recs, corrupt = _sent_index(path)
    except FileNotFoundError:                        # nothing sent from this machine yet
        return ""
    except OSError as e:                             # locked by another program, not a file: an opening waits, a close goes
        return "" if reduce_only else f"{hold} (SENT unreadable: {type(e).__name__})"
    if str(cid).strip().lower() in ids:
        return DUPLICATE_SKIP
    if reduce_only:
        return ""
    if corrupt:
        return f"{hold} (SENT corrupt)"
    live = [c for c, (k, out) in recs.items() if k == _coin_key(coin) and out not in _TERMINAL_OUTCOMES]
    if not live:
        return ""
    try:
        rep = json.loads((path.parent / FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):                    # no report yet, or a torn one: nothing counts as resolved by it
        rep = {}
    done = rep.get("resolved") if isinstance(rep, dict) else None
    done = done if isinstance(done, dict) else {}
    for c in live:
        v = done.get(c)
        if not (isinstance(v, dict) and v.get("outcome") in _TERMINAL_OUTCOMES):
            return f"{hold} (in flight: {c})"
    return ""


def record_sent(cid: str, now_ms: Optional[int] = None, order: Optional[Mapping] = None) -> None:
    """Appends one id this machine is about to send to SENT. Raises if it cannot be written: an order that could not be recorded is not
    sent, as its fill would read as another loop's and HALT the book.
    order (coin, side, qty, pass): the same line is then the order's in-flight record (apex/live/inflight.py), closed after the send on
    an established outcome and asked about at the next readiness (reconcile.py) when none came. One fsync'd write per order, as before."""
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    STATE.mkdir(parents=True, exist_ok=True)
    line = ({"c": str(cid).lower(), "t": now_ms} if order is None else
            inflight.open_line(cid, order.get("coin", ""), order.get("side", 0), order.get("qty"), order.get("pass"), now_ms))
    inflight.append_lines(SENT, [line], header={"since": now_ms})      # on disk before the order goes, or a power cut can lose it after the fill


def sent_record(now_ms: Optional[int] = None) -> Tuple[set, Optional[int]]:
    """(the ids this machine sent in the last SENT_KEEP_D days, when the record began or None if there is none). Older lines are dropped
    from the file. A record that does not exist yet is begun now: fills from before it are this machine's own history, not judged."""
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    if not SENT.exists():
        STATE.mkdir(parents=True, exist_ok=True)
        write_durable(SENT, json.dumps({"since": now_ms}) + "\n", backup=False)
        return set(), now_ms
    since, keep, ids, old = None, [], set(), 0
    floor = now_ms - int(SENT_KEEP_D * 86400 * 1000)
    for ln in SENT.read_text(encoding="utf-8", errors="replace").splitlines():      # bad bytes from a torn write: that line only is lost
        try:
            j = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(j, dict):                  # valid JSON that is not a line of this record
            continue
        try:
            if "since" in j:
                since = int(j["since"]) if since is None else min(since, int(j["since"]))
            elif int(j.get("t") or 0) >= floor:
                keep.append(ln)
                ids.add(str(j.get("c")).lower())
            else:
                old += 1
        except (TypeError, ValueError):
            continue
    if since is None:
        # No start line (the file came back empty or torn after a power cut): the record starts now, so fills before now, which may be
        # this machine's own orders whose ids were lost, are not judged. Rewritten with its start at once.
        since, old = now_ms, old + 1001
    if old > 1000:                                   # rewritten now and then, not at every pass
        write_durable(SENT, "\n".join([json.dumps({"since": since})] + keep) + "\n", backup=False)
    return ids, since


def refused_by_exchange(e: BaseException) -> bool:
    """The exchange looked at the order and said no (ccxt's ExchangeError family: invalid order, insufficient margin, ...). A rate limit,
    a timeout, a dropped connection or anything raised before the exchange answered is not: until 2026-11-18 any of those turned the
    builder markets off for good. The rule lives in inflight.refused, which closes an order's in-flight record on the same test."""
    return inflight.refused(e)


def _builder_off(coin: str, e: Exception) -> None:
    """A builder market's opening order failed: no new builder market is opened until the owner removes the file. Never raises."""
    try:
        if not BUILDER_OFF.exists():
            STATE.mkdir(parents=True, exist_ok=True)
            BUILDER_OFF.write_text(f"{pd.Timestamp.now(tz='UTC').isoformat()} {coin}: {type(e).__name__}: {str(e)[:300]}\n", encoding="utf-8")
            _alert(f"APEX mainnet: the first order in {coin} failed ({type(e).__name__}). Builder markets are off until you remove state/mainnet/BUILDER_OFF; the rest of the book trades as before.")
    except Exception:
        pass


class NoSpot(hx.PaperSpot):
    """No spot leg (the default): holds nothing and trades nothing. Until 2026-11-26 it inherited PaperSpot's paper trade, so a "hedge": true
    set by hand in config.json would have shorted the real perp against paper spot (design note, invariant I6)."""

    def holding(self) -> float:
        return 0.0

    def free_cash(self) -> float:
        return 0.0

    def net_value(self, px: float) -> float:
        return 0.0

    def trade(self, side: int, qty: float, px: float, cloid: str) -> Tuple[bool, str]:
        return False, "no spot leg on this account"


class MainnetSpot:
    """The HYPE spot leg on mainnet (docs/design/mainnet_spot_leg.md), sent on the venue's own exchange object behind its signer and guards.
    Its spot is the account's spot HYPE above "outside" (the balance when the sleeve first ran, kept in HEDGE_FILE: the owner's own, never
    valued, shorted against or sold), from the venue's last account read, so equity and spot are one snapshot. hl_core_exec.cycle trades it:
    the missing spot first, the short up to the spot held, a sale only once the short allows it. Its value is in the venue's equity
    (MainnetVenue.account), so net_value is 0."""
    nets_hedge = True                                # hl_core_exec.cycle: HYPE's coin cap and gross are judged net of this spot

    def __init__(self, venue: "MainnetVenue", state: Path = BOOK):
        self.venue, self.path = venue, Path(state) / HEDGE_FILE
        self._outside: Optional[Decimal] = None
        self._floor: Optional[Decimal] = None        # after a trade, until a new read: the least the leg can hold (failure mode F5)
        venue.hedge, venue.first_open = self, hx.HEDGE_COIN

    def read_again(self) -> None:
        self._floor = None

    def _acct(self) -> dict:
        if self.venue._acct is None:
            self.venue.real_account()
        return self.venue._acct

    def holding(self) -> float:
        return float(self._holding_dec())

    def _holding_dec(self) -> Decimal:
        if self._floor is not None:                  # traded since the last read: read again, and keep the lower bound if that fails
            try:
                self.venue.real_account()
            except Exception:                        # requests and ccxt raise many types
                return self._floor
        total = _finite_dec(self._acct()["spot_hype"], "spot_hype")
        if total < 0:
            raise RuntimeError("negative spot_hype")
        if self._outside is None:
            rec = _load(self.path)
            v = rec.get("outside")
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)) or v < 0:
                rec = {"outside": float(total), "at": pd.Timestamp.now(tz="UTC").isoformat(timespec="seconds")}
                _save(self.path, rec)
            self._outside = _finite_dec(rec["outside"], "outside HYPE")
        return max(Decimal(0), total - self._outside)

    def free_cash(self) -> float:
        """USDC a buy may spend: free USDC, at most HEDGE_BUY_MAX_USD, and no more than leaves margin use at HEDGE_BUILD_MARGIN of spot USDC
        once its short is on at the account's HYPE leverage (1x when unread: the most margin, the smallest buy). Design note section 2."""
        a = self._acct()
        u = _finite_dec(a.get("spot_usdc"), "spot_usdc")
        used = _finite_dec(a.get("margin_used"), "margin_used")
        lev = _finite_dec(self.venue.leverage(hx.HEDGE_COIN), "leverage")
        if min(u, used) < 0 or lev <= 0:
            raise RuntimeError("negative spot USDC or margin used, or non-positive leverage")
        margin = Decimal(str(HEDGE_BUILD_MARGIN))
        lev = max(Decimal(1), lev)
        room = (margin * u - used) * lev / (margin * lev + 1)
        return float(max(Decimal(0), min(room, u - used, Decimal(str(HEDGE_BUY_MAX_USD)))))

    def net_value(self, px: float) -> float:
        return 0.0

    def trade(self, side: int, qty: float, px: float, cloid: str) -> Tuple[bool, str]:
        """One IOC spot order. A buy is new risk: refused under HALT, close-only or a partial read, priced from a mid read now and held to
        the price band around the decision's. A sale is a reduction: never more than the leg holds, and it goes under HALT. Lookup first: an
        id already in SENT is never sent again, and corrupt/unreadable SENT blocks buys. The order's in-flight record is on disk before it goes."""
        v, sym, recorded = self.venue, hx.SPOT_SYMBOL, False
        try:
            require_mainnet(v.ex)
            if not armed():
                return False, "not armed"
            held = self._holding_dec()
            qty_d, px_d = _finite_dec(qty, "quantity"), _finite_dec(px, "mid")
            if qty_d <= 0:
                return False, "quantity rounds to zero"
            if px_d <= 0:
                raise RuntimeError("non-positive HYPE mid")
            if side > 0:
                if halt_in_place() or v.close_only or getattr(v, "unread", None):
                    return False, "reductions only: no spot buy under HALT, close-only or a partial account read"
                v.refresh()
                fresh = v.mids().get(hx.HEDGE_COIN)
                with localcontext():
                    band = price_band_breach(px, sent_price(v.ex, sym, fresh, side)) if fresh else "stale: no new HYPE mid for the spot buy"
                if band:
                    return False, band
                px_d = _finite_dec(fresh, "fresh HYPE mid")
            with localcontext():
                amount_d = _finite_dec(v.ex.amount_to_precision(sym, qty_d if side > 0 else min(qty_d, held)), "rounded quantity")
            amount = float(amount_d)
            if amount <= 0 or (side > 0 and amount_d * px_d < Decimal(MIN_ORDER_USD)):
                return False, "below venue minimum 10" if amount > 0 else "quantity rounds to zero"
            cid = order_cloid(cloid)
            held_why = lookup_first(sym, cid, reduce_only=side < 0)
            if held_why:
                return False, (f"already sent under {cid}: reconcile before retry" if held_why == DUPLICATE_SKIP else held_why)
            self._floor = max(Decimal(0), held - amount_d) if side < 0 else held
            getattr(v, "_stale", lambda: None)()     # a venue that keeps its account reading reads again after this order
            try:
                record_sent(cid, order={"coin": sym, "side": side, "qty": amount, "pass": getattr(v, "pass_id", None)})
                recorded = True
            except OSError:                          # as MainnetVenue.submit: a buy is refused, a sale (a reduction) still goes
                if side > 0:
                    raise
            with localcontext():
                price = float(v.ex.price_to_precision(sym, float(px_d)))
                r = v.ex.create_order(sym, "market", "buy" if side > 0 else "sell", amount, price,
                                      {"clientOrderId": cid, "slippage": MAX_SLIPPAGE})
        except Exception as e:                       # ccxt raises many types; a failed spot order must not stop the cycle's checks
            drop = getattr(v, "_drop_if_stale_markets", None)
            if callable(drop):
                drop(e)
            if recorded and refused_by_exchange(e):
                inflight.record_close(SENT, cid, inflight.REJECT, detail=f"{type(e).__name__}: {str(e)[:120]}")
            elif recorded and isinstance(e, RuntimeError) and str(e).startswith("refusing"):
                inflight.record_close(SENT, cid, inflight.UNSENT, detail=f"{type(e).__name__}: {str(e)[:120]}")
            return False, f"{type(e).__name__}: {str(e)[:200]}"
        if recorded:
            inflight.record_close(SENT, cid, inflight.outcome_of(r))
        try:
            ok = all(math.isfinite(float(r.get(k))) and float(r.get(k)) > 0 for k in ("filled", "average"))
        except (TypeError, ValueError, AttributeError):
            ok = False
        return (True, "") if ok else (False, "unconfirmed fill: reconcile before retry")


class _DrySpot(hx.PaperSpot):
    """The dry run's spot leg: paper fills in the dry folder, a buy sized as MainnetSpot sizes a flat account's first one (1x leverage)."""
    nets_hedge = True

    def __init__(self, state: Path, equity: float):
        super().__init__(state, cost_bp=7.0)         # HL spot taker, base tier (GROUND_TRUTH 1.1)
        self.budget = min(HEDGE_BUY_MAX_USD, HEDGE_BUILD_MARGIN * float(equity) / (HEDGE_BUILD_MARGIN + 1.0))

    def free_cash(self) -> float:
        return self.budget


def spot_on() -> bool:
    """oms_switches.MAINNET_SPOT_HEDGE, which the owner adds to that file (absent: off)."""
    from . import oms_switches as sw
    return getattr(sw, "MAINNET_SPOT_HEDGE", False) is True


def spot_leg(venue, mode: Optional[str], state: Path = BOOK):
    """The pass's spot leg: MainnetSpot with the switch on and a unified account (design note section 1), NoSpot otherwise, as before."""
    return MainnetSpot(venue, state) if spot_on() and mode == UNIFIED else NoSpot(state)


def _would_trip_pre(acct: Optional[dict], cfg: dict, cap: float, now: pd.Timestamp) -> bool:
    """True when account equity already breaches drawdown/day limits against prior risk.json (in-memory only, never writes)."""
    if not isinstance(acct, dict) or not RISK.exists():
        return False
    raw_eq = acct.get("equity")
    try:
        eq = float("nan") if isinstance(raw_eq, bool) else float(raw_eq)
    except (TypeError, ValueError, OverflowError):
        return False
    if not math.isfinite(eq):
        return False
    try:
        st = json.loads(RISK.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    if not isinstance(st, dict) or not st:
        return False
    day, dd, dl = str(now.date()), float(cfg["max_dd"]), float(cfg["max_day"])
    if hx.check_halt(min(eq, cap), dict(st), day, max_dd=dd, max_day=dl, at=now):
        return True
    real_st = st.get("real")
    return bool(isinstance(real_st, dict) and real_st and hx.check_halt(eq, dict(real_st), day, max_dd=dd, max_day=dl, at=now))


def one_pass(env: Mapping[str, str] = os.environ, limits_only: bool = False, post: Callable = INFO_POST, exchange=None,
             reuse_exchange: bool = False, *, close_only: bool = False) -> dict:
    """One pass of the armed loop. "full" in the result is True when the book's full pass ran (not the limits alone): main() counts the
    hour's full pass done only then. reuse_exchange: the loop's passes share one exchange object (shared_exchange); main() alone sets it.
    HALT: no opening order is sent; the limits are still checked every pass and a trip's or a FLATTEN's closing orders still go (review,
    2026-11-18: under HALT nothing ran, so a 10 % fall went unflattened). FLATTEN goes before HALT. Under HALT alone the stops on the
    exchange are left as they rest; under HALT with a FLATTEN or a trip they are cancelled before the book is closed and synced after it
    (reduce-only stops and cancels can only take risk off). With flatten_keeps_stops on (audit E03) they rest while the book is closed
    and the sync after it cancels those of the positions closed."""
    from . import stack_exec as se
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    t_start = time.monotonic()
    flush_outbox()                                   # every pass, armed or not: a notice the phone has not taken yet is tried again
    cfg = config()
    a = armed()
    if not a:
        _tell_once("unsigned_armed", "1" if arm_signature_required(cfg) and ARMED.exists() else "", "APEX mainnet: state/mainnet/ARMED is there but arm() did not write it "
                   "(it carries no valid signature), so it does not count and nothing trades. Something other than the app wrote it: find out what. "
                   "Disarm and arm again in the app to arm for real.")
        _stops_left_unarmed()
        return {"status": "off", "reason": "mainnet is not armed"}
    cfg_cap = float(cfg["cap_usd"])
    raw_armed_cap = a.get("cap_usd")
    cap_mismatch_reason: Optional[str] = None
    if raw_armed_cap is not None:
        try:
            armed_cap_f = float(raw_armed_cap)
        except (TypeError, ValueError):
            armed_cap_f = float("nan")
        if isinstance(raw_armed_cap, bool) or not math.isfinite(armed_cap_f) or not (MIN_EQUITY_USD <= armed_cap_f <= HARD_CAP_USD):
            cap_mismatch_reason = "armed record has invalid cap_usd"
            effective_cap = min(cfg_cap, DEFAULT_CAP_USD)
        elif abs(cfg_cap - armed_cap_f) > 1e-6:
            cap_mismatch_reason = f"config cap (${cfg_cap:,.0f}) does not match armed cap (${armed_cap_f:,.0f})"
            effective_cap = min(cfg_cap, armed_cap_f)
        else:
            effective_cap = min(cfg_cap, armed_cap_f)
    else:
        if cfg_cap > DEFAULT_CAP_USD + 1e-6:
            cap_mismatch_reason = f"legacy ARMED record missing cap_usd while config cap is ${cfg_cap:,.0f}"
        effective_cap = min(cfg_cap, DEFAULT_CAP_USD)
    hp = host_problem(env)
    if hp:                                           # a name another machine may share: ARMED, the order ids and the stops would read as both machines'
        _tell_once("host", hp, f"APEX MAINNET IS NOT RUNNING: {hp}. If positions are open nothing is watching them: check app.hyperliquid.xyz.")
        return {"status": "off", "reason": hp}
    away = armed_elsewhere(a, env=env)
    if away:                                         # before anything is read or built: this machine's loop has no business with that account
        _told_away(away, env)                        # the loop ends on "off": without this the owner heard nothing (review, 2026-11-18)
        return {"status": "off", "reason": f"state/mainnet/ARMED was made on {away!r} and this machine is {host_id(env)!r}, so this loop does not run: two armed "
                                           "loops on one account would each trade the whole book. Disarm in the app, check that no other loop runs, and arm again on this machine"}
    # R-016 (audit 2026-12-05): a fault before the kill path must not stop FLATTEN or the limits. A write that fails (a full disk) or a
    # report helper that raises makes the pass DEGRADED: it still closes on a FLATTEN or a trip, and it opens nothing (close-only).
    degraded: List[str] = []
    try:
        r = readiness(now, post, cfg)
    except Exception as e:                           # only the account read is needed to act on a FLATTEN or a trip
        degraded.append(f"readiness raised {type(e).__name__}: {str(e)[:120]}")
        r = _readiness_fallback(cfg, post)
    if r.get("save_error"):
        degraded.append(f"readiness.json not written ({r['save_error']})")
    unsaved = hx.unsaved_trip(RISK)                  # review of #633: a trip this process acted on that book/risk.json does not hold yet
    if unsaved:
        degraded.append(f"limit trip not saved to book/risk.json ({unsaved[:80]})")
    # First check whether ARMED changed while readiness() ran — a superseded pass must never disarm or touch a newer arm's stops.
    cur_a_after_rd = armed()
    if not cur_a_after_rd or _arm_token(cur_a_after_rd) != _arm_token(a):
        return {"status": "held", "reason": "arm record changed during pass; re-reading on next pass"}

    tripped_pre = risk_tripped()
    would_trip_pre = tripped_pre != RISK_UNREADABLE and _would_trip_pre(r.get("account"), cfg, effective_cap, now)
    closing_pre = FLATTEN.exists() or (bool(tripped_pre) and tripped_pre != RISK_UNREADABLE) or would_trip_pre

    def _disarm_with_stops(why_short: str, why_label: str, *, preserve_stops: bool = False) -> dict:
        cur_before = armed()
        if not cur_before or _arm_token(cur_before) != _arm_token(a):
            return {"status": "held", "reason": "arm record changed before disarm; leaving newer arm intact"}
        acct = r.get("account")
        held = sorted(acct.get("positions") or {}) if isinstance(acct, dict) else None       # None: the account was not read
        keep_stops = held != []                      # R-017: whatever the switches say (preserve_stops and closing_pre are kept by it)
        if keep_stops:
            # Audit E04 (2026-11-21): with positions open, or none known, the reduce-only stops are all that is left protecting them once
            # the loop disarms, so they stay. Only an account read as flat has its stops cancelled first, as before.
            left = _stops_left(xs.status(STATE))
            if left:
                left += (f" They are left in place because positions are open: {', '.join(held)[:120]}." if held
                         else " They are left in place because the account could not be read.")
        else:
            left = _stops_before_disarm(env, cfg, now, exchange, expected_arm=a)   # bound to a: never cancels or edits a newer arm's stops
        flat_note = " FLATTEN was pending and could not run before disarming: check positions on app.hyperliquid.xyz." if FLATTEN.exists() else ""
        if not disarm(why_short, expected_arm=a):
            return {"status": "held", "reason": "arm record changed before disarm; leaving newer arm intact"}
        if keep_stops and left:
            try:
                with se.state_lock(wait_s=10.0, path=CONFIG.parent / ".cfg.lock"):
                    if armed() is None:
                        xs.remember(STATE, told="disarmed")  # only while still disarmed under lock, never mutating a newer arm's bookkeeping
            except Exception:
                pass  # never let stop-bookkeeping lock contention suppress the disarm alert below
        _alert(f"APEX MAINNET DISARMED: {why_label}. Nothing manages the real account now: open it and check its positions.{flat_note}{left}")
        return {"status": "disarmed", "reason": why_label}

    # If cap_usd drifted from ARMED["cap_usd"] and no FLATTEN is pending, disarm fail-closed before constructing MainnetVenue.
    # If FLATTEN IS pending, never block risk reduction: execute the reduce-only FLATTEN close first, then disarm below.
    if cap_mismatch_reason and not FLATTEN.exists():
        return _disarm_with_stops(cap_mismatch_reason, cap_mismatch_reason)
    blocking = [i for i in r["items"] if not i["ok"] and i["key"] not in ("halt", "flat_start", "dry_run", "within_cap", "host", "foreign_stops", "open_orders", "clock")]      # host: checked above
    blocking = [i for i in blocking if i["key"] != "exch_stops" and (i["key"] != "testnet" or require_testnet_gate(env))]
    hard = [i for i in blocking if not is_soft(i)]
    hard_close_reason: Optional[str] = None
    hard_close_short: Optional[str] = None
    policy_close = False                             # W62 I-4 review: every hard failure is an owner policy line, not a broken identity
    keep_armed = False
    if hard:
        why_short = "readiness failed: " + "; ".join(i["key"] for i in hard)
        why_label = "readiness failed: " + "; ".join(i["label"] for i in hard)
        policy = policy_keys((r.get("account") or {}).get("mode"))
        # R-170: while the book is being closed (FLATTEN or a trip) the launcher is not an identity line: the key is already in this
        # process's environment and the signer is close-only here, so a deleted or unfilled run.ps1 never drops the closes.
        identity = ("address", "agent", "agent_approved", "mode", "armed") + (() if closing_pre else ("launcher",))
        identity_bad = any(i["key"] in identity and i["key"] not in policy for i in hard)
        policy_close = all(i["key"] in policy for i in hard)
        acct_h = r.get("account")
        # R-017 (audit 2026-12-05): any other failure that is not a broken identity (the owner set every share to 0, the funds, the
        # limits line) with positions open, or none known, never disarms either: close-only, stops kept, a FLATTEN or a trip still closes.
        # Once the account reads flat the next pass disarms as before.
        keep_armed = policy_close or (not identity_bad and (not isinstance(acct_h, dict) or bool(acct_h.get("positions"))))
        # A policy failure (separation, or a plain standard/disabled mode without the owner's override) never disarms on its own: the
        # loop stays armed close-only, nothing new opens, the protective stops stay, and a FLATTEN or a limit trip still runs. Disarming
        # here dropped a pending FLATTEN and, with flatten_keeps_stops off, cancelled the stops of an open position. arm() still refuses.
        if not keep_armed and (not closing_pre or identity_bad):
            return _disarm_with_stops(why_short, why_label, preserve_stops=any(i["key"] in ("funds",) + POLICY_KEYS for i in hard))
        hard_close_reason, hard_close_short = why_label, why_short
    if r.get("fallback") and not closing_pre:        # only the identity lines ran (they passed, or a broken one disarmed above): nothing to
        _tell_once("readiness_failed", degraded[0][:60], f"APEX MAINNET IS HOLDING: the readiness check failed ({degraded[0][:160]}). Nothing "
                   "new opens; a FLATTEN or a limit trip still closes. Check the loop's log.")      # close, so nothing is done
        return {"status": "held", "reason": f"{degraded[0]}; nothing opens, a FLATTEN or a limit trip still closes", "degraded": degraded}
    _tell_once("readiness_failed", "", "")
    _tell_once("policy_close_only", hard_close_short if policy_close else "",
               f"APEX MAINNET CLOSE-ONLY: {hard_close_reason}. The loop stays armed: nothing new opens, the protective stops stay, and a "
               "FLATTEN or a limit trip still closes. Fix it (forbidden_addresses or allow_non_unified_mode in state/mainnet/config.json, "
               "or the account's mode on app.hyperliquid.xyz); arming again is refused while it is red.")
    _tell_once("held_close_only", hard_close_short if keep_armed and not policy_close else "",
               f"APEX MAINNET CLOSE-ONLY: {hard_close_reason}, with positions open. The loop stays armed: nothing new opens, the protective "
               "stops stay, and a FLATTEN or a limit trip still closes. FLATTEN in the app to close them; once the account is flat the loop disarms.")
    close_only_reason = cap_mismatch_reason or hard_close_reason
    close_only_short = cap_mismatch_reason or hard_close_short
    openings_held = close_only or bool(close_only_reason)
    soft = [i for i in blocking if is_soft(i)]
    hold = _hold(now, soft)
    fs = next((i for i in r["items"] if i.get("key") == "foreign_stops" and not i.get("ok") and not i.get("soft")), None)
    _tell_once("foreign_stops", str(fs["detail"]) if fs else "", f"APEX mainnet: {fs['detail']}." if fs else "")    # they block arming, not the armed loop
    if any(i["key"] == "account" for i in soft):     # the exchange did not answer: nothing can be read or sent; try again next pass
        return {"status": "held", "reason": "the mainnet account could not be read; trying again in a few minutes"}
    from . import oms_switches as sw
    unread = list((r.get("account") or {}).get("unread") or [])     # oms_switches.PARTIAL_ACCOUNT_READ; always [] with it off
    if sw.PARTIAL_ACCOUNT_READ:
        _tell_once("partial_read", ",".join(unread), f"APEX mainnet: Hyperliquid did not answer part of the account read ({', '.join(unread)}). "
                   "The pass ran on the main account: the limits and a FLATTEN act, nothing new opens until it reads in full."
                   + (" Positions on the builder dex (xyz) could not be seen: a FLATTEN or a trip closes them at the next pass that reads "
                      "them, and the stops resting on the exchange are left as they are meanwhile. Check app.hyperliquid.xyz."
                      if "builder_dex" in unread else ""))
    if key_guard_on():                               # audit V03: money above the cap is reachable by the API key; told once, nothing else changes
        wc = next((i for i in r["items"] if i.get("key") == "within_cap"), None)
        _tell_once("over_cap", "over" if wc is not None and not wc["ok"] else "",
                   f"APEX mainnet: the account holds more than the cap ({wc['detail'] if wc else ''}). The API wallet's key can trade all of it, "
                   "not just the cap: move the excess to a wallet the key cannot reach." if wc is not None else "")
    # Re-verify that ARMED (and cap_usd unless running close-only FLATTEN) was not superseded while readiness ran.
    cur_a, cur_cfg = armed(), config()
    if not cur_a or _arm_token(cur_a) != _arm_token(a):
        return {"status": "held", "reason": "arm record changed during pass; re-reading on next pass"}
    if not openings_held and abs(float(cur_cfg["cap_usd"]) - effective_cap) > 1e-6:
        return {"status": "held", "reason": "capital cap changed during pass; re-reading on next pass"}
    addr, key = env.get("HL_MAINNET_ADDRESS", "").strip(), env.get("HL_MAINNET_AGENT_KEY", "").strip()
    if not key or addr.lower() != cfg["address"].lower():
        return {"status": "off", "reason": "the launcher did not set HL_MAINNET_ADDRESS (matching the app) and HL_MAINNET_AGENT_KEY"}
    if exchange is None:
        bad = key_refusal(key, cfg)                  # before the key reaches ccxt: only the approved API wallet, never the account's own key
        if bad:
            del key
            _tell_once("key", bad, f"APEX MAINNET IS HOLDING: {bad}. Nothing is sent until the launcher holds the right key; positions are not watched meanwhile.")
            return {"status": "held", "reason": bad}
        why = ccxt_refusal()                         # an untested ccxt could sign around the wrapper: hold, and say so once
        _tell_once("ccxt", why or "", f"APEX MAINNET IS HOLDING: the installed ccxt is not one the signer was tested with ({why}). Nothing is "
                   "sent and positions are not watched until it is reinstalled (APEX Install Packages.bat): check app.hyperliquid.xyz.")
        if why:
            del key
            return {"status": "held", "reason": f"untested ccxt: {why}"}
    ex = exchange if exchange is not None else (shared_exchange(addr, key)[0] if reuse_exchange else make_exchange(addr, key))
    try:
        setattr(ex, "_apex_expected_arm", a)
        if openings_held or exchange is None:  # set at every pass: a kept object never carries an earlier pass's flag
            setattr(ex, "_apex_close_only", openings_held)
    except (AttributeError, TypeError):
        pass
    del key
    _tell_once("key", "", "")
    venue = MainnetVenue(ex, addr, effective_cap, post, builder_markets((r.get("account") or {}).get("mode"), cfg))
    if openings_held:
        venue.close_only = True
    try:
        venue.pass_id = now.isoformat(timespec="seconds")  # in each order's in-flight record (inflight.py); a record only
    except AttributeError:
        pass
    BOOK.mkdir(parents=True, exist_ok=True)
    foreign, foreign_ok = _foreign_fills_checked(venue, now)     # another machine's orders on this account: HALT before this pass sends anything
    tripped = risk_tripped()
    if tripped == RISK_UNREADABLE:
        held = _risk_unreadable(venue, cfg, now, (r.get("account") or {}).get("mode"))     # the first pass holds and looks again; the second HALTs and restores the limits
        if held is not None:
            return held
        tripped = risk_tripped()
        if tripped == RISK_UNREADABLE:               # not restored (R-016: a full disk, FLATTEN pending): it closes, nothing opens
            degraded.append("book/risk.json unreadable and not restored")
    else:
        if RISK_CHECK.exists():
            try:
                RISK_CHECK.unlink()
            except OSError:
                pass
        if not _load(TOLD).get("risk_unreadable", "").startswith("restored"):
            _tell_once("risk_unreadable", "", "")
    halted, flat = halt_in_place(), FLATTEN.exists()
    # #665 review: the fleet's GLOBAL_HALT now holds this loop too; say so once, so the owner knows why Stage 2 stopped opening
    _tell_once("global_halt", "1" if _flag_present(GLOBAL_HALT) else "", "APEX mainnet: the fleet's GLOBAL_HALT (phone / fleet kill) is in "
               "place, so the funded loop opens nothing; FLATTEN, the limits and stops still act. Delete state/paper/GLOBAL_HALT on this host to lift it.")
    closing = flat or (bool(tripped) and tripped != RISK_UNREADABLE)
    if close_only_reason and not keep_armed and not (flat if cap_mismatch_reason and not hard_close_reason else (closing or would_trip_pre)):
        return _disarm_with_stops(close_only_short, close_only_reason)
    t_open = time.monotonic()
    cancel_first = closing and not (switch_on("flatten_keeps_stops", cfg) or bool(hard_close_reason)) and "builder_dex" not in unread
    # With flatten_keeps_stops on (audit E03, 2026-11-21) they are not cancelled first. Reduce-only, they cannot add to what the closes
    # take off, and the sync after the run (it runs whenever the book is being closed) cancels the stop of every position the pass closed
    # and keeps the rest protected. Cancelled first, a pass cut off after the cancels (the network, a crash) left neither closes nor stops.
    # R-016: they come off only once the book's lock is held, right before the closes (a pass that cannot take the lock cancels nothing).
    foreign_fail_hold = sw.FOREIGN_WATERMARK and not foreign_ok
    foreign_reduce = (sw.FOREIGN_HALT_REDUCE and halted and not flat and not closing and not hold
                      and not foreign_fail_hold and _is_foreign_halt(foreign))
    lo = openings_held or ((limits_only or hold or halted or foreign_fail_hold) and not flat)      # FLATTEN/trip still runs via hx.watch
    transfer_delta = 0.0
    spot = None
    try:
        with se.state_lock(wait_s=LOCK_WAIT_S, path=LOCK, degrade_token=True) as token_ok:     # the mainnet book's own lock: a testnet pass never holds this pass up
            _tell_once("locked", "", "")
            if token_ok is False:                    # the OS lock is held (two loops still never both trade); only its diagnostic token is missing
                degraded.append("state/mainnet/.lock token not written (disk full)")
            if degraded:                             # R-016: a pass that cannot record what it does opens nothing; it still closes
                venue.close_only, lo = True, True
                try:                                 # and the signer refuses opening orders too (the backstop under the venue)
                    setattr(ex, "_apex_close_only", True)
                except (AttributeError, TypeError):
                    pass
            if cancel_first:                         # the stops come off first, under HALT too
                _exch_stops(venue, cfg, now, flatten=True)
            mode = (r.get("account") or {}).get("mode")
            transfer_delta = _adjust_risk_for_transfers(venue, cfg, now, mode=mode)
            spot = spot_leg(venue, mode)      # NoSpot unless the owner's switch is on (design note)
            if foreign_reduce:
                out = se.run(state=BOOK, now=now, limits_only=False, force=True, only_reduce_target=True,
                             built=(venue, spot), **run_kwargs(cfg), **sleeve_kwargs(cfg, spot))
            else:
                out = se.run(state=BOOK, now=now, limits_only=lo, built=(venue, spot), **run_kwargs(cfg), **sleeve_kwargs(cfg, spot))
    except se.Locked as e:                           # main() takes the lock over at start-up, so this is another process in this folder
        _tell_once("locked", "held", f"APEX MAINNET: the pass could not take state/mainnet/.lock ({str(e)[:120]}): no limit check runs while it "
                   "is held. Check that no second mainnet process runs, then restart the loop (it takes the lock over at start-up).")
        raise
    except Exception as e:                           # whatever stopped the pass, possibly after orders went: the owner hears (through the outbox)
        _tell_once("pass_failed", type(e).__name__, f"APEX MAINNET: a pass failed ({type(e).__name__}) and the loop tries again in {WATCH_MIN} "
                   "minutes; it may have stopped after some orders went: check the account on app.hyperliquid.xyz.")
        raise
    t_run = time.monotonic()
    hu = str(getattr(venue, "hype_unpriced", "") or "")          # W62 A-15: told once per state (kept mid / leg at 0), cleared once priced
    _tell_once("hype_unpriced", ("zero" if "counts 0" in hu else "kept") if hu else "",
               f"APEX MAINNET CLOSE-ONLY THIS PASS: {hu}. Nothing new opens and the spot buy is refused; reductions, a FLATTEN and the "
               "limits still act. It trades again at the first pass with a fresh HYPE price.")
    if hu and isinstance(out, dict):
        out["hype_unpriced"] = hu
    # last, on what the account holds after the pass. {"on": False} by default: nothing read or sent. Under HALT what rests stays as it
    # is, unless the book is being closed (FLATTEN or a trip): then the sync cancels the stops of the positions closed.
    stops = _exch_stops(venue, cfg, now) if not halted or closing else {"on": xs.switched_on(cfg), "held": "HALT in place: the stops on the exchange are left as they rest"}
    if reuse_exchange and isinstance(out, dict):
        # Belt-and-suspenders: drop cached shared_exchange if any order or stop in the pass hit a market-metadata refusal
        # so the very next pass reloads fresh market tables (protecting FLATTEN closes from up to EX_MAX_AGE_H stale tables).
        fill_errs = [entry.get("error") for entry in (out.get("fills") or []) if isinstance(entry, dict) and not entry.get("ok")]
        stop_errs = (
            [stops.get("error"), *((stops.get("failed") or {}).values() if isinstance(stops.get("failed"), Mapping) else ())]
            if isinstance(stops, dict) else []
        )
        if any(_is_market_metadata_refusal(err) for err in (*fill_errs, *stop_errs, out.get("error"))):
            drop_exchange()
    if close_only_reason:
        # Pending FLATTEN / drawdown close ran close-only first so risk reduction was never blocked.
        # Keep close-only retries active while FLATTEN/trip is still active and positions remain open (e.g., flatten_incomplete)
        # or any venue sub-dex (e.g. builder_dex under PARTIAL_ACCOUNT_READ) was unread so flatness is not proven.
        try:
            rem_pos = venue.account()[1]
            rem_unread = set(unread) | set(getattr(venue, "unread", None) or [])
            if rem_unread:
                rem_pos = None
            elif isinstance(spot, MainnetSpot) and spot.holding() > 0:
                rem_pos = {**(rem_pos or {}), hx.SPOT_SYMBOL: spot.holding()}
        except Exception:
            rem_pos = None
        tripped_end = risk_tripped()
        active_close = FLATTEN.exists() or (bool(hard_close_reason) and bool(tripped_end) and tripped_end != RISK_UNREADABLE)
        still_closing = active_close and (
            (isinstance(out, dict) and out.get("status") == "flatten_incomplete")
            or bool(rem_pos)
            or rem_pos is None
        )
        if still_closing:
            _tell_once(
                "cap_mismatch_flatten" if cap_mismatch_reason else "hard_readiness_flatten",
                close_only_reason,
                f"APEX MAINNET: {close_only_reason}, but close-only flatten has not closed every position yet. Staying armed in close-only mode (zero openings allowed) to retry closes until flat.",
            )
            if isinstance(out, dict):
                out["close_only_retry"] = close_only_reason
        elif (policy_close or (keep_armed and (rem_pos is None or bool(rem_pos)))) and not cap_mismatch_reason:     # R-017: flat, it disarms
            if isinstance(out, dict):                # stays armed close-only with its stops until the owner fixes the policy line
                out["close_only_policy"] = close_only_reason
        else:
            cur_end = armed()
            if cur_end and _arm_token(cur_end) == _arm_token(a):
                held_end = rem_pos is None or bool(rem_pos)
                keep_end = switch_on("flatten_keeps_stops", cfg) or (bool(hard_close_reason) and held_end)
                rem_left = _stops_left(xs.status(STATE)) if keep_end else _stops_before_disarm(env, cfg, now, exchange, expected_arm=a)
                if disarm(close_only_short, expected_arm=a):
                    if rem_left and keep_end:
                        try:
                            with se.state_lock(wait_s=10.0, path=CONFIG.parent / ".cfg.lock"):
                                if armed() is None:
                                    xs.remember(STATE, told="disarmed")
                        except Exception:
                            pass  # never let stop-bookkeeping lock contention suppress the disarm alert below
                    did_flat = isinstance(out, dict) and out.get("status") == "flattened"
                    prefix = "APEX MAINNET DISARMED after FLATTEN pass" if did_flat else f"APEX MAINNET DISARMED ({'cap mismatch; ' if cap_mismatch_reason else ''}no openings allowed)"
                    _alert(f"{prefix}: {close_only_reason}.{rem_left}")
                    if isinstance(out, dict):
                        out["disarmed_after_flatten"] = close_only_reason
    if isinstance(out, dict):                        # how long the pass took, for the record: before the venue was ready, and the run itself
        out["full"] = not lo
        out["timing"] = {"ready_s": round(t_open - t_start, 1), "run_s": round(t_run - t_open, 1), "orders": len(out.get("orders") or [])}
        out["exch_stops"] = stops
        if stops.get("on") or stops.get("ran"):
            out["timing"]["stops_s"] = round(time.monotonic() - t_run, 1)
        if foreign_reduce:
            out["only_reduce"] = True
        if foreign_fail_hold:
            out["foreign_check_failed"] = True
        if transfer_delta != 0.0:
            out["transfer_adjust_usd"] = round(transfer_delta, 2)
        if degraded:
            out["degraded"] = degraded
        if halted:
            out["halt"] = ("HALT in place" if _flag_present(HALT) else "the fleet's GLOBAL_HALT in place (the phone kill)") + ": limits checked, reductions only" + (f"; another machine's orders on the account: {', '.join(foreign)[:120]}" if foreign else "")
    if hold and isinstance(out, dict):
        out = {**out, "held": "; ".join(i["label"] + (": " + str(i.get("detail")) if i.get("detail") else "") for i in soft)}
    _tell_once("degraded", "close-only" if degraded else "", f"APEX MAINNET CLOSE-ONLY: {'; '.join(degraded)[:240]}. A FLATTEN and the limits "
               "still close; nothing new opens until it clears. Free disk space on this machine.")
    if isinstance(out, dict):
        _tell_owner(out)
        try:                                         # last: the pass and its limit check completed
            _save(ALIVE, {"ran": pd.Timestamp.now(tz="UTC").tz_localize(None).isoformat(timespec="seconds"), "status": out.get("status"), "full": out.get("full"),
                          "started": now.isoformat(timespec="seconds"), "halt": halted})      # the HALT this pass read: app/kill_status.py's proof it acted
        except OSError as e:
            print(f"sign of life not written: {type(e).__name__}", flush=True)
    return out


RISK_CHECK = STATE / "risk_check.json"           # passes in a row that found book/risk.json unreadable: HALT from the second (review of lane E1)


def _readiness_fallback(cfg: dict, post: Callable = INFO_POST) -> dict:
    """R-016: readiness() raised. The account read as readiness reads it, and the identity lines readiness builds from it (address,
    agent, separation, mode, agent_approved), with the same rules: enough for one_pass to act on a FLATTEN or a trip, and to disarm with
    no order sent when the identity is broken (review of #633: the API wallet no longer approved by the account must never sign the
    closes). A check that itself raises is FAILED (hard). one_pass holds unless the book is being closed; a closing pass is close-only."""
    items: List[dict] = []

    def check(key: str, label: str, fn: Callable[[], Tuple[bool, str, bool]]) -> None:
        try:
            ok, detail, soft = fn()
        except Exception as e:                       # the check could not be made: it is failed, never passed
            ok, detail, soft = False, f"check raised {type(e).__name__}: {str(e)[:100]}", False
        items.append(_item(key, ok, label, detail, soft=soft))

    check("address", "Account address entered", lambda: (bool(cfg["address"]), cfg["address"] or "enter the mainnet account's address in the app", False))
    check("agent", "API wallet (agent) address entered",
          lambda: (bool(cfg["agent_address"]) and cfg["agent_address"].lower() != cfg["address"].lower(), cfg["agent_address"] or "not entered", False))
    check("separation", "Account kept apart from Intafaced's builder-fee address", lambda: (*separation(cfg)[:2], False))
    acct = None
    try:
        acct = account_read(cfg["address"], post)
        items.append(_item("account", True, "Mainnet account readable", f"equity ${acct['equity']:,.2f}, {len(acct['positions'])} positions"))
    except Exception as e:                           # requests and JSON raise many types: no answer, the pass holds (soft)
        acct = None
        items.append(_item("account", False, "Mainnet account readable", f"{type(e).__name__}: {str(e)[:120]}", soft=True))
    if acct is not None:
        check("mode", "Account mode supported", lambda: (mode_ok(acct["mode"], cfg), f"mode {acct['mode']!r}", False))

        def approved() -> Tuple[bool, str, bool]:    # as readiness: an empty list holds (soft); a list naming other wallets disarms
            agents = acct["agents"]
            ok = bool(cfg["agent_address"]) and cfg["agent_address"].lower() in agents
            return ok, ("it can trade and can never withdraw" if ok else "approve the API wallet on app.hyperliquid.xyz"), not agents
        check("agent_approved", "API wallet approved on the account", approved)
        check("agent_scope", "No other API wallet or unlisted sub-account on the account", lambda: agent_scope(cfg, acct))
    return {"items": items, "account": acct, "fallback": True}


def _risk_unreadable(venue, cfg: dict, now: pd.Timestamp, mode: Optional[str] = None) -> Optional[dict]:
    """book/risk.json does not read. The first pass that finds it holds (nothing is run or sent) and the next one looks again: a file
    held for a moment by a scanner is not a damaged one. From the second pass: HALT (nothing new opens), the damaged file kept aside
    (risk.json.damaged-*), and the limits restored, from its .bak (the last state written, with any trip in it) or, with none, from a
    fresh state whose peak and day start are the equity now, so the 10 % and 3 % limits run again. Nothing is closed for the damage
    itself; the owner is told FLATTEN is there. None once restored (the pass goes on); a result to return while holding."""
    n = int(_load(RISK_CHECK).get("passes") or 0) + 1
    try:
        _save(RISK_CHECK, {"passes": n, "last": now.isoformat(timespec="seconds")})
    except OSError:                                  # R-016: not counted (a full disk). A FLATTEN goes on (the book reads as tripped, so it
        if FLATTEN.exists():                         # closes); otherwise hold, as on a first pass: nothing is sent
            return None
        return {"status": "held", "reason": "state/mainnet/book/risk.json could not be read and the check could not be recorded; nothing is sent"}
    if n < 2:
        return {"status": "held", "reason": "state/mainnet/book/risk.json could not be read; it is looked at again at the next pass before anything is decided"}
    STATE.mkdir(parents=True, exist_ok=True)
    if not HALT.exists():
        HALT.write_text(f"{now.isoformat()}Z {RISK_UNREADABLE}: nothing new opens until the owner lifts HALT\n", encoding="utf-8")
    try:
        bak = json.loads(RISK.with_name(RISK.name + ".bak").read_text(encoding="utf-8"))
        bak = bak if isinstance(bak, dict) else None
    except (OSError, ValueError):
        bak = None
    if bak is None:
        if getattr(venue, "hedge", None) is None:
            spot_leg(venue, mode, RISK.parent)       # the spot leg's HYPE belongs in the rebuilt peak: attach it before valuing the account
        eq_cap, _ = venue.account()
        eq_real = venue.limit_equity()
        hedge = getattr(venue, "hedge", None)
        leg_zero = (hedge is not None and hedge.holding() > 0 and callable(getattr(venue, "_hype_price", None))
                    and venue._hype_price()[0] is None)
        if leg_zero and not FLATTEN.exists():
            # W62 A-15: a peak started now would leave the HYPE leg out (no HYPE price), so the limits would run from a figure too low.
            # Nothing is rebuilt until a price exists; HALT (above) keeps it close-only meanwhile and the stops rest as they are. A FLATTEN
            # is never held up for it: with one pending the state is rebuilt below and everything closes.
            _tell_once("risk_rebuild_hype", "waiting", "APEX MAINNET HALTED: state/mainnet/book/risk.json was damaged with no backup, and "
                       "it is not rebuilt while HYPE is held with no HYPE price (the peak would leave the spot leg out). HALT is in place, "
                       "so nothing new opens and the stops rest; it is rebuilt at the first pass with a HYPE price. FLATTEN still closes.")
            return {"status": "held", "reason": "risk.json is not rebuilt from nothing while the HYPE spot leg has no price; HALT keeps it close-only"}
    _tell_once("risk_rebuild_hype", "", "")
    kept = hx.set_aside_if_damaged(RISK)
    if bak is not None:
        state, how = bak, "its last saved state (risk.json.bak)" + (f", which holds a trip: {bak['tripped']}" if bak.get("tripped") else "")
    else:
        day = str(now.date())
        state = {"peak": eq_cap, "day": day, "day_start": eq_cap, "real": {"peak": eq_real, "day": day, "day_start": eq_real},
                 "restored": f"{now.isoformat(timespec='seconds')} from nothing: risk.json was damaged with no backup"}
        how = f"a fresh start: peak and day start are the equity now (${eq_real:,.2f} on the account)"
    _save(RISK, state)
    try:
        RISK_CHECK.unlink()
    except OSError:
        pass
    _tell_once("risk_unreadable", f"restored {now.isoformat(timespec='seconds')}",
               f"APEX MAINNET HALTED: state/mainnet/book/risk.json was damaged (kept as {kept.name if kept else 'risk.json.damaged-*'}). HALT is in "
               f"place, so nothing new opens. The 10 % and 3 % limits run again from {how}. Nothing was closed for this: FLATTEN in the app "
               "closes everything if you want that. Check the account on app.hyperliquid.xyz, then lift HALT.")
    return None


def _tell_once(key: str, value: str, msg: str) -> None:
    """msg to the owner when told.json's key changes to a new non-empty value; an empty value clears it. Never raises."""
    try:
        told = _load(TOLD)
        if told.get(key, "") == value:
            return
        if value and _alert(msg) is False:
            return                                   # not even queued: not recorded as told, so the next pass tries again
        told[key] = value
        _save(TOLD, told)
    except Exception:                                # telling the owner must not fail the pass
        pass


def _armed_ms() -> Optional[int]:
    """The ARMED file's own time in ms, or None when it carries none that reads as a time."""
    try:
        t = pd.Timestamp(str((armed() or {}).get("at") or ""))
        return int((t.tz_convert("UTC") if t.tzinfo else t.tz_localize("UTC")).timestamp() * 1000)
    except (ValueError, TypeError):
        return None


def key_guard_on() -> bool:
    return KEY_GUARD.exists()


def manual_fresh() -> bool:
    """state/mainnet/MANUAL exists and was written in the last MANUAL_H hours (its file time)."""
    try:
        return (time.time() - MANUAL.stat().st_mtime) < MANUAL_H * 3600
    except OSError:
        return False


def _day_start_ms(day_str, fallback_now: pd.Timestamp) -> int:
    try:
        if day_str:
            t = pd.Timestamp(str(day_str))
            t = t.tz_convert("UTC") if t.tzinfo else t.tz_localize("UTC")
            return int(t.normalize().timestamp() * 1000)
    except (ValueError, TypeError):
        pass
    t = fallback_now.tz_convert("UTC") if fallback_now.tzinfo else fallback_now.tz_localize("UTC")
    return int(t.normalize().timestamp() * 1000)


def _real_equity_now(venue) -> Optional[float]:
    for attr in ("limit_equity", "real_account"):
        fn = getattr(venue, attr, None)
        if not callable(fn):
            continue
        try:
            res = fn()
            v = float(res[0] if attr == "real_account" else res)
        except Exception:
            continue
        if math.isfinite(v) and v >= 0.0:
            return v
    return None


def _adjust_risk_for_transfers(venue, cfg: dict, now: pd.Timestamp, *, mode: Optional[str] = None) -> float:
    """Audit E09 (oms_switches.TRANSFER_ADJUST): adjust peak and day_start in risk.json (both capped and real sub-record)
    for external deposits/withdrawals via apex.risk_guardrails so withdrawals never cause false drawdown flattens and
    deposits never mask real trading losses. Sticky tripped (including .bak) is never cleared. Never raises."""
    from . import oms_switches as sw
    if not sw.TRANSFER_ADJUST:
        return 0.0
    now_ms = int(now.tz_localize("UTC").timestamp() * 1000) if now.tzinfo is None else int(now.timestamp() * 1000)
    if not RISK.exists():
        # First pass is about to seed risk.json from current equity: start transfer watermark at now_ms so prior transfers aren't double-counted.
        try:
            if not TRANSFER_WATERMARK.exists():
                _save(TRANSFER_WATERMARK, {"last_ms": now_ms, "at": now.isoformat(timespec="seconds")})
        except Exception:
            pass
        return 0.0
    trip = risk_tripped()
    if trip == RISK_UNREADABLE:
        return 0.0
    fn = getattr(venue, "non_funding_ledger", None)
    if not callable(fn):
        return 0.0
    try:
        from ..risk_guardrails import _finite, _iso_utc_ms, _shift_baseline, _transfer_window_deltas, adjust_risk_for_transfers
        wm = _load(TRANSFER_WATERMARK)
        last_ms = int(wm.get("last_ms") or 0)
        if last_ms <= 0:
            arm_t = _armed_ms()
            last_ms = min(arm_t, now_ms) if arm_t else now_ms
        transfers = fn(last_ms)
        st = _load(RISK)
        if not isinstance(st, dict) or not st or st.get("tripped") == RISK_UNREADABLE:
            return 0.0
        addr = getattr(venue, "address", None) or cfg.get("address")
        addr_l = addr.lower() if addr else None
        unified = mode == UNIFIED
        transfer_args = {"last_transfer_ms": last_ms, "account_address": addr, "unified": unified}
        cap = float(cfg.get("cap_usd") or 0.0)
        eq_after = _real_equity_now(venue) if cap > 0.0 else None
        eq_before_ref = None
        if cap > 0.0 and eq_after is None and isinstance(st.get("real"), dict):
            for k in ("last", "day_start", "peak"):
                v = _finite(st["real"].get(k))
                if v is not None and v >= 0.0:
                    eq_before_ref = v
                    break
        new_st = dict(st)
        net_all, net_today, net_since_last, newest_ms, hashes, applied = _transfer_window_deltas(
            new_st.get("transfer_hashes") or [],
            transfers,
            last_transfer_ms=last_ms,
            day_start_ms=_day_start_ms(new_st.get("day"), now),
            last_at_ms=_iso_utc_ms(new_st.get("last_at")) if "last" in new_st else None,
            address=addr_l,
            unified=unified,
        )
        if cap > 0.0 and (eq_after is not None or eq_before_ref is not None):
            def _cap_d(raw_d: float) -> float:
                if raw_d == 0.0:
                    return 0.0
                if eq_after is not None:
                    return min(eq_after, cap) - min(max(0.0, eq_after - raw_d), cap)
                return min(max(0.0, eq_before_ref + raw_d), cap) - min(eq_before_ref, cap)
            d_all, d_today, d_last = _cap_d(net_all), _cap_d(net_today), _cap_d(net_since_last)
        else:
            d_all, d_today, d_last = net_all, net_today, net_since_last
        cap_lim = cap if cap > 0.0 else None
        _shift_baseline(new_st, "peak", d_all, cap=cap_lim)
        _shift_baseline(new_st, "day_start", d_today, drop_extra="day", cap=cap_lim)
        _shift_baseline(new_st, "last", d_last, drop_extra="last_at", cap=cap_lim)
        new_st["transfer_hashes"] = hashes
        delta_cap = d_all
        delta_real = 0.0
        real_applied = False
        if isinstance(st.get("real"), dict):
            old_r_hashes = set(st["real"].get("transfer_hashes") or [])
            new_real, delta_real, newest_real_ms = adjust_risk_for_transfers(
                st["real"], transfers, day_start_ms=_day_start_ms(st["real"].get("day"), now), **transfer_args
            )
            new_st["real"] = new_real
            newest_ms = max(newest_ms, newest_real_ms)
            real_applied = bool(set(new_real.get("transfer_hashes") or []) - old_r_hashes)
        if trip and not new_st.get("tripped"):
            new_st["tripped"] = trip
        if newest_ms > last_ms or applied or real_applied:
            _save(RISK, new_st)
        _save(TRANSFER_WATERMARK, {"last_ms": int(newest_ms), "at": now.isoformat(timespec="seconds")})
        return float(delta_real if isinstance(st.get("real"), dict) else delta_cap)
    except Exception:
        return 0.0


def _clock_skew_s() -> float:
    """OMS L3: measured PC vs Hyperliquid clock skew in seconds from state/fund/health.json (0.0 when missing/unreadable)."""
    try:
        v = float((_load(CLOCK_HEALTH).get("clock") or {}).get("skew_s") or 0.0)
        return v if math.isfinite(v) else 0.0
    except (TypeError, ValueError, AttributeError):
        return 0.0


def _fetch_fills_paged(fn: Callable[[int], list], since_ms: int, max_pages: int = 5, page_size: int = 2000) -> Optional[List[dict]]:
    """Read fills from since_ms, paging past Hyperliquid's 2,000-row page cap. Returns None if unreadable or incomplete."""
    out: List[dict] = []
    start = int(since_ms)
    for _ in range(max_pages):
        rows = fn(start)
        if not isinstance(rows, list):
            return None
        out.extend(r for r in rows if isinstance(r, Mapping))
        if len(rows) < page_size:
            seen_k, uniq = set(), []
            for r in out:
                k = (r.get("coin"), r.get("tid"), r.get("time"), r.get("cloid"))
                if k not in seen_k:
                    seen_k.add(k)
                    uniq.append(r)
            return uniq
        times = []
        for r in rows:
            try:
                times.append(int(r.get("time")))
            except (TypeError, ValueError):
                pass
        if not times or max(times) < start:
            return None
        start = max(times)
    return None


def _is_foreign_halt(foreign: List[str]) -> bool:
    """True when HALT was triggered by foreign fills (this pass or an earlier pass)."""
    if foreign:
        return True
    if not HALT.exists():
        return False
    try:
        return "did not send" in HALT.read_text(encoding="utf-8", errors="replace").lower()
    except OSError:
        return False


def _foreign_fills(venue, now: pd.Timestamp) -> List[str]:
    """Fills on the account under a client id this machine did not send: another loop is trading this account. Read for the last
    FILLS_LOOKBACK_H hours (or from durable last_ok_ms when oms_switches.FOREIGN_WATERMARK is on, audit E17 + L3), and only from the
    ARMED file's own time and the start of this machine's record of what it sent (SENT). Composes with KEY_GUARD / MANUAL (audit V03)."""
    return _foreign_fills_checked(venue, now)[0]


def _foreign_fills_checked(venue, now: pd.Timestamp) -> Tuple[List[str], bool]:
    """(new foreign fill ids, read_ok). With oms_switches.FOREIGN_WATERMARK on (audit E17 + L3), delegates fill auditing to
    apex.risk_guardrails.foreign_fills_watermark, persists last_ok_ms in FOREIGN_CHECK across >6 h outages, applies PC clock skew,
    pages past 2,000 fills, and returns read_ok=False so one_pass fails closed (limits-only, no new openings) when fills are unreadable."""
    from . import oms_switches as sw
    fn = getattr(venue, "recent_fills", None)
    if not callable(fn):
        return [], True
    if not sw.FOREIGN_WATERMARK:
        try:
            now_ms = int(now.tz_localize("UTC").timestamp() * 1000) if now.tzinfo is None else int(now.timestamp() * 1000)
            ours, began = sent_record(now_ms)
            cutoff = max(x for x in (now_ms - int(FILLS_LOOKBACK_H * 3600 * 1000), _armed_ms(), began) if x is not None)
            fills = fn(cutoff)
            mine_legacy = {str((r or {}).get("cloid") or "").lower() for r in (xs.status(STATE).get("resting") or {}).values() if isinstance(r, dict)}
            mine_legacy.discard("")
            remembered = set(_load(LEGACY_SEEN).get("cloids") or [])
            if not mine_legacy <= remembered:
                remembered |= mine_legacy
                _save(LEGACY_SEEN, {"cloids": sorted(remembered)[-500:]})
            mine_legacy |= remembered
            seen = _load(FOREIGN)
            known = set(seen.get("cloids") or [])
            guard = key_guard_on() and not manual_fresh()

            def ident(f) -> str:
                c = str(f.get("cloid") or "").lower()
                return c or "no-id:" + str(f.get("tid") or f.get("hash") or f.get("oid") or f.get("time"))

            def theirs(f) -> bool:
                c = str(f.get("cloid") or "").lower() if isinstance(f, dict) else ""
                if not c and not (guard and isinstance(f, dict) and not f.get("liquidation")):
                    return False                         # no id: placed by hand (or a liquidation)
                try:
                    if int(f.get("time")) < cutoff:
                        return False
                except (TypeError, ValueError):
                    pass                                 # no time: judged, as the safe side
                if c and (c in ours or (xs.is_own_stop(c) and not xs.is_legacy_stop(c)) or (xs.is_legacy_stop(c) and c in mine_legacy)):
                    return False
                return True
            new = sorted({ident(f) for f in fills if theirs(f)} - known)
            _foreign_check_ok(True)
            if not new:
                return [], True
            _record_foreign_halt(new, known, now)
            return new, True
        except Exception as e:                           # a read that failed finds nothing this pass; the next pass reads again
            _foreign_check_ok(False, e)
            return [], False

    # E17 + L3 + V03 watermark path (behind oms_switches.FOREIGN_WATERMARK)
    try:
        from ..risk_guardrails import foreign_fills_watermark
        now_ms = int(now.tz_localize("UTC").timestamp() * 1000) if now.tzinfo is None else int(now.timestamp() * 1000)
        ours, began = sent_record(now_ms)
        armed_ms = _armed_ms() or 0
        sent_start_ms = int(began or 0)
        skew_s = _clock_skew_s()
        skew_ms = max(0, int(max(0.0, skew_s) * 1000.0))
        last_ok_ms = int(_load(FOREIGN_CHECK).get("last_ok_ms") or 0)
        lookback_ms = max(0, now_ms - int(FILLS_LOOKBACK_H * 3600 * 1000))
        eff_last_ms = min(lookback_ms, max(1, last_ok_ms - int(sw.FOREIGN_WATERMARK_SLACK_MS))) if last_ok_ms > 0 else lookback_ms
        anchor_ms = max(armed_ms, sent_start_ms)
        fetch_since = max(max(0, eff_last_ms - skew_ms), max(0, anchor_ms - skew_ms))

        read_err: Optional[BaseException] = None
        try:
            fills_raw = _fetch_fills_paged(fn, fetch_since)
        except Exception as e:
            fills_raw, read_err = None, e

        mine_legacy = {str((r or {}).get("cloid") or "").lower() for r in (xs.status(STATE).get("resting") or {}).values() if isinstance(r, dict)}
        mine_legacy.discard("")
        remembered = set(_load(LEGACY_SEEN).get("cloids") or [])
        if not mine_legacy <= remembered:
            remembered |= mine_legacy
            _save(LEGACY_SEEN, {"cloids": sorted(remembered)[-500:]})
        mine_legacy |= remembered
        seen = _load(FOREIGN)
        known = set(seen.get("cloids") or [])
        guard = key_guard_on() and not manual_fresh()

        def is_own(cid: str) -> bool:
            c = cid.lower()
            return c in ours or (xs.is_own_stop(c) and not xs.is_legacy_stop(c)) or (xs.is_legacy_stop(c) and c in mine_legacy)

        # V03: liquidations carry no cloid and are not foreign; exclude them before passing to watermark guard.
        check_fills = (None if fills_raw is None else
                       [f for f in fills_raw if not (not str(f.get("cloid") or "").strip() and f.get("liquidation"))])
        found, new_clean_ms, status = foreign_fills_watermark(
            check_fills,
            last_clean_ms=eff_last_ms,
            armed_ms=anchor_ms,
            sent_start_ms=sent_start_ms,
            clock_skew_s=skew_s,
            is_own=is_own,
            flag_missing_cloid=guard,
        )
        if found is None:
            _foreign_check_ok(False, read_err or RuntimeError(status), preserve_watermark=True)
            return [], False

        bare_ids: Dict[Tuple[str, int], List[str]] = {}
        for f in check_fills or []:
            if not str(f.get("cloid") or "").strip():
                try:
                    t_f = int(float(f.get("time") or 0))
                except (TypeError, ValueError):
                    t_f = 0
                bare_ids.setdefault((str(f.get("coin") or ""), t_f), []).append(
                    "no-id:" + str(f.get("tid") or f.get("hash") or f.get("oid") or f.get("time"))
                )
        idents: List[str] = []
        for entry in found:
            cid = str(entry.get("cloid") or "").lower()
            if cid:
                idents.append(cid)
            else:
                q = bare_ids.get((str(entry.get("coin") or ""), int(entry.get("time") or 0)))
                idents.append(q.pop(0) if q else "no-id:" + str(entry.get("time")))
        new = sorted(set(idents) - known)
        if not new:
            next_ok_ms = max(last_ok_ms, int(new_clean_ms), now_ms)
            _foreign_check_ok(True, last_ok_ms=next_ok_ms)
            return [], True
        _foreign_check_ok(True, preserve_watermark=True)
        _record_foreign_halt(new, known, now)
        return new, True
    except Exception as e:
        _foreign_check_ok(False, e, preserve_watermark=True)
        return [], False


def _record_foreign_halt(new: List[str], known: set, now: pd.Timestamp) -> None:
    """Persist HALT + FOREIGN and alert owner for newly detected foreign fills."""
    STATE.mkdir(parents=True, exist_ok=True)
    if not HALT.exists():
        HALT.write_text(f"{now.isoformat()}Z orders this machine did not send on this account ({len(new)} fills: another loop's ids, or none)\n", encoding="utf-8")
    _save(FOREIGN, {"cloids": sorted(known | set(new))[-500:], "last": now.isoformat(), "host": host_id()})
    bare = sum(1 for c in new if c.startswith("no-id:"))
    if bare:
        _alert(f"APEX MAINNET HALTED: {bare} fill(s) on the account carry no client id while the loop is armed: an order placed by hand, or by "
               "someone holding the API wallet's key. HALT is in place here (limits still run, nothing new opens). If it was not you, revoke "
               "the API wallet on app.hyperliquid.xyz now. To trade by hand without this, create state/mainnet/MANUAL first (it counts for 24 h).")
    if len(new) > bare:
        _alert(f"APEX MAINNET HALTED: {len(new) - bare} fill(s) on the account carry client ids this machine ({host_id()!r}) did not send: ANOTHER machine "
               "or an older copy of the loop may be trading this account. HALT is in place here (limits still run, nothing new opens). Stop the "
               "other loop, check the account, then lift HALT.")


def _foreign_check_ok(ok: bool, e: Optional[BaseException] = None, last_ok_ms: Optional[int] = None, preserve_watermark: bool = False) -> None:
    """Counts the passes in a row whose foreign-fill check could not run; from FOREIGN_FAIL_TELL on, the owner is told once (it was
    silent: detection was off and nobody knew). Cleared when it runs again. Preserves or advances last_ok_ms when E17 watermark is on. Never raises."""
    try:
        prev = _load(FOREIGN_CHECK)
        n = 0 if ok else int(prev.get("fails") or 0) + 1
        kept_ms = last_ok_ms if last_ok_ms is not None else (prev.get("last_ok_ms") if preserve_watermark else None)
        if ok and not FOREIGN_CHECK.exists() and kept_ms is None:
            _tell_once("foreign_check", "", "")
            return
        payload = {"fails": n, **({"error": type(e).__name__} if e is not None else {})}
        if kept_ms is not None:
            payload["last_ok_ms"] = int(kept_ms)
        _save(FOREIGN_CHECK, payload)
        _tell_once("foreign_check", "failing" if n >= FOREIGN_FAIL_TELL else "",
                   f"APEX mainnet: for {n} passes in a row the check for another machine's orders on the account could not run "
                   f"({type(e).__name__ if e is not None else 'error'}), so a second loop trading this account would not be seen. The limits run as before; "
                   "check the account on app.hyperliquid.xyz.")
    except Exception:
        pass


def full_pass_minute(host: Optional[str] = None) -> int:
    """Audit E10 (oms_switches.STAGGER_FULL_PASS): the UTC minute this host's hourly full pass becomes due. Off: LOOP_MINUTE (25).
    On: deterministic per-host offset in [LOOP_MINUTE, LOOP_MINUTE + STAGGER_WINDOW_MIN) capped below close_timing.WAIT_UNTIL_MIN."""
    from . import oms_switches as sw
    if not sw.STAGGER_FULL_PASS:
        return LOOP_MINUTE
    span = max(1, int(sw.STAGGER_WINDOW_MIN))
    return min(49, LOOP_MINUTE + (int(xs.host_tag(host), 16) % span))


def full_due(now: pd.Timestamp) -> bool:
    """The hour's full pass is due: at or after full_pass_minute() (UTC) and none yet this hour. Until 2026-11-18 only the look at exactly :25
    ran it (or a first start), so a pass that ran late past :29 skipped the hour's trading."""
    now = now.tz_convert("UTC") if now.tzinfo else now
    from ..fund import close_timing                # audit Y06, owner's switch only: not while the day's rebuild runs (to HH:50 at most)
    return now.minute >= full_pass_minute() and _load(FULL_PASS).get("hour") != now.strftime("%Y-%m-%dT%H") and not close_timing.targets_pending(now)


def mark_full(now: pd.Timestamp) -> None:
    now = now.tz_convert("UTC") if now.tzinfo else now
    _save(FULL_PASS, {"hour": now.strftime("%Y-%m-%dT%H"), "at": now.isoformat()})


TOLD = STATE / "told.json"


def _tell_owner(out: dict) -> None:
    """The owner hears of a tripped limit, failed orders, a flatten that left positions open, a pass that stopped part way or held on a
    fault (status "error", or a "fault" in the result), and a reduction not filled for EXIT_DUE_ALERT hourly passes: once for each new state of affairs, again only after it has cleared (review, 2026-11-18: on mainnet
    none of these reached the owner). Never raises."""
    from . import stack_exec as se
    from ..desk.execution import is_venue_skip, Fill
    try:
        told = _load(TOLD)
        last = _load(BOOK / "last_run.json")
        bad = [f for f in out.get("fills") or [] if isinstance(f, dict) and not f.get("ok")
               and not is_venue_skip(Fill(str(f.get("coin")), False, error=str(f.get("error") or "")))]
        now_ = {
            "trip": (lambda t: "" if t == RISK_UNREADABLE else t)(risk_tripped()),     # unreadable: one_pass's own notice (HALT, not a flatten)
            "failed": ",".join(sorted({str(f.get("coin")) for f in bad})) or (str(out["failed"]) if out.get("failed") else ""),
            "flatten": ",".join(out.get("flatten_left") or []) if out.get("status") == "flatten_incomplete" else "",
            "exits": ",".join(c for c, n in sorted(se.exits_due_counts(last).items()) if n >= se.EXIT_DUE_ALERT),
            # openings held back at the margin ceiling: once per episode (it stays set while any is held back, cleared by a pass with none)
            "margin": (("held" if any(str(f.get("error") or "").startswith(MARGIN_SKIP) for f in out.get("fills") or [] if isinstance(f, dict)) else "")
                       if out.get("full") else told.get("margin", "")),          # a limits pass opens nothing: the episode stands until a full pass
            # a pass that stopped part way (status "error") or held on a fault in building its targets (the engine's fault=)
            "error": str(out.get("fault") or ("; ".join(str(n) for n in (out.get("notes") or [])[-1:]) or out.get("reason") or "error"
                                              if out.get("status") == "error" else ""))[:200],
            # the liquidation watch: legs within LIQ_WARN of the exchange's liquidation price, by name (alert only; nothing is traded on it)
            "liq": ", ".join(c.split(" ")[0] for c in (_load(LIQ_FILE).get("near") or [])),
            # the spot leg (design note): a short past its spot, or one leg filled and the other not by HEDGE_GAP_ALERT of equity or more
            "hedge": ("naked" if (out.get("hedge") or {}).get("state") == "naked" else
                      "gap" if out.get("hedge") and abs(out.get("hedge_gap") or 0.0) >= hx.HEDGE_GAP_ALERT else ""),
        }
        msgs = {
            "trip": lambda v: f"APEX MAINNET: a limit tripped ({v}). The loop is flattening the book and holds it flat until you reset state/mainnet/book/risk.json.",
            "failed": lambda v: f"APEX mainnet: {out.get('failed') or len(bad)} failed order(s) in the last pass ({v}). Open the account and check its positions.",
            "liq": lambda v: (f"APEX mainnet: {', '.join(_load(LIQ_FILE).get('near') or [v])} from liquidation (the exchange's own price). Nothing is "
                              f"cut on this alone: the loop's stops and limits run as before. Check the account's margin."),
            "flatten": lambda v: f"APEX MAINNET: the flatten left {v} still open. The loop tries again every pass; close it on app.hyperliquid.xyz if it stays.",
            "exits": lambda v: f"APEX mainnet: a reduction of {v} has not filled in full for {se.EXIT_DUE_ALERT}+ hourly passes; it is retried every hour, reductions only.",
            "margin": lambda v: (f"APEX mainnet: {sum(1 for f in out.get('fills') or [] if isinstance(f, dict) and str(f.get('error') or '').startswith(MARGIN_SKIP))} "
                                 f"opening order(s) were held back: the account's real margin use would pass {MARGIN_MAX:.0%}. The book is smaller than planned; "
                                 "each full pass tries again. Nothing to do unless it lasts."),
            "error": lambda v: f"APEX MAINNET: the last pass did not complete ({v}); it may have stopped after some orders went: check the account. It is tried again at the next pass.",
            "hedge": lambda v: ("APEX MAINNET: the HYPE hedge short is larger than its spot (a naked short). The next pass cuts it to the spot; check the account."
                                if v == "naked" else "APEX mainnet: the HYPE spot and its short differ by 1% of equity or more (one leg filled, the other not "
                                "yet). The next full pass evens them; the spot is never left short. Nothing to do unless it lasts."),
        }
        changed = False
        for k, v in now_.items():
            if v and told.get(k) != v and _alert(msgs[k](v)) is False:
                continue                             # not even queued: not recorded as told, so the next pass tries again
            if told.get(k) != v:
                told[k], changed = v, True
        if changed:
            STATE.mkdir(parents=True, exist_ok=True)
            _save(TOLD, told)
    except Exception:                                # telling the owner must not fail the pass
        pass


def _stops_guard(ex, expected_arm: Optional[dict] = None) -> Callable[[], None]:
    bound = _arm_token(expected_arm) or _arm_token(getattr(ex, "_apex_expected_arm", None))

    def guard() -> None:                             # mainnet and armed (and still the same arm record), before each stop or cancel. Not HALT:
        require_mainnet(ex)                          # a stop is reduce-only and a cancel opens nothing, and under HALT with a FLATTEN or a trip they must still come off
        cur = armed()
        if not cur:
            raise RuntimeError("not armed")
        if armed_elsewhere(cur):
            raise RuntimeError("armed elsewhere")
        if bound is not None and _arm_token(cur) != bound:
            raise RuntimeError("arm record changed mid-pass")
    return guard


def _stops_left(st: dict) -> str:
    n = len(st.get("resting") or {})
    return (f" {n} protective stop order{'s' if n != 1 else ''} of this loop may still rest on Hyperliquid ({', '.join(sorted(st['resting']))[:120]}): "
            "reduce-only, they can only close a position. Cancel them on app.hyperliquid.xyz if you no longer want them.") if n else ""


def _exch_stops(venue, cfg: dict, now: pd.Timestamp, flatten: bool = False) -> dict:
    """The stops resting on the exchange, brought into line with what the account holds (exch_stops.sync), or all cancelled before a
    flatten. With exch_stops off and none recorded as resting this returns at once: nothing is read and nothing is sent. Never raises:
    a fault in the backstop must not fail the pass, whose own stops have already run. The owner is told when a stop could not be
    placed or cancelled, once for each new state of affairs."""
    on = xs.switched_on(cfg)
    try:
        if not on and not xs.status(STATE).get("resting"):
            return {"on": False}
        if flatten:                                  # falls through to the report below, so the owner hears of a stop left resting before the book is closed, not after (2026-11-18)
            out = xs.cancel_all(venue, guard=_stops_guard(venue.ex), state=STATE, now=now, why="flatten")
        else:
            eq, pos, _ = venue.real_account()        # after the pass's orders, not before
            if "builder_dex" in (getattr(venue, "unread", None) or []):      # oms_switches.PARTIAL_ACCOUNT_READ: what is unseen keeps its stops
                return {"on": on, "held": "the builder dex could not be read: the stops on the exchange are left as they rest"}
            book = min(eq, float(getattr(venue, "cap", eq) or eq))      # stops by weight (off unless set) size each leg's loss on the pilot's book
            out = xs.sync(venue, pos, venue.mids(), cfg, guard=_stops_guard(venue.ex), state=STATE, now=now, equity=book)
    except Exception as e:                           # the account read and ccxt raise many types
        out = {"on": on, "error": f"{type(e).__name__}: {str(e)[:200]}", "failed": {}}
    told = "; ".join(filter(None, [str(out.get("error") or ""), ", ".join(sorted(out.get("failed") or {}))]))
    if told != (xs.status(STATE).get("told") or ""):
        if told:
            _alert(f"APEX mainnet: a protective stop on the exchange could not be placed or cancelled ({told[:200]}). The loop's own limits run as before; "
                   "see state/mainnet/exch_stops.json.")
        try:
            xs.remember(STATE, told=told)
        except OSError:                              # a note of what the owner was told: a full disk must not fail the pass (R-016)
            pass
    return out


def _stops_before_disarm(env: Mapping[str, str], cfg: dict, now: pd.Timestamp, exchange=None, expected_arm: Optional[dict] = None) -> str:
    """The loop is about to disarm itself: cancel its stops while it still can. What to tell the owner about any that may be left.
    With exch_stops off and none recorded this builds nothing and returns "". When expected_arm is given, cancellation and
    bookkeeping are strictly bound to that arm record so a superseded pass never cancels or edits a newer arm's stops. Never raises."""
    try:
        if expected_arm is not None:
            cur0 = armed()
            if not cur0 or _arm_token(cur0) != _arm_token(expected_arm):
                return ""
        if not xs.switched_on(cfg) and not xs.status(STATE).get("resting"):
            return ""
        from types import SimpleNamespace
        addr, key = env.get("HL_MAINNET_ADDRESS", "").strip(), env.get("HL_MAINNET_AGENT_KEY", "").strip()
        if exchange is None and (not key or addr.lower() != cfg["address"].lower() or key_refusal(key, cfg)):
            return _stops_left(xs.status(STATE))
        ex = exchange if exchange is not None else make_exchange(addr, key)
        if expected_arm is not None:
            try:
                setattr(ex, "_apex_expected_arm", expected_arm)
            except (AttributeError, TypeError):
                pass
        del key
        res = xs.cancel_all(
            SimpleNamespace(ex=ex),
            guard=_stops_guard(ex, expected_arm=expected_arm),
            state=None if expected_arm is not None else STATE,
            now=now,
            why="disarm",
        )
        if expected_arm is not None:
            from . import stack_exec as se
            with se.state_lock(wait_s=10.0, path=CONFIG.parent / ".cfg.lock"):
                cur1 = armed()
                if not cur1 or _arm_token(cur1) != _arm_token(expected_arm):
                    return ""
                if res.get("error") and not res.get("resting"):
                    res = {**res, "resting": xs.status(STATE).get("resting") or {}}
                xs._record(STATE, res)
        return _stops_left(res)
    except Exception:                                # nothing here may stop the disarm
        if expected_arm is not None:
            cur2 = armed()
            if not cur2 or _arm_token(cur2) != _arm_token(expected_arm):
                return ""
        return _stops_left(xs.status(STATE)) or " Its protective stops on Hyperliquid could not be checked: look at the open orders on app.hyperliquid.xyz."


def _stops_left_unarmed() -> None:
    """Disarmed from outside the loop (the app, a new cap): the key is only here and the signer sends nothing once disarmed, so stops
    that rest stay resting. The owner is told once. Never raises."""
    try:
        st = xs.status(STATE)
        if st.get("resting") and st.get("told") != "disarmed":
            _alert("APEX mainnet is disarmed." + _stops_left(st))
            xs.remember(STATE, told="disarmed")
    except Exception:                                # a note to the owner: it must not turn "off" into a failed pass
        pass


AWAY_TOLD = STATE / "away_told.json"


def _told_away(away: str, env: Mapping[str, str] = os.environ) -> None:
    """ARMED names another machine, so the loop here will not run. If this is the machine that was trading (its name changed, or
    APEX_HOST_ID did), real positions are open with no limit check running and the signer refuses a flatten too. The owner is told
    once for each ARMED, not at every start of the launcher. Never raises."""
    try:
        key = {"at": str((armed() or {}).get("at")), "host": away, "here": host_id(env)}
        if _load(AWAY_TOLD) == key:
            return
        _alert(f"APEX MAINNET IS NOT RUNNING HERE: it was armed on {away!r} and this machine is {key['here']!r}. If no other machine is trading the "
               "account, NOTHING is watching its positions and no limit will close them: open app.hyperliquid.xyz and check. To trade from this "
               "machine: disarm in the app, then arm again here.")
        _save(AWAY_TOLD, key)
    except Exception as e:                           # telling the owner must not turn "off" into a crash
        print(f"could not record the armed-elsewhere notice: {type(e).__name__}", flush=True)


def _alert(msg: str, nid: Optional[str] = None) -> bool:
    """To the owner's phone and screen, through the durable outbox: queued first, then sent at once if it can be. True once it is queued
    (or, when the outbox cannot be written, delivered straight away); False when it is neither, so a caller keeping a told-record does not
    record it. Never raises: an alert that cannot be sent must not stop a pass."""
    try:
        queued = notice(msg, nid)
    except Exception:
        queued = False
    if queued:
        try:
            flush_outbox()
        except Exception:
            pass
        return True
    try:                                             # the disk refused the outbox: one direct try, the phone or nothing
        from ..hl_status import popup
        popup(msg, strict=True)
        return True
    except Exception:
        return False


# ------------------------------------------------------------------------------------------------ the outbox
class _OutboxLock:
    """An operating-system lock on OUTBOX_LOCK for the short read-change-write of the outbox (the loop, the hourly tick and the app may
    all touch it). Waits up to wait_s; without it the change goes ahead, as a lost notice is worse than a doubled one."""

    def __init__(self, wait_s: float = 10.0):
        self.wait_s, self.fd = wait_s, None

    def __enter__(self):
        from ..compact import _try_lock
        try:
            STATE.mkdir(parents=True, exist_ok=True)
            fd = os.open(OUTBOX_LOCK, os.O_RDWR | os.O_CREAT, 0o644)
        except OSError:
            return self
        end = time.monotonic() + self.wait_s
        while True:
            try:
                _try_lock(fd)
                self.fd = fd
                return self
            except OSError:
                if time.monotonic() >= end:
                    os.close(fd)
                    return self
                time.sleep(0.05)

    def __exit__(self, *a):
        if self.fd is not None:
            from ..compact import _unlock
            try:
                _unlock(self.fd)
            except OSError:
                pass
            os.close(self.fd)
            self.fd = None
        return False


def outbox_rows() -> List[dict]:
    """The outbox's notices. Bad bytes and lines that are not objects are skipped, never fatal."""
    try:
        raw = OUTBOX.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for ln in raw.splitlines():
        try:
            j = json.loads(ln)
        except ValueError:
            continue
        if isinstance(j, dict) and j.get("id") and j.get("text"):
            out.append(j)
    return out


def _outbox_write(rows: List[dict]) -> None:
    write_durable(OUTBOX, "".join(json.dumps(r, default=str) + "\n" for r in rows), backup=False)


def notice(msg: str, nid: Optional[str] = None, now: Optional[pd.Timestamp] = None) -> bool:
    """Queues one notice in OUTBOX, durably, unless one with the same id is still waiting. True when it is queued (or already was).
    Raises OSError when the outbox cannot be written."""
    nid = str(nid or hashlib.sha256(msg.encode("utf-8")).hexdigest()[:16])
    now = now if now is not None else pd.Timestamp.now(tz="UTC")
    with _OutboxLock():
        rows = outbox_rows()
        if any(r.get("id") == nid and not r.get("sent") and not r.get("gave_up") for r in rows):
            return True
        rows.append({"id": nid, "text": msg, "at": now.isoformat(timespec="seconds"), "tries": 0, "next": now.isoformat(timespec="seconds")})
        _outbox_write(rows)
    return True


def _backoff_min(tries: int) -> float:
    """Minutes before the next try after `tries` failed ones: 1, 2, 4, ... up to OUTBOX_BACKOFF_MAX_MIN."""
    return min(2.0 ** max(tries - 1, 0), OUTBOX_BACKOFF_MAX_MIN)


def flush_outbox(now: Optional[pd.Timestamp] = None, send: Optional[Callable] = None) -> dict:
    """Sends the waiting notices that are due, oldest first, at most OUTBOX_PER_FLUSH, stopping at the first one the phone did not take
    (the rest would fail the same way). send(text, screen) -> None, raising when the phone did not take it; default hl_status.popup
    strict (the screen alone does not count when a phone topic is set), the screen shown only on a notice's first try.
    {"sent": n, "waiting": n, "failed": n}. Never raises."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC")
    if now.tzinfo is None:
        now = now.tz_localize("UTC")
    stats = {"sent": 0, "waiting": 0, "failed": 0}
    try:
        if not OUTBOX.exists():
            return stats
        if send is None:
            from ..hl_status import popup

            def send(text, screen):
                popup(text, screen=screen, strict=True)
        due = []
        for r in outbox_rows():
            if r.get("sent") or r.get("gave_up"):
                continue
            nxt = pd.Timestamp(str(r.get("next") or r.get("at") or now.isoformat()))
            nxt = nxt.tz_localize("UTC") if nxt.tzinfo is None else nxt
            if nxt <= now:
                due.append(r)
        results: Dict[str, dict] = {}
        for r in due[:OUTBOX_PER_FLUSH]:
            try:
                text = str(r["text"])
                if int(r.get("tries") or 0) > 0:     # late: the owner sees when it was written (review of lane E1)
                    try:
                        text = f"(from {pd.Timestamp(str(r.get('at'))):%H:%M} UTC) " + text
                    except (ValueError, TypeError):
                        pass
                send(text, not r.get("shown"))
                results[r["id"]] = {"sent": now.isoformat(timespec="seconds")}
            except Exception as e:
                tries = int(r.get("tries") or 0) + 1
                ch = getattr(e, "channels", None) or {}
                upd = {"tries": tries, "error": type(e).__name__, "next": (now + pd.Timedelta(minutes=_backoff_min(tries))).isoformat(timespec="seconds")}
                if ch.get("screen") == "sent" or r.get("shown"):
                    upd["shown"] = True
                if tries >= OUTBOX_MAX_TRIES:
                    upd["gave_up"] = now.isoformat(timespec="seconds")
                results[r["id"]] = upd
                break
        floor = now - pd.Timedelta(days=OUTBOX_KEEP_D)
        with _OutboxLock():
            rows, keep = outbox_rows(), []
            for r in rows:
                if r.get("id") in results and not r.get("sent"):
                    r = {**r, **results[r["id"]]}
                done = r.get("sent") or r.get("gave_up")
                if done:
                    try:
                        t = pd.Timestamp(str(done))
                        if (t.tz_localize("UTC") if t.tzinfo is None else t) < floor:
                            continue
                    except (ValueError, TypeError):
                        pass
                keep.append(r)
            if results or len(keep) != len(rows):
                _outbox_write(keep)
        stats["sent"] = sum(1 for v in results.values() if v.get("sent"))
        stats["failed"] = sum(1 for v in results.values() if not v.get("sent"))
        stats["waiting"] = sum(1 for r in keep if not r.get("sent") and not r.get("gave_up"))
    except Exception as e:                           # the outbox must never stop a pass; what is in it stays for the next flush
        stats["error"] = type(e).__name__
    return stats


def _hold(now: pd.Timestamp, soft: List[dict]) -> bool:
    """Records a hold and alerts once when it has lasted HOLD_ALERT_MIN. True while holding."""
    if not soft:
        if HELD.exists():
            try:
                HELD.unlink()
            except OSError:
                pass
        return False
    h = _load(HELD)
    since = pd.Timestamp(h["since"]) if h.get("since") else now
    mins = (now - since) / pd.Timedelta(minutes=1)
    why = "; ".join(i["label"] + (": " + str(i.get("detail")) if i.get("detail") else "") for i in soft)
    alerted = bool(h.get("alerted"))
    if mins >= HOLD_ALERT_MIN and not alerted:
        _alert(f"APEX mainnet is holding ({why}) for {mins:.0f} min: stops still run where the account can be read, nothing new is traded.")
        alerted = True
    try:                                             # a record of the hold: a full disk must not fail the pass (R-016)
        _save(HELD, {"since": str(since), "why": why, "alerted": alerted})
    except OSError:
        pass
    return True


def take_over_lock() -> None:
    """At the loop's start, while it holds the one-loop OS lock (singleton "mainnet"): state/mainnet/.lock can only have been left by an
    earlier loop of this folder that was killed in a pass (a docker stop, a closed window), so it is removed. Kept, it held every pass
    for LOCK_WAIT_S and then failed them all, the limits included (review, 2026-11-18)."""
    try:
        LOCK.unlink()
    except FileNotFoundError:
        pass


def _release_on_signal() -> None:
    """SIGTERM (docker stop) releases state/mainnet/.lock, then ends the loop. SIGBREAK is caught too, but on Windows closing the console
    window rarely gives a handler time to run, so a lock may still be left behind: take_over_lock removes it when the loop next starts."""
    import signal

    def stop(signum, frame):
        try:
            LOCK.unlink()
        except OSError:
            pass
        raise SystemExit(128 + int(signum))
    for name in ("SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, stop)
            except (ValueError, OSError):            # not the main thread, or not allowed here
                pass


def main(argv=None) -> int:
    a = argparse.ArgumentParser(description="The mainnet copy. Disarmed unless the owner armed it in the app.")
    g = a.add_mutually_exclusive_group(required=True)
    g.add_argument("--check", action="store_true")
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--loop", action="store_true")
    a.add_argument("--close-only", action="store_true", help="Keep limits, stops and FLATTEN active with openings disabled")
    args = a.parse_args(argv)
    if args.close_only and not args.loop:
        a.error("--close-only requires --loop")
    if args.check:
        print(json.dumps(readiness(), indent=1, default=str))
        return 0
    if args.dry_run:
        print(json.dumps(dry_run(), indent=1, default=str))
        return 0
    from .. import http_keepalive, singleton
    lock = singleton.hold_or_exit("mainnet")      # noqa: F841
    take_over_lock()
    _release_on_signal()
    from . import restart_on_boot                    # audit Y13: started by keepalive with restart_on_boot on, the loop comes back under HALT
    restart_on_boot.on_restart()
    while True:
        now = pd.Timestamp.now(tz="UTC")
        full = full_due(now)                         # the first look at or after :25 with no full pass yet this hour
        try:
            r = one_pass(limits_only=not full, post=http_keepalive.post, reuse_exchange=True, close_only=args.close_only)
            print(now.isoformat(), json.dumps({k: r.get(k) for k in ("status", "trigger", "failed", "equity", "reason", "timing", "halt")}, default=str), flush=True)
            if full and r.get("full"):                # held, or limits only (an unhealthy twin, HALT): the next look tries the full pass again
                mark_full(now)
            _tell_once("pass_failed", "", "")
            if r.get("status") in ("off", "disarmed"):
                flush_outbox()                       # the DISARMED notice: one more try before the loop ends; the hourly tick retries after
                return 1
        except Exception as e:                       # one bad pass must not end the loop
            drop_exchange()                          # and the next pass builds its exchange, and reads the markets, again
            print(now.isoformat(), f"pass failed: {type(e).__name__}: {str(e)[:300]}", flush=True)
            _tell_once("pass_failed", type(e).__name__, f"APEX MAINNET: a pass failed ({type(e).__name__}) and the loop tries again in {WATCH_MIN} "
                       "minutes; it may have stopped after some orders went: check the account on app.hyperliquid.xyz.")
        time.sleep(max(60 * WATCH_MIN - (time.time() % (60 * WATCH_MIN)), 1.0))


if __name__ == "__main__":
    raise SystemExit(main())
