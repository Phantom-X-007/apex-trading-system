"""roc_reset (V1) and buy_the_breakers (the inverse of shock_cross, HL_EDGE 141) on made-up data only.

roc_reset: the indicator math, the volatility-unit thresholds, every entry condition and exit trigger, sizing to the book's vol target with
its caps, the open-fill accounting, costs and funding, the one-bar-late and double-cost stresses, the spell-matched random-date control,
the prefix_sha256 causality proof (and that it catches a leak), the pass bars, and fail-closed validation.
buy_the_breakers: weights exactly -1 x 141's, gross and funding flipped and the cost unchanged, the maker sensitivity, 141's controls on
the inverse, 141's holdout bar unchanged, the causality proof, the offline archive reader, and the holdout opened once only.
Both: paper/shadow flags, and no network, live-order or key import.
"""
import ast
import io
import json
import math
import subprocess
import sys
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import buy_the_breakers as bb
from apex import roc_reset as rr
from apex import shock_cross as sc

ROOT = Path(__file__).resolve().parents[1]
HOUR = pd.Timedelta(hours=1)
MODULES = (ROOT / "apex" / "roc_reset.py", ROOT / "apex" / "buy_the_breakers.py")


# ================================================================================================ shared: flags and imports
@pytest.mark.parametrize("mod", [rr, bb])
def test_module_is_paper_shadow_only_and_cannot_send_orders(mod):
    assert mod.PAPER_SHADOW_ONLY is True
    assert mod.LIVE_ORDER_CAPABLE is False
    assert mod.EXECUTION_MODE == "PAPER_SHADOW_ONLY"


BANNED = ("requests", "urllib", "http", "socket", "httpx", "aiohttp", "websocket", "websockets", "ccxt", "web3", "eth_account", "keyring",
          "paramiko", "smtplib", "ftplib", "apex.live", "apex.desk.execution", "apex.hl_data", "apex.listing_long", "apex.http_keepalive",
          "apex.ratelimit", "apex.app.controls", "apex.fund.ledger")


def _imports(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                base = "apex" + ("." + base if base else "")
            out.append(base)
            out += [f"{base}.{a.name}" for a in node.names]
    return out


@pytest.mark.parametrize("path", MODULES, ids=lambda p: p.name)
def test_no_network_live_order_or_key_import_anywhere_in_the_source(path):
    for name in _imports(path):
        assert not any(name == b or name.startswith(b + ".") for b in BANNED), f"{path.name} imports {name}"
    text = path.read_text(encoding="utf-8")
    for s in ("run.ps1", "state/mainnet", "state/testnet", ".key\"", "private_key", "secret"):
        assert s not in text, f"{path.name} mentions {s}"


def test_importing_both_modules_adds_no_network_or_live_module():
    """Measured against `import apex` alone: the package's own __init__ (apex/netfix.py's DNS fallback) loads http.client for every module."""
    code = ("import sys, apex; base = set(sys.modules); import apex.roc_reset, apex.buy_the_breakers; new = set(sys.modules) - base; "
            "bad = sorted(m for m in new if m.split('.')[0] in ('requests', 'urllib3', 'http', 'socket', 'websocket', 'websockets', 'ccxt', "
            "'web3', 'aiohttp', 'httpx') or m.startswith('apex.live') or m in ('apex.hl_data', 'apex.listing_long', 'apex.ratelimit', "
            "'apex.http_keepalive')); print(','.join(bad))")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-500:]
    assert out.stdout.strip() == ""


# ================================================================================================ roc_reset: helpers
def make(C: pd.DataFrame, O=None, H=None, L=None, elig=None, cost=7.0, fund=0.0, market=rr.CRYPTO, fund_doubles=False) -> rr.Panel:
    O = C.shift(1).fillna(C) if O is None else O
    H = np.maximum(C, O) * 1.01 if H is None else H
    L = np.minimum(C, O) * 0.99 if L is None else L
    elig = C.notna() if elig is None else elig
    cost = pd.DataFrame(cost, index=C.index, columns=C.columns) if np.isscalar(cost) else cost
    fund = pd.DataFrame(fund, index=C.index, columns=C.columns) if np.isscalar(fund) else fund
    return rr.make_panel(O, H, L, C, elig, cost, fund, market, fund_doubles)


def walk(T=800, N=4, drift=0.002, vol=0.02, seed=5, start="2020-01-01"):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=T, freq="D")
    return pd.DataFrame({f"X{i}": 100 * np.exp(drift * np.arange(T) + np.cumsum(rng.normal(0, vol, T))) for i in range(N)}, index=idx)


def flat_features(T, N=1, **over):
    f = {"roc": np.zeros((T, N)), "peak": np.zeros((T, N)), "ma": np.full((T, N), 90.0), "slope": np.full((T, N), 0.01),
         "atr": np.ones((T, N)), "k": np.ones((T, N)), "ret0": np.zeros((T, N)), "vol": np.full((T, N), 0.01)}
    for k, v in over.items():
        f[k] = v
    return f


def one(T=12, close=100.0):
    idx = pd.date_range("2021-01-01", periods=T, freq="D")
    return make(pd.DataFrame({"A": np.full(T, close)}, index=idx))


def entered_at_0(T=12, **over):
    """Features under which the rule enters at row 0 only (the peak is there only)."""
    peak = np.zeros((T, 1))
    peak[0] = 0.5
    return flat_features(T, peak=peak, **over)


CELL = rr.Cell(0.10, 0.02, None)
TRAIL = rr.Cell(0.10, 0.02, 3.0)


# ================================================================================================ roc_reset: constants
def test_constants_are_the_registrations():
    assert rr.SIGMA_REF == pytest.approx(0.16 * math.sqrt(50 / 252)) and round(rr.SIGMA_REF, 6) == 0.07127
    assert (rr.ROC_N, rr.PEAK_N, rr.MA_N, rr.SLOPE_N, rr.ATR_N, rr.MAX_HOLD) == (50, 60, 200, 20, 20, 63)
    assert rr.STOP_ROC == 0.10 and rr.GRID_PEAK == (0.10, 0.20) and rr.GRID_BAND == (0.02, 0.05) and rr.GRID_TRAIL == (3.0, None)
    assert len(rr.GRID) == 8 and len({c.key for c in rr.GRID}) == 8
    assert (rr.TARGET_VOL, rr.COV_N, rr.CAP, rr.GROSS_MAX) == (0.10, 90, 0.50, 2.0)
    assert (rr.DEV_SHARPE, rr.HOLD_SHARPE, rr.MAX_DD, rr.MIN_TRADES, rr.CONTROL_DRAWS, rr.SEED) == (0.75, 0.5, 0.25, 100, 100, 20261129)
    assert rr.CRYPTO.dev == ("2022-03-01", "2024-12-31") and rr.CRYPTO.hold == ("2025-01-01", "2026-09-30")
    assert rr.ETF.dev == ("2007-01-03", "2018-12-31") and rr.ETF.hold == ("2019-01-01", "2026-09-30")
    assert (rr.CRYPTO.year, rr.CRYPTO.year_min, rr.ETF.year, rr.ETF.year_min) == (365, 183, 252, 126)


