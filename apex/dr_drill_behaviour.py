"""Behaviour drills for the DR drill snapshot (R-043, audit 2026-12-05 ARM-3): the code under drill is RUN, not described.

apex/dr_drill_verifier.py's nine DR1-DR9 drills score typed configuration (CONFIG_SCORED): they passed 9/9 on a copy with
apex/live/mainnet.py, exch_stops.py and hl_core_exec.py deleted. The five drills here import the real modules and drive them end to end
in this process against mocked venues (BEHAVIOUR_EXERCISED). Expected outcomes are the merged behaviour of #633 (R-016 full disk),
#640 (R-017 stops kept), #665 (R-002 GLOBAL_HALT), #663 (R-182 carry flat on a full disk, N-001 boot drift) and #655 (lock lost):

  E03  mainnet FLATTEN: with flatten_keeps_stops (on by default) every position keeps its exchange stop while the closes go, even when
       the line drops after the first close; the stops are cancelled only after the book is closed; on a full disk FLATTEN still sends
       reduce-only, host-tagged closes and flattens the book (one_pass -> stack_exec -> hl_core_exec -> MainnetVenue -> exch_stops).
  E04  mainnet self-disarm: a hard readiness failure (every share set to 0) with positions open never disarms and never strips their
       stops (close-only, nothing sent, told once); on a flat account it disarms and cancels the stops as before.
  M1   mainnet HALT and the phone's fleet GLOBAL_HALT (state/paper/GLOBAL_HALT): a full pass opens nothing, an opening order is refused
       at the venue, and the 10 % drawdown limit still flattens the book reduce-only.
  R6   carry runner, journal on a full disk: journal-less REDUCE-ONLY, FLATTEN still closes both legs, nothing opens, one alert, it
       resumes by itself and the journal replays to the book; a second runner taking over the state lock stops the first (LockLost,
       nothing more sent, one phone alert, the second's lock untouched).
  R7   carry runner restart after boot drift: the restart replays the journal, finds the drift, writes HALT, journals it once, holds
       reduce-only with nothing that adds exposure allowed out, and re-sends no client id.

A drill whose target module is missing, fails to import or is not a file on disk FAILS (MODULE_MISSING / MODULE_IMPORT_FAILED), as does
one that raises or produces no checks. Every run happens in a fresh temporary folder (the process cwd is moved there and back): state
paths resolve under it, never the real state/ (no real state/mainnet/ARMED is ever created); sockets and DNS are refused for the whole
drill; alerts go to a list. R6 and R7 promote the carry build for the drill only (gate.LIVE_ORDER_CAPABLE with an ephemeral in-memory
Ed25519 owner key, the same promotion the carry tests use) on the two-venue simulator, and restore it after. Nothing here is reachable
from a live entry point (tests/test_live_reachability.py walks live code, not this) and it holds no key, address or secret of the owner.
"""

from __future__ import annotations

import builtins
import errno
import hashlib
import importlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping
from pathlib import Path

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False

CONFIG_SCORED = "CONFIG_SCORED"
BEHAVIOUR_EXERCISED = "BEHAVIOUR_EXERCISED"

E03 = "E03_FLATTEN_KEEPS_STOPS_AND_CLOSES_ON_A_FULL_DISK"
E04 = "E04_SELF_DISARM_KEEPS_STOPS_WITH_POSITIONS_OPEN"
M1 = "M1_HALT_AND_PHONE_GLOBAL_HALT_KEEP_THE_LIMITS"
R6 = "R6_CARRY_JOURNAL_FULL_DISK_AND_LOCK_TAKEOVER"
R7 = "R7_CARRY_RESTART_AFTER_BOOT_DRIFT_HOLDS"
BEHAVIOUR_IDS = (E03, E04, M1, R6, R7)

_MAINNET = ("apex.live.mainnet", "apex.live.exch_stops", "apex.live.hl_core_exec", "apex.live.stack_exec", "apex.live.dynamic")
_CARRY = ("apex.carry_exec.live_runner", "apex.carry_exec.executor", "apex.carry_exec.engine", "apex.carry_exec.gate",
          "apex.carry_exec.sim", "apex.live.inflight", "apex.fsutil")
TARGET_MODULES: dict[str, tuple[str, ...]] = {E03: _MAINNET, E04: _MAINNET, M1: _MAINNET, R6: _CARRY, R7: _CARRY}

ROOT = Path(__file__).resolve().parents[1]
_HEX40 = frozenset("0123456789abcdef")
_RUN_LOCK = threading.Lock()
_HOST = "dr-drill-host"
_ADDR = "0x" + "a" * 40                     # a synthetic account address; no real account is named anywhere here


class _DrillFailure(Exception):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code, self.detail = code, detail


