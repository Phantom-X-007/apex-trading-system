"""Wave 61 B8: read-only status feeds behind the Control Center's "Live stack" panel (GET /api/live/*, apex/app/server.py).

Each reader turns one status file that a live component already writes into a small JSON answer for the panel. Readers send no order,
open no socket and write nothing. Imports at module load are stdlib only, so the app server can import this module without loading
any trading code. The one exception is kernels(): it imports apex.core_bridge lazily and only calls hot_path_status(), a status
report that decides nothing.

Fail closed. Every answer carries status "OK" or "UNKNOWN", a reason code and the source's age in seconds. A missing, unreadable,
corrupt, oversized, symlinked, stale or future-dated source answers UNKNOWN, and it never carries the fields the panel would draw green.
For example, an UNKNOWN carry answer has no "mode" key at all, because the panel treats any present "mode" as a live feed.

Viewer safety. Anything only the owner should see (account balances, receipt seals, per-finding detail, caps) goes under OWNER_DETAIL.
server.for_viewer drops that key for team links, then masks addresses and local paths as it does for every route. A licensed
(TERMINAL) link never reaches these routes. Answers name their source file, never a full path.

Cheap. A file is parsed again only when its (mtime, size, inode) changes, and the kernel report is cached for KERNELS_TTL_S. Ages are
computed on every request from this PC's wall clock, the same clock every writer stamps with.

Writers (PR 2). The stage 5-7 executors, LiveVenueStateCache and MultiBuilderRelayFanout publish their in-memory status through a
StatusBoard when they are given a status_path (opt-in; nothing is written otherwise). A live path only ever assigns a dict or a
weak provider and sets an Event. One daemon thread per process (PUBLISHER) serialises and writes each board atomically, at most once
per PUBLISH_MIN_INTERVAL_S, and rewrites it every period as a heartbeat. A board not rewritten for BOARD_STALE_S reads UNKNOWN. A
writer fault is counted in PUBLISHER.counters and is never raised into an order, cancel or stream path. One process per status file:
boards are per process, so two processes given the same status_path overwrite each other's sections and the feed flickers between
them. Give each process its own path (or only one process a path).
"""
from __future__ import annotations

import json
import os
import re
import stat
import threading
import time
import weakref
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

SCHEMA = "apex.live.status_feed.v1"
OWNER_DETAIL = "owner_detail"
OK, UNKNOWN = "OK", "UNKNOWN"
MAX_FILE_BYTES = 1 << 20
FUTURE_SLACK_S = 2.0

MT5_DIR_ENV = "APEX_MT5_BRIDGE_DIR"                     # the EA's bridge folder (Mt5LiveBridgeServer.bridge_dir)
MT5_HEARTBEAT_MAX_AGE_S = 5.0                           # mt5_live_bridge_server.MAX_HEARTBEAT_AGE_MS: the bridge's own deadman
MT5_HALT_FILES = ("GLOBAL_HALT", "GLOBAL_HALT.txt")
MT5_ARMED_SOURCE = "APEX_MT5_LIVE_BRIDGE_ARMED in the bridge process (not visible to the Control Center)"
FLEET_DIR_ENV = "APEX_MAINNET_FLEET_STATE_DIR"          # mainnet_fleet_wiring --state-dir
FLEET_RECEIPT = "fleet_reconcile_receipt.json"
FLEET_RECEIPT_SCHEMA = "apex.live.fleet_reconcile_receipt.v1"
FLEET_MODULE = "apex.live.fleet_reconciler"
FLEET_STALE_S = 3600.0                                  # no reconcile pass for an hour: the last verdict is no longer current
CARRY_STATUS = Path("state") / "paper" / "carry_live_status.json"
CARRY_SCHEMA = "apex.carry_live_status.v1"
CARRY_STALE_S = 120.0                                   # six 20 s passes (executor.RunConfig.pass_interval_s) without a status write
KERNELS_TTL_S = 30.0
MAX_FINDINGS = 200

_SHA_RE = re.compile(r"[0-9a-f]{64}")
_CACHE: Dict[str, Tuple[Tuple[int, int, int], str, Any]] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_MAX = 64


# ------------------------------------------------------------------------------------------------ shared helpers
def _utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _refuse(token: str) -> Any:
    raise ValueError("non-finite or float constant refused")


def read_json(path: Path, *, floats: bool = True) -> Tuple[str, Any, Optional[float]]:
    """('OK', doc, mtime_s) or (reason, None, mtime_s | None). Never follows a link and never reads a non-regular or oversized file.
    NaN / Infinity are refused. floats=True parses them as Decimal; floats=False refuses them, for sealed canonical receipts."""
    try:
        lst = os.lstat(path)
    except FileNotFoundError:
        return "MISSING", None, None
    except OSError:
        return "UNREADABLE", None, None
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        return "NOT_REGULAR", None, None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    except FileNotFoundError:
        return "MISSING", None, None
    except OSError:
        return "UNREADABLE", None, None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE_BYTES:
            return "TOO_LARGE", None, st.st_mtime
        key, ck = (st.st_mtime_ns, st.st_size, st.st_ino), f"{path}|{floats}"
        with _CACHE_LOCK:
            hit = _CACHE.get(ck)
        if hit is not None and hit[0] == key:
            return hit[1], hit[2], st.st_mtime
        chunks, total = [], 0
        while total <= MAX_FILE_BYTES:
            b = os.read(fd, 65536)
            if not b:
                break
            chunks.append(b)
            total += len(b)
        if total > MAX_FILE_BYTES:
            return "TOO_LARGE", None, st.st_mtime
    except OSError:
        return "UNREADABLE", None, None
    finally:
        os.close(fd)
    try:
        doc = json.loads(b"".join(chunks).decode("utf-8"), parse_float=Decimal if floats else _refuse, parse_constant=_refuse)
        code = OK
    except (ValueError, UnicodeDecodeError, RecursionError):
        doc, code = None, "CORRUPT"
    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_MAX:
            _CACHE.clear()
        _CACHE[ck] = (key, code, doc)
    return code, doc, st.st_mtime


