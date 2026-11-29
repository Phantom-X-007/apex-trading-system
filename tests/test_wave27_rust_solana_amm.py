"""Wave 27: the Solana AMM kernels (CLMM multi-tick, Meteora DLMM bins, CPMM / PumpSwap, the fee-adjusted cycle prescreen and the
optimal flash borrow) in apex/core_bridge.py and rust/apex-core/src/solana_amm.rs.

What is proved, and where:
  * the Python twin of each kernel gives hand-checked golden answers, refuses what it must, and keeps its invariants over random
    inputs: rounding always favours the pool against exact rational arithmetic, conservation, monotonicity, band exhaustion, fee
    ceilings, directional bin order, a DLMM fee pinned to the given clock, Token-2022 fee caps (always runs: no compiled module);
  * the Rust and the Python cannot drift: every rule in solana_amm.rs is read out of the source and compared with the bridge's, the
    Rust holds no floating-point type and reads no clock, and the PyO3 wrappers take no integer by value (always runs);
  * the bridge dispatches only when the build registers the kernel, carries the same whole contract and is switched on, falls back
    to the twin on any failure, and reports why in hot_path_status()["solana_amm"] (a stand-in module, so it always runs);
  * with a compiled apex_core that registers the kernels, the Rust gives the twin's answer bit for bit on random and hostile inputs,
    refuses a bool (Python's or numpy's) in every integer position, and prices a four-hop cycle in well under a millisecond
    (skipped otherwise; `cargo test` in rust/apex-core carries the same golden vectors and the property tests).
Nothing here sends a transaction, reads a key or opens a connection.
"""
from __future__ import annotations

import ast
import math
import random
import re
import time
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

from apex import core_bridge as CB

ROOT = Path(__file__).resolve().parents[1]
RUST_SRC = ROOT / "rust" / "apex-core" / "src" / "solana_amm.rs"
LIB_RS = ROOT / "rust" / "apex-core" / "src" / "lib.rs"
PY_RS = ROOT / "rust" / "apex-core" / "src" / "py.rs"
BRIDGE_SRC = ROOT / "apex" / "core_bridge.py"

Q = 1 << 64
U64 = (1 << 64) - 1
MIN_S, MAX_S = CB.MIN_SQRT_PRICE_X64, CB.MAX_SQRT_PRICE_X64
SEARCH_NOISE = 4            # the search's worst measured shortfall from the brute-force best where rounding is the signal (see below)


def registered() -> bool:
    """A compiled apex_core that registers every Solana AMM kernel with this file's rules (whatever APEX_RUST_CORE says now)."""
    core = CB._core
    return (core is not None and all(hasattr(core, n) for n in CB.SOLANA_AMM_KERNELS.values()) and hasattr(core, "solana_amm_contract")
            and CB._amm_contract_matches(core))


rust = pytest.mark.skipif(not registered(), reason="apex_core with the Solana AMM kernels is not built here")


@pytest.fixture(autouse=True)
def python_twin(monkeypatch):
    """Every test runs the Python twin unless it asks for `engine`: the answers must not depend on a build."""
    monkeypatch.setenv(CB.SWITCH, "0")


@pytest.fixture(params=["python", "rust"])
def engine(request, monkeypatch, python_twin):
    """The same vectors through the twin and through the compiled kernels (skipped when this build has none)."""
    if request.param == "rust":
        if not registered():
            pytest.skip("apex_core with the Solana AMM kernels is not built here")
        monkeypatch.setenv(CB.SWITCH, "1")
    return request.param


# ------------------------------------------------------------------------------------------------ pools
def cpmm(amount, ri=10_000, ro=10_000, num=30, den=10_000, **kw):
    return CB.fast_cpmm_quote(amount, ri, ro, num, den, **kw)


def clmm(amount, s=Q, liquidity=Q, ticks=(), a_to_b=False, fee=0, limit=None, **kw):
    limit = (MIN_S if a_to_b else MAX_S) if limit is None else limit
    return CB.fast_clmm_multi_tick_quote(amount, s, liquidity, ticks, a_to_b, fee, limit, **kw)


DLMM_PARAMS = dict(base_factor=10_000, filter_period=30, decay_period=600, reduction_factor=5_000, variable_fee_control=0,
                   max_volatility_accumulator=350_000, volatility_accumulator=0, volatility_reference=0, index_reference=0,
                   last_update_timestamp=1_000)


def dlmm(amount, bins, swap_for_y=True, active_id=0, bin_step=1, clock=1_000, **kw):
    params = {**DLMM_PARAMS, **kw}
    return CB.fast_dlmm_bin_quote(amount, active_id, bin_step, bins, swap_for_y, clock, **params)


def cpmm_hop(ri, ro, num=25, den=10_000, **kw):
    return {"kind": "cpmm", "reserve_in": ri, "reserve_out": ro, "fee_num": num, "fee_den": den, **kw}


# ------------------------------------------------------------------------------------------------ Rust source
def _rust_code() -> str:
    """solana_amm.rs without comments and string literals."""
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
    assert listed == list(CB._AMM_CONTRACT_FIELDS) and len(listed) == 18
    for name in listed:
        assert consts[name] == getattr(CB, name), name
    assert consts["CONTRACT_VERSION"] == CB.SOLANA_AMM_CONTRACT_VERSION
    assert CB.solana_amm_contract().startswith(f"solana_amm/{consts['CONTRACT_VERSION']};Q64_SHIFT=64;MIN_SQRT_PRICE_X64=4295048016;")
    assert CB.solana_amm_contract().count(";") == 18
    # both sqrt-price bounds sit below 2^96, which the Rust's 256-bit next-price formula relies on
    assert MAX_S < 1 << 96 and MIN_S < MAX_S


def test_rust_kernels_hold_no_floating_point_read_no_clock_and_are_exported():
    code = _rust_code()
    assert not re.search(r"\bf(32|64)\b|\b\d+\.\d+(e[+-]?\d+)?\b", code), "solana_amm.rs must be integer-only"
    for banned in ("unsafe", "std::net", "std::fs", "SystemTime", "Instant", "std::time", "thread_rng", "std::env"):
        assert banned not in code, banned
    assert re.search(r"^pub mod solana_amm;$", LIB_RS.read_text(encoding="utf-8"), flags=re.M)
    for name in ("cpmm_quote", "swap_cpmm", "clmm_quote", "dlmm_quote", "cycle_fee_prescreen", "optimal_cycle_borrow", "contract"):
        assert f"pub fn {name}(" in code, name


def test_py_rs_registers_the_solana_amm_kernels():
    """Without this call the kernels are compiled but never reach Python, and the bridge silently keeps using its twin."""
    assert "crate::solana_amm::pybind::register(m)?;" in PY_RS.read_text(encoding="utf-8")
    code = _rust_code()
    for name in (*CB.SOLANA_AMM_KERNELS.values(), "solana_amm_contract"):
        assert f"wrap_pyfunction!({name}, m)" in code, name


BY_VALUE_INT = re.compile(r":\s*(?:[ui](?:8|16|32|64|128|size))\b")


def test_pyo3_wrappers_take_no_integer_by_value_and_refuse_bools():
    """PyO3 reads a Python bool (and numpy's, through __index__) as an int: every integer must arrive as a Python object and be
    extracted only directly behind the bool refusal."""
    for caught in (": i128,", "x: u32)", "n: usize", "v:u8)"):
        assert BY_VALUE_INT.search(caught), caught
    code = _rust_code()
    wrappers = code[code.index("pub mod pybind {"):code.index("#[cfg(test)]")]
    assert "is_instance_of::<PyBool>()" in wrappers and "PyTypeError" in wrappers
    for fn in re.finditer(r"#\[pyfunction\]\s*pub fn (\w+)\((.*?)\) ->", wrappers, flags=re.S):
        assert not BY_VALUE_INT.search(fn[2]), f"{fn[1]} takes an integer by value"
    guarded = re.findall(r"no_bool\(value, what\)\?;\s*value\.extract::<(\w+)>\(\)", wrappers)
    assert sorted(guarded) == ["i128", "i32", "i64", "u128", "u16", "u32", "u64"], guarded
    # the other extractions: the bool probe in no_bool, the flag reader, the sequences and the hop's kind
    assert wrappers.count("extract::<bool>()") == 2
    assert len(re.findall(r"\.extract::<[ui]\d+>\(\)", wrappers)) == len(guarded), "an integer is extracted without the bool refusal"
    assert re.findall(r"(\w+(?:\[\d\])?)\.extract\(\)", wrappers) == ["f[0]"], "an untyped extraction other than the hop's kind"


def test_bridge_adds_no_import_and_reads_no_clock_in_the_twins():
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
    twins = [n for n in tree.body if isinstance(n, ast.FunctionDef) and re.match(r"_(cpmm|clmm|dlmm|delta|prescreen|hop|closed|optimal|transfer|check)", n.name)]
    assert len(twins) >= 15
    for fn in twins:
        for node in ast.walk(fn):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                assert node.value.id not in ("time", "os", "np", "pd", "random"), f"{fn.name} uses {node.value.id}.{node.attr}"
            assert not isinstance(node, ast.Constant) or not isinstance(node.value, float), f"{fn.name} holds a float"


# ------------------------------------------------------------------------------------------------ golden vectors
def test_cpmm_golden_vectors(engine):
    # fee ceil(1000 * 30 / 10^4) = 3; out floor(10^4 * 997 / 10997) = 906
    assert cpmm(1_000) == {"amount_in_pool": 1_000, "fee": 3, "amount_out": 906, "amount_out_net": 906}
    # PumpSwap's sell side: gross floor(10^4 * 1000 / 11000) = 909, fee ceil(909 * 30 / 10^4) = 3
    assert cpmm(1_000, fee_on_output=True) == {"amount_in_pool": 1_000, "fee": 3, "amount_out": 906, "amount_out_net": 906}
    # Token-2022: in min(ceil(1000 * 100 / 10^4), 5) = 5; out ceil(902 * 100 / 10^4) = 10
    assert cpmm(1_000, transfer_fee_in_bps=100, transfer_fee_in_max=5, transfer_fee_out_bps=100, transfer_fee_out_max=1_000) == {
        "amount_in_pool": 995, "fee": 3, "amount_out": 902, "amount_out_net": 892}
    assert cpmm(0)["amount_out"] == 0
    assert cpmm(U64, U64, U64, 1, 2)["amount_out"] < U64


