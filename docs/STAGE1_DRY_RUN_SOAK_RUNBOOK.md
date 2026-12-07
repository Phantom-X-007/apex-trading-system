# Stage 1 — 24h DISARMED dry-run soak runbook (Wave 61 A5)

The soak is the last gate before the owner arms any Stage 1 sleeve (`docs/APEX_WAVE59_FULL_APP_STATUS.md`, Owner-Only
Deployment & Arming Checklist, step 2: "Complete 24h disarmed soak -> deploy contracts -> delete deployer key -> arm").
It needs **no keys, no gas and no contract deployment**: every sleeve runs in its own dry-run mode, the supervisor forces
every arming key to `0`, and the soak tool refuses to start (or aborts) if anything is armed.

Tool: `python3 -m apex.stage1_dry_run_soak` (Lane A, `apex/stage1_dry_run_soak.py`, stdlib only). It reuses:

| Piece | Role in the soak |
|---|---|
| `deploy/fleet_supervisor.mjs` (Lane B) | runs the sleeves (`--run --profile …`), forces `*_ARMED=0`, isolates secrets, writes `state/paper/fleet_supervisor_status.json`; `--dry-run-plan` is the coverage check |
| `deploy/preflight_stage1_7_vps.mjs` | host preflight (Node pin, launch lock, env template, region rules, clock) — run it first |
| `deploy/soak_all_bots.mjs` | static/test/read-only RPC readiness of the ten standalone bots — run it first with `--live-rpc` |
| `apex/mev_ops_telemetry.py` | deep 6-gate verifier for the sealed `mev_bot` directory (optional, after a v2.5 soak) |

## 1. What is still missing before the soak can run (as of 2026-12-04)