def flag_state(path: Path) -> Optional[bool]:
    """True when the control file exists (a link counts: something is there), False when it does not, None when that is unknown."""
    try:
        os.lstat(path)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return None


def _age(src_ts: Optional[float], now: float) -> Optional[float]:
    return None if src_ts is None else round(now - src_ts, 3)


def envelope(feed: str, status: str, reason: str, now: float, *, age_s: Optional[float] = None, stale_after_s: Optional[float] = None,
             source: str = "", **fields: Any) -> Dict[str, Any]:
    out = {"schema": SCHEMA, "feed": feed, "status": status, "reason": reason, "as_of_utc": _utc(now), "age_s": age_s,
           "stale_after_s": stale_after_s, "source": source}
    out.update(fields)
    return out


def _freshness(src_ts: Optional[float], now: float, stale_after_s: float) -> Tuple[str, Optional[float]]:
    """(reason, age_s): OK, STALE, FUTURE_TIMESTAMP or NO_TIMESTAMP."""
    age = _age(src_ts, now)
    if age is None:
        return "NO_TIMESTAMP", None
    if age < -FUTURE_SLACK_S:
        return "FUTURE_TIMESTAMP", age
    if age > stale_after_s:
        return "STALE", age
    return OK, age


def _dec(v: Any) -> Optional[Decimal]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        d = Decimal(str(v)) if not isinstance(v, Decimal) else v
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def _money(v: Any) -> Optional[str]:
    d = _dec(v)
    return None if d is None else str(d)


def _dir_from_env(env: Mapping[str, str], name: str, default: Path) -> Path:
    v = str(env.get(name) or "").strip()
    return Path(v) if v else default


# ------------------------------------------------------------------------------------------------ 1. MT5 bridge
def mt5_bridge(root: Path, *, env: Optional[Mapping[str, str]] = None, now: Optional[float] = None) -> Dict[str, Any]:
    """The EA heartbeat (heartbeat.json, aged by its mtime as the bridge does) and the bridge's HALT / FLATTEN files. Anything but a
    heartbeat at most MT5_HEARTBEAT_MAX_AGE_S old is UNKNOWN with the deadman tripped, which is how the bridge itself treats it:
    every opening is refused. Arming lives in the bridge process's environment, so armed stays None here."""
    now = time.time() if now is None else now
    env = os.environ if env is None else env
    d = _dir_from_env(env, MT5_DIR_ENV, Path(root) / "state" / "mt5_bridge")
    halts = [flag_state(d / n) for n in MT5_HALT_FILES]
    halt = True if True in halts else (None if None in halts else False)
    flatten = flag_state(d / "FLATTEN")
    common = {"armed": None, "armed_source": MT5_ARMED_SOURCE, "halt": halt, "flatten": flatten}
    code, doc, mtime = read_json(d / "heartbeat.json")
    if code == OK and not isinstance(doc, dict):
        code = "CORRUPT"
    reason, age = _freshness(mtime, now, MT5_HEARTBEAT_MAX_AGE_S) if code == OK else (code, _age(mtime, now))
    if reason != OK:
        return envelope("mt5_bridge", UNKNOWN, f"HEARTBEAT_{reason}", now, age_s=age, stale_after_s=MT5_HEARTBEAT_MAX_AGE_S,
                        source="heartbeat.json", connected=None, deadman_ok=False, deadman_tripped=True, last_heartbeat_age_s=age,
                        openings_blocked=True, **common)
    connected = doc.get("connected") is True
    ea_halt = doc.get("global_halt")
    blocked = halt is not False or flatten is not False or not connected or ea_halt is not False
    positions = doc.get("positions")
    return envelope("mt5_bridge", OK, OK, now, age_s=age, stale_after_s=MT5_HEARTBEAT_MAX_AGE_S, source="heartbeat.json",
                    connected=connected, deadman_ok=True, deadman_tripped=False, last_heartbeat_age_s=age,
                    ea_global_halt=ea_halt if isinstance(ea_halt, bool) else None, openings_blocked=blocked, **common,
                    owner_detail={"trade_mode": str(doc.get("trade_mode") or "")[:16], "margin_mode": str(doc.get("margin_mode") or "")[:16],
                                  "equity": _money(doc.get("equity")), "balance": _money(doc.get("balance")),
                                  "free_margin": _money(doc.get("free_margin")),
                                  "open_positions": len(positions) if isinstance(positions, list) else None})