def test_cost_and_statistics_constants_are_the_repos_own():
    from apex import hl_edge, hl_more
    assert rr.PERP_TAKER_BP == hl_edge.PERP_TAKER_BP == 4.5
    assert rr.FIRM_SR_SD == hl_edge.FIRM_SR_SD
    assert rr.ETF_SIDE_BP == hl_more.ETF_SIDE_BP and rr.ETF_FUNDING == hl_more.ETF_FUNDING
    from apex import hl_multi
    assert rr.CRYPTO.dev == (hl_multi.DEV_START, hl_multi.DEV_END) and rr.CRYPTO.hold == (hl_multi.HOLD_START, hl_multi.HOLD_END)
    assert rr.ETF.dev == hl_more.ETF_DEV and rr.ETF.hold == hl_more.ETF_HOLD


def test_lab_coins_are_estate_shadows():
    tree = ast.parse((ROOT / "apex" / "fund" / "estate_shadow.py").read_text(encoding="utf-8"))
    vals = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) and node.targets[0].id in ("BREADTH", "LAB_COINS"):
            if isinstance(node.value, ast.BinOp):
                vals[node.targets[0].id] = vals["BREADTH"] + ast.literal_eval(node.value.right)
            else:
                vals[node.targets[0].id] = ast.literal_eval(node.value)
    assert rr.LAB_COINS == vals["LAB_COINS"]


def test_slippage_tiers_follow_hl_multi_on_the_volume_rank():
    rank = pd.DataFrame({"a": [1.0, 20, 21, 50, 51, np.nan]})
    assert rr.slip_bp_from_rank(rank)["a"].tolist() == [2.0, 2.0, 5.0, 5.0, 10.0, 10.0]


# ================================================================================================ roc_reset: features
def test_roc50_is_close_over_close_50_bars_back_minus_one():
    C = walk(T=120, N=1)
    p = make(C)
    f = rr.features(p)
    assert np.isnan(f["roc"][49, 0])
    assert f["roc"][80, 0] == pytest.approx(C.iloc[80, 0] / C.iloc[30, 0] - 1)


def test_roc_peak_is_the_max_of_the_last_60_and_needs_all_60():
    C = walk(T=200, N=1)
    f = rr.features(make(C))
    roc = C.iloc[:, 0] / C.iloc[:, 0].shift(50) - 1
    assert np.isnan(f["peak"][108, 0])                                              # rows 50..108 are 59 values
    assert f["peak"][150, 0] == pytest.approx(roc.iloc[91:151].max())


def test_ma200_and_its_20_bar_slope():
    C = walk(T=260, N=1)
    f = rr.features(make(C))
    assert np.isnan(f["ma"][198, 0])
    ma = C.iloc[:, 0].rolling(200).mean()
    assert f["ma"][240, 0] == pytest.approx(ma.iloc[240])
    assert f["slope"][240, 0] == pytest.approx(ma.iloc[240] / ma.iloc[220] - 1)
    assert np.isnan(f["slope"][218, 0])


def test_atr20_is_the_mean_true_range_with_gaps_to_the_previous_close():
    idx = pd.date_range("2021-01-01", periods=30, freq="D")
    C = pd.DataFrame({"A": np.full(30, 100.0)}, index=idx)
    H = C + 1.0
    L = C - 1.0
    H.iloc[25, 0] = 110.0                                                            # a gap up: true range 10 against the close 100
    f = rr.features(make(C, O=C, H=H, L=L))
    assert f["atr"][24, 0] == pytest.approx(2.0)
    assert f["atr"][25, 0] == pytest.approx((19 * 2.0 + 11.0) / 20)                  # high-low = 11 at row 25
    assert np.isnan(f["atr"][18, 0])


def test_sigma_roc_is_the_trailing_year_and_needs_half_of_it():
    C = walk(T=700, N=1, vol=0.03)
    for m in (rr.CRYPTO, rr.ETF):
        f = rr.features(make(C, market=m))
        roc = C.iloc[:, 0] / C.iloc[:, 0].shift(50) - 1
        first = 50 + m.year_min - 1
        assert np.isnan(f["k"][first - 1, 0]) and np.isfinite(f["k"][first, 0])
        sd = roc.iloc[max(0, 650 - m.year + 1):651].std(ddof=1)
        assert f["k"][650, 0] == pytest.approx(sd / rr.SIGMA_REF)


def test_features_at_a_bar_use_no_later_bar():
    C = walk(T=600, N=3)
    a = rr.features(make(C))
    C2 = C.copy()
    C2.iloc[400:] = C2.iloc[400:].to_numpy()[::-1]
    b = rr.features(make(C2))
    for k in a:
        np.testing.assert_array_equal(np.nan_to_num(a[k][:400], nan=-9.0), np.nan_to_num(b[k][:400], nan=-9.0))


# ================================================================================================ roc_reset: entry
def test_entry_when_every_condition_holds():
    p, f = one(T=1), flat_features(1, peak=np.full((1, 1), 0.5))
    assert rr.entry_ok(f, p, 0, CELL)[0]


@pytest.mark.parametrize("change", ["close_below_ma", "slope_not_positive", "peak_too_low", "roc_outside_band", "not_eligible", "k_nan",
                                    "k_zero", "vol_zero", "close_missing", "roc_nan"])
def test_entry_refused_when_one_condition_fails(change):
    T = 1
    p = one(T=1)
    f = flat_features(T, peak=np.full((1, 1), 0.5))
    if change == "close_below_ma":
        f["ma"][:] = 101.0
    elif change == "slope_not_positive":
        f["slope"][:] = 0.0
    elif change == "peak_too_low":
        f["peak"][:] = 0.099
    elif change == "roc_outside_band":
        f["roc"][:] = -0.021
    elif change == "not_eligible":
        p.elig[:] = False
    elif change == "k_nan":
        f["k"][:] = np.nan
    elif change == "k_zero":
        f["k"][:] = 0.0
    elif change == "vol_zero":
        f["vol"][:] = 0.0
    elif change == "close_missing":
        p.C[:] = np.nan
    elif change == "roc_nan":
        f["roc"][:] = np.nan
    assert not rr.entry_ok(f, p, 0, CELL)[0]