def _check(name: str, ok: object, observed: object, expected: object) -> dict:
    def s(v: object) -> str:
        return ("true" if v else "false") if type(v) is bool else str(v)[:120]
    return {"check": name, "ok": bool(ok), "observed": s(observed), "limit": s(expected)}


# ---- the code under drill ------------------------------------------------------------------------------------------------------------
def _module_path(name: str, root: Path) -> Path:
    return root.joinpath(*name.split(".")).with_suffix(".py")


def code_under_test(root: Path = ROOT) -> dict:
    """The git commit of the checkout the drills run, whether the drilled files differ from it, and the SHA-256 of each drilled file
    (null when it is missing). Read-only: git rev-parse / status on this checkout only, no network."""
    files = {}
    for name in sorted({m for mods in TARGET_MODULES.values() for m in mods}):
        p = _module_path(name, root)
        rel = p.relative_to(root).as_posix()
        files[rel] = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None
    commit, dirty = "unknown", True
    try:
        top = _git(root, "rev-parse", "--show-toplevel")
        if top and Path(top).resolve() == root.resolve():
            head = _git(root, "rev-parse", "HEAD")
            if len(head) == 40 and set(head) <= _HEX40:
                commit = head
                status = _git(root, "status", "--porcelain", "--", *files)
                dirty = status is None or status != ""
    except (OSError, ValueError, subprocess.SubprocessError):
        commit, dirty = "unknown", True
    return {"commit": commit, "dirty": dirty, "files": files}


def _git(root: Path, *args: str) -> str | None:
    out = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=30, check=False,
                         stdin=subprocess.DEVNULL)
    return out.stdout.strip() if out.returncode == 0 else None


def _import_targets(drill_id: str, root: Path) -> dict:
    mods = {}
    for name in TARGET_MODULES[drill_id]:
        if not _module_path(name, root).is_file():
            raise _DrillFailure("MODULE_MISSING", f"{name} is not on disk under the checkout under test")
        try:
            mod = importlib.import_module(name)
        except Exception as exc:                              # an import that fails for any reason fails the drill, never passes it
            missing = f" ({exc.name})" if isinstance(exc, ModuleNotFoundError) and exc.name else ""
            raise _DrillFailure("MODULE_IMPORT_FAILED", f"{name}: {type(exc).__name__}{missing}") from None
        source = getattr(mod, "__file__", None)
        if not source or not Path(source).is_file():
            raise _DrillFailure("MODULE_MISSING", f"{name} has no source file (a stale import is not the code under test)")
        mods[name] = mod
    return mods


# ---- the sandbox -----------------------------------------------------------------------------------------------------------------------
class _Sandbox:
    """A fresh temporary folder as cwd, attribute patches undone in reverse, env restored, sockets and DNS refused."""

    def __init__(self) -> None:
        self._undo: list[Callable[[], None]] = []
        self.root = Path(tempfile.mkdtemp(prefix="apex_dr_drill_")).resolve()

    def set(self, obj: object, name: str, value: object) -> None:
        old = getattr(obj, name)
        setattr(obj, name, value)
        self._undo.append(lambda: setattr(obj, name, old))

    def env(self, name: str, value: str | None) -> None:
        old = os.environ.get(name)
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
        self._undo.append(lambda: os.environ.__setitem__(name, old) if old is not None else os.environ.pop(name, None))

    def __enter__(self) -> "_Sandbox":
        try:
            self._enter()
        except BaseException:
            self.__exit__()
            raise
        return self

    def _enter(self) -> None:
        cwd = os.getcwd()
        self._undo.append(lambda: os.chdir(cwd))
        os.chdir(self.root)
        if Path.cwd().resolve() != self.root or not Path("state/mainnet/ARMED").resolve().is_relative_to(self.root):
            raise _DrillFailure("SANDBOX_FAILED", "the drill could not move into its temporary folder")

        def refuse(*a, **k):
            raise OSError(errno.ENETUNREACH, "network refused inside a DR drill")
        for obj, name in ((socket.socket, "connect"), (socket.socket, "connect_ex"), (socket, "create_connection"),
                          (socket, "getaddrinfo")):
            self.set(obj, name, refuse)
        for name in ("APEX_ALERT_URL", "APEX_HEARTBEAT_URL", "HL_MAINNET_ADDRESS", "HL_MAINNET_AGENT_KEY"):
            self.env(name, None)
        self.env("APEX_HOST_ID", _HOST)
        self.output = io.StringIO()                         # the loop's own prints stay out of the caller's output
        self.set(sys, "stdout", self.output)
        self.set(sys, "stderr", self.output)
        try:
            from apex import alert_config
            self.set(alert_config, "FILE", self.root / "alerts.json")
        except Exception:                                    # no alert config module: nothing to keep away from
            pass

    def __exit__(self, *exc: object) -> None:
        while self._undo:
            try:
                self._undo.pop()()
            except Exception:                                # every undo runs even when one fails
                pass
        shutil.rmtree(self.root, ignore_errors=True)

    def full_disk(self) -> dict:
        """Every write of bytes under the sandbox raises ENOSPC (the open succeeds, as on a really full disk); reads and renames work."""
        real_open, root, state = builtins.open, os.path.normcase(str(self.root)), {"on": True}

        class Full:
            def __init__(self, f):
                self._f = f

            def write(self, *a, **k):
                raise OSError(errno.ENOSPC, "No space left on device")
            writelines = write

            def __getattr__(self, n):
                return getattr(self._f, n)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self._f.close()

        def fake(file, mode="r", *a, **k):
            f = real_open(file, mode, *a, **k)
            if not state["on"] or isinstance(file, int) or not any(c in mode for c in "wax+"):
                return f
            if os.path.normcase(os.path.abspath(os.fspath(file))).startswith(root):
                return Full(f)
            return f
        self.set(builtins, "open", fake)
        self.set(io, "open", fake)
        return state


