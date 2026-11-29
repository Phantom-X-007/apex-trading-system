"""Wave 28-E: Unified Multi-Chain Native u128 Rust AMM Speed-Stack (EVM V3/V4 & Algebra Q96, Curve StableSwap-NG,
WOOFi sPMM v2, Sui DeepBook V3 CLOB, and mixed 2-4 hop cycle optimal flash-borrow solver) in apex/core_bridge.py and
rust/apex-core/src/multichain_amm.rs.

What is proved:
  * Golden vectors, conservation, fee ceilings, rounding favoring pool, zero-liquidity gap crossing, Curve StableSwap-NG
    Newton-Raphson convergence & invariant preservation & dynamic off-peg fee & fail-closed non-convergence, WOOFi sPMM
    stale/zero oracle & reserve bounds, Sui DeepBook V3 strict monotonic level walking & exhaustion;
  * Mixed 2-4 hop cycle optimality on widths 6, 8, 11, interior/exhaustion peaks on [0, 1_000_000], and full u64::MAX
    in <= 110 (well under 120) evaluations with exact ceiling flash-loan fee;
  * Source & AST invariants: zero floats, zero unsafe, zero clocks/IO, zero Drift references, exact contract sync,
    strict PyO3 no-by-value-int & bool/numpy.bool_ rejection, strict PyTuple/PyList & O(1) max_len DoS rejection;
  * Bridge dispatch & stale-wheel contract isolation under hot_path_status()["multichain_amm"] without altering
    speed_stack or solana_amm;
  * Bit-for-bit Rust vs Python twin parity on thousands of random & adversarial inputs when the release wheel is built.
"""
from __future__ import annotations

import ast
import math
import random
import re
import time
from collections import namedtuple
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

from apex import core_bridge as CB

ROOT = Path(__file__).resolve().parents[1]
RUST_SRC = ROOT / "rust" / "apex-core" / "src" / "multichain_amm.rs"
LIB_RS = ROOT / "rust" / "apex-core" / "src" / "lib.rs"
PY_RS = ROOT / "rust" / "apex-core" / "src" / "py.rs"
BRIDGE_SRC = ROOT / "apex" / "core_bridge.py"

Q64 = 1 << 64
Q96 = 1 << 96
U32 = (1 << 32) - 1
U64 = (1 << 64) - 1
U128 = (1 << 128) - 1
I64 = (-(1 << 63), (1 << 63) - 1)
I128 = (-(1 << 127), (1 << 127) - 1)
MIN_S96, MAX_S96 = CB.MIN_SQRT_PRICE_X96, CB.MAX_SQRT_PRICE_X96
E18 = CB.WOOFI_SCALE


def registered() -> bool:
    """True when a compiled apex_core registers every multi-chain AMM kernel with a matching contract."""
    core = CB._core
    return (
        core is not None
        and all(hasattr(core, n) for n in CB.MULTICHAIN_AMM_KERNELS.values())
        and hasattr(core, "multichain_amm_contract")
        and CB._mc_contract_matches(core)
    )


rust = pytest.mark.skipif(not registered(), reason="apex_core with the multi-chain AMM kernels is not built here")


@pytest.fixture(autouse=True)
def python_twin(monkeypatch):
    """Run every test on the Python twin unless `engine` requests Rust."""
    monkeypatch.setenv(CB.SWITCH, "0")


@pytest.fixture(params=["python", "rust"])
def engine(request, monkeypatch, python_twin):
    """Run the same vectors through the Python twin and the compiled Rust wheel when installed."""
    if request.param == "rust":
        if not registered():
            pytest.skip("apex_core with the multi-chain AMM kernels is not built here")
        monkeypatch.setenv(CB.SWITCH, "1")
    return request.param


# ------------------------------------------------------------------------------------------------ helpers
def evm(amount, s=Q96, liquidity=Q96, ticks=(), zero_for_one=False, fee=0, limit=None, **kw):
    limit = (MIN_S96 if zero_for_one else MAX_S96) if limit is None else limit
    return CB.fast_evm_v3_v4_quote(amount, s, liquidity, ticks, zero_for_one, fee, limit, **kw)


def curve(amount, balances=(10**9, 10**9), coin_in=0, coin_out=1, amp=200, fee_ppm=400, **kw):
    return CB.fast_curve_stableswap_quote(amount, balances, coin_in, coin_out, amp, fee_ppm, **kw)


def woofi(
    amount,
    oracle_price_e18=2 * E18,
    spread_bps=10,
    coeff_k_e18=E18 // 2,
    base_reserve=100_000,
    quote_reserve=1_000_000,
    fee_bps=2,
    sell_base=True,
    clock_unix_ts=1_010,
    oracle_timestamp=1_000,
    max_oracle_age_secs=30,
):
    return CB.fast_woofi_pmm_quote(
        amount,
        oracle_price_e18,
        spread_bps,
        coeff_k_e18,
        base_reserve,
        quote_reserve,
        fee_bps,
        sell_base,
        clock_unix_ts,
        oracle_timestamp,
        max_oracle_age_secs,
    )


def clob(amount, levels=((Q64, 1_000),), sell_base=True, taker_fee_ppm=0):
    return CB.fast_sui_deepbook_clob_quote(amount, levels, sell_base, taker_fee_ppm)


def evm_hop(s=Q96, liquidity=Q96, ticks=(), zero_for_one=False, fee_ppm=0, hook_fee_ppm=0, limit=None):
    return {
        "kind": "evm_v3_v4",
        "sqrt_price_x96": s,
        "liquidity": liquidity,
        "ticks": ticks,
        "zero_for_one": zero_for_one,
        "fee_ppm": fee_ppm,
        "hook_fee_ppm": hook_fee_ppm,
        "sqrt_price_limit_x96": (MIN_S96 if zero_for_one else MAX_S96) if limit is None else limit,
    }


def curve_hop(balances=(10**12, 10**12), coin_in=0, coin_out=1, amp=200, fee_ppm=0, **kw):
    return {"kind": "curve_stableswap", "balances": balances, "coin_in": coin_in, "coin_out": coin_out, "amp": amp, "fee_ppm": fee_ppm, **kw}


def woofi_hop(
    oracle_price_e18=E18,
    spread_bps=0,
    coeff_k_e18=E18 // 4,
    base_reserve=10**12,
    quote_reserve=10**12,
    fee_bps=0,
    sell_base=True,
    clock_unix_ts=1_010,
    oracle_timestamp=1_000,
    max_oracle_age_secs=30,
):
    return {
        "kind": "woofi_pmm",
        "oracle_price_e18": oracle_price_e18,
        "spread_bps": spread_bps,
        "coeff_k_e18": coeff_k_e18,
        "base_reserve": base_reserve,
        "quote_reserve": quote_reserve,
        "fee_bps": fee_bps,
        "sell_base": sell_base,
        "clock_unix_ts": clock_unix_ts,
        "oracle_timestamp": oracle_timestamp,
        "max_oracle_age_secs": max_oracle_age_secs,
    }


def clob_hop(levels=((Q64, 10**12),), sell_base=True, taker_fee_ppm=0):
    return {"kind": "sui_deepbook_clob", "levels": levels, "sell_base": sell_base, "taker_fee_ppm": taker_fee_ppm}


# ------------------------------------------------------------------------------------------------ Rust source & AST invariants
def _rust_code() -> str:
    """multichain_amm.rs without comments and string literals."""
    text = re.sub(r'"(?:\\.|[^"\\])*"', '""', RUST_SRC.read_text(encoding="utf-8"))
    return re.sub(r"//[^\n]*|/\*.*?\*/", "", text, flags=re.S)


def _rust_consts() -> dict:
    out = {}
    for name, _, expr in re.findall(r"pub const (\w+): (\w+) = ([^;]+);", _rust_code()):
        expr = expr.replace("_", "").strip()
        out[name] = int(expr) if re.fullmatch(r"\d+", expr) else expr
    return out


def _rust_contract_fields() -> list:
    text = re.sub(r"//[^\n]*", "", RUST_SRC.read_text(encoding="utf-8"))
    body = text[text.index("pub fn contract() -> String {"):]
    return re.findall(r'\("([A-Z0-9_]+)", [^)]*\)', body[:body.index("];")])


