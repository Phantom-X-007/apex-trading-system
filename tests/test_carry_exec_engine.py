"""The pair executor's pure core and its production gate (docs/design/bn_hl_pair_executor.md): sizing, lead choice, legging, unwinds,
kill switches, caps, FX valuation, client ids, invariants. No network, no clock, no files except the gate's ARMED record."""
from __future__ import annotations

import json
import re
from dataclasses import replace
from decimal import Decimal as Dm

import pytest

from apex.carry_exec import engine as E
from apex.carry_exec import gate
from apex.carry_exec import sim as S

NOW = 5_000_000
WALL = 1_795_654_800_000          # 2026-11-26 01:00 UTC


def view(coin="ZRO", mid="4.0", basis_bp="5", level_qty="50", bn_step="0.1", hl_step="0.1", recv=NOW, spread_bp="4", min_notional="5",
         hl_recv=None):
    c = S.CoinSim(mid=Dm(mid), basis_bp=Dm(basis_bp), level_qty=Dm(level_qty), bn_step=Dm(bn_step), hl_step=Dm(hl_step),
                  spread_bp=Dm(spread_bp), bn_min_notional=Dm(min_notional))
    m = S.SimMarket({coin: c})
    bb, ba = m.levels(c.mid, c, c.bn_tick)
    hb, ha = m.levels(m.hl_mid(coin), c, None)
    return E.CoinView(coin, f"{coin}USDT", coin, E.make_book(bb, ba, recv), E.make_book(hb, ha, hl_recv if hl_recv is not None else recv, WALL),
                      E.Rules(c.bn_step, c.bn_step, c.bn_min_notional, c.bn_tick), E.Rules(c.hl_step, c.hl_step, Dm(10)))


def market(*views, fx="1.0012", usdt="5000", free=None, av="5000", ntl="0", now=NOW, baseline=None, blockers=()):
    bal = {"USDT": Dm(usdt)}
    bal.update({k: Dm(v) for k, v in (free or {}).items()})
    return E.Market(now_ms=now, coins={v.coin: v for v in views}, fx=None if fx is None else Dm(fx), bn_free=bal,
                    bn_baseline={k: Dm(v) for k, v in (baseline or {}).items()}, hl_account_value=Dm(av), hl_total_ntl=Dm(ntl),
                    blockers=tuple(blockers))


CFG = E.Config()


def pair(coin="ZRO", spot="0", perp="0", **kw):
    return E.Pair(coin, spot=Dm(spot), perp=Dm(perp), **kw)


# ------------------------------------------------------------------------------------------------ ids, rounding, valuation
def test_client_ids_are_deterministic_and_fit_each_venue():
    a = E.client_id(E.BN, CFG, "ZRO", 7, E.HEDGE, 2)
    assert a == E.client_id(E.BN, CFG, "ZRO", 7, E.HEDGE, 2)
    assert re.fullmatch(r"^[\.A-Z:/a-z0-9_-]{1,36}$", a) and a.startswith("apx-")
    h = E.client_id(E.HL, CFG, "ZRO", 7, E.HEDGE, 2)
    assert re.fullmatch(r"^0x[0-9a-f]{32}$", h)
    ids = {E.client_id(v, CFG, c, s, r, n) for v in (E.BN, E.HL) for c in ("ZRO", "LDO") for s in (1, 2) for r in (E.LEAD, E.HEDGE, E.UNWIND)
           for n in (0, 1)}
    assert len(ids) == 2 * 2 * 2 * 3 * 2                                  # no two orders share an id
    assert E.client_id(E.BN, replace(CFG, env="production"), "ZRO", 7, E.HEDGE, 2) != a


def test_binance_limit_never_passes_its_band():
    v = view()
    buy = E.bn_limit(v.bn, E.BUY, Dm("10"), v.bn_rules.tick)
    sell = E.bn_limit(v.bn, E.SELL, Dm("10"), v.bn_rules.tick)
    assert buy <= v.bn.asks[0][0] * (1 + Dm("0.001")) and (buy / v.bn_rules.tick) % 1 == 0
    assert sell >= v.bn.bids[0][0] * (1 - Dm("0.001")) and (sell / v.bn_rules.tick) % 1 == 0