# ---- the mainnet drills: the real one_pass on a mocked Hyperliquid -----------------------------------------------------------------------
class _Resp:
    def __init__(self, j: object) -> None:
        self.j = j

    def raise_for_status(self) -> None:
        pass

    def json(self) -> object:
        return self.j


class _HlWorld:
    """Hyperliquid as the loop sees it: the account, prices, the approved agent, a ccxt stand-in that fills market orders by moving the
    positions, and (stops=True) resting reduce-only trigger orders that create_order places and cancel_orders removes."""

    def __init__(self, M, agent: str, stops: bool) -> None:
        self.M, self.stops = M, stops
        self.equity, self.pos, self.down = 5000.0, {}, False
        self.mids = {"BTC": "100000", "ETH": "3000", "HYPE": "40", "SOL": "150"}
        self.agents = [{"address": agent.lower(), "name": "apex"}]
        self.sent, self.events, self.open, self.actions = [], [], [], []
        self.markets = {f"{c}/USDC:USDC": {"base": c, "swap": True, "quote": "USDC"} for c in self.mids}
        self.urls = {"api": {"public": M.MAINNET_API, "private": M.MAINNET_API}}
        self.options = {}

    def _net(self) -> None:
        if self.down:
            import requests
            raise requests.ConnectionError("network down (drill)")

    def post(self, url, json=None, timeout=None):
        self._net()
        t, dex = json["type"], json.get("dex")
        if t == "clearinghouseState":
            if dex:
                return _Resp({"marginSummary": {"accountValue": "0", "totalMarginUsed": "0"}, "assetPositions": []})
            return _Resp({"marginSummary": {"accountValue": str(self.equity), "totalMarginUsed": "0"},
                          "assetPositions": [{"position": {"coin": c, "szi": str(q)}} for c, q in self.pos.items()]})
        answers = {"userAbstraction": "default", "spotClearinghouseState": {"balances": []}, "extraAgents": self.agents,
                   "subAccounts": None, "userFillsByTime": [], "frontendOpenOrders": []}
        if t in answers:
            return _Resp(answers[t])
        if t == "allMids":
            return _Resp({} if dex else self.mids)
        if t == "metaAndAssetCtxs":
            names = [] if dex else list(self.mids)
            return _Resp([{"universe": [{"name": c} for c in names]}, [{"funding": "0.00001"} for _ in names]])
        raise _DrillFailure("MOCK_VENUE_GAP", f"the mocked venue has no answer for {t!r}")

    def load_markets(self):
        return self.markets

    def amount_to_precision(self, sym, q):
        return q

    def price_to_precision(self, sym, p):
        return p

    def privatePostExchange(self, request, *a, **k):
        self.actions.append(request)
        return {"status": "ok"}

    def fetch_open_orders(self, symbol=None, since=None, limit=None, params=None):
        self._net()
        return [] if (params or {}).get("dex") else [{"clientOrderId": r["cloid"], "info": dict(r)} for r in self.open]

    def cancel_orders(self, ids, symbol, params):
        self._net()
        self.events.append("cancel")
        self.open = [r for r in self.open if r["cloid"] not in params["clientOrderId"]]

    def create_order(self, sym, typ, side, amt, px, params):
        self._net()
        coin = sym.split("/")[0]
        if "stopLossPrice" in params:
            self.events.append("stop")
            self.open.append({"coin": coin, "cloid": params["clientOrderId"], "side": "B" if side == "buy" else "A", "sz": str(amt),
                              "triggerPx": str(px)})
            return {"status": "waitingForTrigger"}
        self.events.append("order")
        self.sent.append({"coin": coin, "side": side, "amt": amt, "reduce": params.get("reduceOnly"), "cloid": params.get("clientOrderId")})
        self.pos[coin] = self.pos.get(coin, 0.0) + (amt if side == "buy" else -amt)
        if abs(self.pos[coin]) < 1e-12:
            del self.pos[coin]
        return {"filled": amt, "average": float(self.mids[coin])}

    def held(self) -> set:
        return {c for c, q in self.pos.items() if q}

    def stopped(self) -> set:
        return {r["coin"] for r in self.open}


