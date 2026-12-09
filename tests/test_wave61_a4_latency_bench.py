"""Wave 61 track A4: the offline hot-path latency benchmark (apex/latency_bench.py, scripts/latency_bench.py) and the output identity of
every optimization it drove.

1. The bench: fast mode runs every path in seconds with no network beyond 127.0.0.1, its report has a fixed structure, deterministic
   paths give the same wire digest every time, and no live entry point can reach it.
2. Lane A optimizations (apex/signal_envelope_bridge.py, apex/fund/benchmark_certifier.py): each is compared with the original code,
   kept verbatim below as a reference, on a corpus of normal and adversarial inputs and on every valid Stage 1-7 envelope.
3. Lane B proposal prototypes (docs/pending/W61_HOTPATH_LATENCY_PROPOSALS.md): each prototype gives the same bytes as the Lane B code
   it would replace, so the measured "expected" numbers are for a drop-in change.
"""
from __future__ import annotations

import ast
import enum
import hashlib
import json
import math
import os
import socket
import subprocess
import sys
from collections import OrderedDict
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any, Iterable, List, Mapping, Optional, Tuple

import pytest

from apex import latency_bench as LB
from apex import signal_envelope_bridge as SEB
from apex.fund import benchmark_certifier as BC
from tests.test_live_reachability import compute_live_reachable

ROOT = Path(__file__).resolve().parents[1]
LOOPBACK = ("127.0.0.1", "localhost", "::1")


@pytest.fixture()
def loopback_only(monkeypatch):
    """Any socket to a non-loopback address fails the test: the bench must never leave this machine."""
    real_connect, real_create, real_gai = socket.socket.connect, socket.create_connection, socket.getaddrinfo

    def connect(self, address):
        if not (isinstance(address, tuple) and address and address[0] in LOOPBACK):
            raise AssertionError(f"the bench opened a non-loopback socket to {address!r}")
        return real_connect(self, address)

    def create_connection(address, *a, **k):
        if address[0] not in LOOPBACK:
            raise AssertionError(f"the bench connected to {address!r}")
        return real_create(address, *a, **k)

    def getaddrinfo(host, *a, **k):
        if host not in LOOPBACK:
            raise AssertionError(f"the bench resolved {host!r}")
        return real_gai(host, *a, **k)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket, "create_connection", create_connection)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


@pytest.fixture(scope="module")
def fast_report():
    mp = pytest.MonkeyPatch()
    real_create, real_gai = socket.create_connection, socket.getaddrinfo

    def create_connection(address, *a, **k):
        assert address[0] in LOOPBACK, address
        return real_create(address, *a, **k)

    def getaddrinfo(host, *a, **k):
        assert host in LOOPBACK, host
        return real_gai(host, *a, **k)

    mp.setattr(socket, "create_connection", create_connection)
    mp.setattr(socket, "getaddrinfo", getaddrinfo)
    try:
        yield LB.run(fast=True, profile=True)
    finally:
        mp.undo()


# ================================================================================================ 1. the bench
def test_module_posture_and_not_live_reachable():
    assert LB.LIVE_ORDER_CAPABLE is False and LB.EXECUTION_MODE == "OFFLINE_BENCHMARK_ONLY" and LB.PAPER_SHADOW_ONLY is True
    reachable = compute_live_reachable(ROOT)
    for rel in ("apex/latency_bench.py", "scripts/latency_bench.py"):
        assert rel not in reachable, f"{rel} must never be imported by a live entry point"
    tree = ast.parse((ROOT / "apex/latency_bench.py").read_text(encoding="utf-8"))
    flags = [s for s in tree.body if isinstance(s, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "LIVE_ORDER_CAPABLE"
                                                                       for t in s.targets)]
    assert len(flags) == 1 and flags[0].value.value is False


