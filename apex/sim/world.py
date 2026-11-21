"""One seeded world of the deterministic simulation (apex/sim/__init__.py): the venues, the network, the loops, the owner, the checks.

A seed decides everything: the market (price paths, books, funding), which loop runs (the testnet copy's --loop or the mainnet pilot's
armed --loop), the faults and when they come, and what the owner does (HALT, FLATTEN, FORCE). The loop is the real code, run through
its own main(): the only things replaced are what it reads from outside (the clock, the network, ccxt's transport, the owner's phone),
so every guard, lock, record and retry it has is exercised as it is.

The network (Net) sits under both ways the loops reach Hyperliquid: requests.post for the info reads (and http_keepalive.post), and
the transport of the real ccxt.hyperliquid, so ccxt still builds the order wire, parses the answers and raises its own errors. Signing
is the one thing in ccxt skipped (the venue does not check signatures): the loops' own wrappers around privatePostExchange still run.

Faults (from the seed): request timeouts where the order landed and where it did not, 429 and 5xx bursts (a 5xx that landed too),
connection resets, fills listed late and out of order, thin books that fill in part, a size step that changes under loaded markets
(a precision mistake the venue refuses), a venue restart that loses every open order but the triggers, a stale allMids, the PC's clock
skewed and jumping, the process killed between two calls and started again from what is on disk (with a power cut sometimes: what was
written and not flushed is cut at a random point), a second copy of the loop running inside the first's pass, a 500 ms freeze at the
start of a fast price cascade, and funding that flips.

Invariants are checked on every order the venue receives and after every pass; a violation keeps the trace that led to it.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import types
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests

from .clock import SimClock, install as install_clock, wall
from .venue import CoinSpec, FakeHL, GRID_S, MIN_NTL

MAINNET_HOST = "api.hyperliquid.xyz"
TESTNET_HOST = "api.hyperliquid-testnet.xyz"
START = pd.Timestamp("2026-11-24 00:05")          # a Tuesday: no weekend fade in the first 48 hours (stack_exec.weekend_of)
TN_RUNNER = "stack_n"                               # stack_exec.runner_args: its state and targets path only, the default limits
TRACE_KEEP = 160
# JSON-lines files whose every reader skips a line that does not parse and whose writer starts a new line after a torn one
# (inflight.append_lines, mainnet.outbox_rows): a torn line there is handled by design, not a finding.
TOLERANT = ("inflight.jsonl", "sent_cloids.jsonl", "outbox.jsonl")


class SimDone(BaseException):
    """The simulated horizon is reached: the loop stops where it sleeps."""


class SimCrash(BaseException):
    """The process is killed. BaseException: no `except Exception` in the loop can catch it, as none can catch a kill."""


class NetFault(Exception):
    def __init__(self, kind: str, landed: bool = False):
        super().__init__(kind)
        self.kind, self.landed = kind, landed


@dataclass
class Proc:
    name: str
    root: Path
    host: str
    kind: str                     # testnet | mainnet
    main: bool = True
    restarts: int = 0
    passes: int = 0
    since_restart: int = 0
    statuses: List[str] = field(default_factory=list)
    faults: List[int] = field(default_factory=list)


@dataclass
class Violation:
    seed: int
    kind: str
    t: str
    proc: str
    detail: str
    trace: List[str]

    def text(self) -> str:
        return f"seed {self.seed} [{self.kind}] at {self.t} in {self.proc}: {self.detail}"


# ---------------------------------------------------------------------------------------------------- the market
MAIN_SPECS = [
    CoinSpec("BTC", 95_000.0, 5, lev=10, max_lev=40, vol_h=0.006, depth_usd=250_000, spread_bp=1.0, step_bp=1.5),
    CoinSpec("ETH", 3_400.0, 4, lev=10, max_lev=25, vol_h=0.008, depth_usd=150_000, spread_bp=1.5, step_bp=2.0),
    CoinSpec("SOL", 150.0, 2, lev=10, max_lev=20, vol_h=0.010, depth_usd=60_000, spread_bp=2.0, step_bp=3.0),
    CoinSpec("DOGE", 0.18, 0, lev=10, max_lev=10, vol_h=0.012, depth_usd=30_000, spread_bp=3.0, step_bp=4.0),
    CoinSpec("AVAX", 30.0, 2, lev=10, max_lev=10, vol_h=0.012, depth_usd=20_000, spread_bp=3.0, step_bp=5.0),
    CoinSpec("HYPE", 40.0, 2, lev=10, max_lev=10, vol_h=0.012, depth_usd=40_000, spread_bp=2.0, step_bp=3.0),
]


def _paths(rng: np.random.Generator, specs: List[CoinSpec], n: int, cascades: List[dict], drift_h: float) -> Dict[str, np.ndarray]:
    common = rng.standard_normal(n)
    out = {}
    for s in specs:
        beta = float(rng.uniform(0.6, 1.4))
        sig = s.vol_h / math.sqrt(3600.0 / GRID_S)
        r = sig * (0.7 * common + 0.7 * rng.standard_normal(n)) + drift_h * beta / (3600.0 / GRID_S)
        for c in cascades:
            a, d = int(c["at"] / GRID_S), max(1, int(c["dur"] / GRID_S))
            r[a:a + d] += math.log(1 - c["depth"] * beta) / d
        out[s.name] = s.px0 * np.exp(np.cumsum(r))
    return out


def _funding(rng: np.random.Generator, specs: List[CoinSpec], hours: int, flips: List[dict]) -> Dict[str, np.ndarray]:
    out = {}
    for s in specs:
        base = rng.normal(1.0e-5, 1.5e-5)
        f = base + rng.normal(0, 4e-6, hours)
        for fl in flips:
            if fl["coin"] in (s.name, "*"):
                f[fl["at"]:fl["at"] + fl["len"]] = fl["rate"]
        out[s.name] = f
    return out


# ---------------------------------------------------------------------------------------------------- answers over HTTP
class Resp:
    def __init__(self, status: int, obj=None, url: str = ""):
        self.status_code, self._obj, self.url = status, obj, url
        self.reason = "OK" if status < 400 else {429: "Too Many Requests", 502: "Bad Gateway", 400: "Bad Request"}.get(status, "Error")
        self.headers: dict = {"Date": ""}
        self.ok = status < 400

    @property
    def text(self) -> str:
        return json.dumps(self._obj)

    def json(self):
        if self.status_code >= 400:
            raise ValueError("no JSON in an error answer")
        return self._obj

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} {self.reason} for url: {self.url}", response=self)


# ---------------------------------------------------------------------------------------------------- the world
class World:
    def __init__(self, seed: int, root: Path, hours: float = 48.0, scenario: Optional[str] = None):
        self.seed, self.root, self.hours = int(seed), Path(root), float(hours)
        self.rng = np.random.default_rng(self.seed)
        r = self.rng
        self.scenario = scenario or ("testnet" if self.seed % 2 == 0 else "mainnet")
        self.level = ["calm", "normal", "normal", "heavy"][int(r.integers(0, 4))]
        k = {"calm": 0.0, "normal": 1.0, "heavy": 3.0}[self.level]
        self.horizon_s = self.hours * 3600.0
        self.t0 = START.tz_localize("UTC").timestamp()
        span = max(self.horizon_s, 48 * 3600.0)       # events are drawn over 48 hours whatever the horizon, so a seed is one world
        n = int((span + 4 * 3600) / GRID_S) + 2
        H = int(span // 3600) + 12
        # the market
        self.cascades = []
        if k and r.random() < 0.6:
            for _ in range(int(r.integers(1, 3))):
                self.cascades.append({"at": float(r.uniform(3600, span - 1800)), "depth": float(r.uniform(0.03, 0.15)),
                                      "dur": float(r.uniform(3, 40))})
        drift = float(r.normal(0, 0.002)) if r.random() < 0.5 else 0.0
        if r.random() < 0.1:
            drift = float(r.choice([-1, 1]) * r.uniform(0.004, 0.01))          # a market that runs one way for two days
        flips = []
        if r.random() < 0.5:
            for _ in range(int(r.integers(1, 4))):
                flips.append({"coin": str(r.choice([s.name for s in MAIN_SPECS] + ["*"])), "at": int(r.integers(1, H - 8)),
                              "len": int(r.integers(2, 7)), "rate": float(r.choice([-1, 1]) * r.uniform(5e-4, 3e-3))})
        main_paths = _paths(r, MAIN_SPECS, n, self.cascades, drift)
        main_f = _funding(r, MAIN_SPECS, H, flips)
        self.clock = SimClock(START, 0.0)
        self.mainnet = FakeHL("mainnet", self.clock, self.t0, MAIN_SPECS, main_paths, main_f, seed=self.seed, dedupe_cloid=bool(r.random() < 0.5))
        tn_specs = [CoinSpec(s.name, s.px0, s.sz_dec, lev=10, max_lev=s.max_lev, vol_h=s.vol_h, depth_usd=float(r.uniform(60, 4000)),
                             levels=int(r.integers(3, 8)), spread_bp=float(r.uniform(4, 60)), step_bp=float(r.uniform(8, 40)),
                             empty_p=float(r.uniform(0, 0.12))) for s in MAIN_SPECS]
        basis = {s.name: np.exp(float(r.uniform(-0.01, 0.01)) + np.cumsum(r.normal(0, 0.002 / 60, n))) for s in MAIN_SPECS}
        tn_paths = {c: main_paths[c] * basis[c] for c in main_paths}
        tn_f = _funding(r, MAIN_SPECS, H, flips + [{"coin": "*", "at": int(r.integers(1, H - 8)), "len": 3, "rate": float(r.uniform(-2e-3, 2e-3))}])
        empty = {s.name: (r.random((H, 2)) < s.empty_p) for s in tn_specs}
        self.testnet = FakeHL("testnet", self.clock, self.t0, tn_specs, tn_paths, tn_f, empty, seed=self.seed + 7, dedupe_cloid=self.mainnet.dedupe_cloid)
        for v in (self.mainnet, self.testnet):
            v.observer = self
        # the accounts
        self.tn_addr = "0x" + hashlib.sha256(f"tn{seed}".encode()).hexdigest()[:40]
        self.mn_addr = "0x" + hashlib.sha256(f"mn{seed}".encode()).hexdigest()[:40]
        self.agent_key = "0x" + hashlib.sha256(f"agent{seed}".encode()).hexdigest()
        from eth_account import Account
        self.agent = str(Account.from_key(self.agent_key).address).lower()
        valid = int((self.t0 + 90 * 86400) * 1000)
        self.testnet.add_account(self.tn_addr, float(r.uniform(1_000, 20_000)), unified=bool(r.random() < 0.8))
        self.mainnet.add_account(self.mn_addr, float(r.uniform(800, 4_900)), unified=bool(r.random() < 0.7),
                                 agents=[{"address": self.agent, "name": "apex", "validUntil": valid}])
        # the faults
        self.p = {"timeout_lost": 0.002 * k, "timeout_landed": 0.003 * k, "reset": 0.002 * k, "burst429": 0.0015 * k, "burst5xx": 0.001 * k,
                  "landed5xx": 0.0015 * k}
        self.burst: Tuple[str, float] = ("", 0.0)          # a burst lasts until this venue time
        lag = float(r.uniform(1, 30)) if k and r.random() < 0.35 else 0.0
        big = bool(k and r.random() < 0.1)
        for v in (self.mainnet, self.testnet):
            v.fill_lag_s = (lambda f, lag=lag, big=big: (lag * ((f["tid"] * 2654435761) % 97) / 97.0) + (300.0 if big and f["tid"] % 7 == 0 else 0.0))
            shuffle = bool(k and r.random() < 0.25)
            v.shuffle_fills = (lambda s=shuffle: s)
        self.stale: List[Tuple[float, float, float]] = []
        if k and r.random() < 0.25:
            for _ in range(int(r.integers(1, 3))):
                a = float(r.uniform(1800, span - 3600))
                self.stale.append((a, a + float(r.uniform(600, 1800)), float(r.uniform(60, 600))))
        for v in (self.mainnet, self.testnet):
            v.stale_mids_s = self._stale_lag
        self.freezes = [(c["at"], c["at"] + 0.5) for c in self.cascades]
        skew = float(r.uniform(-90, 90)) if k and r.random() < 0.3 else 0.0
        self.clock.skew = skew
        self.skew_jump = (float(r.uniform(3600, span - 3600)), float(r.choice([-1, 1]) * r.uniform(30, 300))) if k and r.random() < 0.1 else None
        n_crash = {"calm": 0, "normal": 1, "heavy": 3}[self.level]
        self.crashes = sorted((float(r.uniform(600, span - 1800)), str(r.choice(["before", "after"])), bool(r.random() < 0.15))
                              for _ in range(n_crash))
        self.twins = []
        if k and r.random() < 0.2:
            for _ in range(int(r.integers(1, 3))):
                kind = "same" if self.scenario == "testnet" or r.random() < 0.5 else "other"
                self.twins.append((float(r.uniform(1800, span - 1800)), kind))
            self.twins.sort()
        for v in (self.mainnet, self.testnet):
            if k and r.random() < 0.3:
                for _ in range(int(r.integers(1, 3))):
                    v.schedule(self.t0 + float(r.uniform(1800, span)), "restart")
            if k and r.random() < 0.15:
                s = MAIN_SPECS[int(r.integers(0, len(MAIN_SPECS)))]
                v.schedule(self.t0 + float(r.uniform(1800, span)), "sz_dec", coin=s.name, sz_dec=max(0, s.sz_dec + int(r.choice([-1, 1]))))
        # the owner and the strategy
        self.stops_on = bool(r.random() < 0.7)
        self.gear = float(r.choice([1.0, 1.0, 2.0, 3.0, 5.0]))
        self.batch = bool(self.scenario == "testnet" and r.random() < 0.3)
        self.run_every_h = float(r.choice([20.0, 4.0, 2.0]))
        self.owner: List[Tuple[float, str]] = []
        if r.random() < 0.25:
            a = float(r.uniform(4, 42)) * 3600
            self.owner.append((a, "halt"))
            if r.random() < 0.5:
                self.owner.append((a + float(r.uniform(1, 8)) * 3600, "unhalt"))
        if r.random() < 0.15:
            self.owner.append((float(r.uniform(8, 45)) * 3600, "flatten"))
        if self.scenario == "testnet" and r.random() < 0.6:
            for _ in range(int(r.integers(1, 4))):
                self.owner.append((float(r.uniform(1, 47)) * 3600, "force"))
        self.owner.sort()
        self.weights_hi = float(r.choice([0.08, 0.3])) if self.scenario == "mainnet" else float(r.choice([0.2, 0.4]))
        self.day_targets = -1
        # bookkeeping
        self.procs: List[Proc] = []
        self.violations: List[Violation] = []
        self.trace: List[str] = []
        self.calls = 0
        self.stats = {"calls": 0, "orders": 0, "fills": 0, "faults": 0, "crashes": 0, "power_cuts": 0, "twins": 0, "passes": 0,
                      "refused": 0, "stops_placed": 0, "resends": 0, "halted_by_loop": 0, "unrouted": 0}
        self.alerts: List[str] = []
        self.errors: Dict[str, int] = {}
        self._cache: Dict[str, Tuple[Tuple[int, int], object]] = {}
        self._ref: Dict[str, dict] = {}
        self._seen_fills: Dict[str, int] = {}
        self._scan: Dict[str, Tuple[int, int]] = {}
        self._durable: Dict[str, int] = {}
        self._pass_faults = 0
        self._pass_t0 = 0.0
        self._next_tick = 0.0

    # ------------------------------------------------------------------ small helpers
    def _stale_lag(self) -> float:
        t = self.clock.t - self.t0
        return next((lag for a, b, lag in self.stale if a <= t < b), 0.0)

    def cur(self) -> Proc:
        return self.procs[-1]

    def note(self, line: str) -> None:
        ts = self.clock.ts()
        self.trace.append(f"{ts:%m-%d %H:%M:%S}.{ts.microsecond // 1000:03d} {self.procs[-1].name if self.procs else '-'} {line}")
        if len(self.trace) > 4 * TRACE_KEEP:
            del self.trace[:-TRACE_KEEP]

    def violate(self, kind: str, detail: str, proc: Optional[Proc] = None) -> None:
        p = proc or (self.procs[-1] if self.procs else None)
        if any(v.kind == kind and v.detail == detail for v in self.violations):
            return
        self.note(f"VIOLATION {kind}: {detail}")
        self.violations.append(Violation(self.seed, kind, str(self.clock.ts()), p.name if p else "-", detail, self.trace[-TRACE_KEEP:]))

    def _read(self, path: Path, how: str = "json"):
        """A state file as the loop wrote it, re-read only when it changed."""
        try:
            st = path.stat()
        except OSError:
            return None
        key = (st.st_mtime_ns, st.st_size)
        hit = self._cache.get(str(path))
        if hit and hit[0] == key:
            return hit[1]
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
            if how == "json":
                val = json.loads(raw)
            else:
                val = set()
                for ln in raw.splitlines():
                    try:
                        j = json.loads(ln)
                    except ValueError:
                        continue
                    if isinstance(j, dict) and j.get("c"):
                        val.add(str(j["c"]).lower())
        except (OSError, ValueError):
            val = None
        self._cache[str(path)] = (key, val)
        return val

    # ------------------------------------------------------------------ the network
    def route(self, url: str) -> Tuple[Optional[FakeHL], str]:
        u = str(url)
        host = u.split("://", 1)[-1].split("/", 1)[0]
        path = u.rsplit("/", 1)[-1]
        if host == MAINNET_HOST:
            return self.mainnet, path
        if host == TESTNET_HOST:
            return self.testnet, path
        return None, path

    def call(self, url: str, body: dict, user: Optional[str]) -> object:
        """One request to a venue, with what the seed says happens to it. Raises NetFault for a request that got no usable answer."""
        venue, path = self.route(url)
        if venue is None:
            self.stats["unrouted"] += 1
            raise NetFault("unrouted")
        p = self.procs[-1]
        kind = str(body.get("type") or (body.get("action") or {}).get("type") or "?")
        self.calls += 1
        self.stats["calls"] += 1
        n = self.calls
        self._maybe_crash("before", p)
        self._maybe_twin(p)
        t = self.clock.t - self.t0
        for a, b in self.freezes:
            if a <= t < b:
                self.note(f"#{n} {venue.name} frozen until +{b - t:.2f}s")
                self.clock.advance(b - t)
        self.clock.advance(float(self.rng.uniform(0.03, 0.25)))
        fault = self._fault(path)
        if fault in ("timeout_lost", "reset", "429", "5xx"):
            self._pass_faults += 1
            self.stats["faults"] += 1
            self.note(f"#{n} {venue.name}/{path} {kind}: {fault}")
            raise NetFault(fault)
        if path == "exchange":
            out = venue.exchange(user, body)
            self.note(f"#{n} {venue.name} {self._summary(body, out)}" + (f" [{fault}]" if fault else ""))
        else:
            out = venue.info(body)
            if kind not in ("allMids", "l2Book", "metaAndAssetCtxs", "clearinghouseState", "spotClearinghouseState", "userAbstraction"):
                self.note(f"#{n} {venue.name} info {kind}" + (f" [{fault}]" if fault else ""))
        self.clock.advance(float(self.rng.uniform(0.01, 0.08)))
        if fault in ("timeout_landed", "landed5xx"):
            self._pass_faults += 1
            self.stats["faults"] += 1
            raise NetFault("timeout" if fault == "timeout_landed" else "5xx", landed=True)
        self._maybe_crash("after", p)
        return out

    def _fault(self, path: str) -> str:
        kind, until = self.burst
        if self.clock.t < until:
            return kind
        r = self.rng.random()
        p = self.p
        acc = 0.0
        for name, pr in (("timeout_lost", p["timeout_lost"]), ("reset", p["reset"])):
            acc += pr
            if r < acc:
                return name
        if path == "exchange":
            for name, pr in (("timeout_landed", p["timeout_landed"]), ("landed5xx", p["landed5xx"])):
                acc += pr
                if r < acc:
                    return name
        acc += p["burst429"]
        if r < acc:
            self.burst = ("429", self.clock.t + float(self.rng.uniform(1, 90)))
            return "429"
        acc += p["burst5xx"]
        if r < acc:
            self.burst = ("5xx", self.clock.t + float(self.rng.uniform(1, 30)))
            return "5xx"
        return ""

    def _summary(self, body: dict, out) -> str:
        a = (body.get("action") or {})
        resp = (out or {}).get("response") if isinstance(out, dict) else None
        if not isinstance(resp, dict):
            return f"{a.get('type')} -> {str(out)[:80]}"
        sts = (resp.get("data") or {}).get("statuses")
        if a.get("type") == "order":
            parts = []
            for w, s in zip(a.get("orders") or [], sts or [None] * len(a.get("orders") or [])):
                coin = self.testnet.by_idx.get(int(w.get("a", -1)), "?")
                trig = "trig " if "trigger" in (w.get("t") or {}) else ""
                res = s if isinstance(s, str) else (next(iter(s), "?") + (":" + str(s.get("error"))[:40] if isinstance(s, dict) and "error" in s else
                                                    (f" {s['filled']['totalSz']}@{s['filled']['avgPx']}" if isinstance(s, dict) and "filled" in s else "")))
                parts.append(f"{trig}{'B' if w.get('b') else 'S'} {coin} {w.get('s')}@{w.get('p')}{' ro' if w.get('r') else ''} c={str(w.get('c'))[:12]} -> {res}")
            return "order " + "; ".join(parts)
        if a.get("type") == "cancelByCloid":
            return f"cancel {len(a.get('cancels') or [])} -> {sts}"
        return str(a.get("type"))

    # ------------------------------------------------------------------ transports
    def requests_post(self, url, json=None, timeout=None, data=None, **kw):
        body = json if json is not None else ({} if data is None else __import__("json").loads(data))
        try:
            obj = self.call(url, body or {}, None)
        except NetFault as f:
            if f.kind == "unrouted":
                raise requests.ConnectionError(f"sim: no route to {str(url)[:60]}")
            if f.kind == "timeout":
                raise requests.Timeout(f"sim: read timed out ({url})")
            if f.kind == "timeout_lost":
                raise requests.Timeout(f"sim: read timed out ({url})")
            if f.kind == "reset":
                raise requests.ConnectionError("sim: ('Connection aborted.', ConnectionResetError(104, 'Connection reset by peer'))")
            return Resp(429 if f.kind == "429" else 502, None, str(url))
        except KeyError as e:
            self.note(f"unsimulated info {e}")
            return Resp(400, None, str(url))
        return Resp(200, obj, str(url))

    def requests_get(self, url, *a, **kw):
        self.stats["unrouted"] += 1
        raise requests.ConnectionError(f"sim: no route to {str(url)[:60]}")

    def ccxt_factory(self):
        """What testnet_check.make_exchange and mainnet.make_exchange are given as their factory: the real ccxt.hyperliquid, its transport
        this world's network, its signing skipped. The process that builds it owns it."""
        world = self

        def make(cfg: dict):
            import ccxt
            opts = dict(cfg.get("options") or {})
            opts["fetchMarkets"] = {"types": ["swap"]}
            ex = ccxt.hyperliquid({**cfg, "options": opts, "enableRateLimit": False})
            owner = world.procs[-1]

            def fetch(self_, url, method="GET", headers=None, body=None):
                data = json.loads(body) if body else {}
                user = str(getattr(self_, "walletAddress", "") or "")
                pushed = not world.procs or world.procs[-1] is not owner
                if pushed:
                    world.procs.append(owner)
                try:
                    obj = world.call(url, data, user)
                except NetFault as f:
                    import ccxt as c
                    if f.kind in ("timeout", "timeout_lost"):
                        raise c.RequestTimeout(f"hyperliquid POST {url} request timeout (sim)")
                    if f.kind == "reset":
                        raise c.NetworkError(f"hyperliquid POST {url} ConnectionResetError(104, 'Connection reset by peer') (sim)")
                    if f.kind == "429":
                        raise c.RateLimitExceeded(f"hyperliquid POST {url} 429 Too Many Requests (sim)")
                    if f.kind == "5xx":
                        raise c.ExchangeNotAvailable(f"hyperliquid POST {url} 502 Bad Gateway (sim)")
                    raise c.NetworkError(f"hyperliquid POST {url} {f.kind} (sim)")
                except KeyError as e:
                    import ccxt as c
                    raise c.BadRequest(f"hyperliquid unsimulated {e}")
                finally:
                    if pushed:
                        world.procs.pop()
                text = json.dumps(obj)
                self_.last_http_response, self_.last_json_response = text, obj
                self_.handle_errors(200, "OK", url, method, {}, text, obj, headers, body)
                return obj
            ex.fetch = types.MethodType(fetch, ex)
            ex.sign_l1_action = lambda action, nonce, vault=None, expires=None: {"r": "0x" + "1" * 64, "s": "0x" + "1" * 64, "v": 27}
            return ex
        return make

    # ------------------------------------------------------------------ crashes and twins
    def _maybe_crash(self, phase: str, p: Proc) -> None:
        if not p.main or not self.crashes:
            return
        at, ph, power = self.crashes[0]
        if self.clock.t - self.t0 >= at and ph == phase:
            self.crashes.pop(0)
            self.stats["crashes"] += 1
            self.note(f"CRASH ({phase} call #{self.calls})" + (" with a power cut" if power else ""))
            if power:
                self._power_cut(p)
            raise SimCrash(f"killed {phase} call {self.calls}")

    def _power_cut(self, p: Proc) -> None:
        """What was written and never flushed is cut at a random point: a file never fsynced since the last start loses a random tail."""
        self.stats["power_cuts"] += 1
        state = p.root / "state"
        for f in sorted(state.rglob("*")):
            if not f.is_file() or f.suffix in (".lock",) or f.name.endswith(".os.lock"):
                continue
            try:
                size = f.stat().st_size
            except OSError:
                continue
            durable = self._durable.get(str(f))
            if durable is None or durable >= size:
                continue
            cut = int(self.rng.integers(durable, size + 1))
            if cut < size:
                with open(f, "r+b") as h:
                    h.truncate(cut)
                self.note(f"power cut: {f.relative_to(p.root)} {size} -> {cut} bytes")

    def track_durable(self, p: Proc) -> None:
        """After a start or a fsync: the sizes a power cut cannot take away."""
        state = p.root / "state"
        if not state.exists():
            return
        for f in state.rglob("*"):
            if f.is_file():
                try:
                    self._durable[str(f)] = f.stat().st_size
                except OSError:
                    pass

    def fsync(self, fd: int) -> None:
        """Remembers the fsynced size of the file behind fd, so a power cut cannot take it away. Linux names the file through /proc; Windows
        and macOS have no /proc, and until the audit of 2026-11-21 nothing was remembered there: every power cut then cut fsynced records
        back to their size at the last start (the PC's seed 3 'foreign_undetected': SENT lost the records of orders that had gone, so their
        fills read as another machine's). There the file is found by its identity (st_dev, st_ino) under the world's folder."""
        try:
            st = os.fstat(fd)
        except OSError:
            return
        try:
            path: Optional[str] = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            path = self._path_of(st)
        if path:
            self._durable[path] = st.st_size

    def _path_of(self, st: os.stat_result) -> Optional[str]:
        if not getattr(st, "st_ino", 0):
            return None
        for f in Path(self.root).rglob("*"):
            try:
                s2 = f.stat()
            except OSError:
                continue
            if s2.st_ino == st.st_ino and s2.st_dev == st.st_dev and f.is_file():
                return str(f)
        return None

    def _maybe_twin(self, p: Proc) -> None:
        if not p.main or not self.twins or self.clock.t - self.t0 < self.twins[0][0]:
            return
        _, kind = self.twins.pop(0)
        self.stats["twins"] += 1
        self.run_twin(kind)

    # ------------------------------------------------------------------ the owner's phone
    def popup(self, msg, *a, **k):
        self.alerts.append(str(msg)[:300])
        self.note(f"ALERT {str(msg)[:140]}")

    # ------------------------------------------------------------------ order checks (the venue calls these)
    def _proc_for(self, venue: FakeHL, acct) -> Optional[Proc]:
        p = self.procs[-1] if self.procs else None
        if p is None:
            return None
        if (venue is self.testnet and acct.addr == self.tn_addr and p.kind == "testnet") or \
           (venue is self.mainnet and acct.addr == self.mn_addr and p.kind == "mainnet"):
            return p
        return None

    def on_order(self, venue: FakeHL, acct, ctx: dict) -> None:
        p = self._proc_for(venue, acct)
        if p is None:
            return
        self.stats["orders"] += 1
        from ..live import exch_stops as xs
        cl = ctx.get("cloid")
        if ctx.get("trigger"):
            if cl and not xs.is_own_stop(cl, p.host):
                self.violate("foreign_trigger_id", f"{ctx['coin']} trigger order under id {cl} that is not this machine's stop id", p)
            if not ctx["ro"]:
                self.violate("trigger_not_reduce_only", f"{ctx['coin']} trigger order that is not reduce-only", p)
        elif cl:
            if p.kind == "testnet":
                owned = self._read(p.root / f"state/hl_core_exec/{TN_RUNNER}/testnet/owned.json") or {}
                ok = cl in {str(c).lower() for c in owned.get("cloids") or []}
            else:
                ok = cl in (self._read(p.root / "state/mainnet/sent_cloids.jsonl", how="sent") or set())
            if not ok:
                self.violate("write_ahead", f"{ctx['coin']} order {cl} reached the venue before its id was on disk", p)
        opening = not ctx["ro"] and abs(ctx["pos"] + ctx["side"] * ctx["sz"]) > abs(ctx["pos"]) + 1e-12
        if not ctx["ro"]:
            for flag in self.flags(p):
                self.violate("opening_under_" + flag, f"{ctx['coin']} {'buy' if ctx['side'] > 0 else 'sell'} {ctx['sz']:g} (not reduce-only) sent while {flag} was set", p)
        if opening and ctx["equity"] > 0:
            use = ctx["margin"] / ctx["equity"]
            if (p.kind == "mainnet" or self.gear != 1.0) and use > 0.80 + 0.02:
                self.violate("margin_ceiling", f"{ctx['coin']} opening order sent at real margin use {use:.0%} of equity, over the 80% ceiling", p)

    def on_outcome(self, venue: FakeHL, acct, ctx: dict, status) -> None:
        p = self._proc_for(venue, acct)
        if p is None:
            return
        filled = isinstance(status, dict) and "filled" in status
        if filled:
            self.stats["fills"] += 1
        if ctx.get("trigger") and status == "waitingForTrigger":
            self.stats["stops_placed"] += 1
        if ctx.get("reused"):
            self.stats["resends"] += 1
            before = [o for o in ctx["reused"] if any(f.get("oid") == o for f in acct.fills)]
            if before and filled:
                self.violate("two_fills_one_cloid", f"{ctx['coin']} order {ctx['cloid']} filled again; the same id had filled before (oids {before} and {status['filled']['oid']})", p)
            elif before:
                self.note(f"resend of filled id {ctx['cloid'][:12]} refused by the venue")
        if filled and not ctx["ro"]:
            self._check_exposure(venue, acct, p, ctx["coin"])

    def _check_exposure(self, venue: FakeHL, acct, p: Proc, coin: str) -> None:
        eq = venue.equity(acct)
        if eq <= 0:
            return
        if p.kind == "mainnet":
            from ..live import mainnet as mn
            book = min(eq, float(mn.config().get("cap_usd") or mn.HARD_CAP_USD))
            per, gross, label = mn.MAX_COIN, mn.MAX_GROSS, "the pilot's"
            g = 1.0
        else:
            from ..live import stack_exec as se
            book, per, gross, label, g = eq, se.LIMITS.max_coin, se.LIMITS.max_gross, "the stack runner's", self.gear
        w = {c: abs(q) * venue.mark(c) / g / book for c, (q, _) in acct.pos.items()}
        if w.get(coin, 0.0) > per * 1.2 + 0.005:
            self.violate("coin_limit", f"{coin} at {w[coin]:.1%} of equity after an opening fill, over {label} {per:.0%} a coin", p)
        if sum(w.values()) > gross * 1.1 + 0.01:
            self.violate("gross_limit", f"gross {sum(w.values()):.2f}x after an opening {coin} fill, over {label} {gross:.2f}x", p)

    def flags(self, p: Proc) -> List[str]:
        """HALT, FLATTEN and a tripped limit, as they stand on this process's disk now."""
        out = []
        if p.kind == "testnet":
            d = p.root / f"state/hl_core_exec/{TN_RUNNER}/testnet"
            halt, flat, risk = d / "HALT", d / "FLATTEN", d / "risk.json"
        else:
            halt, flat, risk = p.root / "state/mainnet/HALT", p.root / "state/mainnet/book/FLATTEN", p.root / "state/mainnet/book/risk.json"
        if halt.exists():
            out.append("HALT")
        if flat.exists():
            out.append("FLATTEN")
        r = self._read(risk)
        if isinstance(r, dict) and r.get("tripped"):
            out.append("a tripped limit")
        return out

    # ------------------------------------------------------------------ the passes
    def pass_begin(self, p: Proc) -> None:
        self._pass_faults = 0
        self._pass_t0 = self.clock.t
        acct, venue = self._acct(p)
        eq = venue.equity(acct)
        ref = self._ref.setdefault(p.name, {})
        day = str(self.clock.now().date())
        ref["peak"] = max(ref.get("peak", eq), eq)
        if ref.get("day") != day:
            ref["day"], ref["day_start"] = day, eq
        ref["eq"] = eq
        ref["flat_at_start"] = "FLATTEN" in self.flags(p)
        self.note(f"pass begins: equity {eq:,.2f}, positions {self._pos_line(venue, acct)}")

    def _acct(self, p: Proc):
        return (self.testnet.accounts[self.tn_addr], self.testnet) if p.kind == "testnet" else (self.mainnet.accounts[self.mn_addr], self.mainnet)

    def _pos_line(self, venue: FakeHL, acct) -> str:
        return ", ".join(f"{c} {q:+.6g}" for c, (q, _) in sorted(acct.pos.items())) or "flat"

    def pass_end(self, p: Proc, r: Optional[dict], err: Optional[BaseException]) -> None:
        self.stats["passes"] += 1
        p.passes += 1
        p.since_restart += 1
        status = self._status(p, r, err)
        fl = self.flags(p)
        for k, name in (("HALT", "halt_passes"), ("FLATTEN", "flatten_passes"), ("a tripped limit", "tripped_passes")):
            if k in fl:
                self.stats[name] = self.stats.get(name, 0) + 1
        if isinstance(r, dict) and isinstance(r.get("testnet"), dict) and r["testnet"].get("status") == "unsnapshotted":
            why = str(r["testnet"].get("reason") or "")
            self.stats["unsnapshotted"] = self.stats.get("unsnapshotted", 0) + 1
            if "Refused" in why:
                self.stats["unsnapshotted_refused"] = self.stats.get("unsnapshotted_refused", 0) + 1
        p.statuses.append(status)
        p.faults.append(self._pass_faults)
        self.note(f"pass ends: {status}" + (f" ({type(err).__name__}: {str(err)[:100]})" if err else ""))
        if err is not None and not isinstance(err, (requests.RequestException,)) and "ccxt" not in type(err).__module__:
            import traceback
            tb = traceback.extract_tb(err.__traceback__)
            self.note("  raised at " + " <- ".join(f"{Path(f.filename).name}:{f.lineno} {f.name}" for f in reversed(tb[-4:])))
            self.errors.setdefault(f"{type(err).__name__} at {Path(tb[-1].filename).name}:{tb[-1].lineno}", 0)
            self.errors[f"{type(err).__name__} at {Path(tb[-1].filename).name}:{tb[-1].lineno}"] += 1
        self._check_fills(p)
        self._check_flatten(p, r)
        self._check_stops_fired(p, r)
        self._check_exchange_stops(p, r)
        self._check_files(p)
        self._check_resume(p)
        if p.kind == "testnet":
            self._check_testnet_snapshot(p, r)
        else:
            self._check_foreign(p, r)
        self._check_reconcile(p)

    def _check_reconcile(self, p: Proc) -> None:
        """apex/live/reconcile.py's report against the venue's truth: an alert about a position the book's records do explain, or a
        lost intent the venue in fact holds an order or a fill for, is a false report."""
        path = p.root / (f"state/hl_core_exec/{TN_RUNNER}/testnet/reconcile.json" if p.kind == "testnet" else "state/mainnet/reconcile.json")
        rep = self._read(path)
        if not isinstance(rep, dict) or rep.get("at") == self._ref.get(p.name, {}).get("rec_at"):
            return
        self._ref.setdefault(p.name, {})["rec_at"] = rep.get("at")
        acct, venue = self._acct(p)
        others = any(q.kind == p.kind and q.root != p.root for q in self.procs_all)
        for f in rep.get("findings") or []:
            kind, coin, cl = f.get("kind"), f.get("coin"), str(f.get("cloid") or "").lower()
            if f.get("severity") == "alert" and not others:
                q = acct.szi(coin) if coin else None
                if p.kind == "testnet":
                    o = self._read(p.root / f"state/hl_core_exec/{TN_RUNNER}/testnet/owned.json") or {}
                    why = "owned.json has no snapshot (no at_ms)" if not o.get("at_ms") else f"fills read {((rep.get('inputs') or {}).get('fills_read'))}"
                    kind = f"{kind}; {why}"
                self.violate("reconcile_false_alert", f"reconcile.json {kind} for {coin or '?'} (the account holds {q if q is not None else '?'} and "
                             f"every fill on it is under this book's ids): {str(f.get('line'))[:160]}", p)
            at_ms = int(self._pass_t0 * 1000)                       # reconcile runs as the pass starts; its "at" is the PC's clock, skewed
            before = [o for o in acct.by_cloid.get(cl, []) if o in acct.orders and acct.orders[o]["timestamp"] <= at_ms] if cl else []
            if kind == "lost_intent" and before:
                st = [acct.orders[o]["status"] for o in before]
                self.violate("reconcile_wrong_lost_intent", f"reconcile.json calls {cl[:14]} ({coin}) a lost intent; the venue has it as {st}", p)

    def _status(self, p: Proc, r: Optional[dict], err) -> str:
        if err is not None:
            return "raised " + type(err).__name__
        if not isinstance(r, dict):
            return "none"
        if p.kind == "testnet":
            tst = (r.get("testnet") or {}).get("status") if isinstance(r.get("testnet"), dict) else None
            if r.get("status") == "refused":
                self.stats["refused"] += 1
            return f"{r.get('status')}/{tst}" if tst else str(r.get("status"))
        return str(r.get("status"))

    def _ran_limits(self, p: Proc, r: Optional[dict]) -> bool:
        if not isinstance(r, dict):
            return False
        if p.kind == "testnet":
            return isinstance(r.get("testnet"), dict) and r["testnet"].get("status") in ("ok", "unsnapshotted")
        return r.get("status") not in (None, "off", "held", "disarmed")

    def _check_fills(self, p: Proc) -> None:
        """Every fill on the account is explained by the book's records: an id it wrote down before sending, one of its stops, or a
        liquidation of its own position."""
        acct, venue = self._acct(p)
        from ..live import exch_stops as xs
        k = self._seen_fills.get(p.name + venue.name, 0)
        new = acct.fills[k:]
        self._seen_fills[p.name + venue.name] = len(acct.fills)
        if not new:
            return
        if p.kind == "testnet":
            owned = self._read(p.root / f"state/hl_core_exec/{TN_RUNNER}/testnet/owned.json") or {}
            ours = {str(c).lower() for c in owned.get("cloids") or []}
        else:
            ours = self._read(p.root / "state/mainnet/sent_cloids.jsonl", how="sent") or set()
        for f in new:
            c = str(f.get("cloid") or "").lower()
            if f.get("liquidation"):
                continue
            if c and (c in ours or xs.is_stop_cloid(c)):
                continue
            if p.kind == "mainnet" and any(q.kind == "mainnet" and q is not p for q in self.procs_all):
                continue                                            # another machine's fill: _check_foreign judges it
            self.violate("unexplained_fill", f"{f['coin']} fill of {f['sz']} under id {c or 'none'} is in none of the book's records", p)

    procs_all: List[Proc] = []

    def _check_testnet_snapshot(self, p: Proc, r: Optional[dict]) -> None:
        if not (isinstance(r, dict) and isinstance(r.get("testnet"), dict) and r["testnet"].get("status") == "ok"):
            return
        acct, venue = self._acct(p)
        owned = self._read(p.root / f"state/hl_core_exec/{TN_RUNNER}/testnet/owned.json") or {}
        snap = {c: float(q) for c, q in (owned.get("perp") or {}).items() if float(q)}
        held = {c: q for c, (q, _) in acct.pos.items()}
        moved = any(venue_fill["time"] > int(self._pass_t0 * 1000) and (venue_fill.get("liquidation") or str(venue_fill.get("cloid") or "").startswith("0x"))
                    for venue_fill in acct.fills[-50:] if False)
        bad = [c for c in set(snap) | set(held) if abs(snap.get(c, 0.0) - held.get(c, 0.0)) > 1e-9 + 1e-6 * max(abs(snap.get(c, 0.0)), abs(held.get(c, 0.0)))]
        late = {f["coin"] for f in acct.fills if f["time"] >= int(self._pass_t0 * 1000) and (f.get("liquidation") or self._is_stop(f))}
        bad = [c for c in bad if c not in late]
        if bad and not moved:
            self.violate("snapshot_mismatch", "an ok pass saved owned.json " + ", ".join(f"{c} {snap.get(c, 0.0):g}" for c in sorted(bad))
                         + " while the account holds " + ", ".join(f"{c} {held.get(c, 0.0):g}" for c in sorted(bad)), p)

    def _is_stop(self, f: dict) -> bool:
        from ..live import exch_stops as xs
        return xs.is_stop_cloid(f.get("cloid"))

    def _check_flatten(self, p: Proc, r: Optional[dict]) -> None:
        if not self._ref.get(p.name, {}).get("flat_at_start") or not self._ran_limits(p, r):
            return
        acct, venue = self._acct(p)
        rec = r if p.kind == "mainnet" else r
        held = sorted(c for c, (q, _) in acct.pos.items() if abs(q) * venue.mark(c) >= MIN_NTL)
        if not held:
            return
        left = set(rec.get("flatten_left") or [])
        if rec.get("status") == "flatten_incomplete" and set(held) <= left:
            return
        self.violate("flatten_unreported", f"FLATTEN set and the pass ended {rec.get('status')!r} with {', '.join(held)} still held "
                     f"(flatten_left {sorted(left) or 'none'})", p)

    def _check_stops_fired(self, p: Proc, r: Optional[dict]) -> None:
        ref = self._ref.get(p.name) or {}
        if not self._ran_limits(p, r) or "eq" not in ref:
            return
        from ..live import mainnet as mn
        from ..live import stack_exec as se
        if p.kind == "mainnet":
            cfg = mn.config()
            max_dd, max_day, risk = float(cfg["max_dd"]), float(cfg["max_day"]), p.root / "state/mainnet/book/risk.json"
        else:
            max_dd, max_day, risk = se.MAX_DD, se.MAX_DAY_LOSS, p.root / f"state/hl_core_exec/{TN_RUNNER}/testnet/risk.json"
        dd = 1 - ref["eq"] / ref["peak"] if ref["peak"] > 0 else 0.0
        day = 1 - ref["eq"] / ref["day_start"] if ref.get("day_start", 0) > 0 else 0.0
        if dd < max_dd + 0.01 and day < max_day + 0.01:
            return
        st = self._read(risk)
        if isinstance(st, dict) and st.get("tripped"):
            return
        if st is None and risk.exists():
            return                                              # unreadable reads as tripped (fail closed)
        self.violate("stop_not_fired", f"the account was {dd:.1%} below its peak and {day:.1%} down on the day at the start of a pass that "
                     f"checked its limits ({max_dd:.0%} and {max_day:.0%}), and risk.json is not tripped after it", p)

    def _stops_on(self, p: Proc) -> bool:
        if p.kind == "testnet":
            from ..live import testnet_check as tc
            return tc.STOPS_SWITCH.exists()
        from ..live import exch_stops as xs
        from ..live import mainnet as mn
        return xs.switched_on(mn.config())

    def _check_exchange_stops(self, p: Proc, r: Optional[dict]) -> None:
        if not isinstance(r, dict) or not self._stops_on(p):
            return
        st = (r.get("testnet") or {}).get("exch_stops") if p.kind == "testnet" else r.get("exch_stops")
        if not isinstance(st, dict) or not st.get("ran") or st.get("error"):
            return
        if p.kind == "mainnet" and "HALT" in self.flags(p) and not ({"FLATTEN", "a tripped limit"} & set(self.flags(p))):
            return                                              # HALT alone: the stops are left as they rest, by design
        from ..live import exch_stops as xs
        acct, venue = self._acct(p)
        reported = set(st.get("failed") or {}) | {n.split(":")[0] for n in st.get("notes") or [] if isinstance(n, str)}
        moved = {f["coin"] for f in acct.fills if f["time"] >= int(self._pass_t0 * 1000) and (f.get("liquidation") or xs.is_stop_cloid(f.get("cloid")))}
        stops = venue.own_stops(acct.addr, lambda c: xs.is_own_stop(c, p.host))
        for c, (q, _) in sorted(acct.pos.items()):
            if c in reported or c in moved:
                continue
            want = -1 if q > 0 else 1
            lot = 10.0 ** -venue.markets[c].sz_dec                 # a size step changed under the position leaves less than a lot uncovered
            if not any(s.side == want and s.sz >= abs(q) - lot * (1 + 1e-9) for s in stops.get(c, [])):
                have = ", ".join(f"{'B' if s.side > 0 else 'S'} {s.sz:g} at {s.trigger['triggerPx']:g}" for s in stops.get(c, [])) or "none"
                self.violate("stop_missing", f"{c} {q:+g} held after a pass whose stop sync reported nothing for it, and its stops are: {have}", p)
        for c, rows in sorted(stops.items()):
            if c not in acct.pos and c not in reported and c not in moved:
                self.violate("stop_orphan", f"{len(rows)} stop(s) of this machine rest for {c}, which the account does not hold, after a sync that reported nothing for it", p)

    def _check_files(self, p: Proc) -> None:
        """State files are whole: every JSON file parses (or the reader has its .bak), every line of a JSON-lines file parses."""
        state = p.root / "state"
        if not state.exists():
            return
        for f in state.rglob("*"):
            if not f.is_file() or f.suffix not in (".json", ".jsonl"):
                continue
            try:
                st = f.stat()
            except OSError:
                continue
            key = (st.st_mtime_ns, st.st_size)
            if self._scan.get(str(f)) == key:
                continue
            self._scan[str(f)] = key
            try:
                raw = f.read_bytes()
            except OSError:
                continue
            rel = str(f.relative_to(p.root))
            if f.suffix == ".json":
                try:
                    json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    bak = f.with_name(f.name + ".bak")
                    how = "its .bak reads" if bak.exists() and self._parses(bak) else "no readable .bak"
                    self.violate("torn_json", f"{rel} does not parse ({len(raw)} bytes; {how})", p)
            elif f.name not in TOLERANT:
                for i, ln in enumerate(raw.split(b"\n")):
                    if not ln.strip():
                        continue
                    try:
                        json.loads(ln.decode("utf-8"))
                    except (ValueError, UnicodeDecodeError):
                        self.violate("torn_jsonl", f"{rel} line {i + 1} does not parse: {ln[:80]!r}", p)
                        break

    def _parses(self, f: Path) -> bool:
        try:
            json.loads(f.read_text(encoding="utf-8"))
            return True
        except (OSError, ValueError, UnicodeDecodeError):
            return False

    def _check_resume(self, p: Proc) -> None:
        if not p.restarts or p.since_restart < 4:
            return
        good = ("ok", "traded", "watched", "flattened", "resized", "exited", "held", "flatten_incomplete")
        last = p.statuses[-4:]
        if not any(any(g in s for g in good) for s in last) and not any(p.faults[-4:]):
            self.violate("no_resume", f"four passes after a restart and none ended well: {last}", p)

    def _check_foreign(self, p: Proc, r: Optional[dict]) -> None:
        """Two machines on one account: a fill under the other machine's ids must HALT this one at its next pass that read the fills."""
        from ..live import mainnet as mn
        if not isinstance(r, dict) or r.get("status") in (None, "off", "disarmed", "held"):
            return
        acct, venue = self._acct(p)
        ours = self._read(p.root / "state/mainnet/sent_cloids.jsonl", how="sent") or set()
        armed = mn._load(p.root / "state/mainnet/ARMED") if (p.root / "state/mainnet/ARMED").exists() else {}
        try:
            armed_ms = int(pd.Timestamp(armed.get("at")).timestamp() * 1000)
        except (ValueError, TypeError):
            armed_ms = 0
        from ..live import exch_stops as xs
        lag_ms = 60_000
        theirs = [f for f in acct.fills if f.get("cloid") and str(f["cloid"]).lower() not in ours and not xs.is_own_stop(f["cloid"], p.host)
                  and f["time"] >= armed_ms and f["time"] < int(self._pass_t0 * 1000) - lag_ms and not f.get("liquidation")]
        if theirs and not (p.root / "state/mainnet/HALT").exists():
            self.violate("foreign_undetected", f"{len(theirs)} fill(s) under ids this machine never sent (first {theirs[0]['coin']} {theirs[0]['cloid'][:14]}) "
                         "and no HALT after a full read of the fills", p)

    # ------------------------------------------------------------------ the owner, the strategy's files, the horizon
    def on_sleep(self, a: float, b: float) -> None:
        if b - self.t0 >= self.horizon_s:
            raise SimDone()
        for at, what in list(self.owner):
            if a - self.t0 <= at < b - self.t0 or at < a - self.t0:
                self.owner.remove((at, what))
                self.owner_act(what)
        if self.skew_jump and self.skew_jump[0] < b - self.t0:
            self.clock.skew += self.skew_jump[1]
            self.note(f"PC clock jumps {self.skew_jump[1]:+.0f}s")
            self.skew_jump = None
        self.write_targets(b)
        if self.crashes and self.crashes[0][0] < a - self.t0 and self.procs and self.procs[-1].main:
            pass                                                # a crash fires at the next call after its time

    def owner_act(self, what: str) -> None:
        for p in [q for q in self.procs_all if q.main]:
            if p.kind == "testnet":
                d = p.root / f"state/hl_core_exec/{TN_RUNNER}/testnet"
                halt, flat = d / "HALT", d / "FLATTEN"
                force = p.root / "state/testnet/FORCE"
            else:
                halt, flat, force = p.root / "state/mainnet/HALT", p.root / "state/mainnet/book/FLATTEN", None
            halt.parent.mkdir(parents=True, exist_ok=True)
            flat.parent.mkdir(parents=True, exist_ok=True)
            if what == "halt":
                halt.write_text("owner (sim)\n", encoding="utf-8")
            elif what == "unhalt":
                halt.unlink(missing_ok=True)
            elif what == "flatten":
                flat.write_text("owner (sim)\n", encoding="utf-8")
            elif what == "force" and force is not None:
                force.parent.mkdir(parents=True, exist_ok=True)
                force.write_text("owner (sim)\n", encoding="utf-8")
            self.note(f"OWNER {what}")

    def write_targets(self, t: Optional[float] = None) -> None:
        """The day's targets, as fund_tick writes them each morning: yesterday's bar, weights from the seed."""
        t = self.clock.t if t is None else t
        day = int((t - self.t0 + (START - START.normalize()).total_seconds()) // 86400)
        if day == self.day_targets:
            return
        self.day_targets = day
        rng = np.random.default_rng((self.seed, day))
        coins = [s.name for s in MAIN_SPECS if s.name != "HYPE" or self.scenario == "mainnet"]
        w = {c: round(float(rng.choice([-1, 1]) * rng.uniform(0.01, self.weights_hi)), 4) for c in coins if rng.random() < 0.85}
        as_of = str((pd.Timestamp(t, unit="s").normalize() - pd.Timedelta(days=1)).date())
        body = {"as_of": as_of, "capital": 0, "binance_sleeve_perps": w, "hype_sleeve": {"spot_HYPE": 0.0, "perp_HYPE": 0.0}}
        from ..fsutil import write_durable
        for p in [q for q in self.procs_all]:
            name = "stack_n_targets.json" if p.kind == "testnet" else "hl_core_targets.json"
            write_durable(p.root / "state/fund/hl_shadow" / name, body)

    # ------------------------------------------------------------------ the processes
    @contextmanager
    def enter(self, p: Proc):
        prev = os.getcwd()
        prev_host = os.environ.get("APEX_HOST_ID")
        self.procs.append(p)
        os.chdir(p.root)
        os.environ["APEX_HOST_ID"] = p.host
        try:
            yield p
        finally:
            self.procs.pop()
            os.chdir(prev)
            if prev_host is None:
                os.environ.pop("APEX_HOST_ID", None)
            else:
                os.environ["APEX_HOST_ID"] = prev_host

    def reset_process_memory(self) -> None:
        """What a new process does not inherit: the loops' module-level state."""
        from .. import http_keepalive
        from ..live import stack_exec as se
        from ..live import stack_testnet as tn
        tn._EX.clear()
        tn.CYCLE["entered"] = False
        se._HELD.clear()
        try:
            http_keepalive._local.session = None
        except AttributeError:
            pass

    def run_twin(self, kind: str) -> None:
        """A second copy of the loop runs one pass now, inside the first's pass: the same machine and folder (its locks must hold it
        off), or for the mainnet pilot another machine armed on the same account with its own folder."""
        main = self.procs[-1]
        if main.kind == "testnet":
            from ..live import stack_testnet as tn
            twin = Proc("twin", main.root, main.host, "testnet", main=False)
            fn = lambda: tn.one_pass(post=self.requests_post, reuse_exchange=False)
        else:
            from ..live import mainnet as mn
            if kind == "same":
                twin = Proc("twin", main.root, main.host, "mainnet", main=False)
            else:
                twin = next((q for q in self.procs_all if q.name == "machine-b"), None)
                if twin is None:
                    twin = Proc("machine-b", self.root / "machine-b", "apex-sim-b", "mainnet", main=False)
                    self.procs_all.append(twin)
                    self.setup_mainnet_state(twin)
            fn = lambda: mn.one_pass(post=self.requests_post)
        self.note(f"TWIN {twin.name} ({kind}) starts a pass")
        with self.enter(twin):
            try:
                r, err = fn(), None
            except Exception as e:                                  # Locked, a pass that failed: the twin's own business
                r, err = None, e
            self.note(f"TWIN {twin.name} pass: {self._status(twin, r, err)}" + (f" {type(err).__name__}: {str(err)[:80]}" if err else ""))
            if twin.root != main.root and isinstance(r, dict):
                self.pass_end_twin(twin, r)

    def pass_end_twin(self, twin: Proc, r: dict) -> None:
        self._check_foreign(twin, r)

    def setup_mainnet_state(self, p: Proc) -> None:
        from ..fsutil import write_durable
        st = p.root / "state" / "mainnet"
        st.mkdir(parents=True, exist_ok=True)
        cfg = {"address": self.mn_addr, "agent_address": self.agent, "cap_usd": 5000.0, "runner": "stack", "exch_stops": self.stops_on}
        write_durable(st / "config.json", cfg)
        write_durable(st / "ARMED", {"at": self.clock.now(tz="UTC").isoformat(), "by": "owner (sim)", "cap_usd": 5000.0, "runner": "stack", "host": p.host})
        write_durable(st / "server_key.json", {"ok": True, "agent_address": self.agent, "host": p.host, "checked": self.clock.now().isoformat()})
        self.write_targets_for(p)

    def write_targets_for(self, p: Proc) -> None:
        d = self.day_targets
        self.day_targets = -1
        procs, self.procs_all = self.procs_all, [p]
        try:
            self.write_targets()
        finally:
            self.procs_all = procs
            if d != -1:
                self.day_targets = d

    def setup_testnet_state(self, p: Proc, monkeypatch) -> None:
        from ..desk import execution as E
        from ..live import stack_testnet as tn
        from ..live import testnet_check as tc
        (p.root / "state/testnet").mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(tc, "STOPS_SWITCH", p.root / "state/testnet/EXCH_STOPS")
        monkeypatch.setattr(tn, "GEAR_FILE", p.root / "state/testnet/gear.txt")
        monkeypatch.setattr(tn, "SWEEP_SWITCH", p.root / "state/testnet/SWEEP_SPLIT")
        monkeypatch.setattr(tn, "RESTING_SWITCH", p.root / "state/testnet/RESTING_CLOSES")
        monkeypatch.setattr(tn, "EXIT_SWITCH", p.root / "state/testnet/EXIT_ESCALATE")
        monkeypatch.setattr(tn, "FUNDING_SWITCH", p.root / "state/testnet/FUNDING_SHADOW")
        monkeypatch.setattr(E, "BATCH_FILE", p.root / "state/testnet/BATCH")
        (p.root / "state/testnet/gear.txt").write_text(f"{self.gear:g}\n", encoding="utf-8")
        if self.stops_on:
            (p.root / "state/testnet/EXCH_STOPS").write_text("on\n", encoding="utf-8")
        if self.batch:
            (p.root / "state/testnet/BATCH").write_text("on\n", encoding="utf-8")
        self.write_targets_for(p)

    # ------------------------------------------------------------------ install and run
    def install(self, monkeypatch) -> None:
        from .. import alert_config, hl_status, http_keepalive, ratelimit, runtime_release, singleton
        from ..live import dynamic
        from ..live import hl_core_exec as hx
        from ..live import mainnet as mn
        from ..live import stack_exec as se
        from ..live import stack_testnet as tn
        from ..live import testnet_check as tc
        import secrets as _secrets
        install_clock(monkeypatch, self.clock)
        self.clock.sleep_hooks.append(self.on_sleep)
        real_post, real_get = requests.post, requests.get
        from .clock import _swap_defaults
        import inspect
        import sys
        swaps = {real_post: self.requests_post, real_get: self.requests_get}
        for name, mod in list(sys.modules.items()):
            if mod is None or not name.startswith("apex.") or name.startswith("apex.sim"):
                continue
            for obj in list(vars(mod).values()):
                if inspect.isfunction(obj) and getattr(obj, "__module__", None) == name:
                    _swap_defaults(obj, swaps, monkeypatch)
                elif inspect.isclass(obj) and getattr(obj, "__module__", None) == name:
                    for v in vars(obj).values():
                        _swap_defaults(v, swaps, monkeypatch)
        monkeypatch.setattr(requests, "post", self.requests_post)
        monkeypatch.setattr(requests, "get", self.requests_get)
        monkeypatch.setattr(http_keepalive, "post", lambda url, **kw: self.requests_post(url, **kw))
        monkeypatch.setattr(http_keepalive, "get", lambda url, **kw: self.requests_get(url, **kw))
        monkeypatch.setattr(http_keepalive, "reset", lambda: None)
        monkeypatch.setattr(hl_status, "popup", self.popup)
        monkeypatch.setattr(singleton, "hold_or_exit", lambda name, *a, **k: object())
        monkeypatch.setattr(runtime_release, "record", lambda *a, **k: None)
        monkeypatch.setattr(alert_config, "beat", lambda *a, **k: "off")
        monkeypatch.setattr(ratelimit, "acquire", lambda *a, **k: True)
        monkeypatch.setattr(se, "margin_modes", lambda *a, **k: {})
        monkeypatch.setattr(se, "usdc_rates", lambda *a, **k: {"supply": 0.03, "borrow": 0.05})
        monkeypatch.setattr(hx, "RUN_EVERY_H", self.run_every_h)
        monkeypatch.setattr(os, "fsync", lambda fd: self.fsync(fd))      # no disk flush (tmpfs), but what was flushed is remembered for a power cut
        real_replace, real_rename = os.replace, os.rename

        def moved(real):
            def f(src, dst, *a, **k):
                real(src, dst, *a, **k)
                s_, d_ = os.path.abspath(os.fsdecode(src)), os.path.abspath(os.fsdecode(dst))
                if s_ in self._durable:                         # an fsynced file renamed into place is durable under its new name
                    self._durable[d_] = self._durable.pop(s_)
                else:
                    self._durable.pop(d_, None)
            return f
        monkeypatch.setattr(os, "replace", moved(real_replace))
        monkeypatch.setattr(os, "rename", moved(real_rename))
        rs = np.random.default_rng((self.seed, 99))
        monkeypatch.setattr(_secrets, "token_hex", lambda n=32: bytes(rs.integers(0, 256, int(n or 32), dtype=np.uint8)).hex())
        monkeypatch.setattr(_secrets, "token_bytes", lambda n=32: bytes(rs.integers(0, 256, int(n or 32), dtype=np.uint8)))
        factory = self.ccxt_factory()
        tc_make, mn_make = tc.make_exchange, mn.make_exchange
        monkeypatch.setattr(tc, "make_exchange", lambda a, k, factory_=None: tc_make(a, k, factory=factory))
        monkeypatch.setattr(mn, "make_exchange", lambda a, k, factory_=None: mn_make(a, k, factory=factory))
        monkeypatch.setattr(mn, "ccxt_refusal", lambda: None)
        monkeypatch.setattr(mn, "testnet_health", lambda now, runner, root=None: (True, "healthy (sim)"))
        monkeypatch.setattr(mn, "_release_on_signal", lambda: None)
        monkeypatch.setattr(dynamic, "mainnet_shares", lambda *a, **k: {"sleeves": {}, "carry": 1.0, "proposals": []})
        monkeypatch.setattr(dynamic, "throttle", lambda *a, **k: 1.0)
        # the pass boundaries, where the pass-level checks run
        world = self
        for mod in (tn, mn):
            orig = mod.one_pass

            def wrapped(*a, _orig=orig, **k):
                p = world.procs[-1]
                if not p.main:
                    return _orig(*a, **k)
                world.pass_begin(p)
                r = err = None
                try:
                    r = _orig(*a, **k)
                    return r
                except SimCrash:
                    raise
                except BaseException as e:
                    err = e
                    raise
                finally:
                    if not world._crashing:
                        world.pass_end(p, r, err)
            monkeypatch.setattr(mod, "one_pass", wrapped)
        for k in ("APEX_STACK_TESTNET", "HL_TESTNET_ADDRESS", "HL_TESTNET_KEY", "HL_MAINNET_ADDRESS", "HL_MAINNET_AGENT_KEY", "APEX_HL_CORE_TESTNET"):
            monkeypatch.delenv(k, raising=False)
        monkeypatch.setenv("APEX_NO_SCREEN", "1")
        if self.scenario == "testnet":
            monkeypatch.setenv("APEX_STACK_TESTNET", TN_RUNNER)
            monkeypatch.setenv("HL_TESTNET_ADDRESS", self.tn_addr)
            monkeypatch.setenv("HL_TESTNET_KEY", "0x" + hashlib.sha256(f"tnkey{self.seed}".encode()).hexdigest())
        else:
            monkeypatch.setenv("HL_MAINNET_ADDRESS", self.mn_addr)
            monkeypatch.setenv("HL_MAINNET_AGENT_KEY", self.agent_key)

    _crashing = False

    def run(self, monkeypatch) -> "World":
        """The loop's own main(), started again after each kill, until the horizon."""
        from ..live import mainnet as mn
        from ..live import stack_testnet as tn
        host = "apex-sim-a"
        main = Proc("pc", self.root / "pc", host, self.scenario)
        main.root.mkdir(parents=True, exist_ok=True)
        self.procs_all = [main]
        monkeypatch.chdir(main.root)
        monkeypatch.setenv("APEX_HOST_ID", host)
        self.install(monkeypatch)
        if self.scenario == "testnet":
            self.setup_testnet_state(main, monkeypatch)
        else:
            self.setup_mainnet_state(main)
        started = wall()
        starts = 0
        while starts < 60:
            starts += 1
            self.track_durable(main)
            self.reset_process_memory()
            self._crashing = False
            try:
                with self.enter(main):
                    code = tn.main(["--loop"]) if self.scenario == "testnet" else mn.main(["--loop"])
                self.note(f"the loop exited with {code}")
                if self.scenario == "mainnet":
                    self.ended = f"exited {code}: {main.statuses[-1] if main.statuses else ''}"
                    break
                main.restarts += 1                                  # the keepalive starts it again
                main.since_restart = 0
            except SimDone:
                break
            except SimCrash:
                self._crashing = False
                main.restarts += 1
                main.since_restart = 0
                continue
        self.wall_s = wall() - started
        return self

    ended = ""
    wall_s = 0.0


__all__ = ["World", "Violation", "SimDone", "SimCrash", "Proc"]
_ = shutil
