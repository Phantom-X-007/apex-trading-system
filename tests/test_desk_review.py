"""The reviewer's findings on the desk's full-stack view (2026-11-18), one test each: every figure right, agreeing with every other,
and never shown as exact when it is not. Offline: every exchange read is a stand-in."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest

from apex.app import daily, trading as T
from tests.test_desk_reset import (ADDR, BASE, FILLS, JS, LEDGER, MARKS, NOW, SH_FILLS, SH_MIDS, SH_PX, SH_QTY, SH_SPOT, SH_TOTAL, STATIC, T0,
                                   T0_ISO, TOTAL, desk_file, info_of, node, out, run_node, sf, shadow)

CSS = (STATIC / "app.css").read_text(encoding="utf-8")
SW = STATIC / "sw.js"
_ = (desk_file, out)                                          # fixtures used below


def iso(dt_ms: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime((T0 + dt_ms) / 1000)) + "+00:00"


@pytest.fixture
def copy(desk_file, monkeypatch):
    """The testnet copy stack_x's files in a temporary state folder: venue, spot leg, fills and journal, written by the test."""
    tmp = desk_file()
    base = tmp / "exec" / "stack_x" / "testnet"
    (base / "shadow").mkdir(parents=True)
    (tmp / "tn").mkdir()
    (tmp / "tn" / "runner.txt").write_text("stack_x\n")
    monkeypatch.setattr(T.D, "TESTNET", tmp / "tn")
    monkeypatch.setattr(T.D, "EXEC", tmp / "exec")
    monkeypatch.setattr(T.D, "runner_dir", lambda name: tmp / "exec" / name)
    T._EQ.clear()
    getattr(T, "_SINCE", {}).clear()

    def write(venue=None, spot=SH_SPOT, fills=SH_FILLS, journal=(), loop=None, gear=None):
        v = {"equity": 77.0, "qty": dict(SH_QTY), "px": dict(SH_PX), "funding_paid": 10.0} if venue is None else venue
        (base / "shadow" / "paper_venue.json").write_text(v if isinstance(v, str) else json.dumps(v))
        sp = base / "shadow" / "paper_spot.json"
        if spot is None:
            sp.unlink(missing_ok=True)
        else:
            sp.write_text(spot if isinstance(spot, str) else json.dumps(spot))
        (base / "shadow_fills.jsonl").write_text("".join(json.dumps(f) + "\n" for f in fills))
        (base / "journal.jsonl").write_text("".join(json.dumps(j) + "\n" for j in journal))
        if loop is not None:
            (tmp / "tn" / "loop.log").write_text("".join(f"{iso(dt)} {json.dumps({'status': 'ok', 'testnet': {'gear': g}})}\n" for dt, g in loop))
        if gear is not None:
            (tmp / "tn" / "gear.txt").write_text(str(gear))
        return tmp, base
    yield write
    T._EQ.clear()


ALL_MIDS = lambda coins: {c: SH_MIDS[c] for c in coins if c in SH_MIDS}


def logged(tmp: Path) -> list:
    p = tmp / T.EQ_LOG
    return [json.loads(ln) for ln in p.read_text().splitlines()] if p.exists() else []


# ------------------------------------------------------------------------------------------------ 1 BLOCKER: unknown flows
def test_a_failed_ledger_read_with_nothing_kept_gives_no_total_and_says_why(desk_file):
    desk_file()
    A = T.live_account(address=ADDR, info=info_of(fail=("userNonFundingLedgerUpdates",)))
    w = A["windows"]["track"]
    assert A["ok"] and A["equity"] == pytest.approx(BASE + 500 + TOTAL)
    assert w["total_pnl"] is None and w["exact"] is False and A["flows"]["known"] is False
    assert "could not be read" in A["total_error"] and A["flows"]["error"]
    for k in ("1d", "7d", "all"):                                            # every period that starts at the reset: the same blank
        assert A["windows"][k]["total_pnl"] is None, k
    # a list read in this process a moment ago stands in, but the figure is no longer called exact
    T._TRANSFERS.clear()
    T.live_account(address=ADDR, info=info_of())
    B = T.live_account(address=ADDR, info=info_of(fail=("userNonFundingLedgerUpdates",)))
    assert B["windows"]["track"]["total_pnl"] == pytest.approx(TOTAL) and B["windows"]["track"]["exact"] is False and B["flows"]["stale"]