def test_thresholds_are_in_volatility_units():
    p = one(T=1)
    f = flat_features(1, peak=np.full((1, 1), 0.15), roc=np.full((1, 1), 0.03), k=np.full((1, 1), 1.0))
    assert not rr.entry_ok(f, p, 0, CELL)[0]                                         # |roc| 3 % is outside a 2 % band at k = 1
    f["k"][:] = 2.0                                                                  # twice the instrument's vol: band 4 %, peak 20 %
    assert not rr.entry_ok(f, p, 0, CELL)[0]                                         # ... but the 15 % peak is now under 20 %
    f["peak"][:] = 0.21
    assert rr.entry_ok(f, p, 0, CELL)[0]
    f["k"][:] = 1.4
    assert not rr.entry_ok(f, p, 0, rr.Cell(0.10, 0.02, None))[0]                    # band 2.8 % < 3 %
    assert rr.entry_ok(f, p, 0, rr.Cell(0.10, 0.05, None))[0]


def test_a_trail_cell_needs_a_finite_atr_to_enter():
    p = one(T=1)
    f = flat_features(1, peak=np.full((1, 1), 0.5), atr=np.full((1, 1), np.nan))
    assert rr.entry_ok(f, p, 0, CELL)[0] and not rr.entry_ok(f, p, 0, TRAIL)[0]


# ================================================================================================ roc_reset: exits
def _run(p, f, cell=CELL):
    r = rr.cell_positions(p, f, cell)
    return r, r.trades


def test_exit_when_the_close_falls_below_ma200():
    p, f = one(), entered_at_0()
    p.C[3] = 85.0
    r, tr = _run(p, f)
    assert tr == [(0, 0, 3, "below_ma200")]
    assert r.X[:3, 0].all() and not r.X[3:, 0].any()


def test_roc_stop_is_fixed_at_the_entrys_volatility_units():
    p, f = one(), entered_at_0()
    f["k"][1:] = 3.0                                                                 # later vol would widen the stop to 30 % ...
    f["roc"][4] = -0.101                                                             # ... but the stop set at entry is 10 %
    _, tr = _run(p, f)
    assert tr == [(0, 0, 4, "roc_stop")]


def test_exit_after_63_bars():
    p, f = one(T=80), entered_at_0(T=80)
    r, tr = _run(p, f)
    assert tr == [(0, 0, 63, "max_hold")]
    assert r.X[:63, 0].sum() == 63


def test_trailing_stop_uses_closes_after_the_fill_and_the_current_atr():
    p, f = one(T=10), entered_at_0(T=10)
    p.C[0] = 130.0                                                                   # the entry bar's own close is not "since the fill"
    p.C[1], p.C[2], p.C[3] = 100.0, 110.0, 106.9                                     # 106.9 < 110 - 3 x 1
    _, tr = _run(p, f, TRAIL)
    assert tr == [(0, 0, 3, "trail_atr")]
    _, tr_none = _run(p, f, CELL)                                                    # no trailing stop in a 'none' cell
    assert tr_none == [(0, 0, None, "open")]


def test_a_missing_bar_forces_the_exit():
    p, f = one(), entered_at_0()
    p.C[2] = np.nan
    _, tr = _run(p, f)
    assert tr == [(0, 0, 2, "no_bar")]


def test_an_exit_input_that_is_not_finite_exits_fail_closed():
    p, f = one(), entered_at_0()
    f["ma"][2] = np.nan
    _, tr = _run(p, f)
    assert tr == [(0, 0, 2, "not_finite")]
    p, f = one(), entered_at_0()
    f["atr"][2] = np.nan
    assert _run(p, f, TRAIL)[1] == [(0, 0, 2, "not_finite")] and _run(p, f, CELL)[1] == [(0, 0, None, "open")]


def test_the_first_matching_exit_names_the_trade():
    p, f = one(), entered_at_0()
    p.C[3] = 85.0
    f["roc"][3] = -0.5
    assert _run(p, f)[1] == [(0, 0, 3, "below_ma200")]


def test_no_reentry_on_the_exit_close_but_from_the_next():
    T = 12
    p = one(T=T)
    f = flat_features(T, peak=np.full((T, 1), 0.5))                                 # entry conditions hold every bar
    p.C[3] = 85.0
    f["ma"][3] = 90.0
    _, tr = _run(p, f)
    assert tr[0] == (0, 0, 3, "below_ma200") and tr[1][1] == 4                       # not re-entered at 3 (the close is below MA)
    f2 = flat_features(T, peak=np.full((T, 1), 0.5))
    f2["roc"][5] = -0.2                                                              # a stop at 5: re-entry at 6 at the earliest
    _, tr2 = _run(one(T=T), f2)
    assert tr2[0][2] == 5 and tr2[1][1] == 6


def test_a_trade_still_open_at_the_end_is_recorded_open():
    p, f = one(T=20), entered_at_0(T=20)
    _, tr = _run(p, f)
    assert tr == [(0, 0, None, "open")]


def test_short_series_give_no_trade_and_no_error():
    C = walk(T=150, N=2)
    run = rr.run_book(make(C))
    assert all(not r.trades for r in run.cells.values())
    assert (run.blend == 0).all()


def test_a_gap_inside_the_200_bar_window_blocks_entries_until_it_is_whole():
    C = walk(T=600, N=1, drift=0.004)
    C.iloc[300, 0] = np.nan
    p = make(C)
    f = rr.features(p)
    assert np.isnan(f["ma"][300:500, 0]).all() and np.isfinite(f["ma"][500, 0])
    for cell in rr.GRID:
        assert not any(rr.entry_ok(f, p, d, cell)[0] for d in range(300, 500))


# ================================================================================================ roc_reset: sizing
def test_one_instrument_is_sized_to_the_target_vol():
    rng = np.random.default_rng(1)
    win = rng.normal(0, 0.03, (90, 1))
    w = rr.size_row(win, 365)
    assert w[0] * win.std(ddof=1) * math.sqrt(365) == pytest.approx(0.10)


def test_uncorrelated_instruments_get_inverse_vol_weights_and_hit_the_target_together():
    rng = np.random.default_rng(2)
    win = np.column_stack([rng.normal(0, 0.01, 90), rng.normal(0, 0.03, 90)])
    w = rr.size_row(win, 365)
    sd = win.std(axis=0, ddof=1)
    assert w[0] / w[1] == pytest.approx(sd[1] / sd[0])
    S = np.cov(win, rowvar=False, ddof=1)
    assert math.sqrt(w @ S @ w * 365) == pytest.approx(0.10)


