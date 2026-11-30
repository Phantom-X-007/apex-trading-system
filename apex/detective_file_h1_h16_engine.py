"""Offline Detective File decisions and exact-decimal point-in-time replay.

Each scorer consumes observations already received by the decision timestamp.
Signal replay enforces that boundary before calling any scorer. See the Wave
40-A pending proposal for sign conventions, thresholds and the evidence gates.
"""
from __future__ import annotations

import csv
import hashlib
import hmac
import json
import random
import time
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timezone
from decimal import Context, Decimal, DecimalException, ROUND_CEILING, ROUND_FLOOR, localcontext
from pathlib import Path
from typing import Any, Mapping, Sequence

from apex import detective_funding_loops as funding
from apex import flow_calendar_desk as flow
from apex import real_mm_and_speed_holes as speed

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
SCHEMA = "apex.detective_file_h1_h16.v1"
HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS
DEVELOPMENT_START = 1_646_092_800_000  # 2022-03-01 00:00 UTC
DEVELOPMENT_END = 1_735_689_600_000  # 2025-01-01 00:00 UTC, exclusive
VALIDATION_START = DEVELOPMENT_END - 90 * DAY_MS
D = Decimal
ZERO, ONE, BPS = D(0), D(1), D(10000)
CALC = Context(prec=42)
_ROOT = Path(__file__).resolve().parents[1]

FAMILIES = {
    "trade_against_fakers": ("H1", "H2", "H3"),
    "own_the_venue": ("H4",),
    "funding_and_settlement": ("H5", "H6", "H7", "H8"),
    "predictable_flows": ("H9", "H10", "H11", "H12", "H13"),
    "speed_holes": ("H14", "H15", "H16"),
}
HOLES = tuple(hole for holes in FAMILIES.values() for hole in holes)
REPLAY_HOLES = HOLES[4:13]


def _number(value, name, minimum=None, maximum=None):
    return funding._decimal(value, name, minimum=minimum, maximum=maximum)


def _amount(value, name):
    return _number(value, name, ZERO)


def _positive(value, name):
    return funding._positive(value, name)


def _fraction(value, name):
    return _number(value, name, ZERO, ONE)


def _flag(value):
    if type(value) is not bool:
        raise ValueError("observation flag must be boolean")
    return value


def _timestamp(value):
    return funding._timestamp_ms(value, "timestamp")


def _clip(number):
    return max(ZERO, min(ONE, number))


def _wire(value):
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("non-finite Decimal wire value")
        text = format(value, "f") if value else "0"
        return text.rstrip("0").rstrip(".") if "." in text else text
    if value is None or type(value) in (bool, int, str):
        return value
    if isinstance(value, (tuple, list)):
        return [_wire(item) for item in value]
    if isinstance(value, dict) and all(type(key) is str for key in value):
        return {key: _wire(item) for key, item in value.items()}
    raise ValueError("invalid wire value")


def _hash(value):
    body = json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _h1(*, now_ms, volume_usd, unique_traders, baseline_volume_per_trader_usd,
        circular_flow_ratio, shared_funder_ratio, volume_multiple, holder_growth_ratio,
        round_repeat_ratio, perp_listed, observed_ms, enforcement_published_ms=None):
    funding._check_freshness(observed_ms, now_ms, HOUR_MS)
    trader_count = funding._integer(unique_traders, "unique_traders", minimum=1)
    multiple = (_amount(volume_usd, "volume_usd") / trader_count
                / _positive(baseline_volume_per_trader_usd, "baseline_volume_per_trader_usd"))
    growth = _number(holder_growth_ratio, "holder_growth_ratio", -ONE)
    surge = _amount(volume_multiple, "volume_multiple")
    components = {
        "volume_per_trader": _clip((multiple - 1) / 3),
        "circular_flows": _clip(_fraction(circular_flow_ratio, "circular_flow_ratio") / D("0.4")),
        "shared_funding": _clip(_fraction(shared_funder_ratio, "shared_funder_ratio") / D("0.6")),
        "volume_vs_holders": _clip((surge - 1) / 3) if growth <= D("0.01") else ZERO,
        "round_repeats": _clip(_fraction(round_repeat_ratio, "round_repeat_ratio") / D("0.6")),
    }
    enforcement = (enforcement_published_ms is not None
                   and _timestamp(enforcement_published_ms) <= now_ms)
    score = max(80 if enforcement else 0, sum(components.values()) * 20)
    active = _flag(perp_listed) and score >= 75
    veto = score >= 60
    return {
        "wash_components_0_1": components, "wash_score_0_100": D(score),
        "enforcement_trigger": enforcement, "meme_shield_veto": veto,
        "action": "SHORT_PERP_AND_BLACKLIST" if active else ("VETO_LONG_ONLY" if veto else "CLEAN"),
        "target_short_size_multiplier": (score - D(60)) / 40 if active else ZERO,
    }


