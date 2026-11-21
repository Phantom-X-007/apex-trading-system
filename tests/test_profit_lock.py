"""The profit lock on stack_combo (apex/profit_lock.py): three registered paper variants, the paper stack's own prices and costs, a record
that cannot be rewritten, and no way to change what any stack decides."""
from __future__ import annotations

import ast
import inspect
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import requests

from apex import hl_scoreboard as sb
from apex import profit_lock as pl
from apex.desk.execution import SLIP_BP, TAKER_BP, Order, PaperVenue
from apex.fund import xyz_shadow as z
from apex.live import dynamic
from apex.live import hl_core_exec as hx
from apex.live import stack_exec as se

ROOT = Path(__file__).resolve().parents[1]
QTY = {"BTC": 1.0, "ETH": -100.0}
PX = {"BTC": 10_000.0, "ETH": 100.0, "HYPE": 50.0}
PERPS, SPOT = 20_000.0, 3_000.0                      # the book's perp notional and its HYPE spot at PX
BOOK_BP = PERPS * pl.PERP_COST_BP + SPOT * pl.SPOT_COST_BP


def mark(base: Path, t: str, equity: float, qty=QTY, spot_qty: float = 60.0) -> None:
    """stack_combo's paper book as a pass leaves it: the spot's cash offsets its value, so equity is the figure given."""
    base.mkdir(parents=True, exist_ok=True)
    (base / "paper_venue.json").write_text(json.dumps({"equity": equity, "qty": qty, "px": PX}), encoding="utf-8")
    (base / "paper_spot.json").write_text(json.dumps({"qty": spot_qty, "cash": -spot_qty * PX["HYPE"]}), encoding="utf-8")
    (base / "last_watch.json").write_text(json.dumps({"ran": pd.Timestamp(t).isoformat()}), encoding="utf-8")


class Trial:
    def __init__(self, tmp_path: Path):
        self.base, self.state, self.shadow = tmp_path / "combo", tmp_path / "lock", tmp_path / "shadow"

    def at(self, t: str, equity: float, **k) -> dict:
        mark(self.base, t, equity, **k)
        return pl.tick(pd.Timestamp(t), self.base, self.state, self.shadow)

    def st(self) -> dict:
        return json.loads((self.state / "state.json").read_text(encoding="utf-8"))

    def day(self, name: str) -> pd.Series:
        p = self.state / pl.HELD if name == "held" else self.shadow / f"{name}_daily.parquet"
        return pd.read_parquet(p)["net"]


def turn(equity: float) -> float:
    return BOOK_BP * 1e-4 / equity


# ------------------------------------------------------------------------------------------------ what is registered
def test_exactly_the_three_registered_variants_and_their_parameters():
    assert pl.VARIANTS == {"combo_lock_40": (0.0040, 0.0), "combo_lock_25": (0.0025, 0.0), "combo_ratchet_40": (0.0040, 0.5)}
    assert pl.BOOKS == ("combo_lock_40", "combo_lock_25", "combo_ratchet_40")
    assert pl.FALL_BACK == 0.5 and pl.START == pd.Timestamp("2026-11-18")


def test_prices_costs_and_limits_are_the_paper_stacks_own():
    assert pl.BASE == se.STATE_COMBO == dynamic.COMBO_STATE == Path(se.runner_args("stack_combo")["state"])
    assert pl.PERP_COST_BP == TAKER_BP + SLIP_BP == inspect.signature(PaperVenue.__init__).parameters["cost_bp"].default
    assert "cost_bp" not in inspect.signature(se.FundedPaperVenue.__init__).parameters          # the stack's venue takes PaperVenue's default
    assert pl.SPOT_COST_BP == inspect.signature(hx.PaperSpot.__init__).parameters["cost_bp"].default
    assert pl.HEDGE_COIN == hx.HEDGE_COIN and pl.TRANSFER == sb.TRANSFER
    assert (pl.WEEKS, pl.MAX_DD, pl.MIN_SHARPE) == (z.WEEKS["overnight"], z.MAX_DD, z.MIN_SHARPE)
    assert pl.SHADOW == z.STATE


