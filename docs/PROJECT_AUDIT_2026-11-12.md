# Current project audit and build priorities

As of 2026-11-12, around 05:00 UTC / 13:00 Singapore. This is the current
operational/build baseline; earlier dated plans remain historical evidence.
The goal is a practical research-to-execution system with reproducible evidence,
bounded authority and recoverable operations. More strategies do not resolve
missing evidence or operational controls.

## What was actually checked

| Area | Observation | Limit of the conclusion |
|---|---|---|
| Windows scheduling | Four APEX tasks exist. Fund, crypto-paper and keepalive last returned 0. Recorder task is running. | Recorder's last task result is nonzero despite a healthy current feed; task retry history needs reconciliation. No claim about a remote host. |
| Processes | Recorder, outcome trade feed, outcome book feed, testnet loop and fast watch are present, one each in this checkout. | Presence does not prove loaded code, future uptime or venue reconciliation. |
| Tape | Latest writes about 10 seconds old; latest closed hour 03:00 UTC validated gzip and CSV shape: BBO 261,326 rows; depth 1,207,360; context 8,083; trades 142,244. Each covers 137 markets; no malformed rows. | 1,619,013 rows checked, not the entire historical tape; quote correctness, depth completeness and every per-coin interval are not proven. |
| Ledger | Offline verifier passed 94 entries, all covered by verified timestamps, 93 priced intervals. | Bitcoin proofs and public prices/funding were not rechecked online. Funding/borrow remain modelled, not actual account cash flows. |
| Forward research | Most records have only a few scored days; 28-day looks are not reached. ORB begins 2026-11-13. | No new edge/promotion conclusion is justified by these observations. |
| Execution release | Testnet/watch source is newer than process start. New scheduled processes read current source. | Restart candidates, not proof of which code objects each long-lived process loaded. |

`reports/ops_latest.json` is the local machine-readable snapshot. Recreate it with
`python -m apex.ops_audit --out reports/ops_latest.json`. The audit has no order
or restart authority. `python -m apex.hl_status` and the Windows task inspection
are separate checks. `python -m apex.fund.ledger_verify` checks the offline ledger.

## Rule audit: findings and coverage

| Rule family | Enforcement/evidence | Finding and next action |
|---|---|---|
| Research approval before legacy live CLI | `apex/cli.py:cmd_live` | Fixed: empty/missing-alpha records and truthy strings/numbers could pass. Every enabled alpha now needs an explicit JSON boolean true, with malformed records refused before broker initialization. Remaining: bind approval to data, code, parameters, venue and age; a bare boolean is not attestation. |
| Risk input validity | `apex/desk/risk.py:review` | Fixed: reject NaN/infinite/negative limits, negative/nonfinite size scales, unknown nonfinite positions and future-dated data ages. Explicit flatten path remains separate. Tests previously used impossible future fixture dates; corrected their simulated clocks. |
| Spot before risk approval | `apex/live/hl_core_exec.py:cycle` | Fixed future-dated targets buying spot before rejection. Broader two-leg transaction recovery should be exercised with partial fills and crashes. |
| Venue boundary | strict origin/sandbox checks, legacy CLI checks | Hyperliquid desk is paper/testnet. Older MT5 and generic CCXT adapters also exist. Statements claiming no real-money code anywhere in the repo are inaccurate. Do not activate legacy routes from a general build request. |
| Risk caps, count caps and reductions | gate, Risk Officer, Executioner, fast watch | Slice reservations, malformed state, order preservation, failures and reductions tested. Threshold values are policy choices; passing tests does not establish optimal or sufficient risk limits. No registered thresholds tuned here. |
| Retries and execution ownership | deterministic IDs, owned-ID persistence, journal reconciliation | Tested local paths; do not blindly retry writes. Remaining: injected network ambiguity and process-kill drills against a disposable testnet environment. |
| Missing observations | ORB, funding-stop rules, tape/ledger checks | ORB defers incomplete exits/funding. Remaining: unify missing/stale/unavailable versus flat across all scoreboards; verify per-market event coverage and clock skew. |
| Holdouts and repeated selection | trial docs, frozen forward dates, outside review | Earlier research reused dates and selected winners; a new module name does not create a fresh holdout. Preserve failed books and count every experiment. No signal promotion from short live samples. |
| Paper/testnet parity and costs | scoreboard, execution audit and gap attribution | Real testnet slippage about 6.4 bp versus 2 bp paper assumption; residual is material. Do not quote testnet equity as strategy validation or retune costs silently. Separate actual fills, marks, funding, fees and modelled charges. |
| Capital authority | registry, fund allocator, stack runner configs | Multiple concepts of allocation coexist; registry FUNDED status automatically shares paper allocation equally. Consolidate approved allocation policy and trace each runner's authority before adding a funded part. |
| Persistence and single writer | tick locks, order counters, ORB journal, tape compactor | Many components have locks; ORB journal still assumes a single caller. Compactor lock is not shared with recorder. Add cross-process recovery tests before running overlapping jobs or compaction on potentially active days. |
| Promotion/go-live | forward dates, ledger rules, owner decision | Historical gate labels are not current approval. Legacy CLI's new validation is only one boundary. Keep a separate explicit release/venue/account authorization. |

