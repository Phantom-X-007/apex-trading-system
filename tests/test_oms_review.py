"""The OMS review of 2026-11-20 (docs/OMS_REVIEW_2026-11-20.md): one test per finding, fakes only, no network.

H1 and H2 are fixed and their tests pass. Every other finding is left for the owner or for the agent that owns the file, and its test is
marked xfail(strict=True): it fails today, shows the failure scenario, and turns into an error the day the fix lands, so it is then
un-marked rather than forgotten. Each xfail names the finding and the minimal fix the document gives."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
import requests

from apex import fsutil
from apex.desk.execution import (MAX_SLIPPAGE, Executioner, Fill, Order, PaperVenue, Venue, is_venue_skip, read_book)
from apex.desk.risk import RiskDecision
from apex.live import hl_core_exec as hx
from apex.live import order_gate as og

NOW = pd.Timestamp("2026-11-06 01:00:00")


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    """A damaged file tells the owner through hl_status.popup (fsutil.read_json_safe); here it tells no one, and no budget file is written."""
    from apex import hl_status
    monkeypatch.setattr(hl_status, "popup", lambda text, *a, **k: {})
    monkeypatch.setenv("APEX_RATELIMIT", "off")


def _targets(as_of="2026-11-05", perps=None):
    return {"as_of": as_of, "binance_sleeve_perps": perps or {}, "hype_sleeve": {"spot_HYPE": 0.0, "perp_HYPE": 0.0}}


class IocPaper(PaperVenue):
    """A paper venue that fills a market order as Hyperliquid's IOC does: only when its limit (the order's mid moved MAX_SLIPPAGE
    against it, as ccxt sends it) reaches the price now. A PaperVenue alone fills at the price now whatever mid the order carries."""

    def submit(self, o: Order) -> Fill:
        now = self.mids()[o.coin]
        limit = o.mid * (1 + o.side * float(MAX_SLIPPAGE))
        if (o.side > 0 and limit < now) or (o.side < 0 and limit > now):
            return Fill(o.coin, False, error="Order could not immediately match against any resting orders")
        return super().submit(o)


def _feed(*books):
    """mids_fn for a PaperVenue: each call (one per refresh) gives the next book, the last one from then on."""
    calls = []

    def mids():
        calls.append(1)
        return dict(books[min(len(calls), len(books)) - 1])
    return mids


# ------------------------------------------------------------------------------------------------ H1 (fixed)
def _falling_book(tmp_path, monkeypatch):
    monkeypatch.setattr(hx, "CONFIRM_S", 0)
    v = IocPaper(tmp_path, _feed({"HYPE": 10.0, "BTC": 78.0}, {"HYPE": 10.0, "BTC": 75.0}), equity=10_000.0, cost_bp=0.0)
    v.s["qty"], v.s["px"] = {"BTC": 50.0}, {"BTC": 100.0}                 # long $5,000 of BTC, marked at 100
    hx._save(tmp_path / "risk.json", {"peak": 10_000.0, "day": str(NOW.date()), "day_start": 10_000.0})
    return v


def test_h1_a_new_trip_is_flattened_at_the_prices_that_confirmed_it(tmp_path, monkeypatch):
    """BTC 100 -> 78 at the cycle's first read (equity 8,900: an 11 % drawdown), 75 at the confirming read 20 s later. The flatten's sell
    used to go at 78 less 0.5 % = 77.61, above the market at 75: no fill, FLATTEN INCOMPLETE, the next try a limit pass later."""
    v = _falling_book(tmp_path, monkeypatch)
    r = hx.cycle(v, hx.PaperSpot(tmp_path, cost_bp=0.0), hx.flat_targets(NOW), tmp_path, NOW)
    assert r["status"] == "flattened", r.get("notes")
    assert r["orders"][0]["mid"] == 75.0 and r["fills"][0]["ok"]
    assert "BTC" not in v.account()[1]


def test_h1_a_trip_already_standing_is_not_read_again(tmp_path, monkeypatch):
    """Only a new trip pauses and re-reads; a book already tripped is flattened at the cycle's own read, with no extra price read."""
    v = _falling_book(tmp_path, monkeypatch)
    st = hx._load(tmp_path / "risk.json")
    hx._save(tmp_path / "risk.json", {**st, "tripped": "drawdown 11.0%"})
    r = hx.cycle(v, hx.PaperSpot(tmp_path, cost_bp=0.0), hx.flat_targets(NOW), tmp_path, NOW)
    assert r["status"] == "flattened" and r["orders"][0]["mid"] == 78.0