def test_fx_values_binance_legs_in_usdc_and_moves_the_clip_size():
    """docs/pending/hl_vs_cex_usdc_usdt_basis.md: a USDT leg is valued at bn_mid / USDCUSDT, so the same $ cap buys more coin when USDC
    is dearer, and the basis compares the HL perp with the USDC value."""
    v = view(mid="4.0", basis_bp="0")
    assert E.spot_value_usdc(Dm("100"), v, Dm("1.00122")) == Dm("100") * v.bn.mid / Dm("1.00122")
    par = E.decide({}, market(v, fx="1"), E.Flags(), replace(CFG, clip_usdc=Dm("400")), {"ZRO": Dm("400")}, WALL)
    dear = E.decide({}, market(v, fx="1.005"), E.Flags(), replace(CFG, clip_usdc=Dm("400")), {"ZRO": Dm("400")}, WALL)
    assert par.kind == dear.kind == E.SEND
    assert dear.intent.qty > par.intent.qty                              # 400 USDC is 402 USDT at 1.005
    rich = E.decide({}, market(v, fx="1.02"), E.Flags(), replace(CFG, clip_usdc=Dm("400")), {"ZRO": Dm("400")}, WALL)
    assert rich.kind == E.IDLE and "basis" in rich.reason                # the FX gap alone is 200 bp: past the 100 bp entry limit
    assert E.basis_bp(v, Dm("1.02")) == pytest.approx(Dm("200"), abs=Dm("1"))   # HL at the USDT number reads ~200 bp rich in USDC


def test_hedged_means_under_one_coarse_lot_or_dust():
    v = view(bn_step="0.01", hl_step="0.1")
    fx = Dm("1")
    assert E.is_hedged(pair(spot="10.05", perp="-10"), v, fx, CFG)       # 0.05 < one 0.1 lot
    assert E.is_hedged(pair(spot="14", perp="-10"), v, fx, CFG)          # 4 x $4 = $16 <= dust $20
    assert not E.is_hedged(pair(spot="16", perp="-10"), v, fx, CFG)      # $24 > dust
    with pytest.raises(E.DataError):
        E.coarse_lot(view(bn_step="0.3", hl_step="0.2"))                 # steps that do not nest are refused


def test_dust_must_cover_both_venues_minimums():
    v = view(min_notional="20")
    assert "dust_usdc" in E.dust_ok(v, Dm("1"), CFG)                     # 1.5 x $20 > $20 dust
    assert E.dust_ok(view(), Dm("1"), CFG) is None


# ------------------------------------------------------------------------------------------------ openings
def test_opening_clip_is_sized_by_every_cap():
    v = view()
    d = E.decide({}, market(v), E.Flags(), CFG, {"ZRO": Dm("800")}, WALL)
    assert d.kind == E.SEND and d.intent.role == E.LEAD and d.new_clip.kind == E.OPEN
    px = v.bn.mid / Dm("1.0012")
    assert d.intent.qty * px <= CFG.clip_usdc
    cfg = replace(CFG, pair_cap_usdc=Dm("100"), clip_usdc=Dm("100"))
    d = E.decide({}, market(v), E.Flags(), cfg, {"ZRO": Dm("800")}, WALL)
    assert d.intent.qty * px <= Dm("100")
    # the pair is at its cap: nothing more opens
    held = {"ZRO": pair(spot="25", perp="-25")}
    assert E.decide(held, market(v), E.Flags(), cfg, {"ZRO": Dm("800")}, WALL).kind == E.IDLE
    # total cap across pairs: targets over it are scaled down, so a pair above its share is trimmed first
    w = view("LDO")
    held = {"ZRO": pair(spot="190", perp="-190")}
    tot = replace(CFG, total_cap_usdc=Dm("800"))
    d = E.decide(held, market(v, w, free={"ZRO": "190"}), E.Flags(), tot, {"ZRO": Dm("760"), "LDO": Dm("800")}, WALL)
    assert d.coin == "ZRO" and d.new_clip.kind == E.CLOSE
    held = {"ZRO": pair(spot="95", perp="-95")}
    d = E.decide(held, market(v, w), E.Flags(), tot, {"ZRO": Dm("400"), "LDO": Dm("400")}, WALL)
    assert d.coin == "LDO" and (Dm("95") + d.intent.qty) * px <= Dm("800")


