"""apex/core_bridge.py and apex/rust_build.py: the Rust core gives the Python's results exactly, and nothing breaks without it.

The parity tests need the built module (python -m apex.rust_build) and are skipped without it; the fallback and build-job tests
always run. Synthetic tape only: the cloud has no data/ folder.
"""
from __future__ import annotations

import gzip
import json
import math
import random
import subprocess
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from apex import core_bridge as CB
from apex import flow_mm as F
from apex import maker_exec as ME
from apex import rust_build as RB

rust = pytest.mark.skipif(not CB.available(), reason="apex_core is not built here")


@pytest.mark.parametrize("power, fee", [(0, 200), (1, 2_000), (2, 20_000), (9, 100_000)])
def test_dlmm_base_fee_power(monkeypatch, power, fee):
    monkeypatch.setenv(CB.SWITCH, "0")
    result = CB.fast_dlmm_bin_quote(
        1_000_000, 0, 20, [(0, 1 << 64, 0, 2_000_000)], True, 0,
        base_factor=1_000, base_fee_power_factor=power, filter_period=0, decay_period=0,
        reduction_factor=0, variable_fee_control=0, max_volatility_accumulator=0,
        volatility_accumulator=0, volatility_reference=0, index_reference=0, last_update_timestamp=0,
    )
    assert result["fee"] == fee
    assert result["amount_out_net"] == 1_000_000 - fee


@pytest.mark.parametrize("power", [-1, 10, 256, 1 << 128, True, 1.0])
def test_dlmm_refuses_bad_power_even_without_bins(monkeypatch, power):
    monkeypatch.setenv(CB.SWITCH, "0")
    with pytest.raises(ValueError, match="base_fee_power_factor"):
        CB.fast_dlmm_bin_quote(
            0, 0, 20, [], True, 0, base_factor=1_000, base_fee_power_factor=power,
            filter_period=0, decay_period=0, reduction_factor=0, variable_fee_control=0,
            max_volatility_accumulator=0, volatility_accumulator=0, volatility_reference=0,
            index_reference=0, last_update_timestamp=0,
        )


@pytest.fixture
def failing_jito_kernel(monkeypatch):
    def fail(*_):
        raise RuntimeError("native EV failure")

    monkeypatch.setattr(CB, "_core", SimpleNamespace(
        speed_stack_contract=CB.speed_stack_contract, eval_jito_ev_lamports=fail,
    ))


@pytest.mark.parametrize("mode", [None, "auto"])
def test_jito_ev_logs_native_failure_and_falls_back(monkeypatch, caplog, failing_jito_kernel, mode):
    if mode is None:
        monkeypatch.delenv(CB.SWITCH, raising=False)
    else:
        monkeypatch.setenv(CB.SWITCH, mode)
    assert CB.fast_jito_ev_lamports(10, 1, 2, 3, 0) == (True, 4)
    assert "eval_jito_ev_lamports" in caplog.text
    assert "native EV failure" in caplog.text


@pytest.mark.parametrize("mode, require_rust", [("strict", False), ("auto", True)])
def test_jito_ev_propagates_native_failure_in_strict_mode(monkeypatch, failing_jito_kernel, mode, require_rust):
    monkeypatch.setenv(CB.SWITCH, mode)
    with pytest.raises(RuntimeError, match="native EV failure"):
        CB.fast_jito_ev_lamports(10, 1, 2, 3, 0, require_rust=require_rust)


@pytest.mark.parametrize("mode, require_rust", [("strict", False), ("0", True)])
def test_jito_ev_requires_native_route_in_strict_mode(monkeypatch, mode, require_rust):
    monkeypatch.setattr(CB, "_core", None)
    monkeypatch.setenv(CB.SWITCH, mode)
    with pytest.raises(CB.RustCoreMissing, match="eval_jito_ev_lamports"):
        CB.fast_jito_ev_lamports(10, 1, 2, 3, 0, require_rust=require_rust)


