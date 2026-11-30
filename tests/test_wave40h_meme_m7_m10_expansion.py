"""Wave 40-H tests: Meme Desk M7-M10 Expansion + Live H1/H2 Shield Integration (Pure Lane A)."""
from __future__ import annotations

import ast
import json
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal as D, localcontext
from pathlib import Path

import pytest

from apex.ground_truth.thermal_and_onchain import UnlockCexInflowEvent
from apex.meme_desk import m7_m10_expansion_engine as engine

SEC = 1_000
HOUR = 3_600_000
DAY = 86_400_000
T = 1_796_046_000_000  # 2026-11-30T13:40:00Z


# ---------------------------------------------------------------------------
# Reusable clean fixtures
# ---------------------------------------------------------------------------
def _clean_h1(now_ms: int = T, *, perp_listed: bool = False) -> dict:
    return {
        "volume_usd": D("4000"),
        "unique_traders": 80,
        "baseline_volume_per_trader_usd": D("100"),
        "circular_flow_ratio": D("0.02"),
        "shared_funder_ratio": D("0.05"),
        "volume_multiple": D("1.2"),
        "holder_growth_ratio": D("0.15"),
        "round_repeat_ratio": D("0.04"),
        "perp_listed": perp_listed,
        "observed_ms": now_ms,
    }


def _wash_h1(now_ms: int = T, *, perp_listed: bool = False) -> dict:
    return {
        "volume_usd": D("40000"),
        "unique_traders": 100,
        "baseline_volume_per_trader_usd": D("100"),
        "circular_flow_ratio": D("0.40"),
        "shared_funder_ratio": D("0.60"),
        "volume_multiple": D("4"),
        "holder_growth_ratio": D("0.005"),
        "round_repeat_ratio": D("0.60"),
        "perp_listed": perp_listed,
        "observed_ms": now_ms,
    }


def _h2_obs(
    now_ms: int = T,
    *,
    total_supply=D("1000"),
    prev_cluster=D("250"),
    cur_cluster=D("250"),
    largest_wallet=D("80"),
    perp_listed: bool = False,
    short_open: bool = False,
) -> dict:
    return {
        "total_supply": total_supply,
        "prev_cluster_balance": prev_cluster,
        "cluster_balance": cur_cluster,
        "largest_wallet_balance": largest_wallet,
        "previous_ms": now_ms - HOUR,
        "observed_ms": now_ms,
        "perp_listed": perp_listed,
        "short_open": short_open,
    }


def _clean_m7(now_ms: int = T, **overrides) -> dict:
    base = {
        "now_ms": now_ms,
        "observed_ms": now_ms,
        "launch_ms": now_ms - 2_000,
        "launchpad": "pump.fun",
        "curve_progress_pct": D("45"),
        "curve_velocity_pct_per_min": D("8.5"),
        "real_non_bundled_buyers": 36,
        "total_buyers": 40,
        "liquidity_locked": True,
        "creator_reputation_score": D("85"),
        "expected_capture_bp": D("900"),
        "priority_tip_sol": D("0.015"),
        "sol_price_usd": D("200"),
        "snipe_notional_usd": D("500"),
    }
    base.update(overrides)
    return base


def _clean_m8(now_ms: int = T, **overrides) -> dict:
    base = {
        "now_ms": now_ms,
        "observed_ms": now_ms,
        "announced_at_ms": now_ms - 10_000,
        "trading_open_ms": now_ms + 2 * HOUR,
        "cex_venue": "upbit_krw",
        "execution_venue": "hyperliquid_perp",
        "venue_liquidity_depth_usd": D("400000"),
        "desired_notional_usd": D("10000"),
        "observed_spread_jump_bp": D("250"),
        "bid_ask_spread_bp": D("10"),
    }
    base.update(overrides)
    return base


def _clean_kol_history(now_ms: int = T, *, dumps: int = 0) -> list[dict]:
    trades = []
    for i in range(6):
        trades.append({
            "closed_ms": now_ms - (i + 1) * DAY,
            "gross_return_bp": D("650"),
            "copy_lag_slippage_bp": D("80"),
            "fee_bp": D("100"),
            "hold_seconds": D("240"),
            "dumped_on_followers": i < dumps,
        })
    return trades


def _clean_m9(now_ms: int = T, **overrides) -> dict:
    base = {
        "now_ms": now_ms,
        "observed_ms": now_ms,
        "wallet_id": "kol_alpha_01",
        "historical_trades": _clean_kol_history(now_ms),
        "pool_depth_usd": D("250000"),
        "desired_copy_notional_usd": D("4000"),
        "copy_lag_ms": 400,
        "shared_funder_with_creator": False,
    }
    base.update(overrides)
    return base


