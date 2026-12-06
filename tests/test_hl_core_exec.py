"""The hl_core executor. A short without its spot is a naked bet, and there must be no way from here to real funds."""
import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from apex.desk.execution import MAX_SLICES, Fill, HyperliquidTestnetVenue, Order, PaperVenue, _cloid, slices
from apex.desk.risk import RiskLimits
from apex.live import hl_core_exec as hx
from apex.live import inflight
from apex.live import oms_switches as sw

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


@pytest.mark.parametrize("sleeve", [-0.03, 0.0, 0.02])
def test_a_rise_in_hype_sells_the_extra_spot_whatever_the_sleeve_holds_of_it(tmp_path, sleeve):
    v, s, _ = rig(tmp_path)
    p = {"BTC": -0.03, "ETH": 0.03, "HYPE": sleeve}
    hx.cycle(v, s, targets(perps=p), tmp_path, NOW)
    v, s, _ = rig(tmp_path, mids={**MIDS, "HYPE": 12.0})        # the spot is now worth more than the third it should be. A venue reads prices once per run
    r = hx.cycle(v, s, targets(as_of="2026-11-05", perps=p), tmp_path, NOW + pd.Timedelta(days=1))
    assert r["spot_orders"] and r["spot_orders"][-1]["side"] == -1
    assert abs(r["hedge_gap"]) < 0.003
    assert s.holding() * 12.0 / r["equity"] == pytest.approx(1 / 3, abs=0.003)


def test_a_flatten_sells_all_the_spot_when_the_sleeve_was_long_hype(tmp_path):
    v, s, _ = rig(tmp_path)
    t = targets(perps={"HYPE": 0.02})
    hx.cycle(v, s, t, tmp_path, NOW)
    (tmp_path / "FLATTEN").write_text("x", encoding="utf-8")
    r = hx.cycle(v, s, t, tmp_path, NOW + pd.Timedelta(days=1))
    assert r["status"] == "flattened" and v.account()[1] == {} and s.holding() == pytest.approx(0.0, abs=1e-9)


def test_a_refused_close_keeps_the_spot_that_backs_the_short(tmp_path):
    class Rejects(PaperVenue):
        def submit(self, o):
            return Fill(o.coin, False, error="rejected")

    v, s, _ = rig(tmp_path)
    t = targets(perps={"HYPE": -0.03})
    hx.cycle(v, s, t, tmp_path, NOW)
    held, short = s.holding(), v.account()[1]["HYPE"]
    (tmp_path / "FLATTEN").write_text("x", encoding="utf-8")
    v = Rejects(tmp_path, lambda: dict(MIDS), cost_bp=0.0)
    s = hx.PaperSpot(tmp_path, cost_bp=0.0)
    r = hx.cycle(v, s, t, tmp_path, NOW + pd.Timedelta(days=1))
    assert r["failed"] > 0 and v.account()[1]["HYPE"] == short
    assert s.holding() == pytest.approx(held)   # the sale can only follow the short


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
    assert ex.sent[0][5] == {"clientOrderId": "c", "slippage": "0.005"}                             # never ccxt's 5 % default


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


# ---- failures: what the runner does when the world does not cooperate ----

@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(hx, "CONFIRM_S", 0)


T0 = pd.Timestamp("2026-11-05 12:00:00")


def _rig_run(tmp_path, monkeypatch, mids, as_of, venue_cls=PaperVenue):
    monkeypatch.setattr(hx, "read_targets", lambda path=None: targets(as_of=as_of))
    monkeypatch.setattr(hx, "TARGETS", tmp_path / "exists.json")
    (tmp_path / "exists.json").write_text("{}")
    monkeypatch.setattr(hx, "build", lambda testnet, state: (venue_cls(state, lambda: mids, equity=10_000.0, cost_bp=0.0), hx.PaperSpot(state, cost_bp=0.0)))


def test_big_rise_on_stale_targets_still_cuts_the_hedge_and_only_the_hedge(tmp_path, monkeypatch):
    """A refused resize used to reset the trigger, leaving the short oversized until another 25 % move, near liquidation."""
    m = dict(MIDS)
    _rig_run(tmp_path, monkeypatch, m, "2026-11-04")
    hx.run(state=tmp_path, now=T0)
    before = PaperVenue(tmp_path, lambda: m, equity=10_000.0, cost_bp=0.0).account()[1]
    m["HYPE"] = MIDS["HYPE"] * 1.30
    later = NOW + pd.Timedelta(days=5)                                 # targets are now days old
    r = hx.run(state=tmp_path, now=later)
    assert r["status"] == "resized" and r["trigger"].startswith("HYPE moved")
    after = PaperVenue(tmp_path, lambda: m, equity=10_000.0, cost_bp=0.0).account()[1]
    assert abs(after["HYPE"]) < abs(before["HYPE"])
    assert after["BTC"] == pytest.approx(before["BTC"])                # the sleeve keeps its position
    assert hx.PaperSpot(tmp_path, cost_bp=0.0).holding() < 10_000 / 3 / MIDS["HYPE"]
    assert abs(r["hedge_gap"]) < hx.HEDGE_GAP_ALERT * 2
    assert hx._load(tmp_path / "risk.json")["hedge_ref"] == m["HYPE"]


