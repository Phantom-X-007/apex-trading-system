"""Offline, deterministic end-to-end hot-path latency benchmark (Wave 61 track A4).

What it measures: the in-process cost of every live order path, stage by stage, from the signal envelope through sizing / netting,
venue precision rounding, signing and request serialization to a fake loopback edge and back (answer parsing). Every stage calls the
REAL code (apex/live/* transports and signers, apex/core_bridge kernels, apex/signal_envelope_bridge); only the network edge is fake:
an injected http/poster callable, an injected pooled-HTTP connection, or a real TLS server bound to 127.0.0.1. Nothing is ever sent
to a venue, no real key is read (throwaway keys below are well-known test values) and the module never arms or wires anything.

Report: per stage p50 / p90 / p99 / max / mean in microseconds (time.perf_counter_ns per call), transient peak allocation per call
(tracemalloc, KiB) where cheap, the time spent inside the fake edge (so the in-process cost is e2e minus edge), a SHA-256 digest of
the exact wire bytes of the first send (deterministic paths only: ECDSA RFC 6979 and HMAC are deterministic, RSA-PSS and
cryptography's ECDSA are salted / randomized) and a cProfile hot-spot list with exact file:line per path, ranked into a global top
list with each hot spot's lane (A = Lane A file, B = Lane B file per scripts/check_lane_guard.py, ext = stdlib / third party).

Posture: OFFLINE_BENCHMARK_ONLY. LIVE_ORDER_CAPABLE = False. No live entry point imports this module (tests/test_live_reachability).
Floats appear only in the timing statistics; every price and size goes through the venues' own Decimal code unchanged.

Usage: python scripts/latency_bench.py [--fast] [--paths hl,binance] [--json out.json] [--no-profile]
"""
from __future__ import annotations

import base64
import cProfile
import gc
import hashlib
import importlib.util
import itertools
import json
import os
import pstats
import re
import secrets
import shutil
import socket
import ssl
import sys
import tempfile
import threading
import time
import tracemalloc
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

Mapping_ = Mapping[str, Any]

LIVE_ORDER_CAPABLE = False
PAPER_SHADOW_ONLY = True
EXECUTION_MODE = "OFFLINE_BENCHMARK_ONLY"
SCHEMA = "apex.latency_bench.v1"
ROOT = Path(__file__).resolve().parents[1]

# Throwaway keys and fixed clocks. KEY_A/KEY_B are the repo tests' own never-funded values; nothing here is a credential.
KEY_A = "0x" + "11" * 32
NOW_MS = 1_796_011_000_000
NOW_S = NOW_MS // 1000
CEX_KEY = "apex-bench-key-0001"
CEX_SECRET = "apex-bench-secret-not-a-credential"
CEX_PASSPHRASE = "apex-bench-passphrase"
PUBLIC_IP = "93.184.216.34"                   # a public address the pool's SSRF check accepts; the connection never goes there
HMAC_BENCH_VALUE = hashlib.sha256(b"apex-latency-bench-throwaway-mt5-hmac").hexdigest()

FAST = {"n": 40, "warmup": 5, "profile_n": 15, "alloc_n": 1, "slow_n": 8}
FULL = {"n": 600, "warmup": 60, "profile_n": 200, "alloc_n": 5, "slow_n": 120}


class PathSkipped(RuntimeError):
    """A path whose dependency (an optional library, the Rust build) is absent here: reported as skipped, never as a failure."""