def _clean_m10(now_ms: int = T, **overrides) -> dict:
    base = {
        "now_ms": now_ms,
        "observed_ms": now_ms,
        "asset": "ALTCOIN",
        "unlock_announced_ms": now_ms - 7 * DAY,
        "unlock_timestamp_ms": now_ms + 36 * HOUR,
        "unlock_pct_circulating_float": D("0.045"),
        "unlock_notional_usd": D("8000000"),
        "adv_24h_usd": D("10000000"),
        "hl_perp_depth_usd": D("300000"),
        "desired_short_notional_usd": D("20000"),
        "hl_hourly_funding_rate": D("0.0001"),
        "borrow_apr_pct": D("0"),
        "g2_team_cex_inflow_usd": D("900000"),
        "g2_wallet_role": "TEAM",
        "g2_cex_destination": "binance",
        "g2_event_ts_ms": now_ms - 1_800_000,
    }
    base.update(overrides)
    return base


def _assert_no_floats(obj, path: str = "root") -> None:
    assert not isinstance(obj, float), f"float found on wire at {path}: {obj!r}"
    if isinstance(obj, dict):
        for k, v in obj.items():
            assert isinstance(k, str)
            _assert_no_floats(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, v in enumerate(obj):
            _assert_no_floats(v, f"{path}[{idx}]")


# ---------------------------------------------------------------------------
# 1. Constitutional, AST isolation, Drift block & Risk-Reduction invariants
# ---------------------------------------------------------------------------
def test_constitutional_flags_and_zero_live_imports():
    assert engine.PAPER_SHADOW_ONLY is True
    assert engine.LIVE_ORDER_CAPABLE is False
    assert engine.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert engine.MEME_DESK_LIVE_ARMED is False
    assert engine.SCHEMA == "apex.meme_m7_m10_expansion.v1"

    src_path = Path(engine.__file__).resolve()
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    forbidden_prefixes = ("apex.live", "ccxt", "web3", "eth_account", "solana", "solders", "hyperliquid")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(forbidden_prefixes)
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(forbidden_prefixes)


def test_drift_protocol_hard_blocked_and_risk_reductions_unblocked():
    with pytest.raises(engine.MemeExpansionError, match="DRIFT_PROTOCOL_HARD_BLOCKED"):
        engine.evaluate_m7_launchpad_sniper(**_clean_m7(venue_refs=("driftv2",)))
    with pytest.raises(engine.MemeExpansionError, match="DRIFT_PROTOCOL_HARD_BLOCKED"):
        engine.evaluate_m8_cex_listing_sniper(**_clean_m8(execution_venue="drift"))
    with pytest.raises(engine.MemeExpansionError, match="DRIFT_PROTOCOL_HARD_BLOCKED"):
        engine.evaluate_m9_kol_wallet_copy(**_clean_m9(wallet_id="dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"))

    for mod, fn, kwargs in (
        ("M7", engine.evaluate_m7_launchpad_sniper, _clean_m7(reduce_only=True)),
        ("M8", engine.evaluate_m8_cex_listing_sniper, _clean_m8(action="HALT")),
        ("M9", engine.evaluate_m9_kol_wallet_copy, _clean_m9(action="FLATTEN")),
        ("M10", engine.evaluate_m10_unlock_thermal_short, _clean_m10(reduce_only=True)),
    ):
        res = fn(**kwargs)
        assert res["module"] == mod
        assert res["risk_reduction_immune"] is True
        assert res["direction"] == 0


# ---------------------------------------------------------------------------
# 2. M7 Multi-Launchpad Block-0 Sniper + Live H1/H2 Shield (incl. >25% & cover)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("launchpad, canonical", [
    ("Pump.fun", "pump.fun"),
    ("Raydium LaunchLab", "raydium_launchlab"),
    ("Moonshot", "moonshot"),
    ("Believe/Meteora DBC", "believe_meteora_dbc"),
])
def test_m7_snipes_clean_launches_across_all_four_primary_launchpads(launchpad, canonical):
    res = engine.evaluate_m7_launchpad_sniper(
        **_clean_m7(launchpad=launchpad, h1_inputs=_clean_h1(), h2_inputs=_h2_obs(cur_cluster=D("120"), prev_cluster=D("120")))
    )
    assert res["launchpad"] == canonical
    assert res["action"] == "SNIPE_BLOCK0_LONG_SHADOW"
    assert res["direction"] == 1
    assert res["allow_long"] is True
    assert D(res["net_edge_bp"]) >= D("50")
    assert D(res["m7_composite_score_0_100"]) >= D("65")
    _assert_no_floats(res)