def test_the_ledger_is_read_a_page_at_a_time(desk_file):
    desk_file()
    many = [{"time": T0 + 10_000 + i, "hash": f"h{i}", "delta": {"type": "deposit", "usdc": "1"}} for i in range(1200)]
    calls = []

    def paged(body):
        if body["type"] == "userNonFundingLedgerUpdates":
            calls.append(body["startTime"])
            return [x for x in many if x["time"] >= body["startTime"]][:500]
        return info_of()(body)
    A = T.live_account(address=ADDR, info=paged)
    assert A["flows"]["net"] == pytest.approx(1200) and len(calls) >= 3


# ------------------------------------------------------------------------------------------------ 2 BLOCKER: the spot leg's file
@pytest.mark.parametrize("spot", [None, '{"qty": 100.0, "ca', "{}"])
def test_an_unreadable_spot_leg_makes_the_simulated_legs_not_available_and_logs_nothing(copy, spot):
    tmp, _ = copy(spot=spot)
    S = T.shadow_view(mids_fn=ALL_MIDS)
    assert S["ok"] is False and "paper_spot.json" in S["error"] and "not available" in S["error"]
    assert logged(tmp) == []
    assert T.full_stack({"ok": True}, S)["ok"] is False


def test_an_unreadable_venue_file_is_named_as_such(copy):
    copy(venue='{"equity": ')
    S = T.shadow_view(mids_fn=ALL_MIDS)
    assert S["ok"] is False and "paper_venue.json" in S["error"] and "could not be read" in S["error"]


# ------------------------------------------------------------------------------------------------ 3 BLOCKER: linear full stack
def test_the_full_stack_of_a_week_of_minute_readings_builds_in_well_under_a_second():
    n, t0 = 20_000, 1_700_000_000_000
    acc = [[t0 + i * 60_000, float(i)] for i in range(n)]
    rd = [[t0 + i * 60_000 + 30_000, float(i)] for i in range(n)]
    A = {"ok": True, "at": T._iso(t0 + n * 60_000), "equity": 1000.0, "upnl": 0.0, "by_coin": [], "open": [],
         "windows": {k: {"since": T._iso(t0 + (0 if k == "track" else 3_600_000)), "from_reset": k == "track", "total_pnl": 1.0, "net_realized": 1.0}
                     for k in ("track", "1d", "2d", "7d", "all")}, "curves": {k: {"pnl": acc} for k in ("track", "1d", "7d", "all")}}
    S = {"ok": True, "total": 1.0, "rows": [], "open": 0.0, "realized": 0.0, "held": 0, "not_held": 0, "unsplit": 0, "readings": rd}
    a = time.perf_counter()
    Fs = T.full_stack(A, S)
    assert time.perf_counter() - a < 0.5 and Fs["ok"] and len(Fs["curves"]["track"]["pnl"]) <= 602
    assert T._at(acc, t0 + 90_000) == pytest.approx(1.5) and T._at(acc, t0 - 1) is None and T._at(acc, acc[-1][0] + 1) is None


# ------------------------------------------------------------------------------------------------ 4 BLOCKER: the engine note
def test_the_engine_reports_no_figure_of_its_own_for_the_simulated_legs(desk_file, monkeypatch, tmp_path):
    (tmp_path / "loop.log").write_text('2026-11-18T03:00:00+00:00 {"status": "ok", "testnet": {"gear": 3, "real_legs": ["A"], "shadow_legs": ["B", "C"]}}\n')
    monkeypatch.setattr(T.D, "TESTNET", tmp_path)
    E = T.engine()
    assert E["shadow_legs"] == 2 and "shadow_pnl" not in E and "shadow_gross" not in E
    assert "They are not in the figures above" not in JS and "E.shadow_pnl" not in JS


@node
def test_the_engine_note_shows_perp_and_spot_since_the_reset_from_the_full_stack():
    src = re.search(r"^function engineNote\b.*?^}", JS, re.S | re.M).group(0)
    helpers = 'const esc = (s) => String(s); const num = (v, d) => Number(v).toFixed(d); const money = (v, d = 2) => "$" + Math.abs(v).toFixed(d);' \
              'const signed$ = (v, d = 2) => (v >= 0 ? "+$" : "−$") + Math.abs(v).toFixed(d); const resetStamp = (s) => "18 Nov 10:11";'
    out = run_node(helpers + src + """
      const E = { real_legs: 48, shadow_legs: 30, gear: 3 };
      const F = { ok: true, carried: 686.55, legs: 30, carried_gross: 357021, since: "2026-11-18T02:11:30Z", gear: 3 };
      console.log(JSON.stringify({ full: engineNote(E, F, "full"), acct: engineNote(E, F, "account"), none: engineNote(E, { ok: false, error: "the spot leg is unreadable" }, "full") }));
    """)
    assert "+$686.55" in out["full"] and "perp and HYPE spot" in out["full"] and "since the reset" in out["full"] and "in the Full stack figures" in out["full"]
    assert "not in the Account only figures" in out["acct"] and "+$686.55" in out["acct"]
    assert "not available" in out["none"] and "spot leg is unreadable" in out["none"] and "$" not in out["none"]


