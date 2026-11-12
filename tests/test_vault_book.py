"""Vault book: HLP and the largest user vaults, recorded hourly, scored forward only. No network, no real state."""
import numpy as np
import pandas as pd
import pytest

from apex import vault_book as vb

H0 = pd.Timestamp("2026-12-10 05:20")
KIDS = ["0x00000000000000000000000000000000000000a1", "0x00000000000000000000000000000000000000a2"]


def _v(addr, tvl, rel="normal", closed=False, kids=None):
    r = {"type": rel} if kids is None else {"type": "parent", "data": {"childAddresses": kids}}
    return {"apr": 0.0, "pnls": [], "summary": {"name": addr[-4:], "vaultAddress": addr, "leader": "0xlead", "tvl": str(tvl), "isClosed": closed,
                                                  "relationship": r, "createTimeMillis": 1}}


def _list(n_user=8):
    rows = [_v(vb.HLP, 1.5e8, kids=KIDS), _v(KIDS[0], 3e6, rel="child"), _v(KIDS[1], 3e6, rel="child"),
            _v("0xclosed", 9e9, closed=True), _v("0xsmall", 50_000.0)]
    rows += [_v(f"0xu{i:02d}", 1e6 + i * 1_000.0) for i in range(n_user)]
    return rows


def _ch(av, pos):
    """A clearinghouseState answer: pos is a list of (coin, szi, px)."""
    return {"marginSummary": {"accountValue": str(av)},
            "assetPositions": [{"type": "oneWay", "position": {"coin": c, "szi": str(s), "positionValue": str(abs(s) * px), "entryPx": str(px),
                                                                "leverage": {"type": "cross", "value": 5}, "unrealizedPnl": "1.5"}} for c, s, px in pos]}


def _reader(answers, calls=None):
    def read(v):
        if calls is not None:
            calls.append(v)
        return answers.get(v, _ch(1e6, []))
    return read


def test_cohort_is_hlp_with_children_plus_the_largest_open_normal_vaults(tmp_path, monkeypatch):
    monkeypatch.setattr(vb, "TOP_N", 5)
    c = vb.pick_cohort(_list(8))
    hlp, user = c[c["group"] == "hlp"], c[c["group"] == "user"]
    assert list(hlp["vault"]) == [vb.HLP] + KIDS
    assert list(user["vault"]) == [f"0xu{i:02d}" for i in (7, 6, 5, 4, 3)]          # by TVL; closed, small and child vaults excluded
    st = tmp_path / "vb"
    c1 = vb.cohort(st, H0, fetch=lambda: _list(8))
    c2 = vb.cohort(st, H0 + pd.Timedelta(days=3), fetch=lambda: pytest.fail("rebuilt within the week"))
    assert c1["vault"].tolist() == c2["vault"].tolist()
    vb.cohort(st, H0 + pd.Timedelta(days=7), fetch=lambda: _list(8))
    assert len(vb.cohort_files(st)) == 2


def test_an_hour_is_recorded_once(tmp_path):
    st, calls = tmp_path / "vb", []
    r = vb.record(st, H0, read=_reader({vb.HLP: _ch(1e7, [("BTC", -1.0, 100.0)])}, calls), fetch=lambda: _list(8))
    assert r["status"] == "ok" and r["vaults"] == 11 and r["positions"] == 1 and r["coins"] == 1
    n = len(calls)
    assert vb.record(st, H0 + pd.Timedelta(minutes=30), read=_reader({}, calls), fetch=lambda: _list(8))["status"] == "already taken"
    assert len(calls) == n                                                              # nothing was read again
    assert vb.snap_hours(st) == [H0.floor("h")]
    d = pd.read_parquet(vb.snap_path(st, H0.floor("h")))
    btc = d[d["coin"] == "BTC"].iloc[0]
    assert btc["value"] == pytest.approx(-100.0) and btc["lev"] == 5 and btc["upnl"] == pytest.approx(1.5)


