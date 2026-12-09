"""Deterministic benchmark of the Hyperliquid order path: internal latency per stage and request weight per fill.

What runs
  The REAL path a funded pass takes, with only the network faked (tests/fake_hyperliquid.py at requests' HTTPAdapter.send):
  targets file -> stack_exec.run -> hl_core_exec.watch / cycle -> Risk Officer -> Executioner.plan -> OrderGate.check ->
  MainnetVenue.submit (arming and HALT checks, lookup-first, the fsync'd in-flight line) -> ccxt.hyperliquid (wire action, EIP-712
  signature, request) -> the fake exchange -> the answer parsed into a Fill -> the in-flight record closed -> the journal ->
  reconcile.mainnet_readiness. Real ccxt, real signer, the shipped arm_signed posture. Nothing reaches a venue and no real key is
  read: KEY below is a throwaway test value that has never held funds.

The scenario (a 40-leg book at the pilot's own limits: 5 % a coin, 2.0 gross)
  Each pass is one virtual business day. The targets alternate between two books, so every measured pass sends the same mix:
  10 closes and 10 opens (flips), 10 reduce-only trims and 10 adds: 40 orders, 20 of them reductions. Pass 0 (flat to the first
  book) is a warm-up and is not measured.

What is measured
  Exclusive wall time per stage (time.perf_counter_ns), attributed to the innermost instrumented call on the main thread, so the
  stages of a pass sum to its wall time. "edge" is the time inside the fake exchange and "pacing" is ccxt's own client-side
  throttle sleep (50 ms x the request's cost since the last request: a real wait only when the venue answers faster than that).
  INTERNAL = wall - edge - pacing: the compute and disk the order path itself costs. Reported per pass and per order (p50, p99).
  Request weight per pass and per fill uses apex.ratelimit's published Hyperliquid weights on every request the pass made.
  "round trips" counts the requests made one after another on the pass's own thread: each costs the pass one network round trip
  (124 ms to mainnet and 271 ms to the testnet from the owner's PC, kept-alive, measured 2026-12-09), so on a real connection the
  pass's wall time is about internal + round trips x that. "to the first order" is the internal time, and the round trips, from the
  start of the pass to its first order request leaving.

Determinism
  The orders (coin, side, reduce-only, wire size, wire price, client id) are a function of the scenario alone: orders_sha256 is
  equal across runs and across code versions that do not change what is sent. requests_sha256 (each pass's requests by kind) is
  equal on a quiet machine only: a few reads are paced by the clock (each market's leverage is read inside a time budget, the
  margin reading is kept five seconds), so a stalled run reads a little more.
  Timing is reported, never asserted (tests/test_w70_hl_order_path_bench.py pins the digests and a weight ceiling).

Usage
  python tests/hl_order_path_bench.py [--passes 12] [--batch] [--no-pacing] [--json out.json]
It runs itself under pytest, so tests/conftest.py's guards apply: no socket leaves this machine, nothing is written under state/.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Callable, Dict, List, Optional

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SCHEMA = "apex.hl_order_path_bench.v1"
ADDR = "0x" + "a" * 40
KEY = "0x" + "3" * 64                               # a throwaway test key: never funded, not a credential
HOST = "bench-host"
CAP_USD = 5000.0
START = pd.Timestamp("2026-11-02 13:30")            # a Monday; each pass is the next business day (no weekend fade)
EPOCH_MS = 1_796_000_000_000                        # the fake venue's clock at START
PASSES = 12

# 40 markets (name, price, szDecimals, max leverage), in four groups of ten. Half of each group is long, half short, so both books are
# dollar neutral and the carry net caps (oms_switches.CARRY_NET_CAPS) never bind.
MARKETS = [("BTC", 100000.0, 5, 40), ("ETH", 3500.0, 4, 25), ("SOL", 180.0, 2, 20), ("DOGE", 0.2, 0, 10), ("AVAX", 30.0, 2, 10),
           ("LINK", 20.0, 1, 10), ("ARB", 0.8, 1, 10), ("OP", 1.8, 1, 10), ("SUI", 3.5, 1, 10), ("AAVE", 300.0, 2, 10),
           ("WIF", 2.0, 0, 10), ("TIA", 5.0, 1, 10), ("XRP", 2.5, 0, 20), ("BNB", 650.0, 3, 10), ("ADA", 0.9, 0, 10),
           ("LTC", 110.0, 2, 10), ("DOT", 7.0, 1, 10), ("NEAR", 5.5, 1, 10), ("APT", 9.0, 2, 10), ("ATOM", 8.0, 2, 10),
           ("INJ", 25.0, 1, 10), ("SEI", 0.5, 0, 10), ("UNI", 12.0, 1, 10), ("CRV", 0.9, 1, 10), ("LDO", 1.6, 1, 10),
           ("ENA", 0.7, 0, 10), ("JUP", 1.1, 0, 10), ("PENDLE", 5.0, 0, 10), ("ONDO", 1.2, 0, 10), ("TAO", 450.0, 3, 5),
           ("FIL", 5.0, 1, 10), ("ETC", 28.0, 2, 10), ("BCH", 480.0, 3, 10), ("TRX", 0.25, 0, 10), ("XLM", 0.4, 0, 10),
           ("ALGO", 0.35, 0, 10), ("HBAR", 0.25, 0, 10), ("ICP", 11.0, 2, 10), ("RUNE", 4.5, 1, 10), ("STX", 1.9, 1, 10)]
HYPE = ("HYPE", 40.0, 2, 10)
FULL, HALF = 0.05, 0.025                            # of the book; the targets file holds half of each (stack_exec.stack_targets doubles
                                                    # the carry sleeve), so the Risk Officer sees exactly these


def book(which: str) -> Dict[str, float]:
    """Book "A" or "B": the weights each pass trades between (see the module docstring)."""
    out: Dict[str, float] = {}
    for g in range(4):
        for k, (name, *_x) in enumerate(MARKETS[g * 10:(g + 1) * 10]):
            sign = 1.0 if k < 5 else -1.0
            a, b = {0: (FULL, -FULL), 1: (FULL, HALF), 2: (HALF, FULL), 3: (FULL, FULL)}[g]
            out[name] = sign * (a if which == "A" else b) / 2.0
    return out


def bench_world():
    from tests import fake_hyperliquid as fakehl
    from eth_account import Account
    w = fakehl.World(seed=7)
    spec = MARKETS + [HYPE]
    for name, depth in (("main", 2_000_000.0), ("test", 3_000.0)):
        mk = {s: fakehl.Mkt(s, px, d, lv, funding=0.00001, depth_usd=depth) for s, px, d, lv in spec}
        w.nets[name] = fakehl.Net(name, mk, {}, hype_spot=True)
    acct = w.nets["main"].acct(ADDR)
    acct.usdc = 20_000.0                            # above the cap, so the book is sized on the cap at every pass
    acct.agents = [Account.from_key(KEY).address.lower()]
    w.signer_main, w.signer_test = ADDR.lower(), ("0x" + "1" * 40)
    return w


class Tracer:
    """Exclusive stage timing on the main thread, and a log of every request with its Hyperliquid weight."""

    def __init__(self) -> None:
        self.main = threading.get_ident()
        self.stack: List[str] = []
        self.acc: Dict[str, int] = defaultdict(int)
        self.calls: Dict[str, int] = defaultdict(int)
        self.t = 0
        self.on = False
        self.phase = "pre"
        self.requests: List[dict] = []
        self.orders: List[tuple] = []
        self.fsync_n = 0
        self.first: Optional[tuple] = None           # at the pass's first exchange request: (ns, stage times so far, round trips so far)
        self.t0 = 0
        self.trips = 0
        self.fsync_ns = 0
        self.lock = threading.Lock()

    def push(self, name: str) -> None:
        now = time.perf_counter_ns()
        if self.stack:
            self.acc[self.stack[-1]] += now - self.t
        self.stack.append(name)
        self.calls[name] += 1
        self.t = now

    def pop(self) -> None:
        now = time.perf_counter_ns()
        self.acc[self.stack.pop()] += now - self.t
        self.t = now

    def live(self) -> bool:
        return self.on and threading.get_ident() == self.main

    def wrap(self, fn: Callable, stage, sink: Optional[list] = None, after: Optional[Callable] = None) -> Callable:
        """fn timed as stage (a name, or a function of this tracer giving one). sink: each call's own stage times are appended to it."""
        tr = self

        def inner(*a, **k):
            if not tr.live():
                return fn(*a, **k)
            tr.push(stage if isinstance(stage, str) else stage(tr))
            before = dict(tr.acc) if sink is not None else None
            try:
                return fn(*a, **k)
            finally:
                tr.pop()
                if before is not None:
                    sink.append({s: v - before.get(s, 0) for s, v in tr.acc.items() if v != before.get(s, 0)})
                if after is not None:
                    after(tr)
        inner.__wrapped__ = fn
        return inner


