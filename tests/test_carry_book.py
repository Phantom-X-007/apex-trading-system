"""Offline tests for the carry forward book (apex/fund/carry_forward_book.py): fee, funding and basis math, idempotency, fail-closed,
causality (the future and the order of the data change nothing before them), exits, the margin band, the hash chain and crash repair.
Every market answer comes from FakeVenue below; nothing touches the network."""
from __future__ import annotations

import copy
import json
import random
from decimal import Decimal
from pathlib import Path

import pytest

from apex.fund import carry_forward_book as cb

D = Decimal
H = cb.H_MS
DAY0 = 1795651200000                     # 2026-11-26T00:00:00Z (an HL settlement hour seen live)
T0 = DAY0 + 5 * 60 * 1000                # 00:05 UTC
WALL0 = 1795651500.0                     # PC wall clock for the lock and --if-due (seconds); its own clock, never compared with T0

SMALL = copy.deepcopy(cb.PARAMS)
SMALL["universe"] = {"CC_HL": ["HYPE", "BTC"], "CC_BX": ["ZRO"]}
SMALL["max_positions"] = {"CC_HL": 2, "CC_BX": 1}


class FakeVenue:
    """Hyperliquid /info and Binance /api/v3 as the book reads them, at exchange time self.t."""

    def __init__(self, t=T0):
        self.t = t
        self.mono_t = 1000.0
        self.perp = {"HYPE": D("60"), "BTC": D("60000"), "ZRO": D("1.05")}
        self.spot = {"HYPE": D("60"), "BTC": D("60000")}            # HL spot, USDC
        self.bn = {"ZRO": D("1.05")}                                 # Binance spot, USDT number (HL perps track it, research E)
        self.fx = D("1.0012")                                        # USDCUSDT
        self.half_bp = D("1")                                        # half-spread of every book, bp
        self.level_sz = {"HYPE": D("1000"), "BTC": D("5"), "ZRO": D("100000")}
        self.fx_level = D("10000000")
        self.rate = {"HYPE": D("0.0000125"), "BTC": D("0.0000025"), "ZRO": D("0.0000125")}
        self.rate_fn = None                                          # (coin, hour) -> Decimal overrides self.rate
        self.book_time = {}                                          # coin -> exchange time override (stale books)
        self.bad = set()                                             # names whose book carries a NaN
        self.drop_hours = set()                                      # settlement hours the venue does not return
        self.meta_broken = False
        self.binance_down = False
        self.calls = []

    # -- helpers
    def rate_at(self, coin, h):
        return self.rate_fn(coin, h) if self.rate_fn else self.rate[coin]

    def levels(self, m, sz, n=20):
        hs = self.half_bp / cb.BP
        step = m * D("0.0001")
        bids = [(m * (1 - hs) - i * step, sz) for i in range(n)]
        asks = [(m * (1 + hs) + i * step, sz) for i in range(n)]
        return bids, asks

    def mono(self):
        self.mono_t += 0.1
        return self.mono_t

    # -- Hyperliquid
    def hl_post(self, body):
        self.calls.append(body)
        k = body["type"]
        if k == "metaAndAssetCtxs":
            if self.meta_broken:
                return {"error": "garbage"}
            uni = [{"name": "HYPE", "szDecimals": 2, "maxLeverage": 10}, {"name": "BTC", "szDecimals": 5, "maxLeverage": 40},
                   {"name": "ZRO", "szDecimals": 1, "maxLeverage": 5}]
            ctx = [{"dayNtlVlm": "500000000", "midPx": str(self.perp[u["name"]])} for u in uni]
            return [{"universe": uni}, ctx]
        if k == "spotMetaAndAssetCtxs":
            tokens = [{"name": "USDC", "index": 0, "szDecimals": 8}, {"name": "HYPE", "index": 150, "szDecimals": 2},
                      {"name": "UBTC", "index": 197, "szDecimals": 5}]
            uni = [{"tokens": [150, 0], "name": "@107", "index": 107}, {"tokens": [197, 0], "name": "@142", "index": 142}]
            return [{"tokens": tokens, "universe": uni}, [{"coin": "@142"}, {"coin": "@107"}]]
        if k == "l2Book":
            name = body["coin"]
            coin = {"@107": "HYPE", "@142": "BTC"}.get(name, name)
            m = self.spot[coin] if name.startswith("@") else self.perp[coin]
            bids, asks = self.levels(m, self.level_sz[coin])
            fmt = lambda lv: [{"px": "NaN" if name in self.bad else str(px), "sz": str(sz), "n": 1} for px, sz in lv]
            return {"coin": name, "time": self.book_time.get(name, self.t), "levels": [fmt(bids), fmt(asks)]}
        if k == "fundingHistory":
            coin, start = body["coin"], int(body["startTime"])
            h = -(-start // H) * H
            rows = []
            while h <= self.t and len(rows) < 500:
                if h not in self.drop_hours and h + 37 >= start and h + 37 <= self.t:
                    rows.append({"coin": coin, "fundingRate": str(self.rate_at(coin, h)), "premium": "0", "time": h + 37})
                h += H
            return rows
        if k == "candleSnapshot":
            r = body["req"]
            out, h = [], r["startTime"] // H * H
            while h <= r["endTime"]:
                out.append({"t": h, "T": h + H - 1, "s": r["coin"], "i": "1h", "c": str(self.perp[r["coin"]])})
                h += H
            return out
        raise AssertionError(f"unexpected info type {k}")

    # -- Binance spot
    def bn_get(self, path, params):
        self.calls.append((path, dict(params)))
        if self.binance_down:
            raise ConnectionResetError(10054, "forcibly closed")
        if path == "/api/v3/exchangeInfo":
            syms = json.loads(params["symbols"])
            out = []
            for s in syms:
                base = s[:-4]
                step = "1" if s == "USDCUSDT" else "0.01"
                out.append({"symbol": s, "status": "TRADING", "baseAsset": base, "quoteAsset": "USDT",
                            "filters": [{"filterType": "LOT_SIZE", "stepSize": step, "minQty": step},
                                        {"filterType": "NOTIONAL", "minNotional": "5"}]})
            return {"symbols": out}
        if path == "/api/v3/depth":
            s = params["symbol"]
            if s == "USDCUSDT":
                hs = D("0.00001")
                bids = [(self.fx - hs - i * D("0.00001"), self.fx_level) for i in range(20)]
                asks = [(self.fx + hs + i * D("0.00001"), self.fx_level) for i in range(20)]
            else:
                coin = s[:-4]
                bids, asks = self.levels(self.bn[coin], self.level_sz[coin])
            nan = s in self.bad
            return {"bids": [["NaN" if nan else str(p), str(z)] for p, z in bids], "asks": [["NaN" if nan else str(p), str(z)] for p, z in asks]}
        raise AssertionError(f"unexpected path {path}")


def run(tmp_path, fv, wall=WALL0, **kw):
    return cb.run_tick(tmp_path, hl_post=fv.hl_post, bn_get=fv.bn_get, mono=fv.mono, wall=lambda: wall, params=SMALL, **kw)


def folder(tmp_path) -> Path:
    return tmp_path / cb.DEFAULT_SUBDIR


def state(tmp_path):
    return cb.load_state((folder(tmp_path) / "book_state.json").read_bytes())


def ticks(tmp_path):
    p = folder(tmp_path) / "ticks.jsonl"
    return [json.loads(x) for x in p.read_bytes().split(b"\n") if x] if p.exists() else []


def advance(fv, hours=1):
    fv.t += hours * H


# ------------------------------------------------------------------------------------------------ safety
def test_no_live_order_capability():
    assert cb.LIVE_ORDER_CAPABLE is False
    assert cb.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert cb.API_KEYS_USED is False
    src = Path(cb.__file__).read_text(encoding="utf-8")
    for forbidden in ("api.hyperliquid.xyz/exchange", "/api/v3/order", "/fapi/", "sapi/", "X-MBX-APIKEY", "signature="):
        assert forbidden not in src
    for forbidden_import in ("apex.live", "apex.desk.execution", "eth_account", "ccxt"):
        assert f"import {forbidden_import}" not in src and f"from {forbidden_import}" not in src


def test_refuses_mainnet_and_non_paper_folders(tmp_path):
    (tmp_path / "state" / "mainnet").mkdir(parents=True)
    with pytest.raises(ValueError):
        cb._assert_safe_dir(tmp_path, tmp_path / "state" / "mainnet" / "carry")
    with pytest.raises(ValueError):
        cb._assert_safe_dir(tmp_path, tmp_path / "state" / "fund" / "carry")
    cb._assert_safe_dir(tmp_path, tmp_path / cb.DEFAULT_SUBDIR)


# ------------------------------------------------------------------------------------------------ math
def _book(bid, ask, sz="1000000", t=T0):
    return {"bids": [(D(bid), D(sz))], "asks": [(D(ask), D(sz))], "t": t}


def _snap(perp=("60.00", "60.02"), spot=("59.99", "60.01"), bn=("1.0499", "1.0501"), bnperp=("1.0499", "1.0501"), fx=("1.0011", "1.0013")):
    return {"t_ms": T0,
            "fx": {"book": _book(*fx, sz="100000000", t=None), "step": D(1), "min_qty": D(1), "min_notional": D(5)},
            "sleeves": {
                "CC_HL": {"inst": {"HYPE": {"perp": {"book": _book(*perp), "step": D("0.01"), "day_vol": D("1e9")},
                                            "spot": {"book": _book(*spot), "step": D("0.01"), "venue": "hyperliquid", "symbol": "@107",
                                                     "quote": "USDC"}}}},
                "CC_BX": {"inst": {"ZRO": {"perp": {"book": _book(*bnperp), "step": D("0.1"), "day_vol": D("1e9")},
                                           "spot": {"book": _book(*bn, t=None), "step": D("0.01"), "min_qty": D("0.01"),
                                                    "min_notional": D("5"), "venue": "binance", "symbol": "ZROUSDT", "quote": "USDT"}}}}}}


def _pos(coin):
    return {"coin": coin, "status": "open", "target_spot_usdc": D("1e9"), "spot_qty": D(0), "perp_qty": D(0), "perp_entry_px": D(0),
            "spot_cost_quote": D(0), "entry_basis_bp": D(0), "fx_ref": D(1), "funding_usdc": D(0), "fees_usdc": D(0),
            "opened_ms": T0, "funding_through_h": cb.hour_of(T0)}


def test_fee_math_hl_round_trip_is_exact():
    """Open and close 100 HYPE at once: the cost is the two spreads plus the four taker fees, to the last digit."""
    sl = cb.new_sleeve("CC_HL")
    cx = cb._Ctx("CC_HL", sl, _snap(), cb.PARAMS)
    p = _pos("HYPE")
    sl["positions"]["HYPE"] = p
    cx.open_slice(p, D(100), "entry")
    assert sl["cash_usdc"] == D("91994.7993")            # 100000 - 100*60.01*(1+0.0007) - margin 6000/3
    assert sl["perp_margin_usdc"] == D("1997.3")         # 2000 - 6000*0.00045
    assert p["spot_qty"] == D(100) and p["perp_qty"] == D(-100) and p["perp_entry_px"] == D("60")
    cx.close_slice(p, D(100), "exit")
    assert p["spot_qty"] == 0 and p["perp_qty"] == 0
    del sl["positions"]["HYPE"]
    # spreads 2 + 2, fees 4.2007 + 4.1993 (spot 7 bp) + 2.7 + 2.7009 (perp 4.5 bp)
    assert sl["cash_usdc"] + sl["perp_margin_usdc"] == D("99982.1991")
    assert cx.nav() == D("99982.1991")
    assert sl["totals"]["fees_usdc"] == D("13.8009")
    assert [f["leg"] for f in cx.fills] == ["hl_spot", "hl_perp", "hl_spot", "hl_perp"]
    assert all(f["vwap"] != 0 for f in cx.fills)


def test_fee_math_bx_round_trip_charges_conversion_and_transfer():
    sl = cb.new_sleeve("CC_BX")
    cx = cb._Ctx("CC_BX", sl, _snap(), cb.PARAMS)
    p = _pos("ZRO")
    sl["positions"]["ZRO"] = p
    cx.open_slice(p, D(10000), "entry")
    assert p["spot_qty"] == D(10000) and p["perp_qty"] == D(-10000)
    assert sl["cash_usdt"] >= 0 and sl["totals"]["transfer_usdc"] == D("1.00")
    legs = [f["leg"] for f in cx.fills]
    assert legs == ["fx", "bn_spot", "hl_perp"]
    fx_fill = cx.fills[0]
    assert fx_fill["side"] == "sell_usdc" and fx_fill["qty"] == fx_fill["qty"].to_integral_value()   # USDCUSDT step 1
    cx.close_slice(p, D(10000), "exit")
    del sl["positions"]["ZRO"]
    nav = cx.nav()
    cost = D(100000) - nav
    notional = D(10000) * D("1.05")
    fees = notional * 2 * (D("10") + D("4.5") + D("10")) / cb.BP       # Binance spot, HL perp, conversion: in and out
    spreads = notional * D("0.0002") * 2 / D("1.05") + notional * D("0.0002") / D("1.0012")
    assert sl["totals"]["transfer_usdc"] == D("2.00")
    assert fees + D("2") < cost < fees + spreads + D("2") + D("1")        # +1: one USDC of conversion rounding at most
    assert sl["perp_margin_usdc"] == 0


def test_basis_applies_the_usdc_usdt_rule():
    """HL perp and Binance USDT spot at the same number differ by x in value (research E): +12 bp at x = 1.0012."""
    snap = _snap(bn=("1.0499", "1.0501"), bnperp=("1.0499", "1.0501"), fx=("1.0011", "1.0013"))
    cx = cb._Ctx("CC_BX", cb.new_sleeve("CC_BX"), snap, cb.PARAMS)
    assert cx.numbers_basis_bp("ZRO") == 0
    assert cx.basis_bp("ZRO").quantize(D("0.000001")) == D("12.000000")
    assert cx.spot_value_usdc("ZRO", D(1000)) == D(1000) * D("1.05") / D("1.0012")
    hl = cb._Ctx("CC_HL", cb.new_sleeve("CC_HL"), snap, cb.PARAMS)
    assert hl.x_mid == 1 and hl.basis_bp("HYPE") == (D("60.01") / D("60.00") - 1) * cb.BP


def test_funding_accrual_math_and_sign():
    rows = [(DAY0 + k * H, DAY0 + k * H + 37, D("0.0000125") * (k + 1)) for k in range(0, 6)]
    px = {DAY0 + k * H: D("60") + k for k in range(0, 6)}
    acc = cb.accrue_funding(D("-100"), DAY0, DAY0 + 5 * H, rows, px, D("99"), 2, DAY0 + 5 * H + 60_000)
    # entry hour DAY0 is not paid; hours 1..5 at px 61..65 and rates 2..6 x 1.25e-5; the short receives
    want = sum(D(100) * (D(60) + k) * D("0.0000125") * (k + 1) for k in range(1, 6))
    assert acc["usdc"] == want and acc["usdc"] > 0 and acc["n"] == 5 and acc["px_fallbacks"] == 0
    long_acc = cb.accrue_funding(D("100"), DAY0, DAY0 + 5 * H, rows, px, D("99"), 2, DAY0 + 5 * H + 60_000)
    assert long_acc["usdc"] == -want                                   # a long pays a positive rate
    # a settlement not yet published at t is not used, and refuses the accrual when it is recent
    with pytest.raises(cb.DataError):
        cb.accrue_funding(D("-100"), DAY0, DAY0 + 5 * H, rows, px, D("99"), 2, DAY0 + 5 * H + 10)
    # an old hole is the venue's record: unpaid and counted; a missing candle falls back to the mid and is counted
    holed = [r for r in rows if r[0] != DAY0 + H]
    acc2 = cb.accrue_funding(D("-100"), DAY0, DAY0 + 5 * H, holed, {}, D("99"), 2, DAY0 + 5 * H + 60_000)
    assert acc2["venue_missing"] == 1 and acc2["px_fallbacks"] == 4 and acc2["n"] == 4


def test_funding_stats_math():
    rows = [(DAY0 - k * H, DAY0 - k * H + 37, D("0.00002") if k % 4 else D("-0.00001")) for k in range(0, 168)]
    st = cb.funding_stats(rows, DAY0 + 1000, 168)
    assert st["n"] == 168 and st["coverage"] == 1
    mean = (D("0.00002") * 126 + D("-0.00001") * 42) / 168
    assert st["mean"] == mean and st["ann"] == mean * 8760 and st["pos_share"] == D(126) / 168


# ------------------------------------------------------------------------------------------------ causality (GROUND_TRUTH 6.1, 6.5)
def _series(coin, n_hours, seed):
    rnd = random.Random(seed)
    return [(DAY0 - k * H, DAY0 - k * H + 37, D(rnd.randint(-20, 60)) * D("0.000001")) for k in range(n_hours)]


MARKET = {"rt_cost_bp": D("30"), "day_vol": D("1e9"), "spot_spread_bp": D("2"), "perp_spread_bp": D("2"), "basis_bp": D("1")}


def test_selection_ignores_the_future_and_input_order():
    t = DAY0 + 1000
    rows = _series("ZRO", 800, 7)
    base = cb.canon(cb.evaluate_candidate("ZRO", rows, t, MARKET))
    future = [(DAY0 + k * H, DAY0 + k * H + 37, D("-0.03")) for k in range(1, 400)]     # wild future settlements
    assert cb.canon(cb.evaluate_candidate("ZRO", rows + future, t, MARKET)) == base
    shuffled = list(rows + future)
    random.Random(3).shuffle(shuffled)
    assert cb.canon(cb.evaluate_candidate("ZRO", shuffled, t, MARKET)) == base
    # a settlement stamped after t, even one labelled with the current hour, is not known yet
    without_now = [r for r in rows if r[0] != cb.hour_of(t)]
    late = [(cb.hour_of(t), t + 1, D("-0.03"))]
    assert cb.canon(cb.evaluate_candidate("ZRO", without_now + late, t, MARKET)) ==         cb.canon(cb.evaluate_candidate("ZRO", without_now, t, MARKET))
    # not vacuous: changing a past settlement inside the window does move it
    changed = [(h, tm, (r + D("0.0004")) if h == DAY0 - 3 * H else r) for h, tm, r in rows]
    assert cb.canon(cb.evaluate_candidate("ZRO", changed, t, MARKET)) != base


def test_prefix_sha256_of_hourly_decisions_is_unchanged_by_the_future():
    """Decide every hour for 72 h; change everything after hour k; the sha256 of the decisions up to k must not move."""
    rows = _series("ZRO", 800, 11) + [(DAY0 + k * H, DAY0 + k * H + 37, D("0.00001")) for k in range(1, 80)]
    times = [DAY0 + k * H + 120_000 for k in range(72)]

    def decisions(rs):
        return [cb.canon(cb.evaluate_candidate("ZRO", rs, t, MARKET)) + cb.canon(cb.exit_signal(rs, t, D(0), D(0)) or "") for t in times]

    full = decisions(rows)
    for k in (5, 30, 60):
        cut = times[k]
        future_changed = [(h, tm, r) for h, tm, r in rows if tm <= cut] + \
                         [(h, tm, -r * 7 - D("0.0001")) for h, tm, r in rows if tm > cut]
        other = decisions(future_changed)
        assert cb.sha256_hex(b"".join(full[:k + 1])) == cb.sha256_hex(b"".join(other[:k + 1]))
        assert full[k + 1:] != other[k + 1:]                          # and the change is seen once it is in the past


def test_whole_tick_ignores_future_funding(tmp_path):
    fv = FakeVenue()
    st0 = cb.new_state(fv.t, SMALL)
    snap, funding, candles = cb.gather(st0, tmp_path / "f", hl_post=fv.hl_post, bn_get=fv.bn_get, mono=fv.mono, params=SMALL)
    a = cb.tick_book(st0, snap, funding, candles, SMALL)
    fut = {c: list(rs) + [(fv.t + k * H, fv.t + k * H + 37, D("-0.04")) for k in range(1, 100)] for c, rs in funding.items()}
    b = cb.tick_book(st0, snap, fut, candles, SMALL)
    assert cb.canon(a[0]["sleeves"]) == cb.canon(b[0]["sleeves"])
    assert cb.canon(a[0]["pending"]) == cb.canon(b[0]["pending"])


# ------------------------------------------------------------------------------------------------ the forward book end to end
def test_first_run_enters_and_writes_genesis(tmp_path):
    fv = FakeVenue()
    rep = run(tmp_path, fv)
    assert rep["status"] == "OK" and rep["fresh"]
    st = state(tmp_path)
    hl = st["sleeves"]["CC_HL"]
    assert "HYPE" in hl["positions"] and "BTC" not in hl["positions"]          # BTC at 2.19 %/yr fails the 5 % floor
    p = hl["positions"]["HYPE"]
    assert p["spot_qty"] == -p["perp_qty"] > 0
    bx = st["sleeves"]["CC_BX"]
    assert "ZRO" in bx["positions"] and bx["positions"]["ZRO"]["spot_quote"] == "USDT"
    led = (folder(tmp_path) / "ledger.jsonl").read_bytes()
    v = cb.verify_ledger(led)
    assert v["ok"] and v["lines"] == 1
    g = json.loads(led.split(b"\n")[0])
    assert g["kind"] == "genesis" and g["params_sha256"] == cb.params_sha256(SMALL) and g["live_order_capable"] is False
    recs = ticks(tmp_path)
    assert {r["sleeve"] for r in recs} == {"CC_HL", "CC_BX"}
    hl_rec = next(r for r in recs if r["sleeve"] == "CC_HL")
    assert hl_rec["candidates"]["BTC"]["pass"] is False and "carry_below_min" in hl_rec["candidates"]["BTC"]["reasons"]
    assert D(hl_rec["nav_usdc"]) < D(100000) and D(hl_rec["liq_nav_usdc"]) < D(hl_rec["nav_usdc"])
    summ = json.loads((folder(tmp_path) / "summary.json").read_text(encoding="utf-8"))
    assert summ["live_order_capable"] is False and summ["sleeves"]["CC_HL"]["positions"]["HYPE"]["spot_qty"]


def test_rerun_inside_the_hour_changes_nothing(tmp_path):
    fv = FakeVenue()
    run(tmp_path, fv)
    names = ("book_state.json", "ticks.jsonl", "ledger.jsonl", "summary.json")
    before = {n: (folder(tmp_path) / n).read_bytes() for n in names}
    fv.t += 20 * 60 * 1000                      # same exchange hour, prices moved
    fv.perp["HYPE"] = D("61")
    rep = run(tmp_path, fv)
    assert all(rep["sleeves"][n]["status"] == "ALREADY_DONE" for n in cb.SLEEVES)
    assert {n: (folder(tmp_path) / n).read_bytes() for n in names} == before
    calls = len(fv.calls)
    rep = run(tmp_path, fv, if_due=True)
    assert rep["status"] == "NOT_DUE" and len(fv.calls) == calls             # --if-due reads nothing
    assert {n: (folder(tmp_path) / n).read_bytes() for n in names} == before


def test_next_hour_accrues_realized_funding_exactly(tmp_path):
    fv = FakeVenue()
    run(tmp_path, fv)
    q_hype = -state(tmp_path)["sleeves"]["CC_HL"]["positions"]["HYPE"]["perp_qty"]
    q_zro = -state(tmp_path)["sleeves"]["CC_BX"]["positions"]["ZRO"]["perp_qty"]
    advance(fv)
    fv.rate["HYPE"] = D("0.00002")              # the settlement just paid; the book must use it, not a prediction
    rep = run(tmp_path, fv, wall=WALL0 + 3600)
    assert rep["status"] == "OK"
    rec = next(r for r in ticks(tmp_path) if r["sleeve"] == "CC_HL" and r["hour_ms"] == cb.hour_of(fv.t))
    assert D(rec["funding"]["HYPE"]["usdc"]) == q_hype * D("60") * D("0.00002")
    assert rec["funding"]["HYPE"]["settlements"] == 1 and rec["funding"]["HYPE"]["px_fallbacks"] == 0
    bx = next(r for r in ticks(tmp_path) if r["sleeve"] == "CC_BX" and r["hour_ms"] == cb.hour_of(fv.t))
    assert D(bx["funding"]["ZRO"]["usdc"]) == cb.q(q_zro * D("1.05") * D("0.0000125"))


def test_usdc_usdt_move_is_booked_as_basis_pnl(tmp_path):
    fv = FakeVenue()
    run(tmp_path, fv)
    p = state(tmp_path)["sleeves"]["CC_BX"]["positions"]["ZRO"]
    x0, q_spot = p["fx_ref"], p["spot_qty"]
    advance(fv)
    fv.fx = D("1.0030")                        # USDT weakens against USDC
    run(tmp_path, fv, wall=WALL0 + 3600)
    st = state(tmp_path)
    want = cb.q(q_spot * D("1.05") * (1 / D("1.0030") - 1 / x0))
    assert st["sleeves"]["CC_BX"]["totals"]["fx_pnl_usdc"] == want and want < 0


def test_thin_books_build_over_several_hours(tmp_path):
    fv = FakeVenue()
    fv.level_sz["HYPE"] = D("20")              # 400 HYPE visible a side: 30 % = 120 a slice against a 625 target
    run(tmp_path, fv)
    p = state(tmp_path)["sleeves"]["CC_HL"]["positions"]["HYPE"]
    assert p["spot_qty"] == D(120)
    for k in range(1, 6):
        advance(fv)
        run(tmp_path, fv, wall=WALL0 + 3600 * k)
    p = state(tmp_path)["sleeves"]["CC_HL"]["positions"]["HYPE"]
    assert p["spot_qty"] == -p["perp_qty"] and D(600) <= p["spot_qty"] <= D(625)


def test_negative_funding_window_exits(tmp_path):
    fv = FakeVenue()
    run(tmp_path, fv)
    assert "HYPE" in state(tmp_path)["sleeves"]["CC_HL"]["positions"]
    turn = fv.t
    fv.rate_fn = lambda c, h: D("-0.00003") if (c == "HYPE" and h > turn) else fv.rate[c]
    exited_at = None
    for k in range(1, 40):
        advance(fv)
        run(tmp_path, fv, wall=WALL0 + 3600 * k)
        if "HYPE" not in state(tmp_path)["sleeves"]["CC_HL"]["positions"]:
            exited_at = k
            break
    assert exited_at is not None
    ev = [e for r in ticks(tmp_path) if r["sleeve"] == "CC_HL" for e in r["events"]]
    assert any(e["event"] == "EXIT_SIGNAL" and e["why"] == "funding_negative_72h" for e in ev)
    assert any(e["event"] == "CLOSED" for e in ev)
    st = state(tmp_path)["sleeves"]["CC_HL"]
    assert st["perp_margin_usdc"] == 0 and st["cooldown"].get("HYPE")
    # it does not come straight back while the 72 h mean is still negative
    advance(fv)
    run(tmp_path, fv, wall=WALL0 + 3600 * 50)
    assert "HYPE" not in state(tmp_path)["sleeves"]["CC_HL"]["positions"]


def test_basis_blowout_exits(tmp_path):
    fv = FakeVenue()
    run(tmp_path, fv)
    advance(fv)
    fv.spot["HYPE"] = D("58.5")                # perp 60 vs spot 58.5: +256 bp from an entry near 0
    run(tmp_path, fv, wall=WALL0 + 3600)
    ev = [e for r in ticks(tmp_path) if r["sleeve"] == "CC_HL" for e in r["events"]]
    assert any(e["event"] == "EXIT_SIGNAL" and e["why"] == "basis_blowout" for e in ev)
    assert "HYPE" not in state(tmp_path)["sleeves"]["CC_HL"]["positions"]


def test_margin_band_tops_up_then_trims(tmp_path):
    fv = FakeVenue()
    run(tmp_path, fv)
    advance(fv)
    fv.perp["HYPE"], fv.spot["HYPE"] = D("90"), D("90")       # +50 %: the short loses its margin, the spot gains
    run(tmp_path, fv, wall=WALL0 + 3600)
    rec = next(r for r in ticks(tmp_path) if r["sleeve"] == "CC_HL" and r["hour_ms"] == cb.hour_of(fv.t))
    assert any(e["event"] == "MARGIN_TOP_UP" for e in rec["events"])
    st = state(tmp_path)
    sl = st["sleeves"]["CC_HL"]
    p = sl["positions"]["HYPE"]
    lev = (-p["perp_qty"] * D("90")) / (sl["perp_margin_usdc"] + p["perp_qty"] * (D("90") - p["perp_entry_px"]))
    assert D("1.5") <= lev <= D("4.5")
    # no idle USDC left: the next jump must trim both legs equally
    raw = json.loads((folder(tmp_path) / "book_state.json").read_text(encoding="utf-8"))
    raw["sleeves"]["CC_HL"]["cash_usdc"] = "0"
    (folder(tmp_path) / "book_state.json").write_text(json.dumps(raw), encoding="utf-8")
    advance(fv)
    fv.perp["HYPE"], fv.spot["HYPE"] = D("130"), D("130")
    run(tmp_path, fv, wall=WALL0 + 7200)
    rec = next(r for r in ticks(tmp_path) if r["sleeve"] == "CC_HL" and r["hour_ms"] == cb.hour_of(fv.t))
    assert any(e["event"] == "TRIM" for e in rec["events"])
    p2 = state(tmp_path)["sleeves"]["CC_HL"]["positions"]["HYPE"]
    assert p2["spot_qty"] == -p2["perp_qty"] and p2["spot_qty"] < p["spot_qty"]


# ------------------------------------------------------------------------------------------------ fail closed
def test_broken_meta_writes_nothing(tmp_path):
    fv = FakeVenue()
    fv.meta_broken = True
    rep = run(tmp_path, fv)
    assert rep["status"] == "HELD_FAIL_CLOSED"
    assert not (folder(tmp_path) / "book_state.json").exists() and not (folder(tmp_path) / "ledger.jsonl").exists()


def test_nan_on_a_held_book_holds_that_sleeve_only(tmp_path):
    fv = FakeVenue()
    run(tmp_path, fv)
    before = state(tmp_path)
    advance(fv)
    fv.bad.add("HYPE")
    rep = run(tmp_path, fv, wall=WALL0 + 3600)
    assert rep["status"] == "PARTIAL_FAIL_CLOSED"
    assert rep["sleeves"]["CC_HL"]["status"] == "HELD_FAIL_CLOSED" and rep["sleeves"]["CC_BX"]["status"] == "TICKED"
    after = state(tmp_path)
    assert cb.canon(after["sleeves"]["CC_HL"]) == cb.canon(before["sleeves"]["CC_HL"])
    assert not [r for r in ticks(tmp_path) if r["sleeve"] == "CC_HL" and r["hour_ms"] == cb.hour_of(fv.t)]
    # the next clean run catches the held hour's funding up: nothing is lost
    fv.bad.clear()
    advance(fv)
    run(tmp_path, fv, wall=WALL0 + 7200)
    rec = next(r for r in ticks(tmp_path) if r["sleeve"] == "CC_HL" and r["hour_ms"] == cb.hour_of(fv.t))
    assert rec["funding"]["HYPE"]["settlements"] == 2


def test_nan_on_a_candidate_only_skips_it(tmp_path):
    fv = FakeVenue()
    fv.bad.add("ZROUSDT")
    rep = run(tmp_path, fv)
    assert rep["sleeves"]["CC_BX"]["status"] == "TICKED"
    assert not state(tmp_path)["sleeves"]["CC_BX"]["positions"]
    rec = next(r for r in ticks(tmp_path) if r["sleeve"] == "CC_BX")
    assert not rec["candidates"]["ZRO"]["pass"]


def test_stale_book_on_a_held_coin_holds(tmp_path):
    fv = FakeVenue()
    run(tmp_path, fv)
    advance(fv)
    fv.book_time["@107"] = fv.t - 120_000        # HL spot HYPE book two minutes behind the newest HL book
    rep = run(tmp_path, fv, wall=WALL0 + 3600)
    assert rep["sleeves"]["CC_HL"]["status"] == "HELD_FAIL_CLOSED" and "older" in rep["sleeves"]["CC_HL"]["why"]


def test_recent_funding_missing_on_a_held_coin_holds(tmp_path):
    fv = FakeVenue()
    run(tmp_path, fv)
    advance(fv)
    fv.drop_hours.add(cb.hour_of(fv.t))
    rep = run(tmp_path, fv, wall=WALL0 + 3600)
    assert rep["sleeves"]["CC_HL"]["status"] == "HELD_FAIL_CLOSED" and "funding" in rep["sleeves"]["CC_HL"]["why"]


def test_binance_down_holds_cc_bx_and_fx_out_of_band_holds(tmp_path):
    fv = FakeVenue()
    fv.binance_down = True
    rep = run(tmp_path, fv)
    assert rep["sleeves"]["CC_BX"]["status"] == "HELD_FAIL_CLOSED" and rep["sleeves"]["CC_HL"]["status"] == "TICKED"
    assert state(tmp_path)["sleeves"]["CC_BX"]["last_hour_ms"] is None
    fv.binance_down = False
    fv.fx = D("1.2")
    rep = run(tmp_path, fv, wall=WALL0 + 60)
    assert rep["sleeves"]["CC_BX"]["status"] == "HELD_FAIL_CLOSED" and "USDCUSDT" in rep["sleeves"]["CC_BX"]["why"]


def test_strict_numbers_refuse_nan_and_inf():
    for bad in ("NaN", "Infinity", "-inf", None, True, float("nan"), "x"):
        with pytest.raises(cb.DataError):
            cb.D(bad)
    with pytest.raises(cb.DataError):
        cb.parse_funding_page("ZRO", [{"coin": "ZRO", "fundingRate": "0.05", "time": DAY0}], D("0.04"))
    with pytest.raises(cb.DataError):
        cb.parse_hl_book({"coin": "X", "time": T0, "levels": [[{"px": "2", "sz": "1"}], [{"px": "1", "sz": "1"}]]})   # crossed


# ------------------------------------------------------------------------------------------------ ledger and crash repair
def test_day_line_hash_chain_and_tamper_check(tmp_path):
    fv = FakeVenue()
    run(tmp_path, fv)
    for k in range(1, 25):
        advance(fv)
        run(tmp_path, fv, wall=WALL0 + 3600 * k)
    led = folder(tmp_path) / "ledger.jsonl"
    raw = led.read_bytes()
    v = cb.verify_ledger(raw)
    assert v["ok"] and v["lines"] == 2
    day = json.loads(raw.split(b"\n")[1])
    assert day["day"] == "2026-11-26" and day["kind"] == "day" and day["prev"] == cb.sha256_hex(raw.split(b"\n")[0])
    assert day["sleeves"]["CC_HL"]["nav_usdc"] and day["sleeves"]["CC_HL"]["units"]["HYPE"]["spot_qty"]
    assert day["state_sha256"] and day["params_sha256"] == cb.params_sha256(SMALL)
    head = state(tmp_path)["ledger_head"]["hash"]
    assert cb.verify_ledger(raw, expect_head=head)["ok"]
    tampered = raw.replace(b'"day":"2026-11-26"', b'"day":"2026-11-25"')
    assert not cb.verify_ledger(tampered)["ok"]                       # a day before the genesis
    assert not cb.verify_ledger(raw.replace(b'"seq":1', b'"seq":1,"x":1'), expect_head=head)["ok"]
    lines = raw.split(b"\n")
    lines[0] = lines[0].replace(b"paper-shadow", b"paper-shadoW")
    assert not cb.verify_ledger(b"\n".join(lines))["ok"]


def test_crash_after_state_write_is_repaired(tmp_path):
    """The state (with this hour's records and day line pending) is on disk, the appends were cut short: the next run completes them."""
    fv = FakeVenue()
    run(tmp_path, fv)
    for k in range(1, 25):
        advance(fv)
        run(tmp_path, fv, wall=WALL0 + 3600 * k)
    assert state(tmp_path)["pending"]["ledger_line"]
    for name in ("ticks.jsonl", "ledger.jsonl"):
        p = folder(tmp_path) / name
        good = p.read_bytes()
        lines = [x for x in good.split(b"\n") if x]
        p.write_bytes(b"\n".join(lines[:-1]) + (b"\n" if len(lines) > 1 else b"") + lines[-1][:17])      # last append torn
    run(tmp_path, fv, wall=WALL0 + 3600 * 24)                                                            # same hour: no new tick
    v = cb.verify_ledger((folder(tmp_path) / "ledger.jsonl").read_bytes(), expect_head=state(tmp_path)["ledger_head"]["hash"])
    assert v["ok"] and v["lines"] == 2
    keys = [r["key"] for r in ticks(tmp_path)]
    assert len(keys) == len(set(keys)) == 50
    assert list(folder(tmp_path).glob("*.torn-*"))


def test_second_writer_is_refused(tmp_path):
    fv = FakeVenue()
    folder(tmp_path).mkdir(parents=True)
    (folder(tmp_path) / ".lock").write_text("1 0", encoding="utf-8")
    with pytest.raises(RuntimeError):
        cb.run_tick(tmp_path, hl_post=fv.hl_post, bn_get=fv.bn_get, mono=fv.mono,
                    wall=lambda: (folder(tmp_path) / ".lock").stat().st_mtime + 10, params=SMALL)
