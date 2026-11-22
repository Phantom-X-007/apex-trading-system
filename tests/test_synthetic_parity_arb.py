"""Offline deterministic tests for Edge #5: `apex/strategies/synthetic_parity_arb.py`
(`docs/pending/STRAT_SYNTHETIC_PARITY_ARB.md`).

Covers:
  1. Deribit 12.5% option premium fee cap on ATM vs cheap OTM options and crossover boundary.
  2. Exact Put-Call-Forward Parity on fair Black-Scholes/Black-76 quotes (0 arb) and exact
     net USD profit, net bps, and annualized ROE on deliberate Conversion and Reversal
     mispricings (strictly executable bid/ask, never mid).
  3. Box Spread exact Black-Scholes implied rate identity, Long Box synthetic lend arb,
     Short Box synthetic borrow arb, and 4-leg capped option fees.
  4. Multi-hop finite-depth L2 triangular & cross-stablecoin cycles (`USDC -> BTC -> ETH -> USDC`
     and `USDT -> SOL -> USDC -> USDT`): finite depth walking (never mid!), concave size
     optimization via breakpoint scan + golden-section refinement, conservative tick/lot
     quantization, non-atomic dropped-leg reverse-L2 unwind risk deduction, and rejection of
     stale/skewed timestamps, crossed books, and unfilled hops.
  5. Strictly causal stream simulation (`simulate_parity_stream_causal`): anti-double-counting
     of unchanged resting quotes, out-of-order / future-quote rejection, cost-multiplier stress,
     and strict JSON-safety (`json.dumps(..., allow_nan=False)`).
  6. MANDATORY `GROUND_TRUTH.md §0.2 / §6.5` Lookahead Shuffling Test proving every decision
     at `<= t0` is bit-for-bit invariant when all future frames `> t0` are scrambled/mutated.
  7. Static AST verification confirming pure stdlib + numpy only, zero network/I/O/signing/keys.
"""
from __future__ import annotations

import ast
import copy
import json
import math
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pytest

from apex.strategies import synthetic_parity_arb as SPA


# ---------------------------------------------------------------------------
# Deterministic Black-76 / Black-Scholes Helper (exact parity identity)
# ---------------------------------------------------------------------------
def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _bs_forward_option(
    forward: float,
    strike: float,
    tte_years: float,
    rate: float,
    sigma: float,
    option_type: str,
) -> float:
    """Exact European Black-76 option price satisfying C - P == (F - K) * exp(-r * T)."""
    disc = math.exp(-rate * tte_years)
    sqrt_t = math.sqrt(tte_years)
    d1 = (math.log(forward / strike) + 0.5 * sigma * sigma * tte_years) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    if option_type == "call":
        return disc * (forward * _norm_cdf(d1) - strike * _norm_cdf(d2))
    return disc * (strike * _norm_cdf(-d2) - forward * _norm_cdf(-d1))


def _make_fair_parity_quotes(
    *,
    spot: float = 100_000.0,
    strike: float = 100_000.0,
    tte_years: float = 0.25,
    rate: float = 0.05,
    sigma: float = 0.60,
    opt_half_spread: float = 0.0,
    fut_half_spread: float = 0.0,
    ts_ms: int = 1_700_000_000_000,
    opt_fee_rate: float = 0.0003,
    fut_taker_rate: float = 0.0005,
    size: float = 5.0,
) -> tuple[SPA.OptionQuote, SPA.OptionQuote, SPA.FutureQuote, float, float, float]:
    forward = spot * math.exp(rate * tte_years)
    c_fair = _bs_forward_option(forward, strike, tte_years, rate, sigma, "call")
    p_fair = _bs_forward_option(forward, strike, tte_years, rate, sigma, "put")

    call_q = SPA.OptionQuote(
        option_type="call",
        strike=strike,
        expiry_years=tte_years,
        bid=max(0.0, c_fair - opt_half_spread),
        ask=c_fair + opt_half_spread,
        bid_size=size,
        ask_size=size,
        timestamp_ms=ts_ms,
        spot_px=spot,
        fee_rate=opt_fee_rate,
    )
    put_q = SPA.OptionQuote(
        option_type="put",
        strike=strike,
        expiry_years=tte_years,
        bid=max(0.0, p_fair - opt_half_spread),
        ask=p_fair + opt_half_spread,
        bid_size=size,
        ask_size=size,
        timestamp_ms=ts_ms,
        spot_px=spot,
        fee_rate=opt_fee_rate,
    )
    fut_q = SPA.FutureQuote(
        expiry_years=tte_years,
        bid=forward - fut_half_spread,
        ask=forward + fut_half_spread,
        bid_size=size,
        ask_size=size,
        timestamp_ms=ts_ms,
        spot_px=spot,
        taker_fee_rate=fut_taker_rate,
    )
    return call_q, put_q, fut_q, c_fair, p_fair, forward


def _make_btc_eth_usdc_cycle(
    *,
    ts_ms: int = 1_700_000_000_000,
    eth_usdc_l1_bid: float = 3_050.0,
    eth_usdc_l2_bid: float = 2_980.0,
    eth_usdc_l1_sz: float = 5.0,
    eth_usdc_l2_sz: float = 50.0,
    leg2_ts_offset_ms: int = 0,
    tick_size: float = 0.0,
    lot_size: float = 0.0,
) -> List[SPA.L2BookLeg]:
    """Build a realistic 3-hop USDC -> BTC -> ETH -> USDC L2 cycle."""
    return [
        SPA.L2BookLeg(
            symbol="BTC/USDC",
            in_asset="USDC",
            out_asset="BTC",
            side="buy",
            bids=((99_950.0, 0.50), (99_800.0, 2.00)),
            asks=((100_000.0, 0.25), (100_400.0, 1.50)),
            timestamp_ms=ts_ms,
            tick_size=tick_size,
            lot_size=lot_size,
        ),
        SPA.L2BookLeg(
            symbol="ETH/BTC",
            in_asset="BTC",
            out_asset="ETH",
            side="buy",
            bids=((0.02995, 15.0), (0.02980, 60.0)),
            asks=((0.03000, 12.0), (0.03040, 60.0)),
            timestamp_ms=ts_ms,
        ),
        SPA.L2BookLeg(
            symbol="ETH/USDC",
            in_asset="ETH",
            out_asset="USDC",
            side="sell",
            bids=((eth_usdc_l1_bid, eth_usdc_l1_sz), (eth_usdc_l2_bid, eth_usdc_l2_sz)),
            asks=((eth_usdc_l1_bid + 5.0, 20.0), (eth_usdc_l1_bid + 20.0, 50.0)),
            timestamp_ms=ts_ms + leg2_ts_offset_ms,
        ),
    ]


