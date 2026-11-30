"""Wave 37-A: Shizu-Plus alpha lab. Offline, deterministic, no network, no host paths."""
import ast
import importlib
import inspect
import json
import re
import time
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex.trials import REGISTRY_TRIALS

STAMP = 1_790_000_000_000
IDS = (
    "SP01_D1_WICK_ABSORPTION_CONT", "SP02_KAUFMAN_ER_MULTI_HORIZON_TREND", "SP03_NR7_VOL_SQUEEZE_EXPANSION",
    "SP04_MULTI_ASSET_WEEKEND_AND_SESSION_GAP", "SP05_FUNDING_CROWDING_X_WICK_EXHAUSTION",
    "SP06_XS_EFFICIENCY_MOMENTUM_NEUTRAL",
)


@pytest.fixture(scope="module")
def lab():
    return importlib.import_module("apex.shizu_plus_alpha_lab")


@pytest.fixture(scope="module")
def built(lab, tmp_path_factory):
    folder = tmp_path_factory.mktemp("no_real_data")
    started = time.perf_counter()
    snapshot = lab.build_shizu_plus_alpha_snapshot(folder, STAMP)
    return snapshot, folder, time.perf_counter() - started


def _bars(n=70, seed=0, start="2025-01-02"):
    """Flat, event-free D1 bars labelled by close time: no 20-bar extreme is ever pierced, so a crafted
    bar is the only event in the series."""
    close = np.full(n, 100.0)
    open_ = np.full(n, 100.0)
    high = np.full(n, 100.3)
    low = np.full(n, 99.7)
    index = pd.date_range(start, periods=n, freq="D")
    frame = lambda a: pd.DataFrame({"X": a}, index=index)
    return frame(open_), frame(high), frame(low), frame(close), frame(np.zeros(n)), frame(np.ones(n))


# ---------------------------------------------------------------------------
# Snapshot contract
# ---------------------------------------------------------------------------

