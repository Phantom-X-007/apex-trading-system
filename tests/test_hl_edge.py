"""The Hyperliquid edge tests: each of these guards a fault that really happened, or a rule that must not move."""
import ast
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex.fund import hl_shadow
from apex.hl_edge import balanced, carry_book, carry_positions, load_carry, twr, universe
from apex.hl_search2 import margin_charges, rotation_positions, spread_positions
from apex.hl_wallets import positions

IDX = pd.date_range("2026-01-01", periods=120, freq="D")


def test_book_has_the_same_count_each_side():
    """Percentile cut-offs gave 17 longs and 16 shorts at 50 coins: a hidden net long, and random signals scored +0.68."""
    for n in (15, 16, 17, 49, 50, 51):
        s = pd.DataFrame(np.random.default_rng(n).standard_normal((5, n)))
        b = balanced(s)
        assert ((b > 0).sum(axis=1) == (b < 0).sum(axis=1)).all()
        assert ((b > 0).sum(axis=1) == n // 3).all()


def test_book_is_flat_with_too_few_coins():
    """One long and no short at 2 coins is what made 2023 look like Sharpe 4.86."""
    s = pd.DataFrame(np.random.default_rng(1).standard_normal((3, 14)))
    assert (balanced(s) == 0).all().all()


def test_book_ignores_coins_without_a_signal():
    s = pd.DataFrame(np.random.default_rng(2).standard_normal((1, 30)))
    s.iloc[0, :10] = np.nan
    b = balanced(s)
    assert (b.iloc[0, :10] == 0).all() and (b.iloc[0] > 0).sum() == 6


def test_universe_uses_only_trailing_volume():
    v = pd.DataFrame({"A": 2e6, "B": 2e6}, index=IDX)
    before, _ = universe(v, 1)
    v2 = v.copy()
    v2.iloc[-1, 1] = 1e12
    after, _ = universe(v2, 1)
    assert before.iloc[:-1].equals(after.iloc[:-1])


def test_floor_rate_is_rebuilt_exactly_at_zero_premium():
    p = pd.Series(0.0, index=pd.date_range("2026-10-01", periods=48, freq="h"))
    assert hl_shadow.rebuild_funding(p).iloc[-1] == pytest.approx(3e-4)


def test_rebuilt_funding_follows_a_rich_premium():
    p = pd.Series(0.002, index=pd.date_range("2026-10-01", periods=48, freq="h"))
    assert hl_shadow.rebuild_funding(p).iloc[-1] == pytest.approx((0.002 - 5e-4) * 3)


def test_binance_symbol_maps_thousand_coins():
    assert hl_shadow.binance_symbol("kPEPE") == "1000PEPEUSDT"
    assert hl_shadow.binance_symbol("BTC") == "BTCUSDT"


def _hourly(rate, days=30):
    i = pd.date_range("2026-01-01", periods=24 * days, freq="h")
    return pd.Series(rate, index=i, dtype=float)


def test_carry_enters_at_half_the_floor_and_leaves_below_zero():
    days = pd.date_range("2026-01-01", periods=30, freq="D")
    assert carry_positions(_hourly(0.0000125), days).iloc[-1] == 1.0
    assert carry_positions(_hourly(0.000001), days).iloc[-1] == 0.0
    f = _hourly(0.0000125)
    f.iloc[-24 * 8:] = 0.000002                       # below the entry level, above the exit level: stay in
    assert carry_positions(f, days).iloc[-1] == 1.0
    f.iloc[-24 * 8:] = -0.00001
    assert carry_positions(f, days).iloc[-1] == 0.0


def test_carry_position_cannot_see_later_funding():
    days = pd.date_range("2026-01-01", periods=30, freq="D")
    f = _hourly(0.0000125)
    base = carry_positions(f, days)
    g = f.copy()
    g[g.index >= days[20] + pd.Timedelta(hours=24)] = -0.01
    assert carry_positions(g, days)[:days[20]].equals(base[:days[20]])


def _carry_frame(spot, perp, rate=0.0000125):
    i = pd.date_range("2026-01-01", periods=len(spot), freq="D")
    d = pd.DataFrame({"spot": spot, "perp": perp}, index=i)
    d.attrs["funding"] = pd.Series(rate, index=pd.date_range(i[0], periods=24 * len(i), freq="h"))
    return d


def test_flat_hedge_earns_the_floor_on_its_capital():
    n = 400
    r, trades, _ = carry_book({"X": _carry_frame([100.0] * n, [100.0] * n)})
    assert trades == 1
    assert r.iloc[-300:].mean() * 365 == pytest.approx(0.1095 / 1.5, rel=0.01)


def test_hedge_move_is_cancelled_and_basis_is_charged():
    n = 60
    up = list(np.linspace(100, 200, n))
    r, _, per = carry_book({"X": _carry_frame(up, up)})
    assert abs(per["X"]["basis_ann"]) < 1e-9
    spot = list(up)
    spot[-1] = up[-1] * 0.9
    r2, _, _ = carry_book({"X": _carry_frame(spot, up)})
    assert r2.iloc[-1] < -0.05


def test_placeholder_spot_prints_are_dropped(tmp_path, monkeypatch):
    """UBTC 'closed' at $6,969,696 on zero volume before it traded, which read as a -99.63 % hedged day."""
    monkeypatch.setattr("apex.hl_edge.ROOT", tmp_path)
    monkeypatch.setattr("apex.hl_edge.CARRY", {"BTC": "UBTC"})
    (tmp_path / "carry").mkdir()
    i = pd.date_range("2026-01-01", periods=20, freq="D")
    spot = pd.DataFrame({"c": [6969696.0] * 5 + [100.0] * 15, "v": [0.0] * 5 + [5000.0] * 15}, index=i)
    perp = pd.DataFrame({"c": [100.0] * 20, "v": [1.0] * 20}, index=i)
    spot.to_parquet(tmp_path / "carry" / "UBTC_spot.parquet")
    perp.to_parquet(tmp_path / "carry" / "BTC_perp.parquet")
    pd.DataFrame({"rate": [1e-5] * 2}, index=i[:2]).to_parquet(tmp_path / "carry" / "BTC_funding.parquet")
    assert load_carry(100_000.0)["BTC"]["spot"].max() == 100.0
    assert load_carry(0.0)["BTC"]["spot"].max() == 6969696.0


def test_time_weighted_return_ignores_deposits():
    t = [0, 86_400_000, 172_800_000]
    av = [[t[0], "100"], [t[1], "1100"], [t[2], "1210"]]         # a deposit of 1000, then +10 %
    pnl = [[t[0], "0"], [t[1], "0"], [t[2], "110"]]
    assert twr(av, pnl).iloc[-1] == pytest.approx(1.1)


def test_wallet_position_comes_from_the_fills():
    i = pd.date_range("2026-04-15", periods=4, freq="h")
    t = int(i[1].timestamp() * 1000)
    fl = [{"coin": "BTC", "time": t, "sz": "2", "side": "B", "startPosition": "1"}]
    p = positions(fl, ["BTC", "ETH"], i)
    assert p["BTC"].tolist() == [1.0, 3.0, 3.0, 3.0]
    assert (p["ETH"] == 0).all()


def test_floor_verdict():
    i = pd.date_range("2026-11-05", periods=7 * 12, freq="D")
    assert hl_shadow.verdict_floor(pd.Series(1e-4, index=i))["verdict"] == "CANDIDATE"
    assert hl_shadow.verdict_floor(pd.Series(1e-4, index=i[:20]))["verdict"] == "COLLECTING"
    assert hl_shadow.verdict_floor(pd.Series(-1e-4, index=i))["verdict"] == "FAILED"
    s = pd.Series(1e-4, index=i[:20])
    s.iloc[5] = -0.02
    assert hl_shadow.verdict_floor(s)["verdict"] == "FAILED"


def test_yield_verdict_must_beat_cash():
    i = pd.date_range("2026-11-05", periods=7 * 12, freq="D")
    assert hl_shadow.verdict_yield(pd.Series(1e-4, index=i))["verdict"] == "FAILED"             # about 3.7 %/yr
    assert hl_shadow.verdict_yield(pd.Series(3e-4, index=i))["verdict"] == "CANDIDATE"          # about 11.6 %/yr
    assert hl_shadow.verdict_yield(pd.Series(3e-4, index=i[:20]))["verdict"] == "COLLECTING"


def test_core_verdict():
    i = pd.date_range("2026-11-05", periods=7 * 12, freq="D")
    assert hl_shadow.verdict_core(pd.Series(3e-4, index=i))["verdict"] == "CANDIDATE"
    assert hl_shadow.verdict_core(pd.Series(1e-4, index=i))["verdict"] == "FAILED"                # under the 4 % hurdle at 12 weeks
    assert hl_shadow.verdict_core(pd.Series(3e-4, index=i[:20]))["verdict"] == "COLLECTING"
    s = pd.Series(3e-4, index=i[:20])
    s.iloc[3] = -0.04
    assert hl_shadow.verdict_core(s)["verdict"] == "FAILED"                                       # one bad day
    s = pd.Series(-0.009, index=i[:14])
    assert hl_shadow.verdict_core(s)["verdict"] == "FAILED"                                       # drawdown, with no single day over the limit


def test_core_is_half_each_sleeve_and_uses_the_record_scale_at_first():
    i = pd.date_range("2026-11-05", periods=5, freq="D")
    c = hl_shadow.core_score(pd.Series(0.001, index=i), pd.Series(0.0004, index=i))
    assert c.iloc[0] == pytest.approx(0.5 * 0.001 * hl_shadow.SLEEVE_SCALE + 0.5 * 0.0004)


def test_core_scale_cannot_see_later_returns_and_ignores_days_before_the_start():
    i = pd.date_range("2026-09-01", periods=140, freq="D")
    r = pd.Series(np.random.default_rng(1).normal(0, 0.005, 140), index=i)
    base = hl_shadow.sleeve_scale(r)
    g = r.copy()
    g.iloc[-1] = 0.5
    assert hl_shadow.sleeve_scale(g).equals(base)
    assert base.index[0] == hl_shadow.START and base.iloc[0] == hl_shadow.SLEEVE_SCALE
    assert base.iloc[-1] != hl_shadow.SLEEVE_SCALE


def test_core_targets_are_half_capital_each_side():
    t = hl_shadow.core_targets(pd.Series({"A": 0.1, "B": -0.1, "C": 0.0}), 2.0, True, "2026-11-05")
    assert t["binance_sleeve_perps"] == {"A": 0.1, "B": -0.1}
    assert t["hype_sleeve"]["spot_HYPE"] == pytest.approx(-t["hype_sleeve"]["perp_HYPE"])
    assert t["hype_sleeve"]["spot_HYPE"] == pytest.approx(0.5 / 1.5, abs=1e-4)
    assert hl_shadow.core_targets(pd.Series({"A": 0.0}), 2.0, False, "x")["hype_sleeve"]["spot_HYPE"] == 0.0


def test_turbo_cuts_the_levered_sleeve_as_the_book_falls_and_never_the_hedge():
    i = pd.date_range("2026-11-05", periods=3, freq="D")
    t = hl_shadow.turbo_score(pd.Series([-0.01, 0.01, 0.01], index=i), pd.Series(0.0, index=i), 0.30)
    k = hl_shadow.SLEEVE_SCALE * 3
    assert t.iloc[0] == pytest.approx(0.5 * -0.01 * k)                         # no drawdown yet
    dd = -t.iloc[0]
    assert t.iloc[1] == pytest.approx(0.5 * (1 - dd / 0.25) * 0.01 * k)        # cut by the prior day's drawdown
    flat = hl_shadow.turbo_score(pd.Series([-0.2, 0.01], index=i[:2]), pd.Series(0.001, index=i[:2]), 0.30)
    assert flat.iloc[1] == pytest.approx(0.5 * 0.001)                          # past the limit only the hedge earns


def test_turbo_verdict_fails_on_drawdown():
    i = pd.date_range("2026-11-05", periods=40, freq="D")
    assert hl_shadow.verdict_turbo(pd.Series(-0.01, index=i))["verdict"] == "FAILED"
    assert hl_shadow.verdict_turbo(pd.Series(0.001, index=i))["verdict"] == "COLLECTING"


def test_carry_verdict_needs_a_year():
    i = pd.date_range("2026-11-05", periods=100, freq="D")
    r = pd.Series(np.random.default_rng(3).normal(0.002, 0.001, 100), index=i)
    assert hl_shadow.verdict_carry(r)["verdict"] == "COLLECTING"
    j = pd.date_range("2026-11-05", periods=400, freq="D")
    assert hl_shadow.verdict_carry(pd.Series(np.random.default_rng(3).normal(0.002, 0.001, 400), index=j))["verdict"] == "CANDIDATE"


def test_score_charges_funding_and_starts_on_time():
    i = pd.date_range("2026-10-20", periods=30, freq="D")
    P = pd.DataFrame({"A": np.linspace(100, 110, 30)}, index=i)
    w = pd.DataFrame({"A": 0.1}, index=i)
    V = pd.DataFrame({"A": 1e9}, index=i)
    F = pd.DataFrame({"A": 0.001}, index=i)
    s = hl_shadow.carry_score(w, P, V, F)
    assert s.index[0] == hl_shadow.START
    assert s["fund"].iloc[0] == pytest.approx(0.1 * 0.001)
    assert s["net"].iloc[0] == pytest.approx(s["gross"].iloc[0] - s["fund"].iloc[0] - s["cost"].iloc[0])


def test_newest_day_keeps_its_positions_but_a_delisted_coin_goes_flat():
    """Flattening on 'no next price' also caught the newest day for every coin: no positions shown and a phantom exit cost."""
    i = pd.date_range("2026-08-03", periods=60, freq="D")
    rng = np.random.default_rng(5)
    cols = [f"C{k}" for k in range(18)]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.02, (60, 18)), axis=0)), index=i, columns=cols)
    V = pd.DataFrame(1e8, index=i, columns=cols)
    sig = pd.DataFrame(rng.normal(size=(60, 18)), index=i, columns=cols)
    P.iloc[50:, 0] = np.nan
    w = hl_shadow.carry_weights(sig, P, V)
    assert (w.iloc[-1] != 0).sum() >= 6
    assert (w.iloc[50:, 0] == 0).all()


