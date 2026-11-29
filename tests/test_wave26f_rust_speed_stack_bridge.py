"""Wave 26-F: the speed-stack kernels (Meme Shield bitmask, Jito bundle EV, Hyperliquid ALO maker price) in apex/core_bridge.py and
rust/apex-core/src/speed_stack.rs.

What is proved, and where:
  * the Python twin of each kernel gives the golden answers, refuses what it must, and keeps its invariants over random inputs
    (always runs: no compiled module needed);
  * the Rust and the Python cannot drift: every threshold in speed_stack.rs is read out of the source here and compared with the
    bridge's, and the Rust source holds no floating-point type (always runs);
  * the bridge dispatches to a kernel only when the build registers it, carries the same whole contract (thresholds, bits, ALO
    precision limits, version), and is not switched off, and falls back to the Python on any failure of the Rust (a stand-in
    module, so it always runs);
  * with a compiled apex_core that registers the kernels, the Rust gives the Python's answer on random and hostile inputs (skipped
    otherwise, as in tests/test_core_bridge.py: `cargo test` in rust/apex-core carries the same golden vectors).
Nothing here sends an order, reads a key or opens a connection.
"""
from __future__ import annotations

import ast
import random
import re
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest

from apex import core_bridge as CB

ROOT = Path(__file__).resolve().parents[1]
RUST_SRC = ROOT / "rust" / "apex-core" / "src" / "speed_stack.rs"
LIB_RS = ROOT / "rust" / "apex-core" / "src" / "lib.rs"
BRIDGE_SRC = ROOT / "apex" / "core_bridge.py"

I128_MIN, I128_MAX = -(1 << 127), (1 << 127) - 1
INVALID = CB.JITO_EV_INVALID
ALL_NINE = (CB.FAIL_MINT_AUTHORITY_LIVE | CB.FAIL_FREEZE_AUTHORITY_LIVE | CB.FAIL_LP_UNSECURED | CB.FAIL_TOP10_CONCENTRATION
            | CB.FAIL_DEV_HOLD | CB.FAIL_BUNDLER_SHARE | CB.FAIL_LIQUIDITY_LOW | CB.FAIL_TAX_HIGH | CB.FAIL_HONEYPOT | CB.FAIL_WASH)


def registered() -> bool:
    """A compiled apex_core that registers every kernel with this file's thresholds (whatever APEX_RUST_CORE says right now)."""
    core = CB._core
    return core is not None and all(hasattr(core, n) for n in CB.SPEED_STACK_KERNELS.values()) and CB._contract_matches(core)


rust = pytest.mark.skipif(not registered(), reason="apex_core with the speed-stack kernels is not built here")


@pytest.fixture(autouse=True)
def python_twin(monkeypatch):
    """Every test below runs the Python twin unless it asks for `engine`: the answers must not depend on a build."""
    monkeypatch.setenv(CB.SWITCH, "0")


@pytest.fixture(params=["python", "rust"])
def engine(request, monkeypatch, python_twin):
    """The same vectors through the Python twin and through the compiled kernels (skipped when this build has none)."""
    if request.param == "rust":
        if not registered():
            pytest.skip("apex_core with the speed-stack kernels is not built here")
        monkeypatch.setenv(CB.SWITCH, "1")
    return request.param


# ------------------------------------------------------------------------------------------------ Rust source
def _rust_code() -> str:
    """speed_stack.rs without comments and string literals."""
    text = re.sub(r'"(?:\\.|[^"\\])*"', '""', RUST_SRC.read_text(encoding="utf-8"))
    return re.sub(r"//[^\n]*|/\*.*?\*/", "", text, flags=re.S)


def _rust_consts() -> dict:
    out = {}
    for name, ty, expr in re.findall(r"pub const (\w+): (\w+) = ([^;]+);", _rust_code()):
        expr = expr.replace("_", "").strip()
        shift = re.fullmatch(r"1 << (\d+)", expr)
        out[name] = (1 << int(shift[1])) if shift else int(expr) if re.fullmatch(r"\d+", expr) else expr
    return out


def _rust_contract_fields() -> list:
    """The field names speed_stack.rs `contract()` lists, in its order (read with the strings kept)."""
    text = re.sub(r"//[^\n]*", "", RUST_SRC.read_text(encoding="utf-8"))
    body = text[text.index("pub fn contract() -> String {"):]
    return re.findall(r'\("([A-Z0-9_]+)", [^)]*\)', body[:body.index("];")])


def test_every_threshold_and_bit_matches_the_rust_source():
    consts = _rust_consts()
    listed = _rust_contract_fields()
    assert listed == list(CB._CONTRACT_FIELDS) and len(listed) == 20
    for name in listed:
        want = I128_MIN if consts[name] == "i128::MIN" else consts[name]
        assert want == getattr(CB, name), name
    assert consts["CONTRACT_VERSION"] == CB.SPEED_STACK_CONTRACT_VERSION
    assert CB.speed_stack_contract().startswith(f"speed_stack/{consts['CONTRACT_VERSION']};MAX_TOP10_BPS=3000;")
    assert CB._I64_DIGITS == len(str(2**63 - 1)) and re.search(r"const MAX_PRICE_DIGITS: u32 = 19;", _rust_code())


def test_rust_kernels_hold_no_floating_point_and_are_exported():
    code = _rust_code()
    assert not re.search(r"\bf(32|64)\b|\b\d+\.\d+(e[+-]?\d+)?\b", code), "speed_stack.rs must be integer-only"
    assert re.search(r"^pub mod speed_stack;$", LIB_RS.read_text(encoding="utf-8"), flags=re.M)
    for name in ("eval_meme_shield_bitmask", "eval_jito_ev_lamports", "hl_alo_maker_price_str"):
        assert f"pub fn {name}(" in code
    assert not re.search(r"\bunsafe\b", code) and "std::net" not in code and "std::fs" not in code