# ---------------------------------------------------------------------------
# 1. Deribit 12.5% Option Premium Fee Cap
# ---------------------------------------------------------------------------
def test_deribit_option_fee_cap_atm_otm_and_crossover():
    spot = 100_000.0
    # Uncapped ATM option: 0.0003 * 100_000 = $30 < 0.125 * 4_000 = $500
    assert SPA.option_fee_usd(spot, 4_000.0) == pytest.approx(30.0, abs=1e-12)

    # Cheap OTM option: 0.125 * 80 = $10 < $30 -> capped strictly at 12.5% of premium!
    assert SPA.option_fee_usd(spot, 80.0) == pytest.approx(10.0, abs=1e-12)

    # Very cheap deep OTM option: $1.60 -> fee = $0.20 (never $30!)
    assert SPA.option_fee_usd(spot, 1.60) == pytest.approx(0.20, abs=1e-12)

    # Exact crossover price P* = (0.0003 / 0.125) * 100_000 = $240.00
    crossover_px = (0.0003 / 0.125) * spot
    assert SPA.option_fee_usd(spot, crossover_px) == pytest.approx(30.0, abs=1e-12)
    assert SPA.option_fee_usd(spot, crossover_px - 10.0) == pytest.approx(0.125 * (crossover_px - 10.0), abs=1e-12)
    assert SPA.option_fee_usd(spot, crossover_px + 10.0) == pytest.approx(30.0, abs=1e-12)

    # Zero option price -> zero fee
    assert SPA.option_fee_usd(spot, 0.0) == 0.0

    # Input validation
    with pytest.raises(ValueError):
        SPA.option_fee_usd(-100.0, 10.0)
    with pytest.raises(ValueError):
        SPA.option_fee_usd(100.0, -1.0)


# ---------------------------------------------------------------------------
# 2. Put-Call-Forward Parity (Fair Quotes vs Deliberate Mispricing)
# ---------------------------------------------------------------------------
def test_put_call_forward_parity_zero_arb_on_fair_black_scholes_quotes():
    # Zero spread, zero fees -> exact C - P == (F - K) * exp(-r*T) => 0 arb
    for strike in (85_000.0, 100_000.0, 120_000.0):
        for rate in (0.0, 0.05, 0.12):
            c_q, p_q, f_q, c_fair, p_fair, fwd = _make_fair_parity_quotes(
                spot=100_000.0,
                strike=strike,
                tte_years=0.25,
                rate=rate,
                sigma=0.65,
                opt_fee_rate=0.0,
                fut_taker_rate=0.0,
            )
            # Confirm exact parity identity on generated quotes
            assert (c_fair - p_fair) == pytest.approx((fwd - strike) * math.exp(-rate * 0.25), abs=1e-9)

            res = SPA.detect_put_call_forward_arb(c_q, p_q, f_q, rate=rate, size_contracts=2.0)
            assert res["executable"] is False
            assert res["direction"] == "none"
            assert res["net_profit_usd"] == 0.0
            assert abs(res["conversion"]["gross_profit_usd"]) < 1e-8
            assert abs(res["reversal"]["gross_profit_usd"]) < 1e-8
            json.dumps(res, allow_nan=False)

    # Realistic bid/ask spread + default fees -> strictly unprofitable
    c_q, p_q, f_q, _, _, _ = _make_fair_parity_quotes(
        opt_half_spread=25.0,
        fut_half_spread=5.0,
    )
    res_spread = SPA.detect_put_call_forward_arb(c_q, p_q, f_q, rate=0.05, size_contracts=1.0)
    assert res_spread["executable"] is False
    assert res_spread["net_profit_usd"] == 0.0
    assert res_spread["raw_net_profit_usd"] < 0.0