def test_a_resize_that_fails_keeps_firing_next_hour(tmp_path, monkeypatch):
    m = dict(MIDS)

    class Rejects(PaperVenue):
        reject = False

        def submit(self, o):
            if Rejects.reject:
                return Fill(o.coin, False, error="rejected")
            return super().submit(o)

    _rig_run(tmp_path, monkeypatch, m, "2026-11-04", venue_cls=Rejects)
    hx.run(state=tmp_path, now=T0)
    ref = hx._load(tmp_path / "risk.json")["hedge_ref"]
    m["HYPE"] = MIDS["HYPE"] * 1.30
    Rejects.reject = True
    assert hx.run(state=tmp_path, now=T0 + pd.Timedelta(hours=1))["failed"] > 0
    assert hx._load(tmp_path / "risk.json")["hedge_ref"] == ref
    Rejects.reject = False
    r = hx.run(state=tmp_path, now=T0 + pd.Timedelta(hours=2))
    assert r["trigger"].startswith("HYPE moved") and r["failed"] == 0


def test_a_failed_hedge_is_tried_again_next_hour_not_next_day(tmp_path, monkeypatch):
    m = dict(MIDS)

    class FirstFails(PaperVenue):
        fail = True

        def submit(self, o):
            if FirstFails.fail and o.coin == "HYPE":
                return Fill(o.coin, False, error="rejected")
            return super().submit(o)

    _rig_run(tmp_path, monkeypatch, m, "2026-11-04", venue_cls=FirstFails)
    assert hx.run(state=tmp_path, now=T0)["failed"] == 1
    FirstFails.fail = False
    r = hx.run(state=tmp_path, now=T0 + pd.Timedelta(hours=1))
    assert r["status"] == "traded" and abs(r["hedge_gap"]) < hx.HEDGE_GAP_ALERT
    assert hx.run(state=tmp_path, now=T0 + pd.Timedelta(hours=2))["status"] == "watched"


def test_held_cycle_does_not_delay_the_next_trade_by_a_day(tmp_path, monkeypatch):
    m = dict(MIDS)
    _rig_run(tmp_path, monkeypatch, m, "2026-10-01")                   # stale
    assert hx.run(state=tmp_path, now=T0)["status"] == "held"
    monkeypatch.setattr(hx, "read_targets", lambda path=None: targets(as_of="2026-11-04"))
    assert hx.run(state=tmp_path, now=T0 + pd.Timedelta(hours=1))["status"] == "traded"


def test_crash_after_spot_buy_is_hedged_at_the_next_hour_without_buying_twice(tmp_path, monkeypatch):
    m = dict(MIDS)

    class Dies(PaperVenue):
        dead = True

        def tradable(self):
            if Dies.dead:
                raise ConnectionError("venue gone")
            return super().tradable()

    _rig_run(tmp_path, monkeypatch, m, "2026-11-04", venue_cls=Dies)
    r = hx.run(state=tmp_path, now=T0)
    assert r["status"] == "error"
    held = hx.PaperSpot(tmp_path, cost_bp=0.0).holding()
    assert held > 0
    assert any("stopped part way" in n for n in r["notes"])
    assert "error" in (tmp_path / "journal.jsonl").read_text(encoding="utf-8")   # written down even though it stopped
    Dies.dead = False
    r = hx.run(state=tmp_path, now=T0 + pd.Timedelta(hours=1))
    assert r["status"] == "traded" and abs(r["hedge_gap"]) < hx.HEDGE_GAP_ALERT
    assert hx.PaperSpot(tmp_path, cost_bp=0.0).holding() == pytest.approx(held)


class ScriptedVenue:
    """Equity from a list, one reading per account() call."""

    def __init__(self, readings):
        self.readings = list(readings)

    def mids(self):
        return {"HYPE": 10.0}

    def account(self):
        return self.readings.pop(0), {}


class NoSpot:
    def net_value(self, px):
        return 0.0


def test_one_bad_price_does_not_flatten_the_book():
    st = {"peak": 100.0, "day": "2026-11-05", "day_start": 100.0}
    v = ScriptedVenue([80.0, 99.5])
    assert hx.confirmed_halt(v, NoSpot(), 10.0, st, "2026-11-05", pause=lambda s: None) is None
    assert not st.get("tripped")