def test_a_scale_change_costs_what_the_paper_venue_and_spot_charge_for_the_same_orders(tmp_path):
    now = pd.Timestamp("2026-11-18 03:00")
    mids = {"BTC": 100.0, "ETH": 10.0, "HYPE": 50.0}
    v, spot = se.FundedPaperVenue(tmp_path, lambda: mids, lambda: {}, now), hx.PaperSpot(tmp_path)
    v.submit(Order("BTC", 1, 80.0, False, 100.0, "a"))
    v.submit(Order("ETH", -1, 700.0, False, 10.0, "b"))
    v.submit(Order("HYPE", -1, 66.0, False, 50.0, "c"))
    spot.trade(1, 66.0, 50.0, "d")
    before = hx._equity(v, spot, 50.0)                               # marks and saves the book, as a pass's watch does
    hx._save(tmp_path / "last_watch.json", {"ran": now.isoformat()})
    m, why = pl.read_mark(tmp_path)
    assert why == "" and m["equity"] == pytest.approx(before) and m["t"] == now
    for c, q in list(v.account()[1].items()):                         # flat, as the stack's own flatten: every perp closed, the spot sold
        v.submit(Order(c, -1 if q > 0 else 1, abs(q), True, mids[c], "x" + c))
    spot.trade(-1, spot.holding(), 50.0, "y")
    paid = before - hx._equity(v, spot, 50.0)
    assert paid == pytest.approx(m["turn"] * before) and paid == pytest.approx((8000 + 7000 + 3300) * 6.5e-4 + 3300 * 9e-4)
    assert v.account()[1] == {} and spot.holding() == 0


# ------------------------------------------------------------------------------------------------ the rule
def test_the_first_mark_anchors_and_its_day_is_never_scored(tmp_path):
    t = Trial(tmp_path)
    assert pl.tick(pd.Timestamp("2026-11-17 22:00"), t.base, t.state, t.shadow) == {"status": "waiting", "reason": "stack_combo's paper book has not run yet"}
    r = t.at("2026-11-17 22:07", 10_000.0)
    assert r["status"] == "anchored" and r["first_scored_day"] == "2026-11-18" and set(r["verdicts"].values()) == {"COLLECTING"}
    for h, eq in ((23, 10_050.0), (23.5, 10_010.0)):                 # +0.5 % then back to +0.1 %: the anchor day decides nothing
        r = t.at(str(pd.Timestamp("2026-11-17") + pd.Timedelta(hours=h)), eq)
        assert r["status"] == "before_start" and set(r["scales"].values()) == {1.0}
    t.at("2026-11-18 00:07", 10_010.0)
    assert not (t.shadow / "combo_lock_40_daily.parquet").exists() and not (t.state / pl.HELD).exists()
    late = Trial(tmp_path / "late")                                    # a hook loaded after START scores from the next whole day
    assert late.at("2026-11-20 10:07", 10_000.0)["first_scored_day"] == "2026-11-21"


