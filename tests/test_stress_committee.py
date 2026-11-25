"""apex/stress_committee.py on synthetic books and returns: the book is the runner's sizing, the simulator applies the live rules in the
right order, and the overfitting and stationarity statistics behave on cases whose answer is known."""
from __future__ import annotations

import json
import math

import numpy as np
import pandas as pd
import pytest

from apex import stress_committee as sc
from apex.backtest.metrics import deflated_sharpe
from apex.desk.risk import RiskLimits, review
from apex.live import exch_stops as xs
from apex.live import mainnet as mn
from apex.live import stack_exec as se


def targets(n: int = 20, gross: float = 0.6) -> dict:
    """hl_core's file: half of capital in the carry book, balanced long and short, alts and the two majors."""
    coins = ["BTC", "ETH"] + [f"ALT{k}" for k in range(n - 2)]
    w = {c: (gross / n) * (1 if k % 2 == 0 else -1) for k, c in enumerate(coins)}
    return {"as_of": "2026-11-19", "binance_sleeve_perps": w, "hype_sleeve": {"spot_HYPE": 0.0, "perp_HYPE": 0.0}}


def inputs(**kw) -> dict:
    base = {"targets": targets(), "band": {"BTC": 0.01, "ETH": 0.01, "SOL": 0.01}, "fade": {}, "throttle": 1.0, "modes": {}, "missing": []}
    return {**base, **kw}


def flat_shock(coins, steps, **kw):
    z = pd.DataFrame({c: np.zeros(steps) for c in coins}, index=range(steps))
    return sc.Shock("t", "t", kw.pop("ret", z), kw.pop("fund", z.copy()), **kw)


def one_leg(c: str, w: float) -> dict:
    return {"weights": {c: w}, "parts": {"carry": {c: w}, "band": {}, "fade": {}}}


LIQ = sc.Liquidity()
# The simulator's mechanics are tested at one fixed mainnet book size. Slippage and the share of a flatten each look fills are in
# dollars, so without a pinned size these answers would move with the PC's state/mainnet/config.json (books() reads its cap_usd).
MECH_USD = 5_000.0


# ------------------------------------------------------------------------------------------------ the runners and the book
def test_specs_are_the_live_figures():
    b = sc.books()
    assert b["testnet"].mult == se.CORE_CARRY_MULT and b["testnet"].limits == se.LIMITS_MAX
    assert (b["testnet"].max_dd, b["testnet"].max_day) == (se.MAX_DD, se.MAX_DAY_LOSS)
    m = b["mainnet"]
    assert m.mult == mn.MAINNET_CORE_CARRY_MULT and (m.limits.max_gross, m.limits.max_coin) == (mn.MAX_GROSS, mn.MAX_COIN)
    assert (m.max_dd, m.max_day, m.leg_loss) == (mn.DEFAULTS["max_dd"], mn.DEFAULTS["max_day"], xs.LEG_LOSS)
    assert m.equity == float(mn.config()["cap_usd"])                     # the cap the owner would arm, not the HARD_CAP_USD ceiling
    assert sc.books(builder=False)["mainnet"].fade is False
    assert sc.books(mainnet_equity=12_345)["mainnet"].equity == 12_345.0 and sc.books(mainnet_equity=12_345)["testnet"].equity == se.PAPER_EQUITY


def test_mainnet_size_is_the_cap_the_owner_would_arm(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)                                          # mainnet.CONFIG is relative: state/mainnet/config.json under here
    s = sc.mainnet_size()
    assert s["usd"] == mn.DEFAULT_CAP_USD and "DEFAULTS" in s["source"]   # no config file, as in CI
    cfg = tmp_path / mn.CONFIG
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"builder": False}), encoding="utf-8")
    assert sc.mainnet_size()["usd"] == mn.DEFAULT_CAP_USD and "DEFAULTS" in sc.mainnet_size()["source"]
    cfg.write_text(json.dumps({"cap_usd": 30000, "address": "0x" + "a" * 40}), encoding="utf-8")
    s = sc.mainnet_size()
    assert s["usd"] == 30_000.0 and s["source"] == "state/mainnet/config.json cap_usd" and not s["above_hard_cap"]
    assert "0x" not in json.dumps(s)                                     # only the cap is taken from the file
    assert sc.books()["mainnet"].equity == 30_000.0
    for bad in (True, "abc", 1e9, 50.0, -5):                             # not a cap set_config would accept: the largest legal book, said so
        cfg.write_text(json.dumps({"cap_usd": bad}), encoding="utf-8")
        s = sc.mainnet_size()
        assert s["usd"] == mn.HARD_CAP_USD and "not a cap the app could set" in s["source"], bad
    s = sc.mainnet_size(100_000)
    assert s["usd"] == 100_000.0 and s["source"].startswith("given") and s["hard_cap_usd"] == mn.HARD_CAP_USD
    assert sc.mainnet_size(mn.HARD_CAP_USD * 2)["above_hard_cap"] is True
    for bad in (0, -1.0, float("nan"), float("inf"), True, "x"):
        with pytest.raises(ValueError):
            sc.mainnet_size(bad)


