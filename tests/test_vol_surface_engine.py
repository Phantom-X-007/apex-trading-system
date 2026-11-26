from __future__ import annotations

from dataclasses import asdict, replace
from decimal import Decimal as D, ROUND_DOWN, localcontext
import hashlib
import json
import os
import subprocess
import sys

import pytest

from apex import vol_surface_engine as vol
from apex.replay_harness import prove_causality


DAY = 86_400_000
NOW = 1_800_000_000_000
SPOT = D("100")


def quote(strike=100, side="call", iv="0.50", *, days=30, oi=10, size=1, **kwargs):
    return vol.OptionQuote(
        underlying=kwargs.pop("underlying", "BTC"), venue=kwargs.pop("venue", "fixture"),
        expiry_ms=NOW + days * DAY, strike=D(str(strike)), opt_type=side,
        bid_iv=None, ask_iv=None, mark_iv=D(iv), open_interest_contracts=D(str(oi)),
        contract_size=D(str(size)), ts_ms=kwargs.pop("ts_ms", NOW), **kwargs,
    )


def asset(quotes, **kwargs):
    return vol.build_vol_surface_snapshot({"BTC": SPOT}, quotes, NOW, **kwargs)["assets"]["BTC"]


def test_black_scholes_put_call_parity_and_greek_units():
    s, k, t, iv, r, q = map(D, ("100", "97", "0.5", "0.3", "0.04", "0.02"))
    call = vol.black_scholes(s, k, t, iv, "call", r=r, q=q)
    put = vol.black_scholes(s, k, t, iv, "put", r=r, q=q)
    assert all(isinstance(value, D) and value.is_finite() for value in asdict(call).values())
    assert call.price_usd - put.price_usd == pytest.approx(s * (-q * t).exp() - k * (-r * t).exp(), abs=D("1e-11"))
    assert call.delta - put.delta == pytest.approx((-q * t).exp(), abs=D("1e-13"))
    assert D(0) < call.delta < D(1) and -D(1) < put.delta < D(0)
    assert call.gamma == put.gamma > 0 and call.vega == put.vega > 0
    assert call.theta < 0 and put.theta < 0
    assert call.gamma == pytest.approx(D("0.0178169463303886"), abs=D("1e-15"))


@pytest.mark.parametrize("slot,value", [(0, -1), (1, 0), (2, -1), (3, True), (4, "p"), (3, D("sNaN"))])
def test_pricer_fails_closed(slot, value):
    args = [SPOT, SPOT, D("0.25"), D("0.5"), "put"]
    args[slot] = value
    with pytest.raises(ValueError):
        vol.black_scholes(*args)


@pytest.mark.parametrize("front,back,shape", [("0.40", "0.60", "CONTANGO"), ("0.60", "0.40", "BACKWARDATION")])
def test_skew_interpolates_deltas_and_vrp_interpolates_total_variance(front, back, shape):
    quotes = [quote(100, iv=front, days=20), quote(100, "put", front, days=20),
              quote(125, iv="0.50", days=20), quote(81, "put", "0.70", days=20),
              quote(100, iv=back, days=40), quote(100, "put", back, days=40)]
    result = asset(quotes, realized_vol_by_asset={"BTC": D("0.30")})
    front_bucket = result["expiries"][0]
    atm, call, put = (front_bucket[key] for key in ("atm_iv", "call_25d_iv", "put_25d_iv"))
    assert front_bucket["dte_days"] == 20 and atm == D(front)
    assert min(D(front), D("0.50")) < call < max(D(front), D("0.50"))
    assert D(front) < put < D("0.70")
    assert front_bucket["rr25_vol_pts"] == pytest.approx((call - put) * 100, abs=D("1e-24"))
    assert front_bucket["bf25_vol_pts"] == pytest.approx(((call + put) / 2 - atm) * 100, abs=D("1e-24"))
    term = result["term_structure"]
    assert term == {"front_atm_iv": D(front), "back_atm_iv": D(back),
                    "slope_vol_pts": (D(back) - D(front)) * 100, "shape": shape}
    iv_30d = ((20 * D(front)**2 + 40 * D(back)**2) / 60).sqrt()
    assert result["atm_30d_iv_pct"] == pytest.approx(iv_30d * 100, abs=D("1e-24"))
    assert result["vrp_vol_pts"] == pytest.approx((iv_30d - D("0.30")) * 100, abs=D("1e-24"))
    assert asset(quotes)["vrp_vol_pts"] is None
    assert asset(quotes[:4], realized_vol_by_asset={"BTC": D("0.3")})["vrp_vol_pts"] is None


