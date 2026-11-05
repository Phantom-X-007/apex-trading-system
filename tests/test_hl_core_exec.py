"""The hl_core executor. A short without its spot is a naked bet, and there must be no way from here to real funds."""
import ast
import json
from pathlib import Path

import pandas as pd
import pytest

from apex.desk.execution import HyperliquidTestnetVenue, PaperVenue
from apex.live import hl_core_exec as hx

NOW = pd.Timestamp("2026-11-06 01:00:00")
MIDS = {"HYPE": 10.0, "BTC": 100.0, "ETH": 50.0}


def targets(as_of="2026-11-04", hedge=1 / 3, perps=None):
    return {"as_of": as_of, "binance_sleeve_perps": {"BTC": -0.03, "ETH": 0.03} if perps is None else perps, "hype_sleeve": {"spot_HYPE": hedge, "perp_HYPE": -hedge}}


class BrokenSpot(hx.PaperSpot):
    def trade(self, side, qty, px, cloid):
        return False, "rejected"


def rig(tmp_path, spot_cls=hx.PaperSpot, mids=None, equity=10_000.0):
    m = dict(mids or MIDS)
    return PaperVenue(tmp_path, lambda: m, equity=equity, cost_bp=0.0), spot_cls(tmp_path, cost_bp=0.0), m


def test_first_cycle_builds_the_hedge_and_the_sleeve(tmp_path):
    v, s, _ = rig(tmp_path)
    r = hx.cycle(v, s, targets(), tmp_path, NOW)
    assert r["status"] == "traded" and s.holding() == pytest.approx(333.33, abs=0.1)
    pos = v.account()[1]
    assert pos["HYPE"] == pytest.approx(-s.holding(), rel=1e-6)
    assert pos["BTC"] == pytest.approx(-3.0) and pos["ETH"] == pytest.approx(6.0)


def test_failed_spot_order_opens_no_short(tmp_path):
    v, s, _ = rig(tmp_path, BrokenSpot)
    r = hx.cycle(v, s, targets(), tmp_path, NOW)
    assert "HYPE" not in v.account()[1] and s.holding() == 0.0
    assert v.account()[1]["BTC"] == pytest.approx(-3.0)
    assert any("spot buy failed" in n for n in r["notes"])


def test_short_is_capped_at_spot_held():
    assert hx.perp_targets(targets(), 0.1)["HYPE"] == pytest.approx(-0.1)
    assert hx.perp_targets(targets(), 0.9)["HYPE"] == pytest.approx(-1 / 3)
    assert hx.perp_targets(targets(), 0.0)["HYPE"] == 0.0
    both = hx.perp_targets(targets(perps={"HYPE": 0.02}), 0.5)     # the sleeve can also hold HYPE: the two add up
    assert both["HYPE"] == pytest.approx(0.02 - 1 / 3)


def test_second_cycle_at_target_sends_nothing(tmp_path):
    v, s, _ = rig(tmp_path)
    hx.cycle(v, s, targets(), tmp_path, NOW)
    r = hx.cycle(v, s, targets(as_of="2026-11-05"), tmp_path, NOW + pd.Timedelta(days=1))
    assert r["orders"] == [] and r["spot_orders"] == []


def test_leaving_the_hedge_closes_short_then_sells_spot(tmp_path):
    v, s, _ = rig(tmp_path)
    hx.cycle(v, s, targets(), tmp_path, NOW)
    r = hx.cycle(v, s, targets(as_of="2026-11-05", hedge=0.0), tmp_path, NOW + pd.Timedelta(days=1))
    assert "HYPE" not in v.account()[1] and s.holding() == pytest.approx(0.0, abs=1e-9)
    assert r["spot_orders"][-1]["side"] == -1


def test_stale_targets_hold_and_add_no_spot(tmp_path):
    v, s, _ = rig(tmp_path)
    r = hx.cycle(v, s, targets(as_of="2026-11-01"), tmp_path, NOW)
    assert r["status"] == "held" and "stale" in r["reason"] and s.holding() == 0.0 and v.account()[1] == {}


def test_halt_file_holds(tmp_path):
    v, s, _ = rig(tmp_path)
    (tmp_path / "HALT").write_text("x")
    r = hx.cycle(v, s, targets(), tmp_path, NOW)
    assert r["status"] == "held" and s.holding() == 0.0 and v.account()[1] == {}


def test_flatten_file_closes_both_legs(tmp_path):
    v, s, _ = rig(tmp_path)
    hx.cycle(v, s, targets(), tmp_path, NOW)
    (tmp_path / "FLATTEN").write_text("x")
    r = hx.cycle(v, s, targets(), tmp_path, NOW + pd.Timedelta(days=1))
    assert r["status"] == "flattened" and v.account()[1] == {} and s.holding() == pytest.approx(0.0, abs=1e-9)