# ------------------------------------------------------------------------------------------------ 5 SHOULD-FIX: a held position with no saved mark
def test_a_position_held_at_the_reset_without_a_saved_price_is_counted_as_the_exchange_counts_it(desk_file):
    desk_file(testnet_baseline_positions={"BTC": [2, 100.0]})               # ETH was held too, its price was not saved
    A = T.live_account(address=ADDR, info=info_of())
    eth = next(r for r in A["by_coin"] if r["coin"] == "ETH")
    assert eth["realized"] == pytest.approx(70 - 0.4 + 1.0)                 # the exchange's closed P&L from the original 55, not 0 from the first fill after
    closed = next(c for c in A["closed"] if c["coin"] == "ETH")
    assert closed["pnl"] == pytest.approx(70 - 0.4 + 1.0) and closed["carried_in"] is True
    btc = next(r for r in A["by_coin"] if r["coin"] == "BTC")
    assert btc["realized"] == pytest.approx(10 - 0.5 - 0.1 - 0.3)           # the saved one still counts from the reset's price
    wn = A["reset_warning"]
    assert "ETH" in wn and "the exchange counts it" in wn and "original entry" in wn and "not split by market" in wn


# ------------------------------------------------------------------------------------------------ 6 SHOULD-FIX: marks when the mids read fails
def test_old_marks_are_shown_as_old_and_never_logged(copy):
    tmp, base = copy()
    some = lambda coins: {c: SH_MIDS[c] for c in coins if c in ("AAA", "HYPE")}     # the builder markets' prices did not come back
    S = T.shadow_view(mids_fn=some)
    assert S["ok"] and sorted(S["stale"]) == ["xyz:EUR", "xyz:SP500"] and S["marked_at"]
    rows = {r["coin"]: r for r in S["rows"]}
    assert rows["AAA"]["priced"] == "mainnet now" and rows["xyz:EUR"]["priced"] == "last mark" and rows["xyz:EUR"]["mark"] == SH_PX["xyz:EUR"]
    assert logged(tmp) == []                                                  # a figure on old marks is not a point of the curve
    def down(coins):
        raise OSError("no network")
    D2 = T.shadow_view(mids_fn=down)
    assert D2["ok"] and len(D2["stale"]) == 4 and "OSError" in " ".join(D2["notes"]) and logged(tmp) == []
    G = T.shadow_view(mids_fn=ALL_MIDS)
    assert G["stale"] == [] and len(logged(tmp)) == 1


def test_mainnet_mids_records_a_builder_dex_failure_and_keeps_one_connection(monkeypatch):
    calls = []

    def post(body, timeout=4.0):
        calls.append(body.get("dex", ""))
        if body.get("dex") == "xyz":
            raise OSError("xyz down")
        return {"BTC": "100", "HYPE": "40"}
    monkeypatch.setattr(T, "_mn_post", post)
    T._MIDS_CACHE.clear()
    m = T.mainnet_mids(["BTC", "xyz:EUR"])
    assert m == {"BTC": 100.0} and m.errors and "xyz" in m.errors[0]
    T.mainnet_mids(["BTC", "xyz:EUR"])                                       # within a few seconds: from the cache, no new request
    assert calls.count("") == 1
    T._MIDS_CACHE.clear()


# ------------------------------------------------------------------------------------------------ 7 SHOULD-FIX: the baseline's runner
def test_a_simulated_legs_baseline_is_used_only_for_its_own_runner(copy, desk_file):
    copy()
    other = {"runner": "stack_OLD", "positions": {"BTC": [1, 50000]}, "equity": 5000.0, "funding_paid": 10.0, "spot": [0, 40.0], "spot_net": 250.0}
    desk_file(testnet_baseline_shadow=other)
    S = T.shadow_view(mids_fn=ALL_MIDS)
    assert S["ok"] and not S["from_baseline"] and "BTC" not in {r["coin"] for r in S["rows"]} and any("stack_OLD" in n for n in S["notes"])
    mine = {**other, "runner": "stack_x", "positions": {}}
    desk_file(testnet_baseline_shadow=mine)
    assert T.shadow_view(mids_fn=ALL_MIDS)["from_baseline"] is True
    desk_file(testnet_shadow_baseline=mine)                                   # the old name is still read
    assert T.shadow_view(mids_fn=ALL_MIDS)["from_baseline"] is True