def test_a_lock_goes_flat_at_half_the_peak_pays_for_the_book_and_is_back_the_next_day(tmp_path):
    t = Trial(tmp_path)
    t.at("2026-11-17 23:07", 10_000.0)
    assert t.at("2026-11-18 00:07", 10_010.0)["status"] == "scored"          # the day's first mark: its gain is measured from here
    assert t.at("2026-11-18 01:07", 10_010.0 * 1.005)["peak"] == pytest.approx(0.005)
    r = t.at("2026-11-18 02:07", 10_010.0 * 1.003)                            # +0.30 %: above half of +0.50 %
    assert set(r["scales"].values()) == {1.0} and r["events"] == []
    eq3 = 10_010.0 * 1.0024
    r = t.at("2026-11-18 03:07", eq3)                                         # +0.24 %: at or under half
    assert r["scales"] == {"combo_lock_40": 0.0, "combo_lock_25": 0.0, "combo_ratchet_40": 0.5} and len(r["events"]) == 3
    r = t.at("2026-11-18 04:07", 9_934.0)                                     # the fall the lock is for
    assert r["scales"] == {"combo_lock_40": 0.0, "combo_lock_25": 0.0, "combo_ratchet_40": 0.5} and r["events"] == []
    r = t.at("2026-11-19 00:07", 9_950.0)
    assert set(r["scales"].values()) == {1.0} and r["events"] == ["stored 2026-11-18"]
    t.at("2026-11-19 01:07", 9_960.0)
    t.at("2026-11-20 00:07", 9_970.0)
    flat = eq3 / 10_000.0 * (1 - turn(eq3))
    half = eq3 / 10_000.0 * (1 - 0.5 * turn(eq3)) * (1 + 0.5 * (9_934.0 / eq3 - 1))
    want = {"held": [9_934.0 / 10_000.0 - 1, 9_960.0 / 9_934.0 - 1],
            "combo_lock_40": [flat - 1, (1 - turn(9_950.0)) * 9_960.0 / 9_950.0 - 1],
            "combo_lock_25": [flat - 1, (1 - turn(9_950.0)) * 9_960.0 / 9_950.0 - 1],
            "combo_ratchet_40": [half - 1, (1 + 0.5 * (9_950.0 / 9_934.0 - 1)) * (1 - 0.5 * turn(9_950.0)) * 9_960.0 / 9_950.0 - 1]}
    for name, nets in want.items():
        d = t.day(name)
        assert list(d.index) == [pd.Timestamp("2026-11-18"), pd.Timestamp("2026-11-19")], name
        assert d.tolist() == pytest.approx(nets, abs=1e-12), name
    v = t.st()["variants"]
    assert v["combo_lock_40"]["locks"] == 1 and v["combo_lock_40"]["costs"] == pytest.approx(turn(eq3) + turn(9_950.0))
    assert v["combo_ratchet_40"]["costs"] == pytest.approx(0.5 * turn(eq3) + 0.5 * turn(9_950.0)) and v["combo_lock_40"]["locked"] is None
    s = json.loads((t.shadow / pl.SUMMARY).read_text(encoding="utf-8"))
    assert s["combo_lock_40"]["days"] == 2 and s["combo_lock_40"]["locks"] == 1 and s["held"]["days"] == 2
    assert s["combo_lock_40"]["against_held"] == pytest.approx(s["combo_lock_40"]["total_return"] - s["held"]["total_return"], abs=2e-5)


def test_each_variant_arms_at_its_own_level_and_the_ratchet_cuts_once(tmp_path):
    t = Trial(tmp_path)
    t.at("2026-11-17 23:07", 10_000.0)
    t.at("2026-11-18 00:07", 10_000.0)
    t.at("2026-11-18 01:07", 10_030.0)                                        # +0.30 %: arms the 0.25 % lock only
    r = t.at("2026-11-18 02:07", 10_014.0)
    assert r["scales"] == {"combo_lock_40": 1.0, "combo_lock_25": 0.0, "combo_ratchet_40": 1.0}
    t.at("2026-11-18 03:07", 10_060.0)                                        # +0.60 %: a new peak; the lock that went flat stays flat today
    r = t.at("2026-11-18 04:07", 10_029.0)
    assert r["scales"] == {"combo_lock_40": 0.0, "combo_lock_25": 0.0, "combo_ratchet_40": 0.5}
    r = t.at("2026-11-18 05:07", 9_990.0)                                     # lower still: the ratchet is not cut again and never goes flat
    assert r["scales"]["combo_ratchet_40"] == 0.5 and r["events"] == []
    assert {n: v["locks"] for n, v in t.st()["variants"].items()} == {"combo_lock_40": 1, "combo_lock_25": 1, "combo_ratchet_40": 1}


