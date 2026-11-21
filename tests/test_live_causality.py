"""The lookahead shuffling test for stack_core, the book that trades now (docs/CAUSALITY_PARITY_2026-11-20.md).

Every function that produces stack_core's live targets or weights is run through its real code twice: once on inputs that end at time t,
and once on the same inputs with every value after t changed and later rows added (prices, volume, funding, Binance premium files, the bars
on disk). Targets and weights at or before t must be bit for bit the same. The faults a live feed produces (NaN and gaps, zero volume, a
delisted coin, a coin listed mid-window, repeated timestamps, unsorted files) must neither crash a pass nor change what was known.

Two leaks/crashes were found by these tests and fixed (2026-11-20): estate_shadow.bayes_band_extras read bars that closed after its `now`
and took an unsorted file's last row for its newest (now estate_shadow.closed_hours), and hl_xyz.load raised on a repeated bar time, which
held the whole stack pass inside the weekend window. Synthetic data only: the cloud has no state/ or data/, and nothing here reads the network.
"""
from __future__ import annotations

import io
import json
import math
import os
import zipfile
from pathlib import Path
from typing import Dict, Optional

import numpy as np
import pandas as pd
import pytest

from apex import bayes_v2 as bv
from apex import hl_xyz as x
from apex.desk.risk import RiskLimits, review
from apex.fund import estate_shadow as es
from apex.fund import hl_shadow as hs
from apex.live import dynamic
from apex.live import hl_core_exec as hx
from apex.live import stack_exec as se

H = pd.Timedelta(hours=1)
DAY = pd.Timedelta(days=1)


@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path):
    """The stack runner reads margin modes and USDC rates from the venue; no test may reach it, nor a testnet switch set on this machine."""
    for k in ("APEX_STACK_TESTNET", "HL_TESTNET_ADDRESS", "HL_TESTNET_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(se, "margin_modes", lambda *a, **k: {})
    monkeypatch.setattr(se, "usdc_rates", lambda *a, **k: {})
    monkeypatch.setattr(se, "LOCK", tmp_path / ".lock")


# ------------------------------------------------------------------------------------------------ comparison helpers
def same(a, b) -> bool:
    """Bit for bit: every float compared by its exact repr, so the last bit, -0.0 and NaN all count."""
    return json.dumps(a, sort_keys=True, default=repr) == json.dumps(b, sort_keys=True, default=repr)


def assert_bits(a, b) -> None:
    """Two frames or series with the same labels and bit-identical values (NaN where both are NaN)."""
    assert a.index.equals(b.index)
    if isinstance(a, pd.DataFrame):
        assert list(a.columns) == list(b.columns)
    u, v = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
    nan = np.isnan(u)
    assert np.array_equal(nan, np.isnan(v))
    assert np.array_equal(u[~nan].view(np.int64), v[~nan].view(np.int64))


def hourly(start, end, seed: int, drift: float = 0.0002, vol: float = 0.01) -> pd.DataFrame:
    """Closed 1-hour OHLCV bars, indexed by their open, as estate_shadow.refresh_hours stores them. Prices and volume come from streams
    of their own, so two calls with the same start and seed agree on every bar they share, whatever their ends."""
    idx = pd.date_range(start, end, freq="h")
    c = 100.0 * np.exp(np.cumsum(np.random.default_rng(seed).normal(drift, vol, len(idx))))
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) * 1.003, "low": np.minimum(o, c) * 0.997, "close": c,
                         "volume": np.random.default_rng(seed + 100_000).uniform(1e3, 1e4, len(idx))}, index=idx)


def scramble(df: pd.DataFrame, after: pd.Timestamp, seed: int, cols=None, extra_rows: int = 48, freq: str = "h") -> pd.DataFrame:
    """Every row whose index is >= after rescaled at random (a tenth of them NaN), and extra_rows new rows appended past the end."""
    r = np.random.default_rng(seed)
    out = df.copy()
    if extra_rows:
        more = pd.date_range(out.index[-1] + pd.tseries.frequencies.to_offset(freq), periods=extra_rows, freq=freq)
        out = pd.concat([out, out.iloc[-extra_rows:].set_axis(more)])
    m = out.index >= after
    for c in (cols or list(out.columns)):
        v = out.loc[m, c].to_numpy(float) * r.uniform(0.3, 3.0, m.sum())
        v[r.random(m.sum()) < 0.1] = np.nan
        out.loc[m, c] = v
    return out


# ================================================================================================ 1. carry: hl_core's targets
def carry_panel(n: int = 40, days: int = 160, seed: int = 3):
    idx = pd.date_range("2026-05-04", periods=days, freq="D")                # a Monday
    cols = [f"C{i:02d}" for i in range(n)]
    r = np.random.default_rng(seed)
    P = pd.DataFrame(10 * np.exp(np.cumsum(r.normal(0, 1, (days, n)) * r.uniform(0.02, 0.06, n), axis=0)), index=idx, columns=cols)
    V = pd.DataFrame(r.uniform(3e5, 5e7, (days, n)), index=idx, columns=cols)
    S = pd.DataFrame(r.normal(0, 1e-3, (days, n)), index=idx, columns=cols)
    return P, V, S


