"""apex/edge_scaling.py: the copied ledger step equals ledger_verify.step, size walks the recorded book honestly, slicing is measured right."""
from __future__ import annotations

import copy
import math

import pandas as pd
import pytest

from apex import edge_scaling as es
from apex.fund import ledger_verify as lv

REG = {"band": 0.003, "equity": 10_000.0, "perp_leverage": 5.0, "fees_bp": {"perp": 4.5, "spot": 7.0, "builder": 9.0, "builder_growth": 0.9},
       "flat_slip_bp": {"perp": 6.0, "spot": 2.0}, "books": {"core": {"kind": "core"}}}


def _book(mid: float, step: float, size: float, levels: int = 20):
    bids = [[f"{mid - step * (i + 0.5):.6f}", f"{size:.6f}"] for i in range(levels)]
    asks = [[f"{mid + step * (i + 0.5):.6f}", f"{size:.6f}"] for i in range(levels)]
    return [bids, asks]


def _inputs(t_ms: int, mids, rates=None, l2=True):
    return {"mids": {c: str(m) for c, m in mids.items()},
            "funding": {c: [[t_ms - 1000, r, mids[c], "candle"]] for c, r in (rates or {}).items()},
            "l2": {c: _book(m, m * 1e-4, 0.5) for c, m in mids.items()} if l2 else {}, "growth": {}}   # 10 units a side


def test_copied_step_equals_ledger_verify_step():
    t0, t1, t2 = "2026-11-08T03:00:00Z", "2026-11-08T04:00:00Z", "2026-11-08T05:00:00Z"
    ms1 = int(pd.Timestamp(t1).timestamp() * 1000)
    ms2 = int(pd.Timestamp(t2).timestamp() * 1000)
    prev = {"equity": 10_000.0, "units": {}, "marks": {}, "applied": {}}
    fr1 = {"BTC": 0.3, "ETH": -0.2, "spot:HYPE": 0.5, "HYPE": -0.5}
    inp1 = _inputs(ms1, {"BTC": 50_000.0, "ETH": 3_000.0, "spot:HYPE": 60.0, "HYPE": 60.1})
    a = lv.step(copy.deepcopy(prev), t0, t1, inp1, fr1, REG, 0.0)
    b = es.step(copy.deepcopy(prev), t0, t1, inp1, fr1, REG, 0.0, es.walk_recorded)
    for k in ("price", "funding", "borrow", "cost", "equity", "units", "applied"):
        assert a[k] == b[k], k
    fr2 = {"BTC": 0.1, "ETH": -0.2, "spot:HYPE": 0.5, "HYPE": -0.5, "SOL": 0.2}
    inp2 = _inputs(ms2, {"BTC": 51_000.0, "ETH": 2_950.0, "spot:HYPE": 59.0, "HYPE": 58.7, "SOL": 140.0}, rates={"HYPE": 1.25e-5, "ETH": -2e-5})
    a2 = lv.step(a, t1, t2, inp2, fr2, REG, 0.08)
    b2 = es.step(b, t1, t2, inp2, fr2, REG, 0.08, es.walk_recorded)
    for k in ("price", "funding", "borrow", "cost", "equity", "units", "applied"):
        assert a2[k] == pytest.approx(b2[k]) if isinstance(a2[k], float) else a2[k] == b2[k], k
    assert b2["traded"] > 0 and b2["beyond"] > 0.0          # equal to the ledger's own step even past the recorded depth


def test_walk_linear_matches_the_recorded_walk_inside_depth_and_is_worse_past_it():
    levels = [[100.0 + i, 1.0] for i in range(5)]               # asks 100..104, depth 5
    assert es.walk_linear(levels, 3.0) == es.walk_recorded(levels, 3.0) == (pytest.approx(101.0), 0.0)
    px_rec, past_rec = es.walk_recorded(levels, 10.0)
    px_lin, past_lin = es.walk_linear(levels, 10.0)
    assert past_rec == past_lin == pytest.approx(5.0)
    # recorded: rest at 104; linear: rest at 100 + 4 * (5 + 10) / 10 = 106
    assert px_rec == pytest.approx((510.0 + 5 * 104.0) / 10.0) and px_lin == pytest.approx((510.0 + 5 * 106.0) / 10.0)
    assert px_lin > px_rec
    bids = [[100.0 - i, 1.0] for i in range(5)]                   # selling walks down: the linear book is lower still
    assert es.walk_linear(bids, 10.0)[0] < es.walk_recorded(bids, 10.0)[0]