@pytest.mark.parametrize("fn, bad_input", [
    (CB.fast_meme_shield_eval, (False, True, True, -1, 1, 1, 1, 1, False, False)),
    (CB.fast_jito_ev_lamports, (10, -1, 2, 3, 0)),
    (CB.fast_hl_alo_maker_price, ("10", "11", 1, "1", 5, 0)),
])
def test_speed_native_policy_checked_before_invalid_input_returns(monkeypatch, fn, bad_input):
    monkeypatch.setattr(CB, "_core", None)
    monkeypatch.setenv(CB.SWITCH, "strict")
    with pytest.raises(CB.RustCoreMissing):
        fn(*bad_input)
    with pytest.raises(ValueError, match="require_rust must be a bool"):
        fn(*bad_input, require_rust=1)


@pytest.mark.parametrize("ask, error_type, log_expected", [
    ("10", ValueError, False),
    ("11", ValueError, True),
    ("10", RuntimeError, True),
])
def test_alo_logs_unexpected_native_failure_only(monkeypatch, caplog, ask, error_type, log_expected):
    def fail(*_):
        raise error_type("native ALO failure")

    monkeypatch.setenv(CB.SWITCH, "auto")
    monkeypatch.setattr(CB, "_core", SimpleNamespace(
        speed_stack_contract=CB.speed_stack_contract, hl_alo_maker_price_str=fail,
    ))
    if ask == "10":
        with pytest.raises(ValueError, match="best ask is not above best bid"):
            CB.fast_hl_alo_maker_price("10", ask, True, "1", 5, 0)
    else:
        assert CB.fast_hl_alo_maker_price("10", ask, True, "1", 5, 0) == "10"
    assert ("hl_alo_maker_price_str failed in Rust" in caplog.text) == log_expected
    assert ("native ALO failure" in caplog.text) == log_expected


def same(a, b) -> bool:
    """Exactly equal, NaN equal to NaN, through dicts and lists."""
    if isinstance(a, dict):
        return isinstance(b, dict) and list(a) == list(b) and all(same(a[k], b[k]) for k in a)
    if isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    if isinstance(a, float) or isinstance(b, float):
        return (math.isnan(a) and math.isnan(b)) or float(a) == float(b)
    return a == b


@pytest.fixture(scope="module")
def day():
    return CB.synthetic_day(seconds=3 * 3600, seed=7)


# ------------------------------------------------------------------------------------------------ rounding
@pytest.fixture(params=["fallback", "rust"])
def decimal_oracle(request, monkeypatch):
    if request.param == "rust" and not hasattr(CB._core, "margin_distance_sigma"):
        pytest.skip("apex_core decimal oracle is not built here")
    monkeypatch.setenv(CB.SWITCH, "1" if request.param == "rust" else "0")
    return CB


def test_decimal_rounding(decimal_oracle):
    price = decimal_oracle.price_to_precision_str
    amount = decimal_oracle.amount_to_precision_str
    assert price("0.1", 0) == "0.1"
    assert price("12345.6", 0) == "12346"
    assert price("99999.5", 0) == "100000"
    assert price("99999.499999999999999999", 0) == "99999"
    assert price("0.0123449", 1) == "0.01235"
    assert price("1.23456e-4", 0, spot=True) == "0.00012346"
    assert price("1234567890123456.4", 0) == "1234567890123456"
    assert amount("0.2", 8) == "0.2"
    assert amount("0.124999999999999999", 2) == "0.12"
    assert amount("0.125", 2) == "0.13"
    assert amount("0.125", 2, reduce_only=True) == "0.12"
    assert amount("-0.129", 2, reduce_only=True) == "-0.12"
    assert amount("-0.000", 8) == "0"


def test_signed_decimal_margin_distance(decimal_oracle):
    distance = decimal_oracle.margin_distance_sigma
    assert distance("0.1", "0.2", "0.2") == "5"
    assert distance("0.1", "0.2", "0.2", is_short=False) == "-5"
    assert distance("0.2", "0.1", "0.2") == "-2.5"
    assert distance("0.2", "0.2", "0.1") == "0"
    assert distance("3", "4", "1") == "0.3333333333333333333333333333"
    assert distance("1", "1.00000000000000000000000000000000001", "2") == "0." + "0" * 35 + "5"
    assert distance("1", "1e-400", "1e400") == "-0." + "0" * 399 + "1"
    assert distance("1", "2.2345678901234567890123456785", "1") == "1.234567890123456789012345678"
    assert distance("1", "2.23456789012345678901234567851", "1") == "1.234567890123456789012345679"