def test_drawdown_flattens_and_stays_flat(tmp_path):
    v, s, _ = rig(tmp_path)
    t = targets(as_of="2026-11-05", hedge=0.0, perps={"BTC": 0.4})
    hx.cycle(v, s, t, tmp_path, NOW)
    v, s, _ = rig(tmp_path, mids={**MIDS, "BTC": 70.0})            # 30 % on a 0.4 weight: -12 % of equity. A venue reads prices once per run
    r = hx.cycle(v, s, t, tmp_path, NOW + pd.Timedelta(hours=2))
    assert r["status"] == "flattened" and v.account()[1] == {}
    v, s, _ = rig(tmp_path, mids={**MIDS, "BTC": 200.0})
    r = hx.cycle(v, s, t, tmp_path, NOW + pd.Timedelta(hours=4))
    assert r["status"] == "flattened" and v.account()[1] == {}     # stays flat until the state is cleared by hand


def test_day_loss_limit():
    st = {}
    assert hx.check_halt(100.0, st, "d1") is None
    assert "day loss" in hx.check_halt(96.5, st, "d1")


def test_new_day_resets_the_day_start_only():
    st = {}
    hx.check_halt(100.0, st, "d1")
    assert hx.check_halt(98.0, st, "d1") is None
    assert hx.check_halt(95.5, st, "d2") is None and st["day_start"] == 95.5 and st["peak"] == 100.0


def test_slippage_is_a_cost_on_both_sides():
    orders = [{"coin": "A", "mid": 100.0, "side": 1}, {"coin": "B", "mid": 100.0, "side": -1}]
    fills = [{"ok": True, "avg_px": 100.1}, {"ok": True, "avg_px": 99.9}]
    assert hx.slippage_bp(fills, orders) == {"A": 10.0, "B": 10.0}


def test_journal_records_each_cycle(tmp_path):
    v, s, _ = rig(tmp_path)
    hx.cycle(v, s, targets(), tmp_path, NOW)
    rows = [json.loads(x) for x in (tmp_path / "journal.jsonl").read_text(encoding="utf-8").splitlines()]
    assert rows[0]["venue"] == "paper" and rows[0]["orders"]


class FakeSpotExchange:
    def __init__(self, url="https://api.hyperliquid-testnet.xyz"):
        self.urls = {"api": {"public": url, "private": url}}
        self.markets = {}
        self.sent = []

    def load_markets(self):
        return {}

    def fetch_balance(self, params=None):
        return {"USDC": {"total": 100.0}, "HYPE": {"total": 3.0}}

    def amount_to_precision(self, s, a):
        return f"{a:.2f}"

    def price_to_precision(self, s, p):
        return f"{p:.3f}"

    def create_order(self, *a):
        self.sent.append(a)
        return {}


def test_testnet_spot_order_shape_and_values():
    ex = FakeSpotExchange()
    s = hx.TestnetSpot(HyperliquidTestnetVenue(exchange=ex))
    assert s.holding() == 3.0 and s.net_value(10.0) == 130.0
    assert s.trade(1, 2.0, 10.0, "c")[0] and ex.sent[0][:4] == ("HYPE/USDC", "market", "buy", 2.0)


def test_testnet_spot_stops_if_the_exchange_is_repointed():
    ex = FakeSpotExchange()
    s = hx.TestnetSpot(HyperliquidTestnetVenue(exchange=ex))
    ex.urls["api"]["private"] = "https://api.hyperliquid.xyz"
    with pytest.raises(RuntimeError, match="testnet"):
        s.trade(1, 2.0, 10.0, "c")
    assert ex.sent == []


def test_spot_order_ids_are_the_form_hyperliquid_requires(tmp_path):
    """A readable id here would be rejected by the venue: it must be 0x and 32 hex characters."""
    seen = []

    class Spy(hx.PaperSpot):
        def trade(self, side, qty, px, cloid):
            seen.append(cloid)
            return super().trade(side, qty, px, cloid)

    v, s, _ = rig(tmp_path, Spy)
    hx.cycle(v, s, targets(), tmp_path, NOW)
    assert len(seen) == 1 and seen[0].startswith("0x") and len(seen[0]) == 34
    int(seen[0], 16)


class PoorSpot(hx.PaperSpot):
    def free_cash(self):
        return 1000.0


