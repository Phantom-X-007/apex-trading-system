"""Offline tests for the factor model, constrained hedge and replay proof."""

import json
import subprocess
import sys
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D
from decimal import localcontext

import pytest

from apex import factor_hedge_engine as engine
from apex.replay_harness import prove_causality


def _history():
    # Orthogonal factors, centered residual, and known asset betas (2, -3).
    factors = [engine.FactorReturnBar(i * 100, {"BTC": D(x), "ETH": D(y)})
               for i, (x, y) in enumerate(((1, 1), (-1, 1), (1, -1), (-1, -1)), 1)]
    assets = [engine.AssetReturnBar(row.ts_ms, {
        "ALT": 2 * row.factors["BTC"] - 3 * row.factors["ETH"] + D(e),
        "OTHER": -row.factors["BTC"],
    }) for row, e in zip(factors, (1, -1, -1, 1))]
    return assets, factors


def _model(**options):
    return engine.estimate_factor_model(*_history(), now_ms=400, **options)


def _positions():
    return [engine.PositionExposure("ALT", D(1000), "pod")]


def _hedges(**options):
    defaults = dict(symbol="HEDGE", venue="PAPER", factor_betas={"BTC": D(1), "ETH": D(0)},
                    taker_fee_bps=D(2), slippage_bps_per_100k=D(4), l2_depth_10bps_usd=D(5000),
                    max_hedge_notional_usd=D(5000), lot_notional_usd=D(10))
    return [engine.HedgeInstrument(**(defaults | options))]


@pytest.mark.parametrize("ridge,expected", [(D(4), (D(1), D("-1.5"))),
                                            (D(12), (D("0.5"), D("-0.75")))])
def test_ridge_exact_on_orthogonal_factors(ridge, expected):
    model = _model(ridge=ridge)
    for name, beta in zip(("BTC", "ETH"), expected):
        assert abs(model.factor_betas["ALT"][name] - beta) < D("1e-50")


def test_variance_model_matches_analytic_fixture():
    risk = engine.decompose_portfolio_risk(_model(ridge=D(4)), _positions(), now_ms=400)
    assert abs(risk["systematic_variance"] - D(13) / 3) < D("1e-26")
    assert abs(risk["idiosyncratic_variance"] - D(17) / 3) < D("1e-26")
    assert abs(risk["total_variance"] - 10) < D("1e-50")
    with localcontext() as ctx:
        ctx.prec = 60
        assert risk["systematic_variance"] + risk["idiosyncratic_variance"] == risk["total_variance"]
        assert risk["factor_variance_share_pct"] + risk["idiosyncratic_alpha_share_pct"] == 100


def test_mandates_flag_sleeve_and_portfolio():
    risk = engine.decompose_portfolio_risk(_model(), _positions(), now_ms=400,
                                          max_abs_factor_beta=D(1), max_factor_variance_share_pct=D(80))
    for scope in (risk, risk["sleeves"]["pod"]):
        assert {breach["metric"] for breach in scope["mandate_breaches"]} == {
            "abs_factor_beta", "factor_variance_share_pct",
        }


@pytest.mark.parametrize("defcon", [engine.DEFCON_5_CALM, engine.DEFCON_2_SEVERE,
                                    engine.DEFCON_1_EMERGENCY])
def test_hedge_reduces_risk_and_respects_lot_cap_and_cost(defcon):
    hedges = _hedges(l2_depth_10bps_usd=D(815), max_hedge_notional_usd=D(911), lot_notional_usd=D(30))
    basket = engine.solve_hedge_basket(_model(), _positions(), hedges, now_ms=400, defcon_level=defcon)
    trade, = basket["hedge_trades"]
    assert trade["notional_usd"] == -810
    assert trade["dry_run_only"] is True and trade["requires_owner_approval"] is True
    assert trade["fee_usd"] == 2 * D(810) * D(2) / 10000
    assert trade["slippage_usd"] == 2 * D(810) * D(4) * D(810) / 100000 / 10000
    assert basket["estimated_hedge_cost_usd"] == trade["fee_usd"] + trade["slippage_usd"]
    assert basket["pre_hedge_systematic_variance"] > basket["post_hedge_systematic_variance"]
    assert basket["pre_hedge_factor_share_pct"] > basket["post_hedge_factor_share_pct"]
    assert basket["variance_reduction_pct"] > 0