# ================================================================================================ timing primitives
def percentile(sorted_ns: Sequence[int], q: float) -> int:
    """Nearest-rank percentile of an ascending sample (q in (0, 100])."""
    if not sorted_ns:
        raise ValueError("empty sample")
    k = max(1, -(-len(sorted_ns) * q // 100))            # ceil(n * q / 100), at least 1
    return sorted_ns[int(min(k, len(sorted_ns))) - 1]


def measure(fn: Callable[[], Any], n: int, warmup: int) -> Dict[str, float]:
    """Per-call wall time of fn in microseconds: p50 / p90 / p99 / max / mean over n calls after warmup calls."""
    for _ in range(warmup):
        fn()
    gc.collect()
    pc = time.perf_counter_ns
    samples: List[int] = []
    append = samples.append
    for _ in range(n):
        t0 = pc()
        fn()
        append(pc() - t0)
    samples.sort()
    us = 1000.0
    return {"n": n, "p50_us": round(percentile(samples, 50) / us, 2), "p90_us": round(percentile(samples, 90) / us, 2),
            "p99_us": round(percentile(samples, 99) / us, 2), "max_us": round(samples[-1] / us, 2),
            "mean_us": round(sum(samples) / len(samples) / us, 2)}


def alloc_peak_kib(fn: Callable[[], Any], calls: int) -> Optional[float]:
    """Mean transient peak of traced allocations per call (KiB). None when tracemalloc is already in use by someone else."""
    if calls <= 0 or tracemalloc.is_tracing():
        return None
    tracemalloc.start()
    try:
        peaks = []
        for _ in range(calls):
            base, _ = tracemalloc.get_traced_memory()
            tracemalloc.reset_peak()
            fn()
            _, peak = tracemalloc.get_traced_memory()
            peaks.append(max(0, peak - base))
    finally:
        tracemalloc.stop()
    return round(sum(peaks) / len(peaks) / 1024.0, 2)


# ================================================================================================ lane classification
_LANE_GUARD: Any = None


def _lane_guard() -> Any:
    global _LANE_GUARD
    if _LANE_GUARD is None:
        spec = importlib.util.spec_from_file_location("_apex_lane_guard_for_bench", ROOT / "scripts" / "check_lane_guard.py")
        if spec is None or spec.loader is None:
            raise RuntimeError("scripts/check_lane_guard.py not found")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _LANE_GUARD = mod
    return _LANE_GUARD


def rel_location(filename: str) -> Tuple[str, str]:
    """(display path, lane) for a profiled code object's file: a repo path and its lane, or a stdlib / site-packages tail and 'ext'."""
    if not filename or filename.startswith("<") or filename == "~":
        return filename or "<builtin>", "ext"
    p = Path(filename)
    try:
        rel = p.resolve().relative_to(ROOT).as_posix()
    except (ValueError, OSError):
        parts = p.as_posix().split("/")
        if "site-packages" in parts:
            return "site-packages/" + "/".join(parts[parts.index("site-packages") + 1:]), "ext"
        return "stdlib/" + "/".join(parts[-2:]), "ext"
    return rel, ("B" if _lane_guard().is_lane_b(rel) else "A")


# ================================================================================================ path model
@dataclass
class Stage:
    name: str
    fn: Callable[[], Any]
    lane: str                                   # which lane owns the code the stage times (A, B or ext)
    note: str = ""
    rust_switch: Optional[str] = None           # APEX_RUST_CORE held at this value for the whole stage (not toggled per call)
    slow: bool = False                          # a millisecond-scale stage: fast mode caps its sample (FAST_SLOW_N)


@dataclass
class EdgeMeter:
    """Time spent inside the fake network edge (ns), so e2e minus edge is the in-process cost."""
    ns: int = 0
    calls: int = 0

    def wrap(self, fn: Callable[..., Any]) -> Callable[..., Any]:
        pc = time.perf_counter_ns

        def timed(*a: Any, **k: Any) -> Any:
            t0 = pc()
            try:
                return fn(*a, **k)
            finally:
                self.ns += pc() - t0
                self.calls += 1
        return timed

    def reset(self) -> None:
        self.ns, self.calls = 0, 0


@dataclass
class BenchPath:
    name: str
    group: str
    stages: List[Stage]
    e2e: str                                    # the stage profiled with cProfile (the whole path)
    digest: Optional[str] = None                # SHA-256 of the first send's exact wire bytes (None: randomized signature)
    deterministic: bool = True
    edge: Optional[EdgeMeter] = None
    edge_stage: Optional[str] = None            # the stage the edge meter covers
    notes: List[str] = field(default_factory=list)
    cleanup: Optional[Callable[[], None]] = None


def _sha(data: Any) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(bytes(data)).hexdigest()


def _counter_cloids(prefix: str, hex_len: int, tag: str) -> Callable[[], str]:
    """A deterministic stream of fresh client ids (prefix + hex_len hex): every call is a new order, as on the rail."""
    it = itertools.count()
    return lambda: prefix + hashlib.sha256(f"{tag}-{next(it)}".encode()).hexdigest()[:hex_len]


# ================================================================================================ path 1: signal envelopes (Lane A)
ENV_Q = NOW_MS - 100


def bench_cert(sid: str) -> Dict[str, Any]:
    """A sealed benchmark certificate in CertificationReport.to_dict() shape (the seal is the certifier's own fingerprint)."""
    from apex.fund import benchmark_certifier as BC
    payload: Dict[str, Any] = {
        "schema_version": BC.CERTIFICATION_SCHEMA_VERSION, "strategy_id": sid, "display_name": sid, "archetype": "multi_sleeve",
        "execution_mode": "PAPER_SHADOW_ONLY", "certified_at_utc": "2026-11-30T00:00:00Z", "verdict": "CERTIFIED_PILOT", "grade": "A-",
        "composite_score": 80.5, "psr": 0.991, "dsr": 0.953, "pbo": 0.12, "hard_fail_reasons": [], "conditional_cap_reasons": [],
        "warnings": [],
        "pillar_scores": [
            {"pillar_id": "causal_integrity", "hard_fail": False,
             "metrics": {"lookahead_shuffle_passed": True, "future_perturbation_passed": True}},
            {"pillar_id": "dsr_pbo_discipline", "hard_fail": False, "metrics": {"purged_cv_embargo_verified": True}},
        ],
    }
    payload["certificate_sha256"] = BC.compute_certificate_fingerprint(payload)
    return payload


def stage2_candidate() -> Dict[str, Any]:
    return {"sleeve": "stack_core", "expected_net_edge_bps": "15", "quote_recv_ms": ENV_Q,
            "legs": [{"leg": "btc", "symbol": "BTC", "side": "BUY", "notional_usd": "20", "entry_price": "100000",
                      "stop_price": "95000", "limit_price": "100050"}]}


def stage3_candidate() -> Dict[str, Any]:
    return {"book": "funding_dispersion", "expected_net_edge_bps": "9", "quote_recv_ms": ENV_Q,
            "legs": [{"leg": "hl", "venue": "hyperliquid", "symbol": "SOL", "side": "SELL", "notional_usd": "20", "entry_price": "200",
                      "stop_price": "210"},
                     {"leg": "cex", "venue": "bybit", "symbol": "SOLUSDT", "side": "BUY", "notional_usd": "20", "entry_price": "200",
                      "stop_price": "190"}]}


def path_envelope() -> BenchPath:
    from apex import signal_envelope_bridge as SEB
    c2, c3 = stage2_candidate(), stage3_candidate()
    cert2, cert3 = bench_cert("stack_core"), bench_cert("funding_dispersion")

    def e2e() -> Any:
        return (SEB.build_stage2_hl_envelope(c2, as_of_ms=NOW_MS, certificate=cert2),
                SEB.build_stage3_cex_envelope(c3, as_of_ms=NOW_MS, certificate=cert3))
    first = e2e()
    return BenchPath("envelope", "signal", [
        Stage("stage2_hl_uncertified", lambda: SEB.build_stage2_hl_envelope(c2, as_of_ms=NOW_MS), "A"),
        Stage("stage2_hl_certified", lambda: SEB.build_stage2_hl_envelope(c2, as_of_ms=NOW_MS, certificate=cert2), "A"),
        Stage("stage3_cex_certified", lambda: SEB.build_stage3_cex_envelope(c3, as_of_ms=NOW_MS, certificate=cert3), "A"),
        Stage("verify_certificate", lambda: SEB.verify_proof_certificate(cert2, strategy_ids=("stack_core",), as_of_ms=NOW_MS), "A"),
        Stage("e2e_stage2_plus_stage3", e2e, "A"),
    ], e2e="e2e_stage2_plus_stage3", digest=_sha(first[0]["envelope_sha256"] + first[1]["envelope_sha256"]))


# ================================================================================================ path 2: netting / SOR (Rust)
NET_INTENTS = [(1, 5, 10, False), (2, 5, -4, True), (3, 5, 6, True), (4, 2, -7, False), (5, 2, 7, False), (6, 9, 300_000_000, False),
               (7, 9, -120_000_000, False), (8, 9, -50_000_000, True)]
PX = 100_000_000
U128 = (1 << 128) - 1
SOR_VENUES = [(1, 100 * PX, 5 * PX, 5, U128, U128), (2, 9_995_000_000, 2 * PX, 10, U128, U128), (3, 10_002_000_000, 10 * PX, 0, U128, U128)]


class _RustSwitch:
    """APEX_RUST_CORE forced to '0' (the Python twin decides) or '1' (native when built) for one call, then restored."""

    def __init__(self, value: str) -> None:
        self.value = value

    def __enter__(self) -> None:
        from apex import core_bridge as CB
        self.prev = os.environ.get(CB.SWITCH)
        os.environ[CB.SWITCH] = self.value

    def __exit__(self, *exc: Any) -> None:
        from apex import core_bridge as CB
        if self.prev is None:
            os.environ.pop(CB.SWITCH, None)
        else:
            os.environ[CB.SWITCH] = self.prev


class _NoSwitch:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: Any) -> None:
        return None


def _twin(fn: Callable[[], Any]) -> Callable[[], Any]:
    def run() -> Any:
        with _RustSwitch("0"):
            return fn()
    return run


def _native(fn: Callable[[], Any]) -> Callable[[], Any]:
    def run() -> Any:
        with _RustSwitch("1"):
            return fn()
    return run


def rust_kernel_calls() -> Dict[str, Callable[[], Any]]:
    from apex import core_bridge as CB
    return {
        "hl_alo_maker_price": lambda: CB.fast_hl_alo_maker_price("97000.5", "97001.5", True, "0.5", 5, 1),
        "jito_ev_lamports": lambda: CB.fast_jito_ev_lamports(2_000_000, 100_000, 50_000, 5_000, 10_000),
        "meme_shield_eval": lambda: CB.fast_meme_shield_eval(True, True, True, 2500, 500, 300, 150_000, 100, False, False),
        "cpmm_quote": lambda: CB.fast_cpmm_quote(10 ** 9, 5 * 10 ** 12, 7 * 10 ** 12, 25, 10_000),
        "sor_optimal_split": lambda: CB.fast_sor_optimal_split(12 * PX, SOR_VENUES),
        "center_book_netting": lambda: CB.fast_center_book_netting(NET_INTENTS),
        "pred_dutch_book_kelly": lambda: CB.fast_pred_dutch_book_kelly(
            [480_000, 490_000], [5_000, 5_000], budget_micro=1_000_000_000,
            kelly={"p_model": 600_000, "p_mkt": 500_000, "fee": 10_000, "max_frac": 100_000, "kelly_mult": 250_000,
                   "bankroll": 1_000_000_000}),
    }


# bench kernel name -> (hot_path_status section, route key): which engine core_bridge would really dispatch to
RUST_ROUTES = {"hl_alo_maker_price": ("", "hl_alo"), "jito_ev_lamports": ("", "jito_ev"), "meme_shield_eval": ("", "meme_shield"),
               "cpmm_quote": ("solana_amm", "cpmm_quote"), "sor_optimal_split": ("stage_kernels", "sor_split"),
               "center_book_netting": ("stage_kernels", "netting"), "pred_dutch_book_kelly": ("stage_kernels", "dutch_kelly")}


def rust_routes() -> Dict[str, Tuple[str, str]]:
    """bench kernel -> (engine core_bridge dispatches to with APEX_RUST_CORE=1: 'rust' or 'python', why)."""
    from apex import core_bridge as CB
    with _RustSwitch("1"):
        st = CB.hot_path_status()
    out = {}
    for name, (section, key) in RUST_ROUTES.items():
        sec = st if not section else st.get(section, {})
        out[name] = (str(sec.get("kernels", {}).get(key, "python")), str(sec.get("reasons", {}).get(key, "")))
    return out


def path_rust() -> BenchPath:
    calls = rust_kernel_calls()
    routes = rust_routes()
    stages: List[Stage] = []
    outs = []
    notes = []
    for name, fn in calls.items():
        outs.append(json.dumps(_twin(fn)(), sort_keys=True, default=str))
        stages.append(Stage(f"{name}.twin", fn, "B", "plain-Python twin in apex/core_bridge.py", rust_switch="0"))
        engine, why = routes[name]
        if engine == "rust":
            if json.dumps(_native(fn)(), sort_keys=True, default=str) != outs[-1]:
                raise AssertionError(f"rust kernel {name}: native and twin disagree")
            stages.append(Stage(f"{name}.native", fn, "B", "Rust apex_core via core_bridge dispatch", rust_switch="1"))
        else:
            notes.append(f"{name}: no native stage here ({why or 'apex_core not built'})")

    def e2e() -> Any:
        return [f() for f in calls.values()]
    stages.append(Stage("e2e_all_kernels_default_route", e2e, "B"))
    return BenchPath("rust_kernels", "kernels", stages, e2e="e2e_all_kernels_default_route", digest=_sha("|".join(outs)), notes=notes)


# ================================================================================================ path 3: Hyperliquid L1 order
HL_EXCHANGE_OK = json.dumps({"status": "ok", "response": {"type": "order", "data": {"statuses": [
    {"filled": {"totalSz": "0.00021", "avgPx": "97000", "oid": 77}}]}}}, separators=(",", ":"))
HL_INFO_UNKNOWN = '{"status":"unknownOid"}'


class _FakeResp:
    __slots__ = ("status", "_body", "will_close", "_closed")

    def __init__(self, status: int, body: bytes) -> None:
        self.status, self._body, self.will_close, self._closed = status, body, False, False

    def read(self, n: int) -> bytes:
        self._closed = True
        return self._body[:n]

    def isclosed(self) -> bool:
        return self._closed


class _FakeConn:
    """An http.client-shaped connection whose wire is a responder function: the pool's own request path runs unchanged."""

    def __init__(self, responder: Callable[[str, str, Optional[bytes]], Tuple[int, bytes]], wire: List[bytes]) -> None:
        self.responder, self.wire, self.sock = responder, wire, object()
        self._pending: Tuple[int, bytes] = (0, b"")

    def connect(self) -> None:
        return None

    def request(self, method: str, target: str, body: Optional[bytes] = None, headers: Optional[Dict[str, str]] = None) -> None:
        if len(self.wire) < 4:
            self.wire.append(body or b"")
        self._pending = self.responder(method, target, body)

    def getresponse(self) -> _FakeResp:
        return _FakeResp(*self._pending)

    def close(self) -> None:
        return None


def _fake_pool(responder: Callable[[str, str, Optional[bytes]], Tuple[int, bytes]], wire: List[bytes], meter: EdgeMeter) -> Any:
    from apex.live import pooled_http as P
    timed = meter.wrap(responder)
    return P.PooledMainnetHttpClient(allow_network=True, resolver=lambda host, port: [PUBLIC_IP],
                                     connection_factory=lambda host, ip, ct, rt, ctx: _FakeConn(timed, wire),
                                     liveness_probe=lambda c: True)


def hl_order(cloid: str) -> Dict[str, Any]:
    return {"kind": "order", "venue": "hyperliquid", "symbol": "BTC", "market_type": "perp", "side": "buy", "qty": Decimal("0.000213"),
            "price": Decimal("97000.07"), "cloid": cloid, "reduce_only": False, "tif": "Ioc"}


def path_hl() -> BenchPath:
    from apex.live import hl_universal_transport as H
    from apex.live import live_signers as L
    try:
        signer = L.HyperliquidL1Signer(KEY_A)
    except Exception as e:                      # eth_account missing
        raise PathSkipped(f"HL signer unavailable: {type(e).__name__}") from None
    markets = [H.HLMarket("BTC", 0, 5), H.HLMarket("ETH", 1, 4)]
    meter = EdgeMeter()
    wire: List[bytes] = []
    resp_ex, resp_info = HL_EXCHANGE_OK.encode(), HL_INFO_UNKNOWN.encode()
    pool = _fake_pool(lambda m, t, b: (200, resp_ex if t == "/exchange" else resp_info), wire, meter)
    tr = H.HLUniversalTransport(markets, user_address=signer.address, sign_action=signer, http_post=pool.as_hl_post(),
                                allow_network=True, armed=True, clock_ms=lambda: NOW_MS)
    direct_edge = EdgeMeter()
    tr_direct = H.HLUniversalTransport(markets, user_address=signer.address, sign_action=signer,
                                       http_post=direct_edge.wrap(lambda url, headers, body: (200, HL_EXCHANGE_OK)),
                                       allow_network=True, armed=True, clock_ms=lambda: NOW_MS)
    nxt = _counter_cloids("0x", 32, "hl")
    fixed = hl_order("0x" + "ab" * 16)
    action = tr.build_order_action(fixed)
    nonce = NOW_MS
    sig = signer(action, nonce)
    body = {"action": action, "nonce": nonce, "signature": dict(sig), "vaultAddress": None}

    def submit_pooled() -> Any:
        ans = tr.submit(hl_order(nxt()))
        if ans.get("status") != "filled":
            raise AssertionError(f"hl submit: {ans}")
        return ans
    submit_pooled()                              # the first send: its exact wire bytes are the digest
    digest = _sha(wire[0])
    return BenchPath("hl_l1_order", "hyperliquid", [
        Stage("round_size_price", lambda: (H.round_hl_size(Decimal("0.000213"), 5), H.round_hl_price(Decimal("97000.07"), 5, side="buy")),
              "B"),
        Stage("order_wire_action", lambda: tr.build_order_action(fixed), "B"),
        Stage("action_hash_msgpack_keccak", lambda: L.hl_action_hash(action, nonce), "B"),
        Stage("eip712_sign", lambda: signer(action, nonce), "B"),
        Stage("serialize_body", lambda: json.dumps(body, separators=(",", ":")), "B"),
        Stage("e2e_submit_direct_edge", lambda: tr_direct.submit(hl_order(nxt())), "B", "fake http_post, no pool"),
        Stage("e2e_submit_pooled_fake_conn", submit_pooled, "B", "PooledMainnetHttpClient with a fake connection"),
    ], e2e="e2e_submit_pooled_fake_conn", digest=digest, edge=meter, edge_stage="e2e_submit_pooled_fake_conn")


# ================================================================================================ paths 4-7: CEX signed transports
_AX = re.compile(r"ax[0-9a-f]{30}")


def _cex_order(venue: str, symbol: str, market_type: str, cloid: str, qty: str, price: str) -> Dict[str, Any]:
    return {"kind": "order", "venue": venue, "symbol": symbol, "market_type": market_type, "side": "buy", "qty": Decimal(qty),
            "price": Decimal(price), "cloid": cloid, "reduce_only": False, "tif": "Ioc"}


def _cex_path(name: str, transport: Any, order_fn: Callable[[str], Dict[str, Any]], sign_stage: Stage, meter: EdgeMeter,
              wire: List[str], deterministic: bool = True, note: str = "") -> BenchPath:
    nxt = _counter_cloids("ax", 30, name)
    fixed = order_fn("ax" + "0" * 30)

    def submit() -> Any:
        ans = transport.submit(order_fn(nxt()))
        if ans.get("status") != "filled" or ans.get("sent") is not True:
            raise AssertionError(f"{name} submit: {ans}")
        return ans
    submit()                                     # the clock read (one per host) and the first send happen here
    p = BenchPath(name, "cex", [
        Stage("prepare_round", lambda: transport.prepare(fixed), "B"),
        sign_stage,
        Stage("e2e_submit", submit, "B", note),
    ], e2e="e2e_submit", digest=_sha(wire[0]) if (deterministic and wire) else None, deterministic=deterministic, edge=meter,
        edge_stage="e2e_submit")
    return p


def _creds(venue: str) -> Any:
    from apex.live.cex_signed_transports import CexCredentials
    return CexCredentials(venue, CEX_KEY, CEX_SECRET, CEX_PASSPHRASE if venue == "okx" else None)


def _first_wire(wire: List[str], method: str, url: str, body: Optional[str]) -> None:
    if not wire and method == "POST":
        wire.append(f"{method} {url}\n{body or ''}")


def path_binance() -> BenchPath:
    from apex.live import cex_signed_transports as C
    inst = [C.CexInstrument("binance", "BTCUSDT", "perp", Decimal("0.1"), Decimal("0.001"), Decimal("0.001"), Decimal("100"))]
    meter, wire = EdgeMeter(), []
    time_ans = json.dumps({"serverTime": NOW_MS})

    def edge(method: str, url: str, headers: Any, body: Optional[str]) -> Tuple[int, str]:
        _first_wire(wire, method, url, body)
        if "/time" in url:
            return 200, time_ans
        cl = _AX.search(url)
        return 200, '{"status":"FILLED","executedQty":"0.012","clientOrderId":"%s"}' % (cl.group(0) if cl else "")
    t = C.BinanceSignedTransport(inst, creds=_creds("binance"), http_request=meter.wrap(edge), allow_network=True, armed=True,
                                 clock_ms=lambda: NOW_MS, sleep_ms=lambda ms: None)
    params = [("symbol", "BTCUSDT"), ("side", "BUY"), ("type", "LIMIT"), ("timeInForce", "IOC"), ("quantity", "0.012"),
              ("price", "97000"), ("newClientOrderId", "ax" + "0" * 30), ("newOrderRespType", "RESULT")]
    sign = Stage("hmac_sign_query", lambda: C.binance_signed_query(params, CEX_SECRET, NOW_MS), "B")
    return _cex_path("binance", t, lambda cl: _cex_order("binance", "BTCUSDT", "perp", cl, "0.0123456", "97000.07"), sign, meter, wire)


def path_okx() -> BenchPath:
    from apex.live import cex_signed_transports as C
    inst = [C.CexInstrument("okx", "BTC-USDT-SWAP", "perp", Decimal("0.1"), Decimal("0.01"), Decimal("0.01"), ct_val=Decimal("0.01"))]
    meter, wire = EdgeMeter(), []
    time_ans = json.dumps({"code": "0", "msg": "", "data": [{"ts": str(NOW_MS)}]})

    def edge(method: str, url: str, headers: Any, body: Optional[str]) -> Tuple[int, str]:
        _first_wire(wire, method, url, body)
        if "/public/time" in url:
            return 200, time_ans
        cl = _AX.search(body or url)
        c = cl.group(0) if cl else ""
        if method == "POST":
            return 200, '{"code":"0","msg":"","data":[{"ordId":"1","clOrdId":"%s","sCode":"0"}]}' % c
        return 200, '{"code":"0","msg":"","data":[{"clOrdId":"%s","state":"filled","accFillSz":"1.23"}]}' % c
    t = C.OkxV5SignedTransport(inst, creds=_creds("okx"), http_request=meter.wrap(edge), allow_network=True, armed=True,
                               clock_ms=lambda: NOW_MS, sleep_ms=lambda ms: None)
    sign = Stage("hmac_sign_headers", lambda: C.okx_v5_sign(CEX_SECRET, C.okx_iso_timestamp(NOW_MS), "POST", "/api/v5/trade/order",
                                                            '{"instId":"BTC-USDT-SWAP"}'), "B")
    return _cex_path("okx", t, lambda cl: _cex_order("okx", "BTC-USDT-SWAP", "perp", cl, "0.0123456", "97000.07"), sign, meter, wire,
                     note="IOC ack then one settle lookup (two signed calls)")


def path_bybit() -> BenchPath:
    from apex.live import cex_signed_transports as C
    inst = [C.CexInstrument("bybit", "BTCUSDT", "perp", Decimal("0.1"), Decimal("0.001"), Decimal("0.001"), Decimal("5"))]
    meter, wire = EdgeMeter(), []
    time_ans = json.dumps({"retCode": 0, "retMsg": "OK", "result": {"timeSecond": str(NOW_S), "timeNano": str(NOW_MS * 1_000_000)},
                           "time": NOW_MS})

    def edge(method: str, url: str, headers: Any, body: Optional[str]) -> Tuple[int, str]:
        _first_wire(wire, method, url, body)
        if "/market/time" in url:
            return 200, time_ans
        cl = _AX.search(body or url)
        c = cl.group(0) if cl else ""
        if method == "POST":
            return 200, '{"retCode":0,"retMsg":"OK","result":{"orderId":"1","orderLinkId":"%s"},"time":%d}' % (c, NOW_MS)
        return 200, ('{"retCode":0,"retMsg":"OK","result":{"list":[{"orderLinkId":"%s","orderStatus":"Filled","cumExecQty":"0.012"}]},'
                     '"time":%d}' % (c, NOW_MS))
    t = C.BybitV5SignedTransport(inst, creds=_creds("bybit"), http_request=meter.wrap(edge), allow_network=True, armed=True,
                                 clock_ms=lambda: NOW_MS, sleep_ms=lambda ms: None)
    sign = Stage("hmac_sign", lambda: C.bybit_v5_sign(CEX_SECRET, NOW_MS, CEX_KEY, 5000, '{"category":"linear"}'), "B")
    return _cex_path("bybit", t, lambda cl: _cex_order("bybit", "BTCUSDT", "perp", cl, "0.0123456", "97000.07"), sign, meter, wire,
                     note="IOC ack then one settle lookup (two signed calls)")


def path_coinbase() -> BenchPath:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from apex.live import cex_signed_transports as C
    key = ec.derive_private_key(int(hashlib.sha256(b"apex-latency-bench-coinbase").hexdigest(), 16) % (2 ** 255), ec.SECP256R1())
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                            serialization.NoEncryption()).decode()
    creds = C.CoinbaseAdvCredentials("organizations/0b6b0c2e-bench-org/apiKeys/5d1f-bench-key", pem)
    inst = [C.CexInstrument("coinbase_adv", "BTC-USD", "spot", Decimal("0.01"), Decimal("0.00000001"), Decimal("0.00000001"),
                            Decimal("1"))]
    meter, wire = EdgeMeter(), []
    oid = "11111111-2222-3333-4444-555555555555"
    time_ans = json.dumps({"iso": "2026-12-04T10:00:00Z", "epochSeconds": str(NOW_S), "epochMillis": str(NOW_MS)})
    last = {"c": ""}

    def edge(method: str, url: str, headers: Any, body: Optional[str]) -> Tuple[int, str]:
        _first_wire(wire, method, url, body)
        if url.endswith("/time"):
            return 200, time_ans
        if method == "POST":
            cl = _AX.search(body or "")
            last["c"] = cl.group(0) if cl else ""
            return 200, ('{"success":true,"success_response":{"order_id":"%s","product_id":"BTC-USD","side":"BUY",'
                         '"client_order_id":"%s"}}' % (oid, last["c"]))
        return 200, ('{"order":{"order_id":"%s","client_order_id":"%s","status":"FILLED","filled_size":"0.01234567"}}'
                     % (oid, last["c"]))
    t = C.CoinbaseAdvSignedTransport(inst, creds=creds, http_request=meter.wrap(edge), allow_network=True, armed=True,
                                     clock_ms=lambda: NOW_MS, sleep_ms=lambda ms: None)
    sign = Stage("es256_jwt", lambda: C.build_coinbase_jwt(creds, "POST", "api.coinbase.com", "/api/v3/brokerage/orders", NOW_S), "B")
    return _cex_path("coinbase", t, lambda cl: _cex_order("coinbase_adv", "BTC-USD", "spot", cl, "0.0123456789", "97000.077"), sign,
                     meter, wire, deterministic=False, note="ES256 JWT per call (randomized ECDSA + JWT nonce); POST then settle lookup")


