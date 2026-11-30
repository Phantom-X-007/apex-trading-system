"""Wave 33-C: opt-in `apply_wave33_infra_overlay` on 13 legacy alpha / micro / options / throne modules.

Pure Lane A, offline fixtures only. Covers, for every upgraded module:
  * the safety contract: `PAPER_SHADOW_ONLY`, `live_order_capable` False, zero `apex.live` import, no new `apex`
    import (so the live-reachability graph and the per-file AST purity tests stay green);
  * `reduce_only` / `HALT` / `FLATTEN` immunity (never gated, even with every telemetry block poisoned);
  * fail-closed telemetry: stale, future-dated, bool / float / missing timestamps, NaN / Inf / bool numbers;
  * O4 self-defence, Drift hard-block and Kamino 0 bp vetoes;
  * backwards compatibility (no context -> no veto, inputs never mutated, existing API untouched);
  * the module-specific upgrades with exact `Decimal` arithmetic (float only where a module's AST purity test
    forbids `decimal`: hawkes, microprice).
"""
from __future__ import annotations

import ast
import dataclasses
import importlib
import inspect
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex.alpha.base import Alpha
from apex.features import indicators as ind
from apex.throne.base_strategy import BaseStrategy
from apex.throne.types import Direction, Signal

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_795_996_800_000  # 2026-11-30T00:00:00Z, the fixed offline clock of every test
D = Decimal

MODULES = {
    "asia_breakout": "apex.alpha.asia_breakout",
    "fast_hull": "apex.alpha.fast_hull",
    "frama_regime": "apex.alpha.frama_regime",
    "trend_vt": "apex.alpha.trend_vt",
    "smc": "apex.alpha.smc",
    "basis": "apex.alpha.basis_term_structure_alpha",
    "breadth": "apex.alpha.intraday_breadth_engine",
    "cascade": "apex.alpha.liquidation_cascade_rebound",
    "hawkes": "apex.micro.hawkes_contagion_engine",
    "maker": "apex.micro.maker_rebate_queue_engine",
    "microprice": "apex.micro.orderbook_microprice_alpha",
    "volsurf": "apex.options.vol_surface_tail_hedge",
    "throne": "apex.throne.base_strategy",
}
VECTOR = ("asia_breakout", "fast_hull", "frama_regime", "trend_vt", "smc")
ENGINES = ("basis", "breadth", "cascade", "hawkes", "maker", "microprice", "volsurf", "throne")
LIVE_REACHABLE = ("asia_breakout", "fast_hull", "frama_regime", "trend_vt", "smc", "throne")


def mod(key):
    return importlib.import_module(MODULES[key])


# ------------------------------------------------------------------------------------------------ fixtures
def fresh(**kw):
    return {"ts_ms": NOW - 1_000, **kw}


def ctx(**kw):
    return {"now_ms": NOW, "symbol": "BTC", **kw}


def _fill(cls, **over):
    """Instantiate a signal dataclass with neutral values for every field not given."""
    kwargs = {}
    for f in dataclasses.fields(cls):
        if f.name in over:
            kwargs[f.name] = over[f.name]
            continue
        if f.default is not dataclasses.MISSING or f.default_factory is not dataclasses.MISSING:
            continue
        ann = str(f.type).replace("typing.", "")
        if ann.startswith("Optional"):
            kwargs[f.name] = None
        elif ann.startswith(("Tuple", "tuple")):
            kwargs[f.name] = ()
        elif ann.startswith(("Mapping", "Dict", "dict")):
            kwargs[f.name] = {}
        elif ann == "bool":
            kwargs[f.name] = False
        elif ann == "int":
            kwargs[f.name] = 0
        elif ann == "str":
            kwargs[f.name] = "x"
        else:
            kwargs[f.name] = 0.0
    return cls(**kwargs)


class _Strat(BaseStrategy):
    def generate_signal(self, data):
        return None

    def get_parameter_space(self):
        return {}

    def set_parameters(self, params):
        self._parameters = dict(params)

    def get_state(self):
        return {}


def _throne_signal(**over):
    base = dict(strategy_id="strat_1", direction=Direction.LONG, pair="BTC", entry_price=100.0, stop_loss=90.0,
                take_profit=120.0, confidence=0.8)
    base.update(over)
    return Signal(**base)


def make_signal(key, **over):
    """A risk-adding signal that is allowed by the overlay when no telemetry is supplied."""
    m = mod(key)
    if key == "throne":
        return _throne_signal(**over)
    cls_name, base = {
        "basis": lambda: ("BasisSignal", dict(symbol="BTC", direction=1, target_weight=0.2, gross_yield_ann=0.15, status="OK")),
        "breadth": lambda: ("CombinedIntradaySignal", dict(symbol="BTC", target_weight=0.3)),
        "cascade": lambda: ("CascadeSignal", dict(symbol="BTC", direction=1, target_weight=0.2)),
        "hawkes": lambda: ("ContagionRegimeAlert", dict(
            regime=m.REGIME_ELEVATED, mm_quote_action=m.ACTION_WIDEN, mm_spread_multiplier=1.5,
            post_cascade_fade_ready=False, fade_direction="none")),
        "maker": lambda: ("PostOnlyQuoteDecision", dict(bid_active=True, ask_active=True, optimal_half_spread_bp=4.0)),
        "microprice": lambda: ("MicrostructureState", dict(
            valid=True, is_stale=False, kyles_lambda=0.1, kyles_lambda_tstat=1.0, microprice_edge_bp=10.0)),
        "volsurf": lambda: ("SkewArbSignal", dict(action="SHORT_RR25", is_valid=True)),
    }[key]()
    cls = getattr(m, cls_name)
    return _fill(cls, **{**base, **over})


def decide(key, signal=None, context=None, **kw):
    signal = make_signal(key) if signal is None else signal
    return mod(key).apply_wave33_infra_overlay(signal, ctx() if context is None else context, **kw)


def _frame(n=400):
    rng = np.random.default_rng(7)
    idx = pd.date_range("2026-03-02", periods=n, freq="5min", tz="UTC")
    c = 2000.0 + np.cumsum(rng.normal(0.0, 1.0, n))
    return pd.DataFrame({"open": c, "high": c + 1.5, "low": c - 1.5, "close": c, "volume": 1.0}, index=idx)


LONG_I, SHORT_I = 100, 200


def _sig(df):
    """Hand-built entry frame: a long with a wide stop and a short with a tight one."""
    sig = Alpha.empty(df)
    sig["side"] = sig["side"].astype(int)
    sig.loc[sig.index[LONG_I], ["side", "stop_dist", "tp_dist", "trail_dist"]] = [1, 50.0, 75.0, 50.0]
    sig.loc[sig.index[SHORT_I], ["side", "stop_dist", "tp_dist", "trail_dist"]] = [-1, 1.0, 40.0, 1.0]
    sig["side"] = sig["side"].astype(int)
    sig.loc[sig["side"] != 0, "strength"] = 0.6
    return sig


def run(key, context=None, **kw):
    df = _frame()
    return df, mod(key).apply_wave33_infra_overlay(_sig(df), df, context, **kw)


def at(out, i, col):
    return out[col].iloc[i]


# ================================================================================================ 1. safety contract
@pytest.mark.parametrize("key", sorted(MODULES))
def test_overlay_declares_paper_shadow_only_and_stays_off_the_live_path(key):
    m = mod(key)
    assert m.WAVE33_OVERLAY_EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert m.WAVE33_OVERLAY_LIVE_ORDER_CAPABLE is False
    assert m.WAVE33_OVERLAY_SCHEMA.startswith("apex.wave33c.") and m.WAVE33_OVERLAY_SCHEMA.endswith(".v1")
    assert callable(m.apply_wave33_infra_overlay)
    tree = ast.parse(Path(m.__file__).read_text(encoding="utf-8"))
    roots = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            roots += [a.name for a in n.names]
        elif isinstance(n, ast.ImportFrom) and n.module:
            roots.append(n.module)
    assert not [r for r in roots if r.startswith("apex.live")], "overlay must not touch the live money path"
    assert not [r for r in roots if r.split(".")[0] in {"os", "sys", "socket", "subprocess", "requests", "time"}]
    for node in tree.body:   # a live-reachable module must never grow a mislabeled top-level flag
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) for t in node.targets):
            name = [t.id for t in node.targets if isinstance(t, ast.Name)][0]
            if key in LIVE_REACHABLE:
                assert name.lower() not in {"live_order_capable", "execution_mode"}


@pytest.mark.parametrize("key", sorted(MODULES))
def test_overlay_signature_is_opt_in_with_keyword_only_safety_knobs(key):
    params = inspect.signature(mod(key).apply_wave33_infra_overlay).parameters
    for name, default in (("strict", False), ("max_age_ms", 3_600_000)):
        assert params[name].kind is inspect.Parameter.KEYWORD_ONLY and params[name].default == default
    ctx_name = "ctx" if key in VECTOR else "context"
    assert params[ctx_name].default is None   # calling without telemetry is legal


def test_every_throne_strategy_inherits_the_overlay_method():
    strat = _Strat("s1", "Test", "cluster")
    assert hasattr(BaseStrategy, "apply_wave33_infra_overlay")
    res = strat.apply_wave33_infra_overlay(_throne_signal(), ctx())
    assert res["allowed"] is True and res["schema"] == "apex.wave33c.throne_base_strategy.v1"
    # the helper is opt-in: the abstract surface and the normal signal path are unchanged
    assert strat.generate_signal(None) is None and strat.get_parameter_space() == {}


# ================================================================================================ 2. engines: shared contract
@pytest.mark.parametrize("key", ENGINES)
def test_no_context_is_a_no_op_and_never_mutates_the_input(key):
    signal = make_signal(key)
    before = dataclasses.replace(signal) if dataclasses.is_dataclass(signal) and not isinstance(signal, Signal) else None
    res = mod(key).apply_wave33_infra_overlay(signal)
    assert res["allowed"] is True and res["reasons"] == () and res["risk_reducing"] is False
    assert res["size_multiplier"] == 1
    assert res["execution_mode"] == "PAPER_SHADOW_ONLY" and res["live_order_capable"] is False
    if before is not None:
        assert signal == before


@pytest.mark.parametrize("key", ENGINES)
@pytest.mark.parametrize("exit_ctx", [{"reduce_only": True}, {"action": "HALT"}, {"action": " flatten "}, {"action": "REDUCE_ONLY"}])
def test_reduce_only_halt_flatten_are_never_gated_even_with_poisoned_telemetry(key, exit_ctx):
    poisoned = ctx(
        o4=fresh(symbols=["BTC"]), venue="Drift", flash_lender="kamino", flash_fee_bp=0,
        box_stress=fresh(stress_bp=float("nan"), exercise_style="AMERICAN"),
        btc_regime=fresh(btc_close_usd=True, btc_ma200_usd="abc"), bocpd={"ts_ms": 1}, conformal=None,
        session_drift=fresh(net_drift_bp=float("inf")), vpin=fresh(vpin=7), o2=fresh(active="yes"),
        **exit_ctx,
    )
    res = mod(key).apply_wave33_infra_overlay(make_signal(key), poisoned, strict=True)
    assert res["allowed"] is True and res["risk_reducing"] is True
    assert res["reasons"] == () and res["size_multiplier"] == 1


