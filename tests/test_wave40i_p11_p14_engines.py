"""Wave 40-I: Pillar P14 (HL-tradable Kalman / OU stat-arb) and Pillar P11 (weather ensemble, cross-venue guard, H16 latency scorer).

Offline, deterministic, no network, no host paths. Covers pure-function unit tests, seeded property tests, causal lookahead-shuffling proofs
with deliberately leaky negative controls, the Hyperliquid-universe filter, Kalshi / Polymarket fee arithmetic and the resolution-divergence
guard, strictly capped Kelly sizing, exact-Decimal zero-float JSON, SHA-256 tamper rejection, a sealed-window test on a synthetic lake with
poisoned post-holdout rows, and real-data smoke tests that run only when the local lake / state exist.
"""
from __future__ import annotations

import ast
import copy
import json
import math
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import hl_tradable_kalman_statarb as k
from apex import prediction_weather_live_edge as w
from apex import weather_markets as wm

ROOT = Path(__file__).resolve().parents[1]
K_PATH = ROOT / "apex" / "hl_tradable_kalman_statarb.py"
W_PATH = ROOT / "apex" / "prediction_weather_live_edge.py"
PROPOSAL = ROOT / "docs" / "pending" / "WAVE40I_P11_P14_ENGINES_PROPOSAL.md"
BOGUS = Path("Z:/apex-test-no-such-dir")
NOW = 1_796_045_590_000

DATA = k._discover_dir(None, "APEX_DATA_DIR", "data")
STATE = w._discover_dir(None, "APEX_STATE_DIR", "state")
HAVE_LAKE = DATA is not None and all((DATA / p).exists() for p in ("hl/d1/BTC.parquet", "hl/d1/ETH.parquet", "hl/stats/daily_usd_volume_by_coin.parquet",
                                                                    "hl/stats/funding_rate.parquet"))
HAVE_STATE = STATE is not None and (STATE / "weather_markets.json").is_file()
needs_lake = pytest.mark.skipif(not HAVE_LAKE, reason="local Hyperliquid lake is not present on this machine")
needs_state = pytest.mark.skipif(not HAVE_STATE, reason="local weather state is not present on this machine")


def _no_floats(raw: str) -> None:
    def hook(value):
        raise AssertionError(f"float on the wire: {value}")
    json.loads(raw, parse_float=hook, parse_constant=hook)


def _rehash(mod, doc):
    doc["snapshot_sha256"] = mod.compute_snapshot_sha256(doc)
    return doc


# ===========================================================================
# Module hygiene
# ===========================================================================
@pytest.mark.parametrize("mod,path", [(k, K_PATH), (w, W_PATH)])
def test_constitutional_flags_and_no_live_imports(mod, path):
    assert mod.PAPER_SHADOW_ONLY is True and mod.LIVE_ORDER_CAPABLE is False and mod.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert mod.WAVE == "40-I"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("apex.live"), node.module
            assert (node.module or "") not in ("subprocess", "socket", "requests", "ccxt", "urllib.request")
        if isinstance(node, ast.Import):
            assert all(not a.name.startswith("apex.live") and a.name not in ("subprocess", "socket", "ccxt", "requests") for a in node.names)
        if isinstance(node, ast.Call):
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
            assert name not in ("system", "popen", "eval", "exec", "to_parquet", "to_csv", "unlink", "rmtree"), name


def test_only_the_opt_in_episode_logger_may_write():
    """P14 is strictly read-only. P11 has exactly one write path, ``append_episode_log``, and the snapshot builder never calls it."""
    for path, allowed in ((K_PATH, set()), (W_PATH, {"append_episode_log"})):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        writers = set()
        for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
            for node in ast.walk(fn):
                if isinstance(node, ast.Call):
                    f = node.func
                    name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
                    modes = [a.value for a in node.args[:2] if isinstance(a, ast.Constant) and isinstance(a.value, str)]
                    if name in ("write_text", "write_bytes", "mkdir") or (name == "open" and any(set(m) & set("wax+") for m in modes)):
                        writers.add(fn.name)
        assert writers <= allowed, writers
    src = W_PATH.read_text(encoding="utf-8")
    build = src[src.index("def build_prediction_weather_edge_snapshot"):src.index("def verify_prediction_weather_edge_snapshot")]
    assert "append_episode_log" not in build


@pytest.mark.parametrize("path", [K_PATH, W_PATH])
def test_modules_never_touch_protected_files(path):
    text = path.read_text(encoding="utf-8").replace("docs/HL_EDGE.md", "")
    for needle in ("mainnet/ARMED", "launch_lock.json", "oms_switches", "run.ps1", "trials.REGISTRY_TRIALS ="):
        assert needle not in text, needle
    assert "apex.trials import REGISTRY_TRIALS" in K_PATH.read_text(encoding="utf-8")        # read-only import, never an edit


def test_h16_vocabulary_matches_the_existing_h16_module():
    from apex import real_mm_and_speed_holes as h
    assert w.H16_ALLOWED_VISIBILITY == h.H16_ALLOWED_VISIBILITY
    assert w.H16_FEED_CATEGORIES == h.H16_FEED_CATEGORIES


# ===========================================================================
# P14: universe filter
# ===========================================================================
UNI = frozenset({"BTC", "ETH", "SOL", "AVAX", "SUI", "ARB", "OP", "kPEPE", "DOGE", "HYPE"})


@pytest.mark.parametrize("token,expect", [
    ("BTC", "BTC"), ("btc", "BTC"), ("BTCUSDT", "BTC"), ("btc-perp", "BTC"), ("BTC/USDC:USDC", "BTC"), ("1000PEPEUSDT", "kPEPE"),
    ("PEPE", "kPEPE"), ("kPEPE", "kPEPE"), ("xyz:AAPL", None), ("@107", None), ("1INCH", None), ("", None), (None, None), (5, None), ("BTC ETH", None),
])
def test_resolve_hl_coin(token, expect):
    assert k.resolve_hl_coin(token, UNI) == expect


def test_screen_pairs_accepts_only_core_hl_perps_with_a_reason_for_every_rejection():
    cands = [("SOL", "AVAX", "L1"), ("ETH", "1INCH", "CEX"), ("BTC", "xyz:AAPL", "BUILD"), ("BTC", "@107", "SPOT"), ("ETH", "ETH", "SAME"),
             "SOL/SUI", "SUI", ("DOGE", "PEPE", "MEME"), ("SOL", "AVAX", "DUP"), ("ARB", "ANKR", "CEX")]
    out = k.screen_pairs(cands, UNI)
    assert [p["pair"] for p in out["accepted"]] == ["SOL/AVAX", "SOL/SUI", "DOGE/kPEPE"]
    reasons = {r["pair"]: r["reason"] for r in out["rejected"]}
    assert reasons["ETH/1INCH"] == "LEG_NOT_IN_HL_PERP_UNIVERSE" and reasons["BTC/xyz:AAPL"] == "BUILDER_DEX_OR_SPOT_INDEX_NOT_CORE_PERP"
    assert reasons["BTC/@107"] == "BUILDER_DEX_OR_SPOT_INDEX_NOT_CORE_PERP" and reasons["ETH/ETH"] == "SAME_LEG"
    assert reasons["SUI"] == "MALFORMED_PAIR" and reasons["SOL/AVAX"] == "DUPLICATE_PAIR" and reasons["ARB/ANKR"] == "LEG_NOT_IN_HL_PERP_UNIVERSE"
    assert next(r for r in out["rejected"] if r["pair"] == "ETH/1INCH")["missing_legs"] == "1INCH"
    assert len(out["accepted"]) + len(out["rejected"]) == len(cands)
    assert k.screen_pairs(cands, UNI) == out                                    # deterministic


def test_property_a_pair_is_accepted_iff_both_legs_are_in_the_universe():
    rng = np.random.default_rng(3)
    names = sorted(UNI) + ["ZZZ", "QQQ", "AAA"]
    for _ in range(200):
        a, b = rng.choice(names, 2)
        ok = a in UNI and b in UNI and a != b
        assert k.is_hl_tradable_pair(a, b, UNI) is bool(ok)


def test_every_candidate_pair_leg_is_in_the_static_reference_and_every_decoy_is_not_tradable():
    ref = k.HL_PERP_STATIC_REFERENCE
    acc = k.screen_pairs(k.CANDIDATE_PAIRS, ref)
    assert len(acc["accepted"]) == len(k.CANDIDATE_PAIRS) and not acc["rejected"]
    assert k.screen_pairs(k.SCREEN_DECOYS, ref)["accepted"] == []
    assert len(k.CANDIDATE_PAIRS) == 11


# ===========================================================================
# P14: Kalman filter, OU half-life, variance ratio
# ===========================================================================
def test_kalman_recovers_the_hedge_ratio_and_is_nan_during_warmup():
    ly, lx = k.synthetic_cointegrated_pair(n=900, seed=11, beta=1.3, phi=0.9, sigma=0.03)
    kf = k.kalman_hedge_filter(ly, lx)
    assert np.isnan(kf["z"][:int(k.KALMAN_PARAMS["warmup"])]).all() and np.isfinite(kf["z"][int(k.KALMAN_PARAMS["warmup"]) + 1:]).all()
    assert abs(np.nanmedian(kf["beta_post"][-200:]) - 1.3) < 0.15
    assert np.all(kf["S"][np.isfinite(kf["S"])] > 0)


def test_kalman_input_validation_and_bad_bars():
    ly, lx = k.synthetic_cointegrated_pair(n=200)
    with pytest.raises(k.StatArbInputError):
        k.kalman_hedge_filter(ly, lx[:-1])
    with pytest.raises(k.StatArbInputError):
        k.kalman_hedge_filter(ly, lx, q_beta=-1.0)
    with pytest.raises(k.StatArbInputError):
        k.kalman_hedge_filter(ly, lx, lam_r=1.5)
    bad_ly = ly.copy()
    bad_ly[100] = np.nan
    bad_ly[101] = np.inf
    out = k.kalman_hedge_filter(bad_ly, lx)
    assert np.isnan(out["z"][100]) and np.isnan(out["z"][101]) and np.isfinite(out["z"][102])
    assert np.isfinite(out["z"][150])                                              # state carried across a short gap


def test_a_long_gap_resets_the_filter_and_restarts_warmup():
    ly, lx = k.synthetic_cointegrated_pair(n=400)
    ly = ly.copy()
    ly[200:210] = np.nan                                                            # longer than max_gap
    out = k.kalman_hedge_filter(ly, lx)
    assert np.isnan(out["z"][210:210 + int(k.KALMAN_PARAMS["warmup"])]).all() and np.isfinite(out["z"][210 + int(k.KALMAN_PARAMS["warmup"]) + 2])


@pytest.mark.parametrize("phi", [0.8, 0.9, 0.95])
def test_ou_half_life_matches_the_ar1_truth(phi):
    rng = np.random.default_rng(int(phi * 100))
    e = np.zeros(2500)
    for t in range(1, len(e)):
        e[t] = phi * e[t - 1] + rng.normal(0, 1)
    hl = k.rolling_ou_half_life(e, window=400)
    true = -math.log(2) / math.log(phi)
    assert abs(np.nanmedian(hl[400:]) - true) / true < 0.35
    assert np.isnan(hl[:400]).all()


def test_ou_half_life_edge_cases():
    rng = np.random.default_rng(1)
    walk = np.cumsum(rng.normal(size=2000))
    assert np.isnan(k.rolling_ou_half_life(walk, window=300)[1500]) or k.rolling_ou_half_life(walk, window=300)[1500] > 60   # not mean reverting
    flip = np.array([1.0, -1.0] * 300)
    assert k.rolling_ou_half_life(flip, window=100)[300] == 0.0                     # phi <= 0: faster than a bar, untradable
    assert np.isnan(k.rolling_ou_half_life(np.zeros(300), window=100)).all()          # zero variance
    with pytest.raises(k.StatArbInputError):
        k.rolling_ou_half_life(walk, window=5)
    holes = np.full(200, np.nan)
    assert np.isnan(k.rolling_ou_half_life(holes, window=50)).all()


