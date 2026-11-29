"""Wave 28-B: institutional execution & microstructure fusion (Lane A, paper/shadow only).

Covers the six regimes, the risk-reduction invariant, fail-closed telemetry,
Three-Plane Isolation, the prefix_sha256 causality proof, the viewer-safe snapshot, and the three
opt-in hooks on portfolio_router, mm_quoting_engine and sor_planner.
"""
from __future__ import annotations

import ast
import json
import random
import sys
from dataclasses import replace
from decimal import Decimal as D, ROUND_CEILING
from itertools import product
from pathlib import Path

import pytest

from apex import institutional_exec_fusion as fx
from apex import mm_quoting_engine as mm
from apex import tca_microstructure as tca
from apex import vol_surface_engine as vol
from apex.execution import sor_planner as sor
from apex.fund import portfolio_router as pr
from apex.liq_desk import cascade_and_radar as cascade
from apex.replay_harness import prove_causality

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_795_910_400_000
ADDRESS = "0x" + "aB" * 20
MISSING = object()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def gex(net="100", **overrides):
    n = D(net)
    state = {
        "ts_ms": NOW, "symbol": "BTC", "spot_usd": D(100),
        "regime": "POSITIVE_GAMMA_PIN" if n > 0 else "NEGATIVE_GAMMA_ACCEL" if n < 0 else "NEUTRAL_GAMMA",
        "total_net_gex_usd": n, "zero_gamma_flip_px": D(90),
    }
    return state | overrides


def liq(long=None, short=None, **overrides):
    state = {
        "ts_ms": NOW, "symbol": "BTC",
        "nearest_dense_long_distance_frac": None if long is None else D(long),
        "nearest_dense_short_distance_frac": None if short is None else D(short),
    }
    return state | overrides


def ctl(g=MISSING, l=MISSING, markout=None, vetoed=(), symbol="BTC", now=NOW, **options):
    return fx.compute_microstructure_regime(
        gex() if g is MISSING else g, liq() if l is MISSING else l, markout,
        vetoed if vetoed is None else list(vetoed), symbol=symbol, now_ms=now, **options)


def custom_controls(clip, *, symbol="*", alo=True, cross=True, block=None, spread="1.5"):
    block = D(clip) == 0 if block is None else block
    return fx.FusionControls(
        symbol, NOW, fx.NEGATIVE_GAMMA_ACCELERATOR, D(spread), D(0), D(clip), alo, cross, block)


def assert_identity(c):
    assert c.force_alo_passive is False and c.block_fresh_opens is False
    assert c.clip_size_multiplier == D(1)
    assert c.spread_multiplier == D(1) and c.inventory_skew_bps == D(0)
    assert c.internal_cross_priority is True and c.risk_reduction_override is True


def assert_defensive(c):
    assert c.regime == fx.TELEMETRY_STALE_DEFENSIVE
    assert c.block_fresh_opens is True and c.clip_size_multiplier == D(0)
    assert c.force_alo_passive is False and c.internal_cross_priority is False
    assert c.spread_multiplier == D(2)


# ---------------------------------------------------------------------------
# module boundary
# ---------------------------------------------------------------------------

FILES = ("apex/institutional_exec_fusion.py", "apex/fund/portfolio_router.py", "apex/mm_quoting_engine.py",
         "apex/execution/sor_planner.py")


def imported_modules(path):
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
    return names


def test_flags_schema_and_no_live_imports():
    assert fx.PAPER_SHADOW_ONLY is True and fx.LIVE_ORDER_CAPABLE is False
    assert fx.SCHEMA == "apex.institutional_exec_fusion.v1"
    for path in FILES:
        assert not [m for m in imported_modules(path) if m == "apex.live" or m.startswith("apex.live.")], path
    # The engine is a leaf: only the standard library (the replay harness loads lazily).
    top_level = [n for n in ast.parse((ROOT / FILES[0]).read_text(encoding="utf-8")).body
                 if isinstance(n, (ast.Import, ast.ImportFrom))]
    for node in top_level:
        modules = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module]
        assert all(m.split(".")[0] in sys.stdlib_module_names or m == "__future__" for m in modules), modules


# ---------------------------------------------------------------------------
# the six regimes and exact controls
# ---------------------------------------------------------------------------


def test_calm_positive_gamma_controls_are_neutral():
    c = ctl()
    assert c.regime == fx.CALM_POSITIVE_GAMMA
    assert (c.spread_multiplier, c.inventory_skew_bps, c.clip_size_multiplier) == (D(1), D(0), D(1))
    assert (c.force_alo_passive, c.internal_cross_priority, c.block_fresh_opens) == (False, True, False)
    assert c.three_plane_isolated is True and c.risk_reduction_override is False
    assert c.hazards == () and c.schema == fx.SCHEMA


def test_negative_gamma_accelerator():
    c = ctl(gex("-5"))
    assert c.regime == fx.NEGATIVE_GAMMA_ACCELERATOR
    assert (c.spread_multiplier, c.clip_size_multiplier, c.inventory_skew_bps) == (D("1.5"), D("0.75"), D(0))
    assert c.force_alo_passive is True and c.internal_cross_priority is True and not c.block_fresh_opens
    assert "NET_GEX_NEGATIVE" in c.reasons


@pytest.mark.parametrize(("spot", "flip", "hazard"), [
    ("100", "100", True), ("200", "199", True), ("200", "201", True),
    ("200", "198.99", False), ("200", "201.01", False), ("100", "90", False)])
def test_zero_gamma_flip_buffer_is_exact(spot, flip, hazard):
    # |spot - flip| <= 0.5% of spot (either side) is accelerator risk even at positive GEX.
    c = ctl(gex("10", spot_usd=D(spot), zero_gamma_flip_px=D(flip)))
    assert (c.regime == fx.NEGATIVE_GAMMA_ACCELERATOR) is hazard
    if hazard:
        assert "NEAR_ZERO_GAMMA_FLIP" in c.reasons


@pytest.mark.parametrize(("long", "short", "direction", "skew"), [
    ("0.0075", None, "DOWN", D("-5")), (None, "0.0075", "UP", D("5")),
    ("0.0075", "0.0100", "DOWN", D("-5")), ("0.0100", "0.0075", "UP", D("5")),
])
def test_liq_magnet_proximity_widens_and_skews_away_from_victim_side(long, short, direction, skew):
    c = ctl(l=liq(long, short))
    assert c.regime == fx.LIQ_MAGNET_PROXIMITY and c.magnet_direction == direction
    # closeness 1 - 0.0075/0.015 = 0.5: spread 1.25 + 0.75 * 0.5, skew 10 bp * 0.5.
    assert c.spread_multiplier == D("1.625") and c.inventory_skew_bps == skew
    assert c.clip_size_multiplier == D("0.5") and c.force_alo_passive is True


def test_magnet_distance_boundary_and_tie():
    assert ctl(l=liq("0.0150")).regime == fx.LIQ_MAGNET_PROXIMITY            # on the boundary: floor widening, no skew
    assert ctl(l=liq("0.0150")).spread_multiplier == D("1.25") and ctl(l=liq("0.0150")).inventory_skew_bps == D(0)
    assert ctl(l=liq("0.0151")).regime == fx.CALM_POSITIVE_GAMMA
    tie = ctl(l=liq("0.0075", "0.0075"))
    assert tie.magnet_direction == "NONE" and tie.inventory_skew_bps == D(0) and tie.spread_multiplier == D("1.625")
    assert ctl(l=liq("0")).spread_multiplier == D(2) and ctl(l=liq("0")).inventory_skew_bps == D(-10)


@pytest.mark.parametrize(("markout", "toxic"), [
    (D("-5.0001"), True), (D("-5"), False), (D("-4.9999"), False), (D("-100"), True), (D("12"), False),
    ("-6", True), (-6, True), (None, False),
])
def test_toxic_flow_below_minus_five_bp(markout, toxic):
    c = ctl(markout=markout)
    assert (c.regime == fx.TOXIC_FLOW_ADVERSE_SELECTION) is toxic
    if toxic:
        assert (c.spread_multiplier, c.clip_size_multiplier, c.force_alo_passive) == (D(2), D("0.5"), True)
        assert not c.block_fresh_opens and c.internal_cross_priority


@pytest.mark.parametrize("vetoed", [["BTC"], ["btc"], ["BTC-PERP"], ["ETH", "BTC/USDC:USDC"], {"BTC"}, ("BTC_USDT",)])
def test_o4_manipulation_defence_blocks_fresh_opens(vetoed):
    c = ctl(gex("-5"), liq("0.0075"), D("-9"), vetoed)
    assert c.regime == fx.O4_MANIPULATION_DEFENCE
    assert (c.spread_multiplier, c.clip_size_multiplier, c.inventory_skew_bps) == (D(3), D(0), D(0))
    assert (c.block_fresh_opens, c.force_alo_passive, c.internal_cross_priority) == (True, False, False)
    assert "O4_SELF_DEFENCE_NO_HOLD" in c.reasons


def test_o4_veto_is_per_market_and_hip3_labels_are_not_collapsed():
    assert ctl(vetoed=["ETH"]).regime == fx.CALM_POSITIVE_GAMMA
    assert fx.normalize_symbol("xyz:TSLA") == "XYZ:TSLA" != fx.normalize_symbol("abc:TSLA")
    assert fx.normalize_symbol("BTC-PERP") == fx.normalize_symbol("btc/usdc:usdc") == "BTC"
    assert ctl(vetoed=["XYZ:TSLA"], symbol="xyz:TSLA", g=gex(symbol="xyz:TSLA"), l=liq(symbol="xyz:TSLA")).regime == fx.O4_MANIPULATION_DEFENCE
    assert ctl(vetoed=["abc:TSLA"], symbol="xyz:TSLA", g=gex(symbol="xyz:TSLA"), l=liq(symbol="xyz:TSLA")).regime == fx.CALM_POSITIVE_GAMMA


STALE_CASES = {
    "gex_missing": {"g": None},
    "gex_stale": {"g": gex(ts_ms=NOW - 60_001)},
    "gex_future": {"g": gex(ts_ms=NOW + 1)},
    "gex_nan": {"g": gex(total_net_gex_usd=D("NaN"))},
    "gex_snan": {"g": gex(total_net_gex_usd=D("sNaN"))},
    "gex_inf": {"g": gex(total_net_gex_usd=D("Infinity"))},
    "gex_float": {"g": gex(total_net_gex_usd=1.5)},
    "gex_bool": {"g": gex(total_net_gex_usd=True)},
    "gex_regime_disagrees_with_sign": {"g": gex(regime="NEGATIVE_GAMMA_ACCEL")},
    "gex_no_data": {"g": gex(regime="NO_DATA", total_net_gex_usd=D(0))},
    "gex_zero_spot": {"g": gex(spot_usd=D(0))},
    "gex_bad_flip": {"g": gex(zero_gamma_flip_px=D("-1"))},
    "gex_other_market": {"g": gex(symbol="ETH")},
    "gex_ts_missing": {"g": {k: v for k, v in gex().items() if k != "ts_ms"}},
    "liq_missing": {"l": None},
    "liq_stale": {"l": liq(ts_ms=NOW - 30_001)},
    "liq_future": {"l": liq(ts_ms=NOW + 5)},
    "liq_nan": {"l": liq(long=D("NaN"))},
    "liq_out_of_range": {"l": liq(long="2")},
    "liq_negative": {"l": liq(short="-0.01")},
    "liq_key_missing": {"l": {"ts_ms": NOW, "nearest_dense_long_distance_frac": None}},
    "liq_other_market": {"l": liq(symbol="SOL")},
    "tca_nan": {"markout": D("NaN")},
    "tca_inf": {"markout": D("-Infinity")},
    "tca_float": {"markout": -6.0},
    "tca_garbage": {"markout": "abc"},
    "tca_absurd": {"markout": D("1e9")},
    "tca_stale": {"markout": D(-6), "tca_ts_ms": NOW - 300_001},
    "tca_future": {"markout": D(-6), "tca_ts_ms": NOW + 1},
    "o4_missing": {"vetoed": None},
    "o4_string": {"vetoed": "BTC"},
    "o4_non_string_item": {"vetoed": [1]},
    "o4_mapping": {"vetoed": {"BTC": True}},
    "risk_flag_not_bool": {"reduce_only": "yes"},
}


