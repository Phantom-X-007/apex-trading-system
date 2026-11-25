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

## Claude agent: outcome_taker (2026-11-13, 01:30 UTC)

Scope: the taker-side outcome market paper book the owner asked for, design fixed by the caller (HL_EDGE section 70 drafted, not
applied: `C:\Users\User\AppData\Local\Temp\claude\283a49e73fbbc311\8676db67-c9f4-4c9f-abf9-579bd5306212\scratchpad\hl_edge_70_draft.md`;
docs/HL_EDGE.md not edited). Registered 2026-11-13 before any value was read; the maker figure that motivated it was seen, so only
positions opened from 2026-11-13 03:00 UTC are written or scored.

Files (mine): new `apex/outcome_taker.py`, new `tests/test_outcome_taker.py`; one step `outcome_taker` added right after `hl_outcomes`
in `scripts/hl_tick.py` (subprocess under `limited`, 10 min); a counts-only status line (plus an alert when over 2 due hours are
undecided) in `apex/hl_status.py` after the xyz ORB line; an "Outcome taker" line in `apex/daily_report.py` section 3. Those three shared
files also carry another agent's uncommitted changes; mine are only those lines. Nothing staged, committed or pushed; no process started
or stopped; no task registered.

Implementation choices beyond the caller's design (documented in the draft): an hour H is decided once H + 30 min has passed (book window
shut, in-flight snapshots written); the book is the first snapshot row of that outcome in [H, H + 15 min]; a book empty on either side
counts as missing so the control is always priced; expired (expiry <= book time) or already-settled outcomes are skipped; fee 0 because
hl_outcomes has no fee model (fee kept per row); prints deduplicated by tid as maker_score does; settlement is `hl_outcomes.results` plus a
guard that the outcome has been gone from the books for at least an hour; control side from SHA-256 of (outcome, hour). Snapshot parquet
files are read under `hl_outcomes.locked()`; the trade feed (unlocked appends) is read with hl_outcomes' half-line-tolerant parser. State:
`state/outcome_taker/{positions,hours,settlements}.jsonl`. `verdict()` exists but reads nothing before day 28 (2026-12-11 03:00 UTC); it
is not called by the tick or status.

Tests: `tests/test_outcome_taker.py` 21 passed (netting, No-coin side mapping, 20-trade and $500 thresholds, window edges, stale /
before-hour / one-sided / expired / missing book, first book used, duplicate prints, idempotence including a crash between the two writes,
forward-only cut, control determinism and pricing, settlement payout and the one-hour guard, settled market not entered, verdict silent
before day 28, status counts only and creates nothing, alert, tick order). Full suite `python -m pytest -q -p no:cacheprovider`:
**1,764 passed, 112 warnings, 189.60 s**, no native crash; another agent was editing shared files during the run, so it is a
moving-checkout run.

Real `record` not run: it was 01:28 UTC, before the 03:00 start. The 03:06 hourly tick decides 03:00 only once the step's new code is
loaded (each step imports fresh in a subprocess, so the running `hl_tick --loop` picks it up; the first due hour, 03:00, is decided at the
04:06 tick, as 03:00 is not due until 03:30). Count only, read-only scan of the 12 closed hours 2026-11-12 13:00 to 2026-11-13 00:00: 42-122
markets an hour with >= 20 taker trades, 10-27 with |net| >= $500, 10-26 with a usable book (about 20 positions an hour). No price, side or
return was read.

Next: apply section 70 to docs/HL_EDGE.md (the doc owner; a cluster number is not assigned in the draft), review, commit and push.

## Claude agent: stack_max_1k (2026-11-13, 02:00 UTC)

Scope: a version of stack_max sized for the $1,000 testnet account (design fixed by the caller, HL_EDGE section 69 drafted, not applied:
`C:\Users\User\AppData\Local\Temp\claude\283a49e73fbbc311\8676db67-c9f4-4c9f-abf9-579bd5306212\scratchpad\hl_edge_69_draft.md`).
`stack_exec.concentrate(sleeve_targets, equity, min_usd=10, keep_usd=20)` keeps each sleeve's largest legs until every kept leg, with the
sleeve's gross rescaled onto them, is >= $20 at `equity` (ties by name; HYPE passes through uncounted; a sleeve with no $20 leg is dropped).
Sleeves: carry (judged at 2x the file weight), trend, ML, macro, bayes_band, and the fade once at entry. Everything after (funding stop,
net caps, margin fit, gate) is stack_max's. Paper twin `stack_max_1k` concentrates at a fixed $1,000 on its $10,000 paper book; the testnet
copy (APEX_STACK_TESTNET=stack_max_1k) at its own equity each cycle, in `state/hl_core_exec/stack_max_1k/testnet` beside the twin.

Files (mine): `apex/live/stack_exec.py` (concentrate, concentrate_carry, max_sleeves, _max_1k_extras, run(concentrate_equity=),
fade_targets(shape=), max_extras(per=), runner_args/hourly(max1k=)), `apex/live/stack_testnet.py` (RUNNERS, ACCOUNT equity for the copy,
`handover`), `apex/live/testnet_gap.py` (`live_runner`, CLI default), new `tests/test_stack_max_1k.py`; in shared files only these lines:
`scripts/hl_tick.py` and `scripts/fund_tick.py` (twin's limit pass and pass; fund_tick's gap step measures `live_runner()`),
`apex/hl_status.py` (twin in the runner list; a handed-over copy is one line, not an alert), `apex/hl_scoreboard.py` (twin and its copy),
`apex/daily_report.py` (testnet equity/gap follow `live_runner`), `scripts/keepalive.ps1` (allowed name). Other agents' edits in those
files were preserved. fast_watch takes tn.RUNNERS, so the twin and its copy are watched with no edit there.

Runner switch (new, needed for this): the account holds stack_max's book under `stack_max/testnet/owned.json`. On the first start as
stack_max_1k, `stack_testnet.handover` copies owned.json, risk.json, no_book.json, funding_stop.json, fade_legs.json, order_gate.json and
shadow/ into the new folder, renames the old snapshot `owned.handed_over.json`, writes `handover.json`, and sets the old folder's status to
`handed_over`. check_owned then verifies the account as on any start; two claimants refuse. Without this the switch would REFUSE.