def _h2(*, now_ms, total_supply, prev_cluster_balance, cluster_balance, largest_wallet_balance,
        previous_ms, observed_ms, perp_listed, short_open):
    supply = _positive(total_supply, "total_supply")
    current = _number(cluster_balance, "cluster_balance", ZERO, supply)
    previous = _number(prev_cluster_balance, "prev_cluster_balance", ZERO, supply)
    largest = _number(largest_wallet_balance, "largest_wallet_balance", ZERO, current)
    funding._check_freshness(observed_ms, now_ms, HOUR_MS)
    elapsed_ms = observed_ms - _timestamp(previous_ms)
    if not 0 < elapsed_ms <= DAY_MS:
        raise ValueError("invalid cluster observation interval")
    overhang = 100 * current / supply
    concentration = largest / current if current else ZERO
    velocity = max(ZERO, previous - current) * 100 * HOUR_MS / supply / elapsed_ms
    score = 100 * (_clip(overhang / 40) * D("0.4") + concentration * D("0.25")
                   + _clip(velocity / 4) * D("0.35"))
    listed, holding = _flag(perp_listed), _flag(short_open)
    signal = "FLAT"
    if holding and (overhang <= 5 or velocity >= 8):
        signal = "COVER_INTO_DUMP"
    elif not holding and listed and overhang >= 15 and velocity > 0 and score >= 60:
        signal = "SHORT_AHEAD_OF_UNLOAD"
    return {"bundler_overhang_pct": overhang, "largest_wallet_share": concentration,
            "unload_supply_pct_per_hour": velocity, "exit_imminence_score": score, "signal": signal}


def _model(cls, value):
    return cls(**value) if isinstance(value, Mapping) else value


def _h3(*, now_ms, state, plane, aggregate_public_book, adverse_selection_bp):
    if plane != "apex_trading" or not _flag(aggregate_public_book):
        raise ValueError("H3 requires isolated APEX inventory and a public aggregate book")
    state = _model(speed.H3MarketState, state)
    if state.venue not in {"hyperliquid_perp", "hyperliquid_xyz", "pumpswap", "raydium", "intafaced_native"}:
        raise ValueError("unsupported H3 venue")
    quote = speed.compute_h3_two_sided_quotes(state, now_ms)
    # Maker fees use the venue convention: a negative fee is a rebate.
    breakeven = 2 * (_amount(adverse_selection_bp, "adverse_selection_bp") + quote["maker_fee_bp"])
    quote["breakeven_spread_bp"] = max(ZERO, breakeven)
    quote["modeled_edge_bp"] = quote["quoted_spread_bp"] - breakeven
    quote["three_plane_isolated"] = True
    if quote["modeled_edge_bp"] <= 0:
        quote.update(guard_action="PULL_BOTH", bid_active=False, ask_active=False,
                     bid_price=None, ask_price=None, bid_size_units=ZERO, ask_size_units=ZERO,
                     bid_notional_usd=ZERO, ask_notional_usd=ZERO)
    return quote


def _h4(*, now_ms, hype_usd, maker_fraction, stake_hurdle_apr, hip3_annual_opex_usd,
        hip3_deployer_share, native_daily_volume_usd, native_capital_usd, native_annual_opex_usd,
        native_revenue_bp, launchpad_daily_volume_usd, launchpad_capital_usd,
        launchpad_annual_opex_usd, launchpad_creator_fee_bp, minimum_stake_hype=500_000):
    maker = _fraction(maker_fraction, "maker_fraction")
    stake = _positive(minimum_stake_hype, "minimum_stake_hype") * _positive(hype_usd, "hype_usd")
    hurdle = stake * _amount(stake_hurdle_apr, "stake_hurdle_apr") + _amount(hip3_annual_opex_usd, "hip3_annual_opex_usd")
    share = _fraction(hip3_deployer_share, "hip3_deployer_share")
    standard = (1-maker) * 9 + maker * 3
    growth = standard / 10
    routed = D("2.5")

    def breakeven(bp):
        return hurdle * BPS / (365 * bp) if bp > 0 else None

    def economics(volume, rate, cost, capital):
        profit = (_amount(volume, "daily_volume_usd") * 365 * _number(rate, "revenue_bp", ZERO, BPS)
                  / BPS - _amount(cost, "annual_opex_usd"))
        return profit, profit / _positive(capital, "committed_capital_usd")

    native_profit, native_roi = economics(native_daily_volume_usd, native_revenue_bp,
                                          native_annual_opex_usd, native_capital_usd)
    creator_profit, creator_roi = economics(launchpad_daily_volume_usd, launchpad_creator_fee_bp,
                                            launchpad_annual_opex_usd, launchpad_capital_usd)
    return {
        "stake_usd": stake, "annual_hurdle_usd": hurdle, "standard_weighted_fee_bp": standard,
        "growth_weighted_fee_bp": growth, "routed_builder_fee_bp": routed,
        "standard_daily_breakeven_usd": breakeven(standard * share),
        "growth_daily_breakeven_usd": breakeven(growth * share),
        "builder_fee_daily_breakeven_usd": breakeven(routed),
        "native_net_annual_usd": native_profit, "native_net_annual_roi": native_roi,
        "launchpad_net_annual_usd": creator_profit, "launchpad_net_annual_roi": creator_roi,
    }