@pytest.mark.parametrize("case", sorted(STALE_CASES))
def test_missing_stale_or_non_finite_telemetry_fails_closed(case):
    kwargs = dict(STALE_CASES[case])
    g = kwargs.pop("g", MISSING)
    l = kwargs.pop("l", MISSING)
    vetoed = kwargs.pop("vetoed", ())
    c = fx.compute_microstructure_regime(
        gex() if g is MISSING else g, liq() if l is MISSING else l, kwargs.pop("markout", None),
        vetoed, symbol="BTC", now_ms=NOW, **kwargs)
    assert_defensive(c)
    assert c.reasons and c.hazards == ("STALE_TELEMETRY",)


def test_freshness_boundaries_are_inclusive():
    assert ctl(gex(ts_ms=NOW - 60_000)).regime == fx.CALM_POSITIVE_GAMMA
    assert ctl(l=liq(ts_ms=NOW - 30_000)).regime == fx.CALM_POSITIVE_GAMMA
    assert ctl(markout=D(-6), tca_ts_ms=NOW - 300_000).regime == fx.TOXIC_FLOW_ADVERSE_SELECTION
    assert ctl(markout=None, tca_ts_ms=NOW - 999_999).regime == fx.CALM_POSITIVE_GAMMA   # nothing marked, nothing stale


def test_regime_priority_and_o4_input_must_be_readable():
    everything = dict(g=gex("-5"), l=liq("0.0075"), markout=D(-9))
    assert ctl(**everything).regime == fx.TOXIC_FLOW_ADVERSE_SELECTION
    assert ctl(everything["g"], everything["l"], None).regime == fx.LIQ_MAGNET_PROXIMITY
    assert ctl(everything["g"], liq()).regime == fx.NEGATIVE_GAMMA_ACCELERATOR
    assert ctl(**everything, vetoed=["BTC"]).regime == fx.O4_MANIPULATION_DEFENCE
    assert ctl(g=None, vetoed=["BTC"]).regime == fx.O4_MANIPULATION_DEFENCE          # known attack beats unknown telemetry
    assert ctl(**everything, vetoed=None).regime == fx.TELEMETRY_STALE_DEFENSIVE     # unreadable O4 list: unknown, defensive
    assert ctl(g=None, **{k: v for k, v in everything.items() if k != "g"}).regime == fx.TELEMETRY_STALE_DEFENSIVE


def test_all_six_regimes_are_reachable_and_ordered_in_registry():
    seen = {ctl().regime, ctl(gex("-1")).regime, ctl(l=liq("0.01")).regime, ctl(markout=D(-6)).regime,
            ctl(vetoed=["BTC"]).regime, ctl(g=None).regime}
    assert seen == set(fx.REGIMES) and len(fx.REGIMES) == 6


def test_hazards_compose_with_cap_and_minimum_clip():
    both = ctl(gex("-5"), liq("0.0075"))
    assert both.regime == fx.LIQ_MAGNET_PROXIMITY and both.hazards == ("NEGATIVE_GAMMA", "LIQ_MAGNET")
    assert both.spread_multiplier == D("2.4375")                                      # 1.5 * 1.625
    assert both.clip_size_multiplier == D("0.5") and both.inventory_skew_bps == D("-5")
    capped = ctl(gex("-5"), liq("0.0075"), D(-9))
    assert capped.spread_multiplier == D(4) and capped.regime == fx.TOXIC_FLOW_ADVERSE_SELECTION   # 4.875 capped
    uncapped = ctl(gex("-5"), liq("0.0075"), D(-9), config=fx.FusionConfig(max_spread_multiplier=D(5)))
    assert uncapped.spread_multiplier == D("4.875")                                    # 1.5 * 1.625 * 2


def test_config_is_validated_and_can_move_thresholds():
    with pytest.raises(ValueError):
        ctl(config=fx.FusionConfig(neg_gamma_clip=D(0)))
    with pytest.raises(ValueError):
        ctl(config={"unknown": 1})
    with pytest.raises(ValueError):
        ctl(config=fx.FusionConfig(toxic_markout_bp=D(1)))
    assert ctl(markout=D("-2"), config=fx.FusionConfig(toxic_markout_bp=D("-1"))).regime == fx.TOXIC_FLOW_ADVERSE_SELECTION
    assert ctl(l=liq("0.025"), config={"magnet_proximity_frac": D("0.03")}).regime == fx.LIQ_MAGNET_PROXIMITY


@pytest.mark.parametrize(("symbol", "now"), [("", NOW), ("*", NOW), (7, NOW), (ADDRESS, NOW), ("BTC", -1), ("BTC", True), ("BTC", 1.5)])
def test_invalid_symbol_or_clock_is_a_caller_error(symbol, now):
    with pytest.raises(ValueError):
        ctl(symbol=symbol, now=now)


# ---------------------------------------------------------------------------
# the risk-reduction invariant
# ---------------------------------------------------------------------------


def telemetry_grid():
    gexes = [gex(), gex("-5"), gex("5", spot_usd=D(100), zero_gamma_flip_px=D(100)), gex(ts_ms=NOW - 70_000), None]
    liqs = [liq(), liq("0.0075"), liq(None, "0.001"), liq(ts_ms=NOW + 9)]
    return product(gexes, liqs, [None, D(-9), D(3)], [(), ("BTC",)])


@pytest.mark.parametrize("flag", ["reduce_only", "halt", "flatten"])
def test_risk_reductions_are_never_delayed_blocked_or_clipped_in_any_regime(flag):
    regimes = set()
    for g, l, markout, vetoed in telemetry_grid():
        reduction = ctl(g, l, markout, vetoed, **{flag: True})
        assert_identity(reduction)
        assert reduction.override_reason == flag.upper()
        regimes.add(reduction.regime)
        normal = ctl(g, l, markout, vetoed)
        assert reduction.regime == normal.regime and normal.risk_reduction_override is False   # diagnostics still honest
    assert regimes == set(fx.REGIMES)


def test_controls_cannot_be_constructed_in_violation_of_the_invariants():
    base = dict(symbol="BTC", now_ms=NOW, regime=fx.NEGATIVE_GAMMA_ACCELERATOR, spread_multiplier=D(1),
                inventory_skew_bps=D(0), clip_size_multiplier=D(1), force_alo_passive=False,
                internal_cross_priority=True, block_fresh_opens=False)
    assert fx.FusionControls(**base)
    bad = [
        {"risk_reduction_override": True, "override_reason": "FLATTEN", "force_alo_passive": True},
        {"risk_reduction_override": True, "override_reason": "HALT", "clip_size_multiplier": D("0.5")},
        {"risk_reduction_override": True, "override_reason": "REDUCE_ONLY", "block_fresh_opens": True,
         "clip_size_multiplier": D(0), "internal_cross_priority": False},
        {"risk_reduction_override": True},                                   # override flag without a reason
        {"override_reason": "FLATTEN"},                                      # reason without the flag
        {"block_fresh_opens": True},                                         # block needs a zero clip
        {"clip_size_multiplier": D(0)},                                      # zero clip needs the block
        {"internal_cross_priority": False},                                  # no crossing is only for blocked opens
        {"three_plane_isolated": False}, {"live_order_capable": True}, {"paper_shadow_only": False},
        {"schema": "other"}, {"regime": "NOPE"}, {"magnet_direction": "SIDEWAYS"},
        {"spread_multiplier": D("0.9")}, {"spread_multiplier": 1.5}, {"clip_size_multiplier": D("1.1")},
        {"inventory_skew_bps": D("NaN")}, {"symbol": ADDRESS}, {"now_ms": -1}, {"force_alo_passive": 1},
    ]
    for change in bad:
        with pytest.raises(ValueError):
            fx.FusionControls(**(base | change))


def test_invariants_hold_over_a_random_telemetry_walk():
    rng = random.Random(28)
    for _ in range(400):
        g = gex(rng.choice(["-9", "-1", "0", "1", "9"]), ts_ms=NOW - rng.choice([0, 1, 59_999, 60_001]))
        l = liq(rng.choice([None, "0", "0.005", "0.015", "0.02"]), rng.choice([None, "0.01", "0.5"]))
        markout = rng.choice([None, D("-20"), D("-5"), D("-4.99"), D("7")])
        vetoed = rng.choice([(), ("BTC",), ("ETH",)])
        c = ctl(g, l, markout, vetoed)
        assert c == ctl(g, l, markout, vetoed)                                         # deterministic
        defensive = c.regime in (fx.O4_MANIPULATION_DEFENCE, fx.TELEMETRY_STALE_DEFENSIVE)
        assert c.block_fresh_opens == (c.clip_size_multiplier == 0) == defensive
        assert D(0) <= c.clip_size_multiplier <= D(1) and D(1) <= c.spread_multiplier <= D(4)
        assert c.internal_cross_priority or c.block_fresh_opens
        assert c.regime in fx.REGIMES and c.three_plane_isolated is True
        if defensive:
            assert not c.force_alo_passive and not c.internal_cross_priority
        for flag in ("reduce_only", "halt", "flatten"):
            assert_identity(ctl(g, l, markout, vetoed, **{flag: True}))


# ---------------------------------------------------------------------------
# Three-Plane Isolation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key", ["customer_orders", "customerFunds", "client_order_id", "retail_flow", "user_orders",
                                 "private-key", "apiSecret", "seed_phrase", "mnemonic", "password"])
def test_customer_and_secret_fields_are_refused_anywhere_in_the_inputs(key):
    with pytest.raises(fx.ThreePlaneIsolationError):
        ctl(g=gex(**{key: 1}))
    with pytest.raises(fx.ThreePlaneIsolationError):
        ctl(l={**liq(), "nested": [{key: 1}]})
    with pytest.raises(fx.ThreePlaneIsolationError):
        ctl(vetoed=[{key: 1}])
    with pytest.raises(fx.ThreePlaneIsolationError):
        fx.build_institutional_exec_fusion_snapshot([{"symbol": "BTC", key: 1}], now_ms=NOW)


def test_outputs_are_always_isolated_and_carry_no_input_payload():
    c = ctl(gex("-5", note=ADDRESS), liq("0.0075"), D(-9))
    row = c.to_row()
    assert c.three_plane_isolated is True and row["three_plane_isolated"] is True and row["live_order_capable"] is False
    assert ADDRESS not in json.dumps(row) and set(row["diagnostics"]) == {
        "flip_distance_frac", "magnet_distance_frac", "net_gex_usd", "tca_markout_bp"}