def test_put_call_forward_parity_exact_conversion_and_reversal_capture():
    spot = 100_000.0
    strike = 105_000.0
    tte = 0.25
    rate = 0.04
    size = 3.0
    c_fair_q, p_fair_q, f_fair_q, c_fair, p_fair, fwd = _make_fair_parity_quotes(
        spot=spot,
        strike=strike,
        tte_years=tte,
        rate=rate,
        sigma=0.55,
        opt_half_spread=10.0,
        fut_half_spread=2.0,
        size=10.0,
    )

    # --- Case A: Deliberately overprice Call Bid -> CONVERSION arb ---
    mispricing_usd = 350.0
    rich_call = SPA.OptionQuote(
        **{
            **c_fair_q.to_dict(),
            "bid": c_fair + mispricing_usd,
            "ask": c_fair + mispricing_usd + 20.0,
        }
    )
    res_conv = SPA.detect_put_call_forward_arb(rich_call, p_fair_q, f_fair_q, rate=rate, size_contracts=size)
    assert res_conv["executable"] is True
    assert res_conv["direction"] == "conversion"

    # Exact closed-form verification on executable bid/ask
    disc = math.exp(-rate * tte)
    exp_gross_unit = (rich_call.bid - p_fair_q.ask) + (strike - f_fair_q.ask) * disc
    exp_fee_unit = (
        SPA.option_fee_usd(spot, rich_call.bid)
        + SPA.option_fee_usd(spot, p_fair_q.ask)
        + f_fair_q.ask * f_fair_q.taker_fee_rate
    )
    exp_net_usd = size * (exp_gross_unit - exp_fee_unit)
    exp_notional = size * f_fair_q.ask
    exp_bps = 10_000.0 * exp_net_usd / exp_notional
    assert res_conv["net_profit_usd"] == pytest.approx(exp_net_usd, rel=1e-12, abs=1e-9)
    assert res_conv["net_bps"] == pytest.approx(exp_bps, rel=1e-12, abs=1e-9)
    assert res_conv["total_fee_usd"] == pytest.approx(size * exp_fee_unit, rel=1e-12, abs=1e-9)
    assert res_conv["annualized_roe"] > 0.0
    assert res_conv["annualized_roe"] == pytest.approx(
        (exp_net_usd / res_conv["required_margin_usd"]) / tte, rel=1e-12
    )
    assert res_conv["reversal"]["executable"] is False
    json.dumps(res_conv, allow_nan=False)

    # --- Case B: Deliberately overprice Put Bid -> REVERSAL arb ---
    rich_put = SPA.OptionQuote(
        **{
            **p_fair_q.to_dict(),
            "bid": p_fair + mispricing_usd,
            "ask": p_fair + mispricing_usd + 20.0,
        }
    )
    res_rev = SPA.detect_put_call_forward_arb(c_fair_q, rich_put, f_fair_q, rate=rate, size_contracts=size)
    assert res_rev["executable"] is True
    assert res_rev["direction"] == "reversal"
    exp_rev_gross_u = (f_fair_q.bid - strike) * disc - (c_fair_q.ask - rich_put.bid)
    exp_rev_fee_u = (
        SPA.option_fee_usd(spot, c_fair_q.ask)
        + SPA.option_fee_usd(spot, rich_put.bid)
        + f_fair_q.bid * f_fair_q.taker_fee_rate
    )
    assert res_rev["net_profit_usd"] == pytest.approx(size * (exp_rev_gross_u - exp_rev_fee_u), abs=1e-9)
    assert res_rev["conversion"]["executable"] is False

    # --- Case C: Cheap deep OTM leg triggers 12.5% premium fee cap inside parity detector ---
    c_otm, p_otm, f_otm, c_otm_fair, _, _ = _make_fair_parity_quotes(
        spot=100_000.0,
        strike=180_000.0,  # Deep OTM call -> very small premium
        tte_years=0.10,
        rate=0.0,
        sigma=0.45,
        size=2.0,
    )
    assert c_otm_fair < 100.0  # Well below $240 cap crossover
    rich_otm_call = SPA.OptionQuote(
        **{**c_otm.to_dict(), "bid": c_otm_fair + 150.0, "ask": c_otm_fair + 160.0}
    )
    res_otm = SPA.detect_put_call_forward_arb(rich_otm_call, p_otm, f_otm, rate=0.0, size_contracts=1.0)
    assert res_otm["executable"] is True
    # Call bid is ~150..200 < 240, so call fee must be capped at 12.5% of call bid (< $30)!
    assert res_otm["conversion"]["call_fee_usd"] == pytest.approx(
        min(0.0003 * 100_000.0, 0.125 * rich_otm_call.bid), abs=1e-12
    )
    assert res_otm["conversion"]["call_fee_usd"] < 30.0

    # --- Case D: Reject timestamp skew > max_skew_ms & insufficient depth ---
    skewed_fut = SPA.FutureQuote(**{**f_fair_q.to_dict(), "timestamp_ms": f_fair_q.timestamp_ms + 300})
    res_skew = SPA.detect_put_call_forward_arb(rich_call, p_fair_q, skewed_fut, rate=rate, max_skew_ms=250)
    assert res_skew["executable"] is False
    assert res_skew["reject_reason"] == "timestamp_skew_exceeded"
    assert res_skew["skew_ms"] == 300

    thin_put = SPA.OptionQuote(**{**p_fair_q.to_dict(), "ask_size": 0.5})
    res_thin = SPA.detect_put_call_forward_arb(rich_call, thin_put, f_fair_q, rate=rate, size_contracts=2.0)
    assert res_thin["executable"] is False
    assert res_thin["reject_reason"] == "insufficient_depth"


def test_parity_maker_future_cost_multiplier_ticks_and_structural_rejects():
    c_q, p_q, f_q, c_fair, _, _ = _make_fair_parity_quotes(
        spot=100_000.0, strike=100_000.0, tte_years=0.25, rate=0.05, size=5.0
    )
    rich_call = SPA.OptionQuote(**{**c_q.to_dict(), "bid": c_fair + 250.0, "ask": c_fair + 260.0})

    # Maker future (0 bps) strictly beats taker future (5 bps) by exact F_ask * 0.0005 * size
    maker_fut = SPA.FutureQuote(**{**f_q.to_dict(), "is_maker": True, "maker_fee_rate": 0.0})
    res_taker = SPA.detect_put_call_forward_arb(rich_call, p_q, f_q, rate=0.05, size_contracts=2.0)
    res_maker = SPA.detect_put_call_forward_arb(rich_call, p_q, maker_fut, rate=0.05, size_contracts=2.0)
    assert res_maker["executable"] is True and res_taker["executable"] is True
    assert (res_maker["net_profit_usd"] - res_taker["net_profit_usd"]) == pytest.approx(
        2.0 * f_q.ask * f_q.taker_fee_rate, abs=1e-9
    )

    # Double-cost stress (cost_multiplier=2.0) doubles total_fee_usd exactly
    res_2x = SPA.detect_put_call_forward_arb(
        rich_call, p_q, f_q, rate=0.05, size_contracts=2.0, cost_multiplier=2.0
    )
    assert res_2x["total_fee_usd"] == pytest.approx(2.0 * res_taker["total_fee_usd"], abs=1e-9)

    # Conservative tick quantization: off-tick call bid rounds DOWN, put ask rounds UP
    ticked_call = SPA.OptionQuote(**{**rich_call.to_dict(), "bid": 12_000.40, "ask": 12_020.60, "tick_size": 5.0})
    res_tick = SPA.detect_put_call_forward_arb(ticked_call, p_q, f_q, rate=0.05)
    assert res_tick["conversion"]["legs"]["call_px"] == 12_000.0
    assert res_tick["reversal"]["legs"]["call_px"] == 12_025.0

    # Structural rejections: strike mismatch, expiry mismatch, underlying mismatch, crossed quote, zero bid
    bad_strike_put = SPA.OptionQuote(**{**p_q.to_dict(), "strike": 105_000.0})
    assert SPA.detect_put_call_forward_arb(rich_call, bad_strike_put, f_q)["reject_reason"] == "strike_mismatch"

    bad_exp_fut = SPA.FutureQuote(**{**f_q.to_dict(), "expiry_years": 0.50})
    assert SPA.detect_put_call_forward_arb(rich_call, p_q, bad_exp_fut)["reject_reason"] == "expiry_mismatch"

    bad_und_fut = SPA.FutureQuote(**{**f_q.to_dict(), "underlying": "ETH"})
    assert SPA.detect_put_call_forward_arb(rich_call, p_q, bad_und_fut)["reject_reason"] == "underlying_mismatch"

    crossed_call = SPA.OptionQuote(**{**rich_call.to_dict(), "bid": 500.0, "ask": 400.0})
    assert SPA.detect_put_call_forward_arb(crossed_call, p_q, f_q)["reject_reason"] == "invalid_or_crossed_quote"

    zero_bid_call = SPA.OptionQuote(**{**rich_call.to_dict(), "bid": 0.0, "ask": 10.0})
    res_zb = SPA.detect_put_call_forward_arb(zero_bid_call, p_q, f_q, rate=0.05)
    assert res_zb["conversion"]["reject_reason"] == "no_call_bid"