def _h5(*, now_ms, cex_interval_h=8, slippage_side_bp="2", cex_slippage_side_bp="2", **inputs):
    if type(cex_interval_h) is not int or cex_interval_h not in (4, 8):
        raise ValueError("H5 requires a 4h or 8h settlement clock")
    result = asdict(funding.evaluate_h5_settlement_drift(
        now_ms=now_ms, cex_interval_h=cex_interval_h, slippage_side_bp=slippage_side_bp, **inputs))
    maker_fee, taker_fee = funding.VENUE_FEES_BP[result["cex_venue"]]
    hedge_slip = _amount(cex_slippage_side_bp, "cex_slippage_side_bp")
    for mode, fee in (("maker", maker_fee), ("taker", taker_fee)):
        net = result[f"expected_net_{mode}_bp"] - 2 * (fee + hedge_slip)
        result[f"expected_hedged_net_{mode}_bp"] = net if result["direction"] else ZERO
        result[f"tradeable_{mode}"] = bool(result["direction"] and net > 0)
    return result


def _h6(*, now_ms, rebalance_cost_bp="2", slippage_a_rt_bp="4", slippage_b_rt_bp="4",
        cex_schedule_known_ms=None, **inputs):
    if cex_schedule_known_ms is not None and _timestamp(cex_schedule_known_ms) > now_ms:
        raise ValueError("funding schedule is not yet public")
    if inputs.get("active_interval_a_h", 8) != inputs.get("base_interval_a_h", 8) and cex_schedule_known_ms is None:
        raise ValueError("an interval change requires a publication timestamp")
    result = asdict(funding.evaluate_h6_schedule_mismatch_carry(
        now_ms=now_ms, slippage_a_rt_bp=slippage_a_rt_bp, slippage_b_rt_bp=slippage_b_rt_bp,
        use_maker_for_gate=False, **inputs))
    rebalance = _amount(rebalance_cost_bp, "rebalance_cost_bp")
    # Compute exact modeled net from the per-settlement cash flows on each leg.
    spread = abs(result["rate_a"] - result["leg_b_settlements_in_window"] * result["rate_b"]) * BPS
    cost = (result["taker_4leg_fee_bp"] + _amount(slippage_a_rt_bp, "slippage_a_rt_bp")
            + _amount(slippage_b_rt_bp, "slippage_b_rt_bp")
            + _amount(inputs.get("basis_drift_haircut_bp", "2"), "basis_drift_haircut_bp")
            + rebalance)
    net = spread - cost
    holding_hours = D(result["exit_ms"] - result["entry_ms"]) / HOUR_MS
    result["net_after_rebalance_bp"] = net
    result["net_apr_on_gross_capital"] = net / (2 * BPS) * 8760 / holding_hours
    gate = _amount(inputs.get("min_net_capture_bp", "5"), "min_net_capture_bp")
    if now_ms > result["entry_ms"] or net < gate:
        result.update(action="SKIP", direction_leg_a=0)
    return result


def _h7(*, now_ms, spot_roundtrip_cost_bp="24", spot_borrow_available=False, **inputs):
    result = asdict(funding.evaluate_h7_funding_cap_dislocation(now_ms=now_ms, **inputs))
    cap = _positive(inputs.get("venue_cap_hourly", "0.005"), "venue_cap_hourly")
    previous = _number(inputs["prev_perp_spot_premium"], "prev_perp_spot_premium")
    current = _number(inputs["perp_spot_premium"], "perp_spot_premium")
    prior_rate = _number(inputs["prev_funding_rate_hourly"], "prev_funding_rate_hourly")
    rate = _number(inputs["funding_rate_hourly"], "funding_rate_hourly")
    net = result["expected_net_taker_bp"] - _amount(spot_roundtrip_cost_bp, "spot_roundtrip_cost_bp")
    can_short_spot = _flag(spot_borrow_available)
    if result["regime"] == "CAP_RELEASE_CONVERGENCE" and (
        abs(previous) <= cap or abs(prior_rate) < cap * D("0.9")
        or abs(rate) >= cap * D("0.9") or previous * current <= ZERO
    ):
        result.update(action="NO_SIGNAL", direction=0, regime="NO_CONFIRMED_CAP_RELEASE")
    if net <= 0 or (result["direction"] > 0 and not can_short_spot):
        if result["action"] == "ENTER_CONVERGENCE":
            result.update(action="NO_SIGNAL", direction=0)
    result["expected_hedged_net_taker_bp"] = net if result["direction"] else ZERO
    return result


def _h8(*, now_ms, hedge_venue_available, **inputs):
    return asdict(funding.evaluate_h8_new_listing_carry(
        now_ms=now_ms, hedge_venue_available=_flag(hedge_venue_available), **inputs))


def _h9(*, now_ms, event, **inputs):
    event = _model(flow.H9CalendarEvent, event)
    if _timestamp(event.announced_at_ms) > now_ms:
        return {"action": "INVISIBLE_FUTURE_EVENT", "direction": 0}
    return asdict(flow.evaluate_h9_tge_airdrop_short(event, now_ms=now_ms, **inputs))