# ------------------------------------------------------------------------------------------------ H2 (fixed)
def test_h2_a_paper_book_zeroed_by_a_power_cut_is_read_from_its_backup(tmp_path):
    v = PaperVenue(tmp_path, lambda: {"BTC": 100.0}, equity=1_000.0, cost_bp=0.0)
    assert v.submit(Order("BTC", 1, 1.0, False, 100.0, "0x1")).ok
    (tmp_path / "paper_venue.json").write_bytes(b"\x00" * 120)             # NTFS kept the rename and lost the data
    again = PaperVenue(tmp_path, lambda: {"BTC": 100.0}, equity=1_000.0, cost_bp=0.0)
    assert again.s["qty"] == {"BTC": 1.0}
    again.account()                                                       # the next save repairs the file itself
    assert json.loads((tmp_path / "paper_venue.json").read_text())["qty"] == {"BTC": 1.0}


def test_h2_the_paper_spot_leg_is_kept_the_same_way(tmp_path):
    s = hx.PaperSpot(tmp_path, cost_bp=0.0)
    s.trade(1, 3.0, 10.0, "0x1")
    (tmp_path / "paper_spot.json").write_bytes(b'{"qty": 3.0, "ca')       # half a document
    assert hx.PaperSpot(tmp_path, cost_bp=0.0).holding() == 3.0


def test_h2_a_book_with_no_readable_copy_still_stops_the_runner(tmp_path):
    """Never a silent new book: with neither file readable the runner stops, as it did (CorruptFile is a ValueError, as json's error)."""
    for name in ("paper_venue.json", "paper_venue.json.bak"):
        (tmp_path / name).write_bytes(b"\x00" * 16)
    with pytest.raises(ValueError):
        PaperVenue(tmp_path, lambda: {}, equity=1_000.0)
    (tmp_path / "x.json").write_text("[1, 2]")
    with pytest.raises(ValueError):
        read_book(tmp_path / "x.json", {})


def test_h2_each_write_has_a_temporary_name_of_its_own(tmp_path):
    """Two writers through one fixed paper_venue.tmp could move each other's half-written file into place (review, 2026-11-18)."""
    v = PaperVenue(tmp_path, lambda: {"BTC": 100.0}, equity=1_000.0, cost_bp=0.0)
    v.account()
    assert not (tmp_path / "paper_venue.tmp").exists() and not list(tmp_path.glob("*.tmp"))
    assert (tmp_path / "paper_venue.json.bak").read_bytes() == (tmp_path / "paper_venue.json").read_bytes()


# ------------------------------------------------------------------------------------------------ M1: no stale-mid cutoff
class SlowVenue(Venue):
    """Each order's round trip takes 4 s on this venue's clock. It records how old the mid read was when each order reached it."""
    name = "slow"

    def __init__(self):
        self.t, self.read_at, self.ages, self._m = 0.0, None, [], None

    def account(self):
        return 10_000.0, {}

    def mids(self):
        if self._m is None:
            self._m, self.read_at = {f"C{i}": 100.0 for i in range(10)}, self.t
        return self._m

    def refresh(self):
        self._m = None

    def tradable(self):
        return {f"C{i}" for i in range(10)}

    def submit(self, o):
        self.ages.append(self.t - self.read_at)
        self.t += 4.0
        return Fill(o.coin, True, o.qty, o.mid)


@pytest.mark.xfail(strict=True, reason="OMS M1: nothing bounds the age of the mid an order is priced from (fix: Executioner re-reads the "
                                       "mid when it is older than MID_MAX_AGE_S, with clock=, as the slices already do)")
def test_m1_no_order_is_priced_from_a_mid_older_than_ten_seconds():
    v = SlowVenue()
    d = RiskDecision(True, {f"C{i}": 0.05 for i in range(10)}, cycle_id="c1")
    Executioner(v, band=0.0, min_notional=1.0).execute(d, 10_000.0, {}, v.mids())
    assert len(v.ages) == 10 and max(v.ages) <= 10.0, v.ages               # today 0, 4, ... 36 s


# ------------------------------------------------------------------------------------------------ mainnet fakes (as tests/test_mainnet.py)
ADDR = "0x" + "a" * 40


