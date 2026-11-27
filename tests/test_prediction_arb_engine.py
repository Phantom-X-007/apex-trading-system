import json
import subprocess
import sys
from dataclasses import asdict, replace
from decimal import Decimal as D, localcontext
from functools import partial
from pathlib import Path

import pytest

from apex import prediction_arb_engine as arb
from apex.replay_harness import prove_causality


NOW = 1_800_000_000_000
DAY = 86_400_000


def quote(venue="polymarket", **changes):
    base = arb.BinaryOutcomeQuote(
        f"{venue}-a", "macro-event", "policy change", venue,
        D(".34"), D(".40"), D(".44"), D(".50"), D("100"),
        NOW + DAY, NOW, "official-release",
    )
    return replace(base, **changes)


@pytest.mark.parametrize(
    ("venue", "fees", "quantity", "capital", "profit"),
    [("polymarket", "1.981", "108", "99.181", "8.819"),
         ("kalshi", "3.68", "107", "99.98", "7.02")],
)
def test_complement_charges_order_level_fees_and_uses_equal_sizes(venue, fees, quantity, capital, profit):
    cfg = arb.PredictionArbConfig(polymarket_taker_fee_bp=D("50"), polymarket_gas_usd=D(".7475"))
    [opp] = arb.scan_dutch_book([quote(venue)], [], NOW, cfg)
    assert opp["kind"] == "binary_buy_complement"
    assert opp["contracts"] == D(quantity)
    assert opp["total_fee_usd"] == D(fees)
    assert opp["max_deployable_usd"] == D(capital)
    assert opp["net_profit_usd"] == D(profit)
    assert sum(leg["notional_usd"] for leg in opp["legs"]) + D(fees) + D(profit) == D(quantity)
    assert abs(opp["net_edge_bp"] - D(profit) * 10_000 / D(capital)) < D("1e-23")
    assert abs(opp["annualized_yield_pct"] - D(profit) * 36_500 / D(capital)) < D("1e-22")


def test_kalshi_fee_at_exact_cent_boundary_and_gas_only_on_nonzero_orders():
    assert arb.kalshi_fee_usd(D(".50"), D("4")) == D(".07")
    assert arb.kalshi_fee_usd(D(".50"), D("5")) == D(".09")
    assert arb.polymarket_fee_usd(D("0"), D("100"), D("1")) == D("0")
    assert arb.polymarket_fee_usd(D("20"), D("100"), D(".25")) == D(".45")


def test_check_fees_before_reporting_a_gross_edge():
    market = quote("kalshi", yes_ask=D(".49"))
    assert arb.scan_dutch_book([market], [], NOW) == []
    [opp] = arb.scan_dutch_book([market], [], NOW, {"kalshi_fee_coeff": "0"})
    assert opp["net_profit_usd"] == D("1.01")


def test_limitless_requires_a_configured_fee_before_screening_its_books():
    market = quote("limitless")
    snapshot = arb.build_prediction_arb_snapshot([market], [], [], NOW)
    assert snapshot["dutch_book_opps"] == []
    assert snapshot["summary"]["rejections"][0]["reason"] == "missing_venue_fee_model"
    [opp] = arb.scan_dutch_book([market], [], NOW, {"limitless_taker_fee_bp": "100"})
    assert opp["contracts"] == D("110") and opp["total_fee_usd"] == D(".99")


def test_sell_complement_accounts_for_mint_collateral_and_shared_depth():
    market = quote(yes_bid=D(".60"), yes_ask=D(".62"), no_bid=D(".55"), no_ask=D(".58"))
    [opp] = arb.scan_dutch_book([market], [], NOW)
    assert opp["kind"] == "binary_mint_sell_complement"
    assert opp["contracts"] == D("86")
    assert opp["max_deployable_usd"] == D("86")
    assert opp["net_profit_usd"] == D("12.90")
    assert opp["advisory_only"] is True
    assert sum(leg["notional_usd"] for leg in opp["legs"]) <= market.depth_usd


def categories():
    return tuple(quote(market_id=f"outcome-{i}", outcome_label=f"candidate {i}",
                       yes_bid=D(".15"), yes_ask=D(".20"), no_bid=D(".79"), no_ask=D(".81"),
                       depth_usd=D("10") if i == 3 else D("100")) for i in range(4))