def _frames(values, cols=("A",)):
    i = pd.date_range("2026-01-01", periods=len(values), freq="D")
    s = pd.DataFrame(values, index=i, columns=list(cols), dtype=float)
    return s, pd.DataFrame(True, index=i, columns=list(cols))


def test_gap_book_enters_holds_inside_the_band_and_leaves():
    g, ok = _frames([[0.0], [0.4], [0.2], [0.05], [0.2]])
    assert spread_positions(g, ok)["A"].tolist() == [0.0, 1.0, 1.0, 0.0, 0.0]


def test_gap_book_leaves_on_a_sign_flip_and_shorts_the_other_way():
    g, ok = _frames([[0.4], [-0.4]])
    assert spread_positions(g, ok)["A"].tolist() == [1.0, -1.0]


def test_gap_book_caps_pairs_and_keeps_incumbents():
    cols = [f"C{k}" for k in range(12)]
    first = [0.30 + 0.01 * k for k in range(12)]
    second = list(first)
    second[0] = 5.0                                     # a huge new gap cannot push out a pair already open
    g, ok = _frames([first, second], cols)
    p = spread_positions(g, ok)
    assert (p.iloc[0] != 0).sum() == 10 and p.iloc[0]["C0"] == 0.0
    assert p.iloc[1]["C0"] == 0.0 and (p.iloc[1] != 0).sum() == 10


