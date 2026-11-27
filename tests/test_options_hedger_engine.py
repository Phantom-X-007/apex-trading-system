import ast
import json
import math
import random
import re
import subprocess
import sys
from copy import deepcopy
from dataclasses import asdict, replace
from decimal import Context, Decimal as D, ROUND_UP, localcontext
from pathlib import Path

import pytest

from apex import options_hedger_engine as engine
from apex.replay_harness import prove_causality


HOUR = 3_600_000
DAY = 24 * HOUR
NOW = 1_767_355_200_000  # Friday, 2026-01-02 12:00 UTC
ADDRESS = "0x" + "ab" * 20
HP = Context(prec=60)


def leg(**changes):
    return replace(engine.OptionPositionLeg(
        leg_id="btc-c100k", underlying="BTC", option_type="CALL", strike=D("100000"),
        expiry_ms=NOW + 7 * DAY, contracts=D("1"), contract_multiplier=D("1"), iv=D("0.6"),
        underlying_spot=D("100000"), rate=D("0.04"), carry_yield=D("0.01"),
        mark_price_usd=D("3200"), timestamp_ms=NOW - 1_000,
    ), **changes)


def perp(**changes):
    return replace(engine.PerpDeltaLeg(
        leg_id="btc-perp", underlying="BTC", quantity=D("1"), mark_price=D("100050"),
        timestamp_ms=NOW - 1_000,
    ), **changes)


def instrument(**changes):
    return replace(engine.HedgeInstrument(
        underlying="BTC", lot_size=D("0.001"), taker_fee_bps=D("4.5"), slippage_bps=D("2"),
        mark_price=D("100000"), timestamp_ms=NOW - 1_000,
    ), **changes)


def book(*legs, perps=()):
    return engine.aggregate_options_book(legs, perps, now_ms=NOW)


def plan(b, instruments=None, **kwargs):
    return engine.plan_dynamic_hedge(
        b, now_ms=NOW, instruments=[instrument()] if instruments is None else instruments, **kwargs)


def greeks(option_type="CALL", **changes):
    params = dict(spot=D(100), strike=D(105), years=D("0.5"), iv=D("0.45"), rate=D("0.03"),
                  carry_yield=D("0.01"))
    params.update(changes)
    return engine.black_scholes_greeks(option_type=option_type, **params)


def close(a, b, rel=D("1e-8")):
    return abs(a - b) <= rel * max(abs(b), D("1e-12"))


def mixed_book_legs():
    return [
        leg(leg_id="short-call", contracts=D("-10")),
        leg(leg_id="long-put", option_type="PUT", strike=D("95000"), contracts=D("3"),
            expiry_ms=NOW + 30 * DAY, iv=D("0.65")),
        leg(leg_id="short-put", option_type="PUT", strike=D("99500"), contracts=D("-2"),
            expiry_ms=NOW + 20 * HOUR, iv=D("0.58")),
        leg(leg_id="eth-short-call", underlying="ETH", strike=D("4200"), underlying_spot=D("4000"),
            contracts=D("-40"), iv=D("0.75"), mark_price_usd=D("70")),
    ]


# --- invariants ---------------------------------------------------------------


def test_paper_only_invariants():
    assert engine.PAPER_SHADOW_ONLY is True
    assert engine.LIVE_ORDER_CAPABLE is False
    assert engine.THREE_PLANE_ISOLATED is True
    assert engine.SCHEMA == "apex.options_hedger.v1"