def test_snapshot_is_deterministic_strict_json_and_viewer_safe(lab, built):
    snapshot, folder, _ = built
    assert snapshot == lab.build_shizu_plus_alpha_snapshot(folder, STAMP)
    text = json.dumps(snapshot, allow_nan=False)
    assert snapshot["schema"] == "apex.shizu_plus_alpha_lab.v1"
    assert snapshot["data_origin"] == "CI_DETERMINISTIC_BENCHMARK"
    assert snapshot["paper_shadow_only"] and snapshot["viewer_safe"] and not snapshot["live_order_capable"]
    assert snapshot["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert len(snapshot["snapshot_sha256"]) == 64
    assert str(folder) not in text
    assert not re.search(r"0x[0-9a-fA-F]{40}", text)
    assert not re.search(r"[A-Za-z]:\\|/Users/|/home/|https?://|secret|password|api[_-]?key", text, re.I)
    assert tuple(r["strategy_id"] for r in snapshot["strategies"]) == IDS


def test_every_strategy_reports_the_required_figures_and_honest_verdicts(lab, built):
    snapshot, _, _ = built
    for row in snapshot["strategies"]:
        for key in ("full_sharpe", "oos_sharpe", "cagr_pct", "max_dd_pct", "trade_count", "corr_to_btc",
                    "cost_stress_2x_sharpe", "lag_1d_sharpe", "stress_2x_lag_1d_sharpe", "dsr", "pbo", "verdict"):
            assert key in row, (row["strategy_id"], key)
        assert row["trade_count"] > 0, row["strategy_id"]
        assert row["daily_returns_compact"], row["strategy_id"]
        assert row["verdict"] in lab.VERDICTS
        assert row["data_provenance"] == "CI_DETERMINISTIC_BENCHMARK"
        assert row["control"]["runs"] == lab.CONTROL_RUNS
        assert row["pbo"] is not None
    assert snapshot["strategies"][3]["lag_gate_basis"] == "lag_4h"
    assert "lag_4h_sharpe" in snapshot["strategies"][3]


def test_combined_portfolio_is_walk_forward_with_full_metrics_and_baseline(built):
    combined = built[0]["combined_shizu_plus_portfolio"]
    assert combined["walk_forward"] is True
    for key in ("full_sharpe", "oos_sharpe", "cagr_pct", "max_dd_pct", "trade_count", "corr_to_btc",
                "cost_stress_2x_sharpe", "lag_1d_sharpe", "verdict", "selection_log", "equal_weight_baseline"):
        assert key in combined
    assert combined["equal_weight_baseline"]["full_sharpe"] is not None
    assert combined["trade_count"] > 0


def test_trial_count_is_registry_plus_six_and_never_a_copy(lab, built):
    assert lab.DSR_TRIALS == REGISTRY_TRIALS + 6 == 326
    summary = built[0]["summary"]
    assert summary["dsr_trials"] == 326 and summary["registry_trials"] == REGISTRY_TRIALS
    assert summary["sealed_data_policy"]["registered_holdouts_opened"] == 0
    assert summary["sealed_data_policy"]["bars_after_cutoff_used"] == 0


def test_fixture_runs_fast_and_causality_proof_passes_with_a_working_negative_control(built):
    snapshot, _, seconds = built
    assert seconds < 10  # the benchmark is about a second; the margin absorbs a loaded CI machine
    proof = snapshot["causality_proof"]
    assert proof["passed"] and proof["negative_control_detected"]
    assert len(proof["prefix_sha256"]) == 64 and len(proof["by_strategy"]) == 6
    assert all(p["passed"] and p["negative_control_detected"] for p in proof["by_strategy"].values())


def test_module_is_offline_paper_only_and_hardcodes_no_host_path(lab):
    source = Path(lab.__file__).read_text(encoding="utf-8")
    imports = [n for n in ast.walk(ast.parse(source)) if isinstance(n, (ast.Import, ast.ImportFrom))]
    names = [getattr(n, "module", None) or a.name for n in imports for a in (n.names if isinstance(n, ast.Import) else [n])]
    assert not any(str(name).startswith("apex.live") for name in names)
    assert not re.search(r"C:\\\\|Users\\\\|/Users/", source)
    assert lab.PAPER_SHADOW_ONLY is True and lab.LIVE_ORDER_CAPABLE is False
    assert lab.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert inspect.signature(lab.build_shizu_plus_alpha_snapshot).parameters["data_dir"].default is None


def test_costs_are_exact_decimals_and_every_leg_pays_at_least_eight_bp_per_side(lab):
    assert lab.COST_MAJOR == Decimal("0.0008") and lab.COST_ALT == Decimal("0.0011")
    for cost in (lab.COST_MAJOR, lab.COST_ALT, lab.COST_WEEKEND_MAJOR, lab.COST_WEEKEND_ALT, lab.COST_WEEKEND_XYZ):
        assert isinstance(cost, Decimal) and cost * 10000 >= 8
    assert lab.TAKER_FEE * 10000 >= 5


# ---------------------------------------------------------------------------
# Execution conventions
# ---------------------------------------------------------------------------

def test_bar_close_fill_pays_costs_funding_and_both_stresses(lab):
    index = pd.date_range("2025-01-02", periods=6, freq="D")
    prices = pd.DataFrame({"A": [100, 110, 121, 121, 121, 121.0]}, index=index)
    targets = pd.DataFrame({"A": [1, 0, 0, 0, 0, 0.0]}, index=index)
    funding = pd.DataFrame({"A": [0, .03, .01, 0, 0, 0.0]}, index=index)
    cost = {"A": 0.0008}
    run = lab._execute(prices, targets, funding, cost)
    # Long filled at the 100 close, earns +10% less the settled 3% funding, exits at 110.
    assert run.net.to_list() == pytest.approx([-.0008, .0692, 0, 0, 0, 0])
    assert run.stress.to_list() == pytest.approx([-.0016, .0684, 0, 0, 0, 0])
    assert run.fills.sum() == 2
    late = lab._execute(prices, targets, funding, cost, lag=1)
    # One day late: fills at 110, earns +10% less 1% funding, exits at 121.
    assert late.net.to_list() == pytest.approx([0, -.0008, .0892, 0, 0, 0])


def test_a_short_receives_positive_funding(lab):
    index = pd.date_range("2025-01-02", periods=3, freq="D")
    prices = pd.DataFrame({"A": [100.0, 100.0, 100.0]}, index=index)
    targets = pd.DataFrame({"A": [-1.0, -1.0, 0.0]}, index=index)
    funding = pd.DataFrame({"A": [0.0, .001, .001]}, index=index)
    run = lab._execute(prices, targets, funding, {"A": 0.0})
    assert run.net.to_list() == pytest.approx([0, .001, .001])


def test_nonfinite_mark_cannot_fill_and_missing_cost_fails_closed(lab):
    index = pd.date_range("2025-01-02", periods=5, freq="D")
    prices = pd.DataFrame({"A": [100, 100, np.inf, 110, 110.0]}, index=index)
    targets = pd.DataFrame({"A": [1, 1, 0, 0, 0.0]}, index=index)
    run = lab._execute(prices, targets, None, {"A": 0.0008})
    # The exit decided on the unobserved row cannot fill there; it fills at the next observed mark (110),
    # and the position earns the whole move across the gap.
    assert run.fills.to_list() == [1, 0, 0, 1, 0]
    assert run.net.to_list() == pytest.approx([-.0008, 0, 0, .1 - .0008, 0])
    with pytest.raises(lab.ShizuPlusError):
        lab._execute(prices, targets, None, {})


def test_unobserved_funding_on_a_held_leg_is_debited_and_counted(lab):
    index = pd.date_range("2025-01-02", periods=4, freq="D")
    prices = pd.DataFrame({"A": [100.0] * 4}, index=index)
    targets = pd.DataFrame({"A": [1, 1, 0, 0.0]}, index=index)
    funding = pd.DataFrame({"A": [np.nan] * 4}, index=index)
    run = lab._execute(prices, targets, funding, {"A": 0.0})
    assert run.funded_missing == 2
    assert run.net.sum() == pytest.approx(-2 * lab.MISSING_FUNDING_DEBIT)


# ---------------------------------------------------------------------------
# Never-tighten-winners ATR stop and sizing
# ---------------------------------------------------------------------------

def test_never_tighten_stop_keeps_a_winner_through_a_calm_pullback(lab):
    index = pd.date_range("2025-01-02", periods=40, freq="D")
    close = pd.DataFrame({"X": np.concatenate([100 + np.arange(20) * 1.0, 119.5 - np.arange(20) * .5])}, index=index)
    atr = pd.DataFrame({"X": np.concatenate([np.full(20, 2.0), np.full(20, .2)])}, index=index)  # volatility collapses
    enter = pd.DataFrame({"X": 0.0}, index=index)
    enter.iloc[15] = 1
    weight = lab._run_trades(close, atr, enter)["X"]
    held = weight[weight != 0]
    # Entry at 115 with ATR 2: distance 4 x 2 = 8 and it can only widen. The best close is 119.5, so the
    # stop is 111.5 however quiet the market becomes; the exit fills on the first close at or below it.
    assert held.index[0] == index[15] and held.index[-1] == index[35]
    assert close["X"].iloc[36] == pytest.approx(111.5) and weight.loc[index[36]] == 0
    # A trail re-measured at the collapsed ATR (4 x 0.2) would have been hit at the first close <= 118.7.
    tight_exit = next(i for i in range(21, 40) if close["X"].iloc[i] <= 119.5 - 4 * .2)
    assert tight_exit == 22 and index[36] > index[tight_exit]


def test_size_risks_two_percent_to_the_stop_is_capped_and_frozen(lab):
    index = pd.date_range("2025-01-02", periods=12, freq="D")
    close = pd.DataFrame({"X": np.linspace(100, 105, 12), "Y": np.linspace(50, 52, 12)}, index=index)
    atr = pd.DataFrame({"X": 2.0, "Y": 0.1}, index=index)
    enter = pd.DataFrame(0.0, index=index, columns=["X", "Y"])
    enter.iloc[2] = 1
    weight = lab._run_trades(close, atr, enter)
    x = weight["X"][weight["X"] != 0]
    assert x.iloc[0] == pytest.approx(.02 * close["X"].iloc[2] / (4 * 2.0))
    assert x.nunique() == 1  # no drift rebalancing: a held position creates no turnover
    assert weight["Y"].abs().max() == pytest.approx(lab.NAME_CAP)  # a tiny ATR would be a huge size; the cap binds


def test_gross_cap_refuses_an_entry_instead_of_breaching_it(lab):
    index = pd.date_range("2025-01-02", periods=8, freq="D")
    names = [f"N{i}" for i in range(12)]
    close = pd.DataFrame(100.0, index=index, columns=names)
    atr = pd.DataFrame(1.0, index=index, columns=names)  # 4 ATR = 4%, size = 35% cap each
    enter = pd.DataFrame(0.0, index=index, columns=names)
    enter.iloc[1] = 1
    weight = lab._run_trades(close, atr, enter)
    assert weight.abs().sum(axis=1).max() <= lab.GROSS_CAP + 1e-9
    assert (weight.iloc[-1] != 0).sum() == 5  # 5 x 0.35 = 1.75 fits, a sixth would reach 2.1


# ---------------------------------------------------------------------------
# The six signals on crafted bars
# ---------------------------------------------------------------------------

def test_sp01_absorbed_low_break_continues_short_for_five_bars_and_needs_confirmation(lab):
    o, h, l, c, v, e = _bars(60)
    bar = 40
    # Pierces the prior 20-bar low (99.7) with a long lower wick and closes back inside the range.
    o.iloc[bar, 0], h.iloc[bar, 0], l.iloc[bar, 0], c.iloc[bar, 0] = 100.0, 100.2, 95.0, 99.8
    weight = lab.sp01_wick_absorption(c, o, h, l, v, e)["X"]
    assert (weight.iloc[bar:bar + 5] < 0).all()  # Shizu continuation: short after an absorbed low break
    assert weight.iloc[bar + 5] == 0 and weight.iloc[bar - 1] == 0
    atr = lab._atr(h, l, c).iloc[bar, 0]
    assert weight.iloc[bar] == pytest.approx(-min(lab.NAME_CAP, .02 * 99.8 / (4 * atr)))
    # The same pierce on a bar narrower than the prior ATR14 is not confirmed.
    o2, h2, l2, c2, v2, e2 = _bars(60)
    o2.iloc[bar, 0], h2.iloc[bar, 0], l2.iloc[bar, 0], c2.iloc[bar, 0] = 99.7, 99.74, 99.65, 99.72
    assert (lab.sp01_wick_absorption(c2, o2, h2, l2, v2, e2)["X"] == 0).all()
    # A pierce whose wick is not the dominant part of the bar is not confirmed either.
    o3, h3, l3, c3, v3, e3 = _bars(60)
    o3.iloc[bar, 0], h3.iloc[bar, 0], l3.iloc[bar, 0], c3.iloc[bar, 0] = 96.0, 100.2, 95.0, 99.8
    assert (lab.sp01_wick_absorption(c3, o3, h3, l3, v3, e3)["X"] == 0).all()


def test_sp01_absorbed_high_break_continues_long(lab):
    o, h, l, c, v, e = _bars(60)
    bar = 40
    o.iloc[bar, 0], h.iloc[bar, 0], l.iloc[bar, 0], c.iloc[bar, 0] = 100.0, 105.0, 99.8, 100.2
    weight = lab.sp01_wick_absorption(c, o, h, l, v, e)["X"]
    assert (weight.iloc[bar:bar + 5] > 0).all() and weight.iloc[bar + 5] == 0


def test_sp01_volume_confirmation_applies_only_when_volume_is_observed(lab):
    o, h, l, c, v, e = _bars(60)
    bar = 40
    o.iloc[bar, 0], h.iloc[bar, 0], l.iloc[bar, 0], c.iloc[bar, 0] = 100.0, 100.2, 95.0, 99.8
    v.iloc[:, 0] = 100.0  # observed volume; the event bar is quieter than its trailing median
    v.iloc[bar, 0] = 10.0
    assert lab.sp01_wick_absorption(c, o, h, l, v, e)["X"].eq(0).all()
    v.iloc[bar, 0] = 500.0
    assert (lab.sp01_wick_absorption(c, o, h, l, v, e)["X"].iloc[bar:bar + 5] < 0).all()


def test_sp02_holds_risk_only_while_efficient_and_skips_chop(lab):
    index = pd.date_range("2025-01-02", periods=90, freq="D")
    trend = pd.DataFrame({"X": 100 + np.arange(90) * 1.0}, index=index)
    chop = pd.DataFrame({"X": 100 + (np.arange(90) % 2) * 1.0}, index=index)
    ones = pd.DataFrame({"X": 1.0}, index=index)
    held = lab.sp02_efficiency_trend(trend, trend + .5, trend - .5, ones)["X"]
    assert held.iloc[:14].eq(0).all() and (held.iloc[14:] > 0).all()  # two of three horizons agree at bar 14
    assert lab.sp02_efficiency_trend(chop, chop + .5, chop - .5, ones)["X"].eq(0).all()
    down = lab.sp02_efficiency_trend(300 - trend, 300 - trend + .5, 300 - trend - .5, ones)["X"]
    assert (down.iloc[14:] < 0).all()


def test_sp03_needs_a_squeeze_setup_and_a_closing_breakout_within_three_bars(lab):
    n = 80
    index = pd.date_range("2025-01-02", periods=n, freq="D")
    rng_ = np.full(n, 4.0)
    rng_[50:57] = [1.4, 1.2, 1.0, .9, .8, .7, .5]  # the narrowest of seven is the last, in a squeezed stretch
    close = np.full(n, 100.0)
    high = close + rng_ / 2
    low = close - rng_ / 2

    def run(breakout_bar):
        c, h, l = close.copy(), high.copy(), low.copy()
        c[breakout_bar], h[breakout_bar], l[breakout_bar] = 103.0, 104.0, 99.0  # closes above the setup high, wide range
        frame = lambda a: pd.DataFrame({"X": a}, index=index)
        return lab.sp03_nr7_squeeze(frame(c), frame(h), frame(l), frame(np.ones(n)))["X"]

    assert run(58).iloc[58] > 0  # two bars after the setup bar (index 56)
    assert run(62).eq(0).all()  # a fourth bar later the setup has expired


def test_sp05_needs_crowded_funding_and_an_exhaustion_wick_together(lab):
    n = 150
    index = pd.date_range("2025-01-02", periods=n, freq="D")
    rng = np.random.default_rng(5)
    funding = pd.DataFrame({"X": 1e-4 + 2e-5 * rng.normal(0, 1.0, n)}, index=index)
    funding.iloc[120:123] = 6e-4  # three crowded days
    bar = 122
    o, h, l, c, v, e = _bars(n)
    o.iloc[bar, 0], c.iloc[bar, 0], h.iloc[bar, 0], l.iloc[bar, 0] = 100.0, 99.4, 104.0, 99.2  # long upper wick, weak close
    short = lab.sp05_funding_wick(c, o, h, l, funding, e)["X"]
    # Short from the confirmation bar; it leaves when the 3-day funding z-score falls back inside 0.5.
    assert (short.iloc[bar:bar + 3] < 0).all() and short.iloc[bar + 3] == 0 and short.iloc[bar - 1] == 0
    persistent = funding.copy()
    persistent.iloc[120:145] = 6e-4
    held = lab.sp05_funding_wick(c, o, h, l, persistent, e)["X"]
    # The wick confirmation lasts two bars, so the second qualifying bar re-arms the clock: 7 bars after bar+1.
    assert (held.iloc[bar:bar + 8] < 0).all() and held.iloc[bar + 8] == 0
    calm = funding.copy()
    calm.iloc[120:123] = 1e-4
    assert lab.sp05_funding_wick(c, o, h, l, calm, e)["X"].eq(0).all()  # a wick without crowding
    o2, h2, l2, c2, v2, e2 = _bars(n)
    assert lab.sp05_funding_wick(c2, o2, h2, l2, funding, e2)["X"].eq(0).all()  # crowding without a wick
    mirror = funding.copy()
    mirror.iloc[120:123] = -4e-4
    o3, h3, l3, c3, v3, e3 = _bars(n)
    o3.iloc[bar, 0], c3.iloc[bar, 0], h3.iloc[bar, 0], l3.iloc[bar, 0] = 100.0, 100.6, 100.8, 96.0  # long lower wick
    assert (lab.sp05_funding_wick(c3, o3, h3, l3, mirror, e3)["X"].iloc[bar:bar + 2] > 0).all()


def _xs_panel(n=420, names=18, seed=11):
    rng = np.random.default_rng(seed)
    index = pd.date_range("2024-01-02", periods=n, freq="D")
    market = rng.normal(.0004, .02, n)
    beta = rng.uniform(.6, 1.4, names)
    drift = rng.normal(0, .0012, names)  # persistent winners and losers
    ret = market[:, None] * beta + drift + rng.normal(0, .015, (n, names))
    columns = ["BTC"] + [f"C{i}" for i in range(1, names)]
    return pd.DataFrame(100 * np.exp(np.cumsum(ret, axis=0)), index=index, columns=columns)


def test_sp06_is_market_neutral_and_the_deadband_cuts_turnover(lab, monkeypatch):
    close = _xs_panel()
    ones = pd.DataFrame(1.0, index=close.index, columns=close.columns)
    weight = lab.sp06_xs_efficiency(close, ones)
    assert weight.iloc[:91].abs().sum().sum() == 0  # no measurable BTC beta yet: nothing can be hedged or traded
    assert weight.iloc[91:].abs().sum().sum() > 0
    book = weight.iloc[200:]
    assert abs(book.sum(axis=1).mean()) < .12
    pnl = (book.shift().fillna(0) * close.pct_change().loc[book.index]).sum(axis=1)
    btc = close["BTC"].pct_change().loc[book.index]
    beta = np.cov(pnl, btc)[0, 1] / btc.var()
    assert abs(beta) < .2
    turnover = weight.diff().abs().sum().sum()
    monkeypatch.setattr(lab, "XS_EXIT_HI", lab.XS_ENTER_HI)
    monkeypatch.setattr(lab, "XS_EXIT_LO", lab.XS_ENTER_LO)
    assert lab.sp06_xs_efficiency(close, ones).diff().abs().sum().sum() > turnover


def test_sp06_is_flat_when_fewer_than_twelve_names_are_eligible(lab):
    close = _xs_panel(names=18)
    live = pd.DataFrame(1.0, index=close.index, columns=close.columns)
    live.iloc[:, 11:] = 0.0  # only eleven names eligible
    assert lab.sp06_xs_efficiency(close, live).abs().sum().sum() == 0


# ---------------------------------------------------------------------------
# SP04 weekend timing (hand-checked to the basis point)
# ---------------------------------------------------------------------------

def _weekend_series(sat, ref, sunday, monday, exit_price, days=90, seed=1):
    rng = np.random.default_rng(seed)
    close_times = pd.date_range("2025-01-01 01:00", periods=24 * days, freq="h")
    price = pd.Series(100 * np.exp(np.cumsum(rng.normal(0, .002, len(close_times)))), index=close_times)
    price.loc[sat] = ref
    price.loc[sat + pd.Timedelta(hours=44)] = sunday
    price.loc[sat + pd.Timedelta(hours=48)] = monday
    price.loc[sat + pd.Timedelta(hours=52)] = exit_price
    prints = pd.Series(1e-5, index=pd.date_range("2025-01-01 01:00:00.040", periods=24 * days, freq="h"))
    return price, prints


def test_sp04_fades_a_one_percent_weekend_move_from_sunday_2000_to_monday_0400(lab):
    sat = pd.Timestamp("2025-02-15")
    assert sat.day_name() == "Saturday"
    price, prints = _weekend_series(sat, 100.0, 103.0, 102.0, 101.0)
    market = lab._weekend_market({"BIN:T": lab.Instrument(price, prints, None, .0017, "unit")}, 0)
    target = market.signal(market.close, **market.inputs)
    entry = sat + pd.Timedelta(hours=44)
    assert entry.day_name() == "Sunday" and entry.hour == 20
    assert target.loc[entry, "BIN:T"] == pytest.approx(-1.0)  # fade the rise; one unit of capital
    assert target.loc[entry + pd.Timedelta(hours=4), "BIN:T"] == pytest.approx(-1.0)
    assert target.loc[entry + pd.Timedelta(hours=8), "BIN:T"] == 0  # Monday 04:00 flat
    run = lab._execute(market.close, target, market.funding, market.costs, market.missing_debit)
    got = run.net.loc[entry:entry + pd.Timedelta(hours=8)].to_list()
    assert got == pytest.approx([-.0017, -(102 / 103 - 1) + 4e-5, -(101 / 102 - 1) + 4e-5 - .0017])


def test_sp04_ignores_a_half_percent_move_and_lag_tables_keep_the_signal(lab):
    sat = pd.Timestamp("2025-02-15")
    price, prints = _weekend_series(sat, 100.0, 100.5, 100.4, 100.3)
    ins = {"BIN:T": lab.Instrument(price, prints, None, .0017, "unit")}
    market = lab._weekend_market(ins, 0)
    entry = sat + pd.Timedelta(hours=44)
    assert market.signal(market.close, **market.inputs).loc[entry, "BIN:T"] == 0  # 0.5% is below the 1% threshold
    price, prints = _weekend_series(sat, 100.0, 103.0, 102.0, 101.0)
    ins = {"BIN:T": lab.Instrument(price, prints, None, .0017, "unit")}
    late = lab._weekend_market(ins, 24)
    target = late.signal(late.close, **late.inputs)
    assert target.loc[entry + pd.Timedelta(hours=24), "BIN:T"] == pytest.approx(-1.0)  # Monday 20:00, same signal
    assert entry not in target.index  # nothing is filled at the original Sunday 20:00


# ---------------------------------------------------------------------------
# Loaders: sealed windows, closed bars, non-finite inputs
# ---------------------------------------------------------------------------

def _write_d1(root, coin, labels, seed):
    pytest.importorskip("pyarrow")
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0, .02, len(labels))))
    frame = pd.DataFrame({"o": close, "h": close * 1.01, "l": close * .99, "c": close, "v": 1.0}, index=labels)
    (root / "hl" / "d1").mkdir(parents=True, exist_ok=True)
    frame.to_parquet(root / "hl" / "d1" / f"{coin}.parquet")


