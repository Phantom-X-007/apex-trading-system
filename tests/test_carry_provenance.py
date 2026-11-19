import json

import numpy as np
import pytest
import pandas as pd

from apex.fund import hl_shadow as hs


def test_each_closed_day_uses_its_own_liquidity_not_the_latest_list(tmp_path):
    idx = pd.date_range("2026-10-01", periods=12)
    v = pd.DataFrame({"OLD": [100.] * 12, "NEW": [1.] * 11 + [10000.]}, index=idx)
    mask, audit = hs.carry_universes(v, pd.Timestamp("2026-10-13"), tmp_path, count=1)
    assert mask.loc[idx[9], "OLD"]
    assert not mask.loc[idx[9], "NEW"]
    assert mask.loc[idx[-1], "NEW"]
    assert audit["reconstructed_days"] == 2
    assert audit["observed_days"] == 1


def test_later_volume_revisions_cannot_rewrite_saved_membership(tmp_path):
    idx = pd.date_range("2026-10-01", periods=12)
    v = pd.DataFrame({"OLD": 100., "NEW": 1.}, index=idx)
    a, _ = hs.carry_universes(v, pd.Timestamp("2026-10-13"), tmp_path, count=1)
    saved = {p.name: p.read_bytes() for p in (tmp_path / "carry_universes").glob("*.json")}
    v["NEW"] = 100000.
    b, _ = hs.carry_universes(v, pd.Timestamp("2026-10-14"), tmp_path, count=1)
    pd.testing.assert_frame_equal(a, b)
    assert saved == {p.name: p.read_bytes() for p in (tmp_path / "carry_universes").glob("*.json")}


def test_refresh_retains_signal_and_funding_for_coin_outside_latest_top65(tmp_path, monkeypatch):
    idx = pd.date_range("2026-10-01", periods=40)
    coins = [f"C{i:02d}" for i in range(66)]
    def candles(c, *args):
        v = np.full(40, 100. if c != "C65" else 1.)
        if c == "C65": v[-1] = 1e9
        return pd.DataFrame({"c": 10., "v": v, "h": 11., "l": 9.}, index=idx)
    monkeypatch.setattr(hs, "_candles", candles)
    monkeypatch.setattr(hs, "premium_day", lambda *a: None)
    monkeypatch.setattr(hs, "same_market", lambda *a, **k: None)          # the Binance identity check (lane F) reads the network
    called = []
    def funding(c, *args):
        called.append(c)
        return pd.DataFrame({"rate": 0.001 / 24}, index=pd.date_range(idx[0], periods=40 * 24, freq="h"))
    monkeypatch.setattr(hs, "_funding", funding)
    premium = tmp_path / "premium"
    premium.mkdir()
    hi = pd.date_range(idx[0], periods=40 * 24, freq="h")
    for c in coins:
        pd.DataFrame({"p": 0.0001}, index=hi).to_parquet(premium / f"{c}.parquet")
    d = hs.refresh_carry(pd.Timestamp("2026-11-10"), lambda b: {"universe": [{"name": c} for c in coins]}, root=tmp_path)
    assert d["signal"].loc[idx[-2], "C64"] < 0
    assert pd.isna(d["signal"].loc[idx[-2], "C65"])
    assert d["F"].loc[idx[-1], "C64"] == 0.001
    assert set(called) == set(coins)


def test_scoring_refresh_keeps_already_published_days_and_verdict_uses_them(tmp_path, monkeypatch):
    from apex import hl_pm
    idx = pd.date_range("2026-11-07", periods=3)
    h = pd.DataFrame({"spot": 1.}, index=idx)
    monkeypatch.setattr(hl_pm, "pm_hype", lambda *a, **k: (pd.Series(0., index=idx), None))
    hs.score_pm(h, pd.Series(0.001, index=idx), pd.Series(0.05, index=idx), tmp_path)
    path = tmp_path / "pm_core_10_daily.parquet"
    before = pd.read_parquet(path)
    result = hs.score_pm(h, pd.Series(-0.01, index=idx), pd.Series(0.05, index=idx), tmp_path)
    pd.testing.assert_frame_equal(before, pd.read_parquet(path))
    assert result["pm_core_10"]["total_return"] > 0


def test_interrupted_universe_write_does_not_publish_partial_json(tmp_path, monkeypatch):
    import pytest
    v = pd.DataFrame({"A": 1.}, index=pd.date_range("2026-10-01", periods=12))
    def broken(*args, **kwargs):
        args[1].write("{")
        raise OSError("interrupted")
    monkeypatch.setattr(hs.json, "dump", broken)
    with pytest.raises(OSError, match="interrupted"):
        hs.carry_universes(v, pd.Timestamp("2026-10-13"), tmp_path)
    assert not list((tmp_path / "carry_universes").glob("*.json"))


def test_missing_held_funding_is_unknown_not_a_free_zero():
    import pytest
    idx = pd.date_range("2026-11-05", periods=3)
    w = pd.DataFrame({"A": 0.1}, index=idx)
    with pytest.raises(ValueError, match="funding"):
        hs.carry_score(w, pd.DataFrame({"A": 1.}, index=idx), pd.DataFrame({"A": 1e8}, index=idx), pd.DataFrame(index=idx))