def test_the_per_instrument_cap_and_the_gross_cap_bind():
    rng = np.random.default_rng(3)
    calm = rng.normal(0, 0.0005, (90, 1))
    assert rr.size_row(calm, 252)[0] == pytest.approx(rr.CAP)                        # 10 %/0.8 % vol would be 12x: capped at 0.5
    many = rng.normal(0, 0.0005, (90, 6))
    w = rr.size_row(many, 252)
    assert w.sum() == pytest.approx(rr.GROSS_MAX) and (w <= rr.CAP + 1e-12).all()


def test_zero_volatility_gets_no_weight():
    assert rr.size_row(np.zeros((90, 2)), 365).tolist() == [0.0, 0.0]


def test_cell_weights_follow_the_held_set_only():
    X = np.zeros((100, 3), bool)
    X[95:, 1] = True
    rng = np.random.default_rng(4)
    W = rr.cell_weights(X, rng.normal(0, 0.02, (100, 3)), 365)
    assert (W[:95] == 0).all() and (W[95:, [0, 2]] == 0).all() and (W[95:, 1] > 0).all()


# ================================================================================================ roc_reset: the book's accounting
def _book(T=40, N=2, seed=9, O=None, fund=0.0, cost=7.0, fund_doubles=False):
    C = walk(T=T, N=N, seed=seed)
    p = make(C, O=O if O is not None else C.shift(1).fillna(C) * 1.001, fund=fund, cost=cost, fund_doubles=fund_doubles)
    return C, p


def test_a_constant_weight_earns_exactly_close_to_close_from_the_bar_after_its_fill():
    C, p = _book()
    W = np.zeros((40, 2))
    W[10:30, 0] = 0.4
    x = rr.book_pnl(p, W)
    r = C.iloc[:, 0].pct_change().to_numpy()
    O, Cc = p.O[:, 0], p.C[:, 0]
    fill_day = 0.4 * (O[11] / Cc[10]) * (Cc[11] / O[11] - 1)                         # the registration's open-fill term
    expect = fill_day + 0.4 * r[12:31].sum() + 0.4 * (O[31] / Cc[30] - 1)
    assert x["gross"].sum() == pytest.approx(expect)
    assert x["gross"].iloc[11] == pytest.approx(fill_day) and x["gross"].iloc[10] == 0.0


def test_turnover_pays_the_decision_bars_cost_tier_once_in_and_once_out():
    C, p = _book()
    p.cost_bp[:, 0] = 7.0
    p.cost_bp[10, 0] = 50.0                                                          # the decision bar's tier is the one paid
    W = np.zeros((40, 2))
    W[10:30, 0] = 0.4
    x = rr.book_pnl(p, W)
    assert x["cost"].iloc[11] == pytest.approx(0.4 * 50e-4) and x["cost"].iloc[31] == pytest.approx(0.4 * 7e-4)
    assert x["cost"].sum() == pytest.approx(0.4 * 57e-4)


def test_funding_is_charged_on_the_weight_held_through_each_bar():
    C, p = _book(fund=1e-3)
    W = np.zeros((40, 2))
    W[10:30, 0] = 0.4
    x = rr.book_pnl(p, W)
    assert x["funding"].sum() == pytest.approx(0.4 * 1e-3 * 20)                      # held through bars 11..30
    assert x["net"].sum() == pytest.approx(x["gross"].sum() - x["cost"].sum() - x["funding"].sum())


def test_one_bar_late_moves_every_fill_one_bar():
    C, p = _book()
    W = np.zeros((40, 2))
    W[10:30, 0] = 0.4
    a, b = rr.book_pnl(p, W), rr.book_pnl(p, W, delay=1)
    W2 = np.zeros((40, 2))
    W2[11:31, 0] = 0.4
    pd.testing.assert_frame_equal(b, rr.book_pnl(p, W2))
    assert a["gross"].iloc[11] != 0 and b["gross"].iloc[11] == 0


def test_double_cost_doubles_fees_and_only_the_etf_financing():
    C, p = _book(fund=1e-3)
    W = np.zeros((40, 2))
    W[10:30, 0] = 0.4
    one_, two = rr.book_pnl(p, W), rr.book_pnl(p, W, cost_mult=2.0)
    assert two["cost"].sum() == pytest.approx(2 * one_["cost"].sum()) and two["funding"].sum() == pytest.approx(one_["funding"].sum())
    _, pe = _book(fund=1e-3, fund_doubles=True)
    e1, e2 = rr.book_pnl(pe, W), rr.book_pnl(pe, W, cost_mult=2.0)
    assert e2["funding"].sum() == pytest.approx(2 * e1["funding"].sum())


def test_a_missing_open_fills_at_the_previous_close():
    C, p = _book()
    p.O[11, 0] = np.nan
    W = np.zeros((40, 2))
    W[10:30, 0] = 0.4
    x = rr.book_pnl(p, W)
    assert x["gross"].iloc[11] == pytest.approx(0.4 * (p.C[11, 0] / p.C[10, 0] - 1))


def test_the_judged_book_is_the_equal_blend_of_all_eight_cells():
    C = walk(T=700, N=4, drift=0.003)
    run = rr.run_book(make(C))
    assert set(run.pnl) == {c.key for c in rr.GRID}
    pd.testing.assert_series_equal(run.blend, pd.concat({k: x["net"] for k, x in run.pnl.items()}, axis=1).mean(axis=1))


def test_the_record_starts_when_any_cell_first_holds():
    C = walk(T=700, N=4, drift=0.003)
    p = make(C)
    run = rr.run_book(p)
    lo, hi = p.rows("2020-02-01", "2021-12-31")
    a, b = rr.record_window(run, lo, hi)
    held = sum((x["held"] > 0).astype(int) for x in run.pnl.values()).to_numpy()
    assert b == hi and held[a] > 0 and (held[lo:a] == 0).all()


def test_the_panel_head_has_nothing_after_its_last_row():
    p = make(walk(T=50, N=2))
    h = p.head(29)
    assert h.T == 30 and h.index[-1] == p.index[29] and h.C.shape == (30, 2)


# ================================================================================================ roc_reset: the control
def test_spells_are_clipped_to_the_period():
    tr = [(0, 5, 15, "x"), (1, 18, None, "open"), (0, 1, 3, "x")]
    assert rr.spells_in(tr, T=30, lo=10, hi=25) == [(0, 5), (1, 8)]


