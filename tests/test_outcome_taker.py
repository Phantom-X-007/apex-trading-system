"""outcome_taker (HL_EDGE section 70): offline fixtures only, made-up prints and books."""
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import hl_outcomes as ho
from apex import outcome_taker as ot

H = pd.Timestamp("2026-11-14 05:00")          # a decision hour after START


def ms(t):
    return int(pd.Timestamp(t).value // 1_000_000)


def write_trades(root, rows, day=None):
    day = day or str((H - pd.Timedelta(minutes=30)).date())
    p = Path(root) / "trades" / f"{day}.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def prints(outcome, n, px, sz, buy, at=None, tid0=0):
    at = at or H - pd.Timedelta(minutes=30)
    return [{"outcome": outcome, "px": px, "sz": sz, "taker_buys": buy, "time": ms(at) + i, "tid": tid0 + i, "buyer": None, "seller": None} for i in range(n)]


def write_books(root, rows):
    d = pd.DataFrame(rows)
    d["expiry"] = pd.to_datetime(d.get("expiry", pd.Series([pd.NaT] * len(d))))
    for day, g in d.groupby(d["ts"].dt.date):
        ho.append(Path(root) / f"{day}.parquet", g.reset_index(drop=True))


def book(outcome, ts, bid=0.40, ask=0.45, expiry=None):
    return {"ts": pd.Timestamp(ts), "outcome": outcome, "name": "template:binaryPrice", "description": "", "bid": bid, "ask": ask,
            "bid_usd": 50.0, "ask_usd": 60.0, "perp": "BTC", "K": 1.0, "expiry": pd.Timestamp(expiry) if expiry else pd.NaT, "px": 1.0}


def test_flow_netting_and_side_mapping():
    # trade_row maps a No-coin print to Yes: a taker buying No (#..1) at 0.3 sold Yes at 0.7
    r = ho.trade_row({"coin": "#71", "px": "0.3", "sz": "10", "side": "B", "time": 1, "tid": 1})
    assert r["outcome"] == 7 and r["px"] == pytest.approx(0.7) and r["taker_buys"] is False
    t = pd.DataFrame([{"outcome": 7, "px": 0.5, "sz": 100, "taker_buys": True, "time": 0, "tid": 1},
                      {"outcome": 7, "px": 0.7, "sz": 10, "taker_buys": False, "time": 0, "tid": 2},
                      {"outcome": 8, "px": 0.2, "sz": 5, "taker_buys": False, "time": 0, "tid": 3}])
    f = ot.net_flow(t)
    assert f.loc[7, "buy_usd"] == pytest.approx(50) and f.loc[7, "sell_usd"] == pytest.approx(7) and f.loc[7, "net_usd"] == pytest.approx(43)
    assert f.loc[8, "net_usd"] == pytest.approx(-1) and f.loc[7, "trades"] == 2


def test_thresholds_side_and_prices(tmp_path):
    write_trades(tmp_path, prints(1, 20, 0.5, 60, True, tid0=0)          # 20 trades, +$600: buy Yes at the ask
                 + prints(2, 20, 0.5, 60, False, tid0=100)               # -$600: buy No at 1 - bid
                 + prints(3, 19, 0.5, 100, True, tid0=200)               # 19 trades: too few
                 + prints(4, 30, 0.5, 33, True, tid0=300)                # $495: under $500
                 + prints(5, 25, 0.5, 60, True, at=H - pd.Timedelta(minutes=61), tid0=400))  # before the hour just closed
    write_books(tmp_path, [book(o, H + pd.Timedelta(minutes=3)) for o in (1, 2, 3, 4, 5)])
    out = ot.record(H + pd.Timedelta(minutes=40), state=tmp_path / "s", root=tmp_path)
    assert out["positions"] == 2
    pos = {r["outcome"]: r for r in ot.positions(tmp_path / "s")}
    assert set(pos) == {1, 2}
    assert pos[1]["side"] == "yes" and pos[1]["price"] == pytest.approx(0.45) and pos[1]["shares"] == pytest.approx(100 / 0.45)
    assert pos[2]["side"] == "no" and pos[2]["price"] == pytest.approx(0.60) and pos[2]["fee"] == 0.0 and pos[2]["stake"] == 100.0
    assert pos[1]["net_usd"] == pytest.approx(600) and pos[1]["trades"] == 20


def test_duplicate_prints_count_once(tmp_path):
    rows = prints(1, 15, 0.5, 80, True, tid0=0)
    write_trades(tmp_path, rows + rows)                                   # a reconnect writes them twice: 15 trades, not 30
    write_books(tmp_path, [book(1, H + pd.Timedelta(minutes=3))])
    assert ot.record(H + pd.Timedelta(minutes=40), state=tmp_path / "s", root=tmp_path)["positions"] == 0


@pytest.mark.parametrize("ts,bid,ask,expiry,n", [
    (H + pd.Timedelta(minutes=15), 0.4, 0.45, None, 1),                   # 15 minutes after: still in
    (H + pd.Timedelta(minutes=16), 0.4, 0.45, None, 0),                   # older than 15 minutes
    (H - pd.Timedelta(minutes=1), 0.4, 0.45, None, 0),                    # before the hour: not used
    (H + pd.Timedelta(minutes=3), np.nan, 0.45, None, 0),                 # one side empty
    (H + pd.Timedelta(minutes=3), 0.4, 0.45, H, 0),                       # expired
])
def test_stale_missing_or_closed_book_gives_no_position(tmp_path, ts, bid, ask, expiry, n):
    write_trades(tmp_path, prints(1, 25, 0.5, 60, True))
    write_books(tmp_path, [book(1, ts, bid, ask, expiry)])
    assert ot.record(H + pd.Timedelta(minutes=40), state=tmp_path / "s", root=tmp_path)["positions"] == n


def test_no_book_file_at_all(tmp_path):
    write_trades(tmp_path, prints(1, 25, 0.5, 60, True))
    assert ot.record(H + pd.Timedelta(minutes=40), state=tmp_path / "s", root=tmp_path)["positions"] == 0


def test_first_book_after_the_hour_is_used(tmp_path):
    write_trades(tmp_path, prints(1, 25, 0.5, 60, True))
    write_books(tmp_path, [book(1, H + pd.Timedelta(minutes=9), ask=0.55), book(1, H + pd.Timedelta(minutes=2), ask=0.50)])
    ot.record(H + pd.Timedelta(minutes=40), state=tmp_path / "s", root=tmp_path)
    assert ot.positions(tmp_path / "s")[0]["price"] == pytest.approx(0.50)


def test_idempotent_and_not_before_due(tmp_path):
    s = tmp_path / "s"
    write_trades(tmp_path, prints(1, 25, 0.5, 60, True))
    write_books(tmp_path, [book(1, H + pd.Timedelta(minutes=3))])
    ot.record(H + pd.Timedelta(minutes=29), state=s, root=tmp_path)          # H's book window is not yet shut
    assert all(r["hour"] != H.isoformat() for r in ot._jsonl(s / "hours.jsonl")) and not ot.positions(s)
    first = ot.record(H + pd.Timedelta(minutes=40), state=s, root=tmp_path)
    assert first["positions"] == 1
    assert ot.record(H + pd.Timedelta(minutes=50), state=s, root=tmp_path) == {"hours": 0, "positions": 0}
    # a run stopped after the positions but before the hour's line redoes the hour and adds nothing twice
    lines = (s / "hours.jsonl").read_text(encoding="utf-8").splitlines()
    (s / "hours.jsonl").write_text("\n".join(l for l in lines if H.isoformat() not in l) + "\n", encoding="utf-8")
    assert ot.record(H + pd.Timedelta(minutes=55), state=s, root=tmp_path) == {"hours": 1, "positions": 0}
    assert len(ot.positions(s)) == 1


def test_forward_only_cut(tmp_path):
    before = ot.START - pd.Timedelta(hours=1)
    write_trades(tmp_path, prints(1, 25, 0.5, 60, True, at=before - pd.Timedelta(minutes=30)), day=str(before.date()))
    write_books(tmp_path, [book(1, before + pd.Timedelta(minutes=3))])
    s = tmp_path / "s"
    assert ot.due_hours(ot.START + pd.Timedelta(minutes=29), set()) == []
    assert ot.due_hours(ot.START + pd.Timedelta(minutes=30), set()) == [ot.START]
    assert ot.record(before + pd.Timedelta(minutes=40), state=s, root=tmp_path) == {"hours": 0, "positions": 0}
    ot.record(ot.START + pd.Timedelta(hours=2), state=s, root=tmp_path)
    assert all(pd.Timestamp(r["hour"]) >= ot.START for r in ot._jsonl(s / "hours.jsonl"))
    # a line before START, however it got there, is never read
    ot._append(s / "positions.jsonl", [{"id": "x", "hour": before.isoformat(), "outcome": 1}])
    assert ot.positions(s) == []


def test_control_is_deterministic_and_mixed():
    sides = [ot.control_side(o, H + pd.Timedelta(hours=h)) for o in range(50) for h in range(4)]
    assert sides == [ot.control_side(o, H + pd.Timedelta(hours=h)) for o in range(50) for h in range(4)]
    assert 60 < sides.count("yes") < 140


def test_control_priced_on_the_same_book(tmp_path):
    write_trades(tmp_path, prints(1, 25, 0.5, 60, True))
    write_books(tmp_path, [book(1, H + pd.Timedelta(minutes=3), 0.40, 0.45)])
    ot.record(H + pd.Timedelta(minutes=40), state=tmp_path / "s", root=tmp_path)
    p = ot.positions(tmp_path / "s")[0]
    assert p["control_side"] == ot.control_side(1, H)
    assert p["control_price"] == pytest.approx(0.45 if p["control_side"] == "yes" else 0.60)
    assert p["control_shares"] * p["control_price"] == pytest.approx(100.0)


def test_settlement_payout(tmp_path):
    s = tmp_path / "s"
    write_trades(tmp_path, prints(1, 25, 0.5, 60, True) + prints(2, 25, 0.5, 60, False, tid0=100))
    write_books(tmp_path, [book(1, H + pd.Timedelta(minutes=3), 0.40, 0.50), book(2, H + pd.Timedelta(minutes=3), 0.40, 0.50)])
    ot.record(H + pd.Timedelta(minutes=40), state=s, root=tmp_path)
    # outcome 1 ends at 0.95 (Yes), outcome 2 ends at 0.95 (Yes, so the No bought loses); a third market keeps the books going
    write_books(tmp_path, [book(1, H + pd.Timedelta(minutes=20), 0.94, 0.96), book(2, H + pd.Timedelta(minutes=20), 0.94, 0.96),
                           book(9, H + pd.Timedelta(minutes=30)), book(9, H + pd.Timedelta(minutes=90))])
    assert ot.settle(H + pd.Timedelta(hours=2), state=s, root=tmp_path) == {"settled_outcomes": 2}
    assert ot.settle(H + pd.Timedelta(hours=2), state=s, root=tmp_path) == {"settled_outcomes": 0}
    sc = ot.scored(s).set_index("outcome")
    assert sc.loc[1, "ret"] == pytest.approx(1 / 0.50 - 1)
    assert sc.loc[2, "ret"] == pytest.approx(-1.0)


def test_recently_vanished_book_is_not_settled(tmp_path):
    s = tmp_path / "s"
    write_trades(tmp_path, prints(1, 25, 0.5, 60, True))
    write_books(tmp_path, [book(1, H + pd.Timedelta(minutes=3)), book(1, H + pd.Timedelta(minutes=20), 0.94, 0.96),
                           book(9, H + pd.Timedelta(minutes=50))])
    ot.record(H + pd.Timedelta(minutes=40), state=s, root=tmp_path)
    assert ot.settle(H + pd.Timedelta(hours=1), state=s, root=tmp_path) == {"settled_outcomes": 0}


def test_settled_market_is_not_entered(tmp_path):
    s = tmp_path / "s"
    s.mkdir()
    ot._append(s / "settlements.jsonl", [{"outcome": 1, "payoff_yes": 1.0}])
    write_trades(tmp_path, prints(1, 25, 0.5, 60, True))
    write_books(tmp_path, [book(1, H + pd.Timedelta(minutes=3))])
    assert ot.record(H + pd.Timedelta(minutes=40), state=s, root=tmp_path)["positions"] == 0


def test_verdict_reads_nothing_before_the_first_look(tmp_path):
    assert ot.verdict(ot.START + pd.Timedelta(days=27), state=tmp_path)["looks"] == {}
    assert 28 in ot.verdict(ot.START + pd.Timedelta(days=28), state=tmp_path)["looks"]


def test_status_shows_counts_only_and_creates_nothing(tmp_path):
    s = tmp_path / "s"
    write_trades(tmp_path, prints(1, 25, 0.5, 60, True) + prints(2, 25, 0.5, 60, False, tid0=100))
    write_books(tmp_path, [book(1, H + pd.Timedelta(minutes=3), 0.40, 0.50), book(2, H + pd.Timedelta(minutes=3), 0.40, 0.50)])
    ot.record(H + pd.Timedelta(minutes=40), state=s, root=tmp_path)
    ot._append(s / "settlements.jsonl", [{"outcome": 1, "payoff_yes": 1.0}])
    line = ot.status_line(s, now=H + pd.Timedelta(minutes=45))
    assert "2 positions opened" in line and "(1 settled, 1 open)" in line and "no figure is read before a look" in line
    for word in ("$", "%", "mean", " t ", "win", "return", "0.5", "yes", "1.0"):
        assert word not in line
    missing = tmp_path / "none"
    assert "Not started" in ot.status_line(missing, now=ot.START)
    assert not missing.exists()


def test_tick_runs_it_after_the_outcome_snapshot(monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("hl_tick_ot", Path("scripts/hl_tick.py"))
    tick = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tick)
    order = list(tick.STEPS)
    assert order.index("hl_outcomes") + 1 == order.index("outcome_taker") < order.index("hl_health")
    calls = []
    monkeypatch.setattr(tick, "limited", lambda code, *a: calls.append(code) or "ok")
    assert tick.outcome_taker() == "ok" and "ot.record()" in calls[0] and "ot.settle()" in calls[0]


def test_status_alerts_on_undecided_hours(tmp_path):
    s = tmp_path / "s"
    s.mkdir()
    assert "ALERT" in ot.status_line(s, now=ot.START + pd.Timedelta(hours=5))
    assert "ALERT" not in ot.status_line(s, now=ot.START - pd.Timedelta(hours=1))
    # no state at all is the step missing from the tick, not "not started" (2026-11-13: fund_tick lacked it for three hours)
    assert "ALERT" in ot.status_line(tmp_path / "never", now=ot.START + pd.Timedelta(hours=5))
