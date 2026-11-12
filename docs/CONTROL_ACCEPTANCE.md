# Control acceptance and evidence

This is the current completion checklist for the owner's request to prove and
repair controls. A test result proves the named behavior in its stated scope;
it does not prove every future venue/network/hardware event or a trading edge.

| Control | Status | Reproducible evidence |
|---|---|---|
| Selected critical-state backup and restoration | Passed locally | `apex.recovery` creates a verified bundle, restores exclusively to a new directory, and validates every restored byte. Initial real drill restored 1,686 files / 25,763,411 source bytes; restored 95-entry ledger passed its offline verifier. Final expanded bundle includes tests/deployment files too. |
| Backup consistency and portable containment | Passed adversarial fixtures | `tests/test_recovery.py`, `tests/test_recovery_adversarial.py`: source mutation with preserved Windows timestamps, junction escapes, case/ancestry secret exclusions, corrupt members, invalid paths, overwrite and publication faults. Second-pass hashes improve consistency detection; this is not an OS-wide atomic snapshot. |
| Order ownership and ambiguous replies | Passed mock-exchange faults | `tests/test_order_recovery_controls.py`: persist ID before acceptance, timeouts/partial fills/crashes, actual remainder planning, refusal of foreign holdings/open orders, snapshot account-read races, inclusive-time replay and equal-time distinct fills. |
| Snapshot ownership repair | Implemented, deployment pending | `save_owned` persists exactly the observation verified by `check_owned`, with accounted fill identities. Historical ambiguity/unknown fill identity or history coverage refuses instead of adopting an arbitrary account snapshot. No real order was sent for this validation. |
| ORB single writer and interrupted publication | Passed cross-process fixtures | `tests/test_orb_recovery.py`: OS lock excludes a second process, failed atomic publication preserves the earlier journal, torn legacy tails are preserved and refused. Existing research checkpoints/parameters unchanged. |
| Startup loaded-function evidence | Passed negative fixtures | `runtime_release.record` verifies source-defined function bytecode and stores required module hashes; malformed/empty/missing-module/PID-mismatched records fail audit validation. Function defaults, class data, globals, configs and later memory mutations are outside this function-code proof. |
| Startup record failures stop new loop work | Passed fixtures | `tests/test_runtime_controls.py` checks both loop entry points cannot call their trading/watch pass after release storage failure. |
| Windows child identity and key scoping | Passed mocked PowerShell fixture | Valid/invalid/missing identity records and ambient fake keys tested. Only watch/testnet children inherit the validated testnet identity, and public outcome feeds get no testnet key. Existing watch PID38788 was actually observed with all three testnet settings absent. |
| Checkout-specific process recognition | Implemented | Keepalive now checks candidate working directories and refuses duplicate launch when identity cannot be established. Audit also binds PIDs and proof paths to this checkout. |
| Server service parity | Configuration passed | Compose now includes recorder, hourly tick, five-minute watch and both outcome feeds. Tick owns hourly testnet work; a duplicate testnet loop is not added. `docker compose ... config --quiet` passed. |
| Container image/runtime proof | Blocked: engine stopped | Docker returned missing `dockerDesktopLinuxEngine` pipe. No image build, container start, stop or deployment occurred. Do not mark reboot/container recovery proven from YAML tests. |
| Active runner release proof | Passed scoped activation | Approved guarded restart at 2026-11-12 05:55 UTC: verified old PIDs, critical code against the final bundle and shared lock before stopping. New testnet PID27708 and watch PID13464 have matching required source records and no source drift. One instance each. |
| Testnet watch coverage after activation | Observed passing | Both new processes have the selected stack identity (presence checked without printing secrets). Watch heartbeat explicitly contains `stack_max/testnet`. New cycle at05:55:37 UTC checked/passed16 orders, reserved16 submissions, blocked none, and reported zero failed orders. Existing positions/limits were not reset by the restart. |
| Off-machine recovery | Pending destination | Local bundle is prepared, but no authorized bucket/drive/path was supplied. Never call a same-disk ZIP off-machine protection. No upload occurred. Exclusion rules are filename-based, not a secret-content scanner; review/encrypt before export. |
| Regression evidence | JUnit artifact | Latest full run is written to `reports/control_suite.xml`; record the latest counts in the handoff. Adversarial cases were first reproduced failing, then passed after root fixes. |
| Market-data and ledger health | Observed, time-bounded | `reports/ops_latest.json` and offline ledger verification. Not full historical correctness, independent online price validation, or proof of expected returns. |

## Operational boundaries and remaining proof

The restore selection covers named source/config/control/ledger directories. It
does not include raw tape, model weights, every research snapshot or credentials;
the manifest names what is present and excluded. Rebuild/fetch requirements must
be understood before running the restored system. No restored runner is started
by recovery commands. A local archive's own checksums detect damage but do not
authenticate it against an attacker who can rewrite the archive and manifest.

Legacy ownership snapshots lack accounted fill identities. Matched legacy state
can be migrated using observed owned fills; an unexplained mismatch remains a
refusal for review. Current fill-history pagination is not implemented: a full
2,000-row response is treated as incomplete coverage and refused. Cash transfers,
funding and fees need their own equity reconciliation and are not position IDs.

Running services still rely on the PC staying awake and healthy. Historical
shutdown/native-crash reports are reasons for host diagnostics, not proof that a
CPU fault was established or fixed. Docker validation, off-machine restoration,
real alert delivery and hardware/reboot drills remain distinct acceptance checks.
Frozen research dates and the 12/26-week evidence requirements cannot be shortened
by spending more agent tokens.

Latest direct verification: **1,649 full-suite tests passed in 169.19 seconds**
(111 dependency warnings), followed by a **71-case adversarial control pass**
covering the completed agent findings and final root changes. Counts overlap.
The evidence XML files are `reports/control_suite.xml` and
`reports/control_adversarial.xml`. Windows junction escapes, timestamp-preserving
source rewrites, empty/malformed release records and owned-fill replay races were
all reproduced failing before their repairs.

Final expanded recovery drill: `reports/recovery_controls_final_20261112.zip`
contains **1,799 files / 26,712,589 uncompressed bytes**. Restored to
`reports/recovery_controls_final_drill`; the restored 95-entry ledger passed its
offline verifier. Newest captured hash:
`2d3d7407caf10a8b56b174787a045db5605bc3c5c779d1069ff85fdafb86fd95`.
This captures the named snapshot; later documentation/activation evidence is
kept separately and does not rewrite that archive.

## Commands

```powershell
python -m apex.recovery create --out reports/recovery_NEW_NAME.zip
python -m apex.recovery verify reports/recovery_NEW_NAME.zip
python -m apex.recovery restore reports/recovery_NEW_NAME.zip reports/NEW_RESTORE_DIRECTORY
python -m apex.fund.ledger_verify reports/NEW_RESTORE_DIRECTORY/state/ledger
python -m apex.ops_audit --check --out reports/ops_latest.json
python -m pytest -q --junitxml=reports/control_suite.xml
docker compose -f deploy/compose.yml config --quiet
```

See `PROJECT_AUDIT_2026-11-12.md` for the remaining research, provenance, cost,
capacity and allocation backlog. The agent reviews are in `RECOVERY_REVIEW.md`,
`ORDER_RECOVERY_REVIEW.md` and `RUNTIME_REVIEW.md`.
