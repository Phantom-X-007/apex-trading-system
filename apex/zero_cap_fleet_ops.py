"""Read-only fleet telemetry, public RPC identity checks and treasury reconciliation."""

import hashlib
import json
import math
import os
import re
import stat
import time
from datetime import datetime, timezone
from decimal import Context, Decimal, ROUND_DOWN, localcontext
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "READONLY_OPS_FLEET_AUDIT"
SCHEMA = "apex.zero_cap_fleet_ops.v1"

CHAIN_SPECS = {
    "hyperevm": {"name": "HyperEVM", "chain_id": 999, "native_symbol": "HYPE",
                 "min_gas_floor_native": Decimal("0.15"), "role": "Monday Track 1 primary",
                 "public_rpc": "https://rpc.hyperliquid.xyz/evm"},
    "avalanche": {"name": "Avalanche C-Chain", "chain_id": 43114, "native_symbol": "AVAX",
                  "min_gas_floor_native": Decimal("0.50"), "role": "Week 2",
                  "public_rpc": "https://api.avax.network/ext/bc/C/rpc"},
    "xlayer": {"name": "X Layer", "chain_id": 196, "native_symbol": "OKB",
               "min_gas_floor_native": Decimal("0.10"), "role": "Week 2",
               "public_rpc": "https://rpc.xlayer.tech"},
    "sui": {"name": "Sui Mainnet", "chain_id": "35834a8a", "native_symbol": "SUI",
            "min_gas_floor_native": Decimal("1.00"), "role": "Week 2 zero-contract PTB",
            "public_rpc": None},
    "flare": {"name": "Flare", "chain_id": 14, "native_symbol": "FLR",
              "min_gas_floor_native": Decimal("250"), "role": "Week 3",
              "public_rpc": "https://flare-api.flare.network/ext/C/rpc"},
    "plasma": {"name": "Plasma", "chain_id": 9745, "native_symbol": "XPL",
               "min_gas_floor_native": None, "role": "Week 3 passive crash watchdog only",
               "public_rpc": "https://rpc.plasma.to"},
    "base": {"name": "Base", "chain_id": 8453, "native_symbol": "ETH",
             "min_gas_floor_native": None, "role": "Avantis, Uniswap Firepit and keepers",
             "public_rpc": "https://mainnet.base.org"},
    "ethereum": {"name": "Ethereum", "chain_id": 1, "native_symbol": "ETH",
                 "min_gas_floor_native": None, "role": "Curve PegKeeperV2, Sky Dog.bark and Clipper.redo, Uniswap Firepit",
                 "public_rpc": "https://ethereum-rpc.publicnode.com"},
}

# Logical sleeves may share a runner's emergency stop. Each sleeve needs its own telemetry.
BOT_FILES = {
    "hyperevm_mev": ("mev_bot", "keeper_status.json", "breaker_state.json"),
    "felix_cdp": ("mev_bot", "felix_status.json", "felix_breaker_state.json"),
    "multichain_evm": ("mev_bot", "multichain_status.json", "multichain_breaker_state.json"),
    "sui_ptb": ("sui_mev_bot", "keeper_status.json", "breaker_state.json"),
    "evm_keepers": ("keepers_evm", "keeper_status.json", "breaker_state.json"),
    "evm_hidden_edges": ("evm_hidden_edges_bot", "keeper_status.json", "breaker_state.json"),
}

_ZERO = Decimal(0)
_MATH = Context(prec=128, rounding=ROUND_DOWN)
_HOUR_MS = 3_600_000
_MAX_JSON_BYTES = 8 * 1024 * 1024
_UTC_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_URL = re.compile(r"""(?:https?|wss?|wss?\+https?)://[^\s<>"'\x60\\]+""", re.IGNORECASE)
_CREDENTIAL = re.compile(
    r"""(?i)(\b(?:api[-_]?key|(?:access[-_]?)?token|auth(?:orization)?|secret|password)\s*=\s*)(?:"[^"]*"|'[^']*'|[^\s&#,;]+)"""
)
_PROVIDER_DOMAINS = (
    "quiknode.pro", "quicknode.com", "alchemy.com", "alchemyapi.io", "infura.io",
    "helius-rpc.com", "helius.xyz", "blastapi.io", "ankr.com",
)
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}")


