"""Wave 40-B: the eight Missed Legal Frontiers F01-F08. Offline, deterministic, no network, no host paths.

Covers: pure-function unit tests, seeded property tests, a causal lookahead-shuffling proof (with a leaky negative control) for every
signal, exact-Decimal and zero-float JSON checks, NaN/Inf/stale fail-closed handling, SHA-256 tamper rejection, and a real-data smoke test
that runs only when the local data lake is present.
"""
from __future__ import annotations

import ast
import copy
import json
import re
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import missed_frontiers_f01_f08_engine as m

NOW = 1_796_038_860_192 + 60_000          # one minute after the recorded R1 rate map
ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "apex" / "missed_frontiers_f01_f08_engine.py"
PROPOSAL = ROOT / "docs" / "pending" / "WAVE40B_EIGHT_FRONTIERS_F01_F08_PROPOSAL.md"
FIDS = ("F01", "F02", "F03", "F04", "F05", "F06", "F07", "F08")

DATA = m._discover_dir(None, "APEX_DATA_DIR", "data")
STATE = m._discover_dir(None, "APEX_STATE_DIR", "state")
_REAL_FILES = ("BTCUSDT_H1.csv", "ETHUSDT_H1.csv", "m1/BTC.parquet", "m1/ETH.parquet", "binance_bvol/BTC.parquet", "binance_bvol/ETH.parquet",
               "funding_early/BTC.parquet", "unlocks", "universe_ohlcv/BTCUSDT.parquet", "notices/listings.parquet")
HAVE_DATA = DATA is not None and all((DATA / p).exists() for p in _REAL_FILES)
needs_data = pytest.mark.skipif(not HAVE_DATA, reason="local data lake is not present on this machine")

BOGUS = Path("Z:/apex-test-no-such-dir")


@pytest.fixture(scope="module")
def nodata():
    return m.build_missed_frontiers_snapshot(data_dir=BOGUS, state_dir=BOGUS, now_ms=NOW)


@pytest.fixture(scope="module")
def real():
    if not HAVE_DATA:
        pytest.skip("local data lake is not present on this machine")
    return m.build_missed_frontiers_snapshot(now_ms=NOW)


def _rehash(doc):
    doc["snapshot_sha256"] = m.compute_snapshot_sha256(doc)
    return doc


def _no_floats(raw: str) -> None:
    def hook(value):  # called for every JSON number that is not an int
        raise AssertionError(f"float on the wire: {value}")
    json.loads(raw, parse_float=hook, parse_constant=hook)


# ---------------------------------------------------------------------------
# Module hygiene: shadow-only, read-only, no live imports
# ---------------------------------------------------------------------------
def test_constitutional_flags_and_schema():
    assert m.PAPER_SHADOW_ONLY is True and m.LIVE_ORDER_CAPABLE is False and m.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert m.SCHEMA == "apex.missed_frontiers_f01_f08.v1" and m.WAVE == "40-B"
    assert m.FRONTIER_IDS == FIDS
    assert m.CARRY_FAMILY_END == pd.Timestamp("2024-12-31 23:59:59") and m.VOL_FAMILY_END == pd.Timestamp("2025-06-30 23:59:59")
    assert m.STUDY_END == pd.Timestamp("2026-08-31 23:59:59") and m.SEALED_FROM == "2026-09-01"


def test_module_has_no_live_imports_no_writes_no_shell():
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("apex.live"), node.module
            assert (node.module or "") != "subprocess"
        if isinstance(node, ast.Import):
            assert all(not a.name.startswith("apex.live") and a.name not in ("subprocess", "socket", "ccxt", "requests") for a in node.names)
        if isinstance(node, ast.Call):
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
            assert name not in ("system", "popen", "eval", "exec", "write_text", "write_bytes", "to_parquet", "to_csv", "mkdir", "unlink"), name
            if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in ("os", "shutil"):
                assert f.attr not in ("remove", "rename", "replace", "makedirs", "rmdir", "rmtree", "move", "copy"), f.attr
            if name == "open":
                modes = [a.value for a in node.args[1:2] if isinstance(a, ast.Constant)] + [k.value.value for k in node.keywords
                                                                                          if k.arg == "mode" and isinstance(k.value, ast.Constant)]
                assert not any(set(str(x)) & set("wax+") for x in modes), "module must be read-only"


def test_module_never_touches_protected_files():
    text = MODULE_PATH.read_text(encoding="utf-8")
    for needle in ("HL_EDGE.md", "mainnet/ARMED", "launch_lock.json", "oms_switches", "run.ps1"):
        assert needle not in text.replace("docs/HL_EDGE.md", "").replace("docs/pending", ""), needle


# ---------------------------------------------------------------------------
# Exact decimal and fail-closed input handling
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad", [True, False, None, 1.5, float("nan"), float("inf"), "NaN", "Infinity", "-Infinity", "abc", ""])
def test_strict_decimal_rejects_bool_none_float_nan_inf_text(bad):
    with pytest.raises(m.FrontierInputError):
        m._d(bad)


def test_strict_decimal_accepts_int_str_decimal():
    assert m._d(3) == Decimal(3) and m._d("0.10") == Decimal("0.10") and m._d(Decimal("2")) == Decimal(2)
    with pytest.raises(m.FrontierInputError):
        m._pos(0, "x")
    with pytest.raises(m.FrontierInputError):
        m._nonneg("-0.01", "x")


def test_float_never_reaches_canonical_json():
    with pytest.raises(TypeError):
        m.canonical_json({"a": 1.5})
    with pytest.raises(TypeError):
        m.canonical_json({"a": np.float64(1.0)})
    assert m.canonical_json({"a": Decimal("1.50"), "b": [1, True, None]}) == '{"a":"1.50","b":[1,true,null]}'
    assert m._fd(float("nan")) is None and m._fd(float("inf")) is None and m._fd(None) is None
    assert m._fd(1.23456789, 4) == Decimal("1.2346")


def test_now_ms_validation():
    for bad in (-1, True, "1", 1.5):
        with pytest.raises(ValueError):
            m.build_missed_frontiers_snapshot(data_dir=BOGUS, state_dir=BOGUS, now_ms=bad)


# ---------------------------------------------------------------------------
# Causal lookahead-shuffling proof harness
# ---------------------------------------------------------------------------
def test_shuffle_suffix_keeps_prefix_and_changes_suffix():
    x = np.arange(100, dtype=float)
    y = m._shuffle_suffix(x, 60, 7)
    assert np.array_equal(x[:60], y[:60]) and not np.array_equal(x[60:], y[60:]) and y[60] != x[60]
    c = m._shuffle_suffix(np.full(50, 3.0), 30, 1)           # constant input is perturbed, not silently left alone
    assert np.ptp(c[30:]) == 0 and c[30] != 3.0 and np.all(c[:30] == 3.0)


def test_proof_passes_for_causal_and_fails_for_leaky_signal():
    rng = np.random.default_rng(1)
    x = rng.normal(size=500)
    causal = m.causal_proof(lambda x: np.cumsum(x), {"x": x}, shuffle=("x",))
    assert causal["passed"] and causal["negative_control_detected"] and causal["prefix_sha256"] == causal["shuffled_prefix_sha256"]
    leaky = m.causal_proof(lambda x: np.concatenate([x[1:], x[-1:]]), {"x": x}, shuffle=("x",))
    assert not leaky["passed"] and leaky["prefix_sha256"] != leaky["shuffled_prefix_sha256"]
    with pytest.raises(m.FrontierInputError):
        m.causal_proof(lambda: np.zeros(3), {"i": np.arange(5)})