def test_a_real_loss_is_confirmed_and_stays_tripped():
    st = {"peak": 100.0, "day": "2026-11-05", "day_start": 100.0}
    v = ScriptedVenue([80.0, 81.0])
    assert "drawdown" in hx.confirmed_halt(v, NoSpot(), 10.0, st, "2026-11-05", pause=lambda s: None)
    assert st["tripped"]
    assert hx.confirmed_halt(ScriptedVenue([100.0]), NoSpot(), 10.0, st, "2026-11-05", pause=lambda s: None)


def test_limit_check_failing_on_the_venue_never_writes_a_false_state(tmp_path, monkeypatch):
    m = dict(MIDS)

    class Down(PaperVenue):
        def account(self):
            raise ConnectionError("api down")

    _rig_run(tmp_path, monkeypatch, m, "2026-11-04", venue_cls=Down)
    with pytest.raises(ConnectionError):
        hx.run(state=tmp_path, now=T0)
    assert not (tmp_path / "last_watch.json").exists()                 # the status view then says the limits are not being checked


# ---- the limit pass: runs before scoring, so scoring can never delay it ----

def _limit_rig(tmp_path, monkeypatch, prices, read=None):
    monkeypatch.setattr(hx, "read_targets", read or (lambda path=None: targets(as_of="2026-11-05", hedge=0.0, perps={"BTC": 0.4})))
    monkeypatch.setattr(hx, "build", lambda testnet, state: (PaperVenue(state, lambda: prices[0], equity=10_000.0, cost_bp=0.0), hx.PaperSpot(state, cost_bp=0.0)))


def _bad_file(path=None):
    raise json.JSONDecodeError("half a file", "", 0)


def test_limit_pass_leaves_the_daily_trade_for_after_scoring(tmp_path, monkeypatch):
    prices = [dict(MIDS)]
    _limit_rig(tmp_path, monkeypatch, prices)
    assert hx.run(state=tmp_path, now=NOW, limits_only=True)["status"] == "watched"
    assert not (tmp_path / "journal.jsonl").exists() and (tmp_path / "last_watch.json").exists()
    assert hx.run(state=tmp_path, now=NOW)["status"] == "traded"


def test_limit_pass_flattens_a_breach(tmp_path, monkeypatch):
    prices = [dict(MIDS)]
    _limit_rig(tmp_path, monkeypatch, prices)
    hx.run(state=tmp_path, now=NOW)
    prices[0] = {**MIDS, "BTC": 70.0}
    r = hx.run(state=tmp_path, now=NOW + pd.Timedelta(hours=1), limits_only=True)
    assert r["status"] == "flattened" and "drawdown" in r["trigger"]


def test_a_move_in_the_limit_pass_does_not_use_up_the_days_fresh_trade(tmp_path, monkeypatch):
    _run(tmp_path, monkeypatch, MIDS, T0)
    moved = {**MIDS, "HYPE": 13.0}
    later = T0 + pd.Timedelta(hours=21)                                # the daily trade is due in this hour too
    monkeypatch.setattr(hx, "read_targets", lambda path=None: targets(as_of="2026-11-05"))
    monkeypatch.setattr(hx, "build", lambda testnet, state: (PaperVenue(state, lambda: moved, equity=10_000.0, cost_bp=0.0), hx.PaperSpot(state, cost_bp=0.0)))
    first = hx.run(state=tmp_path, now=later, limits_only=True)
    assert "moved" in first["trigger"] and "-limit-" in first["cycle"] and first["cycle"].endswith(f"-limit-{first['ran'][14:16]}")     # a limit pass's ids carry the minute
    second = hx.run(state=tmp_path, now=later)
    assert second["trigger"] == "schedule" and second["cycle"] != first["cycle"]     # the same id would make the venue refuse its orders as repeats


def test_a_damaged_targets_file_cannot_stop_a_flatten(tmp_path, monkeypatch):
    prices = [dict(MIDS)]
    _limit_rig(tmp_path, monkeypatch, prices)
    hx.run(state=tmp_path, now=NOW)
    _limit_rig(tmp_path, monkeypatch, prices, read=_bad_file)
    prices[0] = {**MIDS, "BTC": 70.0}
    r = hx.run(state=tmp_path, now=NOW + pd.Timedelta(hours=1), limits_only=True)
    assert r["status"] == "flattened" and r["failed"] == 0
    assert not PaperVenue(tmp_path, lambda: prices[0], equity=10_000.0).account()[1]


