# CI Lock #3 (Waves 17-43): exact, ready-to-apply patch for `.github/workflows/tests.yml`

- **Wave 43-B, pure Lane A, documentation only.** Closes the "ready to apply" half of Open Owner Decision 4 in `docs/AGENT_HANDOFF.md` (CI Lock #3) and Track F's CI hygiene note in `docs/APEX_MASTER_STRATEGY.md`.
- **Not applied here.** `.github/workflows/tests.yml` is Lane B (`.github/` is in `LANE_B_PREFIXES` of `scripts/check_lane_guard.py` and in `.github/CODEOWNERS`) and is untouched by this PR. The patch below is applied later, in a dedicated Lane B PR labelled `lane-b`, after the owner grants the workflow token scope.
- **What this file adds to the repo:** the exact diff, the proof it applies, the companion pin test, the measured runtime, and the rollout and rollback steps. The executable counterpart is `scripts/run_ci_lock3_wave17_43_gate.py`, which holds the pack definition so the YAML never has to list a hundred test files.

## 1. Why this is a document and not a workflow edit

GitHub refuses a push that creates or changes anything under `.github/workflows/` unless the token carries the `workflow` scope, and the token available on the owner's PC lacks it. Agents never mint, extract or proxy tokens (`AGENTS.md`, compliance section; Hard Line 2). The one step that unblocks this is the owner's, run in their own terminal:

```
gh auth refresh -s workflow
```

Nothing else about the patch needs an owner decision except the usual Lane B review. Until the patch lands, the same checks run locally with one command (section 6), so a Wave 17-43 break is still caught before a PR.

## 2. What the workflow does today (read-only inspection)

`.github/workflows/tests.yml`, 315 lines, two jobs:

| Job | Name (required status check) | Timeout | Notes |
|---|---|---|---|
| `fast-gate` | `Fast Gate (Security, JS, Live & UI)` | 25 min | The check the ruleset requires. Its name must not change. |
| `full-suite` | `Full Offline Research Suite (Nightly / Manual)` | 60 min | Schedule and manual only. |

Fast Gate steps, in order: checkout, `uv` and the locked packages, optional `pytest-xdist`, two-lane path guard, static security audit (7/7), launch-kit integrity lock, MEV kit compile and tests, JavaScript syntax check (`sw.js` and `v2/*.js`), the targeted live-path/UI suite (14 files), and the Lane B core money-path suite (CI Lock #1 plus the Wave 7-11 and Wave 12-16 CI Lock #2 pins, ending with `tests/test_fast_gate_coverage.py`).

What is **not** gated today, which is the gap CI Lock #3 closes:

- The Wave 17-34 and Wave 35-43 suites (only `tests/test_wave20_uncapped_and_v18_ui.py` is in a step).
- Syntax of the bot `.mjs` modules (Wave 41-C and 42-C hot paths, the runners and the soak harness), and the soak harness itself (`node deploy/soak_all_bots.mjs --run-tests`).
- The compile-time `SyntaxWarning` check that Wave 42-E needed to fix one of by hand.

## 3. The patch (exact diff)

It adds two steps at the end of the `fast-gate` job, after the `Lane B core money-path suite` step and before `full-suite:`. Nothing else in the file moves. The job `name:` is untouched, so the required check name stays exactly `Fast Gate (Security, JS, Live & UI)`.

```diff
diff --git a/.github/workflows/tests.yml b/.github/workflows/tests.yml
index b06c87c..7cbe42f 100644
--- a/.github/workflows/tests.yml
+++ b/.github/workflows/tests.yml
@@ -251,6 +251,26 @@ jobs:
             tests/test_firepit_preliq_evc_engine.py \
             tests/test_fast_gate_coverage.py
 
+      # Wave 17-43 CI Lock #3: the curated regression pack (anchors, Wave 17-34 and Wave 35-43 suites) is defined once, in
+      # scripts/run_ci_lock3_wave17_43_gate.py, so this file never drifts from it. Headless-browser tests deselect themselves
+      # (no Chromium on the runner), exactly as in the steps above. Mirrored by tests/test_fast_gate_coverage.py.
+      - name: "CI Lock #3 - Wave 17-43 core regression pack"
+        shell: bash
+        run: |
+          set -euo pipefail
+          PYTEST_ARGS=""
+          if .venv/bin/python -c "import xdist" 2>/dev/null; then
+            PYTEST_ARGS="-n auto --dist loadscope"
+          fi
+          .venv/bin/python -B -u scripts/run_ci_lock3_wave17_43_gate.py \
+            --only pytest_pack --plugin-autoload --batch-size 0 --pytest-args="${PYTEST_ARGS}" --json
+
+      - name: "CI Lock #3 - Node bot hot-path syntax and soak (468/468 + 37/37 + 28/28)"
+        shell: bash
+        run: |
+          set -euo pipefail
+          .venv/bin/python -B -u scripts/run_ci_lock3_wave17_43_gate.py --only mjs_syntax,node_soak --json
+
   full-suite:
     name: Full Offline Research Suite (Nightly / Manual)
     if: github.event_name == 'schedule' || github.event_name == 'workflow_dispatch'
```

Two details that matter and are easy to get wrong:

- **The step names are quoted on purpose.** In YAML an unquoted ` #3` starts a comment, so `name: CI Lock #3 - ...` parses as `CI Lock`. This was caught while preparing the patch; the diff above is the corrected one.
- **`--plugin-autoload` and `--batch-size 0`.** The local default sets `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1` (so a stray third-party pytest plugin cannot change results on a developer machine) and runs the pack in batches of 10 suites, one pytest process each (section 8, native crashes). CI needs `pytest-xdist`, which is a plugin, and wants one process so `--dist loadscope` can balance the whole pack, so the CI step turns the autoload back on and sets the batch size to 0; the runner's `-k "not playwright"` deselection still applies.

### 3.1 Companion pin, same PR (`tests/test_fast_gate_coverage.py`)

The file already mirrors the Wave 7-11 and Wave 12-16 pins. This adds the matching pin for CI Lock #3. `tests/` is a neutral path in the lane guard, so it may ride in the same Lane B PR.

```diff
diff --git a/tests/test_fast_gate_coverage.py b/tests/test_fast_gate_coverage.py
index 81c116c..132eb3c 100644
--- a/tests/test_fast_gate_coverage.py
+++ b/tests/test_fast_gate_coverage.py
@@ -139,3 +139,15 @@ def test_every_pinned_module_and_test_file_exists():
     absent += [t for t in WAVE_7_11_TESTS if not (ROOT / t).exists()]
     absent += [t for t in WAVE_12_16_TESTS if not (ROOT / t).exists()]
     assert not absent, f"pinned but not in the repo: {', '.join(absent)}"
+
+
+# Wave 17-43 CI Lock #3: the curated pack is defined once, in the local gate runner, and Fast Gate runs that runner.
+CI_LOCK_3_RUNNER = "scripts/run_ci_lock3_wave17_43_gate.py"
+
+
+def test_fast_gate_runs_the_ci_lock3_runner():
+    gate = _fast_gate_text()
+    assert CI_LOCK_3_RUNNER in gate
+    assert "--only pytest_pack" in gate
+    assert "--only mjs_syntax,node_soak" in gate
+    assert (ROOT / CI_LOCK_3_RUNNER).is_file()
```

Total: 20 added lines in the workflow plus 12 in the test, far below the 300-line Lane B target.

## 4. Proof the patch is correct (done read-only, in a scratch copy)

| Check | Result |
|---|---|
| `git apply --check` of section 3 against the current `tests.yml` | applies cleanly (the tests in `tests/test_wave43b_strategy_specs_and_ci_lock3_runner.py` repeat this on every run, and also accept "already applied" so the test survives the day the patch lands) |
| `git apply --check` of section 3.1 against the current `tests/test_fast_gate_coverage.py` | applies cleanly |
| YAML after applying parses; jobs are still `fast-gate` and `full-suite`; the job name is still `Fast Gate (Security, JS, Live & UI)`; the two new step names parse in full | yes (this is the check that caught the ` #3` comment truncation) |
| The two new steps' commands, run locally | `--only mjs_syntax,node_soak --json`: 85 `.mjs` files pass `node --check`, soak 468/468 node tests, 37/37 hot-path checks, 28/28 runner-wiring checks, about 4 seconds |
| Lane guard for a PR containing exactly the two files above | `PASS_LANE_B` with the `lane-b` label (any change under `.github/` is Lane B by rule) |

## 5. Lane B PR checklist for the owner and the reviewing agent

1. Owner: `gh auth refresh -s workflow` (once).
2. Branch from current `feat/agent-desk`; apply section 3 and section 3.1 with `git apply`.
3. Open the PR with the `lane-b` label. The two-lane guard in Fast Gate requires it for any change under `.github/` (`--require-lane-b-label`), and `.github/CODEOWNERS` requires the owner's review.
4. Keep the PR to those two files. No other change rides with it.
5. Require green `Fast Gate (Security, JS, Live & UI)` **on the PR itself**. This PR is the first Linux run of the new steps, so a failure there is found before anything merges.
6. At most one focused external review, then the owner signs off.
7. Optional follow-up, only if the measured runtime in section 7 says so: raise `timeout-minutes` on the `fast-gate` job in the same PR.

## 6. Run the same checks locally today

```
python scripts/run_ci_lock3_wave17_43_gate.py --quick-static --base origin/feat/agent-desk --expect-verdict PASS_LANE_A
python scripts/run_ci_lock3_wave17_43_gate.py --fast --base origin/feat/agent-desk --expect-verdict PASS_LANE_A
python scripts/run_ci_lock3_wave17_43_gate.py --base origin/feat/agent-desk --include-playwright   # full pack incl. the headless-Chromium tests
python scripts/run_ci_lock3_wave17_43_gate.py --list-suites --json                                    # the resolved pack, nothing run
```

Windows PowerShell 5.1 notes: do not chain with `&&`; the runner removes `PYTHONMALLOC` from child environments (never set `PYTHONMALLOC=malloc` on CPython 3.13); it sets `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1` itself.

What each mode runs:

| Mode | Steps |
|---|---|
| `--quick-static` | `compile`, `js_syntax`, `mjs_syntax`, `security_audit`, `lane_guard` (with `--base`), `worktree_unchanged`. No pytest, no soak. |
| default | all of the above plus `node_soak` and `pytest_pack` (anchors, engines, Wave 17-34, Wave 35-43). |
| `--fast` | same, with the pack limited to anchors and Wave 35-43. |
| `--include-playwright` | does not deselect `test_playwright_*`. Off by default so the local result matches CI, where no browser is installed. |

## 7. Measured runtime and the timeout question

What the checks cost, measured on the owner's Windows PC (24 threads, shared with other agents' test runs, so read these as upper-ish bounds), sequential and without `pytest-xdist`:

| Run | Scope | Wall clock | Result |
|---|---|---:|---|
| `--quick-static` | compile, 18 JS, 85 `.mjs`, security audit | about 15 s | all pass |
| `--only mjs_syntax,node_soak` (the second new CI step) | 85 `.mjs` syntax + 468 node tests + 37 + 28 checks | about 4 s | all pass |
| `--fast --only pytest_pack` (the first new CI step, limited to anchors and Wave 35-43) | 48 suites, 5 browser tests deselected | 19 min 33 s | 3,075 passed, 6 skipped, 2 failed (see below) |
| default `--only pytest_pack` (what the patch runs: anchors, engines, Wave 17-34, Wave 35-43) | 100 suites | recorded in the PR that adds this file | recorded there |

The two failures in the `--fast` run were not code regressions: `test_viewer_safe_zero_secret_snapshot_and_discoveries_report` compared the live snapshot with the Alpha-Genesis report while that report was being regenerated for the three new `docs/pending` files, and `test_arsenal_warm_rebuild_and_app_cache_speed` (a build-parity and speed test, which passes when run alone: 52 passed) ran while files in the checkout were being edited and other agents were loading the machine. A clean re-run is recorded in the PR.

**What this means for `timeout-minutes`.** The `fast-gate` job has 25 minutes and already runs 112 test files, the MEV kit build and the audit. The new pack is CPU-bound pytest work that is more than 19 minutes sequential on a fast PC. A private-repository `ubuntu-latest` runner has 2 vCPUs, so `-n auto` buys roughly a 2x speed-up, not 8x. Plan for the new step to add 10 to 25 minutes, and raise the job timeout in the same PR (optional third hunk below). Do not leave 25: a timed-out required check blocks every PR, and a cancelled run is not a pass.

```diff
diff --git a/.github/workflows/tests.yml b/.github/workflows/tests.yml
index b06c87c..8bb9528 100644
--- a/.github/workflows/tests.yml
+++ b/.github/workflows/tests.yml
@@ -35,7 +35,7 @@ jobs:
   fast-gate:
     name: Fast Gate (Security, JS, Live & UI)
     runs-on: ubuntu-latest
-    timeout-minutes: 25
+    timeout-minutes: 50
     steps:
       - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1    # v7.0.1
         with:
```

This hunk touches a different region from section 3, so the two apply independently or together. 50 is a starting ceiling, not a measurement: read the first PR run's duration and tighten it. If the owner prefers a shorter gate, the first step can instead run `--fast` (anchors and Wave 35-43 only) and leave the Wave 17-34 suites to the nightly `full-suite` job, which already runs every test; that is a one-flag change (`--only pytest_pack --fast`), at the cost of the older waves being checked nightly instead of per PR. The owner decides; the default above keeps all of Waves 17-43 per PR.

## 8. Limits and risks

- **Not yet seen on Linux.** Everything above was run on Windows. The soak harness and `.mjs` checks use portable Node, but the first Linux run is the PR's own Fast Gate run, which is why section 5 item 5 matters.
- **Native interpreter crashes on the owner's PC.** One local run of the full pack died with a Windows access violation (exit code 3221225477) inside numpy code on `tests/test_wave30c_orthogonal_alpha_exec_mesh.py::test_prefix_sha256_causality_and_leaky_negative_control`, which then passed 21 of 21, twice, when run alone. This matches the intermittent native crashes already suspected on this machine in long runs. The local runner therefore runs batches of 10 suites and re-runs a batch once when pytest itself dies (any exit code outside pytest's 0 to 5), and prints every retry under `crash_events` with the running test; real test failures are never retried and a repeated crash fails the gate. This is a local-machine measure. CI runs one process (`--batch-size 0`) and would show a crash as a failure.
- **Browser tests are deselected in CI** (`-k "not playwright"`). The seven browser-bearing files still run their non-browser tests. The desktop and mobile overflow checks stay a local and Lane A obligation (`--include-playwright`).
- **One pack, one place.** Adding a new Wave suite means adding a file that matches the globs in `scripts/run_ci_lock3_wave17_43_gate.py` (`tests/test_wave3[5-9]*.py`, `tests/test_wave4[0-3]*.py` and the Wave 17-34 globs). A new Wave 44 suite needs one glob edit there; `--list-suites` shows exactly what ran.
- **A missing pinned file fails the gate.** Pinned names that disappear are reported as `missing` and the run exits 1, so a deleted or renamed anchor suite cannot silently shrink the pack.
- **Rollback:** revert the single commit. The required check name never changed, so the ruleset is unaffected either way.
