"""Offline tests for apex/carry_sameday_and_glide_study.py (synthetic data only; no network, no live import, no real data)."""
from __future__ import annotations

import ast
import gzip
import json
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import carry_sameday_and_glide_study as m

ROOT = Path(__file__).resolve().parents[1]
MOD = ROOT / "apex" / "carry_sameday_and_glide_study.py"


# ------------------------------------------------------------------------------------------------ synthetic panels
def daily_panel(n_days: int = 220, n_coins: int = 20, seed: int = 1, start: str = "2024-01-01"):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=n_days, freq="D")
    cols = [f"C{i:02d}" for i in range(n_coins)]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.03, (n_days, n_coins)), axis=0)), index=idx, columns=cols)
    V = pd.DataFrame(np.exp(rng.normal(15, 1.0, (n_days, n_coins))), index=idx, columns=cols)
    F = pd.DataFrame(rng.normal(1e-4, 2e-4, (n_days, n_coins)), index=idx, columns=cols)
    B = pd.DataFrame(rng.normal(1e-4, 3e-4, (n_days, n_coins)), index=idx, columns=cols)
    return P, V, F, B


def hourly_bars(n_days: int = 80, n_coins: int = 18, seed: int = 2, start: str = "2024-01-01", alpha: float = 0.0, decay_h: float = 3.0):
    """Hourly bars; with alpha > 0 each coin's first hours after 00:00 drift with yesterday's (minus) funding sum: a signal whose value decays."""
    rng = np.random.default_rng(seed)
    hours = pd.date_range(start, periods=n_days * 24, freq="h")
    cols = [f"C{i:02d}" for i in range(n_coins)]
    fund = {c: pd.Series(rng.normal(1e-4, 4e-4, n_days * 3), index=pd.date_range(start, periods=n_days * 3, freq="8h")) for c in cols}
    daily_b = pd.DataFrame({c: s.groupby(s.index.floor("D")).sum() for c, s in fund.items()})
    sig = -daily_b.rolling(7, min_periods=5).sum()
    z = sig.sub(sig.mean(axis=1), axis=0).div(sig.std(axis=1).replace(0, np.nan), axis=0).fillna(0.0)
    ret = rng.normal(0, 0.004, (len(hours), n_coins))
    if alpha:
        h = hours.hour.to_numpy()
        prev = hours.floor("D") - pd.Timedelta(days=1)
        zz = z.reindex(prev).to_numpy()
        zz = np.nan_to_num(zz)
        ret = ret + alpha * zz * np.exp(-h / decay_h)[:, None]
    close = 100 * np.exp(np.cumsum(ret, axis=0))
    bars = {c: pd.DataFrame({"close": close[:, i], "volume": np.exp(rng.normal(12, 0.5, len(hours)))}, index=hours) for i, c in enumerate(cols)}
    hl = {c: pd.Series(rng.normal(1e-5, 2e-5, len(hours)), index=hours + pd.Timedelta(hours=1) + pd.Timedelta(milliseconds=40)) for c in cols}
    return bars, hl, fund


def ohlcv(n_days: int = 150, seed: int = 3, start: str = "2021-06-01", drift: float = 0.0):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=n_days * 24, freq="h")
    r = rng.normal(drift, 0.008, len(idx))
    c = 100 * np.exp(np.cumsum(r))
    o = np.concatenate([[100.0], c[:-1]])
    hi = np.maximum(o, c) * (1 + np.abs(rng.normal(0, 0.002, len(idx))))
    lo = np.minimum(o, c) * (1 - np.abs(rng.normal(0, 0.002, len(idx))))
    return pd.DataFrame({"open": o, "high": hi, "low": lo, "close": c, "volume": np.exp(rng.normal(10, 0.3, len(idx)))}, index=idx)


def gate_reads(start: str = "2026-01-01 00:10", days: int = 30, every_min: int = 60, skip_hours=()):
    t0 = pd.Timestamp(start)
    n = days * 24 * 60 // every_min
    out = [t0 + pd.Timedelta(minutes=every_min * k) for k in range(n)]
    return [t for t in out if t.floor("h") not in set(pd.Timestamp(h) for h in skip_hours)]


def gate_frames(start: str = "2026-01-01", days: int = 31, coins=("A", "B", "C", "D", "E", "F", "G", "H", "I", "J"), missing_share: float = 0.0):
    idx = pd.date_range(start, periods=days, freq="D")
    mem = pd.DataFrame(True, index=idx, columns=list(coins))
    Bp = pd.DataFrame(1e-4, index=idx, columns=list(coins))
    k = int(round(missing_share * len(coins)))
    if k:
        Bp.iloc[:, :k] = np.nan
    return Bp, mem


# ================================================================================================ module invariants
def test_paper_shadow_flags():
    assert m.PAPER_SHADOW_ONLY is True
    assert m.LIVE_ORDER_CAPABLE is False
    assert m.EXECUTION_MODE == "PAPER_SHADOW_ONLY"


def test_no_forbidden_direct_imports():
    tree = ast.parse(MOD.read_text(encoding="utf-8"))
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names.append(("." * node.level) + (node.module or ""))
    bad = ("requests", "urllib", "socket", "http", "aiohttp", "websocket", "apex.live", ".live", "hl_shadow", "hl_edge", "hl_data",
           "cap_study", "carry_timing", "eth_account", "secrets", "keyring")
    for n in names:
        assert not any(n == b or n.startswith(b + ".") or n.endswith("." + b.lstrip(".")) for b in bad), n


def test_no_live_or_network_module_loaded_transitively():
    code = ("import sys, apex.carry_sameday_and_glide_study; "
            "bad=[k for k in sys.modules if k.startswith('apex.live') or k in ('requests','urllib3','websocket','aiohttp') "
            "or k.startswith('apex.fund.hl_shadow') or k in ('apex.hl_edge','apex.hl_data','apex.cap_study')]; print(bad)")
    out = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]", out.stdout


def test_cli_requires_flag():
    assert m.main([]) == 2


# ================================================================================================ exact helpers
def test_dec_quantises_and_rejects_non_finite():
    assert m.dec(0.1) == "0.100000"
    assert m.dec(1.23456789, 4) == "1.2346"
    assert m.dec(float("nan")) is None
    assert m.dec(float("inf")) is None
    assert m.dec(Decimal("2.5"), 0) == "2"           # half-even


def test_ratio_exact_from_counts():
    assert m.ratio(19, 20) == Decimal("0.95")
    assert isinstance(m.ratio(1, 3), Decimal)
    assert m.ratio(3, 0) is None


def test_jsonable_turns_every_float_into_decimal_strings():
    j = m.jsonable({"a": 1.5, "b": [np.float64(2.0), np.int64(3)], "c": Decimal("0.9"), "d": np.bool_(True), "e": float("nan")})
    assert j == {"a": "1.500000", "b": ["2.000000", 3], "c": "0.9", "d": True, "e": None}