def test_py_rs_registers_the_speed_stack_kernels():
    """Without this call the kernels are compiled but never reach Python, and the bridge silently keeps using its twin."""
    py_rs = (ROOT / "rust" / "apex-core" / "src" / "py.rs").read_text(encoding="utf-8")
    assert "crate::speed_stack::pybind::register(m)?;" in py_rs
    code = _rust_code()
    for name in ("eval_meme_shield_bitmask", "eval_jito_ev_lamports", "hl_alo_maker_price_str", "speed_stack_contract"):
        assert f"wrap_pyfunction!({name}, m)" in code, name


def test_bridge_stays_stdlib_numpy_pandas_at_module_level():
    tree = ast.parse(BRIDGE_SRC.read_text(encoding="utf-8"))
    imported = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "no package-relative import at module level (research modules are imported lazily)"
            imported.add((node.module or "").split(".")[0])
        elif isinstance(node, ast.Try):                      # the optional apex_core import
            imported |= {a.name.split(".")[0] for n in node.body if isinstance(n, ast.Import) for a in n.names}
    assert imported <= {"__future__", "json", "math", "operator", "os", "re", "sys", "time", "decimal", "pathlib", "typing", "numpy", "pandas", "apex_core"}, imported
    assert "ccxt" not in imported and "requests" not in imported


# ------------------------------------------------------------------------------------------------ Meme Shield
def meme(*, m=True, f=True, lp=True, top10=1_200, dev=500, bundler=0, liq=5_000_000, tax=0, honey=False, wash=False):
    return CB.fast_meme_shield_eval(m, f, lp, top10, dev, bundler, liq, tax, honey, wash)


def test_meme_shield_clean_launch_and_exact_thresholds(engine):
    assert meme() == (True, 0)
    # equal to a limit passes; the liquidity floor is met by reaching it
    assert meme(top10=3_000, dev=2_000, bundler=1_000, liq=100_000, tax=500) == (True, 0)
    assert meme(liq=2**64 - 1) == (True, 0)


@pytest.mark.parametrize("kwargs, bit", [
    ({"m": False}, CB.FAIL_MINT_AUTHORITY_LIVE), ({"f": False}, CB.FAIL_FREEZE_AUTHORITY_LIVE), ({"lp": False}, CB.FAIL_LP_UNSECURED),
    ({"top10": 3_001}, CB.FAIL_TOP10_CONCENTRATION), ({"dev": 2_001}, CB.FAIL_DEV_HOLD), ({"bundler": 1_001}, CB.FAIL_BUNDLER_SHARE),
    ({"liq": 99_999}, CB.FAIL_LIQUIDITY_LOW), ({"liq": 0}, CB.FAIL_LIQUIDITY_LOW), ({"tax": 501}, CB.FAIL_TAX_HIGH),
    ({"honey": True}, CB.FAIL_HONEYPOT), ({"wash": True}, CB.FAIL_WASH),
    ({"top10": 10_000}, CB.FAIL_TOP10_CONCENTRATION),               # exactly 100 %: a high reading, not a bad one
])
def test_meme_shield_one_bit_per_reason(engine, kwargs, bit):
    assert meme(**kwargs) == (False, bit)


def test_meme_shield_lists_every_reason(engine):
    assert meme(m=False, f=False, lp=False, top10=9_999, dev=9_999, bundler=9_999, liq=0, tax=9_999, honey=True, wash=True) == (False, ALL_NINE)
    assert meme(m=False, f=False, lp=False, top10=9_999, dev=9_999, bundler=9_999, liq=0, tax=10_001, honey=True, wash=True) == (
        False, ALL_NINE | CB.FAIL_INVALID_INPUT)


def test_meme_shield_passed_is_exactly_an_empty_mask(engine):
    for bits in range(1 << 10):
        on = [bool(bits >> i & 1) for i in range(10)]
        passed, mask = meme(m=on[0], f=on[1], lp=on[2], top10=3_001 if on[3] else 3_000, dev=2_001 if on[4] else 2_000,
                            bundler=1_001 if on[5] else 1_000, liq=99_999 if on[6] else 100_000, tax=501 if on[7] else 500, honey=on[8], wash=on[9])
        want = (not on[0]) | (not on[1]) << 1 | (not on[2]) << 2 | on[3] << 3 | on[4] << 4 | on[5] << 5 | on[6] << 6 | on[7] << 7 | on[8] << 8 | on[9] << 9
        assert (passed, mask) == (mask == 0, want), bin(bits)


@pytest.mark.parametrize("field", ["top10", "dev", "bundler", "tax"])
def test_meme_shield_a_share_over_100_percent_is_a_bad_reading(engine, field):
    for v in (10_001, 2**32 - 1):
        passed, mask = meme(**{field: v})
        assert not passed and mask & CB.FAIL_INVALID_INPUT


@pytest.mark.parametrize("field, bad", [(f, b) for f in ("top10", "dev", "bundler", "tax", "liq") for b in
                                         (True, np.True_, np.False_, 1.0, -1, "5", None, 2**64, Decimal(5), *(() if f == "liq" else (2**32,)))])
def test_meme_shield_refuses_a_value_that_is_not_an_int_in_range(engine, field, bad):
    assert meme(**{field: bad}) == (False, CB.FAIL_INVALID_INPUT)