def test_clmm_golden_vectors(engine):
    # price 1, L = 2^64: 1000 B moves the sqrt price up 1000 units and pays floor(1000 * 2^64 / (2^64 + 1000)) = 999 A
    q = clmm(1_000)
    assert (q["amount_in_used"], q["fee"], q["amount_out"], q["sqrt_price_end_x64"], q["exhausted"]) == (1_000, 0, 999, Q + 1_000, False)
    # selling A: the price rounds up (the pool keeps the remainder) and the input needed rounds up to all of it
    q = clmm(1_000, a_to_b=True)
    assert (q["amount_in_used"], q["amount_out"], q["sqrt_price_end_x64"]) == (1_000, 999, Q - 999)
    # a 0.3 % fee: 997 swaps, 3 is fee
    q = clmm(1_000, fee=3_000)
    assert (q["fee"], q["amount_out"], q["sqrt_price_end_x64"]) == (3, 996, Q + 997)
    # a tick half way that doubles the liquidity
    q = clmm(1_000, ticks=[(Q + 500, Q)])
    assert (q["amount_out"], q["sqrt_price_end_x64"], q["liquidity_end"], q["ticks_crossed"]) == (998, Q + 750, 2 * Q, 1)
    # a tick at the current price leads a falling list and is crossed first, at no cost
    q = clmm(1_000, liquidity=2 * Q, ticks=[(Q, Q)], a_to_b=True)
    assert (q["ticks_crossed"], q["liquidity_end"], q["amount_out"]) == (1, Q, 999)
    # an adaptive-fee schedule: 0 before the tick, 0.3 % after it
    q = clmm(1_000, ticks=[(Q + 500, 0)], segment_fee_ppm=[0, 3_000])
    assert (q["fee"], q["ticks_crossed"]) == (2, 1)
    # Token-2022 on both mints
    q = clmm(1_000, transfer_fee_in_bps=50, transfer_fee_out_bps=10_000, transfer_fee_out_max=9)
    assert (q["amount_in_pool"], q["amount_out"], q["amount_out_net"]) == (995, 994, 985)


def test_clmm_crosses_a_stretch_with_no_liquidity_for_free(engine):
    """Review finding: a gap with no liquidity before another initialised tick was refused; on chain the price moves through it
    for nothing (no input, no output, no fee) and the tick ahead restores liquidity. Only an empty tail is still a refusal."""
    # buying A: 100 B to Q + 100 (99 out), the gap to Q + 200 is free, the last 900 B swap from there
    q = clmm(1_000, ticks=[(Q + 100, -Q), (Q + 200, Q)])
    tail = clmm(900, s=Q + 200)
    assert (q["amount_in_used"], q["ticks_crossed"], q["liquidity_end"], q["sqrt_price_end_x64"], q["exhausted"]) == (1_000, 2, Q, Q + 1_100, False)
    assert q["amount_out"] == 99 + tail["amount_out"] and q["fee"] == 0
    # selling A: the same gap downward
    q = clmm(1_000, ticks=[(Q - 100, Q), (Q - 200, -Q)], a_to_b=True)
    first = clmm(1_000, ticks=[(Q - 100, 0)], a_to_b=True, limit=Q - 100)
    tail = clmm(1_000 - first["amount_in_used"], s=Q - 200, a_to_b=True)
    assert (q["ticks_crossed"], q["liquidity_end"], q["exhausted"]) == (2, Q, False)
    assert (q["amount_out"], q["sqrt_price_end_x64"]) == (first["amount_out"] + tail["amount_out"], tail["sqrt_price_end_x64"])
    # starting inside a gap with a tick ahead is exactly the swap that starts at that tick (fees and adaptive schedule included)
    for a_to_b, tick in ((False, Q + 100), (True, Q - 100)):
        from_gap = clmm(5_000, liquidity=0, ticks=[(tick, -Q if a_to_b else Q)], a_to_b=a_to_b, fee=3_000)
        from_tick = clmm(5_000, s=tick, a_to_b=a_to_b, fee=3_000)
        assert {k: from_gap[k] for k in ("amount_out", "fee", "sqrt_price_end_x64", "amount_in_used")} == {
            k: from_tick[k] for k in ("amount_out", "fee", "sqrt_price_end_x64", "amount_in_used")}
        assert (from_gap["ticks_crossed"], from_gap["liquidity_end"]) == (1, Q)
        staged = clmm(5_000, liquidity=0, ticks=[(tick, -Q if a_to_b else Q)], a_to_b=a_to_b, segment_fee_ppm=[999_999, 3_000])
        assert staged["fee"] == from_tick["fee"]                     # the gap's own fee is never charged: nothing swaps there
    # a gap that ends on the limit tick: crossed for free, and the band is spent
    q = clmm(1_000, liquidity=0, ticks=[(Q + 100, 5)], limit=Q + 100)
    assert (q["amount_out"], q["amount_in_used"], q["exhausted"], q["liquidity_end"]) == (0, 0, True, 5)
    # an empty tail stays a refusal: no tick at all, a tick past the limit, or a crossing that leaves nothing
    for kwargs in (dict(liquidity=0), dict(liquidity=0, a_to_b=True), dict(liquidity=0, ticks=[(Q + 200, 5)], limit=Q + 100),
                   dict(ticks=[(Q + 10, -Q)])):
        with pytest.raises(ValueError):
            clmm(1_000, **kwargs)


def test_clmm_band_exhaustion_reports_the_partial_fill(engine):
    q = clmm(1_000, limit=Q + 100)
    assert (q["exhausted"], q["amount_in_used"], q["sqrt_price_end_x64"], q["amount_out"]) == (True, 100, Q + 100, 99)
    q = clmm(1_000, ticks=[(Q + 100, 5)], limit=Q + 100)             # a tick on the limit is crossed, and the quote stops there
    assert (q["exhausted"], q["ticks_crossed"], q["liquidity_end"]) == (True, 1, Q + 5)
    assert clmm(10**6, limit=Q + 100) == clmm(10**9, limit=Q + 100) | {"amount_in_pool": 10**6}