def test_a_proof_where_the_signal_never_fires_is_vacuous_and_not_a_pass():
    x = np.random.default_rng(2).normal(size=400)
    dead = m.causal_proof(lambda x: np.zeros_like(x), {"x": x}, shuffle=("x",))
    assert dead["vacuous"] is True and dead["active_rows"] == 0 and dead["passed"] is False
    live = m.causal_proof(lambda x: np.sign(x), {"x": x}, shuffle=("x",))
    assert live["vacuous"] is False and live["active_rows"] > 300 and live["passed"] is True and live["cuts_checked"] == 9


def _random_walk(n, seed, vol=1e-3):
    return 100.0 * np.exp(np.cumsum(np.random.default_rng(seed).normal(0, vol, n)))


@pytest.mark.parametrize("seed", [11, 12, 13, 14])
def test_property_every_signal_ignores_the_future(seed):
    rng = np.random.default_rng(seed)
    n = 3000
    close, qv = _random_walk(n, seed), rng.uniform(1e6, 2e6, n)
    tb = qv * rng.uniform(0.2, 0.8, n)
    anchor = (np.arange(n) % 60) == 59
    checks = {
        "f02": (lambda close, qvol, tbq: m.f02_signal(close, qvol, tbq, anchor, thr_imb=0.05, thr_z=0.5), {"close": close, "qvol": qv, "tbq": tb}),
        "f04": (lambda close_h: m.f04_signal(close_h, np.arange(300, n - 100, 168), np.arange(349, n - 51, 168), z_thr=0.3),
                {"close_h": close}),
        "f01": (lambda funding_daily: m.f01_carry_signal(funding_daily), {"funding_daily": rng.normal(2e-4, 3e-4, (700, 6))}),
        "f03": (lambda premium_bp: m.f03_band_signal(premium_bp), {"premium_bp": 130 + np.cumsum(rng.normal(0, 5, 500))}),
        "f05": (lambda funding_daily: m.f05_zscore_signal(funding_daily), {"funding_daily": rng.normal(2e-4, 3e-4, 900)}),
        "f06": (lambda unlocked_cum, qvol: m.f06_unlock_signal(unlocked_cum, qvol, min_frac=0.005),
                {"unlocked_cum": 1e6 + np.cumsum(np.where(rng.random(800) < 0.03, 6e4, 1e3)), "qvol": rng.uniform(3e6, 9e6, 800)}),
        "f07": (lambda close_d: m.f07_signal(close_d), {"close_d": _random_walk(900, seed, 0.02)}),
        "f08": (lambda balance_ratio: m.f08_imbalance_signal(balance_ratio), {"balance_ratio": np.clip(1 + np.cumsum(rng.normal(0, 0.01, 600)), 0.3, 1.6)}),
    }
    for name, (fn, inputs) in checks.items():
        proof = m.causal_proof(fn, inputs, shuffle=tuple(inputs), seed=seed)
        assert proof["passed"], name
        assert proof["negative_control_detected"], name


# ---------------------------------------------------------------------------
# F01: portfolio-margin capital efficiency and collateral router
# ---------------------------------------------------------------------------
def test_f01_capital_rates_hyperliquid_unified_and_isolated_only():
    hl = m.f01_capital_rates(m.F01_VENUES["HYPERLIQUID_UNIFIED"])
    assert hl["isolated_capital_rate"] == Decimal("1.2") and hl["pm_capital_rate"] == Decimal(1) and hl["efficiency_multiplier"] == Decimal("1.2")
    assert hl["free_margin_headroom_rate"] == Decimal("0.60")
    iso = m.f01_capital_rates(m.F01_VENUES["ISOLATED_ONLY_GENERIC"])
    assert iso["efficiency_multiplier"] == 1 and iso["free_margin_headroom_rate"] == 0
    thin = m.f01_capital_rates({"mode": "PORTFOLIO", "spot_collateral_ltv": "0.02", "perp_max_leverage": "10", "stress_floor_rate": "0.05", "basis_shock": "0.01"})
    assert thin["pm_capital_rate"] == Decimal("1.03") and thin["efficiency_multiplier"] == Decimal("1.2") / Decimal("1.03")
    with pytest.raises(m.FrontierInputError):
        m.f01_capital_rates({**m.F01_VENUES["OKX_PM"], "spot_collateral_ltv": "1.2"})
    with pytest.raises(m.FrontierInputError):
        m.f01_capital_rates({**m.F01_VENUES["OKX_PM"], "perp_max_leverage": "0"})


def test_f01_cross_venue_pair_gets_no_portfolio_margin_lift():
    r = m.f01_cross_venue_pair("3", "10.95", rebalance_bp=2, rebalances_per_year=12)
    assert r["pm_lift_multiplier"] == 1 and r["gross_differential_apr_pct"] == Decimal("7.95")
    assert r["drag_apr_pct"] == Decimal("0.24") and r["net_apr_pct"] == Decimal("7.71") and r["capital_rate"] == Decimal("0.4")
    with pytest.raises(m.FrontierInputError):
        m.f01_cross_venue_pair("NaN", "1")


def _doc(as_of=1_000_000, age_limit=3_600_000, **over):
    d = {"as_of_ms": as_of, "max_quote_age_ms": age_limit, "borrow_ladder": [
        {"venue": "deribit", "category": "DERIBIT_BOX", "effective_borrow_apr_pct": "0.58", "available_liquidity_usd": "50000"}],
        "lend_carry_ladder": [
            {"venue": "hyperliquid", "instrument": "ETH-PERP", "category": "PERP_CARRY", "effective_lend_carry_apr_pct": "10.35", "available_liquidity_usd": "1000000"},
            {"venue": "bybit", "instrument": "BTCUSDT-04DEC26", "category": "PERP_CARRY", "effective_lend_carry_apr_pct": "5.0", "available_liquidity_usd": "800000"},
            {"venue": "okx", "instrument": "BAD", "category": "PERP_CARRY", "effective_lend_carry_apr_pct": "NaN", "available_liquidity_usd": "800000"}],
        "rate_quotes": [{"venue": "aave_v3", "instrument": "USDC", "category": "DEFI_LENDING", "effective_lend_carry_apr_pct": "3.036"}]}
    d.update(over)
    return d


def test_f01_rate_map_gates_fail_closed():
    ok = m.parse_rate_map(_doc(), 1_060_000)
    assert ok["status"] == "FRESH" and len(ok["perp_carry"]) == 2 and ok["borrow"][0]["apr_pct"] == Decimal("0.58")   # the NaN quote is dropped
    assert m.parse_rate_map(_doc(), 1_000_000 + 3_600_001)["status"] == "STALE_FAIL_CLOSED"
    assert m.parse_rate_map(_doc(), 1_000_000 - 10_000_000)["status"] == "FUTURE_DATED_FAIL_CLOSED"
    assert m.parse_rate_map(_doc(as_of="1"), 1)["status"] == "MALFORMED_FAIL_CLOSED"
    assert m.parse_rate_map(_doc(as_of=True), 1)["status"] == "MALFORMED_FAIL_CLOSED"
    assert m.parse_rate_map(_doc(age_limit=0), 1_000_000)["status"] == "MALFORMED_FAIL_CLOSED"
    assert m.parse_rate_map(None, 1)["status"] == "ABSENT" and m.parse_rate_map([], 1)["status"] == "ABSENT"
    assert m.parse_rate_map(_doc(), 5_000_000)["perp_carry"] == []