def test_daily_append_keeps_old_prefix_and_adds_only_newer_dates(tmp_path):
    idx = pd.date_range("2026-11-05", periods=4)
    path = tmp_path / "daily.parquet"
    old = pd.DataFrame({"net": [0.01, -0.02]}, index=idx[:2])
    hs.save_daily(path, old)
    revised = pd.DataFrame({"net": [0.9, 0.9, 0.03, 0.04]}, index=idx)
    result = hs.save_daily(path, revised)
    assert result["net"].tolist() == [0.01, -0.02, 0.03, 0.04]


def test_partial_funding_day_is_unavailable_and_duplicate_hours_cannot_hide_it():
    import pytest
    idx = pd.date_range("2026-11-05", periods=24, freq="h")
    partial = pd.Series(0.001, index=idx[:23])
    duplicated = pd.concat([partial, partial.iloc[:1]])
    assert pd.isna(hs.funding_daily(duplicated).iloc[0])
    assert hs.funding_daily(pd.Series(0.001, index=idx)).iloc[0] == pytest.approx(0.024)


def _world(tmp_path, monkeypatch, funding):
    idx = pd.date_range("2026-10-01", periods=40)
    coins = [f"C{i:02d}" for i in range(3)] + ["GONE"]
    def candles(c, *args):
        n = 38 if c == "GONE" else 40                            # GONE was delisted during its last priced day
        return pd.DataFrame({"c": 10., "v": 100., "h": 11., "l": 9.}, index=idx[:n])
    monkeypatch.setattr(hs, "_candles", candles)
    monkeypatch.setattr(hs, "premium_day", lambda *a: None)
    monkeypatch.setattr(hs, "same_market", lambda *a, **k: None)          # the Binance identity check (lane F) reads the network
    monkeypatch.setattr(hs, "_funding", funding)
    meta = {"universe": [{"name": c} for c in coins[:3]] + [{"name": "GONE", "isDelisted": True}]}
    (tmp_path / "d1").mkdir(exist_ok=True)
    candles("GONE").to_parquet(tmp_path / "d1" / "GONE.parquet")  # cached before the delisting
    return idx, hs.refresh_carry(pd.Timestamp("2026-11-10"), lambda b: meta, root=tmp_path)


def test_a_delisted_coins_last_day_pays_what_settled_and_raises_no_alert(tmp_path, monkeypatch):
    """Settlements stop at a delisting; a held day that can never have 24 must not stop every later daily run."""
    def funding(c, *args):
        hours = 37 * 24 + (6 if c == "GONE" else 3 * 24)
        return pd.DataFrame({"rate": 0.001 / 24}, index=pd.date_range("2026-10-01", periods=hours, freq="h"))
    idx, d = _world(tmp_path, monkeypatch, funding)
    assert d["F"].loc[idx[37], "GONE"] == pytest.approx(0.00025)
    assert d["F"].loc[idx[36], "GONE"] == pytest.approx(0.001)
    assert d["carry_provenance"]["funding_missing_latest"] == []
    w = pd.DataFrame(0.0, index=idx, columns=d["P"].columns)
    w.loc[idx[30]:idx[36], "GONE"] = 0.1
    hs.carry_score(w, d["P"], d["V"], d["F"], start=idx[30])     # no ValueError


def test_funding_resumes_from_the_cache_after_a_long_outage(tmp_path, monkeypatch):
    asked = {}
    def funding(c, start_ms, now_ms, fetch):
        asked[c] = start_ms
        return real(c, start_ms, now_ms, lambda body: [])     # the venue has nothing: no cache and an empty answer must not crash
    real = hs._funding
    (tmp_path / "funding").mkdir()
    pd.DataFrame({"rate": 0.0}, index=pd.date_range("2026-10-01", periods=10 * 24, freq="h")).to_parquet(tmp_path / "funding" / "C00.parquet")
    _world(tmp_path, monkeypatch, funding)
    assert pd.Timestamp(asked["C00"], unit="ms") <= pd.Timestamp("2026-10-11")      # not 12 days back from 2026-11-10
    assert pd.Timestamp(asked["C01"], unit="ms") <= hs.START                       # a new cache covers every scored day


def test_universe_write_falls_back_to_atomic_replace_without_hard_links(tmp_path, monkeypatch):
    """Filesystems without hard links: publish by temp file and os.replace, still never overwriting a saved day."""
    idx = pd.date_range("2026-10-01", periods=12)
    v = pd.DataFrame({"OLD": 100., "NEW": 1.}, index=idx)
    def no_links(*args, **kwargs):
        raise OSError("hard links not supported")
    monkeypatch.setattr(hs.os, "link", no_links)
    a, audit = hs.carry_universes(v, pd.Timestamp("2026-10-13"), tmp_path, count=1)
    folder = tmp_path / "carry_universes"
    saved = {p.name: p.read_bytes() for p in folder.glob("*.json")}
    assert len(saved) == 3 and audit["observed_days"] == 1 and a.loc[idx[-1], "OLD"]
    assert not list(folder.glob("*.tmp"))
    v["NEW"] = 100000.
    b, _ = hs.carry_universes(v, pd.Timestamp("2026-10-14"), tmp_path, count=1)
    pd.testing.assert_frame_equal(a.loc[:idx[-1]], b.loc[:idx[-1]])
    assert {k: (folder / k).read_bytes() for k in saved} == saved
    assert not list(folder.glob("*.tmp"))
