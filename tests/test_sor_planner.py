from dataclasses import asdict, replace
from decimal import Decimal as D, localcontext
import json
from pathlib import Path
import subprocess
import sys

import pytest

from apex.desk.venue_spine import VenueHealth
from apex.execution import sor_planner as sor
from apex.fund.portfolio_router import ExternalRouteOrder
from apex.replay_harness import prove_causality
from apex.tca_microstructure import L2Book


def test_fee_ranked_split_beats_every_full_size_single_venue():
    order = sor.ParentOrder("alpha-1", "BTC", "buy", D("10"), max_slippage_bp=D("500"))
    split = sor.plan_multi_venue_split(order, market(), 1_000)
    assert {r.venue: r.qty for r in split.routes} == {
        "hyperliquid": D(3), "intafaced": D(4), "binance": D(3),
    }
    assert [r.venue for r in split.routes] == ["intafaced", "hyperliquid", "binance"]
    assert split.reference_px == 100
    assert split.all_in_vwap_px == D("100.39515")
    assert split.single_venue == "binance"
    assert split.sor_savings_usd == D("1.0485")
    assert split.sor_savings_bp == D("10.485")
    assert sum(r.qty for r in split.routes) + split.unfilled_qty == order.target_qty


def book(venue="hyperliquid", bid="99", ask="101", size="10", **overrides):
    fields = dict(
        venue=venue, symbol="BTC", bids=((D(bid), D(size)),),
        asks=((D(ask), D(size)),), ts_ms=1_000, taker_fee_bp=D(0),
        maker_fee_bp=D(0), lot_size=D("0.1"), tick_size=D("0.1"),
        min_notional_usd=D(0),
    )
    return sor.VenueQuoteBook(**(fields | overrides))


def market():
    return [
        book("hyperliquid", "99.8", "100.2", "3", taker_fee_bp=D(15),
             asks=((D("103"), D(15)), (D("100.2"), D(3)))),
        book("intafaced", "99.7", "100.3", "4", taker_fee_bp=D(5),
             asks=((D("102"), D(15)), (D("100.3"), D(4)))),
        book("binance", "99.5", "100.5", "20"),
    ]


def test_sells_rank_by_net_proceeds_and_keep_a_tick_aligned_limit():
    order = sor.ParentOrder("s", "BTC", "sell", D("5.1"), max_slippage_bp=D(500))
    books = [
        book("hyperliquid", "99.9", "100.2", taker_fee_bp=D(20), lot_size=D("0.3")),
        book("binance", "99.85", "100.25", lot_size=D("0.5"), tick_size=D("0.1")),
    ]
    split = sor.plan_multi_venue_split(order, books, 1_000)
    assert [(r.venue, r.qty, r.limit_px) for r in split.routes] == [
        ("binance", D("3.5"), D("99.8")), ("hyperliquid", D("1.5"), D("99.9")),
    ]
    assert split.unfilled_qty == D("0.1")


def test_venue_minimum_aggregates_depth_and_reclaims_unusable_allocation():
    order = sor.ParentOrder("a", "BTC", "buy", D("3.05"), max_venue_share_pct=D(100),
                            max_slippage_bp=D(500))
    shallow = book("binance", "99.9", "100.1", "1", min_notional_usd=D(150),
                   asks=((D("100.1"), D("0.5")), (D("100.2"), D("0.5"))))
    deep = book("intafaced", "99.7", "100.3", min_notional_usd=D(250))
    split = sor.plan_multi_venue_split(order, [shallow, deep], 1_000)
    assert [(r.venue, r.qty) for r in split.routes] == [("intafaced", D(3))]
    assert split.unfilled_qty == D("0.05")
    split = sor.plan_multi_venue_split(replace(order, target_qty=D(1)), [
        replace(shallow, min_notional_usd=D(90)),
    ], 1_000)
    assert split.routes[0].notional_usd == D("100.15")