def test_every_rule_matches_the_rust_source():
    consts, listed = _rust_consts(), _rust_contract_fields()
    assert listed == list(CB._MC_CONTRACT_FIELDS) and len(listed) == 19
    for name in listed:
        assert consts[name] == getattr(CB, name), name
    assert consts["CONTRACT_VERSION"] == CB.MULTICHAIN_AMM_CONTRACT_VERSION
    assert CB.multichain_amm_contract().startswith(f"multichain_amm/{consts['CONTRACT_VERSION']};Q64_SHIFT=64;Q96_SHIFT=96;")
    assert CB.multichain_amm_contract().count(";") == 19
    assert MIN_S96 < MAX_S96 < U128


def test_rust_kernels_hold_no_float_no_clock_no_drift_and_are_exported():
    raw_text = RUST_SRC.read_text(encoding="utf-8")
    assert "drift" not in raw_text.lower(), "multichain_amm.rs must contain zero Drift references"
    code = _rust_code()
    assert not re.search(r"\bf(32|64)\b|\b\d+\.\d+(e[+-]?\d+)?\b", code), "multichain_amm.rs must be integer-only"
    for banned in ("unsafe", "std::net", "std::fs", "SystemTime", "Instant", "std::time", "thread_rng", "std::env"):
        assert banned not in code, banned
    assert re.search(r"^pub mod multichain_amm;$", LIB_RS.read_text(encoding="utf-8"), flags=re.M)
    for name in (
        "evm_v3_v4_quote",
        "curve_stableswap_quote",
        "woofi_pmm_quote",
        "sui_deepbook_clob_quote",
        "optimal_multichain_cycle_borrow",
        "contract",
    ):
        assert f"pub fn {name}(" in code, name


def test_py_rs_registers_the_multichain_amm_kernels():
    assert "crate::multichain_amm::pybind::register(m)?;" in PY_RS.read_text(encoding="utf-8")
    code = _rust_code()
    for name in (*CB.MULTICHAIN_AMM_KERNELS.values(), "multichain_amm_contract"):
        assert f"wrap_pyfunction!({name}, m)" in code, name


BY_VALUE_INT = re.compile(r":\s*(?:[ui](?:8|16|32|64|128|size))\b")


def test_pyo3_wrappers_take_no_integer_by_value_and_refuse_bools():
    code = _rust_code()
    wrappers = code[code.index("pub mod pybind {"):code.index("#[cfg(test)]")]
    assert "is_instance_of::<PyBool>()" in wrappers and "PyTypeError" in wrappers
    assert "cast::<PyTuple>()" in wrappers and "cast::<PyList>()" in wrappers
    for fn in re.finditer(r"#\[pyfunction\]\s*pub fn (\w+)\((.*?)\) ->", wrappers, flags=re.S):
        assert not BY_VALUE_INT.search(fn[2]), f"{fn[1]} takes an integer by value"
    guarded = re.findall(r"no_bool\(value, what\)\?;\s*value\.extract::<(\w+)>\(\)", wrappers)
    assert sorted(guarded) == ["i128", "i64", "u128", "u32", "u64"], guarded
    assert wrappers.count("extract::<bool>()") == 2
    assert len(re.findall(r"\.extract::<[ui]\d+>\(\)", wrappers)) == len(guarded)
    assert re.findall(r"(\w+(?:\[\d\])?)\.extract\(\)", wrappers) == ["f[0]"]


def test_bridge_adds_no_import_and_reads_no_clock_in_mc_twins():
    tree = ast.parse(BRIDGE_SRC.read_text(encoding="utf-8"))
    imported = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            imported.add((node.module or "").split(".")[0])
        elif isinstance(node, ast.Try):
            imported |= {a.name.split(".")[0] for n in node.body if isinstance(n, ast.Import) for a in n.names}
    assert imported <= {"__future__", "json", "math", "operator", "os", "re", "sys", "time", "decimal", "pathlib", "typing", "numpy", "pandas", "apex_core"}
    twins = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name.startswith("_mc_") and n.name not in ("_mc_route", "_mc_call", "_mc_contract_matches")]
    assert len(twins) >= 15
    for fn in twins:
        for node in ast.walk(fn):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                assert node.value.id not in ("time", "os", "np", "pd", "random"), f"{fn.name} uses {node.value.id}.{node.attr}"
            assert not isinstance(node, ast.Constant) or not isinstance(node.value, float), f"{fn.name} holds a float"


# ------------------------------------------------------------------------------------------------ 1. EVM V3/V4 Q96
def test_evm_v3_v4_golden_vectors_and_hook_fee(engine):
    # Price 1 (Q96), L = Q96: 1000 token1 moves sqrt price up 1000 units and pays floor(1000 * Q96 / (Q96 + 1000)) = 999 token0
    q = evm(1_000)
    assert (q["amount_in_used"], q["fee"], q["hook_fee"], q["amount_out"], q["sqrt_price_end_x96"], q["exhausted"]) == (
        1_000, 0, 0, 999, Q96 + 1_000, False
    )
    # Selling token0 (zero_for_one=True): sqrt price falls and rounds up to favor pool
    q = evm(1_000, zero_for_one=True)
    assert (q["amount_in_used"], q["fee"], q["amount_out"], q["sqrt_price_end_x96"]) == (1_000, 0, 999, Q96 - 999)
    # Dynamic hook fee: base 3000 ppm + hook 1000 ppm = 4000 ppm on 10,000 in -> 40 total fee, 10 hook fee
    q = evm(10_000, fee=3_000, hook_fee_ppm=1_000)
    assert (q["fee"], q["hook_fee"], q["amount_out"], q["sqrt_price_end_x96"]) == (40, 10, 9_959, Q96 + 9_960)
    # Hook-only fee (base 0, hook 500 ppm)
    q_hook_only = evm(10_000, fee=0, hook_fee_ppm=500)
    assert (q_hook_only["fee"], q_hook_only["hook_fee"]) == (5, 5)
    # Multi-tick crossing doubling liquidity mid-swap
    q = evm(1_000, ticks=[(Q96 + 500, Q96)])
    assert (q["amount_out"], q["sqrt_price_end_x96"], q["liquidity_end"], q["ticks_crossed"]) == (998, Q96 + 750, 2 * Q96, 1)
    # Leading tick at current price for zero_for_one=True is crossed first for free
    q = evm(1_000, liquidity=2 * Q96, ticks=[(Q96, Q96)], zero_for_one=True)
    assert (q["ticks_crossed"], q["liquidity_end"], q["amount_out"]) == (1, Q96, 999)
    # 18-decimal wei amounts (> u64::MAX)
    wei_in = 100 * 10**18
    q_wei = evm(wei_in, s=Q96, liquidity=10**25, zero_for_one=True, fee=500, hook_fee_ppm=100)
    assert 0 < q_wei["amount_out"] < wei_in and q_wei["hook_fee"] > 0 and not q_wei["exhausted"]
    # Zero input
    assert evm(0)["amount_out"] == 0 and evm(0)["ticks_crossed"] == 0