def _weight(path: str, body: dict, payload) -> int:
    from apex import ratelimit
    if path.endswith("/exchange"):
        action = body.get("action") or {}
        return ratelimit.exchange_weight(len(action.get("orders") or action.get("cancels") or []))
    return ratelimit.info_weight(body) + (ratelimit.items_weight(body, len(payload)) if isinstance(payload, list) else 0)


def percentile(xs: List[float], q: float) -> float:
    s = sorted(xs)
    if not s:
        return 0.0
    k = max(1, -(-len(s) * q // 100))
    return s[int(min(k, len(s))) - 1]


ROLLUP = (("1 signal target -> planned orders", ("target.build", "target.watch", "target.risk", "target.plan", "target.account")),
          ("2 order gate", ("gate",)),
          ("3 checks, intent record, sign, serialise", ("order.venue", "order.checks", "order.lookup", "order.intent", "order.account",
                                                        "order.batch", "order.build", "order.sign")),
          ("4 send (in-process transport)", ("order.send",)),
          ("5 ack handling", ("order.ack_parse", "order.ack_record", "ack.account", "ack.journal")),
          ("6 reconcile complete", ("reconcile",)))
EXTERNAL = ("edge", "pacing")


class Bench:
    """One scenario: its own state folder, fake venue and exchange object. Use as a context manager; step() runs one pass."""

    def __init__(self, tmp: Path, mp, batch: bool = False, pacing: bool = True, switches: tuple = ()) -> None:
        self.tmp, self.mp, self.batch, self.pacing, self.switches = Path(tmp), mp, batch, pacing, tuple(switches)
        self.tr = Tracer()
        self.order_samples: List[dict] = []
        self.pass_samples: List[dict] = []
        self.meta: List[dict] = []
        self.all_passes: List[dict] = []
        self.i = 0

    # ------------------------------------------------------------------ set-up
    def __enter__(self) -> "Bench":
        mp = self.mp
        mp.chdir(self.tmp)
        mp.setenv("APEX_HOST_ID", HOST)
        from requests.adapters import HTTPAdapter
        from tests import fake_hyperliquid as fakehl
        from apex import fsutil  # noqa: F401  (imported before os.fsync is wrapped)
        from apex.desk import execution as E
        from apex.live import dynamic, hl_core_exec as hx, inflight, mainnet as M, order_gate, reconcile, stack_exec as se
        self.M, self.se, self.hx, self.reconcile = M, se, hx, reconcile
        self.world = bench_world()
        base_ms, t0 = EPOCH_MS, time.time()

        class Clock:                                 # the fake venue's clock: a virtual day per pass, real time within one
            @staticmethod
            def time() -> float:
                return (self._ms0 + (time.time() - self._t0) * 1000.0) / 1000.0
        self._ms0, self._t0 = base_ms, t0
        mp.setattr(fakehl, "time", Clock)
        mp.setattr(fakehl, "WORLD", self.world)
        tr, real_send = self.tr, fakehl._send

        def send(adapter, request, **kw):
            live = tr.live()
            if live:
                if tr.first is None and request.url.endswith("/exchange"):
                    now_ns = time.perf_counter_ns()
                    acc = dict(tr.acc)
                    acc[tr.stack[-1]] = acc.get(tr.stack[-1], 0) + now_ns - tr.t
                    tr.first = (now_ns - tr.t0, acc, tr.trips)
                tr.trips += 1
                tr.push("edge")
            t = time.perf_counter_ns()
            try:
                resp = real_send(adapter, request, **kw)
            finally:
                dt = time.perf_counter_ns() - t
                if live:
                    tr.pop()
            if tr.on:
                body = request.body.decode() if isinstance(request.body, bytes) else (request.body or "{}")
                j = json.loads(body)
                path = request.url.rsplit("/", 1)[-1]
                kind = j.get("type") if path == "info" else "exchange:" + str((j.get("action") or {}).get("type"))
                with tr.lock:
                    tr.requests.append({"kind": kind, "weight": _weight("/" + path, j, resp.json()), "ns": dt, "main": live})
                    if path == "exchange":
                        for o in (j.get("action") or {}).get("orders") or []:
                            tr.orders.append((o.get("a"), o.get("b"), o.get("r"), o.get("s"), o.get("p"), o.get("c")))
            return resp
        mp.setattr(HTTPAdapter, "send", send)
        from apex import ratelimit
        mp.setattr(ratelimit, "DIR", self.tmp / "ratelimit")     # this run's own request budget: a second run in one process would
        mp.setattr(hx, "CONFIRM_S", 0)                           # otherwise wait on the first one's leverage warm-up (800 weight)
        mp.setattr(M, "_alert", lambda *a, **k: True)
        mp.setattr(dynamic, "mainnet_shares", lambda *a, **k: {"sleeves": {}, "carry": 1.0, "proposals": []})
        mp.setattr(dynamic, "throttle", lambda *a, **k: 1.0)
        M.set_config({"address": ADDR, "agent_address": self.world.nets["main"].acct(ADDR).agents[0]})
        M._save(M.CONFIG, {**M._load(M.CONFIG), "runner": "stack", "allow_non_unified_mode": True, "mainnet_batch_orders": bool(self.batch),
                           **{k: True for k in self.switches}})         # the owner's latency switches under test (all off by default)
        rec = {"at": START.isoformat(), "by": "bench", "cap_usd": CAP_USD, "runner": "stack", "host": M.host_id()}
        rec["mac"] = M._arm_mac(rec, M._arm_key(M.STATE, create=True))          # the record arm() would sign (arm_signed is on)
        M._save(M.ARMED, rec)
        assert M.armed() == rec, "the bench's ARMED record does not count as armed"
        M.BOOK.mkdir(parents=True, exist_ok=True)
        Path("state/fund/hl_shadow").mkdir(parents=True, exist_ok=True)
        import ccxt
        from apex.live import live_signers
        H, V, X = ccxt.hyperliquid, M.MainnetVenue, ccxt.Exchange

        def account_stage(t: Tracer) -> str:
            return "order.account" if "order.venue" in t.stack else ("ack.account" if t.phase == "post" else "target.account")

        def post_phase(t: Tracer) -> None:
            t.phase = "post"
        for obj, name, stage, kw in (
                (se, "run", "target.build", {}), (hx, "watch", "target.watch", {}), (hx, "cycle", "target.risk", {}),
                (E.Executioner, "plan", "target.plan", {}), (E.Executioner, "execute", "target.risk", {"after": post_phase}),
                (order_gate.OrderGate, "check", "gate", {}),
                (V, "submit", "order.venue", {"sink": self.order_samples}), (V, "submit_many", "order.venue", {"sink": self.order_samples}),
                (V, "_prepare", "order.checks", {}), (M, "lookup_first", "order.lookup", {}), (M, "record_sent", "order.intent", {}),
                (M, "account_read", account_stage, {}), (E, "send_batch", "order.batch", {}),
                (H, "create_orders_request", "order.build", {}), (H, "sign_l1_action", "order.sign", {}),
                (live_signers.HyperliquidL1Signer, "sign_l1_action", "order.sign", {}),
                (H, "create_orders", "order.ack_parse", {}), (X, "fetch2", "order.send", {}), (X, "throttle", "pacing", {}),
                (inflight, "record_close", "order.ack_record", {}), (hx, "_append_journal", "ack.journal", {}),
                (reconcile, "mainnet_readiness", "reconcile", {})):
            mp.setattr(obj, name, tr.wrap(getattr(obj, name), stage, **kw))
        mp.setattr(M, "send_batch", E.send_batch)    # mainnet imported the name: it must see the timed one
        # Built after the timers: make_exchange keeps ccxt's own request and fetch2 behind its signer guard, bound as they are now.
        self.ex = M.make_exchange(ADDR, KEY)
        if not self.pacing:
            self.ex.rateLimit = 0                    # ccxt's throttle then never sleeps (the request path is otherwise unchanged)
        self.ex.load_markets()
        real_fsync = os.fsync

        def fsync(fd):
            t = time.perf_counter_ns()
            try:
                return real_fsync(fd)
            finally:
                if tr.on:
                    tr.fsync_n += 1
                    tr.fsync_ns += time.perf_counter_ns() - t
        mp.setattr(os, "fsync", fsync)
        return self

    def __exit__(self, *exc) -> None:
        self.M.drop_exchange()

    # ------------------------------------------------------------------ one pass
    def step(self, measure: bool = True) -> dict:
        M, se, tr = self.M, self.se, self.tr
        now = START + pd.offsets.BDay(self.i)
        self._ms0, self._t0 = EPOCH_MS + int((now - START) / pd.Timedelta(milliseconds=1)), time.time()
        Path("state/fund/hl_shadow/hl_core_targets.json").write_text(json.dumps(
            {"as_of": str((now - pd.Timedelta(days=1)).date()), "capital": 0, "binance_sleeve_perps": book("A" if self.i % 2 == 0 else "B"),
             "hype_sleeve": {"spot_HYPE": 0.0, "perp_HYPE": 0.0}}), encoding="utf-8")
        cfg = M.config()
        venue = M.MainnetVenue(self.ex, ADDR, CAP_USD, M.INFO_POST)
        venue.pass_id = now.isoformat(timespec="seconds")
        n_req, n_ord, n_smp = len(tr.requests), len(tr.orders), len(self.order_samples)
        before, f_n, f_ns = dict(tr.acc), tr.fsync_n, tr.fsync_ns
        tr.on, tr.phase, tr.first, tr.trips = True, "pre", None, 0
        t0 = tr.t0 = time.perf_counter_ns()
        try:
            out = se.run(state=M.BOOK, now=now, built=(venue, M.NoSpot(M.BOOK)), **M.run_kwargs(cfg))
            rec = self.reconcile.mainnet_readiness(ADDR, M.INFO_POST, venue._held, state=M.STATE, now_ms=int(self._ms0 + (time.time() - self._t0) * 1000))
        finally:
            wall = time.perf_counter_ns() - t0
            tr.on = False
        stages = {s: v - before.get(s, 0) for s, v in tr.acc.items() if v != before.get(s, 0)}
        reqs = tr.requests[n_req:]
        fills = [f for f in out.get("fills") or [] if f.get("ok")]
        m = {"i": self.i, "status": out.get("status"), "orders": len(out.get("orders") or []), "fills": len(fills), "failed": out.get("failed"),
             "wall_ns": wall, "stages": stages, "requests": len(reqs), "weight": sum(r["weight"] for r in reqs),
             "round_trips": sum(1 for r in reqs if r["main"]),
             "first_order_ns": None if tr.first is None else tr.first[0] - sum(tr.first[1].get(s, 0) - before.get(s, 0) for s in EXTERNAL),
             "first_order_trips": None if tr.first is None else tr.first[2],
             "kinds": dict(sorted(_count(r["kind"] for r in reqs).items())), "fsync_n": tr.fsync_n - f_n, "fsync_ns": tr.fsync_ns - f_ns,
             "wire_orders": len(tr.orders) - n_ord, "reconcile_worst": rec.get("worst"), "notes": (out.get("notes") or [])[:3]}
        self.i += 1
        self.all_passes.append(m)
        if measure:
            self.pass_samples.append(m)
        else:                                        # a warm-up pass: its samples are dropped, its orders stay in the digest
            del self.order_samples[n_smp:]
        self.meta.append({k: m[k] for k in ("i", "status", "orders", "fills", "failed", "weight", "requests", "reconcile_worst")})
        return m

    # ------------------------------------------------------------------ the report
    def report(self) -> dict:
        tr, ps = self.tr, self.pass_samples
        ms = lambda ns: round(ns / 1e6, 3)           # noqa: E731
        us = lambda ns: round(ns / 1e3, 1)           # noqa: E731

        def stat(xs: List[float], f) -> dict:
            return {"p50": f(percentile(xs, 50)), "p99": f(percentile(xs, 99)), "mean": f(sum(xs) / len(xs)) if xs else 0.0, "n": len(xs)}
        names = sorted({s for p in ps for s in p["stages"]})
        per_pass = {s: stat([p["stages"].get(s, 0) for p in ps], ms) for s in names}
        ext = lambda d: sum(d.get(s, 0) for s in EXTERNAL)                      # noqa: E731
        internal = [p["wall_ns"] - ext(p["stages"]) for p in ps]
        rollup = {label: stat([sum(p["stages"].get(s, 0) for s in group) for p in ps], ms) for label, group in ROLLUP}
        orders_total = sum(p["orders"] for p in ps)
        o_names = sorted({s for o in self.order_samples for s in o})
        if self.batch:                               # one sample is one submit_many call: amortised over the pass's orders
            per_order = {s: stat([sum(o.get(s, 0) for o in self.order_samples) / max(1, orders_total)], us) for s in o_names}
            o_internal = [sum(sum(v for s, v in o.items() if s not in EXTERNAL) for o in self.order_samples) / max(1, orders_total)]
        else:
            per_order = {s: stat([o.get(s, 0) for o in self.order_samples], us) for s in o_names}
            o_internal = [sum(v for s, v in o.items() if s not in EXTERNAL) for o in self.order_samples]
        fills = sum(p["fills"] for p in ps)
        weight = sum(p["weight"] for p in ps)
        kinds: Dict[str, int] = defaultdict(int)
        for p in ps:
            for k, n in p["kinds"].items():
                kinds[k] += n
        return {
            "schema": SCHEMA, "mode": {"batch": self.batch, "pacing": self.pacing, "switches": list(self.switches), "legs": len(MARKETS), "passes": len(ps)},
            "env": {"python": platform.python_version(), "platform": platform.platform(), "ccxt": __import__("ccxt").__version__},
            "passes": self.meta,
            "pass_ms": {"wall": stat([p["wall_ns"] for p in ps], ms), "edge": stat([p["stages"].get("edge", 0) for p in ps], ms),
                        "pacing": stat([p["stages"].get("pacing", 0) for p in ps], ms), "internal": stat(internal, ms),
                        "to_first_order": stat([p["first_order_ns"] for p in ps if p["first_order_ns"] is not None], ms)},
            "round_trips_before_first_order": percentile([p["first_order_trips"] for p in ps if p["first_order_trips"] is not None], 50),
            "rollup_ms": rollup, "stages_ms": per_pass,
            "order_us": {"internal": stat(o_internal, us), "stages": per_order},
            "weight": {"per_pass": round(weight / max(1, len(ps)), 1), "per_fill": round(weight / max(1, fills), 2), "fills": fills,
                       "requests_per_pass": round(sum(p["requests"] for p in ps) / max(1, len(ps)), 1),
                       "round_trips_per_pass": round(sum(p["round_trips"] for p in ps) / max(1, len(ps)), 1),
                       "by_kind_per_pass": {k: round(n / max(1, len(ps)), 2) for k, n in sorted(kinds.items())}},
            "io": {"fsync_per_pass": round(sum(p["fsync_n"] for p in ps) / max(1, len(ps)), 1),
                   "fsync_ms_per_pass": ms(sum(p["fsync_ns"] for p in ps) / max(1, len(ps)))},
            "orders_sha256": hashlib.sha256(json.dumps(tr.orders, sort_keys=True).encode()).hexdigest(),
            # the requests of each pass by kind, and the ones made in turn on the pass's own thread in their order (the side reads of
            # an account read go out together on a thread pool, in no fixed order)
            "requests_sha256": hashlib.sha256(json.dumps([[p["kinds"] for p in self.all_passes],
                                                          [r["kind"] for r in tr.requests if r["main"]]], sort_keys=True).encode()).hexdigest(),
        }


def _count(xs) -> Dict[str, int]:
    out: Dict[str, int] = defaultdict(int)
    for x in xs:
        out[x] += 1
    return out


def run(tmp: Path, mp, passes: int = PASSES, batch: bool = False, pacing: bool = True, switches: tuple = ()) -> dict:
    """The whole benchmark: one warm-up pass (flat to book A), then `passes` measured ones."""
    with Bench(tmp, mp, batch=batch, pacing=pacing, switches=switches) as b:
        b.step(measure=False)
        for _ in range(passes):
            b.step()
        return b.report()


def table(rep: dict) -> str:
    """The report as plain text: the six stages of a pass, the per-order stages, and the weights."""
    m, w = rep["mode"], rep["weight"]
    out = [f"HL order path bench: {m['legs']} legs, {m['passes']} measured passes, batch={m['batch']}, pacing={m['pacing']}, switches={m['switches']}",
           f"  per pass (ms): wall p50 {rep['pass_ms']['wall']['p50']}  p99 {rep['pass_ms']['wall']['p99']} | internal p50 "
           f"{rep['pass_ms']['internal']['p50']}  p99 {rep['pass_ms']['internal']['p99']} | edge p50 {rep['pass_ms']['edge']['p50']} | "
           f"pacing p50 {rep['pass_ms']['pacing']['p50']}",
           f"  to the first order on the wire (internal ms): p50 {rep['pass_ms']['to_first_order']['p50']}  p99 {rep['pass_ms']['to_first_order']['p99']}, "
           f"after {rep['round_trips_before_first_order']:g} round trips", "  stage (ms per pass)                                   p50       p99"]
    for label, s in rep["rollup_ms"].items():
        out.append(f"    {label:<50} {s['p50']:>9.3f} {s['p99']:>9.3f}")
    out.append("  fine stages (ms per pass)                              p50       p99")
    for label, s in rep["stages_ms"].items():
        out.append(f"    {label:<50} {s['p50']:>9.3f} {s['p99']:>9.3f}")
    o = rep["order_us"]
    out.append(f"  per order (us): internal p50 {o['internal']['p50']}  p99 {o['internal']['p99']}  (n={o['internal']['n']})")
    for label, s in o["stages"].items():
        out.append(f"    {label:<50} {s['p50']:>9.1f} {s['p99']:>9.1f}")
    out.append(f"  weight: {w['per_pass']} a pass, {w['per_fill']} a fill ({w['fills']} fills), {w['requests_per_pass']} requests a pass, "
               f"{w['round_trips_per_pass']} of them one after another on the pass's own thread; "
               f"fsync {rep['io']['fsync_per_pass']} a pass ({rep['io']['fsync_ms_per_pass']} ms)")
    out.append("  requests a pass: " + ", ".join(f"{k} {v:g}" for k, v in w["by_kind_per_pass"].items()))
    out.append(f"  orders_sha256 {rep['orders_sha256']}\n  requests_sha256 {rep['requests_sha256']}")
    return "\n".join(out)


if __name__ == "__main__":
    import argparse
    import subprocess
    ap = argparse.ArgumentParser(description="The Hyperliquid order path benchmark (offline; runs itself under pytest's guards).")
    ap.add_argument("--passes", type=int, default=PASSES)
    ap.add_argument("--batch", action="store_true", help="config mainnet_batch_orders on: a pass's orders in one signed action per group")
    ap.add_argument("--no-pacing", action="store_true", help="ccxt's client-side throttle off (rateLimit 0)")
    ap.add_argument("--switch", action="append", default=[], help="a config switch to turn on (repeatable), e.g. account_snapshot")
    ap.add_argument("--json", default="", help="write the report here")
    a = ap.parse_args()
    env = {**os.environ, "APEX_HL_BENCH": json.dumps({"passes": a.passes, "batch": a.batch, "pacing": not a.no_pacing, "json": a.json, "switches": a.switch})}
    raise SystemExit(subprocess.call([sys.executable, "-B", "-m", "pytest", "-q", "-s", "-p", "no:cacheprovider",
                                      str(ROOT / "tests" / "test_w70_hl_order_path_bench.py"), "-k", "full_run"], cwd=str(ROOT), env=env))