def test_the_baseline_for_a_reset_is_exactly_the_keys_to_merge(copy):
    copy()
    rec = T.shadow_baseline_now(mids=dict(SH_MIDS))
    assert set(rec) == {"testnet_baseline_shadow", "testnet_baseline_shadow_note"}
    b = rec["testnet_baseline_shadow"]
    assert b["runner"] == "stack_x" and b["positions"]["AAA"] == [-6.0, 5.8] and b["spot"] == [100.0, 41.0]
    # valued at the mids: the shadow's own P&L moved from its last marks to them, so the baseline is one instant
    assert b["equity"] == pytest.approx(77.0 + sum(q * (SH_MIDS[c] - SH_PX[c]) for c, q in SH_QTY.items()))
    assert b["spot_net"] == pytest.approx(100.0 * 41.0 + SH_SPOT["cash"]) and "mainnet" in rec["testnet_baseline_shadow_note"]


# ------------------------------------------------------------------------------------------------ 8 SHOULD-FIX: the gear
def test_the_simulated_legs_are_put_on_the_accounts_gear(copy):
    copy(loop=[(-3_600_000, 3), (600_000, 3)], gear=3)
    S = T.shadow_view(mids_fn=ALL_MIDS)
    one = T.shadow_since(SH_FILLS, SH_QTY, SH_PX, T0, mids=SH_MIDS, funding_paid=10.0, funding_base=10.0, spot=SH_SPOT,
                         spot_orders=[], equity=77.0)["total"]
    assert S["ok"] and S["gear"] == 3 and S["total"] == pytest.approx(3 * one)
    assert next(r for r in S["rows"] if r["coin"] == "AAA")["qty"] == pytest.approx(18.0)


def test_a_gear_changed_since_the_reset_refuses_the_full_stack(copy):
    copy(loop=[(-3_600_000, 1), (600_000, 3)], gear=3)
    S = T.shadow_view(mids_fn=ALL_MIDS)
    assert S["ok"] is False and "gear" in S["error"] and "1x" in S["error"] and "3x" in S["error"]


# ------------------------------------------------------------------------------------------------ 9 SHOULD-FIX: drawdown and money moved
def test_drawdown_peak_is_the_reset_balance_plus_money_moved_since():
    A = {"ok": True, "equity": 150_100.0, "baseline_equity": 200_000.0, "open": [], "history": {}, "track_since": T0_ISO,
         "flows": {"net": -50_000.0, "events": [[T0 + 30_000, -50_000.0]]},
         "curves": {"track": {"value": [[T0 + 10_000, 200_050.0], [T0 + 40_000, 150_000.0], [T0 + 60_000, 150_100.0]]}},
         "windows": {"1d": {"total_pnl": 100.0, "since": T0_ISO, "from_reset": True}}}
    R = T.risk_view(A, None, "testnet")
    assert R["peak"] == pytest.approx(150_100.0) and R["drawdown"] == pytest.approx(0.0)
    A["equity"] = 150_050.0                                                    # 50 below the best, after the withdrawal
    assert T.risk_view(A, None, "testnet")["drawdown"] == pytest.approx(50 / 150_100)


# ------------------------------------------------------------------------------------------------ 10 SHOULD-FIX: reading since the reset
def test_fills_since_the_reset_are_read_however_many_came_after(copy):
    early = [sf(-900_000, "AAA", 1, 10, 5.0), sf(-800_000, "AAA", -1, 10, 6.0, reduce=True), sf(60_000, "AAA", -1, 6, 6.0)]
    churn = [sf(120_000 + i, "BBB", 1 if i % 2 == 0 else -1, 1, 3.0) for i in range(30_000)]       # about 6 MB after the reset
    tmp, base = copy(venue={"equity": 1.0, "qty": {"AAA": -6.0}, "px": {"AAA": 5.9}, "funding_paid": 0.0}, spot={"qty": 0.0, "cash": 0.0}, fills=early + churn)
    assert (base / "shadow_fills.jsonl").stat().st_size > 4_000_000
    S = T.shadow_view(mids_fn=lambda coins: {"AAA": 5.8, "BBB": 3.0, "HYPE": 40.0})
    aaa = next(r for r in S["rows"] if r["coin"] == "AAA")
    assert aaa["entry"] == pytest.approx(6.0) and "AAA" not in S["unreconciled"]
    rows = T._read_since(base / "shadow_fills.jsonl", T0 + 100_000, lambda j: T.parse_ms(j.get("t")))
    assert len(rows) == 30_000