def test_cli_passes_the_mainnet_equity_and_refuses_a_bad_one(monkeypatch):
    seen = {}
    monkeypatch.setattr(sc, "run", lambda **k: seen.update(k) or {})
    assert sc.main(["run", "--quick", "--mainnet-equity", "30000"]) == 0
    assert seen == {"quick": True, "workers": 8, "mainnet_equity": 30_000.0}
    assert sc.main(["run"]) == 0 and seen["mainnet_equity"] is None and seen["quick"] is False
    for bad in ("nan", "0", "-5"):
        with pytest.raises(SystemExit):
            sc.main(["run", "--mainnet-equity", bad])


def test_book_is_review_of_the_runners_targets():
    spec = sc.books()["mainnet"]
    inp = inputs()
    book = sc.build_book(spec, inp, with_fade=False)
    k = spec.mult
    want = se.stack_targets({**inp["targets"], "binance_sleeve_perps": {c: w * k for c, w in inp["targets"]["binance_sleeve_perps"].items()}}, {},
                            se.net_caps(inp["band"], {}, False, (se.NET_CRYPTO_CAP, se.NET_XYZ_CAP))[0])["binance_sleeve_perps"]
    d = review(want, {}, 1.0, 0.0, cycle_id="x", limits=RiskLimits(spec.limits.max_gross, spec.limits.max_coin, 1e9, 48.0))
    assert book["weights"] == pytest.approx({c: v for c, v in d.targets.items() if v})
    assert max(abs(v) for v in book["weights"].values()) <= mn.MAX_COIN + 1e-12
    assert sum(abs(v) for v in book["weights"].values()) <= mn.MAX_GROSS + 1e-9
    for c, v in book["weights"].items():                     # the parts add back to each coin's weight
        assert sum(p.get(c, 0.0) for p in book["parts"].values()) == pytest.approx(v)


def test_throttle_scales_the_carry_and_a_missing_fade_is_synthetic():
    spec = sc.books()["testnet"]
    a = sc.build_book(spec, inputs(throttle=1.0, targets=targets(gross=0.2)))          # under 6x gross, so review scales nothing
    b = sc.build_book(spec, inputs(throttle=0.5, targets=targets(gross=0.2)))
    assert sum(abs(v) for v in b["parts"]["carry"].values()) == pytest.approx(0.5 * sum(abs(v) for v in a["parts"]["carry"].values()))
    assert a["fade_source"] == "synthetic" and sum(abs(v) for v in a["parts"]["fade"].values()) > 0
    big = sc.build_book(spec, inputs())
    assert big["cold_start_held"] and "turnover" in big["cold_start_held"]       # 5x from flat is over stack_max's turnover limit
    s = sc.summarize_book(a, spec)
    assert s["legs"] == len(a["weights"]) and s["parts_gross"]["carry"] > 0
    with pytest.raises(ValueError):
        sc.build_book(spec, inputs(targets=None, missing=["hl_core_targets.json"]))


def test_book_inputs_read_only_what_the_runner_reads(tmp_path):
    (tmp_path / se.STATE_CORE).mkdir(parents=True)
    (tmp_path / "state/fund/hl_shadow").mkdir(parents=True)
    (tmp_path / "state/mainnet").mkdir(parents=True)
    (tmp_path / "state/fund/hl_shadow/hl_core_targets.json").write_text(json.dumps(targets()), encoding="utf-8")
    (tmp_path / se.STATE_CORE / "last_run.json").write_text(json.dumps({"extra_applied": {"BTC": 0.02, "ETH": 0.0}}), encoding="utf-8")
    (tmp_path / se.STATE_CORE / "fade_legs.json").write_text(json.dumps({"sunday": "2026-11-15", "targets": {"xyz:TSLA": -0.05}}), encoding="utf-8")
    (tmp_path / "state/mainnet/config.json").write_text(json.dumps({"builder": False, "address": "0xabc"}), encoding="utf-8")
    got = sc.book_inputs(tmp_path)
    assert got["band"] == {"BTC": 0.02} and got["fade"] == {"xyz:TSLA": -0.05} and got["throttle"] == 1.0
    assert got["mainnet_builder"] is False and "address" not in json.dumps({k: v for k, v in got.items() if k != "targets"})
    assert sc.book_inputs(tmp_path / "nothing")["targets"] is None


# ------------------------------------------------------------------------------------------------ the simulator
def test_a_fast_move_hits_the_exchange_stop_at_its_trigger():
    spec = sc.books(mainnet_equity=MECH_USD)["mainnet"]
    r = pd.DataFrame({"ALT": [-0.15, 0.0]})
    out = sc.simulate_shock(one_leg("ALT", 0.05), spec, sc.Shock("t", "t", r, r * 0), LIQ, exch=True)
    assert out["exch_stops"] == 1
    d = sc.stop_distance(spec, 0.05)
    assert d == pytest.approx(xs.PCT_MIN)
    assert out["loss"] == pytest.approx(0.05 * d + out["slippage_pct"], abs=1e-4)      # the 0.5 % the stop was sized to, plus the exit
    off = sc.simulate_shock(one_leg("ALT", 0.05), spec, sc.Shock("t", "t", r, r * 0), LIQ, exch=False)
    assert off["exch_stops"] == 0 and off["loss"] == pytest.approx(0.05 * 0.15, abs=1e-6)