# ================================================================================================ paths 8-10: Polymarket, Kalshi, Deribit
def _pred_cloid(tag: str) -> Callable[[], str]:
    return _counter_cloids("apx", 29, tag)


_GEOBLOCK_URL = "https://polymarket.com/api/geoblock"
_GEOBLOCK_OK = '{"blocked":false,"ip":"203.0.113.7","country":"SG","region":"01"}'


def _bench_counsel_record(venue: str) -> Dict[str, Any]:
    """Bench-only counsel record (jurisdiction SG, not a legal opinion) in the W62 B2 schema, hashed like a real one. It covers NOW_MS
    within the 366-day cap; a per-run token in the entity keeps its pin off the transport's known-fixture list."""
    rec: Dict[str, Any] = {"schema": "apex.pred_counsel_record.v1", "venue": venue,
                           "entity": f"APEX bench entity {secrets.token_hex(8)}", "jurisdiction": "SG",
                           "counsel": "Bench fixture (not a legal opinion)", "opinion_date": "2026-07-01", "expiry_date": "2027-07-01",
                           "eligible": True}
    rec["record_sha256"] = hashlib.sha256(json.dumps(rec, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
                                          .encode("ascii")).hexdigest()
    return rec


def _stub_counsel_gate(transport: Any, venue: str) -> Dict[str, Any]:
    """The bench's armed openings must pass COUNSEL_ELIGIBILITY_REQUIRED, but the live loader (load_counsel_record) rightly refuses
    any record that says it is not a legal opinion. So, for THIS bench-owned transport instance only, the record step of the gate is
    replaced in-process by one returning the bench record; the class, the module and the loader are untouched, the record is never
    reworded, and nothing outside the bench ever sees the stub (the instance is local to its path_* function). Polymarket's live
    geoblock step still runs against the bench's fake edge, so the opening hot path is otherwise the real one."""
    rec = _bench_counsel_record(venue)
    transport._counsel_record = lambda: dict(rec)
    return rec


def _pred_counsel_env(tmp: Path, venue: str) -> Dict[str, str]:
    """The bench record written to a file and pinned in env, as a transport that predates the in-process stub would read it. Kept for
    the audit probe (the live loader must refuse it); the bench paths use _stub_counsel_gate instead."""
    rec = _bench_counsel_record(venue)
    path = tmp / "counsel" / f"{venue}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rec), encoding="utf-8")
    tag = venue.upper()
    return {f"APEX_{tag}_COUNSEL_RECORD": str(path), f"APEX_{tag}_COUNSEL_RECORD_SHA256": rec["record_sha256"]}


def path_polymarket(tmp: Path) -> BenchPath:
    from apex.live import deribit_mt5_pred_transports as T
    from apex.live import live_signers as L
    signer = L.PolymarketEip712Signer(KEY_A)
    hashes: Dict[str, str] = {}

    def signing(order: Any, neg_risk: bool) -> Dict[str, str]:
        out = signer.sign_order(order, neg_risk)
        hashes["last"] = out["order_hash"]
        return out
    market = T.PolymarketMarket(market_id="0x" + "c" * 64, yes_token_id="1" * 20, no_token_id="2" * 20)
    meter, wire = EdgeMeter(), []

    def edge(req: Any) -> Tuple[int, str]:
        if getattr(req, "url", None) == _GEOBLOCK_URL:            # the W62 B2 live geoblock check (first opening only)
            return 200, _GEOBLOCK_OK
        if not wire:
            wire.append(req.body or b"")
        return 200, '{"success":true,"errorMsg":"","orderID":"%s","status":"live"}' % hashes.get("last", "x")
    secret = base64.urlsafe_b64encode(b"poly-hmac-secret-bench-not-real!").decode()
    t = T.PolymarketClobTransport(address=signer.address, api_key="pk-bench-1234", api_secret=secret, api_passphrase="pp-bench-1234",
                                  markets={market.market_id: market}, http=meter.wrap(edge), order_signer=signing,
                                  index_path=tmp / "pm" / "index.json", allow_network=True,
                                  env={"APEX_POLYMARKET_TRANSPORT_ARMED": "1"}, clock_s=lambda: NOW_S, clock_ms=lambda: NOW_MS)
    _stub_counsel_gate(t, "polymarket")
    nxt = _pred_cloid("pm")

    def payload(cl: str) -> Dict[str, Any]:
        return {"venue": "polymarket", "market_id": market.market_id, "outcome": "YES", "side": "BUY", "size": Decimal("10"),
                "price": Decimal("0.56"), "order_type": "GTC", "cloid": cl, "reduce_only": False, "risk_action": None, "audit": {}}
    fixed = payload("apx" + "0" * 29)
    order, _m, _c, _ot = t.build_order(fixed)

    def send() -> Any:
        ans = t.send(payload(nxt()))
        if ans.get("accepted") is not True:
            raise AssertionError(f"polymarket send: {ans}")
        return ans
    send()
    return BenchPath("polymarket", "prediction", [
        Stage("build_order_round", lambda: t.build_order(fixed), "B"),
        Stage("eip712_sign_order", lambda: signer.sign_order(order, False), "B"),
        Stage("e2e_send_with_index_io", send, "B", "send writes the durable cloid index twice (INTENT, ACKED)", slow=True),
    ], e2e="e2e_send_with_index_io", digest=_sha(wire[0]), edge=meter, edge_stage="e2e_send_with_index_io",
        notes=["the index grows by one entry per send; it is read and rewritten whole on every write"])


def _rsa_pem() -> bytes:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def path_kalshi(tmp: Path) -> BenchPath:
    from apex.live import deribit_mt5_pred_transports as T
    from apex.live import live_signers as L
    signer = L.KalshiRsaPssSigner(_rsa_pem())
    meter = EdgeMeter()
    coid = re.compile(rb'"client_order_id":\s*"([^"]+)"')

    def edge(req: Any) -> Tuple[int, str]:
        m = coid.search(req.body or b"")
        c = m.group(1).decode() if m else ""
        return 201, ('{"order":{"order_id":"o-%s","client_order_id":"%s","ticker":"KXHIGHNY-26DEC03-B45.5","status":"resting",'
                     '"side":"yes","action":"buy","fill_count":0}}' % (c[-8:], c))
    t = T.KalshiRestTransport(key_id="kalshi-key-id-bench", signer=signer, http=meter.wrap(edge), allow_network=True,
                              env={"APEX_KALSHI_TRANSPORT_ARMED": "1"}, clock_ms=lambda: NOW_MS)
    _stub_counsel_gate(t, "kalshi")
    nxt = _pred_cloid("ks")

    def payload(cl: str) -> Dict[str, Any]:
        return {"venue": "kalshi", "market_id": "KXHIGHNY-26DEC03-B45.5", "outcome": "YES", "side": "BUY", "size": Decimal("10"),
                "price": Decimal("0.56"), "order_type": "GTC", "cloid": cl, "reduce_only": False, "risk_action": None, "audit": {},
                "client_order_id": cl, "count": 10, "price_cents": 56}
    fixed = payload("apx" + "0" * 29)

    def send() -> Any:
        ans = t.send(payload(nxt()))
        if ans.get("accepted") is not True:
            raise AssertionError(f"kalshi send: {ans}")
        return ans
    send()
    return BenchPath("kalshi", "prediction", [
        Stage("build_order_body", lambda: T.build_kalshi_order_body(fixed), "B"),
        Stage("rsa_pss_sign_request", lambda: signer.sign_request(NOW_MS, "POST", T.KALSHI_ORDERS_PATH), "B"),
        Stage("e2e_send", send, "B"),
    ], e2e="e2e_send", digest=None, deterministic=False, edge=meter, edge_stage="e2e_send",
        notes=["RSA-PSS signatures are salted: no byte digest"])


def path_deribit() -> BenchPath:
    from apex.live import deribit_mt5_pred_transports as T
    meter, wire = EdgeMeter(), []
    rid = re.compile(rb'"id":(\d+)')
    lab = re.compile(rb'"label":"([^"]+)"')

    def edge(req: Any) -> Tuple[int, str]:
        body = req.body or b""
        i = int(rid.search(body).group(1))
        if req.path.endswith("public/auth"):
            return 200, ('{"jsonrpc":"2.0","id":%d,"result":{"access_token":"tok-bench-access","refresh_token":"tok-bench-refresh",'
                         '"expires_in":900,"token_type":"bearer"}}' % i)
        if not wire:
            wire.append(body)
        label = lab.search(body).group(1).decode()
        return 200, ('{"jsonrpc":"2.0","id":%d,"result":{"order":{"order_id":"BTC-1","label":"%s","instrument_name":'
                     '"BTC-26MAR27-90000-P","direction":"buy","order_state":"open","amount":0.3,"filled_amount":0,"price":0.0055,'
                     '"reduce_only":false,"post_only":false},"trades":[]}}' % (i, label))
    t = T.DeribitV2SignedTransport(client_id="drb-client-bench", client_secret="drb-secret-bench-not-real", http=meter.wrap(edge),
                                   allow_network=True, env={"APEX_DERIBIT_TRANSPORT_ARMED": "1"}, monotonic=lambda: 1000.0)
    nxt = _pred_cloid("drb")

    def payload(cl: str) -> Dict[str, Any]:
        return {"venue": "deribit", "method": "private/buy", "instrument_name": "BTC-26MAR27-90000-P", "side": "BUY",
                "amount": Decimal("0.3"), "type": "limit", "price": Decimal("0.0055"), "label": cl, "cloid": cl, "reduce_only": False,
                "risk_action": None, "wing_id": None, "wing_instrument": None}
    fixed = payload("apx" + "0" * 29)

    def send() -> Any:
        ans = t.send(payload(nxt()))
        if ans.get("accepted") is not True:
            raise AssertionError(f"deribit send: {ans}")
        return ans
    send()                                       # public/auth once; the token is reused after
    return BenchPath("deribit", "options", [
        Stage("build_params_round", lambda: T.build_deribit_order_params(fixed), "B"),
        Stage("rpc_request_dumps_exact", lambda: T.dumps_exact(t.build_order_request(fixed)), "B"),
        Stage("e2e_send", send, "B"),
    ], e2e="e2e_send", digest=_sha(wire[0]), edge=meter, edge_stage="e2e_send")


# ================================================================================================ paths 11-13: EVM relay, Jito, Sui
def _rpc_answer(results: Dict[str, Any]) -> Callable[[str, bytes, Any], Tuple[int, bytes]]:
    mre = re.compile(rb'"method":"([^"]+)"')
    rid = re.compile(rb'"id":(\d+)')
    enc = {k: json.dumps(v, separators=(",", ":")) for k, v in results.items()}

    def post(url: str, body: bytes, headers: Any) -> Tuple[int, bytes]:
        m = mre.search(body).group(1).decode()
        i = rid.search(body)
        return 200, ('{"jsonrpc":"2.0","id":%s,"result":%s}' % (i.group(1).decode() if i else "1", enc[m])).encode()
    return post


def path_evm() -> BenchPath:
    from apex.live import live_signers as L
    from apex.live import onchain_relay_transports as R
    signer = L.EvmEip1559Signer(KEY_A, 1, allow_any_call=True)          # bench only: live wiring passes allowed_calls (W62 B3)
    usdc, pool = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48", "0x87870Bca3F3fD6335C3F4ce8392D69350B4fA4E2"
    nonce_it = itertools.count(7)
    calldata = L.aave_v3_supply(usdc, 5_000_000, signer.address)

    def tx(nonce: int) -> Dict[str, Any]:
        return {"to": pool, "nonce": nonce, "gas": 300_000, "maxFeePerGas": 40 * 10 ** 9, "maxPriorityFeePerGas": 2 * 10 ** 9,
                "value": 0, "data": calldata}
    meter = EdgeMeter()
    poster = meter.wrap(_rpc_answer({
        "eth_callBundle": {"results": [{"txHash": "0x" + "01" * 32, "gasUsed": 21000}], "totalGasUsed": 21000,
                           "gasFees": "1000000000000000"},
        "eth_getBalance": hex(10 ** 18), "eth_sendBundle": {"bundleHash": "0x" + "ef" * 32}}))
    rpc_host = "rpc.evm-provider.example"
    relay = R.EvmPrivateRelayTransport(chain="ethereum", relay_url="https://relay.flashbots.net", balance_rpc_url=f"https://{rpc_host}/v1",
                                       sender_address=signer.address, min_gas_balance_wei=10 ** 17, balance_rpc_allowed_hosts=[rpc_host],
                                       auth_signer=lambda body: "0x" + "34" * 20 + ":0x" + "56" * 65,
                                       env={"APEX_EVM_PRIVATE_RELAY_LIVE_ARMED": "1"}, allow_network=True, poster=poster)
    blocks = itertools.count(20_000_001)
    first = signer.sign_transaction(tx(7))

    def e2e() -> Any:
        raw = signer.sign_transaction(tx(next(nonce_it))).raw_tx
        b = relay.build_bundle([raw], target_block=next(blocks), min_timestamp=1_765_000_000, max_timestamp=1_765_000_120)
        sim = relay.simulate(b.bundle_id)
        sent = relay.send(b.bundle_id)
        if sim.code != "SIMULATION_OK" or sent.code != "RELAY_ACCEPTED":
            raise AssertionError(f"evm relay: {sim.code} {sent.code}")
        return sent
    return BenchPath("evm_eip1559_relay", "onchain", [
        Stage("calldata_aave_supply", lambda: L.aave_v3_supply(usdc, 5_000_000, signer.address), "B"),
        Stage("eip1559_sign", lambda: signer.sign_transaction(tx(7)), "B"),
        Stage("bundle_build", lambda: relay.build_bundle([first.raw_tx], target_block=next(blocks), min_timestamp=1_765_000_000,
                                                         max_timestamp=1_765_000_120), "B"),
        Stage("e2e_sign_build_simulate_gate_send", e2e, "B", "auth_signer is a constant stub (relay auth signing timed elsewhere)"),
    ], e2e="e2e_sign_build_simulate_gate_send", digest=_sha(first.raw_tx), edge=meter, edge_stage="e2e_sign_build_simulate_gate_send")


_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58encode(data: bytes) -> str:
    n = int.from_bytes(data, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    return "1" * (len(data) - len(data.lstrip(b"\x00"))) + out


def sol_tx_b64(tag: int) -> str:
    sig = bytes(((tag + i) % 255) + 1 for i in range(64))
    return base64.b64encode(b"\x01" + sig + b"\x01\x00\x01\x02" + bytes(range(1, 33)) + tag.to_bytes(4, "big") * 18).decode()


def path_jito() -> BenchPath:
    from apex.live import onchain_relay_transports as R
    meter = EdgeMeter()
    poster = meter.wrap(_rpc_answer({
        "simulateBundle": {"context": {"slot": 1}, "value": {"summary": "succeeded", "transactionResults": [{}]}},
        "getBalance": {"context": {"slot": 1}, "value": 10 ** 9}, "sendBundle": "ab" * 32}))
    host = "jito-rpc.solana-provider.example"
    t = R.SolanaJitoBundleTransport(block_engine_url="https://frankfurt.mainnet.block-engine.jito.wtf/api/v1/bundles",
                                    simulation_rpc_url=f"https://{host}/", simulation_allowed_hosts=[host],
                                    fee_payer=b58encode(bytes(range(1, 33))), max_tip_lamports=100_000, min_balance_lamports=5_000_000,
                                    env={"APEX_SOLANA_JITO_LIVE_ARMED": "1"}, allow_network=True, poster=poster)
    tags = itertools.count(1)
    first = t.build_bundle([sol_tx_b64(0)], tip_lamports=10_000)

    def e2e() -> Any:
        b = t.build_bundle([sol_tx_b64(next(tags))], tip_lamports=10_000)
        sim, sent = t.simulate(b.bundle_id), t.send(b.bundle_id)
        if not (sim.ok and sent.ok):
            raise AssertionError(f"jito: {sim.code} {sent.code}")
        return sent
    return BenchPath("solana_jito", "onchain", [
        Stage("bundle_build_validate", lambda: t.build_bundle([sol_tx_b64(next(tags))], tip_lamports=10_000), "B"),
        Stage("e2e_build_simulate_gate_send", e2e, "B"),
    ], e2e="e2e_build_simulate_gate_send", digest=_sha(json.dumps(t.build_send_payload(first.bundle_id), sort_keys=True)),
        edge=meter, edge_stage="e2e_build_simulate_gate_send")


def path_sui() -> BenchPath:
    from apex.live import onchain_relay_transports as R
    sender = "0x" + "ab" * 32
    meter = EdgeMeter()
    poster = meter.wrap(_rpc_answer({
        "sui_dryRunTransactionBlock": {
            "effects": {"status": {"status": "success"}, "gasUsed": {"computationCost": "1000000", "storageCost": "2000000",
                                                                     "storageRebate": "500000", "nonRefundableStorageFee": "0"}},
            "input": {"sender": sender, "gasData": {"budget": "10000000", "owner": sender, "price": "750"}}},
        "suix_getBalance": {"coinType": "0x2::sui::SUI", "coinObjectCount": 1, "totalBalance": "1000000000"},
        "sui_executeTransactionBlock": {"digest": "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin",
                                        "effects": {"status": {"status": "success"}}}}))
    host = "sui-jsonrpc.provider.example"
    t = R.SuiPtbTransport(rpc_url=f"https://{host}/", allowed_hosts=[host], sender=sender, max_gas_budget_mist=50_000_000,
                          gas_floor_mist=100_000_000, env={"APEX_SUI_PTB_LIVE_ARMED": "1"}, allow_network=True, poster=poster)
    sig = base64.b64encode(b"\x00" + b"\x11" * 96).decode()
    tags = itertools.count(1)

    def txb(i: int) -> str:
        return base64.b64encode(b"\x00\x01" + i.to_bytes(8, "big") + b"\x42" * 112).decode()
    first = t.build_transaction(txb(0), [sig], gas_budget_mist=10_000_000)

    def e2e() -> Any:
        p = t.build_transaction(txb(next(tags)), [sig], gas_budget_mist=10_000_000)
        sim, sent = t.simulate(p.bundle_id), t.send(p.bundle_id)
        if not (sim.ok and sent.ok):
            raise AssertionError(f"sui: {sim.code} {sent.code}")
        return sent
    stages = [Stage("ptb_build_validate", lambda: t.build_transaction(txb(next(tags)), [sig], gas_budget_mist=10_000_000), "B"),
              Stage("e2e_build_dryrun_gate_execute", e2e, "B")]
    return BenchPath("sui_ptb", "onchain", stages, e2e="e2e_build_dryrun_gate_execute",
                     digest=_sha(json.dumps(t.build_send_payload(first.bundle_id), sort_keys=True)), edge=meter,
                     edge_stage="e2e_build_dryrun_gate_execute")


# ================================================================================================ path 14: MT5 bridge HMAC frame
def path_mt5(tmp: Path) -> BenchPath:
    from apex.live import mt5_ea_verifier as V
    from apex.live import mt5_live_bridge_server as B
    env = {B.HMAC_SECRET_ENV: HMAC_BENCH_VALUE, B.ARMED_ENV: "1", "APEX_MT5_BRIDGE_ARMED": "1"}
    bridge = tmp / "mt5_bridge"
    state = V.Mt5SimState(now_ms=NOW_MS, trade_mode="REAL")
    state.inputs.live_armed = True
    V.simulate_ea_cycle(bridge, state)           # OnInit: the EA's first heartbeat
    clock = lambda: state.now_ms                 # noqa: E731
    server = B.Mt5LiveBridgeServer(bridge, allow_io=True, env=env, clock_ms=clock)
    adapter = B.Mt5BridgeHttpAdapter(http_post=server.handle, env=env, clock_ms=clock)
    secret = B.load_hmac_secret(env)
    nonces = _counter_cloids("", 32, "mt5")
    _, raw = adapter.sign_request("heartbeat", {}, nonce=nonces())
    resp_doc = {"schema": B.MT5_BRIDGE_SCHEMA, "kind": "response", "command": "heartbeat", "nonce": "0" * 32, "ts_ms": NOW_MS,
                "body": {"ok": True}}
    sealed = B._seal(secret, resp_doc)
    return BenchPath("mt5_bridge", "mt5", [
        Stage("hmac_seal_request", lambda: adapter.sign_request("heartbeat", {}, nonce="0" * 32), "B"),
        Stage("hmac_open_verify_request", lambda: B._open(secret, raw, "request", B.MAX_REQUEST_BYTES), "B"),
        Stage("hmac_seal_response", lambda: B._seal(secret, resp_doc), "B"),
        Stage("server_handle_heartbeat", lambda: server.handle(adapter.sign_request("heartbeat", {}, nonce=nonces())[1]), "B",
              "client seal + the real server: verify, replay check, heartbeat file read, sealed answer"),
        Stage("e2e_heartbeat_roundtrip", adapter.heartbeat, "B", "in-process bridge (no HTTP hop): sign, server, response verify"),
    ], e2e="e2e_heartbeat_roundtrip", digest=_sha(sealed))


# ================================================================================================ path 15: pooled HTTP over real TLS
def _self_signed(tmp: Path, host: str) -> Tuple[Path, Path, bytes]:
    import datetime as _dt
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    now = _dt.datetime.now(_dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - _dt.timedelta(days=1))
            .not_valid_after(now + _dt.timedelta(days=2))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    cp, kp = tmp / "bench_cert.pem", tmp / "bench_key.pem"
    cp.write_bytes(cert_pem)
    kp.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return cp, kp, cert_pem


class LoopbackTlsServer:
    """A keep-alive HTTP/1.1 TLS 1.3 server on 127.0.0.1 that answers HL-shaped JSON: the only fake here is the far end."""

    def __init__(self, tmp: Path, host: str = "api.hyperliquid.xyz") -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.host = host
        cert, key, self.cert_pem = _self_signed(tmp, host)
        ex, info = HL_EXCHANGE_OK.encode(), HL_INFO_UNKNOWN.encode()

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def do_POST(self) -> None:                       # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    self.rfile.read(n)
                body = ex if self.path == "/exchange" else info
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a: Any) -> None:
                return None

        class _NoDelayThreadingHTTPServer(ThreadingHTTPServer):
            """R-237 / SPEED-9: disable Nagle on accepted sockets so loopback TLS measures APEX, not 43 ms Nagle + delayed-ACK."""

            def get_request(self) -> Tuple[Any, Any]:
                conn, addr = super().get_request()
                try:
                    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except BaseException:
                    conn.close()
                    raise
                return conn, addr

        self.httpd = _NoDelayThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.httpd.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        sctx.minimum_version = ssl.TLSVersion.TLSv1_3
        sctx.load_cert_chain(str(cert), str(key))
        self.httpd.socket = sctx.wrap_socket(self.httpd.socket, server_side=True)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def client_context(self) -> ssl.SSLContext:
        from apex.live import pooled_http as P
        ctx = P.make_tls_context("1.3")          # the pool's own policy: TLS 1.3, CERT_REQUIRED, check_hostname
        ctx.load_verify_locations(cadata=self.cert_pem.decode())
        return ctx

    def factory(self) -> Callable[..., Any]:
        from apex.live import pooled_http as P
        port, cctx = self.port, self.client_context()

        class LoopbackConnection(P.PinnedKeepAliveHTTPSConnection):
            def connect(self) -> None:           # the pinned public address is swapped for 127.0.0.1:port; TLS + SNI unchanged
                import socket
                sock = socket.create_connection(("127.0.0.1", port), self.timeout)
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    tls = cctx.wrap_socket(sock, server_hostname=self.host)
                except BaseException:
                    sock.close()
                    raise
                tls.settimeout(self._apex_read_timeout)
                self.sock = tls

        return lambda host, ip, ct, rt, ctx: LoopbackConnection(host, ip, connect_timeout_s=ct, read_timeout_s=rt, context=cctx)

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def path_pooled_tls(tmp: Path) -> BenchPath:
    from apex.live import hl_universal_transport as H
    from apex.live import live_signers as L
    from apex.live import pooled_http as P
    srv = LoopbackTlsServer(tmp)
    resolver = lambda host, port: [PUBLIC_IP]    # noqa: E731
    warm = P.PooledMainnetHttpClient(allow_network=True, resolver=resolver, connection_factory=srv.factory())
    cold = P.PooledMainnetHttpClient(allow_network=True, resolver=resolver, connection_factory=srv.factory(), max_idle_per_host=0)
    url, hdr, body = "https://api.hyperliquid.xyz/info", {"Content-Type": "application/json"}, '{"type":"orderStatus"}'
    signer = L.HyperliquidL1Signer(KEY_A)
    tr = H.HLUniversalTransport([H.HLMarket("BTC", 0, 5)], user_address=signer.address, sign_action=signer, http_post=warm.as_hl_post(),
                                allow_network=True, armed=True, clock_ms=lambda: NOW_MS)
    nxt = _counter_cloids("0x", 32, "hl-tls")

    def keepalive() -> Any:
        st, raw = warm.request("POST", url, hdr, body)
        if st != 200:
            raise AssertionError(st)
        return raw

    def cold_connect() -> Any:
        st, raw = cold.request("POST", url, hdr, body)
        if st != 200:
            raise AssertionError(st)
        return raw

    def hl_submit_tls() -> Any:
        ans = tr.submit(hl_order(nxt()))
        if ans.get("status") != "filled":
            raise AssertionError(f"hl tls submit: {ans}")
        return ans
    keepalive()

    def cleanup() -> None:
        warm.close()
        cold.close()
        srv.close()
    return BenchPath("pooled_http_tls", "transport", [
        Stage("keepalive_request", keepalive, "B", "pooled_http on a warm TLS 1.3 connection to 127.0.0.1"),
        Stage("cold_connect_request", cold_connect, "B", "TCP + TLS 1.3 handshake on every request (max_idle_per_host=0)", slow=True),
        Stage("hl_submit_over_tls_keepalive", hl_submit_tls, "B", "the HL L1 order path end to end over the warm pool"),
    ], e2e="hl_submit_over_tls_keepalive", digest=None, deterministic=False, cleanup=cleanup,
        notes=["server and client share this process (loopback): no network latency, only the in-process + kernel loopback cost"])


# ================================================================================================ proposal prototypes (Lane B follow-ups)
# Each prototype below is the measured "expected" side of one docs/pending/W61_HOTPATH_LATENCY_PROPOSALS.md item. They live here, in a
# Lane A file, only to be timed and proven output-identical against the Lane B code they would replace; nothing imports them.
def _secp_signer(private_key_hex: str) -> Tuple[Callable[[bytes], Tuple[int, int, int]], str]:
    """(sign32(digest) -> (r, s, recovery_id), backend): one secp256k1 RFC 6979 recoverable signature over a 32-byte digest."""
    priv = bytes.fromhex(private_key_hex[2:] if private_key_hex.startswith("0x") else private_key_hex)
    try:
        import coincurve
        ck = coincurve.PrivateKey(priv)

        def sign32(digest: bytes) -> Tuple[int, int, int]:
            sig = ck.sign_recoverable(digest, hasher=None)
            return int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:64], "big"), sig[64]
        return sign32, "coincurve"
    except ImportError:
        from eth_keys import keys
        pk = keys.PrivateKey(priv)

        def sign32_k(digest: bytes) -> Tuple[int, int, int]:
            s = pk.sign_msg_hash(digest)
            return s.r, s.s, s.v
        return sign32_k, "eth_keys"