@pytest.mark.parametrize("seed", range(6))
def test_f01_allocator_property_caps_and_portfolio_margin_dominance(seed):
    rng = np.random.default_rng(seed)
    venues = ["hyperliquid", "okx", "bybit", "deribit", "binance"]
    opps = [{"venue": venues[int(rng.integers(0, 5))], "instrument": f"X{i}", "net_carry_apr_pct": str(round(float(rng.uniform(-2, 14)), 3)),
             "liquidity_usd": str(round(float(rng.uniform(1e4, 5e6)), 2))} for i in range(14)]
    cap = Decimal("100000")
    pm, iso = m.f01_allocate(cap, opps, portfolio_margin=True), m.f01_allocate(cap, opps, portfolio_margin=False)
    for res in (pm, iso):
        assert Decimal(res["deployed_capital_usd"]) <= cap + Decimal("0.05")
        per_venue = {}
        for a in res["allocations"]:
            assert a["net_apr_pct"] > 0
            per_venue[a["venue"]] = per_venue.get(a["venue"], Decimal(0)) + a["capital_used_usd"]
            src = next(o for o in opps if o["instrument"] == a["instrument"])
            assert a["notional_usd"] <= Decimal(src["liquidity_usd"]) * Decimal("0.02") + Decimal("0.01")
        assert all(v <= cap * Decimal("0.40") + Decimal("0.05") for v in per_venue.values())
    assert pm["carry_usd_per_year"] >= iso["carry_usd_per_year"]                        # netting never makes the same book earn less
    assert m.f01_allocate(cap, [], portfolio_margin=True)["allocations"] == []
    with pytest.raises(m.FrontierInputError):
        m.f01_allocate(0, opps)
    with pytest.raises(m.FrontierInputError):
        m.f01_allocate(cap, opps, venue_cap="1.5")


def test_f01_collateral_stacking_is_bounded_and_never_negative():
    r = m.f01_collateral_stacking("54800", "100000", "7.5", "0.58")
    assert r["borrowed_usd"] == Decimal("27400.00") and r["incremental_usd_per_year"] > 0
    capped = m.f01_collateral_stacking("54800", "100000", "7.5", "0.58", borrow_liquidity_usd="10000")
    assert capped["borrowed_usd"] == Decimal("10000.00")
    dead = m.f01_collateral_stacking("54800", "100000", "1.0", "5.0")
    assert dead["incremental_usd_per_year"] == 0 and dead["spread_apr_pct"] < 0
    with pytest.raises(m.FrontierInputError):
        m.f01_collateral_stacking("100", "100", "5", "1", safety="1.5")


def test_f01_snapshot_block_uses_the_rate_map_only_when_fresh(tmp_path):
    (tmp_path / "usd_rate_map.json").write_text(json.dumps(_doc(as_of=NOW - 60_000)), encoding="utf-8")
    fresh = m.build_f01(None, tmp_path, NOW)
    assert fresh["allocator"]["rate_map_status"] == "FRESH" and fresh["allocator"]["portfolio_margin"]["allocations"]
    stale = m.build_f01(None, tmp_path, NOW + 4_000_000)
    assert stale["allocator"]["rate_map_status"] == "STALE_FAIL_CLOSED" and "portfolio_margin" not in stale["allocator"]
    (tmp_path / "usd_rate_map.json").write_text('{"as_of_ms": NaN, "max_quote_age_ms": 3600000}', encoding="utf-8")
    assert m.build_f01(None, tmp_path, NOW)["allocator"]["rate_map_status"] == "ABSENT"      # strict JSON refuses NaN
    (tmp_path / "usd_rate_map.json").write_text('{"as_of_ms": 1, "as_of_ms": 2}', encoding="utf-8")
    assert m.build_f01(None, tmp_path, NOW)["allocator"]["rate_map_status"] == "ABSENT"      # duplicate keys refused
    assert m.build_f01(None, None, NOW)["backtested"] is False


# ---------------------------------------------------------------------------
# F02: 1m taker flow, microprice, reset-hour micro-edge
# ---------------------------------------------------------------------------
def test_f02_microprice_and_multilevel_imbalance_are_exact():
    r = m.microprice_skew_bp([(100, 3)], [(101, 1)])
    assert r["imbalance"] == Decimal("0.5") and r["mid"] == Decimal("100.5") and r["microprice"] == Decimal("100.75")
    assert abs(r["skew_bp"] - Decimal("0.25") / Decimal("100.5") * 10000) < Decimal("0.00001")
    sym = m.microprice_skew_bp([(100, 2), (99, 2)], [(101, 2), (102, 2)])
    assert sym["imbalance"] == 0 and sym["skew_bp"] == 0
    deep = m.microprice_skew_bp([(100, 1), (99, 10)], [(101, 1), (102, 1)], levels=2)
    assert deep["imbalance"] > 0                                                       # deeper bid size tilts the book even at equal top size
    for bids, asks in (([], [(1, 1)]), ([(101, 1)], [(100, 1)]), ([(100, 1)], [(100, 1)]), ([(0, 1)], [(1, 1)]), ([(100, -1)], [(101, 1)])):
        with pytest.raises(m.FrontierInputError):
            m.microprice_skew_bp(bids, asks)


def _tape(n=80):
    op = np.full(n, 100.0)
    return op.copy(), op.copy(), op.copy(), op.copy()


def test_f02_trade_arithmetic_taker_and_maker_fill_rule():
    op, hi, lo, cl = _tape()
    side = np.zeros(80)
    side[10] = 1.0
    cl[16] = 101.0
    ii, net, gross = m.f02_trades(side, op, hi, lo, cl, hold=5, mode="taker")
    assert ii.tolist() == [10] and abs(gross[0] - 0.01) < 1e-12 and abs(net[0] - (0.01 - 2 * (4.5 + 2.0) / 1e4)) < 1e-12
    ii, net, _ = m.f02_trades(side, op, hi, lo, cl, hold=5, mode="maker")
    assert ii.size == 0                                                                 # price never traded through the resting buy: no fill, no trade
    lo2 = lo.copy()
    lo2[12] = 99.0
    ii, net, gross = m.f02_trades(side, op, hi, lo2, cl, hold=5, mode="maker")
    entry = 100.0 * (1 - 1e-4)
    assert ii.tolist() == [10] and abs(gross[0] - (101.0 / entry - 1)) < 1e-12 and abs(net[0] - (gross[0] - (1.5 + 4.5 + 2.0) / 1e4)) < 1e-12
    ii, net2, _ = m.f02_trades(side, op, hi, lo2, cl, hold=5, mode="maker", cost_mult=2.0)
    assert net2[0] < net[0]
    with pytest.raises(m.FrontierInputError):
        m.f02_trades(side, op, hi, lo, cl, hold=5, mode="market")


def test_f02_signal_fades_or_follows_flow_only_on_anchor_rows():
    rng = np.random.default_rng(3)
    n = 400
    close = 100.0 * np.exp(np.cumsum(rng.normal(0, 1e-4, n)))
    close[395:] *= np.exp(np.cumsum([0.0006] * 5))
    qv = np.full(n, 1e6)
    tb = np.full(n, 5e5)
    tb[391:396] = 9e5
    anchor = np.zeros(n, dtype=bool)
    anchor[395] = True
    fade = m.f02_signal(close, qv, tb, anchor, direction=-1)
    follow = m.f02_signal(close, qv, tb, anchor, direction=1)
    assert fade[395] == -1.0 and follow[395] == 1.0 and np.count_nonzero(fade) == 1
    assert np.count_nonzero(m.f02_signal(close, qv, tb, np.zeros(n, dtype=bool))) == 0
    flat = m.f02_signal(close, qv, np.full(n, 5e5), anchor)
    assert flat[395] == 0.0                                                             # no flow imbalance, no trade


