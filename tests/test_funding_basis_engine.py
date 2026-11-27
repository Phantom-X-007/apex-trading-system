import json
import subprocess
import sys
from dataclasses import asdict, replace
from decimal import Decimal as D, ROUND_UP, localcontext
from pathlib import Path

import pytest

from apex import funding_basis_engine as engine
from apex.replay_harness import prove_causality


HOUR = 3_600_000
NOW = 1_767_355_200_000  # Friday, 2026-01-02 12:00 UTC
ADDRESS = "0x" + "ab" * 20


def quote(**changes):
    return replace(engine.VenueFundingQuote(
        venue="hyperliquid", symbol="BTC", cadence_hours=1,
        funding_rate_per_period=D("0.0002"), mark_price=D("101"),
        index_price=D("100"), spot_price=D("100"), open_interest_usd=D("5000000"),
        l2_depth_10bps_usd=D("100000"), maker_fee_bps=D("2"),
        taker_fee_bps=D("5"), borrow_apr_pct=D("3"), adl_quantile=D("0.2"),
        timestamp_ms=NOW,
    ), **changes)


def history(*quotes):
    return [replace(q, timestamp_ms=q.timestamp_ms - q.cadence_hours * HOUR)
            for q in quotes] + list(quotes)


def score(*quotes, **config):
    return engine.score_carry_opportunities(
        engine.analyze_funding_surface(history(*quotes), now_ms=NOW),
        now_ms=NOW, **config,
    )


def find(opportunities, archetype):
    return next(item for item in opportunities if item.archetype == archetype)


def binance(**changes):
    return replace(quote(venue="binance", cadence_hours=8,
                         funding_rate_per_period=D("0.0008")), **changes)


def limits(**changes):
    return replace(engine.AllocationLimits(max_gross_carry_usd=D("1000")), **changes)


def allocate(opps, **kwargs):
    kwargs.setdefault("limits", limits())
    kwargs.setdefault("now_ms", NOW)
    return engine.allocate_carry_portfolio(opps, **kwargs)


def position(op, amount="600"):
    return engine.CarryPosition(op.opportunity_id, op.symbol,
                                tuple(leg.venue for leg in op.legs), D(amount))


@pytest.mark.parametrize(("venue", "cadence", "rate", "expected"), [
    ("hyperliquid", 1, "0.0002", "175.2"), ("binance", 8, "0.0008", "87.6"),
    ("bybit", 4, "-0.0004", "-87.6"), ("okx", 2, "0.0002", "87.6"),
])
def test_annualization_uses_explicit_cadence(venue, cadence, rate, expected):
    surface, = engine.analyze_funding_surface(
        [quote(venue=venue, cadence_hours=cadence, funding_rate_per_period=D(rate))],
        now_ms=NOW,
    )
    assert surface.funding_apr_pct == D(expected)
    assert surface.basis_bps == D("100")
    assert surface.basis_annualized_pct == D(8760) / cadence


def test_calendar_basis_annualizes_to_expiry():
    surface, = engine.analyze_funding_surface(
        [binance(maturity_ms=NOW + 24 * HOUR, funding_rate_per_period=0)], now_ms=NOW,
    )
    assert surface.hours_to_maturity == D(24)
    assert surface.basis_annualized_pct == D(365)
    assert surface.funding_apr_pct == 0


def test_ewma_is_causal_and_time_weighted():
    first = quote(timestamp_ms=NOW - HOUR, funding_rate_per_period=D("-0.0002"))
    surface, = engine.analyze_funding_surface([quote(), first], now_ms=NOW)
    assert surface.ewma_funding_apr_pct[1] == 0
    assert surface.ewma_funding_apr_pct[8] < 0
    assert surface.ewma_funding_apr_pct[24] < surface.ewma_funding_apr_pct[8]
    assert surface.ewma_funding_apr_pct[168] < surface.ewma_funding_apr_pct[24]
    assert surface.negative_rate_probability == D("0.5")
    assert surface.sign_flip_probability == 1
    with localcontext() as ctx:
        ctx.prec = 50
        assert surface.realized_funding_vol_pct == D("0.0002") * D(8760).sqrt() * 100


def test_rolling_statistics_exclude_old_samples():
    old = quote(timestamp_ms=NOW - 169 * HOUR, funding_rate_per_period=D("-0.001"))
    surface, = engine.analyze_funding_surface(history(quote()) + [old], now_ms=NOW)
    assert surface.funding_samples == 2
    assert surface.negative_rate_probability == 0


