"""Offline fixtures for institutional TCA and execution-cost attribution."""
from dataclasses import asdict, replace
from decimal import Decimal, localcontext
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from apex.replay_harness import prove_causality
from apex.tca_microstructure import (
    DEFAULT_CLIPS_USD,
    ExecutionFill,
    L2Book,
    TCAConfig,
    analyze_execution_tca,
    build_tca_report,
    estimate_l2_slippage_ladder,
    estimate_sqrt_impact,
    tca_digest_series,
)

D = Decimal
NOW = 400_000


def fill(**changes):
    return replace(
        ExecutionFill(
            "f1", "o1", "hyperliquid", "BTC", "prop_mm", "buy",
            D("2"), D("102"), D("101"), D("100"), D("-0.20"), True, 2_000, 1_000,
            {1: D("103"), 5: D("102"), 30: D("101"), 60: D("100"), 300: D("99")},
        ),
        **changes,
    )


def book(**changes):
    return replace(
        L2Book("hyperliquid", "BTC", [(D(96), D(3)), (D(98), D(1))],
               [(D(104), D(3)), (D(102), D(1))], NOW),
        **changes,
    )


@pytest.mark.parametrize(
    "side,arrival,execution,fee,spread",
    [("buy", "101", "102", "-0.2", "2"), ("sell", "99", "98", "0.2", "2"),
     ("sell", "99", "100", "-0.2", "-2")],
)
def test_implementation_shortfall_decomposes_exactly(side, arrival, execution, fee, spread):
    with localcontext() as ctx:
        ctx.prec = 50
        result = analyze_execution_tca(
            fill(side=side, arrival_mid_px=D(arrival), exec_px=D(execution), fee_usd=D(fee)),
            now_ms=NOW,
        )
        assert result["delay_cost_bp"] == 100
        assert result["spread_impact_bp"] == D(spread) / 2 / D(arrival) * 10000
        assert result["fee_bp"] == D(fee) / D(200) * 10000
        assert result["total_is_bp"] == (
            result["delay_cost_bp"] + result["spread_impact_bp"] + result["fee_bp"]
        )
        assert result["delay_usd"] == 2
        assert result["spread_impact_usd"] == D(spread)
        assert result["total_is_usd"] == (
            result["delay_usd"] + result["spread_impact_usd"] + result["fee_usd"]
        )
        assert result["total_is_usd"] == D(2) + D(spread) + D(fee)


def test_markout_horizons_signs_maturity_and_maker_toxicity():
    result = analyze_execution_tca(fill(), now_ms=32_000)
    assert set(result["markout_curve"]) == {1, 5, 30}
    with localcontext() as ctx:
        ctx.prec = 50
        for horizon, delta in [(1, 1), (5, 0), (30, -1)]:
            point = result["markout_curve"][horizon]
            assert point["markout_pnl_bp"] == D(delta) / 102 * 10000
            assert point["adverse_selection_bp"] == -point["markout_pnl_bp"]
            assert point["realized_spread_bp"] == (
                -result["spread_impact_bp"] - point["adverse_selection_bp"]
            )
    taker = fill(fill_id="f2", qty=D(100), is_maker=False, fee_usd=D(1),
                 side="sell", markout_mids_by_horizon_s={30: D(101)})
    report = build_tca_report([fill(), taker], [], NOW)
    assert D(report["summary"]["avg_markout_30s_bp"]) > 0
    assert report["summary"]["toxicity_alert"] is True
    assert set(report["by_venue"]["hyperliquid"]["markout_curve"]) == {"1", "5", "30", "60", "300"}
    assert build_tca_report([taker], [], NOW)["summary"]["toxicity_alert"] is False
    assert not build_tca_report([fill()], [], 31_999)["summary"]["toxicity_alert"]


def test_internal_cross_savings_compares_matched_external_flow():
    cross = fill(fill_id="cross", qty=D(1), is_internal_cross=True, exec_px=D(101), fee_usd=D(0))
    other = fill(fill_id="other", symbol="ETH", exec_px=D(110))
    unmatched = replace(cross, fill_id="unmatched", sleeve="hip3_arb")
    report = build_tca_report([cross, other, fill(), unmatched], [], NOW)
    assert D(report["summary"]["total_notional_usd"]) == 600
    assert D(report["summary"]["internal_cross_savings_usd"]) == D("0.9")
    assert D(report["summary"]["internal_cross_savings_bp"]) == 90
    assert D(report["summary"]["internal_cross_benchmarked_notional_usd"]) == 100
    assert report["by_venue"]["internal_cross"]["fill_count"] == 2
    assert report["by_venue"]["hyperliquid"]["fill_count"] == 2
    assert report["by_sleeve"]["hip3_arb"]["fill_count"] == 1