@pytest.mark.parametrize("key", ENGINES)
@pytest.mark.parametrize("flag", ["true", 1, "yes", None, 1.0])
def test_reduce_only_must_be_a_strict_bool_so_a_sloppy_flag_does_not_bypass_the_gates(key, flag):
    res = decide(key, context=ctx(o4=fresh(symbols=["BTC"]), reduce_only=flag))
    assert res["risk_reducing"] is False and res["allowed"] is False
    assert "W33_O4_APEX_SELF_DEFENCE_NO_HOLD" in res["reasons"]


@pytest.mark.parametrize("key", ENGINES)
def test_o4_self_defence_blocks_only_the_attacked_symbol(key):
    hit = decide(key, context=ctx(o4=fresh(symbols=["eth", " btc "])))
    assert hit["allowed"] is False and hit["size_multiplier"] == 0
    assert "W33_O4_APEX_SELF_DEFENCE_NO_HOLD" in hit["reasons"]
    miss = decide(key, context=ctx(o4=fresh(symbols=["ETH", "SOL"])))
    assert miss["allowed"] is True and miss["reasons"] == ()
    for bad in ("BTC", [1], {"x": "BTC"}, None, [True]):
        res = decide(key, context=ctx(o4=fresh(symbols=bad)))
        assert res["allowed"] is False and "W33_INVALID_O4" in res["reasons"]


@pytest.mark.parametrize("key", ENGINES)
def test_drift_hard_block_and_kamino_zero_bp_refusal(key):
    for venue in ("drift", "Drift_V2", "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"):
        res = decide(key, context=ctx(venue=venue))
        assert res["allowed"] is False and "W33_DRIFT_PROTOCOL_HARD_BLOCKED" in res["reasons"]
    assert "W33_DRIFT_PROTOCOL_HARD_BLOCKED" in decide(key, context=ctx(flash_lender="drift_v2", flash_fee_bp=5))["reasons"]
    for fee in (0, "0", 0.0, D("0.9999"), 0.9999, float("nan"), float("inf"), True, None, "x", 10**400, 1e300):
        res = decide(key, context=ctx(flash_lender="Kamino", flash_fee_bp=fee))
        assert res["allowed"] is False and "W33_KAMINO_ZERO_BP_REFUSED" in res["reasons"], fee
    ok_fees = (1, 1.0, 7) if key in ("hawkes", "microprice") else (1, "1", 1.0, D("1.5"), 7)
    for fee in ok_fees:
        assert decide(key, context=ctx(flash_lender="kamino", flash_fee_bp=fee))["allowed"] is True, fee
    assert decide(key, context=ctx(venue="hyperliquid", flash_lender="marginfi"))["allowed"] is True


@pytest.mark.parametrize("key", ENGINES)
def test_stale_future_and_unstamped_telemetry_fail_closed(key):
    good = decide(key, context=ctx(o4=fresh(symbols=[])))
    assert good["allowed"] is True
    cases = {
        "stale": ctx(o4={"ts_ms": NOW - 3_600_001, "symbols": []}),
        "future": ctx(o4={"ts_ms": NOW + 1, "symbols": []}),
        "bool_ts": ctx(o4={"ts_ms": True, "symbols": []}),
        "float_ts": ctx(o4={"ts_ms": float(NOW - 1), "symbols": []}),
        "str_ts": ctx(o4={"ts_ms": str(NOW - 1), "symbols": []}),
        "negative_ts": ctx(o4={"ts_ms": -5, "symbols": []}),
        "no_ts": ctx(o4={"symbols": []}),
        "not_a_mapping": ctx(o4=["BTC"]),
        "no_clock": {"symbol": "BTC", "o4": fresh(symbols=[])},
        "bool_clock": {"symbol": "BTC", "now_ms": True, "o4": {"ts_ms": 1, "symbols": []}},
    }
    for name, c in cases.items():
        res = decide(key, context=c)
        assert res["allowed"] is False and res["size_multiplier"] == 0, name
        assert "W33_STALE_OR_INVALID_O4" in res["reasons"], name
    # the age limit is the caller's: 1 h by default, tunable, never non-positive or bool
    edge = ctx(o4={"ts_ms": NOW - 3_600_000, "symbols": []})
    assert decide(key, context=edge)["allowed"] is True
    assert decide(key, context=edge, max_age_ms=3_599_999)["allowed"] is False
    for bad in (0, -1, True, 1.5, "1000"):
        with pytest.raises(ValueError):
            decide(key, context=ctx(), max_age_ms=bad)


@pytest.mark.parametrize("key", ENGINES)
def test_strict_mode_demands_the_blocks_and_a_symbol(key):
    assert decide(key, context=ctx())["allowed"] is True   # default: missing telemetry is simply not applied
    res = decide(key, context=ctx(), strict=True)
    assert res["allowed"] is False and "W33_MISSING_O4" in res["reasons"]
    nosym = decide(key, signal=make_signal(key), context={"now_ms": NOW, "o4": fresh(symbols=[])}, strict=True)
    if key in ("hawkes", "maker", "microprice", "volsurf"):   # these signals carry no symbol of their own
        assert "W33_MISSING_SYMBOL" in nosym["reasons"]


@pytest.mark.parametrize("key", ENGINES)
def test_decision_record_shape(key):
    res = decide(key)
    for k in ("schema", "module", "execution_mode", "live_order_capable", "symbol", "risk_reducing", "allowed",
              "size_multiplier", "reasons", "components"):
        assert k in res
    assert res["symbol"] == "BTC" and isinstance(res["reasons"], tuple)
    assert isinstance(res["size_multiplier"], float if key in ("hawkes", "microprice") else Decimal)


# ================================================================================================ 3. strict numeric parsing
@pytest.mark.parametrize("key", [k for k in MODULES if k not in ("hawkes", "microprice")])
def test_decimal_parser_is_strict_and_exact(key):
    val = mod(key)._w33_val
    assert val("1.10") == D("1.10") and val(" 2 ") == D("2") and val(3) == D("3")
    assert val(0.1) == D("0.1")   # via repr, not the binary expansion
    assert val(D("7.25")) == D("7.25") and isinstance(val(1.5), Decimal)
    assert val(10**15) == D(10**15) and val("-1e15") == D("-1e15")   # the magnitude cap is 1e15, inclusive
    for bad in (None, True, False, float("nan"), float("inf"), -float("inf"), "nan", "Infinity", "", "  ", "1e999999999",
                "x" * 65, "1,5", [1], {"a": 1}, b"1", object(), D("NaN"), D("Infinity"), 10**400, 1e300,
                "1e16", D("1E+20"), -10**16):
        assert val(bad) is None, repr(bad)


@pytest.mark.parametrize("key", ["hawkes", "microprice"])
def test_float_modules_use_a_strict_finite_float_parser(key):
    val = mod(key)._w33_val
    assert val(1) == 1.0 and val(0.25) == 0.25 and isinstance(val(2), float)
    for bad in (None, True, float("nan"), float("inf"), "1.0", [1], D("1"), 1e300, 10**400):
        assert val(bad) is None, repr(bad)


@pytest.mark.parametrize("key", [k for k in MODULES if k not in ("hawkes", "microprice")])
def test_timestamp_parser_rejects_bool_float_and_out_of_range(key):
    ts = mod(key)._w33_ts
    assert ts(0) == 0 and ts(NOW) == NOW
    for bad in (True, False, 1.0, "5", None, -1, 253_402_300_800_000, D(5)):
        assert ts(bad) is None, repr(bad)


# ================================================================================================ 4. pandas sleeves
@pytest.mark.parametrize("key", VECTOR)
def test_vector_overlay_returns_a_copy_and_leaves_inputs_untouched(key):
    df = _frame()
    sig = _sig(df)
    before, df_before = sig.copy(), df.copy()
    out = mod(key).apply_wave33_infra_overlay(sig, df)
    assert out is not sig and sig.equals(before) and df.equals(df_before)
    assert {"w33_blocked", "w33_size_mult"} <= set(out.columns)
    info = out.attrs["wave33_overlay"]
    assert info["execution_mode"] == "PAPER_SHADOW_ONLY" and info["live_order_capable"] is False
    assert info["entries"] == 2 and info["blocked_entries"] == 0 and info["risk_reducing"] is False
    non_entry = out.index[(out["side"] == 0)]
    assert (out.loc[non_entry, "w33_size_mult"] == 1.0).all() and not out.loc[non_entry, "w33_blocked"].any()
    # non-entry rows are byte-identical to the input
    cols = list(before.columns)
    assert out.loc[non_entry, cols].equals(before.loc[non_entry, cols])


@pytest.mark.parametrize("key", VECTOR)
def test_vector_frame_validation_is_loud(key):
    df = _frame()
    m = mod(key)
    with pytest.raises(ValueError):
        m.apply_wave33_infra_overlay(_sig(df).drop(columns=["side"]), df)
    with pytest.raises(ValueError):
        m.apply_wave33_infra_overlay(_sig(df), df.iloc[1:])
    with pytest.raises(ValueError):
        m.apply_wave33_infra_overlay(_sig(df), df, max_age_ms=0)


@pytest.mark.parametrize("key", VECTOR)
@pytest.mark.parametrize("exit_ctx", [{"reduce_only": True}, {"action": "FLATTEN"}, {"action": "HALT"}])
def test_vector_exits_return_the_frame_unchanged_even_with_poisoned_telemetry(key, exit_ctx):
    df = _frame()
    sig = _sig(df)
    poisoned = ctx(o4=fresh(symbols=["BTC"]), venue="drift", box_stress=fresh(stress_bp=float("nan")),
                   btc_regime=fresh(btc_close_usd=-1, btc_ma200_usd=0), btc_close="garbage", **exit_ctx)
    out = mod(key).apply_wave33_infra_overlay(sig, df, poisoned, strict=True)
    assert out.equals(sig) and out.attrs["wave33_overlay"]["risk_reducing"] is True
    assert out.attrs["wave33_overlay"]["reasons"] == ()


