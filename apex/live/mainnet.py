"""The real-money copy on Hyperliquid mainnet (docs/HL_EDGE.md section 78). Disarmed until the owner arms it; nothing here moves funds.

What it is
  The combined stack (stack_combo, section 80: half stack_best fixed, half stack_dyn governed) on the owner's own mainnet account, with three differences from the testnet copy:
  - capital: the book is sized on min(account equity, cap_usd). The cap is $5,000 (owner, 2026-11-16). Raising it is the owner's
    decision in the app; above HARD_CAP_USD it needs a code change.
  - shares: dynamic.mainnet_shares(): never above what the owner approved. A cut applies at once; an increase waits for the owner.
  - hedge: off. A plain account cannot use spot HYPE as perp margin, so the HYPE spot-and-short sleeve stays on paper and testnet.
  Its own limits: a 10 % drawdown from peak or a 3 % day flattens the book and holds it flat until the owner resets risk.json (owner,
  2026-11-16). Both are checked on the capped book and on the account's own value (limit_equity), so a withdrawal reads as a loss:
  reset risk.json after moving money out. The venue refuses any order that would take real margin use past MARGIN_MAX.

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
import json
import math
import os
import shutil
import socket
import time
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Tuple

import pandas as pd
import requests

from ..desk.execution import CCXT_QUIET, MAX_SLIPPAGE, Fill, Order, Venue, price_band_breach, sent_price
from . import exch_stops as xs
from . import hl_core_exec as hx

MAINNET_API = "https://api.hyperliquid.xyz"
STATE = Path("state/mainnet")
BOOK = STATE / "book"
CONFIG = STATE / "config.json"
ARMED = STATE / "ARMED"
HALT = STATE / "HALT"
FLATTEN = BOOK / "FLATTEN"                       # hl_core_exec.cycle's own operator flatten: closes everything and holds it flat
LAUNCHER = STATE / "run.ps1"                     # the owner's; its content is never read here
SERVER_KEY = STATE / "server_key.json"           # on a server, where there is no launcher: deploy/mainnet_start.py's record that the key check passed. No key in it
DRY = STATE / "dry_run.json"
READY = STATE / "readiness.json"
HARD_CAP_USD = 5_000.0                           # owner, 2026-11-16: "it can be 5k real money" (after briefly 15k). A larger cap is a code change
MIN_EQUITY_USD = 100.0
MIN_ORDER_USD = 10.0
MARGIN_MAX = 0.80
# The margin check before an opening order read the whole account each time: six reads, 1.3 s from this PC (measured 2026-11-17: 222 ms a
# read on a new connection), so a first pass of 70 orders took over two minutes and its last orders were priced from a two-minute-old mid.
# The account is now read at most every MARGIN_TTL_S; between readings each opening order sent is added to the figure at its full value
# (as if at 1x leverage, which no market is below), so the ceiling can only be reached early, never late.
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
DEFAULTS = {"cap_usd": HARD_CAP_USD, "max_dd": 0.10, "max_day": 0.03, "runner": "stack_combo", "address": "", "agent_address": "", "hedge": False,
            "builder": True,
            # Protective stops resting on the exchange (exch_stops.py). Off: no trigger order is built, and the signer refuses one.
            "exch_stops": False, "exch_stop_pct": xs.STOP_PCT}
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
MAX_GROSS, MAX_COIN, MAX_TURNOVER = 2.0, 0.25, 4.0   # the pilot's own risk officer limits: with no hedge there is no margin model to fit, so
                                                     # the book is scaled to 2x gross and 25 % a coin, and the venue still refuses past MARGIN_MAX
WATCH_MIN = 5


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
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(p: Path, d: dict) -> None:
    Path(p).parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(p).with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1, default=str), encoding="utf-8")
    tmp.replace(p)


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
    disarms: the owner arms again at the new figure. The exchange stops can only take risk off, so changing them does not."""
    c = config(path)
    allowed = {"address", "agent_address", "cap_usd", "exch_stops", "exch_stop_pct"}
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
    if "exch_stop_pct" in updates:
        c["exch_stop_pct"] = xs.pct_of({"exch_stop_pct": updates["exch_stop_pct"]})       # 10 % to 50 %: see exch_stops.PCT_MIN
    if "cap_usd" in updates:
        cap = float(updates["cap_usd"])
        if not (MIN_EQUITY_USD <= cap <= HARD_CAP_USD):
            raise ValueError(f"cap must be between ${MIN_EQUITY_USD:,.0f} and ${HARD_CAP_USD:,.0f}")
        if cap != float(c["cap_usd"]):
            disarm("cap changed")
        c["cap_usd"] = cap
    _save(path, c)
    return c


def arm_phrase(cfg: Optional[dict] = None) -> str:
    return f"ARM MAINNET ${float((cfg or config())['cap_usd']):,.0f}"


def armed(path: Path = ARMED) -> Optional[dict]:
    return _load(path) if Path(path).exists() else None


def host_id(env: Mapping[str, str] = os.environ) -> str:
    """This machine, as ARMED records it: APEX_HOST_ID where it is set (a container's own hostname changes each time it is rebuilt, so
    deploy/compose.yml gives the app and the loop one name), otherwise the hostname. deploy/mainnet_start.py names the host the same way."""
    return str(env.get("APEX_HOST_ID") or "").strip() or socket.gethostname()


def armed_elsewhere(rec: Optional[dict] = None, env: Mapping[str, str] = os.environ) -> Optional[str]:
    """The machine ARMED was made on when that is not this one, else None. ARMED is a file in state/, and state/ is what gets copied from
    one machine to another: a loop started on a copy would trade the same account toward the same book a second time (2026-11-17, "never
    two armed loops on one account"). An ARMED with no host was made before arm() recorded one and is accepted as it always was."""
    rec = armed() if rec is None else rec
    host = str((rec or {}).get("host") or "").strip()
    return host if host and host != host_id(env) else None


