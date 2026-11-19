"""Lane H (audit of 2026-11-18, the testnet copy's paper shadow): each finding asserted the way it must now behave. Stand-in exchange and
paper venues only: nothing here reaches a network or the live state."""
import json
import tempfile
from pathlib import Path

import pandas as pd
import pytest

from apex.app import trading as T
from apex.desk import execution as X
from apex.desk.execution import Order, PaperVenue
from apex.live import hl_core_exec as hx
from apex.live import stack_exec as s
from apex.live import stack_testnet as tn
from tests.test_stack_exec import BASE, KEYS, MIDS, SAT, TN_MIDS, FakeEx, Setup, tn_open, tn_run


@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path):
    for k in ("APEX_STACK_TESTNET", "HL_TESTNET_ADDRESS", "HL_TESTNET_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(s, "margin_modes", lambda *a, **k: {})
    monkeypatch.setattr(s, "usdc_rates", lambda *a, **k: {"supply": 0.03, "borrow": 0.05})
    monkeypatch.setattr(s, "LOCK", tmp_path / ".lock")
    monkeypatch.setattr(hx, "CONFIRM_S", 0)
    monkeypatch.setattr(tn, "FORCE_FILE", tmp_path / "FORCE")


MODES = {"BTC": {"mode": "cross", "lev": 40, "delisted": False}, "ETH": {"mode": "cross", "lev": 25, "delisted": False}}


def _shadow_leg(tmp_path, ex, monkeypatch):
    """ETH's opening finds no testnet book, so the shadow carries the strategy's ETH short; then the book is back near mainnet's price."""
    monkeypatch.setitem(TN_MIDS, "ETH", 10.0)
    monkeypatch.setattr(s, "margin_modes", lambda *a, **k: MODES)
    ex.books = {"ETH": [[], []]}
    tn_run(tmp_path, ex)
    tn_run(tmp_path, ex, now=SAT + pd.Timedelta(hours=1))
    t = tmp_path / "stack_c" / "testnet"
    sh = lambda: json.loads((t / "shadow" / "paper_venue.json").read_text())["qty"]
    leg = sh()["ETH"]
    assert leg < 0 and "ETH" not in ex.pos
    ex.books = {"ETH": [[{"px": "9.999", "sz": "1000000", "n": 1}], [{"px": "10.001", "sz": "1000000", "n": 1}]]}
    (t / tn.NO_BOOK).write_text(json.dumps({"ETH": SAT.isoformat()}))
    return t, sh, leg


# ------------------------------------------------------------------------------------------------ H2: readmit after the cycle
def test_a_readmit_whose_every_account_order_fails_leaves_the_leg_on_the_shadow(tmp_path, monkeypatch):
    """2026-11-17 14:20: six legs (~$34k) closed on the shadow, every account order NetworkError, held nowhere for about 11 hours."""
    class NetworkError(Exception):
        pass

    class Down(FakeEx):
        down = False

        def create_order(self, sym, kind, side, amount, price, params):
            if self.down:
                raise NetworkError("hyperliquid POST https://api.hyperliquid-testnet.xyz/exchange")
            return super().create_order(sym, kind, side, amount, price, params)
    ex = Down()
    t, sh, leg = _shadow_leg(tmp_path, ex, monkeypatch)
    ex.down = True
    r = tn_run(tmp_path, ex, now=SAT + pd.Timedelta(hours=23))
    eth = [f for o, f in zip(r["orders"], r["fills"]) if o["coin"] == "ETH"]
    assert eth and not any(f["ok"] for f in eth) and "NetworkError" in eth[0]["error"]
    assert sh()["ETH"] == pytest.approx(leg) and "ETH" not in ex.pos                     # the whole leg is still held, on the shadow
    assert r["testnet"]["readmit_kept"] == ["ETH"] and "returned" not in r["testnet"]


def test_a_readmit_the_account_takes_in_part_keeps_the_rest_on_the_shadow(tmp_path, monkeypatch):
    """GRASS 2026-11-18 01:20: $9.3k closed on the shadow, $3.0k opened on the account; XPL and AERO the same."""
    class Part(FakeEx):
        part = False

        def create_order(self, sym, kind, side, amount, price, params):
            if self.part and sym.startswith("ETH/") and not params.get("reduceOnly"):
                amount *= 0.32                                       # the book held a third of it
            return super().create_order(sym, kind, side, amount, price, params)
    ex = Part()
    t, sh, leg = _shadow_leg(tmp_path, ex, monkeypatch)
    ex.part = True
    r = tn_run(tmp_path, ex, now=SAT + pd.Timedelta(hours=23))
    assert ex.pos["ETH"] == pytest.approx(0.32 * leg, rel=0.03)
    assert sh()["ETH"] == pytest.approx(leg - ex.pos["ETH"], rel=1e-6)                   # only what the account filled left the shadow
    assert ex.pos["ETH"] + sh()["ETH"] == pytest.approx(leg, rel=1e-6)
    assert r["testnet"]["readmit_kept"] == ["ETH"] and json.loads((t / tn.HANDOFF).read_text())["split"] == ["ETH"]


def test_a_market_whose_book_fails_again_after_coming_back_is_not_brought_back_within_hours(tmp_path, monkeypatch):
    """nowhere.py's loop: back to the account, its book fails, the account closes it, the shadow reopens it, readmit brings it back."""
    monkeypatch.setattr(s, "margin_modes", lambda *a, **k: MODES)
    ex = FakeEx()
    v, _ = tn_open(tmp_path, ex)
    now = pd.Timestamp(v.pass_now)
    hx._save(v.state / tn.READMIT_BACKOFF, {"ETH": {"n": 0, "back_at": (now - pd.Timedelta(hours=3)).isoformat()}})
    v._mark_no_book("ETH")                                           # an opening on the account found no book again
    b = json.loads((v.state / tn.READMIT_BACKOFF).read_text())["ETH"]
    assert b["n"] == 1 and pd.Timestamp(b["until"]) == now + pd.Timedelta(hours=tn.READMIT_BACKOFF_H)
    v.listed.discard("ETH")
    v._m = None
    assert v.submit(Order("ETH", -1, 5.0, False, 10.0, "0x1")).ok   # the shadow carries it again
    ex.books = {"ETH": [[{"px": "10.199", "sz": "1000000", "n": 1}], [{"px": "10.201", "sz": "1000000", "n": 1}]]}
    (v.state / tn.NO_BOOK).write_text(json.dumps({"ETH": (now - pd.Timedelta(hours=5)).isoformat()}))
    assert v.readmit(now + pd.Timedelta(hours=3)) == []              # its book looks fine, but it waits out its backoff
    assert v.readmit(now + pd.Timedelta(hours=25)) == ["ETH"]
    hx._save(v.state / tn.READMIT_BACKOFF, {"ETH": {"n": 1, "back_at": (now - pd.Timedelta(days=8)).isoformat()}})
    v._mark_no_book("ETH")                                           # a week and more on the account: an ordinary no-book, no backoff
    assert "until" not in json.loads((v.state / tn.READMIT_BACKOFF).read_text())["ETH"]


# ------------------------------------------------------------------------------------------------ H3: the shadow's marks and funding
def test_a_paper_fill_books_the_move_since_the_last_mark():
    """markloss.py: a GRASS short closed before the pass's first look lost $503 of P&L; a sliced order lost the moves between slices."""
    d = Path(tempfile.mkdtemp())
    zero = lambda: {"GRASS": 0.0}
    v = s.FundedPaperVenue(d, lambda: {"GRASS": 0.40357}, zero, pd.Timestamp("2026-11-18T05:20"), equity=0.0)
    v.account()
    v.submit(Order("GRASS", -1, 21341.0, False, 0.40357, "0xa"))
    v.account()
    e0 = v.s["equity"]
    v2 = s.FundedPaperVenue(d, lambda: {"GRASS": 0.38}, zero, pd.Timestamp("2026-11-18T09:20"), equity=0.0)
    v2.submit(Order("GRASS", 1, 21341.0, True, 0.38, "0xb"))
    v2.account()
    assert v2.s["equity"] == pytest.approx(e0 + 21341.0 * (0.40357 - 0.38) - 21341.0 * 0.38 * 6.5e-4)
    d2, m = Path(tempfile.mkdtemp()), {"HYPE": 68.50}
    v3 = s.FundedPaperVenue(d2, lambda: dict(m), lambda: {"HYPE": 0.0}, pd.Timestamp("2026-11-18T02:20"), equity=0.0)
    v3.account()
    kids = [68.50, 68.56, 68.52, 68.53, 68.55]
    for k, px in enumerate(kids):
        m["HYPE"] = px
        v3.refresh()
        v3.submit(Order("HYPE", -1, 588.872, False, px, f"0x{k}"))
    v3.account()
    q, pnl = 0.0, 0.0
    for a, b in zip(kids, kids[1:]):
        q -= 588.872
        pnl += q * (b - a)
    assert v3.s["equity"] == pytest.approx(pnl - sum(588.872 * p * 6.5e-4 for p in kids))


def test_a_failed_save_during_a_paper_fill_leaves_no_position_for_a_later_save(monkeypatch):
    """savefail.py: the fill raised, no fill line was written, and the pass's later account() saved the position anyway."""
    d = Path(tempfile.mkdtemp())
    v = s.FundedPaperVenue(d, lambda: {"BTC": 90000.0, "HYPE": 68.0}, lambda: {"BTC": 0.0, "HYPE": 0.0}, pd.Timestamp("2026-11-18T09:20"), equity=0.0)
    v.account()
    real, calls = X.replace_retry, []

    def once(a, b):
        calls.append(1)
        if len(calls) == 1:
            raise PermissionError("[WinError 5] Access is denied")
        return real(a, b)
    monkeypatch.setattr(X, "replace_retry", once)
    with pytest.raises(PermissionError):
        v.submit(Order("BTC", 1, 0.1, False, 90000.0, "0x1"))
    assert "BTC" not in v.s["qty"]
    v.account()
    assert "BTC" not in json.loads((d / "paper_venue.json").read_text())["qty"]


def test_settling_a_returned_leg_marks_the_shadow_and_charges_its_funding_first(tmp_path, monkeypatch):
    monkeypatch.setattr(s, "margin_modes", lambda *a, **k: MODES)
    ex = FakeEx()
    v, _ = tn_open(tmp_path, ex)
    v.listed.discard("ETH")
    v._m = None
    v.shadow.account()
    assert v.submit(Order("ETH", -1, 5.0, False, 10.0, "0x1")).ok
    v.shadow.rates_fn = lambda: {"ETH": 0.001}                      # the short receives 0.1 %/h
    v.shadow.now = v.shadow.now + pd.Timedelta(hours=4)              # four hours since the shadow's last look
    paid = float(v.shadow.s.get("funding_paid", 0.0))
    v.__dict__["returning"] = {"ETH": {"qty": -5.0, "at": SAT.isoformat()}}
    v.listed.add("ETH")
    v.settle_returns()
    assert float(v.shadow.s["funding_paid"]) == pytest.approx(paid - 5.0 * 10.0 * 0.001 * 4)


# ------------------------------------------------------------------------------------------------ M2: each market's own leverage
def test_margin_use_by_each_markets_own_leverage_is_a_diagnostic_and_the_decision_stays_flat(tmp_path):
    """Lane H M2, then its review, 6: the per-market figure is shown (last_run margin_use_coinlev); the fit and the 0.90 watch keep the flat
    model until the owner approves the change."""
    t = {"binance_sleeve_perps": {"BTC": 0.5, "ZRO": 0.5}, "hype_sleeve": {"spot_HYPE": 1.0}}
    low = {"BTC": {"mode": "cross", "lev": 40}, "ZRO": {"mode": "cross", "lev": 3}}
    flat = (1.0 / s.PERP_LEV + 1.0 / s.HYPE_LEV) / s.HYPE_LTV
    assert s.margin_use(t, low) == pytest.approx(flat)                                   # the decision: unchanged
    assert s.margin_use(t, low, coin_lev=True) == pytest.approx((0.5 / 5 + 0.5 / 3 + 1.0 / s.HYPE_LEV) / s.HYPE_LTV)
    assert s.perp_lev("BTC", {}) == s.PERP_LEV and s.perp_lev("X", {"X": {"lev": 0}}) == s.PERP_LEV
    u = Setup(tmp_path)
    u.go(pd.Timestamp("2026-11-08 09:00"))
    last = json.loads((tmp_path / "last_run.json").read_text())
    assert last["margin_use_coinlev"] == pytest.approx(last["margin_use"], abs=1e-3)    # no market under 5x here: the same figure


def test_last_run_shows_the_margin_line_the_hourly_watch_acts_on(tmp_path):
    u = Setup(tmp_path)
    u.go(pd.Timestamp("2026-11-08 09:00"))
    assert json.loads((tmp_path / "last_run.json").read_text())["margin_trigger"] == s.MARGIN_CAP == 0.90


# ------------------------------------------------------------------------------------------------ M4: the shadow's own pass when the account is out of reach
def test_when_the_testnet_cannot_start_the_shadow_still_trades_its_own_legs_and_never_the_accounts(tmp_path):
    state = tmp_path / "stack_c"
    t = state / tn.SUB
    t.mkdir(parents=True)
    tn._status(t, {"ran": "2026-11-08T08:00:00", "status": "ok", "account": {"equity": 10_000.0, "at": "2026-11-08T08:00:00", "pos": {"BTC": 1.0},
                                                                              "marks": {"BTC": MIDS["BTC"]}, "gear": 1.0}})
    hx._save(t / tn.OWNED, {"perp": {"BTC": 1.0}})                  # the account's leg, as last seen
    hx._save(t / tn.NO_BOOK, {"ETH": SAT.isoformat()})               # ETH is the shadow's market today
    targets = tmp_path / "targets.json"
    targets.write_text(json.dumps(BASE), encoding="utf-8")

    def no_network(url, **kw):
        raise ConnectionError("no route")
    r = tn.run_testnet("stack_c", {"state": state, "targets_path": targets}, s.run, now=SAT, env=KEYS, post=no_network, exchange=object(),
                       mids_fn=lambda: MIDS, rates_fn=lambda: {c: 0.0 for c in MIDS})
    assert r["status"] == "fallback_paper" and r["shadow_pass"]["status"] == "traded"
    qty = json.loads((t / "shadow" / "paper_venue.json").read_text())["qty"]
    assert qty["ETH"] < 0 and "BTC" not in qty                       # the shadow's leg traded; the account's left as it is
    line = [json.loads(x) for x in (t / "journal.jsonl").read_text().splitlines()][-1]
    assert line["venue"] == "paper shadow only" and "BTC" in line["skipped"]
    assert json.loads((t / "last_run.json").read_text()).get("last_traded") is None   # the account's part is still due
    fills = [json.loads(x) for x in (t / tn.SHADOW_FILLS).read_text().splitlines()]
    assert {f["coin"] for f in fills} >= {"ETH"} and all(f["note"] == "shadow-only pass" for f in fills)


def test_without_an_account_value_on_record_no_shadow_pass_runs(tmp_path):
    state = tmp_path / "stack_c"
    (state / tn.SUB).mkdir(parents=True)
    called = []
    r = tn.run_testnet("stack_c", {"state": state}, lambda **k: called.append(k) or {}, now=SAT, env=KEYS,
                       post=lambda url, **kw: (_ for _ in ()).throw(ConnectionError("x")), exchange=object())
    assert r["status"] == "fallback_paper" and r["shadow_pass"]["status"] == "skipped" and not called


# ------------------------------------------------------------------------------------------------ M5: the research cost model
def test_the_shadow_charges_the_research_models_tiered_costs(tmp_path):
    assert X.tiered_cost_bp("BTC") == 6.5 and X.tiered_cost_bp("GRASS") == 10.5 and X.tiered_cost_bp("xyz:GOLD") == 10.0
    ex = FakeEx()
    v, _ = tn_open(tmp_path, ex)
    v.listed.discard("ETH")
    v._m = None
    e0 = float(v.shadow.s["equity"])
    assert v.submit(Order("ETH", -1, 5.0, False, 10.0, "0x1")).ok
    assert float(v.shadow.s["equity"]) == pytest.approx(e0 - 5.0 * MIDS["ETH"] * 6.5e-4)       # ETH: a large coin
    line = json.loads((v.state / tn.SHADOW_FILLS).read_text().splitlines()[-1])
    assert line["cost_bp"] == 6.5
    assert PaperVenue(Path(tempfile.mkdtemp()), lambda: {}).fill_cost_bp("GRASS") == 6.5          # the paper runners keep the flat cost


def test_the_desk_prices_each_shadow_fill_at_its_own_cost():
    q, avg, realized, cost, vol, n = T._walk(0.0, 0.0, [(1, 100.0, 1.0, 10.5), (-1, 100.0, 1.0, None)], 6.5)
    assert cost == pytest.approx(100.0 * 10.5e-4 + 100.0 * 6.5e-4) and n == 2


# ------------------------------------------------------------------------------------------------ low: the shadow's fills follow its book
def test_a_runner_handover_carries_the_shadows_fill_lines(tmp_path):
    root = tmp_path / "hl_core_exec"
    old, new = root / "stack_max" / tn.SUB, root / "stack_combo" / tn.SUB
    old.mkdir(parents=True)
    hx._save(old / tn.OWNED, {"perp": {}})
    (old / tn.SHADOW_FILLS).write_text('{"coin": "ETH"}\n', encoding="utf-8")
    new.mkdir(parents=True)
    (new / tn.SHADOW_FILLS).write_text('{"coin": "BTC"}\n', encoding="utf-8")
    assert tn.handover(new, "stack_combo", SAT) == "stack_max"
    assert [json.loads(x)["coin"] for x in (new / tn.SHADOW_FILLS).read_text().splitlines()] == ["BTC", "ETH"]
    assert tn.SHADOW_FILLS in json.loads((new / tn.HANDOVER).read_text())["files"]


# ------------------------------------------------------------------------------------------------ the review of lane H
def _outage(tmp_path, pos=None, peak=None):
    state = tmp_path / "stack_c"
    t = state / tn.SUB
    t.mkdir(parents=True)
    tn._status(t, {"ran": "2026-11-08T08:00:00", "status": "ok", "testnet_markets": ["BTC", "ETH", "HYPE"],
                   "account": {"equity": 10_000.0, "at": "2026-11-08T08:00:00", "gear": 1.0, "pos": pos or {"BTC": 1.0}, "marks": {"BTC": MIDS["BTC"]}}})
    hx._save(t / tn.OWNED, {"perp": pos or {"BTC": 1.0}})
    hx._save(t / tn.NO_BOOK, {"ETH": SAT.isoformat()})
    if peak:
        hx._save(t / "risk.json", {"peak": peak, "day": "2026-11-08", "day_start": peak})
    targets = tmp_path / "targets.json"
    targets.write_text(json.dumps(BASE), encoding="utf-8")

    def go(now, mids=None):
        m = dict(mids or MIDS)
        return tn.run_testnet("stack_c", {"state": state, "targets_path": targets}, s.run, now=now, env=KEYS,
                              post=lambda url, **kw: (_ for _ in ()).throw(ConnectionError("no route")), exchange=object(),
                              mids_fn=lambda: m, rates_fn=lambda: {c: 0.0 for c in m})
    return t, go


def test_the_shadow_only_pass_runs_every_hour_of_an_outage_and_stops_a_day_after_the_account_was_seen(tmp_path):
    """Review of lane H, 1: the first fallback status dropped real_equity, so the second hour ran nothing."""
    from apex import hl_status as hs
    t, go = _outage(tmp_path)
    assert go(SAT)["shadow_pass"]["status"] == "traded"
    for h in (1, 2, 23):
        assert go(SAT + pd.Timedelta(hours=h))["shadow_pass"]["status"] in ("watched", "traded")
    st = json.loads((t / tn.STATUS).read_text())
    assert st["account"]["equity"] == 10_000.0 and st["last_ok"] == "2026-11-08T08:00:00"
    r = go(SAT + pd.Timedelta(hours=24))                            # 25 hours since the account was seen
    assert r["shadow_pass"]["status"] == "expired"
    _, bad = hs.testnet_lines("stack_c", tmp_path / "stack_c", SAT + pd.Timedelta(hours=24))
    assert any("shadow-only pass expired" in b for b in bad)


def test_the_account_estimate_starts_from_the_prices_saved_with_its_value(tmp_path, monkeypatch):
    """Review of lane H, 2: marks from the last trading journal line against a value from a later watched pass counted BTC's move twice."""
    import tests.test_stack_exec as TS
    ex = FakeEx()
    tn_run(tmp_path, ex)
    up = {**MIDS, "BTC": 110.0}
    monkeypatch.setattr(TS, "MIDS", up)
    r = tn_run(tmp_path, ex, now=SAT + pd.Timedelta(hours=1))      # an ok pass that only watched
    assert r["status"] == "watched"
    t = tmp_path / "stack_c" / "testnet"
    acct = json.loads((t / tn.STATUS).read_text())["account"]
    assert acct["marks"]["BTC"] == 110.0 and acct["pos"] == {c: q for c, q in ex.pos.items() if q} and acct["at"] == (SAT + pd.Timedelta(hours=1)).isoformat()
    sh = s.FundedPaperVenue(t / "shadow", lambda: up, lambda: {c: 0.0 for c in up}, SAT + pd.Timedelta(hours=1), equity=0.0)
    v = tn.ShadowOnlyVenue(sh, acct["equity"], acct["pos"], acct["marks"], 1.0, set())
    eq, _ = v.account()
    assert eq == pytest.approx(acct["equity"] + sh.s["equity"])      # no move since the value was read: nothing added


def test_a_shadow_only_pass_judges_limits_on_a_copy_and_a_trip_flattens_the_shadow_only(tmp_path):
    """Review of lane H, 3."""
    from apex import hl_status as hs
    t, go = _outage(tmp_path, pos={"BTC": 100.0}, peak=10_000.0)
    go(SAT)                                                          # the shadow's own legs open
    sh = lambda: json.loads((t / "shadow" / "paper_venue.json").read_text())["qty"]
    assert sh().get("ETH", 0) < 0
    risk0 = (t / "risk.json").read_text()
    go(SAT + pd.Timedelta(hours=1), mids={**MIDS, "ETH": MIDS["ETH"] * 0.999})
    assert (t / "risk.json").read_text() == risk0                   # the estimate set no peak and no day start
    r = go(SAT + pd.Timedelta(hours=2), mids={**MIDS, "BTC": 60.0})  # the account's BTC, as estimated, 40 % down: the whole book past 25 %
    assert r["shadow_pass"]["status"] == "tripped" and (t / tn.SHADOW_TRIP).exists()
    assert not {c: q for c, q in sh().items() if q} and not json.loads((t / "risk.json").read_text()).get("tripped")
    assert go(SAT + pd.Timedelta(hours=3))["shadow_pass"]["status"] == "tripped" and not {c: q for c, q in sh().items() if q}
    _, bad = hs.testnet_lines("stack_c", tmp_path / "stack_c", SAT + pd.Timedelta(hours=3))
    assert any("shadow-only pass tripped" in b for b in bad)


def test_an_ok_pass_clears_a_shadow_only_trip(tmp_path):
    ex = FakeEx()
    t = tmp_path / "stack_c" / "testnet"
    t.mkdir(parents=True)
    hx._save(t / tn.SHADOW_TRIP, {"tripped": "drawdown 40%"})
    tn_run(tmp_path, ex)
    assert not (t / tn.SHADOW_TRIP).exists()
    assert json.loads((t / tn.STATUS).read_text())["testnet_markets"] == ["BTC", "ETH"]


def test_the_shadow_only_pass_trades_markets_the_testnet_does_not_list(tmp_path):
    """Review of lane H, low: the last testnet market list, kept at each ok pass, tells the shadow-only pass which markets are the shadow's."""
    t, go = _outage(tmp_path)
    st = json.loads((t / tn.STATUS).read_text())
    tn._status(t, {**st, "testnet_markets": ["BTC", "HYPE"]})       # ETH not listed on the testnet: the shadow's market
    hx._save(t / tn.NO_BOOK, {})
    go(SAT)
    assert json.loads((t / "shadow" / "paper_venue.json").read_text())["qty"]["ETH"] < 0


def test_a_held_pass_margin_cut_leaves_weekend_legs_held_under_an_unreadable_fade(tmp_path, monkeypatch):
    """Review of lane H, 4: the margin branch listed every held coin, so the fade's placeholder (weight 0) closed the weekend legs."""
    u = Setup(tmp_path)
    sun = pd.Timestamp("2026-11-08")
    u.go(sun + pd.Timedelta(hours=1))
    u.go(sun + pd.Timedelta(hours=20, minutes=6))
    fade = {c: v for c, v in u.qty().items() if c.startswith("xyz:")}
    assert fade
    monkeypatch.setattr(s, "fade_targets", lambda *a, **k: (_ for _ in ()).throw(OSError("the bar store is locked")))
    monkeypatch.setattr(s, "held_margin_use", lambda *a, **k: 0.95)
    r, _ = u.go(pd.Timestamp("2026-11-08 23:06"))
    assert r["status"] == "error" and {c: v for c, v in u.qty().items() if c.startswith("xyz:")} == fade
    assert not any(o["coin"].startswith("xyz:") for o in r.get("orders") or [])


def test_the_backoff_count_is_kept_through_recent_churn_and_one_refusal_counts_once(tmp_path, monkeypatch):
    """Review of lane H, low."""
    monkeypatch.setattr(s, "margin_modes", lambda *a, **k: MODES)
    ex = FakeEx()
    v, _ = tn_open(tmp_path, ex)
    hx._save(v.state / tn.READMIT_BACKOFF, {"ETH": {"n": 3, "back_at": (pd.Timestamp(v.pass_now) - pd.Timedelta(hours=1)).isoformat()}})
    v.__dict__["returning"] = {"ETH": {"qty": -5.0, "at": pd.Timestamp(v.pass_now).isoformat()}}
    v._mark_no_book("ETH")                                           # the returning leg's opening found no book: settle counts it, not this
    assert json.loads((v.state / tn.READMIT_BACKOFF).read_text())["ETH"]["n"] == 3
    v.listed.discard("ETH")
    v.__dict__.pop("returning")
    v._m = None
    assert v.submit(Order("ETH", -1, 5.0, False, 10.0, "0x1")).ok
    v.listed.add("ETH")
    v.__dict__["returning"] = {"ETH": {"qty": -5.0, "at": pd.Timestamp(v.pass_now).isoformat()}}
    assert v.settle_returns() == ([], ["ETH"], [])
    assert json.loads((v.state / tn.READMIT_BACKOFF).read_text())["ETH"]["n"] == 4                   # once
    v.listed.add("ETH")
    v.__dict__["returning"] = {"ETH": {"qty": -5.0, "at": pd.Timestamp(v.pass_now).isoformat()}}
    ex.pos["ETH"] = -5.0
    assert v.settle_returns() == (["ETH"], [], [])
    assert json.loads((v.state / tn.READMIT_BACKOFF).read_text())["ETH"]["n"] == 4                   # moved whole soon after: the count is kept,
    # so a churning market's wait keeps growing (review, round 4); only a whole move long after the last refusal restarts it
    later = (pd.Timestamp(v.pass_now) + pd.Timedelta(hours=tn.READMIT_BACKOFF_MAX_H * 3)).isoformat()
    v.listed.add("ETH")
    v.__dict__["returning"] = {"ETH": {"qty": -5.0, "at": later}}
    ex.pos["ETH"] = -5.0
    v.shadow.s["qty"]["ETH"] = -5.0
    v.settle_returns()
    assert json.loads((v.state / tn.READMIT_BACKOFF).read_text())["ETH"]["n"] == 0


# ------------------------------------------------------------------------------------------------ lane G 13: FORCE through a lost connection
def test_force_survives_a_forced_pass_that_lost_its_connection_and_is_used_by_the_one_that_trades(tmp_path, monkeypatch):
    """h3b steps 2b and 3b: the forced pass reached its orders and then lost the network (or the process died); FORCE was gone, so the
    flipped targets waited for the schedule. It now stays for the next pass, which trades them, and is used up there."""
    monkeypatch.chdir(tmp_path)
    force = tmp_path / "FORCE"
    force.write_text("x")
    monkeypatch.setattr(tn, "open_venue", lambda *a, **k: (type("V", (), {"_held": {}, "shadow": None, "readmit": lambda self, now: []})(), object()))
    answers = [{"status": "error", "failed": 21, "testnet": {"status": "unsnapshotted"}}, SystemExit(137), {"status": "traded", "failed": 0, "testnet": {"status": "ok"}}]
    seen = []

    def stub(name, kw, run_fn, **k):
        seen.append(bool(kw.get("force")))
        tn.CYCLE["entered"] = True                                   # each reached its orders
        a = answers[len(seen) - 1]
        if isinstance(a, BaseException):
            raise a
        return a
    monkeypatch.setattr(tn, "run_testnet", stub)
    env = {"APEX_STACK_TESTNET": "stack_combo", "HL_TESTNET_ADDRESS": "0xabc", "HL_TESTNET_KEY": "k"}
    tn.one_pass(env)
    assert force.exists()                                            # lost its connection part way: kept
    with pytest.raises(SystemExit):
        tn.one_pass(env)
    assert force.exists()                                            # killed part way: kept
    tn.one_pass(env)
    assert not force.exists() and seen == [True, True, True] and not (tmp_path / "FORCE.tries").exists()