def test_new_files_are_lane_a_and_lf():
    from scripts.check_lane_guard import evaluate_paths
    files = ["apex/latency_bench.py", "scripts/latency_bench.py", "apex/signal_envelope_bridge.py", "apex/fund/benchmark_certifier.py",
             "tests/test_wave61_a4_latency_bench.py", "docs/pending/W61_HOTPATH_LATENCY_PROPOSALS.md"]
    assert evaluate_paths(files)["verdict"] == "PASS_LANE_A"
    for rel in files:
        assert b"\r\n" not in (ROOT / rel).read_bytes(), f"{rel} has CRLF line endings"


def test_fast_mode_structure_and_budget(fast_report):
    r = fast_report
    assert r["schema"] == LB.SCHEMA and r["mode"] == "fast" and r["live_order_capable"] is False
    assert [p["path"] for p in r["paths"]] == list(LB.PATH_NAMES)
    # a few seconds locally; the Linux Fast Gate runs this beside ~110 suites on parallel workers (55 s seen, W65 #637). A wall-clock
    # budget on a shared runner is a flake source, so on CI/xdist this only catches a hang (the bench's own stage timings are the
    # measurement; w68's ratchets pin allocation, not time).
    ceiling = 300 if (os.environ.get("CI") or os.environ.get("PYTEST_XDIST_WORKER")) else 30
    assert r["elapsed_s"] < ceiling, f"fast mode took {r['elapsed_s']} s (budget: a few seconds; {ceiling} s ceiling here)"
    ran = [p for p in r["paths"] if not p.get("skipped")]
    assert {p["path"] for p in ran} >= {"envelope", "rust_kernels", "binance", "okx", "bybit", "deribit", "solana_jito", "sui_ptb"}
    for p in ran:
        assert p["e2e_stage"] in [s["stage"] for s in p["stages"]]
        assert isinstance(p["deterministic"], bool) and isinstance(p["notes"], list)
        assert (p["wire_sha256"] is None) or (len(p["wire_sha256"]) == 64)
        for s in p["stages"]:
            for k in LB.STAGE_KEYS:
                assert k in s, (p["path"], s["stage"], k)
            assert 0 < s["p50_us"] <= s["p90_us"] <= s["p99_us"] <= s["max_us"], (p["path"], s)
            assert s["lane"] in ("A", "B", "ext")
            if "edge_us_mean" in s:
                assert 0 <= s["edge_us_mean"] <= s["mean_us"] and s["in_process_mean_us"] <= s["mean_us"]
        assert p["hotspots"], p["path"]
        for h in p["hotspots"]:
            assert set(h) >= {"where", "function", "lane", "repo_site", "self_us_per_call", "cum_us_per_call", "calls_per_call"}
            assert h["lane"] in ("A", "B", "ext") and not str(h["repo_site"] or "").startswith("apex/latency_bench.py")
    top = r["top_bottlenecks"]
    assert 1 <= len(top) <= 10 and top == sorted(top, key=lambda b: -b["self_us_per_call"])
    assert all(b["path"] != "lane_b_prototypes" for b in top)
    assert sum(1 for b in top if b["path"] == top[0]["path"]) <= 2


def test_skips_are_only_for_missing_dependencies(fast_report):
    for p in fast_report["paths"]:
        if p.get("skipped"):
            assert p["skipped"].startswith(("import:", "HL signer unavailable")), p


def test_text_and_markdown_reports(fast_report):
    txt = LB.format_table(fast_report)
    md = LB.format_markdown(fast_report)
    for p in fast_report["paths"]:
        assert p["path"] in txt and p["path"] in md
    assert "Top bottlenecks" in txt and "| # | µs/call |" in md


def test_deterministic_paths_give_the_same_wire_bytes_every_build(tmp_path, loopback_only):
    for name in ("envelope", "rust_kernels", "hl_l1_order", "binance", "okx", "bybit", "deribit", "evm_eip1559_relay", "solana_jito",
                 "sui_ptb"):
        digests = []
        for i in range(2):
            d = tmp_path / f"{name}{i}"
            d.mkdir()
            try:
                bp = LB.PATH_BUILDERS[name](d)
            except (LB.PathSkipped, ImportError):
                break
            try:
                assert bp.deterministic and bp.digest
                digests.append(bp.digest)
            finally:
                if bp.cleanup:
                    bp.cleanup()
        assert len(set(digests)) <= 1, name