@pytest.mark.parametrize("fall, locked", [(10_020.5, False), (10_020.0, True), (10_019.5, True), (9_990.0, True)])
def test_the_fall_back_is_half_the_peak_and_a_gain_never_reached_arms_nothing(tmp_path, fall, locked):
    t = Trial(tmp_path)
    t.at("2026-11-17 23:07", 10_000.0)
    t.at("2026-11-18 00:07", 10_000.0)
    t.at("2026-11-18 01:07", 10_040.0)                                        # +0.40 %: exactly the level
    assert (t.at("2026-11-18 02:07", fall)["scales"]["combo_lock_40"] == 0.0) is locked
    u = Trial(tmp_path / "under")
    u.at("2026-11-17 23:07", 10_000.0)
    u.at("2026-11-18 00:07", 10_000.0)
    u.at("2026-11-18 01:07", 10_024.0)                                        # +0.24 %: under both levels
    assert set(u.at("2026-11-18 02:07", 9_900.0)["scales"].values()) == {1.0}


def test_a_mark_already_seen_changes_nothing(tmp_path):
    t = Trial(tmp_path)
    t.at("2026-11-17 23:07", 10_000.0)
    t.at("2026-11-18 00:07", 10_000.0)
    t.at("2026-11-18 01:07", 10_050.0)
    before = {p: p.read_bytes() for p in sorted(tmp_path.rglob("*")) if p.is_file()}
    for _ in range(2):
        assert pl.tick(pd.Timestamp("2026-11-18 01:30"), t.base, t.state, t.shadow) == {"status": "no_new_mark", "mark": "2026-11-18T01:07:00"}
    mark(t.base, "2026-11-18 00:30", 9_000.0)                                  # an older mark is not a new one either
    assert pl.step(t.base, t.state, t.shadow)["status"] == "no_new_mark"
    mark(t.base, "2026-11-18 01:07", 10_050.0)
    assert {p: p.read_bytes() for p in sorted(tmp_path.rglob("*")) if p.is_file()} == before
    assert len((t.state / "journal.jsonl").read_text(encoding="utf-8").splitlines()) == 2


def test_a_stored_day_is_never_rewritten_and_a_retry_after_a_crash_adds_nothing(tmp_path):
    t = Trial(tmp_path)
    t.at("2026-11-17 23:07", 10_000.0)
    t.at("2026-11-18 00:07", 10_000.0)
    t.at("2026-11-18 01:07", 10_020.0)
    saved = (t.state / "state.json").read_bytes()
    t.at("2026-11-19 00:07", 10_030.0)
    first = t.day("combo_lock_40").copy()
    (t.state / "state.json").write_bytes(saved)                                # the state save was lost: the same mark is taken again
    mark(t.base, "2026-11-19 00:07", 10_500.0)                                 # and even a different figure cannot change the stored day
    pl.tick(pd.Timestamp("2026-11-19 00:07"), t.base, t.state, t.shadow)
    pd.testing.assert_series_equal(t.day("combo_lock_40"), first)
    assert len(pl.append_days(t.shadow / "combo_lock_40_daily.parquet", pd.Series([0.5], index=[pd.Timestamp("2026-11-18")]))) == 1


def test_hours_and_days_with_no_mark_hold_the_scale_and_store_no_day(tmp_path):
    t = Trial(tmp_path)
    t.at("2026-11-17 23:07", 10_000.0)
    t.at("2026-11-18 09:07", 10_000.0)                                        # the PC was off: the day starts at its first mark
    t.at("2026-11-18 10:07", 10_050.0)
    assert t.at("2026-11-18 11:07", 10_020.0)["scales"]["combo_lock_40"] == 0.0
    r = t.at("2026-11-21 05:07", 9_800.0)                                     # off for two days: flat through the gap, back at the first mark
    assert r["scales"]["combo_lock_40"] == 1.0 and "stored 2026-11-18" in r["events"]
    t.at("2026-11-22 00:07", 9_800.0)
    d, h = t.day("combo_lock_40"), t.day("held")
    assert list(d.index) == list(h.index) == [pd.Timestamp("2026-11-18"), pd.Timestamp("2026-11-21")]
    assert h.iloc[1] == pytest.approx(9_800.0 / 10_020.0 - 1) and d.iloc[1] == pytest.approx(-turn(9_800.0))


