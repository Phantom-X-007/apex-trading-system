"""W62 A-1: an unknown outcome on one pair freezes only that pair. Every other pair keeps its risk-driven reductions (RED/BLACK margin
defense, FLATTEN, funding stop, leverage trim, the excess leg of an unhedged pair), each leading on the stuck venue; ordinary exits,
openings and anything that adds exposure still wait book-wide, and the pending pair itself is never sent another order before its
lookup lands (lookup first, never resend)."""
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


# ---- review round 2 (P1, P2, I2 by order direction)
def _eth_pending_hl() -> E.Pair:
    """ETH's HL hedge sell went UNKNOWN: the HL order path is the stuck one."""
    p = E.Pair("ETH", spot=D("1.1"), perp=D("-1"), seq=4)
    it = E.Intent("apx-eth-hl-unknown", E.HL, "ETH", "ETH", E.SELL, D("0.1"), D("3000"), None, D("30"), False, E.HEDGE, E.OPEN, 4, 0,
                  WALL)
    p.pending = {it.cloid: it}
    p.clip = E.Clip(4, E.OPEN, E.BN, D("0.1"), WALL)
    return p


def _thin(mk: E.Market, coin: str, venue: str) -> E.Market:
    """A thinner book on one venue, so the auto lead picks that venue (the less liquid leg)."""
    cv = mk.coins[coin]
    cv = replace(cv, bn=_book("100", qty="4")) if venue == E.BN else replace(cv, hl=_book("100", qty="4"))
    return replace(mk, coins={**mk.coins, coin: cv})


def test_an_ordinary_exit_waits_beside_an_unknown_lookup():
    """P9: SOL's target 1000 -> 300 is a plain exit, not risk. Beside ETH's unknown HL hedge it used to sell Binance spot first and then
    hedge into the stuck HL path, leaving SOL's short unhedged. It now waits for the lookup; a third coin's exit waits too."""
    mk = _thin(_market(), "SOL", E.BN)
    targets = {"ETH": D("3300"), "SOL": D("300")}
    free = E.decide({"SOL": E.Pair("SOL", spot=D("10"), perp=D("-10"))}, mk, E.Flags(), CFG, targets, WALL)
    assert free.kind == E.SEND and free.new_clip.kind == E.CLOSE                          # it would exit otherwise
    for eth in (_eth_pending_hl(), _eth_pending()):
        d = E.decide({"ETH": eth, "SOL": E.Pair("SOL", spot=D("10"), perp=D("-10"))}, mk, E.Flags(), CFG, targets, WALL)
        assert (d.kind, d.coin, d.intent) == (E.WAIT, "ETH", None) and "lookup first" in d.reason
    mk3 = replace(mk, coins={**mk.coins, "BTC": _cv("BTC", "50")})
    pairs = {"ETH": _eth_pending_hl(), "SOL": E.Pair("SOL", spot=D("10"), perp=D("-10")), "BTC": E.Pair("BTC", spot=D("10"), perp=D("-10"))}
    d = E.decide(pairs, mk3, E.Flags(), CFG, {**targets, "SOL": D("1000"), "BTC": D("100")}, WALL)
    assert d.kind == E.WAIT and d.intent is None
    # a leverage trim (HL leverage past lev_trim) is risk-driven: it still goes, leading on the stuck venue (HL)
    lev = replace(mk, hl_account_value=D("500"), hl_total_ntl=D("4000"))
    d = E.decide({"ETH": _eth_pending_hl(), "SOL": E.Pair("SOL", spot=D("10"), perp=D("-10"))}, lev, E.Flags(), CFG, TARGETS, WALL)
    assert (d.kind, d.coin, d.intent.venue, d.intent.side, d.intent.reduce_only) == (E.SEND, "SOL", E.HL, E.BUY, True)