def test_box_spread_otm_fee_cap_and_rejections():
    spot = 100_000.0
    k1, k2 = 185_000.0, 200_000.0  # Far OTM calls (cheap -> 12.5% cap), deep ITM puts (full $30 cap)
    tte = 0.25
    r_mkt = 0.14
    sigma = 0.45
    ts = 1_700_000_000_000
    fwd = spot * math.exp(r_mkt * tte)

    c1_px = _bs_forward_option(fwd, k1, tte, r_mkt, sigma, "call")
    p1_px = _bs_forward_option(fwd, k1, tte, r_mkt, sigma, "put")
    c2_px = _bs_forward_option(fwd, k2, tte, r_mkt, sigma, "call")
    p2_px = _bs_forward_option(fwd, k2, tte, r_mkt, sigma, "put")
    assert c1_px < 240.0 and c2_px < 240.0  # Both calls below $240 fee-cap crossover

    c1 = SPA.OptionQuote("call", k1, tte, c1_px, c1_px, 2.0, 2.0, ts, spot)
    p1 = SPA.OptionQuote("put", k1, tte, p1_px, p1_px, 2.0, 2.0, ts, spot)
    c2 = SPA.OptionQuote("call", k2, tte, c2_px, c2_px, 2.0, 2.0, ts, spot)
    p2 = SPA.OptionQuote("put", k2, tte, p2_px, p2_px, 2.0, 2.0, ts, spot)

    res = SPA.detect_box_spread_arb(c1, p1, c2, p2, tte_years=tte, cost_of_capital_apr=0.05)
    assert res["executable"] is True
    assert res["direction"] == "long_box"
    # Verify exact 4-leg fee sum uses 12.5% cap on BOTH cheap calls and $30 cap on BOTH ITM puts
    expected_fees = 0.125 * c1_px + 30.0 + 0.125 * c2_px + 30.0
    assert res["total_fee_usd"] == pytest.approx(expected_fees, abs=1e-12)
    assert res["total_fee_usd"] < 120.0  # Strictly less than 4 * $30 uncapped

    # Structural & skew rejections on box spread
    assert SPA.detect_box_spread_arb(c2, p2, c1, p1, tte_years=tte)["reject_reason"] == "invalid_strike_order"
    skewed_p2 = SPA.OptionQuote(**{**p2.to_dict(), "timestamp_ms": ts + 500})
    assert SPA.detect_box_spread_arb(c1, p1, c2, skewed_p2, tte_years=tte, max_skew_ms=250)[
        "reject_reason"
    ] == "timestamp_skew_exceeded"
    assert SPA.detect_box_spread_arb(c1, p1, c2, p2, tte_years=tte, now_ms=ts + 2_000, max_age_ms=1_000)[
        "reject_reason"
    ] == "stale_quote"


# ---------------------------------------------------------------------------
# 3. Box Spread Exact Implied Rate Identity & Long/Short Box Arb
# ---------------------------------------------------------------------------
def test_box_spread_exact_implied_rate_and_long_short_arb():
    spot = 100_000.0
    k1, k2 = 90_000.0, 110_000.0
    tte = 0.5
    true_rate = 0.08
    sigma = 0.60
    ts = 1_700_000_000_000
    fwd = spot * math.exp(true_rate * tte)

    def _opt(opt_type: str, k: float, bid_shift: float = 0.0, ask_shift: float = 0.0, fee: float = 0.0003):
        px = _bs_forward_option(fwd, k, tte, true_rate, sigma, opt_type)
        return SPA.OptionQuote(
            option_type=opt_type,
            strike=k,
            expiry_years=tte,
            bid=px + bid_shift,
            ask=px + ask_shift,
            bid_size=5.0,
            ask_size=5.0,
            timestamp_ms=ts,
            spot_px=spot,
            fee_rate=fee,
        )

    # 1. Exact identity on frictionless fair Black-Scholes quotes at true_rate = 8%
    c1, p1 = _opt("call", k1, fee=0.0), _opt("put", k1, fee=0.0)
    c2, p2 = _opt("call", k2, fee=0.0), _opt("put", k2, fee=0.0)
    res_id = SPA.detect_box_spread_arb(c1, p1, c2, p2, tte_years=tte, cost_of_capital_apr=true_rate)
    assert res_id["long_box"]["gross_implied_rate_apr"] == pytest.approx(true_rate, abs=1e-10)
    assert res_id["short_box"]["gross_implied_rate_apr"] == pytest.approx(true_rate, abs=1e-10)
    assert res_id["executable"] is False
    assert res_id["net_arb_usd"] == 0.0
    json.dumps(res_id, allow_nan=False)

    # 2. Long Box arb: market implies 12% lend rate vs 5% cost of capital (with full 4-leg fees!)
    r_high = 0.12
    fwd_high = spot * math.exp(r_high * tte)
    c1_h = SPA.OptionQuote("call", k1, tte, _bs_forward_option(fwd_high, k1, tte, r_high, sigma, "call"),
                           _bs_forward_option(fwd_high, k1, tte, r_high, sigma, "call") + 5.0,
                           5.0, 5.0, ts, spot)
    p1_h = SPA.OptionQuote("put", k1, tte, _bs_forward_option(fwd_high, k1, tte, r_high, sigma, "put") - 5.0,
                           _bs_forward_option(fwd_high, k1, tte, r_high, sigma, "put"),
                           5.0, 5.0, ts, spot)
    c2_h = SPA.OptionQuote("call", k2, tte, _bs_forward_option(fwd_high, k2, tte, r_high, sigma, "call") - 5.0,
                           _bs_forward_option(fwd_high, k2, tte, r_high, sigma, "call"),
                           5.0, 5.0, ts, spot)
    p2_h = SPA.OptionQuote("put", k2, tte, _bs_forward_option(fwd_high, k2, tte, r_high, sigma, "put"),
                           _bs_forward_option(fwd_high, k2, tte, r_high, sigma, "put") + 5.0,
                           5.0, 5.0, ts, spot)

    res_long = SPA.detect_box_spread_arb(c1_h, p1_h, c2_h, p2_h, tte_years=tte, cost_of_capital_apr=0.05)
    assert res_long["executable"] is True
    assert res_long["direction"] == "long_box"
    assert res_long["implied_rate_apr"] > 0.05
    expected_4leg_fees = (
        SPA.option_fee_usd(spot, c1_h.ask)
        + SPA.option_fee_usd(spot, p1_h.bid)
        + SPA.option_fee_usd(spot, c2_h.bid)
        + SPA.option_fee_usd(spot, p2_h.ask)
    )
    assert res_long["total_fee_usd"] == pytest.approx(expected_4leg_fees, abs=1e-12)
    exp_long_net = (k2 - k1) * math.exp(-0.05 * tte) - (
        (c1_h.ask - p1_h.bid) - (c2_h.bid - p2_h.ask) + expected_4leg_fees
    )
    assert res_long["net_arb_usd"] == pytest.approx(exp_long_net, abs=1e-9)
    assert res_long["net_arb_usd"] > 400.0

    # 3. Short Box arb: market implies 1% borrow rate vs 8% cost of capital (synthetic cheap borrow)
    r_low = 0.01
    fwd_low = spot * math.exp(r_low * tte)
    c1_l = SPA.OptionQuote("call", k1, tte, _bs_forward_option(fwd_low, k1, tte, r_low, sigma, "call") - 5.0,
                           _bs_forward_option(fwd_low, k1, tte, r_low, sigma, "call"), 5.0, 5.0, ts, spot)
    p1_l = SPA.OptionQuote("put", k1, tte, _bs_forward_option(fwd_low, k1, tte, r_low, sigma, "put"),
                           _bs_forward_option(fwd_low, k1, tte, r_low, sigma, "put") + 5.0, 5.0, 5.0, ts, spot)
    c2_l = SPA.OptionQuote("call", k2, tte, _bs_forward_option(fwd_low, k2, tte, r_low, sigma, "call"),
                           _bs_forward_option(fwd_low, k2, tte, r_low, sigma, "call") + 5.0, 5.0, 5.0, ts, spot)
    p2_l = SPA.OptionQuote("put", k2, tte, _bs_forward_option(fwd_low, k2, tte, r_low, sigma, "put") - 5.0,
                           _bs_forward_option(fwd_low, k2, tte, r_low, sigma, "put"), 5.0, 5.0, ts, spot)

    res_short = SPA.detect_box_spread_arb(c1_l, p1_l, c2_l, p2_l, tte_years=tte, cost_of_capital_apr=0.08)
    assert res_short["executable"] is True
    assert res_short["direction"] == "short_box"
    assert res_short["implied_rate_apr"] < 0.08
    assert res_short["net_arb_usd"] > 400.0
    json.dumps(res_short, allow_nan=False)