def _eip712_domain_separator(name: str, version: str, chain_id: int, verifying_contract: str) -> bytes:
    from eth_utils import keccak
    dtype = keccak(b"EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)")
    return keccak(dtype + keccak(name.encode()) + keccak(version.encode()) + chain_id.to_bytes(32, "big")
                  + bytes(12) + bytes.fromhex(verifying_contract[2:]))


def proto_hl_fast_sign(private_key_hex: str = KEY_A) -> Tuple[Callable[[Mapping_, int], Dict[str, Any]], str]:
    """live_signers.HyperliquidL1Signer.sign_l1_action without eth_account's generic typed-data encoder: the Agent struct digest from
    a precomputed domain separator and type hash, then one recoverable sign with a key object built once. Same r, s, v."""
    from eth_utils import keccak
    from apex.live import live_signers as L
    domain_sep = _eip712_domain_separator("Exchange", "1", 1337, "0x" + "00" * 20)
    agent_type = keccak(b"Agent(string source,bytes32 connectionId)")
    source_hash = keccak(L.HL_SOURCE_MAINNET.encode())
    sign32, backend = _secp_signer(private_key_hex)

    def sign(action: Mapping_, nonce: int) -> Dict[str, Any]:
        h = L.hl_action_hash(action, nonce)
        r, s, v = sign32(keccak(b"\x19\x01" + domain_sep + keccak(agent_type + source_hash + h)))
        return {"r": hex(r), "s": hex(s), "v": v + 27}
    return sign, backend


