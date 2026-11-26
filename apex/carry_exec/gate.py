"""Where the pair executor may send orders, the names of the keys it reads, and the owner's production gate.

LIVE_ORDER_CAPABLE is False in this build, and that is literally true: the Binance client refuses any REST or WS host but the spot
testnet's, and the HL leg refuses any host but the HL testnet's, unless production_open() is True, which it is only when the constant is.
Everything else production needs is checked by production_grant() and tested, so the owner's promotion (a Lane B change that registers
the runner as a live entry point and flips the constant, docs/design/bn_hl_pair_executor.md section 9) changes nothing but that.

Keys: only their NAMES are here. Values are read from the process environment at start, kept in memory, never written or logged.
"""
from __future__ import annotations

import datetime as _dt
import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Dict, List, Mapping, Optional
from urllib.parse import urlsplit

LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "TESTNET_ONLY"

TESTNET, PRODUCTION = "testnet", "production"

BN_TESTNET_REST = "https://testnet.binance.vision"
BN_PRODUCTION_REST = "https://api.binance.com"
BN_TESTNET_WS_API = "wss://ws-api.testnet.binance.vision/ws-api/v3"
BN_PRODUCTION_WS_API = "wss://ws-api.binance.com:443/ws-api/v3"
HL_TESTNET_HOST = "api.hyperliquid-testnet.xyz"
HL_PRODUCTION_HOST = "api.hyperliquid.xyz"

TESTNET_HARD_CAP_USDC = Decimal("20000")
PRODUCTION_HARD_CAP_USDC = Decimal("100000")
ARMED_MAX_AGE_D = 7

ENV_KEYS: Dict[str, Dict[str, str]] = {
    TESTNET: {"bn_key": "APEX_BN_TESTNET_API_KEY", "bn_secret": "APEX_BN_TESTNET_API_SECRET",
              "bn_ed25519": "APEX_BN_TESTNET_ED25519_KEY_FILE",
              "hl_address": "APEX_PAIR_HL_TESTNET_ADDRESS", "hl_key": "APEX_PAIR_HL_TESTNET_KEY"},
    PRODUCTION: {"bn_key": "APEX_BN_API_KEY", "bn_secret": "APEX_BN_API_SECRET", "bn_ed25519": "APEX_BN_ED25519_KEY_FILE",
                 "hl_address": "APEX_PAIR_HL_ADDRESS", "hl_key": "APEX_PAIR_HL_AGENT_KEY"},
}


class GateRefused(RuntimeError):
    """A start or an order the gate does not allow. The message names the check, never a key's value."""


def production_open() -> bool:
    return LIVE_ORDER_CAPABLE is True


def _origin(url: str) -> Optional[tuple]:
    if not isinstance(url, str) or any(c.isspace() for c in url):
        return None
    try:
        u = urlsplit(url)
    except ValueError:
        return None
    if u.username or u.password or u.query or u.fragment:
        return None
    return u.scheme, (u.hostname or "").lower(), u.port, u.path.rstrip("/")


def bn_rest_allowed(url: str) -> bool:
    """The Binance spot REST base: the testnet always; api.binance.com only through an open production gate."""
    o = _origin(url)
    if o is None or o[0] != "https" or o[2] not in (None, 443) or o[3] != "":
        return False
    if o[1] == "testnet.binance.vision":
        return True
    return o[1] == "api.binance.com" and production_open()


def bn_ws_allowed(url: str) -> bool:
    o = _origin(url)
    if o is None or o[0] != "wss" or o[3] != "/ws-api/v3":
        return False
    if o[1] == "ws-api.testnet.binance.vision" and o[2] in (None, 443):
        return True
    return o[1] == "ws-api.binance.com" and o[2] in (None, 443, 9443) and production_open()


def hl_host_allowed(host: str) -> bool:
    h = str(host or "").lower()
    if h == HL_TESTNET_HOST:
        return True
    return h == HL_PRODUCTION_HOST and production_open()


def refuse_proxies(env: Mapping[str, str]) -> None:
    """ARCHITECTURE section 9: no proxy, ever. A set *_PROXY variable refuses the start rather than being ignored silently."""
    bad = sorted(k for k, v in env.items() if k.upper().endswith("_PROXY") and str(v).strip())
    if bad:
        raise GateRefused(f"proxy variables are set ({', '.join(bad)}): the executor never routes venue traffic through a proxy")


def missing_keys(env: Mapping[str, str], which: str) -> List[str]:
    """Names of the keys a start needs that the environment does not carry (presence only; values are not inspected)."""
    k = ENV_KEYS[which]
    miss = [k[n] for n in ("bn_key", "hl_address", "hl_key") if not str(env.get(k[n], "")).strip()]
    if not str(env.get(k["bn_secret"], "")).strip() and not str(env.get(k["bn_ed25519"], "")).strip():
        miss.append(f"{k['bn_secret']} or {k['bn_ed25519']}")
    return miss


