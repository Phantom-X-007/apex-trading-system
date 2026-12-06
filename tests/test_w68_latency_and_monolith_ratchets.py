"""W68 Blueprint PR 5: mechanical ratchets that run on every PR (Fast Gate discovers tests/test_w68_*.py via tests/fast_gate_suites.py).

1. Hot-path ratchet. A subset of apex/latency_bench.py's deterministic offline paths (pure stdlib + requirements.lock: no Rust build,
   no DuckDB, no network; the edge is an in-process fake) is run twice:
     (a) every path's wire digest (SHA-256 of the first send's exact bytes: RFC 6979 ECDSA and HMAC are deterministic) is identical
         across the two runs, so the wire format is stable;
     (b) every stage's transient peak allocation per call (tracemalloc, min of a few single-call samples so a stray background
         thread cannot inflate it) stays under ALLOC_CEILING_KIB;
     (c) wall-clock time is deliberately NOT asserted: microsecond bounds flake on loaded CI runners. Timing lives in
         `python scripts/latency_bench.py`.
2. Monolith ratchet. The five largest files may not grow past MONOLITH_LOC_CEILINGS; new work goes into a submodule. A cap that sits
   far above the file (after an extraction) must be lowered, so the ratchet only ever tightens.
"""
from __future__ import annotations

import re
import socket
import tempfile
import tracemalloc
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import pytest

from apex import latency_bench as LB

ROOT = Path(__file__).resolve().parents[1]
LOOPBACK = ("127.0.0.1", "localhost", "::1")

# ------------------------------------------------------------------------------------------------ 1. hot-path ratchet
# Deterministic paths with zero optional dependencies. Excluded on purpose: rust_kernels (native build changes the route),
# coinbase / polymarket / kalshi (salted signatures), mt5_bridge / pooled_http_tls (files, TLS server), lane_b_prototypes (slow).
RATCHET_PATHS: Tuple[str, ...] = ("envelope", "hl_l1_order", "binance", "okx", "bybit", "deribit", "evm_eip1559_relay",
                                  "solana_jito", "sui_ptb")
DIGEST_CFG = {"n": 3, "warmup": 1, "profile_n": 0, "alloc_n": 0, "slow_n": 2}
ALLOC_WARMUP = 3
ALLOC_SAMPLES = 5

# Peak transient allocation per call, KiB. Baseline measured 2026-12-06 (Python 3.13, Windows; min of 5 single-call samples after
# 3 warm-up calls): ceiling = ceil(max(2.5 x baseline, 4 KiB)). The 2.5x headroom keeps CI from flaking across platforms while still
# catching a real blowup (an accidental copy of a book, a per-call cache rebuild). When a speedup lands and the baseline drops,
# LOWER the matching ceiling here in the same PR (re-measure with the loop in _min_peak_kib) so the ratchet keeps its bite.
ALLOC_CEILING_KIB: Dict[Tuple[str, str], int] = {
    ("envelope", "stage2_hl_uncertified"): 14,              # baseline 5.48
    ("envelope", "stage2_hl_certified"): 16,                # 6.26
    ("envelope", "stage3_cex_certified"): 20,               # 7.70
    ("envelope", "verify_certificate"): 8,                  # 3.19
    ("envelope", "e2e_stage2_plus_stage3"): 25,             # 9.92
    ("hl_l1_order", "round_size_price"): 4,                 # 1.23
    ("hl_l1_order", "order_wire_action"): 4,                # 1.54
    ("hl_l1_order", "action_hash_msgpack_keccak"): 4,       # 1.19
    ("hl_l1_order", "eip712_sign"): 4,                      # 1.22
    ("hl_l1_order", "serialize_body"): 4,                   # 1.36
    ("hl_l1_order", "e2e_submit_direct_edge"): 12,          # 4.41
    ("hl_l1_order", "e2e_submit_pooled_fake_conn"): 13,     # 4.98
    ("binance", "prepare_round"): 4,                        # 1.19
    ("binance", "hmac_sign_query"): 5,                      # 1.64
    ("binance", "e2e_submit"): 12,                          # 4.55
    ("okx", "prepare_round"): 4,                            # 1.27
    ("okx", "hmac_sign_headers"): 12,                       # 1.39 Win / 4.44 Linux CI py3.13 (run 47605070344)
    ("okx", "e2e_submit"): 14,                              # 5.30
    ("bybit", "prepare_round"): 4,                          # 1.19
    ("bybit", "hmac_sign"): 4,                              # 0.35
    ("bybit", "e2e_submit"): 13,                            # 5.10
    ("deribit", "build_params_round"): 4,                   # 1.37
    ("deribit", "rpc_request_dumps_exact"): 6,              # 2.23
    ("deribit", "e2e_send"): 14,                            # 5.24
    ("evm_eip1559_relay", "calldata_aave_supply"): 8,       # 2.97
    ("evm_eip1559_relay", "eip1559_sign"): 12,              # 4.62
    ("evm_eip1559_relay", "bundle_build"): 89,              # 35.39
    ("evm_eip1559_relay", "e2e_sign_build_simulate_gate_send"): 91,  # 36.40
    ("solana_jito", "bundle_build_validate"): 7,            # 2.57
    ("solana_jito", "e2e_build_simulate_gate_send"): 13,    # 5.07
    ("sui_ptb", "ptb_build_validate"): 5,                   # 1.85
    ("sui_ptb", "e2e_build_dryrun_gate_execute"): 13,       # 4.97
}


