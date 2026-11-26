"""stack_omni (testnet and paper only): it never reaches mainnet, its live-edge and Grand Main parts fail closed on stale, future-dated or
malformed books, a non-finite bandit scale never sizes a leg up, its caps hold, and Grand Main sleeves are matched to coins by whole tokens."""
import contextlib
import json
import math
import random
from pathlib import Path

import pandas as pd
import pytest

from apex.live import mainnet as mn
from apex.live import stack_exec as se

NOW = pd.Timestamp("2026-11-25T03:00:00")
FRESH = "2026-11-25T02:45:00Z"


def _book(tmp_path, positions, families=None, as_of=FRESH, nav="200000.00", name="book_state.json"):
    p = tmp_path / name
    p.write_text(json.dumps({"as_of_utc": as_of, "nav_usd": nav, "by_family": families or [], "open_positions": positions}), encoding="utf-8")
    return p


def _gm(tmp_path, weights, as_of=FRESH, name="gm.json", key="target_weights"):
    # The producer's shape: apex.fund.grand_main_live_shadow writes hl_only_snapshot.target_weights.
    p = tmp_path / name
    p.write_text(json.dumps({"as_of_utc": as_of, "hl_only_snapshot": {key: weights}}), encoding="utf-8")
    return p


def _leg(coin, side="long", notional="10000.00", vector="MOMENTUM_BREAKOUT", venue="hyperliquid"):
    return {"venue": venue, "coin": coin, "side": side, "notional_usd": notional, "vector": vector}


# ---------------------------------------------------------------------------------------------------------- (1) never mainnet
def test_stack_omni_is_not_a_mainnet_runner_and_run_kwargs_refuses_it():
    assert "stack_omni" not in mn.MAINNET_RUNNERS
    cfg = {**mn.DEFAULTS, "runner": "stack_omni"}
    for preview in (False, True):
        with pytest.raises(ValueError, match="stack_omni"):
            mn.run_kwargs(cfg, preview=preview)
    with pytest.raises(ValueError):                       # refused before anything else is read from the config
        mn.run_kwargs({"runner": "stack_omni"})


# ---------------------------------------------------------------------------------------------------------- (2) stale / future
def test_a_fresh_book_adds_its_hl_legs_and_a_stale_or_future_dated_one_adds_nothing(tmp_path):
    legs = [_leg("ACE", "short"), _leg("PAXG", "long", vector="MACRO_GOLD_TREND")]
    gm_missing = tmp_path / "missing_gm.json"
    w, notes = se._omni_live_edge_extras(NOW, book_path=_book(tmp_path, legs), gm_path=gm_missing)
    assert w["ACE"] < 0 < w["PAXG"]
    assert any(n.startswith("live_edge_10fam:") and "HL legs" in n for n in notes)

    stale = _book(tmp_path, legs, as_of="2026-11-24T22:59:00Z", name="stale.json")         # 4.02 h old
    w, notes = se._omni_live_edge_extras(NOW, book_path=stale, gm_path=gm_missing)
    assert w == {} and any("stale" in n for n in notes)

    future = _book(tmp_path, legs, as_of="2026-11-25T03:30:00Z", name="future.json")       # half an hour ahead of now
    w, notes = se._omni_live_edge_extras(NOW, book_path=future, gm_path=gm_missing)
    assert w == {} and any("in the future" in n for n in notes)

    near = _book(tmp_path, legs, as_of="2026-11-25T03:03:00Z", name="near.json")           # 3 minutes ahead: inside the clock tolerance
    w, _ = se._omni_live_edge_extras(NOW, book_path=near, gm_path=gm_missing)
    assert set(w) == {"ACE", "PAXG"}

    for bad in ({"as_of_utc": FRESH, "nav_usd": "0"}, {"nav_usd": "100.0"}, {"as_of_utc": "not a time", "nav_usd": "100.0"}):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps({**bad, "open_positions": legs}), encoding="utf-8")
        w, notes = se._omni_live_edge_extras(NOW, book_path=p, gm_path=gm_missing)
        assert w == {} and any(n.startswith("live_edge_10fam:") and "adds nothing" in n for n in notes)


def test_a_missing_book_adds_nothing_and_says_so(tmp_path):
    w, notes = se._omni_live_edge_extras(NOW, book_path=tmp_path / "none.json", gm_path=tmp_path / "none_gm.json")
    assert w == {}
    assert any(n.startswith("live_edge_10fam: no book at") and "none.json" in n for n in notes)
    assert any(n.startswith("grand_main_hl: no snapshot at") and "none_gm.json" in n for n in notes)
    gm = tmp_path / "empty_gm.json"
    gm.write_text("{}", encoding="utf-8")
    assert any(n == "grand_main_hl: no as_of_utc, adds nothing" for n in se._omni_live_edge_extras(NOW, book_path=tmp_path / "x", gm_path=gm)[1])