def test_report_dollar_sums_preserve_small_amounts():
    big = fill(qty=D("1e55"), fee_usd=D(0))
    small = fill(fill_id="f2")
    summary = build_tca_report([big, small], [], NOW)["summary"]
    with localcontext() as ctx:
        ctx.prec = 70
        assert D(summary["total_notional_usd"]) == D("1e57") + 200
        assert D(summary["total_is_usd"]) == D("2e55") + D("3.8")


def test_l2_walk_both_sides_and_depth_shortfall():
    assert DEFAULT_CLIPS_USD == (10000, 50000, 250000, 1000000)
    rows = estimate_l2_slippage_ladder(book(), now_ms=NOW, clips_usd=[200, 500])
    levels = {(row["clip_usd"], row["side"]): row for row in rows}
    buy, sell = levels[200, "buy"], levels[200, "sell"]
    assert buy["vwap_px"] == 103 and sell["vwap_px"] == 97
    assert buy["quoted_half_spread_bp"] == sell["quoted_half_spread_bp"] == 200
    assert buy["effective_half_spread_bp"] == sell["effective_half_spread_bp"] == 300
    assert buy["slippage_vs_mid_bp"] == sell["slippage_vs_mid_bp"] == 300
    assert buy["depth_sufficient"] and buy["shortfall_usd"] == 0
    partial = levels[500, "buy"]
    assert partial["vwap_px"] == D("103.5")
    assert not partial["depth_sufficient"] and partial["shortfall_usd"] == 100


def test_rank_only_full_depth_and_use_fees_and_newest_book():
    cheaper = book(venue="okx", asks=[(D(101), D(4))])
    shallow = book(venue="bybit", asks=[(D(101), D(1))])
    old_okx = replace(cheaper, ts_ms=NOW - 1, asks=[(D(102), D(4))])
    cfg = TCAConfig(clips_usd=(D(200),), venue_fee_bp={"okx": D(220)})
    report = build_tca_report([], [old_okx, cheaper, shallow, book()], NOW, cfg)
    buy = next(row for row in report["pre_trade_ladders"]["BTC"] if row["side"] == "buy")
    assert [row["venue"] for row in buy["rankings"]] == ["hyperliquid", "okx"]
    assert buy["best_venue"] == "hyperliquid"
    assert any(row["venue"] == "bybit" and not row["depth_sufficient"] for row in buy["venues"])
    invalid_newest = replace(cheaper, asks=[(D(96), D(4))])
    report = build_tca_report([], [old_okx, invalid_newest], NOW, cfg)
    assert report["pre_trade_ladders"] == {}
    assert any("crossed" in item["reason"] for item in report["rejections"])


def test_ranking_uses_common_mid_across_venues():
    expensive = book(venue="okx", asks=[(D(111), D(10))], bids=[(D(109), D(10))])
    report = build_tca_report([], [book(), expensive], NOW, TCAConfig(clips_usd=(D(200),)))
    buy = next(row for row in report["pre_trade_ladders"]["BTC"] if row["side"] == "buy")
    assert buy["reference_mid_px"] == "105"
    assert buy["best_venue"] == "hyperliquid"


def test_square_root_scaling_and_execution_mode_costs():
    args = dict(adv_usd=D(10000), daily_vol_bp=D(100), y_coeff=D("0.5"),
                half_spread_bp=D(3), fee_bp=D(2), maker_fee_bp=D(-1),
                adverse_selection_probability=D("0.25"), adverse_selection_bp=D(8))
    small = estimate_sqrt_impact(D(100), **args)
    large = estimate_sqrt_impact(D(400), **args)
    assert small["impact_component_bp"] == D("5.000000")
    assert large["impact_component_bp"] == 2 * small["impact_component_bp"]
    assert small["IOC"] == 10
    assert small["TWAP"] == D("7.500000")
    assert small["POST_ONLY_MAKER"] == -2
    assert small["INTERNAL_CROSS"] == 0


@pytest.mark.parametrize("bad", [D("NaN"), D("Infinity"), D("-Infinity"), True, 0, -1])
def test_reject_bad_prices_and_sizes(bad):
    for key in ("exec_px", "qty", "decision_mid_px", "arrival_mid_px"):
        with pytest.raises(ValueError):
            analyze_execution_tca(fill(**{key: bad}), now_ms=NOW)
    for levels in ([(bad, D(2))], [(D(102), bad)]):
        with pytest.raises(ValueError):
            estimate_l2_slippage_ladder(book(asks=levels), now_ms=NOW)
    with pytest.raises(ValueError):
        estimate_sqrt_impact(bad, adv_usd=D(100), daily_vol_bp=D(100))