def test_gap_book_cannot_see_later_gaps():
    g, ok = _frames([[0.0], [0.4], [0.4], [0.4]])
    base = spread_positions(g, ok)
    h = g.copy()
    h.iloc[3, 0] = -9.0
    assert spread_positions(h, ok).iloc[:3].equals(base.iloc[:3])


def test_rotation_takes_the_highest_payers_and_respects_eligibility():
    s, ok = _frames([[0.5, 0.2, 0.01]], ("A", "B", "C"))
    assert rotation_positions(s, ok, top=1).iloc[0].tolist() == [1.0, 0.0, 0.0]
    ok.loc[ok.index[0], "A"] = False
    assert rotation_positions(s, ok, top=1).iloc[0].tolist() == [0.0, 1.0, 0.0]


def test_rotation_holds_until_below_the_exit_level():
    s, ok = _frames([[0.2], [0.1], [0.04], [0.1]])
    assert rotation_positions(s, ok)["A"].tolist() == [1.0, 1.0, 0.0, 0.0]


def _margin(closes, highs=None, lows=None, w=0.1):
    i = pd.date_range("2026-01-01", periods=len(closes), freq="D")
    c = pd.Series(closes, index=i, dtype=float)
    return margin_charges(pd.Series(w, index=i), c, pd.Series(highs if highs else closes, index=i, dtype=float), pd.Series(lows if lows else closes, index=i, dtype=float), 20.0)