def test_random_spells_keep_each_instrument_and_length_and_start_where_valid():
    T, N = 200, 2
    valid = np.ones((T, N), bool)
    valid[:100, 0] = False
    C = np.ones((T, N))
    run = rr.present_run(C)
    X = rr.random_spell_X([(0, 10), (1, 7)], valid, run, 20, 180, np.random.default_rng(1))
    starts0 = np.flatnonzero(X[:, 0])
    assert X[:, 0].sum() == 10 and starts0[0] >= 100 and np.all(np.diff(starts0) == 1)
    assert X[:, 1].sum() == 7 and np.flatnonzero(X[:, 1])[0] >= 20


def test_a_random_spell_needs_closes_through_its_exit_fill():
    T = 60
    C = np.ones((T, 1))
    C[30, 0] = np.nan
    run = rr.present_run(C)
    assert run[25, 0] == 5 and run[30, 0] == 0 and run[31, 0] == 29
    for s in range(50):
        X = rr.random_spell_X([(0, 10)], np.ones((T, 1), bool), run, 0, T - 1, np.random.default_rng(s))
        rows = np.flatnonzero(X[:, 0])
        assert len(rows) == 10 and not (rows[0] <= 30 <= rows[-1] + 1)


def test_the_control_is_fixed_by_its_seed():
    C = walk(T=700, N=4, drift=0.003)
    p = make(C)
    f = rr.features(p)
    run = rr.run_book(p, f=f)
    lo, hi = p.rows("2020-09-01", "2021-11-30")
    rec = rr.record_window(run, lo, hi)
    a = rr.control_sharpes(p, run, f, lo, hi, rec, draws=3)
    b = rr.control_sharpes(p, run, f, lo, hi, rec, draws=3)
    np.testing.assert_array_equal(a, b)
    assert not np.allclose(a, rr.control_sharpes(p, run, f, lo, hi, rec, draws=3, seed=1))


def test_measure_reports_the_bar_inputs_on_a_drifting_market():
    C = walk(T=760, N=5, drift=0.003, seed=11)
    m = rr.measure(make(C), "2020-08-01", "2022-01-29", draws=4, trials=320)
    assert set(m) >= {"blend", "late_sharpe", "double_cost_sharpe", "control", "trades_median_cell", "cells", "pbo_cscv", "record"}
    assert m["control"]["draws"] == 4 and m["blend"]["dsr_trials"] == 320 and len(m["cells"]) == 8
    assert m["double_cost_sharpe"] <= m["blend"]["sharpe"] + 1e-9


# ================================================================================================ roc_reset: causality
def test_prefix_sha256_is_equal_for_equal_prefixes_and_changes_with_one_value():
    a = {"x": np.arange(10.0), "y": np.zeros((10, 2), bool)}
    b = {"x": np.r_[np.arange(5.0), np.full(5, 99.0)], "y": np.zeros((10, 2), bool)}
    assert rr.prefix_sha256(a, 4) == rr.prefix_sha256(b, 4)
    assert rr.prefix_sha256(a, 5) != rr.prefix_sha256(b, 5)
    c = {"x": np.r_[np.nan, np.arange(1.0, 10.0)], "y": a["y"]}
    d = {"x": np.r_[np.inf, np.arange(1.0, 10.0)], "y": a["y"]}
    assert rr.prefix_sha256(c, 9) == rr.prefix_sha256(d, 9)                         # every non-finite value hashes alike


def test_shuffling_the_future_leaves_every_decision_and_return_before_it_unchanged():
    C = walk(T=760, N=4, drift=0.003, seed=12)
    p = make(C, fund=1e-4)
    proof = rr.causality_proof(p, 520)
    assert proof["prefix_equal"] and proof["future_changed_something"]


@pytest.mark.parametrize("leak", [False, True])
def test_the_causality_proof_catches_sizing_that_reads_the_next_bar(monkeypatch, leak):
    """Features under which every cell is always in a position; sizing reads the trailing returns, or (leak) the next bar's return. The
    proof passes the honest one and refuses the leaky one."""
    def made_up(p):
        C = pd.DataFrame(p.C, index=p.index)
        R = (C.shift(-1) / C - 1) if leak else (C / C.shift(1) - 1)
        T, N = p.C.shape
        return flat_features(T, N, peak=np.full((T, N), 0.5), ma=p.C * 0.5, ret0=R.fillna(0.0).to_numpy(float))
    monkeypatch.setattr(rr, "features", made_up)
    C = walk(T=400, N=3, seed=13)
    proof = rr.causality_proof(make(C), 250)
    assert proof["prefix_equal"] is (not leak)


def test_shuffle_after_changes_only_rows_after_the_cut():
    p = make(walk(T=60, N=2), fund=1e-4)
    q = rr.shuffle_after(p, 39)
    np.testing.assert_array_equal(p.C[:40], q.C[:40])
    assert not np.array_equal(p.C[40:], q.C[40:]) and sorted(p.C[40:, 0]) == sorted(q.C[40:, 0])


# ================================================================================================ roc_reset: validation (fail closed)
def _frames(T=30):
    C = walk(T=T, N=2)
    return C


def test_unsorted_timestamps_refuse():
    C = _frames()
    with pytest.raises(ValueError, match="sorted"):
        make(C.iloc[::-1])


def test_duplicate_timestamps_refuse():
    C = _frames()
    with pytest.raises(ValueError, match="duplicate"):
        make(pd.concat([C, C.iloc[-1:]]))


def test_infinite_prices_refuse():
    C = _frames()
    C.iloc[5, 0] = np.inf
    with pytest.raises(ValueError, match="Inf"):
        make(C)


def test_a_price_at_or_below_zero_refuses():
    C = _frames()
    C.iloc[5, 1] = 0.0
    with pytest.raises(ValueError, match="zero"):
        make(C)


def test_a_non_datetime_or_tz_aware_index_refuses():
    C = _frames()
    with pytest.raises(ValueError, match="DatetimeIndex"):
        make(C.reset_index(drop=True))
    with pytest.raises(ValueError, match="naive"):
        make(C.tz_localize("UTC"))


def test_infinite_costs_or_funding_refuse():
    C = _frames()
    with pytest.raises(ValueError, match="Inf"):
        make(C, fund=pd.DataFrame(np.inf, index=C.index, columns=C.columns))
    with pytest.raises(ValueError, match="Inf"):
        make(C, cost=pd.DataFrame(-np.inf, index=C.index, columns=C.columns))