@pytest.mark.parametrize("bad", [1, 0, "yes", None, 1.0])
@pytest.mark.parametrize("field", ["m", "f", "lp", "honey", "wash"])
def test_meme_shield_refuses_a_flag_that_is_not_a_bool(engine, field, bad):
    assert meme(**{field: bad}) == (False, CB.FAIL_INVALID_INPUT)


def test_meme_shield_takes_numpy_scalars(engine):
    np = pytest.importorskip("numpy")
    assert CB.fast_meme_shield_eval(np.True_, np.True_, np.True_, np.int64(1_200), np.uint32(500), np.int64(0), np.uint64(5_000_000), np.int64(0),
                                    np.False_, np.False_) == (True, 0)


# ------------------------------------------------------------------------------------------------ Jito EV
def jito(gross, tip=0, prio=0, base=0, floor=0):
    return CB.fast_jito_ev_lamports(gross, tip, prio, base, floor)


def test_jito_ev_golden_vectors(engine):
    assert jito(10_000_000, 1_000_000, 200_000, 5_000, 8_794_999) == (True, 8_795_000)
    assert jito(10_000_000, 1_000_000, 200_000, 5_000, 8_795_000) == (False, 8_795_000)       # strictly above the floor
    assert jito(10_000_000, 1_000_000, 200_000, 5_000, 8_795_001) == (False, 8_795_000)
    assert jito(1_000, 500, 400, 100, 0) == (False, 0)                                        # a floor of zero still wants a profit
    assert jito(1_001, 500, 400, 100, 0) == (True, 1)
    assert jito(-5) == (False, -5)                                                            # a losing bundle reports its loss
    assert jito(100, 300) == (False, -200)


def test_jito_ev_refuses_negative_costs_and_overflow(engine):
    for args in [(1_000, -1, 0, 0, 0), (1_000, 0, -1, 0, 0), (1_000, 0, 0, -1, 0), (1_000, 0, 0, 0, -1), (1_000, I128_MIN, 0, 0, 0)]:
        assert CB.fast_jito_ev_lamports(*args) == (False, INVALID), args
    assert jito(I128_MIN, 1) == (False, INVALID)
    assert jito(I128_MIN) == (False, INVALID)                                                 # a net of exactly i128::MIN is not reportable
    assert jito(I128_MIN + 1, 1) == (False, INVALID)
    assert jito(I128_MIN + 2, 1) == (False, I128_MIN + 1)
    assert jito(I128_MAX, 1, 1, 1) == (True, I128_MAX - 3)
    assert jito(I128_MAX, floor=I128_MAX) == (False, I128_MAX)


@pytest.mark.parametrize("bad", [True, np.True_, np.False_, 1.0, "5", None, Decimal(5), I128_MAX + 1, I128_MIN - 1, 2**200])
def test_jito_ev_refuses_a_value_that_is_not_an_int_in_range(engine, bad):
    for i in range(5):
        args = [1_000, 1, 1, 1, 0]
        args[i] = bad
        assert CB.fast_jito_ev_lamports(*args) == (False, INVALID), (i, bad)


def test_jito_ev_matches_unbounded_integer_arithmetic_on_random_inputs(engine):
    rng = random.Random(26)
    for _ in range(3000):
        mag = rng.choice([10**3, 10**9, 10**18, 2**100, 2**126])
        gross, tip, prio, base, floor = rng.randint(-mag, mag), rng.randint(0, mag), rng.randint(0, mag), rng.randint(0, mag), rng.randint(0, mag)
        net = gross - tip - prio - base
        want = (False, INVALID) if net <= I128_MIN else (net > floor, net)
        assert CB.fast_jito_ev_lamports(gross, tip, prio, base, floor) == want


# ------------------------------------------------------------------------------------------------ ALO maker price
def alo(bid, ask, buy, tick, sig=5, dec=6):
    return CB.fast_hl_alo_maker_price(bid, ask, buy, tick, sig, dec)


# (bid, ask, is_buy, tick, sig_figs, max_decimals, expected): the same table as speed_stack.rs's tests
ALO_GOLDEN = [
    ("97123.5", "97124", True, "0.1", 5, 1, "97123"),
    ("97123", "97124", True, "1", 5, 1, "97123"),
    ("97123", "97124", False, "1", 5, 1, "97124"),
    ("0.123456", "0.123457", True, "0.000001", 5, 6, "0.12345"),
    ("0.12345", "0.12346", True, "0.00001", 5, 6, "0.12345"),
    ("0.12345", "0.12346", False, "0.00001", 5, 6, "0.12346"),
    ("100.123", "100.126", True, "0.01", 5, 6, "100.12"),
    ("100.123", "100.126", False, "0.01", 5, 6, "100.13"),
    ("1.23456", "1.23466", True, "0.00001", 5, 6, "1.2345"),
    ("1.23451", "1.23456", False, "0.00001", 5, 6, "1.2346"),
    ("123456.7", "123458.2", True, "0.1", 5, 1, "123456"),
    ("123456.7", "123458.2", False, "0.1", 5, 1, "123459"),
    ("9.99991", "9.99996", False, "0.00001", 5, 6, "10"),
    ("1e-5", "2e-5", True, "1e-5", 5, 8, "0.00001"),
    (" 5.0 ", "5.50", False, "0.5", 5, 1, "5.5"),
    ("100.3", "100.9", True, "0.5", 5, 6, "100"),
    ("100.3", "100.9", False, "0.5", 5, 6, "101"),
    ("10.3", "10.9", True, "0.25", 5, 1, "10"),
    ("10.3", "10.9", False, "0.25", 5, 1, "11"),
    # review finding: a tick of 0.99 with whole-number prices means multiples of 99, a hundred ticks below the touch
    ("197.5", "198", True, "0.99", 5, 0, "99"),
    ("197.5", "198", False, "0.99", 5, 0, "198"),
    ("500.2", "500.5", True, "0.97", 5, 0, "485"),
    ("500.2", "500.5", False, "0.97", 5, 0, "582"),
    ("1.5", "2", False, "0.99", 5, 0, "99"),
    ("99", "99.5", False, "7", 5, 6, "105"),                  # the next valid price above is a digit longer
    ("99", "99.5", True, "7", 5, 6, "98"),
]