def test_reduction_health_and_emergency_slippage_are_independent():
    order = sor.ParentOrder("a", "BTC", "buy", D(2), max_slippage_bp=D(5))
    degraded = book(health=VenueHealth.DEGRADED)
    assert not sor.plan_multi_venue_split(order, [degraded], 1_000, allow_emergency_sweep=True).routes
    reduction = replace(order, reduce_only=True)
    assert not sor.plan_multi_venue_split(reduction, [degraded], 1_000).routes
    split = sor.plan_multi_venue_split(reduction, [degraded], 1_000, allow_emergency_sweep=True)
    assert split.routes[0].qty == 2
    assert not sor.plan_multi_venue_split(replace(order, max_slippage_bp=D(500)),
                                         [degraded], 1_000).routes


def test_reduction_relaxes_share_when_only_one_venue_can_place_a_route():
    order = sor.ParentOrder("a", "BTC", "buy", D(2), reduce_only=True, max_slippage_bp=D(200))
    books = [book(), book("binance", size="0.1", min_notional_usd=D(30))]
    split = sor.plan_multi_venue_split(order, books, 1_000)
    assert [(r.venue, r.qty) for r in split.routes] == [("hyperliquid", D(2))]


def test_deep_sell_limit_does_not_discard_a_valid_shallower_clip():
    order = sor.ParentOrder("a", "BTC", "sell", D(2), max_venue_share_pct=D(100),
                            max_slippage_bp=D(10_000))
    quote = book(bid="100", ask="101", lot_size=D(1), min_notional_usd=D(80),
                 bids=((D(100), D(1)), (D(20), D(1))))
    split = sor.plan_multi_venue_split(order, [quote], 1_000)
    assert [(r.qty, r.limit_px) for r in split.routes] == [(D(1), D(100))]
    assert split.unfilled_qty == 1


def test_sell_children_merge_back_until_the_worst_limit_meets_the_minimum():
    order = sor.ParentOrder("a", "BTC", "sell", D(3), max_venue_share_pct=D(100),
                            max_slippage_bp=D(10_000))
    quote = book(bid="100", ask="101", lot_size=D(1), min_notional_usd=D(80),
                 bids=((D(100), D(1)), (D(90), D(1)), (D(30), D(1))))
    schedule = sor.plan_algo_schedule(order, [quote], 1_000, "TWAP", slice_count=3)
    assert schedule.unfilled_qty == 0
    assert [(r.qty, r.limit_px) for child in schedule.slices for r in child.routes] == [(D(3), D(30))]


@pytest.mark.parametrize("bad", [
    {"ts_ms": 1_001}, {"ts_ms": -1}, {"ts_ms": True}, {"ts_ms": 0},
    {"asks": ((D(99), D(1)),)}, {"asks": ()}, {"bids": ((D(0), D(1)),)},
    {"asks": ((D("NaN"), D(1)),)}, {"asks": ((D(101), D("Infinity")),)},
    {"asks": ((D(101), True),)}, {"taker_fee_bp": D("sNaN")},
    {"adv_usd": D("Infinity")}, {"min_notional_usd": D(-1)}, {"adv_usd": D("1e999999999")},
])
def test_unusable_books_fail_closed_for_reductions_too(bad):
    order = sor.ParentOrder("a", "BTC", "buy", D(2), reduce_only=True)
    assert sor.plan_multi_venue_split(
        order, [book(**bad)], 1_000, max_book_age_ms=999, allow_emergency_sweep=True,
    ).unfilled_qty == 2


@pytest.mark.parametrize("qty", [True, D("NaN"), D("Infinity"), D(0), D(-1), 0.1])
def test_bad_parent_is_rejected_without_echoing_input(qty):
    report = sor.build_sor_plan([sor.ParentOrder("secret-customer-id", "BTC", "buy", qty)], [], 1_000)
    assert report["plans"] == []
    assert report["rejections"]
    assert "secret-customer-id" not in json.dumps(report)