def test_variance_ratio_baseline_freezes_during_stress():
    s = np.concatenate([np.full(200, 1.0), np.full(100, 25.0)])
    z = np.concatenate([np.zeros(200), np.full(100, 3.0)])
    vr = k.innovation_variance_ratio(s, z)
    assert vr[100] == pytest.approx(1.0) and vr[250] == pytest.approx(25.0) and vr[299] == pytest.approx(25.0)    # baseline did not chase the break
    assert np.isnan(k.innovation_variance_ratio(np.array([np.nan, -1.0, 0.0]), np.zeros(3))).all()


# ===========================================================================
# P14: causality (lookahead-shuffling proof + leaky negative control)
# ===========================================================================
@pytest.mark.parametrize("seed", [3, 5, 8, 13])
def test_property_the_decision_stack_ignores_the_future(seed):
    ly, lx = k.synthetic_cointegrated_pair(n=620, seed=seed, phi=0.9, sigma=0.03)
    pf = k.causal_proof(k.signal_stack, {"log_y": ly, "log_x": lx}, event_col=4, seed=seed)
    assert pf["passed"] and pf["negative_control_detected"] and pf["mismatched_cuts"] == 0 and pf["position_changes"] > 0
    cut = 380
    base = k.signal_stack(ly, lx)[:cut]
    ly2, lx2 = ly.copy(), lx.copy()
    rng = np.random.default_rng(seed)
    ly2[cut:], lx2[cut:] = rng.permutation(ly[cut:]), rng.permutation(lx[cut:])
    after = k.signal_stack(ly2, lx2)[:cut]
    assert k._digest_array(base) == k._digest_array(after)


def test_the_proof_catches_a_leaky_pipeline_and_a_vacuous_pipeline_is_not_a_pass():
    ly, lx = k.synthetic_cointegrated_pair(n=620, seed=3, phi=0.9, sigma=0.03)
    leaky = k.causal_proof(k.leaky_signal_stack, {"log_y": ly, "log_x": lx}, event_col=4)
    assert leaky["mismatched_cuts"] > 0 and not leaky["passed"]
    flat = np.linspace(1.0, 1.1, 620)
    vac = k.causal_proof(k.signal_stack, {"log_y": flat, "log_x": flat * 0.7}, event_col=4)
    assert vac["vacuous"] is True and vac["passed"] is False
    with pytest.raises(k.StatArbInputError):
        k.causal_proof(k.signal_stack, {"log_y": np.arange(5)}, event_col=4)


# ===========================================================================
# P14: position state machine
# ===========================================================================
def _arrays(n=40, z=None, hl=8.0, vr=1.0, beta=1.0):
    zz = np.zeros(n) if z is None else np.asarray(z, dtype=float)
    n = len(zz)
    e = zz * 0.05
    s = np.full(n, 0.0025)
    return dict(z=zz, e=e, s=s, beta=np.full(n, beta), hl=np.full(n, hl), vr=np.full(n, vr), slip_y_bp=np.full(n, 2.0), slip_x_bp=np.full(n, 2.0))


def _pos(a, **p):
    return k.pair_positions(a["z"], a["e"], a["s"], a["beta"], a["hl"], a["vr"], a["slip_y_bp"], a["slip_x_bp"], params=p or None)


def test_state_machine_enters_long_spread_on_negative_z_and_exits_inside_the_band():
    z = [0] * 5 + [-2.6, -2.2, -1.0, -0.4, 0.2, 0, 0]
    pos = _pos(_arrays(z=z))
    assert list(pos[:5]) == [0] * 5 and pos[5] == 1 and pos[6] == 1 and pos[7] == 1 and pos[8] == 0 and pos[9] == 0
    short = _pos(_arrays(z=[0, 0, 2.5, 1.0, 0.3, 0.0]))
    assert short[2] == -1 and short[4] == 0


def test_state_machine_gates_and_stops():
    assert _pos(_arrays(z=[0, -2.5, -1, 0], hl=1.0))[1] == 0                       # half-life below the band
    assert _pos(_arrays(z=[0, -2.5, -1, 0], hl=45.0))[1] == 0                      # half-life above the band
    assert _pos(_arrays(z=[0, -2.5, -1, 0], hl=np.nan))[1] == 0                    # not mean reverting
    assert _pos(_arrays(z=[0, -2.5, -1, 0], vr=5.0))[1] == 0                       # cointegration breakdown ratio
    assert _pos(_arrays(z=[0, -2.5, -1, 0], beta=-0.3))[1] == 0                    # negative hedge ratio is no pair
    assert _pos(_arrays(z=[0, -4.2, -1, 0]))[1] == 0                               # beyond the stop: never enter a broken spread
    a = _arrays(z=[0, -2.5, -3.0, -4.1, -2.5, -2.5, -2.5, -2.5, -2.5, -2.5, -2.5])
    p = _pos(a)
    assert p[1] == 1 and p[3] == 0                                                 # stopped out
    assert (p[4:9] == 0).all() and p[9] == 1                                       # cool-down of five bars, then a fresh entry
    held = _pos(_arrays(z=[0, -2.5] + [-2.2] * 40))
    assert held[1] == 1 and held[30] == 1 and held[31] == 0                         # max_hold = 30 bars after the entry bar


def test_state_machine_cost_gate_non_finite_input_and_no_flip():
    a = _arrays(z=[0, -2.5, -1, 0])
    a["e"] = np.array([0.0, -0.0001, -0.00005, 0.0])                                # expected reversion far below three round trips
    assert _pos(a)[1] == 0
    z = np.array([0, -2.5, -1.0, np.nan, -2.5, 0.0])
    b = _arrays(z=z)
    b["e"] = np.nan_to_num(b["e"])
    p = _pos(b)
    assert p[1] == 1 and p[3] == 0                                                  # a non-finite z flattens
    for seed in range(20):
        rng = np.random.default_rng(seed)
        zz = rng.normal(0, 2.0, 300)
        pp = _pos(_arrays(z=zz))
        assert set(np.unique(pp)) <= {-1, 0, 1} and not np.any(np.abs(np.diff(pp.astype(int))) == 2)      # never flips in one bar


def test_extract_trades():
    assert k.extract_trades(np.array([0, 1, 1, 0, 0, -1, -1, 0], dtype=np.int8)) == [(1, 3, 1), (5, 7, -1)]
    assert k.extract_trades(np.array([0, 0, 1, 1], dtype=np.int8)) == [(2, 3, 1)]                          # open at the end: closed at the last bar
    assert k.extract_trades(np.zeros(5, dtype=np.int8)) == []


# ===========================================================================
# P14: exact Decimal cost model and P&L engine
# ===========================================================================
def test_decimal_cost_model_is_exact_and_validated():
    assert k.decimal_round_trip_cost_bp("4.5", "4.5", "2", "6", "1") == Decimal("17.0")          # 9 + 2*(0.5*2 + 0.5*6)
    assert k.decimal_round_trip_cost_bp(Decimal("1.5"), Decimal("4.5"), 0, 0, 2) == Decimal("6.0")
    assert isinstance(k.decimal_round_trip_cost_bp("4.5", "4.5", "2", "6", "1.37"), Decimal)
    for bad in (1.5, float("nan"), None, True, "abc", "-1"):
        with pytest.raises(k.StatArbInputError):
            k.decimal_round_trip_cost_bp(bad, "4.5", "2", "6", "1")
    with pytest.raises(k.StatArbInputError):
        k.decimal_round_trip_cost_bp("4.5", "4.5", "2", "6", "0")
    # a long pays a positive rate and a short receives it
    assert k.decimal_funding_carry_bp_per_day("0.0001", "0.0002", "1") == Decimal("0.5")
    assert k.decimal_funding_carry_bp_per_day("0.0002", "0.0001", "1") == Decimal("-0.5")
    assert k.decimal_funding_carry_bp_per_day("0", "0", "3") == Decimal("0")


def _flat_world(n=12, px_y=None, px_x=None, f=0.0, slip=0.0):
    py = np.full(n, 100.0) if px_y is None else np.asarray(px_y, dtype=float)
    px = np.full(n, 50.0) if px_x is None else np.asarray(px_x, dtype=float)
    return dict(beta=np.full(n, 1.0), py=py, px=px, fy=np.full(n, f), fx=np.full(n, f), slip_y_bp=np.full(n, slip), slip_x_bp=np.full(n, slip))


def _sim(world, trades, **kw):
    return k.simulate_pair_returns(trades, world["beta"], world["py"], world["px"], world["fy"], world["fx"], world["slip_y_bp"], world["slip_x_bp"], **kw)


def test_pnl_engine_hand_computed_price_move_without_costs():
    py = [100, 100, 110, 110, 110, 110]
    w_ = _flat_world(n=6, px_y=py)                                                  # Y +10 %, X flat; beta 1 -> 0.5 / 0.5 of gross
    r, st = _sim(w_, [(1, 3, 1)], fee_in_bp=0.0, fee_out_bp=0.0, slip_mult_in=0.0, slip_mult_out=0.0)
    assert r[2] == pytest.approx(0.5 * 0.10) and r.sum() == pytest.approx(0.05) and st["trades"] == 1
    r2, _ = _sim(w_, [(1, 3, -1)], fee_in_bp=0.0, fee_out_bp=0.0, slip_mult_in=0.0, slip_mult_out=0.0)
    assert r2.sum() == pytest.approx(-0.05)                                         # opposite side, opposite P&L


def test_pnl_engine_costs_only_subtract_funding_has_the_right_sign_and_stress_is_monotone():
    py = [100, 100, 105, 103, 108, 108, 108, 108]
    base = _flat_world(n=8, px_y=py, slip=2.0)
    free, _ = _sim(base, [(1, 5, 1)], fee_in_bp=0.0, fee_out_bp=0.0, slip_mult_in=0.0, slip_mult_out=0.0)
    paid, _ = _sim(base, [(1, 5, 1)])
    stress, _ = _sim(base, [(1, 5, 1)], fee_in_bp=k.STRESS_TAKER_BP, fee_out_bp=k.STRESS_TAKER_BP, slip_mult_in=2.0, slip_mult_out=2.0)
    assert free.sum() > paid.sum() > stress.sum()
    assert free.sum() - paid.sum() == pytest.approx(2 * (4.5 + 2.0) / 1e4, rel=0.05)    # fee plus slip, in and out, per $1 gross
    pos_f = _flat_world(n=8, f=0.001)                                               # both legs pay the same positive rate, long Y short X
    r, _ = _sim(pos_f, [(1, 5, 1)], fee_in_bp=0.0, fee_out_bp=0.0, slip_mult_in=0.0, slip_mult_out=0.0)
    assert r.sum() == pytest.approx(0.0, abs=1e-12)                                 # a 0.5/0.5 hedge nets the same rate to zero
    skew = _flat_world(n=8)
    skew["fy"] = np.full(8, 0.002)                                                  # only the LONG leg's rate is positive: it pays
    rs, _ = _sim(skew, [(1, 5, 1)], fee_in_bp=0.0, fee_out_bp=0.0, slip_mult_in=0.0, slip_mult_out=0.0)
    assert rs.sum() == pytest.approx(-0.5 * 0.002 * 4)
    rs2, _ = _sim(skew, [(1, 5, -1)], fee_in_bp=0.0, fee_out_bp=0.0, slip_mult_in=0.0, slip_mult_out=0.0)
    assert rs2.sum() == pytest.approx(+0.5 * 0.002 * 4)                             # the short receives it


def test_pnl_engine_delay_and_fail_closed_forced_exit():
    py = [100, 100, 110, 110, 110, 110, 110, 110]
    w_ = _flat_world(n=8, px_y=py)
    r0, _ = _sim(w_, [(1, 4, 1)], fee_in_bp=0, fee_out_bp=0, slip_mult_in=0, slip_mult_out=0)
    r1, s1 = _sim(w_, [(1, 4, 1)], fee_in_bp=0, fee_out_bp=0, slip_mult_in=0, slip_mult_out=0, delay=1)
    assert r0.sum() == pytest.approx(0.05) and r1.sum() == pytest.approx(0.0) and s1["trades"] == 1      # one bar late misses the move
    holes = list(py)
    holes[3] = float("nan")
    wh = _flat_world(n=8, px_y=holes)
    rf, sf = _sim(wh, [(1, 6, 1)])
    assert sf["forced_exits"] == 1 and np.isfinite(rf).all() and rf[3:].sum() == pytest.approx(0.0)     # flattened at the last good close
    r_late, s_late = _sim(w_, [(7, 7, 1)], delay=1)
    assert s_late["dropped_after_delay"] == 1 and r_late.sum() == 0.0