@rust
def test_margin_oracle_matches_decimal_over_wide_exponents(monkeypatch):
    if not hasattr(CB._core, "margin_distance_sigma"):
        pytest.skip("apex_core decimal oracle is not built here")
    rng = random.Random(5)
    monkeypatch.setenv(CB.SWITCH, "0")
    for _ in range(400):
        args = tuple(f"{rng.randrange(1, 10**36)}e{rng.randint(-400, 400)}" for _ in range(3))
        assert CB.margin_distance_sigma(*args) == CB._core.margin_distance_sigma(*args), args


@pytest.mark.parametrize("bad", ["", "NaN", "Inf", "-Infinity", "1_0", "１", "1e401", "1e-401", "9" * 37])
def test_decimal_oracle_rejects_invalid_inputs(decimal_oracle, bad):
    with pytest.raises(ValueError):
        decimal_oracle.price_to_precision_str(bad, 0)
    with pytest.raises(ValueError):
        decimal_oracle.amount_to_precision_str(bad, 0)
    with pytest.raises(ValueError):
        decimal_oracle.margin_distance_sigma("1", "2", bad)


@pytest.mark.parametrize("bad", ["0", "-0", "-1"])
def test_decimal_oracle_requires_positive_telemetry(decimal_oracle, bad):
    with pytest.raises(ValueError):
        decimal_oracle.price_to_precision_str(bad, 0)
    for args in [(bad, "1", "1"), ("1", bad, "1"), ("1", "1", bad)]:
        with pytest.raises(ValueError):
            decimal_oracle.margin_distance_sigma(*args)


def _ccxt_exchange(szd: int, spot: bool):
    ccxt = pytest.importorskip("ccxt")
    ex = ccxt.hyperliquid()
    ex.markets = {"X": {"id": "X", "symbol": "X", "spot": spot, "precision": {"amount": float(10 ** -szd) if szd else 1.0, "price": None}}}
    return ex


def _prices(n=3000, seed=3):
    r = random.Random(seed)
    out = [r.uniform(1, 10) * 10 ** r.randint(-6, 8) for _ in range(n)]
    out += [round(r.uniform(1, 10) * 10 ** r.randint(-3, 5), r.randint(0, 6)) for _ in range(n)]    # short decimals: ties
    return [x for x in out if x > 0] + [0.0123449, 99999.5, 123456.7, 3.45675, 1e-5, 0.00012345, 1.0, 10.0, 100000.0]


@rust
@pytest.mark.parametrize("spot", [False, True])
def test_price_rounding_matches_ccxt_itself(spot):
    r = random.Random(11)
    for szd in range(0, 6):
        ex = _ccxt_exchange(szd, spot)
        for px in _prices(400, seed=szd):
            assert CB.price_to_precision(px, szd, spot) == ex.price_to_precision("X", px), (px, szd, spot)
    assert r


@rust
def test_amount_rounding_matches_ccxt_and_reduce_only_never_grows():
    r = random.Random(5)
    for szd in range(0, 9):
        ex = _ccxt_exchange(szd, False)
        for _ in range(400):
            sz = round(r.uniform(0, 10) * 10 ** r.randint(-4, 5), r.randint(0, 10))
            got = CB.amount_to_precision(sz, szd)
            assert float(got) == float(ex.amount_to_precision("X", sz)), (sz, szd)
            cut = CB.amount_to_precision(sz, szd, reduce_only=True)
            assert float(cut) <= sz and CB.amount_to_precision(float(cut), szd, True) == cut


@rust
def test_shortest_digits_are_pythons_repr():
    from decimal import Decimal
    r = random.Random(2)
    for _ in range(5000):
        x = r.uniform(0, 1) * 10 ** r.randint(-8, 12)
        assert Decimal(CB._core.shortest(x)) == Decimal(repr(x))


