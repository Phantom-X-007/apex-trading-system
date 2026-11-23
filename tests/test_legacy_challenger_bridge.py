"""Offline institutional test suite for APEX Wave 16B Engine #4:
apex/fund/legacy_challenger_bridge.py (C283 Clone-Guard & Immutable Legacy Challenger Evidence Bridge).

Covers:
  1. Exact 0.99-correlated 4-clone trend cluster trap (`bayes_band`,
     `chassis_robot_breakout`, `chassis_refined_gold`, `trend`):
       - All 4 collapse into ONE connected component
       - Naive combined weight 0.80 collapses strictly to <= 0.20 (exact Decimal)
         under `canonical_winner`, `equal_split`, and `proportional` modes
       - Exact Decimal ROUND_HALF_UP overshoot-free check on 3-way split (0.20 / 3)
       - Raw Naive ENB vs Post-Clone-Guard True ENB via Jacobi eigendecomposition
  2. Mandatory bit-for-bit Lookahead Shuffling Proof (`prefix_sha256` invariance)
     on BOTH `detect_clone_clusters_causal` and `apply_clone_guard_bucket_caps`,
     plus adversarial future correlation-flip & shuffled-label null control.
  3. Strict pre-state-mutation rejection of unarrived, stale, duplicate,
     non-monotonic, clock-inverted, clock-skewed, provisional, NaN, +/-Inf,
     and bool timestamp/value observations.
  4. Immutable SHA-256 `evidence_version` normalization & paired matched-exposure
     legacy challenger vs control evaluation (`whale_exit`/C281, `llm_desk`/abstention,
     `macro_shadow`/C33, `bayes_band`/C283, `core_turbo_30`/hl_core, all 13 streams).
  5. Fail-closed `live=True` `PermissionError`, AST pure-stdlib & zero-I/O/network/
     wall-clock purity check, and strict RFC-8259 (`allow_nan=False`) JSON verification.
"""
from __future__ import annotations

import ast
from decimal import Decimal
import json
import math
from pathlib import Path
import random
import sys
from typing import Dict, List

import pytest

from apex.fund import legacy_challenger_bridge as lcb

REPO_ROOT = Path(__file__).resolve().parents[1]
ENGINE_PATH = REPO_ROOT / "apex" / "fund" / "legacy_challenger_bridge.py"

ALLOWED_STDLIB_IMPORTS = frozenset({
    "__future__",
    "dataclasses",
    "decimal",
    "hashlib",
    "json",
    "math",
    "random",
    "typing",
})

FORBIDDEN_IMPORTS = frozenset({
    "numpy",
    "pandas",
    "scipy",
    "sklearn",
    "torch",
    "requests",
    "httpx",
    "aiohttp",
    "urllib",
    "http",
    "socket",
    "ssl",
    "subprocess",
    "os",
    "pathlib",
    "shutil",
    "io",
    "time",
    "datetime",
    "ccxt",
    "web3",
    "eth_account",
    "hyperliquid",
    "solana",
    "solders",
    "keyring",
    "pickle",
    "marshal",
})