def test_property_random_side_control_is_symmetric_without_costs_or_funding():
    ly, lx = k.synthetic_cointegrated_pair(n=500, seed=21, phi=0.9, sigma=0.03)
    py, px = np.exp(ly), np.exp(lx)
    stack = k.signal_stack(ly, lx)
    trades = k.extract_trades(stack[:, 4].astype(np.int8))
    assert len(trades) >= 5
    n = len(py)
    args = (stack[:, 1], py, px, np.zeros(n), np.zeros(n), np.zeros(n), np.zeros(n))
    zero = dict(fee_in_bp=0.0, fee_out_bp=0.0, slip_mult_in=0.0, slip_mult_out=0.0)
    long_all, _ = k.simulate_pair_returns(trades, *args, sides=[1] * len(trades), **zero)
    short_all, _ = k.simulate_pair_returns(trades, *args, sides=[-1] * len(trades), **zero)
    assert np.allclose(long_all, -short_all)
    own, _ = k.simulate_pair_returns(trades, *args, **zero)
    assert own.sum() > 0 > min(long_all.sum(), short_all.sum()) or own.sum() > min(long_all.sum(), short_all.sum())   # a truly reverting spread earns on its own side


def test_the_engine_earns_before_cost_on_a_truly_reverting_spread_and_costs_only_take_away():
    ly, lx = k.synthetic_cointegrated_pair(n=900, seed=11, beta=1.3, phi=0.9, sigma=0.03)
    stack = k.signal_stack(ly, lx)
    trades = k.extract_trades(stack[:, 4].astype(np.int8))
    py, px, n = np.exp(ly), np.exp(lx), len(ly)
    z = np.zeros(n)
    sl = np.full(n, 2.0)
    free, _ = k.simulate_pair_returns(trades, stack[:, 1], py, px, z, z, sl, sl, fee_in_bp=0, fee_out_bp=0, slip_mult_in=0, slip_mult_out=0)
    cost, _ = k.simulate_pair_returns(trades, stack[:, 1], py, px, z, z, sl, sl)
    assert free.sum() > 0.1 and cost.sum() < free.sum() and (free - cost).min() >= -1e-15 and k._sharpe(free) > 1.0


def test_basket_weights_are_inverse_vol_and_sum_to_one():
    n = 50
    vols = {"a": np.full(n, 0.01), "b": np.full(n, 0.02), "c": np.full(n, np.nan)}
    rets = {nm: np.full(n, 0.001) for nm in vols}
    series, active = k._basket_series(rets, vols, n)
    assert series[10] == pytest.approx(0.001 * (1.0 / (1.0 + 0.5) + 0.5 / (1.0 + 0.5)) * 1.0) and (active == 2).all()
    # weights 2/3 and 1/3 sum to one: identical returns give that return back
    s2, a2 = k._basket_series({"a": np.full(n, 0.5)}, {"a": np.full(n, np.nan)}, n)
    assert (s2 == 0).all() and (a2 == 0).all()                                      # no usable vol -> no capital


# ===========================================================================
# P14: synthetic-lake end to end and the sealed window
# ===========================================================================
def _make_lake(root: Path, delisted=("OLD",)):
    idx = pd.date_range("2023-05-01", "2026-02-01", freq="D")
    (root / "hl" / "d1").mkdir(parents=True)
    (root / "hl" / "stats").mkdir(parents=True)
    ly, lx = k.synthetic_cointegrated_pair(n=len(idx), seed=11, beta=1.3, phi=0.9, sigma=0.03)
    ly2, lx2 = k.synthetic_cointegrated_pair(n=len(idx), seed=29, beta=0.9, phi=0.9, sigma=0.03)
    series = {"BTC": np.exp(ly), "ETH": np.exp(lx), "SOL": np.exp(ly2), "AVAX": np.exp(lx2), "OLD": np.exp(lx) * 1.1}
    sealed = np.asarray(idx > k.DEV_END)
    vol_rows, fund_rows = [], []
    for j, (coin, px) in enumerate(series.items()):
        px = px.copy()
        px[sealed] = 1.0e9                                                           # poison: anything read from the sealed window is obvious
        end = len(idx) if coin not in delisted else 400
        df = pd.DataFrame({"o": px, "h": px, "l": px, "c": px, "v": 1.0}, index=pd.DatetimeIndex(idx, name="t"))[:end]
        df.to_parquet(root / "hl" / "d1" / f"{coin}.parquet")
        for t, flag in zip(idx[:end], sealed[:end]):
            vol_rows.append({"time": t.strftime("%Y-%m-%dT00:00:00"), "coin": coin, "daily_usd_volume": 1.0e12 if flag else 1.0e7 * (5 - j)})
            fund_rows.append({"time": t.strftime("%Y-%m-%dT00:00:00"), "coin": coin, "sum_funding": 1.0e6 if flag else 0.1095})
    pd.DataFrame(vol_rows).to_parquet(root / "hl" / "stats" / "daily_usd_volume_by_coin.parquet")
    pd.DataFrame(fund_rows).to_parquet(root / "hl" / "stats" / "funding_rate.parquet")
    return root


@pytest.fixture(scope="module")
def lake(tmp_path_factory):
    return _make_lake(tmp_path_factory.mktemp("lake"))


def test_universe_comes_from_the_lake_and_excludes_delisted_names(lake):
    u = k.load_hl_universe(lake)
    assert u["source"] == "HL_D1_LAKE" and u["verified_against_lake"] is True
    assert {"BTC", "ETH", "SOL", "AVAX"} <= set(u["coins"]) and "OLD" not in u["coins"] and "OLD" in u["delisted_excluded"]
    none = k.load_hl_universe(BOGUS)
    assert none["source"] == "STATIC_REFERENCE" and none["verified_against_lake"] is False


def test_the_sealed_holdout_never_enters_memory(lake):
    panel = k.load_hl_dev_panel(lake, ["BTC", "ETH", "SOL", "AVAX"])
    assert panel["index"].min() == k.STUDY_START and panel["index"].max() == k.DEV_END
    assert float(panel["P"].max().max()) < 1.0e6                                    # no poisoned 1e9 close
    assert float(panel["F"].max().max()) < 1.0                                      # no poisoned 1e6 funding
    assert float(panel["P"].dropna(how="all").index.max().value) <= k.DEV_END.value
    assert k.SEALED_FROM == "2025-07-01" and k.DEV_END == pd.Timestamp("2025-06-30")


def test_study_on_the_synthetic_lake_trades_and_earns_before_cost(lake):
    snap = k.build_hl_kalman_statarb_snapshot(data_dir=lake, state_dir=BOGUS, now_ms=NOW)
    assert k.verify_hl_kalman_statarb_snapshot(snap)
    assert snap["universe"]["source"] == "HL_D1_LAKE"
    accepted = {p["pair"] for p in snap["pair_screen"]["accepted"]}
    assert accepted == {"BTC/ETH", "SOL/AVAX"}                                     # every other candidate has a leg that is not in this lake
    study = snap["study"]
    assert study["backtested"] is True and {p["pair"] for p in study["pairs"]} == accepted
    bk = study["basket"]
    assert bk["total_trades"] > 5 and bk["before_cost_sharpe"] is not None and bk["before_cost_sharpe"] > Decimal("0.5")
    assert bk["before_cost_sharpe"] >= bk["full_dev"]["sharpe"] >= bk["double_cost_sharpe"]
    assert snap["causal_proof"]["proof_input_origin"] == "REAL_DATA" and snap["causal_proof"]["causal_and_controls_ok"] is True
    assert snap["data_lake"]["study_window"] == {"start": "2023-06-13", "end": "2025-06-30"}
    _no_floats(k.canonical_json(snap))


def test_a_pair_with_a_leg_outside_the_lake_never_carries_a_result(lake):
    snap = k.build_hl_kalman_statarb_snapshot(data_dir=lake, now_ms=NOW)
    bad = copy.deepcopy(snap)
    bad["study"]["pairs"].append(dict(bad["study"]["pairs"][0], pair="HYPE/SOL"))
    assert not k.verify_hl_kalman_statarb_snapshot(_rehash(k, bad))


# ===========================================================================
# P14: snapshot contract, wire format, tamper rejection
# ===========================================================================
@pytest.fixture(scope="module")
def k_nodata():
    return k.build_hl_kalman_statarb_snapshot(data_dir=BOGUS, state_dir=BOGUS, now_ms=NOW)


def test_p14_snapshot_without_any_data_is_engine_and_proof_only(k_nodata):
    d = k_nodata
    assert k.verify_hl_kalman_statarb_snapshot(d) and d["schema"] == "apex.hl_tradable_kalman_statarb.v1"
    assert d["paper_shadow_only"] is True and d["live_order_capable"] is False and d["viewer_safe"] is True
    assert d["universe"]["source"] == "STATIC_REFERENCE" and d["study"]["backtested"] is False and d["summary"]["total_trades"] == 0
    assert d["verdict"]["edge_status"] == "NO_LOCAL_DATA_ENGINE_BUILT_ONLY"
    assert d["causal_proof"]["proof_input_origin"] == "SYNTHETIC_FIXTURE" and d["causal_proof"]["causal_and_controls_ok"] is True
    assert d["pair_screen"]["accepted_count"] == 11 and d["pair_screen"]["rejected_count"] == 4
    assert "sharpe" not in k.canonical_json({x: d[x] for x in ("study", "verdict")})                 # no Sharpe is ever reported from a fixture


def test_p14_zero_floats_viewer_safe_deterministic_and_round_trips(k_nodata):
    raw = k.canonical_json(k_nodata)
    _no_floats(raw)
    assert "http" not in raw and "C:\\" not in raw and "/Users/" not in raw
    again = k.build_hl_kalman_statarb_snapshot(data_dir=BOGUS, state_dir=BOGUS, now_ms=NOW)
    assert again == k_nodata and json.loads(raw)["snapshot_sha256"] == k_nodata["snapshot_sha256"]
    with pytest.raises(TypeError):
        k.canonical_json({"x": 1.5})
    with pytest.raises(ValueError):
        k.build_hl_kalman_statarb_snapshot(data_dir=BOGUS, now_ms=-1)
    with pytest.raises(ValueError):
        k.build_hl_kalman_statarb_snapshot(data_dir=BOGUS, now_ms=True)