@pytest.mark.parametrize("cut", [60, 98, 99, 150])                         # a Monday, a Sunday, a Monday, a Saturday near the end
def test_carry_weights_up_to_t_ignore_every_later_price_volume_signal_and_listing(cut):
    P, V, S = carry_panel()
    t = P.index[cut]
    base = hs.carry_weights(S, P, V)
    P2, V2, S2 = (scramble(f, t + DAY, k, extra_rows=0, freq="D") for k, f in enumerate((P, V, S)))
    for f in (P2, V2, S2):                                                    # a coin delisted after t, one listed after t
        f.loc[f.index > t, "C07"] = np.nan
        f["NEW"] = np.where(f.index > t, f["C01"].to_numpy(), np.nan)
    w = hs.carry_weights(S2, P2, V2)
    assert_bits(base.loc[:t], w.loc[:t, base.columns])
    assert (w.loc[:t, "NEW"] == 0).all()
    assert base.loc[:t].abs().sum(axis=1).iloc[-1] > 0                       # the book holds something at t: the test is not vacuous


def test_carry_vol_scale_for_the_coming_day_reads_only_the_record_before_it():
    r = np.random.default_rng(4)
    idx = pd.date_range(hs.START - 10 * DAY, periods=80, freq="D")
    raw = pd.Series(r.normal(2e-4, 3e-3, len(idx)), index=idx)
    t = idx[60]
    a = hs.sleeve_scale(raw)
    b = hs.sleeve_scale(scramble(raw.to_frame("n"), t + DAY, 1, extra_rows=5, freq="D")["n"].fillna(0.0))
    assert_bits(a.loc[:t], b.loc[:t])
    nxt = lambda s: float(hs.sleeve_scale(pd.concat([s, pd.Series([0.0], index=[s.index[-1] + DAY])])).iloc[-1])   # as hl_shadow.run
    live = raw.loc[:t]
    assert nxt(live) == float(hs.sleeve_scale(pd.concat([live, pd.Series([9.9], index=[t + DAY])])).iloc[-1])     # the coming day's own value is unused


