"""Wave 61 B4: apex/live/w60_wiring_providers.py — the read-only providers the Wave 60 modules fail closed without.

Fakes only (no network, no real clock). Each provider is checked on its own (exact Decimal, None on every unknown / refusal path) and
then fed, in process, into the Wave 60 module it exists for: Stage 5 / 6 / 7 executors, the fleet reconciler, the WS parsers and the
HL carry bridge's hedge sizing.
"""
from __future__ import annotations

import ast
import base64
import hashlib
import json
from decimal import Decimal as D
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest

from apex import core_bridge as cb
from apex.live import deribit_mt5_pred_transports as T
from apex.live import exch_stops as xs
from apex.live import fleet_reconciler as fr
from apex.live import hl_carry_and_fade_bridge as br
from apex.live import live_ws_streams as W
from apex.live import onchain_relay_transports as relay_mod
from apex.live import stage5_7_live_executors as X
from apex.live import w60_wiring_providers as P
from tests import test_wave60_b5_stage5_7_live_executors as B5
from tests.test_live_reachability import compute_live_reachable

ROOT = Path(__file__).resolve().parents[1]
MODULE = "apex/live/w60_wiring_providers.py"
USER = "0x" + "ab" * 20
HOST = "apex-test-host"
NOW_S = 1_800_000_000


# ===================================================================================================== posture
def test_module_is_read_only_disarmed_and_not_live_reachable():
    assert P.LIVE_ORDER_CAPABLE is False and P.STRICT_MAINNET_ONLY is True
    assert MODULE not in compute_live_reachable(ROOT)
    src = (ROOT / MODULE).read_text(encoding="utf-8")
    assert "\r" not in src
    tree = ast.parse(src)
    assert [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, float)] == []
    called = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert not called & {"send", "submit", "cancel", "cancel_by_cloid", "execute", "place_stop_trigger", "_exchange"}
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert not any(m and ("mainnet" in m or "stack_" in m) for m in imported)


def test_mainnet_order_prefix_is_pinned_to_mainnet():
    from apex.live import mainnet
    assert P.MAINNET_ORDER_PREFIX == mainnet.ORDER_PREFIX
    assert mainnet.order_cloid("plan-1", HOST).startswith(P.MAINNET_ORDER_PREFIX + xs.host_tag(HOST))


@pytest.mark.parametrize("bad", [0.5, True, "nan", "inf", "-Infinity", D("NaN"), D("Infinity"), None, object(), "1,5", ""])
def test_exact_refuses_float_bool_nan_inf(bad):
    assert P.exact(bad) is None
    assert P.exact("1.50") == D("1.50") and P.exact(7) == D(7) and P.exact(" -2 ") == D(-2)


# ===================================================================================================== Stage 6: share readers
class Http:
    """An injected HTTP client for the Polymarket / Kalshi transports: answers by path, records every request."""

    def __init__(self, routes):
        self.routes, self.seen = routes, []

    def __call__(self, req):
        self.seen.append(req)
        ans = self.routes(req)
        if isinstance(ans, Exception):
            raise ans
        return ans


POLY_SECRET = base64.urlsafe_b64encode(b"k" * 32).decode()
MKT = T.PolymarketMarket("pm-1", yes_token_id="111", no_token_id="222")


def poly(tmp_path, routes, **kw):
    base = dict(address=USER, api_key="key", api_secret=POLY_SECRET, api_passphrase="pp", markets={"pm-1": MKT},
                http=Http(routes), index_path=tmp_path / "poly_idx.json", allow_network=True, clock_s=lambda: NOW_S)
    base.update(kw)
    return T.PolymarketClobTransport(**base)


def kalshi(routes, **kw):
    base = dict(key_id="kid", signer=lambda m: "c2ln", http=Http(routes), allow_network=True, clock_ms=lambda: NOW_S * 1000,
                page_limit=2, max_lookup_pages=3)
    base.update(kw)
    return T.KalshiRestTransport(**base)


def test_polymarket_reader_reads_the_outcome_token_balance_exactly_and_signs_the_bare_path(tmp_path):
    def routes(req):
        q = dict(parse_qsl(urlsplit(req.url).query))
        assert urlsplit(req.url).path == P.POLY_BALANCE_PATH and q["asset_type"] == "CONDITIONAL" and q["signature_type"] == "0"
        return 200, json.dumps({"balance": {"111": "12340000", "222": "5"}[q["token_id"]], "allowances": {}})
    t = poly(tmp_path, routes)
    r = P.PredictionPositionReader(polymarket=t)
    assert r("polymarket", "pm-1", "YES") == D("12.340000") and r("polymarket", "pm-1", "NO") == D("0.000005")
    req = t._http.seen[0]
    expect = T.polymarket_hmac_signature(POLY_SECRET, NOW_S, "GET", P.POLY_BALANCE_PATH)      # no query in what is signed
    assert req.headers["POLY_SIGNATURE"] == expect and req.method == "GET" and req.body == b""
    assert isinstance(r("polymarket", "pm-1", "YES"), D)


@pytest.mark.parametrize("answer", [
    (200, json.dumps({"balance": "1.5"})), (200, json.dumps({"balance": 1.5})), (200, json.dumps({"balance": "-1"})),
    (200, json.dumps({})), (401, json.dumps({"balance": "100"})), (503, ""), RuntimeError("socket"), (200, "not json"),
    (200, '{"balance": "1", "balance": "2"}'),
])
def test_polymarket_reader_unknown_is_none(tmp_path, answer):
    r = P.PredictionPositionReader(polymarket=poly(tmp_path, lambda req: answer))
    assert r("polymarket", "pm-1", "YES") is None


