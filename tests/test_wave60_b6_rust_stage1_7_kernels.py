"""Wave 60 PR-B6: the Stage 1-7 Rust kernels (rust/apex-core/src/stage_kernels.rs) and their exact twins.

Five PyO3 kernels (SOR split, center-book netting, BS + SVI greeks, Uniswap V3 range math, Dutch book + Kelly) against the
plain-Python twins in apex/core_bridge.py, bit for bit (floats compared by their hex bits, refusals by their text), with the
native module when this Python has a build carrying stage_kernels/2 and in forced-fallback mode (APEX_RUST_CORE=0) always.
The 17th N-API kernel (Atom OEV bid + Felix batch) is held to its JS twin and to mev_bot/v3/atom_oev_solver.mjs evalAtomBidJs
through Node when Node (and the mev_bot dependencies) are present. Nothing here sends, signs or opens a socket.
"""
from __future__ import annotations

import json
import math
import os
import random
import re
import shutil
import statistics
import subprocess
import time
from pathlib import Path

import pytest

from apex import core_bridge as CB

ROOT = Path(__file__).resolve().parent.parent
STAGE_RS = ROOT / "rust" / "apex-core" / "src" / "stage_kernels.rs"
U128 = (1 << 128) - 1
I128_MAX = (1 << 127) - 1
PX = CB.SK_PX_SCALE
E18 = CB.SK_E18
GOLDEN_CONTRACT = (
    "stage_kernels/2;SK_BPS_DENOM=10000;SK_PX_SCALE=100000000;SK_MICRO=1000000;SK_E18=1000000000000000000;"
    "SK_Q96=79228162514264337593543950336;SK_MAX_VENUES=64;SK_MAX_INTENTS=4096;SK_MIN_OUTCOMES=2;SK_MAX_OUTCOMES=64;"
    "SK_MAX_TROVES=1024;SK_CL_MAX_TICK=443636;SK_DAYS_PER_YEAR=365;SK_MAX_HORIZON_DAYS=36500;SK_ATOM_MAX_SOLVERS=10000;"
    "SK_OPT_MAX_PRICE=1000000000000;SK_OPT_MAX_YEARS=100;SK_OPT_MAX_ABS_RATE=1;SK_OPT_MAX_SVI=100;SK_OPT_NCDF_HART_WEST=1;"
    "SK_NET_REDUCTION_FIRST=1;SK_FELIX_MAX_MCR_BP=100000"
)
NATIVE = CB._core is not None and CB._sk_contract_matches(CB._core) and all(
    hasattr(CB._core, fn) for fn in CB.STAGE_KERNELS.values())
needs_native = pytest.mark.skipif(not NATIVE, reason="apex_core with stage_kernels/2 is not built for this Python")
NODE = shutil.which("node")


def _norm(x):
    """Floats by their exact bits, tuples and lists alike."""
    if isinstance(x, bool) or x is None or isinstance(x, (int, str)):
        return x
    if isinstance(x, float):
        return ("f64", x.hex())
    if isinstance(x, (list, tuple)):
        return [_norm(v) for v in x]
    if isinstance(x, dict):
        return {k: _norm(v) for k, v in sorted(x.items())}
    raise TypeError(type(x))


def _outcome(fn, *args):
    try:
        return ("ok", _norm(fn(*args)))
    except ValueError as exc:
        return ("refused", str(exc))


# ================================================================================== random vector generators
def _sor_args(rng: random.Random):
    venues = tuple(
        (i, rng.randint(1, 10 ** rng.choice([4, 10, 14, 30])), rng.randint(0, 10 ** rng.choice([2, 10, 12, 20])),
         rng.choice([0, 1, 5, 10, 50, rng.randint(0, 10_000)]), rng.choice([U128, rng.randint(0, 10 ** 16)]),
         rng.choice([U128, rng.randint(0, 10 ** 16)]))
        for i in rng.sample(range(100), rng.randint(0, 9)))
    return (rng.random() < 0.5, rng.choice([0, rng.randint(1, 10 ** 13), U128]), venues)


def _net_args(rng: random.Random):
    scale = rng.choice([10, 10 ** 9, 10 ** 30, I128_MAX])
    return (tuple((rng.randint(0, 5), rng.randint(0, 3), rng.choice([-1, 1]) * rng.randint(0, scale), rng.random() < 0.3)
                  for _ in range(rng.randint(0, 30))),)