def redact_url(text: str) -> str:
    """Keep URL origins only and collapse private provider hostnames to their domain."""
    def origin(match):
        try:
            parts = urlsplit(match[0])
            host = parts.hostname
            port = parts.port
            if not host or not re.fullmatch(r"[a-zA-Z0-9.:-]+", host):
                return "[redacted-url]"
        except ValueError:
            return "[redacted-url]"
        for domain in _PROVIDER_DOMAINS:
            if host == domain or host.endswith("." + domain):
                host = domain
                break
        if ":" in host:
            host = f"[{host}]"
        return f"{parts.scheme}://{host}" + (f":{port}" if port is not None else "")

    return _CREDENTIAL.sub(r"\1[redacted]", _URL.sub(origin, text))


def default_bot_specs(root):
    """Paths from the fleet's repository root, with the shared EVM HALT expanded per sleeve."""
    specs = []
    for bot_id, (directory, status, breaker) in BOT_FILES.items():
        base = Path(root) / "state" / "paper" / directory
        specs.append({"bot_id": bot_id, "status_path": base / status,
                      "breaker_path": base / breaker, "halt_path": base / "HALT"})
    return specs


def _decimal(value, field, *, signed=False):
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, str)):
        raise ValueError(f"{field} requires a decimal string or integer")
    if isinstance(value, str) and not re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", value):
        raise ValueError(f"{field} requires a finite decimal")
    result = Decimal(value)
    # These bounds cover 256-bit wei after conversion and keep exponent expansion bounded.
    if (not result.is_finite() or (not signed and result < 0)
            or result.adjusted() > 78 or result.as_tuple().exponent < -40):
        raise ValueError(f"{field} is outside the supported decimal range")
    return result


