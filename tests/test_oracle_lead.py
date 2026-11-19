import gzip

import numpy as np
import pandas as pd

from apex import oracle_lead as OL


def _book(n=4000, lag_ms=2000, seed=1):
    """A market whose quotes follow the oracle 2 s late; oracle is a random walk updated every 3 s."""
    rng = np.random.default_rng(seed)
    t_o = np.arange(0, n * 1000, 3000)
    orc = 100 * np.exp(np.cumsum(rng.normal(0, 4e-4, len(t_o))))
    t_b = np.arange(0, n * 1000, 100)
    idx = np.searchsorted(t_o, t_b - lag_ms, "right") - 1
    mid = np.where(idx >= 0, orc[np.maximum(idx, 0)], orc[0])
    bbo = pd.DataFrame({"recv_ms": t_b, "coin": "xyz:T", "bid": mid * (1 - 0.5e-4), "ask": mid * (1 + 0.5e-4)})
    ctx = pd.DataFrame({"recv_ms": t_o, "coin": "xyz:T", "oracle": orc})
    return bbo, ctx


def test_a_book_that_follows_its_oracle_late_is_scalped_and_the_other_side_loses():
    bbo, ctx = _book()
    ev = OL.events(bbo, ctx)
    tr = OL.trades(ev, bbo, 130)
    assert len(tr) > 20 and tr["pnl_bp"].mean() > 0 > tr["other_bp"].mean()
    assert OL.drift(ev, bbo)["3s"]["corr"] > 0.5


def test_a_book_that_leads_its_oracle_gives_nothing():
    bbo, ctx = _book(lag_ms=0)
    tr = OL.trades(OL.events(bbo, ctx), bbo, 130)
    assert len(tr) == 0 or tr["pnl_bp"].mean() <= 0


def test_latency_past_the_lag_takes_the_edge_and_stale_quotes_are_skipped():
    bbo, ctx = _book(lag_ms=100)
    tr = OL.trades(OL.events(bbo, ctx), bbo, 130)
    assert len(tr) == 0 or tr["pnl_bp"].mean() <= 0.5
    ev = OL.events(bbo[bbo["recv_ms"] < 10_000], ctx)
    assert ev["t"].max() <= 10_000 + OL.STALE_MS


def test_run_reads_the_recorder_files_and_calls_a_short_record_early(tmp_path, monkeypatch):
    bbo, ctx = _book(n=1500)
    d = tmp_path / "2026-11-20"
    d.mkdir()
    for kind, df in (("bbo", bbo), ("ctx", ctx)):
        with gzip.open(d / f"{kind}-00.csv.gz", "wt") as f:
            df.to_csv(f, index=False)
    monkeypatch.setattr(OL, "REPORT", tmp_path / "r.json")
    out = OL.run("dev", root=tmp_path)
    assert out["early"] and out["verdict"].startswith("early") and out["readings"]
