"""Maker versions of clusters 46 and 243: the order list, the tape check, the costing through maker_exec's fill model, and the bar, on synthetic tapes."""
import gzip
import io
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import maker_46_243 as m
from apex.hl_recorder import FIELDS

T = int(pd.Timestamp("2027-01-04 10:00:00").value // 1_000_000)
MIN = 60_000


def write_hour(root: Path, kind: str, ts_ms: int, rows: list):
    t = pd.Timestamp(ts_ms, unit="ms")
    p = root / kind / t.strftime("%Y-%m-%d") / f"{t.strftime('%H')}.csv.gz"
    p.parent.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    pd.DataFrame(rows, columns=FIELDS[kind]).to_csv(buf, index=False)
    p.write_bytes(gzip.compress(buf.getvalue().encode()))


def tape(root: Path, sell_through: bool = True):
    """One hour of one coin: a steady 99.9 / 100.1 market, and a seller hitting through 99.9 at minute 1 when sell_through."""
    bbo = [[T + i * 1000, "ETH", 99.9, 10.0, 100.1, 10.0] for i in range(0, 3600, 5)]
    trades = [[T + MIN, "ETH", "A", 99.8, 50.0, 1, "x", "y"]] if sell_through else []
    write_hour(root, "bbo", T, bbo)
    write_hour(root, "trades", T, trades)
    write_hour(root, "book", T, [[T, "ETH", "B", 0, 99.9, 10.0, 1]])


def legs(n=1, usd=1000.0):
    return pd.DataFrame({"t": [T + i * 10 * MIN for i in range(n)], "coin": ["ETH"] * n, "side": [1] * n, "usd": [usd] * n, "own_mid": [100.0] * n})


def test_orders_take_maker_execs_form_and_refuse_nonsense():
    o = m.to_orders(legs(2), "rule46")
    assert list(o.columns) == m.ORDER_COLS and o["qty"].iloc[0] == pytest.approx(10.0) and set(o["src"]) == {"rule46"}
    with pytest.raises(ValueError):
        m.to_orders(legs().assign(side=0))
    with pytest.raises(ValueError):
        m.to_orders(legs().drop(columns=["usd"]))


def hourly(n=120, seed=3, jump_at=100, jump=0.08):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2026-01-01", periods=n, freq="h")
    b = rng.normal(0, 0.003, n)
    b[jump_at] = jump
    btc = pd.Series(100 * np.cumprod(1 + b), index=idx)
    alts = pd.DataFrame({c: 50 * np.cumprod(1 + 1.2 * b * (c == "AAA") + 0.8 * b * (c == "BBB") + rng.normal(0, 0.004, n)) for c in ("AAA", "BBB")}, index=idx)
    return btc, alts


def test_243_orders_follow_the_registered_rule_and_use_no_later_data():
    btc, alts = hourly()
    o = m.events_243(btc, alts, k=3.0, hold_h=3, win=48)
    assert len(o) and set(o["src"]) == {"rule243"} and set(o["coin"]) <= {"AAA", "BBB"}
    first = o["t"].min()
    assert first == int((btc.index[100] + pd.Timedelta(hours=1)).value // 1_000_000)          # decided at the jump bar's close
    assert o["t"].max() == int((btc.index[103] + pd.Timedelta(hours=1)).value // 1_000_000)   # the exit, hold_h later
    entry, exit_ = o[o["t"] == first], o[o["t"] == o["t"].max()]
    assert set(entry["coin"]) == set(exit_["coin"]) and (entry.set_index("coin")["side"] == -exit_.set_index("coin")["side"]).all()
    assert (entry["usd"] <= 10_000 * m.MAX_W / len(entry) + 1e-9).all()
    later = btc.copy()
    later.iloc[104:] *= 3                                                                       # the future changes; the decisions up to the jump must not
    assert m.events_243(later, alts.assign(), k=3.0, hold_h=3, win=48).query("t <= @first").equals(o.query("t <= @first"))


def test_243_no_trigger_no_orders():
    btc, alts = hourly(jump=0.0)
    assert len(m.events_243(btc, alts, k=3.0, hold_h=3, win=48)) == 0


def test_tape_ready_says_what_is_missing(tmp_path):
    r = m.tape_ready(tmp_path, ["ETH", "INJ"], cycles=0)
    assert not r["ready"] and r["missing_kinds"] == ["bbo", "trades", "book"] and r["days"] == 0
    tape(tmp_path)
    r = m.tape_ready(tmp_path, ["ETH", "INJ"], cycles=5)
    assert r["missing_kinds"] == [] and r["missing_coins"] == ["INJ"]
    assert any("1 of" not in w and "days of tape" in w for w in r["why"]) and any("INJ" in w for w in r["why"]) and any("5 of 30 decision times" in w for w in r["why"])
    ok = m.tape_ready(tmp_path, ["ETH"], cycles=40, min_days=0.01)
    assert ok["ready"] and ok["why"] == []


def test_passive_orders_that_fill_beat_crossing_and_a_dry_tape_does_not_flatter(tmp_path):
    tape(tmp_path / "wet")
    res = m.price(m.to_orders(legs(1)), tmp_path / "wet")
    b = m.saving(res, "B")
    assert b["cycles"] == 1 and b["full_passive"] == 1.0 and b["saved_bp"] > 0
    assert math.isnan(b["se_bp"])                                           # one decision time has no error bar
    tape(tmp_path / "dry", sell_through=False)
    dry = m.saving(m.price(m.to_orders(legs(1)), tmp_path / "dry"), "B")
    assert dry["full_passive"] == 0.0 and dry["saved_bp"] < b["saved_bp"]   # unfilled quotes are crossed at the deadline, and the wait is charged


def test_saving_counts_orders_sent_together_once():
    rows = []
    for cyc, bps in (("c1", (4.0, 6.0)), ("c2", (2.0, 2.0)), ("c3", (3.0, 5.0))):
        for j, bp in enumerate(bps):
            i = len(rows) // 2
            rows.append({"i": f"{cyc}{j}", "policy": "A", "on_tape": True, "cost_bp": 10.0, "usd": 100.0, "cycle": cyc, "full_passive": True})
            rows.append({"i": f"{cyc}{j}", "policy": "B", "on_tape": True, "cost_bp": 10.0 - bp, "usd": 100.0, "cycle": cyc, "full_passive": True})
    s = m.saving(pd.DataFrame(rows), "B")
    assert s["cycles"] == 3 and s["saved_bp"] == pytest.approx((5.0 + 2.0 + 4.0) / 3)       # not 6 orders: the cycles are the observations
    assert s["se_bp"] == pytest.approx(np.std([5.0, 2.0, 4.0], ddof=1) / math.sqrt(3))


def test_the_bar():
    s = {"cycles": 40, "saved_bp": 3.0, "se_bp": 0.5}
    assert m.annual_effect_pct(3.0, 10.0) == pytest.approx(0.3)
    assert m.verdict(s, turnover_x_equity=10.0, deficit_pct=0.2, days=60) == "PASS"                          # lower bound 2 bp = 0.2 %/yr
    assert m.verdict(s, 10.0, 0.25, 60).startswith("FAIL")
    assert m.verdict(s, 10.0, 0.2, 30).startswith("TOO LITTLE")
    assert m.verdict({**s, "cycles": 5}, 10.0, 0.2, 60).startswith("TOO LITTLE")
    assert m.verdict({**s, "se_bp": float("nan")}, 10.0, 0.2, 60).startswith("TOO LITTLE")


def test_the_module_places_nothing():
    src = Path(m.__file__).read_text(encoding="utf-8")
    assert "/exchange" not in src and "AGENT_KEY" not in src and "requests" not in src