def test_percentile_and_measure_primitives():
    xs = list(range(1, 101))
    assert LB.percentile(xs, 50) == 50 and LB.percentile(xs, 90) == 90 and LB.percentile(xs, 99) == 99 and LB.percentile(xs, 100) == 100
    assert LB.percentile([7], 99) == 7
    with pytest.raises(ValueError):
        LB.percentile([], 50)
    m = LB.measure(lambda: None, 10, 2)
    assert m["n"] == 10 and m["p50_us"] <= m["max_us"]


def test_cli_lists_and_runs_one_path(tmp_path):
    out = subprocess.run([sys.executable, str(ROOT / "scripts/latency_bench.py"), "--list"], capture_output=True, text=True, cwd=ROOT,
                         timeout=120)
    assert out.returncode == 0 and out.stdout.split() == list(LB.PATH_NAMES)
    j, md = tmp_path / "r.json", tmp_path / "r.md"
    out = subprocess.run([sys.executable, str(ROOT / "scripts/latency_bench.py"), "--paths", "binance", "--no-profile", "--json", str(j),
                          "--markdown", str(md)], capture_output=True, text=True, cwd=ROOT, timeout=120)
    assert out.returncode == 0, out.stderr
    rep = json.loads(j.read_text(encoding="utf-8"))
    assert [p["path"] for p in rep["paths"]] == ["binance"] and "| binance |" in md.read_text(encoding="utf-8")


def test_unknown_path_is_refused():
    with pytest.raises(ValueError, match="unknown path"):
        LB.run(["nope"])


def test_bench_counsel_stub_is_per_instance_and_the_record_is_never_reworded(tmp_path, loopback_only):
    """W65 N-008 companion: the bench passes the counsel gate by stubbing ITS OWN transport instance, never the class, the module
    loader or the record's text (which still says it is not a legal opinion, so the live loader refuses it)."""
    pytest.importorskip("eth_account")
    pytest.importorskip("cryptography")
    from apex.live import deribit_mt5_pred_transports as T
    classes = (T.PolymarketClobTransport, T.KalshiRestTransport)
    before = ({c: c.__dict__.get("_counsel_record") for c in classes}, T.load_counsel_record,
              [c for c in T.PolymarketClobTransport.__mro__ if "_counsel_record" in c.__dict__][0].__dict__["_counsel_record"])
    assert LB.path_polymarket(tmp_path / "pm").name == "polymarket"   # the armed opening sends (stage callable already ran once)
    assert LB.path_kalshi(tmp_path / "ks").name == "kalshi"
    after = ({c: c.__dict__.get("_counsel_record") for c in classes}, T.load_counsel_record,
             [c for c in T.PolymarketClobTransport.__mro__ if "_counsel_record" in c.__dict__][0].__dict__["_counsel_record"])
    assert after == before
    assert not (tmp_path / "pm" / "counsel").exists() and not (tmp_path / "ks" / "counsel").exists()
    for venue in ("polymarket", "kalshi"):
        rec = LB._bench_counsel_record(venue)
        assert "not a legal opinion" in rec["counsel"].casefold() and rec["venue"] == venue

        class Box:
            pass
        box = Box()
        assert LB._stub_counsel_gate(box, venue)["record_sha256"] == box._counsel_record()["record_sha256"]
        assert not hasattr(Box, "_counsel_record")


# ================================================================================================ 2. Lane A identity: references
# The original implementations, verbatim from feat/agent-desk before Wave 61 A4.
def _ref_sanitize_json(obj: Any) -> Any:
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"Non-finite Decimal in JSON output: {obj!r}")
        f = float(obj)
        return 0.0 if f == 0.0 else f
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float in JSON output: {obj!r}")
        return 0.0 if obj == 0.0 else obj
    if isinstance(obj, str):
        return obj
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _ref_sanitize_json(obj.to_dict())
    if isinstance(obj, Mapping):
        return {str(k): _ref_sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_ref_sanitize_json(x) for x in obj]
    raise TypeError(f"Unsupported type for strict JSON serialization: {type(obj).__name__}")


