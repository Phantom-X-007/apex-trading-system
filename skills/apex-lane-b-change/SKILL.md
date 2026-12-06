---
name: apex-lane-b-change
description: On-demand checklist for Lane B changes touching live money, signers, risk, RBAC, security audit, sealed MEV kit, or CI in APEX.
---

# APEX Lane B Change Procedure

Load this skill whenever a task touches any path in `LANE_B_EXACT` or `LANE_B_PREFIXES` in `scripts/check_lane_guard.py` (mirrored 100% by `.github/CODEOWNERS`).

## 1. Before Writing Code
1. Confirm isolation: work in a dedicated git worktree branched from `origin/feat/agent-desk` (never the live root checkout).
2. Confirm scope: **zero Lane A production files** in the same PR (`scripts/check_lane_guard.py` blocks mixed A+B). Target `< 300` LOC where feasible.
3. Check protected locks (`AGENTS.md`): never touch `docs/HL_EDGE.md`, `apex/trials.py`, `tests/test_evidence_laneD.py`, `state/mainnet/ARMED`, `apex/live/oms_switches.py`, `mev_bot/launch_lock.json`, active launchers/runners, or key files without explicit owner approval.
4. Write down the state transitions, invariants, and failure modes (crash, disconnect, partial fill, stale/NaN telemetry, full disk, duplicate send) before editing live logic.

## 2. Implementation Invariants
- Exact `decimal.Decimal` for prices, sizes, fees, and reserves — never floats.
- Fail closed on missing, stale, unreadable, or `NaN`/`Inf` telemetry or allowlists.
- Deterministic pre-send `cloid` ("lookup first, never blindly resend").
- Risk reductions (`HALT`, `FLATTEN`, `mainnet.disarm`, reduce-only closes) are **never** blocked, even on a full disk or in investor preview.
- Live-affecting execution/risk switches ship **DISARMED / OFF** by default.

## 3. Proof & Verification
1. Write a failing test or reproduction **before** the fix (if no cheap test path exists, state why and run the closest real check before/after).
2. Cover rejection, reduction, idempotency, crash/disk-full, and viewer-isolation paths as applicable.
3. Run locally before pushing:
   - `python -B scripts/check_lane_guard.py --base origin/feat/agent-desk --head HEAD --pr-labels lane-b --require-lane-b-label` → `PASS_LANE_B`
   - `python -B -m apex.security_audit --root .` → `7/7 PASS, 0 violations`
   - `python -B -m apex.full_app_readiness_doctor --json --skip-audit` → `READY_DISARMED` or `ATTENTION_NEEDED`
   - Targeted unit/regression suites + `tests/test_lane_guard.py` + `tests/test_live_reachability.py` + `tests/test_fast_gate_coverage.py`
   - For JS/bot changes: `node --test` on the affected bot suite(s) + `node mev_bot/verify_launch_lock.mjs`.

## 4. PR, Cross-Vendor Review & Owner Gate
1. Push branch, open PR targeting `feat/agent-desk`, and add the **`lane-b`** label.
2. Require green **`Fast Gate (Security, JS, Live & UI)`** on the latest commit SHA.
3. Run **1** focused review from a **different vendor** than the author (e.g., Claude ↔ OpenAI/Google). Give the reviewer the full diff, exact commit SHA, and test commands; ask it to report only reproducible breaks and list what it could not confirm.
4. Keep reviewer findings only when a run proves they break intended behavior; fix minimally and re-verify. Drop style/speculative nits as one-line follow-ups.
5. **Hold for explicit owner sign-off** before merging Lane B unless the owner explicitly pre-authorized merge for that exact PR.