def test_snapshot_sha256_ignores_run_time_and_tracks_content():
    a = {"x": 1.0, "ran": "2026-11-29T00:00:00"}
    b = {"x": 1.0, "ran": "2030-01-01T00:00:00"}
    assert m.snapshot_sha256(a) == m.snapshot_sha256(b)
    assert m.snapshot_sha256(a) != m.snapshot_sha256({"x": 1.000001})


def test_prefix_sha256_prefix_semantics():
    a = {"w": np.array([1.0, 2.0, 3.0, 4.0])}
    b = {"w": np.array([1.0, 2.0, 9.0, 4.0])}
    assert m.prefix_sha256(a, 1) == m.prefix_sha256(b, 1)
    assert m.prefix_sha256(a, 2) != m.prefix_sha256(b, 2)
    c = {"w": np.array([np.nan, np.inf, 1.0])}
    d = {"w": np.array([np.inf, np.nan, 1.0])}
    assert m.prefix_sha256(c, 2) == m.prefix_sha256(d, 2)         # every non-finite value hashes the same


def test_validate_frame_rejects_unsorted():
    df = pd.DataFrame({"a": [1.0, 2.0]}, index=pd.to_datetime(["2024-01-02", "2024-01-01"]))
    with pytest.raises(ValueError, match="sorted"):
        m.validate_frame(df, "x")


def test_validate_frame_rejects_duplicates():
    df = pd.DataFrame({"a": [1.0, 2.0]}, index=pd.to_datetime(["2024-01-01", "2024-01-01"]))
    with pytest.raises(ValueError, match="duplicate"):
        m.validate_frame(df, "x")


def test_validate_frame_rejects_inf_and_tz_and_nan():
    df = pd.DataFrame({"a": [1.0, np.inf]}, index=pd.date_range("2024-01-01", periods=2))
    with pytest.raises(ValueError, match="infinite"):
        m.validate_frame(df, "x")
    tz = pd.DataFrame({"a": [1.0, 2.0]}, index=pd.date_range("2024-01-01", periods=2, tz="UTC"))
    with pytest.raises(ValueError, match="naive"):
        m.validate_frame(tz, "x")
    na = pd.DataFrame({"a": [1.0, np.nan]}, index=pd.date_range("2024-01-01", periods=2))
    m.validate_frame(na, "x")
    with pytest.raises(ValueError, match="NaN"):
        m.validate_frame(na, "x", allow_nan=False)


def test_newey_west_matches_paper_ideas():
    from apex.fund import paper_ideas as pi
    x = pd.Series(np.random.default_rng(5).normal(0.001, 0.01, 300))
    assert m.newey_west_t(x) == pytest.approx(pi.newey_west_t(x), rel=1e-12)


def test_max_drawdown_from_slice_start():
    r = pd.Series([0.10, -0.20, 0.05])
    assert m.max_drawdown(r) == pytest.approx(1 - 1.1 * 0.8 / 1.1)
    assert m.max_drawdown(pd.Series([-0.05, 0.01])) == pytest.approx(0.05)


# ================================================================================================ the carry copies equal their originals
def test_universe_and_balanced_equal_hl_edge():
    from apex import hl_edge
    P, V, F, B = daily_panel()
    e1, l1 = m.universe(V)
    e2, l2 = hl_edge.universe(V, 50, 5e5)
    pd.testing.assert_frame_equal(e1, e2)
    pd.testing.assert_frame_equal(l1, l2)
    s = m.lagged_signal(B, 0)
    pd.testing.assert_frame_equal(m.balanced(s), hl_edge.balanced(s))


@pytest.mark.parametrize("days", [m.MONDAY, m.SEVEN, (2,)])
def test_carry_weights_equal_hl_shadow(days):
    from apex.fund import hl_shadow as hs
    P, V, F, B = daily_panel()
    P.iloc[150:, 3] = np.nan                                         # a coin whose data stops
    s = m.lagged_signal(B, 1)
    pd.testing.assert_frame_equal(m.carry_weights(s, P, V, days), hs.carry_weights(s, P, V, days=days))


def test_sleeve_net_and_cost_equal_cap_study():
    from apex import cap_study as cs
    P, V, F, B = daily_panel()
    P.iloc[150:, 3] = np.nan
    w = m.carry_weights(m.lagged_signal(B, 1), P, V, m.MONDAY)
    pd.testing.assert_series_equal(m.sleeve_net(w, P, V, F), cs.sleeve_net(w, P, V, F))
    pd.testing.assert_frame_equal(m.cost_bp_frame(V), cs.cost_bp(V))


def test_live_signal_equals_cap_study_carry_signal():
    from apex import cap_study as cs
    P, V, F, B = daily_panel()
    pd.testing.assert_frame_equal(m.lagged_signal(B, 1), cs.carry_signal(B))
    pd.testing.assert_frame_equal(m.lagged_signal(B, 0), -B.rolling(7, min_periods=5).sum())


def test_sleeve_scale_equals_hl_shadow():
    from apex.fund import hl_shadow as hs
    r = pd.Series(np.random.default_rng(8).normal(0, 0.003, 200), index=pd.date_range("2024-01-01", periods=200))
    pd.testing.assert_series_equal(m.sleeve_scale(r, r.index[0]), hs.sleeve_scale(r, r.index[0]))


def test_scheduled_and_random_schedule_equal_carry_timing():
    from apex import carry_timing as ct
    P, V, F, B = daily_panel()
    s = m.lagged_signal(B, 1)
    tgt = m.target_weights(s, P, V)
    pd.testing.assert_frame_equal(tgt, ct.target_weights(s, P, V))
    for k in range(3):
        pd.testing.assert_series_equal(m.random_schedule(P.index, k), ct.random_schedule(P.index, k))
        pd.testing.assert_frame_equal(m.scheduled(tgt, P, m.random_schedule(P.index, k)), ct.scheduled(tgt, P, ct.random_schedule(P.index, k)))
    mondays = pd.Series(P.index.dayofweek == 0, index=P.index)
    pd.testing.assert_frame_equal(m.scheduled(tgt, P, mondays), m.carry_weights(s, P, V, m.MONDAY))


def test_cost_modes_order_and_unknown_mode():
    P, V, F, B = daily_panel()
    w = m.carry_weights(m.lagged_signal(B, 1), P, V, m.SEVEN)
    taker, double, maker = (m.sleeve_net(w, P, V, F, k).sum() for k in ("taker", "double", "maker"))
    assert maker > taker > double
    with pytest.raises(ValueError):
        m.cost_bp_frame(V, "free")