def test_a_reset_of_the_paper_book_is_not_a_return(tmp_path):
    t = Trial(tmp_path)
    t.at("2026-11-17 23:07", 10_000.0)
    t.at("2026-11-18 00:07", 10_000.0)
    t.at("2026-11-18 01:07", 10_030.0)
    (t.base / "journal.jsonl").write_text(json.dumps({"ran": "2026-11-18T02:00:00", "event": "reset"}) + "\n", encoding="utf-8")   # HL_EDGE 95: said
    r = t.at("2026-11-18 02:07", 5_015.0)                                     # the book re-funded at half: the day's +0.30 % carries on
    assert r["gain"] == pytest.approx(0.003) and set(r["scales"].values()) == {1.0} and "reset" in r["events"][0]
    t.at("2026-11-19 00:07", 5_015.0)
    assert t.day("held").iloc[0] == pytest.approx(0.003) and t.day("combo_lock_40").iloc[0] == pytest.approx(0.003)


def test_it_waits_rather_than_score_a_book_it_cannot_read_whole(tmp_path, monkeypatch):
    t = Trial(tmp_path)
    mark(t.base, "2026-11-18 01:07", 10_000.0)
    (t.base / "paper_venue.json").write_text("{not json", encoding="utf-8")
    assert pl.step(t.base, t.state, t.shadow)["status"] == "waiting"
    mark(t.base, "2026-11-18 01:07", -5.0)
    assert "not positive" in pl.step(t.base, t.state, t.shadow)["reason"]
    mark(t.base, "2026-11-18 01:07", 10_000.0)
    real, seen = pl._load, []

    def racing(path):                                                         # a pass writes last_watch.json between the first read and the last
        seen.append(Path(path).name)
        d = real(path)
        return {"ran": "2026-11-18T01:12:00"} if seen.count("last_watch.json") == 2 and Path(path).name == "last_watch.json" else d
    monkeypatch.setattr(pl, "_load", racing)
    assert pl.read_mark(t.base) == (None, "stack_combo's paper book was being written")
    assert not t.state.exists()
    monkeypatch.setattr(pl, "_load", real)
    t.at("2026-11-18 01:07", 10_000.0)
    (t.state / "state.json").write_text("{torn", encoding="utf-8")            # its own damaged state stops it: it does not start the trial again
    with pytest.raises(ValueError):
        t.at("2026-11-18 02:07", 10_010.0)
    assert (t.state / "state.json").read_text(encoding="utf-8") == "{torn"


# ------------------------------------------------------------------------------------------------ the verdict and where it is read
def test_the_verdict_is_xyz_shadows_twelve_week_rule_with_stack_combo_to_beat():
    rng = np.random.default_rng(7)
    idx = pd.date_range("2026-11-18", periods=90, freq="D")
    start = pd.Timestamp("2026-11-18")
    for k in range(40):
        daily = pd.Series(rng.normal(0.001 * (k % 3 - 0.5), 0.004 + 0.004 * (k % 4), 90), index=idx)
        held = pd.Series(rng.normal(0.0005, 0.006, 90), index=idx)
        for now in (start + pd.Timedelta(days=30), start + pd.Timedelta(days=83), start + pd.Timedelta(days=84), start + pd.Timedelta(days=120)):
            for h in (held, None):
                assert pl.verdict(daily, now, h, start) == z.verdict("overnight", daily, now, h, start)
    up = pd.Series(0.002, index=idx) + pd.Series(rng.normal(0, 0.001, 90), index=idx)
    late = start + pd.Timedelta(weeks=12)
    assert pl.verdict(up, late - pd.Timedelta(days=1), None, start)["verdict"] == "COLLECTING"
    assert pl.verdict(up, late, None, start)["verdict"] == "CANDIDATE"
    assert pl.verdict(up, late, up * 1.5 + 0.001, start)["verdict"] == "FAILED"            # a gain that stack_combo unlocked beat is not a result
    assert pl.verdict(pd.Series([-0.06, -0.05], index=idx[:2]), start + pd.Timedelta(days=3), None, start)["verdict"] == "FAILED"
    assert pl.verdict(pd.Series(dtype=float), late, None, start) == {"weeks": 12, "total_return": 0.0, "max_dd": 0.0, "worst_day": 0.0, "verdict": "COLLECTING"}