def test_rounding_fallback_is_ccxt(monkeypatch):
    pytest.importorskip("ccxt")
    monkeypatch.setenv(CB.SWITCH, "0")
    assert not CB.available()
    ex = _ccxt_exchange(1, False)
    for px in _prices(300):
        assert CB.price_to_precision(px, 1) == ex.price_to_precision("X", px)
    assert CB.amount_to_precision(0.125, 2) == "0.13" and CB.amount_to_precision(0.125, 2, reduce_only=True) == "0.12"
    assert CB.notional_ok("0.1", "100") and not CB.notional_ok("0.1", "99.99")


@rust
def test_notional_is_exact():
    assert CB.notional_ok("0.1", "100") and not CB.notional_ok("0.1", "99.99999999")
    assert CB._core.valid_price("123456", 5, False) and not CB._core.valid_price("12345.6", 0, False)
    assert CB._core.reduce_only_size("0.02", "-0.0105", 3) == "0.01"


# ------------------------------------------------------------------------------------------------ flow_mm
_SNAPS = {}


def _flow_inputs(day, with_pred=True, seed=1):
    bbo, tr, bk = day
    if id(day) not in _SNAPS:
        _SNAPS[id(day)] = F.snapshots(bbo, tr, bk)
    snap = _SNAPS[id(day)]
    pred = np.random.default_rng(seed).normal(0, 1.5, len(snap)) if with_pred else None
    return snap, tr, pred


@pytest.fixture(scope="module")
def long_day():
    return CB.synthetic_day(seconds=12 * 3600, seed=8)


def _python_fills(monkeypatch, snap, tr, pred, thr, seed, **kw):
    seen = []
    real = F.filled

    def spy(side, px, best, shown, *seg):
        ok = real(side, px, best, shown, *seg)
        if ok:
            seen.append((int(side), float(px)))
        return ok

    monkeypatch.setattr(F, "filled", spy)
    rng = np.random.default_rng(seed)
    res = F.simulate(snap, tr, pred, thr, rng, **kw)
    monkeypatch.setattr(F, "filled", real)
    return res, seen, rng.random()


@rust
@pytest.mark.parametrize("with_pred,fees", [(True, {}), (False, {}), (True, {"maker_bp": 0.3, "taker_bp": 0.9})])
def test_flow_mm_fills_are_identical(monkeypatch, long_day, with_pred, fees):
    snap, tr, pred = _flow_inputs(long_day, with_pred)
    py, py_fills, py_next = _python_fills(monkeypatch, snap, tr, pred, 1.0, 4, **fees)
    rng = np.random.default_rng(4)
    rs, rs_fills = CB.flow_mm_simulate(snap, tr, pred, 1.0, rng, return_fills=True, **fees)
    assert rng.random() == py_next                                  # the same draws were taken
    assert same(py, rs)
    flat = [(s, px) for v in rs for _, s, px in rs_fills[v]]
    assert flat == py_fills and len(flat) > 0
    assert all(rs[v]["fills"] == len(rs_fills[v]) for v in rs)


@rust
def test_flow_mm_edge_cases_match(day):
    snap, tr, pred = _flow_inputs(day)
    snap = snap.copy()
    snap.loc[snap.index[5], "fwd"] = np.nan                          # NaN markouts propagate the same way
    tr = tr.copy()
    tr.loc[tr.index[::7], "side"] = "?"                              # neither side: never fills
    for variants in (("as", "skew"), ("random", "gate", "as", "other")):
        a = F.simulate(snap, tr, pred, 0.5, np.random.default_rng(9), variants=variants)
        b = CB.flow_mm_simulate(snap, tr, pred, 0.5, np.random.default_rng(9), variants=variants)
        assert same(a, b)


@rust
def test_flow_mm_raises_where_python_raises(day):
    snap, tr, pred = _flow_inputs(day)
    snap = snap.copy()
    snap.loc[snap.index[3], "sigma"] = 1e200                         # sigma ** 2 overflows to inf, and math.floor then raises
    with pytest.raises((OverflowError, ValueError)) as py:
        F.simulate(snap, tr, pred, 1.0, np.random.default_rng(1))
    with pytest.raises(py.type):
        CB.flow_mm_simulate(snap, tr, pred, 1.0, np.random.default_rng(1))