def test_a_gap_past_the_stops_limit_fills_nothing():
    spec = sc.books(mainnet_equity=MECH_USD)["mainnet"]
    r = pd.DataFrame({"ALT": [-0.30, 0.0]})
    out = sc.simulate_shock(one_leg("ALT", 0.05), spec, sc.Shock("t", "t", r, r * 0, gap=np.array([True, False])), LIQ, exch=True)
    assert out["stops_unfilled"] == 1 and out["exch_stops"] == 0


def test_a_slow_grind_is_followed_by_the_stop_while_the_pc_runs():
    spec = sc.books(mainnet_equity=MECH_USD)["mainnet"]
    steps = 20
    r = pd.DataFrame({"ALT": np.full(steps, -0.02)})                 # about -33 % in 2 % hours
    on = sc.simulate_shock(one_leg("ALT", 0.05), spec, sc.Shock("t", "t", r, r * 0), LIQ, exch=True)
    assert on["exch_stops"] == 0 and on["loss"] > 0.015                  # re-set each time the mid moved a quarter of 10 %: never hit
    off = sc.simulate_shock(one_leg("ALT", 0.05), spec, sc.Shock("t", "t", r, r * 0, pc=np.zeros(steps, bool)), LIQ, exch=True)
    assert off["exch_stops"] == 1 and off["loss"] < 0.0055               # with the PC off the stop stays where it was set


def test_day_stop_fires_and_flattens():
    # The trip's timing at one fixed size. One leg at 0.5 is ten times mainnet's 5 % coin cap: a stress of the mechanics, not a book the
    # pilot can hold. Its $2,500 leg closes inside the trip hour at $5k; the same leg at $10k or more needs a second hour (0.0433 at $10k,
    # 0.0697 at $250k), which is what the full-book test below measures on a book the pilot can hold.
    spec = sc.books(mainnet_equity=MECH_USD)["mainnet"]
    book = {"weights": {"ALT": 0.5}, "parts": {"carry": {"ALT": 0.5}, "band": {}, "fade": {}}}
    r = pd.DataFrame({"ALT": [-0.04, -0.04, -0.04, -0.04]})
    out = sc.simulate_shock(book, spec, sc.Shock("t", "t", r, r * 0), LIQ, exch=False)
    assert out["pc_stop"]["step"] == 1 and "day loss" in out["pc_stop"]["why"]
    assert out["loss"] < 0.5 * 0.08 + 0.002                              # out after the second hour, not the fourth


# The day stop on the largest book the pilot can hold, at the dollars the owner may arm.
FULL_LEGS = int(round(mn.MAX_GROSS / mn.MAX_COIN))                     # 40 legs at the 5 % coin cap make the 2x gross cap
FULL_MOVE = 0.01                                                       # every leg 1 % an hour against it: the book loses 2 % an hour
# Measured 2026-11-25 (default Liquidity, crash stress): the bound below holds to $153,125 and breaks by $153,223. Above that the
# flatten cannot finish inside the trip hour (about $3,200 an hour fills a coin: 0.02 % of an alt's $20M day within the IOC band, a
# fifth of the depth, a third of the band, 12 looks) and the open part keeps losing. At HARD_CAP_USD the loss is 7.0 % against 5.7 %.
DAY_STOP_HOLDS_TO_USD = 150_000.0


def full_mainnet_book() -> dict:
    """FULL_LEGS alts at MAX_COIN, half long and half short (the carry book's shape), all carry so the throttle acts as it would."""
    w = {f"ALT{k:02d}": (mn.MAX_COIN if k % 2 == 0 else -mn.MAX_COIN) for k in range(FULL_LEGS)}
    return {"weights": w, "parts": {"carry": dict(w), "band": {}, "fade": {}}}


def full_book_day_stop(equity: float, steps: int = 8) -> tuple:
    """Every leg moves FULL_MOVE an hour against it for `steps` hours (alts -7.7 % and +8.3 % over 8 hours), PC on, exchange stops
    off, crash depth. The bound: the 3 % day limit, plus one hour at full gross (the loop checks once a step, so the trip lands up to a
    step past the limit), plus the exit cost the run measured, plus 1e-4 for the rounding of loss. Market loss on legs still open after
    the trip hour is what it does not allow for."""
    book = full_mainnet_book()
    r = pd.DataFrame({c: np.full(steps, -np.sign(v) * FULL_MOVE) for c, v in book["weights"].items()})
    out = sc.simulate_shock(book, sc.books(mainnet_equity=equity)["mainnet"], sc.Shock("full_book", "t", r, r * 0), LIQ, exch=False)
    bound = float(mn.DEFAULTS["max_day"]) + mn.MAX_GROSS * FULL_MOVE + out["slippage_pct"] + 1e-4
    return out, bound