def test_spot_wallet_short_of_cash_buys_what_it_can_and_says_so(tmp_path):
    v, s, _ = rig(tmp_path, PoorSpot)
    r = hx.cycle(v, s, targets(), tmp_path, NOW)
    assert s.holding() == pytest.approx(1000.0 / 10.1, rel=1e-6)
    assert v.account()[1]["HYPE"] == pytest.approx(-s.holding(), rel=1e-3)
    assert any("short of cash" in n for n in r["notes"]) and abs(r["hedge_gap"]) < 0.01


def test_hedge_gap_measures_only_the_hedge():
    t = targets(perps={"HYPE": 0.05})
    assert hx.hedge_gap(t, 100.0, -100.0 + 50.0, 10.0, 10_000.0) == pytest.approx(0.0)      # a 0.05 sleeve long is 50 HYPE at this size
    assert hx.hedge_gap(targets(), 100.0, 0.0, 10.0, 10_000.0) == pytest.approx(0.10)


def test_a_failed_short_is_written_down_as_a_gap(tmp_path):
    v, s, _ = rig(tmp_path)
    orig = v.submit

    def reject_hype(o):
        from apex.desk.execution import Fill
        return Fill(o.coin, False, error="rejected") if o.coin == "HYPE" else orig(o)

    v.submit = reject_hype
    r = hx.cycle(v, s, targets(), tmp_path, NOW)
    assert any("HEDGE GAP" in n for n in r["notes"]) and r["hedge_gap"] == pytest.approx(1 / 3, abs=0.001)


def _run(tmp_path, monkeypatch, mids, now, force=False):
    monkeypatch.setattr(hx, "read_targets", lambda path=None: targets(as_of=str((now - pd.Timedelta(days=1)).date())))
    monkeypatch.setattr(hx, "TARGETS", tmp_path / "exists.json")
    (tmp_path / "exists.json").write_text("{}")
    monkeypatch.setattr(hx, "build", lambda testnet, state: (PaperVenue(state, lambda: mids, equity=10_000.0, cost_bp=0.0), hx.PaperSpot(state, cost_bp=0.0)))
    return hx.run(state=tmp_path, now=now, force=force)


def test_hourly_call_watches_without_trading_then_trades_on_schedule(tmp_path, monkeypatch):
    assert _run(tmp_path, monkeypatch, MIDS, NOW)["status"] == "traded"
    assert _run(tmp_path, monkeypatch, MIDS, NOW + pd.Timedelta(hours=1))["status"] == "watched"
    assert _run(tmp_path, monkeypatch, MIDS, NOW + pd.Timedelta(hours=21))["trigger"] == "schedule"


def test_big_hype_move_resizes_both_legs_between_daily_cycles(tmp_path, monkeypatch):
    _run(tmp_path, monkeypatch, MIDS, NOW)
    r = _run(tmp_path, monkeypatch, {**MIDS, "HYPE": 13.0}, NOW + pd.Timedelta(hours=2))
    assert "moved" in r["trigger"] and r["status"] == "traded"
    assert abs(r["hedge_gap"]) < 0.01


def test_limit_breach_between_daily_cycles_flattens_within_the_hour(tmp_path, monkeypatch):
    monkeypatch.setattr(hx, "read_targets", lambda path=None: targets(as_of="2026-11-05", hedge=0.0, perps={"BTC": 0.4}))
    monkeypatch.setattr(hx, "TARGETS", tmp_path / "exists.json")
    (tmp_path / "exists.json").write_text("{}")
    prices = [dict(MIDS)]
    monkeypatch.setattr(hx, "build", lambda testnet, state: (PaperVenue(state, lambda: prices[0], equity=10_000.0, cost_bp=0.0), hx.PaperSpot(state, cost_bp=0.0)))
    hx.run(state=tmp_path, now=NOW)
    prices[0] = {**MIDS, "BTC": 70.0}
    r = hx.run(state=tmp_path, now=NOW + pd.Timedelta(hours=1))
    assert r["status"] == "flattened" and "drawdown" in r["trigger"]
    assert hx.run(state=tmp_path, now=NOW + pd.Timedelta(hours=2))["status"] == "watched"     # already flat: nothing to send, and it stays tripped


def test_no_mainnet_signing_path():
    """Prices may be read from mainnet in paper mode. Nothing here may sign for it."""
    src = Path("apex/live/hl_core_exec.py").read_text(encoding="utf-8")
    names = {n.names[0].name for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Import)} | {n.module or "" for n in ast.walk(ast.parse(src)) if isinstance(n, ast.ImportFrom)}
    assert not any("ccxt" in x or "eth_account" in x or "hyperliquid" in x for x in names)
    assert "/exchange" not in src and "privateKey" not in src and "mainnet" not in a_flags(src)


def a_flags(src: str) -> str:
    return " ".join(x for x in src.splitlines() if "add_argument" in x)