# ------------------------------------------------------------------------------------------------ 11 SHOULD-FIX: reload once, even without storage
@node
def test_a_new_build_reloads_the_page_once_even_when_session_storage_is_blocked():
    src = re.search(r"^let APP_BUILD\b.*?^checkBuild\(\);", JS, re.S | re.M).group(0).rsplit("checkBuild();", 1)[0]
    out = run_node("""
      const win = { name: "" };
      async function open(meta, ping) {
        let reloads = 0;
        const document = { querySelector: (q) => (q === 'meta[name="apex-build"]' && meta ? { content: meta } : null) };
        const sessionStorage = { getItem() { throw new Error("blocked"); }, setItem() { throw new Error("blocked"); } };
        const location = { reload: () => reloads++ };
        const fetch = async () => ({ json: async () => ping });
        const busy = () => false, window = win;
        eval(%s + "; globalThis.__cb = checkBuild;");
        await __cb(); await __cb();
        return reloads;
      }
      (async () => {
        const first = await open("b1", { app_build: "b2" });              // the page is an old build: it reloads
        const second = await open("b1", { app_build: "b2" });             // the reload brought the same old page again (a kept copy): no loop
        const none = await open("b1", {});                                 // a server that does not say: nothing to compare
        console.log(JSON.stringify({ first, second, none }));
      })();
    """ % json.dumps(src))
    assert out == {"first": 1, "second": 0, "none": 0}


# ------------------------------------------------------------------------------------------------ 12 NOTES
def test_a_unified_account_is_its_spot_dollars_and_never_fewer_than_the_perp_side(desk_file):
    desk_file()
    st = T.account_state(ADDR, True, info_of())                              # perp 2,000 inside 10,535 spot dollars: the dollars are the account
    assert st["unified"] is True and st["equity"] == pytest.approx(BASE + 500 + TOTAL) and st["equity_ok"]
    # 2026-11-18 lane C review: the trading loop refuses a read whose spot dollars are below the perp value (stack_testnet.account_value);
    # the desk now does too, instead of taking the spot side as the equity and logging it
    big = {**info_of.__defaults__[3], "marginSummary": {"accountValue": str(BASE + 500 + TOTAL + 1)}}
    st = T.account_state(ADDR, True, info_of(state=big))
    assert st["unified"] is True and st["equity"] is None and st["equity_ok"] is False and "below the perp value" in st["error"]


def test_the_funding_record_is_written_whole(copy, monkeypatch):
    tmp, _ = copy()
    seen = []
    real = T.os.replace
    monkeypatch.setattr(T.os, "replace", lambda a, b: (seen.append(Path(b).name), real(a, b)))
    T.shadow_view(mids_fn=ALL_MIDS)
    assert T.SHADOW_BASE in seen and json.loads((tmp / T.SHADOW_BASE).read_text())["funding_paid"] == 10.0


def test_the_equity_log_is_kept_from_the_reset_and_bounded(desk_file, monkeypatch):
    tmp = desk_file()
    old = [{"k": "tnX", "t": T0 - 40 * 86_400_000 + i * 60_000, "eq": 1.0} for i in range(3000)]
    kept = [{"k": "tnX", "t": T0 + i * 60_000, "eq": 2.0} for i in range(50)]
    (tmp / T.EQ_LOG).write_bytes("".join(json.dumps(r) + "\r\n" for r in old + kept).encode())     # as a Windows text write leaves it
    monkeypatch.setattr(T, "EQ_LOG_MAX_BYTES", 50_000)
    T._EQ.clear()
    T.log_equity("tnX", NOW, 3.0)
    rows = logged(tmp)
    assert rows[0]["t"] == T0 and len(rows) == 51 and rows[-1]["eq"] == 3.0
    T._EQ.clear()
    assert len(T.equity_log("tnX")) == 51
    T._EQ.clear()


def test_the_full_stack_reports_its_exposure_and_its_curve_ends_on_its_own_source(out):
    S = {**shadow(), "ok": True, "readings": [[T0 + 600_000, 1.0], [T0 + 1_200_000, 4.0]], "priced": "mainnet prices read just now"}
    acc = [[T0, 0.0], [T0 + 600_000, 10.0], [T0 + 1_800_000, 30.0]]
    A = {**out, "curves": {**out["curves"], "track": {**out["curves"]["track"], "pnl": acc}}}
    Fs = T.full_stack(A, S)
    assert Fs["curves"]["track"]["pnl"][-1] == [T0 + 1_800_000, pytest.approx(30.0 + SH_TOTAL)]     # the account's curve plus the carried figure now
    X = Fs["exposure"]
    vals = [(p["value"] or 0) * (1 if p["side"] == "long" else -1) for p in Fs["open"] if "USD" not in p["coin"]]
    assert X["positions"] == len(vals) and X["gross"] == pytest.approx(sum(abs(v) for v in vals)) and X["net"] == pytest.approx(sum(vals))
    assert X["leverage"] == pytest.approx(X["gross"] / Fs["equity"]) and Fs["carried_gross"] > 0