def _armed_mainnet(sb: _Sandbox, mods: Mapping, stops: bool = True):
    """The e2e harness of tests/test_mainnet_e2e.py, armed through the real arm() (signed, shipped defaults), with only the venue and
    the slow outside reads replaced. Returns (mainnet, world, said, env)."""
    import pandas as pd
    from eth_account import Account
    M, se, hx, dyn = (mods["apex.live." + n] for n in ("mainnet", "stack_exec", "hl_core_exec", "dynamic"))
    key = "0x" + "11" * 32                                     # a throwaway signer made up for the drill, never a real wallet's key
    agent = str(Account.from_key(key).address)
    world, said = _HlWorld(M, agent, stops), []
    sb.set(dyn, "mainnet_shares", lambda *a, **k: {"sleeves": {}, "carry": 1.0, "proposals": []})
    sb.set(dyn, "throttle", lambda *a, **k: 1.0)
    sb.set(M, "mainnet_extras", lambda now: ({}, []))
    sb.set(se, "margin_modes", lambda *a, **k: {})
    sb.set(se, "usdc_rates", lambda *a, **k: {})
    sb.set(se, "weekend_of", lambda now: (now.floor("D"), False, False))
    sb.set(hx, "CONFIRM_S", 0)
    sb.set(M, "_alert", lambda msg, *a, **k: said.append(str(msg)) or True)
    sb.set(M, "testnet_health", lambda now, runner: (True, "ok"))
    sb.set(M, "make_exchange", lambda *a, **k: world)
    sb.set(M, "LOCK_WAIT_S", 0.5)
    Path("state/fund/hl_shadow").mkdir(parents=True, exist_ok=True)
    as_of = (pd.Timestamp.now(tz="UTC").tz_localize(None) - pd.Timedelta(days=1)).date()
    Path("state/fund/hl_shadow/stack_n_targets.json").write_text(json.dumps({
        "as_of": str(as_of), "binance_sleeve_perps": {"BTC": 0.10, "ETH": -0.10, "SOL": 0.05},
        "hype_sleeve": {"spot_HYPE": 0.0, "perp_HYPE": 0.0}}), encoding="utf-8")
    M.BOOK.mkdir(parents=True, exist_ok=True)
    M.set_config({"address": _ADDR, "agent_address": agent})
    M._save(M.CONFIG, {**M.config(), "allow_non_unified_mode": True, **({"exch_stops": True} if stops else {})})
    M.LAUNCHER.write_text("owner's", encoding="utf-8")
    green = lambda now=None, post=None, cfg=None: {"items": [{"key": "armed", "ok": False, "label": "x"}]}     # noqa: E731
    M.arm(M.arm_phrase(), check=green)
    if not M.armed() or not str(M.ARMED.resolve()).startswith(str(sb.root)):
        raise _DrillFailure("SANDBOX_FAILED", "arm() did not arm inside the drill's temporary folder")
    return M, world, said, {"HL_MAINNET_ADDRESS": _ADDR, "HL_MAINNET_AGENT_KEY": key, "APEX_HOST_ID": _HOST}


def _open_book(M, world, env) -> None:
    M.one_pass(env=env, post=world.post)
    if len(world.pos) != 3 or (world.stops and len(world.open) != 3):
        raise _DrillFailure("SETUP_FAILED", f"the first armed pass opened {len(world.pos)} legs and {len(world.open)} stops, not 3 and 3")


