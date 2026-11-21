# APEX go-live checklist: real money at $100k-$205k on Hyperliquid, from a server in AWS Tokyo

Written by the audit workstream "system" on 2026-11-21 from the code at ce2f50a, the read-only state snapshot of 2026-11-21 03:00 UTC
and the reviews of 2026-11-20/21. Other workstreams' parts (strategy, execution, app, venues) add to it; where an item rests on their
area it names the review it comes from and how to check it, not a re-verification by this workstream.

**Verdict today: not ready.** The blocking facts, in one place:
1. No registered strategy clears the bar for real money. The carry is held: `cap_study` (HL_EDGE 119) found the carry *as it trades
   live* had development Sharpe about 0 and lost at 3x, and its registered fix `carry_timing` (HL_EDGE 132) opened its holdout at
   2026-11-21 02:39 UTC and **failed** (`reports/carry_timing_holdout.json`: max drawdown 10.11 % > 10 %, DSR 0.087 against the 0.90 gate).
2. Live does not trade what was tested: the daily targets reach the book 1-35 h after the close at a drifting hour (Y06).
3. The PC is down 11-14 hours most nights (Y04); the server that fixes this has never been built (Y15).
4. The mainnet code caps capital at `HARD_CAP_USD = 5_000` (apex/live/mainnet.py:62). $100k is a code change, and the owner's.
5. Open execution findings on the kill path (OMS M3: one 429 fails a pass including a flatten; risk committee: exits fill only inside
   0.5 % of mid; exchange stops chase price).

Each item: **what must be true**, *how to verify* (command or file), and the source. Tick an item only with the verification's output
saved in `docs/CONTROL_ACCEPTANCE.md` (date, machine, result).

## A. Strategy evidence (the reason to trade at all)

| # | Must be true | How to verify | Source |
|---|---|---|---|
| A1 | The book to be traded is one registered section of HL_EDGE, and its code is the registered rule (signal, lag, rebalance day and hour, caps, costs) | the strategy workstream's logic-vs-registration table (`docs/audit/STRATEGY_TABLE.md`) has no open difference for that book | FULL_AUDIT_PROMPT 2 |
| A2 | Its holdout was opened once and passed the registered bar, including the drawdown and the DSR at the firm trial count | `reports/<study>_holdout.json` `verdict.pass: true`; the `_opened.txt` marker predates the result; DSR at `apex/trials.py REGISTRY_TRIALS` | HL_EDGE 5; carry_timing 132 failed |
| A3 | It survives double cost (measured slippage ~6 bp, not 2 bp) and a one-bar delay | the study's `*_double_cost` and late variants above zero | GROUND_TRUTH 5, HL_EDGE 2 |
| A4 | The decision time live equals the decision time tested | after Y06 is switched on: in the runner journal, every new `as_of` first used within 1 h of the same UTC hour every day for 14 days (`python` over `state/hl_core_exec/<runner>/journal.jsonl`, as in pending_fixes/Y06.md) | Y06 |
| A5 | The forward record of exactly that book has run its registered length in the ledger (hl_core: 12 weeks; stack: 26 weeks) and its verdict is not FAILED/UNPROVEN | `python -m apex.fund.ledger_verify state/ledger --online` on the server: PASS, the book's verdict line | ledger.py REGISTRY rules; Y11 (register the traded book first) |
| A6 | A pick among forward records is not the evidence (best of 66 records over 11-15 days shows Sharpe ~13.7 by luck) | the go-live memo cites A2 and A5, not the forward-desk ranking | RISK_COMMITTEE 2 |
| A7 | Leverage is a registered level (2x or 3x for the carry), not 5x; the worst realistic week at that level is within the day and drawdown stops | `python -m apex.stress_committee run` on the PC with the real targets (after the E01 fix in docs/audit/codex/EXECUTION_FINDINGS.md); the report's worst week at the chosen multiplier | RISK_COMMITTEE guardrail 1 |
| A8 | Capacity at the planned size: costs under the backtest assumption | HL_EDGE capacity note (costs under 3.36 bp to $250k on 16 days of book tape); re-measure at the size on 30+ days | handover section 3 |