# ---------------------------------------------------------------------------
# rows, coercion and market lookup
# ---------------------------------------------------------------------------


def test_row_round_trip_and_tamper_detection():
    c = ctl(gex("-5"), liq("0.0075"), D(-9))
    row = json.loads(json.dumps(c.to_row()))
    assert fx.FusionControls.from_mapping(row) == c and row["controls_sha256"] == c.controls_sha256
    for field, value in [("clip_size_multiplier", "1"), ("block_fresh_opens", True), ("spread_multiplier", "1"),
                         ("regime", fx.CALM_POSITIVE_GAMMA)]:
        controls, valid = fx.coerce_fusion_controls(dict(row, **{field: value}), symbol="BTC", now_ms=NOW)
        assert valid is False
        assert_defensive(controls)


@pytest.mark.parametrize("junk", [None, 7, "controls", object(), {}, {"regime": "x"}, [], 1.5])
def test_corrupt_controls_become_defensive_not_exceptions(junk):
    controls, valid = fx.coerce_fusion_controls(junk, symbol="BTC", now_ms=NOW)
    assert valid is False
    assert_defensive(controls)
    assert fx.controls_for_market(junk, "BTC", NOW).block_fresh_opens is True


def test_controls_for_market_resolves_symbol_wildcard_and_missing():
    btc, eth = ctl(), ctl(gex("-5", symbol="ETH"), liq(symbol="ETH"), symbol="ETH")
    wildcard = replace(btc, symbol="*")
    assert fx.controls_for_market(btc, "btc-perp", NOW) == btc
    assert fx.controls_for_market(btc, "ETH", NOW).regime == fx.TELEMETRY_STALE_DEFENSIVE          # BTC controls on an ETH market
    assert fx.controls_for_market(wildcard, "ETH", NOW) == wildcard
    assert fx.controls_for_market({"BTC": btc, "eth": eth}, "ETH", NOW) == eth
    assert fx.controls_for_market({"BTC": btc}, "SOL", NOW).regime == fx.TELEMETRY_STALE_DEFENSIVE
    assert fx.controls_for_market({"BTC": btc, "*": wildcard}, "SOL", NOW) == wildcard
    assert fx.controls_for_market(btc, 7, NOW).block_fresh_opens is True
    with pytest.raises(fx.ThreePlaneIsolationError):
        fx.controls_for_market({"BTC": btc, "customer_orders": 1}, "BTC", NOW)


# ---------------------------------------------------------------------------
# real upstream engines through the adapters
# ---------------------------------------------------------------------------


def real_sol_vol_snapshot():
    now = cascade.SAMPLE_NOW_MS
    day = 86_400_000
    quotes = [
        vol.OptionQuote("SOL", "offline-sample", now + days * day, D(strike), side, None, None, D(iv), D(oi), ts_ms=now)
        for days, rows in (
            (30, ((85, "put", "0.65", 220), (100, "put", "0.55", 90), (100, "call", "0.55", 80),
                  (112, "call", "0.52", 180))),
            (60, ((100, "put", "0.57", 60), (100, "call", "0.57", 65))),
        )
        for strike, side, iv, oi in rows
    ]
    return vol.build_vol_surface_snapshot({"SOL": D(100)}, quotes, now, {"SOL": D("0.48")}, D(100_000))


def test_fuses_the_real_vol_surface_liq_desk_and_tca_outputs():
    snapshot = real_sol_vol_snapshot()
    frames = cascade.build_offline_sample_timeline()
    gex_state = fx.gex_state_from_vol_surface(snapshot, "SOL")
    assert gex_state["regime"] == "POSITIVE_GAMMA_PIN" and gex_state["zero_gamma_flip_px"] > 97

    def report(i):
        f = frames[i]
        return cascade.evaluate_liq_desk_snapshot(
            f["positions"], f["market"], f["now_ms"], oracle_states=f["oracle_states"], fade_side=f["fade_side"])

    calm_report = report(0)
    liq_state = fx.liq_magnet_state_from_liq_desk(calm_report)
    assert liq_state["nearest_dense_long_distance_frac"] == D("0.015") and liq_state["symbol"] == "SOL"
    fill = tca.ExecutionFill("f1", "o1", "hyperliquid", "SOL", "prop_mm", "buy", D(2), D(100), D(100), D(100), D(0),
                             False, NOW - 40_000, NOW - 40_000, {5: D("99.9"), 30: D("100.2")})
    analysis = tca.analyze_execution_tca(fill, now_ms=NOW)
    toxic_bp = fx.tca_markout_bp_from_analyses([analysis], horizon_s=5)
    assert toxic_bp == D(-10) and fx.tca_markout_bp_from_analyses([analysis], horizon_s=30) == D(20)
    assert fx.tca_markout_bp_from_analyses([analysis], horizon_s=60) is None

    now = calm_report["now_ms"]
    wide = fx.FusionConfig(magnet_proximity_frac=D("0.03"))
    magnet = fx.compute_microstructure_regime(gex_state, liq_state, None, fx.o4_vetoed_symbols_from_liq_desk(calm_report),
                                              symbol="SOL", now_ms=now, config=wide)
    assert magnet.regime == fx.LIQ_MAGNET_PROXIMITY and magnet.magnet_direction == "DOWN"
    assert magnet.inventory_skew_bps == D(-5) and magnet.spread_multiplier == D("1.625")
    toxic = fx.compute_microstructure_regime(gex_state, liq_state, toxic_bp, (), symbol="SOL", now_ms=now, config=wide)
    assert toxic.regime == fx.TOXIC_FLOW_ADVERSE_SELECTION and toxic.hazards == ("LIQ_MAGNET", "TOXIC_FLOW")

    attack = report(4)
    assert fx.o4_vetoed_symbols_from_liq_desk(attack) == ("JELLY",)
    sol = fx.compute_microstructure_regime(gex_state, fx.liq_magnet_state_from_liq_desk(attack), None,
                                           fx.o4_vetoed_symbols_from_liq_desk(attack), symbol="SOL", now_ms=attack["now_ms"],
                                           config=wide)
    assert sol.regime == fx.LIQ_MAGNET_PROXIMITY                                  # SOL itself is not under attack
    jelly = fx.compute_microstructure_regime(None, None, None, fx.o4_vetoed_symbols_from_liq_desk(attack),
                                             symbol="JELLY", now_ms=attack["now_ms"])
    assert jelly.regime == fx.O4_MANIPULATION_DEFENCE and jelly.block_fresh_opens


def test_adapters_reject_malformed_upstream_output():
    with pytest.raises(ValueError):
        fx.gex_state_from_vol_surface({"assets": {}}, "BTC")
    with pytest.raises(ValueError):
        fx.liq_magnet_state_from_liq_desk({})
    with pytest.raises(ValueError):
        fx.o4_vetoed_symbols_from_liq_desk({})
    with pytest.raises(ValueError):
        fx.tca_markout_bp_from_analyses([{"notional_usd": D(0), "markout_curve": {5: {"markout_pnl_bp": D(1)}}}])
    with pytest.raises(ValueError):
        fx.tca_markout_bp_from_analyses([{"markout_curve": {5: {}}}])
    assert fx.tca_markout_bp_from_analyses([]) is None


# ---------------------------------------------------------------------------
# snapshot, digest series and prefix_sha256 causality
# ---------------------------------------------------------------------------


def market_frame(symbol="BTC", net="100", long=None, markout=None, vetoed=(), now=NOW, **extra):
    return {"symbol": symbol, "gex_state": gex(net, symbol=symbol, ts_ms=now),
            "liq_magnet_state": liq(long, symbol=symbol, ts_ms=now), "tca_markout_bp": markout,
            "o4_vetoed_symbols": list(vetoed)} | extra


def test_snapshot_is_viewer_safe_canonical_and_verifiable():
    frames = [market_frame(), market_frame("ETH", "-5"), market_frame("SOL", markout=D(-8)),
              market_frame("XRP", vetoed=["XRP"]), {"symbol": "DOGE"}, market_frame("ADA", reduce_only=True, markout=D(-8))]
    snap = fx.build_institutional_exec_fusion_snapshot(frames, now_ms=NOW, metadata={ADDRESS: [ADDRESS]})
    assert snap["schema"] == fx.SCHEMA and snap["paper_shadow_only"] is True
    assert snap["live_order_capable"] is False and snap["three_plane_isolated"] is True
    assert [row["regime"] for row in snap["markets"]] == [
        fx.CALM_POSITIVE_GAMMA, fx.NEGATIVE_GAMMA_ACCELERATOR, fx.TOXIC_FLOW_ADVERSE_SELECTION,
        fx.O4_MANIPULATION_DEFENCE, fx.TELEMETRY_STALE_DEFENSIVE, fx.TOXIC_FLOW_ADVERSE_SELECTION]
    assert snap["markets"][-1]["risk_reduction_override"] is True and snap["markets"][-1]["clip_size_multiplier"] == "1"
    assert snap["summary"]["market_count"] == 6 and snap["summary"]["fresh_open_blocked_markets"] == 2
    assert snap["summary"]["risk_reduction_override_markets"] == 1
    assert snap["summary"]["regime_counts"][fx.TOXIC_FLOW_ADVERSE_SELECTION] == 2
    assert ADDRESS not in json.dumps(snap) and "<masked-address>" in json.dumps(snap)
    assert fx.verify_institutional_exec_fusion_snapshot(json.loads(json.dumps(snap)))
    assert snap == fx.build_institutional_exec_fusion_snapshot(frames, now_ms=NOW, metadata={ADDRESS: [ADDRESS]})


def test_snapshot_never_carries_raw_telemetry():
    snap = fx.build_institutional_exec_fusion_snapshot([market_frame(net="12345.678")], now_ms=NOW)
    text = json.dumps(snap)
    assert snap["markets"][0]["diagnostics"]["net_gex_usd"] == "12345.678"             # the one derived diagnostic
    assert text.count("12345.678") == 1
    assert "spot_usd" not in text and "zero_gamma_flip_px" not in text and "nearest_dense" not in text


@pytest.mark.parametrize("field", ["summary", "markets", "risk_warnings", "content_sha256", "three_plane_isolated",
                                   "now_ms", "live_order_capable", "schema"])
def test_snapshot_tamper_is_detected(field):
    snap = fx.build_institutional_exec_fusion_snapshot([market_frame(net="-5")], now_ms=NOW)
    assert fx.verify_institutional_exec_fusion_snapshot(snap)
    snap[field] = "changed"
    assert not fx.verify_institutional_exec_fusion_snapshot(snap)


def test_snapshot_row_tamper_and_non_snapshots_are_detected():
    snap = fx.build_institutional_exec_fusion_snapshot([market_frame(net="-5")], now_ms=NOW)
    snap["markets"][0]["clip_size_multiplier"] = "1"
    assert not fx.verify_institutional_exec_fusion_snapshot(snap)
    for junk in (None, [], {}, {"schema": fx.SCHEMA}, "x"):
        assert fx.verify_institutional_exec_fusion_snapshot(junk) is False


def series(count=8):
    return [market_frame(net=str(i - 3), long=None if i % 3 else "0.005", markout=D(2 * i - 9), now=NOW + 1000 * i)
            | {"now_ms": NOW + 1000 * i} for i in range(count)]