def _h10(*, now_ms, **inputs):
    if _timestamp(inputs["announced_at_ms"]) > now_ms:
        return {"action": "INVISIBLE_FUTURE_EVENT", "direction": 0}
    return asdict(flow.evaluate_h10_spot_delisting_vs_hl(now_ms=now_ms, **inputs))


def _h11(*, now_ms, **inputs):
    if _timestamp(inputs["announced_at_ms"]) > now_ms:
        return {"action": "INVISIBLE_FUTURE_EVENT", "direction": 0}
    return asdict(flow.evaluate_h11_index_rebalance_flow(now_ms=now_ms, **inputs))


def _h12(*, now_ms, oi_surface, **inputs):
    strikes = tuple(_model(flow.OptionStrikeOI, row) for row in oi_surface)
    if len({strike.strike_price for strike in strikes}) != len(strikes):
        raise ValueError("duplicate expiry strikes")
    return asdict(flow.evaluate_h12_deribit_expiry_pin(now_ms=now_ms, oi_surface=strikes, **inputs))


def _h13(*, now_ms, arb=None, **inputs):
    announced = inputs.get("listing_announced_at_ms")
    if announced is not None and _timestamp(announced) > now_ms:
        inputs.pop("listing_announced_at_ms")
        inputs.pop("listing_trading_open_ms", None)
        inputs.pop("pre_pop_return_bp", None)
    # A calendar event alone cannot establish a tradeable perp or its depth.
    inputs.setdefault("hl_perp_available", False)
    inputs.setdefault("hl_depth_usd", ZERO)
    result = asdict(flow.evaluate_h13_korea_premium_and_upbit(now_ms=now_ms, **inputs))
    listing = result["m8_cex_sniper_signal"]
    result["listing_momentum_actionable"] = listing["eligible"]
    result["listing_direction"] = listing["direction"]
    result["listing_remaining_edge_bp"] = listing["remaining_pop_edge_bp"]
    result["arb_action"] = "FLAT"
    if arb is not None and _flag(arb["both_legs_prefunded"]):
        funding._check_freshness(arb["books_observed_ms"], now_ms, 30_000)
        fx = _positive(inputs["fx_krw_per_usd"], "fx_krw_per_usd")
        korea_bid = _positive(arb["upbit_bid_krw"], "upbit_bid_krw") / fx
        korea_ask = _positive(arb["upbit_ask_krw"], "upbit_ask_krw") / fx
        global_bid = _positive(arb["global_bid_usd"], "global_bid_usd")
        global_ask = _positive(arb["global_ask_usd"], "global_ask_usd")
        if korea_bid >= korea_ask or global_bid >= global_ask:
            raise ValueError("invalid H13 execution books")
        buy_global = korea_bid / global_ask - 1
        buy_korea = global_bid / korea_ask - 1
        net = max(buy_global, buy_korea) * BPS - _amount(arb["all_in_cost_bp"], "all_in_cost_bp")
        result["arb_net_bp"] = net
        if net > 0:
            result["arb_action"] = "BUY_GLOBAL_SELL_UPBIT" if buy_global > buy_korea else "BUY_UPBIT_SELL_GLOBAL"
    return result


def _h14(*, now_ms, opp, trigger_swap_observed_ms, public_post_swap, cex_bid, cex_ask):
    opp = _model(speed.H14BackrunOpportunity, opp)
    if (not _flag(public_post_swap) or not _flag(opp.is_backrun_only)
            or not _timestamp(trigger_swap_observed_ms) <= _timestamp(opp.pool_ts_ms) <= now_ms):
        raise ValueError("H14 requires an observed public swap and subsequent pool state")
    bid, ask = _positive(cex_bid, "cex_bid"), _positive(cex_ask, "cex_ask")
    if bid >= ask:
        raise ValueError("invalid hedge book")
    funding._check_freshness(opp.pool_ts_ms, now_ms, speed.H14BackrunConfig().max_quote_age_ms)
    funding._check_freshness(opp.cex_ts_ms, now_ms, speed.H14BackrunConfig().max_quote_age_ms)
    if opp.pool_type.upper() == "CPMM":
        pool = (_positive(opp.post_swap_quote_reserve, "post_swap_quote_reserve")
                / _positive(opp.post_swap_base_reserve, "post_swap_base_reserve"))
    else:
        pool = _positive(opp.post_swap_pool_price, "post_swap_pool_price")
    if bid <= pool <= ask:
        return {"action": "REJECT_NEGATIVE_EV", "net_profit_usd": ZERO}
    cheap_pool = pool < bid
    result = speed.evaluate_h14_backrun_arb(replace(opp, cex_ref_mid=bid if cheap_pool else ask), now_ms)
    result["buy_base_on_pool"] = cheap_pool
    return result


def _h15(*, now_ms, event, legs_holdable):
    if not _flag(legs_holdable):
        return {"action": "REJECT_LEGS_UNAVAILABLE"}
    event = _model(speed.H15CrossChainGapEvent, event)
    result = speed.evaluate_h15_cross_chain_gap(event, now_ms)
    result["buy_on_first_venue"] = result["buy_venue"] == event.venue_a
    return result