def test_max_pairs_and_usdt_and_leverage_bound_openings():
    v, w = view(), view("LDO")
    held = {"ZRO": pair(spot="100", perp="-100")}
    d = E.decide(held, market(v, w), E.Flags(), replace(CFG, max_pairs=1), {"ZRO": Dm("400"), "LDO": Dm("400")}, WALL)
    assert d.kind == E.IDLE and "max_pairs" in d.reason
    d = E.decide({}, market(v, usdt="60"), E.Flags(), CFG, {"ZRO": Dm("400")}, WALL)
    assert d.kind == E.SEND and d.intent.qty * d.intent.ref_px <= Dm("60")
    d = E.decide({}, market(v, av="100", ntl="440"), E.Flags(), CFG, {"ZRO": Dm("400")}, WALL)
    assert d.kind == E.IDLE                                              # 440 + a clip would pass 4.5x of $100


def test_less_liquid_leg_goes_first_and_a_tie_goes_to_hl():
    thin_hl = view()
    hb = tuple((p, q / 10) for p, q in thin_hl.hl.bids)
    thin_hl = replace(thin_hl, hl=replace(thin_hl.hl, bids=hb))
    d = E.decide({}, market(thin_hl), E.Flags(), replace(CFG, clip_usdc=Dm("40")), {"ZRO": Dm("400")}, WALL)
    assert d.intent.venue == E.HL and d.intent.side == E.SELL and not d.intent.reduce_only
    thin_bn = view()
    thin_bn = replace(thin_bn, bn=replace(thin_bn.bn, asks=tuple((p, q / 10) for p, q in thin_bn.bn.asks)))
    d = E.decide({}, market(thin_bn), E.Flags(), replace(CFG, clip_usdc=Dm("40")), {"ZRO": Dm("400")}, WALL)
    assert d.intent.venue == E.BN and d.intent.side == E.BUY
    d = E.decide({}, market(view()), E.Flags(), CFG, {"ZRO": Dm("400")}, WALL)
    assert d.intent.venue == E.HL


@pytest.mark.parametrize("why, mk_kw, flags, target", [
    ("halt", {}, E.Flags(halt=True), {"ZRO": Dm("400")}),
    ("reduce-only", {}, E.Flags(reduce_only=True), {"ZRO": Dm("400")}),
    ("stale targets", {}, E.Flags(), None),
    ("fx missing", {"fx": None}, E.Flags(), {"ZRO": Dm("400")}),
    ("reconcile", {"blockers": ("reconcile: ZRO",)}, E.Flags(), {"ZRO": Dm("400")}),
])
def test_what_blocks_openings(why, mk_kw, flags, target):
    d = E.decide({}, market(view(), **mk_kw), flags, CFG, target, WALL)
    assert d.kind != E.SEND, why


def test_stale_book_wide_spread_or_basis_block_one_coin():
    assert E.decide({}, market(view(recv=NOW - 10_000)), E.Flags(), CFG, {"ZRO": Dm("400")}, WALL).kind == E.IDLE
    assert E.decide({}, market(view(spread_bp="60")), E.Flags(), CFG, {"ZRO": Dm("400")}, WALL).kind == E.IDLE
    assert E.decide({}, market(view(basis_bp="300")), E.Flags(), CFG, {"ZRO": Dm("400")}, WALL).kind == E.IDLE
    off = replace(CFG, max_entry_abs_basis_bp=None)                       # the testnet config: unrelated books, check off
    assert E.decide({}, market(view(basis_bp="300")), E.Flags(), off, {"ZRO": Dm("400")}, WALL).kind == E.SEND