def test_day_stop_contains_a_full_mainnet_book_only_up_to_the_measured_size():
    """Below DAY_STOP_HOLDS_TO_USD the 3 % day stop holds a full pilot book's loss to the bound; above it, and at HARD_CAP_USD, it does
    not. If the liquidity model or the simulator changes, this fails and the threshold is measured again: it is not to be widened."""
    book = full_mainnet_book()
    spec = sc.books(mainnet_equity=30_000)["mainnet"]
    d = review(book["weights"], {}, 1.0, 0.0, cycle_id="full", limits=spec.limits)            # the pilot's own review passes it whole
    assert d.approved and d.targets == pytest.approx(book["weights"])
    assert sum(abs(v) for v in book["weights"].values()) == pytest.approx(mn.MAX_GROSS)
    for eq in (mn.DEFAULT_CAP_USD, 30_000.0, 100_000.0, DAY_STOP_HOLDS_TO_USD):
        out, bound = full_book_day_stop(eq)
        assert out["pc_stop"]["step"] == 1 and "day loss" in out["pc_stop"]["why"], (eq, out)
        assert out["flatten_left"] is None and out["account_liquidated"] is None, (eq, out)
        assert out["loss"] <= bound, (eq, out["loss"], bound)
    for eq in (DAY_STOP_HOLDS_TO_USD + 5_000.0, mn.HARD_CAP_USD):
        out, bound = full_book_day_stop(eq)
        assert out["flatten_left"] is None and out["loss"] > bound, (eq, out["loss"], bound)       # flat in the end, but too late
    lo, hi = full_book_day_stop(30_000.0)[0], full_book_day_stop(mn.HARD_CAP_USD)[0]
    assert hi["loss"] > lo["loss"] and hi["slippage_usd"] > lo["slippage_usd"]


def test_the_pc_offline_stops_nothing():
    spec = sc.books(mainnet_equity=MECH_USD)["mainnet"]
    book = {"weights": {"ALT": 0.5}, "parts": {"carry": {"ALT": 0.5}, "band": {}, "fade": {}}}
    r = pd.DataFrame({"ALT": [-0.04] * 4})
    out = sc.simulate_shock(book, spec, sc.Shock("t", "t", r, r * 0, pc=np.zeros(4, bool)), LIQ, exch=False)
    assert out["pc_stop"] is None and out["loss"] == pytest.approx(0.5 * (1 - 0.96 ** 4), abs=1e-4)


def test_an_outage_delivers_the_move_as_one_gap():
    spec = sc.books(mainnet_equity=MECH_USD)["mainnet"]
    r = pd.DataFrame({"ALT": [0.0, -0.05, -0.05, -0.05, 0.0]})
    up = np.array([True, False, False, False, True])
    out = sc.simulate_shock(one_leg("ALT", 0.05), spec, sc.Shock("t", "t", r, r * 0, up=up), LIQ, exch=True)
    assert out["exch_stops"] == 1                                        # fills at the reopen price, past the trigger
    assert out["loss"] == pytest.approx(0.05 * (1 - 0.95 ** 3) + out["slippage_pct"], abs=1e-4)


def test_funding_stop_needs_two_prints_at_the_rate():
    spec = sc.books()["testnet"]
    for rate, fires in ((0.0011, 1), (0.00095, 0)):
        f = pd.DataFrame({"ALT": np.full(6, rate)})
        out = sc.simulate_shock(one_leg("ALT", 0.2), spec, sc.Shock("t", "t", f * 0, f, stress=sc.STRESS["normal"]), LIQ, exch=False)
        assert out["funding_stops"] == fires


def test_isolated_leg_loses_at_most_its_margin():
    spec = sc.books()["testnet"]
    book = {"weights": {"xyz:A": -0.1}, "parts": {"carry": {}, "band": {}, "fade": {"xyz:A": -0.1}}}
    r = pd.DataFrame({"xyz:A": [0.0, 0.6]})
    out = sc.simulate_shock(book, spec, sc.Shock("t", "t", r, r * 0, gap=np.array([False, True]), with_fade=True), LIQ, exch=False)
    assert out["iso_liquidated"] == 1 and out["loss"] == pytest.approx(0.1 / se.ISO_LEV, abs=1e-4)
    out = sc.simulate_shock(book, spec, sc.Shock("t", "t", r, r * 0), LIQ, exch=False)       # without with_fade the builder leg is not held
    assert out["gross"] == 0


def test_account_liquidation_at_maintenance():
    spec = sc.books()["testnet"]
    book = one_leg("ALT", 6.0)                                            # 6x on a 3x market: maintenance one equity
    r = pd.DataFrame({"ALT": [-0.01]})
    out = sc.simulate_shock(book, spec, sc.Shock("t", "t", r, r * 0), LIQ, exch=False)
    assert out["account_liquidated"] == 0