# ---------------------------------------------------------------------------
# F03: kimchi rail economics
# ---------------------------------------------------------------------------
def test_f03_cycle_economics_identities():
    be = m.f03_cycle_economics(107)
    assert be["net_bp_per_loop"] == 0 and be["break_even_premium_bp"] == Decimal(107) and be["cap_is_binding"] is True
    assert be["max_annual_profit_usd"] == 0 and be["loops_per_year_cap_bound"] == Decimal(5)
    r = m.f03_cycle_economics(207)
    assert r["net_bp_per_loop"] == Decimal(100) and r["net_annualised_return_on_capital_pct"] == Decimal(5) and r["max_annual_profit_usd"] == Decimal("500.00")
    wide = m.f03_cycle_economics(207, {"annual_remittance_cap_usd": "10000000"})
    assert wide["cap_is_binding"] is False and wide["loops_per_year_cap_bound"] == wide["loops_per_year_uncapped"]
    assert m.f03_cycle_economics(300)["net_bp_per_loop"] > m.f03_cycle_economics(200)["net_bp_per_loop"]
    earn = m.f03_cycle_economics(107, {"hedge_funding_apr_pct": "20"})
    assert earn["net_bp_per_loop"] > 0                                                  # funding the short receives in transit lowers the break-even
    for bad in ("NaN", True, None, 1.5):
        with pytest.raises(m.FrontierInputError):
            m.f03_cycle_economics(bad)
    with pytest.raises(m.FrontierInputError):
        m.f03_cycle_economics(100, {"transit_hours": "0"})


def test_f03_band_signal_uses_only_prior_samples():
    p = np.array([100.0] * 20 + [200.0, 50.0, 100.0])
    s = m.f03_band_signal(p)
    assert s[20] == 1.0 and s[21] == -1.0 and np.all(s[:8] == 0.0)
    assert m.f03_band_signal(np.array([np.nan] * 12))[-1] == 0.0


def _kimchi(path: Path, name: str, hour: str, prem: str):
    (path / f"kimchi_arb_upbit.{name}.json").write_text(json.dumps({"hour_utc": hour, "premium_bp": prem}), encoding="utf-8")


def test_f03_snapshot_block_stale_and_fresh(tmp_path):
    d = tmp_path / "venue_measurements"
    d.mkdir()
    hour = datetime.fromtimestamp((NOW - 3_600_000) / 1000, timezone.utc).strftime("%Y-%m-%dT%H:00:00+00:00")
    _kimchi(d, "a" * 64, hour, "150")
    _kimchi(d, "b" * 64, "2020-01-01T00:00:00+00:00", "NaN")                             # non-finite sample is skipped
    fresh = m.build_f03(tmp_path, NOW)
    assert fresh["status"] == "LIVE_MEASURED_MODEL" and fresh["premium_samples"] == 1 and "economics_at_last_premium" in fresh
    assert fresh["history_status"].startswith("INSUFFICIENT_HISTORY") and fresh["backtested"] is False
    assert fresh["compliance"]["lawful_rail_available"] is False
    stale = m.build_f03(tmp_path, NOW + 48 * 3_600_000)
    assert stale["status"] == "STALE_FAIL_CLOSED" and "economics_at_last_premium" not in stale
    assert m.build_f03(None, NOW)["status"] == "NO_LIVE_PREMIUM_MEASUREMENT"
    assert set(fresh["premium_sweep_bp"]) == {"50", "100", "150", "250", "400"}


# ---------------------------------------------------------------------------
# F04: CME calendar and weekend-gap signal
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("friday,close_utc,reopen_utc", [
    (date(2026, 7, 10), "2026-07-10T21:00:00", "2026-07-12T22:00:00"),      # both legs on EDT
    (date(2026, 12, 4), "2026-12-04T22:00:00", "2026-12-06T23:00:00"),      # both legs on EST
    (date(2026, 3, 6), "2026-03-06T22:00:00", "2026-03-08T22:00:00"),       # DST begins that Sunday: Friday EST, Sunday EDT
    (date(2026, 10, 30), "2026-10-30T21:00:00", "2026-11-01T23:00:00"),     # DST ends that Sunday: Friday EDT, Sunday EST
])
def test_f04_cme_window_is_dst_exact(friday, close_utc, reopen_utc):
    c, r = m.cme_weekend_window(friday)
    assert c.isoformat() == close_utc and r.isoformat() == reopen_utc


def test_f04_calendar_rules_and_rejections():
    assert m.is_us_dst(date(2026, 3, 8)) and not m.is_us_dst(date(2026, 3, 7)) and m.is_us_dst(date(2026, 10, 31)) and not m.is_us_dst(date(2026, 11, 1))
    for d in (date(2026, 7, 9), date(2026, 7, 11)):
        with pytest.raises(m.FrontierInputError):
            m.cme_weekend_window(d)
    for year in range(2020, 2027):                        # 49h normally, 48h when DST begins that Sunday, 50h when it ends, never anything else
        first = m._nth_weekday(year, 1, 4, 1)
        d = first
        while d.year == year:
            c, r = m.cme_weekend_window(d)
            assert (r - c).total_seconds() / 3600 in (48, 49, 50), (d, r - c)
            d = date.fromordinal(d.toordinal() + 7)


def test_f04_signal_fades_or_follows_a_large_gap_and_skips_a_small_one():
    rng = np.random.default_rng(5)
    n = 1000
    close = 100.0 * np.exp(np.cumsum(rng.normal(0, 1e-3, n)))
    big = close.copy()
    big[349:] *= 1.03
    cr, rr = np.array([300]), np.array([349])
    assert m.f04_signal(big, cr, rr, z_thr=1.0, flip=-1)[349] == -1.0 and m.f04_signal(big, cr, rr, z_thr=1.0, flip=1)[349] == 1.0
    assert m.f04_signal(close, cr, rr, z_thr=50.0, flip=-1)[349] == 0.0
    dn = close.copy()
    dn[349:] *= 0.97
    assert m.f04_signal(dn, cr, rr, z_thr=1.0, flip=-1)[349] == 1.0
    assert np.count_nonzero(m.f04_signal(big, np.array([0]), np.array([10]), z_thr=0.0)) == 0      # no warm-up history, no decision


def test_f04_monday_basis_convergence_is_exact_and_monotone():
    assert m.monday_basis_convergence_bp(100, 100, 6, 10) == 0
    a, b = m.monday_basis_convergence_bp(100, 20, 6, 6), m.monday_basis_convergence_bp(100, 20, 6, 12)
    assert a == Decimal("40") and b == Decimal("60") and b > a
    assert m.monday_basis_convergence_bp(100, 20, 6, 0) == 0
    with pytest.raises(m.FrontierInputError):
        m.monday_basis_convergence_bp(100, 20, 0, 6)


# ---------------------------------------------------------------------------
# F05: Pendle PT/YT and the vault rotator
# ---------------------------------------------------------------------------
def test_f05_pt_apy_round_trips_exactly_enough():
    assert abs(m.pt_fixed_apy_pct("0.95", 365) - (Decimal(1) / Decimal("0.95") - 1) * 100) < Decimal("0.00001")
    for p, d in (("0.975", 90), ("0.90", 400), ("0.999", 7)):
        apy = m.pt_fixed_apy_pct(p, d)
        assert abs(m.pt_price_from_apy(apy, d) - Decimal(p)) < Decimal("0.00001")
    assert m.pt_fixed_apy_pct("0.90", 100) > m.pt_fixed_apy_pct("0.95", 100)           # cheaper PT, higher fixed yield
    for bad_price in ("1", "1.2", "0", "-1", "NaN"):
        with pytest.raises(m.FrontierInputError):
            m.pt_fixed_apy_pct(bad_price, 30)
    with pytest.raises(m.FrontierInputError):
        m.pt_fixed_apy_pct("0.9", 0)


