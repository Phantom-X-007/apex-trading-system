---
name: apex-quant-study
description: On-demand checklist for APEX quant strategy research, causal invariance proofs, holdout discipline, benchmark certification, and trial proposals.
---

# APEX Quant Strategy & Study Procedure

Load this skill before writing any new alpha sleeve, backtest, replay study, or statistical claim. Required reference: `docs/GROUND_TRUTH.md` (§0 & §6 mandates; §1–§5 venue rules, UTC bar availability, risk limits).

## 1. Spec & Trial Proposal First (Before Touching Real Data)
1. Write the math specification, economic rationale, parameter grid, and failure modes first.
2. Propose the trial in `docs/pending/<name>.md` — **NEVER edit owner-protected `docs/HL_EDGE.md` or `apex/trials.py` (`REGISTRY_TRIALS = 320`) without explicit owner approval.**
3. Keep all research code strictly in **Lane A** (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`; never imported by any Lane B module — enforced by `tests/test_live_reachability.py`).

## 2. Architecture & Causality Invariants
- Keep signal generation in **pure functions** separated from I/O, data loading, and execution.
- Prove causal lookahead invariance via `prefix_sha256` shuffling (`apex/fund/benchmark_certifier.py` `check_causal_invariance`): future bar perturbation must leave prefix signal hashes byte-identical.
- Model execution realistically: no mid-price fills, include taker/maker fees, funding, slippage, and exact venue lot/tick rounding.
- Enforce single-use sealed holdouts via `apex/holdout_guard.py` (`SEALED_WINDOWS`). Never peek at holdout data during parameter tuning.

## 3. Honest Statistical Certification
- Run `apex/fund/benchmark_certifier.py` (10-pillar rubric):
  - Never pass `n_trials < REGISTRY_TRIALS` (refused by `#656` R-197).
  - Supply real `signal_fn` and `registered_trial_returns` rather than self-declared flags (self-declared flags cap at `CONDITIONAL`).
  - Hard FAIL gates: DSR `< 0.90`, PBO `> 0.50`, holdout Sharpe `< 0.50`, forward Sharpe `<= 0`.
  - Treat any unusually high Sharpe as a bug until independently disproved.
- If adding a strategy module under a scanned desk folder, add its `_CATALOG_ROWS` entry in the same PR (`tests/test_wave62_strategy_catalog_completeness.py`).

## 4. Verification & Reporting
1. Run `python -B scripts/check_lane_guard.py --working-tree` (`PASS_LANE_A`), `tests/test_live_reachability.py`, `apex.security_audit` (`7/7 PASS`), and targeted strategy/causality tests.
2. Report every figure with sample size, date window, cost assumptions, trial count, and explicit unknowns (`verified` / `not verified` / `could not check`).