def test_the_phone_summary_writes_each_sign_once_and_its_open_line_is_the_desks_default(out):
    S = {**shadow(), "ok": True, "readings": []}
    S = {**S, "total": -abs(S["total"])}
    desk = {"active": "testnet", "live": out, "mainnet": {"ok": False}, "risk": {}, "paper": {"books": []}, "full": T.full_stack(out, S)}
    t = daily.text(desk)
    assert "+ +$" not in t and "+ −$" not in t and "− −$" not in t
    F = desk["full"]
    assert f"Open: {len(F['open'])} positions (" in t and f"P&L {daily._m(F['upnl'])}" in t


@node
def test_the_page_waits_for_the_pc_after_an_update_and_takes_the_script_from_it():
    out = run_node("""
      const fs = require("fs"), vm = require("vm");
      const handlers = {}, store = new Map(), posted = [];
      const cache = { match: async (req) => store.get(req.url || req), put: async (req, res) => { store.set(req.url || req, res); } };
      let net = async () => { throw new Error("offline"); };
      const fast = (f, ms) => setTimeout(f, ms / 100);                    // the worker's clock, a hundred times faster
      const ctx = { self: { addEventListener: (k, f) => (handlers[k] = f), skipWaiting() {}, clients: { claim: async () => {}, matchAll: async () => [{ postMessage: (m) => posted.push(m) }] } },
        caches: { open: async () => cache, keys: async () => [], delete: async () => true }, location: { origin: "http://pc" }, URL,
        fetch: (req) => net(req), Response: class { constructor(b) { this.body = b; this.ok = true; this.type = "basic"; } clone() { return this; } },
        setTimeout: fast, Promise, console, Date };
      vm.runInNewContext(fs.readFileSync(%s, "utf8"), ctx);
      const res = (body) => ({ body, ok: true, redirected: false, type: "basic", clone() { return this; }, text: async () => body });
      const slow = (body, ms) => async () => new Promise((ok) => setTimeout(() => ok(res(body)), ms));
      const get = async (url, mode) => { let got; handlers.fetch({ request: { method: "GET", mode, url }, respondWith: (p) => (got = p), waitUntil() {} }); return (await got).body; };
      (async () => {
        store.set("http://pc/", res("old page"));
        net = slow("new page", 120);                                       // 12 s on the worker's clock: past the usual wait
        const before = await get("http://pc/", "navigate");                // no update seen: the kept copy, and the page is told when the new one lands
        await new Promise((ok) => setTimeout(ok, 200));
        const told = posted.length;
        await new Promise((ok) => handlers.activate({ waitUntil: (p) => p.then(ok) }));     // a new worker: an update
        store.set("http://pc/", res("old page"));
        const after = await get("http://pc/", "navigate");
        store.set("http://pc/static/app.js", res("old js"));
        net = async () => res("new js");
        const js = await get("http://pc/static/app.js", "no-cors");
        console.log(JSON.stringify({ before, told, after, js }));
      })();
    """ % json.dumps(str(SW)))
    assert out == {"before": "old page", "told": 1, "after": "new page", "js": "new js"}


# ------------------------------------------------------------------------------------------------ 13 MISSING: comparison, styles, reset record
def test_the_paper_runner_return_since_the_reset_is_read_from_its_journal(desk_file, monkeypatch):
    tmp = desk_file()
    d = tmp / "exec" / "stack_combo"
    d.mkdir(parents=True)
    monkeypatch.setattr(T.D, "runner_dir", lambda name: tmp / "exec" / name)
    (d / "journal.jsonl").write_text("".join(json.dumps({"ran": iso(dt), "equity": eq}) + "\n" for dt, eq in [(-7_200_000, 9_900.0), (-60_000, 10_000.0), (600_000, 10_050.0), (1_800_000, 10_150.0)]))
    P = T.paper_compare()
    assert P["ok"] and P["runner"] == "stack_combo" and P["base_equity"] == 10_000.0 and P["equity"] == 10_150.0 and P["return"] == pytest.approx(0.015)
    assert "paper at mainnet prices" in JS and "dk-compare" in JS
    (d / "journal.jsonl").write_text("")
    assert T.paper_compare()["ok"] is False


def test_the_new_page_elements_have_styles():
    for sel in (".seg.view", ".dk-kpis i + i", ".dk-banner", ".dk-compare", ".eng-note"):
        assert sel in CSS, sel


