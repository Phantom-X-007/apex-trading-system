"""Wave 26-A verification suite (Pure Lane A):
  1. Track F #5: `apex/stop_throttle_study.py` one-shot `--open-holdout` & `HOLDOUT_OPENED_2026_11_29` lock
  2. Track F #7/#9: `apex/round_numbers_maker_study.py` pure-Decimal pre-fixed levels & adverse-selection fills
  3. Track F #2: `apex/absorb_gate.py --fresh` forward-only (`>= 2026-11-29`) runner & spell-count floor
  4. Global Holiday Closure Calendar Table: `apex/holiday_calendars_global.py` frozen 2020–2028 table & projection-to-15
"""
from __future__ import annotations

import ast
import datetime as dt
import json
from decimal import Decimal
from pathlib import Path
from typing import Dict, List

import numpy as np
import pandas as pd
import pytest

from apex import absorb_gate as ag
from apex import holiday_calendars_global as hc
from apex import holiday_fade as hf
from apex import round_numbers_maker_study as rn
from apex import stop_throttle_study as st
from apex import venue_calendar as vc
from apex.trials import REGISTRY_TRIALS

ROOT = Path(__file__).resolve().parents[1]


# ===========================================================================
# 1. Lane A Zero-Trust Safety, AST Isolation & Registry Invariants
# ===========================================================================
def test_all_wave26a_modules_carry_paper_shadow_markers():
    for mod in (st, rn, ag, hc):
        assert mod.PAPER_SHADOW_ONLY is True
        assert mod.LIVE_ORDER_CAPABLE is False
        assert mod.EXECUTION_MODE == "PAPER_SHADOW_ONLY"


@pytest.mark.parametrize(
    "rel_path",
    [
        "apex/stop_throttle_study.py",
        "apex/round_numbers_maker_study.py",
        "apex/absorb_gate.py",
        "apex/holiday_calendars_global.py",
    ],
)
def test_zero_live_or_network_imports_ast(rel_path: str):
    forbidden = {
        "apex.live", "ccxt", "web3", "eth_account", "hyperliquid",
        "requests", "urllib", "http", "socket", "subprocess", "solana",
    }
    tree = ast.parse((ROOT / rel_path).read_text(encoding="utf-8"), filename=rel_path)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = alias.name.split(".")[0]
                assert alias.name not in forbidden and root_mod not in forbidden
                assert not alias.name.startswith("apex.live")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            root_mod = mod.split(".")[0]
            assert mod not in forbidden and root_mod not in forbidden
            assert not mod.startswith("apex.live")


def test_registry_trials_imported_not_hardcoded():
    assert st.REGISTRY_TRIALS == REGISTRY_TRIALS
    assert rn.REGISTRY_TRIALS == REGISTRY_TRIALS
    assert int(REGISTRY_TRIALS) >= 320


def test_wave26a_pending_docs_record_permanent_holdout_lock_and_round_numbers_verdict():
    st_doc = (ROOT / "docs/pending/stop_throttle_regime_study.md").read_text(encoding="utf-8")
    assert st.HOLDOUT_MARKER in st_doc
    assert "HONEST HOLDOUT VERDICT:" in st_doc
    rn_doc = (ROOT / "docs/pending/round_numbers_maker_only.md").read_text(encoding="utf-8")
    assert "PAPER_SHADOW_ONLY = True" in rn_doc and "LIVE_ORDER_CAPABLE = False" in rn_doc
    assert "HONEST VERDICT:" in rn_doc


# ===========================================================================
# 2. Track F #5: stop_throttle_study.py One-Shot Holdout Opening
# ===========================================================================
def test_stop_throttle_loader_refuses_holdout_dates_when_locked(tmp_path: Path):
    with pytest.raises(st.StopThrottleValidationError) as exc:
        st.load_local_carry_trend_book(tmp_path, dev_end="2026-09-30", allow_holdout=False)
    assert exc.value.code == "HOLDOUT_LOCKED"