def _entries(n_hours: int = 30):
    reg = copy.deepcopy(REG)
    t = pd.Timestamp("2026-11-08T03:00:00Z")
    out = [{"kind": "genesis", "t": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "registry": reg}]
    px = 50_000.0
    for i in range(1, n_hours + 1):
        ti = t + pd.Timedelta(hours=i)
        px *= 1.0 + 0.002 * math.sin(i)
        frac = 0.3 if (i // 6) % 2 == 0 else 0.6
        body = {"binance_sleeve_perps": {"BTC": frac}, "hype_sleeve": {}}
        inp = _inputs(int(ti.timestamp() * 1000), {"BTC": px})
        inp["targets"] = {"core": {"body": body}}
        inp["borrow_apr"] = 0.0
        out.append({"kind": "hour", "t": ti.strftime("%Y-%m-%dT%H:%M:%SZ"), "inputs": inp})
    return out


def test_replay_at_the_registered_equity_equals_a_ledger_walk_and_size_costs_more():
    entries = _entries()
    mine = es.replay_book(entries, "core", 10_000.0, es.walk_recorded)
    state, t0 = {"equity": 10_000.0, "units": {}, "marks": {}, "applied": {}}, entries[0]["t"]
    for e in entries[1:]:
        fr = lv.fractions("core", e["inputs"]["targets"]["core"]["body"])
        state = lv.step(state, t0, e["t"], e["inputs"], fr, REG, 0.0)
        t0 = e["t"]
    assert mine["path"][-1][1] == pytest.approx(state["equity"], abs=1e-9)
    small = es.summarize(es.replay_book(entries, "core", 10_000.0, es.walk_linear))
    big = es.summarize(es.replay_book(entries, "core", 10_000_000.0, es.walk_linear))
    assert small["beyond_share"] == 0.0 and big["beyond_share"] > 0.5
    assert big["cost_bp_traded"] > small["cost_bp_traded"]
    cap = es.capacity(entries, ["core"], (10_000.0, 10_000_000.0))["core"]
    assert cap[0]["status"] == "MEASURED" and cap[1]["status"] == "CAPACITY_EXCEEDED"


def test_concentration_adds_up_to_the_book():
    entries = _entries()
    k = es.concentration(entries, "core")
    total = es.replay_book(entries, "core", 10_000.0, es.walk_recorded)
    assert k["net_usd"] == pytest.approx(total["path"][-1][1] - 10_000.0, abs=1e-6)
    assert k["largest_coin"] == "BTC" and k["net_without_largest"] == pytest.approx(0.0, abs=1e-6)


def test_hedge_entry_slicing_is_cheaper_for_size_and_costs_at_least_the_fees():
    spot = ([[59.99 - 0.01 * i, 100.0] for i in range(20)], [[60.01 + 0.01 * i, 100.0] for i in range(20)])
    perp = ([[60.04 - 0.01 * i, 100.0] for i in range(20)], [[60.06 + 0.01 * i, 100.0] for i in range(20)])
    hours = {f"2026-12-06 {h:02d}": {es.HEDGE_SPOT: spot, es.HEDGE_PERP: perp} for h in range(24)}
    rows = {(r["size_usd"], r["slices"]): r for r in es.hedge_entry(hours, [10_000.0, 1_000_000.0], [1, 6])}
    assert rows[(10_000.0, 1)]["median_bp"] >= es.SPOT_TAKER_BP + es.PERP_TAKER_BP
    assert rows[(1_000_000.0, 6)]["median_bp"] < rows[(1_000_000.0, 1)]["median_bp"]
    assert rows[(1_000_000.0, 1)]["past_depth_median"] > rows[(1_000_000.0, 6)]["past_depth_median"]
    assert rows[(10_000.0, 6)]["starts"] == 24 - 6 + 1                 # a start needs all six slice hours on the tape


def test_ladder_is_capital_times_sharpe_squared():
    assert es.ladder_multiple(0.68, 1.39, 10_000, 10_000) == pytest.approx((1.39 / 0.68) ** 2)
    assert es.ladder_multiple(1.0, 1.0, 10_000, 100_000) == pytest.approx(10.0)
    assert math.isnan(es.ladder_multiple(0.0, 1.0, 1, 1))


def test_module_is_paper_only():
    assert es.EXECUTION_MODE == "PAPER_SHADOW_ONLY" and es.LIVE_ORDER_CAPABLE is False