def test_the_reset_record_is_the_whole_desk_file_to_write(copy, desk_file, monkeypatch):
    tmp, _ = copy(loop=[(-60_000, 3)], gear=3)
    desk_file(owner_note="kept", testnet_shadow_baseline={"runner": "stack_x", "positions": {}})
    before = json.loads((tmp / "desk.json").read_text())
    monkeypatch.setattr(T.D, "testnet_address", lambda: ADDR)
    rec = T.reset_record(now=NOW + 5_000, info=info_of(), mids_fn=ALL_MIDS)
    assert rec["testnet_since"] == T._iso(NOW + 5_000) and rec["testnet_baseline_equity"] == pytest.approx(BASE + 500 + TOTAL)
    assert rec["testnet_baseline_positions"] == {"BTC": [2.0, 108.0], "XRP": [-50.0, 1.8]}
    assert rec["testnet_baseline_shadow"]["runner"] == "stack_x" and rec["testnet_baseline_gear"] == 3 and rec["owner_note"] == "kept"
    assert "testnet_shadow_baseline" not in rec and rec["testnet_baseline_shadow_note"]
    prev = rec["previous_resets"]
    assert len(prev) == 1 and prev[0]["testnet_since"] == before["testnet_since"] and prev[0]["testnet_baseline_positions"] == MARKS
    assert prev[0]["testnet_shadow_baseline"] == {"runner": "stack_x", "positions": {}} and prev[0]["replaced_at"] == T._iso(NOW + 5_000)
    assert json.loads((tmp / "desk.json").read_text()) == before                  # it writes nothing itself
    with pytest.raises(ValueError, match="balance"):
        T.reset_record(now=NOW, info=info_of(fail=("spotClearinghouseState",)), mids_fn=ALL_MIDS)
    copy(spot=None, loop=[(-60_000, 3)], gear=3)                                     # the simulated legs cannot be read: the reset says so
    r2 = T.reset_record(now=NOW, info=info_of(), mids_fn=ALL_MIDS)
    assert r2["testnet_baseline_shadow"] is None and "paper_spot.json" in r2["testnet_baseline_shadow_note"]


# ------------------------------------------------------------------------------------------------ 2026-11-18, on the owner's account
def test_the_pieces_of_one_order_are_applied_in_the_exchanges_sequence_not_by_trade_id():
    from tests.test_trading_desk import F
    """One order that met three resting orders gave three fills with one time and trade ids out of sequence. Sorted by (time, tid) the
    last piece came first, its startPosition (10.42) said AAVE was held at the reset, and 44 positions opened after the owner's reset were
    counted from the wrong start, so realized plus open P&L did not add up to the total."""
    reset = 1_000_000
    fills = [F(10, "AAVE", "A", 9.44, 100, 9.44, d="Close Long", tid=5),                            # closed before the reset
             F(reset + 60_000, "AAVE", "B", 4.0, 101, 10.42, d="Open Long", tid=1),                  # the last piece: lowest tid
             F(reset + 60_000, "AAVE", "B", 10.42, 100.5, 0.0, d="Open Long", tid=9),                # the first piece: from flat
             F(reset + 60_000, "AAVE", "B", 2.0, 101.5, 14.42, d="Open Long", tid=3)]
    assert T.positions_at(fills, reset) == {}
    order = sorted(fills, key=lambda f: T.fill_order(fills)[id(f)])
    assert [float(f["startPosition"]) for f in order] == [9.44, 0.0, 10.42, 14.42]
    ep = T.episodes(fills, "b", rebase={}, rebase_ms=reset)
    e = ep["open_episodes"]["AAVE"]
    assert e["avg"] == pytest.approx((10.42 * 100.5 + 4.0 * 101 + 2.0 * 101.5) / 16.42)


def test_the_full_stacks_realized_splits_into_closed_costs_and_funding_that_add_up(out):
    S = {**shadow(), "ok": True, "readings": []}
    Fs = T.full_stack(out, S)
    split = Fs["carried_closed"] - Fs["carried_cost"] + (S.get("funding") or 0.0) + Fs["carried_other"]
    assert split == pytest.approx(S["realized"]) and Fs["carried_volume"] == pytest.approx(sum(r["volume"] for r in S["rows"]))