# ================================================================================================ Study 2: seven tranches at 1x
def test_seven_tranche_weight_conservation():
    P, V, F, B = daily_panel()
    s = m.lagged_signal(B, 1)
    seven = m.carry_weights(s, P, V, m.SEVEN)
    parts = [m.carry_weights(s, P, V, (d,)) for d in range(7)]
    pd.testing.assert_frame_equal(seven, sum(parts) / 7)
    tgt = m.target_weights(s, P, V)
    dvol = np.log(P).diff().rolling(30, min_periods=10).std()
    risk = (tgt.abs() * dvol).sum(axis=1)
    live = risk[risk > 0]
    assert np.allclose(live, m.RISK_UNIT)                            # every full target carries exactly RISK_UNIT of daily risk


def test_seven_tranche_reduces_peak_daily_turnover_and_trades_more_days():
    P, V, F, B = daily_panel(n_days=300)
    s = m.lagged_signal(B, 1)
    a, b = P.index[60], P.index[-1]
    mon = m.turnover_stats(m.carry_weights(s, P, V, m.MONDAY), a, b)
    sev = m.turnover_stats(m.carry_weights(s, P, V, m.SEVEN), a, b)
    assert sev["peak_day"] < mon["peak_day"]
    assert sev["share_days_trading"] > mon["share_days_trading"]
    assert mon["share_days_trading"] <= 1 / 7 + 0.02


def test_monday_book_changes_only_on_mondays_without_delisting():
    P, V, F, B = daily_panel()
    w = m.carry_weights(m.lagged_signal(B, 1), P, V, m.MONDAY)
    ch = w.diff().abs().sum(axis=1)
    assert set(ch[ch > 1e-15].index.dayofweek) <= {0}


def test_vol_targeted_uses_fallback_before_thirty_days():
    r = pd.Series(np.random.default_rng(3).normal(0, 0.003, 60), index=pd.date_range("2024-01-01", periods=60))
    vt = m.vol_targeted(r)
    assert np.allclose(vt.iloc[:30] / r.iloc[:30], m.SLEEVE_SCALE)
    assert not np.allclose(vt.iloc[31:] / r.iloc[31:], m.SLEEVE_SCALE)


def _metrics(seven_sr=1.0, mon_sr=0.5, ctrl=0.6, dbl=0.2, dd=0.05):
    return {"seven": {"vt_1x": {"sharpe": seven_sr, "max_dd": dd, "dsr": 0.1, "trials": 320}, "double_cost": {"vt_1x": {"sharpe": dbl}}},
            "monday": {"vt_1x": {"sharpe": mon_sr}}, "control_vt_1x": {"mean": ctrl}}


@pytest.mark.parametrize("kw,cond", [({"seven_sr": 0.5, "mon_sr": 0.4, "ctrl": 0.3}, "seven_sharpe_above_0.5"), ({"mon_sr": 1.0}, "seven_above_monday"),
                                     ({"ctrl": 1.01}, "seven_at_or_above_control_mean"), ({"dbl": 0.0}, "seven_double_cost_above_0"),
                                     ({"dd": 0.1000001}, "seven_max_dd_within_10pct")])
def test_seven_tranche_bar_each_condition_fails_alone(kw, cond):
    assert m.seven_tranche_bar(_metrics())["pass"] is True
    v = m.seven_tranche_bar(_metrics(**kw))
    assert v["pass"] is False and v["conditions"][cond] is False
    assert sum(not x for x in v["conditions"].values()) == 1


def test_seven_tranche_bar_boundaries_inclusive_where_registered():
    assert m.seven_tranche_bar(_metrics(dd=0.10))["conditions"]["seven_max_dd_within_10pct"] is True
    assert m.seven_tranche_bar(_metrics(ctrl=1.0))["conditions"]["seven_at_or_above_control_mean"] is True


def _ct_panel():
    P, V, F, B = daily_panel(n_days=1100, n_coins=20, seed=11, start="2023-09-01")
    return {"P": P, "V": V, "F": F, "BF": B}


def test_holdout_stays_locked_when_build_check_fails(tmp_path):
    marker = tmp_path / "opened.txt"
    res = m.run_seven_tranche_carry_1x(_ct_panel(), marker=marker, draws=2, now=pd.Timestamp("2026-11-29"))
    assert res["build_check"]["ok"] is False                         # synthetic data cannot reproduce 0.010 / 0.799
    assert res["holdout_status"].startswith("locked")
    assert "holdout_diagnostic" not in res and not marker.exists()
    assert res["verdict"].startswith("FORWARD_ONLY")


def test_holdout_read_once_then_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "BUILD_TOL", 1e9)
    monkeypatch.setattr(m, "seven_tranche_bar", lambda mm: {"conditions": {}, "pass": True, "dsr": 0.0, "dsr_trials": 0, "firm_dsr_gate_met": False})
    marker = tmp_path / "opened.txt"
    a = m.run_seven_tranche_carry_1x(_ct_panel(), marker=marker, draws=2, now=pd.Timestamp("2026-11-29"))
    assert a["holdout_status"] == "read once as a diagnostic"
    assert a["holdout_diagnostic"]["label"].startswith("DIAGNOSTIC ONLY")
    assert marker.read_text(encoding="utf-8").split()[0] == m.NAME
    b = m.run_seven_tranche_carry_1x(_ct_panel(), marker=marker, draws=2, now=pd.Timestamp("2026-11-30"))
    assert b["holdout_status"].startswith("refused") and "holdout_diagnostic" not in b


def test_dev_reads_nothing_after_dev_end():
    data = _ct_panel()
    cut = m.cut_panel(data, m.CT_DEV_END)
    assert all(v.index.max() <= m.CT_DEV_END for v in cut.values())
    d2 = {k: v.copy() for k, v in data.items()}
    for k in d2:
        d2[k].loc[d2[k].index > m.CT_DEV_END] = d2[k].loc[d2[k].index > m.CT_DEV_END].to_numpy()[::-1]
    a = m.seven_tranche_measure(m.cut_panel(data, m.CT_DEV_END), m.CT_START, m.CT_DEV_END, draws=2)
    b = m.seven_tranche_measure(m.cut_panel(d2, m.CT_DEV_END), m.CT_START, m.CT_DEV_END, draws=2)
    assert a["seven"]["vt_1x"]["sharpe"] == b["seven"]["vt_1x"]["sharpe"]


def test_run_seven_tranche_rejects_inf_input():
    data = _ct_panel()
    data["P"].iloc[5, 2] = np.inf
    with pytest.raises(ValueError, match="infinite"):
        m.run_seven_tranche_carry_1x(data, marker=None, draws=1)


# ================================================================================================ Study 1: lag shortfall
def _hp(**kw):
    bars, hl, fund = hourly_bars(**kw)
    return m.hourly_panel(bars, hl, fund)


def test_hourly_panel_daily_close_is_the_2300_bar_close():
    bars, hl, fund = hourly_bars(n_days=20)
    p = m.hourly_panel(bars, hl, fund)
    c = bars["C00"]["close"]
    assert p["P"]["C00"].iloc[3] == c[c.index == p["P"].index[3] + pd.Timedelta(hours=23)].iloc[0]
    assert p["X"].index[0] == c.index[0] + pd.Timedelta(hours=1)