def test_prediction_reader_refusals_never_touch_the_network(tmp_path):
    t = poly(tmp_path, lambda req: (200, json.dumps({"balance": "1"})), allow_network=False)
    r = P.PredictionPositionReader(polymarket=t, kalshi=None)
    assert r("polymarket", "pm-1", "YES") is None and t._http.seen == []                     # NETWORK_NOT_ALLOWED
    t2 = poly(tmp_path, lambda req: (200, json.dumps({"balance": "1"})))
    r2 = P.PredictionPositionReader(polymarket=t2)
    for args in (("polymarket", "unknown-market", "YES"), ("polymarket", "pm-1", "MAYBE"), ("kalshi", "K", "YES"), ("x", "a", "YES")):
        assert r2(*args) is None
    assert t2._http.seen == []


def kalshi_pages(pages):
    def routes(req):
        q = dict(parse_qsl(urlsplit(req.url).query))
        assert urlsplit(req.url).path == P.KALSHI_POSITIONS_PATH and q["ticker"] == "KX-1" and q["limit"] == "2"
        return 200, json.dumps(pages[q.get("cursor", "")])
    return routes


def test_kalshi_reader_pages_and_reads_signed_position_as_yes_or_no_shares():
    pages = {"": {"market_positions": [{"ticker": "KX-0", "position": 99}], "cursor": "c1"},
             "c1": {"market_positions": [{"ticker": "KX-1", "position": -7, "position_fp": "-7.00"}], "cursor": ""}}
    t = kalshi(kalshi_pages(pages))
    r = P.PredictionPositionReader(kalshi=t)
    assert r("kalshi", "KX-1", "NO") == D(7) and r("kalshi", "KX-1", "YES") == D(0)
    signed = T.kalshi_signing_message(NOW_S * 1000, "GET", P.KALSHI_POSITIONS_PATH)
    assert t._http.seen[0].headers["KALSHI-ACCESS-SIGNATURE"] == "c2ln" and b"?" not in signed
    long_ = kalshi(kalshi_pages({"": {"market_positions": [{"ticker": "KX-1", "position": 12}], "cursor": None}}))
    assert P.PredictionPositionReader(kalshi=long_)("kalshi", "KX-1", "YES") == D(12)
    flat = kalshi(kalshi_pages({"": {"market_positions": [], "cursor": ""}}))
    assert P.PredictionPositionReader(kalshi=flat)("kalshi", "KX-1", "YES") == D(0)         # complete scan, no row: known flat


@pytest.mark.parametrize("pages", [
    {"": {"market_positions": [{"ticker": "KX-1", "position": 3}, {"ticker": "KX-1", "position": 4}]}},         # two rows
    {"": {"market_positions": [{"ticker": "KX-1", "position": 3, "position_fp": "4.00"}]}},                     # disagree
    {"": {"market_positions": [{"ticker": "KX-1", "position": 3.0}]}},                                         # a float
    {"": {"market_positions": [{"ticker": "KX-1", "position": True}]}},
    {"": {"market_positions": [{"ticker": "KX-1"}]}},
    {"": {"market_positions": "x"}},
    {"": {"market_positions": [], "cursor": 5}},
    {"": {"market_positions": [], "cursor": "a"}, "a": {"market_positions": [], "cursor": "b"},
     "b": {"market_positions": [], "cursor": "c"}},                                                              # pages exhausted
])
def test_kalshi_reader_unknown_is_none(pages):
    assert P.PredictionPositionReader(kalshi=kalshi(kalshi_pages(pages)))("kalshi", "KX-1", "YES") is None


def test_kalshi_reader_http_errors_and_missing_signer_are_none():
    assert P.PredictionPositionReader(kalshi=kalshi(lambda req: (500, "")))("kalshi", "KX-1", "YES") is None
    assert P.PredictionPositionReader(kalshi=kalshi(lambda req: (401, "{}")))("kalshi", "KX-1", "YES") is None
    t = kalshi(lambda req: (200, "{}"), signer=None)
    assert P.PredictionPositionReader(kalshi=t)("kalshi", "KX-1", "YES") is None and t._http.seen == []


def test_integration_stage6_unknown_leg_exit_is_capped_by_the_kalshi_reader(tmp_path):
    """The executor's transports are the B5 doubles; the reader is a real KalshiRestTransport over a fake HTTP client."""
    pages = {"": {"market_positions": [{"ticker": "kalshi-MKT-1", "position": -6, "position_fp": "-6.00"}], "cursor": ""}}

    def routes(req):
        return 200, json.dumps(pages[dict(parse_qsl(urlsplit(req.url).query)).get("cursor", "")])
    reader = P.PredictionPositionReader(kalshi=kalshi(routes))
    ex, rail, poly_v, kalshi_v = B5.stage6(tmp_path, kalshi=B5.FakeBinaryVenue("kalshi", raise_on_buy=True), position_reader=reader)
    a, b = B5.pair()
    r = ex.execute_dutch_book_pair(a, b, shares=D("10"), cycle=B5.CYCLE, event_key="EVT-61")
    assert r.status == "LEG1_UNKNOWN_EXITED" and rail.halted() and "EXIT_CAPPED_BY_POSITION" in r.reasons
    sell = kalshi_v.sends()[-1]
    assert sell["side"] == "SELL" and sell["reduce_only"] is True and sell["count"] == 6         # the venue's 6 NO, not the leg's 10
    # the same pair with an unreadable reader: no exit at all, RECONCILE_REQUIRED
    dead = P.PredictionPositionReader(kalshi=kalshi(lambda req: (503, "")))
    ex2, rail2, _, kalshi2 = B5.stage6(tmp_path / "b", kalshi=B5.FakeBinaryVenue("kalshi", raise_on_buy=True), position_reader=dead)
    r2 = ex2.execute_dutch_book_pair(a, b, shares=D("10"), cycle=B5.CYCLE, event_key="EVT-62")
    assert "POSITION_UNREADABLE" in r2.reasons and [s for s in kalshi2.sends() if s["side"] == "SELL"] == []


