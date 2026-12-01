"""Tests for the 4-state pre-liquidation margin defense ladder in apex/carry_exec/."""
from __future__ import annotations

from decimal import Decimal

import pytest

from apex.carry_exec import engine as E
from apex.carry_exec import executor as EX
from apex.carry_exec import hl_perp as H
from apex.carry_exec import sim as S

D = Decimal


def _book(mid: str, recv_ms: int = 10_000, qty: str = "100") -> E.Book:
    m = D(mid)
    return E.make_book([(m * D("0.9995"), D(qty))], [(m * D("1.0005"), D(qty))], recv_ms, recv_ms)


def _rules() -> E.Rules:
    return E.Rules(step=D("0.1"), min_qty=D("0.1"), min_notional=D("10"), tick=D("0.01"))


def _market(
    *,
    mid: str = "100",
    hl_liq_px: str | None = None,
    daily_sigma: str | None = "0.05",
    now_ms: int = 10_500,
    hl_recv_ms: int = 10_000,
    bn_ok: bool = True,
    hl_ok: bool = True,
) -> E.Market:
    cv = E.CoinView(
        coin="SOL",
        bn_symbol="SOLUSDT",
        bn_base="SOL",
        bn=_book(mid, recv_ms=10_000),
        hl=_book(mid, recv_ms=hl_recv_ms),
        bn_rules=_rules(),
        hl_rules=_rules(),
        hl_liq_px=None if hl_liq_px is None else D(hl_liq_px),
        daily_sigma=None if daily_sigma is None else D(daily_sigma),
    )
    return E.Market(
        now_ms=now_ms,
        coins={"SOL": cv},
        fx=D("1.0"),
        bn_free={"USDT": D("10000"), "SOL": D("10")},
        hl_account_value=D("5000"),
        hl_total_ntl=D("1000"),
        venue_ok={E.BN: bn_ok, E.HL: hl_ok},
    )


def test_margin_defense_state_thresholds_are_exact_decimal():
    cfg = E.Config()  # amber=4s, red=3s, black=2s
    p = E.Pair("SOL", spot=D("10"), perp=D("-10"))

    # sigma=0.05 -> 4s = +20% (120), 3s = +15% (115), 2s = +10% (110)
    assert E.coin_margin_defense(p, _market(hl_liq_px="125").coins["SOL"], _market(hl_liq_px="125"), cfg).state == E.DEFENSE_GREEN
    assert E.coin_margin_defense(p, _market(hl_liq_px="117").coins["SOL"], _market(hl_liq_px="117"), cfg).state == E.DEFENSE_AMBER
    assert E.coin_margin_defense(p, _market(hl_liq_px="112").coins["SOL"], _market(hl_liq_px="112"), cfg).state == E.DEFENSE_RED
    assert E.coin_margin_defense(p, _market(hl_liq_px="108").coins["SOL"], _market(hl_liq_px="108"), cfg).state == E.DEFENSE_BLACK
    # liq <= mid is instant BLACK (never negative/ignored)
    assert E.coin_margin_defense(p, _market(hl_liq_px="99").coins["SOL"], _market(hl_liq_px="99"), cfg).state == E.DEFENSE_BLACK


def test_amber_blocks_openings_and_stale_hl_never_fires_blind_trade():
    cfg = E.Config()
    pairs = {"SOL": E.Pair("SOL", spot=D("4"), perp=D("-4"))}
    mk_amber = _market(hl_liq_px="117")  # 3.4 sigma -> AMBER
    dec = E.decide(pairs, mk_amber, E.Flags(), cfg, {"SOL": D("1000")}, wall_ms=10_500)
    assert dec.kind == E.IDLE
    assert "margin_defense AMBER" in dec.reason

    # Even if liq_px would be BLACK, a stale HL book classifies AMBER (holds on exchange stop, never blind-trades).
    mk_stale = _market(hl_liq_px="105", now_ms=20_000, hl_recv_ms=10_000)  # 10s old > max_book_age_ms (3s)
    dec_stale = E.decide(pairs, mk_stale, E.Flags(), cfg, {"SOL": D("1000")}, wall_ms=20_000)
    assert dec_stale.kind == E.IDLE
    assert "margin_defense AMBER" in dec_stale.reason


