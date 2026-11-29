# VPS fleet supervisor (Wave 21-E)

`deploy/fleet_supervisor.mjs` keeps the ten zero-capital bots alive on a Linux VPS and gives you one emergency stop. It is dependency-free Node (22), spawns only the repository's own bot entry points, and never signs or holds a key. Everything runs **disarmed**: it forces every `*_ARMED` key in each bot's environment to `"0"`.

| Bot id | Entry point | Host |
| --- | --- | --- |
| `mev_bot`, `sui_mev_bot`, `keepers_evm`, `evm_hidden_edges_bot`, `univ4_fluid_bot`, `oracle_rebase_bot`, `pga_gas_optimizer`, `stablecoin_depeg_bot` | each bot's runner (`node <bot>/<runner>.mjs --poll-ms ...`) | Tokyo |
| `hypercore_evm_arb` | `hypercore_evm_arb/hypercore_arb_runner.mjs` (**not built yet**: reported `NOT_DEPLOYED`, never spawned) | Tokyo |
| `sol_jito_bot` | `sol_jito_bot/sol_jito_runner.mjs` | Frankfurt / Amsterdam / New York |

`node deploy/fleet_supervisor.mjs --dry-run-plan` prints the exact table for your checkout and writes nothing.

## Where to run it

- **Tokyo VPS** for Hyperliquid and HyperEVM, which are the latency-sensitive venues (Hyperliquid's validators sit in AWS `ap-northeast-1`, see `docs/ARCHITECTURE_REVIEW.md`). The Sui and EVM sleeves share this host, as in `docs/ZERO_CAPITAL_FLEET_RUNBOOK.md` weeks 2-3. Bootstrap it with `mev_bot/setup_tokyo_vps.sh`.
- **Frankfurt, Amsterdam or New York VPS** for the Solana speed stack (`sol_jito_bot`). This region plan is the owner's master-strategy guidance; `APEX_MASTER_STRATEGY.md` is not tracked in this repository, so measure round-trip time to your Solana RPC and the Jito Block Engine from each candidate before paying for a host. `sol_jito_bot` is dry-run only today: `sendBundle` is hard-blocked and any non-zero `SOL_JITO_LIVE_ARMED` makes it exit before any I/O.

One checkout per host; choose that host's bots with `APEX_FLEET_ONLY` (or `--only a,b`):

```bash
# Tokyo
sudo systemctl edit apex-mev-fleet      # add: [Service]  Environment=APEX_FLEET_ONLY=mev_bot,sui_mev_bot,keepers_evm,evm_hidden_edges_bot,univ4_fluid_bot,oracle_rebase_bot,pga_gas_optimizer,stablecoin_depeg_bot,hypercore_evm_arb
# Frankfurt / Amsterdam / New York
sudo systemctl edit apex-mev-fleet      # add: [Service]  Environment=APEX_FLEET_ONLY=sol_jito_bot
```

## Install (systemd)

1. Bootstrap the host as in `mev_bot/README_DEPLOY.md` (tailnet SSH only, non-root `apex` user, pinned Node). Check out the repository to `/home/apex/apex-trading-system`; if yours lives elsewhere, set `WorkingDirectory` and `ReadWritePaths` in a drop-in.
2. `npm --prefix mev_bot ci`. Only `mev_bot` has npm dependencies; the other bots are dependency-free.
3. The bootstrap links Node at `/usr/local/bin/node`; the unit runs `/usr/bin/node`: `sudo ln -sf /usr/local/bin/node /usr/bin/node`.
4. As `apex`: `mkdir -p state/paper`. The unit makes `state/` the only writable path, so the directory must exist before the service starts.
5. Rehearse: `node deploy/fleet_supervisor.mjs --dry-run-plan`, then `node deploy/fleet_supervisor.mjs --once` (every bot runs one cycle in its own one-shot mode; exit `0` all good, `1` a bot failed, `3` `GLOBAL_HALT`).
6. Optional RPC settings go in `/etc/apex/fleet.env` (root-owned, mode 600). Put **no arming flags** in it.
7. `sudo install -m 644 deploy/systemd/apex-mev-fleet.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now apex-mev-fleet`.
8. Watch it: `journalctl -u apex-mev-fleet -f` (one scrubbed JSON event per line) and `state/paper/fleet_supervisor_status.json` (atomic; `supervisor.heartbeat_ms` should move every few seconds, alert if it stops). Events are in `state/paper/fleet_supervisor_events.jsonl`, rotated at 5 MiB.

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
- The deadman kills a bot whose `keeper_status.json` (PGA: `fee_advisory.json`) is older than 120 s, missing, or future-dated, once its first 60 s have passed. That counts as a crash.

Recover:

1. Read why: `jq '.bots.<id> | {state,last_exit,output_tail}' state/paper/fleet_supervisor_status.json`, the `BOT_OUTPUT_TAIL` events, and `journalctl -u apex-mev-fleet`. Typical causes: `npm --prefix mev_bot ci` not run, a bad or rate-limited RPC (URLs are shown as `scheme://host/***`), a missing entry file.
2. Fix it, then release: `mkdir -p state/paper/fleet_release && touch state/paper/fleet_release/<id>`. The supervisor consumes the marker and restarts that bot with fresh counters. Restarting the service also clears quarantine.

## Arming

Do not. Arming needs all three of: `APEX_FLEET_LIVE_ARMED=1` in the service environment, `{"bots": {"<id>": {"allowLive": true}}}` in a `--config` file, and that bot's own key (for example `APEX_MEV_LIVE_ARMED=1`) set to exactly `1`. Only that bot then sees `1`; every sibling stays `0`, and the supervisor logs `LIVE_ARMED_PASSTHROUGH`. Follow the owner sign-off steps in `docs/ZERO_CAPITAL_FLEET_RUNBOOK.md` first. The Lane-A sibling bots refuse any non-`0` value on their own.

## Reference

| Item | Value |
| --- | --- |
| Modes | `--dry-run-plan`, `--once`, `--run`; also `--root DIR`, `--only a,b`, `--config FILE` |
| Exit codes | `0` ok, `1` a bot failed (`--once`), `2` usage / config / refused (nothing to supervise, second instance), `3` `GLOBAL_HALT` (`--once`) |
| Config file | JSON, `tunables` (timings, see `DEFAULTS` in the source) and per-bot `enabled`, `allowLive`, `runArgs`, `onceArgs`, `heartbeatStaleMs`. It cannot set a command. |
| Bot states | `RUNNING`, `BACKOFF`, `QUARANTINED`, `BOT_HALTED`, `GLOBAL_HALTED`, `NOT_DEPLOYED`, `DISABLED`, `STOPPED` |
| Lock | `state/paper/fleet_supervisor.lock` (pid + boot time); a stale one is taken over automatically |
| Tests | `node --test deploy/test/fleet_supervisor.test.mjs` |