def test_m7_structural_rejections():
    unlocked = engine.evaluate_m7_launchpad_sniper(**_clean_m7(liquidity_locked=False))
    assert unlocked["action"] == "SKIP" and "LIQUIDITY_NOT_LOCKED" in unlocked["reject_reasons"]

    factory = engine.evaluate_m7_launchpad_sniper(**_clean_m7(creator_launches_30d=22))
    assert factory["action"] == "SKIP" and "FACTORY_DEPLOYER_30D_COUNT" in factory["reject_reasons"]

    high_tip = engine.evaluate_m7_launchpad_sniper(**_clean_m7(priority_tip_sol=D("0.5"), expected_capture_bp=D("600")))
    assert high_tip["action"] == "SKIP" and "PRIORITY_TIP_TOO_HIGH_VS_CAPTURE" in high_tip["reject_reasons"]

    low_buyers = engine.evaluate_m7_launchpad_sniper(**_clean_m7(real_non_bundled_buyers=4, total_buyers=40))
    assert low_buyers["action"] == "SKIP" and "INSUFFICIENT_REAL_NON_BUNDLED_BUYERS" in low_buyers["reject_reasons"]


def test_m7_h1_wash_veto_and_perp_short_flip():
    # Spot-only wash token -> veto long & blacklist
    spot_wash = engine.evaluate_m7_launchpad_sniper(**_clean_m7(perp_listed=False, h1_inputs=_wash_h1(perp_listed=False)))
    assert spot_wash["action"] == "VETO_LONG_BLACKLIST"
    assert spot_wash["allow_long"] is False
    assert spot_wash["direction"] == 0
    assert spot_wash["flip_to_short_candidate"] is False
    assert spot_wash["h1_h2_shield"]["h1_wash_veto"] is True

    # Perp-listed wash token -> refuse long & flip to M5/H1 short candidate
    perp_wash = engine.evaluate_m7_launchpad_sniper(**_clean_m7(perp_listed=True, h1_inputs=_wash_h1(perp_listed=True)))
    assert perp_wash["action"] == "FLIP_TO_SHORT_CANDIDATE"
    assert perp_wash["allow_long"] is False
    assert perp_wash["direction"] == -1
    assert perp_wash["flip_to_short_candidate"] is True
    assert "M5" in perp_wash["short_targets"] and "H1" in perp_wash["short_targets"]
    assert D(perp_wash["target_short_size_multiplier"]) > D("0")


def test_m7_h2_strictly_gt_25pct_boundary_and_short_cover():
    # Exact 25.00% bundled overhang with zero unload velocity -> NOT vetoed (strict > 25% rule)
    at_25 = engine.evaluate_m7_launchpad_sniper(
        **_clean_m7(
            perp_listed=True,
            short_open=False,
            h2_inputs=_h2_obs(prev_cluster=D("250"), cur_cluster=D("250"), perp_listed=True, short_open=False),
        )
    )
    assert at_25["h1_h2_shield"]["h2_bundler_overhang_pct"] == "25"
    assert at_25["h1_h2_shield"]["h2_bundler_veto"] is False
    assert at_25["allow_long"] is True
    assert at_25["action"] == "SNIPE_BLOCK0_LONG_SHADOW"
    assert at_25["direction"] == 1

    # Strictly above 25% (25.01%) with perp_listed=False -> veto long
    above_25_spot = engine.evaluate_m7_launchpad_sniper(
        **_clean_m7(
            perp_listed=False,
            short_open=False,
            h2_inputs=_h2_obs(prev_cluster=D("250.1"), cur_cluster=D("250.1"), perp_listed=False, short_open=False),
        )
    )
    assert D(above_25_spot["h1_h2_shield"]["h2_bundler_overhang_pct"]) > D("25")
    assert above_25_spot["h1_h2_shield"]["h2_bundler_veto"] is True
    assert above_25_spot["allow_long"] is False
    assert above_25_spot["action"] == "VETO_LONG_BLACKLIST"

    # Strictly above 25% (25.01%) with perp_listed=True -> flip to short candidate
    above_25_perp = engine.evaluate_m7_launchpad_sniper(
        **_clean_m7(
            perp_listed=True,
            short_open=False,
            h2_inputs=_h2_obs(prev_cluster=D("270"), cur_cluster=D("250.1"), perp_listed=True, short_open=False),
        )
    )
    assert above_25_perp["h1_h2_shield"]["h2_bundler_veto"] is True
    assert above_25_perp["action"] == "FLIP_TO_SHORT_CANDIDATE"
    assert above_25_perp["direction"] == -1
    assert "M5" in above_25_perp["short_targets"] and "H2" in above_25_perp["short_targets"]

    # H2 short-cover on depleted overhang (<= 5%), even if liquidity_locked=False (risk reduction immune!)
    cover_depleted = engine.evaluate_m7_launchpad_sniper(
        **_clean_m7(
            liquidity_locked=False,
            perp_listed=True,
            short_open=True,
            h2_inputs=_h2_obs(
                prev_cluster=D("120"),
                cur_cluster=D("40"),
                largest_wallet=D("20"),
                perp_listed=True,
                short_open=True,
            ),
        )
    )
    assert cover_depleted["action"] == "COVER_SHORT_INTO_DUMP"
    assert cover_depleted["short_cover_triggered"] is True
    assert cover_depleted["risk_reduction_immune"] is True
    assert cover_depleted["h1_h2_shield"]["h2_signal"] == "COVER_INTO_DUMP"

    # H2 short-cover on rapid unload velocity (>= 8%/hr) even while overhang > 25%
    cover_velocity = engine.evaluate_m7_launchpad_sniper(
        **_clean_m7(
            perp_listed=True,
            short_open=True,
            h2_inputs=_h2_obs(
                prev_cluster=D("360"),
                cur_cluster=D("270"),  # 9%/hr velocity >= 8%/hr AND 27% overhang > 25%
                largest_wallet=D("120"),
                perp_listed=True,
                short_open=True,
            ),
        )
    )
    assert cover_velocity["action"] == "COVER_SHORT_INTO_DUMP"
    assert cover_velocity["short_cover_triggered"] is True
    assert cover_velocity["risk_reduction_immune"] is True

    # Conflicting perp_listed between M7 and H1/H2 fails closed
    with pytest.raises(engine.MemeExpansionError):
        engine.evaluate_h1_h2_shield(now_ms=T, perp_listed=True, h1_inputs=_clean_h1(perp_listed=False))