def test_p14_tamper_rejection(k_nodata):
    assert k.verify_hl_kalman_statarb_snapshot(k_nodata)

    def mutate(fn, rehash=False):
        d = copy.deepcopy(k_nodata)
        fn(d)
        return _rehash(k, d) if rehash else d
    assert not k.verify_hl_kalman_statarb_snapshot(mutate(lambda d: d["summary"].__setitem__("pairs_accepted", 3)))
    assert not k.verify_hl_kalman_statarb_snapshot(mutate(lambda d: d.__setitem__("snapshot_sha256", "0" * 64)))
    assert not k.verify_hl_kalman_statarb_snapshot(mutate(lambda d: d.pop("snapshot_sha256")))
    assert not k.verify_hl_kalman_statarb_snapshot(mutate(lambda d: d.__setitem__("snapshot_sha256", d["snapshot_sha256"].upper())))
    for key, val in (("live_order_capable", True), ("paper_shadow_only", False), ("viewer_safe", False), ("hard_lines_1_5_clean", False), ("schema", "x"),
                     ("execution_mode", "LIVE")):
        assert not k.verify_hl_kalman_statarb_snapshot(mutate(lambda d, key=key, val=val: d.__setitem__(key, val), True))
    assert not k.verify_hl_kalman_statarb_snapshot(mutate(lambda d: d["pair_screen"].__setitem__("accepted_count", 12), True))
    assert not k.verify_hl_kalman_statarb_snapshot(mutate(lambda d: d["pair_screen"]["rejected"].pop(), True))
    assert not k.verify_hl_kalman_statarb_snapshot(mutate(lambda d: d["pair_screen"]["rejected"][0].pop("reason"), True))
    assert not k.verify_hl_kalman_statarb_snapshot(mutate(lambda d: d["causal_proof"].__setitem__("passed", False), True))
    assert not k.verify_hl_kalman_statarb_snapshot(mutate(lambda d: d["causal_proof"].__setitem__("leaky_pipeline_detected", False), True))
    assert not k.verify_hl_kalman_statarb_snapshot(mutate(lambda d: d["summary"].__setitem__("causal_proof_passed", False), True))
    assert not k.verify_hl_kalman_statarb_snapshot(mutate(lambda d: d["summary"].__setitem__("edge_status", "PASSES_DEV_BAR_FORWARD_ONLY"), True))
    assert not k.verify_hl_kalman_statarb_snapshot(mutate(lambda d: d["verdict"].__setitem__("edge_status", "PASSES_DEV_BAR_FORWARD_ONLY"), True))
    assert not k.verify_hl_kalman_statarb_snapshot(mutate(lambda d: d["universe"].__setitem__("source", "MY_OWN"), True))
    assert not k.verify_hl_kalman_statarb_snapshot(mutate(lambda d: d["honesty"].__setitem__("note", "see https://evil.example/x"), True))
    assert not k.verify_hl_kalman_statarb_snapshot(mutate(lambda d: d["honesty"].__setitem__("note", "C:\\Users\\me\\key"), True))
    assert not k.verify_hl_kalman_statarb_snapshot(mutate(lambda d: d["honesty"].__setitem__("note", "0x" + "ab" * 20), True))
    bad_float = copy.deepcopy(k_nodata)
    bad_float["honesty"]["x"] = 1.5
    assert not k.verify_hl_kalman_statarb_snapshot(bad_float)
    for junk in (None, [], "x", 3, {}, {"schema": k.SCHEMA}):
        assert k.verify_hl_kalman_statarb_snapshot(junk) is False


# ===========================================================================
# P14: real data (only when the local lake exists)
# ===========================================================================
@pytest.fixture(scope="module")
def k_real():
    if not HAVE_LAKE:
        pytest.skip("local Hyperliquid lake is not present on this machine")
    return k.build_hl_kalman_statarb_snapshot(now_ms=NOW)


@needs_lake
def test_real_lake_snapshot_verifies_and_stays_inside_the_development_window(k_real):
    d = k_real
    assert k.verify_hl_kalman_statarb_snapshot(d) and d["universe"]["source"] == "HL_D1_LAKE" and d["study"]["backtested"] is True
    assert d["data_lake"]["study_window"]["end"] == "2025-06-30" and d["data_lake"]["sealed_from"] == "2025-07-01"
    rej = {r["pair"] for r in d["pair_screen"]["rejected"]}
    assert {"ETH/1INCH", "SOL/ANKR", "LDO/BAND", "BTC/xyz:AAPL"} <= rej              # CEX-only and builder decoys are refused
    assert d["causal_proof"]["proof_input_origin"] == "REAL_DATA" and d["causal_proof"]["causal_and_controls_ok"] is True
    assert d["causal_proof"]["position_changes"] > 0
    assert k.build_hl_kalman_statarb_snapshot(now_ms=NOW) == d                    # deterministic on the same lake
    _no_floats(k.canonical_json(d))


@needs_lake
def test_real_lake_loader_never_reads_past_the_development_end():
    coins = ["BTC", "ETH", "SOL", "AVAX"]
    panel = k.load_hl_dev_panel(DATA, coins)
    assert panel["index"].max() == k.DEV_END and panel["index"].min() == k.STUDY_START
    raw_max = pd.read_parquet(DATA / "hl" / "d1" / "BTC.parquet", columns=[]).index.max()
    assert raw_max > k.DEV_END, "fixture sanity: the raw lake does run past the sealed boundary"
    assert panel["P"].notna().any().any() and (panel["SLIP"].isin([k.SLIP_TOP_BP, k.SLIP_ALT_BP])).all().all()


@needs_lake
def test_real_lake_verdict_is_machine_derived_from_the_checks(k_real):
    v = k_real["verdict"]
    checks = v["pass_bar"]["checks"]
    assert v["pass_bar"]["passed"] is all(checks.values())
    assert (v["edge_status"] == "PASSES_DEV_BAR_FORWARD_ONLY") is v["pass_bar"]["passed"]
    for p in k_real["study"]["pairs"]:
        assert p["trades"] >= p["oos_trades"] >= 0 and p["entry_funnel"]["entries"] == p["trades"]
        f = p["entry_funnel"]
        assert f["z_in_entry_band"] >= f["and_half_life_ok"] >= f["and_variance_ratio_ok"] >= f["and_beta_in_bounds"]


@needs_lake
def test_real_proof_catches_a_leaky_variant_on_real_prices():
    panel = k.load_hl_dev_panel(DATA, ["BTC", "ETH"])
    sg = k._pair_signal_arrays(panel, "BTC", "ETH")
    inputs = {"log_y": sg["ly"], "log_x": sg["lx"]}
    assert k.causal_proof(k.signal_stack, inputs, event_col=4)["passed"]
    assert k.causal_proof(k.leaky_signal_stack, inputs, event_col=4)["mismatched_cuts"] > 0


# ===========================================================================
# P11: exact normal CDF, intervals, ensemble calibration
# ===========================================================================
def test_normal_cdf_is_exact_symmetric_monotone_and_bounded():
    assert w.normal_cdf(0) == Decimal("0.5")
    assert abs(w.normal_cdf("1.96") - Decimal("0.9750021048517795")) < Decimal("1e-12")
    assert abs(w.normal_cdf("-1") - Decimal("0.15865525393145707")) < Decimal("1e-12")
    assert w.normal_cdf(9) == Decimal(1) and w.normal_cdf(-9) == Decimal(0) and w.normal_cdf("12.5") == Decimal(1)
    xs = [Decimal(i) / 4 for i in range(-36, 37)]
    vals = [w.normal_cdf(x) for x in xs]
    assert all(a <= b for a, b in zip(vals, vals[1:]))
    for x in (Decimal("0.3"), Decimal("1.7"), Decimal("4.2")):
        assert abs(w.normal_cdf(-x) - (Decimal(1) - w.normal_cdf(x))) < Decimal("1e-26")        # the test's own arithmetic runs at 28 digits
    for bad in (1.5, float("nan"), None, True, "inf", "x"):
        with pytest.raises(w.PredictionEdgeInputError):
            w.normal_cdf(bad)


def test_canonical_interval_makes_equivalent_wordings_equal():
    assert w.canonical_interval("GE", 55, 1) == (Decimal("54.5"), None)
    assert w.canonical_interval("GT", 54, 1) == (Decimal("54.5"), None)
    assert w.canonical_interval("LE", 54, 1) == (None, Decimal("54.5")) == w.canonical_interval("LT", 55, 1)
    assert w.canonical_interval("GE", 55) == (Decimal(55), None) and w.canonical_interval("GT", 55) == (Decimal(55), None)
    assert w.canonical_interval("GE", 55, 1) != w.canonical_interval("GE", 55, 2)
    with pytest.raises(w.PredictionEdgeInputError):
        w.canonical_interval("EQ", 55)
    with pytest.raises(w.PredictionEdgeInputError):
        w.canonical_interval("GE", 55, 0)


def _models(now=NOW, gfs=("58.0", "2.0"), ecm=("58.0", "2.0"), age=3_600_000):
    run = now - age
    return [{"model": "NOAA_GFS", "mean": gfs[0], "std": gfs[1], "n_members": 31, "run_ts_ms": run, "available_ts_ms": run + 1000},
            {"model": "ECMWF_ENS", "mean": ecm[0], "std": ecm[1], "n_members": 51, "run_ts_ms": run, "available_ts_ms": run + 1000}]


def test_ensemble_agreement_and_spread_inflation():
    same = w.combine_ensembles(_models(), "GE", 58, now_ms=NOW)
    assert same["agreement_spread"] == 0 and same["haircut"] == 0 and Decimal("0.4") < same["p_pool"] < Decimal("0.7")
    tail = w.combine_ensembles(_models(), "GE", 66, now_ms=NOW, cfg={"spread_inflation": "1.0"})["p_pool"]
    wider = w.combine_ensembles(_models(), "GE", 66, now_ms=NOW, cfg={"spread_inflation": "1.5"})["p_pool"]
    assert wider > tail > 0                                                         # an under-dispersed ensemble overstates how certain a tail is
    split = w.combine_ensembles(_models(gfs=("55.0", "2.0"), ecm=("61.0", "2.0")), "GE", 58, now_ms=NOW)
    assert split["agreement_spread"] > Decimal("0.3") and 0 < split["haircut"] <= Decimal("0.10")
    assert split["p_conservative_yes"] + split["p_conservative_no"] <= Decimal(1)
    assert w.combine_ensembles(_models(gfs=("40.0", "0.5"), ecm=("90.0", "0.5")), "GE", 65, now_ms=NOW)["haircut"] == Decimal("0.10000000")   # capped


def test_ensemble_whole_degree_continuity_correction_matches_the_interval():
    a = w.combine_ensembles(_models(), "GE", 58, now_ms=NOW, rounding_step=1)["p_pool"]
    b = w.combine_ensembles(_models(), "GT", 57, now_ms=NOW, rounding_step=1)["p_pool"]
    c = w.combine_ensembles(_models(), "GE", 58, now_ms=NOW)["p_pool"]
    assert a == b and a > c                                                         # ">= 58" on whole degrees means >= 57.5
    inner = w.combine_ensembles(_models(), "GE", 0, now_ms=NOW, interval=("56", "60"))["p_pool"]
    assert 0 < inner < 1
    with pytest.raises(w.PredictionEdgeInputError):
        w.combine_ensembles(_models(), "GE", 0, now_ms=NOW, interval=("60", "56"))


def test_ensemble_inputs_fail_closed():
    base = _models()
    with pytest.raises(w.PredictionEdgeInputError):
        w.combine_ensembles([], "GE", 58, now_ms=NOW)
    with pytest.raises(w.PredictionEdgeInputError):
        w.combine_ensembles(_models(age=30 * 3_600_000), "GE", 58, now_ms=NOW)                      # stale forecast
    future = copy.deepcopy(base)
    future[0]["available_ts_ms"] = NOW + 1
    with pytest.raises(w.PredictionEdgeInputError):
        w.combine_ensembles(future, "GE", 58, now_ms=NOW)                                           # a forecast not yet available
    for key, bad in (("std", "0"), ("std", "-1"), ("mean", "nan"), ("mean", 1.5), ("n_members", 1), ("model", "MY_MODEL"), ("weight", "0")):
        rows = copy.deepcopy(base)
        rows[0][key] = bad
        with pytest.raises(w.PredictionEdgeInputError):
            w.combine_ensembles(rows, "GE", 58, now_ms=NOW)
    with pytest.raises(w.PredictionEdgeInputError):
        w.combine_ensembles([base[0], base[0]], "GE", 58, now_ms=NOW)                               # duplicate model
    with pytest.raises(w.PredictionEdgeInputError):
        w.combine_ensembles(base, "GE", 58, now_ms=NOW, cfg={"spread_inflation": "0.9"})
    with pytest.raises(w.PredictionEdgeInputError):
        w.combine_ensembles(base, "GE", 58, now_ms=-1)