def key_in_place(cfg: Optional[dict] = None, env: Mapping[str, str] = os.environ) -> Tuple[bool, str]:
    """(whether the key step is done, what to show). No key is read here. On the PC the step is the owner's launcher file. A server has
    no launcher: its key sits in an env file, and the start of its mainnet service (deploy/mainnet_start.py) writes SERVER_KEY while that
    key is the API wallet this config names. It counts only for that wallet and on the machine that checked it, so a copy of another
    machine's state cannot stand in for a key that is not here."""
    if LAUNCHER.exists():
        return True, "state/mainnet/run.ps1 (from run.ps1.template, filled in by the owner)"
    k = _load(SERVER_KEY)
    if k.get("ok") is True:
        agent = str((cfg or config()).get("agent_address") or "").lower()
        if not agent or str(k.get("agent_address") or "").lower() != agent:
            return False, "the server's key was checked for another API wallet than the one entered here: restart the mainnet service"
        if str(k.get("host") or "") != host_id(env):
            return False, f"the key was checked on {k.get('host')!r} and this is {host_id(env)!r}: state/mainnet/server_key.json belongs to that machine"
        return True, f"the server's env file holds the key of the API wallet entered here (checked {k.get('checked', '')} by the mainnet service)"
    return False, "state/mainnet/run.ps1 (from run.ps1.template, filled in by the owner); on a server, the env file of the mainnet service (deploy/README.md)"


def arm(phrase: str, now: Optional[pd.Timestamp] = None, by: str = "owner", post: Callable = requests.post, check: Optional[Callable] = None) -> dict:
    cfg = config()
    if phrase.strip() != arm_phrase(cfg):
        raise ValueError(f"type {arm_phrase(cfg)} to arm")
    r = (check or readiness)(now=now, post=post, cfg=cfg)
    blocking = [i for i in r["items"] if not i["ok"] and i["key"] != "armed"]
    if blocking:
        raise ValueError("not ready: " + "; ".join(i["label"] for i in blocking))
    # host: which machine armed. one_pass and the signer refuse an ARMED made on another one (armed_elsewhere).
    rec = {"at": (now or pd.Timestamp.now(tz="UTC")).isoformat(), "by": by, "cap_usd": cfg["cap_usd"], "runner": cfg["runner"], "host": host_id()}
    _save(ARMED, rec)
    return rec


def disarm(why: str = "owner") -> bool:
    if not ARMED.exists():
        return False
    dst = ARMED.with_name(f"ARMED.disarmed_{pd.Timestamp.now(tz='UTC'):%Y%m%dT%H%M%S}")
    shutil.move(str(ARMED), str(dst))
    with open(dst, "a", encoding="utf-8") as f:
        f.write(f"\n# disarmed: {why}\n")
    return True


# ------------------------------------------------------------------------------------------------ public reads (no key)
def info(body: dict, post: Callable = requests.post):
    r = post(MAINNET_API + "/info", json=body, timeout=15)
    r.raise_for_status()
    return r.json()


def account_read(address: str, post: Callable = requests.post) -> dict:
    """The mainnet account as anyone can read it: perp equity, positions, margin, its mode, spot USDC and its approved agents."""
    st = info({"type": "clearinghouseState", "user": address}, post)
    ms = st.get("marginSummary") or {}
    equity = float(ms.get("accountValue") or 0.0)
    used = float(st.get("crossMarginSummary", {}).get("totalMarginUsed") or ms.get("totalMarginUsed") or 0.0)
    pos = {}
    for p in st.get("assetPositions") or []:
        q = float((p.get("position") or {}).get("szi") or 0.0)
        if q:
            pos[p["position"]["coin"]] = q
    mode = str(info({"type": "userAbstraction", "user": address}, post)).strip('"')
    spot = info({"type": "spotClearinghouseState", "user": address}, post)
    usdc = sum(float(b.get("total") or 0.0) for b in (spot or {}).get("balances") or [] if b.get("coin") == "USDC")
    if mode == UNIFIED:
        # Hyperliquid's unified account keeps the dollars in the spot wallet; the perp accountValue is only the margin posted from them
        # (measured on the testnet account, 2026-11-17: perp 37,994 = hold 37,954 + withdrawable 40, inside spot USDC 203,003, and that
        # USDC total moved one for one with the perp P&L). So the account's equity is the spot USDC, never the two added. If the spot
        # dollars do not cover the perp value this is not that picture, and the account is not read at all.
        if usdc + 1.0 < equity:
            raise RuntimeError(f"unified account: spot USDC {usdc:.2f} below the perp value {equity:.2f}; not reading an equity from it")
        equity = usdc
    # Positions on the builder dex are read whatever the mode, so one that is there is never invisible to the book or to the flat-start check.
    bx = info({"type": "clearinghouseState", "user": address, "dex": BUILDER_DEX}, post) or {}
    for p in bx.get("assetPositions") or []:
        q = float((p.get("position") or {}).get("szi") or 0.0)
        if q:
            pos[p["position"]["coin"]] = q
    used += float((bx.get("crossMarginSummary") or {}).get("totalMarginUsed") or (bx.get("marginSummary") or {}).get("totalMarginUsed") or 0.0)
    if mode == UNIFIED:                              # the margin posted from the one USDC balance, as the exchange holds it (hold 37,954 of
        hold = sum(float(b.get("hold") or 0.0) for b in (spot or {}).get("balances") or [] if b.get("coin") == "USDC")     # 203,003 on the testnet)
        used = max(used, hold)
    agents = info({"type": "extraAgents", "user": address}, post) or []
    return {"equity": equity, "margin_used": used, "positions": pos, "mode": mode, "spot_usdc": usdc,
            "agents": [str(a.get("address", "")).lower() for a in agents if isinstance(a, dict)]}