def test_a_long_unrecorded_stretch_after_the_reset_is_not_drawn_as_a_straight_line(out):
    acc = [[T0, 0.0], [T0 + 3 * 3_600_000, -50.0], [T0 + 3 * 3_600_000 + 60_000, -40.0]]
    A = {**out, "curves": {**out["curves"], "track": {**out["curves"]["track"], "pnl": acc}}}
    late = {**shadow(), "ok": True, "readings": [[T0 + 3 * 3_600_000, 5.0]]}
    pts = T.full_stack(A, late)["curves"]["track"]["pnl"]
    assert pts and pts[0][0] == T0 + 3 * 3_600_000                     # starts where the carried figure was first recorded
    soon = {**shadow(), "ok": True, "readings": [[T0 + 120_000, 5.0]]}
    A2 = {**out, "curves": {**out["curves"], "track": {**out["curves"]["track"], "pnl": [[T0, 0.0], [T0 + 120_000, 1.0], [T0 + 180_000, 2.0]]}}}
    assert T.full_stack(A2, soon)["curves"]["track"]["pnl"][0] == [T0, 0.0]   # a short wait: the reset's zero is kept


def test_the_carried_closes_are_counted_like_the_accounts_closed_positions():
    shut = []
    T._walk(0.0, 0.0, [(1, 2.0, 100.0), (-1, 1.0, 110.0), (-1, 1.0, 120.0), (-1, 1.0, 90.0), (1, 1.0, 80.0)], 0.0, shut)
    # long 2 at 100, sold 1 at 110 and 1 at 120 (+30, one close); short 1 at 90, bought back at 80 (+10, a second close)
    assert shut == [pytest.approx(30.0), pytest.approx(10.0)]
    shut = []
    T._walk(0.0, 0.0, [(1, 1.0, 100.0), (-1, 2.0, 90.0), (1, 1.0, 95.0)], 10.0, shut)          # a flip closes one and opens the next
    assert len(shut) == 2 and shut[0] == pytest.approx(-10.0 - 0.1 - 0.09) and shut[1] == pytest.approx(-5.0 - 0.09 - 0.095)


def test_the_accounts_reads_are_sent_together(monkeypatch):
    import threading
    seen, gate = [], threading.Barrier(3, timeout=5)

    def info(body):
        gate.wait()                                         # each answer waits for the other two: only reads sent together get past
        seen.append(body["type"])
        return {"clearinghouseState": {"marginSummary": {"accountValue": "100"}, "assetPositions": []},
                "spotClearinghouseState": {"balances": [{"coin": "USDC", "total": "100", "hold": "0"}]},
                "userAbstraction": "unifiedAccount"}[body["type"]]
    st = T.account_state("0xabc", True, info)
    assert st["equity"] == 100.0 and sorted(seen) == ["clearinghouseState", "spotClearinghouseState", "userAbstraction"]


def test_the_carried_curve_is_drawn_from_the_reset_with_the_rebuilt_stretch_before_recording_began(copy, desk_file, monkeypatch):
    import hashlib
    base = {"runner": "stack_x", "positions": {}, "funding_paid": 10.0, "spot": [0, 40.0]}
    desk_file(testnet_baseline_shadow=base)
    tmp, _ = copy()
    key = "sh:stack_x@" + hashlib.sha1(json.dumps(base, sort_keys=True, default=str).encode()).hexdigest()[:10]
    first = T0 + 3 * 3_600_000
    (tmp / T.EQ_LOG).write_text(json.dumps({"k": key, "t": first, "eq": 5.0}) + "\n")
    started = []
    monkeypatch.setattr(T, "_start_backfill", lambda k, *a: started.append(k))
    S = T.shadow_view(mids_fn=ALL_MIDS)
    assert started == [key] and S["rebuilt_until"] is None          # not rebuilt yet: asked for once, off the request path
    (tmp / T.CARRIED_BACKFILL).write_text(json.dumps({"key": key, "points": [[T0, 0.0], [T0 + 300_000, 1.0], [first - 300_000, 4.0]]}))
    T._EQ.clear()
    S = T.shadow_view(mids_fn=ALL_MIDS)
    assert [r[0] for r in S["readings"]][:2] == [T0, T0 + 300_000] and S["readings"][-1][0] >= first and S["rebuilt_until"]


def test_what_earned_and_what_cost_adds_up_to_the_full_stack_and_puts_the_hedge_on_its_own(out):
    S = {**shadow(), "ok": True, "readings": []}
    F = T.full_stack(out, S)
    R = T.attribution(out, S, F)
    g = {x["key"]: x for x in R["groups"]}
    assert R["ok"] and R["total"] == pytest.approx(F["total"])
    assert g["account"]["total"] == pytest.approx(F["account"])
    from tests.test_desk_reset import SH_ROWS
    assert g["hedge"]["total"] == pytest.approx(sum(v for k, v in SH_ROWS.items() if k.startswith("HYPE")))
    for x in R["groups"]:
        assert x["total"] == pytest.approx(x["closed"] - x["costs"] + x["funding"] + x["open"] + x["other"])
    assert R["before_costs"] - R["costs"] + R["funding"] + sum(x["other"] for x in R["groups"]) == pytest.approx(R["total"])