def test_stop_throttle_holdout_verdict_enforces_all_eight_unsoftened_checks():
    def _make_rep(
        *,
        win_bind="18.00",
        leg_fires=100,
        win_fires=10,
        leg_drag="200.00",
        win_drag="20.00",
        win_sr="1.1000",
        leg_sr="0.2000",
        win_cal="1.2000",
        leg_cal="0.1000",
        win_dd="15.00",
        ctl_dd="22.00",
        causality=True,
    ) -> dict:
        return {
            "regimes": {
                st.POLICY_LEGACY: {
                    "throttle_binding_pct": "95.00",
                    "stop_fires": leg_fires,
                    "stop_whipsaw_fee_drag_bps": leg_drag,
                    "metrics": {"sharpe": leg_sr, "calmar": leg_cal, "max_dd_pct": "20.00"},
                },
                st.POLICY_ATR4X_REGIME: {
                    "throttle_binding_pct": win_bind,
                    "stop_fires": win_fires,
                    "stop_whipsaw_fee_drag_bps": win_drag,
                    "metrics": {"sharpe": win_sr, "calmar": win_cal, "max_dd_pct": win_dd},
                },
                st.POLICY_CONTROL_NO_THROTTLE: {
                    "throttle_binding_pct": "0.00",
                    "stop_fires": win_fires,
                    "stop_whipsaw_fee_drag_bps": win_drag,
                    "metrics": {"sharpe": "1.0500", "calmar": "1.0000", "max_dd_pct": ctl_dd},
                },
            },
            "causality_proof": {"causality_invariant": causality},
        }

    ok = st.evaluate_holdout_verdict(_make_rep())
    assert ok["verdict"] == "PASS" and ok["pass"] is True and ok["passed_checks"] == 8

    # Failing ANY single check must yield FAIL (no softening!)
    fail_cases = [
        ("throttle_binding_lt_35pct", dict(win_bind="35.00")),
        ("stop_fires_reduction_ge_75pct", dict(win_fires=26)),
        ("whipsaw_fee_drag_reduction_ge_75pct", dict(win_drag="51.00")),
        ("beats_legacy_sharpe", dict(win_sr="0.5500", leg_sr="0.6000")),
        ("beats_legacy_calmar", dict(win_cal="0.1000", leg_cal="0.1500")),
        ("lower_max_dd_than_control", dict(win_dd="22.00", ctl_dd="22.00")),
        ("holdout_sharpe_ge_0_50", dict(win_sr="0.4999", leg_sr="-0.1000")),
        ("causality_prefix_sha256_invariant", dict(causality=False)),
    ]
    for check_name, kw in fail_cases:
        res = st.evaluate_holdout_verdict(_make_rep(**kw))
        assert res["verdict"] == "FAIL" and res["pass"] is False
        assert res["checks"][check_name] is False


def test_stop_throttle_one_shot_holdout_writes_marker_and_refuses_second_open(tmp_path: Path):
    doc = tmp_path / "stop_throttle_regime_study.md"
    doc.write_text("# Pre-Registration\n\nExisting dev diagnostic.\n", encoding="utf-8")

    rep = st.run_one_shot_holdout(doc_path=doc, offline_sample=True)
    assert rep["eval_period"]["holdout_locked"] is False
    assert rep["causality_proof"]["causality_invariant"] is True
    assert rep["holdout_opening"]["marker"] == st.HOLDOUT_MARKER
    assert rep["holdout_opening"]["verdict"] in ("PASS", "FAIL")

    text = doc.read_text(encoding="utf-8")
    assert st.HOLDOUT_MARKER in text
    assert "HONEST HOLDOUT VERDICT:" in text
    assert rep["snapshot_sha256"] in text

    # Second opening MUST refuse fail-closed!
    with pytest.raises(st.StopThrottleValidationError) as exc:
        st.run_one_shot_holdout(doc_path=doc, offline_sample=True)
    assert exc.value.code == "HOLDOUT_ALREADY_OPENED"