def proto_poly_fast_sign(private_key_hex: str = KEY_A) -> Callable[[Mapping_, bool], Dict[str, str]]:
    """live_signers.PolymarketEip712Signer.sign_order with the Order struct hashed from precomputed type hash and domain separators
    (validation unchanged: polymarket_order_message). Same signature and order hash bytes."""
    from eth_utils import keccak
    from apex.live import live_signers as L
    fields = L.POLY_ORDER_TYPES["Order"]
    type_hash = keccak(("Order(" + ",".join(f"{f['type']} {f['name']}" for f in fields) + ")").encode())
    doms = {nr: _eip712_domain_separator(L.POLY_EXCHANGE_NAME, "1", L.POLYGON_CHAIN_ID,
                                         L.POLY_NEG_RISK_CTF_EXCHANGE if nr else L.POLY_CTF_EXCHANGE) for nr in (False, True)}
    sign32, _backend = _secp_signer(private_key_hex)

    def word(kind: str, v: Any) -> bytes:
        return bytes(12) + bytes.fromhex(v[2:]) if kind == "address" else int(v).to_bytes(32, "big")

    def sign(order: Mapping_, neg_risk: bool) -> Dict[str, str]:
        msg = L.polymarket_order_message(order)
        if not isinstance(neg_risk, bool):
            raise L.SignerRefusal("POLY_NEG_RISK_INVALID")
        struct = keccak(type_hash + b"".join(word(f["type"], msg[f["name"]]) for f in fields))
        digest = keccak(b"\x19\x01" + doms[neg_risk] + struct)
        r, s, v = sign32(digest)
        return {"signature": "0x" + r.to_bytes(32, "big").hex() + s.to_bytes(32, "big").hex() + bytes([v + 27]).hex(),
                "order_hash": "0x" + digest.hex()}
    return sign


