"""The start of the mainnet service on a server (deploy/compose.yml, profile "mainnet"; deploy/README.md). Sends nothing, signs nothing.

It decides whether `python -m apex.live.mainnet --loop` may start in this container, waits while it may not, and then becomes that loop
(exec: the same process and environment, so the loop reads the key exactly as it does from the owner's launcher on the PC).

Why it exists (2026-11-17, SPEC lane L7: "never two armed loops on one account"):

1. ARMED is a file in state/, and state/ is what the owner copies from the PC. An ARMED made on the PC must never start a loop here while
   the PC's own loop may still be running, and nothing in apex/live/mainnet.py tells one machine's ARMED from another's. So an ARMED is
   accepted only when this guard sees it within FRESH_S or a pin from an earlier start matches. For openings (R-250), the signed arm
   timestamp must also be from the current Linux boot and at most 24 hours old at launch. A local stale pin permits close-only recovery.
   The owner re-confirms by disarming and arming in the app on this boot, then restarting the service if it is already running close-only.
2. The loop exits with a failure status when it is unarmed. Waiting here keeps an unarmed service quiet instead of
   restarting about once a minute, and the loop starts within POLL_S of the owner arming.
3. The key in the server's env file must be the API wallet the app's readiness list checks (config.json, agent_address). A wrong key
   otherwise shows only as failed orders, and one failed builder order turns the builder markets off (mainnet._builder_off). The account's
   own key, which can withdraw, is refused by name.

The key is read from the environment to derive its public address. It is never printed, logged or written; state/mainnet/server_key.json
records only that the check passed, for which host and which (public) API wallet address.
"""
from __future__ import annotations

import json
import os
import re
import socket
import sys
import time
from pathlib import Path
from typing import Mapping, Optional, Tuple

import pandas as pd

from apex.live import mainnet as mn

PIN = mn.STATE / "ARMED.host"                    # {"at": the ARMED record's own timestamp, "host": who accepted it}
KEY_OK = mn.STATE / "server_key.json"            # the key check passed in this service. No key in it
FRESH_S = 600.0                                  # an ARMED older than this that carries no pin was not made while this guard was looking
MAX_ARM_AGE = pd.Timedelta(hours=24)
BOOT_STAT = Path("/proc/stat")
POLL_S = 15.0
PLACEHOLDER = "YOUR_"                            # as in scripts/mainnet_run.ps1.template and deploy/README.md


def _load(p: Path) -> dict:
    try:
        v = json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}


def _save(p: Path, d: dict) -> None:
    Path(p).parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(p).with_name(Path(p).name + ".tmp")
    tmp.write_text(json.dumps(d, indent=1), encoding="utf-8")
    tmp.replace(p)


ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")


def short(address: str) -> str:
    """An address (public) cut for a log line."""
    a = str(address)
    return f"{a[:6]}..{a[-4:]}" if len(a) > 12 else a


def agent_of(key: str) -> Optional[str]:
    """The public address a private key signs as, or None when it is not a private key. The loop's own check before it builds the
    exchange (mainnet.key_refusal) uses this same function: mainnet.agent_of."""
    return mn.agent_of(key)


def key_problem(env: Mapping[str, str], cfg: dict) -> Optional[str]:
    """Why the key in this service's environment may not be used, or None. Never returns or prints the key."""
    addr, key = env.get("HL_MAINNET_ADDRESS", "").strip(), env.get("HL_MAINNET_AGENT_KEY", "").strip()
    if not addr or not key or PLACEHOLDER in addr.upper() or PLACEHOLDER in key.upper():
        return "the server's env file does not hold HL_MAINNET_ADDRESS and HL_MAINNET_AGENT_KEY yet: fill it in, then recreate this service"
    account, agent = str(cfg.get("address") or "").lower(), str(cfg.get("agent_address") or "").lower()
    if not account or not agent:
        return "the account and API wallet addresses are not entered in the server's app yet (Go live)"
    if not ADDRESS.fullmatch(addr):                  # nothing of it is shown: with the two lines of the env file swapped, this value IS the key (security review, 2026-11-18)
        return "HL_MAINNET_ADDRESS in the env file is not an address (0x and 40 hex characters): check the two lines are not swapped"
    if addr.lower() != account:
        return f"HL_MAINNET_ADDRESS in the env file ({short(addr)}) is not the account entered in the server's app ({short(account)})"
    signer = agent_of(key)
    if signer is None:
        return "HL_MAINNET_AGENT_KEY in the env file is not a private key"
    if signer == account:
        return "the key in the env file is the ACCOUNT'S OWN key, which can withdraw: take it off this server now and use an API wallet's key"
    if signer != agent:
        return f"the key in the env file belongs to {short(signer)}, and the server's app checks API wallet {short(agent)}: one of the two is wrong"
    return None


def _arm_time(at: str) -> pd.Timestamp:
    try:
        made = pd.Timestamp(at)
        return made if made.tzinfo else made.tz_localize("UTC")
    except (ValueError, TypeError, OverflowError):
        return pd.NaT


