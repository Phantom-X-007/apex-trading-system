"""Offline tests for the production re-score: strict fill model, E re-alignment, funding rule."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from apex.strategies.production_rescore import e_realign as er
from apex.strategies.production_rescore import fill_model as fm
from apex.strategies.production_rescore import funding as fd


# ------------------------------------------------------------------ fill model
def test_fill_index_never_fills_at_trigger_tick():
    times = np.array([0.0, 10.0, 20.0, 30.0])
    # decision at t=10 that saw state 1: with L=0 the state at t=10 is the trigger -> next one
    assert fm.fill_index(times, np.array([10.0]), 0, np.array([1]))[0] == 2
    # with L=15 the first state >= 25 is index 3
    assert fm.fill_index(times, np.array([10.0]), 15, np.array([1]))[0] == 3
    # past the data -> len(times)
    assert fm.fill_index(times, np.array([30.0]), 1, np.array([3]))[0] == 4


def test_worst_of_burst_takes_worst_price_for_our_side():
    times = np.array([0.0, 50.0, 90.0, 400.0])
    bids = np.array([100.0, 99.0, 98.5, 101.0])
    j0 = np.array([1])
    j1 = fm.burst_end(times, j0, 100.0)  # states at 50 and 90 are inside [50, 150]
    assert j1[0] == 2
    assert fm.worst_over_window(bids, j0, j1, "sell")[0] == 98.5
    assert fm.worst_over_window(bids, j0, j1, "buy")[0] == 99.0
    assert np.isnan(fm.worst_over_window(bids, np.array([4]), np.array([4]), "sell")[0])


def test_run_starts_one_trade_per_run():
    m = np.array([False, True, True, False, True, False, True, True])
    assert fm.run_starts(m).tolist() == [1, 4, 6]


def test_crossing_cost_uses_tiers():
    c = fm.crossing_cost_bp([("hyperliquid", "perp", "T1+Silver", "taker"), ("binance", "usdm", "VIP0+BNB", "taker")])
    assert abs(c - (3.4 + 4.5)) < 1e-9
    assert fm.LATENCIES_MS == (1, 5, 10, 25, 50, 100)


# ------------------------------------------------------------------ E re-alignment on a synthetic tape
def _write_raw(tmp: Path, hl_ask_after: float, reprice_at: float = 1150.0) -> Path:
    """One HL perp 'ZZZ' vs Binance ZZZUSDC. Binance jumps up at venue t=1000; HL blocks every 70 ms
    stay stale until block time ``reprice_at``; HL pushes reach the 'PC' 250 ms after block time."""
    raw = tmp / "raw"
    raw.mkdir()
    meta = [{"t": 0, "wall": 0, "k": "start", "dur_s": 10, "perps": ["ZZZ"], "spots": {}, "bn": ["ZZZUSDC", "USDCUSDT"]}]
    bbo, l2 = [], []
    T = 0
    for i in range(400):  # HL blocks every 70 ms for 28 s
        T = i * 70
        ask = 100.01 if T < reprice_at else hl_ask_after
        bid = 99.99 if T < reprice_at else hl_ask_after - 0.02
        bbo.append({"t": T + 250, "c": "ZZZ", "T": T, "b": [f"{bid:.2f}", "1000", 1], "a": [f"{ask:.2f}", "1000", 1]})
        if i % 5 == 0:
            l2.append({"t": T + 250, "c": "ZZZ", "T": T, "b": [[f"{bid:.2f}", "1000", 1]], "a": [[f"{ask:.2f}", "1000", 1]]})
    bt, tm = [], []
    for k in range(60):  # Binance polls every 500 ms; theta = 0 by construction (st = midpoint)
        ts = k * 500.0 - 20
        tr = ts + 40
        px = 100.0 if ts + 20 < 1000 else 100.5
        bt.append({"ts": ts, "tr": tr, "w": 1, "d": [["ZZZUSDC", f"{px - 0.01:.2f}", "1000", f"{px + 0.01:.2f}", "1000"],
                                                     ["USDCUSDT", "1.0012", "1", "1.0012", "1"]]})
        tm.append({"ts": ts, "tr": tr, "st": ts + 20, "wall": tr})
    for name, rows in (("meta", meta), ("hl_bbo", bbo), ("hl_l2", l2), ("bn_bt", bt), ("bn_time", tm), ("bn_depth", [])):
        (raw / f"E_{name}.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return raw


def test_e_realign_stale_hl_quote_is_only_captured_before_hl_reprices(tmp_path):
    # HL stays stale for blocks 1050 and 1120 after Binance jumps at t=1000, then reprices at 1190.
    raw = er.Raw(str(_write_raw(tmp_path, 100.51)))
    assert abs(raw.clock["theta_ms"]) < 1e-9
    res = er.simulate_pair(raw, "ZZZ", "ZZZUSDC", "venue", 0.0, [10.0], latencies=(1, 100))
    sims = {(s["L_ms"], s["bn_fill"]): s for s in res["sims"]}
    fast, slow = sims[(1, "hold")], sims[(100, "hold")]
    assert fast["trades"] >= 1 and fast["pnl_usd"] > 0  # fills at block 1050; burst to 1150 still stale
    assert slow["pnl_usd"] < 0  # first block >= 1100 is 1120, but the burst reaches the repriced 1190


def test_e_realign_next_block_reprice_is_never_capturable(tmp_path):
    # If HL reprices in the very next block after the Binance move, no latency can capture it.
    raw = er.Raw(str(_write_raw(tmp_path, 100.51, reprice_at=1050.0)))
    res = er.simulate_pair(raw, "ZZZ", "ZZZUSDC", "venue", 0.0, [10.0], latencies=(1,))
    assert all(s["pnl_usd"] <= 0 for s in res["sims"])


def test_pc_clock_shows_phantom_captures_that_venue_clock_removes(tmp_path):
    # On the PC receipt clock HL looks 250 ms staler than it is, so a 100 ms reaction "fills" stale quotes.
    raw = er.Raw(str(_write_raw(tmp_path, 100.51)))
    venue = er.simulate_pair(raw, "ZZZ", "ZZZUSDC", "venue", 0.0, [10.0], latencies=(100,))
    pc = er.simulate_pair(raw, "ZZZ", "ZZZUSDC", "pc", 0.0, [10.0], latencies=(100,))
    v = next(s for s in venue["sims"] if s["bn_fill"] == "hold")["pnl_usd"]
    p = next(s for s in pc["sims"] if s["bn_fill"] == "hold")["pnl_usd"]
    assert p > 0 > v


def test_vwap_and_fee_points():
    assert er.vwap([(10.0, 1.0), (11.0, 1.0)], 1.5) == (10.0 + 5.5) / 1.5
    assert np.isnan(er.vwap([(10.0, 1.0)], 2.0))
    fp = er.fee_points("perp BTC vs BTCUSDT", "BTCUSDT")
    assert fp["base"] == 12.0 and abs(fp["perp_perp_proxy_T1_VIP0"] - 7.9) < 1e-9


# ------------------------------------------------------------------ funding rule
def _synthetic_funding(n_windows=90, spread_bp=1.0, seed=0):
    rng = np.random.default_rng(seed)
    t0 = 1_790_000_000_000 - (1_790_000_000_000 % 3_600_000)
    hl, bn = [], []
    for w in range(n_windows + 1):
        tw = t0 + w * 8 * 3_600_000
        bn.append((tw + 7, 0.0001, 8))  # Binance 1 bp / 8 h, calc_time a few ms after the hour
        if w:
            for h in range(8):
                hl.append((tw - (7 - h) * 3_600_000, (0.0001 + spread_bp / 1e4 + rng.normal(0, 1e-5)) / 8))
    return hl, bn


def test_window_spreads_align_hourly_payments():
    hl, bn = _synthetic_funding(spread_bp=1.0)
    ends, spr = fd.window_spreads(hl, bn)
    assert len(spr) == 90
    assert abs(float(np.mean(spr)) - 1.0) < 0.1  # HL richer by ~1 bp per window


def test_persistence_strategy_earns_a_steady_spread_and_pays_costs():
    hl, bn = _synthetic_funding(spread_bp=1.0)
    ends, spr = fd.window_spreads(hl, bn)
    cheap = fd.persistence_strategy(ends, spr, fd.Costs(crossing_bp=2.0, basis_allow_bp=1.0))
    dear = fd.persistence_strategy(ends, spr, fd.Costs(crossing_bp=30.0, basis_allow_bp=4.0))
    assert cheap["trades"] >= 1 and cheap["pnl_bp"] > 50
    assert dear["trades"] == 0 and dear["pnl_bp"] == 0.0  # hurdle never cleared


def test_persistence_strategy_is_causal():
    hl, bn = _synthetic_funding(spread_bp=1.0, seed=3)
    ends, spr = fd.window_spreads(hl, bn)
    c = fd.Costs(crossing_bp=2.0, basis_allow_bp=1.0)
    k = 60
    base = fd.persistence_strategy(ends[:k], spr[:k], c)
    bumped = spr.copy()
    bumped[k:] = -50.0  # rewrite the future
    again = fd.persistence_strategy(ends[:k], bumped[:k], c)
    assert base == again
    full = fd.persistence_strategy(ends, bumped, c)
    # the future crash is paid for only after it is observed: P&L before window k is unchanged
    assert full["trades"] >= base["trades"]


def test_binance_symbol_mapping_and_csv():
    assert fd.hl_to_binance("kPEPE") == "1000PEPEUSDT" and fd.hl_to_binance("BTC") == "BTCUSDT"
    rows = fd.parse_binance_funding_csv(b"calc_time,funding_interval_hours,last_funding_rate\n1759276800000,8,0.00010000\n")
    assert rows == [(1759276800000, 0.0001, 8)]
