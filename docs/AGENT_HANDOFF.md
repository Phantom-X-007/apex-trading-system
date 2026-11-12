# APEX handoff - 2026-11-12

## Current request

Apply the ten Astra workflow improvements and finish four Claude tasks interrupted by usage limits. The owner confirmed all four stopped and explicitly requested completion. Codex installed the shared workflow/configuration and continued the partial code.

## Ownership

Codex owns the new `AGENTS.md`, `CLAUDE.md`, `configs/codex-astra.toml`, `docs/AGENT_WORKFLOW.md`, and this handoff, plus installation of `.codex/config.toml`.

At takeover, the checkout already contained partial execution/gate/ORB code. After the owner's confirmation, Codex preserved and completed those changes. Three bounded Codex agents reviewed independent areas; they also encountered usage limits after saving partial work/tests. Root completed the remaining compactor and tracking implementation and ran verification directly. No agent usage/cost figures were exposed.

HEAD at initial inspection: `31dfa0d` (preserve full stderr from a crashed tick step).

## Verification observed

Command: `python -m pytest -q tests/test_xyz_orb.py tests/test_hl_core_exec.py tests/test_stack_exec.py tests/test_execution_audit.py`

Result: **142 passed, 2 failed**, 5.37 seconds of pytest runtime, in a moving checkout. Both failures are `KeyError: 'xyz:SP500'` in `tests/test_stack_exec.py`:

- `test_the_hourly_watch_cuts_a_book_past_the_margin_cap_without_a_25_pct_hype_move`
- `test_a_limit_pass_keeps_the_last_scheduled_margin_cuts`

An isolated reproduction using `maxed` from `tests/test_stack_exec.py`, a temporary state directory, and the failing test's inputs confirmed the immediate cause: the plan opens $12,500 of `xyz:SP500` on $10,000 equity (125%), and the new gate blocks it at its 40%-equity order limit. The other three orders pass; SP500 is absent, producing the KeyError. Whether the new gate or the margin fixtures should change depends on the intended contract. Do not weaken the gate merely to make old fixtures pass.

The new five-setting TOML was parsed with Python `tomllib`, checked for the expected model/effort/verbosity/summary values and absence of permission overrides, then installed in the protected project `.codex/config.toml` through approved escalation. Source and installed copy match byte-for-byte. Workflow files passed the whitespace check and README links resolve. Start a fresh client session to verify activation; the current conversation's effort is unchanged.

Repository-wide `git diff --check` reported whitespace issues in the concurrently edited `apex/live/hl_core_exec.py`; Codex left that file untouched. This is not a clean whole-repository verification.

## Completion work

- Risk checklist: preserve original reduction-first order sequence, reject injected/duplicate gate output, reserve all sliced submissions before sending, enforce daily/cycle counts on children, and fail closed for malformed counters and persistence faults. Original margin-test fixtures now isolate margin behavior with a test-only gate threshold override; deployed thresholds are unchanged.
- Testnet tracking: minimum-size checks after rounding and slippage, strict exact testnet API-origin checks, short-window gap handling, windowed execution costs and rejection/skip diagnostics. See `docs/TESTNET_TRACKING.md`.
- ORB: missing exit/funding observations defer scoring; partial bar caches refetch; checkpoint evaluation uses a resolved chronological prefix. Both hourly source entry points run forward scoring after xyz refresh. Status includes the scorer when state exists. Preserved parameters remain as found; the interrupted source's historical pre-registration claim is not independently proven. See `docs/XYZ_ORB.md`.
- Tape compaction: new dry-run-default CLI recompresses closed-day gzip members losslessly in place only with `--apply`, validating content and source stability before atomic publication. Existing reader paths/layout remain compatible. See `docs/TAPE_COMPACTION.md`. No actual tape was modified.

Fresh verification before final handoff: `python -m pytest -q` passed **1,562 tests in 169.69 seconds**, with 108 sklearn/SciPy deprecation warnings and 3 pandas future warnings. The full run started before the last scheduler wiring edits; a separate **151-test integration run passed after those edits**, including scheduler/status, ORB, compaction, gate and tracking tests. One additional empty-API-endpoint regression passed afterward. These counts overlap and must not be added. Repository `git diff --check` passes; both new CLI help commands load. Source line endings of unchanged lines were preserved to keep the diff focused.

## Remaining operational steps

### Project-wide follow-on audit (2026-11-12, about 05:00 UTC)

The owner requested checking running services/new data, continuing the build,
auditing all rule families, examining blind spots and covering the linked
Agent-Architects prompting guide. Current evidence and ranked acceptance checks
are in `docs/PROJECT_AUDIT_2026-11-12.md`; all ten guide tips are mapped in
`docs/PROMPT_GUIDE_COVERAGE.md` after fetching the linked README directly.

Added read-only `apex.ops_audit` and six offline tests; saved the observed runtime
and latest closed-hour tape validation to `reports/ops_latest.json`.
Windows tasks and all five expected session services were present. No process
was restarted. A specific async restart request for testnet PID 17668 and watch
PID 38788 remains pending; do not treat elapsed time or broad audit requests as
approval. Both processes predate the source changes. Market tape was current
with 1,619,013 structurally valid rows across four kinds/137 markets in the last
closed hour. Offline ledger verification passed 94 entries; no online audit ran.