def _ref_strict_json_dumps(obj: Any) -> str:
    clean = _ref_sanitize_json(obj)
    return json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _ref_fingerprint(payload_without_hash: Mapping[str, Any]) -> str:
    if not isinstance(payload_without_hash, Mapping):
        raise ValueError("payload_without_hash must be a mapping")
    envelope = {"domain": BC.CERTIFICATION_DOMAIN_TAG, "payload": _ref_sanitize_json(payload_without_hash)}
    return hashlib.sha256(_ref_strict_json_dumps(envelope).encode("utf-8")).hexdigest()


def _ref_walk(obj: Any, depth: int = 0) -> Iterable[Tuple[Optional[str], Any]]:
    if depth > SEB._SCAN_MAX_DEPTH:
        raise SEB.EnvelopeRefusal("MALFORMED_CANDIDATE", "candidate nested too deeply")
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            yield (k if isinstance(k, str) else None), v
            yield from _ref_walk(v, depth + 1)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield None, v
            yield from _ref_walk(v, depth + 1)


def _ref_refuse_testnet_markers(obj: Any) -> None:
    for k, v in _ref_walk(obj):
        if k is None:
            continue
        kl = k.lower()
        if kl in ("network", "market_tier") and v != SEB.NETWORK_MAINNET:
            raise SEB.EnvelopeRefusal("TESTNET_TARGET_REFUSED", f"{SEB._clean(k, 32)} must be {SEB.NETWORK_MAINNET}")
        if kl in SEB._TESTNET_FLAG_KEYS and v is not False:
            raise SEB.EnvelopeRefusal("TESTNET_TARGET_REFUSED", f"{SEB._clean(k, 32)} flag set")
        if kl in SEB._ENDPOINT_KEYS | {"venue", "symbol", "instrument", "chain", "market"} and isinstance(v, str) \
                and SEB._TESTNET_RE.search(v):
            raise SEB.EnvelopeRefusal("TESTNET_TARGET_REFUSED", f"{SEB._clean(k, 32)} names a test environment")