@pytest.mark.parametrize("bad", [None, True, False, D("NaN"), D("sNaN"), D("Inf"), D("-Inf"),
                                 0.01, float("nan"), "wrong"])
def test_non_decimal_telemetry_fails_closed(bad):
    assets, factors = _history()
    assets[-1] = engine.AssetReturnBar(400, {"ALT": bad, "OTHER": D(1)})
    with pytest.raises(ValueError):
        engine.estimate_factor_model(assets, factors, now_ms=400)


@pytest.mark.parametrize("options", [{"now_ms": True}, {"now_ms": -1}, {"now_ms": 200},
                                     {"now_ms": 501, "max_bar_age_ms": 100}, {"ridge": D(0)},
                                     {"ridge": D("Infinity")}, {"max_bar_age_ms": False},
                                     {"lookback_bars": 2}])
def test_model_rejects_unavailable_data_or_invalid_parameters(options):
    with pytest.raises(ValueError):
        engine.estimate_factor_model(*_history(), **({"now_ms": 400} | options))


@pytest.mark.parametrize("offset", [-1, 1])
def test_downstream_rechecks_model_freshness(offset):
    model = _model()
    with pytest.raises(ValueError, match="stale or from the future"):
        engine.decompose_portfolio_risk(model, _positions(), now_ms=400 + offset, max_bar_age_ms=0)
    with pytest.raises(ValueError, match="stale or from the future"):
        engine.solve_hedge_basket(model, _positions(), _hedges(), now_ms=400 + offset, max_bar_age_ms=0)


def test_future_contents_and_nonidentical_future_timestamps_are_ignored():
    assets, factors = _history()
    baseline = _model()
    assert engine.estimate_factor_model(assets + [{"ts_ms": 401}],
                                        factors + [engine.FactorReturnBar(405, {"private_key": True})],
                                        now_ms=400) == baseline


@pytest.mark.parametrize("mutation", ["missing_alignment", "duplicate_close", "missing_symbol", "missing_factor"])
def test_partial_history_is_rejected(mutation):
    assets, factors = _history()
    if mutation == "missing_alignment":
        assets.pop()
    elif mutation == "duplicate_close":
        assets.append(assets[0])
    elif mutation == "missing_symbol":
        assets[-1] = replace(assets[-1], returns={"ALT": D(1)})
    else:
        factors[-1] = replace(factors[-1], factors={"ETH": D(1)})
    with pytest.raises(ValueError):
        engine.estimate_factor_model(assets, factors, now_ms=400)


def test_fitting_is_invariant_to_input_order_and_ambient_context():
    assets, factors = _history()
    expected = _model(lookback_bars=3)
    with localcontext() as ctx:
        ctx.prec = 6
        actual = engine.estimate_factor_model(reversed(assets), reversed(factors), now_ms=400, lookback_bars=3)
        assert ctx.prec == 6
    assert actual == expected
    assert actual.sample_count == 3


def test_nonzero_factor_mean_uses_centered_sample_covariance():
    factors = [engine.FactorReturnBar(i, {"F": D(i)}) for i in (1, 2, 3)]
    assets = [engine.AssetReturnBar(i, {"A": D(2 * i)}) for i in (1, 2, 3)]
    model = engine.estimate_factor_model(assets, factors, now_ms=3, ridge=D(2))
    assert model.factor_covariance == ((D(1),),)
    assert abs(model.factor_betas["A"]["F"] - D("1.75")) < D("1e-50")