def test_hourly_book_delay0_equals_sleeve_net_price_and_funding():
    p = _hp(n_days=60)
    w = m.carry_weights(m.lagged_signal(p["B"], 0).reindex(index=p["P"].index, columns=p["P"].columns), p["P"], p["V"], m.SEVEN)
    hb = m.hourly_book(w, p["X"], p["V"], p["Fh"], 0)
    Fd = p["Fh"].groupby(p["Fh"].index.floor("D")).sum(min_count=1).reindex(p["P"].index)
    held = w.shift(1).fillna(0.0)
    price = (held * p["P"].pct_change(fill_method=None).fillna(0.0)).sum(axis=1)
    fund = -(held * Fd.reindex_like(held).fillna(0.0)).sum(axis=1)
    assert np.allclose(hb["price"].to_numpy()[1:], price.to_numpy()[1:], atol=1e-15)
    assert np.allclose(hb["funding"].to_numpy(), fund.to_numpy(), atol=1e-15)


def test_hourly_book_delay0_total_cost_equals_sleeve_net_cost_one_day_later():
    p = _hp(n_days=60)
    w = m.carry_weights(m.lagged_signal(p["B"], 0).reindex(index=p["P"].index, columns=p["P"].columns), p["P"], p["V"], m.MONDAY)
    hb = m.hourly_book(w, p["X"], p["V"], p["Fh"], 0)
    cost_daily = (w.diff().abs().fillna(0.0) * m.cost_bp_frame(p["V"]).reindex_like(w) * 1e-4).sum(axis=1)
    assert np.allclose(hb["cost"].to_numpy()[1:], cost_daily.to_numpy()[:-1], atol=1e-15)


def test_hourly_book_delay24_equals_delay0_on_weights_one_day_late():
    p = _hp(n_days=50)
    w = m.carry_weights(m.lagged_signal(p["B"], 0).reindex(index=p["P"].index, columns=p["P"].columns), p["P"], p["V"], m.SEVEN)
    a = m.hourly_book(w, p["X"], p["V"], p["Fh"], 24)
    b = m.hourly_book(w.shift(1).fillna(0.0), p["X"], p["V"], p["Fh"], 0)
    pd.testing.assert_frame_equal(a, b)


def test_hourly_funding_split_at_the_fill():
    days = pd.date_range("2024-01-01", periods=4, freq="D")
    w = pd.DataFrame({"A": [1.0, -1.0, -1.0, -1.0]}, index=days)
    X = pd.DataFrame({"A": 100.0}, index=pd.date_range("2024-01-01", periods=24 * 5, freq="h"))
    Fh = pd.DataFrame({"A": 0.0}, index=X.index)
    Fh.loc[pd.Timestamp("2024-01-03 03:00"), "A"] = 1e-3                # before a 6h fill on day 3: old weight (+1)
    Fh.loc[pd.Timestamp("2024-01-03 09:00"), "A"] = 2e-3                # after it: new weight (-1)
    V = pd.DataFrame({"A": 1e9}, index=days)
    hb = m.hourly_book(w, X, V, Fh, 6)
    assert hb.loc["2024-01-03", "funding"] == pytest.approx(-(1.0 * 1e-3) - (-1.0 * 2e-3))


def test_lag_shortfall_monotone_on_synthetic_decaying_signal():
    p = _hp(n_days=120, alpha=0.004, decay_h=4.0, seed=21)
    rets = {}
    s = m.lagged_signal(p["B"], 0).reindex(index=p["P"].index, columns=p["P"].columns)
    w = m.carry_weights(s, p["P"], p["V"], m.SEVEN)
    for d in m.DELAYS_H:
        rets[d] = m.hourly_book(w, p["X"], p["V"], p["Fh"], d)["ret"].iloc[40:].mean()
    assert rets[0] > rets[6] > rets[12] > rets[24]


def test_lag_shortfall_signal_lag_costs_on_decaying_signal():
    p = _hp(n_days=120, alpha=0.004, decay_h=30.0, seed=22)
    res = m.audit_carry_sameday_lag_shortfall(p, "hourly", p["P"].index[40], p["P"].index[-2], schedules={"seven": m.SEVEN})
    cells = res["seven"]["cells"]
    assert cells["L0_d0h"]["shortfall_bp_a_year_vs_sameday_0h"] == 0.0
    assert cells["L1_d0h"]["shortfall_bp_a_year_vs_sameday_0h"] > 0
    assert cells["L1_d24h"]["shortfall_bp_a_year_vs_sameday_0h"] > cells["L1_d0h"]["shortfall_bp_a_year_vs_sameday_0h"]
    rec = res["seven"]["recovered"]
    assert set(rec) == {"home_pc_L1_6h", "home_pc_L1_12h", "home_pc_L1_24h"}
    r = rec["home_pc_L1_24h"]
    assert r["recovered_bp_a_year"] == pytest.approx(r["of_which_signal_lag_bp"] + r["of_which_fill_delay_bp"], rel=1e-9)
    assert res["prefix_proof"]["ok"] is True


def test_daily_audit_has_only_whole_day_delays():
    P, V, F, B = daily_panel(n_days=200)
    res = m.audit_carry_sameday_lag_shortfall({"P": P, "V": V, "F": F, "B": B}, "daily", P.index[40], P.index[-1])
    assert set(res["monday"]["cells"]) == {"L0_d0h", "L0_d24h", "L1_d0h", "L1_d24h"}
    assert set(res["monday"]["recovered"]) == {"home_pc_L1_24h"}
    assert res["prefix_proof"]["ok"] is True


def test_hourly_book_rejects_bad_inputs():
    p = _hp(n_days=30)
    w = m.carry_weights(m.lagged_signal(p["B"], 0).reindex(index=p["P"].index, columns=p["P"].columns), p["P"], p["V"], m.MONDAY)
    with pytest.raises(ValueError):
        m.hourly_book(w, p["X"], p["V"], p["Fh"], -1)
    X = p["X"].copy()
    X.iloc[10, 0] = np.inf
    with pytest.raises(ValueError, match="infinite"):
        m.hourly_book(w, X, p["V"], p["Fh"], 6)
    with pytest.raises(ValueError, match="sorted"):
        m.hourly_book(w, p["X"].iloc[::-1], p["V"], p["Fh"], 6)


def test_hourly_book_counts_price_gaps():
    p = _hp(n_days=40)
    w = m.carry_weights(m.lagged_signal(p["B"], 0).reindex(index=p["P"].index, columns=p["P"].columns), p["P"], p["V"], m.SEVEN)
    X = p["X"].copy()
    X.loc[X.index.hour == 6] = np.nan
    assert m.hourly_book(w, p["X"], p["V"], p["Fh"], 6).attrs["gaps"] == 0
    assert m.hourly_book(w, X, p["V"], p["Fh"], 6).attrs["gaps"] > 0