def test_a_damaged_targets_file_never_means_trading_to_flat(tmp_path, monkeypatch):
    """Only a tripped limit may use the empty targets. A schedule or a move must not read them as an instruction to sell everything."""
    prices = [dict(MIDS)]
    _limit_rig(tmp_path, monkeypatch, prices)
    hx.run(state=tmp_path, now=NOW)
    lines = (tmp_path / "journal.jsonl").read_text().count("\n")
    _limit_rig(tmp_path, monkeypatch, prices, read=_bad_file)
    r = hx.run(state=tmp_path, now=NOW + pd.Timedelta(hours=21))
    assert r["status"] == "no_targets" and "JSONDecodeError" in r["reason"]
    assert (tmp_path / "journal.jsonl").read_text().count("\n") == lines


def test_one_venue_failing_does_not_stop_the_others_limits(monkeypatch):
    ran = []

    def fake(testnet=False, **kw):
        ran.append(testnet)
        if not testnet:
            raise ConnectionError("paper prices down")
        return {"status": "watched"}

    monkeypatch.setattr(hx, "run", fake)
    monkeypatch.setenv("APEX_HL_CORE_TESTNET", "1")
    with pytest.raises(RuntimeError, match="paper prices down"):
        hx.hourly(limits_only=True)
    assert ran == [False, True]


def test_targets_are_written_whole_or_not_at_all(tmp_path, monkeypatch):
    from apex.fund import hl_shadow
    path = tmp_path / "hl_core_targets.json"
    hl_shadow.save_targets(path, {"as_of": "old"})

    def crash(self, target):
        raise OSError("power cut")

    monkeypatch.setattr(Path, "replace", crash)
    with pytest.raises(OSError):
        hl_shadow.save_targets(path, {"as_of": "new"})
    assert json.loads(path.read_text(encoding="utf-8")) == {"as_of": "old"}


class _Resp:
    def __init__(self, code, body=None):
        import requests
        self.status_code, self.body, self._requests = code, body or {}, requests

    def raise_for_status(self):
        if self.status_code >= 400:
            raise self._requests.HTTPError(f"{self.status_code}", response=self)

    def json(self):
        return self.body


def test_prices_survive_a_short_outage_of_the_info_api():
    import requests
    seq = [_Resp(502), requests.ConnectionError("reset"), _Resp(429), _Resp(200, {"HYPE": "10", "@1": "5"})]
    waits = []

    def post(url, json, timeout):
        r = seq.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    assert hx.mainnet_mids(post, pause=waits.append) == {"HYPE": 10.0}
    assert waits == list(hx.MIDS_WAITS_S) and sum(waits) <= 90       # inside the hour, so the limits still run


def test_prices_give_up_after_the_waits_and_never_retry_a_client_error():
    import requests
    calls, waits = [], []

    def down(url, json, timeout):
        calls.append(1)
        return _Resp(502)
    with pytest.raises(requests.HTTPError):
        hx.mainnet_mids(down, pause=waits.append)
    assert len(calls) == len(hx.MIDS_WAITS_S) + 1 and waits == list(hx.MIDS_WAITS_S)
    calls.clear()
    with pytest.raises(requests.HTTPError):
        hx.mainnet_mids(lambda url, json, timeout: calls.append(1) or _Resp(400), pause=waits.append)
    assert len(calls) == 1


def test_paper_venue_reads_prices_again_before_a_limit_trips(tmp_path):
    """The confirming read must be a new read. A PaperVenue keeps its prices for the cycle, so without a refresh one bad print tripped a limit that stays until cleared by hand."""
    feed = [{"HYPE": 10.0}, {"HYPE": 5.0}, {"HYPE": 10.0}]
    v = PaperVenue(tmp_path, lambda: feed.pop(0) if len(feed) > 1 else feed[0], equity=1_000.0, cost_bp=0.0)
    v.s["qty"], v.s["px"] = {"HYPE": 50.0}, {"HYPE": 10.0}
    v.account()                                              # marked at 10
    v.refresh()
    bad = v.mids()["HYPE"]
    assert bad == 5.0
    st = {"peak": 1_000.0, "day": "2026-11-05", "day_start": 1_000.0}
    assert hx.confirmed_halt(v, NoSpot(), bad, st, "2026-11-05", pause=lambda s: None) is None
    assert not st.get("tripped")


def test_after_the_network_has_been_down_through_every_retry_later_reads_fail_at_once_until_it_has_had_time_to_come_back(monkeypatch):
    """2026-11-20: with the PC offline each runner spent about two minutes in retries and the hourly tick held the shared lock for 40 minutes."""
    import requests
    monkeypatch.setattr(hx, "_net_down_until", 0.0)
    now = [1000.0]
    calls, waits = [], []

    def down(url, json, timeout):
        calls.append(1)
        raise requests.ConnectionError("no route")
    with pytest.raises(requests.ConnectionError):
        hx.mainnet_mids(down, pause=waits.append, clock=lambda: now[0])
    assert len(calls) == len(hx.MIDS_WAITS_S) + 1
    calls.clear()
    with pytest.raises(requests.ConnectionError):                      # the next runner's read: no waits, no request
        hx.mainnet_mids(down, pause=waits.append, clock=lambda: now[0] + 60)
    assert calls == []
    now[0] += hx.NET_DOWN_S + 1                                         # later: tried again normally, and a good read works
    assert hx.mainnet_mids(lambda url, json, timeout: _Resp(200, {"HYPE": "10"}), pause=waits.append, clock=lambda: now[0]) == {"HYPE": 10.0}


