"""Adversarial and property-based unit tests for apex/risk_guardrails.py
(GO_LIVE_CHECKLIST B4/B5/B6/B8 + Audit E09, E12, E17, V03, L3, S10)."""
from __future__ import annotations

import math
import random

import pytest

from apex import risk_guardrails as RG


# ------------------------------------------------------------------------------------------------ B4 / E12
def test_b4_kill_switch_exit_band_ships_off_and_escalates_only_when_stalled():
    # Off by default -> always 0.5%
    assert RG.kill_switch_exit_slippage(3600, 0.0, enabled=False) == "0.005"
    # Enabled, healthy fill ratio (>= 50%) -> stays 0.5%
    assert RG.kill_switch_exit_slippage(2400, 0.50, enabled=True) == "0.005"
    assert RG.kill_switch_exit_slippage(2400, 0.90, enabled=True) == "0.005"
    # Enabled, stalled (< 50% filled): 0-15 min 0.5%, 15-30 min 2%, >=30 min 5%
    assert RG.kill_switch_exit_slippage(899, 0.10, enabled=True) == "0.005"
    assert RG.kill_switch_exit_slippage(900, 0.49, enabled=True) == "0.02"
    assert RG.kill_switch_exit_slippage(1799, 0.0, enabled=True) == "0.02"
    assert RG.kill_switch_exit_slippage(1800, 0.0, enabled=True) == "0.05"
    assert RG.kill_switch_exit_slippage(99999, 0.0, enabled=True) == "0.05"
    # Edge cases: NaN/negative elapsed stays 0.5%; NaN fill_ratio treated as unfilled (0.0)
    assert RG.kill_switch_exit_slippage(-10, 0.0, enabled=True) == "0.005"
    assert RG.kill_switch_exit_slippage(float("nan"), 0.0, enabled=True) == "0.005"
    assert RG.kill_switch_exit_slippage(1000, float("nan"), enabled=True) == "0.02"


# ------------------------------------------------------------------------------------------------ B5
def test_b5_funding_stop_scales_inversely_with_leverage_and_caps_daily_drag():
    r1 = RG.leverage_scaled_funding_stop(1.0)
    r3 = RG.leverage_scaled_funding_stop(3.0)
    r5 = RG.leverage_scaled_funding_stop(5.0)
    assert r1 > r3 > r5 > 0
    assert pytest.approx(r1 * 24 * 1.0) == 0.01
    assert pytest.approx(r3 * 24 * 3.0) == 0.01
    assert pytest.approx(r5 * 24 * 5.0) == 0.01
    with pytest.raises(ValueError):
        RG.leverage_scaled_funding_stop(0.0)
    with pytest.raises(ValueError):
        RG.leverage_scaled_funding_stop(float("nan"))


# ------------------------------------------------------------------------------------------------ B6
def test_b6_carry_net_caps_property_invariants_across_200_random_books():
    rng = random.Random(20261121)
    coins = ["BTC", "ETH", "SOL", "AVAX", "DOGE", "SUI", "ARB", "NEAR", "XRP", "ADA"]
    for _ in range(200):
        raw = {c: rng.uniform(-0.4, 0.6) for c in coins}
        capped, _ = RG.enforce_carry_net_caps(raw, max_net_dollar=0.25, max_net_alts=0.25)
        total_net = sum(capped.values())
        alt_net = sum(v for k, v in capped.items() if k not in RG.MAJORS)
        assert abs(total_net) <= 0.25 + 1e-9
        assert abs(alt_net) <= 0.25 + 1e-9
        for c, w_out in capped.items():
            w_in = raw[c]
            assert abs(w_out) <= abs(w_in) + 1e-12, "net cap must never grow a leg"
            assert w_out * w_in >= 0, "net cap must never flip a sign"


def test_b6_drops_non_finite_weights():
    capped, notes = RG.enforce_carry_net_caps({"BTC": float("nan"), "SOL": 0.8, "AVAX": -0.1})
    assert "BTC" not in capped
    assert abs(sum(capped.values())) <= 0.25 + 1e-9
    assert any("non-finite" in n for n in notes)


# ------------------------------------------------------------------------------------------------ B8
def test_b8_stepped_reentry_converges_from_flat_without_turnover_hold():
    target = {f"C{i}": (0.05 if i % 2 == 0 else -0.05) for i in range(40)}  # 2.0x gross, dollar-neutral
    cur = {}
    steps = 0
    while steps < 10:
        nxt, alpha = RG.stepped_reentry_weights(cur, target, max_turnover=0.60, safety_margin=0.95)
        turn = sum(abs(nxt.get(c, 0.0) - cur.get(c, 0.0)) for c in set(nxt) | set(cur))
        assert turn <= 0.60 * 0.95 + 1e-9
        assert abs(sum(nxt.values())) < 1e-9, "dollar-neutrality preserved on every step"
        cur = nxt
        steps += 1
        if alpha == 1.0:
            break
    assert cur == pytest.approx(target)
    assert steps == 4  # 2.0 / 0.57 = 3.51 -> 4 clean passes