# ------------------------------------------------------------------------------------------------ reductions, kill switches
def test_flatten_closes_and_is_not_blocked_by_what_blocks_openings():
    held = {"ZRO": pair(spot="100", perp="-100")}
    mk = market(view(), free={"ZRO": "100"}, blockers=("reconcile: mismatch",), fx="1.0012")
    d = E.decide(held, mk, E.Flags(flatten=True, halt=True), CFG, None, WALL)
    assert d.kind == E.SEND and d.new_clip.kind == E.CLOSE
    assert (d.intent.venue, d.intent.side) in ((E.BN, E.SELL), (E.HL, E.BUY))
    if d.intent.venue == E.HL:
        assert d.intent.reduce_only


def test_flatten_closes_a_real_short_beside_a_dust_spot():
    """Found by the 300-seed sweep: dust spot ($15.8) beside a $26.8 short was left open because only the spot leg was looked at."""
    held = {"ZRO": pair(spot="3.95", perp="-6.7")}
    d = E.decide(held, market(view(), free={"ZRO": "3.95"}), E.Flags(flatten=True), CFG, None, WALL)
    assert d.kind == E.SEND and d.new_clip.kind == E.CLOSE
    assert (d.intent.venue, d.intent.side, d.intent.qty, d.intent.reduce_only) in ((E.HL, E.BUY, Dm("6.7"), True), (E.BN, E.SELL, Dm("3.9"), False))


def test_target_drop_closes_in_clips_and_whole_at_the_end():
    held = {"ZRO": pair(spot="100", perp="-100")}
    d = E.decide(held, market(view(), free={"ZRO": "100"}), E.Flags(), CFG, {"ZRO": Dm("0")}, WALL)
    assert d.kind == E.SEND and d.intent.qty <= Dm("50")
    small = {"ZRO": pair(spot="10", perp="-10")}
    d = E.decide(small, market(view(), free={"ZRO": "10"}), E.Flags(), CFG, {"ZRO": Dm("0")}, WALL)
    assert d.intent.qty == Dm("10")                                       # the whole remainder, not a dust tail


def test_spot_sells_never_exceed_what_the_book_bought_or_the_free_balance():
    held = {"ZRO": pair(spot="100", perp="-100")}
    d = E.decide(held, market(view(), free={"ZRO": "130"}, baseline={"ZRO": "100"}), E.Flags(flatten=True), replace(CFG, first_leg=E.BN), None, WALL)
    assert d.intent.venue == E.BN and d.intent.qty <= Dm("30")           # 100 of the 130 were there before: never ours to sell
    unread = replace(market(view()), bn_free=None)
    d = E.decide(held, unread, E.Flags(flatten=True), replace(CFG, first_leg=E.BN), None, WALL)
    assert d.kind == E.WAIT                                               # no balance read, no spot sell


# ------------------------------------------------------------------------------------------------ legging
def _in_clip(spot, perp, kind=E.OPEN, started=WALL, attempts=None):
    p = pair(spot=spot, perp=perp)
    p.clip = E.Clip(1, kind, E.HL, Dm("50"), started)
    p.seq = 1
    p.attempts = dict(attempts or {E.LEAD: 1})
    return {"ZRO": p}


def test_unknown_outcome_blocks_every_pair():
    p = pair(spot="0", perp="-50")
    it = E.Intent("0x" + "1" * 32, E.HL, "ZRO", "ZRO", E.SELL, Dm("50"), Dm("4"), None, Dm("10"), False, E.LEAD, E.OPEN, 1, 0, WALL)
    p.pending = {it.cloid: it}
    d = E.decide({"ZRO": p}, market(view(), view("LDO")), E.Flags(), CFG, {"ZRO": Dm("400"), "LDO": Dm("400")}, WALL)
    assert d.kind == E.WAIT and "lookup first" in d.reason


def test_open_clip_in_time_completes_on_the_other_leg():
    d = E.decide(_in_clip("0", "-50"), market(view()), E.Flags(), CFG, {"ZRO": Dm("400")}, WALL + 1000)
    assert d.kind == E.SEND and (d.intent.venue, d.intent.side, d.intent.qty) == (E.BN, E.BUY, Dm("50"))
    assert d.intent.role == E.HEDGE and d.intent.slip_bp == CFG.hedge_slip_bp and d.new_clip is None