def test_dlmm_golden_vectors(engine):
    # base fee 10000 * 1 * 10 = 10^5 parts per 10^9 (one basis point). Partial: fee ceil(100 * 10^5 / 10^9) = 1, out 99
    q = dlmm(100, [(0, Q, 0, 1_000)])
    assert (q["amount_in_used"], q["fee"], q["amount_out"], q["bins_used"], q["exhausted"], q["active_id_end"]) == (100, 1, 99, 1, False, 0)
    # the whole bin: max_in 1000 plus ceil(1000 * 10^5 / (10^9 - 10^5)) = 1; the rest finds no bin
    q = dlmm(2_000, [(0, Q, 0, 1_000)])
    assert (q["amount_in_used"], q["fee"], q["amount_out"], q["exhausted"]) == (1_001, 1, 1_000, True)
    # on into the next bin down at half the price: 998 after its fee buys 499
    q = dlmm(2_000, [(0, Q, 0, 1_000), (-1, Q // 2, 0, 1_000)])
    assert (q["amount_in_used"], q["amount_out"], q["bins_used"], q["active_id_end"], q["exhausted"]) == (2_000, 1_499, 2, -1, False)
    # buying X with Y walks up
    assert dlmm(1_000, [(0, 2 * Q, 1_000, 0)], swap_for_y=False, base_factor=0)["amount_out"] == 500
    # a bin empty on the out side is walked past
    q = dlmm(50, [(0, Q, 1_000, 0), (-1, Q // 2, 0, 100)], base_factor=0)
    assert (q["amount_out"], q["bins_used"], q["active_id_end"]) == (25, 1, -1)


def test_dlmm_variable_fee_is_pinned_to_the_given_clock(engine, monkeypatch):
    def no_wall_clock(*_):
        raise AssertionError("the DLMM quote read a wall clock")
    monkeypatch.setattr(time, "time", no_wall_clock)
    monkeypatch.setattr(time, "monotonic", no_wall_clock)
    bins = [(0, Q, 0, 10**6)]
    # inside the filter period the reference stays put: a bin 3 from it carries va = 30000 and a variable fee of
    # ceil(40000 * (30000 * 1)^2 / 10^11) = 360 on top of the base 100000, so the fee on 10^6 is ceil(100.36) = 101
    early = dlmm(10**6, bins, clock=1_029, index_reference=3, variable_fee_control=40_000)
    assert (early["volatility_accumulator_end"], early["fee"]) == (30_000, 101)
    for clock in range(1_000, 1_030):                                 # and the answer does not depend on the clock at all
        assert dlmm(10**6, bins, clock=clock, index_reference=3, variable_fee_control=40_000) == early
    # past the filter period the reference moves to the active bin: no variable fee there
    late = dlmm(10**6, bins, clock=1_030, index_reference=3, variable_fee_control=40_000)
    assert (late["volatility_accumulator_end"], late["fee"]) == (0, 100)
    # inside the decay period the reference decays to va * reduction / 10^4; after it, zero
    assert dlmm(10, [(-2, Q, 0, 1_000)], active_id=-2, clock=1_100, volatility_accumulator=20_000)["volatility_accumulator_end"] == 10_000
    assert dlmm(10, [(-2, Q, 0, 1_000)], active_id=-2, clock=1_600, volatility_accumulator=20_000)["volatility_accumulator_end"] == 0
    # the accumulator is capped
    assert dlmm(10, bins, index_reference=3, max_volatility_accumulator=5_000)["volatility_accumulator_end"] == 5_000
    # a clock before the pool's last update is refused, never read as "no time has passed"
    with pytest.raises(ValueError):
        dlmm(10, bins, clock=999)
    with pytest.raises(ValueError):
        dlmm(10, bins, clock=2**63 - 1, last_update_timestamp=-2**63)


def test_dlmm_clock_is_required():
    with pytest.raises(TypeError):
        CB.fast_dlmm_bin_quote(10, 0, 1, [(0, Q, 0, 1)], True)       # no clock, no fee state: not a quote
    with pytest.raises(TypeError):
        CB.fast_dlmm_bin_quote(10, 0, 1, [(0, Q, 0, 1)], True, 1_000)


def test_prescreen_golden_vectors(engine):
    assert CB.fast_cycle_fee_prescreen([(Q + Q // 100, 25, 10_000), (Q, 25, 10_000)])["passed"]
    assert not CB.fast_cycle_fee_prescreen([(Q, 30, 10_000), (Q, 30, 10_000)])["passed"]
    assert CB.fast_cycle_fee_prescreen([(Q, 0, 1), (Q, 0, 1)]) == {"passed": False, "product_q64": Q}      # exactly one is not above one
    assert CB.fast_cycle_fee_prescreen([(Q + 1, 0, 1), (Q, 0, 1)]) == {"passed": True, "product_q64": Q + 1}
    assert CB.fast_cycle_fee_prescreen([(Q, 0, 1)] * 4)["product_q64"] == Q


@pytest.mark.parametrize("hops", [[(Q, 0, 1)], [(Q, 0, 1)] * 5, [(0, 0, 1), (Q, 0, 1)], [(Q, 1, 1), (Q, 0, 1)], [(Q, 0, 0), (Q, 0, 1)],
                                  [(2**128 - 1, 0, 1), (2**128 - 1, 0, 1)], [(Q, 0, 1), (Q, 0)], [(Q, 0, 1), "x"], "abc"])
def test_prescreen_refuses(engine, hops):
    with pytest.raises(ValueError):
        CB.fast_cycle_fee_prescreen(hops)


def test_flash_fee_is_charged_and_rounded_up(engine):
    hops = [cpmm_hop(10**9, 2 * 10**9), cpmm_hop(10**9, 55 * 10**7)]
    free = CB.fast_optimal_cycle_borrow(hops, 0, 1, 10**9)
    paid = CB.fast_optimal_cycle_borrow(hops, 9, 10_000, 10**9)           # a 9 bp Kamino-style fee
    assert free["profit"] > paid["profit"] > 0 and paid["profitable"]
    assert paid["flash_fee"] == -(-paid["borrow"] * 9 // 10_000)
    assert paid["profit"] == paid["amount_out"] - paid["borrow"] - paid["flash_fee"]
    one = CB.fast_optimal_cycle_borrow(hops, 1, 10**6, 1, borrow_min=1)   # one unit borrowed still pays a whole unit
    assert (one["borrow"], one["flash_fee"], one["profitable"]) == (1, 1, False)
    referred = CB.fast_optimal_cycle_borrow(hops, 9, 10_000, 10**9, flash_referral_bps=2_500)
    protocol = -(-referred["borrow"] * 9 // 10_000)
    assert referred["flash_fee"] == protocol + -(-protocol * 2_500 // 10_000) and paid["profit"] > referred["profit"] > 0
    assert CB.fast_optimal_cycle_borrow(hops, 1, 10**6, 1, borrow_min=1, flash_referral_bps=1)["flash_fee"] == 2
    for args in [(2, 1, 10), (0, 0, 10)]:
        with pytest.raises(ValueError):
            CB.fast_optimal_cycle_borrow(hops, *args)
    with pytest.raises(ValueError):
        CB.fast_optimal_cycle_borrow(hops, 0, 1, 10, flash_referral_bps=10_001)
    with pytest.raises(ValueError):
        CB.fast_optimal_cycle_borrow(hops, 0, 1, 10, borrow_min=11)
    with pytest.raises(TypeError):
        CB.fast_optimal_cycle_borrow(hops, 0, 1)                         # no default range, and no default flash fee


def test_flash_fee_is_kaminos_own_fee():
    """The same flash fee as W27 PR1's Kamino model (apex/fund/solana_jito_bubloo_extractor.kamino_flash_fee_raw): the reserve's
    flashLoanFeeSf over 2^60, rounded up, plus the referral share rounded up, so the optimiser and the extractor price a loan alike."""
    SJ = pytest.importorskip("apex.fund.solana_jito_bubloo_extractor")
    one, rng = 1 << 60, random.Random(60)
    for _ in range(3_000):
        amount = rng.choice([1, 2, 10_001, rng.randint(1, 10**6), rng.randint(1, U64)])
        sf = rng.choice([0, 1, -(-one // 10_000), -(-9 * one // 10_000), rng.randint(1, -(-500 * one // 10_000))])
        referral = rng.choice([0, 0, 1, 2_500, 10_000, rng.randint(0, 10_000)])
        want = SJ.kamino_flash_fee_raw(amount, flash_loan_fee_sf=sf, referral_fee_bps=referral)["total_fee_raw"]
        assert CB._flash_fee(amount, sf, one, referral) == want, (amount, sf, referral)


def test_closed_form_lands_on_the_two_hop_optimum(engine):
    hops = [cpmm_hop(10**12, 2 * 10**12), cpmm_hop(10**12, 55 * 10**10)]
    r = CB.fast_optimal_cycle_borrow(hops, 9, 10_000, U64)
    # sqrt(Rin * Rout / 1.0009) - Rin with Rin = 3.347e11 and Rout = 3.664e11 is about 15.30e9
    assert 15_000_000_000 < r["closed_form_borrow"] < 15_600_000_000
    profit = lambda x: CB._optimal_borrow_py([CB._hop(h) for h in hops], 9, 10_000, 0, x, x)[3]   # noqa: E731
    assert 0 <= r["profit"] - profit(r["closed_form_borrow"]) < 4 and r["evaluations"] < 120
    # an edgeless cycle: borrow nothing
    flat = [cpmm_hop(10**6, 10**6), cpmm_hop(10**6, 10**6)]
    r = CB.fast_optimal_cycle_borrow(flat, 9, 10_000, 10**6)
    assert (r["borrow"], r["profit"], r["closed_form_borrow"], r["profitable"]) == (0, 0, 0, False)
    # no closed form with a transfer fee or a non-CPMM hop
    assert CB.fast_optimal_cycle_borrow([cpmm_hop(10**6, 10**6, transfer_fee_in_bps=1), flat[1]], 0, 1, 10)["closed_form_borrow"] is None


def _mixed_hops():
    return [cpmm_hop(10**6, 12 * 10**5),
            {"kind": "clmm", "sqrt_price_x64": Q, "liquidity": Q // 10**6, "ticks": [(Q - Q // 1_000, 0)], "a_to_b": True, "fee_ppm": 500,
             "sqrt_price_limit_x64": MIN_S},
            {"kind": "dlmm", "active_id": 0, "bin_step": 1, "bins": [(0, Q, 0, 3 * 10**5), (-1, Q - Q // 100, 0, 3 * 10**5)],
             "swap_for_y": True, "clock_unix_ts": 1_000, **DLMM_PARAMS}]


DEEP_CYCLES = {
    "deep": [cpmm_hop(4 * 10**18, 6 * 10**18), cpmm_hop(6 * 10**18, 48 * 10**17)],
    "deep2": [cpmm_hop(9 * 10**18, 18 * 10**18), cpmm_hop(9 * 10**18, 5 * 10**18)],
    "edge": [cpmm_hop(10**12, 2 * 10**12), cpmm_hop(10**12, 55 * 10**10)],
    "flat": [cpmm_hop(10**6, 10**6), cpmm_hop(10**6, 10**6)],
}


@pytest.mark.parametrize("hi", [8_088_119_724_573_015_171, 3_181_180_923_264_648_635, U64, 10**12, 5, 6, 7, 8, 9])
@pytest.mark.parametrize("name", sorted(DEEP_CYCLES))
def test_search_narrows_in_logarithmic_prices_on_any_range(engine, name, hi):
    """Review finding: integer probes drift from the golden ratio, and the old loop gave up with hundreds to millions of borrows
    still to try one by one (on these cycles, 593 to 1,998 left on [0, R]). A drifted kept probe now re-seeds both, so the search
    narrows in O(log width) prices on any range, whichever way it turns."""
    for lo in (hi // 3, 0):
        r = CB.fast_optimal_cycle_borrow(DEEP_CYCLES[name], 9, 10_000, hi, borrow_min=lo)
        assert r["evaluations"] < 200 and lo <= r["borrow"] <= hi, r
    if name.startswith("deep") and hi > 10**18:                     # the optimum itself (lo = 0), about 1.5e17 to 1.9e17
        assert r["profitable"] and 10**17 < r["borrow"] < 2 * 10**17, r


def _dlmm_cpmm_interior_hops(peak: int):
    return [
        {"kind": "dlmm", "active_id": 0, "bin_step": 1, "bins": [(0, 2 * Q, 0, 2 * peak), (-1, Q // 1_000, 0, 2_000_000)],
         "swap_for_y": True, "clock_unix_ts": 1_000, **{**DLMM_PARAMS, "base_factor": 0}},
        cpmm_hop(10**15, 10**15, 0, 1),
    ]


def _dlmm_cpmm_exhaustion_hops(peak: int):
    return [
        {"kind": "dlmm", "active_id": 0, "bin_step": 1, "bins": [(0, 1_000 * Q, 0, 1_000 * peak)],
         "swap_for_y": True, "clock_unix_ts": 1_000, **{**DLMM_PARAMS, "base_factor": 0}},
        cpmm_hop(10**15, 10**15, 0, 1),
    ]


def test_search_step_clamp_finds_exact_optima_without_closed_form(engine):
    """Regression: without max(w * GOLDEN_NUM // GOLDEN_DEN, w // 2 + 1), widths 6 and 8 placed x1 == x2 and discarded the upper
    half whenever closed_form_borrow was absent (transfer fees or non-CPMM hops)."""
    step = lambda w: max(w * CB.GOLDEN_NUM // CB.GOLDEN_DEN, w // 2 + 1)   # noqa: E731
    for w in (*range(CB.SEARCH_BRUTE_WIDTH + 1, 1_001), U64 // 2, U64 - 1, U64):
        s = step(w)
        x1, x2 = w - s, s
        assert 0 < x1 < x2 < w and 4 * x1 >= w and 4 * x2 <= 3 * w, (w, x1, x2)
    # 2-hop CPMM with transfer_fee_in_bps = 1 (closed_form_borrow is None) on hi = 6, 8, 11
    transfer_hops = [cpmm_hop(10**12, 10**15, 0, 1, transfer_fee_in_bps=1), cpmm_hop(10**12, 10**12, 0, 1)]
    canon = [CB._hop(h) for h in transfer_hops]
    for hi in (6, 8, 11):
        r = CB.fast_optimal_cycle_borrow(transfer_hops, 0, 1, hi)
        bx, bp = max(((x, CB._optimal_borrow_py(canon, 0, 1, 0, x, x)[3]) for x in range(hi + 1)), key=lambda t: (t[1], -t[0]))
        assert r["closed_form_borrow"] is None
        assert (bx, r["borrow"], r["profit"]) == (hi, hi, bp), (hi, r, (bx, bp))
    # DLMM -> CPMM on [0, 1_000_000]: interior peaks (571_411, 571_412, 571_415) and band-exhaustion peaks (8, 11)
    for peak in (571_411, 571_412, 571_415):
        hops = _dlmm_cpmm_interior_hops(peak)
        canon = [CB._hop(h) for h in hops]
        r = CB.fast_optimal_cycle_borrow(hops, 0, 1, 1_000_000)
        bx, bp = max(((x, CB._optimal_borrow_py(canon, 0, 1, 0, x, x)[3]) for x in range(peak - 10, peak + 11)), key=lambda t: (t[1], -t[0]))
        assert r["closed_form_borrow"] is None and r["evaluations"] < 80
        assert (bx, r["borrow"], r["profit"]) == (peak, peak, bp), (peak, r, (bx, bp))
    for peak in (8, 11):
        hops = _dlmm_cpmm_exhaustion_hops(peak)
        canon = [CB._hop(h) for h in hops]
        r = CB.fast_optimal_cycle_borrow(hops, 0, 1, 1_000_000)
        bx, bp = max(((x, CB._optimal_borrow_py(canon, 0, 1, 0, x, x)[3]) for x in range(peak + 1)), key=lambda t: (t[1], -t[0]))
        assert r["closed_form_borrow"] is None and r["evaluations"] < 80
        assert (bx, r["borrow"], r["profit"]) == (peak, peak, bp), (peak, r, (bx, bp))
        with pytest.raises(ValueError):
            CB.fast_optimal_cycle_borrow(hops, 0, 1, peak + 1, borrow_min=peak + 1)


def test_mixed_cycle_search_finds_the_brute_force_optimum(engine):
    hops = _mixed_hops()
    r = CB.fast_optimal_cycle_borrow(hops, 9, 10_000, 6_000)
    canon = [CB._hop(h) for h in hops]
    best = max(CB._optimal_borrow_py(canon, 9, 10_000, 0, x, x)[3] for x in range(0, 6_001, 1))
    assert best - SEARCH_NOISE <= r["profit"] <= best and r["evaluations"] < 40


# ------------------------------------------------------------------------------------------------ invariants (the twin)
def _random_clmm(rng, a_to_b=None):
    a_to_b = rng.random() < 0.5 if a_to_b is None else a_to_b
    s = rng.choice([Q, rng.randint(1 << 40, 1 << 90)])
    liquidity = rng.randint(1, 1 << 80)
    ticks, p = [], s
    for _ in range(rng.randint(0, 6)):
        p = max(p - rng.randint(1, 1 << 50), MIN_S) if a_to_b else min(p + rng.randint(1, 1 << 50), MAX_S)
        if not ticks or ticks[-1][0] != p:
            ticks.append((p, rng.randint(-(1 << 60), 1 << 60)))
    span = rng.randint(1, 1 << 70)
    limit = max(s - span, MIN_S) if a_to_b else min(s + span, MAX_S)
    return (s, liquidity, tuple(ticks), a_to_b, rng.choice([0, 100, 3_000, 19_999]), limit, (), 0, U64, 0, U64)


def test_clmm_rounding_always_favours_the_pool():
    """Against exact rationals: the pool never pays more than the continuous curve gives for the price move it made, and never takes
    less than that move needs, so a quote can only understate what the trader gets."""
    rng = random.Random(27)
    checked = 0
    for _ in range(1_500):
        pool = list(_random_clmm(rng))
        pool[2] = ()                                                   # one range: the move is a single curve
        pool = tuple(pool)
        x = rng.randint(0, 1 << rng.randint(1, 64)) & U64
        try:
            q = CB._clmm_quote_py(x, pool)
        except ValueError:
            continue
        s0, s1, L, a_to_b = Fraction(pool[0]), Fraction(q[5]), Fraction(pool[1]), pool[3]
        lo, hi = min(s0, s1), max(s0, s1)
        exact_a, exact_b = L * (hi - lo) * Q / (lo * hi), L * (hi - lo) / Q
        exact_in, exact_out = (exact_a, exact_b) if a_to_b else (exact_b, exact_a)
        assert q[3] <= exact_out and q[1] - q[2] >= exact_in, (pool, x, q)
        checked += 1
    assert checked > 1_000


def test_clmm_conserves_is_monotone_and_exhaustion_is_final():
    rng = random.Random(2727)
    for _ in range(800):
        pool = _random_clmm(rng)
        x = rng.randint(0, 1 << rng.randint(1, 64)) & U64
        y = min(x + rng.randint(0, 10**6), U64)
        try:
            a, b = CB._clmm_quote_py(x, pool), CB._clmm_quote_py(y, pool)
        except ValueError:
            continue
        pool_in, used, fee, out, out_net, s_end, _, crossed, exhausted = a
        assert used <= pool_in and fee <= used and out_net <= out and crossed <= len(pool[2])
        assert exhausted == (used < pool_in) and (not exhausted or s_end == pool[5])
        assert (pool[5] <= s_end <= pool[0]) if pool[3] else (pool[0] <= s_end <= pool[5])
        assert fee * (10**6 - pool[4]) >= (used - fee) * pool[4]       # the fee is at least the exact rate
        assert b[3] >= out
        if exhausted:
            assert b[1:4] == a[1:4] and b[5:] == a[5:]


def _random_dlmm(rng):
    swap_for_y = rng.random() < 0.5
    active = rng.randint(-1_000, 1_000)
    bins, bin_id, price = [], active, Q << 2
    for _ in range(rng.randint(0, 10)):
        bins.append((bin_id, price, rng.randint(0, 1 << 40), rng.randint(0, 1 << 40)))
        bin_id += -rng.randint(1, 3) if swap_for_y else rng.randint(1, 3)
        price = price * 9 // 10 if swap_for_y else price * 11 // 10
    p = {**DLMM_PARAMS, "base_factor": rng.randint(0, 20_000), "variable_fee_control": rng.choice([0, 0, rng.randint(1, 100_000)]),
         "index_reference": active + rng.randint(-20, 20), "volatility_accumulator": 40_000}
    return CB._dlmm_pool(active, rng.randint(1, 200), bins, swap_for_y, 1_000 + rng.randint(0, 2_000), **p)


def test_dlmm_conserves_exhausts_cleanly_and_walks_one_way():
    rng = random.Random(27027)
    for _ in range(600):
        pool = _random_dlmm(rng)
        x = rng.randint(0, 1 << rng.randint(1, 64)) & U64
        a, b = CB._dlmm_quote_py(x, pool), CB._dlmm_quote_py(min(x + rng.randint(0, 10**6), U64), pool)
        held = sum(bn[3] if pool[3] else bn[2] for bn in pool[2])
        assert a[3] <= held and a[2] <= a[1] <= a[0] and a[7] == (a[1] < a[0]) and (not a[7] or a[3] == held)
        assert b[3] >= a[3]
        if pool[9] == 0:                                                # a constant rate: the fee is at least the exact rate
            assert a[2] * CB.DLMM_FEE_PRECISION >= a[1] * CB._dlmm_fee_rate(0, pool[1], pool[5], 0)
        if len(pool[2]) >= 2:
            for bad in (pool[:2] + (pool[2][::-1],) + pool[3:], pool[:3] + (not pool[3],) + pool[4:]):
                with pytest.raises(ValueError):
                    CB._dlmm_quote_py(x, bad)


def test_transfer_fee_is_a_capped_ceiling_and_never_shrinks_the_net():
    rng = random.Random(22)
    for _ in range(5_000):
        a, bps, cap = rng.randint(0, U64), rng.randint(0, 10_000), rng.choice([0, 1, rng.randint(0, U64), U64])
        f = CB._transfer_fee(a, bps, cap)
        assert 0 <= f <= min(a, cap)
        assert f == (0 if bps == 0 or a == 0 else min(math.ceil(Fraction(a * bps, 10_000)), cap))
        if a < U64:
            assert a + 1 - CB._transfer_fee(a + 1, bps, cap) >= a - f


def test_prescreen_never_overstates_the_cycle():
    rng = random.Random(9)
    for _ in range(3_000):
        hops = [(rng.randint(1, 1 << 66), rng.randint(0, 500), 10_000) for _ in range(rng.randint(2, 4))]
        passed, product = CB._prescreen_py(hops)
        exact = math.prod(Fraction(p, Q) * Fraction(d - n, d) for p, n, d in hops)
        assert Fraction(product, Q) <= exact and (not passed or exact > 1)


def test_search_stays_within_rounding_noise_of_the_brute_force_best():
    """The golden section is exact for a unimodal net. On ranges this small the net is a unimodal curve plus a unit of rounding per
    floor or ceiling, so it can be misled by that noise: measured over 3,600 such cycles the shortfall was at most 4 (and 0 in
    three cases out of four), which SEARCH_NOISE pins."""
    rng = random.Random(77)
    shortfalls = []
    for _ in range(120):
        r1, r2, price, edge = rng.randint(1_000, 10**7), rng.randint(1_000, 10**7), rng.uniform(0.5, 2.0), rng.uniform(0.98, 1.08)
        hops = (("cpmm", (r1, int(r1 * price), 25, 10_000, False, 0, U64, 0, U64)),
                ("cpmm", (r2, int(r2 / price * edge) + 1, 25, 10_000, rng.random() < 0.3, 0, U64, 0, U64)))
        ffn, hi = rng.choice([0, 9, 30]), rng.randint(10, 1_500)
        r = CB._optimal_borrow_py(hops, ffn, 10_000, 0, 0, hi)
        best = max(CB._optimal_borrow_py(hops, ffn, 10_000, 0, x, x)[3] for x in range(hi + 1))
        assert r[3] <= best
        shortfalls.append(best - r[3])
    assert max(shortfalls) <= SEARCH_NOISE and shortfalls.count(0) > len(shortfalls) // 2


# ------------------------------------------------------------------------------------------------ hostile inputs (the bridge)
class BrokenIndex:
    def __init__(self, error):
        self.error = error

    def __index__(self):
        raise self.error


class HostileInt(int):
    def __le__(self, other):
        raise RuntimeError("hostile")

    __ge__ = __lt__ = __gt__ = __le__


BAD_TYPES = [True, False, np.True_, np.False_, 1.0, "5", None, Decimal(5), BrokenIndex(ValueError("x")), BrokenIndex(RuntimeError("x"))]
U16, U32, U128 = (1 << 16) - 1, (1 << 32) - 1, (1 << 128) - 1
I32, I64, I128 = (-(1 << 31), (1 << 31) - 1), (-(1 << 63), (1 << 63) - 1), (-(1 << 127), (1 << 127) - 1)


def _bad_values(lo: int, hi: int) -> list:
    """Every kind of value the bridge must refuse for an integer of range [lo, hi]: not an int at all, or just outside the range."""
    return [*BAD_TYPES, lo - 1, hi + 1, 2**200]


@pytest.mark.parametrize("position, bad", [(i, b) for i in range(5) for b in _bad_values(0, U64)], ids=repr)
def test_cpmm_refuses_a_value_that_is_not_an_int_of_its_type(engine, position, bad):
    args = [1_000, 10_000, 10_000, 30, 10_000]
    args[position] = bad
    with pytest.raises(ValueError):
        CB.fast_cpmm_quote(*args)


CLMM_FIELDS = {"amount": (0, U64), "s": (0, U128), "liquidity": (0, U128), "fee": (0, U32), "limit": (0, U128), "tick_price": (0, U128),
               "tick_net": I128, "segment": (0, U32), "transfer_fee_in_bps": (0, U16), "transfer_fee_out_max": (0, U64)}


@pytest.mark.parametrize("field, bad", [(f, b) for f, (lo, hi) in CLMM_FIELDS.items() for b in _bad_values(lo, hi)], ids=repr)
def test_clmm_refuses_a_value_that_is_not_an_int_of_its_type(engine, field, bad):
    kw = dict(amount=1_000, s=Q, liquidity=Q, fee=0, limit=MAX_S)
    ticks, extra = [(Q + 10, 1)], {}
    if field in kw:
        kw[field] = bad
    elif field == "tick_price":
        ticks = [(bad, 1)]
    elif field == "tick_net":
        ticks = [(Q + 10, bad)]
    elif field == "segment":
        extra = {"segment_fee_ppm": [0, bad]}
    else:
        extra = {field: bad}
    with pytest.raises(ValueError):
        CB.fast_clmm_multi_tick_quote(kw["amount"], kw["s"], kw["liquidity"], ticks, False, kw["fee"], kw["limit"], **extra)


DLMM_FIELDS = {"amount": (0, U64), "active_id": I32, "bin_step": (0, U16), "clock": I64, "bin_id": I32, "bin_price": (0, U128),
               "bin_reserve": (0, U64), "base_factor": (0, U16), "variable_fee_control": (0, U32), "index_reference": I32,
               "last_update_timestamp": I64, "volatility_accumulator": (0, U32)}


@pytest.mark.parametrize("field, bad", [(f, b) for f, (lo, hi) in DLMM_FIELDS.items() for b in _bad_values(lo, hi)], ids=repr)
def test_dlmm_refuses_a_value_that_is_not_an_int_of_its_type(engine, field, bad):
    bins = [[0, Q, 0, 1_000]]
    kw = {"amount": 100, "active_id": 0, "bin_step": 1, "clock": 1_000}
    params = {}
    if field in kw:
        kw[field] = bad
    elif field.startswith("bin_"):
        bins[0][{"bin_id": 0, "bin_price": 1, "bin_reserve": 3}[field]] = bad
    else:
        params[field] = bad
    with pytest.raises(ValueError):
        dlmm(kw["amount"], bins, active_id=kw["active_id"], bin_step=kw["bin_step"], clock=kw["clock"], **params)


@pytest.mark.parametrize("position, bad", [(i, b) for i in range(3) for b in _bad_values(0, U128 if i == 0 else U64)], ids=repr)
def test_prescreen_and_borrow_refuse_a_value_that_is_not_an_int_of_its_type(engine, position, bad):
    hop = [Q, 0, 1]
    hop[position] = bad
    with pytest.raises(ValueError):
        CB.fast_cycle_fee_prescreen([hop, (Q, 0, 1)])
    args = [0, 1, 10]
    args[position] = bad
    with pytest.raises(ValueError):
        CB.fast_optimal_cycle_borrow([cpmm_hop(10**6, 10**6), cpmm_hop(10**6, 10**6)], *args)
    with pytest.raises(ValueError):
        CB.fast_optimal_cycle_borrow([cpmm_hop(10**6, 10**6), cpmm_hop(10**6, 10**6)], 0, 1, 10, borrow_min=bad)


@pytest.mark.parametrize("bad", _bad_values(0, U16), ids=repr)
def test_borrow_refuses_a_referral_share_that_is_not_a_u16(engine, bad):
    with pytest.raises(ValueError):
        CB.fast_optimal_cycle_borrow([cpmm_hop(10**6, 10**6), cpmm_hop(10**6, 10**6)], 0, 1, 10, flash_referral_bps=bad)


@pytest.mark.parametrize("bad", [1, 0, "yes", None, 1.0])
def test_flags_must_be_bools(engine, bad):
    with pytest.raises(ValueError):
        clmm(1_000, ticks=(), a_to_b=bad, limit=MAX_S)
    with pytest.raises(ValueError):
        dlmm(10, [(0, Q, 0, 1)], swap_for_y=bad)
    with pytest.raises(ValueError):
        cpmm(10, fee_on_output=bad)


@pytest.mark.parametrize("bad", [b"\x01\x00\x01", bytearray(b"\x01\x00\x01"), memoryview(b"\x01\x00\x01"), np.array([1, 0, 1]),
                                 np.array([[1, 0, 1], [1, 0, 1]]), range(3), range(5_000_000), iter([(Q, 0, 1)])], ids=repr)
def test_only_tuples_and_lists_are_read_as_sequences(engine, bad):
    """Review finding: the Rust read any sequence (bytes, bytearray, memoryview, numpy arrays, ranges) as a list of items."""
    with pytest.raises(ValueError):
        CB.fast_cycle_fee_prescreen(bad)
    with pytest.raises(ValueError):
        CB.fast_cycle_fee_prescreen([bad, (Q, 0, 1)])
    with pytest.raises(ValueError):
        clmm(1_000, ticks=bad)
    with pytest.raises(ValueError):
        clmm(1_000, ticks=[bad])
    with pytest.raises(ValueError):
        dlmm(10, bad)
    with pytest.raises(ValueError):
        CB.fast_optimal_cycle_borrow(bad, 0, 1, 10)


class _PoisonTuple(tuple):
    """A tuple that fails the test the moment anything looks inside it."""

    def _read(self, *_):
        raise AssertionError("an item was read before the length check")

    __len__ = __iter__ = __getitem__ = _read


def test_an_oversized_list_is_refused_before_any_item_is_read(engine):
    """Review finding: the length was checked only after every item had been converted (seconds for these lists before the fix).
    Each list is refused in O(1), and a list of items that fail the test if read is refused without reading one."""
    hop = cpmm_hop(10**6, 10**6)
    big = {"prescreen": [(Q, 0, 1)] * 500_000, "hops": [hop] * 500_000, "ticks": [(Q + 1, 0)] * 5_000_000, "segments": [0] * 5_000_000,
           "bins": [(0, Q, 0, 1)] * 5_000_000, "poison_hops": [_PoisonTuple()] * (CB.MAX_HOPS + 1),
           "poison_ticks": [_PoisonTuple()] * (CB.MAX_TICKS + 1), "poison_bins": [_PoisonTuple()] * (CB.MAX_BINS + 1)}
    cases = [
        lambda: CB.fast_cycle_fee_prescreen(big["prescreen"]),
        lambda: CB.fast_cycle_fee_prescreen(big["poison_hops"]),
        lambda: CB.fast_optimal_cycle_borrow(big["hops"], 0, 1, 10),
        lambda: CB.fast_optimal_cycle_borrow(big["poison_hops"], 0, 1, 10),
        lambda: clmm(1_000, ticks=big["ticks"]),
        lambda: clmm(1_000, ticks=big["poison_ticks"]),
        lambda: clmm(1_000, ticks=[], segment_fee_ppm=big["segments"]),
        lambda: dlmm(10, big["bins"]),
        lambda: dlmm(10, big["poison_bins"]),
    ]
    for case in cases:
        t0 = time.perf_counter()
        with pytest.raises(ValueError):
            case()
        assert time.perf_counter() - t0 < 0.05


@pytest.mark.parametrize("bad", ["ticks", b"ab", 5, None, {(Q + 1, 0)}, [(Q + 1,)], [(Q + 1, 0, 0)], [Q + 1]])
def test_tick_and_bin_lists_must_be_lists_of_pairs(engine, bad):
    with pytest.raises(ValueError):
        clmm(1_000, ticks=bad)
    with pytest.raises(ValueError):
        dlmm(10, bad)


def test_numpy_scalars_and_int_subclasses_are_read_by_value(engine):
    assert cpmm(np.int64(1_000), np.uint64(10_000), np.int32(10_000), np.int16(30), np.int64(10_000)) == cpmm(1_000)
    assert cpmm(HostileInt(1_000), HostileInt(10_000), 10_000, HostileInt(30), 10_000) == cpmm(1_000)
    assert clmm(np.uint64(1_000), ticks=[(Q + 500, np.int64(0))], a_to_b=np.False_, fee=np.uint32(3)) == clmm(1_000, ticks=[(Q + 500, 0)], fee=3)
    assert dlmm(np.int64(100), [(np.int32(0), Q, np.uint64(0), np.uint64(1_000))], swap_for_y=np.True_) == dlmm(100, [(0, Q, 0, 1_000)])


@pytest.mark.parametrize("hop", [{"kind": "orca"}, {"kind": "cpmm", "reserve_in": 1}, cpmm_hop(10, 10) | {"extra": 1}, ("cpmm", (1, 2)), "cpmm"])
def test_cycle_borrow_refuses_a_malformed_hop(engine, hop):
    with pytest.raises(ValueError):
        CB.fast_optimal_cycle_borrow([hop, cpmm_hop(10, 10)], 0, 1, 10)


def test_cycle_borrow_refuses_an_invalid_hop_and_an_infeasible_range(engine):
    with pytest.raises(ValueError):
        CB.fast_optimal_cycle_borrow([cpmm_hop(0, 10), cpmm_hop(10, 10)], 0, 1, 10)       # an empty reserve
    with pytest.raises(ValueError):
        CB.fast_optimal_cycle_borrow([cpmm_hop(10, 10)] * 5, 0, 1, 10)                     # five hops
    tight = {"kind": "clmm", "sqrt_price_x64": Q, "liquidity": Q, "ticks": [], "a_to_b": False, "fee_ppm": 0, "sqrt_price_limit_x64": Q + 100}
    with pytest.raises(ValueError):                                                         # every borrow overfills the band
        CB.fast_optimal_cycle_borrow([tight, cpmm_hop(10**6, 10**6)], 0, 1, 10**6, borrow_min=1_000)
    r = CB.fast_optimal_cycle_borrow([tight, cpmm_hop(10**6, 10**6)], 0, 1, 10**6)          # ... unless it may borrow less
    assert r["borrow"] <= 100


@pytest.mark.parametrize("kwargs", [
    dict(s=MIN_S - 1), dict(s=MAX_S + 1), dict(limit=Q), dict(limit=MAX_S + 1), dict(fee=10**6), dict(ticks=[(Q, 1)]),
    dict(ticks=[(Q + 10, 1), (Q + 10, 1)]), dict(ticks=[(Q + 20, 1), (Q + 10, 1)]), dict(ticks=[(MAX_S + 1, 1)]),
    dict(ticks=[(Q + 10, 1)], segment_fee_ppm=[0]), dict(ticks=[(Q + 10, 1)], segment_fee_ppm=[0, 10**6]),
    dict(transfer_fee_in_bps=10_001), dict(transfer_fee_out_bps=10_001), dict(liquidity=0),
    dict(ticks=[(Q + 10, -Q - 1)]), dict(ticks=[(Q + 10, -Q)]), dict(ticks=[(Q + k, 0) for k in range(1, CB.MAX_TICKS + 2)]),
])
def test_clmm_refuses_what_it_cannot_price(engine, kwargs):
    with pytest.raises(ValueError):
        clmm(1_000, **kwargs)


def test_clmm_refuses_a_crossing_past_u128(engine):
    with pytest.raises(ValueError):
        clmm(1_000, s=MAX_S, liquidity=2**128 - 1, ticks=[(MAX_S - 1, -1)], a_to_b=True)


@pytest.mark.parametrize("bins, kw", [
    ([(1, Q, 0, 1)], {}), ([(-1, Q, 1, 0)], {"swap_for_y": False}), ([(0, Q, 0, 1), (0, Q // 2, 0, 1)], {}), ([(0, Q, 0, 1), (1, 2 * Q, 0, 1)], {}),
    ([(0, Q, 0, 1), (-1, Q, 0, 1)], {}), ([(0, 0, 0, 1)], {}), ([(0, Q, 0, 1)], {"bin_step": 0}), ([(0, Q, 0, 1)], {"reduction_factor": 10_001}),
    ([(0, 1, 0, U64)], {}), ([(0, Q, 0, 1)], {"transfer_fee_in_bps": 10_001}),
    ([(0, Q, 0, 1)], {"clock": 1_100, "volatility_accumulator": 2**32 - 1, "reduction_factor": 2}),
    ([(-k, Q - k, 0, 1) for k in range(CB.MAX_BINS + 1)], {}),
])
def test_dlmm_refuses_what_it_cannot_price(engine, bins, kw):
    with pytest.raises(ValueError):
        dlmm(1, bins, **kw)


# ------------------------------------------------------------------------------------------------ dispatch
class FakeCore:
    """Stands in for apex_core: records what it was asked and answers markers no twin would."""

    def __init__(self, contract=None, register=tuple(CB.SOLANA_AMM_KERNELS.values()), explode=False):
        self.calls, self._explode = [], explode
        self._contract = CB.solana_amm_contract() if contract is None else contract
        for name in register:
            setattr(self, name, self._answer(name))
        if contract != "none":
            self.solana_amm_contract = lambda: self._contract

    def version(self):
        return "fake"

    def _answer(self, name):
        marks = {"solana_cpmm_quote": (7, 7, 7, 7), "solana_clmm_quote": (7,) * 8 + (False,), "solana_dlmm_quote": (7,) * 7 + (False, 7),
                 "solana_cycle_prescreen": (True, 7), "solana_optimal_cycle_borrow": (7, 7, 7, 7, 7, None)}

        def fn(*args):
            self.calls.append((name, args))
            if self._explode:
                raise OverflowError("boom")
            return marks[name]
        return fn


def _call_every_kernel():
    return (cpmm(1_000), clmm(1_000), dlmm(100, [(0, Q, 0, 1_000)]), CB.fast_cycle_fee_prescreen([(Q, 0, 1), (Q, 0, 1)]),
            CB.fast_optimal_cycle_borrow([cpmm_hop(10**6, 10**6), cpmm_hop(10**6, 10**6)], 0, 1, 10))


def test_dispatch_goes_to_rust_only_when_registered_matching_and_switched_on(monkeypatch):
    fake = FakeCore()
    monkeypatch.setattr(CB, "_core", fake)
    monkeypatch.setenv(CB.SWITCH, "1")
    out = _call_every_kernel()
    assert out[0] == dict(zip(CB._CPMM_FIELDS, (7, 7, 7, 7))) and out[3] == {"passed": True, "product_q64": 7}
    assert out[4]["borrow"] == 7 and out[4]["profitable"] is True
    assert [c[0] for c in fake.calls] == ["solana_cpmm_quote", "solana_clmm_quote", "solana_dlmm_quote", "solana_cycle_prescreen",
                                          "solana_optimal_cycle_borrow"]
    # the kernels get what the bridge built: exact ints, bools and tuples, in the pool order the Rust reads
    assert fake.calls[0][1] == (1_000, (10_000, 10_000, 30, 10_000, False, 0, U64, 0, U64))
    assert fake.calls[1][1] == (1_000, (Q, Q, (), False, 0, MAX_S, (), 0, U64, 0, U64))
    assert fake.calls[2][1][1][:5] == (0, 1, ((0, Q, 0, 1_000),), True, 1_000) and len(fake.calls[2][1][1]) == 19
    assert fake.calls[4][1][0][0] == ("cpmm", (10**6, 10**6, 25, 10_000, False, 0, U64, 0, U64))
    status = CB.hot_path_status()
    assert set(status["solana_amm"]["kernels"].values()) == {"rust"} and status["solana_amm"]["contract"] == CB.solana_amm_contract()
    monkeypatch.setenv(CB.SWITCH, "0")
    assert _call_every_kernel()[0] == cpmm(1_000) == {"amount_in_pool": 1_000, "fee": 3, "amount_out": 906, "amount_out_net": 906}
    assert len(fake.calls) == 5 and "switched off" in CB.hot_path_status()["solana_amm"]["reasons"]["clmm_quote"]


@pytest.mark.parametrize("fake, why", [
    (FakeCore(contract="none"), "differ"),                                                   # the W26-F wheel: no solana_amm_contract
    (FakeCore(contract=CB.solana_amm_contract().replace("MAX_TICKS=1024", "MAX_TICKS=64")), "differ"),
    (FakeCore(contract=CB.solana_amm_contract().replace("solana_amm/1;", "solana_amm/0;")), "differ"),
    (FakeCore(contract=CB.speed_stack_contract()), "differ"),
    (FakeCore(register=()), "does not register"),
])
def test_dispatch_never_trusts_a_stale_or_unregistered_build(monkeypatch, fake, why):
    monkeypatch.setattr(CB, "_core", fake)
    monkeypatch.setenv(CB.SWITCH, "1")
    assert _call_every_kernel()[0] == {"amount_in_pool": 1_000, "fee": 3, "amount_out": 906, "amount_out_net": 906}
    assert fake.calls == []
    reasons = CB.hot_path_status()["solana_amm"]["reasons"]
    assert all(why in r for r in reasons.values()), reasons


def test_dispatch_falls_back_to_the_twin_when_the_rust_fails(monkeypatch):
    fake = FakeCore(explode=True)
    monkeypatch.setattr(CB, "_core", fake)
    monkeypatch.setenv(CB.SWITCH, "1")
    out = _call_every_kernel()
    monkeypatch.setenv(CB.SWITCH, "0")
    assert out == _call_every_kernel() and len(fake.calls) == 5
    monkeypatch.setenv(CB.SWITCH, "1")
    with pytest.raises(ValueError):                                                         # a real refusal is still the twin's ValueError
        cpmm(1, ri=0)


def test_dispatch_refuses_before_it_asks_the_rust(monkeypatch):
    fake = FakeCore()
    monkeypatch.setattr(CB, "_core", fake)
    monkeypatch.setenv(CB.SWITCH, "1")
    for call in (lambda: cpmm(True), lambda: clmm(1, a_to_b=1), lambda: dlmm(1, "bins"), lambda: CB.fast_cycle_fee_prescreen([(1.5, 0, 1)] * 2),
                 lambda: CB.fast_optimal_cycle_borrow([{"kind": "x"}] * 2, 0, 1, 1)):
        with pytest.raises(ValueError):
            call()
    assert fake.calls == []


@pytest.mark.parametrize("name, value", [("MAX_TICKS", 64), ("GOLDEN_NUM", 618_034_000_000), ("CLMM_FEE_DENOM", 10**5),
                                         ("SOLANA_AMM_CONTRACT_VERSION", 2), ("DLMM_MAX_FEE_RATE", 10**7)])
def test_a_rule_changed_in_the_python_retires_a_wheel_built_with_the_old_one(monkeypatch, name, value):
    fake = FakeCore()
    monkeypatch.setattr(CB, "_core", fake)
    monkeypatch.setenv(CB.SWITCH, "1")
    assert set(CB.hot_path_status()["solana_amm"]["kernels"].values()) == {"rust"}
    monkeypatch.setattr(CB, name, value)
    assert set(CB.hot_path_status()["solana_amm"]["kernels"].values()) == {"python"}
    cpmm(1_000)
    assert fake.calls == []


def test_status_keeps_the_speed_stack_report_and_adds_the_amm_one(monkeypatch):
    monkeypatch.setattr(CB, "_core", None)
    status = CB.hot_path_status()
    assert set(status["kernels"]) == set(CB.SPEED_STACK_KERNELS) and status["contract"] == CB.speed_stack_contract()
    assert set(status["solana_amm"]["kernels"]) == set(CB.SOLANA_AMM_KERNELS)
    assert all("not built" in r for r in status["solana_amm"]["reasons"].values())


# ------------------------------------------------------------------------------------------------ compiled Rust against the twin
def _canon_cpmm(rng):
    den = rng.choice([10_000, 10**6, rng.randint(1, U64), 0, 1])
    return (rng.choice([0, 1, rng.randint(1, 1 << 60), U64]), rng.choice([0, 1, rng.randint(1, 1 << 60), U64]),
            rng.choice([0, 25, rng.randint(0, max(den, 1))]), den, rng.random() < 0.3, rng.choice([0, 0, 1, 50, 10_000, 10_001]),
            rng.choice([0, 5, U64]), rng.choice([0, 0, 100, 10_000]), rng.choice([U64, 3]))


def _canon_clmm(rng):
    pool = list(_random_clmm(rng))
    pool[1] = rng.choice([pool[1], 0, 1, 2**128 - 1, rng.randint(10**9, 10**20)])
    pool[0] = rng.choice([pool[0], MIN_S, MAX_S])
    ticks = [(p, rng.choice([n, -pool[1] if pool[1] < 2**127 else -(2**127), 2**127 - 1, -(2**127)])) for p, n in pool[2]]
    if rng.random() < 0.1:
        rng.shuffle(ticks)
    pool[2] = tuple(ticks)
    if rng.random() < 0.3:
        pool[6] = tuple(rng.choice([0, 300, 3_000, 999_999, 10**6]) for _ in range(len(ticks) + 1))
    pool[7], pool[8], pool[9] = rng.choice([0, 0, 25, 10_000]), rng.choice([U64, 7]), rng.choice([0, 0, 100])
    if rng.random() < 0.05:
        pool[5] = pool[0]
    return tuple(pool)


def _canon_dlmm(rng):
    pool = list(_random_dlmm(rng))
    pool[1] = rng.choice([pool[1], 0, 65_535])
    pool[4] = pool[14] + rng.choice([0, 5, 29, 30, 100, 599, 600, 10**6, -1])
    pool[8], pool[9], pool[11] = rng.choice([5_000, 0, 10_000, 10_001]), rng.choice([0, 40_000, 2**32 - 1]), rng.choice([0, 30_000, 2**32 - 1])
    bins = [(i, rng.choice([p, 1, rng.randint(1, 1 << 100)]) if len(pool[2]) == 1 else p, x, rng.choice([y, U64])) for i, p, x, y in pool[2]]
    if rng.random() < 0.05:
        bins.reverse()
    pool[2] = tuple(bins)
    return tuple(pool)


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


@rust
def test_rust_and_python_agree_on_every_quote_and_refusal():
    core, rng = CB._core, random.Random(270)
    answered = {"cpmm": 0, "clmm": 0, "dlmm": 0, "prescreen": 0}
    for _ in range(4_000):
        amount = rng.choice([0, 1, rng.randint(0, 10**6), rng.randint(0, U64), U64, rng.randint(0, 10**12)])
        answered["cpmm"] += _same(core.solana_cpmm_quote, CB._cpmm_quote_py, amount, _canon_cpmm(rng)) is not ValueError
        answered["clmm"] += _same(core.solana_clmm_quote, CB._clmm_quote_py, amount, _canon_clmm(rng)) is not ValueError
        answered["dlmm"] += _same(core.solana_dlmm_quote, CB._dlmm_quote_py, amount, _canon_dlmm(rng)) is not ValueError
        hops = tuple((rng.choice([Q, rng.randint(1, 1 << 66), 0, 2**128 - 1]), rng.choice([0, 25, 9_999]), rng.choice([10_000, 0, 1]))
                     for _ in range(rng.randint(1, 5)))
        answered["prescreen"] += _same(core.solana_cycle_prescreen, CB._prescreen_py, hops) is not ValueError
    assert min(answered["cpmm"], answered["clmm"], answered["dlmm"]) > 800 and answered["prescreen"] > 50, answered


@rust
def test_rust_and_python_agree_on_the_cycle_borrow():
    core, rng = CB._core, random.Random(271)
    for k in range(60):
        hops = []
        for _ in range(rng.randint(2, 4)):
            kind = rng.choice(["cpmm", "cpmm", "clmm", "dlmm"])
            if kind == "cpmm":
                pool = (rng.randint(10**4, 10**12), rng.randint(10**4, 10**12), rng.choice([0, 25, 30]), 10_000, rng.random() < 0.2,
                        rng.choice([0, 0, 0, 50]), U64, 0, U64)
            elif kind == "clmm":
                pool = _random_clmm(rng)
            else:
                pool = _random_dlmm(rng)
            hops.append((kind, pool))
        args = (tuple(hops), rng.choice([0, 9, 30]), 10_000, rng.choice([0, 0, 2_500, 10_000]), rng.choice([0, 1, 1_000]),
                rng.choice([10**3, 10**6, 10**12, U64]))
        _same(core.solana_optimal_cycle_borrow, CB._optimal_borrow_py, *args)
    hops = tuple(CB._hop(h) for h in _mixed_hops())
    assert core.solana_optimal_cycle_borrow(hops, 9, 10_000, 0, 0, 6_000) == CB._optimal_borrow_py(hops, 9, 10_000, 0, 0, 6_000)
    two = tuple(CB._hop(h) for h in (cpmm_hop(10**12, 2 * 10**12), cpmm_hop(10**12, 55 * 10**10, fee_on_output=True)))
    for referral in (0, 2_500):
        got = core.solana_optimal_cycle_borrow(two, 9, 10_000, referral, 0, U64)
        assert got == CB._optimal_borrow_py(two, 9, 10_000, referral, 0, U64) and got[5] is not None


def _integer_positions():
    """(function name, a valid call, a way to put a value at each integer position)."""
    cp = [10_000, 10_000, 30, 10_000, False, 0, U64, 0, U64]
    cl = [Q, Q, [[Q + 10, 1]], False, 0, MAX_S, [0, 0], 0, U64, 0, U64]
    dl = [0, 1, [[0, Q, 0, 1_000]], True, 1_000, 10_000, 30, 600, 5_000, 0, 350_000, 0, 0, 0, 1_000, 0, U64, 0, U64]
    out = []
    for i in [k for k in range(9) if k != 4]:
        out.append(("solana_cpmm_quote", lambda v, i=i: (1_000, [v if j == i else x for j, x in enumerate(cp)])))
    out.append(("solana_cpmm_quote", lambda v: (v, cp)))
    out.append(("solana_clmm_quote", lambda v: (v, cl)))
    out.append(("solana_dlmm_quote", lambda v: (v, dl)))
    for i in [k for k in range(11) if k not in (2, 3, 6)]:
        out.append(("solana_clmm_quote", lambda v, i=i: (1_000, [v if j == i else x for j, x in enumerate(cl)])))
    for i in range(2):
        out.append(("solana_clmm_quote", lambda v, i=i: (1_000, cl[:2] + [[[v if j == i else x for j, x in enumerate(cl[2][0])]]] + cl[3:])))
    out.append(("solana_clmm_quote", lambda v: (1_000, cl[:6] + [[0, v]] + cl[7:])))
    for i in [k for k in range(19) if k not in (2, 3)]:
        out.append(("solana_dlmm_quote", lambda v, i=i: (100, [v if j == i else x for j, x in enumerate(dl)])))
    for i in range(4):
        out.append(("solana_dlmm_quote", lambda v, i=i: (100, dl[:2] + [[[v if j == i else x for j, x in enumerate(dl[2][0])]]] + dl[3:])))
    for i in range(3):
        out.append(("solana_cycle_prescreen", lambda v, i=i: ([[v if j == i else x for j, x in enumerate([Q, 0, 1])], [Q, 0, 1]],)))
    hops = [["cpmm", cp], ["cpmm", cp]]
    for i in range(5):
        out.append(("solana_optimal_cycle_borrow", lambda v, i=i: (hops, *[v if j == i else x for j, x in enumerate([0, 1, 0, 0, 10])])))
    out.append(("solana_optimal_cycle_borrow", lambda v: ([["cpmm", [v] + cp[1:]], ["cpmm", cp]], 0, 1, 0, 0, 10)))
    return out


@rust
def test_the_compiled_kernels_refuse_a_bool_where_an_integer_belongs():
    """A direct call with a bool, Python's or numpy's, in any integer position is a TypeError, as the bridge refuses it: numpy's bool
    has an __index__ and would read as 1 or 0 where Python's is already refused."""
    core = CB._core
    positions = _integer_positions()
    assert len(positions) == 52
    def outcome(fn, args):
        try:
            return fn(*args)
        except (TypeError, ValueError, OverflowError) as e:
            return type(e)

    for name, place in positions:
        fn = getattr(core, name)
        with_int = outcome(fn, place(1))
        assert with_int is not TypeError, name                         # an int there is a number (an answer or a value refusal) ...
        assert outcome(fn, place(np.int64(1))) == with_int == outcome(fn, place(HostileInt(1)))   # ... numpy's and subclasses too
        for flag in (True, False, np.True_, np.False_):
            assert outcome(fn, place(flag)) is TypeError, (name, flag)
        for bad in (1.0, "1", None, BrokenIndex(ValueError("x")), BrokenIndex(RuntimeError("x"))):
            with pytest.raises(Exception):
                fn(*place(bad))


@rust
def test_the_compiled_kernels_take_flags_only_as_bools():
    core = CB._core
    cp = (10_000, 10_000, 30, 10_000, False, 0, U64, 0, U64)
    for flag in (True, np.True_, False, np.False_):
        core.solana_cpmm_quote(1_000, cp[:4] + (flag,) + cp[5:])
    for bad in (1, 0, np.int64(1), "x", None, 1.0):
        with pytest.raises(TypeError):
            core.solana_cpmm_quote(1_000, cp[:4] + (bad,) + cp[5:])
    for bad in ("ticks", None, 5):
        with pytest.raises(TypeError):
            core.solana_clmm_quote(1_000, (Q, Q, bad, False, 0, MAX_S, (), 0, U64, 0, U64))
    with pytest.raises(ValueError):
        core.solana_optimal_cycle_borrow([("orca", cp), ("cpmm", cp)], 0, 1, 0, 0, 1)
    assert core.solana_amm_contract() == CB.solana_amm_contract()


@rust
def test_the_compiled_kernels_read_only_tuples_and_lists_and_check_the_length_first():
    """Review finding: pybind `items` extracted any sequence into a Vec before checking its length."""
    core = CB._core
    cl = (Q, Q, (), False, 0, MAX_S, (), 0, U64, 0, U64)
    for bad in (b"\x01\x00\x01", bytearray(b"\x01\x00\x01"), memoryview(b"\x01\x00\x01"), np.array([1, 0, 1]), range(3), "abc", None, 5):
        with pytest.raises(TypeError):
            core.solana_cycle_prescreen(bad)
        with pytest.raises(TypeError):
            core.solana_cycle_prescreen([bad, (Q, 0, 1)])
        with pytest.raises(TypeError):
            core.solana_clmm_quote(1_000, cl[:2] + (bad,) + cl[3:])
        with pytest.raises(TypeError):
            core.solana_clmm_quote(1_000, bad)
    big = [(Q, 0, 1)] * 500_000
    for call in (lambda: core.solana_cycle_prescreen(big), lambda: core.solana_clmm_quote(1_000, cl[:2] + (big,) + cl[3:]),
                 lambda: core.solana_optimal_cycle_borrow(big, 0, 1, 0, 0, 10), lambda: core.solana_clmm_quote(1_000, cl + (0,) * 500_000)):
        t0 = time.perf_counter()
        with pytest.raises(ValueError):
            call()
        assert time.perf_counter() - t0 < 0.01
    # a tuple subclass is still a tuple (as for the bridge's isinstance check)
    from collections import namedtuple
    Hop = namedtuple("Hop", "price fee_num fee_den")
    assert core.solana_cycle_prescreen([Hop(Q, 0, 1), Hop(Q, 0, 1)]) == (False, Q)


@rust
def test_rust_and_python_agree_on_gaps_and_on_drifting_searches():
    core = CB._core
    for a_to_b in (False, True):
        sign = -1 if a_to_b else 1
        for ticks in ([(Q + sign * 100, -sign * Q), (Q + sign * 200, sign * Q)], [(Q + sign * 100, sign * Q)], [(Q + sign * 100, 5)]):
            for liquidity in (0, Q):
                pool = CB._clmm_pool(Q, liquidity, ticks, a_to_b, 3_000, MIN_S if a_to_b else MAX_S, segment_fee_ppm=[500, 999_999, 3_000][:len(ticks) + 1])
                for amount in (0, 1, 1_000, 10**9):
                    _same(core.solana_clmm_quote, CB._clmm_quote_py, amount, pool)
    for name, hops in DEEP_CYCLES.items():
        canon = tuple(CB._hop(h) for h in hops)
        for hi in (8_088_119_724_573_015_171, 3_181_180_923_264_648_635, U64):
            got = core.solana_optimal_cycle_borrow(canon, 9, 10_000, 0, 0, hi)
            assert got == CB._optimal_borrow_py(canon, 9, 10_000, 0, 0, hi) and got[4] < 200, (name, hi, got)


@rust
def test_rust_and_python_agree_on_step_clamp_regressions():
    core = CB._core
    transfer = tuple(CB._hop(h) for h in (cpmm_hop(10**12, 10**15, 0, 1, transfer_fee_in_bps=1), cpmm_hop(10**12, 10**12, 0, 1)))
    for hi in (6, 8, 11):
        got = core.solana_optimal_cycle_borrow(transfer, 0, 1, 0, 0, hi)
        assert got == CB._optimal_borrow_py(transfer, 0, 1, 0, 0, hi) and got[0] == hi and got[5] is None
    for peak in (571_411, 571_412, 571_415):
        canon = tuple(CB._hop(h) for h in _dlmm_cpmm_interior_hops(peak))
        got = core.solana_optimal_cycle_borrow(canon, 0, 1, 0, 0, 1_000_000)
        assert got == CB._optimal_borrow_py(canon, 0, 1, 0, 0, 1_000_000) and got[0] == peak and got[5] is None
    for peak in (8, 11):
        canon = tuple(CB._hop(h) for h in _dlmm_cpmm_exhaustion_hops(peak))
        got = core.solana_optimal_cycle_borrow(canon, 0, 1, 0, 0, 1_000_000)
        assert got == CB._optimal_borrow_py(canon, 0, 1, 0, 0, 1_000_000) and got[0] == peak and got[5] is None


def _four_hop_cycle():
    clmm_ticks = tuple((Q - k * (Q // 1_000_000), 10**14 * (1 if k % 2 else -1)) for k in range(1, 41))
    bins = tuple((-k, Q * (10_000 - 10 * k) // 10_000, 0, 5 * 10**9) for k in range(14))
    return (("cpmm", (8 * 10**11, 10**12, 25, 10_000, False, 0, U64, 0, U64)),
            ("clmm", (Q, 4 * 10**15, clmm_ticks, True, 3_000, MIN_S, (), 0, U64, 0, U64)),
            ("dlmm", (0, 10, bins, True, 1_000_100, 10_000, 30, 600, 5_000, 40_000, 350_000, 20_000, 0, 2, 1_000_000, 0, U64, 0, U64)),
            ("cpmm", (10**12, 10**12, 30, 10_000, True, 0, U64, 0, U64)))


@rust
def test_rust_prices_a_four_hop_cycle_in_well_under_a_millisecond(capsys):
    """A CPMM -> CLMM (40 ticks, a dozen crossed at the optimum) -> DLMM (14 bins) -> CPMM cycle, its best borrow searched over
    [0, 10^12] and over the whole u64 range, FFI and tuple parsing included. The target is p99 < 1 ms per cycle."""
    core, hops = CB._core, _four_hop_cycle()
    report = {}
    for hi in (10**12, U64):
        r = core.solana_optimal_cycle_borrow(hops, 9, 10_000, 0, 0, hi)
        assert r == CB._optimal_borrow_py(hops, 9, 10_000, 0, 0, hi) and r[3] > 0
        times = []
        for _ in range(500):
            t = time.perf_counter_ns()
            core.solana_optimal_cycle_borrow(hops, 9, 10_000, 0, 0, hi)
            times.append(time.perf_counter_ns() - t)
        times.sort()
        report[hi] = (r[4], times[len(times) // 2] / 1e3, times[int(len(times) * 0.99)] / 1e3)
    with capsys.disabled():
        for hi, (evals, p50, p99) in report.items():
            print(f"\n  four-hop cycle, borrow range [0, {hi}]: {evals} evaluations, Rust p50 {p50:.0f} us, p99 {p99:.0f} us")
    assert all(p99 < 1_000 for _, _, p99 in report.values()), report