# ---------------------------------------------------------------------------------------------------------- (3) bandit scale
@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), True, "1.4", [1.2], {"x": 1}])
def test_a_non_finite_or_non_numeric_bandit_scale_drops_the_family_never_sizes_it_up(tmp_path, bad):
    legs = [_leg("ACE", notional="20000.00", vector="FAM_A"), _leg("BOB", notional="20000.00", vector="FAM_B")]
    base = se._omni_live_edge_extras(NOW, book_path=_book(tmp_path, legs, [{"family": "FAM_A", "bandit_scale": 1.0}], name="b.json"),
                                     gm_path=tmp_path / "none")[0]
    w, notes = se._omni_live_edge_extras(NOW, book_path=_book(tmp_path, legs, [{"family": "FAM_A", "bandit_scale": bad}]),
                                         gm_path=tmp_path / "none")
    assert "ACE" not in w and abs(w.get("ACE", 0.0)) <= abs(base["ACE"])                  # dropped, never the 1.50x maximum
    assert w["BOB"] == pytest.approx(base["BOB"])                                          # the other family is untouched
    assert any("dropped FAM_A" in n for n in notes)


def test_bandit_scales_are_clamped_and_zero_is_the_floor_not_one(tmp_path):
    assert se._omni_bandit_scale(None) == 1.0
    assert se._omni_bandit_scale(0.0) == se.OMNI_BANDIT_MIN                               # the book's paused bleeder: was turned into 1.0
    assert se._omni_bandit_scale(1.75) == se.OMNI_BANDIT_MAX
    assert se._omni_bandit_scale(-3) == se.OMNI_BANDIT_MIN
    assert se._omni_bandit_scale(1.2) == 1.2
    for bad in (float("nan"), float("inf"), True, False, "1.0", [1.0]):
        assert se._omni_bandit_scale(bad) is None
    legs = [_leg("ACE", notional="20000.00", vector="FAM_A")]
    w0 = se._omni_live_edge_extras(NOW, book_path=_book(tmp_path, legs, [{"family": "FAM_A", "bandit_scale": 0.0}]), gm_path=tmp_path / "x")[0]
    w1 = se._omni_live_edge_extras(NOW, book_path=_book(tmp_path, legs, [{"family": "FAM_A", "bandit_scale": 1.0}], name="o.json"),
                                   gm_path=tmp_path / "x")[0]
    assert w0["ACE"] == pytest.approx(w1["ACE"] * se.OMNI_BANDIT_MIN)


def test_a_nan_in_the_book_file_itself_is_read_and_still_cannot_inflate(tmp_path):
    """json.dumps writes NaN by default and the reader accepts it: the realistic path for a NaN scale."""
    p = tmp_path / "nan.json"
    p.write_text('{"as_of_utc": "%s", "nav_usd": "200000", "by_family": [{"family": "F", "bandit_scale": NaN}], '
                 '"open_positions": [{"venue": "hyperliquid", "coin": "ACE", "side": "long", "notional_usd": "20000", "vector": "F"}]}' % FRESH,
                 encoding="utf-8")
    w, notes = se._omni_live_edge_extras(NOW, book_path=p, gm_path=tmp_path / "none")
    assert w == {} and any("dropped F" in n for n in notes)


# ---------------------------------------------------------------------------------------------------------- (4) caps
def test_per_coin_and_arb_leg_caps_hold(tmp_path):
    legs = [_leg("ACE", notional="90000.00", vector=f"FAM_{i}") for i in range(6)]                 # six big legs on one coin
    legs += [_leg("ARB", notional="90000.00", vector="CROSS_VENUE_FUNDING_ARB")]
    legs += [_leg("SHORTY", "short", notional="90000.00", vector=f"FAM_{i}") for i in range(6)]
    w, _ = se._omni_live_edge_extras(NOW, book_path=_book(tmp_path, legs), gm_path=tmp_path / "none")
    assert w["ACE"] == pytest.approx(se.OMNI_LIVE_EDGE_MAX_COIN)
    assert w["SHORTY"] == pytest.approx(-se.OMNI_LIVE_EDGE_MAX_COIN)
    assert w["ARB"] == pytest.approx(0.04)