def test_jeffreys_smoothing_and_conservative_calibration():
    assert abs(w.jeffreys_smooth(0, 82) - Decimal("0.5") / 83) < Decimal("1e-26") and abs(w.jeffreys_smooth(1, 82) - Decimal("82.5") / 83) < Decimal("1e-26")
    assert w.jeffreys_smooth("0.5", 10) == Decimal("0.5")
    for bad in ((2, 10), (-0.1, 10), ("0.5", 0), ("0.5", True)):
        with pytest.raises((w.PredictionEdgeInputError, TypeError)):
            w.jeffreys_smooth(*bad)
    c = w.calibrate_empirical_probability("0.74", 82, "0.5")
    assert c["p_win_yes"] < c["p_calibrated"] and c["haircut"] == Decimal("0.025") and c["p_win_no"] < Decimal(1) - c["p_calibrated"]
    assert w.calibrate_empirical_probability("0.74", 82, "50")["haircut"] == Decimal("0.10000000")


# ===========================================================================
# P11: Kalshi / Polymarket fees and strictly capped Kelly
# ===========================================================================
def test_kalshi_quadratic_fee_is_exact_and_rounded_up_once_per_order():
    assert w.venue_fee_usd("kalshi", "0.5", 100) == Decimal("1.75")                                 # 0.07 * 100 * 0.25
    assert w.venue_fee_usd("kalshi", "0.5", 3) == Decimal("0.06")                                   # 0.0525 rounded UP to the cent
    assert w.venue_fee_usd("kalshi", "0.9", 10) == Decimal("0.07")                                  # 0.07 * 10 * 0.9 * 0.1 = 0.063, rounded UP to the cent
    assert w.kalshi_fee_per_share("0.5") == Decimal("0.0175") and w.kalshi_fee_per_share("0.58") == Decimal("0.0171")
    f = [w.kalshi_fee_per_share(Decimal(i) / 100) for i in range(1, 100)]
    assert max(f) == w.kalshi_fee_per_share("0.5") and f[0] < f[24] < f[49] and f[-1] < f[74] < f[49]      # peaks at 50 cents
    assert w.venue_fee_usd("polymarket", "0.4", 100) == Decimal(0)
    assert w.venue_fee_usd("polymarket", "0.4", 100, polymarket_taker_fee_bp="10", polymarket_gas_usd="0.5") == Decimal("0.54")
    assert w.venue_fee_usd("polymarket", "0.4", 0, polymarket_gas_usd="0.5") == Decimal(0)
    for bad in (("limitless", "0.5", 1), ("kalshi", "1", 1), ("kalshi", "0", 1), ("kalshi", 0.5, 1), ("kalshi", "0.5", -1)):
        with pytest.raises(w.PredictionEdgeInputError):
            w.venue_fee_usd(*bad)


def test_binary_kelly_exact_example_and_strict_cap():
    r = w.binary_kelly("0.6", "0.4", "0.01", "10000")
    cost, edge = Decimal("0.41"), Decimal("0.19")
    full = edge / (1 - cost)
    assert r["cost_per_share"] == cost and r["net_edge"] == edge and abs(r["full_kelly"] - full) < Decimal("1e-9")
    assert r["applied_fraction"] == Decimal("0.25") and r["kelly_fraction_clamped"] is False
    shares = (Decimal("0.25") * full * 10000 / cost).to_integral_value(rounding="ROUND_FLOOR")
    assert r["shares"] == shares and r["stake_usd"] == (shares * cost).quantize(Decimal("0.0001"))
    over = w.binary_kelly("0.6", "0.4", "0.01", "10000", kelly_fraction="1")
    assert over["kelly_fraction_clamped"] is True and over["applied_fraction"] == Decimal("0.25") and over["shares"] == r["shares"]
    for bad in ("0", "-0.1"):
        with pytest.raises(w.PredictionEdgeInputError):
            w.binary_kelly("0.6", "0.4", "0.01", "10000", kelly_fraction=bad)


@pytest.mark.parametrize("seed", range(8))
def test_property_kelly_never_overbets(seed):
    rng = np.random.default_rng(seed)
    for _ in range(60):
        p = Decimal(str(round(float(rng.uniform(0.01, 0.99)), 3)))
        ask = Decimal(str(round(float(rng.uniform(0.02, 0.97)), 3)))
        fee = Decimal(str(round(float(rng.uniform(0, 0.03)), 3)))
        bank = Decimal(str(int(rng.integers(500, 100_000))))
        frac = Decimal(str(round(float(rng.uniform(0.01, 3.0)), 2)))
        cap = Decimal(str(int(rng.integers(50, 5000))))
        depth = Decimal(str(int(rng.integers(20, 20000))))
        r = w.binary_kelly(p, ask, fee, bank, kelly_fraction=frac, per_trade_cap_usd=cap, depth_usd=depth, min_net_edge="0.01")
        assert r["applied_fraction"] <= Decimal("0.25")
        assert r["shares"] == r["shares"].to_integral_value() and r["stake_usd"] >= 0
        if r["shares"] >= 1:
            assert p - (ask + fee) >= Decimal("0.01")
            assert r["stake_usd"] <= Decimal("0.25") * r["full_kelly"] * bank + Decimal("0.0001")        # never above a quarter of full Kelly
            assert r["stake_usd"] <= cap and r["stake_usd"] <= depth * Decimal("0.5")
        else:
            assert r["stake_usd"] == 0 and r["reason"]


def test_binary_kelly_refusals():
    assert w.binary_kelly("0.5", "0.5", "0.01", "10000")["reason"] == "EDGE_BELOW_MIN" and w.binary_kelly("0.3", "0.5", "0", "10000")["shares"] == 0
    assert w.binary_kelly("0.99", "0.995", "0.01", "10000")["reason"] == "COST_EXCEEDS_PAYOUT"
    assert w.binary_kelly("0.9", "0.1", "0", "10000", depth_usd="0.04")["reason"] == "STAKE_BELOW_ONE_CONTRACT"
    for bad in (("1.1", "0.4", "0", "100"), ("0.5", "0", "0", "100"), ("0.5", "1", "0", "100"), ("0.5", "0.4", "-1", "100"), ("0.5", "0.4", "0", "0"),
                (0.5, "0.4", "0", "100"), ("nan", "0.4", "0", "100")):
        with pytest.raises(w.PredictionEdgeInputError):
            w.binary_kelly(*bad)


# ===========================================================================
# P11: calibration mechanics (fixture only: no resolved history exists locally)
# ===========================================================================
def test_variance_inflation_fitter_recovers_a_known_spread_and_keeps_the_default_when_data_is_thin():
    fit = w.fit_spread_inflation(w.calibration_fixture(n=400, true_inflation=1.5))
    assert fit["status"] == "FITTED_ON_RESOLVED_EVENTS" and fit["spread_inflation"] in (Decimal("1.3"), Decimal("1.5"), Decimal("1.75"))
    assert w.fit_spread_inflation(w.calibration_fixture(n=400, true_inflation=1.0, seed=2))["spread_inflation"] <= Decimal("1.2")
    thin = w.fit_spread_inflation(w.calibration_fixture(n=10))
    assert thin["status"] == "TOO_FEW_RESOLVED_EVENTS_DEFAULT_KEPT" and thin["spread_inflation"] == w.CALIBRATION_DEFAULTS["spread_inflation"]


def test_brier_report():
    perfect = w.brier_report([{"p": "1", "outcome": 1}, {"p": "0", "outcome": 0}, {"p": "1", "outcome": 1}, {"p": "0", "outcome": 0}])
    assert perfect["brier"] == 0 and perfect["brier_skill_vs_climatology"] == Decimal(1)
    coin = w.brier_report([{"p": "0.5", "outcome": 1}, {"p": "0.5", "outcome": 0}] * 10)
    assert coin["brier"] == Decimal("0.25000000") and coin["brier_skill_vs_climatology"] == Decimal(0)
    withm = w.brier_report([{"p": "0.8", "outcome": 1, "p_market": "0.6"}, {"p": "0.2", "outcome": 0, "p_market": "0.4"}])
    assert withm["brier_skill_vs_market"] > 0 and sum(b["n"] for b in withm["reliability"]) == 2
    with pytest.raises(w.PredictionEdgeInputError):
        w.brier_report([])


# ===========================================================================
# P11: live weather state scoring (only when fresh, verified AND live_public)
# ===========================================================================
def _bucket(i, lo, hi, p, yes, no, liq="2000", q=True):
    return {"bucket_id": str(i), "lower_bound": lo, "upper_bound": hi, "p_ens": p, "yes_ask": yes, "no_ask": no, "yes_fee": "0.01", "no_fee": "0.01",
            "best_liquidity_usd": liq, "qualifies": q, "skip_reason": None, "uncapped_kelly_usd": "100"}


def _weather_doc(decision_ms=NOW - 600_000, origin=None, venue="polymarket", buckets=None, models=None):
    buckets = buckets or [_bucket(1, None, "56.5", "0.05", "0.04", "0.97"), _bucket(2, "56.5", "58.5", "0.62", "0.45", "0.60"),
                          _bucket(3, "58.5", "60.5", "0.30", "0.33", "0.70"), _bucket(4, "60.5", None, "0.03", "0.05", "0.96")]
    models = models or [{"model_name": "ECMWF_ENS", "model_mean": "58.0"}, {"model_name": "NOAA_GFS", "model_mean": "58.2"}]
    m = {"market_id": "fixture_m1", "venue": venue, "station_id": "KFIX", "metric": "TMAX_F", "target_date_utc": "2026-11-30", "decision_ts_ms": str(decision_ms),
         "total_market_stake_usd": "300", "bucket_evaluations": buckets,
         "ensemble": {"total_members": 82, "models": models, "bucket_probabilities": {b["bucket_id"]: b["p_ens"] for b in buckets}}}
    m["snapshot_sha256"] = wm._sha256_canonical(m)
    doc = {"schema": "apex.weather_markets.i2.v1", "decision_ts_ms": str(decision_ms), "markets": [m], "market_count": "1"}
    if origin:
        doc["data_origin"] = origin
    doc["snapshot_sha256"] = wm._sha256_canonical(doc)
    return doc


def test_weather_state_is_scored_as_live_only_when_fresh_verified_and_live_public():
    live = w.score_weather_state(_weather_doc(origin="live_public"), NOW)
    assert live["status"] == "SCORED_LIVE_PUBLIC" and live["scored_as_live_edge"] is True and live["hash_verified"] and live["fresh"]
    assert live["provenance"]["status"] == "LIVE_PUBLIC_VERIFIED"
    side = w.score_weather_state(_weather_doc(), NOW, sidecar_origin="live_public")
    assert side["scored_as_live_edge"] is True                                                       # an independent sidecar can carry the origin
    off = w.score_weather_state(_weather_doc(), NOW, sidecar_origin="offline_sample")
    assert off["status"] == "SCORED_BUT_NOT_LIVE_PUBLIC_ORIGIN_UNVERIFIED" and off["scored_as_live_edge"] is False
    none = w.score_weather_state(_weather_doc(), NOW)
    assert none["scored_as_live_edge"] is False and none["provenance"]["status"] == "ORIGIN_UNKNOWN_FAIL_CLOSED"
    clash = w.score_weather_state(_weather_doc(origin="live_public"), NOW, sidecar_origin="offline_sample")
    assert clash["provenance"]["status"] == "PROVENANCE_CONFLICT_FAIL_CLOSED" and clash["scored_as_live_edge"] is False


def test_weather_state_fails_closed_on_stale_future_tampered_and_unknown_schema():
    stale = w.score_weather_state(_weather_doc(decision_ms=NOW - 7 * 3_600_000, origin="live_public"), NOW)
    assert stale["status"] == "STALE_OR_FUTURE_NOT_SCORED" and stale["markets"] == []
    future = w.score_weather_state(_weather_doc(decision_ms=NOW + 10 * 60_000, origin="live_public"), NOW)
    assert future["status"] == "STALE_OR_FUTURE_NOT_SCORED"
    tam = _weather_doc(origin="live_public")
    tam["markets"][0]["bucket_evaluations"][1]["p_ens"] = "0.99"
    assert w.score_weather_state(tam, NOW)["status"] == "HASH_NOT_VERIFIED_FAIL_CLOSED"
    assert w.score_weather_state({"schema": "other"}, NOW)["status"] == "UNSUPPORTED_SCHEMA"
    assert w.score_weather_state(_weather_doc(origin="live_public"), NOW - 3_600_000 * 20)["status"] == "STALE_OR_FUTURE_NOT_SCORED"