# ===================================================================================================== Stage 5: option / hedge readers
class Info:
    def __init__(self, answers):
        self.answers, self.bodies = answers, []

    def __call__(self, body):
        self.bodies.append(dict(body))
        ans = self.answers(body) if callable(self.answers) else self.answers
        if isinstance(ans, Exception):
            raise ans
        return ans


def ch(*rows):
    return {"assetPositions": [{"position": {"coin": c, "szi": s}, "type": "oneWay"} for c, s in rows], "marginSummary": {}}


def test_hl_perp_reader_reads_signed_size_per_dex():
    info = Info(lambda b: ch(("xyz:TSLA", "3.5")) if b.get("dex") == "xyz" else ch(("BTC", "-0.25"), ("ETH", "1")))
    r = P.HLPerpPositionReader(info, USER)
    assert r("BTC") == D("-0.25") and r("ETH") == D(1) and r("SOL") == D(0) and r("xyz:TSLA") == D("3.5")
    assert info.bodies[0] == {"type": "clearinghouseState", "user": USER} and info.bodies[-1]["dex"] == "xyz"


@pytest.mark.parametrize("answer", [ch(("BTC", "1"), ("BTC", "2")), ch(("BTC", 0.5)), ch(("BTC", "nan")), {"marginSummary": {}},
                                    [], RuntimeError("wire off"), {"assetPositions": "x"}])
def test_hl_perp_reader_unknown_is_none(answer):
    assert P.HLPerpPositionReader(Info(answer), USER)("BTC") is None


def test_hl_readers_bind_to_the_transport_read_path():
    from apex.live import hl_universal_transport as hut
    t = hut.HLUniversalTransport([], user_address=USER)                     # allow_network False, no client: the wire gate refuses
    assert P.HLPerpPositionReader.from_transport(t)("BTC") is None
    assert P.HypeSpotHeldFracReader.from_transport(t)(D("30"), D("1000")) is None
    posted = []
    t2 = hut.HLUniversalTransport([], user_address=USER, allow_network=True,
                                  http_post=lambda url, h, body: posted.append((url, body)) or (200, json.dumps(ch(("BTC", "0.1")))))
    assert P.HLPerpPositionReader.from_transport(t2)("BTC") == D("0.1") and posted[0][0].endswith("/info")
    with pytest.raises(ValueError):
        P.HLPerpPositionReader(Info({}), "0xnope")


def test_deribit_option_reader_wraps_transport_position():
    class V:
        def position(self, name):
            return {"BTC-1": {"instrument_name": "BTC-1", "size": "-2"}, "BAD": {"instrument_name": "OTHER", "size": "1"},
                    "FLT": {"instrument_name": "FLT", "size": 1.0}}[name]
    r = P.deribit_option_position_reader(V())
    assert r("BTC-1") == D(-2) and r("BAD") is None and r("FLT") is None and r("MISSING") is None
    gated = T.DeribitV2SignedTransport()                                     # no network, no credentials: position raises
    assert P.deribit_option_position_reader(gated)("BTC-27MAR27-90000-P") is None


def test_integration_stage5_hedge_takeback_is_capped_by_the_hl_reader(tmp_path):
    ex, rail, venue, router, _ = B5.stage5(tmp_path)
    assert ex.execute_option_with_hedge(B5.option_order(), option_delta=D("-0.4"), hedge=B5.hedge_spec(),
                                        margin=B5.margin()).status == "HEDGED"
    ex.hedge_position_reader = P.HLPerpPositionReader(Info(ch(("BTC", "0.6"))), USER)           # earlier 0.4 + this trade's 0.2
    router.answers = [RuntimeError("socket died")]
    r = ex.execute_option_with_hedge(B5.option_order(cycle="c2"), option_delta=D("-0.4"), hedge=B5.hedge_spec(), margin=B5.margin())
    assert "HEDGE_TAKEBACK_CAPPED_BY_POSITION" in r.reasons and "RECONCILE_REQUIRED" in r.reasons
    backs = [o for o in router.orders if o.reduce_only]
    assert len(backs) == 1 and backs[0].side == "SELL" and backs[0].qty == D("0.200")
    # unreadable: nothing taken back
    ex2, rail2, venue2, router2, _ = B5.stage5(tmp_path / "b")
    ex2.hedge_position_reader = P.HLPerpPositionReader(Info(RuntimeError("down")), USER)
    router2.answers = [RuntimeError("socket died")]
    r2 = ex2.execute_option_with_hedge(B5.option_order(), option_delta=D("-0.4"), hedge=B5.hedge_spec(), margin=B5.margin())
    assert "HEDGE_POSITION_UNREADABLE" in r2.reasons and [o for o in router2.orders if o.reduce_only] == []


def test_integration_stage5_option_unwind_uses_the_wrapped_position_read(tmp_path):
    venue = B5.PositionedDeribit()
    venue.positions[B5.drb.instrument_name(B5.option_order().leg)] = D("1")
    ex, rail, venue, router, _ = B5.stage5(tmp_path, venue=venue, option_position_reader=P.deribit_option_position_reader(venue))
    r = ex.execute_option_with_hedge(B5.option_order(), option_delta=D("-0.4"), hedge=B5.hedge_spec(), margin=B5.margin())
    assert "OPTION_UNWIND_CAPPED_BY_POSITION" in r.reasons and D(venue.sends()[-1]["amount"]) == D("1")


# ===================================================================================================== Stage 7: signer + CLMM
class Signer:
    def __init__(self, address):
        self.address = address