def test_f05_zscore_is_exact_and_fails_closed():
    hist = [Decimal(i) for i in range(1, 21)]
    assert m.implied_apy_zscore(hist, "10.5") == 0
    std = (Decimal(665) / Decimal(19)).sqrt()
    assert abs(m.implied_apy_zscore(hist, Decimal("10.5") + std) - 1) < Decimal("0.00001")
    assert m.implied_apy_zscore(hist[:5], 3) is None and m.implied_apy_zscore([Decimal(5)] * 30, 6) is None
    with pytest.raises(m.FrontierInputError):
        m.implied_apy_zscore(hist, "NaN")


def test_f05_hold_to_maturity_depeg_gate_and_roll_rule():
    ok = m.pt_hold_to_maturity("0.975", 90, 50000)
    assert ok["allowed"] and ok["net_apy_pct"] < ok["gross_apy_pct"]
    assert ok["net_apy_pct"] == ok["gross_apy_pct"] - ok["gas_drag_apy_pct"] - ok["slippage_drag_apy_pct"] - ok["depeg_haircut_apy_pct"]
    small = m.pt_hold_to_maturity("0.975", 90, 500)
    assert small["net_apy_pct"] < ok["net_apy_pct"]                                      # fixed gas hurts a small position more
    gate = m.pt_hold_to_maturity("0.975", 90, 50000, underlying_price="0.99")
    assert gate["allowed"] is False and gate["net_apy_pct"] is None
    assert m.should_roll_maturity(10, "5", "9", 50000)["roll"] is True
    assert m.should_roll_maturity(30, "5", "9", 50000)["roll"] is False                  # outside the roll window
    assert m.should_roll_maturity(10, "5", "5.2", 50000)["roll"] is False                # edge below gas plus hysteresis
    assert m.should_roll_maturity(10, "5", "9", 100)["roll"] is False                    # gas dominates a tiny position


def test_f05_rotator_hysteresis_depeg_exclusion_and_unknown_current():
    cands = [{"name": "A", "net_apy_pct": "3.0"}, {"name": "B", "net_apy_pct": "3.05"}, {"name": "C", "net_apy_pct": "9.0"}]
    assert m.rotate_vaults(cands, "A", 50000)["action"] == "ROTATE" and m.rotate_vaults(cands, "A", 50000)["to"] == "C"
    assert m.rotate_vaults(cands[:2], "A", 50000)["action"] == "HOLD"
    dep = [dict(c) for c in cands]
    dep[2]["depegged"] = True
    assert m.rotate_vaults(dep, "A", 50000)["to"] == "A" and m.rotate_vaults(dep, "A", 50000)["excluded"] == ["C"]
    assert m.rotate_vaults(cands, "ZZZ", 50000)["action"] == "HOLD_FAIL_CLOSED"
    assert m.rotate_vaults(cands, "A", 500)["action"] == "HOLD"                          # too small to repay two gas payments


# ---------------------------------------------------------------------------
# F06: unlocks, listing decay, pre-market convergence
# ---------------------------------------------------------------------------
def _cliff_series(n=200, at=(100,)):
    cum = 1e6 + np.arange(n) * 1e3
    for i in at:
        cum[i:] += 1e5
    return cum


def test_f06_unlock_signal_threshold_liquidity_cooldown_and_warmup():
    cum, qv = _cliff_series(), np.full(200, 5e6)
    flag = m.f06_unlock_signal(cum, qv)
    assert np.flatnonzero(flag).tolist() == [100]
    assert np.count_nonzero(m.f06_unlock_signal(cum, np.full(200, 1e6))) == 0            # illiquid: below the ADV floor
    two = m.f06_unlock_signal(_cliff_series(at=(100, 105, 140)), qv)
    assert np.flatnonzero(two).tolist() == [100, 140]                                    # the 105 event sits inside the cooldown
    early = m.f06_unlock_signal(_cliff_series(at=(10,)), qv)
    assert np.count_nonzero(early) == 0                                                  # no 30-day volume history yet
    assert np.count_nonzero(m.f06_unlock_signal(np.full(200, np.nan), qv)) == 0


def test_f06_event_net_arithmetic_beta_funding_and_failures():
    n = 120
    coin, btc = np.full(n, 100.0), np.full(n, 100.0)
    coin[47:] = 90.0
    z = np.zeros(n)
    net = m._f06_event_net(coin, btc, z, z, 40, 47)
    cost = (2 * (4.5 + 6.0) + 1.0 * 2 * (4.5 + 2.0)) / 1e4
    assert abs(net - (0.10 - cost)) < 1e-12                                              # flat BTC leaves the default beta of 1
    fc = np.zeros(n)
    fc[41:48] = 1e-4
    assert abs(m._f06_event_net(coin, btc, fc, z, 40, 47) - (0.10 - cost + 7e-4)) < 1e-12
    assert m._f06_event_net(coin, btc, z, z, 40, 47, cost_mult=2.0) < net
    assert m._f06_event_net(coin, btc, z, z, 0, 5) is None and m._f06_event_net(coin, btc, z, z, 40, 400) is None
    bad = z.copy()
    bad[44] = np.nan
    assert m._f06_event_net(coin, btc, bad, z, 40, 47) is None                           # missing funding in the hold fails closed
    trend = 100.0 * np.exp(np.arange(n) * 0.01)
    hedged = m._f06_event_net(trend * 1.0, trend, z, z, 70, 77)
    assert abs(hedged + cost) < 1e-9                                                     # a coin that is pure beta-1 BTC nets only costs


def test_f06_premarket_convergence_is_exact():
    r = m.premarket_convergence_bp("1.20", "1.10", "10", "3")
    assert r["gross_basis_bp"] == Decimal("833.333333") and r["funding_carry_bp"] == Decimal("8.219178") and r["cost_bp"] == Decimal(21)
    assert r["net_bp"] == Decimal("820.552511") and r["harvestable"] is True
    assert m.premarket_convergence_bp("1.0", "1.1", "10", "3")["harvestable"] is False
    assert m.premarket_convergence_bp("1.001", "1.0", "0", "0")["harvestable"] is False  # basis smaller than costs
    for args in (("0", "1", "1", "1"), ("1", "-1", "1", "1"), ("1", "1", "NaN", "1"), ("1", "1", "1", "-1")):
        with pytest.raises(m.FrontierInputError):
            m.premarket_convergence_bp(*args)


# ---------------------------------------------------------------------------
# F07: options engine
# ---------------------------------------------------------------------------
def test_f07_decimal_black_scholes_parity_monotonicity_bounds():
    S, K, T, sg = Decimal(100), Decimal(95), Decimal("0.1"), Decimal("0.5")
    c, p = m.bs_price_decimal("call", S, K, T, sg), m.bs_price_decimal("put", S, K, T, sg)
    assert abs((c - p) - (S - K)) < Decimal("0.0000001")                                 # exact put-call parity at zero rate
    assert m.bs_price_decimal("call", S, K, T, "0.6") > c > m.bs_price_decimal("call", S, K, T, "0.4")
    assert Decimal(0) < c < S and Decimal(0) < p < K
    atm = m.bs_price_decimal("call", 100, 100, Decimal(7) / Decimal(365), "0.5")
    assert abs(atm - Decimal("2.7618")) < Decimal("0.001")                               # 0.3989 * S * sigma * sqrt(T)
    assert m.bs_vega_decimal(100, 100, "0.1", "0.5") > 0
    for args in (("call", 0, 100, "0.1", "0.5"), ("call", 100, -1, "0.1", "0.5"), ("call", 100, 100, 0, "0.5"), ("call", 100, 100, "0.1", "NaN"), ("fwd", 100, 100, "0.1", "0.5")):
        with pytest.raises(m.FrontierInputError):
            m.bs_price_decimal(*args)