def test_a_red_close_leads_on_the_venue_of_the_unknown_order():
    """RED on SOL beside an unknown: the close leads on the stuck venue, so if it sticks too SOL stays hedged; it never sells the
    hedge on the healthy venue first and then gets stuck buying back the short."""
    def sol() -> E.Pair:
        return E.Pair("SOL", spot=D("10"), perp=D("-10"))

    mk = _thin(_market(sol_liq="114"), "SOL", E.BN)                                      # auto lead would be Binance
    assert E.coin_margin_defense(sol(), mk.coins["SOL"], mk, CFG).state == E.DEFENSE_RED
    assert E.decide({"SOL": sol()}, mk, E.Flags(), CFG, TARGETS, WALL).intent.venue == E.BN
    pairs = {"ETH": _eth_pending_hl(), "SOL": sol()}
    d = E.decide(pairs, mk, E.Flags(), CFG, TARGETS, WALL)
    assert (d.kind, d.coin, d.intent.venue, d.intent.side, d.intent.reduce_only) == (E.SEND, "SOL", E.HL, E.BUY, True)
    E.apply_clip(pairs, d.new_clip, "SOL")
    E.apply_intent(pairs, d.intent)                                                       # stuck too: no outcome
    assert (pairs["SOL"].spot, pairs["SOL"].perp) == (D("10"), D("-10"))
    assert E.decide(pairs, mk, E.Flags(), CFG, TARGETS, WALL).kind == E.WAIT
    mk_hl = _thin(_market(sol_liq="114"), "SOL", E.HL)                                   # auto lead would be HL; Binance is stuck
    assert E.decide({"SOL": sol()}, mk_hl, E.Flags(), CFG, TARGETS, WALL).intent.venue == E.HL
    for fl in (E.Flags(), E.Flags(flatten=True)):
        d = E.decide({"ETH": _eth_pending(), "SOL": sol()}, mk_hl, fl, CFG, TARGETS, WALL)
        assert (d.kind, d.coin, d.intent.venue, d.intent.side) == (E.SEND, "SOL", E.BN, E.SELL)


def test_i2_counts_what_orders_do_not_the_clip_kind():
    """A REPAIR or CLOSE clip whose pending order is a Binance buy (a neutralize) adds exposure: beside ETH's unknown buy that is two
    adding pairs, an I2 breach. A reducing close beside it is no breach but is reported as a separate open-risk count."""
    mk = _market()
    buy = E.Intent("apx-sol", E.BN, "SOL", "SOLUSDT", E.BUY, D("2"), D("100"), D("100.5"), D("50"), False, E.UNWIND, E.REPAIR, 2, 0, WALL)
    for kind in (E.REPAIR, E.CLOSE):
        sol = E.Pair("SOL", spot=D("8"), perp=D("-10"), seq=2, clip=E.Clip(2, kind, E.BN, D("2"), WALL))
        it = replace(buy, kind=kind)
        sol.pending = {it.cloid: it}
        bad = [b for b in E.check_invariants({"ETH": _eth_pending(), "SOL": sol}, mk, CFG) if b.startswith("I2")]
        assert bad and "ETH, SOL" in bad[0], kind
    sell = E.Intent("apx-sol-s", E.BN, "SOL", "SOLUSDT", E.SELL, D("2"), D("100"), D("99.5"), D("50"), False, E.LEAD, E.CLOSE, 2, 0, WALL)
    closing = E.Pair("SOL", spot=D("10"), perp=D("-10"), seq=2, clip=E.Clip(2, E.CLOSE, E.BN, D("2"), WALL), pending={sell.cloid: sell})
    pairs = {"ETH": _eth_pending(), "SOL": closing}
    assert not [b for b in E.check_invariants(pairs, mk, CFG) if b.startswith("I2")]
    assert E.open_risk_report(pairs, mk, CFG) == {"count": 2, "coins": ["ETH", "SOL"], "adding": ["ETH"]}
    assert E.open_risk_report({"ETH": _eth_pending(), "SOL": E.Pair("SOL", spot=D("10"), perp=D("-10"))}, mk, CFG) is None
