"""Wave 52-1: the concrete signed transports (apex/live/hl_universal_transport.py, apex/live/cex_signed_transports.py).

Offline only: every test runs against fake HTTP callables, and an autouse guard makes any real socket connection fail the test.
Signatures are checked against independent HMAC computations and published / pinned known answers, never against the module itself.
"""
from __future__ import annotations

import ast
import base64
import calendar
import hashlib
import hmac
import json
import pickle
import random
import socket
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import pytest

from apex.live import cex_signed_transports as C
from apex.live import hl_universal_transport as H
from apex.live.cex_signed_transports import (BinanceSignedTransport, BybitV5SignedTransport, CexCredentials, CexInstrument,
                                             CexRoutingTransport, OkxV5SignedTransport)
from apex.live.hl_universal_transport import (ClockSkewError, DisarmedHttpBlocked, HLMarket, HLUniversalTransport, MalformedVenueResponse,
                                              PreSendRefusal, VenueUnknownError)

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_796_011_000_000
D = Decimal
ADDR = "0x" + "12" * 20
KEY = "apex-dry-run-key-0001"
SECRET = "apex-dry-run-secret-not-a-credential"
PASSPHRASE = "apex-dry-run-passphrase"
ROUTER_STATUSES = {"filled", "partially_filled", "partial", "resting", "open", "new", "rejected", "canceled", "cancelled", "expired",
                   "dry_run"}
UNKNOWN_BY_DESIGN = {"accepted", "unknown"}       # the router reads these as UNKNOWN and settles them with its own lookup