def test_the_record_is_where_the_scoreboard_and_the_app_read_forward_books(tmp_path):
    t = Trial(tmp_path)
    t.at("2026-11-17 23:07", 10_000.0)
    for d in range(18, 23):
        t.at(f"2026-11-{d} 00:07", 10_000.0 + d)
        t.at(f"2026-11-{d} 12:07", 10_040.0 + d)
    s = json.loads((t.shadow / pl.SUMMARY).read_text(encoding="utf-8"))
    assert {k for k, v in s.items() if isinstance(v, dict) and "verdict" in v} == set(pl.BOOKS)      # hl_scoreboard.verdicts' own test of a book
    assert s["start"] == "2026-11-18" and s["capital"] == 0 and s["ran"] == "2026-11-22T12:07:00"
    for n in pl.BOOKS:
        row = sb.row(n, n, t.shadow)                                          # the scoreboard's reader of <book>_daily.parquet
        assert row["days"] == 4 and row["total"] == pytest.approx(s[n]["total_return"], abs=1e-5)
        assert {"verdict", "weeks", "total_return", "max_dd", "worst_day"} <= set(s[n]) and s[n]["verdict_weeks"] == 12      # what data.paper_books reads
    assert sorted(p.name for p in t.shadow.iterdir()) == sorted([pl.SUMMARY] + [f"{n}_daily.parquet" for n in pl.BOOKS])
    out = pl.lines(t.shadow)
    assert len(out) == 6 and all(any(n in ln for ln in out) for n in pl.BOOKS)
    assert pl.lines(tmp_path / "none") == ["Profit lock on stack_combo: not started"]


# ------------------------------------------------------------------------------------------------ it cannot trade, and no stack decides differently
def test_the_module_has_no_venue_no_order_no_network_and_no_lock():
    src = (ROOT / "apex" / "profit_lock.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            mods.add("." * node.level + (node.module or ""))
    assert mods == {"__future__", "json", "pathlib", "typing", "pandas", ".backtest.metrics", ".forward_bars"}   # forward_bars: statistics only
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not names & {"submit", "submit_many", "create_order", "create_orders", "trade", "Executioner", "Order", "requests", "post", "ccxt", "state_lock", "environ"}
    writes = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "attr", getattr(n.func, "id", "")) in ("_save", "append_days", "open")]
    assert len(writes) == 6                                                    # state.json twice, the held day, a variant's day, the journal, the summary
    reader = inspect.getsource(pl.read_mark)                                   # the stack's folder appears only in read_mark's four reads
    assert reader.count("base /") == src.count("base /") == 4 and "_save" not in reader and "open(" not in reader and ".write" not in reader


def _stack_world(monkeypatch, root: Path, calls: list) -> None:
    """A fresh folder as the repo root, with stack_combo's real runner arguments and no network."""
    root.mkdir()
    monkeypatch.chdir(root)

    def no_network(*a, **k):
        calls.append(a)
        raise requests.ConnectionError("tests have no network")
    monkeypatch.setattr(requests, "post", no_network)
    monkeypatch.setattr(requests, "get", no_network)
    monkeypatch.setattr(se, "margin_modes", lambda *a, **k: {})
    monkeypatch.setattr(se, "usdc_rates", lambda *a, **k: {"supply": 0.03, "borrow": 0.05})
    monkeypatch.setattr(hx, "CONFIRM_S", 0)


def _sleeve(name: str, as_of: str, perps: dict) -> None:
    p = Path("state/fund/hl_shadow") / f"{name}_targets.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"as_of": as_of, "perps": perps}), encoding="utf-8")