def test_a_server_error_does_not_start_the_fast_fail_window(monkeypatch):
    import requests
    monkeypatch.setattr(hx, "_net_down_until", 0.0)
    with pytest.raises(requests.HTTPError):
        hx.mainnet_mids(lambda url, json, timeout: _Resp(502), pause=lambda s: None, clock=lambda: 0.0)
    assert hx._net_down_until == 0.0


# ------------------------------------------------------------------ Track 2 audit, 2026-11-27 (PR-L4): no false hedge gap, no new id for an unresolved order
CAP5 = RiskLimits(max_gross=2.0, max_coin=0.05, max_turnover=4.0, max_data_age_h=48.0)      # mainnet stack_core's limits (mainnet.MAX_GROSS, MAX_COIN, MAX_TURNOVER)
UNHEDGED = {"BTC": 0.03, "HYPE": -0.0757}                                                  # the sleeve's HYPE short is past the 5 % coin cap


def test_an_unhedged_book_capped_on_hype_counts_as_done_and_writes_no_hedge_gap(tmp_path):
    v, s, _ = rig(tmp_path)
    r = hx.cycle(v, s, targets(hedge=0.0, perps=UNHEDGED), tmp_path, NOW, limits=CAP5)
    assert r["status"] == "traded" and s.holding() == 0.0
    assert v.account()[1]["HYPE"] * MIDS["HYPE"] / r["equity"] == pytest.approx(-0.05, abs=1e-6)     # held at the cap
    assert r["hedge_gap"] == pytest.approx(0.0257, abs=1e-4)                                            # still recorded as measured
    assert r["hedge_sleeve"] is False and not any("HEDGE GAP" in n for n in r["notes"])
    assert hx.did_its_job(r)


def test_a_hedged_book_under_the_same_cap_still_counts_its_gap(tmp_path):
    v, s, _ = rig(tmp_path)
    r = hx.cycle(v, s, targets(perps=UNHEDGED), tmp_path, NOW, limits=CAP5)
    assert r["status"] == "traded" and r["hedge_sleeve"] is True and abs(r["hedge_gap"]) >= hx.HEDGE_GAP_ALERT
    assert any("HEDGE GAP" in n for n in r["notes"]) and not hx.did_its_job(r)


def test_a_hedge_turned_off_but_not_yet_unwound_still_counts_its_gap(tmp_path):
    class NoSale(hx.PaperSpot):
        def trade(self, side, qty, px, cloid):
            return (False, "rejected") if side < 0 else super().trade(side, qty, px, cloid)
    v, s, _ = rig(tmp_path, NoSale)
    hx.cycle(v, s, targets(), tmp_path, NOW)
    r = hx.cycle(v, s, targets(as_of="2026-11-05", hedge=0.0), tmp_path, NOW + pd.Timedelta(days=1))
    assert s.holding() > 0 and "HYPE" not in v.account()[1]                  # the short closed, the spot sale refused
    assert r["hedge_sleeve"] is True and any("HEDGE GAP" in n for n in r["notes"]) and not hx.did_its_job(r)


def test_has_hedge_sleeve_unless_nothing_is_hedged_or_meant_to_be():
    flat = targets(hedge=0.0)
    assert not hx.has_hedge_sleeve(flat, 0.0, 10.0, 30.0)
    assert not hx.has_hedge_sleeve(flat, 2.0, 10.0, 30.0)                    # $20 of spot dust, under the band
    assert hx.has_hedge_sleeve(flat, 4.0, 10.0, 30.0)                        # $40 still held: an unwind not finished
    assert hx.has_hedge_sleeve(targets(), 0.0, 10.0, 30.0)                   # a hedge wanted
    assert hx.has_hedge_sleeve({"hype_sleeve": {"spot_HYPE": 0.0, "perp_HYPE": -0.2}}, 0.0, 10.0, 30.0)
    for bad in ({}, {"hype_sleeve": None}, {"hype_sleeve": {"spot_HYPE": "x"}}, {"hype_sleeve": {"spot_HYPE": float("nan")}}):
        assert hx.has_hedge_sleeve(bad, 0.0, 10.0, 30.0)                     # unreadable: the gap check stays
    assert hx.has_hedge_sleeve(flat, float("nan"), 10.0, 30.0) and hx.has_hedge_sleeve(flat, 0.0, 10.0, float("nan"))