@pytest.fixture(scope="module")
def loopback_guard():
    """The ratchet paths never open a socket; any non-loopback connect or lookup fails the test (fail closed)."""
    mp = pytest.MonkeyPatch()
    real_create, real_gai = socket.create_connection, socket.getaddrinfo

    def create_connection(address, *a, **k):
        assert address[0] in LOOPBACK, f"bench connected to {address!r}"
        return real_create(address, *a, **k)

    def getaddrinfo(host, *a, **k):
        assert host in LOOPBACK, f"bench resolved {host!r}"
        return real_gai(host, *a, **k)

    mp.setattr(socket, "create_connection", create_connection)
    mp.setattr(socket, "getaddrinfo", getaddrinfo)
    try:
        yield
    finally:
        mp.undo()


@pytest.fixture(scope="module")
def digest_runs(loopback_guard) -> Dict[str, Tuple[Dict[str, Any], Dict[str, Any]]]:
    """Each ratchet path run twice through the bench's own run_path (no profiling, no tracemalloc)."""
    out = {}
    with tempfile.TemporaryDirectory(prefix="apex_w68_ratchet_") as td:
        tmp = Path(td)
        for name in RATCHET_PATHS:
            out[name] = (LB.run_path(name, tmp, dict(DIGEST_CFG), profile=False),
                         LB.run_path(name, tmp, dict(DIGEST_CFG), profile=False))
    return out


def _min_peak_kib(fn) -> Optional[float]:
    for _ in range(ALLOC_WARMUP):
        fn()
    samples = [LB.alloc_peak_kib(fn, 1) for _ in range(ALLOC_SAMPLES)]
    return None if any(s is None for s in samples) else min(samples)


@pytest.fixture(scope="module")
def alloc_baseline(loopback_guard) -> Dict[Tuple[str, str], float]:
    if tracemalloc.is_tracing():
        pytest.skip("tracemalloc is already tracing in this process; peak allocation cannot be measured (could not check)")
    measured: Dict[Tuple[str, str], float] = {}
    with tempfile.TemporaryDirectory(prefix="apex_w68_alloc_") as td:
        tmp = Path(td)
        for name in RATCHET_PATHS:
            bp = LB.PATH_BUILDERS[name](tmp)
            try:
                for st in bp.stages:
                    switch = LB._RustSwitch(st.rust_switch) if st.rust_switch is not None else LB._NoSwitch()
                    with switch:
                        peak = _min_peak_kib(st.fn)
                    if peak is None:
                        pytest.skip("tracemalloc became busy mid-measurement (could not check)")
                    measured[(name, st.name)] = peak
            finally:
                if bp.cleanup is not None:
                    bp.cleanup()
    return measured


def test_ratchet_paths_are_real_deterministic_bench_paths():
    assert set(RATCHET_PATHS) <= set(LB.PATH_NAMES), set(RATCHET_PATHS) - set(LB.PATH_NAMES)
    assert {p for p, _ in ALLOC_CEILING_KIB} == set(RATCHET_PATHS)
    assert "rust_kernels" not in RATCHET_PATHS            # native vs twin route depends on the local build
    assert LB.LIVE_ORDER_CAPABLE is False


def test_wire_digests_identical_across_two_runs(digest_runs):
    problems = []
    for name, (r1, r2) in digest_runs.items():
        for r in (r1, r2):
            if r.get("skipped"):
                problems.append(f"{name}: skipped ({r['skipped']}) - every ratchet path must run on plain requirements.lock")
        if r1.get("skipped") or r2.get("skipped"):
            continue
        if not (r1["deterministic"] and r2["deterministic"]):
            problems.append(f"{name}: bench no longer marks the path deterministic")
        d1, d2 = r1["wire_sha256"], r2["wire_sha256"]
        if not (isinstance(d1, str) and re.fullmatch(r"[0-9a-f]{64}", d1)):
            problems.append(f"{name}: wire_sha256 missing or malformed: {d1!r}")
        elif d1 != d2:
            problems.append(f"{name}: wire bytes changed between two identical runs ({d1[:12]} != {d2[:12]}): a nondeterministic "
                            "field (clock, nonce, dict order, random id) leaked into the signed wire format")
    assert not problems, "\n".join(problems)