def _integer(value, field, *, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError(f"{field} requires an integer >= {minimum}")
    return value


def _label(value, field):
    if not isinstance(value, str) or not _LABEL.fullmatch(value):
        raise ValueError(f"Invalid {field}")
    return value


def _decimal_text(value):
    if not isinstance(value, Decimal) or not value.is_finite():
        raise TypeError("Expected a finite Decimal")
    if not value:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def canonical_json(data):
    """Canonical UTF-8 JSON with Decimal values represented by exact strings."""
    return json.dumps(data, default=_decimal_text, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False)


def _sha256(data):
    return hashlib.sha256(canonical_json(data).encode("utf-8")).hexdigest()


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(_value):
    raise ValueError("Non-finite JSON value")


def _read_state(path):
    path = Path(os.path.abspath(path))
    if path.suffix != ".json" or path.resolve() != path:
        raise ValueError("Expected a regular JSON file")
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("Expected a regular JSON file")
    with path.open("rb") as handle:
        raw = handle.read(_MAX_JSON_BYTES + 1)
        mtime_ms = os.fstat(handle.fileno()).st_mtime_ns // 1_000_000
    if len(raw) > _MAX_JSON_BYTES:
        raise ValueError("JSON file too large")
    return json.loads(raw, object_pairs_hook=_object, parse_constant=_reject_constant), mtime_ms


def read_fleet_json(path):
    """Read a regular JSON data export with duplicate keys and non-finite numbers rejected."""
    return _read_state(path)[0]


# Owner-sealed MEV launch kit. Same dynamic policy as apex/mev_ops_telemetry.py: the file set may
# grow across reseals (>= 15 files, count self-declared and cross-checked), but the compiled
# executor bytecode stays pinned and every listed file must still hash to its sealed value.
LAUNCH_LOCK_PATH = Path("mev_bot/launch_lock.json")
LAUNCH_LOCK_SCHEMA = "APEX_MEV_LAUNCH_LOCK_V2"
LAUNCH_LOCK_MIN_FILES = 15
LAUNCH_LOCK_BYTECODE_SHA256 = "776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642"
_LAUNCH_ARTIFACT_PATH = Path("mev_bot/artifacts/ApexAtomicFlashExecutor.json")
_LAUNCH_REQUIRED_FILE = "contracts/ApexAtomicFlashExecutor.sol"
_LAUNCH_MAX_LOCK_BYTES = 64 * 1024
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
# Sealed files live under these two directories only; this keeps an injected manifest from
# steering the audit at .env, absolute paths, drive letters or parent-directory traversal.
_LAUNCH_PATH = re.compile(r"(?:mev_bot|contracts)(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)+")


def _sealed_bytes(root, relative, *, limit=16 * 1024 * 1024):
    path = Path(root) / relative
    if path.resolve() != path or not path.is_file():
        raise ValueError("Sealed path is missing or aliased")
    with path.open("rb") as handle:
        content = handle.read(limit + 1)
    if len(content) > limit:
        raise ValueError("Oversized sealed file")
    return content.replace(b"\r\n", b"\n")


def _valid_launch_manifest(manifest):
    """Strict structural check of the sealed manifest before any listed path is opened."""
    if not isinstance(manifest, dict) or manifest.get("schema") != LAUNCH_LOCK_SCHEMA:
        return "UNRECOGNIZED_LAUNCH_SEAL"
    files = manifest.get("files")
    count = manifest.get("lockedFileCount")
    if not isinstance(files, dict) or type(count) is not int or count != len(files):
        return "LAUNCH_SEAL_COUNT_MISMATCH"
    if len(files) < LAUNCH_LOCK_MIN_FILES or _LAUNCH_REQUIRED_FILE not in files:
        return "LAUNCH_SEAL_COUNT_MISMATCH"
    if manifest.get("expectedBytecodeSha256") != LAUNCH_LOCK_BYTECODE_SHA256:
        return "LAUNCH_SEAL_BYTECODE_MISMATCH"
    for path, digest in files.items():
        if (not isinstance(path, str) or not isinstance(digest, str)
                or not _LAUNCH_PATH.fullmatch(path) or ".." in path.split("/")
                or not _SHA256_HEX.fullmatch(digest)):
            return "LAUNCH_SEAL_INVALID_ENTRY"
    return None


def audit_launch_lock(root):
    """Verify mev_bot/launch_lock.json and every sealed file it lists. Read-only, fails closed."""
    state = {"status": "INVALID", "checked_files": 0, "artifact": "UNCHECKED"}
    try:
        raw = _sealed_bytes(root, LAUNCH_LOCK_PATH, limit=_LAUNCH_MAX_LOCK_BYTES)
        manifest = json.loads(raw, object_pairs_hook=_object, parse_constant=_reject_constant)
        problem = _valid_launch_manifest(manifest)
        if problem is not None:
            return state | {"code": problem}
        for path, expected in sorted(manifest["files"].items()):
            if hashlib.sha256(_sealed_bytes(root, path)).hexdigest() != expected:
                return state | {"code": "SEALED_FILE_HASH_MISMATCH", "file": path}
            state["checked_files"] += 1
        artifact_path = Path(root) / _LAUNCH_ARTIFACT_PATH
        if artifact_path.exists() or artifact_path.is_symlink():
            bytecode = read_fleet_json(artifact_path)["bytecode"]
            if hashlib.sha256(bytecode.encode()).hexdigest() != manifest["expectedBytecodeSha256"]:
                return state | {"code": "ARTIFACT_HASH_MISMATCH", "artifact": "INVALID"}
            state["artifact"] = "VERIFIED"
        else:
            state["artifact"] = "MISSING"
        return state | {"status": "VERIFIED"}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return state | {"code": "LAUNCH_KIT_UNREADABLE"}


def _timestamp(value):
    if not isinstance(value, str):
        raise ValueError("Expected UTC heartbeat")
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() != timezone.utc.utcoffset(None):
        raise ValueError("Expected UTC heartbeat")
    offset = stamp - _UTC_EPOCH
    return offset.days * 86_400_000 + offset.seconds * 1000 + offset.microseconds // 1000


def _legacy_breaker(status, breaker, now_ms):
    """Use the keeper's individual revert receipts for the one-hour aggregate."""
    policy = status["breakerPolicy"]
    detail = status["breakerDetail"]
    seconds = _integer(policy["revertWindowS"], "revertWindowS", minimum=3600)
    limit = _decimal(policy["maxRollingRevertGasUsd"], "rolling revert gas limit")
    _decimal(breaker["dailyGasWei"], "dailyGasWei")
    cooldown_until = _integer(breaker["cooldownUntil"], "cooldownUntil")
    streak = _integer(breaker["consecutiveReverts"], "consecutiveReverts")
    tripped = breaker["tripped"]
    if tripped is not None and (not isinstance(tripped, str) or not tripped):
        raise ValueError("Invalid persisted breaker trip")
    if type(breaker["haltWritten"]) is not bool or streak != _integer(
        detail["consecutiveReverts"], "consecutiveReverts"
    ):
        raise ValueError("Inconsistent breaker state")
    if detail["corrupt"] or detail["persistError"]:
        raise ValueError("Keeper reported a breaker persistence error")
    if not isinstance(breaker["revertWindow"], list):
        raise ValueError("Expected revert receipts")
    rolling, policy_burn = _ZERO, _ZERO
    for receipt in breaker["revertWindow"]:
        age = now_ms - _integer(receipt["t"], "revert timestamp")
        if age < 0:
            raise ValueError("Future revert receipt")
        if age <= seconds * 1000:
            cost = _decimal(receipt["usd"], "revert receipt USD")
            policy_burn += cost
            if age <= _HOUR_MS:
                rolling += cost
    gate = status["breaker"]
    if not isinstance(gate, str) or not gate:
        raise ValueError("Invalid status breaker gate")
    blocked = tripped is not None or gate != "OK" or cooldown_until > now_ms
    return rolling, policy_burn, limit, streak, blocked


def audit_bot_health(bot_id, status_path, halt_path, breaker_path, *, now_ms, max_stale_ms=120_000):
    """Read a normalized status/breaker pair or the sealed HyperEVM keeper format."""
    _label(bot_id, "bot ID")
    _integer(now_ms, "now_ms")
    _integer(max_stale_ms, "max_stale_ms")
    halt_path = Path(halt_path)
    result = {
        "bot_id": bot_id, "halt_path": str(halt_path), "alerts": [],
        "rolling_revert_gas_usd_1h": None, "rolling_revert_gas_limit_usd": None,
        "consecutive_reverts": None, "operator_balance_native": None,
        "runway_hours": None, "runway_days": None,
    }

    def finish(state, *alerts):
        return result | {"state": state, "alerts": [*result["alerts"], *alerts]}

    try:
        halt_path.lstat()
        halted = True
        result["alerts"].append("HALT_FILE_PRESENT")
    except FileNotFoundError:
        halted = False
    except OSError:
        return finish("CORRUPT", "HALT_PATH_UNREADABLE")

    try:
        status, _ = _read_state(status_path)
        breaker, breaker_mtime = _read_state(breaker_path)
        if not isinstance(status, dict) or not isinstance(breaker, dict):
            raise ValueError("Expected telemetry objects")
        legacy = "heartbeat_ms" not in status and bot_id == "hyperevm_mev"
        if legacy and breaker.get("schema") != "APEX_MEV_BREAKER_V2":
            raise ValueError("Invalid keeper breaker schema")
        heartbeat = _timestamp(status["asOfUtc"]) if legacy else _integer(status["heartbeat_ms"], "heartbeat_ms")
        updated = breaker_mtime if legacy else _integer(breaker["updated_ms"], "updated_ms")
        ages = (now_ms - heartbeat, now_ms - updated)
        if min(ages) < 0 or heartbeat < 0:
            raise ValueError("Future or invalid telemetry timestamp")
        if max(ages) > max_stale_ms:
            return finish("HALTED" if halted else "STALE", "TELEMETRY_STALE")
        mode = status["mode"]
        if mode not in ("DRY_RUN", "LIVE", "DRY_RUN_VIRTUAL_EXECUTOR", "DRY_RUN_WS_KEEPER", "LIVE_ARMED_ATOMIC"):
            raise ValueError("Unknown runner mode")
        live = mode in ("LIVE", "LIVE_ARMED_ATOMIC")
        if legacy and status["armed"] is not live:
            raise ValueError("Keeper mode and armed status disagree")
        chain = CHAIN_SPECS["hyperevm" if legacy else status["chain"]]
        if live and chain["chain_id"] == 9745:
            halted = True
            result["alerts"].append("PLASMA_PASSIVE_ONLY")
        with localcontext(_MATH):
            if legacy:
                rolling, policy_burn, limit, streak, blocked = _legacy_breaker(status, breaker, now_ms)
            else:
                rolling = policy_burn = _decimal(breaker["rolling_revert_gas_usd_1h"], "rolling revert gas")
                limit = _decimal(breaker["rolling_revert_gas_limit_usd"], "rolling revert gas limit")
                streak = _integer(breaker["consecutive_reverts"], "consecutive_reverts")
                blocked = breaker["tripped"]
                if type(blocked) is not bool:
                    raise ValueError("Invalid breaker trip flag")
            result.update(rolling_revert_gas_usd_1h=rolling, rolling_revert_gas_limit_usd=limit,
                          consecutive_reverts=streak)
            if blocked:
                halted = True
                result["alerts"].append("BREAKER_BLOCKED")
            if policy_burn > 0 and policy_burn >= limit:
                halted = True
                result["alerts"].append("ROLLING_REVERT_GAS_LIMIT")
            if legacy and "operator_balance_native" not in status and "operator_gas_burn_native_1h" not in status:
                return finish("HALTED" if halted else "CORRUPT", "OPERATOR_RUNWAY_UNAVAILABLE")
            balance = _decimal(status["operator_balance_native"], "operator native balance")
            burn = _decimal(status["operator_gas_burn_native_1h"], "operator native gas burn")
            result["operator_balance_native"] = balance
            if burn:
                result["runway_hours"] = (balance / burn).quantize(Decimal("0.000001"))
                result["runway_days"] = (balance / (burn * 24)).quantize(Decimal("0.000001"))
            floor = chain["min_gas_floor_native"]
            if floor is not None and balance < floor:
                return finish("HALTED", "OPERATOR_GAS_BELOW_FLOOR")
        return finish("HALTED" if halted else "RUNNING_LIVE" if live else "RUNNING_DRY_RUN")
    except FileNotFoundError:
        return finish("HALTED" if halted else "MISSING", "TELEMETRY_MISSING")
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        result["rolling_revert_gas_usd_1h"] = None
        return finish("HALTED" if halted else "CORRUPT", "TELEMETRY_INVALID")


def aggregate_fleet_status(bot_specs, *, now_ms):
    """Fleet precedence is HALTED, DEGRADED, LIVE_ACTIVE, then READY_DRY_RUN."""
    ordered = sorted(bot_specs, key=lambda spec: spec["bot_id"])
    ids = [spec["bot_id"] for spec in ordered]
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate bot ID")
    bots = [audit_bot_health(**spec, now_ms=now_ms) for spec in ordered]
    states = {bot["state"] for bot in bots}
    if "HALTED" in states:
        verdict = "HALTED"
    elif not bots or states & {"STALE", "MISSING", "CORRUPT"}:
        verdict = "DEGRADED"
    else:
        verdict = "LIVE_ACTIVE" if "RUNNING_LIVE" in states else "READY_DRY_RUN"
    burns = [bot["rolling_revert_gas_usd_1h"] for bot in bots]
    with localcontext(_MATH):
        known_burn = sum((burn for burn in burns if burn is not None), _ZERO)
    return {
        "fleet_verdict": verdict, "bots": bots,
        "total_rolling_revert_gas_usd_1h": known_burn if bots and None not in burns else None,
        "known_rolling_revert_gas_usd_1h": known_burn,
        "alerts": ([{"bot_id": bot["bot_id"], "code": code} for bot in bots for code in bot["alerts"]]
                   if bots else [{"bot_id": None, "code": "EMPTY_FLEET"}]),
        "halt_paths": list(dict.fromkeys(bot["halt_path"] for bot in bots)),
    }


_EVENT_AMOUNTS = (
    "gross_profit_usd", "gas_spent_usd", "revert_gas_usd", "swept_to_treasury_usd", "operator_topup_usd",
)
_TOTAL_FIELDS = (*_EVENT_AMOUNTS, "net_profit_usd", "unreconciled_delta_usd")
_EVENT_FIELDS = {"event_id", "chain", "strategy", "treasury_received_usd", *_EVENT_AMOUNTS}


def reconcile_treasury_ledger(events, *, opening_treasury_usd=Decimal("0"),
                              observed_operator_working_capital_usd=None):
    """Hash sorted receipt records and reconcile declared sweeps against treasury credits."""
    opening = _decimal(opening_treasury_usd, "opening_treasury_usd")
    observed = None if observed_operator_working_capital_usd is None else _decimal(
        observed_operator_working_capital_usd, "observed_operator_working_capital_usd"
    )
    entries, groups, seen = [], {}, set()
    totals = dict.fromkeys(_TOTAL_FIELDS, _ZERO)
    all_sweeps_match = True
    with localcontext(_MATH):
        for raw in events:
            if not isinstance(raw, dict) or raw.keys() - _EVENT_FIELDS:
                raise ValueError("Expected treasury event fields")
            event_id = _label(raw.get("event_id"), "event_id")
            if event_id in seen:
                raise ValueError("Duplicate treasury event ID")
            seen.add(event_id)
            chain = _label(raw.get("chain"), "chain")
            strategy = _label(raw.get("strategy"), "strategy")
            amounts = {field: _decimal(raw.get(field, _ZERO), field, signed=field == "gross_profit_usd")
                       for field in _EVENT_AMOUNTS}
            swept = amounts["swept_to_treasury_usd"]
            received = _decimal(raw.get("treasury_received_usd", _ZERO), "treasury_received_usd")
            amounts["net_profit_usd"] = amounts["gross_profit_usd"] - amounts["gas_spent_usd"] - amounts["revert_gas_usd"]
            amounts["unreconciled_delta_usd"] = swept - received
            all_sweeps_match &= swept == received
            row = groups.setdefault((chain, strategy), dict.fromkeys(_TOTAL_FIELDS, _ZERO))
            for field, amount in amounts.items():
                row[field] += amount
                totals[field] += amount
            entries.append({"event_id": event_id, "chain": chain, "strategy": strategy,
                            "treasury_received_usd": received, **amounts})
        expected = opening + totals["net_profit_usd"] - totals["swept_to_treasury_usd"]
        delta = None if observed is None else expected - observed
    payload = {
        "events": sorted(entries, key=lambda event: event["event_id"]),
        "attribution": [{"chain": chain, "strategy": strategy, **groups[(chain, strategy)]}
                        for chain, strategy in sorted(groups)],
        "totals": totals, "opening_treasury_usd": opening,
        "expected_operator_working_capital_usd": expected,
        "observed_operator_working_capital_usd": observed,
        "operator_working_capital_delta_usd": delta,
        "conservation_ok": expected >= 0 and all_sweeps_match and delta in (None, _ZERO),
    }
    return payload | {"ledger_sha256": _sha256(payload)}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_rpc(url, method, timeout_s):
    request = Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": []}).encode(),
                      {"Content-Type": "application/json"})
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    with opener.open(request, timeout=timeout_s) as response:
        raw = response.read(65_537)
    if len(raw) > 65_536:
        raise ValueError("Oversized RPC response")
    data = json.loads(raw, object_pairs_hook=_object, parse_constant=_reject_constant)
    if (not isinstance(data, dict) or data.get("jsonrpc") != "2.0" or type(data.get("id")) is not int
            or data["id"] != 1 or "error" in data):
        raise ValueError("Invalid JSON-RPC envelope")
    return data["result"]


