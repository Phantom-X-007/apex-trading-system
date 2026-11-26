import ast
import json
import random
from decimal import Decimal
from pathlib import Path

import pytest

from apex import arb_router as router
from apex import replay_harness as replay
from apex import telemetry_spine as spine

D = Decimal
BP = D("10000")
GEN = 1_700_000_000_000
NOW = GEN + 1_000


def funding_row(coin, hl, binance=None, *, binance_h=8, bybit=None, bybit_h=8):
    result = spine.compute_funding_spreads(
        hl, binance, binance_interval_hours=binance_h, bybit_rate=bybit, bybit_interval_hours=bybit_h,
    )
    return {"coin": coin, **result}


def basis_row(coin, hl, binance, mid="1.0005"):
    return {"coin": coin, **spine.compute_basis_adjusted_spread(hl, binance, mid)}


def hip3_row(dex, coin, mark, oracle, oi_units):
    mark, oracle, oi_units = D(mark), D(oracle), D(oi_units)
    return {
        "dex": dex, "coin": coin, "mark_px": mark, "oracle_px": oracle,
        "oi_usd": oi_units * mark, "dislocation_bp": (mark - oracle) / oracle * BP,
    }


def make_snapshot(*, funding=(), basis=(), markets=(), dead=(), mid="1.0005", errors=(), gen=GEN, stamp=True):
    snapshot = {
        "schema": "apex.telemetry_spine.v1",
        "generated_ms": gen,
        "usdc_usdt_mid": None if mid is None else D(mid),
        "usdc_usdt_basis_bp": None if mid is None else (D(mid) - 1) * BP,
        "funding_spreads": list(funding),
        "basis_adjusted_spreads": list(basis),
        "hip3_dislocations": {"markets": list(markets), "dead_dexes": list(dead)},
        "errors": list(errors),
    }
    body = json.loads(json.dumps(snapshot, default=str, sort_keys=True, separators=(",", ":")))
    return router.stamp_snapshot(body) if stamp else body


def restamp(snapshot):
    return router.stamp_snapshot(snapshot)


def legs(plan):
    return {(intent.venue, intent.symbol): intent.side for intent in plan.intents}


def reasons(plan):
    return {(item["key"], item["reason"]) for item in plan.rejections}


# --- paper safety ----------------------------------------------------------------------------