def _rlp(item: Any) -> bytes:
    """Minimal RLP (Ethereum yellow paper appendix B): bytes and lists of them."""
    if isinstance(item, (bytes, bytearray)):
        b = bytes(item)
        if len(b) == 1 and b[0] < 0x80:
            return b
        return _rlp_len(len(b), 0x80) + b
    body = b"".join(_rlp(x) for x in item)
    return _rlp_len(len(body), 0xC0) + body


def _rlp_len(n: int, offset: int) -> bytes:
    if n < 56:
        return bytes([offset + n])
    nb = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([offset + 55 + len(nb)]) + nb


def _uint(v: int) -> bytes:
    return v.to_bytes((v.bit_length() + 7) // 8, "big") if v else b""


def proto_evm_fast_sign(private_key_hex: str = KEY_A, chain_id: int = 1) -> Callable[[Mapping_], Tuple[str, str]]:
    """live_signers.EvmEip1559Signer.sign_transaction with the type-2 envelope RLP-encoded and hashed directly (validation unchanged:
    EvmEip1559Signer.build_transaction). Returns (raw_tx, tx_hash), byte-identical to eth_account's."""
    from eth_utils import keccak
    from apex.live import live_signers as L
    base = L.EvmEip1559Signer(private_key_hex, chain_id, allow_any_call=True)   # bench only (W62 B3)
    sign32, _backend = _secp_signer(private_key_hex)

    def sign(tx: Mapping_) -> Tuple[str, str]:
        b = base.build_transaction(tx)
        fields = [_uint(b["chainId"]), _uint(b["nonce"]), _uint(b["maxPriorityFeePerGas"]), _uint(b["maxFeePerGas"]), _uint(b["gas"]),
                  bytes.fromhex(b["to"][2:]), _uint(b["value"]), bytes.fromhex(b["data"][2:]),
                  [[bytes.fromhex(e["address"][2:]), [bytes.fromhex(k[2:]) for k in e["storageKeys"]]] for e in b["accessList"]]]
        r, s, v = sign32(keccak(b"\x02" + _rlp(fields)))
        raw = b"\x02" + _rlp(fields + [_uint(v), _uint(r), _uint(s)])
        return "0x" + raw.hex(), "0x" + keccak(raw).hex()
    return sign


def proto_dumps_exact_fast() -> Callable[[Any], str]:
    """deribit_mt5_pred_transports.dumps_exact dispatched on exact builtin types first, strings escaped by the C encoder json.dumps
    itself uses (encode_basestring_ascii); anything else (Decimal, subclasses, refusals) falls back to the original. Same text."""
    from json.encoder import encode_basestring_ascii as esc
    from apex.live import deribit_mt5_pred_transports as T

    def enc(obj: Any) -> str:
        t = type(obj)
        if t is str:
            return esc(obj)
        if obj is None:
            return "null"
        if obj is True:
            return "true"
        if obj is False:
            return "false"
        if t is int:
            return str(obj)
        if t is dict:
            parts = []
            for k, v in obj.items():
                if type(k) is not str:
                    return T.dumps_exact(obj)
                parts.append(esc(k) + ":" + enc(v))
            return "{" + ",".join(parts) + "}"
        if t is list or t is tuple:
            return "[" + ",".join(enc(v) for v in obj) + "]"
        return T.dumps_exact(obj)
    return enc


_CTL_RE = re.compile(r"[\x00-\x1f\x7f]")


def proto_has_ctl(s: str) -> bool:
    """deribit_mt5_pred_transports._has_ctl as one compiled-regex scan instead of a per-character generator."""
    return _CTL_RE.search(s) is not None


def proto_is_link(p: Path) -> bool:
    """deribit_mt5_pred_transports._is_link (is_symlink + is_junction: two lstat calls) as one os.lstat."""
    import stat as _stat
    try:
        st = os.lstat(p)
    except (OSError, ValueError):
        return False
    return _stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", None) == getattr(_stat, "IO_REPARSE_TAG_MOUNT_POINT", -1)


def path_proposals(tmp: Path) -> BenchPath:
    from apex import core_bridge as CB
    from apex import fsutil
    from apex.live import deribit_mt5_pred_transports as T
    from apex.live import hl_universal_transport as H
    from apex.live import live_signers as L
    stages: List[Stage] = []

    def pair(name: str, cur: Callable[[], Any], new: Callable[[], Any], note: str = "") -> None:
        if cur() != new():
            raise AssertionError(f"prototype {name} differs from the current code")
        stages.append(Stage(f"{name}.current", cur, "B"))
        stages.append(Stage(f"{name}.proposed", new, "A", note or "prototype only; output-identical"))

    hl_signer = L.HyperliquidL1Signer(KEY_A)
    hl_fast, backend = proto_hl_fast_sign()
    tr = H.HLUniversalTransport([H.HLMarket("BTC", 0, 5)], user_address=hl_signer.address, clock_ms=lambda: NOW_MS)
    action = tr.build_order_action(hl_order("0x" + "ab" * 16))
    pair("hl_eip712_sign", lambda: hl_signer(action, NOW_MS), lambda: hl_fast(action, NOW_MS), f"precomputed digest + {backend}")

    poly = L.PolymarketEip712Signer(KEY_A)
    poly_fast = proto_poly_fast_sign()
    order = {"salt": 123456789, "maker": poly.address, "signer": poly.address, "taker": L.ZERO_ADDRESS, "tokenId": "1" * 20,
             "makerAmount": "5600000", "takerAmount": "10000000", "expiration": "0", "nonce": "0", "feeRateBps": "0", "side": "BUY",
             "signatureType": 0}
    pair("poly_eip712_sign_order", lambda: poly.sign_order(order, False), lambda: poly_fast(order, False))

    evm = L.EvmEip1559Signer(KEY_A, 1, allow_any_call=True)             # bench only (W62 B3)
    evm_fast = proto_evm_fast_sign()
    tx = {"to": "0x87870Bca3F3fD6335C3F4ce8392D69350B4fA4E2", "nonce": 7, "gas": 300_000, "maxFeePerGas": 40 * 10 ** 9,
          "maxPriorityFeePerGas": 2 * 10 ** 9, "value": 0,
          "data": L.aave_v3_supply("0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48", 5_000_000, evm.address)}

    def evm_cur() -> Tuple[str, str]:
        st = evm.sign_transaction(tx)
        return st.raw_tx, st.tx_hash
    pair("evm_eip1559_sign", evm_cur, lambda: evm_fast(tx))

    fast_dumps = proto_dumps_exact_fast()
    doc = {"jsonrpc": "2.0", "id": 7, "method": "private/buy", "params": {
        "instrument_name": "BTC-26MAR27-90000-P", "amount": Decimal("0.3"), "type": "limit", "price": Decimal("0.0055"),
        "label": "apx" + "0" * 29, "reduce_only": False, "post_only": True, "tags": ["a", "bé", None, 3]}}
    pair("dumps_exact", lambda: T.dumps_exact(doc), lambda: fast_dumps(doc))

    header = base64.b64encode(hashlib.sha512(b"x").digest() * 4).decode()          # a 344-character signature header value
    pair("has_ctl_header_scan", lambda: T._has_ctl(header), lambda: proto_has_ctl(header))

    probe = tmp / "link_probe.json"
    probe.write_bytes(b"{}")
    pair("is_link_check", lambda: T._is_link(probe), lambda: proto_is_link(probe))

    index = tmp / "poly_index.json"
    entries = {f"apx{i:029d}": {"token_id": "1" * 20, "order_id": "0x" + "ab" * 32, "state": "ACKED", "ts_ms": NOW_MS}
               for i in range(50)}
    body = T.dumps_exact({"schema": "bench", "entries": entries}).encode()
    journal = open(tmp / "poly_journal.jsonl", "ab")
    line = (T.dumps_exact({"cloid": "apx" + "1" * 29, "state": "INTENT", "ts_ms": NOW_MS}) + "\n").encode()

    def journal_append() -> None:
        journal.write(line)
        journal.flush()
        os.fsync(journal.fileno())
    stages.append(Stage("poly_index_put.current", lambda: (T._read_json_file(index), fsutil.write_durable(index, body, backup=True)),
                        "B", "one _index_put: whole-file read, then rewrite + .bak, each fsync'd (send does this twice)", slow=True))
    stages.append(Stage("poly_index_put.proposed", journal_append, "A", "append one JSONL record + one fsync (index kept in memory)",
                        slow=True))

    if rust_routes()["hl_alo_maker_price"][0] == "rust":
        raw = getattr(CB._core, CB.SPEED_STACK_KERNELS["hl_alo"])
        stages.append(Stage("hl_alo_dispatch.wrapper_native", rust_kernel_calls()["hl_alo_maker_price"], "B", rust_switch="1"))
        stages.append(Stage("hl_alo_dispatch.raw_native_call", lambda: raw("97000.5", "97001.5", True, "0.5", 5, 1), "B",
                            "the compiled kernel alone: the floor a leaner core_bridge dispatch approaches"))

    def cleanup() -> None:
        journal.close()
    return BenchPath("lane_b_prototypes", "proposals", stages, e2e="hl_eip712_sign.proposed",
                     digest=_sha(json.dumps(hl_fast(action, NOW_MS), sort_keys=True)), cleanup=cleanup)


# ================================================================================================ the runner
PATH_BUILDERS: Dict[str, Callable[..., BenchPath]] = {
    "envelope": lambda tmp: path_envelope(),
    "rust_kernels": lambda tmp: path_rust(),
    "hl_l1_order": lambda tmp: path_hl(),
    "binance": lambda tmp: path_binance(),
    "okx": lambda tmp: path_okx(),
    "bybit": lambda tmp: path_bybit(),
    "coinbase": lambda tmp: path_coinbase(),
    "polymarket": path_polymarket,
    "kalshi": path_kalshi,
    "deribit": lambda tmp: path_deribit(),
    "evm_eip1559_relay": lambda tmp: path_evm(),
    "solana_jito": lambda tmp: path_jito(),
    "sui_ptb": lambda tmp: path_sui(),
    "mt5_bridge": path_mt5,
    "pooled_http_tls": path_pooled_tls,
    "lane_b_prototypes": path_proposals,
}
PATH_NAMES: Tuple[str, ...] = tuple(PATH_BUILDERS)
STAGE_KEYS = ("n", "p50_us", "p90_us", "p99_us", "max_us", "mean_us")


_ME_REL = "apex/latency_bench.py:"


def _repo_caller(stats: Dict[Any, Any], key: Any, max_hops: int = 24) -> Optional[Tuple[str, str]]:
    """The nearest repo function up the heaviest caller chain of a profiled frame: ("file:line function", lane), or None."""
    seen = set()
    for _ in range(max_hops):
        entry = stats.get(key)
        if entry is None or not entry[4]:
            return None
        key = max(entry[4].items(), key=lambda kv: (kv[1][3], str(kv[0])))[0]   # the caller that spends the most cumulative time
        if key in seen:
            return None
        seen.add(key)
        loc, lane = rel_location(key[0])
        if lane != "ext":
            return f"{loc}:{key[1]} {key[2]}", lane
    return None


def profile_hotspots(fn: Callable[[], Any], calls: int, top: int = 12) -> List[Dict[str, Any]]:
    """cProfile over `calls` runs of fn: the functions with the most own time (tottime), per call in microseconds, with file:line and
    lane. The benchmark's own frames and the fakes are dropped (they are the edge, not the path)."""
    prof = cProfile.Profile()
    prof.enable()
    try:
        for _ in range(calls):
            fn()
    finally:
        prof.disable()
    st = pstats.Stats(prof)
    total = st.total_tt or 1e-12
    me = Path(__file__).resolve()
    rows = []
    for (filename, line, func), (cc, nc, tt, ct, callers) in st.stats.items():   # type: ignore[attr-defined]
        try:
            if filename and not filename.startswith("<") and Path(filename).resolve() == me:
                continue
        except OSError:
            pass
        loc, lane = rel_location(filename)
        where = f"{loc}:{line}" if line else (loc if loc != "~" else "<builtin>")
        repo_site = where if lane != "ext" else None
        if lane == "ext":                        # a stdlib / third-party / builtin frame: charge it to the repo code that calls it
            site = _repo_caller(st.stats, (filename, line, func))     # type: ignore[attr-defined]
            if site is not None:
                if site[0].startswith(_ME_REL):  # spent by the benchmark's own fakes / loopback server: the edge, not the path
                    continue
                repo_site, lane = site
        rows.append({"where": where, "function": func, "lane": lane, "repo_site": repo_site,
                     "self_us_per_call": round(tt / calls * 1e6, 2), "cum_us_per_call": round(ct / calls * 1e6, 2),
                     "calls_per_call": round(nc / calls, 2), "share_pct": round(100.0 * tt / total, 1)})
    rows.sort(key=lambda r: (-r["self_us_per_call"], r["where"], r["function"]))
    return rows[:top]


def run_path(name: str, tmp: Path, cfg: Dict[str, int], *, profile: bool = True) -> Dict[str, Any]:
    try:
        bp = PATH_BUILDERS[name](tmp)
    except PathSkipped as e:
        return {"path": name, "skipped": str(e)}
    except ImportError as e:
        return {"path": name, "skipped": f"import: {e.name or e}"}
    try:
        stages = []
        for st in bp.stages:
            row: Dict[str, Any] = {"stage": st.name, "lane": st.lane}
            if bp.edge is not None and st.name == bp.edge_stage:
                bp.edge.reset()
            n, warm = (cfg["slow_n"], max(1, cfg["warmup"] // 4)) if st.slow else (cfg["n"], cfg["warmup"])
            with (_RustSwitch(st.rust_switch) if st.rust_switch is not None else _NoSwitch()):
                row.update(measure(st.fn, n, warm))
            if bp.edge is not None and st.name == bp.edge_stage and bp.edge.calls:
                per_call = bp.edge.ns / 1000.0 / bp.edge.calls * (bp.edge.calls / (n + warm))
                row["edge_us_mean"] = round(per_call, 2)
                row["in_process_mean_us"] = round(row["mean_us"] - per_call, 2)
            with (_RustSwitch(st.rust_switch) if st.rust_switch is not None else _NoSwitch()):
                row["alloc_peak_kib"] = alloc_peak_kib(st.fn, cfg["alloc_n"])
            if st.note:
                row["note"] = st.note
            stages.append(row)
        out: Dict[str, Any] = {"path": name, "group": bp.group, "e2e_stage": bp.e2e, "deterministic": bp.deterministic,
                               "wire_sha256": bp.digest, "stages": stages, "notes": list(bp.notes)}
        if profile:
            e2e = next(s for s in bp.stages if s.name == bp.e2e)
            with (_RustSwitch(e2e.rust_switch) if e2e.rust_switch is not None else _NoSwitch()):
                out["hotspots"] = profile_hotspots(e2e.fn, cfg["slow_n"] if e2e.slow else cfg["profile_n"])
        return out
    finally:
        if bp.cleanup is not None:
            bp.cleanup()


def rank_bottlenecks(results: Sequence[Dict[str, Any]], top: int = 10, per_path: int = 2) -> List[Dict[str, Any]]:
    """The global top hot spots: every path's profiled frames by own microseconds per e2e call, at most per_path rows per path so
    one slow path does not hide the others (the proposal prototypes are excluded: they are not a live path)."""
    rows = []
    for r in results:
        if r.get("skipped") or r.get("group") == "proposals":
            continue
        for h in r.get("hotspots", ())[:per_path]:
            rows.append({"path": r["path"], **h})
    rows.sort(key=lambda x: (-x["self_us_per_call"], x["path"], x["where"]))
    return rows[:top]


def run(paths: Optional[Sequence[str]] = None, *, fast: bool = True, profile: bool = True) -> Dict[str, Any]:
    """Run the benchmark. Returns the report dict (schema apex.latency_bench.v1). Offline: no socket leaves 127.0.0.1."""
    names = list(paths) if paths else list(PATH_NAMES)
    unknown = [n for n in names if n not in PATH_BUILDERS]
    if unknown:
        raise ValueError(f"unknown path(s): {', '.join(unknown)}")
    cfg = dict(FAST if fast else FULL)
    tmp = Path(tempfile.mkdtemp(prefix="apex_latency_bench_"))
    t0 = time.perf_counter()
    try:
        results = [run_path(n, tmp, cfg, profile=profile) for n in names]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    from apex import core_bridge as CB
    return {
        "schema": SCHEMA, "mode": "fast" if fast else "full", "config": cfg, "python": sys.version.split()[0],
        "platform": sys.platform, "rust_core_built": CB._core is not None, "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE, "paths": results, "top_bottlenecks": rank_bottlenecks(results) if profile else [],
        "elapsed_s": round(time.perf_counter() - t0, 2),
    }


# ================================================================================================ text report
def format_table(report: Dict[str, Any]) -> str:
    lines = [f"APEX hot-path latency ({report['mode']}, n={report['config']['n']}, python {report['python']}, "
             f"rust_core_built={report['rust_core_built']})",
             f"{'path':<20} {'stage':<40} {'lane':<4} {'p50':>9} {'p90':>9} {'p99':>9} {'max':>9} {'edge':>7} {'KiB':>7}"]
    for r in report["paths"]:
        if r.get("skipped"):
            lines.append(f"{r['path']:<20} SKIPPED: {r['skipped']}")
            continue
        for s in r["stages"]:
            edge = f"{s['edge_us_mean']:.1f}" if "edge_us_mean" in s else ""
            kib = "" if s.get("alloc_peak_kib") is None else f"{s['alloc_peak_kib']:.1f}"
            lines.append(f"{r['path']:<20} {s['stage'][:40]:<40} {s['lane']:<4} {s['p50_us']:>9.1f} {s['p90_us']:>9.1f} "
                         f"{s['p99_us']:>9.1f} {s['max_us']:>9.1f} {edge:>7} {kib:>7}")
    if report.get("top_bottlenecks"):
        lines.append("")
        lines.append("Top bottlenecks (own time per e2e call, cProfile):")
        for i, b in enumerate(report["top_bottlenecks"], 1):
            site = b["where"] if b["repo_site"] in (None, b["where"]) else f"{b['repo_site']} -> {b['where']}"
            lines.append(f"{i:>2}. {b['self_us_per_call']:>9.1f} us  {b['path']:<18} [{b['lane']}] {site} {b['function'][:48]}")
    lines.append(f"elapsed {report['elapsed_s']} s")
    return "\n".join(lines)


def format_markdown(report: Dict[str, Any]) -> str:
    out = ["| path | stage | lane | p50 µs | p90 µs | p99 µs | max µs | edge µs | KiB |", "|---|---|---|---:|---:|---:|---:|---:|---:|"]
    for r in report["paths"]:
        if r.get("skipped"):
            out.append(f"| {r['path']} | skipped: {r['skipped']} | | | | | | | |")
            continue
        for s in r["stages"]:
            out.append(f"| {r['path']} | {s['stage']} | {s['lane']} | {s['p50_us']:.1f} | {s['p90_us']:.1f} | {s['p99_us']:.1f} | "
                       f"{s['max_us']:.1f} | {s.get('edge_us_mean', '')} | {'' if s.get('alloc_peak_kib') is None else s['alloc_peak_kib']} |")
    if report.get("top_bottlenecks"):
        out += ["", "| # | µs/call | path | lane | file:line | function |", "|---:|---:|---|---|---|---|"]
        for i, b in enumerate(report["top_bottlenecks"], 1):
            site = b["where"] if b["repo_site"] in (None, b["where"]) else f"{b['repo_site']} → {b['where']}"
            out.append(f"| {i} | {b['self_us_per_call']:.1f} | {b['path']} | {b['lane']} | `{site}` | `{b['function']}` |")
    return "\n".join(out)