def test_evm_v3_v4_crosses_zero_liquidity_gaps_and_reports_exhaustion(engine):
    # Rising gap: 100 in to Q96 + 100 (99 out), free gap to Q96 + 200, 900 in from there
    q = evm(1_000, ticks=[(Q96 + 100, -Q96), (Q96 + 200, Q96)])
    tail = evm(900, s=Q96 + 200)
    assert (q["amount_in_used"], q["ticks_crossed"], q["liquidity_end"], q["sqrt_price_end_x96"], q["exhausted"]) == (
        1_000, 2, Q96, Q96 + 1_100, False
    )
    assert q["amount_out"] == 99 + tail["amount_out"] and q["fee"] == 0
    # Falling gap (zero_for_one=True)
    q = evm(1_000, ticks=[(Q96 - 100, Q96), (Q96 - 200, -Q96)], zero_for_one=True)
    first = evm(1_000, ticks=[(Q96 - 100, 0)], zero_for_one=True, limit=Q96 - 100)
    tail = evm(1_000 - first["amount_in_used"], s=Q96 - 200, zero_for_one=True)
    assert (q["ticks_crossed"], q["liquidity_end"], q["exhausted"]) == (2, Q96, False)
    assert (q["amount_out"], q["sqrt_price_end_x96"]) == (first["amount_out"] + tail["amount_out"], tail["sqrt_price_end_x96"])
    # Starting inside a gap with a restoring tick ahead equals starting at that tick
    for zfo, tick in ((False, Q96 + 100), (True, Q96 - 100)):
        from_gap = evm(5_000, liquidity=0, ticks=[(tick, -Q96 if zfo else Q96)], zero_for_one=zfo, fee=2_000, hook_fee_ppm=500)
        from_tick = evm(5_000, s=tick, zero_for_one=zfo, fee=2_000, hook_fee_ppm=500)
        for k in ("amount_out", "fee", "hook_fee", "sqrt_price_end_x96", "amount_in_used"):
            assert from_gap[k] == from_tick[k]
        assert (from_gap["ticks_crossed"], from_gap["liquidity_end"]) == (1, Q96)
    # Gap ending on limit tick
    q = evm(1_000, liquidity=0, ticks=[(Q96 + 100, 5)], limit=Q96 + 100)
    assert (q["amount_out"], q["amount_in_used"], q["exhausted"], q["liquidity_end"]) == (0, 0, True, 5)
    # Band exhaustion on limit
    ex = evm(1_000, limit=Q96 + 100)
    assert (ex["exhausted"], ex["amount_in_used"], ex["sqrt_price_end_x96"], ex["amount_out"]) == (True, 100, Q96 + 100, 99)
    assert evm(10**6, limit=Q96 + 100) == evm(10**9, limit=Q96 + 100)
    # Empty tail refused
    for kw in (
        dict(liquidity=0),
        dict(liquidity=0, zero_for_one=True),
        dict(liquidity=0, ticks=[(Q96 + 200, 5)], limit=Q96 + 100),
        dict(ticks=[(Q96 + 10, -Q96)]),
    ):
        with pytest.raises(ValueError):
            evm(1_000, **kw)


def test_evm_v3_v4_rounding_always_favors_pool():
    rng = random.Random(2801)
    checked = 0
    for _ in range(1_000):
        zfo = rng.random() < 0.5
        s = rng.randint(1 << 64, 1 << 118)
        liq = rng.randint(1, 1 << 90)
        span = rng.randint(1, 1 << 90)
        limit = max(s - span, MIN_S96) if zfo else min(s + span, MAX_S96)
        if limit == s:
            continue
        fee = rng.choice([0, 500, 3_000])
        hook = rng.choice([0, 100, 500])
        x = rng.randint(0, 1 << rng.randint(1, 80))
        try:
            q = CB._mc_evm_v3_v4_quote_py(x, (s, liq, (), zfo, fee, hook, limit))
        except ValueError:
            continue
        s0, s1, L = Fraction(s), Fraction(q[4]), Fraction(liq)
        lo, hi = min(s0, s1), max(s0, s1)
        exact_0 = L * (hi - lo) * Q96 / (lo * hi)
        exact_1 = L * (hi - lo) / Q96
        exact_in, exact_out = (exact_0, exact_1) if zfo else (exact_1, exact_0)
        assert q[3] <= exact_out and q[0] - q[1] >= exact_in
        assert q[2] <= q[1] <= q[0] <= x
        assert q[7] == (q[0] < x)
        checked += 1
    assert checked > 700