def test_weather_scoring_enforces_vetoes_caps_and_the_kelly_ceiling():
    out = w.score_weather_state(_weather_doc(origin="live_public"), NOW)
    m = out["markets"][0]
    assert m["recalibrated_stake_usd"] <= Decimal("500") and out["totals"]["max_day_deployed_usd"] <= Decimal("1500")
    thin = w.score_weather_state(_weather_doc(origin="live_public", buckets=[_bucket(1, None, "56.5", "0.62", "0.30", "0.75", liq="20")]), NOW)
    assert thin["markets"][0]["vetoed_low_liquidity"] == 1 and thin["markets"][0]["recalibrated_stake_usd"] == 0
    gap_bucket = _bucket(1, "56.5", "58.5", "0.80", "0.03", "0.98")
    gap = w.score_weather_state(_weather_doc(origin="live_public", buckets=[gap_bucket]), NOW)
    assert gap["markets"][0]["vetoed_extreme_model_market_gap"] == 1 and gap["markets"][0]["recalibrated_stake_usd"] == 0
    bigger = w.score_weather_state(_weather_doc(origin="live_public"), NOW, cfg={"kelly_fraction": "5", "per_market_cap_frac": "1", "per_day_cap_frac": "1"})
    # even when asked for 5x Kelly with no caps, the stake is bounded by a quarter of full Kelly at the blended probability
    assert bigger["markets"][0]["recalibrated_stake_usd"] <= Decimal("10000") * Decimal("0.25") * Decimal("0.6")
    kalshi = w.score_weather_state(_weather_doc(origin="live_public", venue="kalshi"), NOW)
    assert kalshi["markets"][0]["venue"] == "kalshi"


def test_the_daily_cap_is_shared_by_every_market_decided_that_day_and_never_looser_than_the_recorder():
    doc = _weather_doc(origin="live_public")
    m2 = copy.deepcopy(doc["markets"][0])
    m2.update(market_id="fixture_m2", target_date_utc="2026-12-01")
    m2["snapshot_sha256"] = wm._sha256_canonical(m2)
    doc["markets"].append(m2)
    doc["snapshot_sha256"] = wm._sha256_canonical(doc)
    one = w.score_weather_state(_weather_doc(origin="live_public"), NOW, cfg={"per_market_cap_frac": "0.5", "per_day_cap_frac": "0.5"})["totals"]["recalibrated_stake_usd"]
    capped = w.score_weather_state(doc, NOW, cfg={"per_market_cap_frac": "0.5", "per_day_cap_frac": "0.04"})
    assert capped["totals"]["max_day_deployed_usd"] <= Decimal("400") < 2 * one
    assert capped["totals"]["recalibrated_stake_usd"] == capped["totals"]["max_day_deployed_usd"]
    assert w.CALIBRATION_DEFAULTS["min_net_edge"] >= Decimal("0.04") and w.CALIBRATION_DEFAULTS["per_bucket_cap_usd"] <= Decimal("250")
    assert w.MAX_FORECAST_AGE_MS <= 12 * 3_600_000                                   # the recorder's own limits are floors, not suggestions


def test_episode_records_and_the_idempotent_opt_in_log(tmp_path):
    scored = w.score_weather_state(_weather_doc(origin="live_public"), NOW)
    recs = w.build_episode_records(scored)
    assert [r["episode_key"] for r in recs] == ["2026-11-30|KFIX|polymarket|TMAX_F"] and recs[0]["outcome"] is None and recs[0]["scored_as_live_edge"] is True
    log = tmp_path / "episodes.jsonl"
    assert w.append_episode_log(log, recs, now_ms=NOW) == {"appended": 1, "skipped_duplicates": 0}
    assert w.append_episode_log(log, recs, now_ms=NOW + 1000) == {"appended": 0, "skipped_duplicates": 1}          # same UTC day: idempotent
    assert w.append_episode_log(log, recs, now_ms=NOW + 86_400_000) == {"appended": 1, "skipped_duplicates": 0}    # next day: a new line
    lines = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 2 and lines[0]["episode_key"] == recs[0]["episode_key"] and lines[0]["logged_day_utc"] != lines[1]["logged_day_utc"]
    _no_floats(log.read_text(encoding="utf-8").splitlines()[0])
    with pytest.raises(w.PredictionEdgeInputError):
        w.append_episode_log(tmp_path / "mainnet" / "x.jsonl", recs, now_ms=NOW)
    (tmp_path / "testnet").mkdir()
    with pytest.raises(w.PredictionEdgeInputError):
        w.append_episode_log(tmp_path / "testnet" / "x.jsonl", recs, now_ms=NOW)
    with pytest.raises(w.PredictionEdgeInputError):
        w.append_episode_log(tmp_path / "no_such_dir" / "x.jsonl", recs, now_ms=NOW)                             # never creates directories


# ===========================================================================
# P11: cross-venue resolution guard and net edge
# ===========================================================================
RULES = {"source_authority": "Fixture Authority", "station_id": "KFIX", "metric": "TMAX", "unit": "F", "timezone": "America/New_York",
         "day_definition": "LOCAL_CALENDAR_DAY", "comparator": "GE", "threshold": "55", "rounding_step": "1"}
RES = NOW + 7 * 86_400_000


def _q(venue, yes, no, rules=None, depth="100", **kw):
    d = {"venue": venue, "market_id": f"{venue}-m", "yes_ask": yes, "no_ask": no, "depth_usd": depth, "ts_ms": NOW - 1000, "resolution_ts_ms": RES,
         "rules": dict(RULES if rules is None else rules)}
    d.update(kw)
    return d


def test_resolution_guard_flags_every_kind_of_divergence_and_never_assumes_a_missing_rule():
    ok = w.compare_resolution_rules(RULES, {**RULES, "comparator": "GT", "threshold": "54", "source_authority": "  fixture   authority "}, RES, RES)
    assert ok["flags"] == [] and ok["blocking"] is False and ok["classification"] == "RULES_ATTESTED_MATCH"
    for field in w.RULE_FIELDS:
        g = w.compare_resolution_rules(RULES, {**RULES, field: "something else"}, RES, RES)
        assert f"{field.upper()}_MISMATCH" in g["flags"] and g["classification"] == "HOLD_RESOLUTION_RISK", field
        gone = {x: y for x, y in RULES.items() if x != field}
        g2 = w.compare_resolution_rules(RULES, gone, RES, RES)
        assert f"RULES_NOT_ATTESTED:{field}" in g2["flags"] and g2["blocking"] is True, field
    assert "EVENT_INTERVAL_MISMATCH" in w.compare_resolution_rules(RULES, {**RULES, "threshold": "56"}, RES, RES)["flags"]
    assert "EVENT_INTERVAL_MISMATCH" in w.compare_resolution_rules(RULES, {**RULES, "comparator": "GT"}, RES, RES)["flags"]     # >55 is not >=55 on whole degrees
    assert "RULES_NOT_ATTESTED:event_interval" in w.compare_resolution_rules({k_: v for k_, v in RULES.items() if k_ != "threshold"}, RULES, RES, RES)["flags"]
    assert "RESOLUTION_TIME_GAP" in w.compare_resolution_rules(RULES, RULES, RES, RES + 7 * 3_600_000)["flags"]
    empty = w.compare_resolution_rules({}, {}, RES, RES)
    assert empty["blocking"] is True and len(empty["flags"]) >= len(w.RULE_FIELDS)


def test_cross_venue_exact_arithmetic_and_class_when_rules_match():
    a = _q("polymarket", "0.40", "0.62")
    b = _q("kalshi", "0.45", "0.52", rules={**RULES, "comparator": "GT", "threshold": "54"})
    r = w.score_cross_venue_pair(a, b, now_ms=NOW, opportunity_cost_apr_pct="6.3312", cfg={"max_basket_usd": "50"})
    best = r["best"]
    # YES@polymarket (0.40) + NO@kalshi (0.52) = 0.92; 53 contracts; Kalshi fee ceil(0.07*53*0.52*0.48) = 0.93; Polymarket fee 0
    assert best["orientation"] == "YES@polymarket+NO@kalshi" and best["contracts"] == Decimal(53) and best["fees_usd"] == Decimal("0.9300")
    assert best["outlay_usd"] == Decimal("49.6900") and best["profit_if_rules_match_usd"] == Decimal("3.3100") and best["worst_case_loss_usd"] == best["outlay_usd"]
    assert best["net_edge_bp"] == (Decimal("3.31") / Decimal("49.69") * 10000).quantize(Decimal("0.0001"))
    assert r["classification"] == "ARB_CANDIDATE_RULES_ATTESTED_MATCH" and r["riskless_claimed"] is False and r["days_to_resolution"] == Decimal("7.0000")
    ann = Decimal("3.31") / Decimal("49.69") * 100 * 365 / 7
    assert abs(best["annualized_pct"] - ann) < Decimal("0.0002") and abs(best["excess_over_opportunity_cost_apr_pct"] - (ann - Decimal("6.3312"))) < Decimal("0.0002")
    assert r["opportunity_cost_assumed"] is False


def test_divergent_or_unattested_rules_are_always_a_hold_never_a_riskless_arb():
    a = _q("polymarket", "0.30", "0.75")
    b = _q("kalshi", "0.35", "0.40")                                                  # a huge apparent edge
    clean = w.score_cross_venue_pair(a, b, now_ms=NOW, opportunity_cost_apr_pct="5", cfg={"max_basket_usd": "50"})
    assert clean["classification"] == "ARB_CANDIDATE_RULES_ATTESTED_MATCH"
    for mut in ({"timezone": "UTC"}, {"source_authority": "another"}, {"day_definition": "UTC_DAY"}, {"station_id": "KOTH"}, {"threshold": "56"}):
        r = w.score_cross_venue_pair(a, _q("kalshi", "0.35", "0.40", rules={**RULES, **mut}), now_ms=NOW, opportunity_cost_apr_pct="5", cfg={"max_basket_usd": "50"})
        assert r["classification"] == "HOLD_RESOLUTION_RISK" and r["riskless_claimed"] is False and r["guard"]["blocking"] is True
        assert r["best"]["worst_case_loss_usd"] == r["best"]["outlay_usd"] > 0           # the loss if the rules diverge is always printed
    bare = w.score_cross_venue_pair(_q("polymarket", "0.30", "0.75", rules={}), _q("kalshi", "0.35", "0.40", rules={}), now_ms=NOW, opportunity_cost_apr_pct="5")
    assert bare["classification"] == "HOLD_RESOLUTION_RISK"


def test_capital_lock_and_buffer_can_erase_an_edge_and_fallback_cost_is_flagged():
    a = _q("polymarket", "0.48", "0.53", resolution_ts_ms=NOW + 400 * 86_400_000)
    b = _q("kalshi", "0.50", "0.49", resolution_ts_ms=NOW + 400 * 86_400_000)
    r = w.score_cross_venue_pair(a, b, now_ms=NOW, opportunity_cost_apr_pct="6")
    assert r["classification"] == "NO_EDGE_AFTER_FEES_BUFFER_AND_CAPITAL_LOCK"
    f = w.score_cross_venue_pair(_q("polymarket", "0.30", "0.75"), _q("kalshi", "0.35", "0.40"), now_ms=NOW)
    assert f["opportunity_cost_assumed"] is True and f["opportunity_cost_apr_pct"] == w.ASSUMED_OPPORTUNITY_COST_APR_PCT