@rust
def test_depth_imbalance_is_identical(day):
    bbo, tr, bk = day
    ts = np.arange(bk["time"].min() - 30_000, bk["time"].max() + 90_000, 2_500, dtype=np.int64)
    assert np.array_equal(F._depth_imbalance(bk, ts), CB.depth_imbalance(bk, ts))
    messy = bk.sample(frac=1.0, random_state=3).reset_index(drop=True)          # rows out of time order
    messy.loc[messy.index[::50], "sz"] = np.nan
    messy.loc[messy.index[::97], "px"] = np.nan
    messy = messy[~((messy["time"] == messy["time"].iloc[0]) & (messy["side"] == "A"))]   # one snapshot with no asks
    assert np.array_equal(F._depth_imbalance(messy, ts), CB.depth_imbalance(messy, ts))
    assert np.array_equal(CB.depth_imbalance(bk.iloc[:0], ts), np.zeros(len(ts)))


def test_flow_mm_falls_back_without_the_module(monkeypatch, day):
    monkeypatch.setattr(CB, "_core", None)
    snap, tr, pred = _flow_inputs(day)
    a = F.simulate(snap, tr, pred, 1.0, np.random.default_rng(3))
    b = CB.flow_mm_simulate(snap, tr, pred, 1.0, np.random.default_rng(3))
    assert same(a, b)
    ts = snap["time"].to_numpy()
    assert np.array_equal(CB.depth_imbalance(day[2], ts), F._depth_imbalance(day[2], ts))
    with pytest.raises(CB.RustCoreMissing):
        CB.replay_book([])
    with pytest.raises(CB.RustCoreMissing):
        CB.engine_replay({}, [])


# ------------------------------------------------------------------------------------------------ maker_exec
def _orders(day, n=60, seed=5):
    bbo = day[0]
    r = random.Random(seed)
    t0, t1 = int(bbo["time"].iloc[0]) + 120_000, int(bbo["time"].iloc[-1]) - 20 * 60_000
    return [(r.randrange(t0, t1), r.choice((1, -1)), r.choice((0.5, 3.0, 40.0, 900.0))) for _ in range(n)]


@rust
def test_maker_exec_fills_are_identical(monkeypatch, day):
    bbo, tr, bk = day
    m = ME.Market(bbo, tr, bk)
    seen = []
    real = ME._row

    def spy(m_, policy, side, qty, mid0, t0, parts, *a, **k):
        seen.append(list(parts))
        return real(m_, policy, side, qty, mid0, t0, parts, *a, **k)

    n_parts = 0
    for t, side, qty in _orders(day):
        for pol in ME.POLICIES:
            monkeypatch.setattr(ME, "_row", spy)
            a = ME.simulate(m, t, side, qty, pol)
            py_parts = seen.pop() if a is not None else None
            b = CB.maker_simulate(m, t, side, qty, pol)
            rs_parts = seen.pop() if b is not None else None
            monkeypatch.setattr(ME, "_row", real)
            assert same(a, b), (t, side, qty, pol)
            assert same(py_parts, rs_parts)
            n_parts += len(py_parts or [])
    assert n_parts > 100
    for t in (int(bbo["time"].iloc[0]) - 10 ** 7, int(bbo["time"].iloc[-1]) + 10 ** 7):      # off the tape: None from both
        assert ME.simulate(m, t, 1, 1.0, "B") is None and CB.maker_simulate(m, t, 1, 1.0, "B") is None


def test_maker_exec_falls_back(monkeypatch, day):
    monkeypatch.setenv(CB.SWITCH, "0")
    bbo, tr, bk = day
    m = ME.Market(bbo, tr, bk)
    t, side, qty = _orders(day, 1)[0]
    assert same(ME.simulate(m, t, side, qty, "D"), CB.maker_simulate(m, t, side, qty, "D"))