def test_adl_takes_the_winners_and_the_next_pass_puts_them_back():
    spec = sc.books()["testnet"]
    book = {"weights": {"A": 0.5, "B": -0.5}, "parts": {"carry": {"A": 0.5, "B": -0.5}, "band": {}, "fade": {}}}
    r = pd.DataFrame({"A": [-0.05, -0.05, 0.0], "B": [-0.05, -0.05, 0.0]})
    on = sc.simulate_shock(book, spec, sc.Shock("t", "t", r, r * 0, adl_step=0, adl_side=-1), LIQ, exch=False)
    off = sc.simulate_shock(book, spec, sc.Shock("t", "t", r, r * 0, adl_step=0, adl_side=-1, pc=np.zeros(3, bool)), LIQ, exch=False)
    assert on["adl_closed"] == 1 and on["adl_reopened"] == 1 and off["adl_reopened"] == 0
    assert off["loss"] > on["loss"]                                       # with no pass to re-hedge, the long falls alone


def test_every_synthetic_shock_runs_on_both_books():
    for spec in sc.books(mainnet_equity=MECH_USD).values():
        book = sc.build_book(spec, inputs())
        shocks = sc.synthetic_shocks(book)
        names = {s.name for s in shocks}
        assert {"funding_flip", "alt_crash_btc_rally", "outage_crash", "adl_crash", "short_squeeze", "pc_offline_12h", "perfect_storm"} <= names
        for s in shocks:
            for exch in (False, True):
                out = sc.simulate_shock(book, spec, s, LIQ, exch)
                assert math.isfinite(out["loss"]) and -1 <= -out["loss"] <= 1


def test_window_shock_proxies_coins_with_no_history():
    idx = pd.date_range("2022-05-01", periods=30, freq="D")
    P = pd.DataFrame({"BTC": np.linspace(100, 70, 30), "ALT1": np.linspace(10, 5, 30), "ALT2": np.linspace(10, 6, 30)}, index=idx)
    F = P * 0 + 1e-4
    book = one_leg("NEWCOIN", -0.1)
    s = sc.window_shock(book, P, F, "w", "2022-05-05", "2022-05-20")
    assert s.proxied == ["NEWCOIN"] and s.step_hours == 24 and len(s.ret) == 16
    assert sc.window_shock(book, P, F, "w", "2020-03-08", "2020-03-20") is None


def test_liquidity_rises_with_size_and_stress():
    a = LIQ.cost_bp("ALT", -1e4)
    assert LIQ.cost_bp("ALT", -1e6) > a and LIQ.cost_bp("ALT", -1e4, sc.STRESS["reopen"]) > a
    assert LIQ.cost_bp("BTC", -1e4) < a
    assert LIQ.fill_share("ALT", -1e3) == 1.0 and LIQ.fill_share("ALT", -1e7, sc.STRESS["reopen"]) < 0.01


# ------------------------------------------------------------------------------------------------ statistics
def test_dsr_matches_the_repo_function():
    r = pd.Series(np.random.default_rng(1).normal(0.001, 0.01, 800), index=pd.date_range("2023-01-01", periods=800))
    t = sc.dsr_table(r)
    assert t["dsr_sd0.91"] == pytest.approx(deflated_sharpe(r, sc.TRIALS, 0.91 ** 2 / 365), abs=1e-4)
    assert t["dsr_sd0.45"] >= t["dsr_sd0.91"] >= t["dsr_sd1.38"]


def test_pbo_on_noise_and_on_a_real_edge():
    rng = np.random.default_rng(3)
    idx = pd.date_range("2020-01-01", periods=1600)
    noise = pd.DataFrame(rng.normal(0, 0.01, (1600, 12)), index=idx)
    p = sc.pbo_cscv(noise)
    assert 0.25 <= p["pbo"] <= 0.75
    edge = noise.copy()
    edge[0] = edge[0] + 0.003
    q = sc.pbo_cscv(edge)
    assert q["pbo"] < 0.05 and q["full_sample_best"] == "0"
    assert "error" in sc.pbo_cscv(noise.iloc[:20])


def test_walk_splits_keep_purge_and_embargo():
    for train, test in sc.walk_splits(600, 6, 7, 7, anchored=True):
        assert train.max() < test.min() - 7 + 1
    for train, test in sc.walk_splits(600, 6, 7, 7, anchored=False):
        a, b = test.min(), test.max()
        assert not ((train >= a - 7) & (train <= b + 14)).any()


def test_governed_goes_flat_after_a_stop_and_throttles():
    r = pd.Series([0.0, -0.05, 0.02, 0.02], index=pd.date_range("2024-01-01", periods=4))
    g = sc.governed({"c": r}, {"c": 1.0}, "c", 1.0, 0.25, 0.03)
    assert list(g) == pytest.approx([0.0, -0.05, 0.0, 0.0])
    g = sc.governed({"c": pd.Series([-0.1, 0.01], index=r.index[:2])}, {"c": 1.0}, "c", 1.0, 0.5, 0.5)
    assert g.iloc[1] == pytest.approx(0.01 * (1 - 0.1 / 0.25))