def test_did_its_job_skips_the_gap_only_for_a_pass_with_no_hedge_sleeve():
    rec = {"status": "traded", "failed": 0, "hedge_gap": 0.0257}
    assert not hx.did_its_job(rec)                                           # a record from before the key: the gap counts, as it did
    assert not hx.did_its_job({**rec, "hedge_sleeve": True})
    assert hx.did_its_job({**rec, "hedge_sleeve": False})
    for worse in ({"failed": 1}, {"gate": {"error": "PermissionError: 13"}}, {"status": "held"}, {"fills": [{"ok": False, "error": hx.MARGIN_SKIP}]}):
        assert not hx.did_its_job({**rec, "hedge_sleeve": False, **worse})  # the rest of the rule stands


def test_an_unhedged_book_capped_on_hype_trades_once_a_day_not_every_hour(tmp_path, monkeypatch):
    _rig_run(tmp_path, monkeypatch, dict(MIDS), "2026-11-04")
    monkeypatch.setattr(hx, "read_targets", lambda path=None: targets(as_of="2026-11-04", hedge=0.0, perps=UNHEDGED))
    monkeypatch.setattr(hx, "LIMITS", CAP5)
    r = hx.run(state=tmp_path, now=T0)
    assert r["status"] == "traded" and r["hedge_sleeve"] is False
    assert json.loads((tmp_path / "last_run.json").read_text(encoding="utf-8"))["last_traded"] == T0.isoformat()
    assert hx.run(state=tmp_path, now=T0 + pd.Timedelta(hours=1))["status"] == "watched"


@pytest.mark.parametrize("hedge", [False, True])
def test_stack_exec_unhedged_book_is_done_once_and_a_hedged_one_still_retries(tmp_path, monkeypatch, hedge):
    """stack_core's path (stack_exec.run hedge=False, mainnet's 5 % cap): done once, then watched. hedge=True under the same cap: not done."""
    from apex.live import stack_exec as se
    monkeypatch.setattr(se, "margin_modes", lambda *a, **k: {})
    monkeypatch.setattr(se, "usdc_rates", lambda *a, **k: {"supply": 0.03, "borrow": 0.05})
    monkeypatch.setattr(se, "LOCK", tmp_path / ".lock")
    for k in ("APEX_STACK_TESTNET", "HL_TESTNET_ADDRESS", "HL_TESTNET_KEY"):
        monkeypatch.delenv(k, raising=False)
    path, mids, wed = tmp_path / "targets.json", {"HYPE": 50.0, "BTC": 100.0}, pd.Timestamp("2026-11-11 09:00")
    path.write_text(json.dumps({"as_of": "2026-11-10", "binance_sleeve_perps": {"BTC": 0.02, "HYPE": -0.04},
                                "hype_sleeve": {"spot_HYPE": 0.33333, "perp_HYPE": -0.33333}}), encoding="utf-8")

    def go(now):
        v = se.FundedPaperVenue(tmp_path, lambda: mids, lambda: {c: 0.0 for c in mids}, now)
        return se.run(tmp_path, now, built=(v, hx.PaperSpot(tmp_path)), targets_path=path, limits=CAP5, hedge=hedge)
    r = go(wed)
    last = json.loads((tmp_path / "last_run.json").read_text(encoding="utf-8"))
    assert r["status"] == "traded" and r["hedge_sleeve"] is hedge and abs(r["hedge_gap"]) >= hx.HEDGE_GAP_ALERT
    if hedge:
        assert last["last_traded"] is None and any("HEDGE GAP" in n for n in r["notes"])
    else:
        assert last["last_traded"] == wed.isoformat() and not any("HEDGE GAP" in n for n in r["notes"])
        assert go(wed + pd.Timedelta(hours=1))["status"] == "watched"


BASE_ID = f"hlcore-2026-11-04-{NOW:%Y%m%d%H}"


def _sent(path, cid, coin, outcome=None, t=1000):
    inflight.record_open(path, [{"cloid": cid, "coin": coin, "side": 1, "qty": 1.0}], now_ms=t)
    if outcome:
        inflight.record_close(path, cid, outcome, now_ms=t + 1)


