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

## Claude: tape compaction

Scope: `apex/compact.py`, `apex/hl_recorder.py` (Tape.flush lock only), `apex/hl_outcomes.py` (load_trades/trade_files reader only), `tests/test_compact.py`, `tests/test_hl_recorder.py`. Nothing staged or committed. No process restarted.

Findings: the recorder files rows by feed time, so reconnect replays append to closed hours. On disk, trade hours were written up to 24.9 h after closing, and no bound exists in code. The recorder now takes `<root>/.tape.lock` (OS lock, `apex.compact.writer_lock`) without waiting for closed-day appends, and keeps those rows buffered while the lock is held. The compactor holds the lock per file. Against the old recorder code, it links the original into the backup before replacing and carries over any members appended late. The outcome trade feed only writes today's wall-clock file, so its closed days are quiet.

Applied (days through 2026-11-09, originals in `data/hl/_before_compact/`, none deleted): outcome trades 3 days `.jsonl` to `.jsonl.xz` (536.2 MB to 19.4 MB); tape 322 files rewritten, 146 below the 5 % threshold, 66.4 MB saved; xyz tape 212 written, 77 unchanged, 29.4 MB saved. Freeable by deleting the backup folder: **1,338,661,444 bytes**. An independent check found all 537 originals equal to their live content, with no late appends. Reader digests were identical before and after: outcomes in both load_trades modes and maker_score over all closed days; tape on every hour of 2026-11-06 and 2026-11-09 across the read_csv variants, read_tape, tape_lab, exec_meter, hl_capacity, maker_exec and ops_audit (ops_audit compared with the scratch path normalized). Gzip recompression of the tape is worth only about 3 %. Parquet with zstd would roughly halve the trades and book tape, but every tape reader would have to change.

Tests: `tests/test_compact.py tests/test_hl_recorder.py tests/test_hl_recorder_live.py tests/test_hl_outcomes.py` 86 passed; full suite 1,670 passed, 111 warnings, 180.6 s (run before the apply, and code has not changed since).

Owner actions: restart `apex.hl_recorder run` (PID 15420) to load the lock, and `apex.hl_outcomes record` (PID 21356). Until restarted, its 10-minute summary only reads `*.jsonl`, so maker scoring covers 2026-11-10 onward. Hourly hl_tick uses fresh code, and the ledger does not read that summary. Delete `data/hl/_before_compact` when satisfied. Not in my ownership and now stale: docs/TAPE_COMPACTION.md still says the recorder does not share the lock. `apex/daily_report.py` disk listing counts `.gz/.parquet/.jsonl` only, not `.xz`. HL_EDGE draft: scratchpad `compact_section.md`.

## Claude: testnet gap measurement

Scope: took over the Codex brief (scratchpad codex_gap_measure.md) after its usage limit. Edited only `apex/live/testnet_gap.py`,
`apex/hl_scoreboard.py`, `apex/daily_report.py` (gap_lines uses the new `execution_line`), `tests/test_testnet_tracking.py` and
`tests/test_live_meters.py` (their gap() calls pass offline fakes; the old sum assertion skips an unavailable funding line), and
`tests/test_daily_report.py`; new `tests/test_testnet_gap.py` and `tests/test_hl_scoreboard_same_span.py`. No trading change.

testnet_gap: window runs from the first testnet cycle after the opening deposit to the last; every leg is priced at those two cycle
times (1-minute candles) and at the whole hours between; each fill is valued from its own price and time. Recorded per-cycle
`marks` ({"testnet", "mainnet"}, taken at the cycle's `ran`) win over candles when the journal carries them (the stack_testnet
agent is adding them). The paper side is modelled over the identical span with its costs and mainnet funding. New lines:
funding, testnet (the account's public userFunding, from `testnet/funding.jsonl` if the runner keeps one, else read with the address
from `--address` or state/testnet_check/log.jsonl, trusted only if the funding sizes match the fill logs, else "unavailable");
funding, tracking; paper costs. The split adds up to the gap exactly, with rest closing it. The address is never written to gap.json.
hl_scoreboard: every runner row is marked stale when its journal was last written more than 2 h ago (figures unchanged); the
stack_max/testnet row gets a same-span line from gap.json plus the paper journal over its nearest cycles.