def test_partial_hedge_sends_only_the_remainder_under_a_new_attempt():
    pairs = _in_clip("30", "-50", attempts={E.LEAD: 1, E.HEDGE: 1})
    d = E.decide(pairs, market(view()), E.Flags(), CFG, {"ZRO": Dm("400")}, WALL + 1000)
    assert d.intent.qty == Dm("20") and d.intent.attempt == 1
    assert d.intent.cloid != E.client_id(E.BN, CFG, "ZRO", 1, E.HEDGE, 0)


def test_past_the_legging_window_the_pair_breaks_and_the_lead_is_unwound():
    pairs = _in_clip("0", "-50")
    d = E.decide(pairs, market(view()), E.Flags(), CFG, {"ZRO": Dm("400")}, WALL + CFG.max_legging_ms + 1)
    assert any(e["event"] == "BROKEN" for e in d.events)
    assert (d.intent.venue, d.intent.side, d.intent.reduce_only, d.intent.role) == (E.HL, E.BUY, True, E.UNWIND)
    assert d.intent.slip_bp == CFG.unwind_slip_bp


def test_hedge_refused_too_often_breaks_the_pair():
    pairs = _in_clip("50", "0", attempts={E.LEAD: 1, E.HEDGE: CFG.max_hedge_attempts})
    d = E.decide(pairs, market(view(), free={"ZRO": "50"}), E.Flags(), CFG, {"ZRO": Dm("400")}, WALL + 1000)
    assert any(e["event"] == "BROKEN" for e in d.events)
    assert (d.intent.venue, d.intent.side) == (E.BN, E.SELL)            # sell the spot the lead bought


def test_halt_mid_clip_unwinds_instead_of_completing():
    d = E.decide(_in_clip("50", "0"), market(view(), free={"ZRO": "50"}), E.Flags(halt=True), CFG, {"ZRO": Dm("400")}, WALL + 1000)
    assert (d.intent.venue, d.intent.side, d.intent.role) == (E.BN, E.SELL, E.UNWIND)


def test_unwind_falls_back_to_neutralising_on_the_other_venue():
    stale_bn = view()
    stale_bn = replace(stale_bn, bn=replace(stale_bn.bn, recv_ms=NOW - 60_000))
    pairs = _in_clip("50", "0")
    pairs["ZRO"].broken = True
    d = E.decide(pairs, market(stale_bn, free={"ZRO": "50"}), E.Flags(), CFG, {"ZRO": Dm("400")}, WALL + 1000)
    assert (d.intent.venue, d.intent.side, d.intent.reduce_only) == (E.HL, E.SELL, False)
    assert any(e["event"] == "NEUTRALIZE_FALLBACK" for e in d.events)
    d = E.decide(pairs, market(stale_bn, free={"ZRO": "50"}), E.Flags(), replace(CFG, allow_neutralize=False), {"ZRO": Dm("400")}, WALL + 1000)
    assert d.kind == E.WAIT


def test_an_imbalance_with_no_clip_opens_a_repair_clip_that_reduces():
    d = E.decide({"ZRO": pair(spot="94", perp="-100")}, market(view()), E.Flags(), CFG, {"ZRO": Dm("400")}, WALL)
    assert d.new_clip.kind == E.REPAIR and (d.intent.venue, d.intent.side, d.intent.reduce_only) == (E.HL, E.BUY, True)


def test_perp_orders_are_short_only():
    for st in [("0", "-50"), ("50", "0"), ("100", "-100")]:
        d = E.decide(_in_clip(*st), market(view(), free={"ZRO": st[0]}), E.Flags(flatten=True), CFG, None, WALL + 1000)
        if d.kind == E.SEND and d.intent.venue == E.HL:
            assert d.intent.reduce_only == (d.intent.side == E.BUY)