@pytest.mark.parametrize("key", VECTOR)
def test_vector_safety_vetoes_block_every_entry_and_blank_its_levels(key):
    for c, reason in (
        (ctx(o4=fresh(symbols=["BTC"])), "W33_O4_APEX_SELF_DEFENCE_NO_HOLD"),
        (ctx(venue="Drift"), "W33_DRIFT_PROTOCOL_HARD_BLOCKED"),
        (ctx(flash_lender="kamino", flash_fee_bp=0), "W33_KAMINO_ZERO_BP_REFUSED"),
        (ctx(o4={"ts_ms": NOW - 9_000_000, "symbols": []}), "W33_STALE_OR_INVALID_O4"),
    ):
        _df, out = run(key, c)
        assert reason in out.attrs["wave33_overlay"]["reasons"]
        assert (out["side"] == 0).all() and out["w33_blocked"].sum() == 2
        assert out[["stop_dist", "tp_dist", "trail_dist"]].isna().all().all()
        assert (out["strength"] == 0.0).all()


@pytest.mark.parametrize("key", VECTOR)
def test_box_stress_throttle_tiers_are_exact_at_the_boundaries(key):
    expect = [("59.99", 1.0), ("60", 0.75), ("99.99", 0.75), ("100", 0.5), ("129.99", 0.5), ("130", 0.25), ("500", 0.25)]
    for bp, mult in expect:
        _df, out = run(key, ctx(box_stress=fresh(stress_bp=bp)))
        assert at(out, SHORT_I, "size_mult") == pytest.approx(mult), bp
        assert at(out, SHORT_I, "side") == -1 and not at(out, SHORT_I, "w33_blocked")
    # derived from the rates when no stress is given: (5.25 - 4.00) x 100 = 125 bp -> 0.50x
    _df, out = run(key, ctx(box_stress=fresh(box_rate_ann_pct="5.25", tbill_rate_ann_pct="4.00")))
    assert at(out, SHORT_I, "size_mult") == pytest.approx(0.5)


@pytest.mark.parametrize("key", VECTOR)
def test_malformed_or_non_european_box_blocks_all_entries(key):
    for block in (fresh(stress_bp=float("nan")), fresh(stress_bp=True), fresh(), fresh(stress_bp="x"),
                  fresh(box_rate_ann_pct="5", tbill_rate_ann_pct=None),
                  fresh(stress_bp=10, exercise_style="AMERICAN"), fresh(stress_bp=10, exercise_style="")):
        _df, out = run(key, ctx(box_stress=block))
        assert (out["side"] == 0).all(), block
    _df, out = run(key, ctx(box_stress=fresh(stress_bp=10, exercise_style="european")))
    assert (out["side"] != 0).sum() == 2   # European is accepted, any case


@pytest.mark.parametrize("key", ["asia_breakout", "fast_hull", "trend_vt", "smc"])
def test_stop_is_capped_at_4x_atr20_never_loosened(key):
    df, out = run(key)
    cap = (ind.atr(df, 20) * 4.0).to_numpy()
    assert at(out, LONG_I, "stop_dist") == pytest.approx(cap[LONG_I])   # 50.0 was far wider than 4 x ATR
    assert at(out, LONG_I, "stop_dist") < 50.0
    assert at(out, SHORT_I, "stop_dist") == pytest.approx(1.0)          # a tighter stop is kept
    assert at(out, LONG_I, "tp_dist") == 75.0 and at(out, LONG_I, "trail_dist") == 50.0   # only the stop changes
    # a missing stop is filled with the cap rather than left open
    df = _frame()
    sig = _sig(df)
    sig.loc[sig.index[LONG_I], "stop_dist"] = np.nan
    out = mod(key).apply_wave33_infra_overlay(sig, df)
    assert at(out, LONG_I, "stop_dist") == pytest.approx(cap[LONG_I]) and at(out, LONG_I, "side") == 1


@pytest.mark.parametrize("key", ["asia_breakout", "fast_hull", "trend_vt", "smc"])
def test_entry_without_a_valid_atr_is_blocked_because_it_cannot_be_stopped(key):
    df = _frame()
    sig = _sig(df)
    sig.loc[sig.index[5], ["side", "stop_dist", "tp_dist", "trail_dist"]] = [1, 3.0, 5.0, 3.0]   # inside the ATR warm-up
    out = mod(key).apply_wave33_infra_overlay(sig, df)
    assert at(out, 5, "side") == 0 and at(out, 5, "w33_blocked") and np.isnan(at(out, 5, "stop_dist"))
    assert at(out, LONG_I, "side") == 1
    flat = df.copy()
    flat.iloc[LONG_I - 25:LONG_I + 1, [flat.columns.get_loc("high"), flat.columns.get_loc("low")]] = np.nan   # ATR window NaN
    out = mod(key).apply_wave33_infra_overlay(_sig(flat), flat)
    assert at(out, LONG_I, "side") == 0


def test_frama_keeps_its_own_stops():
    df, out = run("frama_regime")
    assert at(out, LONG_I, "stop_dist") == 50.0 and at(out, SHORT_I, "stop_dist") == 1.0


@pytest.mark.parametrize("key", ["asia_breakout", "trend_vt", "smc"])
def test_btc_ma200_snapshot_throttles_longs_only(key):
    bear = fresh(btc_close_usd=90_000, btc_ma200_usd=100_000)
    _df, out = run(key, ctx(btc_regime=bear))
    assert at(out, LONG_I, "size_mult") == pytest.approx(0.5) and at(out, SHORT_I, "size_mult") == pytest.approx(1.0)
    bull = fresh(btc_close_usd="110000", btc_ma200_usd=D("100000"))
    _df, out = run(key, ctx(btc_regime=bull))
    assert at(out, LONG_I, "size_mult") == pytest.approx(1.0)
    # the full five-state table when slope / vol are given
    table = [
        (dict(btc_ma200_slope=0.01, realized_vol_30d_ann=0.4, median_vol_365d_ann=0.5), 1.0),    # BULL_CALM
        (dict(btc_ma200_slope=0.01, realized_vol_30d_ann=0.6, median_vol_365d_ann=0.5), 0.85),   # BULL_VOLATILE
        (dict(btc_ma200_slope=-0.01), 0.70),                                                    # BULL_STALLING
        (dict(btc_ma200_slope=0), 0.70),
    ]
    for extra, mult in table:
        _df, out = run(key, ctx(btc_regime=fresh(btc_close_usd=110_000, btc_ma200_usd=100_000, **extra)))
        assert at(out, LONG_I, "size_mult") == pytest.approx(mult), extra
    for extra, mult in [
        (dict(realized_vol_30d_ann=0.4, median_vol_365d_ann=0.5), 0.5),     # BEAR_CALM
        (dict(realized_vol_30d_ann=0.6, median_vol_365d_ann=0.5), 0.25),    # BEAR_VOLATILE
    ]:
        _df, out = run(key, ctx(btc_regime=fresh(btc_close_usd=90_000, btc_ma200_usd=100_000, **extra)))
        assert at(out, LONG_I, "size_mult") == pytest.approx(mult), extra


@pytest.mark.parametrize("key", ["asia_breakout", "trend_vt", "smc"])
def test_btc_regime_bad_numbers_fail_closed(key):
    for block in (fresh(btc_close_usd=float("nan"), btc_ma200_usd=1), fresh(btc_close_usd=1, btc_ma200_usd=0),
                  fresh(btc_close_usd=True, btc_ma200_usd=1), fresh(btc_close_usd=-5, btc_ma200_usd=1),
                  fresh(btc_close_usd="x", btc_ma200_usd=1), fresh(btc_ma200_usd=1)):
        _df, out = run(key, ctx(btc_regime=block))
        assert (out["side"] == 0).all() and "W33_INVALID_BTC_REGIME" in out.attrs["wave33_overlay"]["reasons"], block


def _btc_series(df, n, drift):
    """Daily BTC closes indexed by when each became known; the last one is a day before the first bar."""
    end = df.index[0].normalize() - pd.Timedelta(days=1)
    idx = pd.date_range(end=end, periods=n, freq="D", tz="UTC")
    return pd.Series(50_000.0 + drift * np.arange(n), index=idx)


@pytest.mark.parametrize("key", ["asia_breakout", "trend_vt", "smc"])
def test_btc_close_series_is_lagged_needs_a_full_window_and_fails_closed(key):
    df = _frame()
    for series, expected in ((_btc_series(df, 260, +100.0), 1.0), (_btc_series(df, 260, -100.0), 0.5)):
        out = mod(key).apply_wave33_infra_overlay(_sig(df), df, ctx(btc_close=series))
        assert at(out, LONG_I, "size_mult") == pytest.approx(expected) and at(out, SHORT_I, "size_mult") == pytest.approx(1.0)
    short = mod(key).apply_wave33_infra_overlay(_sig(df), df, ctx(btc_close=_btc_series(df, 150, +100.0)))
    assert at(short, LONG_I, "side") == 0 and at(short, SHORT_I, "side") == -1   # no MA200 yet: longs fail closed
    bad = pd.Series([1.0, 2.0], index=pd.to_datetime(["2026-01-02", "2026-01-01"], utc=True))   # not monotonic
    for garbage in (bad, [1, 2, 3], pd.Series([1.0, 2.0])):
        out = mod(key).apply_wave33_infra_overlay(_sig(df), df, ctx(btc_close=garbage))
        assert (out["side"] == 0).all() and "W33_INVALID_BTC_CLOSE_SERIES" in out.attrs["wave33_overlay"]["reasons"]
    # look-ahead guard: a value that becomes known AFTER the entry bar cannot change that bar's regime
    series = _btc_series(df, 260, +100.0)
    late = pd.concat([series, pd.Series([1.0], index=[df.index[LONG_I] + pd.Timedelta(minutes=1)])])
    out = mod(key).apply_wave33_infra_overlay(_sig(df), df, ctx(btc_close=late))
    assert at(out, LONG_I, "size_mult") == pytest.approx(1.0)


# ---- asia_breakout: S3 session drift, ALO cost gate
def test_asia_s3_sign_conventions():
    pos_strong = fresh(net_drift_bp=3.0, t_stat=2.0, random_session_control_bp=0.5)
    neg_strong = fresh(net_drift_bp=-3.0, t_stat=-2.0, random_session_control_bp=-0.5)
    flat = fresh(net_drift_bp=0.5, t_stat=0.3)
    weak_t = fresh(net_drift_bp=3.0, t_stat=1.49)
    below_control = fresh(net_drift_bp=3.0, t_stat=2.0, random_session_control_bp=3.0)
    cases = [   # (block, expected for the long, expected for the short)
        (pos_strong, (1.0, "ok"), (None, "veto")),
        (neg_strong, (None, "veto"), (1.0, "ok")),
        (flat, (0.5, "ok"), (0.5, "ok")),
        (weak_t, (0.5, "ok"), (0.5, "ok")),
        (below_control, (0.5, "ok"), (None, "veto")),   # +3 bp is not above a 3 bp control; for a short it is adverse
    ]
    for block, long_exp, short_exp in cases:
        _df, out = run("asia_breakout", ctx(session_drift=block))
        for i, (mult, status) in ((LONG_I, long_exp), (SHORT_I, short_exp)):
            if status == "veto":
                assert at(out, i, "side") == 0 and at(out, i, "w33_blocked"), block
            else:
                assert at(out, i, "side") != 0 and at(out, i, "size_mult") == pytest.approx(mult), block
    notes = run("asia_breakout", ctx(session_drift=neg_strong))[1].attrs["wave33_overlay"]["reasons"]
    assert "W33_S3_ADVERSE_SESSION_DRIFT_LONG" in notes


