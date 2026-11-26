"""Stop-grid data loaders, recorder script and statistics helpers (offline fixtures, fake network)."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex.strategies import stopgrid_data as D
from apex.strategies import stopgrid_study as S
from apex.strategies.stopgrid import CostModel, GridConfig, Stream, simulate

ROOT = Path(__file__).resolve().parents[1]


def _script(name: str):
    spec = importlib.util.spec_from_file_location(f"_sg_{name}", ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


# ------------------------------------------------------------------ Binance aggTrades parsing
def test_parse_aggtrades_with_and_without_header_and_microseconds():
    fb = _script("stopgrid_fetch_binance")
    hdr = b"agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n" \
          b"2,100.5,0.1,3,3,1794000000002,true\n1,100.4,0.2,1,2,1794000000001,false\n"
    a = fb.parse_aggtrades_csv(hdr)
    assert a["ts_ms"].tolist() == [1794000000001, 1794000000002]
    assert a["px"].tolist() == [100.4, 100.5] and a["buyer_maker"].tolist() == [False, True]
    raw = b"1,100.4,0.2,1,2,1794000000001000,False\n"
    b = fb.parse_aggtrades_csv(raw)
    assert b["ts_ms"].tolist() == [1794000000001]


def test_fetch_day_verifies_checksum(tmp_path):
    import hashlib
    import io
    import zipfile

    fb = _script("stopgrid_fetch_binance")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("X-aggTrades-2026-01-01.csv", "1,10.0,1,1,1,1767225600000,true\n")
    raw = buf.getvalue()
    good = hashlib.sha256(raw).hexdigest()

    def get(url):
        return (good + "  f.zip").encode() if url.endswith(".CHECKSUM") else raw

    assert fb.fetch_day("X", "2026-01-01", tmp_path, get=get).startswith("ok")
    assert fb.fetch_day("X", "2026-01-01", tmp_path, get=get) == "cached"
    with pytest.raises(ValueError):
        fb.fetch_day("Y", "2026-01-01", tmp_path, get=lambda u: b"0" * 64 if u.endswith(".CHECKSUM") else raw)


# ------------------------------------------------------------------ HL tape helpers
def test_causal_half_spread_never_uses_a_later_or_stale_quote():
    bbo = pd.DataFrame({"ts_ms": [1_000, 5_000, 60_000], "bid": [99.0, 99.5, 100.0], "ask": [101.0, 100.5, 100.2]})
    ev = np.array([500, 1_000, 4_999, 5_000, 40_000, 60_001], np.int64)
    hs = D.causal_half_spread(ev, bbo, default_hs=0.25, max_age_ms=30_000)
    assert hs.tolist() == [0.25, 1.0, 1.0, 0.5, 0.25, pytest.approx(0.1)]


def test_trade_mid_removes_bid_ask_bounce(tmp_path):
    coin = "xyz:TEST"
    d = tmp_path / D.safe_coin(coin)
    d.mkdir()
    pd.DataFrame({"ts_ms": [1, 2, 3, 4], "px": [101.0, 99.0, 101.0, 99.0], "sz": [1.0] * 4,
                  "side": ["B", "A", "B", "A"]}).to_parquet(d / "2026-01-01_trades.parquet")
    pd.DataFrame({"ts_ms": [0], "bid": [99.0], "ask": [101.0]}).to_parquet(d / "2026-01-01_bbo.parquet")
    st = D.hl_trade_mid_stream(tmp_path, coin, ["2026-01-01"], default_hs=0.5, max_gap_ms=60_000)
    assert st.px.tolist() == [100.0] and st.hs.tolist() == [1.0]   # bouncing prints collapse to one mid


def test_fetch_hl_candles_pages_and_stops():
    calls = []

    def post(url, payload):
        calls.append(payload["req"]["startTime"])
        if len(calls) == 1:
            return [{"t": 0, "o": "1", "h": "2", "l": "0.5", "c": "1.5", "v": "3"},
                    {"t": 60_000, "o": "1.5", "h": "2", "l": "1", "c": "1.8", "v": "1"}]
        return []

    df = D.fetch_hl_candles("BTC", "1m", 0, 10**9, post=post, pause_s=0.0)
    assert df["t"].tolist() == [0, 60_000] and calls == [0, 60_001]


# ------------------------------------------------------------------ REST recorder
def test_recorder_dedupes_drops_wallets_flags_gaps_and_respects_budget(tmp_path):
    rec_mod = _script("record_hip3_tape")
    assert rec_mod.weight_per_min(2, 5.0, 10.0) == pytest.approx(288.0)
    assert rec_mod.main(["--book-every", "1", "--trades-every", "1", "--max-weight", "300"]) == 2
    polls = [
        [{"coin": "xyz:XYZ100", "side": "B", "px": "1", "sz": "1", "time": 1795600000000, "tid": 1, "users": ["0xa", "0xb"]}],
        [{"coin": "xyz:XYZ100", "side": "A", "px": "2", "sz": "1", "time": 1795600001000, "tid": 2, "users": ["0xa", "0xb"]},
         {"coin": "xyz:XYZ100", "side": "B", "px": "1", "sz": "1", "time": 1795600000000, "tid": 1, "users": ["0xa", "0xb"]}],
        [{"coin": "xyz:XYZ100", "side": "A", "px": "3", "sz": "1", "time": 1795600002000, "tid": 9, "users": ["0xa", "0xb"]}],
    ]
    book = {"coin": "xyz:XYZ100", "time": 1795600000500,
            "levels": [[{"px": "1", "sz": "2", "n": 1}], [{"px": "1.5", "sz": "3", "n": 1}]]}

    def post(payload):
        return polls.pop(0) if payload["type"] == "recentTrades" else book

    r = rec_mod.Recorder(["xyz:XYZ100"], tmp_path, post=post)
    for _ in range(3):
        r.poll_trades()
    r.poll_books()
    assert r.stats["trades"] == 3 and r.stats["gap_polls"] == 1 and r.stats["books"] == 1
    text = "".join(p.read_text() for p in (tmp_path / "trades").rglob("*.csv"))
    assert "0xa" not in text and text.count("xyz:XYZ100") == 3


# ------------------------------------------------------------------ statistics
def test_walk_forward_never_sees_the_test_day():
    # config A wins every training day and loses day 7; config B is the reverse. Day 7 must book A.
    daily_a = [1.0, 1.1, 0.9, 1.0, 1.2, 0.8, 1.0, -5.0]
    daily_b = [-1.0, -1.1, -0.9, -1.0, -1.2, -0.8, -1.0, 9.0]
    df = pd.DataFrame({"cfg": ["A", "B"], "daily": [daily_a, daily_b], "ladder_usd": [100.0, 100.0]})
    wf = S.walk_forward(df, min_train_days=7)
    assert wf["picks"] == ["A"] and wf["oos_daily_ret"] == [pytest.approx(-0.05)]


def test_dsr_and_pbo_wrappers():
    rng = np.random.default_rng(0)
    noise = rng.normal(0, 1, (400, 30))
    p = S.pbo(noise, n_splits=8)
    assert 0.0 <= p["pbo"] <= 1.0 and p["n_candidates"] == 30
    d = S.dsr(rng.normal(0.0, 0.01, 30).tolist(), n_trials=900)
    assert 0.0 <= d["dsr"] <= d["psr"] <= 1.0


def test_continuation_is_half_on_a_martingale_lattice():
    rng = np.random.default_rng(1)
    n = 200_000
    px = 100 * np.exp(np.cumsum(rng.normal(0, 1e-5, n)))
    z = {"ts": np.arange(n, dtype=np.int64) * 10, "px": px, "brk": np.zeros(n, bool)}
    row = [r for r in S.continuation_table(z, steps=(1.0,))][0]
    assert abs(row["p_continue"] - 0.5) < 4 * row["se"] + 0.01
    bounce = np.tile([100.0, 100.02], n // 2)     # pure bid-ask bounce: every move reverses
    zb = {"ts": np.arange(n, dtype=np.int64), "px": bounce, "brk": np.zeros(n, bool)}
    assert S.continuation_table(zb, steps=(1.0,))[0]["p_continue"] == 0.0


def test_config_grid_is_the_registered_size_and_paper_only():
    cfgs = S.build_configs()
    assert len(cfgs) == 567 and len({c.name for c in cfgs}) == 567
    assert sum(c.anchor_jitter_steps > 0 for c in cfgs) == 81 and sum(c.ratio == 1.0 for c in cfgs) == 243
    import apex.strategies.stopgrid as G
    for mod in (G, D, S):
        assert mod.LIVE_ORDER_CAPABLE is False and mod.PAPER_SHADOW_ONLY is True


def test_frictionless_control_scales_spread_to_zero():
    st = Stream.make("x", [0, 1000, 2000], [100.0, 101.0, 103.02], hs=0.4)
    base = dict(name="t", step_bp=100.0, n_levels=1)
    c = CostModel("z", 0.0, 0.0, lat_ms=0, tick=0.01, unit_usd=100.0, fund_interval_ms=0, hs_mult=0.0)
    assert simulate(st, GridConfig(**base), c).pnl == pytest.approx(2.0)
