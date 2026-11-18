"""After the owner resets the live account's count, everything the desk shows about that account counts from the reset
(2026-11-18 audit). One account with a reset, positions carried across it, a partial close, a full close, a flip, funding, fees,
a deposit and a move between its own spot and perp sides; the figures must add up every way the page shows them."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from apex.app import daily, trading as T
from tests.test_trading_desk import F

STATIC = Path(T.__file__).parent / "static"
T0 = 1_000_000_000                                        # the reset, in ms: 1970-01-12T13:46:40Z
T0_ISO = "1970-01-12T13:46:40Z"
NOW = T0 + 3_600_000                                      # an hour later: every period starts at the reset
ADDR = "0x" + "a1" * 20

FILLS = [
    F(T0 - 5000, "BTC", "B", 2, 80, 0, d="Open Long"),                               # carried across the reset: long 2 from 80
    F(T0 - 4000, "ETH", "A", 10, 55, 0, d="Open Short"),                             # carried: short 10 from 55
    F(T0 - 3000, "SOL", "B", 5, 10, 0, d="Open Long"),
    F(T0 - 2000, "SOL", "A", 5, 12, 5, pnl=10, d="Close Long"),                      # closed before the reset: not part of the count
    F(T0 + 1000, "BTC", "A", 1, 110, 2, pnl=30, fee=0.5, d="Close Long"),            # partial close: +10 from the reset's 100, +30 from 80
    F(T0 + 2000, "ETH", "B", 10, 48, -10, pnl=70, fee=0.4, d="Close Short"),         # full close: +20 from the reset's 50
    F(T0 + 3000, "XRP", "B", 100, 2, 0, fee=0.2, d="Open Long"),
    F(T0 + 4000, "XRP", "A", 150, 1.9, 100, pnl=-10, fee=0.3, d="Long > Short"),     # flip: closes the long at -10, opens 50 short
    F(T0 + 5000, "BTC", "B", 1, 105, 1, fee=0.1, d="Open Long"),                     # adds: 2 long at 102.5 since the reset
]
FUNDING = [{"time": T0 - 100, "hash": "f0", "delta": {"coin": "BTC", "usdc": "5"}},       # before the reset
           {"time": T0 + 1500, "hash": "f1", "delta": {"coin": "ETH", "usdc": "1.0"}},
           {"time": T0 + 2500, "hash": "f2", "delta": {"coin": "BTC", "usdc": "-0.3"}},
           {"time": T0 + 4500, "hash": "f3", "delta": {"coin": "XRP", "usdc": "0.05"}}]
LEDGER = [{"time": T0 - 9000, "delta": {"type": "deposit", "usdc": "10000"}},             # before the reset: in the baseline already
          {"time": T0 + 6000, "delta": {"type": "deposit", "usdc": "500"}},
          {"time": T0 + 7000, "delta": {"type": "accountClassTransfer", "usdc": "300", "toPerp": True}}]
STATE = {"marginSummary": {"accountValue": "2000"}, "assetPositions": [
    {"position": {"coin": "BTC", "szi": "2", "entryPx": "92.5", "positionValue": "216", "unrealizedPnl": "31"}},      # mark 108
    {"position": {"coin": "XRP", "szi": "-50", "entryPx": "1.9", "positionValue": "90", "unrealizedPnl": "5"}}]}     # mark 1.80
BASE = 10_000.0
REALIZED = (10 + 20 - 10) - (0.5 + 0.4 + 0.2 + 0.3 + 0.1) + (1.0 - 0.3 + 0.05)             # 19.25: every reducing fill, fees, funding
OPEN = 2 * (108 - 102.5) + 50 * (1.9 - 1.8)                                              # 16.0, from the reset's prices
TOTAL = REALIZED + OPEN
MARKS = {"BTC": [2, 100.0], "ETH": [-10, 50.0]}


def info_of(fills=FILLS, funding=FUNDING, ledger=LEDGER, state=STATE, equity=BASE + 500 + TOTAL, fail=()):
    def info(body):
        k = body["type"]
        if k in fail:
            raise OSError("no answer")
        if k == "userFillsByTime":
            return list(fills) if body["startTime"] == 0 else []
        if k == "userFunding":
            return list(funding) if body["startTime"] == 0 else []
        if k == "clearinghouseState":
            return state
        if k == "spotClearinghouseState":
            return {"balances": [{"coin": "USDC", "total": str(equity), "hold": "100"}, {"coin": "HYPE", "total": "900"}]}
        if k == "userAbstraction":
            return "unifiedAccount"
        if k == "userNonFundingLedgerUpdates":
            return list(ledger)
        if k == "portfolio":
            return []
        raise AssertionError(k)
    return info


@pytest.fixture
def desk_file(monkeypatch, tmp_path):
    monkeypatch.setattr(T.D, "APP", tmp_path)
    monkeypatch.setattr(T.time, "time", lambda: NOW / 1000)
    monkeypatch.setattr(T.D.CACHE, "get", lambda key, ttl, fn, watch=None: fn())
    getattr(T, "_TRANSFERS", {}).clear()

    def write(**kw):
        d = {"testnet_since": T0_ISO, "testnet_baseline_equity": BASE, "testnet_baseline_positions": MARKS}
        d.update(kw)
        (tmp_path / "desk.json").write_text(json.dumps({k: v for k, v in d.items() if v is not None}), encoding="utf-8")
        return tmp_path
    return write


@pytest.fixture
def out(desk_file):
    desk_file()
    return T.live_account(address=ADDR, info=info_of())


def test_the_figures_since_a_reset_add_up_every_way_the_page_shows_them(out):
    w = out["windows"]["track"]
    assert out["equity"] == pytest.approx(BASE + 500 + TOTAL)
    assert w["total_pnl"] == pytest.approx(out["equity"] - BASE - 500) == pytest.approx(TOTAL)       # equity less the baseline less the deposit
    assert w["net_realized"] == pytest.approx(REALIZED)                       # the partial BTC close is realized, not "open positions"
    assert out["upnl"] == pytest.approx(OPEN) and w["total_pnl"] == pytest.approx(w["net_realized"] + out["upnl"])
    assert w["open_pnl"] == pytest.approx(out["upnl"]) and w["open_change"] == pytest.approx(out["upnl"]) and w["residual"] == pytest.approx(0, abs=1e-9)
    assert w["exact"] is True and out["curves"]["track"]["src"] == "equity"
    assert sum(r["total"] for r in out["by_coin"]) == pytest.approx(w["total_pnl"])
    assert sum(r["realized"] for r in out["by_coin"]) == pytest.approx(w["net_realized"])
    assert sum(p["upnl"] for p in out["open"]) == pytest.approx(out["upnl"])
    assert out["upnl_exchange"] == pytest.approx(36.0) and out["rebased"] is True
    btc = next(p for p in out["open"] if p["coin"] == "BTC")
    assert btc["entry"] == pytest.approx(102.5) and btc["entry_exchange"] == pytest.approx(92.5) and btc["upnl_entry"] == pytest.approx(31)


def test_the_closed_table_is_the_list_the_dial_counts(out):
    cl, s = out["closed"], out["stats"]
    assert sorted(c["coin"] for c in cl) == ["ETH", "XRP"]                    # not SOL (closed before the reset)
    assert len(cl) == s["closed"] == 2 and sum(1 for c in cl if c["pnl"] > 0) == s["wins"] == 1 and s["win_rate"] == 0.5
    eth = next(c for c in cl if c["coin"] == "ETH")
    assert eth["pnl"] == pytest.approx(20 - 0.4 + 1.0)                        # from the reset's 50, not the +70 from the original 55
    assert sum(c["pnl"] for c in cl) == pytest.approx(s["realized"])
    for k in ("1d", "2d", "7d", "all"):                                       # app.js filters the list by each period's start
        w = out["windows"][k]
        assert len([c for c in cl if c["closed"] >= w["since"]]) == w["closed"], k
    assert sorted(c["coin"] for c in out["closed_all"]) == ["ETH", "SOL", "XRP"]      # the accounting export: all of it, at original entries
    assert next(c for c in out["closed_all"] if c["coin"] == "ETH")["gross"] == pytest.approx(70)


def test_the_accounting_export_keeps_the_whole_history(monkeypatch, out):
    monkeypatch.setattr(T.D, "testnet_address", lambda: ADDR)
    monkeypatch.setattr(T, "live_account", lambda *a, **k: out)
    rows = T.export_rows("closed")
    assert sorted(r["coin"] for r in rows) == ["ETH", "SOL", "XRP"] and {r["coin"]: r["closed_pnl_usd"] for r in rows}["ETH"] == pytest.approx(70)


def test_every_period_that_starts_at_the_reset_is_the_count_since_the_reset(out):
    tr = out["windows"]["track"]
    for k in ("1d", "2d", "7d", "all"):
        assert out["windows"][k] == tr, k
    assert tr["since"] == T0_ISO and tr["from_reset"] is True and out["windows"]["2d"]["total_pnl"] == pytest.approx(TOTAL)


def test_the_feed_and_the_counters_are_the_fills_since_the_reset_at_the_resets_prices(out):
    feed = out["feed"]
    assert len(feed) == 5 and out["fills"] == 5 and out["fills_all"] == 9 and out["funding_payments"] == 3
    assert not any(f["coin"] == "SOL" for f in feed) and out["first"] == "1970-01-12"
    by = {(f["coin"], f["dir"]): f for f in feed}
    assert by[("BTC", "Close Long")]["pnl"] == pytest.approx(10) and by[("BTC", "Close Long")]["pnl_exchange"] == pytest.approx(30)
    assert by[("ETH", "Close Short")]["pnl"] == pytest.approx(20) and by[("XRP", "Long > Short")]["pnl"] == pytest.approx(-10)
    assert by[("BTC", "Open Long")]["pnl"] is None and feed[0]["coin"] == "BTC"
    assert sum(b[1] for b in out["activity"]) == 5 and out["execution"]["fills"] == 5
    assert out["execution"]["notional"] == pytest.approx(110 + 480 + 200 + 285 + 105)


def test_realized_in_a_later_period_is_what_the_fills_inside_it_realized(desk_file, monkeypatch):
    desk_file()
    monkeypatch.setattr(T.time, "time", lambda: (T0 + 2500 + 86_400_000) / 1000)      # the last 24 hours begin after the BTC and ETH closes
    w = T.live_account(address=ADDR, info=info_of())["windows"]
    assert w["1d"]["from_reset"] is False and w["1d"]["closed"] == 1                   # the XRP long
    assert w["1d"]["net_realized"] == pytest.approx(-10 - (0.2 + 0.3 + 0.1) + (-0.3 + 0.05))
    assert w["track"]["net_realized"] == pytest.approx(REALIZED)


def test_a_reset_without_the_prices_of_the_positions_held_says_so(desk_file):
    desk_file(testnet_baseline_positions=None)
    bare = T.live_account(address=ADDR, info=info_of())
    assert bare["reset_warning"] and "BTC" in bare["reset_warning"] and "ETH" in bare["reset_warning"] and "original entry" in bare["reset_warning"]
    desk_file(testnet_baseline_positions={"BTC": [2, 100.0]})                         # one of the two saved
    part = T.live_account(address=ADDR, info=info_of())["reset_warning"]
    assert part and "ETH" in part and "BTC" not in part
    desk_file()
    assert T.live_account(address=ADDR, info=info_of())["reset_warning"] is None
    flat = [f for f in FILLS if f["coin"] in ("SOL", "XRP")]                          # nothing was open at the reset: nothing to save
    desk_file(testnet_baseline_positions=None)
    assert T.live_account(address=ADDR, info=info_of(fills=flat))["reset_warning"] is None
    assert T.positions_at(FILLS, T0) == {"BTC": 2.0, "ETH": -10.0}


def test_money_moved_after_the_reset_is_taken_out_of_the_pnl_and_own_transfers_are_ignored(desk_file):
    desk_file()
    only_own = [x for x in LEDGER if x["delta"]["type"] != "deposit"]
    a = T.live_account(address=ADDR, info=info_of(ledger=only_own, equity=BASE + TOTAL))
    assert a["windows"]["track"]["total_pnl"] == pytest.approx(TOTAL) and a["windows"]["track"]["exact"] and a["flows"]["net"] == 0
    out_ = LEDGER + [{"time": T0 + 8000, "delta": {"type": "withdraw", "usdc": "200", "fee": "1"}}]
    b = T.live_account(address=ADDR, info=info_of(ledger=out_, equity=BASE + 500 - 200 + TOTAL))
    assert b["flows"]["net"] == pytest.approx(300) and b["windows"]["track"]["total_pnl"] == pytest.approx(TOTAL)
    odd = LEDGER + [{"time": T0 + 8000, "delta": {"type": "somethingNew", "usdc": "50"}}]     # a kind this cannot place: no exact claim
    c = T.live_account(address=ADDR, info=info_of(ledger=odd))
    assert c["flows"]["unknown"] == ["somethingNew"] and not c["windows"]["track"]["exact"]
    me = ADDR.lower()
    assert T.external_flow({"type": "internalTransfer", "usdc": "40", "user": "0xother", "destination": me}, ADDR, True) == 40
    assert T.external_flow({"type": "internalTransfer", "usdc": "40", "user": me, "destination": "0xother"}, ADDR, True) == -40
    assert T.external_flow({"type": "send", "token": "USDC", "amount": "40", "usdcValue": "40", "user": me, "destination": me}, ADDR, True) == 0
    assert T.external_flow({"type": "spotTransfer", "token": "HYPE", "amount": "9", "usdcValue": "400", "user": "0xother", "destination": me}, ADDR, True) == 0


def test_a_spot_sale_of_faucet_tokens_after_the_reset_is_money_in_not_pnl(desk_file):
    desk_file()
    sale = {"time": T0 + 9000, "coin": "@107", "side": "A", "sz": "10", "px": "40", "startPosition": "0", "closedPnl": "0", "fee": "0.3", "feeToken": "USDC", "dir": "Sell", "tid": 77}
    a = T.live_account(address=ADDR, info=info_of(fills=FILLS + [sale], equity=BASE + 500 + 399.7 + TOTAL))
    assert a["flows"]["net"] == pytest.approx(899.7) and a["windows"]["track"]["total_pnl"] == pytest.approx(TOTAL)
    assert a["windows"]["track"]["net_realized"] == pytest.approx(REALIZED)


def test_drawdown_is_measured_from_the_reset_balance_and_the_day_figure_is_a_rolling_day():
    A = {"ok": True, "equity": 900.0, "baseline_equity": 1000.0, "open": [], "history": {}, "track_since": T0_ISO,
         "curves": {"track": {"value": [[T0 - 5, 5000.0], [T0 + 10, 1100.0], [T0 + 20, 900.0]]}},
         "windows": {"1d": {"total_pnl": -100.0, "since": T0_ISO, "from_reset": True}}}
    R = T.risk_view(A, None, "testnet")
    assert R["drawdown"] == pytest.approx(1 - 900 / 1100) and R["peak"] == pytest.approx(1100)     # the tracked curve since the reset, not the 5,000 before it
    assert R["day"] == pytest.approx(-0.1) and R["day_label"] == "last 24 h" and R["day_from_reset"] is True
    del A["curves"]
    assert T.risk_view(A, None, "testnet")["drawdown"] == pytest.approx(0.1)                       # the reset balance alone is a peak
    A["equity"] = None
    R = T.risk_view(A, None, "testnet")
    assert R["equity"] is None and R["drawdown"] is None and R["leverage"] is None


@pytest.mark.parametrize("fail", ["spotClearinghouseState", "userAbstraction"])
def test_a_failed_balance_read_gives_no_equity_and_logs_none(desk_file, monkeypatch, fail):
    tmp = desk_file()
    st = T.account_state(ADDR, True, info_of(fail=(fail,)))
    assert st["equity"] is None and st["equity_ok"] is False and st["error"] and len(st["positions"]) == 2
    good = T.account_state(ADDR, True, info_of())
    assert good["equity"] == pytest.approx(BASE + 500 + TOTAL) and good["equity_ok"] and good["error"] is None
    # the app's own path (the real exchange stands behind _info): the equity log takes the good read and not the failed one
    T._KEPT.clear()
    T._EQ.clear()
    monkeypatch.setattr(T, "_info", lambda body, testnet=True, timeout=12: info_of(fail=(fail,))(body))
    bad = T.live_account(address=ADDR)
    assert bad["ok"] and bad["equity"] is None and bad["equity_error"] and bad["windows"]["track"]["total_pnl"] is None
    assert not (tmp / T.EQ_LOG).exists()
    monkeypatch.setattr(T, "_info", lambda body, testnet=True, timeout=12: info_of()(body))
    assert T.live_account(address=ADDR)["equity"] == pytest.approx(BASE + 500 + TOTAL)
    assert len((tmp / T.EQ_LOG).read_text().splitlines()) == 1
    T._KEPT.clear()
    T._EQ.clear()


@pytest.mark.parametrize("written, want", [
    ("2026-11-18T02:11:00Z", "2026-11-18T02:11:00Z"), ("2026-11-18T02:11:00+00:00", "2026-11-18T02:11:00Z"),
    ("2026-11-18T02:11:00.250Z", "2026-11-18T02:11:00Z"), ("2026-11-18T10:11:00.250+08:00", "2026-11-18T02:11:00Z"),
    ("2026-11-18 10:11:00+0800", "2026-11-18T02:11:00Z"), ("2026-11-18T02:11:00", "2026-11-18T02:11:00Z"), ("2026-11-18T02:11", "2026-11-18T02:11:00Z")])
def test_the_reset_time_is_read_however_it_was_written(desk_file, written, want):
    desk_file(testnet_since=written, testnet_baseline_positions=None)
    assert T.track_since(True) == want
    out = T.live_account(address=ADDR, info=info_of())
    assert out["ok"] and out["track_since"] == want and out["windows"]["track"]["since"] == want and out["reset"] is True


def test_a_reset_time_that_cannot_be_read_is_reported_not_raised(desk_file):
    desk_file(testnet_since="yesterday-ish")
    out = T.live_account(address=ADDR, info=info_of())
    assert out["ok"] and out["track_since"] == T.TESTNET_SINCE and "could not be read" in out["reset_warning"]


def test_the_cached_account_is_rebuilt_when_the_reset_file_changes(monkeypatch, tmp_path):
    monkeypatch.setattr(T.D, "APP", tmp_path)
    seen = {}
    monkeypatch.setattr(T.D.CACHE, "get", lambda key, ttl, fn, watch=None: seen.setdefault(key, watch) and {"ok": False})
    T.live_account(address=ADDR, info=info_of())
    T.liquidity()
    T.testnet_markets()
    assert seen[f"desk:live:{ADDR}:True"] == [tmp_path / "desk.json"]
    assert seen["desk:liquidity"] == [tmp_path / "desk.json"] and seen["desk:testnet_markets"] == [tmp_path / "desk.json"]


def test_a_missing_runner_folder_does_not_fail_the_desk(monkeypatch, tmp_path):
    def runner_dir(name):
        if name == "paper":
            raise FileNotFoundError(name)
        return tmp_path / name
    monkeypatch.setattr(T.D, "runner_dir", runner_dir)
    monkeypatch.setattr(T.D, "TESTNET", tmp_path / "testnet")
    monkeypatch.setattr(T, "live_account", lambda *a, **k: {"ok": False, "error": "x"})
    monkeypatch.setattr(T, "mainnet_address", lambda: None)
    for fn in ("benchmark", "testnet_slippage"):
        monkeypatch.setattr(T, fn, lambda *a, **k: {})
    monkeypatch.setattr(T, "strategy_days", lambda: [])
    monkeypatch.setattr(T, "engine", lambda: {})
    d = T.desk()
    assert d["active"] == "testnet" and d["paper"]["books"] == []


def test_the_phone_summary_reports_the_desks_headline_since_the_reset(out, monkeypatch):
    monkeypatch.setattr(daily.time, "localtime", lambda s=None: time.gmtime((s or 0) + 8 * 3600))      # a PC in Bali
    desk = {"active": "testnet", "live": out, "mainnet": {"ok": False}, "risk": {}, "paper": {"books": []}}
    t = daily.text(desk)
    assert "Since the reset, 12 Jan 21:46" in t and f"P&L +${TOTAL:,.2f}" in t and f"realized +${REALIZED:,.2f}" in t
    assert "Last 24 h" not in t and "under 24 h ago" in t and "50% of 2" in t        # the reset is under a day old: one period, said once
    later = {**out, "windows": {**out["windows"], "1d": {**out["windows"]["1d"], "from_reset": False, "total_pnl": 3.0}}}
    assert "Last 24 h: P&L +$3.00" in daily.text({**desk, "live": later})
    assert "equity –" in daily.text({**desk, "live": {**out, "equity": None}})
    old = {"ok": True, "equity": 5.0, "track_since": "2026-11-14T16:00:00Z", "open": [], "windows": {"1d": {"net_realized": 1.0}, "track": {"net_realized": 2.0}}}
    assert "Since 15 Nov:" in daily.text({**desk, "live": old})                       # no reset: the page's local date, not the UTC one


# ------------------------------------------------------------------------------------------------ the page's script
JS = (STATIC / "app.js").read_text(encoding="utf-8")
node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def run_node(script: str) -> dict:
    r = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=60, env={"TZ": "Asia/Makassar", "PATH": __import__("os").environ["PATH"]})
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


@node
def test_a_period_that_starts_at_the_reset_is_labelled_since_the_reset():
    src = "\n".join(re.search(rf"^(?:const|function) {n}\b.*?(?=^(?:const|function|let) )", JS, re.S | re.M).group(0) for n in ("trackLabel", "resetStamp", "fromStart", "periodLabel"))
    out = run_node(src + """
      const A = { reset: true, track_since: "2026-11-18T02:11:00Z", windows: { track: { since: "2026-11-18T02:11:00Z" }, "1d": { since: "2026-11-18T02:11:00Z" },
                  "7d": { since: "2026-11-18T02:11:00Z", from_reset: true }, all: { since: "2026-11-18T02:11:00Z" } } };
      const B = { reset: true, track_since: "2026-11-01T00:00:00Z", windows: { track: { since: "2026-11-01T00:00:00Z" }, "1d": { since: "2026-11-17T00:00:00Z" }, "7d": { since: "2026-11-11T00:00:00Z" }, all: { since: "2026-11-01T00:00:00Z" } } };
      const C = { track_since: "2026-11-14T16:00:00Z", windows: { track: { since: "2026-11-14T16:00:00Z" }, all: { since: "2026-11-14T16:00:00Z" } } };
      console.log(JSON.stringify({ a: ["track", "1d", "7d", "all"].map((k) => periodLabel(A, k)), b1: periodLabel(B, "1d", "in 24 h"), b7: periodLabel(B, "7d"), ball: periodLabel(B, "all"), c: periodLabel(C, "all") }));
    """)
    assert out["a"] == ["since reset, 18 Nov 10:11"] * 4                    # Bali time, as the phone shows it
    assert out["b1"] == "in 24 h" and out["b7"] == "last 7 days" and out["ball"] == "since reset, 1 Nov 08:00" and out["c"] == "since 15 Nov"


def test_the_page_shows_what_the_account_says_and_no_made_up_zero():
    assert ".at(" not in JS                                                 # old iOS has no Array.prototype.at
    assert 'S.win === "all" ||' not in JS                                   # the closed table is filtered for every period, as the dial is
    assert 'data-count="${A.equity || 0}"' not in JS and 'isNum(eqShown) ? equity(eqShown) : "–"' in JS
    assert "A.reset_warning" in JS and "dk-reset-warning" in JS
    for k in ("upnl_entry", "entry_exchange", "upnl_exchange"):
        assert k in JS and "from original entry" in JS, k
    assert "Today's loss" not in JS and "<dt>Cost</dt>" not in JS and "dk-liq-mainnet" in JS
    assert "(isNum(r.day_pnl) ? r.day_pnl : 0), 0)" not in JS               # no paper figure is a dash, not $0.00
    assert "app_build" in JS and "location.reload()" in JS and 'periodLabel(L, "1d", "in 24 h")' in JS


@node
def test_the_page_comes_from_the_pc_first_and_from_the_phone_only_when_offline():
    sw = json.dumps(str(STATIC / "sw.js"))
    out = run_node("""
      const fs = require("fs"), vm = require("vm");
      const handlers = {}, store = new Map();
      const cache = { match: async (req) => store.get(req.url), put: async (req, res) => { store.set(req.url, res); } };
      let net = async () => { throw new Error("offline"); };
      const ctx = { self: { addEventListener: (k, f) => (handlers[k] = f), skipWaiting() {}, clients: { claim: async () => {} } },
        caches: { open: async () => cache, keys: async () => [], delete: async () => true }, location: { origin: "http://pc" }, URL,
        fetch: (req) => net(req), Response: class { constructor(b) { this.body = b; this.ok = true; this.type = "basic"; } clone() { return this; } },
        setTimeout, Promise, console };
      vm.runInNewContext(fs.readFileSync(%s, "utf8"), ctx);
      const page = (body) => ({ body, ok: true, redirected: false, type: "basic", clone() { return this; } });
      const open = async () => { let got; const req = { method: "GET", mode: "navigate", url: "http://pc/" };
        handlers.fetch({ request: req, respondWith: (p) => (got = p), waitUntil() {} }); return (await got).body; };
      (async () => {
        store.set("http://pc/", page("old page"));
        net = async () => page("new page");
        const online = await open(), keptAfter = store.get("http://pc/").body;
        net = async () => { throw new Error("offline"); };
        const offline = await open();
        console.log(JSON.stringify({ online, keptAfter, offline }));
      })();
    """ % sw)
    assert out == {"online": "new page", "keptAfter": "new page", "offline": "new page"}


# ------------------------------------------------------------------------------------------------ the full stack (item 14)
def sf(dt_ms, coin, side, qty, px, ok=True, reduce=False):
    """A line of shadow_fills.jsonl as stack_testnet writes it (the paper shadow fills at the mid and reports no fee)."""
    return {"t": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime((T0 + dt_ms) / 1000)) + "+00:00", "runner": "stack_x", "kind": "shadow", "coin": coin, "side": side,
            "qty": qty, "filled": qty if ok else None, "avg_px": px if ok else None, "mid": px, "fee": None, "reduce_only": reduce, "ok": ok}


SH_FILLS = [
    sf(-900_000, "AAA", 1, 10, 5.0), sf(-800_000, "AAA", -1, 10, 6.0, reduce=True),      # the owner's flatten: flat at the reset
    sf(60_000, "AAA", -1, 10, 6.0), sf(120_000, "AAA", 1, 4, 5.5),                       # reopened short 10, partly closed: +2.00, 6 short left
    sf(60_000, "xyz:EUR", 1, 100, 1.10), sf(180_000, "xyz:EUR", -1, 150, 1.12),          # a flip: +2.00, then 50 short from 1.12
    sf(60_000, "xyz:SP500", 1, 1, 6000.0),
    sf(60_000, "HYPE", -1, 100, 40.0),                                                   # the hedge's short
    sf(70_000, "ZZZ", 1, 5, 9.0, ok=False),                                              # an order that did not fill
]
SH_QTY = {"AAA": -6.0, "xyz:EUR": -50.0, "xyz:SP500": 1.0, "HYPE": -100.0}
SH_PX = {"AAA": 5.9, "xyz:EUR": 1.115, "xyz:SP500": 6005.0, "HYPE": 40.5}                 # the shadow's last marks, a little old
SH_MIDS = {"AAA": 5.8, "xyz:EUR": 1.11, "xyz:SP500": 6010.0, "HYPE": 41.0}                # mainnet now
SH_SPOT = {"qty": 100.0, "cash": -(4000 + 3.6) + 250.0}                                   # 250 made before the reset, then 100 HYPE bought at 40
SH_SPOT_ORDERS = [{"t": T0 + 60_000, "side": 1, "qty": 100.0, "px": 40.0}, {"t": T0 - 800_000, "side": -1, "qty": 70.0, "px": 39.0}]
C = T.SHADOW_COST_BP * 1e-4
SH_ROWS = {"AAA": 2.0 + 1.2 - (60 + 22) * C, "xyz:EUR": 2.0 + 0.5 - (110 + 168) * C, "xyz:SP500": 10.0 - 6000 * C, "HYPE": -100.0 - 4000 * C, "HYPE spot": 100.0 - 3.6}
SH_TOTAL = sum(SH_ROWS.values()) - 2.0                                                    # and 2.00 of funding paid since the reset


def shadow(**kw):
    a = dict(fills=SH_FILLS, qty=SH_QTY, px=SH_PX, since_ms=T0, mids=SH_MIDS, funding_paid=12.0, funding_base=10.0, spot=SH_SPOT, spot_orders=SH_SPOT_ORDERS)
    a.update(kw)
    return T.shadow_since(**a)


def test_the_carried_legs_since_the_reset_are_their_cash_flows_plus_what_they_hold_now():
    S = shadow()
    rows = {r["coin"]: r for r in S["rows"]}
    for c, want in SH_ROWS.items():
        assert rows[c]["total"] == pytest.approx(want), c
    # the definition, worked the other way: cash paid and received since the reset, less the shadow's cost, plus the holding at today's price
    for c in SH_QTY:
        fl = [f for f in SH_FILLS if f["coin"] == c and f["ok"] and T.parse_ms(f["t"]) >= T0]
        cash = sum(-f["side"] * f["filled"] * f["avg_px"] - f["filled"] * f["avg_px"] * C for f in fl)
        assert rows[c]["total"] == pytest.approx(cash + SH_QTY[c] * SH_MIDS[c]), c
    assert "ZZZ" not in rows and S["flat_at_reset"] is True and S["spot_flat_at_reset"] is True and not S["approximate"]
    assert rows["AAA"]["entry"] == pytest.approx(6.0) and rows["AAA"]["upnl"] == pytest.approx(1.2) and rows["AAA"]["gross"] == pytest.approx(2.0)
    assert rows["xyz:EUR"]["side"] == "short" and rows["xyz:EUR"]["entry"] == pytest.approx(1.12) and rows["xyz:EUR"]["upnl"] == pytest.approx(0.5)
    assert rows["HYPE spot"]["upnl"] == pytest.approx(100.0) and rows["HYPE spot"]["kind"] == "spot"     # the sale before the reset is not counted
    assert S["funding"] == pytest.approx(-2.0) and S["total"] == pytest.approx(SH_TOTAL)
    assert S["open"] == pytest.approx(sum(r["upnl"] for r in S["rows"])) == pytest.approx(1.2 + 0.5 + 10 - 100 + 100)
    assert S["total"] == pytest.approx(S["realized"] + S["open"]) == pytest.approx(S["held"] + S["not_held"] + S["unsplit"])
    # what the mainnet pilot would hold: not the HYPE hedge (perp or spot), not an isolated-only builder market
    assert [rows[c]["pilot"] for c in ("AAA", "xyz:SP500", "xyz:EUR", "HYPE", "HYPE spot")] == [True, True, False, False, False]
    assert S["held"] == pytest.approx(SH_ROWS["AAA"] + SH_ROWS["xyz:SP500"]) and S["unsplit"] == pytest.approx(-2.0)
    assert S["not_held"] == pytest.approx(SH_ROWS["xyz:EUR"] + SH_ROWS["HYPE"] + SH_ROWS["HYPE spot"])
    assert shadow(mids=None)["rows"][0]["mark"] in SH_PX.values()                 # no mainnet read: the shadow's own last marks
    modes = {"xyz:EUR": {"mode": "cross"}, "xyz:SP500": {"mode": "strictIsolated"}}       # mainnet's margin modes, when on file, decide
    assert T.pilot_holds("xyz:EUR", modes)[0] is True and T.pilot_holds("xyz:SP500", modes)[0] is False and T.pilot_holds("BTC")[0] is True


def test_carried_legs_open_at_a_reset_count_from_the_saved_baseline_or_are_marked_approximate():
    held = [sf(-900_000, "AAA", -1, 6, 6.2)] + [f for f in SH_FILLS if f["coin"] == "AAA" and T.parse_ms(f["t"]) >= T0][1:]   # short 6 across the reset, then 4 bought at 5.5
    S = T.shadow_since(held, {"AAA": -2.0}, {"AAA": 5.9}, T0, mids={"AAA": 5.8})
    assert S["flat_at_reset"] is False and S["approximate"] and "no price then was saved" in S["notes"][0]
    base = {"positions": {"AAA": [-6, 6.0]}, "equity": 100.0, "funding_paid": 3.0, "spot": [0, 40.0], "spot_net": 250.0}
    # the shadow's own running P&L: 100 at the reset, +2.00 on the 4 closed, +0.40 on the 2 left to its last mark (5.80), less cost and 1.00 of funding
    eq = 100.0 + 4 * (6.0 - 5.5) + 2 * (6.0 - 5.8) - 22 * C - 1.0
    B = T.shadow_since(held, {"AAA": -2.0}, {"AAA": 5.8}, T0, mids={"AAA": 5.8}, base=base, funding_paid=4.0, equity=eq, spot={"qty": 0.0, "cash": 250.0})
    assert B["from_baseline"] and not B["approximate"] and B["funding"] == pytest.approx(-1.0) and B["other"] == 0.0
    assert B["total"] == pytest.approx(eq - 100.0)
    lost = T.shadow_since(held[:1], {"AAA": -2.0}, {"AAA": 5.8}, T0, mids={"AAA": 5.8}, base=base, funding_paid=4.0, equity=eq)   # a fill line went missing
    assert lost["unreconciled"] == ["AAA"] and lost["approximate"] and lost["total"] == pytest.approx(eq - 100.0)   # the saved P&L still gives the total
    assert lost["other"] != 0.0
    spot_held = T.shadow_since([], {}, {"HYPE": 40.0}, T0, mids={"HYPE": 41.0}, spot={"qty": 50.0, "cash": -1900.0}, spot_orders=[])
    assert spot_held["spot_flat_at_reset"] is False and spot_held["approximate"] and any("HYPE spot leg held" in n for n in spot_held["notes"])
    unpriced = shadow(spot_orders=[{"t": T0 + 60_000, "side": 1, "qty": 100.0, "px": None}])
    assert unpriced["approximate"] and any("no price in the journal" in n for n in unpriced["notes"])


def test_the_shadows_cost_is_the_one_the_paper_venue_charges():
    src = (Path(T.__file__).parents[1] / "desk" / "execution.py").read_text(encoding="utf-8")
    a, b = re.search(r"^TAKER_BP, SLIP_BP = ([\d.]+), ([\d.]+)", src, re.M).groups()
    assert T.SHADOW_COST_BP == pytest.approx(float(a) + float(b))
    spot = (Path(T.__file__).parents[1] / "live" / "hl_core_exec.py").read_text(encoding="utf-8")
    assert T.SPOT_COST_BP == float(re.search(r"class PaperSpot:.*?cost_bp: float = ([\d.]+)", spot, re.S).group(1))


def test_the_full_stack_is_the_account_plus_the_carried_legs_and_adds_up(out):
    S = {**shadow(), "ok": True, "readings": [[T0 + 600_000, 1.0], [T0 + 1_200_000, 4.0]], "priced": "mainnet prices read just now"}
    out = {**out, "curves": {**out["curves"], "track": {**out["curves"]["track"], "pnl": [[T0, 0.0], [T0 + 600_000, 10.0], [T0 + 1_800_000, 30.0]]}}}
    Fs = T.full_stack(out, S)
    assert Fs["ok"] and Fs["account"] == pytest.approx(TOTAL) and Fs["carried"] == pytest.approx(SH_TOTAL)
    assert Fs["total"] == pytest.approx(Fs["account"] + Fs["carried"])
    assert Fs["carried"] == pytest.approx(Fs["carried_held"] + Fs["carried_not_held"] + Fs["carried_unsplit"])
    assert sum(r["total"] for r in Fs["by_coin"]) == pytest.approx(Fs["total"])
    assert sum(p["upnl"] for p in Fs["open"]) == pytest.approx(Fs["upnl"]) == pytest.approx(out["upnl"] + S["open"])
    assert Fs["total"] == pytest.approx(Fs["realized"] + Fs["upnl"])
    assert Fs["equity"] == pytest.approx(out["equity"] + SH_TOTAL) and Fs["account_equity"] == pytest.approx(out["equity"])
    carried = [p for p in Fs["open"] if p.get("carried")]
    assert sorted(p["coin"] for p in carried) == ["AAA", "HYPE", "HYPE spot", "xyz:EUR", "xyz:SP500"] and all(p["book"] == "carried" for p in carried)
    assert not any(p.get("carried") for p in Fs["open"] if p["coin"] in ("BTC", "XRP"))
    assert any(r["coin"] == "carried funding" and r["total"] == pytest.approx(-2.0) for r in Fs["by_coin"])
    for k in ("track", "1d", "7d", "all"):                                   # every period that starts at the reset is the same full stack
        assert Fs["windows"][k]["total"] == pytest.approx(Fs["total"]) and Fs["windows"][k]["open"] == pytest.approx(Fs["upnl"]), k
    cv = Fs["curves"]["track"]
    assert cv["pnl"][0] == [T0, 0.0]                                         # zero at the reset by definition, then only recorded points
    assert cv["pnl"][1] == [T0 + 600_000, pytest.approx(10.0 + 1.0)] and cv["pnl"][2] == [T0 + 1_200_000, pytest.approx(20.0 + 4.0)]
    # the line ends on its own two sources: the account's curve at its last point plus the carried figure now (no step to the headline)
    assert cv["pnl"][-1] == [T0 + 1_800_000, pytest.approx(30.0 + SH_TOTAL)] and cv["first_recorded"] == "1970-01-12T13:56:40Z" and cv["gap"] is False
    assert T.full_stack({"ok": False, "error": "x"}, S)["ok"] is False


def test_a_later_period_of_the_full_stack_needs_the_carried_figure_at_its_start(out):
    w1 = {**out["windows"]["1d"], "from_reset": False, "since": T._iso(T0 + 900_000), "total_pnl": 5.0}
    late = {**out, "windows": {**out["windows"], "1d": w1}}
    S = {**shadow(), "ok": True, "readings": [[T0 + 600_000, 1.0], [T0 + 1_200_000, 4.0]]}
    assert T.full_stack(late, S)["windows"]["1d"]["carried"] == pytest.approx(SH_TOTAL - 2.5)      # 2.50 at the start, between the two readings
    assert T.full_stack(late, {**S, "readings": []})["windows"]["1d"]["total"] is None             # not recorded then: no figure, not a guess


def test_the_shadow_is_read_from_the_copys_files_and_its_figure_is_logged(desk_file, monkeypatch):
    tmp = desk_file()
    base = tmp / "exec" / "stack_x" / "testnet"
    (base / "shadow").mkdir(parents=True)
    (tmp / "tn").mkdir()
    (tmp / "tn" / "runner.txt").write_text("stack_x\n")
    monkeypatch.setattr(T.D, "TESTNET", tmp / "tn")
    monkeypatch.setattr(T.D, "EXEC", tmp / "exec")
    monkeypatch.setattr(T.D, "runner_dir", lambda name: tmp / "exec" / name)
    T._EQ.clear()
    venue = {"equity": 77.0, "qty": {**SH_QTY, "OLD": 0.0}, "px": SH_PX, "funding_paid": 10.0, "funded_at": "x"}
    (base / "shadow" / "paper_venue.json").write_text(json.dumps(venue))
    (base / "shadow" / "paper_spot.json").write_text(json.dumps(SH_SPOT))
    (base / "shadow_fills.jsonl").write_text("\n".join(json.dumps(f) for f in SH_FILLS) + "\n")
    ran = lambda dt: time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime((T0 + dt) / 1000)) + "+00:00"
    (base / "journal.jsonl").write_text("\n".join(json.dumps(j) for j in [
        {"ran": ran(-800_000), "status": "flattened", "spot_orders": [{"side": -1, "qty": 70.0, "ok": True, "error": ""}], "orders": [{"coin": "HYPE", "side": 1, "mid": 39.0}], "fills": [{"ok": True}]},
        {"ran": ran(60_000), "status": "traded", "spot_orders": [{"side": 1, "qty": 100.0, "ok": True, "error": ""}, {"side": 1, "qty": 5.0, "ok": False, "error": "x"}],
         "orders": [{"coin": "AAA", "side": -1, "mid": 6.0}, {"coin": "HYPE", "side": -1, "mid": 40.0}], "fills": [{"ok": True}, {"ok": True}]}]) + "\n")
    assert T.journal_spot_orders(base / "journal.jsonl", T0) == [{"t": T0 + 60_000, "side": 1, "qty": 100.0, "px": 40.0}]
    S = T.shadow_view(mids_fn=lambda coins: {c: SH_MIDS[c] for c in coins if c in SH_MIDS})
    assert S["ok"] and S["runner"] == "stack_x" and S["since"] == T0_ISO and S["priced"] == "mainnet prices read just now"
    # first sight of this reset: the running funding total is written down, so funding counts from now and the page is told so
    assert S["funding"] == 0.0 and S["total"] == pytest.approx(SH_TOTAL + 2.0) and S["approximate"] and any("first recorded" in n for n in S["notes"])
    assert json.loads((tmp / T.SHADOW_BASE).read_text())["funding_paid"] == 10.0
    assert {r["coin"]: r["why"] for r in S["rows"]}["HYPE"].startswith("the hedge") and {r["coin"]: r["why"] for r in S["rows"]}["xyz:EUR"].startswith("isolated")
    logged = [json.loads(ln) for ln in (tmp / T.EQ_LOG).read_text().splitlines()]
    assert logged == [{"k": "sh:stack_x", "t": NOW, "eq": pytest.approx(SH_TOTAL + 2.0)}] and S["readings"] == [[NOW, pytest.approx(SH_TOTAL + 2.0)]]
    (base / "shadow" / "paper_venue.json").write_text(json.dumps({**venue, "funding_paid": 12.0}))
    assert T.shadow_view(mids_fn=lambda coins: dict(SH_MIDS))["total"] == pytest.approx(SH_TOTAL)       # 2.00 of funding since it was first recorded
    # a reset that saved the shadow (for this runner): counted from it, no recorded stand-in, nothing approximate
    desk_file(testnet_baseline_shadow={"runner": "stack_x", "positions": {}, "funding_paid": 11.0, "spot": [0, 40.0]})
    B = T.shadow_view(mids_fn=lambda coins: dict(SH_MIDS))
    assert B["from_baseline"] and B["funding"] == pytest.approx(-1.0) and not B["approximate"]
    snap = T.shadow_baseline_now()["testnet_baseline_shadow"]                # what the next reset should save (no mids: the last marks)
    assert snap["positions"]["AAA"] == [-6.0, 5.9] and "OLD" not in snap["positions"] and snap["funding_paid"] == 12.0 and snap["spot"] == [100.0, 40.5]
    assert snap["runner"] == "stack_x"
    def down(coins):
        raise OSError("no network")
    assert T.shadow_view(mids_fn=down)["priced"] == "the shadow's last marks"
    T._EQ.clear()


def test_the_phone_summary_and_the_page_show_the_full_stack_without_calling_it_money(out):
    S = {**shadow(), "ok": True, "readings": []}
    desk = {"active": "testnet", "live": out, "mainnet": {"ok": False}, "risk": {}, "paper": {"books": []}, "full": T.full_stack(out, S)}
    t = daily.text(desk)
    assert f"Full stack since the reset, " in t and f"P&L +${TOTAL + SH_TOTAL:,.2f} = account +${TOTAL:,.2f} real fills + ${SH_TOTAL:,.2f} carried legs, simulated at mainnet prices" in t
    assert "Full stack" not in daily.text({**desk, "active": "mainnet", "mainnet": out})
    for k in ('"apex.deskview"', "data-view", "dk-fs-split", "Full-stack value", "Account only", "real fills", "carried at mainnet prices", "simulation, not money", "/api/testnet/markets"):
        assert k in JS, k
    assert 'const FULL = !real && D.full' in JS                              # never for the real-money account


@node
def test_the_desk_view_is_full_stack_unless_this_browser_chose_the_account():
    src = "\n".join(re.search(rf"^const {n}\b.*$", JS, re.M).group(0) for n in ("deskView", "setDeskView"))
    out = run_node("""
      let store = {}; let broken = false;
      const localStorage = { getItem: (k) => { if (broken) throw new Error("blocked"); return k in store ? store[k] : null; }, setItem: (k, v) => { if (broken) throw new Error("blocked"); store[k] = String(v); } };
      """ + src + """
      const first = deskView(); setDeskView("account"); const kept = deskView(); setDeskView("full"); const back = deskView();
      broken = true; setDeskView("account"); const blocked = deskView();
      console.log(JSON.stringify({ first, kept, back, blocked }));
    """)
    assert out == {"first": "full", "kept": "account", "back": "full", "blocked": "full"}