def test_lag_prefix_proof_detects_lookahead(monkeypatch):
    P, V, F, B = daily_panel(n_days=200)
    ok = m.lag_prefix_proof(P, V, B, P.index[120])
    assert ok["ok"] is True and ok["full_differs"] is True
    monkeypatch.setattr(m, "lagged_signal", lambda b, lag: -b.rolling(7, min_periods=5).sum().shift(-1))   # reads tomorrow's funding
    leaky = m.lag_prefix_proof(P, V, B, P.index[120])
    assert leaky["ok"] is False


def test_hourly_panel_requires_complete_sources():
    bars, hl, fund = hourly_bars(n_days=10)
    with pytest.raises(ValueError):
        m.hourly_panel(bars, {}, fund)


# ================================================================================================ Phase-A coverage gate
AS_OF = pd.Timestamp("2026-01-31 00:30")


def test_gate_ready_when_every_condition_holds():
    Bp, mem = gate_frames()
    g = m.evaluate_phase_a_coverage_gate(gate_reads(), AS_OF, Bp=Bp, membership=mem, binance_listed=set(mem.columns), registered_verdict="PASS")
    assert g["status"] == m.READY, g["reasons"]
    assert g["conditions"]["C3_forward_days"]["value"] >= 28
    assert isinstance(g["conditions"]["C1_capture_completeness"]["value"], Decimal)
    assert isinstance(g["conditions"]["C4_coin_universe_overlap"]["value"], Decimal)


def test_gate_collecting_before_28_days():
    Bp, mem = gate_frames()
    g = m.evaluate_phase_a_coverage_gate(gate_reads(days=10), pd.Timestamp("2026-01-11 00:30"), Bp=Bp, membership=mem,
                                         binance_listed=set(mem.columns), registered_verdict="PASS")
    assert g["status"] == m.COLLECTING
    assert any(r.startswith("C3") for r in g["reasons"])


def test_gate_min_days_boundary_exactly_28():
    Bp, mem = gate_frames()
    reads = gate_reads(start="2026-01-01 00:10", days=29)
    g = m.evaluate_phase_a_coverage_gate(reads, pd.Timestamp("2026-01-29 00:30"), Bp=Bp, membership=mem, binance_listed=set(mem.columns),
                                         registered_verdict="PASS")
    assert g["conditions"]["C3_forward_days"]["value"] == 27 and g["status"] == m.COLLECTING
    g = m.evaluate_phase_a_coverage_gate(reads, pd.Timestamp("2026-01-30 00:30"), Bp=Bp, membership=mem, binance_listed=set(mem.columns),
                                         registered_verdict="PASS")
    assert g["conditions"]["C3_forward_days"]["value"] == 28 and g["status"] == m.READY


def test_gate_collecting_while_registered_phase_a_waits():
    Bp, mem = gate_frames()
    g = m.evaluate_phase_a_coverage_gate(gate_reads(), AS_OF, Bp=Bp, membership=mem, binance_listed=set(mem.columns), registered_verdict="WAITING")
    assert g["status"] == m.COLLECTING and any(r.startswith("C5") for r in g["reasons"])
    g = m.evaluate_phase_a_coverage_gate(gate_reads(), AS_OF, Bp=Bp, membership=mem, binance_listed=set(mem.columns), registered_verdict=None)
    assert g["status"] == m.COLLECTING


def test_gate_blocked_when_registered_phase_a_fails():
    Bp, mem = gate_frames()
    g = m.evaluate_phase_a_coverage_gate(gate_reads(), AS_OF, Bp=Bp, membership=mem, binance_listed=set(mem.columns), registered_verdict="FAIL")
    assert g["status"] == m.BLOCKED


def test_gate_completeness_boundary():
    Bp, mem = gate_frames()
    reads_all = gate_reads(days=30)
    hours = sorted(set(pd.DatetimeIndex(reads_all).floor("h")))
    total = len(pd.date_range(pd.Timestamp(reads_all[0]).floor("h"), AS_OF.floor("h"), freq="h", inclusive="left"))
    allowed_missing = total - int(np.ceil(0.95 * total))
    # drop isolated hours only (never two in a row), so no gap exceeds 2 h
    drop_ok = hours[5:5 + 3 * allowed_missing:3][:allowed_missing]
    g = m.evaluate_phase_a_coverage_gate([t for t in reads_all if t.floor("h") not in set(drop_ok)], AS_OF, Bp=Bp, membership=mem,
                                         binance_listed=set(mem.columns), registered_verdict="PASS")
    assert g["conditions"]["C1_capture_completeness"]["value"] >= Decimal("0.95")
    assert g["status"] == m.READY, g["reasons"]
    drop_bad = hours[5:5 + 3 * (allowed_missing + 1):3][:allowed_missing + 1]
    g = m.evaluate_phase_a_coverage_gate([t for t in reads_all if t.floor("h") not in set(drop_bad)], AS_OF, Bp=Bp, membership=mem,
                                         binance_listed=set(mem.columns), registered_verdict="PASS")
    assert g["conditions"]["C1_capture_completeness"]["value"] < Decimal("0.95")
    assert g["status"] == m.BLOCKED and any(r.startswith("C1") for r in g["reasons"])


def test_gate_stale_recorder_at_as_of_boundary():
    Bp, mem = gate_frames()
    reads = gate_reads(days=30)
    last = reads[-1]
    ok = m.evaluate_phase_a_coverage_gate(reads, last + pd.Timedelta(hours=2), Bp=Bp, membership=mem, binance_listed=set(mem.columns),
                                          registered_verdict="PASS")
    assert ok["conditions"]["C2_staleness"]["ok"] is True
    bad = m.evaluate_phase_a_coverage_gate(reads, last + pd.Timedelta(hours=2, seconds=1), Bp=Bp, membership=mem,
                                           binance_listed=set(mem.columns), registered_verdict="PASS")
    assert bad["status"] == m.BLOCKED and any("stale" in r for r in bad["reasons"])


def test_gate_gap_over_two_hours_restarts_the_clock():
    Bp, mem = gate_frames()
    reads = gate_reads(days=30)
    cut0, cut1 = pd.Timestamp("2026-01-15 05:00"), pd.Timestamp("2026-01-15 08:00")
    gapped = [t for t in reads if not (cut0 <= t < cut1)]
    g = m.evaluate_phase_a_coverage_gate(gapped, AS_OF, Bp=Bp, membership=mem, binance_listed=set(mem.columns), registered_verdict="PASS")
    assert g["restarted_from"] is not None and pd.Timestamp(g["restarted_from"]) >= cut1
    assert g["status"] == m.COLLECTING and g["conditions"]["C3_forward_days"]["value"] < 28
    assert len(g["gaps_over_2h_full_record"]) == 1
    full = m.evaluate_phase_a_coverage_gate(gapped, AS_OF, Bp=Bp, membership=mem, binance_listed=set(mem.columns), registered_verdict="PASS",
                                            restart_after_gap=False)
    assert full["status"] == m.BLOCKED and full["conditions"]["C2_staleness"]["gaps_over_2h_in_window"] == 1