# ================================================================================================ roc_reset: bar hygiene (amendment)
def test_a_close_written_from_the_volume_column_is_no_bar():
    idx = pd.date_range("2010-04-13", periods=4, freq="D")
    C = pd.DataFrame({"GLD": [112.0, 113.0, 1.09521e7, 111.24]}, index=idx)
    H, L, O = C.clip(upper=114.0) + 0.5, C.clip(upper=114.0) - 1.0, C.clip(upper=114.0)
    O2, H2, L2, C2, n = rr.clean_bars(O, H, L, C, pd.DataFrame({"GLD": [1e6, 1e6, 1.09521e7, 2e7]}, index=idx))
    assert np.isnan(C2.iloc[2, 0]) and np.isnan(O2.iloc[2, 0]) and n == {"corrupt_rows": 1, "zero_volume_rows": 0}
    assert C2.iloc[[0, 1, 3], 0].tolist() == [112.0, 113.0, 111.24]


def test_a_bar_with_no_traded_volume_is_no_bar_and_good_bars_are_untouched():
    idx = pd.date_range("2014-12-03", periods=3, freq="D")
    C = pd.DataFrame({"CPER": [19.5, 13.05, 19.56]}, index=idx)
    V = pd.DataFrame({"CPER": [300.0, 0.0, 200.0]}, index=idx)
    O2, H2, L2, C2, n = rr.clean_bars(C, C * 1.01, C * 0.99, C, V)
    assert np.isnan(C2.iloc[1, 0]) and C2.iloc[[0, 2], 0].tolist() == [19.5, 19.56] and n["zero_volume_rows"] == 1
    O3, H3, L3, C3, n3 = rr.clean_bars(C, C * 1.01, C * 0.99, C, None)
    pd.testing.assert_frame_equal(C3, C) and None
    assert n3 == {"corrupt_rows": 0, "zero_volume_rows": 0}


def test_a_bar_without_a_high_or_low_is_kept():
    idx = pd.date_range("2022-01-01", periods=2, freq="D")
    C = pd.DataFrame({"X": [10.0, 11.0]}, index=idx)
    nan = pd.DataFrame(np.nan, index=idx, columns=["X"])
    *_, C2, n = rr.clean_bars(nan, nan, nan, C, None)
    pd.testing.assert_frame_equal(C2, C)


# ================================================================================================ roc_reset: the bars
def _m(**over):
    m = {"blend": {"sharpe": 1.0, "max_dd": 0.10}, "late_sharpe": 0.5, "double_cost_sharpe": 0.4, "control": {"mean": 0.3, "sd": 0.2},
         "trades_median_cell": 120}
    for k, v in over.items():
        if k in ("sharpe", "max_dd"):
            m["blend"][k] = v
        elif k in ("mean", "sd"):
            m["control"][k] = v
        else:
            m[k] = v
    return m


def test_the_development_bar_passes_only_when_every_condition_holds():
    assert rr.passes_dev(_m())["pass"]
    for over in ({"sharpe": 0.75}, {"late_sharpe": 0.0}, {"double_cost_sharpe": -0.1}, {"mean": 0.7}, {"max_dd": 0.25},
                 {"trades_median_cell": 99}, {"sd": None}):
        assert not rr.passes_dev(_m(**over))["pass"], over


def test_the_holdout_bar():
    assert rr.passes_holdout(_m(sharpe=0.51))["pass"]
    assert not rr.passes_holdout(_m(sharpe=0.5))["pass"]
    assert not rr.passes_holdout(_m(late_sharpe=-0.01))["pass"]


def test_correlation_above_the_threshold_is_called_a_copy():
    idx = pd.date_range("2022-01-01", periods=200, freq="D")
    a = pd.Series(np.random.default_rng(1).normal(size=200), index=idx)
    out = rr.correlations(a, {"same": a * 2 + 0.01, "noise": pd.Series(np.random.default_rng(2).normal(size=200), index=idx),
                              "missing": "not computed: X"})
    assert out["same"] == pytest.approx(1.0) and abs(out["noise"]) < 0.3 and out["missing"].startswith("not computed") and out["is_copy"]


# ================================================================================================ buy_the_breakers: helpers
def synthetic(start="2019-11-20", end="2020-08-31 23:00", n=14, shocks=30, first_shock="2020-01-03 05:00", seed=3, gap_h=125, hold=False):
    idx = pd.date_range(start, end, freq="h")
    rng = np.random.default_rng(seed)
    rb = rng.normal(0, 0.003, len(idx))
    at = [idx.get_loc(pd.Timestamp(first_shock) + k * gap_h * HOUR) for k in range(shocks)]
    rb[at] = -0.03
    lab = {"BTC": pd.DataFrame({"close": 30000 * np.exp(np.cumsum(rb))}, index=idx)}
    for j in range(n):
        r = (0.5 + j / n) * rb + rng.normal(0, 0.004, len(idx))
        lab[f"C{j:02d}"] = pd.DataFrame({"close": 10 * np.exp(np.cumsum(r))}, index=idx)
    days = pd.date_range(idx[0].normalize(), idx[-1].normalize(), freq="D")
    F = pd.DataFrame(2.4e-4, index=days, columns=[f"C{j:02d}USDT" for j in range(n)])
    root = "data/lab/build" if hold else "data/lab/test"
    return {"lab": lab, "lab_by_root": {root: lab}, "btc": lab["BTC"]["close"], "V": None, "F": F, "raw": lambda s: None,
            "archive": lambda s, m: lab["BTC"]["close"]}, [idx[i] for i in at]


@pytest.fixture(scope="module")
def dev_panel():
    data, shocks = synthetic()
    p, rb = sc.panel_of(data)
    return data, shocks, p, rb


# ================================================================================================ buy_the_breakers: the inverse
def test_invert_is_exact_negation():
    w = np.array([0.25, -0.1, 0.0, -0.4])
    np.testing.assert_array_equal(bb.invert(w), -w)
    np.testing.assert_array_equal(bb.invert(bb.invert(w)), w)


def test_the_inverse_is_long_the_third_that_broke_and_short_the_third_that_held():
    r = np.array([-0.01, -0.05, 0.0, -0.08, -0.02, -0.01, -0.08])
    lp, sp = bb.inverse_legs(r)
    l141, s141 = sc.legs(r)
    assert list(lp) == list(s141) == [3, 6] and list(sp) == list(l141) == [2, 0]   # ties by column order, as 141


def test_the_inverse_books_weights_are_exactly_minus_141s(dev_panel):
    _, shocks, p, _ = dev_panel
    for h in shocks[:6]:
        a, b = sc.event_book(p, h), bb.inverse_book(p, h)
        if a is None:
            assert b is None
            continue
        np.testing.assert_array_equal(b["w"], -a["w"])
        np.testing.assert_array_equal(b["cols"], a["cols"])
        assert b["h"] == a["h"] and b["i"] == a["i"]
        assert b["w"][b["w"] > 0].sum() == pytest.approx(0.5) and b["w"][b["w"] < 0].sum() == pytest.approx(-0.5)