def test_ridge_recovers_collinear_factor_loadings_without_a_singular_solve():
    factors = [engine.FactorReturnBar(i, {"F": D(i), "G": D(i)}) for i in (1, 2, 3)]
    assets = [engine.AssetReturnBar(i, {"A": D(6 * i)}) for i in (1, 2, 3)]
    model = engine.estimate_factor_model(assets, factors, now_ms=3, ridge=D(14))
    assert all(abs(beta - D(2)) < D("1e-50") for beta in model.factor_betas["A"].values())


def test_shuffled_labels_remove_the_known_factor_loading():
    _, factors = _history()
    values = [D(1), D(1), D(-1), D(-1)]  # Permuted BTC labels are orthogonal to BTC now.
    assets = [engine.AssetReturnBar(row.ts_ms, {"A": value}) for row, value in zip(factors, values)]
    model = engine.estimate_factor_model(assets, factors, now_ms=400, ridge=D(4))
    assert model.factor_betas["A"]["BTC"] == 0


def test_forged_model_fields_cannot_bypass_input_checks():
    model = replace(_model(), factor_betas={"ALT": {"BTC": False, "ETH": D(1)}, "OTHER": {}})
    with pytest.raises(ValueError, match="invalid fitted loadings"):
        engine.solve_hedge_basket(model, _positions(), _hedges(), now_ms=400)


def test_offsetting_symbol_exposures_cancel_residuals_across_sleeves():
    positions = _positions() + [engine.PositionExposure("ALT", D(-1000), "second pod")]
    risk = engine.decompose_portfolio_risk(_model(), positions, now_ms=400)
    assert risk["gross_notional_usd"] == 2000
    assert risk["total_variance"] == risk["factor_variance_share_pct"] == 0
    assert risk["sleeves"]["second pod"]["factor_exposures"]["ETH"] > 0


@pytest.mark.parametrize("positions", [[], [{"symbol": "ALT", "notional_usd": "1"}],
                                       [{"symbol": "UNKNOWN", "notional_usd": "1", "sleeve": "pod"}],
                                       [{"symbol": "ALT", "notional_usd": True, "sleeve": "pod"}],
                                       [{"symbol": "ALT", "notional_usd": "1", "sleeve": "pod", "email": "bad"}]])
def test_invalid_positions_fail_closed(positions):
    with pytest.raises(ValueError):
        engine.decompose_portfolio_risk(_model(), positions, now_ms=400)


@pytest.mark.parametrize("options", [{"factor_betas": {"BTC": D(1)}}, {"taker_fee_bps": True},
                                     {"slippage_bps_per_100k": D("NaN")}, {"l2_depth_10bps_usd": D("Inf")},
                                     {"max_hedge_notional_usd": D(-1)}, {"lot_notional_usd": D(0)}])
def test_invalid_hedge_telemetry_fails_closed(options):
    with pytest.raises(ValueError):
        engine.solve_hedge_basket(_model(), _positions(), _hedges(**options), now_ms=400)


def test_duplicate_instrument_cannot_double_use_depth():
    with pytest.raises(ValueError, match="duplicate"):
        engine.solve_hedge_basket(_model(), _positions(), _hedges() * 2, now_ms=400)


def test_oversized_lot_cannot_turn_into_a_risk_increasing_hedge():
    hedge = _hedges(lot_notional_usd=D(5000))
    for defcon in (engine.DEFCON_5_CALM, engine.DEFCON_2_SEVERE, engine.DEFCON_1_EMERGENCY):
        result = engine.solve_hedge_basket(_model(), _positions(), hedge, now_ms=400, defcon_level=defcon)
        assert result["hedge_trades"] == []
        assert result["variance_reduction_pct"] == 0
        assert result["reduce_only"] == (defcon != engine.DEFCON_5_CALM)