def test_the_sleeve_gross_is_scaled_to_its_cap_and_signs_are_kept(tmp_path):
    legs = [_leg(f"C{i:02d}", "long" if i % 2 else "short", notional="90000.00") for i in range(30)]
    w, notes = se._omni_live_edge_extras(NOW, book_path=_book(tmp_path, legs), gm_path=tmp_path / "none")
    assert len(w) == 30
    assert sum(abs(v) for v in w.values()) == pytest.approx(se.OMNI_LIVE_EDGE_MAX_GROSS)
    assert all((v > 0) == (int(c[1:]) % 2 == 1) for c, v in w.items())
    assert all(abs(v) <= se.OMNI_LIVE_EDGE_MAX_COIN + 1e-12 for v in w.values())


def test_caps_hold_on_random_books(tmp_path):
    rng = random.Random(20261125)
    coins = ["BTC", "ETH", "SOL", "ACE", "PAXG", "HYPE", "DOGE", "XYZ:TSLA", "LINK-PERP"]
    fams = ["MOMENTUM_BREAKOUT", "CROSS_VENUE_FUNDING_ARB", "LIQUIDATION_REBOUND", "MACRO_GOLD_TREND", "F_NAN"]
    for k in range(60):
        legs = [_leg(rng.choice(coins), rng.choice(["long", "short"]), notional=f"{rng.uniform(1, 400000):.2f}", vector=rng.choice(fams),
                     venue=rng.choice(["hyperliquid", "hyperliquid", "binance"])) for _ in range(rng.randint(0, 40))]
        scales = [{"family": f, "bandit_scale": (float("nan") if f == "F_NAN" else rng.uniform(-1, 3))} for f in fams]
        w, _ = se._omni_live_edge_extras(NOW, book_path=_book(tmp_path, legs, scales, name=f"r{k}.json"), gm_path=tmp_path / "none")
        assert all(math.isfinite(v) and abs(v) <= se.OMNI_LIVE_EDGE_MAX_COIN + 1e-12 for v in w.values())
        assert sum(abs(v) for v in w.values()) <= se.OMNI_LIVE_EDGE_MAX_GROSS + 1e-9
        assert "HYPE" not in w and "LINK-PERP" not in w
        # every coin the sleeve holds has a Hyperliquid leg from a family with a finite scale: F_NAN's legs alone never add a coin
        held = {leg["coin"].upper().removesuffix("-PERP") for leg in legs if leg["vector"] != "F_NAN" and leg["venue"] == "hyperliquid"}
        assert set(w) <= held


# ---------------------------------------------------------------------------------------------------------- (5) Grand Main matching
def test_grand_main_sleeves_match_coins_by_whole_tokens():
    assert se._omni_gm_coin("vol_isolated") is None
    assert se._omni_gm_coin("isolated_fresh_bandit") is None
    assert se._omni_gm_coin("intent_rfq_solver") is None
    assert se._omni_gm_coin("solana_atomic_arb") is None
    assert se._omni_gm_coin("w7_crypto_6factor_fama_macbeth") is None
    assert se._omni_gm_coin("ethena_basis") is None
    assert se._omni_gm_coin("consolidation_breakout") is None
    assert se._omni_gm_coin("sol_trend_4h") == "SOL"
    assert se._omni_gm_coin("ETH-momentum") == "ETH"
    assert se._omni_gm_coin("btc.carry") == "BTC"
    assert se._omni_gm_coin("hl_native_paxg_gold") == "PAXG"
    assert se._omni_gm_coin("core_asia_breakout_gold_btc") == "PAXG"                     # first match wins, as authored


def test_a_vol_isolated_sleeve_does_not_tilt_sol_and_each_coins_total_is_capped(tmp_path):
    gm = _gm(tmp_path, {"vol_isolated": 0.5, "intent_rfq_solver": 0.5, "w7_crypto_6factor_fama_macbeth": 0.4,
                        "btc_trend": 0.4, "btc_carry": 0.4, "btc_basis": 0.4,                         # 3 x clamp 0.10 -> total held at 0.10
                        "sol_trend": -0.2, "hl_native_paxg_gold": 1.0, "gold_slow": 1.0, "nan_btc": float("nan"),
                        "flag_btc": True, "text_btc": "0.4"})
    w, notes = se._omni_live_edge_extras(NOW, book_path=tmp_path / "none", gm_path=gm)
    assert "ETH" not in w
    assert w["SOL"] == pytest.approx(-0.04)                                                # only sol_trend: -0.2 x 0.20
    assert w["BTC"] == pytest.approx(0.10)
    assert w["PAXG"] == pytest.approx(0.12)
    assert any("grand_main_hl: 6 Real-PC pillar tilts applied" in n for n in notes)