# ------------------------------------------------------------------------------------------------ readiness
def _item(key: str, ok: bool, label: str, detail: str = "") -> dict:
    return {"key": key, "ok": bool(ok), "label": label, "detail": detail}


# Who acts when a readiness item is red, and what to do, in plain words for the owner's phone. "owner": only the owner can do it.
# "system": it clears by itself at a later check. Wording only: nothing here arms, sends, or changes a limit or a check. {cap},
# {phrase} and {min} are filled in by ready_who from the config and the constants above.
READY_WHO: Dict[str, Dict[str, str]] = {
    "limits": {"who": "owner", "todo": "Set the capital cap on Go live to ${hard} or less; the loss stops stay at a 10% drawdown and a 3% day or tighter."},
    "address": {"who": "owner", "todo": "Paste your Hyperliquid mainnet account address (it starts with 0x) into Go live, under Account, and press Save."},
    "agent": {"who": "owner", "todo": "On app.hyperliquid.xyz, open API and create an API wallet, then paste its address (not your main account's) into Go live and press Save."},
    "launcher": {"who": "owner", "todo": "Copy run.ps1.template to state/mainnet/run.ps1 on this PC and paste the API wallet's private key where it says; the key never goes into the app."},
    "account": {"who": "system", "todo": "Nothing to do: Hyperliquid did not answer this check, and it reads the account again at the next hourly check. If it stays red, check the address you entered."},
    "mode": {"who": "owner", "todo": "On app.hyperliquid.xyz, set the account to the standard mode or to a unified account; portfolio margin is not supported."},
    "agent_approved": {"who": "owner", "todo": "On app.hyperliquid.xyz, open API and approve the API wallet entered here for this account; it can trade but can never withdraw."},
    "funds": {"who": "owner", "todo": "Send between ${min} and ${cap} in USDC to the mainnet account."},
    "within_cap": {"who": "owner", "todo": "Move everything above ${cap} out of the mainnet account; the stops only watch up to the cap."},
    "flat_start": {"who": "owner", "todo": "Close the open positions on app.hyperliquid.xyz yourself; the app only manages positions it opened."},
    "testnet": {"who": "system", "todo": "Nothing to do: it turns green by itself after a clean hourly testnet pass with no failed orders in the last 24 hours."},
    "approved": {"who": "owner", "todo": "Approve the strategy shares for real money on Go live, under Shares (Approve, or Approve all)."},
    "dry_run": {"who": "owner", "todo": "Press Dry run at the top of Go live once shares are approved; it only simulates and sends nothing. Repeat it if the last one is over 24 hours old."},
    "armed": {"who": "owner", "todo": "Arming is yours alone and comes last: when every other check is green, type {phrase} in the Arm box on Go live. The app never arms itself."},
    "halt": {"who": "owner", "todo": "Lift HALT or FLATTEN on Go live, under Emergency, once you are sure trading should go on."},
    "exch_stops": {"who": "system", "todo": "Nothing to do: this line is for information and never blocks arming."},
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


def testnet_health(now: pd.Timestamp, runner: str, root: Path = Path("state/hl_core_exec")) -> Tuple[bool, str]:
    t = root / runner / "testnet"
    st = _load(t / "testnet_status.json")
    if not st.get("ran"):
        return False, f"{runner} has no testnet copy yet"
    ran = pd.Timestamp(st["ran"])
    age = (now - (ran.tz_convert(None) if ran.tzinfo else ran)) / pd.Timedelta(hours=1)
    if st.get("status") not in ("ok",) or age > TESTNET_MAX_AGE_H:
        return False, f"testnet copy {st.get('status')} {age:.1f} h ago"
    if (t / "REFUSED").exists():
        return False, "testnet copy is refused"
    failed = 0
    try:
        for ln in (t / "journal.jsonl").read_text(encoding="utf-8").splitlines()[-200:]:
            j = json.loads(ln)
            jr = pd.Timestamp(j["ran"])
            if (now - (jr.tz_convert(None) if jr.tzinfo else jr)) / pd.Timedelta(hours=1) <= TESTNET_CLEAN_H:
                n = int(j.get("failed") or 0)
                # An order that found nobody on a thin testnet book, or met the testnet's position-size tier, says nothing about the system or about mainnet (owner,
                # 2026-11-17: "failures shouldn't block go live"). Any other failed order (rejected, unconfirmed, an error) still counts.
                thin = sum(1 for f in j.get("fills") or [] if isinstance(f, dict) and not f.get("ok")
                           and any(x in str(f.get("error") or "").lower() for x in TESTNET_LIMITS))
                failed += max(0, n - thin)
    except (OSError, ValueError, KeyError):
        return False, "testnet journal unreadable"
    if failed:
        return False, f"{failed} failed testnet orders in the last {TESTNET_CLEAN_H:.0f} h"
    return True, f"ran {age:.1f} h ago, no failed orders in {TESTNET_CLEAN_H:.0f} h"


def readiness(now: Optional[pd.Timestamp] = None, post: Callable = requests.post, cfg: Optional[dict] = None, save: bool = True) -> dict:
    """Every check the armed loop also makes before each pass. Public reads only."""
    from . import dynamic
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    cfg = cfg or config()
    items: List[dict] = []
    items.append(_item("limits", cfg["max_dd"] <= 0.10 and cfg["max_day"] <= 0.03 and 0 < cfg["cap_usd"] <= HARD_CAP_USD,
                       "Limits set", f"cap ${cfg['cap_usd']:,.0f}, flatten at {cfg['max_dd']:.0%} drawdown or a {cfg['max_day']:.0%} day, on the capped book "
                       "and on the whole account; a withdrawal counts as a loss, so reset state/mainnet/book/risk.json after moving money out"))
    items.append(_item("address", bool(cfg["address"]), "Account address entered", cfg["address"] or "enter the mainnet account's address in the app"))
    items.append(_item("agent", bool(cfg["agent_address"]) and cfg["agent_address"].lower() != cfg["address"].lower(),
                       "API wallet (agent) address entered", cfg["agent_address"] or "create an API wallet on app.hyperliquid.xyz and enter its address"))
    key_ok, key_where = key_in_place(cfg)
    items.append(_item("launcher", key_ok, "Key launcher in place", key_where))
    acct = None
    if cfg["address"]:
        try:
            acct = account_read(cfg["address"], post)
        except Exception as e:                       # requests and JSON raise many types; no answer is not ready
            items.append(_item("account", False, "Mainnet account readable", f"{type(e).__name__}: {str(e)[:120]}"))
    if acct is not None:
        items.append(_item("account", True, "Mainnet account readable", f"equity ${acct['equity']:,.2f}, {len(acct['positions'])} positions"))
        nb = len(builder_markets(acct["mode"], cfg))
        items.append(_item("mode", acct["mode"] in MODES_OK, "Account mode supported", f"mode {acct['mode']!r}" + (" (unified: equity is the spot USDC)" if acct["mode"] == UNIFIED else "")
                           + (f"; {nb} builder markets (commodities, indices) on" if nb else "; builder markets off after a failed order: see state/mainnet/BUILDER_OFF" if BUILDER_OFF.exists()
                              else "; builder markets (commodities, indices, FX) are skipped: they need a unified account" if cfg.get("builder") else "")))
        items.append(_item("agent_approved", bool(cfg["agent_address"]) and cfg["agent_address"].lower() in acct["agents"],
                           "API wallet approved on the account", "it can trade and can never withdraw" if cfg["agent_address"].lower() in acct["agents"] else "approve the API wallet on app.hyperliquid.xyz"))
        items.append(_item("funds", acct["equity"] >= MIN_EQUITY_USD, "Funds in the account",
                           f"${acct['equity']:,.2f}; the book uses up to ${min(acct['equity'], cfg['cap_usd']):,.2f}"))
        # The book is sized on min(equity, cap). Its limits also read the whole account (limit_equity), so a fall from $6,000 to $5,000
        # is seen; but taking the money above the cap out would read as the same loss. Checked when arming only (profits may carry the
        # account past the cap later; that must not disarm it).
        items.append(_item("within_cap", acct["equity"] <= cfg["cap_usd"] * 1.02, "No more than the cap in the account",
                           f"${acct['equity']:,.2f} against a ${cfg['cap_usd']:,.0f} cap" + ("" if acct["equity"] <= cfg["cap_usd"] * 1.02 else
                           ": keep the rest elsewhere; moving it out later reads as a loss to the limits, so reset state/mainnet/book/risk.json after any withdrawal")))
        items.append(_item("flat_start", not acct["positions"], "No positions it does not own", "the copy starts flat" if not acct["positions"] else
                           f"close {', '.join(sorted(acct['positions']))} first: the copy only manages what it opened"))
    ok, why = testnet_health(now, cfg["runner"])
    items.append(_item("testnet", ok, f"{cfg['runner']} healthy on the testnet", why))
    try:
        ms = dynamic.mainnet_shares()
        n = sum(1 for v in ms["sleeves"].values() if v > 0)
        items.append(_item("approved", n > 0 or ms["carry"] > 0, "Owner-approved shares", f"{n} sleeves approved, carry at {ms['carry']:.2f}x, {len(ms['proposals'])} waiting"))
    except Exception as e:
        items.append(_item("approved", False, "Owner-approved shares", f"{type(e).__name__}"))
    d = _load(DRY)
    dage = (now - pd.Timestamp(d["ran"])) / pd.Timedelta(hours=1) if d.get("ran") else None
    items.append(_item("dry_run", bool(d.get("ok")) and dage is not None and dage <= DRY_MAX_AGE_H, "Dry run passed in the last 24 h",
                       (f"preview only, nothing approved yet: {d.get('orders', 0)} orders, gross {d.get('gross', 0):.2f}x. Approve shares, then run it again"
                        if d.get("preview") else f"{d.get('orders', 0)} orders, gross {d.get('gross', 0):.2f}x"
                        + ("" if d.get("ok") or dage is None or dage <= DRY_MAX_AGE_H else f", {dage:.0f} h old: run it again")) if d.get("ran") else "run the dry run"))
    a = armed()
    away = armed_elsewhere(a) if a else None
    items.append(_item("armed", a is not None and not away, "Armed by the owner", (f"since {a['at']}" + (f" on {a['host']}" if a.get("host") else "")
                       + (f". That is not this machine ({host_id()}): the loop here does not run on it. Disarm, then arm here if this machine is to trade" if away else ""))
                       if a else f"type {arm_phrase(cfg)} once everything above is green"))
    items.append(_item("halt", not HALT.exists() and not FLATTEN.exists(), "No HALT or FLATTEN", "HALT or FLATTEN is in place" if HALT.exists() or FLATTEN.exists() else ""))
    items.append(_item("exch_stops", True, "Stops resting on the exchange", stops_line(cfg)))      # for information: always green, never blocks arming or a pass
    for i in items:                                  # who acts when it is red, and what to do: wording for the owner, saved with the check
        i.update(ready_who(i["key"], cfg))
    out ={"ran": now.isoformat(timespec="seconds"), "ready": all(i["ok"] for i in items), "items": items, "account": acct, "cap_usd": cfg["cap_usd"]}
    if save:
        _save(READY, out)
    return out


def stops_line(cfg: dict) -> str:
    """Where the exchange-side stops stand, in a sentence, from the record the loop keeps. No read of the exchange."""
    st = xs.status(STATE)
    n = len(st.get("resting") or {})
    if not xs.switched_on(cfg):
        return ("off: while this PC is off nothing closes a position. Set exch_stops in state/mainnet/config.json to rest a stop on Hyperliquid for each one"
                + (f". {n} still recorded as resting: the next pass cancels them" if n else ""))
    try:
        head = f"on: a reduce-only stop {xs.pct_of(cfg):.0%} from the mid for every position, working while this PC is off"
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


def mainnet_carry(now: pd.Timestamp, state: Path = BOOK) -> Tuple[float, str]:
    from . import dynamic
    m = float(dynamic.mainnet_shares()["carry"])
    t = dynamic.throttle(state)
    return m * t, f"mainnet carry at {m:.2f}x (owner-approved)" + (f", throttled to {m * t:.2f}x" if t < 1 else "")


def run_kwargs(cfg: dict, preview: bool = False) -> dict:
    """preview: the testnet allocation in place of the owner-approved shares, for a dry run that shows what approving everything would send."""
    from . import dynamic
    from . import stack_exec as se
    extras = (lambda now: dynamic.combo_extras(now)) if preview else mainnet_extras
    carry = (lambda now: (dynamic.combo_shares(dynamic.allocate(now))[1], "preview: the testnet book's carry lever")) if preview else mainnet_carry
    from ..desk.risk import RiskLimits
    limits = RiskLimits(max_gross=MAX_GROSS, max_coin=MAX_COIN, max_turnover=MAX_TURNOVER, max_data_age_h=se.LIMITS_MAX.max_data_age_h)
    return dict(targets_path=se.TARGETS_N, extras=extras, carry_scale=carry, limits=limits, margin_target=se.MARGIN_TARGET,
                net_cap=(se.NET_CRYPTO_CAP, se.NET_XYZ_CAP), cut_order=se.MAX_CUT_ORDER, hedge=bool(cfg.get("hedge")), max_dd=cfg["max_dd"], max_day=cfg["max_day"])


def dry_run(now: Optional[pd.Timestamp] = None, cfg: Optional[dict] = None, equity: Optional[float] = None) -> dict:
    """The first live pass on a fresh paper copy at the cap (or the account's equity when lower): the orders it would send. Nothing is signed."""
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
    venue = se.FundedPaperVenue(tmp, se.all_mids, se.hourly_rates, now, equity=eq)
    # The mainnet venue trades Hyperliquid's own perp markets. A builder market (xyz:...) keeps its collateral apart from the account and
    # the venue does not list it, so the live pass skips those legs: the dry run does the same, and names them.
    bm = builder_markets(UNIFIED, cfg)                 # as a unified account would trade it; any other mode skips every builder market
    venue.tradable = lambda: {c for c in venue.mids() if ":" not in c or c in bm}
    spot = hx.PaperSpot(tmp)
    rec = se.run(state=tmp, now=now, force=True, built=(venue, spot), **run_kwargs(cfg, preview=preview))
    orders = rec.get("orders") or []
    builder = sorted(c for c, why in (rec.get("skipped") or {}).items() if ":" in c and "not listed" in str(why))
    small = [o["coin"] for o in orders if abs(float(o.get("qty", 0)) * float(o.get("mid", 0))) < MIN_ORDER_USD]
    gross = sum(abs(float(o.get("qty", 0)) * float(o.get("mid", 0))) for o in orders) / eq if eq else 0.0
    last = _load(tmp / "last_run.json")
    try:                                               # the stops that would rest on the exchange for this book: listed, never sent from here
        pct = xs.pct_of(cfg)
        m = venue.mids()
        stops = {"on": xs.switched_on(cfg), "pct": pct,
                 "stops": [{"coin": w.coin, "side": w.side, "qty": w.qty, "trigger": w.trigger, "usd": round(w.qty * m[w.coin], 2)} for w in xs.plan(venue.account()[1], m, pct)]}
    except ValueError as e:
        stops = {"on": xs.switched_on(cfg), "error": str(e), "stops": []}
    ok = rec.get("status") in ("traded", "resized") and not rec.get("failed") and gross <= MAX_GROSS + 1e-6 and not preview
    out = {"ran": now.isoformat(timespec="seconds"), "ok": bool(ok), "preview": preview, "equity": eq, "status": rec.get("status"), "orders": len(orders), "gross": round(gross, 3),
           "under_min": small, "builder_skipped": builder, "builder_traded": sorted({o["coin"] for o in orders if ":" in o["coin"]}), "margin_use_model": last.get("margin_use"), "notes": (rec.get("notes") or [])[-5:], "exch_stops": stops,
           "legs": sorted(({"coin": o["coin"], "side": int(o["side"]), "usd": round(float(o["qty"]) * float(o["mid"]), 2)} for o in orders), key=lambda r: -r["usd"])}
    _save(DRY, out)
    return out


# ------------------------------------------------------------------------------------------------ the live venue (armed only)
def make_exchange(address: str, key: str, factory: Optional[Callable] = None):
    """ccxt pointed at mainnet, with the signer wrapped: nothing but an order or a cancel by client id can leave this process, and of
    trigger orders only this loop's own protective stop (trigger_refusal)."""
    if factory is None:
        import ccxt
        factory = ccxt.hyperliquid
    ex = factory({"walletAddress": address, "privateKey": key, "options": dict(CCXT_QUIET)})
    require_mainnet(ex)
    raw = ex.privatePostExchange

    def only_orders(request, *a, **k):
        action = (request.get("action") or {}) if isinstance(request, dict) else {}
        kind = action.get("type")
        if kind not in ALLOWED_ACTIONS:
            raise RuntimeError(f"refusing to send a {kind!r} action on mainnet")
        why = trigger_refusal(action) if kind == "order" else None
        if why:
            raise RuntimeError(f"refusing to send {why} on mainnet")
        require_mainnet(ex)
        if not armed():
            raise RuntimeError("refusing: mainnet is not armed")
        if armed_elsewhere():
            raise RuntimeError("refusing: mainnet was armed on another machine, not this one")
        return raw(request, *a, **k)
    ex.privatePostExchange = only_orders
    return ex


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


def require_mainnet(ex) -> None:
    urls = ex.urls.get("api", {})
    vals = list(urls.values()) if isinstance(urls, dict) else [urls]
    if not vals or not all(is_mainnet_url(u) for u in vals):
        raise RuntimeError("refusing: exchange is not pointed at Hyperliquid mainnet")
    if (ex.options or {}).get("sandboxMode"):
        raise RuntimeError("refusing: sandbox mode is on")


class MainnetVenue(Venue):
    """Real orders, sized on min(equity, cap). Market IOC within MAX_SLIPPAGE; an order is a success only with a confirmed size and price."""
    name = "hyperliquid-mainnet"
    min_order_usd = MIN_ORDER_USD

    def __init__(self, ex, address: str, cap_usd: float, post: Callable = requests.post, builder: Optional[set] = None):
        self.ex, self.address, self.cap, self._post = ex, address, float(cap_usd), post
        require_mainnet(ex)
        self.ex.load_markets()
        self._m: Optional[Dict[str, float]] = None
        self._held: Dict[str, float] = {}
        self._use: Optional[float] = None            # margin in use over equity: the last reading plus what was sent since (MARGIN_TTL_S)
        self._use_at, self._use_eq = 0.0, 0.0
        from .stack_testnet import market_symbol
        self.builder = {c for c in (builder or set()) if market_symbol(ex, c) in ex.markets}      # see builder_markets: only those ccxt lists

    def _builder(self) -> set:
        """Builder markets this pass may trade: the ones allowed to open, and any the account already holds, so a held one is always
        priced and can always be reduced or closed."""
        return self.builder | {c for c in self._held if ":" in c}

    def tradable(self):
        return {m["base"] for m in self.ex.markets.values() if m.get("swap") and m.get("quote") == "USDC" and m.get("active", True)} | self._builder()

    def mids(self):
        if self._m is None:
            m = {k: float(v) for k, v in info({"type": "allMids"}, self._post).items() if not k.startswith("@")}
            want = self._builder()
            if want:
                try:                                 # no builder price this pass: those legs have no price and are left alone
                    m.update({k: float(v) for k, v in info({"type": "allMids", "dex": BUILDER_DEX}, self._post).items() if k in want})
                except (requests.RequestException, ValueError, TypeError, AttributeError):
                    pass
            self._m = m
        return self._m

    def real_account(self) -> Tuple[float, Dict[str, float], float]:
        a = account_read(self.address, self._post)
        if set(a["positions"]) != set(self._held):
            self._m = None                           # a builder market newly held (or gone) changes which prices are read
        self._held = dict(a["positions"])
        return a["equity"], a["positions"], (a["margin_used"] / a["equity"] if a["equity"] > 0 else float("inf"))

    def account(self):
        eq, pos, _ = self.real_account()
        return min(eq, self.cap), pos

    def limit_equity(self) -> float:
        """The account's own value, not capped: hl_core_exec._account_halt checks the drawdown and day limits on it as well as on the
        capped book, so a loss in money above the cap is seen (review, 2026-11-18). A withdrawal reads as a loss too: after moving
        money out, reset state/mainnet/book/risk.json."""
        return self.real_account()[0]

    def margin_use(self) -> float:
        """Margin in use over equity for the check before an opening order: read from the exchange when the last reading is older than
        MARGIN_TTL_S, otherwise that reading plus every opening order sent since."""
        if self._use is None or time.monotonic() - self._use_at >= MARGIN_TTL_S:
            eq, _, use = self.real_account()
            self._use, self._use_at, self._use_eq = use, time.monotonic(), eq
        return self._use

    def submit(self, o: Order) -> Fill:
        require_mainnet(self.ex)
        if not armed() or HALT.exists():
            return Fill(o.coin, False, error="not armed or halted")
        from .stack_testnet import market_symbol
        sym = market_symbol(self.ex, o.coin)
        try:
            if not o.reduce_only:
                use = self.margin_use()
                if not math.isfinite(use) or use < 0 or use > MARGIN_MAX:
                    return Fill(o.coin, False, error=f"skipped: real margin use {use:.0%} over {MARGIN_MAX:.0%}")
            amount = float(self.ex.amount_to_precision(sym, o.qty))
            if amount <= 0 or amount * o.mid < MIN_ORDER_USD and not o.reduce_only:
                return Fill(o.coin, False, error="below venue minimum 10")
            price = float(self.ex.price_to_precision(sym, o.mid))
            band = None if o.reduce_only else price_band_breach(o.mid, sent_price(self.ex, sym, o.mid, o.side))
            if band:
                return Fill(o.coin, False, error=band)
            if not o.reduce_only and self._use is not None:      # counted before it goes, filled or not: the figure may only run high
                self._use += amount * o.mid / self._use_eq if self._use_eq > 0 else float("inf")
            r = self.ex.create_order(sym, "market", "buy" if o.side > 0 else "sell", amount, price,
                                     {"reduceOnly": o.reduce_only, "clientOrderId": o.cloid, "slippage": MAX_SLIPPAGE})
        except Exception as e:                       # ccxt raises many types; none may stop the other orders
            if ":" in o.coin and not o.reduce_only:
                _builder_off(o.coin, e)
            return Fill(o.coin, False, error=f"{type(e).__name__}: {str(e)[:200]}")
        filled, avg = r.get("filled"), r.get("average")
        try:
            ok = all(math.isfinite(float(v)) and float(v) > 0 for v in (filled, avg))
        except (TypeError, ValueError):
            ok = False
        return Fill(o.coin, True, float(filled), float(avg)) if ok else Fill(o.coin, False, error="unconfirmed fill: reconcile before retry")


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
    """The hedge is off on mainnet: a spot leg that holds nothing and is never asked to trade."""


def one_pass(env: Mapping[str, str] = os.environ, limits_only: bool = False, post: Callable = requests.post, exchange=None) -> dict:
    from . import stack_exec as se
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    t_start = time.monotonic()
    cfg = config()
    if not armed():
        _stops_left_unarmed()
        return {"status": "off", "reason": "mainnet is not armed"}
    away = armed_elsewhere(env=env)
    if away:                                         # before anything is read or built: this machine's loop has no business with that account
        _told_away(away, env)                        # the loop ends on "off": without this the owner heard nothing (review, 2026-11-18)
        return {"status": "off", "reason": f"state/mainnet/ARMED was made on {away!r} and this machine is {host_id(env)!r}, so this loop does not run: two armed "
                                           "loops on one account would each trade the whole book. Disarm in the app, check that no other loop runs, and arm again on this machine"}
    r = readiness(now, post, cfg)
    blocking = [i for i in r["items"] if not i["ok"] and i["key"] not in ("halt", "flat_start", "dry_run", "within_cap")]
    hard = [i for i in blocking if i["key"] not in SOFT_ITEMS]
    if hard:
        left = _stops_before_disarm(env, cfg, now, exchange)       # while still armed: once disarmed the signer sends nothing, a cancel included
        disarm("readiness failed: " + "; ".join(i["key"] for i in hard))
        why = "; ".join(i["label"] for i in hard)
        _alert(f"APEX MAINNET DISARMED: {why}. Nothing manages the real account now: open it and check its positions.{left}")
        return {"status": "disarmed", "reason": "readiness failed: " + why}
    soft = [i for i in blocking if i["key"] in SOFT_ITEMS]
    hold = _hold(now, soft)
    if any(i["key"] == "account" for i in soft):     # the exchange did not answer: nothing can be read or sent; try again next pass
        return {"status": "held", "reason": "the mainnet account could not be read; trying again in a few minutes"}
    addr, key = env.get("HL_MAINNET_ADDRESS", "").strip(), env.get("HL_MAINNET_AGENT_KEY", "").strip()
    if not key or addr.lower() != cfg["address"].lower():
        return {"status": "off", "reason": "the launcher did not set HL_MAINNET_ADDRESS (matching the app) and HL_MAINNET_AGENT_KEY"}
    ex = exchange if exchange is not None else make_exchange(addr, key)
    del key
    venue = MainnetVenue(ex, addr, cfg["cap_usd"], post, builder_markets((r.get("account") or {}).get("mode"), cfg))
    BOOK.mkdir(parents=True, exist_ok=True)
    if HALT.exists():
        return {"status": "halted", "reason": "HALT in place"}
    t_open = time.monotonic()
    if FLATTEN.exists() or _load(BOOK / "risk.json").get("tripped"):      # everything is about to be closed: the stops come off first
        _exch_stops(venue, cfg, now, flatten=True)
    with se.state_lock():                            # while the testnet twin is unhealthy: the stops and nothing else
        out = se.run(state=BOOK, now=now, limits_only=(limits_only or hold) and not FLATTEN.exists(), built=(venue, NoSpot(BOOK)), **run_kwargs(cfg))
    t_run = time.monotonic()
    stops = _exch_stops(venue, cfg, now)             # last, on what the account holds after the pass. {"on": False} by default: nothing read or sent
    if isinstance(out, dict):                        # how long the pass took, for the record: before the venue was ready, and the run itself
        out["timing"] = {"ready_s": round(t_open - t_start, 1), "run_s": round(t_run - t_open, 1), "orders": len(out.get("orders") or [])}
        out["exch_stops"] = stops
        if stops.get("on") or stops.get("ran"):
            out["timing"]["stops_s"] = round(time.monotonic() - t_run, 1)
    if hold and isinstance(out, dict):
        out = {**out, "held": "; ".join(i["label"] + (": " + str(i.get("detail")) if i.get("detail") else "") for i in soft)}
    if isinstance(out, dict):
        _tell_owner(out)
    return out


TOLD = STATE / "told.json"


def _tell_owner(out: dict) -> None:
    """The owner hears of a tripped limit, failed orders, a flatten that left positions open, and a reduction not filled for
    EXIT_DUE_ALERT hourly passes: once for each new state of affairs, again only after it has cleared (review, 2026-11-18: on mainnet
    none of these reached the owner). Never raises."""
    from . import stack_exec as se
    from ..desk.execution import is_venue_skip, Fill
    try:
        told = _load(TOLD)
        risk, last = _load(BOOK / "risk.json"), _load(BOOK / "last_run.json")
        bad = [f for f in out.get("fills") or [] if isinstance(f, dict) and not f.get("ok")
               and not is_venue_skip(Fill(str(f.get("coin")), False, error=str(f.get("error") or "")))]
        now_ = {
            "trip": str(risk.get("tripped") or ""),
            "failed": ",".join(sorted({str(f.get("coin")) for f in bad})) or (str(out["failed"]) if out.get("failed") else ""),
            "flatten": ",".join(out.get("flatten_left") or []) if out.get("status") == "flatten_incomplete" else "",
            "exits": ",".join(c for c, n in sorted(se.exits_due_counts(last).items()) if n >= se.EXIT_DUE_ALERT),
        }
        msgs = {
            "trip": lambda v: f"APEX MAINNET: a limit tripped ({v}). The loop is flattening the book and holds it flat until you reset state/mainnet/book/risk.json.",
            "failed": lambda v: f"APEX mainnet: {out.get('failed') or len(bad)} failed order(s) in the last pass ({v}). Open the account and check its positions.",
            "flatten": lambda v: f"APEX MAINNET: the flatten left {v} still open. The loop tries again every pass; close it on app.hyperliquid.xyz if it stays.",
            "exits": lambda v: f"APEX mainnet: a reduction of {v} has not filled in full for {se.EXIT_DUE_ALERT}+ hourly passes; it is retried every hour, reductions only.",
        }
        changed = False
        for k, v in now_.items():
            if v and told.get(k) != v:
                _alert(msgs[k](v))
            if told.get(k) != v:
                told[k], changed = v, True
        if changed:
            STATE.mkdir(parents=True, exist_ok=True)
            _save(TOLD, told)
    except Exception:                                # telling the owner must not fail the pass
        pass


def _stops_guard(ex) -> Callable[[], None]:
    def guard() -> None:                             # as MainnetVenue.submit: mainnet, armed, no HALT, before each stop or cancel
        require_mainnet(ex)
        if not armed() or HALT.exists():
            raise RuntimeError("not armed or halted")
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
            _, pos, _ = venue.real_account()         # after the pass's orders, not before
            out = xs.sync(venue, pos, venue.mids(), cfg, guard=_stops_guard(venue.ex), state=STATE, now=now)
    except Exception as e:                           # the account read and ccxt raise many types
        out = {"on": on, "error": f"{type(e).__name__}: {str(e)[:200]}", "failed": {}}
    told = "; ".join(filter(None, [str(out.get("error") or ""), ", ".join(sorted(out.get("failed") or {}))]))
    if told != (xs.status(STATE).get("told") or ""):
        if told:
            _alert(f"APEX mainnet: a protective stop on the exchange could not be placed or cancelled ({told[:200]}). The loop's own limits run as before; "
                   "see state/mainnet/exch_stops.json.")
        xs.remember(STATE, told=told)
    return out


def _stops_before_disarm(env: Mapping[str, str], cfg: dict, now: pd.Timestamp, exchange=None) -> str:
    """The loop is about to disarm itself: cancel its stops while it still can. What to tell the owner about any that may be left.
    With exch_stops off and none recorded this builds nothing and returns "". Never raises."""
    try:
        if not xs.switched_on(cfg) and not xs.status(STATE).get("resting"):
            return ""
        from types import SimpleNamespace
        addr, key = env.get("HL_MAINNET_ADDRESS", "").strip(), env.get("HL_MAINNET_AGENT_KEY", "").strip()
        if exchange is None and (not key or addr.lower() != cfg["address"].lower()):
            return _stops_left(xs.status(STATE))
        ex = exchange if exchange is not None else make_exchange(addr, key)
        del key
        return _stops_left(xs.cancel_all(SimpleNamespace(ex=ex), guard=_stops_guard(ex), state=STATE, now=now, why="disarm"))
    except Exception:                                # nothing here may stop the disarm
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


def _alert(msg: str) -> None:
    """To the owner's phone and screen, as every other alert goes. Never raises: an alert that cannot be sent must not stop a pass."""
    try:
        from ..hl_status import popup
        popup(msg)
    except Exception:
        pass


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
    _save(HELD, {"since": str(since), "why": why, "alerted": alerted})
    return True


def main(argv=None) -> int:
    a = argparse.ArgumentParser(description="The mainnet copy. Disarmed unless the owner armed it in the app.")
    g = a.add_mutually_exclusive_group(required=True)
    g.add_argument("--check", action="store_true")
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--loop", action="store_true")
    args = a.parse_args(argv)
    if args.check:
        print(json.dumps(readiness(), indent=1, default=str))
        return 0
    if args.dry_run:
        print(json.dumps(dry_run(), indent=1, default=str))
        return 0
    from .. import http_keepalive, singleton
    lock = singleton.hold_or_exit("mainnet")      # noqa: F841
    while True:
        now = pd.Timestamp.now(tz="UTC")
        full = now.minute == LOOP_MINUTE or (now.minute > LOOP_MINUTE and not (BOOK / "last_run.json").exists())
        try:
            r = one_pass(limits_only=not full, post=http_keepalive.post)     # the loop's public reads on one kept-alive connection; orders go through ccxt as before
            print(now.isoformat(), json.dumps({k: r.get(k) for k in ("status", "trigger", "failed", "equity", "reason", "timing")}, default=str), flush=True)
            if r.get("status") in ("off", "disarmed"):
                return 1
        except Exception as e:                       # one bad pass must not end the loop
            print(now.isoformat(), f"pass failed: {type(e).__name__}: {str(e)[:300]}", flush=True)
        time.sleep(max(60 * WATCH_MIN - (time.time() % (60 * WATCH_MIN)), 1.0))


if __name__ == "__main__":
    raise SystemExit(main())