def _e03(mods: Mapping) -> list[dict]:
    checks = []
    with _Sandbox() as sb:                                   # the line drops as the first close goes out
        M, world, _, env = _armed_mainnet(sb, mods)
        _open_book(M, world, env)
        checks.append(_check("flatten_keeps_stops_on_by_default", M.switch_on("flatten_keeps_stops"), M.switch_on("flatten_keeps_stops"), True))
        M.FLATTEN.write_text("owner", encoding="utf-8")
        del world.events[:]
        real = world.create_order

        def drop(sym, typ, side, amt, px, params):
            if "stopLossPrice" not in params:
                world.down = True
            return real(sym, typ, side, amt, px, params)
        world.create_order = drop
        try:
            M.one_pass(env=env, post=world.post, limits_only=True)
        except Exception:                                    # the pass may fail: what matters is what the account is left with
            pass
        held, stopped = world.held(), world.stopped()
        checks += [_check("cut_off_flatten_leaves_a_position", bool(held), len(held), ">0"),
                   _check("every_held_position_keeps_its_stop", held <= stopped, ",".join(sorted(held - stopped)) or "none", "none"),
                   _check("no_stop_cancelled_before_the_closes", "cancel" not in world.events, world.events.count("cancel"), 0)]
    with _Sandbox() as sb:                                   # a clean FLATTEN: closes first, the stops after
        M, world, _, env = _armed_mainnet(sb, mods)
        _open_book(M, world, env)
        M.FLATTEN.write_text("owner", encoding="utf-8")
        del world.events[:]
        out = M.one_pass(env=env, post=world.post, limits_only=True)
        ev = world.events
        order_then_cancel = "order" in ev and "cancel" in ev and max(i for i, e in enumerate(ev) if e == "order") < ev.index("cancel")
        checks += [_check("flatten_closes_the_book", out.get("status") == "flattened" and not world.pos, out.get("status"), "flattened"),
                   _check("stops_cancelled_only_after_the_closes", order_then_cancel and "stop" not in ev, "".join(e[0] for e in ev), "o..c"),
                   _check("no_stop_left_after_the_book_is_flat", world.open == [], len(world.open), 0)]
    with _Sandbox() as sb:                                   # R-016 (#633): FLATTEN on a full disk
        M, world, _, env = _armed_mainnet(sb, mods, stops=False)
        world.pos = {"BTC": 0.01, "ETH": -0.3}
        M.FLATTEN.write_text("owner", encoding="utf-8")
        sb.full_disk()
        out = M.one_pass(env=env, post=world.post)
        cloids = [s["cloid"] for s in world.sent]
        tag = M.ORDER_PREFIX + M.xs.host_tag(_HOST)
        checks += [_check("full_disk_flatten_closes_the_book", out.get("status") == "flattened" and not world.pos, out.get("status"), "flattened"),
                   _check("full_disk_flatten_sends_reduce_only", len(world.sent) == 2 and all(s["reduce"] for s in world.sent),
                          len(world.sent), "2 reduce-only"),
                   _check("full_disk_closes_one_host_tagged_id_each", len(set(cloids)) == len(cloids) and all(c.startswith(tag) for c in cloids),
                          len(set(cloids)), len(cloids)),
                   _check("full_disk_loop_stays_armed", bool(M.armed()), bool(M.armed()), True)]
    return checks


def _e04(mods: Mapping) -> list[dict]:
    checks = []
    zero = lambda *a, **k: {"sleeves": {}, "carry": 0.0, "proposals": []}     # noqa: E731  (the owner set every share to 0)
    with _Sandbox() as sb:
        M, world, said, env = _armed_mainnet(sb, mods)
        _open_book(M, world, env)
        sb.set(mods["apex.live.dynamic"], "mainnet_shares", zero)
        n, told = len(world.sent), len(said)
        out = M.one_pass(env=env, post=world.post)
        again = M.one_pass(env=env, post=world.post)
        held, stopped = world.held(), world.stopped()
        close_only = [m for m in said[told:] if "CLOSE-ONLY" in m]
        checks += [_check("positions_open_never_disarms", out.get("status") != "disarmed" and bool(M.armed()), out.get("status"), "not disarmed"),
                   _check("close_only_policy_set", bool(out.get("close_only_policy")), bool(out.get("close_only_policy")), True),
                   _check("nothing_sent_while_close_only", world.sent[n:] == [], len(world.sent) - n, 0),
                   _check("every_open_position_keeps_its_stop", bool(held) and held <= stopped, ",".join(sorted(held - stopped)) or "none", "none"),
                   _check("owner_told_close_only_once", len(close_only) == 1 and again.get("status") != "disarmed", len(close_only), 1)]
    with _Sandbox() as sb:
        M, world, _, env = _armed_mainnet(sb, mods)
        _open_book(M, world, env)
        world.pos = {}
        sb.set(mods["apex.live.dynamic"], "mainnet_shares", zero)
        out = M.one_pass(env=env, post=world.post)
        checks += [_check("flat_account_disarms", out.get("status") == "disarmed" and not M.armed(), out.get("status"), "disarmed"),
                   _check("flat_account_stops_cancelled", world.open == [], len(world.open), 0)]
    return checks