@pytest.mark.parametrize("bad", [D("NaN"), D("Infinity"), True])
def test_fee_and_markout_reject_nonfinite_or_boolean_values(bad):
    for changes in ({"fee_usd": bad}, {"markout_mids_by_horizon_s": {30: bad}}):
        with pytest.raises(ValueError):
            analyze_execution_tca(fill(**changes), now_ms=NOW)


@pytest.mark.parametrize(
    "changes", [{"exec_ts_ms": True}, {"exec_ts_ms": "2000"}, {"exec_ts_ms": NOW + 1},
                {"decision_ts_ms": -1}, {"decision_ts_ms": 3000}],
)
def test_reject_invalid_fill_timestamps(changes):
    with pytest.raises(ValueError):
        analyze_execution_tca(fill(**changes), now_ms=NOW)


@pytest.mark.parametrize(
    "changes", [{"asks": [(D(98), D(1))]}, {"ts_ms": NOW - 5001},
                {"ts_ms": NOW + 1}, {"ts_ms": False}, {"bids": []}, {"asks": [(D(102),)]}],
)
def test_reject_invalid_books(changes):
    with pytest.raises(ValueError):
        estimate_l2_slippage_ladder(book(**changes), now_ms=NOW)
    report = build_tca_report([], [book(**changes)], NOW)
    assert report["pre_trade_ladders"] == {}
    assert len(report["rejections"]) == 1


def test_canonical_report_hash_and_clean_rejections():
    second = fill(fill_id="f2", qty=D("2.000"))
    invalid = fill(fill_id="private-fill-id", fee_usd=D("NaN"))
    books = [book(), book(venue="okx")]
    result = build_tca_report([fill(), second, invalid], books, NOW)
    with localcontext() as ctx:
        ctx.prec = 8
        assert build_tca_report([invalid, second, fill()], books[::-1], NOW) == result
    changed = build_tca_report([fill(), replace(second, fee_usd=D(0)), invalid], books, NOW)
    assert result["snapshot_sha256"] != changed["snapshot_sha256"]
    payload = dict(result)
    digest = payload.pop("snapshot_sha256")
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    assert digest == hashlib.sha256(raw.encode("ascii")).hexdigest()
    assert "private-fill-id" not in raw
    assert "o1" not in raw
    assert len(result["rejections"]) == 1
    duplicates = build_tca_report([fill(), fill(qty=D(900))], [], NOW)
    assert duplicates["summary"]["total_notional_usd"] == "0"


def test_replay_causality_and_leak_detector():
    batches = [
        {"now_ms": 2_000 + i * 1000,
         "fills": [asdict(fill(fill_id=f"f{i}", exec_ts_ms=2_000 + i * 1000,
                               qty=D(i + 1)))]}
        for i in range(5)
    ]
    proof = prove_causality(tca_digest_series, batches)
    assert proof["passed"] and set(proof["prefix_sha256"]) == {1, 2, 3, 4}
    digests = tca_digest_series(batches)
    assert len(set(digests)) == len(batches)
    assert digests[-1] == int(build_tca_report(
        [ExecutionFill(**batch["fills"][0]) for batch in batches], [], 6000
    )["snapshot_sha256"], 16)

    def leaky(rows):
        return [tca_digest_series(rows)[-1]] * len(rows)

    assert not prove_causality(leaky, batches)["passed"]


def test_cli_replaces_file_atomically(tmp_path, monkeypatch):
    from apex import fsutil
    from apex.tca_microstructure import main

    out = tmp_path / "reports" / "sample.json"
    out.parent.mkdir()
    out.write_text("previous", encoding="ascii")
    original_replace = fsutil.replace_retry
    calls = []

    def inspect_replace(src, dst):
        assert Path(src).parent == out.parent
        assert Path(dst) == out
        assert out.read_text(encoding="ascii") == "previous"
        assert json.loads(Path(src).read_bytes())["schema"] == "apex.tca_report.v1"
        calls.append(src)
        original_replace(src, dst)

    monkeypatch.setattr(fsutil, "replace_retry", inspect_replace)
    assert main(["--offline-sample", "--out", str(out)]) == 0
    assert len(calls) == 1 and list(out.parent.iterdir()) == [out]
    first = out.read_bytes()
    subprocess.run([sys.executable, "-X", "specialize=0", "-m", "apex.tca_microstructure",
                    "--offline-sample", "--out", str(out)], check=True)
    assert out.read_bytes() == first