def test_f07_calendar_spread_is_vega_neutral():
    r = m.f07_calendar_spread("80000", "80000", "0.60", "0.55", "7", "30")
    n = r["vega_neutral_front_per_back"]
    assert n > 1 and abs(n * r["front_vega"] - r["back_vega"]) / r["back_vega"] < Decimal("0.00001")
    assert r["back_price"] > r["front_price"]
    with pytest.raises(m.FrontierInputError):
        m.f07_calendar_spread("80000", "80000", "0.6", "0.55", "30", "7")


def test_f07_tranche_returns_bounded_loss_wings_cost_and_cost_monotonicity():
    S0 = np.full(41, 100.0)
    S7 = np.linspace(30.0, 300.0, 41)
    iv = np.full(41, 0.5)
    condor = m.f07_tranche_returns(S0, S7, iv, "CONDOR")
    strangle = m.f07_tranche_returns(S0, S7, iv, "STRANGLE25")
    straddle = m.f07_tranche_returns(S0, S7, iv, "STRADDLE")
    assert condor.min() > -0.07                                                          # wings cap the loss near the widest wing plus costs
    assert strangle.min() < -1.0 and straddle.min() < -1.0                              # naked shorts are unbounded as spot runs
    flat = np.array([100.0])
    assert m.f07_tranche_returns(flat, flat, np.array([0.5]), "STRANGLE25")[0] > m.f07_tranche_returns(flat, flat, np.array([0.5]), "CONDOR")[0]
    assert (m.f07_tranche_returns(S0, S7, iv, "CONDOR", cm=2.0) <= condor + 1e-12).all()
    assert (m.f07_tranche_returns(S0, S7, iv, "CONDOR", put10=1.25, call10=1.20) <= condor + 1e-12).all()
    with pytest.raises(m.FrontierInputError):
        m.f07_tranche_returns(S0, S7, iv, "BUTTERFLY")


def test_f07_gamma_scalp_loses_to_theta_when_the_path_is_flat_and_wins_on_a_big_move():
    flat = np.full((1, 8), 100.0)
    trend = 100.0 * np.exp(np.linspace(0, 0.35, 8))[None, :]
    iv = np.array([0.5])
    assert m.f07_gamma_scalp_returns(flat, iv)[0] < 0
    assert m.f07_gamma_scalp_returns(trend, iv)[0] > m.f07_gamma_scalp_returns(flat, iv)[0]
    assert m.f07_gamma_scalp_returns(trend, iv, cm=2.0)[0] < m.f07_gamma_scalp_returns(trend, iv)[0]


def test_f07_gate_opens_only_in_a_calm_uptrend():
    up = 100.0 * np.exp(np.arange(400) * 0.002)
    down = 100.0 * np.exp(-np.arange(400) * 0.002)
    assert m.f07_signal(up)[-1] == 1.0 and m.f07_signal(down)[-1] == 0.0 and np.all(m.f07_signal(up)[:219] == 0.0)


def _chain(now_ms, days=30):
    exp = datetime.fromtimestamp((now_ms + days * 86_400_000) / 1000, timezone.utc)
    tag = f"{exp.day}{exp.strftime('%b').upper()}{exp.strftime('%y')}"
    rows = []
    for k in range(60000, 100001, 5000):
        rows.append({"instrument_name": f"BTC-{tag}-{k}-P", "mark_iv": 55 + max(0, 80000 - k) / 1000 * 0.4, "underlying_price": 80000})
        rows.append({"instrument_name": f"BTC-{tag}-{k}-C", "mark_iv": 55 + max(0, k - 80000) / 1000 * 0.1, "underlying_price": 80000})
    return rows


def test_f07_deribit_probe_is_offline_by_default_and_fail_soft():
    def boom(_c):
        raise AssertionError("the network fetcher must not run when offline_only is True")
    assert m.deribit_skew_probe(fetcher=boom)["status"] == "SKIPPED_OFFLINE_ONLY"
    assert m.deribit_skew_probe(offline_only=True, fetcher=boom)["status"] == "SKIPPED_OFFLINE_ONLY"
    rows = _chain(NOW) + [{"instrument_name": "BTC-1JAN20-80000-C", "mark_iv": 50, "underlying_price": 80000},
                          {"instrument_name": "BTC-1JAN30-1-P", "mark_iv": float("nan"), "underlying_price": 80000},
                          {"instrument_name": "garbage", "mark_iv": 1}, {"instrument_name": "BTC-1JAN30-2-P", "mark_iv": 0, "underlying_price": 80000}]
    ok = m.deribit_skew_probe(offline_only=False, now_ms=NOW, fetcher=lambda c: rows)
    assert ok["status"] == "OK" and ok["currency"] == "BTC" and ok["put25_over_atm"] > ok["call25_over_atm"] > Decimal(0)
    assert ok["skew25_vol_points"] > 0 and abs(ok["atm_iv"] - Decimal("0.55")) < Decimal("0.01")
    def down(_c):
        raise OSError("no route")
    assert m.deribit_skew_probe(offline_only=False, now_ms=NOW, fetcher=down)["status"] == "UNREACHABLE_FAIL_SOFT"
    assert m.deribit_skew_probe(offline_only=False, now_ms=NOW, fetcher=lambda c: [])["status"] == "NO_USABLE_QUOTES"
    assert m.deribit_skew_probe(offline_only=False, now_ms=NOW, fetcher=lambda c: rows, currency="DOGE")["status"] == "BAD_CURRENCY"
    puts_only = [r for r in _chain(NOW) if r["instrument_name"].endswith("-P")]
    assert m.deribit_skew_probe(offline_only=False, now_ms=NOW, fetcher=lambda c: puts_only)["status"] == "ONE_SIDED_BOOK"


# ---------------------------------------------------------------------------
# F08: bridge imbalance and intent-solver economics
# ---------------------------------------------------------------------------
def test_f08_fee_curve_monotone_and_validated():
    fees = [m.bridge_pool_fee_bp(r) for r in ("1.5", "1.0", "0.9", "0.7", "0.5", "0.3")]
    assert fees[0] == fees[1] == Decimal(4) and fees == sorted(fees)
    assert m.bridge_pool_fee_bp("0.5") == Decimal(4) + Decimal(60) * Decimal("0.25")
    for bad in ("-0.1", "3.5", "NaN", True):
        with pytest.raises(m.FrontierInputError):
            m.bridge_pool_fee_bp(bad)


def test_f08_solver_economics_identity_and_break_even():
    proto = {"fee_bp": "10", "rebalance_bp": "2", "inventory_days": "0", "failure_prob": "0", "failure_loss_bp": "0", "dst_gas_usd": "1", "src_gas_usd": "0"}
    r = m.solver_fill_economics("10000", proto)
    assert r["net_bp_before_gas"] == 8 and r["net_usd"] == Decimal("7.00") and r["break_even_fill_usd"] == Decimal("1250.00")
    assert m.solver_fill_economics("1000", proto)["net_usd"] == Decimal("0.80") - Decimal("1.00")
    carry = m.solver_fill_economics("10000", {**proto, "inventory_days": "10"})
    assert carry["net_bp_before_gas"] < r["net_bp_before_gas"]
    dead = m.solver_fill_economics("10000", {**proto, "fee_bp": "1"})
    assert dead["break_even_fill_usd"] is None and dead["net_usd"] < 0
    with pytest.raises(m.FrontierInputError):
        m.solver_fill_economics("10000", {**proto, "failure_prob": "1.5"})
    with pytest.raises(m.FrontierInputError):
        m.solver_fill_economics(0, proto)


