"""fade_index_hedged on made-up prices: which legs the index hedges, positions that net to zero on US single stocks and stay inside the cap
elsewhere, XYZ100 netted with its own leg, the capped comparator equal to stack_exec's own cap, and the forward verdict's guard."""
import pandas as pd
import pytest

from apex import fade_forward as ff
from apex import fade_index_hedged as fh
from apex.live import stack_exec as se
from tests.test_fade_forward import HOUR, world

K = se.FADE_STRESS_LOSS / se.FADE_STRESS_MOVE


def legs(**sw):
    return pd.DataFrame({"side": [v[0] for v in sw.values()], "w": [v[1] for v in sw.values()], "u": [v[2] for v in sw.values()],
                         "cost": [v[3] for v in sw.values()]}, index=[k.replace("_", ":", 1) for k in sw])


def test_only_us_single_stocks_are_hedged_by_the_index():
    assert fh.us_single("xyz:AAPL") and fh.us_single("xyz:NVDA")
    assert not any(fh.us_single(c) for c in ("xyz:SP500", "xyz:XYZ100", "xyz:CL", "xyz:SILVER", "xyz:SKHX", "xyz:SMH", "io:AAPL"))


def test_the_hedged_book_nets_us_stocks_to_zero_and_caps_the_rest():
    L = legs(xyz_AAPL=(-1.0, 0.3, 0.0, 0.0), xyz_MSFT=(-1.0, 0.3, 0.0, 0.0), xyz_CL=(-1.0, 0.2, 0.0, 0.0), xyz_SILVER=(-1.0, 0.2, 0.0, 0.0))
    pos, h = fh.positions(L, "hedged", {"u": 0.0, "cost": 0.0})
    assert h == pytest.approx(0.6 * K)
    assert pos["xyz:AAPL"] + pos["xyz:MSFT"] + h == pytest.approx(0.0)
    assert pos["xyz:AAPL"] == pytest.approx(-0.3 * K)                          # US legs keep their stress size
    assert abs(pos["xyz:CL"] + pos["xyz:SILVER"]) == pytest.approx(min(0.4 * K, se.NET_XYZ_CAP))
    capped, _ = fh.positions(L, "capped", None)
    _, cut, _ = se.net_caps({}, {c: float(r.side * r.w) * K for c, r in L.iterrows()})
    assert capped == pytest.approx(cut)
    assert abs(sum(capped.values())) == pytest.approx(se.NET_XYZ_CAP)
    nohedge, h0 = fh.positions(L, "hedged", None)                                # no XYZ100 price: the capped book
    assert nohedge == pytest.approx(capped) and h0 == 0.0


def test_xyz100s_own_leg_is_netted_with_the_hedge_and_pays_cost_on_the_net():
    L = legs(xyz_AAPL=(-1.0, 0.5, 0.01, 0.001), xyz_XYZ100=(-1.0, 0.5, 0.02, 0.002))
    pos, h = fh.positions(L, "hedged", {"u": 0.02, "cost": 0.002})
    own = -min(0.5 * K, se.NET_XYZ_CAP)                                        # XYZ100's own short leg, as an "other" leg, within the cap
    assert pos["xyz:XYZ100"] == pytest.approx(own + 0.5 * K) and h == pytest.approx(0.5 * K)
    r = fh.weekend_return(pos, L, {"u": 0.02, "cost": 0.002})
    px = own + 0.5 * K                                                         # one netted position, one cost on its size
    assert r == pytest.approx(-0.5 * K * 0.01 - 0.5 * K * 0.001 + px * 0.02 - abs(px) * 0.002)


def test_the_hedge_leg_pays_fee_slippage_and_funding_like_any_leg():
    d = world()
    s = pd.Timestamp("2027-01-10")
    st = ff.stamps(s)
    d["H4"].loc[st["entry"], "xyz:XYZ100"] = 100.0
    d["H4"].loc[st["exit"], "xyz:XYZ100"] = 101.0
    d["H"].loc[:, "xyz:XYZ100"] = 0.0
    d["H"].loc[st["entry"] + 5 * HOUR, "xyz:XYZ100"] = 0.001
    prep = ff.prepare(d)
    u = fh.hedge_unit(d, s, prep)
    assert u["u"] == pytest.approx(0.01 - 0.001) and u["cost"] == pytest.approx((0.9 * 2 + 1.0 * 3) * 1e-4)
    assert fh.hedge_unit(d, s, prep, cost_mult=2.0)["cost"] == pytest.approx(2 * u["cost"])
    d["H4"].loc[st["exit"], "xyz:XYZ100"] = float("nan")
    assert fh.hedge_unit(d, s, prep) is None


def test_the_build_check_passes_and_the_stress_book_is_the_scaled_fade():
    bc = fh.build_check(world())
    assert bc["pass"] and bc["stress_scale"] == pytest.approx(K, abs=1e-6) and bc["hedged_weekends_seen"] > 40
    assert bc["max_net_us_after_hedge"] <= 1e-9 and bc["max_net_after_hedge"] <= se.NET_XYZ_CAP + 1e-9


def test_nothing_after_a_weekend_changes_its_hedged_return():
    base = ff.run_book(world(), fh.book_fn("hedged"), ff.FORWARD_FROM)["weekly"]
    d2 = world()
    cut = pd.Timestamp("2027-02-01 08:00")
    d2["H4"].loc[d2["H4"].index >= cut] *= 0.8
    later = ff.run_book(d2, fh.book_fn("hedged"), ff.FORWARD_FROM)["weekly"]
    k = base.index <= pd.Timestamp("2027-02-01")
    pd.testing.assert_series_equal(base[k], later[later.index <= pd.Timestamp("2027-02-01")])


def test_the_verdict_opens_once_after_its_weekends_and_is_recorded_first(tmp_path):
    opened = tmp_path / "opened.txt"
    early = fh.run(open_holdout=True, load=lambda: world(end="2027-03-01"), reports=tmp_path, opened=opened, draws=2)
    assert early["holdout_status"].startswith("refused") and not opened.exists()
    rep = fh.run(open_holdout=True, load=world, reports=tmp_path, opened=opened, draws=2, now=pd.Timestamp("2027-07-10"))
    assert rep["holdout_status"] == "opened" and opened.read_text().startswith("fade_index_hedged ")
    assert {"sharpe_above_capped", "mean_above_capped", "worst_weekend_within_stress_loss", "double_cost_above_0"} <= set(rep["verdict"]["conditions"])
    assert rep["forward"]["hedged"]["weekends"] == rep["forward"]["capped"]["weekends"]
    again = fh.run(open_holdout=True, load=world, reports=tmp_path, opened=opened, draws=2)
    assert "opened before" in again["holdout_status"] and "forward" not in again
