"""W62 A-1: an unknown outcome on one pair freezes only that pair. Every other pair keeps its risk reductions (BLACK margin defense,
FLATTEN, funding stop, the excess leg of an unhedged pair); openings and anything that adds exposure still wait book-wide, and the
pending pair itself is never sent another order before its lookup lands (lookup first, never resend)."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

from apex.carry_exec import engine as E

D = Decimal
WALL = 10_500


def _book(mid: str, recv_ms: int = 10_000, qty: str = "100") -> E.Book:
    m = D(mid)
    return E.make_book([(m * D("0.9995"), D(qty))], [(m * D("1.0005"), D(qty))], recv_ms, recv_ms)


def _rules() -> E.Rules:
    return E.Rules(step=D("0.1"), min_qty=D("0.1"), min_notional=D("10"), tick=D("0.01"))


def _cv(coin: str, mid: str, liq: str | None = None, funding_h: str | None = None) -> E.CoinView:
    return E.CoinView(coin=coin, bn_symbol=f"{coin}USDT", bn_base=coin, bn=_book(mid), hl=_book(mid), bn_rules=_rules(),
                      hl_rules=_rules(), hl_liq_px=None if liq is None else D(liq), daily_sigma=D("0.05"),
                      hl_funding_h=None if funding_h is None else D(funding_h))


def _market(sol_liq: str | None = None, sol_funding: str | None = None) -> E.Market:
    return E.Market(now_ms=10_500, coins={"ETH": _cv("ETH", "3000"), "SOL": _cv("SOL", "100", sol_liq, sol_funding)}, fx=D("1.0"),
                    bn_free={"USDT": D("10000"), "SOL": D("10"), "ETH": D("1")}, hl_account_value=D("5000"), hl_total_ntl=D("4000"),
                    venue_ok={E.BN: True, E.HL: True}, hl_margin_used=D("400"))


def _eth_pending() -> E.Pair:
    """ETH holds a hedged 1/-1 pair plus a Binance buy whose answer never came (a 418 ban / outage): its outcome is UNKNOWN."""
    p = E.Pair("ETH", spot=D("1"), perp=D("-1"), seq=3)
    it = E.Intent("apx-eth-unknown", E.BN, "ETH", "ETHUSDT", E.BUY, D("0.1"), D("3001.5"), D("3004.5"), D("10"), False, E.LEAD,
                  E.OPEN, 4, 0, WALL)
    p.pending = {it.cloid: it}
    p.clip = E.Clip(4, E.OPEN, E.BN, D("0.1"), WALL)
    return p


def _book_pairs(eth_pending: bool = True) -> dict:
    eth = _eth_pending() if eth_pending else E.Pair("ETH", spot=D("1"), perp=D("-1"), seq=3)
    return {"ETH": eth, "SOL": E.Pair("SOL", spot=D("10"), perp=D("-10"))}


CFG = E.Config(clip_usdc=D("300"))
TARGETS = {"ETH": D("3000"), "SOL": D("1000")}


def test_black_on_another_pair_is_not_frozen_by_an_unknown_binance_buy():
    """The audit probe: ETH unknown Binance buy + SOL 0.5 % from its HL liquidation (BLACK). The old book-wide WAIT answered
    `WAIT ETH unknown outcome` and left SOL to be liquidated; now SOL's HL short is reduced first, reduce-only."""
    mk = _market(sol_liq="100.5")
    assert E.coin_margin_defense(_book_pairs()["SOL"], mk.coins["SOL"], mk, CFG).state == E.DEFENSE_BLACK
    free = E.decide({"SOL": _book_pairs()["SOL"]}, mk, E.Flags(), CFG, TARGETS, WALL)
    d = E.decide(_book_pairs(), mk, E.Flags(), CFG, TARGETS, WALL)
    assert (free.kind, free.coin, free.intent.venue, free.intent.side) == (E.SEND, "SOL", E.HL, E.BUY)
    assert (d.kind, d.coin, d.intent.venue, d.intent.side) == (E.SEND, "SOL", E.HL, E.BUY)
    assert d.intent.reduce_only is True and d.intent == free.intent
    assert any(ev.get("event") == "MARGIN_DEFENSE_BLACK" for ev in d.events)


def test_flatten_reduces_every_other_pair_while_one_lookup_stays_unknown():
    d = E.decide(_book_pairs(), _market(), E.Flags(flatten=True), CFG, TARGETS, WALL)
    assert d.kind == E.SEND and d.coin == "SOL"
    assert (d.intent.venue, d.intent.side) in ((E.BN, E.SELL), (E.HL, E.BUY))      # only ever a reduction


def test_funding_stop_close_on_another_pair_proceeds():
    d = E.decide(_book_pairs(), _market(sol_funding="-0.01"), E.Flags(), CFG, TARGETS, WALL)
    assert d.kind == E.SEND and d.coin == "SOL"
    assert (d.intent.venue, d.intent.side) in ((E.BN, E.SELL), (E.HL, E.BUY))
    assert any(ev.get("event") == "FUNDING_STOP" for ev in d.events)