def test_digest_series_one_distinct_digest_per_independent_frame():
    frames = series()
    digests = fx.institutional_exec_fusion_digest_series(frames)
    assert len(digests) == len(frames) and len(set(digests)) == len(frames) and all(digests)
    assert digests == fx.institutional_exec_fusion_digest_series(frames)
    assert digests[:3] == fx.institutional_exec_fusion_digest_series(frames[:3])         # prefix = stateless
    rejected = int(fx._sha256({"schema": fx.SCHEMA, "reason": "INVALID_FRAME"}), 16)
    mixed = fx.institutional_exec_fusion_digest_series([None, "junk", {"now_ms": -1}, {"now_ms": True}])
    assert mixed == [rejected] * 4 and rejected not in digests                              # fixed rejection digest, no raise
    assert fx.institutional_exec_fusion_digest_series([{"now_ms": NOW}]) != [rejected]       # a clocked, symbol-less frame is defensive


@pytest.mark.parametrize("seed", [0, 7, 28])
def test_prefix_sha256_causality_proof_passes(seed):
    frames = series()
    proof = fx.prove_fusion_causality(frames, seed=seed)
    assert proof["passed"] is True and set(proof["prefix_sha256"]) == set(range(1, len(frames)))
    assert all(len(h) == 64 for h in proof["prefix_sha256"].values())
    assert proof == prove_causality(fx.institutional_exec_fusion_digest_series, frames, seed=seed)


def test_causality_harness_catches_a_deliberate_lookahead_control():
    frames = series(6)

    def lookahead(rows):
        digests = fx.institutional_exec_fusion_digest_series(rows)
        return digests[1:] + digests[-1:]

    failed = fx.prove_fusion_causality(frames, cuts=[3], fn=lookahead)
    assert failed["passed"] is False and failed["offending_index"] == 2

    def smeared(rows):
        digests = fx.institutional_exec_fusion_digest_series(rows)
        return [digests[-1]] * len(rows)

    assert fx.prove_fusion_causality(frames, fn=smeared)["passed"] is False


def test_digest_series_refuses_isolation_violations_instead_of_hiding_them():
    with pytest.raises(fx.ThreePlaneIsolationError):
        fx.institutional_exec_fusion_digest_series([dict(market_frame(), now_ms=NOW, customer_orders=[1])])


# ---------------------------------------------------------------------------
# portfolio_router hook
# ---------------------------------------------------------------------------

ISOLATION = pr.PlaneIsolationConfig("0x" + "ab" * 20, intafaced_builder_address="0x" + "cd" * 20)
SLEEVES = ("cross_venue_arb", "hedge_fund_core", "prop_mm")


def intent(intent_id, sleeve="prop_mm", side="buy", qty="1", symbol="BTC", **overrides):
    trade = pr.SleeveIntent(intent_id, sleeve, "hl", symbol, side, D(qty), D("100"), D("100"))
    return replace(trade, **overrides)


def route_kwargs(**overrides):
    inputs = {
        "isolation": ISOLATION, "now_ms": NOW,
        "budgets": {s: pr.SleeveBudget(s, D("10000"), D("100000"), D("100000"), D("5"), {"hl"}) for s in SLEEVES},
        "venues": {"hl": pr.VenueState("hl", D("1000000"), D("200"))},
        "sleeve_positions_usd": {s: {} for s in SLEEVES}, "sleeve_drawdowns_pct": {s: D("0") for s in SLEEVES},
        "fee_rates": {"hl": D("0.00045")},
    }
    return inputs | overrides


def fused(intents, ctrl, **overrides):
    return pr.route_with_microstructure_fusion(intents, ctrl, **route_kwargs(**overrides))


def base_route(intents, **overrides):
    return pr.route_portfolio_cycle(intents, **route_kwargs(**overrides))


def order_book(plan):
    return {(o.symbol, o.side, o.reduce_only): o for o in plan.external_orders}


def test_calm_regime_is_exactly_the_plain_router():
    intents = [intent("a", qty="5"), intent("b", "cross_venue_arb", "sell", "2"),
               intent("r", "hedge_fund_core", "sell", "4", symbol="ETH", reduce_only=True)]
    result = fused(intents, {"BTC": ctl(), "ETH": ctl(gex(symbol="ETH"), liq(symbol="ETH"), symbol="ETH")})
    assert result.plan == base_route(intents) and result.suppressions == ()
    assert result.three_plane_isolated is True and len(result.fusion_sha256) == 64
    assert {s for s, _, _ in result.controls} == {"BTC"}         # reductions never consult the overlay


def test_internal_cross_runs_first_then_clips_only_the_net_opening_residual():
    intents = [intent("a", qty="5"), intent("b", "cross_venue_arb", "sell", "2")]
    result = fused(intents, ctl(gex("-5")))                                    # clip 0.75
    base = base_route(intents)
    assert result.plan.internal_fills == base.internal_fills
    assert [(f.buy_intent_id, f.sell_intent_id, f.qty, f.exec_px) for f in result.plan.internal_fills] == [
        ("a", "b", D(2), D(100))]
    [order] = result.plan.external_orders
    assert (order.side, order.qty, order.reduce_only) == ("buy", D("2.25"), False)
    assert order.route_id != base.external_orders[0].route_id and order.limit_px == D(100)
    [cut] = result.suppressions
    assert (cut.intent_id, cut.qty, cut.reason, cut.side) == ("a", D("0.75"), "fusion_clip", "buy")
    # exact conservation: crossed + routed + suppressed == intent qty
    assert D(2) + order.qty + cut.qty == D(5)
    assert result.plan.plan_sha256 != base.plan_sha256 and result.plan.accepted_intents == base.accepted_intents


def test_clip_is_exact_across_merged_sleeves_and_awkward_decimals():
    intents = [intent("a", qty="3.003"), intent("c", "hedge_fund_core", "buy", "2.2"),
               intent("b", "cross_venue_arb", "sell", "1.001")]
    ctrl = custom_controls("0.625")
    result = fused(intents, ctrl)
    base = base_route(intents)
    [before], [after] = base.external_orders, result.plan.external_orders
    assert after.qty == before.qty * D("0.625")
    assert sum(s.qty for s in result.suppressions) == before.qty - after.qty
    by_intent = {s.intent_id: s.qty for s in result.suppressions}
    crossed = {f.buy_intent_id: f.qty for f in base.internal_fills}
    for i in intents:
        if i.side == "buy":
            remaining = i.qty - crossed.get(i.intent_id, D(0))
            assert by_intent[i.intent_id] == remaining * (D(1) - D("0.625"))
            assert crossed.get(i.intent_id, D(0)) + remaining * D("0.625") + by_intent[i.intent_id] == i.qty
    assert after.source_intent_ids == before.source_intent_ids and after.contributing_sleeves == before.contributing_sleeves


def test_block_fresh_opens_after_crossing_withholds_the_whole_residual():
    intents = [intent("a", qty="5"), intent("b", "cross_venue_arb", "sell", "2")]
    result = fused(intents, custom_controls(0, alo=False, cross=True))
    assert result.plan.external_orders == () and len(result.plan.internal_fills) == 1
    [cut] = result.suppressions
    assert (cut.intent_id, cut.qty, cut.reason) == ("a", D(3), "fusion_block_fresh_opens")
    assert D(2) + cut.qty == D(5) and result.plan.rejections == ()


def test_o4_and_stale_stop_opens_before_crossing_but_reductions_pass_untouched():
    intents = [intent("a", qty="5"), intent("b", "cross_venue_arb", "sell", "2"),
               intent("r1", "hedge_fund_core", "sell", "3", reduce_only=True),
               intent("r2", "prop_mm", "buy", "1", symbol="ETH", reduce_only=True)]
    reductions_only = base_route([i for i in intents if i.reduce_only])
    for ctrl in (ctl(vetoed=["BTC"]), ctl(g=None)):
        result = fused(intents, {"BTC": ctrl, "ETH": ctl(gex(symbol="ETH"), liq(symbol="ETH"), symbol="ETH")})
        assert sorted((r.intent_id, r.reason) for r in result.plan.rejections) == [
            ("a", "fusion_block_fresh_opens"), ("b", "fusion_block_fresh_opens")]
        assert result.plan.internal_fills == () and result.suppressions == ()
        assert {i.intent_id for i in result.plan.accepted_intents} == {"r1", "r2"}
        assert result.plan.external_orders == reductions_only.external_orders          # same route ids: untouched


@pytest.mark.parametrize(("ctrl", "openings_dropped"), [
    (ctl(), False), (ctl(gex("-5")), False), (ctl(l=liq("0.005")), False), (ctl(markout=D(-9)), False),
    (custom_controls(0), False), (custom_controls("0.1"), False),
    (ctl(vetoed=["BTC"]), True), (ctl(g=None), True), (None, True), ("garbage", True), ({"BTC": None}, True),
])
def test_reduction_first_intents_and_orders_are_never_touched(ctrl, openings_dropped):
    # BTC: the reduce-only sell crosses the opening buy, and its remainder (plus an opening sell) goes external.
    intents = [intent("a", "cross_venue_arb", "buy", "1"), intent("b", "prop_mm", "sell", "2"),
               intent("r1", "hedge_fund_core", "sell", "4", reduce_only=True),
               intent("r2", "hedge_fund_core", "buy", "2", symbol="ETH", reduce_only=True)]
    result = fused(intents, ctrl)
    reference = base_route([i for i in intents if i.reduce_only] if openings_dropped else intents)
    assert [o for o in result.plan.external_orders if o.reduce_only] == [o for o in reference.external_orders if o.reduce_only]
    assert any(o.reduce_only and o.symbol == "BTC" for o in result.plan.external_orders)
    assert any(o.reduce_only and o.symbol == "ETH" for o in result.plan.external_orders)
    assert {"r1", "r2"} <= {i.intent_id for i in result.plan.accepted_intents}
    assert all(s.intent_id not in ("r1", "r2") for s in result.suppressions)
    if not openings_dropped:
        assert result.plan.internal_fills == reference.internal_fills


def test_a_corrupt_or_missing_control_stops_opens_but_never_raises_on_reductions():
    intents = [intent("a", qty="2"), intent("r", "hedge_fund_core", "sell", "1", symbol="ETH", reduce_only=True)]
    for ctrl in (None, 7, object(), {"ETH": ctl()}, {"regime": "x", "spread_multiplier": 1}, {"BTC": object()}):
        result = fused(intents, ctrl)
        assert [(r.intent_id, r.reason) for r in result.plan.rejections] == [("a", "fusion_block_fresh_opens")]
        assert [(o.symbol, o.reduce_only) for o in result.plan.external_orders] == [("ETH", True)]


def test_per_market_controls_are_independent():
    intents = [intent("a", qty="4"), intent("e", "prop_mm", "buy", "4", symbol="ETH")]
    result = fused(intents, {"BTC": ctl(gex("-5")), "ETH": ctl(gex(symbol="ETH"), liq(symbol="ETH"), symbol="ETH")})
    orders = order_book(result.plan)
    assert orders[("BTC", "buy", False)].qty == D(3) and orders[("ETH", "buy", False)].qty == D(4)
    assert [(s.symbol, s.qty) for s in result.suppressions] == [("BTC", D(1))]