@pytest.mark.parametrize(("at", "depth", "weekend", "low"), [
    (NOW, "100000", False, False), (NOW + 24 * HOUR, "100000", True, False),
    (NOW, "5000", False, True), (NOW + 24 * HOUR, "5000", True, True),
])
def test_weekend_and_depth_hazards(at, depth, weekend, low):
    surface, = engine.analyze_funding_surface(
        [quote(timestamp_ms=at, l2_depth_10bps_usd=D(depth))], now_ms=at,
    )
    assert (surface.utc_weekend, surface.low_liquidity) == (weekend, low)
    assert surface.carry_hazard == (weekend or low)


@pytest.mark.parametrize("changes", [
    {"mark_price": "NaN"}, {"index_price": "Infinity"}, {"spot_price": 0},
    {"open_interest_usd": -1}, {"funding_rate_per_period": "-Infinity"},
    {"funding_rate_per_period": 0.001}, {"borrow_apr_pct": -1}, {"adl_quantile": "1.01"},
    {"adl_quantile": "-0.01"}, {"cadence_hours": 8}, {"cadence_hours": True},
    {"timestamp_ms": NOW + 1}, {"timestamp_ms": "bad"}, {"taker_fee_bps": "NaN"},
    {"maker_fee_bps": None}, {"l2_depth_10bps_usd": -1}, {"venue": ""},
    {"funding_rate_per_period": "0.04001"}, {"funding_rate_per_period": "-0.04001"},
    {"venue": "binance", "cadence_hours": 5},
    {"maturity_ms": NOW + HOUR, "funding_rate_per_period": "0.001"},
])
def test_corrupt_quote_rejected(changes):
    with pytest.raises(ValueError):
        engine.analyze_funding_surface([quote(**changes)], now_ms=NOW)


def test_missing_quote_field_and_conflicting_duplicate_are_invalid():
    incomplete = asdict(quote())
    del incomplete["spot_price"]
    for observations in ([incomplete], [quote(), quote(mark_price=102)]):
        with pytest.raises(ValueError):
            engine.analyze_funding_surface(observations, now_ms=NOW)


@pytest.mark.parametrize("key", ["privateKey", "api-secret", "SECRET", "passphrase",
                                 "access_token", "mnemonic", "apiKey"])
def test_forbidden_keys_are_refused_without_echoing_value(key):
    observations = [{**asdict(quote()), key: "never-echo-this"}]
    with pytest.raises(ValueError, match="forbidden key") as error:
        engine.build_funding_basis_snapshot(observations, now_ms=NOW)
    assert "never-echo-this" not in str(error.value)


@pytest.mark.parametrize("rate", ["0.04", "-0.04"])
def test_hyperliquid_research_bound_and_measured_native_cap(rate):
    q = quote(funding_rate_per_period=D(rate))
    surface, = engine.analyze_funding_surface(history(q), now_ms=NOW)
    assert surface.funding_apr_pct.copy_abs() == D("35040")
    assert all("NATIVE_FUNDING_CAP_EXCEEDED" in item.rejection_reasons for item in score(q))


def test_independent_margin_never_nets_and_friction_is_exact():
    op = find(score(quote(), binance(), holding_hours=D(120)), "CROSS_VENUE_FUNDING_ARB")
    assert tuple(leg.venue for leg in op.legs) == ("binance", "hyperliquid")
    assert [leg.isolated_margin_usd for leg in op.legs] == [D("200"), D("200")]
    assert [leg.wick_buffer_usd for leg in op.legs] == [D("300"), D("300")]
    assert op.total_deployed_capital_usd == D(1000)
    assert op.gross_apr_pct == D("87.6")
    assert op.round_trip_fee_usd == D(2)
    assert op.round_trip_slippage_usd == D("0.436")
    assert op.round_trip_friction_usd == D("2.436")
    assert op.net_apr_pct == D("69.8172")
    assert op.breakeven_hours == D("24.36")
    assert op.liquidation_buffer_pct >= 30
    assert op.eligible