class Relay:
    def __init__(self, sender):
        self.sender_address = sender


def test_resolve_signer_address_requires_agreement():
    a, b = "0x" + "Ab" * 20, "0x" + "cd" * 20
    assert P.resolve_signer_address(Signer(a), Relay(a.lower())) == (a.lower(), "")
    assert P.resolve_signer_address(Signer(None), Relay(a), configured=a) == (a.lower(), "")
    assert P.resolve_signer_address(Signer(a), Relay(b)) == (None, "SIGNER_ADDRESS_MISMATCH")
    assert P.resolve_signer_address(Signer(a), Relay(a), configured=b)[0] is None
    assert P.resolve_signer_address(object(), object()) == (None, "SIGNER_ADDRESS_UNKNOWN")
    assert P.resolve_signer_address(Signer("0x" + "0" * 40), Relay(None))[1].startswith("SIGNER_ADDRESS_INVALID")
    assert P.resolve_signer_address(Signer("0xabc"), Relay(a))[1] == "SIGNER_ADDRESS_INVALID:tx_signer.address"


def _sqrt_ref(tick):
    from decimal import localcontext
    with localcontext() as c:
        c.prec = 80
        return (D("1.0001") ** tick).sqrt() * (2 ** 96)


@pytest.mark.parametrize("tick", [-443636, -887 * 10, -1, 0, 1, 600, 1020, 1200, 443636])
def test_twin_sqrt_ratio_matches_an_independent_high_precision_sqrt(tick):
    got = cb._sk_sqrt_at_tick(tick)
    assert abs(D(got) - _sqrt_ref(tick)) <= max(D(2), _sqrt_ref(tick) * D("1e-18"))
    assert cb._sk_sqrt_at_tick(0) == 2 ** 96