def _m1(mods: Mapping) -> list[dict]:
    from apex.desk.execution import Order
    checks = []
    for label in ("halt", "global_halt"):
        with _Sandbox() as sb:
            M, world, _, env = _armed_mainnet(sb, mods, stops=False)
            _open_book(M, world, env)
            flag = M.HALT if label == "halt" else M.GLOBAL_HALT
            flag.parent.mkdir(parents=True, exist_ok=True)
            flag.write_text("telegram /halt all\n" if label == "global_halt" else "owner", encoding="utf-8")
            n = len(world.sent)
            out = M.one_pass(env=env, post=world.post)
            halted_sends = len(world.sent) - n
            word = "GLOBAL_HALT" if label == "global_halt" else "HALT"
            refused = M.MainnetVenue(world, _ADDR, 5000.0, world.post).submit(Order("BTC", 1, 0.001, False, 100000.0, "0x9"))
            world.equity = 4400.0                            # a 12 % fall while halted: past the 10 % drawdown limit
            limits = M.one_pass(env=env, post=world.post, limits_only=True)
            closes = world.sent[n:]
            checks += [_check(f"{label}_full_pass_runs_limits_only", out.get("full") is False and word in str(out.get("halt", "")),
                              out.get("full"), False),
                       _check(f"{label}_full_pass_sends_nothing", halted_sends == 0, halted_sends, 0),
                       _check(f"{label}_opens_nothing", not any(not s["reduce"] for s in closes), sum(1 for s in closes if not s["reduce"]), 0),
                       _check(f"{label}_venue_refuses_an_opening_order", not refused.ok and "HALT" in str(refused.error), refused.ok, False),
                       _check(f"{label}_drawdown_limit_still_flattens", limits.get("status") == "flattened" and not world.pos and bool(closes),
                              limits.get("status"), "flattened")]
    return checks