| # | Item | Owner? | Status |
|---|---|---|---|
| 1 | Tokyo VPS (`ap-northeast-1`) and an EU/US VPS (Frankfurt / Amsterdam / NY) provisioned, tailnet SSH, repo checked out at `/home/apex/apex-trading-system` (`deploy/stage1_7_vps_bootstrap.sh`, `mev_bot/setup_tokyo_vps.sh`) | **Owner** | not done |
| 2 | Paid read-only RPC endpoints (table in §3) in `/etc/apex/mev-fleet.env` (`chmod 600`, root-owned). Public endpoints work for a smoke test but will fail the `rpc_errors` gate under rate limits | **Owner** | not done |
| 3 | `npm --prefix mev_bot ci --omit=dev` on Tokyo (or the Docker `fleet` image) — the `mev_bot*` sleeves cannot start without `ethers`; the soak preflight refuses without it | Owner command | not done |
| 4 | `npm --prefix mev_bot run compile && node mev_bot/verify_launch_lock.mjs --require-artifact` (18/18 lock + bytecode) | Owner command | not done (WARN in preflight; FAIL with `--require-build`) |
| 5 | `cargo build --release --locked --manifest-path rust/apex-napi/Cargo.toml` (otherwise the exact JS twins serve) | Owner command | not done (WARN; FAIL with `--require-build`) |
| 6 | Gas floats | — | **not needed for the soak** (disarmed: the supervisor's gas watchdog reports `UNREPORTED_PAPER`, never halts). Fund them after the soak, before arming |
| 7 | The soak orchestrator, monitor, durable report and per-sleeve verdicts | Lane A | **built here** |
| 8 | Uniform cumulative per-bot soak counters, a heartbeat for `meme_jito_bot`, supervisor running totals, an observe mode for `mev_bot_atom` | Lane B | counters + meme heartbeat shipped (W61 B10 #534); supervisor `cumulative_uptime_ms` / `restarts_total` / `deadman_stops_total` read when present (#536), else the soak falls back to sample states / failures; atom observe mode still proposed in `docs/pending/W61_STAGE1_SOAK_LANE_B_GAPS.md` |

Fixed trap (Wave 61 A9): `deploy/env_templates/stage1_7_tokyo.env.example` used to set `APEX_FLEET_PROFILE=tokyo-mev`
**and** an `APEX_FLEET_ONLY` list naming `sui_mev_bot`. The supervisor intersects the two, so `sui_mev_bot` silently never
ran and the v3 sleeves could never be selected. The template now sets `APEX_FLEET_PROFILE=tokyo` (9 sleeves, v2.5 path;
switch to `tokyo-v3` for the 11-sleeve v3 path) with an empty `APEX_FLEET_ONLY`, and `deploy/preflight_stage1_7_vps.mjs`
fails a template (and warns on a shell) whose `APEX_FLEET_ONLY` names a bot outside its profile. The soak tool still removes
`APEX_FLEET_ONLY` / `APEX_FLEET_PROFILE` from the supervisor's environment and passes `--profile` explicitly.

## 2. Plans: which sleeves soak where

The supervisor never runs the sealed v2.5 `mev_bot` and `mev_bot_v3` in one instance (`exclusiveWith`), so the 14 sleeves
are three plans. Soak the Tokyo plan for the path you intend to arm; soak both to cover all 14.

| Plan | Host | Supervisor profile | Sleeves |
|---|---|---|---|
| `tokyo-v3` | Tokyo | `tokyo-v3` | `mev_bot_v3`, `mev_bot_felix_v3` (doc: `mev_bot_v3_felix`), `mev_bot_atom`, `sui_mev_bot`, `keepers_evm`, `evm_hidden_edges_bot`, `univ4_fluid_bot`, `oracle_rebase_bot`, `pga_gas_optimizer`, `stablecoin_depeg_bot`, `hypercore_evm_arb` |
| `tokyo-v25` | Tokyo | `tokyo` | `mev_bot` + the same 8 shared Tokyo sleeves |
| `eu-solana` | Frankfurt / Amsterdam / NY | `solana` | `sol_jito_bot`, `meme_jito_bot` |

Arming paths in the merged matrix: `v3_path` = `tokyo-v3` + `eu-solana` (13 sleeves); `v25_path` = `tokyo-v25` +
`eu-solana` (11 sleeves).

## 3. Read-only RPC providers per sleeve (put URLs in `/etc/apex/mev-fleet.env`, never in the repo)

| Sleeve(s) | Variables | Provider examples (read-only HTTP + WS) |
|---|---|---|
| `mev_bot`, `mev_bot_v3`, `mev_bot_felix_v3`, `mev_bot_atom`, `hypercore_evm_arb`, `pga_gas_optimizer` (999) | `APEX_HYPEREVM_RPC_URLS`, `APEX_HYPEREVM_WS_URL`, `APEX_HYPEREVM_INDEX_RPC_URL` (separate index node), `HYPERCORE_ARB_RPC_URLS`, `PGA_RPC_URLS_999`, `PGA_WS_URLS_999` | private HyperEVM node in Tokyo (QuickNode / Alchemy / dRPC HyperEVM); `https://rpc.hyperliquid.xyz/evm` only as a fallback |
| `keepers_evm` | `KEEPER_ETH_RPC_URLS`, `KEEPER_BASE_RPC_URLS` | Alchemy / QuickNode / Infura Ethereum + Base |
| `evm_hidden_edges_bot`, `univ4_fluid_bot`, `oracle_rebase_bot`, `stablecoin_depeg_bot`, `pga_gas_optimizer` (1, 8453) | `HIDDEN_EDGES_RPC_URLS` (+ `FIREPIT_/MORPHO_/EULER_RPC_URLS`), `UNIV4_FLUID_RPC_URLS`, `ORACLE_REBASE_RPC_URLS`, `STABLE_DEPEG_RPC_URLS`, `PGA_RPC_URLS_1`, `PGA_RPC_URLS_8453` | same Ethereum / Base providers (one key per host is fine for read-only) |
| `sui_mev_bot` | `APEX_SUI_RPC_URL` (GraphQL), `APEX_SUI_GRPC_URL` | Sui GraphQL `https://graphql.mainnet.sui.io/graphql` + a paid gRPC endpoint |
| `sol_jito_bot`, `meme_jito_bot` | `SOL_RPC_PRIMARY_URL`, `SOL_RPC_FALLBACK_URL`, `MEME_JITO_RPC_URLS`, `JITO_BLOCK_ENGINE_URL` | Helius / Triton in the same EU/US metro; Jito block engine Frankfurt / Amsterdam / NY |

The env file for the soak holds **RPC URLs and addresses only**. Do not put any private key, keypair path, mnemonic or
Telegram token in it yet; the soak tool strips every secret-named variable from the supervisor's environment anyway and
lists the names it withheld in `meta.json`. A key-file variable (`*_KEY_FILE`, `*_KEYFILE`, `*_KEYPAIR_PATH`,
`*_KEY_PATH`, `*_KEYSTORE`) that names an existing file **refuses the run** (W65): checked by variable name and file
existence only, the file is never opened and its path and contents are never printed.

Under Docker Compose `--profile fleet`, the RPC URLs and the cold-treasury / executor addresses must be in `deploy/.env`,
not `/etc/apex/mev-fleet.env`, because compose `environment:` overrides that file even when a value is empty; systemd
deployments read `/etc/apex/mev-fleet.env` directly and are unaffected.

## 4. Owner commands (Tokyo; repeat with `--plan eu-solana` on the EU/US host)

```bash
ssh apex@tokyo-1                                   # tailnet only
cd /home/apex/apex-trading-system && git pull --ff-only

# 0. builds (once per checkout)
npm --prefix mev_bot ci --omit=dev
npm --prefix mev_bot run compile && node mev_bot/verify_launch_lock.mjs --require-artifact
cargo build --release --locked --manifest-path rust/apex-napi/Cargo.toml

# 1. host + bot readiness (read-only)
node deploy/preflight_stage1_7_vps.mjs --host tokyo
set -a; . /etc/apex/mev-fleet.env; set +a           # RPC URLs only, every *_ARMED=0
node deploy/soak_all_bots.mjs --run-tests --live-rpc
python3 -m apex.stage1_dry_run_soak preflight --plan tokyo-v3 --require-build

# 2. the systemd fleet must not run a second supervisor on the same state/ (lock): stop it for the soak
sudo systemctl stop apex-mev-fleet

# 3. the 24h soak (survives SSH drops inside tmux; Ctrl-C ends early with INCOMPLETE)
tmux new -s soak
# W62 D3: run this from a checkout used only for soaking (the mev_bot sleeves write <root>/state/paper/<id>):
#   touch state/paper/SOAK_ROOT   (never in the go-live checkout)
python3 -m apex.stage1_dry_run_soak run --plan tokyo-v3 --require-build --state-root state/paper   # 86400 s, every 30 s
#   run dir: state/soak/stage1/tokyo-v3_<UTC>/  (samples.jsonl, report.json, report.md, supervisor.log)

# if the soak process itself dies (reboot, OOM): continue the same window
python3 -m apex.stage1_dry_run_soak run --plan tokyo-v3 --resume state/soak/stage1/tokyo-v3_<UTC>

# 4. read the verdict, then merge hosts into the 14-sleeve matrix
python3 -m apex.stage1_dry_run_soak evaluate state/soak/stage1/tokyo-v3_<UTC>
python3 -m apex.stage1_dry_run_soak merge state/soak/stage1/*/report.json <eu report.json> --out state/soak/stage1/matrix.json

# optional deep check of the sealed v2.5 kit after a tokyo-v25 soak
python3 -m apex.mev_ops_telemetry --mev-dir state/paper/mev_bot --out state/soak/stage1/mev_ops_telemetry.json
```

Attach instead of stopping the service (systemd or Docker `fleet-supervisor` already running with the right profile and
**no** `APEX_FLEET_ONLY` override): `python3 -m apex.stage1_dry_run_soak run --plan tokyo-v3 --attach`. In attach mode the
tool cannot strip secrets from the service's environment; it still checks DISARMED on every sample.

Self-test of the harness without any network or bot (what the PR ran):
`python -m apex.stage1_dry_run_soak run --plan tokyo-v3 --fake-fleet --duration-s 120 --interval-s 5`. Only a fake fleet
may scale the thresholds to `--duration-s`; its report carries `fake_fleet: true`,
`soak_evidence: HARNESS_SELF_TEST_NOT_A_SOAK`, `counts_as_soak: false` and a "HARNESS SELF-TEST — NOT A SOAK" banner, and
never counts in `merge`.

**Only a full 24h window is a soak (W65, audit R-004).** A real or attach run is always judged against the full
`Thresholds()` (`min_duration_s` 86 400), whatever `--duration-s` says, in `run` and in `evaluate`. `--duration-s 3300`
still works for a rehearsal but reads `INCOMPLETE` (exit 1, `soak_evidence: SHORT_WINDOW_NOT_A_SOAK`, "NOT A SOAK"
banner), never `PASS`. `merge` treats any sleeve whose report window is under 86 400 s as not soaked (`soaked: false`,
listed in `blocking_sleeves`), whatever verdict that report carries.

## 5. DISARMED contract (refusal = exit 2, nothing started)

- any environment variable `*_ARMED`, `*_ALLOW_LIVE`, `*_OPT_IN`, or one of the listed gates the pattern misses
  (`APEX_O4_ALERT_WRITER_ARM`, `APEX_LIVE_CONFIRM`, ...; `ARM_ENV_EXPLICIT`) other than empty or `0`, or `APEX_MAINNET_MODE`
  set to any `LIVE*` value (names reported, never values; W62 D3);
- a state root that is the checkout's real `state/paper` without a `SOAK_ROOT` marker in it (W62 D3). The soak's own state
  root is `--state-root`, by default `state/soak/stage1/paper_state`, so a breaker or HALT latched in the soak never carries
  into go-live. Until the supervisor takes `--state-root` (Lane B proposal, `docs/pending/W62_OPS_LANE_B_FOLLOWUPS.md`) a
  real (non-attach) run needs a dedicated soak checkout: `touch state/paper/SOAK_ROOT` there and pass
  `--state-root state/paper`. The mev_bot family always needs that, because its sealed code fixes `state/paper/<id>`;
- a run folder (`--run-dir` / `--resume`) inside the checkout's go-live state (`state/paper`, `state/mainnet`,
  `state/testnet`), refused before anything is written, and a state root inside `state/mainnet` or `state/testnet` (W65,
  audit N-005); the default run folder `state/soak/stage1/<plan>_<UTC>` is outside them;
- a key-file variable that names an existing file (`KEY_FILE_PRESENT:<NAME>`, name only; W65, audit N-004 / section 3);
- a host lease (`fleet_owner.json`, #577) in the state root held by another fleet host id, an unreadable lease, or a
  generic / empty host id (the supervisor would exit 2 mid-soak); a go-live `state/paper` lease of another host is a WARN;
- any `ARMED` / `*_ARMED` latch file under `state/` (`state/mainnet/ARMED`, `state/carry/ARMED`, …);
- `GLOBAL_HALT` or a plan sleeve's `HALT` file present in the state root;
- the supervisor's `--dry-run-plan` missing / disabling a plan sleeve, enabling an extra one, or reporting
  `fleet_live_armed` / a bot `live_armed_effective` / `allow_live`;
- less than 1 GiB free disk; Node < 22; missing supervisor entry; missing `mev_bot/node_modules` (Tokyo plans);
  with `--require-build` also a missing contract artifact or `apex-napi` addon.

Mid-soak, any sample that shows the supervisor `fleet_live_armed`, a bot `live_armed_effective = "1"`, a sleeve status with
`liveArmed: true`, or a new ARMED latch file **aborts the soak, stops the supervisor and fails the run**.

## 6. Pass/fail thresholds (per sleeve, 24h window; `report.json → thresholds`)

| Gate | PASS | WARN | FAIL |
|---|---|---|---|
| `disarmed_invariant` | 0 breaches | — | any breach |
| `duration` | window ≥ 86 400 s (never scaled for a real or attach run) | — | shorter → `INCOMPLETE` |
| `uptime` | supervisor `cumulative_uptime_ms` increase ≥ 98 % of the sampled window (restart-aware); without that field (or for the idle atom): state `RUNNING` (atom: `IDLE_DISARMED`) in ≥ 98 % of samples | — | < 98 % |
| `no_quarantine_or_halt` | never `QUARANTINED` / `BOT_HALTED` / `GLOBAL_HALTED` / `NOT_DEPLOYED` | — | any |
| `restarts` | ≤ 6 per 24 h: supervisor `restarts_total` increase (any restart: crash, clean exit, deadman); without that field, `total_failures` increase | — | more |
| `deadman_stops` | supervisor `deadman_stops_total` increase = 0 | > 0 (a hung loop was killed; also counted in `restarts`) | — ; `N/A` without the field |
| `status_fresh` (heartbeat sleeves) | status younger than 180 s in ≥ 98 % of samples | — | < 98 % |
| `progress` (heartbeat sleeves) | ≥ 4 distinct status contents per hour | — | fewer |
| `status_present` (`meme_jito_bot`, `mev_bot_atom`) | status readable at least once | — | never |
| `loop_heartbeat` (`meme_jito_bot`) | `now − heartbeat_ms` ≤ 45 s (3 × the 15 s heartbeat cadence) in ≥ 98 % of samples, judged on the soak host's clock | no `heartbeat_ms` at all (pre-B10 build: liveness unproven) | < 98 % |
| `rpc_errors` | ≤ 1 % of readable samples carry an RPC / scanner error | ≤ 5 % | > 5 % |
| `latency_p95` | ≤ ceiling (mev_bot / v3 / felix 850 ms, sol / meme 1 000 ms, pga / hypercore 2 000 ms, sui / atom 1 500 ms, EVM scanners 3 000 ms) | ≤ 1.5 × ceiling | above; `N/A` when the sleeve publishes no latency |
| `opportunity_visibility` | > 0 opportunities seen | 0 (quiet market or missing telemetry) | — |
| `accepted_plans` (W65, audit R-117) | > 0 plans accepted by the bot's own pre-send gate (`acceptedCount`, summed over samples) | 0 evaluated and 0 opportunities (quiet market or dead scanner), or no `evaluatedCount` / `plannedCount` / `acceptedCount` in the status (`ACCEPTED_PLANS_UNMEASURED`) | candidates evaluated or opportunities seen, but 0 accepted (`ZERO_ACCEPTED_PLANS`: armed, the bot would never send) |
| `sim_net_profit` (W65) | simulated net (cumulative `soakMetrics` total, else peak snapshot) ≥ 0 | < 0 (`NEGATIVE_SIMULATED_NET_PROFIT`) | — ; `N/A` when the sleeve publishes no profit |
| `monitor_coverage` | samples × interval ≥ 95 % of the window | below | — |

Plan gates: supervisor status fresh (≤ 60 s) in ≥ 98 % of samples, `GLOBAL_HALT` never, fleet disarmed throughout.
Verdicts: sleeve `PASS` / `PASS_WITH_WARNINGS` / `FAIL` / `INCOMPLETE` / `NOT_SOAKED`; the run is `FAIL` if any gate fails.
Zero opportunities seen and negative simulated net profit are WARNs: they can never read a clean `PASS`, and the owner
sees them as `PASS_WITH_WARNINGS`; the economic go / no-go per bot stays the owner's review (the soak is the operations gate).
Each report carries `soak_evidence` (`FULL_24H_WINDOW` / `SHORT_WINDOW_NOT_A_SOAK` / `HARNESS_SELF_TEST_NOT_A_SOAK`) and
`counts_as_soak` (true only for a full window with a `PASS` / `PASS_WITH_WARNINGS` verdict).

Metrics reported per sleeve: candidates evaluated and plans accepted by the bot's pre-send gate (per-cycle counts summed
over the samples, so a sampled count, not a window total; `candidates_evaluated_sampled`, `plans_accepted_sampled`,
`candidate_samples`), opportunities (peak and mean per-sample snapshot, samples with ≥ 1), simulated net profit in
USD (peak / mean snapshot), latency p50 / p95, restarts (+ source), deadman stops, last exit code, uptime source, last
redacted error, and the metric source (`explicit` verified status paths, `generic` documented key scan, or the cumulative
`soakMetrics` block). Snapshot values are views of each bot's own status file. When a bot publishes `soakMetrics`
(`apex.soak_metrics.v1` or `v2`), `cumulative_delta` is the increase of its running totals over the window; a bot restart
(new `sinceMs`, or a monotone counter dropping) is detected and the post-restart counts are kept (`bot_counter_restarts`).

**Simulated profit is an upper bound, never realised PnL.** It is each bot's own per-cycle simulation, peaked or summed
over the window (a setup visible for N cycles counts N times), with no competition, inclusion, fill or latency loss
modelled. The report marks it `≤` and carries `sim_profit_note`.

**`meme_jito_bot` liveness.** The bot's main loop stamps `heartbeat_ms` (its last iteration, PC ms) into
`keeper_status.json` every 15 s. The soak computes `now − heartbeat_ms` itself and never reads a persisted `loop.alive`
flag (W61 B10 v1 wrote it as always `true`; `apex.loop_heartbeat.v2` drops it).

## 7. After a PASS (owner only, unchanged)

A PASS is evidence for the owner's arming review, never an arming action. Continue with the Wave 59 checklist: fund hot
operator gas above the floors, deploy the executor(s), delete the deployer key, opt in `allowLive: true` per bot in the
supervisor config, flip the selected `*_LIVE_ARMED=1` and `APEX_FLEET_LIVE_ARMED=1`. Never arm v2.5 and v3 on one key.
An armed start also needs (#645, both exit 2 otherwise) an explicit `APEX_FLEET_HOST_ID` that is not the machine hostname
(the `host-id.conf` drop-in from `deploy/systemd/apex-mev-fleet.service.d/host-id.conf.example`; a lease written under the
hostname is deleted once after the old supervisor stops), and one key file and one `<PREFIX>_EXECUTOR_V3_ADDRESS_<chainId>`
per armed bot per chain, or the start refuses with `SIGNER_COLLISION`. See `deploy/README.md`, "The fleet host lease".