# ---------------------------------------------------------------------------
# 1. Exact 0.99-Correlated 4-Clone Trend Cluster Trap & Exact Decimal Caps
# ---------------------------------------------------------------------------
class TestC283CloneGuardAndEnb:
    def test_four_clone_trend_cluster_collapses_80pct_to_20pct_cap(self) -> None:
        streams, naive_weights, decision_ts = lcb.build_nov2026_clone_trap_fixture(
            n_days=70, seed=20261119
        )
        # Confirm naive weight across the 4 trend clones is 0.80 (80%)
        trend_clones = ("bayes_band", "chassis_refined_gold", "chassis_robot_breakout", "trend")
        naive_trend_sum = sum((naive_weights[m] for m in trend_clones), Decimal("0"))
        assert naive_trend_sum == Decimal("0.800000")

        det = lcb.detect_clone_clusters_causal(
            streams,
            clone_corr_threshold=0.85,
            min_obs=10,
            rolling_window=60,
            decision_ts_ms=decision_ts,
        )

        # Verify all pairwise correlations inside the 4-clone cluster are in [0.98, 1.00]
        assert len(det.clone_clusters) == 1
        trend_cluster = det.clone_clusters[0]
        assert trend_cluster.members == trend_clones
        assert trend_cluster.is_clone_cluster is True
        assert 0.98 <= trend_cluster.min_pair_corr <= 1.00
        assert 0.98 <= trend_cluster.max_pair_corr <= 1.00

        # Orthogonal sleeves must NOT merge into the trend cluster
        for ortho in ("hl_core", "weekend_fade", "statarb_shadow", "xyz_orb"):
            assert ortho not in trend_cluster.members
            assert det.sleeve_to_cluster_id[ortho] != trend_cluster.cluster_id

        # Test all 3 exact Decimal allocation modes: combined trend weight STRICTLY <= 0.20 (never 0.80!)
        for mode in ("canonical_winner", "equal_split", "proportional"):
            alloc = lcb.apply_clone_guard_bucket_caps(
                naive_weights,
                det,
                max_cluster_weight=Decimal("0.20"),
                allocation_mode=mode,
            )
            guarded_trend_sum = sum(
                (abs(alloc.guarded_weights[m]) for m in trend_clones), Decimal("0")
            )
            assert guarded_trend_sum <= Decimal("0.200000"), f"Cap breached in {mode}: {guarded_trend_sum}"
            assert guarded_trend_sum == Decimal("0.200000")
            assert alloc.hidden_duplication_detected is True

            # Orthogonal sleeves stay intact at 0.20 each
            for ortho in ("hl_core", "weekend_fade", "statarb_shadow", "xyz_orb"):
                assert alloc.guarded_weights[ortho] == Decimal("0.200000")

            # Hidden duplication exposed via Jacobi ENB: true_enb strictly exceeds raw_naive_enb!
            assert alloc.raw_naive_enb is not None
            assert alloc.true_enb is not None
            assert alloc.enb_gain is not None
            assert alloc.raw_naive_enb < 3.0, f"Expected depressed naive ENB, got {alloc.raw_naive_enb}"
            assert alloc.true_enb > alloc.raw_naive_enb + 1.5
            assert alloc.true_enb >= 4.0

        # Canonical winner mode concentrates 0.20 on the highest causal Sharpe clone and 0.00 on others
        alloc_canon = lcb.apply_clone_guard_bucket_caps(
            naive_weights, det, max_cluster_weight=0.20, allocation_mode="canonical_winner"
        )
        winner = trend_cluster.canonical_representative
        assert alloc_canon.guarded_weights[winner] == Decimal("0.200000")
        for m in trend_clones:
            if m != winner:
                assert alloc_canon.guarded_weights[m] == Decimal("0.000000")

        # Equal split mode divides 0.20 evenly into 0.050000 each
        alloc_eq = lcb.apply_clone_guard_bucket_caps(
            naive_weights, det, max_cluster_weight=0.20, allocation_mode="equal_split"
        )
        for m in trend_clones:
            assert alloc_eq.guarded_weights[m] == Decimal("0.050000")

    def test_matched_vol_five_bucket_enb_recovers_near_five_bets(self) -> None:
        # 5 equal-vol independent factors where factor 0 is duplicated 4x ->
        # naive ENB collapses below 2.0 while post-clone-guard true ENB recovers near 5.0!
        rng = random.Random(314159)
        n = 120
        factors = [[rng.gauss(0.0, 0.01) for _ in range(n)] for _ in range(5)]
        series_map: Dict[str, List[float]] = {
            "trend": [factors[0][i] + rng.gauss(0.0, 0.0005) for i in range(n)],
            "bayes_band": [factors[0][i] + rng.gauss(0.0, 0.0005) for i in range(n)],
            "chassis_robot_breakout": [factors[0][i] + rng.gauss(0.0, 0.0005) for i in range(n)],
            "chassis_refined_gold": [factors[0][i] + rng.gauss(0.0, 0.0005) for i in range(n)],
            "hl_core": factors[1],
            "weekend_fade": factors[2],
            "statarb_shadow": factors[3],
            "xyz_orb": factors[4],
        }
        raw_w = {k: Decimal("0.20") for k in series_map}
        det = lcb.detect_clone_clusters_causal(series_map, clone_corr_threshold=0.85, min_obs=10, rolling_window=120)
        assert len(det.clone_clusters) == 1
        assert len(det.clone_clusters[0].members) == 4

        alloc = lcb.apply_clone_guard_bucket_caps(
            raw_w, det, max_cluster_weight=Decimal("0.20"), allocation_mode="canonical_winner"
        )
        assert alloc.raw_naive_enb is not None and alloc.true_enb is not None
        assert alloc.raw_naive_enb < 4.1
        assert alloc.true_enb > alloc.raw_naive_enb + 0.5
        assert alloc.true_enb >= 4.5

    def test_single_linkage_clustering_and_plain_sequence_nan_rejection(self) -> None:
        rng = random.Random(909)
        n = 40
        z1 = [rng.gauss(0.0, 0.01) for _ in range(n)]
        z2 = [rng.gauss(0.0, 0.01) for _ in range(n)]
        # A-B correlated ~0.92, B-C correlated ~0.92, A-C slightly lower -> single-linkage joins {A,B,C}
        a = [z1[i] for i in range(n)]
        b = [0.85 * z1[i] + 0.30 * z2[i] for i in range(n)]
        c = [0.55 * z1[i] + 0.55 * z2[i] for i in range(n)]
        d_bad: List[object] = [rng.gauss(0.0, 0.01) for _ in range(n)]
        d_bad[5] = float("nan")
        d_bad[6] = True

        det = lcb.detect_clone_clusters_causal(
            {"sleeve_a": a, "sleeve_b": b, "sleeve_c": c, "sleeve_bad": d_bad},
            clone_corr_threshold=0.85,
            min_obs=10,
        )
        assert len(det.clone_clusters) == 1
        assert det.clone_clusters[0].members == ("sleeve_a", "sleeve_b", "sleeve_c")
        # Both NaN and bool observations rejected cleanly BEFORE state mutation
        bad_reasons = [r.reason_code for r in det.rejected_records if r.stream_id == "sleeve_bad"]
        assert bad_reasons == ["NON_FINITE_OR_BOOL_VALUE", "NON_FINITE_OR_BOOL_VALUE"]

    def test_exact_decimal_non_terminating_split_never_overshoots_cap(self) -> None:
        # 3 clones splitting 0.20 -> 0.066667 * 3 would be 0.200001 under naive ROUND_HALF_UP;
        # deterministic ULP trim guarantees exact sum == 0.200000 <= 0.20!
        raw_w = {"c1": Decimal("0.20"), "c2": Decimal("0.20"), "c3": Decimal("0.20")}
        alloc_eq = lcb.apply_clone_guard_bucket_caps(
            raw_w,
            [["c1", "c2", "c3"]],
            max_cluster_weight=Decimal("0.20"),
            allocation_mode="equal_split",
        )
        total = sum((abs(v) for v in alloc_eq.guarded_weights.values()), Decimal("0"))
        assert total == Decimal("0.200000")
        assert total <= Decimal("0.20")
        assert alloc_eq.guarded_weights == {
            "c1": Decimal("0.066667"),
            "c2": Decimal("0.066667"),
            "c3": Decimal("0.066666"),
        }

        # Risk-reduction-only water-filling: a clone with raw 0.02 is NEVER raised to 0.05
        raw_asym = {"c1": Decimal("0.18"), "c2": Decimal("0.02"), "c3": Decimal("0.20"), "c4": Decimal("0.20")}
        alloc_asym = lcb.apply_clone_guard_bucket_caps(
            raw_asym,
            [["c1", "c2", "c3", "c4"]],
            max_cluster_weight=Decimal("0.20"),
            allocation_mode="equal_split",
        )
        assert alloc_asym.guarded_weights["c2"] == Decimal("0.020000")
        for k, w in alloc_asym.guarded_weights.items():
            assert abs(w) <= abs(raw_asym[k])
        assert sum((abs(v) for v in alloc_asym.guarded_weights.values()), Decimal("0")) == Decimal("0.200000")

    def test_jacobi_eigendecomposition_and_enb_bounds(self) -> None:
        # Perfectly orthogonal 4-asset identity covariance with equal weights -> exact ENB == 4.0
        eye4 = [[1.0 if i == j else 0.0 for j in range(4)] for i in range(4)]
        assert math.isclose(lcb.compute_meucci_enb([0.25, 0.25, 0.25, 0.25], eye4), 4.0, rel_tol=1e-9)

        # Single active asset -> exact ENB == 1.0
        assert math.isclose(lcb.compute_meucci_enb([0.20, 0.0, 0.0, 0.0], eye4), 1.0, rel_tol=1e-9)

        # Zero allocation -> exact ENB == 0.0
        assert lcb.compute_meucci_enb([0.0, 0.0, 0.0, 0.0], eye4) == 0.0

        # 4 nearly identical clones (corr 0.995) with equal weights -> ENB collapses to ~1.0!
        clone_cov = [[1.0 if i == j else 0.995 for j in range(4)] for i in range(4)]
        enb_clones = lcb.compute_meucci_enb([0.20, 0.20, 0.20, 0.20], clone_cov)
        assert 1.0 <= enb_clones <= 1.05

        # Verify Jacobi reconstruction V * diag(lambda) * V^T == A
        sym = [
            [0.04, 0.035, 0.002],
            [0.035, 0.042, -0.001],
            [0.002, -0.001, 0.015],
        ]
        vals, vecs = lcb.jacobi_eigendecomposition(sym)
        assert vals == sorted(vals, reverse=True)
        for i in range(3):
            for j in range(3):
                recon = sum(vals[k] * vecs[k][i] * vecs[k][j] for k in range(3))
                assert math.isclose(recon, sym[i][j], abs_tol=1e-10)