def test_loaders_drop_sealed_bars_and_the_still_forming_bar(lab, tmp_path):
    labels = pd.date_range("2026-05-01", "2026-10-31", freq="D")
    for i, coin in enumerate(("BTC", "ETH", "SOL")):
        _write_d1(tmp_path, coin, labels, i)
    data = lab._load_daily(tmp_path, lab.SEALED_START)
    assert data.close.index.max() == pd.Timestamp("2026-09-01")  # the 2026-08-31 bar, closed at 00:00 on the 1st
    assert data.close.index.max() <= lab.SEALED_START
    earlier = lab._load_daily(tmp_path, pd.Timestamp("2026-06-10 12:00"))
    assert earlier.close.index.max() == pd.Timestamp("2026-06-10")  # the bar labelled the 10th is still forming


def test_partial_real_data_is_tagged_real_and_never_filled_with_fixture_prices(lab, tmp_path):
    labels = pd.date_range("2026-05-01", "2026-10-31", freq="D")
    _write_d1(tmp_path, "BTC", labels, 1)  # one coin only: below the minimum universe
    snapshot = lab.build_shizu_plus_alpha_snapshot(tmp_path, STAMP)
    assert snapshot["data_origin"] == "LOCAL_REAL_PARQUET"
    assert all(r["verdict"] == "INSUFFICIENT_REAL_BARS" and r["trade_count"] == 0 for r in snapshot["strategies"])
    assert all(r["data_provenance"] == "LOCAL_REAL_PARQUET" for r in snapshot["strategies"])
    assert snapshot["combined_shizu_plus_portfolio"]["verdict"] == "INSUFFICIENT_REAL_BARS"
    assert json.dumps(snapshot, allow_nan=False)


