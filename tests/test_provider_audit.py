"""The audit must catch what a return number hides, must not accuse a plain trader, and cannot trade."""
import ast
from pathlib import Path

import numpy as np
import pandas as pd

from apex.provider_audit import audit, cycles, from_hl_fills, from_roundtrips, merge_fills

T = pd.Timestamp("2025-01-01")


def fill(rows):
    """(hours from start, side, size, price)"""
    return pd.DataFrame([{"time": T + pd.Timedelta(hours=h), "symbol": "XAU", "side": s, "size": q, "px": p} for h, s, q, p in rows])


def plain(n=150, gap=72):
    rows, h = [], 0
    rng = np.random.default_rng(1)
    for _ in range(n):
        move = rng.choice([3.0, -1.5])
        rows += [(h, 1, 1.0, 100.0), (h + 5, -1, 1.0, 100.0 + move)]
        h += gap
    return fill(rows)


def martingale(n=120):
    """Doubles into every dip, closes each stack for a small gain, until one stack is closed at a large loss."""
    rows, h = [], 0
    for k in range(n):
        rows += [(h, 1, 1.0, 100.0), (h + 1, 1, 2.0, 99.0), (h + 2, 1, 4.0, 98.0), (h + 3, 1, 8.0, 97.0)]
        rows += [(h + 4, -1, 15.0, 98.0 if k < n - 1 else 80.0)]
        h += 72
    return fill(rows)


def test_a_plain_trader_is_not_accused():
    r = audit(plain())
    assert r["verdict"] == "NOTHING FOUND, WORTH STUDYING" and r["flags"] == []


def test_martingale_and_grid_are_caught():
    r = audit(martingale())
    joined = " ".join(r["flags"])
    assert r["verdict"] == "DANGEROUS"
    assert "MARTINGALE" in joined and "GRID" in joined and "AVERAGES DOWN" in joined
    assert r["size_growth_on_losing_adds"] == 2.0


def test_adding_into_losses_without_growing_size_is_a_prompt_not_a_finding():
    rows, h = [], 0
    for _ in range(150):
        rows += [(h, 1, 1.0, 100.0), (h + 1, 1, 1.0, 99.0), (h + 2, 1, 1.0, 98.0), (h + 3, 1, 1.0, 97.0), (h + 4, -1, 4.0, 99.5)]
        h += 72
    r = audit(fill(rows))
    assert r["verdict"] == "ADDS INTO LOSSES, CHECK THE SIZING"
    assert any("GRID" in x for x in r["flags"]) and not any("MARTINGALE" in x for x in r["flags"])


def test_hidden_tail_is_caught_without_any_adding():
    rows, h = [], 0
    for k in range(200):
        rows += [(h, 1, 1.0, 100.0), (h + 1, -1, 1.0, 100.5 if k != 100 else 60.0)]
        h += 48
    r = audit(fill(rows))
    assert any("HIDDEN TAIL" in x for x in r["flags"]) and r["worst_vs_avg_win"] == 80.0


def test_young_account_with_a_great_record_is_not_cleared():
    rows, h = [], 0
    for _ in range(150):
        rows += [(h, 1, 1.0, 100.0), (h + 1, -1, 1.0, 110.0 if h % 3 else 95.0)]
        h += 24
    r = audit(fill(rows))
    assert r["verdict"] == "TOO LITTLE HISTORY" and any("YOUNG" in x for x in r["flags"])


def test_pieces_of_one_order_are_one_fill():
    f = fill([(0, 1, 1.0, 100.0), (0, 1, 3.0, 104.0), (5, -1, 4.0, 110.0)])
    m = merge_fills(f)
    assert len(m) == 2 and m["px"].iloc[0] == 103.0 and m["size"].iloc[0] == 4.0


def test_cycle_profit_short_side_and_flip_through_flat():
    c = cycles(fill([(0, -1, 2.0, 100.0), (1, 1, 2.0, 90.0)]))
    assert c["pnl"].iloc[0] == 20.0
    c = cycles(fill([(0, 1, 1.0, 100.0), (1, -1, 3.0, 110.0), (2, 1, 2.0, 100.0)]))
    assert c["pnl"].tolist() == [10.0, 20.0]


def test_unrealised_loss_is_reported_when_closed_profit_hides_it():
    r = audit(fill([(0, 1, 1.0, 100.0), (1, 1, 1.0, 50.0), (2, -1, 2.0, 80.0)]))
    assert r["total_pnl"] == 10.0 and r["worst_unrealised"] == -50.0


def test_metatrader_export_drops_balance_rows_and_reads_both_ends():
    df = pd.DataFrame({"Open Time": ["2025-01-01 10:00", "2025-01-02 10:00", "2025-01-03 10:00"], "Type": ["balance", "buy", "sell"], "Volume": [None, 0.5, 1.0], "Symbol": ["", "XAUUSD", "XAUUSD"],
                       "Open Price": [None, 2000.0, 2100.0], "Close Time": [None, "2025-01-02 12:00", "2025-01-03 11:00"], "Close Price": [None, 2010.0, 2090.0], "Profit": [5000.0, 500.0, 1000.0]})
    f = from_roundtrips(df)
    assert len(f) == 4 and f["side"].tolist() == [1, -1, -1, 1]
    c = cycles(merge_fills(f))
    assert sorted(c["pnl"].tolist()) == [5.0, 10.0]


def test_hyperliquid_fills_keep_a_position_already_open():
    t = int(T.timestamp() * 1000)
    fl = [{"coin": "BTC", "time": t, "sz": "2", "px": "100", "side": "A", "startPosition": "2"}, {"coin": "@107", "time": t, "sz": "1", "px": "1", "side": "B", "startPosition": "0"}]
    f, st = from_hl_fills(fl)
    assert list(f["symbol"]) == ["BTC"] and st == {"BTC": 2.0}
    assert len(cycles(merge_fills(f), st)) == 1


def test_cannot_trade():
    src = Path("apex/provider_audit.py").read_text(encoding="utf-8")
    names = {n.module or "" for n in ast.walk(ast.parse(src)) if isinstance(n, ast.ImportFrom)}
    assert not any("execution" in m or "desk" in m or "live" in m for m in names) and "/exchange" not in src