# ------------------------------------------------------------------------------------------------ E09
def test_e09_withdrawal_does_not_create_false_drawdown_and_deposit_does_not_hide_loss():
    base_ms = 1_700_000_000_000
    risk = {"peak": 5_000.0, "day_start": 5_000.0}
    # Owner withdraws $1,000 -> equity drops from $5,000 to $4,000
    transfers = [{"time": base_ms + 1_000, "hash": "0xwd1", "delta": {"type": "withdraw", "usdc": "1000.0"}}]
    adj, net, wm = RG.adjust_risk_for_transfers(risk, transfers, last_transfer_ms=base_ms, day_start_ms=base_ms)
    assert net == -1000.0 and wm == base_ms + 1_000
    assert adj["peak"] == 4_000.0 and adj["day_start"] == 4_000.0

    # Idempotence: replaying the same transfer does not adjust twice
    adj2, net2, _ = RG.adjust_risk_for_transfers(adj, transfers, last_transfer_ms=base_ms, day_start_ms=base_ms)
    assert net2 == 0.0 and adj2["peak"] == 4_000.0

    # Deposit of $500 raises peak & day_start so a real loss cannot be hidden
    dep = [{"time": base_ms + 2_000, "hash": "0xdep1", "delta": {"type": "deposit", "usdc": "500.0"}}]
    adj3, net3, _ = RG.adjust_risk_for_transfers(adj, dep, last_transfer_ms=wm, day_start_ms=base_ms)
    assert net3 == 500.0 and adj3["peak"] == 4_500.0 and adj3["day_start"] == 4_500.0


# ------------------------------------------------------------------------------------------------ E17 + V03 + L3
def test_e17_v03_l3_watermark_catches_outage_fills_no_cloid_and_fails_closed():
    armed_ms = 1_000_000_000
    own = lambda c: c.startswith("0xmine")

    # 1. Fail closed when fill read returns None
    res_none, wm_none, why_none = RG.foreign_fills_watermark(
        None, last_clean_ms=armed_ms + 60_000, armed_ms=armed_ms, sent_start_ms=armed_ms, is_own=own
    )
    assert res_none is None and why_none == "fill_read_failed" and wm_none == armed_ms + 60_000

    # 2. 12-hour outage: foreign fill occurred 10 hours ago (outside old 6h window), still caught!
    t_foreign = armed_ms + 2 * 3600_000
    foreign, wm_f, why_f = RG.foreign_fills_watermark(
        [{"coin": "SOL", "time": t_foreign, "cloid": "0xother123"}],
        last_clean_ms=armed_ms + 60_000, armed_ms=armed_ms, sent_start_ms=armed_ms, is_own=own,
    )
    assert len(foreign) == 1 and foreign[0]["reason"] == "foreign_cloid" and why_f == "foreign_fills_detected"
    assert wm_f == armed_ms + 60_000  # watermark does NOT advance past a foreign fill

    # 3. V03: fill with no client id is flagged (stolen agent key omitting cloid)
    no_cid, _, _ = RG.foreign_fills_watermark(
        [{"coin": "BTC", "time": armed_ms + 120_000, "cloid": ""}],
        last_clean_ms=armed_ms + 60_000, armed_ms=armed_ms, sent_start_ms=armed_ms, is_own=own, flag_missing_cloid=True,
    )
    assert len(no_cid) == 1 and no_cid[0]["reason"] == "missing_cloid"

    # 4. L3: fast PC clock (+60s skew) catches a foreign fill 30s before PC's armed_ms
    skew_f, _, _ = RG.foreign_fills_watermark(
        [{"coin": "BTC", "time": armed_ms - 30_000, "cloid": "0xother999"}],
        last_clean_ms=0, armed_ms=armed_ms, sent_start_ms=armed_ms, clock_skew_s=60.0, is_own=own,
    )
    assert len(skew_f) == 1 and skew_f[0]["coin"] == "BTC"


# ------------------------------------------------------------------------------------------------ S10
def test_s10_rejects_non_canonical_and_depegged_xmr1_spot_token():
    spot_meta = {
        "tokens": [
            {"name": "UBTC", "isCanonical": True, "fullName": "BTC"},
            {"name": "XMR1", "isCanonical": False, "fullName": "XMR - Wagyu.xyz"},
            {"name": "UDEPEG", "isCanonical": True, "fullName": "Test Canonical Depeg"},
        ]
    }
    pairs = {"BTC": "UBTC", "XMR": "XMR1", "DEPEG": "UDEPEG"}
    perp_mids = {"BTC": 95_000.0, "XMR": 456.98, "DEPEG": 100.0}
    spot_mids = {"UBTC": 95_010.0, "XMR1": 0.702, "UDEPEG": 80.0}

    ok, rej = RG.filter_canonical_spot_pairs(pairs, spot_meta, perp_mids, spot_mids, max_basis_abs=0.05)
    assert ok == {"BTC": "UBTC"}
    assert "XMR" in rej and "non-canonical" in rej["XMR"]
    assert "DEPEG" in rej and "basis depeg" in rej["DEPEG"]