@pytest.mark.parametrize("bid, ask, buy, tick, sig, dec, want", ALO_GOLDEN)
def test_alo_golden_vectors(engine, bid, ask, buy, tick, sig, dec, want):
    assert alo(bid, ask, buy, tick, sig, dec) == want


def test_alo_takes_decimal_and_int_prices(engine):
    assert alo(Decimal("97123.5"), 97124, True, Decimal("0.1"), 5, 1) == "97123"
    assert alo(Decimal("1E-7"), Decimal("2E-7"), True, Decimal("1E-7"), 5, 8) == "0.0000001"
    assert alo(97123, 97124, False, 1, 5, 1) == "97124"


@pytest.mark.parametrize("bid, ask", [("100", "100"), ("101", "100"), ("0.00000001", "0.00000001")])
@pytest.mark.parametrize("buy", [True, False])
def test_alo_refuses_a_locked_or_crossed_book(engine, bid, ask, buy):
    with pytest.raises(ValueError):
        alo(bid, ask, buy, "0.00000001")


@pytest.mark.parametrize("bad", ["", " ", "abc", "NaN", "nan", "Inf", "-Infinity", "1_0", "1.2.3", "0", "-1", "-0", "0.000000001", "1e400", "1e-401",
                                 "9999999999999", "92233720369", "９", "1,5", "0x10", "1e", "e5", ".", "+", "1 2"])
def test_alo_refuses_any_price_it_cannot_hold_exactly(engine, bad):
    with pytest.raises(ValueError):
        alo(bad, "100", True, "1")
    with pytest.raises(ValueError):
        alo("1", bad, False, "1")
    with pytest.raises(ValueError):
        alo("1", "100", True, bad)


@pytest.mark.parametrize("bad", [0.1, None, True, b"1", [1], Decimal("NaN"), Decimal("Infinity")])
def test_alo_refuses_prices_of_the_wrong_type(engine, bad):
    with pytest.raises(ValueError):
        alo(bad, "100", True, "1")


@pytest.mark.parametrize("buy", [1, 0, "yes", None, 1.0])
def test_alo_refuses_a_side_that_is_not_a_bool(engine, buy):
    with pytest.raises(ValueError):
        alo("1", "2", buy, "1")


@pytest.mark.parametrize("sig, dec", [(0, 6), (37, 6), (-1, 6), (5, 9), (5, -1), (True, 6), (5, True), (5.0, 6), ("5", 6), (2**32, 6), (5, 2**32)])
def test_alo_refuses_rules_out_of_range(engine, sig, dec):
    with pytest.raises(ValueError):
        alo("1", "2", True, "1", sig, dec)


def test_alo_refuses_what_the_rules_leave_no_price_for(engine):
    with pytest.raises(ValueError):
        alo("0.5", "0.9", True, "1")                      # the touch is below the tick: nothing positive to post
    with pytest.raises(ValueError):
        alo("0.00000001", "0.00000002", True, "0.00000001", 5, 0)       # below one whole unit at zero decimals
    with pytest.raises(ValueError):
        CB.fast_hl_alo_maker_price("0.00000001", "92233720368.54775807", False, "92233720368.54775806", 36, 8)    # snaps out of the fixed point


def _valid(price: str, tick: str, sig: int, dec: int) -> bool:
    p, t = Decimal(price), Decimal(tick)
    figures = len(p.normalize().as_tuple().digits)
    return p > 0 and p % t == 0 and -p.normalize().as_tuple().exponent <= dec and (p == p.to_integral_value() or figures <= sig)


def test_alo_random_books_never_cross_sit_on_every_grid_and_are_stable(engine):
    rng = random.Random(262626)
    answered = 0
    for _ in range(4000):
        decimals = rng.randint(0, 8)
        tick = Decimal(rng.randint(1, 99)) * Decimal(10) ** -rng.randint(0, 8)
        bid = Decimal(rng.randint(1, 10**rng.randint(1, 12))) / Decimal(10**rng.randint(0, 8))
        ask = bid + Decimal(rng.randint(1, 10**rng.randint(0, 4))) / Decimal(10**8)
        if not (0 < bid < ask < Decimal(10) ** 11) or bid.as_tuple().exponent < -8 or ask.as_tuple().exponent < -8:
            continue
        sig, buy = rng.randint(1, 8), rng.random() < 0.5
        text = lambda d: format(d, "f")
        try:
            price = alo(text(bid), text(ask), buy, text(tick), sig, decimals)
        except ValueError:
            continue
        answered += 1
        p = Decimal(price)
        assert (p <= bid and p < ask) if buy else (p >= ask and p > bid), (bid, ask, buy, price)
        assert _valid(price, text(tick), sig, decimals), (bid, ask, buy, tick, sig, decimals, price)
        # a price it returns is a price it keeps: a book whose touch is that price does not move it
        if buy:
            assert alo(price, text(p + (ask - bid)), True, text(tick), sig, decimals) == price
        else:
            assert alo(text(max(p - (ask - bid), Decimal("0.00000001"))), price, False, text(tick), sig, decimals) == price
    assert answered > 1500