def test_long_spot_cash_margin_and_reverse_borrow():
    carry = find(score(quote()), "CARRY_SPOT_PERP")
    reverse = find(score(quote(funding_rate_per_period=D("-0.0002")), holding_hours=D(120)),
                   "REVERSE_CARRY")
    assert [leg.side for leg in carry.legs] == ["LONG", "SHORT"]
    assert [leg.kind for leg in reverse.legs] == ["PERP", "SPOT"]
    assert carry.total_deployed_capital_usd == D(1800)
    assert reverse.total_deployed_capital_usd == D(1000)
    assert carry.borrow_apr_pct == 0
    assert reverse.borrow_apr_pct == D(3)
    assert reverse.net_apr_pct == D("154.4172")


def test_capital_efficiency_uses_full_deployed_cash():
    carry = find(score(quote(), holding_hours=D(120)), "CARRY_SPOT_PERP")
    assert carry.net_apr_pct == D("87.454")


def test_liquidation_distance_accounts_for_rising_short_leg_maintenance():
    op = find(score(quote(), binance(), wick_buffer_pct=D(100)), "CROSS_VENUE_FUNDING_ARB")
    assert op.legs[0].liquidation_buffer_pct > op.legs[1].liquidation_buffer_pct >= 100
    assert op.total_deployed_capital_usd == D(2400)


def test_spot_book_and_taker_fees_can_be_supplied_separately():
    alt = quote(spot_l2_depth_10bps_usd=D("50000"), spot_taker_fee_bps=D(8))
    op = find(score(alt), "CARRY_SPOT_PERP")
    assert op.round_trip_fee_usd == D("2.6")
    assert op.round_trip_slippage_usd == D("0.454")


def test_adl_threshold_and_volatility_deductions():
    good = find(score(quote(adl_quantile=D("0.699"))), "CARRY_SPOT_PERP")
    ranked = find(score(quote(adl_quantile=D("0.70"))), "CARRY_SPOT_PERP")
    assert ranked.adl_penalty_apr_pct == 1
    assert ranked.net_apr_pct < good.net_apr_pct
    q = quote()
    hi_vol = engine.analyze_funding_surface(
        [replace(q, timestamp_ms=NOW-HOUR, funding_rate_per_period=D("-0.0002")), q],
        now_ms=NOW,
    )
    op = find(engine.score_carry_opportunities(hi_vol, now_ms=NOW), "CARRY_SPOT_PERP")
    assert op.funding_vol_haircut_apr_pct > 0
    assert op.carry_to_vol_ratio > 0
    assert op.net_apr_pct < good.net_apr_pct


def test_calendar_spot_and_perp_hedges_use_remaining_term():
    future = binance(maturity_ms=NOW+24*HOUR, mark_price=105, funding_rate_per_period=0)
    opportunities = score(quote(), future)
    pairs = [op for op in opportunities if op.archetype == "CALENDAR_BASIS" and
             op.legs[1].kind == "DATED"]
    spot = next(op for op in pairs if op.legs[0].kind == "SPOT")
    perp = next(op for op in pairs if op.legs[0].kind == "PERP")
    assert spot.holding_hours == perp.holding_hours == D(24)
    assert spot.gross_apr_pct == D(1825)
    with localcontext() as ctx:
        ctx.prec = 50
        assert perp.gross_apr_pct == D(4) / 101 * 365 * 100 - D("175.2")
    assert spot.eligible and perp.eligible


def test_backwardation_supports_short_spot_and_long_future():
    future = binance(maturity_ms=NOW+24*HOUR, mark_price=97, funding_rate_per_period=0)
    op = next(op for op in score(future) if op.archetype == "CALENDAR_BASIS" and op.eligible)
    assert [(leg.kind, leg.side) for leg in op.legs] == [("DATED", "LONG"), ("SPOT", "SHORT")]
    assert op.borrow_apr_pct == D(3)


def test_stale_expired_thin_and_unseasoned_opportunities_fail_closed():
    stale = binance(timestamp_ms=NOW - HOUR)
    expired = binance(maturity_ms=NOW, funding_rate_per_period=0)
    thin = quote(l2_depth_10bps_usd=D(900), open_interest_usd=0)
    ops = score(stale, expired, thin)
    assert any("STALE_QUOTE" in op.rejection_reasons for op in ops)
    assert any("EXPIRED_CONTRACT" in op.rejection_reasons for op in ops)
    assert any("INSUFFICIENT_DEPTH" in op.rejection_reasons for op in ops)
    assert any("NO_OPEN_INTEREST" in op.rejection_reasons for op in ops)
    assert all(not op.eligible for op in ops)
    surface = engine.analyze_funding_surface([quote()], now_ms=NOW)
    op = find(engine.score_carry_opportunities(surface, now_ms=NOW), "CARRY_SPOT_PERP")
    assert "INSUFFICIENT_FUNDING_HISTORY" in op.rejection_reasons


