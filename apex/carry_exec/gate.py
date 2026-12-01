"""Where the pair executor may send orders, the names of the keys it reads, and the owner's production gate.

LIVE_ORDER_CAPABLE is False in this build, and that is literally true: the Binance client refuses any REST or WS host but the spot
testnet's, and the HL leg refuses any host but the HL testnet's, unless production_open() is True, which needs the constant.

Production gate (docs/design/bn_hl_pair_executor.md section 9). Everything owner-armed production needs is here and tested; the last
step, flipping the constant, stays the owner's Lane B promotion (it also registers the runner as a live entry point in
tests/test_live_reachability.py). Disarmed by default, in this order:
  1. production_grant() refuses without the --production flag, with a proxy set, without APEX_HOST_ID or the production keys (names),
     and in any build whose LIVE_ORDER_CAPABLE is not True.
  2. Production hosts (production_open) need the promoted build AND a grant issued in this process by production_grant().
  3. Openings need BOTH the owner-signed ARMED record (Ed25519 over the canonical payload, by a key pinned in OWNER_ARMING_KEYS; empty
     in this build, so no record verifies) AND the env opt-in OPT_IN_ENV == OPT_IN_VALUE. Either one missing, stale, unsigned or wrong:
     a reduce-only grant. Reductions, unwinds and FLATTEN are never blocked (AGENTS.md).
  4. Caps: the ARMED stage caps the book (pilot 5,000 USDC on Day 1, ceiling 30,000); nothing passes PRODUCTION_HARD_CAP_USDC.
  5. executor.check_caps keeps production configs at least this tight: each venue's margin <= MAX_VENUE_MARGIN_FRAC (independent, no
     netting), the HL funding stop <= HL_FUNDING_STOP_PER_H, the GREEN/AMBER/RED/BLACK margin defense at 4/3/2 sigma or tighter, and
     the whole multi-coin book's gross notional <= MAX_PORTFOLIO_LEVERAGE x its equity (engine.portfolio_lev_cap: 1x even when unset).

Keys: only their NAMES are here. Values are read from the process environment at start, kept in memory, never written or logged.
"""
from __future__ import annotations

import base64
import datetime as _dt
import json
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "TESTNET_ONLY"

TESTNET, PRODUCTION = "testnet", "production"

BN_TESTNET_REST = "https://testnet.binance.vision"
BN_PRODUCTION_REST = "https://api.binance.com"
BN_TESTNET_WS_API = "wss://ws-api.testnet.binance.vision/ws-api/v3"
BN_PRODUCTION_WS_API = "wss://ws-api.binance.com:443/ws-api/v3"
BN_TESTNET_STREAM = "wss://stream.testnet.binance.vision/stream"           # public market data (depth, bookTicker)
BN_PRODUCTION_STREAM = "wss://stream.binance.com:9443/stream"
HL_TESTNET_HOST = "api.hyperliquid-testnet.xyz"
HL_PRODUCTION_HOST = "api.hyperliquid.xyz"
HL_TESTNET_WS = f"wss://{HL_TESTNET_HOST}/ws"
HL_PRODUCTION_WS = f"wss://{HL_PRODUCTION_HOST}/ws"

TESTNET_HARD_CAP_USDC = Decimal("20000")
PILOT_CAP_USDC = Decimal("5000")              # Day-1 pilot
CEILING_CAP_USDC = Decimal("30000")           # the ceiling an ARMED record can grant
PRODUCTION_HARD_CAP_USDC = Decimal("100000")  # nothing, config or ARMED, passes this
STAGE_CAPS: Dict[str, Decimal] = {"pilot": PILOT_CAP_USDC, "ceiling": CEILING_CAP_USDC}
MAX_VENUE_MARGIN_FRAC = Decimal("0.80")       # per venue, independent (docs/TOMORROW_GOLIVE_MASTER_LAUNCHBOOK.md: MAX_VENUE_MARGIN_PCT)
HL_FUNDING_STOP_PER_H = Decimal("0.004")      # 0.40 %/h: a short paying this closes (GROUND_TRUTH 1, stack_exec.EMERGENCY_RATE)
MAX_PORTFOLIO_LEVERAGE = Decimal("1")         # production: spot + perp gross of every coin <= 1x the book's equity on both venues
ARMED_MAX_AGE_D = 7

OPT_IN_ENV = "APEX_CARRY_EXEC_PRODUCTION_OPT_IN"
OPT_IN_VALUE = "ARM_REAL_MONEY_CARRY_EXEC"
# The owner's Ed25519 PUBLIC keys (64 hex chars, raw 32 bytes) that may sign an ARMED record. Public keys are not secrets; pinning one
# is part of the owner's Lane B promotion. Empty in this build: no ARMED record verifies, so every grant would be reduce-only.
OWNER_ARMING_KEYS: Tuple[str, ...] = ()
ARMED_DOMAIN = b"apex.carry_exec.ARMED.v1\n"
ARMED_FIELDS = ("by", "at", "host", "stage", "cap_usdc", "pair_cap_usdc")