This audit covers key enforcement paths and historical audit findings. It is not
an exhaustive proof that every module, rule or numerical assumption is correct.
No limits, funded allocations or registered research parameters were changed.

Fresh verification after the risk/promotion corrections: **1,582 tests passed
in 167.57 seconds**, with 111 dependency deprecation/future warnings. A separate
41-test run covers the final boundary additions, ops audit and tick integration;
these counts overlap. The live CLI happy path is exercised only through a mock
broker/runner, and the future-target regression proves it buys no spot. No live
orders or external broker calls were made by these tests.

## Ranked build backlog and acceptance checks

1. **Release and recovery control.** Confirm which code each active runner loads;
   apply scoped approved restarts between cycles; record source hashes and health
   afterward. Do a disposable restart/ambiguous-order drill. Acceptance: no
   duplicate orders, no lost state, no unprotected hedge, one active writer.
2. **Backups with a restore test.** Only some local book backups are evident;
   an off-machine backup and a full restoration were not established here.
   Define consistent snapshots of ledger/inputs, positions, IDs, registrations,
   raw data and configs; retain checksums and secret separation. Acceptance:
   restore to a different directory and reproduce ledger/state checks without
   connecting to a funded account. Choose destination/retention before uploading.
3. **Deployment parity and uptime.** Windows is running; Docker deployment is
   not proven. Its compose file omits the separate outcome loops and dedicated
   five-minute watch. Explicitly decide service topology; test missing-service
   alerts, reboot recovery, no overlapping PC/server writers, and real heartbeat
   delivery. Add psutil to the image's pinned dependencies (done); image build
   and restart are still unverified. Do not infer reliability from unit tests.
4. **Evidence and cost reconciliation.** Reconcile one frozen core and one frozen
   stack from unit positions and timestamped inputs through actual executable
   costs. Keep modelled accounting separate. Acceptance: explain residuals,
   classify missing coverage, retain snapshots, meet the existing 12/26-week
   promotion rules without selecting another winner mid-record.
5. **Point-in-time data and research manifest.** Version listings, growth-mode
   fees, unlock schedules, universes and trial definitions. Legacy reconstructed
   history must remain distinct from observations (current carry record has only
   one observed day versus 145 reconstructed days). Acceptance: every reported
   return names its provenance, decision timestamp and exact rule version.
6. **Capacity and portfolio stress.** Small-account granularity, partial fills,
   thin weekend books, correlated margin shocks, HYPE basis and venue outages.
   Acceptance: recorded executable depth at entry/exit, costs and concentration
   at the intended capital size; documented loss scenarios and recovery behavior.
7. **Simplify the operator view.** One inventory maps every collector/scorer/
   runner to its owner, cadence, heartbeat, state, startup command and approval.
   Separate historical plans from current status and remove unsupported return
   headlines. The ops audit is the first piece, not the whole control plane.
8. **New alphas last.** Existing ORB, timing, wallets/vaults and learner studies
   collect on their frozen clocks. Do not open locked holdouts to fill a build
   backlog. New research needs a hypothesis, cost model, trial count, checkpoint
   and explicit kill criterion before outcomes are read.

## Agent rules

All ten tips from the owner-linked prompting guide are mapped in
`PROMPT_GUIDE_COVERAGE.md`, including which settings belong in the client rather
than AGENTS.md. Cost/latency improvements need measured matched-task comparisons.
Do not respond to exhausted quotas with repeated delegation or to task ambiguity
with unrelated architectural expansion.
