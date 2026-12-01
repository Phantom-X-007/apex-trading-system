"""The pair executor's pure core and its production gate (docs/design/bn_hl_pair_executor.md): sizing, lead choice, legging, unwinds,
kill switches, caps, FX valuation, client ids, invariants. No network, no clock, no files except the gate's ARMED record."""
from __future__ import annotations

import base64
import json
import re
from dataclasses import replace
from decimal import Decimal as Dm
from pathlib import Path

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


def _owner_key():
    """An ephemeral owner key made for this test run only: nothing is committed, nothing is read from disk or the environment."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    k = Ed25519PrivateKey.generate()
    pub = k.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
    return k, pub


def _signed(tmp_path, key, **kw):
    rec = {"by": "owner", "at": "2026-11-26T00:00:00Z", "host": "tokyo-1", "stage": "ceiling", "cap_usdc": "20000", "pair_cap_usdc": "5000",
           **kw}
    signed = gate.sign_armed(rec, key)
    (tmp_path / "ARMED").write_text(json.dumps(signed))
    return signed


@pytest.fixture
def promoted(monkeypatch):
    """The owner's promotion, simulated for one test: the constant flipped and one owner key pinned. The runtime grant starts empty and
    is restored afterwards, so no other test inherits a production grant."""
    key, pub = _owner_key()
    monkeypatch.setattr(gate, "LIVE_ORDER_CAPABLE", True)
    monkeypatch.setattr(gate, "OWNER_ARMING_KEYS", (pub,))
    monkeypatch.setitem(gate._RUNTIME, "grant", None)
    return key


def _opted(**kw):
    return {**_prod_env(), gate.OPT_IN_ENV: gate.OPT_IN_VALUE, **kw}


def test_production_grant_once_promoted(tmp_path, promoted):
    """What the promotion would allow: a signed ARMED record AND the env opt-in give a capped grant; ARMED missing, unsigned, forged,
    stale, for another host, over its stage cap, or no opt-in, gives a reduce-only grant (reductions are never blocked)."""
    g = gate.production_grant(_opted(), tmp_path, WALL, True)
    assert g.reduce_only and "no ARMED" in g.why
    _signed(tmp_path, promoted)
    g = gate.production_grant(_opted(), tmp_path, WALL, True)
    assert not g.reduce_only and g.cap_usdc == Dm("20000") and g.pair_cap_usdc == Dm("5000") and g.stage == "ceiling"
    for bad in ({"host": "other"}, {"at": "2026-11-01T00:00:00Z"}, {"cap_usdc": "200000"}, {"pair_cap_usdc": "30000"},
                {"cap_usdc": "NaN"}, {"cap_usdc": "30001"}, {"stage": "pilot"}, {"stage": "uncapped"}):
        _signed(tmp_path, promoted, **bad)
        assert gate.production_grant(_opted(), tmp_path, WALL, True).reduce_only, bad
    _armed(tmp_path, stage="ceiling", sig="AAAA")                                         # the old unsigned shape: never armed
    assert gate.production_grant(_opted(), tmp_path, WALL, True).reduce_only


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


# ------------------------------------------------------------------------------------------------ the production gate, promoted (PR #5)
def test_disarmed_by_default_every_production_path_refuses(tmp_path, monkeypatch):
    """This build: even a signed ARMED record, the opt-in and a pinned owner key cannot open production. Every host, REST, WS API,
    market stream and HL socket stays testnet-only, and no grant is ever issued."""
    from apex.carry_exec import binance_spot as B
    from apex.carry_exec import ws_book_cache as W
    key, pub = _owner_key()
    monkeypatch.setattr(gate, "OWNER_ARMING_KEYS", (pub,))
    monkeypatch.setitem(gate._RUNTIME, "grant", None)
    _signed(tmp_path, key)
    assert gate.LIVE_ORDER_CAPABLE is False and gate.EXECUTION_MODE == "TESTNET_ONLY" and gate.OWNER_ARMING_KEYS == (pub,)
    with pytest.raises(gate.GateRefused, match="testnet-only"):
        gate.production_grant(_opted(), tmp_path, WALL, True)
    assert gate._RUNTIME["grant"] is None and not gate.production_open()
    assert not gate.bn_rest_allowed(gate.BN_PRODUCTION_REST) and not gate.bn_ws_allowed(gate.BN_PRODUCTION_WS_API)
    assert not gate.bn_stream_allowed(gate.BN_PRODUCTION_STREAM) and not gate.hl_ws_allowed(gate.HL_PRODUCTION_WS)
    assert not gate.hl_host_allowed(gate.HL_PRODUCTION_HOST)
    with pytest.raises(gate.GateRefused):
        B.BinanceWsApi(gate.BN_PRODUCTION_WS_API, connect=lambda url: pytest.fail("no production socket may open"))
    cache = W.BookCache()
    with pytest.raises(gate.GateRefused):
        W.BinanceBookFeed(gate.BN_PRODUCTION_STREAM, ["ETHUSDT"], cache, lambda: 0, connect=lambda url: pytest.fail("no socket"))
    with pytest.raises(gate.GateRefused):
        W.HlBookFeed(gate.HL_PRODUCTION_WS, ["ETH"], cache, lambda: 0, connect=lambda url: pytest.fail("no socket"))
    with pytest.raises(gate.GateRefused):
        W.build_feeds(gate.PRODUCTION, ["ETHUSDT"], ["ETH"], cache, lambda: 0, connect=lambda url: pytest.fail("no socket"))
    # the shipped source: the constant is False and no owner key is pinned, so no ARMED record verifies even in a promoted build
    text = Path(gate.__file__).read_text(encoding="utf-8")
    assert "\nLIVE_ORDER_CAPABLE = False\n" in text and "\nOWNER_ARMING_KEYS: Tuple[str, ...] = ()\n" in text


def test_the_gate_keeps_the_desk_caps():
    assert (gate.PILOT_CAP_USDC, gate.CEILING_CAP_USDC, gate.PRODUCTION_HARD_CAP_USDC) == (Dm("5000"), Dm("30000"), Dm("100000"))
    assert gate.STAGE_CAPS == {"pilot": Dm("5000"), "ceiling": Dm("30000")}
    assert all(c <= gate.PRODUCTION_HARD_CAP_USDC for c in gate.STAGE_CAPS.values())
    assert gate.MAX_VENUE_MARGIN_FRAC == Dm("0.80") and gate.HL_FUNDING_STOP_PER_H == Dm("0.004")
    assert CFG.max_venue_margin_frac == gate.MAX_VENUE_MARGIN_FRAC and CFG.hl_funding_stop_h == gate.HL_FUNDING_STOP_PER_H


def test_production_host_needs_a_grant_issued_in_this_process(tmp_path, promoted):
    """Promoted build: production hosts stay closed until production_grant() ran here. A reduce-only grant (no ARMED) opens them,
    because reductions and FLATTEN must always be able to reach the venue."""
    assert not gate.production_open() and not gate.bn_rest_allowed(gate.BN_PRODUCTION_REST)
    g = gate.production_grant(_prod_env(), tmp_path, WALL, True)
    assert g.reduce_only and gate.production_open()
    assert gate.bn_rest_allowed(gate.BN_PRODUCTION_REST) and gate.bn_ws_allowed(gate.BN_PRODUCTION_WS_API)
    assert gate.bn_stream_allowed(gate.BN_PRODUCTION_STREAM) and gate.hl_ws_allowed(gate.HL_PRODUCTION_WS)
    for bad in ("wss://stream.binance.com:9443/stream?streams=x", "wss://stream.binance.com.evil.io/stream", "ws://stream.binance.com/stream",
                "wss://api.hyperliquid.xyz/ws/extra", "wss://user@api.hyperliquid.xyz/ws", "wss://api.hyperliquid.xyz:8443/ws"):
        assert not gate.bn_stream_allowed(bad) and not gate.hl_ws_allowed(bad), bad
    gate.reset_runtime()
    assert not gate.production_open()


def test_armed_signature_binds_every_field_and_only_pinned_keys_verify(tmp_path, promoted):
    signed = _signed(tmp_path, promoted)
    gate.verify_armed_sig(signed, gate.OWNER_ARMING_KEYS)
    for k in gate.ARMED_FIELDS:
        tampered = {**signed, k: signed[k] + "0"}
        with pytest.raises(gate.GateRefused, match="does not verify"):
            gate.verify_armed_sig(tampered, gate.OWNER_ARMING_KEYS)
    other, other_pub = _owner_key()
    forged = gate.sign_armed(signed, other)
    with pytest.raises(gate.GateRefused, match="does not verify"):
        gate.verify_armed_sig(forged, gate.OWNER_ARMING_KEYS)
    gate.verify_armed_sig(forged, (other_pub,))
    with pytest.raises(gate.GateRefused, match="no owner arming key is pinned"):
        gate.verify_armed_sig(signed, ())
    with pytest.raises(gate.GateRefused, match="64 lowercase hex"):
        gate.verify_armed_sig(signed, ("ab",))
    for sig in ("", "not base64!", base64.b64encode(b"short").decode()):
        with pytest.raises(gate.GateRefused, match="sig"):
            gate.verify_armed_sig({**signed, "sig": sig}, gate.OWNER_ARMING_KEYS)
    assert gate.armed_payload(signed).startswith(gate.ARMED_DOMAIN)


def test_opt_in_must_be_the_exact_phrase_and_the_pilot_stage_caps_day_one(tmp_path, promoted):
    _signed(tmp_path, promoted, stage="pilot", cap_usdc="5000", pair_cap_usdc="1000")
    g = gate.production_grant(_opted(), tmp_path, WALL, True)
    assert not g.reduce_only and g.stage == "pilot" and g.cap_usdc == gate.PILOT_CAP_USDC
    for val in ("", "1", "true", "yes", gate.OPT_IN_VALUE.lower(), gate.OPT_IN_VALUE + "!"):
        g = gate.production_grant(_opted(**{gate.OPT_IN_ENV: val}), tmp_path, WALL, True)
        assert g.reduce_only and gate.OPT_IN_ENV in g.why, val
    _signed(tmp_path, promoted, stage="pilot", cap_usdc="5000.01", pair_cap_usdc="1000")
    assert gate.production_grant(_opted(), tmp_path, WALL, True).reduce_only
    rd = gate.production_readiness()
    assert rd["build_promoted"] is True and rd["owner_keys_pinned"] == 1 and rd["grant"]["reduce_only"] is True


def test_production_config_keeps_margin_cap_funding_stop_and_defense():
    from apex.carry_exec import executor as X
    g = gate.Grant(gate.PRODUCTION, "h", Dm("5000"), Dm("1000"), "", False, "", "pilot")
    base = E.Config(env=gate.PRODUCTION)
    X.check_caps(base, g)
    for bad, why in (({"max_venue_margin_frac": None}, "margin"), ({"max_venue_margin_frac": Dm("0.81")}, "margin"),
                     ({"hl_funding_stop_h": None}, "funding"), ({"hl_funding_stop_h": Dm("0.005")}, "funding"),
                     ({"liq_amber_sigma": Dm("3.5")}, "margin defense"), ({"liq_black_sigma": Dm("1")}, "margin defense"),
                     ({"liq_red_sigma": Dm("5")}, "margin defense")):
        with pytest.raises(gate.GateRefused, match=why):
            X.check_caps(replace(base, **bad), g)
    X.check_caps(replace(base, max_venue_margin_frac=Dm("0.5"), hl_funding_stop_h=Dm("0.002"), liq_amber_sigma=Dm("5")), g)
    X.check_caps(replace(CFG, max_venue_margin_frac=None, hl_funding_stop_h=None), None)       # testnet may turn them off


# ------------------------------------------------------------------------------------------------ HL funding stop (0.40 %/h)
def test_funding_stop_closes_a_paying_short_and_blocks_its_openings():
    held = {"ZRO": pair(spot="100", perp="-100")}
    for rate, stop in (("-0.004", True), ("-0.0041", True), ("-0.0039", False), ("0.004", False), ("0.05", False)):
        v = replace(view(), hl_funding_h=Dm(rate))
        assert (E.funding_stop(v, CFG) is not None) is stop, rate
        d = E.decide(held, market(v, free={"ZRO": "100"}), E.Flags(), CFG, {"ZRO": Dm("400")}, WALL)
        if stop:
            assert d.kind == E.SEND and d.new_clip.kind == E.CLOSE, rate
            assert any(e["event"] == "FUNDING_STOP" and e["coin"] == "ZRO" for e in d.events)
            assert (d.intent.venue, d.intent.side) in ((E.BN, E.SELL), (E.HL, E.BUY))
        else:
            assert not any(e.get("event") == "FUNDING_STOP" for e in d.events), rate
    v = replace(view(), hl_funding_h=Dm("-0.004"))
    d = E.decide(held, market(v, free={"ZRO": "100"}), E.Flags(), CFG, None, WALL)        # stale targets: the stop still closes
    assert d.kind == E.SEND and d.new_clip.kind == E.CLOSE
    d = E.decide({}, market(v), E.Flags(), CFG, {"ZRO": Dm("400")}, WALL)
    assert d.kind == E.IDLE                                                               # the stop sets the target to 0: nothing opens
    assert E.desired_qty(["ZRO"], {}, market(v), E.Flags(), CFG, {"ZRO": Dm("400")}) == {"ZRO": Dm(0)}
    assert any("0.40 %/h stop" in w for w in E.coin_open_reasons(E.Pair("ZRO"), v, market(v), CFG, WALL))
    off = replace(CFG, hl_funding_stop_h=None)
    assert E.decide({}, market(v), E.Flags(), off, {"ZRO": Dm("400")}, WALL).kind == E.SEND


def test_production_never_opens_without_a_funding_rate():
    prod = replace(CFG, env="production")
    mk = replace(market(view()), hl_margin_used=Dm("0"))
    d = E.decide({}, mk, E.Flags(), prod, {"ZRO": Dm("400")}, WALL)
    assert d.kind == E.IDLE and "HL funding rate unread" in d.reason
    mk = replace(mk, coins={"ZRO": replace(view(), hl_funding_h=Dm("0.0001"))})
    assert E.decide({}, mk, E.Flags(), prod, {"ZRO": Dm("400")}, WALL).kind == E.SEND
    assert E.decide({}, market(view()), E.Flags(), CFG, {"ZRO": Dm("400")}, WALL).kind == E.SEND   # testnet: no rate, no block


# ------------------------------------------------------------------------------------------------ per-venue margin cap (80 %, independent)
def test_venue_utilization_is_measured_per_venue():
    v = view()
    held = {"ZRO": pair(spot="100", perp="-100")}
    mk = replace(market(v, usdt="600", free={"ZRO": "100"}, av="1000", ntl="400"), hl_margin_used=Dm("200"))
    u = E.venue_utilization(held, mk)
    assert u[E.HL] == Dm("0.2")
    held_val = Dm("100") * v.bn.bids[0][0]
    assert u[E.BN] == held_val / (Dm("600") + held_val)
    assert E.venue_utilization(held, replace(mk, hl_margin_used=None))[E.HL] is None
    assert E.venue_utilization(held, replace(mk, coins={}))[E.BN] is None               # a held coin without a book is not valued


def test_margin_cap_blocks_openings_at_80_percent_on_either_venue():
    v = view()
    t = {"ZRO": Dm("400")}
    hl_full = replace(market(v, av="1000", ntl="2000"), hl_margin_used=Dm("800"))
    d = E.decide({}, hl_full, E.Flags(), CFG, t, WALL)
    assert d.kind == E.IDLE and "hyperliquid margin utilization 80.0 % at or above the 80.0 % cap" in d.reason
    assert E.decide({}, replace(hl_full, hl_margin_used=Dm("600")), E.Flags(), CFG, t, WALL).kind == E.SEND
    d = E.decide({}, replace(hl_full, hl_margin_used=Dm("799")), E.Flags(), CFG, t, WALL)      # under the cap, but no room for a clip
    assert d.kind == E.IDLE and "venue margin caps" in d.reason
    held = {"ZRO": pair(spot="100", perp="-100")}
    bn_full = market(v, usdt="90", free={"ZRO": "100"})                                 # ~400 USDT of coin, 90 USDT free: > 80 %
    d = E.decide(held, bn_full, E.Flags(), CFG, {"ZRO": Dm("800")}, WALL)
    assert d.kind == E.IDLE and "binance margin utilization" in d.reason
    prod = replace(CFG, env="production")
    v2 = replace(v, hl_funding_h=Dm("0"))
    d = E.decide({}, market(v2), E.Flags(), prod, t, WALL)                                  # HL margin unread: production fails closed
    assert d.kind == E.IDLE and "hyperliquid margin utilization unread" in d.reason


def test_margin_cap_sizes_the_opening_clip_on_both_venues():
    v = view(level_qty="5000")
    big = replace(CFG, clip_usdc=Dm("5000"), pair_cap_usdc=Dm("5000"), total_cap_usdc=Dm("5000"))
    d = E.decide({}, market(v, usdt="1000", av="100000"), E.Flags(), big, {"ZRO": Dm("5000")}, WALL)
    assert d.kind == E.SEND
    cost = d.intent.qty * E.bn_limit(v.bn, E.BUY, big.hedge_slip_bp, v.bn_rules.tick) * (1 + big.bn_fee_bp / E.BP)
    assert Dm("750") < cost <= Dm("800")                                                     # 20 % of the venue's 1000 USDT stays free
    hl_tight = replace(market(v, usdt="100000", av="1000", ntl="3500"), hl_margin_used=Dm("700"))   # 0.2 margin per notional
    d = E.decide({}, hl_tight, E.Flags(), big, {"ZRO": Dm("5000")}, WALL)
    assert d.kind == E.SEND
    added = d.intent.qty * v.hl.mid * Dm("0.2")
    assert Dm("90") < added <= Dm("100") and Dm("700") + added <= Dm("800")                  # never past 80 % of accountValue


def test_production_margin_room_uses_conservative_1x_bound_per_coin():
    """Opus 5.5 hardening: in production mode, clip sizing against the 80% HL margin ceiling uses a conservative 1x
    bound per coin (notional / equity) rather than account-average margin per notional, so a single low-leverage coin
    clip can never overshoot 80%."""
    assert E.margin_per_notional(Dm("700"), Dm("3500"), env="testnet") == Dm("0.2")
    assert E.margin_per_notional(Dm("700"), Dm("3500"), env="production") == Dm("1")
    v = replace(view(level_qty="5000"), hl_funding_h=Dm("0.0001"))
    prod_big = replace(CFG, env="production", clip_usdc=Dm("5000"), pair_cap_usdc=Dm("5000"), total_cap_usdc=Dm("5000"))
    # Equity 1000, margin used 700 (70%), ntl 3500 (avg 0.2x margin/notional). Remaining room under 80% = 100 USDC.
    hl_tight = replace(market(v, usdt="100000", av="1000", ntl="3500"), hl_margin_used=Dm("700"))
    d = E.decide({}, hl_tight, E.Flags(), prod_big, {"ZRO": Dm("5000")}, WALL)
    assert d.kind == E.SEND
    # Full 1x notional must fit inside the 100 USDC remaining headroom (never ~500 USDC as 0.2 avg would allow)
    notional_1x = d.intent.qty * v.hl.mid
    assert Dm("90") < notional_1x <= Dm("100")
    assert Dm("700") + notional_1x <= Dm("800")
    # With only 20 USDC remaining under 80% (< min_clip_usdc 30), production refuses to open even though 0.2 avg thinks 100 fits
    hl_almost_full = replace(hl_tight, hl_margin_used=Dm("780"))
    d2 = E.decide({}, hl_almost_full, E.Flags(), prod_big, {"ZRO": Dm("5000")}, WALL)
    assert d2.kind == E.IDLE and "venue margin caps" in d2.reason