def test_f08_plan_respects_inventory_floor_and_ordering():
    cheap = {"fee_bp": "10", "rebalance_bp": "1", "inventory_days": "0", "failure_prob": "0", "failure_loss_bp": "0", "dst_gas_usd": "0.5", "src_gas_usd": "0"}
    opps = [{"id": "a", "protocol": cheap, "chain": "base", "fill_usd": "10000"}, {"id": "b", "protocol": cheap, "chain": "base", "fill_usd": "20000"},
            {"id": "c", "protocol": cheap, "chain": "ghost", "fill_usd": "5000"}, {"id": "d", "protocol": cheap, "chain": "base", "fill_usd": "10"}]
    plan = m.f08_plan_fills(opps, {"base": "10000"}, turnover_cap_per_day=2)
    ids = [c["id"] for c in plan["chosen"]]
    assert "c" not in ids and "d" not in ids and sum(Decimal(c["fill_usd"]) for c in plan["chosen"]) <= Decimal(20000)
    assert plan["expected_net_usd"] == sum((c["net_usd"] for c in plan["chosen"]), Decimal(0))
    assert plan == m.f08_plan_fills(list(reversed(opps)), {"base": "10000"}, turnover_cap_per_day=2)      # order of arrival does not matter
    with pytest.raises(m.FrontierInputError):
        m.f08_plan_fills(opps, {"base": "-1"})


def test_f08_imbalance_signal_follows_the_smoothed_ratio():
    low = np.full(200, 0.5)
    assert m.f08_imbalance_signal(low)[-1] == 1.0 and m.f08_imbalance_signal(np.full(200, 1.2))[-1] == 0.0
    spike = np.concatenate([np.full(100, 1.0), [0.1], np.full(50, 1.0)])
    assert m.f08_imbalance_signal(spike, halflife=12)[100] == 0.0                        # one bad print does not flip the smoothed state


# ---------------------------------------------------------------------------
# Snapshot contract, determinism, tamper rejection
# ---------------------------------------------------------------------------
def test_snapshot_contract_without_any_data(nodata):
    assert nodata["schema"] == m.SCHEMA and nodata["wave"] == "40-B" and nodata["generated_at_ms"] == NOW
    assert nodata["paper_shadow_only"] is True and nodata["live_order_capable"] is False and nodata["viewer_safe"] is True
    assert nodata["hard_lines_1_5_clean"] is True and nodata["execution_mode"] == "PAPER_SHADOW_ONLY" and nodata["offline_only"] is True
    assert [r["frontier_id"] for r in nodata["frontiers"]] == list(FIDS) and len(nodata["snapshot_sha256"]) == 64
    s = nodata["summary"]
    assert s["frontiers_total"] == 8 and s["frontiers_built"] == 8 and s["causal_proofs_passed"] == 8
    assert s["real_data_backtested_count"] == 0 and s["real_data_premise_tested_count"] == 0 and s["positive_oos_edges"] == []
    assert s["pillar_lifts_map"]["F01"] == ["P10", "P03"] and s["pillar_lifts_map"]["F07"] == ["P04"] and s["pillars_not_addressed"] == ["P11", "P12", "P14"]
    assert len(s["ranked_by_oos_edge"]) == 8 and "honest_headline" in s
    assert m.verify_missed_frontiers_snapshot(nodata)


def test_no_sharpe_is_ever_reported_without_a_real_series(nodata):
    for r in nodata["frontiers"]:
        assert r["real_data_backtested"] is False and r["verdict"]["oos_net_sharpe"] is None, r["frontier_id"]
        assert r["causal_proof"]["proof_input_origin"] in ("SYNTHETIC_FIXTURE", "REAL_DATA")
        if r["frontier_id"] in ("F01", "F02", "F03", "F04", "F06", "F07"):
            assert r["causal_proof"]["proof_input_origin"] == "SYNTHETIC_FIXTURE"
        assert r["causal_proof_passed"] is True and r["hard_lines_1_5"]["clean"] is True
    assert {r["status"] for r in nodata["frontiers"]} >= {"NO_LOCAL_M1_DATA", "NO_LOCAL_HOURLY_DATA", "NO_LOCAL_EVENT_DATA", "NO_LOCAL_BVOL_OR_SPOT_DATA"}


def test_zero_floats_and_viewer_safe_wire_format(nodata):
    raw = m.canonical_json(nodata)
    _no_floats(raw)
    assert not re.search(r"0x[0-9a-fA-F]{40}|[A-Za-z]:[\\/]|/Users/|/home/|https?://|api[_-]?key|password|BEGIN .*PRIVATE", raw, re.I)
    assert "Z:/apex" not in raw and str(BOGUS) not in raw
    assert nodata == m.build_missed_frontiers_snapshot(data_dir=BOGUS, state_dir=BOGUS, now_ms=NOW)
    assert m.build_missed_frontiers_snapshot(data_dir=BOGUS, state_dir=BOGUS, now_ms=NOW + 1)["snapshot_sha256"] != nodata["snapshot_sha256"]


def test_offline_only_never_reaches_the_network(monkeypatch):
    import urllib.request

    def boom(*a, **k):
        raise AssertionError("network used while offline_only=True")
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    doc = m.build_missed_frontiers_snapshot(data_dir=BOGUS, state_dir=BOGUS, now_ms=NOW, offline_only=True)
    assert doc["frontiers"][6]["result"]["deribit_skew_probe"]["status"] == "SKIPPED_OFFLINE_ONLY"
    online = m.build_missed_frontiers_snapshot(data_dir=BOGUS, state_dir=BOGUS, now_ms=NOW, offline_only=False)
    assert online["frontiers"][6]["result"]["deribit_skew_probe"]["status"] == "UNREACHABLE_FAIL_SOFT"     # soft failure, snapshot still verifies
    assert m.verify_missed_frontiers_snapshot(online)


def test_tamper_rejection(nodata):
    assert m.verify_missed_frontiers_snapshot(nodata)
    def mutate(fn, rehash=False):
        d = copy.deepcopy(nodata)
        fn(d)
        return _rehash(d) if rehash else d
    # content changed, hash left alone
    assert not m.verify_missed_frontiers_snapshot(mutate(lambda d: d["frontiers"][0].__setitem__("title", "x")))
    assert not m.verify_missed_frontiers_snapshot(mutate(lambda d: d["summary"].__setitem__("causal_proofs_passed", 7)))
    assert not m.verify_missed_frontiers_snapshot(mutate(lambda d: d.__setitem__("snapshot_sha256", "0" * 64)))
    assert not m.verify_missed_frontiers_snapshot(mutate(lambda d: d.pop("snapshot_sha256")))
    assert not m.verify_missed_frontiers_snapshot(mutate(lambda d: d.__setitem__("snapshot_sha256", d["snapshot_sha256"].upper())))
    # content changed AND re-hashed: the semantic checks must still refuse it
    assert not m.verify_missed_frontiers_snapshot(mutate(lambda d: d.__setitem__("live_order_capable", True), True))
    assert not m.verify_missed_frontiers_snapshot(mutate(lambda d: d.__setitem__("paper_shadow_only", False), True))
    assert not m.verify_missed_frontiers_snapshot(mutate(lambda d: d.__setitem__("viewer_safe", False), True))
    assert not m.verify_missed_frontiers_snapshot(mutate(lambda d: d.__setitem__("hard_lines_1_5_clean", False), True))
    assert not m.verify_missed_frontiers_snapshot(mutate(lambda d: d.__setitem__("schema", "apex.other.v1"), True))
    assert not m.verify_missed_frontiers_snapshot(mutate(lambda d: d["summary"].__setitem__("causal_proofs_passed", 7), True))
    assert not m.verify_missed_frontiers_snapshot(mutate(lambda d: d["summary"].__setitem__("real_data_backtested_count", 8), True))
    assert not m.verify_missed_frontiers_snapshot(mutate(lambda d: d["summary"].__setitem__("frontiers_total", 9), True))
    assert not m.verify_missed_frontiers_snapshot(mutate(lambda d: d["frontiers"][3].__setitem__("causal_proof_passed", False), True))
    assert not m.verify_missed_frontiers_snapshot(mutate(lambda d: d["frontiers"][3]["causal_proof"].__setitem__("passed", False), True))
    assert not m.verify_missed_frontiers_snapshot(mutate(lambda d: d["frontiers"].reverse(), True))
    assert not m.verify_missed_frontiers_snapshot(mutate(lambda d: d["frontiers"].pop(), True))
    assert not m.verify_missed_frontiers_snapshot(mutate(lambda d: d["frontiers"][1]["hard_lines_1_5"].__setitem__("clean", False), True))
    # wire-format violations injected and re-hashed
    assert not m.verify_missed_frontiers_snapshot(mutate(lambda d: d["frontiers"][0].__setitem__("title", "see https://evil.example/x"), True))
    assert not m.verify_missed_frontiers_snapshot(mutate(lambda d: d["frontiers"][0].__setitem__("title", "C:\\Users\\me\\key"), True))
    assert not m.verify_missed_frontiers_snapshot(mutate(lambda d: d["frontiers"][0].__setitem__("title", "0x" + "ab" * 20), True))
    bad_float = copy.deepcopy(nodata)
    bad_float["frontiers"][0]["extra"] = 1.5
    assert not m.verify_missed_frontiers_snapshot(bad_float)                                 # a float cannot even be hashed
    for junk in (None, [], "x", 3, {}, {"schema": m.SCHEMA}):
        assert m.verify_missed_frontiers_snapshot(junk) is False