def test_alo_with_the_venue_rule_answers_a_price_ccxt_accepts(engine):
    for sz_decimals in range(0, 6):
        decimals = 6 - sz_decimals
        tick = format(Decimal(10) ** -decimals, "f")
        rng = random.Random(sz_decimals)
        for _ in range(300):
            bid = Decimal(rng.randint(1_000, 10**rng.randint(4, 9))) / Decimal(10**rng.randint(0, 4))
            ask = bid + Decimal(rng.randint(1, 50)) / Decimal(10**8) * 10**rng.randint(0, 4)
            buy = rng.random() < 0.5
            try:
                price = alo(format(bid, "f"), format(ask, "f"), buy, tick, 5, decimals)
            except ValueError:
                continue
            # the venue's own rule: whatever the answer is, rounding it again with ccxt's arithmetic must not move it
            assert CB.price_to_precision_str(price, sz_decimals) == price, (bid, ask, buy, sz_decimals, price)


# ------------------------------------------------------------------------------------------------ dispatch
class FakeCore:
    """Stands in for apex_core: records what it was asked and answers a marker no Python kernel would."""

    def __init__(self, contract=None, register=("eval_meme_shield_bitmask", "eval_jito_ev_lamports", "hl_alo_maker_price_str"), explode=False):
        self.calls, self._explode = [], explode
        self._contract = CB.speed_stack_contract() if contract is None else contract
        for name in register:
            setattr(self, name, getattr(self, "_" + name))
        if contract != "none":
            self.speed_stack_contract = lambda: self._contract

    def version(self):
        return "fake"

    def _eval_meme_shield_bitmask(self, *a):
        self.calls.append(("meme", a))
        if self._explode:
            raise OverflowError("boom")
        return True, 0

    def _eval_jito_ev_lamports(self, *a):
        self.calls.append(("jito", a))
        if self._explode:
            raise OverflowError("boom")
        return True, 777

    def _hl_alo_maker_price_str(self, *a):
        self.calls.append(("alo", a))
        if self._explode:
            raise ValueError("boom")
        return "123"


MEME_ARGS = (True, True, False, 100, 100, 100, 5_000_000, 0, False, False)       # the real answer: LP unsecured -> (False, 4)


def test_dispatch_goes_to_rust_only_when_registered_matching_and_switched_on(monkeypatch):
    fake = FakeCore()
    monkeypatch.setattr(CB, "_core", fake)
    monkeypatch.setenv(CB.SWITCH, "1")
    assert CB.fast_meme_shield_eval(*MEME_ARGS) == (True, 0)                   # Rust's marker, not the Python's (False, 4)
    assert CB.fast_jito_ev_lamports(1_000, 1, 1, 1, 0) == (True, 777)
    assert CB.fast_hl_alo_maker_price("1", "2", True, "1", 5, 6) == "123"
    assert [c[0] for c in fake.calls] == ["meme", "jito", "alo"]
    # the kernels get what the Python validated: ints, bools, and the text for the Rust to parse
    assert fake.calls[0][1] == MEME_ARGS and fake.calls[2][1] == ("1", "2", True, "1", 5, 6)
    assert CB.hot_path_status()["kernels"] == {"meme_shield": "rust", "jito_ev": "rust", "hl_alo": "rust"}
    # switched off, the Python decides
    monkeypatch.setenv(CB.SWITCH, "0")
    assert CB.fast_meme_shield_eval(*MEME_ARGS) == (False, CB.FAIL_LP_UNSECURED)
    assert len(fake.calls) == 3
    assert set(CB.hot_path_status()["kernels"].values()) == {"python"} and "switched off" in CB.hot_path_status()["reasons"]["jito_ev"]


@pytest.mark.parametrize("fake, why", [
    (FakeCore(contract=(3000, 2000, 1000, 100000, 500)), "differ"),            # the first W26-F wheel: a bare tuple of thresholds
    (FakeCore(contract="none"), "differ"),                                      # an older build has no speed_stack_contract
    (FakeCore(contract=CB.speed_stack_contract().replace("MAX_SIG_FIGS=36", "MAX_SIG_FIGS=5")), "differ"),
    (FakeCore(contract=CB.speed_stack_contract().replace("speed_stack/2;", "speed_stack/1;")), "differ"),
    (FakeCore(register=()), "does not register"),
])
def test_dispatch_never_trusts_a_stale_or_unregistered_build(monkeypatch, fake, why):
    monkeypatch.setattr(CB, "_core", fake)
    monkeypatch.setenv(CB.SWITCH, "1")
    assert CB.fast_meme_shield_eval(*MEME_ARGS) == (False, CB.FAIL_LP_UNSECURED)
    assert CB.fast_jito_ev_lamports(1_000, 1, 1, 1, 0) == (True, 997)
    assert CB.fast_hl_alo_maker_price("97123.5", "97124", True, "0.1", 5, 1) == "97123"
    assert fake.calls == []
    status = CB.hot_path_status()
    assert set(status["kernels"].values()) == {"python"} and why in status["reasons"]["meme_shield"]