def _ref_utc_ms(ts: Any) -> int:
    if not isinstance(ts, str):
        raise SEB.EnvelopeRefusal("CERT_FIELD_INVALID", "certified_at_utc")
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ"):
        try:
            dt = datetime.strptime(ts, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        delta = dt - SEB._EPOCH
        return delta.days * 86_400_000 + delta.seconds * 1000 + delta.microseconds // 1000
    raise SEB.EnvelopeRefusal("CERT_FIELD_INVALID", "certified_at_utc is not ISO-8601 UTC (Z)")


class _ToDict:
    def __init__(self, d):
        self.d = d

    def to_dict(self):
        return self.d


class _Color(enum.IntEnum):
    RED = 1


class _Str(str):
    pass


class _DictWithToDict(dict):
    def to_dict(self):
        return {"replaced": True}


class _ListMapping(list, Mapping):                 # a list that is also a Mapping: the Mapping branch must win, as before
    def __getitem__(self, k):
        return list.__getitem__(self, k) if isinstance(k, int) else "v"

    def __iter__(self):
        return iter(["a", "b"])

    def __len__(self):
        return 2

    _ITEMS = [("a", 1), ("b", [2, {"c": 3}])]     # the same objects on every call, so the walks can be compared by identity

    def items(self):
        return list(self._ITEMS)


def _deep(n: int, leaf: Any) -> Any:
    x = leaf
    for i in range(n):
        x = {"k": x} if i % 2 else [x]
    return x


def _corpus() -> List[Any]:
    return [
        None, True, False, 0, -1, 2 ** 70, 1.5, -0.0, 0.0, 1e300, "", "x", _Str("s"), _Color.RED, Decimal("1.10"), Decimal("-0"),
        Decimal("1E+5"), [], (), {}, [1, (2, 3), {"a": None}], {1: "int key", "b": (Decimal("0.5"), -0.0)}, OrderedDict(z=1, a=[2]),
        MappingProxyType({"m": {"n": [1, 2.5]}}), _ToDict({"t": (1, 2)}), {"nested": _ToDict([Decimal("2.5"), {"q": 1}])},
        _DictWithToDict(a=1), _ListMapping([9, 8]), {"network": "TESTNET"}, {"venue_url": "https://api.drift.trade"},
        {"legs": [{"venue": "binance-testnet"}]}, {"customer_id": 1}, {"symbol": "BTC", "rpc_url": "https://sepolia.x"},
        _deep(11, 1), _deep(12, 1), _deep(13, 1), _deep(12, {"a": 1}), _deep(12, [1]), _deep(13, "s"), _deep(14, None),
        {"a": _deep(12, 1), "network": "TESTNET"}, [{"is_testnet": True}, _deep(20, 0)], b"bytes", {"k": object()},
    ]


def _outcome(fn, *a):
    try:
        return ("ok", fn(*a))
    except Exception as e:                       # noqa: BLE001 - the exact exception type and message are the comparison
        return ("raise", type(e).__name__, str(e))


def _walk_outcome(walk, obj):
    """Pairs (key, id(value)) up to the end or the first refusal, plus the refusal: laziness included."""
    out = []
    try:
        for k, v in walk(obj):
            out.append((k, id(v)))
    except SEB.EnvelopeRefusal as e:
        out.append(("refused", e.code))
    return out


# ================================================================================================ 2. Lane A identity: tests
@pytest.mark.parametrize("i", range(len(_corpus())))
def test_sanitize_json_matches_the_original(i):
    obj = _corpus()[i]
    assert _outcome(BC._sanitize_json, obj) == _outcome(_ref_sanitize_json, obj)
    a, b = _outcome(BC._sanitize_json, obj), _outcome(_ref_sanitize_json, obj)
    if a[0] == "ok":                             # equal is not enough for floats: -0.0 == 0.0, so compare the canonical bytes too
        assert json.dumps(a[1], sort_keys=True) == json.dumps(b[1], sort_keys=True)


def test_sanitize_json_is_idempotent_on_its_output():
    for obj in _corpus():
        res = _outcome(_ref_sanitize_json, obj)
        if res[0] == "ok":
            once = res[1]
            assert json.dumps(_ref_sanitize_json(once), sort_keys=True) == json.dumps(once, sort_keys=True)


@pytest.mark.parametrize("i", range(len(_corpus())))
def test_certificate_fingerprint_matches_the_original(i):
    obj = _corpus()[i]
    payload = obj if isinstance(obj, Mapping) else {"value": obj}
    assert _outcome(BC.compute_certificate_fingerprint, payload) == _outcome(_ref_fingerprint, payload)


def test_real_certificates_fingerprint_and_verify_identically():
    for sid in ("stack_core", "funding_dispersion", "mev_bot_v3"):
        cert = LB.bench_cert(sid)
        body = {k: v for k, v in cert.items() if k != "certificate_sha256"}
        assert BC.compute_certificate_fingerprint(body) == _ref_fingerprint(body) == cert["certificate_sha256"]
        assert BC.verify_certificate_integrity(cert) == (True, "OK")
        tampered = dict(cert, dsr=0.954)
        assert BC.verify_certificate_integrity(tampered)[0] is False


@pytest.mark.parametrize("i", range(len(_corpus())))
def test_walk_matches_the_original_lazily(i):
    obj = _corpus()[i]
    assert _walk_outcome(SEB._walk, obj) == _walk_outcome(_ref_walk, obj)


@pytest.mark.parametrize("i", range(len(_corpus())))
def test_guards_match_the_original(i):
    obj = _corpus()[i]
    assert _outcome(SEB.refuse_testnet_markers, obj) == _outcome(_ref_refuse_testnet_markers, obj)
    assert SEB._TESTNET_SCAN_KEYS == SEB._ENDPOINT_KEYS | {"venue", "symbol", "instrument", "chain", "market"}


@pytest.mark.parametrize("ts", ["2026-11-30T00:00:00Z", "2026-11-30T00:00:00.123456Z", "2026-1-5T1:2:3Z", "2026-11-30 00:00:00",
                                "2026-11-30T00:00:00+00:00", "", "garbage", 5, None, _Str("2026-11-30T00:00:00Z")])
def test_utc_ms_matches_the_original_cached_or_not(ts):
    for _ in range(3):                           # the second and third calls come from the cache
        assert _outcome(SEB._utc_ms, ts) == _outcome(_ref_utc_ms, ts)


def test_every_stage_envelope_is_byte_identical_to_the_original_code(monkeypatch):
    """All 17 valid Stage 1-7 openings plus refusal candidates, built with the optimized code and again with every optimized function
    swapped back to its original: the same envelopes (canonical JSON) and the same refusal codes."""
    from tests import test_wave60_a4_signal_envelope_bridge as W

    def build_all() -> List[str]:
        out = [json.dumps(e, sort_keys=True, default=str) for e in W.all_valid_openings()]
        bad = [dict(W.s2(), network="TESTNET"), dict(W.s2(), venue_url="https://drift.trade"), dict(W.s3(), customer_id="x"),
               dict(W.s2(), legs=_deep(14, 1)), dict(W.s3(), legs=[dict(W.s3()["legs"][0], symbol="SOL-TESTNET")]),
               dict(W.s2(), max_notional_usd="5")]
        for c in bad:
            for build in (SEB.build_stage2_hl_envelope, SEB.build_stage3_cex_envelope):
                try:
                    out.append(json.dumps(build(c, as_of_ms=W.NOW, certificate=W.cert("stack_core")), sort_keys=True, default=str))
                except SEB.EnvelopeRefusal as e:
                    out.append(e.code)
        stale = W.cert("stack_core", certified_at_utc="2030-01-01T00:00:00Z")
        out.append(json.dumps(SEB.build_stage2_hl_envelope(W.s2(), as_of_ms=W.NOW, certificate=stale), sort_keys=True))
        return out

    optimized = build_all()
    monkeypatch.setattr(SEB, "_walk", _ref_walk)
    monkeypatch.setattr(SEB, "refuse_testnet_markers", _ref_refuse_testnet_markers)
    monkeypatch.setattr(SEB, "_utc_ms", _ref_utc_ms)
    monkeypatch.setattr(BC, "_sanitize_json", _ref_sanitize_json)
    monkeypatch.setattr(BC, "compute_certificate_fingerprint", _ref_fingerprint)
    original = build_all()
    assert len(optimized) > 17 and optimized == original


# ================================================================================================ 3. Lane B prototypes = current bytes
def _keys() -> List[str]:
    return [LB.KEY_A, "0x" + "22" * 32, "0x" + hashlib.sha256(b"apex-w61-a4").hexdigest()]


def test_hl_fast_sign_prototype_is_byte_identical():
    from apex.live import live_signers as L
    actions = [
        {"type": "order", "orders": [{"a": 4, "b": True, "p": "1670.1", "s": "0.0147", "r": False, "t": {"limit": {"tif": "Ioc"}}}],
         "grouping": "na"},
        {"type": "order", "orders": [{"a": 110003, "b": False, "p": "251.24", "s": "2.567", "r": True,
                                      "t": {"trigger": {"isMarket": True, "triggerPx": "250", "tpsl": "sl"}}, "c": "0x" + "ab" * 16}],
         "grouping": "na"},
        {"type": "cancelByCloid", "cancels": [{"asset": 4, "cloid": "0x" + "cd" * 16}]},
    ]
    for key in _keys():
        signer = L.HyperliquidL1Signer(key)
        fast, _backend = LB.proto_hl_fast_sign(key)
        for action in actions:
            for nonce in (0, 1677777606040, LB.NOW_MS):
                assert fast(action, nonce) == signer(action, nonce)


def test_poly_fast_sign_prototype_is_byte_identical():
    from apex.live import live_signers as L
    for key in _keys():
        signer = L.PolymarketEip712Signer(key)
        fast = LB.proto_poly_fast_sign(key)
        for side, neg in (("BUY", False), ("SELL", True), (1, False)):
            order = {"salt": 987654321, "maker": signer.address, "signer": signer.address, "taker": L.ZERO_ADDRESS,
                     "tokenId": "7" * 30, "makerAmount": "1000000", "takerAmount": "2500000", "expiration": "1800000000",
                     "nonce": "3", "feeRateBps": "15", "side": side, "signatureType": 0}
            assert fast(order, neg) == signer.sign_order(order, neg)
            assert fast(order, neg)["order_hash"] == L.polymarket_order_hash(order, neg)


def test_evm_fast_sign_prototype_is_byte_identical():
    from apex.live import live_signers as L
    usdc = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
    for key in _keys():
        for chain in (1, 42161):
            signer = L.EvmEip1559Signer(key, chain, allow_any_call=True)
            fast = LB.proto_evm_fast_sign(key, chain)
            txs = [
                {"to": usdc, "nonce": 0, "gas": 21_000, "maxFeePerGas": 1, "maxPriorityFeePerGas": 1, "value": 0, "data": "0x"},
                {"to": usdc, "nonce": 7, "gas": 300_000, "maxFeePerGas": 40 * 10 ** 9, "maxPriorityFeePerGas": 2 * 10 ** 9,
                 "value": 10 ** 18 + 1, "data": L.aave_v3_supply(usdc, 5_000_000, signer.address)},
                {"to": usdc, "nonce": 2 ** 40, "gas": 1_000_000, "maxFeePerGas": 10 ** 12, "maxPriorityFeePerGas": 127, "value": 128,
                 "data": "0x" + "ab" * 300,
                 "accessList": [{"address": usdc, "storageKeys": ["0x" + "00" * 31 + "01", "0x" + "ff" * 32]}]},
            ]
            for tx in txs:
                st = signer.sign_transaction(tx)
                assert fast(tx) == (st.raw_tx, st.tx_hash)


def test_dumps_exact_prototype_is_byte_identical():
    from apex.live import deribit_mt5_pred_transports as T
    enc = LB.proto_dumps_exact_fast()
    docs = [None, True, False, 0, -5, 2 ** 80, Decimal("0.0055"), Decimal("1E+2"), Decimal("-0.10"), "", "plain", "quote\"back\\slash",
            "ctl\x01\n\t", "é漢字\U0001F600", ["a", 1, None, [Decimal("2")]], ("t", 1), {"a": {"b": [1, {"c": "d"}]}},
            OrderedDict(z=1, a=2), _Str("sub"), _Color.RED, {"k": _Str("v")}, {1: "int key"}, {"f": 1.5}, 1.5, {"x": object()}]
    for d in docs:
        assert _outcome(enc, d) == _outcome(T.dumps_exact, d), d


def test_has_ctl_prototype_is_identical():
    from apex.live import deribit_mt5_pred_transports as T
    for s in ["", "abc", "a\x00b", "x\x1f", "\x7f", "ok\x80", "tab\t", "new\nline", "é", "A" * 344, "A" * 343 + "\x1b", " ~"]:
        assert LB.proto_has_ctl(s) == T._has_ctl(s), repr(s)


def test_is_link_prototype_is_identical(tmp_path):
    from apex.live import deribit_mt5_pred_transports as T
    f = tmp_path / "f.json"
    f.write_text("{}")
    cases = [f, tmp_path, tmp_path / "missing.json"]
    link = tmp_path / "link.json"
    try:
        os.symlink(f, link)
        cases.append(link)
    except (OSError, NotImplementedError):
        pass                                     # no symlink privilege on this Windows account: the other cases still hold
    for p in cases:
        assert LB.proto_is_link(p) == T._is_link(p), p
