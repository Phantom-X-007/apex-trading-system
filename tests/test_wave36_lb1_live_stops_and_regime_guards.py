"""Wave 36-LB1 (Lane B): the never-tighten 4x ATR stop floor in apex/live/exch_stops.py and the BOCPD + O2/O4 entry guard in
apex/live/dynamic.py. Both are opt-in. Every default is the rule as it was, and a reduction (reduce-only, HALT, FLATTEN) is never
widened, scaled or blocked. No network."""
from __future__ import annotations

import json
import random
from decimal import Decimal

import ccxt
import numpy as np
import pandas as pd
import pytest

from apex.live import dynamic as D
from apex.live import exch_stops as xs
from tests.test_exch_stops import V

NOW = pd.Timestamp("2026-11-17 12:25")
ON = {"exch_stops": True, "exch_stop_pct": 0.20}
F = xs.apply_never_tighten_atr_stop_floor
G = D.evaluate_live_bocpd_and_o2_o4_guard
BYPASS = {"allowed": True, "size_mult": Decimal("1"), "risk_reduction_bypass": True, "reasons": []}
BAD_NUMBERS = (None, True, False, float("nan"), float("inf"), -float("inf"), Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"),
               0, -1, Decimal("-0.5"), "nan", "abc", [1], object(), np.True_)