def test_asia_s3_exact_thresholds_and_bad_input():
    edge = fresh(net_drift_bp="2.0", t_stat="1.50", random_session_control_bp="1.99")
    _df, out = run("asia_breakout", ctx(session_drift=edge))
    assert at(out, LONG_I, "size_mult") == 1.0     # >= 2.0 bp and >= 1.5 t is aligned, boundaries included
    just_under = fresh(net_drift_bp="1.999999", t_stat="1.50")
    _df, out = run("asia_breakout", ctx(session_drift=just_under))
    assert at(out, LONG_I, "size_mult") == 0.5
    for bad in (fresh(net_drift_bp=float("nan"), t_stat=2), fresh(net_drift_bp=3, t_stat=True), fresh(t_stat=2),
                fresh(net_drift_bp=3, t_stat=2, random_session_control_bp="x")):
        _df, out = run("asia_breakout", ctx(session_drift=bad))
        assert (out["side"] == 0).all() and "W33_INVALID_SESSION_DRIFT" in out.attrs["wave33_overlay"]["reasons"]


@pytest.mark.parametrize("key", ["asia_breakout", "fast_hull"])
def test_alo_cost_gate_uses_the_target_distance_in_bp_of_close(key):
    # tp_dist 75 on a ~2000 close is ~375 bp; the short's 40 is ~200 bp. HL_PERP ALO round trip = 3 bp -> need > 4.95 bp
    gate = dict(market_class="HL_PERP", route="ALO")
    _df, out = run(key, ctx(cost_gate=gate))
    assert (out["side"] != 0).sum() == 2
    # a taker route with huge slippage: 2 x 4.5 + 2 x 100 = 209 bp x 1.65 = 344.85 bp required -> only the long clears it
    _df, out = run(key, ctx(cost_gate=dict(market_class="HL_PERP", route="TAKER", slippage_bp=100)))
    assert at(out, LONG_I, "side") == 1 and at(out, SHORT_I, "side") == 0
    for bad in (dict(market_class="NOPE"), dict(market_class="HL_PERP", route="IOC"), dict(market_class="HL_PERP", slippage_bp=-1),
                dict(market_class="HL_PERP", cancel_priority_capture=1.01), dict(market_class="HL_PERP", edge_to_cost_ratio=0),
                dict(market_class="HL_PERP", adverse_bp=float("nan")), dict(market_class="HL_PERP", slippage_bp=True)):
        _df, out = run(key, ctx(cost_gate=bad))
        assert (out["side"] == 0).all() and "W33_INVALID_COST_GATE" in out.attrs["wave33_overlay"]["reasons"], bad


@pytest.mark.parametrize("key", ["asia_breakout", "fast_hull"])
def test_alo_cost_gate_arithmetic_is_exact_decimal(key):
    gate = mod(key)._w33_cost_gate
    reasons = []
    rec = gate({"cost_gate": dict(market_class="HL_HIP3_GROWTH", route="ALO", adverse_bp="1.5", cancel_priority_capture="0.4")}, reasons)
    assert reasons == [] and rec["alo_round_trip_cost_bp"] == D("1.5")   # 2 x 0.3 + 1.5 x (1 - 0.4)
    assert rec["required_edge_bp"] == D("2.475") and rec["taker_round_trip_cost_bp"] == D("1.8")
    assert isinstance(rec["required_edge_bp"], Decimal)
    rec = gate({"cost_gate": dict(market_class="HL_PERP", route="TAKER", slippage_bp="2")}, [])
    assert rec["round_trip_cost_bp"] == D("13")                              # 2 x 4.5 + 2 x 2
    rec = gate({"cost_gate": dict(market_class="HL_SPOT", route="ALO")}, [])
    assert rec["alo_round_trip_cost_bp"] == D("8") and rec["taker_round_trip_cost_bp"] == D("14")
    rec = gate({"cost_gate": dict(market_class="HL_HIP3_STANDARD", route="ALO")}, [])
    assert rec["alo_round_trip_cost_bp"] == D("6")
    assert gate({}, []) is None


# ---- fast_hull: BOCPD + VPIN
def test_fast_hull_bocpd_attenuates_a_regime_change_instead_of_vetoing():
    for state, mult in (("STABLE", 1.0), ("TRANSITION_WATCH", 0.75), ("POST_SHOCK_STABILIZING", 0.5), ("CHANGEPOINT_TRIGGER", 0.25)):
        _df, out = run("fast_hull", ctx(bocpd=fresh(state=state)))
        assert at(out, SHORT_I, "size_mult") == pytest.approx(mult) and at(out, SHORT_I, "side") == -1, state
    _df, out = run("fast_hull", ctx(bocpd=fresh(state="CHANGEPOINT_TRIGGER", recommended_size_multiplier="0.15")))
    assert at(out, SHORT_I, "size_mult") == pytest.approx(0.15)   # the engine's own multiplier wins
    for bad in (fresh(state="NOPE"), fresh(), fresh(state="STABLE", recommended_size_multiplier="0.14"),
                fresh(state="STABLE", recommended_size_multiplier="1.01"), fresh(recommended_size_multiplier=float("nan")),
                fresh(recommended_size_multiplier=True)):
        _df, out = run("fast_hull", ctx(bocpd=bad))
        assert (out["side"] == 0).all() and "W33_INVALID_BOCPD" in out.attrs["wave33_overlay"]["reasons"], bad


@pytest.mark.parametrize("key", ["fast_hull", "smc"])
def test_vpin_toxicity_gate_boundaries(key):
    for vpin, mult in (("0", 1.0), ("0.5999", 1.0), ("0.60", 0.5), ("0.7999", 0.5)):
        _df, out = run(key, ctx(vpin=fresh(vpin=vpin)))
        assert at(out, SHORT_I, "size_mult") == pytest.approx(mult), vpin
    for vpin in ("0.80", 1, "1"):
        _df, out = run(key, ctx(vpin=fresh(vpin=vpin)))
        assert (out["side"] == 0).all() and "W33_VPIN_TOXIC_VETO" in out.attrs["wave33_overlay"]["reasons"]
    for bad in (-0.1, 1.0001, float("nan"), True, "x", None):
        _df, out = run(key, ctx(vpin=fresh(vpin=bad)))
        assert (out["side"] == 0).all() and "W33_INVALID_VPIN" in out.attrs["wave33_overlay"]["reasons"], bad


def test_smc_markout_toxicity_filter_boundaries():
    for bp, mult in (("0", 1.0), ("2.999", 1.0), ("3", 0.5), ("5.999", 0.5)):
        _df, out = run("smc", ctx(markout=fresh(adverse_markout_bp=bp)))
        assert at(out, SHORT_I, "size_mult") == pytest.approx(mult), bp
    _df, out = run("smc", ctx(markout=fresh(adverse_markout_bp="6")))
    assert (out["side"] == 0).all() and "W33_MARKOUT_TOXIC_VETO" in out.attrs["wave33_overlay"]["reasons"]
    for bad in (-1, float("inf"), True, "x"):
        _df, out = run("smc", ctx(markout=fresh(adverse_markout_bp=bad)))
        assert (out["side"] == 0).all()
    _df, out = run("smc", ctx(vpin=fresh(vpin="0.6"), markout=fresh(adverse_markout_bp="3"), box_stress=fresh(stress_bp=60)))
    assert at(out, SHORT_I, "size_mult") == pytest.approx(0.5 * 0.5 * 0.75)   # toxicity and box stress compound


# ---- frama_regime: BOCPD x conformal fusion + pod ticket
def test_frama_fuses_bocpd_and_conformal_with_the_smaller_multiplier():
    _df, out = run("frama_regime", ctx(bocpd=fresh(state="TRANSITION_WATCH"), conformal=fresh(recommended_size_multiplier="0.40")))
    assert at(out, SHORT_I, "size_mult") == pytest.approx(0.4)        # min(0.75, 0.40), not the product 0.30
    _df, out = run("frama_regime", ctx(bocpd=fresh(state="CHANGEPOINT_TRIGGER"), conformal=fresh(recommended_size_multiplier="0.9"),
                                       box_stress=fresh(stress_bp=100)))
    assert at(out, SHORT_I, "size_mult") == pytest.approx(0.25 * 0.5)   # min(0.25, 0.9) x box 0.50
    assert out.attrs["wave33_overlay"]["bocpd_state"] == "CHANGEPOINT_TRIGGER"
    _df, out = run("frama_regime", ctx(conformal=fresh(state="STABLE")))   # conformal blocks may only carry a multiplier or a state
    assert at(out, SHORT_I, "size_mult") == pytest.approx(1.0)
    _df, out = run("frama_regime", ctx(conformal=fresh(recommended_size_multiplier="0.01")))
    assert (out["side"] == 0).all() and "W33_INVALID_CONFORMAL" in out.attrs["wave33_overlay"]["reasons"]


def test_frama_pod_ticket_standalone_by_default_federated_on_request():
    _df, out = run("frama_regime", ctx(pod_id="center_book_a"))
    ticket = out.attrs["wave33_overlay"]["pod_ticket"]
    assert ticket["pod_mode"] == "STANDALONE" and ticket["center_book_eligible"] is False and ticket["veto_bus_member"] is False
    assert ticket["pod_id"] == "center_book_a" and ticket["strategy"] == "frama_regime" and ticket["symbol"] == "BTC"
    assert ticket["execution_mode"] == "PAPER_SHADOW_ONLY" and ticket["live_order_capable"] is False
    assert out["w33_pod_mode"].iloc[LONG_I] == "STANDALONE" and out["w33_pod_mode"].iloc[0] == ""
    _df, out = run("frama_regime", ctx(pod_mode=" stacked_federated "))
    ticket = out.attrs["wave33_overlay"]["pod_ticket"]
    assert ticket["pod_mode"] == "STACKED_FEDERATED" and ticket["center_book_eligible"] is True and ticket["pod_id"] == "POD_FRAMA_REGIME"
    assert set(out["w33_pod_mode"].iloc[[LONG_I, SHORT_I]]) == {"STACKED_FEDERATED"}
    for bad in ("FEDERATED", "", 5, True, ["STANDALONE"]):
        _df, out = run("frama_regime", ctx(pod_mode=bad))
        assert (out["side"] == 0).all() and "W33_INVALID_POD_MODE" in out.attrs["wave33_overlay"]["reasons"], bad