def _boot_time() -> pd.Timestamp:
    try:
        epoch = next(line[6:] for line in BOOT_STAT.read_text(encoding="ascii").splitlines() if line.startswith("btime "))
        # btime is rounded to seconds. Require the first whole second after boot.
        stamp = int(epoch)
        if stamp > 0:
            return pd.Timestamp(stamp + 1, unit="s", tz="UTC")
    except (OSError, StopIteration, ValueError, OverflowError):
        pass
    return pd.NaT


def arm_problem(rec: Optional[dict], pin: dict, host: str, now: pd.Timestamp) -> Tuple[Optional[str], Optional[dict]]:
    """Check the arm's origin. Return a refusal or a new local pin to save after the boot check."""
    if rec is None:
        return "mainnet is not armed: arm it in the server's app once its readiness list is green", None
    made_on = str(rec.get("host") or "").strip()     # mainnet.arm() records it since 2026-11-17; the loop itself refuses another machine's ARMED
    if made_on and made_on != host:
        return (f"state/mainnet/ARMED was made on {made_on!r} and this is {host!r}: it came with a copy of another machine's state, however "
                "recent it is. Stop and disarm the other loop, check the account, then disarm in the server's app and arm again here"), None
    at = str(rec.get("at") or "")
    if at and pin.get("at") == at:
        if pin.get("host") == host:
            return None, None                        # local identity established at an earlier start
        return (f"this ARMED was accepted on host {pin.get('host')!r} and this is {host!r}. If this server replaces that one and that one is "
                f"stopped for good, set APEX_HOST_ID={pin.get('host')} in deploy/.env; otherwise disarm here and arm again"), None
    age = (now - _arm_time(at)).total_seconds()
    if 0.0 <= age <= FRESH_S:
        return None, {"at": at, "host": host, "seen": now.isoformat(timespec="seconds")}
    return ("state/mainnet/ARMED was not made on this server (it carries no pin and is not from the last "
            f"{FRESH_S / 60:.0f} minutes), so it may have come with a copy of the PC's state. Stop and disarm the other loop, check the "
            "account, then disarm in the server's app and arm again here"), None


def mark_key(why: Optional[str], cfg: dict, host: str, now: pd.Timestamp) -> None:
    """state/mainnet/server_key.json while the key check passes, gone while it does not. Rewritten only when what it says changes."""
    if why is not None:
        KEY_OK.unlink(missing_ok=True)
        return
    want = {"ok": True, "host": host, "agent_address": str(cfg.get("agent_address") or "").lower()}
    have = _load(KEY_OK)
    if {k: have.get(k) for k in want} != want:
        _save(KEY_OK, {**want, "checked": now.isoformat(timespec="seconds")})


def step(env: Mapping[str, str], host: str, now: pd.Timestamp) -> Tuple[Optional[str], bool]:
    """Return the reason to wait or to start close-only, and whether close-only is allowed."""
    why = mn.host_problem(env) or mn.bad_host(host)  # unnamed in a container, or the old shared default: the loop would refuse it at its first pass
    if why is not None:
        return why, False
    cfg = mn.config()
    why = key_problem(env, cfg)
    mark_key(why, cfg, host, now)
    if why is not None:
        return why, False
    rec = mn.armed()
    why, pin = arm_problem(rec, _load(PIN), host, now)
    if why is not None:
        return why, False
    made = _arm_time(str(rec.get("at") or ""))
    if not (_boot_time() <= made <= now and now - made <= MAX_ARM_AGE):
        return ("the signed ARMED timestamp could not be verified as current-boot and within the last 24 hours. "
                "To resume openings, re-confirm by disarming and arming in the app on this boot, then restart the mainnet service. "
                "To keep it off after a restore, revoke the API wallet on Hyperliquid"), True
    if pin is not None:
        _save(PIN, pin)
    return None, False


def host_id(env: Mapping[str, str]) -> str:
    return env.get("APEX_HOST_ID", "").strip() or socket.gethostname()


def main(argv=None) -> int:
    host = host_id(os.environ)
    said = None
    while True:
        now = pd.Timestamp.now(tz="UTC")
        why, close_only = step(os.environ, host, now)
        if close_only:
            print(now.isoformat(timespec="seconds"), "mainnet starting close-only:", why, flush=True)
            break
        if why is None:
            break
        if why != said:                              # each reason once, not every POLL_S
            print(now.isoformat(timespec="seconds"), "mainnet start is waiting:", why, flush=True)
            said = why
        time.sleep(POLL_S)
    command = [sys.executable, "-m", "apex.live.mainnet", "--loop"]
    if close_only:
        command.append("--close-only")
    else:
        print(pd.Timestamp.now(tz="UTC").isoformat(timespec="seconds"), f"armed on {host}: starting the mainnet loop", flush=True)
    os.execv(sys.executable, command)
    return 0                                         # reached only when a test replaces execv


if __name__ == "__main__":
    raise SystemExit(main())