def test_real_data_snapshot_never_uses_a_bar_after_the_sealed_cutoff(lab, tmp_path):
    labels = pd.date_range("2025-06-01", "2026-10-31", freq="D")
    for i, coin in enumerate(("BTC", "ETH", "SOL", "BNB")):
        _write_d1(tmp_path, coin, labels, i)
    snapshot = lab.build_shizu_plus_alpha_snapshot(tmp_path, 1_795_000_000_000)
    assert snapshot["summary"]["data_coverage"]["daily_last_bar_utc"] <= "2026-09-01T00:00:00Z"
    for row in snapshot["strategies"]:
        assert row["end_utc"] is None or row["end_utc"] <= "2026-09-01T00:00:00Z"


def test_xyz_bars_in_the_registered_holdout_are_dropped_at_the_file_boundary(lab, tmp_path):
    pytest.importorskip("pyarrow")
    folder = tmp_path / "hl" / "xyz" / "h4"
    folder.mkdir(parents=True)
    labels = pd.date_range("2026-05-01", "2026-09-20", freq="4h")
    close = 100 + np.arange(len(labels)) * .01
    pd.DataFrame({"o": close, "h": close + 1, "l": close - 1, "c": close, "v": 5.0}, index=labels).to_parquet(
        folder / "xyz_TEST.parquet")
    instruments, info = lab._load_instruments(tmp_path, lab.SEALED_START)
    assert instruments["XYZ:TEST"].price.index.max() <= lab.XYZ_SEALED_START
    assert info["xyz_sealed_bars_dropped"] > 0