def test_api_failure_does_not_crash_and_stores_nothing(tmp_path):
    st = tmp_path / "vb"
    def boom():
        raise ConnectionError("down")
    assert vb.record(st, H0, read=_reader({}), fetch=boom)["status"].startswith("no cohort")
    hlp_down = lambda v: None if v == vb.HLP else _ch(1e6, [])
    assert vb.record(st, H0, read=hlp_down, fetch=lambda: _list(8))["status"].startswith("vaults unread")
    def half_down(v):
        if v.startswith("0xu0") and int(v[-1]) < 5:
            raise TimeoutError("slow")
        return _ch(1e6, [])
    assert vb.record(st, H0, read=half_down, fetch=lambda: _list(8))["status"].startswith("vaults unread")
    assert vb.snap_hours(st) == [] and not list(st.rglob("*.parquet")) and not list(st.rglob("*.tmp"))
    assert vb.record(st, H0, read=_reader({}), fetch=lambda: _list(8))["status"] == "ok"   # the same hour is still open after a failure


def _recorded(tmp_path, holders):
    """User vaults 0..holders-1 long BTC at 0.5x; HLP strategies short BTC 1e6 in total on 2e7 of account value."""
    st = tmp_path / "vb"
    ans = {f"0xu{i:02d}": _ch(1e6, [("BTC", 5_000.0, 100.0)]) for i in range(holders)}
    ans["0xu07"] = _ch(1e6, [("BTC", 5_000.0, 100.0), ("ETH", -1_000.0, 100.0)])
    ans[vb.HLP] = _ch(1e7, [])
    ans[KIDS[0]] = _ch(5e6, [("BTC", -6_000.0, 100.0)])
    ans[KIDS[1]] = _ch(5e6, [("BTC", -4_000.0, 100.0), ("SOL", 1_000.0, 10.0)])
    vb.record(st, H0, read=_reader(ans), fetch=lambda: _list(8))
    idx = pd.date_range(H0.floor("h") - pd.Timedelta(hours=1), periods=3, freq="h")
    return st, {"mid_close": pd.DataFrame(100.0, index=idx, columns=["BTC", "ETH", "SOL", "DOGE"])}


def test_signal_shape_values_and_min_holders(tmp_path):
    st, p = _recorded(tmp_path, holders=5)
    t = H0.floor("h")
    s = vb.signals(p, st, defined_from=pd.Timestamp("2026-01-01"))
    assert set(s) == set(vb.SIGNALS)
    for f in s.values():
        assert f.index.equals(p["mid_close"].index) and list(f.columns) == list(p["mid_close"].columns)
    vp, hp = s["vault_pos"], s["hlp_pos"]
    # 5 of 8 user vaults (u00..u04) plus u07 hold BTC at +0.5: 6 holders, mean over all 8 read
    assert vp.loc[t, "BTC"] == pytest.approx(6 * 0.5 / 8)
    assert np.isnan(vp.loc[t, "ETH"])                                                   # one holder is too few
    assert hp.loc[t, "BTC"] == pytest.approx(-1e6 / 2e7) and hp.loc[t, "SOL"] == pytest.approx(1e4 / 2e7) and hp.loc[t, "DOGE"] == 0.0
    assert vp.drop(index=t).isna().all().all() and hp.drop(index=t).isna().all().all()  # unrecorded hours stay empty
    assert vb.signal(p, st, defined_from=pd.Timestamp("2026-01-01")).equals(vp)
    st2, p2 = _recorded(tmp_path / "few", holders=3)                                   # 3 + u07 = 4 holders, below MIN_HOLDERS
    assert np.isnan(vb.signal(p2, st2, defined_from=pd.Timestamp("2026-01-01")).loc[t, "BTC"])


def test_nothing_before_defined_from(tmp_path):
    st, p = _recorded(tmp_path, holders=5)
    late = vb.signals(p, st, defined_from=H0.floor("h") + pd.Timedelta(hours=1))
    assert all(f.isna().all().all() for f in late.values())
    assert vb.DEFINED_FROM == pd.Timestamp("2026-12-10")
    early = pd.date_range("2026-11-12", periods=24, freq="h")
    assert vb.signal({"mid_close": pd.DataFrame(1.0, index=early, columns=["BTC"])}, st).isna().all().all()


def test_status_line(tmp_path):
    st, _ = _recorded(tmp_path, holders=5)
    line = vb.status_line(st)
    assert "11 vaults (3 HLP)" in line and "2026-12-10" in line
    assert vb.status_line(tmp_path / "empty") == ""