def test_cross_venue_inputs_fail_closed():
    a, b = _q("polymarket", "0.40", "0.62"), _q("kalshi", "0.45", "0.52")
    assert w.score_cross_venue_pair(a, b, now_ms=NOW)["market_a"] == "polymarket-m"
    for bad_b in (_q("polymarket", "0.45", "0.52"), _q("kalshi", "0.45", "0.52", ts_ms=NOW - 31_000), _q("kalshi", "0.45", "0.52", ts_ms=NOW + 1),
                  _q("kalshi", "0.45", "0.52", resolution_ts_ms=NOW), _q("kalshi", "1", "0.52"), _q("kalshi", "0", "0.52"), _q("kalshi", "nan", "0.52"),
                  _q("kalshi", 0.45, "0.52"), _q("kalshi", "0.45", "0.52", depth="0"), _q("limitless", "0.45", "0.52"), _q("kalshi", "0.45", "0.52", market_id="")):
        with pytest.raises(w.PredictionEdgeInputError):
            w.score_cross_venue_pair(a, bad_b, now_ms=NOW)
    with pytest.raises(w.PredictionEdgeInputError):
        w.score_cross_venue_pair(a, "not a quote", now_ms=NOW)


def test_opportunity_cost_uses_only_unlevered_lending_rates():
    def doc(**over):
        d = {"schema": "apex.usd_rate_map.v1", "as_of_ms": NOW - 5000, "rate_quotes": [
            {"quote_id": "perp", "category": "PERP_CARRY", "effective_lend_carry_apr_pct": "40"},
            {"quote_id": "aave", "category": "DEFI_LENDING", "effective_lend_carry_apr_pct": "3.0383"},
            {"quote_id": "tbill", "category": "TRADFI_BENCHMARK", "effective_lend_carry_apr_pct": "6.059"},
            {"quote_id": "none", "category": "DEFI_LENDING", "effective_lend_carry_apr_pct": None}]}
        d.update(over)
        return d
    ok = w.opportunity_cost_from_rate_map(doc(), NOW)
    assert ok["available"] and ok["apr_pct"] == Decimal("6.059") and ok["source_quote_id"] == "tbill"                  # never the 40 % perp carry
    assert not w.opportunity_cost_from_rate_map(doc(as_of_ms=NOW - 2 * 3_600_000), NOW)["available"]
    assert not w.opportunity_cost_from_rate_map(doc(as_of_ms=NOW + 10 * 60_000), NOW)["available"]
    assert not w.opportunity_cost_from_rate_map(doc(schema="x"), NOW)["available"]
    assert not w.opportunity_cost_from_rate_map(doc(as_of_ms="soon"), NOW)["available"]
    assert not w.opportunity_cost_from_rate_map(None, NOW)["available"]
    assert not w.opportunity_cost_from_rate_map(doc(rate_quotes=[{"category": "DEFI_LENDING", "effective_lend_carry_apr_pct": "nan"}]), NOW)["available"]


def test_weather_pairing_counts_identical_events_not_offset_bands():
    def mk(venue, edges):
        bs = []
        for i, (lo, hi) in enumerate(edges):
            bs.append(_bucket(i, lo, hi, "0.1", "0.1", "0.9"))
        return {"market_id": f"{venue}-1", "venue": venue, "station_id": "KFIX", "metric": "TMAX_F", "target_date_utc": "2026-11-30", "bucket_evaluations": bs}
    poly = mk("polymarket", [(None, "55.5"), ("55.5", "57.5"), ("57.5", None)])
    same = mk("kalshi", [(None, "55.5"), ("55.5", "57.5"), ("57.5", None)])
    offset = mk("kalshi", [(None, "56.5"), ("56.5", "58.5"), ("58.5", None)])
    r1 = w.pair_weather_venues({"markets": [poly, same]})
    assert r1["venue_pair_groups"] == 1 and r1["exact_identical_buckets"] == 3 and r1["rules_attested"] is False
    r2 = w.pair_weather_venues({"markets": [poly, offset]})
    assert r2["exact_identical_buckets"] == 0 and r2["partial_overlap_bucket_pairs"] > 0                 # a one-degree offset is a different event
    assert w.pair_weather_venues({"markets": [poly]})["venue_pair_groups"] == 0


# ===========================================================================
# P11: H16 fast public-source latency scorer
# ===========================================================================
def test_only_official_public_verifiable_causal_sources_pass_the_guard():
    fix = w.h16_fixture()
    good = fix["observations"][0]
    assert w.official_source_guard(good) == {"ok": True, "code": "OK"}
    expect = ["NON_PUBLIC_SOURCE_REJECTED", "UNVERIFIABLE_SOURCE_REJECTED", "UNKNOWN_FEED_CATEGORY_REJECTED", "RECEIPT_BEFORE_PUBLICATION_ACAUSAL"]
    assert [w.official_source_guard(b)["code"] for b in fix["bad_observations"]] == expect
    for mut in ({"value": "nan"}, {"value": 60.5}, {"published_ts_ms": -1}, {"received_ts_ms": "now"}, {"is_publicly_verifiable": "yes"}, {"source_visibility": "public_official"}):
        assert w.official_source_guard({**good, **mut})["ok"] is False, mut
    for junk in (None, [], "x", 5):
        assert w.official_source_guard(junk) == {"ok": False, "code": "MALFORMED"}


def test_timeline_orders_quotes_before_observations_and_counts_rejections():
    fix = w.h16_fixture()
    tl = w.build_latency_timeline(fix["observations"] + fix["bad_observations"], fix["quotes"] + [{"ts_ms": "x", "yes_ask": "0.5", "no_ask": "0.5"}])
    assert tl["rejected_observations"] == {"NON_PUBLIC_SOURCE_REJECTED": 1, "UNKNOWN_FEED_CATEGORY_REJECTED": 1, "RECEIPT_BEFORE_PUBLICATION_ACAUSAL": 1,
                                           "UNVERIFIABLE_SOURCE_REJECTED": 1} and tl["rejected_quotes"] == 1
    assert np.all(np.diff(tl["t_ms"]) >= 0)
    obs_rows = np.flatnonzero(np.isfinite(tl["obs_value"]))
    assert len(obs_rows) == 5
    for r in obs_rows:                                                              # the same-millisecond quote sits BEFORE the observation
        if r > 0 and tl["t_ms"][r - 1] == tl["t_ms"][r]:
            assert np.isfinite(tl["ask_yes"][r - 1])


def test_latency_scorer_acts_only_after_the_official_record_decides_and_only_while_the_ask_lags():
    fix = w.h16_fixture()
    tl, out = w._h16_run(fix)
    t0 = fix["base_ms"] + 10_800_000
    decided = np.flatnonzero(np.isfinite(out[:, 0]))
    assert tl["t_ms"][decided[0]] == t0 and (tl["t_ms"][np.flatnonzero(out[:, 4] == 1.0)] >= t0).all()
    assert (out[tl["t_ms"] < t0, 4] == 0).all()                                      # nothing before the 60.9 print
    dec = np.flatnonzero(out[:, 4] == 1.0)
    assert len(dec) == 3 and (out[dec, 1] == 1.0).all() and out[dec[0], 2] == pytest.approx(0.35) and out[dec[0], 0] == pytest.approx(0.99)
    assert np.all(np.diff(out[dec, 3]) > 0) and out[dec[-1], 3] <= w.H16_DEFAULTS["max_window_ms"]       # lag grows, inside the window
    after = np.flatnonzero((tl["t_ms"] >= t0 + 600_000) & np.isfinite(out[:, 0]))
    assert (out[after, 4] == 0).all()                                               # once the ask reprices there is no edge left
    s = w.h16_episode_summary(fix)
    assert s["first_actionable_net_edge"] == Decimal("0.350000") and s["first_actionable_side"] == "BUY_YES" and s["pnl_claimed"] is False
    assert s["first_actionable_lag_ms"] == 0 and s["origin"] == "SYNTHETIC_FIXTURE" and s["official_decision_ms_after_start"] == 10_800_000


def test_latency_scorer_stale_quote_window_no_decision_and_release_semantics():
    fix = w.h16_fixture()
    tl = w.build_latency_timeline(fix["observations"], fix["quotes"])
    kw = dict(kind=fix["kind"], threshold=fix["threshold"], window_end_ms=fix["window_end_ms"])
    lag = dict(kind="RUNNING_MAX_GE", threshold=60.0)
    t2 = np.array([0, 60_000], dtype=np.int64)
    ov, ay, an = np.array([np.nan, 61.0]), np.array([0.5, np.nan]), np.array([0.5, np.nan])
    assert w.latency_edge_series(t2, ov, ay, an, max_quote_age_ms=10_000, **lag)[1, 4] == 0.0            # the last book is a minute old: no decision
    assert w.latency_edge_series(t2, ov, ay, an, max_quote_age_ms=120_000, **lag)[1, 4] == 1.0            # the same book inside the age limit: decide
    t3 = np.array([0, 60_000, 70_000], dtype=np.int64)
    ov3, ay3, an3 = np.array([np.nan, 61.0, np.nan]), np.array([0.5, np.nan, 0.5]), np.array([0.5, np.nan, 0.5])
    win = w.latency_edge_series(t3, ov3, ay3, an3, max_quote_age_ms=120_000, max_window_ms=5_000, **lag)
    assert win[1, 4] == 1.0 and win[2, 4] == 0.0 and win[2, 3] == 10_000.0                                  # ten seconds after the print, the window has closed
    never = w.latency_edge_series(tl["t_ms"], tl["obs_value"], tl["ask_yes"], tl["ask_no"], kind="RUNNING_MAX_GE", threshold=1000.0, window_end_ms=None)
    assert np.isnan(never[:, 0]).all() and (never[:, 4] == 0).all()
    closed = w.latency_edge_series(tl["t_ms"], tl["obs_value"], tl["ask_yes"], tl["ask_no"], kind="RUNNING_MAX_GE", threshold=1000.0, window_end_ms=fix["window_end_ms"])
    assert np.isfinite(closed[-1, 0]) and closed[-1, 0] == pytest.approx(0.01)         # the window closed below the threshold: NO is the public outcome
    t = np.array([0, 1000, 2000, 3000], dtype=np.int64)
    rel = w.latency_edge_series(t, np.array([np.nan, 3.1, np.nan, np.nan]), np.array([0.5, np.nan, 0.5, 0.5]), np.array([0.5, np.nan, 0.5, 0.5]),
                                kind="LATEST_GE", threshold=3.5, fee_per_share=0.02, min_net_edge=0.03)
    assert rel[1, 0] == pytest.approx(0.01) and rel[2, 1] == -1.0 and rel[2, 4] == 1.0 and rel[2, 2] == pytest.approx(0.99 - 0.52)   # released below strike: buy NO
    for bad in (dict(kind="LATEST_LE"), ):
        with pytest.raises(w.PredictionEdgeInputError):
            w.latency_edge_series(t, np.zeros(4), np.zeros(4), np.zeros(4), **bad)
    with pytest.raises(w.PredictionEdgeInputError):
        w.latency_edge_series(t[::-1].copy(), np.zeros(4), np.zeros(4), np.zeros(4))
    with pytest.raises(w.PredictionEdgeInputError):
        w.latency_edge_series(t, np.zeros(3), np.zeros(4), np.zeros(4))


@pytest.mark.parametrize("seed", [2, 4, 6, 9])
def test_property_the_latency_scorer_ignores_the_future(seed):
    fix = w.h16_fixture()
    tl = w.build_latency_timeline(fix["observations"], fix["quotes"])
    kw = dict(kind=fix["kind"], threshold=fix["threshold"], window_end_ms=fix["window_end_ms"])
    t = tl["t_ms"]

    def fn(obs_value, ask_yes, ask_no):
        return w.latency_edge_series(t, obs_value, ask_yes, ask_no, **kw)
    inputs = {"obs_value": tl["obs_value"], "ask_yes": tl["ask_yes"], "ask_no": tl["ask_no"]}
    pf = w.causal_proof(fn, inputs, event_col=4, seed=seed)
    assert pf["passed"] and pf["negative_control_detected"] and pf["mismatched_cuts"] == 0 and pf["decision_changes"] >= 2
    cut = 100
    base = fn(**inputs)[:cut]
    alt = {k_: v.copy() for k_, v in inputs.items()}
    rng = np.random.default_rng(seed)
    for k_ in alt:
        fin = np.flatnonzero(np.isfinite(alt[k_][cut:])) + cut
        alt[k_][fin] = rng.permutation(alt[k_][fin])
    assert w._digest_array(base) == w._digest_array(fn(**alt)[:cut])