## B. Execution, OMS and risk

| # | Must be true | How to verify | Source |
|---|---|---|---|
| B1 | OMS M1-M7 fixed or explicitly waived (mid age check, margin ceiling with the order's own margin, 429 retry/metering on the trade path so a flatten is not lost, orders-per-minute cap, due exits not held by the turnover hold, owned.json bounded, sub-$10 rounding not a failure) | each fix's test in `docs/pending/oms_fixes.md` merged and green: `python -m pytest -q tests/test_oms*.py` | OMS_REVIEW_2026-11-20 |
| B2 | DST-1 (late fills refused by save_owned), DST-4 (second pass in an hour re-sends ids), DST-5 (torn journal line holds the pilot for days) fixed | the DST seeds rerun: 200 seeds x 48 h with no unsafe order and no `save_owned` refusal (`docs/DST_FINDINGS_2026-11-20.md` command) | DST_FINDINGS |
| B3 | Exchange stops that do not chase: placed again only in the position's favour, plus a fixed hard stop | test that a slow adverse grind does not move the stop away; `state/mainnet/config.json` `exch_stops: true` (true in the snapshot) | RISK_COMMITTEE guardrail 4 |
| B4 | The kill switch can fill in a thin market: a flatten that fills under half in 15 min widens to 2 % then 5 %, logged and alerted | execution review of the change + a fake-exchange test with a one-sided book | RISK_COMMITTEE guardrail 5 |
| B5 | Funding stop proportional to leverage (0.1 %/h divided by the carry multiplier, or 1 % of equity a day) | `apex/live/stack_exec.py` constants and its test | RISK_COMMITTEE guardrail 3 |
| B6 | Net dollar and beta caps act on the carry itself (e.g. |net| <= 0.25, net alts <= 0.25) | order-gate/review test with a one-sided carry | RISK_COMMITTEE guardrail 2; CAUSALITY_PARITY (order gate blocks carry legs > 40 % at 5x) |
| B7 | Builder markets off for the fade until 10 measured weekends | `state/mainnet/config.json` `builder: false` (it is `true` in the snapshot) | RISK_COMMITTEE guardrail 7 |
| B8 | Re-entry after a flatten in steps under the turnover limit | test from flat at the chosen multiplier: no `cold_start_held` | RISK_COMMITTEE 1 item 6, guardrail 8 |
| B9 | A full rehearsal on the testnet from the server, at the pilot's exact config, for 14 days: no unsafe order, every HALT/FLATTEN/trip drill closes the book, reconcile finds nothing | `state/hl_core_exec/stack_core/testnet/` journals; reconcile report lines; `ledger_recon` daily line clean | deploy/README "Not covered" |
| B10 | The stress measurement itself is right (outage funding and terminal loss counted) | GPT's E01 regression test `docs/audit/codex/test_audit_stress.py` merged and green | codex EXECUTION_FINDINGS E01 |
| B11 | The per-coin cap, gross cap and stops in force are the ones the owner approved for this size | `python -m apex.live.mainnet` readiness: "Limits set" line; `state/mainnet/config.json` | GROUND_TRUTH 4 |

## C. Server and infrastructure

| # | Must be true | How to verify | Source |
|---|---|---|---|
| C1 | One server in ap-northeast-1, x86_64, 2+ non-burstable vCPU, 8 GB, 400 GB disk, nothing else on it, no inbound port open | AWS console; `sudo ss -tlnp` shows only 127.0.0.1 listeners and tailscaled | deploy/README "What to rent" |
| C2 | Hyperliquid may be used from Japan by the fund's entity (the README says this was not checked) | written answer from counsel / the venue's terms, filed | deploy/README; FULL_AUDIT_PROMPT 10.6 |
| C3 | The image builds from wheels for every pinned package, and the digest is recorded | `python scripts/check_lock_wheels.py` (internet) then `docker compose -f deploy/compose.yml build`; `docker image inspect apex-hl --format '{{.Id}}'` saved | Y15 |
| C4 | Pins carry hashes and the production image has no test tools | `requirements.lock` regenerated with hashes; `pip install --require-hashes`; pytest moved to a test stage | Y15 |
| C5 | All six continuous services healthy for 72 h with testnet off | `docker compose -f deploy/compose.yml ps` (healthy), `docker compose exec tick python -m apex.hl_status` | deploy/README |
| C6 | The hourly pass fits its hour on the server, every hour for 72 h | `state/fund/hl_tick.json` `total_s` (Y02) under 1,800 for every pass; no hour skipped (`started` every hour) | Y02, Y12 |
| C7 | Recovery drills 1-5 of deploy/README run and written down, plus a restore of `state/` to a scratch folder whose ledger verifies | `docs/CONTROL_ACCEPTANCE.md` entries with output; `docker run --rm -v ~/apex-drill/state:/app/state:ro apex-hl python -m apex.fund.ledger_verify state/ledger` PASS | deploy/README "Recovery drill"; Y16 |
| C8 | `state/mainnet` is read-only to every service but `mainnet` and `app` | `docker compose config --quiet` passes; `docker compose exec recorder touch state/mainnet/x` fails with "Read-only file system" | Y07 |
| C9 | The testnet copy on the server runs the same code path as on the PC (one_pass, FORCE, retries, beat) | a `stack_testnet --loop` service or the tick calling one_pass; FORCE from the app clears after one pass | Y12 |
| C10 | The `owner` chown does not hold the mainnet service at start | time `sudo docker compose --profile mainnet up -d mainnet` on a 400 GB tape: start within 60 s | Y18 |
| C11 | Clock: chrony against Amazon Time Sync, skew under 0.5 s; the status shows a fresh measure | `chronyc tracking`; the app's clock pill green with a measure under 1 h old | Y17; GROUND_TRUTH 0.2 |
| C12 | Disk alarms and pruning in cron; disk free > 100 GB after a month | `df -h`; `crontab -l` has the prune and compaction lines | deploy/README "Disk" |
| C13 | Unattended OS security updates on, with reboots only in a declared window, and the drill "server reboots" passed while armed on testnet | `/etc/apt/apt.conf.d/50unattended-upgrades` `Automatic-Reboot-Time`; drill 2 output | Y13 |

## D. Monitoring and alerts

| # | Must be true | How to verify | Source |
|---|---|---|---|
| D1 | `APEX_ALERT_URL` (private ntfy topic, long random name) delivers to the owner's phone and a second person's | send a test alert; both phones show it | deploy/README "Alerts" |
| D2 | An outside dead-man (`APEX_HEARTBEAT_URL`, healthchecks.io: period 1 h, grace 1 h) alerts when the server stops | `sudo docker compose stop tick` for 2 h 15 min on testnet: the phone alerts | deploy/README |
| D3 | The quiet-loop alert fires within 12 minutes of the mainnet loop stopping, including under HALT | drill 5 with HALT in place: kill the loop, the alert arrives (Y01 fix merged: `tests/test_audit_y01_quiet_halt.py`) | Y01 |
| D4 | The ntfy delayed dead-man is on (`deadman` not false in `state/app/alerts.json`) and a test of it delivered | stop the quiet-alert service for 40 min on testnet: the delayed message arrives | quiet_alert.py header |
| D5 | Health alerts run early in every pass, not after research | `isolated("hl_health"` before the research steps in both ticks (Y05 test) | Y05 |
| D6 | A second channel exists for a total outage of ntfy (e.g. healthchecks.io's own SMS/email) | healthchecks.io integration list | - |
| D7 | Someone other than the owner can flatten: a written procedure on Hyperliquid's own site with the account's main wallet, tested once on testnet | the procedure in docs/RUNBOOK.md and its test date | deploy/README "If the server is lost while armed" |

## E. Keys and secrets

| # | Must be true | How to verify | Source |
|---|---|---|---|
| E1 | The mainnet agent key exists on exactly one machine (the server), never on the PC; the account shows exactly one approved API wallet | app.hyperliquid.xyz > API: one wallet; readiness "API wallet approved on the account" green on the server, red on the PC | deploy/README "The rule" |
| E2 | The key is an API wallet (cannot withdraw), never the account's own key | mainnet_start refuses the account's key by name; readiness | deploy/mainnet_start.py key_problem |
| E3 | The key file is root-only, outside the repo, and the key is not in any container's environment but `mainnet` | `ls -l /etc/apex/mainnet.env` = `-rw------- root root`; `docker inspect` of every other container has no `HL_MAINNET` | Y14 |
| E4 | The API wallet's expiry date is recorded and alerted 14 days ahead; rotation every 90 days and after any exposure is written as a procedure (approve new wallet under the same name, check one wallet listed, update env file, restart service, readiness green) | the date in `state/mainnet/config.json` (new field) and the alert's test | Y14 |
| E5 | No one else can run `docker` on the server (docker group = root) and SSH is closed to the internet (Tailscale only) | `getent group docker`; security group with no inbound rule | deploy/README |
| E6 | The Control Center token and viewer links are not in any backup or copy | `scripts/evidence_backup.py` SKIP_FILES; `tar -tzf state.tgz | grep -E "token|viewers|remote"` prints nothing | evidence_backup.py |

## F. Evidence, ledger and backups

| # | Must be true | How to verify | Source |
|---|---|---|---|
| F1 | One ledger writer: the server, only after the handover, from a ledger whose newest hash equals the PC's | `ledger_verify` on both: same "Newest line" hash; `APEX_TICK_MESSAGES=1` only on the server | Y03 |
| F2 | The traded book and the real account are in a tamper-evident record (a registry line for the paper twin; an hourly fills/funding/equity ledger for the mainnet account) | `ledger_verify` lists the book; a fills-ledger verifier PASS | Y11 |
| F3 | The genesis hash and each day's newest hash are held by someone outside the owner's control | the recipient's archive (email/log) with daily hashes | Y10 |
| F4 | The evidence copy runs daily from the server to a separate private repo with a write-only deploy key, branch protected against force pushes, and includes the testnet/mainnet records (not keys) | `state/app/backup_status.json` `ok: true` within 26 h; GitHub branch protection screenshot; Y08 merged | Y08 |
| F5 | The ledger will not outgrow its backup | Y09 merged; hl_status alerts at 40 MB | Y09 |
| F6 | The tape is copied weekly to a second provider | `rclone check` output | deploy/README "Backups off the server" |
| F7 | A restore onto a new server from the backups alone has been done once | drill 3 + a full `up` in a scratch VM | Y16 |

## G. Capital, limits and the ramp

| # | Must be true | How to verify | Source |
|---|---|---|---|
| G1 | The owner decides the cap in writing; `HARD_CAP_USD` is raised in code by a reviewed commit (it disarms) | the commit and the owner's note in HL_EDGE 78 | mainnet.py:62 |
| G2 | Ramp, each step only after the previous ran its length with no unexplained loss, no unsafe order and every drill green: $5k for 4 weeks, $25k for 4 weeks, $100k, then up to $205k | weekly review notes | - |
| G3 | Drawdown 10 % and day 3 % stops stay at the account level at every size | readiness "Limits set" | GROUND_TRUTH 4 |
| G4 | Per-coin cap and gross cap at the size keep every leg within the venue's position limits and the measured capacity | dry run at the target size: no `perpMaxPositionRejected`, no leg over the capacity table | A8 |
| G5 | Withdrawals: a withdrawal resets risk.json by hand (it reads as a loss); profit sweeps are a written procedure | RUNBOOK section | GROUND_TRUTH 4 |
| G6 | The legal entity, its tax treatment and the venue's terms for it are settled | counsel's note | FULL_AUDIT_PROMPT 10.6 |

## H. People and process

| # | Must be true | How to verify | Source |
|---|---|---|---|
| H1 | Change freeze on the server: no deploy within 24 h of a rebalance and none while a pass runs; every deploy is a tagged commit and an image digest | deploy log | - |
| H2 | The owner can halt, flatten and disarm from the phone through Tailscale in under 2 minutes | timed drill | app workstream |
| H3 | Coding agents never run on the server; on the PC they never hold the key (E1) | written rule; the server has no agent tooling | Y07 |
| H4 | A weekly review: ledger verify, reconcile lines, fills vs model costs, funding paid vs modelled, stops resting, backup status | the review note | - |

---

# The server go-live runbook (concrete steps)

Times are UTC. Every command runs on the server from `~/apex` unless it says PC. Nothing here arms mainnet; arming stays the owner's own
act in the server's app (phase F). Stop at the first step whose result differs from what is written and do not continue.

## Phase A: rent and harden (day 0, about 2 hours)
1. Launch the instance (C1) in `ap-northeast-1`, Ubuntu LTS, 400 GB gp3, security group with **no inbound rule**. Attach an IAM role
   with nothing in it.
2. Install Docker, the compose plugin, git, python3, chrony, unattended-upgrades, Tailscale. `sudo tailscale up`; then confirm SSH
   works over the tailnet and remove any public SSH rule.
3. `chronyc tracking` shows a skew under 0.5 s (C11). Set unattended upgrades with `Automatic-Reboot "true"` and
   `Automatic-Reboot-Time "05:50"` (after the hourly pass and the :25 mainnet pass have finished: check against `total_s` in `state/fund/hl_tick.json` first; 13:50 in Bali, when the owner is awake; C13).
4. Users: the owner only; `getent group docker` lists nobody but root (E5).

## Phase B: build and run paper only (day 0-3)
5. PC: `git bundle create apex.bundle HEAD` on the reviewed, tagged commit. `scp apex.bundle <server>:` then on the server
   `git clone apex.bundle apex && mkdir -p apex/data`.
6. PC (internet): `python scripts/check_lock_wheels.py`: every pin has a manylinux x86_64 wheel (C3).
7. `echo "APEX_HOST_ID=tokyo-1" > deploy/.env`. Leave `APEX_HL_CORE_TESTNET`, `APEX_STACK_TESTNET`, testnet keys and
   `APEX_TICK_MESSAGES` unset (paper only; the PC is still primary).
8. `docker compose -f deploy/compose.yml config --quiet && docker compose -f deploy/compose.yml up -d --build`. Record the image digest (C3).
9. Copy the tape: PC `scp -r data/hl <server>:apex/data/` (or the cloud copy). Copy state per the README's tar line (it excludes
   launchers, ARMED, tokens). `tar -tzf state.tgz | findstr run.ps1` on the PC prints nothing.
10. 72 hours: `docker compose ps` all healthy (C5); every `state/fund/hl_tick.json` has `total_s` < 1,800 and a pass every hour (C6);
    `docker compose exec tick python -m apex.hl_status` clean. The server's ledger step reads "off: not the primary machine" (Y03).
11. Drills 1-4 of deploy/README (process killed, reboot, restore to scratch with ledger_verify PASS, mainnet service unarmed waits).
    Write the outputs in docs/CONTROL_ACCEPTANCE.md (C7).

## Phase C: alerts (day 3)
12. `APEX_ALERT_URL` and `APEX_HEARTBEAT_URL` in `deploy/.env`; `docker compose up -d`. Test D1, D2 (stop `tick` 2 h 15 min), D4.

## Phase D: handover of the testnet and the ledger (day 4)
13. PC: run `deploy\pc_handover.bat` (it takes the runners' lock, writes
    `state\HANDED_OVER.json`, disables the PC's keepalive, fund and recorder tasks and stops the loops).
14. PC: wait until `Test-Path state\fund\tick.lock` is False (the handover leaves a running fund pass to finish its hour, and that pass can still append a ledger line), then copy the ledger and the runners' state again now that nothing writes them: `tar -czf late.tgz state/ledger state/hl_core_exec state/fund`
    (exclusions as in step 9); on the server `docker compose down`, unpack over `state/`, then
    `docker run --rm -v $PWD/state:/app/state:ro apex-hl python -m apex.fund.ledger_verify state/ledger`: PASS, and "Newest line"
    equals the PC's (F1).
15. `deploy/.env`: `APEX_HL_CORE_TESTNET=1`, `APEX_STACK_TESTNET=stack_core`, the **testnet** wallet's address and key,
    `APEX_TICK_MESSAGES=1`. `docker compose up -d`. Within 2 hours: the ledger writes a line on the server; the testnet journal
    shows a pass; the app (profile `app`, over Tailscale, per README) shows the testnet account.
16. 14-day testnet rehearsal at the pilot's exact config (B9), with the drills: HALT (orders stop, limits still checked, quiet alert
    still armed for a dead loop), FLATTEN (book closes within 5 min; `flatten_incomplete` never left), a forced day-stop trip, `pkill`
    of the watch and the tick during a pass, a server reboot at 05:50.

## Phase E: before the key (go/no-go meeting)
17. Every row of sections A-H above is ticked with its evidence. Any open "blocks mainnet: yes" finding from any workstream's part file
    is either fixed and verified or waived in writing by the owner with the reason.
18. The cap decision (G1, G2): first step $5,000 (the code as it is). The raise to $25k and $100k-$205k are later code changes.

## Phase F: real money, first day (owner present, 2 hours around a full pass)
19. On Hyperliquid: approve a **new** API wallet named as the PC's (so the PC's is deregistered), longest validity, note its expiry
    (E4). Check the list shows one wallet (E1).
