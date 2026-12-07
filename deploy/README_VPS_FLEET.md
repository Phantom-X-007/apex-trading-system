# VPS fleet supervisor (Wave 21-E, extended in Wave 26-C; Solana speed stack documented from Wave 27)

`deploy/fleet_supervisor.mjs` keeps the **eleven** zero-capital bots alive on a Linux VPS and gives you one emergency stop. It is dependency-free Node (22), spawns only the repository's own bot entry points, and never signs or holds a key. Everything runs **disarmed**: it forces every `*_ARMED` key in each bot's environment to `"0"`.

`deploy/soak_all_bots.mjs` (see [Readiness soak harness](#readiness-soak-harness-deploysoak_all_botsmjs)) is the pre-flight check: it proves the ten standalone Lane A bots still ship disarmed, secret-free and green, and can probe your read-only RPC endpoints, before you start the supervisor.

## Lean-Pro (`$300–$1,000/mo`) Phased Go-Live & Environment Template

For the complete 4-phase Lean-Pro shopping list, budget envelope, 18-switch `oms_switches.py` Lane B gate, and Telegram `/halt all` drill, start with **`docs/LEAN_PRO_GOLIVE_RUNBOOK.md`**:

- **Unified zero-secret env template:** `deploy/.env.example` — covers Tokyo VPS Phases 1–3 (`$300–$500/mo`) and optional EU/US Solana Phase 4 (`+$350–$600/mo`, gated strictly behind 30-minute live-shadow `GO`), with every `*_LIVE_ARMED=0` / `*_ARMED=0` by default. Copy locally with `install -m 600 deploy/.env.example deploy/.env` and never commit it; keep mainnet Hyperliquid API keys strictly out of `deploy/.env` in root-owned `chmod 600 /etc/apex/mainnet.env`.
- **Phased preflight manifest (read-only):** `node deploy/tomorrow_golive_launch.mjs --dry-run-manifest [--host tokyo|eu-us|all] [--phase 1|2|3|4|all] [--json]` — checks the 18/18 `mev_bot/launch_lock.json`, supervisor parity, `deploy/.env.example` + all 11 bot `env.example` zero-arm invariants, Telegram `/halt all` wiring, and Phase 1–4 rollout commands without printing any env values.
- **Phase 2 intraday same-day carry writer (Pure Lane A):** `python scripts/write_hl_sameday_targets.py --dry-run --offline-fixture --verify-causal` (or omit `--dry-run` / `--offline-fixture` on the Tokyo VPS once local caches and `data/venues/funding/hyperliquid` recordings are populated) atomically writes `state/fund/hl_shadow/hl_core_sameday_targets.json` for `apex/live/mainnet.py`'s opt-in `carry_sameday` switch (which remains `false` in `state/mainnet/config.json` until the Phase-A coverage gate reads `READY_FOR_OWNER_LIVE_SWITCH` and the owner explicitly flips it).

## The eleven bots and their hosts

| Bot id | Entry point | Host | Arming key (forced `0`) | Deadman file |
| --- | --- | --- | --- | --- |
| `mev_bot` | `mev_bot/hyperevm_ws_keeper.mjs` (sealed launch kit) | Tokyo | `APEX_MEV_LIVE_ARMED` | `keeper_status.json` |
| `pga_gas_optimizer` | `pga_gas_optimizer/pga_runner.mjs` | Tokyo | `PGA_LIVE_ARMED` | `fee_advisory.json` |
| `hypercore_evm_arb` | `hypercore_evm_arb/hypercore_arb_runner.mjs` | Tokyo | `HYPERCORE_ARB_LIVE_ARMED` | `keeper_status.json` |
| `sui_mev_bot` | `sui_mev_bot/sui_keeper.mjs` | Tokyo | `SUI_MEV_LIVE_ARMED` | `keeper_status.json` |
| `keepers_evm` | `keepers_evm/keeper_runner.mjs` | Tokyo | `KEEPER_LIVE_ARMED` | `keeper_status.json` |
| `evm_hidden_edges_bot` | `evm_hidden_edges_bot/hidden_edges_runner.mjs` | Tokyo | `HIDDEN_EDGES_LIVE_ARMED` | `keeper_status.json` |
| `univ4_fluid_bot` | `univ4_fluid_bot/univ4_fluid_runner.mjs` | Tokyo | `UNIV4_FLUID_LIVE_ARMED` | `keeper_status.json` |
| `oracle_rebase_bot` | `oracle_rebase_bot/oracle_rebase_runner.mjs` | Tokyo | `ORACLE_REBASE_LIVE_ARMED` | `keeper_status.json` |
| `stablecoin_depeg_bot` | `stablecoin_depeg_bot/depeg_runner.mjs` | Tokyo | `STABLE_DEPEG_LIVE_ARMED` | `keeper_status.json` |
| `sol_jito_bot` | `sol_jito_bot/sol_jito_runner.mjs` | Frankfurt / Amsterdam / New York | `SOL_JITO_LIVE_ARMED` | `keeper_status.json` |
| `meme_jito_bot` | `meme_jito_bot/meme_jito_runner.mjs` | Frankfurt / Amsterdam / New York | `MEME_JITO_LIVE_ARMED` | none (see below) |

- **Tokyo VPS (9 bots):** `mev_bot`, `pga_gas_optimizer`, `hypercore_evm_arb`, `sui_mev_bot`, `keepers_evm`, `evm_hidden_edges_bot`, `univ4_fluid_bot`, `oracle_rebase_bot`, `stablecoin_depeg_bot`.
- **Frankfurt / Amsterdam / New York VPS (2 bots):** `sol_jito_bot`, `meme_jito_bot`.

Each runner runs as `node <bot>/<runner>.mjs --poll-ms ...` under `--run` and with `--once` under `--once`. `node deploy/fleet_supervisor.mjs --dry-run-plan` prints the exact table for your checkout and writes nothing.

Notes on the three bots that are easy to get wrong:

- `hypercore_evm_arb` is built and merged (it is no longer "not yet built"). It is a read-only HyperCore precompile and cross-pool lag-arb radar for HyperEVM (chain 999) and belongs on the **Tokyo** host. It exits `2` before any I/O if `HYPERCORE_ARB_LIVE_ARMED` is anything but `0`. Its design is in `hypercore_evm_arb/README_HYPERCORE_ARB.md`.
- `meme_jito_bot` is shadow-only (`liveOrderCapable: false`) and belongs on the **Solana** host with `sol_jito_bot`. It exits `2` for any non-`0` `MEME_JITO_LIVE_ARMED`. **It has no deadman on purpose:** its runner only rewrites `keeper_status.json` when the status content changes and the file carries no clock stamp, so an idle, healthy bot has an old file, and a file-age deadman would kill and eventually quarantine it. It is still stopped by `GLOBAL_HALT` and by its own `HALT` file.
- `sol_jito_bot` is dry-run only: `sendBundle` is hard-blocked and any non-zero `SOL_JITO_LIVE_ARMED` makes it exit before any I/O.

## Where to run it

- **Tokyo VPS** for Hyperliquid and HyperEVM, the latency-sensitive venues (Hyperliquid's validators sit in AWS `ap-northeast-1`, see `docs/ARCHITECTURE_REVIEW.md`). The Sui and EVM sleeves share this host, as in `docs/ZERO_CAPITAL_FLEET_RUNBOOK.md` weeks 2-3. Bootstrap it with `mev_bot/setup_tokyo_vps.sh`.
- **Frankfurt, Amsterdam or New York VPS** for the Solana speed stack (`sol_jito_bot`, `meme_jito_bot`): close to Jito and the leaders, and explicitly **not Tokyo** for these desks. The region plan is in `docs/APEX_MASTER_STRATEGY.md` (tracked on `feat/agent-desk`): the Desk Map in section 9 and the Solana desk's server row ("Frankfurt, Amsterdam or NY. Not Tokyo for this desk"). Still measure round-trip time to your Solana RPC and the Jito Block Engine from each candidate before paying for a host.

One checkout per host; choose that host's bots with `APEX_FLEET_ONLY` (or `--only a,b`):

```bash
# Tokyo (9 bots)
sudo systemctl edit apex-mev-fleet      # add: [Service]  Environment=APEX_FLEET_ONLY=mev_bot,pga_gas_optimizer,hypercore_evm_arb,sui_mev_bot,keepers_evm,evm_hidden_edges_bot,univ4_fluid_bot,oracle_rebase_bot,stablecoin_depeg_bot
# Frankfurt / Amsterdam / New York (2 bots)
sudo systemctl edit apex-mev-fleet      # add: [Service]  Environment=APEX_FLEET_ONLY=sol_jito_bot,meme_jito_bot
```

## Install (systemd)

1. Bootstrap the host as in `mev_bot/README_DEPLOY.md` (tailnet SSH only, non-root `apex` user, pinned Node). Check out the repository to `/home/apex/apex-trading-system`; if yours lives elsewhere, set `WorkingDirectory` and `ReadWritePaths` in a drop-in.
2. Tokyo only: `npm --prefix mev_bot ci --omit=dev` (or `npm --prefix mev_bot ci` if you also run `mev_bot`'s local test suite). Run this before starting `apex-mev-fleet.service` so the Tokyo keeper finds `ethers`. Docker hosts skip it: the `fleet` image target runs `npm ci --omit=dev` from `mev_bot`'s lockfile at build time, and `docker compose -f deploy/compose.yml --profile fleet up -d fleet-supervisor` mounts only `state/paper`. Only `mev_bot` has npm dependencies; the other ten bots are dependency-free, so the Solana host needs no `npm ci`.
3. The bootstrap links Node at `/usr/local/bin/node`; the unit runs `/usr/bin/env node` with `PATH=/usr/local/bin:/usr/bin:/bin`, so that link is found first and no `/usr/bin/node` symlink is needed.
4. As `apex`: `mkdir -p state/paper`. The unit keeps `state/mainnet` read-only (`ReadOnlyPaths=-/home/apex/apex-trading-system/state/mainnet`), so `state/paper` is the writable area and must exist before the service starts.
5. Python systemd units (`apex-telegram-killswitch.service` and `apex-frontier-refresh.service`) require the repository `.venv` (verified via `ExecStartPre=/usr/bin/test -x /home/apex/apex-trading-system/.venv/bin/python`) and a root-owned mode-600 `/etc/apex/telegram.env`:
   ```bash
   python3.13 -m venv .venv && .venv/bin/pip install --only-binary :all: -r deploy/requirements.txt -c requirements.lock
   sudo install -d -m 700 -o root -g root /etc/apex
   sudo install -m 600 -o root -g root /dev/null /etc/apex/telegram.env
   sudoedit /etc/apex/telegram.env   # APEX_TELEGRAM_BOT_TOKEN=... and APEX_TELEGRAM_OWNER_CHAT_ID=...
   ```
6. Rehearse: `node deploy/soak_all_bots.mjs --run-tests` (all ten Lane A suites green and every bot disarmed), `node deploy/fleet_supervisor.mjs --dry-run-plan`, then `node deploy/fleet_supervisor.mjs --once` (every bot runs one cycle in its own one-shot mode; exit `0` all good, `1` a bot failed, `3` `GLOBAL_HALT`).
7. Bot settings go in `/etc/apex/fleet.env` (root-owned, mode 600): it is this host's filled `deploy/env_templates/stage1_7_<host>.env.example` (`sudo install -m 600 -o root -g root deploy/env_templates/stage1_7_<host>.env.example /etc/apex/fleet.env && sudoedit /etc/apex/fleet.env`), the same file a compose host keeps as `deploy/.env`. Every target file, route, per-chain price, signer, push-bus and sidecar setting it documents reaches the supervisor, which hands each bot only what its policy admits. Keep its arming flags at **0**, put keys and credentialed RPC URLs in `/etc/apex/mev-fleet.env` (read after it, so it wins), and keep every RPC URL inside the [HTTPS-only policy](#operator-runbook-orphaned-pending_txjson-recovery--https-only-armed-rpc-policy).
8. `sudo install -m 644 deploy/systemd/apex-mev-fleet.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now apex-mev-fleet`.
9. Watch it: `journalctl -u apex-mev-fleet -f` (one scrubbed JSON event per line) and `state/paper/fleet_supervisor_status.json` (atomic; `supervisor.heartbeat_ms` should move every few seconds, alert if it stops). Events are in `state/paper/fleet_supervisor_events.jsonl`, rotated at 5 MiB.

## Emergency stop: `GLOBAL_HALT`

```bash
echo "why you stopped" > state/paper/GLOBAL_HALT
```

Within about half a second the supervisor writes `state/paper/<bot>/HALT` for every managed bot (never overwriting an existing one), sends `SIGTERM` to every child, force-kills any still alive after 10 s, and sets `supervisor.state` to `GLOBAL_HALTED`. It stays up, refuses every restart and re-creates a HALT file if someone deletes it. The file is also checked immediately before every spawn, and if it cannot be read for any reason other than "does not exist" the fleet is treated as halted.

Resume: `rm state/paper/GLOBAL_HALT`. The supervisor removes only the HALT files it wrote (their first line is `APEX_FLEET_GLOBAL_HALT`) and starts the fleet from fresh counters. A HALT written by a bot's circuit breaker or by you is never touched, so that bot stays `BOT_HALTED` until you delete its HALT after diagnosing it. The halt stops processes; it does not pause contracts. For suspected key compromise use the cold-owner procedure in `docs/ZERO_CAPITAL_FLEET_RUNBOOK.md`.

## Crash loops and quarantine

- A bot that exits unexpectedly restarts after `1 s`, `2 s`, `4 s` ... up to `60 s`. A run of at least 60 s resets that ladder.
- Five exits inside five minutes make it `QUARANTINED`: it is not restarted again and no other bot is affected. Quarantine writes no HALT file.
- A bot that exits with code `3` because its own `HALT` / breaker fired is `BOT_HALTED`, not a crash.
- The deadman kills a bot whose `keeper_status.json` (PGA: `fee_advisory.json`) is older than 120 s, missing, or future-dated by more than 15 s (`HEARTBEAT_FUTURE_TOLERANCE_MS`; a stamp up to 15 s ahead of the supervisor clock reads as age 0, #645), once its first 60 s have passed. That counts as a crash. `meme_jito_bot` has no deadman file (see above).

Recover:

1. Read why: `jq '.bots.<id> | {state,last_exit,output_tail}' state/paper/fleet_supervisor_status.json`, the `BOT_OUTPUT_TAIL` events, and `journalctl -u apex-mev-fleet`. Typical causes: `npm --prefix mev_bot ci` not run, a bad or rate-limited RPC (URLs are shown as `scheme://host/***`), a missing entry file.
2. Fix it, then release: `mkdir -p state/paper/fleet_release && touch state/paper/fleet_release/<id>`. The supervisor consumes the marker and restarts that bot with fresh counters. Restarting the service also clears quarantine.

## Arming

Do not. `deploy/systemd/apex-mev-fleet.service` and `deploy/compose.yml` ship permanently disarmed (`APEX_FLEET_LIVE_ARMED=0`). Canonical arming under `deploy/fleet_supervisor.mjs` requires **all three** gates simultaneously (never edit the checked-in unit file; use a root-owned systemd drop-in and external config):

1. Master supervisor switch: set `APEX_FLEET_LIVE_ARMED=1` in the root-owned `/etc/apex/fleet.env` (or `/etc/apex/mev-fleet.env`). A systemd drop-in `Environment=APEX_FLEET_LIVE_ARMED=1` does **not** arm: the unit's `EnvironmentFile=` lines load after it, and the filled template ships `APEX_FLEET_LIVE_ARMED=0`, so the file wins and the fleet stays disarmed (fails closed).
2. Per-bot armed flag: that bot's own key set to exactly `1` (for example `APEX_MEV_LIVE_ARMED=1` for `mev_bot`).
3. Explicit allowlist config file: pass `--config /etc/apex/fleet.json` (`ExecStart=/usr/bin/env node deploy/fleet_supervisor.mjs --run --config /etc/apex/fleet.json`) containing `{"bots": {"mev_bot": {"allowLive": true}}}`.

Two start refusals apply once any bot is armed (#645), both exit 2, which systemd does not restart:

- **Explicit fleet host id.** `APEX_FLEET_HOST_ID` must be set and must not be the machine hostname. The unit's `%H` is only the disarmed default. Install `deploy/systemd/apex-mev-fleet.service.d/host-id.conf.example` as `/etc/systemd/system/apex-mev-fleet.service.d/host-id.conf` with this host's own id (for example `tokyo-mev-1`), then `sudo systemctl daemon-reload`. If the host already ran under the hostname, stop the supervisor and delete `state/paper/fleet_owner.json` once before the first start with the new id; see `deploy/README.md`, "The fleet host lease".
- **`SIGNER_COLLISION`.** Two armed bots that resolve to the same key on one chain, or to the same executor on one chain, refuse the whole start before any lock, lease or child. Each armed bot needs its own `<PREFIX>_PRIVATE_KEY_FILE` and, for the V3 bots, its own `<PREFIX>_EXECUTOR_V3_ADDRESS_<chainId>` (see "Keys, executors and sweeps" below). The supervisor compares only variable names and key-file paths, never key contents.

Only the explicitly allowlisted bot then sees `1`; every sibling stays `0`, and the supervisor logs `LIVE_ARMED_PASSTHROUGH`. Follow the owner sign-off steps in `docs/ZERO_CAPITAL_FLEET_RUNBOOK.md` first. The Lane-A sibling bots refuse any non-`0` value on their own, so for them the supervisor flag alone changes nothing.

## Keys, executors and sweeps

Read this before arming anything; the key-layout names are in `deploy/env_templates/stage1_7_{tokyo,eu}.env.example`.

- **Separated, not isolated.** One hot wallet per bot separates wallets; it does not isolate them while all bots run as the same Unix user. The unit runs every bot as `User=apex` (`deploy/systemd/apex-mev-fleet.service`), and the key-file rule only requires each file to be owned by that user, so any one compromised bot or npm dependency can read every sibling's key file and environment. Real isolation needs one Unix user per bot (open follow-up, audit R-013 / N-002: per-bot `User=` or `DynamicUser=` plus `LoadCredential=` in the unit; Lane B). Until then, fund each hot wallet to its gas cap only.
- **One executor per contract-based EVM bot.** The V3 executor has exactly one operator, so it can serve only one bot's key. Following the key layout alone, with one shared `APEX_EXECUTOR_V3_ADDRESS_<chainId>`, four of the five contract-based EVM bots (`KEEPER`, `HIDDEN_EDGES`, `UNIV4_FLUID`, `ORACLE_REBASE`, `STABLE_DEPEG`) refuse to start with `EXECUTOR_OPERATOR_MISMATCH`. Deploy one executor per bot per chain, with `operator()` set to that bot's own key, and point each bot at its own with `<PREFIX>_EXECUTOR_V3_ADDRESS_<chainId>` (it takes precedence over the shared name). Since #645 the supervisor checks this before it starts anything: two armed bots on one shared executor, or on one key file, on the same chain refuse the start with `SIGNER_COLLISION` (exit 2), naming both bots and variables. The same key on disjoint chains is allowed. The HyperEVM `mev_bot` and `mev_bot_v3` count their `APEX_EXECUTOR_ADDRESS` on chain 999.
- **Sweep profits from hot wallets on a schedule.** The V3 executor sweeps its profit to the cold treasury in the same transaction, but proceeds that land on a hot key stay there: Felix liquidation rewards go to the keeper's own address, and Solana proceeds stay on the fee payer. Nothing sweeps them automatically. At least weekly, and whenever a hot balance rises above about 3× its gas floor, move everything above the gas floor to the cold treasury.
- **The HyperEVM keeper's gas cap is set in `mev_bot/.env`, not in `deploy/.env`.** It is an owner decision; see `docs/MONDAY_ZERO_CAPITAL_LAUNCH.md` Step 5, "Gas cap".
- **The clock alarm is alert-only.** The start gate refuses to start the fleet at a chrony offset of 50 ms or more. The 5 ms drift check (`apex-clock-drift.timer`) only logs to the journal and writes `/var/lib/apex/clock_drift.json`; it stops nothing and does not reach your phone yet.

## Readiness soak harness (`deploy/soak_all_bots.mjs`)

```bash
node deploy/soak_all_bots.mjs                       # static readiness of the ten Lane A bots, in about a second
node deploy/soak_all_bots.mjs --run-tests           # + every bot's node --test suite, exact pass / fail counts
node deploy/soak_all_bots.mjs --live-rpc            # + read-only health probes of the RPC URLs you exported
node deploy/soak_all_bots.mjs --run-tests --live-rpc --json > soak.json
```

Dependency-free Node 22; exit `0` all checks passed, `1` something failed, `2` usage error. Covered: `sui_mev_bot`, `keepers_evm`, `evm_hidden_edges_bot`, `univ4_fluid_bot`, `oracle_rebase_bot`, `pga_gas_optimizer`, `sol_jito_bot`, `stablecoin_depeg_bot`, `hypercore_evm_arb`, `meme_jito_bot`. `mev_bot` is not: it is the sealed Lane B kit with its own `npm test`. The harness keeps its own bot list and fails if it drifts from the supervisor's fleet table.

- **Static (always):** the runner exists; `package.json` is private, ESM, has zero dependencies, a `node --test` script and no script that arms; `env.example` ships exactly one `<KEY>_LIVE_ARMED=0` and no other non-zero arming assignment; no private key, token, bearer string, credentialed URL or key-shaped URL path anywhere in either file (placeholders such as `YOUR_API_KEY` and `*.invalid` hosts are fine); the bot's own source references its arming key; at least one test file exists. Findings carry a rule id and a line number, never the matched text.
- **`--run-tests`:** runs each bot's suite in a hermetic environment (every RPC / URL / key / token variable removed, every arming key forced to `0`), at most `--jobs` (default 4) at a time, and reports exact `tests / pass / fail` counts. A suite with no tests, no TAP summary or a timeout (`--timeout-ms`, default 300000; the whole process tree is killed) is a failure, never a pass.
- **`--live-rpc`:** probes only the variables **you** exported in this shell (never the `env.example` placeholders): `eth_chainId` + `eth_blockNumber` for EVM bots (the chain is checked where it is known: `hypercore_evm_arb` must be 999, `PGA_RPC_URLS_<id>` must be `<id>`, `STABLE_DEPEG_<CHAIN>_RPC_URLS` and `KEEPER_ETH_` / `KEEPER_BASE_` likewise), `getSlot` for `sol_jito_bot` and `meme_jito_bot`, and `sui_getLatestCheckpointSequenceNumber` (or a GraphQL `checkpoint` query for a `/graphql` URL) for `sui_mev_bot`. It issues **only those four read methods**: it cannot sign or send, does not follow redirects, never reads a key, and applies `validateArmedRpcUrl()` to every URL first. Nothing configured means a warning, not a failure.
- **Report:** `--json` prints one `apex.bot_soak_report.v1` document. It has no timestamps, durations or PIDs, so the same checkout and environment give a byte-identical report. Endpoints appear only as `scheme://host/***`; the report is also scanned for every probed URL's path and query material and the harness refuses to print it if any survives.

## Solana speed stack (Wave 27): relay, benchmark, route cache, Go/No-Go

Everything here is read-only and disarmed, dependency-free Node 22, and none of it signs or broadcasts. It targets the Frankfurt / Amsterdam / New York host (the `sol_jito_bot` + `meme_jito_bot` pair); the relay and benchmark are not among the eleven supervised bots.

| File | Role |
| --- | --- |
| `deploy/solana_laserstream_relay.mjs` | Dedicated LaserStream / Yellowstone decode relay. One `SharedAccountStateCache` (hash computed once on write, strictly monotonic slot per account, global `versionId`) replaces three per-worker copies and fans one decoded stream out to `sol_jito_bot` (ordered account deltas + shared snapshot reads) and `meme_jito_bot` (`feed.jsonl` frames, atomic append + fsync). Bounded queue with coalescing and backpressure counters, Drift dropped, every URL / `x-token` / Bearer / key shape redacted, stops on `<root>/state/paper/GLOBAL_HALT`. Any non-`0` `SOL_RELAY_LIVE_ARMED` (or other arming key) exits `2` before any I/O. CLI: `node deploy/solana_laserstream_relay.mjs --sample [--root DIR] [--state-dir DIR] [--meme-feed FILE] [--json]`; the CLI drives the replay transport only, a live stream is wired in code with `createYellowstoneStreamTransport` and an endpoint / token the operator supplies from the environment (never committed). |
| `deploy/benchmark_solana_relay.mjs` | Controlled shadow benchmark (`apex.solana_relay_benchmark.v1`): decision latency p50/p95/p99 on `process.hrtime.bigint()`, queue-depth slope, pool coverage across the verified venues (Drift probes blocked, `driftExecutedCount` fixed at `0`), peak RSS against a `500 MB` ceiling, gross-vs-net opportunity waterfall after exact `mulDivUp` Kamino fees and the Jito tip floor, and the unsigned `simulateTransaction` pass rate. Flags: `--duration-sec`, `--mode offline-bench\|live-shadow`, `--region local\|eu\|ny\|tokyo`, `--pools`, `--seed`, `--rate-hz`, `--rss-limit-mb`, `--output FILE`, `--json`, **`--emit-intel-snapshot FILE`**. Exit `0` ok, `1` failed (RSS over target, queue unstable, unexpected error), `2` usage / armed, `3` `GLOBAL_HALT`. |
| `deploy/multichain_route_cache_engine.mjs` | Cross-chain route-cache **library** (no CLI, zero I/O, zero signing) built to be reused by the Sui, Uniswap V4 / Fluid, HyperCore / HyperEVM and Curve StableSwap-NG / PSM fleets: bounded decode LRU (`4,096` entries / `96 MiB`), content-keyed exact hop-quote LRU (`50,000`), deterministic-failure cache, selective dependency invalidation, fairness-rotating indexed heap, fee-adjusted `2-4` hop cycle pre-screen, bounded beam search (width `1-16`, default `4`, `<= 8` hops), worker secret-env stripping, monotonic latest-event latency. Exact `BigInt` money math throughout. |

Tests: `node --test deploy/test/solana_laserstream_relay.test.mjs deploy/test/multichain_route_cache_engine.test.mjs`.

### `--emit-intel-snapshot FILE`: the real producer for the `SOLMEV` card

```bash
node deploy/benchmark_solana_relay.mjs --duration-sec 60 --mode offline-bench --emit-intel-snapshot state/solana_speed_stack.json
python scripts/refresh_all_intel.py --state-dir state      # saved mode: reads state/*.json, writes state/intel_summary.json
```

- Writes one strictly schema-valid **`apex.solana_speed_stack.v1`** document, atomically (temp file + rename, mode `0600`), in the same canonical form the aggregator hashes: integers and exact decimal strings only (no JSON floats), no URL / key / wallet / address anywhere (checked before the write; the whole feed would be `INVALID` otherwise), `paper_shadow_only: true`, `live_order_capable: false`, stamped with `content_sha256`. `apex/intel_aggregator.py` verifies it and the Control Center (`v21.10.0`) shows it on the `SOLMEV` card. The feed expires after **15 minutes**, so re-emit on a timer.
- **Measured, not assumed.** `golden_replay_mismatches` comes from replaying the golden pool fixture (`verifyGoldenReplayFixture`); if it cannot run, nothing is written (a missing invariant is never published as `0`). `drift_executed_count` is the benchmark's own counter. `kamino_real_flash_fee_bps` is the fee the run charged (`1` bp, the conservative ceiling used until a reserve is decoded) and is refused at `0` (that is reserved for MarginFi V2). `rust_hot_path_status` is `DISABLED` for all four engines because this Node producer never loads the Rust kernels.
- **Verdict.** `thirty_min_benchmark_gate` is `evaluateThirtyMinBenchmarkGate()` (see `sol_jito_bot/README_SOL_JITO.md`) over this run's queue-depth series, golden-replay parity, stale-slot discard probe, peak RSS and zero broadcasts, plus `bench_not_pass` when the run itself did not finish `PASS`. `GO` means every check passed; any failed check is a lower-case blocker and the verdict is `NO_GO` (shown as a warning, never as `GO`). A halted run (`GLOBAL_HALT`) writes no snapshot.

### Runbook: `$1` canary cap and the 30-minute shadow benchmark Go/No-Go

Nothing in this runbook signs, sends or arms anything. A real-money canary trade is a **separate owner decision** and is not part of it.

1. **Pre-flight (disarmed).** `node deploy/soak_all_bots.mjs --run-tests`, and confirm `SOL_JITO_LIVE_ARMED`, `MEME_JITO_LIVE_ARMED` and `SOL_RELAY_LIVE_ARMED` are `0` or unset (any other value exits `2` before I/O).
2. **Derive the `$1` canary cap (one read-only GET).** The cap is the worst-case WSOL out (`otherAmountThreshold`) of a fresh exact 1 USDC -> WSOL quote, in exact lamports, refused if it exceeds `1 SOL`:
   ```bash
   node -e 'import("./sol_jito_bot/quote_parity_and_canary.mjs").then(async (m) => { const r = await m.computeOneUsdcCanaryCap(); console.log(r.capSol, String(r.slippageBps), r.broadcastsAttempted, r.signed); })'
   ```
   A Jupiter API key is optional (sent as `x-api-key`): pass it as `apiKey` from your shell environment and never put it in a file.
3. **Go/No-Go gate on the target host.** Run the benchmark with `--emit-intel-snapshot` on that VPS (`--region eu` or `--region ny`, a `60` s canary pass first) and refresh the intel summary. `GO` on the `SOLMEV` card authorises **starting** the read-only 30-minute shadow run; `NO_GO` lists exactly which check failed. Do not start the soak on `NO_GO`.
4. **30-minute read-only shadow benchmark.** The soak preset is `--duration-sec 1800` in `--mode live-shadow`. **Limitation:** the CLI has no flag that opens a network stream, so by itself it replays a finite deterministic workload through the same hot path and ends after a few seconds (`elapsedSec` far below `durationSecRequested`). A true 1800 s soak needs a live `createYellowstoneStreamTransport` passed to `runSolanaRelayBenchmark({ transport })` in code, with the provider endpoint supplied through your environment. Until that is wired, treat CLI results as harness and hot-path evidence, not as a measured network soak.
5. **Decide the region from numbers, not names.** Compare p99 decision latency, peak RSS, queue slope and simulation pass rate between `eu` and `ny` (and measure RTT to your RPC and the Jito Block Engine from each candidate, as in "Where to run it"). Record the result and any approvals in `docs/AGENT_HANDOFF.md`; keep every key and URL out of that note.

## Operator Runbook: Orphaned `pending_tx.json` Recovery & HTTPS-Only Armed RPC Policy

Scope: this section changes **no file inside `mev_bot/` or `contracts/`**. The sealed kit (18/18 launch lock) stays frozen; everything below is something the operator does around it. Closing either gap inside the kit would be a separate Lane B change and re-seal that needs the owner's approval.

### A. Orphaned `pending_tx.json`

**What the file is.** Before the sealed kit broadcasts a signed transaction it writes a durable journal entry first: `state/paper/mev_bot/chains/<chain>/pending_tx.json` for the multi-chain keeper and `state/paper/mev_bot/felix_pending_tx.json` for the Felix keeper. It holds the chain id, operator, executor, the transaction hash, its nonce and the gas bounds. While the file exists that chain sends nothing, even with a `HALT` present. On every pass the keeper looks the receipt up (allowed while halted); once it sees a valid mined receipt it charges the breaker once and deletes the file itself. You never need to touch a journal whose receipt arrives.

**When it is orphaned.** The file stays, the receipt never arrives, and the keeper reports `PENDING_TX_UNRECONCILED` (or `SEND_RESULT_UNKNOWN` right after the send) on every pass: the process died between the journal write and the broadcast, the transaction was dropped, or it was replaced. A disarmed fleet never writes this file, so finding one means an earlier owner-approved armed run signed something. Treat it as evidence, not clutter.

**Procedure** (all steps keep every bot disarmed; do not arm anything to fix this):

1. **Stop sending.** `echo "pending_tx check" > state/paper/GLOBAL_HALT` (the supervisor also writes `state/paper/mev_bot/HALT`, the parent HALT that stops all chains), and wait for `supervisor.state` to read `GLOBAL_HALTED`. Delete nothing yet.
2. **Check the lock.** If a killed process left `keeper.lock` beside the journal, read the PID inside and confirm it is no longer running (`kill -0 <pid>` fails) before you even consider removing the lock. This is the sealed kit's own rule (`mev_bot/README_DEPLOY.md`).
3. **Keep evidence.** Copy the journal (for example `cp pending_tx.json ~/evidence/pending_tx.<chain>.<UTC>.json`) and note its `hash`, `nonce`, `operator` and `chainId`.
4. **Ask the chain, read-only, over HTTPS (section B).** From two independent endpoints, using a throwaway shell variable that holds the URL, never pasted into a ticket: `eth_getTransactionReceipt(hash)`, `eth_getTransactionByHash(hash)` and `eth_getTransactionCount(operator, "latest")`, e.g. `curl -sS --proto '=https' -H 'content-type: application/json' --data '{"jsonrpc":"2.0","id":1,"method":"eth_getTransactionReceipt","params":["<hash>"]}' "$RPC_URL"`. `soak_all_bots.mjs` does not do these lookups; it only proves the endpoint is up and on the right chain.
5. **Decide from what you saw:**

| Observation (both endpoints agree) | Meaning | Action |
| --- | --- | --- |
| A receipt exists, any status | Not orphaned | Do not edit or delete anything. Restart the service; the keeper reconciles, charges the breaker and removes the file. |
| No receipt, but `eth_getTransactionByHash` returns the transaction | Still pending in a mempool | Wait. Do not delete the journal. Any replacement is the owner's call. |
| No receipt, transaction unknown, and the operator's `latest` transaction count is **equal to** the journal's `nonce`, and the journal is at least 30 minutes old (a deliberately conservative floor, not a protocol constant) | Orphaned: it never landed and no gas was spent | With the owner's explicit yes, **move** the file aside, never delete it: `mv pending_tx.json pending_tx.orphaned.<UTC>.json`. Remove `GLOBAL_HALT` and restart **disarmed**. Re-arming is a separate owner decision (Arming, above). |
| No receipt, transaction unknown, and the operator's `latest` count is **greater than** the journal's `nonce` | The nonce was consumed by a different transaction, so real gas was spent that the breaker has not seen | Leave the journal and the chain's HALT in place and stay disarmed. Find the consuming transaction on the explorer and give it to the owner, who decides how that gas is accounted for before anything is re-armed. |
| The file is unreadable, truncated, or reports `PENDING_TX_CONTEXT_INVALID` | Corrupt, or written for another chain / operator / executor | Check the wallet balance and nonce yourself, keep a copy, then follow the owner's decision. The Felix runbook's rule applies: check the wallet first, then remove it. |

6. **Close out.** Write what you saw (hashes, counts, who approved) in `docs/AGENT_HANDOFF.md` or the owner's incident log. Never put an RPC URL, key or journal body that contains one in that note.

### B. HTTPS-only armed RPC policy

**Policy.** For any bot that is armed, or about to be, every JSON-RPC URL it uses must be `https:`. Plain `http:` is allowed only for the machine's own loopback (`localhost`, `127.0.0.1`, `[::1]`), for example a local node or a tailnet port-forward terminating on the same host. No remote `http:`, no credentials embedded as `user:password@host`, and no redirects. The one WebSocket variable in the sealed kit (`APEX_HYPEREVM_WS_URL`) only carries `newHeads` notifications to the keeper; if you set it, use `wss://` (or loopback `ws://`).

**Why.** An armed send puts the signed raw transaction in the request body of the primary endpoint. Over plain `http:` anything on the network path can read it, withhold it or race it, and can answer the keeper's reads with data of its choosing. Every other piece of the safety net (breaker, journal, simulation) assumes honest answers.

**What enforces it today, honestly.** The sealed kit's own config validator (`mev_bot/chains.mjs`, `rpcUrls()`) accepts both `http:` and `https:` and rejects only other schemes, so **the kit does not enforce HTTPS-only**. The policy is an operator control, applied by:

1. this runbook and the owner's pre-arming checklist;
2. `validateArmedRpcUrl()` in `deploy/soak_all_bots.mjs`, which `--live-rpc` runs on every URL the ten Lane A bots read (`https:` or loopback `http:` pass; remote `http:`, `ws:`, `grpc:`, credentials and junk are refused with a fixed reason code and the URL is never fetched);
3. the check below for the sealed kit's own variables, which the harness does not read.

```bash
# Prints only scheme://host/*** and a verdict for each URL; never the URL itself.
node -e 'import("./deploy/soak_all_bots.mjs").then((m) => { for (const name of ["APEX_HYPEREVM_RPC_URL", "APEX_HYPEREVM_RPC_URLS", "APEX_HYPEREVM_INDEX_RPC_URL", "APEX_CHAIN_PLASMA_RPC_URLS"]) for (const u of (process.env[name] || "").split(",").filter(Boolean)) { const r = m.validateArmedRpcUrl(u); console.log(name, r.redacted, r.ok ? "OK" : r.reason); } })'
```

Add the other `APEX_CHAIN_<NAME>_RPC_URLS` names (`AVALANCHE`, `XLAYER`, `FLARE`, `ROBINHOOD`, `ARC`) as needed. Any line that does not say `OK` blocks arming until the URL is replaced.

## Reference

| Item | Value |
| --- | --- |
| Modes | `--dry-run-plan`, `--once`, `--run`; also `--root DIR`, `--only a,b`, `--config FILE` |
| Exit codes | `0` ok, `1` a bot failed (`--once`), `2` usage / config / refused (nothing to supervise, second instance), `3` `GLOBAL_HALT` (`--once`) |
| Config file | JSON, `tunables` (timings, see `DEFAULTS` in the source) and per-bot `enabled`, `allowLive`, `runArgs`, `onceArgs`, `heartbeatStaleMs`. It cannot set a command. |
| Bot states | `RUNNING`, `BACKOFF`, `QUARANTINED`, `BOT_HALTED`, `GLOBAL_HALTED`, `NOT_DEPLOYED`, `DISABLED`, `STOPPED` |
| Lock | `state/paper/fleet_supervisor.lock` (pid + boot time); a stale one is taken over automatically |
| Soak harness | `node deploy/soak_all_bots.mjs [--run-tests] [--live-rpc] [--json]`, report schema `apex.bot_soak_report.v1` |
| Tests | `node --test deploy/test/fleet_supervisor.test.mjs deploy/test/soak_all_bots.test.mjs deploy/test/wave49_fleet_ops.test.mjs` |

## Wave 49 Multi-Region VPS Profiles, Gas Watchdog, Prometheus Metrics & Windows 11 Preflight

- **Multi-stage Linux `x86_64` image (`deploy/Dockerfile`):** Compiles Release `rust/apex-napi` (`cargo build --release --locked --manifest-path rust/apex-napi/Cargo.toml`) into `rust/apex-napi/apex_napi.linux-x64.node`, bundles Node 22 + locked Python 3.13 wheels (`--only-binary :all: -r requirements.txt -c requirements.lock`), includes a container `HEALTHCHECK`, embeds zero secrets or tests, and ends with non-root `USER apex`.
- **Opt-in Compose multi-region profiles (`deploy/compose.yml` `x-vps-profiles`):**
  - `tokyo-mev`: `--profile fleet --profile telegram-killswitch` with `APEX_FLEET_PROFILE=tokyo-mev` (HyperEVM + EVM zero-cap bots, all `*_LIVE_ARMED=0`).
  - `tokyo-hl-core`: default 6 core loops + `--profile app --profile frontier-refresh --profile telegram-killswitch`.
  - `tokyo-sui`: `--profile fleet --profile telegram-killswitch` with `APEX_FLEET_PROFILE=tokyo-sui` (`sui_mev_bot`, disarmed).
  - `eu-solana-meme`: `--profile fleet --profile telegram-killswitch` with `APEX_FLEET_PROFILE=eu-solana-meme` (`sol_jito_bot,meme_jito_bot`, disarmed).
  - `commercial-terminal`: `--profile app --profile commercial-terminal` (Caddy TLS edge + read-only Terminal allowlist).
- **Per-bot native gas-floor watchdog:** Exact BigInt base-unit floors (`HYPE >= 0.5`, `SUI >= 2.0`, `ETH >= 0.05`, `SOL >= 0.5`). Breaches emit `GAS_FLOOR_BREACHED` events and fail closed on live-armed bots by writing the bot's `HALT` marker and stopping the process.
- **Prometheus `/metrics` & JSON `/health`:** Pass `--metrics-port <PORT>` (or `APEX_FLEET_METRICS_PORT`) to bind strictly to `127.0.0.1` (non-loopback hosts are refused fail-closed), or `--metrics-file <PATH>` for atomic `.prom` text snapshots.
- **Unified signal kill switch:** Sending `SIGUSR2` to `fleet_supervisor.mjs --run` engages `state/paper/GLOBAL_HALT` and stops all `11/11` managed bots with `HALT` markers written before `SIGTERM`.
- **Windows 11 single-command read-only preflight:** Run `powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\apex_preflight_health.ps1` (or `deploy\windows\apex_preflight_health.bat`; supports `-Json`). Strictly read-only: never reads or modifies `state/mainnet/ARMED`, `.env*`, or keys.