def test_nonfinite_and_impossible_values_become_gaps_not_prices(lab, tmp_path):
    pytest.importorskip("pyarrow")
    index = pd.date_range("2025-01-01", periods=4, freq="D")
    frame = pd.DataFrame({"o": [10, 10, 10, 10.0], "h": [11, 9, 11, np.inf], "l": [9, 9.5, 9, 9.0],
                          "c": [10, 10, np.nan, 10.0], "v": [1, 1, 1, -5.0]}, index=index)
    path = tmp_path / "BAD.parquet"
    frame.to_parquet(path)
    data = lab._read_ohlcv(path, pd.Timestamp("2025-02-01"), lab.DAY)
    assert data["close"].isna().to_list() == [False, True, True, True]  # h<l, NaN close and inf high are all refused
    assert data["volume"].iloc[3] == 0
    rates = pd.DataFrame({"rate": [1e-4, np.inf, np.nan, 2e-4]}, index=index)
    rates.to_parquet(tmp_path / "rate.parquet")
    kept = lab._read(tmp_path / "rate.parquet", ("rate",), pd.Timestamp("2025-02-01"))["rate"]
    assert kept.dropna().to_list() == [1e-4, 2e-4]


def test_daily_funding_belongs_to_the_day_it_closes_and_needs_enough_prints(lab):
    stamps = pd.DatetimeIndex(["2025-01-01 00:00:00.008", "2025-01-01 08:00:00.003", "2025-01-01 16:00:00.001",
                               "2025-01-02 00:00:00.004"])
    cash = lab._daily_cash(pd.Series(.0001, index=stamps), 2)
    # The midnight print settles the day that just ended: Jan 1 00:00 closes Dec 31, Jan 2 00:00 closes Jan 1.
    assert cash.loc[pd.Timestamp("2025-01-02")] == pytest.approx(.0003)
    assert pd.isna(cash.loc[pd.Timestamp("2025-01-01")])  # one print is not a full day
    assert lab._daily_cash(pd.Series(.0001, index=stamps[:1]), 2).dropna().empty


