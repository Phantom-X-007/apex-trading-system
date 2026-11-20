"""apex/flow_mm.py: the snapshot uses nothing after its time, the fill rules, Avellaneda-Stoikov's shape, and that the whole run finds a
gate where one was planted (synthetic tape) and none where there is none."""
import math

import numpy as np
import pandas as pd

from apex import flow_mm as F


def synth_day(day: str, informed: bool, seed: int, coin: str = "BTC", hours: float = 6.0):
    """A coin's day: 1-second quotes, trades, 10-second books. With informed=True, bursts of one-sided taker buying or selling come
    10 to 40 seconds before the mid moves the same way; without, the mid's moves have nothing to do with the flow."""
    rng = np.random.default_rng(seed)
    n = int(hours * 3600)
    t0 = int(pd.Timestamp(day).value // 1_000_000)
    ts = t0 + np.arange(n) * 1000
    drift = np.zeros(n)
    regime = np.zeros(n)                                  # +1 informed buying, -1 selling, 0 none
    k = 0
    while k < n - 200:
        k += int(rng.integers(60, 180))
        s, L = int(rng.choice([-1, 1])), int(rng.integers(30, 60))
        regime[k:k + L] = s
        if informed:
            drift[k + 10:k + 10 + L] += s * 0.25            # bp a second, starting 10 s after the flow
    ret = rng.normal(0, 0.6, n) + drift
    mid = 50_000 * np.exp(np.cumsum(ret) * 1e-4)
    half = 0.5
    bbo = pd.DataFrame({"time": ts, "coin": coin, "bid": np.round(mid - half, 0), "bid_sz": 2.0, "ask": np.round(mid + half, 0) + 1, "ask_sz": 2.0})
    rows, tid = [], 0
    for i in range(n):
        lam = 1.5
        nt = rng.poisson(lam)
        p_buy = 0.5 + 0.35 * regime[i]
        for _ in range(nt):
            tid += 1
            buy = rng.random() < p_buy
            # a taker sweeping two ticks through the touch half the time
            px = bbo["ask"].iat[i] + (1 if rng.random() < 0.5 else 0) if buy else bbo["bid"].iat[i] - (1 if rng.random() < 0.5 else 0)
            rows.append((ts[i] + int(rng.integers(0, 999)), coin, "B" if buy else "A", float(px), float(rng.exponential(0.05)), tid))
    tr = pd.DataFrame(rows, columns=["time", "coin", "side", "px", "sz", "tid"])
    books = []
    for i in range(0, n, 10):
        m = mid[i]
        for lv in range(5):
            books.append((ts[i], coin, "B", lv, m - 1 - lv * 5, 1.0 + 0.3 * regime[i], 3))
            books.append((ts[i], coin, "A", lv, m + 1 + lv * 5, 1.0 - 0.3 * regime[i], 3))
    bk = pd.DataFrame(books, columns=["time", "coin", "side", "level", "px", "sz", "n"])
    return bbo, tr, bk


def test_the_snapshot_reads_nothing_after_its_time():
    bbo, tr, bk = synth_day("2026-11-10", True, 1, hours=1.0)
    a = F.snapshots(bbo, tr, bk)
    cut = int(a["time"].iloc[len(a) // 2])
    later = bbo["time"] > cut
    bbo2 = bbo.copy()
    bbo2.loc[later, ["bid", "ask"]] = bbo2.loc[later, ["bid", "ask"]] * 1.05      # change the future
    tr2 = tr.copy()
    tr2.loc[tr2["time"] > cut, "side"] = "B"
    b = F.snapshots(bbo2, tr2, bk)
    cols = [c for c in F.FEATURES if c != "depth_imb"]
    pa, pb = a[a["time"] <= cut - 1000][cols], b[b["time"] <= cut - 1000][cols]
    pd.testing.assert_frame_equal(pa.reset_index(drop=True), pb.reset_index(drop=True))


def test_avellaneda_stoikov_is_symmetric_flat_and_leans_against_inventory():
    bid, ask = F.as_quote(100.0, 0.0, 1.0)
    assert math.isclose(100 - bid, ask - 100, rel_tol=1e-12)
    lb, la = F.as_quote(100.0, 3.0, 1.0)                  # long: both quotes lower, to sell more and buy less
    assert lb < bid and la < ask
    sb, sa = F.as_quote(100.0, 0.0, 1.0, shift_bp=2.0)
    assert sb > bid and sa > ask
    b, a = F.place(99.0, 101.0, 100.0, 100.01)            # a quote never crosses the other side
    assert b <= 100.01 - F.tick_of(100.0) and a >= 100.0 + F.tick_of(100.0)


def test_the_fill_rules():
    px, sz, sd = np.array([99.9, 100.0, 100.0]), np.array([1.0, 0.4, 0.4]), np.array(["A", "A", "A"])
    assert F.filled(1, 100.0, 100.0, 0.5, px, sz, sd)                          # through it
    assert not F.filled(1, 99.9, 100.0, 0.5, np.array([99.9]), np.array([5.0]), np.array(["A"]))   # behind the touch, at its price: no
    assert F.filled(1, 100.0, 100.0, 0.7, np.array([100.0, 100.0]), np.array([0.4, 0.4]), np.array(["A", "A"]))   # 0.8 > 0.7 shown
    assert not F.filled(1, 100.0, 100.0, 0.9, np.array([100.0, 100.0]), np.array([0.4, 0.4]), np.array(["A", "A"]))
    assert F.filled(1, 100.05, 100.0, 9.9, np.array([100.05]), np.array([0.01]), np.array(["A"]))  # better than the touch: first in line
    assert not F.filled(1, 100.0, 100.0, 0.0, np.array([99.0]), np.array([1.0]), np.array(["B"]))  # a buyer never reaches a bid
    assert F.filled(-1, 100.0, 100.0, 0.5, np.array([100.1]), np.array([0.1]), np.array(["B"]))
    noisy = 100.0 + 1e-11                                 # a computed quote at the touch carries float noise; it is still at the touch
    assert noisy != 100.0 and F.filled(1, noisy, 100.0, 0.7, np.array([100.0, 100.0]), np.array([0.4, 0.4]), np.array(["A", "A"]))
    assert not F.filled(1, noisy, 100.0, 0.9, np.array([100.0, 100.0]), np.array([0.4, 0.4]), np.array(["A", "A"]))


def _run(informed: bool, days: int = 6):
    bb, tt, kk = [], [], []
    for i in range(days):
        b, t, k = synth_day(f"2026-11-{10 + i:02d}", informed, 100 + i, hours=3.0)
        bb.append(b), tt.append(t), kk.append(k)
    tape = {f"2026-11-{10 + i:02d}": {"bbo": bb[i], "trades": tt[i], "book": kk[i]} for i in range(days)}
    orig = F.load_day
    F.load_day = lambda root, day, coins: tape[day]
    try:
        return F.run(coins=["BTC"], days=list(tape))
    finally:
        F.load_day = orig


def test_a_planted_gate_is_found_and_no_gate_where_there_is_none():
    res = _run(True)
    ic = res[res["variant"] == "model"]["ic"]
    assert len(ic) == 3 and (ic > 0.1).all()                 # three scored days, the model reads the planted flow
    s = res[res["scored"] & res["variant"].isin(F.VARIANTS)].groupby("variant")[["pnl", "markout_30s_bp"]].mean()
    assert s.loc["gate", "markout_30s_bp"] > max(s.loc["as", "markout_30s_bp"], s.loc["random", "markout_30s_bp"])
    assert s.loc["gate", "pnl"] > max(s.loc["as", "pnl"], s.loc["random", "pnl"])
    assert s.loc["skew", "pnl"] > s.loc["as", "pnl"]
    v = F.verdict(res)
    assert v["coin_days"] >= 1 and set(v["variants"]) == set(F.VARIANTS)
    none = _run(False)
    ic0 = none[none["variant"] == "model"]["ic"]
    assert (ic0.abs() < 0.1).all()                           # nothing planted, nothing found


def test_xyz_mm_takes_growth_mode_builder_markets_seen_on_enough_days(tmp_path, monkeypatch):
    import json as _json
    from apex import xyz_mm as XM
    (tmp_path / "u.json").write_text(_json.dumps({"xyz": [{"name": "xyz:GOLD", "growthMode": "enabled"}, {"name": "xyz:OLD"},
                                                          {"name": "xyz:NVDA", "growthMode": "enabled"}]}))
    days = [f"2026-11-{d:02d}" for d in range(1, 13)]
    monkeypatch.setattr(XM.F, "days_of", lambda root: days)
    monkeypatch.setattr(XM.F, "hour_paths", lambda root, kind, day: [day])
    monkeypatch.setattr(XM.F, "read_path", lambda p: pd.DataFrame({"coin": ["xyz:GOLD", "xyz:OLD"] + (["xyz:NVDA"] if p < "2026-11-05" else [])}))
    assert XM.markets(tmp_path, tmp_path / "u.json") == ["xyz:GOLD"]          # NVDA seen on 4 days, OLD not in growth mode


def test_xyz_mm_reports_markets_on_development_days_only():
    from apex import xyz_mm as XM
    days = [f"2026-11-{d:02d}" for d in range(1, 10)]
    res = pd.DataFrame([{"day": d, "coin": "xyz:A", "variant": "gate", "scored": True, "pnl": 1.0 if d < "2026-11-07" else 100.0} for d in days])
    assert XM.development_by_market(res) == {"xyz:A": 6.0}