def test_sweep_twap_and_vwap_conserve_lots_with_dust():
    order = sor.ParentOrder("a", "BTC", "buy", D("10.4"), horizon_s=60,
                            max_slippage_bp=D(200), max_venue_share_pct=D(100))
    books = [book(size="20", lot_size=D(1))]
    for algo, options, quantities in [
        ("SWEEP_IOC", {}, [D(10)]),
        ("TWAP", {"slice_count": 3}, [D(3), D(3), D(4)]),
        ("VWAP", {"volume_profile_weights": [1, 2, 7]}, [D(1), D(2), D(7)]),
    ]:
        schedule = sor.plan_algo_schedule(order, books, 1_000, algo, **options)
        assert [child.qty for child in schedule.slices] == quantities
        assert schedule.slices[0].ts_ms == 1_000
        assert schedule.slices[-1].ts_ms < 61_000
        assert sum(child.qty for child in schedule.slices) + schedule.unfilled_qty == order.target_qty
    with pytest.raises(ValueError, match="profile"):
        sor.plan_algo_schedule(order, books, 1_000, "VWAP", volume_profile_weights=[1, 0])
    with pytest.raises(ValueError, match="profile"):
        sor.plan_algo_schedule(order, books, 1_000, "VWAP", volume_profile_weights=[1, 2],
                               volume_profile_ts_ms=1_001)


def test_implementation_shortfall_front_loads_with_urgency_and_risk():
    order = sor.ParentOrder("a", "BTC", "buy", D(100), max_slippage_bp=D(200),
                            max_venue_share_pct=D(100))
    books = [book(size="100")]
    schedules = [
        sor.plan_algo_schedule(replace(order, urgency=urgency), books, 1_000, "IS_MIN",
                               slice_count=4, risk_aversion=D(risk))
        for urgency, risk in (("LOW", 1), ("NORMAL", 1), ("HIGH", 1), ("HIGH", 2))
    ]
    first = [schedule.slices[0].qty for schedule in schedules]
    assert D(25) < first[0] < first[1] < first[2] < first[3]
    for schedule in schedules:
        sizes = [child.qty for child in schedule.slices]
        assert sizes == sorted(sizes, reverse=True)
        assert sum(sizes) == order.target_qty


@pytest.mark.parametrize(("side", "expected"), [("buy", D("99.75")), ("sell", D("100.25"))])
def test_maker_pegs_away_from_the_spread_and_merges_subminimum_children(side, expected):
    order = sor.ParentOrder("a", "BTC", side, D(6), max_venue_share_pct=D(100))
    quote = book(bid="99.9", ask="100.1", lot_size=D(1), tick_size=D("0.25"),
                 min_notional_usd=D(250), maker_fee_bp=D(-1))
    schedule = sor.plan_algo_schedule(order, [quote], 1_000, "POST_ONLY_MAKER", slice_count=5)
    assert sum(child.qty for child in schedule.slices) == 6
    for child in schedule.slices:
        route, = child.routes
        assert route.limit_px == expected
        assert route.notional_usd >= D(250)
        assert route.fee_usd == route.notional_usd * D("-0.0001")


def test_pov_is_a_per_venue_horizon_usd_budget():
    order = sor.ParentOrder("a", "BTC", "buy", D(10), horizon_s=60, max_pov_pct=D(10),
                            max_venue_share_pct=D(100), max_slippage_bp=D(200))
    quote = book(adv_usd=D(4_363_200), ask="101")  # 10% of one minute's ADV is $303.
    schedule = sor.plan_algo_schedule(order, [quote], 1_000, "TWAP", slice_count=3)
    assert schedule.pov_capped
    assert [c.qty for c in schedule.slices] == [D(1)] * 3
    assert schedule.unfilled_qty == 7
    assert sum(r.notional_usd for c in schedule.slices for r in c.routes) == 303