class Resp:
    def __init__(self, j, code=200):
        self.j, self.status_code = j, code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}", response=self)

    def json(self):
        return self.j


class FakeEx:
    def __init__(self, step=None):
        self.urls = {"api": {"public": "https://api.hyperliquid.xyz", "private": "https://api.hyperliquid.xyz"}}
        self.options = {"sandboxMode": False}
        self.sent, self.step = [], step
        self.markets = {"BTC/USDC:USDC": {"swap": True, "quote": "USDC", "base": "BTC"}}

    def privatePostExchange(self, request, *a, **k):
        self.sent.append(request)
        return {"status": "ok"}

    def load_markets(self):
        return self.markets

    def amount_to_precision(self, sym, q):
        return round(q / self.step) * self.step if self.step else q

    def price_to_precision(self, sym, p):
        return p

    def create_order(self, *a, **k):
        self.sent.append(a)
        return {"filled": a[3], "average": a[4]}


def _post(url, json=None, timeout=None):
    t = json["type"]
    if t == "clearinghouseState":
        return Resp({"marginSummary": {"accountValue": "1000", "totalMarginUsed": "0"}, "assetPositions": []})
    if t == "userAbstraction":
        return Resp("default")
    if t in ("spotClearinghouseState",):
        return Resp({"balances": []})
    if t in ("extraAgents", "userFillsByTime"):
        return Resp([])
    if t == "allMids":
        return Resp({"BTC": "100000"})
    raise AssertionError(t)