def test_peak_alloc_under_ratchet_ceilings(alloc_baseline):
    stale = sorted(k for k in ALLOC_CEILING_KIB if k not in alloc_baseline)
    assert not stale, f"ceilings for stages the bench no longer has (rename or remove them here): {stale}"
    over = []
    for key, peak in sorted(alloc_baseline.items()):
        cap = ALLOC_CEILING_KIB.get(key)
        if cap is not None and peak > cap:
            over.append(f"{key[0]}/{key[1]}: {peak:.2f} KiB > ceiling {cap} KiB")
    assert not over, ("hot-path peak allocation grew past its ratchet ceiling (~2.5x the 2026-12-06 baseline). Find the new "
                      "per-call copy/cache rebuild with `python scripts/latency_bench.py --paths <path>`; raise a ceiling only with "
                      "a measured reason in the PR:\n" + "\n".join(over))


def test_no_wall_clock_bounds_asserted():
    """(c) guard: this ratchet must never pin microsecond timings (flaky on shared CI runners)."""
    src = Path(__file__).read_text(encoding="utf-8")
    pattern = r"\[\s*[\"'](?:p50|p90|p99|max|mean)_us[\"']\s*\]\s*[<>]"
    assert not re.search(pattern, src)


# ------------------------------------------------------------------------------------------------ 2. monolith LOC ratchet
# Ceiling = LOC on 2026-12-06 (origin/feat/agent-desk 2d9ace5a) + 50, rounded up to the next multiple of 50.
MONOLITH_LOC_CEILINGS: Dict[str, int] = {
    "apex/app/data.py": 12750,                              # 12689 lines
    "apex/app/static/v2/intel_workbench.js": 7800,          # 7719
    "apex/app/static/v2/app.js": 7300,                      # 7209
    "scripts/refresh_live_master_app.py": 5900,             # 5816
    "apex/live/mainnet.py": 4550,                           # 4474
}
# A cap more than this far above the file means an extraction landed without lowering the cap.
STALE_CAP_SLACK = 500


def count_lines(path: Path) -> int:
    """Physical lines (LF or CRLF), the same number `wc -l` prints for a file that ends in a newline."""
    return len(path.read_bytes().splitlines())


def ceiling_violation(rel: str, lines: int, cap: int) -> Optional[str]:
    if lines <= cap:
        return None
    return (f"{rel} has {lines} lines, over its monolith ceiling of {cap} (+{lines - cap}). Do not grow the monolith: extract the "
            f"new functionality into a focused submodule (e.g. next to {rel.rsplit('/', 1)[0]}/) and import it from here. After an "
            "extraction, LOWER the matching cap in tests/test_w68_latency_and_monolith_ratchets.py::MONOLITH_LOC_CEILINGS. Raising a "
            "cap needs a reason in the PR.")


def stale_cap(rel: str, lines: int, cap: int, slack: int = STALE_CAP_SLACK) -> Optional[str]:
    if cap - lines <= slack:
        return None
    return (f"{rel} shrank to {lines} lines but its cap is still {cap}: lower MONOLITH_LOC_CEILINGS[{rel!r}] to about "
            f"{-(-(lines + 50) // 50) * 50} (LOC + 50, rounded up to 50) so the ratchet keeps the gain.")


@pytest.mark.parametrize("rel", sorted(MONOLITH_LOC_CEILINGS))
def test_monolith_under_loc_ceiling(rel):
    path = ROOT / rel
    assert path.is_file(), f"{rel} is gone: drop it from MONOLITH_LOC_CEILINGS (or point the cap at its new home)"
    lines = count_lines(path)
    msg = ceiling_violation(rel, lines, MONOLITH_LOC_CEILINGS[rel])
    assert msg is None, msg


@pytest.mark.parametrize("rel", sorted(MONOLITH_LOC_CEILINGS))
def test_monolith_cap_is_not_stale(rel):
    path = ROOT / rel
    if not path.is_file():
        pytest.skip(f"{rel} missing (reported by test_monolith_under_loc_ceiling)")
    msg = stale_cap(rel, count_lines(path), MONOLITH_LOC_CEILINGS[rel])
    assert msg is None, msg


def test_negative_control_oversized_synthetic_file_fails(tmp_path):
    cap = 120
    big = tmp_path / "big_monolith.py"
    big.write_bytes(b"x = 1\r\n" * (cap + 1))          # CRLF counted like LF
    msg = ceiling_violation("apex/app/big_monolith.py", count_lines(big), cap)
    assert msg is not None
    assert "121 lines" in msg and "extract" in msg and "LOWER" in msg and "submodule" in msg

    at_cap = tmp_path / "at_cap.py"
    at_cap.write_text("y = 2\n" * cap, encoding="utf-8")
    assert count_lines(at_cap) == cap
    assert ceiling_violation("apex/app/at_cap.py", count_lines(at_cap), cap) is None


def test_negative_control_stale_cap_is_flagged():
    assert stale_cap("apex/app/data.py", 10_000, 12_750) is not None
    assert "10050" in stale_cap("apex/app/data.py", 10_000, 12_750)
    assert stale_cap("apex/app/data.py", 12_689, 12_750) is None


def test_ceilings_follow_the_documented_rule():
    """Caps are clean multiples of 50 and the table covers exactly the five named monoliths."""
    assert len(MONOLITH_LOC_CEILINGS) == 5
    assert all(cap % 50 == 0 for cap in MONOLITH_LOC_CEILINGS.values())