def test_two_factor_hedge_meets_bounds_through_strictly_reducing_prefixes():
    hedges = _hedges(symbol="BTC-HEDGE") + _hedges(symbol="ETH-HEDGE", factor_betas={"BTC": D(0), "ETH": D(1)})
    model = _model()
    result = engine.solve_hedge_basket(model, _positions(), hedges, now_ms=400,
                                      defcon_level=engine.DEFCON_1_EMERGENCY)
    assert result["factor_bounds_met"] and len(result["hedge_trades"]) == 2
    exposures = result["pre_hedge_factor_betas"].copy()
    last = sum(beta**2 for beta in exposures.values())
    for trade in result["hedge_trades"]:
        factor = trade["symbol"].split("-")[0]
        exposures[factor] += trade["notional_usd"] / 1000
        variance = sum(beta**2 for beta in exposures.values())
        assert variance < last
        last = variance
    assert engine.solve_hedge_basket(model, _positions(), reversed(hedges), now_ms=400,
                                     defcon_level=engine.DEFCON_1_EMERGENCY) == result


def test_lower_cost_substitute_gets_more_allocation():
    hedges = _hedges(symbol="LOW-FEE", taker_fee_bps=D(1)) + _hedges(symbol="HIGH-FEE", taker_fee_bps=D(100))
    result = engine.solve_hedge_basket(_model(), _positions(), hedges, now_ms=400)
    notionals = {trade["symbol"]: abs(trade["notional_usd"]) for trade in result["hedge_trades"]}
    assert notionals["LOW-FEE"] > notionals.get("HIGH-FEE", 0)


def test_cholesky_box_solution_resolves_other_coordinates_after_a_cap():
    with localcontext() as ctx:
        ctx.prec = 60
        values = engine._box_solve([[D(2), D(1)], [D(1), D(2)]], [D(4), D(4)], [D(1), D(5)])
    assert all(abs(actual - expected) < D("1e-50") for actual, expected in zip(values, (D(1), D("1.5"))))


@pytest.mark.parametrize("bad", ["private_key", "apiKey", "customerEmail", "seed_phrase", "password",
                                 "auth_token", "walletAddress", "phone_number", "SSN"])
def test_forbidden_nested_keys(bad):
    assets, factors = _history()
    factors[-1] = engine.FactorReturnBar(400, {bad: D(1), "ETH": D(1)})
    with pytest.raises(ValueError, match="forbidden"):
        engine.estimate_factor_model(assets, factors, now_ms=400)


def _frames():
    return [{"ts_ms": a.ts_ms, "returns": a.returns, "factors": f.factors}
            for a, f in zip(*_history())]


def test_replay_proves_prefix_causality():
    frames = _frames() * 2
    frames = [dict(frame, ts_ms=(i + 1) * 100) for i, frame in enumerate(frames)]
    result = prove_causality(lambda rows: engine.factor_hedge_digest_series(
        rows, _positions(), _hedges()), frames)
    assert result["passed"]
    assert len(result["prefix_sha256"]) == len(frames) - 1
    assert all(len(digest) == 64 for digest in result["prefix_sha256"].values())


def test_full_sample_beta_is_a_failing_negative_control():
    frames = _frames() + [{"ts_ms": 500, "returns": {"ALT": D(50), "OTHER": D(1)},
                           "factors": {"BTC": D(1), "ETH": D(1)}}]

    def leak(rows):
        model = engine.estimate_factor_model(
            [engine.AssetReturnBar(row["ts_ms"], row["returns"]) for row in rows],
            [engine.FactorReturnBar(row["ts_ms"], row["factors"]) for row in rows],
            now_ms=rows[-1]["ts_ms"],
        )
        return [model.factor_betas["ALT"]["BTC"]] * len(rows)

    result = prove_causality(leak, frames, cuts=[4])
    assert result["passed"] is False
    assert result["offending_index"] == 0


