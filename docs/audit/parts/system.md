# Audit part: system map, ledger and evidence, operations (workstream "system", IDs Y01-Y20)

Sections of docs/FULL_AUDIT_PROMPT.md covered: 1 (system map), 5 (ledger and evidence), 7 (operations and infrastructure, server
go-live runbook). Deliverables: this file, `docs/audit/SYSTEM_MAP.md` (diagram, process table, file-handoff table, docs-vs-code table),
`docs/audit/GO_LIVE_CHECKLIST.md` (everything that must be true before $100k-$205k, with the server runbook), drafted diffs in
`docs/audit/pending_fixes/Y05.md`, `Y06.md`, `Y07.md`, `Y08_Y09.md`. Branch `audit_map`, commits 01e708d (Y01), aef6d44 (Y02), ec41edc (Y03).

## 1. Summary for the owner

The machinery is careful (durable writes, locks, idempotent ids, a ledger that verifies PASS here too), but the thing it runs on is
not: the PC was off or asleep for 11 to 14 hours on three of the last four nights (Bali evening to morning), so the forward ledger is
missing 54 of about 312 hours and the testnet copy made no pass for 12.5 hours on 2026-11-19/20. Real money cannot
run on that PC. The hourly job is also too full: on 2026-11-21 its last step got 3 of the 45 minutes it needs, the health alerts run
38 minutes in, and the Control Center was running the 40-minute test suite and research studies on the same PC during the tick. The
daily targets do not arrive at a fixed time: a new day reaches the live book anywhere from 1 to 35 hours after the close, because the
rebuild runs "20 hours after the last one", so the time drifts every day; on 2026-11-21 the testnet copy traded a minute before that
day's targets were written. The forward ledger is sound as a hash chain with outside time-stamps, but it records two paper books only:
the strategy you would trade (stack_core carry), the testnet account and any real-money fill have no tamper-evident record, and its
off-site copy will stop including it around April 2027 when the file passes 50 MB. The server move is the right fix and `deploy/` is
well thought through, but nothing in it has ever been built or run. I fixed three things on the branch: the real-money watcher no
longer goes silent under HALT (Y01), the server's hourly loop records how long each step takes (Y02), and the server no longer writes
a second copy of the ledger before the PC hands over (Y03). Separately (not my area, but it changes the go-live picture):
`carry_timing`'s holdout (HL_EDGE 132) was opened at 02:39 today and failed its registered bar, so the carry stays held.

## 2. Findings

Severity is for the planned use (real money at $100k-$205k). "Blocks mainnet" means: must be resolved before arming real money.

### Y01 (high): the real-money watcher went silent under HALT
- Area: monitoring. `apex/live/quiet_alert.py:221-222` at the baseline (`elif HALT.exists(): out.update(status="halted", ...)`, no send); fixed at line 225.
- Failure: the mainnet loop writes HALT itself on a foreign fill or a damaged risk.json (mainnet.py:1461, 1555). HALT keeps every
  position open, and since 2026-11-18 the loop keeps checking limits under HALT and writes `alive.json` (mainnet.py:1331-1333, 1441).
  If the loop then died (the hours when something is already wrong), the watcher sent nothing, ever, while HALT stood.