def test_window_sums_give_a_boundary_print_to_the_window_before_it(lab):
    prints = pd.Series([1.0, 2.0], index=pd.DatetimeIndex(["2025-01-01 00:00:00.008", "2025-01-01 04:00:00.500"]))
    left = pd.DatetimeIndex(["2024-12-31 20:00"])
    mid = pd.DatetimeIndex(["2025-01-01 00:00"])
    right = pd.DatetimeIndex(["2025-01-01 04:00"])
    assert lab._window_sums(prints, left, mid)[0][0] == 1.0
    assert lab._window_sums(prints, mid, right)[0][0] == 2.0


# ---------------------------------------------------------------------------
# Causality, verdicts, PBO, walk-forward
# ---------------------------------------------------------------------------

def test_every_signal_ignores_the_future(lab):
    daily, instruments = lab._fixture()
    for sleeve in lab._build_sleeves(daily, instruments, ["fixture"]):
        market = sleeve.market
        target = market.signal(market.close, **market.inputs).reindex_like(market.close)
        cut = len(target) * 2 // 3
        scale = lambda f: pd.concat([f.iloc[:cut], f.iloc[cut:] * 1.7])
        changed = market.signal(scale(market.close), **{k: scale(v) for k, v in market.inputs.items()
                                                       if k not in ("phase", "eligible")},
                                **{k: v for k, v in market.inputs.items() if k in ("phase", "eligible")})
        assert lab._frame_digest(changed.reindex_like(target).iloc[:cut]) == lab._frame_digest(target.iloc[:cut])