# ---------------------------------------------------------------------------
# 3. M8 CEX-Listing Announcement Sniper + H13 Kimchi Multiplier + Slippage Cap
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("venue, expected_cex", [
    ("Upbit KRW", "upbit_krw"),
    ("Binance Spot", "binance_spot"),
    ("Binance Perp", "binance_perp"),
    ("Coinbase", "coinbase"),
    ("OKX", "okx"),
    ("Bybit", "bybit"),
])
def test_m8_snipes_within_chase_window_across_all_cex_venues(venue, expected_cex):
    res = engine.evaluate_m8_cex_listing_sniper(
        **_clean_m8(cex_venue=venue, observed_spread_jump_bp=D("80"))
    )
    assert res["cex_venue"] == expected_cex
    assert res["visible"] is True
    assert res["phase"] == "OPTIMAL_CHASE_WINDOW"
    assert res["action"] == "SNIPE_LISTING_LONG_SHADOW"
    assert res["direction"] == 1
    assert D(res["net_chase_edge_bp"]) >= D("50")
    assert D(res["approved_notional_usd"]) <= D("400000") * D("0.05")
    _assert_no_floats(res)


def test_m8_h13_kimchi_multiplier_slippage_cutoff_fade_and_causality():
    # Future announcement is strictly invisible
    future = engine.evaluate_m8_cex_listing_sniper(**_clean_m8(announced_at_ms=T + 1_000, trading_open_ms=T + HOUR))
    assert future["visible"] is False
    assert future["action"] == "INVISIBLE_FUTURE_ANNOUNCEMENT"
    assert future["direction"] == 0

    # H13 Upbit KRW Kimchi premium amplifies vs discount
    mania = engine.evaluate_m8_cex_listing_sniper(
        **_clean_m8(
            h13_inputs={
                "coin": "BTC",
                "telemetry_timestamp_ms": T,
                "upbit_price_krw": D("150000000"),  # ~+7.14% premium at 1400 FX & $100k global
                "fx_krw_per_usd": D("1400"),
                "global_price_usd": D("100000"),
                "max_age_ms": HOUR,
            }
        )
    )
    discount = engine.evaluate_m8_cex_listing_sniper(
        **_clean_m8(
            h13_inputs={
                "coin": "BTC",
                "telemetry_timestamp_ms": T,
                "upbit_price_krw": D("136000000"),  # ~-2.86% discount
                "fx_krw_per_usd": D("1400"),
                "global_price_usd": D("100000"),
                "max_age_ms": HOUR,
            }
        )
    )
    assert mania["h13_wired"] is True and mania["kimchi_regime"] == "MANIA_OVERHEATED"
    assert D(mania["kimchi_multiplier"]) > D("1") > D(discount["kimchi_multiplier"])
    assert D(mania["adjusted_pop_bp"]) > D(discount["adjusted_pop_bp"])

    # Refuses chase past peak slippage threshold (1200 bp for upbit_krw)
    too_slipped = engine.evaluate_m8_cex_listing_sniper(**_clean_m8(observed_spread_jump_bp=D("1250")))
    assert too_slipped["action"] == "REFUSE_CHASE_SLIPPAGE_EXCEEDED"
    assert too_slipped["direction"] == 0
    assert "CHASE_REFUSED_PAST_PEAK_SLIPPAGE_THRESHOLD" in too_slipped["reject_reasons"]

    # Past chase cutoff + extreme overextension -> post-spike fade short
    fade = engine.evaluate_m8_cex_listing_sniper(
        **_clean_m8(
            announced_at_ms=T - 90_000,  # 90s > 45s optimal cutoff
            observed_spread_jump_bp=D("1650"),  # > 1200 * 1.20 = 1440 bp
            allow_post_spike_fade=True,
            perp_listed=True,
        )
    )
    assert fade["phase"] == "FADE_WINDOW"
    assert fade["action"] == "FADE_POST_SPIKE_SHORT_SHADOW"
    assert fade["direction"] == -1
    assert D(fade["net_fade_edge_bp"]) >= D("50")

    # Unofficial rumor refused
    rumor = engine.evaluate_m8_cex_listing_sniper(**_clean_m8(official_announcement=False))
    assert rumor["action"] == "SKIP" and "UNOFFICIAL_ANNOUNCEMENT_REFUSED" in rumor["reject_reasons"]

    # H1 wash veto blocks M8 listing long chase
    wash_block = engine.evaluate_m8_cex_listing_sniper(**_clean_m8(h1_inputs=_wash_h1(perp_listed=True)))
    assert wash_block["action"] == "SKIP" and "H1_WASH_VOLUME_VETO" in wash_block["reject_reasons"]