# ------------------------------------------------------------------------------------------------ apply and invariants
def test_apply_outcome_books_net_base_and_lead_cooldown():
    pairs = {}
    it = E.Intent("apx-" + "1" * 32, E.BN, "ZRO", "ZROUSDT", E.BUY, Dm("50"), Dm("4"), Dm("4.01"), Dm("10"), False, E.LEAD, E.OPEN, 1, 0, WALL)
    E.apply_intent(pairs, it)
    E.apply_outcome(pairs, it, E.Outcome(E.DONE, filled=Dm("50"), base_delta=Dm("49.95")), WALL, CFG)
    assert pairs["ZRO"].spot == Dm("49.95") and not pairs["ZRO"].pending
    for k in range(CFG.lead_fail_limit):
        it2 = replace(it, cloid=f"apx-{k:032d}")
        E.apply_intent(pairs, it2)
        E.apply_outcome(pairs, it2, E.Outcome(E.DONE), WALL, CFG)
    assert pairs["ZRO"].cooldown_until_wall_ms == WALL + CFG.lead_cooldown_ms
    E.apply_outcome(pairs, it, E.Outcome(E.UNKNOWN), WALL, CFG)            # unknown changes nothing


def test_invariants_flag_each_breach():
    mk = market(view(), view("LDO"))
    assert E.check_invariants({"ZRO": pair(spot="100", perp="-100")}, mk, CFG) == []
    assert any(b.startswith("I3") for b in E.check_invariants({"ZRO": pair(spot="-1")}, mk, CFG))
    assert any(b.startswith("I4") for b in E.check_invariants({"ZRO": pair(perp="1")}, mk, CFG))
    assert any(b.startswith("I1") for b in E.check_invariants({"ZRO": pair(spot="100")}, mk, CFG))
    two = _in_clip("50", "0")
    two.update(_in_clip("50", "0"))
    two["LDO"] = replace(two.pop("ZRO"), coin="LDO")
    two.update(_in_clip("50", "0"))
    assert any(b.startswith("I2") for b in E.check_invariants(two, mk, CFG))


def test_status_labels():
    v = view()
    mk = market(v)
    assert E.status_of(pair(), Dm("0"), v, mk.fx, CFG) == E.FLAT
    assert E.status_of(pair(), Dm("100"), v, mk.fx, CFG) == E.ENTERING
    assert E.status_of(pair(spot="100", perp="-100"), Dm("100"), v, mk.fx, CFG) == E.HELD
    assert E.status_of(pair(spot="100", perp="-100"), Dm("0"), v, mk.fx, CFG) == E.EXITING
    assert E.status_of(pair(spot="100", perp="-100"), Dm("50"), v, mk.fx, CFG) == E.REBALANCING
    b = pair(spot="50")
    b.broken = True
    assert E.status_of(b, Dm("100"), v, mk.fx, CFG) == E.BROKEN


def test_config_round_trips_and_refuses_unknown_keys():
    c = E.Config.from_json({"clip_usdc": "150", "max_entry_abs_basis_bp": None, "max_pairs": 2})
    assert c.clip_usdc == Dm("150") and c.max_entry_abs_basis_bp is None and c.max_pairs == 2
    assert E.Config.from_json(c.to_json()) == c
    with pytest.raises(ValueError):
        E.Config.from_json({"clip_usd": "150"})
    with pytest.raises(ValueError):
        E.Config.from_json({"max_pairs": "2"})


def test_same_inputs_same_order():
    a = E.decide({}, market(view()), E.Flags(), CFG, {"ZRO": Dm("400")}, WALL)
    b = E.decide({}, market(view()), E.Flags(), CFG, {"ZRO": Dm("400")}, WALL)
    assert a == b