def test_frama_real_signals_survive_the_overlay_without_touching_their_levels():
    rng = np.random.default_rng(1)
    n = 2000
    idx = pd.date_range("2026-01-05", periods=n, freq="5min", tz="UTC")
    c = 2000 + np.cumsum(rng.normal(0, 1.0, n)) + 30 * np.sin(np.arange(n) / 60.0)
    df = pd.DataFrame({"open": c, "high": c + 1.0 + rng.random(n), "low": c - 1.0 - rng.random(n), "close": c, "volume": 1.0}, index=idx)
    from apex.alpha.frama_regime import FramaRegime, apply_wave33_infra_overlay
    sig = FramaRegime().signals(df, pd.DataFrame(index=df.index))
    assert sig["side"].ne(0).sum() >= 3
    out = apply_wave33_infra_overlay(sig, df)
    for col in ("side", "stop_dist", "tp_dist", "trail_dist", "strength"):
        assert out[col].equals(sig[col]), col
    out = apply_wave33_infra_overlay(sig, df, ctx(bocpd=fresh(state="CHANGEPOINT_TRIGGER")))
    entries = sig["side"].ne(0)
    assert (out.loc[entries, "size_mult"] == 0.25).all() and out["side"].equals(sig["side"])


# ---- trend_vt: conformal vol-target cap
def test_trend_vt_conformal_caps_the_vol_target_size():
    df = _frame()
    sig = _sig(df)
    sig.loc[:, "size_mult"] = 1.8
    out = mod("trend_vt").apply_wave33_infra_overlay(sig, df, ctx(conformal=fresh(recommended_size_multiplier="0.5")))
    assert at(out, SHORT_I, "size_mult") == pytest.approx(1.0)       # min(1.8, 2.0 x 0.5)
    out = mod("trend_vt").apply_wave33_infra_overlay(sig, df, ctx(conformal=fresh(recommended_size_multiplier="0.5")), size_max=4.0)
    assert at(out, SHORT_I, "size_mult") == pytest.approx(1.8)       # a higher size_max (cap 2.0) no longer binds
    out = mod("trend_vt").apply_wave33_infra_overlay(sig, df)
    assert at(out, SHORT_I, "size_mult") == pytest.approx(1.8)       # no conformal block: cap 2.0 does not bind
    for bad in (0, -1, True, float("nan"), float("inf"), "2"):
        with pytest.raises(ValueError):
            mod("trend_vt").apply_wave33_infra_overlay(sig, df, size_max=bad)


def test_trend_vt_keeps_its_own_3x_atr_stop_when_tighter_than_the_cap():
    df = _frame()
    sig = _sig(df)
    cap = float((ind.atr(df, 20) * 4.0).iloc[SHORT_I])
    sig.loc[sig.index[SHORT_I], "stop_dist"] = 0.75 * cap          # 3 x ATR: tighter than 4 x ATR
    out = mod("trend_vt").apply_wave33_infra_overlay(sig, df)
    assert at(out, SHORT_I, "stop_dist") == pytest.approx(0.75 * cap)


def test_trend_vt_real_signals_survive_the_overlay():
    rng = np.random.default_rng(11)
    n = 700
    idx = pd.date_range("2026-01-01", periods=n, freq="1h", tz="UTC")
    c = 100 + np.cumsum(rng.normal(0.15, 0.6, n))
    df = pd.DataFrame({"open": c, "high": c + 0.5, "low": c - 0.5, "close": c, "volume": 1.0}, index=idx)
    from apex.alpha.trend_vt import TrendVT, apply_wave33_infra_overlay
    sig = TrendVT().signals(df, pd.DataFrame(index=idx))
    assert sig["side"].ne(0).any()
    out = apply_wave33_infra_overlay(sig, df)
    entry = sig["side"].ne(0) & sig["stop_dist"].notna()
    assert (out.loc[entry, "stop_dist"] <= sig.loc[entry, "stop_dist"] + 1e-12).all()   # never loosened
    assert out["strength"].equals(sig["strength"]) and out["trail_dist"].equals(sig["trail_dist"])


# ================================================================================================ 5. basis_term_structure_alpha
def test_basis_box_financing_spread_gate_is_strictly_above_200_bp_exact():
    box = lambda rate, **kw: fresh(stress_bp=10, box_rate_ann_pct=rate, exercise_style="EUROPEAN", **kw)
    fin = dict(box_financed=True)
    # carry 7.00 % vs box 5.00 % = exactly 200 bp: NOT above 200
    res = decide("basis", context=ctx(carry_ann_pct="7.00", box_stress=box("5.00"), **fin))
    assert res["allowed"] is False and "W33_R2_BOX_SPREAD_NOT_ABOVE_200BP" in res["reasons"]
    assert res["components"]["box_financing"]["spread_bp"] == D("200")
    res = decide("basis", context=ctx(carry_ann_pct="7.00", box_stress=box("4.99"), **fin))
    assert res["allowed"] is True and res["components"]["box_financing"]["spread_bp"] == D("201")
    assert isinstance(res["components"]["box_financing"]["spread_bp"], Decimal)
    # carry defaults to gross_yield_ann x 100 (0.15 -> 15 %): spread 1,000 bp
    res = decide("basis", context=ctx(box_stress=box("5.00"), **fin))
    assert res["allowed"] is True and res["components"]["box_financing"]["spread_bp"] == D("1000")
    # not financed by a box: no spread gate, only the stress throttle
    res = decide("basis", context=ctx(carry_ann_pct="4.00", box_stress=box("5.00")))
    assert res["allowed"] is True and "box_financing" not in res["components"]


def test_basis_box_financing_stress_european_only_and_missing_inputs():
    box = lambda stress, **kw: fresh(stress_bp=stress, box_rate_ann_pct="3.00", exercise_style="EUROPEAN", **kw)
    for stress, mult in (("59", 1), ("60", D("0.75")), ("99", D("0.75"))):
        res = decide("basis", context=ctx(box_stress=box(stress), box_financed=True))
        assert res["allowed"] is True and res["size_multiplier"] == mult, stress
    for stress in ("100", "130"):   # >= 100 bp: no NEW box financing, whatever the spread
        res = decide("basis", context=ctx(box_stress=box(stress), box_financed=True))
        assert res["allowed"] is False and "W33_R2_BOX_FINANCING_BLOCKED_AT_STRESS" in res["reasons"]
        assert decide("basis", context=ctx(box_stress=box(stress)))["allowed"] is True   # own-capital carry only throttles
    for style in ("AMERICAN", None, "", "american"):
        blk = fresh(stress_bp=10, box_rate_ann_pct=3, exercise_style=style)
        res = decide("basis", context=ctx(box_stress=blk, box_financed=True))
        assert res["allowed"] is False and "W33_BOX_NOT_EUROPEAN" in res["reasons"], style
    res = decide("basis", context=ctx(box_financed=True))   # financed but no box telemetry at all: fail closed
    assert res["allowed"] is False and "W33_MISSING_BOX_STRESS" in res["reasons"]
    res = decide("basis", context=ctx(box_stress=fresh(stress_bp=10, exercise_style="EUROPEAN"), box_financed=True))
    assert res["allowed"] is False and "W33_INVALID_BOX_FINANCING_INPUTS" in res["reasons"]
    for flag in ("yes", 1, 0, None, "true"):   # the flag must be a strict bool
        res = decide("basis", context=ctx(box_financed=flag))
        assert res["allowed"] is False and "W33_INVALID_BOX_FINANCED" in res["reasons"], flag


def test_basis_h5_h6_settlement_clock_awareness():
    cases = [
        (dict(minutes_to_settlement="30", interval_h=8), 1, False, False),
        (dict(minutes_to_settlement="10", interval_h=8), D("0.5"), True, False),     # inside the 10-minute H5 window, boundary included
        (dict(minutes_to_settlement="10.01", interval_h=8), 1, False, False),
        (dict(minutes_to_settlement=0, interval_h=4), D("0.5"), True, True),         # H6 schedule mismatch (4 h interval)
        (dict(minutes_to_settlement=90, interval_h=1), 1, False, True),
    ]
    for block, size, h5, h6 in cases:
        res = decide("basis", context=ctx(settlement_clock=fresh(**block)))
        assert res["allowed"] is True and res["size_multiplier"] == size, block
        assert res["h5_drift_window"] is h5 and res["h6_schedule_mismatch"] is h6, block
    for bad in (dict(minutes_to_settlement=-1, interval_h=8), dict(minutes_to_settlement=5, interval_h=3),
                dict(minutes_to_settlement=5, interval_h=True), dict(minutes_to_settlement=5, interval_h="8"),
                dict(minutes_to_settlement=float("nan"), interval_h=8), dict(interval_h=8)):
        res = decide("basis", context=ctx(settlement_clock=fresh(**bad)))
        assert res["allowed"] is False and "W33_INVALID_SETTLEMENT_CLOCK" in res["reasons"], bad


def test_basis_flat_signal_is_a_reduction_and_the_weight_is_scaled_exactly():
    res = decide("basis", signal=make_signal("basis", direction=0, target_weight=0.0),
                 context=ctx(o4=fresh(symbols=["BTC"]), venue="drift"))
    assert res["allowed"] is True and res["risk_reducing"] is True
    res = decide("basis", context=ctx(box_stress=fresh(stress_bp=60)))
    assert res["size_multiplier"] == D("0.75") and res["adjusted_target_weight"] == pytest.approx(0.15)
    res = decide("basis", context=ctx(o4=fresh(symbols=["BTC"])))
    assert res["adjusted_target_weight"] == 0.0


# ================================================================================================ 6. intraday_breadth_engine
def test_breadth_bocpd_early_warning_then_collapse_veto():
    for state, mult, warn in (("STABLE", D("1"), False), ("TRANSITION_WATCH", D("0.75"), True), ("POST_SHOCK_STABILIZING", D("0.5"), False)):
        res = decide("breadth", context=ctx(bocpd=fresh(state=state)))
        assert res["allowed"] is True and res["size_multiplier"] == mult and res["breadth_collapse_warning"] is warn, state
    res = decide("breadth", context=ctx(bocpd=fresh(state="CHANGEPOINT_TRIGGER")))
    assert res["allowed"] is False and res["breadth_collapse_warning"] is True
    assert "W33_BOCPD_CHANGEPOINT_TRIGGER" in res["reasons"] and res["adjusted_target_weight"] == 0.0
    res = decide("breadth", context=ctx(bocpd=fresh(state="TRANSITION_WATCH")))
    assert res["adjusted_target_weight"] == pytest.approx(0.3 * 0.75)
    res = decide("breadth", context=ctx(bocpd=fresh(state="NOPE")))
    assert res["allowed"] is False and "W33_INVALID_BOCPD" in res["reasons"]