def test_module_imports_no_live_ledger_network_or_float_math():
    tree = ast.parse(Path(engine.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    forbidden = ("apex", "requests", "urllib", "http", "socket", "ssl", "httpx", "aiohttp",
                 "websocket", "websockets", "numpy", "scipy", "math", "random", "time", "datetime")
    assert not [name for name in imported for prefix in forbidden
                if name == prefix or name.startswith(prefix + ".")]
    assert not [node for node in ast.walk(tree)
                if isinstance(node, ast.Constant) and isinstance(node.value, float)]


# --- exact Decimal normal distribution ------------------------------------------


def _pi(prec):
    with localcontext() as ctx:
        ctx.prec = prec + 10
        lasts, t, s, n, na, d, da = 0, D(3), D(3), 1, 0, 0, 24
        while s != lasts:
            lasts = s
            n, na = n + na, na + 8
            d, da = d + da, da + 32
            t = (t * n) / d
            s += t
        ctx.prec = prec
        return +s


def _reference_cdf(x, prec=130):
    """Independent alternating Maclaurin series for erf at high precision."""
    with localcontext() as ctx:
        ctx.prec = prec
        z = D(x) / D(2).sqrt()
        total = term = z
        n = 0
        while True:
            n += 1
            term = -term * z * z / n
            add = term / (2 * n + 1)
            total += add
            if abs(add) < D(10) ** -(prec + 5):
                break
        return (1 + 2 * total / _pi(prec).sqrt()) / 2


def test_normal_pdf_matches_independent_pi():
    with localcontext(HP):
        expected = 1 / (2 * _pi(80)).sqrt()
    assert abs(engine.normal_pdf(0) - expected) < D("1e-58")
    with localcontext(HP):
        assert abs(engine.normal_pdf("1.5") - expected * D("-1.125").exp()) < D("1e-58")


@pytest.mark.parametrize("x", ["-6", "-5", "-4.9999999999", "-3", "-1.5", "-0.25", "0",
                               "0.3", "1", "2.5", "4.999", "5", "5.5", "6"])
def test_normal_cdf_matches_independent_erf_series(x):
    assert abs(engine.normal_cdf(x) - _reference_cdf(x)) < D("1e-50")


@pytest.mark.parametrize("x", [10, 20, 37])
def test_normal_cdf_tails_are_computed_directly(x):
    expected = math.erfc(x / math.sqrt(2)) / 2
    lower = engine.normal_cdf(-x)
    assert lower > 0
    assert abs(float(lower) / expected - 1) < 1e-12
    with localcontext(HP):
        assert engine.normal_cdf(x) == 1 - lower


def test_normal_cdf_symmetry_and_clamps():
    for x in ("0.5", "4.9", "5", "7.5", "30"):
        with localcontext(HP):
            assert abs(engine.normal_cdf(x) + engine.normal_cdf("-" + x) - 1) < D("1e-55")
    assert engine.normal_cdf(51) == 1 and engine.normal_cdf(-51) == 0
    assert engine.normal_pdf(51) == 0


@pytest.mark.parametrize("bad", [0.5, True, "NaN", D("Infinity"), None])
def test_normal_cdf_rejects_non_decimal_input(bad):
    with pytest.raises(engine.OptionsTelemetryError):
        engine.normal_cdf(bad)


# --- pricing and Greeks ------------------------------------------------------------


def test_textbook_black_scholes_reference_values():
    call = greeks(spot=D(100), strike=D(100), years=D(1), iv=D("0.2"), rate=D("0.05"), carry_yield=D(0))
    put = greeks("PUT", spot=D(100), strike=D(100), years=D(1), iv=D("0.2"), rate=D("0.05"), carry_yield=D(0))
    assert abs(call.fair_value - D("10.450583572185565")) < D("1e-12")
    assert abs(put.fair_value - D("5.573526022256971")) < D("1e-12")


@pytest.mark.parametrize(("spot", "strike", "years", "iv", "rate", "carry"), [
    ("100", "105", "0.5", "0.45", "0.03", "0.01"),
    ("100000", "90000", "0.002283105", "0.55", "0.04", "0.02"),
    ("4000", "4400", "2", "1.2", "0", "0.05"),
    ("1", "0.5", "0.0001", "3", "-0.01", "0.1"),
    ("50", "50", "0.000001", "0.3", "0.05", "0"),
])
def test_put_call_parity(spot, strike, years, iv, rate, carry):
    kwargs = dict(spot=D(spot), strike=D(strike), years=D(years), iv=D(iv), rate=D(rate), carry_yield=D(carry))
    call, put = greeks("CALL", **kwargs), greeks("PUT", **kwargs)
    with localcontext(HP):
        forward_parity = D(spot) * (-D(carry) * D(years)).exp() - D(strike) * (-D(rate) * D(years)).exp()
        assert abs((call.fair_value - put.fair_value) - forward_parity) < D("1e-8")
        assert abs((call.fair_value - put.fair_value) - forward_parity) < D("1e-40")
        assert abs(call.delta - put.delta - (-D(carry) * D(years)).exp()) < D("1e-40")
        assert call.gamma == put.gamma and call.vega == put.vega


def test_black76_is_bsm_with_carry_equal_to_rate():
    forward, strike, years, iv, rate = D("101000"), D("99000"), D("0.25"), D("0.6"), D("0.05")
    g = engine.black76_greeks(option_type="CALL", forward=forward, strike=strike, years=years, iv=iv, rate=rate)
    with localcontext(HP):
        d1 = ((forward / strike).ln() + iv * iv / 2 * years) / (iv * years.sqrt())
        d2 = d1 - iv * years.sqrt()
        discount = (-rate * years).exp()
        expected = discount * (forward * engine.normal_cdf(d1) - strike * engine.normal_cdf(d2))
        assert abs(g.fair_value - expected) < D("1e-45")
        assert abs(g.delta - discount * engine.normal_cdf(d1)) < D("1e-45")


def _fd(fn, x, h):
    with localcontext(HP):
        return (fn(x + h) - fn(x - h)) / (2 * h)


FD_CASES = [
    dict(spot=D(100), strike=D(105), years=D("0.5"), iv=D("0.45"), rate=D("0.03"), carry_yield=D("0.01")),
    dict(spot=D(100000), strike=D(98000), years=D("0.02"), iv=D("0.65"), rate=D("0.04"), carry_yield=D("0.02")),
]


def _shift(case, **changes):
    return {**case, **changes}


@pytest.mark.parametrize("option_type", ["CALL", "PUT"])
@pytest.mark.parametrize("case", FD_CASES)
@pytest.mark.parametrize("greek", ["delta", "gamma", "vega", "theta", "vanna", "volga"])
def test_analytic_greeks_match_central_finite_differences(greek, case, option_type):
    def at(**changes):
        return engine.black_scholes_greeks(option_type=option_type, **_shift(case, **changes))

    s, sigma, years = case["spot"], case["iv"], case["years"]
    hs, hv, ht = s * D("1e-7"), D("1e-7"), years * D("1e-7")
    if greek == "delta":
        numeric = _fd(lambda x: at(spot=x).fair_value, s, hs)
    elif greek == "gamma":
        numeric = _fd(lambda x: at(spot=x).delta, s, hs)
    elif greek == "vega":
        numeric = _fd(lambda x: at(iv=x).fair_value, sigma, hv) / 100
    elif greek == "theta":
        numeric = -_fd(lambda x: at(years=x).fair_value, years, ht) / 365
    elif greek == "vanna":
        numeric = _fd(lambda x: at(iv=x).delta, sigma, hv) / 100
    else:
        numeric = _fd(lambda x: at(iv=x).vega, sigma, hv) / 100
    assert close(getattr(at(), greek), numeric)


def test_intrinsic_extrinsic_and_bounds():
    call = greeks(spot=D(120), strike=D(100), carry_yield=D(0))
    put = greeks("PUT", spot=D(60), strike=D(100), rate=D("0.2"))
    with localcontext(HP):
        assert call.intrinsic_value == 20 and call.extrinsic_value == call.fair_value - 20
        assert call.fair_value > call.intrinsic_value
        # A deep in-the-money European put is worth less than exercise value when rates are high.
        assert put.intrinsic_value == 40 and put.extrinsic_value == put.fair_value - 40 < 0
    otm = greeks(strike=D(1_000_000))
    assert otm.intrinsic_value == 0 and otm.fair_value >= 0 and otm.delta < D("1e-30")
    itm = greeks(strike=D(1), carry_yield=D(0))
    assert abs(itm.delta - 1) < D("1e-30") and itm.gamma < D("1e-30")


def test_greeks_stay_finite_one_millisecond_before_expiry():
    g = greeks(spot=D(100), strike=D(100), years=D(1) / (365 * DAY))
    assert all(getattr(g, name).is_finite() for name in ("fair_value", "delta", "gamma", "vega", "theta"))
    assert g.gamma > 1000 * greeks(spot=D(100), strike=D(100)).gamma


@pytest.mark.parametrize("changes", [
    {"years": D(0)}, {"iv": D(0)}, {"iv": D("-0.1")}, {"spot": D(0)}, {"option_type": "FORWARD"},
])
def test_pricing_function_fails_closed(changes):
    changes = dict(changes)
    option_type = changes.pop("option_type", "CALL")
    with pytest.raises(engine.OptionsTelemetryError):
        greeks(option_type, **changes)


# --- priced legs and book aggregation ----------------------------------------------


def test_leg_position_greeks_scale_by_signed_units():
    priced = engine.price_option_leg(leg(contracts=D("-3"), contract_multiplier=D("0.1")), now_ms=NOW)
    g, q, s = priced.greeks, D("-0.3"), D(100000)
    with localcontext(HP):
        assert priced.quantity_units == q
        assert priced.delta_units == g.delta * q
        assert priced.dollar_delta_usd == g.delta * q * s
        assert priced.gamma_units_per_usd == g.gamma * q
        assert priced.dollar_gamma_1pct_usd == g.gamma * q * s * s / 100
        assert priced.dollar_vega_1vol_usd == g.vega * q
        assert priced.daily_theta_usd == g.theta * q
        assert priced.dollar_vanna_1vol_usd == g.vanna * q * s
        assert priced.dollar_volga_1vol_usd == g.volga * q
        assert priced.fair_value_usd == g.fair_value * q
        assert priced.mark_value_usd == D("3200") * q
        assert priced.model_edge_usd == (D("3200") - g.fair_value) * q


def test_time_to_expiry_uses_now_ms_and_calendar_days():
    priced = engine.price_option_leg(leg(expiry_ms=NOW + 36 * HOUR, timestamp_ms=NOW - 250_000), now_ms=NOW)
    assert priced.dte_hours == 36
    with localcontext(HP):
        assert priced.years_to_expiry == D(36) / 8760


def test_short_option_signs():
    priced = engine.price_option_leg(leg(contracts=D("-2")), now_ms=NOW)
    assert priced.gamma_units_per_usd < 0 and priced.dollar_gamma_1pct_usd < 0
    assert priced.dollar_vega_1vol_usd < 0 and priced.daily_theta_usd > 0
    assert priced.delta_units < 0


def test_mapping_input_matches_dataclass():
    as_strings = {key: (str(value) if isinstance(value, D) else value) for key, value in asdict(leg()).items()}
    assert engine.price_option_leg(as_strings, now_ms=NOW) == engine.price_option_leg(leg(), now_ms=NOW)


def test_book_totals_are_exact_sums_of_legs():
    b = book(*mixed_book_legs(), perps=[perp()])
    with localcontext(HP):
        for field in ("dollar_gamma_1pct_usd", "dollar_vega_1vol_usd", "daily_theta_usd",
                      "dollar_vanna_1vol_usd", "dollar_volga_1vol_usd", "fair_value_usd", "mark_value_usd"):
            assert getattr(b.totals, field) == sum(getattr(leg_, field) for leg_ in b.option_legs)
            assert abs(getattr(b.totals, field) - sum(getattr(u, field) for u in b.underlyings)) < D("1e-40")
        expected_delta = sum(leg_.dollar_delta_usd for leg_ in b.option_legs) + D("100050")
        assert b.totals.dollar_delta_usd == expected_delta


def test_book_greeks_are_linear_across_disjoint_sub_books():
    legs = mixed_book_legs()
    whole, left, right = book(*legs, perps=[perp()]), book(*legs[:2], perps=[perp()]), book(*legs[2:])
    with localcontext(HP):
        for field in asdict(whole.totals):
            total = getattr(left.totals, field) + getattr(right.totals, field)
            assert abs(getattr(whole.totals, field) - total) < D("1e-40")


def test_perp_legs_net_delta_per_underlying():
    b = book(leg(contracts=D("-4")), perps=[perp(quantity=D("1.5")), perp(leg_id="p2", quantity=D("-0.25"))])
    u, = b.underlyings
    assert u.perp_leg_count == 2 and u.perp_delta_units == D("1.25")
    with localcontext(HP):
        assert u.net_delta_units == u.option_delta_units + D("1.25")
        assert u.dollar_delta_usd == b.option_legs[0].dollar_delta_usd + D("1.25") * D("100050")
    assert u.short_option_leg_count == 1


def test_book_is_independent_of_input_order():
    legs = mixed_book_legs()
    shuffled = legs[::-1]
    random.Random(7).shuffle(shuffled)
    assert book(*legs, perps=[perp()]) == book(*shuffled, perps=[perp()])


def test_empty_book_is_flat():
    b = book()
    assert b.option_legs == () and b.underlyings == ()
    assert all(value == 0 for value in asdict(b.totals).values())


@pytest.mark.parametrize("legs, perps", [
    ([leg(), leg()], []),
    ([leg(leg_id="x")], [perp(leg_id="x")]),
    ([leg(), leg(leg_id="other", underlying_spot=D("100001"))], []),
])
def test_duplicate_ids_and_inconsistent_spot_fail_closed(legs, perps):
    with pytest.raises(engine.OptionsTelemetryError):
        book(*legs, perps=perps)


BAD_LEG_CHANGES = [
    {"iv": D(0)}, {"iv": D("-0.2")}, {"iv": D("NaN")}, {"iv": D("Infinity")}, {"iv": True},
    {"iv": 0.5}, {"iv": D(11)}, {"iv": None}, {"underlying_spot": D(0)}, {"underlying_spot": D(-1)},
    {"underlying_spot": "NaN"}, {"underlying_spot": "-Infinity"}, {"strike": D(0)},
    {"strike": D("1e-40")}, {"contracts": "Infinity"}, {"contracts": False},
    {"contract_multiplier": D(0)}, {"option_type": "STRADDLE"}, {"option_type": None},
    {"expiry_ms": NOW}, {"expiry_ms": NOW - 1}, {"expiry_ms": True},
    {"expiry_ms": NOW + 11 * 365 * DAY}, {"timestamp_ms": NOW + 1},
    {"timestamp_ms": NOW - 300_001}, {"timestamp_ms": float(NOW)}, {"mark_price_usd": D(-1)},
    {"rate": D(2)}, {"carry_yield": "sNaN"}, {"leg_id": ""}, {"leg_id": "bad\nid"},
    {"underlying": 7},
]


@pytest.mark.parametrize("changes", BAD_LEG_CHANGES)
def test_invalid_option_leg_fails_closed(changes):
    with pytest.raises(engine.OptionsTelemetryError):
        engine.price_option_leg(leg(**changes), now_ms=NOW)


@pytest.mark.parametrize("mutate", [
    lambda row: row.pop("iv"),
    lambda row: row.update(vega_override="1"),
])
def test_missing_or_unexpected_mapping_fields_fail_closed(mutate):
    row = asdict(leg())
    mutate(row)
    with pytest.raises(engine.OptionsTelemetryError):
        engine.aggregate_options_book([row], now_ms=NOW)


@pytest.mark.parametrize("changes", [
    {"quantity": D("NaN")}, {"mark_price": D(0)}, {"timestamp_ms": NOW + 1},
    {"timestamp_ms": NOW - 300_001}, {"quantity": 1.0},
])
def test_invalid_perp_leg_fails_closed(changes):
    with pytest.raises(engine.OptionsTelemetryError):
        book(leg(), perps=[perp(**changes)])


@pytest.mark.parametrize("now", [True, -1, 1.5, "1767355200000"])
def test_now_ms_must_be_an_integer(now):
    with pytest.raises(engine.OptionsTelemetryError):
        engine.aggregate_options_book([leg()], now_ms=now)


# --- three-plane isolation and masking -------------------------------------------


@pytest.mark.parametrize("key", ["private_key", "apiSecret", "Customer-Email", "customer_id",
                                 "mnemonic", "seed_phrase", "password", "email", "passport", "token"])
def test_forbidden_keys_refused_without_echoing_value(key):
    row = {**asdict(leg()), key: "TOPSECRETVALUE"}
    with pytest.raises(engine.ThreePlaneIsolationError) as caught:
        engine.aggregate_options_book([row], now_ms=NOW)
    assert "TOPSECRETVALUE" not in str(caught.value)


def test_forbidden_keys_refused_in_every_input_and_never_degraded():
    with pytest.raises(engine.ThreePlaneIsolationError):
        engine.build_options_hedger_snapshot([leg()], [{**asdict(perp()), "wallet_private_key": "x"}], now_ms=NOW)
    with pytest.raises(engine.ThreePlaneIsolationError):
        engine.build_options_hedger_snapshot([leg()], [], [{**asdict(instrument()), "customerOrders": []}],
                                             now_ms=NOW)


def test_addresses_in_labels_are_masked_with_stable_identity():
    upper = "0x" + "AB" * 20
    other = "0x" + "cd" * 20
    b = book(leg(leg_id=f"vault-{ADDRESS}"), leg(leg_id=f"desk-{other}", strike=D("101000")))
    masked = {priced.leg.leg_id for priced in b.option_legs}
    expected = engine.price_option_leg(leg(leg_id=f"vault-{upper}"), now_ms=NOW).leg.leg_id
    assert expected in masked and len(masked) == 2
    assert all(re.fullmatch(r"(vault|desk)-\[redacted\]-[0-9a-f]{16}", item) for item in masked)
    snapshot = engine.build_options_hedger_snapshot([leg(leg_id=f"vault-{ADDRESS}")], now_ms=NOW)
    text = json.dumps(snapshot)
    assert "0x" not in text and engine.verify_options_hedger_snapshot(snapshot)


# --- spot x vol stress ladder ---------------------------------------------------------


def cell(ladder, shock, shift):
    return next(c for c in ladder.cells if c.spot_shock_pct == shock and c.iv_shift_vol == shift)


def test_ladder_grid_shape_and_exact_zero_base_cell():
    ladder = engine.compute_spot_vol_ladder(book(*mixed_book_legs(), perps=[perp()]))
    assert [(c.spot_shock_pct, c.iv_shift_vol) for c in ladder.cells] == [
        (D(s), D(v)) for s in (-20, -10, -5, 0, 5, 10, 20) for v in (-10, 0, 10, 25)]
    base = cell(ladder, 0, 0)
    assert base.pnl_usd == 0 and all(item.pnl_usd == 0 for item in base.pnl_by_underlying)
    assert [item.underlying for item in base.pnl_by_underlying] == ["BTC", "ETH"]


def test_ladder_cell_is_a_full_revaluation():
    b = book(leg(contracts=D("-2")))
    priced, = b.option_legs
    ladder = engine.compute_spot_vol_ladder(b)
    common = dict(option_type="CALL", strike=D(100000), years=priced.years_to_expiry, rate=D("0.04"),
                  carry_yield=D("0.01"))
    shocked = engine.black_scholes_greeks(spot=D(90000), iv=D("0.7"), **common).fair_value
    base = engine.black_scholes_greeks(spot=D(100000), iv=D("0.6"), **common).fair_value
    with localcontext(HP):
        assert abs(cell(ladder, -10, 10).pnl_usd - (shocked - base) * -2) < D("1e-40")
        assert sum((c.pnl_usd for c in cell(ladder, -10, 10).pnl_by_underlying), D(0)) == \
            cell(ladder, -10, 10).pnl_usd


def test_short_straddle_worst_case_and_short_gamma_flag():
    b = book(leg(contracts=D("-5")), leg(leg_id="put", option_type="PUT", contracts=D("-5")))
    ladder = engine.compute_spot_vol_ladder(b)
    assert ladder.worst_case_pnl_usd == min(c.pnl_usd for c in ladder.cells) < 0
    assert ladder.worst_case_scenario.spot_shock_pct in (D(-20), D(20))
    assert ladder.worst_case_scenario.iv_shift_vol == 25
    assert ladder.short_gamma_convexity_flag is True
    assert ladder.gamma_bleed_shock.spot_shock_pct in (D(-20), D(20))
    assert ladder.gamma_bleed_shock.convexity_pnl_usd == min(p.convexity_pnl_usd for p in ladder.convexity)
    assert ladder.best_case_scenario.iv_shift_vol == -10


def test_long_straddle_is_long_convexity():
    b = book(leg(contracts=D("5")), leg(leg_id="put", option_type="PUT", contracts=D("5")))
    ladder = engine.compute_spot_vol_ladder(b)
    assert ladder.short_gamma_convexity_flag is False and ladder.gamma_bleed_shock is None
    assert all(p.convexity_pnl_usd >= 0 for p in ladder.convexity)
    assert ladder.best_case_scenario.iv_shift_vol == 25


def test_perp_pnl_is_linear_with_zero_convexity():
    ladder = engine.compute_spot_vol_ladder(book(perps=[perp(quantity=D("-2"))]))
    with localcontext(HP):
        for c in ladder.cells:
            assert c.pnl_usd == D(-2) * D(100050) * c.spot_shock_pct / 100
    assert all(p.convexity_pnl_usd == 0 for p in ladder.convexity)
    assert ladder.short_gamma_convexity_flag is False and ladder.gamma_bleed_shock is None
    assert ladder.worst_case_scenario.spot_shock_pct == 20


@pytest.mark.parametrize(("iv", "floored"), [(D("0.05"), D("0.01")), (D("0.005"), D("0.005"))])
def test_vol_down_shift_is_floored(iv, floored):
    b = book(leg(iv=iv))
    priced, = b.option_legs
    ladder = engine.compute_spot_vol_ladder(b)
    common = dict(option_type="CALL", spot=D(100000), strike=D(100000), years=priced.years_to_expiry,
                  rate=D("0.04"), carry_yield=D("0.01"))
    with localcontext(HP):
        expected = engine.black_scholes_greeks(iv=floored, **common).fair_value - \
            engine.black_scholes_greeks(iv=iv, **common).fair_value
    assert abs(cell(ladder, 0, -10).pnl_usd - expected) < D("1e-40")


@pytest.mark.parametrize("kwargs", [
    {"spot_shocks_pct": [D(-10), D(10)]}, {"spot_shocks_pct": [D(0), D(-5)]},
    {"spot_shocks_pct": [D(-100), D(0)]}, {"iv_shifts_vol": [D(5)]}, {"min_stress_iv": D(0)},
])
def test_ladder_axis_validation(kwargs):
    with pytest.raises(ValueError):
        engine.compute_spot_vol_ladder(book(leg()), **kwargs)


def test_ladder_requires_an_aggregated_book():
    with pytest.raises(ValueError):
        engine.compute_spot_vol_ladder([leg()])


# --- expiry pin risk --------------------------------------------------------------------


def test_high_pin_risk_short_atm_call_near_expiry():
    b = book(leg(contracts=D("-5"), expiry_ms=NOW + 20 * HOUR, strike=D("100500")))
    alert, = engine.detect_expiry_pin_risk(b)
    priced, = b.option_legs
    assert alert.severity == engine.HIGH_PIN_RISK and alert.dte_hours == 20
    assert alert.distance_pct == D("0.5") and alert.notional_at_risk_usd == D(500000)
    assert alert.itm_settlement_delta_units == D(-5) and alert.otm_settlement_delta_units == 0
    assert alert.current_delta_units == priced.delta_units
    with localcontext(HP):
        assert alert.max_delta_flip_units == max(abs(D(-5) - priced.delta_units), abs(priced.delta_units))
    with localcontext(HP):
        thirty_days = D(30) / 365
    reference = engine.black_scholes_greeks(option_type="CALL", spot=D(100000), strike=D(100500),
                                            years=thirty_days, iv=D("0.6"), rate=D("0.04"),
                                            carry_yield=D("0.01")).gamma
    assert abs(alert.gamma_reference_30d - reference) < D("1e-50")
    assert alert.gamma_spike_multiplier > 5


@pytest.mark.parametrize(("hours", "strike"), [(36, "98000"), (20, "102000")])
def test_watch_pin_risk(hours, strike):
    b = book(leg(option_type="PUT", contracts=D("-3"), expiry_ms=NOW + hours * HOUR, strike=D(strike)))
    alert, = engine.detect_expiry_pin_risk(b)
    assert alert.severity == engine.WATCH_PIN_RISK
    assert alert.itm_settlement_delta_units == D(3)


@pytest.mark.parametrize("changes", [
    {"contracts": D("5"), "expiry_ms": NOW + 10 * HOUR},
    {"contracts": D("-5"), "expiry_ms": NOW + 48 * HOUR + 1},
    {"contracts": D("-5"), "expiry_ms": NOW + 10 * HOUR, "strike": D("103001")},
])
def test_no_pin_risk_for_long_far_or_distant_legs(changes):
    assert engine.detect_expiry_pin_risk(book(leg(**changes))) == ()


def test_pin_risk_boundaries_are_inclusive_and_sorted():
    b = book(
        leg(leg_id="watch-edge", contracts=D("-1"), expiry_ms=NOW + 48 * HOUR, strike=D("103000")),
        leg(leg_id="high-edge", contracts=D("-1"), expiry_ms=NOW + 24 * HOUR, strike=D("99000")),
        leg(leg_id="watch-near", contracts=D("-1"), expiry_ms=NOW + 6 * HOUR, strike=D("102000")),
    )
    alerts = engine.detect_expiry_pin_risk(b)
    assert [(a.leg_id, a.severity) for a in alerts] == [
        ("high-edge", engine.HIGH_PIN_RISK), ("watch-near", engine.WATCH_PIN_RISK),
        ("watch-edge", engine.WATCH_PIN_RISK)]


# --- dynamic hedge planner -------------------------------------------------------------


def test_whalley_wilmott_zakamouline_band_is_exact():
    b = book(leg(contracts=D("-10")))
    h, = plan(b).underlyings
    priced, = b.option_legs
    with localcontext(HP):
        cost = (D("4.5") + D("2")) / 10000
        gamma_ra = engine.HedgeMandate().risk_aversion_per_usd
        g, s, t = priced.gamma_units_per_usd, D(100000), priced.years_to_expiry
        inside = 3 * (-D("0.04") * t).exp() * cost * s * g * g / (2 * gamma_ra)
        ww = (inside.ln() / 3).exp()
        h0 = cost / (gamma_ra * s * D("0.6") ** 2 * t)
        assert h.cost_fraction == cost
        assert abs(h.whalley_wilmott_band_units - ww) < D("1e-45")
        assert abs(h.whalley_wilmott_band_units ** 3 - inside) < D("1e-45")
        assert abs(h.zakamouline_floor_units - h0) < D("1e-45")
        assert h.raw_band_units == h.whalley_wilmott_band_units + h.zakamouline_floor_units
        assert h.delta_band_units == h.raw_band_units
        assert h.delta_band_usd == h.delta_band_units * D(100000)


def _band(contracts="-10", iv="0.6", mandate=None, **instrument_changes):
    b = book(leg(contracts=D(contracts), iv=D(iv)))
    kwargs = {} if mandate is None else {"mandate": mandate}
    return plan(b, [instrument(**instrument_changes)], **kwargs).underlyings[0]


def test_band_widens_with_fees_and_gamma_and_narrows_with_risk_aversion_and_vol():
    base = _band()
    assert _band(taker_fee_bps=D(9)).delta_band_units > base.delta_band_units
    assert _band(contracts="-40").whalley_wilmott_band_units > base.whalley_wilmott_band_units
    stricter = engine.HedgeMandate(risk_aversion_per_usd=D("0.001"))
    assert _band(mandate=stricter).delta_band_units < base.delta_band_units
    assert _band(iv="0.9").zakamouline_floor_units < base.zakamouline_floor_units
    free = _band(taker_fee_bps=D(0), slippage_bps=D(0))
    assert free.delta_band_units == 0 and free.action == "HEDGE_OUTSIDE_BAND"


def test_inside_band_suppresses_trading():
    option = leg(contracts=D("-1"))
    hedge = -engine.price_option_leg(option, now_ms=NOW).delta_units.quantize(D("0.01"))
    result = plan(book(option, perps=[perp(quantity=hedge)]))
    h, = result.underlyings
    assert h.action == "NO_TRADE_INSIDE_BAND" and abs(h.net_delta_units) <= h.delta_band_units
    assert result.orders == () and h.order_client_id is None and h.post_hedge_delta_units == h.net_delta_units


def test_outside_band_hedges_to_nearest_edge_in_whole_lots():
    result = plan(book(leg(contracts=D("-10"))))
    h, = result.underlyings
    order, = result.orders
    band, net = h.delta_band_units, h.net_delta_units
    assert h.action == "HEDGE_OUTSIDE_BAND" and order.side == "BUY" and net < -band
    with localcontext(HP):
        expected_lots = math.ceil((abs(net) - band) / D("0.001"))
        assert order.post_hedge_delta_units == net + order.quantity == h.post_hedge_delta_units
    assert order.lots == expected_lots and order.quantity == expected_lots * D("0.001")
    assert -band <= order.post_hedge_delta_units < 0
    assert order.reason == "OUTSIDE_NO_TRADE_BAND" and h.order_client_id == order.client_order_id


def test_hedge_to_center_neutralizes_to_half_a_lot():
    result = plan(book(leg(contracts=D("-10"))), mandate=engine.HedgeMandate(hedge_to_center=True))
    order, = result.orders
    assert abs(order.post_hedge_delta_units) <= D("0.0005")


def test_coarse_lot_takes_lot_count_nearest_neutral():
    option = leg(contracts=D("-1"))
    delta = engine.price_option_leg(option, now_ms=NOW).delta_units
    with localcontext(HP):
        b = book(option, perps=[perp(quantity=D("-1.4") - delta)])
    result = plan(b, [instrument(lot_size=D(1))], mandate=engine.HedgeMandate(risk_aversion_per_usd=D(1)))
    order, = result.orders
    assert result.underlyings[0].delta_band_units < D("0.5")
    assert order.lots == 1 and order.side == "BUY"
    assert abs(order.post_hedge_delta_units + D("0.4")) < D("1e-50")


@pytest.mark.parametrize(("quantity", "changes", "action"), [
    ("0.0004", {}, "SUPPRESSED_BELOW_LOT_SIZE"),
    ("0.00008", {"lot_size": D("0.00001")}, "SUPPRESSED_BELOW_MIN_ORDER_USD"),
    ("0", {}, "FLAT"),
])
def test_tiny_or_flat_exposure_is_not_traded(quantity, changes, action):
    result = plan(book(perps=[perp(quantity=D(quantity))]), [instrument(**changes)])
    assert result.underlyings[0].action == action and result.orders == ()


def test_fee_and_slippage_estimate_is_exact():
    order, = plan(book(perps=[perp(quantity=D("2"))])).orders
    assert (order.side, order.quantity, order.notional_usd) == ("SELL", D(2), D(200000))
    assert order.entry_fee_usd == D(90) and order.round_trip_fee_usd == D(180)
    assert order.round_trip_slippage_usd == D(80) and order.round_trip_cost_usd == D(260)
    assert order.reduces_existing_perp is True and order.post_hedge_delta_units == 0


def test_increasing_a_perp_hedge_is_not_marked_reducing():
    order, = plan(book(leg(contracts=D("10")), perps=[perp(quantity=D("-1"))])).orders
    assert order.side == "SELL" and order.reduces_existing_perp is False


def test_orders_are_dry_run_with_idempotent_client_ids():
    b = book(leg(contracts=D("-10")))
    first, second = plan(b).orders[0], plan(b).orders[0]
    assert first == second and first.dry_run_only is True and first.requires_owner_approval is True
    assert re.fullmatch(r"dryrun-[0-9a-f]{32}", first.client_order_id)
    later = engine.aggregate_options_book([leg(contracts=D("-10"))], now_ms=NOW + 1)
    moved = engine.plan_dynamic_hedge(later, now_ms=NOW + 1, instruments=[instrument()]).orders[0]
    assert moved.client_order_id != first.client_order_id
    result = plan(b)
    assert result.dry_run_only is True and result.requires_owner_approval is True


def test_defcon_2_halves_band_and_bans_new_short_gamma():
    b = book(leg(contracts=D("-10")))
    calm = plan(b)
    severe = plan(b, defcon=engine.DEFCON_2_SEVERE)
    for level in (engine.DEFCON_4_GUARDED, engine.DEFCON_3_ELEVATED):
        assert plan(b, defcon=level).underlyings == calm.underlyings
    h5, h2 = calm.underlyings[0], severe.underlyings[0]
    assert h2.raw_band_units == h5.raw_band_units and h2.defcon_multiplier == D("0.5")
    with localcontext(HP):
        assert h2.delta_band_units == h5.raw_band_units * D("0.5")
    assert calm.new_short_gamma_allowed is True and severe.new_short_gamma_allowed is False
    assert "DEFCON_2_NEW_SHORT_GAMMA_BANNED" in {a.code for a in severe.advisories}
    assert severe.unwind_flags == ()
    assert severe.orders[0].quantity > calm.orders[0].quantity


def test_defcon_1_neutralizes_fully_and_flags_every_short_option():
    b = book(*mixed_book_legs())
    result = plan(b, [instrument(), instrument(underlying="ETH", lot_size=D("0.01"), mark_price=D(4000))],
                  defcon=engine.DEFCON_1_EMERGENCY)
    assert result.band_multiplier == 0 and result.new_short_gamma_allowed is False
    for h in result.underlyings:
        assert h.delta_band_units == 0 and h.action == "DEFCON_1_FULL_NEUTRALIZATION"
    assert {o.reason for o in result.orders} == {"DEFCON_1_FULL_NEUTRALIZATION"}
    btc, eth = sorted(result.orders, key=lambda o: o.underlying)
    assert abs(btc.post_hedge_delta_units) <= D("0.0005") and abs(eth.post_hedge_delta_units) <= D("0.005")
    flags = result.unwind_flags
    assert {f.leg_id for f in flags} == {"short-call", "short-put", "eth-short-call"}
    assert [f.dollar_gamma_1pct_usd for f in flags] == sorted(f.dollar_gamma_1pct_usd for f in flags)
    for f in flags:
        assert f.close_contracts == -f.contracts > 0 and f.side == "BUY_TO_CLOSE"
        assert f.est_close_premium_usd == f.close_contracts * f.mark_price_usd
        assert f.dry_run_only is True and f.requires_owner_approval is True
    assert "DEFCON_1_EMERGENCY_UNWIND" in {a.code for a in result.advisories}


def test_emergency_unwind_flags_do_not_depend_on_hedge_instruments():
    result = plan(book(leg(contracts=D("-3"))), [], defcon=engine.DEFCON_1_EMERGENCY)
    assert result.underlyings[0].action == "BLOCKED_NO_HEDGE_INSTRUMENT"
    assert [f.leg_id for f in result.unwind_flags] == ["btc-c100k"]


@pytest.mark.parametrize(("limit", "breach"), [(D(500), True), (D(1000), False)])
def test_vega_limit_breach_advisory(limit, breach):
    result = plan(book(leg(contracts=D("-10"))), mandate=engine.HedgeMandate(max_abs_dollar_vega_usd=limit))
    vega = [a for a in result.advisories if a.code == "VEGA_LIMIT_BREACH"]
    assert bool(vega) is breach
    if breach:
        assert vega[0].scope == "BOOK" and vega[0].limit_usd == limit and vega[0].value_usd < -limit


@pytest.mark.parametrize(("limit", "breach"), [(D(25000), True), (D(60000), False)])
def test_short_gamma_breach_advisory(limit, breach):
    mandate = engine.HedgeMandate(max_short_dollar_gamma_1pct_usd=limit)
    result = plan(book(leg(contracts=D("-10"))), mandate=mandate)
    assert ("SHORT_GAMMA_BREACH" in {a.code for a in result.advisories}) is breach
    assert plan(book(leg(contracts=D("10"))), mandate=mandate).advisories == ()


def test_missing_or_stale_instrument_blocks_only_that_underlying():
    b = book(*mixed_book_legs())
    result = plan(b, [instrument()])
    actions = {h.underlying: h.action for h in result.underlyings}
    assert actions == {"BTC": "HEDGE_OUTSIDE_BAND", "ETH": "BLOCKED_NO_HEDGE_INSTRUMENT"}
    stale = plan(b, [instrument(timestamp_ms=NOW - 300_001),
                     instrument(underlying="ETH", lot_size=D("0.01"), mark_price=D(4000))])
    assert {h.underlying: h.action for h in stale.underlyings}["BTC"] == "BLOCKED_STALE_HEDGE_INSTRUMENT"
    assert {o.underlying for o in stale.orders} == {"ETH"}
    assert {(a.code, a.scope) for a in stale.advisories} >= {("STALE_HEDGE_INSTRUMENT", "BTC")}


@pytest.mark.parametrize("instruments", [
    [instrument(timestamp_ms=NOW + 1)], [instrument(), instrument(lot_size=D(1))],
    [instrument(taker_fee_bps=D("NaN"))], "BTC",
])
def test_invalid_instruments_fail_closed(instruments):
    with pytest.raises(engine.OptionsTelemetryError):
        plan(book(leg(contracts=D("-10"))), instruments)


def test_band_is_capped_by_mandate():
    result = plan(book(leg(contracts=D("-10"))), mandate=engine.HedgeMandate(max_delta_band_usd=D(1000)))
    h, = result.underlyings
    assert h.band_capped is True and h.delta_band_usd == D(1000)
    assert "DELTA_BAND_CAPPED" in {a.code for a in result.advisories}


@pytest.mark.parametrize("kwargs", [
    {"now_ms": NOW + 1}, {"defcon": "DEFCON_0"},
    {"mandate": engine.HedgeMandate(risk_aversion_per_usd=D(0))},
    {"mandate": engine.HedgeMandate(hedge_to_center="yes")},
])
def test_plan_configuration_errors(kwargs):
    with pytest.raises(ValueError):
        engine.plan_dynamic_hedge(book(leg()), **{"now_ms": NOW, **kwargs})


@pytest.mark.parametrize(("existing", "trade", "defcon", "allowed", "adds", "reason"), [
    ("0", "-1", engine.DEFCON_5_CALM, True, True, "ALLOWED"),
    ("0", "-1", engine.DEFCON_2_SEVERE, False, True, "BLOCKED_DEFCON_NEW_SHORT_GAMMA"),
    ("0", "-1", engine.DEFCON_1_EMERGENCY, False, True, "BLOCKED_DEFCON_NEW_SHORT_GAMMA"),
    ("-3", "1", engine.DEFCON_1_EMERGENCY, True, False, "ALLOWED_RISK_REDUCTION"),
    ("3", "-2", engine.DEFCON_2_SEVERE, True, False, "ALLOWED_RISK_REDUCTION"),
    ("3", "-5", engine.DEFCON_2_SEVERE, False, True, "BLOCKED_DEFCON_NEW_SHORT_GAMMA"),
    ("0", "2", engine.DEFCON_1_EMERGENCY, True, False, "ALLOWED"),
    ("-3", "-1", engine.DEFCON_3_ELEVATED, True, True, "ALLOWED"),
])
def test_option_trade_screen(existing, trade, defcon, allowed, adds, reason):
    screen = engine.screen_option_trade(existing_contracts=D(existing), trade_contracts=D(trade), defcon=defcon)
    assert (screen.allowed, screen.adds_short_gamma, screen.reason) == (allowed, adds, reason)
    assert screen.resulting_contracts == D(existing) + D(trade)


# --- snapshot -----------------------------------------------------------------------------


def snapshot(**kwargs):
    kwargs.setdefault("now_ms", NOW)
    legs = kwargs.pop("legs", mixed_book_legs())
    perps = kwargs.pop("perps", [perp()])
    instruments = kwargs.pop("instruments", [instrument(), instrument(underlying="ETH", mark_price=D(4000))])
    return engine.build_options_hedger_snapshot(legs, perps, instruments, **kwargs)


def test_snapshot_schema_and_verification():
    snap = snapshot()
    assert set(snap) == {
        "schema", "paper_shadow_only", "live_order_capable", "three_plane_isolated", "now_ms", "defcon",
        "summary", "underlyings", "spot_vol_matrix", "pin_risk_alerts", "hedge_plan", "risk_warnings",
        "content_sha256"}
    assert snap["schema"] == engine.SCHEMA and snap["paper_shadow_only"] is True
    assert snap["live_order_capable"] is False and snap["three_plane_isolated"] is True
    assert re.fullmatch("[0-9a-f]{64}", snap["content_sha256"])
    assert engine.verify_options_hedger_snapshot(snap)
    assert engine.verify_options_hedger_snapshot(json.loads(json.dumps(snap)))
    assert snap["summary"]["telemetry_valid"] is True and snap["summary"]["high_pin_risk_count"] == 1
    assert {"HIGH_PIN_RISK", "SHORT_GAMMA_CONVEXITY", "SHORT_GAMMA_BREACH"} <= set(snap["risk_warnings"])
    assert len(snap["spot_vol_matrix"]["cells"]) == 28
    assert all(order["dry_run_only"] and order["requires_owner_approval"]
               for order in snap["hedge_plan"]["orders"])


def _reseal(snap):
    payload = {key: value for key, value in snap.items() if key != "content_sha256"}
    return {**payload, "content_sha256": engine._sha256(payload)}


TAMPERS = {
    "edit_without_reseal": lambda s: s["summary"].update(hedge_order_count=99) or s,
    "live_flag_resealed": lambda s: _reseal({**s, "live_order_capable": True}),
    "paper_flag_resealed": lambda s: _reseal({**s, "paper_shadow_only": False}),
    "isolation_flag_resealed": lambda s: _reseal({**s, "three_plane_isolated": False}),
    "order_not_dry_run_resealed": lambda s: (s["hedge_plan"]["orders"][0].update(dry_run_only=False),
                                             _reseal(s))[1],
    "owner_approval_dropped_resealed": lambda s: (s["hedge_plan"].update(requires_owner_approval=False),
                                                  _reseal(s))[1],
    "forbidden_key_resealed": lambda s: _reseal({**s, "summary": {**s["summary"], "api_key": "x"}}),
    "raw_address_resealed": lambda s: _reseal({**s, "risk_warnings": [ADDRESS]}),
    "bad_digest_format": lambda s: {**s, "content_sha256": s["content_sha256"].upper()},
    "missing_field": lambda s: {k: v for k, v in s.items() if k != "pin_risk_alerts"},
    "wrong_schema_resealed": lambda s: _reseal({**s, "schema": "apex.options_hedger.v0"}),
    "unhashable_defcon_resealed": lambda s: _reseal({**s, "defcon": ["DEFCON_5_CALM"]}),
    "orders_not_a_list_resealed": lambda s: (s["hedge_plan"].update(orders=5), _reseal(s))[1],
}


@pytest.mark.parametrize("name", sorted(TAMPERS))
def test_snapshot_tampering_is_detected(name):
    assert not engine.verify_options_hedger_snapshot(TAMPERS[name](deepcopy(snapshot())))


def test_snapshot_verification_rejects_non_mappings():
    assert not engine.verify_options_hedger_snapshot([])
    assert not engine.verify_options_hedger_snapshot(None)


def test_malformed_instrument_degrades_snapshot():
    snap = snapshot(instruments=[instrument(slippage_bps=D("NaN"))])
    assert engine.verify_options_hedger_snapshot(snap)
    assert "INVALID_TELEMETRY" in snap["risk_warnings"] and snap["hedge_plan"]["orders"] == []


def test_invalid_telemetry_degrades_to_no_greeks_and_no_hedges():
    snap = snapshot(legs=[leg(timestamp_ms=NOW - 300_001)], defcon=engine.DEFCON_1_EMERGENCY)
    assert engine.verify_options_hedger_snapshot(snap)
    assert {"INVALID_TELEMETRY", "MANUAL_RISK_REVIEW_REQUIRED"} <= set(snap["risk_warnings"])
    assert snap["summary"]["telemetry_valid"] is False and snap["underlyings"] == []
    assert snap["spot_vol_matrix"] is None and snap["pin_risk_alerts"] == []
    assert snap["hedge_plan"]["orders"] == [] and snap["hedge_plan"]["new_short_gamma_allowed"] is False


def test_empty_book_reports_missing_telemetry():
    snap = engine.build_options_hedger_snapshot([], now_ms=NOW)
    assert "MISSING_TELEMETRY" in snap["risk_warnings"] and engine.verify_options_hedger_snapshot(snap)


def test_snapshot_is_deterministic_and_input_order_invariant():
    legs = mixed_book_legs()
    assert snapshot() == snapshot()
    assert snapshot(legs=legs[::-1])["content_sha256"] == snapshot(legs=legs)["content_sha256"]


def test_decimal_context_is_isolated():
    expected = snapshot()
    with localcontext() as ctx:
        ctx.prec = 5
        ctx.rounding = ROUND_UP
        assert snapshot() == expected


def test_offline_sample_flags_the_pinned_short_call():
    sample = engine._offline_sample()
    assert engine.verify_options_hedger_snapshot(sample)
    assert sample["pin_risk_alerts"][0]["leg_id"] == "btc-20260103-c100000-short"
    assert sample["pin_risk_alerts"][0]["severity"] == engine.HIGH_PIN_RISK


# --- causal replay -------------------------------------------------------------------------


def replay_frames():
    frames = []
    for index, (iv, spot) in enumerate([("0.55", "100000"), ("0.57", "100500"), ("0.52", "99800"),
                                        ("0.60", "101200"), ("0.58", "100900")]):
        now = NOW + index * HOUR
        seen = now - 1_000
        frames.append({
            "now_ms": now,
            "option_legs": [
                {**asdict(leg(contracts=D("-4"), iv=D(iv), underlying_spot=D(spot), timestamp_ms=seen))},
                {**asdict(leg(leg_id="put", option_type="PUT", strike=D("97000"), contracts=D("2"),
                              iv=D(iv) + D("0.05"), underlying_spot=D(spot), timestamp_ms=seen))},
            ],
            "perp_legs": [asdict(perp(quantity=D("1"), timestamp_ms=seen))],
            "instruments": [asdict(instrument(mark_price=D(spot), timestamp_ms=seen))],
        })
    return frames


def test_replay_digests_prove_prefix_causality():
    frames = replay_frames()
    proof = prove_causality(engine.options_hedger_digest_series, frames)
    assert proof["passed"], proof
    assert set(proof["prefix_sha256"]) == {1, 2, 3, 4}
    assert all(len(digest) == 64 for digest in proof["prefix_sha256"].values())


def test_future_iv_lookahead_leak_fails_causality():
    def leaking(rows):
        rows = deepcopy(rows)
        for current, upcoming in zip(rows, rows[1:]):
            future_iv = {item["leg_id"]: item["iv"] for item in upcoming["option_legs"]}
            for item in current["option_legs"]:
                item["iv"] = future_iv.get(item["leg_id"], item["iv"])
        return engine.options_hedger_digest_series(rows)

    negative_control = prove_causality(leaking, replay_frames())
    assert not negative_control["passed"]
    assert negative_control["cut"] == 1 and negative_control["offending_index"] == 0


def test_invalid_or_non_advancing_frames_do_not_touch_the_chain():
    frames = replay_frames()
    clean = engine.options_hedger_digest_series(frames[:2])
    stale = deepcopy(frames[1])
    stale["option_legs"][0]["timestamp_ms"] = stale["now_ms"] - 300_001
    rewind = {**deepcopy(frames[0]), "now_ms": frames[0]["now_ms"]}
    series = engine.options_hedger_digest_series([frames[0], stale, rewind, {"now_ms": NOW}, frames[1]])
    unavailable = series[1]
    assert series == [clean[0], unavailable, unavailable, unavailable, clean[1]]
    assert len({unavailable, *clean}) == 3


def test_digest_chain_carries_earlier_iv_state():
    frames = replay_frames()
    altered = deepcopy(frames)
    altered[0]["option_legs"][0]["iv"] = D("0.40")
    original, changed = (engine.options_hedger_digest_series(rows) for rows in (frames, altered))
    assert all(a != b for a, b in zip(original, changed))


def test_replay_frames_refuse_forbidden_keys():
    frames = replay_frames()
    frames[2]["customer_email"] = "someone"
    with pytest.raises(engine.ThreePlaneIsolationError):
        engine.options_hedger_digest_series(frames)


# --- CLI -----------------------------------------------------------------------------------


def test_atomic_cli_and_replace_failure_preserve_previous_snapshot(tmp_path, monkeypatch):
    out = tmp_path / "options.json"
    out.write_text("old", encoding="utf-8")
    subprocess.run(
        [sys.executable, "-X", "specialize=0", "-m", "apex.options_hedger_engine",
         "--offline-sample", "--out", str(out)],
        cwd=Path(__file__).resolve().parents[1], check=True, capture_output=True, text=True,
    )
    written = out.read_bytes()
    assert written.endswith(b"\n")
    assert engine.verify_options_hedger_snapshot(json.loads(written))
    assert list(tmp_path.iterdir()) == [out]

    def fail_replace(source, target):
        assert Path(source).parent == out.parent and Path(target) == out
        raise OSError("replace failed")

    monkeypatch.setattr(engine.os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        engine.main(["--offline-sample", "--out", str(out)])
    assert out.read_bytes() == written
    assert list(tmp_path.iterdir()) == [out]


def test_cli_requires_offline_sample_flag(tmp_path):
    with pytest.raises(SystemExit):
        engine.main(["--out", str(tmp_path / "x.json")])