def _opt_args(rng: random.Random):
    svi = (rng.uniform(-0.05, 0.3), rng.uniform(0, 1.5), rng.uniform(-0.99, 0.99), rng.uniform(-0.3, 0.3), rng.uniform(1e-4, 0.8))
    spot = math.exp(rng.uniform(-25, 25))
    strike = spot * math.exp(rng.uniform(-3, 3))
    rv = rng.choice([0.0, rng.uniform(0, 3), 1e-200])
    args = [spot, strike, rng.choice([rng.uniform(1e-6, 5), 1e-9, 100.0]), rng.uniform(-0.3, 0.3), rng.random() < 0.5, svi, rv]
    if rng.random() < 0.05:
        args[rng.randrange(4)] = rng.choice([math.nan, math.inf, -math.inf, 0.0, -1.0])
    return tuple(args)


def _cl_args(rng: random.Random):
    lo = rng.randint(-443_636, 443_000)
    hi = min(lo + rng.randint(1, 80_000), 443_636) if rng.random() < 0.97 else lo
    cur = rng.randint(lo - 5_000, hi + 5_000)
    spot = rng.randint(lo - 9_000, hi + 9_000)
    amt = lambda: rng.choice([0, rng.randint(1, 10 ** 6), rng.randint(1, 10 ** 24), rng.randint(1, U128)])  # noqa: E731
    return ((amt(), amt(), lo, hi, cur, spot, rng.randint(0, 50_000), rng.choice([0, rng.randint(0, 10 ** 22)]),
             rng.choice([1, 30, 365, rng.randint(0, 40_000)])),)