def test_stop_throttle_cli_open_holdout_offline_sample(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    doc = tmp_path / "doc.md"
    doc.write_text("# Study\n", encoding="utf-8")
    rc = st.main(["--open-holdout", "--offline-sample", "--holdout-doc", str(doc), "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["holdout_opening"]["marker"] == st.HOLDOUT_MARKER
    assert st.HOLDOUT_MARKER in doc.read_text(encoding="utf-8")


# ===========================================================================
# 3. Track F #7/#9: round_numbers_maker_study.py Pure Decimal & Adverse Fills
# ===========================================================================
def test_round_numbers_rejects_raw_floats_bools_nan_and_bad_ohlc():
    with pytest.raises(rn.RoundNumbersValidationError) as e1:
        rn.HourlyBar(ts="2025-01-01 00:00:00", open=100.0, high=Decimal("101"), low=Decimal("99"), close=Decimal("100"))  # type: ignore[arg-type]
    assert e1.value.code == "RAW_FLOAT_REJECTED"

    with pytest.raises(rn.RoundNumbersValidationError) as e2:
        rn.HourlyBar(ts="2025-01-01 00:00:00", open=True, high=Decimal("101"), low=Decimal("99"), close=Decimal("100"))  # type: ignore[arg-type]
    assert e2.value.code == "INVALID_TYPE_BOOL"

    with pytest.raises(rn.RoundNumbersValidationError):
        rn.HourlyBar(ts="2025-01-01 00:00:00", open=Decimal("NaN"), high=Decimal("101"), low=Decimal("99"), close=Decimal("100"))

    with pytest.raises(rn.RoundNumbersValidationError):
        rn.HourlyBar(ts="2025-01-01 00:00:00", open=Decimal("100"), high=Decimal("99"), low=Decimal("98"), close=Decimal("100"))

    with pytest.raises(rn.RoundNumbersValidationError):
        rn.select_post_only_quote(50000.0)  # type: ignore[arg-type]


def test_prefixed_round_levels_pure_powers_of_ten_and_uniform_spacing():
    levels = rn.PREFIXED_ROUND_LEVELS
    assert len(levels) == 14 * 35 + 1  # exponents -6..7 inclusive + 1e8
    assert list(levels) == sorted(set(levels))
    # Spot-check iconic psychological levels across 7 orders of magnitude
    for expected in (Decimal("0.1"), Decimal("1"), Decimal("100"), Decimal("2500"), Decimal("3000"), Decimal("50000"), Decimal("60000"), Decimal("100000")):
        assert expected in levels
    # Relative spacing between consecutive levels strictly in [4%, 10.1%]
    for a, b in zip(levels[:-1], levels[1:]):
        rel = (b - a) / a
        assert Decimal("0.04") <= rel <= Decimal("0.1001")
    # Midpoint control levels strictly sit between adjacent round levels
    mids = rn.PREFIXED_MIDPOINT_LEVELS
    assert len(mids) == len(levels) - 1
    for a, m, b in zip(levels[:-1], mids, levels[1:]):
        assert a < m < b and m == (a + b) / Decimal("2")
    assert len(rn.PREFIXED_ROUND_LEVELS_SHA256) == 64
    assert rn.PREFIXED_ROUND_LEVELS_SHA256 == rn.levels_sha256(rn.generate_prefixed_round_levels())


def test_select_post_only_quote_proximity_and_passive_buffer():
    # Just below 60,000 by 0.5% (50 bp in [10, 200] bp) -> fade short at 60,000
    assert rn.select_post_only_quote(Decimal("59700")) == (-1, Decimal("60000"))
    # Just above 60,000 by 0.5% -> fade long at 60,000
    assert rn.select_post_only_quote(Decimal("60300")) == (1, Decimal("60000"))
    # Too close (< 10 bp passive buffer, e.g. 59,990 is 1.67 bp away) -> no quote
    assert rn.select_post_only_quote(Decimal("59990")) is None
    # Too far (> 200 bp away, e.g. 57,500 is 4.35% below 60,000 and 4.55% above 55,000) -> no quote
    assert rn.select_post_only_quote(Decimal("57500")) is None


def test_adverse_selection_fill_model_alo_and_strict_trade_through():
    lv = Decimal("60000")
    # 1. Fade short at 60,000: bar opens AT or ABOVE 60,000 -> ALO REJECTED
    bar_gap = rn.HourlyBar("2025-01-01 01:00:00", Decimal("60000"), Decimal("60500"), Decimal("59800"), Decimal("59900"))
    ok, reason = rn.check_adverse_entry_fill(-1, lv, bar_gap)
    assert ok is False and reason == "ALO_REJECTED_OPEN_CROSSED"

    # 2. Fade short at 60,000: bar touches exact 60,000 (or 60,005 < 60,006 = +1 bp) and bounces -> UNFILLED!
    bar_touch = rn.HourlyBar("2025-01-01 01:00:00", Decimal("59700"), Decimal("60005"), Decimal("59400"), Decimal("59500"))
    ok, reason = rn.check_adverse_entry_fill(-1, lv, bar_touch)
    assert ok is False and reason == "UNFILLED_NO_TRADE_THROUGH"

    # 3. Fade short at 60,000: bar trades strictly through 60,006 (e.g. high = 60,010) -> FILLED!
    bar_through = rn.HourlyBar("2025-01-01 01:00:00", Decimal("59700"), Decimal("60010"), Decimal("59600"), Decimal("59950"))
    ok, reason = rn.check_adverse_entry_fill(-1, lv, bar_through)
    assert ok is True and reason == "FILLED_TRADE_THROUGH"

    # 4. Fade long at 60,000: open <= 60,000 -> ALO rejected; low == 59,995 -> unfilled; low == 59,990 -> filled
    bar_l_gap = rn.HourlyBar("2025-01-01 01:00:00", Decimal("59999"), Decimal("60200"), Decimal("59800"), Decimal("60100"))
    assert rn.check_adverse_entry_fill(1, lv, bar_l_gap) == (False, "ALO_REJECTED_OPEN_CROSSED")
    bar_l_touch = rn.HourlyBar("2025-01-01 01:00:00", Decimal("60300"), Decimal("60400"), Decimal("59995"), Decimal("60350"))
    assert rn.check_adverse_entry_fill(1, lv, bar_l_touch) == (False, "UNFILLED_NO_TRADE_THROUGH")
    bar_l_through = rn.HourlyBar("2025-01-01 01:00:00", Decimal("60300"), Decimal("60400"), Decimal("59990"), Decimal("60050"))
    assert rn.check_adverse_entry_fill(1, lv, bar_l_through) == (True, "FILLED_TRADE_THROUGH")


def test_round_numbers_mtm_conservation_no_same_bar_tp_and_funding_sign():
    t0 = dt.datetime(2025, 1, 1, 0, 0, 0)
    bars: List[rn.HourlyBar] = []
    # 26 calm warmup bars at ~59,500
    for i in range(26):
        ts = (t0 + dt.timedelta(hours=i)).strftime("%Y-%m-%d %H:%M:%S")
        px = Decimal("59500") + Decimal((i % 2) * 100)
        bars.append(rn.HourlyBar(ts, px, px + Decimal("50"), px - Decimal("50"), px))
    # Bar 26: approaches 60,000 (close = 59,700 -> posts fade short at 60,000 for bar 27)
    bars.append(rn.HourlyBar((t0 + dt.timedelta(hours=26)).strftime("%Y-%m-%d %H:%M:%S"), Decimal("59600"), Decimal("59750"), Decimal("59550"), Decimal("59700")))
    # Bar 27: fills short at 60,000 (high 60,100) AND drops to low 59,000 on same bar -> NO same-bar TP!
    bars.append(rn.HourlyBar((t0 + dt.timedelta(hours=27)).strftime("%Y-%m-%d %H:%M:%S"), Decimal("59700"), Decimal("60100"), Decimal("59000"), Decimal("59900")))
    # Bar 28: drops through TP = 60000 * (1 - 0.005) = 59,700 (low 59,600 < 59,694.03) -> TP_MAKER exit at 59,700!
    bars.append(rn.HourlyBar((t0 + dt.timedelta(hours=28)).strftime("%Y-%m-%d %H:%M:%S"), Decimal("59900"), Decimal("59950"), Decimal("59600"), Decimal("59650")))
    # Extra bar after exit
    bars.append(rn.HourlyBar((t0 + dt.timedelta(hours=29)).strftime("%Y-%m-%d %H:%M:%S"), Decimal("59650"), Decimal("59700"), Decimal("59600"), Decimal("59650")))

    # Funding at bar 27 (entry instant: must NOT be charged) and bar 28 (exit instant: MUST be charged)
    entry_ts = bars[27].ts
    exit_ts = bars[28].ts
    fund = {"BTC": {entry_ts: Decimal("0.0100"), exit_ts: Decimal("0.0010")}}

    ext = rn.extract_panel_trades({"BTC": bars}, funding_by_coin=fund, vol_window=20, min_vol_periods=10)
    assert ext["filled_trades"] == 1
    tr = ext["trades"][0]
    assert tr.side == -1 and tr.level == Decimal("60000")
    assert tr.primary.exit_reason == "TP_MAKER"
    assert tr.primary.hold_bars == 2  # Never exited on entry bar!
    assert tr.primary.exit_price == Decimal("59700")
    # Exact MTM conservation: sum of daily MTM == +0.0050 (50 bp short profit)
    tot_mtm = sum((v for _, v in tr.primary.mtm_by_day), Decimal("0"))
    assert abs(tot_mtm - Decimal("0.0050")) < Decimal("1e-20")
    # Short RECEIVES positive funding at exit_ts (+0.0010), ignores entry_ts (+0.0100)
    tot_fund = sum((v for _, v in tr.primary.funding_by_day), Decimal("0"))
    assert tot_fund == Decimal("0.0010")


def test_round_numbers_scenarios_breakeven_and_causality_invariance():
    ds = rn.build_offline_sample_panel(n_hours=600)
    bars = ds["bars_by_coin"]
    fund = ds["funding_by_coin"]
    vw, mvp = ds["vol_window"], ds["min_vol_periods"]

    ev = rn.evaluate_period(bars, funding_by_coin=fund, controls=30, control_seed=123, vol_window=vw, min_vol_periods=mvp)
    assert ev["filled_trades"] > 20
    assert ev["breakeven_side_bp"] is not None
    # Higher fees strictly reduce total return when turnover > 0
    r_vip = Decimal(ev["scenarios"]["vip_maker"]["total_return_pct"])
    r_mkr = Decimal(ev["scenarios"]["maker"]["total_return_pct"])
    r_dbl = Decimal(ev["scenarios"]["maker_double_cost"]["total_return_pct"])
    r_tkr = Decimal(ev["scenarios"]["taker_ref"]["total_return_pct"])
    assert r_vip > r_mkr > r_dbl > r_tkr
    assert ev["random_side_control"]["draws"] == 30

    # Verify break-even fee mathematically zeros net P&L (funding included)
    ext = rn.extract_panel_trades(bars, funding_by_coin=fund, vol_window=vw, min_vol_periods=mvp)
    days = rn._all_scored_days(bars, None)
    be = Decimal(ev["breakeven_side_bp"])
    dpnl_be, _ = rn.score_trades_daily(
        ext["trades"], days, entry_bp=be, tp_exit_bp=be, timeout_exit_bp=be, charge_funding=True,
    )
    assert abs(sum(dpnl_be.values(), Decimal("0"))) < Decimal("1e-3")

    # Strict prefix_sha256 causality proof
    cutoff = bars["BTC"][len(bars["BTC"]) // 2].ts
    proof = rn.verify_causality(bars, cutoff_ts=cutoff, funding_by_coin=fund, vol_window=vw, min_vol_periods=mvp)
    assert proof["causality_invariant"] is True
    assert proof["future_bars_mutated"] > 0
    assert proof["future_changed_something"] is True
    assert proof["prefix_sha256_original"] == proof["prefix_sha256_mutated_future"]
    assert proof["prefix_sha256_original"] == proof["prefix_sha256_truncated_future"]


def test_round_numbers_cli_offline_sample_json_deterministic(capsys: pytest.CaptureFixture[str], tmp_path: Path):
    out_fp = tmp_path / "rn.json"
    rc = rn.main(["--offline-sample", "--controls", "15", "--json", "--out", str(out_fp)])
    assert rc == 0
    o1 = json.loads(capsys.readouterr().out)
    o2 = json.loads(out_fp.read_text(encoding="utf-8"))
    assert o1 == o2
    assert o1["schema"] == rn.SCHEMA
    assert o1["paper_shadow_only"] is True and o1["live_order_capable"] is False
    assert o1["causality_proof"]["causality_invariant"] is True
    assert o1["verdict"]["verdict"] in ("PASS", "FAIL")


# ===========================================================================
# 4. Track F #2: absorb_gate.py --fresh Forward-Only (>= 2026-11-29) Runner
# ===========================================================================
def _make_absorb_universe(start: str, end: str, seed: int = 11, n: int = 40):
    idx = pd.date_range(start, end, freq="D")
    rng = np.random.default_rng(seed)
    T = len(idx)
    regime = (np.sin(np.arange(T) / 45.0) > 0.35).astype(float)
    mkt = rng.normal(-0.0025 * regime, 0.03, T)
    beta = 0.25 + 1.25 * regime
    r = beta[:, None] * mkt[:, None] + rng.normal(0, 0.03, (T, n))
    cols = [f"C{i:02d}USDT" for i in range(n)]
    P = pd.DataFrame(100 * np.exp(np.cumsum(r, axis=0)), index=idx, columns=cols)
    Q = pd.DataFrame(rng.uniform(1e6, 1e8, P.shape), index=idx, columns=cols)
    F = pd.DataFrame(rng.normal(0, 1e-4, P.shape), index=idx, columns=cols)
    return P, Q, F


def test_absorb_gate_fresh_refuses_pre_2026_11_29_start_and_historical_only_data(tmp_path: Path):
    # 1. Refuses fresh_start < 2026-11-29
    with pytest.raises(ValueError, match="REFUSED"):
        ag.run_fresh(load=lambda: _make_absorb_universe("2025-01-01", "2027-06-01"), reports=tmp_path, fresh_start="2026-11-28")

    # 2. Refuses historical-only universe ending 2026-11-28 (zero forward bars >= 2026-11-29)
    hist_only = _make_absorb_universe("2025-01-01", "2026-11-28", n=30)
    opened = tmp_path / "fresh_opened.txt"
    fwd_log = tmp_path / "fwd.json"
    with pytest.raises(ValueError, match="zero forward bars"):
        ag.run_fresh(open_holdout=True, load=lambda: hist_only, reports=tmp_path, forward_log=fwd_log, opened=opened, draws=3)
    assert not opened.exists()
    assert not fwd_log.exists()


def test_absorb_gate_fresh_never_touches_pre_2026_11_29_bars_and_writes_atomic_log(tmp_path: Path):
    P, Q, F = _make_absorb_universe("2026-01-01", "2028-06-30", seed=7, n=35)
    # Create a mutated copy where ALL pre-2026-11-29 bars are wildly altered
    P2, Q2, F2 = P.copy(), Q.copy(), F.copy()
    pre = P2.index < pd.Timestamp(ag.FRESH_START)
    P2.loc[pre] = P2.loc[pre] * 5.0
    Q2.loc[pre] = Q2.loc[pre] * 0.01
    F2.loc[pre] = 0.05

    now = pd.Timestamp("2028-07-01T00:00:00Z")
    log1 = tmp_path / "fwd1.json"
    log2 = tmp_path / "fwd2.json"
    r1 = ag.run_fresh(load=lambda: (P, Q, F), reports=tmp_path / "r1", forward_log=log1, now=now, draws=5)
    r2 = ag.run_fresh(load=lambda: (P2, Q2, F2), reports=tmp_path / "r2", forward_log=log2, now=now, draws=5)

    # Bit-for-bit identical forward metrics & causality hash -> zero pre-2026-11-29 data touched!
    assert r1["first_bar_used"] >= ag.FRESH_START
    assert r1["dropped_pre_fresh_bars"] == int(pre.sum())
    assert "development" not in r1
    assert r1["forward"] == r2["forward"]
    assert r1["causality_proof"] == r2["causality_proof"]
    assert r1["causality_proof"]["prefix_equal"] is True
    assert log1.is_file()
    assert json.loads(log1.read_text(encoding="utf-8"))["forward"] == r1["forward"]


def test_absorb_gate_fresh_spell_floor_and_one_shot_lock(tmp_path: Path):
    # Spell floor: < 8 spells MUST return TOO FEW SPELLS even if all Sharpe/DD checks pass
    ok_low, status_low = ag.passes_fresh(1.5, 0.5, 0.05, 0.20, 0.10, 0.5, 0.5, 0.8, spells=7, min_spells=8)
    assert ok_low is False and status_low == "TOO FEW SPELLS"
    ok_hi, status_hi = ag.passes_fresh(1.5, 0.5, 0.05, 0.20, 0.10, 0.5, 0.5, 0.8, spells=8, min_spells=8)
    assert ok_hi is True and status_hi == "PASS"

    # One-shot verdict opening refuses second open
    fwd_data = _make_absorb_universe("2026-11-29", "2028-01-31", seed=9, n=30)
    opened = tmp_path / "absorb_gate_fresh_opened.txt"
    rep = ag.run_fresh(open_holdout=True, load=lambda: fwd_data, reports=tmp_path, opened=opened, draws=3)
    assert rep["holdout_opened_before"] is False
    assert opened.read_text(encoding="utf-8").split() == [ag.FRESH_NAME]
    with pytest.raises(SystemExit):
        ag.run_fresh(open_holdout=True, load=lambda: fwd_data, reports=tmp_path, opened=opened, draws=3)


def test_absorb_gate_cli_fresh_and_legacy_modes_both_work(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ag, "run_fresh", lambda **kw: {"fresh": True, **kw})
    monkeypatch.setattr(ag, "run", lambda o: {"legacy_open": o})
    assert ag.main(["run"]) == {"legacy_open": False}
    assert ag.main(["run", "--open-holdout"]) == {"legacy_open": True}
    res_f = ag.main(["run", "--fresh"])
    assert res_f["fresh"] is True and res_f["open_holdout"] is False and res_f["fresh_start"] == ag.FRESH_START


# ===========================================================================
# 5. Global Holiday Closure Calendar Table (2020–2028) & Projection-to-15
# ===========================================================================
def test_holiday_table_integrity_sha256_frozen_and_2020_2028_coverage():
    integ = hc.verify_frozen_table_integrity()
    assert integ["ok"] is True, integ["violations"]
    assert integ["hash_registered"] is True
    assert integ["computed_sha256"] == hc.FROZEN_CALENDAR_TABLE_SHA256
    assert integ["computed_sha256"] == hc.calendar_table_sha256()

    # All 7 required regions and 9 exchanges present across every year 2020..2028
    assert set(hc.REGION_EXCHANGES.keys()) == {"HK", "KOREA", "INDIA", "MIDDLE_EAST", "US", "JAPAN", "EUROPE"}
    for ex in hc.EXCHANGES:
        years_present = {int(ds[:4]) for ds in hc.GLOBAL_HOLIDAY_CALENDARS[ex]}
        assert years_present == set(range(2020, 2029)), f"{ex} missing years: {set(range(2020, 2029)) - years_present}"


def test_holiday_table_aligns_with_holiday_fade_and_venue_calendar():
    for hf_k, hc_k in (("HKEX", "HKEX"), ("KRX", "KRX"), ("JPX", "TSE")):
        hf_set = set(hf.HOLIDAYS[hf_k])
        hc_sub = {d for d in hc.GLOBAL_HOLIDAY_CALENDARS[hc_k] if "2026-11-20" <= d <= "2028-01-04"}
        assert hf_set == hc_sub, f"Mismatch on {hf_k}/{hc_k}: {hf_set ^ hc_sub}"

    vc_set = {d.isoformat() for d in vc.NYSE_HOLIDAYS}
    hc_nyse = {d for d in hc.GLOBAL_HOLIDAY_CALENDARS["NYSE"] if "2026-01-01" <= d <= "2027-12-31"}
    assert vc_set == hc_nyse


def test_middle_east_trading_week_rules_tadawul_and_uae_transition():
    # Saudi Tadawul: Sunday (6) is trading day; Friday (4) & Saturday (5) are weekend
    assert hc.is_trading_weekday("TADAWUL", dt.date(2026, 3, 22)) is True   # Sunday
    assert hc.is_trading_weekday("TADAWUL", dt.date(2026, 3, 20)) is False  # Friday
    assert hc.is_trading_weekday("TADAWUL", dt.date(2026, 3, 21)) is False  # Saturday

    # UAE ADX/DFM switched from Sun-Thu to Mon-Fri on 2022-01-03
    assert hc.is_trading_weekday("UAE_ADX_DFM", dt.date(2021, 5, 16)) is True   # Sunday in 2021
    assert hc.is_trading_weekday("UAE_ADX_DFM", dt.date(2021, 5, 14)) is False  # Friday in 2021
    assert hc.is_trading_weekday("UAE_ADX_DFM", dt.date(2022, 1, 9)) is False   # Sunday in 2022
    assert hc.is_trading_weekday("UAE_ADX_DFM", dt.date(2022, 1, 7)) is True    # Friday in 2022


def test_multi_region_closure_events_deduplicates_same_reopen_day():
    events = hc.multi_region_closure_events(start_date="2026-11-29", end_date="2028-12-31")
    reopen_dates = [e["reopen_date"] for e in events]
    assert len(reopen_dates) == len(set(reopen_dates))  # Strictly 1 observation per reopen date!

    # 2027-02-10 Lunar New Year merges HKEX + KRX into ONE multi-region observation
    lny = next(e for e in events if e["reopen_date"] == "2027-02-10")
    assert set(lny["exchanges"]) == {"HKEX", "KRX"}
    assert lny["is_multi_region"] is True
    assert lny["exchange_count"] == 2

    # 2027-03-30 Easter merges HKEX + EURONEXT + XETRA into ONE observation
    easter = next(e for e in events if e["reopen_date"] == "2027-03-30")
    assert {"HKEX", "EURONEXT", "XETRA"}.issubset(set(easter["exchanges"]))
    assert easter["is_multi_region"] is True


def test_project_events_to_target_and_provisional_lunar_filter():
    proj_all = hc.project_events_to_target(min_events=15, start_date="2026-11-29", end_date="2028-12-31")
    assert proj_all["min_events"] == 15
    assert proj_all["target_reached"] is True
    assert proj_all["target_reached_date"] is not None
    assert proj_all["total_observations"] >= 15
    assert proj_all["total_exchange_closures"] > proj_all["total_observations"]  # overlap deduplication active
    assert proj_all["stratum_b_separate_observations"] > 0
    assert proj_all["calendar_table_sha256"] == hc.FROZEN_CALENDAR_TABLE_SHA256
    assert len(proj_all["snapshot_sha256"]) == 64

    # Confirmed-only filter drops provisional 2027-2028 Islamic-lunar closures
    proj_confirmed = hc.project_events_to_target(
        min_events=15, start_date="2026-11-29", end_date="2028-12-31", include_provisional_lunar=False,
    )
    assert proj_confirmed["total_observations"] < proj_all["total_observations"]
    assert all(not row["provisional_lunar"] for row in proj_confirmed["cumulative_timeline"])

    # Deterministic repeatability
    proj_again = hc.project_events_to_target(min_events=15, start_date="2026-11-29", end_date="2028-12-31")
    assert proj_again["snapshot_sha256"] == proj_all["snapshot_sha256"]