@pytest.mark.parametrize(("defcon", "gross"), [
    ("DEFCON_5_CALM", "1000"), ("DEFCON_4_GUARDED", "750"),
    ("DEFCON_3_ELEVATED", "500"), ("DEFCON_2_SEVERE", "0"),
    ("DEFCON_1_EMERGENCY", "0"),
])
def test_defcon_entry_ladder(defcon, gross):
    op = find(score(quote()), "CARRY_SPOT_PERP")
    result = allocate([op], defcon=defcon)
    assert result.gross_target_usd == D(gross)
    assert result.gross_target_usd + result.unallocated_gross_usd == result.gross_budget_usd


@pytest.mark.parametrize(("defcon", "target"), [
    ("DEFCON_2_SEVERE", "100"), ("DEFCON_1_EMERGENCY", "0"),
])
def test_reduce_only_even_without_valid_telemetry(defcon, target):
    op = find(score(quote()), "CARRY_SPOT_PERP")
    result = allocate([], defcon=defcon, current_positions=[position(op, "400")],
                      limits=limits(max_gross_carry_usd=D("10000")))
    allocation, = result.allocations
    assert allocation.target_notional_usd == D(target)
    assert allocation.delta_notional_usd == D(target) - 400
    assert allocation.reduce_only


def test_staleness_rechecked_at_allocation_and_can_flatten():
    op = find(score(quote()), "CARRY_SPOT_PERP")
    result = allocate([op], now_ms=NOW + HOUR, current_positions=[position(op, "1.01")])
    allocation, = result.allocations
    assert allocation.delta_notional_usd == D("-1.01")
    assert allocation.reduce_only


@pytest.mark.parametrize("opportunities", [None, [None]])
def test_invalid_opportunities_cannot_prevent_reduction(opportunities):
    op = find(score(quote()), "CARRY_SPOT_PERP")
    result = allocate(opportunities, current_positions=[position(op, "8")])
    assert result.allocations[0].delta_notional_usd == D(-8)
    assert result.risk_warnings == ("INVALID_OPPORTUNITY",)


def test_nonfinite_previously_scored_metrics_cannot_add_risk():
    op = find(score(quote()), "CARRY_SPOT_PERP")
    result = allocate([replace(op, net_apr_pct=D("NaN"))], current_positions=[position(op)])
    assert result.allocations[0].reduce_only
    assert result.gross_target_usd == 0
    assert result.risk_warnings == ("INVALID_OPPORTUNITY",)


def test_portfolio_concentration_counts_both_legs_and_conserves_cents():
    btc = find(score(quote()), "CARRY_SPOT_PERP")
    eth = find(score(quote(symbol="ETH"), binance(symbol="ETH")), "CROSS_VENUE_FUNDING_ARB")
    sol = find(score(binance(symbol="SOL")), "CARRY_SPOT_PERP")
    conf = limits(max_gross_carry_usd=D("1000.01"), max_asset_share=D("0.40"),
                  max_venue_share=D("0.60"))
    result = allocate([sol, btc, eth], limits=conf)
    assert max(result.asset_gross_usd.values()) <= D("400.004")
    assert max(result.venue_gross_usd.values()) <= D("600.006")
    assert result.gross_target_usd + result.unallocated_gross_usd == D("1000.01")
    assert sum(result.asset_gross_usd.values()) == sum(result.venue_gross_usd.values()) == result.gross_target_usd
    assert result == allocate([eth, sol, btc], limits=conf)


@pytest.mark.parametrize("changes", [
    {"min_net_apr_pct": 100}, {"max_breakeven_hours": 1},
    {"min_liquidation_buffer_pct": 90},
])
def test_allocator_economics_filters(changes):
    op = find(score(quote()), "CARRY_SPOT_PERP")
    assert allocate([op], limits=limits(**changes)).gross_target_usd == 0