Fixed additional rule defects with failing-then-passing offline tests:
legacy live CLI now requires explicit true approval for every enabled alpha,
and rejects empty/malformed reports before constructing brokers. Risk review
rejects invalid limits, nonfinite current positions/scales, negative scales and
future data ages; future target labels cannot buy spot before risk rejection.
Synthetic stack test clocks were advanced so the fixed Nov-7 target bar had
actually closed. No deployed risk thresholds were changed. Added an operational
dependency extra and psutil to Docker requirements, without installing/deploying.
The 204-test affected suite passed before two final boundary tests were added.
Fresh full suite: **1,582 passed, 111 dependency warnings, 167.57 seconds**.
The final boundary additions, ops audit and tick integration passed in a separate
**41-test** run; counts overlap. `git diff --check` is clean. At 05:09 UTC the
next scheduled fund tick had started and was progressing through its usual
paper/limit checks. No process was restarted or compaction applied.

### Previously recorded runtime limits

### Control proof implementation (owner requested agents, 63% allowance reported)

Three bounded agents reviewed recovery, order recovery and runtime supervision
on disjoint new test/doc files. They reproduced concrete defects; root repaired
them. No child billing figures were exposed, so quota/cost claims remain unknown.

- `apex.recovery`: local manifest bundle, exclusive complete publication,
  checksummed restore into new directories, full ancestry/case secret exclusion,
  junction/reparse containment, portable archive paths, second-pass content checks.
  Initial real drill restored 1,686 files/25,763,411 bytes and verified 95 ledger
  entries offline. Raw tape, models, credentials and unselected research state
  are outside this backup's scope. No off-machine destination has been approved.
- `runtime_release`: startup function-code fingerprints for watch/testnet,
  required module hashes and strict malformed-proof rejection in ops audit.
  This is scoped function-code evidence, not complete runtime/global attestation.
- `keepalive.ps1`: confirmed old watch PID38788 lacked all three testnet settings.
  Valid identity is now inherited only by watch/testnet launches; ambient keys
  are cleared and public feeds get none. Candidate checkout identity is checked.
- `stack_testnet`: check ownership before saving snapshots; persist the verified
  observation plus accounted fill IDs to avoid inclusive-boundary double replay.
  Unknown identities/history coverage or foreign holdings refuse; no blind resend.
- ORB: OS writer lock plus atomic journal publication, including process-contention
  and interrupted-publication tests. Legacy torn tails are preserved and refused.
- Compose: five continuous roles plus owner initializer; separate hourly testnet
  loop intentionally omitted because tick owns it. Compose validation passed.
  Docker engine is unavailable (missing Linux-engine pipe); no runtime deployment.

Latest full suite: **1,649 passed / 111 dependency warnings / 169.19s**.
Latest consolidated adversarial run: **71 passed / 3.75s**, counts overlap.
Persistent XML evidence: reports/control_suite.xml, reports/control_adversarial.xml.
Acceptance and remaining operational blocks are in docs/CONTROL_ACCEPTANCE.md.
Scoped restarts were subsequently approved through the escalation request.
At05:55 UTC a guard verified both old PID identities and critical source hashes
against the final backup, acquired the shared lock, stopped only those loops,
and ran the reviewed keepalive script. New PIDs: testnet27708, watch13464.
Both have matching startup records and no changed required modules. The watch
now includes stack_max/testnet and both processes have its identity (only presence
booleans were read). First new cycle05:55:37 UTC:16 checked/passed/submissions
reserved, no blocks, zero failed orders. No positions or risk limits were reset.

Final expanded backup:1,799 files /26,712,589 bytes, at
reports/recovery_controls_final_20261112.zip. Restored into
reports/recovery_controls_final_drill; offline ledger verifier passed95 entries.
Docker Desktop startup was subsequently approved to permit isolated image tests;
no live Compose deployment is authorized by that startup approval.

Load a fresh Codex session to verify the effective project model settings. Source code is not committed or deployed. Do not restart active runners or apply compaction without checking operational authorization. Compactor apply requires quiescent closed days because the recorder does not share its lock. ORB journal currently assumes a single scheduler writer; do not run both tick entry points against one state directory concurrently. Hardcoded exchange calendar covers only 2026–2027. No model-cost benchmark or claimed trading-performance improvement was measured.

## Authorization and runtime limits

Local inspection, workflow edits, isolated tests and continuation of authorized development are requested. This handoff grants no deployment, process restart, mainnet trading, funds movement or change to registered research thresholds. Existing running collectors and state files have not been altered by Codex. No paid model benchmark was run; token savings and client activation are unverified.

## Codex: daily report

Scope: created only `apex/daily_report.py`, `tests/test_daily_report.py`, and
`docs/DAILY_REPORT.md`; this heading is the only Codex edit to this existing file.
Existing concurrent edits, including CONTROL_ACCEPTANCE.md, were preserved.
The local-only CLI writes/prints `reports/daily_<day>.md`, reuses runner and
ledger summaries and read-only status functions, reports checkpoint progress,
and summarizes recorder gaps, tick failures, child errors, forecasts, tickets
and disk. Saved testnet-gap output is read; its network calculation is not run.

Verification: `python -m pytest -q tests/test_daily_report.py`: **10 passed in
0.77s**. An intermediate attempt failed at fixture setup with Windows temp-root
PermissionError; the identical command passed on retry. Real
`python -m apex.daily_report` succeeded and wrote `reports/daily_2026-11-12.md`.
Observed in that snapshot: testnet equity 980.18, daily balance change +0.62;
one failed tick among the last 24, nine recent child-error files, four Kronos
forecast batches and 16 gate tickets / zero blocks. These are observations,
not trading verdicts. Scoped diff whitespace check passed; no full suite run.

Remaining limits: status snapshots are current even for --day; file-presence
coverage does not establish row/market completeness; non-hourly recorder gap
counts remain unavailable; tick duration is only an observed lower bound.
Disk growth needs a previous dated report and measures the whole volume.
Claude reviews/commits. No staging, commits, pushes, task registration, process
control, network requests, key reads or live-account operations were performed.