@pytest.fixture(autouse=True)
def _no_internet(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a test tried to open a real network connection")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def hl_cloid(n) -> str:
    return "0x" + hashlib.sha256(f"hl{n}".encode()).hexdigest()[:32]


def cex_cloid(n) -> str:
    return "ax" + hashlib.sha256(f"cex{n}".encode()).hexdigest()[:30]


# ================================================================================================ Hyperliquid precision
@pytest.mark.parametrize("qty,szd,up,want", [("1.23456", 3, False, "1.234"), ("1.23456", 3, True, "1.235"), ("0.00009", 4, False, "0.0000"),
                                             ("5", 0, False, "5"), ("2.999999", 2, False, "2.99")])
def test_round_hl_size_rounds_down_unless_asked(qty, szd, up, want):
    assert H.round_hl_size(qty, szd, round_up=up) == D(want)


@pytest.mark.parametrize("px,szd,perp,side,aggr,want", [
    ("97000.5", 5, True, "buy", False, "97000"),        # 5 significant figures: BTC above 10k is whole dollars
    ("97000.5", 5, True, "sell", False, "97001"),
    ("123456.7", 5, True, "buy", False, "123456"),      # an integer price is always allowed, whatever its figures
    ("123456", 5, True, "sell", False, "123456"),
    ("1234.56", 2, True, "buy", False, "1234.5"),
    ("1234.56", 2, True, "sell", False, "1234.6"),
    ("1234.56", 2, True, "buy", True, "1234.6"),        # aggressive: through the book
    ("0.0012345", 0, True, "buy", False, "0.001234"),   # perps: 6 - szDecimals decimals
    ("0.0012345", 0, True, "sell", False, "0.001235"),
    ("0.0012345", 0, False, "buy", False, "0.0012345"),  # spot: 8 - szDecimals decimals
    ("251.237", 3, True, "buy", False, "251.23"),
    ("3.141592", 4, True, "buy", False, "3.14"),        # 6 - 4 = 2 decimals is tighter than 5 figures
])
def test_round_hl_price_five_sig_figs_and_max_decimals(px, szd, perp, side, aggr, want):
    out = H.round_hl_price(px, szd, is_perp=perp, side=side, aggressive=aggr)
    assert out == D(want) and H.hl_price_ok(out, szd, is_perp=perp)


def test_round_hl_price_property_passive_and_valid():
    rnd = random.Random(52)
    for _ in range(3000):
        szd, perp = rnd.randint(0, 5), rnd.random() < 0.7
        px = D(rnd.randint(1, 10 ** 9)).scaleb(-rnd.randint(0, 9))
        try:
            lo = H.round_hl_price(px, szd, is_perp=perp, side="buy")
            hi = H.round_hl_price(px, szd, is_perp=perp, side="sell")
        except ValueError:
            assert px < D(1).scaleb(-(6 if perp else 8) + szd)       # only a price below the finest step rounds to nothing
            continue
        assert H.hl_price_ok(lo, szd, is_perp=perp) and H.hl_price_ok(hi, szd, is_perp=perp)
        assert lo <= px <= hi                                          # a buy never pays more, a sell never takes less
        if H.hl_price_ok(px, szd, is_perp=perp):
            assert lo == px == hi


@pytest.mark.parametrize("bad", [1.5, True, "NaN", "Infinity", "-1", "0", "1e400", "1" * 70, None, [1]])
def test_hl_rounding_refuses_floats_bools_and_non_finite(bad):
    with pytest.raises(ValueError):
        H.round_hl_price(bad, 2)
    with pytest.raises(ValueError):
        H.round_hl_size(bad, 2)


def test_hl_rounding_refuses_bad_sz_decimals():
    for szd in (-1, 7, True, 2.0, "2"):
        with pytest.raises(ValueError):
            H.round_hl_price("100.5", szd)


def test_hip3_asset_ids_follow_the_documented_formula():
    assert H.hip3_asset_id(1, 0) == 110_000                 # the docs' testnet example test:ABC
    assert H.hip3_asset_id(2, 7) == 120_007
    for bad in ((0, 0), (1, 10_000), (True, 0), (1, -1)):
        with pytest.raises(ValueError):
            H.hip3_asset_id(*bad)


def test_markets_from_meta_native_and_builder():
    native = H.hl_markets_from_meta({"universe": [{"name": "BTC", "szDecimals": 5}, {"name": "ETH", "szDecimals": 4}]})
    assert native["ETH"] == HLMarket("ETH", 1, 4)
    xyz = H.hl_markets_from_meta({"universe": [{"name": "xyz:GOLD", "szDecimals": 2}, {"name": "TSLA", "szDecimals": 3}]},
                                 dex="xyz", dex_index=1)
    assert xyz["xyz:GOLD"].asset == 110_000 and xyz["xyz:TSLA"] == HLMarket("xyz:TSLA", 110_001, 3)
    with pytest.raises(MalformedVenueResponse):
        H.hl_markets_from_meta({"universe": [{"name": "abc:FOO", "szDecimals": 2}]}, dex="xyz", dex_index=1)
    with pytest.raises(ValueError):
        H.hl_markets_from_meta({"universe": [{"name": "BTC", "szDecimals": 5}]}, dex="xyz", dex_index=0)


def test_hl_market_rows_are_validated():
    for bad in (("BTC", 10_000, 5), ("xyz:TSLA", 100_005, 3), ("xyz:TSLA", 3, 3), ("BTC", 0, 7), ("bad sym", 0, 2), ("BTC", True, 5)):
        with pytest.raises(ValueError):
            HLMarket(*bad)
    with pytest.raises(ValueError):
        HLUniversalTransport([HLMarket("BTC", 0, 5), HLMarket("ETH", 0, 4)], user_address=ADDR)


# ================================================================================================ Hyperliquid transport
MARKETS = [HLMarket("BTC", 0, 5), HLMarket("ETH", 1, 4), HLMarket("xyz:TSLA", H.hip3_asset_id(1, 3), 3),
           HLMarket("abc:FOO", H.hip3_asset_id(2, 0), 2)]


class FakeHL:
    """POST /info and /exchange. info: {type: answer or callable(body)}; exchange: list of answers (or callables) in order."""

    def __init__(self, info=None, exchange=None):
        self.info, self.exchange, self.calls = dict(info or {}), list(exchange or []), []

    def __call__(self, url, headers, body):
        u = urlsplit(url)
        b = json.loads(body, parse_float=Decimal)
        self.calls.append(SimpleNamespace(path=u.path, host=u.hostname, body=b, raw=body, headers=dict(headers)))
        if u.path == "/info":
            ans = self.info[b["type"]]
        elif u.path == "/exchange":
            ans = self.exchange.pop(0)
        else:
            raise AssertionError(u.path)
        ans = ans(b) if callable(ans) else ans
        return ans if isinstance(ans, tuple) else (200, json.dumps(ans))

    def posts(self, path):
        return [c for c in self.calls if c.path == path]


class Signer:
    def __init__(self):
        self.seen = []

    def __call__(self, action, nonce, vault_address):          # W62 B6: the transport passes the vaultAddress it posts
        assert vault_address is None
        self.seen.append((json.loads(json.dumps(action)), nonce))
        return {"r": "0x" + "ab" * 32, "s": "0x" + "cd" * 32, "v": 27}


def ok_status(st):
    return {"status": "ok", "response": {"type": "order", "data": {"statuses": [st]}}}


def hl(fake=None, *, armed=True, network=True, signer=None, **kw):
    return HLUniversalTransport(MARKETS, user_address=ADDR, sign_action=signer or Signer(), http_post=fake, allow_network=network,
                                armed=armed, clock_ms=kw.pop("clock_ms", lambda: NOW), **kw)


def hl_order(**kw):
    o = {"kind": "order", "venue": "hyperliquid", "symbol": "xyz:TSLA", "market_type": "perp", "side": "buy", "qty": D("2.5678"),
         "price": D("251.237"), "cloid": hl_cloid(1), "reduce_only": False, "tif": "Ioc", "action": "OPEN", "strategy_id": "s1"}
    o.update(kw)
    return o


def test_hl_hip3_order_payload_is_canonical_and_signed_as_posted():
    fake = FakeHL(exchange=[ok_status({"filled": {"totalSz": "2.567", "avgPx": "251.2", "oid": 7}})])
    signer = Signer()
    t = hl(fake, signer=signer)
    ans = t.submit(hl_order())
    assert ans["status"] == "filled" and ans["filled_qty"] == "2.567" and ans["sent"] is True
    (post,) = fake.posts("/exchange")
    assert post.host == "api.hyperliquid.xyz" and post.headers == {"Content-Type": "application/json"}
    want = {"type": "order", "orders": [{"a": 110_003, "b": True, "p": "251.23", "s": "2.567", "r": False, "t": {"limit": {"tif": "Ioc"}},
                                         "c": hl_cloid(1)}], "grouping": "na"}
    assert post.body["action"] == want
    assert list(post.body) == ["action", "nonce", "signature", "vaultAddress"] and post.body["vaultAddress"] is None
    assert list(post.body["action"]["orders"][0]) == ["a", "b", "p", "s", "r", "t", "c"]     # the venue hashes this key order
    assert signer.seen == [(want, NOW)] and post.body["nonce"] == NOW
    assert "builder" not in post.raw                                                        # APEX never pays a builder fee
    assert '"p":"251.23"' in post.raw and "E" not in json.dumps(post.body["action"])         # plain strings, no exponent


def test_hl_stop_trigger_is_reduce_only_sl_market_with_ten_percent_worst_price():
    fake = FakeHL(exchange=[ok_status({"resting": {"oid": 9}})])
    t = hl(fake)
    stop = {"kind": "stop_loss", "venue": "hyperliquid", "symbol": "xyz:TSLA", "market_type": "perp", "side": "sell", "qty": D("2.567"),
            "trigger": D("240.123"), "cloid": hl_cloid(2), "parent": hl_cloid(1), "reduce_only": True, "tpsl": "sl", "is_market": True}
    assert t.submit(stop)["status"] == "resting"
    o = fake.posts("/exchange")[0].body["action"]["orders"][0]
    assert o == {"a": 110_003, "b": False, "p": "216.11", "s": "2.567", "r": True,
                 "t": {"trigger": {"isMarket": True, "triggerPx": "240.13", "tpsl": "sl"}}, "c": hl_cloid(2)}
    with pytest.raises(PreSendRefusal):
        t.order_wire({**stop, "reduce_only": False})


def test_hl_cancel_lookup_and_answers():
    states = iter([{"status": "unknownOid"},
                   {"status": "order", "order": {"order": {"origSz": "2.567", "sz": "0.0"}, "status": "filled"}},
                   {"status": "order", "order": {"order": {"origSz": "2", "sz": "1.6"}, "status": "canceled"}},
                   {"status": "order", "order": {"order": {"origSz": "2", "sz": "2"}, "status": "open"}},
                   {"status": "order", "order": {"order": {"origSz": "2", "sz": "2"}, "status": "iocCancelRejected"}},
                   {"status": "order", "order": {"order": {"origSz": "2", "sz": "2"}, "status": "reduceOnlyCanceled"}}])
    fake = FakeHL(info={"orderStatus": lambda b: next(states)}, exchange=[{"status": "ok", "response": {"type": "cancel", "data": {
        "statuses": ["success"]}}}])
    t = hl(fake, armed=False)                          # lookups and cancels never need arming
    assert t.lookup_order_by_cloid("hyperliquid", "xyz:TSLA", hl_cloid(3)) is None
    assert fake.calls[0].body == {"type": "orderStatus", "user": ADDR, "oid": hl_cloid(3)}
    got = [t.lookup_order_by_cloid("hyperliquid", "xyz:TSLA", hl_cloid(3)) for _ in range(5)]
    assert [(g["status"], g["filled_qty"]) for g in got] == [("filled", "2.567"), ("canceled", "0.4"), ("open", None), ("rejected", "0"),
                                                             ("canceled", "0")]
    assert t.cancel_by_cloid("hyperliquid", "xyz:TSLA", hl_cloid(3)) == {"status": "canceled"}
    assert fake.posts("/exchange")[0].body["action"] == {"type": "cancelByCloid", "cancels": [{"asset": 110_003, "cloid": hl_cloid(3)}]}


def _hl_account(mode, native_av, native_used, xyz_used, usdc):
    return FakeHL(info={
        "userAbstraction": mode,
        "clearinghouseState": lambda b: {"marginSummary": {"accountValue": native_av if "dex" not in b else "50",
                                                           "totalMarginUsed": native_used if "dex" not in b else xyz_used}},
        "spotClearinghouseState": {"balances": [{"coin": "USDC", "total": usdc, "hold": "0"}, {"coin": "HYPE", "total": "3"}]}})


def test_hl_margin_snapshot_unified_and_plain():
    s = hl(_hl_account("unifiedAccount", "4000", "1200.5", "300", "20000")).fetch_margin_snapshot()
    assert (s.venue, s.equity_usd, s.used_margin_usd, s.recv_ms) == ("hyperliquid", D("20000"), D("1500.5"), NOW)
    s = hl(_hl_account("default", "4000", "1200", "0", "0")).fetch_margin_snapshot()
    assert (s.equity_usd, s.used_margin_usd) == (D("4000"), D("1200"))
    with pytest.raises(MalformedVenueResponse):                    # unified: spot USDC must cover the perp value
        hl(_hl_account("unifiedAccount", "4000", "0", "0", "100")).fetch_margin_snapshot()
    with pytest.raises(MalformedVenueResponse):
        hl(_hl_account("portfolioMargin", "4000", "0", "0", "9000")).fetch_margin_snapshot()
    with pytest.raises(MalformedVenueResponse):
        hl(_hl_account("default", "NaN", "0", "0", "0")).fetch_margin_snapshot()


def test_hl_unwired_and_disarmed_block_without_any_call():
    plain = HLUniversalTransport(MARKETS, user_address=ADDR)        # the default: no network, no signer, disarmed
    ans = plain.submit(hl_order())
    assert ans["status"] == "rejected" and ans["sent"] is False and "NETWORK_DISABLED" in ans["reason"]
    for call in (lambda: plain.lookup_order_by_cloid("hyperliquid", "BTC", hl_cloid(1)),
                 lambda: plain.cancel_by_cloid("hyperliquid", "BTC", hl_cloid(1)), plain.fetch_margin_snapshot):
        with pytest.raises(DisarmedHttpBlocked):
            call()
    fake = FakeHL()
    with pytest.raises(DisarmedHttpBlocked):                         # a client injected but the network not allowed
        hl(fake, network=False).lookup_order_by_cloid("hyperliquid", "BTC", hl_cloid(1))
    assert fake.calls == []
    with pytest.raises(DisarmedHttpBlocked):
        HLUniversalTransport(MARKETS, user_address=ADDR, allow_network=True).lookup_order_by_cloid("hyperliquid", "BTC", hl_cloid(1))
    disarmed = hl(fake, armed=False)
    ans = disarmed.submit(hl_order())
    assert ans["status"] == "rejected" and ans["sent"] is False and "DISARMED" in ans["reason"] and fake.calls == []


def test_hl_reductions_go_while_disarmed_and_off_the_dex_allowlist():
    fake = FakeHL(exchange=[ok_status({"filled": {"totalSz": "1.5", "oid": 1}}), ok_status({"resting": {"oid": 2}})])
    t = hl(fake, armed=False)
    assert t.submit(hl_order(symbol="abc:FOO", side="sell", qty=D("1.5"), price=D("3"), reduce_only=True, action="FLATTEN"))["status"] == "filled"
    assert t.submit({"kind": "stop_loss", "venue": "hyperliquid", "symbol": "abc:FOO", "side": "sell", "qty": D("1.5"),
                     "trigger": D("2.5"), "cloid": hl_cloid(5), "reduce_only": True})["status"] == "resting"
    assert len(fake.posts("/exchange")) == 2                         # a $4.50 close goes: the $10 minimum is for openings
    armed = hl(FakeHL(), armed=True)
    assert "HIP3_DEX_NOT_ALLOWED" in armed.submit(hl_order(symbol="abc:FOO", price=D("30"), qty=D("1")))["reason"]
    assert "BELOW_MIN_NOTIONAL" in armed.submit(hl_order(symbol="BTC", qty=D("0.0001"), price=D("97000")))["reason"]


def test_hl_env_arming_takes_only_the_exact_value_one():
    for v, armed in (("1", True), ("true", False), ("0", False), (" 1", False), ("", False)):
        t = HLUniversalTransport(MARKETS, user_address=ADDR, env={"APEX_HL_UNIVERSAL_LIVE_ARMED": v})
        assert t.owner_armed is armed
    assert HLUniversalTransport(MARKETS, user_address=ADDR, env={}).owner_armed is False
    t = hl(FakeHL(), armed=True)
    t.disarm()
    assert t.owner_armed is False


def test_hl_send_failures_are_unknown_and_refusals_are_rejected():
    def boom(url, headers, body):
        raise TimeoutError("read timed out")
    with pytest.raises(VenueUnknownError):
        hl(boom).submit(hl_order())
    with pytest.raises(VenueUnknownError):
        hl(FakeHL(exchange=[(503, "busy")])).submit(hl_order())
    with pytest.raises(VenueUnknownError):
        hl(FakeHL(exchange=[(200, "{not json")])).submit(hl_order())
    with pytest.raises(VenueUnknownError):
        hl(FakeHL(exchange=[(200, '{"status": "ok", "response": {"data": {"statuses": [{"filled": {"totalSz": NaN}}]}}}')])).submit(hl_order())
    r = hl(FakeHL(exchange=[(429, "rate limited")])).submit(hl_order())
    assert (r["status"], r["sent"]) == ("rejected", True)
    r = hl(FakeHL(exchange=[{"status": "err", "response": "User or API Wallet does not exist."}])).submit(hl_order())
    assert (r["status"], r["sent"]) == ("rejected", True)
    r = hl(FakeHL(exchange=[ok_status({"error": "Order has invalid size."})])).submit(hl_order())
    assert (r["status"], r["sent"]) == ("rejected", True)
    r = hl(FakeHL(exchange=[ok_status({"filled": {"totalSz": "1", "oid": 1}})])).submit(hl_order())
    assert (r["status"], r["filled_qty"]) == ("partially_filled", "1")
    with pytest.raises(MalformedVenueResponse):
        hl(FakeHL(info={"orderStatus": {"status": "order", "order": {"order": {"origSz": "1", "sz": "Infinity"}, "status": "open"}}})
           ).lookup_order_by_cloid("hyperliquid", "BTC", hl_cloid(1))


def test_hl_signer_missing_or_failing_sends_nothing():
    fake = FakeHL()
    t = HLUniversalTransport(MARKETS, user_address=ADDR, http_post=fake, allow_network=True, armed=True)
    assert "NO_SIGNER" in t.submit(hl_order())["reason"]

    def bad(action, nonce, vault_address):
        raise RuntimeError("hsm offline " + SECRET)
    r = hl(fake, signer=bad).submit(hl_order())
    assert r["sent"] is False and SECRET not in json.dumps(r)
    r = hl(fake, signer=lambda a, n, v: {"r": "nothex", "s": "0x1", "v": 27}).submit(hl_order())
    assert "malformed signature" in r["reason"] and fake.calls == []


def test_hl_nonce_strictly_increases_on_a_still_clock():
    t = hl(FakeHL())
    assert [t.next_nonce() for _ in range(4)] == [NOW, NOW + 1, NOW + 2, NOW + 3]


def test_hl_bad_inputs_are_refused_before_the_wire():
    fake = FakeHL()
    t = hl(fake)
    for bad in (dict(cloid="0x" + "a" * 31), dict(cloid=cex_cloid(1)), dict(qty=2.5), dict(price="NaN"), dict(symbol="SOL"),
                dict(side="long"), dict(market_type="spot"), dict(tif="Gtc"), dict(venue="binance"), dict(qty=D("0.0001"))):
        r = t.submit(hl_order(**bad))
        assert r["status"] == "rejected" and r["sent"] is False, bad
    assert fake.calls == []


def test_hl_base_url_is_pinned_to_venue_hosts():
    for url in ("http://api.hyperliquid.xyz", "https://evil.example", "https://api.hyperliquid.xyz/exchange", "https://u@api.hyperliquid.xyz"):
        with pytest.raises(ValueError):
            HLUniversalTransport(MARKETS, user_address=ADDR, base_url=url)
    assert HLUniversalTransport(MARKETS, user_address=ADDR, base_url=H.HL_TESTNET_URL).base_url == H.HL_TESTNET_URL


def test_reference_http_client_is_https_only_and_never_a_default():
    client = H.urllib_http_client(timeout_ms=2_000)
    with pytest.raises(DisarmedHttpBlocked):
        client("GET", "http://api.hyperliquid.xyz/info", {}, None)
    with pytest.raises(ValueError):
        H.urllib_http_client(timeout_ms=0)
    for t in (HLUniversalTransport(MARKETS, user_address=ADDR), BinanceSignedTransport(BIN), OkxV5SignedTransport(OKX)):
        assert t.wired is False and t.allow_network is False and t._client is None    # nothing is wired unless the owner wires it


def test_hl_repr_masks_the_account():
    r = repr(hl(FakeHL()))
    assert ADDR not in r and "0x1212...1212" in r


# ================================================================================================ CEX signing known answers
def test_binance_published_doc_vector():
    doc_secret = "NhqPtmdSJYdKjVHjA7PZj4Mge3R5YNiP1e3UZjInClVN65XAbvqqM6A7H5fATj0j"     # Binance API docs' own example, not a credential
    q = "symbol=LTCBTC&side=BUY&type=LIMIT&timeInForce=GTC&quantity=1&price=0.1&recvWindow=5000&timestamp=1499827319559"
    want = "c8db56825ae71d6d79447849e617115f4a920fa2acdcab2b053c4b2838bd6b71"
    assert C.binance_sign(doc_secret, q) == want
    assert hmac.new(doc_secret.encode(), q.encode(), hashlib.sha256).hexdigest() == want
    params = [("symbol", "LTCBTC"), ("side", "BUY"), ("type", "LIMIT"), ("timeInForce", "GTC"), ("quantity", "1"), ("price", "0.1")]
    assert C.binance_signed_query(params, doc_secret, 1499827319559) == f"{q}&signature={want}"


def test_bybit_and_okx_known_answers_independently():
    pre = f"{NOW}apex-dry-run-key5000category=linear&symbol=BTCUSDT"
    pinned = "f718cdd9a67af981988795d686211638e1029babab8ccfbd574d049bb417157b"        # multi_venue_golive_connector._PINNED
    assert hmac.new(SECRET.encode(), pre.encode(), hashlib.sha256).hexdigest() == pinned
    assert C.bybit_v5_sign(SECRET, NOW, "apex-dry-run-key", 5000, "category=linear&symbol=BTCUSDT") == pinned
    ts = C.okx_iso_timestamp(calendar.timegm((2026, 11, 30, 0, 0, 0)) * 1000)
    want = datetime.fromtimestamp(NOW // 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + ".007Z"
    assert ts == "2026-11-30T00:00:00.000Z" and C.okx_iso_timestamp(NOW + 7) == want == "2026-11-30T03:56:40.007Z"
    pinned = "/bqc8ExfzNTvbgDJVb/OWK9gvz1ErcblEMXLrvnGFJU="
    raw = hmac.new(SECRET.encode(), (ts + "GET/api/v5/account/balance?ccy=USDT").encode(), hashlib.sha256).digest()
    assert base64.b64encode(raw).decode() == pinned == C.okx_v5_sign(SECRET, ts, "get", "/api/v5/account/balance?ccy=USDT")


# ================================================================================================ CEX rounding and ids
def test_cex_tick_and_step_round_down_exactly():
    assert C.cex_round_qty("0.0123456", D("0.001")) == D("0.012")
    assert C.cex_round_qty("12345", D("10")) == D("12340")
    assert C.cex_round_qty("0.0009", D("0.001")) == 0
    assert C.cex_round_price("97000.07", D("0.1"), "buy") == D("97000.0")
    assert C.cex_round_price("97000.01", D("0.1"), "sell") == D("97000.1")
    assert C.cex_round_price("97000.07", D("0.1"), "buy", aggressive=True) == D("97000.1")
    assert C.cex_round_price("0.000123456", D("0.0000001"), "buy") == D("0.0001234")
    rnd = random.Random(7)
    for _ in range(2000):
        step = D(rnd.choice(["0.001", "0.01", "0.5", "1", "0.00001", "25"]))
        q = D(rnd.randint(1, 10 ** 8)).scaleb(-rnd.randint(0, 6))
        r = C.cex_round_qty(q, step)
        assert r <= q < r + step and (r / step) == (r / step).to_integral_value()
    for bad in (1.5, True, "NaN", "-1", "Infinity"):
        with pytest.raises(ValueError):
            C.cex_round_qty(bad, D("0.001"))


def test_okx_contract_conversion_and_min_sz():
    c = C.okx_contracts(D("0.0567"), D("0.01"), D("0.1"), D("1"))
    assert c == D("5.6") and C.okx_base_from_contracts(c, D("0.01")) == D("0.056")
    assert C.okx_contracts(D("12.3456"), D("0.1"), D("1"), D("1")) == D("123")
    with pytest.raises(PreSendRefusal):
        C.okx_contracts(D("0.005"), D("0.01"), D("0.1"), D("1"))              # 0.5 contract is below minSz 1
    assert C.okx_contracts(D("0.005"), D("0.01"), D("0.1"), D("1"), check_min=False) == D("0.5")   # a reduction is not held by minSz
    with pytest.raises(PreSendRefusal):
        C.okx_contracts(D("0.0009"), D("0.01"), D("0.1"), D("1"), check_min=False)   # nothing left to send


def test_cloid_length_bounds_per_venue():
    good = cex_cloid(1)
    assert len(good) == 32
    for cls in (BinanceSignedTransport, BybitV5SignedTransport, OkxV5SignedTransport):
        t = cls([])
        assert t.cloid_ok(good) == good
        for bad in (good + "a", good[:-1], good.upper(), "ax" + "g" * 30, "0x" + "a" * 32, "ax-" + "a" * 29, 7, None):
            with pytest.raises(PreSendRefusal):
                t.cloid_ok(bad)
    assert C.CLOID_RULES["binance"][1] == C.CLOID_RULES["bybit"][1] == 36 and C.CLOID_RULES["okx"][1] == 32
    assert HLUniversalTransport._cloid(hl_cloid(1)) == hl_cloid(1) and len(hl_cloid(1)) == 34


# ================================================================================================ CEX fakes
class FakeCex:
    """(method, path) -> answer, list of answers (popped in order) or callable(call). Answers are objects (200) or (status, obj|str)."""

    def __init__(self, routes):
        self.routes, self.calls = {k: (list(v) if isinstance(v, list) else v) for k, v in routes.items()}, []

    def __call__(self, method, url, headers, body):
        u = urlsplit(url)
        call = SimpleNamespace(method=method, url=url, host=u.hostname, path=u.path, query=u.query,
                               params=dict(parse_qsl(u.query, keep_blank_values=True)), headers=dict(headers), body=body)
        self.calls.append(call)
        r = self.routes.get((method, u.path))
        if r is None:
            raise AssertionError(f"unexpected {method} {u.path}")
        ans = r.pop(0) if isinstance(r, list) else r
        ans = ans(call) if callable(ans) else ans
        status, obj = ans if isinstance(ans, tuple) else (200, ans)
        return status, obj if isinstance(obj, str) else json.dumps(obj)

    def to(self, path, method=None):
        return [c for c in self.calls if c.path == path and (method is None or c.method == method)]


BIN = [CexInstrument("binance", "BTCUSDT", "perp", D("0.1"), D("0.001"), D("0.001"), D("100")),
       CexInstrument("binance", "BTCUSDT", "spot", D("0.01"), D("0.00001"), D("0.00001"), D("5"))]
BYB = [CexInstrument("bybit", "BTCUSDT", "perp", D("0.1"), D("0.001"), D("0.001"), D("5")),
       CexInstrument("bybit", "BTCUSDT", "spot", D("0.01"), D("0.000001"), D("0.000048"), D("1"))]
OKX = [CexInstrument("okx", "BTC-USDT-SWAP", "perp", D("0.1"), D("0.01"), D("0.01"), ct_val=D("0.01")),
       CexInstrument("okx", "BTC-USDT", "spot", D("0.1"), D("0.00000001"), D("0.00001"))]


def creds(venue):
    return CexCredentials(venue, KEY, SECRET, PASSPHRASE if venue == "okx" else None)


def cex(cls, inst, fake, *, armed=True, **kw):
    kw.setdefault("clock_ms", lambda: NOW)
    return cls(inst, creds=creds(cls.VENUE), http_request=fake, allow_network=True, armed=armed, sleep_ms=lambda ms: None, **kw)


def cex_order(venue, symbol, **kw):
    o = {"kind": "order", "venue": venue, "symbol": symbol, "market_type": "perp", "side": "buy", "qty": D("0.0123456"),
         "price": D("97000.07"), "cloid": cex_cloid(1), "reduce_only": False, "tif": "Ioc", "action": "OPEN", "strategy_id": "s1"}
    o.update(kw)
    return o


def binance_query_ok(call):
    q, sig = call.query.rsplit("&signature=", 1)
    assert hmac.new(SECRET.encode(), q.encode(), hashlib.sha256).hexdigest() == sig
    assert call.headers["X-MBX-APIKEY"] == KEY and call.params["recvWindow"] == "5000" and call.params["timestamp"] == str(NOW)
    return True


BIN_TIME = {("GET", "/fapi/v1/time"): {"serverTime": NOW + 40}, ("GET", "/api/v3/time"): {"serverTime": NOW - 40}}
NOT_FOUND_BIN = (400, {"code": -2013, "msg": "Order does not exist."})
NOT_FOUND_OKX = {"code": "51603", "msg": "Order does not exist", "data": []}


# ================================================================================================ Binance
def test_binance_perp_lookup_first_then_ioc_submit_signed():
    fake = FakeCex({**BIN_TIME, ("GET", "/fapi/v1/order"): [NOT_FOUND_BIN, {"status": "FILLED", "executedQty": "0.012"}],
                    ("GET", "/fapi/v1/algoOrder"): NOT_FOUND_BIN, ("GET", "/api/v3/order"): NOT_FOUND_BIN,
                    ("POST", "/fapi/v1/order"): {"status": "FILLED", "executedQty": "0.012", "clientOrderId": cex_cloid(1)}})
    t = cex(BinanceSignedTransport, BIN, fake)
    assert t.lookup_order_by_cloid("binance", "BTCUSDT", cex_cloid(1)) is None    # lookup first: the venue does not know the cloid
    assert [c.path for c in fake.calls if "time" not in c.path] == ["/fapi/v1/order", "/fapi/v1/algoOrder", "/api/v3/order"]
    assert all(binance_query_ok(c) for c in fake.calls if "time" not in c.path)    # an unsent cloid: perp, perp stops, spot
    ans = t.submit(cex_order("binance", "BTCUSDT"))
    assert (ans["status"], ans["filled_qty"], ans["sent"]) == ("filled", "0.012", True)
    (post,) = fake.to("/fapi/v1/order", "POST")
    assert post.host == "fapi.binance.com" and post.body is None and binance_query_ok(post)
    assert [k for k in post.params] == ["symbol", "side", "type", "timeInForce", "quantity", "price", "newClientOrderId",
                                        "newOrderRespType", "recvWindow", "timestamp", "signature"]
    assert post.params | {"timestamp": "", "signature": ""} == {
        "symbol": "BTCUSDT", "side": "BUY", "type": "LIMIT", "timeInForce": "IOC", "quantity": "0.012", "price": "97000",
        "newClientOrderId": cex_cloid(1), "newOrderRespType": "RESULT", "recvWindow": "5000", "timestamp": "", "signature": ""}
    assert len(fake.to("/fapi/v1/time")) == 1 and len(fake.to("/api/v3/time")) == 1   # one clock read per host serves every call
    assert t.lookup_order_by_cloid("binance", "BTCUSDT", cex_cloid(1))["status"] == "filled"
    assert len(fake.to("/api/v3/order")) == 1                                    # once sent, the cloid's own market is asked only


def test_binance_maker_reduce_and_spot_shapes():
    fake = FakeCex({**BIN_TIME, ("POST", "/fapi/v1/order"): [{"status": "NEW", "executedQty": "0"}, {"status": "FILLED", "executedQty": "0.01"}],
                    ("POST", "/api/v3/order"): [{"status": "EXPIRED", "executedQty": "0.00012"}, {"status": "NEW", "executedQty": "0"}]})
    t = cex(BinanceSignedTransport, BIN, fake, armed=False)
    a = cex(BinanceSignedTransport, BIN, fake).submit(cex_order("binance", "BTCUSDT", tif="Alo", price=D("96000")))
    assert a["status"] == "open"                                                  # a resting post-only order is a final answer
    assert t.submit(cex_order("binance", "BTCUSDT", side="sell", qty=D("0.01"), price=D("96000"), reduce_only=True,
                              action="FLATTEN", cloid=cex_cloid(2)))["status"] == "filled"     # disarmed: reductions still go
    p1, p2 = fake.to("/fapi/v1/order", "POST")
    assert p1.params["timeInForce"] == "GTX" and "reduceOnly" not in p1.params
    assert p2.params["reduceOnly"] == "true" and p2.params["side"] == "SELL"
    s = cex(BinanceSignedTransport, BIN, fake).submit(cex_order("binance", "BTCUSDT", market_type="spot", qty=D("0.000123456"),
                                                                price=D("97000.077"), cloid=cex_cloid(3)))
    assert (s["status"], s["filled_qty"]) == ("expired", "0.00012")
    sp = fake.to("/api/v3/order", "POST")[0]
    assert sp.host == "api.binance.com" and sp.params["type"] == "LIMIT" and sp.params["timeInForce"] == "IOC"
    assert sp.params["quantity"] == "0.00012" and sp.params["price"] == "97000.07" and "reduceOnly" not in sp.params
    m = cex(BinanceSignedTransport, BIN, fake).submit(cex_order("binance", "BTCUSDT", market_type="spot", qty=D("0.001"),
                                                                price=D("90000"), tif="Alo", cloid=cex_cloid(4)))
    assert m["status"] == "open" and fake.to("/api/v3/order", "POST")[1].params["type"] == "LIMIT_MAKER"
    bad = cex(BinanceSignedTransport, BIN, fake).submit(cex_order("binance", "BTCUSDT", market_type="spot", side="sell", cloid=cex_cloid(5)))
    assert bad["sent"] is False and "SPOT_OPENS_BUY" in bad["reason"]


def test_binance_usdm_stop_uses_the_algo_service_and_cancels_by_client_algo_id():
    fake = FakeCex({**BIN_TIME, ("POST", "/fapi/v1/algoOrder"): {"algoId": 1, "clientAlgoId": cex_cloid(9)},
                    ("GET", "/fapi/v1/algoOrder"): [{"algoStatus": "NEW", "clientAlgoId": cex_cloid(9)},
                                                    {"algoStatus": "CANCELED", "clientAlgoId": cex_cloid(9)}],
                    ("DELETE", "/fapi/v1/algoOrder"): {"algoId": 1, "code": "200"}})
    t = cex(BinanceSignedTransport, BIN, fake, armed=False)
    stop = {"kind": "stop_loss", "venue": "binance", "symbol": "BTCUSDT", "market_type": "perp", "side": "sell", "qty": D("0.012"),
            "trigger": D("95000.04"), "cloid": cex_cloid(9), "reduce_only": True, "tpsl": "sl", "is_market": True}
    assert t.submit(stop)["status"] == "open"
    post = fake.to("/fapi/v1/algoOrder", "POST")[0]
    assert binance_query_ok(post) and {k: post.params[k] for k in ("algoType", "type", "side", "quantity", "triggerPrice", "reduceOnly",
                                                                     "workingType", "clientAlgoId")} == {
        "algoType": "CONDITIONAL", "type": "STOP_MARKET", "side": "SELL", "quantity": "0.012", "triggerPrice": "95000.1",
        "reduceOnly": "true", "workingType": "MARK_PRICE", "clientAlgoId": cex_cloid(9)}
    assert fake.to("/fapi/v1/order") == []                                         # never the plain endpoint (-4120 since 2025-12)
    assert t.cancel_by_cloid("binance", "BTCUSDT", cex_cloid(9)) == {"status": "canceled"}
    assert fake.to("/fapi/v1/algoOrder", "DELETE")[0].params["clientAlgoId"] == cex_cloid(9)
    assert t.lookup_order_by_cloid("binance", "BTCUSDT", cex_cloid(9))["status"] == "canceled"


def test_binance_margin_snapshot_and_errors():
    fake = FakeCex({**BIN_TIME, ("GET", "/fapi/v2/account"): [{"totalMarginBalance": "25000.50", "totalInitialMargin": "4000.25"},
                                                               {"totalMarginBalance": "NaN", "totalInitialMargin": "1"}]})
    t = cex(BinanceSignedTransport, BIN, fake)
    s = t.fetch_margin_snapshot()
    assert (s.venue, s.equity_usd, s.used_margin_usd, s.recv_ms) == ("binance", D("25000.50"), D("4000.25"), NOW)
    with pytest.raises(MalformedVenueResponse):
        t.fetch_margin_snapshot()
    fake = FakeCex({**BIN_TIME, ("POST", "/fapi/v1/order"): [(503, "Service Unavailable"), (408, {"code": -1007, "msg": "Timeout"}),
                                                              (400, {"code": -2010, "msg": "Account has insufficient balance"}),
                                                              (400, {"code": -1021, "msg": "Timestamp outside of recvWindow"})]})
    t = cex(BinanceSignedTransport, BIN, fake)
    with pytest.raises(VenueUnknownError):
        t.submit(cex_order("binance", "BTCUSDT"))
    with pytest.raises(VenueUnknownError):
        t.submit(cex_order("binance", "BTCUSDT", cloid=cex_cloid(2)))
    r = t.submit(cex_order("binance", "BTCUSDT", cloid=cex_cloid(3)))
    assert (r["status"], r["sent"], r["reason"]) == ("rejected", True, "VENUE_REFUSED:-2010")
    r = t.submit(cex_order("binance", "BTCUSDT", cloid=cex_cloid(4)))
    assert (r["status"], r["sent"]) == ("rejected", True) and "fapi" in t._clock_key("perp")
    assert t._clock.get(t._clock_key("perp")) is None                              # a timestamp refusal drops the clock read


def test_clock_skew_refuses_before_signing():
    fake = FakeCex({("GET", "/fapi/v1/time"): {"serverTime": NOW + 5_000}})
    t = cex(BinanceSignedTransport, BIN, fake)
    r = t.submit(cex_order("binance", "BTCUSDT"))
    assert (r["status"], r["sent"]) == ("rejected", False) and "CLOCK_UNVERIFIED" in r["reason"]
    with pytest.raises(ClockSkewError):
        t.lookup_order_by_cloid("binance", "BTCUSDT", cex_cloid(1))
    assert {c.path for c in fake.calls} == {"/fapi/v1/time"}                       # nothing signed ever left
    fake.routes[("GET", "/fapi/v1/time")] = {"serverTime": NOW + 300}            # the PC's clock is put right (w32tm)
    fake.routes[("GET", "/fapi/v1/order")] = NOT_FOUND_BIN
    fake.routes[("GET", "/fapi/v1/algoOrder")] = NOT_FOUND_BIN
    fake.routes[("GET", "/api/v3/time")] = {"serverTime": NOW}
    fake.routes[("GET", "/api/v3/order")] = NOT_FOUND_BIN
    assert t.lookup_order_by_cloid("binance", "BTCUSDT", cex_cloid(1)) is None   # a bad read is read again, not held for minutes
    slow = iter([NOW, NOW + 9_000])
    t = cex(BinanceSignedTransport, BIN, FakeCex({("GET", "/fapi/v1/time"): {"serverTime": NOW + 4_500}}), clock_ms=lambda: next(slow))
    with pytest.raises(ClockSkewError):                                            # a read slower than recvWindow proves nothing
        t.sync_server_time("perp")


# ================================================================================================ Bybit
def bybit_ok(result):
    return {"retCode": 0, "retMsg": "OK", "result": result, "time": NOW}


def bybit_sig_ok(call):
    h = call.headers
    payload = call.query if call.method == "GET" else call.body
    want = hmac.new(SECRET.encode(), f"{h['X-BAPI-TIMESTAMP']}{KEY}{h['X-BAPI-RECV-WINDOW']}{payload}".encode(), hashlib.sha256).hexdigest()
    assert h["X-BAPI-SIGN"] == want and h["X-BAPI-API-KEY"] == KEY and h["X-BAPI-RECV-WINDOW"] == "5000"
    assert h["X-BAPI-TIMESTAMP"] == str(NOW)
    return True


BYBIT_TIME = {("GET", "/v5/market/time"): bybit_ok({"timeSecond": str(NOW // 1000), "timeNano": str(NOW * 1_000_000 + 5)})}


def test_bybit_ioc_ack_is_settled_by_lookup_and_signed():
    fake = FakeCex({**BYBIT_TIME, ("POST", "/v5/order/create"): bybit_ok({"orderId": "1", "orderLinkId": cex_cloid(1)}),
                    ("GET", "/v5/order/realtime"): [bybit_ok({"list": []}),
                                                    bybit_ok({"list": [{"orderLinkId": cex_cloid(1), "orderStatus": "Filled",
                                                                        "cumExecQty": "0.012"}]})],
                    ("GET", "/v5/order/history"): bybit_ok({"list": []})})
    t = cex(BybitV5SignedTransport, BYB[:1], fake)
    assert t.lookup_order_by_cloid("bybit", "BTCUSDT", cex_cloid(1)) is None      # realtime then history: unknown everywhere
    ans = t.submit(cex_order("bybit", "BTCUSDT"))
    assert (ans["status"], ans["filled_qty"]) == ("filled", "0.012")
    post = fake.to("/v5/order/create")[0]
    assert bybit_sig_ok(post) and json.loads(post.body) == {
        "category": "linear", "symbol": "BTCUSDT", "side": "Buy", "orderType": "Limit", "qty": "0.012", "price": "97000",
        "timeInForce": "IOC", "reduceOnly": False, "positionIdx": 0, "orderLinkId": cex_cloid(1)}
    assert all(bybit_sig_ok(c) for c in fake.calls if c.path != "/v5/market/time")
    q = fake.to("/v5/order/realtime")[1].params
    assert q == {"category": "linear", "symbol": "BTCUSDT", "orderLinkId": cex_cloid(1)}


def test_bybit_stops_spot_and_margin():
    fake = FakeCex({**BYBIT_TIME, ("POST", "/v5/order/create"): bybit_ok({"orderId": "2"}),
                    ("GET", "/v5/order/realtime"): lambda c: bybit_ok({"list": [{"orderLinkId": c.params["orderLinkId"],
                                                                                 "orderStatus": "Untriggered", "cumExecQty": "0"}]}),
                    ("POST", "/v5/order/cancel"): bybit_ok({"orderLinkId": cex_cloid(8)}),
                    ("GET", "/v5/account/wallet-balance"): bybit_ok({"list": [{"totalMarginBalance": "15000.1",
                                                                               "totalInitialMargin": "3000"}]})})
    t = cex(BybitV5SignedTransport, BYB, fake, armed=False)
    stop = {"kind": "stop_loss", "venue": "bybit", "symbol": "BTCUSDT", "market_type": "perp", "side": "sell", "qty": D("0.012"),
            "trigger": D("95000.04"), "cloid": cex_cloid(7), "reduce_only": True}
    assert t.submit(stop)["status"] == "open"
    assert json.loads(fake.to("/v5/order/create")[0].body) == {
        "category": "linear", "symbol": "BTCUSDT", "side": "Sell", "orderType": "Market", "qty": "0.012", "triggerPrice": "95000.1",
        "triggerDirection": 2, "triggerBy": "MarkPrice", "reduceOnly": True, "positionIdx": 0, "orderLinkId": cex_cloid(7)}
    assert t.submit({**stop, "market_type": "spot", "qty": D("0.0123456"), "cloid": cex_cloid(8)})["status"] == "open"
    spot = json.loads(fake.to("/v5/order/create")[1].body)
    assert spot["orderFilter"] == "StopOrder" and spot["marketUnit"] == "baseCoin" and spot["isLeverage"] == 0
    assert "reduceOnly" not in spot and spot["qty"] == "0.012345"
    assert fake.to("/v5/order/realtime")[-1].params["orderFilter"] == "StopOrder"
    assert t.cancel_by_cloid("bybit", "BTCUSDT", cex_cloid(8)) == {"status": "canceled"}
    assert json.loads(fake.to("/v5/order/cancel")[0].body)["orderFilter"] == "StopOrder"
    s = t.fetch_margin_snapshot()
    assert (s.equity_usd, s.used_margin_usd) == (D("15000.1"), D("3000"))
    assert fake.to("/v5/account/wallet-balance")[0].params == {"accountType": "UNIFIED"}


def test_bybit_codes_unknown_and_refused():
    fake = FakeCex({**BYBIT_TIME, ("POST", "/v5/order/create"): [{"retCode": 10016, "retMsg": "server error"},
                                                                  {"retCode": 110007, "retMsg": "ab not enough for new order"},
                                                                  {"retCode": 10002, "retMsg": "invalid request, check timestamp"}]})
    t = cex(BybitV5SignedTransport, BYB, fake)
    with pytest.raises(VenueUnknownError):
        t.submit(cex_order("bybit", "BTCUSDT"))
    assert t.submit(cex_order("bybit", "BTCUSDT", cloid=cex_cloid(2)))["reason"] == "VENUE_REFUSED:110007"
    assert t.submit(cex_order("bybit", "BTCUSDT", cloid=cex_cloid(3)))["sent"] is True and t._clock == {}


# ================================================================================================ OKX
def okx_ok(data):
    return {"code": "0", "msg": "", "data": data}


def okx_sig_ok(call):
    h = call.headers
    path = call.path + (f"?{call.query}" if call.query else "")
    raw = hmac.new(SECRET.encode(), f"{h['OK-ACCESS-TIMESTAMP']}{call.method}{path}{call.body or ''}".encode(), hashlib.sha256).digest()
    assert h["OK-ACCESS-SIGN"] == base64.b64encode(raw).decode() and h["OK-ACCESS-KEY"] == KEY
    assert h["OK-ACCESS-PASSPHRASE"] == PASSPHRASE and h["OK-ACCESS-TIMESTAMP"] == C.okx_iso_timestamp(NOW)
    return True


OKX_TIME = {("GET", "/api/v5/public/time"): okx_ok([{"ts": str(NOW + 10)}])}


def test_okx_swap_sizes_in_contracts_and_reports_base():
    fake = FakeCex({**OKX_TIME, ("POST", "/api/v5/trade/order"): okx_ok([{"ordId": "1", "clOrdId": cex_cloid(1), "sCode": "0"}]),
                    ("GET", "/api/v5/trade/order"): [NOT_FOUND_OKX,
                                                     okx_ok([{"clOrdId": cex_cloid(1), "state": "filled", "accFillSz": "1.23"}])],
                    ("GET", "/api/v5/trade/order-algo"): NOT_FOUND_OKX})
    t = cex(OkxV5SignedTransport, OKX[:1], fake)
    assert t.lookup_order_by_cloid("okx", "BTC-USDT-SWAP", cex_cloid(1)) is None
    ans = t.submit(cex_order("okx", "BTC-USDT-SWAP"))
    assert (ans["status"], ans["filled_qty"]) == ("filled", "0.0123")                # 1.23 contracts x ctVal 0.01
    post = fake.to("/api/v5/trade/order", "POST")[0]
    assert okx_sig_ok(post) and json.loads(post.body) == {
        "instId": "BTC-USDT-SWAP", "tdMode": "cross", "side": "buy", "ordType": "ioc", "sz": "1.23", "px": "97000", "clOrdId": cex_cloid(1)}
    assert all(okx_sig_ok(c) for c in fake.calls if c.path != "/api/v5/public/time")
    small = t.submit(cex_order("okx", "BTC-USDT-SWAP", qty=D("0.00005"), cloid=cex_cloid(2)))
    assert small["sent"] is False and "BELOW_MIN_SZ" in small["reason"]


def test_okx_algo_stop_cancel_spot_and_margin():
    algo = {"algoId": "77", "algoClOrdId": cex_cloid(5), "state": "live"}
    fake = FakeCex({**OKX_TIME, ("POST", "/api/v5/trade/order-algo"): okx_ok([{"algoId": "77", "sCode": "0"}]),
                    ("GET", "/api/v5/trade/order-algo"): okx_ok([algo]),
                    ("POST", "/api/v5/trade/cancel-algos"): okx_ok([{"algoId": "77", "sCode": "0"}]),
                    ("POST", "/api/v5/trade/order"): okx_ok([{"ordId": "2", "sCode": "0"}]),
                    ("GET", "/api/v5/trade/order"): okx_ok([{"clOrdId": cex_cloid(6), "state": "live", "accFillSz": "0"}]),
                    ("GET", "/api/v5/account/balance"): [okx_ok([{"adjEq": "50000.5", "imr": "7000", "totalEq": "51000"}]),
                                                         okx_ok([{"adjEq": "", "imr": "", "totalEq": "51000"}])]})
    t = cex(OkxV5SignedTransport, OKX, fake, armed=False, simulated=True)
    stop = {"kind": "stop_loss", "venue": "okx", "symbol": "BTC-USDT-SWAP", "market_type": "perp", "side": "sell", "qty": D("0.0123"),
            "trigger": D("95000.04"), "cloid": cex_cloid(5), "reduce_only": True}
    assert t.submit(stop)["status"] == "open"
    post = fake.to("/api/v5/trade/order-algo", "POST")[0]
    assert okx_sig_ok(post) and post.headers["x-simulated-trading"] == "1" and json.loads(post.body) == {
        "instId": "BTC-USDT-SWAP", "tdMode": "cross", "side": "sell", "ordType": "conditional", "sz": "1.23", "slTriggerPx": "95000.1",
        "slOrdPx": "-1", "slTriggerPxType": "mark", "reduceOnly": True, "algoClOrdId": cex_cloid(5)}
    assert t.cancel_by_cloid("okx", "BTC-USDT-SWAP", cex_cloid(5)) == {"status": "canceled"}
    assert json.loads(fake.to("/api/v5/trade/cancel-algos")[0].body) == [{"instId": "BTC-USDT-SWAP", "algoId": "77"}]
    maker = cex(OkxV5SignedTransport, OKX, fake).submit(cex_order("okx", "BTC-USDT", market_type="spot", tif="Alo", price=D("90000"),
                                                                  qty=D("0.123456789"), cloid=cex_cloid(6)))
    assert maker["status"] == "open"
    body = json.loads(fake.to("/api/v5/trade/order", "POST")[0].body)
    assert (body["tdMode"], body["ordType"], body["sz"]) == ("cash", "post_only", "0.12345678") and "reduceOnly" not in body
    s = t.fetch_margin_snapshot()
    assert (s.equity_usd, s.used_margin_usd) == (D("50000.5"), D("7000"))
    with pytest.raises(MalformedVenueResponse):                                    # single-currency mode: no adjEq/imr, fail closed
        t.fetch_margin_snapshot()


def test_okx_item_refusals_and_unknowns():
    fake = FakeCex({**OKX_TIME, ("POST", "/api/v5/trade/order"): [
        {"code": "1", "msg": "", "data": [{"sCode": "51008", "sMsg": "Order failed. Insufficient USDT balance"}]},
        {"code": "50004", "msg": "Endpoint request timeout", "data": []}, (200, '{"code": "0", "data": [{"x": Infinity}]}')]})
    t = cex(OkxV5SignedTransport, OKX, fake)
    assert t.submit(cex_order("okx", "BTC-USDT-SWAP"))["reason"] == "VENUE_REFUSED:51008"
    with pytest.raises(VenueUnknownError):
        t.submit(cex_order("okx", "BTC-USDT-SWAP", cloid=cex_cloid(2)))
    with pytest.raises(VenueUnknownError):
        t.submit(cex_order("okx", "BTC-USDT-SWAP", cloid=cex_cloid(3)))


# ================================================================================================ CEX locks, settle, secrets
@pytest.mark.parametrize("cls,inst,sym", [(BinanceSignedTransport, BIN, "BTCUSDT"), (BybitV5SignedTransport, BYB, "BTCUSDT"),
                                          (OkxV5SignedTransport, OKX, "BTC-USDT-SWAP")])
def test_cex_unwired_and_disarmed_send_nothing(cls, inst, sym):
    venue = cls.VENUE
    plain = cls(inst)
    r = plain.submit(cex_order(venue, sym))
    assert (r["status"], r["sent"]) == ("rejected", False) and "NETWORK_DISABLED" in r["reason"]
    for call in (lambda: plain.lookup_order_by_cloid(venue, sym, cex_cloid(1)), lambda: plain.cancel_by_cloid(venue, sym, cex_cloid(1)),
                 plain.fetch_margin_snapshot):
        with pytest.raises(DisarmedHttpBlocked):
            call()
    fake = FakeCex({})
    off = cls(inst, creds=creds(venue), http_request=fake, allow_network=False, armed=True)
    assert off.submit(cex_order(venue, sym))["sent"] is False and fake.calls == []
    disarmed = cex(cls, inst, fake, armed=False)
    r = disarmed.submit(cex_order(venue, sym))
    assert "DISARMED" in r["reason"] and fake.calls == []                          # not even a clock read for a refused opening
    env_armed = cls(inst, creds=creds(venue), http_request=fake, allow_network=True, env={"APEX_CEX_MULTI_VENUE_LIVE_ARMED": "yes"})
    assert env_armed.owner_armed is False
    assert cls(inst, env={"APEX_CEX_MULTI_VENUE_LIVE_ARMED": "1"}).owner_armed is True
    nocreds = cls(inst, http_request=fake, allow_network=True, armed=True)
    assert "NO_CREDENTIALS" in nocreds.submit(cex_order(venue, sym))["reason"] and fake.calls == []


def test_cex_settle_gives_accepted_when_an_ioc_stays_new():
    fake = FakeCex({**BIN_TIME, ("POST", "/fapi/v1/order"): {"status": "NEW", "executedQty": "0"},
                    ("GET", "/fapi/v1/order"): {"status": "NEW", "executedQty": "0"}})
    waits = []
    t = cex(BinanceSignedTransport, BIN, fake, settle_lookups=3, settle_wait_ms=20)
    t._sleep = waits.append
    ans = t.submit(cex_order("binance", "BTCUSDT"))
    assert ans == {"status": "accepted", "filled_qty": None, "sent": True} and len(fake.to("/fapi/v1/order", "GET")) == 3
    assert waits == [20, 20]


def test_cex_bad_inputs_refused_before_the_wire():
    fake = FakeCex({})
    t = cex(BinanceSignedTransport, BIN, fake)
    for bad in (dict(qty=0.5), dict(qty="NaN"), dict(price="Infinity"), dict(price=True), dict(symbol="ETHUSDT"), dict(side="long"),
                dict(cloid="ax" + "0" * 31), dict(venue="okx"), dict(qty=D("0.0004")), dict(qty=D("0.001"), price=D("1000")),
                dict(tif="Gtc"), dict(kind="twap"), dict(reduce_only="yes")):
        r = t.submit({**cex_order("binance", "BTCUSDT"), **bad})
        assert (r["status"], r["sent"]) == ("rejected", False), bad
    assert fake.calls == []


def test_credentials_env_only_redacted_and_never_pickled(monkeypatch):
    env = {"OKX_API_KEY": KEY, "OKX_API_SECRET": SECRET, "OKX_API_PASSPHRASE": PASSPHRASE}

    def no_files(*a, **k):
        raise AssertionError("credentials must never be read from a file")
    monkeypatch.setattr("builtins.open", no_files)
    c = C.read_creds_from_env("okx", env)
    monkeypatch.undo()
    for text in (repr(c), str(c), repr(OkxV5SignedTransport(OKX, creds=c))):
        assert KEY not in text and SECRET not in text and PASSPHRASE not in text and "***" in text
    with pytest.raises(TypeError):
        pickle.dumps(c)
    with pytest.raises(AttributeError):
        c._api_key = "other-key-123"
    with pytest.raises(C.MissingCredentials) as e:
        C.read_creds_from_env("bybit", {"BYBIT_API_KEY": KEY})
    assert "BYBIT_API_SECRET" in str(e.value) and KEY not in str(e.value)
    with pytest.raises(ValueError) as e:
        C.read_creds_from_env("binance", {"BINANCE_API_KEY": KEY, "BINANCE_API_SECRET": "has space " + SECRET})
    assert SECRET not in str(e.value)
    with pytest.raises(ValueError):
        CexCredentials("bybit", KEY, SECRET, PASSPHRASE)
    with pytest.raises(ValueError):
        BinanceSignedTransport(BIN, creds=creds("bybit"))


def test_no_secret_reaches_an_error_or_an_answer():
    echo = {"code": -2015, "msg": f"Invalid API-key {KEY}, IP, or permissions; signature={SECRET} X-MBX-APIKEY: {KEY}"}
    fake = FakeCex({**BIN_TIME, ("GET", "/fapi/v1/order"): (401, echo), ("POST", "/fapi/v1/order"): (401, echo),
                    ("GET", "/api/v3/order"): (401, echo)})
    t = cex(BinanceSignedTransport, BIN, fake)
    with pytest.raises(H.VenueHttpError) as e:
        t.lookup_order_by_cloid("binance", "BTCUSDT", cex_cloid(1))
    msg = str(e.value)
    assert KEY not in msg and SECRET not in msg and "***" in msg
    r = t.submit(cex_order("binance", "BTCUSDT"))
    assert KEY not in json.dumps(r) and SECRET not in json.dumps(r)

    def leaky(method, url, headers, body):
        raise ConnectionError(f"proxy refused {headers}")
    with pytest.raises(VenueUnknownError) as e:
        cex(BinanceSignedTransport, BIN, leaky, require_time_sync=False).lookup_order_by_cloid("binance", "BTCUSDT", cex_cloid(1))
    assert KEY not in str(e.value) and SECRET not in str(e.value)
    assert H.scrub(f'api_key={KEY}&x=1 "signature": "abc" OK-ACCESS-PASSPHRASE: {PASSPHRASE}') == \
        'api_key=***&x=1 "signature": *** OK-ACCESS-PASSPHRASE: ***'


def test_routing_transport_dispatches_by_venue():
    fb = FakeCex({**BIN_TIME, ("GET", "/fapi/v1/order"): NOT_FOUND_BIN, ("GET", "/fapi/v1/algoOrder"): NOT_FOUND_BIN,
                  ("GET", "/api/v3/order"): NOT_FOUND_BIN})
    fo = FakeCex({**OKX_TIME, ("GET", "/api/v5/trade/order"): NOT_FOUND_OKX, ("GET", "/api/v5/trade/order-algo"): NOT_FOUND_OKX,
                  ("GET", "/api/v5/account/balance"): okx_ok([{"adjEq": "100", "imr": "1"}])})
    r = CexRoutingTransport([cex(BinanceSignedTransport, BIN, fb), cex(OkxV5SignedTransport, OKX, fo)])
    assert r.lookup_order_by_cloid("binance", "BTCUSDT", cex_cloid(1)) is None and len(fb.calls) == 5 and fo.calls == []
    assert r.lookup_order_by_cloid("okx", "BTC-USDT-SWAP", cex_cloid(1)) is None
    assert r.fetch_margin_snapshot("okx").equity_usd == D("100")
    assert r.submit(cex_order("bybit", "BTCUSDT"))["sent"] is False
    with pytest.raises(PreSendRefusal):
        r.lookup_order_by_cloid("bybit", "BTCUSDT", cex_cloid(1))
    with pytest.raises(ValueError):
        CexRoutingTransport([BinanceSignedTransport(BIN), BinanceSignedTransport(BIN)])
    assert KEY not in repr(r) and SECRET not in repr(r)


def test_venue_json_refuses_nan_infinity_and_duplicate_keys():
    for bad in ('{"a": NaN}', '{"a": Infinity}', '{"a": 1, "a": 2}', "[", "x" * (H.MAX_RESPONSE_CHARS + 1)):
        with pytest.raises(MalformedVenueResponse):
            H.parse_venue_json(bad)
    assert H.parse_venue_json('{"a": 1.10}') == {"a": D("1.10")}


def test_every_status_a_transport_answers_is_one_the_router_reads():
    seen = set()
    for st in ("NEW", "PARTIALLY_FILLED", "FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED", "PENDING_CANCEL"):
        seen.add(C.binance_order_answer({"status": st, "executedQty": "0"})["status"])
    for st in ("New", "Untriggered", "PartiallyFilled", "Filled", "Cancelled", "PartiallyFilledCanceled", "Deactivated", "Rejected", "?"):
        seen.add(C.bybit_order_answer({"orderStatus": st, "cumExecQty": "0"})["status"])
    for st in ("live", "partially_filled", "filled", "canceled", "mmp_canceled", "?"):
        seen.add(C.okx_order_answer({"state": st, "accFillSz": "0"}, OKX[0])["status"])
    for st in ("live", "pause", "effective", "canceled", "order_failed"):
        seen.add(C.okx_algo_answer({"state": st})["status"])
    for st in ("NEW", "WORKING", "TRIGGERED", "FINISHED", "CANCELED", "CANCELLED", "REJECTED", "FAILED", "?"):
        seen.add(C.binance_algo_answer({"algoStatus": st})["status"])
    for st in ("open", "filled", "canceled", "marginCanceled", "rejected", "tickRejected", "triggered", "waitingForTrigger", "scheduledX"):
        seen.add(H.order_status_answer({"order": {"origSz": "1", "sz": "1"}, "status": st})["status"])
    seen |= {"resting", "partially_filled", "accepted"}
    assert seen <= ROUTER_STATUSES | UNKNOWN_BY_DESIGN


# ================================================================================================ module flags and hygiene
def test_modules_are_disarmed_unwired_and_float_free():
    for mod in (H, C):
        assert mod.LIVE_ORDER_CAPABLE is False and mod.EXECUTION_MODE == "DISARMED_UNWIRED"
        tree = ast.parse(Path(mod.__file__).read_text(encoding="utf-8"))
        assert not [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, float)]
        assert not [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "float"]
        assert mod.UNVERIFIED_VENUE_SPECS                                          # open venue questions stay named, not guessed
    assert H.HL_ARMED_ENV == "APEX_HL_UNIVERSAL_LIVE_ARMED" and C.CEX_ARMED_ENV == "APEX_CEX_MULTI_VENUE_LIVE_ARMED"


def test_no_live_entry_point_reaches_the_transports():
    from tests.test_live_reachability import compute_live_reachable
    reach = compute_live_reachable(ROOT)
    assert "apex/live/hl_universal_transport.py" not in reach and "apex/live/cex_signed_transports.py" not in reach


# ================================================================================================ with PR #455's rails, once merged
def _policy(R, venue):
    return R.StrategyPolicy("s1", "carry", frozenset({venue}), D("100000"), D("3"), proof_gate_passed=True, dsr=D("1.5"), pbo=D("0.1"),
                            forward_record_verified=True)


def test_hl_router_drives_the_transport_end_to_end(tmp_path):
    R = pytest.importorskip("apex.live.hl_universal_router")
    fake = FakeHL(info={"orderStatus": {"status": "unknownOid"}},
                  exchange=[ok_status({"filled": {"totalSz": "2.567", "oid": 1}}), ok_status({"resting": {"oid": 2}})])
    t = hl(fake)
    rail = R.HLUniversalRouter({"s1": _policy(R, "hyperliquid")}, tmp_path / "hl.jsonl", universe={"hyperliquid": ["xyz:TSLA"]},
                               transport=t, armed=True, clock=lambda: NOW)
    rail.set_margin("hyperliquid", R.MarginSnapshot(D("20000"), D("0"), NOW))
    res = rail.execute(R.HLUniversalOrderIntent(strategy_id="s1", symbol="xyz:TSLA", side="buy", qty=D("2.567"), price=D("251.23"),
                                                nonce_bucket="c1", stop_loss_trigger=D("240.13"), bid=D("251.20"), ask=D("251.25"),
                                                quote_recv_ms=NOW))
    assert (res.status, res.filled_qty, res.reasons) == (R.FILLED, D("2.567"), ()) and res.stop_cloid
    order, stop = [c.body["action"]["orders"][0] for c in fake.posts("/exchange")]
    assert order["c"] == res.cloid and order["r"] is False and stop["c"] == res.stop_cloid and stop["r"] is True
    assert stop["t"]["trigger"] == {"isMarket": True, "triggerPx": "240.13", "tpsl": "sl"}


def test_cex_executor_drives_the_binance_transport_end_to_end(tmp_path):
    R = pytest.importorskip("apex.live.hl_universal_router")
    X = pytest.importorskip("apex.live.cex_multi_venue_exec")
    fake = FakeCex({**BIN_TIME, ("GET", "/fapi/v1/order"): NOT_FOUND_BIN, ("GET", "/api/v3/order"): NOT_FOUND_BIN,
                    ("GET", "/fapi/v1/algoOrder"): NOT_FOUND_BIN,
                    ("POST", "/fapi/v1/order"): {"status": "FILLED", "executedQty": "0.012"},
                    ("POST", "/fapi/v1/algoOrder"): {"algoId": 5, "algoStatus": "NEW"}})
    rail = X.CexMultiVenueExecutor({"s1": _policy(R, "binance")}, tmp_path / "cex.jsonl", universe={"binance": ["BTCUSDT"]},
                                   transport=CexRoutingTransport([cex(BinanceSignedTransport, BIN, fake)]), armed=True, clock=lambda: NOW)
    rail.set_margin("binance", R.MarginSnapshot(D("50000"), D("0"), NOW))
    res = rail.execute(X.CexOrderIntent(strategy_id="s1", symbol="BTCUSDT", side="buy", qty=D("0.012"), price=D("97000"), nonce_bucket="c1",
                                        stop_loss_trigger=D("95000"), bid=D("96999.9"), ask=D("97000.1"), quote_recv_ms=NOW, venue="binance"))
    assert (res.status, res.filled_qty, res.reasons) == (R.FILLED, D("0.012"), ()) and res.stop_cloid
    assert fake.to("/fapi/v1/algoOrder", "POST")[0].params["clientAlgoId"] == res.stop_cloid


# ================================================================================================ review of #461: one regression per finding
def test_p0_1_okx_code_zero_with_a_refused_item_is_never_success():
    fake = FakeCex({**OKX_TIME, ("POST", "/api/v5/trade/order"): [
        okx_ok([{"ordId": "", "clOrdId": cex_cloid(1), "sCode": "51008", "sMsg": "Insufficient balance"}]),
        okx_ok([{"ordId": "", "clOrdId": cex_cloid(2), "sCode": "50004", "sMsg": "Endpoint request timeout"}]),
        okx_ok([]), okx_ok([{"ordId": "", "sCode": "50112", "sMsg": "Invalid OK-ACCESS-TIMESTAMP"}])],
        ("POST", "/api/v5/trade/cancel-order"): okx_ok([{"clOrdId": cex_cloid(5), "sCode": "51400", "sMsg": "Cancellation failed"}]),
        ("GET", "/api/v5/trade/order"): okx_ok([{"clOrdId": cex_cloid(1), "state": "live", "accFillSz": "0"}])})
    t = cex(OkxV5SignedTransport, OKX[:1], fake)
    r = t.submit(cex_order("okx", "BTC-USDT-SWAP"))
    assert (r["status"], r["sent"], r["reason"]) == ("rejected", True, "VENUE_REFUSED:51008")
    assert fake.to("/api/v5/trade/order", "GET") == []                            # a refused item is never settled as if it went
    with pytest.raises(VenueUnknownError):                                           # an item whose outcome is unknown stays unknown
        t.submit(cex_order("okx", "BTC-USDT-SWAP", cloid=cex_cloid(2)))
    with pytest.raises(VenueUnknownError):                                           # an empty answer to a write establishes nothing
        t.submit(cex_order("okx", "BTC-USDT-SWAP", cloid=cex_cloid(3)))
    r = t.submit(cex_order("okx", "BTC-USDT-SWAP", cloid=cex_cloid(4)))
    assert r["reason"] == "VENUE_REFUSED:50112" and t._clock == {}                  # an item's timestamp refusal drops the clock read
    t._cloids[cex_cloid(5)] = ("BTC-USDT-SWAP", "perp", False)
    assert t.cancel_by_cloid("okx", "BTC-USDT-SWAP", cex_cloid(5)) == {"status": "rejected", "reason": "VENUE_REFUSED:51400"}


def test_p0_2_after_a_restart_lookups_and_cancels_still_find_stops():
    stop = cex_cloid(9)
    fb = FakeCex({**BIN_TIME, ("GET", "/fapi/v1/order"): NOT_FOUND_BIN, ("DELETE", "/fapi/v1/order"): (400, {"code": -2011, "msg": "Unknown order sent."}),
                  ("GET", "/fapi/v1/algoOrder"): {"algoStatus": "NEW", "clientAlgoId": stop},
                  ("DELETE", "/fapi/v1/algoOrder"): {"algoId": 1, "code": "200"}})
    b = cex(BinanceSignedTransport, BIN, fb)                                        # a fresh process: no cloid registered
    assert b.lookup_order_by_cloid("binance", "BTCUSDT", stop)["status"] == "open"
    assert b.cancel_by_cloid("binance", "BTCUSDT", stop) == {"status": "canceled"}
    assert [c.path for c in fb.calls if c.method == "DELETE"] == ["/fapi/v1/order", "/fapi/v1/algoOrder"]
    algo = {"algoId": "77", "algoClOrdId": stop, "state": "live"}
    fo = FakeCex({**OKX_TIME, ("GET", "/api/v5/trade/order"): NOT_FOUND_OKX, ("GET", "/api/v5/trade/order-algo"): okx_ok([algo]),
                  ("POST", "/api/v5/trade/cancel-order"): {"code": "1", "msg": "", "data": [{"sCode": "51400", "sMsg": "failed"}]},
                  ("POST", "/api/v5/trade/cancel-algos"): okx_ok([{"algoId": "77", "sCode": "0"}])})
    for inst, sym in ((OKX[:1], "BTC-USDT-SWAP"), (OKX[1:], "BTC-USDT")):          # OKX stops live apart on SWAP and spot alike
        o = cex(OkxV5SignedTransport, inst, fo)
        assert o.lookup_order_by_cloid("okx", sym, stop)["status"] == "open"
        assert o.cancel_by_cloid("okx", sym, stop) == {"status": "canceled"}
    fy = FakeCex({**BYBIT_TIME, ("GET", "/v5/order/history"): bybit_ok({"list": []}),
                  ("GET", "/v5/order/realtime"): lambda c: bybit_ok({"list": [{"orderLinkId": stop, "orderStatus": "Untriggered",
                                                                               "cumExecQty": "0"}] if c.params.get("orderFilter") else []})})
    y = cex(BybitV5SignedTransport, BYB[1:], fy)                                    # Bybit spot stops are listed only under StopOrder
    assert y.lookup_order_by_cloid("bybit", "BTCUSDT", stop)["status"] == "open"
    assert [c.params.get("orderFilter") for c in fy.to("/v5/order/realtime")] == [None, "StopOrder"]
    assert cex(BybitV5SignedTransport, BYB[:1], fy)._candidates("BTCUSDT", stop) == [(BYB[0], False)]   # linear: one listing


def test_p1_1_a_clock_read_proves_the_clock_or_is_dropped():
    def make(server, ticks):
        it = iter(ticks)
        return cex(BinanceSignedTransport, BIN, FakeCex({("GET", "/fapi/v1/time"): {"serverTime": server}}), clock_ms=lambda: next(it))
    t = make(NOW, [NOW, NOW - 5])                                                  # the PC clock stepped back during the read
    with pytest.raises(ClockSkewError):
        t.sync_server_time("perp")
    t = make(NOW + 1_100, [NOW, NOW + 600])                                        # 800 ms skew (under 1000 alone) + 300 ms half trip
    t._clock[t._clock_key("perp")] = (NOW, 0)                                      # a good read from before
    with pytest.raises(ClockSkewError):
        t.sync_server_time("perp")
    assert t._clock == {}                                                          # the failed read invalidates the cached one
    t = make(NOW + 700, [NOW, NOW + 500])                                          # 450 ms skew + 250 ms: proven
    assert t.sync_server_time("perp") == 450 and t._clock[t._clock_key("perp")] == (NOW + 500, 450)
    now = [NOW]
    fake = FakeCex({("GET", "/fapi/v1/time"): lambda c: {"serverTime": now[0]}, ("GET", "/fapi/v1/order"): NOT_FOUND_BIN,
                    ("GET", "/fapi/v1/algoOrder"): NOT_FOUND_BIN})
    t = cex(BinanceSignedTransport, BIN[:1], fake, clock_ms=lambda: now[0])
    assert t.lookup_order_by_cloid("binance", "BTCUSDT", cex_cloid(1)) is None and len(fake.to("/fapi/v1/time")) == 1
    now[0] = NOW - 60_000                                                          # NTP steps the clock back a minute
    with pytest.raises(ClockSkewError):
        t._assert_clock("perp")                                                    # a read "from the future" is stale, not fresh
    assert t.lookup_order_by_cloid("binance", "BTCUSDT", cex_cloid(1)) is None and len(fake.to("/fapi/v1/time")) == 2
    loose = cex(BinanceSignedTransport, BIN[:1], fake, clock_ms=lambda: now[0], require_time_sync=False)
    loose._clock[loose._clock_key("perp")] = (NOW + 999_999, 5_000)               # opted out: a stale read is ignored, not trusted
    loose._assert_clock("perp")


def test_p1_2_unified_margin_counts_usdc_held_and_needs_the_native_dex():
    fake = _hl_account("unifiedAccount", "4000", "100", "50", "20000")
    fake.info["spotClearinghouseState"] = {"balances": [{"coin": "USDC", "total": "20000", "hold": "3500.25"}]}
    s = hl(fake).fetch_margin_snapshot()
    assert (s.equity_usd, s.used_margin_usd) == (D("20000"), D("3500.25"))         # max(150 summed, 3500.25 held)
    fake.info["spotClearinghouseState"] = {"balances": [{"coin": "USDC", "total": "20000", "hold": "NaN"}]}
    with pytest.raises(MalformedVenueResponse):
        hl(fake).fetch_margin_snapshot()
    with pytest.raises(ValueError):
        hl(FakeHL(), margin_dexes=("xyz",))


@pytest.mark.parametrize("status", [408, 301, 302, 307, 101, 199])
def test_p1_3_timeouts_and_redirects_are_unknown_never_refused(status):
    with pytest.raises(VenueUnknownError):
        hl(FakeHL(exchange=[(status, "")])).submit(hl_order())
    with pytest.raises(VenueUnknownError):
        hl(FakeHL(info={"orderStatus": (status, "")})).lookup_order_by_cloid("hyperliquid", "BTC", hl_cloid(1))
    fake = FakeCex({**BIN_TIME, ("POST", "/fapi/v1/order"): (status, {"code": -2010}), ("GET", "/fapi/v1/order"): (status, "")})
    t = cex(BinanceSignedTransport, BIN[:1], fake)
    with pytest.raises(VenueUnknownError):
        t.submit(cex_order("binance", "BTCUSDT"))
    with pytest.raises(VenueUnknownError):
        t.lookup_order_by_cloid("binance", "BTCUSDT", cex_cloid(1))
    assert H.outcome_unknown_status(status) and not H.outcome_unknown_status(400) and not H.outcome_unknown_status(200)


def test_p1_4_scrub_catches_python_reprs_long_bodies_and_codes():
    assert H.scrub(f"{{'api_key': '{KEY}', 'signature': 'abcdef', \"x\": 1}}") == "{'api_key': ***, 'signature': ***, \"x\": 1}"
    long_msg = "x" * 110 + SECRET                                                 # the secret straddles the old 120-character cut
    fake = FakeCex({**BIN_TIME, ("GET", "/fapi/v1/order"): (400, {"code": f"-1{SECRET}", "msg": long_msg})})
    t = cex(BinanceSignedTransport, BIN[:1], fake)
    with pytest.raises(H.VenueHttpError) as e:
        t.lookup_order_by_cloid("binance", "BTCUSDT", cex_cloid(1))
    text = str(e.value) + e.value.code
    assert SECRET[:10] not in text and len(e.value.code) <= 24
    hl_body = "y" * 115 + f"'secret': '{SECRET}'"
    r = hl(FakeHL(exchange=[(400, hl_body)])).submit(hl_order())
    assert r["sent"] is True and SECRET[:10] not in json.dumps(r)
    with pytest.raises(H.VenueHttpError) as e:
        hl(FakeHL(info={"orderStatus": (400, hl_body)})).lookup_order_by_cloid("hyperliquid", "BTC", hl_cloid(1))
    assert SECRET[:10] not in str(e.value)


def test_p2_1_hl_answers_of_the_wrong_shape_are_malformed_not_crashes():
    for bad in ({"status": "ok", "response": "oops"}, {"status": "ok", "response": {"data": "x"}},
                {"status": "ok", "response": {"data": {"statuses": []}}}, {"status": "ok"}, {"status": "weird"}, ["ok"]):
        with pytest.raises(MalformedVenueResponse):
            H.exchange_order_answer(bad, D("1"))
        with pytest.raises(VenueUnknownError):                                     # through submit: the order went, outcome unknown
            hl(FakeHL(exchange=[bad])).submit(hl_order())
        if isinstance(bad, dict) and bad.get("status") == "ok":
            with pytest.raises(MalformedVenueResponse):
                hl(FakeHL(exchange=[bad])).cancel_by_cloid("hyperliquid", "BTC", hl_cloid(1))
    ans = hl(FakeHL(exchange=[{"status": "ok", "response": {"data": {"statuses": [{"error": "Order was never placed"}]}}}])
             ).cancel_by_cloid("hyperliquid", "BTC", hl_cloid(1))
    assert ans == {"status": "rejected", "reason": "Order was never placed"}


def test_p2_2_binance_hosts_per_market_and_no_mixed_networks():
    for perp, spot in (("https://api.binance.com", C.BINANCE_SPOT_URL), (C.BINANCE_PERP_URL, "https://fapi.binance.com"),
                       (C.BINANCE_PERP_URL, "https://testnet.binance.vision"), ("https://testnet.binancefuture.com", C.BINANCE_SPOT_URL)):
        with pytest.raises(ValueError):
            BinanceSignedTransport(BIN, perp_base_url=perp, spot_base_url=spot)
    t = BinanceSignedTransport(BIN, perp_base_url="https://testnet.binancefuture.com", spot_base_url="https://testnet.binance.vision")
    assert (t.perp_base, t.spot_base) == ("https://testnet.binancefuture.com", "https://testnet.binance.vision")
    for url in ("https://:pw@api.hyperliquid.xyz", "https://api.hyperliquid.xyz#frag", "https://api.hyperliquid.xyz:443"):
        with pytest.raises(ValueError):
            H.check_base_url(url, H.HL_HOSTS)


def test_p2_3_hygiene(monkeypatch):
    import io
    import urllib.error
    import urllib.request
    fake = FakeCex({})
    nocreds = BinanceSignedTransport(BIN, http_request=fake, allow_network=True)
    with pytest.raises(PreSendRefusal):
        nocreds.lookup_order_by_cloid("binance", "BTCUSDT", cex_cloid(1))
    assert fake.calls == []                                                        # credentials first: not even a clock read
    c = creds("bybit")
    with pytest.raises(AttributeError):
        del c._api_secret
    assert c.secret_values() == (KEY, SECRET)
    stop = {"kind": "stop_loss", "venue": "hyperliquid", "symbol": "BTC", "side": "sell", "qty": D("0.001"), "trigger": D("0.1"),
            "cloid": hl_cloid(7), "reduce_only": True}
    o = hl(FakeHL()).order_wire(stop)                                              # szDecimals 5: 1 price decimal; 10 % under 0.1
    assert (o["p"], o["t"]["trigger"]["triggerPx"]) == ("0.1", "0.1")
    assert H.hl_price_ok(D("100"), 7) is False and H.hl_price_ok(D("100"), True) is False and H.hl_price_ok(D("100"), 5)
    body = io.BytesIO(b'{"code": -2013}')
    err = urllib.error.HTTPError("https://fapi.binance.com/x", 400, "Bad Request", {}, body)

    class Opener:
        def open(self, req, timeout):
            raise err
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: Opener())
    assert H.urllib_http_client()("GET", "https://fapi.binance.com/x", {}, None) == (400, '{"code": -2013}')
    assert body.closed                                                             # the error response is closed, not leaked
    for st, want in (("WORKING", "open"), ("CANCELLED", "canceled"), ("FAILED", "rejected")):
        a = C.binance_algo_answer({"algoStatus": st})
        assert a["status"] == want and (a["filled_qty"] == "0") == (want != "open")
    assert any("STOP_LOSS_LIMIT" in x for x in C.UNVERIFIED_VENUE_SPECS)