ENV_KEYS: Dict[str, Dict[str, str]] = {
    TESTNET: {"bn_key": "APEX_BN_TESTNET_API_KEY", "bn_secret": "APEX_BN_TESTNET_API_SECRET",
              "bn_ed25519": "APEX_BN_TESTNET_ED25519_KEY_FILE",
              "hl_address": "APEX_PAIR_HL_TESTNET_ADDRESS", "hl_key": "APEX_PAIR_HL_TESTNET_KEY"},
    PRODUCTION: {"bn_key": "APEX_BN_API_KEY", "bn_secret": "APEX_BN_API_SECRET", "bn_ed25519": "APEX_BN_ED25519_KEY_FILE",
                 "hl_address": "APEX_PAIR_HL_ADDRESS", "hl_key": "APEX_PAIR_HL_AGENT_KEY"},
}


class GateRefused(RuntimeError):
    """A start or an order the gate does not allow. The message names the check, never a key's value."""


# The grant production_grant() issued in this process (None: no production host is reachable, whatever the build).
_RUNTIME: Dict[str, Any] = {"grant": None}


def build_promoted() -> bool:
    """The build constant: True only after the owner's Lane B promotion."""
    return LIVE_ORDER_CAPABLE is True


def production_open() -> bool:
    """Production hosts: a promoted build AND a grant issued in this process (the --production flag, host, keys and no proxy checked)."""
    return build_promoted() and _RUNTIME.get("grant") is not None


def reset_runtime() -> None:
    _RUNTIME["grant"] = None


def _origin(url: str) -> Optional[tuple]:
    if not isinstance(url, str) or any(c.isspace() for c in url):
        return None
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        return None
    if u.username or u.password or u.query or u.fragment:
        return None
    return u.scheme, (u.hostname or "").lower(), port, u.path.rstrip("/")


def bn_rest_allowed(url: str) -> bool:
    """The Binance spot REST base: the testnet always; api.binance.com only through an open production gate."""
    o = _origin(url)
    if o is None or o[0] != "https" or o[2] not in (None, 443) or o[3] != "":
        return False
    if o[1] == "testnet.binance.vision":
        return True
    return o[1] == "api.binance.com" and production_open()


def bn_ws_allowed(url: str) -> bool:
    """The Binance WS API v3 (orders, user-data stream)."""
    o = _origin(url)
    if o is None or o[0] != "wss" or o[3] != "/ws-api/v3":
        return False
    if o[1] == "ws-api.testnet.binance.vision" and o[2] in (None, 443):
        return True
    return o[1] == "ws-api.binance.com" and o[2] in (None, 443, 9443) and production_open()


def bn_stream_allowed(url: str) -> bool:
    """The Binance spot market-data stream base (combined streams, /stream). Public data only; production through the gate all the same."""
    o = _origin(url)
    if o is None or o[0] != "wss" or o[3] != "/stream" or o[2] not in (None, 443, 9443):
        return False
    if o[1] == "stream.testnet.binance.vision":
        return True
    return o[1] == "stream.binance.com" and production_open()


def hl_host_allowed(host: str) -> bool:
    h = str(host or "").lower()
    if h == HL_TESTNET_HOST:
        return True
    return h == HL_PRODUCTION_HOST and production_open()


def hl_ws_allowed(url: str) -> bool:
    """The Hyperliquid WebSocket (l2Book subscriptions)."""
    o = _origin(url)
    if o is None or o[0] != "wss" or o[3] != "/ws" or o[2] not in (None, 443):
        return False
    return hl_host_allowed(o[1])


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


def opted_in(env: Mapping[str, str]) -> bool:
    """The explicit env opt-in to real-money openings: exactly OPT_IN_VALUE (a truthy '1' or 'yes' is not an opt-in)."""
    return str(env.get(OPT_IN_ENV, "")).strip() == OPT_IN_VALUE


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
    reduce_only: bool             # no valid ARMED record or no opt-in: unwinds and flattens only (reductions are never blocked)
    why: str = ""
    stage: str = ""


# ------------------------------------------------------------------------------------------------ the owner's ARMED record
def armed_payload(rec: Mapping[str, Any]) -> bytes:
    """The exact bytes the owner signs: a domain tag, then the six fields as strings in canonical JSON (sorted keys, no spaces)."""
    body = {k: str(rec[k]) for k in ARMED_FIELDS}
    return ARMED_DOMAIN + json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign_armed(rec: Mapping[str, Any], private_key) -> Dict[str, Any]:
    """The owner's offline step: the record plus "sig" (base64 Ed25519 over armed_payload). private_key: a cryptography
    Ed25519PrivateKey held by the owner, never on the executor's host."""
    out = {k: str(rec[k]) for k in ARMED_FIELDS}
    out["sig"] = base64.b64encode(private_key.sign(armed_payload(out))).decode("ascii")
    return out


def _pinned_keys(keys: Sequence[str]) -> List[bytes]:
    out = []
    for k in keys:
        if not isinstance(k, str) or not re.fullmatch(r"[0-9a-f]{64}", k):
            raise GateRefused("ARMED: a pinned owner key is not 64 lowercase hex characters")
        out.append(bytes.fromhex(k))
    return out