# ---------------------------------------------------------------------------
# 4. M9 KOL / Smart-Wallet Copy + Anti-Exit-Liquidity + Automatic Front-Exit
# ---------------------------------------------------------------------------
def test_m9_clean_copy_vetoes_h1_shared_funder_and_front_exit_offload():
    # Clean copy sized safely relative to pool depth (<= 2% of $250k = $5,000)
    clean = engine.evaluate_m9_kol_wallet_copy(**_clean_m9(desired_copy_notional_usd=D("50000")))
    assert clean["action"] == "COPY_WALLET_LONG_SHADOW"
    assert clean["direction"] == 1
    assert D(clean["max_safe_copy_usd"]) <= D("5000")
    assert D(clean["max_safe_copy_usd"]) > D("0")
    _assert_no_floats(clean)

    # EVM 0x address gets masked on wire
    evm = engine.evaluate_m9_kol_wallet_copy(**_clean_m9(wallet_id="0x" + "ab" * 20))
    assert "0x" + "ab" * 20 not in json.dumps(evm)
    assert evm["wallet_masked"] == "0xabab...abab"

    # Creator-side funding link veto (direct or <= 3 hops)
    linked = engine.evaluate_m9_kol_wallet_copy(**_clean_m9(creator_funding_hops=2))
    assert linked["action"] == "VETO_EXIT_LIQUIDITY_TRAP"
    assert "CREATOR_FUNDING_LINK_VETO" in linked["reject_reasons"]

    # Targeted H1 shared-funder veto even when overall H1 wash score < 60
    h1_shared_only = _clean_h1()
    h1_shared_only["shared_funder_ratio"] = D("0.45")  # shared_funding component = 0.75 >= 0.50, total score < 60
    shared_veto = engine.evaluate_m9_kol_wallet_copy(**_clean_m9(h1_inputs=h1_shared_only))
    assert shared_veto["action"] == "VETO_EXIT_LIQUIDITY_TRAP"
    assert "H1_SHARED_FUNDER_VETO" in shared_veto["reject_reasons"]
    assert shared_veto["max_safe_copy_usd"] == "0"

    # H2 bundler overhang >25% also vetoes M9 copy
    bundler_veto = engine.evaluate_m9_kol_wallet_copy(
        **_clean_m9(h2_inputs=_h2_obs(prev_cluster=D("260"), cur_cluster=D("260")))
    )
    assert bundler_veto["action"] == "VETO_EXIT_LIQUIDITY_TRAP"
    assert "H2_BUNDLER_OVERHANG_GT_25PCT_VETO" in bundler_veto["reject_reasons"]

    # Prior dump-on-followers signature veto
    dumper = engine.evaluate_m9_kol_wallet_copy(**_clean_m9(historical_trades=_clean_kol_history(dumps=2)))
    assert dumper["action"] == "VETO_EXIT_LIQUIDITY_TRAP"
    assert "PRIOR_DUMP_ON_FOLLOWERS_VETO" in dumper["reject_reasons"]

    # Automatic front-exit offload trigger (risk reduction immune even if telemetry stale & creator-linked!)
    front_exit = engine.evaluate_m9_kol_wallet_copy(
        **_clean_m9(
            observed_ms=T - 5 * HOUR,  # stale entry telemetry does NOT block risk-reducing front-exit!
            shared_funder_with_creator=True,
            position_open=True,
            copied_wallet_initial_tokens=D("100000"),
            copied_wallet_current_tokens=D("85000"),  # 15% balance drop >= 10% threshold
        )
    )
    assert front_exit["action"] == "FRONT_EXIT_COPIED_WALLET_OFFLOAD"
    assert front_exit["front_exit_triggered"] is True
    assert front_exit["exit_fraction"] == "1"
    assert front_exit["risk_reduction_immune"] is True

    # Future historical trade rejected fail-closed
    bad_hist = _clean_kol_history()
    bad_hist[0]["closed_ms"] = T + 1
    with pytest.raises(engine.MemeExpansionError, match="future historical trade"):
        engine.evaluate_m9_kol_wallet_copy(**_clean_m9(historical_trades=bad_hist))