def test_the_pending_pair_itself_is_never_sent_another_order():
    """FLATTEN wants ETH closed too, but its outcome is unknown: nothing goes on ETH until the lookup lands; once every other pair is
    flat the book waits on the lookup."""
    pairs = {"ETH": _eth_pending(), "SOL": E.Pair("SOL")}
    d = E.decide(pairs, _market(), E.Flags(flatten=True), CFG, TARGETS, WALL)
    assert d.kind == E.WAIT and d.coin == "ETH" and "lookup first" in d.reason
    d = E.decide(pairs, _market(sol_liq="100.5"), E.Flags(), CFG, TARGETS, WALL)
    assert d.kind == E.WAIT and d.coin == "ETH" and d.intent is None


def test_openings_still_wait_book_wide_on_an_unknown_outcome():
    pairs = {"ETH": _eth_pending(), "SOL": E.Pair("SOL")}
    d = E.decide(pairs, _market(), E.Flags(), CFG, TARGETS, WALL)
    assert d.kind == E.WAIT and "lookup first" in d.reason
    assert E.decide({"SOL": E.Pair("SOL")}, _market(), E.Flags(), CFG, TARGETS, WALL).kind == E.SEND      # it would open otherwise


def test_an_unhedged_other_pair_only_reduces_its_excess_while_a_lookup_is_unknown():
    """SOL's open clip landed its Binance lead (spot excess). Normally the hedge completes with an HL sell (more short); with ETH
    unknown nothing adds exposure, so the excess spot is sold back instead."""
    sol = E.Pair("SOL", spot=D("12"), perp=D("-10"), seq=1, clip=E.Clip(1, E.OPEN, E.BN, D("2"), WALL), attempts={E.LEAD: 1})
    free = E.decide({"ETH": E.Pair("ETH", spot=D("1"), perp=D("-1")), "SOL": replace(sol)}, _market(), E.Flags(), CFG, TARGETS, WALL)
    assert (free.kind, free.coin, free.intent.venue, free.intent.side) == (E.SEND, "SOL", E.HL, E.SELL)
    d = E.decide({"ETH": _eth_pending(), "SOL": sol}, _market(), E.Flags(), CFG, TARGETS, WALL)
    assert (d.kind, d.coin, d.intent.venue, d.intent.side, d.intent.qty) == (E.SEND, "SOL", E.BN, E.SELL, D("2"))
    perp_excess = E.Pair("SOL", spot=D("8"), perp=D("-10"), seq=1, clip=E.Clip(1, E.OPEN, E.HL, D("2"), WALL), attempts={E.LEAD: 1})
    d = E.decide({"ETH": _eth_pending(), "SOL": perp_excess}, _market(), E.Flags(), CFG, TARGETS, WALL)
    assert (d.kind, d.intent.venue, d.intent.side, d.intent.reduce_only) == (E.SEND, E.HL, E.BUY, True)


def test_close_clip_then_its_rehedge_both_go_while_the_lookup_is_unknown():
    """The whole BLACK close of SOL runs through: the HL buy, then (spot now in excess) the Binance spot sell, never an ETH order."""
    pairs = _book_pairs()
    mk = _market(sol_liq="100.5")
    d = E.decide(pairs, mk, E.Flags(), CFG, TARGETS, WALL)
    E.apply_clip(pairs, d.new_clip, d.coin)
    E.apply_intent(pairs, d.intent)
    E.apply_outcome(pairs, d.intent, E.Outcome(E.DONE, filled=d.intent.qty, avg_px=D("100")), WALL, CFG)
    d2 = E.decide(pairs, mk, E.Flags(), CFG, TARGETS, WALL)
    assert (d2.kind, d2.coin, d2.intent.venue, d2.intent.side) == (E.SEND, "SOL", E.BN, E.SELL)
    assert pairs["ETH"].pending                                                            # ETH still waits on its lookup


def test_i2_allows_a_reduction_clip_beside_an_unknown_but_never_two_openings():
    mk = _market(sol_liq="100.5")
    closing = E.Pair("SOL", spot=D("10"), perp=D("-7"), seq=1, clip=E.Clip(1, E.CLOSE, E.HL, D("3"), WALL), attempts={E.LEAD: 1})
    assert not [b for b in E.check_invariants({"ETH": _eth_pending(), "SOL": closing}, mk, CFG) if b.startswith("I2")]
    opening = E.Pair("SOL", spot=D("12"), perp=D("-10"), seq=1, clip=E.Clip(1, E.OPEN, E.BN, D("2"), WALL), attempts={E.LEAD: 1})
    assert [b for b in E.check_invariants({"ETH": _eth_pending(), "SOL": opening}, mk, CFG) if b.startswith("I2")]