def _run_stack_combo(with_lock: bool) -> list:
    """Two days of stack_combo's paper passes (limit pass, then the hour's pass, as the tick runs them) on prices that rise and fall back,
    with a sleeve that changes its mind. with_lock: the profit lock's tick before and after every pass, on its default paths."""
    kw = se.runner_args("stack_combo")
    Path("state/fund/hl_shadow").mkdir(parents=True)
    se.TARGETS_N.write_text(json.dumps({"as_of": "2026-11-17", "capital": 0, "binance_sleeve_perps": {"BTC": 0.15, "ETH": -0.15, "SOL": 0.05},
                                        "hype_sleeve": {"spot_HYPE": 0.33333, "perp_HYPE": -0.33333}}), encoding="utf-8")
    _sleeve("trend", "2026-11-17", {"BTC": 0.2, "DOGE": -0.1})
    _sleeve("ml", "2026-11-17", {"ETH": 0.1})
    recs = []
    t0 = pd.Timestamp("2026-11-17 22:07")                                      # a Tuesday: no weekend fade in these hours
    for h in range(52):
        now = t0 + pd.Timedelta(hours=h)
        up = 1 + 0.012 * np.sin(h / 4.0)                                        # the book's longs rise, then give it back, each day
        mids = {"BTC": 100.0 * up, "ETH": 10.0 / up, "SOL": 20.0 * up, "DOGE": 0.1 / up, "HYPE": 50.0 * (1 + 0.004 * np.cos(h / 3.0))}
        if h == 20:
            _sleeve("trend", "2026-11-18", {"BTC": -0.2, "DOGE": 0.1})          # the sleeve flips: traded within the hour
        if h == 30:
            Path(kw["state"], "FLATTEN").write_text("x", encoding="utf-8")     # the operator flattens for an hour
        if h == 31:
            Path(kw["state"], "FLATTEN").unlink()
        for limits_only in (True, False):
            if with_lock:
                pl.tick(now)
            v = se.FundedPaperVenue(Path(kw["state"]), lambda m=mids: m, lambda: {"BTC": 1e-5, "ETH": -2e-5, "HYPE": 3e-5}, now)
            r = se.run(now=now, limits_only=limits_only, force=h == 40 and not limits_only, built=(v, hx.PaperSpot(Path(kw["state"]))), **kw)
            recs.append(json.dumps(r, sort_keys=True, default=str))
            if with_lock:
                pl.tick(now)
    return recs


def _tree() -> dict:
    return {str(p.relative_to("state")).replace("\\", "/"): p.read_bytes() for p in sorted(Path("state").rglob("*")) if p.is_file()}


def test_stack_combo_decides_byte_for_byte_the_same_with_the_profit_lock_loaded_and_running(tmp_path, monkeypatch):
    calls: list = []
    _stack_world(monkeypatch, tmp_path / "plain", calls)
    plain_recs, plain = _run_stack_combo(False), _tree()
    _stack_world(monkeypatch, tmp_path / "locked", calls)
    wiring = {m.__name__: {k: id(v) for k, v in vars(m).items()} for m in (se, hx, dynamic)}
    locked_recs, locked = _run_stack_combo(True), _tree()
    assert locked_recs == plain_recs                                           # every pass returned the same decision, orders and fills
    own = {"fund/profit_lock/state.json", "fund/profit_lock/journal.jsonl", "fund/profit_lock/" + pl.HELD, "fund/hl_shadow/" + pl.SUMMARY} | {
        f"fund/hl_shadow/{n}_daily.parquet" for n in pl.BOOKS}
    assert set(locked) - set(plain) == own and set(plain) <= set(locked)
    for name, data in plain.items():
        assert locked[name] == data, name                                      # journal, venue, spot, risk, last_run, the allocator's files: identical
    assert not calls
    # the scenario is not empty: the stack traded, flipped a sleeve, was flattened and re-entered, and the lock itself fired and was scored
    journal = [json.loads(ln) for ln in plain["hl_core_exec/stack_combo/journal.jsonl"].decode().splitlines()]
    assert sum(1 for j in journal if j.get("orders")) >= 4 and any(j.get("flatten") for j in journal)
    st = json.loads(locked["fund/profit_lock/state.json"])
    assert any(v["locks"] for v in st["variants"].values()) and len(pd.read_parquet(Path("state/fund/hl_shadow/combo_lock_25_daily.parquet"))) == 2
    assert {m.__name__: {k: id(v) for k, v in vars(m).items()} for m in (se, hx, dynamic)} == wiring      # nothing in the stack's modules was replaced