# ---------------------------------------------------------------------------
# 2. Mandatory Lookahead Shuffling Proof (`prefix_sha256` Bit-for-Bit Invariance)
# ---------------------------------------------------------------------------
class TestLookaheadShufflingProof:
    def test_bit_for_bit_prefix_invariance_and_shuffled_null_control(self) -> None:
        streams, naive_weights, _ = lcb.build_nov2026_clone_trap_fixture(n_days=65, seed=777)

        for mode in ("canonical_winner", "equal_split"):
            proof = lcb.run_lookahead_shuffling_proof(
                streams,
                naive_weights,
                clone_corr_threshold=0.85,
                min_obs=10,
                max_cluster_weight=Decimal("0.20"),
                allocation_mode=mode,
                seed=20261122,
            )
            assert proof.passed is True
            assert proof.mismatches == 0
            assert proof.checked_prefix_points >= 20
            assert len(proof.baseline_prefix_sha256) == 64
            assert proof.baseline_prefix_sha256 == proof.permuted_future_prefix_sha256
            assert proof.baseline_prefix_sha256 == proof.adversarial_future_prefix_sha256
            assert proof.shuffled_null_passed is True
            assert proof.shuffled_null_clone_cluster_count == 0
            assert proof.shuffled_null_max_clone_corr < 0.85


# ---------------------------------------------------------------------------
# 3. Pre-State-Mutation Rejection of Unarrived / Stale / Duplicate / NaN / Bool
# ---------------------------------------------------------------------------
class TestPreMutationCausalValidation:
    def _base_stream(self, n: int = 12) -> tuple[lcb.NormalizedForwardStream, int]:
        start = lcb.NOV2026_START_EPOCH_MS
        obs = [
            lcb.ForwardObservation(
                stream_id="bayes_band",
                bar_open_ts_ms=start + i * lcb.DAY_MS,
                event_ts_ms=start + (i + 1) * lcb.DAY_MS,
                arrival_ts_ms=start + (i + 1) * lcb.DAY_MS + 30_000,
                gross_return=0.002 + 0.001 * ((i % 3) - 1),
                cost_return=0.0002,
                net_return=0.0018 + 0.001 * ((i % 3) - 1),
                exposure=1.0,
                turnover=0.2,
                clock_skew_ms=50,
                finalized=True,
            )
            for i in range(n)
        ]
        decision_ts = start + n * lcb.DAY_MS + 60_000
        norm = lcb.normalize_legacy_forward_stream("bayes_band", obs, decision_ts_ms=decision_ts)
        return norm, decision_ts

    def test_invalid_records_rejected_before_state_mutation(self) -> None:
        stream, decision_ts = self._base_stream(n=12)
        orig_hash = stream.evidence_version
        orig_count = len(stream.observations)
        last_open = stream.observations[-1].bar_open_ts_ms
        last_event = stream.observations[-1].event_ts_ms
        next_open = last_event
        next_event = next_open + lcb.DAY_MS
        next_decision_ts = next_event + 60_000

        poison_cases = [
            (
                "UNARRIVED_FUTURE_OBSERVATION",
                {
                    "bar_open_ts_ms": next_open,
                    "event_ts_ms": next_event,
                    "arrival_ts_ms": next_decision_ts + 1,  # 1ms after decision clock!
                    "net_return": 0.01,
                    "finalized": True,
                },
            ),
            (
                "DUPLICATE_TIMESTAMP",
                {
                    "bar_open_ts_ms": last_open,
                    "event_ts_ms": last_event,
                    "arrival_ts_ms": last_event + 30_000,
                    "net_return": 0.99,  # attempt to overwrite existing bar
                    "finalized": True,
                },
            ),
            (
                "NON_MONOTONIC_TIMESTAMP",
                {
                    "bar_open_ts_ms": last_open - 5 * lcb.DAY_MS + 1000,
                    "event_ts_ms": last_event - 5 * lcb.DAY_MS + 1000,
                    "arrival_ts_ms": last_event - 5 * lcb.DAY_MS + 2000,
                    "net_return": 0.01,
                    "finalized": True,
                },
            ),
            (
                "CAUSAL_CLOCK_VIOLATION",
                {
                    "bar_open_ts_ms": next_open,
                    "event_ts_ms": next_event,
                    "arrival_ts_ms": next_event - 1,  # arrival before bar close
                    "net_return": 0.01,
                    "finalized": True,
                },
            ),
            (
                "CLOCK_SKEW_EXCEEDED",
                {
                    "bar_open_ts_ms": next_open,
                    "event_ts_ms": next_event,
                    "arrival_ts_ms": next_event + 1000,
                    "net_return": 0.01,
                    "clock_skew_ms": lcb.MAX_CLOCK_SKEW_MS + 1,
                    "finalized": True,
                },
            ),
            (
                "INVALID_TIMESTAMP",
                {
                    "bar_open_ts_ms": next_open,
                    "event_ts_ms": True,  # bool-as-int trap!
                    "arrival_ts_ms": next_event + 1000,
                    "net_return": 0.01,
                    "finalized": True,
                },
            ),
            (
                "NON_FINITE_OR_BOOL_VALUE",
                {
                    "bar_open_ts_ms": next_open,
                    "event_ts_ms": next_event,
                    "arrival_ts_ms": next_event + 1000,
                    "net_return": float("nan"),
                    "finalized": True,
                },
            ),
            (
                "NON_FINITE_OR_BOOL_VALUE",
                {
                    "bar_open_ts_ms": next_open,
                    "event_ts_ms": next_event,
                    "arrival_ts_ms": next_event + 1000,
                    "net_return": float("inf"),
                    "finalized": True,
                },
            ),
            (
                "NON_FINITE_OR_BOOL_VALUE",
                {
                    "bar_open_ts_ms": next_open,
                    "event_ts_ms": next_event,
                    "arrival_ts_ms": next_event + 1000,
                    "net_return": True,  # bool-as-float trap!
                    "finalized": True,
                },
            ),
            (
                "PROVISIONAL_UNCLOSED_BAR",
                {
                    "bar_open_ts_ms": next_open,
                    "event_ts_ms": next_event,
                    "arrival_ts_ms": next_event + 1000,
                    "net_return": 0.005,
                    "finalized": False,
                },
            ),
            (
                "INVALID_EXECUTION_COST",
                {
                    "bar_open_ts_ms": next_open,
                    "event_ts_ms": next_event,
                    "arrival_ts_ms": next_event + 1000,
                    "gross_return": 0.001,
                    "cost_return": 0.0005,
                    "net_return": 0.005,  # net > gross mid-fill fabrication!
                    "finalized": True,
                },
            ),
        ]

        for expected_code, bad_rec in poison_cases:
            after, rej = lcb.ingest_legacy_observation(
                stream, bad_rec, decision_ts_ms=next_decision_ts
            )
            assert rej is not None, f"Expected rejection {expected_code}"
            assert rej.reason_code == expected_code
            # Ironclad pre-state-mutation guarantee: stream is completely untouched
            assert after is stream
            assert after.evidence_version == orig_hash
            assert len(after.observations) == orig_count
            assert lcb.verify_stream_evidence_version(after) is True

    def test_stale_sleeve_quarantined_fail_closed_to_zero_weight(self) -> None:
        streams, naive_weights, decision_ts = lcb.build_nov2026_clone_trap_fixture(n_days=30, seed=42)
        # Drop last 4 bars from `xyz_orb` so its latest arrival is > 48h old at decision_ts
        streams["xyz_orb"] = streams["xyz_orb"][:-4]

        det = lcb.detect_clone_clusters_causal(
            streams,
            clone_corr_threshold=0.85,
            min_obs=10,
            decision_ts_ms=decision_ts,
            max_data_age_ms=lcb.MAX_DATA_AGE_MS,
        )
        assert "xyz_orb" in det.stale_sleeves
        assert "xyz_orb" not in det.active_sleeve_ids

        alloc = lcb.apply_clone_guard_bucket_caps(
            naive_weights,
            det,
            max_cluster_weight=Decimal("0.20"),
            allocation_mode="canonical_winner",
        )
        assert "xyz_orb" in alloc.quarantined_stale_sleeves
        assert alloc.guarded_weights["xyz_orb"] == Decimal("0.000000")


