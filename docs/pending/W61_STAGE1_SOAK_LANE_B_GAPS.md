# W61 A5 — Stage 1 soak: Lane B gaps (proposals only, nothing here is implemented)

Context: `apex/stage1_dry_run_soak.py` (Lane A) runs the 24h DISARMED soak today on top of the existing Lane B
supervisor and the bots' own status files (`docs/STAGE1_DRY_RUN_SOAK_RUNBOOK.md`). None of the items below blocks the soak;
each makes its evidence stronger. Every item touches Lane B paths (`deploy/fleet_supervisor.mjs`, the bot folders,
`mev_bot/` which is sealed) and needs a dedicated `lane-b` PR with owner sign-off; `mev_bot/` items also need the owner's
explicit consent to touch the sealed kit.

## G1 — Uniform cumulative `soakMetrics` block in every sleeve status (priority: high)

**Gap.** Each bot writes a different status shape. The soak can only read per-sample snapshots (verified explicit paths
for `univ4_fluid_bot`, `sol_jito_bot`, `stablecoin_depeg_bot`, `hypercore_evm_arb`, `keepers_evm`, `sui_mev_bot`; a
documented generic key scan elsewhere). The first four paths were checked against the bots' own `--sample` output; the
`keepers_evm` (`keepers.*.ready`) and `sui_mev_bot` (`profitable`) paths are read from source and unconfirmed until a
live soak shows them. Snapshot "opportunities" and "simulated profit" are not cumulative totals, and
`latency_p95` is `N/A` for sleeves that publish no latency field.

**Proposal.** Each runner adds, in the status file it already writes atomically, a block the soak already parses
(`SOAK_METRICS_SCHEMA` in `apex/stage1_dry_run_soak.py`; it is preferred automatically when present):

```json
"soakMetrics": {
  "schema": "apex.soak_metrics.v1",
  "cyclesTotal": 0,
  "opportunitiesSeenTotal": 0,
  "simulatedNetProfitUsdMicroTotal": 0,
  "rpcCallsTotal": 0,
  "rpcErrorsTotal": 0,
  "errorsTotal": 0,
  "scanLatencyMs": {"p50": 0, "p95": 0}
}
```

Integers only (USD micros, BigInt-safe as strings above 2^53 if needed), process-lifetime counters (the soak sums
positive deltas, so a restart resetting them is handled), `scanLatencyMs` over a rolling window of the last 512 scans from
`process.hrtime.bigint()`. Files: `sui_mev_bot/sui_keeper.mjs`, `keepers_evm/keeper_runner.mjs`,
`evm_hidden_edges_bot/hidden_edges_runner.mjs`, `univ4_fluid_bot/univ4_fluid_runner.mjs`,
`oracle_rebase_bot/oracle_rebase_runner.mjs`, `stablecoin_depeg_bot/depeg_runner.mjs`, `sol_jito_bot/sol_jito_runner.mjs`,
`meme_jito_bot/meme_jito_runner.mjs` (8 Lane B), `mev_bot/v3/v3_fast_keeper.mjs`, `mev_bot/v3/v3_felix_ws_keeper.mjs`,
`mev_bot/v3/atom_oev_solver.mjs` (sealed-adjacent, consent), and Lane A `pga_gas_optimizer/pga_runner.mjs`,
`hypercore_evm_arb/hypercore_arb_runner.mjs` (can go in a Lane A PR). The sealed v2.5 `mev_bot/hyperevm_ws_keeper.mjs`
already exposes `scans` / `latencySamplesMs` that the soak reads; leave it sealed.
Tests: each bot's `node --test` asserts the block exists in `--once` dry-run output, counters are non-negative integers and
monotonic across two cycles.

## G2 — `meme_jito_bot` has no wall-clock heartbeat (priority: medium)

**Gap.** Its runner rewrites `keeper_status.json` only when content changes and carries no clock stamp, so the supervisor
has no deadman for it (`statusFile: null`) and the soak can only gate `status_present`, not freshness. A hung event loop
would look like a quiet market for 24h.