def _rpc_value(result, pattern, *, base=None):
    if not isinstance(result, str) or not re.fullmatch(pattern, result):
        raise ValueError("Invalid JSON-RPC value")
    return result.lower() if base is None else int(result, base)


def probe_rpc_endpoints(endpoints, *, transport=None, timeout_s=5.0):
    """Probe configured chain keys and URLs. Inject transport(url, method, timeout_s) -> RPC result."""
    if type(timeout_s) not in (int, float) or not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError("timeout_s must be finite and positive")
    call = _http_rpc if transport is None else transport
    results = []
    for spec in endpoints:
        chain = spec["chain"]
        url = spec["url"]
        expected = CHAIN_SPECS[chain]["chain_id"]
        valid_shape = isinstance(url, str) and _URL.fullmatch(url)
        result = {"chain": chain, "endpoint": redact_url(url) if valid_shape else "[redacted-url]",
                  "expected_chain_id": expected,
                  "chain_id": None, "block_height": None, "latency_ms": None}
        started = time.monotonic_ns() if transport is None else None
        try:
            if not valid_shape:
                raise ValueError("Invalid RPC URL")
            parts = urlsplit(url)
            if (parts.scheme not in ("https", "http") or not parts.hostname or parts.port == 0
                    or parts.username is not None or parts.fragment):
                raise ValueError("Invalid RPC URL")
            if chain == "sui":
                identifier = _rpc_value(call(url, "sui_getChainIdentifier", timeout_s), r"[A-Fa-f0-9]{8}")
                method, pattern, base = "sui_getLatestCheckpointSequenceNumber", r"[0-9]{1,20}", 10
            else:
                hex_quantity = r"0x(?:0|[1-9a-fA-F][a-fA-F0-9]{0,63})"
                identifier = _rpc_value(call(url, "eth_chainId", timeout_s), hex_quantity, base=16)
                method, pattern, base = "eth_blockNumber", hex_quantity, 16
            result["chain_id"] = identifier
            if identifier != expected:
                state = "CHAIN_MISMATCH"
            else:
                result["block_height"] = _rpc_value(call(url, method, timeout_s), pattern, base=base)
                state = "OK"
        except TimeoutError:
            state = "TIMEOUT"
        except URLError as error:
            state = "TIMEOUT" if isinstance(error.reason, TimeoutError) else "UNREACHABLE"
        except OSError:
            state = "UNREACHABLE"
        except (ValueError, TypeError, KeyError, RecursionError):
            state = "INVALID_RESPONSE"
        except Exception:
            # A provider or injected transport may include credentials in its exception.
            state = "TRANSPORT_ERROR"
        if started is not None:
            result["latency_ms"] = (time.monotonic_ns() - started) // 1_000_000
        results.append(result | {"status": state, "ok": state == "OK"})
    return results


def build_fleet_preflight_snapshot(bot_specs, *, now_ms, events=None, opening_treasury_usd=Decimal("0"),
                                   observed_operator_working_capital_usd=None, launch_lock=None):
    """Build a deterministic report from disk fixtures, a fixed clock and optional receipts."""
    result = {
        "schema": SCHEMA, "execution_mode": EXECUTION_MODE, "as_of_ms": now_ms,
        "fleet": aggregate_fleet_status(bot_specs, now_ms=now_ms), "launch_lock": launch_lock,
        "treasury": None if events is None else reconcile_treasury_ledger(
            events, opening_treasury_usd=opening_treasury_usd,
            observed_operator_working_capital_usd=observed_operator_working_capital_usd,
        ),
    }
    return result | {"snapshot_sha256": _sha256(result)}