def test_the_long_leg_holds_the_coins_that_fell_most(dev_panel):
    _, shocks, p, _ = dev_panel
    ev = bb.inverse_book(p, shocks[0])
    r = p.r[ev["i"], ev["cols"]]
    assert r[ev["w"] > 0].max() < r[ev["w"] < 0].min()


def test_gross_and_funding_flip_and_the_cost_is_unchanged(dev_panel):
    _, shocks, p, _ = dev_panel
    a = sc.event_result(p, sc.event_book(p, shocks[0]))
    b = bb.event_result(p, bb.inverse_book(p, shocks[0]))
    assert b["gross"] == pytest.approx(-a["gross"]) and b["funding"] == pytest.approx(-a["funding"]) and b["cost"] == pytest.approx(a["cost"])
    assert b["net"] + a["net"] == pytest.approx(-2 * a["cost"])                      # the two signs together pay two round trips
    assert b["path"].sum() == pytest.approx(b["net"])


def test_one_bar_late_and_double_cost_on_the_inverse(dev_panel):
    _, shocks, p, _ = dev_panel
    ev, ev141 = bb.inverse_book(p, shocks[1]), sc.event_book(p, shocks[1])
    late, late141 = bb.event_result(p, ev, delay=sc.LATE_H), sc.event_result(p, ev141, delay=sc.LATE_H)
    assert late["gross"] == pytest.approx(-late141["gross"])
    two = bb.event_result(p, ev, cost_mult=2.0)
    assert two["cost"] == pytest.approx(2 * bb.event_result(p, ev)["cost"]) and two["gross"] == pytest.approx(bb.event_result(p, ev)["gross"])


def test_taker_cost_is_4_5_bp_plus_the_slippage_tier_a_side_on_every_leg(dev_panel):
    _, shocks, p, _ = dev_panel
    r = bb.event_result(p, bb.inverse_book(p, shocks[0]))
    assert r["cost"] == pytest.approx(2 * (4.5 + sc.SLIP_SMALL_BP) * 1e-4)          # 1x gross, no volume record: the 6 bp tier


def test_maker_only_is_1_5_bp_a_side_with_no_slippage_and_the_same_funding(dev_panel):
    _, shocks, p, _ = dev_panel
    ev = bb.inverse_book(p, shocks[0])
    t, m = bb.event_result(p, ev), bb.event_result(p, ev, maker=True)
    assert bb.maker_cost(ev["w"]) == pytest.approx(2 * 1.0 * 1.5e-4)
    assert m["cost"] == pytest.approx(3e-4) and m["funding"] == t["funding"] and m["gross"] == t["gross"]
    assert m["net"] == pytest.approx(t["net"] + t["cost"] - 3e-4)
    assert m["path"].sum() == pytest.approx(m["net"])
    assert bb.maker_cost(ev["w"], cost_mult=2.0) == pytest.approx(6e-4)


def test_the_random_legs_control_is_141s_draw_with_the_sign_flipped(dev_panel):
    _, shocks, p, _ = dev_panel
    a = sc.event_book(p, shocks[2], np.random.default_rng([bb.SEED, 1, 0, 7]))
    b = bb.inverse_book(p, shocks[2], np.random.default_rng([bb.SEED, 1, 0, 7]))
    np.testing.assert_array_equal(b["w"], -a["w"])


def test_the_inverses_events_are_141s_events(dev_panel):
    _, _, p, rb = dev_panel
    a, sa = sc.events_in(p, rb, "2020-01-01", "2020-08-31")
    b, sb = bb.events_in(p, rb, "2020-01-01", "2020-08-31")
    assert [e["h"] for e in a] == [e["h"] for e in b] and sa == sb and len(b) >= 20


def test_measure_reports_141s_keys_and_the_maker_sensitivity_and_feeds_141s_bar(dev_panel):
    _, _, p, rb = dev_panel
    m = bb.measure(p, rb, "2020-01-01", "2020-08-31", draws=3, trials=320)
    for k in ("events", "mean_net", "t", "late_mean_net", "double_cost_mean_net", "event_book_max_dd", "daily", "control_random_legs",
              "control_no_shock", "maker_only", "events_list", "scale_to_10pct_vol"):
        assert k in m
    assert m["maker_only"]["judged"] is False and m["daily"]["trials"] == 320
    m141 = sc.measure(p, rb, "2020-01-01", "2020-08-31", draws=3)
    assert m["events"] == m141["events"]
    assert m["mean_gross"] == pytest.approx(-m141["mean_gross"], abs=1e-6)
    bar = bb.passes(m)
    assert set(bar["conditions"]) == set(sc.passes(m, development=False)["conditions"])


def test_the_bar_is_141s_holdout_bar_with_no_minimum_count():
    m = {"mean_net": 0.004, "t": 2.1, "late_mean_net": 0.001, "double_cost_mean_net": 0.0005, "event_book_max_dd": 0.05, "events": 3,
         "control_random_legs": {"mean": -0.002, "sd": 0.001}, "control_no_shock": {"mean": -0.001},
         "daily": {"mc95_dd_at_10pct_vol": 0.2, "dsr": 0.1, "trials": 320}}
    v = bb.passes(m)
    assert v["pass"] and not any(k.startswith("at_least") for k in v["conditions"])
    for k, val in (("t", 1.99), ("late_mean_net", 0.0), ("double_cost_mean_net", -1e-6), ("event_book_max_dd", 0.10)):
        assert not bb.passes(dict(m, **{k: val}))["pass"], k
    assert not bb.passes(dict(m, control_random_legs={"mean": 0.002, "sd": 0.001}))["pass"]
    assert not bb.passes(dict(m, daily={"mc95_dd_at_10pct_vol": 0.25, "dsr": 0.1, "trials": 320}))["pass"]


def test_seen_141_numbers_are_kept_for_the_record_only():
    assert bb.SEEN_141_DEV["events"] == 142 and bb.SEEN_141_DEV["t"] == -5.51
    src = (ROOT / "apex" / "buy_the_breakers.py").read_text(encoding="utf-8")
    assert src.count("SEEN_141_DEV") == 2                                            # defined and written to the report, never a bar


# ================================================================================================ buy_the_breakers: causality
def test_shuffling_closes_after_the_cut_keeps_which_hours_have_bars():
    data, _ = synthetic()
    cut = pd.Timestamp("2020-05-01")
    data["lab"]["C03"] = data["lab"]["C03"].drop(pd.Timestamp("2020-06-01 03:00"))
    lab2, btc2 = bb.shuffle_closes_after(data["lab"], data["btc"], cut)
    for c in data["lab"]:
        a, b = data["lab"][c]["close"], lab2[c]["close"]
        assert a.index.equals(b.index)
        pd.testing.assert_series_equal(a[a.index <= cut], b[b.index <= cut])
        assert not a[a.index > cut].equals(b[b.index > cut])