# ------------------------------------------------------------------------------------------------ the gate
def test_this_build_cannot_reach_production():
    assert gate.LIVE_ORDER_CAPABLE is False and not gate.production_open()
    assert gate.bn_rest_allowed(gate.BN_TESTNET_REST)
    for bad in (gate.BN_PRODUCTION_REST, "https://testnet.binance.vision.evil.com", "http://testnet.binance.vision",
                "https://testnet.binance.vision/api", "https://user@testnet.binance.vision", "https://api.binance.us"):
        assert not gate.bn_rest_allowed(bad), bad
    assert gate.bn_ws_allowed(gate.BN_TESTNET_WS_API) and not gate.bn_ws_allowed(gate.BN_PRODUCTION_WS_API)
    assert gate.hl_host_allowed(gate.HL_TESTNET_HOST) and not gate.hl_host_allowed(gate.HL_PRODUCTION_HOST)


def _prod_env():
    k = gate.ENV_KEYS[gate.PRODUCTION]
    return {k["bn_key"]: "k", k["bn_ed25519"]: "/x.pem", k["hl_address"]: "0xabc", k["hl_key"]: "x", "APEX_HOST_ID": "tokyo-1"}


def _armed(tmp_path, **kw):
    rec = {"by": "owner", "at": "2026-11-26T00:00:00Z", "host": "tokyo-1", "cap_usdc": "20000", "pair_cap_usdc": "5000", **kw}
    (tmp_path / "ARMED").write_text(json.dumps(rec))


def test_production_grant_checks_in_order_and_refuses_in_this_build(tmp_path):
    with pytest.raises(gate.GateRefused, match="--production"):
        gate.production_grant(_prod_env(), tmp_path, WALL, False)
    with pytest.raises(gate.GateRefused, match="proxy"):
        gate.production_grant({**_prod_env(), "HTTPS_PROXY": "http://p"}, tmp_path, WALL, True)
    with pytest.raises(gate.GateRefused, match="APEX_HOST_ID"):
        gate.production_grant({k: v for k, v in _prod_env().items() if k != "APEX_HOST_ID"}, tmp_path, WALL, True)
    with pytest.raises(gate.GateRefused, match="APEX_PAIR_HL_AGENT_KEY"):
        gate.production_grant({k: v for k, v in _prod_env().items() if k != "APEX_PAIR_HL_AGENT_KEY"}, tmp_path, WALL, True)
    _armed(tmp_path)
    with pytest.raises(gate.GateRefused, match="testnet-only"):
        gate.production_grant(_prod_env(), tmp_path, WALL, True)


def test_production_grant_once_promoted(tmp_path, monkeypatch):
    """What the promotion would allow: ARMED valid gives a capped grant; ARMED missing, stale, for another host or over the hard cap
    gives a reduce-only grant (reductions are never blocked)."""
    monkeypatch.setattr(gate, "LIVE_ORDER_CAPABLE", True)
    g = gate.production_grant(_prod_env(), tmp_path, WALL, True)
    assert g.reduce_only and "no ARMED" in g.why
    _armed(tmp_path)
    g = gate.production_grant(_prod_env(), tmp_path, WALL, True)
    assert not g.reduce_only and g.cap_usdc == Dm("20000") and g.pair_cap_usdc == Dm("5000")
    for bad in ({"host": "other"}, {"at": "2026-11-01T00:00:00Z"}, {"cap_usdc": "200000"}, {"pair_cap_usdc": "30000"},
                {"cap_usdc": "NaN"}):
        _armed(tmp_path, **bad)
        assert gate.production_grant(_prod_env(), tmp_path, WALL, True).reduce_only, bad


def test_testnet_check_needs_its_own_keys_and_no_proxy():
    k = gate.ENV_KEYS[gate.TESTNET]
    env = {k["bn_key"]: "a", k["bn_secret"]: "b", k["hl_address"]: "0x1", k["hl_key"]: "c"}
    gate.testnet_check(env)
    with pytest.raises(gate.GateRefused, match="APEX_BN_TESTNET_API_SECRET"):
        gate.testnet_check({**env, k["bn_secret"]: ""})
    with pytest.raises(gate.GateRefused, match="proxy"):
        gate.testnet_check({**env, "ALL_PROXY": "socks5://x"})
    prod = gate.ENV_KEYS[gate.PRODUCTION]
    assert not set(prod.values()) & set(k.values())                       # a testnet run can never pick up production keys