def test_gate_gap_of_exactly_two_hours_is_not_stale():
    Bp, mem = gate_frames()
    reads = gate_reads(days=30)
    t = pd.Timestamp("2026-01-15 05:10")
    gapped = [x for x in reads if x != t]                             # 04:10 -> 06:10: exactly 2 h
    g = m.evaluate_phase_a_coverage_gate(gapped, AS_OF, Bp=Bp, membership=mem, binance_listed=set(mem.columns), registered_verdict="PASS",
                                         restart_after_gap=False)
    assert g["conditions"]["C2_staleness"]["gaps_over_2h_in_window"] == 0
    assert g["status"] == m.READY, g["reasons"]


def test_gate_overlap_boundary():
    reads = gate_reads(days=30)
    Bp, mem = gate_frames(missing_share=0.1)                          # 1 of 10 missing: exactly 0.90
    g = m.evaluate_phase_a_coverage_gate(reads, AS_OF, Bp=Bp, membership=mem, binance_listed=set(mem.columns), registered_verdict="PASS")
    assert g["conditions"]["C4_coin_universe_overlap"]["value"] == Decimal("0.9")
    assert g["status"] == m.READY
    Bp, mem = gate_frames(missing_share=0.2)
    g = m.evaluate_phase_a_coverage_gate(reads, AS_OF, Bp=Bp, membership=mem, binance_listed=set(mem.columns), registered_verdict="PASS")
    assert g["status"] == m.BLOCKED and any(r.startswith("C4") for r in g["reasons"])


def test_gate_overlap_counts_only_binance_listed_coins_but_reports_registered_coverage():
    reads = gate_reads(days=30)
    Bp, mem = gate_frames(missing_share=0.3)                          # A, B, C never have a Binance prediction ...
    listed = set(mem.columns) - {"A", "B", "C"}                       # ... because Binance does not list them
    g = m.evaluate_phase_a_coverage_gate(reads, AS_OF, Bp=Bp, membership=mem, binance_listed=listed, registered_verdict="PASS")
    c4 = g["conditions"]["C4_coin_universe_overlap"]
    assert c4["value"] == Decimal(1) and c4["registered_all_coin_coverage"] == Decimal("0.7")
    assert g["status"] == m.READY


@pytest.mark.parametrize("bad", ["unsorted", "duplicate", "tz", "nat"])
def test_gate_blocks_invalid_reads(bad):
    Bp, mem = gate_frames()
    reads = gate_reads(days=30)
    if bad == "unsorted":
        reads = reads[::-1]
    elif bad == "duplicate":
        reads = reads + [reads[-1]]
    elif bad == "tz":
        reads = [t.tz_localize("UTC") for t in reads]
    else:
        reads = reads[:-1] + [pd.NaT]
    g = m.evaluate_phase_a_coverage_gate(reads, AS_OF, Bp=Bp, membership=mem, binance_listed=set(mem.columns), registered_verdict="PASS")
    assert g["status"] == m.BLOCKED and g["reasons"][0].startswith("invalid input")


@pytest.mark.parametrize("val", [np.inf, -np.inf])
def test_gate_blocks_non_finite_predictions(val):
    Bp, mem = gate_frames()
    Bp.iloc[3, 2] = val
    g = m.evaluate_phase_a_coverage_gate(gate_reads(), AS_OF, Bp=Bp, membership=mem, binance_listed=set(mem.columns), registered_verdict="PASS")
    assert g["status"] == m.BLOCKED


def test_gate_blocks_unknown_verdict_and_empty_record():
    Bp, mem = gate_frames()
    assert m.evaluate_phase_a_coverage_gate(gate_reads(), AS_OF, Bp=Bp, membership=mem, registered_verdict="MAYBE")["status"] == m.BLOCKED
    assert m.evaluate_phase_a_coverage_gate([], AS_OF)["status"] == m.BLOCKED
    assert m.evaluate_phase_a_coverage_gate(gate_reads(start="2026-03-01"), AS_OF)["status"] == m.BLOCKED     # every read after as_of


def test_gate_ignores_reads_after_as_of():
    Bp, mem = gate_frames()
    kw = dict(Bp=Bp, membership=mem, binance_listed=set(mem.columns), registered_verdict="PASS")
    p = m.gate_prefix_proof(gate_reads(), AS_OF, **kw)
    assert p["ok"] is True


def test_gate_never_ready_without_registered_pass_even_when_perfect():
    Bp, mem = gate_frames()
    for v in ("WAITING", "FAIL", None):
        g = m.evaluate_phase_a_coverage_gate(gate_reads(), AS_OF, Bp=Bp, membership=mem, binance_listed=set(mem.columns), registered_verdict=v)
        assert g["status"] != m.READY


def _pred_frame(seed=4):
    rng = np.random.default_rng(seed)
    rows = []
    for c in ["BTC", "ETH", "SOL"]:
        for s in pd.date_range("2026-01-01", periods=30, freq="8h"):
            for lead in (3.0, 1.5, 0.5, -0.5):
                rows.append((s - pd.Timedelta(hours=lead), c, float(rng.normal(1e-4, 1e-4)), s, 8.0))
    return pd.DataFrame(rows, columns=m.PRED_COLS)


def test_at_settlement_and_predicted_daily_equal_paper_ideas():
    from apex.fund import paper_ideas as pi
    pred = _pred_frame()
    a, b = m.at_settlement(pred), pi.at_settlement(pred)
    pd.testing.assert_frame_equal(a.reset_index(drop=True), b.reset_index(drop=True))
    assert (a["settle"] - a["read_at"]).max() <= pd.Timedelta(hours=2)
    pd.testing.assert_frame_equal(m.predicted_daily(a), pi.predicted_daily(b))


def test_phase_a_registered_equals_paper_ideas():
    from apex.fund import paper_ideas as pi
    rng = np.random.default_rng(9)
    coins = [f"C{i}" for i in range(16)]
    days = pd.date_range("2026-01-01", periods=45, freq="D")
    Bp = pd.DataFrame(rng.normal(3e-4, 2e-4, (45, 16)), index=days, columns=coins)
    settled = {c: pd.Series(rng.normal(1e-4, 1e-4, 45 * 3), index=pd.date_range("2026-01-01", periods=45 * 3, freq="8h")) for c in coins}
    mem = pd.DataFrame(True, index=days, columns=coins)
    sp = pd.DataFrame([(s - pd.Timedelta(hours=1), c, v, s, 8.0) for c, ser in settled.items() for s, v in ser.items()], columns=m.PRED_COLS)
    assert m.phase_a_registered(sp, Bp, settled, mem, days[0]) == pi.phase_a(sp, Bp, settled, mem, days[0])