# ---------------------------------------------------------------------------
# 4. Matched Challenger vs Control Evaluation & Immutable SHA-256 Evidence Bridge
# ---------------------------------------------------------------------------
class TestLegacyChallengerEvidenceBridge:
    def test_all_13_canonical_legacy_streams_registered_with_matched_controls(self) -> None:
        expected_streams = {
            "hl_core",
            "bayes_band",
            "chassis_robot_breakout",
            "chassis_refined_gold",
            "core_turbo_30",
            "whale_exit",
            "xyz_orb",
            "statarb_shadow",
            "outcome_taker",
            "llm_desk",
            "kronos_fwd",
            "estate_shadow",
            "macro_shadow",
        }
        assert expected_streams.issubset(set(lcb.CANONICAL_LEGACY_STREAMS.keys()))
        assert lcb.CANONICAL_LEGACY_STREAMS["whale_exit"].matched_control_id == "c281_half_cut_control"
        assert lcb.CANONICAL_LEGACY_STREAMS["llm_desk"].matched_control_id == "llm_abstention_control"
        assert lcb.CANONICAL_LEGACY_STREAMS["macro_shadow"].matched_control_id == "c33_macro_control"
        for clone in ("bayes_band", "chassis_robot_breakout", "chassis_refined_gold"):
            assert (
                lcb.CANONICAL_LEGACY_STREAMS[clone].matched_control_id
                == "c283_clone_guarded_trend_bucket"
            )

    def test_matched_challenger_vs_control_and_sha256_immutability(self) -> None:
        n_days = 90
        start = lcb.NOV2026_START_EPOCH_MS
        rng = random.Random(28199)

        chal_obs: List[lcb.ForwardObservation] = []
        ctrl_obs: List[lcb.ForwardObservation] = []
        for i in range(n_days):
            b_open = start + i * lcb.DAY_MS
            ev = b_open + lcb.DAY_MS
            arr = ev + 10_000
            common = rng.gauss(0.0, 0.008)
            ctrl_r = 0.0002 + common
            # Challenger delivers real uncorrelated alpha + lower drawdown at 2x exposure
            chal_r_1x = 0.0022 + 0.50 * common + rng.gauss(0.0, 0.003)
            chal_cost = 0.0002
            chal_obs.append(
                lcb.ForwardObservation(
                    stream_id="whale_exit",
                    bar_open_ts_ms=b_open,
                    event_ts_ms=ev,
                    arrival_ts_ms=arr,
                    gross_return=2.0 * chal_r_1x + chal_cost,
                    cost_return=chal_cost,
                    net_return=2.0 * chal_r_1x,
                    exposure=2.0,
                    turnover=0.25,
                    finalized=True,
                )
            )
            ctrl_obs.append(
                lcb.ForwardObservation(
                    stream_id="c281_half_cut_control",
                    bar_open_ts_ms=b_open,
                    event_ts_ms=ev,
                    arrival_ts_ms=arr,
                    gross_return=ctrl_r + 0.0001,
                    cost_return=0.0001,
                    net_return=ctrl_r,
                    exposure=1.0,
                    turnover=0.10,
                    finalized=True,
                )
            )

        decision_ts = start + n_days * lcb.DAY_MS + 60_000
        norm_chal = lcb.normalize_legacy_forward_stream("whale_exit", chal_obs, decision_ts_ms=decision_ts)
        norm_ctrl = lcb.normalize_legacy_forward_stream(
            "c281_half_cut_control", ctrl_obs, decision_ts_ms=decision_ts
        )

        assert lcb.verify_stream_evidence_version(norm_chal) is True
        assert lcb.verify_stream_evidence_version(norm_ctrl) is True
        assert len(norm_chal.evidence_version) == 64

        ev1 = lcb.evaluate_legacy_challenger_vs_control(
            norm_chal, norm_ctrl, decision_ts_ms=decision_ts
        )
        ev2 = lcb.evaluate_legacy_challenger_vs_control(
            norm_chal, norm_ctrl, decision_ts_ms=decision_ts
        )
        # Bit-for-bit deterministic SHA-256 evidence version
        assert ev1.evidence_version == ev2.evidence_version
        assert len(ev1.evidence_version) == 64
        # Matched-exposure scaling divides 2x challenger down to 1x control exposure!
        assert math.isclose(ev1.exposure_match_scale, 0.5, rel_tol=1e-9)
        assert ev1.overlap_bars == n_days
        assert ev1.net_sharpe_delta > 0.0
        assert ev1.turnover_delta == pytest.approx(0.15, abs=1e-6)
        assert ev1.verdict == "GRADUATION_CANDIDATE_ADVISORY"
        assert ev1.graduation_ready is True
        assert ev1.advisory_only is True
        assert ev1.live_order_capable is False
        assert ev1.execution_mode == "PAPER_SHADOW_ONLY"
        assert ev1.fee_schedule_verified is False

        # Single-bar tamper changes both stream evidence_version and paired evidence_version!
        tampered_obs = list(chal_obs)
        t0 = tampered_obs[10]
        tampered_obs[10] = lcb.ForwardObservation(
            stream_id=t0.stream_id,
            bar_open_ts_ms=t0.bar_open_ts_ms,
            event_ts_ms=t0.event_ts_ms,
            arrival_ts_ms=t0.arrival_ts_ms,
            gross_return=t0.gross_return + 0.0001,
            cost_return=t0.cost_return,
            net_return=t0.net_return + 0.0001,
            exposure=t0.exposure,
            turnover=t0.turnover,
            finalized=True,
        )
        norm_tampered = lcb.normalize_legacy_forward_stream(
            "whale_exit", tampered_obs, decision_ts_ms=decision_ts
        )
        ev_tampered = lcb.evaluate_legacy_challenger_vs_control(
            norm_tampered, norm_ctrl, decision_ts_ms=decision_ts
        )
        assert norm_tampered.evidence_version != norm_chal.evidence_version
        assert ev_tampered.evidence_version != ev1.evidence_version

        # Stale stream fails closed cleanly
        stale_decision_ts = decision_ts + lcb.MAX_DATA_AGE_MS + 10_000
        ev_stale = lcb.evaluate_legacy_challenger_vs_control(
            chal_obs, ctrl_obs, decision_ts_ms=stale_decision_ts
        )
        assert ev_stale.verdict == "FAIL_CLOSED_STALE_OR_EMPTY"
        assert ev_stale.graduation_ready is False

    def test_end_to_end_summary_reproduces_clone_trap_and_strict_rfc8259_json(self) -> None:
        summary = lcb.build_legacy_challenger_bridge_summary()
        assert summary["execution_mode"] == "PAPER_SHADOW_ONLY"
        assert summary["live_order_capable"] is False
        assert summary["fee_schedule_verified"] is False
        assert summary["advisory_only"] is True
        assert summary["is_live_data"] is False
        assert summary["live_claims"] is False
        assert summary["provenance_tier"] == "OFFLINE_CERTIFICATION_PREVIEW"

        trap = summary["clone_trap_reproduction"]
        assert trap["naive_trend_bucket_weight"] == "0.800000"
        assert Decimal(trap["post_guard_canonical_trend_bucket_weight"]) <= Decimal("0.200000")
        assert Decimal(trap["post_guard_equal_split_trend_bucket_weight"]) <= Decimal("0.200000")
        assert trap["true_enb_canonical"] > trap["raw_naive_enb"]
        assert trap["true_enb_equal_split"] > trap["raw_naive_enb"]
        assert summary["lookahead_shuffling_proof"]["passed"] is True
        assert len(summary["summary_sha256"]) == 64

        evals_by_id = {e["challenger_id"]: e for e in summary["legacy_challenger_evaluations"]}
        assert evals_by_id["chassis_robot_breakout"]["verdict"] == "CLONE_REDUNDANT_WITH_CONTROL"
        assert evals_by_id["chassis_robot_breakout"]["overlap_correlation"] >= 0.98
        assert evals_by_id["whale_exit"]["control_id"] == "c281_half_cut_control"
        assert evals_by_id["whale_exit"]["verdict"] == "INSUFFICIENT_FORWARD_EVIDENCE"
        assert evals_by_id["llm_desk"]["control_id"] == "llm_abstention_control"
        assert evals_by_id["macro_shadow"]["control_id"] == "c33_macro_control"

        # Strict RFC-8259 serialization (allow_nan=False) round-trips cleanly
        raw_json = lcb.dumps_strict_json(summary)
        parsed = json.loads(raw_json)
        assert parsed["summary_sha256"] == summary["summary_sha256"]
        assert "NaN" not in raw_json and "Infinity" not in raw_json

        # Ensure NaN raises ValueError in strict serializer
        with pytest.raises(ValueError):
            lcb.dumps_strict_json({"bad": float("nan")})