def test_skew_nearest_quote_fallback_with_one_side_missing():
    expiry = asset([quote(100, iv="0.4"), quote(105, iv="0.5")])["expiries"][0]
    assert expiry["atm_iv"] == D("0.4") and expiry["call_25d_iv"] == D("0.5")
    assert expiry["put_25d_iv"] is expiry["rr25_vol_pts"] is expiry["bf25_vol_pts"] is None


def test_gex_sign_totals_and_analytical_flip():
    call, put = quote(110, oi=50, size=2), quote(90, "put", oi=100)
    flip = (call.strike * put.strike).sqrt() * (-call.mark_iv**2 * D(30) / D(730)).exp()
    chain = [call, put]
    pos = asset(chain)["gex"]
    assert pos["regime"] == "POSITIVE_GAMMA_PIN"
    assert pos["zero_gamma_flip_px"] == pytest.approx(flip, abs=D("0.002"))
    call_gex = asset([call])["gex"]
    put_gex = asset([put])["gex"]
    assert call_gex["zero_gamma_flip_px"] is put_gex["zero_gamma_flip_px"] is None
    assert put_gex["regime"] == "NEGATIVE_GAMMA_ACCEL"
    price = vol.black_scholes(SPOT, call.strike, D(30) / 365, call.mark_iv, "call")
    assert call_gex["total_net_gex_usd"] == price.gamma * 100 * SPOT**2 * D("0.01")
    assert pos["total_net_gex_usd"] == call_gex["total_net_gex_usd"] + put_gex["total_net_gex_usd"]
    net_zero = asset([call, replace(call, opt_type="put")])["gex"]
    assert net_zero["regime"] == "NEUTRAL_GAMMA" and net_zero["zero_gamma_flip_px"] is None


def test_exact_grid_zero_is_a_flip_only_with_a_sign_change():
    cfg = vol.VolSurfaceConfig(r=D("-0.125"))
    chain = [quote(125), quote(80, "put")]
    assert asset(chain, cfg=cfg)["gex"]["zero_gamma_flip_px"] == pytest.approx(SPOT, abs=D("0.0001"))


def test_gamma_flip_still_brackets_near_expiry_when_binary_density_underflows():
    chain = [replace(quote(80), expiry_ms=NOW + 1), replace(quote(115, "put"), expiry_ms=NOW + 1)]
    gex = asset(chain)["gex"]
    assert gex["zero_gamma_flip_px"] == pytest.approx(D(80 * 115).sqrt(), abs=D("0.25"))
    assert gex["regime"] == "NEGATIVE_GAMMA_ACCEL"
    assert len(vol.snapshot_json(gex)) < 2000


def test_walls_aggregate_contract_oi_and_max_pain_uses_front_weighted_payout():
    chain = [quote(90, oi=2, size=5), quote(100, oi=3), quote(110, oi=20),
             quote(110, "put", oi=8), quote(100, "put", oi=5),
             quote(90, "put", days=60, oi=100)]
    gex = asset(chain)["gex"]
    assert (gex["call_wall_strike"], gex["put_wall_strike"], gex["max_pain_strike"]) == (110, 90, 100)
    assert asset([quote(90, oi=0), quote(100, "put", oi=0)])["gex"]["max_pain_strike"] is None
    assert asset([quote(90), quote(110, "put")])["gex"]["max_pain_strike"] == 90


