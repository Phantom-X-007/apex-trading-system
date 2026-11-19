"""Lane F audit (market data, 2026-11-18): each finding fixed on fix/laneD, as a regression test. Offline, temporary state only.
The auditor's proofs are /tmp/laneF/t*.py; these are their cases, cut down. Each fails on the code before the fix."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import hl_xyz as x
from apex.fund import estate_shadow as es
from apex.fund import xyz_shadow as zs

H = pd.Timedelta(hours=1)


def write_xyz(root: Path, idx: pd.DatetimeIndex, coins=("xyz:GOLD", "xyz:SILVER"), seed=3):
    rng = np.random.default_rng(seed)
    g = 100 * np.exp(np.cumsum(rng.normal(0, 0.006, len(idx))))
    ou = np.zeros(len(idx))
    for i in range(1, len(idx)):
        ou[i] = 0.9 * ou[i - 1] + rng.normal(0, 0.01)
    for coin, px in zip(coins, (g, 0.8 * g * np.exp(ou))):
        h4 = pd.DataFrame({"o": px, "h": px, "l": px, "c": px, "v": 1e4}, index=idx)
        d1 = h4.resample("1D").agg({"o": "first", "h": "max", "l": "min", "c": "last", "v": "sum"})
        for kind, df in (("h4", h4), ("d1", d1),
                         ("funding", pd.DataFrame({"rate": 0.0, "premium": 0.0}, index=pd.date_range(idx[0], idx[-1], freq="h")))):
            p = x._file(coin, kind, root)
            p.parent.mkdir(parents=True, exist_ok=True)
            df.to_parquet(p)
    (root / "universe.json").write_text(json.dumps({"xyz": [{"name": c, "growthMode": "enabled"} for c in coins], "io": [], "para": []}))


# ------------------------------------------------------------------------------------------------ F-1
def test_a_day_is_scored_only_once_its_last_4h_bar_is_on_disk_for_every_leg(tmp_path):
    from apex.fund import statarb_shadow as ss
    full, stale = tmp_path / "full", tmp_path / "stale"
    idx = pd.date_range("2026-08-01", "2026-11-12 20:00", freq="4h")
    write_xyz(full, idx)
    cut = pd.Timestamp("2026-11-10 14:00")                                # xyz's last refresh ran mid-day on 11-10: closed bars up to then only
    for coin in ("xyz:GOLD", "xyz:SILVER"):
        for kind, n in (("h4", 4 * H), ("d1", pd.Timedelta(days=1)), ("funding", pd.Timedelta(0))):
            df = pd.read_parquet(x._file(coin, kind, full))
            q = x._file(coin, kind, stale)
            q.parent.mkdir(parents=True, exist_ok=True)
            df[df.index + n <= cut].to_parquet(q)
    (stale / "universe.json").write_text((full / "universe.json").read_text())
    ok = tmp_path / "ok"
    ok.mkdir()
    (ok / "refresh.json").write_text(json.dumps({"day": "2026-12-31", "done": [], "complete": "2026-12-31"}))   # the refresh gate alone passes
    at = pd.Timestamp("2026-11-11 02:00")
    d = x.load(at, stale)
    assert zs.bars_complete_until(d) == pd.Timestamp("2026-11-10")      # 11-10's 20:00 bar is not on disk
    ss.score(d, at, tmp_path / "st", start=pd.Timestamp("2026-11-01"), root=ok)
    stored = pd.read_parquet(tmp_path / "st" / "xa_pairs_daily.parquet")["net"]
    assert stored.index.max() < pd.Timestamp("2026-11-10")                # 11-10 waits
    later = pd.Timestamp("2026-11-12 02:00")
    ss.score(x.load(later, full), later, tmp_path / "st", start=pd.Timestamp("2026-11-01"), root=ok)
    ss.score(x.load(later, full), later, tmp_path / "truth", start=pd.Timestamp("2026-11-01"), root=ok)
    a = pd.read_parquet(tmp_path / "st" / "xa_pairs_daily.parquet")["net"]
    b = pd.read_parquet(tmp_path / "truth" / "xa_pairs_daily.parquet")["net"]
    pd.testing.assert_series_equal(a, b)                                  # no day frozen at a wrong value
    none = tmp_path / "none"
    none.mkdir()
    ss.score(x.load(later, full), later, tmp_path / "gated", start=pd.Timestamp("2026-11-01"), root=none)
    assert not len(pd.read_parquet(tmp_path / "gated" / "xa_pairs_daily.parquet")["net"])   # composes with the refresh.json gate


def test_a_stopped_market_does_not_hold_the_complete_day_back():
    idx = pd.date_range("2026-11-01", "2026-11-12 20:00", freq="4h")
    C = pd.DataFrame({"A": 1.0, "B": 1.0}, index=idx)
    C.loc[C.index > pd.Timestamp("2026-11-05"), "B"] = np.nan             # B delisted a week ago
    assert zs.bars_complete_until({"H4": C}) == pd.Timestamp("2026-11-13")
    C.loc[C.index > pd.Timestamp("2026-11-12 08:00"), "B"] = 1.0
    C.loc[C.index > pd.Timestamp("2026-11-11 12:00"), "A"] = np.nan       # A a day behind: a lagging leg, waited for
    C["B"] = 1.0
    assert zs.bars_complete_until({"H4": C}) == pd.Timestamp("2026-11-11")


# ------------------------------------------------------------------------------------------------ F-7
def test_a_long_outage_leaves_no_hole_in_the_builder_bars(tmp_path):
    first = pd.Timestamp("2026-09-01")

    def venue(now):
        def candles(c, interval, start):
            step = pd.Timedelta(interval)
            t = pd.date_range(max(first, pd.Timestamp(start, unit="ms").ceil(step)), now, freq=step)
            return pd.DataFrame({k: 100.0 for k in "ohlcv"}, index=t)

        def funding(c, start):
            t = pd.date_range(max(first, pd.Timestamp(start, unit="ms").ceil("h")), now, freq="h")
            return pd.DataFrame({"rate": 1e-5, "premium": 0.0}, index=t)
        return candles, funding
    meta = {"xyz": [{"name": "xyz:GOLD"}], "io": [], "para": []}
    for now in (pd.Timestamp("2026-11-01 01:00"), pd.Timestamp("2026-11-13 01:00")):       # 12 days off in between
        c, f = venue(now)
        assert zs.refresh(now, tmp_path, fetch_meta=lambda dex: meta[dex], candles=c, funding=f)
    d1 = pd.read_parquet(x._file("xyz:GOLD", "d1", tmp_path))
    assert not len(pd.date_range(d1.index.min(), d1.index.max(), freq="D").difference(d1.index))
    h4 = pd.read_parquet(x._file("xyz:GOLD", "h4", tmp_path))
    assert h4.index.to_series().diff().max() == pd.Timedelta(hours=4)


# ------------------------------------------------------------------------------------------------ F-3
def _lab_files(root: Path, now: pd.Timestamp):
    rng = np.random.default_rng(11)
    idx = pd.date_range(now.floor("h") - pd.Timedelta(hours=4800), now.floor("h") - H, freq="h")
    for i, c in enumerate(es.LAB_COINS):
        px = 50 * np.exp(np.cumsum((0.0004 if i % 2 else -0.0004) + rng.normal(0, 0.006, len(idx))))
        pd.DataFrame({"open": px, "high": px * 1.002, "low": px * 0.998, "close": px, "volume": 1e5}, index=idx).to_parquet(root / f"{c}_1h.parquet")


def test_one_torn_coin_file_leaves_that_coin_out_not_the_sleeve(tmp_path):
    now = pd.Timestamp("2026-11-18 04:25")
    root = tmp_path / "live_estate"
    root.mkdir()
    _lab_files(root, now)
    good, _ = es.bayes_band_extras(now, root)
    victim = root / f"{es.LAB_COINS[0]}_1h.parquet"
    raw = victim.read_bytes()
    victim.write_bytes(raw[: len(raw) // 2])                                # mid-write, or a power cut
    torn, notes = es.bayes_band_extras(now, root)
    assert set(torn) == set(good) - {es.LAB_COINS[0]} and notes
    pos = es.lab_positions(now, root)
    assert all(es.LAB_COINS[0] not in v for v in pos.values()) and any(len(v) for v in pos.values())
    df = es.refresh_hours(es.LAB_COINS[0], now, lambda body: [], root)    # the writer moves it aside and starts again
    assert df is not None and list(root.glob(f"{es.LAB_COINS[0]}_1h.parquet.bad-*"))


def test_the_writers_are_atomic_and_a_torn_cache_is_refetched(tmp_path, monkeypatch):
    from apex.fsutil import read_parquet_or_aside, write_parquet
    from apex.desk.analyst import load_cached_panel
    p = tmp_path / "a.parquet"
    write_parquet(pd.DataFrame({"x": [1.0]}), p)
    assert pd.read_parquet(p)["x"].tolist() == [1.0] and not list(tmp_path.glob(".a.parquet.*"))
    cache = tmp_path / "live_hl"
    cache.mkdir()
    idx = pd.date_range("2026-10-01", "2026-11-18 02:00", freq="h")
    for c in ("BTC", "ETH", "SOL"):
        pd.DataFrame({"close": np.linspace(100, 110, len(idx)), "volume": 1.0}, index=idx).to_parquet(cache / f"{c}_1h.parquet")
        pd.DataFrame({"rate": 1e-5}, index=idx).to_parquet(cache / f"{c}_funding.parquet")
    b = (cache / "SOL_1h.parquet").read_bytes()
    (cache / "SOL_1h.parquet").write_bytes(b[: len(b) // 3])
    P, _, _ = load_cached_panel(str(cache), now=pd.Timestamp("2026-11-18 03:06"))
    assert list(P.columns) == ["BTC", "ETH"] and P.attrs["unreadable"]   # the fund tick goes on without SOL
    notes = []
    assert read_parquet_or_aside(cache / "SOL_1h.parquet", notes) is None and notes and not (cache / "SOL_1h.parquet").exists()
    from apex.live import crypto_book as cb
    feed = cb.HyperliquidFeed(coins=["BTC", "SOL"], cache_dir=str(cache), pause=0)
    (cache / "BTC_1h.parquet").write_bytes(b"torn")
    rows = [{"t": int(t.timestamp() * 1000), "c": "100", "v": "1"} for t in pd.date_range("2026-11-17", "2026-11-18 02:00", freq="h")]

    def post(body):
        if body["type"] == "candleSnapshot":
            if body["req"]["coin"] == "SOL":
                raise ConnectionError("down")
            return rows
        return []
    monkeypatch.setattr(cb, "_post", post)
    out = feed.candles("BTC", int(pd.Timestamp("2026-11-18 03:06").timestamp() * 1000))
    assert out is not None and feed.notes                                 # moved aside, fetched again, not raised
    P, V, F = feed.panel(pd.Timestamp("2026-11-18 03:06"))                # one coin's fetch failing leaves that coin out
    assert any("SOL" in s for s in feed.skipped)


def test_dynamic_sleeve_legs_survive_one_torn_coin(tmp_path, monkeypatch):
    from apex.live import dynamic as D
    now = pd.Timestamp("2026-11-18 04:25")
    root = tmp_path / "data" / "live_estate"
    root.mkdir(parents=True)
    _lab_files(root, now)
    monkeypatch.chdir(tmp_path)
    good, _ = D.sleeve_legs(now, {"bayes_band"})
    v = root / f"{es.LAB_COINS[1]}_1h.parquet"
    v.write_bytes(v.read_bytes()[:100])
    legs, notes = D.sleeve_legs(now, {"bayes_band"})
    assert len(legs["bayes_band"]) == len(good["bayes_band"]) - (es.LAB_COINS[1] in good["bayes_band"]) > 0


# ------------------------------------------------------------------------------------------------ F-8
def _etf_files(base: Path):
    base.mkdir()
    days = pd.bdate_range("2026-01-02", "2026-10-30")
    for t in ("SPY", "GLD"):
        px = 100 + np.arange(len(days)) * 0.1
        pd.DataFrame({"open": px, "high": px, "low": px, "close": px, "volume": 1e6}, index=pd.Index(days, name="time")).to_csv(base / f"{t}_D1.csv")
    return len(days)


def _yf(n_research, through, partial_close=None):
    d = pd.bdate_range(through - pd.Timedelta(days=60), through)
    px = 100 + (np.arange(len(d)) + n_research - 41) * 0.1
    df = pd.DataFrame({"Open": px, "High": px, "Low": px, "Close": px, "Volume": 1e6}, index=pd.DatetimeIndex(d, tz="America/New_York"))
    if partial_close is not None:
        df.iloc[-1, df.columns.get_loc("Close")] = partial_close
    return df


def test_an_empty_etf_download_keeps_the_stored_closes_and_is_named(tmp_path):
    from apex.fund import macro_shadow as ms
    base, out = tmp_path / "etf", tmp_path / "etf_live"
    n = _etf_files(base)
    now = pd.Timestamp("2026-11-18 23:00")
    ms.refresh_etfs(out, base, etfs=["SPY", "GLD"], download=lambda t: _yf(n, pd.Timestamp("2026-11-17")), now=now)
    empty = pd.DataFrame(columns=pd.MultiIndex.from_tuples([(c, "GLD") for c in ("Adj Close", "Close", "High", "Low", "Open", "Volume")]))
    info: dict = {}
    last = ms.refresh_etfs(out, base, etfs=["SPY", "GLD"], download=lambda t: empty if t == "GLD" else _yf(n, pd.Timestamp("2026-11-18")),
                           now=now, info=info)
    g = pd.read_csv(out / "GLD_D1.csv", index_col=0, parse_dates=True)
    assert g.index[-1] == pd.Timestamp("2026-11-17")                      # not reverted to the research file's 10-30
    assert info["etf_lag"] == {"GLD": "2026-11-17"} and any("GLD" in f for f in info["etf_failed"])
    assert last == pd.Timestamp("2026-11-17")                             # the date every ticker has, which run() cuts the panel to


def test_a_session_still_trading_is_not_stored_as_a_close(tmp_path):
    from apex.fund import macro_shadow as ms
    base, out = tmp_path / "etf", tmp_path / "etf_live"
    n = _etf_files(base)
    mid = pd.Timestamp("2026-11-18 17:00")                                # 12:00 in New York
    ms.refresh_etfs(out, base, etfs=["SPY"], download=lambda t: _yf(n, pd.Timestamp("2026-11-18"), partial_close=95.0), now=mid)
    s = pd.read_csv(out / "SPY_D1.csv", index_col=0, parse_dates=True)
    assert s.index[-1] == pd.Timestamp("2026-11-17")
    ms.refresh_etfs(out, base, etfs=["SPY"], download=lambda t: _yf(n, pd.Timestamp("2026-11-18")), now=pd.Timestamp("2026-11-18 22:00"))
    assert pd.read_csv(out / "SPY_D1.csv", index_col=0, parse_dates=True).index[-1] == pd.Timestamp("2026-11-18")
    assert ms.session_closed(pd.Timestamp("2026-11-17"), mid) and not ms.session_closed(pd.Timestamp("2026-11-18"), mid)


# ------------------------------------------------------------------------------------------------ F-11
def test_a_bad_mid_never_opens_a_fade_leg():
    s = pd.Timestamp("2026-11-15")
    h4 = pd.date_range("2026-09-01", s + pd.Timedelta(hours=16), freq="4h")
    d1 = pd.date_range("2026-09-01", s - pd.Timedelta(days=1), freq="D")
    coins = ["xyz:GOLD", "xyz:SILVER", "xyz:NVDA"]
    rng = np.random.default_rng(1)
    C = pd.DataFrame({c: 100 * np.exp(np.cumsum(rng.normal(0, 0.004, len(h4)))) for c in coins}, index=h4)
    d = {"H4": C, "P": C.resample("1D").last().reindex(d1), "Q": pd.DataFrame(5e6, index=d1, columns=coins)}
    last = C[C.index < s + 16 * x.HOUR].iloc[-1]
    mids = pd.Series({"xyz:GOLD": float(last["xyz:GOLD"]) * 1.05, "xyz:SILVER": 0.0, "xyz:NVDA": float(last["xyz:NVDA"]) * 10})
    legs = x.fade_from_prices(d, s, mids)
    assert "xyz:SILVER" not in legs.index and "xyz:NVDA" not in legs.index
    assert set(legs.attrs["bad_mids"]) == {"xyz:SILVER", "xyz:NVDA"}


# ------------------------------------------------------------------------------------------------ F-12
def test_the_live_venue_snapshot_is_read_daily_and_kept_per_day(tmp_path, monkeypatch):
    from apex.fund import macro_shadow as ms
    research = {"taken": "research", "markets": {e: {"coin": c, "growth": True, "half_spread_bp": 1.0, "funding_ann": 0.05, "funding_n": 1,
                                                     "volume_usd": 1.0, "oi_usd": 1.0} for e, c in ms.PROXY.items()}}
    monkeypatch.setattr(ms, "market_snapshot", lambda refresh=False: research)
    coins = list(ms.PROXY.values())

    def post(body):
        dex = body.get("dex", "")
        names = [c for c in coins if c.startswith("xyz:") == (dex == "xyz")]
        return [{"universe": [{"name": c, "growthMode": "disabled"} for c in names]},
                [{"impactPxs": ["99.9", "100.1"], "midPx": "100", "dayNtlVlm": "1e6", "openInterest": "10", "markPx": "100"} for _ in names]]
    now = pd.Timestamp("2026-11-18 21:00")
    fund = {e: pd.Series(1e-4, index=pd.date_range("2026-10-01", "2026-11-17")) for e in ms.PROXY}
    snap, note = ms.live_snapshot(tmp_path, now, fund, post)
    assert snap["source"] == "live" and (tmp_path / "venue" / "2026-11-18.json").exists() and note.startswith("live")
    e = next(iter(ms.PROXY))
    assert snap["markets"][e]["growth"] is False and snap["markets"][e]["funding_ann"] == pytest.approx(1e-4 * 365)
    again, _ = ms.live_snapshot(tmp_path, now + pd.Timedelta(hours=2), fund, lambda b: pytest.fail("read twice in a day"))
    assert again == snap
    later, note = ms.live_snapshot(tmp_path, now + pd.Timedelta(days=1), fund, lambda b: (_ for _ in ()).throw(ConnectionError()))
    assert later == snap and "2026-11-18 snapshot" in note                # a failed read uses the latest stored day, and says so


# ------------------------------------------------------------------------------------------------ low
def test_a_partly_recorded_tape_hour_is_not_cached_as_complete(tmp_path):
    from apex import twin_tape as tt
    h = pd.Timestamp("2026-11-10 05:00")
    ms = lambda t: int(pd.Timestamp(t).value // 1_000_000)
    part = pd.DataFrame({"time": [ms(h + pd.Timedelta(minutes=m)) for m in range(0, 20)], "coin": "xyz:GOLD", "bid": 1.0, "ask": 1.1})
    full = pd.DataFrame({"time": [ms(h + pd.Timedelta(minutes=m)) for m in range(0, 60)], "coin": "xyz:GOLD", "bid": 1.0, "ask": 1.1})
    assert not tt.covers_hour(part, h) and tt.covers_hour(full, h)


def test_a_paxg_gap_the_venue_can_still_serve_is_fetched_again_and_holds_the_gold_record(tmp_path):
    now = pd.Timestamp("2026-11-20 12:00")
    idx = pd.date_range(now - pd.Timedelta(days=10), now - pd.Timedelta(minutes=5), freq="5min")
    held = idx[(idx < now - pd.Timedelta(days=5)) | (idx > now - pd.Timedelta(days=4))]          # a day missing five days ago
    px = 3000.0
    pd.DataFrame({"open": px, "high": px, "low": px, "close": px, "volume": 1.0}, index=held).to_parquet(tmp_path / "b.parquet")
    asked = []

    def post(body):
        asked.append(body["req"]["startTime"])
        return [{"t": int(t.timestamp() * 1000), "o": px, "h": px, "l": px, "c": px, "v": 1.0} for t in idx if t.value // 10**6 >= body["req"]["startTime"]]
    b5 = es.refresh(now, tmp_path / "b.parquet", post)
    assert asked[0] <= int((now - pd.Timedelta(days=5)).timestamp() * 1000) and not es.gold_gaps(b5, idx[0])
    assert es.gold_gaps(pd.DataFrame(index=held), idx[0])


def test_a_binance_symbol_for_another_market_is_not_used():
    import io
    import zipfile
    from apex.fund import hl_shadow as hs

    def get_for(close):
        def get(url, timeout=30):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr("k.csv", f"0,1,1,1,{close},1,0,0,0,0,0,0\n")
            return type("R", (), {"status_code": 200, "content": buf.getvalue()})()
        return get
    day = pd.Timestamp("2026-11-15")
    assert hs.same_market("BTC", 90_000.0, day, get_for(90_500.0)) is True
    assert hs.same_market("XYZ", 2.0, day, get_for(0.02)) is False        # same ticker, another market
    assert hs.same_market("BTC", 90_000.0, day, lambda u, timeout=30: type("R", (), {"status_code": 404})()) is None


# ------------------------------------------------------------------------------------------------ review of a08fbdf+3048310 (/tmp/revD2)
def _crypto_runner(tmp_path):
    from apex.live import crypto_book as cb
    n = 24 * 200
    idx = pd.date_range("2025-01-01", periods=n, freq="h")
    rng = np.random.default_rng(2)
    cols = ["BTC", "ETH", "SOL", "XRP", "DOGE", "BNB"]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.006, (n, 6)), axis=0)), index=idx, columns=cols)

    class Feed(cb.HyperliquidFeed):
        fail: set = set()

        def __init__(s):
            super().__init__(coins=cols, cache_dir=str(tmp_path / "c"), pause=0)

        def candles(s, c, now_ms):
            if c in s.fail:
                raise ConnectionError("429")
            return pd.DataFrame({"close": P[c], "volume": 1e6}, index=idx)

        def funding(s, c, now_ms):
            return pd.Series(1e-5, index=idx)

        def mids(s):
            return P.iloc[-1].to_dict()
    f = Feed()
    return f, cb.CryptoBookRunner(f, cb.PaperBook(str(tmp_path / "s"), 10_000.0, band=0.0)), idx[-1] + pd.Timedelta(hours=1, minutes=2)


def test_a_held_coin_not_read_this_hour_is_held_and_a_thin_panel_trades_nothing(tmp_path):
    f, r, now = _crypto_runner(tmp_path)
    r.cycle(now=now)
    held = dict(r.book.state.qty)
    victim = max(held, key=lambda c: abs(held[c]))
    f.fail = {victim}
    rec = r.cycle(now=now)
    assert victim not in rec["trades"] and r.book.state.qty[victim] == pytest.approx(held[victim])     # p1: not sold and rebought
    f.fail = set(f.coins[:4])
    before = dict(r.book.state.qty)
    rec = r.cycle(now=now)
    assert rec["trades"] == {} and r.book.state.qty == before and any("panel" in w for w in rec["warnings"])


def test_macro_never_stores_past_the_etf_date_and_its_faults_are_health_lines(tmp_path):
    from apex.fund import macro_shadow as ms
    from apex import hl_status
    days = pd.date_range("2026-11-05", "2026-11-24", freq="D")
    fresh = pd.DataFrame({"gross": 0.001, "fund": 0.0, "cost": 0.0, "net": 0.001, "gross_exposure": 1.0}, index=days)
    k = ms.store(tmp_path, fresh, {"taken": "s", "markets": {}}, {}, {"SPY": pd.Series(1.0, index=days)}, pd.Timestamp("2026-11-25 05:00"),
                 through=pd.Timestamp("2026-11-13"))                         # a Friday: held through Monday 11-16, no later
    assert k.index.max() == pd.Timestamp("2026-11-16")
    src = Path(hl_status.__file__).read_text(encoding="utf-8")
    assert all(f'macro.get("{key}")' in src for key in ("etf_failed", "etf_lag", "stopped_markets"))


def test_a_scorer_whose_run_failed_for_the_sleeve_is_judged_by_its_record(tmp_path):
    from apex.live import dynamic as D
    summ = tmp_path / "summary.json"
    summ.write_text(json.dumps({"ran": "2026-11-20T01:00:00", "rules": {"bayes_band": {"error": "KeyError: 'close'"}}}))
    assert pd.isna(D.scorer_ran("bayes_band", None, {"bayes_band": summ}))
    rec = pd.Series(np.random.default_rng(0).normal(0.004, 0.01, 60), index=pd.date_range("2026-09-01", periods=60))
    p = tmp_path / "rec.parquet"
    rec.to_frame("net").to_parquet(p)
    assert D.scorer_ran("bayes_band", p, {"bayes_band": summ}) == rec.index[-1]
    out = D.decide({"sleeves": {"bayes_band": {"share": 0.15}}}, pd.Timestamp("2026-11-20"), {"bayes_band": rec}, {}, pd.Series(dtype=float),
                   pd.Series(dtype=float), ran={"bayes_band": pd.NaT})
    assert out["sleeves"]["bayes_band"]["why"].startswith("stale") and out["sleeves"]["bayes_band"]["share"] < 0.15
    summ.write_text(json.dumps({"ran": "2026-11-20T01:00:00", "xs_ml_net": {"verdict": "COLLECTING"}, "ml_error": "ValueError: x"}))
    assert pd.isna(D.scorer_ran("ml", None, {"ml": summ}))
    summ.write_text(json.dumps({"ran": "2026-11-20T01:00:00", "rules": {"bayes_band": {"verdict": "COLLECTING"}}}))
    assert D.scorer_ran("bayes_band", p, {"bayes_band": summ}) == pd.Timestamp("2026-11-20 01:00")


def test_only_a_parse_error_moves_a_cache_aside_and_never_over_a_good_file(tmp_path, monkeypatch):
    import apex.fsutil as fs
    p = tmp_path / "BTC_1h.parquet"
    pd.DataFrame({"close": range(100)}, index=pd.date_range("2025-01-01", periods=100, freq="h")).to_parquet(p)
    real = pd.read_parquet

    def busy(path, *a, **k):
        raise PermissionError(13, "in use")
    monkeypatch.setattr(pd, "read_parquet", busy)
    with pytest.raises(PermissionError):                                  # p4: skipped this pass, not moved
        fs.read_parquet_or_aside(p, [])
    assert p.exists() and not list(tmp_path.glob("*.bad-*"))
    calls = []

    def once(path, *a, **k):                                              # a mid-write read that parses on the second try
        calls.append(1)
        if len(calls) == 1:
            raise ValueError("torn")
        return real(path, *a, **k)
    monkeypatch.setattr(pd, "read_parquet", once)
    assert len(fs.read_parquet_or_aside(p, [], retry_s=0)) == 100 and p.exists()
    monkeypatch.setattr(pd, "read_parquet", real)
    p.write_bytes(b"torn")
    monkeypatch.setattr(fs.os, "replace", lambda a, b: (_ for _ in ()).throw(PermissionError("no")))
    with pytest.raises(PermissionError):                                  # the move failed: raised, so no caller overwrites the file
        fs.read_parquet_or_aside(p, [], retry_s=0)


def test_cache_writes_are_fsynced_before_they_replace(tmp_path, monkeypatch):
    import apex.fsutil as fs
    synced = []
    real = fs.os.fsync
    monkeypatch.setattr(fs.os, "fsync", lambda fd: (synced.append(fd), real(fd))[1])
    fs.write_parquet(pd.DataFrame({"x": [1.0]}), tmp_path / "a.parquet")
    fs.write_csv(pd.DataFrame({"x": [1.0]}), tmp_path / "a.csv")
    assert len(synced) >= 2 and pd.read_parquet(tmp_path / "a.parquet")["x"].tolist() == [1.0]
    assert not [q for q in tmp_path.iterdir() if q.suffix == ".tmp"]


def test_a_sleeve_whose_every_coin_raised_is_a_fault_not_a_flat_book(tmp_path, monkeypatch):
    from apex.live import dynamic as D
    from apex import hl_status
    now = pd.Timestamp("2026-11-18 04:25")
    root = tmp_path / "live_estate"
    root.mkdir()
    _lab_files(root, now)
    monkeypatch.setattr(es, "bayes_band_book", lambda raw, n: (_ for _ in ()).throw(KeyError("close")))
    with pytest.raises(KeyError):
        es.bayes_band_extras(now, root)
    notes = []
    import apex.strat_lab as L
    monkeypatch.setattr(L, "simulate", lambda *a, **k: (_ for _ in ()).throw(ValueError("bad")))
    with pytest.raises(ValueError):
        es.lab_positions(now, root, notes)
    assert notes and "raised" in notes[0]
    D.empty_sleeves(now, {"bayes_band": "KeyError"}, tmp_path / "empty.json")
    assert json.loads((tmp_path / "empty.json").read_text())["sleeves"] == {"bayes_band": "KeyError"}
    assert 'empty_sleeves.json' in Path(hl_status.__file__).read_text(encoding="utf-8")


def test_the_bar_gate_reads_only_markets_a_book_can_trade():
    idx = pd.date_range("2026-11-01", "2026-11-18 20:00", freq="4h")
    H4 = pd.DataFrame({"xyz:GOLD": 1.0, "xyz:TSLA": 1.0, "para:THIN": 1.0}, index=idx)
    H4.loc[H4.index > "2026-11-17 08:00", "para:THIN"] = np.nan           # p3: a thin market silent for 36 h
    days = pd.date_range("2026-10-01", "2026-11-18")
    Q = pd.DataFrame({"xyz:GOLD": 5e6, "xyz:TSLA": 5e6, "para:THIN": 1e3}, index=days)
    assert zs.bars_complete_until({"H4": H4}) == pd.Timestamp("2026-11-17")
    assert zs.bars_complete_until({"H4": H4, "Q": Q}) == pd.Timestamp("2026-11-19")


def test_the_builder_readers_move_a_torn_file_aside_and_the_refresh_fetches_it_again(tmp_path):
    root = tmp_path / "xyz"
    idx = pd.date_range("2026-08-01", "2026-11-12 20:00", freq="4h")
    write_xyz(root, idx)
    f = x._file("xyz:GOLD", "h4", root)
    f.write_bytes(b"torn")
    d = x.load(pd.Timestamp("2026-11-13 01:00"), root)
    assert d["unreadable"] and not f.exists() and list(f.parent.glob(f"{f.name}.bad-*"))
    assert zs.moved_aside("xyz:GOLD", root)
    notes = []
    g = x._file("xyz:SILVER", "d1", root)
    g.write_bytes(b"torn")
    assert zs.stored_from(g, notes) == 0 and notes                         # moved aside and said so, not a silent 0
    meta = json.loads((root / "universe.json").read_text())
    (root / "refresh.json").write_text(json.dumps({"day": "2026-11-13", "done": ["xyz:GOLD", "xyz:SILVER"]}))
    asked = []

    def candles(c, interval, start):
        asked.append((c, interval, start))
        t = pd.date_range("2026-08-01", "2026-11-12 20:00", freq=pd.Timedelta(interval))
        return pd.DataFrame({k: 100.0 for k in "ohlcv"}, index=t)
    zs.refresh(pd.Timestamp("2026-11-13 02:00"), root, fetch_meta=lambda dex: meta[dex], candles=candles,
               funding=lambda c, s: pd.DataFrame({"rate": [0.0], "premium": [0.0]}, index=[pd.Timestamp("2026-11-12")]))
    assert ("xyz:GOLD", "4h", 0) in asked and f.exists()                   # fetched whole again the same day


def test_the_binance_identity_check_is_kept_for_a_week(tmp_path):
    from apex.fund import hl_shadow as hs
    calls = []

    def get(url, timeout=30):
        calls.append(url)
        return type("R", (), {"status_code": 404})()
    hs.checked_market("BTC", 1.0, pd.Timestamp("2026-11-10"), pd.Timestamp("2026-11-12"), tmp_path, get)
    assert len(calls) == 1                                                 # unknown: not cached
    (tmp_path / "premium").mkdir(exist_ok=True)
    (tmp_path / "premium" / "identity.json").write_text(json.dumps({"BTC": {"checked": "2026-11-10", "ok": False}}))
    assert hs.checked_market("BTC", 1.0, pd.Timestamp("2026-11-10"), pd.Timestamp("2026-11-12"), tmp_path, get) is False and len(calls) == 1
    hs.checked_market("BTC", 1.0, pd.Timestamp("2026-11-17"), pd.Timestamp("2026-11-18"), tmp_path, get)
    assert len(calls) == 2                                                 # a week on: read again
