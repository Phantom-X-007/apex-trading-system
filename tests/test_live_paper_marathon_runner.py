"""Comprehensive offline unit & institutional benchmark tests for Wave 13 Engine #4:
`apex.fund.live_paper_marathon_runner` — Live Real-Data $200k Multi-Vol Paper Marathon Runner.

Covers:
  1. Mandatory bit-for-bit Lookahead Shuffling Proof (mutating/shuffling future bars > t
     leaves every weight, fill, NAV, regime, and SHA-256 entry_hash at <= t bit-identical).
  2. Fail-closed safety guards: `live=True` PermissionError across every entrypoint + CLI,
     and `state/mainnet` (including `state/paper/../mainnet`, uppercase, nested) PermissionError.
  3. Multi-tier ordering (`prime_10v_lp < prime_35v_prop < prime_50v_maxprop`) for realized
     vol and gross leverage, plus `prime_dynamic_ratchet` scaling up in calm trend/carry and
     clamping immediately down to <= 0.10 vol during an injected crash shock / contagion / DD.
  4. Durable persistence, reload continuity, idempotent duplicate-date skip, non-monotonic
     timestamp refusal, I/O rollback safety, and tamper detection via `verify_marathon_journal`.
  5. Real-schema temp Parquet `data/hl` reader (`d1/*.parquet`, `funding_recent/*.parquet`,
     `premium_m/*.parquet`, optional `state/fund/hl_shadow/*targets*.json`, closed-bar `as_of_utc`
     rule) AND empty/missing-directory fail-closed handling.
  6. Execution realism (no mid fills, 2 bp large-cap vs 6 bp alt half-spread, Almgren-Chriss
     impact, 4.5 bp taker fee, funding carry sign convention: long pays / short receives).
  7. Exact `Decimal` (`ROUND_HALF_UP`) equity conservation identity (`residual == 0`) and
     strict RFC-8259 JSON (`allow_nan=False`) compliance on every persisted artifact + CLI output.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import math
from pathlib import Path
import random
from typing import Any, Dict, List

import pandas as pd
import pytest

from apex.fund import live_paper_marathon_runner as lpmr


# ---------------------------------------------------------------------------
# Deterministic Synthetic Market Fixture Builders
# ---------------------------------------------------------------------------


def _make_synthetic_market(
    n_days: int = 75,
    start_date: str = "2026-01-01",
    seed: int = 42,
    inject_crash_day: int | None = None,
    crash_drop_pct: float = -0.14,
) -> Dict[str, List[Dict[str, Any]]]:
    """Build a deterministic 16-coin multi-regime market with OHLCV, funding, and premium."""
    rng = random.Random(seed)
    start_dt = datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)

    coin_specs = [
        ("BTC", 85000.0, 2.5e9, 0.0014, 0.014, 0.00025),
        ("ETH", 3200.0, 1.4e9, 0.0011, 0.017, 0.00022),
        ("SOL", 180.0, 9.0e8, 0.0018, 0.022, 0.00038),
        ("HYPE", 28.0, 4.5e8, 0.0022, 0.025, 0.00050),
        ("XRP", 2.40, 6.0e8, 0.0006, 0.018, 0.00018),
        ("BNB", 650.0, 5.5e8, 0.0009, 0.015, 0.00016),
        ("DOGE", 0.30, 5.0e8, -0.0008, 0.024, -0.00028),
        ("AVAX", 36.0, 3.8e8, 0.0012, 0.021, 0.00030),
        ("SUI", 3.60, 3.5e8, 0.0016, 0.024, 0.00042),
        ("LINK", 21.0, 3.2e8, 0.0008, 0.019, 0.00015),
        # Mid/small-cap alts (outside top-10 ADV => 6 bp half-spread)
        ("ARB", 0.95, 7.0e7, -0.0012, 0.026, -0.00035),
        ("OP", 1.85, 6.0e7, -0.0010, 0.025, -0.00030),
        ("TIA", 5.50, 5.0e7, 0.0015, 0.028, 0.00060),
        ("INJ", 24.0, 4.5e7, 0.0010, 0.027, 0.00045),
        ("WIF", 2.10, 4.0e7, -0.0016, 0.032, -0.00048),
        ("PENDLE", 4.80, 3.5e7, 0.0017, 0.026, 0.00055),
    ]

    market: Dict[str, List[Dict[str, Any]]] = {}
    # Shared market factor for realistic cross-coin correlation
    mkt_shocks = [rng.gauss(0.0006, 0.008) for _ in range(n_days)]
    if inject_crash_day is not None and 0 <= inject_crash_day < n_days:
        mkt_shocks[inject_crash_day] = crash_drop_pct
        if inject_crash_day + 1 < n_days:
            mkt_shocks[inject_crash_day + 1] = crash_drop_pct * 0.55

    for idx_c, (coin, px0, adv_usd, drift, idio_vol, base_daily_fund) in enumerate(coin_specs):
        px = px0
        rows: List[Dict[str, Any]] = []
        for day_i in range(n_days):
            d_str = (start_dt + timedelta(days=day_i)).strftime("%Y-%m-%d")
            # Induce periodic vol compression around days 20..30 to activate sleeve 4
            vol_scale = 0.45 if 20 <= day_i <= 28 else 1.0
            if inject_crash_day is not None and day_i in (inject_crash_day, inject_crash_day + 1):
                ret = mkt_shocks[day_i] * (0.9 + 0.04 * idx_c)
            else:
                ret = drift + 0.65 * mkt_shocks[day_i] + rng.gauss(0.0, idio_vol * vol_scale)
            ret = max(-0.45, min(0.45, ret))
            open_px = px
            close_px = max(1e-4, px * (1.0 + ret))
            hi_px = max(open_px, close_px) * (1.0 + abs(rng.gauss(0.0, 0.007 * vol_scale)) + 0.001)
            lo_px = min(open_px, close_px) * max(0.5, 1.0 - abs(rng.gauss(0.0, 0.007 * vol_scale)) - 0.001)
            base_vol = max(1.0, (adv_usd / close_px) * (0.85 + 0.30 * rng.random()))

            # Cyclical funding + premium dislocation to excite sleeves 1 & 3
            fund_daily = base_daily_fund + 0.00018 * math.sin((day_i + idx_c) / 6.0)
            prem_val = 0.0008 * math.sin((day_i * 0.45) + idx_c * 0.7) + (
                0.0035 if (day_i % 11 == idx_c % 11) else 0.0
            )
            if inject_crash_day is not None and day_i == inject_crash_day:
                prem_val = -0.0065
                fund_daily = -0.0012

            rows.append(
                {
                    "date": d_str,
                    "o": round(open_px, 6),
                    "h": round(hi_px, 6),
                    "l": round(lo_px, 6),
                    "c": round(close_px, 6),
                    "v": round(base_vol, 4),
                    "funding_rate": round(fund_daily, 8),
                    "premium": round(prem_val, 8),
                }
            )
            px = close_px
        market[coin] = rows
    return market


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    def _reject(tok: str) -> Any:
        raise ValueError(f"non-finite JSON constant: {tok}")

    return [
        json.loads(line, parse_constant=_reject)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# ---------------------------------------------------------------------------
# 1. MANDATORY BIT-FOR-BIT LOOKAHEAD SHUFFLING PROOF
# ---------------------------------------------------------------------------


def test_lookahead_shuffling_bit_for_bit_prefix_invariance(tmp_path: Path) -> None:
    """Mutating & shuffling all future bars > t_cut MUST leave weights, NAV, fills,
    regime, and SHA-256 entry_hash at every bar <= t_cut bit-for-bit identical."""
    n_days = 70
    t_cut = 38
    base_market = _make_synthetic_market(n_days=n_days, seed=101)

    # Build mutated/shuffled copy identical on [0 .. t_cut] and wildly altered on [t_cut + 1 ..]
    mutated_market: Dict[str, List[Dict[str, Any]]] = {}
    rng = random.Random(9999)
    coins_list = sorted(base_market.keys())
    for coin in coins_list:
        rows_copy = [dict(r) for r in base_market[coin]]
        future_tail = rows_copy[t_cut + 1 :]
        rng.shuffle(future_tail)
        # Reassign future dates while wildly distorting OHLCV, funding, and premium
        orig_future_dates = [r["date"] for r in base_market[coin][t_cut + 1 :]]
        rebuilt_future: List[Dict[str, Any]] = []
        for d_str, row in zip(orig_future_dates, future_tail):
            mult = rng.uniform(0.35, 2.85)
            o_m = max(1e-4, row["o"] * mult)
            c_m = max(1e-4, row["c"] * mult * rng.uniform(0.75, 1.30))
            h_m = max(o_m, c_m) * 1.08
            l_m = min(o_m, c_m) * 0.92
            rebuilt_future.append(
                {
                    "date": d_str,
                    "o": round(o_m, 6),
                    "h": round(h_m, 6),
                    "l": round(l_m, 6),
                    "c": round(c_m, 6),
                    "v": round(row["v"] * rng.uniform(0.1, 8.0), 4),
                    "funding_rate": round(-row["funding_rate"] * 3.5 + rng.uniform(-0.002, 0.002), 8),
                    "premium": round(-row["premium"] * 4.0 + rng.uniform(-0.005, 0.005), 8),
                }
            )
        mutated_market[coin] = rows_copy[: t_cut + 1] + rebuilt_future

    # Also add a brand-new coin that appears ONLY strictly after t_cut in mutated_market!
    mutated_market["FUTURE_ONLY_COIN"] = [
        {
            "date": base_market["BTC"][i]["date"],
            "o": 10.0 + i,
            "h": 11.0 + i,
            "l": 9.0 + i,
            "c": 10.5 + i,
            "v": 5e6,
            "funding_rate": 0.001,
            "premium": 0.002,
        }
        for i in range(t_cut + 1, n_days)
    ]

    dir_a = tmp_path / "run_a"
    dir_b = tmp_path / "run_b"

    res_a = lpmr.run_marathon_backfill(
        state_dir=dir_a,
        backfill_days=n_days,
        synthetic_bars=base_market,
        live=False,
    )
    res_b = lpmr.run_marathon_backfill(
        state_dir=dir_b,
        backfill_days=n_days,
        synthetic_bars=mutated_market,
        live=False,
    )

    assert res_a["status"] == "OK" and res_b["status"] == "OK"
    journal_a = _read_jsonl(dir_a / lpmr.JOURNAL_FILENAME)
    journal_b = _read_jsonl(dir_b / lpmr.JOURNAL_FILENAME)
    assert len(journal_a) == n_days
    assert len(journal_b) == n_days

    # Bit-for-bit equality for EVERY bar <= t_cut (indices 0 .. t_cut inclusive)
    nonzero_weights_seen = False
    for idx in range(t_cut + 1):
        rec_a = journal_a[idx]
        rec_b = journal_b[idx]
        assert rec_a["bar_date"] == rec_b["bar_date"]
        assert rec_a["entry_hash"] == rec_b["entry_hash"], f"SHA-256 hash drifted at bar {idx}"
        assert rec_a["sleeve_weights"] == rec_b["sleeve_weights"]
        assert rec_a["regime_signals"] == rec_b["regime_signals"]
        for tier in lpmr.DEFAULT_MARATHON_TIERS:
            ta = rec_a["tiers"][tier.tier_id]
            tb = rec_b["tiers"][tier.tier_id]
            assert ta["target_weights"] == tb["target_weights"]
            assert ta["end_nav_usd_dec"] == tb["end_nav_usd_dec"]
            assert ta["positions_qty"] == tb["positions_qty"]
            assert ta["effective_target_vol_ann"] == tb["effective_target_vol_ann"]
            if ta["target_weights"]:
                nonzero_weights_seen = True

    assert nonzero_weights_seen, "test must exercise non-trivial active weights before t_cut"

    # Confirm post-t_cut runs DO diverge so prefix equality is not vacuous
    assert journal_a[-1]["entry_hash"] != journal_b[-1]["entry_hash"]
    assert (
        journal_a[-1]["tiers"]["prime_35v_prop"]["end_nav_usd_dec"]
        != journal_b[-1]["tiers"]["prime_35v_prop"]["end_nav_usd_dec"]
    )


# ---------------------------------------------------------------------------
# 2. FAIL-CLOSED SAFETY: `live=True` & `state/mainnet` REFUSALS
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_live", [True, 1, "true", "yes", None])
def test_refuses_live_everywhere(tmp_path: Path, bad_live: Any) -> None:
    """Every config, runner, top-level API, and CLI flag must refuse live != False."""
    with pytest.raises(PermissionError):
        lpmr.MarathonExecutionConfig(live=bad_live)
    with pytest.raises(PermissionError):
        lpmr.LivePaperMarathonRunner(state_dir=tmp_path / "s1", live=bad_live)
    with pytest.raises(PermissionError):
        lpmr.run_marathon_backfill(state_dir=tmp_path / "s2", synthetic_bars={}, live=bad_live)
    with pytest.raises(PermissionError):
        lpmr.run_marathon_tick(state_dir=tmp_path / "s3", synthetic_bars={}, live=bad_live)

    runner = lpmr.LivePaperMarathonRunner(state_dir=tmp_path / "s4", live=False)
    snap = lpmr.load_real_hl_market_snapshot(synthetic_bars=_make_synthetic_market(n_days=10))
    with pytest.raises(PermissionError):
        runner.process_bar(snap, bar_idx=0, live=bad_live)


def test_cli_refuses_live_flag(tmp_path: Path) -> None:
    with pytest.raises(PermissionError):
        lpmr.main(["--state-dir", str(tmp_path / "cli"), "--live"])


@pytest.mark.parametrize(
    "forbidden_dir",
    [
        "state/mainnet",
        "state/mainnet/marathon",
        "state/paper/../mainnet",
        "state/paper/../mainnet/live_marathon",
        "state\\paper\\..\\mainnet\\book",
        "STATE/MAINNET/SUB",
    ],
)
def test_refuses_state_mainnet_and_traversal(forbidden_dir: str) -> None:
    """state/mainnet and any .. traversal or case variant must raise PermissionError."""
    with pytest.raises(PermissionError):
        lpmr.validate_marathon_state_dir(forbidden_dir)
    with pytest.raises(PermissionError):
        lpmr.LivePaperMarathonRunner(state_dir=forbidden_dir, live=False)
    with pytest.raises(PermissionError):
        lpmr.run_marathon_backfill(state_dir=forbidden_dir, synthetic_bars={}, live=False)
    with pytest.raises(PermissionError):
        lpmr.run_marathon_tick(state_dir=forbidden_dir, synthetic_bars={}, live=False)
    with pytest.raises(PermissionError):
        lpmr.load_marathon_summary(state_dir=forbidden_dir)
    with pytest.raises(PermissionError):
        lpmr.verify_marathon_journal(state_dir=forbidden_dir)


def test_refuses_invalid_execution_mode_and_live_order_capable() -> None:
    with pytest.raises(PermissionError):
        lpmr.MarathonExecutionConfig(execution_mode="LIVE")
    with pytest.raises(PermissionError):
        lpmr.MarathonExecutionConfig(live_order_capable=True)


# ---------------------------------------------------------------------------
# 3. MULTI-TIER VOL/GROSS ORDERING & DYNAMIC RATCHET SHOCK CLAMP
# ---------------------------------------------------------------------------


def test_multi_tier_vol_and_gross_ordering_10v_35v_50v(tmp_path: Path) -> None:
    """Realized volatility and average gross leverage must order cleanly: 10v < 35v < 50v."""
    market = _make_synthetic_market(n_days=75, seed=202)
    summary = lpmr.run_marathon_backfill(
        state_dir=tmp_path / "ordering",
        backfill_days=75,
        synthetic_bars=market,
        live=False,
    )
    assert summary["status"] == "OK"
    assert summary["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert summary["live_order_capable"] is False
    assert summary["live_orders_sent"] == 0

    t10 = summary["tiers"]["prime_10v_lp"]
    t35 = summary["tiers"]["prime_35v_prop"]
    t50 = summary["tiers"]["prime_50v_maxprop"]
    tdyn = summary["tiers"]["prime_dynamic_ratchet"]

    # Every tier starts at $200,000.00 virtual NAV
    for t in (t10, t35, t50, tdyn):
        assert t["initial_nav_usd"] == 200000.0
        assert t["equity_conservation_ok"] is True
        assert abs(t["equity_conservation_residual_usd"]) <= 1e-8

    # Strict ordering across static multi-vol tiers
    assert 0.0 < t10["avg_gross_leverage"] < t35["avg_gross_leverage"] < t50["avg_gross_leverage"]
    assert 0.0 < t10["realized_vol_ann_pct"] < t35["realized_vol_ann_pct"] < t50["realized_vol_ann_pct"]

    # Hard gross caps never exceeded on any tick
    journal = _read_jsonl(tmp_path / "ordering" / lpmr.JOURNAL_FILENAME)
    for rec in journal:
        assert rec["tiers"]["prime_10v_lp"]["gross_leverage"] <= 2.0 + 1e-4
        assert rec["tiers"]["prime_35v_prop"]["gross_leverage"] <= 4.5 + 1e-4
        assert rec["tiers"]["prime_50v_maxprop"]["gross_leverage"] <= 6.5 + 1e-4
        assert rec["tiers"]["prime_dynamic_ratchet"]["gross_leverage"] <= 6.0 + 1e-4


def test_dynamic_ratchet_clamps_down_on_crash_shock_and_halts_on_dd(tmp_path: Path) -> None:
    """`prime_dynamic_ratchet` ramps up in calm trending/carry regimes, immediately clamps
    down to <= 0.10 vol on an injected crash shock, and hard-brakes to flat at -20% DD."""
    crash_day = 45
    market = _make_synthetic_market(
        n_days=60,
        seed=303,
        inject_crash_day=crash_day,
        crash_drop_pct=-0.16,
    )
    summary = lpmr.run_marathon_backfill(
        state_dir=tmp_path / "shock",
        backfill_days=60,
        synthetic_bars=market,
        live=False,
    )
    assert summary["status"] == "OK"
    journal = _read_jsonl(tmp_path / "shock" / lpmr.JOURNAL_FILENAME)

    pre_shock_dyn = journal[crash_day - 2]["tiers"]["prime_dynamic_ratchet"]
    on_shock_dyn = journal[crash_day]["tiers"]["prime_dynamic_ratchet"]

    # Before the crash in calm markets, dynamic ratchet runs at >= base 0.35 vol
    assert pre_shock_dyn["effective_target_vol_ann"] >= 0.35
    # On the crash shock bar, dynamic ratchet IMMEDIATELY clamps down to <= 0.10 vol!
    assert on_shock_dyn["effective_target_vol_ann"] <= 0.10 + 1e-9
    assert on_shock_dyn["active_regime"] in {
        "CONTAGION_CLAMP",
        "VOL_SHOCK_CLAMP",
        "DRAWDOWN_CLAMP",
        "DD_HARD_HALT",
    }
    assert on_shock_dyn["gross_leverage"] <= 2.0 + 1e-4

    # Tail crash overlay activates with non-empty defensive short weights on crash bar
    tail_w = journal[crash_day]["sleeve_weights"]["tail_crash_overlay"]
    assert len(tail_w) > 0
    assert all(w < 0.0 for w in tail_w.values())

    # Direct unit test of -12% DD clamp and -20% hard brake on prime_dynamic_ratchet
    dyn_spec = lpmr.DEFAULT_MARATHON_TIERS_BY_ID["prime_dynamic_ratchet"]
    unit_w = {"BTC": 0.4, "ETH": -0.3, "SOL": 0.3}
    calm_sig = {
        "vol_ratio": 0.90,
        "mkt_vol_short_ann": 0.32,
        "mkt_ret_1d": 0.01,
        "mkt_ret_3d": 0.025,
        "crash_breadth": 0.0,
        "trend_clarity": 0.55,
        "carry_clarity": 0.45,
    }
    res_calm = lpmr.compute_tier_target_weights(dyn_spec, unit_w, calm_sig, current_drawdown=-0.01, dd_halted=False)
    assert res_calm["effective_target_vol_ann"] > 0.40
    assert res_calm["regime_label"] == "CALM_TREND_CARRY_RATCHET"

    res_dd13 = lpmr.compute_tier_target_weights(dyn_spec, unit_w, calm_sig, current_drawdown=-0.13, dd_halted=False)
    assert res_dd13["effective_target_vol_ann"] <= 0.10 + 1e-9
    assert res_dd13["regime_label"] == "DRAWDOWN_CLAMP"
    assert res_dd13["dd_halted"] is False

    res_dd21 = lpmr.compute_tier_target_weights(dyn_spec, unit_w, calm_sig, current_drawdown=-0.21, dd_halted=False)
    assert res_dd21["dd_halted"] is True
    assert res_dd21["effective_target_vol_ann"] == 0.0
    assert res_dd21["target_weights"] == {}


# ---------------------------------------------------------------------------
# 4. HASH-CHAINED JOURNAL PERSISTENCE, RELOAD & TAMPER DETECTION
# ---------------------------------------------------------------------------


def test_journal_persistence_reload_idempotency_and_tamper_detection(tmp_path: Path) -> None:
    """Persist, reload cleanly, advance incrementally, reject non-monotonic dates,
    and detect single-byte journal tampering via `verify_marathon_journal`."""
    market = _make_synthetic_market(n_days=30, seed=404)
    snap_first = lpmr.load_real_hl_market_snapshot(
        synthetic_bars={c: rows[:20] for c, rows in market.items()}
    )
    snap_full = lpmr.load_real_hl_market_snapshot(synthetic_bars=market)

    sdir = tmp_path / "persist"
    out1 = lpmr.run_marathon_backfill(state_dir=sdir, backfill_days=20, snapshot=snap_first, live=False)
    assert out1["tick_count"] == 20
    assert out1["chain_integrity"]["valid"] is True
    assert out1["chain_integrity"]["entries"] == 20
    assert out1["chain_integrity"]["state_head_matches"] is True

    # Reload via load_marathon_summary
    loaded = lpmr.load_marathon_summary(sdir)
    assert loaded["tick_count"] == 20
    assert loaded["chain_integrity"]["valid"] is True
    assert loaded["tiers"]["prime_35v_prop"]["current_nav_usd_dec"] == out1["tiers"]["prime_35v_prop"]["current_nav_usd_dec"]

    # Idempotent re-tick on already-processed latest date must not add a duplicate entry
    dup = lpmr.run_marathon_tick(state_dir=sdir, snapshot=snap_first, live=False)
    assert dup["ticks_processed"] == 0
    assert dup["tick_count"] == 20

    # Reload runner and reject strictly older (non-monotonic) date
    runner = lpmr.LivePaperMarathonRunner(state_dir=sdir, live=False)
    with pytest.raises(ValueError, match="non-monotonic"):
        runner.process_bar(snap_first, bar_idx=10, live=False)

    # Continue backfill across days 21..30 cleanly chaining onto prior hash
    out2 = lpmr.run_marathon_backfill(state_dir=sdir, backfill_days=30, snapshot=snap_full, live=False)
    assert out2["tick_count"] == 30
    assert out2["ticks_processed"] == 10
    chain_ok = lpmr.verify_marathon_journal(sdir)
    assert chain_ok["valid"] is True
    assert chain_ok["entries"] == 30
    assert chain_ok["state_head_matches"] is True

    # Tamper with one byte inside line 10 of marathon_journal.jsonl
    jpath = sdir / lpmr.JOURNAL_FILENAME
    lines = jpath.read_text(encoding="utf-8").splitlines()
    tampered_obj = json.loads(lines[9])
    tampered_obj["tiers"]["prime_10v_lp"]["end_nav_usd"] += 1.0
    lines[9] = json.dumps(tampered_obj, sort_keys=True, separators=(",", ":"), allow_nan=False)
    jpath.write_text("\n".join(lines) + "\n", encoding="utf-8")

    chain_bad = lpmr.verify_marathon_journal(sdir)
    assert chain_bad["valid"] is False
    assert any("tamper" in err.lower() for err in chain_bad["errors"])

    # Reloading a tampered state_dir must fail closed!
    with pytest.raises(RuntimeError, match="journal integrity failure"):
        lpmr.LivePaperMarathonRunner(state_dir=sdir, live=False)


def test_rollback_on_journal_append_io_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """If journal append fails with OSError, checkpoint and in-memory state roll back cleanly."""
    market = _make_synthetic_market(n_days=15, seed=505)
    snap = lpmr.load_real_hl_market_snapshot(synthetic_bars=market)
    sdir = tmp_path / "rollback"
    runner = lpmr.LivePaperMarathonRunner(state_dir=sdir, live=False)
    for i in range(10):
        runner.process_bar(snap, bar_idx=i, live=False)

    pre_ticks = runner.tick_count
    pre_hash = runner.last_journal_hash
    real_open = open

    def _failing_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if "ab" in mode and str(file).endswith(lpmr.JOURNAL_FILENAME):
            raise OSError("simulated disk full on journal append")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", _failing_open)
    with pytest.raises(OSError, match="simulated disk full"):
        runner.process_bar(snap, bar_idx=10, live=False)

    monkeypatch.undo()
    assert runner.tick_count == pre_ticks
    assert runner.last_journal_hash == pre_hash
    chain = lpmr.verify_marathon_journal(sdir)
    assert chain["valid"] is True
    assert chain["entries"] == pre_ticks
    assert chain["state_head_matches"] is True


# ---------------------------------------------------------------------------
# 5. TEMP PARQUET `data/hl` READER + EMPTY-DIR FAIL-CLOSED HANDLING
# ---------------------------------------------------------------------------


def test_temp_parquet_hl_loader_and_backfill(tmp_path: Path) -> None:
    """Reads real PC `data/hl` parquet schemas (`d1`, `funding_recent`, `premium_m`) and
    optional `state/fund/hl_shadow/*targets*.json`, respecting the closed-bar `as_of_utc` rule."""
    fake_root = tmp_path / "pc_checkout"
    d1_dir = fake_root / "data" / "hl" / "d1"
    fund_dir = fake_root / "data" / "hl" / "funding_recent"
    prem_dir = fake_root / "data" / "hl" / "premium_m"
    shadow_dir = fake_root / "state" / "fund" / "hl_shadow"
    for d in (d1_dir, fund_dir, prem_dir, shadow_dir):
        d.mkdir(parents=True, exist_ok=True)

    n_days = 25
    start = pd.Timestamp("2026-03-01")  # naive UTC DatetimeIndex (real PC schema)
    day_idx = pd.date_range(start, periods=n_days, freq="D")

    market = _make_synthetic_market(n_days=n_days, start_date="2026-03-01", seed=606)
    selected_coins = ("BTC", "ETH", "SOL", "HYPE", "ARB", "WIF")

    for coin in selected_coins:
        rows = market[coin]
        df_d1 = pd.DataFrame(
            {
                "o": [r["o"] for r in rows],
                "h": [r["h"] for r in rows],
                "l": [r["l"] for r in rows],
                "c": [r["c"] for r in rows],
                "v": [r["v"] for r in rows],
            },
            index=day_idx,
        )
        df_d1.to_parquet(d1_dir / f"{coin}.parquet")

        # Hourly funding_recent parquet for a subset of coins (matching real PC 83/521 partial coverage)
        # Per GROUND_TRUTH.md §2, hourly funding stamped T covers (T-1h, T], so day D's 24 settlements
        # occur at D 01:00 .. (D+1) 00:00 UTC.
        if coin in ("BTC", "ETH", "SOL", "HYPE"):
            hr_ts: List[pd.Timestamp] = []
            hr_rates: List[float] = []
            for d_ts, r in zip(day_idx, rows):
                for h in range(1, 25):
                    hr_ts.append(d_ts + pd.Timedelta(hours=h))
                    hr_rates.append(r["funding_rate"] / 24.0)
            pd.DataFrame({"rate": hr_rates}, index=pd.DatetimeIndex(hr_ts)).to_parquet(
                fund_dir / f"{coin}.parquet"
            )

        # Minute premium_m parquet for a subset of coins (sampled every 60m to stay fast in test)
        if coin in ("BTC", "ETH", "HYPE", "ARB"):
            m_ts: List[pd.Timestamp] = []
            m_p: List[float] = []
            for d_ts, r in zip(day_idx, rows):
                for m in (0, 360, 720, 1080):
                    m_ts.append(d_ts + pd.Timedelta(minutes=m))
                    m_p.append(r["premium"])
            pd.DataFrame({"p": m_p}, index=pd.DatetimeIndex(m_ts)).to_parquet(
                prem_dir / f"{coin}.parquet"
            )

    # Optional read-only hl_shadow target file
    (shadow_dir / "hl_core_targets.json").write_text(
        json.dumps({"as_of": "2026-03-25", "binance_sleeve_perps": {"BTC": 0.1, "ETH": -0.1}}),
        encoding="utf-8",
    )

    # Test closed-bar rule: as_of_utc = 2026-03-25 12:00 UTC => bar 2026-03-25 (closes 03-26 00:00) MUST be dropped!
    snap_closed = lpmr.load_real_hl_market_snapshot(
        root=fake_root,
        as_of_utc="2026-03-25T12:00:00Z",
    )
    assert snap_closed.available is True
    assert snap_closed.data_source == "real_hl_parquet"
    assert snap_closed.n_coins == len(selected_coins)
    assert snap_closed.n_bars == n_days - 1
    assert snap_closed.dates[-1] == "2026-03-24"
    assert snap_closed.hl_shadow_meta["present"] is True
    assert "hl_core_targets.json" in snap_closed.hl_shadow_meta["files"]

    # Verify hourly funding sum matches daily total
    expected_btc_fund_day0 = market["BTC"][0]["funding_rate"]
    assert snap_closed.funding_sum["BTC"]["2026-03-01"] == pytest.approx(expected_btc_fund_day0, abs=1e-9)

    # Run full backfill + CLI against temp parquet directory
    state_dir = tmp_path / "parquet_state"
    summary = lpmr.run_marathon_backfill(
        root=fake_root,
        state_dir=state_dir,
        backfill_days=20,
        as_of_utc="2026-03-25T12:00:00Z",
        live=False,
    )
    assert summary["status"] == "OK"
    assert summary["tick_count"] == 20
    assert summary["chain_integrity"]["valid"] is True
    for tid in lpmr.DEFAULT_MARATHON_TIERS_BY_ID:
        assert summary["tiers"][tid]["equity_conservation_ok"] is True


def test_empty_data_hl_dir_fails_closed_gracefully(tmp_path: Path) -> None:
    """Missing or empty `data/hl` fails closed without synthesizing prices or corrupting state."""
    empty_root = tmp_path / "empty_repo"
    empty_root.mkdir()
    snap = lpmr.load_real_hl_market_snapshot(root=empty_root)
    assert snap.available is False
    assert snap.n_bars == 0
    assert snap.n_coins == 0

    state_dir = tmp_path / "empty_state"
    res_bf = lpmr.run_marathon_backfill(root=empty_root, state_dir=state_dir, backfill_days=30, live=False)
    assert res_bf["status"] == "NO_MARKET_DATA_FAIL_CLOSED"
    assert res_bf["ticks_processed"] == 0
    assert res_bf["live_orders_sent"] == 0

    res_tk = lpmr.run_marathon_tick(root=empty_root, state_dir=state_dir, live=False)
    assert res_tk["status"] == "NO_MARKET_DATA_FAIL_CLOSED"
    assert res_tk["ticks_processed"] == 0
    assert res_tk["live_orders_sent"] == 0


# ---------------------------------------------------------------------------
# 6. EXECUTION REALISM (NO MID FILLS, SPREAD TIERS, FUNDING SIGN) & DECIMAL CONSERVATION
# ---------------------------------------------------------------------------


def test_no_mid_fills_spread_tiers_and_funding_sign_convention(tmp_path: Path) -> None:
    """Verify: (a) never fills at mid, (b) 2 bp large-cap vs 6 bp alt half-spread,
    (c) funding sign convention (long pays positive rate, short receives positive rate),
    (d) exact Decimal (`ROUND_HALF_UP`) equity conservation and strict RFC-8259 JSON."""
    market = _make_synthetic_market(n_days=25, seed=707)
    state_dir = tmp_path / "exec_realism"
    summary = lpmr.run_marathon_backfill(
        state_dir=state_dir,
        backfill_days=25,
        synthetic_bars=market,
        live=False,
    )
    assert summary["status"] == "OK"
    journal = _read_jsonl(state_dir / lpmr.JOURNAL_FILENAME)

    large_spreads_seen = False
    alt_spreads_seen = False
    total_fills_checked = 0
    for rec in journal:
        for tid, t_rec in rec["tiers"].items():
            # Exact per-tick Decimal conservation identity
            assert abs(t_rec["equity_conservation_residual_usd"]) <= 1e-8
            for fill in t_rec["fills"]:
                total_fills_checked += 1
                mid_px = fill["mid_px"]
                exec_px = fill["exec_px"]
                if fill["side"] == "buy":
                    assert exec_px > mid_px, f"buy fill must strictly exceed mid ({exec_px} <= {mid_px})"
                else:
                    assert exec_px < mid_px, f"sell fill must strictly sit below mid ({exec_px} >= {mid_px})"
                assert fill["slippage_usd"] < 0.0
                assert fill["fee_usd"] < 0.0
                if fill["half_spread_bp"] == pytest.approx(2.0):
                    large_spreads_seen = True
                elif fill["half_spread_bp"] == pytest.approx(6.0):
                    alt_spreads_seen = True

    assert total_fills_checked > 20
    assert large_spreads_seen is True
    assert alt_spreads_seen is True

    # Verify exact cumulative Decimal equity conservation from persisted state
    state_doc = json.loads(
        (state_dir / lpmr.STATE_FILENAME).read_text(encoding="utf-8"),
        parse_constant=lambda tok: (_ for _ in ()).throw(ValueError(f"bad const {tok}")),
    )
    for tid, bdoc in state_doc["books"].items():
        init_eq = lpmr.DEFAULT_INITIAL_EQUITY_USD
        nav_dec = Decimal(bdoc["nav_usd_dec"])
        cash_dec = Decimal(bdoc["cash_usd_dec"])
        reconstructed = (
            init_eq
            + Decimal(bdoc["cum_price_alpha_usd_dec"])
            + Decimal(bdoc["cum_funding_carry_usd_dec"])
            + Decimal(bdoc["cum_fees_usd_dec"])
            + Decimal(bdoc["cum_slippage_usd_dec"])
        )
        assert nav_dec == cash_dec
        assert nav_dec == reconstructed, f"{tid}: {nav_dec} != {reconstructed}"

    # Direct funding sign verification: long pays positive rate, short receives positive rate
    sdir_f = tmp_path / "funding_sign"
    runner = lpmr.LivePaperMarathonRunner(state_dir=sdir_f, live=False)
    book = runner._books["prime_35v_prop"]
    book.positions_qty = {"BTC": Decimal("1.0"), "ETH": Decimal("-10.0")}
    book.last_prices = {"BTC": Decimal("50000.0"), "ETH": Decimal("2000.0")}
    snap_f = lpmr.load_real_hl_market_snapshot(
        synthetic_bars={
            "BTC": [
                {"date": "2026-04-01", "o": 50000, "h": 50000, "l": 50000, "c": 50000, "v": 1e5, "funding_rate": 0.01}
            ],
            "ETH": [
                {"date": "2026-04-01", "o": 2000, "h": 2000, "l": 2000, "c": 2000, "v": 1e5, "funding_rate": 0.01}
            ],
        }
    )
    # Zero target weights so only funding & close run; check exact funding_carry_usd:
    # BTC long +1.0 @ $50,000 * +0.01 => pays -$500.00
    # ETH short -10.0 @ $2,000 * +0.01 => receives +$200.00
    # Net funding = -$300.00 exactly!
    dummy_signals = {
        "active_coins": ("BTC", "ETH"),
        "large_cap_coins": ("BTC", "ETH"),
        "coin_vols_daily": {"BTC": 0.02, "ETH": 0.02},
        "coin_adv_usd": {"BTC": 1e9, "ETH": 1e9},
        "unit_vol_weights": {},
        "regime_signals": {"mkt_vol_short_ann": 0.35},
        "pre_net_gross": 0.0,
        "post_net_gross": 0.0,
        "netting_efficiency_pct": 0.0,
    }
    res_step = runner._step_single_tier(book, snap_f, "2026-04-01", dummy_signals)
    assert res_step["price_alpha_usd"] == 0.0
    assert Decimal(str(res_step["funding_carry_usd"])) == Decimal("-300.0")


def test_strict_rfc8259_json_and_cli_table_formatting(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Reject NaN/Inf in JSON serialization, survive bad synthetic bar values fail-closed,
    and render crisp CLI summary table & strict JSON output."""
    with pytest.raises(ValueError, match="non-finite"):
        lpmr._canonical_json_bytes({"bad": float("nan")})
    with pytest.raises(ValueError, match="non-finite"):
        lpmr._canonical_json_bytes({"bad": float("inf")})

    # Synthetic bars containing a corrupt NaN row should drop the corrupt row without crashing
    market = _make_synthetic_market(n_days=20, seed=808)
    market["BTC"].append(
        {
            "date": "2026-02-01",
            "o": float("nan"),
            "h": 90000.0,
            "l": 80000.0,
            "c": 85000.0,
            "v": 1000.0,
        }
    )
    snap = lpmr.load_real_hl_market_snapshot(synthetic_bars=market)
    assert "2026-02-01" not in snap.ohlcv["BTC"]
    assert len(snap.warnings) >= 1

    sdir = tmp_path / "cli_run"
    summary = lpmr.run_marathon_backfill(state_dir=sdir, backfill_days=20, snapshot=snap, live=False)

    # Verify every persisted JSON file parses with strict RFC-8259 (no NaN/Infinity)
    for fname in (lpmr.STATE_FILENAME, lpmr.SUMMARY_FILENAME):
        raw = (sdir / fname).read_text(encoding="utf-8")
        assert "NaN" not in raw and "Infinity" not in raw
        json.loads(raw, parse_constant=lambda tok: (_ for _ in ()).throw(ValueError(tok)))

    # Verify CLI table + --verify + --json output
    rc = lpmr.main(["--state-dir", str(sdir), "--verify"])
    assert rc == 0
    out_txt = capsys.readouterr().out
    for tid in ("prime_10v_lp", "prime_35v_prop", "prime_50v_maxprop", "prime_dynamic_ratchet"):
        assert tid in out_txt
    assert "PAPER_SHADOW_ONLY" in out_txt
    assert "VALID" in out_txt

    rc_json = lpmr.main(["--state-dir", str(sdir), "--verify", "--json"])
    assert rc_json == 0
    parsed = json.loads(
        capsys.readouterr().out,
        parse_constant=lambda tok: (_ for _ in ()).throw(ValueError(tok)),
    )
    assert parsed["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert parsed["live_orders_sent"] == 0
    assert parsed["chain_integrity"]["valid"] is True
    assert set(parsed["tiers"].keys()) == set(lpmr.DEFAULT_MARATHON_TIERS_BY_ID.keys())


def test_parquet_inf_funding_and_backwards_snapshot_fail_closed(tmp_path: Path) -> None:
    """Non-finite Inf values in parquet funding/premium are dropped rather than clipped into fake
    signals, and a backwards backfill snapshot fails closed with ValueError."""
    root = tmp_path / "inf_root"
    d1_dir = root / "data" / "hl" / "d1"
    fund_dir = root / "data" / "hl" / "funding_recent"
    prem_dir = root / "data" / "hl" / "premium_m"
    for d in (d1_dir, fund_dir, prem_dir):
        d.mkdir(parents=True, exist_ok=True)

    days = pd.date_range("2026-05-01", periods=10, freq="D")
    pd.DataFrame(
        {
            "o": [100.0 + i for i in range(10)],
            "h": [102.0 + i for i in range(10)],
            "l": [99.0 + i for i in range(10)],
            "c": [101.0 + i for i in range(10)],
            "v": [1e6] * 10,
        },
        index=days,
    ).to_parquet(d1_dir / "BTC.parquet")
    # Inject +Inf and -Inf into funding_recent and premium_m on day 0
    pd.DataFrame(
        {"rate": [float("inf"), float("-inf"), 0.0001]},
        index=pd.DatetimeIndex(
            [days[0], days[0] + pd.Timedelta(hours=1), days[0] + pd.Timedelta(hours=2)]
        ),
    ).to_parquet(fund_dir / "BTC.parquet")
    pd.DataFrame(
        {"p": [float("inf"), 0.0005]},
        index=pd.DatetimeIndex([days[0], days[0] + pd.Timedelta(minutes=1)]),
    ).to_parquet(prem_dir / "BTC.parquet")

    snap = lpmr.load_real_hl_market_snapshot(root=root)
    assert snap.funding_sum["BTC"]["2026-05-01"] == pytest.approx(0.0001, abs=1e-12)
    assert snap.premium["BTC"]["2026-05-01"] == pytest.approx(0.0005, abs=1e-12)

    sdir = tmp_path / "mono_state"
    lpmr.run_marathon_backfill(state_dir=sdir, backfill_days=10, snapshot=snap, live=False)
    # Passing an older snapshot ending before last_bar_date must fail closed
    older_snap = lpmr.load_real_hl_market_snapshot(root=root, as_of_utc="2026-05-06T00:00:00Z")
    with pytest.raises(ValueError, match="non-monotonic"):
        lpmr.run_marathon_backfill(state_dir=sdir, backfill_days=5, snapshot=older_snap, live=False)


# ---------------------------------------------------------------------------
# 7. ADVERSARIAL AUDIT REGRESSION TESTS (#7, #8, #9, #10, #21, #22)
# ---------------------------------------------------------------------------


def test_finding7_forming_daily_bar_rejected_parquet_and_prebuilt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding #7: Forming daily bars (`bar_open + 1 day > as_of_utc`) MUST NEVER be checkpointed
    on EITHER parquet OR prebuilt snapshots, and stale bars (> 48h) fail closed in tick mode."""
    # --- A. Parquet path (explicit as_of_utc AND omitted default UTC boundary) ---
    root = tmp_path / "f7_parquet"
    d1_dir = root / "data" / "hl" / "d1"
    d1_dir.mkdir(parents=True, exist_ok=True)

    days = pd.date_range("2026-06-01", periods=10, freq="D")  # 2026-06-01 .. 2026-06-10
    pd.DataFrame(
        {
            "o": [100.0 + i for i in range(10)],
            "h": [102.0 + i for i in range(10)],
            "l": [99.0 + i for i in range(10)],
            "c": [101.0 + i for i in range(10)],
            "v": [5e5] * 10,
        },
        index=days,
    ).to_parquet(d1_dir / "BTC.parquet")

    # At 2026-06-10 12:00 UTC, bar 2026-06-10 closes at 2026-06-11 00:00 UTC -> STILL FORMING!
    sdir_pq = tmp_path / "f7_pq_state"
    res_midday = lpmr.run_marathon_tick(
        root=root,
        state_dir=sdir_pq,
        as_of_utc="2026-06-10T12:00:00Z",
        live=False,
    )
    assert res_midday["status"] == "OK"
    assert res_midday["ticks_processed"] == 1
    assert res_midday["last_bar_date"] == "2026-06-09"  # forming 2026-06-10 was NOT checkpointed!

    # Once 2026-06-10 closes at 2026-06-11 00:00 UTC, it MUST process cleanly (not skipped as dup)
    res_closed = lpmr.run_marathon_tick(
        root=root,
        state_dir=sdir_pq,
        as_of_utc="2026-06-11T00:00:00Z",
        live=False,
    )
    assert res_closed["status"] == "OK"
    assert res_closed["ticks_processed"] == 1
    assert res_closed["last_bar_date"] == "2026-06-10"

    # Default omitted as_of_utc uses explicit UTC boundary -> still-forming "today" bar is dropped
    monkeypatch.setattr(lpmr, "_utc_now", lambda: datetime(2026, 6, 10, 15, 0, tzinfo=timezone.utc))
    sdir_default = tmp_path / "f7_pq_default"
    res_default = lpmr.run_marathon_tick(root=root, state_dir=sdir_default, live=False)
    assert res_default["status"] == "OK"
    assert res_default["last_bar_date"] == "2026-06-09"
    monkeypatch.undo()

    # Freshness (> 48h) fails closed on parquet tick without mutating checkpoint
    res_stale_pq = lpmr.run_marathon_tick(
        root=root,
        state_dir=sdir_pq,
        as_of_utc="2026-06-15T12:00:00Z",  # 108h after 2026-06-10 close
        enforce_freshness=True,
        live=False,
    )
    assert res_stale_pq["status"] == "STALE_MARKET_DATA_FAIL_CLOSED"
    assert res_stale_pq["ticks_processed"] == 0
    assert res_stale_pq["last_bar_date"] == "2026-06-10"

    # --- B. Prebuilt HLMarketSnapshot path ---
    prebuilt = lpmr.HLMarketSnapshot(
        dates=("2026-06-09", "2026-06-10"),
        coins=("BTC",),
        ohlcv={
            "BTC": {
                "2026-06-09": {"o": 100.0, "h": 102.0, "l": 99.0, "c": 101.0, "v": 1e6},
                "2026-06-10": {"o": 101.0, "h": 105.0, "l": 100.0, "c": 104.0, "v": 1e6},
            }
        },
        funding_sum={"BTC": {"2026-06-09": 0.0001, "2026-06-10": 0.0002}},
        funding_hourly_mean={"BTC": {"2026-06-09": 0.0001 / 24.0, "2026-06-10": 0.0002 / 24.0}},
        premium={"BTC": {"2026-06-09": 0.0001, "2026-06-10": 0.0002}},
        available=True,
        data_source="synthetic_prebuilt",
    )

    # load_real_hl_market_snapshot(synthetic_bars=prebuilt) MUST apply closed-bar filter
    filtered = lpmr.load_real_hl_market_snapshot(
        synthetic_bars=prebuilt, as_of_utc="2026-06-10T12:00:00Z"
    )
    assert filtered.dates == ("2026-06-09",)

    # Direct process_bar on forming bar index MUST raise ValueError and leave state untouched
    sdir_pre = tmp_path / "f7_prebuilt_state"
    runner = lpmr.LivePaperMarathonRunner(state_dir=sdir_pre, live=False)
    with pytest.raises(ValueError, match="forming daily bar"):
        runner.process_bar(prebuilt, bar_idx=1, as_of_utc="2026-06-10T12:00:00Z", live=False)
    assert runner.tick_count == 0
    assert runner.last_bar_date is None

    # run_marathon_tick with explicit bar_idx targeting forming bar rejects with ValueError
    with pytest.raises(ValueError, match="forming daily bar"):
        lpmr.run_marathon_tick(
            state_dir=sdir_pre,
            snapshot=prebuilt,
            bar_idx=1,
            as_of_utc="2026-06-10T12:00:00Z",
            live=False,
        )
    assert runner.tick_count == 0

    # run_marathon_tick on prebuilt snapshot with ONLY a forming bar fails closed (0 ticks)
    forming_only = lpmr.HLMarketSnapshot(
        dates=("2026-06-10",),
        coins=("BTC",),
        ohlcv={"BTC": {"2026-06-10": {"o": 101.0, "h": 105.0, "l": 100.0, "c": 104.0, "v": 1e6}}},
        funding_sum={"BTC": {}},
        funding_hourly_mean={"BTC": {}},
        premium={"BTC": {}},
        available=True,
        data_source="synthetic_prebuilt",
    )
    res_forming_only = lpmr.run_marathon_tick(
        state_dir=sdir_pre,
        snapshot=forming_only,
        as_of_utc="2026-06-10T12:00:00Z",
        live=False,
    )
    assert res_forming_only["status"] == "NO_MARKET_DATA_FAIL_CLOSED"
    assert res_forming_only["ticks_processed"] == 0

    # Prebuilt snapshot freshness check (> 48h) fails closed
    res_stale_pre = lpmr.run_marathon_tick(
        state_dir=sdir_pre,
        snapshot=prebuilt,
        as_of_utc="2026-06-15T12:00:00Z",
        enforce_freshness=True,
        live=False,
    )
    assert res_stale_pre["status"] == "STALE_MARKET_DATA_FAIL_CLOSED"
    assert res_stale_pre["ticks_processed"] == 0
    with pytest.raises(ValueError, match="stale daily bar"):
        runner.process_bar(
            prebuilt,
            bar_idx=1,
            as_of_utc="2026-06-15T12:00:00Z",
            enforce_freshness=True,
            live=False,
        )


def test_finding8_top40_exit_books_real_loss_funding_and_liquidates(tmp_path: Path) -> None:
    """Finding #8: When a held coin falls to rank #41 (exits Top-40 active entry universe) and
    drops $100 -> $50, runner MUST mark MTM (-$50/unit), accrue funding, set target=0, and
    liquidate/reduce the exited position rather than stranding it at $0 PnL."""
    dates = [
        (datetime(2026, 6, 1, tzinfo=timezone.utc) + timedelta(days=i)).strftime("%Y-%m-%d")
        for i in range(8)
    ]
    bars: Dict[str, List[Dict[str, Any]]] = {}

    # 40 liquid coins ranked #1 .. #40 by trailing ADV ($50M .. $110M/day)
    for i in range(1, 41):
        coin = f"TOP{i:02d}"
        adv_usd = 50_000_000.0 + i * 1_500_000.0
        px = 100.0 + i
        bars[coin] = [
            {
                "date": d,
                "o": px,
                "h": px * 1.01,
                "l": px * 0.99,
                "c": px,
                "v": adv_usd / px,
                "funding_rate": 0.0002,
                "premium": 0.0001,
            }
            for d in dates
        ]

    # Coin #41 ("DROP41"): lower trailing ADV ($10M/day < all 40 TOP coins -> strictly rank #41!)
    # On bar 7 (final day), price crashes $100 -> $50 and funding is +0.005 (long pays 0.5%)
    bars["DROP41"] = []
    for idx_d, d in enumerate(dates):
        if idx_d < 7:
            c_px = 100.0
            f_rate = 0.0001
        else:
            c_px = 50.0
            f_rate = 0.005
        bars["DROP41"].append(
            {
                "date": d,
                "o": 100.0,
                "h": 101.0,
                "l": c_px,
                "c": c_px,
                "v": 10_000_000.0 / c_px,  # $10M ADV => 5% cap = $500k >> $5k holding => full exit
                "funding_rate": f_rate,
                "premium": 0.0,
            }
        )

    snap = lpmr.load_real_hl_market_snapshot(
        synthetic_bars=bars,
        as_of_utc="2026-06-15T00:00:00Z",
    )

    # Confirm DROP41 is genuinely excluded from the Top-40 active entry universe on bar 7
    sig = lpmr.compute_causal_marathon_signals(snap, bar_idx=7)
    assert len(sig["active_coins"]) == 40
    assert "DROP41" not in sig["active_coins"]
    assert "DROP41" in sig["all_bar_coins"]

    # Seed a single-tier runner holding 100 units of DROP41 marked at $100 on bar 6
    tier = lpmr.DEFAULT_MARATHON_TIERS_BY_ID["prime_35v_prop"]
    runner = lpmr.LivePaperMarathonRunner(state_dir=tmp_path / "f8_state", tiers=(tier,), live=False)
    book = runner._books[tier.tier_id]
    book.positions_qty = {"DROP41": Decimal("100")}
    book.last_prices = {"DROP41": Decimal("100.00000000")}

    rec = runner.process_bar(snap, bar_idx=7, as_of_utc="2026-06-15T00:00:00Z", live=False)
    t_res = rec["tiers"][tier.tier_id]

    # 1. Real -$50/unit * 100 = -$5,000.00 price loss MUST be booked
    assert Decimal(str(t_res["price_alpha_usd"])) == Decimal("-5000.0")
    # 2. Real funding -(100 * $50 * 0.005) = -$25.00 MUST be accrued
    assert Decimal(str(t_res["funding_carry_usd"])) == Decimal("-25.0")
    # 3. Target weight for exited coin is 0.0 and risk-reducing exit MUST liquidate it to 0
    assert "DROP41" not in t_res["target_weights"]
    assert "DROP41" not in t_res["positions_qty"]
    drop_fills = [f for f in t_res["fills"] if f["coin"] == "DROP41"]
    assert len(drop_fills) == 1
    assert drop_fills[0]["side"] == "sell"
    assert drop_fills[0]["delta_qty"] == pytest.approx(-100.0)
    assert drop_fills[0]["exec_px"] < 50.0  # no mid fills
    assert abs(t_res["equity_conservation_residual_usd"]) <= 1e-8


def test_finding9_live_overlay_preserves_archived_hours_and_midnight_boundary(tmp_path: Path) -> None:
    """Finding #9: Live funding/premium overlays MUST merge & dedup raw timestamps BEFORE daily
    aggregation (so a 1h live file never wipes a 24h archived day), AND midnight 00:00 UTC
    funding settles the day that just ended (`(ts - 1ns).floor('D')`, GROUND_TRUTH.md §2)."""
    root = tmp_path / "f9_root"
    d1_dir = root / "data" / "hl" / "d1"
    fund_arch_dir = root / "data" / "hl" / "funding_recent"
    fund_live_dir = root / "data" / "hl" / "live" / "funding"
    prem_arch_dir = root / "data" / "hl" / "premium_m"
    prem_live_dir = root / "data" / "hl" / "live" / "premium"
    for d in (d1_dir, fund_arch_dir, fund_live_dir, prem_arch_dir, prem_live_dir):
        d.mkdir(parents=True, exist_ok=True)

    days = pd.date_range("2026-06-09", periods=3, freq="D")  # 06-09, 06-10, 06-11
    pd.DataFrame(
        {
            "o": [100.0, 101.0, 102.0],
            "h": [102.0, 103.0, 104.0],
            "l": [99.0, 100.0, 101.0],
            "c": [101.0, 102.0, 103.0],
            "v": [1e6, 1e6, 1e6],
        },
        index=days,
    ).to_parquet(d1_dir / "BTC.parquet")

    # Archive funding:
    # - 2026-06-10 00:00:00 UTC = 0.007  (settles 2026-06-09 23:00 -> 00:00 => belongs to 2026-06-09!)
    # - 2026-06-10 01:00 .. 2026-06-11 00:00 (24 hours) = 0.001 each => sum 0.024 for 2026-06-10!
    d10 = pd.Timestamp("2026-06-10")
    arch_ts = [d10] + [d10 + pd.Timedelta(hours=h) for h in range(1, 25)]
    arch_rates = [0.007] + [0.001] * 24
    pd.DataFrame({"rate": arch_rates}, index=pd.DatetimeIndex(arch_ts)).to_parquet(
        fund_arch_dir / "BTC.parquet"
    )

    # Live funding overlay: ONLY 1 hour on 2026-06-10 12:00 UTC = 0.001
    pd.DataFrame(
        {"rate": [0.001]},
        index=pd.DatetimeIndex([d10 + pd.Timedelta(hours=12)]),
    ).to_parquet(fund_live_dir / "BTC.parquet")

    # Archive premium: 4 prints on 2026-06-10 all equal to 0.001
    arch_prem_ts = [d10 + pd.Timedelta(hours=h) for h in (0, 6, 12, 18)]
    pd.DataFrame({"p": [0.001, 0.001, 0.001, 0.001]}, index=pd.DatetimeIndex(arch_prem_ts)).to_parquet(
        prem_arch_dir / "BTC.parquet"
    )
    # Live premium overlay: ONLY 1 updated print at 2026-06-10 12:00 = 0.005
    # Merged mean across 4 timestamps = (0.001 + 0.001 + 0.005 + 0.001) / 4 = 0.002 (NOT 0.005!)
    pd.DataFrame(
        {"p": [0.005]},
        index=pd.DatetimeIndex([d10 + pd.Timedelta(hours=12)]),
    ).to_parquet(prem_live_dir / "BTC.parquet")

    snap = lpmr.load_real_hl_market_snapshot(root=root, as_of_utc="2026-06-12T00:00:00Z")
    assert snap.available is True
    # All 24 hours preserved (never dropped from 0.024 to 0.001!)
    assert snap.funding_sum["BTC"]["2026-06-10"] == pytest.approx(0.024, abs=1e-12)
    # Midnight 2026-06-10 00:00 UTC (0.007) assigned strictly to 2026-06-09!
    assert snap.funding_sum["BTC"]["2026-06-09"] == pytest.approx(0.007, abs=1e-12)
    # Live premium overlay merged raw timestamps before daily mean (0.002, never replaced with 0.005)
    assert snap.premium["BTC"]["2026-06-10"] == pytest.approx(0.002, abs=1e-12)

    # Verify live wins on exact duplicate timestamp correction (12:00 updated 0.001 -> 0.002 => sum 0.025)
    # Also mix microsecond-unit timestamp index to confirm resolution-independent dedup & (ts - 1ns)
    live_idx_us = pd.DatetimeIndex([d10 + pd.Timedelta(hours=12)]).as_unit("us")
    pd.DataFrame({"rate": [0.002]}, index=live_idx_us).to_parquet(fund_live_dir / "BTC.parquet")
    snap_corr = lpmr.load_real_hl_market_snapshot(root=root, as_of_utc="2026-06-12T00:00:00Z")
    assert snap_corr.funding_sum["BTC"]["2026-06-10"] == pytest.approx(0.025, abs=1e-12)


def test_finding10_journal_first_commit_summary_failure_and_checkpoint_reconciliation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding #10: Journal is the single authoritative commit record:
      (a) fsync failure after bytes hit journal truncates back cleanly; neither journal nor checkpoint advances;
      (b) summary write failure MUST NOT roll back committed in-memory state, journal, or checkpoint;
      (c) crash between journal commit and checkpoint write reconciles checkpoint cleanly on reload."""
    market = _make_synthetic_market(n_days=16, seed=910)
    snap = lpmr.load_real_hl_market_snapshot(
        synthetic_bars=market, as_of_utc="2026-06-01T00:00:00Z"
    )
    sdir = tmp_path / "f10_state"
    runner = lpmr.LivePaperMarathonRunner(state_dir=sdir, live=False)
    for i in range(8):
        runner.process_bar(snap, bar_idx=i, as_of_utc="2026-06-01T00:00:00Z", live=False)

    # --- (a) Inject os.fsync failure AFTER bytes have been written to marathon_journal.jsonl ---
    pre_ticks = runner.tick_count
    pre_hash = runner.last_journal_hash
    pre_journal_size = (sdir / lpmr.JOURNAL_FILENAME).stat().st_size
    real_fsync = lpmr.os.fsync
    fsync_failed_once = {"hit": False}

    def _fail_first_journal_fsync(fd: int) -> None:
        if not fsync_failed_once["hit"]:
            fsync_failed_once["hit"] = True
            raise OSError("simulated fsync crash after journal bytes written")
        real_fsync(fd)

    monkeypatch.setattr(lpmr.os, "fsync", _fail_first_journal_fsync)
    with pytest.raises(OSError, match="simulated fsync crash"):
        runner.process_bar(snap, bar_idx=8, as_of_utc="2026-06-01T00:00:00Z", live=False)
    monkeypatch.undo()

    assert runner.tick_count == pre_ticks
    assert runner.last_journal_hash == pre_hash
    assert (sdir / lpmr.JOURNAL_FILENAME).stat().st_size == pre_journal_size
    chain_a = lpmr.verify_marathon_journal(sdir)
    assert chain_a["valid"] is True
    assert chain_a["entries"] == pre_ticks
    assert chain_a["state_head_matches"] is True

    # --- (b) Inject failure on marathon_summary.json write: committed state MUST stay intact! ---
    real_write_durable = lpmr.fsutil.write_durable

    def _fail_summary_write(path: Any, data: Any, *args: Any, **kwargs: Any) -> None:
        if Path(path).name == lpmr.SUMMARY_FILENAME:
            raise OSError("simulated summary write failure")
        return real_write_durable(path, data, *args, **kwargs)

    monkeypatch.setattr(lpmr.fsutil, "write_durable", _fail_summary_write)
    with pytest.raises(OSError, match="simulated summary write failure"):
        runner.process_bar(snap, bar_idx=8, as_of_utc="2026-06-01T00:00:00Z", live=False)
    monkeypatch.undo()

    # In-memory state, journal, and checkpoint MUST all reflect the committed tick!
    assert runner.tick_count == pre_ticks + 1
    assert runner.last_bar_date == snap.dates[8]
    assert runner.last_journal_hash != pre_hash
    chain_b = lpmr.verify_marathon_journal(sdir)
    assert chain_b["valid"] is True
    assert chain_b["entries"] == pre_ticks + 1
    assert chain_b["state_head_matches"] is True
    assert chain_b["head_hash"] == runner.last_journal_hash

    # load_marathon_summary regenerates fresh summary even though marathon_summary.json lagged
    regen_summary = lpmr.load_marathon_summary(sdir)
    assert regen_summary["tick_count"] == pre_ticks + 1
    assert regen_summary["last_bar_date"] == snap.dates[8]

    # Next tick succeeds seamlessly on the same runner
    rec_next = runner.process_bar(snap, bar_idx=9, as_of_utc="2026-06-01T00:00:00Z", live=False)
    assert rec_next["seq"] == pre_ticks + 2

    # --- (c) Inject failure on marathon_state.json AFTER journal commit -> reload reconciles! ---
    def _fail_state_write(path: Any, data: Any, *args: Any, **kwargs: Any) -> None:
        if Path(path).name == lpmr.STATE_FILENAME:
            raise OSError("simulated crash before checkpoint write")
        return real_write_durable(path, data, *args, **kwargs)

    monkeypatch.setattr(lpmr.fsutil, "write_durable", _fail_state_write)
    with pytest.raises(OSError, match="simulated crash before checkpoint write"):
        runner.process_bar(snap, bar_idx=10, as_of_utc="2026-06-01T00:00:00Z", live=False)
    monkeypatch.undo()

    expected_nav_35v = runner._books["prime_35v_prop"].nav_usd
    expected_hash = runner.last_journal_hash
    # Before reload, state checkpoint lagged behind authoritative journal tail
    pre_reload_chain = lpmr.verify_marathon_journal(sdir)
    assert pre_reload_chain["entries"] == pre_ticks + 3
    assert pre_reload_chain["state_head_matches"] is False

    # Reloading reconciles marathon_state.json automatically from the authoritative journal!
    reloaded = lpmr.LivePaperMarathonRunner(state_dir=sdir, live=False)
    assert reloaded.tick_count == pre_ticks + 3
    assert reloaded.last_journal_hash == expected_hash
    assert reloaded._books["prime_35v_prop"].nav_usd == expected_nav_35v
    post_reload_chain = lpmr.verify_marathon_journal(sdir)
    assert post_reload_chain["valid"] is True
    assert post_reload_chain["state_head_matches"] is True


def test_finding21_symlink_and_reparse_point_traversal_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding #21: `_assert_contained_regular_path` MUST reject symlinks, Windows NTFS reparse
    points/junctions, outside containment traversal, and `state/mainnet` on EVERY child artifact,
    backup, parquet, and hl_shadow metadata path."""
    base = tmp_path / "contained_base"
    base.mkdir()
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("do not touch", encoding="utf-8")

    # 1. Path traversal outside base_dir refused
    with pytest.raises(PermissionError):
        lpmr._assert_contained_regular_path(base, base / ".." / "outside_secret.txt")
    with pytest.raises(PermissionError):
        lpmr._assert_contained_regular_path(base, outside)
    with pytest.raises(PermissionError):
        lpmr._assert_contained_regular_path(base, base / "state" / "mainnet" / "bad.json")

    # 2. Simulated NTFS reparse point on child journal file refused by runner & verifier
    sdir = tmp_path / "f21_state"
    sdir.mkdir()
    jpath = sdir / lpmr.JOURNAL_FILENAME
    jpath.write_text("", encoding="utf-8")

    real_lstat = lpmr.os.lstat
    reparse_flag = getattr(lpmr.stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

    class _FakeReparseStat:
        def __init__(self, real_st: Any) -> None:
            self.st_mode = real_st.st_mode
            self.st_file_attributes = getattr(real_st, "st_file_attributes", 0) | reparse_flag

    def _lstat_reparse_journal(path: Any, *args: Any, **kwargs: Any) -> Any:
        st = real_lstat(path, *args, **kwargs)
        if Path(path).name == lpmr.JOURNAL_FILENAME:
            return _FakeReparseStat(st)
        return st

    monkeypatch.setattr(lpmr.os, "lstat", _lstat_reparse_journal)
    with pytest.raises(PermissionError, match="symlink|reparse"):
        lpmr.verify_marathon_journal(sdir)
    with pytest.raises(PermissionError, match="symlink|reparse"):
        lpmr.LivePaperMarathonRunner(state_dir=sdir, live=False)
    monkeypatch.undo()

    # 3. Simulated symlink on .bak file refused on state reload / summary load
    bak_path = sdir / (lpmr.STATE_FILENAME + lpmr.fsutil.BAK)
    bak_path.write_text("{}", encoding="utf-8")
    real_is_symlink = Path.is_symlink

    def _fake_bak_symlink(self_p: Path) -> bool:
        if self_p.name == bak_path.name:
            return True
        return real_is_symlink(self_p)

    monkeypatch.setattr(Path, "is_symlink", _fake_bak_symlink)
    with pytest.raises(PermissionError, match="symlink|reparse"):
        lpmr.LivePaperMarathonRunner(state_dir=sdir, live=False)
    monkeypatch.undo()

    # 4. Parquet & hl_shadow metadata symlink/reparse traversal refused
    pq_root = tmp_path / "f21_pq_root"
    d1_dir = pq_root / "data" / "hl" / "d1"
    shadow_dir = pq_root / "state" / "fund" / "hl_shadow"
    d1_dir.mkdir(parents=True)
    shadow_dir.mkdir(parents=True)
    pd.DataFrame(
        {"o": [100.0], "h": [101.0], "l": [99.0], "c": [100.5], "v": [1e6]},
        index=pd.date_range("2026-06-01", periods=1, freq="D"),
    ).to_parquet(d1_dir / "BTC.parquet")
    (shadow_dir / "hl_core_targets.json").write_text('{"as_of":"2026-06-01"}', encoding="utf-8")

    def _fake_parquet_symlink(self_p: Path) -> bool:
        if self_p.name == "BTC.parquet":
            return True
        return real_is_symlink(self_p)

    monkeypatch.setattr(Path, "is_symlink", _fake_parquet_symlink)
    with pytest.raises(PermissionError, match="symlink|reparse"):
        lpmr.load_real_hl_market_snapshot(root=pq_root, as_of_utc="2026-06-10T00:00:00Z")
    monkeypatch.undo()

    def _fake_shadow_symlink(self_p: Path) -> bool:
        if self_p.name == "hl_core_targets.json":
            return True
        return real_is_symlink(self_p)

    monkeypatch.setattr(Path, "is_symlink", _fake_shadow_symlink)
    with pytest.raises(PermissionError, match="symlink|reparse"):
        lpmr.load_real_hl_market_snapshot(root=pq_root, as_of_utc="2026-06-10T00:00:00Z")
    monkeypatch.undo()

    # 5. Real OS directory junction (Windows) or symlink (POSIX) pointing outside root refused
    ext_dir = tmp_path / "external_dir"
    ext_dir.mkdir()
    pd.DataFrame(
        {"o": [100.0], "h": [101.0], "l": [99.0], "c": [100.5], "v": [1e6]},
        index=pd.date_range("2026-06-01", periods=1, freq="D"),
    ).to_parquet(ext_dir / "BTC.parquet")

    j_root = tmp_path / "f21_junction_root"
    (j_root / "data" / "hl").mkdir(parents=True)
    link_d1 = j_root / "data" / "hl" / "d1"
    created_real_link = False
    if lpmr.os.name == "nt":
        try:
            import _winapi  # noqa: PLC0415

            _winapi.CreateJunction(str(ext_dir), str(link_d1))
            created_real_link = True
        except (ImportError, OSError, AttributeError):
            created_real_link = False
    else:
        try:
            link_d1.symlink_to(ext_dir, target_is_directory=True)
            created_real_link = True
        except OSError:
            created_real_link = False

    if created_real_link:
        with pytest.raises(PermissionError):
            lpmr.load_real_hl_market_snapshot(root=j_root, as_of_utc="2026-06-10T00:00:00Z")
        try:
            link_d1.rmdir()
        except OSError:
            link_d1.unlink(missing_ok=True)


def test_finding22_adv_participation_cap_partial_fills_and_carry_forward(tmp_path: Path) -> None:
    """Finding #22: Oversized order against thin ADV MUST partially fill up to
    `max_participation_rate * ADV`, record `partial_fills_count` and `unfilled_notional_usd`,
    and carry the remaining unfilled delta cleanly into subsequent bars."""
    cfg = lpmr.MarathonExecutionConfig(max_participation_rate=0.05, live=False)
    assert cfg.to_dict()["max_participation_rate"] == pytest.approx(0.05)

    tier = lpmr.MarathonTierSpec(
        tier_id="thin_adv_tier",
        label="Thin ADV Participation Cap Tier",
        initial_equity_usd=Decimal("200000.00"),
        target_vol_ann=0.35,
        min_vol_ann=0.35,
        max_vol_ann=0.35,
        max_gross=2.0,
        per_coin_cap=0.10,  # 10% of $200k = $20,000 target notional
        dd_brake_start=-0.15,
        dd_halt=-0.28,
    )
    runner = lpmr.LivePaperMarathonRunner(
        state_dir=tmp_path / "f22_state",
        tiers=(tier,),
        exec_config=cfg,
        live=False,
    )
    book = runner._books[tier.tier_id]

    # THIN trades at $100 with $100,000 ADV -> 5% participation cap = $5,000 (50 units/bar)
    # Target weight 0.07 * $200,000 = $14,000 (140 units) -> requires 3 bars: 50 + 50 + ~40 units!
    snap = lpmr.load_real_hl_market_snapshot(
        synthetic_bars={
            "THIN": [
                {"date": "2026-06-01", "o": 100, "h": 100, "l": 100, "c": 100, "v": 1000.0},
                {"date": "2026-06-02", "o": 100, "h": 100, "l": 100, "c": 100, "v": 1000.0},
                {"date": "2026-06-03", "o": 100, "h": 100, "l": 100, "c": 100, "v": 1000.0},
            ]
        },
        as_of_utc="2026-06-10T00:00:00Z",
    )
    # unit_vol_weights["THIN"] * target_vol_ann(0.35) = 0.07 -> $14,000 target notional
    dummy_signals = {
        "active_coins": ("THIN",),
        "all_bar_coins": ("THIN",),
        "large_cap_coins": (),
        "coin_vols_daily": {"THIN": 0.02},
        "all_coin_vols_daily": {"THIN": 0.02},
        "coin_adv_usd": {"THIN": 100_000.0},
        "all_coin_adv_usd": {"THIN": 100_000.0},
        "unit_vol_weights": {"THIN": 0.20},  # 0.20 * 0.35 = 0.07 target weight
        "regime_signals": {"mkt_vol_short_ann": 0.35},
        "pre_net_gross": 0.07,
        "post_net_gross": 0.07,
        "netting_efficiency_pct": 0.0,
    }

    # Bar 1: capped at 50 units ($5,000), leaving 90 units ($9,000) unfilled
    r1 = runner._step_single_tier(book, snap, "2026-06-01", dummy_signals)
    assert r1["partial_fills_count"] == 1
    assert r1["unfilled_notional_usd"] == pytest.approx(9000.0, rel=1e-4)
    assert r1["fills"][0]["partial_fill"] is True
    assert r1["fills"][0]["delta_qty"] == pytest.approx(50.0, abs=1e-6)
    assert r1["fills"][0]["requested_delta_qty"] == pytest.approx(140.0, abs=1e-6)
    assert r1["positions_qty"]["THIN"] == pytest.approx(50.0, abs=1e-6)
    assert abs(r1["equity_conservation_residual_usd"]) <= 1e-8

    # Bar 2: carries remainder forward, fills next 50 units -> cumulative 100 units
    r2 = runner._step_single_tier(book, snap, "2026-06-02", dummy_signals)
    assert r2["partial_fills_count"] == 1
    assert r2["unfilled_notional_usd"] > 3900.0
    assert r2["fills"][0]["partial_fill"] is True
    assert r2["fills"][0]["delta_qty"] == pytest.approx(50.0, abs=1e-6)
    assert r2["positions_qty"]["THIN"] == pytest.approx(100.0, abs=1e-6)
    assert abs(r2["equity_conservation_residual_usd"]) <= 1e-8

    # Bar 3: remaining delta (~39.9 units <= 50 cap) fills completely with 0 partial fills!
    r3 = runner._step_single_tier(book, snap, "2026-06-03", dummy_signals)
    assert r3["partial_fills_count"] == 0
    assert r3["unfilled_notional_usd"] == 0.0
    assert r3["fills"][0]["partial_fill"] is False
    assert r3["positions_qty"]["THIN"] > 139.0
    assert abs(r3["equity_conservation_residual_usd"]) <= 1e-8
    assert book.partial_fills_count == 2
    assert book.cum_unfilled_notional_usd > Decimal("12000")


def test_regression_finding_m1_missing_daily_candle_still_books_funding_or_flags_provisional(
    tmp_path: Path,
) -> None:
    """Audit A Finding M1: When a held coin is missing its daily OHLCV candle on bar `t`
    yet has a known funding settlement:
      (a) With a last known mark ($100), funding MUST be booked on the 100-unit long
          (-$50.00 at +0.5% rate), NAV MUST update (-$50.00), exact Decimal conservation
          MUST hold (residual == 0), and `nav_provisional` MUST be flagged True;
      (b) With NO mark at all, an explicit unresolved funding settlement MUST be recorded
          and `nav_provisional = True` MUST persist across journal reload."""
    # --- Case A: 100-unit holding with last known mark $100, missing daily candle on bar t, +0.5% funding ---
    tier = lpmr.DEFAULT_MARATHON_TIERS_BY_ID["prime_35v_prop"]
    sdir_a = tmp_path / "m1_fallback_mark"
    runner_a = lpmr.LivePaperMarathonRunner(state_dir=sdir_a, tiers=(tier,), live=False)
    book_a = runner_a._books[tier.tier_id]
    book_a.positions_qty = {"GAPCOIN": Decimal("100")}
    book_a.last_prices = {"GAPCOIN": Decimal("100.00000000")}

    # Snapshot has a valid bar for BTC on 2026-06-05, NO OHLCV candle for GAPCOIN on 2026-06-05,
    # and a known +0.5% (+0.005) funding settlement for GAPCOIN on 2026-06-05!
    snap_gap = lpmr.HLMarketSnapshot(
        dates=("2026-06-05",),
        coins=("BTC", "GAPCOIN"),
        ohlcv={
            "BTC": {"2026-06-05": {"o": 85000.0, "h": 86000.0, "l": 84000.0, "c": 85000.0, "v": 1e5}},
            "GAPCOIN": {},  # missing daily candle on 2026-06-05!
        },
        funding_sum={
            "BTC": {"2026-06-05": 0.0},
            "GAPCOIN": {"2026-06-05": 0.005},  # +0.5% funding settlement!
        },
        funding_hourly_mean={
            "BTC": {"2026-06-05": 0.0},
            "GAPCOIN": {"2026-06-05": 0.005 / 24.0},
        },
        premium={"BTC": {}, "GAPCOIN": {}},
        available=True,
        data_source="synthetic_prebuilt",
    )

    rec_a = runner_a.process_bar(snap_gap, bar_idx=0, as_of_utc="2026-06-10T00:00:00Z", live=False)
    t_a = rec_a["tiers"][tier.tier_id]

    # Funding MUST NOT be dropped: -(100 * $100 * 0.005) = -$50.00 booked accurately!
    assert Decimal(str(t_a["funding_carry_usd"])) == Decimal("-50.0")
    assert Decimal(str(t_a["price_alpha_usd"])) == Decimal("0.0")
    assert Decimal(t_a["end_nav_usd_dec"]) == Decimal("199950.00000000")
    assert t_a["positions_qty"]["GAPCOIN"] == pytest.approx(100.0)
    assert abs(t_a["equity_conservation_residual_usd"]) <= 1e-8
    assert t_a["nav_provisional"] is True
    assert "GAPCOIN" in t_a["missing_candle_held_coins"]
    assert len(t_a["provisional_funding_settlements"]) == 1
    assert t_a["provisional_funding_settlements"][0]["coin"] == "GAPCOIN"
    assert t_a["provisional_funding_settlements"][0]["mark_source"] == "last_known_mark"
    assert t_a["provisional_funding_settlements"][0]["funding_usd"] == pytest.approx(-50.0)

    # Verify persistence, hash chain, summary metrics, and reload continuity
    chain_a = lpmr.verify_marathon_journal(sdir_a)
    assert chain_a["valid"] is True
    summary_a = lpmr.load_marathon_summary(sdir_a)
    assert summary_a["tiers"][tier.tier_id]["equity_conservation_ok"] is True
    assert summary_a["tiers"][tier.tier_id]["nav_provisional"] is True
    assert summary_a["tiers"][tier.tier_id]["cum_funding_carry_usd"] == pytest.approx(-50.0)

    # --- Case B: Held coin missing daily candle AND missing ANY last known mark ---
    sdir_b = tmp_path / "m1_no_mark_unresolved"
    runner_b = lpmr.LivePaperMarathonRunner(state_dir=sdir_b, tiers=(tier,), live=False)
    book_b = runner_b._books[tier.tier_id]
    book_b.positions_qty = {"GAPCOIN": Decimal("100")}
    book_b.last_prices = {}  # no mark price exists at all!

    rec_b = runner_b.process_bar(snap_gap, bar_idx=0, as_of_utc="2026-06-10T00:00:00Z", live=False)
    t_b = rec_b["tiers"][tier.tier_id]
    assert t_b["nav_provisional"] is True
    assert len(t_b["unresolved_funding_settlements"]) == 1
    assert t_b["unresolved_funding_settlements"][0]["coin"] == "GAPCOIN"
    assert t_b["unresolved_funding_settlements"][0]["funding_rate"] == pytest.approx(0.005)
    assert t_b["unresolved_funding_settlements"][0]["qty"] == pytest.approx(100.0)
    assert abs(t_b["equity_conservation_residual_usd"]) <= 1e-8

    # Unresolved funding settlement & nav_provisional=True MUST survive reload from disk!
    reloaded_b = lpmr.LivePaperMarathonRunner(state_dir=sdir_b, tiers=(tier,), live=False)
    assert reloaded_b._books[tier.tier_id].nav_provisional is True
    assert len(reloaded_b._books[tier.tier_id].unresolved_funding_settlements) == 1
    summary_b = reloaded_b.build_summary()
    assert summary_b["tiers"][tier.tier_id]["nav_provisional"] is True
    assert summary_b["tiers"][tier.tier_id]["unresolved_funding_settlements_count"] == 1


def test_audit_a2_m1_max_bars_trim_preserves_funding_for_held_coin_without_retained_candle(
    tmp_path: Path,
) -> None:
    """Audit A2 Finding M1: Trimming snapshots via `max_bars=1` MUST preserve
    `funding_sum` and `funding_hourly_mean` on retained dates even when a held coin
    has only a prior-day (June 4) candle and NO candle on the retained date (June 5),
    while BTC has a June 5 candle — ensuring `-$50.00` funding still settles accurately
    across synthetic dict, `_filter_snapshot_as_of`, AND real parquet disk loaders."""
    tier = lpmr.DEFAULT_MARATHON_TIERS_BY_ID["prime_35v_prop"]

    def _assert_funding_settles(snap: lpmr.HLMarketSnapshot, label: str) -> None:
        assert snap.available is True, label
        assert snap.dates == ("2026-06-05",), label
        assert "BTC" in snap.ohlcv and "2026-06-05" in snap.ohlcv["BTC"], label
        assert "GAPCOIN" not in snap.ohlcv, label
        assert "GAPCOIN" in snap.funding_sum, label
        assert snap.funding_sum["GAPCOIN"]["2026-06-05"] == pytest.approx(0.005, rel=1e-9), label
        assert snap.funding_hourly_mean["GAPCOIN"]["2026-06-05"] == pytest.approx(0.005 / 24.0, rel=1e-9), label

        runner = lpmr.LivePaperMarathonRunner(state_dir=tmp_path / f"state_{label}", tiers=(tier,), live=False)
        book = runner._books[tier.tier_id]
        book.positions_qty = {"GAPCOIN": Decimal("100")}
        book.last_prices = {"GAPCOIN": Decimal("100.00000000")}

        rec = runner.process_bar(snap, bar_idx=0, as_of_utc="2026-06-10T00:00:00Z", live=False)
        t_rec = rec["tiers"][tier.tier_id]
        assert Decimal(str(t_rec["funding_carry_usd"])) == Decimal("-50.0"), label
        assert Decimal(t_rec["end_nav_usd_dec"]) == Decimal("199950.00000000"), label
        assert abs(t_rec["equity_conservation_residual_usd"]) <= 1e-8, label
        assert t_rec["nav_provisional"] is True, label

    # 1. Synthetic dict loader with max_bars=1
    snap_dict = lpmr.load_real_hl_market_snapshot(
        synthetic_bars={
            "bars": {
                "BTC": [
                    {"date": "2026-06-04", "o": 84000, "h": 85000, "l": 83000, "c": 84500, "v": 1e5},
                    {"date": "2026-06-05", "o": 84500, "h": 86000, "l": 84000, "c": 85000, "v": 1e5},
                ],
                "GAPCOIN": [
                    {"date": "2026-06-04", "o": 100, "h": 101, "l": 99, "c": 100, "v": 1e4},
                ],
            },
            "funding": {
                "BTC": {"2026-06-04": 0.0, "2026-06-05": 0.0},
                "GAPCOIN": {"2026-06-04": 0.0, "2026-06-05": 0.005},
            },
        },
        max_bars=1,
        as_of_utc="2026-06-10T00:00:00Z",
    )
    _assert_funding_settles(snap_dict, "synthetic_dict_max_bars_1")

    # 2. Prebuilt HLMarketSnapshot trimmed via _filter_snapshot_as_of(..., max_bars=1)
    full_snap = lpmr.HLMarketSnapshot(
        dates=("2026-06-04", "2026-06-05"),
        coins=("BTC", "GAPCOIN"),
        ohlcv={
            "BTC": {
                "2026-06-04": {"o": 84000.0, "h": 85000.0, "l": 83000.0, "c": 84500.0, "v": 1e5},
                "2026-06-05": {"o": 84500.0, "h": 86000.0, "l": 84000.0, "c": 85000.0, "v": 1e5},
            },
            "GAPCOIN": {
                "2026-06-04": {"o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0, "v": 1e4},
            },
        },
        funding_sum={
            "BTC": {"2026-06-04": 0.0, "2026-06-05": 0.0},
            "GAPCOIN": {"2026-06-04": 0.0, "2026-06-05": 0.005},
        },
        funding_hourly_mean={
            "BTC": {"2026-06-04": 0.0, "2026-06-05": 0.0},
            "GAPCOIN": {"2026-06-04": 0.0, "2026-06-05": 0.005 / 24.0},
        },
        premium={"BTC": {}, "GAPCOIN": {}},
        available=True,
        data_source="synthetic_prebuilt",
    )
    snap_filtered = lpmr.load_real_hl_market_snapshot(
        synthetic_bars=full_snap,
        max_bars=1,
        as_of_utc="2026-06-10T00:00:00Z",
    )
    _assert_funding_settles(snap_filtered, "filter_snapshot_max_bars_1")

    # 3. Real parquet on-disk loader with max_bars=1 (exercises load_real_hl_market_snapshot:1643 directly!)
    pd = pytest.importorskip("pandas")
    pq_root = tmp_path / "parquet_m1_root"
    d1_dir = pq_root / "data" / "hl" / "d1"
    fund_dir = pq_root / "data" / "hl" / "funding_recent"
    d1_dir.mkdir(parents=True, exist_ok=True)
    fund_dir.mkdir(parents=True, exist_ok=True)

    pd.DataFrame(
        {
            "o": [84000.0, 84500.0],
            "h": [85000.0, 86000.0],
            "l": [83000.0, 84000.0],
            "c": [84500.0, 85000.0],
            "v": [1e5, 1e5],
        },
        index=pd.DatetimeIndex(["2026-06-04T00:00:00Z", "2026-06-05T00:00:00Z"]),
    ).to_parquet(d1_dir / "BTC.parquet")
    pd.DataFrame(
        {"o": [100.0], "h": [101.0], "l": [99.0], "c": [100.0], "v": [1e4]},
        index=pd.DatetimeIndex(["2026-06-04T00:00:00Z"]),
    ).to_parquet(d1_dir / "GAPCOIN.parquet")
    # 24 hourly settlements across 2026-06-05 summing to +0.005 (+0.5%)
    june5_hours = pd.date_range("2026-06-05T01:00:00Z", periods=24, freq="1h")
    pd.DataFrame({"rate": [0.005 / 24.0] * 24}, index=june5_hours).to_parquet(fund_dir / "GAPCOIN.parquet")

    snap_parquet = lpmr.load_real_hl_market_snapshot(
        root=pq_root,
        max_bars=1,
        as_of_utc="2026-06-10T00:00:00Z",
        include_hl_shadow=False,
    )
    _assert_funding_settles(snap_parquet, "parquet_loader_max_bars_1")


def test_audit_a3_m1_parquet_loader_discovers_funding_only_coins_outside_entry_universe(tmp_path: Path) -> None:
    """Audit A3 M1: Funding-only coins (no d1 candle file) MUST settle held funding while staying out of entry universe."""
    pd = pytest.importorskip("pandas")
    pq_root = tmp_path / "parquet_a3_m1_root"
    d1_dir = pq_root / "data" / "hl" / "d1"
    fund_dir = pq_root / "data" / "hl" / "funding_recent"
    d1_dir.mkdir(parents=True, exist_ok=True)
    fund_dir.mkdir(parents=True, exist_ok=True)

    pd.DataFrame(
        {
            "o": [84500.0],
            "h": [86000.0],
            "l": [84000.0],
            "c": [85000.0],
            "v": [1e5],
        },
        index=pd.DatetimeIndex(["2026-06-05T00:00:00Z"]),
    ).to_parquet(d1_dir / "BTC.parquet")
    # Held coin FUNDONLY has ONLY a funding file (+0.005 sum across 2026-06-05) and NO d1 candle!
    june5_hours = pd.date_range("2026-06-05T01:00:00Z", periods=24, freq="1h")
    pd.DataFrame({"rate": [0.005 / 24.0] * 24}, index=june5_hours).to_parquet(fund_dir / "FUNDONLY.parquet")

    snap = lpmr.load_real_hl_market_snapshot(
        root=pq_root,
        as_of_utc="2026-06-10T00:00:00Z",
        include_hl_shadow=False,
    )
    assert snap.available is True
    assert snap.coins == ("BTC",)
    assert "FUNDONLY" not in snap.ohlcv
    assert "FUNDONLY" in snap.funding_sum
    assert snap.funding_sum["FUNDONLY"]["2026-06-05"] == pytest.approx(0.005, abs=1e-9)

    # Holding a $10,000 long in FUNDONLY (100 units @ $100) MUST book -$50.00 funding on 2026-06-05!
    tier = lpmr.DEFAULT_MARATHON_TIERS_BY_ID["prime_35v_prop"]
    runner = lpmr.LivePaperMarathonRunner(state_dir=tmp_path / "state_a3_m1", tiers=(tier,), live=False)
    book = runner._books[tier.tier_id]
    book.positions_qty = {"FUNDONLY": Decimal("100")}
    book.last_prices = {"FUNDONLY": Decimal("100.00000000")}
    rec = runner.process_bar(snap, bar_idx=0, as_of_utc="2026-06-10T00:00:00Z", live=False)
    t_rec = rec["tiers"][tier.tier_id]
    assert Decimal(str(t_rec["funding_carry_usd"])) == Decimal("-50.0")
    assert Decimal(t_rec["end_nav_usd_dec"]) == Decimal("199950.00000000")
    assert abs(t_rec["equity_conservation_residual_usd"]) <= 1e-8
    assert t_rec["nav_provisional"] is True

    # Audit A4 M1: Explicit entry-universe restriction `coins=["BTC"]` MUST STILL preserve funding
    # for held funding-only coin FUNDONLY while keeping `snap_filtered.coins == ("BTC",)`!
    snap_restricted = lpmr.load_real_hl_market_snapshot(
        root=pq_root,
        coins=["BTC"],
        held_coins=["FUNDONLY"],
        as_of_utc="2026-06-10T00:00:00Z",
        include_hl_shadow=False,
    )
    assert snap_restricted.coins == ("BTC",)
    assert "FUNDONLY" not in snap_restricted.ohlcv
    assert "FUNDONLY" in snap_restricted.funding_sum

    snap_restricted_no_hint = lpmr.load_real_hl_market_snapshot(
        root=pq_root,
        coins=["BTC"],
        as_of_utc="2026-06-10T00:00:00Z",
        include_hl_shadow=False,
    )
    assert snap_restricted_no_hint.coins == ("BTC",)
    assert "FUNDONLY" not in snap_restricted_no_hint.ohlcv
    assert "FUNDONLY" in snap_restricted_no_hint.funding_sum

    runner2 = lpmr.LivePaperMarathonRunner(state_dir=tmp_path / "state_a4_m1", tiers=(tier,), live=False)
    runner2._books[tier.tier_id].positions_qty = {"FUNDONLY": Decimal("100")}
    runner2._books[tier.tier_id].last_prices = {"FUNDONLY": Decimal("100.00000000")}
    rec2 = runner2.process_bar(snap_restricted_no_hint, bar_idx=0, as_of_utc="2026-06-10T00:00:00Z", live=False)
    assert Decimal(str(rec2["tiers"][tier.tier_id]["funding_carry_usd"])) == Decimal("-50.0")