def test_tail_hedge_scores_expiry_shocks_and_enforces_annual_budget():
    quotes = [quote(90, "put", mark_px_usd=D("2")), quote(85, "put", size=2, mark_px_usd=D("1")),
              quote(65, "put", mark_px_usd=D("0.01")), quote(101, "put"),
              quote(84, "put", mark_px_usd=D("0"))]
    equity = D("100000")
    cfg = vol.VolSurfaceConfig(hedge_ratio=D("0.25"), max_annualized_carry_cost_pct=D("2"))
    hedge = asset(quotes, portfolio_equity_usd=equity, cfg=cfg)["tail_hedge"]
    best = hedge["recommended_put"]
    assert best["strike"] == 85 and best["contracts"] == 125 and best["premium_cost_usd"] == 125
    assert best["annualized_carry_cost_pct"] == pytest.approx(D("1.52083333333333333333"), abs=D("1e-19"))
    assert best["convexity_payoff_ratio_25pct"] == 20
    assert [(row["shock_pct"], row["gross_payoff_usd"]) for row in best["scenarios"]] == [(-15, 0), (-25, 2500), (-40, 6250)]
    assert {entry["strike"] for entry in hedge["candidates"]} == {85, 90}
    assert not next(entry for entry in hedge["candidates"] if entry["strike"] == 90)["within_budget"]
    higher_cap = replace(cfg, max_annualized_carry_cost_pct=D(10))
    hedge = asset(quotes, portfolio_equity_usd=equity, cfg=higher_cap)["tail_hedge"]
    assert all(row["within_budget"] for row in hedge["candidates"])
    assert hedge["recommended_put"]["strike"] == 85
    assert asset(quotes, portfolio_equity_usd=equity, cfg=replace(cfg, max_annualized_carry_cost_pct=D(0)))["tail_hedge"]["recommended_put"] is None
    assert asset(quotes)["tail_hedge"] is None


@pytest.mark.parametrize("fields,reason", [
    ({"ts_ms": NOW - 60_001}, "stale_quote"), ({"ts_ms": NOW + 1}, "future_quote"),
    ({"ts_ms": True}, "invalid_ts_ms"), ({"expiry_ms": NOW}, "expired_quote"),
    ({"expiry_ms": -1}, "invalid_expiry_ms"), ({"opt_type": "C"}, "invalid_opt_type"),
    ({"bid_iv": D("0.7"), "ask_iv": D("0.6")}, "inverted_iv_spread"),
    ({"bid_iv": False}, "invalid_bid_iv"), ({"ask_iv": D("NaN")}, "invalid_ask_iv"),
    ({"strike": D("NaN")}, "invalid_strike"), ({"strike": -1}, "invalid_strike"),
    ({"mark_iv": D("Infinity")}, "invalid_mark_iv"), ({"mark_iv": D("0.009")}, "invalid_mark_iv"),
    ({"open_interest_contracts": True}, "invalid_open_interest_contracts"),
    ({"open_interest_contracts": -1}, "invalid_open_interest_contracts"),
    ({"contract_size": 0}, "invalid_contract_size"), ({"mark_px_usd": float("inf")}, "invalid_mark_px_usd"),
    ({"underlying": "ETH"}, "missing_spot"),
])
def test_invalid_quotes_reason_is_explicit(fields, reason):
    snap = vol.build_vol_surface_snapshot({"BTC": SPOT}, [replace(quote(), **fields)], NOW)
    assert [row["reason"] for row in snap["rejections"]] == [reason]
    assert snap["summary"]["regime"] == "NO_DATA"


def test_rejected_inputs_can_coexist_with_fresh_data():
    snap = vol.build_vol_surface_snapshot(
        {"BAD": True, "BTC": SPOT}, [quote(ts_ms=NOW - 60_000), quote(110, underlying="BAD"), {}],
        NOW, {"BTC": D("-Inf")}, portfolio_equity_usd=False,
    )
    assert {row["reason"] for row in snap["rejections"]} == {
        "invalid_spot", "missing_spot", "invalid_quote", "invalid_realized_vol_ann", "invalid_portfolio_equity_usd",
    }
    assert snap["summary"]["regime"] == "POSITIVE_GAMMA_PIN"
    assert snap["assets"]["BTC"]["tail_hedge"] is None