def test_breadth_s3_session_conditioning_follows_the_signal_side():
    pos = fresh(net_drift_bp=3, t_stat=2)
    neg = fresh(net_drift_bp=-3, t_stat=-2)
    long_sig, short_sig = make_signal("breadth", target_weight=0.3), make_signal("breadth", target_weight=-0.3)
    assert decide("breadth", long_sig, ctx(session_drift=pos))["size_multiplier"] == D("1")
    assert decide("breadth", short_sig, ctx(session_drift=pos))["allowed"] is False
    assert decide("breadth", long_sig, ctx(session_drift=neg))["allowed"] is False
    assert decide("breadth", short_sig, ctx(session_drift=neg))["size_multiplier"] == D("1")
    res = decide("breadth", long_sig, ctx(session_drift=fresh(net_drift_bp=1, t_stat=0.5), bocpd=fresh(state="TRANSITION_WATCH")))
    assert res["size_multiplier"] == D("0.75") * D("0.75")
    assert "W33_S3_ADVERSE_SESSION_DRIFT" in decide("breadth", long_sig, ctx(session_drift=neg))["reasons"]


def test_breadth_flat_halted_and_invalid_weights():
    poisoned = ctx(o4=fresh(symbols=["BTC"]))
    for sig in (make_signal("breadth", target_weight=0.0), make_signal("breadth", target_weight=0.4, halted=True)):
        res = decide("breadth", sig, poisoned)
        assert res["allowed"] is True and res["risk_reducing"] is True
    for weight in (float("nan"), float("inf"), True):
        res = decide("breadth", make_signal("breadth", target_weight=weight), ctx())
        assert res["allowed"] is False and "W33_INVALID_TARGET_WEIGHT" in res["reasons"], weight


# ================================================================================================ 7. liquidation_cascade_rebound
def test_cascade_rebound_is_vetoed_when_the_cascade_is_still_running_into_a_dense_cluster():
    dense = fresh(active=True, cluster_usd="1000000")
    res = decide("cascade", context=ctx(o2=dense))
    assert res["allowed"] is False and "W33_O2_CASCADES_CONTINUE_C244" in res["reasons"]
    assert res["cascade_follow_direction"] == -1 and res["components"]["o2"]["dense_cascade"] is True   # long rebound -> follow short
    assert res["adjusted_target_weight"] == 0.0
    res = decide("cascade", make_signal("cascade", direction=-1), ctx(o2=dense))
    assert res["cascade_follow_direction"] == 1
    # one dollar under the cluster floor, or no active cascade: the rebound stands
    assert decide("cascade", context=ctx(o2=fresh(active=True, cluster_usd="999999.99")))["allowed"] is True
    quiet = decide("cascade", context=ctx(o2=fresh(active=False, cluster_usd="50000000")))
    assert quiet["allowed"] is True and quiet["cascade_follow_direction"] is None
    assert decide("cascade", context=ctx(o2=fresh(active=True, cluster_usd="600000", min_cluster_usd="500000")))["allowed"] is False
    assert decide("cascade", context=ctx())["adjusted_target_weight"] == pytest.approx(0.2)


def test_cascade_o2_bad_inputs_fail_closed_and_flat_or_exit_pass():
    for bad in (fresh(active="yes", cluster_usd=5), fresh(active=1, cluster_usd=5), fresh(cluster_usd=5),
                fresh(active=True, cluster_usd=float("nan")), fresh(active=True, cluster_usd=-1),
                fresh(active=True, cluster_usd=True), fresh(active=True, cluster_usd=5, min_cluster_usd=0),
                fresh(active=True, cluster_usd=5, min_cluster_usd="x")):
        res = decide("cascade", context=ctx(o2=bad))
        assert res["allowed"] is False and "W33_INVALID_O2" in res["reasons"], bad
    res = decide("cascade", context=ctx(o2={"ts_ms": NOW - 4_000_000, "active": False, "cluster_usd": 0}))
    assert res["allowed"] is False and "W33_STALE_OR_INVALID_O2" in res["reasons"]
    assert "W33_MISSING_O2" in decide("cascade", context=ctx(), strict=True)["reasons"]
    dense = ctx(o2=fresh(active=True, cluster_usd="9000000"))
    assert decide("cascade", make_signal("cascade", direction=0), dense)["allowed"] is True   # flat target = a reduction
    for direction in (2, -3, True, None, 0.5):
        res = decide("cascade", make_signal("cascade", direction=direction), ctx())
        assert res["allowed"] is False and "W33_INVALID_DIRECTION" in res["reasons"], direction


# ================================================================================================ 8. hawkes_contagion_engine
def test_hawkes_changepoint_escalates_regime_and_quote_action_one_step_and_never_relaxes():
    m = mod("hawkes")
    trigger = ctx(poisson_bocpd=fresh(state="CHANGEPOINT_TRIGGER"))
    res = decide("hawkes", make_signal("hawkes", regime=m.REGIME_CALM, mm_quote_action=m.ACTION_NORMAL, mm_spread_multiplier=1.0), trigger)
    assert res["escalated_regime"] == m.REGIME_ELEVATED and res["escalated_quote_action"] == m.ACTION_WIDEN
    assert res["spread_multiplier"] == pytest.approx(1.5) and res["allowed"] is True
    assert res["size_multiplier"] == pytest.approx(0.25)
    res = decide("hawkes", make_signal("hawkes"), trigger)   # ELEVATED / WIDEN -> CRITICAL / PULL
    assert res["escalated_regime"] == m.REGIME_CRITICAL and res["escalated_quote_action"] == m.ACTION_PULL
    assert res["allowed"] is False and "W33_HAWKES_CRITICAL_PULL_QUOTES" in res["reasons"]
    res = decide("hawkes", make_signal("hawkes", regime=m.REGIME_CRITICAL, mm_quote_action=m.ACTION_PULL), trigger)
    assert res["escalated_regime"] == m.REGIME_CRITICAL and res["escalated_quote_action"] == m.ACTION_PULL   # capped
    watch = decide("hawkes", make_signal("hawkes"), ctx(poisson_bocpd=fresh(state="TRANSITION_WATCH")))
    assert watch["escalated_regime"] == m.REGIME_ELEVATED and watch["escalated_quote_action"] == m.ACTION_WIDEN
    assert watch["spread_multiplier"] == pytest.approx(1.5 * 1.25)
    for state in ("STABLE", "POST_SHOCK_STABILIZING"):
        res = decide("hawkes", make_signal("hawkes"), ctx(poisson_bocpd=fresh(state=state)))
        assert res["escalated_regime"] == m.REGIME_ELEVATED and res["spread_multiplier"] == pytest.approx(1.5)
    assert decide("hawkes")["escalated_quote_action"] == m.ACTION_WIDEN   # no telemetry: the engine's own action stands


def test_hawkes_o2_hands_a_fade_into_a_dense_cluster_to_the_cascade_follow_desk():
    ready = make_signal("hawkes", post_cascade_fade_ready=True, fade_direction="long")
    dense = ctx(o2=fresh(active=True, cluster_usd=2_500_000))   # float-only module: numbers, not numeric strings
    res = decide("hawkes", ready, dense)
    assert res["fade_ready"] is False and res["cascade_follow_direction"] == "short"
    assert decide("hawkes", make_signal("hawkes", post_cascade_fade_ready=True, fade_direction="short"), dense)["cascade_follow_direction"] == "long"
    assert decide("hawkes", ready, ctx(o2=fresh(active=True, cluster_usd=999_999)))["fade_ready"] is True
    assert decide("hawkes", ready, ctx(o2=fresh(active=False, cluster_usd=9_999_999)))["fade_ready"] is True
    assert decide("hawkes", ready, ctx(o2=fresh(active=True, cluster_usd="2500000")))["allowed"] is False   # a string is not a number here
    assert decide("hawkes", ready, ctx())["fade_ready"] is True
    assert decide("hawkes", ready, ctx(o2=fresh(active="y", cluster_usd=1)))["allowed"] is False


def test_hawkes_invalid_state_fails_closed_and_o4_pulls_new_quotes():
    for over in (dict(regime="NOPE"), dict(mm_quote_action="NOPE"), dict(mm_spread_multiplier=float("nan")),
                 dict(mm_spread_multiplier=0.0), dict(mm_spread_multiplier=True), dict(regime=None)):
        res = decide("hawkes", make_signal("hawkes", **over), ctx())
        assert res["allowed"] is False and "W33_INVALID_HAWKES_STATE" in res["reasons"], over
    assert decide("hawkes", context=ctx(o4=fresh(symbols=["BTC"])))["allowed"] is False
    assert decide("hawkes", context=ctx(poisson_bocpd=fresh(state="TRANSITION_WATCH"), reduce_only=True))["allowed"] is True


# ================================================================================================ 9. maker_rebate_queue_engine
def test_maker_fee_schedule_is_exact_decimal_with_hip3_growth_discount():
    fee = mod("maker")._w33_fee_schedule
    r = []
    core = fee(dict(market_class="CORE_PERP"), r)
    assert core["maker_fee_bp"] == D("1.5") and core["taker_fee_bp"] == D("4.5") and core["tier_index"] == 0 and r == []
    std = fee(dict(market_class="HIP3_STANDARD"), r)
    assert std["maker_fee_bp"] == D("3") and std["taker_fee_bp"] == D("9")                    # 2x core
    growth = fee(dict(market_class="HIP3_GROWTH"), r)
    assert growth["maker_fee_bp"] == D("0.30") and growth["taker_fee_bp"] == D("0.90")        # 90 % off
    assert growth["taker_fee_bp"] == std["taker_fee_bp"] * D("0.1") and isinstance(growth["maker_fee_bp"], Decimal)
    spot = fee(dict(market_class="SPOT"), r)
    assert spot["maker_fee_bp"] == D("4") and spot["taker_fee_bp"] == D("7")
    # zero maker fee is not doubled or discounted into a negative
    big = fee(dict(market_class="HIP3_GROWTH", perp_14d_vol_usd="600000000"), r)
    assert big["maker_fee_bp"] == D("0") and big["taker_fee_bp"] == D("2.8") * 2 * D("0.1")