def test_a_closed_btc_id_does_not_give_eths_unresolved_order_a_new_id(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "CYCLE_ID_SUFFIX", True)
    p, v = tmp_path / inflight.INFLIGHT, PaperVenue(tmp_path, lambda: MIDS, equity=10_000.0, cost_bp=0.0)
    _sent(p, _cloid(BASE_ID, "BTC", "add"), "BTC", inflight.FILL)
    _sent(p, _cloid(BASE_ID, "ETH", "add"), "ETH")                                  # no answer: the venue may hold it
    _sent(p, _cloid(BASE_ID, "SOL", "add"), "SOL", inflight.ABSENT)                 # established as never there: neither open nor closed
    assert hx._next_cycle_id(BASE_ID, ["BTC", "ETH"], tmp_path, v) == BASE_ID     # was BASE_ID-2: ETH's repeat would have gone out
    inflight.record_close(p, _cloid(BASE_ID, "ETH", "add"), inflight.REJECT, now_ms=5000)
    assert hx._next_cycle_id(BASE_ID, ["BTC", "ETH"], tmp_path, v) == f"{BASE_ID}-2"


def test_an_unresolved_order_keeps_the_suffix_it_went_out_under(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "CYCLE_ID_SUFFIX", True)
    p, v = tmp_path / inflight.INFLIGHT, PaperVenue(tmp_path, lambda: MIDS, equity=10_000.0, cost_bp=0.0)
    _sent(p, _cloid(BASE_ID, "BTC", "add"), "BTC", inflight.FILL)
    _sent(p, _cloid(f"{BASE_ID}-2", "BTC", "add"), "BTC", inflight.FILL)
    _sent(p, _cloid(f"{BASE_ID}-2", "ETH", "reduce"), "ETH")
    assert hx._next_cycle_id(BASE_ID, ["BTC", "ETH"], tmp_path, v) == f"{BASE_ID}-2"     # was -3


def test_sliced_children_count_as_the_orders_they_are(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "CYCLE_ID_SUFFIX", True)
    p, v = tmp_path / inflight.INFLIGHT, PaperVenue(tmp_path, lambda: MIDS, equity=10_000.0, cost_bp=0.0)
    parent = _cloid(BASE_ID, "BTC", "add")
    kids = [o.cloid for o in slices(Order("BTC", 1, 10_000.0, False, 100.0, parent), hx.SLICE_USD)]
    assert len(kids) == MAX_SLICES and kids == list(hx._slice_ids(parent))       # the ids execution.slices gives
    _sent(p, kids[0], "BTC", inflight.FILL)
    assert hx._next_cycle_id(BASE_ID, ["BTC"], tmp_path, v) == f"{BASE_ID}-2"     # a filled child is a closed id (was BASE_ID: refused as repeats)
    _sent(p, kids[3], "BTC", t=2000)
    assert hx._next_cycle_id(BASE_ID, ["BTC"], tmp_path, v) == BASE_ID            # an unresolved child keeps the parent's ids


def test_mainnet_records_are_matched_under_their_wrapped_ids(tmp_path, monkeypatch):
    from apex.live import mainnet as M
    monkeypatch.setattr(sw, "CYCLE_ID_SUFFIX", True)
    book, sent, mn = tmp_path / "book", tmp_path / "sent_cloids.jsonl", SimpleNamespace(name="hyperliquid-mainnet")
    book.mkdir()
    wrap = lambda cid: M.order_cloid(cid).lower()
    _sent(sent, wrap(_cloid(BASE_ID, "BTC", "add")), "BTC", inflight.FILL)
    _sent(sent, wrap(hx._slice_ids(_cloid(BASE_ID, "ETH", "add"))[2]), "ETH")
    assert hx._next_cycle_id(BASE_ID, ["BTC", "ETH"], book, mn) == BASE_ID


def test_the_guard_never_holds_a_flatten_back(tmp_path, monkeypatch):
    """A flatten's orders are reduce-only closes from a fresh read: it takes new ids past an unresolved one, as before, and closes everything."""
    monkeypatch.setattr(sw, "CYCLE_ID_SUFFIX", True)
    v, s, _ = rig(tmp_path)
    v.s["qty"], v.s["px"] = {"BTC": 3.0, "ETH": -6.0}, dict(MIDS)
    p, flat_id = tmp_path / inflight.INFLIGHT, f"{BASE_ID}-flatten-{NOW:%M}"
    _sent(p, _cloid(flat_id, "BTC", "close"), "BTC", inflight.FILL)
    _sent(p, _cloid(flat_id, "ETH", "close"), "ETH")
    assert hx._next_cycle_id(flat_id, ["BTC", "ETH"], tmp_path, v) == flat_id                     # an ordinary pass would keep it
    assert hx._next_cycle_id(flat_id, ["BTC", "ETH"], tmp_path, v, flatten=True) == f"{flat_id}-2"
    (tmp_path / "FLATTEN").write_text("owner", encoding="utf-8")
    r = hx.cycle(v, s, targets(), tmp_path, NOW)
    assert r["status"] == "flattened" and r["cycle"] == f"{flat_id}-2" and v.account()[1] == {}