# ---------------------------------------------------------------------------
# 4. Multi-Hop Finite-Depth L2 Triangular & Cross-Stablecoin Arbitrage
# ---------------------------------------------------------------------------
def test_triangular_l2_never_uses_mid_and_optimizes_concave_depth():
    # --- A. Mid-price illusion trap: mid-to-mid looks +6.67 bps, executable L2 bid/ask is NEGATIVE ---
    ts = 1_700_000_000_000
    mid_trap_cycle = [
        SPA.L2BookLeg("BTC/USDC", "USDC", "BTC", "buy",
                      bids=((99_900.0, 1.0),), asks=((100_100.0, 1.0),), timestamp_ms=ts),
        SPA.L2BookLeg("ETH/BTC", "BTC", "ETH", "buy",
                      bids=((0.0299, 20.0),), asks=((0.0301, 20.0),), timestamp_ms=ts),
        SPA.L2BookLeg("ETH/USDC", "ETH", "USDC", "sell",
                      bids=((2_997.0, 20.0),), asks=((3_007.0, 20.0),), timestamp_ms=ts),
    ]
    res_trap = SPA.walk_triangular_cycle_l2(mid_trap_cycle, 10_000.0, [2.0, 2.0, 2.0], leg_drop_prob=0.0)
    assert res_trap["diagnostic_mid_return_bps"] > 5.0  # Mid falsely hallucinates an arb
    assert res_trap["executable"] is False              # Real L2 bid/ask rejects cleanly!
    assert res_trap["raw_net_profit"] < 0.0
    assert res_trap["net_profit"] == 0.0

    # --- B. Concave finite-depth optimization finds exact profitable L1 kink, beating naive full budget ---
    cycle = _make_btc_eth_usdc_cycle(eth_usdc_l1_bid=3_050.0, eth_usdc_l2_bid=2_980.0, eth_usdc_l1_sz=5.0)
    fees = [5.0, 5.0, 5.0]  # 5 bps per leg (15 bps round-trip)

    # Fixed walk at $40,000 crosses deep into unprofitable L2 (2,980) -> loses money or far worse
    res_fixed = SPA.walk_triangular_cycle_l2(
        cycle, 40_000.0, fees, leg_drop_prob=0.02, optimize_size=False
    )
    # Optimized concave depth walk finds exact binding L1 capacity (~$15,015 USDC for 5.0 ETH)
    res_opt = SPA.walk_triangular_cycle_l2(
        cycle, 40_000.0, fees, leg_drop_prob=0.02, optimize_size=True
    )
    assert res_opt["executable"] is True
    assert res_opt["net_profit"] > res_fixed["raw_net_profit"]
    assert res_opt["net_profit"] > 150.0
    # Binding L1 capacity on Leg 2 is 5.0 ETH / ((1 - 5e-4)^2) * 0.03 * 100_000 ≈ 15_015.01 USDC
    expected_l1_cap = (5.0 / ((1.0 - 5e-4) ** 2)) * 0.03 * 100_000.0
    assert res_opt["optimal_start_amount"] == pytest.approx(expected_l1_cap, rel=1e-4)
    assert res_opt["expected_unwind_cost"] > 0.0
    assert res_opt["completed_net_profit"] > res_opt["net_profit"]

    # Higher leg_drop_prob must strictly increase expected_unwind_cost and reduce net_profit
    res_high_drop = SPA.walk_triangular_cycle_l2(
        cycle, 40_000.0, fees, leg_drop_prob=0.10, optimize_size=True
    )
    assert res_high_drop["expected_unwind_cost"] > res_opt["expected_unwind_cost"]
    assert res_high_drop["net_profit"] < res_opt["net_profit"]
    json.dumps(res_opt, allow_nan=False)