def test_maker_spot_volume_counts_double_towards_the_fee_tier():
    fee = mod("maker")._w33_fee_schedule
    r = []
    prof = fee(dict(market_class="CORE_PERP", perp_14d_vol_usd="3000000", spot_14d_vol_usd="1000000"), r)
    assert prof["weighted_14d_vol_usd"] == D("5000000") and prof["tier_index"] == 1            # 3M + 2 x 1M reaches tier 1
    assert prof["maker_fee_bp"] == D("1.2") and prof["taker_fee_bp"] == D("4.0")
    assert prof["spot_only_volume_to_next_tier_usd"] == D("10000000")                         # (25M - 5M) / 2
    below = fee(dict(market_class="CORE_PERP", perp_14d_vol_usd="3000000", spot_14d_vol_usd="999999"), r)
    assert below["tier_index"] == 0 and below["spot_only_volume_to_next_tier_usd"] == D("1")   # (5,000,000 - 4,999,998) / 2
    spot_tbl = fee(dict(market_class="SPOT", perp_14d_vol_usd="3000000", spot_14d_vol_usd="1000000"), r)
    assert spot_tbl["maker_fee_bp"] == D("3.0") and spot_tbl["taker_fee_bp"] == D("6.0")
    top = fee(dict(market_class="CORE_PERP", perp_14d_vol_usd="7000000000"), r)
    assert top["spot_only_volume_to_next_tier_usd"] is None and top["tier_index"] == 6
    assert r == []
    for bad in (dict(market_class="NOPE"), dict(market_class="SPOT", spot_14d_vol_usd=-1), dict(market_class="SPOT", perp_14d_vol_usd=True),
                dict(market_class="SPOT", spot_14d_vol_usd=float("nan")), dict(market_class=None)):
        reasons = []
        assert fee(bad, reasons) is None and reasons == ["W33_INVALID_FEE_PROFILE"], bad


def test_maker_cancel_priority_free_cancel_option_decides_the_quote():
    profile = dict(market_class="CORE_PERP")
    # half spread 4.0 - maker 1.5 - adverse 3.0 x (1 - 0.5) = +1.0 bp net
    res = decide("maker", context=ctx(fee_profile=profile, cancel_priority=fresh(capture="0.5", adverse_bp="3.0")))
    assert res["allowed"] is True and res["components"]["cancel_priority"]["net_edge_bp"] == D("1.0")
    assert res["components"]["cancel_priority"]["free_cancel_value_bp"] == D("1.5")
    # without the option (capture 0): 4.0 - 1.5 - 3.0 = -0.5 -> veto; the free cancel is what makes the quote pay
    res = decide("maker", context=ctx(fee_profile=profile, cancel_priority=fresh(capture="0", adverse_bp="3.0")))
    assert res["allowed"] is False and "W33_MAKER_NET_EDGE_NOT_POSITIVE" in res["reasons"]
    assert res["components"]["cancel_priority"]["net_edge_bp"] == D("-0.5")
    # HIP-3 growth mode's 0.30 bp maker fee turns the same quote profitable
    growth = decide("maker", context=ctx(fee_profile=dict(market_class="HIP3_GROWTH"), cancel_priority=fresh(capture="0", adverse_bp="3.0")))
    assert growth["allowed"] is True and growth["components"]["cancel_priority"]["net_edge_bp"] == D("0.7")
    zero = decide("maker", context=ctx(fee_profile=dict(market_class="HIP3_GROWTH"), cancel_priority=fresh(capture="0", adverse_bp="3.7")))
    assert zero["allowed"] is False   # exactly 0.0 is NOT positive
    for bad in (fresh(capture="1.01", adverse_bp=1), fresh(capture=-0.1, adverse_bp=1), fresh(capture=0.5, adverse_bp=-1),
                fresh(capture=float("nan"), adverse_bp=1), fresh(capture=True, adverse_bp=1), fresh(adverse_bp=1)):
        res = decide("maker", context=ctx(fee_profile=profile, cancel_priority=bad))
        assert res["allowed"] is False and "W33_INVALID_CANCEL_PRIORITY" in res["reasons"], bad
    bad_profile = decide("maker", context=ctx(fee_profile=dict(market_class="X")))
    assert bad_profile["allowed"] is False and "W33_INVALID_FEE_PROFILE" in bad_profile["reasons"]
    assert "W33_MISSING_FEE_PROFILE" in decide("maker", context=ctx(), strict=True)["reasons"]


def test_maker_idle_quotes_and_exits_are_never_gated():
    idle = make_signal("maker", bid_active=False, ask_active=False)
    res = decide("maker", idle, ctx(o4=fresh(symbols=["BTC"]), venue="drift"))
    assert res["allowed"] is True and res["risk_reducing"] is True
    one_side = make_signal("maker", bid_active=True, ask_active=False)
    assert decide("maker", one_side, ctx(o4=fresh(symbols=["BTC"])))["allowed"] is False


# ================================================================================================ 10. orderbook_microprice_alpha
def test_microprice_alo_routing_requires_edge_above_the_cancel_priority_cost():
    gate = dict(market_class="HL_PERP", route="ALO")        # 2 x 1.5 = 3.0 bp round trip -> 4.95 bp required
    res = decide("microprice", context=ctx(cost_gate=gate))
    assert res["route"] == "ALO" and res["allowed"] is True
    assert res["components"]["cost_gate"]["alo_required_edge_bp"] == pytest.approx(4.95)
    assert res["components"]["cost_gate"]["taker_required_edge_bp"] == pytest.approx(14.85)
    res = decide("microprice", make_signal("microprice", microprice_edge_bp=4.9), ctx(cost_gate=gate))
    assert res["route"] == "NONE" and res["allowed"] is False and "W33_EDGE_BELOW_ALO_COST" in res["reasons"]
    res = decide("microprice", make_signal("microprice", microprice_edge_bp=-10.0), ctx(cost_gate=gate))
    assert res["route"] == "ALO"        # edge is signed by side; only its size matters
    costly = ctx(cost_gate=dict(market_class="HL_PERP", route="ALO", adverse_bp=10, cancel_priority_capture=0.5))   # 3 + 5 = 8 bp
    res = decide("microprice", make_signal("microprice", microprice_edge_bp=15.0), costly)
    assert res["route"] == "ALO" and res["components"]["cost_gate"]["alo_required_edge_bp"] == pytest.approx(8 * 1.65)
    assert decide("microprice", make_signal("microprice", microprice_edge_bp=13.0), costly)["route"] == "NONE"   # 13.0 < 13.2
    assert decide("microprice")["route"] == "UNGATED"
    res = decide("microprice", make_signal("microprice", microprice_edge_bp=float("nan")), ctx(cost_gate=gate))
    assert res["allowed"] is False and "W33_INVALID_MICROPRICE_EDGE" in res["reasons"]
    res = decide("microprice", context=ctx(cost_gate=dict(market_class="BAD")))
    assert res["allowed"] is False and "W33_INVALID_COST_GATE" in res["reasons"]


def test_microprice_vpin_and_kyle_lambda_toxicity_gate():
    assert decide("microprice", context=ctx(vpin=fresh(vpin=0.2)))["size_multiplier"] == 1.0
    assert decide("microprice", context=ctx(vpin=fresh(vpin=0.7)))["size_multiplier"] == 0.5
    res = decide("microprice", context=ctx(vpin=fresh(vpin=0.8)))
    assert res["allowed"] is False and "W33_VPIN_TOXIC_VETO" in res["reasons"]
    toxic = make_signal("microprice", kyles_lambda=0.5, kyles_lambda_tstat=3.0)
    res = decide("microprice", toxic, ctx())
    assert res["allowed"] is True and res["size_multiplier"] == 0.5 and res["components"]["kyle_lambda_toxic"] is True
    res = decide("microprice", toxic, ctx(vpin=fresh(vpin=0.6)))
    assert res["allowed"] is False and "W33_INFORMED_FLOW_VETO" in res["reasons"]
    assert decide("microprice", make_signal("microprice", kyles_lambda=0.5, kyles_lambda_tstat=2.99), ctx())["size_multiplier"] == 1.0
    assert decide("microprice", make_signal("microprice", kyles_lambda=-0.5, kyles_lambda_tstat=9.0), ctx())["size_multiplier"] == 1.0
    for bad in (float("nan"), float("inf"), True):
        res = decide("microprice", make_signal("microprice", kyles_lambda_tstat=bad), ctx())
        assert res["allowed"] is False and "W33_INVALID_KYLE_LAMBDA" in res["reasons"], bad
    for over in (dict(valid=False), dict(is_stale=True), dict(valid=1), dict(is_stale=0)):
        res = decide("microprice", make_signal("microprice", **over), ctx())
        assert res["allowed"] is False and "W33_STALE_OR_INVALID_MICROSTRUCTURE_STATE" in res["reasons"], over


# ================================================================================================ 11. vol_surface_tail_hedge
def _tail_plan():
    return _fill(mod("volsurf").TailHedgePlan, status="OK", is_valid=True)


def test_volsurf_r2_stress_escalates_the_tail_hedge_and_throttles_new_skew_risk():
    cases = [("59.99", 1, D("1"), False), ("60", D("0.75"), D("1.25"), False), ("100", D("0.5"), D("1.5"), True),
             ("129.99", D("0.5"), D("1.5"), True), ("130", D("0.25"), D("2.0"), True)]
    for stress, size, esc, delever in cases:
        blk = fresh(stress_bp=stress, exercise_style="EUROPEAN")
        skew = decide("volsurf", context=ctx(box_stress=blk))
        assert skew["allowed"] is True and skew["size_multiplier"] == size, stress
        assert skew["hedge_escalation_multiplier"] == esc and skew["deleverage_required"] is delever, stress
        hedge = decide("volsurf", _tail_plan(), ctx(box_stress=blk))   # protective: escalated, never throttled
        assert hedge["allowed"] is True and hedge["size_multiplier"] == 1 and hedge["protective"] is True
        assert hedge["hedge_escalation_multiplier"] == esc, stress
    derived = decide("volsurf", context=ctx(box_stress=fresh(box_rate_ann_pct="5.30", tbill_rate_ann_pct="4.00", exercise_style="EUROPEAN")))
    assert derived["components"]["box_stress"]["stress_bp"] == D("130.00") and derived["hedge_escalation_multiplier"] == D("2.0")
    assert decide("volsurf", context=ctx(protective=True, box_stress=fresh(stress_bp=130, exercise_style="EUROPEAN")))["size_multiplier"] == 1


def test_volsurf_box_guard_is_european_only():
    for style in ("AMERICAN", None, "", "BERMUDAN", 5):
        res = decide("volsurf", context=ctx(box_stress=fresh(stress_bp=10, exercise_style=style)))
        assert res["allowed"] is False and "W33_BOX_NOT_EUROPEAN" in res["reasons"], style
        # a protective hedge on a non-European box is refused too: the guard protects the data, not the side
        assert decide("volsurf", _tail_plan(), ctx(box_stress=fresh(stress_bp=10, exercise_style=style)))["allowed"] is False
    assert decide("volsurf", context=ctx(box_stress=fresh(stress_bp=10, exercise_style=" European ")))["allowed"] is True
    res = decide("volsurf", context=ctx(box_stress=fresh(stress_bp=10, exercise_style="EUROPEAN", venue="drift")))
    assert res["allowed"] is False and "W33_DRIFT_PROTOCOL_HARD_BLOCKED" in res["reasons"]
    for bad in (float("nan"), True, "x", None):
        res = decide("volsurf", context=ctx(box_stress=fresh(stress_bp=bad, exercise_style="EUROPEAN")))
        assert res["allowed"] is False and "W33_INVALID_BOX_STRESS" in res["reasons"], bad