def test_snapshot_canonical_hash_redacts_and_detects_tampering():
    rows = history(quote(symbol="MEME-" + ADDRESS), binance(symbol="MEME-" + ADDRESS))
    snapshot = engine.build_funding_basis_snapshot(rows, now_ms=NOW)
    assert snapshot == engine.build_funding_basis_snapshot(reversed(rows), now_ms=NOW)
    assert snapshot["schema"] == "apex.funding_basis.v1"
    assert snapshot["paper_shadow_only"] and not snapshot["live_order_capable"]
    assert ADDRESS not in json.dumps(snapshot)
    assert "[redacted]" in json.dumps(snapshot)
    assert engine.verify_funding_basis_snapshot(snapshot)
    snapshot["summary"]["surface_count"] += 1
    assert not engine.verify_funding_basis_snapshot(snapshot)


def test_address_redaction_preserves_distinct_identities_and_replay_consistency():
    first = quote(symbol=ADDRESS)
    second = quote(symbol="0x" + "cd" * 20)
    rows = [asdict(q) for q in history(first, second)]
    snapshot = engine.build_funding_basis_snapshot(rows, now_ms=NOW)
    assert snapshot["summary"]["surface_count"] == 2
    assert engine.funding_basis_digest_series([{"now_ms": NOW, "quotes": rows}]) == [
        int(snapshot["content_sha256"], 16),
    ]


def test_snapshot_round_trips_a_symbol_that_matches_a_sensitive_field_name():
    snapshot = engine.build_funding_basis_snapshot(history(quote(symbol="KEY")), now_ms=NOW)
    assert snapshot["summary"]["gross_target_usd"] != "0"
    assert engine.verify_funding_basis_snapshot(snapshot)


def test_degraded_snapshot_preserves_reductions():
    op = find(score(quote()), "CARRY_SPOT_PERP")
    snapshot = engine.build_funding_basis_snapshot([quote(spot_price="NaN")], now_ms=NOW,
        defcon="DEFCON_1_EMERGENCY", current_positions=[position(op)])
    assert snapshot["risk_warnings"] == ["INVALID_TELEMETRY"]
    assert snapshot["allocations"]["allocations"][0]["delta_notional_usd"] == "-600"
    assert engine.verify_funding_basis_snapshot(snapshot)


def replay_bars():
    return [{"now_ms": NOW + i * HOUR, "quotes": [
        asdict(quote(timestamp_ms=NOW+i*HOUR, funding_rate_per_period=D(i+1)/10000)),
        asdict(binance(timestamp_ms=NOW+i*HOUR)),
    ]} for i in range(5)]


def test_replay_proves_every_prefix_and_detects_a_lookahead_leak():
    bars = replay_bars()
    proof = prove_causality(engine.funding_basis_digest_series, bars)
    assert proof["passed"]
    assert set(proof["prefix_sha256"]) == {1, 2, 3, 4}
    assert all(len(digest) == 64 for digest in proof["prefix_sha256"].values())

    def leaking(rows):
        digests = engine.funding_basis_digest_series(rows)
        return digests[1:] + digests[-1:]

    negative_control = prove_causality(leaking, bars)
    assert not negative_control["passed"]
    assert negative_control["offending_index"] == 0


def test_decimal_context_is_isolated():
    rows = history(quote(), binance())
    expected = engine.build_funding_basis_snapshot(rows, now_ms=NOW)
    with localcontext() as ctx:
        ctx.prec = 5
        ctx.rounding = ROUND_UP
        assert engine.build_funding_basis_snapshot(rows, now_ms=NOW) == expected


def test_atomic_cli_and_replace_failure_preserve_previous_snapshot(tmp_path, monkeypatch):
    out = tmp_path / "sample.json"
    out.write_text("old", encoding="utf-8")
    subprocess.run(
        [sys.executable, "-X", "specialize=0", "-m", "apex.funding_basis_engine",
         "--offline-sample", "--out", str(out)],
        cwd=Path(__file__).resolve().parents[1], check=True, capture_output=True, text=True,
    )
    written = out.read_bytes()
    assert engine.verify_funding_basis_snapshot(json.loads(written))
    assert list(tmp_path.iterdir()) == [out]

    def fail_replace(source, target):
        assert Path(source).parent == out.parent
        assert Path(target) == out
        raise OSError("replace failed")

    monkeypatch.setattr(engine.os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        engine.main(["--offline-sample", "--out", str(out)])
    assert out.read_bytes() == written
    assert list(tmp_path.iterdir()) == [out]