def test_walk_forward_picks_what_wins_in_sample():
    idx = pd.date_range("2023-01-01", periods=700)
    base = pd.DataFrame({"carry": np.random.default_rng(5).normal(0.002, 0.005, 700)}, index=idx)
    mk = lambda v: (lambda b: sc.governed({"carry": b["carry"]}, {"carry": 1.0}, "carry", v, 0.9, 0.9, throttle=False))
    out = sc.walk_forward(base, mk, (1.0, 2.0, 3.0), 3.0)
    assert out["walk_forward"]["live_picked_share"] == 1.0 and len(out["purged_kfold"]["folds"]) == 6


def test_structural_break_tests():
    rng = np.random.default_rng(1)                       # both tests reject 5-6 % of 200 iid seeds at their 5 % values
    idx = pd.date_range("2022-01-01", periods=1000)
    iid = pd.Series(rng.normal(0.0005, 0.01, 1000), index=idx)
    brk = pd.Series(np.r_[rng.normal(0.004, 0.01, 500), rng.normal(-0.002, 0.01, 500)], index=idx)
    assert sc.cusum_test(iid)["p"] > 0.01 and not sc.sup_f_test(iid)["break"]
    assert sc.cusum_test(brk)["p"] < 0.01
    s = sc.sup_f_test(brk)
    assert s["break"] and abs((pd.Timestamp(s["date"]) - idx[500]).days) < 40 and s["sharpe_before"] > s["sharpe_after"]


def test_tails_and_track_record():
    rng = np.random.default_rng(9)
    r = pd.Series(rng.normal(0, 0.01, 20000), index=pd.date_range("1970-01-01", periods=20000))
    t = sc.tails(r)
    assert t["es_ratio"] == pytest.approx(1.0, abs=0.06) and abs(t["excess_kurtosis"]) < 0.15
    fat = pd.Series(rng.standard_t(3, 20000) * 0.01, index=r.index)
    assert sc.tails(fat)["es_ratio"] > 1.1
    good = pd.Series(rng.normal(0.002, 0.01, 1000), index=r.index[:1000])
    assert sc.min_track_record(good) < sc.min_track_record(good, target=2.0) and sc.min_track_record(-good) == float("inf")


def test_lo_sharpe_lowers_a_smoothed_record():
    rng = np.random.default_rng(11)
    x = pd.Series(rng.normal(0.001, 0.01, 2000)).rolling(5).mean().dropna()
    lo = sc.lo_sharpe(x)
    assert lo["ac1"] > 0.5 and lo["sharpe_lo"] < sc.sr_daily(x) * math.sqrt(365)


def test_selection_luck_of_a_short_scoreboard():
    assert sc.selection_luck(66, 11) > 10 > sc.selection_luck(66, 365)


# ------------------------------------------------------------------------------------------------ the weekend fade's grid reproduces the rule
def xyz_data(weeks: int = 20, n: int = 6, seed: int = 2) -> dict:
    rng = np.random.default_rng(seed)
    h4 = pd.date_range("2025-10-03", periods=weeks * 42, freq="4h")
    cols = [f"xyz:S{k}" for k in range(n)]
    C = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.01, (len(h4), n)), axis=0)), index=h4, columns=cols)
    days = pd.date_range(h4[0].floor("D"), h4[-1].floor("D"), freq="D")
    P = C.resample("D").last().reindex(days)
    Q = P * 0 + 5e6
    H = pd.DataFrame(rng.normal(0, 1e-5, (len(h4) * 4, n)), index=pd.date_range(h4[0], periods=len(h4) * 4, freq="h"), columns=cols)
    return {"H4": C, "P": P, "Q": Q, "H": H, "growth": pd.Series(True, index=cols)}


def test_fade_grid_is_cluster_62_at_its_registered_numbers():
    from apex import hl_xyz as x
    d = xyz_data()
    mine = sc.fade_grid(d, 0.01, 24)
    ref = sc.mondays(x.weekend_fade(d)[0])
    j = pd.concat([mine, ref], axis=1).dropna()
    assert len(j) >= 5 and np.allclose(j.iloc[:, 0], j.iloc[:, 1])
    M = sc.fade_variants(d)
    assert M.shape[1] == len(sc.FADE_MOVES) * len(sc.FADE_EXITS) and not M.isna().any().any()


# ------------------------------------------------------------------------------------------------ cap_study takes the runner's limits
def test_cap_study_replay_takes_the_testnet_limits():
    from apex import cap_study as cs
    from tests.test_cap_study import synth
    prep = cs.prepare(synth(days=120))
    a = cs.simulate(prep, None, prep["P"].index[40], prep["P"].index[-1], mult=5.0)
    b = sc.replay_runner(prep, sc.books()["testnet"], prep["P"].index[40], prep["P"].index[-1])
    assert a["gross"].max() <= mn.MAX_GROSS + 1e-9 and b["gross"].max() > a["gross"].max()
    w = sc.window_record(b, sc.books()["testnet"], str(prep["P"].index[50].date()), str(prep["P"].index[60].date()))
    assert w["days"] == 11
    s = sc.record_summary(b, sc.books()["testnet"])
    assert set(s) >= {"annual", "sharpe", "max_dd", "first_pc_stop", "by_year"}
    dec = sc.carry_decomposition(prep)
    assert dec["days"] > 0 and "funding_annual" in dec