def test_grand_main_overlay_fails_closed_with_a_note(tmp_path):
    cases = {
        "stale": _gm(tmp_path, {"btc_trend": 0.4}, as_of="2026-11-23T02:00:00Z", name="stale.json"),
        "in the future": _gm(tmp_path, {"btc_trend": 0.4}, as_of="2026-11-25T05:00:00Z", name="future.json"),
        "no target_weights": tmp_path / "nokey.json",
        "unavailable": tmp_path / "torn.json",
    }
    (tmp_path / "nokey.json").write_text(json.dumps({"as_of_utc": FRESH, "hl_only_snapshot": {"weights": {"btc_trend": 0.4}}}), encoding="utf-8")
    # Not a torn file: a torn file takes fsutil's corrupt-file path, which tells the owner through hl_status.popup.
    (tmp_path / "torn.json").write_text(json.dumps([{"as_of_utc": FRESH}]), encoding="utf-8")
    for why, path in cases.items():
        w, notes = se._omni_live_edge_extras(NOW, book_path=tmp_path / "none", gm_path=path)
        assert w == {}, why
        assert any(n.startswith("grand_main_hl:") and why in n for n in notes), (why, notes)


def test_the_overlay_is_deterministic(tmp_path):
    legs = [_leg(f"C{i}", "long" if i % 3 else "short", notional=f"{1000 * (i + 1)}.00") for i in range(25)]
    book, gm = _book(tmp_path, legs), _gm(tmp_path, {"btc_trend": 0.3, "eth_carry": -0.2})
    a = se._omni_live_edge_extras(NOW, book_path=book, gm_path=gm)
    b = se._omni_live_edge_extras(NOW, book_path=book, gm_path=gm)
    assert a == b


# ---------------------------------------------------------------------------------------------------------- hourly()
def test_omni_first_start_waits_for_the_trend_and_ml_targets(tmp_path, monkeypatch):
    monkeypatch.setattr(se, "STATE_OMNI", tmp_path / "fresh")
    monkeypatch.setattr(se, "SLEEVES_MAX", (("trend", tmp_path / "none.json"),))
    monkeypatch.setattr(se, "run", lambda **k: pytest.fail("must wait"))
    assert se.hourly(omni=True, env={})["status"] == "waiting"


def test_hourly_maps_omni_to_stack_omni(monkeypatch):
    seen = {}
    monkeypatch.setattr(se, "run", lambda **kw: seen.update(kw) or {"status": "held"})
    monkeypatch.setattr(se, "SLEEVES_MAX", ())
    monkeypatch.setattr(se, "state_lock", contextlib.nullcontext)
    se.hourly(omni=True, env={})
    assert seen["state"] == se.STATE_OMNI and seen["extras"] is se._omni_extras and seen["hedge"] is False


def test_grand_main_overlay_reads_the_key_the_producer_writes(tmp_path):
    # The producer (grand_main_live_shadow) writes hl_only_snapshot.target_weights; the reader once asked only for latest_target_weights.
    src = Path("apex/fund/grand_main_live_shadow.py").read_text(encoding="utf-8")
    assert '"hl_only_snapshot": hl_snapshot_box' in src and '"target_weights"' in src
    new = se._omni_live_edge_extras(NOW, book_path=tmp_path / "none", gm_path=_gm(tmp_path, {"btc_trend": 0.4}, name="new.json"))
    old = se._omni_live_edge_extras(NOW, book_path=tmp_path / "none", gm_path=_gm(tmp_path, {"btc_trend": 0.4}, name="old.json", key="latest_target_weights"))
    assert new[0] == old[0] == {"BTC": pytest.approx(0.08)}


def test_grand_main_sleeves_that_name_no_coin_add_nothing_and_say_so(tmp_path):
    # Today's real Grand Main sleeves (2026-11-25 snapshot) are multi-coin books: none names PAXG/BTC/ETH/SOL, so no tilt.
    real = {"core_hl_carry_binance_ranked": 0.579242, "core_ma50_trend_20coin": 0.11203,
            "hl_native_carry_unlock_netted": 0.13504, "hl_native_pm_hype_hedge": 0.501303}
    w, notes = se._omni_live_edge_extras(NOW, book_path=tmp_path / "none", gm_path=_gm(tmp_path, real))
    assert w == {}
    assert "grand_main_hl: none of 4 sleeves names a tilted coin (PAXG, BTC, ETH, SOL), adds nothing" in notes