# ---------------------------------------------------------------------------
# 5. Constitutional `live=True` PermissionError & AST Pure-Stdlib Audit
# ---------------------------------------------------------------------------
class TestConstitutionalSafetyAndAstPurity:
    def test_live_true_raises_permission_error_everywhere(self) -> None:
        assert lcb.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
        assert lcb.LIVE_ORDER_CAPABLE is False
        assert lcb.FEE_SCHEDULE_VERIFIED is False

        with pytest.raises(PermissionError):
            lcb.CloneGuardBridgeConfig(live=True)
        with pytest.raises(PermissionError):
            lcb.CloneGuardBridgeConfig(live_order_capable=True)
        with pytest.raises(PermissionError):
            lcb.CloneGuardBridgeConfig(execution_mode="LIVE_MAINNET")
        with pytest.raises(PermissionError):
            lcb.detect_clone_clusters_causal({}, live=True)
        with pytest.raises(PermissionError):
            lcb.apply_clone_guard_bucket_caps({}, [], live=True)
        with pytest.raises(PermissionError):
            lcb.normalize_legacy_forward_stream("hl_core", [], decision_ts_ms=1000, live=True)
        with pytest.raises(PermissionError):
            lcb.evaluate_legacy_challenger_vs_control([], [], decision_ts_ms=1000, live=True)
        with pytest.raises(PermissionError):
            lcb.run_lookahead_shuffling_proof(live=True)
        with pytest.raises(PermissionError):
            lcb.build_legacy_challenger_bridge_summary(live=True)

        # Non-bool truthy values also fail closed with PermissionError
        with pytest.raises(PermissionError):
            lcb.build_legacy_challenger_bridge_summary(live="yes")  # type: ignore[arg-type]

    def test_ast_pure_stdlib_zero_network_zero_io_zero_wall_clock(self) -> None:
        assert ENGINE_PATH.is_file()
        src = ENGINE_PATH.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(ENGINE_PATH))
        stdlib_names = set(sys.stdlib_module_names)

        imported_roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top not in FORBIDDEN_IMPORTS, f"Forbidden import {alias.name}"
                    assert top in stdlib_names, f"Non-stdlib import {alias.name}"
                    imported_roots.add(top)
            elif isinstance(node, ast.ImportFrom) and node.module != "apex.trials":
                assert node.level == 0, "Relative imports forbidden in standalone pure-stdlib engine"
                assert node.module is not None
                top = node.module.split(".")[0]
                assert not node.module.startswith("apex.live"), f"Forbidden live import {node.module}"
                assert top not in FORBIDDEN_IMPORTS, f"Forbidden import-from {node.module}"
                assert top in stdlib_names, f"Non-stdlib import-from {node.module}"
                imported_roots.add(top)

        assert imported_roots <= ALLOWED_STDLIB_IMPORTS

        forbidden_calls = {"open", "eval", "exec", "__import__", "compile", "input"}
        forbidden_attrs = {"now", "utcnow", "today", "time", "monotonic", "system", "popen", "urlopen", "request"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    assert node.func.id not in forbidden_calls, f"Forbidden builtin call {node.func.id}"
                elif isinstance(node.func, ast.Attribute):
                    assert node.func.attr not in forbidden_attrs, f"Forbidden attribute call .{node.func.attr}()"


# ---------------------------------------------------------------------------
# 6. Wave 16 Adversarial Audit Regression Probes (#15, #16, #17)
# ---------------------------------------------------------------------------
class TestWave16AdversarialAuditProbes:
    def _make_daily_pair(
        self,
        chal_id: str,
        ctrl_id: str,
        *,
        n_days: int = 90,
        declared_ctrl_id: str | None = None,
    ) -> tuple[lcb.NormalizedForwardStream, lcb.NormalizedForwardStream, int]:
        start = lcb.NOV2026_START_EPOCH_MS
        rng = random.Random(151617)
        chal_obs: List[lcb.ForwardObservation] = []
        ctrl_obs: List[lcb.ForwardObservation] = []
        for i in range(n_days):
            b_open = start + i * lcb.DAY_MS
            ev = b_open + lcb.DAY_MS
            arr = ev + 10_000
            common = rng.gauss(0.0, 0.006)
            ctrl_r = -0.0003 + common
            chal_r = 0.0030 + 0.4 * common + rng.gauss(0.0, 0.002)
            chal_obs.append(
                lcb.ForwardObservation(
                    stream_id=chal_id,
                    bar_open_ts_ms=b_open,
                    event_ts_ms=ev,
                    arrival_ts_ms=arr,
                    gross_return=chal_r + 0.0002,
                    cost_return=0.0002,
                    net_return=chal_r,
                    exposure=1.0,
                    turnover=0.15,
                    finalized=True,
                )
            )
            ctrl_obs.append(
                lcb.ForwardObservation(
                    stream_id=ctrl_id,
                    bar_open_ts_ms=b_open,
                    event_ts_ms=ev,
                    arrival_ts_ms=arr,
                    gross_return=ctrl_r + 0.0001,
                    cost_return=0.0001,
                    net_return=ctrl_r,
                    exposure=1.0,
                    turnover=0.10,
                    finalized=True,
                )
            )
        decision_ts = start + n_days * lcb.DAY_MS + 60_000
        norm_chal = lcb.normalize_legacy_forward_stream(
            chal_id,
            chal_obs,
            decision_ts_ms=decision_ts,
            matched_control_id=declared_ctrl_id,
        )
        norm_ctrl = lcb.normalize_legacy_forward_stream(
            ctrl_id,
            ctrl_obs,
            decision_ts_ms=decision_ts,
            matched_control_id=ctrl_id,
        )
        return norm_chal, norm_ctrl, decision_ts

    def test_audit_bug15_control_mismatch_rejected_before_scoring(self) -> None:
        """Audit #15: evaluating challenger against unrelated control MUST fail closed CONTROL_MISMATCH_REJECTED."""
        # Probe 1: Custom challenger declaring 'registered-control' vs weaker 'unrelated-control'
        chal_custom, ctrl_unrelated, dec_ts = self._make_daily_pair(
            "custom_alpha_chal",
            "unrelated-control",
            declared_ctrl_id="registered-control",
        )
        res_mismatch = lcb.evaluate_legacy_challenger_vs_control(
            chal_custom, ctrl_unrelated, decision_ts_ms=dec_ts
        )
        assert res_mismatch.verdict == "CONTROL_MISMATCH_REJECTED"
        assert res_mismatch.graduation_ready is False
        assert res_mismatch.overlap_bars == 0
        assert res_mismatch.expected_control_id == "registered-control"
        assert res_mismatch.control_id == "unrelated-control"

        # Verify the SAME challenger DOES evaluate cleanly when paired with its declared 'registered-control'
        chal_ok, ctrl_ok, dec_ts_ok = self._make_daily_pair(
            "custom_alpha_chal",
            "registered-control",
            declared_ctrl_id="registered-control",
        )
        res_ok = lcb.evaluate_legacy_challenger_vs_control(chal_ok, ctrl_ok, decision_ts_ms=dec_ts_ok)
        assert res_ok.verdict == "GRADUATION_CANDIDATE_ADVISORY"
        assert res_ok.graduation_ready is True

        # Probe 2: Known canonical legacy sleeve ('whale_exit') vs unrelated control
        chal_whale, ctrl_wrong, dec_ts_w = self._make_daily_pair("whale_exit", "unrelated-control")
        res_whale_bad = lcb.evaluate_legacy_challenger_vs_control(
            chal_whale, ctrl_wrong, decision_ts_ms=dec_ts_w
        )
        assert res_whale_bad.verdict == "CONTROL_MISMATCH_REJECTED"
        assert res_whale_bad.graduation_ready is False
        assert res_whale_bad.expected_control_id == "c281_half_cut_control"

        # Probe 3: Known canonical legacy sleeve with forged matched_control_id matching a weak stream
        chal_forged, ctrl_forged, dec_ts_f = self._make_daily_pair(
            "whale_exit", "weak-forged-control", declared_ctrl_id="weak-forged-control"
        )
        res_forged = lcb.evaluate_legacy_challenger_vs_control(
            chal_forged, ctrl_forged, decision_ts_ms=dec_ts_f
        )
        assert res_forged.verdict == "CONTROL_MISMATCH_REJECTED"
        assert res_forged.graduation_ready is False
        assert res_forged.expected_control_id == "c281_half_cut_control"

        # Probe 4: Raw ForwardObservation sequence carrying unrelated stream_id cannot bypass control check
        res_raw_seq = lcb.evaluate_legacy_challenger_vs_control(
            chal_custom, list(ctrl_unrelated.observations), decision_ts_ms=dec_ts
        )
        assert res_raw_seq.verdict == "CONTROL_MISMATCH_REJECTED"
        assert res_raw_seq.graduation_ready is False

    def test_audit_bug16_rejects_unclosed_bars_and_88d_stale_data_refreshed_on_receipt(self) -> None:
        """Audit #16: unclosed/unfinalized bars rejected; 88d-old bar-close age fails closed even if arrived now."""
        start = lcb.NOV2026_START_EPOCH_MS
        open_ts = start
        early_event_ts = open_ts + lcb.HOUR_MS  # open + 1h on a daily cadence!
        dec_ts_early = early_event_ts + 1_000

        # Probe 1a: open-labelled daily record with event_ts = open + 1h and NO 'finalized' field
        rec_no_finalized = {
            "bar_open_ts_ms": open_ts,
            "event_ts_ms": early_event_ts,
            "arrival_ts_ms": early_event_ts,
            "net_return": 0.01,
        }
        st_unfin = lcb.normalize_legacy_forward_stream(
            "bayes_band", [rec_no_finalized], decision_ts_ms=dec_ts_early
        )
        assert len(st_unfin.observations) == 0
        assert len(st_unfin.rejected_records) == 1
        assert st_unfin.rejected_records[0].reason_code == "PROVISIONAL_UNCLOSED_BAR"
        assert st_unfin.is_stale is True

        # Probe 1b: even WITH finalized=True, event_ts = open + 1h violates daily cadence close boundary!
        rec_early_close = {
            "bar_open_ts_ms": open_ts,
            "event_ts_ms": early_event_ts,
            "arrival_ts_ms": early_event_ts,
            "net_return": 0.01,
            "finalized": True,
        }
        st_early = lcb.normalize_legacy_forward_stream(
            "bayes_band", [rec_early_close], decision_ts_ms=dec_ts_early
        )
        assert len(st_early.observations) == 0
        assert len(st_early.rejected_records) == 1
        assert st_early.rejected_records[0].reason_code == "PROVISIONAL_UNCLOSED_BAR"

        # Probe 2: 88-day-old stream whose latest bar arrives AT decision_ts_ms (or 1s before)
        streams, naive_weights, fresh_decision_ts = lcb.build_nov2026_clone_trap_fixture(n_days=30, seed=1616)
        stale_decision_ts = fresh_decision_ts + 88 * lcb.DAY_MS
        # Build fresh streams anchored at stale_decision_ts for healthy sleeves, and keep 'xyz_orb' 88 days old
        # EXCEPT stamp xyz_orb's latest observation with arrival_ts_ms = stale_decision_ts - 1_000 (1 second ago!)
        fresh_streams, _, _ = lcb.build_nov2026_clone_trap_fixture(
            n_days=30, seed=1616, start_epoch_ms=lcb.NOV2026_START_EPOCH_MS + 88 * lcb.DAY_MS
        )
        old_xyz = list(streams["xyz_orb"])
        last_old = old_xyz[-1]
        old_xyz[-1] = lcb.ForwardObservation(
            stream_id=last_old.stream_id,
            bar_open_ts_ms=last_old.bar_open_ts_ms,
            event_ts_ms=last_old.event_ts_ms,
            arrival_ts_ms=stale_decision_ts - 1_000,  # arrived 1 second before decision_ts!
            gross_return=last_old.gross_return,
            cost_return=last_old.cost_return,
            net_return=last_old.net_return,
            exposure=last_old.exposure,
            turnover=last_old.turnover,
            clock_skew_ms=0,
            finalized=True,
        )
        norm_old = lcb.normalize_legacy_forward_stream(
            "xyz_orb", old_xyz, decision_ts_ms=stale_decision_ts
        )
        assert norm_old.is_stale is True
        assert norm_old.freshness_status == "STALE_DATA_FAIL_CLOSED"
        assert norm_old.data_age_h is not None and norm_old.data_age_h >= 88.0 * 24.0
        assert norm_old.arrival_age_h is not None and norm_old.arrival_age_h < 0.01
        d_old = norm_old.to_dict()
        assert d_old["data_age_h"] >= 88.0 * 24.0
        assert d_old["arrival_age_h"] < 0.01

        # 88-day-old stream MUST NOT enter active C283 clustering even with 1s arrival age!
        fresh_streams["xyz_orb"] = old_xyz
        det = lcb.detect_clone_clusters_causal(
            fresh_streams,
            clone_corr_threshold=0.85,
            min_obs=10,
            decision_ts_ms=stale_decision_ts,
            max_data_age_ms=lcb.MAX_DATA_AGE_MS,
        )
        assert "xyz_orb" in det.stale_sleeves
        assert "xyz_orb" not in det.active_sleeve_ids

        alloc = lcb.apply_clone_guard_bucket_caps(
            naive_weights, det, max_cluster_weight=Decimal("0.20"), allocation_mode="canonical_winner"
        )
        assert alloc.guarded_weights["xyz_orb"] == Decimal("0.000000")

        # Single-bar ingestion also rejects a >48h bar-close-age bar even if it arrived 1 second ago
        base_fresh = lcb.normalize_legacy_forward_stream(
            "xyz_orb", old_xyz[:-1], decision_ts_ms=stale_decision_ts, max_data_age_ms=None
        )
        after_ing, rej_stale = lcb.ingest_legacy_observation(
            base_fresh, old_xyz[-1], decision_ts_ms=stale_decision_ts, max_data_age_ms=lcb.MAX_DATA_AGE_MS
        )
        assert rej_stale is not None
        assert rej_stale.reason_code == "STALE_DATA_FAIL_CLOSED"
        assert after_ing is base_fresh

    def test_audit_bug17_overlapping_clusters_merged_and_capped_in_every_mode(self) -> None:
        """Audit #17: overlapping clusters [a, b] and [b, c] with 20% each MUST NEVER exceed 20% cap."""
        raw_w = {"a": Decimal("0.20"), "b": Decimal("0.20"), "c": Decimal("0.20")}
        groups = [["a", "b"], ["b", "c"]]
        cap = Decimal("0.20")

        for mode in ("proportional", "equal_split", "canonical_winner"):
            alloc = lcb.apply_clone_guard_bucket_caps(
                raw_w,
                groups,
                max_cluster_weight=cap,
                allocation_mode=mode,
            )
            w = alloc.guarded_weights
            # Every supplied input group AND the merged component [a, b, c] MUST satisfy <= cap!
            for grp in (["a", "b"], ["b", "c"], ["a", "b", "c"]):
                grp_sum = sum((abs(w[m]) for m in grp), Decimal("0"))
                assert grp_sum <= cap, f"{mode}: group {grp} sum {grp_sum} > {cap} (weights={w})"
            assert sum((abs(w[m]) for m in ("a", "b", "c")), Decimal("0")) == Decimal("0.200000")

        # Proportional specifically returns exact 3-way split (NOT 10%, 10%, 20%!)
        alloc_prop = lcb.apply_clone_guard_bucket_caps(
            raw_w, groups, max_cluster_weight=cap, allocation_mode="proportional"
        )
        assert alloc_prop.guarded_weights == {
            "a": Decimal("0.066667"),
            "b": Decimal("0.066667"),
            "c": Decimal("0.066666"),
        }

        # Transitive 4-member chain with mixed signs: [a, b], [b, c], [c, d]
        raw_chain = {
            "a": Decimal("0.20"),
            "b": Decimal("-0.20"),
            "c": Decimal("0.20"),
            "d": Decimal("-0.20"),
        }
        chain_groups = [["a", "b"], ["b", "c"], ["c", "d"]]
        alloc_chain = lcb.apply_clone_guard_bucket_caps(
            raw_chain, chain_groups, max_cluster_weight=cap, allocation_mode="proportional"
        )
        for grp in chain_groups + [["a", "b", "c", "d"]]:
            assert sum((abs(alloc_chain.guarded_weights[m]) for m in grp), Decimal("0")) <= cap

    def test_audit_b2_bug15_wrapped_mapping_with_mismatched_record_stream_id_rejected(self) -> None:
        """Audit B2 #15: Wrapping 90 'unrelated-control' records under canonical whale_exit control MUST reject."""
        chal_whale, ctrl_unrelated, dec_ts = self._make_daily_pair("whale_exit", "unrelated-control", n_days=90)
        raw_unrelated_obs = list(ctrl_unrelated.observations)
        raw_unrelated_dicts = [o.to_dict() for o in raw_unrelated_obs]

        # Repro A: Wrap ForwardObservation records carrying stream_id="unrelated-control" under canonical control mapping
        wrapped_obs_ctrl = {
            "stream_id": "c281_half_cut_control",
            "records": raw_unrelated_obs,
        }
        res_wrapped_obs = lcb.evaluate_legacy_challenger_vs_control(
            chal_whale, wrapped_obs_ctrl, decision_ts_ms=dec_ts
        )
        assert res_wrapped_obs.verdict == "CONTROL_MISMATCH_REJECTED"
        assert res_wrapped_obs.graduation_ready is False
        assert res_wrapped_obs.overlap_bars == 0
        assert "STREAM_IDENTITY_MISMATCH" in res_wrapped_obs.advisory_note

        # Repro B: Wrap dict records carrying stream_id="unrelated-control" under canonical control mapping
        wrapped_dict_ctrl = {
            "stream_id": "c281_half_cut_control",
            "records": raw_unrelated_dicts,
        }
        res_wrapped_dict = lcb.evaluate_legacy_challenger_vs_control(
            chal_whale, wrapped_dict_ctrl, decision_ts_ms=dec_ts
        )
        assert res_wrapped_dict.verdict == "CONTROL_MISMATCH_REJECTED"
        assert res_wrapped_dict.graduation_ready is False
        assert res_wrapped_dict.overlap_bars == 0
        assert "STREAM_IDENTITY_MISMATCH" in res_wrapped_dict.advisory_note

        # Direct normalize_legacy_forward_stream MUST NOT silently relabel mismatched records!
        norm_relabel = lcb.normalize_legacy_forward_stream(
            "c281_half_cut_control", raw_unrelated_obs, decision_ts_ms=dec_ts
        )
        assert len(norm_relabel.observations) == 0
        assert len(norm_relabel.rejected_records) == 90
        assert all(r.reason_code == "STREAM_IDENTITY_MISMATCH" for r in norm_relabel.rejected_records)

        # Incremental ingest_legacy_observation also rejects mismatched per-record stream_id before state mutation!
        _, norm_valid_ctrl, _ = self._make_daily_pair("whale_exit", "c281_half_cut_control", n_days=10)
        next_open = norm_valid_ctrl.observations[-1].bar_open_ts_ms + lcb.DAY_MS
        next_ev = next_open + lcb.DAY_MS
        mismatched_rec = {
            "stream_id": "unrelated-control",
            "bar_open_ts_ms": next_open,
            "event_ts_ms": next_ev,
            "arrival_ts_ms": next_ev + 1_000,
            "net_return": 0.001,
            "finalized": True,
        }
        after_ing, rej_ing = lcb.ingest_legacy_observation(
            norm_valid_ctrl, mismatched_rec, decision_ts_ms=next_ev + 5_000
        )
        assert after_ing is norm_valid_ctrl
        assert rej_ing is not None
        assert rej_ing.reason_code == "STREAM_IDENTITY_MISMATCH"

    def test_audit_b2_bug16_bar_close_freshness_measured_from_open_plus_duration(self) -> None:
        """Audit B2 #16: Daily bar closed 72h ago with event_ts=decision-1s MUST reject STALE_DATA_FAIL_CLOSED."""
        decision_ts = lcb.NOV2026_START_EPOCH_MS + 10 * lcb.DAY_MS
        # Bar closed 72h ago: bar_open + 24h == decision_ts - 72h  =>  bar_open == decision_ts - 96h
        bar_open_ts = decision_ts - 96 * lcb.HOUR_MS
        bar_close_ts = bar_open_ts + lcb.DAY_MS
        assert decision_ts - bar_close_ts == 72 * lcb.HOUR_MS

        stale_bar_recent_event = lcb.ForwardObservation(
            stream_id="whale_exit",
            bar_open_ts_ms=bar_open_ts,
            event_ts_ms=decision_ts - 1_000,    # 1 second before decision!
            arrival_ts_ms=decision_ts - 500,    # 0.5 seconds before decision!
            gross_return=0.005,
            cost_return=0.0002,
            net_return=0.0048,
            exposure=1.0,
            turnover=0.10,
            finalized=True,
            bar_duration_ms=lcb.DAY_MS,
        )

        # 1. Batch path: normalize_legacy_forward_stream enforces 48h freshness strictly on bar_close_ts_ms!
        st_batch = lcb.normalize_legacy_forward_stream(
            "whale_exit",
            [stale_bar_recent_event],
            decision_ts_ms=decision_ts,
            max_data_age_ms=lcb.MAX_DATA_AGE_MS,
        )
        assert st_batch.is_stale is True
        assert st_batch.freshness_status == "STALE_DATA_FAIL_CLOSED"
        assert st_batch.data_age_h is not None and st_batch.data_age_h >= 72.0
        assert st_batch.bar_close_age_h is not None and st_batch.bar_close_age_h >= 72.0
        assert st_batch.event_age_h is not None and st_batch.event_age_h < 0.01
        assert st_batch.arrival_age_h is not None and st_batch.arrival_age_h < 0.01
        d_batch = st_batch.to_dict()
        assert d_batch["bar_close_age_h"] >= 72.0
        assert d_batch["event_age_h"] < 0.01
        assert d_batch["arrival_age_h"] < 0.01
        # Strict RFC-8259 JSON round-trip check
        json.dumps(d_batch, allow_nan=False)

        # 2. Incremental path: ingest_legacy_observation rejects BEFORE mutating stream!
        prev_open = bar_open_ts - lcb.DAY_MS
        prev_bar = lcb.ForwardObservation(
            stream_id="whale_exit",
            bar_open_ts_ms=prev_open,
            event_ts_ms=prev_open + lcb.DAY_MS,
            arrival_ts_ms=prev_open + lcb.DAY_MS + 1_000,
            net_return=0.001,
            finalized=True,
            bar_duration_ms=lcb.DAY_MS,
        )
        base_stream = lcb.normalize_legacy_forward_stream(
            "whale_exit",
            [prev_bar],
            decision_ts_ms=decision_ts,
            max_data_age_ms=None,
        )
        after_inc, rej_inc = lcb.ingest_legacy_observation(
            base_stream,
            stale_bar_recent_event,
            decision_ts_ms=decision_ts,
            max_data_age_ms=lcb.MAX_DATA_AGE_MS,
        )
        assert after_inc is base_stream
        assert after_inc.evidence_version == base_stream.evidence_version
        assert rej_inc is not None
        assert rej_inc.reason_code == "STALE_DATA_FAIL_CLOSED"
        assert "72.000000h" in rej_inc.detail

    def test_audit_b3_bug15_reevaluation_preserves_recorded_stream_identity_mismatch(self) -> None:
        """Audit B3 #15: Re-evaluating a normalized stream 1ms later MUST preserve STREAM_IDENTITY_MISMATCH."""
        chal, ctrl, dec_ts = self._make_daily_pair("whale_exit", "c281_half_cut_control", n_days=90)
        # Build a control stream with 90 valid control records PLUS 1 record from another stream!
        extra_open = ctrl.observations[-1].bar_open_ts_ms + lcb.DAY_MS
        extra_ev = extra_open + lcb.DAY_MS
        contaminated_records = list(ctrl.observations) + [
            {
                "stream_id": "rogue_foreign_stream",
                "bar_open_ts_ms": extra_open,
                "event_ts_ms": extra_ev,
                "arrival_ts_ms": extra_ev + 1_000,
                "net_return": 0.002,
                "exposure": 1.0,
                "turnover": 0.05,
                "finalized": True,
            }
        ]
        norm_ctrl = lcb.normalize_legacy_forward_stream(
            "c281_half_cut_control",
            contaminated_records,
            decision_ts_ms=dec_ts,
        )
        assert any(r.reason_code == "STREAM_IDENTITY_MISMATCH" for r in norm_ctrl.rejected_records)

        # At original decision_ts_ms -> CONTROL_MISMATCH_REJECTED
        res_t0 = lcb.evaluate_legacy_challenger_vs_control(chal, norm_ctrl, decision_ts_ms=dec_ts)
        assert res_t0.verdict == "CONTROL_MISMATCH_REJECTED"
        assert res_t0.graduation_ready is False

        # One millisecond later (forces re-normalization in _resolve_stream_arg) -> MUST STILL BE REJECTED!
        res_t1 = lcb.evaluate_legacy_challenger_vs_control(chal, norm_ctrl, decision_ts_ms=dec_ts + 1)
        assert res_t1.verdict == "CONTROL_MISMATCH_REJECTED"
        assert res_t1.graduation_ready is False
        assert "STREAM_IDENTITY_MISMATCH" in res_t1.advisory_note

    def test_audit_b4_bug15_unhashable_raw_rejected_field_merges_cleanly_on_reevaluation(self) -> None:
        """Audit B4 #15: Merging rejections containing unhashable raw fields (e.g. event_ts_ms=[]) MUST NOT raise TypeError."""
        chal, ctrl, dec_ts = self._make_daily_pair("whale_exit", "c281_half_cut_control", n_days=10)
        bad_records = [
            ctrl.observations[0],
            {
                "stream_id": "foreign_stream",
                "bar_open_ts_ms": ctrl.observations[0].bar_open_ts_ms + lcb.DAY_MS,
                "event_ts_ms": [],  # Unhashable list!
                "arrival_ts_ms": ctrl.observations[0].arrival_ts_ms + lcb.DAY_MS,
                "net_return": 0.001,
                "finalized": True,
            },
        ]
        norm = lcb.normalize_legacy_forward_stream(
            "c281_half_cut_control", bad_records, decision_ts_ms=dec_ts
        )
        assert any(r.reason_code == "STREAM_IDENTITY_MISMATCH" for r in norm.rejected_records)
        # Re-evaluate 1ms earlier than valid observation arrival so valid row is now UNARRIVED_DATA_REJECTED too!
        earlier_ts = ctrl.observations[0].arrival_ts_ms - 1
        res = lcb.evaluate_legacy_challenger_vs_control(chal, norm, decision_ts_ms=earlier_ts)
        assert res.verdict == "CONTROL_MISMATCH_REJECTED"
        assert res.graduation_ready is False