**Proposal.** Write a separate `state/paper/meme_jito_bot/heartbeat.json` `{"heartbeat_ms": <pc ms>}` every 30 s from the
main loop (atomic write; no change to `keeper_status.json` semantics). Then in `deploy/fleet_supervisor.mjs` set the
meme spec `statusFile: "heartbeat.json"` (keep `gasStatusFile: "keeper_status.json"`), and in the soak catalog set
`heartbeat=True` with `status_file` unchanged plus a heartbeat path. Tests: supervisor deadman fires on a stale
`heartbeat.json`; meme runner writes it while idle.

## G3 — `mev_bot_atom` observes nothing while disarmed (priority: medium, sealed-adjacent → owner consent)

**Gap.** Disarmed, `mev_bot/v3/atom_oev_solver.mjs` writes `atom_status.json` and exits 0 (`IDLE_DISARMED`). A 24h soak
therefore proves only that it starts; it observes zero RedStone Atom auctions and computes zero would-be bids.

**Proposal.** An `--observe` loop mode, allowed only when `APEX_ATOM_OEV_LIVE_ARMED` is `"0"`, that subscribes read-only
to Atom auction announcements, computes the exact BigInt Nash bid it would place, and journals it to
`state/paper/mev_bot_atom/observe.jsonl` with no signer constructed at all. The supervisor spec would use
`runArgs: ["--observe"]` with `idleExitWhenDisarmed` kept for the default mode. Tests: `--observe` with an armed flag exits
2; no signing module is imported on the observe path (static check).

## G4 — v2.5 and v3 cannot be soaked in one supervisor window (priority: low — recommend no change)

**Gap.** `assertExclusiveBots` refuses `mev_bot` with `mev_bot_v3` in one instance, and the pid lock allows one supervisor
per `state/`. Covering all 14 sleeves takes two Tokyo windows (`tokyo-v25`, `tokyo-v3`).

**Recommendation.** Keep the rule (it protects the shared operator key once armed). The owner soaks the path they will arm;
`merge` reports per-path readiness. If a single window is ever required, the narrowest change is a supervisor flag
`--soak-disarmed` that waives `exclusiveWith` only when `APEX_FLEET_LIVE_ARMED` is not `"1"` and no bot has `allowLive`.

## G5 — Supervisor counters for soak evidence (priority: low) — IMPLEMENTED (W61 B10 PR2)

**Implemented.** Each entry of `bots` in `state/paper/fleet_supervisor_status.json` now also carries (supervisor-process
lifetime): `first_started_ms` (first successful spawn; `started_ms` keeps its meaning = current child),
`cumulative_uptime_ms` (completed child runtimes + the running child's age), `restarts_total` (`total_starts - 1`),
`last_exit_code` (`last_exit.code`, `null` before any exit or on a signal), `deadman_stops_total` (deadman-requested
stops, counted once per child). **What the soak reader should read:** `cumulative_uptime_ms` delta / window for uptime
instead of the sample ratio, `restarts_total` delta (or the existing `total_failures`) for the restart gate,
`deadman_stops_total` delta, `last_exit_code` for the report. `last_state_change_ms` from the proposal is not added.

Original proposal:

**Gap.** The supervisor status exposes `total_failures` and the current heartbeat but no cumulative uptime or deadman-kill
count, so the soak samples them every 30 s (sample-based uptime).

**Proposal.** Add per-bot `uptime_total_ms`, `deadman_kills_total` and `last_state_change_ms` to the status snapshot in
`deploy/fleet_supervisor.mjs`. The soak would then use them instead of sample ratios when present.

## Lane A follow-up found during this work (resolved by Wave 61 A9)

`deploy/env_templates/stage1_7_tokyo.env.example` paired `APEX_FLEET_PROFILE=tokyo-mev` with an `APEX_FLEET_ONLY` list that
included `sui_mev_bot`; the supervisor intersects them, so `sui_mev_bot` never ran with that template (verified with
`node deploy/fleet_supervisor.mjs --dry-run-plan`). Resolved in Lane A only, with no supervisor change: the template now uses
profile `tokyo` (or `tokyo-v3`) with an empty `APEX_FLEET_ONLY`, and `deploy/preflight_stage1_7_vps.mjs` rejects an ONLY bot
outside the profile (its profile mirror is pinned to the supervisor's `VPS_PROFILES` by the template tests).