@pytest.fixture
def mn(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APEX_HOST_ID", "test-host")
    from apex.live import mainnet as M
    monkeypatch.setattr(M, "_alert", lambda msg, nid=None: True)
    monkeypatch.setattr(M, "sent_price", lambda ex, sym, mid, side, slippage=None: mid)
    M._save(M.ARMED, {"at": NOW.isoformat(), "by": "owner", "host": "test-host"})
    return M


@pytest.mark.xfail(strict=True, reason="OMS M2: the margin ceiling is compared before the order's own margin is added (fix in "
                                       "docs/pending/oms_fixes.md: refuse when use + this order's margin passes MARGIN_MAX)")
def test_m2_an_opening_order_cannot_take_real_margin_past_the_ceiling(mn, monkeypatch):
    v = mn.MainnetVenue(FakeEx(), ADDR, 5000.0, _post)
    monkeypatch.setattr(v, "real_account", lambda: (1000.0, {}, 0.79))
    f = v.submit(Order("BTC", 1, 0.002, False, 100000.0, "0x1"))          # $200 at 1x on $1,000: 0.79 -> 0.99
    assert not f.ok and "margin" in f.error


@pytest.mark.xfail(strict=True, reason="OMS M7: an opening the venue's rounding takes under $10 is refused as 'below venue minimum 10', "
                                       "which is not a venue skip, so it counts as a failed order (fix: answer with execution.VENUE_SKIP)")
def test_m7_an_opening_under_the_minimum_after_rounding_is_a_venue_skip_not_a_failure(mn, monkeypatch):
    v = mn.MainnetVenue(FakeEx(step=0.00003), ADDR, 5000.0, _post)         # a $3 size step: $10.40 planned rounds to 0.00009 BTC, $9
    monkeypatch.setattr(v, "real_account", lambda: (1000.0, {}, 0.10))
    f = v.submit(Order("BTC", 1, 0.000104, False, 100000.0, "0x1"))
    assert not f.ok and is_venue_skip(f), f.error


@pytest.mark.xfail(strict=True, reason="OMS M3: mainnet.info raises on the first 429, so a limit or flatten pass fails and waits five "
                                       "minutes (fix: retry 429/5xx twice for read-only info, and charge ratelimit as 'trade')")
def test_m3_one_429_on_a_trade_path_read_is_retried(mn, monkeypatch):
    answers = [Resp({}, 429), Resp({"BTC": "100000"})]
    monkeypatch.setattr(mn.time, "sleep", lambda s: None)
    assert mn.info({"type": "allMids"}, lambda url, json=None, timeout=None: answers.pop(0)) == {"BTC": "100000"}


def test_l4_the_mainnet_signer_refuses_an_order_without_this_machines_client_id(mn):
    """OMS L4, fixed by the audit of 2026-11-21 (E07): mainnet.own_order_refusal."""
    ex = mn.make_exchange(ADDR, "key", factory=lambda cfg: FakeEx())
    order = {"a": 0, "b": True, "p": "100000", "s": "0.001", "r": False, "t": {"limit": {"tif": "Ioc"}}}
    send = lambda o, **extra: ex.privatePostExchange({"action": {"type": "order", "orders": [o], "grouping": "na", **extra.pop("action", {})}, "nonce": 1, **extra})   # noqa: E731
    for bad in (order, {**order, "c": "0x" + "f" * 32}, {**order, "c": mn.order_cloid("x", host="another-host")}):
        with pytest.raises(RuntimeError, match="client id"):
            send(bad)
    own = {**order, "c": mn.order_cloid("x")}
    with pytest.raises(RuntimeError, match="builder fee"):
        send(own, action={"builder": {"b": "0x" + "6" * 40, "f": 10}})
    with pytest.raises(RuntimeError, match="vault"):
        send(own, vaultAddress="0x" + "7" * 40)
    send(own)                                                              # this machine's own order still goes
    send({**own, "c": own["c"].upper().replace("0X", "0x")})               # case is not part of the id


@pytest.mark.xfail(strict=True, reason="OMS L3: the foreign-fill cutoff is the PC's clock against the exchange's fill times; with the "
                                       "PC 60 s fast another loop's fill 30 s after the real arm is not judged (fix: cutoff less the "
                                       "measured skew, state/fund/health.json clock.skew_s, never more than it)")
def test_l3_a_foreign_fill_inside_the_measured_clock_skew_is_still_judged(mn, monkeypatch):
    armed_ms = int(NOW.tz_localize("UTC").timestamp() * 1000)
    mn.STATE.mkdir(parents=True, exist_ok=True)
    mn.SENT.write_text(json.dumps({"since": armed_ms - 3_600_000}) + "\n")
    Path("state/fund").mkdir(parents=True, exist_ok=True)
    Path("state/fund/health.json").write_text(json.dumps({"clock": {"skew_s": 60.0, "at": NOW.isoformat()}}))
    other = "0x" + "f" * 32
    venue = SimpleNamespace(recent_fills=lambda since: [{"cloid": other, "time": armed_ms - 30_000, "coin": "BTC"}])
    assert mn._foreign_fills(venue, NOW + pd.Timedelta(minutes=10)) == [other]


# ------------------------------------------------------------------------------------------------ M4: no per-minute order rate
@pytest.mark.xfail(strict=True, reason="OMS M4: the gate counts a day (1,200) and a cycle (200), not a minute; repeated passes in one "
                                       "minute all pass (fix: MAX_ORDERS_MINUTE in order_gate, openings only, shadow first)")
def test_m4_repeated_cycles_inside_one_minute_cannot_send_more_than_a_cycle_cap(tmp_path):
    coins = [f"C{i}" for i in range(100)]
    d = SimpleNamespace(targets={c: 0.01 for c in coins}, cycle_id="x")
    passed = 0
    for k in range(6):                                                    # six passes in one minute, as a pass that raises after its
        g = og.OrderGate(tmp_path, NOW + pd.Timedelta(seconds=5 * k), 0.40, 10_000.0, 0.03)     # orders and is run again would make
        orders = [Order(c, 1, 0.5, False, 1.0, f"0x{k:02d}{i:030d}") for i, c in enumerate(coins)]
        passed += len(g.check(orders, d, 10_000.0, {})[0])
    assert passed <= og.MAX_ORDERS_CYCLE, passed                          # today 600


# ------------------------------------------------------------------------------------------------ M5: the turnover hold blocks due exits
@pytest.mark.xfail(strict=True, reason="OMS M5: risk.review's turnover hold holds the whole cycle, a due exit included; only stale "
                                       "targets take the cut path (fix: hl_core_exec.cycle takes the cut path on any hold but HALT)")
def test_m5_a_due_exit_goes_even_when_the_rest_of_the_plan_is_held_for_turnover(tmp_path):
    mids = {"HYPE": 10.0, "BTC": 100.0, "ETH": 50.0, "SOL": 100.0, "DOGE": 1.0}
    v = PaperVenue(tmp_path, lambda: mids, equity=10_000.0, cost_bp=0.0)
    v.s["qty"] = {"BTC": 30.0, "ETH": 80.0, "SOL": 40.0, "DOGE": 4000.0}   # 0.3, 0.4, 0.4, 0.4 of equity
    v.s["px"] = dict(mids)
    t = _targets(perps={"BTC": 0.0, "ETH": -0.4, "SOL": -0.4, "DOGE": -0.4})    # turnover 2.7, over the 2.0 limit
    r = hx.cycle(v, hx.PaperSpot(tmp_path, cost_bp=0.0), t, tmp_path, NOW, exits=["BTC"])
    assert r["reason"].startswith("turnover")
    assert "BTC" not in v.account()[1]                                    # the weekend leg due out: still held today


# ------------------------------------------------------------------------------------------------ L1: a flatten needs HYPE's price
@pytest.mark.xfail(strict=True, reason="OMS L1: hl_core_exec.cycle returns 'no HYPE price' before it looks at FLATTEN or a trip, and the "
                                       "mainnet pilot holds no HYPE (fix: price the spot leg only when HYPE is quoted; flatten without it)")
def test_l1_a_flatten_does_not_wait_for_a_price_of_a_coin_the_book_does_not_hold(tmp_path):
    v = PaperVenue(tmp_path, lambda: {"BTC": 100.0}, equity=10_000.0, cost_bp=0.0)
    v.s["qty"], v.s["px"] = {"BTC": 10.0}, {"BTC": 100.0}
    (tmp_path / "FLATTEN").write_text("owner")
    r = hx.cycle(v, hx.PaperSpot(tmp_path, cost_bp=0.0), hx.flat_targets(NOW), tmp_path, NOW)
    assert r["status"] == "flattened", r


# ------------------------------------------------------------------------------------------------ L7: a trip in the .bak only
@pytest.mark.xfail(strict=True, reason="OMS L7: write_durable writes the .bak first; a crash or a failed replace before the main file "
                                       "leaves the trip in risk.json.bak only, and the old untripped main is read (fix: hl_core_exec._load "
                                       "treats a .bak that holds a trip the main file lacks as tripped)")
def test_l7_a_trip_written_to_the_backup_only_still_holds(tmp_path, monkeypatch):
    p = tmp_path / "risk.json"
    hx._save(p, {"peak": 10_000.0, "day": "2026-11-06", "day_start": 10_000.0})
    real = fsutil.replace_retry

    def refuse_main(src, dst, *a, **k):
        if Path(dst).name == "risk.json":
            raise PermissionError("[WinError 32] the Control Center has it open")
        return real(src, dst, *a, **k)
    monkeypatch.setattr(fsutil, "replace_retry", refuse_main)
    with pytest.raises(PermissionError):
        hx._save(p, {"peak": 10_000.0, "day": "2026-11-06", "day_start": 10_000.0, "tripped": "drawdown 10.4%"})
    monkeypatch.setattr(fsutil, "replace_retry", real)
    assert hx._load(p).get("tripped")


# ------------------------------------------------------------------------------------------------ M6: owned.json grows without bound
@pytest.mark.xfail(strict=True, reason="OMS M6: stack_testnet._check_owned keeps every accounted fill id forever, and own() rewrites "
                                       "owned.json before every order (fix: keep only ids at or after at_ms)")
def test_m6_fill_ids_that_can_never_be_read_again_are_dropped(tmp_path):
    from apex.live import stack_testnet as tn
    cid = "0x" + "1" * 32
    fills = {1: {"cloid": cid, "coin": "BTC", "tid": 1, "time": 1_000, "side": "B", "sz": "1"}}
    held = {"BTC": 1.0}
    venue = SimpleNamespace(real_account=lambda: (1000.0, dict(held)), address=ADDR, ex=SimpleNamespace(fetch_open_orders=lambda: []),
                            user_fills=lambda since: [f for f in fills.values() if f["time"] >= since])
    hx._save(tmp_path / tn.OWNED, {"cloids": [cid], "perp": {}, "at_ms": 0, "accounted_fill_ids": []})
    first = tn._check_owned(venue, None, tmp_path, False)
    hx._save(tmp_path / tn.OWNED, {"cloids": [cid], **first})
    held["BTC"] = 2.0                                                     # the next pass's fill
    fills[2] = {"cloid": cid, "coin": "BTC", "tid": 2, "time": 2_000, "side": "B", "sz": "1"}
    second = tn._check_owned(venue, None, tmp_path, False)
    assert second["at_ms"] == 2_000 and "BTC:1" not in second["accounted_fill_ids"]