def test_four_outcome_dutch_book_requires_all_distinct_exhaustive_legs():
    legs = categories()
    event = arb.CategoricalEvent("macro-event", legs)
    [opp] = arb.scan_dutch_book([], [event], NOW)
    assert opp["kind"] == "categorical_buy_yes"
    assert opp["contracts"] == D("12")
    assert opp["max_deployable_usd"] == D("9.60")
    assert opp["net_profit_usd"] == D("2.40")
    assert len(opp["legs"]) == 4
    for invalid in (
        replace(event, exhaustive=False), replace(event, mutually_exclusive=False),
        replace(event, outcomes=legs[:2]), replace(event, outcomes=legs[:3] + (legs[2],)),
        replace(event, outcomes=legs[:3] + (replace(legs[3], venue="kalshi"),)),
        replace(event, outcomes=legs[:3] + (replace(legs[3], ts_ms=NOW + 1),)),
        replace(event, outcomes=legs[:3] + (replace(legs[3], resolution_source="different"),)),
    ):
        assert arb.scan_dutch_book([], [invalid], NOW) == []


def test_cross_venue_fees_and_resolution_buffer_are_applied_to_payout():
    poly = quote(yes_ask=D(".46"), no_bid=D(".51"), no_ask=D(".56"), resolution_source="UMA")
    kalshi = quote("kalshi", yes_bid=D(".48"), yes_ask=D(".55"), no_ask=D(".51"))
    [opp] = arb.scan_cross_venue_parity([kalshi, poly], NOW)
    assert opp["resolution_divergence_risk"] is True
    assert opp["resolution_risk_buffer_bp"] == D("150")
    assert opp["contracts"] == D("101")
    assert opp["total_fee_usd"] == D("1.77")
    assert opp["net_profit_usd"] == D("1.26")
    assert opp["advisory_only"] is True
    [verified] = arb.scan_cross_venue_parity([replace(poly, resolution_source=kalshi.resolution_source), kalshi], NOW)
    assert not verified["resolution_divergence_risk"] and not verified["advisory_only"]
    [buffered] = arb.scan_cross_venue_parity(
        [kalshi, poly], NOW, arb.PredictionArbConfig(resolution_risk_buffer_bp=D("100")),
    )
    assert buffered["resolution_divergence_risk"] and not buffered["advisory_only"]
    [unknown] = arb.scan_cross_venue_parity([replace(poly, resolution_source=""), kalshi], NOW)
    assert unknown["advisory_only"]
    [different_date] = arb.scan_cross_venue_parity(
        [replace(poly, yes_ask=D(".40"), resolution_ts_ms=kalshi.resolution_ts_ms + DAY), kalshi], NOW,
    )
    assert different_date["resolution_divergence_risk"] and different_date["advisory_only"]
    assert different_date["days_to_resolution"] == D("2")
    assert arb.scan_cross_venue_parity([poly, replace(kalshi, outcome_label="another proposition")], NOW) == []


@pytest.mark.parametrize("changes", [
    {"resolution_ts_ms": NOW}, {"resolution_ts_ms": True},
    {"yes_bid": D(".40")}, {"no_bid": D(".51")},
    {"yes_ask": D("1")}, {"no_bid": D("0")}, {"yes_bid": D("-.01")},
    {"ts_ms": NOW - 30_001}, {"ts_ms": NOW + 1}, {"ts_ms": False},
    {"yes_ask": D("NaN")}, {"no_ask": D("Inf")}, {"no_bid": True},
    {"depth_usd": D("-1")}, {"depth_usd": D("0")}, {"venue": "unknown"}, {"yes_ask": 0.4},
])
def test_unusable_quotes_fail_closed(changes):
    market = replace(quote(), **changes)
    snapshot = arb.build_prediction_arb_snapshot([market], [], [], NOW)
    assert snapshot["dutch_book_opps"] == snapshot["cross_venue_opps"] == []
    assert snapshot["summary"]["markets_monitored"] == 0
    assert snapshot["summary"]["rejections"]


def test_duplicate_market_books_do_not_fall_back_to_stale_liquidity():
    first = quote()
    assert arb.scan_dutch_book([first, replace(first, yes_ask=D("NaN"))], [], NOW) == []


def test_event_variance_scenario_shocks_and_signed_perp_hedge():
    event = arb.EventPerpHedge(quote(yes_bid=D(".25"), yes_ask=D(".35")), "BTC", D("12"), D("-8"), D("50000"))
    [hedge] = arb.map_event_perp_hedges([event], NOW, arb.PredictionArbConfig(perp_hedge_ratio=D(".25")))
    assert hedge["implied_prob"] == D(".30")
    assert hedge["expected_event_variance_pct2"] == D("84.00")
    assert hedge["up_shock_usd"] == D("6000") and hedge["down_shock_usd"] == D("-4000")
    assert hedge["conditional_tail_shock_usd"] == D("4000")
    assert hedge["recommended_perp_hedge_ratio"] == D(".25")
    assert hedge["recommended_perp_notional_usd"] == D("-12500")
    assert hedge["advisory_only"] is True
    [short] = arb.map_event_perp_hedges([replace(event, portfolio_delta_usd=D("-50000"))], NOW)
    assert short["conditional_tail_shock_usd"] == D("6000")
    assert short["recommended_perp_notional_usd"] == D("50000")
    assert arb.map_event_perp_hedges([replace(event, up_move_pct=True)], NOW) == []
    assert arb.map_event_perp_hedges([replace(event, quote=replace(event.quote, ts_ms=NOW + 1))], NOW) == []