# ------------------------------------------------------------------------------------------------ book tape and engine
def _write_hour(path: Path, rows, members=2):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "time,coin,side,level,px,sz,n\n" + "".join(",".join(map(str, r)) + "\n" for r in rows)
    lines = text.splitlines(keepends=True)
    cut = 1 + (len(lines) - 1) // members
    with open(path, "wb") as f:
        for i in range(0, len(lines), cut):
            f.write(gzip.compress("".join(lines[i:i + cut]).encode()))


def _snap(t, coin, bid, ask):
    return [(t, coin, "B", i, f"{bid - i * 0.5:g}", "1.25", 1) for i in range(3)] + [(t, coin, "A", i, f"{ask + i * 0.5:g}", "0.5", 1) for i in range(3)]


@rust
def test_book_replay_marks_gaps_and_hashes_identically(tmp_path):
    rows = []
    for k, t in enumerate([0, 10_000, 20_000, 80_000, 70_000, 90_000, 90_000]):        # a 60 s gap, an older snapshot, a repeat
        rows += _snap(1_763_000_000_000 + t, "BTC", 97000 + k, 97001 + k)
    rows += _snap(1_763_000_000_000, "ETH", 3000, 3000.5)
    p = tmp_path / "book" / "2025-11-13" / "00.csv.gz"
    _write_hour(p, rows)
    a, b = CB.replay_book([p]), CB.replay_book([p])
    assert a["tape_hash"] == b["tape_hash"]
    btc = {c["coin"]: c for c in a["coins"]}["BTC"]
    assert [m["kind"] for m in btc["marks"]] == ["gap", "out_of_order", "duplicate"]
    assert btc["snapshots"] == 5 and btc["best_bid"] == "97005"
    _write_hour(p, rows, members=5)                                  # the same rows in other gzip members: the same state
    assert CB.replay_book([p])["tape_hash"] == a["tape_hash"]
    assert CB.replay_book_day(tmp_path, "2025-11-13")["tape_hash"] == a["tape_hash"]
    rows[3] = (rows[3][0], "BTC", "A", 0, "97001.5", "0.5", 1)
    _write_hour(p, rows)
    assert CB.replay_book([p])["tape_hash"] != a["tape_hash"]


@rust
def test_engine_replay_from_python():
    spec = {"tick": 1_000_000, "lot": 100_000, "min_qty": 100_000, "max_qty": 10 ** 11, "max_price": 10 ** 12, "maker_fee_ppm": 150, "taker_fee_ppm": 450}
    log = [{"seq": 1, "op": "deposit", "account": 1, "asset": "base", "amount": 10 ** 9, "transfer_id": 1},
           {"seq": 2, "op": "deposit", "account": 2, "asset": "quote", "amount": 10 ** 12, "transfer_id": 1},
           {"seq": 3, "op": "place", "account": 1, "client_id": 1, "side": "sell", "kind": "limit", "price": 10 ** 10, "qty": 500_000},
           {"seq": 4, "op": "place", "account": 2, "client_id": 1, "side": "buy", "kind": "ioc", "price": 10 ** 10, "qty": 200_000},
           {"seq": 5, "op": "place", "account": 2, "client_id": 1, "side": "buy", "kind": "ioc", "price": 10 ** 10, "qty": 200_000}]
    a = CB.engine_replay(spec, log, audit=True)
    assert a == CB.engine_replay(spec, log)
    assert a["outcomes"][4]["duplicate"] and a["outcomes"][4]["events"] == a["outcomes"][3]["events"]
    assert [e["ev"] for e in a["outcomes"][3]["events"]] == ["accepted", "trade", "level"]
    with pytest.raises(ValueError):
        CB.engine_replay(spec, log[:2] + log[3:])                     # a sequence gap is refused


@rust
def test_bench_reports_identical_results():
    out = CB.bench(seconds=1800)
    assert out["identical"] == 1.0 and out["fill_sim_rust_s"] < out["fill_sim_python_s"]


# ------------------------------------------------------------------------------------------------ the build job
class FakeRun:
    """Answers each command by its first distinctive word; records what was run."""

    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        key = next((k for k in self.answers if k in " ".join(map(str, cmd))), None)
        rc, out = self.answers.get(key, (0, ""))
        return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr="")