def test_the_h16_proof_catches_the_leaky_scorer_and_a_scorer_that_never_decides_is_vacuous():
    fix = w.h16_fixture()
    tl = w.build_latency_timeline(fix["observations"], fix["quotes"])
    kw = dict(kind=fix["kind"], threshold=fix["threshold"], window_end_ms=fix["window_end_ms"])
    t = tl["t_ms"]
    inputs = {"obs_value": tl["obs_value"], "ask_yes": tl["ask_yes"], "ask_no": tl["ask_no"]}
    leaky = w.causal_proof(lambda obs_value, ask_yes, ask_no: w.leaky_latency_edge_series(t, obs_value, ask_yes, ask_no, **kw), inputs, event_col=4)
    assert leaky["mismatched_cuts"] > 0 and leaky["passed"] is False
    vac = w.causal_proof(lambda obs_value, ask_yes, ask_no: w.latency_edge_series(t, obs_value, ask_yes, ask_no, kind="RUNNING_MAX_GE", threshold=1e6), inputs,
                         event_col=4)
    assert vac["vacuous"] is True and vac["passed"] is False
    with pytest.raises(w.PredictionEdgeInputError):
        w.causal_proof(lambda x: x, {"t": np.arange(5)})
    full = w._h16_proof()
    assert full["causal_and_controls_ok"] is True and full["leaky_scorer_detected"] is True and full["proof_input_origin"] == "SYNTHETIC_FIXTURE"


# ===========================================================================
# P11: snapshot contract, wire format, tamper rejection
# ===========================================================================
@pytest.fixture(scope="module")
def w_nodata():
    return w.build_prediction_weather_edge_snapshot(state_dir=BOGUS, now_ms=NOW)


def test_p11_snapshot_without_state_is_engine_and_proof_only(w_nodata):
    d = w_nodata
    assert w.verify_prediction_weather_edge_snapshot(d) and d["schema"] == "apex.prediction_weather_live_edge.v1"
    assert d["paper_shadow_only"] is True and d["live_order_capable"] is False and d["viewer_safe"] is True
    assert d["weather_live"]["status"] == "NO_WEATHER_STATE_FILE" and d["weather_live"]["scored_as_live_edge"] is False
    assert d["summary"]["riskless_pairs_claimed"] == 0 and d["summary"]["real_data_edge_claimed"] is False
    assert d["h16"]["causal_proof"]["causal_and_controls_ok"] is True and d["h16"]["real_data"]["status"] == "NO_LOCAL_TAPE_ENGINE_BUILT_ONLY"
    assert d["calibration"]["status"] == "NO_RESOLVED_HISTORY_DEFAULTS_ONLY" and d["calibration"]["kelly_fraction_cap"] == Decimal("0.25")
    ex = d["cross_venue"]["worked_example"]
    assert ex["rules_attested_equal"]["classification"] == "ARB_CANDIDATE_RULES_ATTESTED_MATCH" and ex["rules_diverged"]["classification"] == "HOLD_RESOLUTION_RISK"
    assert ex["origin"] == "SYNTHETIC_FIXTURE" and d["cross_venue"]["opportunity_cost"]["available"] is False


def test_p11_zero_floats_viewer_safe_deterministic_and_round_trips(w_nodata):
    raw = w.canonical_json(w_nodata)
    _no_floats(raw)
    assert "http" not in raw and "C:\\" not in raw and "/Users/" not in raw
    assert w.build_prediction_weather_edge_snapshot(state_dir=BOGUS, now_ms=NOW) == w_nodata
    assert json.loads(raw)["snapshot_sha256"] == w_nodata["snapshot_sha256"]
    with pytest.raises(TypeError):
        w.canonical_json({"x": 0.1})
    for bad in (-1, True, 1.5):
        with pytest.raises(ValueError):
            w.build_prediction_weather_edge_snapshot(state_dir=BOGUS, now_ms=bad)


def test_p11_tamper_rejection(w_nodata):
    assert w.verify_prediction_weather_edge_snapshot(w_nodata)

    def mutate(fn, rehash=False):
        d = copy.deepcopy(w_nodata)
        fn(d)
        return _rehash(w, d) if rehash else d
    assert not w.verify_prediction_weather_edge_snapshot(mutate(lambda d: d["summary"].__setitem__("riskless_pairs_claimed", 1)))
    assert not w.verify_prediction_weather_edge_snapshot(mutate(lambda d: d.__setitem__("snapshot_sha256", "0" * 64)))
    assert not w.verify_prediction_weather_edge_snapshot(mutate(lambda d: d.pop("snapshot_sha256")))
    for key, val in (("live_order_capable", True), ("paper_shadow_only", False), ("viewer_safe", False), ("hard_lines_1_5_clean", False), ("schema", "x"),
                     ("execution_mode", "LIVE")):
        assert not w.verify_prediction_weather_edge_snapshot(mutate(lambda d, key=key, val=val: d.__setitem__(key, val), True))
    assert not w.verify_prediction_weather_edge_snapshot(mutate(lambda d: d["summary"].__setitem__("riskless_pairs_claimed", 2), True))
    assert not w.verify_prediction_weather_edge_snapshot(mutate(lambda d: d["summary"].__setitem__("real_data_edge_claimed", True), True))
    assert not w.verify_prediction_weather_edge_snapshot(mutate(lambda d: d["weather_live"].__setitem__("scored_as_live_edge", True), True))     # no provenance to back it
    assert not w.verify_prediction_weather_edge_snapshot(mutate(lambda d: d["summary"].__setitem__("weather_scored_as_live_edge", True), True))
    assert not w.verify_prediction_weather_edge_snapshot(mutate(lambda d: d["calibration"].__setitem__("kelly_fraction_cap", Decimal("0.5")), True))
    assert not w.verify_prediction_weather_edge_snapshot(mutate(
        lambda d: d["cross_venue"]["worked_example"]["rules_diverged"].__setitem__("riskless_claimed", True), True))
    assert not w.verify_prediction_weather_edge_snapshot(mutate(
        lambda d: d["cross_venue"]["worked_example"]["rules_diverged"].__setitem__("classification", "ARB_CANDIDATE_RULES_ATTESTED_MATCH"), True))
    assert not w.verify_prediction_weather_edge_snapshot(mutate(lambda d: d["h16"]["causal_proof"].__setitem__("passed", False), True))
    assert not w.verify_prediction_weather_edge_snapshot(mutate(lambda d: d["h16"]["causal_proof"].__setitem__("leaky_scorer_detected", False), True))
    assert not w.verify_prediction_weather_edge_snapshot(mutate(lambda d: d["h16"]["policy"].__setitem__("allowed_visibility", "ANYONE"), True))
    assert not w.verify_prediction_weather_edge_snapshot(mutate(lambda d: d["honesty"].__setitem__("note", "https://evil.example/x"), True))
    assert not w.verify_prediction_weather_edge_snapshot(mutate(lambda d: d["honesty"].__setitem__("note", "C:\\Users\\me\\key"), True))
    bad_float = copy.deepcopy(w_nodata)
    bad_float["honesty"]["x"] = 0.25
    assert not w.verify_prediction_weather_edge_snapshot(bad_float)
    for junk in (None, [], "x", 3, {}, {"schema": w.SCHEMA}):
        assert w.verify_prediction_weather_edge_snapshot(junk) is False


def test_p11_a_live_claim_needs_every_gate(tmp_path):
    """Build a real snapshot from a tiny state directory: a live_public origin on a fresh, verified file is the only path to ``scored_as_live_edge``."""
    d = tmp_path / "state"
    d.mkdir()
    (d / "weather_markets.json").write_text(json.dumps(_weather_doc(origin="live_public")), encoding="utf-8")
    live = w.build_prediction_weather_edge_snapshot(state_dir=d, now_ms=NOW)
    assert w.verify_prediction_weather_edge_snapshot(live) and live["weather_live"]["scored_as_live_edge"] is True and live["weather_live"]["status"] == "SCORED_LIVE_PUBLIC"
    assert live["weather_live"]["episode_records"][0]["scored_as_live_edge"] is True
    (d / "venue_measurements.json").write_text(json.dumps({"recorders_provenance": {"i2_weather_markets": "offline_sample"}}), encoding="utf-8")
    clash = w.build_prediction_weather_edge_snapshot(state_dir=d, now_ms=NOW)
    assert clash["weather_live"]["scored_as_live_edge"] is False and clash["weather_live"]["provenance"]["status"] == "PROVENANCE_CONFLICT_FAIL_CLOSED"
    forged = copy.deepcopy(clash)
    forged["weather_live"]["scored_as_live_edge"] = True
    forged["summary"]["weather_scored_as_live_edge"] = True
    assert not w.verify_prediction_weather_edge_snapshot(_rehash(w, forged))
    (d / "weather_markets.json").write_text(json.dumps(_weather_doc(decision_ms=NOW - 8 * 3_600_000, origin="live_public")), encoding="utf-8")
    assert w.build_prediction_weather_edge_snapshot(state_dir=d, now_ms=NOW)["weather_live"]["status"] == "STALE_OR_FUTURE_NOT_SCORED"
    (d / "weather_markets.json").write_text("{not json", encoding="utf-8")
    assert w.build_prediction_weather_edge_snapshot(state_dir=d, now_ms=NOW)["weather_live"]["status"] == "NO_WEATHER_STATE_FILE"
    (d / "weather_markets.json").write_text('{"schema": "apex.weather_markets.i2.v1", "schema": "dup"}', encoding="utf-8")
    assert w.build_prediction_weather_edge_snapshot(state_dir=d, now_ms=NOW)["weather_live"]["status"] == "NO_WEATHER_STATE_FILE"       # duplicate keys refused


def test_p11_never_reads_under_mainnet_or_testnet(tmp_path):
    bad = tmp_path / "mainnet" / "state"
    bad.mkdir(parents=True)
    (bad / "weather_markets.json").write_text(json.dumps(_weather_doc(origin="live_public")), encoding="utf-8")
    snap = w.build_prediction_weather_edge_snapshot(state_dir=bad, now_ms=NOW)
    assert snap["weather_live"]["status"] == "NO_WEATHER_STATE_FILE" and snap["inputs"]["state_present"] is False


# ===========================================================================
# P11: real state (only when it exists)
# ===========================================================================
@needs_state
def test_p11_real_state_snapshot_verifies_and_never_overclaims():
    d = w.build_prediction_weather_edge_snapshot(now_ms=NOW)
    assert w.verify_prediction_weather_edge_snapshot(d)
    wl = d["weather_live"]
    assert wl["hash_verified"] is True and d["summary"]["riskless_pairs_claimed"] == 0
    if not wl["provenance"]["is_live_public"]:
        assert wl["scored_as_live_edge"] is False and wl["status"] != "SCORED_LIVE_PUBLIC"
    assert d["cross_venue"]["weather_pairing"]["rules_attested"] is False
    assert d["cross_venue"]["weather_pairing"]["classification_counts"].get("HOLD_RESOLUTION_RISK", 0) == d["cross_venue"]["weather_pairing"]["venue_pair_groups"]
    for m in wl["markets"]:
        assert m["recalibrated_stake_usd"] <= Decimal("500") and m["survived"] <= m["recorder_qualifying"] and m["dropped"] + m["survived"] == m["recorder_qualifying"]
    assert w.build_prediction_weather_edge_snapshot(now_ms=NOW) == d
    _no_floats(w.canonical_json(d))


# ===========================================================================
# Proposal document
# ===========================================================================
def test_proposal_documents_both_engines_the_audit_gaps_and_the_honest_limits():
    text = PROPOSAL.read_text(encoding="utf-8")
    for needle in ("P11", "P14", "PAPER_SHADOW_ONLY", "prefix_sha256", "2023-06-13", "2025-06-30", "2025-07-01", "REGISTRY_TRIALS", "NOT a registration",
                   "Hard Lines 1", "offline_sample", "HOLD_RESOLUTION_RISK", "0.25", "Kalshi", "Polymarket", "H16", "I2", "R1", "survivor"):
        assert needle in text, needle
    assert "HL_EDGE.md" in text and "docs/pending" in text