def test_a_leaky_signal_is_caught_by_the_proof(lab):
    daily, _ = lab._fixture()
    close = daily.close.iloc[:300, :4]
    leaky = lambda c, **_: (c.shift(-1) / c - 1).fillna(0)
    market = lab.Market(close, leaky, {}, None, {})
    proof = lab._prove(market, leaky(close))
    assert proof["passed"] is False and proof["negative_control_detected"] is True


def test_verdict_ladder_never_flatters(lab):
    good = {"full_sharpe": 1.2, "oos_sharpe": .9, "is_sharpe": 1.4, "dsr": .95, "profit_factor": 1.4}
    stress = {"2x cost": .8, "lag_1d": .7}
    assert lab._verdict(good, True, 300, 0, True, .3, stress)[0] == "PASS_STRONG_ALPHA"
    assert lab._verdict({**good, "dsr": .2}, True, 300, 0, True, .3, stress)[0] == "PROMISING_POSITIVE_OOS"
    assert lab._verdict({**good, "oos_sharpe": .3}, True, 300, 0, True, .3, stress)[0] == "BORDERLINE_SHADOW"
    assert lab._verdict(good, True, 300, 0, True, 1.5, stress)[0] == "BORDERLINE_SHADOW"  # does not beat its control
    assert lab._verdict(good, True, 300, 0.02, True, .3, stress)[0] == "BORDERLINE_SHADOW"  # funding gaps
    assert lab._verdict(good, True, 300, 0, True, .3, {"2x cost": -.1, "lag_1d": .7})[0] == "FAIL_STRESS_FRAGILE"
    assert lab._verdict(good, True, 300, 0, True, .3, {"2x cost": .5, "lag_1d": None})[0] == "FAIL_STRESS_FRAGILE"
    assert lab._verdict({**good, "oos_sharpe": -.1}, True, 300, 0, True, .3, stress)[0] == "FAIL_NEGATIVE_OR_COST_DRAG"
    assert lab._verdict(good, True, 300, 0, False, .3, stress)[0] == "FAIL_NEGATIVE_OR_COST_DRAG"
    assert lab._verdict(good, False, 300, 0, True, .3, stress)[0] == "INSUFFICIENT_REAL_BARS"