OK_ANSWERS = {"-vV": (0, "rustc 1.97.0 (x 2026-07-07)\nhost: x86_64-pc-windows-msvc\n"),
              "vswhere": (0, r"C:\BuildTools" + "\n"),
              "maturin build": (0, "Built wheel for CPython 3.13 to C:\\w\\apex_core-0.1.0-cp313-cp313-win_amd64.whl\n"),
              "import apex_core": (0, "0.1.0\n"),
              "core_bridge": (0, json.dumps({"identical": 1.0, "fill_sim_python_s": 1.0, "fill_sim_rust_s": 0.03}))}


def _build(answers, tmp_path, which=lambda n: r"C:\Users\o\.cargo\bin\cargo.exe", vswhere=True):
    run = FakeRun(answers)
    rep = RB.build(run=run, which=which, platform="win32", env={"PATH": ""}, python="py", crate=tmp_path, home=tmp_path,   # home: not the real ~/.cargo
                   exists=lambda p: vswhere and p.endswith("vswhere.exe"))
    return rep, run


def test_build_job_runs_every_step_on_windows(tmp_path):
    rep, run = _build(OK_ANSWERS, tmp_path)
    assert rep["ok"], rep["message"]
    names = [s["step"] for s in rep["steps"]]
    assert names == ["rustc", "cargo build", "maturin present", "maturin build", "pip install", "import", "parity check"]
    assert ["--release"] == [a for a in run.calls[2] if a == "--release"] and run.calls[2][1] == "build"
    pip = next(c for c in run.calls if "pip" in c)
    assert "--user" in pip or RB.in_venv()
    assert rep["wheel"].endswith(".whl") and rep["host"] == "x86_64-pc-windows-msvc"


def test_build_job_reports_missing_msvc_and_rust(tmp_path):
    rep, run = _build(OK_ANSWERS, tmp_path, vswhere=False)
    assert not rep["ok"] and "Desktop development with C++" in rep["message"]
    assert not any("build" in c for c in run.calls[1:])                # stopped before cargo build
    rep, _ = _build({**OK_ANSWERS, "vswhere": (0, "")}, tmp_path)
    assert not rep["ok"] and "build tools are missing" in rep["message"]
    rep, _ = _build({**OK_ANSWERS, "-vV": (0, "rustc 1.97.0\nhost: x86_64-pc-windows-gnu\n")}, tmp_path, vswhere=False)
    assert rep["ok"]                                                  # the GNU toolchain needs no MSVC
    rep, _ = _build(OK_ANSWERS, tmp_path, which=lambda n: None)
    assert not rep["ok"] and "rustup" in rep["message"]


def test_build_job_reports_old_rust_link_failures_and_a_parity_miss(tmp_path):
    rep, _ = _build({**OK_ANSWERS, "-vV": (0, "rustc 1.70.0\nhost: x86_64-pc-windows-msvc\n")}, tmp_path)
    assert not rep["ok"] and "rustup update" in rep["message"]
    rep, _ = _build({**OK_ANSWERS, "build --release": (1, "error: linker `link.exe` not found")}, tmp_path)
    assert not rep["ok"] and "Desktop development with C++" in rep["message"]
    rep, run = _build({**OK_ANSWERS, "maturin --version": (1, "No module named maturin")}, tmp_path)
    assert rep["ok"] and any("install" in c and "maturin>=1.5,<2" in c for c in run.calls)
    rep, _ = _build({**OK_ANSWERS, "core_bridge": (0, json.dumps({"identical": 0.0}))}, tmp_path)
    assert not rep["ok"] and "APEX_RUST_CORE=0" in rep["message"]


def test_find_cargo_looks_in_rustups_folder(tmp_path):
    (tmp_path / ".cargo" / "bin").mkdir(parents=True)
    (tmp_path / ".cargo" / "bin" / "cargo.exe").write_text("")
    assert RB.find_cargo(lambda n: None, tmp_path, "win32").endswith("cargo.exe")
    assert RB.find_cargo(lambda n: None, tmp_path / "nowhere", "win32") is None
    assert RB.rust_version("rustc 1.97.0 (2d8144b78 2026-07-07)") == (1, 97)