# ---- the carry drills: the real CarryLiveRunner on the two-venue simulator -------------------------------------------------------------
class _Carry:
    def __init__(self, sb: _Sandbox, mods: Mapping) -> None:
        from decimal import Decimal as D

        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        self.D, self.mods = D, mods
        self.LR, self.X, self.E, self.gate, S = (mods["apex.carry_exec." + n] for n in ("live_runner", "executor", "engine", "gate", "sim"))
        key = Ed25519PrivateKey.generate()                   # ephemeral, in memory only, for this drill's ARMED record
        pub = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
        sb.set(self.gate, "LIVE_ORDER_CAPABLE", True)
        sb.set(self.gate, "OWNER_ARMING_KEYS", (pub,))
        sb._undo.append(self.gate.reset_runtime)
        self.gate.reset_runtime()
        self.clock = S.SimClock()
        m = S.SimMarket({"SOL": S.CoinSim(mid=D("100"), level_qty=D("200"))}, seed=7)
        self.bn = S.SimBinance(m, self.clock, seed=1, balances={"USDT": D("20000")})
        self.hl = S.SimHyperliquid(m, self.clock, seed=2, account_value=D("20000"))
        self.hl.funding, self.hl.margin_lev = {"SOL": D("0.0000125")}, D("5")
        self.dir = sb.root / "carry_live" / "production"
        self.dir.mkdir(parents=True)
        import datetime as dt
        at = dt.datetime.fromtimestamp(self.clock.wall_ms() / 1000 - 3600, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        rec = {"by": "owner", "at": at, "host": _HOST, "stage": "ceiling", "cap_usdc": "30000", "pair_cap_usdc": "20000"}
        (self.dir / "ARMED").write_text(json.dumps(self.gate.sign_armed(rec, key)), encoding="utf-8")
        g = self.gate
        self.grant = lambda env, d, wall, flag: g.Grant(g.PRODUCTION, _HOST, D("30000"), D("20000"), at, False, "", "drill")

    def runner(self, logs: list, alert=None):
        D, E, X = self.D, self.E, self.X
        if type(self.bn).__module__ != "apex.carry_exec.sim" or type(self.hl).__module__ != "apex.carry_exec.sim":
            raise _DrillFailure("SANDBOX_FAILED", "a carry drill runs on the simulator only")
        cfg = E.Config(clip_usdc=D("300"), pair_cap_usdc=D("1500"), total_cap_usdc=D("3000"))
        return self.LR.CarryLiveRunner(self.LR.LIVE_MAINNET_CANARY, self.dir, bn=self.bn, hl=self.hl,
                                       targets_fn=X.fixed_targets({"SOL": D("1500")}), wall_ms=self.clock.wall_ms,
                                       mono_ms=self.clock.mono_ms, sleep=self.clock.sleep, cfg=cfg,
                                       rc=X.RunConfig(coins=("SOL",), lock_stale_ms=30_000), env={"APEX_HOST_ID": _HOST},
                                       global_halt_paths=(self.dir / "GH",), log=logs.append, grant_fn=self.grant, alert=alert)

    def passes(self, r, n: int, step: int = 20_000) -> list:
        reps = []
        for _ in range(n):
            reps.append(r.run_pass())
            self.clock.advance(step)
        return reps

    def build_book(self) -> None:
        r = self.runner([])
        try:
            self.passes(r, 12)
        finally:
            r.stop()
        self.gate.reset_runtime()
        if not (self.hl.pos.get("SOL", 0) < 0 and self.bn.free.get("SOL", 0) > 0):
            raise _DrillFailure("SETUP_FAILED", "the canary book did not open on the simulator")

    def sent(self) -> int:
        return sum(self.hl.sends.values()) + sum(self.bn.sends.values())

    def opens(self, reps: list) -> int:
        return sum(1 for rep in reps for o in rep["orders"] if o["kind"] == self.E.OPEN)

    def duplicates(self) -> int:
        return len(self.hl.duplicates()) + len(self.bn.duplicates())


def _r6(mods: Mapping) -> list[dict]:
    checks = []
    with _Sandbox() as sb:                                   # the journal on a full disk with FLATTEN asked for
        c = _Carry(sb, mods)
        inflight, fsutil = mods["apex.live.inflight"], mods["apex.fsutil"]
        full = {"on": False, "hits": 0}

        def guard(real):
            def f(*a, **k):
                if full["on"]:
                    full["hits"] += 1
                    raise OSError(errno.ENOSPC, "No space left on device")
                return real(*a, **k)
            return f
        for obj, name in ((inflight, "append_lines"), (fsutil, "write_durable"), (fsutil, "replace_retry")):
            sb.set(obj, name, guard(getattr(obj, name)))
        logs: list = []
        r = c.runner(logs)
        try:
            c.passes(r, 4)
            built = r.ex.pairs["SOL"].spot > 0 and r.journal_down is None
            full["on"] = True
            (c.dir / c.X.FLATTEN).write_text("", encoding="utf-8")
            reps = c.passes(r, 20, step=500)
            down = r.journal_down
            full["on"] = False
            back = r.run_pass()
        finally:
            r.stop()
        recs = c.X.Journal(c.dir / c.X.JOURNAL).read()
        pairs, _, cloids = c.X.replay(recs, r.cfg)
        spot, perp = r.ex.pairs["SOL"].spot, r.ex.pairs["SOL"].perp
        checks += [_check("book_built_before_the_fault", built, built, True),
                   _check("journal_fault_drops_to_reduce_only", down is not None and down.get("reason") == "ENOSPC"
                          and all(x["flags"]["reduce_only"] for x in reps), (down or {}).get("reason"), "ENOSPC"),
                   _check("journal_less_opens_nothing", c.opens(reps) == 0 and c.hl.flip_attempts == 0, c.opens(reps), 0),
                   _check("journal_less_flatten_closes_both_legs", c.hl.pos.get("SOL", 0) == 0 and spot * c.D("100") <= r.cfg.dust_usdc,
                          f"hl {c.hl.pos.get('SOL', 0)} spot {spot}", "flat"),
                   _check("one_journal_down_alert", sum("ALERT JOURNAL DOWN" in s for s in logs) == 1,
                          sum("ALERT JOURNAL DOWN" in s for s in logs), 1),
                   _check("resumes_by_itself_once_space_returns", r.journal_down is None and back["journal_down"] is None
                          and sum("JOURNAL RESUMED" in s for s in logs) == 1, r.journal_down is None, True),
                   _check("journal_replays_to_the_book", pairs["SOL"].spot == spot and pairs["SOL"].perp == perp and cloids == r.ex.cloids,
                          "match" if pairs["SOL"].spot == spot and pairs["SOL"].perp == perp else "drift", "match")]
    with _Sandbox() as sb:                                   # a second runner takes the state lock over (#655)
        c = _Carry(sb, mods)
        phone: list = []
        a = c.runner([], alert=lambda text, nid: phone.append(text) or True)
        b = c.runner([])
        lost, holder = 0, None
        try:
            a.run_pass()
            c.clock.advance(31_000)                          # past lock_stale_ms: the first looks hung
            b.start()
            before = c.sent()
            for _ in range(3):
                try:
                    a.run_pass()
                except c.LR.LockLost:
                    lost += 1
            a.wait_alerts()
            guard_says = a.clip_guard(None)
            a.stop()
            holder = (c.dir / ".lock").exists() and b.ex.lock.owner() == "mine"
            after = c.sent()
        finally:
            a.stop()
            b.stop()
        checks += [_check("lock_lost_stops_every_pass", lost == 3, lost, 3),
                   _check("lock_lost_sends_nothing_more", after == before, after - before, 0),
                   _check("lock_lost_guard_refuses_all", "lock lost" in guard_says, guard_says[:40], "lock lost"),
                   _check("lock_lost_reaches_the_phone_once", len(phone) == 1 and "ALERT LOCK LOST" in phone[0], len(phone), 1),
                   _check("new_holders_lock_untouched", bool(holder), bool(holder), True)]
    return checks


def _r7(mods: Mapping) -> list[dict]:
    checks = []
    with _Sandbox() as sb:
        c = _Carry(sb, mods)
        c.build_book()
        D, E, X = c.D, c.E, c.X
        journal_book = (c.bn.free["SOL"], c.hl.pos["SOL"])
        c.hl.pos["SOL"] += D("5")                            # 5 SOL of the short closed outside the journal while it was down
        c.clock.advance(120_000)
        logs: list = []
        r = c.runner(logs)
        try:
            r.start()
            replayed = r.ex.pairs["SOL"].perp == journal_book[1]
            boot_ok, read_ok, hold = r.boot.ok, r.boot.read_ok, r.drift_hold is not None
            halt = c.dir / X.HALT
            halt_text = halt.read_text(encoding="utf-8") if halt.exists() else ""

            def it(venue, side, role, kind):
                return E.Intent("0xd", venue, "SOL", "SOL", side, D("1"), D("100"), None, D("10"), side == E.BUY and venue == E.HL,
                                role, kind, 1, 0)
            refused = [r.clip_guard(it(E.HL, E.SELL, E.HEDGE, E.OPEN)), r.clip_guard(it(E.BN, E.BUY, E.LEAD, E.OPEN)),
                       r.clip_guard(it(E.BN, E.BUY, E.UNWIND, E.REPAIR))]
            reps = c.passes(r, 6)
        finally:
            r.stop()
        drift = [x for x in X.Journal(c.dir / X.JOURNAL).read() if x.get("event") == "BOOT_RECONCILE_DRIFT"]
        checks += [_check("restart_replays_the_journal", replayed, "replayed" if replayed else "not", "replayed"),
                   _check("boot_drift_detected", boot_ok is False and read_ok is True, boot_ok, False),
                   _check("boot_drift_writes_halt", "boot reconciliation drift" in halt_text, bool(halt_text), True),
                   _check("boot_drift_journaled_once", len(drift) == 1, len(drift), 1),
                   _check("drift_hold_set", hold, hold, True),
                   _check("hold_refuses_everything_that_adds_exposure", all("drift hold" in s for s in refused),
                          sum("drift hold" in s for s in refused), len(refused)),
                   _check("restart_passes_halted_reduce_only", all(x["flags"]["halt"] and x["flags"]["reduce_only"] for x in reps),
                          sum(1 for x in reps if x["flags"]["reduce_only"]), len(reps)),
                   _check("restart_opens_nothing", c.opens(reps) == 0, c.opens(reps), 0),
                   _check("no_client_id_resent_across_the_restart", c.duplicates() == 0, c.duplicates(), 0)]
    return checks


_DRILLS: dict[str, Callable[[Mapping], list[dict]]] = {E03: _e03, E04: _e04, M1: _m1, R6: _r6, R7: _r7}


# ---- running ---------------------------------------------------------------------------------------------------------------------------
def run_behaviour_drill(drill_id: str, root: Path = ROOT) -> dict:
    """Run one behaviour drill against the modules of the checkout at root. Never raises for a drill's own failure: a missing or broken
    module, a drill that raises, a failed check or no checks at all is a FAIL with its reason."""
    if drill_id not in _DRILLS:
        raise ValueError(f"unknown behaviour drill {drill_id!r}")
    base = {"drill_id": drill_id, "evidence": BEHAVIOUR_EXERCISED, "targets": list(TARGET_MODULES[drill_id]), "metrics": {}}
    with _RUN_LOCK:
        try:
            mods = _import_targets(drill_id, Path(root))
            checks = _DRILLS[drill_id](mods)
        except _DrillFailure as exc:
            return {**base, "status": "FAIL", "passed": False, "checks": [], "reasons": [exc.code], "detail": exc.detail[:160]}
        except Exception as exc:                             # anything the code under drill raises fails the drill
            return {**base, "status": "FAIL", "passed": False, "checks": [], "reasons": ["DRILL_RAISED"],
                    "detail": f"{type(exc).__name__}"[:160]}
    if not checks:
        return {**base, "status": "FAIL", "passed": False, "checks": [], "reasons": ["NO_CHECKS"], "detail": "the drill checked nothing"}
    failed = [c["check"] for c in checks if not c["ok"]]
    return {**base, "status": "FAIL" if failed else "PASS", "passed": not failed, "checks": checks, "reasons": failed, "detail": ""}


def run_behaviour_drills(root: Path = ROOT) -> dict:
    """All five behaviour drills in fixed order, and the code they ran (commit, dirty flag, SHA-256 of each drilled file)."""
    return {"code_under_test": code_under_test(Path(root)), "drills": [run_behaviour_drill(d, Path(root)) for d in BEHAVIOUR_IDS]}