def test_pbo_is_high_for_noise_and_low_when_one_sleeve_truly_dominates(lab):
    rng = np.random.default_rng(3)
    noise = pd.DataFrame(rng.normal(0, .01, (480, 6)))
    assert .3 <= lab._suite_pbo(noise)["probability"] <= .8
    edge = noise.copy()
    edge[0] += .004
    assert lab._suite_pbo(edge)["probability"] < .2
    assert lab._suite_pbo(noise.iloc[:50]) is None


def test_deflated_sharpe_uses_the_firm_trial_count(lab):
    rng = np.random.default_rng(4)
    series = pd.Series(rng.normal(.0008, .01, 800), index=pd.date_range("2022-01-01", periods=800))
    metrics = lab._metrics(series, series * 0)
    from apex.backtest.metrics import deflated_sharpe
    assert metrics["dsr"] == pytest.approx(round(deflated_sharpe(series, 326, lab.FIRM_VAR_SR), 6), abs=1e-6)


def test_walk_forward_selection_uses_only_data_that_existed_then(lab):
    rng = np.random.default_rng(8)
    days = pd.date_range("2022-01-01", periods=900)
    good = pd.Series(rng.normal(.0010, .01, 900), index=days)
    bad = pd.Series(rng.normal(-.0010, .01, 900), index=days)
    fills = {n: pd.Series(1, index=days) for n in ("G", "B")}

    def run(g, b):
        streams = {"G": {"base": g, "stress_2x": g, "lag_1d": g, "lag_1d_2x": g},
                   "B": {"base": b, "stress_2x": b, "lag_1d": b, "lag_1d_2x": b}}
        return lab._walk_forward(streams, fills, days[-1])

    out, equal, trades, log = run(good, bad)
    assert log[-1]["selected"] == ["G"] and trades > 0
    # Rewrite the final 120 days of both sleeves; nothing earlier than the month they affect may change.
    changed_g, changed_b = good.copy(), bad.copy()
    changed_g.iloc[-120:] = -.02
    changed_b.iloc[-120:] = .02
    out2, _, _, log2 = run(changed_g, changed_b)
    cut = days[-120] - pd.Timedelta(days=45)
    pd.testing.assert_series_equal(out["base"].loc[:cut], out2["base"].loc[:cut])
    assert [m for m in log if m["month"] < "2024-04"] == [m for m in log2 if m["month"] < "2024-04"]


def test_control_is_deterministic_and_shifts_positions_not_returns(lab):
    daily, instruments = lab._fixture()
    sleeve = lab._build_sleeves(daily, instruments, ["fixture"])[1]
    market = sleeve.market
    target = market.signal(market.close, **market.inputs).reindex_like(market.close)
    run = lab._execute(market.close, target, market.funding, market.costs)
    start = lab._eval_start(market)
    first = lab._control(run, market, start)
    assert first == lab._control(run, market, start)
    assert first["runs"] == lab.CONTROL_RUNS and first["p95_sharpe"] is not None


def test_venue_breakdown_is_descriptive_and_flagged_not_used_in_verdicts(built):
    row = built[0]["strategies"][3]
    info = row["observations"]["by_venue_group"]
    assert info["descriptive_post_hoc"] is True and info["used_in_verdict"] is False
    assert info["groups"]