def test_triangular_cross_stablecoin_and_rejections_stale_skew_unfilled_tick_lot():
    ts = 1_700_000_000_000
    # --- A. Cross-stablecoin cycle USDT -> SOL -> USDC -> USDT with tick/lot quantization ---
    sol_cycle = [
        SPA.L2BookLeg(
            symbol="SOL/USDT",
            in_asset="USDT",
            out_asset="SOL",
            side="buy",
            bids=((199.90, 50.0),),
            asks=((200.00, 20.0), (201.50, 100.0)),
            timestamp_ms=ts,
            tick_size=0.01,
            lot_size=0.1,
        ),
        SPA.L2BookLeg(
            symbol="SOL/USDC",
            in_asset="SOL",
            out_asset="USDC",
            side="sell",
            bids=((202.00, 18.0), (199.00, 100.0)),
            asks=((202.20, 50.0),),
            timestamp_ms=ts + 50,
            tick_size=0.01,
            lot_size=0.1,
        ),
        SPA.L2BookLeg(
            symbol="USDC/USDT",
            in_asset="USDC",
            out_asset="USDT",
            side="sell",
            bids=((1.0005, 50_000.0),),
            asks=((1.0007, 50_000.0),),
            timestamp_ms=ts + 80,
            tick_size=0.0001,
            lot_size=1.0,
        ),
    ]
    res_sol = SPA.walk_triangular_cycle_l2(
        sol_cycle, 10_000.0, [4.5, 4.5, 1.0], max_skew_ms=250, leg_drop_prob=0.02
    )
    assert res_sol["executable"] is True
    assert res_sol["cycle_path"] == ["USDT", "SOL", "USDC", "USDT"]
    assert res_sol["net_profit"] > 0.0
    # Verify lot quantization was respected on every leg
    sol_bought = res_sol["legs"][0]["gross_out"]
    assert abs(sol_bought / 0.1 - round(sol_bought / 0.1)) < 1e-9

    # --- B. Reject skewed leg (> max_skew_ms) ---
    skewed_cycle = _make_btc_eth_usdc_cycle(ts_ms=ts, leg2_ts_offset_ms=400)
    res_skew = SPA.walk_triangular_cycle_l2(skewed_cycle, 10_000.0, [5.0, 5.0, 5.0], max_skew_ms=250)
    assert res_skew["executable"] is False
    assert res_skew["reject_reason"] == "timestamp_skew_exceeded"
    assert res_skew["skew_ms"] == 400

    # --- C. Reject stale quote & future quote relative to now_ms ---
    fresh_cycle = _make_btc_eth_usdc_cycle(ts_ms=ts)
    res_stale = SPA.walk_triangular_cycle_l2(
        fresh_cycle, 10_000.0, [5.0, 5.0, 5.0], now_ms=ts + 2_000, max_age_ms=1_000
    )
    assert res_stale["executable"] is False
    assert res_stale["reject_reason"] == "stale_quote"

    res_future = SPA.walk_triangular_cycle_l2(
        fresh_cycle, 10_000.0, [5.0, 5.0, 5.0], now_ms=ts - 10, max_age_ms=1_000
    )
    assert res_future["executable"] is False
    assert res_future["reject_reason"] == "future_quote"

    # --- D. Reject unfilled hop (both empty book and fixed size exceeding finite depth) ---
    empty_hop_cycle = list(fresh_cycle)
    empty_hop_cycle[2] = SPA.L2BookLeg(
        symbol="ETH/USDC", in_asset="ETH", out_asset="USDC", side="sell",
        bids=(), asks=((3_055.0, 10.0),), timestamp_ms=ts
    )
    res_empty = SPA.walk_triangular_cycle_l2(empty_hop_cycle, 10_000.0, [5.0, 5.0, 5.0])
    assert res_empty["executable"] is False
    assert res_empty["reject_reason"] == "unfilled_hop"
    assert res_empty["unfilled_leg"] == 2

    # Finite depth exceeded when optimize_size=False (or require_full_requested_fill=True)
    res_over = SPA.walk_triangular_cycle_l2(
        fresh_cycle, 1_000_000.0, [5.0, 5.0, 5.0], optimize_size=False
    )
    assert res_over["executable"] is False
    assert res_over["reject_reason"] == "unfilled_hop"
    assert res_over["unfilled_leg"] is not None

    # --- E. Reject non-closed cycle & crossed book ---
    broken = list(fresh_cycle)
    broken[2] = SPA.L2BookLeg(
        symbol="ETH/USDT", in_asset="ETH", out_asset="USDT", side="sell",
        bids=((3_050.0, 10.0),), asks=((3_055.0, 10.0),), timestamp_ms=ts
    )
    assert SPA.walk_triangular_cycle_l2(broken, 10_000.0, [5.0, 5.0, 5.0])["reject_reason"] == "cycle_not_closed"

    crossed = list(fresh_cycle)
    crossed[0] = SPA.L2BookLeg(
        symbol="BTC/USDC", in_asset="USDC", out_asset="BTC", side="buy",
        bids=((100_100.0, 1.0),), asks=((100_000.0, 1.0),), timestamp_ms=ts
    )
    assert SPA.walk_triangular_cycle_l2(crossed, 10_000.0, [5.0, 5.0, 5.0])["reject_reason"] == "crossed_book"

    # --- F. Small BTC-denominated cycle + dict fee mapping + require_full_requested_fill ---
    btc_cycle = [
        SPA.L2BookLeg("ETH/BTC", "BTC", "ETH", "buy",
                      bids=((0.0299, 20.0),), asks=((0.0300, 10.0),), timestamp_ms=ts),
        SPA.L2BookLeg("ETH/USDC", "ETH", "USDC", "sell",
                      bids=((3_060.0, 10.0),), asks=((3_065.0, 10.0),), timestamp_ms=ts),
        SPA.L2BookLeg("BTC/USDC", "USDC", "BTC", "buy",
                      bids=((99_950.0, 1.0),), asks=((100_000.0, 1.0),), timestamp_ms=ts),
    ]
    fee_map = {"ETH/BTC": 4.0, "ETH/USDC": 4.0, "BTC/USDC": 4.0}
    res_btc = SPA.walk_triangular_cycle_l2(btc_cycle, 0.15, fee_map, leg_drop_prob=0.01)
    assert res_btc["executable"] is True
    assert res_btc["start_asset"] == "BTC"
    assert res_btc["net_profit"] > 0.0
    # Requesting 10 BTC exceeds the 0.30 BTC capacity on ETH/BTC -> rejected when require_full_requested_fill=True
    res_btc_over = SPA.walk_triangular_cycle_l2(
        btc_cycle, 10.0, fee_map, require_full_requested_fill=True
    )
    assert res_btc_over["executable"] is False
    assert res_btc_over["reject_reason"] == "unfilled_hop"