def test_dispatch_falls_back_to_the_python_when_the_rust_fails(monkeypatch):
    fake = FakeCore(explode=True)
    monkeypatch.setattr(CB, "_core", fake)
    monkeypatch.setenv(CB.SWITCH, "1")
    assert CB.fast_meme_shield_eval(*MEME_ARGS) == (False, CB.FAIL_LP_UNSECURED)
    assert CB.fast_jito_ev_lamports(1_000, 1, 1, 1, 0) == (True, 997)
    assert CB.fast_hl_alo_maker_price("97123.5", "97124", True, "0.1", 5, 1) == "97123"
    assert len(fake.calls) == 3                                                 # it was asked, and the Python answered
    with pytest.raises(ValueError):                                             # a real refusal is still the Python's ValueError
        CB.fast_hl_alo_maker_price("100", "100", True, "1", 5, 6)


def test_dispatch_refuses_before_it_asks_the_rust(monkeypatch):
    fake = FakeCore()
    monkeypatch.setattr(CB, "_core", fake)
    monkeypatch.setenv(CB.SWITCH, "1")
    assert CB.fast_meme_shield_eval(*MEME_ARGS[:3], -1, *MEME_ARGS[4:]) == (False, CB.FAIL_INVALID_INPUT)
    assert CB.fast_jito_ev_lamports(1_000, -1, 0, 0, 0) == (False, INVALID)
    with pytest.raises(ValueError):
        CB.fast_hl_alo_maker_price(0.5, "1", True, "1", 5, 6)
    assert fake.calls == []


def test_status_with_no_module_and_the_installed_one(monkeypatch):
    monkeypatch.setattr(CB, "_core", None)
    monkeypatch.setenv(CB.SWITCH, "1")
    status = CB.hot_path_status()
    assert status["rust_built"] is False and status["rust_version"] is None and set(status["kernels"].values()) == {"python"}
    assert status["contract"] == CB.speed_stack_contract() and "not built" in status["reasons"]["hl_alo"]
    assert CB.fast_meme_shield_eval(*MEME_ARGS) == (False, CB.FAIL_LP_UNSECURED)


def test_status_command_prints_json(capsys):
    assert CB.main(["status"]) == 0
    import json
    assert set(json.loads(capsys.readouterr().out)["kernels"]) == set(CB.SPEED_STACK_KERNELS)


class BrokenIndex:
    """An 'integer' whose conversion fails: a bad feed object, a half-built value."""

    def __init__(self, error):
        self.error = error

    def __index__(self):
        raise self.error


class HostileInt(int):
    """An int subclass whose comparisons raise: only its value may be read, never its hooks."""

    def __le__(self, other):
        raise RuntimeError("hostile")

    __ge__ = __lt__ = __gt__ = __le__


BROKEN = [ValueError("unavailable"), OverflowError("too big"), RuntimeError("boom"), TypeError("no")]