# ---------------------------------------------------------------------------
# 5. M10 Team / Investor Unlock & G2 On-Chain Thermal Short + Local Parquet
# ---------------------------------------------------------------------------
def test_m10_g2_thermal_short_sizing_carry_and_placebo_window():
    # Clean G2-confirmed pre-unlock short sized to <= 8% of HL depth ($300k * 0.08 = $24k; desired $20k)
    res = engine.evaluate_m10_unlock_thermal_short(**_clean_m10())
    assert res["action"] == "ENTER_M10_UNLOCK_SHORT_SHADOW"
    assert res["direction"] == -1
    assert res["window_role"] == "PRE_UNLOCK_LEAD"
    assert res["g2_thermal_confirmed"] is True
    assert D(res["approved_short_notional_usd"]) == D("20000")
    assert D(res["net_expected_edge_bp"]) >= D("40")
    _assert_no_floats(res)

    # Explicit UnlockCexInflowEvent sequence passed straight into G2
    ev = UnlockCexInflowEvent(
        event_id="g2-ev-1",
        token="ALTCOIN",
        wallet_label="vc_vesting_wallet",
        wallet_role="VC",
        cex_destination="okx",
        inflow_usd=D("1200000"),
        circulating_mcap_usd=D("200000000"),
        daily_volume_usd=D("10000000"),
        upcoming_unlock_pct_supply=D("0.045"),
        hours_to_unlock=D("36"),
        event_ts_ms=T - 600_000,
    )
    res_ev = engine.evaluate_m10_unlock_thermal_short(
        **_clean_m10(g2_team_cex_inflow_usd=None, g2_inflow_events=(ev,), desired_short_notional_usd=D("100000"))
    )
    assert res_ev["action"] == "ENTER_M10_UNLOCK_SHORT_SHADOW"
    assert D(res_ev["approved_short_notional_usd"]) == D("24000")  # strictly capped at 8% of $300k HL depth

    # Missing G2 thermal confirmation -> skip
    no_g2 = engine.evaluate_m10_unlock_thermal_short(**_clean_m10(g2_team_cex_inflow_usd=None))
    assert no_g2["action"] == "SKIP" and "G2_TEAM_CEX_THERMAL_INFLOW_UNCONFIRMED" in no_g2["reject_reasons"]

    # Extreme negative HL funding (shorts pay > 150 bp carry) -> skip
    expensive_carry = engine.evaluate_m10_unlock_thermal_short(**_clean_m10(hl_hourly_funding_rate=D("-0.001")))
    assert expensive_carry["action"] == "SKIP" and "FUNDING_AND_BORROW_COST_TOO_HIGH" in expensive_carry["reject_reasons"]

    # Explicit placebo window evaluation (+37 days shifted control for the unlock at T + 36h)
    placebo_t = T + 36 * HOUR + 37 * DAY - 12 * HOUR
    placebo = engine.evaluate_m10_unlock_thermal_short(
        **_clean_m10(
            now_ms=placebo_t,
            observed_ms=placebo_t,
            unlock_announced_ms=T - 7 * DAY,
            unlock_timestamp_ms=T + 36 * HOUR,
            is_placebo_window=True,
            g2_team_cex_inflow_usd=None,
        )
    )
    assert placebo["window_role"] == "PLACEBO_CONTROL"
    assert placebo["in_placebo_window"] is True
    assert placebo["action"] == "PLACEBO_CONTROL_SHORT_SHADOW"

    # High borrow APR exceeding carry cost ceiling -> skip
    expensive_borrow = engine.evaluate_m10_unlock_thermal_short(**_clean_m10(borrow_apr_pct=D("500")))
    assert expensive_borrow["action"] == "SKIP" and "FUNDING_AND_BORROW_COST_TOO_HIGH" in expensive_borrow["reject_reasons"]

    # Unannounced unlock is strictly invisible
    unannounced = engine.evaluate_m10_unlock_thermal_short(**_clean_m10(unlock_announced_ms=T + 1_000))
    assert unannounced["visible"] is False and unannounced["action"] == "INVISIBLE_FUTURE_UNLOCK"