def test_module_is_paper_shadow_only_and_imports_no_live_or_network_code():
    assert router.PAPER_SHADOW_ONLY is True
    assert router.LIVE_ORDER_CAPABLE is False
    tree = ast.parse(Path(router.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert not any(name.startswith(("apex.live", "apex.desk", "urllib", "socket", "http", "requests",
                                    "ccxt", "time", "datetime", "random")) for name in imported)
    plan = router.route_snapshot(make_snapshot(), now_ms=NOW)
    assert plan.to_dict()["paper_shadow_only"] is True and plan.to_dict()["live_order_capable"] is False


@pytest.mark.parametrize("now_ms", [None, True, -1, 1.5, "123"])
def test_route_requires_an_explicit_integer_clock(now_ms):
    with pytest.raises(ValueError):
        router.route_snapshot(make_snapshot(), now_ms=now_ms)


@pytest.mark.parametrize("field,value", [
    ("hold_hours", 8.0), ("hold_hours", "0"), ("min_edge_bp", "NaN"), ("slippage_bp", True),
    ("round_trip_fee_bp", "-1"), ("max_oi_participation_pct", "1.5"), ("max_snapshot_age_ms", True),
    ("hip3_sleeve", "market_maker"), ("require_snapshot_hash", 1),
])
def test_config_rejects_non_decimal_and_out_of_range_values(field, value):
    with pytest.raises(ValueError):
        router.ArbRouterConfig(**{field: value})


# --- family 1: funding carry and cap-pin -----------------------------------------------------


def test_positive_hl_funding_spread_shorts_hl_perp_and_longs_cex_hedge():
    # HL 0.10 %/h vs Binance 0.08 %/8h = 0.01 %/h -> HL minus CEX = +9 bp/h; longs pay on HL.
    plan = router.route_snapshot(make_snapshot(funding=[funding_row("BTC", "0.0010", "0.0008")]), now_ms=NOW)
    assert legs(plan) == {("hyperliquid", "BTC"): "sell", ("binance", "BTCUSDT"): "buy"}
    (opp,) = plan.opportunities
    assert opp["gross_edge_bp"] == D("72") and opp["cost_bp"] == D("30")
    assert opp["expected_net_edge_bp"] == D("42")
    assert opp["executable_pair"] is True and opp["requires_hedge_leg"] is False
    assert {intent.reduce_only for intent in plan.intents} == {False}
    assert len({intent.pair_id for intent in plan.intents}) == 1


def test_negative_hl_funding_spread_longs_hl_and_shorts_cex():
    plan = router.route_snapshot(make_snapshot(funding=[funding_row("ETH", "-0.0010", "0.0008")]), now_ms=NOW)
    assert legs(plan) == {("hyperliquid", "ETH"): "buy", ("binance", "ETHUSDT"): "sell"}
    assert plan.opportunities[0]["expected_net_edge_bp"] == D("58")


def test_best_cex_hedge_venue_wins_and_other_is_recorded():
    row = funding_row("SOL", "0.0010", "0.0008", bybit="0.0016", bybit_h=4)  # bybit 0.04 %/h -> +6 bp/h
    plan = router.route_snapshot(make_snapshot(funding=[row]), now_ms=NOW)
    assert legs(plan) == {("hyperliquid", "SOL"): "sell", ("binance", "SOLUSDT"): "buy"}
    assert ("funding:SOL:bybit", "superseded_by_better_hedge_venue") in reasons(plan)


def test_hl_cap_pin_without_cex_leg_is_advisory_only():
    plan = router.route_snapshot(make_snapshot(funding=[funding_row("MOVE", "-0.005")]), now_ms=NOW)
    assert plan.intents == () and plan.total_notional_usd == D("0")
    (alert,) = plan.opportunities
    assert alert["family"] == "funding_cap_pin_alert" and alert["status"] == "advisory"
    assert alert["executable_pair"] is False and alert["requires_hedge_leg"] is True
    assert alert["hl_cap_pin"] is True and alert["pair_id"] is None
    assert alert["legs"][0]["side"] == "buy"  # negative rate: shorts pay, a long receives


def test_hl_cap_pin_with_valid_cex_leg_becomes_a_paired_trade():
    plan = router.route_snapshot(make_snapshot(funding=[funding_row("MOVE", "0.005", "0.0008")]), now_ms=NOW)
    (opp,) = plan.opportunities
    assert opp["family"] == "funding_carry" and opp["hl_cap_pin"] is True and opp["executable_pair"] is True
    assert legs(plan) == {("hyperliquid", "MOVE"): "sell", ("binance", "MOVEUSDT"): "buy"}


def test_cap_pin_flag_that_disagrees_with_rate_fails_closed():
    row = funding_row("BTC", "0.0010", "0.0008")
    snapshot = make_snapshot(funding=[row])
    snapshot["funding_spreads"][0]["hl_cap_pin"] = True
    plan = router.route_snapshot(restamp(snapshot), now_ms=NOW)
    assert plan.intents == () and ("funding:BTC", "cap_pin_flag_inconsistent") in reasons(plan)


def test_funding_row_whose_spread_does_not_match_its_rates_is_refused():
    snapshot = make_snapshot(funding=[funding_row("BTC", "0.0010", "0.0008")])
    snapshot["funding_spreads"][0]["binance"]["spread_bp_h"] = "90"
    plan = router.route_snapshot(restamp(snapshot), now_ms=NOW)
    assert plan.intents == () and ("funding:BTC:binance", "funding_row_inconsistent") in reasons(plan)


@pytest.mark.parametrize("hl_rate,accepted", [("0.0005375", False), ("0.0005376", True)])
def test_funding_hurdle_rejects_sub_cost_noise_and_accepts_genuine_edge(hl_rate, accepted):
    # spread 4.375 bp/h * 8 h = 35 bp gross; 35 - 30 cost = 5 = min_edge (must be strictly above).
    plan = router.route_snapshot(make_snapshot(funding=[funding_row("BTC", hl_rate, "0.0008")]), now_ms=NOW)
    assert bool(plan.intents) is accepted
    if not accepted:
        assert ("funding:BTC:binance", "below_cost_hurdle") in reasons(plan)


# --- family 2: USDC/USDT-neutralized basis ---------------------------------------------------


def test_positive_neutralized_basis_shorts_binance_and_longs_hl():
    # raw 45 bp, peg 5 bp -> adjusted 40 bp; 40 - 28 cost = 12 > 5.
    plan = router.route_snapshot(make_snapshot(basis=[basis_row("BTC", "100", "100.45")]), now_ms=NOW)
    assert legs(plan) == {("hyperliquid", "BTC"): "buy", ("binance", "BTCUSDT"): "sell"}
    assert plan.opportunities[0]["expected_net_edge_bp"] == D("12")
    refs = {intent.venue: (intent.ref_px, intent.quote_ccy) for intent in plan.intents}
    assert refs == {"hyperliquid": (D("100"), "USDC"), "binance": (D("100.45"), "USDT")}


def test_negative_neutralized_basis_longs_binance_and_shorts_hl():
    plan = router.route_snapshot(make_snapshot(basis=[basis_row("BTC", "100", "99.65")]), now_ms=NOW)
    assert legs(plan) == {("hyperliquid", "BTC"): "sell", ("binance", "BTCUSDT"): "buy"}


def test_price_gap_that_is_only_the_stablecoin_peg_is_never_traded():
    # 15 bp raw gap equals the 15 bp USDC/USDT basis -> adjusted 0.
    plan = router.route_snapshot(make_snapshot(basis=[basis_row("BTC", "100", "100.15", "1.0015")], mid="1.0015"),
                                 now_ms=NOW)
    assert plan.intents == () and ("basis:BTC:binance", "below_cost_hurdle") in reasons(plan)


@pytest.mark.parametrize("mutation", [
    {"usdc_usdt_mid": None},
    {"usdc_usdt_basis_bp": None},
    {"usdc_usdt_basis_bp": "NaN"},
    {"usdc_usdt_basis_bp": "Infinity"},
    {"usdc_usdt_mid": "0.85", "usdc_usdt_basis_bp": "-1500"},
    {"usdc_usdt_mid": "1.2", "usdc_usdt_basis_bp": "2000"},
    {"usdc_usdt_basis_bp": "6"},  # disagrees with the mid
    {"usdc_usdt_mid": True},
])
def test_basis_family_fails_closed_without_a_valid_usdc_usdt_basis(mutation):
    snapshot = make_snapshot(
        basis=[basis_row("BTC", "100", "100.80")],
        markets=[hip3_row("xyz", "xyz:UP", "101", "100", "20000")],
    )
    snapshot.update(mutation)
    plan = router.route_snapshot(restamp(snapshot), now_ms=NOW)
    assert not any(intent.venue == "binance" for intent in plan.intents)
    assert ("basis:*", "missing_or_invalid_usdc_usdt_basis") in reasons(plan)
    assert legs(plan) == {("hyperliquid_hip3", "xyz:UP"): "sell", ("oracle_anchor", "xyz:UP:oracle"): "buy"}


def test_basis_row_with_tampered_adjusted_value_is_recomputed_and_refused():
    snapshot = make_snapshot(basis=[basis_row("BTC", "100", "100.05")])
    snapshot["basis_adjusted_spreads"][0]["adjusted_bp"] = "80"
    plan = router.route_snapshot(restamp(snapshot), now_ms=NOW)
    assert plan.intents == () and ("basis:BTC:binance", "basis_row_inconsistent") in reasons(plan)


# --- family 3: HIP-3 dislocation -------------------------------------------------------------


def test_positive_hip3_dislocation_shorts_mark_and_longs_oracle_proxy():
    plan = router.route_snapshot(make_snapshot(markets=[hip3_row("xyz", "xyz:UP", "101", "100", "20000")]), now_ms=NOW)
    assert legs(plan) == {("hyperliquid_hip3", "xyz:UP"): "sell", ("oracle_anchor", "xyz:UP:oracle"): "buy"}
    (opp,) = plan.opportunities
    assert opp["sleeve"] == "hip3_arb" and opp["expected_net_edge_bp"] == D("53")
    assert {intent.notional_usd for intent in plan.intents} == {D("1000.00")}


def test_negative_hip3_dislocation_longs_mark_and_prop_mm_sleeve_is_selectable():
    cfg = router.ArbRouterConfig(hip3_sleeve="prop_mm")
    plan = router.route_snapshot(make_snapshot(markets=[hip3_row("io", "io:DN", "99", "100", "20000")]),
                                 now_ms=NOW, cfg=cfg)
    assert legs(plan) == {("hyperliquid_hip3", "io:DN"): "buy", ("oracle_anchor", "io:DN:oracle"): "sell"}
    assert {intent.sleeve for intent in plan.intents} == {"prop_mm"}


def test_dead_dex_and_low_oi_markets_are_excluded():
    markets = [
        hip3_row("para", "para:P", "110", "100", "50000"),
        hip3_row("xyz", "xyz:THIN", "110", "100", "5000"),   # 550k < 1M
        hip3_row("xyz", "xyz:OK", "110", "100", "10000"),    # 1.1M
    ]
    plan = router.route_snapshot(make_snapshot(markets=markets, dead=["para"]), now_ms=NOW)
    assert {intent.symbol for intent in plan.intents} == {"xyz:OK", "xyz:OK:oracle"}
    assert {("hip3:para:P", "dead_dex"), ("hip3:xyz:THIN", "low_open_interest")} <= reasons(plan)


def test_hip3_size_respects_open_interest_participation():
    cfg = router.ArbRouterConfig(max_oi_participation_pct="0.0001")
    plan = router.route_snapshot(make_snapshot(markets=[hip3_row("xyz", "xyz:UP", "101", "100", "14851.48")]),
                                 now_ms=NOW, cfg=cfg)
    # oi_usd = 1,499,999.48 -> 149.99 after rounding down to cents.
    assert {intent.notional_usd for intent in plan.intents} == {D("149.99")}
    assert plan.total_notional_usd == D("299.98")


# --- snapshot integrity ----------------------------------------------------------------------


def test_snapshot_hash_tamper_fails_closed():
    snapshot = make_snapshot(markets=[hip3_row("xyz", "xyz:UP", "101", "100", "20000")])
    snapshot["hip3_dislocations"]["markets"][0]["mark_px"] = "105"
    plan = router.route_snapshot(snapshot, now_ms=NOW)
    assert plan.opportunities == () and plan.intents == ()
    assert reasons(plan) == {("snapshot", "snapshot_hash_mismatch")}


@pytest.mark.parametrize("claimed", ["0" * 64, "ABC", 123, None])
def test_malformed_claimed_hash_fails_closed(claimed):
    snapshot = make_snapshot()
    snapshot["snapshot_sha256"] = claimed
    assert reasons(router.route_snapshot(snapshot, now_ms=NOW)) == {("snapshot", "snapshot_hash_mismatch")}


def test_missing_hash_is_allowed_by_default_and_refused_when_required():
    snapshot = make_snapshot(markets=[hip3_row("xyz", "xyz:UP", "101", "100", "20000")], stamp=False)
    assert router.route_snapshot(snapshot, now_ms=NOW).intents
    plan = router.route_snapshot(snapshot, now_ms=NOW, cfg=router.ArbRouterConfig(require_snapshot_hash=True))
    assert reasons(plan) == {("snapshot", "missing_snapshot_hash")}


@pytest.mark.parametrize("now_ms,reason", [
    (GEN - 1, "future_dated_snapshot"),
    (GEN + 60_001, "stale_snapshot"),
    (GEN, None),
    (GEN + 60_000, None),
])
def test_stale_and_future_dated_snapshots_are_refused(now_ms, reason):
    snapshot = make_snapshot(markets=[hip3_row("xyz", "xyz:UP", "101", "100", "20000")])
    plan = router.route_snapshot(snapshot, now_ms=now_ms)
    if reason is None:
        assert plan.intents and plan.rejections == ()
    else:
        assert plan.intents == () and reasons(plan) == {("snapshot", reason)}


@pytest.mark.parametrize("mutate,reason", [
    (lambda s: s.update(schema="apex.telemetry_spine.v0"), "schema_mismatch"),
    (lambda s: s.update(generated_ms=True), "malformed_generated_ms"),
    (lambda s: s.update(generated_ms=str(GEN)), "malformed_generated_ms"),
    (lambda s: s.update(funding_spreads={}), "malformed_snapshot"),
    (lambda s: s.update(errors=["boom"]), "malformed_snapshot"),
    (lambda s: s["hip3_dislocations"].update(dead_dexes=[1]), "malformed_snapshot"),
    (lambda s: s.update(usdc_usdt_mid=float("nan")), "unhashable_snapshot"),
])
def test_malformed_snapshots_fail_closed(mutate, reason):
    snapshot = make_snapshot(stamp=False)
    mutate(snapshot)
    plan = router.route_snapshot(snapshot, now_ms=NOW)
    assert plan.opportunities == () and plan.intents == () and reasons(plan) == {("snapshot", reason)}
    assert router.route_snapshot([1, 2], now_ms=NOW).rejections == ({"key": "snapshot", "reason": "malformed_snapshot"},)


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity", True, 0.001, None, "abc", []])
def test_non_finite_or_non_decimal_fields_fail_closed_per_row(bad):
    snapshot = make_snapshot(
        funding=[funding_row("BTC", "0.0010", "0.0008")],
        basis=[basis_row("ETH", "100", "100.45")],
        markets=[hip3_row("xyz", "xyz:UP", "101", "100", "20000")],
    )
    snapshot["funding_spreads"][0]["hl_rate_1h"] = bad
    snapshot["basis_adjusted_spreads"][0]["binance_mark_usdt"] = bad
    snapshot["hip3_dislocations"]["markets"][0]["oracle_px"] = bad
    plan = router.route_snapshot(restamp(snapshot), now_ms=NOW)
    assert plan.intents == () and plan.opportunities == ()
    assert {key for key, _ in reasons(plan)} == {"funding:BTC", "basis:ETH:binance", "hip3:xyz:UP"}


def test_coin_with_a_feed_error_is_excluded():
    snapshot = make_snapshot(
        funding=[funding_row("BTC", "0.0010", "0.0008")],
        errors=[{"source": "bybit_funding", "coin": "BTC", "error": "KeyError"}],
    )
    plan = router.route_snapshot(snapshot, now_ms=NOW)
    assert plan.intents == () and ("funding:BTC", "coin_has_feed_error") in reasons(plan)


def test_duplicate_rows_are_all_refused():
    row = hip3_row("xyz", "xyz:UP", "101", "100", "20000")
    plan = router.route_snapshot(make_snapshot(markets=[row, row]), now_ms=NOW)
    assert plan.intents == () and ("hip3:xyz:UP", "duplicate_row") in reasons(plan)


# --- ranking, sizing and plan determinism ----------------------------------------------------


def ranking_snapshot(order):
    markets = {
        "A": hip3_row("xyz", "xyz:A", "101", "100", "20000"),
        "B": hip3_row("xyz", "xyz:B", "101", "100", "20000"),
        "C": hip3_row("xyz", "xyz:C", "101", "100", "20000"),
        "D": hip3_row("xyz", "xyz:D", "102", "100", "20000"),
    }
    return make_snapshot(markets=[markets[name] for name in order])


def test_cycle_notional_cap_and_deterministic_ranking():
    cfg = router.ArbRouterConfig(max_cycle_notional_usd="2500")
    plan = router.route_snapshot(ranking_snapshot("ABCD"), now_ms=NOW, cfg=cfg)
    assert [opp["key"] for opp in plan.opportunities] == ["hip3:xyz:D", "hip3:xyz:A"]
    assert [opp["notional_usd"] for opp in plan.opportunities] == [D("1000.00"), D("250.00")]
    assert plan.total_notional_usd == D("2500.00") <= cfg.max_cycle_notional_usd
    assert sum(intent.notional_usd for intent in plan.intents) == plan.total_notional_usd
    assert {("hip3:xyz:B", "cycle_notional_cap"), ("hip3:xyz:C", "cycle_notional_cap")} <= reasons(plan)
    def economics(result):  # pair ids bind to the snapshot hash, which changes with row order
        return [(i.venue, i.symbol, i.side, i.notional_usd, i.expected_net_edge_bp) for i in result.intents]

    for order in ("DCBA", "BDAC", "CADB"):
        assert economics(router.route_snapshot(ranking_snapshot(order), now_ms=NOW, cfg=cfg)) == economics(plan)


def test_lower_ranked_opportunity_reusing_a_leg_is_refused():
    snapshot = make_snapshot(
        funding=[funding_row("BTC", "0.0010", "0.0008")],   # net 42
        basis=[basis_row("BTC", "100", "100.45")],          # net 12, same HL BTC leg
    )
    plan = router.route_snapshot(snapshot, now_ms=NOW)
    assert [opp["key"] for opp in plan.opportunities] == ["funding:BTC:binance"]
    assert ("basis:BTC:binance", "leg_conflict") in reasons(plan)


def test_plan_is_hash_stamped_json_ready_and_intent_ids_are_idempotent():
    snapshot = make_snapshot(funding=[funding_row("BTC", "0.0010", "0.0008")],
                             markets=[hip3_row("xyz", "xyz:UP", "101", "100", "20000")])
    first = router.route_snapshot(snapshot, now_ms=NOW)
    again = router.route_snapshot(json.loads(json.dumps(snapshot)), now_ms=NOW)
    later = router.route_snapshot(snapshot, now_ms=NOW + 5)
    assert first == again
    assert first.schema == "apex.arb_router.v1" and first.snapshot_sha12 == snapshot["snapshot_sha256"][:12]
    assert [i.intent_id for i in later.intents] == [i.intent_id for i in first.intents]
    assert later.plan_sha256 != first.plan_sha256
    body = first.to_dict()
    digest = body.pop("plan_sha256")
    assert digest == router._sha256(router._canonical(body)) == first.plan_sha256
    assert json.loads(json.dumps(body)) == body
    assert len({intent.intent_id for intent in first.intents}) == 4


# --- spine compatibility ---------------------------------------------------------------------


def test_routes_a_real_spine_snapshot_built_from_fake_transports():
    def contexts(rows):
        return [{"universe": [{"name": name} for name in rows]}, list(rows.values())]

    feeds = {
        "hyperliquid": contexts({"BTC": {"funding": "0.0045", "markPx": "100"}}),
        "xyz": contexts({"xyz:X": {"markPx": "110", "oraclePx": "100", "openInterest": "5000"}}),
        "io": contexts({"io:I": {"openInterest": "0"}}),
        "para": contexts({"para:P": {"openInterest": "0"}}),
        "premiumIndex": [{"symbol": "BTCUSDT", "lastFundingRate": "0.024", "markPrice": "100.15"}],
        "fundingInfo": [{"symbol": "BTCUSDT", "fundingIntervalHours": 4}],
        "bookTicker": {"symbol": "USDCUSDT", "bidPrice": "1.0014", "askPrice": "1.0016"},
        "tickers": {"retCode": 0, "result": {"list": [
            {"symbol": "BTCUSDT", "fundingRate": "0.0008", "fundingIntervalHour": "4"},
        ]}},
    }

    def get(url, *, params, timeout):
        return feeds[url.rsplit("/", 1)[-1]]

    def post(url, *, json, timeout):
        return feeds[json.get("dex", "hyperliquid")]

    snapshot = spine.build_snapshot(get=get, post=post, now_ms=GEN)
    plan = router.route_snapshot(snapshot, now_ms=NOW, cfg=router.ArbRouterConfig(min_hip3_oi_usd="500000"))
    # HL 0.45 %/h pinned; Bybit 0.02 %/h beats Binance 0.6 %/h -> +43 bp/h vs bybit.
    assert legs(plan) == {
        ("hyperliquid", "BTC"): "sell", ("bybit", "BTCUSDT"): "buy",
        ("hyperliquid_hip3", "xyz:X"): "sell", ("oracle_anchor", "xyz:X:oracle"): "buy",
    }
    assert {("funding:BTC:binance", "superseded_by_better_hedge_venue"),
            ("basis:BTC:binance", "below_cost_hurdle")} <= reasons(plan)
    funding = next(opp for opp in plan.opportunities if opp["family"] == "funding_carry")
    assert funding["hl_cap_pin"] is True and funding["expected_net_edge_bp"] == D("314")


# --- causal replay ---------------------------------------------------------------------------


def series_rows():
    rows = []
    for step in range(6):
        gen = GEN + step * 30_000
        dislocation = str(100 + step * 7)
        rows.append({"now_ms": gen + 500, "snapshot": make_snapshot(
            gen=gen,
            funding=[funding_row("BTC", str(D("0.0010") + D(step) / 10000), "0.0008")],
            markets=[hip3_row("xyz", "xyz:UP", str(100 + D(dislocation) / 100), "100", "20000")],
        )})
    return rows


def test_series_plans_have_zero_lookahead_under_replay_harness_counterfactuals():
    rows = series_rows()
    proof = replay.prove_causality(router.plan_digest_series, rows, seed=7)
    assert proof["passed"] is True and proof["offending_index"] is None
    assert set(proof["prefix_sha256"]) == set(range(1, len(rows)))
    assert proof == replay.prove_causality(router.plan_digest_series, rows, seed=7)

    shuffled_future = rows[:3] + random.Random(3).sample(rows[3:], 3)
    head = router.plan_digest_series(rows)[:3]
    assert router.plan_digest_series(shuffled_future)[:3] == head
    assert all(plan.intents for plan in router.evaluate_snapshot_series(rows))


def test_replay_harness_catches_a_deliberately_leaky_router():
    def leaky(rows):
        digests = router.plan_digest_series(rows)
        return [d ^ (len(rows) - i) for i, d in enumerate(digests)]

    proof = replay.prove_causality(leaky, series_rows(), cuts=[3])
    assert proof["passed"] is False


def test_series_refuses_replayed_or_reordered_snapshots():
    rows = series_rows()
    plans = router.evaluate_snapshot_series([rows[1], rows[1], rows[0], rows[2], "junk"])
    assert plans[0].intents
    assert reasons(plans[1]) == {("snapshot", "non_monotonic_snapshot")}
    assert reasons(plans[2]) == {("snapshot", "non_monotonic_snapshot")}
    assert plans[3].intents
    assert plans[4].now_ms is None and reasons(plans[4]) == {("snapshot", "malformed_series_row")}
    bare = router.evaluate_snapshot_series([rows[0]["snapshot"]])[0]
    assert bare.now_ms == GEN and bare.intents