def test_a_full_pass_keeps_its_hour_id_while_another_coins_order_is_unresolved(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "CYCLE_ID_SUFFIX", True)
    v, s, _ = rig(tmp_path)
    p = tmp_path / inflight.INFLIGHT
    _sent(p, _cloid(BASE_ID, "BTC", "add"), "BTC", inflight.FILL)
    _sent(p, _cloid(BASE_ID, "ETH", "add"), "ETH")
    r = hx.cycle(v, s, targets(), tmp_path, NOW)
    assert r["cycle"] == BASE_ID and r["status"] == "traded"


class _ThrottledAfterCloses(PaperVenue):
    """DST seed 18: a FLATTEN pass whose close of `refuse` is turned down, after which the venue's reads answer 429."""
    refuse = frozenset()
    throttled = False
    throttles = True                                        # whether a fill starts the 429s

    def submit(self, o):
        if o.coin in self.refuse:
            return Fill(o.coin, False, error="rejected")
        fill = super().submit(o)
        self.throttled = self.throttles
        return fill

    def account(self):
        if self.throttled:
            raise RuntimeError("429 Too Many Requests")
        return super().account()


class _SpotThrottledAfterSale(hx.PaperSpot):
    """The spot leg's reads answer 429 once its sale has gone: the venue's read after the closes came back first."""
    throttled = False

    def trade(self, side, qty, px, cloid):
        out = super().trade(side, qty, px, cloid)
        self.throttled = side < 0
        return out

    def holding(self):
        if self.throttled:
            raise RuntimeError("429 Too Many Requests")
        return super().holding()


def _flatten_rig(tmp_path, spot_cls=hx.PaperSpot):
    m = dict(MIDS)
    v, s = _ThrottledAfterCloses(tmp_path, lambda: m, equity=10_000.0, cost_bp=0.0), spot_cls(tmp_path, cost_bp=0.0)
    hx.cycle(v, s, targets(), tmp_path, NOW)
    v.throttled = s.throttled = False                                                     # the book is built; the reads are up again
    assert {"BTC", "ETH", "HYPE"} <= set(v.account()[1])
    (tmp_path / "FLATTEN").write_text("x")
    v.refuse = frozenset({"ETH"})
    return v, s


def test_a_flatten_that_errors_after_some_closes_reports_what_may_be_open_and_the_next_pass_closes_it(tmp_path):
    """Regression since #479 (DST seed 18): the pass closed BTC and HYPE, ETH's close was refused, then the read after the closes hit
    a 429. It ended a plain "error" with no flatten_left. The read never came back, so every coin held at the pass's start is named."""
    v, s = _flatten_rig(tmp_path)
    r = hx.cycle(v, s, targets(), tmp_path, NOW + pd.Timedelta(days=1))
    assert r["flatten"] is True and r["status"] == "flatten_incomplete"
    assert set(r["flatten_left"]) == {"BTC", "ETH", "HYPE"} and r["unclosed"] == 3          # overstated: the post-close read failed
    assert any("cycle stopped part way" in n for n in r["notes"]) and any("FLATTEN INCOMPLETE" in n for n in r["notes"])
    assert set(v.s["qty"]) == {"ETH"}                                                      # what the venue really holds
    journal = [json.loads(x) for x in (tmp_path / "journal.jsonl").read_text().splitlines()]
    assert journal[-1]["status"] == "flatten_incomplete" and journal[-1]["flatten_left"] == r["flatten_left"]
    v.refuse, v.throttled, v.throttles = frozenset(), False, False                          # the venue recovers; FLATTEN is still set
    r2 = hx.cycle(v, s, targets(), tmp_path, NOW + pd.Timedelta(days=1, minutes=5))
    assert r2["status"] == "flattened" and v.account()[1] == {} and s.holding() == pytest.approx(0.0, abs=1e-9)


def test_a_flatten_that_errors_after_the_post_close_read_names_only_what_that_read_still_held(tmp_path):
    v, s = _flatten_rig(tmp_path, spot_cls=_SpotThrottledAfterSale)
    v.account = PaperVenue.account.__get__(v)                                               # the venue's reads stay up; the spot's fail
    r = hx.cycle(v, s, targets(), tmp_path, NOW + pd.Timedelta(days=1))
    assert r["status"] == "flatten_incomplete" and r["flatten_left"] == ["ETH"] and r["unclosed"] == 1


def test_a_cycle_error_without_a_flatten_stays_a_plain_error(tmp_path):
    m = dict(MIDS)
    v, s = _ThrottledAfterCloses(tmp_path, lambda: m, equity=10_000.0, cost_bp=0.0), hx.PaperSpot(tmp_path, cost_bp=0.0)
    r = hx.cycle(v, s, targets(), tmp_path, NOW)                                            # the first trade, then the read fails
    assert r["status"] == "error" and "flatten_left" not in r and "unclosed" not in r