def _h16(*, now_ms, observation, quote):
    return speed.evaluate_h16_slow_prediction_market(
        _model(speed.H16OfficialFeedObservation, observation), _model(speed.H16MarketBookQuote, quote), now_ms)


_MODELS = dict(zip(HOLES, (_h1, _h2, _h3, _h4, _h5, _h6, _h7, _h8,
                           _h9, _h10, _h11, _h12, _h13, _h14, _h15, _h16), strict=True))
# Only library-owned enums are copied. Asset symbols, event and market identifiers,
# source names, addresses, free text and nested upstream payloads stay out.
_ENUM_FIELDS = {"action", "signal", "guard_action", "arb_action", "window_phase", "regime", "sentiment_regime",
                "dealer_gamma_regime"}
_SKIP_FIELDS = {"now_ms", "decision_ms", "decision_ts_ms", "capital_required_usd"}


def evaluate_signal(hole: str, inputs: Mapping[str, Any], *, now_ms: int) -> dict:
    """Score one arrival-stamped public observation and return a viewer-safe JSON object.

    Caller supplies only observations available at now_ms. For multi-observation
    histories use prove_signal_prefix, which filters by individual arrival time.
    """
    if hole not in _MODELS:
        raise ValueError("unknown Detective File signal")
    with localcontext(CALC):
        try:
            result = _MODELS[hole](now_ms=_timestamp(now_ms), **inputs)
            visible = {
                key: value for key, value in result.items()
                if key not in _SKIP_FIELDS and (
                    type(value) in (int, bool, Decimal) or key in _ENUM_FIELDS
                    or (key in {"bid_price", "ask_price"} and value is None)
                    or hole == "H4" or key == "wash_components_0_1"
                )
            }
            return _wire(visible)
        except (DecimalException, TypeError, AttributeError, KeyError) as exc:
            raise ValueError("invalid Detective File observation") from exc


@dataclass(frozen=True)
class SignalFrame:
    available_ms: int
    inputs: Mapping[str, Any]


def _signal_prefix(hole, frames, cutoff_ms):
    chosen = sorted((frame for frame in frames if _timestamp(frame.available_ms) <= cutoff_ms),
                    key=lambda frame: frame.available_ms)
    return [[frame.available_ms, evaluate_signal(hole, frame.inputs, now_ms=frame.available_ms)]
            for frame in chosen]


def prove_signal_prefix(hole: str, frames: Sequence[SignalFrame], *, cutoff_ms: int) -> dict:
    """Compare truncated, full, and shuffled/poisoned histories at the same cutoff."""
    cutoff = _timestamp(cutoff_ms)
    prefix = [frame for frame in frames if frame.available_ms <= cutoff]
    suffix = [SignalFrame(frame.available_ms, {"poison_future_payload": "NaN"})
              for frame in frames if frame.available_ms > cutoff]
    mutated = prefix + suffix + [SignalFrame(cutoff + 1, {"future": "Infinity"})]
    random.Random(20261130).shuffle(mutated)
    first = _signal_prefix(hole, frames, cutoff)
    truncated = _signal_prefix(hole, prefix, cutoff)
    shuffled = _signal_prefix(hole, mutated, cutoff)
    # Several candidates may arrive at the same timestamp. Their order is immaterial.
    hashes = [_hash(sorted(series, key=lambda item: (item[0], _hash(item[1]))))
              for series in (first, truncated, shuffled)]
    return {"prefix_count": len(first), "cutoff_ms": cutoff, "prefix_sha256": hashes[0],
            "shuffled_prefix_sha256": hashes[2], "prefix_verified": len(set(hashes)) == 1}
# The replay runs only on joined, arrival-stamped public records. In particular,
# a settlement archive does not supply fill depth or a tradeable hedge.
_DIRECTIONS = {
    "H5": ("tradeable_taker", True, "direction", 2),
    "H6": ("action", "ENTER_SCHEDULE_CARRY", "direction_leg_a", 2),
    "H7": ("action", "ENTER_CONVERGENCE", "direction", 2),
    "H8": ("action", "ENTER_HEDGED_CARRY", "direction_hl", 2),
    "H9": ("action", "SHORT_PRE_TGE", "direction", 1),
    "H10": ("action", "SHORT_HL_PERP", "direction", 1),
    "H12": ("action", "TRADE_TOWARD_MAGNET_PIN", "direction", 1),
    "H13": ("listing_momentum_actionable", True, "listing_direction", 1),
}


def _side(hole, signal):
    if hole == "H11":
        action = signal.get("action")
        return (signal["direction"], 1) if action in {"LONG_INCLUSION_FLOW", "SHORT_EXCLUSION_FLOW"} else (0, 1)
    gate, active_value, direction, legs = _DIRECTIONS[hole]
    return signal[direction] if signal.get(gate) == active_value else 0, legs