def test_m10_local_unlock_parquet_loader_respects_env_and_sealed_holdout(tmp_path, monkeypatch):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")

    unlocks_dir = tmp_path / "unlocks"
    unlocks_dir.mkdir()
    # 1 dev-window event (2024-06-02: +5% unlock) + 1 sealed-holdout event (2025-06-02: +20% MUST BE IGNORED)
    table = pa.table({
        "unlocked": [1_000_000.0, 1_050_000.0, 1_050_000.0, 1_260_000.0],
        "__index_level_0__": [
            datetime(2024, 6, 1, tzinfo=timezone.utc),
            datetime(2024, 6, 2, tzinfo=timezone.utc),
            datetime(2025, 6, 1, tzinfo=timezone.utc),
            datetime(2025, 6, 2, tzinfo=timezone.utc),
        ],
    })
    pq.write_table(table, unlocks_dir / "DEMO.parquet")

    monkeypatch.setenv("APEX_DATA_DIR", str(tmp_path))
    found_dir = engine.discover_data_dir()
    assert found_dir == tmp_path

    inv = engine.scan_local_unlock_schedules(found_dir)
    assert inv["available"] is True
    assert inv["parquet_files_found"] == 1
    assert inv["dev_window_events_ge_1pct"] == 1  # 2025 holdout event strictly excluded!
    assert inv["sample_events"][0]["asset"] == "DEMO"
    assert str(tmp_path) not in json.dumps(inv)


# ---------------------------------------------------------------------------
# 6. Causal prefix_sha256 Proofs + Negative Leaky Controls (ALL 4 Modules)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("module", ("M7", "M8", "M9", "M10"))
def test_causal_prefix_sha256_proof_and_negative_leaky_control(module):
    tapes = engine._build_verification_tapes(T)
    frames, cutoff = tapes[module]

    proof = engine.prove_module_causality(module, frames, cutoff_ms=cutoff)
    assert proof["proof_passed"] is True
    assert proof["prefix_invariant"] is True
    assert proof["prefix_sha256"] == proof["truncated_prefix_sha256"] == proof["shuffled_prefix_sha256"]
    assert proof["non_vacuous"] is True
    assert proof["active_prefix_signals"] >= 1
    assert proof["leaky_control_caught"] is True
    assert proof["leaky_clean_sha256"] != proof["leaky_perturbed_sha256"]
    assert proof["leaky_clean_sha256"] != proof["leaky_truncated_sha256"]

    # Negative control: running a genuinely leaky evaluator through the harness MUST fail proof_passed
    leaky_proof = engine.prove_module_causality(
        module, frames, cutoff_ms=cutoff, tape_evaluator=engine._leaky_evaluate_prefix
    )
    assert leaky_proof["prefix_invariant"] is False
    assert leaky_proof["proof_passed"] is False

    # Context precision isolation: mutating outer Decimal context must not alter output
    first = frames[0]
    baseline = engine.evaluate_module_signal(module, first.payload, now_ms=first.available_ms)
    with localcontext() as ctx:
        ctx.prec = 6
        isolated = engine.evaluate_module_signal(module, first.payload, now_ms=first.available_ms)
    assert baseline == isolated


# ---------------------------------------------------------------------------
# 7. Fail-Closed Validation (NaN / Inf / Float / Bool / Stale / Future)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), "NaN", "Infinity", "-Infinity", D("NaN"), D("Infinity"), 1.25, True, None])
def test_fail_closed_on_bad_numeric_inputs(bad):
    with pytest.raises(engine.MemeExpansionError):
        engine.evaluate_m7_launchpad_sniper(**_clean_m7(expected_capture_bp=bad))
    with pytest.raises(engine.MemeExpansionError):
        engine.evaluate_m8_cex_listing_sniper(**_clean_m8(venue_liquidity_depth_usd=bad))
    with pytest.raises(engine.MemeExpansionError):
        engine.evaluate_m9_kol_wallet_copy(**_clean_m9(pool_depth_usd=bad))
    with pytest.raises(engine.MemeExpansionError):
        engine.evaluate_m10_unlock_thermal_short(**_clean_m10(hl_perp_depth_usd=bad))