def test_volsurf_binary_event_entropy_lock():
    lock = lambda p, hours: ctx(event_entropy=fresh(p_yes=p, hours_to_resolution=hours))
    res = decide("volsurf", context=lock("0.5", 12))
    assert res["allowed"] is False and res["event_locked"] is True and "W33_EVENT_ENTROPY_LOCK" in res["reasons"]
    assert res["event_entropy_bits"] == D("1.0") and isinstance(res["event_entropy_bits"], Decimal)
    # a protective tail hedge is not locked out by the event
    hedge = decide("volsurf", _tail_plan(), lock("0.5", 12))
    assert hedge["allowed"] is True and hedge["event_locked"] is True
    assert decide("volsurf", context=lock("0.5", 24))["allowed"] is False            # 24 h boundary included
    assert decide("volsurf", context=lock("0.5", "24.01"))["allowed"] is True       # too far from resolution to lock
    assert decide("volsurf", context=lock("0.95", 1))["allowed"] is True            # 0.286 bit: the book can price it
    assert decide("volsurf", context=lock("0.68", 1))["event_locked"] is True         # H(0.68) = 0.9044 bit >= 0.90
    assert decide("volsurf", context=lock("0.69", 1))["event_locked"] is False        # H(0.69) = 0.8932 bit
    for p in ("0", "1", "-0.1", "1.1", float("nan"), True, "x", None):
        res = decide("volsurf", context=lock(p, 5))
        assert res["allowed"] is False and "W33_INVALID_EVENT_ENTROPY" in res["reasons"], p
    for hours in (-1, float("nan"), True, None):
        assert "W33_INVALID_EVENT_ENTROPY" in decide("volsurf", context=lock("0.5", hours))["reasons"], hours
    assert "W33_MISSING_EVENT_ENTROPY" in decide("volsurf", context=ctx(), strict=True)["reasons"]


def test_volsurf_exit_and_flat_paths():
    res = decide("volsurf", context=ctx(reduce_only=True, event_entropy=fresh(p_yes=0.5, hours_to_resolution=1)))
    assert res["allowed"] is True and res["risk_reducing"] is True and res["hedge_escalation_multiplier"] == 1


# ================================================================================================ 12. throne base strategy
def test_throne_stop_is_capped_at_4x_atr20_with_exact_decimal_arithmetic():
    cases = [
        # (direction, entry, stop, atr20, expected stop)
        (Direction.LONG, 100.0, 90.0, 2.0, 92.0),     # 10 > 4 x 2 = 8 -> tightened to 92
        (Direction.LONG, 100.0, 99.0, 2.0, 99.0),     # already tighter than the cap -> kept
        (Direction.LONG, 100.0, 92.0, 2.0, 92.0),     # exactly on the cap
        (Direction.SHORT, 100.0, 130.0, 5.0, 120.0),  # short: stop above entry, cap 20
        (Direction.SHORT, 100.0, 101.0, 5.0, 101.0),
        (Direction.LONG, 100.0, 0.0, 2.0, 92.0),      # missing stop -> filled with the cap
    ]
    for direction, entry, stop, atr, expected in cases:
        sig = _throne_signal(direction=direction, entry_price=entry, stop_loss=stop,
                             take_profit=entry * (1.2 if direction == Direction.LONG else 0.8))
        res = decide("throne", sig, ctx(atr20=atr))
        assert res["allowed"] is True and res["signal"].stop_loss == expected, (direction, entry, stop, atr)
        assert res["signal"] is not sig and sig.stop_loss == stop     # a copy; the original is never mutated
        assert res["signal"].signal_id == sig.signal_id and res["signal"].timestamp == sig.timestamp
    res = decide("throne", context=ctx(atr20="0.1"))                 # entry 100 / stop 90, Decimal-string ATR
    assert res["signal"].stop_loss == 99.6 and res["components"]["stop_cap"]["stop_loss"] == D("99.6")
    for bad in (0, -1, float("nan"), True, "x", float("inf")):
        res = decide("throne", context=ctx(atr20=bad))
        assert res["allowed"] is False and "W33_INVALID_ATR20" in res["reasons"] and res["signal"] is None, bad
    assert "W33_INVALID_ATR20" in decide("throne", context=ctx(), strict=True)["reasons"]
    assert decide("throne", context=ctx())["signal"].stop_loss == 90.0   # no ATR given and not strict: the stop is untouched


def test_throne_regime_throttle_and_uncertainty_scale_confidence_not_direction():
    bear = fresh(btc_close_usd=90_000, btc_ma200_usd=100_000)
    res = decide("throne", context=ctx(btc_regime=bear))
    assert res["size_multiplier"] == D("0.5") and res["signal"].confidence == pytest.approx(0.4)
    short = _throne_signal(direction=Direction.SHORT, stop_loss=110.0, take_profit=80.0)
    assert decide("throne", short, ctx(btc_regime=bear))["size_multiplier"] == 1       # only longs are throttled
    res = decide("throne", context=ctx(box_stress=fresh(stress_bp=100, exercise_style="EUROPEAN"),
                                       bocpd=fresh(state="TRANSITION_WATCH"), conformal=fresh(recommended_size_multiplier="0.5")))
    assert res["size_multiplier"] == D("0.5") * D("0.5")        # box 0.5 x min(bocpd 0.75, conformal 0.5)
    assert res["signal"].confidence == pytest.approx(0.8 * 0.25) and res["signal"].direction == Direction.LONG
    assert res["signal"].take_profit == 120.0 and res["signal"].entry_price == 100.0


def test_throne_pod_ticket_standalone_vs_stacked_federated():
    res = decide("throne", context=ctx())
    t = res["pod_ticket"]
    assert t["pod_mode"] == "STANDALONE" and t["center_book_eligible"] is False and t["veto_bus_member"] is False
    assert t["strategy"] == "strat_1" and t["pod_id"] == "POD_STRAT_1" and t["side"] == 1 and t["symbol"] == "BTC"
    res = decide("throne", context=ctx(pod_mode="STACKED_FEDERATED", pod_id="pod_7"))
    t = res["pod_ticket"]
    assert t["pod_mode"] == "STACKED_FEDERATED" and t["center_book_eligible"] is True and t["pod_id"] == "pod_7"
    assert t["size_multiplier"] == D("1") and t["execution_mode"] == "PAPER_SHADOW_ONLY" and t["live_order_capable"] is False
    res = decide("throne", context=ctx(pod_mode="stacked"))
    assert res["allowed"] is False and "W33_INVALID_POD_MODE" in res["reasons"] and res["signal"] is None


def test_throne_none_invalid_and_exit_signals():
    res = mod("throne").apply_wave33_infra_overlay(None, ctx())
    assert res["allowed"] is False and res["signal"] is None and "W33_NO_SIGNAL" in res["reasons"]
    # a stop on the wrong side of entry makes the Signal itself invalid -> blocked, not "repaired"
    bad_stop = _throne_signal(stop_loss=105.0)
    res = decide("throne", bad_stop, ctx(atr20=2))
    assert res["allowed"] is False and "W33_INVALID_SIGNAL" in res["reasons"]
    for over in (dict(entry_price=0.0), dict(entry_price=float("nan"))):
        res = decide("throne", _throne_signal(**over), ctx())
        assert res["allowed"] is False and "W33_INVALID_SIGNAL" in res["reasons"], over
    sig = _throne_signal()
    res = decide("throne", sig, ctx(reduce_only=True, o4=fresh(symbols=["BTC"]), venue="drift", atr20=float("nan")))
    assert res["allowed"] is True and res["signal"] is sig and res["pod_ticket"] is None   # exits pass through untouched
    res = mod("throne").apply_wave33_infra_overlay(None, ctx(action="FLATTEN"))
    assert res["allowed"] is True and res["risk_reducing"] is True


def test_throne_overlay_through_a_concrete_strategy_matches_the_module_helper():
    strat = _Strat("s1", "Test", "cluster")
    sig = _throne_signal()
    c = ctx(atr20=2.0, pod_mode="STACKED_FEDERATED", o4=fresh(symbols=["ETH"]))
    via_method = strat.apply_wave33_infra_overlay(sig, c)
    via_helper = mod("throne").apply_wave33_infra_overlay(sig, c)
    for k in ("allowed", "size_multiplier", "reasons", "pod_ticket", "components"):
        assert via_method[k] == via_helper[k]
    assert via_method["signal"].stop_loss == via_helper["signal"].stop_loss == 92.0
    blocked = strat.apply_wave33_infra_overlay(sig, ctx(venue="drift"))
    assert blocked["allowed"] is False and blocked["signal"] is None


# ================================================================================================ 13. cross-cutting
def test_combined_overlay_math_compounds_exactly_and_is_deterministic():
    c = ctx(box_stress=fresh(stress_bp="60", exercise_style="EUROPEAN"), bocpd=fresh(state="TRANSITION_WATCH"),
            conformal=fresh(recommended_size_multiplier="0.6"), btc_regime=fresh(btc_close_usd=1, btc_ma200_usd=2),
            atr20="1.0")
    first = decide("throne", context=c)
    second = decide("throne", context=c)
    assert first["size_multiplier"] == D("0.75") * D("0.5") * D("0.6")      # box x btc (long) x min(bocpd, conformal)
    assert first["size_multiplier"] == second["size_multiplier"] == D("0.225")
    assert first["signal"].confidence == second["signal"].confidence


def test_unknown_telemetry_keys_and_extra_context_are_ignored():
    for key in ENGINES:
        res = decide(key, context=ctx(unrelated=fresh(foo=1), another="x", o4=fresh(symbols=[], extra=[1, 2])))
        assert res["allowed"] is True, key


def test_every_upgraded_file_is_lane_a_and_no_lane_b_file_is_involved():
    """Mirrors scripts/check_lane_guard.py: the 13 upgraded modules are Lane A, none is a protected / Lane B path."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("w33c_lane_guard", ROOT / "scripts" / "check_lane_guard.py")
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    for key, name in MODULES.items():
        rel = name.replace(".", "/") + ".py"
        assert (ROOT / rel).is_file(), key
        assert not guard.is_lane_b(rel), f"{rel} is Lane B"
    assert not guard.is_lane_b("tests/test_wave33c_legacy_alpha_micro_options_throne_upgrades.py")