def _crossed_fill(quote, side, tick, slip, stress):
    bid, ask = _positive(quote[0], "bid"), _positive(quote[1], "ask")
    if bid >= ask:
        raise ValueError("fill book must have a positive spread")
    mid = (bid + ask) / 2
    width = (ask - bid) / 2
    price = mid + side * stress * (width + mid * slip / BPS)
    rounding = ROUND_CEILING if side > 0 else ROUND_FLOOR
    return _positive((price / tick).to_integral_value(rounding=rounding) * tick, "fill_price")


def _leg_return(leg, side, target_usd, stress):
    tick, lot = _positive(leg["tick"], "tick"), _positive(leg["lot"], "lot")
    slip = _amount(leg["slippage_bp"], "slippage_bp")
    entry = _crossed_fill((leg["entry_bid"], leg["entry_ask"]), side, tick, slip, stress)
    exit_price = _crossed_fill((leg["exit_bid"], leg["exit_ask"]), -side, tick, slip, stress)
    # Hold the normal-cost lot fixed when stressing that trade's execution costs.
    nominal = _crossed_fill((leg["entry_bid"], leg["entry_ask"]), side, tick, slip, 1)
    units = (target_usd / nominal / lot).to_integral_value(rounding=ROUND_FLOOR) * lot
    entry_usd, exit_usd = units * entry, units * exit_price
    minimum = max(D(10), _amount(leg["min_notional"], "min_notional"))
    nominal_exit = _crossed_fill((leg["exit_bid"], leg["exit_ask"]), -side, tick, slip, 1)
    if min(units * nominal, units * nominal_exit) < minimum:
        return None
    if (units * nominal > _amount(leg["entry_depth_usd"], "entry_depth_usd")
            or units * nominal_exit > _amount(leg["exit_depth_usd"], "exit_depth_usd")):
        return None
    fee = _amount(leg["fee_bp"], "fee_bp") / BPS
    funding_return = _number(leg["funding_return"], "funding_return")
    financing = _amount(leg["financing_bp"], "financing_bp") / BPS
    price_pnl = side * (exit_usd - entry_usd)
    return (price_pnl - side * units * nominal * funding_return
            - stress * (fee * (entry_usd + exit_usd) + entry_usd * financing))


def _trade_returns(hole, signal, legs):
    direction, expected_legs = _side(hole, signal)
    if len(legs) != expected_legs:
        raise ValueError("replay legs do not match the signal")
    budget = D(100) / expected_legs
    if not direction or _amount(signal.get("approved_notional_usd", budget), "approved_notional_usd") < budget:
        return None
    pnl = []
    for stress in (1, 2):
        legs_pnl = [_leg_return(leg, direction * (-1)**i, budget, stress) for i, leg in enumerate(legs)]
        if None in legs_pnl:
            return None
        pnl.append(sum(legs_pnl) / 100)
    return tuple(pnl)


def _sharpe(daily):
    mean = sum(daily) / len(daily)
    variance = sum((value - mean)**2 for value in daily) / (len(daily) - 1)
    return mean / variance.sqrt() * D(365).sqrt() if variance else None


def _equity_stats(daily):
    equity = peak = ONE
    drawdown = ZERO
    for value in daily:
        equity *= max(ZERO, ONE + value)
        peak = max(peak, equity)
        drawdown = max(drawdown, 1 - equity / peak)
    return equity - 1, equity**(D(365)/len(daily)) - 1, drawdown


def _read_replay_rows(path, end):
    columns = ["decision_ms", "entry_ms", "exit_ms", "signal_json", "legs_json"]
    if path.suffix == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                if DEVELOPMENT_START <= int(row["decision_ms"]) < end:
                    yield {key: row[key] for key in columns}
    elif path.suffix == ".parquet":
        import pyarrow.parquet as parquet

        dataset = parquet.read_table(
            path, columns=columns,
            filters=[("decision_ms", ">=", DEVELOPMENT_START), ("decision_ms", "<", end)],
        )
        yield from dataset.to_pylist()
    else:
        raise ValueError("replay requires .csv or .parquet")


def _json(data):
    def reject_nonfinite(_value):
        raise ValueError("non-finite JSON numeric value")
    return json.loads(data, parse_float=Decimal, parse_constant=reject_nonfinite)


def _within_trade_window(hole, signal, decision, entry, exit_ms):
    if hole == "H5":
        settlement = signal["settlement_ms"]
        end = settlement if signal["window_phase"] == "PRE_SETTLEMENT" else settlement + HOUR_MS
        return exit_ms <= end and exit_ms <= decision + HOUR_MS
    if hole == "H6":
        return signal["entry_ms"] <= entry < signal["leg_a_settlement_ms"] < exit_ms <= signal["exit_ms"]
    return True