def test_fail_closed_on_stale_and_future_observations():
    with pytest.raises(engine.MemeExpansionError, match="stale"):
        engine.evaluate_m7_launchpad_sniper(**_clean_m7(observed_ms=T - 120_000, launch_ms=T - 130_000))
    with pytest.raises(engine.MemeExpansionError, match="future"):
        engine.evaluate_m7_launchpad_sniper(**_clean_m7(observed_ms=T + 1))
    with pytest.raises(engine.MemeExpansionError, match="stale"):
        engine.evaluate_m8_cex_listing_sniper(**_clean_m8(observed_ms=T - 500_000, announced_at_ms=T - 510_000))
    with pytest.raises(engine.MemeExpansionError, match="future"):
        engine.evaluate_m9_kol_wallet_copy(**_clean_m9(observed_ms=T + 1))
    with pytest.raises(engine.MemeExpansionError, match="stale"):
        engine.evaluate_m10_unlock_thermal_short(**_clean_m10(observed_ms=T - 2 * DAY))


# ---------------------------------------------------------------------------
# 8. Unified Snapshot Builder, Zero-Float Wire, Viewer Safety & Tamper Rejection
# ---------------------------------------------------------------------------
def test_unified_snapshot_viewer_safety_zero_float_and_tamper_rejection(tmp_path):
    secret_addr = "0x" + "f" * 40
    (tmp_path / "venue_measurements.json").write_text(
        json.dumps({
            "schema": "apex.venue_measurements_live.v1",
            "now_ms": T - 60_000,
            "read_only_public_data": True,
            "live_order_capable": False,
            "paper_shadow_only": True,
            "upbit_kimchi": {
                "available": True,
                "data_origin": "live_public",
                "btc_krw": "148000000",
                "btc_usdt": "100000",
                "usdkrw_daily_reference": "1400",
                "usdt_usd": "1",
                "secret_wallet": secret_addr,
            },
        }),
        encoding="utf-8",
    )

    snap = engine.build_meme_m7_m10_snapshot(data_dir=tmp_path, state_dir=tmp_path, now_ms=T)
    assert snap["schema"] == "apex.meme_m7_m10_expansion.v1"
    assert snap["paper_shadow_only"] is True
    assert snap["live_order_capable"] is False
    assert snap["viewer_safe"] is True
    assert snap["hard_lines_1_5_clean"] is True
    assert snap["summary"]["modules_built"] == 4
    assert snap["summary"]["causal_proofs_passed"] == 4
    assert snap["summary"]["negative_leaky_controls_caught"] == 4
    assert snap["summary"]["h1_h2_shield_wired"] is True
    assert snap["summary"]["h13_live_measurement_fresh"] is True
    assert snap["summary"]["real_data_backtested_count"] == 0

    # Zero floats anywhere in serialized/parsed JSON, zero host paths, zero secret addresses
    wire_str = json.dumps(snap, allow_nan=False)
    assert secret_addr not in wire_str
    assert str(tmp_path) not in wire_str
    parsed = json.loads(wire_str)
    _assert_no_floats(parsed)

    assert engine.verify_meme_m7_m10_snapshot(snap) is True

    # Tampering with summary, timestamp, nested proof, safety flags, or injecting a float/URL fails verification
    for mutator in (
        lambda d: d["summary"].__setitem__("modules_built", 3),
        lambda d: d.__setitem__("now_ms", T + 1),
        lambda d: d["modules"]["M7"]["causal_proof"].__setitem__("proof_passed", False),
        lambda d: d.__setitem__("paper_shadow_only", False),
        lambda d: d.__setitem__("live_order_capable", True),
        lambda d: d["summary"].__setitem__("injected_float", 1.23),
        lambda d: d["modules"]["M7"].__setitem__("leaked_url", "https://evil.example/payload"),
        lambda d: d.__setitem__("snapshot_sha256", "0" * 64),
    ):
        tampered = deepcopy(snap)
        mutator(tampered)
        assert engine.verify_meme_m7_m10_snapshot(tampered) is False

    # Stale state degrades cleanly without crashing
    stale_snap = engine.build_meme_m7_m10_snapshot(data_dir=tmp_path, state_dir=tmp_path, now_ms=T + 5 * HOUR)
    assert stale_snap["summary"]["h13_live_measurement_fresh"] is False
    assert engine.verify_meme_m7_m10_snapshot(stale_snap) is True

    # CLI entrypoint returns 0 and emits valid zero-float JSON
    assert engine.main(["--data-dir", str(tmp_path), "--state-dir", str(tmp_path), "--now-ms", str(T)]) == 0