def test_decimal_values_survive_a_json_round_trip(nodata):
    again = json.loads(m.canonical_json(nodata))
    assert again["summary"]["frontiers_total"] == 8 and again["snapshot_sha256"] == nodata["snapshot_sha256"]
    assert isinstance(again["frontiers"][2]["result"]["rail_assumptions"]["fx_spread_bp"], str)
    assert m.compute_snapshot_sha256(again) == nodata["snapshot_sha256"]


# ---------------------------------------------------------------------------
# Real-data smoke (runs only when the lake exists) and holdout discipline
# ---------------------------------------------------------------------------
@needs_data
def test_real_snapshot_executes_every_backtest_and_verifies(real):
    assert m.verify_missed_frontiers_snapshot(real)
    s = real["summary"]
    assert s["frontiers_total"] == 8 and s["frontiers_built"] == 8 and s["causal_proofs_passed"] == 8
    assert s["real_data_backtested_count"] == 5 and s["real_data_premise_tested_count"] == 1
    by = {r["frontier_id"]: r for r in real["frontiers"]}
    assert [f for f in FIDS if by[f]["real_data_backtested"]] == ["F01", "F02", "F04", "F06", "F07"]
    assert by["F05"]["real_data_premise_tested"] and not by["F05"]["real_data_backtested"]
    for f in ("F01", "F02", "F04", "F05", "F06", "F07"):
        assert by[f]["causal_proof"]["proof_input_origin"] == "REAL_DATA", f
    assert by["F04"]["result"]["variants"]["FADE_Z1"]["weekends_total"] > 300
    assert by["F02"]["result"]["variants"]["REV_maker"]["full"]["n"] > 900
    assert by["F06"]["result"]["variants"]["UNLOCK_POST_H7"]["events"] > 100
    assert by["F07"]["result"]["variants"]["CONDOR_HALF_GATED"]["full"]["n"] > 600
    assert by["F01"]["result"]["backtest"]["coins"] >= 10
    positives = [f for f in FIDS if by[f]["verdict"]["edge_status"] == "PASSES_DEV_BAR_FORWARD_ONLY"]
    assert s["positive_oos_edges"] == positives
    ranked = [r["frontier_id"] for r in s["ranked_by_oos_edge"]]
    sharpes = [r["oos_net_sharpe"] for r in s["ranked_by_oos_edge"] if r["oos_net_sharpe"] is not None]
    assert sharpes == sorted(sharpes, reverse=True) and ranked[: len(sharpes)] == [r["frontier_id"] for r in s["ranked_by_oos_edge"]][: len(sharpes)]
    _no_floats(m.canonical_json(real))
    assert real == m.build_missed_frontiers_snapshot(now_ms=NOW)                           # deterministic on the same lake


@needs_data
def test_sealed_windows_are_never_read():
    for coin in ("BTC", "ETH"):
        assert m._load_hourly(DATA, coin).index.max() <= m.STUDY_END
        assert m._load_m1(DATA, coin).index.max() <= m.STUDY_END
        assert m._load_funding(DATA, coin).index.max() <= m.STUDY_END
        assert m._load_funding(DATA, coin, m.CARRY_FAMILY_END).index.max() <= m.CARRY_FAMILY_END
        assert m._daily_closes(DATA, coin).index.max() <= m.VOL_FAMILY_END.normalize()
    assert m._funding_panel(DATA).index.max() <= m.CARRY_FAMILY_END
    assert m._load_universe_daily(DATA, "BTCUSDT").index.max() <= m.CARRY_FAMILY_END
    raw_max = pd.read_parquet(DATA / "m1" / "BTC.parquet").index.max()
    assert raw_max > m.STUDY_END, "fixture sanity: the raw tape does run past the sealed boundary"


@needs_data
def test_real_proofs_catch_a_leaky_variant_of_the_same_inputs():
    f = m._load_m1(DATA, "BTC").iloc[:60_000]
    pin = {"close": f["close"].to_numpy(), "qvol": f["qvol"].to_numpy(), "tbq": f["tbq"].to_numpy()}
    mod = f.index.hour.to_numpy() * 60 + f.index.minute.to_numpy()
    anchor = np.isin(mod, m.F02_RESET_MINUTES)

    def leaky(close, qvol, tbq):
        sig = m.f02_signal(close, qvol, tbq, anchor, thr_imb=0.05, thr_z=0.5)
        return sig * np.sign(np.concatenate([close[1:], close[-1:]]) - close)         # peeks one bar ahead

    assert m.causal_proof(lambda close, qvol, tbq: m.f02_signal(close, qvol, tbq, anchor, thr_imb=0.05, thr_z=0.5), pin)["passed"]
    assert not m.causal_proof(leaky, pin)["passed"]


@needs_data
def test_f04_real_weekend_table_matches_the_calendar():
    h = m._load_hourly(DATA, "BTC")
    wk = m._weekend_rows(h.index)
    assert len(wk) > 300
    for row in wk.head(60).itertuples(index=False):
        assert row.reopen_utc.weekday() == 6 and row.close_utc.weekday() == 4
        assert h.index[row.reopen_row] == row.reopen_utc - pd.Timedelta(hours=1) and h.index[row.close_row] == row.close_utc - pd.Timedelta(hours=1)
        assert row.reopen_utc.hour in (22, 23) and row.close_utc.hour in (21, 22)


# ---------------------------------------------------------------------------
# Proposal document
# ---------------------------------------------------------------------------
def test_proposal_documents_every_frontier_and_the_honest_limits():
    text = PROPOSAL.read_text(encoding="utf-8")
    for fid in FIDS:
        assert f"`{fid}`" in text, fid
    for needle in ("Hard Lines 1", "PAPER_SHADOW_ONLY", "prefix_sha256", "P11", "P12", "P14", "2025-06-30", "2024-12-31", "NOT a registration"):
        assert needle in text, needle
    assert "HL_EDGE.md" in text and "REGISTRY_TRIALS" in text