Real run 2026-11-12 (7.5 min of public reads), 05:05 to 06:20 UTC, 73.2 h: testnet -1.81 %, paper modelled -1.12 %, gap -0.69 % =
testnet prices -0.40, tracking -0.78, funding testnet +0.46 (3343/3343 rows match), funding tracking -0.01, fees -0.05,
slippage -0.07, paper costs -0.03, rest +0.18 (was +0.71 %). The diagnosis gave -0.90 % from 05:00 to 06:00. The difference is the window:
the 32 build orders at 05:03 come before this start (fees and slippage -0.12 here, -0.19 there), and the paper base is its 02:06 cycle.
Testnet prices (-0.41), funding (+0.46) and tracking (-0.74 plus -0.01) agree with the diagnosis. Rest is about its 1b, testnet marks
against last trades at the edges (+0.15); it should go once cycles record marks.

Checks: `pytest tests/test_testnet_gap.py tests/test_testnet_tracking.py tests/test_hl_scoreboard_same_span.py tests/test_daily_report.py
tests/test_live_meters.py tests/test_hl_tick.py tests/test_ledger.py tests/test_xyz_shadow.py tests/test_hl_status.py
tests/test_hl_status_targets.py`: all pass. No full suite run. `python -m apex.hl_scoreboard` ran.

Left: mid-window transfers are only noted, not cut from the price model; the paper's starting equity is its last journal cycle
before the window; shadow funding is modelled at mainnet hourly rates while the venue accrues current rate times hours (cents, in
rest). The daily report now flags "Runners" because paper journals are stale by design (they write only on trades). No commit,
stage, push, process control, key or environment read, or order.

## Claude: testnet tracking fixes

Scope: the stack_max testnet copy's tracking against its own targets, from the read-only gap diagnosis of 2026-11-12 (findings 1, 2, 7, 8 and 9).
Owned and edited: `apex/desk/execution.py`, `apex/live/order_gate.py`, `apex/live/stack_testnet.py`, `apex/live/stack_exec.py` (CRLF kept),
`tests/test_stack_exec.py`, `tests/test_testnet_tracking.py` (its first test only), and the new `tests/test_testnet_min_order.py`. I did not touch
Codex's testnet_gap/hl_scoreboard/daily_report or the other agent's compact/hl_recorder/hl_outcomes.

- F2: the Executioner asks `venue.venue_order(order, pos)` before the gate (only StackTestnetVenue has it). It raises a real leg's reduce-only gap of $5 to $10 to the
  smallest size that clears $10, never past the position. Openings under $10 stay skipped, and the Executioner refuses any answer that grows risk.