def test_fusion_plan_is_deterministic_and_route_ids_depend_on_the_clip():
    intents = [intent("a", qty="5"), intent("b", "cross_venue_arb", "sell", "2")]
    first, second = fused(intents, ctl(gex("-5"))), fused(intents, ctl(gex("-5")))
    assert first == second and first.fusion_sha256 == second.fusion_sha256
    other = fused(intents, custom_controls("0.5"))
    assert other.plan.external_orders[0].route_id != first.plan.external_orders[0].route_id
    assert other.fusion_sha256 != first.fusion_sha256
    assert fused(iter(intents), ctl(gex("-5"))) == first                                # any iterable of intents


def test_router_conservation_property_over_random_books_and_clips():
    rng = random.Random(2811)
    clips = ["1", "0.75", "0.5", "0.625", "0.333333", "0.000001", "0"]
    for _ in range(150):
        intents = []
        for n in range(rng.randint(1, 7)):
            intents.append(intent(
                f"i{n}", rng.choice(SLEEVES), rng.choice(["buy", "sell"]),
                f"{rng.randint(1, 900) / rng.choice([1, 10, 100, 1000])}",
                symbol=rng.choice(["BTC", "ETH"]), reduce_only=rng.random() < 0.3))
        clip = rng.choice(clips)
        ctrl = custom_controls(clip, cross=True)
        base = base_route(intents)
        result = fused(intents, ctrl)
        assert result.plan.accepted_intents == base.accepted_intents
        assert result.plan.internal_fills == base.internal_fills
        before = {}
        for o in base.external_orders:
            before[(o.symbol, o.reduce_only, o.side)] = before.get((o.symbol, o.reduce_only, o.side), D(0)) + o.qty
        after = {}
        for o in result.plan.external_orders:
            after[(o.symbol, o.reduce_only, o.side)] = after.get((o.symbol, o.reduce_only, o.side), D(0)) + o.qty
        cut = {}
        for s in result.suppressions:
            assert s.qty > 0
            cut[(s.symbol, False, s.side)] = cut.get((s.symbol, False, s.side), D(0)) + s.qty
        for key, qty in before.items():
            assert after.get(key, D(0)) + cut.get(key, D(0)) == qty
            if key[1]:                                                               # reductions: identical
                assert after[key] == qty and key not in cut
            else:
                assert after.get(key, D(0)) == qty * D(clip)
        assert [o for o in result.plan.external_orders if o.reduce_only] == [o for o in base.external_orders if o.reduce_only]


def test_router_three_plane_isolation_and_input_validation():
    intents = [intent("a")]
    with pytest.raises(pr.ThreePlaneIsolationError):
        fused(intents, {"BTC": ctl(), "customer_orders": 1})
    with pytest.raises(pr.ThreePlaneIsolationError):
        fused([intent("a", metadata={"customer_funds": 1})], ctl())
    with pytest.raises(pr.ThreePlaneIsolationError):
        fused(intents, ctl(), payload={"retail_flow": 1})
    with pytest.raises(pr.ThreePlaneIsolationError):
        fused(intents, ctl(), isolation=pr.PlaneIsolationConfig("0x" + "ab" * 20, apex_account_mode="standard"))
    with pytest.raises(ValueError, match="duplicate intent ID"):
        fused([intent("a"), intent("a", "hedge_fund_core")], ctl(vetoed=["BTC"]))
    with pytest.raises(ValueError, match="now_ms"):
        fused(intents, ctl(), now_ms=-1)
    result = fused([intent("bad", qty="0"), "junk"], ctl())
    assert [r.reason for r in result.plan.rejections] == ["invalid_intent", "invalid_intent"]


def test_fusion_never_mutates_its_inputs():
    intents = [intent("a", qty="5"), intent("b", "cross_venue_arb", "sell", "2")]
    snapshot = list(intents)
    ctrl = ctl(gex("-5"))
    fused(intents, ctrl)
    assert intents == snapshot and ctrl == ctl(gex("-5"))


# ---------------------------------------------------------------------------
# mm_quoting_engine hook
# ---------------------------------------------------------------------------

MM_NOW = 100_000
TICK = D("0.05")


def mm_book(**changes):
    return replace(mm.PublicBookState("BTC", "PUBLIC", D("99.75"), D("100.25"), 1000, 1000, D(".05"), D(".03"), 100,
                                      D(".2"), MM_NOW, oracle_timestamp_ms=MM_NOW), **changes)


def mm_ladder(position=0, **options):
    book = mm_book()
    flow = mm.compute_flow_toxicity(book, [mm.PublicTradeBar("BTC", "PUBLIC", MM_NOW, 5000, 5000)], now_ms=MM_NOW)
    return mm.compute_quote_ladder(book, mm.InventoryState(position, 100, 1000, D(".75")), flow, now_ms=MM_NOW, **options)


def snap_up(value, step):
    return (value / step).to_integral_value(rounding=ROUND_CEILING) * step


def prices(rows):
    return [row["price"] for row in rows]


NEG_GEX_DOWN_MAGNET = ctl(gex("-5"), liq("0.0075"))          # spread 2.4375, skew -5 bp


def test_negative_gex_and_near_liq_magnet_widen_spreads_and_skew_the_exposed_bids():
    base = mm_ladder(0)
    out = mm.apply_microstructure_fusion_to_quotes(base, NEG_GEX_DOWN_MAGNET, tick_size=TICK)
    widen = D("1.4375")
    skew = base["reservation_price"] * D("5") / D(10_000)
    bid_shift = snap_up(base["bid_half_spread"] * widen + skew, TICK)
    ask_shift = snap_up(base["ask_half_spread"] * widen, TICK)
    assert bid_shift > ask_shift > base["ask_half_spread"] * widen - TICK
    assert prices(out["bids"]) == [p - bid_shift for p in prices(base["bids"])]
    assert prices(out["asks"]) == [p + ask_shift for p in prices(base["asks"])]
    assert out["fusion"]["bid_shift"] == bid_shift and out["fusion"]["ask_shift"] == ask_shift
    for row in out["bids"] + out["asks"]:
        assert row["price"] % TICK == 0 and row["post_only"] is True
    assert out["bids"][0]["price"] < out["asks"][0]["price"] < D("200") and out["bids"][0]["price"] < mm_book().best_bid
    # everything but prices is untouched, and the input ladder is not modified
    for before, after in zip(base["bids"] + base["asks"], out["bids"] + out["asks"]):
        assert {k: v for k, v in before.items() if k != "price"} == {k: v for k, v in after.items() if k != "price"}
    assert {k: v for k, v in out.items() if k not in ("bids", "asks", "fusion")} == {
        k: v for k, v in base.items() if k not in ("bids", "asks")}
    assert out["fusion"]["regime"] == fx.LIQ_MAGNET_PROXIMITY and out["fusion"]["three_plane_isolated"] is True
    assert out["fusion"]["controls_sha256"] == NEG_GEX_DOWN_MAGNET.controls_sha256 and "fusion" not in base


@pytest.mark.parametrize(("long", "short", "bids_back_off"), [("0.0075", None, True), (None, "0.0075", False)])
def test_skew_backs_off_the_side_the_cascade_runs_over(long, short, bids_back_off):
    ctrl = ctl(l=liq(long, short))                                  # 1.625 spread, +/-5 bp skew
    base = mm_ladder(0)
    out = mm.apply_microstructure_fusion_to_quotes(base, ctrl, tick_size=TICK)
    bid_shift, ask_shift = out["fusion"]["bid_shift"], out["fusion"]["ask_shift"]
    assert (bid_shift > ask_shift) is bids_back_off and (ask_shift > bid_shift) is (not bids_back_off)
    plain = ctl(gex("-5"))
    assert mm.apply_microstructure_fusion_to_quotes(base, plain, tick_size=TICK)["fusion"]["bid_shift"] == \
        mm.apply_microstructure_fusion_to_quotes(base, plain, tick_size=TICK)["fusion"]["ask_shift"]


def test_o4_halts_fresh_quoting_but_keeps_the_inventory_reducing_side_live_and_unchanged():
    o4 = ctl(vetoed=["BTC"])
    flat = mm_ladder(0)
    out = mm.apply_microstructure_fusion_to_quotes(flat, o4)
    assert out["bids"] == [] and out["asks"] == [] and out["pull_reason"] == "FUSION_O4_MANIPULATION_DEFENCE"
    assert out["fusion"]["pulled_bids"] == 3 and out["fusion"]["pulled_asks"] == 3
    long = mm_ladder(2)                       # long: asks reduce
    kept = mm.apply_microstructure_fusion_to_quotes(long, o4)
    assert kept["bids"] == [] and kept["asks"] == long["asks"] and kept["pull_reason"] is None and long["asks"]
    short = mm_ladder(-2)                     # short: bids reduce
    kept = mm.apply_microstructure_fusion_to_quotes(short, o4)
    assert kept["asks"] == [] and kept["bids"] == short["bids"] and short["bids"]
    capped = mm_ladder(15)                    # hard-cap ladder is already reduce-only
    assert capped["reduce_only"] and mm.apply_microstructure_fusion_to_quotes(capped, o4)["asks"] == capped["asks"]
    stale = mm.apply_microstructure_fusion_to_quotes(long, ctl(g=None))
    assert stale["bids"] == [] and stale["asks"] == long["asks"]


@pytest.mark.parametrize("position", [-9, -2, 2, 9])
def test_the_reducing_side_is_never_widened_skewed_or_removed(position):
    base = mm_ladder(position)
    reducing = "asks" if position > 0 else "bids"
    increasing = "bids" if position > 0 else "asks"
    for ctrl in (NEG_GEX_DOWN_MAGNET, ctl(l=liq(None, "0.0075")), ctl(markout=D(-9)), ctl(vetoed=["BTC"]), ctl(g=None)):
        out = mm.apply_microstructure_fusion_to_quotes(base, ctrl, tick_size=TICK)
        assert out[reducing] == base[reducing]
        for old, new in zip(base[increasing], out[increasing]):                  # increasing side only moves away
            assert (new["price"] <= old["price"]) if increasing == "bids" else (new["price"] >= old["price"])


@pytest.mark.parametrize("flag", ["reduce_only", "halt", "flatten"])
def test_reduce_only_halt_and_flatten_controls_leave_the_ladder_unchanged(flag):
    base = mm_ladder(0)
    out = mm.apply_microstructure_fusion_to_quotes(base, ctl(gex("-5"), liq("0.0075"), D(-9), **{flag: True}))
    assert out["bids"] == base["bids"] and out["asks"] == base["asks"]
    assert out["fusion"]["applied"] is False and out["fusion"]["risk_reduction_override"] is True


def test_calm_regime_is_a_no_op_and_unknown_grid_fails_closed():
    base = mm_ladder(0)
    calm = mm.apply_microstructure_fusion_to_quotes(base, ctl())
    assert calm["bids"] == base["bids"] and calm["asks"] == base["asks"] and calm["fusion"]["applied"] is False
    inferred = mm.apply_microstructure_fusion_to_quotes(base, NEG_GEX_DOWN_MAGNET)              # tick from level spacing
    assert inferred["bids"] == mm.apply_microstructure_fusion_to_quotes(base, NEG_GEX_DOWN_MAGNET, tick_size=TICK)["bids"]
    one_level = mm_ladder(2, levels=1)
    out = mm.apply_microstructure_fusion_to_quotes(one_level, NEG_GEX_DOWN_MAGNET)
    assert out["bids"] == [] and out["asks"] == one_level["asks"] and out["fusion"]["pulled_bids"] == 1
    flat = mm.apply_microstructure_fusion_to_quotes(mm_ladder(0, levels=1), NEG_GEX_DOWN_MAGNET)
    assert flat["bids"] == [] == flat["asks"] and flat["pull_reason"] == "FUSION_UNKNOWN_TICK_GRID"
    assert mm.apply_microstructure_fusion_to_quotes(mm_ladder(0, levels=1), NEG_GEX_DOWN_MAGNET, tick_size=TICK)["bids"]


