"""Sprint 9 reality-check fixes: verified ADL formula, evidence-to-size governor, netted_pilot_twin (OFF by default),
pilot $250k crash-flatten capacity table, and empty-universe error clarity. 100% offline / synthetic."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import adl
from apex import broad
from apex import evidence_sizing as es
from apex import hl_scoreboard as sb
from apex import stress_committee as sc
from apex.fund import netted_pilot_twin as npt
from apex.fund import paper_ideas as pi
from apex.live import mainnet as mn
from apex.trials import REGISTRY_TRIALS


# ------------------------------------------------------------------------------------------------ 1. Evidence-to-size governor
def test_evidence_sizing_shrinks_short_lucky_scoreboard_to_tiny_size():
    # Risk committee finding: 11-day lucky run with Sharpe 5.0 among 66 records must NOT get meaningful capital
    ev = es.combine_evidence([es.StageEvidence("lucky_11d", sharpe_ann=5.0, days=11, n_trials=66)])
    assert ev["shrunk_sr"] < 0.25
    sz = es.recommend_size(ev, ann_vol=0.15, hard_cap_usd=205_000.0, capacity_usd=250_000.0, fwd_days=11)
    assert sz["recommended_usd"] < 15_000.0


def test_evidence_sizing_zero_or_negative_edge_receives_zero_size():
    ev = es.combine_evidence([
        es.StageEvidence("dev", sharpe_ann=-0.99, days=638, n_trials=REGISTRY_TRIALS),
        es.StageEvidence("forward", sharpe_ann=-0.30, days=60, n_trials=1),
    ])
    assert ev["shrunk_sr"] < 0.0
    sz = es.recommend_size(ev, ann_vol=0.14, hard_cap_usd=205_000.0, capacity_usd=250_000.0, fwd_days=60)
    assert sz["recommended_share"] == 0.0
    assert sz["recommended_usd"] == 0.0
    assert sz["binding_cap"] == "zero_edge"


def test_evidence_sizing_grows_monotonically_with_clean_forward_record_and_respects_caps():
    short = es.combine_evidence([es.StageEvidence("forward", sharpe_ann=1.5, days=30, n_trials=1)])
    med = es.combine_evidence([es.StageEvidence("forward", sharpe_ann=1.5, days=180, n_trials=1)])
    long_ = es.combine_evidence([es.StageEvidence("forward", sharpe_ann=1.5, days=365, n_trials=1)])
    assert 0.0 < short["shrunk_sr"] < med["shrunk_sr"] < long_["shrunk_sr"] < 1.5

    sz_short = es.recommend_size(short, ann_vol=0.15, hard_cap_usd=205_000.0, capacity_usd=250_000.0, fwd_days=30)
    sz_med = es.recommend_size(med, ann_vol=0.15, hard_cap_usd=205_000.0, capacity_usd=250_000.0, fwd_days=180)
    sz_long = es.recommend_size(long_, ann_vol=0.15, hard_cap_usd=205_000.0, capacity_usd=250_000.0, fwd_days=365)
    assert sz_short["recommended_usd"] < sz_med["recommended_usd"] <= sz_long["recommended_usd"] <= 205_000.0

    # Capacity binding when a strong record exceeds max_share and capacity < hard_cap
    strong = es.combine_evidence([es.StageEvidence("forward", sharpe_ann=2.0, days=730, n_trials=1)])
    sz_cap = es.recommend_size(strong, ann_vol=0.15, hard_cap_usd=500_000.0, capacity_usd=250_000.0, fwd_days=730)
    assert sz_cap["recommended_usd"] == pytest.approx(250_000.0)
    assert sz_cap["binding_cap"] == "capacity"


def test_evidence_sizing_daily_screen_formats_one_screen_table(tmp_path):
    idx = pd.date_range("2026-11-01", periods=20, freq="D")
    p = tmp_path / "state/fund/hl_shadow/full_stack_b_daily.parquet"
    p.parent.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(7)
    pd.DataFrame({"net": rng.normal(0.001, 0.005, 20)}, index=idx).to_parquet(p)

    rows = es.daily_screen(root=tmp_path, hard_cap_usd=205_000.0, capacity_usd=250_000.0)
    assert len(rows) == len(es.DEFAULT_CANDIDATES)
    text = es.format_screen(rows, hard_cap_usd=205_000.0, capacity_usd=250_000.0)
    assert "pilot_twin" in text and "netted_pilot_twin" in text and "full_stack_b" in text
    assert f"trials={REGISTRY_TRIALS}" in text


# ------------------------------------------------------------------------------------------------ 2. Netted pilot twin (OFF by default)
def test_netted_pilot_twin_is_off_by_default_and_uses_exact_pilot_caps(tmp_path):
    ideas = tmp_path / "ideas"
    state = tmp_path / "state"
    # OFF by default: does nothing and creates nothing
    res = npt.tick(now=pd.Timestamp("2026-11-22 10:00"), ideas=ideas, state=state)
    assert res == {"status": "off"}
    assert not state.exists()

    # Exact pilot caps match mainnet.run_kwargs, with only targets_path swapped to netted targets
    tpath = tmp_path / "stack_b_targets.json"
    tpath.write_text(json.dumps({"as_of": "2026-11-21", "carry": {"BTC": 0.2, "ETH": -0.2}}), encoding="utf-8")
    cfg = dict(mn.DEFAULTS)
    kw = npt.netted_twin_kwargs(cfg, state=state, targets=tpath)
    assert kw["targets_path"] == tpath
    assert kw["limits"].max_gross == mn.MAX_GROSS
    assert kw["limits"].max_coin == mn.MAX_COIN
    assert kw["limits"].max_turnover == mn.MAX_TURNOVER
    assert kw["hedge"] is False

    # Registered consistently in paper_ideas and hl_scoreboard
    assert "netted_pilot_twin" in pi.NAMES
    assert any(name == "netted_pilot_twin" for name, _, _ in sb.BOOKS)
    assert ("netted_pilot_twin", "../paper_ideas/netted_pilot_twin") in sb.RUNNERS


def test_netted_pilot_twin_targets_fallback(tmp_path):
    missing = tmp_path / "missing_b.json"
    fallback = tmp_path / "full_stack_n_targets.json"
    fallback.write_text("{}", encoding="utf-8")
    assert npt.targets_path(primary=missing, fallback=fallback) == fallback
    missing.write_text("{}", encoding="utf-8")
    assert npt.targets_path(primary=missing, fallback=fallback) == missing


# ------------------------------------------------------------------------------------------------ 3. Pilot $250k crash-flatten capacity in stress_committee
def test_stress_committee_computes_pilot_capacity_at_250k_crash_and_reopen():
    inputs = {
        "targets": {"as_of": "2026-11-22", "binance_sleeve_perps": {"BTC": 0.15, "ETH": -0.15, "SOL": 0.10, "ARB": -0.10}},
        "band": {},
        "fade": {},
        "fade_sunday": False,
        "throttle": 1.0,
        "modes": {c: {"mode": "cross", "delisted": False, "max_lev": 20} for c in ("BTC", "ETH", "SOL", "ARB")},
        "mainnet_builder": set(),
    }
    liq = sc.Liquidity(snaps={}, adv={"BTC": 1e9, "ETH": 5e8, "SOL": 2e8, "ARB": 5e7})
    res = sc.stress_part(inputs, liq, panels={}, preps={})
    pcap = res["pilot_capacity_crash_flatten"]
    assert "crash" in pcap and "reopen" in pcap
    for mode in ("crash", "reopen"):
        assert "250000" in pcap[mode]
        row = pcap[mode]["250000"]
        assert row["gross_usd"] > 0
        assert row["flatten_cost_pct_equity"] >= 0
    md = sc.markdown({"ran": "2026-11-22", "stress": res, "stats": {}})
    assert "Crash flatten of the mainnet pilot book" in md


# ------------------------------------------------------------------------------------------------ 4. Empty universe clear error & ADL verified URL
def test_broad_load_universe_raises_clear_error_on_empty_dir(tmp_path):
    with pytest.raises(FileNotFoundError, match="no universe parquet files"):
        broad.load_universe(cache_dir=str(tmp_path))


def test_adl_docs_url_and_formula_are_verified():
    assert adl.ADL_DOCS_URL == "https://hyperliquid.gitbook.io/hyperliquid-docs/trading/auto-deleveraging"
    assert adl.ADL_FORMULA_VERIFIED == "2026-11-22"
    # Formula check: (mark / entry) * (notional / account_value)
    assert adl.adl_priority(120.0, 100.0, 500.0, 10_000.0, upnl=83.33, side="long") == pytest.approx(1.2 * 0.05)