def replay_development_file(hole: str, path: Path | str, *, now_ms: int = DEVELOPMENT_END) -> dict:
    """Replay one normalized public archive or verification fixture.

    Required CSV/Parquet columns are integer UTC decision_ms, entry_ms and
    exit_ms, signal_json (kwargs of evaluate_signal) and legs_json. Use one book
    for H9-H13 and two opposite books for H5-H8, in signal-leg order. Each book
    includes entry_bid/ask, exit_bid/ask, tick, lot, min_notional, entry/exit_depth_usd,
    fee_bp, slippage_bp, funding_return (settled rates, positive long pays)
    and financing_bp over the holding window. Market snapshots for those fills
    must correspond to the stated UTC timestamps. The replay uses exactly this
    supplied cohort. Use the protected registry before supplying real records.
    """
    if hole not in REPLAY_HOLES:
        raise ValueError("hole has no historical replay contract")
    end = min(DEVELOPMENT_END, _timestamp(now_ms))
    if end < VALIDATION_START + DAY_MS:
        raise ValueError("development validation is still incomplete")
    end -= end % DAY_MS
    rows = sorted(_read_replay_rows(Path(path), end),
                  key=lambda row: (int(row["decision_ms"]), int(row["entry_ms"]),
                                   int(row["exit_ms"]), row["signal_json"]))
    days = (end - DEVELOPMENT_START) // DAY_MS
    normal = [ZERO] * days
    stress = [ZERO] * days
    frames = []
    rejected = trades = validation_trades = 0
    last_exit = 0
    with localcontext(CALC):
        for row in rows:
            try:
                decision, entry, exit_ms = (int(row[key]) for key in ("decision_ms", "entry_ms", "exit_ms"))
                if not decision < entry < exit_ms < end or decision < VALIDATION_START <= exit_ms:
                    rejected += 1
                    continue
                inputs = _json(row["signal_json"])
                signal = evaluate_signal(hole, inputs, now_ms=decision)
                frames.append(SignalFrame(decision, inputs))
                if decision < last_exit:
                    continue
                if not _within_trade_window(hole, signal, decision, entry, exit_ms):
                    rejected += 1
                    continue
                returns = _trade_returns(hole, signal, _json(row["legs_json"]))
                if returns is None:
                    continue
            except (KeyError, TypeError, ValueError, DecimalException):
                rejected += 1
                continue
            day = (exit_ms - DEVELOPMENT_START) // DAY_MS
            normal[day] = (1 + normal[day]) * (1 + returns[0]) - 1
            stress[day] = (1 + stress[day]) * (1 + returns[1]) - 1
            last_exit = exit_ms
            trades += 1
            validation_trades += int(decision >= VALIDATION_START)
        gross, cagr, max_dd = _equity_stats(normal)
        net_stress, _, _ = _equity_stats(stress)
        validation_day = (VALIDATION_START - DEVELOPMENT_START) // DAY_MS
        validation = normal[validation_day:]
        train_proof = prove_signal_prefix(hole, frames, cutoff_ms=VALIDATION_START - 1)
        return _wire({
            "development_start_ms": DEVELOPMENT_START, "development_end_ms": end,
            "validation_start_ms": VALIDATION_START, "official_holdout_opened": False,
            "sample_count": len(frames), "rejected_rows": rejected, "trade_count": trades,
            "validation_trade_count": validation_trades, "full_sharpe": _sharpe(normal),
            "oos_sharpe": _sharpe(validation) if len(validation) > 1 else None,
            "cagr": cagr, "max_drawdown": max_dd, "net_return": gross,
            "stress_net_return": net_stress, "stress_2x_cost_sharpe": _sharpe(stress),
            **train_proof,
        })