- Evidence: `tests/test_audit_y01_quiet_halt.py::test_a_dead_loop_under_halt_is_reported` failed on the old code (`assert 'halted' ==
  'quiet'`), passes now. The old test `test_halt_pauses_the_watch...` asserted the defect ("under HALT the loop does not check limits,
  by design"), which the 2026-11-18 change made false.
- Fix: the watch continues under HALT; status reads "halted" while healthy, the alert says "armed and HALTED (positions stay open)".
  Alert-only; no order path. Where else: the docstring (fixed); no other reader of `halt_seen`.
- Effort S. Blocks mainnet: yes (fixed). Status: **fixed in 01e708d**.

### Y02 (medium): neither hourly loop records how long a step took
- Area: observability. `scripts/fund_tick.py:232-244` (`isolated` prints the result, not the time), `scripts/hl_tick.py:337-357`.
- Failure: the 42-minute overrun (Y05) could only be reconstructed here from file modification times. On the server, where hl_tick has
  no deadline, a slow pass that eats the next hour's limit and testnet pass would leave no trace of which step did it.
- Evidence: `tests/test_audit_y02_tick_step_times.py` fails on the old hl_tick, passes now.
- Fix: hl_tick writes `steps_s` and `total_s` into `state/fund/hl_tick.json` (healthcheck reads only `at`). Same change proposed for
  fund_tick (`docs/audit/pending_fixes/Y05.md` item 4; the file is the main agent's).
- Effort S. Blocks mainnet: no. Status: **fixed in aef6d44 (server)**; drafted for the PC.

### Y03 (high): the server move forks the forward ledger
- Area: ledger/evidence, migration. `scripts/hl_tick.py:206-208` (ledger step ran unconditionally), `scripts/fund_tick.py:501-506`,
  `deploy/README.md` "Moving the state" then "After it is running".
- Failure: the README copies `state/` (ledger included) to the server, starts all services, and only once the server reads healthy runs
  `pc_handover.bat`, which disables the PC's fund task. Meanwhile both machines append hourly lines to their own copy of one chain, each
  time-stamped by DigiCert, Sectigo and Bitcoin. Both verify PASS. An outsider holds two valid continuations of one record and cannot
  tell which is real, and the owner could pick the better one.
- Evidence: `tests/test_audit_y03_server_ledger_writer.py::test_the_server_does_not_write_the_ledger_before_the_handover` fails on
  the old code, passes now.
- Fix: the server's ledger step runs only on the primary machine (`APEX_TICK_MESSAGES=1`, the switch the handover already sets);
  README now says to re-copy `state/ledger` from the PC after the handover and compare the newest hash before setting it. Where else:
  `registry_change` by hand on either machine (procedure only); the evidence copy (the PC refuses after handover: evidence_backup.py).
- Effort S. Blocks mainnet: no (blocks the server move). Status: **fixed in ec41edc**.

### Y04 (critical): the PC is down most nights for 11-14 hours
- Area: operations. Evidence from the snapshot, not from code.
- Failure: anything that must act while the owner sleeps does not act. For the pilot that means the 10 % / 3 % stops, the funding stop
  and the flatten; only the exchange's resting stops remain (now on in `state/mainnet/config.json`, but they chase price and fill
  nothing past their limit: risk committee section 1 items 1-2). The ledger loses those hours for good ("cannot be recorded afterwards").
- Evidence: ledger gaps (python over `state/ledger/ledger.jsonl`): 2026-11-17 14:07 -> 11-18 01:29 (11.4 h), 11-18 12:07 -> 11-19
  02:09 (14.0 h), 11-19 13:09 -> 11-20 01:22 (12.2 h); 16 gaps over 1.6 h, ~54 of ~312 hours without a line. The testnet journal
  `state/hl_core_exec/stack_max/testnet/journal.jsonl` has no pass from 11-19 12:20 to 11-20 00:52 (12.5 h): the separate testnet loop stopped too, so it
  was not just the tick (inferred: the PC was off or asleep). deploy/README.md: "asleep 142 of the last 336 hours and shut down unexpectedly 7 times in 14 days, 5 of them blue
  screens". The cause on these nights (shutdown, sleep, crash, power) is not in the snapshot: see section 4.
- Fix: the server (GO_LIVE_CHECKLIST). Until then: never arm on the PC; keep the testnet's exchange stops on (`state/testnet/EXCH_STOPS`);
  a UPS; find the cause in the event log (section 4).
- Effort M (server). Blocks mainnet: **yes** on the PC. Status: open.

### Y05 (high): the hourly tick cannot fit its own steps, and the alerts sit behind research
- Area: orchestration. `scripts/fund_tick.py:28, 539, 564-583`.
- Failure: `fwd_desk` (own limit 45 min) runs last with what is left of 42 minutes and has not completed since 2026-11-20 ~09:25 (its
  wallet, vault and gate recorders lose those hours for good). `hl_health` (every status alert and the clock measure) and `heartbeat`
  run at ~38 minutes; a slightly slower hour skips them. CPU contention from Control Center jobs on the same PC is likely (inferred).
- Evidence: the 2026-11-21 02:06:30 tick reconstructed from file times (table in `pending_fixes/Y05.md`): hl_books 14.5 min (rebuild
  hour), ledger 3.5, outcomes 3.4, xyz+statarb 8.3, xyz_orb..testnet_gap 5.9, hl_health done 02:44:55, fwd_desk killed 02:48:31;
  `state/fund/health.json` `failed_steps.fwd_desk = {type: TimedOut, count: 5}`; `state/mainnet/readiness.json` (02:23) shows the clock
  measure "7.6 h ago". `state/app/jobs`: tests_all started 01:08, 01:50, 02:39 (2255 s and 2410 s in their logs), research_queue 00:50,
  01:08, 01:12, 01:50, 02:39.
- Fix: drafted in `docs/audit/pending_fixes/Y05.md`: trading tick (limits .. ledger, then hl_health and heartbeat) within 25 min; a
  research tick at HH:31:30; fwd_desk its own task; Control Center jobs at below-normal priority and not in HH:05-HH:30.
- Effort M. Blocks mainnet: no on the server path (hl_tick has no deadline but the same order, see Y12), yes for any PC mainnet.
  Status: drafted.

### Y06 (high): the daily targets reach the book at a drifting, random-looking delay
- Area: live targets / parity. `apex/fund/hl_shadow.py:41, 759-764` (`RUN_EVERY_H = 20`, measured from the run's start); same pattern
  in `apex/fund/xyz_shadow.py:26, 37-45` and `macro_shadow.py:31`.
- Failure: the rebuild hour moves ~4 h earlier each day and resets when the PC is off; a new `as_of` is first traded 1 to 35 hours after
  the bar closed. On a rebuild hour the testnet pass at HH:20 trades the old targets (and the mainnet pass at HH:25 would, whenever the
  rebuild runs past 18.5 minutes). Research, cap_study (HL_EDGE 119), carry_timing (132) and the rebalance_clock draft all assume a fixed
  decision at the 00:00 UTC close (plus a fixed signal lag).
- Evidence: lags from the journals, in hours: paper hl_core 3.1, 21.1, 17.1, 13.1, 10.1, 7.1, 24.1, 20.1, 17.1, 14.1, 10.1, 6.1, 3.1,
  1.4, 2.4 (median 10.1); stack 29.1 ... 35.1 (median 21.4). 2026-11-21: `hl_shadow/summary.json` ran 02:07:40, `hl_core_targets.json`
  written 02:21:45; `stack_core/testnet/journal.jsonl` written 02:20:45.
- Fix: drafted in `docs/audit/pending_fixes/Y06.md` (due at the first tick after the close, 20 h as a backstop, behind a flag; the
  owner decides the decision hour the registered books assume). Live-affecting, so not committed.
- Effort S (code), M (agreeing the hour with the registrations). Blocks mainnet: **yes** (the pilot would not trade what was tested).
  Status: drafted.

### Y07 (medium): arming is an unsigned file that every process may write
- Area: security / deploy. `apex/live/mainnet.py:269-270, 367-378`; `deploy/compose.yml` `x-apex.volumes` (`../state:/app/state` rw
  in every service); `deploy/mainnet_start.py` FRESH_S = 600.
- Failure: any process that can write `state/mainnet/ARMED` (on the server: the recorder, tick, watch, outcome loops, all parsing
  public data; on the PC: any process of the owner's account, coding agents in the checkout included) can arm. The per-pass readiness
  check (mainnet.py:1353) still has to be green, so this removes the human act (the arm phrase), not the other gates.
- Fix: drafted in `docs/audit/pending_fixes/Y07.md` (state/mainnet read-only outside `mainnet` and `app`; HMAC on ARMED).
- Effort M. Blocks mainnet: yes for the server plan (S part: the read-only mounts). Status: drafted.

### Y08 (medium): the testnet record never leaves the PC
- Area: evidence. `scripts/evidence_backup.py` `wanted()` (drops any path with "testnet" in a part).
- Failure: the fills, journals and owned.json of the testnet account, the record the go-live decision rests on, exist on one disk of a
  PC that blue-screens. The key is elsewhere (`state/testnet/run.ps1`, already refused by name).
- Fix: drafted in `pending_fixes/Y08_Y09.md`. Needs the owner's yes (changes what is pushed). Effort S. Blocks mainnet: no. Status: drafted.

### Y09 (medium): the ledger will be dropped from its own off-site copy around 2027-04
- Area: evidence. `scripts/evidence_backup.py` `MAX_BYTES = 50 * 2**20`.
- Evidence: `ledger.jsonl` 4,647,111 bytes for 259 lines over 13.0 days (two books), ~0.34 MiB a day: 50 MiB in ~147 days; gzip 7.5x
  (620,556 bytes). GitHub refuses files over 100 MB.
- Fix: drafted (store over-cap append-only evidence as .gz; alert at 40 MB; segment the ledger later). Effort S. Blocks mainnet: no. Status: drafted.

### Y10 (medium): nothing outside the owner's control holds the ledger's start or its head
- Area: ledger. `apex/fund/ledger_verify.py:231-251` (`genesis.json` written by the first verify, in the same folder);
  `state/ledger/genesis.json` pinned 2026-11-19T01:06:55, eleven days after line 0 (2026-11-08T03:16:24).
- Failure: the time-stamps prove each line existed at its time; they cannot prove that no line was removed from the end, or that this is
  the only chain. Whoever can rewrite `state/ledger` can delete the newest lines with their anchors (the verifier passes on the prefix),
  or delete `genesis.json` with the chain and start again. The evidence branch is in the owner's own private repository (force-pushable).
  Verified: the PASS here proves integrity of what is present, not completeness.
- Fix: send the genesis hash and each day's newest hash (ledger_verify prints it) to a party who keeps them (the Intafaced board, an
  auditor's mailbox) or publish them (a public repo with OTS stamps); protect the evidence branch (no force push, no deletion).
  Effort S. Blocks mainnet: no (blocks presenting the record to outsiders). Status: built (2026-11-21): `ledger_verify --held` checks any kept head
  or older ledger.jsonl against the chain; who keeps the heads is the owner's choice (docs/LEDGER.md).

### Y11 (high for a fund, not for trading): the books that would trade have no tamper-evident record
- Area: ledger / app. `apex/fund/ledger.py:54-76` (books: hl_core, full_stack_b, paper); `apex/app/data.py:942-957` (the app shows the
  ledger's line count only); no hash chain or outside stamp in `apex/live/mainnet.py` or `stack_testnet.py` (grep: no `prev` hash).
- Failure: the record anyone outside would judge (stack_core carry, the testnet account, the mainnet pilot) lives in plain JSONL that
  can be edited. The app's performance figures do not come from the ledger, so the app cannot be "matched to the ledger" for the live
  books at all. For hl_core / full_stack_b the two agree (ledger +2.63 % / +1.29 % since 11-08; rebuilt scored records +2.30 % to 11-20 /
  +1.10 % to 11-19).
- Fix: register stack_core (paper) in the ledger by a registry line, and add a fills ledger for the mainnet account: each hour, the
  account's fills, funding and equity from the venue's own history, hash-chained and stamped by the same code (ledger_recon already
  reads them). Effort M. Blocks mainnet: no; blocks "fund" claims. Status: built, OFF (2026-11-21): fills lines in the same chain for stack_core's
  paper journal, the testnet runner's journal and fills and account, and the mainnet journal and account; on with `python -m apex.fund.ledger fills-on`.
  Registering stack_core as a recomputed book (a registry line with its band) is not done: that is a registration, the owner's.

### Y12 (medium): the server's hourly loop differs from the PC's in ways that matter
- Area: deploy. `scripts/hl_tick.py:294, 367-379`; `apex/live/stack_exec.py:1495-1497` vs `apex/live/stack_testnet.py:2126-2160, 2234`.
- Failure: (a) no lock and no overall deadline: steps with 45-minute limits (hl_books, hl_xyz, fwd_desk) can push a pass past the next
  HH:06:30, and the loop then sleeps to the following hour, skipping an hourly limit pass and the testnet copy's pass; (b) the testnet
  copy runs from `hourly()`: no FORCE handling (the app's FORCE never clears and never trades), no 5-minute network retry, no
  `beat("testnet")`, so the copied `state/app/beat_testnet.json` makes quiet_alert report the testnet loop quiet once after the move;
  (c) steps the server never runs: stack_all, macro (stack_max's macro sleeve goes off after 96 h), alloc_shadow, ledger_recon, statarb,
  shocks, venue_funding, ledger_band_targets, testnet_gap, whale_exit, copy_book, committee, memo, llm_desk, the older fund cycle.
- Fix: run the stack_testnet loop as its own service (one copy per account, the same singleton) or call `one_pass` from the tick; give
  hl_tick the trading/research split of Y05 with a deadline; list the omitted steps in deploy/README.md as intentional or add them.
  Effort M. Blocks mainnet: no (the mainnet service is its own loop), but blocks the testnet-twin readiness item on the server. Status: open.

### Y13 (medium): reboots are not managed, and the real-money loop never comes back by itself
- Area: operations. `scripts/install_all_tasks.ps1` (no Windows Update policy); `docs/RUNBOOK.md:102` ("Active hours set to the hours
  you use the PC", which pushes restarts into exactly the night hours of Y04); "APEX Mainnet.bat" is a console window.
- Failure: an update restart, a blue screen or a power cut ends the mainnet loop; nothing restarts it (by design); the quiet alert
  needs the PC up, so only the ntfy dead-man (35 min) or the outside heartbeat says so; then nothing manages the positions until the
  owner is at a PC. A restart mid-pass tears the journal's last line (DST-5).
- Fix: on the PC, never arm (Y04). On the server, restart: always plus mainnet_start's pin already restart an armed loop (README);
  run drill 5. Effort S. Blocks mainnet: yes on the PC. Status: open.

### Y14 (medium): keys at rest and rotation
- Area: secrets. `state/testnet/run.ps1` and `state/mainnet/run.ps1` (plaintext `$env:` lines; not opened here, per the rules);
  `scripts/keepalive.ps1:50-61` puts the testnet key in the environment of fast_watch and stack_testnet; `deploy/compose.yml` puts it in
  `deploy/.env` (git-ignored, `.gitignore` ".env") and the environment of tick and watch; the mainnet key in `/etc/apex/mainnet.env`
  (root, 600) but readable by anyone who can run `docker inspect`.
- Failure: any process of the owner's account on the PC can read both keys; no record of when each API wallet expires (Hyperliquid API
  wallets can expire, deploy/README.md) and no rotation procedure besides the move; the idea generator's model key is already due for
  rotation (handover). The keys are API wallets that cannot withdraw (scripts/mainnet_run.ps1.template), which bounds the damage to
  trading the account into a loss.
- Fix: never put the mainnet key on the PC; on the server use a root-only file read at start (compose `secrets:`) rather than an env
  var; record each API wallet's expiry date in `state/mainnet/config.json` and alert 14 days before; rotate every 90 days and after
  any suspected exposure (procedure in GO_LIVE_CHECKLIST). Effort S. Blocks mainnet: yes (expiry tracking and server-only key). Status: open.

### Y15 (medium): the server image has never been built; pins have no hashes
- Area: dependencies. `deploy/Dockerfile`, `requirements.lock` (85 lines, `==` pins, no `--hash`), `deploy/README.md` ("never been
  built or run", `check_lock_wheels.py` not run).
- Failure: the first build happens on go-live week; a missing manylinux wheel fails it; a new file uploaded under a pinned version is
  installed unchecked; pytest ships in the production image. Fix: build and run the image now (testnet off); `pip-compile
  --generate-hashes` style hashes and `--require-hashes`; push the image to a registry and record its digest. Effort S. Blocks mainnet: yes. Status: open.

### Y16 (medium): the recovery bundle leaves out the mainnet book
- Area: backup. `apex/recovery.py:21-22` (DEFAULTS: state/ledger, hl_core_exec, crypto_book, desk, fund; not state/mainnet, state/app,
  state/testnet); manual, written to `reports/` on the same disk; never scheduled (grep: only tests and docs call it).
- Failure: a restore from it resets the pilot's `book/risk.json` (peak, day start, a trip), loses `sent_cloids.jsonl` (foreign-fill
  history) and the arming history. Fix: on the server, the README's tar drill (drill 3) is the backup; include `state/mainnet` minus
  ARMED, ARMED.host, server_key.json; schedule it daily to a second provider. Effort S. Blocks mainnet: yes (a tested restore). Status: open.

### Y17 (low): a stale clock measure never turns red
- `apex/hl_status.py:604-608`: "off" counts only when `age <= CLOCK_STALE_H`; a measure 7.6 h old (readiness 02:23) is green. With Y05
  the measure is often old. Fix: red when older than 3 h. Effort S. Blocks mainnet: no. Status: open.

### Y18 (low, inferred): `owner` chowns the whole tape at every `up`
- `deploy/compose.yml` service `owner` (`chown -R 1000:1000 /app/data ...`), and every service, `mainnet` included, waits for it
  (`service_completed_successfully`). With ~1 GB a day of tape, a `--profile mainnet up -d mainnet` (after editing the env file) waits
  for a full recursive chown before the armed loop starts. Not run here (no Docker). Fix: `find /app/data ! -user 1000 -exec chown ...`
  or chown only state/logs/reports and the top of data. Effort S. Blocks mainnet: no. Status: open.

### Y19 (low for Hyperliquid only): the PC's DNS cannot resolve Bybit/OKX
- Handover section 3; GROUND_TRUTH 1.2 ("never read from this PC yet (DNS failures 2026-11-19)"). Indonesian ISPs filter by DNS.
  A filtered venue is not reached another way (resolver change, DNS over HTTPS, VPN, proxy, mirror, or a server abroad): that is
  counsel's question (V01). A server abroad is for latency on venues the owner may legally use, never for reaching a venue the owner is not eligible for. Blocks mainnet: no; blocks any multi-venue recorder on the PC. Status: open (V01 applied
  2026-12-04: netfix no longer resolves exchange trading/API names around the PC's resolver).

### Y20 (low): `health.json` writes are not durable
- `scripts/fund_tick.py:151-160, 217-219`: tmp + `replace`, no fsync, no `replace_retry`, while the app reads the file (data.py:1666).
  A replace refused by Windows makes the `fund` step report a failure after a good cycle; a power cut can lose the file. Fix:
  `fsutil.write_durable`. Effort S. Blocks mainnet: no. Status: open (fund_tick is the main agent's file).

Counts: critical 1 (Y04), high 5 (Y01, Y03, Y05, Y06, Y11), medium 10 (Y02, Y07, Y08, Y09, Y10, Y12, Y13, Y14, Y15, Y16),
low 4 (Y17-Y20). Fixed 3 (Y01, Y02 server part, Y03); drafted 5 (Y05, Y06, Y07, Y08, Y09); open 12.

## 3. Deliverable tables

- Diagram, process/task/loop table, file-handoff table (writer, readers, format, missing, stale, torn, twice), docs-vs-code table:
  `docs/audit/SYSTEM_MAP.md`.
- Go-live checklist and server runbook: `docs/audit/GO_LIVE_CHECKLIST.md`.

### Ledger and evidence (section 5), verified

| Question | Answer | Evidence |
|---|---|---|
| Does the snapshot's ledger verify? | Yes. 259 lines (genesis + 258 hours), last 2026-11-21T02:23:36Z, chain and numbers OK, 259 lines covered by a verified TSA time-stamp (openssl present here), 0 late, 255 with a Bitcoin proof (not checked offline), PASS. Newest hash `5bd42f26...b57e112`, the same as GPT's PC run (`docs/audit/codex/ledger_check.txt`, UTF-16, last lines) | `python3 apex/fund/ledger_verify.py /tmp/ledgercopy/ledger` on a copy |
| Hash chain | each line names the previous line's hash; seq, time order, recomputation of every book field from stored inputs | ledger_verify.py:302-365 |
| Outside time-stamps | DigiCert + Sectigo RFC 3161 seconds after writing; four OpenTimestamps calendars, upgraded to Bitcoin after 3 h; a later line's stamp covers every earlier line | ledger.py:217-271; ledger_verify.py:642-710 |
| Registry lines | may only add a book, with code hashes, a reason, a full band and rule; none in this ledger yet (bayes_band's target file is written hourly but the book was never added) | ledger_verify.py:275-299; ledger.jsonl kinds: 1 genesis, 258 hour |
| What can be rewritten, by whom | Anyone with write access to `state/ledger` (owner's account on the PC; every container on the server): the unstamped seconds of the newest line; and, undetectably to an outsider who did not keep a hash, the tail (delete lines + anchors) or the whole chain (with genesis.json) | Y10 |
| Torn write | the writer cuts a torn tail into `ledger/torn/<sha>.bin` and lists it in the next line's `torn`; anchors and blobs are whole-or-nothing; verify flags a part-written last line | ledger.py:162-198, 449-478; ledger_verify.py:208-214. None torn so far |
| Two writers | `.writer.lock` per machine (after the 2026-11-13 double seq 114); across machines nothing, until Y03 | ledger.py:381-409 |
| Missed hours | 54 of ~312, never recoverable | Y04 |
| Daily evidence copy | keepalive from 02 UTC, hourly retries; `state/` minus testnet, keys, tokens, locks; refuses a >20 % file drop or a handed-over PC; 50 MB cap | evidence_backup.py; Y08, Y09 |
| Daily online verify | keepalive after 01 UTC: `ledger_verify --online` (Bitcoin blocks, funding and prices vs Hyperliquid) to `reports/ledger_online/<day>.txt` | keepalive.ps1:217-223; not in snapshot (no .txt files) |
| Recovery | `apex.recovery` local zip, manual; server tar drill never run | Y16 |
| App vs ledger | the app shows the ledger's size and last time, not its returns; live/testnet figures are not in the ledger | Y11 |

### Operations (section 7), summary

| Topic | State today | Finding |
|---|---|---|
| Single PC in Bali | down 11-14 h on 3 of 4 nights; 142/336 h asleep earlier | Y04 |
| DNS filter | Bybit/OKX unresolvable | Y19 |
| Power cuts | BIOS "restore on AC" is a manual step; no UPS recorded; journal tear on cut (DST-5) | Y04, Y13 |
| Windows updates | no policy set; RUNBOOK's advice moves restarts into the night | Y13 |
| Scheduled tasks and keepalive | well built: S4U, IgnoreNew, singleton locks, unknown lock state is "not free" | SYSTEM_MAP section 2 |
| Tick budget | structural overrun; alerts at 38 min | Y05, Y02 |
| Backups / restore | evidence copy daily (testnet excluded); ledger cap; recovery bundle partial; no tape backup on the PC | Y08, Y09, Y16 |
| Server move | prepared, never built; ledger fork fixed; testnet path differs; ARMED writable by all | Y03, Y07, Y12, Y15, Y18 |
| Monitoring / dead-man | quiet_alert (12 min, now also under HALT), ntfy delayed dead-man (35 min), tick dead-man (150 min), outside heartbeat optional | Y01; whether the heartbeat URL is set: section 4 |
| Secrets | plaintext launchers on the PC; env vars on the server; no expiry tracking | Y14 |
| Pinning | exact versions, no hashes; Linux wheels unchecked | Y15 |
| Every loop on reboot | SYSTEM_MAP section 2, column "After a reboot" | Y13 |

### Proposed change to scripts/fund_tick.py (not edited: main agent's file)
See `docs/audit/pending_fixes/Y05.md`: move `hl_health` and `heartbeat` before the research steps, record per-step seconds in
`health.json`, move the research steps and fwd_desk out of the tick, and use `fsutil.write_durable` in `write_health` / `note_step` (Y20).

## 4. Could not verify here (exact commands for the owner's PC, PowerShell, from the APEX folder)

1. Why the PC was down at night (Y04):
   `Get-WinEvent -FilterHashtable @{LogName='System'; Id=41,42,107,1074,6005,6006,6008; StartTime=(Get-Date).AddDays(-7)} | Format-Table TimeCreated,Id,ProviderName -AutoSize`
   (41 = lost power or crash, 42 = sleep, 107 = wake, 1074 = restart requested (update or user), 6006/6008 = clean / unexpected shutdown), and `powercfg /lastwake`.
2. The tasks as installed: `Get-ScheduledTask -TaskName "APEX*" | ForEach-Object { $_ | Get-ScheduledTaskInfo } | Format-Table TaskName,LastRunTime,LastTaskResult,NextRunTime -AutoSize`.
3. Whether the hourly task could run the testnet copy too (DST-4 risk): `"APEX_STACK_TESTNET","HL_TESTNET_KEY" | % { "$_ user-level set: " + [bool][Environment]::GetEnvironmentVariable($_, "User") }` (prints only True/False).
4. The tick's real step order and kills over two days: `Select-String -Path logs\fund_tick.log -Pattern '^--- |killed at|timed out|not started' | Select-Object -Last 120`.
5. The online ledger check: `python -m apex.fund.ledger_verify state/ledger --online` (needs internet; ~15 min).
6. The carry_timing opened marker (the snapshot has no .txt files): `type reports\carry_timing_holdout_opened.txt`.
7. The testnet's exchange stops: `Test-Path state\testnet\EXCH_STOPS`.
8. Evidence copy health: `type state\app\backup_status.json` and `git -C $env:USERPROFILE\apex-evidence log --oneline -5`; on GitHub, Settings > Branches: protect `evidence` (no force push).
9. Whether an outside heartbeat and the ntfy dead-man are configured (prints only True/False): `python -c "from apex import alert_config as a; print(bool(a.heartbeat_url()))"`.
10. Lock wheels for Linux (internet): `python scripts/check_lock_wheels.py`.
11. DNS: `Resolve-DnsName api.bybit.com; Resolve-DnsName www.okx.com; Resolve-DnsName api.hyperliquid.xyz; Get-DnsClientDohServerAddress`.
12. Windows Update settings: `Get-ItemProperty HKLM:\SOFTWARE\Microsoft\WindowsUpdate\UX\Settings | Select-Object ActiveHoursStart,ActiveHoursEnd`.
13. Latency history (not in the snapshot): `Get-Content state\app\latency.jsonl -Tail 48`.
14. Recorder staleness (needs data/): `python -m apex.data_contracts`.
15. Docker build and every compose healthcheck: only on a Linux host with Docker (GO_LIVE_CHECKLIST, phase B).

## 5. Seen elsewhere (other workstreams' areas; short)

- **Strategy:** `reports/carry_timing_holdout.json` (ran 2026-11-21T02:39:07) has `holdout_status: opened` and `verdict.pass: false`:
  seven-tranche Sharpe 1.181 but max drawdown 10.11 % against the 10 % bar, DSR 0.087 at 302 trials; Monday 1.143 and the random-timing
  control mean 0.88 (sd 0.62) in the same holdout, so timing explains little. The handover still says "queued".
- **Strategy/exec:** readiness says "carry at 1.50x" approved for the pilot (`state/mainnet/readiness.json`), HL_EDGE 109 says 3x.
- **Research:** the bayes_band ledger book (task 34) writes its targets every hour but was never added by a registry line.
- **App:** job records stay "running" for ever except the newest of each kind (controls.py:445-455; 57 tests_all, 44 git_push);
  the "Full test suite" card says about 3 minutes (it is ~40); jobs run at normal priority during the tick.
- **Exec:** `save_targets` (hl_shadow.py:749-756) uses `replace` without `replace_retry`, the Windows reader-collision fsutil.py:13-25 fixed elsewhere.
- **Test hygiene:** `tests/test_outage_fixes.py:484-498` leaks a background cache refresh that writes the real `state/app/server.log` (section 6).

## 6. Test results (cloud Linux, Python 3.13, this worktree)

- Before (baseline ce2f50a, run started before any edit): `6 failed, 3830 passed, 28 skipped, 11 xfailed in 1794.38s`. Failures:
  `test_desk_review.py::test_the_full_stack_of_a_week_of_minute_readings_builds_in_well_under_a_second` (timing, 0.6 s against
  0.5 s), `test_fullrate.py::test_record_runs_three_sockets_and_ends_cleanly_on_the_stop_flag`, `test_make_lock.py::test_the_lock_is_the_closure_of_the_project_as_installed_here`
  (this container's packages differ from requirements.lock: narwhals, eth-utils, ...), `test_oi_div.py::test_control_turnover_calibrates`
  (read-only array under this pandas), `test_tape_io.py::test_pandas_chunked_mixed_type_inference`, `test_tape_io.py::test_orb_quote_and_bar_readers_identical`.
  All environment-dependent; none touches the files changed here.
- After (c3aefd9 plus this section): `5 failed, 3836 passed, 28 skipped, 11 xfailed in 1634.16s`; the same failures less the timing
  one; +5 new tests (Y01 x2, Y02, Y03 x2), +1 from the timing test passing.
- The shared `state/` snapshot was touched once: `state/app/server.log` (80 bytes, "cache:k: KeyError: 'gone'") appeared at
  03:48:38 UTC during the second run (or another workstream's run on the same snapshot). The line is the one
  `tests/test_outage_fixes.py:484-498` provokes: the Cache's background refresh fails after the test has ended and its monkeypatch of
  `D.APP` is undone, so `D.note_error` writes into the real `state/app/server.log`. Left in place (not deleted) and reported: on the PC
  every full test run (57 recorded since 2026-11-16) can write into the live app's log the same way. Fix: join or stop the cache's
  refresh thread before the test returns, or point `D.APP` at tmp for the module.