# ------------------------------------------------------------------------------------------------ the run writes both reports
def test_run_writes_json_and_markdown(tmp_path):
    rng = np.random.default_rng(4)
    idx = pd.date_range("2023-01-01", periods=900)
    rec = {"carry_hl": pd.Series(rng.normal(0.0006, 0.006, 900), index=idx), "band": pd.Series(rng.normal(0.0004, 0.012, 900), index=idx),
           "fade": pd.Series(rng.normal(0.004, 0.01, 60), index=pd.date_range("2025-10-06", periods=60, freq="W-MON"))}
    var = {"carry_family": pd.DataFrame(rng.normal(0, 0.01, (900, 6)), index=idx), "band_grid_230": None,
           "fade_grid": pd.DataFrame(rng.normal(0, 0.01, (60, 8)), index=rec["fade"].index)}
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.03, (2500, 4)), axis=0)), index=pd.date_range("2019-12-01", periods=2500),
                     columns=["BTC", "ETH", "ALT0", "ALT1"])
    g = {"inputs": inputs(), "liquidity": sc.Liquidity(), "binance_panel": {"P": P, "F": P * 0 + 1e-4}, "preps": {}, "records": rec,
         "variants": var, "forward": {"core_turbo_30": pd.Series(rng.normal(0.004, 0.01, 15), index=pd.date_range("2026-11-05", periods=15))},
         "probes": {"carry_sharpe_on_time": 1.0}, "errors": {"band_variants": "skipped"}}
    res = sc.run(gathered=g, now=pd.Timestamp("2026-11-20 12:00"), out_dir=tmp_path)
    j = json.loads((tmp_path / "stress_committee_20261120T120000Z.json").read_text(encoding="utf-8"))
    md = (tmp_path / "stress_committee_20261120T120000Z.md").read_text(encoding="utf-8")
    assert "testnet" in j["stress"] and "mainnet" in j["stress"] and "luna_2022_05" in j["stress"]["testnet"]["history"]
    assert j["stats"]["components"]["carry_hl"]["trials"] == sc.TRIALS and "walk_forward" in j["stats"]["walk_forward"]["band_weight"]
    assert j["stats"]["pbo"]["band_grid_230"]["error"] and "perfect_storm" in md and "Selection luck" in md
    assert res["written"]
    size = j["mainnet_equity"]                                           # the book size tested is in both reports
    assert size["usd"] == float(mn.config()["cap_usd"]) == j["stress"]["mainnet"]["spec"]["equity"]
    assert f"Mainnet book tested at **${size['usd']:,.0f}**" in md and f"## mainnet (${size['usd']:,.0f} book)" in md


def test_run_records_a_given_mainnet_equity_and_tests_the_book_at_it(tmp_path):
    g = {"inputs": inputs(), "liquidity": sc.Liquidity(), "preps": {}, "records": {}, "variants": {}, "forward": {}, "probes": {}, "errors": {}}
    small = sc.run(gathered=g, now=pd.Timestamp("2026-11-25 01:00"), out_dir=tmp_path, mainnet_equity=5_000)
    big = sc.run(gathered=g, now=pd.Timestamp("2026-11-25 02:00"), out_dir=tmp_path, mainnet_equity=250_000)
    j = json.loads((tmp_path / "stress_committee_20261125T020000Z.json").read_text(encoding="utf-8"))
    md = (tmp_path / "stress_committee_20261125T020000Z.md").read_text(encoding="utf-8")
    assert j["mainnet_equity"]["usd"] == 250_000.0 and j["mainnet_equity"]["source"].startswith("given")
    assert j["stress"]["mainnet"]["spec"]["equity"] == 250_000.0 and j["stress"]["testnet"]["spec"]["equity"] == se.PAPER_EQUITY
    assert "Mainnet book tested at **$250,000** (given (--mainnet-equity))" in md
    a, b = small["stress"]["mainnet"]["synthetic"]["short_squeeze"]["exch_off"], big["stress"]["mainnet"]["synthetic"]["short_squeeze"]["exch_off"]
    assert b["slippage_pct"] > a["slippage_pct"]                         # the same weights cost more to close at fifty times the dollars
    assert small["stress"]["testnet"]["synthetic"] == big["stress"]["testnet"]["synthetic"]     # the testnet book does not move with it
    with pytest.raises(ValueError):
        sc.run(gathered=g, out_dir=tmp_path, mainnet_equity=float("nan"))


def test_run_without_targets_still_writes_the_statistics(tmp_path):
    g = {"inputs": inputs(targets=None), "records": {}, "variants": {}, "forward": {}, "probes": {}, "errors": {}}
    res = sc.run(gathered=g, now=pd.Timestamp("2026-11-20"), out_dir=tmp_path)
    assert "error" in res["stress"] and "stats" in res and res["mainnet_equity"]["usd"] > 0