def test_corrupt_controls_are_defensive_and_isolation_violations_raise():
    base = mm_ladder(2)
    for junk in (None, "x", {}, 4):
        out = mm.apply_microstructure_fusion_to_quotes(base, junk)
        assert out["bids"] == [] and out["asks"] == base["asks"] and out["fusion"]["controls_valid"] is False
    with pytest.raises(mm.ThreePlaneIsolationError):
        mm.apply_microstructure_fusion_to_quotes(dict(base, customer_orders=[1]), ctl())
    with pytest.raises(fx.ThreePlaneIsolationError):
        mm.apply_microstructure_fusion_to_quotes(base, dict(ctl().to_row(), customer_funds=1))
    for broken in ("ladder", {"bids": "x", "asks": []}, {"bids": [{"qty": 1}], "asks": []},
                   {"bids": [{"price": "abc"}], "asks": []}):
        with pytest.raises(ValueError):
            mm.apply_microstructure_fusion_to_quotes(broken, ctl())
    pulled = mm.apply_microstructure_fusion_to_quotes({**mm_ladder(0, defcon=mm.DEFCON_1_EMERGENCY)}, ctl(vetoed=["BTC"]))
    assert pulled["pull_reason"] == "DEFCON_EMERGENCY"                                   # an existing pull reason is kept
    once = mm.apply_microstructure_fusion_to_quotes(mm_ladder(0), NEG_GEX_DOWN_MAGNET, tick_size=TICK)
    with pytest.raises(ValueError, match="already applied"):                             # no compounding widening
        mm.apply_microstructure_fusion_to_quotes(once, NEG_GEX_DOWN_MAGNET, tick_size=TICK)


def test_mm_hook_property_never_crosses_and_only_moves_risk_outward():
    rng = random.Random(28)
    for _ in range(120):
        position = rng.choice([-9, -2, 0, 2, 9])
        base = mm_ladder(position, levels=rng.choice([1, 2, 3]), quote_size_qty=D(rng.choice(["0.5", "1", "2"])))
        ctrl = ctl(gex(rng.choice(["-5", "5"])), liq(rng.choice([None, "0", "0.004", "0.014"]), rng.choice([None, "0.006"])),
                   rng.choice([None, D(-9)]), rng.choice([(), ("BTC",)]))
        out = mm.apply_microstructure_fusion_to_quotes(base, ctrl, tick_size=TICK)
        assert out["bids"] == [] or out["asks"] == [] or out["bids"][0]["price"] < out["asks"][0]["price"]
        assert all(r["price"] > 0 and r["price"] % TICK == 0 for r in out["bids"] + out["asks"])
        assert all(a["price"] > b["price"] for a, b in zip(out["bids"][1:], out["bids"][2:])) or len(out["bids"]) < 3
        for old, new in ((base["bids"], out["bids"]), (base["asks"], out["asks"])):
            assert len(new) <= len(old)
        assert "fusion" in out and "fusion" not in base


# ---------------------------------------------------------------------------
# sor_planner hook
# ---------------------------------------------------------------------------

SOR_NOW = 1_000


def venue_book(venue="hyperliquid", **overrides):
    fields = dict(venue=venue, symbol="BTC", bids=((D("99"), D(100)),), asks=((D("101"), D(100)),), ts_ms=SOR_NOW,
                  taker_fee_bp=D(0), maker_fee_bp=D(0), lot_size=D("0.1"), tick_size=D("0.1"), min_notional_usd=D(0))
    return sor.VenueQuoteBook(**(fields | overrides))


def parent(**overrides):
    return sor.ParentOrder("o1", "BTC", "buy", D(10), max_venue_share_pct=D(100), max_slippage_bp=D(500), **overrides)


def plan(order, ctrl, **options):
    return sor.plan_with_microstructure_fusion(order, [venue_book()], ctrl, SOR_NOW, **options)


def test_calm_regime_leaves_the_algo_schedule_exactly_unchanged():
    result = plan(parent(), ctl())
    assert result.schedule == sor.plan_algo_schedule(parent(), [venue_book()], SOR_NOW, "TWAP")
    assert (result.selected_algo, result.passive, result.immediate_cross) == ("TWAP", False, False)
    assert result.planned_target_qty == D(10) and result.deferred_qty == 0 and result.clip_size_multiplier == D(1)
    assert result.three_plane_isolated is True and result.regime == fx.CALM_POSITIVE_GAMMA
    assert plan(parent(), ctl(), algo="SWEEP_IOC").schedule == sor.plan_algo_schedule(
        parent(), [venue_book()], SOR_NOW, "SWEEP_IOC")


def test_toxic_tca_markout_switches_opening_clips_to_passive_alo_and_smaller_slices():
    result = plan(parent(), ctl(markout=D("-5.01")))
    assert result.regime == fx.TOXIC_FLOW_ADVERSE_SELECTION
    assert (result.selected_algo, result.schedule.algo, result.passive) == ("POST_ONLY_MAKER", "POST_ONLY_MAKER", True)
    assert result.planned_target_qty == D(5) and result.deferred_qty == D(5) and result.clip_size_multiplier == D("0.5")
    assert result.planned_target_qty + result.deferred_qty == result.original_target_qty == D(10)
    assert result.slice_count == 10                                                      # ceil(5 / 0.5)
    assert result.schedule.slices and len(result.schedule.slices) <= 10
    assert sum(s.qty for s in result.schedule.slices) + result.schedule.unfilled_qty == result.planned_target_qty
    assert all(route.limit_px <= D("99") for s in result.schedule.slices for route in s.routes)     # resting at the bid
    assert "FUSION_PASSIVE_ALO" in result.reasons and "FUSION_CLIP_REDUCED" in result.reasons
    assert plan(parent(), ctl(markout=D(-5))).selected_algo == "TWAP"                    # -5 bp exactly is not toxic


def test_negative_gamma_switches_to_passive_with_a_proportional_slice_count():
    result = plan(parent(), ctl(gex("-5")))
    assert (result.selected_algo, result.passive) == ("POST_ONLY_MAKER", True)
    assert result.planned_target_qty == D("7.5") and result.deferred_qty == D("2.5") and result.slice_count == 7
    explicit = plan(parent(), ctl(gex("-5")), slice_count=4)
    assert explicit.slice_count == 4
    vwap = plan(parent(), ctl(gex("-5")), algo="VWAP", volume_profile_weights=(D(1), D(2), D(3)))
    assert vwap.selected_algo == "POST_ONLY_MAKER" and vwap.planned_target_qty == D("7.5")


def test_clip_alone_keeps_the_requested_algo_and_shrinks_the_quantity():
    ctrl = custom_controls("0.4", alo=False)
    result = plan(parent(), ctrl, algo="IS_MIN")
    assert (result.selected_algo, result.passive, result.planned_target_qty) == ("IS_MIN", False, D(4))
    assert result.slice_count == 13 and result.deferred_qty == D(6)                      # ceil(5 / 0.4)
    vwap = plan(parent(), ctrl, algo="VWAP", volume_profile_weights=(D(1), D(1)))
    assert vwap.selected_algo == "VWAP" and vwap.slice_count is None and vwap.planned_target_qty == D(4)
    sweep = plan(parent(), ctrl, algo="SWEEP_IOC")
    assert sweep.selected_algo == "SWEEP_IOC" and sweep.slice_count is None


@pytest.mark.parametrize("ctrl", [
    ctl(), ctl(gex("-5")), ctl(l=liq("0.004")), ctl(markout=D(-9)), ctl(vetoed=["BTC"]), ctl(g=None),
    custom_controls(0), custom_controls("0.1"), None, "garbage", {"ETH": ctl()},
])
def test_reduce_only_orders_cross_immediately_in_full_whatever_the_controls(ctrl):
    result = plan(parent(reduce_only=True), ctrl)
    baseline = sor.plan_algo_schedule(parent(reduce_only=True), [venue_book()], SOR_NOW, "SWEEP_IOC")
    assert result.schedule == baseline and result.immediate_cross is True and result.passive is False
    assert (result.selected_algo, result.planned_target_qty, result.deferred_qty) == ("SWEEP_IOC", D(10), 0)
    assert result.clip_size_multiplier == D(1) and result.schedule.unfilled_qty == 0 and len(result.schedule.slices) == 1
    assert result.reasons == ("REDUCE_ONLY_CROSS_IMMEDIATELY",)


def test_reduce_only_sells_and_emergency_sweeps_pass_through():
    sell = sor.ParentOrder("s", "BTC", "sell", D(4), reduce_only=True, max_slippage_bp=D(1))
    degraded = venue_book(health="degraded", asks=((D("101"), D(100)),))
    blocked = sor.plan_with_microstructure_fusion(sell, [degraded], ctl(markout=D(-9)), SOR_NOW)
    emergency = sor.plan_with_microstructure_fusion(sell, [degraded], ctl(markout=D(-9)), SOR_NOW, allow_emergency_sweep=True)
    assert blocked.schedule == sor.plan_algo_schedule(sell, [degraded], SOR_NOW, "SWEEP_IOC")
    assert emergency.schedule == sor.plan_algo_schedule(sell, [degraded], SOR_NOW, "SWEEP_IOC", allow_emergency_sweep=True)
    assert emergency.schedule.unfilled_qty == 0


def test_o4_and_stale_telemetry_block_fresh_opens_entirely():
    for ctrl in (ctl(vetoed=["BTC"]), ctl(g=None), None):
        result = plan(parent(), ctrl)
        assert result.schedule.slices == () and result.schedule.unfilled_qty == D(10)
        assert (result.planned_target_qty, result.deferred_qty) == (0, D(10))
        assert result.schedule.rejections[0].reason == "fusion_block_fresh_opens" and "FUSION_BLOCK_FRESH_OPENS" in result.reasons


def test_override_controls_plan_opening_orders_exactly_as_the_plain_planner():
    for flag in ("reduce_only", "halt", "flatten"):
        result = plan(parent(), ctl(gex("-5"), liq("0.004"), D(-9), **{flag: True}), slice_count=3)
        assert result.schedule == sor.plan_algo_schedule(parent(), [venue_book()], SOR_NOW, "TWAP", slice_count=3)
        assert (result.passive, result.immediate_cross, result.deferred_qty) == (False, False, 0)


def test_sor_hook_accepts_row_mappings_symbol_maps_and_market_mismatch():
    toxic = ctl(markout=D(-9))
    assert plan(parent(), toxic.to_row()).selected_algo == "POST_ONLY_MAKER"
    assert plan(parent(), {"BTC": toxic}).selected_algo == "POST_ONLY_MAKER"
    assert plan(parent(), {"ETH": toxic}).schedule.slices == ()                         # no controls for BTC: defensive
    assert plan(parent(), replace(toxic, symbol="*")).selected_algo == "POST_ONLY_MAKER"
    tampered = dict(toxic.to_row(), clip_size_multiplier="1")
    assert plan(parent(), tampered).schedule.slices == ()


