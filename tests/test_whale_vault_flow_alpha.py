"""Offline deterministic unit & adversarial tests for Frontier Edge #7:
Strictly Causal Whale / Smart-Money Hyperliquid Vault Flow Alpha
& Leveraged Liquidation-Cluster Magnet Engine.

Verifies:
  1. `score_wallets_causal`: HFT/MM high-churn and short-hold wallets strictly excluded;
     future closed trades (`exit_ts > as_of_ts` and `avail_ts > as_of_ts`) strictly invisible;
     top-decile mask selects skilled swing whales cleanly.
  2. `compute_liquidation_clusters`: long liquidations strictly below mark, short liquidations
     strictly above mark, exact imbalance ratio, gravity-weighted magnet pull, nearest cluster
     distances, stop-hunt exhaustion bands, and strict JSON-safety.
  3. Smart-Money vs. crowded retail funding divergence boosts conviction cleanly (and dampens
     crowded same-side chasing).
  4. Causal fill ingestion latency (`avail_ts <= t`) and reconnect replay (`tid`) deduplication.
  5. MANDATORY `GROUND_TRUTH.md §0.6 / §6.5` bit-for-bit lookahead shuffling test proving weights,
     wallet scores, and backtest ledgers `<= t0` are bit-for-bit invariant when future bars AND
     future wallet fills `> t0` are violently scrambled/injected.
  6. Strict cap enforcement (`max_coin=0.05`, `max_gross=2.0`) and exact dollar neutrality (`sum == 0`).
  7. Deterministic lagged backtester (`weights(t)` on bar `t+1`), Hyperliquid fees/slippage/funding/
     2x-cost monotonicity, delisting exit penalty, shuffled-label null control, and strict JSON-safe summary.
  8. Static AST zero-I/O, zero-network, zero-signing, and zero-`bfill` safety audit.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import List, Tuple

import numpy as np
import pandas as pd
import pytest

from apex.strategies import whale_vault_flow_alpha as WF


def _make_price_panel(
    n_bars: int = 240,
    coins: Tuple[str, ...] = ("BTC", "ETH", "SOL", "AVAX", "ARB"),
    seed: int = 202611,
    hourly_vol: float = 0.006,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2026-01-01 00:00:00", periods=n_bars, freq="1h")
    rets = rng.normal(0.0, hourly_vol, size=(n_bars, len(coins)))
    prices = pd.DataFrame(100.0 * np.exp(np.cumsum(rets, axis=0)), index=idx, columns=coins)
    funding = pd.DataFrame(
        WF.HL_FUNDING_FLOOR_1H + rng.normal(0.0, 2.0e-6, size=(n_bars, len(coins))),
        index=idx,
        columns=coins,
    )
    return prices, funding


def _build_training_fills_for_wallet(
    wallet: str,
    coin: str,
    start_ts: pd.Timestamp,
    n_trades: int,
    *,
    hold_h: float,
    step_h: float,
    ret_per_trade: float,
    notional_usd: float = 100_000.0,
    entry_px: float = 100.0,
    avail_lag_h: float = 0.0,
    is_mm_or_hlp: bool = False,
) -> List[dict]:
    """Generate clean alternating open/close fill pairs with deterministic return & holding period."""
    rows: List[dict] = []
    sz = notional_usd / entry_px
    for k in range(n_trades):
        t_open = start_ts + pd.Timedelta(hours=k * step_h)
        t_close = t_open + pd.Timedelta(hours=hold_h)
        exit_px = entry_px * (1.0 + ret_per_trade)
        rows.append(
            {
                "wallet": wallet,
                "coin": coin,
                "ts": t_open,
                "avail_ts": t_open + pd.Timedelta(hours=avail_lag_h),
                "side": "B",
                "sz": sz,
                "px": entry_px,
                "fee_usd": 0.0,
                "is_mm_or_hlp": is_mm_or_hlp,
            }
        )
        rows.append(
            {
                "wallet": wallet,
                "coin": coin,
                "ts": t_close,
                "avail_ts": t_close + pd.Timedelta(hours=avail_lag_h),
                "side": "A",
                "sz": sz,
                "px": exit_px,
                "fee_usd": 0.0,
                "is_mm_or_hlp": is_mm_or_hlp,
            }
        )
    return rows


# -------------------------------------------------------------------------------------- 1. Causal Wallet Skill Scoring
def test_score_wallets_causal_excludes_hft_mm_and_future_trades():
    base_ts = pd.Timestamp("2026-01-01 00:00:00")
    as_of = pd.Timestamp("2026-01-20 00:00:00")
    rows: List[dict] = []

    # 1. Elite swing whale: 15 trades, 12h hold, ~1 trade/day, consistently profitable
    for k in range(15):
        t_en = base_ts + pd.Timedelta(days=k)
        t_ex = t_en + pd.Timedelta(hours=12)
        rows.append(
            {
                "wallet": "whale_elite",
                "entry_ts": t_en,
                "exit_ts": t_ex,
                "notional_usd": 250_000.0,
                "pnl_usd": 8_000.0 if k % 5 != 0 else -1_500.0,
            }
        )

    # 2. Mediocre / losing swing wallets (10 wallets so top-decile = top 1..2 of 11 eligible)
    for w_i in range(10):
        for k in range(12):
            t_en = base_ts + pd.Timedelta(days=k)
            t_ex = t_en + pd.Timedelta(hours=8)
            pnl = (500.0 if k % 2 == 0 else -700.0) + w_i * 40.0
            rows.append(
                {
                    "wallet": f"swing_{w_i:02d}",
                    "entry_ts": t_en,
                    "exit_ts": t_ex,
                    "notional_usd": 100_000.0,
                    "pnl_usd": pnl,
                }
            )

    # 3. HFT short-hold bot: massive Sharpe & profit, 30 trades, 5-minute holding period (< 2h!)
    for k in range(30):
        t_en = base_ts + pd.Timedelta(hours=k * 6)
        t_ex = t_en + pd.Timedelta(minutes=5)
        rows.append(
            {
                "wallet": "hft_short_hold",
                "entry_ts": t_en,
                "exit_ts": t_ex,
                "notional_usd": 50_000.0,
                "pnl_usd": 1_200.0,
            }
        )

    # 4. High-churn MM bot: 60 trades in 1 day (60 trades/day > 40!), even with 3h overlapping holds
    for k in range(60):
        t_en = base_ts + pd.Timedelta(days=5, minutes=k * 20)
        t_ex = t_en + pd.Timedelta(hours=3)
        rows.append(
            {
                "wallet": "mm_high_churn",
                "entry_ts": t_en,
                "exit_ts": t_ex,
                "notional_usd": 80_000.0,
                "pnl_usd": 2_000.0,
            }
        )

    # 5. Explicitly tagged HLP vault with long hold & low churn -> still excluded!
    for k in range(12):
        t_en = base_ts + pd.Timedelta(days=k)
        t_ex = t_en + pd.Timedelta(hours=10)
        rows.append(
            {
                "wallet": "hlp_vault_tagged",
                "entry_ts": t_en,
                "exit_ts": t_ex,
                "notional_usd": 500_000.0,
                "pnl_usd": 15_000.0,
                "is_mm_or_hlp": True,
            }
        )

    # 6. Insufficient trade count wallet (only 6 trades < 10)
    for k in range(6):
        t_en = base_ts + pd.Timedelta(days=k * 2)
        t_ex = t_en + pd.Timedelta(hours=12)
        rows.append(
            {
                "wallet": "too_few_trades",
                "entry_ts": t_en,
                "exit_ts": t_ex,
                "notional_usd": 100_000.0,
                "pnl_usd": 9_000.0,
            }
        )

    # 7. FUTURE-ONLY mega-whale whose trades all close strictly AFTER as_of_ts
    for k in range(20):
        t_en = as_of + pd.Timedelta(hours=1 + k * 6)
        t_ex = t_en + pd.Timedelta(hours=6)
        rows.append(
            {
                "wallet": "future_god_whale",
                "entry_ts": t_en,
                "exit_ts": t_ex,
                "notional_usd": 1_000_000.0,
                "pnl_usd": 100_000.0,
            }
        )

    # 8. Also append catastrophic FUTURE losses to whale_elite strictly AFTER as_of_ts
    future_loss_rows = []
    for k in range(25):
        t_en = as_of + pd.Timedelta(hours=2 + k * 4)
        t_ex = t_en + pd.Timedelta(hours=5)
        future_loss_rows.append(
            {
                "wallet": "whale_elite",
                "entry_ts": t_en,
                "exit_ts": t_ex,
                "notional_usd": 250_000.0,
                "pnl_usd": -150_000.0,
            }
        )

    df_past_only = pd.DataFrame(rows)
    df_with_future = pd.DataFrame(rows + future_loss_rows)

    scores_a = WF.score_wallets_causal(
        df_past_only, as_of, min_closed_trades=10, min_median_hold_h=2.0, max_churn_trades_per_day=40.0
    )
    scores_b = WF.score_wallets_causal(
        df_with_future, as_of, min_closed_trades=10, min_median_hold_h=2.0, max_churn_trades_per_day=40.0
    )

    # Future trades strictly invisible -> bit-for-bit identical output!
    pd.testing.assert_frame_equal(scores_a, scores_b, check_exact=True)
    assert "future_god_whale" not in scores_a.index

    # HFT short-hold, MM high-churn, tagged HLP, and insufficient-trades wallets are ALL excluded
    for bad_w in ("hft_short_hold", "mm_high_churn", "hlp_vault_tagged", "too_few_trades"):
        assert bool(scores_a.at[bad_w, "eligible"]) is False
        assert bool(scores_a.at[bad_w, "top_decile"]) is False
        assert float(scores_a.at[bad_w, "skill_score"]) == 0.0

    assert bool(scores_a.at["hft_short_hold", "is_hft_or_mm"]) is True
    assert "low_hold_time" in str(scores_a.at["hft_short_hold", "reject_reason"])
    assert bool(scores_a.at["mm_high_churn", "is_hft_or_mm"]) is True
    assert "high_churn" in str(scores_a.at["mm_high_churn", "reject_reason"])
    assert bool(scores_a.at["hlp_vault_tagged", "is_hft_or_mm"]) is True
    assert "mm_hlp_tag" in str(scores_a.at["hlp_vault_tagged", "reject_reason"])
    assert "insufficient_trades" in str(scores_a.at["too_few_trades", "reject_reason"])

    # Elite swing whale is eligible, positive skill, and crowned Top-Decile Smart-Money
    assert bool(scores_a.at["whale_elite", "eligible"]) is True
    assert bool(scores_a.at["whale_elite", "top_decile"]) is True
    assert float(scores_a.at["whale_elite", "skill_score"]) > 0.5
    assert int(scores_a.at["whale_elite", "n_closed_trades"]) == 15

    # Verify avail_ts causality inside score_wallets_causal too
    df_lag = df_past_only.copy()
    df_lag["avail_ts"] = pd.to_datetime(df_lag["exit_ts"])
    # Delay all whale_elite trades until AFTER as_of
    df_lag.loc[df_lag["wallet"] == "whale_elite", "avail_ts"] = as_of + pd.Timedelta(hours=1)
    scores_lag = WF.score_wallets_causal(df_lag, as_of)
    assert "whale_elite" not in scores_lag.index


# -------------------------------------------------------------------------------------- 2. Liquidation-Cluster Magnet Map
def test_compute_liquidation_clusters_geometry_imbalance_and_json_safety():
    mark_prices = {"BTC": 100_000.0, "ETH": 3_000.0}
    open_positions = [
        # Heavy BTC shorts ($12M) vs smaller BTC longs ($4M) -> positive short-squeeze magnet pull
        {"coin": "BTC", "side": "short", "entry_price": 100_000.0, "notional_usd": 12_000_000.0},
        {"coin": "BTC", "side": "long", "entry_price": 100_000.0, "notional_usd": 4_000_000.0},
        # Underwater BTC long entered at 105,000 (mark 100,000 is already -4.76%): 50x & 20x breached,
        # surviving 10x & 5x liquidations MUST still sit strictly below 100,000!
        {"coin": "BTC", "side": "long", "entry_price": 105_000.0, "notional_usd": 2_000_000.0},
        # ETH heavy longs only (using signed base size)
        {"coin": "ETH", "size": 500.0, "entry_price": 3_000.0},
    ]

    res = WF.compute_liquidation_clusters(
        open_positions,
        mark_prices,
        leverage_tiers=(5.0, 10.0, 20.0, 50.0),
        bin_pct=0.01,
    )

    # Strictly JSON-safe (no NaN / Inf)
    encoded = json.dumps(res, allow_nan=False)
    assert isinstance(encoded, str) and len(encoded) > 100

    btc = res["coins"]["BTC"]
    eth = res["coins"]["ETH"]

    # Hard geometric invariant: ALL long clusters strictly BELOW mark; ALL short clusters strictly ABOVE mark!
    assert len(btc["long_clusters"]) > 0
    assert len(btc["short_clusters"]) > 0
    for c in btc["long_clusters"]:
        assert c["side"] == "long"
        assert c["price_mid"] < mark_prices["BTC"]
        assert c["price_high"] <= mark_prices["BTC"]
        assert c["price_low"] < c["price_mid"]
        assert c["distance_bp"] > 0.0
        assert c["signed_distance_bp"] < 0.0
        assert c["liq_usd"] > 0.0

    for c in btc["short_clusters"]:
        assert c["side"] == "short"
        assert c["price_mid"] > mark_prices["BTC"]
        assert c["price_low"] >= mark_prices["BTC"]
        assert c["price_high"] > c["price_mid"]
        assert c["distance_bp"] > 0.0
        assert c["signed_distance_bp"] > 0.0
        assert c["liq_usd"] > 0.0

    # Total USD conservation for isolated surviving tiers: shorts = $12M, longs = $4M + $2M = $6M
    assert btc["total_short_liq_usd"] == pytest.approx(12_000_000.0, rel=1e-6)
    assert btc["total_long_liq_usd"] == pytest.approx(6_000_000.0, rel=1e-6)
    # Imbalance ratio = (12M - 6M) / (12M + 6M) = +1/3
    assert btc["liq_imbalance_ratio"] == pytest.approx(1.0 / 3.0, abs=1e-5)
    assert btc["net_magnet_pull"] > 0.0

    # Nearest cluster distance at 50x (1% offset = bin 0 -> midpoint 50 bp from mark)
    assert btc["nearest_short_cluster_bp"] == pytest.approx(50.0, abs=1e-2)
    assert btc["nearest_long_cluster_bp"] == pytest.approx(50.0, abs=1e-2)
    assert btc["nearest_cluster_distance_bp"] == pytest.approx(50.0, abs=1e-2)
    assert len(btc["top_magnets"]) >= 2

    # Stop-hunt exhaustion bands bracket current mark cleanly
    bands = btc["stop_hunt_exhaustion_bands"]
    assert bands["lower_exhaustion_px"] < mark_prices["BTC"]
    assert bands["upper_exhaustion_px"] > mark_prices["BTC"]

    # ETH has only longs (500 * 3000 = $1.5M) -> imbalance = -1.0, short clusters empty
    assert eth["total_long_liq_usd"] == pytest.approx(1_500_000.0, rel=1e-6)
    assert eth["total_short_liq_usd"] == 0.0
    assert eth["liq_imbalance_ratio"] == pytest.approx(-1.0, abs=1e-6)
    assert eth["net_magnet_pull"] == pytest.approx(-1.0, abs=1e-6)
    assert eth["nearest_short_cluster_bp"] is None
    assert eth["nearest_long_cluster_bp"] == pytest.approx(50.0, abs=1e-2)

    # Cross-margin mode pushes liquidation bands strictly farther from mark than isolated mode
    res_cross = WF.compute_liquidation_clusters(
        [{"coin": "ETH", "side": "long", "entry_price": 3_000.0, "notional_usd": 1_000_000.0}],
        {"ETH": 3_000.0},
        leverage_tiers=(10.0,),
        bin_pct=0.01,
        margin_mode="cross",
        cross_margin_buffer=0.50,
    )
    res_iso = WF.compute_liquidation_clusters(
        [{"coin": "ETH", "side": "long", "entry_price": 3_000.0, "notional_usd": 1_000_000.0}],
        {"ETH": 3_000.0},
        leverage_tiers=(10.0,),
        bin_pct=0.01,
        margin_mode="isolated",
    )
    assert res_cross["coins"]["ETH"]["nearest_long_cluster_bp"] > res_iso["coins"]["ETH"]["nearest_long_cluster_bp"]


# -------------------------------------------------------------------------------------- 3. Smart-Money vs Funding Divergence
def test_smart_money_vs_crowded_funding_divergence_boosts_conviction():
    prices, funding_neutral = _make_price_panel(n_bars=180, coins=("BTC", "ETH", "SOL"), seed=303)
    start = prices.index[0]

    # Establish 1 elite Top-Decile Smart-Money wallet and 4 mediocre wallets strictly before bar 120
    fills: List[dict] = []
    fills += _build_training_fills_for_wallet(
        "smart_alpha", "BTC", start + pd.Timedelta(hours=1), 12, hold_h=3.0, step_h=6.0, ret_per_trade=0.04
    )
    for idx_m in range(4):
        fills += _build_training_fills_for_wallet(
            f"crowd_{idx_m}", "ETH", start + pd.Timedelta(hours=1), 12, hold_h=3.0, step_h=6.0, ret_per_trade=-0.01
        )

    # At bar 140, smart_alpha buys BTC ($100k, avail immediately at bar 140)
    t_sig = prices.index[140]
    fills.append(
        {
            "wallet": "smart_alpha",
            "coin": "BTC",
            "ts": t_sig,
            "avail_ts": t_sig,
            "side": "B",
            "sz": 100_000.0 / float(prices.at[t_sig, "BTC"]),
            "px": float(prices.at[t_sig, "BTC"]),
            "fee_usd": 0.0,
        }
    )
    fills_df = pd.DataFrame(fills)

    # Scenario A: neutral funding (~0)
    f_neutral = pd.DataFrame(0.0, index=prices.index, columns=prices.columns)
    # Scenario B: deeply NEGATIVE funding on BTC (-0.0008 / h = retail crowded short while smart money BUYS!)
    f_div = f_neutral.copy()
    f_div.loc[t_sig, "BTC"] = -0.0008
    # Scenario C: euphorically POSITIVE funding on BTC (+0.0008 / h = crowded long chase!)
    f_chase = f_neutral.copy()
    f_chase.loc[t_sig, "BTC"] = +0.0008

    cfg = WF.WhaleFlowConfig(magnet_overlay_weight=0.0, funding_min_periods=12)
    sig_neutral = WF.generate_whale_flow_signals_causal(prices, fills_df, funding_df=f_neutral, config=cfg)
    sig_div = WF.generate_whale_flow_signals_causal(prices, fills_df, funding_df=f_div, config=cfg)
    sig_chase = WF.generate_whale_flow_signals_causal(prices, fills_df, funding_df=f_chase, config=cfg)

    # Divergence multiplier ordering: crowded chase < neutral (1.0) < contrarian divergence (> 1.5)
    assert sig_neutral.divergence_mult.at[t_sig, "BTC"] == pytest.approx(1.0, abs=1e-9)
    assert sig_div.divergence_mult.at[t_sig, "BTC"] > 1.5
    assert sig_chase.divergence_mult.at[t_sig, "BTC"] < 0.75

    # Conviction and final dollar-neutral portfolio weight strictly increase under funding divergence
    assert sig_chase.conviction.at[t_sig, "BTC"] < sig_neutral.conviction.at[t_sig, "BTC"] < sig_div.conviction.at[t_sig, "BTC"]
    assert 0.0 < sig_chase.weights.at[t_sig, "BTC"] < sig_neutral.weights.at[t_sig, "BTC"] < sig_div.weights.at[t_sig, "BTC"]

    # Mirror check: smart_alpha SHORTS SOL while retail funding on SOL is euphorically POSITIVE (+0.0008/h)
    fills_short = list(fills)
    fills_short.append(
        {
            "wallet": "smart_alpha",
            "coin": "SOL",
            "ts": t_sig,
            "avail_ts": t_sig,
            "side": "A",
            "sz": 100_000.0 / float(prices.at[t_sig, "SOL"]),
            "px": float(prices.at[t_sig, "SOL"]),
            "fee_usd": 0.0,
        }
    )
    f_sol_euphoric = f_neutral.copy()
    f_sol_euphoric.loc[t_sig, "SOL"] = +0.0008
    sig_sol_neut = WF.generate_whale_flow_signals_causal(prices, pd.DataFrame(fills_short), funding_df=f_neutral, config=cfg)
    sig_sol_div = WF.generate_whale_flow_signals_causal(prices, pd.DataFrame(fills_short), funding_df=f_sol_euphoric, config=cfg)
    assert sig_sol_div.divergence_mult.at[t_sig, "SOL"] > 1.5
    assert sig_sol_div.weights.at[t_sig, "SOL"] < sig_sol_neut.weights.at[t_sig, "SOL"] < 0.0


# -------------------------------------------------------------------------------------- 4. Ingestion Latency & Replay Dedup
def test_ingestion_latency_and_tid_replay_deduplication():
    prices, funding = _make_price_panel(n_bars=150, coins=("BTC", "ETH"), seed=404)
    start = prices.index[0]

    base_fills = _build_training_fills_for_wallet(
        "smart_w", "BTC", start + pd.Timedelta(hours=1), 12, hold_h=3.0, step_h=6.0, ret_per_trade=0.05
    )
    t_fill = prices.index[110]
    t_avail = prices.index[113]  # 3-hour ingestion delay!

    # Delayed fill occurs at bar 110 but arrives at bar 113
    delayed_fill = {
        "wallet": "smart_w",
        "coin": "BTC",
        "ts": t_fill,
        "avail_ts": t_avail,
        "side": "B",
        "sz": 1_000.0,
        "px": float(prices.at[t_fill, "BTC"]),
        "fee_usd": 0.0,
        "tid": "fill-dup-001",
    }

    w_once = WF.generate_whale_flow_weights_causal(prices, pd.DataFrame(base_fills + [delayed_fill]), funding)
    # Strictly invisible at bars 110, 111, 112; appears at bar 113!
    assert (w_once.loc[prices.index[110] : prices.index[112], "BTC"] == 0.0).all()
    assert w_once.at[t_avail, "BTC"] > 0.0

    # Inject 5 reconnect-replay duplicates carrying the same tid -> MUST be bit-for-bit identical!
    w_duped = WF.generate_whale_flow_weights_causal(
        prices, pd.DataFrame(base_fills + [delayed_fill] * 6), funding
    )
    pd.testing.assert_frame_equal(w_once, w_duped, check_exact=True)

    # Without explicit avail_ts, raw epoch-ms `time` column enforces default `ingestion_lag_h=1.0`
    raw_hl_rows = []
    for r in base_fills:
        raw_hl_rows.append(
            {
                "address": r["wallet"],
                "coin": r["coin"],
                "time": int(pd.Timestamp(r["ts"]).timestamp() * 1000),
                "side": r["side"],
                "sz": r["sz"],
                "px": r["px"],
            }
        )
    raw_hl_rows.append(
        {
            "address": "smart_w",
            "coin": "BTC",
            "time": int(t_fill.timestamp() * 1000),
            "side": "B",
            "sz": 1_000.0,
            "px": float(prices.at[t_fill, "BTC"]),
        }
    )
    w_raw_hl = WF.generate_whale_flow_weights_causal(
        prices, pd.DataFrame(raw_hl_rows), funding, config={"ingestion_lag_h": 2.0}
    )
    assert (w_raw_hl.loc[prices.index[110] : prices.index[111], "BTC"] == 0.0).all()
    assert w_raw_hl.at[prices.index[112], "BTC"] > 0.0

    # reconstruct_closed_trades_causal respects as_of_ts strictly
    rec_early = WF.reconstruct_closed_trades_causal(pd.DataFrame(base_fills), as_of_ts=start + pd.Timedelta(hours=20))
    rec_all = WF.reconstruct_closed_trades_causal(pd.DataFrame(base_fills), as_of_ts=prices.index[-1])
    assert 0 < len(rec_early) < len(rec_all) == 12
    assert (pd.to_datetime(rec_early["exit_ts"]) <= start + pd.Timedelta(hours=20)).all()


# -------------------------------------------------------------------------------------- 5. MANDATORY Lookahead Shuffling Test (GROUND_TRUTH §0.6 / §6.5)
def test_mandatory_lookahead_shuffling_future_bars_and_future_fills_invariance():
    """Bit-for-bit invariance at <= t0 when future prices, future funding, AND future wallet fills > t0
    are scrambled, mutated, and augmented with new future whale/HFT fills.
    """
    prices, funding = _make_price_panel(n_bars=240, coins=("BTC", "ETH", "SOL", "AVAX", "LINK"), seed=505)
    start = prices.index[0]

    fills: List[dict] = []
    # Multiple wallets trading across the entire 240-bar timeline (before and after t0)
    fills += _build_training_fills_for_wallet(
        "whale_a", "BTC", start + pd.Timedelta(hours=1), 14, hold_h=3.0, step_h=6.0, ret_per_trade=0.04, avail_lag_h=1.0
    )
    fills += _build_training_fills_for_wallet(
        "whale_b", "ETH", start + pd.Timedelta(hours=2), 14, hold_h=4.0, step_h=6.0, ret_per_trade=0.025, avail_lag_h=1.0
    )
    fills += _build_training_fills_for_wallet(
        "retail_c", "SOL", start + pd.Timedelta(hours=1), 14, hold_h=3.0, step_h=6.0, ret_per_trade=-0.02, avail_lag_h=1.0
    )
    fills += _build_training_fills_for_wallet(
        "hft_mm", "AVAX", start + pd.Timedelta(hours=1), 30, hold_h=0.1, step_h=2.0, ret_per_trade=0.02, avail_lag_h=0.5
    )

    # Ongoing smart-money directional entries both BEFORE and AFTER cutoff t0 = bar 150
    t0_pos = 150
    t0 = prices.index[t0_pos]
    for bar_i, w_id, coin, side, sz in [
        (120, "whale_a", "BTC", "B", 1200.0),
        (135, "whale_b", "ETH", "A", 900.0),
        (148, "whale_a", "BTC", "B", 1500.0),
        (155, "whale_a", "BTC", "A", 2000.0),
        (170, "whale_b", "ETH", "B", 3000.0),
        (195, "whale_a", "BTC", "A", 1800.0),
    ]:
        ts_i = prices.index[bar_i]
        fills.append(
            {
                "wallet": w_id,
                "coin": coin,
                "ts": ts_i,
                "avail_ts": ts_i + pd.Timedelta(hours=1),
                "side": side,
                "sz": sz,
                "px": float(prices.at[ts_i, coin]),
                "fee_usd": 10.0,
            }
        )

    fills_df = pd.DataFrame(fills)
    cfg = WF.WhaleFlowConfig(magnet_overlay_weight=0.15)

    w_base = WF.generate_whale_flow_weights_causal(prices, fills_df, funding_df=funding, config=cfg)
    bt_base = WF.simulate_whale_flow_portfolio(prices, fills_df, funding_df=funding, config=cfg)
    # Confirm non-trivial active weights exist strictly <= t0 so invariance isn't vacuous!
    assert float(w_base.loc[:t0].abs().sum().sum()) > 0.0

    # Violently scramble ALL future bars > t0 (prices, funding, future delisting)
    rng = np.random.default_rng(99999)
    fut_bar_mask = prices.index > t0
    n_fut = int(fut_bar_mask.sum())
    n_c = prices.shape[1]

    prices_mut = prices.copy(deep=True)
    funding_mut = funding.copy(deep=True)
    prices_mut.loc[fut_bar_mask] = prices_mut.loc[fut_bar_mask].to_numpy() * rng.uniform(0.15, 7.0, size=(n_fut, n_c))
    prices_mut.iloc[t0_pos + 10 :, -1] = np.nan  # future delisting
    funding_mut.loc[fut_bar_mask] = rng.normal(0.0, 0.015, size=(n_fut, n_c))

    # Violently scramble ALL future wallet fills (avail_ts > t0) AND inject brand-new future whale fills
    fills_mut = fills_df.copy(deep=True)
    fut_fill_mask = pd.to_datetime(fills_mut["avail_ts"]) > t0
    assert bool(fut_fill_mask.any())
    fills_mut.loc[fut_fill_mask, "side"] = rng.choice(["B", "A"], size=int(fut_fill_mask.sum()))
    fills_mut.loc[fut_fill_mask, "coin"] = rng.choice(list(prices.columns), size=int(fut_fill_mask.sum()))
    fills_mut.loc[fut_fill_mask, "sz"] = rng.uniform(10.0, 50_000.0, size=int(fut_fill_mask.sum()))
    fills_mut.loc[fut_fill_mask, "px"] = rng.uniform(5.0, 500.0, size=int(fut_fill_mask.sum()))

    extra_future_fills = _build_training_fills_for_wallet(
        "future_insider", "SOL", t0 + pd.Timedelta(hours=1), 15, hold_h=2.5, step_h=4.0, ret_per_trade=0.25, avail_lag_h=0.5
    )
    fills_mut = pd.concat([fills_mut, pd.DataFrame(extra_future_fills)], ignore_index=True)
    # Also randomly permute ALL row positions of fills_mut to prove order-independence!
    fills_mut = fills_mut.iloc[rng.permutation(len(fills_mut))].reset_index(drop=True)

    w_mut = WF.generate_whale_flow_weights_causal(prices_mut, fills_mut, funding_df=funding_mut, config=cfg)
    bt_mut = WF.simulate_whale_flow_portfolio(prices_mut, fills_mut, funding_df=funding_mut, config=cfg)

    # Bit-for-bit equality for weights, held positions, and full ledger at <= t0!
    pd.testing.assert_frame_equal(w_base.loc[:t0], w_mut.loc[:t0], check_exact=True)
    pd.testing.assert_frame_equal(bt_base.held.loc[:t0], bt_mut.held.loc[:t0], check_exact=True)
    pd.testing.assert_frame_equal(bt_base.ledger.loc[:t0], bt_mut.ledger.loc[:t0], check_exact=True)


# -------------------------------------------------------------------------------------- 6. Strict Cap & Dollar-Neutrality Enforcement
def test_strict_cap_enforcement_and_dollar_neutrality():
    # 70 coins -> uncapped gross would exceed 2.0x; MUST enforce |w_i| <= 0.05, gross <= 2.0, sum == 0.0!
    n_coins = 70
    coins = tuple(f"C{i:02d}" for i in range(n_coins))
    prices, funding = _make_price_panel(n_bars=150, coins=coins, seed=606, hourly_vol=0.004)
    start = prices.index[0]

    fills = _build_training_fills_for_wallet(
        "mega_smart", coins[0], start + pd.Timedelta(hours=1), 12, hold_h=3.0, step_h=6.0, ret_per_trade=0.05
    )
    # At bar 120, mega_smart buys first 35 coins heavily and shorts last 35 coins heavily
    t_sig = prices.index[120]
    for j, c in enumerate(coins):
        fills.append(
            {
                "wallet": "mega_smart",
                "coin": c,
                "ts": t_sig,
                "avail_ts": t_sig,
                "side": "B" if j < 35 else "A",
                "sz": 500_000.0 / float(prices.at[t_sig, c]),
                "px": float(prices.at[t_sig, c]),
                "fee_usd": 0.0,
            }
        )
    fills_df = pd.DataFrame(fills)

    w = WF.generate_whale_flow_weights_causal(
        prices,
        fills_df,
        funding_df=funding,
        config=WF.WhaleFlowConfig(max_coin=0.05, max_gross=2.0, dollar_neutral=True, conviction_gain=3.0),
    )

    assert float(w.abs().max().max()) <= 0.05 + 1e-12
    assert float(w.abs().sum(axis=1).max()) <= 2.0 + 1e-12
    assert float(w.sum(axis=1).abs().max()) <= 1e-12
    # Confirm saturation actually engaged at bar 120 (gross hit 2.0 ceiling cleanly)
    assert float(w.loc[t_sig].abs().sum()) == pytest.approx(2.0, abs=1e-9)
    assert float(w.loc[t_sig].sum()) == pytest.approx(0.0, abs=1e-12)

    # Tighter custom cap override (max_coin=0.02, max_gross=0.60)
    w_tight = WF.generate_whale_flow_weights_causal(
        prices,
        fills_df,
        funding_df=funding,
        config={"max_coin": 0.02, "max_gross": 0.60, "dollar_neutral": True, "conviction_gain": 3.0},
    )
    assert float(w_tight.abs().max().max()) <= 0.02 + 1e-12
    assert float(w_tight.abs().sum(axis=1).max()) <= 0.60 + 1e-12
    assert float(w_tight.sum(axis=1).abs().max()) <= 1e-12
    assert float(w_tight.loc[t_sig].abs().sum()) == pytest.approx(0.60, abs=1e-9)


# -------------------------------------------------------------------------------------- 7. Lagged Backtester, Costs, Funding, Null Control & JSON Summary
def test_simulate_portfolio_lagged_execution_costs_funding_delist_and_null_control():
    prices, funding = _make_price_panel(n_bars=220, coins=("BTC", "ETH", "SOL", "AVAX"), seed=707)
    start = prices.index[0]

    fills = _build_training_fills_for_wallet(
        "alpha_whale", "BTC", start + pd.Timedelta(hours=1), 12, hold_h=3.0, step_h=6.0, ret_per_trade=0.04
    )
    # Plant alternating causal smart-money rotations (zero net unconditional drift across BTC/ETH):
    # bars 130 & 170: buy BTC / short ETH -> next bar BTC +4%, ETH -4%
    # bars 150 & 190: short BTC / buy ETH -> next bar BTC -4%, ETH +4%
    for idx_ev, bar_i in enumerate((130, 150, 170, 190)):
        t_i = prices.index[bar_i]
        sgn = 1 if idx_ev % 2 == 0 else -1
        fills.append(
            {
                "wallet": "alpha_whale",
                "coin": "BTC",
                "ts": t_i,
                "avail_ts": t_i,
                "side": "B" if sgn > 0 else "A",
                "sz": 400_000.0 / float(prices.at[t_i, "BTC"]),
                "px": float(prices.at[t_i, "BTC"]),
                "fee_usd": 0.0,
            }
        )
        fills.append(
            {
                "wallet": "alpha_whale",
                "coin": "ETH",
                "ts": t_i,
                "avail_ts": t_i,
                "side": "A" if sgn > 0 else "B",
                "sz": 400_000.0 / float(prices.at[t_i, "ETH"]),
                "px": float(prices.at[t_i, "ETH"]),
                "fee_usd": 0.0,
            }
        )
        prices.iloc[bar_i + 1 :, prices.columns.get_loc("BTC")] *= 1.0 + sgn * 0.04
        prices.iloc[bar_i + 1 :, prices.columns.get_loc("ETH")] *= 1.0 - sgn * 0.04

    fills_df = pd.DataFrame(fills)
    bt_1x = WF.simulate_whale_flow_portfolio(prices, fills_df, funding_df=funding, config={"cost_mult": 1.0, "flow_window_h": 6.0})
    bt_2x = WF.simulate_whale_flow_portfolio(prices, fills_df, funding_df=funding, config={"cost_mult": 2.0, "flow_window_h": 6.0})
    bt_d1 = WF.simulate_whale_flow_portfolio(prices, fills_df, funding_df=funding, config={"delay_bars": 1, "flow_window_h": 6.0})

    # 1. Strict JSON-safety of summary & diagnostics (allow_nan=False)
    json.dumps(bt_1x.summary, allow_nan=False)
    json.dumps(bt_1x.to_json_dict(), allow_nan=False)

    # 2. Lagged execution invariant: weights(t) applied strictly on bar t+1
    pd.testing.assert_frame_equal(
        bt_1x.held.iloc[1:],
        bt_1x.weights.iloc[:-1].set_axis(bt_1x.held.index[1:]),
        check_exact=True,
    )
    assert float(bt_1x.held.iloc[0].abs().sum()) == 0.0

    # 3. Exact 2x-cost monotonicity
    c1 = float(bt_1x.ledger["cost"].sum())
    c2 = float(bt_2x.ledger["cost"].sum())
    assert c1 > 0.0
    assert c2 == pytest.approx(2.0 * c1, rel=1e-12, abs=1e-12)
    assert bt_2x.summary["total_return"] < bt_1x.summary["total_return"]

    # 4. Delay stress shifts held weights by 1 bar and degrades bar-131 immediate move capture
    pd.testing.assert_frame_equal(
        bt_d1.held.iloc[1:],
        bt_1x.held.iloc[:-1].set_axis(bt_d1.held.index[1:]),
        check_exact=True,
    )
    assert float(bt_1x.ledger["price_pnl"].iloc[131]) > float(bt_d1.ledger["price_pnl"].iloc[131])

    # 5. Exact hourly funding sign check at bar 131 (long BTC pays positive funding, short ETH receives)
    f_test = pd.DataFrame(0.0, index=prices.index, columns=prices.columns)
    f_test.iloc[131, prices.columns.get_loc("BTC")] = +0.002
    bt_f = WF.simulate_whale_flow_portfolio(prices, fills_df, funding_df=f_test)
    expected_fp = -float(bt_f.held.iloc[131, prices.columns.get_loc("BTC")]) * 0.002
    assert expected_fp < 0.0
    assert float(bt_f.ledger["funding_pnl"].iloc[131]) == pytest.approx(expected_fp, abs=1e-12)

    # 6. Causal delisting exit penalty (100 bp on held position when coin disappears)
    p_del = prices.copy()
    p_del.iloc[132:, 0] = np.nan
    bt_del = WF.simulate_whale_flow_portfolio(p_del, fills_df, funding_df=funding)
    expected_del_cost = abs(float(bt_del.held.iloc[132, 0])) * (WF.DELIST_PENALTY_BP * 1e-4)
    assert expected_del_cost > 0.0
    assert float(bt_del.ledger["delist_cost"].iloc[132]) == pytest.approx(expected_del_cost, abs=1e-12)
    assert (bt_del.held.iloc[133:, 0] == 0.0).all()

    # 7. Real strategy beats deterministic shuffled-label null control cleanly
    assert bt_1x.summary["sharpe_1h"] > 1.5
    null_1 = WF.shuffled_label_null_control(
        prices, fills_df, funding_df=funding, config={"cost_mult": 1.0, "flow_window_h": 6.0}, n_draws=30, seed=42
    )
    null_2 = WF.shuffled_label_null_control(
        prices, fills_df, funding_df=funding, config={"cost_mult": 1.0, "flow_window_h": 6.0}, n_draws=30, seed=42
    )
    assert null_1 == null_2
    assert null_1["mean_sharpe"] <= 0.0
    assert bt_1x.summary["sharpe_1h"] > null_1["mean_sharpe"] + 2.0

    # 8. Empty inputs edge cases
    empty = pd.DataFrame(dtype=float)
    bt_empty = WF.simulate_whale_flow_portfolio(empty, None, None)
    assert bt_empty.ledger.empty
    assert bt_empty.summary["bars"] == 0
    json.dumps(bt_empty.to_json_dict(), allow_nan=False)


# -------------------------------------------------------------------------------------- 8. Static AST Safety Audit
def test_ast_zero_io_network_signing_and_bfill_safety():
    mod_path = Path(WF.__file__).resolve()
    source = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(source)

    allowed_roots = {"__future__", "math", "dataclasses", "typing", "numpy", "pandas"}
    forbidden_roots = {
        "os",
        "sys",
        "pathlib",
        "io",
        "urllib",
        "http",
        "socket",
        "requests",
        "httpx",
        "aiohttp",
        "subprocess",
        "shutil",
        "tempfile",
        "glob",
        "pickle",
        "sqlite3",
        "ccxt",
        "web3",
        "eth_account",
        "dotenv",
        "hmac",
        "hashlib",
    }
    forbidden_calls = {"open", "eval", "exec", "__import__", "compile", "input"}
    forbidden_attrs = {"bfill", "backfill", "read_csv", "read_parquet", "read_json", "to_csv", "to_parquet", "to_json"}
    forbidden_tokens = ("private_key", "secret_key", "sign_transaction", "data/hl/")

    found_imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found_imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                found_imports.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in forbidden_calls:
                pytest.fail(f"Forbidden call found in whale_vault_flow_alpha.py: {node.func.id}")
            if isinstance(node.func, ast.Attribute) and node.func.attr in forbidden_attrs:
                pytest.fail(f"Forbidden I/O or non-causal attribute found: {node.func.attr}")

    assert found_imports.isdisjoint(forbidden_roots), f"Forbidden imports: {found_imports & forbidden_roots}"
    assert found_imports.issubset(allowed_roots), f"Unexpected imports: {found_imports - allowed_roots}"
    for tok in forbidden_tokens:
        assert tok not in source.lower(), f"Forbidden token found in strategy module: {tok!r}"