def test_portfolio_limits_and_l2_metadata_interoperate():
    residual = ExternalRouteOrder("r1", "binance", "BTC", "buy", D(2), D("100.4"), False, (), ())
    order = sor.ParentOrder.from_external_route(residual, max_venue_share_pct=D(100))
    l2 = L2Book("binance", "BTC", ((D("99.7"), D(3)),), ((D("100.3"), D(3)),), 1_000)
    quote = sor.VenueQuoteBook(**asdict(l2), taker_fee_bp=D(0), maker_fee_bp=D(0),
                              lot_size=D(1), tick_size=D("0.5"), min_notional_usd=D(0))
    assert not sor.plan_multi_venue_split(order, [quote], 1_000).routes
    assert sor.plan_multi_venue_split(order, [replace(quote, tick_size=D("0.1"))], 1_000).routes


def test_canonical_report_is_order_independent_and_detects_tampering():
    orders = [sor.ParentOrder("a", "BTC", "buy", D(10), max_slippage_bp=D(500)),
              sor.ParentOrder("b", "BTC", "sell", D(2), max_slippage_bp=D(500))]
    books = market()
    report = sor.build_sor_plan(orders, books, 1_000)
    with localcontext() as ctx:
        ctx.prec = 6
        assert sor.build_sor_plan(orders[::-1], books[::-1], 1_000) == report
    assert report["schema"] == "apex.sor_plan.v1"
    assert report["summary"]["orders_planned"] == 2
    assert report["paper_shadow_only"] is True and report["live_order_capable"] is False
    assert sor.verify_sor_plan(json.loads(json.dumps(report)))
    report["plans"][0]["schedule"]["slices"][0]["qty"] = "999"
    assert not sor.verify_sor_plan(report)


def test_replay_prefix_is_invariant_and_harness_finds_a_leaky_adapter():
    frames = [
        {"now_ms": ts, "orders": [asdict(sor.ParentOrder("a", "BTC", "buy", D(qty)))],
         "books": [asdict(book(ts_ms=ts, bid="99.9", ask="100.1"))]}
        for ts, qty in [(1_000, 2), (1_500, 3), (2_000, 4)]
    ]
    assert all(sor.sor_digest_series(frames))
    proof = prove_causality(sor.sor_digest_series, frames)
    assert proof["passed"] and len(proof["prefix_sha256"]) == 2
    leak = prove_causality(lambda bars: [sor.sor_digest_series(bars)[-1]] * len(bars), frames)
    assert not leak["passed"] and leak["offending_index"] == 0


def test_cli_atomically_replaces_a_sample_without_leaving_temporary_files(tmp_path):
    outfile = tmp_path / "state" / "sor_plan.json"
    outfile.parent.mkdir()
    outfile.write_bytes(b"previous contents")
    cmd = [sys.executable, "-X", "specialize=0", "-m", "apex.execution.sor_planner",
           "--offline-sample", "--out", str(outfile)]
    result = subprocess.run(cmd, cwd=Path(__file__).resolve().parents[1], capture_output=True, check=True)
    assert not result.stdout and not result.stderr
    report = json.loads(outfile.read_bytes())
    assert sor.verify_sor_plan(report)
    assert report["summary"]["orders_planned"] >= 1
    assert list(outfile.parent.iterdir()) == [outfile]


def test_cli_replace_failure_keeps_the_previous_document(tmp_path, monkeypatch):
    from apex import fsutil
    outfile = tmp_path / "sor_plan.json"
    outfile.write_bytes(b"previous contents")

    def replace_failure(source, destination):
        assert source != destination == outfile and source.parent == destination.parent
        assert sor.verify_sor_plan(json.loads(source.read_bytes()))
        assert destination.read_bytes() == b"previous contents"
        raise OSError("injected replace failure")

    monkeypatch.setattr(fsutil, "replace_retry", replace_failure)
    with pytest.raises(OSError, match="injected replace failure"):
        sor.main(["--offline-sample", "--out", str(outfile)])
    assert outfile.read_bytes() == b"previous contents"
    assert list(tmp_path.iterdir()) == [outfile]