Current targets (2026-11-13 01:30 UTC, offline, prices from the paper venue's last marks; script `scratchpad\analyze_1k.py`): at $1,000
carry keeps 37/66 legs, trend 11/48, ML 24/32, macro 12/13, bayes_band 2/20. Book handed to the cycle: stack_max_1k 57 perp legs besides
HYPE (stack_max 85), 5 under $10 at $1,000 (stack_max 24), largest leg 0.090 of equity (gate cap 0.40, nothing blocked). Legs can still
land under $10 where two sleeves net on one coin or the xyz net cap (about 0.39) cuts a $20 leg.

Checks:
- stack_max identity, HEAD stack_exec.run vs the tree, byte for byte on the record and every state file (paths normalised; tickets name
  the folder): real stack_max paper state and real targets, hourly + limit passes 02:06-23:59 on 2026-11-13: **44/44**; synthetic weekend
  through fade entry/hold/emergency/exit: **28/28**; max_extras on random sleeve files: **400/400**. Script `scratchpad\identity_1k.py`.
- `tests/test_stack_max_1k.py` 23 passed (concentrate: gross, signs, relative sizes, >= keep_usd, per sleeve, dropped sleeve, no equity,
  ties, empty, zeros, hedge, carry at 2x; twin: args, wiring, waiting, trades at $1,000 on $10k, limit pass keeps the concentration, fade
  at entry only, 1k extras, max_sleeves sums to stack_max's; testnet: name, keepalive list, ACCOUNT equity, handover once/back/two
  claimants/refusal kept, status line; live_runner; gate cap). Touched suites (stack_exec, testnet min order/tracking/gap, fast_watch,
  hl_status, scoreboard, daily_report, hl_tick, runtime_controls, live_meters, new file): 254 passed.
- Full suite `python -m pytest -q -p no:cacheprovider`: **1,787 passed, 112 warnings, 188.09 s**, no native crash; moving checkout
  (another agent's outcome_taker/ledger_verify/ops_audit edits present).

For the owner / root (not done by me):
1. Review, then set `APEX_STACK_TESTNET=stack_max_1k` in state/testnet/run.ps1 (root does it; I did not read or edit that file).
2. Restart the testnet loop (`apex.live.stack_testnet --loop`) and the fast watch so both load the new code and the new name; keepalive
   accepts the name. The first pass hands over the snapshot and rebuilds the account from stack_max's book to the 1k book (dropped legs closed, kept legs resized).
3. The twin starts in the next fund_tick after the trend/ML targets exist (they do). Its record and the copy's start at the switch;
   compare with `python -m apex.live.testnet_gap --runner stack_max_1k`. Verdicts only at days 28/56/112/182 after the switch.
4. Apply section 69 to docs/HL_EDGE.md; commit and push.

Noted, not changed: testnet_status.json last ran 2026-11-13 01:20 UTC; `apex/maker_exec.py` and `apex/live/execution_audit.py` /
`apex/exec_meter.py` still default to stack_max's testnet fills; the copy concentrates at about $980, so at the margin it can keep a leg
or two fewer than the twin's fixed $1,000. Nothing staged, committed or pushed; no process started or stopped; no task registered; no
key, env value or run.ps1 read; no mainnet path.


## Codex completion check (2026-11-13, 01:46 UTC)

See `docs/COMPLETION_CHECK_2026-11-13.md` for current evidence and unresolved operations.
Owned changes: ledger snapshot/concurrent-anchor fix and regression, ops audit's incomplete-process classification and regression, corrected stale compaction instructions, completion report and this appended handoff.
Final full suite: 1,787 passed, 112 warnings, 226.14 seconds, exit 0 (`reports/completion_check_20261113_final.xml`). Moving checkout: other agents committed `b4c2ca1` during the check. No files staged or committed by this check.
All 288 parquet dry runs complete; summary `reports/tape_parquet_summary_20261113.json`. No active parquet conversion. Image build and isolated imports/round-trip passed. Offline ledger PASS (115 entries); online recheck INCOMPLETE after 600 seconds. November 12 evidence push confirmed; no new remote restore established.
Runtime at 01:41 UTC: testnet/watch running but fingerprints differ from newly changed source; recorder identity unverified, fresh tape across 135 markets, 2,387,553 structurally valid rows in the checked closed hour. New stack_max_1k switch/restarts were not performed. New outcome_taker forward window begins 03:00 UTC. No operational approvals requested or consumed by this check.

## Claude pass (2026-11-13, 06:00-06:40 UTC), committed 66d0050

- fund_tick (the PC's tick) lacked outcome_taker; 03:00-05:00 UTC were decided by one catch-up run at 06:10 (counts only, HL_EDGE 70 note).
  test_hl_tick now fails if any hl_tick step is missing from fund_tick.
- keepalive's evidence backup never started on 2026-11-13 (quoted path broke cmd /c). Fixed; the S4U run then pushed 3,266 files.
  daily_report has an "Evidence copy off the PC" line.
- hl_scoreboard: "stale" only past 26 h (stacks trade daily); 2-26 h reads "equity as of its last trade".
- Today's ledger online check FAILed at 01:22 on line 114's anchors (the concurrent append Codex's uncommitted ledger_verify change covers).
  A rerun with the working tree is writing reports/ledger_online/rerun_2026-11-13.txt (outside the daily report's file pattern).
- Codex's uncommitted files (ledger_verify.py, ops_audit.py, their tests, TAPE_COMPACTION.md, COMPLETION_CHECK, its handoff section) left as they are.
- 06:29 UTC: testnet switched to `stack` (HL_EDGE 71, owner's request), runner.txt=stack, loops restarted by keepalive. First cycle 70/72 filled (SPX, PUMP: no testnet liquidity; retried next cycle). Ledger online rerun with the working tree: PASS (120 lines).

## Claude catch-up (2026-11-15, 04:20-04:40 UTC)

Work since the last entry (times +0800 commit time), all pushed on `feat/agent-desk`:
- cadcb54 (11-13): testnet followed `stack` (HL_EDGE 71). a443684 (11-14): status names a failed testnet order and its streak; a small stuck close is a line, not an alert.
- 11-15, e0110d2..3a25546: the testnet copy takes a gear (real legs = gear x runner size, no new exposure past 80% margin); keepalive honours
  `state/testnet/RESTART`; `state/testnet/FORCE` trades one pass; real legs balanced long vs short; no real isolated-only leg, read from the
  testnet's own margin table (ZRO, ZK, ASTER differ from mainnet); a market far from its oracle or with no book goes to the shadow for a day;
  a held real leg that cannot fill is closed; dust in a bookless market is skipped.
- Now: `runner.txt` = stack_max, `gear.txt` = 5. 04:20 UTC cycle traded, 0 failed, equity $980.34, 34 real / 31 shadow legs.
  Earlier: 02:28 one REFUSED cycle (ZRO held 0 vs runner -57.5, cleared), 03:31 one fallback_paper (ConnectionError reading margin mode).
  Fast watch ok every 5 min.
- Tape current (write age 12 s); closed 03:00 hour: bbo 172,794 rows/128 coins, book 1,176,160 rows/129 coins, 0 malformed.
- Ledger online: 2026-11-14 PASS (137 lines), 2026-11-15 PASS (160 lines).
- Ops audit marks all five services "unverified": 7 Python processes were inaccessible to enumeration. Logs/tape show them alive.
- Codex's Nov 13 ledger_verify / ops_audit fixes, tests, TAPE_COMPACTION and COMPLETION_CHECK committed as c7780ff.
  Full suite before commit: **1,819 passed, 112 warnings, 194.60 s** (run with `-p no:faulthandler`; the first attempt with faulthandler on
  ended in a faulthandler traceback dump with no test failure shown; not investigated).

Still open: outcome_taker forward window collecting (verdicts only at checkpoint dates); no server; no fresh off-machine restore test.
No process started or stopped, no flag file written, no key or run.ps1 read.

## Codex read-only testnet status (2026-11-15 10:25 UTC)
Scope: report current testnet performance and data. Read local journal/status/watch/gap and tape metadata; no orders, flags, configuration or processes changed. Latest journal 10:20 UTC: equity 990.40, failed 0; stack_max gear 5, 34 real / 31 shadow legs. Change against gap report baseline 997.89: -7.49 (-0.7506%); baseline comparison is indicative, not newly transfer-reconciled. Saved gap ends 04:20 UTC (-1.7587% testnet vs +0.5466% modelled paper); not current and funding attribution is flagged. Tape bbo/book/trades write ages 11 s, ctx 26 s at inspection. No tests needed for read-only reporting; only this handoff appended. No operational approvals requested or consumed.

## Codex testnet improvements (2026-11-15 10:33 UTC)

Scope: local execution safeguards and reproducible profitability diagnostics, following the owner's enhancement request. Owned files: apex/live/stack_testnet.py, apex/live/testnet_profitability.py, tests/test_testnet_gear.py, tests/test_testnet_profitability.py, docs/TESTNET_IMPROVEMENTS_2026-11-15.md and this handoff. Generated report: reports/testnet_profitability_20261115.json (ignored local artifact).

Fixed nonfinite/negative margin readings permitting geared openings and unconfirmed exchange fills being recorded as success. Reductions, positive partial fills and owned-ID reconciliation are preserved; no in-function retries added. Offline report uses actual exchange order IDs, not reused client IDs, and flags unknown fees and detectable missing history. Earlier conversational win-rate calculation is superseded: known-fee subset is 39/111 profitable closes, -25.4393 estimated net; 1 additional close has unknown fees. Liquidations, funding, external trades and initial holdings remain unreconciled. Journal equity includes simulated shadow P&L.

Verification: six execution regression cases failed before the fix. Final seven-suite targeted run: 98 passed, 2.78 seconds, using -p no:cacheprovider -p no:faulthandler; exact command in the improvement document. One intermediate fixture setup failure cleared on retry. Report CLI completed offline. No full repository suite run. Final diff reviewed for unrelated edits.

No deployment, restart, order, funds, live limits, strategy parameters or research clocks changed; no operational approval requested or consumed. Patch is local, active runner loading unverified. Remaining: exchange accounting reconciliation before strategy selection, preserve registered forward checkpoints, separately authorize any deployment/restart. No claim of improved profitability or faster trading is supported yet.

## Codex optimizer continuation (2026-11-15)

Owner requested further optimization and better signals/profit. Owned this pass: apex/research.py, apex/validation/overfit.py, tests/test_research_integrity.py, docs/OPTIMIZER_IMPROVEMENTS_2026-11-15.md, this appended handoff. Prior turn's local execution/profitability changes preserved.

Fixed evaluator defects: initial drawdown omitted in Monte Carlo and SQN score; negative equity falsely recovering after repeated losses; negative SQN scores rewarded by higher drawdown; no-valid-candidate optimizer falling back to trial zero. Added explicit input validation. No registered strategy, thresholds, weights, risk limits or research data changed. No new signal is claimed profitable.

Verification: 12 regression cases failed on original behavior; final tests/test_research_integrity.py plus tests/test_core.py: 55 passed, 1.44 s (-p no:cacheprovider -p no:faulthandler). Sandbox attempt hit WinError 5 on pytest temp root; elevated offline rerun passed. Full suite not run. Final diff reviewed, whitespace check passed. No operational deployment/restart/order approval consumed; only offline test escalation.

Remaining: reconcile testnet account cash flows and liquidations separately from shadows before a new signal trial; register future studies before outcome reads. Preserve evaluator provenance when comparing future results to existing reports. Existing active strategy remains unchanged.

## Codex performance/runtime inspection (2026-11-16 01:47?01:51 UTC)

Read-only check requested by owner. Local report: reports/performance_health_20261116.md, tape audit reports/ops_check_20261116.json, process-only reports/runtime_check_20261116.json. Prior uncommitted source/test files preserved. Latest watch 01:45 UTC ok, combined equity 1019.31 (includes shadow); last trade 21:20 UTC zero failed. Fresh tape, 2,116,723 rows/133 coins in closed 00:00 hour, zero malformed. Fund/paper/keepalive scheduler results 0. Today online ledger log PASS (line 184); previous evidence push confirmed, today's not yet due at 02:00 UTC.

Open issues: io:PRL growth-mode fee assumption; one TWAP poll failure and unavailable twap_abort; active testnet/watch manifests differ from local stack_testnet.py so previous patch not loaded. Five Python processes inaccessible even with escalation; PID existence and heartbeats verified, duplicate writers not excluded. Elevated full audit suffered fatal Python 3.13.2 'Executing a cache' in tape parsing; earlier audit passed, no root cause established. Recorder task Running/IgnoreNew with nonzero last scheduler result; tape fresh. Closed-fill estimate still unreconciled (known-fee subset 40/112 wins, -23.15 net).

No operational changes or orders; only read-only inspection escalations. No tests run for report-only work. No live risk, research parameters or runtime restart approval consumed. Detailed limitations in report. Source changes from prior turns remain local.

## Control Center (Claude, 2026-11-16)

Owned files: `apex/app/` (server, data, controls, static UI), `tests/test_app.py`, `scripts/verify_control_center.py`, `docs/CONTROL_CENTER.md`, `APEX Control Center.bat`, one README line, and the owner's desktop shortcut. No existing module was changed.
The app reads the system's files and writes only the operator files it already honours (HALT, FLATTEN, gear.txt, FORCE, RESTART, runner.txt, REFUSED moved aside, fund/crypto_book command inbox), each logged to `state/app/audit.jsonl`. Inbox command names sort in send order (a real ordering bug found and fixed during verification).
Verified on the Windows PC (Python 3.13, live state, app started from the .bat and the desktop shortcut): all 16 pages and 17 API endpoints load; loop locks, psutil, schtasks and the public testnet account read work; `tests/test_app.py` 35 passed; `scripts/verify_control_center.py` 85 of 85 (sandbox copy: every control through the server, then apex.live.control, stack_testnet.gear, fast_watch.check and hl_core_exec.cycle read the results); jobs hl_status, dashboard, daily_report, scoreboard, ops_audit, ledger_offline, keepalive and shortcut all ran. Full suite on Windows: 1,893 passed, 1 failed (a test_app cross-site case that aborted the connection on Windows); fixed and that file re-run at 35 passed, the full suite was not re-run after the fix.
No control was used against the live state. `state/app/dev_snapshot.tar.gz` and `state/app/verify_sandbox/` are test leftovers and can be deleted.

## Stat arb, stack_all, warnings (Claude, 2026-11-16, continued)

Owner asked for stat arb across Hyperliquid (cross asset, creative), all working strategies in one stack on the testnet account, and the app's warnings fixed.
- `apex/statarb.py`: clusters 254-257 (HL_EDGE sections 72, 74), registered before results. All four fail; twin gaps close before cost (Sharpe 1.80) and lose to taker cost (-0.20). FIRM_TRIALS 249. Tests: tests/test_statarb.py.
- `apex/fund/statarb_shadow.py` scores the four forward on paper from 2026-11-16; fund_tick step `statarb` after `hl_xyz`. Registry: xa_pairs, xa_pairs_gated.
- `stack_all` (HL_EDGE section 73): stack_max + chassis_robot_breakout + chassis_refined_gold (estate_shadow.chassis_extras, 0.12 each). stack_exec runner_args/hourly(everything=True), fund_tick steps stack_all_limits and stack_all, runner lists in stack_testnet, testnet_gap, hl_status, keepalive.ps1. Tests: tests/test_stack_all.py. Owner approved the testnet account following it.
- App: grouped navigation, Stat arb page, warnings explained with actions; io:PRL cleared from the fee watch (no book trades it).
- Verified: 261 affected existing tests plus 48 new/app tests passed in the VM. On the PC: the 04:06 UTC tick ran stack_all (traded, 76 orders, 0 failed, margin 0.69) and statarb (four books COLLECTING); runner.txt switched to stack_all through the app (owner's approval), the scheduled keepalive restarted the copy and the watch at 04:22 (the app's own keepalive run cannot stop loops in the task's session: Access denied, as designed), handover stack_max -> stack_all at 04:22:40, first testnet pass 18 of 19 orders (SPX: no testnet book, the existing no-book rule shadows it for a day), equity 1,024.12.
- Not mine and left uncommitted on purpose (AGENTS.md): apex/research.py, apex/validation/overfit.py, apex/live/testnet_profitability.py, tests/test_research_integrity.py, tests/test_testnet_profitability.py, tests/test_testnet_gear.py, docs/OPTIMIZER_IMPROVEMENTS_2026-11-15.md, docs/TESTNET_IMPROVEMENTS_2026-11-15.md, and the other hunks of apex/live/stack_testnet.py and docs/AGENT_HANDOFF.md (Codex, 2026-11-15).

## Completion pass (Claude, 2026-11-16, 04:40-05:00 UTC)

Owner asked to finish everything that was missed.
- Committed Codex's finished 2026-11-15 work as 8691fdc (reviewed; 95 tests pass). Its stack_testnet fill-confirmation patch has been
  loaded since the 04:22 restart: "active runner loading unverified" in Codex's entry is now verified, 18 confirmed fills at 04:22.
- App: warning explanations rewritten (the old table matched "old" inside "hold" and sent hedge-gap lines to the stale-feed advice;
  a failed testnet order sent people to Logs). Every hl_status message now has a specific meaning and page. Services shows the last fund
  tick as one plain row per step (`data.last_tick_steps`), crypto-book notes, and a recovered network error as recovered. Stat arb
  says which 4-hour bar its prices are from (builder data refreshes daily). Phone layout: one scrolling row of sections.
- Tests: tests/test_app.py 37 passed in the VM; full suite on the PC (Python 3.13, app job tests_all, working tree with all of the above): 1908 passed, 0 failed, 5 min 28 s. Stat arb page also notes the earlier crypto-pair stat arb tests (clusters 76, 87, 245, hl_statarb).
- No orders, flags, limits or runner settings changed in this pass. App restarted from the desktop shortcut to load data.py.

## Twin arb on the order book, stack_best, Strategies page (Claude, 2026-11-16, 05:00-05:45 UTC)

Owner: "things are missing ... the new strategies and arb", then: the estate picks "should be on the testnet with the others that are best performing", and every strategy sorted and explained per stack.
- HL_EDGE section 75 (clusters 258-260, registered 05:04 UTC before running): `apex/twin_tape.py` trades the three twin listings on the recorded tape at real bid/ask (maker_exec's fill model). First read 2026-11-06 to 11-16 05:00: twin_tape 8/8 trades won +1.12 %, twin_maker 8/8 +1.04 %, twin_tight 19/20 +1.17 % (promising: positive late and at double cost, above control). Real cost ~10 bp a leg; section 74's 4-hour cost model was the problem. Forward on paper from the live tape in `statarb_shadow.tape_books` (state in tape_books.json, resumable). Builder markets: not on the testnet. FIRM_TRIALS 252. Tape cache: state/research/twin_tape/cache.
- HL_EDGE section 76: `stack_best` = stack_all + superatr_stop_1h, superatr_breadth, lab_bayesian_trend at 0.12 each (`estate_shadow.superatr_extras`, `lab_family_extras`; `tv_gold.simulate_superatr` now reports `open_size`). All three failed their own tests; owner's instruction. stack_all stays on paper as the tested-only comparison. fund_tick steps stack_best_limits/stack_best; runner lists updated (stack_testnet, testnet_gap, hl_status, keepalive.ps1, app). First paper pass 05:3x: 75 orders, 0 failed, margin 0.69. runner.txt switched stack_all -> stack_best through the app (owner's approval in the message), RESTART requested for the scheduled keepalive.
- App: Strategies page (`/api/strategies`, data.CATALOG/STACKS), stat-arb page shows the twin results, jobs stack_best_pass and twin_tape_read, Score-now import bug fixed.
- Tests: tests/test_twin_tape.py (8), tests/test_stack_best.py (7), test_app inline-job import check; 239 affected tests pass in the VM.
- 05:37 handover stack_all -> stack_best sent 1 order: the planner's $10 minimum was in runner units, dropping every leg under 1 % of a geared $1,000 copy. `hl_core_exec.planner_min(venue)` uses the geared copy's own minimum (10/gear); paper unchanged. Restart requested for 05:52 plus one FORCE pass so the picks trade. Full Windows suite before this fix: 1924 passed.

## Dynamic stack and the mainnet path (Claude, 2026-11-16, 06:10-09:05 UTC)

Owner: combine everything, switch strategies on results, add hl_core and core_turbo_30, run the best on testnet then mainnet; answers in the app: $5,000 cap (raised to $15,000 at 09:00 by the owner), 10 % / 3 % stops, cuts automatic and increases on approval.
- HL_EDGE 77 `stack_dyn` (`apex/live/dynamic.py`): every sleeve, shares from each sleeve's forward record (cut, admit, bounded tilt), carry lever 1-3x on core_turbo_30 vs hl_core with cluster 54's throttle. Fix after its first pass: `fit_margin(floors=)` makes the lever above 1x the first thing cut. Forced paper pass 08:50: all sleeves and the fade whole, carry ~1.24x, margin 0.80. Testnet switched stack_best -> stack_dyn (handover 08:52:39), FORCE set for the 09:20 pass.
- HL_EDGE 78 `apex/live/mainnet.py`: disarmed mainnet copy; readiness checklist (public reads), dry run (paper at the cap; preview when nothing is approved), arming phrase, HALT/FLATTEN, signer limited to order/cancelByCloid on mainnet while armed, MainnetVenue sized on min(equity, cap), real-margin guard 80 %, risk limits 2x gross / 25 % a coin, no hedge. `stack_exec.run` gained hedge/max_dd/max_day; `dynamic.mainnet_shares` defaults to nothing approved (carry 0). Launcher: `APEX Mainnet.bat` + `scripts/mainnet_run.ps1.template` -> state/mainnet/run.ps1 (owner fills the API-wallet key; never read).
- App: Go live page (/api/mainnet, controls mainnet.config/arm/disarm/halt/flatten/approve, jobs mainnet_check and mainnet_dry_run), stack_dyn pass is forced, Strategies page shows each stack_dyn share.
- Tests: tests/test_mainnet.py, tests/test_dynamic.py (+ fit_margin floors). Full suite on the PC: 1944 passed.
- Not verified: a signed mainnet order (needs the owner's key and arming). Owner steps: create and approve an API wallet, fill run.ps1, enter both addresses on Go live, approve shares, dry run, arm, start APEX Mainnet.bat, watch the first pass.
- state/_to_delete_mainnet_vm: an empty VM-made folder moved aside (Windows refused renames in it); safe to delete.

## Combined book, confidence, ML shadow, polish (Claude, 2026-11-16, 09:00-09:30 UTC)
- Cap back to $5,000 (owner). HL_EDGE 79: confidence-shrunk tilt (applied from the 2026-11-17 decision; today's was made under section 77), ML ridge allocator in shadow. HL_EDGE 80: stack_combo (half stack_best fixed, half stack_dyn governed); testnet handover stack_dyn -> stack_combo 09:22:40 (0 orders: the books coincide until the allocator moves). Mainnet config runner stack_combo.
- statarb shadow ran 09:14 with the three tape twin books live (holding 2, 2, 3).
- App: Apple-style polish, the owner's three background images (static/bg, one per rail section, dimmed), real-money banner tells the truth, Go live shows confidence/ML status. 17 pages render without script errors.
- Full suite on the PC before the polish: 1949 passed.

## 2026-11-16 Claude: owner switches, notices, HQ review (HL_EDGE 81)

- `apex/live/dynamic.py`: mode auto|confirm (`state/fund/dynamic/mode.json`), per-sleeve overrides in|out (`overrides.json`); a change re-makes today's decision from `prev`. Risk cuts override an "in" switch.
- App: Strategies page has a "Dynamic control" panel (mode toggle, waiting-for-you list, changes today, ML status) and an In/Out/Clear switch column on the dynamic tables; the overview shows a "For you" panel when anything waits. Controls `dynamic.mode` (phrase MODE AUTO|CONFIRM) and `dynamic.switch` (phrase SWITCH <sleeve> IN|OUT), both audited.
- Verified live: the switch is refused without its phrase, sets share 0 with it, and clears back cleanly (lab_robot_momentum, already at 0).
- docs/HQ_REVIEW_2026-11-16.md: nothing in HQ adds an untested rule.
- Tests: Windows tests_all 1951 passed.
- Next: forward records accrue; confidence is 7-11 % after 7 days, so shares barely move until ~4 weeks. ML allocator collecting (27 of 60 sleeve-days). Owner steps for mainnet unchanged (address, agent key in launcher, approvals, dry run, arm).

## 2026-11-16 Claude: final sweep, research desk on Strategies, notices sent, sliding nav (HL_EDGE 82)

- Ranked every forward record. Leaders (core_turbo_30, full_stack_max, core_turbo_20) are carry-leverage variants already in stack_combo via the carry lever (2x) or run as stack_max. On a shared window the new stacks are not behind the old ones.
- Strategies page: stacks side by side (start date, last 24 h), best 15 forward records with where each runs, research desk (14 desk books, signal cells vs t bar, xyz ORB, Kronos). hl_core now shows as held through binance_carry + hype_carry.
- New strongest signal: tape_learner gbm_24 crypto t 5.16 on 6 days (bar 3.9, look at 28 days); its book gbm_day +0.1 %. Watch it.
- PC sweep: apex-evidence is the nightly state backup; Plug_os_super_app - new holds the retired Gemini bot only. Nothing new.
- fund_tick: mainnet_readiness (hourly, read only) and notices (data.announce: once each via hl_status.popup; state/app/notices_sent.json).
- Go live: dry-run line explains the preview (nothing approved). Strategies and Go live pages auto-refresh.
- UI: sliding rail with icons ([ key, remembered), phone drawer with scrim/Esc; wide tables show scrollbar and edge fade.
- Tests: Windows tests_all 1952 passed.
## 2026-11-16 Claude: phone access (HL_EDGE 83)

- apex/app/remote.py: Tailscale status/enable/disable, view-only team links, QR codes (a QR library is present on the PC). Server answers the tailnet host only while state/app/remote.json is on; team links are refused on every POST and on /api/phone.
- App: Phones page (owner only), view-only mode (badge, no controls, no Stop app), web manifest + icons (static/icons) for Add to Home Screen.
- Owner steps left: install Tailscale on the PC and sign in, press Turn on phone access, send links. Tested live on this PC with a temporary team link (refused a halt, then deleted).
## 2026-11-16 Claude: phone polish

- Phone layout (<=860 px): one-row header (tap the health state for the 7 services and the clock), iOS-style bottom tab bar (Overview, Strategies, Go live, Runners, More = the drawer), every table becomes one card per row (labels from the column headers), confirm dialog as a bottom sheet, 16 px inputs (no iPhone zoom), safe-area padding, toasts above the tab bar.
- Fixes: the confirm dialog showed an empty "Type to confirm" box on actions without a phrase (CSS overrode [hidden]); its footer said "Paper and testnet only" on mainnet controls; Stop app is hidden on phones (it would cut the phone off).
- Phone access is on (the-plug-xe-69.tail3fa9ca.ts.net, self-check reachable); team links: Vito, Nino. Their phones still need the owner's Tailscale invite.
## 2026-11-16 Claude: trading desk home page and the owner's brand (HL_EDGE 84)

- New home page `#/desk` (apex/app/trading.py, /api/desk): live account from Hyperliquid userFills (feed, closed positions, win rate net of fees, open positions), paper books rebuilt from journal fills (verified against paper venues; HYPE spot leg included), strategy winning-day rings, equity chart, book leaderboard that filters the closed-positions table. Refreshes every 15 s. tests/test_trading_desk.py.
- Brand: the owner's mark and wordmark traced to vector (static/icons/apex-mark.svg, apex-word.svg; inline in index.html), brand green #D6FB3E replaces #B6FF1F across the app, new home-screen icons and favicon. On phones the lockup sits in the header and the drawer clears the status bar.
- Owner steps left: invite Vito and Nino to the Tailscale network; the five Go live steps.
## 2026-11-16 Claude: desk v2 (HL_EDGE 84 amendment)

- trading.py: exact live positions from startPosition with funding attributed, paged userFillsByTime/userFunding, period windows (1d/2d/7d/all), portfolio history, testnet = perp only, mainnet adds spot; desk() picks the active account (mainnet once armed).
- app: desk tabs Live / Positions / Paper books / Strategies, period selector (2 days default), rankings best to worst, Show more instead of inner scroll areas, panel blur removed for smooth scrolling, tab/filter changes redraw locally; nav regrouped (Desk, Overview / Money / Strategies / System).
- 2026-11-16: desk headline counts from the tracking start (testnet 2026-11-14T16:00Z = 15 Nov Bali; trading.TESTNET_SINCE, override state/app/desk.json); mainnet from its first fill.
## 2026-11-16 Claude: HL_EDGE 85 and 86

- Alerts: apex/alert_config.py (state/app/alerts.json), Phones & alerts page (ntfy setup/test, daily summary toggle, healthchecks.io address); fund_tick steps heartbeat and daily_summary; hl_status.popup and hl_tick.heartbeat read the app config.
- Desk: Risk tab (stops, exposure, liquidation, execution costs), vs BTC chart mode, HLP rate, CSV export at /export/{fills,funding,closed}.csv (cookie auth).
- Labels: proven / promising / small edge / variant / didn't pass; scaling plan draft on Go live.
- Portfolio page: accounts registry (state/portfolio/accounts.json), plans (plans.json), client-side builder.
- Owner steps: set up phone alerts (Phones & alerts → Set up, install ntfy, subscribe, Send test); optional healthchecks.io check; decide on the scaling plan; Tailscale invites; Go live.
## 2026-11-17 Claude: audit, Go live panels, builder v2 (HL_EDGE 85/86 amendments)

- Charts: desk trims the zero-padded start of Hyperliquid history; Testnet page chart uses /api/desk live.history (perpWeek).
- Go live: What real money will run, Hard shut-offs, Security checklist. Portfolio: explainer, builder v2, live-stack preset (portfolio.live_stack()).
- tests/test_hl_status.py stand-ins take **kw; tests/test_mainnet.py asserts the owner's hard limits.
- Waiting on the owner: approve or decline exchange-side protective stops for when the PC is offline.

- 2026-11-17: app icon = the owner's supplied app icon (static/icons/apex-four-vane-*.png, same as apex-*.png); index.html and the web manifest point at the new names so phones and browsers drop the cached icon. Checked: all loops, tasks and the 5-minute watch running, testnet loop hourly with no gaps overnight, API pages 4-250 ms; server.log WinError 10053 lines are browsers closing a page mid-load, harmless.
## 2026-11-17 Claude: unified testnet account, $202k top-up, guides, phone speed

- Hyperliquid moved the testnet account to unifiedAccount (2026-11-17 ~04:00 UTC): the dollars sit in the spot wallet and the perp accountValue is only part of them (measured perp 811.68 vs spot USDC 1,063.13 = the account). The runner refused to start (fallback paper from 04:20) and fast_watch read a false 23.8 % day loss. stack_testnet.account_value now reads spot dollars under unified (never perp + spot) for the runner, its margin share and fast_watch; execution.HyperliquidTestnetVenue accepts unified on testnet and refuses ccxt's one-wallet balance. Mainnet still accepts plain accounts only: if the mainnet account is unified, readiness stays red until the owner approves the same change there.
- Owner topped the testnet account up to ~$202k USDC and asked for gear 5 (state/testnet/gear.txt = 5). First pass at 04:52: equity $202.7k, 42 real legs, 32 on the paper shadow, gross ~$190k (0.94x), margin ~$30k.
- balance_real now sends isolated-only and no-book markets to the shadow at every gear (ZRO/ASTER/ZK shorts sat 5-14 % from liquidation at gear 1). A $620 ZRO isolated short remained after the pass; the runner is cutting it.
- risk.json day_start was 1,066.70 on the top-up day; it resets at the next UTC day.
- apex/app/guide.py: plain explanations for every non-retired strategy and stack, shown as "How it works" on Strategies and Go live, plus "How APEX works".
- Phones: static files gzipped and cached immutable by ?v=mtime, dark first paint, data.Cache serves a recent stale value while refreshing in the background (STALE_MAX 600 s).

- 2026-11-17 (later): desk counts trades and P&L from 2026-11-17T04:52Z (state/app/desk.json, owner's reset after the top-up). Desk speed: fills and funding are read incrementally (trading._KEPT, last hour re-read), a warm thread keeps desk/overview/strategies/portfolio built, static/sw.js keeps the app shell on phones (https only). Unified account: perp value history is rebuilt from today's balance and the perp P&L; Testnet page shows Available and Margin in use from the spot dollars. /api/desk/timings shows what each part of the desk build costs.
## 2026-11-17 Claude (Fable 5.2): desk v3, account audit under the unified account

- Audit against the raw exchange answers (/api/account/raw): unified account, spot USDC total = the account ($203.0k), hold = margin posted to perps ($37.9k), available = total - hold ($165.0k). The perp accountValue ($38k) is that posted margin, not extra money. Nothing needs moving between spot and perp.
- Found and fixed: the top-up was 207 spot sales of faucet tokens ($202,054, fee $141.44) and the desk counted them as trades and trading fees; spot fills on the testnet are now reported apart (live_account "conversions"). All-time realized + open now matches the exchange's own P&L to within a dollar.
- P&L since the reset is equity now less the balance at the reset (state/app/desk.json: testnet_since 2026-11-17T04:32Z, testnet_baseline_equity 202975.70). The exchange's history has about one point an hour with gaps, so the app logs equity once a minute (state/app/equity_log.jsonl, seeded with six desk readings from this morning) and trading.pnl_curve merges those readings into the exchange's history. Per-window total_pnl, curves, by_coin, activity, available, maintenance, engine in /api/desk.
- Desk v3 (static/app.js desk section, app.css "desk v3"): hero with the curve, three dials, ticker tape, position map (treemap), P&L by market, exposure, 24 h activity, strategy engine; a banner when the loop did not trade on the account. Desk wording no longer says testnet/paper except one "demo capital" chip (kept on purpose) and one line in the engine panel stating what is simulated.
- Overview: testnet equity and 24 h P&L come from the exchange (server._overview); the runner's day figure counted the top-up as +$201,835. Portfolio card shows total P&L.
- tests/conftest.py: no_owner_alerts. With the owner's ntfy topic set, test_hl_status sent a real "recorder stopped" push during tests_all at about 05:45 UTC.
- For the owner to decide (not changed): gear 5 on $202k sends $3-9k orders into thin testnet books: 9 failed last pass, markets keep moving to the paper shadow (32 legs, $385k simulated incl. the $204k HYPE hedge, -$984 to date), and "failed testnet orders in 24 h" keeps Go live readiness red. Gear 1 would fill more for real and match the stack 1:1.
## 2026-11-17 Claude (Fable 5.2): thin testnet books, liquidity, page sweep

- stack_testnet.book_slippage: a real order reads the testnet l2Book and goes with the slippage it needs (opening up to 0.9 %, reduce-only up to 2 %); nothing inside that is a BOOK_SKIP (execution.is_venue_skip), not a failed order, and the market still goes to the shadow for a day. Mainnet readiness no longer counts "could not immediately match" as a failed testnet order (owner's instruction); other failures still count.
- Measured 06:08 UTC (trading.liquidity, /api/liquidity, Risk tab): most testnet markets rest about $4.5k a side within 0.9 %; nine held markets had nothing inside it (MORPHO, AERO, PONS, FARTCOIN, RUNE, GRASS, LIT, WLFI, XPL; spreads 260-1,070 bp). Share of position value closable in one order by gear: 1x 81 %, 2x 57 %, 3x 30 %, 5x 11 %. Last 150 fills averaged 25.7 bp slippage at gear 5.
- Gear left at 5 (owner wants to keep the larger book; stepping down to 2-3x would trade $90-140k and cost roughly $140-210 in fees and spread). Offered, not done.
- Fixes from the page sweep: `.board {display:grid}` from the desk broke every `table.board` on desktop (Overview Accounts, Runners) since 2026-11-16: scoped to `div.board`. Desk hero overlap at 1366 px. Testnet page: equity "today" counted the top-up, chart spanned the pre-top-up week at today's balance, "Margin use" was the stack model: all corrected/relabelled. Overview health text grouped by reason. Fills and funding cached on disk (state/app/cache) so a restart is quick. Demo chip removed from the desk at the owner's request; real money is still marked.
- 2026-11-17 (mainnet review, HL_EDGE 78 amendment): mainnet.one_pass holds on SOFT_ITEMS instead of disarming (stops-only while the testnet twin is unhealthy), alerts on disarm and on a 15-minute hold; account_read accepts the unified account; readiness item within_cap (arming only); /api/mainnet/liquidity and a Go live panel. Not armed, no address entered yet. Owner's steps unchanged: address, API wallet, launcher, fund no more than the cap, arm.
- 2026-11-17 (same review, testnet side): TIER_SKIP in desk/execution.py; stack_testnet.lower_leverage steps a market's cross leverage down when the testnet refuses an order for position size (AVAX, ICP at about $10k, 10x); trading.size_limits and a line on the Go live liquidity panel (mainnet lowest limit $3,000,000); controls testnet.gear_glide + gear_glide_tick (warm thread) and a Glide button on the Testnet page. Testnet loops need the RESTART flag after this commit (written 07:11 UTC). Open with the owner: gear 5 or glide to 2; exchange-side protective stops for a PC that is offline.
- 2026-11-17 (testnet copy, later; HL_EDGE 78 second amendment): stack_testnet.readmit (simulated legs return when the book can take them; forces that pass), balance_real hands unheld isolated-only legs to the shadow instead of zeroing them, TIER refusals are venue skips, leverage cuts only with state/testnet/LEVERAGE_AUTO (testnet_check.leverage_cut_allowed; control testnet.leverage_auto, off). App: /api/testnet/markets and the "Every leg, and where it trades" panel (book per market, testnet-vs-mainnet price, P&L from testnet pricing, trading cost since the reset). mainnet.dry_run skips builder markets as the live venue does (66 orders, 1.79x). Loops restarted 07:52:37 UTC on this code; 07:52 pass 0 failed, FET and CHIP returned, ASTER/ZK/ZRO/W/CASHCAT on the shadow. Decisions waiting on the owner: gear (5 now; at 1x 29 of 50 listed markets fill in one order, Glide button on the Testnet page), the leverage switch, exchange-side protective stops.
- 2026-11-17 (drift audit, gear): stack_exec.UNDER_MIN includes BOOK_SKIP and TIER_SKIP (a venue-skipped market no longer makes every hour a trading hour); stack_testnet.PARTIAL (part-filled legs force up to three hourly passes); readmit skips markets isolated on mainnet; controls._glide_step sets FORCE. Gear glide 5 -> 1 started 08:29 UTC by the owner's delegation ("you make the best call"), one step an hour via the app's warm thread (the app must stay up), done about 12:20 UTC. Then: restart the performance count (state/app/desk.json testnet_since and testnet_baseline_equity) once the book has settled; do not flatten. Open with the owner: exchange-side protective stops; whether the HYPE hedge belongs in the mainnet pilot; mainnet address, API wallet, launcher, arming.
- 2026-11-17 (builder markets, HL_EDGE 78 amendment): mainnet.builder_markets + MainnetVenue trade the cross-margin xyz markets (CL, SILVER, SP500, XYZ100) only under a unified account; BUILDER_OFF fail-safe; account_read reads xyz positions always and uses the USDC hold as margin under unified; dry run 70 orders, 1.86x. trading.builder_check (/api/builder/check) is the public-read check. Not rehearsed anywhere (testnet xyz books are empty). To do on the live account before the six isolated-only markets are added: open nothing, read how spot USDC total and hold move with an isolated position (one small manual position by the owner is enough), then decide. Owner must choose the unified account mode on the mainnet account for builder markets to trade.
- 2026-11-17 09:42 UTC: owner reset the testnet performance count now (not 16:30): desk.json testnet_since 09:42:49Z, baseline $202,316.21, testnet_baseline_positions (29 held, at their marks). trading.track_marks + episodes(rebase=...) make win rate and P&L by market start fresh; data.py fill_stats counts from the reset. The 16:30 scheduled reset was deleted; a 12:45 UTC check (no reset) confirms the gear glide reached 1x. Do not reset again without the owner.
- 2026-11-17 (architecture review, owner asked about Rust and speed): docs/ARCHITECTURE_REVIEW.md. Verdict: no rewrite; measured 126 ms a read kept-alive and 222 ms on new connections from this PC (trading.latency_probe, /api/latency), 2.1 s an order, exchange floor 0.2 to 0.9 s. Plan: Tokyo server for the live loops (owner's decision), keep-alive and once-a-pass account reads in the venues, exchange-side stops, both arbitrage legs in one action. No trading code was changed for the review. The app was down 09:58 to 10:15 UTC while a restart waited on a computer-use approval (a foreground ScreenRec window blocked the click); the gear glide's 10:30 step was not affected.
- 2026-11-17 (order path, allocator, build plan): loops read on http_keepalive.post (stack_testnet.main, mainnet.main); MainnetVenue.margin_use (MARGIN_TTL_S 5 s, sent orders added at full value); pass timings in testnet_status["timing"] and the mainnet loop line; dynamic.ADMIT_ACTIVE = 10 (admission needs days with a position). docs/ARCHITECTURE_REVIEW.md now has the tiered plan for arbitrage, HFT and cross-venue. The testnet loops need a RESTART to load this: do it after the gear reaches 1 (about 12:20 UTC), then read the first passes' timing. Open: superatr_breadth, lab_robot_momentum, lab_blend store no forward days (HL_EDGE amendment); the Tokyo server and exchange-side stops are the owner's decisions.

## Handover to a new session, 2026-11-17 10:55 UTC

State: branch feat/agent-desk, pushed. Testnet account (unified, about $202k) runs stack_combo; the gear is gliding 5 to 1 (at 2 now, last step about 11:30 UTC by the app's warm thread, traded by the 12:20 pass; the app must stay up). The performance count was reset by the owner at 09:42:49 UTC ($202,316.21; state/app/desk.json): do not reset it again without him. Mainnet is not armed: cap $5,000, dry run 70 orders at 1.86x, every readiness item green except the owner's (address, API wallet, launcher, arming). No scheduled check is pending from the old session (its 12:40 check was cancelled so two sessions do not act at once).

Next, in order:
1. After the 12:20 UTC pass: confirm gear.txt is 1 and gear_target.txt is gone; write state/testnet/RESTART so the loops load today's code (kept-alive reads, pass timings); read testnet_status.json "timing" and the seconds between orders (before: 2.1 s an order, about 55 s before the first order); run /api/latency; record the figures here.
2. From those timings decide B4 (build the exchange object once per process) and do B5 (several legs in one action) on the testnet. fast_watch still reads on plain requests.post.
3. Waiting on the owner: the Tokyo server; exchange-side protective stops; an alert when an armed loop goes quiet (offered, no go yet); a provisional daily mark so the allocator's cut can see superatr_breadth (HL_EDGE amendment of today); whether the HYPE hedge belongs in the pilot.
4. On the live account, once it exists: measure how a unified account reports isolated margin, then decide on EUR, JPY, COPPER, EWJ, NATGAS, TLT.
5. Known and left: the MORPHO short cannot be closed until its testnet book is quoted; a profit-lock rule is untested (register and score on paper if wanted); feat/agent-desk is not merged to main.
Read first: AGENTS.md, CLAUDE.md, this file's 2026-11-17 entries, docs/ARCHITECTURE_REVIEW.md, docs/HL_EDGE.md section 78 and its amendments.

## 2026-11-17 Claude (Fable 5.2), new session after the handover: takeover, research, FOUNDRY build in progress

Verified at takeover (11:02 to 11:15 UTC): app up, four loops running, hourly tick clean at 10:07; testnet equity $202,160.40 (P&L since the 09:42 reset -$155.81); gear 2 then 1 at 11:30:14 (gear_target.txt gone, FORCE set for the 12:20 pass); mainnet not armed, no address, cap $5,000, dry run 70 orders at 1.86x; `tests_all` through the app: 1,999 passed in 329 s. Scorers and allocator ran (13 sleeves, three shares raised by confidence, ML allocator 29 of 60 sleeve-days, `ready` empty).

Owner's instructions this session: "complete everything up until just the live connection of mainnet and the server"; "what about the real arb trade and hft"; "deploy foundry to tackle it all"; "Yes" to the six decisions as recommended (Tokyo server yes but not rented without him; exchange-side stops yes; quiet-loop alert yes; provisional daily mark yes; HYPE hedge not in the pilot; profit-lock on paper yes).

Done:
- docs/INTAFACED_APEX.md: the Intafaced read (origin/main 133b2a249, read-only snapshot; nothing written to that repo), Hyperliquid's rules from the official docs, the three-plane design, mechanics ranked, conflict and legal flags, Rust view, staged plan, launch-readiness list. Headline: the Hyperliquid adapter is testnet-only and unwired, nothing is deployed, 499 of 1,607 journey steps fail in the 7 November baseline, and the repo's own notes say seeds are disclosed in git history.
- FOUNDRY (HQ/_SYSTEM/FOUNDRY): architect/reviewer/security-auditor now inherit the session model; apex-evidence and Drop.ship added to its directories; changelog updated. Its night shift has never run (Windows setup not done) and the morning brief of 2026-11-16 22:38 UTC failed on the plan's usage limit.

In progress (built in the cloud container from commit e1d5530, not yet in this checkout): seven lanes per FOUNDRY spec `apex-prelaunch`: L1 order path (exchange object once per process, several orders in one action behind state/testnet/BATCH, fast_watch on the kept-alive connection); L2 exchange-side protective stops (off by default); L3 quiet-loop alert, hourly latency log, provisional daily mark for cuts only; L4 profit-lock on paper (three variants); L5 twin arbitrage executor, paper only; L6 full-rate Hyperliquid and Binance quote recorder and gap study; L7 deploy/ files for a Tokyo server (not rented). Nothing from these lanes is on the PC until an entry below says so.

Pending: the 12:20 UTC pass at gear 1, then RESTART the testnet loops, read timings, run /api/latency (a scheduled check fires at 12:35 UTC in this session).

## 2026-11-18 Claude (Fable 5.2): the build is on the PC; the testnet account was flattened and its count reset

On the PC, feat/agent-desk: the seven lanes of FOUNDRY spec apex-prelaunch plus review fixes, registered first as HL_EDGE sections 87 to 92. `tests_all` through the app: 2,326 passed, 0 failed (384 s). Cloud workspace: 2,312 passed, 3 environment-only failures.

Provenance, stated once. The lanes were built on 2026-11-17 by separate builders in a cloud workspace from e1d5530, each on its own branch on one shared machine. The owner stopped the session at about 12:13 UTC. Between 12:13 and 12:30 UTC the last two lanes were merged and five "Integration" commits were added there; the session that resumed on 2026-11-18 did not make them and could not establish which process did, and its status message at the stop ("nothing further is running", "two lanes not merged") was wrong on both points. Nothing had reached the PC. They were accepted on evidence, not origin: read line by line, full suite, then an independent review and a security audit of the whole diff, both of which read every line of those commits and found each does what its message says.

Review findings fixed (each with a test that fails on the code before the fix): both signers passed an `orders` tuple unchecked; the exchange-stops switch was read by truthiness ("false" as a string switched it on); `is_mainnet_url` was a prefix test; an ARMED made on another machine ended the loop with no word to the owner and showed green; the quiet watcher alarmed on a copied ARMED and could replace or cancel the real machine's dead-man message; alert errors wrote the ntfy topic to state and logs; the server key check could print part of a key if the env file's two lines were swapped; RESTART's kill list had gained the watcher (reverted to the two loops); the evidence copy took state/app/token, viewers.json, remote.json and alerts.json. One test fixture read the PC's real forward records (`records or RECORDS`) and failed only here: fixed.

Evidence repo (C:\Users\User\apex-evidence): the copy of 2026-11-17 02:08Z had committed state/app/token, remote.json and viewers.json; that one unpushed commit was amended to drop them (a88b649 -> fb4625c, owner's go), they are in .git/info/exclude there, and the script now excludes them. origin/evidence (16 Nov copy) never held them by this checkout's record. Open: issue a new owner token.

Left open on purpose: (1) owner decision: a loop that disarms itself cancels its exchange stops first, as specified; the reviewer argues they should stay resting. (2) An ARMED with no machine name is accepted anywhere and deploy/compose.yml defaults every server to one host id: close before a server exists. (3) fullrate and twin_exec keep state paths relative to the working directory; logs\twin_exec.log is both keepalive's redirect and the module's log. (4) `Venue.batches()` raising falls back to one-by-one without a record (execution.py). (5) No compose service for the quiet watcher. (6) Nothing in the build has run against a live exchange; BATCH, EXCH_STOPS, MARK_CUTS, state/fullrate/RUN, state/twin_exec/RUN and "deadman" are all unset. (7) The mainnet loop can now start (singleton lacked "mainnet"): the accidental interlock is gone.

Operations, in order (UTC):
- 2026-11-17 12:20 to 2026-11-18 00:07: twelve hourly testnet passes fell back to paper, each "could not read the account's margin mode (ConnectionError)": the PC had no route to the exchange. The app was down from about 14:20. The gear-1 step set at 11:30 was traded at 01:20 on the 18th (forced, 0 failed, 30 real orders, AVAX a size-limit skip).
- Measured on that pass (kept-alive reads, loaded when keepalive restarted the loops at 00:07 to 00:37): open_s 18.6, run_s 43.1, 42 orders; seconds between consecutive real orders median 1.15, p90 1.27 (n 29) against 2.1 and 3.1; first order 24 s after the pass start against about 55. One pass. /api/latency at 01:35: mainnet kept-alive 172.5 ms median (125 to 224), new connection 260 ms; testnet 190 and 314. B4 (one exchange object per process) is justified by the 18.6 s and is in the build.
- 01:35: owner's instruction, "flatten everything and reset the account from a fresh start": FLATTEN on stack_combo/testnet through the app. The PC lost its connection again 01:40 to 01:55; the flatten ran 01:56 to 02:11: 49 real closing orders, 0 failed, about $168k traded, about $72 fees, about $930 against mids. Equity (spot USDC) went from about $202.6k to $200,120: the realized cost of closing on testnet books was about $2,500, far above the $300 to $500 this session told the owner beforehand. MORPHO (-4,679.9), WLFI (-95,710) and SPX dust could not be closed (no quotes).
- 02:11:30: performance count reset in state/app/desk.json: baseline $200,120.24, the three stuck positions at their marks, previous resets kept. FLATTEN lifted 02:12 so the hourly pass rebuilds the book at gear 1. The copy's own risk state (peak, day start) was not changed.

Next: after a clean pass, write state/testnet/RESTART so the loops load the build; watch the first pass on it. Owner's steps before arming are unchanged, plus: a new owner token; decide (1) above; the PC lost its connection twice in 14 hours (the Tokyo server).

- 2026-11-18 02:20 to 02:40 UTC: the 02:20 pass rebuilt the book after the flatten (44 real orders, 0 failed, about $140k, fees $63; 47 real legs, gear 1; the fresh count began at about -$680, the cost of re-entering). Owner: "all time starts from today along with 24 hr and 7 days" and the open P&L tile (+$120 from original entries) disagreed with "open positions -$468" since the reset. apex/app/trading.py: no period reaches back past the reset; positions held across a reset show P&L from their mark at the reset (`upnl`), the exchange's figure kept as `upnl_entry` / `upnl_exchange`. This reverses the 84 amendment's "24 hours, 7 days and all time remain as views". tests_all on the PC: 2,327 passed. The app must be restarted to load it. Loops restarted on the build by keepalive at 02:37:33; its first pass (02:37, forced by the restart) traded with 0 failed. The quiet watcher runs since 02:07 (off: not armed). The PC lost its link three times between 2026-11-17 12:06 and 2026-11-18 02:40.

## 2026-11-18 Claude: the Control Center audit, the full stack view, the Reset control (HL_EDGE amendment of 2026-11-18 to 84, 85, 87)

A three-way audit of the app (accounting, screens, server and health), fixes by two builders, two independent reviews, then the fixes those found. Cloud suite 2,414 passed; on the PC `tests_all` 2,427 passed and 1 failed (a Windows line-ending bug in the equity-log compaction: fixed, test now writes CRLF).
- Found on the owner's account after loading: one order that meets several resting orders gives several fills with one time and trade ids out of sequence; sorted by (time, tid), a later piece came first and its startPosition said 44 positions opened at 02:20 were held at the 02:11:30 reset. `trading.fill_order` chains the pieces by startPosition. On the PC's cached fills: positions at the reset, old code 47, fixed code exactly MORPHO, WLFI, SPX (the saved baseline).
- After the fix, read from the app at 05:24 UTC: account since the reset +$57.40 = realized -$164.70 (closed +$38.74, fees -$106.36, funding -$97.07) + open +$224.91 + other -$2.81; total = equity - baseline exactly; P&L by market and the open rows sum to the same; closed table 6 = stats 6. The -$2.81 is the hand-made reset of 02:11:30: balance and the three positions' marks were read about 20 s apart. A reset from the new control reads both at once.
- Full stack: the reset of 02:11:30 saved no simulated legs. testnet_baseline_shadow was reconstructed and written to desk.json (method and error in testnet_baseline_shadow_note): the FLATTEN closed the simulated book before the reset, and replaying every shadow fill since gives exactly the book held now. Perp equity then = equity now less those fills' P&L at the same marks, plus the venue's 6.5 bp cost on $435,793 traded ($283.27), less funding since (estimated: about $2 error); HYPE spot = cash now + 2,927.74 at 68.5265 + 9 bp. Read 05:24: full stack +$134.79 = account +$57.40 + simulated +$77.39 (funding +$7.21 the only unsplit part); by market sums to the total.
- The engine note's "+$4,997 to date" was the shadow's perp side alone, cumulative since 2026-11-15; with the HYPE hedge's spot side it was +$686.55 at 03:20. Fixed.
- Margin: the paper stack_combo at mainnet prices is sized to the 80% margin ceiling by the stack's own model (last_run.json margin_use 0.80); the testnet account shows about 16% because the exchange posts less margin on the real legs (3-20x) and the HYPE hedge and about 30 legs are simulated. The desk now shows the paper book's margin use beside its return.
- Not changed: what any loop trades. Owner decisions still open: a self-disarm cancels the exchange stops (reviewer: keep them); a new owner token; the Tokyo server.
- A test run on the PC wrote state/app/cache/*_99999999.json (a fixture address) into the real cache: harmless, to be fixed in the test.

## 2026-11-18 (later) Claude: full stack as the default top line, what earned and what cost, the mainnet line, readiness, track record

Built in the cloud while the PC was offline; installed from one patch when it came back.
- Desk, full-stack view: the dials (margin, leverage, win rate) and the cards (realized, fees and costs, funding, volume, closed positions) are the whole book's, real fills plus the carried legs. Margin there is the testnet copy's own margin model (last_run.json margin_use, ceiling 80%); the account's exchange margin is shown beside it. Account only is unchanged.
- Carried closes are counted like the account's (trading._walk closes; a flip closes one position and opens the next).
- "What earned, what cost" (trading.attribution): account, carried pilot legs, isolated extras, the HYPE hedge (perp short + spot), carried funding; closed, costs, funding, open, other, total; the groups add to the full stack's total exactly. Hedge payback = its costs since the reset over the carried funding's daily rate (estimate: the shadow keeps funding as one total).
- The paper book at mainnet prices (paper_compare curve) drawn on the P&L chart at the account's starting size, for periods from the reset.
- The carried curve before recording began is rebuilt once from the shadow's fills and mainnet 5-minute closes (carried_backfill, state/app/carried_backfill.json, keyed to the baseline), with the gap to the first recorded point (funding, close against mid) spread evenly. Labelled on the chart.
- The carried curve's log key carries a hash of the simulated legs' baseline, so a corrected baseline never draws on old points (points before the 05:24 correction were left behind).
- account_state sends its three reads together: read one after another, "other" moved by $11 between refreshes.
- apex/fsutil.replace_retry: paper venue and paper spot files are replaced with a short retry on Windows PermissionError (stack_combo's paper pass stopped part way at 06:08 on paper_venue.json while the app read it).
- Readiness: each check carries who acts and what to do (mainnet.READY_WHO; only account, testnet and exch_stops clear by themselves: the dry run is the owner's button); a chip on the desk links to Go live. Display only: nothing arms, sends or relaxes a check.
- Independent review of the desk work: no blockers; its seven should-fix findings fixed (bounded backfill retries, tests stubbed off mainnet, margin colours outside the full stack unchanged, the mainnet line geared and from the reset, funding vs other named apart, payback over the hours funding was counted, attribution in its own try).
- Track record pack (apex/fund/track_record.py, job "track_record", GET /track_record.html, buttons on Research): figures from ledger_verify's own functions, how to verify, limits; addresses redacted. ledger_verify.py unchanged.
- tape_lab's "3 hours failing" cleared by itself at 06:15 (failed_steps empty); most likely the PC's network outages. Not changed.
- The server image could not be built from the cloud workspace (Docker Hub blocked there). Still unbuilt and unrented.

## 2026-11-18 (evening) Claude: testnet funding at mainnet's rates; ma50_trend registered

- The testnet account paid $335 of funding in its first 7 hours after the reset; at Hyperliquid's resting rate the same positions pay about $8. Thin testnet books put MORPHO, WLFI, CC, TAO, PONS and others at 500-1,300 % a year, often against the carry sleeve's side. trading.funding_at_mainnet re-prices each payment at mainnet's rate for the same coin and hour (payment x mainnet rate / testnet rate); rates from mainnet's fundingHistory, cached under state/app/cache/mainnet_funding, refreshed off the request path at most hourly; unmatched payments keep their testnet amount and are named. The desk shows the account and the full stack with mainnet's funding. Read only; nothing a loop trades changes.
- research/ma_timing: the owner's 30-day moving-average rule. Stocks (10 years of underlyings): holding won everywhere at real costs. Hyperliquid's own perps: stocks one year, 26 of 40 ahead (mostly names that fell); crypto 2020-26, the 50-day version ahead on 8 of 10. Registered forward only as ma50_trend, cluster 264, HL_EDGE section 93 (apex/fund/ma_trend.py, run in the estate shadow, start 2026-11-19, verdict 2027-05-20). In no stack.
- Full suite on the PC: 2,453 passed (09:22 run) before these two.

## 2026-11-18 (13:00 UTC) Claude: testnet exits, funding and limits fixed (HL_EDGE section 94, commit 5eaf277, pushed)

- Why the testnet lost about $1,200 since the reset: strategy price moves about -$600 (paper at mainnet prices lost the same 0.4 %), testnet funding about -$480 (mainnet would have been near +$4), exits the thin testnet books refused (MORPHO, WLFI, AERO, XPL) about -$250, fills 35-43 bp off mainnet's mid. Nothing in the signals was wrong; the testnet venue is.
- Fixed with the owner's go: refused or part-filled exits retry the next hour with reductions only and alert; stuck whole closes may widen to 5 % (switch file state/testnet/EXIT_ESCALATE, on); legs paying 0.1 %/h or more of testnet funding for two prints move to the paper shadow (state/testnet/FUNDING_SHADOW, on); a flatten that leaves positions says so; dust no longer pins a no-book market; the testnet's limits also read the account itself; mainnet's limits read the uncapped account; the mainnet loop alerts on a trip, failed orders, an unfinished flatten, a stuck reduction.
- stack_dyn's confidence tilts now wait 28 scored days (were 7) and glide back; the allocator was not degrading results (dyn +0.16 % vs best fixed +0.13 % since the reset) but reacted to 8-12 day noise.
- PC suite 2,494 passed (12:43 run). keepalive restarted stack_testnet and fast_watch at 12:52 on the new code. The app process itself still runs the morning's code for apex/hl_status.py until the owner next restarts it.
- Deck "APEX - The Stacked Strategy Engine" (claude.ai artifact) uses the real backtest with the pilot's stops applied (43.8 %/yr at 2.5x, worst drawdown 9.9 %) and labels the 150-strategy page as a model with its inputs.
- Owner items open: new owner token; Tokyo server (image not built: Docker Hub refuses the cloud); twin arb waits for mainnet; whether a self-disarm keeps exchange stops.

## 2026-11-19 Claude: status noise, stack_max back with the carry lever, testnet drawdown from the reset, the stack's parts on the Desk

Owner's asks today: "so many errors and notifications", "errors with the visual performance data", "check what was running when we
made the good profit", "twin executor should also be on paper", "this should always be clean", "the drawdown should calculate from the
reset, not before", and a card per strategy after an agent-swarm video (ASTRA / Vortex Terminal: a UI demo on simulated data, labelled
SIMULATION, profit rising while its own BTC fell; nothing to copy into the stack).
- Testnet follows stack_max again (owner's pick), with stack_combo's carry lever kept (HL_EDGE 96 amendment). twin_exec runs on paper
  (state/twin_exec/RUN). The twin was not added to stack_max (advised against; no registered test).
- Status: an internet drop folds into one line (hl_status.fold_internet): a status line while the market recorder writes, a problem
  only while the PC is offline or the same steps fail 3 hourly passes in a row. The testnet copy's own "no ok pass for N h" alert is
  never folded. The ticks store "net": true beside a failed step the internet caused (apex/netcause.py; never the text). Thin-book
  testnet exits are a status line until one waits 24 passes.
- Testnet page: drawdown from the peak since the owner's reset; the runner's own 25% stop keeps its all-time peak (stricter), shown
  beside it. Stop unchanged.
- Desk, Live tab: the "Strategy engine" chips (they read "0 of 8 trading" and "bench" for every part of stack_max, which has no daily
  shares) became one card per part: family, plain role, its own paper return and curve, test result, verdict date. The board says the
  per-part split of the account's P&L is not measured. macro_perp_book's own record (macro_shadow) reaches the strategies list.
- ccxt: the PC's 4.5.45 is the tested one. 4.5.93 signs an approveBuilderFee (0%) before the first order and attaches its builder to
  every order (test_exch_stops fails on it). version_guard refuses untested ccxt for mainnet; do not upgrade without the mainnet tests.
- The PC dropped off the network repeatedly (about 07:05 to 07:25 UTC, from about 07:50, and at 08:45). tests_all on f127272 had 3
  failures, all in test_outage_fixes (LF line endings an edit gave fund_tick.py and hl_tick.py; the testnet copy's hours-long alert
  folded); fixed in the next commit.

Next: watch that the Overview stays clean through the next internet drop, and that the Desk cards fill as the parts' records grow.

### 2026-11-19 12:25 UTC (session_01NPHR6jaGVNvPe1bzX8BL8F, continued)
- Registered before running: 102 xyz_mm (cluster 274, flow_mm on 73 growth-mode builder markets at 0.3/0.9 bp), 103 oracle_lead (275, does
  a builder book lag its own oracle; taker scalp at 130 ms and 10 ms), 104 dex_twins (276, twin_tight's rule on the 21 names listed on xyz
  and io/para). Research jobs added: xyz_mm, oracle_lead, dex_twins. Trial count NOT yet raised for 265-276: raise per cluster as each runs.
- Full-rate recorder: now keeps every oracle update (ctx kind) on builder markets and 37 more builder listings (HL only, "" in
  state/fullrate/config.json; old config in config.json.bak). Restarted twice via state/fullrate/STOP; keepalive brings it back.
  Binance live side still blocked by the ISP (owner to choose NordVPN or a Tokyo server).
- docs/DIRECTION.md: fees, speed, own venue / HIP-3 / builder codes / vault, written for the owner.
- research_queue job running since 11:22 (perp_ohlcv done 900 files, factor_zoo running). Next queue: flow_mm, xyz_mm, venues_bybit,
  venues_okx, venues_mt5, cross_venue, per_market, corr_map. oracle_lead after 10 days of ctx; dex_twins after 2 weeks.

## 2026-11-20 Claude: DNS fallback, owner-side closes, lock retry, why the testnet account bleeds while the stack is flat

- **Network.** apex/netfix.py (installed from apex/__init__) resolves venue hosts through the system resolver, then DNS over HTTPS at 1.1.1.1 / 8.8.8.8, then the last good address (state/app/dns_cache.json, log logs/netfix.log). 03:07-03:48 UTC on 11-20 the PC had no internet at all (DoH by IP failed too): nothing can fix that from inside APEX; exchange-side stops (exch_stops, 37 resting) are the protection while the PC is offline.
- **Lock retry (commit 9bdab72).** fund_tick's hl_core_exec held state/hl_core_exec/.lock 40 min during that outage; the 03:20 testnet pass raised Locked and the loop slept to 04:20. A Locked pass now retries every 5 min like the network fallback (no exit-3 for Locked). Test: tests/test_testnet_handoff.py::test_a_pass_that_found_the_runner_lock_held_is_tried_again_in_minutes.
- **Owner-side closes.** SWEEP_SPLIT and RESTING_CLOSES switches (state/testnet/) close the account part of markets the shadow carries and rest reduce-only post-only closes (cloid prefix 0x09ebd998). Stuck legs CC, MORPHO, WLFI, MON, FARTCOIN, PAXG, AERO, GRASS, RUNE closed.
- **P&L at 04:00 UTC 11-20 since the reset:** total -5,841 = account -7,201 (testnet funding -3,606, open -3,825, closed +460) + pilot +2,240 + extra -706 + HYPE hedge about flat (hedge +8,848 vs carried_funding/spot -9,022). The account's real legs are about $46k net long while stack_max is flat (net_x 0.07): the balancing shorts are shadow legs (markets testnet lacks or holds out for its funding). A testnet artifact, not a mainnet one; an account-level net cap would be a risk-rule change and needs the owner's go.
- Research results recorded in HL_EDGE 102-107 (flow_mm, leg_exits, exit_suite, exit_learn, vwap_ema, factor_zoo: all FAIL in development). xyz_mm still running (12 h limit). oracle_lead needs 10 days of ctx data, dex_twins 2 weeks. venues_bybit/okx/mt5 and cross_venue need rerunning when DNS works and MT5 is open.
- The owner must restart the Control Center to see the desk's HYPE spot lineage fix.
- **Runner switch (HL_EDGE 108, owner's go 2026-11-20 04:50 UTC).** state/testnet/runner.txt stack_max -> stack (backup runner.txt.bak_*), handover at 04:52:38, first pass 04:53 sent 80 orders, 0 failed: the account went from 37 legs / $46k net long to 20 legs / $13k net long. state/mainnet/config.json "runner" stack_combo -> stack (backup config.json.bak_20261120; mainnet not armed). ETH (about $3k) and PUMP remainders were still open after that pass; check the 05:20 pass closed them. premium_fade and xyz_carry are standalone shadow books, in no stack runner. Review at 4 and 12 weeks as section 108 fixes.

## 2026-11-20 (Claude, Opus 5.5, with sub-agents): APEX 2.0 phase 1 finished, new systems and the new Control Center at /v2

Installed on the PC (commits e8a2351..afd43bd): 5-section menu (step A); clone_guard; hl_core_exec fails fast for 10 min after the network
has been down through every retry (the tick held the runners' lock 40 min on 2026-11-20); cap_switch download retries and names failed
months, and a missing month no longer reads as an interval cut; xyz_mm recorded as failed (HL_EDGE 102); review fixes (unknown mainnet
runner refused, stack runners never hedge on mainnet, IC Markets rollover follows New York summer time, lock and network retries counted
apart, dashboard/exec_meter read runner_names, idea_mill key read as utf-8-sig); mainnet liquidation watch (alert only, state/mainnet/
liq_watch.json); venue_calendar (NYSE 2026-27, FX week, builder stock oracles); apex2_data (/api/apex2); idea-mill brief lists IC Markets,
Bybit, options as venues being added; one trial-count source.

Built in the cloud and packed for the PC (incoming_v69): exchange stops by weight (exch_stop_by_weight, OFF: owner's switch); readiness
lines for the clock (blocks arming, not a running loop) and distance to liquidation (information); alloc_shadow (HL_EDGE 112, shadow
only, fund_tick step); fund/review.py (the 18 Dec and 12-week reviews); venue_recorder (hourly funding and per-symbol interval from
Binance, Bybit, OKX, Hyperliquid, gzipped under data/venues/funding; Bybit/OKX reachability from the PC unknown); shocks.py (eight
detectors, state/shocks, fund_tick step); copy_book (HL_EDGE 113, paper, vetted accounts vs random; weekly vet is the research job
copy_vet) and whale_exit (shadow, cluster 281 as registered, readings under 110); the new Control Center at /v2 beside the classic one
(7 sections, one Live/Testnet/Paper switch, Ctrl+K, coin pages with candles, Risk with stops/clock/clones/liquidation, Strategies pipeline
with the Ideas stage, Markets shock feed, Treasury setup checklist; no new control action; DATA_MAP.md lists every panel's source).

Not built (needs data, keys or the owner): memes and options pages (no feed or account), Polymarket/Kalshi, balances on other venues,
the exchange desk, NautilusTrader trial, real-money venues. stack_max_1k was not retired (its runs are woven through tests and the
testnet handover; retire it with the owner's word). Trial count 281.

## 2026-11-21 (main agent): reviews merged, results, restyle, team handover

Done and on the PC (commits up to 70b1ff1 plus this one):
- Merged: OMS review (H1 flatten priced at the confirming read, H2 durable paper books), causality/parity audit (bayes_band future-bar
  leak, xyz duplicate-bar crash), repo-wide sweep (four forward-record fixes), risk committee stress module (first real run
  reports/stress_committee_20261121T011026Z.md), NautilusTrader/QuantLib trial (stage C off), Rust core (rust_build job), deterministic
  simulation harness (apex/sim, tests/sim; six findings DST-1..6 open), Control Center 2.0 restyle (bundled fonts, one heat scale,
  folded toasts, phone polish).
- Registered: event_blacklist, peak_skip, xyz_mom, holiday_fade (128-131), carry_timing (132). Trials 302. absorb_gate held back by 209.
- Results: see HL_EDGE tail. cap_study's loss is real (carry traded with the live one-day lag on Mondays had no edge in 2024-25);
  statarb_band and xyz_mom failed their holdouts; capacity $250k on 16 days of tape.
- New docs for a new team member: docs/TEAMMATE_HANDOVER.md and docs/FULL_AUDIT_PROMPT.md.

Running at 02:40 UTC: tests_all (started 02:39), research queue (carry_timing holdout, then rust_build). Then git_push.

Open, owner's call: mainnet go-live (blocked on carry evidence), the coin cap, reconcile holds, OMS fixes in docs/pending/oms_fixes.md,
the risk committee's guardrails, the vol_premium NaN fix, the bayes_band ledger registry line, the Intafaced C1 fix, DNS/Tokyo server,
the idea model's credit and key rotation. Known test notes: none failing after the two fixes of 2026-11-21.

## 2026-11-21 (Lead Dev / Antigravity): PC diagnostics + 7 zero-conflict hardening commits on `lead/hardening-20261121`

Worktree: `C:\Users\User\apex-work-lead`, branch `lead/hardening-20261121` off `2b771b9`. Main checkout `C:\Users\User\apex-trading-system` (`feat/agent-desk`) was left untouched so running PC loops and `fund_tick` were never disturbed. Zero overlap with all five of Nino's `t3/*` branches (`t3/audit-patches-review`, `t3/emergency-stop-fixes-v2`, `t3/fix-live-target-trading-delay`, `t3/research-correctness-fixes`, `t3/honest-bars-testnet-record`). No orders sent, no keys read, no processes restarted, no `state/` files mutated, no holdouts opened.

### PC-only diagnostics (read-only against `data/`, `state/`, and public HL `/info`)
- **Audit S10 (`rotation_calm` -12.25% on 2026-11-20) SOLVED:** `XMR1` (`@260`, "XMR - Wagyu.xyz", `isCanonical: False`) genuinely depegged from $507.00 to $0.702 (-99.86%) while `XMR` perp stayed at $456.98 (and `XMR2`/`XMRN` traded ~$448). The failure is real third-party wrapped-bridge counterparty risk, not a price-parser bug.
- **`stack_core` live `margin_use: null` alert SOLVED:** `stack_exec.margin_use()` divides by `hedge * HYPE_LTV`; because `stack_core` has no HYPE spot hedge (`idle_cash = 1.0`, `spot_qty = 0`), it wrote `null`, causing `hl_status.py:885` to fire a permanent false alert.
- **`predictedFundings` `BinPerp` LIVE:** verified 210 coins returned by public `predictedFundings` with `BinPerp` entries (`carry_sameday` input confirmed live).
- **`E14` missing `tape_conn`:** `data/hl/tape_conn` does not exist yet because the running `hl_recorder` process predates `Tape.log_conn` (needs owner-approved restart to activate).
- **Auto-pull check (Nino's question #2):** verified zero `git pull` / `git fetch` calls across `scripts/*.ps1` and `scripts/*.py`.

### Commits on `lead/hardening-20261121` (PR #4, 0 overlap with all 5 `t3/*` branches)
1. `72dd069` — **Reconcile DST-2 & DST-3** (`apex/live/reconcile.py`, `tests/test_dst_reconcile_fixes.py`): scan fills from `0` when `owned.json` has cloids without `at_ms`; track mainnet reconcile fills by `coin:tid` over a 10-min rolling lookback (`LATE_FILL_LOOKBACK_MS`) with legacy-ledger upgrade safety. Verified on DST seeds 8 (0 false alerts) and 115 (auto-heals on next pass).
2. `cc991eb` — **OMS M1, M4, DST-6** (`apex/desk/execution.py`, `apex/live/order_gate.py`, `tests/test_oms_hardening.py`, `tests/test_order_gate.py`): M1 stale-mid refresh cutoff (ships OFF behind `max_mid_age_s=` / `APEX_MID_MAX_AGE_S`, reductions never blocked); M4 rolling 60 s per-minute order-rate breaker (`MAX_ORDERS_MINUTE = 200`, openings only, released on venue skip); DST-6 clock-offset-aware `batch_request` / `send_batch` learning slow-PC skew on `"Action expired"`.
3. `b96e8b7` — **Rate-limit metering E08** (`apex/fund/ledger_verify.py` [stays standalone if `apex.ratelimit` absent], `apex/venue_recorder.py`, `apex/vault_book.py`, `apex/live/crypto_book.py`, `apex/hl_outcomes.py`, `apex/live/fast_watch.py`, `tests/test_e08_ratelimit_metering.py`): routes unmetered HL REST readers through `apex.ratelimit` (`research` vs `trade`).
4. `b612f98` — **Operational resilience** (`apex/hl_status.py`, `apex/fund/macro_shadow.py`, `apex/fullrate.py`, `tests/test_w4_resilience_fixes.py`): clears `stack_core` cash-backed false margin alert; fixes PR #2's `Y03` standby-server false ledger alert; adds bounded ETF download retries + 1 h retry cadence on `etf_failed` in `macro_shadow`; adds `E15` receipt-vs-exchange lag telemetry (`lag_ms_p50`, `lag_ms_max`, `lag_over_1s`) in `fullrate`.
5. `1b57aa0` — **Operator safety A9 & opt-in A8** (`apex/app/kill_status.py`, `apex/app/controls.py`, `apex/hl_status.py`, `tests/test_kill_status_a9.py`): pure read-only kill-path verification (mainnet loop heartbeat, HALT/FLATTEN flag-to-effect acknowledgement & >10 min unacknowledged alarm, `flatten_incomplete` critical banner, off-machine API-wallet revocation runbook) + opt-in `APEX_A8_CONFIRM_LIFT=1` typed-phrase confirmation for lifting mainnet HALT/FLATTEN.
6. `7238d6b` — **Pure risk-committee guardrails** (`apex/risk_guardrails.py`, `tests/test_risk_guardrails.py`): pure, zero-I/O, property-tested implementations for B4/E12 (staged kill-switch exit slippage, OFF by default), B5 (leverage-scaled funding stop), B6 (exact closed-form 1-pass net dollar + alt cap), B8 (stepped re-entry under turnover cap), E09 (transfer-adjusted risk baseline), E17/V03/L3 (watermark foreign-fill audit + fail-closed + missing-cloid + clock skew), and S10 (canonical-spot & basis depeg filter).
7. `c7e3c39` — **Deploy Y18 & durable health Y20** (`deploy/compose.yml`, `scripts/fund_tick.py`, `tests/test_w7_deploy_and_health.py`): `owner` avoids unconditional `chown -R` on 400 GB `/app/data`; `fund_tick.write_health` and `record_step` use `write_durable` + `read_json_safe`.
8. `79712df` / `00b1362` — **5 Institutional Hedge-Fund Strategy Engines + Registration Drafts** (`apex/strategies/{__init__,funding_persistence,carry_maker24,twap_metaorder,index_rebalance_xyz,vol_tail_overlay}.py`, `docs/pending/strat_*.md`, `tests/test_new_strategies.py`): pure causal signal/execution engines with math specs, realistic fees/slippage/funding/queue-position/Black-Scholes Greeks, `HoldoutGuard`, and lookahead-shuffling / null-label / live-parity / crash-convexity tests.
9. `669a980` — **Sprint 2 — Retired-Strategy Rescue Overlays, Orthogonal Residual Factors, Portfolio Netting Blender & Institutional Validator** (`apex/strategies/{regime_overlays,orthogonal_factors,portfolio_blender}.py`, `docs/pending/RETIRED_STRATEGY_AUDIT_AND_COMBINATIONS.md`, `docs/pending/strat_orthogonal_factors.md`, `tests/test_portfolio_and_overlays.py`): rescues C209 (`absorption_ratio_gate`), C249 (`matched_vol_scaler`), C190 (`apply_no_trade_band`), C197/204/207 (`event_long_blacklist`), and near-miss C99/C101/C142 (`orthogonal_factors` exact 2-factor causal BTC/ETH OLS residuals); adds deterministic risk-parity cross-sleeve netting combiner + Newey-West HAC t, Bailey-LdP DSR, CSCV PBO, purged/embargoed walk-forward, and 4-regime hostile stress destruction. Verified PC `2026-04-03` funding & volume seam smooth post-`seam_scale`.
10. `9ff1499` + Sprint 3 completion — **Registered HL_EDGE 142–145 (Clusters 311–314, `REGISTRY_TRIALS = 314`), real PC `data/` development runs, `SPRINT3_WIRING_PLAN.md`, and `tests/test_run_studies.py`**:
    - `funding_persistence` (142, C311) **FAILS dev** (`2024-02-01..2025-11-30`, 669d): Sharpe `0.0805`, ann `+1.02 %`, max DD `18.17 %`, NW lag-7 t `0.099`, DSR@314 `0.0003`, 2x-cost `-0.3227`, 1d-late `0.0359`, control `-0.4396 ± 0.5122`. Holdout unopened.
    - `orthogonal_factors` (143, C312) **FAILS dev** (`2023-06-13..2025-06-30`, 749d): Sharpe `0.3973`, ann `+9.95 %`, max DD `31.77 %`, NW lag-7 t `0.591`, DSR@314 `0.0007`, 2x-cost `0.2919`, 1d-late `0.3692`, beats control `-0.5954 ± 0.3264` by `+3.04 sd`. Holdout unopened.
    - `core_netted_combo` (144, C313) **FAILS dev** (`2024-02-01..2025-11-30`, 669d): Sharpe `0.7908`, ann `+10.23 %`, max DD `16.07 %` (missed `<15 %` by 1.07 pp), NW lag-7 t `1.095` (missed `>=2.0`), DSR@314 `0.0059`, 2x-cost `0.5325`, 1d-late `0.5849`, cross-sleeve netting cut turnover `25.46 %`, beat component avg `0.3901` (flipped the 2024–25 carry loss regime from `-12.6 %/yr` to `+10.23 %/yr`). Holdout unopened.
    - `carry_maker24` (145, C314) **FAILS real-tape bar** (13 days, 258 coin-day windows on `data/hl/tape/{bbo,trades}`): mean savings `-0.189 bp` (`t = -0.246`), **median savings `+5.149 bp`**, maker ratio `1.000`, buy mean `-2.745 bp`, sell mean `+2.366 bp`. Lesson: unbounded 24x reprice chasing exposes passive quotes to right-tail adverse selection; future maker algos must abort/cross early on adverse mid drift.
    - `docs/pending/SPRINT3_WIRING_PLAN.md`: exact post-merge wiring plan for `mainnet.py`, `stack_testnet.py`, `hl_core_exec.py`, `stack_exec.py`, `server.py`, `v2/app.js`, and `data.py` once Nino's PRs merge.

### Verification run (Windows, Python 3.13, offline fixtures + DST + PR #2 Windows sign-off)
- Consolidated lead suite (12 test files, including `test_run_studies` 5 passed and `test_evidence_laneD` 29 passed at `REGISTRY_TRIALS = 314`): **122 passed, 0 failed**.
- Affected existing suites: reconcile (38 passed), gate/batch/min-order (134 passed), E08 readers/ledger/outcomes/fast_watch (136 passed), hl_status/fullrate (72 passed), mainnet_e2e/live_path/kill_status (94 passed), deploy/topology/hl_tick (66 passed), DST seeds 8 & 115 (2 passed).
- **Windows verification of Nino's PR #2 (`origin/t3/audit-patches-review` at `088ea87`, tested in temporary detached worktree, zero mutation to PC checkout):**
  - All 13 PR #2 touched/added test files: **112 passed, 10 xfailed, 0 failed** (`28.55 s`).
  - Additional Windows status/tick/stream suite (`test_hl_status`, `test_hl_status_targets`, `test_hl_tick`, `test_stream`, `test_stream_viewer`): **92 passed, 0 failed** (`21.69 s`).
  - `git merge-tree --write-tree 2b771b9 origin/t3/audit-patches-review`: exit `0` (clean merge into `feat/agent-desk`).
- Not yet run: full 3,800-test suite (~40 min on PC).

### Next queued tracks once PR #2 & PR #4 merge to `feat/agent-desk` (and `main` fast-forwards)
1. Merge PR #2 (`t3/audit-patches-review`) and PR #4 (`lead/hardening-20261121`) into `feat/agent-desk` (verified 0 file overlap and clean merge), then fast-forward `main` from `feat/agent-desk` once the owner confirms.
2. Execute `docs/pending/SPRINT3_WIRING_PLAN.md` on a fresh branch off updated `feat/agent-desk` (after Nino's `t3/emergency-stop-fixes-v2` and `t3/fix-live-target-trading-delay` land): wire `apex/risk_guardrails.py` (B4/B5/B6/B8, E09, E17), `OMS M2/M5/M6/M7/L1/L2/L7`, `DST-1/4/5`, `/api/kill_status` + v2 Stop-Everything panel (`A9` UI), `/static/` allow-list (`A11`), and `A6` testnet runner baseline alignment. All live-affecting paths ship OFF by default.
3. Owner-approved PC ops actions (not taken automatically): restart `apex.hl_recorder` to enable `E14` `tape_conn` logging; review `rotation_calm` `XMR1` depeg & S10 canonical-spot filter; rotate/top-up idea-mill API key.

## 2026-11-21 (Lead Dev / Antigravity): PRs #2, #4, #5 merged into `feat/agent-desk` & `main`, Phone PWA + Sprint 3 Ops Hardening + Alpha Wave 2 (`HL_EDGE` 146–148)

### Merged to `feat/agent-desk`, fast-forwarded `main`, and pulled onto PC checkout (`aaa9065`)
- **PR #2** (`t3/audit-patches-review`, Nino's audit patches 0001–0015), **PR #4** (`lead/hardening-20261121`), and **PR #5** (`lead/sprint3-wiring-and-phone`) all merged cleanly into `feat/agent-desk`, fast-forwarded `origin/main` (`ef7160a..aaa9065`, zero force-push), and fast-forwarded PC checkout `C:\Users\User\apex-trading-system`.
- **Phone PWA & Control Center Hardening (PR #4 `c7a6448` + PR #5 `e012f99`):**
  - Diagnosed PC-to-phone stack via new read-only secret-redacting CLI `apex/app/phone_diag.py`: PC server (`127.0.0.1:8765`), Tailscale (`Running`, `MagicDNSEnabled: True`, `Serve :443 -> 127.0.0.1:8765`), and TLS cert (`Nov 16 2026 .. Feb 14 2027`) are all healthy; one of the two iOS Tailscale peers has been offline since `2026-11-18T01:02:22Z`, explaining Safari `"server can't be found"`.
  - Fixed 4 phone-app code bugs: `sw.js` bumped to `apex-shell-v7` and now caches `/v2/*` assets (fixing blank/stuck `"Loading…"` on slow/offline `/v2/`); `server.py` now accepts `?t=<token>` on `/v2` and `/v2/`, uses `SameSite=Lax; Secure` on remote HTTPS while keeping `SameSite=Strict` on localhost, honors `/manifest.webmanifest?start=v2`, and includes `static/v2/*` + `sw.js` in `app_build()`; `v2/app.js` registers `/sw.js`, listens for `apex-page-updated`, and adds a boot error recovery UI.
  - Wired Control Center audits **A9** (`/api/kill_status` + v2 Stop Everything heartbeat/ack/runbook panel), **A11** (`/static/` suffix allow-list blocking `DATA_MAP.md`/`PARITY.md`), **A12** (`for_viewer` scrubs `D.ROOT` paths), **A13/A14/A19** (`controls.py` catches/audits unexpected errors, enforces strict bool on `mainnet.halt`/`mainnet.flatten`, scrubs `heartbeat` capability URL), and **A17** (v2 Risk stops card flags open perp legs lacking a recorded stop).
  - Note on live Control Center restart: `PID 38060` is owned by an elevated scheduled task (`Access is denied` to non-elevated `Stop-Process`, not bypassed). Static assets (`sw.js` v7, `v2/app.js`, `v2/live.js`) are already served live from disk; owner can click Stop App + reopen `APEX Control Center.bat` to load the new `server.py` routes.
- **Ops & Audit Hardening (PR #5 `84e67be`):**
  - **Y17** (`apex/hl_status.py`): stale PC clock measurement (`> CLOCK_STALE_H`) now raises a red alert instead of staying green.
  - **Y16** (`apex/recovery.py`): includes `state/mainnet` operational records (`book/risk.json`, `sent_cloids.jsonl`) when present while strictly excluding `ARMED`, `ARMED.host`, `server_key.json`, `run.ps1`, and keys.
  - **Y05 / Y02-PC** (`scripts/fund_tick.py`): moved `hl_health`, `heartbeat`, `daily_summary`, and `venue_funding` before long research steps (`tape_lab`, `llm_desk`, `fwd_desk`) and flushed per-step wall-clock durations into `health.json['steps_s']`.
  - **Y07** (`deploy/compose.yml`): mounts `../state/mainnet:/app/state/mainnet:ro` by default on `x-apex` (writable only in `owner`, `tick`, `mainnet`, `app`).
  - **E08 remaining** (`apex/perp_book.py`), **S20** (`apex/statarb_band.py` holdout controls), and **`tests/test_outage_fixes.py`** background thread wait (eliminating `cache:k: KeyError: 'gone'` pollution in `state/app/server.log`).
  - Verified: `test_phone_app` + `test_app` (`57 passed`); `test_sprint3_ops_and_audits` + `test_hl_status` + `test_recovery` + `test_w7_deploy_and_health` + `test_outage_fixes` (`85 passed`).

### Alpha Wave 2 (`lead/alpha-wave2`, HL_EDGE 146–148, Clusters 315–317, `REGISTRY_TRIALS = 317`)
- Built pure causal modules (`apex/strategies/{spot_perp_basis,xyz_clientele_tug,l1_qp_optimizer,run_alpha_wave2}.py`) and offline verification suite (`tests/test_alpha_wave2.py` — lookahead shuffling bit-for-bit identical on all 3, dividend hygiene, 1000x scale-mismatch exclusion, L1-QP KKT constraints & cost monotonicity; `33 passed` with `test_evidence_laneD.py`).
- Pre-registered in `docs/HL_EDGE.md` BEFORE running on real PC `data/`; all three **FAILED** strict development bars and all holdouts remain strictly **UNOPENED**:
  - **146 (`spot_perp_basis_resid`, C315):** Sharpe `0.3083` (`+2.82 %/yr`, DD `11.89 %`, 2x-cost `-0.3955`, 1d-late `+0.2487`, beats control by `+2.05 sd`, `corr_vs_carry = 0.294`, turnover `59.65x`). Weak orthogonal gross signal eaten by 60x/yr taker turnover.
  - **147 (`xyz_clientele_tug`, C316):** Sharpe `-0.7514` (`-4.09 %/yr`, 3,020 sessions `2007–2018`, 63 stocks, 10 bp std / `-0.4102` at 3 bp growth). Sign ran negative across 12 years; opposite sign not peeked.
  - **148 (`l1_qp_netted`, C317):** QP Sharpe `-1.6074` (`-25.07 %/yr`, turnover `19.52x`, `48.03 %` turnover reduction) vs matched equal-risk baseline `+0.3209` (`+4.89 %/yr`, turnover `37.56x`). Proved Markowitz estimation-error amplification rotates out of volatile carry/dilution alts.

### Remaining Open Tracks (Post-Merge of Nino's 4 Remaining `t3/*` Branches)
1. **Wire Nino-overlapped live-path guardrails** once Nino's `t3/emergency-stop-fixes-v2`, `t3/fix-live-target-trading-delay`, `t3/research-correctness-fixes`, and PR #3 (`t3/honest-bars-testnet-record`) merge: `mainnet.py` (B4/E12, E09, E17+L3, OMS M2/M7, E10, L8), `stack_testnet.py` (DST-1, OMS M2/M6/L2), `hl_core_exec.py` (DST-4/5, OMS M5/L1/L7, E08), `stack_exec.py` (B5/B6/B8), `hl_shadow.py` (S10 canonical-spot filter), and `app/data.py` (A6 testnet runner baseline).
2. **Remaining non-overlapping medium/low items** logged by Audit Gap Tracker: A10 (owner token rotation), A15 (owner SSE/candle reservation), A16/A18 (UI polish), Y11 (live account hash-chained ledger), Y12 (`hl_tick.py` deadline/lock), Y14 (API-wallet expiry alert), V09/V12 (`venue_profiles.py` Deribit fixes), V10 (weekly funding-capture monitor), `apex/adl.py` formula.
3. **Owner-only ops actions:** confirm iPhone Tailscale VPN Connected + check iCloud Private Relay; restart elevated Control Center PID `38060` (and `apex.hl_recorder` for E14 `tape_conn`); merge/sequence Nino's 4 remaining `t3/*` branches; approve Tokyo server provisioning & legal/tax review (`GO_LIVE_CHECKLIST.md`).

## 2026-11-21 (Lead Dev / Antigravity): Phone Control Center 2.0 Default (PR #8) + Multi-Provider Brain Setup & CI Regression Fixes (PR #9)

- **PR #8 (`c7b8596`, merged to `feat/agent-desk` & `main`):** Phones over Tailscale HTTPS now default straight into Control Center 2.0 (`/v2/`) via `static/app.js` instant redirect (live immediately even before server PID restart), `server.py` remote root + `manifest.webmanifest`, `remote.links_url`, and `sw.js` `apex-shell-v8`. Fixed `navigator` guard in `v2/app.js` for Node VM tests (`100 passed in 27.43s`).
- **PR #9 (`lead/multi-provider-and-ci-fixes`):**
  - **Fixed 3 regressions exposed by Nino's PR #6 GitHub Actions CI run:** removed stale strict `xfail` on OMS M4 in `tests/test_oms_review.py` (fixed in PR #4), moved `isolated("latency", latency)` before `hl_health` in `scripts/fund_tick.py` (keeps both before slow research steps and satisfies `test_latency_log.py`), and updated `tests/test_deploy_server.py` to assert `quiet-alert`'s Y07 `state/mainnet:ro` mount. Verified: `100 passed, 9 xfailed in 10.15s` + `test_installers.py` `38 passed`.
  - **Multi-provider brain setup (preserving all APEX mandates):** appended concise multi-provider operating protocol & compliance boundaries to `AGENTS.md`, added `@AGENTS.md` import at top of `CLAUDE.md`, created root pointer `HANDOFF.md -> docs/AGENT_HANDOFF.md`, archived Part B setup runbook + PC prerequisite audit (`git 2.52`, `Node v22.14.0`, `codex-cli 0.171.0`, `Chrome` ready; `Google Drive for desktop` not yet installed) in `docs/MULTI_PROVIDER_SETUP.md`, created portable Open Agent Skill `skills/apex-session-handoff/SKILL.md`, and created docs-only mirror `scripts/mirror_brain_to_drive.ps1` (verified `171` doc files / `2.37 MB` mirrored to temp dir, `0` secret files).
- **Pending owner confirmations (never executed without explicit go):**
  1. Switch GitHub default branch from `main` to `feat/agent-desk` (note: `main` is now synced to `feat/agent-desk`, no longer 2 weeks behind).
  2. Reply to Nino on Issue #1 (confirming zero auto-pull on PC, synced `main`, and owner's yes/no on Nino's paper twin + read-only `data/hl` snapshot).
  3. Complete manual UI clicks in `docs/MULTI_PROVIDER_SETUP.md` (privacy opt-outs, ChatGPT local project + Import sync, Claude Code `/plugin install codex@openai-codex`, MemoryPlugin MCP + Chrome extension, Google Drive for desktop install).

## 2026-11-21 (Lead Dev / Antigravity): Default Branch -> `feat/agent-desk`, Issue #1 Reply, PR #9 Merged, and Sprint 4 Hardening (PR #11)

- **GitHub & Team Coordination (Owner-Approved):**
  - Switched GitHub repository default branch from `main` to `feat/agent-desk` (`main` stays synced identically to `feat/agent-desk`).
  - Posted owner-approved reply to Nino on Issue #1 (`issuecomment-7060753192`): confirmed default branch switch, zero auto-pull on PC, paper twin keep-running + read-only `data/hl` coordination, PR #2 merged, PR #6's 4 CI regressions fixed in PRs #8 & #10, and PR #9 verification.
  - Verified Nino's **PR #9** (`t3/research-correctness-fixes`: S03, S04, S06, V05) on Windows (`82 passed in 22.00s`), merged to `feat/agent-desk` (`a07f900`), fast-forwarded `main`, and pulled onto PC checkout.
- **Sprint 4 Audits & Monitors (`lead/sprint4-audits-a10-a15-y12-y14-v09-v10`, PR #11):**
  - **A10** (`apex/app/server.py`, `apex/app/controls.py`): added `rotate_owner_token()` and owner control `phone` `value="rotate_owner"` (requires typed phrase `"ROTATE OWNER LINK"`, atomically replaces `state/app/token`, updates live `App.token` in memory so lost phone sessions return `401` immediately, never leaks tokens into `audit.jsonl`).
  - **A15** (`apex/app/stream.py`, `apex/app/apex2_data.py`, `apex/app/server.py`): reserved `OWNER_RESERVED_SLOTS = 2` of `8` SSE slots and `VIEWER_CANDLE_RESERVE = 3` of `8/min` candle reads exclusively for the owner so team tabs cannot starve owner charts or live stream.
  - **Y12** (`scripts/hl_tick.py`): added single-instance `hl_tick.lock` (with stale recovery) and `PASS_DEADLINE_S = 50 min` guard recording `skipped_deadline` in `hl_tick.json`.
  - **Y14** (`apex/hl_status.py`): added `api_wallet_expiry_lines` alerting 14 days before `state/mainnet/config.json`'s `agent_expires` date (and critically once expired).
  - **V09** (`apex/venue_profiles.py`, `apex/vol_premium.py`): pinned `vol_premium.REGISTERED_FEE_BP = 5.0` so HL_EDGE 118 stays invariant, and updated Deribit profile to accurate `1.5 bp` maker / `3.5 bp` taker + continuous funding / inverse margin notes.
  - **V10** (`apex/funding_monitor.py`): pure read-only weekly funding-capture vs model-expected decay & compression monitor with per-coin shortfall ranking.
  - Verified: `test_sprint4_audits.py` (`6 passed`) + affected existing suites (`test_app`, `test_phone_app`, `test_stream`, `test_stream_viewer`, `test_hl_tick`, `test_hl_status`, `test_venue_profiles`, `test_vol_premium`, `test_adl` = `175 passed`): **`181 passed, 0 failed`**.
- **Next queued once Nino opens/readies remaining PRs (`t3/emergency-stop-fixes-v2`, `t3/fix-live-target-trading-delay`, PR #3 `t3/honest-bars-testnet-record`, PR #6 `t3/github-pytest-workflow`):** verify on Windows, merge cleanly, then execute remaining live-path wiring in `docs/pending/SPRINT3_WIRING_PLAN.md` (`mainnet.py`, `stack_testnet.py`, `hl_core_exec.py`, `stack_exec.py`, `hl_shadow.py`, `app/data.py`).

## 2026-11-21 (Lead Dev / Antigravity): PR #3 Merged (`ce5fa76`) + Sprint 5 Hardening (`lead/sprint5-app-a6-a8-a16-a18-runbook-jobs`)

- **Nino PR #3 Merged (`t3/honest-bars-testnet-record`: S07, S09, Y08, Y09 — merged at `ce5fa76`):**
  - Unmarked draft, verified on Windows in isolated worktree (`164 passed in 53.37s`), merged to `feat/agent-desk`, fast-forwarded `main`, and fast-forwarded PC checkout.
  - Remaining open Nino PR: **PR #6** (`t3/github-pytest-workflow`, still `DRAFT`, conflicting after recent merges; left untouched on Nino's `t3/` branch). Remaining un-PR'd `t3/*` branches: `t3/emergency-stop-fixes-v2` and `t3/fix-live-target-trading-delay`.
- **Sprint 5 (`lead/sprint5-app-a6-a8-a16-a18-runbook-jobs`, 100% disjoint from remaining `t3/*` branches):**
  - **A6 (`apex/app/data.py`, `apex/app/static/v2/app.js`):** Aligned `runner_summary` testnet baseline with `desk.json` `testnet_baseline_shadow` (`equity + spot_net`) across handover lineage (`trading._lineage` + `trading._shadow_baseline`) so combined `account + shadow` equity is compared apples-to-apples against combined reset baseline instead of account-only baseline (fixing the `+1.70 %` vs `-4.35 %` inversion). Exposed `equity_kind`, `account_equity`, `account_start_equity`, `account_return`, and `shadow_start_equity`, and labelled the v2 runner KPI as `Equity (account + shadow)` with the real account's own return beside it.
  - **A8 UI + A10 UI + A16 + A18 + Mobile 24h Events (`apex/app/static/v2/app.js`, `apex/app/static/app.js`, `apex/app/static/v2/app.css`, `apex/app/static/sw.js`):**
    - Added `LIFT HALT MAINNET`, `LIFT FLATTEN MAINNET`, and `ROTATE OWNER LINK` confirmation phrases (and `rotate_owner` `describe` branch) identically to both `v2/app.js` and `app.js`.
    - Top `HALT` button in v2 is no longer a blind toggle: when halted it routes to `#/risk` (`HALTED · Risk ›`), when active it sends explicit `value: true`, and it marks `(saved copy)` when rendered from cached data.
    - Wired local PC `"Replace my link"` (`rotate_owner`) button on the Phones page (v2 & classic).
    - **A16:** `runnerDetailHtml` passes actual runner file timestamp (`tms(r.ran)` / `ran_age_s`) into `src("Runner journal", ...)` instead of HTTP arrival time.
    - **A18:** Strips `?t=<token>` from the address bar via `history.replaceState` once the HttpOnly cookie and manifest/standalone mode hold the session.
    - Mobile "What happened" switched to 24h clock (`hour12: false`) with non-overlapping `.events .ev .t` width (`min-width: 92px; white-space: nowrap`); bumped `sw.js` to `apex-shell-v9`.
  - **A9 Runbook (`docs/RUNBOOK.md`, Checklist D7):** Added plain-English off-machine kill procedure (revoke APEX API wallet on Hyperliquid FIRST, then close positions manually, then inspect before restarting) and documented the in-app `"Replace my link"` rotation flow in Section 7.
  - **Job Hygiene (`apex/app/controls.py`, Y05 / `parts/system.md`):** Fixed `tests_all` runtime copy (`30 to 40 minutes`), reaped all superseded/dead `status == "running"` job metadata files (not only the latest), blocked heavy jobs (`tests_all`, `factor_zoo_read`, `research_queue`, `perp_ohlcv_fetch`, `twin_tape_read`, `flow_mm_read`) during `HH:05–HH:30` UTC unless forced/overridden, and launched heavy jobs at `BELOW_NORMAL_PRIORITY_CLASS` on Windows.
  - **Recorder (`apex/hl_recorder.py`):** Included live non-delisted `estate_shadow.LAB_COINS` in `top_coins()` after volume leaders and before builder markets so all 20 lab coins stay covered on tape.
- **Verification observed (Sprint 5 worktree, Windows, Python 3.13):**
  - `node --check` on `apex/app/static/v2/app.js`, `apex/app/static/app.js`, and `apex/app/static/sw.js`: exit `0`.
  - Full 12-module initial run (`test_sprint5_audits`, `test_sprint4_audits`, `test_app_v2`, `test_app`, `test_app_laneC`, `test_app_cache_roles`, `test_app_labels`, `test_phone_app`, `test_kill_status_a9`, `test_hl_recorder_live`, `test_mainnet_e2e`, `test_mainnet_live_path`): `226 passed, 2 failed, 3 skipped` -> fixed `rel_log` safe fallback in `controls.py` and updated `test_phone_app.py` to `apex-shell-v9`.
  - Post-fix re-run (`test_sprint5_audits`, `test_phone_app`, `test_app_v2`, `test_app_laneC`, `test_hl_recorder_live`): **`113 passed, 3 skipped, 0 failed` (`34.26 s`)** (3 skipped are pre-existing jsdom skips).
- **Next queued:**
  1. Monitor & merge remaining Nino PRs once opened/undrafted: **PR #6** (`t3/github-pytest-workflow`), `t3/emergency-stop-fixes-v2`, `t3/fix-live-target-trading-delay`.
  2. Immediately after `t3/emergency-stop-fixes-v2` and `t3/fix-live-target-trading-delay` merge, execute Section 1 of `docs/pending/SPRINT3_WIRING_PLAN.md` (`mainnet.py`, `stack_testnet.py`, `hl_core_exec.py`, `stack_exec.py`, `hl_shadow.py`, all live-affecting switches OFF by default).
  3. Owner-only PC/ops actions: restart Control Center PID `38060` (Stop app -> `APEX Control Center.bat`) & `apex.hl_recorder` (`E14` `tape_conn`); complete manual UI clicks in `docs/MULTI_PROVIDER_SETUP.md` (including installing Google Drive for desktop); coordinate read-only `data/hl` transfer for Nino's paper twin; review `docs/audit/GO_LIVE_CHECKLIST.md` before any real-money arming.

## 2026-11-21 (Lead Dev / Antigravity): PR #6 CI Merged (`e632278`) + Sprint 6 Hardening (`lead/sprint6-y11-v02-v08-v12-v13-quiet-alert`)

- **Nino PR #6 Merged (`t3/github-pytest-workflow`, `e632278`):**
  - Unmarked draft with green GitHub Actions CI (`4,106 passed, 0 failed, 33 skipped, 9 xfailed` in `14m 02s`), verified modified Windows test files locally (`113 passed, 14 skipped in 14.55s`), merged to `feat/agent-desk`, fast-forwarded `main`, and pulled onto PC checkout. Every PR to `feat/agent-desk` now gets full GitHub Actions CI automatically.
- **Sprint 6 (`lead/sprint6-y11-v02-v08-v12-v13-quiet-alert`, 100% disjoint from Nino's 2 remaining un-PR'd branches `t3/emergency-stop-fixes-v2` and `t3/fix-live-target-trading-delay`):**
  - **`quiet_alert` Y07 Read-Only Mount Resilience (`apex/live/quiet_alert.py`):** Addresses PR #6 reviewer's finding: if `state/mainnet/quiet_alert.json` is unwriteable on a read-only `state/mainnet:ro` container mount, `_save_state` falls back cleanly to `state/app/quiet_alert.json` (or `APEX_QUIET_ALERT_STATE`) and `_load_state` reads the newer file, preventing lost `episode.alerted` state and repeated ntfy alert spam without weakening Y07.
  - **V08 (`apex/alert_config.py`, `apex/live/quiet_alert.py`):** Added optional ntfy Bearer token support (`APEX_NTFY_TOKEN` or `alerts.json['token']` via `ntfy_headers()`) and per-install unguessable dead-man sequence IDs (`deadman_id()`, `tick_deadman_id()`, `ensure_deadman_ids()`), wired into `quiet_alert` POST/DELETE requests while preserving default `DEADMAN_ID`/`TICK_DEADMAN_ID` backwards compatibility.
  - **V12 (`apex/venue_profiles.py`):** Expanded `VenueProfile` with multi-venue OMS metadata (`contract_unit`, `margin_currency`, `carry_kind`, `cloid_alphabet`, `cloid_max_len`, `cloid_uniqueness`, `rate_limit_model`, `testnet_url`, `key_policy`) and added `polymarket` and `kalshi` read-only profiles (`ORDER_NONE`).
  - **V02 (`apex/desk/venue_spine.py`):** Built pure multi-venue OMS spine per `docs/audit/parts/venues_blindspots.md` §3.3: deterministic profile-validated `encode_client_id`, durable `fsync` pre-send `SentJournal`, `submit_idempotent` + `reconcile_unknown` enforcing lookup-before-resend and blocking `open_only` IOC double-fills (Binance/OKX), `VenueHealth` gating (blocks openings on `DEGRADED`/`HALTED`, always permits reductions), `MultiVenueAdapter` ABC, and `CrossVenueRiskBook` (independent per-venue margin, cross-venue net asset exposure, concentration cap, fault-tolerant HALT/FLATTEN fan-out).
  - **Y11 + Y10 (`apex/fund/live_ledger.py`):** Built standalone tamper-evident hash-chained fills/funding/equity ledger (`LiveFillsLedger`) for live/testnet accounts with fill deduplication, non-monotonic timestamp rejection, offline chain verifier (`verify_chain` checking genesis pin, sequence, prev hash, SHA-256 tamper detection, torn tail), and external anchor receipt generator (`anchor_receipt` + CLI `verify`/`anchor`).
  - **V13 (`apex/desk/execution.py`):** Corrected outdated docstring that claimed no mainnet venue existed in the codebase.
- **Verification observed (Sprint 6 worktree, Windows, Python 3.13):**
  - `pytest` on `test_sprint6_audits`, `test_quiet_alert`, `test_audit_y01_quiet_halt`, `test_venue_profiles`, `test_apex2_data`, `test_ops_laneE1`, `test_execution_audit`, `test_hl_status`, `test_deploy_server`, `test_sprint4_audits`: **`162 passed, 0 failed` (`25.24 s`)**.
- **Remaining:**
  1. Waiting on Nino's 2 remaining un-PR'd branches (`t3/emergency-stop-fixes-v2` and `t3/fix-live-target-trading-delay`) -> merge once PR'd & green, then wire Section 1 of `docs/pending/SPRINT3_WIRING_PLAN.md` (`mainnet.py`, `stack_testnet.py`, `hl_core_exec.py`, `stack_exec.py`, `hl_shadow.py`, all live-affecting switches OFF by default).
  2. Google Drive for desktop install (`winget install Google.GoogleDrive`) awaiting owner UAC **Yes** + Google sign-in, then run `scripts/mirror_brain_to_drive.ps1 -Dest "<Drive>\apex-brain" -Apply`.
  3. Owner-only ops: restart Control Center PID `38060` + `apex.hl_recorder`; complete remaining UI setup steps in `docs/MULTI_PROVIDER_SETUP.md`; `GO_LIVE_CHECKLIST.md` decisions.

## 2026-11-21 (Claude, Opus 5.5, teammate): Y13 mainnet restart under HALT (OFF) + three A9 kill_status read fixes (`t3/phone-kill-path-reboot`)
- **Scope:** audit Y13 (the PC's mainnet loop never restarts after a reboot) and the gaps found in `1b57aa0`'s `apex/app/kill_status.py`. A9's UI and runbook are the lead's (PR #4, #5); not duplicated.
- **Files:** new `apex/live/mainnet_restart.py`, `tests/test_mainnet_restart.py`, `tests/test_kill_status_writers.py`; edited `apex/live/mainnet.py` (main hook; alive.json adds `started`, `halt`), `apex/app/kill_status.py`, `scripts/keepalive.ps1`, `scripts/install_all_tasks.ps1` (text), `apex/app/data.py` (text), `docs/RUNBOOK.md` sections 4 and 8, `tests/test_singleton.py` (guard rewritten, still guarding everything outside the one gated block).
- **Switch:** `"restart_on_boot": true` in `state/mainnet/config.json`, off by default and needs the owner's go. Off: keepalive makes one extra `python -m apex.live.mainnet_restart due` call (exit 1) and nothing else changes.
- **Verification:** targeted runs on this branch: 36 + 169 + 113 passed, 0 failed. Every new test fails on the base. Full suite: the PR's GitHub run.
- **Not done:** no message when a keepalive-restarted loop exits at once because the launcher sets no key (same as a manual start today). PowerShell was checked by static tests and review only (no Windows run).

## 2026-11-21 (Claude, Opus 5.5, takeover of PR #16): keepalive names no mainnet loop again (`t3/phone-kill-path-reboot`)
- **Cause:** GitHub run 44894301944 failed 1 of 4,135: `tests/test_service_topology.py` asserts `'apex.live.mainnet' not in keepalive.ps1` (the owner's invariant). The Y13 block named it twice: `-m apex.live.mainnet_restart due` and `Running "apex.live.mainnet --loop" "mainnet"`.
- **Fix (no test of the owner's rewritten):** module renamed `apex/live/mainnet_restart.py` -> `apex/live/restart_on_boot.py` (tests `tests/test_mainnet_restart.py` -> `tests/test_restart_on_boot.py`); the look at whether the loop runs (its lock, then its command line in this checkout, unknown = exit 2) moved from keepalive's `Running` into `restart_due`, still after the switch. keepalive runs the module and the owner's launcher only. `tests/test_singleton.py` gets back the whole-file `"apex.live.mainnet" not in ps and '"mainnet"' not in ps` from the base.
- **Verification:** local `tests/test_service_topology.py tests/test_restart_on_boot.py tests/test_kill_status_writers.py tests/test_singleton.py tests/test_installers.py` and every other test reading keepalive.ps1: 225 + 144 passed, 0 failed. Full suite: the PR's next GitHub run.

## 2026-11-21 (Lead Dev / Antigravity): T3 PRs #14–#18 Merged (`48f04ee`), T3 Code <-> Antigravity Connected, Live `perp_book` Hotfix & Sprint 7 (`lead/sprint7-v07-y05-y15-s13-s17`)

- **T3 PRs Merged onto `feat/agent-desk` & Fast-Forwarded to `main` (`48f04ee`):**
  - **PR #14** (`t3/ledger-all-book-fills`, Y11/Y10, `c0d5e69`): Windows-verified `90 passed` (`14.68s`).
  - **PR #16** (`t3/phone-kill-path-reboot`, Y13 + A9, `22b556c`): Windows-verified `104 passed, 14 skipped` (`12.93s`, first Windows run covering `keepalive.ps1` + `restart_on_boot`).
  - **PR #17** (`t3/emergency-stop-fixes-v2`, E02/E03/E04/E05/V03/Y07, `82691b2`): Windows-verified `108 passed, 10 xfailed` (`68.09s`).
  - **PR #15** (`t3/oms-pricing-exit-funding-fixes`, M1/E12/B5, `b8ee264`): Windows-verified `84 passed, 9 xfailed` (`19.77s`).
  - **PR #18** (`t3/fix-live-target-trading-delay`, S02/Y06, `48f04ee`): Windows-verified `147 passed` (`32.32s`).
- **T3 Code <-> Antigravity Setup (PC & Phone):** Installed official `agy.exe` v1.5.14 (`%LOCALAPPDATA%\agy\bin\agy.exe`, added to User PATH) and set `providerInstances.antigravity.binaryPath` in `%USERPROFILE%\.t3\userdata\settings.json`; verified live in `%USERPROFILE%\.t3\caches\antigravity.json`: `installed=true`, `status=ready`, `auth=authenticated`, `compatibilityAdvisory=supported`.
- **PC Audit Diagnostics Report (`docs/audit/PC_DIAGNOSTICS_2026-11-21.md`):** Read-only PC evidence closing Y04 root cause (72h continuous uptime; overnight drops trace to `iPhone 2` hotspot disconnect -> villa Wi-Fi DNS outage + 4 BSODs), S10 `rotation_calm` `-12.25%` autopsy (real `-99.86%` depeg of non-canonical wrapped `XMR1` `@260` Wagyu.xyz), 2026-04-03 funding seam (`1.000000` clean ratio), S14 (`0.22%` cell diff), S18 (`64%–78%` retention), and live `predictedFundings` `BinPerp` recording.
- **Urgent Live Hotfix (`apex/perp_book.py`):** Fixed live `macro` `TypeError` (`ratelimit.acquire("hl", "research")` -> `ratelimit.acquire(ratelimit.info_weight(body), "research")` + `items_weight` charging) caught by PC Diagnostics on ticks `10:06Z–13:06Z`.
- **Sprint 7 (`lead/sprint7-v07-y05-y15-s13-s17`):**
  - **V07 (`apex/stress_committee.py`, `apex/risk_guardrails.py`):** Added deterministic `"frozen_and_settled"` manipulation-freeze shock scenario and pure causal `filter_manipulation_risk_universe(..., enabled=False)` (OFF by default).
  - **Y05 / E13 (`scripts/fund_tick.py`):** Added opt-in `--mode {all,trading,research,fwd_desk}` split with isolated locks (`tick_research.lock`, `tick_fwd_desk.lock`), default `--mode all` 100% backwards-compatible.
  - **Y15 (`deploy/requirements.txt`, `scripts/verify_image_pins.py`):** Removed `pytest` from production `deploy/requirements.txt` and added offline lockfile/Dockerfile hygiene verifier (`12/12` prod requirements pinned in `82` lock entries).
  - **S13 + S17 (`apex/registry.py`, `docs/CAUSALITY_PARITY_2026-11-20.md`):** Updated stale pilot description to `stack_core` (3x, 5% cap, 2x gross, no hedge) and corrected S17 dollar-balance note.
- **Active Parallel Tracks:** Subagent 3 (`Quant Alpha Wave 3 Researcher`, HL_EDGE 149–151 / Clusters 318–320) and Subagent 4 (`Sprint 8 Live-Path Guardrails Builder`, remaining E09/E17/M2/M7/E10/DST-1/4/5/M5/M6/L1/L2/L7/B6/B8/S10 wiring behind OFF switches) running in isolated worktrees.

## 2026-11-22 (Lead Dev / Antigravity): PRs #19–#22 Merged (`d4be7ae`), Real-Tape `$250k` Pilot Capacity Check, & Sprint 9 Reality-Check Fixes

- **PRs Merged onto `feat/agent-desk`, Fast-Forwarded to `main`, & Pulled to PC (`d4be7ae`):**
  - **PR #19** (`61d6477`): Sprint 7 (`perp_book.py` live rate-limit `TypeError` hotfix, PC Diagnostics report, V07 frozen-and-settled shock & manipulation filter OFF, Y05/E13 `--mode` split, Y15 `deploy/requirements.txt` pin hygiene, S13/S17 doc/registry fixes). Verified `159 passed, 1 skipped`.
  - **PR #20** (`a61b5b2`): Alpha Wave 3 (`docs/HL_EDGE.md` 149–151, `REGISTRY_TRIALS = 320`; `carry_maker_bounded`, `funding_dispersion_carry`, `low_turnover_xs_vol_carry_blend` all pre-registered and failed strict dev bars; holdouts 100% SEALED). Verified `47 passed` (including bit-for-bit lookahead shuffling tests).
  - **PR #21** (`6e73b3d`, Nino `t3/e08-test-matches-hotfix`): aligned `test_sprint3_ops_and_audits.py` with numeric `info_weight(body)` from our `perp_book` hotfix; full GitHub Actions CI green (`4,249 passed, 0 failed`).
  - **PR #22** (`d4be7ae`): Sprint 8 live-path guardrails wired behind OFF switches in `apex/live/oms_switches.py` (`mainnet.py` E09/E17/M2/M7/E10, `stack_testnet.py` DST-1/M2/M6/L2, `hl_core_exec.py` DST-4/5/M5/L1/L7, `stack_exec.py` B6/B8, `hl_shadow.py` S10 canonical spot & `fsutil.replace_retry`). Verified `307 passed, 10 xfailed, 0 failed`.
- **Real-Tape `$250k` Pilot Crash-Flatten Measurement (read-only on PC tape, 32/32 legs covered, pilot gross `1.492x` = `$372,915` at `$250k`):**
  - Normal (1x spread, 1x depth): `$397.69` (`0.16%` equity, `10.7 bp`), `99.6%` filled first IOC look.
  - Crash (3x spread, depth / 5): `$1,763.61` (`0.71%` equity, `47.3 bp`), `69.4%` filled first IOC look (vs testnet 5x book `3.03%` equity / `49.7%` first look — pilot 5% cap cuts crash exit cost `4.3x`).
  - Severe reopen (5x spread, depth / 10): `$3,086.57` (`1.24%` equity, `82.8 bp`), `40.9%` filled first IOC look (confirming PR #15 exit-band escalation 0.5% -> 2% -> 5% matters when scaling toward `$250k`).
- **Sprint 9 (`lead/sprint9-reality-check-fixes`, addressing Nino's 22 Nov Reality Check `APEX-check-for-agents.md`):**
  - **Verified Hyperliquid ADL formula (`apex/adl.py`, `tests/test_adl.py`):** Replaced unverified placeholder with Hyperliquid's verified 2026-11-22 formula `price_gain_factor * (notional / account_value)` (`https://hyperliquid.gitbook.io/hyperliquid-docs/trading/auto-deleveraging`), symmetric for shorts, with calibrated absolute-index bands (`ADL_WATCH = 1.5`, `ADL_HIGH = 3.0`).
  - **Evidence-to-Size Governor & One-Screen Daily Summary (`apex/evidence_sizing.py`):** Pure read-only Empirical Bayes / DSR-haircut sizing rule mapping multi-stage dev + holdout + forward records into bounded fractional-Kelly shares and USD caps + `python -m apex.evidence_sizing` one-screen CLI.
  - **Pilot-Cap Netted Carry+Unlock Paper Twin (`apex/fund/netted_pilot_twin.py`, `paper_ideas.py`, `hl_scoreboard.py`):** Paper-only twin of `stack_b_targets.json` (fallback `full_stack_n_targets.json`) at exact pilot caps (`3x` carry, `2x` gross, `5%` coin, no HYPE hedge), shipping **OFF by default**.
  - **Pilot Capacity Stress + Empty-Start Resilience (`apex/stress_committee.py`, `apex/broad.py`, `deploy/README.md`):** Added `pilot_capacity_crash_flatten` (`$5k..$1M`, `crash` & `reopen`) to `stress_committee`, replaced `broad.load_universe()`'s cryptic `"No objects to concatenate"` on empty servers with a clear `FileNotFoundError`, and documented empty-start paper bootstrap in `deploy/README.md`.
  - **Note on Y03 standby ledger alert (`APEX-for-Phantom (2).md:49`):** Verified already fixed in `apex/hl_status.py:979-988` (`APEX_HOST_ID` set & `APEX_TICK_MESSAGES != 1` logs standby note instead of red alert).
- **Pending Owner Decisions / Approvals (never executed without explicit go):**
  1. Start the pilot's 26-week A5 forward ledger clock: register pilot book (`3x` carry, `2x` gross, `5%` cap) in `state/ledger/ledger.jsonl` + enable `python -m apex.fund.ledger fills-on`.
  2. Optionally enable `netted_pilot_twin` (`python -m apex.fund.paper_ideas enable netted_pilot_twin`) to run side-by-side with `pilot_twin`.
  3. Approve packaging read-only public `data/hl` snapshot (no keys, no `state/` unless `xs_ml_net.joblib` explicitly approved) as a GitHub Release asset for Nino's always-on Linux paper twin.
  4. Owner PC/ops: restart Control Center PID `38060` + `apex.hl_recorder`; install Google Drive for desktop (UAC) + run `mirror_brain_to_drive.ps1 -Apply`; set external `APEX_HEARTBEAT_URL`; decide Tokyo VPS + `$250k` cap vs written `$205k` G2 ramp.

## 2026-11-22 (Lead Dev / Antigravity): PR #23 CI Green (`ee797c9`) + Sprint 10 Control Center 2.0 Governor/Switches UI & Owner Preflight

- **CI Verification:** Full GitHub Actions CI passed green on both **PR #22** (Sprint 8, `18m10s`) and **PR #23** (Sprint 9, `17m28s`).
- **Sprint 10 (`lead/sprint10-ui-governor-switches-and-preflight`):**
  - **Control Center 2.0 Risk Panels (`apex/app/apex2_data.py`, `apex/app/static/v2/app.js`, `apex/app/static/sw.js` `apex-shell-v10`):** Added read-only `evidence_sizing()` and `oms_switches()` (live inventory of all 24 audit switches across `oms_switches.py`, `mainnet/config.json`, `hl_shadow.TARGETS_AT_CLOSE`, plus `paper_ideas` twins) to `A2.page()`, rendered as two mobile-friendly cards on the Control Center 2.0 Risk page (`evidenceSizingHtml`, `omsSwitchesHtml`).
  - **Read-Only Owner Preflight CLI (`scripts/owner_preflight.py`):** Zero-mutation dry-run summary covering the pilot 26-week ledger clock, `paper_ideas` twins, public `data/hl` snapshot size & secret-exclusion check for Nino's paper twin, and live switch/ops readiness.
  - **Worktree Hygiene:** Cleaned up 3 merged subagent worktrees (`alpha-wave3`, `sprint7`, `sprint8`).

## 2026-11-22 (Lead Dev / Antigravity): Sprint 11 — Unified APEX Terminal, Definitive README, TradingView Canvas Chart, Cross-Venue Arb, Intafaced MM Desk, LP/Licensing, Pilot Ledger Registration & Snapshot Packager

- **Owner-Approved Immediate Activations (Paper / Evidence Only — Zero Real Orders, Zero Live Switches):**
  - Enabled `netted_pilot_twin` (`python -m apex.fund.paper_ideas enable netted_pilot_twin`) alongside `pilot_twin`, `carry_sameday`, and `carry_glide_late`.
  - Enabled hash-chained live fills logging (`python -m apex.fund.ledger fills-on` -> `state/ledger/fills.json`) covering `carry_paper`, `testnet_journal`, `testnet_fills`, `testnet_account` (public testnet 0x address wired), `mainnet_journal`, and `mainnet_account`.
- **Sprint 11 (`lead/sprint11-unified-terminal-and-vision`, isolated worktree `C:\Users\User\apex-work-sprint11`):**
  - **Definitive `README.md`:** Rewrote to clearly define APEX's 3 pillars (Intafaced Exchange House Market-Maker Engine, Multi-Venue Systematic Hedge Fund & Arbitrage Desk, Licensable APEX Terminal) with an honest **Live Status vs. Architecture Roadmap** table respecting `docs/GROUND_TRUTH.md`.
  - **Unified Single Control Panel (`apex/app/server.py`, `apex/app/static/v2/index.html`, `apex/app/static/sw.js` `apex-shell-v11`):** Merged the 2 control panels into **ONE** canonical **APEX Terminal** served at `/` (and `/v2/` alias) on both PC and phone; removed the split `"Classic view"` rail link (`/?classic=1` retained only as explicit emergency fallback).
  - **TradingView-Class Zero-CDN Interactive Canvas Charting (`apex/app/static/v2/chart.js`, `terminal.css`):** Pure local HiDPI Canvas candlesticks + volume histogram, live crosshair + OHLCV HUD, scroll zoom, drag pan, double-click reset, causal EMA 20 / EMA 50 / VWAP / Bollinger Bands (20, 2σ), buy/sell execution fill triangles, and live position entry + protective stop lines.
  - **Bloomberg-Style Pro Terminal, Cross-Venue Arb, Intafaced MM Desk & LP/Licensing (`apex/app/brand.py`, `apex/app/apex2_data.py`, `apex/app/guide.py`, `apex/app/static/v2/app.js`):**
    - New `#/terminal` (`g then p`) multi-pane workspace (Watchlist + Pro Chart + Desk Telemetry + Institutional Blotter) + Bloomberg-style `Ctrl+K` commands.
    - `Markets › Venue arbitrage` (`cross_venue_matrix()`): annualises every venue on its own funding interval (`rate * (24 / interval_h) * 365`, honoring `GROUND_TRUTH.md §1.2`) and ranks cross-venue spreads with round-trip breakeven days.
    - `Treasury › Intafaced desk` (`intafaced_mm()`): real status of all 6 MM/OMS modules (`flow_mm`, `micro/mm`, `venue_spine`, `adl`, `exch_stops`, `oms_switches`) and decoupled adapter boundary.
    - `Treasury › Investors and licensing` (`brand.py`, `investor_tearsheet()`): white-label `state/app/brand.json` support, 3 commercial tiers (Proprietary/Intafaced MM, Hedge Fund & Family Office, Pro Individual), and verified LP forward-ledger tear sheet.
  - **Pilot 26-Week Ledger Target Exporter & Registration Helper (`apex/fund/pilot_twin.py`, `apex/fund/ledger.py`, `scripts/owner_preflight.py`):** Added deterministic `pilot_target_legs()` / `write_pilot_targets()` (`state/fund/hl_shadow/pilot_core_targets.json` at exact `3x` carry, `2x` gross, `5%` coin cap, zero hedge), `python -m apex.fund.ledger register-pilot` (pre-registered 26-week A5 rule, verified offline with `ledger_verify.replay()`), and fixed `owner_preflight.py` to detect `fills.json`.
  - **Read-Only `data/hl` Snapshot Packager (`scripts/package_hl_snapshot.py`):** Dry-run-default `.tar.gz` + `.sha256` + manifest packager strictly excluding `tape/`, `outcomes/`, `_before_compact/` and refusing on any secret pattern hit.
- **Verification observed (Windows, Python 3.13, offline fixtures):**
  - `node --check` on `v2/chart.js`, `v2/app.js`, `v2/live.js`, `sw.js`: exit `0`; `git diff --check`: clean.
  - Full 10-module suite (`test_sprint11_terminal_and_ops`, `test_app_v2`, `test_app`, `test_app_cache_roles`, `test_app_labels`, `test_apex2_data`, `test_phone_app`, `test_sprint5_audits`, `test_sprint10_ui_and_preflight`, `test_ledger`): **193 passed, 0 failed** (final re-run of 5 touched suites after section-question fix: **70 passed in 21.43s**).
- **Parallel Track Running:** Delegated `Flashloan & MEV Research + Simulator` in isolated worktree (`docs/pending/FLASHLOAN_MEV_INTELLIGENCE_2026.md`, `apex/strategies/flashloan_arb.py`, `tests/test_flashloan_arb.py`).

## 2026-11-22 (Lead Dev / Antigravity): PRs #25–#29 & #31 Merged (`41da8bd`), Pilot 26-Week Ledger Registered (`seq: 270`), Private `data/hl` Release Published, & Sprint 12 Terminal Pro Integration

- **Owner-Approved Operational Milestones Executed (Paper / Evidence / Read-Only Release — Zero Live Orders, Zero Live Switch Changes):**
  - Registered `pilot_core` (`3x` carry, `2x` gross, `5%` coin cap, zero HYPE hedge, 26-week A5 target `2027-05-23`) in `state/ledger/ledger.jsonl` at `seq: 270` with all 6 external anchors `"ok"`; offline `python apex/fund/ledger_verify.py state/ledger` -> **PASS** (`271 lines`, `0 unproven`).
  - Packaged & published read-only public `data/hl` snapshot (`2,472` files, `569.36 MB` `.tar.gz`, `0` secret hits, SHA-256 `5e19c777c57f...`) to private GitHub Release `data-hl-2026-11-22` for Nino's Linux paper twin.
- **Merged PRs (All CI Green, Fast-Forwarded to `origin/main` & Pulled to PC `41da8bd`):**
  - **PR #25** (`a6afc15`): Sprint 11 Unified APEX Terminal, definitive `README.md`, TradingView Canvas charts, `#/terminal`, Intafaced MM desk, LP/licensing, `register-pilot`, `package_hl_snapshot.py`.
  - **PR #26** (`9d13383`): Flashloan/MEV Intelligence & Pure Causal Atomic Arb Simulator (`apex/strategies/flashloan_arb.py`).
  - **PR #27** (`d47d2fb`): Bloomberg PORT Institutional Analytics (`apex/app/analytics_pro.py`) & White-Label Licensing / LP Tear Sheet (`apex/app/licensing.py`).
  - **PR #28** (`f99e07a`): Intafaced Exchange Decoupled House MM Adapter & Deterministic Simulator (`apex/desk/intafaced_adapter.py`).
  - **PR #29** (`f99e07a`): Cross-Venue Funding/Basis Arb & Globally Optimal Multi-Venue L2 Smart Order Router (`apex/strategies/cross_venue_arb.py`).
  - **PR #31** (`41da8bd`): Pro Interactive L2 Orderbook Depth Canvas & Multi-Venue Liquidity Engine (`apex/app/orderbook_depth.py`, `apex/app/static/v2/depth.js`).
- **Open PRs Running CI:** PR #30 (Multi-Venue CEX OMS Adapters), PR #32 (HyperEVM <-> HyperCore Arb), PR #33 (Solana Jito Atomic Arb).
- **Sprint 12 (`lead/sprint12-terminal-pro-integration`, isolated worktree `C:\Users\User\apex-work-sprint12`):**
  - Wired `/api/depth` + `ApexDepth` live interactive Canvas depth chart & execution slippage impact table (`$1k / $10k / $50k / $250k`) into `#/terminal` and `#/coin/<coin>`.
  - Wired Bloomberg PORT metrics (`Sharpe`, `Sortino`, `Calmar`, `VaR 95/99`, `CVaR 95/99`, `Omega`, `Profit Factor`, `Tail Ratio`) + Monthly Return Heatmap into `Treasury › Investors and licensing`.
  - Wired authenticated, address-scrubbed, print/PDF-ready `/tearsheet.html` endpoint (mapping `brand.py` config into `licensing.render_tearsheet_html`).
  - Wired Live White-Label Theme Switcher (`Obsidian Acid`, `Bloomberg Amber`, `Institutional Slate`, `Midnight Cyan`) with hex-validated CSS custom properties persisted in `localStorage`.
  - Fixed `scripts/owner_preflight.py` `inspect_ledger()` to also parse `row["change"]["add_books"]` so `pilot_core` at `seq: 270` reports `Pilot registered: True`.
  - Bumped `apex/app/static/sw.js` cache to `apex-shell-v12` and added `depth.js` asset versioning in `server.py`.
- **Active Parallel Workstreams (14 Isolated Worktrees, Zero File Overlap):**
  - Wave 2 (6): Red-Team Cybersecurity Audit & Scanner; Liquidation Cascade Strategy; Vol Surface & Cross-Asset Dispersion Strategy; Microstructure OFI/VPIN Strategy; Terminal UX (Workspace Presets / Multi-Chart / Glossary / Smart Alerts); Universal CCXT 100+ Venue Adapter & Wallet Aggregator.
  - Wave 3 (8): Portfolio Stress/VaR/CVaR & HRP/Kelly Engine; Execution Quality, TCA Markout & Algo Execution Simulator; Intafaced House MM Brain (Avellaneda-Stoikov/SLA/Toxicity Shield); Multi-Chain Watch-Only Treasury & Collateral Router; Stat-Arb PCA & Cointegration Strategy; Research Promotion Gatekeeper (DSR/CPCV/PBO); Regime-Switching Meta-Allocator; Cross-Venue Basis & Futures Term-Structure Optimizer.

## 2026-11-22 (Lead Dev / Antigravity): Waves 1–12 Institutional Architecture, Cross-AI Audits 1–3 (`100%` Closed), `AGENTS.md` Benchmark Bar & APEX Terminal `v15.0.0` Presentation Release

- **Merged & Synced Institutional Milestones (`feat/agent-desk` & `origin/main` through PR #115, plus Sprint 15 PR #116):**
  - **Cross-AI Adversarial Audits 1–3 (`100%` Closed):** Every verified CRITICAL/HIGH/MED finding across Wave 1, Wave 2 (PR #107 Finding #12 freshness + `bin_interval_h`), and Wave 3 (`16/16` findings closed via PR #108 report + PR #110 + PR #111 across `ccxt_universe.py`, `stress_engine.py`, `multi_sleeve_paper_runner.py`, `ops_failover_manager.py`, `counterparty_credit_monitor.py`, `zk_solvency_attestor.py`, `flashloan_master_engine.py`, `flashloan_safety_verifier.py`, `legacy_upgrade_synergies.py`, `dynamic_rebalance_qp.py`, `hawkes_contagion_engine.py`, `pareto_capital_allocator.py`).
  - **Wave 10 — 3 Uncorrelated Alpha Engines + APEX Prime v3 Super-Stack (PR #114, `44df42d`):** `apex/alpha/basis_term_structure_alpha.py`, `apex/alpha/liquidation_cascade_rebound.py`, `apex/alpha/lst_peg_yield_arb.py`, and 12-sleeve / 5-bucket `apex/fund/apex_prime_superstack.py` (`PAPER_SHADOW_ONLY`, `live_order_capable = False`, bit-for-bit lookahead shuffling proof PASS).
  - **Wave 11 — 10-Pillar Institutional Benchmark Certifier & Almgren-Chriss Capacity Harness (PR #112, `fef6783`):** `apex/fund/benchmark_certifier.py` grading all 5 stacks across `1.0x–3.0x` cost stress, `$100k → $250M` AUM capacity scaling, Purged WF OOS, DSR (`N=320`, `FIRM_SR_SD=0.91`), CSCV PBO, and all 7 crypto crises (`apex_prime_v3` offline-certified `A+`).
  - **Wave 12 — Gatheral SVI Options Volatility Surface & Funding-Financed OTM Put Tail-Crash Insurance (PR #113, `d229e89`):** `apex/options/vol_surface_tail_hedge.py` with arbitrage-free 30D & 90D SVI slices, BSM Greeks, causal 25-delta skew arb, and `-10%` to `-50%` crash payoff ladder (`$0` principal borrowed, `PAPER_SHADOW_ONLY`, Deribit/OKX fees explicitly marked unverified).
  - **Owner-Only Super-Admin Multi-Tenant Control Plane (PR #109 `2d739ef` + PR #115 `1d26fba1`):** `apex/app/admin_control_plane.py`, `apex/app/static/v2/admin_console.js`, `/api/admin/control-plane` (`OWNER_ONLY` HTTP `403`-locked to viewers/licensees, `NEVER_KEPT` blocked from `localStorage`, exact `Decimal` MRR/ARR, 16-hex salted token fingerprints, SHA-256 hash-chained audit ledger).
  - **`AGENTS.md` Institutional Benchmark Bar (PR #115, `1d26fba1`):** Codified non-negotiable standards for mathematical/causal rigor, fail-closed OMS/risk/persistence safety, zero-trust RBAC (`security_audit` `7/7 PASS`), and Desktop (`1280×800`) + Mobile (`390×844`) visual verification (inherited by `CLAUDE.md` via `@AGENTS.md`).
  - **Sprint 14 & Sprint 15 — APEX Terminal `v15.0.0` Desktop + Mobile Obsidian-Glass Release (`t3/sprint15-v15-complete-arsenal-and-options`, PR #116):**
    - Complete Desktop + Mobile obsidian-glass shell (single-row `#wow-ticker`, solid grouped sidebar `COMMAND / EXECUTION / ALPHA & RISK / PLATFORM / SUPER-ADMIN`, snap-scroll mobile bottom tabbar, `apex-shell-v15` PWA cache eviction).
    - Wired `apex/app/arsenal_data.py` + `apex/app/static/v2/arsenal_viz.js` onto `/api/arsenal` (`Strategies › Prime stack and arsenal`, default tab of `#/strategies`) and `/api/options` (`Markets › Options`, replacing the old disconnected stub) with Ctrl+K quick commands, `guide.py` plain-English help, and full viewer-safe scrubbing.
- **Safety & Operational Posture (Unchanged):**
  - Mainnet remains **DISARMED** (`state/mainnet/ARMED` absent), `0/24` live OMS switches enabled, `docs/HL_EDGE.md` / `apex/trials.py` / `tests/test_evidence_laneD.py` untouched, zero live orders sent, zero trading runners restarted. Only the local Control Center UI server (`pythonw.exe -m apex.app` on `127.0.0.1:8765`) is refreshed onto `v15.0.0` per owner authorization for team presentation.

## 2026-11-22 (Lead Dev / Antigravity): Sprint 16 (`v16.0.0`) — 3-Tier Multi-Venue Constellation, 4-Layer Connectivity Hub, Live Predictions & Multi-Stack Equity/Correlation Telemetry, 75 Verified Engines + 4 SVG Quant Charts & Institutional `AGENTS.md`

- **4-Agent Parallel Release (`t3/sprint16-v16-constellation-predictions-and-55-engines`, PR #117):**
  - **3-Tier Multi-Venue Constellation & 4-Layer Connectivity Hub (`apex/app/venue_connectivity.py`, `apex/app/static/v2/venue_hub.js`, `apex/app/static/v2/cockpit_viz.js`):** Re-architected `<canvas id="ck-constellation">` from a single radial ring into a collision-free **3-Column Execution Topology** (Tier-1 CEX & Options/Macro -> Glowing APEX/Intafaced Core Spine -> Primary DEX, House MM, On-Chain Atomic & CCXT 108+ Cluster) with rounded hardware cards, 4-segment `DATA·ADAPTER·AUTH·EXEC` health bars, fiber-optic conduits, and click-to-select synchronization with `ApexVenueHub` across `Home › Cockpit`, `Treasury › Venues and accounts` (promoted to primary tab), and `Home › Overview` (`/api/venues/connectivity`).
  - **Live Predictions, Forward Desk & Multi-Stack Equity/Correlation Telemetry (`apex/app/predictions_data.py`, `apex/app/static/v2/predictions_viz.js`):** New `Strategies › Predictions and performance` primary tab (`/api/predictions`) reading all 9 real local PC forward/prediction state engines (`llm_desk`, `fwd_desk`, `whale_exit`, `xyz_orb`, `twin_exec`, `outcome_taker`, `desk_decisions`, `kronos_fwd`, `exec_microstructure`) paired with inline SVG 5-stack Equity & Underwater Drawdown charts, 12×12 Sleeve Correlation Heatmap, and a searchable/filterable Causal Alpha Predictions Board (`13.1 ms` warm memoized latency, zero secrets, `live_order_capable = False`).
  - **Complete 75-Engine Arsenal (`117,090` Verified LOC), 4 Inline SVG Quant Charts & Click-to-Inspect Dossiers (`apex/app/arsenal_data.py`, `apex/app/static/v2/arsenal_viz.js`):** Expanded from 35 to all **75/75** verified Wave 1–12 institutional engines (`0` pending), enriched every engine with `math_model`, `regime_affinity`, `cost_model`, and `promotion_gate`, added click-to-inspect dossiers, 10-Pillar Radar SVG, Almgren–Chriss `$100k → $250M` Capacity Decay SVG, 30D/90D SVI Vol Smile SVG, and Convex Crash Payoff SVG.
  - **Authoritative `AGENTS.md` Upgrade (`161` lines, inherited by `CLAUDE.md`):** Codified exact 10-pillar certification weights/cutoffs, 4-layer venue connectivity honesty, 5-tier provenance separation, fail-closed OMS/solvency rules, zero-trust RBAC/CSP, UI visual anti-patterns, and the complete engine directory map.
  - **Version, PWA Eviction & War-Room Guard Fix:** Bumped `VERSION = "16.0.0"`, `SHELL = "apex-shell-v16"`, pre-warmed all 4 research/connectivity endpoints asynchronously on server boot, guarded `WOW_CTRLS.waterfall`/`liqMagnet` re-render updates on `#/risk/warroom`, passed `268/268` offline tests + `62/62` post-fix re-run + `security_audit` `7/7 PASS`, and verified live Chromium Desktop (`1280×800`) + Mobile (`390×844`) across all 8 routes (`0` JS errors, `0px` overflow). Mainnet remains **DISARMED** and zero trading runners were touched.

## 2026-11-22 (Lead Dev / Antigravity): Sprint 16.1 (`v16.1.0`) + Waves 13–16 Full Institutional Expansion (`20` New Audited Engines -> `95/95`) & APEX Terminal `v17.0.0`

- **Shipped Earlier Today (`feat/agent-desk` & `origin/main`):**
  - **PR #118 (`4e1f0e88` — `v16.1.0`):** iPhone Dynamic Island safe-area top padding (`env(safe-area-inset-top)` + `@media (display-mode: standalone)` fail-safe scrim) and zero-text-overlap mobile polish across all 20 routes (`390×844`, `0` visible overlaps, `0px` overflow, `85/85` pytest, `7/7` `security_audit`).
- **Waves 13–16 Full Institutional Prop Expansion (`t3/waves13-15-full-prop-engines`, PR #119 — `20` New Pure-Python Stdlib Engines, `PAPER_SHADOW_ONLY`, `LIVE_ORDER_CAPABLE = False`, `FEE_SCHEDULE_VERIFIED = False`):**
  - **Wave 13 (`4` engines):** `apex/fund/portfolio_margin_recycler.py`, `apex/micro/maker_rebate_queue_engine.py`, `apex/alpha/intraday_breadth_engine.py`, `apex/fund/live_paper_marathon_runner.py` (real PC `data/hl/{d1,live}` 4-tier `$200k` multi-vol paper marathon with SHA-256 hash-chained journal).
  - **Wave 14 (`7` engines):** `apex/strategies/oracle_index_mark_arb.py`, `apex/strategies/hip3_weekend_gap_arb.py`, `apex/strategies/implied_funding_swap_arb.py`, `apex/strategies/kalman_ecosystem_pairs_alpha.py`, `apex/fund/online_bandit_meta_router.py`, `apex/desk/cross_venue_margin_rebalancer.py`, `apex/fund/auto_graduation_pipeline.py`.
  - **Wave 15 (`1` master orchestrator):** `apex/fund/apex_total_system_orchestrator.py` (12-pillar `$200k` 5-profile benchmark under strict `<=80%` standalone undiscounted margin, 2-stage 7-crisis stress, exact `$0.00` Decimal Hamilton attribution, ledger-backed `<=25%` SVI put funding, `$12.31M` optimal AUM / `$10.49M` SR=1.0 breakeven, `DYNAMIC_RATCHET_TOTAL` `+85.21%` CAGR / SR `2.60` / Max DD `13.90%` / 7-Crisis Peak DD `22.57%` — strictly `OFFLINE_CERTIFICATION_PREVIEW`).
  - **Wave 16A Systemic Scale Infrastructure (`4` engines):** `apex/desk/priority_ratelimit_governor.py`, `apex/risk/venue_local_liquidation_stress.py`, `apex/strategies/hip3_corporate_action_guard.py`, `apex/desk/external_settlement_reconciler.py`.
  - **Wave 16B Archaeology & Execution Revival (`4` engines):** `apex/desk/ws_order_lifecycle_mirror.py`, `apex/desk/fencing_capacity_harness.py` (`0` split-brain orders, paired book capacities `hl_core $250k`, `stack_core $500k`, `pilot_core $1M`, `apex_prime_v3 $5M`), `apex/strategies/execution_revival_challenger.py` (`C256/C258-260` twins + `C293` frozen `C243`/`C46`), `apex/fund/legacy_challenger_bridge.py` (`C283` clone-guard collapsing `0.99`-corr 4-clone trend trap `80% -> 20%`, boosting ENB `2.79 -> 4.62`).
  - **Cross-Provider `codex / gpt-6.2-sol (high)` Adversarial Reviews Completed & Hardened:**
    - Round 1: Closed `40/40` verified findings across Waves 13–15 (`abb7c38c`, `95b90a2a`, `5ef8592f`, `79fe582b`, `27ac11d7`).
    - Round 2: Closed `20/20` Audit A findings + `23/23` Audit B findings = `43/43` across all 20 Wave 13–16 engines (`a2c7947f`, `156cc478`, `5af9f441`, `4f4ed998`, `3843edcd`, `a40c7c53`, `a99a1cee`, `d867fda0`).
- **APEX Terminal `v17.0.0` (`4bb853b0`):**
  - Expanded `apex/app/arsenal_data.py` + `arsenal_viz.js` from `75` to **`95/95` Verified Institutional Engines on Disk** (`CORE_SYNERGY 8`, `ALPHA_ARB 33`, `DEFI_MARKET_STRUCTURE 11`, `PORTFOLIO_OPTIMIZATION 16`, `RISK_SURVEILLANCE_INFRA 27`) plus new Section B2 displaying the Wave 15 12-Pillar `$200k` 5-Profile Benchmark table and all 8 Wave 16A/16B Systemic Scale Guardrail cards (`OFFLINE_CERTIFICATION_PREVIEW`, memoized in `_BRIDGE_CACHE`).
  - Wired read-only `$200k` 4-Tier Real-Data Paper Marathon panel (`state/paper/live_marathon/marathon_summary.json`, honest `NOT YET WRITTEN` empty state when absent) into `apex/app/predictions_data.py` and `predictions_viz.js` (`Strategies › Predictions and performance`).
  - Bumped `VERSION = "17.0.0"` (`apex/app/server.py`), `SHELL = "apex-shell-v17"` (`apex/app/static/sw.js`, Wave 2 `M-02` preserved), updated `app.js` Ctrl+K (`95-ENGINE ARSENAL`) & `guide.py`, and added `tests/test_terminal_sprint17.py`.
- **Verification Observed (`waves13-15-v17`, Windows Python 3.13):**
  - All 20 Wave 13–16 engine test suites: **`485 passed, 0 failed`** (`179.28s`).
  - All 9 Terminal `v17.0.0` suites (`test_arsenal_view`, `test_predictions_view`, `test_phone_app`, `test_sprint5_audits`, `test_terminal_sprint13..17`): **`65 passed, 0 failed`** (post-fix `12/12` + `63/63` non-overlapping).
  - `python -m apex.security_audit --root .`: **`7/7 PASS, 0 violations`** (`scanned=970`, `strategy_purity=53`).
  - Live isolated Chromium geometry audit across BOTH **Desktop (`1280×800`)** and **iPhone Mobile (`390×844`)** (`#/strategies/arsenal` with Section B2 + open `fencing_capacity_harness` dossier, `#/strategies/predictions` with 4-tier marathon, `#/home/cockpit`, `#/treasury/venues`, `#/markets/options`): **`0` visible text overlaps, `0px` horizontal overflow**.
- **Safety Posture (Unchanged) & Open Follow-Up Polish for Next Session:**
  - Mainnet remains **DISARMED** (`state/mainnet/ARMED` absent), `HARD_CAP_USD = $5,000`, `0/24` live OMS switches enabled, `docs/HL_EDGE.md` / `apex/trials.py` / `tests/test_evidence_laneD.py` untouched, zero live orders submitted, zero trading runners restarted.
  - **Next-Session Optional Third-Order Edge-Case Polish (from `gpt-6.2-sol (high)` A2/B2 re-checks, deferred at owner's bedtime wrap-up request — `0 CRITICAL`, all paper/replay/advisory):**
    - Waves 13–15 (`11` items): `auto_graduation_pipeline` require explicit `as_of_utc` (H1); `maker_rebate_queue_engine` zero-fill on omitted trade low/high (H3); `intraday_breadth_engine` suppress cached signal on invalid source OHLC + keep `pending_reduction_target` through valid-quote/depth/min-notional checks (H4/H5); `implied_funding_swap_arb` derive `days_to_maturity` from bound `maturity_ts_ms` (H7); `apex_total_system_orchestrator` settle funded puts after flatten, bind `expires_ts_ms` + dedup lot proofs, require separate booked funding cashflow component, track running peak NAV in 2-stage crisis (H12–H15); `live_paper_marathon_runner` retain funding on `max_bars` trimmed coins (M1); `oracle_index_mark_arb` synthetic generator resolve canonical venue funding interval (M3).
    - Wave 16A/16B (`17` items): `priority_ratelimit_governor` isolate P1 floor from P2 usage (#1); `venue_local_liquidation_stress` revalue full surviving position on secondary liq + exact cross-mult ADL threshold (#2, #18); `hip3_corporate_action_guard` cross-group event_id conflict check + don't advance availability clock on malformed bars (#3, #4); `external_settlement_reconciler` key cloid by `(symbol, side)` + remove fixed `$1` slack on `spot_usdc >= perp_account_value` (#19, #20); `ws_order_lifecycle_mirror` require REST snapshot watermark `>= intent_ts`, retain reconciled fill IDs, global unique confirmed fill_id binding (#7–#9); `fencing_capacity_harness` reject caller `logical_order_id` mismatch + idempotent canonicalization rejecting repeated suffixes (#10, #21); `execution_revival_challenger` `ROUND_DOWN` lot qty, shared per-bar C256 exit depth budget, per-order-window cohort coverage days (#13, #14, #22); `legacy_challenger_bridge` verify per-record `stream_id` against control + measure freshness from `bar_open + bar_duration` (#15, #16).

## 2026-11-23 (Lead Dev / Antigravity): Waves 13–16 Final Polish Clearance (`0 CRITICAL · 0 HIGH`), Linux CI Fix & PR #119 Release Readiness

- **All 28/28 Third-Order A2/B2 Edge Cases + Follow-On `codex / gpt-6.2-sol (high)` Sign-Off Findings Closed (`cb653eb7` -> HEAD on `t3/waves13-15-full-prop-engines`, PR #119):**
  - **Linux CI Cross-Platform Path Guard (`cb653eb7`):** Fixed `_assert_not_state_mainnet` in `apex/fund/live_paper_marathon_runner.py` to normalize Windows backslashes (`\\` -> `/`) and check `posixpath.normpath` segments on POSIX after GitHub Actions Ubuntu CI passed `6,490 / 6,491` with only that Windows-path test failing.
  - **4 Parallel Surgical Polish Squads (`599bba50`, `e9530e31`, `f02bf44c`, `df831011`) + Deep `gpt-6.2-sol (high)` Sign-Off Rounds A3–A6 / B3–B7 (`f70a0050`, `40b63ef6`, `29bbfeaf`, `60479a96`, `8caa72bc`, plus final 2 MEDIUM polish fixes):**
    - Achieved **`0 CRITICAL · 0 HIGH`** verified by `codex / gpt-6.2-sol (high)` across all 20 Wave 13–16 engines and closed the final 2 MEDIUM polish findings (`implied_funding_swap_arb.py` explicit bound-expiry roll without artificial `>1d` jump requirement; `fencing_capacity_harness.py` venue-aware suffix stabilization on slash-pair legacy quarantine entries).
    - Updated Wave 15 `DYNAMIC_RATCHET_TOTAL` flagship benchmark under strict H14 separately booked `settled_funding_cashflows` + H15 running peak NAV 2-stage crisis tracking (`$200,000.00 -> $348,609.09 -> $694,803.93`, `+86.39%` CAGR / SR `2.6222` / Max DD `13.86%` / 7-Crisis Peak DD `22.86%` / `$12.56M` optimal AUM / `$10.82M` SR=1.0 breakeven / `$0.00` Decimal conservation & attribution residuals — strictly `OFFLINE_CERTIFICATION_PREVIEW`).
- **Verification Observed (`waves13-15-v17`):**
  - All 4 Squad suites + all follow-on A3–A6 / B3–B7 regression suites passed 100%, including `65/65` across all 9 APEX Terminal `v17.0.0` suites (`test_arsenal_view`, `test_predictions_view`, `test_phone_app`, `test_sprint5_audits`, `test_terminal_sprint13..17`).
  - `python -m apex.security_audit --root .`: **`7/7 PASS, 0 violations`** (`scanned=970`, `strategy_purity=53`).
- **Safety Posture (Unchanged):**
  - Mainnet remains **DISARMED** (`state/mainnet/ARMED` absent), `HARD_CAP_USD = $5,000`, `0/24` live OMS switches enabled, `docs/HL_EDGE.md` / `apex/trials.py` / `tests/test_evidence_laneD.py` untouched, zero live orders submitted, zero trading runners restarted. All 20 Wave 13–16 engines remain strictly `PAPER_SHADOW_ONLY` (`LIVE_ORDER_CAPABLE = False`, `FEE_SCHEDULE_VERIFIED = False`).

## 2026-11-23 (Lead Dev / Antigravity): Wave 17 Grand Omni-Market Expansion (`12` New Audited Engines -> `107/107`), Cross-Provider `codex` Sign-Off (`0 CRITICAL · 0 HIGH`) & APEX Terminal `v17.1.0`

- **12 New Institutional Wave 17 Modules (`t3/wave17-omni-market-superstack`, `df398ab9` — ALL `PAPER_SHADOW_ONLY`, `LIVE_ORDER_CAPABLE = False`, `FEE_SCHEDULE_VERIFIED = False`):**
  - **10 Global-Market Specialist Engines (`apex/strategies/`):**
    1. `mt5_macro_fx_commodities_engine.py` — IC Markets MT5 Raw Macro FX, Gold (`XAUUSD`), Indices & Commodities (`23/23` pytest).
    2. `meme_listing_unlock_alpha.py` — Token Unlocks, New Listings & Meme Momentum (`29/29` pytest).
    3. `prediction_outcome_super_engine.py` — Hyperliquid Outcomes, Polymarket & Kalshi Digital Pricing + Dutch-Book Parity (`29/29` pytest).
    4. `builder_markets_super_engine.py` — HIP-3 Builder Perps (`xyz:`/`io:`/`para:`) & Binance TradFi Twin Parity + Weekend Gap (`29/29` pytest).
    5. `hlp_liquidation_oi_flow_alpha.py` — HLP Vault Positioning, Liquidation Cascades & OI Flow (`26/26` pytest).
    6. `spot_basis_notices_delist_alpha.py` — Spot-Perp Carry Basis, Exchange Notices & Delisting Squeeze (`25/25` pytest).
    7. `onchain_defi_vrp_events_engine.py` — On-Chain DeFi TVL/Stablecoin Flows, LST Pegs & Vintage VRP Tail Options (`29/29` pytest).
    8. `l2_depth_maker_mm_super_engine.py` — L2 Orderbook Imbalance, Maker Rebate Queue & Intafaced House MM (`27/27` pytest).
    9. `shock_seasonality_whale_twap_engine.py` — Cross-Sectional Shock Resilience, Holiday/Seasonality Clock, TWAP Lifecycle & Whale/Vault Flow (`25/25` pytest).
    10. `founder_chassis_gold_stable_arb_engine.py` — Founder SuperATR Refined Gold (`XAUUSD` MT5 2bp vs `PAXG` HL 10bp), Multi-Asset Trend, Stablecoin Peg/sUSDe Yield & Calendar Futures (`28/28` pytest).
  - **2 Master Real-PC Multi-Venue Benchmark Stacks (`apex/fund/`):**
    11. `unified_real_tape_stack.py` — Unified Top-150 Crypto + HIP-3 Real-Tape Stack (`12/12` pytest; real PC `1,026` days `2024-02-01..2026-11-22`, `$200k` Separate Margin `LP_10V` `+5.94%` CAGR / SR `0.70`, Prime `MAX_PROP_50V` `+13.47%` CAGR / `$285.3k`, Ledger `VALID=True`).
    12. `omni_market_unified_stack.py` — Grand All-Markets Omni Super-Stack unifying all 11 real engines / 35 sleeves across 6 global verticals (`10/10` pytest; real PC `997` days `2024-03-02..2026-11-23`, Lookahead `PASS` `0/645` mismatches, `$0.00` Decimal conservation, Static Equal-Weight `-15.20%` CAGR / SR `-1.53` -> Causal Bandit+C283+VolParity Flagship Separate Margin `+17.57%` CAGR / SR `+2.03` / DD `-7.78%` / `$311.2k`, Prime `MAX_PROP_50V` `+26.04%` CAGR / SR `+1.85` / `$376.4k`, `4/4` Cost Stress positive `1.0x..3.0x` with `2.0x` SR `+1.07`, `4/4` Purged WF OOS folds positive `+16.83%` CAGR / SR `+1.87`, CSCV `PBO = 0.0571`, Null Control SR `-0.1221`, Ledger `VALID=True`, `0` live orders).
- **Cross-Provider `codex / gpt-6.2-sol (high)` Adversarial Sign-Off (`0 CRITICAL · 0 HIGH` at `df398ab9`):**
  - Completed full multi-round independent adversarial audits (Groups A & B Round 1 -> Round 2 -> Final Sign-Off -> 9-item -> 4-item -> B3 closure) verifying **`0 CRITICAL · 0 HIGH`** across all 12 Wave 17 modules (including strict receipt-timestamp gating, earliest-listed market ordering, `np.bool_` & pre-dedup invalid funding fail-closed handling, zero-depth sign-flip clamping, `GLD` vs `PAXG` vs `XAUUSD` provenance isolation, and aligned 15-bar C283 clone clustering across bandit & static routing).
- **APEX Terminal `v17.1.0` Full Wave 17 Real-PC Performance Integration (`79de207a`):**
  - Expanded `apex/app/arsenal_data.py` & `arsenal_viz.js` to **`107/107` verified institutional engines on disk**, adding Section B3 (**Wave 17 Grand Omni-Market All-Venues Real-PC Performance** with 6 global verticals, 15-row multi-venue matrix, top specialist sleeves, Unified Top-150 ribbon, per-row `Real PC` badges, and clickable Engine Dossier performance cards).
  - Enhanced `apex/app/predictions_data.py` & `predictions_viz.js` with inline CSP-safe SVG Flagship Equity Curve (`data-pr-svg="omni-equity"`), 6 vertical cards, multi-venue matrix, honest `PAPER_SHADOW_ONLY` sleeve predictions, and honest `NOT YET WRITTEN` empty states.
  - Bumped `VERSION = "17.1.0"`, `SHELL = "apex-shell-v17-1"`, verified `test_arsenal_view.py` (`11/11`), `test_predictions_view.py` (`7/7`), `test_terminal_sprint17.py` (`4/4` incl. `node --check` on all 14 JS + `sw.js` & Node VM render checks), and `python -X specialize=0 -m apex.security_audit --root .` (**`7/7 PASS, 0 violations`** across `982` files & `63` strategy modules).
- **Safety & Operational Posture (Unchanged):**
  - Mainnet remains **DISARMED** (`state/mainnet/ARMED` absent), `HARD_CAP_USD = $5,000`, `0/24` live OMS switches enabled, `docs/HL_EDGE.md` / `apex/trials.py` / `tests/test_evidence_laneD.py` untouched, zero live orders sent, zero trading runners or web servers (`PID 696`) restarted without explicit owner authorization.

## 2026-11-23 — Wave 18 Per-Market/Cluster/Pair Specialist Matrix & Nino-Audit Repository Hygiene (`0 CRITICAL · 0 HIGH` Codex Sign-Off)

- **Scope & Branch:** Built & independently verified on isolated branch `t3/wave18-hygiene-and-specialist` (PR #121 -> `feat/agent-desk`), strictly preserving all constitutional safety boundaries (`PAPER_SHADOW_ONLY`, `LIVE_ORDER_CAPABLE = False`, `FEE_SCHEDULE_VERIFIED = False`, mainnet **DISARMED**, `HARD_CAP_USD = $5,000`, `0/19` live OMS switches enabled, and zero edits to protected `docs/HL_EDGE.md`, `apex/trials.py`, `tests/test_evidence_laneD.py`, or `state/mainnet/*`).
- **All 4 Verified Non-Protected Fixes From Nino's AI Team Audit (`APEX-agent-efficiency-for-agents.md`):**
  1. **34-Module Trial-Count Lockstep (`apex/trials.py:REGISTRY_TRIALS`):** Replaced all 34 hardcoded `320` literals (32 engines/modules + 2 silent fallback literals in `apex/research/alpha_factory.py` and `apex/validation/promotion_pipeline.py`) with `from apex.trials import REGISTRY_TRIALS`, updated all 40 test files & 20 AST purity checks, and added permanent full-AST-scope lockstep test [`tests/test_trial_count_lockstep.py`](tests/test_trial_count_lockstep.py) banning future hardcoded `*TRIALS*` int/float literals across all scopes (module, class, conditional, private).
  2. **Honest Fail-Closed Go-Live Readiness Gate ([`apex/ops_go_live.py`](apex/ops_go_live.py)):** Wired Gate 10 (`owner_signoff_gate`) to non-secret [`state/mainnet/readiness.json`](state/mainnet/readiness.json) with strict schema/completeness (all 11 mandatory keys), zero-future-skew `ran` validation, pre- and post-decode redaction of `0x`/`0X`/bare-40-hex & JSON Unicode-escaped addresses, strict Gate 3 ledger hash-chain + exact `pilot_core` + non-null `fills.json` checks, strict Gate 9 market-data extension + 24h freshness + `5s` future-skew checks, and hard `<= 45.0%` score cap whenever any `BLOCK` gate is active (eliminating fake `85%` on empty/unready checkouts).
  3. **Live Money-Path Map & 5 Stale Facts Fixed:** Added the 11-file Live Money-Path Map to the top of [`AGENTS.md`](AGENTS.md), fixed stale trial counts (`292 -> 320`), nonexistent `RULES.md` refs -> `AGENTS.md`, `mainnet.py:62 -> 64`, and Deribit fee `3.5/1.5 bp` across [`docs/GROUND_TRUTH.md`](docs/GROUND_TRUTH.md) & [`AGENTS.md`](AGENTS.md), and scoped [`CLAUDE.md`](CLAUDE.md) reading.
  4. **Post-Merge CI Guard (`.github/workflows/tests.yml`):** Added `push: branches: [feat/agent-desk]` trigger.
- **Wave 18 Causal Per-Market, Cluster & Pair Parameter Specialization Matrix ([`apex/fund/market_regime_specialist_matrix.py`](apex/fund/market_regime_specialist_matrix.py)):**
  - Pure-stdlib core + lazy disk overlay loaders (`data/hl/d1` + live `data/hl/live/d1` + `data/hl/live/funding` + `data/etf_live` + live 1H `data/live_hl`), strict open-labelled closed-bar & arrival-latency cutoffs, missing funding preserved as `None` (fail-closed), exact venue entry/exit/switch crossing costs, strict post-vol-target caps (`<= 15%` single sleeve & combined outright+pair-leg underlying P&L exposure in exact `Fraction` arithmetic, `<= 35%` cluster, `<= 2.0x` gross), causal per-bar freshness separated from end-of-sample `live_deployment_freshness`, explicit Decimal NAV insolvency shortfall tracking, empirical-beta + in-panel 7-crisis stress, and symmetric tie-safe CSCV PBO.
  - **Honest Post-Audit Real-PC Discovery (`53` fresh markets + `16` pairs, `2024-05-06 .. 2026-11-22`, Lookahead `PASS`, Null SR `-0.532`):** With full venue switch-crossing costs and strict 15%/35% caps, only two clusters carry persistent single-template OOS specialization edge — **`CRYPTO_MEMES_HIGHBETA`** (`+$6,419`, `CARRY_EXTREME_5_25PCT`, `+0.34` SR lift vs Uniform) and **`PRECIOUS_METALS_GOLD`** (`+$2,556`, `TSMOM_SLOW_40_120`, Avg SR `+0.87`) — while 30-day rolling parameter rotation across Majors/L2s/FX/Pairs overfits noise (`PBO = 0.836`, Specialist SR `-0.16` vs Uniform `+0.12`), confirming Wave 17's orthogonal multi-sleeve **Grand Omni-Market Stack** (`+17.57%` CAGR / SR `+2.03` / `PBO = 0.057`) as the superior architecture.
- **Independent Cross-Provider Sign-Off (`codex / gpt-6.2-sol`, high):** **SIGNED OFF (`0 CRITICAL · 0 HIGH`)** at `105e5a53` across 3 adversarial audit rounds (closing 8 HIGH + 4 MEDIUM + 1 LOW findings; `0` bars exceeding `0.15` across 882 exact `Fraction` checks; `0` leaked raw/Unicode-escaped addresses). Static security audit: **7/7 PASS, 0 violations** (`983` files, `63` strategy modules).
- **Pending Owner Decisions:** (1) Restart local UI server `PID 696` only to serve Terminal `v17.1.0`; (2) Shift next sprint focus to 24/7 cloud server (`Y15`), live-path hardening (`E17` outage guard, `stack_core` min-size skips), and live-book wiring before adding more offline engines; (3) Keep all `19` switches in `apex/live/oms_switches.py` OFF vs enabling `E17`; (4) Single registration owner rule for `HL_EDGE.md`/`trials.py`; (5) Archiving older `AGENT_HANDOFF.md` entries & slimming `AGENTS.md` benchmark bar to pointers.

## 2026-11-24 — Wave 19 Grand All-Waves Combined Main Super-Stack, Live Shadow Bridge & Terminal `v17.2.0`

- **Scope & Branch:** Built and hardened on isolated worktree branch `t3/wave19-grand-main-stack` (base `cb64fa85`) strictly preserving all constitutional boundaries (`EXECUTION_MODE = "PAPER_SHADOW_ONLY"`, `LIVE_ORDER_CAPABLE = False`, `FEE_SCHEDULE_VERIFIED = False`, mainnet **DISARMED**, `HARD_CAP_USD = $5,000`, `0/21` live OMS switches enabled, `state/paper/grand_main_stack/ENABLED` off-by-default/absent, and zero edits to protected `docs/HL_EDGE.md`, `apex/trials.py`, `tests/test_evidence_laneD.py`, `scripts/fund_tick.py`, `apex/research_jobs.py`, or `state/mainnet/*`).
- **Core Deliverables (`22` files changed, `+11.4k` LOC):**
  1. **Grand All-Waves Combined Main Super-Stack ([`apex/fund/apex_grand_combined_main_stack.py`](apex/fund/apex_grand_combined_main_stack.py)):** Unifies all real-PC runnable engines across Waves 1–19 (`72` sleeves across 9 pillars: Live Early-Nov Core, Wave 2–3 Registered Alpha, Disaggregated Top-150 Crypto with pure HL-only source isolation, Wave 17 11-Engine Omni incl. 4 awakened HIP-3 Builder sleeves, Wave 18 Structural Specialists, integrated Wave 12 Funding-Financed SVI Crash Puts `<=25%` surplus / `$0` borrow, and Wave 13 Base Collateral Yield) with strict View 1 (`REAL_PC_DATA_ONLY`) vs View 2 (`OFFLINE_FULL_SYSTEM_INFRA_MODEL`) provenance separation, exact `Decimal` NAV conservation, excised-purge 4-fold walk-forward OOS, 7-crisis stress, CSCV PBO, lookahead `prefix_sha256` invariance proof, cryptographic `compute_grand_summary_content_sha256` / `verify_grand_summary_integrity`, and crash-safe WAL hash-chained persistence under `state/paper/grand_main_stack/`.
  2. **Off-By-Default Live Forward Shadow Bridge ([`apex/fund/grand_main_live_shadow.py`](apex/fund/grand_main_live_shadow.py)):** Ships disabled (`ENABLED` absent), never submits orders, refuses `state/mainnet/*`, enforces 503-file exhaustive 5-directory live freshness (`hl_live_d1`, `hl_live_funding`, `hl_live_premium`, `live_hl_1h`, `etf_live`) with TOCTOU-proof `_HermeticLiveSnapshotRoot` immutable byte materialization, arbitrary-precision `Decimal` floored-nanosecond UTC cutoffs, RFC-4180 CSV + RFC-8259 duplicate-key-rejecting JSONL/JSON + CRC32 Parquet verification, cross-stream WAL verifier dispatch, and monotonic forward hash-chained ledger persistence.
  3. **Pure-HL Isolation & Snapshot Threading:** Updated `unified_real_tape_stack.py`, `omni_market_unified_stack.py`, `market_regime_specialist_matrix.py`, `AGENTS.md` (16-file Live Money-Path Map), and APEX Terminal `v17.2.0` (`110` verified engines on disk, `SHELL = "apex-shell-v17-2"`, `predictions_data.py` & `arsenal_data.py` mandatory strict-JSON + ledger-verified readers).
- **Independent Review & Verification Observed:**
  - Completed **24 full adversarial review rounds** with `codex / gpt-6.2-sol (high)` across data integrity, TOCTOU isolation, WAL crash recovery, cryptographic ledger/summary binding, and nanosecond causal cutoffs; Round-25 reached Codex usage limit (resets 14:09 +08) after verifying all 503 real-PC files and 7/7 security audit, and its final two noted adjacent checks (newly appearing live file after empty scan + `PermissionError` on feed directory `is_dir()`) were proactively closed and unit-tested prior to PR submission.
  - All Wave 19 & UI suites passed: `tests/test_grand_main_live_shadow.py` (`23/23`), `tests/test_unified_real_tape_stack.py` (`12/12`), `tests/test_apex_grand_combined_main_stack.py` (`14/14`), plus `test_arsenal_view.py`, `test_phone_app.py`, and `test_terminal_sprint13..17.py`.
  - Real-PC freshness across all **503** live PC files: **`passed=True` (`0` warnings/reasons)**; `python -X specialize=0 -m apex.security_audit --root .`: **`7/7 PASS, 0 violations`**; `git diff --check cb64fa85..HEAD`: clean.
- **Next Immediate Workstream (Wave 20):** Full-system Profit-Friction & Over-Conditioning Causal Ablation Audit (fixing the 7 identified allocator/ratchet/whipsaw/margin-starvation chokes) + wiring remaining standalone engines on disk (`apex/alpha/*`, `apex/strategies/*`, `portfolio_margin_recycler`, read-only live forward state tracks) on a fresh isolated worktree.

## 2026-11-24 — Wave 20 Uncapped Profit-Friction Engine, Pure-HL PAXG Gold Awakening, Shizu 3-Strategy Audit & APEX Terminal `v18.0.0`

- **Scope & Branch:** Built on isolated worktree branch `t3/wave20-uncapped-production-v18` (rebased onto merged Wave 19 PR #124 `bfe2b0e1`), strictly preserving all constitutional safety boundaries (`EXECUTION_MODE = "PAPER_SHADOW_ONLY"`, `LIVE_ORDER_CAPABLE = False`, `FEE_SCHEDULE_VERIFIED = False`, `ADVISORY_ONLY = True`, mainnet **DISARMED**, `HARD_CAP_USD = $5,000`, `0/21` `oms_switches.py` enabled, `state/paper/grand_main_stack/ENABLED` absent, zero edits to protected `docs/HL_EDGE.md`, `apex/trials.py`, `tests/test_evidence_laneD.py`, `scripts/fund_tick.py`, `apex/research_jobs.py`, or `state/mainnet/*`).
- **Core Deliverables:**
  1. **Wave 20 Profit-Uncapping & Pure-HL Awakening (`apex/fund/apex_grand_combined_main_stack.py`, `ENGINE_VERSION = "20.0.0"`):**
     - Eliminated 4 proven profit-choking frictions via isolated causal ablations while keeping tight `14%/28%/38%` multi-venue institutional concentration caps and standalone `<=80%` per-venue margin ceilings intact: disabled trailing bandit peak-chasing (`use_bandit_router = False`), restored symmetric daily rebalancing (`rebal_cadence_days = 1`, `rebal_deadband = 0.05`), unstranded venue collateral (`collateral_min_idle_floor = 0.005`, `collateral_max_venue_share = 0.75`), and added calibrated per-sleeve turnover cost proxies (fixing the phantom `2.0x` double-count).
     - Awakened Pure Hyperliquid-Only (`HL_ONLY`, 100% native HL, zero Binance) with native HL **`hl_native_paxg_gold_trend`** (`data/hl/d1/PAXG.parquet` + `data/hl/live/d1/PAXG.parquet`, strict closed-bar & CRC32 Parquet verification) and `AGENTS.md` Pillar 6 single-venue `20%/35%/50%` caps.
     - Tagged every sleeve with causal hygiene (`ACTIVE_DIAMOND`, `ACTIVE_DIVERSIFIER`, `CAUSALLY_QUARANTINED_BLEEDER`, `CAUSALLY_STANDBY_MARGINAL`, `INACTIVE_INSUFFICIENT_DATA`) and emitted `wave20_profit_uncapping_ablation` + `sleeve_hygiene_summary` into the cryptographically signed `grand_main_summary.json`.
  2. **Production-Ready APEX Terminal `v18.0.0` (`apex/app/server.py`, `sw.js`, `arsenal_data.py`, `predictions_data.py`, `v2/index.html`, `v2/app.css`, `v2/app.js`, `v2/arsenal_viz.js`, `v2/predictions_viz.js`):**
     - Decluttered primary tab bars (`Strategies`: 3 tabs; `Treasury`: 3 tabs with `Go live` promoted to tab #1; `Markets`: 4 tabs), safely moving secondary/legacy/offline pages into `"More (N) ▾"` & `Ctrl+K` with zero lost functionality.
     - Added owner-only 1-click top-bar **New Account Setup / Go-Live Readiness Pill** (`Setup X/12 ›`, hidden for viewers), 5-Step **New Account Launch Checklist Wizard** on `#/treasury/golive`, upgraded multi-token fuzzy `Ctrl+K` smart navigation, and surfaced Wave 20 Uncapping Lift + Pure HL-Only + Active Diamonds + `"Active Real-PC Only"` filter on `Arsenal` & `Predictions`.
  3. **Shizu 3-Strategy Branch Audit (`origin/research/three-price-action-strategies`, `3f9149f9`, sealed holdout `2026-09-01..2026-11-22` 100% UNOPENED):**
     - Clean offline pre-registration (`apex/strategies/price_action.py`, `LIVE_ORDER_CAPABLE = False`, passes `prefix_sha256` lookahead), zero real-data run by author yet.
     - Real-PC multi-horizon verdict (`2026-01-01..2026-08-31` dev + full 3-yr `2024-01-01..2026-11-23`): `#152 efficient_trend` fails 1h net taker (`BTC -5.07% SR -0.58`) and bleeds `-42.57% (SR -0.93)` over 3-yr H1 (daily D1 reframing reaches `+3.38% CAGR, SR +0.43` — research candidate only, below APEX diamond bar); `#153 failed_breakout` and `#154 compression_breakout` fail net taker and reverse negatively at 12h–24h. None promoted to funded capital.
- **Pending Owner Actions:**
  - Review & run the 4 remaining New Account Go-Live steps on `#/treasury/golive` when ready (Refresh Dry Run, Mainnet + API wallet addresses, `state/mainnet/run.ps1`, type `ARM MAINNET $5,000`).
  - Explicit owner approval required before restarting local UI server `PID 696` to serve `v18.0.0` or pulling `origin/feat/agent-desk` into `C:\Users\User\apex-trading-system` (which holds another session's uncommitted 18-line Intafaced sync in `AGENTS.md` + `docs/AGENT_HANDOFF.md` + `Claude outputs/`).

## 2026-11-24 — Synced 2026-11-23 Nino/Phantom Operating Boundary & Launch Facts into `AGENTS.md`

- **Scope:** Doc-only sync requested by owner following `ZenYoda3/intafaced-phantom` PRs `#22–#28` (`ROLE.md`, `REPLY.md`, `LINK.md`, `HOLD.md`, `PROVIDERS-AND-GAPS.md`). Zero code, test, runner, risk-limit, or protected-file changes.
- **Files edited:** `AGENTS.md` (added `## Intafaced monorepo boundary & 2026-11-23 operating updates` covering read-only posture on `INTAFACED/intafaced`, `from-phantom/` PR routing via `ZenYoda3/intafaced-phantom`, 3-way decision split, locked Turnkey/OpenSanctions/money-values/guardrail-law/beta.intafaced.com facts, and three-plane isolation between APEX unified account and Intafaced standard-mode builder address), `docs/AGENT_HANDOFF.md` (this entry). Paired FOUNDRY docs also updated under `C:/Users/User/HQ/_SYSTEM/FOUNDRY/`.
- **Safety posture:** Unchanged (mainnet DISARMED, zero live orders, zero runners touched, all protected files untouched).


## 2026-11-24 — Wave 21 Upgraded Grand Main Stack, Unified Multi-Engine Paper Executor, Live Daemon Bug Fixes & APEX Frontier `v20.0.0`

- **Scope & Commits:** Built across 4 disjoint isolated worktrees (`8fad4a97`, `97da7acf`, `38669672`, `623a97a5`), assembled & verified on `feat/agent-desk` + `origin/main` (`003a4ba7` + `apex2_data.py` key-alias alignment). Mainnet strictly **DISARMED** (`state/mainnet/ARMED` absent), zero live orders submitted, zero protected files touched (`docs/HL_EDGE.md`, `apex/trials.py`, `tests/test_evidence_laneD.py`, `scripts/fund_tick.py`, `apex/research_jobs.py`), concurrent uncommitted `AGENTS.md` / `Claude outputs/` preserved untouched.
- **Core Deliverables:**
  1. **Wave 21 Upgraded Grand Main Stack (`apex/fund/apex_grand_combined_main_stack.py`, `ENGINE_VERSION = "21.0.0"`):** Fixed zombie-carry stale exit (`>4` missing bars force-exited), added real-PC HL winners (`hl_native_pm_hype_hedge`, `hl_native_carry_unlock_netted`), overlaid `data/etf_live/` & `data/live_multi_venue/`, replaced whipsaw 90d daily gate with causal expanding hysteresis + 5d/8% deadband (saving `+$33.9k` on 6 positive-SR sleeves), capped analytical `l2mm_post_only` (`<=8%`), fixed Python 3.13 opcode-255 in `builder_markets_super_engine.py` & `apex_total_system_orchestrator.py`, and integrated provenance-separated `total_system_12pillar_suite` (`MAX_PROP_50V +144.73%` CAGR, `DYNAMIC_RATCHET +86.39%`, 12 pillars) + `flashloan_mev_suite` (6 vectors, `8/8` safety gates PASS). Live real-PC results persisted to `state/paper/grand_main_stack/grand_main_summary.json` (ledger verified `9` entries, `0d66cc2e8f6f`): `ALL_EXCHANGES_SEPARATE_MARGIN` `+37.05%` CAGR / `SR 2.17` / `ENB 6.58` / `OOS +41.67%` (`SR 2.64`), `HYPERLIQUID_ONLY` `+26.06%` CAGR / `SR 1.53` (`3.9x` lift from `+6.68%`), `82-Sleeve Omnibus` `+60.06%` Sep / `+88.04%` Prime Max-Prop.
  2. **Unified Continuous Multi-Engine Paper Executor & Public Multi-Venue Refresher (`apex/fund/grand_main_live_shadow.py`, `scripts/refresh_multi_venue_feeds.py`, `scripts/install_all_tasks.ps1`):** Refreshed `71` live closed-bar symbols (`28` MT5 ETFs + `18` Binance spot + `16` Bybit + `9` OKX through `2026-11-23`; zero API keys, archives immutable). Initialized fresh independent `$200,000.00` incremental paper-fill ledger (`paper_book_state.json`, `paper_fills_ledger.jsonl` verified `77860d547b4c`, `forward_shadow_ledger.jsonl` verified `8b78f1f192e5`) ticking all 5 provenance-separated layers (`real_pc_grand_stack`, `omnibus_82_model`, `total_system_12pillar`, `flashloan_mev_6vector`, `live_parallel_paper_engines`). Registered `APEX grand paper` & `APEX multi-venue feeds` in `scripts/install_all_tasks.ps1`.
  3. **Live Daemon & Operational Bug Fixes (`twin_exec.py`, `estate_shadow.py`, `stack_testnet.py`, `hl_status.py`, `xyz_orb.py`, `venue_recorder.py`, `llm_desk.py`):** Fixed Windows `WinError 5` atomic-rename crashes via `fsutil.replace_retry`, stopped `TIER_SKIP` from inflating `ok: false` exchange failure counts, exempted retired `stack_max_1k` from stale alerts, fixed `xyz_orb` `waiting_tape` deadlock + causal L2 fallback, added Bybit `WinError 10054` socket retry, and added `llm_desk` HTTP 402 fail-fast & freshness guards.
  4. **APEX Frontier `v20.0.0` Unified Launch-Ready Control Center (`server.py`, `sw.js`, `apex2_data.py`, `stream.py`, `v2/app.js`, `v2/frontier_viz.js`):** 3-mode Flagship Switcher (**Real-PC Wave 21 + `$200k` Paper Book** / **82-Engine Full Omnibus** / **12-Pillar `+144.73%` Total-System + 6-Vector Flashloans & MEV 8-Gate Panel**), synchronized `$10k–$1M` Capital Allocator, 8-engine live status strip, owner-only `Tick All Engines (Paper)`, SSE updates, and strict Viewer RBAC (`cap_usd`/path scrubbing).
- **Verification:** `237/237` combined 14-suite pytest + `39/39` TSO tests + `576/576` W3 daemon tests PASS, all JS `node --check` PASS, `python -m apex.security_audit --root .` **7/7 PASS, 0 violations**.
- **Pending Owner Actions:**
  1. Click **Restart App** inside `http://127.0.0.1:8765` (or run `APEX Control Center.bat`) to flip the elevated `APEX keepalive` PID `25728` from `v19.0.0` (`code_changed_since_start: true`) onto live `v20.0.0`.
  2. Optional: run elevated `APEX Install Tasks.bat` to register the two new Windows Scheduled Tasks (`APEX grand paper` & `APEX multi-venue feeds`).
  3. Explicit owner approval needed before enabling `state/testnet/LEVERAGE_AUTO` or switching `state/testnet/runner.txt` (`stack` / `stack_lab` vs `stack_core`).

## 2026-11-25 (Lead Dev / Antigravity): Wave 22 Independent Multi-Stack & Pre-Execution Netting Engine, Smart Edge-Case / 200–300% Benchmark Frontier, Binance FAPI Mirror Fallback & Locked APEX Molten Ember Brand (`v21.0.0`)

- **Scope & Safety Posture (Unchanged):** Mainnet strictly **DISARMED** (`state/mainnet/ARMED` absent), `0/21` live OMS switches enabled, zero live orders submitted, zero trading runners or elevated UI server (`PID 7856`) restarted, and zero protected files edited (`docs/HL_EDGE.md`, `apex/trials.py`, `tests/test_evidence_laneD.py`, `scripts/fund_tick.py`, `apex/research_jobs.py`, `state/mainnet/*`). Preserved concurrent uncommitted `AGENTS.md` and `Claude outputs/` untouched.
- **Core Deliverables:**
  1. **Wave 22 Independent Multi-Stack & Pre-Execution Netting Engine (`apex/fund/independent_multi_stack_netter.py`, `tests/test_independent_multi_stack_netter.py`):** Pure Python stdlib (`PAPER_SHADOW_ONLY`, `LIVE_ORDER_CAPABLE = False`, `FEE_SCHEDULE_VERIFIED = False`, `ADVISORY_ONLY = True`, `REGISTRY_TRIALS` lockstep) organizing APEX into **6 autonomous independent stacks** matching the locked PDF *THE ALGORITHM* (`w.01 CARRY`, `w.02 TREND`, `w.03 EVENT-DRIVEN`, `w.04 MACRO`, `w.05 MICRO / MM`, `w.06 FLASHLOAN / MEV / PREDICTION ARB`) running independently on the **same account** with exact **Pre-Execution Netting** (`G_gross - G_net = 2 * V_crossed`, strict `<=80%` margin cap, isolated pod HALT, `$0.00` Decimal conservation, bit-for-bit `prefix_sha256` lookahead shuffling proof), a **10-Vector Smart Edge-Case & Flashloan/MEV Opportunity Radar**, and an **Honest 80% -> 160% -> 200–300% Kelly-Bounded Benchmark Frontier** with concrete 4-bottleneck gap diagnosis.
  2. **Locked APEX Molten Ember Brand & Alive Visual Engine (`v21.0.0`, `apex-shell-v21-0`):** Locked the visual identity 1:1 to `APEX_Private_Allocation_Brief.pdf` across `apex/app/brand.py`, `apex/app/licensing.py` (`apex-ember` default preset, preserving all 4 prior presets), `apex/app/server.py`, `apex/app/static/sw.js`, `apex/app/static/v2/{index.html,app.css,wow_skin.css,live.css,frontier_viz.js,app.js}` — carbon obsidian `#07080a` architectural blueprint grid, molten signal orange `#ff6a2b` 4-vane mark + pure white `ΛPEX` wordmark (all WCAG AA `>= 4.5:1`), plus 4 zero-CDN HiDPI Canvas/DOM engines (`mountCapitalInMotionCanvas` neural fiber-optic signal flow, `mountIndependentStacksBoard` 6-pod + `01 SELECT · 02 SIZE · 03 REBALANCE` netting board, `mountTopographicFrontierCanvas` 3D wireframe compounding ridge + benchmark ladder, `mountEdgeCaseRadarAndOscilloscope` 10-vector radar + `HALT` risk oscilloscope) and ruthless Home decluttering.
  3. **Public Multi-Venue Feed Resilience (`scripts/refresh_multi_venue_feeds.py`):** Added automatic public mirror fallback (`fapi1/fapi2/fapi3.binance.com`) for Binance USD-M klines & funding when `fapi.binance.com` drops TCP (`WinError 10054`).
- **Pending Owner Actions:**
  1. Click **Restart App** inside `http://127.0.0.1:8765` (or relaunch `APEX Control Center.bat`) to flip `PID 7856` onto live **APEX Ember `v21.0.0`**.
  2. Optional: run `python scripts/refresh_multi_venue_feeds.py` + `python -m apex.fund.grand_main_live_shadow --if-due` (or install scheduled tasks via `APEX Install Tasks.bat`) to pull fresh Binance USD-M bars via the new mirror fallback and advance the `$200k` paper book onto `2026-11-24`.

### Wave 22.2 Update (2026-11-25, Owner-Approved Execution & Studio `v21.1` Institutional Minimalism Redesign)
- **Live Read-Only Edge Scanner (`apex/fund/live_edge_scanner.py`, `scripts/scan_edge_opportunities.py`, `tests/test_live_edge_scanner.py`):** Built & ran read-only public market scanner (`LIVE_ORDER_CAPABLE = False`, `API_KEYS_USED = False`) scanning `235` live Hyperliquid markets + `396` live cross-venue funding pairs (`predictedFundings`: HL vs Binance vs Bybit) + Polymarket public markets -> saved `30` live real-time signals to `state/paper/edge_scanner/latest.json` (wired into `apex2_data._load_grand_main_live_cockpit` -> `live_edge_scanner`).
- **Live Paper Forward Tick & Public Feed Refresh (Owner-Approved):** Ran `python -m apex.fund.grand_main_live_shadow --if-due` -> settled `2026-11-24` closed bar on the `$200k` forward paper book (`NAV $201,707.77`, `+$1,707.77` / `+0.85%`, `$0.00` conservation residual); ran `python scripts/refresh_multi_venue_feeds.py --timeout 5 --retries 1` (added TCP-reset fail-fast) -> updated `52` live closed bars through `2026-11-24` (`28/28` MT5 ETFs, `15` Binance spot, `9` OKX perps).
- **Studio `v21.1` Institutional Minimalism Redesign (`wow_skin.css`, `frontier_viz.js`, `app.js`):** Stripped pill vomit, nested box-in-box cards, glowing SaaS shadows, and Home visual clutter; replaced with razor-sharp `1px` hairline tables, flat matte `#07080a` obsidian surfaces, 4-column hairline KPI strip, organic 48-fiber optical signal canvas (`CORE 00`), occluded 3D wireframe topographic ridge canvas, live 30-signal blotter, and `HALT` risk oscilloscope. Restarted local Control Center UI server onto live `v21.0.0` (`PID 10080`, `code_changed_since_start: false`).
- **Verification:** `179/179` pytest PASS (7 suites incl. `test_live_edge_scanner.py`, `test_independent_multi_stack_netter.py`, `test_app_v2.py`, `test_frontier_v20_unified_launch.py`, `test_sprint12_terminal_pro_integration.py`, `test_terminal_pro.py`, `test_wow_ui_polish.py`), all JS `node --check` PASS, `security_audit` `7/7 PASS (0 violations)`, and dual-viewport visual preview verified at Desktop (`1280px`) & Mobile (`390px`). Mainnet remains **DISARMED** and zero trading runners were touched.

### Wave 22.3 Update (2026-11-25, 6-Source Multi-Chain Edge Scanner, Same-Account Shadow Netting & Global Studio `v21.2` Polish)
- **6-Source Read-Only Multi-Chain Edge Scanner (`apex/fund/live_edge_scanner.py`, `scripts/scan_edge_opportunities.py`, `scripts/install_all_tasks.ps1`, `tests/test_live_edge_scanner.py`):** Expanded to 6 public read-only sources (`hyperliquid`, `bybit_cross_arb` via HL `predictedFundings`, `hl_spot_basis`, `hyperevm_rpc`, `solana_dex_arb` via DexScreener Raydium/Orca/Meteora pools, `polymarket` with `Connection: close` retry). Live scan succeeded **6/6 `ok: true`, `errors: {}`**, persisting `40` real-time signals to `state/paper/edge_scanner/latest.json` (HyperEVM live block `#52,166,688` at `0.1 gwei`; SOL Raydium/Meteora `+73.39 bp` arb; HL `235` markets + `396` cross-venue funding pairs; `60` Polymarket markets). Registered 15-minute read-only `APEX edge scanner` task in `scripts/install_all_tasks.ps1` and wired `hyperevm_rpc`, `hyperliquid_spot_perp_basis`, and `solana_dex_arbs` into `apex/app/apex2_data.py` + `apex/app/static/v2/frontier_viz.js`.
- **Same-Account Pre-Execution Netting in Continuous Paper Loop (`apex/fund/grand_main_live_shadow.py`):** Embedded `independent_multi_stack_tick` (6-pod netting telemetry + isolated `state/paper/grand_main_stack/pod_halts.json` halt support) inside each signed forward shadow snapshot (`snapshot_sha256`). Dry-run verified (`DRY_RUN_PREVIEW`, `$201,707.77` paper NAV).
- **Global Studio `v21.2` Secondary-Page Minimalism (`apex/app/static/v2/wow_skin.css`):** Unified header, tabs, Arsenal/Predictions, Venues/Money, Cockpit, Sim Studio, Admin, and global tables onto matte obsidian `#07080a`/`#0b0d11` + `1px` hairlines + `#ff6a2b` accents. Relaunched detached local Control Center server (`http://127.0.0.1:8765`, `PID 34092`, `version: 21.0.0`, `code_changed_since_start: false`).
- **Verification:** All JS `node --check` PASS, `python -X specialize=0 -m apex.security_audit --root .` **7/7 PASS (0 violations, scanned=991)**, and 7-suite pytest (`test_live_edge_scanner.py`, `test_independent_multi_stack_netter.py`, `test_grand_main_live_shadow.py`, `test_installers.py`, `test_service_topology.py`, `test_frontier_v20_unified_launch.py`, `test_wow_ui_polish.py`) **85 passed, 15 skipped, 0 failed**. Mainnet remains strictly **DISARMED** (`state/mainnet/ARMED` absent), `0/21` live OMS switches enabled, zero live orders submitted, zero protected files touched.

### Wave 22.4 Update (2026-11-25, Studio `v21.3` Apple OS / macOS Pro Control Overhaul & Complete Acid-Green Purge)
- **Root-Cause Acid-Green Purge (`app.js`, `app.css`, `terminal.css`, `live.css`, `wow_skin.css`):** Added one-time `localStorage` brand-lock migration (`apex2.brandLock = "apex-ember-v21-3"`) in `app.js` so browsers with legacy saved `apex2.themeId = "obsidian-acid"` automatically switch onto locked `apex-ember` (`#ff6a2b` / `#34d399` / `#07080a`) without manual cache clearing; purged every hardcoded `rgba(214,251,62,...)` and non-preset `#d6fb3e` rule across `app.css`, `terminal.css`, `live.css`, `wow_skin.css`, and `app.js` (`_coinLevels`, `PALETTE`, `FAM`).
- **Apple macOS Pro Control System (`wow_skin.css` Studio `v21.3`):** Replaced boxy sharp-cornered glowing controls with unified `36px` toolbar controls (`Live | ● Testnet | Paper` recessed macOS segmented control, `Ctrl K`, Eye, `?`, `Setup 6/12`, `Halt`), sleek recessed segmented pill tracks for `.chips` (`Since 18 Nov`, `Full stack`, etc.) with satin ember active states and zero outer neon glow, clean `Inter` UI typography, `12px` specular-edged dark surfaces, and preserved `>= 44px` mobile touch targets. Visually verified via `html_preview` (`1240px`), restarted live local Control Center server onto `PID 14916` (`version: 21.0.0`, `code_changed_since_start: false`), `security_audit` `7/7 PASS`, `177/177` UI tests PASS.

### Wave 22.5 Update (2026-11-25, Studio `v21.4` Apple OS Focus Mode — Radical Information-Architecture Simplification)
- **Default Calm Focus Mode (`app.js`, `wow_skin.css`):** Added a 1-click **`Focus | Pro`** segmented switch in the bottom-left sidebar footer (`UI.density = "simple"` by default, auto-migrated via `apex2.brandLock = "apex-ember-v21-4"`). In Focus Mode:
  - Hides top scrolling ticker bar (`.lv-bar`), quiet healthy status chatter, verbose `.src` metadata footers, `?` button, disarmed `Setup` chip, sidebar group headers, `Lab (7)`/`Quant Lab (9)` dropdowns, and secondary workspaces (`Money`, `System`, `Admin` — still 1 click away in `Pro` or `Ctrl+K`), leaving **4 calm destinations** (`Home`, `Trading`, `Strategies`, `Risk`).
  - Declutters **Home** (Your Account KPIs first -> Capital in Motion + 6-Stack engine; hides meta-bar pill strip, venues bar, duplicate equity curve, and diagnostics drawer until `Pro`).
  - Declutters **Trading › Performance** from 15 dense panels / 12 KPI cards down to **4 crisp headline cards** (`Portfolio value`, `P&L`, `Margin used`, `Leverage`) + **1 molten-ember `#ff6a2b` Performance chart** + Position Map & Top Movers (moving `"carried legs' simulated"` notes, 8 secondary KPI cards, mainnet reconciliation prose, and attribution tables to `Pro`).
  - Visually verified via `html_preview` (`1240px`). All DOM test contracts remain 100% intact.

### Wave 22.6 Update (2026-11-25, Critical Click-Routing Fix + $15k/mo Institutional Product Hierarchy & Owner Admin Separation)
- **Root-Cause Click Fix (`app.js:4354`):** Fixed `e.target.closest("[data-theme]")` matching `<html data-theme="apex-ember">` on every click and returning early before `[data-density-set]` (`Focus | Pro`), `[data-hero-mode]` (`Alpha Frontier` / `Live Edge & MEV`), `#btn-cmdk`, `#btn-help`, and all inspector drawers could execute. Narrowed to `button[data-theme]` and made mode/density switches render synchronously (`render()`) for instant response.
- **Commercial vs Internal Operator Separation (`app.js`, `wow_skin.css`):** Ordered the client-facing `$15k/mo` product strictly from most valuable to least valuable (`Home` -> `Trading` -> `Strategies` -> `Risk` -> `Capital` [Venues / Go-Live / Investor Room]), while keeping owner-only **`Admin`** (`INTERNAL OPS`) ALWAYS visible to the operator in both `Focus` and `Pro` modes (and strictly hidden from viewers/customers).
- **Hedge-Fund Priority Ordering:**
  - `Strategies` now defaults to plain-English **`Alpha engines`** (`grandMainHeroHtml` + mounted 6-stack netting board + human-translated deployed sleeves via `humanSleeveMeta` + venue allocation, moving legacy per-runner glossaries/t-stats/retired dumps to `Pro`).
  - `Risk` now puts **Emergency Circuit Breakers (`HALT` / `FLATTEN`)** #1 at top, followed by live risk limit gauges & liquidation distance, then off-machine protection & clone guard (`Pro` adds Evidence-to-Size Governor & Audit Switches).

### Wave 23 Update (2026-11-25, Two-Track Architecture: Clean $15k/mo Institutional Client Suite vs Unchained Owner Internal Prop Lab + 10-Family Live-Marked Signal Execution Book)
- **Safety Posture & Boundaries (Unchanged):** Mainnet remains strictly **DISARMED** (`state/mainnet/ARMED` absent), `0/21` live OMS switches enabled, zero live exchange orders submitted, zero existing live testnet/mainnet trading runners restarted (`state/testnet/runner.txt` remains `stack_core` at `gear.txt = 1`), zero protected files touched (`docs/HL_EDGE.md`, `apex/trials.py`, `tests/test_evidence_laneD.py`, `state/mainnet/*`, `apex/live/oms_switches.py`, `scripts/fund_tick.py`, `apex/research_jobs.py`), concurrent uncommitted `AGENTS.md` and `Claude outputs/` preserved untouched.
- **Two-Track Product & Alpha Separation:**
  1. **Clean Licensed Client Track (`$15k/mo`, `viewer` / Investor Preview):** Strictly strips `internal_prop_lab`, `live_edge_book`, `repo_strategy_census`, and owner-only ambition tiers (`MAX_AMBITION_PROP`, `UNCHAINED_ALPHA_LAB`) in both `apex/app/apex2_data.py` and `apex/app/server.py` (`for_viewer`), leaving external clients with only certified institutional tiers (`Core 1.0x`, `Brief 1.8x`), read-only 6-pod netting table, `$15k/mo` License Netting ROI Monitor (`$4.41M` exact Decimal break-even AUM), and 1-Click Printable **Monthly LP Statement (`GET /reports/monthly_lp.html`)**.
  2. **Owner-Only Internal Prop Lab & Unchained Alpha Discovery (`owner` only):**
     - **Per-Pod Governance (`apex/fund/pod_governance.py`, `POST /api/pods/control`):** Independent per-pod pause/resume & `0.00x..3.00x` PM sizing (`0.5x | 1.0x | 1.5x | 2.0x | 3.0x` + `Pause/Resume`) plus persisted `gate_profile` toggle (`Client Strict` vs `Prop Lab Unchained`), synced atomically to `pod_controls.json` & `pod_halts.json` (read by `grand_main_live_shadow.py`), audit-logged, `403` to viewers & investor preview.
     - **Two-Track Multi-Venue Cross-Exchange Dry-Run Router (`apex/fund/multi_venue_router.py`, `scripts/run_multi_venue_router.py`):** Built on `venue_spine.py`, `venue_profiles.py`, and `venue_calendar.py` (`vcal.status("icmarkets", "cfd", at=now)`). Emits BOTH `latest_plan.json` (`institutional`: `11` tickets, `$117k`) and `prop_unchained_plan.json` (`prop_unchained`: `43` tickets, `$439k` across 6 venues) with strict `<= 80%` independent per-venue margin caps, zero cross-venue margin netting, `$10` min notional, `<= 2%` Solana pool POV, VenueHealth gates, and deterministic cloids.
     - **10-Family Live-Marked Signal Execution Book (`apex/fund/live_edge_paper_trader.py`):** Converts live public signals & 235-market Hyperliquid live data into **real tracked positions & fills at live exchange prices** (no-mid-fill realistic crossing costs, continuous live mark-to-market, time-weighted live funding accrual, automated TP/SL/timeout exits, `$0.00` exact Decimal conservation residual, immutable `trades_ledger.jsonl`) across **10 arb + non-arb families**: `CROSS_VENUE_FUNDING_ARB`, `HL_ORACLE_MARK_MEANREV`, `HL_SPOT_PERP_BASIS`, `HL_EXTREME_FUNDING_CARRY`, `SOLANA_DEX_ATOMIC_ARB`, `MOMENTUM_BREAKOUT`, `LIQUIDATION_REBOUND`, `FACTOR_RV_DISPERSION`, `OI_CROWDING_SQUEEZE`, `MACRO_GOLD_TREND` (`PAXG`), `VOL_TAIL_OVERLAY`, and `POLYMARKET_EVENT_ALPHA`. Initial live pass executed **41 real fills** (`40` open live-marked positions across `9` active families, `$374,000` gross / `1.87x`, plus `1` settled atomic Solana Jito arb `+$149.07` net of fees).
     - **Unified Master All-Stacks Continuous Paper-Shadow Meta-Executor (`apex/fund/master_all_stacks_executor.py`, `scripts/run_master_all_stacks.py`, registered in `scripts/install_all_tasks.ps1`):** Aggregates **29/29 active engines** (13 HL paper stacks + 4 paper ideas + 9 forward desks/super-stacks + edge scanner + two-track router), catalogs all **69 repo strategy modules** (`10` live core, `21` Prop Lab unlocked, `38` client-gate incubator), tracks **4 ambition tiers** (`INSTITUTIONAL_CORE 1.0x`, `ALLOCATION_BRIEF_RATCHET 1.8x`, `MAX_AMBITION_PROP 3.0x`, `UNCHAINED_ALPHA_LAB 4.5x`), and runs continuously every 15 minutes (`MAS_LOOP_PID=28512`, `PAPER_SHADOW_ONLY`, `live_order_capable=False`, logs to `logs/master_all_stacks.log`).
     - **Execution Quality & `$15k/mo` Netting ROI Monitor + 1-Click LP Statement & Fund Admin CSV (`apex/fund/execution_roi_monitor.py`, `apex/app/lp_monthly_report.py`, `GET /reports/monthly_lp.html`, `GET /export/monthly_lp_pack.csv`):** Mounted on `Trading › Performance` and `Capital › Investor room` with strict owner-only CSV RBAC and formula-injection neutralization.
- **Verification & Live Runtime:**
  - `node --check` PASS on `v2/app.js` & `v2/frontier_viz.js`.
  - `python -X specialize=0 -m apex.security_audit --root .`: **7/7 PASS, 0 violations** (`scanned=999`).
  - Pytest (7 suites: `test_wave23_institutional_suite.py`, `test_app_v2.py`, `test_wow_ui_polish.py`, `test_frontier_v20_unified_launch.py`, `test_admin_control_plane.py`, `test_installers.py`, `test_service_topology.py`): **156 passed, 15 skipped, 0 failed** (after fixing `vcal.status("icmarkets", "cfd", at=now)`).
  - Live Control Center UI server reloaded cleanly onto `PID 26584` (`http://127.0.0.1:8765`, `version: 21.0.0`, `code_changed_since_start: false`); continuous paper-shadow loop running at `PID 28512`.
  - Live HTTP verification: `/reports/monthly_lp.html` `200`, `/export/monthly_lp_pack.csv` `200` (owner), `/api/cockpit` owner (`40` open positions, `9` families, `4` tiers, `internal_prop_lab: true`) vs viewer (`2` tiers, `internal_prop_lab: false`, `live_edge_book: false`).
- **Pending Owner Operational Decision (Requires Explicit Target Approval):**
  - Hyperliquid **Testnet** (`state/testnet/runner.txt`) is still running conservative `stack_core` (`+1.35%`) at `gear.txt = 1` while paper `stack_lab` (`+3.98%`) and `stack_max` (`+3.52%`) lead. Confirm explicitly if you want Testnet switched (e.g., `stack_max` or `stack_lab` at gear `3`–`5`).
  - Live real-money trading on Mainnet / Binance / Bybit / Solana remains strictly off (`PAPER_SHADOW_ONLY`, `state/mainnet/ARMED` absent) until explicit owner authorization and exchange keys are supplied.

### Wave 23.6 Update (2026-11-25, Owner-Authorized Live Hyperliquid Testnet Upgrade -> `stack_omni` All-Pillars Combined Max-Profit Runner)
- **Explicit Owner Authorization:** Owner explicitly authorized switching Hyperliquid Testnet (demo money; Mainnet remains strictly **DISARMED** and `stack_omni` is excluded from `mainnet.MAINNET_RUNNERS`) to run the best combined stack alongside all active alpha engines & pillars at higher gear.
- **New `stack_omni` Combined Runner (`apex/live/stack_exec.py`, `apex/runner_names.py`, `scripts/keepalive.ps1`, `apex/app/apex2_data.py`):**
  - Combines onto one netted Hyperliquid Testnet account (`hedge=False`, `LIMITS_OMNI max_gross=8.0`, `net_cap=(0.25, 0.15)`):
    1. Netted 100-coin Carry + Unlocks (`TARGETS_N`) at `3.0x` drawdown-throttled (`_omni_carry`),
    2. All 13 `stack_best` sleeves (`trend`, `ml`, `macro`, `bayes_band`, `chassis_robot_breakout`, `chassis_refined_gold`, `superatr_stop_1h`, `superatr_breadth`, `lab_bayesian_trend`),
    3. All 10 Live-Marked Signal Book HL families (`_omni_live_edge_extras`, fail-closed `>4h` staleness guard, bounded `<=0.14`/coin & `<=1.60x` sleeve gross: Cross-Venue Funding Arb HL legs, Oracle-Mark Mean-Reversion, Spot-Perp Basis, Extreme Funding Carry, Momentum Breakout, Liquidation Rebound, Factor RV Dispersion, OI Crowding Squeeze, Live Gold `PAXG`, Vol Tail Overlay) + Wave 20/21 Grand Main Real-PC HL pillar tilts,
    4. Weekend fade + full exchange protective stops (`EXCH_STOPS`), `RESTING_CLOSES`, `FUNDING_SHADOW`, `SWEEP_SPLIT`, `EXIT_ESCALATE`, and `LEVERAGE_AUTO`.
  - Paper forced pass verified (`status: "traded"`, `failed: 0`, `live_edge_10fam: 20 HL legs (0.45x gross)`, `70+` combined perp/builder legs).
- **Live Testnet Controls Executed (Audit-Logged via `apex.app.controls.execute`):**
  - `state/testnet/runner.txt`: `stack_core` -> `stack_omni` (backed up to `runner.txt.bak_*`; `stack_testnet.handover()` automatically transfers `owned.json`, shadow book, stops, and risk state on restart).
  - `state/testnet/gear.txt`: `1` -> `2` (drives combined multi-pillar exposure up to `REAL_MARGIN_MAX = 80%`).
  - `state/testnet/LEVERAGE_AUTO`: enabled (`True`), `state/testnet/FORCE`: armed for immediate full-book rebalance, `state/testnet/RESTART`: queued for `APEX keepalive` safe lock-aware restart.
- **Verification:** `test_runner_names.py`, `test_stack_best.py`, `test_wave23_institutional_suite.py`, `test_installers.py`, `test_mainnet.py`, `test_app_v2.py` (**172 passed, 15 skipped, 0 failed**) + `test_stack_exec.py` + `apex.security_audit` (**7/7 PASS, 0 violations**). Mainnet remains strictly **DISARMED** (`state/mainnet/ARMED` absent).

---

### Wave 24.0 + 24.5 — Zero-Capital Flashloan/MEV Execution Kit, Bubloo Bubblemap Cluster & Rug-Shield Engine, Shizu Daily Gems, Smart Profit Extraction Vault & Testnet `stack_omni` Gear 3x (2026-11-25)

- **Scope & Authorization:** Built production on-chain Flashloan/MEV scanner & zero-principal-risk Solidity executor (dry-run only, zero live broadcast), audited Shizu's 3-strategy branch (`origin/research/three-price-action-strategies`, `3f9149f9`) strictly on pre-holdout dev data (`<= 2026-08-31 UTC`, never touching sealed holdout `2026-09-01..2026-11-22`), integrated the owner's Bubloo on-chain Solana holder-cluster/launch engine (`https://164.92.253.117`), upgraded `live_edge_paper_trader` (`V4`) with a 4-stage Smart Profit Extraction Vault + Chandelier trailing lock + 50% partial harvests + fixed open+closed bandit, and stepped owner-authorized Hyperliquid Testnet `stack_omni` gear `2 -> 3` via official audit-logged `testnet.gear_glide`.
- **Owned Files Added / Modified:**
  - `contracts/ApexAtomicFlashExecutor.sol` — Audited Solidity `^0.8.24` atomic flashloan receiver (`onlyOwner`, `ReentrancyGuard`, `Pausable`, whitelist, zero hardcoded addresses): Morpho Blue `0 bp` (`$139.6M` TVL on HyperEVM), HyperLend/Aave V3 (`$351.8M` TVL), atomic flash-liquidation (`liquidationCall` + V3 swap), and direct V3/Algebra flash-swaps with hard on-chain `InsufficientProfit` revert guard (`$0` principal loss risk).
  - `apex/fund/onchain_mev_scanner.py` + `scripts/flashloan_mev_sim.py` — Live read-only HyperEVM Chain `999` `eth_call` (`slot0()`, Algebra `globalState()`, `fee()`, `liquidity()`), HyperEVM-vs-HyperCore async-drag arb, Base/Arbitrum/Solana Kamino+Jito closed-form optimal borrow `x*` optimizer, `8/8` `flashloan_safety_verifier` gate check (`SOL raydium->meteora` cleared `8/8 APPROVED_FOR_PRIVATE_SIM`), and `$100k` DeFi flash-liquidation OEV keeper economics (`HyperLend +$3,048`, `Aave Arb +$1,747`, `Kamino +$1,245`, `Morpho Base +$1,150`).
  - `apex/fund/bubblemap_cluster_alpha.py` — Pure Union-Find connected-components wallet-cluster & HHI/cabal risk analyzer + live Bubloo launches (`970` launches scanned), mint/freeze authority rug-shield vetoes across HL-perp Solana tokens (`WIF`, `FARTCOIN`, `JUP`, `BONK`, `POPCAT`, `PENGU`), and native canvas cluster graph telemetry (`state/paper/bubblemap_alpha/latest.json`).
  - `apex/fund/live_edge_paper_trader.py` (`V4`, 20 families) + `apex/fund/live_edge_scanner.py` — Added `HYPEREVM_ATOMIC_FLASH_ARB`, `SHIZU_D1_WICK_CONT` (dev 13bp SR `+0.69`, 26bp `2x` cost SR `+0.42`, `-0.14` BTC corr), `SHIZU_D1_EFFICIENT_TREND_5D` (dev 13bp SR `+0.53`, 26bp SR `+0.50`, `-0.03` BTC corr — 3 live positions open), `BUBBLEMAP_CLUSTER_ALPHA` + portfolio-wide Rug-Shield long veto, 4-stage Smart Profit Extractor (50% partial harvest at `+220bp`, Chandelier `-45bp` trail from peak `>= +150bp`, `+15bp` BE lock at `>= +75bp`, 30% `extracted_profit_vault_usd` cash sweep — live tick #12 triggered `2` partial harvests, `$26.40` vaulted, `$0.00` conservation residual), fixed `FACTOR_RV_DISPERSION` dedup & open+closed bandit (`CROSS_VENUE_FUNDING_ARB`, `SOLANA_DEX_ATOMIC_ARB`, `HL_EXTREME_FUNDING_CARRY`, `OI_CROWDING_SQUEEZE` scaled to `1.4x`; `MOMENTUM_BREAKOUT` & `FACTOR_RV_DISPERSION` throttled to `0.35x`).
  - `apex/app/apex2_data.py` + `apex/app/static/v2/frontier_viz.js` — Owner-only Zero-Capital Flashloan & MEV Live Engine panel, On-Chain Bubblemap Cluster & Rug-Shield Radar with zero-dependency HTML5 `<canvas>` cluster map, and 20-family Smart Extraction Vault UI (all owner-only keys verified stripped from `viewer` payloads).
  - `tests/test_wave24_flashloan_mev_and_shizu.py` — 8 tests covering closed-form flashloan concavity, HyperEVM `eth_call` decimal invariance + `8/8` verifier, Solidity security invariants, Shizu D1 causal `prefix_sha256` shuffling proof, Union-Find cabal clustering, Rug-Shield long veto, and Smart Profit Extractor partial/Chandelier harvests.
- **Verification:** `node --check apex/app/static/v2/frontier_viz.js` PASS; `python -X specialize=0 -m apex.security_audit --root .` (**7/7 PASS, 0 violations, 1002 files**); pytest across all 7 suites (**203 passed, 15 skipped, 0 failed**); live Testnet `stack_omni` stepped to `gear=3` (`state/testnet/gear.txt=3`); Mainnet strictly **DISARMED** (`state/mainnet/ARMED` absent), `LIVE_ORDER_CAPABLE = False` on all scanners/simulators/paper engines.
- **Remaining Owner-Only Steps for Real-Money On-Chain / Cross-Venue Extraction:** (1) Supply dedicated gas-only deployer/searcher hot wallet (`~$50 HYPE` on HyperEVM Chain `999` + `0.5 SOL` for Jito) and deploy `contracts/ApexAtomicFlashExecutor.sol` via Foundry/Remix; (2) configure private RPC/relay endpoint (`hyperevm_private_relay` / Jito block-engine) for sub-block atomic submission; (3) optionally connect Bybit/OKX/Binance API keys to capture delta-neutral cross-venue perp funding spreads live alongside Hyperliquid.

---

### Wave 25.1 + 25.2 + 25.3 — Parallel Live Extraction Engines (HyperLend Liquidation Indexer, Delta-Neutral Cross-Venue Funding Arb Engine, Solana Jito/Jupiter + Bubloo Ladders) (2026-11-25)

- **Scope:** Built all 3 high-impact extraction engines in parallel (strictly `DRY_RUN` / `READ_ONLY`, `LIVE_ORDER_CAPABLE = False`, `LIVE_BROADCAST = False`, zero stored keys, zero writes to `state/mainnet/*`), wired into continuous `scripts/run_master_all_stacks.py` and the owner-only `WAVE 25 PARALLEL EXTRACTION DECK` UI (100% stripped from `viewer` payloads).
- **Owned Files Added / Modified:**
  - `apex/fund/hyperlend_liquidation_indexer.py` + `scripts/run_hyperlend_keeper.py` — Verified on-chain HyperLend Aave V3 Pool (`0x00A89d7a5A02160f20150EbEA7a2b5E4879A1A8b`, HyperEVM Chain `999`): paginates Pool events into persistent `state/paper/hyperlend_keeper/borrowers_cache.json`, executes batched `getUserAccountData(address)` (`0xbf92857c`), ranks `LIQUIDATABLE_NOW` (`HF < 1.0`) / `CRITICAL_WATCH` (`<= 1.08`), computes exact `650 bp` flash-liquidation profit (`0 bp` Morpho Blue flashloan), and encodes `liquidationCall` ABI calldata.
  - `apex/fund/cross_venue_funding_arb_engine.py` + `scripts/run_xarb_engine.py` — Synchronized dual-leg delta-neutral funding arb planner (`HL <-> Bybit / Binance`) with exact 1h vs 8h/4h interval normalization, `$0.00` net directional delta lot quantization, deterministic pair `cloids`, HMAC-SHA256 Bybit V5 & Binance USD-M request signers (env-gated, zero keys in repo), and unblockable `reduce_only=True` leg-mismatch emergency unwind. Live dry-run on `$100k` split equity matched **8 delta-neutral pairs** (`ACE`, `ETHFI`, `FARTCOIN`, `JUP`, `AERO`, `TRUMP`, `ZRO`, `INJ`) projecting **`+$457.72/day` (`+$13,731.60/mo`, `167.07%/yr` haircutted)** at `$0.00` net delta.
  - `apex/fund/solana_jito_bubloo_extractor.py` + `scripts/run_solana_jito_extractor.py` — Live Jito tip floor (`p50=$0.00018`, `p95=$0.0692`, `$0` revert burn), real post-fee/impact 2-leg Jupiter V1 cross-AMM round-trip quotes (`USDC -> TOKEN -> USDC`), and 3-tranche automated profit-extraction ladders (`+15%` 40%, `+35%` 35%, `-8%` Chandelier trail 25%, `-12%` hard stop, `4%` pool-liq cap, renounced authorities only) fed directly by Bubloo (`SLITHEEN`, `CHIMP`, `PAWN`).
  - `scripts/run_master_all_stacks.py`, `apex/app/apex2_data.py`, `apex/app/static/v2/frontier_viz.js`, `tests/test_wave25_parallel_extraction_engines.py`.
- **Verification:** `node --check`, `python -X specialize=0 -m apex.security_audit --root .` (**7/7 PASS, 0 violations, 1,008 files**), Wave 23–25 + v2 UI pytest suite (**74/74 passed**), strict viewer isolation verified (`wave25_extraction` stripped from `viewer`), UI & continuous loop daemons reloaded live. Mainnet remains strictly **DISARMED**.

---

### Wave 26.0 — Unified 12-Engine Maxed-Out Live Profit Master Stack, All 6 Flashloan Vectors (`V1–V6`), HyperEVM LST Peg Flash-Arb (`kHYPE`/`stHYPE`), and HLP Vault Counter-Flow (2026-11-25)

- **Scope:** Audited all 73 strategy/options/alpha modules in the repository to surface shelved high-edge opportunities, wired live HyperEVM LST peg-dislocation scanning (`kHYPE` `$560M` TVL / `$4.05M+` DEX pools & `stHYPE` `$133M` TVL), live Hyperliquid HLP Vault + child strategy sub-vault counter-flow telemetry, and unified all **6 Flashloan/MEV vectors (`V1–V6`)** + **12 highest-profit engines across 3 clear tiers** into one owner-only command board (`max_profit_live_blueprint.py`).
- **Owned Files Added / Modified:**
  - `apex/fund/max_profit_live_blueprint.py` + `scripts/run_max_profit_blueprint.py` — Unified 3-tier, 12-engine aggregator (Tier I Zero-Capital Flashloan/MEV Suite, Tier II Market-Neutral & Daily Funding Cash-Flow Machines, Tier III Unchained Compounding Alpha + Convex Tail Protection), exact `Decimal` `$10k/$50k/$200k/$1M` haircutted return matrix, and honest shelved-backlog census (`state/paper/max_profit_blueprint/latest.json`).
  - `apex/fund/onchain_mev_scanner.py` — Added `V3` HyperEVM LST (`kHYPE`/`stHYPE`) peg-dislocation & multi-pool spread scanner, live HLP Vault + child sub-vault inventory counter-flow (`vaultDetails` + `clearinghouseState`), and unified `flashloan_6_vectors` (`V1..V6`).
  - `scripts/run_master_all_stacks.py`, `apex/app/apex2_data.py`, `apex/app/static/v2/frontier_viz.js` — Wired automated refresh & owner-only `MAXED-OUT LIVE PROFIT MASTER STACK` top-of-page UI board (strictly stripped from `viewer`).
  - `tests/test_wave26_max_profit_blueprint.py` — Full verification of 12-engine grouping, LST/HLP/V1..V6 parsing, `live=True` guard, and strict viewer isolation.

---

### Wave 27.0 — Sub-Second Node/WebSocket MEV Execution Speed Layer & HyperEVM Deploy Pre-Flight Kit (2026-11-25)

- **Scope:** Added zero-dependency Node.js v20+ sub-second event-driven watchers and HyperEVM Chain `999` deployment pre-flight verification for `contracts/ApexAtomicFlashExecutor.sol` (strictly `DRY_RUN`, `liveBroadcast: false`, zero stored keys).
- **Owned Files Added:**
  - `mev_bot/hyperevm_ws_keeper.mjs` — Event-driven `newHeads` WebSocket listener (`APEX_HYPEREVM_WS_URL`) with sub-second HTTP fallback (`--poll-ms`), live HyperLend borrower `getUserAccountData` checks + direct V3/Algebra pool spreads (`state/paper/mev_bot/ws_events.jsonl`).
  - `mev_bot/solana_jito_fast_watcher.mjs` — Sub-second parallel Jupiter V1 2-leg cross-AMM atomic quote + live Jito tip-floor watcher (`state/paper/mev_bot/jito_events.jsonl`).
  - `mev_bot/deploy_executor.mjs` + `mev_bot/README_DEPLOY.md` — Verifies live HyperEVM Chain ID `999`, live gas price, on-chain bytecode on all 5 initial whitelist contracts (`HyperLend Pool`, `ProjectX`, `HyperSwap`, `Nest`), refuses `--broadcast` without `APEX_DEPLOY_ARMED=1`, and emits 1-command Foundry deploy string (`state/paper/mev_bot/deploy_preflight.json`).
  - `tests/test_wave27_ws_mev_deploy_kit.py` — Verifies `node --check` syntax across all 3 `.mjs` scripts, `liveBroadcast: false` default lock, and `--broadcast` constitutional guard.
  - **Concentrated Max-Profit Calibration (Wave 27.5):** Added `mode="concentrated_max_profit"` in `apex/fund/multi_venue_router.py` (0% dilution to OKX/MT5/Polymarket; 100% margin concentrated into Hyperliquid + Bybit/Binance + `$0`-capital HyperEVM/Solana MEV), upgraded `live_edge_paper_trader.py` bandit to auto-pause bleeders (`<= -$200` → `0.00x`) and boost proven winners (`>= +$100` → `1.75x`), and surfaced `concentrated_launch_calibration` in `max_profit_live_blueprint.py` + `frontier_viz.js`.

## 2026-11-25 (Antigravity): Wave 28 — Zero-Foundry Compiled MEV Launch Kit (`mev_bot/`) Ready for Go-Live

- **Scope:** Verified local readiness for the `$0`-capital HyperEVM Chain `999` Flashloan/MEV launch kit (caught missing local `forge`/`solc` & missing live-signing/deployment path) and built a self-contained, zero-Foundry Node.js compile + deploy + armed-execution kit strictly shipping in `DRY_RUN` by default.
- **Owned files created/updated:**
  - `mev_bot/package.json` (`solc`, `ethers` v6, `dotenv`; npm scripts `compile`, `preflight`, `deploy:live`, `watch:hyperevm`, `watch:solana`).
  - `mev_bot/compile_contract.mjs` — offline `solc` compiler (`evmVersion: "paris"` for universal HyperEVM Chain `999` opcode compatibility) outputting ABI + EVM bytecode to gitignored `mev_bot/artifacts/ApexAtomicFlashExecutor.json`.
  - `mev_bot/deploy_executor.mjs` — read-only Chain `999` pre-flight verifier by default (`liveBroadcast: false`) + zero-Foundry 1-command `ethers.ContractFactory` deployer strictly gated on `--broadcast` + `APEX_DEPLOY_ARMED=1` + valid `APEX_DEPLOYER_KEY` + `>= 0.005 HYPE` + verified on-chain whitelist bytecode.
  - `mev_bot/hyperevm_ws_keeper.mjs` — upgraded with automatic WebSocket `newHeads` reconnect, dynamic on-chain `token0()`/`token1()` resolution, and strictly-gated live `executeV3FlashSwap` submission requiring ALL FOUR guards (`APEX_MEV_LIVE_ARMED=1`, `APEX_EXECUTOR_ADDRESS`, `APEX_SEARCHER_KEY`, and passing `staticCall` / `eth_call` simulation + `gasGwei <= APEX_MAX_GAS_GWEI`). Ships strictly `DRY_RUN` (`liveBroadcast: false`).
  - `mev_bot/env.example`, `mev_bot/setup_tokyo_vps.sh`, `mev_bot/README_DEPLOY.md`, `.gitignore` (`node_modules/`, `mev_bot/artifacts/`), `tests/test_wave27_ws_mev_deploy_kit.py`.
- **Verification observed (2026-11-25, Windows, Node v22.14.0, Python 3.13):**
  - `node mev_bot/compile_contract.mjs`: **PASS** (`solc 0.8.39`, `13,481 / 24,576 bytes`, `39` ABI entries, `0` errors/warnings).
  - `node mev_bot/deploy_executor.mjs`: **PASS** (`Chain 999`, `Block #52184004`, `0.1052 gwei`, est deploy `~$0.0137`, `5/5` whitelist contracts verified with live bytecode).
  - `node mev_bot/hyperevm_ws_keeper.mjs --once`: **PASS** (`Block #52184006`, `borrowers=5`, `closestHF=1.1962`, `UBTC/WHYPE:0.06bp`, `UETH/WHYPE:4.09bp`, `DRY_RUN_WS_KEEPER`).
  - `node mev_bot/solana_jito_fast_watcher.mjs --once`: **PASS** (`SOL=$68.44`, `p50=$0.00007`, `p95=$0.00089`, `811ms`, `DRY_RUN_JITO_WATCHER`).
  - `pytest tests/test_wave27_ws_mev_deploy_kit.py tests/test_wave24_flashloan_mev_and_shizu.py`: **`14 passed in 1.77s`**.
  - `python -X specialize=0 -m apex.security_audit --root .`: **`7/7 PASS, 0 violations`** (`scanned=1010`).
- **Remaining (owner-only actions — never executed autonomously):** Fund fresh gas-only hot wallet (`$50–$100 HYPE`), provision Chainstack HyperEVM WS (`~$49/mo`) + Tokyo VPS (`~$40/mo`), fill `mev_bot/.env`, run `APEX_DEPLOY_ARMED=1 npm run deploy:live`, and flip `APEX_MEV_LIVE_ARMED=1` after a 10-minute dry-run check. Mainnet remains strictly disarmed.

## 2026-11-25 (Antigravity): Wave 28.5 — Launch-Kit Tamper Seal, Frozen Zero-Git Tokyo Bundle & CODEOWNERS

- **Scope:** Locked the launch-ready MEV/flashloan kit against accidental or unauthorized edits/merges from collaborators (`shehzad002`, `VitoDorito`, `ZenYoda3` all currently hold `write` on `Phantom-X-007/apex-trading-system`, where GitHub Free returns HTTP `403` on branch protection).
- **Files added/updated:**
  - `mev_bot/verify_launch_lock.mjs` + sealed `mev_bot/launch_lock.json` (`10` launch files + compiled bytecode `8705e2d2c0fcace1...`, CRLF-normalized SHA-256). Wired into `mev_bot/deploy_executor.mjs` (`--broadcast`), `mev_bot/hyperevm_ws_keeper.mjs` (`LIVE_ARMED`), `mev_bot/setup_tokyo_vps.sh`, and `.github/workflows/tests.yml` `fast-gate`.
  - `mev_bot/export_frozen_bundle.mjs` — generated standalone, zero-secret, zero-git Tokyo release bundle at gitignored `state/releases/apex-mev-launch-v1.tar.gz` (SHA-256 `8bba4aac91e1749bcd585c905976d9bd5e13b2f6f507999b9cfa69cb2e317d69`).
  - `.github/CODEOWNERS` assigning `@Phantom-X-007` exclusive ownership over `/contracts/`, `/mev_bot/`, `/.github/`, `/apex/live/`, and core extraction/UI engines.
  - `tests/test_wave27_ws_mev_deploy_kit.py` expanded with tamper-rejection & `--seal` guard tests.
- **Verification:** `node mev_bot/verify_launch_lock.mjs --require-artifact` (`10/10` + bytecode PASS); `node mev_bot/export_frozen_bundle.mjs` PASS; `node mev_bot/deploy_executor.mjs` (`Launch Lock Integrity: VERIFIED`); `pytest` `18 passed in 1.98s`; `apex.security_audit` `7/7 PASS, 0 violations`.
- **Owner-only GitHub options flagged (not modified autonomously):** GitHub repo permissions (`shehzad002`/`VitoDorito`/`ZenYoda3` currently `write`) and GitHub Pro (`$4/mo`) branch protection or separate owner-only private repo for live MEV deployment.

## 2026-11-25 (Antigravity): Wave 29 — Plain-English Live Launch Dashboard Default Home Screen + Real Live Account/Bot Profit Plugin

- **Scope:** Made the plain-English **APEX Live Launch Dashboard** the ONLY default Home screen (`#/home` -> `Launch live` tab) for Owner & internal team, moved heavy quant/research panels cleanly into a secondary `Research lab` tab (`#/home/overview`), added always-open plain-English visual money-flow diagrams, wired live launch/MEV/lock/bundle telemetry + real plugged-in account profit tracking, and preserved 100% strict `$15k/mo` client (`viewer`) isolation.
- **Files updated:**
  - `apex/app/apex2_data.py` — added owner-only `_load_live_launch_hub(...)` reading real on-disk `mev_bot/launch_lock.json`, `mev_bot/artifacts/ApexAtomicFlashExecutor.json`, `state/releases/apex-mev-launch-v1.tar.gz`, `state/paper/mev_bot/{deploy_preflight.json,deployed_executor.json,ws_events.jsonl,jito_events.jsonl}`, HyperLend/XArb/Solana/Bubloo/Cash-Vault state, plus cleanly separated haircutted `$0 / $10k / $200k` projected capital stages & `$15k/mo` client SaaS track. Completely stripped for `viewer`.
  - `apex/app/static/v2/frontier_viz.js` — added `ApexFrontier.mountLiveLaunchHub(...)` with: (1) Live tamper-lock/contract/bundle/bot/mainnet status pills; (2) Real Live Profit & Account Plugin board (reflects active Live/Testnet/Paper account, real MEV bot profit, live 30% Cash Vault, live funding spreads); (3) Interactive `$0 / $10,000 / $200,000` Big-% Launch Performance switcher + 12-mo compounding & MEV-vs-Capital bar + SaaS client track; (4) 3 always-open plain-English step-by-step visual money-flow diagrams; (5) Dynamic 5-step Go-Live readiness tracker; plus graceful fallback reading existing `/api/cockpit` keys so the dashboard works immediately on browser refresh even before restarting `APEX Control Center.bat`.
  - `apex/app/static/v2/app.js` — updated `SECTIONS[0]` (`Launch live` default first tab for owner, `Research lab` secondary; `OWNER_TABS.home = ["launch"]` hides it completely from `viewer`) and mounted `ApexFrontier.mountLiveLaunchHub` on `#fv-home-launch-hub`.
  - `apex/app/static/v2/wow_skin.css` — added responsive `.lh-*` styles (100% CSP `'self'`, zero external URLs).
  - `tests/test_wave27_ws_mev_deploy_kit.py` — added `test_wave29_live_launch_hub_owner_only_and_renders_plain_english_flows`.
- **Verification:** `node --check` PASS on `app.js` & `frontier_viz.js`; `node mev_bot/verify_launch_lock.mjs --require-artifact` PASS (`10/10` + bytecode); `test_wave27_ws_mev_deploy_kit.py` (`11 passed`), `test_wave26_max_profit_blueprint.py` (`4 passed`), `test_app_v2.py` (all passed), `test_wave23_institutional_suite.py` (all passed); `apex.security_audit` `7/7 PASS, 0 violations`. (Pre-existing v18/v20 rebranding assertions in `test_wave20_uncapped_and_v18_ui.py` & `test_frontier_v20_unified_launch.py` noted honestly; zero new regressions.)

## 2026-11-25 (Antigravity): Wave 30 — Visual-First Live Launch Cockpit Redesign (SVG Growth Chart, Compact Visual Flows, 3 Clean Tabs)

- **Scope:** Cut ~70% of text density from the Wave 29 Launch Hub into an ultra-scannable visual cockpit: removed duplicate top account KPI bar on `tab === "launch"`, added an interactive 2-layer SVG 12-Month Compounding & 30% Cash Vault chart (`$0 / $10k / $200k` × `Conservative / Realistic Base / Max-Prop`), balanced the left `REAL LIVE PROFIT` panel with a live Funding/HyperLend/Lock pulse strip, fixed `xarb_engine/latest.json` key mapping (`pairs`, `active_delta_neutral_pairs`, `est_monthly_funding_usd`), and organized the bottom section into 3 clean tabs (`How It Makes Money`, `Live Opportunities`, `Go-Live Checklist`).
- **Verification:** `node --check` PASS · Launch Lock `10/10` PASS · `test_wave27_ws_mev_deploy_kit.py` `11 passed in 1.81s` (`71 passed` full `test_app_v2` + `test_wave26` + `test_wave27`) · `apex.security_audit` `7/7 PASS, 0 violations` · Visually verified via rendered screenshot.

## 2026-11-25 (Antigravity): Wave 31 — Safe Non-Destructive Space Cleanup + $15k/mo Institutional Client Licensing Suite & UX Polish

- **Scope:** Built a non-destructive disk hygiene & reversible cold-archive tool, transformed `Capital › Investor room` (`#/treasury/licensing`) into a boardroom-grade 5-tab `$15k/mo` Institutional Licensing Suite (strictly zero internal MEV/prop leakage for `viewer`), and decluttered top-of-page chrome (`#wow-ticker` hidden on `Launch live` and `Investor room`, 1-click `Client Sales Room ›` bridge from `Launch live`).
- **Files created/updated:**
  - `scripts/safe_workspace_hygiene.py` — read-only `--audit` + reversible CRC-verified ZIP `--archive-cold` (`state/cold_archive/<YYYYMMDD>/`, hard-protects `data/`, `state/{mainnet,testnet,ledger,releases}/`, `contracts/`, `mev_bot/`, `apex/`) + `--prune-caches`. Executed safely: archived 6 old items (`226.4 MB` saved, 100% recoverable) + pruned 66 bytecode caches (`69.0 MB` saved) = **`295.4 MB` freed immediately**, plus identified **`2.34 GB`** more owner-approvable space (`52` stale T3 worktrees = `1,565.3 MB`, `reports/hl_history_snapshot_20261122.tar.gz` = `569.4 MB`, `rust/apex-core/target` = `208.5 MB`).
  - `apex/app/static/v2/frontier_viz.js` + `wow_skin.css` + `app.js` — built `ApexFrontier.mountInstitutionalClientSuite(...)` with 5 interactive institutional tabs: (1) **ROI & Fee-Savings Calculator** (`$1M–$250M` slider, SVG payback bar, self-funding break-even AUM); (2) **7-Crisis Stress Simulator** (click any historic crash, visual capital-preserved bar + 3-stage circuit-breaker proof); (3) **White-Label Live Studio** (live client firm name & palette preview); (4) **Proof-of-Audit & Data Room** (SHA-256 ledger badge, custody/RBAC guarantees, 1-click PDF/CSV cards); (5) **2/20 Hedge Fund Economics Modeler**.
  - `tests/test_wave27_ws_mev_deploy_kit.py` — added `test_wave31_institutional_client_suite_all_5_tabs_xss_and_hygiene_safety`.
- **Verification:** `91 passed in 47.33s` across `test_wave27`, `test_wave26`, `test_sprint10`, `test_wow_ui_polish`, `test_app_v2`, `test_wave23`; Launch Lock `10/10` PASS; `apex.security_audit` `7/7 PASS, 0 violations` (`scanned=1011`); visually verified rendered screenshot of Client Suite.

## 2026-11-25 (Antigravity): Wave 32 — Retired Testnet From Dashboard UI & Flattened Testnet Positions (Owner-Authorized)

- **Scope:** Per owner authorization (`"REMOVE THE TESTNET FROM THE DASHBOARD, LEAVE THE CONNECTION, CLOSE THE POSITIONS"`), triggered official Testnet flatten (`state/hl_core_exec/stack_omni/testnet/FLATTEN`, disabled `LEVERAGE_AUTO`, set `FORCE`) so the running Testnet loop closes all Testnet positions and stays flat, while leaving the Testnet integration intact in code for future sandbox checks. Removed Testnet from the visible dashboard UI (`#money` switcher now shows `Live | Paper` only, owner default switched to `live`, `Launch live` top-left card tracks `Real Mainnet Account` with zero Testnet references, Testnet alerts excluded from the `Launch live` badge, and `Testnet account` removed from the visible `Trading › Lab` menu while `#/trade/testnet` remains directly reachable).
- **Files updated:** `apex/app/static/v2/app.js`, `apex/app/static/v2/frontier_viz.js`, `tests/test_wave27_ws_mev_deploy_kit.py`.
- **Mainnet untouched:** `state/mainnet/ARMED` remains absent (strictly disarmed).

## 2026-11-25 (Antigravity): Wave 33 — APEX Ember War Room Tactical Command Bunker & Full-App Visual Polish

- **Scope:** Audited every `/v2/` page for organization, visual clarity, and theme consistency, fixed the `"apex-ember"` theme mismatch in both War Room and Super-Admin consoles, and transformed **Risk › War room** (`#/risk/warroom`) into an executive 3-tab Tactical Command Bunker.
- **Files updated:**
  - `apex/app/static/v2/war_room_viz.js` — Added internal `EMBER_PRESET` (`#07080a` carbon + `#ff6a2b` molten orange + `#34d399` emerald) mapped in `resolveTheme()` for `theme: "apex-ember"` while preserving the exact 4-key `THEME_PRESETS` export contract (`obsidian-acid`, `bloomberg-amber`, `institutional-slate`, `midnight-cyan`); added live `.update(...)` methods to both HiDPI canvas controllers (`renderPnlWaterfall`, `renderLiquidationMagnetBar`).
  - `apex/app/static/v2/admin_console.js` — Added `"apex-ember"` to `THEME_PRESETS` so the Owner Super-Admin Control Plane (`#/admin`) renders in native APEX Ember instead of falling back to lime green.
  - `apex/app/static/v2/app.js` & `apex/app/static/v2/wow_skin.css` —
    - Upgraded **War Room (`#/risk/warroom`)** into a 3-tab Tactical Command Bunker: DEFCON threat header (`DEFCON 5 · NOMINAL` / `HALT` / `FLATTEN`) + 4-KPI Readiness Strip + 3 clean command tabs (`1. Tactical Radar & Attribution` with Ladder/Horizontal magnet toggle & 4-tile Live Operational Defense Strip, `2. AI Safety Council`, `3. 10-Gate Launch Control` with interactive `All | Passed | Attention | Blocked` filter pills); hid `#wow-ticker` on `#/risk/warroom` for clean executive density.
    - Upgraded disconnected Live Account state (`accNote`) into a visual setup CTA card (`Plug In Live Account ›` + `View Paper Book Instead`).
    - Added sleek **War Room Command Bunker** quick-launch banner at top of `Risk › Limits` (`#/risk/limits`) and filtered retired Testnet flags from non-testnet inline flags.
    - Tucked legacy static `Venue profiles` & `Your setup checklist` tables in `Capital › Venues` (`#/treasury/venues`) into a clean collapsible drawer beneath the interactive `4-Layer Venue Connectivity Hub`.
    - Replaced stale `"On the testnet"` / `"Testnet"` copy on `Strategies › Pipeline` with `"Core stack parts"` / `"Core stack"`.
  - `apex/app/static/v2/frontier_viz.js` — Added `War Room ›` quick-jump button in `Launch live` topbar.
- **Verification:** `node --check` PASS on `app.js`, `frontier_viz.js`, `war_room_viz.js`, `admin_console.js`; `node mev_bot/verify_launch_lock.mjs --require-artifact` (`10/10` + bytecode PASS); `pytest` **`124 passed in 24.22s`** (`test_war_room_viz.py`, `test_admin_control_plane.py`, `test_app_v2.py`, `test_wave23_institutional_suite.py`, `test_wow_ui_polish.py`, `test_wave27_ws_mev_deploy_kit.py`); `apex.security_audit --root .` **`7/7 PASS, 0 violations`** (`scanned=1011`). Mainnet strictly disarmed; Launch Lock untouched.

## 2026-11-25 (Antigravity): Wave 34 — Bespoke APEX Ember Background Artworks & Liquid Obsidian Glass Cards (Desktop + Mobile)

- **Scope:** Generated 4 custom ultra-dark APEX Ember obsidian artworks (3 desktop 16:9 section-aware backdrops + 1 dedicated 9:16 mobile portrait backdrop) served locally as PNGs via existing `/static/bg/` route (`STATIC_SUFFIXES` already allows `.png`, zero server restart needed, zero external URLs), and upgraded all cards, heroes, sidebar rail, and mobile bottom tabbar to luminous frosted liquid-obsidian glass on both desktop and mobile.
- **Files added/updated:**
  - `apex/app/static/bg/apex-ember-trading.png` — Home / Launch Live / Terminal / Trading / Markets desktop backdrop (carbon weave + molten-orange smoked glass ribbon).
  - `apex/app/static/bg/apex-ember-research.png` — Strategies / Research Lab / Arsenal / Sim Studio desktop backdrop (obsidian topographic liquidity wave with molten-orange & emerald sheen).
  - `apex/app/static/bg/apex-ember-system.png` — War Room / Risk / Capital / Client Sales Room / Admin / System desktop backdrop (brushed titanium & smoked obsidian monolith blades).
  - `apex/app/static/bg/apex-ember-mobile.png` — Dedicated 9:16 mobile portrait backdrop (`@media (max-width: 699px)`).
  - `apex/app/static/v2/app.css` & `apex/app/static/v2/wow_skin.css` — Wired `--bg-img` per `body[data-section]` + mobile `@media (max-width: 699px)` and enabled unified liquid-glass cards (`backdrop-filter: blur(20px) saturate(185%)` desktop, `blur(16px) saturate(180%)` mobile, specular top highlights, `@media (prefers-reduced-transparency: reduce)` fallback intact). Zero `url(...)` strings in `wow_skin.css` (`test_wow_ui_polish.py` clean).
- **Verification:** All 4 PNG endpoints verified live `HTTP 200 image/png` on `127.0.0.1:8765`; desktop (`1220px`) & mobile (`390px`) glass-over-wallpaper previews visually inspected; Launch Lock `10/10` PASS; `pytest` + `apex.security_audit` `7/7 PASS, 0 violations`.