def _dec(x, what: str) -> Decimal:
    try:
        d = Decimal(str(x))
    except (InvalidOperation, ValueError):
        raise GateRefused(f"ARMED: {what} is not a number") from None
    if not d.is_finite() or d <= 0:
        raise GateRefused(f"ARMED: {what} must be a positive number")
    return d


@dataclass(frozen=True)
class Grant:
    env: str
    host: str
    cap_usdc: Decimal
    pair_cap_usdc: Decimal
    armed_at: str
    reduce_only: bool             # no valid ARMED record: unwinds and flattens only (reductions are never blocked)
    why: str = ""


def parse_armed(raw: bytes, host_id: str, now_wall_ms: int) -> Dict[str, object]:
    """The owner's ARMED record: {"by", "at" (ISO UTC), "host", "cap_usdc", "pair_cap_usdc"}. Raises GateRefused on anything else."""
    try:
        rec = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise GateRefused("ARMED: not valid JSON") from None
    if not isinstance(rec, dict):
        raise GateRefused("ARMED: not an object")
    for k in ("by", "at", "host", "cap_usdc", "pair_cap_usdc"):
        if k not in rec:
            raise GateRefused(f"ARMED: missing {k}")
    if str(rec["host"]) != str(host_id):
        raise GateRefused(f"ARMED: armed for host {rec['host']!r}, this host is {host_id!r}")
    try:
        at = _dt.datetime.fromisoformat(str(rec["at"]).replace("Z", "+00:00"))
    except ValueError:
        raise GateRefused("ARMED: 'at' is not an ISO time") from None
    if at.tzinfo is None:
        at = at.replace(tzinfo=_dt.timezone.utc)
    age_d = (now_wall_ms / 1000.0 - at.timestamp()) / 86400.0
    if age_d < -1 / 24:
        raise GateRefused("ARMED: 'at' is in the future")
    if age_d > ARMED_MAX_AGE_D:
        raise GateRefused(f"ARMED: older than {ARMED_MAX_AGE_D} days; the owner arms again")
    cap, pair = _dec(rec["cap_usdc"], "cap_usdc"), _dec(rec["pair_cap_usdc"], "pair_cap_usdc")
    if cap > PRODUCTION_HARD_CAP_USDC or pair > cap:
        raise GateRefused(f"ARMED: caps must satisfy pair_cap_usdc <= cap_usdc <= {PRODUCTION_HARD_CAP_USDC}")
    return {"by": str(rec["by"]), "at": at.isoformat(), "host": str(rec["host"]), "cap_usdc": cap, "pair_cap_usdc": pair}


def production_grant(env: Mapping[str, str], state_dir: Path, now_wall_ms: int, flag_production: bool) -> Grant:
    """Every condition for production orders, in order. In this build the last one (LIVE_ORDER_CAPABLE) always refuses."""
    if not flag_production:
        raise GateRefused("production needs the explicit --production flag")
    refuse_proxies(env)
    host = str(env.get("APEX_HOST_ID", "")).strip()
    if not host:
        raise GateRefused("production needs APEX_HOST_ID (the arming names the host)")
    miss = missing_keys(env, PRODUCTION)
    if miss:
        raise GateRefused("production keys missing from the environment: " + ", ".join(miss))
    armed_p = Path(state_dir) / "ARMED"
    reduce_only, why, armed = False, "", None
    if not armed_p.exists():
        reduce_only, why = True, "no ARMED record: reductions only"
    else:
        try:
            armed = parse_armed(armed_p.read_bytes(), host, now_wall_ms)
        except GateRefused as e:
            reduce_only, why = True, f"{e}: reductions only"
    if not production_open():
        raise GateRefused("this build is testnet-only (gate.LIVE_ORDER_CAPABLE is False); production is the owner's Lane B promotion, "
                          "docs/design/bn_hl_pair_executor.md section 9")
    if armed is None:
        return Grant(PRODUCTION, host, Decimal(0), Decimal(0), "", True, why)
    return Grant(PRODUCTION, host, armed["cap_usdc"], armed["pair_cap_usdc"], str(armed["at"]), reduce_only, why)


def testnet_check(env: Mapping[str, str]) -> None:
    """A testnet start: no proxy, and the testnet keys present (by name)."""
    refuse_proxies(env)
    miss = missing_keys(env, TESTNET)
    if miss:
        raise GateRefused("testnet keys missing from the environment: " + ", ".join(miss))