@pytest.mark.parametrize("error", BROKEN, ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("field", ["top10", "dev", "bundler", "tax", "liq"])
def test_meme_shield_refuses_an_integer_that_will_not_convert(engine, field, error):
    """Review finding: a raising __index__ escaped the documented refusal as an exception."""
    assert meme(**{field: BrokenIndex(error)}) == (False, CB.FAIL_INVALID_INPUT)


@pytest.mark.parametrize("error", BROKEN, ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("position", range(5))
def test_jito_ev_refuses_an_integer_that_will_not_convert(engine, position, error):
    args = [1_000, 1, 1, 1, 0]
    args[position] = BrokenIndex(error)
    assert CB.fast_jito_ev_lamports(*args) == (False, INVALID)


def test_alo_refuses_a_precision_that_will_not_convert(engine):
    for field in (4, 5):
        args = ["1", "2", True, "1", 5, 6]
        args[field] = BrokenIndex(ValueError("unavailable"))
        with pytest.raises(ValueError):
            CB.fast_hl_alo_maker_price(*args)


def test_only_the_value_of_an_int_subclass_is_read(engine):
    assert meme(top10=HostileInt(1_200), dev=HostileInt(500), liq=HostileInt(5_000_000)) == (True, 0)
    assert meme(top10=HostileInt(3_001)) == (False, CB.FAIL_TOP10_CONCENTRATION)
    assert CB.fast_jito_ev_lamports(HostileInt(1_000), HostileInt(1), HostileInt(1), HostileInt(1), HostileInt(0)) == (True, 997)
    assert alo("1", "2", True, "1", HostileInt(5), HostileInt(6)) == "1"


def _valid_units(v: int, tick: int, sig: int, dec: int) -> bool:
    """The venue's price rule on units of 10^-8, written out without the kernel's digit-class idea."""
    return v > 0 and v % tick == 0 and v % 10 ** (8 - dec) == 0 and (v % 10**8 == 0 or len(str(v).rstrip("0")) <= sig)


def test_alo_is_the_closest_valid_price_by_brute_force(engine):
    """Nothing valid lies between the answer and the touch, and it refuses only where no valid price exists on our side."""
    rng = random.Random(2626)
    for _ in range(400):
        bid = rng.randint(1, 40_000)
        ask, tick = bid + rng.randint(1, 400), rng.randint(1, 20)
        sig, dec, buy = rng.randint(2, 6), rng.randint(6, 8), rng.random() < 0.5
        args = (CB._units_text(bid), CB._units_text(ask), buy, CB._units_text(tick), sig, dec)
        try:
            price = CB.fast_hl_alo_maker_price(*args)
        except ValueError:
            assert buy and not any(_valid_units(v, tick, sig, dec) for v in range(1, bid + 1)), args
            continue
        got = int(Decimal(price) * 10**8)
        assert _valid_units(got, tick, sig, dec), (args, price)
        if buy:
            assert got <= bid and not any(_valid_units(v, tick, sig, dec) for v in range(got + 1, bid + 1)), (args, price)
        else:
            assert got >= ask and not any(_valid_units(v, tick, sig, dec) for v in range(ask, got)), (args, price)


def test_alo_settles_at_once_however_far_the_grids_disagree(engine):
    """Review finding: a one-step-at-a-time search gave up after 64 steps on a tick of 0.99 with whole-number prices."""
    assert alo("197.5", "198", True, "0.99", 5, 0) == "99"
    for tick in ("0.99", "0.97", "7", "123456.789", "0.00000003", "92233720368.54775806"):
        for buy in (True, False):
            for sig, dec in ((1, 0), (5, 0), (5, 8), (36, 8)):
                try:
                    alo("1234.5", "1235", buy, tick, sig, dec)
                except ValueError as e:
                    assert "settle" not in str(e), (tick, buy, sig, dec)


@pytest.mark.parametrize("name, value", [
    ("MAX_SIG_FIGS", 5), ("MAX_PRICE_DECIMALS", 6), ("BPS_DENOM", 9_999), ("MAX_TOP10_BPS", 2_999), ("MIN_LIQUIDITY_USD_CENTS", 1),
    ("FAIL_WASH", 1 << 12), ("JITO_EV_INVALID", -1), ("SPEED_STACK_CONTRACT_VERSION", 3),
])
def test_a_rule_changed_in_the_python_retires_a_wheel_built_with_the_old_one(monkeypatch, name, value):
    """Review finding: the guard checked five thresholds, so changing MAX_SIG_FIGS here still left the Rust deciding."""
    fake = FakeCore()                                                           # built, and its contract read, before the change
    monkeypatch.setattr(CB, "_core", fake)
    monkeypatch.setenv(CB.SWITCH, "1")
    assert CB.hot_path_status()["kernels"] == {"meme_shield": "rust", "jito_ev": "rust", "hl_alo": "rust"}
    monkeypatch.setattr(CB, name, value)
    status = CB.hot_path_status()
    assert set(status["kernels"].values()) == {"python"} and "differ" in status["reasons"]["hl_alo"]
    CB.fast_meme_shield_eval(*MEME_ARGS)
    CB.fast_jito_ev_lamports(1_000, 1, 1, 1, 0)
    CB.fast_hl_alo_maker_price("97123.5", "97124", True, "0.1", 5, 1)
    assert fake.calls == []                                                     # the Python decided all three
    monkeypatch.undo()                                                          # and a build that matches again is trusted again
    monkeypatch.setattr(CB, "_core", fake)
    monkeypatch.setenv(CB.SWITCH, "1")
    assert set(CB.hot_path_status()["kernels"].values()) == {"rust"}


BY_VALUE_INT = re.compile(r":\s*(?:[ui](?:8|16|32|64|128|size))\b")


def test_the_by_value_integer_pattern_catches_what_it_is_for():
    """The structural test below is only as good as this pattern; an earlier version ended in a stray control character and matched nothing."""
    for caught in (": i128,", "x: u32)", "a : u64 ", "n: usize", "tick: i64,\n", "v:u8)"):
        assert BY_VALUE_INT.search(caught), caught
    for passed in ("value: &Bound<'_, PyAny>,", "m: &Bound<'_, PyModule>) ->", "what: &str", "is_buy: bool,", "x: u1280"):
        assert not BY_VALUE_INT.search(passed), passed


def test_pyo3_wrappers_take_no_integer_by_value_and_refuse_bools():
    """Review finding: PyO3 reads a Python bool as an int, so True slipped past the bridge's own check on a direct call. The wrappers
    must take every integer as a Python object, and every integer extraction must sit directly behind a bool refusal."""
    code = _rust_code()
    wrappers = code[code.index("pub mod pybind {"):code.index("#[cfg(test)]")]
    assert "is_instance_of::<PyBool>()" in wrappers and "extract::<bool>().is_ok()" in wrappers and "PyTypeError" in wrappers
    for fn in re.finditer(r"pub fn (eval_\w+|hl_alo_\w+)\((.*?)\) ->", wrappers, flags=re.S):
        assert not BY_VALUE_INT.search(fn[2]), f"{fn[1]} takes an integer by value"
    guarded = re.findall(r"no_bool\(value, what\)\?;\s*value\.extract::<(\w+)>\(\)", wrappers)
    assert sorted(guarded) == ["i128", "u32", "u64"], guarded
    # the only other extraction is the bool probe inside no_bool itself
    assert wrappers.count("extract::<bool>()") == 1
    assert wrappers.count(".extract::<") - 1 == len(guarded), "an integer is extracted without the bool refusal in front of it"


@rust
def test_the_compiled_kernels_refuse_a_bool_where_an_integer_belongs():
    """The same refusal, on the compiled functions called directly (a bool, Python's or numpy's, for a share, an amount, a precision).
    numpy's bool has an __index__, so it would read as 1 and 0 where Python's bool is already refused."""
    core = CB._core
    bools = (True, False, np.True_, np.False_)
    meme_args = [True, True, True, 1_200, 500, 0, 5_000_000, 0, False, False]
    for position in (3, 4, 5, 6, 7):
        for flag in bools:
            args = list(meme_args)
            args[position] = flag
            with pytest.raises(TypeError):
                core.eval_meme_shield_bitmask(*args)
    for position in range(5):
        for flag in bools:
            args = [1_000, 1, 1, 1, 0]
            args[position] = flag
            with pytest.raises(TypeError):
                core.eval_jito_ev_lamports(*args)
    for position in (4, 5):
        for flag in bools:
            args = ["1", "2", True, "1", 5, 6]
            args[position] = flag
            with pytest.raises(TypeError):
                core.hl_alo_maker_price_str(*args)
    # the flags stay flags (numpy's bool is one), a float is no int, and ordinary ints (numpy's too) still work
    for flag in (1, np.int64(1), 1.0, "x"):
        with pytest.raises(TypeError):
            core.eval_meme_shield_bitmask(flag, *meme_args[1:])
    for flag in (True, np.True_):
        assert core.eval_meme_shield_bitmask(flag, *meme_args[1:]) == (True, 0)
    with pytest.raises(TypeError):
        core.eval_jito_ev_lamports(1.0, 1, 1, 1, 0)
    assert core.eval_meme_shield_bitmask(*meme_args) == (True, 0)
    assert core.eval_jito_ev_lamports(1_000, 1, 1, 1, 0) == (True, 997)
    assert core.hl_alo_maker_price_str("97123.5", "97124", True, "0.1", 5, 1) == "97123"
    assert core.eval_jito_ev_lamports(np.int64(1_000), np.uint8(1), 1, np.int32(1), np.int64(0)) == (True, 997)
    assert core.eval_meme_shield_bitmask(True, True, True, np.int64(1_200), np.uint32(500), np.int64(0), np.uint64(5_000_000), np.int64(0),
                                         False, False) == (True, 0)
    assert core.hl_alo_maker_price_str("97123.5", "97124", True, "0.1", np.int64(5), np.int64(1)) == "97123"
    assert core.speed_stack_contract() == CB.speed_stack_contract()


# ------------------------------------------------------------------------------------------------ Rust against Python
@rust
def test_rust_and_python_agree_on_meme_shield():
    rng = random.Random(1)
    edges = [0, 1, 99_999, 100_000, 100_001, 499, 500, 501, 999, 1_000, 1_001, 1_999, 2_000, 2_001, 2_999, 3_000, 3_001, 9_999, 10_000, 10_001, 2**32 - 1]
    for _ in range(5000):
        args = (rng.random() < .8, rng.random() < .8, rng.random() < .8, *(rng.choice(edges) if rng.random() < .7 else rng.randint(0, 2**32 - 1) for _ in range(3)),
                rng.choice(edges + [2**64 - 1]) if rng.random() < .7 else rng.randint(0, 2**64 - 1), rng.choice(edges), rng.random() < .1, rng.random() < .1)
        assert CB._core.eval_meme_shield_bitmask(*args) == CB._meme_shield_py(*args), args


@rust
def test_rust_and_python_agree_on_jito_ev():
    rng = random.Random(2)
    for _ in range(5000):
        mag = rng.choice([10**3, 10**9, 10**18, 2**100, 2**126, 2**127 - 1])
        pick = lambda lo: rng.choice([lo, 0, 1, mag, rng.randint(lo, mag)])
        gross, tip, prio, base, floor = rng.choice([-mag, 0, mag, rng.randint(-mag, mag)]), pick(0), pick(0), pick(0), pick(0)
        gross = max(gross, I128_MIN)
        got = CB._core.eval_jito_ev_lamports(gross, tip, prio, base, floor)
        net = gross - tip - prio - base
        assert got == ((False, INVALID) if net <= I128_MIN else (net > floor, net)), (gross, tip, prio, base, floor)
    for args in [(I128_MIN, 0, 0, 0, 0), (I128_MIN, 1, 0, 0, 0), (1, -1, 0, 0, 0), (1, 0, 0, 0, -1), (I128_MAX, 0, 0, 0, I128_MAX)]:
        assert CB._core.eval_jito_ev_lamports(*args) == (False, INVALID if args != (I128_MAX, 0, 0, 0, I128_MAX) else I128_MAX)


@rust
def test_rust_and_python_agree_on_alo_prices_and_refusals():
    rng = random.Random(3)
    hostile = ["", " ", "abc", "NaN", "Inf", "-1", "0", "1_0", "1.2.3", "0.000000001", "1e400", "1e-401", "9999999999999", "９", "0x10", "1e", ".5", "5.",
               "+5", "1e+2", "1E2", " 5", "5 ", "5\x1f", "1e99999999999", "00012.5000"]
    def text():
        if rng.random() < .15:
            return rng.choice(hostile)
        digits = rng.randint(1, 12)
        v = Decimal(rng.randint(1, 10**digits)) / Decimal(10**rng.randint(0, 8))
        return rng.choice([format(v, "f"), format(v, "e"), f" {v:f} ", f"{v:f}0"])
    agree = 0
    for _ in range(6000):
        bid, ask, tick = text(), text(), rng.choice(["1", "0.1", "0.01", "0.5", "0.25", "0.00001", "0.000001", "1e-8", "0.99", "0.97", "0.3", "7", "0.07", "0.000003", text()])
        buy, sig, dec = rng.random() < .5, rng.choice([5, 5, 5, 1, 2, 3, 8, 36, 0, 37]), rng.choice([0, 1, 2, 4, 6, 8, 8, 9])
        if rng.random() < .5:                                         # make the book plausible so most cases reach the snapping
            try:
                b = Decimal(bid.strip().replace("\x1f", ""))
                ask = format(b + Decimal(rng.randint(1, 500)) / Decimal(10**rng.randint(0, 8)), "f")
            except Exception:
                pass
        monkeypatch_args = (bid, ask, buy, tick, sig, dec)
        try:
            want = CB.fast_hl_alo_maker_price(*monkeypatch_args)      # the Python twin: the autouse fixture switched the Rust off
        except ValueError:
            want = ValueError
        try:
            got = CB._core.hl_alo_maker_price_str(*monkeypatch_args)
        except ValueError:
            got = ValueError
        assert got == want, monkeypatch_args
        agree += want is not ValueError
    assert agree > 1500