def test_sor_hook_validates_inputs_and_isolation():
    with pytest.raises(fx.ThreePlaneIsolationError):
        plan(parent(), {"BTC": ctl(), "customer_orders": 1})
    with pytest.raises(fx.ThreePlaneIsolationError):
        plan(parent(), dict(ctl().to_row(), client_funds=1))
    with pytest.raises(ValueError):
        plan(parent(), ctl(), algo="MAGIC")
    with pytest.raises(ValueError):
        sor.plan_with_microstructure_fusion(parent(), [venue_book()], ctl(), -1)
    with pytest.raises(ValueError):
        plan(sor.ParentOrder("o1", "BTC", "buy", D("NaN")), ctl())
    with pytest.raises(ValueError):
        plan(parent(), ctl(), allow_emergency_sweep="yes")


def test_sor_quantities_are_exact_decimals_with_no_float_drift():
    order = sor.ParentOrder("o1", "BTC", "buy", D("3.3333"), max_venue_share_pct=D(100), max_slippage_bp=D(500))
    result = sor.plan_with_microstructure_fusion(order, [venue_book()], custom_controls("0.333333"), SOR_NOW)
    assert result.planned_target_qty == D("3.3333") * D("0.333333")
    assert result.planned_target_qty + result.deferred_qty == D("3.3333")
    assert result.slice_count == 16                                                       # ceil(5 / 0.333333)


# ---------------------------------------------------------------------------
# Unified execution directives: order types, POV caps, TCA shortfall,
# internal crossing netting, venue routing scores (HL cancel-priority & HIP-3),
# viewer URL redaction, and prove_exec_fusion_causality
# ---------------------------------------------------------------------------


def test_unified_directive_all_five_order_types_and_participation_caps():
    calm = ctl(base_spread_bps=D("4"))
    assert calm.optimal_order_type == fx.ORDER_TYPE_ADAPTIVE_TWAP
    assert calm.participation_cap_pct == D("10")
    assert calm.optimal_spread_bps == D("4")

    neg = ctl(gex("-5"), base_spread_bps=D("4"))
    assert neg.optimal_order_type == fx.ORDER_TYPE_ALO_POST_ONLY
    assert neg.participation_cap_pct == D("6")
    assert neg.optimal_spread_bps == D("6")                                               # 4 * 1.5

    magnet = ctl(l=liq("0.0075"))
    assert magnet.optimal_order_type == fx.ORDER_TYPE_ALO_POST_ONLY
    assert magnet.participation_cap_pct == D("4")

    toxic = ctl(markout=D("-8"))
    assert toxic.optimal_order_type == fx.ORDER_TYPE_ALO_POST_ONLY
    assert toxic.participation_cap_pct == D("2.5")

    cross = ctl(internal_cross_available_qty=D("5"), order_qty=D("10"))
    assert cross.optimal_order_type == fx.ORDER_TYPE_CROSS_INTERNAL
    assert cross.internal_cross_ratio == D("0.5")

    o4 = ctl(vetoed=["BTC"], internal_cross_available_qty=D("10"), order_qty=D("10"))
    assert o4.optimal_order_type == fx.ORDER_TYPE_DEFER_TOXIC
    assert o4.participation_cap_pct == D("0")
    assert o4.internal_cross_ratio == D("0")                                              # untrusted mark never crosses

    stale = ctl(g=None)
    assert stale.optimal_order_type == fx.ORDER_TYPE_DEFER_TOXIC
    assert stale.participation_cap_pct == D("0")

    for flag in ("reduce_only", "halt", "flatten"):
        red = ctl(vetoed=["BTC"], **{flag: True})
        assert red.optimal_order_type == fx.ORDER_TYPE_IOC_REDUCE_ONLY
        assert red.participation_cap_pct == D("100")

    seen = {
        calm.optimal_order_type, neg.optimal_order_type, cross.optimal_order_type,
        o4.optimal_order_type, ctl(vetoed=["BTC"], reduce_only=True).optimal_order_type,
    }
    assert seen == set(fx.ORDER_TYPES)
    assert fx.build_execution_directive is fx.compute_microstructure_regime


def test_o2_cascade_heat_and_tca_shortfall_forecast_and_internal_netting():
    # O2 cascade heat triggers magnet regime even without explicit dense-cluster distance.
    hot = ctl(l=liq(cascade_heat_score=D("82.5"), cascade_direction="DOWN"))
    assert hot.regime == fx.LIQ_MAGNET_PROXIMITY
    assert hot.magnet_direction == "DOWN" and hot.inventory_skew_bps == D("-5")
    assert hot.optimal_order_type == fx.ORDER_TYPE_ALO_POST_ONLY
    assert hot.participation_cap_pct == D("4")
    assert "O2_CASCADE_HEAT_ELEVATED" in hot.reasons

    # Exact-Decimal TCA implementation-shortfall forecast.
    fc_plain = fx.forecast_tca_implementation_shortfall_bp(
        D("250000"), adv_usd=D("10000000"), daily_vol_bp=D("300"),
        half_spread_bp=D("2"), tca_markout_bp=D("-8"), hl_cancel_priority=False,
    )
    fc_hl = fx.forecast_tca_implementation_shortfall_bp(
        D("250000"), adv_usd=D("10000000"), daily_vol_bp=D("300"),
        half_spread_bp=D("2"), tca_markout_bp=D("-8"), hl_cancel_priority=True,
    )
    fc_cross = fx.forecast_tca_implementation_shortfall_bp(
        D("250000"), adv_usd=D("10000000"), daily_vol_bp=D("300"),
        half_spread_bp=D("2"), tca_markout_bp=D("-8"), internal_cross_ratio=D("0.5"),
    )
    assert fc_plain[fx.ORDER_TYPE_CROSS_INTERNAL] == D("0")
    assert fc_hl[fx.ORDER_TYPE_ALO_POST_ONLY] < fc_plain[fx.ORDER_TYPE_ALO_POST_ONLY]     # cancel priority cuts adverse drag
    assert fc_cross[fx.ORDER_TYPE_ADAPTIVE_TWAP] < fc_plain[fx.ORDER_TYPE_ADAPTIVE_TWAP]  # internal cross cuts external IS

    # High TCA shortfall forecast triggers passive ALO and tightens POV cap.
    high_is = ctl(tca_shortfall_bp=D("22"))
    assert high_is.regime == fx.TOXIC_FLOW_ADVERSE_SELECTION
    assert high_is.optimal_order_type == fx.ORDER_TYPE_ALO_POST_ONLY
    assert high_is.participation_cap_pct == D("2.5")
    assert high_is.tca_shortfall_forecast_bp == D("22")
    assert "TCA_SHORTFALL_ELEVATED" in high_is.reasons

    # Cross-book internal netting helper conserves exact quantities.
    net = fx.compute_internal_cross_netting(D("7.5"), D("2.5"))
    assert net["crossed_qty"] == D("2.5") and net["net_external_side"] == "buy"
    assert net["net_external_qty"] == D("5") and net["internal_cross_ratio"] == D("0.5")
    assert net["order_type"] == fx.ORDER_TYPE_CROSS_INTERNAL
    blocked_net = fx.compute_internal_cross_netting(D("7.5"), D("2.5"), internal_cross_priority=False)
    assert blocked_net["crossed_qty"] == D("0") and blocked_net["order_type"] == fx.ORDER_TYPE_ADAPTIVE_TWAP


def test_venue_routing_score_hl_cancel_priority_and_hip3_growth_mode():
    hl_alo = fx.VenueExecutionProfile(
        "hyperliquid", fx.HL_PERP_TAKER_BP, fx.HL_PERP_MAKER_BP,
        quoted_half_spread_bp=D("1"), depth_usd=D("500000"), latency_ms=40,
        hl_cancel_priority=True, ts_ms=NOW,
    )
    cex_no_cp = fx.VenueExecutionProfile(
        "binance", fx.HL_PERP_TAKER_BP, fx.HL_PERP_MAKER_BP,
        quoted_half_spread_bp=D("1"), depth_usd=D("500000"), latency_ms=40,
        hl_cancel_priority=False, ts_ms=NOW,
    )
    toxic = ctl(markout=D("-9"))
    scored = fx.score_venue_routing([cex_no_cp, hl_alo], toxic, now_ms=NOW, order_notional_usd=D("100000"))
    assert scored[0]["venue"] == "hyperliquid" and scored[0]["score"] > scored[1]["score"]
    assert "HL_CANCEL_PRIORITY_ALO_PROTECTED" in scored[0]["reasons"]
    assert "NO_CANCEL_PRIORITY_SNIPE_RISK" in scored[1]["reasons"]

    # HIP-3 growth mode ON (0.9/0.3 bp) strongly beats HIP-3 growth mode OFF (9.0/3.0 bp, 10x jump).
    hip3_growth = fx.VenueExecutionProfile(
        "hl_xyz_growth", fx.HIP3_GROWTH_TAKER_BP, fx.HIP3_GROWTH_MAKER_BP,
        hl_cancel_priority=True, is_hip3=True, hip3_growth_mode=True, ts_ms=NOW,
    )
    hip3_std = fx.VenueExecutionProfile(
        "hl_xyz_standard", fx.HIP3_STANDARD_TAKER_BP, fx.HIP3_STANDARD_MAKER_BP,
        hl_cancel_priority=True, is_hip3=True, hip3_growth_mode=False, ts_ms=NOW,
    )
    hip3_scored = fx.score_venue_routing([hip3_std, hip3_growth], ctl(), now_ms=NOW)
    assert hip3_scored[0]["venue"] == "hl_xyz_growth"
    assert hip3_scored[0]["score"] - hip3_scored[1]["score"] >= D("30")
    assert "HIP3_GROWTH_MODE_ACTIVE" in hip3_scored[0]["reasons"]
    assert "HIP3_GROWTH_MODE_OFF_10X_FEE" in hip3_scored[1]["reasons"]

    # Unhealthy/stale venues fail closed for opens, NEVER block reduce_only.
    degraded = fx.VenueExecutionProfile(
        "degraded_hl", fx.HL_PERP_TAKER_BP, fx.HL_PERP_MAKER_BP, health="degraded", ts_ms=NOW - 120_000,
    )
    open_scores = fx.score_venue_routing([degraded], ctl(), now_ms=NOW, reduce_only=False)
    assert open_scores[0]["eligible"] is False and open_scores[0]["score"] == D("0")
    red_scores = fx.score_venue_routing([degraded], ctl(vetoed=["BTC"]), now_ms=NOW, reduce_only=True)
    assert red_scores[0]["eligible"] is True and "REDUCE_ONLY_ALLOWS_DEGRADED" in red_scores[0]["reasons"]

    # Integrated directive embeds venue routing scores and round-trips cleanly.
    directive = ctl(markout=D("-9"), venue_profiles=[cex_no_cp, hl_alo], order_notional_usd=D("100000"))
    assert directive.venue_routing_score == scored[0]["score"]
    assert directive.venue_routing_scores[0][0] == "hyperliquid"
    row = json.loads(json.dumps(directive.to_row()))
    assert fx.FusionControls.from_mapping(row) == directive