- F3: venue skips are reported as skips: not ok, "skipped: under venue minimum ...", in `skipped`, left out of `failed`, counted as `venue_skipped`
  (also in the journal's `gate` block), ticketed as SKIP lines and not counted as sent. A skip found only at submit is given back with `OrderGate.release`.
- F8 (testnet only): `sleeves_moved(..., floor=min_order/equity)`. `applied_extras(..., under_min=True)` counts a coin skipped only for the minimum as
  applied. All 11 coins that kept "sleeves" firing at 06:20 were planner min-skips.
- F9: `open_venue` does not start (fallback_paper, not REFUSED) while the spot wallet holds more than max($10, 1 % of perp equity) of USDC. It reads this from the
  public spotClearinghouseState, and skips the check when the hedge trades on testnet spot.
- Marks: each testnet cycle's journal line gets `"marks": {"t", "testnet": {coin: positionValue/size}, "mainnet": {coin: mid}, "kind"}`. It is added in place
  to the last line, only when that line's cycle and time match, and the line's bytes and line ending are kept. No new API calls.

Verification:
- Paper identity: HEAD vs working tree on all 53 recorded paper cycles (1,146 orders) gave byte-identical results, state, tickets and gate counts; 1,500 random cycles were identical too.
  `sleeves_moved`/`applied_extras` matched in 40,000 of 40,000 cases with paper's arguments. Script: scratchpad paper_identity.py.
- Testnet replay (81 cycles, offline): 573 of 794 stuck partial reductions would now go (60 as whole closes), 221 under $5 stay skipped, and 0 openings grew or changed.
- Touched tests: 220 passed. Full suite `python -m pytest -q -p no:cacheprovider`: 1706 passed in 177 s, on a shared checkout with other agents' pending edits.
- An HL_EDGE section (66) is drafted in the scratchpad (testnet_fix_section.md), not applied to docs/HL_EDGE.md.

For the owner:
- (1) Before restarting the testnet loop, check that the testnet spot wallet holds no more than $10 of USDC, or the copy will not start (it says so in testnet_status.json).
- (2) Restart `apex.live.stack_testnet --loop` and `apex.live.fast_watch --loop` after review. Nothing was restarted.
- (3) Funding the copy at $10,000 (F1) is the owner's call.
- (4) The marks are added by rewriting the journal's last line in place, because hl_core_exec.cycle (not mine) writes the line. A one-line
  `rec.update(venue.journal_extra())` there would be cleaner.
- (5) MAX_ORDERS_DAY (1,200) was calibrated on counts that included skips. It is left as it is.

No staging, commits, pushes, orders, process control, key/env reads or mainnet paths.

## Claude: operations pass (2026-11-12, 08:30 UTC)

- `apex/singleton.py`: the four session loops (stack_testnet, fast_watch, hl_outcomes trades/record) each hold `state/locks/<name>.lock`
  for life; a second copy exits with code 3. `keepalive.ps1` checks the lock first (visible from any Windows session), then the old
  command-line check for loops started before this code. Running loops do not hold the lock until restarted. Once they do, keepalive
  can run as S4U, so the loops come back after an unattended Windows Update restart (no auto-logon here; active hours 08-02 local).
- keepalive runs `apex.fund.ledger_verify --online` once a day after 01:00 UTC into `reports/ledger_online/<day>.txt`, never twice a day.
  `daily_report` reports its verdict ("Ledger online check") and corrected hardware errors ("Machine", WHEA-Logger), and counts `.xz`.
- `hl_status.popup`: a screen message that cannot be shown (possible from an S4U task) no longer fails the alert when a push
  (APEX_ALERT_URL) went out; with nothing delivered it still raises so the next hour retries.
- `scripts/evidence_backup.py`: dry run by default; `--push` mirrors state/ (minus anything testnet, locks, *_before_compact, key-like
  files, files over 50 MB; about 190 MB) into its own repository C:\Users\User\apex-evidence and pushes the `evidence` branch of origin.
  Not pushed yet: waits for the owner.
- Full suite 1,715 passed.

## Codex: tape parquet

Scope: `apex/compact.py`, new `apex/tape_io.py`, reader-only changes in
`apex/{hl_recorder,tape_lab,hl_capacity,hl_refill,hl_maker,exec_meter,hl_status,hl_xyz,maker_exec,xyz_orb,ops_audit}.py`,
`apex/fund/xyz_shadow.py`, `tests/test_tape_io.py`, and `docs/TAPE_COMPACTION.md`.
The recorder writer and all excluded live/desk/ledger code are unchanged.
Initial git status was clean. No staging, commits, pushes, service control,
task registration, key reads or state/testnet/run.ps1 reads occurred.

Implemented mixed-layout hourly reads with lexical parquet columns to retain
pandas float/dtype/NA/index behavior, including chunked mixed-type inference.
Late CSV tails combine with the parquet base. File identity plus a prefix digest
distinguishes an original retained during a crash from an exact replay written
as a new tail. Parquet apply requires backup, enforces two closed days, preflights
the entire batch, and holds the shared writer lock for publication. Backup goes
under `_before_compact/tape/parquet/`, preserving Claude's existing generation.
No original is deleted. Larger parquet files remain CSV.

Acceptance blocker: `apex/live/execution_audit.py` already delegates data reads
to tape_lab, but its CSV-only cache signature incorrectly reuses cached missing
results when parquet appears. Offline reproduction: cached coverage 0%, fresh
coverage 100%. Normal conversion and later tails pass. The exact small signature
patch is drafted in docs/TAPE_COMPACTION.md; a narrow ownership exception is
pending. A strict xfail makes the unimplemented acceptance check visible;
`--runxfail -k invalidates_missing_cache` reproduces the failure. Do not treat
this as a passing migration gate or apply while it remains unresolved.

Verification so far: initial full command `python -m pytest -q -p no:cacheprovider`
passed 1,728 tests / 108 warnings / 189.72s. A later run with a workspace pytest
temp root passed 1,732 / 109 warnings / 182.38s. Both preceded final added reader
regressions. Two intermediate targeted attempts hit Windows PermissionError on
AppData/Local/Temp/pytest-of-User before any test ran. Tests now use
`PYTEST_DEBUG_TEMPROOT=reports/pytest_tape`; no access controls were changed.
A final full run is in progress. No native access-violation crash observed.

Measurement is in progress on all hours of 2026-11-06, 11-08 and 11-09, each
of book/trades/bbo/ctx. Per-hour sizes, warm read times and input-contract digests
are saved incrementally in `reports/tape_parquet_measurements.jsonl`. These are
dry runs on temporary hardlinks; operational tape content is unchanged. The
first 23 book hours measured ratio 0.4549 and 10.24s CSV / 36.07s parquet aggregate
read time. This is partial evidence, not the requested completed three-day result.
Actual reader output equivalence is also exercised in synthetic mixed-layout
fixtures, including fade costs, refill, ORB, target coverage and execution audit.

Remaining: finish measurement and final suite; resolve the narrow live-file
exception, rerun its acceptance test, then complete all-closed-day batch
verification before applying. Existing long-lived processes may still have old
reader modules; no restart is authorized. Active tape bytes saved and new backup
bytes freeable are currently both zero. Do not delete existing backups.

Final code/test verification (before documentation-only edits): the required full
suite completed with **1,739 passed, 1 strict xfailed, 113 warnings, 181.40s**.
The xfail is the explicitly excluded cache-signature change, not a successful
acceptance check. No native crash occurred in pytest. `git diff --check` passes;
the recorder's entire `Tape` class is AST-identical to HEAD. CLI help loads and
exposes parquet mode. Added tests compare actual refill, fade-cost/report, ORB,
target-coverage and cached execution-audit results as well as helper round trips.

Measurement tooling note: the first dry-run command stalled after 23 book hours
with unchanged CPU/I/O and no returned error (owned measurement PID 40804,
tool session 88638). It was not stopped, respecting the process-control limit.
The next hour passed separately in 26.16s, saved in
`reports/tape_parquet_recheck.json`. Remaining hours are being measured in four
independent per-kind logs `reports/tape_parquet_remaining_<kind>.jsonl`; completed
records from the stalled log are retained. The cause of the stall is unproven.

### Claude: review of Codex's tape parquet (2026-11-12, 11:30 UTC)

Reviewed and committed. Applied the drafted `execution_audit` cache-signature change (a plain CSV hour keeps the old
`[mtime, size]` key, so existing cache rows stay valid; a parquet hour or a newly arrived one changes it) and removed the
strict xfail: it passes. `tape_io` now imports pyarrow only when a parquet hour exists (hl_status and the recorder import
it). Two `test_compact` checks depended on the wall clock (the rewrite's real mtime fell inside the test's fixed NOW
window after 10:00 UTC); they now settle the mtime. Full suite 1,740 passed. No tape was converted: book measurement is
unfinished, and trades/bbo/ctx measured 0.52/0.94/0.70 of gzip size with parquet reads about 1.6x slower (bbo barely
gains). Apply is still a separate decision.