# ---------------------------------------------------------------------------
# 5. Causal Stream Simulator: Anti-Double-Counting & Out-of-Order Hygiene
# ---------------------------------------------------------------------------
def test_causal_stream_never_double_counts_unchanged_quotes():
    base_ts = 1_700_000_000_000
    c_fair, p_fair, f_fair, c_px, _, _ = _make_fair_parity_quotes(ts_ms=base_ts, size=5.0)
    c_rich = SPA.OptionQuote(**{**c_fair.to_dict(), "bid": c_px + 300.0, "ask": c_px + 320.0})

    # Frame 0: fresh mispricing -> MUST execute once
    # Frame 1: exact same resting prices/sizes 100ms later (heartbeat re-stamp) -> MUST skip unchanged_state
    # Frame 2: exact same resting prices/sizes 200ms later -> MUST skip unchanged_state
    # Frame 3: market returns to fair quotes -> 0 profit, resets slot state
    # Frame 4: genuinely NEW mispricing appears -> MUST execute a 2nd time!
    # Frame 5: out-of-order frame (timestamp goes backwards) -> MUST reject out_of_order
    tri_arb = _make_btc_eth_usdc_cycle(ts_ms=base_ts, eth_usdc_l1_bid=3_050.0)
    tri_fair = _make_btc_eth_usdc_cycle(ts_ms=base_ts + 300, eth_usdc_l1_bid=2_995.0)

    def _restamp_parity(cq: SPA.OptionQuote, pq: SPA.OptionQuote, fq: SPA.FutureQuote, ts: int) -> Dict[str, Any]:
        return {
            "call_quote": SPA.OptionQuote(**{**cq.to_dict(), "timestamp_ms": ts}),
            "put_quote": SPA.OptionQuote(**{**pq.to_dict(), "timestamp_ms": ts}),
            "future_quote": SPA.FutureQuote(**{**fq.to_dict(), "timestamp_ms": ts}),
            "rate": 0.05,
            "size_contracts": 1.0,
        }

    def _restamp_tri(legs: List[SPA.L2BookLeg], ts: int) -> Dict[str, Any]:
        return {
            "cycle_books": [SPA.L2BookLeg(**{**lg.to_dict(), "bids": lg.bids, "asks": lg.asks, "timestamp_ms": ts}) for lg in legs],
            "start_amount": 25_000.0,
            "fee_bps_by_leg": [5.0, 5.0, 5.0],
        }

    frames = [
        {"timestamp_ms": base_ts,       "parity": _restamp_parity(c_rich, p_fair, f_fair, base_ts),       "triangular": _restamp_tri(tri_arb, base_ts)},
        {"timestamp_ms": base_ts + 100, "parity": _restamp_parity(c_rich, p_fair, f_fair, base_ts + 100), "triangular": _restamp_tri(tri_arb, base_ts + 100)},
        {"timestamp_ms": base_ts + 200, "parity": _restamp_parity(c_rich, p_fair, f_fair, base_ts + 200), "triangular": _restamp_tri(tri_arb, base_ts + 200)},
        {"timestamp_ms": base_ts + 300, "parity": _restamp_parity(c_fair, p_fair, f_fair, base_ts + 300), "triangular": _restamp_tri(tri_fair, base_ts + 300)},
        {"timestamp_ms": base_ts + 400, "parity": _restamp_parity(c_rich, p_fair, f_fair, base_ts + 400), "triangular": _restamp_tri(tri_arb, base_ts + 400)},
        {"timestamp_ms": base_ts + 250, "parity": _restamp_parity(c_rich, p_fair, f_fair, base_ts + 250)},
    ]

    sim = SPA.simulate_parity_stream_causal(frames, config={"max_skew_ms": 250, "max_quote_age_ms": 1_000})
    assert sim["trades_by_mechanism"]["parity"] == 2
    assert sim["trades_by_mechanism"]["triangular"] == 2
    assert sim["n_trades"] == 4
    assert sim["n_skipped_unchanged"] == 4  # 2 parity repeats + 2 triangular repeats
    assert sim["rejection_counts"].get("unchanged_state") == 4
    assert sim["rejection_counts"].get("out_of_order") == 1
    assert sim["total_net_profit_usd"] > 0.0
    # Strict JSON-safety check (no NaN / Inf anywhere in output)
    dumped = json.dumps(sim, allow_nan=False)
    assert isinstance(dumped, str) and len(dumped) > 0


# ---------------------------------------------------------------------------
# 6. MANDATORY GROUND_TRUTH.md §0.2 / §6.5 Lookahead Shuffling Test
# ---------------------------------------------------------------------------
def _build_mixed_causal_stream(n_frames: int = 30, seed: int = 20261122) -> List[Dict[str, Any]]:
    rng = np.random.default_rng(seed)
    base_ts = 1_700_000_000_000
    frames: List[Dict[str, Any]] = []
    spot = 100_000.0

    for i in range(n_frames):
        ts = base_ts + i * 250
        spot = float(spot * math.exp(float(rng.normal(0.0, 0.002))))
        strike = round(spot / 1_000.0) * 1_000.0
        c_q, p_q, f_q, c_fair, p_fair, fwd = _make_fair_parity_quotes(
            spot=spot, strike=strike, tte_years=0.25, rate=0.05, sigma=0.60,
            opt_half_spread=8.0, fut_half_spread=2.0, ts_ms=ts, size=4.0,
        )
        # Inject occasional deliberate parity mispricing and occasional unchanged repeat
        if i % 5 == 1:
            c_q = SPA.OptionQuote(**{**c_q.to_dict(), "bid": c_fair + 280.0, "ask": c_fair + 295.0})
        elif i % 5 == 3:
            p_q = SPA.OptionQuote(**{**p_q.to_dict(), "bid": p_fair + 270.0, "ask": p_fair + 285.0})

        # Build box spread at k1 < k2
        k1, k2 = strike - 10_000.0, strike + 10_000.0
        r_box = 0.11 if (i % 7 == 2) else 0.06
        fwd_box = spot * math.exp(r_box * 0.5)
        box_spec = {
            "call_k1": SPA.OptionQuote("call", k1, 0.5, _bs_forward_option(fwd_box, k1, 0.5, r_box, 0.6, "call"),
                                       _bs_forward_option(fwd_box, k1, 0.5, r_box, 0.6, "call") + 2.0, 5.0, 5.0, ts, spot),
            "put_k1": SPA.OptionQuote("put", k1, 0.5, _bs_forward_option(fwd_box, k1, 0.5, r_box, 0.6, "put") - 2.0,
                                      _bs_forward_option(fwd_box, k1, 0.5, r_box, 0.6, "put"), 5.0, 5.0, ts, spot),
            "call_k2": SPA.OptionQuote("call", k2, 0.5, _bs_forward_option(fwd_box, k2, 0.5, r_box, 0.6, "call") - 2.0,
                                       _bs_forward_option(fwd_box, k2, 0.5, r_box, 0.6, "call"), 5.0, 5.0, ts, spot),
            "put_k2": SPA.OptionQuote("put", k2, 0.5, _bs_forward_option(fwd_box, k2, 0.5, r_box, 0.6, "put"),
                                      _bs_forward_option(fwd_box, k2, 0.5, r_box, 0.6, "put") + 2.0, 5.0, 5.0, ts, spot),
            "tte_years": 0.5,
            "cost_of_capital_apr": 0.06,
        }

        # Triangular L2 cycle with occasional arb
        tri_bid = 3_045.0 if (i % 4 == 0) else 2_996.0
        tri_spec = {
            "cycle_books": _make_btc_eth_usdc_cycle(ts_ms=ts, eth_usdc_l1_bid=tri_bid),
            "start_amount": 30_000.0,
            "fee_bps_by_leg": [5.0, 5.0, 5.0],
        }

        frames.append(
            {
                "timestamp_ms": ts,
                "parity": {"call_quote": c_q, "put_quote": p_q, "future_quote": f_q, "rate": 0.05},
                "box": box_spec,
                "triangular": tri_spec,
            }
        )
    return frames