def test_red_proportionally_trims_even_when_targets_are_missing():
    cfg = E.Config(clip_usdc=D("300"))
    pairs = {"SOL": E.Pair("SOL", spot=D("10"), perp=D("-10"))}
    mk_red = _market(hl_liq_px="112")  # 2.4 sigma -> RED
    # Even with targets=None (stale carry book), RED still forces a proportional reduction clip.
    dec = E.decide(pairs, mk_red, E.Flags(), cfg, None, wall_ms=10_500)
    assert dec.kind == E.SEND and dec.intent is not None
    assert dec.intent.kind == E.CLOSE
    assert dec.intent.qty <= D("5")  # clipped toward 50% trim (10 -> 5)
    assert any(ev.get("event") == "MARGIN_DEFENSE_RED" for ev in dec.events)


def test_black_reduces_hl_short_first_even_when_binance_is_down():
    cfg = E.Config(clip_usdc=D("300"))
    pairs = {"SOL": E.Pair("SOL", spot=D("10"), perp=D("-10"))}
    mk_black = _market(hl_liq_px="107", bn_ok=False, hl_ok=True)  # 1.4 sigma -> BLACK, Binance DOWN!
    dec = E.decide(pairs, mk_black, E.Flags(), cfg, {"SOL": D("1000")}, wall_ms=10_500)
    assert dec.kind == E.SEND and dec.intent is not None
    assert dec.intent.venue == E.HL
    assert dec.intent.side == E.BUY
    assert dec.intent.reduce_only is True
    assert dec.intent.slip_bp == cfg.unwind_slip_bp
    assert any(ev.get("event") == "MARGIN_DEFENSE_BLACK" for ev in dec.events)


def test_four_state_ladder_holds_under_the_production_config_beside_the_new_caps():
    """PR #5: production keeps the GREEN/AMBER/RED/BLACK ladder exactly as on testnet, next to the 80 % venue margin cap and the
    0.40 %/h funding stop (both satisfied here), and refuses a production config that loosens it."""
    from dataclasses import replace
    from apex.carry_exec import gate
    cfg = E.Config(env="production", clip_usdc=D("300"), pair_cap_usdc=D("3000"), total_cap_usdc=D("3000"))
    pairs = {"SOL": E.Pair("SOL", spot=D("10"), perp=D("-10"))}

    def mk(liq):
        m = _market(hl_liq_px=liq)
        return replace(m, coins={"SOL": replace(m.coins["SOL"], hl_funding_h=D("0.0001"))}, hl_margin_used=D("200"))

    want = {"130": E.DEFENSE_GREEN, "117": E.DEFENSE_AMBER, "112": E.DEFENSE_RED, "107": E.DEFENSE_BLACK}
    for liq, state in want.items():
        m = mk(liq)
        assert E.coin_margin_defense(pairs["SOL"], m.coins["SOL"], m, cfg).state == state, liq
    green = E.decide(pairs, mk("130"), E.Flags(), cfg, {"SOL": D("2000")}, wall_ms=10_500)
    assert green.kind == E.SEND and green.new_clip.kind == E.OPEN
    amber = E.decide(pairs, mk("117"), E.Flags(), cfg, {"SOL": D("2000")}, wall_ms=10_500)
    assert amber.kind == E.IDLE and "margin_defense AMBER" in amber.reason
    red = E.decide(pairs, mk("112"), E.Flags(), cfg, {"SOL": D("2000")}, wall_ms=10_500)
    assert red.kind == E.SEND and red.new_clip.kind == E.CLOSE and any(e["event"] == "MARGIN_DEFENSE_RED" for e in red.events)
    black = E.decide(pairs, mk("107"), E.Flags(), cfg, {"SOL": D("2000")}, wall_ms=10_500)
    assert (black.intent.venue, black.intent.side, black.intent.reduce_only) == (E.HL, E.BUY, True)
    g = gate.Grant(gate.PRODUCTION, "h", D("5000"), D("1000"), "", False, "", "pilot")
    EX.check_caps(E.Config(env="production"), g)
    with pytest.raises(gate.GateRefused, match="margin defense"):
        EX.check_caps(E.Config(env="production", liq_amber_sigma=D("3"), liq_red_sigma=D("2.5")), g)