def test_the_inverses_events_and_nets_before_the_cut_do_not_move_when_the_future_does():
    data, _ = synthetic()
    proof = bb.causality_proof(data, "2020-01-01", "2020-08-31", pd.Timestamp("2020-05-15 12:00"))
    assert proof["prefix_equal"] and proof["future_changed_something"] and proof["events_through_cut"] >= 10


def test_events_sha256_changes_with_one_weight(dev_panel):
    _, _, p, rb = dev_panel
    ev, _ = bb.events_in(p, rb, "2020-01-01", "2020-08-31")
    upto = pd.Timestamp("2020-08-31")
    a = bb.events_sha256(ev, p.coins, upto)
    ev2 = [dict(e) for e in ev]
    ev2[3]["w"] = ev2[3]["w"].copy()
    ev2[3]["w"][0] += 1e-12
    assert a == bb.events_sha256(ev, p.coins, upto) and a != bb.events_sha256(ev2, p.coins, upto)


# ================================================================================================ buy_the_breakers: the offline archive
def _zip(rows, header=False, us=False):
    lines = (["open_time,open,high,low,close,volume"] if header else [])
    for t, o, c in rows:
        ts = int(pd.Timestamp(t).value // 1_000_000) * (1000 if us else 1)
        lines.append(f"{ts},{o},{o},{c},{c},1")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("k.csv", "\n".join(lines) + "\n")
    return buf.getvalue()


@pytest.mark.parametrize("header,us", [(False, False), (True, False), (False, True)])
def test_archive_zips_parse_as_open_labelled_bars(header, us):
    d = bb.parse_kline_zip(_zip([("2024-01-01 00:00", 1.0, 2.0), ("2024-01-01 01:00", 2.0, 3.0)], header, us))
    assert list(d.index) == [pd.Timestamp("2024-01-01 00:00"), pd.Timestamp("2024-01-01 01:00")] and d["close"].tolist() == [2.0, 3.0]


def test_the_archive_reads_parquet_then_zip_and_refuses_what_is_not_on_disk(tmp_path):
    pq, zr = tmp_path / "pq", tmp_path / "zip"
    pq.mkdir()
    (zr / "BTCUSDT" / "1h").mkdir(parents=True)
    pd.DataFrame({"close": [5.0]}, index=[pd.Timestamp("2024-01-01")]).to_parquet(pq / "BTCUSDT-2024-01.parquet")
    (zr / "BTCUSDT" / "1h" / "BTCUSDT-1h-2026-01.zip").write_bytes(_zip([("2026-01-01 00:00", 1.0, 7.0)]))
    assert bb.archive_offline("BTCUSDT", "2024-01", pq, zr).tolist() == [5.0]
    assert bb.archive_offline("BTCUSDT", "2026-01", pq, zr).tolist() == [7.0]
    with pytest.raises(FileNotFoundError, match="never fetches"):
        bb.archive_offline("BTCUSDT", "2025-05", pq, zr)


# ================================================================================================ buy_the_breakers: the run and the holdout
def _loader():
    dev, _ = synthetic()
    hold, _ = synthetic(start="2023-11-20", end="2024-08-31 23:00", first_shock="2024-01-03 05:00", seed=8, hold=True)
    return lambda which: dict(dev) if which == "development" else dict(hold)


def test_a_run_without_open_holdout_reads_and_records_no_holdout(tmp_path):
    opened = tmp_path / "reports" / "buy_the_breakers_holdout_opened.txt"
    res = bb.run(open_holdout=False, loader=_loader(), reports=tmp_path / "reports", opened=opened, draws=2)
    assert res["holdout_status"] == "locked" and "holdout" not in res and not opened.exists()
    assert res["development_in_sample_reference"]["SEEN_NOT_EVIDENCE"] is True
    assert res["causality_proof"]["development"]["prefix_equal"]
    assert json.loads((tmp_path / "reports" / "buy_the_breakers.json").read_text(encoding="utf-8"))["study"] == "buy_the_breakers"


def test_the_holdout_is_recorded_before_it_is_read_and_a_second_opening_is_refused(tmp_path):
    reports = tmp_path / "reports"
    opened = reports / "buy_the_breakers_holdout_opened.txt"
    res = bb.run(open_holdout=True, loader=_loader(), reports=reports, opened=opened, draws=2)
    assert res["holdout_status"] == "opened" and res["verdict"] in ("PASS", "FAIL") and res["holdout"]["events"] > 0
    assert "buy_the_breakers" in opened.read_text(encoding="utf-8").split()
    rec = [json.loads(x) for x in (reports / "holdout_openings.jsonl").read_text(encoding="utf-8").splitlines()]
    assert rec[-1]["name"] == "buy_the_breakers"
    assert res["causality_proof"]["holdout"]["prefix_equal"]
    with pytest.raises(SystemExit, match="REFUSED"):
        bb.run(open_holdout=True, loader=_loader(), reports=reports, opened=opened, draws=2)


def test_a_failed_label_check_refuses_before_the_holdout_is_recorded(tmp_path):
    base = _loader()

    def loader(which):
        d = base(which)
        if which == "holdout":
            d["archive"] = lambda s, m: d["btc"] * 1.01                            # the archive disagrees with the lab's bars
        return d
    opened = tmp_path / "opened.txt"
    res = bb.run(open_holdout=True, loader=loader, reports=tmp_path, opened=opened, draws=2)
    assert res["holdout_status"].startswith("refused") and not opened.exists() and "holdout" not in res


# ================================================================================================ roc_reset: the holdout guard
def test_roc_reset_never_opens_a_holdout_after_a_failed_development(tmp_path, monkeypatch):
    C = walk(T=900, N=4, drift=-0.001, seed=21, start="2022-01-01")
    p = make(C)
    monkeypatch.setattr(rr, "load_crypto", lambda: p)
    monkeypatch.setattr(rr, "ma50_replay", lambda: pd.Series(dtype=float))
    monkeypatch.setattr(rr, "bayes_band_replay", lambda: pd.Series(dtype=float))
    opened = tmp_path / "opened.txt"
    out = rr.run_market("crypto", open_holdout=True, reports=tmp_path, draws=2, opened=opened)
    assert out["causality_proof"]["prefix_equal"]
    if not out["development_bar"]["pass"]:
        assert out["holdout_status"].startswith("refused") and not opened.exists() and "holdout" not in out
        assert out["verdict"] == "FAIL"