def test_snapshot_masks_address_and_detects_tampering():
    address = "0x" + "aA" * 20
    snapshot = engine.build_factor_hedge_snapshot(
        *_history(), [replace(_positions()[0], sleeve=address)], _hedges(venue=address), now_ms=400)
    assert engine.verify_factor_hedge_snapshot(snapshot)
    assert address.lower() not in json.dumps(snapshot).lower()
    assert "[redacted]" in json.dumps(snapshot)
    tampered = deepcopy(snapshot)
    tampered["factor_exposures"]["BTC"] = "0"
    assert not engine.verify_factor_hedge_snapshot(tampered)


def test_snapshot_mapping_inputs_produce_the_same_digest():
    asset_bars, factor_bars = _history()
    assets = [{"ts_ms": bar.ts_ms, "returns": {key: str(value) for key, value in reversed(bar.returns.items())}}
              for bar in reversed(asset_bars)]
    factors = [{"ts_ms": bar.ts_ms, "factors": {key: str(value) for key, value in reversed(bar.factors.items())}}
               for bar in reversed(factor_bars)]
    expected = engine.build_factor_hedge_snapshot(asset_bars, factor_bars, _positions(), _hedges(), now_ms=400)
    assert engine.build_factor_hedge_snapshot(assets, factors, _positions(), _hedges(), now_ms=400) == expected


@pytest.mark.parametrize("changes", [{"paper_shadow_only": 1}, {"live_order_capable": True},
                                      {"three_plane_isolated": False}, {"content_sha256": "bad"},
                                      {"now_ms": True}, {"risk_warnings": None}])
def test_snapshot_verifier_rejects_bad_contract(changes):
    snapshot = engine.build_factor_hedge_snapshot(*_history(), _positions(), _hedges(), now_ms=400)
    assert not engine.verify_factor_hedge_snapshot(snapshot | changes)


def test_snapshot_verifier_rejects_resigned_unmasked_or_unsafe_content():
    snapshot = engine.build_factor_hedge_snapshot(*_history(), _positions(), _hedges(), now_ms=400)
    del snapshot["content_sha256"]
    for changes in ({"risk_warnings": ["0x" + "0" * 40]}, {"summary": {"Customer_ID": "customer"}},
                    {"hedge_basket": {"hedge_trades": [{"dry_run_only": False, "requires_owner_approval": True}]}}):
        body = snapshot | changes
        assert not engine.verify_factor_hedge_snapshot(body | {"content_sha256": engine._digest(body)})


def test_atomic_cli_writes_canonical_snapshot(tmp_path):
    path = tmp_path / "factor.json"
    path.write_text("old")
    subprocess.run([sys.executable, "-X", "specialize=0", "-m", "apex.factor_hedge_engine",
                    "--offline-sample", "--out", str(path)], check=True)
    snapshot = json.loads(path.read_bytes())
    assert engine.verify_factor_hedge_snapshot(snapshot)
    assert snapshot["schema"] == "apex.factor_hedge.v1"
    assert snapshot["paper_shadow_only"] is True
    assert snapshot["live_order_capable"] is False
    assert snapshot["three_plane_isolated"] is True
    assert list(tmp_path.iterdir()) == [path]
    assert path.read_bytes() == (json.dumps(snapshot, sort_keys=True, separators=(",", ":")) + "\n").encode()


def test_atomic_replace_failure_preserves_existing_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "factor.json"
    path.write_text("old")

    def fail(source, destination):
        assert source.parent == destination.parent == path.parent
        assert engine.verify_factor_hedge_snapshot(json.loads(source.read_bytes()))
        raise OSError("replace failed")

    monkeypatch.setattr(engine.os, "replace", fail)
    with pytest.raises(OSError, match="replace failed"):
        engine.main(["--offline-sample", "--out", str(path)])
    assert path.read_text() == "old"
    assert list(tmp_path.iterdir()) == [path]