@pytest.fixture(autouse=True)
def here(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def boom(*a, **k):
        raise AssertionError("a test tried to use the network")
    monkeypatch.setattr(ccxt.hyperliquid, "fetch", boom)
    monkeypatch.setattr("requests.post", boom)
    monkeypatch.setattr("requests.Session.request", boom)
    return tmp_path


# ------------------------------------------------------------------------------------------------ the never-tighten ATR stop floor
def test_a_long_stop_tighter_than_four_atrs_is_widened_to_the_floor_and_a_wider_one_is_kept():
    out = F(100, 95, None, "long", 2)
    assert out == {"stop_price": Decimal("92"), "atr_floor_stop": Decimal("92"), "side": "long", "action": "WIDENED_TO_ATR_FLOOR",
                   "changed": True, "risk_reduction_bypass": False}
    assert F(100, 80, None, "long", 2)["stop_price"] == Decimal("80") and F(100, 80, None, "long", 2)["action"] == "KEPT_PROPOSED"
    assert F(100, 92, None, "long", 2)["changed"] is False                                       # exactly at the floor: as proposed
    assert xs.ATR_MULT == Decimal("4") and F(100, 95, None, "long", 2, min_atr_mult=Decimal("3"))["stop_price"] == Decimal("94")


def test_a_short_is_the_exact_mirror():
    assert F(100, 105, None, "short", 2)["stop_price"] == Decimal("108") and F(100, 105, None, "short", 2)["side"] == "short"
    assert F(100, 120, None, "short", 2)["action"] == "KEPT_PROPOSED"
    assert F(100, 105, 115, "short", 2) == {"stop_price": Decimal("115"), "atr_floor_stop": Decimal("108"), "side": "short",
                                            "action": "KEPT_CURRENT", "changed": True, "risk_reduction_bypass": False}


def test_a_resting_wider_stop_is_never_moved_nearer_the_entry_to_choke_a_winner():
    assert F(100, 95, 85, "long", 2)["stop_price"] == Decimal("85") and F(100, 95, 85, "long", 2)["action"] == "KEPT_CURRENT"
    assert F(100, 95, 93, "long", 2)["stop_price"] == Decimal("92")                              # the resting one is nearer than the floor
    assert F(100, 85, 90, "long", 2)["stop_price"] == Decimal("85")                              # a wider proposal stands


def test_the_floor_is_never_more_than_half_the_entry_away_so_it_is_always_a_price_above_zero():
    assert F(100, 99, None, "long", 30)["atr_floor_stop"] == Decimal("50")                       # 4 x 30 = 120, capped at 50 %
    assert F(100, 101, None, "short", 30)["atr_floor_stop"] == Decimal("150")
    assert xs.MAX_STOP_SHARE == Decimal(str(xs.PCT_MAX)) == Decimal("0.5")
    huge = F(Decimal("100"), Decimal("99"), None, 1, Decimal("1e1000000"))                         # an absurd ATR: the cap, not Overflow
    assert huge["stop_price"] == Decimal("50") and huge["atr_floor_stop"] > 0


def test_every_side_alias_and_nothing_else():
    for s in ("long", "LONG", " buy ", "b", "B", 1):
        assert F(100, 95, None, s, 2)["side"] == "long", s
    for s in ("short", "Short", "sell", "s", -1):
        assert F(100, 105, None, s, 2)["side"] == "short", s
    for s in (True, False, 0, 2, -2, 1.0, -1.0, Decimal(1), "", "x", "longs", None, np.int64(1)):
        with pytest.raises(ValueError):
            F(100, 95, None, s, 2)


@pytest.mark.parametrize("field", ["entry_price", "proposed_stop_price", "current_stop_price", "atr", "min_atr_mult"])
def test_a_price_atr_or_multiple_that_is_not_a_finite_number_above_zero_fails_closed(field):
    base = {"entry_price": 100, "proposed_stop_price": 95, "current_stop_price": 90, "atr": 2, "min_atr_mult": Decimal("4")}
    for bad in BAD_NUMBERS:
        if field == "current_stop_price" and bad is None:                                         # None: no stop rests, which is fine
            continue
        kw = {**base, field: bad}
        with pytest.raises(ValueError):
            F(kw["entry_price"], kw["proposed_stop_price"], kw["current_stop_price"], "long", kw["atr"], min_atr_mult=kw["min_atr_mult"])


def test_a_stop_on_the_profit_side_needs_allow_profit_trail_and_flags_must_be_bools():
    for prop, cur in ((100, None), (101, None), (95, 100), (95, 103)):
        with pytest.raises(ValueError):
            F(100, prop, cur, "long", 2)
    for prop, cur in ((100, None), (99, None), (105, 97)):
        with pytest.raises(ValueError):
            F(100, prop, cur, "short", 2)
    for bad in (1, 0, "yes", None, "False"):
        with pytest.raises(ValueError):
            F(100, 95, None, "long", 2, allow_profit_trail=bad)
        with pytest.raises(ValueError):
            F(100, 95, None, "long", 2, is_reduce_only=bad)


def test_an_explicit_profit_trail_locks_profit_and_never_gives_it_back():
    T = dict(allow_profit_trail=True)
    assert F(100, 101, 90, "long", 2, **T)["action"] == "PROFIT_TRAIL" and F(100, 101, 90, "long", 2, **T)["stop_price"] == Decimal("101")
    assert F(100, 100, None, "long", 2, **T)["stop_price"] == Decimal("100")                    # breakeven itself is a lock
    assert F(100, 101, 103, "long", 2, **T)["stop_price"] == Decimal("103")                     # a higher lock rests: kept
    assert F(100, 95, 103, "long", 2, **T) == {"stop_price": Decimal("103"), "atr_floor_stop": Decimal("92"), "side": "long",
                                               "action": "KEPT_CURRENT", "changed": True, "risk_reduction_bypass": False}
    assert F(100, 97, None, "short", 2, **T)["stop_price"] == Decimal("97") and F(100, 97, 95, "short", 2, **T)["stop_price"] == Decimal("95")
    assert F(100, 95, None, "long", 2, **T)["stop_price"] == Decimal("92")                      # below breakeven: the floor rule as without it


def test_a_reduce_only_stop_passes_through_unchanged_whatever_the_rest_says():
    for entry, side, atr, cur in ((float("nan"), "x", None, "junk"), (100, "long", 2, 85), (None, None, float("inf"), True)):
        out = F(entry, Decimal("99.5"), cur, side, atr, is_reduce_only=True, allow_profit_trail="junk")
        assert out == {"stop_price": Decimal("99.5"), "atr_floor_stop": None, "side": None, "action": "RISK_REDUCTION_BYPASS",
                       "changed": False, "risk_reduction_bypass": True}
    assert F(100, 99, None, "long", 2, is_reduce_only=np.True_)["risk_reduction_bypass"] is True
    for bad in (float("nan"), 0, -1, None, True):                                                 # its own price must still be a price
        with pytest.raises(ValueError):
            F(100, bad, None, "long", 2, is_reduce_only=True)


def test_the_floor_is_exact_in_decimal_and_refuses_arithmetic_that_would_round():
    out = F(0.3, 0.25, None, "long", 0.025)                                                       # floats: read as their shortest repr
    assert out["atr_floor_stop"] == Decimal("0.2") and isinstance(out["stop_price"], Decimal)
    assert F("64123.45", "60000", None, "long", "123.4567")["atr_floor_stop"] == Decimal("63629.6232")
    assert F(Decimal("0.1"), Decimal("0.09"), None, "long", Decimal("0.0000001"))["atr_floor_stop"] == Decimal("0.0999996")
    with pytest.raises(ValueError):
        F(1, Decimal("0.5"), None, "long", Decimal("1e-200"))                                     # 1 - 4e-200 needs 201 digits


def test_property_never_nearer_than_the_callers_stop_never_past_the_floor_and_always_one_of_the_candidates():
    rng = random.Random(3601)
    for _ in range(4000):
        entry = Decimal(rng.randint(1, 10 ** 7)) / Decimal(10 ** rng.randint(0, 6))
        atr = entry * Decimal(rng.randint(1, 4000)) / Decimal(10 ** 4)
        sgn = rng.choice((1, -1))
        def loss_side():
            return entry - sgn * entry * Decimal(rng.randint(1, 9999)) / Decimal(10 ** 4)
        prop, cur = loss_side(), rng.choice((None, loss_side()))
        out = F(entry, prop, cur, sgn, atr)
        stop, floor = out["stop_price"], out["atr_floor_stop"]
        far = min if sgn > 0 else max
        assert stop == far(x for x in (prop, cur, floor) if x is not None)
        assert sgn * (entry - stop) >= sgn * (entry - prop) and (cur is None or sgn * (entry - stop) >= sgn * (entry - cur))
        assert sgn * (entry - stop) >= sgn * (entry - floor) > 0 and stop > 0
        assert sgn * (entry - floor) == min(4 * atr, entry / 2)
        assert out["changed"] == (stop != prop)


def test_sync_never_calls_the_helper_so_the_resting_stops_are_unchanged(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("sync called the never-tighten helper")
    monkeypatch.setattr(xs, "apply_never_tighten_atr_stop_floor", boom)
    v = V()
    out = xs.sync(v, {"BTC": 0.01, "ETH": -2.0}, {"BTC": 100000.0, "ETH": 3000.0}, {**ON, "exch_stop_mode": "atr4x"}, state="s",
                  now=NOW, atr_pcts={"BTC": 0.03, "ETH": 0.08})
    assert out["placed"] == ["BTC", "ETH"] and [e[4] for e in v.ex.sends()] == [88000.0, 3960.0]


# ------------------------------------------------------------------------------------------------ the BOCPD and O2/O4 entry guard
def fresh(**k):
    return G("BTC", "trend", telemetry_age_s=Decimal("10"), **k)


def test_a_reduction_halt_or_flatten_is_allowed_whole_first_whatever_the_vetoes_or_telemetry():
    worst = dict(bocpd_changepoint_prob=float("nan"), conformal_width_mult=-1, o4_vetoed_tokens="BTC", o2_cascade_veto_active="yes",
                 telemetry_age_s=-5, max_telemetry_age_s=True)
    for flag in ("is_risk_reducing", "halt_active", "flatten_active"):
        assert G(None, None, **{flag: True}, **worst) == BYPASS
        assert G("BTC", "weekend_fade", **{flag: np.True_}, o4_vetoed_tokens=["BTC"], o2_cascade_veto_active=True, telemetry_age_s=9e9) == BYPASS
        assert G("BTC", "x", **{flag: True}, **{f: "junk" for f in ("is_risk_reducing", "halt_active", "flatten_active") if f != flag}) == BYPASS


def test_a_clean_fresh_trend_entry_is_whole():
    out = fresh()
    assert out == {"allowed": True, "size_mult": Decimal("1"), "risk_reduction_bypass": False, "reasons": [], "bocpd_mult": Decimal("1"),
                   "conformal_mult": Decimal("1")}


def test_missing_future_or_stale_telemetry_blocks_new_risk():
    assert G("BTC", "trend")["reasons"] == ["MISSING_TELEMETRY_AGE"] and G("BTC", "trend")["size_mult"] == Decimal("0")
    for age in (-1, Decimal("-0.001"), 301, Decimal("300.0001")):
        out = G("BTC", "trend", telemetry_age_s=age)
        assert out["allowed"] is False and out["size_mult"] == Decimal("0") and out["reasons"] == ["STALE_OR_FUTURE_TELEMETRY"], age
    assert G("BTC", "trend", telemetry_age_s=300)["allowed"] is True and G("BTC", "trend", telemetry_age_s=0)["allowed"] is True
    assert G("BTC", "trend", telemetry_age_s=61, max_telemetry_age_s=60)["reasons"] == ["STALE_OR_FUTURE_TELEMETRY"]
    assert D.GUARD_MAX_AGE_S == Decimal("300")


def test_broken_inputs_on_new_risk_are_a_value_error():
    for bad in (True, np.False_, float("nan"), float("inf"), Decimal("NaN"), "0.5", [0.5], -0.01, 1.01):
        with pytest.raises(ValueError):
            fresh(bocpd_changepoint_prob=bad)
    for bad in (True, float("nan"), float("inf"), "2", 0, -1, [2]):
        with pytest.raises(ValueError):
            fresh(conformal_width_mult=bad)
    for bad in (True, float("nan"), float("inf"), "10", [1]):
        with pytest.raises(ValueError):
            G("BTC", "trend", telemetry_age_s=bad)
    for bad in (None, True, float("nan"), 0, -1, "300"):
        with pytest.raises(ValueError):
            fresh(max_telemetry_age_s=bad)
    for bad in ("BTC", [""], ["  "], [None], [1], {"BTC": 1}, "", 5):
        with pytest.raises(ValueError):
            fresh(o4_vetoed_tokens=bad)
    for kw in ({"o2_cascade_veto_active": 1}, {"o2_cascade_veto_active": None}, {"is_risk_reducing": "no"}, {"halt_active": 0},
               {"flatten_active": None}):
        with pytest.raises(ValueError):
            fresh(**kw)
    for sym, sleeve in ((None, "trend"), ("", "trend"), ("  ", "trend"), ("BTC", None), ("BTC", ""), (1, "trend")):
        with pytest.raises(ValueError):
            G(sym, sleeve, telemetry_age_s=1)


def test_o4_manipulation_veto_blocks_the_vetoed_symbol_only_case_and_space_blind():
    out = G(" btc ", "trend", telemetry_age_s=1, o4_vetoed_tokens=("BTC", "xyz:TSLA"))
    assert out["allowed"] is False and out["size_mult"] == Decimal("0") and out["reasons"] == ["O4_MANIPULATION_VETO"]
    assert G("XYZ:tsla", "trend", telemetry_age_s=1, o4_vetoed_tokens={" xyz:tsla "})["reasons"] == ["O4_MANIPULATION_VETO"]
    assert G("ETH", "trend", telemetry_age_s=1, o4_vetoed_tokens=["BTC"])["allowed"] is True
    assert fresh(o4_vetoed_tokens=frozenset())["allowed"] is True and fresh(o4_vetoed_tokens=[])["allowed"] is True


@pytest.mark.parametrize("symbol,tokens", [
    ("BTC-PERP", ["BTC"]), ("BTC", ["BTC-PERP"]), ("BTC/USDC:USDC", ["BTC"]), ("xyz:NVDA-PERP", ["xyz:NVDA"]), ("xyz:NVDA", ["NVDA"]),
    ("btc-usdt-swap", ["BTC"]), ("ETH-PERPETUAL", ["eth"]), ("SOL_PERP", ["SOL-USD"]), ("xyz:NVDA/USDC:USDC", ("NVDA-PERP",)),
])
def test_gemini_365_1_an_o4_veto_on_a_ticker_catches_every_market_format_of_it(symbol, tokens):
    out = G(symbol, "trend", telemetry_age_s=1, o4_vetoed_tokens=tokens)
    assert out["allowed"] is False and out["reasons"] == ["O4_MANIPULATION_VETO"], (symbol, tokens)


def test_gemini_365_1_a_dex_scoped_veto_stays_on_its_dex_and_the_normaliser_never_widens_to_the_quote():
    for symbol, tokens in (("flx:TSLA", ["xyz:TSLA"]), ("TSLA", ["xyz:TSLA"]), ("BTC/USDC:USDC", ["USDC"]), ("ETH-PERP", ["BTC"]),
                           ("BTCX", ["BTC"]), ("USD", ["-USD"]), ("BTC", ["-PERP"])):
        assert G(symbol, "trend", telemetry_age_s=1, o4_vetoed_tokens=tokens)["allowed"] is True, (symbol, tokens)
    assert D._o4_norm(" btc/usdc:usdc ") == "BTC" and D._o4_norm("xyz:NVDA-PERP") == "XYZ:NVDA" and D._o4_norm("-PERP") == "-PERP"
    for bad in ("BTC", {"BTC": 1}, [["BTC"]], [""], [None]):                                     # the shape checks stand
        with pytest.raises(ValueError):
            fresh(o4_vetoed_tokens=bad)


def test_o2_cascade_veto_blocks_fade_and_mean_reversion_sleeves_and_not_trend_or_momentum():
    for sleeve in ("weekend_fade", "fade", "mean_reversion", "BTC_Mean_Revert", "mean_rev_eth", "shock_reversal", "mean-rev",
                   "MeanRev", "btc-meanrev-1h", "Mean-Reversion", "weekend-fade"):
        out = G("BTC", sleeve, telemetry_age_s=1, o2_cascade_veto_active=True)
        assert out["allowed"] is False and out["reasons"] == ["O2_CASCADE_VETO_ON_FADE"], sleeve
        assert G("BTC", sleeve, telemetry_age_s=1, o2_cascade_veto_active=False)["allowed"] is True
    for sleeve in ("trend", "momentum", "macro", "bayes_band", "superatr_breadth", "carry", "ts-trend", "xs-momentum", "hl-core-carry"):
        assert G("BTC", sleeve, telemetry_age_s=1, o2_cascade_veto_active=np.True_)["allowed"] is True, sleeve


def test_bocpd_steps_and_conformal_width_scale_size_down_exactly_and_never_up():
    steps = {0: "1", Decimal("0.4999"): "1", Decimal("0.50"): "0.50", 0.74: "0.50", 0.75: "0.25", Decimal("0.8999"): "0.25",
             0.9: "0", 1: "0"}
    for p, want in steps.items():
        out = fresh(bocpd_changepoint_prob=p)
        assert out["size_mult"] == Decimal(want) and isinstance(out["size_mult"], Decimal), p
        assert out["allowed"] is (Decimal(want) > 0)
    assert fresh(bocpd_changepoint_prob=0.95)["reasons"] == ["BOCPD_CHANGEPOINT_HALT"]
    assert fresh(bocpd_changepoint_prob=0.6)["reasons"] == ["BOCPD_THROTTLE"]
    widths = {Decimal("0.5"): "1", 1: "1", Decimal("1.5"): "1", 2: "0.5", 3: "0.3333", Decimal("1.7"): "0.5882", 4: "0.25"}
    for w, want in widths.items():
        assert fresh(conformal_width_mult=w)["size_mult"] == Decimal(want), w
    assert fresh(conformal_width_mult=Decimal("1e1000000"))["allowed"] is False                  # an absurd width: nothing, no crash
    both = fresh(bocpd_changepoint_prob=0.5, conformal_width_mult=3)
    assert both["size_mult"] == Decimal("0.16665") and both["reasons"] == ["BOCPD_THROTTLE", "CONFORMAL_WIDTH_THROTTLE"]
    rng = random.Random(36)
    for _ in range(3000):
        p = rng.choice((None, Decimal(rng.randint(0, 1000)) / 1000))
        w = rng.choice((None, Decimal(rng.randint(1, 100000)) / 1000))
        out = fresh(bocpd_changepoint_prob=p, conformal_width_mult=w)
        assert Decimal(0) <= out["size_mult"] <= Decimal(1) and out["allowed"] is (out["size_mult"] > 0)
        if w is not None and w > Decimal("1.5"):
            assert out["conformal_mult"] <= 1 / w                                                 # floored, never rounded up


def test_a_block_collects_every_reason_and_zeroes_size_whatever_the_throttles():
    out = G("BTC", "weekend_fade", telemetry_age_s=900, o4_vetoed_tokens=["BTC"], o2_cascade_veto_active=True, bocpd_changepoint_prob=0.1)
    assert out["size_mult"] == Decimal("0") and out["reasons"] == ["STALE_OR_FUTURE_TELEMETRY", "O4_MANIPULATION_VETO", "O2_CASCADE_VETO_ON_FADE"]


# ------------------------------------------------------------------------------------------------ the opt-in hook in the regime throttle
GOOD = {"symbol": "BTC", "sleeve_name": "carry", "telemetry_age_s": 5}


def test_without_a_guard_the_regime_scale_is_exactly_as_before():
    S = D.regime_throttle_scale
    pool = [None, float("nan"), True, False, "x", -1, 0, 0.1, 0.3, 50, 100, 130, 500, Decimal("0.2"), np.True_]
    rng = np.random.default_rng(36)
    for _ in range(2000):
        a, b, c = (pool[rng.integers(len(pool))] for _ in range(3))
        assert S(a, b, c) == S(a, b, c, guard=None)
    assert S(True, 35, 0) == Decimal("1") and S(False, 35, 0) == Decimal("0.50") and S(False, 100, 0) == Decimal("0.25")


def test_a_guard_only_ever_lowers_the_scale_and_fails_closed_when_it_cannot_be_read():
    S = D.regime_throttle_scale
    assert S(True, 35, 0, guard=GOOD) == Decimal("1")
    assert S(True, 35, 0, guard={**GOOD, "bocpd_changepoint_prob": 0.8}) == Decimal("0.25")
    assert S(False, 35, 0, guard={**GOOD, "bocpd_changepoint_prob": 0.6}) == Decimal("0.25")       # 0.5 x 0.5
    assert S(True, 35, 0.3, guard=GOOD) == Decimal("0")                                           # the drawdown's zero stands
    for bad in ({**GOOD, "o4_vetoed_tokens": ["BTC"]}, {**GOOD, "telemetry_age_s": None}, {**GOOD, "bocpd_changepoint_prob": "nan"},
                {**GOOD, "unknown": 1}, {"sleeve_name": "carry"}, {1: "x"}, "guard", False, [GOOD]):
        assert S(True, 35, 0, guard=bad) == Decimal("0"), bad
    assert S(True, 35, 0, guard={**GOOD, "is_risk_reducing": True}) == Decimal("1")                # a guard never lifts the scale


def test_a_reduction_never_reaches_the_guard():
    for kw in ({"reduce_only": True}, {"reduce_only": np.True_}, {"reduce_only": 1}, {"action": "HALT"}, {"action": " flatten "}):
        for g in ({**GOOD, "o4_vetoed_tokens": ["BTC"]}, "broken", {"bocpd_changepoint_prob": float("nan")}):
            assert D.regime_throttle_scale(None, float("nan"), 0.9, guard=g, **kw) == Decimal("1"), (kw, g)


def test_gemini_365_2_a_truthy_non_bool_reduce_only_is_not_a_reduction():
    S = D.regime_throttle_scale
    for bad in ("no", "false", "yes", "1", 1.0, 2, -1, [1], {"x": 1}):
        assert S(True, 35, 0.9, reduce_only=bad) == Decimal("0"), bad                            # the drawdown's zero stands
        assert S(True, 35, 0, reduce_only=bad, guard={**GOOD, "o4_vetoed_tokens": ["BTC"]}) == Decimal("0"), bad
    assert S(True, 35, 0.9, reduce_only=False) == Decimal("0") == S(True, 35, 0.9, reduce_only=0)


def test_gemini_365_2_the_callers_decimal_context_can_neither_trap_nor_round_up_the_guarded_scale():
    from decimal import ROUND_CEILING, Context, Inexact, Rounded, localcontext
    g = {**GOOD, "bocpd_changepoint_prob": Decimal("0.5"), "conformal_width_mult": 3}
    for ctx in (Context(prec=2, traps=[Inexact, Rounded]), Context(prec=3, rounding=ROUND_CEILING)):
        with localcontext(ctx):
            assert D.regime_throttle_scale(False, 35, 0, guard=g) == Decimal("0.083325")           # 0.5 x 0.5 x 0.3333, exact
            assert fresh(bocpd_changepoint_prob=Decimal("0.5"), conformal_width_mult=3)["size_mult"] == Decimal("0.16665")


def test_the_throttle_reads_the_guard_only_in_regime_mode_and_only_when_given(tmp_path):
    (tmp_path / "risk.json").write_text(json.dumps({"peak": 10000.0, "day_start": 10000.0}))
    calm = {"btc_above_ma200": True, "box_stress_bp": Decimal("35")}
    assert D.throttle(tmp_path, 10000.0, "regime", calm) == 1.0 == D.throttle(tmp_path, 10000.0, "regime", {**calm, "guard": None})
    assert D.throttle(tmp_path, 10000.0, "regime", {**calm, "guard": {**GOOD, "bocpd_changepoint_prob": 0.6}}) == 0.5
    assert D.throttle(tmp_path, 10000.0, "regime", {**calm, "guard": {**GOOD, "o2_cascade_veto_active": True,
                                                                         "sleeve_name": "weekend_fade"}}) == 0.0
    blocked = {**calm, "guard": {**GOOD, "o4_vetoed_tokens": ["BTC"]}}
    assert D.throttle(tmp_path, 10000.0, "legacy", blocked) == 1.0 == D.throttle(tmp_path, 10000.0)  # legacy never reads the regime
    assert D.throttle(tmp_path, 10000.0, "regime", blocked) == 0.0