def test_clmm_expected_amounts_out_follows_pool_burn_branches_exactly():
    L = 10 ** 12
    a, b = cb._sk_sqrt_at_tick(600), cb._sk_sqrt_at_tick(1020)
    above = P.clmm_expected_amounts_out(600, 1020, L, current_tick=1200)
    assert above == (0, (L * (b - a)) >> 96)                                         # getAmount1Delta, rounded down
    below = P.clmm_expected_amounts_out(600, 1020, L, current_tick=100)
    assert below == (((L << 96) * (b - a) // b) // a, 0)                            # getAmount0Delta, rounded down
    assert P.clmm_expected_amounts_out(600, 1020, L, current_tick=1020) == above     # tick == upper: out of range, token1
    sp = cb._sk_sqrt_at_tick(800)
    inside = P.clmm_expected_amounts_out(600, 1020, L, current_tick=800, sqrt_price_x96=sp)
    assert inside == (((L << 96) * (b - sp) // b) // sp, (L * (sp - a)) >> 96) and all(inside)
    for bad in (dict(current_tick=800), dict(current_tick=800, sqrt_price_x96=b), dict(current_tick=1200, sqrt_price_x96=1.0),
                dict(current_tick="1200")):
        assert P.clmm_expected_amounts_out(600, 1020, L, **bad) is None
    assert P.clmm_expected_amounts_out(1020, 600, L, current_tick=1200) is None
    assert P.clmm_expected_amounts_out(600, 1020, 0, current_tick=1200) is None
    assert P.clmm_expected_amounts_out(600, 1020, 2 ** 128, current_tick=1200) is None
    assert P.clmm_expected_amounts_out(-887272, 887272, L, current_tick=900_000) is None     # beyond the twin's +-443636
    assert P.clmm_expected_amounts_out(600, 660, 1, current_tick=1200) is None               # nothing freed


def test_integration_stage7_rebalance_binds_mins_to_the_computed_expected_amounts(tmp_path):
    L = 10 ** 15
    exp1 = P.clmm_expected_amounts_out(600, 1020, L, current_tick=1200)[1]
    min1 = -(-exp1 * 9_990 // 10_000)                                                  # 10 bp under, inside the 20 bp plan slippage
    txs = B5.rebalance_txs(steps={X.SEL_DECREASE_LIQUIDITY: dict(liquidity=L, amount1_min=min1)})
    plan = B5.rebalance_plan(txs=txs, expected_amounts_out=None)
    pos = B5.clmm_position()
    ex, rail, relay, poster, signer, sim, _ = B5.stage7(tmp_path)
    assert "EXPECTED_AMOUNTS_OUT_INVALID" in ex.rebalance_reasons(pos, plan)[0]          # without the provider: refused
    bound = P.with_expected_amounts_out(pos, plan)
    assert bound.expected_amounts_out == (0, exp1)
    r = ex.rebalance_clmm_position(pos, bound)
    assert r.status == relay_mod.STATE_SENT, r
    # a min below the slippage band of the true amount is refused against the computed expectation
    loose = B5.rebalance_txs(steps={X.SEL_DECREASE_LIQUIDITY: dict(liquidity=L, amount1_min=exp1 // 2)})
    ex2, *_ = B5.stage7(tmp_path / "b")
    reasons, _ = ex2.rebalance_reasons(pos, P.with_expected_amounts_out(pos, B5.rebalance_plan(txs=loose, expected_amounts_out=None)))
    assert "DECREASE_AMOUNT_MIN_OUTSIDE_SLIPPAGE" in reasons


def test_with_expected_amounts_out_refuses_unreadable_calldata():
    pos = B5.clmm_position()
    assert P.with_expected_amounts_out(pos, B5.rebalance_plan(txs=B5.rebalance_txs()[:2])) is None
    wrong_id = B5.rebalance_txs(steps={X.SEL_DECREASE_LIQUIDITY: dict(token_id=7)})
    assert P.with_expected_amounts_out(pos, B5.rebalance_plan(txs=wrong_id)) is None
    swapped = B5.rebalance_txs(order=(X.SEL_COLLECT, X.SEL_DECREASE_LIQUIDITY, X.SEL_MINT))
    assert P.with_expected_amounts_out(pos, B5.rebalance_plan(txs=swapped)) is None
    assert P.with_expected_amounts_out(pos, B5.rebalance_plan(), sqrt_price_x96=None) is not None
    assert P.with_expected_amounts_out(B5.clmm_position(current_tick=800), B5.rebalance_plan()) is None   # in range, no slot0
    assert P.with_expected_amounts_out("pos", B5.rebalance_plan()) is None


# ===================================================================================================== fleet reconciler: owns / intents
HL = "HL_UNIVERSAL_PERP_HIP3"
CEX = "CEX_MULTI_VENUE_PERP_SPOT"


def order(rail, oid, cloid=None, comment=None, **kw):
    v, s = {HL: ("hyperliquid", "BTC"), CEX: ("binance", "BTCUSDT"), "MT5_GOLD_FX_BRIDGE": ("icmarkets", "XAUUSD")}[rail]
    return fr.VenueOpenOrder(rail=rail, venue=v, symbol=s, venue_order_id=oid, cloid=cloid, comment=comment, **kw)


def test_cloid_ownership_prefix_proofs_are_this_machine_only():
    from apex.live import mainnet
    own = P.CloidOwnership(HL, hl_core_prefixes=True, host=HOST)
    mine, theirs = mainnet.order_cloid("p1", HOST), mainnet.order_cloid("p1", "other-host")
    stop = xs.stop_cloid("BTC", -1, 0.1, 90000.0, host=HOST)
    other_stop = xs.stop_cloid("BTC", -1, 0.1, 90000.0, host="other-host")
    legacy = xs.STOP_PREFIX + "0" * 16
    assert own(order(HL, "1", mine)) is True and own(order(HL, "1", mine.upper().replace("0X", "0x"))) is True
    assert own(order(HL, "2", theirs)) is False and own(order(HL, "3", stop)) is True and own(order(HL, "4", other_stop)) is False
    assert own(order(HL, "5", legacy)) is False                                        # legacy only when recorded as seen
    seen = P.CloidOwnership(HL, hl_core_prefixes=True, host=HOST, legacy_stop_ids=lambda: [legacy.upper().replace("0X", "0x")])
    assert seen(order(HL, "5", legacy)) is True
    assert own(order(HL, "6", "0x" + "c" * 32)) is False and own(order(HL, "7")) is False
    assert own(order(CEX, "8", mine)) is False                                         # another rail's order is never this rail's
    assert P.CloidOwnership(HL, host=HOST)(order(HL, "1", mine)) is False               # prefixes are opt-in (core loop only)


def test_cloid_ownership_known_ids_are_exact_membership(tmp_path):
    sent = tmp_path / "sent_cloids.jsonl"
    hx = "0x" + hashlib.sha256(b"x").hexdigest()[:32]
    sent.write_bytes(json.dumps({"c": hx.upper().replace("0X", "0x")}).encode() + b"\n{torn")
    journal = tmp_path / "journal.jsonl"
    journal.write_text("\n".join(json.dumps(r) for r in (
        {"k": "intent", "cloid": "apx-AbC123"}, {"k": "outcome", "cloid": "apx-outcome-only"}, {"k": "baseline"})) + "\n")
    assert P.jsonl_ids(sent, "c", legacy_unstamped_owned=True) == frozenset({hx})
    assert P.jsonl_ids(journal, "cloid", kind="intent", legacy_unstamped_owned=True) == frozenset({"apx-AbC123"})
    assert P.jsonl_ids(tmp_path / "absent.jsonl", "c") == frozenset()
    hl_own = P.CloidOwnership(HL, known_ids=lambda: P.jsonl_ids(sent, "c", legacy_unstamped_owned=True))
    cex_own = P.CloidOwnership(CEX, known_ids=lambda: P.jsonl_ids(journal, "cloid", kind="intent", legacy_unstamped_owned=True))
    assert hl_own(order(HL, "1", hx)) is True and hl_own(order(HL, "1", hx[:-1] + "f")) is False
    assert cex_own(order(CEX, "2", "apx-AbC123")) is True
    assert cex_own(order(CEX, "3", "apx-abc123")) is False                               # CEX ids are case-sensitive
    assert cex_own(order(CEX, "4", "apx-outcome-only")) is False and cex_own(order(CEX, "5", "apx-AbC12")) is False
    mt5 = P.CloidOwnership("MT5_GOLD_FX_BRIDGE", known_ids=lambda: ["apx0123456789abcdef01234"])
    assert mt5(order("MT5_GOLD_FX_BRIDGE", "6", comment="apx0123456789abcdef01234")) is True
    with pytest.raises(ValueError):
        P.CloidOwnership("")
    with pytest.raises(ValueError):
        P.CloidOwnership(HL, known_ids=["not-callable"])


def test_exch_stops_intents_are_this_machines_recorded_stops(tmp_path):
    mine = xs.stop_cloid("BTC", -1, 0.1, 90000.0, host=HOST)
    other = xs.stop_cloid("ETH", -1, 1.0, 3000.0, host="other-host")
    (tmp_path / xs.STATUS).write_text(json.dumps({"resting": {"BTC": {"cloid": mine.upper().replace("0X", "0x")},
                                                              "ETH": {"cloid": other}, "SOL": "junk"}}))
    assert P.exch_stops_intents(tmp_path, HOST) == (mine,)
    assert P.exch_stops_intents(tmp_path / "none", HOST) == () and P.exch_stops_intents(None) == ()
    (tmp_path / xs.STATUS).write_text("{torn")
    assert P.exch_stops_intents(tmp_path, HOST) == ()


def test_integration_fleet_reconciler_cancels_only_proven_orphans(tmp_path):
    from apex.live import mainnet
    from tests import test_wave60_b9_fleet_reconciler as B9
    calls = B9.Calls()
    exp, _ = B9._book()
    known = "0x" + hashlib.sha256(b"router").hexdigest()[:32]
    stop = xs.stop_cloid("BTC", -1, 0.1, 90000.0, host=HOST)
    (tmp_path / xs.STATUS).write_text(json.dumps({"resting": {"BTC": {"cloid": stop}}}))

    def cancel(o):
        calls.cancels.append(o.venue_order_id)
        return True

    def unreadable_journal():
        raise OSError("disk")

    raising = P.CloidOwnership(CEX, known_ids=unreadable_journal)
    rec = B9._reconciler(tmp_path, calls, overrides={
        HL: {"cancel": cancel, "owns": P.CloidOwnership(HL, known_ids=lambda: [known], hl_core_prefixes=True, host=HOST), "orders": [
            B9._order(HL, "1", cloid=known),                                            # recorded by the runner: cancelled
            B9._order(HL, "2", cloid=mainnet.order_cloid("p", "other-host")),           # another machine's: foreign, kept
            B9._order(HL, "3", cloid=stop, reduce_only=True),                           # this machine's stop, a resting intent
            B9._order(HL, "4", cloid="0x" + "e" * 32)]},                                # looks like an HL id, never recorded
        CEX: {"cancel": cancel, "owns": raising, "orders": [B9._order(CEX, "5", cloid="apx-x")]}})
    out = rec.reconcile_boot(exp, now_ms=B9.NOW, intents=P.exch_stops_intents(tmp_path, HOST))
    by = {f["detail"]["venue_order_id"]: f for f in out["findings"] if "venue_order_id" in f.get("detail", {})}
    assert calls.cancels == ["1"]
    assert by["1"]["kind"] == fr.ORPHAN_CANCELLED and by["3"]["kind"] == fr.RESTING_INTENT_KEPT
    assert by["2"]["kind"] == by["4"]["kind"] == fr.FOREIGN_ORDER and by["2"]["detail"]["code"] == "NOT_OURS"
    assert by["5"]["kind"] == fr.FOREIGN_ORDER and by["5"]["detail"]["code"] == "OWNS_ERROR:OSError"


# ===================================================================================================== live_ws_streams providers
class Fetch:
    def __init__(self, answers):
        self.answers, self.urls = answers, []

    def __call__(self, method, url, headers, body):
        assert method == "GET" and body is None
        self.urls.append(url)
        ans = self.answers(url)
        if isinstance(ans, Exception):
            raise ans
        return ans


class Clock:
    def __init__(self):
        self.t = 1_000

    def __call__(self):
        return self.t


OKX_SWAP = {"code": "0", "data": [
    {"instId": "BTC-USDT-SWAP", "ctVal": "0.01", "ctType": "linear", "state": "live"},
    {"instId": "BTC-USD-SWAP", "ctVal": "100", "ctType": "inverse", "state": "live"},
    {"instId": "ETH-USDT-SWAP", "ctVal": 0.1, "ctType": "linear"},                    # a float is never a contract size
    {"instId": "DOGE-USDT-SWAP", "ctVal": "0", "ctType": "linear"}]}
OKX_FUT = {"code": "0", "data": [{"instId": "BTC-USDT-261225", "ctVal": "0.01", "ctType": "linear"}]}


def okx_routes(url):
    return 200, json.dumps({"SWAP": OKX_SWAP, "FUTURES": OKX_FUT}[dict(parse_qsl(urlsplit(url).query))["instType"]])


def test_okx_ct_val_provider_and_parser_integration():
    off = P.OkxCtValProvider(fetcher=Fetch(okx_routes))
    assert off.ct_val("BTC-USDT-SWAP") is None and off.fetcher.urls == []               # allow_network False: no request
    clock = Clock()
    prov = P.OkxCtValProvider(fetcher=Fetch(okx_routes), allow_network=True, clock_ms=clock)
    assert prov.ct_val("BTC-USDT-SWAP") == D("0.01") and prov.ct_val("BTC-USDT-261225") == D("0.01")
    assert [prov.ct_val(i) for i in ("BTC-USD-SWAP", "ETH-USDT-SWAP", "DOGE-USDT-SWAP")] == [None, None, None]
    assert all(u.startswith(P.OKX_INSTRUMENTS_URL) for u in prov.fetcher.urls)
    n = len(prov.fetcher.urls)
    prov.ct_val("BTC-USD-SWAP")
    assert len(prov.fetcher.urls) == n                                                    # a miss refreshes at most once a minute
    parser = W.make_parser(W.OKX, ct_val=prov.ct_val_map(["BTC-USDT-SWAP", "BTC-USD-SWAP"]))
    frame = {"arg": {"channel": "orders", "instType": "SWAP"}, "data": [{"instId": "BTC-USDT-SWAP", "clOrdId": "apxabc", "ordId": "9",
                                                                           "state": "filled", "side": "buy", "accFillSz": "300",
                                                                           "fillSz": "300", "fillPx": "100000", "tradeId": "t1",
                                                                           "uTime": "1796342400000"}]}
    out = parser.parse(json.dumps(frame), 1_796_342_400_100)
    ev = [e for e in out.orders if e.cum_filled_qty is not None][0]
    assert ev.qty_unit == "base" and ev.cum_filled_qty == D("3.00")                       # 300 contracts x ctVal 0.01


@pytest.mark.parametrize("answer", [(500, ""), (200, json.dumps({"code": "50011", "data": []})), (200, "nope"), RuntimeError("dns"),
                                    (200, json.dumps({"code": "0", "data": [{"instId": "BTC-USDT-SWAP", "ctVal": "0.01",
                                                                             "ctType": "linear"}] * 2}))])
def test_okx_ct_val_provider_unknown_is_none(answer):
    prov = P.OkxCtValProvider(fetcher=Fetch(lambda url: answer), allow_network=True, clock_ms=Clock())
    assert prov.ct_val("BTC-USDT-SWAP") is None and prov.ct_val_map(["BTC-USDT-SWAP"]) == {}


def test_spec_cache_keeps_last_good_until_ttl_then_unknown():
    clock, state = Clock(), {"ok": True}
    prov = P.OkxCtValProvider(fetcher=Fetch(lambda url: okx_routes(url) if state["ok"] else (503, "")), allow_network=True,
                              clock_ms=clock, ttl_ms=10_000, miss_refresh_ms=1_000)
    assert prov.ct_val("BTC-USDT-SWAP") == D("0.01")
    state["ok"] = False
    clock.t += 9_000
    assert prov.ct_val("BTC-USDT-SWAP") == D("0.01")                                       # inside the TTL
    clock.t += 2_000
    assert prov.ct_val("BTC-USDT-SWAP") is None                                            # TTL over, refresh failed
    with pytest.raises(ValueError):
        P.OkxCtValProvider(inst_types=("OPTION",))
    with pytest.raises(ValueError):
        P.OkxCtValProvider(allow_network="yes")


DRB = {"jsonrpc": "2.0", "result": [{"instrument_name": "BTC-PERPETUAL", "contract_size": 10.0, "kind": "future"},
                                    {"instrument_name": "BTC-27MAR27", "contract_size": 10, "kind": "future"}]}
DRB_OPT = {"jsonrpc": "2.0", "result": [{"instrument_name": "BTC-27MAR27-90000-P", "contract_size": 1.0, "kind": "option"}]}


def test_deribit_contract_size_provider():
    def routes(url):
        q = dict(parse_qsl(urlsplit(url).query))
        assert q["expired"] == "false" and q["currency"] == "BTC"
        return 200, json.dumps(DRB if q["kind"] == "future" else DRB_OPT)
    prov = P.DeribitContractSizeProvider(fetcher=Fetch(routes), allow_network=True, currencies=("BTC",), clock_ms=Clock())
    got = prov.contract_size("BTC-PERPETUAL")
    assert got == D("10.0") and isinstance(got, D) and prov.contract_size("BTC-27MAR27") == D(10)
    assert prov.contract_size("BTC-27MAR27-90000-P") == D("1.0") and prov.contract_size("ETH-PERPETUAL") is None
    assert P.DeribitContractSizeProvider(fetcher=Fetch(routes)).contract_size("BTC-PERPETUAL") is None
    err = P.DeribitContractSizeProvider(fetcher=Fetch(lambda u: (200, json.dumps({"error": {"code": 1}}))), allow_network=True,
                                        clock_ms=Clock())
    assert err.contract_size("BTC-PERPETUAL") is None
    with pytest.raises(ValueError):
        P.DeribitContractSizeProvider(currencies="BTC")


def test_binance_listen_key_url_builds_the_stream_url_and_never_shows_the_key():
    key = "A" * 60
    seen = []

    def http(method, url, headers, body):
        seen.append((method, url, dict(headers)))
        return 200, json.dumps({"listenKey": key})
    src = P.BinanceListenKeyUrl(http, "my-api-key", allow_network=True)
    assert src() == "wss://fstream.binance.com/ws/" + key
    src.keepalive()
    assert [s[0] for s in seen] == ["POST", "PUT"] and seen[0][1] == P.BINANCE_FAPI_LISTEN_KEY_URL
    assert seen[0][2] == {"X-MBX-APIKEY": "my-api-key"}
    assert "my-api-key" not in repr(src) and key not in repr(src)
    cache = W.LiveVenueStateCache()
    runner = W.MainnetWsStreamRunner(cache, W.BINANCE, src)                              # the runner accepts it as its URL source
    assert runner._resolve_url().endswith(key) and runner.host == "fstream.binance.com"
    with pytest.raises(W.WsNetworkDisabled):
        P.BinanceListenKeyUrl(http, "k")()                                                # allow_network False
    with pytest.raises(W.WsNetworkDisabled):
        P.BinanceListenKeyUrl(None, "k", allow_network=True)()
    with pytest.raises(W.MalformedFrame):
        P.BinanceListenKeyUrl(lambda *a: (400, json.dumps({"code": -2015})), "k", allow_network=True)()
    with pytest.raises(ValueError):
        P.BinanceListenKeyUrl(lambda *a: (200, json.dumps({"listenKey": "short"})), "k", allow_network=True)()
    with pytest.raises(ValueError):
        P.BinanceListenKeyUrl(http, "k", market=W.SPOT)


# ===================================================================================================== HL carry bridge: spot held
def spot(*rows):
    return {"balances": [{"coin": c, "token": i, "hold": "0", "total": t} for i, (c, t) in enumerate(rows)]}


def test_hype_spot_held_frac_reader_is_exact_and_rounds_down():
    info = Info(spot(("USDC", "500"), ("HYPE", "10")))
    r = P.HypeSpotHeldFracReader(info, USER)
    assert r(D("30"), D("1000")) == D("0.3") and info.bodies[0] == {"type": "spotClearinghouseState", "user": USER}
    third = r(D("1"), D("30"))                                                             # 10 / 30: never rounded up past the spot
    assert third * 30 <= 10 and third > D("0.3333333333")
    assert P.HypeSpotHeldFracReader(Info(spot(("USDC", "5"))), USER)(D("30"), D("1000")) == D(0)


@pytest.mark.parametrize("answer,mid,cap", [
    (spot(("HYPE", "1"), ("HYPE", "2")), "30", "1000"), (spot(("HYPE", "-1")), "30", "1000"), (spot(("HYPE", "nan")), "30", "1000"),
    ({"balances": "x"}, "30", "1000"), ({}, "30", "1000"), (RuntimeError("down"), "30", "1000"), (spot(("HYPE", "1")), 30.0, "1000"),
    (spot(("HYPE", "1")), "0", "1000"), (spot(("HYPE", "1")), "30", "0"), (spot(("HYPE", "1")), None, "1000"),
])
def test_hype_spot_held_frac_unknown_is_none(answer, mid, cap):
    m = D(mid) if isinstance(mid, str) else mid
    c = D(cap) if isinstance(cap, str) else cap
    assert P.HypeSpotHeldFracReader(Info(answer), USER)(m, c) is None


def test_integration_carry_bridge_hedge_is_capped_by_the_read_spot():
    snap = br.TargetSnapshot(strategy_id=br.CARRY_STRATEGY_ID, state="FRESH", weights={"BTC": D("0.1")}, hedge_frac=D("0.5"))
    held = P.HypeSpotHeldFracReader(Info(spot(("HYPE", "10"))), USER)
    w, why = br.hedge_weights(snap, held(D("30"), D("1000")))
    assert why == "" and w["HYPE"] == D("-0.3") and w["BTC"] == D("0.1")                  # short = the 0.3 held, not the 0.5 wanted
    inputs = br.BridgeInputs(positions={}, quotes={}, equity_usd=D("1000"), capital_usd={br.CARRY_STRATEGY_ID: D("1000")},
                             spot_held_frac=P.HypeSpotHeldFracReader(Info(RuntimeError("down")), USER)(D("30"), D("1000")))
    w2, why2 = br.hedge_weights(snap, inputs.spot_held_frac)
    assert w2 is None and "unread" in why2                                                  # unread: the HYPE symbol holds


# ===================================================================================================== review fixes (PR #519)
def test_known_ids_never_claim_another_machines_tagged_ids(tmp_path):
    """A state/ copied from machine A holds A's ids; machine B's owns() must never claim them (else B cancels A's live order)."""
    from apex.live import mainnet
    a_order, b_order = mainnet.order_cloid("p1", "machine-A"), mainnet.order_cloid("p1", "machine-B")
    a_stop = xs.stop_cloid("BTC", -1, 0.1, 90000.0, host="machine-A")
    sent = tmp_path / "sent_cloids.jsonl"
    sent.write_text("\n".join(json.dumps({"c": c}) for c in (a_order, a_stop, b_order)) + "\n")
    assert mainnet.foreign_cloid(a_order, "machine-B") is True
    own_b = P.CloidOwnership(HL, host="machine-B", known_ids=lambda: P.jsonl_ids(sent, "c", legacy_unstamped_owned=True))
    assert own_b(order(HL, "1", a_order)) is False and own_b(order(HL, "2", a_stop)) is False
    assert own_b(order(HL, "3", b_order)) is True                                      # this machine's own recorded id still counts
    core_b = P.CloidOwnership(HL, host="machine-B", hl_core_prefixes=True, known_ids=lambda: P.jsonl_ids(sent, "c", legacy_unstamped_owned=True))
    assert core_b(order(HL, "1", a_order)) is False
    assert P.CloidOwnership(CEX, host="machine-B", known_ids=lambda: ["apx-AbC123"])(order(CEX, "4", "apx-AbC123")) is True


def test_core_prefixes_refuse_a_shared_host_id(monkeypatch):
    from apex.live import mainnet
    assert P.SHARED_HOST_IDS == tuple(mainnet.SHARED_HOST_IDS)
    with pytest.raises(ValueError, match="APEX_HOST_ID"):
        P.CloidOwnership(HL, hl_core_prefixes=True, host="apex-server")
    monkeypatch.setenv("APEX_HOST_ID", "apex-server")
    with pytest.raises(ValueError):
        P.CloidOwnership(HL, hl_core_prefixes=True)
    P.CloidOwnership(HL, known_ids=lambda: [])                                          # known_ids alone needs no unique host


def test_hl_reader_unknown_symbol_format_is_none_not_zero():
    r = P.HLPerpPositionReader(Info(ch(("BTC", "-0.25"))), USER)
    assert r("BTC/USDC:USDC") is None and r("btc") is None and r("SOL") == D(0) and r("kPEPE") == D(0)


def test_okx_ct_mult_other_than_one_is_not_mapped():
    doc = {"code": "0", "data": [{"instId": "X-USDT-SWAP", "ctVal": "10", "ctMult": "100", "ctType": "linear"},
                                 {"instId": "Y-USDT-SWAP", "ctVal": "10", "ctMult": "1", "ctType": "linear"}]}
    prov = P.OkxCtValProvider(fetcher=Fetch(lambda url: (200, json.dumps(doc))), allow_network=True, clock_ms=Clock())
    assert prov.ct_val("X-USDT-SWAP") is None and prov.ct_val("Y-USDT-SWAP") == D("10")


def test_binance_listen_key_client_exception_is_wrapped_without_detail():
    def http(method, url, headers, body):
        raise RuntimeError(f"boom {headers['X-MBX-APIKEY']}")
    with pytest.raises(W.MalformedFrame) as e:
        P.BinanceListenKeyUrl(http, "secret-key-123", allow_network=True)()
    assert "secret-key-123" not in repr(e.value) and e.value.__context__ is None and e.value.__cause__ is None