@pytest.mark.parametrize("bad_kwargs", [
    {"tca_shortfall_bp": D("NaN")},
    {"tca_shortfall_bp": D("Infinity")},
    {"tca_shortfall_bp": True},
    {"tca_shortfall_bp": 12.5},
    {"cascade_heat_score": D("NaN")},
    {"cascade_heat_score": True},
    {"cascade_heat_score": D("101")},
    {"internal_cross_available_qty": D("5")},                                             # missing order_qty
    {"internal_cross_available_qty": D("-1"), "order_qty": D("5")},
    {"internal_cross_available_qty": True, "order_qty": D("5")},
    {"base_spread_bps": D("NaN")},
    {"base_spread_bps": True},
    {"venue_profiles": "not-a-sequence"},
    {"venue_profiles": [{"venue": "hl", "taker_fee_bp": True, "maker_fee_bp": D("1")}]},
])
def test_new_microstructure_inputs_fail_closed_on_bad_values(bad_kwargs):
    c = ctl(**bad_kwargs)
    assert_defensive(c)
    assert c.optimal_order_type == fx.ORDER_TYPE_DEFER_TOXIC
    assert c.participation_cap_pct == D("0")


def test_viewer_safe_snapshot_redacts_urls_wallets_and_proves_exec_fusion_causality():
    url = "https://private.internal.example/rpc?key=abc"
    ws_url = "wss://stream.internal.example/ws"
    frames = [
        market_frame(
            symbol="BTC", net="-5", base_spread_bps=D("4"), tca_shortfall_bp=D("18"),
            internal_cross_available_qty=D("2"), order_qty=D("10"),
        ),
        market_frame(
            symbol="ETH", net="20", internal_cross_available_qty=D("6"), order_qty=D("10"),
        ),
        market_frame(symbol="SOL", vetoed=["SOL"], reduce_only=True),
    ]
    snap = fx.build_institutional_exec_fusion_snapshot(
        frames, now_ms=NOW, metadata={"rpc": url, "ws": ws_url, "wallet": ADDRESS},
    )
    text = json.dumps(snap)
    assert url not in text and ws_url not in text and ADDRESS not in text
    assert "<redacted-url>" in text and "<masked-address>" in text
    assert snap["summary"]["order_type_counts"][fx.ORDER_TYPE_ALO_POST_ONLY] == 1
    assert snap["summary"]["order_type_counts"][fx.ORDER_TYPE_CROSS_INTERNAL] == 1
    assert snap["summary"]["order_type_counts"][fx.ORDER_TYPE_IOC_REDUCE_ONLY] == 1
    assert fx.verify_institutional_exec_fusion_snapshot(snap) is True

    # Tampered raw URL or forbidden key fails verification immediately.
    raw_url_tamper = dict(snap, metadata={"rpc": url})
    assert fx.verify_institutional_exec_fusion_snapshot(raw_url_tamper) is False
    secret_tamper = dict(snap, api_secret="leaked")
    assert fx.verify_institutional_exec_fusion_snapshot(secret_tamper) is False

    # prove_exec_fusion_causality passes prefix_sha256 proof with extended directive fields.
    causal_frames = [
        market_frame(
            net=str(i - 3), long=None if i % 2 else "0.006", markout=D(i - 6),
            tca_shortfall_bp=D(i * 3), internal_cross_available_qty=D(i), order_qty=D(10),
            base_spread_bps=D("3"), cascade_heat_score=D(50 + i * 5), now=NOW + 1000 * i,
        ) | {"now_ms": NOW + 1000 * i}
        for i in range(8)
    ]
    proof = fx.prove_exec_fusion_causality(causal_frames, seed=42)
    assert proof["passed"] is True
    assert set(proof["prefix_sha256"]) == set(range(1, len(causal_frames)))


def test_portfolio_router_attaches_order_directives_and_preserves_reduction_immunity():
    intents = [
        intent("a", qty="5"),
        intent("b", "cross_venue_arb", "sell", "2"),
        intent("r", "hedge_fund_core", "sell", "3", symbol="ETH", reduce_only=True),
    ]
    result = fused(intents, {"BTC": ctl(gex("-5"))})
    assert result.internal_crossed_notional_usd == D("200")
    by_sym = {d.symbol: d for d in result.order_directives}
    assert by_sym["BTC"].optimal_order_type == fx.ORDER_TYPE_ALO_POST_ONLY
    assert by_sym["BTC"].urgency == "PASSIVE_DEFENSIVE"
    assert by_sym["BTC"].participation_cap_pct == D("6")
    assert by_sym["ETH"].reduce_only is True
    assert by_sym["ETH"].optimal_order_type == fx.ORDER_TYPE_IOC_REDUCE_ONLY
    assert by_sym["ETH"].urgency == "IMMEDIATE"
    assert by_sym["ETH"].participation_cap_pct == D("100")


def test_mm_hook_hl_cancel_priority_and_hip3_growth_mode_fee_floor():
    base = mm_ladder(0)
    toxic = ctl(markout=D("-9"))                                                          # spread_multiplier = 2.0
    no_cp = mm.apply_microstructure_fusion_to_quotes(base, toxic, tick_size=TICK, hl_cancel_priority=False)
    with_cp = mm.apply_microstructure_fusion_to_quotes(base, toxic, tick_size=TICK, hl_cancel_priority=True)
    # Cancel-priority moderates hazard widening (1.85 vs 2.0) while remaining strictly wider than base.
    assert with_cp["fusion"]["effective_spread_multiplier"] == D("1.85")
    assert with_cp["fusion"]["hl_cancel_priority"] is True
    assert with_cp["fusion"]["optimal_order_type"] == fx.ORDER_TYPE_ALO_POST_ONLY
    assert base["bids"][0]["price"] > with_cp["bids"][0]["price"] >= no_cp["bids"][0]["price"]
    assert base["asks"][0]["price"] < with_cp["asks"][0]["price"] <= no_cp["asks"][0]["price"]

    # Cancel-priority NEVER bypasses O4 block_fresh_opens.
    o4_cp = mm.apply_microstructure_fusion_to_quotes(base, ctl(vetoed=["BTC"]), tick_size=TICK, hl_cancel_priority=True)
    assert o4_cp["bids"] == [] and o4_cp["asks"] == []

    # HIP-3 growth mode OFF adds 2.7 bp fee cushion to risk-increasing side, NEVER touches reducing side.
    long_book = mm_ladder(2)
    hip3_off = mm.apply_microstructure_fusion_to_quotes(long_book, ctl(), tick_size=TICK, hip3_growth_mode=False)
    assert hip3_off["fusion"]["applied"] is True and hip3_off["fusion"]["hip3_growth_mode"] is False
    assert hip3_off["bids"][0]["price"] < long_book["bids"][0]["price"]                   # risk-increasing bids widen
    assert hip3_off["asks"] == long_book["asks"]                                          # reducing asks untouched

    # Non-bool flags fail closed.
    with pytest.raises(ValueError):
        mm.apply_microstructure_fusion_to_quotes(base, ctl(), hl_cancel_priority=1)
    with pytest.raises(ValueError):
        mm.apply_microstructure_fusion_to_quotes(base, ctl(), hip3_growth_mode="yes")


def test_sor_hook_internal_cross_o2_cascade_direction_tca_shortfall_and_venue_scoring():
    # 1. Partial and full internal-cross netting conserve exact quantity.
    partial = plan(parent(), ctl(gex("-5")), internal_cross_qty=D("4"))
    assert partial.internal_crossed_qty == D("4")
    assert partial.planned_target_qty == D("4.5")                                         # (10 - 4) * 0.75
    assert partial.deferred_qty == D("1.5")
    assert partial.internal_crossed_qty + partial.planned_target_qty + partial.deferred_qty == D("10")
    assert partial.optimal_order_type == fx.ORDER_TYPE_CROSS_INTERNAL
    assert "FUSION_INTERNAL_CROSS_NETTED" in partial.reasons

    full = plan(parent(), ctl(), internal_cross_qty=D("12"))
    assert full.internal_crossed_qty == D("10") and full.planned_target_qty == D("0") and full.deferred_qty == D("0")
    assert full.optimal_order_type == fx.ORDER_TYPE_CROSS_INTERNAL and full.schedule.unfilled_qty == D("0")

    # 2. O2 cascade direction victim side (buying into downward long-liq cascade) tightens POV cap.
    adv_book = venue_book(adv_usd=D("10000000"))
    down_mag = ctl(l=liq("0.005"))                                                        # direction=DOWN, pov=4%
    buy_victim = sor.plan_with_microstructure_fusion(
        replace(parent(), side="buy", target_qty=D("50"), horizon_s=3600, max_pov_pct=D("10")),
        [adv_book], down_mag, SOR_NOW,
    )
    sell_with = sor.plan_with_microstructure_fusion(
        replace(parent(), side="sell", target_qty=D("50"), horizon_s=3600, max_pov_pct=D("10")),
        [adv_book], down_mag, SOR_NOW,
    )
    assert buy_victim.cascade_victim_side is True and sell_with.cascade_victim_side is False
    assert buy_victim.participation_cap_pct == D("2") and sell_with.participation_cap_pct == D("4")
    assert "O2_CASCADE_VICTIM_SIDE_DEFENSIVE" in buy_victim.reasons

    # 3. TCA shortfall exceeding slippage budget switches SWEEP_IOC to passive POST_ONLY_MAKER.
    high_is = plan(replace(parent(), max_slippage_bp=D("10")), ctl(), algo="SWEEP_IOC", tca_shortfall_bp=D("25"))
    assert high_is.selected_algo == "POST_ONLY_MAKER" and high_is.optimal_order_type == fx.ORDER_TYPE_ALO_POST_ONLY
    assert "TCA_SHORTFALL_EXCEEDS_SLIPPAGE_BUDGET" in high_is.reasons

    # Reduce-only STILL crosses immediately even under high TCA shortfall & O2 cascade & degraded venue!
    degraded_profile = fx.VenueExecutionProfile(
        "hyperliquid", fx.HL_PERP_TAKER_BP, fx.HL_PERP_MAKER_BP, health="degraded", ts_ms=SOR_NOW,
    )
    red = sor.plan_with_microstructure_fusion(
        replace(parent(), reduce_only=True, max_slippage_bp=D("500")), [venue_book()], down_mag, SOR_NOW,
        tca_shortfall_bp=D("90"), venue_profiles=[degraded_profile],
    )
    assert red.selected_algo == "SWEEP_IOC" and red.optimal_order_type == fx.ORDER_TYPE_IOC_REDUCE_ONLY
    assert red.participation_cap_pct == D("100") and red.schedule.unfilled_qty == D("0")

    # Opening order excludes degraded venue via venue_profiles while scoring HL cancel-priority highest.
    hl_book = venue_book("hyperliquid")
    bad_book = venue_book("bad_cex")
    profiles = [
        fx.VenueExecutionProfile("hyperliquid", fx.HL_PERP_TAKER_BP, fx.HL_PERP_MAKER_BP,
                                 hl_cancel_priority=True, ts_ms=SOR_NOW),
        fx.VenueExecutionProfile("bad_cex", D("5"), D("2"), health="degraded", ts_ms=SOR_NOW),
    ]
    routed = sor.plan_with_microstructure_fusion(
        replace(parent(), max_venue_share_pct=D("100")), [hl_book, bad_book], ctl(markout=D("-9")), SOR_NOW,
        venue_profiles=profiles,
    )
    assert routed.venue_routing_scores[0][0] == "hyperliquid"
    assert routed.venue_routing_scores[1] == ("bad_cex", D("0"))
    assert all(r.venue == "hyperliquid" for s in routed.schedule.slices for r in s.routes)
