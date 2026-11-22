"""Offline deterministic test suite for APEX's 9-gate Alpha-Factory & Strategy Graveyard.

Proves:
1. Cheating lookahead signals (`close.shift(-1)`, full-sample z-score, centered rolling) are
   immediately caught by Gate 1 (`lookahead_invariance`) and sent to `GRAVEYARD` with zero false passes.
2. Pure-noise overfit grid-search signals (`n_trials=500`) are rejected by Gates 4–5 (CPCV/PBO & DSR).
3. Fragile fee-sensitive / high-turnover and latency-fragile 1-bar impulse signals are caught by Gates 2–3.
4. Single-regime / single-outlier-week PnL concentration fails Gate 6 unless explicitly verified as a
   `is_tail_hedge=True` crash-earning sleeve; redundant beta fails Gate 7; cliff-fit params fail Gate 8.
5. A genuinely causal, low-turnover, regime-balanced, orthogonal, parameter-stable synthetic alpha
   survives ALL 9 gates and receives `PROMOTE_TO_PAPER` with a deterministic SHA-256 certificate hash.
6. Batch screening honestly accumulates `n_trials` across all candidates (including graveyard rejects),
   persists a tamper-evident hash-chained JSONL ledger in `tmp_path`, resumes without trial-count amnesia,
   and detects any post-hoc tampering.
7. AST static check: zero network, zero exchange signing, zero edits to `apex/trials.py`.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import sys
from pathlib import Path
from typing import Dict, Tuple

import numpy as np
import pandas as pd
import pytest

import apex.trials as apex_trials

REPO_ROOT = Path(__file__).resolve().parents[1]
ALPHA_FACTORY_PATH = REPO_ROOT / "apex" / "research" / "alpha_factory.py"


def _load_alpha_factory():
    try:
        from apex.research import alpha_factory as mod  # type: ignore[import-not-found]
        return mod
    except ImportError:
        mod_name = "apex_research_alpha_factory"
        if mod_name in sys.modules:
            return sys.modules[mod_name]
        spec = importlib.util.spec_from_file_location(mod_name, ALPHA_FACTORY_PATH)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        return mod


af = _load_alpha_factory()


# --------------------------------------------------------------------------- Deterministic Synthetic Market Fixture
def _build_multi_regime_market(
    n_bars: int = 1095,
    seed: int = 20261122,
) -> Tuple[pd.DataFrame, Dict[str, np.ndarray]]:
    """Generate a 3-year naive-UTC daily market with all 4 regimes plus strictly causal alpha driver.

    Regimes cycled cleanly across the 1095 bars:
      - Calm-Bull: low vol, steady positive drift
      - Trend-Vol: elevated vol, strong directional moves
      - Crash-Stress: sharp drawdowns & high volatility
      - Chop/Mean-Revert: range-bound sideways oscillation

    `causal_driver` is a persistent slow structural flow factor computed strictly BEFORE bar t+1's
    return is realized; bar t+1's return equals market_regime_return + alpha_beta * causal_driver[t] + noise.
    Because `causal_driver` has AR(1) persistence phi=0.92 and symmetric zero mean, it is:
      - 100% strictly causal (available at bar t close)
      - Low turnover and persistent across +1, +2, +5 bar delays
      - Active across ALL 4 regimes
      - Orthogonal to buy-and-hold and existing portfolio sleeves
    """
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2023-01-01", periods=n_bars, freq="1D")  # naive UTC per GROUND_TRUTH.md §2

    # Persistent zero-mean causal driver (AR(1), phi=0.92)
    driver = np.zeros(n_bars, dtype=float)
    for t in range(1, n_bars):
        driver[t] = 0.92 * driver[t - 1] + rng.normal(0.0, 0.39)
    driver = driver / (np.std(driver) + 1e-12)

    # One-bar non-persistent impulse feature (strictly causal at t, predicts ONLY t+1 with zero persistence)
    impulse = rng.normal(0.0, 1.0, size=n_bars)

    # Four distinct repeating regime blocks so every quarter covers all 4 regimes
    regime_drift = np.zeros(n_bars, dtype=float)
    regime_vol = np.zeros(n_bars, dtype=float)
    for t in range(n_bars):
        phase = (t % 180)
        if phase < 55:  # Calm-Bull
            regime_drift[t] = 0.0020
            regime_vol[t] = 0.0070
        elif phase < 105:  # Trend-Vol (alternating strong up/down trends)
            direction = 1.0 if ((t // 180) % 2 == 0) else -1.0
            regime_drift[t] = 0.0038 * direction
            regime_vol[t] = 0.0170
        elif phase < 130:  # Crash-Stress
            regime_drift[t] = -0.0095
            regime_vol[t] = 0.0250
        else:  # Chop / Mean-Revert
            regime_drift[t] = 0.0012 * np.sin(2.0 * np.pi * (phase - 130) / 8.0)
            regime_vol[t] = 0.0095

    # Realize asset returns strictly causally: return at t uses driver[t-1] and impulse[t-1]
    noise = rng.normal(0.0, 1.0, size=n_bars)
    asset_ret = np.zeros(n_bars, dtype=float)
    for t in range(1, n_bars):
        r_t = (
            regime_drift[t]
            + regime_vol[t] * noise[t]
            + 0.0075 * np.tanh(driver[t - 1])
            + 0.0045 * np.sign(impulse[t - 1])
        )
        asset_ret[t] = float(np.clip(r_t, -0.35, 0.35))

    close = 100.0 * np.cumprod(1.0 + asset_ret)
    open_px = np.concatenate([[close[0]], close[:-1]])
    spread_w = np.abs(rng.normal(0.004, 0.002, size=n_bars))
    high = np.maximum(open_px, close) * (1.0 + spread_w)
    low = np.minimum(open_px, close) * np.maximum(1.0 - spread_w, 0.5)
    volume = 1e6 * np.exp(rng.normal(0.0, 0.35, size=n_bars))
    # Modest HL-like funding rate (base 0.01%/8h = 0.03%/day = 0.0003/day)
    funding_rate = 0.0003 + 0.0002 * np.tanh(regime_drift * 100.0)

    df = pd.DataFrame(
        {
            "open": open_px,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
            "funding_rate": funding_rate,
            "causal_driver": driver,
            "impulse_signal": impulse,
        },
        index=idx,
    )

    # Independent existing portfolio sleeves (orthogonal to `causal_driver`)
    sleeve_carry = rng.normal(0.0007, 0.0085, size=n_bars)
    sleeve_trend = 0.35 * asset_ret + rng.normal(0.0005, 0.0090, size=n_bars)
    portfolio_sleeves = {"carry_core": sleeve_carry, "trend_core": sleeve_trend}
    return df, portfolio_sleeves


def _genuine_causal_alpha(df: pd.DataFrame, params: Dict) -> pd.Series:
    """Strictly causal, low-turnover, smooth alpha on `causal_driver`."""
    span = max(2, int(params.get("ewm_span", 8)))
    scale = float(params.get("scale", 1.2))
    smoothed = df["causal_driver"].ewm(span=span, adjust=False).mean()
    return np.tanh(scale * smoothed)


# --------------------------------------------------------------------------- Test 1: Gate 1 Cheating Lookahead
class TestLookaheadGraveyard:
    def test_shift_minus_one_cheater_immediately_sent_to_graveyard(self):
        df, sleeves = _build_multi_regime_market()
        df_snapshot = df.copy(deep=True)

        def cheating_shift_minus_1(data: pd.DataFrame, params: Dict) -> pd.Series:
            return np.sign(data["close"].shift(-1) - data["close"]).fillna(0.0)

        cand = af.AlphaCandidate(name="cheating_shift_minus_1", signal_fn=cheating_shift_minus_1, params={})
        verdict = af.evaluate_alpha_candidate(cand, df, portfolio_returns=sleeves)

        assert verdict.verdict == af.VERDICT_GRAVEYARD
        assert verdict.passed_all_gates is False
        assert verdict.gate_statuses["lookahead_invariance"] is False
        g1 = verdict.gates["lookahead_invariance"]
        assert g1["max_abs_diff"] > 0.0
        assert g1["n_cutoffs_failed"] >= 1
        assert g1["first_mismatch_index"] is not None
        assert any("Gate 1 (lookahead_invariance)" in r for r in verdict.hard_failures)
        # Caller DataFrame must never be mutated
        pd.testing.assert_frame_equal(df, df_snapshot)

    def test_global_zscore_and_centered_rolling_leaks_caught_by_gate1(self):
        df, sleeves = _build_multi_regime_market()

        def global_zscore_leak(data: pd.DataFrame, params: Dict) -> pd.Series:
            c = data["close"]
            return np.tanh((c - c.mean()) / (c.std() + 1e-12))

        def centered_rolling_leak(data: pd.DataFrame, params: Dict) -> pd.Series:
            c = data["close"]
            return np.sign(c.rolling(5, center=True).mean() - c).fillna(0.0)

        for name, fn in (
            ("global_zscore_leak", global_zscore_leak),
            ("centered_rolling_leak", centered_rolling_leak),
        ):
            v = af.evaluate_alpha_candidate(
                af.AlphaCandidate(name=name, signal_fn=fn),
                df,
                portfolio_returns=sleeves,
            )
            assert v.verdict == af.VERDICT_GRAVEYARD
            assert v.gate_statuses["lookahead_invariance"] is False
            assert v.gates["lookahead_invariance"]["max_abs_diff"] > 0.0


# --------------------------------------------------------------------------- Test 2: Pure-Noise Overfit Grid (n_trials=500)
class TestOverfitGridSearchRejection:
    def test_pure_noise_500_trial_grid_rejected_by_cpcv_pbo_and_dsr(self):
        df, sleeves = _build_multi_regime_market(n_bars=730, seed=77)
        rng = np.random.default_rng(999)
        asset_ret = df["close"].pct_change().fillna(0.0).to_numpy()
        n = len(df)
        n_grid = 500

        # Simulate 500 pure-noise candidate signals and select the luckiest IS winner
        grid_signals = rng.choice([-1.0, 1.0], size=(n, n_grid))
        # Build realized bar returns matrix (T x 500) for all 500 noise trials
        held_mat = np.zeros_like(grid_signals)
        held_mat[1:] = grid_signals[:-1]
        turnover_mat = np.abs(np.diff(held_mat, axis=0, prepend=0.0))
        cost_dec = af.AlphaFactoryConfig().blended_one_way_cost_bp() * 1e-4
        grid_net_returns = held_mat * asset_ret[:, None] - turnover_mat * cost_dec

        # Pick the single luckiest trial by full-sample Sharpe (classic data snooping!)
        col_sharpes = grid_net_returns.mean(axis=0) / (grid_net_returns.std(axis=0, ddof=1) + 1e-12)
        best_col = int(np.argmax(col_sharpes))
        winning_noise_signal = grid_signals[:, best_col].copy()

        def overfit_winner_fn(data: pd.DataFrame, params: Dict) -> pd.Series:
            # Deterministic causal lookup (length matched) returning the snooped noise positions
            return pd.Series(winning_noise_signal[: len(data)], index=data.index)

        cand = af.AlphaCandidate(
            name="overfit_noise_grid_500",
            signal_fn=overfit_winner_fn,
            params={},
            n_trials=500,
            peer_returns_matrix=grid_net_returns,
        )
        verdict = af.evaluate_alpha_candidate(cand, df, portfolio_returns=sleeves)

        assert verdict.verdict == af.VERDICT_GRAVEYARD
        assert verdict.gate_statuses["cpcv_pbo"] is False
        assert verdict.gate_statuses["deflated_sharpe"] is False
        assert verdict.gates["cpcv_pbo"]["pbo"] >= 0.40
        assert verdict.gates["deflated_sharpe"]["dsr"] < 0.50
        assert verdict.trial_accounting["effective_n_trials"] >= 500


# --------------------------------------------------------------------------- Test 3: Fee-Sensitive & Latency-Fragile
class TestLatencyAndCostFragility:
    def test_latency_fragile_one_bar_impulse_caught_by_gate2(self):
        df, sleeves = _build_multi_regime_market()

        def one_bar_impulse_alpha(data: pd.DataFrame, params: Dict) -> pd.Series:
            # Strictly causal 1-bar impulse: strong at lag=0, vanishes completely at lag=+1 bar
            return np.sign(data["impulse_signal"])

        cand = af.AlphaCandidate(name="latency_fragile_impulse", signal_fn=one_bar_impulse_alpha)
        verdict = af.evaluate_alpha_candidate(cand, df, portfolio_returns=sleeves)

        assert verdict.gate_statuses["lookahead_invariance"] is True
        assert verdict.gate_statuses["arrival_latency"] is False
        assert verdict.verdict == af.VERDICT_GRAVEYARD
        g2 = verdict.gates["arrival_latency"]
        assert g2["lag0_sharpe"] > 1.0
        assert g2["lag1_sharpe"] < 0.5
        assert g2["alpha_half_life_bars"] < 1.0
        assert g2["sharpe_decay_elasticity"] > 0.60

    def test_fee_sensitive_high_turnover_alpha_caught_by_gate3(self):
        df, sleeves = _build_multi_regime_market()

        def high_turnover_fee_fragile(data: pd.DataFrame, params: Dict) -> pd.Series:
            # Alternating +/-1 flip blended weakly with driver -> huge daily turnover (~1.8/day),
            # tiny gross edge that turns negative at 2x cost (cost_breakeven_x < 1.5).
            alt = np.where((np.arange(len(data)) % 2) == 0, 1.0, -1.0)
            return pd.Series(0.85 * alt + 0.15 * np.tanh(data["causal_driver"]), index=data.index)

        cand = af.AlphaCandidate(name="fee_fragile_churner", signal_fn=high_turnover_fee_fragile)
        verdict = af.evaluate_alpha_candidate(cand, df, portfolio_returns=sleeves)

        assert verdict.gate_statuses["lookahead_invariance"] is True
        assert verdict.gate_statuses["cost_elasticity"] is False
        assert verdict.verdict == af.VERDICT_GRAVEYARD
        g3 = verdict.gates["cost_elasticity"]
        assert g3["cost_breakeven_x"] < 1.5
        assert g3["net_sharpe_2x"] <= 0.0
        assert set(g3["stress_curve"].keys()) >= {"1.0x", "1.5x", "2.0x", "3.0x"}


# --------------------------------------------------------------------------- Test 4: Gates 6, 7, 8 Targeted Checks
class TestRegimeOrthogonalityAndStabilityGates:
    def test_single_outlier_week_fails_gate6_unless_verified_tail_hedge(self):
        df, _ = _build_multi_regime_market()
        n = len(df)
        # Construct net returns where >95% of total PnL happens inside a single crash week
        labels = af._classify_market_regimes(df, 20)
        weeks = af._assign_week_buckets(df, af.AlphaFactoryConfig())
        crash_idx = np.flatnonzero(labels == af.REGIME_CRASH_STRESS)
        assert len(crash_idx) >= 3
        first_crash_week = int(weeks[crash_idx[0]])
        same_week_crash = crash_idx[weeks[crash_idx] == first_crash_week]
        assert len(same_week_crash) >= 1

        net_ret = np.zeros(n, dtype=float)
        net_ret[same_week_crash] = 0.20 / len(same_week_crash)
        net_ret[0] = 0.002

        g6_std = af.gate_regime_robustness(net_ret, df, is_tail_hedge=False)
        assert g6_std["passed"] is False
        assert g6_std["max_regime_pnl_share"] > 0.85
        assert g6_std["max_week_pnl_share"] > 0.85

        g6_hedge = af.gate_regime_robustness(net_ret, df, is_tail_hedge=True)
        assert g6_hedge["passed"] is True
        assert g6_hedge["tail_hedge_exemption_applied"] is True

    def test_redundant_correlated_sleeve_fails_gate7(self):
        df, sleeves = _build_multi_regime_market()
        existing = sleeves["carry_core"]
        # Redundant copy with slightly degraded return (high corr ~0.99, negative marginal Sharpe)
        redundant = existing * 0.90 - 0.0005
        g7 = af.gate_orthogonality(redundant, df, portfolio_returns={"carry_core": existing})
        assert g7["passed"] is False
        assert abs(g7["portfolio_correlation"]) > 0.90
        assert g7["delta_portfolio_sharpe"] <= 0.0

    def test_cliff_parameter_overfit_caught_by_gate8(self):
        df, sleeves = _build_multi_regime_market()

        def cliff_signal(data: pd.DataFrame, params: Dict) -> pd.Series:
            # Works ONLY at exact magic lookback == 10; flips sign off the cliff at ±15% (8, 12)!
            lb = int(params.get("lookback", 10))
            base = np.tanh(data["causal_driver"].ewm(span=8, adjust=False).mean())
            return base if lb == 10 else -base

        cand = af.AlphaCandidate(
            name="cliff_magic_param_10",
            signal_fn=cliff_signal,
            params={"lookback": 10},
        )
        verdict = af.evaluate_alpha_candidate(cand, df, portfolio_returns=sleeves)
        assert verdict.gate_statuses["lookahead_invariance"] is True
        assert verdict.gate_statuses["parameter_stability"] is False
        assert verdict.verdict == af.VERDICT_GRAVEYARD
        assert verdict.gates["parameter_stability"]["min_neighbor_sharpe"] < 0.0
        assert verdict.gates["parameter_stability"]["stability_ratio"] < 0.0


# --------------------------------------------------------------------------- Test 5: Genuine Alpha Survives ALL 9 Gates
class TestGenuineAlphaPromotion:
    def test_genuine_causal_alpha_survives_all_9_gates_with_deterministic_sha256(self):
        df, sleeves = _build_multi_regime_market()
        cand = af.AlphaCandidate(
            name="causal_structural_flow_v1",
            signal_fn=_genuine_causal_alpha,
            params={"ewm_span": 8, "scale": 1.2},
            param_bounds={"ewm_span": (3, 30), "scale": (0.2, 5.0)},
            n_trials=1,
            description="Low-turnover causal flow alpha active across all 4 regimes.",
        )

        v1 = af.evaluate_alpha_candidate(cand, df, portfolio_returns=sleeves)
        v2 = af.evaluate_alpha_candidate(cand, df, portfolio_returns=sleeves)

        assert v1.verdict == af.VERDICT_PROMOTE_TO_PAPER
        assert v1.passed_all_gates is True
        assert all(v1.gate_statuses.values())
        assert len(v1.gate_statuses) == 9
        assert v1.failure_reasons == ()

        # Key gate assertions
        assert v1.gates["lookahead_invariance"]["max_abs_diff"] == 0.0
        assert set(v1.gates["arrival_latency"]["sharpe_by_bar_lag"].keys()) == {"0", "1", "2", "5"}
        assert set(v1.gates["arrival_latency"]["sharpe_by_ms_latency"].keys()) == {"0ms", "50ms", "250ms", "1000ms"}
        assert v1.gates["arrival_latency"]["sharpe_by_ms_latency"]["0ms"] == pytest.approx(
            v1.gates["arrival_latency"]["sharpe_by_bar_lag"]["0"]
        )
        assert v1.gates["arrival_latency"]["alpha_half_life_bars"] >= 2.0
        assert v1.gates["cost_elasticity"]["cost_breakeven_x"] >= 3.0
        # Exact closed-form breakeven verification: net Sharpe crosses 0 at cost_breakeven_x
        be_x = v1.gates["cost_elasticity"]["cost_breakeven_x"]
        pos = af._signal_to_positions(_genuine_causal_alpha(df, cand.params).to_numpy(), af.AlphaFactoryConfig())
        a_ret, f_rate = af._extract_asset_returns_and_funding(df)
        sim_be = af._simulate_strategy(pos, a_ret, f_rate, af.AlphaFactoryConfig(), cost_mult=be_x)
        assert abs(af._annualized_sharpe(sim_be["net_returns"], 365.0)) < 1e-9

        assert v1.gates["cpcv_pbo"]["pbo"] <= 0.25
        assert v1.gates["cpcv_pbo"]["min_observed_purge_gap"] >= 5
        assert v1.gates["cpcv_pbo"]["min_observed_embargo_gap"] >= 5
        assert v1.gates["deflated_sharpe"]["dsr"] >= 0.90
        assert v1.gates["deflated_sharpe"]["effective_n_trials"] == apex_trials.REGISTRY_TRIALS + 1
        assert v1.gates["regime_robustness"]["max_regime_pnl_share"] <= 0.85
        assert v1.gates["regime_robustness"]["max_week_pnl_share"] <= 0.85
        assert v1.gates["orthogonality"]["delta_portfolio_sharpe"] > 0.0
        assert v1.gates["parameter_stability"]["stability_ratio"] >= 0.60

        # Deterministic SHA-256 certificate hash (bit-for-bit identical across runs)
        assert len(v1.certificate_hash) == 64
        assert v1.certificate_hash == v2.certificate_hash
        assert v1.prev_hash == af.GENESIS_HASH

        # Strict JSON-safety (no NaN/Inf/numpy scalars) & Markdown rendering
        serialized = v1.to_json()
        parsed = json.loads(serialized)
        assert parsed["verdict"] == af.VERDICT_PROMOTE_TO_PAPER
        assert parsed["governance"]["live_capital_authorized"] is False
        assert parsed["governance"]["read_only_registry"] is True
        md = af.render_verdict_markdown(v1)
        assert "PROMOTE_TO_PAPER" in md
        assert v1.certificate_hash in md

    def test_iterate_verdict_when_only_soft_orthogonality_gate_fails(self):
        df, _ = _build_multi_regime_market()
        cand = af.AlphaCandidate(
            name="causal_structural_flow_duplicate",
            signal_fn=_genuine_causal_alpha,
            params={"ewm_span": 8, "scale": 1.2},
            n_trials=1,
        )
        # Feed the candidate's own returns as the existing portfolio -> corr=1.0, delta_sharpe=0 -> ITERATE
        pos = af._signal_to_positions(_genuine_causal_alpha(df, cand.params).to_numpy(), af.AlphaFactoryConfig())
        a_ret, f_rate = af._extract_asset_returns_and_funding(df)
        self_net = af._simulate_strategy(pos, a_ret, f_rate, af.AlphaFactoryConfig(), cost_mult=1.0)["net_returns"]

        v = af.evaluate_alpha_candidate(cand, df, portfolio_returns={"existing_copy": self_net})
        assert v.verdict == af.VERDICT_ITERATE
        assert v.hard_failures == ()
        assert len(v.soft_failures) >= 1
        assert v.gate_statuses["orthogonality"] is False
        assert v.gate_statuses["lookahead_invariance"] is True


# --------------------------------------------------------------------------- Test 6: Batch Screening, Cumulative Trials & Tamper-Evident Ledger
class TestBatchScreeningAndGraveyardLedger:
    def test_batch_screening_accumulates_trials_and_persists_verifiable_ledger(self, tmp_path: Path):
        df, sleeves = _build_multi_regime_market()
        ledger_file = tmp_path / "alpha_graveyard.jsonl"

        def cheater_fn(data: pd.DataFrame, params: Dict) -> pd.Series:
            return np.sign(data["close"].shift(-1) - data["close"]).fillna(0.0)

        def fragile_fn(data: pd.DataFrame, params: Dict) -> pd.Series:
            return np.sign(data["impulse_signal"])

        candidates = [
            af.AlphaCandidate(name="bad_lookahead", signal_fn=cheater_fn, n_trials=1),
            af.AlphaCandidate(name="bad_impulse", signal_fn=fragile_fn, n_trials=25),
            af.AlphaCandidate(
                name="good_causal_flow",
                signal_fn=_genuine_causal_alpha,
                params={"ewm_span": 8, "scale": 1.2},
                n_trials=1,
            ),
        ]

        verdicts, summary = af.batch_screen_candidates(
            candidates,
            df,
            portfolio_returns=sleeves,
            ledger_path=ledger_file,
        )

        assert len(verdicts) == 3
        assert verdicts[0].verdict == af.VERDICT_GRAVEYARD
        assert verdicts[1].verdict == af.VERDICT_GRAVEYARD
        assert verdicts[2].verdict == af.VERDICT_PROMOTE_TO_PAPER

        # Honest cumulative n_trials tracking across the batch (never forgetting graveyard trials!)
        base = apex_trials.REGISTRY_TRIALS
        assert verdicts[0].trial_accounting["effective_n_trials"] == base + 1
        assert verdicts[1].trial_accounting["effective_n_trials"] == base + 1 + 25
        assert verdicts[2].trial_accounting["effective_n_trials"] == base + 1 + 25 + 1

        # Hash chain linkage
        assert verdicts[0].prev_hash == af.GENESIS_HASH
        assert verdicts[1].prev_hash == verdicts[0].certificate_hash
        assert verdicts[2].prev_hash == verdicts[1].certificate_hash

        # Ledger persisted on disk & cryptographically verifiable
        assert ledger_file.exists()
        check = af.verify_graveyard_ledger(ledger_file)
        assert check["valid"] is True
        assert check["n_entries"] == 3
        assert check["head_hash"] == verdicts[2].certificate_hash

        # Summary JSON-safe and accurate
        json.dumps(summary, allow_nan=False)
        assert summary["total_screened"] == 3
        assert summary["verdict_counts"][af.VERDICT_GRAVEYARD] == 2
        assert summary["verdict_counts"][af.VERDICT_PROMOTE_TO_PAPER] == 1
        assert summary["ledger_trials_burned"] == 27
        assert summary["cumulative_trials_total"] == base + 27
        assert summary["ledger_integrity_valid"] is True

        # Reloading AlphaFactory from same ledger preserves cumulative trial count (no amnesia!)
        reloaded = af.AlphaFactory(ledger_path=ledger_file)
        assert reloaded.cumulative_trials == base + 27
        v_next = reloaded.evaluate(
            af.AlphaCandidate(name="followup_causal", signal_fn=_genuine_causal_alpha, params={"ewm_span": 10, "scale": 1.1}, n_trials=3),
            df,
            portfolio_returns=sleeves,
        )
        assert v_next.ledger_index == 3
        assert v_next.prev_hash == verdicts[2].certificate_hash
        assert v_next.trial_accounting["effective_n_trials"] == base + 27 + 3
        assert af.verify_graveyard_ledger(ledger_file)["valid"] is True

        # Tampering with a single graveyard record breaks cryptographic verification
        raw_lines = ledger_file.read_text(encoding="utf-8").splitlines()
        rec0 = json.loads(raw_lines[0])
        rec0["verdict"] = af.VERDICT_PROMOTE_TO_PAPER  # Attempt to forge a graveyard entry!
        raw_lines[0] = json.dumps(rec0, sort_keys=True, separators=(",", ":"))
        ledger_file.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")

        tamper_check = af.verify_graveyard_ledger(ledger_file)
        assert tamper_check["valid"] is False
        assert 0 in tamper_check["tampered_indices"]
        with pytest.raises(ValueError, match="tampered graveyard ledger"):
            af.AlphaFactory(ledger_path=ledger_file)


# --------------------------------------------------------------------------- Test 7: AST Static Safety & Read-Only Trials
class TestStaticSafetyAndIsolation:
    def test_ast_zero_network_zero_signing_zero_trials_mutation(self):
        source = ALPHA_FACTORY_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(ALPHA_FACTORY_PATH))

        forbidden_roots = {
            "requests",
            "urllib",
            "http",
            "socket",
            "ssl",
            "ccxt",
            "aiohttp",
            "httpx",
            "websockets",
            "subprocess",
            "eth_account",
            "web3",
            "boto3",
        }
        forbidden_apex_submodules = {
            "apex.live",
            "apex.desk",
            "apex.execution",
            "apex.fund.hl_shadow",
        }

        imported_modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_modules.add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    imported_modules.add(node.module)

        for mod in imported_modules:
            root = mod.split(".")[0]
            assert root not in forbidden_roots, f"Forbidden network/signing import detected: {mod}"
            for bad_prefix in forbidden_apex_submodules:
                assert not mod.startswith(bad_prefix), f"Forbidden live/execution import: {mod}"

        # Ensure zero writes to apex/trials.py or docs/HL_EDGE.md anywhere in source
        assert "HL_EDGE.md" not in source or "read-only" in source.lower()
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert "apex/trials.py" not in node.value or "read-only" in node.value.lower()
                assert "trials.py" not in node.value or "read-only" in node.value.lower()

        # Confirm apex.trials.REGISTRY_TRIALS remains intact and untouched
        assert isinstance(apex_trials.REGISTRY_TRIALS, int)
        assert af.REGISTRY_TRIALS == apex_trials.REGISTRY_TRIALS