def test_margin_costs_nothing_in_a_quiet_market():
    ch, rs, lq = _margin([100.0, 101.0, 99.0])
    assert ch.sum() == 0 and rs == 0 and lq == 0


def test_margin_resizes_at_each_quarter_move():
    ch, rs, lq = _margin([100.0, 130.0])
    assert rs == 1 and lq == 0
    assert ch.iloc[1] == pytest.approx(0.1 * 0.25 * 20e-4)


def test_margin_is_liquidated_by_a_big_day_and_charged_the_loss():
    """PURR rose 113 % in a day while held: a 2x short does not survive that, and the first version of the test charged nothing."""
    ch, rs, lq = _margin([100.0, 150.0, 150.0], highs=[100.0, 213.0, 150.0])
    assert lq == 1 and rs == 0
    assert ch.iloc[1] == pytest.approx(0.1 * (0.05 + 20e-4))
    assert ch.iloc[2] == 0.0


def test_margin_ignores_days_not_held():
    i = pd.date_range("2026-01-01", periods=2, freq="D")
    c = pd.Series([100.0, 300.0], index=i)
    ch, rs, lq = margin_charges(pd.Series(0.0, index=i), c, c, c, 20.0)
    assert ch.sum() == 0 and rs == 0 and lq == 0


@pytest.mark.parametrize("module", ["apex/fund/hl_shadow.py", "apex/hl_edge.py", "apex/hl_wallets.py", "apex/hl_data.py", "apex/hl_search2.py", "apex/hl_search3.py"])
def test_research_modules_cannot_place_orders(module):
    src = Path(module).read_text(encoding="utf-8")
    names = {n.module for n in ast.walk(ast.parse(src)) if isinstance(n, ast.ImportFrom) and n.module}
    assert not any("execution" in m or "desk" in m for m in names)
    assert '"type": "order"' not in src and "/exchange" not in src


def test_trial_sharpe_spread_reads_the_first_figure_of_each_named_row_and_the_constant_matches_the_log():
    from apex import hl_edge as he
    text = "\n".join(["| `aaa_b` | 1.00 | x |", "| `aaa_b` | 9.00 |", "| `ccc_d` | Sharpe -1.00 |", "| `eee_f` | **2.00** |", "| `ggg_h` | 0.50 |", "| plain | 3.0 |"])
    sd, iqr, n = he.trial_sharpe_spread(text)
    assert n == 4 and sd > 0 and iqr > 0
    from apex.idea_mill import EDGE_LOG
    sd, iqr, n = he.trial_sharpe_spread(EDGE_LOG.read_text(encoding="utf-8"))
    assert n >= 100 and abs(iqr - he.FIRM_SR_SD) < 0.25          # the log still supports the constant in use