def test_canonical_snapshot_summary_and_tamper_detection():
    market, other = quote(), quote("kalshi", resolution_source="different")
    hedge = arb.EventPerpHedge(market, "BTC", D("10"), D("-5"), D("10000"))
    event = arb.CategoricalEvent("macro-event", categories())
    snapshot = arb.build_prediction_arb_snapshot([market, other], [event], [hedge], NOW)
    with localcontext() as context:
        context.prec = 6
        reordered = arb.build_prediction_arb_snapshot(
            [other, market], [replace(event, outcomes=event.outcomes[::-1])], [hedge], NOW,
        )
    assert snapshot == reordered
    assert snapshot["schema"] == "apex.prediction_arb.v1"
    assert snapshot["paper_shadow_only"] and not snapshot["live_order_capable"]
    assert snapshot["summary"]["markets_monitored"] == 6
    assert snapshot["summary"]["actionable_arb_count"] == 5
    assert snapshot["summary"]["resolution_divergence_warnings"] == 2
    assert snapshot["summary"]["max_event_tail_shock_usd"] == "500"
    assert arb.verify_prediction_arb_snapshot(json.loads(json.dumps(snapshot)))
    snapshot["dutch_book_opps"][0]["net_profit_usd"] = "123"
    assert not arb.verify_prediction_arb_snapshot(snapshot)
    assert not arb.verify_prediction_arb_snapshot({})


def test_digest_series_causality_and_harness_detects_future_leak():
    frames = []
    for i, price in enumerate((".40", ".41", ".42")):
        market = quote(ts_ms=NOW + i, yes_ask=D(price))
        frames.append({
            "now_ms": NOW + i,
            "quotes": [asdict(market), asdict(quote("kalshi"))],
            "categorical_events": [asdict(arb.CategoricalEvent("macro-event", categories()))],
            "event_hedges": [asdict(arb.EventPerpHedge(market, "BTC", D("12"), D("-8"), D("50000")))],
        })
    signal = partial(arb.prediction_digest_series, cfg=arb.PredictionArbConfig())
    digests = signal(frames)
    assert digests[0] == int(arb.build_prediction_arb_snapshot(**frames[0])["snapshot_sha256"], 16)
    assert len(set(digests)) == 3
    proof = prove_causality(signal, frames)
    assert proof["passed"] and set(proof["prefix_sha256"]) == {1, 2}

    def leaky(rows):
        return [signal(rows)[-1]] * len(rows)

    negative = prove_causality(leaky, frames)
    assert not negative["passed"] and negative["offending_index"] == 0


def test_cli_atomically_replaces_sample_and_cleans_temp_on_failure(tmp_path, monkeypatch):
    out = tmp_path / "nested" / "prediction_arb.json"
    cmd = [sys.executable, "-X", "specialize=0", "-m", "apex.prediction_arb_engine", "--offline-sample", "--out", str(out)]
    subprocess.run(cmd, cwd=Path(__file__).resolve().parents[1], check=True)
    original = out.read_bytes()
    sample = json.loads(original)
    assert arb.verify_prediction_arb_snapshot(sample)
    assert sample["dutch_book_opps"] and sample["cross_venue_opps"] and sample["event_hedges"]
    out.write_text("old", encoding="utf-8")
    subprocess.run(cmd, check=True)
    assert out.read_bytes() == original
    assert list(out.parent.iterdir()) == [out]

    from apex import fsutil

    fsync = fsutil.os.fsync
    synced = []

    def sync(fd):
        fsync(fd)
        synced.append(fd)

    def fail(src, dst):
        assert len(synced) == 1
        assert src.parent == dst.parent
        assert arb.verify_prediction_arb_snapshot(json.loads(src.read_bytes()))
        raise OSError("replace failed")

    monkeypatch.setattr(fsutil.os, "fsync", sync)
    monkeypatch.setattr(fsutil, "replace_retry", fail)
    monkeypatch.setattr(sys, "argv", cmd[4:])
    with pytest.raises(OSError, match="replace failed"):
        arb.main()
    assert out.read_bytes() == original and list(out.parent.iterdir()) == [out]