def _dutch_args(rng: random.Random):
    n = rng.choice([1, 2, 3, 5, 64])
    asks = [rng.randint(0, 600_000 // max(n, 1) + 1) for _ in range(n)]
    fees = [rng.randint(0, 20_000) for _ in range(n if rng.random() < 0.97 else n + 1)]
    kelly = None if rng.random() < 0.3 else (rng.randint(0, 1_000_001), rng.randint(0, 1_000_000), rng.randint(0, 30_000),
                                             rng.randint(0, 1_000_001), rng.randint(0, 1_000_001), rng.randint(0, 10 ** 20))
    return (asks, fees, rng.choice([0, rng.randint(0, 10 ** 15), U128]), kelly)


GENERATORS = {
    "sor_split": (_sor_args, CB._sk_sor_py),
    "netting": (_net_args, CB._sk_netting_py),
    "options_svi": (_opt_args, CB._sk_options_py),
    "clmm_range": (_cl_args, CB._sk_clmm_py),
    "dutch_kelly": (_dutch_args, CB._sk_dutch_py),
}


# ================================================================================== contract and routing
def test_contract_text_is_identical_in_python_rust_and_js() -> None:
    assert CB.stage_kernels_contract() == GOLDEN_CONTRACT
    text = STAGE_RS.read_text(encoding="utf-8")
    for name in CB._SK_CONTRACT_FIELDS:
        assert f'("{name}",' in text, f"{name} missing from stage_kernels.rs contract()"
    twins = (ROOT / "rust" / "apex-napi" / "fleet_twins.mjs").read_text(encoding="utf-8")
    for name in CB._SK_CONTRACT_FIELDS:
        assert f'["{name}",' in twins, f"{name} missing from fleet_twins.mjs STAGE_KERNELS_CONSTS"
    if NATIVE:
        assert CB._core.stage_kernels_contract() == GOLDEN_CONTRACT


def test_status_reports_every_stage_kernel_and_forced_fallback(monkeypatch) -> None:
    st = CB.hot_path_status()["stage_kernels"]
    assert set(st["kernels"]) == set(CB.STAGE_KERNELS) and st["contract"] == GOLDEN_CONTRACT
    assert set(st["kernels"].values()) == ({"rust"} if NATIVE else {"python"})
    monkeypatch.setenv(CB.SWITCH, "0")
    off = CB._stage_kernels_status()
    assert set(off["kernels"].values()) == {"python"}
    assert all("switched off" in r for r in off["reasons"].values()) or CB._core is None


def test_a_stale_build_never_decides(monkeypatch) -> None:
    class Stale:
        def stage_kernels_contract(self):
            return GOLDEN_CONTRACT.replace("SK_CL_MAX_TICK=443636", "SK_CL_MAX_TICK=887272")

        def sk_sor_optimal_split(self, *a):                      # would answer wrongly if it were ever called
            raise AssertionError("a stale build must not be dispatched")

    monkeypatch.setattr(CB, "_core", Stale())
    monkeypatch.setenv(CB.SWITCH, "1")
    fn, why = CB._sk_route("sor_split")
    assert fn is None and "rules differ" in why
    out = CB.fast_sor_optimal_split(PX, [(1, 100 * PX, PX, 5, U128, U128)])
    assert out["filled_qty"] == PX


# ================================================================================== bit-for-bit parity
@needs_native
@pytest.mark.parametrize("kernel", sorted(GENERATORS))
def test_native_matches_python_twin_bit_for_bit(kernel: str) -> None:
    gen, twin = GENERATORS[kernel]
    native = getattr(CB._core, CB.STAGE_KERNELS[kernel])
    rng = random.Random(f"w60b6-{kernel}")
    refused = 0
    for i in range(1_500):
        args = gen(rng)
        r, t = _outcome(native, *args), _outcome(twin, *args)
        assert r == t, f"{kernel} vector {i}: {args!r}\n rust {r}\n twin {t}"
        refused += r[0] == "refused"
    assert 0 < refused < 1_400, f"{kernel}: {refused} refusals; the generator must reach both paths"


@pytest.mark.parametrize("forced_off", [False, True])
def test_public_wrappers_give_the_same_answer_native_or_forced_fallback(monkeypatch, forced_off: bool) -> None:
    if forced_off:
        monkeypatch.setenv(CB.SWITCH, "0")
        assert set(CB._stage_kernels_status()["kernels"].values()) == {"python"}
    sor = CB.fast_sor_optimal_split(12 * PX, [
        {"venue_id": 1, "best_px": 100 * PX, "depth_qty": 5 * PX, "taker_fee_bp": 5},
        (2, 9_995_000_000, 2 * PX, 10, U128, U128),
        {"venue_id": 3, "best_px": 10_002_000_000, "depth_qty": 10 * PX, "taker_fee_bp": 0},
    ])
    assert [f["qty"] for f in sor["fills"]] == [0, 2 * PX, 10 * PX]
    assert (sor["vwap_px"], sor["all_in_px"], sor["residual_qty"]) == (10_000_833_334, 10_002_499_167, 0)
    net = CB.fast_center_book_netting([(1, 5, 10, False), {"pod_id": 2, "asset_idx": 5, "signed_qty": -4, "is_reduction": True},
                                       (3, 5, 6, True), (4, 2, -7, False), (5, 2, 7, False)])
    assert [(a["exec_qty"], a["internal_qty"]) for a in net["attributions"]] == [(10, 0), (0, -4), (2, 4), (0, -7), (0, 7)]
    assert (net["gross_qty"], net["net_abs_qty"], net["cancelled_internal"], net["savings_bps"]) == (34, 12, 22, 6_470)
    opt = CB.fast_options_bs_svi_greeks(spot=100.0, strike=100.0, t_years=1.0, svi={"a": 0.04, "b": 0.0, "rho": 0.0, "m": 0.0,
                                                                                     "sigma": 0.1}, realized_vol=0.2)
    assert abs(opt["price"] - 7.965567455405804) < 1e-11 and abs(opt["iv"] - 0.2) < 1e-15
    cl = CB.fast_clmm_univ3_range_math(amount0=E18, amount1=E18, tick_lower=-600, tick_upper=600, tick_current=0, tick_spot=488,
                                       fee_apr_bp=2_000, gas_cost_token1=E18 // 100, horizon_days=30)
    assert cl["il_bp"] > 0 and cl["net_ev_apr_bp"] == 2_000 - cl["il_drag_bp"] - cl["gas_amort_bp"]
    db = CB.fast_pred_dutch_book_kelly([480_000, 490_000], [5_000, 5_000], budget_micro=1_000_000_000,
                                       kelly={"p_model": 600_000, "p_mkt": 500_000, "fee": 10_000, "max_frac": 100_000,
                                              "kelly_mult": 250_000, "bankroll": 1_000_000_000})
    assert (db["arb_edge_bp"], db["shares"], db["leg_costs"], db["guaranteed_profit"]) == (204, 1_020_408_161,
                                                                                          [494_897_959, 505_102_040], 20_408_162)
    assert db["kelly"] == {"edge": 90_000, "full_frac": 183_673, "frac": 45_918, "capped": False, "stake": 45_918_000,
                           "shares": 90_035_294, "expected_profit": 8_103_176}
    snapshot = json.dumps(_norm([sor, net, opt, cl, db]))
    if not forced_off:
        test_public_wrappers_give_the_same_answer_native_or_forced_fallback.native_snapshot = snapshot   # type: ignore[attr-defined]
    elif hasattr(test_public_wrappers_give_the_same_answer_native_or_forced_fallback, "native_snapshot"):
        assert snapshot == test_public_wrappers_give_the_same_answer_native_or_forced_fallback.native_snapshot


# ================================================================================== edge cases and refusals
@pytest.mark.parametrize("call, text", [
    (lambda: CB.fast_sor_optimal_split(0, [(1, PX, PX, 0, U128, U128)]), "total_qty must be positive"),
    (lambda: CB.fast_sor_optimal_split(1, []), "at least one venue is required"),
    (lambda: CB.fast_sor_optimal_split(1, [(1, 0, PX, 0, U128, U128)]), "best_px must be positive"),
    (lambda: CB.fast_sor_optimal_split(1, [(1, PX, PX, 10_000, U128, U128)]), "taker_fee_bp must be below 10000"),
    (lambda: CB.fast_sor_optimal_split(1, [(1, PX, PX, 0, U128, U128)] * 2), "duplicate venue_id"),
    (lambda: CB.fast_sor_optimal_split(1, [(i, PX, PX, 0, U128, U128) for i in range(65)]), "at most 64 venues"),
    (lambda: CB.fast_sor_optimal_split(1, [(1, -5, PX, 0, U128, U128)]), "best_px must be an int"),
    (lambda: CB.fast_sor_optimal_split(1, [(1, 1.5, PX, 0, U128, U128)]), "best_px must be an int"),
    (lambda: CB.fast_sor_optimal_split(1, [(1, True, PX, 0, U128, U128)]), "best_px must be an int"),
    (lambda: CB.fast_sor_optimal_split(1, [{"venue_id": 1, "best_px": PX, "depth": PX, "taker_fee_bp": 0}]), "unknown field"),
    (lambda: CB.fast_center_book_netting([]), "at least one intent is required"),
    (lambda: CB.fast_center_book_netting([(1, 0, 0, False)]), "signed_qty must be non-zero"),
    (lambda: CB.fast_center_book_netting([(1, 0, I128_MAX, False), (2, 0, I128_MAX, False)]), "overflow"),
    (lambda: CB.fast_center_book_netting([(1, 0, 5, 1)]), "is_reduction must be a bool"),
    (lambda: CB.fast_options_bs_svi_greeks(spot=math.nan, strike=1.0, t_years=1.0, svi=(0.04, 0.0, 0.0, 0.0, 0.1)),
     "non-finite: every option input must be finite"),
    (lambda: CB.fast_options_bs_svi_greeks(spot=1.0, strike=1.0, t_years=math.inf, svi=(0.04, 0.0, 0.0, 0.0, 0.1)),
     "non-finite: every option input must be finite"),
    (lambda: CB.fast_options_bs_svi_greeks(spot=1.0, strike=1.0, t_years=0.0, svi=(0.04, 0.0, 0.0, 0.0, 0.1)),
     "t_years must be in (0, 100]"),
    (lambda: CB.fast_options_bs_svi_greeks(spot=0.0, strike=1.0, t_years=1.0, svi=(0.04, 0.0, 0.0, 0.0, 0.1)),
     "spot must be within [1e-12, 1e12]"),
    (lambda: CB.fast_options_bs_svi_greeks(spot=1.0, strike=-1.0, t_years=1.0, svi=(0.04, 0.0, 0.0, 0.0, 0.1)),
     "strike must be within [1e-12, 1e12]"),
    (lambda: CB.fast_options_bs_svi_greeks(spot=1.0, strike=1.0, t_years=1.0, svi=(0.04, -0.1, 0.0, 0.0, 0.1)),
     "svi b must be in [0, 100]"),
    (lambda: CB.fast_options_bs_svi_greeks(spot=1.0, strike=1.0, t_years=1.0, svi=(0.04, 0.1, 1.0, 0.0, 0.1)),
     "svi rho must satisfy |rho| < 1"),
    (lambda: CB.fast_options_bs_svi_greeks(spot=1.0, strike=1.0, t_years=1.0, svi=(0.04, 0.1, 0.0, 0.0, 0.0)),
     "svi sigma must be in (0, 100]"),
    (lambda: CB.fast_options_bs_svi_greeks(spot=1.0, strike=1.0, t_years=1.0, svi=(-0.5, 0.1, 0.0, 0.0, 0.1)),
     "SVI total variance must be positive"),
    (lambda: CB.fast_options_bs_svi_greeks(spot="1", strike=1.0, t_years=1.0, svi=(0.04, 0.0, 0.0, 0.0, 0.1)), "spot must be a float"),
    (lambda: CB.fast_options_bs_svi_greeks(spot=True, strike=1.0, t_years=1.0, svi=(0.04, 0.0, 0.0, 0.0, 0.1)), "spot must be a float"),
    (lambda: CB.fast_clmm_univ3_range_math(amount0=1, amount1=1, tick_lower=0, tick_upper=443_637, tick_current=0),
     "tick must be within +-443636"),
    (lambda: CB.fast_clmm_univ3_range_math(amount0=1, amount1=1, tick_lower=10, tick_upper=10, tick_current=0),
     "tick_lower must be below tick_upper"),
    (lambda: CB.fast_clmm_univ3_range_math(amount0=0, amount1=0, tick_lower=0, tick_upper=10, tick_current=5),
     "amount0 and amount1 are both zero"),
    (lambda: CB.fast_clmm_univ3_range_math(amount0=E18, amount1=E18, tick_lower=0, tick_upper=10, tick_current=5, horizon_days=0),
     "horizon_days must be in 1..=36500"),
    (lambda: CB.fast_clmm_univ3_range_math(amount0=0, amount1=E18, tick_lower=100, tick_upper=200, tick_current=50),
     "liquidity floors to zero"),
    (lambda: CB.fast_clmm_univ3_range_math(amount0=U128, amount1=U128, tick_lower=0, tick_upper=1, tick_current=0), "overflow"),
    (lambda: CB.fast_pred_dutch_book_kelly([1], [0]), "a market has 2 to 64 outcomes"),
    (lambda: CB.fast_pred_dutch_book_kelly([1, 1], [0]), "asks and fees must have the same length"),
    (lambda: CB.fast_pred_dutch_book_kelly([0, 1], [0, 0]), "every ask must be in 1..=999999 micro"),
    (lambda: CB.fast_pred_dutch_book_kelly([1, 1], [1_000_000, 0]), "every fee must be below 1000000 micro"),
    (lambda: CB.fast_pred_dutch_book_kelly([1, 1], [0, 0], budget_micro=U128), "overflow"),
    (lambda: CB.fast_pred_dutch_book_kelly([1, 1], [0, 0], kelly={"p_model": 1, "p_mkt": 990_000, "fee": 10_000, "max_frac": 0,
                                                                  "bankroll": 1}), "p_mkt + fee must be below 1000000 micro"),
    (lambda: CB.fast_pred_dutch_book_kelly([1, 1], [0, 0], kelly={"p_model": 1, "p_mkt": 1}), "missing required field"),
])
def test_refusals_fail_closed_with_the_kernel_text(call, text: str) -> None:
    with pytest.raises(ValueError, match=re.escape(text)):
        call()


def test_float_primitives_are_accurate_and_match_libm() -> None:
    rng = random.Random(11)
    for _ in range(20_000):
        x = rng.uniform(-700, 700)
        assert abs(CB._sk_exp(x) / math.exp(x) - 1.0) < 4e-15
        y = math.exp(rng.uniform(-690, 690))
        assert abs(CB._sk_ln(y) - math.log(y)) <= 4e-15 * max(1.0, abs(math.log(y)))
        z = rng.uniform(-9, 9)
        ref = 0.5 * math.erfc(-z / math.sqrt(2.0))
        assert abs(CB._sk_ncdf(z) - ref) < 2e-15 + 2e-13 * ref
    assert CB._sk_ncdf(0.0) == 0.5 and CB._sk_ncdf(40.0) == 1.0 and CB._sk_ncdf(-40.0) == 0.0
    assert math.isnan(CB._sk_ln(0.0)) and math.isnan(CB._sk_ln(-1.0)) and math.isnan(CB._sk_exp(math.nan))
    assert CB._sk_exp(-800.0) == 0.0 and CB._sk_exp(710.0) == math.inf


def test_options_put_call_parity_and_greek_bounds() -> None:
    rng = random.Random(5)
    for _ in range(2_000):
        s = math.exp(rng.uniform(-3, 10))
        k = s * math.exp(rng.uniform(-1, 1))
        t, r = rng.uniform(0.01, 3), rng.uniform(-0.1, 0.1)
        svi = (rng.uniform(0.001, 0.2), rng.uniform(0, 1), rng.uniform(-0.9, 0.9), rng.uniform(-0.2, 0.2), rng.uniform(0.01, 0.5))
        c = CB._sk_options_py(s, k, t, r, True, svi, 0.5)
        p = CB._sk_options_py(s, k, t, r, False, svi, 0.5)
        assert abs((c[4] - p[4]) - (s - k * math.exp(-r * t))) < 1e-9 * max(s, k)
        assert 0.0 <= c[5] <= 1.0 and -1.0 <= p[5] <= 0.0 and c[6] >= 0.0 and c[7] >= 0.0
        assert c[6] == p[6] and c[7] == p[7]
        assert all(math.isfinite(v) for v in c + p)


def test_tick_math_golden_and_monotone() -> None:
    assert CB._sk_sqrt_at_tick(0) == 1 << 96
    assert CB._sk_sqrt_at_tick(1) == 79_232_123_823_359_799_118_286_999_568
    assert CB._sk_sqrt_at_tick(-1) == 79_224_201_403_219_477_170_569_942_574
    assert CB._sk_sqrt_at_tick(443_636) == 340_275_971_719_517_849_884_101_479_065_584_693_834 < 1 << 128
    # the 19 constants are Uniswap's: extended by its 20th, the chain reproduces MIN/MAX_SQRT_RATIO exactly
    consts = (*CB._SK_TICK_RATIO_Q128, 0x48a170391f7dc42444e8fa2)

    def full(tick: int) -> int:
        a = abs(tick)
        ratio = consts[0] if a & 1 else 1 << 128
        for i in range(1, 20):
            if a & (1 << i):
                ratio = (ratio * consts[i]) >> 128
        if tick > 0:
            ratio = ((1 << 256) - 1) // ratio
        return (ratio >> 32) + (1 if ratio & 0xFFFFFFFF else 0)

    assert full(-887_272) == 4_295_128_739
    assert full(887_272) == 1_461_446_703_485_210_103_287_273_052_203_988_822_378_723_970_342
    prev = 0
    for t in range(-443_636, 443_637, 1_009):
        s = CB._sk_sqrt_at_tick(t)
        assert s > prev and s == full(t)
        exact = math.sqrt(1.0001) ** t * 2 ** 96
        assert abs(s / exact - 1.0) < 1e-9
        prev = s


def test_netting_conserves_and_reductions_cross_first() -> None:
    rng = random.Random(3)
    for _ in range(500):
        intents = tuple((rng.randint(0, 6), rng.randint(0, 2), rng.choice([-1, 1]) * rng.randint(1, 10 ** 12), rng.random() < 0.4)
                        for _ in range(rng.randint(1, 40)))
        assets, attrs, gross, net_abs, cancelled, _bps = CB._sk_netting_py(intents)
        assert gross == net_abs + cancelled
        for a in assets:
            idx = [i for i, x in enumerate(intents) if x[1] == a[0]]
            assert sum(intents[i][2] for i in idx) == a[1] == sum(attrs[i][2] for i in idx)
            dominant = [i for i in idx if a[1] != 0 and (intents[i][2] > 0) == (a[1] > 0)]
            # a non-reduction on the dominant side crosses internally only once every dominant reduction did in full
            if any(not intents[i][3] and attrs[i][3] != 0 for i in dominant):
                assert all(attrs[i][2] == 0 for i in dominant if intents[i][3])
        for x, at in zip(intents, attrs):
            assert at[2] + at[3] == x[2]


def test_sor_margin_headroom_counts_the_taker_fee() -> None:
    """Wave 61 B3 regression: contract 1 capped only the notional by margin_headroom, so 3 units at 100 with a 5 bp fee filled
    300 + 0.15 against 300 of headroom. Contract 2 keeps notional + ceil fee <= headroom (both sides); the notional cap alone
    is unchanged. Checked on the public wrapper (Rust when built, else the twin) and on the twin directly."""
    venue = {"venue_id": 1, "best_px": 100 * PX, "depth_qty": 10 * PX, "taker_fee_bp": 5, "margin_headroom": 300 * PX}
    for is_buy in (True, False):
        wrapped = CB.fast_sor_optimal_split(5 * PX, [venue], is_buy=is_buy)["fills"][0]
        twin = CB._sk_sor_py(is_buy, 5 * PX, ((1, 100 * PX, 10 * PX, 5, U128, 300 * PX),))[0][0]
        assert (wrapped["qty"], wrapped["notional"], wrapped["fee"]) == twin[1:]
        assert twin[1] == 299_850_074
        assert twin[2] + twin[3] <= 300 * PX
    buy = CB.fast_sor_optimal_split(5 * PX, [venue])["fills"][0]
    assert (buy["notional"], buy["fee"]) == (29_985_007_400, 14_992_504)
    # the notional cap alone still admits notional == cap (fee not counted there)
    capped = CB.fast_sor_optimal_split(5 * PX, [{**venue, "margin_headroom": U128, "max_notional_cap": 300 * PX}])["fills"][0]
    assert (capped["qty"], capped["notional"]) == (3 * PX, 300 * PX)
    # exact boundary: headroom == notional + fee fills in full, one unit less does not
    exact = 300 * PX + 15_000_000
    assert CB.fast_sor_optimal_split(3 * PX, [{**venue, "margin_headroom": exact}])["filled_qty"] == 3 * PX
    assert CB.fast_sor_optimal_split(3 * PX, [{**venue, "margin_headroom": exact - 1}])["filled_qty"] < 3 * PX
    rng = random.Random(61)
    checked = 0
    for _ in range(2_000):
        is_buy, total, venues = _sor_args(rng)
        try:
            fills = CB._sk_sor_py(is_buy, total, venues)[0]
        except ValueError:
            continue
        for v, (_vid, _qty, notional, fee) in zip(venues, fills):
            assert notional <= v[4] and notional + fee <= v[5]
            checked += 1
    assert checked > 1_000


def test_sor_dutch_and_clmm_never_create_value() -> None:
    rng = random.Random(9)
    for _ in range(500):
        is_buy, total, venues = _sor_args(rng)
        try:
            fills, filled, residual, gross, fees, all_in, *_ = CB._sk_sor_py(is_buy, total, venues)
        except ValueError:
            continue
        assert filled + residual == total and sum(f[1] for f in fills) == filled and all_in == (gross + fees if is_buy else gross - fees)
        asks, fees_, budget, kelly = _dutch_args(rng)
        try:
            out = CB._sk_dutch_py(asks, fees_, budget, kelly)
        except ValueError:
            continue
        assert out[5] <= budget and sum(out[4]) == out[5]
    for _ in range(500):
        (p,) = _cl_args(rng)
        try:
            _sq, (liq, u0, u1, _s0, _s1), (_entry, _pos, hodl), (il, _d, _g, _n), _r = CB._sk_clmm_py(p)
        except ValueError:
            continue
        assert liq > 0 and u0 <= p[0] and u1 <= p[1]
        if hodl >= 10_000:                                # below that, one unit of rounding dust is already a basis point
            assert il >= -1, (p, il)


# ================================================================================== latency (informational, generous bounds)
def _median_us(fn, args, n: int = 300) -> float:
    for _ in range(30):
        fn(*args)
    xs = []
    for _ in range(n):
        t0 = time.perf_counter_ns()
        fn(*args)
        xs.append((time.perf_counter_ns() - t0) / 1_000)
    return statistics.median(xs)


def test_latency_benchmark_python_twin_and_native() -> None:
    rng = random.Random(1)
    vectors = {
        "sor_split": (True, 12 * PX, tuple((i, (100 + i) * PX, 5 * PX, 5, U128, U128) for i in range(8))),
        "netting": (tuple((i % 4, i % 3, (-1) ** i * (i + 1) * PX, i % 5 == 0) for i in range(32)),),
        "options_svi": (2_500.0, 2_700.0, 0.25, 0.05, True, (0.02, 0.4, -0.3, 0.05, 0.2), 0.5),
        "clmm_range": ((E18, E18, -600, 600, 0, 488, 2_000, E18 // 100, 30),),
        "dutch_kelly": ([480_000, 490_000], [5_000, 5_000], 1_000_000_000, (600_000, 500_000, 10_000, 100_000, 250_000, 10 ** 9)),
    }
    report = {}
    for kernel, args in vectors.items():
        twin = GENERATORS[kernel][1]
        report[kernel] = {"python_us": _median_us(twin, args)}
        if NATIVE:
            native = getattr(CB._core, CB.STAGE_KERNELS[kernel])
            assert _norm(native(*args)) == _norm(twin(*args))
            report[kernel]["rust_us"] = _median_us(native, args)
            assert report[kernel]["rust_us"] < 1_000, report
    assert all(math.isfinite(v["python_us"]) and v["python_us"] < 50_000 for v in report.values()), report
    print(json.dumps(report, indent=1))
    del rng


# ================================================================================== static scope
def test_stage_kernels_rs_is_pure() -> None:
    text = STAGE_RS.read_text(encoding="utf-8")
    code = "\n".join(line.split("//")[0] for line in text.splitlines())
    for banned in ("unsafe", "std::net", "std::fs", "std::process", "SystemTime", "Instant::now", "std::env", "thread::"):
        assert banned not in code, banned
    assert "pub mod stage_kernels;" in (ROOT / "rust" / "apex-core" / "src" / "lib.rs").read_text(encoding="utf-8")
    assert "crate::stage_kernels::pybind::register(m)?;" in (ROOT / "rust" / "apex-core" / "src" / "py.rs").read_text(encoding="utf-8")


# ================================================================================== Node: the 17th kernel and the v3 wiring
def _node(script: str, env_extra: dict | None = None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not re.search(r"ARMED|KEY|SECRET|TOKEN|RPC|URL", k, re.I)}
    env.update(env_extra or {})
    return subprocess.run([NODE, "--input-type=module", "-e", script], cwd=ROOT, env=env, capture_output=True, text=True,
                          timeout=180)


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_js_twin_contract_matches_python() -> None:
    p = _node('import * as T from "./rust/apex-napi/fleet_twins.mjs"; console.log(T.STAGE_KERNELS_CONTRACT);')
    assert p.returncode == 0, p.stderr
    assert p.stdout.strip() == GOLDEN_CONTRACT


ATOM_EQUIVALENCE = r"""
const S = await import("./mev_bot/v3/atom_oev_solver.mjs");
const B = (await import("./rust/apex-napi/index.mjs")).default;
const bridge = B.stageLoaded ? B : null;
let x = 0x60b6n;
const rnd = (bits) => { let o = 0n; for (let g = 0; g < bits; g += 64) { x ^= x >> 12n; x = BigInt.asUintN(64, x ^ (x << 25n)); x ^= x >> 27n; o = (o << 64n) | BigInt.asUintN(64, x * 0x2545f4914f6cdd1dn); } return BigInt.asUintN(bits, o); };
const pick = (xs) => xs[Number(rnd(16) % BigInt(xs.length))];
const ser = (v) => JSON.stringify(v, (k, y) => (typeof y === "bigint" ? y.toString() : y));
const E18 = 10n ** 18n;
let n = 0, mismatches = 0, nativeAnswered = 0;
for (let i = 0; i < 6000; i += 1) {
  const floor = 1n + (rnd(16) % 9000n);
  const cfg = { solvers: pick([0n, 1n, 2n, 6n, 20n, rnd(14)]), shareFloorBps: floor, shareCeilBps: pick([floor, floor + rnd(10) > 9999n ? 9999n : floor + rnd(10)]),
    perTxCapWei: pick([0n, rnd(40), rnd(64), 10n ** 40n]), dailyCapWei: pick([0n, rnd(64), rnd(100), 10n ** 40n]), minNetWei: pick([1n, rnd(20) + 1n, E18 / 100n]) };
  const value = rnd(pick([8, 40, 64, 70, 140]));
  const args = { grossBonusWei: value, costWei: pick([0n, rnd(30), value]), spentTodayWei: pick([0n, rnd(64)]),
    tokenRawPerHype: pick([E18, rnd(64), rnd(200), 0n, null, "abc", "-1"]) };
  const js = S.evalAtomBidJs(args, cfg);
  const nat = S.evalAtomBidNative(args, cfg, bridge);
  if (nat !== null) { nativeAnswered += 1; if (ser(nat) !== ser(js)) mismatches += 1; }
  if (ser(S.evalAtomBid(args, cfg)) !== ser(js)) mismatches += 1;
  n += 1;
}
const felix = await import("./mev_bot/v3/v3_felix_ws_keeper.mjs");
const troves = [[1000n, 1050n], [1000n, 1200n], [1000n, 900n], [100n, 104n]].map(([d, c]) => ({ debt_wei: d * E18, collateral_value_wei: c * E18, liq_bonus_bp: 500n, gas_cost_wei: E18 }));
const scored = felix.scoreFelixTroveBatch({ mcrBp: 11000n, troves });
console.log(ser({ n, mismatches, nativeAnswered, nativeLoaded: B.stageLoaded, atomEngine: S.atomKernelStatus().engine,
  felixEngine: felix.felixKernelStatus().engine, scoredEngine: scored.engine, picked: scored.profitable_indices, total: scored.total_net_profit_wei }));
"""


def _mev_bot_deps() -> bool:
    return (ROOT / "mev_bot" / "node_modules" / "ethers").is_dir()


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.skipif(not _mev_bot_deps(), reason="mev_bot/node_modules (ethers) is not installed in this checkout")
@pytest.mark.parametrize("disabled", [False, True])
def test_atom_solver_native_path_equals_exact_bigint_rule(disabled: bool) -> None:
    p = _node(ATOM_EQUIVALENCE, {"APEX_NAPI_DISABLE": "1"} if disabled else {"APEX_NAPI_DISABLE": "0", "APEX_RUST_CORE": "1"})
    assert p.returncode == 0, p.stderr
    out = json.loads(p.stdout.strip().splitlines()[-1])
    assert out["mismatches"] == 0, out
    assert out["picked"] == ["0", "3"] and out["total"] == str(52 * E18)
    if disabled or not out["nativeLoaded"]:
        assert out["atomEngine"] == "js" and out["felixEngine"] == "js_twin" and out["scoredEngine"] == "js_twin"
    else:
        assert out["atomEngine"] == "rust" and out["felixEngine"] == "rust" and out["scoredEngine"] == "rust"
        assert out["nativeAnswered"] > 500, out