def test_hl_perp_liquidation_prices_parses_positive_and_skips_bad_entries():
    hl = H.HlPerp.__new__(H.HlPerp)
    st = {
        "assetPositions": [
            {"position": {"coin": "SOL", "szi": "-10", "liquidationPx": "123.45"}},
            {"position": {"coin": "BTC", "szi": "-0.1", "liquidationPx": None}},
            {"position": {"coin": "ETH", "szi": "-1", "liquidationPx": "0"}},
            {"position": {"coin": "BAD", "szi": "-1", "liquidationPx": "NaN"}},
        ]
    }
    assert hl.liquidation_prices(st) == {"SOL": D("123.45")}


def test_end_to_end_executor_black_defense_unwinds_safely_with_zero_invariant_breaches(tmp_path):
    clock = S.SimClock()
    market = S.SimMarket({"SOL": S.CoinSim(mid=D("100"), level_qty=D("100"))}, seed=7)
    bn = S.SimBinance(market, clock, seed=1, balances={"USDT": D("5000")})
    hl = S.SimHyperliquid(market, clock, seed=2, account_value=D("5000"))
    cfg = E.Config(clip_usdc=D("200"), pair_cap_usdc=D("600"), total_cap_usdc=D("1000"), liq_default_daily_sigma=D("0.05"))
    rc = EX.RunConfig(coins=("SOL",))
    ex = EX.PairExecutor(tmp_path / "exec", cfg, rc, bn, hl, EX.fixed_targets({"SOL": D("600")}), clock.wall_ms, clock.mono_ms, clock.sleep)
    ex.start()
    try:
        # Build hedged pair cleanly in GREEN.
        for _ in range(12):
            ex.run_pass()
            clock.advance(500)
        assert ex.pairs["SOL"].spot >= D("5") and ex.pairs["SOL"].perp <= D("-5")
        assert E.check_invariants(ex.pairs, ex.mk, cfg) == []

        # Sudden squeeze pushes liquidationPx to 107 (1.4 sigma -> BLACK) while Binance briefly drops!
        hl.liq_px_override["SOL"] = D("107")
        bn.faults.down = True
        before_short = abs(hl.pos.get("SOL", D("0")))
        rep = ex.run_pass()
        assert any(ev.get("event") == "MARGIN_DEFENSE_BLACK" for ev in rep["events"])
        assert abs(hl.pos.get("SOL", D("0"))) < before_short
        # Under BLACK, NEUTRALIZE_FALLBACK must NEVER re-sell HL perp while Binance is down.
        assert not any(o["venue"] == E.HL and o["side"] == E.SELL for o in rep["orders"])
        assert hl.flip_attempts == 0

        # Binance recovers -> executor cleanly finishes unwinding the residual unlevered long spot and stays flat in cooldown.
        bn.faults.down = False
        for _ in range(16):
            r = ex.run_pass()
            assert not any(o["kind"] == E.OPEN for o in r["orders"])
            clock.advance(500)
        assert abs(ex.pairs["SOL"].perp) == D("0")
        assert ex.pairs["SOL"].spot * D("100") <= cfg.dust_usdc
        assert E.check_invariants(ex.pairs, ex.mk, cfg) == []
    finally:
        ex.stop()