def _upbit_frame(directory, now):
    try:
        doc = _json((directory / "venue_measurements.json").read_text(encoding="utf-8-sig"))
        upbit = doc["upbit_kimchi"]
        if (doc["schema"] != "apex.venue_measurements_live.v1"
                or doc["read_only_public_data"] is not True or doc["live_order_capable"] is not False
                or doc["paper_shadow_only"] is not True or upbit["available"] is not True
                or upbit["data_origin"] != "live_public"):
            return None
        observed = _timestamp(doc["now_ms"])
        funding._check_freshness(observed, now, HOUR_MS)
        hour = datetime.fromisoformat(upbit["hour_utc"])
        if hour.utcoffset() != timezone.utc.utcoffset(None) or hour.minute or hour.second or hour.microsecond:
            return None
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        delta = hour - epoch
        closed_ms = delta.days * DAY_MS + delta.seconds * 1000 + HOUR_MS
        if not closed_ms <= observed <= now < closed_ms + HOUR_MS:
            return None
        utc_day = date.fromordinal(epoch.date().toordinal() + now // DAY_MS)
        if not 0 <= (utc_day - date.fromisoformat(upbit["usdkrw_fixing_date"])).days <= 5:
            return None
        with localcontext(CALC):
            global_usd = _positive(upbit["btc_usdt"], "btc_usdt") * _positive(upbit["usdt_usd"], "usdt_usd")
        return SignalFrame(observed, {
            "coin": "BTC", "telemetry_timestamp_ms": observed,
            "upbit_price_krw": upbit["btc_krw"], "fx_krw_per_usd": upbit["usdkrw_daily_reference"],
            "global_price_usd": global_usd, "max_age_ms": HOUR_MS,
        })
    except (OSError, KeyError, TypeError, ValueError, DecimalException):
        return None


_ARCHIVES = {
    "H5": ("funding", "live_hl", "hl/tape/bbo"),
    "H6": ("funding", "funding_raw", "archive", "hl/tape/bbo"),
    "H7": ("hl/carry", "hl/premium_m", "hl/tape/bbo", "binance_spot"),
    "H8": ("notices/listings.parquet", "live_hl", "hl/tape/bbo"),
    "H9": ("unlocks", "hl/tape/bbo"),
    "H10": ("notices/notices.parquet", "hl/tape/bbo"),
    "H11": ("events/stocks", "hl/xyz"),
    "H12": ("deribit",),
    "H13": ("wide/upbit", "wide/krw.parquet", "binance_spot", "notices/listings.parquet"),
}


def _registered_holes():
    try:
        registry = (_ROOT / "docs" / "HL_EDGE.md").read_text(encoding="utf-8")
    except OSError:
        return set()
    return {hole for hole in REPLAY_HOLES if f"**Wave 40-A {hole}:**" in registry}


def build_detective_file_snapshot(*, data_dir=None, state_dir=None, now_ms=None) -> dict:
    now = time.time_ns() // 1_000_000 if now_ms is None else _timestamp(now_ms)
    data = _ROOT / "data" if data_dir is None else Path(data_dir)
    state = _ROOT / "state" if state_dir is None else Path(state_dir)
    registered = _registered_holes()
    holes = {hole: {"signal": None, "status": "AWAITING_PUBLIC_INPUT"} for hole in HOLES}
    proofs = {}
    frame = _upbit_frame(state, now)
    if frame is not None:
        try:
            holes["H13"]["signal"] = evaluate_signal("H13", frame.inputs, now_ms=now)
            holes["H13"]["status"] = "PUBLIC_MEASUREMENT_AVAILABLE"
            proofs["H13_public_measurement"] = prove_signal_prefix("H13", [frame], cutoff_ms=frame.available_ms)
        except ValueError:
            pass

    ranks = []
    for hole, sources in _ARCHIVES.items():
        observed_sources = [source for source in sources if (data / source).exists()]
        cohort = next((path for suffix in ("parquet", "csv")
                       if (path := data / "detective" / f"{hole.lower()}.{suffix}").is_file()), None)
        research = {"status": "UNREGISTERED" if hole not in registered else "MISSING_MATCHED_ARCHIVE",
                    "local_sources_present": observed_sources, "metrics": None}
        holes[hole]["research"] = research
        if cohort is not None and hole in registered:
            try:
                stats = replay_development_file(hole, cohort, now_ms=now)
            except (OSError, ValueError, ImportError):
                research["status"] = "REPLAY_INPUT_REJECTED"
                continue
            if not stats["sample_count"]:
                research["status"] = "NO_ELIGIBLE_ARCHIVE_ROWS"
                continue
            research.update(status="DEVELOPMENT_REPLAYED", metrics=stats)
            proofs[hole] = {key: stats[key] for key in ("prefix_sha256", "shuffled_prefix_sha256",
                                                       "prefix_count", "prefix_verified", "cutoff_ms")}
            if stats["oos_sharpe"] is not None:
                ranks.append((D(stats["oos_sharpe"]), hole))
    ranks.sort(key=lambda item: (-item[0], HOLES.index(item[1])))
    contents = {
        "schema": SCHEMA, "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE, "viewer_safe": True, "hard_lines_1_5_clean": True,
        "families": _wire(FAMILIES), "holes": holes,
        "summary": {
            "holes_total": len(HOLES), "holes_implemented": len(_MODELS),
            "real_data_backtested_count": sum(hole["research"]["metrics"] is not None
                                             for hole in holes.values() if "research" in hole),
            "actionable_live_signals": 0,
            "top_ranked_holes": [hole for _, hole in ranks],
            "prefix_sha256": proofs,
        },
    }
    snapshot = {**contents, "content_sha256": _hash(contents), "now_ms": now}
    return {**snapshot, "snapshot_sha256": _hash(snapshot)}


def verify_detective_file_snapshot(doc: dict) -> bool:
    """Verify canonical content and envelope integrity with zero-float JSON."""
    try:
        if (type(doc) is not dict or doc["schema"] != SCHEMA or doc["paper_shadow_only"] is not True
                or doc["live_order_capable"] is not False or doc["viewer_safe"] is not True
                or doc["hard_lines_1_5_clean"] is not True
                or set(doc["holes"]) != set(HOLES) or doc["families"] != _wire(FAMILIES)):
            return False
        _timestamp(doc["now_ms"])
        envelope = {k: v for k, v in doc.items() if k != "snapshot_sha256"}
        if _wire(envelope) != envelope:
            return False
        contents = {k: v for k, v in envelope.items() if k not in {"now_ms", "content_sha256"}}
        return (hmac.compare_digest(_hash(contents), doc["content_sha256"])
                and hmac.compare_digest(_hash(envelope), doc["snapshot_sha256"]))
    except (TypeError, ValueError, KeyError, DecimalException, RecursionError):
        return False