def verify_armed_sig(rec: Mapping[str, Any], keys: Sequence[str]) -> None:
    """Raises GateRefused unless rec["sig"] is a valid Ed25519 signature of armed_payload(rec) by one of the pinned owner keys."""
    raw_keys = _pinned_keys(keys)
    if not raw_keys:
        raise GateRefused("ARMED: no owner arming key is pinned in this build (gate.OWNER_ARMING_KEYS)")
    try:
        sig = base64.b64decode(str(rec.get("sig", "")), validate=True)
    except (ValueError, TypeError):
        raise GateRefused("ARMED: sig is not base64") from None
    if len(sig) != 64:
        raise GateRefused("ARMED: sig is not an Ed25519 signature")
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    payload = armed_payload(rec)
    for raw in raw_keys:
        try:
            Ed25519PublicKey.from_public_bytes(raw).verify(sig, payload)
            return
        except (InvalidSignature, ValueError):
            continue
    raise GateRefused("ARMED: the signature does not verify against any pinned owner key")


def parse_armed(raw: bytes, host_id: str, now_wall_ms: int, keys: Optional[Sequence[str]] = None) -> Dict[str, object]:
    """The owner's ARMED record: {"by", "at" (ISO UTC), "host", "stage" (pilot|ceiling), "cap_usdc", "pair_cap_usdc", "sig"}, signed by a
    pinned owner key. Raises GateRefused on anything else."""
    try:
        rec = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise GateRefused("ARMED: not valid JSON") from None
    if not isinstance(rec, dict):
        raise GateRefused("ARMED: not an object")
    for k in ARMED_FIELDS + ("sig",):
        if k not in rec:
            raise GateRefused(f"ARMED: missing {k}")
    verify_armed_sig(rec, OWNER_ARMING_KEYS if keys is None else keys)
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
    stage = str(rec["stage"])
    if stage not in STAGE_CAPS:
        raise GateRefused(f"ARMED: stage must be one of {sorted(STAGE_CAPS)}")
    cap, pair = _dec(rec["cap_usdc"], "cap_usdc"), _dec(rec["pair_cap_usdc"], "pair_cap_usdc")
    limit = min(STAGE_CAPS[stage], PRODUCTION_HARD_CAP_USDC)
    if cap > limit or pair > cap:
        raise GateRefused(f"ARMED: caps must satisfy pair_cap_usdc <= cap_usdc <= {limit} (stage {stage})")
    return {"by": str(rec["by"]), "at": at.isoformat(), "host": str(rec["host"]), "stage": stage, "cap_usdc": cap, "pair_cap_usdc": pair}


def production_grant(env: Mapping[str, str], state_dir: Path, now_wall_ms: int, flag_production: bool) -> Grant:
    """Every condition for production orders, in order. In this build the last one (LIVE_ORDER_CAPABLE) always refuses. A grant
    issued here opens the production hosts for this process; it is reduce-only unless ARMED verifies AND the env opts in."""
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
    why: List[str] = []
    armed = None
    if not armed_p.exists():
        why.append("no ARMED record")
    else:
        try:
            armed = parse_armed(armed_p.read_bytes(), host, now_wall_ms)
        except GateRefused as e:
            why.append(str(e))
    if not opted_in(env):
        why.append(f"{OPT_IN_ENV} is not set to the opt-in phrase")
    if not build_promoted():
        raise GateRefused("this build is testnet-only (gate.LIVE_ORDER_CAPABLE is False); production is the owner's Lane B promotion, "
                          "docs/design/bn_hl_pair_executor.md section 9")
    reason = "; ".join(why) + ": reductions only" if why else ""
    if armed is None:
        g = Grant(PRODUCTION, host, Decimal(0), Decimal(0), "", True, reason)
    else:
        g = Grant(PRODUCTION, host, armed["cap_usdc"], armed["pair_cap_usdc"], str(armed["at"]), bool(why), reason, str(armed["stage"]))
    _RUNTIME["grant"] = g
    return g


def production_readiness() -> Dict[str, Any]:
    """What the status page shows of the gate. Names and counts only."""
    g = _RUNTIME.get("grant")
    return {"build_promoted": build_promoted(), "owner_keys_pinned": len(OWNER_ARMING_KEYS), "production_open": production_open(),
            "grant": None if g is None else {"reduce_only": g.reduce_only, "stage": g.stage, "cap_usdc": str(g.cap_usdc)},
            "pilot_cap_usdc": str(PILOT_CAP_USDC), "ceiling_cap_usdc": str(CEILING_CAP_USDC),
            "hard_cap_usdc": str(PRODUCTION_HARD_CAP_USDC), "max_venue_margin_frac": str(MAX_VENUE_MARGIN_FRAC),
            "hl_funding_stop_per_h": str(HL_FUNDING_STOP_PER_H), "max_portfolio_leverage": str(MAX_PORTFOLIO_LEVERAGE)}


def testnet_check(env: Mapping[str, str]) -> None:
    """A testnet start: no proxy, and the testnet keys present (by name)."""
    refuse_proxies(env)
    miss = missing_keys(env, TESTNET)
    if miss:
        raise GateRefused("testnet keys missing from the environment: " + ", ".join(miss))
