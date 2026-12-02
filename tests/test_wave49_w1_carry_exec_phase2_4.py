"""Wave 49 W1 (S1-2): carry_exec phase 2-4. The multi-symbol portfolio envelope (per-venue 80 % margin, portfolio 1x gross in
production, per-coin 0.40 %/h funding stop), sticky reduce-only demotion and the post-fill book floor kept from PR #429, the OKX / Bybit
paper/shadow parity seams (exact Decimal rounding, deterministic client ids, lookup first, fail closed on NaN/Inf/stale books), and the
read-only transfer advisory (owner action only, Hard Line 2). No network, no keys, no live orders."""
from __future__ import annotations

import ast
import json
import re
from dataclasses import replace
from decimal import Decimal as Dm
from pathlib import Path

import pytest

from apex.carry_exec import engine as E
from apex.carry_exec import executor as X
from apex.carry_exec import gate
from apex.carry_exec import sim as S
from apex.carry_exec import venue_adapters as VA
from apex.carry_exec import ws_book_cache as W

ROOT = Path(__file__).resolve().parents[1]
NOW = 5_000_000
WALL = 1_795_654_800_000
FX = Dm("1.0012")
BIG = dict(clip_usdc=Dm("1000"), pair_cap_usdc=Dm("5000"), total_cap_usdc=Dm("10000"))
PROD = E.Config(env=gate.PRODUCTION, **BIG)
TEST = E.Config(**BIG)


def view(coin, mid="4.0", funding="0.0001", recv=NOW):
    c = S.CoinSim(mid=Dm(mid), level_qty=Dm("5000"))
    m = S.SimMarket({coin: c})
    bb, ba = m.levels(c.mid, c, c.bn_tick)
    hb, ha = m.levels(m.hl_mid(coin), c, None)
    v = E.CoinView(coin, f"{coin}USDT", coin, E.make_book(bb, ba, recv), E.make_book(hb, ha, recv, WALL),
                   E.Rules(c.bn_step, c.bn_step, c.bn_min_notional, c.bn_tick), E.Rules(c.hl_step, c.hl_step, Dm(10)))
    return replace(v, hl_funding_h=None if funding is None else Dm(funding))


def market(*views, usdt="5000", free=None, av="5000", ntl="0", used="0"):
    bal = {"USDT": Dm(usdt)}
    bal.update({k: Dm(v) for k, v in (free or {}).items()})
    return E.Market(now_ms=NOW, coins={v.coin: v for v in views}, fx=FX, bn_free=bal, hl_account_value=Dm(av), hl_total_ntl=Dm(ntl),
                    hl_margin_used=None if used is None else Dm(used))


def pair(coin, qty):
    return E.Pair(coin, spot=Dm(qty), perp=-Dm(qty))


def held_value(v, qty):
    return Dm(qty) * v.bn.mid / FX


# ------------------------------------------------------------------------------------------------ the build stays offline
def test_live_order_capable_is_false_and_no_armed_record_ships():
    assert gate.LIVE_ORDER_CAPABLE is False and VA.LIVE_ORDER_CAPABLE is False and VA.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert not gate.production_open()
    assert not (ROOT / "state" / "carry_exec" / "ARMED").exists()
    assert gate.production_readiness()["max_portfolio_leverage"] == "1"