20. Owner's SSH session: create `/etc/apex/mainnet.env` (root, 600; README "The key"). Never in chat, the app, the repo or `deploy/.env`.
21. Server app, Go live: account address, API wallet address, save; check readiness. `sudo docker compose -f deploy/compose.yml
    --profile mainnet up -d mainnet`; the log says `mainnet start is waiting: mainnet is not armed`.
22. Dry run, approve shares, readiness all green including "No other machine's stops resting", "API wallet approved", clock fresh.
23. Arm in the server's app at about HH:10 so the first full pass (HH:25) is watched. Log: `armed on tokyo-1: starting the mainnet loop`.
24. Watch the first pass: orders in the journal match the dry run; `sent_cloids.jsonl` grows before each fill; stops rest on the
    account (`exch_stops` on); `alive.json` refreshes every 5 minutes.
25. Drill 5 with real money at $5k: `sudo pkill -9 -f "apex.live.mainnet --loop"`; the loop is back within seconds; Halt in the app:
    the loop's line reads halted and the next limit check still completes; lift it.
26. For the first week: the owner reads the 08:00 Bali summary, the reconcile line and `ledger_recon` daily; any foreign fill, failed
    order or HALT stops the ramp until explained.

## If anything goes wrong
- The server is unreachable while armed: on Hyperliquid's site (phone), close positions by hand; then deregister the API wallet
  before anything else is armed anywhere (deploy/README "If the server is lost while armed").
- A step result differs from this runbook: stop, disarm (it only removes risk), write what happened in docs/CONTROL_ACCEPTANCE.md.