# ------------------------------------------------------------------------------------------------ 2. fleet boot reconciler
def _canon(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def receipt_seal_ok(doc: Any) -> Tuple[bool, str]:
    """The fleet_reconciler seal (receipt_sha256 = sha256 of the canonical JSON of everything else) and its schema, recomputed here
    with the stdlib so the server never imports the reconciler. Parity with fleet_reconciler.verify_reconcile_receipt is tested. The
    seal is an unkeyed sha256: it detects a damaged (truncated, hand-edited, half-written) or unsealed receipt, not deliberate
    tampering, since anyone who can write the file can recompute it."""
    import hashlib
    if not isinstance(doc, dict):
        return False, "NOT_A_MAPPING"
    seal = doc.get("receipt_sha256")
    if not isinstance(seal, str) or not _SHA_RE.fullmatch(seal):
        return False, "MISSING_OR_MALFORMED_SEAL"
    if doc.get("schema") != FLEET_RECEIPT_SCHEMA or doc.get("module") != FLEET_MODULE:
        return False, "SCHEMA_MISMATCH"
    try:
        digest = hashlib.sha256(_canon({k: v for k, v in doc.items() if k != "receipt_sha256"})).hexdigest()
    except (TypeError, ValueError):
        return False, "UNSERIALIZABLE"
    return (True, OK) if digest == seal else (False, "SEAL_MISMATCH")


def fleet_reconcile(root: Path, *, env: Optional[Mapping[str, str]] = None, now: Optional[float] = None) -> Dict[str, Any]:
    """The last sealed fleet_reconcile_receipt.json: pass kind, time, findings (code + rail), breaker. A damaged or unsealed receipt,
    or one older than FLEET_STALE_S, is UNKNOWN and carries no findings list (the panel then falls back to its partial feed)."""
    now = time.time() if now is None else now
    env = os.environ if env is None else env
    d = _dir_from_env(env, FLEET_DIR_ENV, Path(root) / "state" / "mainnet_fleet")
    code, doc, mtime = read_json(d / FLEET_RECEIPT, floats=False)
    if code == OK:
        ok, why = receipt_seal_ok(doc)
        code = OK if ok else f"RECEIPT_{why}"
    if code != OK:
        return envelope("fleet_reconcile", UNKNOWN, code, now, age_s=_age(mtime, now), stale_after_s=FLEET_STALE_S, source=FLEET_RECEIPT)
    pass_ms = doc.get("now_ms")
    reason, age = _freshness(pass_ms / 1000.0 if type(pass_ms) is int and pass_ms > 0 else None, now, FLEET_STALE_S)
    if reason != OK:
        return envelope("fleet_reconcile", UNKNOWN, f"RECEIPT_{reason}", now, age_s=age, stale_after_s=FLEET_STALE_S, source=FLEET_RECEIPT,
                        last_at_utc=str(doc.get("ts_utc") or "")[:40])
    raw = [f for f in (doc.get("findings") or []) if isinstance(f, dict)] if isinstance(doc.get("findings"), list) else []
    findings = [{"code": str(f.get("kind") or "UNKNOWN")[:64], "rail": str(f.get("rail") or "")[:64]} for f in raw[:MAX_FINDINGS]]
    trips = doc.get("breaker_trips") if isinstance(doc.get("breaker_trips"), list) else []
    lst = lambda k: [str(x)[:64] for x in doc.get(k)] if isinstance(doc.get(k), list) else []     # noqa: E731
    return envelope("fleet_reconcile", OK, OK, now, age_s=age, stale_after_s=FLEET_STALE_S, source=FLEET_RECEIPT,
                    pass_kind=str(doc.get("phase") or "")[:32], at_utc=str(doc.get("ts_utc") or "")[:40],
                    verdict=str(doc.get("verdict") or "")[:32], findings=findings, findings_total=len(raw),
                    breaker={"tripped": bool(trips), "trips": len(trips)}, global_halt=bool(doc.get("global_halt")),
                    rails_halted=lst("rails_halted"), rails_cleared=lst("rails_cleared"),
                    owner_detail={"receipt_sha256": doc.get("receipt_sha256"), "prev_receipt_sha256": doc.get("prev_receipt_sha256"),
                                  "global_halt": doc.get("global_halt"), "halts": doc.get("halts"),
                                  "finding_details": [f.get("detail") for f in raw[:50]]})


# ------------------------------------------------------------------------------------------------ 3. carry runner
def _hype_held(doc: Mapping[str, Any]) -> Optional[bool]:
    """The HYPE spot leg: from the live telemetry (coins.HYPE.legs.spot) or the offline journal book (journal.pairs.HYPE.spot)."""
    coins, journal = doc.get("coins"), doc.get("journal")
    leg = None
    if isinstance(coins, dict) and isinstance(coins.get("HYPE"), dict) and isinstance(coins["HYPE"].get("legs"), dict):
        leg = coins["HYPE"]["legs"].get("spot")
    elif isinstance(journal, dict) and isinstance(journal.get("pairs"), dict) and isinstance(journal["pairs"].get("HYPE"), dict):
        leg = journal["pairs"]["HYPE"].get("spot")
    elif isinstance(coins, dict) or isinstance(journal, dict):
        return False                                     # the book is there and has no HYPE pair
    d = _dec(leg)
    return None if d is None else d != 0


def carry_runner(root: Path, *, now: Optional[float] = None) -> Dict[str, Any]:
    """state/paper/carry_live_status.json (carry_exec.live_runner.write_status), aged by its own heartbeat.wall_ms. netting_disabled
    is the #511 code fact: cross-strategy netting is hard-off in hl_carry_and_fade_bridge (NETTING_DISABLED)."""
    now = time.time() if now is None else now
    code, doc, mtime = read_json(Path(root) / CARRY_STATUS)
    if code == OK and (not isinstance(doc, dict) or doc.get("schema") != CARRY_SCHEMA):
        code = "SCHEMA_MISMATCH"
    hb = doc.get("heartbeat") if code == OK else None
    wall = hb.get("wall_ms") if isinstance(hb, dict) else None
    if code == OK:
        code, age = _freshness(wall / 1000.0 if type(wall) is int and wall > 0 else None, now, CARRY_STALE_S)
    else:
        age = _age(mtime, now)
    if code != OK:
        return envelope("carry_runner", UNKNOWN, code, now, age_s=age, stale_after_s=CARRY_STALE_S, source=CARRY_STATUS.name)
    posture = doc.get("posture") if isinstance(doc.get("posture"), dict) else {}
    eff = doc.get("effective") if isinstance(doc.get("effective"), dict) else {}
    mode = str(doc.get("mode") or "UNKNOWN")[:32]
    flags = [eff.get(k) for k in ("halt", "flatten", "global_halt")]
    halt = True if True in flags else (False if all(f is False for f in flags) else None)
    return envelope("carry_runner", OK, OK, now, age_s=age, stale_after_s=CARRY_STALE_S, source=CARRY_STATUS.name,
                    mode=mode, offline=doc.get("offline") is True, netting_disabled=True, hype_leg_held=_hype_held(doc),
                    armed=posture.get("sends") is True and mode != "PAPER_SHADOW",
                    reduce_only=posture.get("reduce_only") is True or eff.get("reduce_only") is True, halt=halt,
                    flatten=eff.get("flatten") if isinstance(eff.get("flatten"), bool) else None,
                    global_halt=eff.get("global_halt") if isinstance(eff.get("global_halt"), bool) else None,
                    passes=hb.get("passes") if isinstance(hb.get("passes"), int) else None,
                    owner_detail={"posture": posture, "caps": doc.get("caps"), "margin_defense": doc.get("margin_defense"),
                                  "blockers": doc.get("blockers"), "refused": doc.get("refused")})


# ------------------------------------------------------------------------------------------------ 4. Rust kernels
NAPI_STAGE_KERNEL = "atom_oev_nash_bid_and_felix_batch"   # rust/apex-napi ALL_KERNELS[16]: N-API kernel 17
_NAPI_CONTRACT_RE = re.compile(r"export const STAGE_KERNELS_CONTRACT_VERSION = (\d+);")
_KERNELS_MEMO: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_KERNELS_LOCK = threading.Lock()


def _newest_mtime(paths) -> float:
    newest = 0.0
    for p in paths:
        try:
            newest = max(newest, p.stat().st_mtime)
        except OSError:
            continue
    return newest


def napi_status(root: Path, py_contract_version: Optional[int]) -> Dict[str, Any]:
    """rust/apex-napi read from disk only (the addon is never loaded here): a built binary, newer than the Rust it is built from,
    whose JS twin contract version equals the Python stage contract, counts as native; anything else is the JS twin."""
    napi = Path(root) / "rust" / "apex-napi"
    bins = [p for p in [*napi.glob("apex_napi*.node"), *(napi / "target" / "release" / n for n in
                                                        ("apex_napi.node", "apex_napi.dll", "libapex_napi.so", "libapex_napi.dylib"))]
            if p.is_file()]
    src = _newest_mtime([*napi.glob("src/**/*.rs"), napi / "Cargo.toml", Path(root) / "rust" / "apex-core" / "src" / "stage_kernels.rs"])
    built = _newest_mtime(bins)
    js_ver = None
    try:
        m = _NAPI_CONTRACT_RE.search((napi / "fleet_twins.mjs").read_text(encoding="utf-8"))
        js_ver = int(m.group(1)) if m else None
    except (OSError, ValueError):
        js_ver = None
    fresh = bool(bins) and built >= src
    native = fresh and js_ver is not None and js_ver == py_contract_version
    why = ("native: binary present and newer than its Rust sources" if native else
           "twin: no compiled binary" if not bins else "twin: binary older than its Rust sources" if not fresh else
           "twin: JS stage contract version differs from the Python's")
    return {"state": "native" if native else "twin", "reason": why, "binary_present": bool(bins), "binary_fresh": fresh,
            "js_contract_version": js_ver, "py_contract_version": py_contract_version}


def _contract_id(text: Any) -> Optional[str]:
    return str(text).split(";", 1)[0][:40] if text else None


def _kernels_build(root: Path) -> Dict[str, Any]:
    from apex import core_bridge as CB                    # lazy: a status report only (hot_path_status decides nothing)
    st = CB.hot_path_status()
    kmap = lambda m: {k: ("native" if v == "rust" else "twin") for k, v in sorted((m or {}).items())}      # noqa: E731
    stage = st.get("stage_kernels") or {}
    napi = napi_status(root, getattr(CB, "STAGE_KERNELS_CONTRACT_VERSION", None))
    kernels = {**kmap(stage.get("kernels")), NAPI_STAGE_KERNEL: napi["state"]}
    groups = {"speed_stack": kmap(st.get("kernels"))}
    contracts = {"speed_stack": _contract_id(st.get("contract")), "stage_kernels": _contract_id(stage.get("contract"))}
    for g in ("solana_amm", "multichain_amm", "fleet_kernels"):
        sub = st.get(g) or {}
        groups[g], contracts[g] = kmap(sub.get("kernels")), _contract_id(sub.get("contract"))
    core_file = getattr(getattr(CB, "_core", None), "__file__", None)
    wheel_stale = bool(core_file) and _newest_mtime([Path(core_file)]) < _newest_mtime((Path(root) / "rust" / "apex-core" / "src").glob("*.rs"))
    twins = [k for k, v in kernels.items() if v != "native"] + [f"{g}.{k}" for g, m in groups.items() for k, v in m.items() if v != "native"]
    reasons = {k: str(v)[:160] for k, v in (stage.get("reasons") or {}).items()}
    reasons[NAPI_STAGE_KERNEL] = napi["reason"]
    return {"kernels": kernels, "groups": groups, "contracts": contracts, "reasons": reasons, "napi": napi,
            "rust_built": st.get("rust_built") is True, "rust_enabled": st.get("rust_enabled") is True,
            "rust_version": st.get("rust_version"), "wheel_older_than_source": wheel_stale, "twin_kernels": twins,
            "rebuild_needed": bool(twins) or wheel_stale or st.get("rust_built") is not True,
            "rebuild_hint": "python -m apex.rust_build; cargo build --release --manifest-path rust/apex-napi/Cargo.toml"}


def kernels(root: Path, *, now: Optional[float] = None, build=None) -> Dict[str, Any]:
    """Native vs twin per Wave 60 stage kernel (the five stage_kernels/2 PyO3 kernels and N-API kernel 17), the other groups under
    "groups", contract versions and whether a rebuild is needed. Cached KERNELS_TTL_S; a failing report is UNKNOWN."""
    now = time.time() if now is None else now
    key = str(root)
    with _KERNELS_LOCK:
        hit = _KERNELS_MEMO.get(key)
    if hit is None or not 0 <= now - hit[0] < KERNELS_TTL_S:
        try:
            body: Dict[str, Any] = (build or _kernels_build)(Path(root))
            if not isinstance(body, dict) or not isinstance(body.get("kernels"), dict):
                raise ValueError("kernel report without kernels")
            hit = (now, {"ok": True, **body})
        except Exception as e:                            # the bridge failed to import or report: UNKNOWN, never green
            hit = (now, {"ok": False, "reason": f"KERNEL_REPORT_FAILED:{type(e).__name__}"})
        with _KERNELS_LOCK:
            _KERNELS_MEMO[key] = hit
    at, body = hit
    if not body.get("ok"):
        return envelope("kernels", UNKNOWN, body["reason"], now, age_s=_age(at, now), stale_after_s=KERNELS_TTL_S, source="core_bridge")
    return envelope("kernels", OK, OK, now, age_s=_age(at, now), stale_after_s=KERNELS_TTL_S, source="core_bridge",
                    **{k: v for k, v in body.items() if k != "ok"})


# ------------------------------------------------------------------------------------------------ status writers (Wave 61 B8 PR 2)
STAGE5_7_STATUS = Path("state") / "live" / "stage5_7_status.json"
WS_HEALTH_STATUS = Path("state") / "live" / "ws_health.json"
RELAY_FANOUT_STATUS = Path("state") / "live" / "relay_fanout.json"
STAGE5_7_SCHEMA, WS_HEALTH_SCHEMA, RELAY_FANOUT_SCHEMA = "apex.live.stage5_7_status.v1", "apex.live.ws_health.v1", "apex.live.relay_fanout.v1"
PUBLISH_MIN_INTERVAL_S = 1.0                            # a board is written at most once a second, however often it is touched
PUBLISH_PERIOD_S = 5.0                                  # and rewritten at least this often while its process lives (the heartbeat)
BOARD_STALE_S = 30.0                                    # six missed heartbeats: the writing process is gone or wedged -> UNKNOWN
FANOUT_RECORD_STALE_S = 600.0                           # a fanout result older than this is history, not relay health -> UNKNOWN


class StatusBoard:
    """One status file made of named sections. set() and touch() are all a live path ever calls: a dict assignment under a lock and
    an Event.set(), with no I/O, no serialisation and no exception out. A section is a dict snapshot or a zero-argument provider; a
    provider is evaluated on the publisher's thread, a bound method held weakly (its section disappears with its object)."""

    def __init__(self, path: Path, schema: str, publisher: "StatusPublisher", period_s: float) -> None:
        self.path, self.schema, self.period_s = Path(path), schema, period_s
        self._pub = publisher
        self._lock = threading.Lock()
        self._sections: Dict[str, Any] = {}
        self.dirty, self.last_write = True, 0.0

    def set(self, key: str, value: Any) -> None:
        try:
            if hasattr(value, "__self__") and hasattr(value, "__func__"):
                value = weakref.WeakMethod(value)
            with self._lock:
                self._sections[str(key)] = value
                self.dirty = True
            self._pub.wake()
        except Exception:
            self._pub.count("errors")

    def touch(self) -> None:
        try:
            self.dirty = True
            self._pub.wake()
        except Exception:
            self._pub.count("errors")

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            items, self.dirty = list(self._sections.items()), False
        out: Dict[str, Any] = {}
        for k, v in items:
            try:
                if isinstance(v, weakref.WeakMethod):
                    fn = v()
                    if fn is None:
                        with self._lock:
                            if self._sections.get(k) is v:
                                del self._sections[k]
                        continue
                    v = fn()
                elif callable(v):
                    v = v()
            except Exception as e:                        # a provider fault is published as such (the reader fails it closed)
                self._pub.count("errors")
                v = {"provider_error": type(e).__name__}
            if v is not None:
                out[k] = v
        return out


class StatusPublisher:
    """The one writer thread (daemon, started with the first board) behind every StatusBoard in the process. It writes a board
    when it was touched and PUBLISH_MIN_INTERVAL_S has passed, or when its period is up, atomically (fsutil.write_durable, no .bak).
    A failed write is counted in .counters and retried on the next period; nothing is ever raised to a caller. It owns each file it
    writes outright (no read-merge), so one status file must have exactly one writing process."""

    def __init__(self, min_interval_s: float = PUBLISH_MIN_INTERVAL_S, clock=time.time, start_thread: bool = True) -> None:
        self.min_interval_s, self.clock, self.start_thread = min_interval_s, clock, start_thread
        self.counters = {"writes": 0, "errors": 0}
        self._boards: Dict[str, StatusBoard] = {}
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def count(self, name: str) -> None:
        try:
            with self._lock:
                self.counters[name] = self.counters.get(name, 0) + 1
        except Exception:
            pass

    def wake(self) -> None:
        self._event.set()

    def board(self, path: Any, schema: str, period_s: float = PUBLISH_PERIOD_S) -> StatusBoard:
        key = str(Path(path).resolve())
        with self._lock:
            b = self._boards.get(key)
            if b is None:
                b = self._boards[key] = StatusBoard(Path(path), schema, self, period_s)
            if self._thread is None and self.start_thread:
                self._thread = threading.Thread(target=self._run, name="apex-status-publisher", daemon=True)
                self._thread.start()
        return b

    def _write(self, b: StatusBoard, now: float) -> bool:
        b.last_write = now
        try:
            from apex.fsutil import write_durable
            doc = {"schema": b.schema, "written_ms": int(now * 1000), "written_utc": _utc(now), "pid": os.getpid(),
                   "sections": b.snapshot(), "publisher": dict(self.counters)}
            write_durable(b.path, doc, indent=None, default=str, backup=False)
            self.count("writes")
            return True
        except Exception:
            self.count("errors")
            return False

    def flush(self) -> int:
        """Write every board now, on the calling thread (tests and orderly shutdown). Returns how many were written."""
        with self._lock:
            boards = list(self._boards.values())
        now = self.clock()
        return sum(self._write(b, now) for b in boards)

    def _run(self) -> None:
        while True:
            self._event.wait(timeout=self.min_interval_s)
            self._event.clear()
            try:
                now = self.clock()
                with self._lock:
                    boards = list(self._boards.values())
                for b in boards:
                    since = now - b.last_write
                    if (b.dirty and since >= self.min_interval_s) or since >= b.period_s:
                        self._write(b, now)
            except Exception:
                self.count("errors")


PUBLISHER = StatusPublisher()


def board_for(path: Any, schema: str, period_s: float = PUBLISH_PERIOD_S) -> Optional[StatusBoard]:
    """The process board for path, or None (counted) when it cannot be made: a status writer never stops its owner. One process per
    status file: a second process writing the same path replaces this one's sections on every write (the feed flickers)."""
    try:
        return None if path is None else PUBLISHER.board(path, schema, period_s)
    except Exception:
        PUBLISHER.count("errors")
        return None


class RailStatus:
    """Stage 5-7 executor status (stage5_7_live_executors): the executor's last receipt and a sticky RECONCILE_REQUIRED, published
    on its board as one section per rail. note() runs after a workflow has returned, so it never delays a send."""

    def __init__(self, rail: str, owner: Any, board: StatusBoard) -> None:
        self.rail, self._owner, self._board = rail, weakref.ref(owner), board
        self.last: Optional[Dict[str, Any]] = None
        self.ops = self.reconcile_events = 0
        self.reconcile_required = False
        board.set(rail, self.section)

    def note(self, op: str, receipt: Any, error: Optional[str] = None) -> None:
        reasons = getattr(receipt, "reasons", None) or getattr(receipt, "errors", None) or ()
        reasons = [str(r)[:64] for r in (reasons if isinstance(reasons, (list, tuple)) else ())][:8]
        status = error or getattr(receipt, "status", None) or ("DONE" if receipt is None else type(receipt).__name__)
        rr = "RECONCILE_REQUIRED" in reasons or "RECONCILE_REQUIRED" in str(status)
        self.ops += 1
        if rr:
            self.reconcile_required, self.reconcile_events = True, self.reconcile_events + 1
        self.last = {"op": str(op)[:40], "status": str(status)[:48], "reasons": reasons, "at_ms": int(time.time() * 1000)}
        self._board.touch()

    def section(self) -> Optional[Dict[str, Any]]:
        ex = self._owner()
        if ex is None:
            return None
        armed, halted = ex.armed() is True, ex.halted() is True
        return {"rail": self.rail, "state": "HALTED" if halted else ("ARMED" if armed else "DISARMED"), "armed": armed, "halted": halted,
                "reconcile_required": self.reconcile_required, "reconcile_events": self.reconcile_events, "ops": self.ops,
                "last_receipt": self.last}


def _board_doc(root: Path, rel: Path, schema: str, feed: str, now: float) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    """(sections, {}) for a fresh board file, else (None, the UNKNOWN answer)."""
    code, doc, mtime = read_json(Path(root) / rel)
    if code == OK and (not isinstance(doc, dict) or doc.get("schema") != schema or not isinstance(doc.get("sections"), dict)):
        code = "SCHEMA_MISMATCH"
    if code != OK:
        return None, envelope(feed, UNKNOWN, code, now, age_s=_age(mtime, now), stale_after_s=BOARD_STALE_S, source=rel.name)
    w = doc.get("written_ms")
    reason, age = _freshness(w / 1000.0 if type(w) is int and w > 0 else None, now, BOARD_STALE_S)
    if reason != OK:
        return None, envelope(feed, UNKNOWN, reason, now, age_s=age, stale_after_s=BOARD_STALE_S, source=rel.name)
    return doc["sections"], envelope(feed, OK, OK, now, age_s=age, stale_after_s=BOARD_STALE_S, source=rel.name)


def _errored(sections: Mapping[str, Any]) -> list:
    return sorted(k for k, v in sections.items() if not isinstance(v, dict) or "provider_error" in v)


# ------------------------------------------------------------------------------------------------ 5. Stage 5-7 executors
def stage5_7(root: Path, *, now: Optional[float] = None) -> Dict[str, Any]:
    """Per-rail state, arming and RECONCILE_REQUIRED from the executors' board. Rails that never wrote are listed as not_reporting;
    a stale, corrupt or faulted board is UNKNOWN with no rails list (the panel then shows no feed, never a green DISARMED)."""
    now = time.time() if now is None else now
    sections, out = _board_doc(root, STAGE5_7_STATUS, STAGE5_7_SCHEMA, "stage5_7", now)
    if sections is None:
        return out
    bad = _errored(sections)
    if bad or not sections:
        return {**out, "status": UNKNOWN, "reason": "PROVIDER_ERROR" if bad else "NO_RAILS", "errored": bad}
    rails = [{"rail": str(v.get("rail") or k)[:64], "state": str(v.get("state") or "UNKNOWN")[:32], "armed": v.get("armed") is True,
              "halted": v.get("halted") is True, "reconcile_required": v.get("reconcile_required") is True}
             for k, v in sorted(sections.items())]
    expected = ("DERIBIT_OPTIONS_VOL_SURFACE", "PREDICTION_MARKETS_WEATHER", "DEFI_YIELD_ACTIVE_CLMM_LP")
    return {**out, "rails": rails, "not_reporting": [r for r in expected if r not in sections],
            "owner_detail": {k: {"last_receipt": v.get("last_receipt"), "ops": v.get("ops"), "reconcile_events": v.get("reconcile_events")}
                             for k, v in sorted(sections.items())}}


# ------------------------------------------------------------------------------------------------ 6. live WS health
WS_VENUE_KEYS = ("connected", "stale", "connections", "connections_up", "gapped_streams", "control_errors", "resyncs", "gaps",
                 "reconnects", "last_msg_age_ms", "fresh_quotes", "margin_fresh")


def ws_health(root: Path, *, now: Optional[float] = None) -> Dict[str, Any]:
    """LiveVenueStateCache.health_snapshot() as persisted by its board, venues that never connected left out (listed as unused).
    No venue ever connected, no used venue both connected and fresh (ALL_VENUES_STALE), a faulted provider or a stale board: UNKNOWN
    with no venues map."""
    now = time.time() if now is None else now
    sections, out = _board_doc(root, WS_HEALTH_STATUS, WS_HEALTH_SCHEMA, "ws_health", now)
    if sections is None:
        return out
    h = sections.get("health")
    venues = h.get("venues") if isinstance(h, dict) else None
    if not isinstance(venues, dict) or _errored(sections):
        bad = _errored(sections)
        return {**out, "status": UNKNOWN, "reason": "PROVIDER_ERROR" if bad else "NO_HEALTH", "errored": bad}
    used = {v: {k: x.get(k) for k in WS_VENUE_KEYS} for v, x in sorted(venues.items())
            if isinstance(x, dict) and (x.get("connects") or x.get("connections"))}
    if not used:
        return {**out, "status": UNKNOWN, "reason": "NO_CONNECTIONS", "unused_venues": sorted(venues)}
    if not any(x.get("connected") is True and x.get("stale") is False for x in used.values()):
        return {**out, "status": UNKNOWN, "reason": "ALL_VENUES_STALE", "stale_venues": sorted(used),
                "unused_venues": sorted(set(venues) - set(used))}
    return {**out, "venues": used, "unused_venues": sorted(set(venues) - set(used)), "snapshot_now_ms": h.get("now_ms")}


# ------------------------------------------------------------------------------------------------ 7. relay fanout
def fanout_record(family: str, op: str, result: Any) -> Dict[str, Any]:
    """A FanoutResult as its board section (onchain_relay_transports.MultiBuilderRelayFanout): per-builder status and latency, the
    relay host and bundle id for the owner only. Never a URL, header, key or raw payload."""
    d = result.to_dict()
    accepted = set(d.get("accepted_builders") or ())
    builders = [{"builder": str(b.get("builder"))[:40], "status": "ACCEPTED" if b.get("builder") in accepted else str(b.get("status"))[:32],
                 "transport_status": str(b.get("status"))[:32], "code": str(b.get("code"))[:64], "latency_ms": b.get("latency_ms"),
                 "completion_rank": b.get("completion_rank"), "network_called": b.get("network_called") is True,
                 "host": str(b.get("host"))[:80]} for b in d.get("builders") or ()]
    return {"family": family, "op": op, "status": str(d.get("status"))[:32], "code": str(d.get("code"))[:64],
            "at_ms": int(time.time() * 1000), "bundle_id": d.get("bundle_id"), "builders": builders,
            "first_accepted_builder": d.get("first_accepted_builder"), "first_accepted_latency_ms": d.get("first_accepted_latency_ms"),
            "failed_builders": list(d.get("failed_builders") or ()), "unconfirmed_builders": list(d.get("unconfirmed_builders") or ())}


def relay_fanout(root: Path, *, now: Optional[float] = None) -> Dict[str, Any]:
    """The last fanout result per bundle family; the top-level builders list (the panel's) is the most recent family's. age_s is the
    newest record's age (board_age_s the file's). Newest record older than FANOUT_RECORD_STALE_S: UNKNOWN FANOUT_RECORD_STALE with no
    builders key anywhere; any one family over the limit loses its builders list."""
    now = time.time() if now is None else now
    sections, out = _board_doc(root, RELAY_FANOUT_STATUS, RELAY_FANOUT_SCHEMA, "relay_fanout", now)
    if sections is None:
        return out
    recs = {k: v for k, v in sections.items() if isinstance(v, dict) and isinstance(v.get("builders"), list)}
    if not recs:
        return {**out, "status": UNKNOWN, "reason": "NO_FANOUT_YET"}
    pub = lambda r: [{k: b.get(k) for k in ("builder", "status", "transport_status", "code", "latency_ms", "completion_rank")}  # noqa: E731
                     for b in r["builders"] if isinstance(b, dict)]
    # The board is rewritten every period, so its written_ms proves only that the process lives. Each record's own at_ms says how
    # old the fanout result is: a record older than FANOUT_RECORD_STALE_S (or future-dated / unstamped) loses its builders list.
    fresh: Dict[str, Tuple[str, Optional[float]]] = {}
    for k, r in recs.items():
        at = r.get("at_ms")
        fresh[k] = _freshness(at / 1000.0 if type(at) is int and at > 0 else None, now, FANOUT_RECORD_STALE_S)
    fams: Dict[str, Any] = {}
    for k, r in sorted(recs.items()):
        reason, age = fresh[k]
        fam = {"op": r.get("op"), "status": r.get("status"), "code": r.get("code"), "age_s": age, "record_reason": reason}
        if reason == OK:
            fam.update(builders=pub(r), first_accepted_builder=r.get("first_accepted_builder"),
                       first_accepted_latency_ms=r.get("first_accepted_latency_ms"))
        fams[k] = fam
    last = max(recs, key=lambda k: recs[k].get("at_ms") if type(recs[k].get("at_ms")) is int else 0)
    reason, age = fresh[last]
    owner = {k: {"bundle_id": r.get("bundle_id"), "hosts": {b.get("builder"): b.get("host") for b in r["builders"] if isinstance(b, dict)}}
             for k, r in sorted(recs.items())}
    base = {**out, "age_s": age, "board_age_s": out.get("age_s"), "stale_after_s": FANOUT_RECORD_STALE_S, "family": last}
    if reason != OK:
        return {**base, "status": UNKNOWN, "reason": "FANOUT_RECORD_STALE" if reason == "STALE" else f"FANOUT_RECORD_{reason}",
                "families": fams, "owner_detail": owner}
    return {**base, "builders": fams[last]["builders"], "families": fams, "owner_detail": owner}


FEEDS = {"/api/live/mt5_bridge": mt5_bridge, "/api/live/fleet_reconcile": fleet_reconcile, "/api/live/carry_runner": carry_runner,
         "/api/live/kernels": kernels, "/api/live/stage5_7": stage5_7, "/api/live/ws_health": ws_health,
         "/api/live/relay_fanout": relay_fanout}