def test_parse_recorder_day_skips_torn_and_pre_binance_rows(tmp_path):
    f = tmp_path / "2026-11-27.jsonl.gz"
    rows = [{"read_at": "2026-11-27T02:22:24+00:00", "symbol": "BTC", "rate": 1e-5, "bin_rate": 5e-5, "bin_next_ms": 1795752000000, "bin_interval_h": 8},
            {"read_at": "2026-11-27T02:22:24+00:00", "symbol": "OLD", "rate": 1e-5},
            {"read_at": "2026-11-27T03:22:24+00:00", "symbol": "ETH", "rate": 1e-5, "bin_rate": -1e-5, "bin_next_ms": 1795752000000, "bin_interval_h": None}]
    with gzip.open(f, "wt", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
        fh.write('{"read_at": "2026-11-27T04:00:00+00:00", "symb')     # torn line
    df, reads = m.parse_recorder_day(f)
    assert list(df["coin"]) == ["BTC", "ETH"]
    assert reads == [pd.Timestamp("2026-11-27 02:22:24"), pd.Timestamp("2026-11-27 03:22:24")]
    assert df["read_at"].dt.tz is None and np.isnan(df["interval_h"].iloc[1])


# ================================================================================================ Study 3: bayes_band x regime gates
def test_sticky_np_equals_bayes_v2_sticky():
    from apex import bayes_v2 as bv
    w = pd.Series(np.random.default_rng(1).normal(0, 1, 500) * (np.random.default_rng(2).random(500) > 0.3))
    assert np.array_equal(m.sticky_np(w.to_numpy()), bv.sticky(w).to_numpy())
    with pytest.raises(ValueError):
        m.sticky_np(np.array([0.1, np.nan]))


def test_bb_wanted_then_sticky_equals_bayes_band_audit_weights():
    from apex import bayes_band_audit as bba
    raw = ohlcv(n_days=90, seed=7, drift=0.0004)
    for n in m.BB_LENGTHS:
        d, w = m.bb_wanted(raw, n)
        d2, w2 = bba.weights(raw, n, {})
        assert d.index.equals(d2.index)
        assert np.array_equal(m.sticky_np(w.to_numpy()), w2.to_numpy())


def test_slot_daily_equals_bayes_band_audit_components_net():
    from apex import bayes_band_audit as bba
    raw = ohlcv(n_days=90, seed=8, drift=0.0003)
    d, w2 = bba.weights(raw, 60, {})
    rate = pd.Series(np.random.default_rng(3).normal(1e-4, 1e-4, 270), index=pd.date_range(raw.index[0], periods=270, freq="8h") + pd.Timedelta(milliseconds=3))
    days = pd.date_range(d.index[0].floor("D"), d.index[-1].floor("D"), freq="D")
    parts = m.slot_daily(d.index, d["open"].to_numpy(), w2.to_numpy(), rate, days)
    ref = bba.net(bba.components(d, w2, rate)).reindex(days, fill_value=0.0)
    assert np.allclose(m.bb_net(parts, days).to_numpy(), ref.to_numpy(), atol=1e-14)
    ref2 = bba.net(bba.components(d, w2, rate), side_bp=9.0).reindex(days, fill_value=0.0)
    assert np.allclose(m.bb_net(parts, days, side_bp=9.0).to_numpy(), ref2.to_numpy(), atol=1e-14)


def test_entry_filter_blocks_entries_and_waits_for_allowed_bar():
    w = np.array([0.0, 0.5, 0.5, 0.6, 0.0, 0.0])
    allowed = np.array([False, False, False, True, False, False])
    assert m.entry_filter(w, allowed).tolist() == [0.0, 0.0, 0.0, 0.6, 0.0, 0.0]


def test_entry_filter_never_blocks_exits_reductions_or_resizes():
    w = np.array([0.5, 0.7, 0.3, 0.0, -0.4])
    allowed = np.array([True, False, False, False, False])
    assert m.entry_filter(w, allowed).tolist() == [0.5, 0.7, 0.3, 0.0, 0.0]


def test_entry_filter_flip_exits_then_waits():
    w = np.array([0.5, -0.5, -0.5, -0.5])
    allowed = np.array([True, False, False, True])
    assert m.entry_filter(w, allowed).tolist() == [0.5, 0.0, 0.0, -0.5]
    with pytest.raises(ValueError):
        m.entry_filter(w, allowed[:2])


def test_gate_g1_is_causal_and_warms_up():
    c = pd.Series(np.linspace(100, 200, 260), index=pd.date_range("2020-01-01", periods=260, freq="D"))
    g = m.gate_g1(c)
    assert g.iloc[:199].isna().all() and g.iloc[199:].eq(1.0).all()
    c2 = c.copy()
    c2.iloc[230:] = 1.0                                               # a crash later
    g2 = m.gate_g1(c2)
    pd.testing.assert_series_equal(g.iloc[:230], g2.iloc[:230])
    assert g2.iloc[230:].eq(0.0).all()


def test_gate_g1_fails_closed_on_nan_close():
    c = pd.Series(np.linspace(100, 200, 260), index=pd.date_range("2020-01-01", periods=260, freq="D"))
    c.iloc[250] = np.nan
    g = m.gate_g1(c)
    assert g.iloc[250] == 0.0 or np.isnan(g.iloc[250])
    assert g.iloc[250] != 1.0


def test_gate_g2_multiplier_bounds_and_warm_up():
    rng = np.random.default_rng(4)
    r = np.concatenate([rng.normal(0, 0.01, 400), rng.normal(0, 0.05, 100)])
    c = pd.Series(100 * np.exp(np.cumsum(r)), index=pd.date_range("2020-01-01", periods=500, freq="D"))
    k = m.gate_g2(c)
    warm = k.dropna()
    assert ((warm >= 0) & (warm <= 1)).all()
    assert k.iloc[:VOL_WARM].isna().all()
    assert warm.iloc[-30:].mean() < 0.6                               # the vol spike is throttled


VOL_WARM = m.VOL_DAYS + m.VOL_MED_MIN - 1


def test_gate_at_decisions_uses_the_last_completed_day():
    state = pd.Series([1.0, 0.0, 1.0], index=pd.date_range("2024-01-01", periods=3, freq="D"))
    bars = pd.DatetimeIndex(["2024-01-02 16:00", "2024-01-02 20:00", "2024-01-03 00:00"])
    # 16:00 bar closes 20:00 on 01-02: last completed day 01-01 (1). 20:00 bar closes 24:00: day 01-02 (0). 01-03 00:00 closes 04:00: 01-02 (0).
    assert m.gate_at_decisions(state, bars).tolist() == [1.0, 0.0, 0.0]
    assert m.gate_at_decisions(state, pd.DatetimeIndex(["2023-12-30 00:00"])).tolist() == [1.0]     # unknown -> the gate does not act


def test_rotate_state_keeps_values_and_warm_up():
    s = pd.Series(np.r_[np.full(10, np.nan), np.arange(200.0)], index=pd.date_range("2020-01-01", periods=210, freq="D"))
    r = m.rotate_state(s, 3, 1)
    assert r.iloc[:10].isna().all()
    assert sorted(r.dropna().tolist()) == sorted(s.dropna().tolist())
    assert not r.equals(s)
    assert r.equals(m.rotate_state(s, 3, 1))


def test_g_transform_base_equals_sticky_and_g1_zero_flattens():
    raw = ohlcv(n_days=60, seed=9)
    d, w = m.bb_wanted(raw, 30)
    s = {"index": d.index, "wanted": w.to_numpy(float)}
    assert np.array_equal(m.g_transform("base")(s), m.sticky_np(w.to_numpy()))
    off = pd.Series(0.0, index=pd.date_range(d.index[0].floor("D") - pd.Timedelta(days=2), d.index[-1].floor("D"), freq="D"))
    assert np.all(m.g_transform("g1", off)(s) == 0.0)
    with pytest.raises(ValueError):
        m.g_transform("g9")(s)


def test_bb_prefix_proof_on_synthetic_bars():
    bars = {f"X{i}": ohlcv(n_days=80, seed=30 + i, start="2021-11-01") for i in range(3)}
    btc = bars["X0"]["close"].resample("1D").last()
    p = m.bb_prefix_proof(bars, btc, pd.Timestamp("2021-12-20 03:00"))
    assert p["ok"] is True and p["full_differs"] is True
    with pytest.raises(ValueError):
        m.bb_prefix_proof(bars, btc, pd.Timestamp("2021-12-20 05:00"))


def _series(vals, start="2020-01-01"):
    return pd.Series(vals, index=pd.date_range(start, periods=len(vals), freq="D"))


def test_bayes_band_gate_bar_logic():
    rng = np.random.default_rng(12)
    base = {"dev_2020_2024": _series(rng.normal(0.0005, 0.01, 400)), "check_2025": _series(rng.normal(-0.001, 0.01, 200), "2025-01-01")}
    better = {"dev_2020_2024": base["dev_2020_2024"] * 0.5 + 0.0008, "check_2025": base["check_2025"] * 0.5 + 0.002}
    v = m.bayes_band_gate_bar(better, base, control_p95=0.1, ranks_first=None, dev_double=better["dev_2020_2024"])
    assert v["pass"] is True
    v = m.bayes_band_gate_bar(better, base, control_p95=99.0, ranks_first=None, dev_double=better["dev_2020_2024"])
    assert v["pass"] is False and v["conditions"]["control_dev_sharpe_above_p95"] is False
    v = m.bayes_band_gate_bar(better, base, control_p95=None, ranks_first=False, dev_double=better["dev_2020_2024"])
    assert v["conditions"]["control_us_pair_ranks_first_of_15"] is False
    v = m.bayes_band_gate_bar(base, base, control_p95=-9, ranks_first=None, dev_double=base["dev_2020_2024"])
    assert v["conditions"]["dev_sharpe_above_ungated"] is False


def test_run_bayes_band_regime_coupling_end_to_end_small():
    mk = lambda n, s, st, dr: {f"K{i}": ohlcv(n_days=n, seed=s + i, start=st, drift=dr) for i in range(2)}
    periods = {"test": (mk(70, 40, "2021-10-01", 0.0002), None), "build": (mk(70, 50, "2024-11-01", -0.0001), None),
               "y2026": (mk(50, 60, "2026-01-01", 0.0001), None), "fresh": (mk(50, 70, "2022-01-01", 0.0), None)}
    btc = pd.concat([periods["test"][0]["K0"]["close"], periods["build"][0]["K0"]["close"], periods["y2026"][0]["K0"]["close"]]).resample("1D").last().dropna()
    btc = pd.Series(np.linspace(100, 300, 300), index=pd.date_range("2021-01-01", periods=300, freq="D")).combine_first(btc)
    res = m.run_bayes_band_regime_coupling(None, draws=2, periods=periods, btc=btc, proof_cut=pd.Timestamp("2021-11-20 03:00"))
    assert set(res["bars"]) == {"g1_btc_ma200", "g2_vol_throttle", "g3_s3_us_entry"}
    assert len(res["controls"]["g3_s3_us_entry"]["pairs_dev_sharpe"]) == 15
    assert res["prefix_proof"]["ok"] is True
    assert set(res["books"]["base"]) == {"dev_2020_2024", "check_2025", "seen_2026", "fresh_2020_2023"}
    assert res["slots"]["test"] == 2 * len(m.BB_LENGTHS)


def test_bb_prepare_rejects_inf_bars():
    raw = ohlcv(n_days=40, seed=5)
    raw.iloc[10, 3] = np.inf
    with pytest.raises(ValueError, match="infinite"):
        m.bb_prepare({"Z": raw}, {}, None)


def test_bb_funding_reads_both_sources(tmp_path):
    (tmp_path / "data/funding_early").mkdir(parents=True)
    (tmp_path / "data/funding").mkdir(parents=True)
    a = pd.DataFrame({"rate": [1e-4, 2e-4]}, index=pd.DatetimeIndex([pd.Timestamp("2021-01-01 00:00:00.003"), pd.Timestamp("2021-01-01 08:00:00")]))
    b = pd.DataFrame({"rate": [3e-4, 4e-4]}, index=pd.DatetimeIndex([pd.Timestamp("2021-01-01 08:00:00.9"), pd.Timestamp("2024-01-01 00:00")]))
    a.to_parquet(tmp_path / "data/funding_early/ZZ.parquet")
    b.to_parquet(tmp_path / "data/funding/binance_ZZUSDT.parquet")
    s = m.bb_funding(tmp_path, "ZZ")
    assert s.index.is_unique and len(s) == 3 and s.loc["2021-01-01 08:00:00"] == 3e-4
    assert m.bb_funding(tmp_path, "NONE").empty


# ================================================================================================ report plumbing
def test_strip_drops_frames_and_summary_runs():
    res = {"study": m.NAME, "as_of": "2026-11-29", "trials_now": 320, "x": pd.DataFrame({"a": [1]}), "y": {"z": pd.Series([1.0]), "k": 1.0}}
    s = m._strip(res)
    assert "x" not in s and "z" not in s["y"] and s["y"]["k"] == 1.0
    s["snapshot_sha256"] = m.snapshot_sha256(s)
    assert m._summary(s)[0].startswith(m.NAME)