def test_adapter_module_has_no_transport_url_key_or_fund_move():
    src = (ROOT / "apex" / "carry_exec" / "venue_adapters.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    mods = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    mods |= {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert not mods & {"requests", "urllib", "http", "socket", "websockets", "ccxt", "aiohttp", "httpx", "os", "subprocess"}
    assert not re.search(r"(https?|wss?)://", src)
    assert not re.search(r"API_KEY|SECRET|PRIVATE", src)
    names = {n.name.lower() for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
    assert not {n for n in names if ("withdraw" in n or "transfer" in n) and n not in ("transfer_advisory", "transferadvisory")}


# ------------------------------------------------------------------------------------------------ portfolio envelope (1x in production)
def test_portfolio_exposure_spans_every_coin_and_both_venues_and_fails_closed():
    eth, btc = view("ETH"), view("BTC", "2.0")
    pairs = {"ETH": pair("ETH", "100"), "BTC": pair("BTC", "50")}
    mk = market(eth, btc, usdt="1000", free={"ETH": "100", "BTC": "50"}, av="700", ntl="500")
    gross, equity = E.portfolio_exposure(pairs, mk)
    held = Dm("100") * eth.bn.bids[0][0] + Dm("50") * btc.bn.bids[0][0]
    assert gross == held / FX + Dm("500") and equity == (Dm("1000") + held) / FX + Dm("700")
    assert E.portfolio_leverage(pairs, mk) == gross / equity
    for bad in ({"fx": None}, {"hl_account_value": None}, {"hl_total_ntl": Dm("NaN")}, {"hl_account_value": Dm("Infinity")},
                {"bn_free": None}, {"coins": {"ETH": eth}}):
        assert E.portfolio_exposure(pairs, replace(mk, **bad)) is None, bad
    assert E.portfolio_blockers(pairs, replace(mk, hl_account_value=None), PROD) == ["portfolio leverage unread"]
    assert E.portfolio_blockers(pairs, replace(mk, hl_account_value=None), TEST) == []          # testnet: no cap unless configured


def test_portfolio_cap_is_1x_in_production_whatever_the_config():
    assert E.portfolio_lev_cap(PROD) == Dm("1")
    assert E.portfolio_lev_cap(replace(PROD, max_portfolio_leverage=Dm("3"))) == Dm("1")
    assert E.portfolio_lev_cap(replace(PROD, max_portfolio_leverage=Dm("0.6"))) == Dm("0.6")
    assert E.portfolio_lev_cap(TEST) is None and E.portfolio_lev_cap(replace(TEST, max_portfolio_leverage=Dm("2"))) == Dm("2")
    for bad in (Dm("NaN"), Dm("-1"), Dm("0"), Dm("Infinity")):
        assert E.portfolio_lev_cap(replace(TEST, max_portfolio_leverage=bad)) == 0, bad                 # malformed: nothing opens
    g = gate.Grant(gate.PRODUCTION, "h", Dm("5000"), Dm("1000"), "", False, "", "pilot")
    base = E.Config(env=gate.PRODUCTION)
    X.check_caps(base, g)
    X.check_caps(replace(base, max_portfolio_leverage=Dm("0.5")), g)
    for bad in (Dm("1.01"), Dm("0"), Dm("-0.5"), Dm("NaN")):
        with pytest.raises(gate.GateRefused, match="max_portfolio_leverage"):
            X.check_caps(replace(base, max_portfolio_leverage=bad), g)
    assert E.Config.from_json({"max_portfolio_leverage": "0.8"}).max_portfolio_leverage == Dm("0.8")
    assert E.Config.from_json({"max_portfolio_leverage": None}).max_portfolio_leverage is None
    with pytest.raises(E.DataError):
        E.Config.from_json({"max_portfolio_leverage": "NaN"})


def _over_one_x():
    """ETH 250 held and hedged; per venue well under 80 % (BN 68 %, HL 40 %), HL 2x, but the whole book is at ~1.02x its equity."""
    eth, btc = view("ETH"), view("BTC")
    pairs = {"ETH": pair("ETH", "250")}
    mk = market(eth, btc, usdt="461", free={"ETH": "250"}, av="500", ntl="1000", used="200")
    targets = {"ETH": held_value(eth, "250"), "BTC": Dm("60")}
    return pairs, mk, targets


def test_portfolio_cap_blocks_openings_across_symbols_in_production():
    pairs, mk, targets = _over_one_x()
    assert Dm("1") <= E.portfolio_leverage(pairs, mk) < Dm("1.03")
    assert all(u < Dm("0.8") for u in E.venue_utilization(pairs, mk).values())
    d = E.decide(pairs, mk, E.Flags(), PROD, targets, WALL)
    assert d.kind == E.IDLE and "portfolio leverage" in d.reason and "at or above the 1x cap" in d.reason
    t = E.decide(pairs, mk, E.Flags(), TEST, targets, WALL)                                   # the same book on testnet: BTC opens
    assert t.kind == E.SEND and t.coin == "BTC" and t.new_clip.kind == E.OPEN
    capped = E.decide(pairs, mk, E.Flags(), replace(TEST, max_portfolio_leverage=Dm("1")), targets, WALL)
    assert capped.kind == E.IDLE and "portfolio leverage" in capped.reason


def test_opening_clip_is_sized_inside_the_portfolio_envelope():
    """ETH 500 held at 10x venue margin: HL and Binance each have room, the whole book does not. The BTC clip fits the 1x envelope
    after paying the IOC limit, the fee and the HL band, and is smaller than the uncapped testnet clip."""
    eth, btc = view("ETH"), view("BTC")
    pairs = {"ETH": pair("ETH", "500")}
    mk = market(eth, btc, usdt="1500", free={"ETH": "500"}, av="1000", ntl="2000", used="200")
    targets = {"ETH": held_value(eth, "500"), "BTC": Dm("400")}                              # ETH's pro-rata trim stays inside its band
    d = E.decide(pairs, mk, E.Flags(), PROD, targets, WALL)
    assert d.kind == E.SEND and d.coin == "BTC" and d.new_clip.kind == E.OPEN
    q = d.new_clip.qty
    gross, equity = E.portfolio_exposure(pairs, mk)
    lim = E.bn_limit(btc.bn, E.BUY, PROD.hedge_slip_bp, btc.bn_rules.tick)
    gross2 = gross + q * btc.bn.bids[0][0] / FX + q * btc.hl.mid * (1 + PROD.hedge_slip_bp / E.BP)
    equity2 = equity - q * (lim * (1 + PROD.bn_fee_bp / E.BP) - btc.bn.bids[0][0]) / FX
    assert q * btc.bn.mid / FX >= PROD.min_clip_usdc and gross2 <= equity2
    t = E.decide(pairs, mk, E.Flags(), TEST, targets, WALL)
    assert t.kind == E.SEND and t.coin == "BTC" and t.new_clip.qty > q


def test_allocator_splits_the_envelope_pro_rata_across_four_symbols():
    vs = [view(c, m) for c, m in (("BTC", "4.0"), ("ETH", "2.0"), ("SOL", "1.5"), ("HYPE", "3.0"))]
    mk = market(*vs, usdt="1000", av="1000")
    targets = {"BTC": Dm("800"), "ETH": Dm("400"), "SOL": Dm("400"), "HYPE": Dm("400")}
    want = E.desired_qty(sorted(targets), {}, mk, E.Flags(), PROD, targets)
    _, equity = E.portfolio_exposure({}, mk)
    val = {v.coin: want[v.coin] * E.px_usdc(v, FX) for v in vs}
    assert 2 * sum(val.values()) <= equity                                                    # hedged gross <= 1x equity
    assert val["BTC"] / val["ETH"] == pytest.approx(Dm("2"), rel=Dm("0.01"))                   # pro rata to targets
    free = E.desired_qty(sorted(targets), {}, mk, E.Flags(), TEST, targets)
    assert all(free[c] * E.px_usdc(v, FX) > val[c] for c, v in zip(sorted(targets), sorted(vs, key=lambda x: x.coin)))


def test_per_symbol_funding_stop_and_flatten_go_through_a_breached_envelope():
    pairs, mk, targets = _over_one_x()
    sol = replace(view("SOL", "1.5"), hl_funding_h=Dm("-0.0045"))                            # SOL's short pays past 0.40 %/h
    pairs = dict(pairs, SOL=pair("SOL", "40"))
    mk = replace(mk, coins={**mk.coins, "SOL": sol}, bn_free={**mk.bn_free, "SOL": Dm("40")})
    targets = dict(targets, SOL=Dm("30"))
    assert E.portfolio_blockers(pairs, mk, PROD)                                              # openings are blocked ...
    d = E.decide(pairs, mk, E.Flags(), PROD, targets, WALL)
    assert d.kind == E.SEND and d.coin == "SOL" and d.new_clip.kind == E.CLOSE                 # ... the funding stop still closes SOL
    assert any(e["event"] == "FUNDING_STOP" and e["coin"] == "SOL" for e in d.events)
    assert E.desired_qty(["ETH", "SOL"], pairs, mk, E.Flags(), PROD, targets)["SOL"] == 0
    f = E.decide(pairs, mk, E.Flags(flatten=True), PROD, targets, WALL)
    assert f.kind == E.SEND and f.new_clip.kind == E.CLOSE
    r = E.decide({"ETH": pairs["ETH"]}, mk, E.Flags(reduce_only=True), PROD, {"ETH": targets["ETH"], "BTC": Dm("60")}, WALL)
    assert r.kind == E.IDLE and "reduce-only mode" in r.reason


# ------------------------------------------------------------------------------------------------ executor: sticky demotion, multi-symbol
def _owner_key():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    k = Ed25519PrivateKey.generate()
    return k, k.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()


def test_multi_symbol_production_executor_demotes_sticky_and_still_flattens(tmp_path, monkeypatch):
    import datetime as dt
    key, pub = _owner_key()
    monkeypatch.setattr(gate, "LIVE_ORDER_CAPABLE", True)
    monkeypatch.setattr(gate, "OWNER_ARMING_KEYS", (pub,))
    monkeypatch.setitem(gate._RUNTIME, "grant", None)
    clock = S.SimClock()
    m = S.SimMarket({"ZRO": S.CoinSim(mid=Dm("4.0")), "LDO": S.CoinSim(mid=Dm("1.5"))}, fx=FX)
    bn = S.SimBinance(m, clock, seed=1, balances={"USDT": Dm("5000")})
    hl = S.SimHyperliquid(m, clock, seed=2)
    hl.funding.update({"ZRO": Dm("0.0001"), "LDO": Dm("0.0001")})
    hl.margin_lev = Dm("1")
    at = dt.datetime.fromtimestamp(clock.wall / 1000.0, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")
    signed = gate.sign_armed({"by": "owner", "at": at, "host": "tokyo-1", "stage": "pilot", "cap_usdc": "5000", "pair_cap_usdc": "1000"},
                             key)
    armed = tmp_path / X.ARMED
    armed.write_text(json.dumps(signed), encoding="utf-8")
    k = gate.ENV_KEYS[gate.PRODUCTION]
    env = {k["bn_key"]: "k", k["bn_ed25519"]: "/x.pem", k["hl_address"]: "0xabc", k["hl_key"]: "x", "APEX_HOST_ID": "tokyo-1",
           gate.OPT_IN_ENV: gate.OPT_IN_VALUE}
    grant = gate.production_grant(env, tmp_path, clock.wall, True)
    assert grant.reduce_only is False
    cfg = E.Config(env=gate.PRODUCTION, clip_usdc=Dm("200"), pair_cap_usdc=Dm("1000"), total_cap_usdc=Dm("3000"))
    target = {"ZRO": Dm("400"), "LDO": Dm("300")}
    ex = X.PairExecutor(tmp_path, cfg, X.RunConfig(coins=("LDO", "ZRO"), lock_stale_ms=30_000), bn, hl, lambda w: dict(target),
                        clock.wall_ms, clock.mono_ms, clock.sleep, grant=grant, log=lambda s: None)
    for _ in range(3):
        rep = ex.run_pass()
        assert rep["invariants"] == [] and rep["flags"]["reduce_only"] is False
        clock.advance(20_000)
    assert all(ex.pairs[c].spot > 0 and ex.pairs[c].perp < 0 for c in ("ZRO", "LDO"))
    st = json.loads((tmp_path / X.STATUS).read_text(encoding="utf-8"))
    assert st["portfolio"]["lev_cap"] == "1" and Dm(st["portfolio"]["leverage"]) < 1
    armed.unlink()                                                                            # ARMED gone mid-run
    target.update(ZRO=Dm("800"), LDO=Dm("800"))
    rep = ex.run_pass()
    assert rep["flags"]["reduce_only"] is True and rep["orders"] == []
    assert any(ev.get("event") == "ARMED_DEMOTED" for ev in rep["events"])
    armed.write_text(json.dumps(signed), encoding="utf-8")                                    # restored: still reduce-only (sticky)
    clock.advance(20_000)
    assert ex.run_pass()["orders"] == [] and ex.grant.reduce_only is True
    target.update(ZRO=Dm("0"), LDO=Dm("0"))
    for _ in range(8):
        rep = ex.run_pass()
        assert rep["invariants"] == []
        clock.advance(20_000)
    for c in ("ZRO", "LDO"):
        p = ex.pairs[c]
        assert p.spot * m.coins[c].mid / FX <= Dm("20") and -p.perp * m.hl_mid(c) <= Dm("20"), c
        assert hl.pos.get(c, Dm(0)) == p.perp
    assert bn.duplicates() == {} and hl.duplicates() == {}


# ------------------------------------------------------------------------------------------------ OKX / Bybit parity seams
OKX_ROW = {"instId": "BTC-USDT-SWAP", "instType": "SWAP", "ctType": "linear", "state": "live", "ctVal": "0.01", "lotSz": "1",
           "minSz": "1", "tickSz": "0.1", "maxLmtSz": "100000"}
BYBIT_ROW = {"symbol": "BTCUSDT", "status": "Trading", "contractType": "LinearPerpetual", "priceFilter": {"tickSize": "0.10"},
             "lotSizeFilter": {"qtyStep": "0.001", "minOrderQty": "0.001", "maxOrderQty": "100", "minNotionalValue": "5"}}


class Clock:
    def __init__(self):
        self.mono, self.wall = 1_000, WALL

    def mono_ms(self):
        return self.mono

    def wall_ms(self):
        return self.wall


def okx_frame(bid="50000", ask="50000.2", seq=1, inst="BTC-USDT-SWAP", channel="books5"):
    return {"arg": {"channel": channel, "instId": inst},
            "data": [{"bids": [[bid, "300", "0", "4"]], "asks": [[ask, "250", "0", "3"]], "ts": "1795654800000", "seqId": seq}]}


def bybit_frame(bid="50000", ask="50000.2", u=1, kind="snapshot", sym="BTCUSDT"):
    return {"topic": f"orderbook.1.{sym}", "type": kind, "ts": 1795654800000, "data": {"s": sym, "b": [[bid, "3"]], "a": [[ask, "2.5"]],
                                                                                          "u": u, "seq": 9}}


def adapters():
    ck, books = Clock(), W.BookCache()
    okx, byb = VA.OKXVenueAdapter(books, ck.mono_ms, ck.wall_ms), VA.BybitVenueAdapter(books, ck.mono_ms, ck.wall_ms)
    okx.load_instruments([OKX_ROW, {**OKX_ROW, "instId": "OLD-USDT-SWAP", "state": "suspend"}])
    byb.load_instruments([BYBIT_ROW])
    books.set_up(VA.OKX, True)
    books.set_up(VA.BYBIT, True)
    assert okx.ingest(okx_frame(), ck.mono) and byb.ingest(bybit_frame(), ck.mono)
    return ck, books, okx, byb


def intent(ad, side=E.SELL, qty="0.05", ref="50000.1", slip="30", attempt=0, coin="BTC"):
    cfg = E.Config(tag="w49")
    sym = "BTC-USDT-SWAP" if ad.venue == VA.OKX else "BTCUSDT"
    return E.Intent(E.client_id(ad.venue, cfg, coin, 1, E.LEAD, attempt), ad.venue, coin, sym, side, Dm(qty), Dm(ref), None, Dm(slip),
                    side == E.BUY, E.LEAD, E.OPEN, 1, attempt, WALL)


def test_instrument_rules_are_exact_decimals_in_base_units_and_refuse_bad_fields():
    _, _, okx, byb = adapters()
    assert okx.rules("BTC", "BTC-USDT-SWAP") == E.Rules(Dm("0.01"), Dm("0.01"), Dm(0), Dm("0.1"), Dm("1000"))
    assert byb.rules("BTC", "BTCUSDT") == E.Rules(Dm("0.001"), Dm("0.001"), Dm("5"), Dm("0.10"), Dm("100"))
    with pytest.raises(E.DataError, match="unread or not trading"):
        okx.rules("OLD", "OLD-USDT-SWAP")                                                    # suspended: never loaded
    for bad in (0.1, "NaN", "Infinity", "-1", "0", "", None, True):
        with pytest.raises(E.DataError):
            VA.OKXVenueAdapter(W.BookCache(), Clock().mono_ms, Clock().wall_ms).load_instruments([{**OKX_ROW, "tickSz": bad}])
        with pytest.raises(E.DataError):
            VA.BybitVenueAdapter(W.BookCache(), Clock().mono_ms, Clock().wall_ms).load_instruments(
                [{**BYBIT_ROW, "lotSizeFilter": {**BYBIT_ROW["lotSizeFilter"], "qtyStep": bad}}])


def test_books_come_only_from_a_fresh_in_order_cache_in_base_units():
    ck, books, okx, byb = adapters()
    ob = okx.book("BTC", "BTC-USDT-SWAP")
    assert ob.bids[0] == (Dm("50000"), Dm("3.00")) and ob.asks[0] == (Dm("50000.2"), Dm("2.50"))   # contracts x ctVal 0.01
    assert byb.book("BTC", "BTCUSDT").bids[0] == (Dm("50000"), Dm("3"))
    assert not okx.ingest(okx_frame(seq=1), ck.mono)                                         # duplicate / out of order: dropped
    assert not byb.ingest(bybit_frame(u=2, kind="delta"), ck.mono)                           # a delta is never merged
    assert not byb.ingest(bybit_frame(u=3, sym="ETHUSDT") | {"topic": "orderbook.1.BTCUSDT"}, ck.mono)
    assert not okx.ingest(okx_frame(seq=2, inst="ETH-USDT-SWAP"), ck.mono)                    # no ctVal read: cannot size contracts
    raw = okx_frame(seq=3)
    raw["data"][0]["bids"] = [[50000.0, "3", "0", "1"]]                                        # a raw float price is refused
    assert not okx.ingest(raw, ck.mono)
    for frame in (okx_frame(bid="NaN", seq=4), okx_frame(bid="50000.3", seq=5)):              # NaN / crossed book
        assert not okx.ingest(frame, ck.mono)
    assert okx.rejected >= 5 and byb.rejected >= 2
    ck.mono += W.MAX_BOOK_AGE_MS + 1                                                           # stale on the local monotonic clock
    with pytest.raises(E.DataError, match="stale"):
        okx.book("BTC", "BTC-USDT-SWAP")
    assert okx.send(intent(okx)).via == "guard" and okx.shadow_orders() == {}
    books.set_up(VA.BYBIT, False)                                                              # feed down: every Bybit book is gone
    assert not byb.healthy()
    with pytest.raises(E.DataError, match="down"):
        byb.book("BTC", "BTCUSDT")


def test_post_fill_floor_refuses_pre_fill_books_until_a_new_one_lands():
    ck, _, okx, _ = adapters()
    ck.mono += 50
    okx.mark_fill("BTC-USDT-SWAP")
    with pytest.raises(E.DataError, match="stale"):
        okx.book("BTC", "BTC-USDT-SWAP")
    assert okx.ingest(okx_frame(seq=2), ck.mono)
    assert okx.book("BTC", "BTC-USDT-SWAP").recv_ms == ck.mono


def test_client_ids_are_deterministic_per_venue_and_send_looks_up_first():
    _, _, okx, byb = adapters()
    a, b = intent(okx), intent(byb)
    assert a.cloid == intent(okx).cloid and re.fullmatch(r"^[A-Za-z0-9]{1,32}$", a.cloid)
    assert re.fullmatch(r"^[A-Za-z0-9_-]{1,36}$", b.cloid) and len({a.cloid, b.cloid, intent(okx, attempt=1).cloid}) == 3
    out = okx.send(a)
    assert (out.state, out.via) == (E.UNSENT, "shadow")
    assert okx.shadow_orders() == {a.cloid: {"instId": "BTC-USDT-SWAP", "tdMode": "cross", "side": "sell", "ordType": "ioc", "sz": "5",
                                             "px": "49850.1", "clOrdId": a.cloid, "reduceOnly": False}}
    again = okx.send(a)                                                                       # same id: looked up, never rebuilt
    assert (again.state, again.via) == (E.UNSENT, "lookup") and "shadow record" in again.reason and len(okx.shadow_orders()) == 1
    out = byb.send(intent(byb, side=E.BUY, qty="0.005", ref="50000.1", slip="30"))
    assert (out.state, out.via) == (E.UNSENT, "shadow")
    pay = next(iter(byb.shadow_orders().values()))
    assert pay == {"category": "linear", "symbol": "BTCUSDT", "side": "Buy", "orderType": "Limit", "qty": "0.005", "price": "50150.1",
                   "timeInForce": "IOC", "orderLinkId": pay["orderLinkId"], "reduceOnly": True}
    assert Dm(pay["price"]) <= Dm("50000.1") * (1 + Dm("0.003"))                                # never past the band
    assert byb.lookup(intent(byb, attempt=7)).state == E.UNSENT                               # unknown id: this seam cannot have sent it


def test_orders_fail_closed_on_nan_inf_lots_band_side_and_venue():
    _, _, okx, byb = adapters()
    bad = [replace(intent(okx), qty=Dm("NaN")), replace(intent(okx), ref_px=Dm("Infinity")), replace(intent(okx), slip_bp=Dm("NaN")),
           replace(intent(okx), qty=Dm("0.015")),                                              # not whole 0.01 lots
           replace(intent(okx), qty=Dm("1000.01")),                                            # past maxLmtSz x ctVal
           replace(intent(okx), ref_px=Dm("51000")),                                           # > 100 bp off the fresh book
           replace(intent(okx), slip_bp=Dm("101")),
           replace(intent(okx), reduce_only=True),                                             # a perp sell must not be reduce-only
           replace(intent(okx, side=E.BUY), reduce_only=False),                                # I4: a perp buy only ever reduces
           replace(intent(okx), venue=E.HL),
           replace(intent(okx), cloid="0x" + "a" * 32),
           replace(intent(okx), symbol="OLD-USDT-SWAP"),
           replace(intent(byb), qty=Dm("0.00001"), cloid=intent(byb, attempt=3).cloid)]          # below minOrderQty
    for it in bad:
        ad = okx if it.venue == VA.OKX or it.venue == E.HL else byb
        out = ad.send(it)
        assert out.state == E.UNSENT and out.via == "guard", it
    assert okx.shadow_orders() == {} and byb.shadow_orders() == {}


# ------------------------------------------------------------------------------------------------ read-only transfer advisory
def test_transfer_advisory_levels_and_owner_only_amount():
    g = VA.transfer_advisory({"binance": (Dm("300"), Dm("1000")), "hyperliquid": (Dm("400"), Dm("1000"))})
    assert g.level == VA.GREEN and g.amount_usdc == 0 and g.from_venue is None
    a = VA.transfer_advisory({"binance": (Dm("200"), Dm("1000")), "hyperliquid": (Dm("500"), Dm("1000"))})
    assert a.level == VA.AMBER and (a.from_venue, a.to_venue) == ("binance", "hyperliquid")
    r = VA.transfer_advisory({"binance": (Dm("100"), Dm("1000")), "hyperliquid": (Dm("600"), Dm("1000"))})
    assert r.level == VA.RED
    uh, eh, ul, el = Dm("600"), Dm("1000"), Dm("100"), Dm("1000")
    assert (uh / (eh + r.amount_usdc) - ul / (el - r.amount_usdc)).copy_abs() < Dm("0.002")       # both venues at the pooled level
    assert r.amount_usdc == Dm("714") and r.amount_usdc <= el - ul                             # floored to 1 USDC, inside free equity
    capped = VA.transfer_advisory({"binance": (ul, el), "hyperliquid": (uh, eh)}, max_usdc=Dm("250"), step_usdc=Dm("50"))
    assert capped.amount_usdc == Dm("250")
    both = VA.transfer_advisory({"binance": (Dm("820"), Dm("1000")), "hyperliquid": (Dm("410"), Dm("500"))})
    assert both.level == VA.RED and both.amount_usdc == 0 and both.from_venue is None and "reduce" in both.reason
    assert VA.transfer_advisory({"okx": (Dm("10"), Dm("100")), "hyperliquid": (Dm("700"), Dm("1000"))}, amber_gap=Dm("0.5"),
                                red_gap=Dm("0.7")).level == VA.AMBER
    for adv in (g, a, r, capped, both):
        assert adv.requires_owner_execution is True and adv.automated_transfer_capable is False
    assert r == VA.transfer_advisory({"hyperliquid": (uh, eh), "binance": (ul, el)})          # deterministic, order-free


def test_transfer_advisory_refuses_blind_data_and_cannot_claim_automation():
    for bad in ((Dm("NaN"), Dm("1000")), (Dm("10"), Dm("Infinity")), (10.0, Dm("1000")), (Dm("-1"), Dm("1000")), (Dm("10"), Dm("0")),
                (None, Dm("1000")), (Dm("10"),), "junk"):
        adv = VA.transfer_advisory({"binance": bad, "hyperliquid": (Dm("500"), Dm("1000"))})
        assert adv.level == VA.UNREAD and adv.amount_usdc == 0 and adv.from_venue is None, bad
        assert adv.requires_owner_execution is True and adv.automated_transfer_capable is False
    assert VA.transfer_advisory({"binance": (Dm("1"), Dm("2"))}).level == VA.UNREAD
    for kw in ({"amber_gap": Dm("0.5"), "red_gap": Dm("0.4")}, {"amber_gap": Dm("NaN")}, {"step_usdc": Dm("0")}, {"max_usdc": Dm("-1")},
               {"red_gap": 0.4}):
        with pytest.raises(ValueError):
            VA.transfer_advisory({"binance": (Dm("1"), Dm("2")), "hyperliquid": (Dm("1"), Dm("2"))}, **kw)
    with pytest.raises(ValueError, match="owner-action only"):
        VA.TransferAdvisory(VA.RED, automated_transfer_capable=True)
    with pytest.raises(ValueError, match="owner-action only"):
        VA.TransferAdvisory(VA.RED, requires_owner_execution=False)


def test_review_fixes_transfer_bounds_unread_mid_band_and_eviction():
    # P1 #1: never exceed free equity, never breach source venue_cap, never drain idle source to $0
    over = VA.transfer_advisory({"hi": (Dm("1500"), Dm("1000")), "lo": (Dm("700"), Dm("1000"))})
    assert over.amount_usdc == Dm("125") and Dm("700") / (Dm("1000") - over.amount_usdc) <= gate.MAX_VENUE_MARGIN_FRAC
    both_over = VA.transfer_advisory({"hi": (Dm("1200"), Dm("1000")), "lo": (Dm("1100"), Dm("1000"))})
    assert both_over.level == VA.RED and both_over.amount_usdc == 0
    cap_safe = VA.transfer_advisory({"hi": (Dm("950"), Dm("1000")), "lo": (Dm("750"), Dm("1000"))})
    assert cap_safe.amount_usdc == Dm("62") and Dm("750") / (Dm("1000") - cap_safe.amount_usdc) <= gate.MAX_VENUE_MARGIN_FRAC
    idle = VA.transfer_advisory({"binance": (Dm("0"), Dm("1000")), "hyperliquid": (Dm("250"), Dm("1000"))})
    assert idle.level == VA.AMBER and idle.amount_usdc == Dm("250") and Dm("1000") - idle.amount_usdc > 0
    idle_hi = VA.transfer_advisory({"binance": (Dm("0"), Dm("1000")), "hyperliquid": (Dm("900"), Dm("1000"))})
    assert idle_hi.level == VA.RED and idle_hi.amount_usdc == Dm("900") and Dm("1000") - idle_hi.amount_usdc == Dm("100")

    # P1 #2: non-mapping and 2-char numeric strings return UNREAD
    assert VA.transfer_advisory(None).level == VA.UNREAD  # type: ignore[arg-type]
    assert VA.transfer_advisory({"binance": "59", "hyperliquid": (Dm("500"), Dm("1000"))}).level == VA.UNREAD  # type: ignore[dict-item]

    # P1 #3: rounded IOC limit px cannot exceed 100 bp from fresh mid even when ref_px and slip_bp individually pass
    _, _, okx, byb = adapters()
    stacked_sell = intent(okx, side=E.SELL, ref="49501", slip="100")  # -100 bp ref + 100 bp slip => ~-200 bp limit
    assert okx.send(stacked_sell).via == "guard" and okx.shadow_orders() == {}
    stacked_buy = intent(byb, side=E.BUY, qty="0.005", ref="50499", slip="100")
    assert byb.send(stacked_buy).via == "guard" and byb.shadow_orders() == {}

    # P1 #4: suspended / closed symbols on refresh are evicted from _rules
    okx.load_instruments([{**OKX_ROW, "state": "suspend"}])
    with pytest.raises(E.DataError, match="unread or not trading"):
        okx.rules("BTC", "BTC-USDT-SWAP")
    byb.load_instruments([{**BYBIT_ROW, "status": "Closed"}])
    with pytest.raises(E.DataError, match="unread or not trading"):
        byb.rules("BTC", "BTCUSDT")