def test_throttle_cut_stays_bounded_when_carry_part_exceeds_the_leg():
    """Audit V05: when another sleeve nets against carry on a coin, the carry part is larger than the leg (share above 1). Each throttle
    cut then raised the share, and once a cut closed more than the whole leg the old max(1e-12, ...) clamp made it about 1e12: the next
    cut 'closed' trillions. The carry part is a signed notional; cutting it can flip the leg to the other sleeve's side, nothing more."""
    spec = sc.books(False)["testnet"]
    s = 1.2                                    # 1.02-1.06 in the 2026-11-21 snapshot runs away the same way, only later
    book = {"weights": {"AAA": 1.0, "BBB": -1.0, "CCC": -1.0},
            "parts": {"carry": {"AAA": 1.0 * s, "BBB": -1.0 * s}, "band": {"AAA": 1.0 - s, "BBB": -(1.0 - s), "CCC": -1.0}, "fade": {}}}
    days = 20
    ret = pd.DataFrame({"AAA": np.full(days, -0.008), "BBB": np.full(days, 0.008), "CCC": np.full(days, 0.008)})
    fund = ret * 0
    r = sc.simulate_shock(book, spec, sc.Shock("edge_reversal", "", ret, fund, step_hours=24), sc.Liquidity(), exch=False)
    assert math.isfinite(r["loss"]) and r["loss"] <= 1.0, r
    assert r["account_liquidated"] is None, r
    assert r["slippage_pct"] < 0.05, r


def carry_fixture(seed: int = 7, days: int = 700, n: int = 24):
    """A panel where a coin's Binance funding on day D tells its return on D+1 and nothing after. Weights fixed at Monday's close on
    Monday's funding (the registered, same-day record) earn that; the live form, which sees Monday's funding only on Tuesday, cannot."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=days)
    cols = [f"C{k}" for k in range(n)]
    f = pd.DataFrame(rng.normal(0, 1e-3, (days, n)), index=idx, columns=cols)
    r = -8.0 * f.shift(1).fillna(0.0) + rng.normal(0, 0.01, (days, n))
    P = 100 * (1 + r).cumprod()
    D = {"P": P, "V": pd.DataFrame(5e7, index=idx, columns=cols), "F": P * 0.0}
    return D, f


def test_committee_scores_the_live_carry_form_beside_the_registered_one(monkeypatch):
    """Audit S04: the committee's carry row was the same-day record only, a signal the live book cannot see. It now also scores the
    live form (cap_study.carry_signal, one day late), and a same-day edge does not survive into it."""
    from apex import hl_edge, hl_search3
    D, f = carry_fixture()
    monkeypatch.setattr(hl_search3, "extended_panel", lambda *_a, **_k: D)
    monkeypatch.setattr(hl_edge, "binance_funding", lambda coins, idx, *a, **k: f.reindex(idx)[coins])
    same_day = sc.sharpe(sc.carry_record().dropna(), 365)
    live = sc.sharpe(sc.carry_record(live_form=True).dropna(), 365)
    assert same_day > 1.0 and live < 0.5 * same_day, (same_day, live)
    print(f"\ncarry fixture: registered same-day Sharpe {same_day:.2f}, live form {live:.2f}")


def test_gather_and_report_carry_both_forms(monkeypatch, tmp_path):
    """The statistics table, the bug probes, the PBO families and the walk-forward each carry a live-form row next to the registered one."""
    rng = np.random.default_rng(5)
    idx = pd.date_range("2023-01-01", periods=600)
    calls = []

    def rec(delay=0, live_form=False):
        calls.append(("record", delay, live_form))
        return pd.Series(rng.normal(0.0005 if not live_form else 0.0, 0.006, 600), index=idx)

    def var(live_form=False):
        calls.append(("variants", live_form))
        return pd.DataFrame(rng.normal(0, 0.01, (600, 6)), index=idx)
    monkeypatch.setattr(sc, "carry_record", rec)
    monkeypatch.setattr(sc, "carry_variants", var)
    for name in ("book_inputs", "load_binance_panel", "band_record", "forward_records", "fade_real_costs", "tape_liquidity"):
        monkeypatch.setattr(sc, name, lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("fixture")))
    from apex import cap_study as cs, hl_xyz as x
    monkeypatch.setattr(cs, "load_history", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("fixture")))
    monkeypatch.setattr(x, "load", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("fixture")))
    g = sc.gather(quick=True, root=tmp_path)
    assert ("record", 0, True) in calls and ("variants", True) in calls
    assert set(g["records"]) == {"carry_hl", "carry_hl_live_form"}
    assert "carry_sharpe_live_form" in g["probes"] and "carry_sharpe_on_time" in g["probes"]
    assert g["variants"]["carry_family_live_form"] is not None
    res = sc.run(gathered={**g, "inputs": inputs(targets=None)}, now=pd.Timestamp("2026-11-21"), out_dir=tmp_path)
    t = res["stats"]
    assert "carry_hl_live_form" in t["components"] and "carry_family_live_form" in t["pbo"]
    assert "carry_mult_testnet_stops_live_form" in t["walk_forward"] and "carry_mult_testnet_stops" in t["walk_forward"]
    md = (tmp_path / "stress_committee_20261121T000000Z.md").read_text(encoding="utf-8")
    assert "carry_hl_live_form is the live form" in md