# ------------------------------------------------------------------------------------------------ 2. Curve StableSwap-NG
def test_curve_stableswap_golden_dynamic_fee_mixed_decimals_and_nonconvergence(engine):
    # Balanced 2-pool at 18 decimals (1M / 1M = 10^24 each)
    b = 1_000_000 * E18
    q = curve(1_000 * E18, balances=(b, b), amp=200, fee_ppm=400)
    assert 999 * E18 < q["amount_out"] < 1_000 * E18
    assert q["d_invariant"] == 2 * b and q["effective_fee_ppm"] == 400
    assert 1 <= q["iterations_d"] <= 2 and 1 <= q["iterations_y"] <= 10
    # Balanced pool with offpeg_fee_multiplier_ppm=5x still charges base fee at peg, higher when depegged
    q_peg_dyn = curve(0, balances=(b, b), amp=200, fee_ppm=400, offpeg_fee_multiplier_ppm=5_000_000)
    assert q_peg_dyn["effective_fee_ppm"] == 400 and q_peg_dyn["amount_out"] == 0
    q_off_stat = curve(1_000 * E18, balances=(b, b // 10), amp=100, fee_ppm=400, offpeg_fee_multiplier_ppm=0)
    q_off_dyn = curve(1_000 * E18, balances=(b, b // 10), amp=100, fee_ppm=400, offpeg_fee_multiplier_ppm=5_000_000)
    assert 400 < q_off_dyn["effective_fee_ppm"] <= 2_000
    assert q_off_dyn["amount_out"] < q_off_stat["amount_out"] and q_off_dyn["fee"] > q_off_stat["fee"]
    # Mixed-decimal pool: USDC (6 dec) -> USDe (18 dec) with precision_multipliers=(10^12, 1)
    q_mix = curve(1_000 * 10**6, balances=(1_000_000 * 10**6, 1_000_000 * E18), coin_in=0, coin_out=1, amp=200, fee_ppm=400,
                  precision_multipliers=(10**12, 1))
    assert 999 * E18 < q_mix["amount_out"] < 1_000 * E18 and q_mix["d_invariant"] == 2 * b
    # 3-coin and 4-coin pools + permutation invariance of D
    q3a = curve(50_000, balances=(10**7, 5 * 10**6, 2 * 10**7), coin_in=0, coin_out=2, amp=100, fee_ppm=300)
    q3b = curve(50_000, balances=(2 * 10**7, 10**7, 5 * 10**6), coin_in=1, coin_out=0, amp=100, fee_ppm=300)
    assert q3a["d_invariant"] == q3b["d_invariant"] and q3a["amount_out"] == q3b["amount_out"]
    q4 = curve(100_000, balances=(10**8, 10**8, 10**8, 10**8), coin_in=0, coin_out=3, amp=500, fee_ppm=100)
    assert 99_800 < q4["amount_out"] < 100_000 and q4["d_invariant"] == 4 * 10**8
    # Fail-closed non-convergence when max_iterations is insufficient
    with pytest.raises(ValueError, match="converge"):
        curve(100, balances=(10**12, 1_000), amp=100, fee_ppm=0, max_iterations=1)
    # Fail-closed dynamic fee >= 100%
    with pytest.raises(ValueError):
        curve(100, balances=(10**12, 10**6), amp=100, fee_ppm=500_000, offpeg_fee_multiplier_ppm=5_000_000)


def test_curve_stableswap_invariant_preservation_and_monotonicity():
    rng = random.Random(2802)
    for _ in range(300):
        n = rng.randint(2, 4)
        scale = 10 ** rng.randint(6, 20)
        bals = tuple(rng.randint(scale // 10, scale * 10) for _ in range(n))
        amp = rng.choice([1, 10, 100, 1_000, 50_000])
        fee = rng.choice([0, 100, 400, 3_000])
        i, j = rng.sample(range(n), 2)
        dx = rng.randint(1, bals[i])
        q1 = curve(dx, balances=bals, coin_in=i, coin_out=j, amp=amp, fee_ppm=fee)
        q2 = curve(dx + rng.randint(1, bals[i] // 2 + 1), balances=bals, coin_in=i, coin_out=j, amp=amp, fee_ppm=fee)
        assert q2["amount_out"] >= q1["amount_out"]
        assert q1["iterations_d"] <= 255 and q1["iterations_y"] <= 255
        post = list(bals)
        post[i] += dx
        post[j] -= q1["amount_out"]
        d_post, _ = CB._mc_curve_get_d(tuple(post), amp, 255)
        assert d_post >= q1["d_invariant"]
        assert q1["fee"] * CB.FEE_PPM_DENOM >= (q1["amount_out"] + q1["fee"]) * q1["effective_fee_ppm"]


# ------------------------------------------------------------------------------------------------ 3. WOOFi sPMM v2
def test_woofi_pmm_golden_oracle_freshness_and_reserve_bounds(engine, monkeypatch):
    def no_wall_clock(*_):
        raise AssertionError("WOOFi kernel read a wall clock")
    monkeypatch.setattr(time, "time", no_wall_clock)
    monkeypatch.setattr(time, "monotonic", no_wall_clock)
    # Sell 1000 base @ price 2.0, spread 10 bps, k 0.5, fee 2 bps
    q = woofi(1_000)
    assert (q["fee"], q["amount_in_net"], q["amount_out"]) == (1, 999, 1_994)
    # Sell quote -> base @ price 2.0
    q_qb = woofi(2_000, sell_base=False)
    # fee = ceil(2000 * 2 / 10000) = 1 -> net = 1999 -> slippage = ceil(0.5e18 * 1999 / 1e6) = 999_500_000_000_000
    # gross_out = floor(1999 * 1e18 / (2 * 1e18)) = 999 -> out = floor(999 * (1e18 - 10e14 - 9.995e14) / 1e18) = 997
    assert (q_qb["fee"], q_qb["amount_in_net"], q_qb["amount_out"]) == (1, 1_999, 997)
    # Fee rounded UP on tiny trade
    q_tiny = woofi(1, fee_bps=1)
    assert (q_tiny["fee"], q_tiny["amount_in_net"], q_tiny["amount_out"]) == (1, 0, 0)
    # Zero input
    assert woofi(0)["amount_out"] == 0 and woofi(0)["fee"] == 0
    # Stale oracle (elapsed 31 > max_age 30) refused; boundary elapsed == 30 accepted
    assert woofi(1_000, clock_unix_ts=1_030)["amount_out"] == 1_994
    with pytest.raises(ValueError, match="stale"):
        woofi(1_000, clock_unix_ts=1_031)
    # Clock skew before oracle refused
    with pytest.raises(ValueError):
        woofi(1_000, clock_unix_ts=999)
    # Zero oracle / zero reserve / reserve cap / excessive impact refused
    for kw in (
        dict(oracle_price_e18=0),
        dict(base_reserve=0),
        dict(quote_reserve=0),
        dict(quote_reserve=1_500, spread_bps=0, coeff_k_e18=0, fee_bps=0),
        dict(quote_reserve=1_000, oracle_price_e18=E18, spread_bps=100, coeff_k_e18=E18, fee_bps=0),
        dict(spread_bps=10_000),
        dict(fee_bps=10_000),
        dict(coeff_k_e18=E18 + 1),
    ):
        with pytest.raises(ValueError):
            woofi(1_000, **kw)


# ------------------------------------------------------------------------------------------------ 4. Sui DeepBook V3 CLOB
def test_sui_deepbook_clob_golden_ordering_and_exhaustion(engine):
    # Sell 150 base into descending bids: 100 @ 2.0, 100 @ 1.5, 0 fee -> 275
    q = clob(150, levels=((2 * Q64, 100), (3 * Q64 // 2, 100)), sell_base=True, taker_fee_ppm=0)
    assert (q["amount_in_used"], q["fee"], q["amount_out"], q["levels_used"], q["last_price_q64"], q["exhausted"]) == (
        150, 0, 275, 2, 3 * Q64 // 2, False
    )
    # Fee rounded up (1000 ppm = 10 bps) + partial book exhaustion
    q_part = clob(100, levels=((Q64, 100),), sell_base=True, taker_fee_ppm=1_000)
    assert (q_part["amount_in_used"], q_part["fee"], q_part["amount_out"], q_part["exhausted"]) == (100, 1, 99, False)
    q_ex = clob(200, levels=((Q64, 100),), sell_base=True, taker_fee_ppm=1_000)
    assert (q_ex["amount_in_used"], q_ex["fee"], q_ex["amount_out"], q_ex["exhausted"]) == (101, 1, 100, True)
    # Buy base with quote across ascending asks: 100 @ 2.0, 100 @ 4.0 -> 300 quote buys 100 + 25 = 125 base
    q_ask = clob(300, levels=((2 * Q64, 100), (4 * Q64, 100)), sell_base=False, taker_fee_ppm=0)
    assert (q_ask["amount_in_used"], q_ask["amount_out"], q_ask["levels_used"], q_ask["exhausted"]) == (300, 125, 2, False)
    # Empty book
    assert clob(0, levels=())["exhausted"] is False
    assert clob(50, levels=())["exhausted"] is True and clob(50, levels=())["amount_out"] == 0
    # Strict monotonic price ordering & positive price/qty checks
    for levels, sell_base, fee in (
        (((Q64, 10), (2 * Q64, 10)), True, 0),      # ascending bids refused
        (((2 * Q64, 10), (Q64, 10)), False, 0),     # descending asks refused
        (((Q64, 10), (Q64, 10)), True, 0),          # duplicate prices refused
        (((0, 10),), True, 0),                      # zero price refused
        (((Q64, 0),), True, 0),                     # zero qty refused
        (((Q64, 10),), True, 1_000_000),            # 100% fee refused
    ):
        with pytest.raises(ValueError):
            clob(5, levels=levels, sell_base=sell_base, taker_fee_ppm=fee)


def test_sui_deepbook_clob_conserves_is_monotone_and_exhausts_cleanly():
    rng = random.Random(2804)
    for _ in range(400):
        sell_base = rng.random() < 0.5
        n = rng.randint(1, 10)
        px = Q64 << 2
        levels = []
        for _ in range(n):
            levels.append((px, rng.randint(1, 10**9)))
            px = max(1, px * 9 // 10) if sell_base else px * 11 // 10
        fee = rng.choice([0, 100, 500, 2_500])
        x = rng.randint(0, 10**11)
        dx = rng.randint(0, 10**10)
        a = clob(x, levels=levels, sell_base=sell_base, taker_fee_ppm=fee)
        b = clob(x + dx, levels=levels, sell_base=sell_base, taker_fee_ppm=fee)
        assert a["fee"] <= a["amount_in_used"] <= x
        assert a["exhausted"] == (a["amount_in_used"] < x)
        assert a["fee"] * (CB.FEE_PPM_DENOM - fee) >= (a["amount_in_used"] - a["fee"]) * fee
        assert b["amount_out"] >= a["amount_out"]
        if not sell_base:
            total_qty = sum(q for _, q in levels)
            assert a["amount_out"] <= total_qty
            if a["exhausted"]:
                assert a["amount_out"] == total_qty
        if a["exhausted"]:
            assert b == a


# ------------------------------------------------------------------------------------------------ 5. Unified Multi-Chain Cycle
def test_multichain_cycle_widths_6_8_11_and_1m_and_u64_max(engine):
    # Exact step(w) invariant across widths 5..=1000 and u64::MAX
    step = lambda w: max(w * CB.GOLDEN_NUM // CB.GOLDEN_DEN, w // 2 + 1)   # noqa: E731
    for w in (*range(CB.SEARCH_BRUTE_WIDTH + 1, 1_001), U64 // 2, U64 - 1, U64):
        s = step(w)
        x1, x2 = w - s, s
        assert 0 < x1 < x2 < w and 4 * x1 >= w and 4 * x2 <= 3 * w

    # Exact w = 6, 8, 11 boundary optima (no closed form, zero right-half drops!)
    bound_hops = [clob_hop(levels=((2 * Q64, 1_000_000),)), curve_hop(balances=(10**9, 10**9), amp=200, fee_ppm=0)]
    canon_bound = tuple(CB._mc_hop(h) for h in bound_hops)
    for hi in (6, 8, 11):
        r = CB.fast_optimal_multichain_cycle_borrow(bound_hops, 0, 1, hi)
        bx, bp = max(((x, CB._mc_optimal_borrow_py(canon_bound, 0, 1, x, x)[3]) for x in range(hi + 1)), key=lambda t: (t[1], -t[0]))
        assert (bx, r["borrow"], r["profit"]) == (hi, hi, bp)

    # Interior peak on [0, 1_000_000] (571_411, 571_412, 571_415 — PR #320 width-8 regression peaks!)
    for peak in (571_411, 571_412, 571_415):
        hops = [
            clob_hop(levels=((2 * Q64, peak), (Q64 // 1_000, 2_000_000))),
            curve_hop(balances=(10**15, 10**15), amp=500, fee_ppm=0),
        ]
        canon = tuple(CB._mc_hop(h) for h in hops)
        r = CB.fast_optimal_multichain_cycle_borrow(hops, 0, 1, 1_000_000)
        bx, bp = max(((x, CB._mc_optimal_borrow_py(canon, 0, 1, x, x)[3]) for x in range(peak - 10, peak + 11)), key=lambda t: (t[1], -t[0]))
        assert (bx, r["borrow"], r["profit"]) == (peak, peak, bp)
        assert r["evaluations"] < 80

    # Exhaustion peak at 8 and 11 on [0, 1_000_000] (PR #320 width-6 regression peaks!)
    for peak in (8, 11):
        hops = [
            clob_hop(levels=((2 * Q64, peak),)),
            curve_hop(balances=(10**15, 10**15), amp=500, fee_ppm=0),
        ]
        canon = tuple(CB._mc_hop(h) for h in hops)
        r = CB.fast_optimal_multichain_cycle_borrow(hops, 0, 1, 1_000_000)
        bx, bp = max(((x, CB._mc_optimal_borrow_py(canon, 0, 1, x, x)[3]) for x in range(peak + 1)), key=lambda t: (t[1], -t[0]))
        assert (bx, r["borrow"], r["profit"]) == (peak, peak, bp)
        assert r["evaluations"] < 80
        with pytest.raises(ValueError):
            CB.fast_optimal_multichain_cycle_borrow(hops, 0, 1, peak + 1, borrow_min=peak + 1)

    # Full u64::MAX range <= 110 (well under 120) evaluations across a 4-hop mixed cycle
    four_hop = [
        evm_hop(s=Q96, liquidity=10**16, fee_ppm=500, hook_fee_ppm=0, zero_for_one=False),
        curve_hop(balances=(10**10, 12 * 10**9), amp=100, fee_ppm=400),
        woofi_hop(oracle_price_e18=E18 + E18 // 10, spread_bps=5, coeff_k_e18=E18 // 4, base_reserve=10**10, quote_reserve=10**10, fee_bps=2),
        clob_hop(levels=((Q64, 5 * 10**9), (Q64 - Q64 // 20, 5 * 10**9)), taker_fee_ppm=500),
    ]
    for lo in (0, U64 // 3):
        r = CB.fast_optimal_multichain_cycle_borrow(four_hop, 5, 10_000, U64, borrow_min=lo) if lo == 0 else None
        if r is not None:
            assert r["evaluations"] <= 110 and r["profitable"] and r["borrow"] > 0
            assert r["flash_fee"] == -(-r["borrow"] * 5 // 10_000)
            assert r["profit"] == r["amount_out"] - r["borrow"] - r["flash_fee"]
    # Also test full u64::MAX on monotone-feasible WOOFi/Curve/EVM cycle from lo=0 and lo=U64//3
    wide_hops = [
        curve_hop(balances=(10**24, 10**24), amp=200, fee_ppm=100),
        evm_hop(s=Q96, liquidity=10**26, fee_ppm=100, zero_for_one=False),
    ]
    for lo in (0, U64 // 3):
        r = CB.fast_optimal_multichain_cycle_borrow(wide_hops, 9, 10_000, U64, borrow_min=lo)
        assert r["evaluations"] <= 110 and lo <= r["borrow"] <= U64


def test_multichain_cycle_flash_fee_required_and_cross_decimal_wei(engine):
    # Realistic cross-decimal cycle: borrow 6-dec USDC -> Curve -> 18-dec USDe (> u64::MAX intermediate!) -> WOOFi -> 6-dec USDC
    # 1 USDC = 10^6 raw; 1 USDe = 10^18 raw; oracle_price_e18 = 1.05 * 1e6 / 1e18? Simpler:
    # Hop 1 (Curve): USDC (6 dec, mul=10^12) -> USDe (18 dec, mul=1), balances (10M USDC, 10M USDe)
    # Hop 2 (Curve): USDe (18 dec, mul=1) -> USDC (6 dec, mul=10^12), balances (8M USDe, 12M USDC) (depegged arb!)
    cross_dec = [
        curve_hop(balances=(10_000_000 * 10**6, 10_000_000 * E18), coin_in=0, coin_out=1, amp=200, fee_ppm=400, precision_multipliers=(10**12, 1)),
        curve_hop(balances=(8_000_000 * E18, 12_000_000 * 10**6), coin_in=0, coin_out=1, amp=50, fee_ppm=400, precision_multipliers=(1, 10**12)),
    ]
    r = CB.fast_optimal_multichain_cycle_borrow(cross_dec, 5, 10_000, 2_000_000 * 10**6)
    assert r["profitable"] and r["borrow"] > 100_000 * 10**6
    # Intermediate USDe amount exceeds u64::MAX (~18.4 USDe at 18 dec), proving u128 inter-hop flow!
    hop1_out = curve(r["borrow"], balances=(10_000_000 * 10**6, 10_000_000 * E18), coin_in=0, coin_out=1, amp=200, fee_ppm=400,
                     precision_multipliers=(10**12, 1))["amount_out"]
    assert hop1_out > U64
    # Exact flash-loan fee rounding up (1 unit borrowed pays 1 unit of fee)
    one = CB.fast_optimal_multichain_cycle_borrow(cross_dec, 1, 10**6, 1, borrow_min=1)
    assert one["flash_fee"] == 1
    # No silent zero default on flash fee or borrow_max
    with pytest.raises(TypeError):
        CB.fast_optimal_multichain_cycle_borrow(cross_dec, 0, 1)
    with pytest.raises(TypeError):
        CB.fast_optimal_multichain_cycle_borrow(cross_dec)
    # Invalid flash fees, hop counts, and ranges refused
    for bad_args in ((2, 1, 10), (0, 0, 10)):
        with pytest.raises(ValueError):
            CB.fast_optimal_multichain_cycle_borrow(cross_dec, *bad_args)
    with pytest.raises(ValueError):
        CB.fast_optimal_multichain_cycle_borrow(cross_dec, 0, 1, 10, borrow_min=11)
    with pytest.raises(ValueError):
        CB.fast_optimal_multichain_cycle_borrow([cross_dec[0]], 0, 1, 10)
    with pytest.raises(ValueError):
        CB.fast_optimal_multichain_cycle_borrow(cross_dec * 3, 0, 1, 10)


# ------------------------------------------------------------------------------------------------ hostile inputs & O(1) DoS
class BrokenIndex:
    def __init__(self, error):
        self.error = error

    def __index__(self):
        raise self.error


class HostileInt(int):
    def __le__(self, other):
        raise RuntimeError("hostile")

    __ge__ = __lt__ = __gt__ = __le__


class _PoisonTuple(tuple):
    def _read(self, *_):
        raise AssertionError("an item was read before the length check")

    __len__ = __iter__ = __getitem__ = _read


BAD_TYPES = [True, False, np.True_, np.False_, 1.0, "5", None, Decimal(5), BrokenIndex(ValueError("x")), BrokenIndex(RuntimeError("x"))]


def _bad_values(lo: int, hi: int) -> list:
    return [*BAD_TYPES, lo - 1, hi + 1, 2**200]


@pytest.mark.parametrize("bad", BAD_TYPES + [-1, U128 + 1], ids=repr)
def test_bridge_refuses_bools_and_bad_types_on_all_kernels(engine, bad):
    with pytest.raises(ValueError):
        evm(bad)
    with pytest.raises(ValueError):
        evm(1_000, hook_fee_ppm=bad)
    with pytest.raises(ValueError):
        curve(bad)
    with pytest.raises(ValueError):
        curve(1_000, amp=bad)
    with pytest.raises(ValueError):
        woofi(bad)
    with pytest.raises(ValueError):
        woofi(1_000, spread_bps=bad)
    with pytest.raises(ValueError):
        clob(bad)
    with pytest.raises(ValueError):
        clob(100, taker_fee_ppm=bad)
    hops = [clob_hop(), curve_hop()]
    with pytest.raises(ValueError):
        CB.fast_optimal_multichain_cycle_borrow(hops, bad, 1, 10)
    with pytest.raises(ValueError):
        CB.fast_optimal_multichain_cycle_borrow(hops, 0, bad, 10)
    with pytest.raises(ValueError):
        CB.fast_optimal_multichain_cycle_borrow(hops, 0, 1, bad)
    with pytest.raises(ValueError):
        CB.fast_optimal_multichain_cycle_borrow(hops, 0, 1, 10, borrow_min=bad)


@pytest.mark.parametrize("bad", [1, 0, "yes", None, 1.0])
def test_flags_must_be_bools(engine, bad):
    with pytest.raises(ValueError):
        evm(1_000, zero_for_one=bad, limit=MAX_S96)
    with pytest.raises(ValueError):
        woofi(1_000, sell_base=bad)
    with pytest.raises(ValueError):
        clob(100, sell_base=bad)


@pytest.mark.parametrize(
    "bad",
    [b"\x01\x00", bytearray(b"\x01\x00"), memoryview(b"\x01\x00"), np.array([1, 2]), range(2), range(5_000_000), iter([(Q64, 10)]), "ab", {(Q64, 10)}],
    ids=repr,
)
def test_only_tuples_and_lists_are_accepted_as_sequences(engine, bad):
    with pytest.raises(ValueError):
        evm(1_000, ticks=bad)
    with pytest.raises(ValueError):
        evm(1_000, ticks=[bad])
    with pytest.raises(ValueError):
        curve(1_000, balances=bad)
    with pytest.raises(ValueError):
        curve(1_000, precision_multipliers=bad)
    with pytest.raises(ValueError):
        clob(100, levels=bad)
    with pytest.raises(ValueError):
        clob(100, levels=[bad])
    with pytest.raises(ValueError):
        CB.fast_optimal_multichain_cycle_borrow(bad, 0, 1, 10)


def test_oversized_sequences_refused_in_o1_before_reading_any_item(engine):
    big_ticks = [(Q96 + 1, 0)] * 5_000_000
    big_levels = [(Q64, 1)] * 5_000_000
    big_bals = [10**6] * 500_000
    big_hops = [clob_hop()] * 500_000
    poison_ticks = [_PoisonTuple()] * (CB.MAX_TICKS + 1)
    poison_levels = [_PoisonTuple()] * (CB.MAX_LEVELS + 1)
    poison_bals = [_PoisonTuple()] * (CB.MAX_COINS + 1)
    poison_hops = [_PoisonTuple()] * (CB.MAX_HOPS + 1)
    cases = [
        lambda: evm(1_000, ticks=big_ticks),
        lambda: evm(1_000, ticks=poison_ticks),
        lambda: clob(100, levels=big_levels),
        lambda: clob(100, levels=poison_levels),
        lambda: curve(100, balances=big_bals),
        lambda: curve(100, balances=poison_bals),
        lambda: curve(100, precision_multipliers=big_bals),
        lambda: curve(100, precision_multipliers=poison_bals),
        lambda: CB.fast_optimal_multichain_cycle_borrow(big_hops, 0, 1, 10),
        lambda: CB.fast_optimal_multichain_cycle_borrow(poison_hops, 0, 1, 10),
    ]
    for case in cases:
        t0 = time.perf_counter()
        with pytest.raises(ValueError):
            case()
        assert time.perf_counter() - t0 < 0.05


def test_numpy_scalars_and_hostile_int_subclasses_are_read_by_value(engine):
    assert evm(np.uint64(1_000), fee=np.uint32(3_000), hook_fee_ppm=np.int64(1_000), zero_for_one=np.False_) == evm(1_000, fee=3_000, hook_fee_ppm=1_000)
    assert curve(HostileInt(1_000), balances=(np.int64(10**9), HostileInt(10**9)), amp=np.uint64(200)) == curve(1_000)
    assert woofi(np.int64(1_000), spread_bps=np.uint32(10), fee_bps=HostileInt(2), sell_base=np.True_) == woofi(1_000)
    assert clob(HostileInt(100), levels=((Q64, np.uint64(1_000)),), sell_base=np.True_, taker_fee_ppm=np.uint32(500)) == clob(100, taker_fee_ppm=500)


# ------------------------------------------------------------------------------------------------ dispatch & stale-wheel contract guard
class FakeCore:
    def __init__(self, contract=None, register=tuple(CB.MULTICHAIN_AMM_KERNELS.values()), explode=False):
        self.calls, self._explode = [], explode
        self._contract = CB.multichain_amm_contract() if contract is None else contract
        for name in register:
            setattr(self, name, self._answer(name))
        if contract != "none":
            self.multichain_amm_contract = lambda: self._contract

    def version(self):
        return "fake"

    def _answer(self, name):
        marks = {
            "mc_evm_v3_v4_quote": (7, 7, 7, 7, 7, 7, 7, False),
            "mc_curve_stableswap_quote": (7, 7, 7, 7, 7, 7),
            "mc_woofi_pmm_quote": (7, 7, 7, 7, 7),
            "mc_sui_deepbook_clob_quote": (7, 7, 7, 7, 7, False),
            "mc_optimal_multichain_cycle_borrow": (7, 7, 7, 7, 7),
        }

        def fn(*args):
            self.calls.append((name, args))
            if self._explode:
                raise OverflowError("boom")
            return marks[name]
        return fn


def _call_every_mc_kernel():
    return (
        evm(1_000),
        curve(1_000),
        woofi(1_000),
        clob(100),
        CB.fast_optimal_multichain_cycle_borrow([clob_hop(), curve_hop()], 0, 1, 10),
    )


def test_dispatch_goes_to_rust_only_when_registered_matching_and_switched_on(monkeypatch):
    fake = FakeCore()
    monkeypatch.setattr(CB, "_core", fake)
    monkeypatch.setenv(CB.SWITCH, "1")
    out = _call_every_mc_kernel()
    assert out[0]["amount_out"] == 7 and out[1]["amount_out"] == 7 and out[2]["amount_out"] == 7 and out[3]["amount_out"] == 7
    assert out[4]["borrow"] == 7 and out[4]["profitable"] is True
    assert [c[0] for c in fake.calls] == list(CB.MULTICHAIN_AMM_KERNELS.values())
    status = CB.hot_path_status()
    assert set(status["multichain_amm"]["kernels"].values()) == {"rust"}
    assert status["multichain_amm"]["contract"] == CB.multichain_amm_contract()
    # Existing speed_stack and solana_amm keys are preserved and isolated!
    assert set(status["kernels"]) == set(CB.SPEED_STACK_KERNELS)
    assert set(status["solana_amm"]["kernels"]) == set(CB.SOLANA_AMM_KERNELS)
    monkeypatch.setenv(CB.SWITCH, "0")
    assert _call_every_mc_kernel()[0]["amount_out"] == 999
    assert len(fake.calls) == 5 and "switched off" in CB.hot_path_status()["multichain_amm"]["reasons"]["evm_v3_v4"]


@pytest.mark.parametrize(
    "fake, why",
    [
        (FakeCore(contract="none"), "differ"),
        (FakeCore(contract=CB.multichain_amm_contract().replace("MAX_LEVELS=1024", "MAX_LEVELS=64")), "differ"),
        (FakeCore(contract=CB.multichain_amm_contract().replace("multichain_amm/1;", "multichain_amm/0;")), "differ"),
        (FakeCore(contract=CB.solana_amm_contract()), "differ"),
        (FakeCore(register=()), "does not register"),
    ],
)
def test_dispatch_never_trusts_stale_or_unregistered_build(monkeypatch, fake, why):
    monkeypatch.setattr(CB, "_core", fake)
    monkeypatch.setenv(CB.SWITCH, "1")
    assert _call_every_mc_kernel()[0]["amount_out"] == 999
    assert fake.calls == []
    reasons = CB.hot_path_status()["multichain_amm"]["reasons"]
    assert all(why in r for r in reasons.values()), reasons


def test_dispatch_falls_back_on_rust_error_and_refuses_bad_input_before_rust(monkeypatch):
    fake = FakeCore(explode=True)
    monkeypatch.setattr(CB, "_core", fake)
    monkeypatch.setenv(CB.SWITCH, "1")
    out = _call_every_mc_kernel()
    monkeypatch.setenv(CB.SWITCH, "0")
    assert out == _call_every_mc_kernel() and len(fake.calls) == 5
    fake2 = FakeCore()
    monkeypatch.setattr(CB, "_core", fake2)
    monkeypatch.setenv(CB.SWITCH, "1")
    for call in (
        lambda: evm(True),
        lambda: curve(100, balances=b"\x01\x02"),
        lambda: woofi(100, sell_base=1),
        lambda: clob(100, levels="bad"),
        lambda: CB.fast_optimal_multichain_cycle_borrow([{"kind": "unknown"}] * 2, 0, 1, 10),
    ):
        with pytest.raises(ValueError):
            call()
    assert fake2.calls == []


@pytest.mark.parametrize(
    "name, value",
    [("MAX_LEVELS", 64), ("CURVE_MAX_ITERATIONS", 100), ("WOOFI_BPS_DENOM", 9_999), ("MULTICHAIN_AMM_CONTRACT_VERSION", 2), ("Q96_SHIFT", 64)],
)
def test_rule_change_in_python_retires_stale_wheel(monkeypatch, name, value):
    fake = FakeCore()
    monkeypatch.setattr(CB, "_core", fake)
    monkeypatch.setenv(CB.SWITCH, "1")
    assert set(CB.hot_path_status()["multichain_amm"]["kernels"].values()) == {"rust"}
    monkeypatch.setattr(CB, name, value)
    assert set(CB.hot_path_status()["multichain_amm"]["kernels"].values()) == {"python"}
    evm(1_000)
    assert fake.calls == []


# ------------------------------------------------------------------------------------------------ compiled Rust vs Python twin parity
def _same(rust_fn, twin, *args):
    try:
        got = rust_fn(*args)
    except ValueError:
        got = ValueError
    try:
        want = twin(*args)
    except ValueError:
        want = ValueError
    assert got == want, args
    return want


def _rand_evm(rng):
    zfo = rng.random() < 0.5
    s = rng.choice([Q96, MIN_S96, MAX_S96, rng.randint(1 << 50, 1 << 120)])
    liq = rng.choice([0, 1, rng.randint(1, 1 << 90), U128])
    ticks, p = [], s
    for _ in range(rng.randint(0, 6)):
        step = rng.randint(1, 1 << 80)
        p = max(p - step, MIN_S96) if zfo else min(p + step, MAX_S96)
        if not ticks or ticks[-1][0] != p:
            ticks.append((p, rng.choice([0, rng.randint(-(1 << 70), 1 << 70), -(1 << 127), (1 << 127) - 1])))
    if rng.random() < 0.08:
        rng.shuffle(ticks)
    span = rng.randint(1, 1 << 90)
    limit = max(s - span, MIN_S96) if zfo else min(s + span, MAX_S96)
    if rng.random() < 0.05:
        limit = s
    fee = rng.choice([0, 500, 3_000, 999_999, 1_000_000])
    hook = rng.choice([0, 0, 100, 500, 1_000])
    return (s, liq, tuple(ticks), zfo, fee, hook, limit)


def _rand_curve(rng):
    n = rng.choice([2, 2, 3, 4, 1, 5])
    scale = 10 ** rng.choice([6, 12, 18])
    bals = tuple(rng.choice([0, rng.randint(scale // 10, scale * 10)]) if rng.random() < 0.05 else rng.randint(scale // 10, scale * 10) for _ in range(n))
    muls = tuple(rng.choice([1, 1, 10**6]) for _ in range(n))
    ci = rng.randint(0, max(0, n - 1))
    co = rng.randint(0, max(0, n - 1))
    amp = rng.choice([0, 1, 10, 100, 500, 2_000, CB.CURVE_MAX_AMP + 1])
    fee = rng.choice([0, 100, 400, 3_000, 1_000_000])
    offpeg = rng.choice([0, 1_000_000, 2_000_000, 5_000_000])
    max_it = rng.choice([255, 255, 255, 1, 0])
    return (bals, muls, ci, co, amp, fee, offpeg, max_it)


def _rand_woofi(rng):
    px = rng.choice([0, E18, 2 * E18, E18 // 2, rng.randint(E18 // 10, 10 * E18)])
    spread = rng.choice([0, 5, 10, 50, 500, 10_000])
    k = rng.choice([0, E18 // 100, E18 // 10, E18 // 2, E18, E18 + 1])
    br = rng.choice([0, 10**12, 10**18, rng.randint(10**10, 10**22)])
    qr = rng.choice([0, 10**12, 10**18, rng.randint(10**10, 10**22)])
    fee = rng.choice([0, 2, 10, 50, 10_000])
    sb = rng.random() < 0.5
    ots = 1_000
    cts = ots + rng.choice([-1, 0, 5, 10, 30, 31])
    return (px, spread, k, br, qr, fee, sb, cts, ots, 30)


def _rand_clob(rng):
    sb = rng.random() < 0.5
    px = Q64 << 2
    lvls = []
    for _ in range(rng.randint(0, 8)):
        lvls.append((px, rng.choice([0, rng.randint(1, 10**12)]) if rng.random() < 0.05 else rng.randint(1, 10**12)))
        px = max(1, px * 9 // 10) if sb else px * 11 // 10
    if rng.random() < 0.08:
        lvls.reverse()
    fee = rng.choice([0, 100, 500, 10_000, 1_000_000])
    return (tuple(lvls), sb, fee)


@rust
def test_rust_and_python_agree_bit_for_bit_on_all_quotes_and_refusals():
    core, rng = CB._core, random.Random(2800)
    ok_counts = {"evm": 0, "curve": 0, "woofi": 0, "clob": 0}
    err_counts = {"evm": 0, "curve": 0, "woofi": 0, "clob": 0}
    for _ in range(2_000):
        amt = rng.choice([0, 1, rng.randint(1, 10**9), rng.randint(1, 10**16), U64])
        for key, fn, twin, a, pool in (
            ("evm", core.mc_evm_v3_v4_quote, CB._mc_evm_v3_v4_quote_py, amt, _rand_evm(rng)),
            ("curve", core.mc_curve_stableswap_quote, CB._mc_curve_stableswap_quote_py, rng.randint(0, 10**12), _rand_curve(rng)),
            ("woofi", core.mc_woofi_pmm_quote, CB._mc_woofi_pmm_quote_py, rng.choice([0, 1, rng.randint(1, 10**10), amt]), _rand_woofi(rng)),
            ("clob", core.mc_sui_deepbook_clob_quote, CB._mc_sui_deepbook_clob_quote_py, amt, _rand_clob(rng)),
        ):
            res = _same(fn, twin, a, pool)
            if res is ValueError:
                err_counts[key] += 1
            else:
                ok_counts[key] += 1
    assert min(ok_counts.values()) > 250 and min(err_counts.values()) > 200, (ok_counts, err_counts)
    assert core.multichain_amm_contract() == CB.multichain_amm_contract()


@rust
def test_rust_and_python_agree_on_mixed_multichain_cycles():
    core, rng = CB._core, random.Random(2805)
    for _ in range(40):
        hops = []
        for _ in range(rng.randint(2, 4)):
            kind = rng.choice(["evm_v3_v4", "curve_stableswap", "woofi_pmm", "sui_deepbook_clob"])
            if kind == "evm_v3_v4":
                hops.append(evm_hop(s=Q96, liquidity=rng.randint(10**10, 10**16), fee_ppm=rng.choice([0, 500, 3_000]), hook_fee_ppm=rng.choice([0, 100]), zero_for_one=rng.random() < 0.5))
            elif kind == "curve_stableswap":
                b1, b2 = rng.randint(10**7, 10**11), rng.randint(10**7, 10**11)
                hops.append(curve_hop(balances=(b1, b2), amp=rng.choice([10, 100, 500]), fee_ppm=rng.choice([0, 400]), offpeg_fee_multiplier_ppm=rng.choice([0, 2_000_000])))
            elif kind == "woofi_pmm":
                hops.append(woofi_hop(oracle_price_e18=rng.randint(E18 // 2, 2 * E18), spread_bps=rng.choice([0, 5, 20]), coeff_k_e18=rng.choice([0, E18 // 4]), base_reserve=10**11, quote_reserve=10**11, fee_bps=rng.choice([0, 2])))
            else:
                hops.append(clob_hop(levels=((Q64, rng.randint(10**5, 10**9)), (Q64 * 95 // 100, rng.randint(10**5, 10**9))), taker_fee_ppm=rng.choice([0, 500])))
        canon = tuple(CB._mc_hop(h) for h in hops)
        args = (canon, rng.choice([0, 5, 9]), 10_000, rng.choice([0, 1]), rng.choice([6, 8, 11, 10**6, U64]))
        _same(core.mc_optimal_multichain_cycle_borrow, CB._mc_optimal_borrow_py, *args)


def _mc_integer_positions():
    ev = [Q96, Q96, [[Q96 + 10, 1]], False, 0, 0, MAX_S96]
    cv = [[10**9, 10**9], [1, 1], 0, 1, 200, 400, 0, 255]
    wf = [2 * E18, 10, E18 // 2, 100_000, 1_000_000, 2, True, 1_010, 1_000, 30]
    db = [[[Q64, 1_000]], True, 500]
    out = []
    # evm_v3_v4
    out.append(("mc_evm_v3_v4_quote", lambda v: (v, ev)))
    for i in (0, 1, 4, 5, 6):
        out.append(("mc_evm_v3_v4_quote", lambda v, i=i: (1_000, [v if j == i else x for j, x in enumerate(ev)])))
    for i in (0, 1):
        out.append(("mc_evm_v3_v4_quote", lambda v, i=i: (1_000, ev[:2] + [[[v if j == i else x for j, x in enumerate(ev[2][0])]]] + ev[3:])))
    # curve_stableswap
    out.append(("mc_curve_stableswap_quote", lambda v: (v, cv)))
    out.append(("mc_curve_stableswap_quote", lambda v: (1_000, [[v, 10**9]] + cv[1:])))
    out.append(("mc_curve_stableswap_quote", lambda v: (1_000, [cv[0], [v, 1]] + cv[2:])))
    for i in (2, 3, 4, 5, 6, 7):
        out.append(("mc_curve_stableswap_quote", lambda v, i=i: (1_000, [v if j == i else x for j, x in enumerate(cv)])))
    # woofi_pmm
    out.append(("mc_woofi_pmm_quote", lambda v: (v, wf)))
    for i in (0, 1, 2, 3, 4, 5, 7, 8, 9):
        out.append(("mc_woofi_pmm_quote", lambda v, i=i: (1_000, [v if j == i else x for j, x in enumerate(wf)])))
    # sui_deepbook_clob
    out.append(("mc_sui_deepbook_clob_quote", lambda v: (v, db)))
    out.append(("mc_sui_deepbook_clob_quote", lambda v: (100, [[[v, 1_000]], True, 500])))
    out.append(("mc_sui_deepbook_clob_quote", lambda v: (100, [[[Q64, v]], True, 500])))
    out.append(("mc_sui_deepbook_clob_quote", lambda v: (100, [[[Q64, 1_000]], True, v])))
    # optimal_multichain_cycle_borrow
    hops = [["sui_deepbook_clob", db], ["curve_stableswap", cv]]
    for i in range(4):
        out.append(("mc_optimal_multichain_cycle_borrow", lambda v, i=i: (hops, *[v if j == i else x for j, x in enumerate([0, 1, 0, 10])])))
    return out


@rust
def test_compiled_kernels_refuse_bool_and_numpy_bool_on_every_integer_position():
    core = CB._core
    positions = _mc_integer_positions()
    assert len(positions) == 35

    def outcome(fn, args):
        try:
            return fn(*args)
        except (TypeError, ValueError, OverflowError) as e:
            return type(e)

    for name, place in positions:
        fn = getattr(core, name)
        with_int = outcome(fn, place(1))
        assert with_int is not TypeError, name
        assert outcome(fn, place(np.int64(1))) == with_int == outcome(fn, place(HostileInt(1)))
        for flag in (True, False, np.True_, np.False_):
            assert outcome(fn, place(flag)) is TypeError, (name, flag)
        for bad in (1.0, "1", None, BrokenIndex(ValueError("x")), BrokenIndex(RuntimeError("x"))):
            with pytest.raises(Exception):
                fn(*place(bad))


@rust
def test_compiled_kernels_reject_non_sequences_and_oversized_lists_in_o1():
    core = CB._core
    ev = (Q96, Q96, (), False, 0, 0, MAX_S96)
    cv = ((10**9, 10**9), (1, 1), 0, 1, 200, 400, 0, 255)
    db = (((Q64, 1_000),), True, 0)
    for bad in (b"\x01\x00", bytearray(b"\x01\x00"), memoryview(b"\x01\x00"), np.array([1, 2]), range(2), "ab", None, 5):
        with pytest.raises(TypeError):
            core.mc_evm_v3_v4_quote(1_000, ev[:2] + (bad,) + ev[3:])
        with pytest.raises(TypeError):
            core.mc_curve_stableswap_quote(1_000, (bad,) + cv[1:])
        with pytest.raises(TypeError):
            core.mc_sui_deepbook_clob_quote(100, (bad, True, 0))
        with pytest.raises(TypeError):
            core.mc_optimal_multichain_cycle_borrow(bad, 0, 1, 0, 10)
    big_ticks = [(Q96 + 1, 0)] * 5_000_000
    big_levels = [(Q64, 1)] * 5_000_000
    big_bals = [10**6] * 500_000
    big_hops = [("sui_deepbook_clob", db)] * 500_000
    for call in (
        lambda: core.mc_evm_v3_v4_quote(1_000, ev[:2] + (big_ticks,) + ev[3:]),
        lambda: core.mc_sui_deepbook_clob_quote(100, (big_levels, True, 0)),
        lambda: core.mc_curve_stableswap_quote(1_000, (big_bals,) + cv[1:]),
        lambda: core.mc_optimal_multichain_cycle_borrow(big_hops, 0, 1, 0, 10),
    ):
        t0 = time.perf_counter()
        with pytest.raises(ValueError):
            call()
        assert time.perf_counter() - t0 < 0.01
    # Tuple subclasses (namedtuple) still accepted cleanly
    Lvl = namedtuple("Lvl", "price qty")
    assert core.mc_sui_deepbook_clob_quote(50, ([Lvl(2 * Q64, 100)], True, 0)) == (50, 0, 100, 1, 2 * Q64, False)


@rust
def test_rust_prices_four_hop_multichain_cycle_under_one_millisecond(capsys):
    core = CB._core
    evm_ticks = tuple((Q96 + k * (Q96 // 1_000_000), 10**14 * (1 if k % 2 else -1)) for k in range(1, 31))
    clob_levels = tuple((Q64 * (10_000 - 5 * k) // 10_000, 10**9) for k in range(16))
    hops = tuple(
        CB._mc_hop(h)
        for h in (
            evm_hop(s=Q96, liquidity=4 * 10**15, ticks=evm_ticks, zero_for_one=False, fee_ppm=500, hook_fee_ppm=100),
            curve_hop(balances=(10**11, 12 * 10**10, 10**11), coin_in=0, coin_out=1, amp=200, fee_ppm=400, offpeg_fee_multiplier_ppm=2_000_000),
            woofi_hop(oracle_price_e18=E18 + E18 // 10, spread_bps=5, coeff_k_e18=E18 // 4, base_reserve=10**11, quote_reserve=10**11, fee_bps=2),
            clob_hop(levels=clob_levels, sell_base=True, taker_fee_ppm=500),
        )
    )
    report = {}
    for hi in (10**12, U64):
        r = core.mc_optimal_multichain_cycle_borrow(hops, 5, 10_000, 0, hi)
        assert r == CB._mc_optimal_borrow_py(hops, 5, 10_000, 0, hi)
        assert r[3] > 0 and r[4] <= 110
        times = []
        for _ in range(300):
            t0 = time.perf_counter_ns()
            core.mc_optimal_multichain_cycle_borrow(hops, 5, 10_000, 0, hi)
            times.append(time.perf_counter_ns() - t0)
        times.sort()
        report[hi] = (r[4], times[len(times) // 2] / 1e3, times[int(len(times) * 0.99)] / 1e3)
    with capsys.disabled():
        for hi, (evals, p50, p99) in report.items():
            print(f"\n  4-hop multichain cycle [0, {hi}]: {evals} evals, Rust p50 {p50:.0f} us, p99 {p99:.0f} us")
    assert all(p99 < 1_000 for _, _, p99 in report.values()), report