def test_summary_and_digest_are_invariant_to_input_order_and_decimal_context():
    quotes = [quote(days=20, iv="0.8", oi=20), quote(102, "put", "0.9", days=20, oi=90),
              quote(days=40, iv="0.5"), quote(100, "put", underlying="ETH")]
    spots = {"BTC": SPOT, "ETH": SPOT}
    snap = vol.build_vol_surface_snapshot(spots, quotes, NOW)
    assert snap["summary"] == {"regime": "NEGATIVE_GAMMA_ACCEL", "top_negative_gex_asset": "BTC",
                               "steepest_put_skew_asset": "BTC", "term_structure_alert": True}
    with localcontext(prec=6, rounding=ROUND_DOWN):
        same = vol.build_vol_surface_snapshot(dict(reversed(list(spots.items()))), reversed(quotes), NOW)
    assert snap == same
    assert vol.snapshot_json(snap) == vol.snapshot_json(same)
    assert len(snap["snapshot_sha256"]) == 64
    assert snap["snapshot_sha256"] != vol.build_vol_surface_snapshot(spots, quotes, NOW + 1)["snapshot_sha256"]


def test_same_venue_instrument_counts_latest_quote_once_and_conflicts_fail_closed():
    latest = quote()
    old = replace(latest, ts_ms=NOW - 1, open_interest_contracts=D(99))
    snap = vol.build_vol_surface_snapshot({"BTC": SPOT}, [latest, old, latest], NOW)
    rows = snap["assets"]["BTC"]["gex"]["strikes"]
    assert len(rows) == 1 and rows[0]["call_oi_contracts"] == 10
    assert {r["reason"] for r in snap["rejections"]} == {"duplicate_quote", "superseded_quote"}
    conflict = replace(latest, open_interest_contracts=D(11))
    snap = vol.build_vol_surface_snapshot({"BTC": SPOT}, [latest, old, conflict], NOW)
    assert snap["summary"]["regime"] == "NO_DATA"


def test_replay_prefix_hashes_survive_suffix_mutations_and_harness_detects_a_leak():
    frames = [{"now_ms": NOW + i * 1000, "spot_by_asset": {"BTC": SPOT + i},
               "quotes": [asdict(quote(ts_ms=NOW + i * 1000)), asdict(quote(90, "put"))],
               "realized_vol_by_asset": {"BTC": D("0.4") + i / D(100)},
               "portfolio_equity_usd": D("100000")} for i in range(4)]
    cfg = vol.VolSurfaceConfig(gamma_grid_steps=12)

    def signal(rows):
        return vol.vol_surface_digest_series(rows, cfg)

    digests = signal(frames)
    assert len(set(digests)) == len(frames) and all(isinstance(d, D) for d in digests)
    assert digests[0] == D(int(vol.build_vol_surface_snapshot(**frames[0], cfg=cfg)["snapshot_sha256"], 16))
    proof = prove_causality(signal, frames, seed=17)
    assert proof["passed"] and sorted(proof["prefix_sha256"]) == [1, 2, 3]
    assert all(len(digest) == 64 for digest in proof["prefix_sha256"].values())
    leaky = prove_causality(lambda rows: [signal(rows)[-1]] * len(rows), frames, seed=17)
    assert not leaky["passed"] and leaky["offending_index"] == 0


def test_offline_cli_atomically_replaces_existing_file_with_canonical_json(tmp_path):
    path = tmp_path / "state" / "vol_surface.json"
    path.parent.mkdir()
    path.write_text("old snapshot", encoding="utf-8")
    alias = path.with_name("previous.json")
    os.link(path, alias)
    subprocess.run([sys.executable, "-X", "specialize=0", "-m", "apex.vol_surface_engine",
                    "--offline-sample", "--out", str(path)], check=True)
    wire = json.loads(path.read_text(encoding="utf-8"))
    assert wire["schema"] == "apex.vol_surface.v1" and wire["paper_shadow_only"] is True
    assert wire["live_order_capable"] is False and wire["assets"]
    assert isinstance(next(iter(wire["assets"].values()))["spot_usd"], str)
    digest = wire.pop("snapshot_sha256")
    assert digest == hashlib.sha256(json.dumps(wire, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert alias.read_text(encoding="utf-8") == "old snapshot"
    assert sorted(p.name for p in path.parent.iterdir()) == ["previous.json", "vol_surface.json"]