def test_mandatory_ground_truth_lookahead_shuffling_invariance():
    """GROUND_TRUTH.md §0.2 & §6.5 mandatory lookahead shuffling test.

    Proves every decision at timestamp_ms <= t0 is bit-for-bit identical when ALL
    future frames > t0 are scrambled, adversarially mutated with giant fake arbs,
    or truncated entirely.
    """
    frames = _build_mixed_causal_stream(n_frames=28, seed=20261122)
    cfg = {"max_skew_ms": 250, "max_quote_age_ms": 1_000, "cooldown_ms": 100}
    orig = SPA.simulate_parity_stream_causal(frames, config=cfg)
    assert orig["n_trades"] >= 5  # Ensure non-trivial active stream

    rng = np.random.default_rng(9999)
    for cut_idx in (5, 13, 21):
        t0 = frames[cut_idx]["timestamp_ms"]
        orig_prefix = [d for d in orig["decisions"] if d["timestamp_ms"] <= t0]
        assert len(orig_prefix) > 0

        # 1. Adversarially scramble & mutate ALL future frames > t0
        mut_frames = copy.deepcopy(frames)
        future_slice = mut_frames[cut_idx + 1 :]
        perm = rng.permutation(len(future_slice))
        scrambled_future: List[Dict[str, Any]] = []
        for pos, src_i in enumerate(perm):
            f_copy = copy.deepcopy(future_slice[int(src_i)])
            new_ts = t0 + (pos + 1) * 250
            f_copy["timestamp_ms"] = new_ts
            # Inject extreme future parity & triangular spikes
            p_old = f_copy["parity"]
            c_old = p_old["call_quote"]
            p_old["call_quote"] = SPA.OptionQuote(
                **{**c_old.to_dict(), "bid": c_old.bid + 9_999.0, "ask": c_old.ask + 10_050.0, "timestamp_ms": new_ts}
            )
            p_old["put_quote"] = SPA.OptionQuote(**{**p_old["put_quote"].to_dict(), "timestamp_ms": new_ts})
            p_old["future_quote"] = SPA.FutureQuote(**{**p_old["future_quote"].to_dict(), "timestamp_ms": new_ts})
            f_copy["triangular"]["cycle_books"] = _make_btc_eth_usdc_cycle(
                ts_ms=new_ts, eth_usdc_l1_bid=4_500.0
            )
            scrambled_future.append(f_copy)

        mut_frames[cut_idx + 1 :] = scrambled_future
        mut_res = SPA.simulate_parity_stream_causal(mut_frames, config=cfg)
        mut_prefix = [d for d in mut_res["decisions"] if d["timestamp_ms"] <= t0]

        # Bit-for-bit equality check on serialized JSON and raw dicts
        assert mut_prefix == orig_prefix
        assert json.dumps(mut_prefix, sort_keys=True, allow_nan=False) == json.dumps(
            orig_prefix, sort_keys=True, allow_nan=False
        )

        # 2. Truncation invariance: feeding ONLY frames[:cut_idx + 1] must match bit-for-bit
        trunc_res = SPA.simulate_parity_stream_causal(frames[: cut_idx + 1], config=cfg)
        assert trunc_res["decisions"] == orig_prefix

    # 3. Fair-quote null control: random fair BS stream must produce 0 trades & 0 PnL
    rng_null = np.random.default_rng(777)
    null_frames = []
    for k in range(25):
        ts = 1_700_000_000_000 + k * 250
        s = float(100_000.0 * math.exp(float(rng_null.normal(0.0, 0.01))))
        cq, pq, fq, _, _, _ = _make_fair_parity_quotes(
            spot=s, strike=100_000.0, tte_years=0.25, rate=0.05, sigma=0.60,
            opt_half_spread=10.0, fut_half_spread=2.0, ts_ms=ts,
        )
        null_frames.append({"timestamp_ms": ts, "parity": {"call_quote": cq, "put_quote": pq, "future_quote": fq, "rate": 0.05}})
    null_sim = SPA.simulate_parity_stream_causal(null_frames, config=cfg)
    assert null_sim["n_trades"] == 0
    assert null_sim["total_net_profit_usd"] == 0.0


# ---------------------------------------------------------------------------
# 7. AST Static Zero-Network / Zero-Signing / Zero-I/O Safety Check
# ---------------------------------------------------------------------------
def test_synthetic_parity_arb_ast_zero_network_signing_io():
    mod_path = Path(SPA.__file__).resolve()
    src = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(src)

    # Pure Python stdlib + numpy only
    allowed_imports = {"__future__", "dataclasses", "math", "typing", "numpy"}
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module.split(".")[0])

    assert imported <= allowed_imports, f"Disallowed imports found: {imported - allowed_imports}"

    forbidden_calls = {"open", "exec", "eval", "__import__", "compile", "input", "print"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in forbidden_calls:
                raise AssertionError(f"Forbidden builtin call {node.func.id!r}")

    # Exclude module docstring and verify zero network / signing / I/O / key tokens in code
    code_lines = src.splitlines()
    doc_end = tree.body[0].end_lineno if (tree.body and isinstance(tree.body[0], ast.Expr)) else 0
    code_only = "\n".join(code_lines[doc_end:])
    for banned in (
        "requests",
        "urllib",
        "http.client",
        "httpx",
        "aiohttp",
        "websocket",
        "socket",
        "subprocess",
        "ccxt",
        "eth_account",
        "web3",
        "pathlib",
        "shutil",
        "os.environ",
        "private_key",
        "mnemonic",
        "secret_key",
        "api_key",
        "wallet",
        "sign_order",
        "send_order",
        "HL_EDGE.md",
        "trials.py",
        "state/",
        "data/",
    ):
        assert banned not in code_only, f"Forbidden token {banned!r} in executable code"