class CarryVenue:
    """Hyperliquid's info API and Binance's public archive for refresh_carry, from a synthetic world. future=True: everything stamped after
    the decision (the as-of day's close, today 00:00 UTC) is changed and later rows are served even past the request's end, as a replay or a
    misbehaving source would. The Binance premium file for the as-of day itself is changed too: it is published during today, after the close."""

    def __init__(self, now: pd.Timestamp, seed: int = 11, future: bool = False, n: int = 24, edge: bool = False, messy: bool = False,
                 drop_newest: Optional[str] = None):
        self.now, self.future, self.messy, self.drop_newest = now, future, messy, drop_newest
        self.today = now.floor("D")
        self.as_of = self.today - DAY
        self.coins = [f"C{i:02d}" for i in range(n)]
        days = pd.date_range("2026-06-01", self.today + 2 * DAY, freq="D")      # always the whole span, then cut: both worlds draw alike
        self.candles: Dict[str, pd.DataFrame] = {}
        for i, c in enumerate(self.coins + (["GONE", "NEWB", "ZERO", "GAPPY"] if edge else [])):
            r = np.random.default_rng(seed * 1000 + i)
            px = 10 * np.exp(np.cumsum(r.normal(0, 0.03 + 0.001 * i, len(days))))
            d = pd.DataFrame({"c": px, "v": r.uniform(5e5, 5e6, len(days)), "h": px * 1.02, "l": px * 0.98}, index=days)
            if not future:
                d = d[d.index <= self.today]
            if c == "GONE":
                d = d[d.index <= self.as_of - 3 * DAY]
            elif c == "NEWB":
                d = d[d.index >= self.as_of - 6 * DAY]
            elif c == "ZERO":
                d["v"] = 0.0
            elif c == "GAPPY":
                d = d.drop(pd.DatetimeIndex(["2026-10-20", "2026-10-21"]))
            if c == drop_newest:
                d = d.drop(self.as_of)
            if future:
                d.loc[d.index >= self.today, ["c", "h", "l"]] *= 2.5
            self.candles[c] = d
        self.listed = [c for c in self.candles if c != "GONE"]
        hrs = pd.date_range("2026-06-01", self.now + 2 * DAY, freq="h")
        self.funding = {c: pd.Series(np.random.default_rng(seed * 2000 + i).normal(1e-5, 2e-5, len(hrs)), index=hrs) for i, c in enumerate(self.candles)}
        if future:
            for s in self.funding.values():
                s[s.index >= self.today] = 0.01
        else:
            self.funding = {c: s[s.index <= now] for c, s in self.funding.items()}
        prem = pd.date_range("2026-06-01", self.today + 23 * H, freq="h")
        self.premium = {c: pd.Series(np.random.default_rng(seed * 3000 + i).normal((i - n / 2) * 3e-4, 1e-4, len(prem)), index=prem)
                        for i, c in enumerate(self.candles)}
        if future:
            for s in self.premium.values():
                s[s.index >= self.as_of] = -s[s.index >= self.as_of] * 50.0

    def seed_cache(self, root: Path) -> None:
        """Binance's premium history cached up to the day before the as-of day, as earlier runs leave it."""
        (root / "premium").mkdir(parents=True, exist_ok=True)
        for c, s in self.premium.items():
            s[s.index < self.as_of].to_frame("p").to_parquet(root / "premium" / f"{c}.parquet")
        (root / "d1").mkdir(parents=True, exist_ok=True)
        self.candles.get("GONE", pd.DataFrame()).to_parquet(root / "d1" / "GONE.parquet") if "GONE" in self.candles else None

    def _rows(self, rows: list) -> list:
        return (rows[::-1] + rows[: len(rows) // 3]) if self.messy else rows      # reversed, a third of them sent twice

    def fetch(self, body: dict):
        kind = body["type"]
        if kind == "meta":
            return {"universe": [{"name": c} for c in self.listed] + ([{"name": "GONE", "isDelisted": True}] if "GONE" in self.candles else [])}
        if kind == "candleSnapshot":
            q = body["req"]
            d = self.candles[q["coin"]]
            ms = _ms(d.index)
            keep = (ms >= q["startTime"]) & ((ms <= q["endTime"]) | self.future)
            return self._rows([{"t": int(t), "c": float(r.c), "v": float(r.v), "h": float(r.h), "l": float(r.l)} for t, r in zip(ms[keep], d[keep].itertuples())])
        if kind == "fundingHistory":
            s = self.funding[body["coin"]]
            ms = _ms(s.index)
            keep = (ms >= body["startTime"]) & ((ms <= body["endTime"]) | self.future)
            rows = [{"time": int(t), "fundingRate": str(v)} for t, v in zip(ms[keep], s[keep])][:500]
            return self._rows(rows) if len(rows) < 500 else rows
        raise KeyError(kind)

    def get(self, url: str, timeout: float = 30):
        class R:
            status_code, content = 404, b""
        r = R()
        if "/premiumIndexKlines/" in url:
            sym = url.split("/premiumIndexKlines/")[1].split("/")[0]
            coin = sym[:-4]
            day = pd.Timestamp(url.rsplit("-1h-", 1)[1][:-4])
            s = self.premium.get(coin)
            if s is None:
                return r
            s = s[(s.index >= day) & (s.index < day + DAY)]
            lines = [f"{int(t)},{float(v)!r}" for t, v in zip(_ms(s.index), s.to_numpy())]
            if self.messy:
                lines = lines[::-1] + lines[:5]
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr("p.csv", "open_time,close\n" + "\n".join(lines) + "\n")
            r.status_code, r.content = 200, buf.getvalue()
        return r


def _ms(idx) -> np.ndarray:
    """Epoch milliseconds, whatever unit the index is stored in (pandas 3 keeps microseconds)."""
    return np.asarray((pd.DatetimeIndex(idx) - pd.Timestamp("1970-01-01")) // pd.Timedelta(milliseconds=1), dtype=np.int64)


def _peripheral_books(monkeypatch, days: pd.DatetimeIndex) -> None:
    """hl_shadow.run's other books (pairs, rotation, ML, unlocks...) read research files the cloud does not have and write nothing the
    carry targets read: they are replaced by flat records. The carry path (refresh_carry, carry_weights, carry_score, sleeve_scale,
    core_targets, save_targets) runs as it does live."""
    hype = pd.DataFrame({"spot": 30.0, "perp": 30.0, "usd": 1e8, "h": 31.0, "l": 29.0}, index=days)
    hype.attrs["funding"] = pd.Series(1e-5, index=pd.date_range(days[0], days[-1] + 23 * H, freq="h"))
    monkeypatch.setattr(hs, "refresh_pairs", lambda *a, **k: {"HYPE": hype})
    monkeypatch.setattr(hs, "fixed_with_margin", lambda data, coins, **k: (pd.Series(1e-4, index=days), 0, {}))
    monkeypatch.setattr(hs, "rotation_book", lambda data, **k: (pd.Series(1e-4, index=days), 0, pd.DataFrame()))
    for name in ("score_multi", "score_pm", "score_stagger", "score_net_more", "score_net", "score_unlock", "score_ml", "funding_watch"):
        monkeypatch.setattr(hs, name, lambda *a, **k: {})
    monkeypatch.setattr(hs, "record_borrow", lambda *a, **k: pd.Series(0.05, index=days))


def write_core_targets(root: Path, venue: CarryVenue, monkeypatch) -> dict:
    """hl_shadow.run, the writer of hl_core_targets.json, in a folder of its own; returns the file it wrote."""
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(root)
    _peripheral_books(monkeypatch, pd.date_range("2026-06-01", venue.as_of, freq="D"))
    venue.seed_cache(root / hs.LIVE)
    hs.run(state=root / "shadow", now=venue.now, fetch=venue.fetch, get=venue.get)
    return json.loads((root / "shadow" / "hl_core_targets.json").read_text(encoding="utf-8"))


NOW_CARRY = pd.Timestamp("2026-11-17 13:00")        # a Tuesday: the as-of day is Monday, when the weekly book is set


def test_the_carry_targets_file_ignores_todays_bars_later_funding_and_the_as_of_days_own_premium(tmp_path, monkeypatch):
    a = write_core_targets(tmp_path / "a", CarryVenue(NOW_CARRY), monkeypatch)
    b = write_core_targets(tmp_path / "b", CarryVenue(NOW_CARRY, future=True), monkeypatch)
    assert a["as_of"] == "2026-11-16" and len(a["binance_sleeve_perps"]) >= 10    # the book is set on the Monday and is not empty
    assert same(a, b)
    ra, rb = (pd.read_parquet(tmp_path / k / "shadow" / "carry_daily.parquet") for k in "ab")
    assert_bits(ra, rb)                                                       # the scored record, which sets the vol scale, too


def test_the_carry_writer_reads_repeated_and_unsorted_venue_rows_as_the_clean_ones(tmp_path, monkeypatch):
    a = write_core_targets(tmp_path / "a", CarryVenue(NOW_CARRY), monkeypatch)
    b = write_core_targets(tmp_path / "b", CarryVenue(NOW_CARRY, messy=True), monkeypatch)
    assert same(a, b)


def test_the_carry_writer_survives_a_delisted_a_new_a_dead_and_a_gappy_coin(tmp_path, monkeypatch):
    t = write_core_targets(tmp_path / "e", CarryVenue(NOW_CARRY, edge=True), monkeypatch)
    w = t["binance_sleeve_perps"]
    assert all(math.isfinite(v) for v in w.values()) and len(w) >= 10
    assert not {"GONE", "NEWB", "ZERO"} & set(w)                              # delisted, 7 days old, no volume: never in the book


def test_a_held_listed_coin_with_no_newest_bar_holds_the_targets_file_back(tmp_path, monkeypatch):
    """A one-coin fetch gap on the newest day is not read as an exit: carry_score raises, the day is held back, and the runner keeps the
    previous file (which goes stale after 48 h, when the Risk Officer holds the book)."""
    root = tmp_path / "g"
    first = write_core_targets(root, CarryVenue(NOW_CARRY - DAY), monkeypatch)
    held = max(first["binance_sleeve_perps"], key=lambda c: abs(first["binance_sleeve_perps"][c]))
    before = (root / "shadow" / "hl_core_targets.json").read_bytes()
    with pytest.raises(ValueError, match="newest price missing"):
        write_core_targets(root, CarryVenue(NOW_CARRY, drop_newest=held), monkeypatch)
    assert (root / "shadow" / "hl_core_targets.json").read_bytes() == before


# ================================================================================================ 2. bayes_band at 0.25
@pytest.mark.parametrize("t", [pd.Timestamp("2026-10-20 13:00"), pd.Timestamp("2026-10-21 16:00"), pd.Timestamp("2026-11-02 03:00")])
def test_bayes_band_weights_decided_by_t_ignore_every_later_bar(t):
    raw = hourly("2026-05-01", "2026-11-10 23:00", seed=21)
    late = scramble(raw, t, seed=5, extra_rows=0)
    for n in es.BAYES_BAND_LENGTHS:
        d1, w1 = es.bayes_band_book(raw, n)
        d2, w2 = es.bayes_band_book(late, n)
        known = w1.index[w1.index + 4 * H <= t]                                # decided at a 4-hour close at or before t
        assert len(known) > 900 and w1.loc[known].abs().sum() > 0
        assert_bits(w1.loc[known], w2.loc[known])
        assert_bits(d1.loc[known], d2.loc[known])


def _bars_root(root: Path, frames: Dict[str, pd.DataFrame]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for c, f in frames.items():
        f.to_parquet(root / f"{c}_1h.parquet")
    return root


BAND_COINS = ("BTC", "ETH", "SOL")
NOW_BAND = pd.Timestamp("2026-11-16 12:20")          # 20 minutes after a 4-hour close


def _band_world(now: pd.Timestamp = NOW_BAND) -> Dict[str, pd.DataFrame]:
    return {c: (b := hourly("2026-05-01", now.floor("h") - H, seed=31 + i, drift=0.0004 * (1 - i)))[b.index + H <= now] for i, c in enumerate(BAND_COINS)}


def test_bayes_band_extras_at_now_ignores_bars_that_closed_after_now(tmp_path):
    """The leak this audit found: a refresh landing mid-pass, or a replay, left bars on disk that closed after the pass's now, and the
    weight read them (fixed 2026-11-20, estate_shadow.closed_hours)."""
    clean = _band_world()
    a = es.bayes_band_extras(NOW_BAND, root=_bars_root(tmp_path / "a", clean), weight=se.CORE_BAND_WEIGHT, coins=BAND_COINS)
    for k, gap in enumerate((pd.Timedelta(minutes=40), 4 * H, 5 * DAY)):         # one bar closing at 13:00; the next 4-hour bin; days on
        later = {c: scramble(hourly("2026-05-01", NOW_BAND + gap, seed=31 + i, drift=0.0004 * (1 - i)), NOW_BAND - 20 * pd.Timedelta(minutes=1),
                             seed=k, extra_rows=0) for i, c in enumerate(BAND_COINS)}
        b = es.bayes_band_extras(NOW_BAND, root=_bars_root(tmp_path / f"b{k}", later), weight=se.CORE_BAND_WEIGHT, coins=BAND_COINS)
        assert same(a, b)
    assert a[0] and all(abs(v) <= se.CORE_BAND_WEIGHT * bv.MAX_W / len(es.LAB_COINS) + 1e-12 for v in a[0].values())


def test_bayes_band_extras_reads_unsorted_and_repeated_rows_as_the_writer_would(tmp_path):
    clean = _band_world()
    a = es.bayes_band_extras(NOW_BAND, root=_bars_root(tmp_path / "a", clean), weight=0.25, coins=BAND_COINS)
    shuffled = {c: f.sample(frac=1.0, random_state=7) for c, f in clean.items()}
    assert same(a, es.bayes_band_extras(NOW_BAND, root=_bars_root(tmp_path / "u", shuffled), weight=0.25, coins=BAND_COINS))
    # a repeated block: refresh_hours keeps the last write of an hour, so the file with the repeat must read as the one with that write
    rewrite = {c: f.iloc[-300:-200].assign(close=f["close"].iloc[-300:-200] * 1.07) for c, f in clean.items()}
    repeated = {c: pd.concat([clean[c], rewrite[c]]) for c in clean}
    kept = {c: pd.concat([clean[c], rewrite[c]]).pipe(lambda f: f[~f.index.duplicated(keep="last")].sort_index()) for c in clean}
    assert same(es.bayes_band_extras(NOW_BAND, root=_bars_root(tmp_path / "r", repeated), weight=0.25, coins=BAND_COINS),
                es.bayes_band_extras(NOW_BAND, root=_bars_root(tmp_path / "k", kept), weight=0.25, coins=BAND_COINS))


def test_bayes_band_extras_survives_nan_gaps_zero_volume_a_delisted_and_a_new_coin(tmp_path):
    w = _band_world()
    btc = w["BTC"].copy()
    btc.iloc[-500:-495, :4] = np.nan                                         # five hours with no price
    btc = btc.drop(btc.index[-900:-893])                                     # seven hours missing inside a 4-hour bin and across one
    eth = w["ETH"].assign(volume=0.0)                                        # no volume at all: every VWMA vote is NaN
    sol = w["SOL"][w["SOL"].index + H <= NOW_BAND - 5 * H]                   # delisted: its bars stop five hours before now
    frames = {"BTC": btc, "ETH": eth, "SOL": sol, "AVAX": hourly(NOW_BAND - 12 * DAY, NOW_BAND - 2 * H, seed=4)}    # listed 12 days ago
    out, notes = es.bayes_band_extras(NOW_BAND, root=_bars_root(tmp_path, frames), weight=0.25, coins=("BTC", "ETH", "SOL", "AVAX"))
    assert all(math.isfinite(v) for v in out.values())
    assert "SOL" not in out and any("without fresh bars" in n for n in notes)
    # a coin with a weight can only hold what its fixed slot allows: at most 0.25 / 20 x the 2x vol cap
    assert all(abs(v) <= 0.25 / 20 * bv.MAX_W + 1e-12 for v in out.values())
    allstale, n2 = es.bayes_band_extras(NOW_BAND + 10 * DAY, root=tmp_path, weight=0.25, coins=("BTC", "ETH"))
    assert allstale == {} and n2


# ================================================================================================ 3. the weekend fade
XYZ = tuple(f"xyz:M{i}" for i in range(6))
SUNDAY = pd.Timestamp("2026-11-15")
ENTRY = SUNDAY + 20 * H + pd.Timedelta(minutes=10)


def xyz_root(root: Path, now: pd.Timestamp, future: bool = False, extra: Optional[Dict[str, dict]] = None) -> Path:
    """data/hl/xyz as xyz_shadow.refresh leaves it: universe.json, d1, h4 and funding. future=True: rows after now changed and more added.
    extra: {market: {"delisted", "zero_volume", "since", "dup", "unsorted"}} for the edge cases."""
    for k in ("d1", "h4", "funding"):
        (root / k).mkdir(parents=True, exist_ok=True)
    extra = extra or {}
    names = list(XYZ) + list(extra)
    (root / "universe.json").write_text(json.dumps({"xyz": [{"name": c, "growthMode": "enabled", **({"isDelisted": True} if extra.get(c, {}).get("delisted") else {})}
                                                            for c in names], "io": [], "para": []}), encoding="utf-8")
    end = now + 3 * DAY
    for i, c in enumerate(names):
        r = np.random.default_rng(200 + i)
        e = extra.get(c, {})
        di = pd.date_range("2026-08-01", end, freq="D")
        px = 100 * np.exp(np.cumsum(r.normal(0, 0.01, len(di))))
        d = pd.DataFrame({"c": px, "v": 0.0 if e.get("zero_volume") else 5e4, "h": px * 1.01, "l": px * 0.99}, index=di)
        hi = pd.date_range("2026-08-01", end, freq="4h")
        h = pd.DataFrame({"c": 100 * np.exp(np.cumsum(r.normal(0, 0.004, len(hi))))}, index=hi)
        fi = pd.date_range("2026-08-01", end, freq="h")
        f = pd.DataFrame({"rate": r.normal(1e-5, 1e-5, len(fi))}, index=fi)
        stop = pd.Timestamp("2026-11-11") if e.get("delisted") else None
        start = e.get("since")
        for t in (d, h, f):
            if stop is not None:
                t.drop(t.index[t.index >= stop], inplace=True)
            if start is not None:
                t.drop(t.index[t.index < start], inplace=True)
        if future:
            d.loc[d.index + DAY > now, ["c", "h", "l"]] *= 3.0
            h.loc[h.index + 4 * H > now, "c"] *= 0.2
            f.loc[f.index > now, "rate"] = 0.05
        else:
            d, h, f = d[d.index + DAY <= now], h[h.index + 4 * H <= now], f[f.index <= now]
        if e.get("dup"):
            d, h = pd.concat([d, d.iloc[-20:-18]]), pd.concat([h, h.iloc[-40:-37]])
        if e.get("unsorted"):
            d, h = d.sample(frac=1.0, random_state=1), h.sample(frac=1.0, random_state=1)
        n = c.replace(":", "_")
        d.to_parquet(root / "d1" / f"{n}.parquet")
        h.to_parquet(root / "h4" / f"{n}.parquet")
        f.to_parquet(root / "funding" / f"{n}.parquet")
    return root


def fade_mids(root: Path, now: pd.Timestamp, names=XYZ) -> Dict[str, float]:
    """Live mids at entry: each market 2-5 % away from its Friday close, alternately up and down."""
    d = x.load(now, root)
    return {c: float(d["H4"][c].dropna().iloc[-1]) * (1.02 + 0.006 * i) ** (1 if i % 2 else -1) for i, c in enumerate(names) if c in d["H4"]}


def test_the_fade_set_at_entry_ignores_every_later_bar_and_settlement(tmp_path):
    a_root, b_root = xyz_root(tmp_path / "a", ENTRY), xyz_root(tmp_path / "b", ENTRY, future=True)
    mids = fade_mids(a_root, ENTRY)
    sa, sb = tmp_path / "sa", tmp_path / "sb"
    sa.mkdir(), sb.mkdir()
    a = se.fade_targets(sa, ENTRY, mids, lambda n: x.load(n, a_root))
    b = se.fade_targets(sb, ENTRY, mids, lambda n: x.load(n, b_root))
    assert a[0] and same(a, b)
    assert (sa / "fade_legs.json").read_bytes() == (sb / "fade_legs.json").read_bytes()
    assert sum(abs(v) for v in a[0].values()) <= se.FADE_STRESS_LOSS / se.FADE_STRESS_MOVE + 1e-4
    later = ENTRY + 5 * H                                                     # held to the exit as set at entry, whatever has happened since
    moved = {c: v * 1.3 for c, v in mids.items()}
    assert same(se.fade_targets(sa, later, moved, lambda n: x.load(n, b_root)), a)


def test_the_fade_reads_repeated_and_unsorted_bars_and_leaves_out_dead_delisted_and_new_markets(tmp_path):
    clean_root = xyz_root(tmp_path / "c", ENTRY)
    mids = fade_mids(clean_root, ENTRY)
    s0 = tmp_path / "s0"
    s0.mkdir()
    clean, _ = se.fade_targets(s0, ENTRY, mids, lambda n: x.load(n, clean_root))
    extra = {"xyz:DUP": {"dup": True}, "xyz:UNS": {"unsorted": True}, "xyz:GONE": {"delisted": True}, "xyz:ZERO": {"zero_volume": True},
             "xyz:NEW": {"since": SUNDAY - 6 * DAY}}
    root = xyz_root(tmp_path / "e", ENTRY, extra=extra)
    twins = xyz_root(tmp_path / "t", ENTRY, extra={"xyz:DUP": {}, "xyz:UNS": {}})       # the same two markets written cleanly
    m = {**mids, **{c: v for c, v in fade_mids(twins, ENTRY, names=list(XYZ) + ["xyz:DUP", "xyz:UNS"]).items() if c in ("xyz:DUP", "xyz:UNS")},
         "xyz:ZERO": 50.0, "xyz:NEW": 50.0}                                    # GONE has no mid: the venue no longer quotes it
    s1, s2 = tmp_path / "s1", tmp_path / "s2"
    s1.mkdir(), s2.mkdir()
    got, _ = se.fade_targets(s1, ENTRY, m, lambda n: x.load(n, root))          # raised "duplicate labels" before 2026-11-20
    ref, _ = se.fade_targets(s2, ENTRY, m, lambda n: x.load(n, twins))
    assert {"xyz:DUP", "xyz:UNS"} <= set(got) and same(got, ref)
    assert not {"xyz:GONE", "xyz:ZERO", "xyz:NEW"} & set(got)
    assert set(clean) <= set(got)


def test_a_bad_mid_is_left_out_of_the_fade_and_named(tmp_path):
    root = xyz_root(tmp_path / "x", ENTRY)
    mids = fade_mids(root, ENTRY)
    mids[XYZ[0]], mids[XYZ[1]] = float("nan"), mids[XYZ[1]] * 1.6
    out, note = se.fade_targets(tmp_path, ENTRY, mids, lambda n: x.load(n, root))
    assert XYZ[0] not in out and XYZ[1] not in out and XYZ[1] in note


# ================================================================================================ 4. the carry multiplier and the throttle
def _risk(state: Path, peak: float, journal: Optional[list] = None) -> None:
    state.mkdir(parents=True, exist_ok=True)
    (state / "risk.json").write_text(json.dumps({"peak": peak, "day": "2026-11-15", "day_start": peak}), encoding="utf-8")
    if journal is not None:
        (state / "journal.jsonl").write_text("".join(json.dumps(j) + "\n" for j in journal), encoding="utf-8")


def test_core_carry_is_the_multiplier_times_the_drawdown_throttle_on_this_pass_equity(tmp_path):
    st = tmp_path / "stack_core"
    _risk(st, 10_000.0, [{"ran": "2026-11-15T19:20:00", "equity": 9_900.0}])
    k, note = se._core_carry(ENTRY, state=st, equity=9_500.0, book=st)
    assert k == pytest.approx(se.CORE_CARRY_MULT * (1 - 0.05 / dynamic.TURBO_DD)) and "throttled" in note
    with open(st / "journal.jsonl", "a", encoding="utf-8") as f:              # a line from a later cycle changes nothing given the pass's equity
        f.write(json.dumps({"ran": (ENTRY + 3 * H).isoformat(), "equity": 7_000.0}) + "\n")
    assert se._core_carry(ENTRY, state=st, equity=9_500.0, book=st)[0] == k
    assert se._core_carry(ENTRY, state=st, equity=9_500.0, book=st, mult=3.0)[0] == pytest.approx(3.0 * (1 - 0.05 / 0.25))
    # The testnet copy asks for its paper book's throttle with no equity of its own (book is the testnet folder): the paper book's last
    # journal line decides, whenever that cycle ran (docs/CAUSALITY_PARITY_2026-11-20.md, decision D6). Here the later line, 7,000
    # against a peak of 10,000, is a 30 % drawdown: the lever is throttled to nothing.
    k_tn = se._core_carry(ENTRY, state=st, equity=12_345.0, book=st / "testnet")[0]
    assert k_tn == pytest.approx(se.CORE_CARRY_MULT * max(0.0, 1 - 0.30 / dynamic.TURBO_DD)) and k_tn == 0.0
    (tmp_path / "empty").mkdir()
    (tmp_path / "empty" / "risk.json").write_text("{}", encoding="utf-8")
    assert se._core_carry(ENTRY, state=tmp_path / "empty", equity=None)[0] == se.CORE_CARRY_MULT     # no record yet: unthrottled


# ================================================================================================ 5. RiskLimits clipping
LIMIT_SETS = {"testnet/paper": se.LIMITS_MAX, "mainnet": RiskLimits(max_gross=2.0, max_coin=0.05, max_turnover=4.0, max_data_age_h=48.0)}


@pytest.mark.parametrize("name", sorted(LIMIT_SETS))
def test_review_clips_each_coin_then_scales_the_book_and_never_trades_a_nan(name):
    lim = LIMIT_SETS[name]
    r = np.random.default_rng(9)
    tg = {f"C{i}": float(v) for i, v in enumerate(r.normal(0, 0.6, 40))}
    tg["NANCOIN"] = float("nan")
    cur = {"NANCOIN": 0.01, "OLD": 0.02}                                       # OLD has no target: it goes to zero
    d = review(tg, cur, 10_000.0, 1.0, cycle_id="t", limits=RiskLimits(lim.max_gross, lim.max_coin, 1e9, lim.max_data_age_h))
    assert d.approved
    assert all(abs(w) <= lim.max_coin + 1e-12 for w in d.targets.values())
    assert sum(abs(w) for w in d.targets.values()) <= lim.max_gross + 1e-9
    assert d.targets["NANCOIN"] == pytest.approx(0.01 * min(1.0, lim.max_gross / sum(abs(min(max(w, -lim.max_coin), lim.max_coin)) if math.isfinite(w) else 0.01
                                                                                       for w in tg.values())))
    assert d.targets["OLD"] == 0.0
    big = review(tg, {}, 10_000.0, 1.0, cycle_id="t", limits=RiskLimits(lim.max_gross, lim.max_coin, 0.5, lim.max_data_age_h))
    assert not big.approved and "turnover" in big.reason                     # all or nothing: a held cycle sends no exit either
    assert not review(tg, {}, 10_000.0, -1.0, cycle_id="t", limits=lim).approved           # a targets file from the future is refused


# ================================================================================================ 6. net caps and the margin fit
def test_net_caps_bound_the_sleeves_and_the_fade_and_a_fixed_fade_is_not_cut():
    extra = {"BTC": 0.08, "ETH": 0.06, "SOL": -0.01}
    fade = {"xyz:A": -0.09, "xyz:B": -0.05, "BTC": 0.0}
    e, f, k = se.net_caps(extra, fade)
    assert abs(sum(v for c, v in {**e}.items() if not c.startswith("xyz:"))) <= se.NET_CRYPTO_CAP + 1e-12
    assert abs(sum(v for c, v in f.items() if c.startswith("xyz:"))) <= se.NET_XYZ_CAP + 1e-12
    e2, f2, _ = se.net_caps({"xyz:C": 0.2}, fade, fade_fixed=True)
    assert f2 == fade and abs(e2["xyz:C"] + sum(fade.values())) <= se.NET_XYZ_CAP + 1e-12
    # a NaN weight poisons its whole group's scale to 0 (fail safe: nothing is added; the Risk Officer then holds the NaN coin)
    e3, _, k3 = se.net_caps({"BTC": float("nan"), "ETH": 0.05}, {})
    assert k3["crypto"] == 0.0 and e3["ETH"] == 0.0


def test_the_margin_fit_does_nothing_without_the_hedge():
    base = {"as_of": "2026-11-14", "binance_sleeve_perps": {"BTC": 0.3, "ETH": -0.3}, "hype_sleeve": {"spot_HYPE": 0.0, "perp_HYPE": 0.0}}
    t, k = se.fit_margin({**base, "binance_sleeve_perps": {c: w * 5 for c, w in base["binance_sleeve_perps"].items()}}, {"xyz:A": -0.2}, {"SOL": 0.1},
                         {}, se.MARGIN_TARGET, order=("carry",) + se.MAX_CUT_ORDER + ("carry",), floors={"carry": 0.2})
    assert k == {"fade": 1.0, "extra": 1.0, "carry": 1.0}
    assert t["binance_sleeve_perps"] == {"BTC": 3.0, "ETH": -3.0, "xyz:A": -0.2, "SOL": 0.1}


# ================================================================================================ 7. the whole stack_core pass
BAND_FILE_COINS = ("BTC", "ETH", "SOL")
MIDS = {"HYPE": 30.0, "BTC": 101.0, "ETH": 99.0, "SOL": 102.0, "DOGE": 0.2, "LINK": 15.0}
CARRY_FILE = {"as_of": "2026-11-14", "capital": 0, "binance_sleeve_perps": {"BTC": 0.03, "ETH": -0.03, "DOGE": 0.025, "LINK": -0.02},
              "hype_sleeve": {"spot_HYPE": 0.33333, "perp_HYPE": -0.33333}}


def stack_world(root: Path, now: pd.Timestamp, future: bool, as_of: str = "2026-11-14") -> Dict[str, float]:
    """Every file stack_core's pass reads, under root (the runner's relative paths): hl_core's targets, the estate's 1-hour bars and the
    builder markets' bars. future=True: every bar and settlement after now changed, and more added. Returns the pass's live mids."""
    (root / "state/fund/hl_shadow").mkdir(parents=True, exist_ok=True)
    (root / hx.TARGETS).write_text(json.dumps({**CARRY_FILE, "as_of": as_of}), encoding="utf-8")
    est = root / es.HOURS_DIR
    est.mkdir(parents=True, exist_ok=True)
    for i, c in enumerate(BAND_FILE_COINS):
        f = hourly("2026-05-01", now + (3 * DAY if future else pd.Timedelta(0)), seed=41 + i, drift=0.0004 * (1 - i))
        f = scramble(f, now - H, seed=i, extra_rows=0) if future else f[f.index + H <= now]
        f.to_parquet(est / f"{c}_1h.parquet")
    xr = xyz_root(root / x.ROOT, now, future=future)
    clean = xyz_root(root / "clean_xyz", now)
    mids = dict(MIDS)
    if (now - SUNDAY) < DAY:
        mids.update(fade_mids(clean, now))
    else:
        d = x.load(now, clean)
        mids.update({c: float(d["H4"][c].iloc[-1]) for c in XYZ})
    assert xr.exists()
    return mids


def stack_pass(root: Path, now: pd.Timestamp, mids: Dict[str, float], monkeypatch, kw: dict, state: Path, spot_cls=hx.PaperSpot) -> dict:
    monkeypatch.chdir(root)
    v = se.FundedPaperVenue(state, lambda: dict(mids), lambda: {c: 1e-5 for c in mids}, now)
    return se.run(now=now, built=(v, spot_cls(state)), **{**kw, "state": state})


def _seed_book(root: Path, state: Path) -> None:
    """A book 5 % under its peak: the throttle must act, so the carry lever is 5 x 0.8 on paper and 3 x 0.8 on mainnet."""
    s = root / state
    s.mkdir(parents=True, exist_ok=True)
    (s / "paper_venue.json").write_text(json.dumps({"equity": 9_500.0, "qty": {}, "px": {}}), encoding="utf-8")
    (s / "risk.json").write_text(json.dumps({"peak": 10_000.0, "day": "2026-11-15", "day_start": 9_500.0}), encoding="utf-8")


def _outputs(root: Path, state: Path, rec: dict) -> dict:
    s = root / state
    keep = {k: v for k, v in rec.items()}
    return {"rec": keep, **{n: json.loads((s / n).read_text(encoding="utf-8")) for n in ("last_run.json", "paper_venue.json") if (s / n).exists()},
            "fade": json.loads((s / "fade_legs.json").read_text(encoding="utf-8")) if (s / "fade_legs.json").exists() else None}


@pytest.mark.parametrize("now", [ENTRY, pd.Timestamp("2026-11-17 09:20")], ids=["sunday-entry", "tuesday"])
def test_a_stack_core_pass_at_t_sends_the_same_orders_whatever_comes_after_t(tmp_path, monkeypatch, now):
    kw = se.runner_args("stack_core")
    as_of = str((now.floor("D") - DAY).date())
    outs = []
    for k, fut in (("a", False), ("b", True)):
        root = tmp_path / k
        mids = stack_world(root, now, fut, as_of=as_of)
        _seed_book(root, kw["state"])
        rec = stack_pass(root, now, mids, monkeypatch, kw, Path(kw["state"]))
        outs.append(_outputs(root, Path(kw["state"]), rec))
    a, b = outs
    assert a["rec"]["status"] == "traded" and a["rec"]["orders"]
    assert any(f"throttled to {se.CORE_CARRY_MULT * 0.8:.2f}x" in n for n in a["rec"]["notes"])
    assert same(a, b)
    if now == ENTRY:
        assert a["fade"] and a["fade"]["sized"]


def test_the_mainnet_stack_core_pass_is_causal_and_inside_its_two_x_and_five_percent(tmp_path, monkeypatch):
    from apex.live import mainnet as mn
    kw = mn.run_kwargs({"runner": "stack_core", "max_dd": 0.10, "max_day": 0.03})
    assert kw["limits"].max_gross == 2.0 and kw["limits"].max_coin == 0.05 and kw["hedge"] is False
    state = mn.BOOK
    outs = []
    for k, fut in (("a", False), ("b", True)):
        root = tmp_path / k
        mids = stack_world(root, ENTRY, fut)
        _seed_book(root, state)
        rec = stack_pass(root, ENTRY, mids, monkeypatch, kw, state, spot_cls=mn.NoSpot)
        outs.append(_outputs(root, state, rec))
    a, b = outs
    assert same(a, b)
    assert any("throttled to 2.40x" in n for n in a["rec"]["notes"])
    held = a["paper_venue.json"]
    eq = held["equity"]
    w = {c: q * held["px"][c] / eq for c, q in held["qty"].items()}
    assert w and all(abs(v) <= 0.05 * 1.001 for v in w.values())
    assert sum(abs(v) for v in w.values()) <= 2.0 * 1.001


def test_a_targets_file_dated_after_now_is_never_traded(tmp_path, monkeypatch):
    kw = se.runner_args("stack_core")
    now = pd.Timestamp("2026-11-17 09:20")
    mids = stack_world(tmp_path, now, False, as_of="2026-11-17")             # labels today: its bar closes tomorrow
    rec = stack_pass(tmp_path, now, mids, monkeypatch, kw, Path(kw["state"]))
    assert not rec.get("orders") and rec["status"] in ("held", "error") and "stale data" in str(rec.get("reason"))
