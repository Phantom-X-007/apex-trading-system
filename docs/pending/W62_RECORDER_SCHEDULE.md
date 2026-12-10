# W62 B17: schedules for the Wave 60-61 shadow recorders (Lane B, HOLD for owner approval)

**Status:** draft PR, held until the owner approves. `scripts/install_all_tasks.ps1` and `scripts/keepalive.ps1` are protected
launchers: nothing here was installed, registered or restarted on any PC. The new tasks exist only after the owner runs
"APEX Install Tasks.bat" again; the O4 loop starts only after the next keepalive pass on the merged code.

**Preview first (no administrator rights, registers nothing):**

```
powershell -ExecutionPolicy Bypass -File scripts\install_all_tasks.ps1 -DryRun -NoPause
```

`-WhatIf` is the same switch. The dry run prints every task's command, triggers, priority and time limit. It changes no task,
power setting or clock setting and does not wait for HH:08. Its summary goes to `logs\install_tasks_dryrun.txt`, so
`logs\install_tasks.txt` stays the last real install's record.

## What every new entry shares

- **Shadow only.** Each module is `PAPER_SHADOW_ONLY = True` / `LIVE_ORDER_CAPABLE = False`, or is the read-only
  `scripts/hl_liq_map.py`. Public data only, zero keys, zero orders.
- **No arming.** No task or loop is given an arming variable. `APEX_O4_ALERT_WRITER_ARM` is never set: keepalive removes it from
  its own process before starting the O4 loop, and `--arm-live` / `--live-path` are never passed.
- **Network only where the module asks for it.** `--allow-network` for O1/O3/O4; R1 is called with `allow_network=True`.
  R2 and O2 read local files only. HL reads go through the shared `apex.ratelimit` budget at research priority, which never
  takes the 300-weight reserve kept for trade requests.
- **Low priority and no overlap.** Tasks run at `-Priority 8` (below normal) with `-MultipleInstances IgnoreNew` and a hard
  `-ExecutionTimeLimit`. There is no `-WakeToRun`, so a recorder never wakes a sleeping PC. The keepalive loop inherits the
  keepalive task's below-normal priority.
- **Logged off.** Tasks run as the owner with S4U, the same as the existing tasks. `pythonw` gives no console log; each module
  writes its own status file. The one keepalive loop sends stdout to NUL and stderr to a log, cut at 8 MB (one `.1` copy kept).
- **Staggered.** The hourly starts are now :01:30 paper, :06:30 fund, :15 R1, :25 R2, :35 grand paper, :40 liq map, :45 O2.
  The interval tasks start 3 and 3.5 minutes after install.
- **Idempotent.** Re-running the installer replaces each task with the same definition. A task the owner disabled stays
  disabled.
- **Handover.** The installer tasks are placed with the edge scanner and the frontier refresh, so they install on a
  handed-over PC too (the server does not run them yet). The O4 loop sits after keepalive's `if ($handedOver) { exit 0 }`, so
  a handed-over PC does not start it.

## Scheduled tasks (`scripts/install_all_tasks.ps1`)

All commands run with `pythonw.exe -B -X specialize=0` from the repo root.

| Task | Command | Cadence | Writes | Disk | Network | Limit |
|---|---|---|---|---|---|---|
| `APEX R1 rate map` | `-c "...r1_supplement_feeds.record_usd_rate_map_with_supplements(allow_network=True)..."` (exit 0 OK, 1 DEGRADED) | hourly HH:15:00 | `state/paper/usd_rate_map.json` (overwrite), `data/recorders/usd_rate_map.jsonl` (append) | ~17 KB a row (measured on the sample snapshot), about 0.4 MB/day | Deribit, DeFiLlama, HL, Binance, SOFR/T-bill, plus 3 OKX `funding-rate` reads: a few dozen public GETs an hour | 10 min |
| `APEX R2 paper book` | `-m apex.rates.r2_paper_book --history data\recorders\usd_rate_map.jsonl --out state\paper\r2_paper_book.json` | hourly HH:25:00, 10 min after R1 | `state/paper/r2_paper_book.json` (atomic overwrite) | one file, does not grow by row | none | 10 min |
| `APEX liq map snapshot` | `"<root>\scripts\hl_liq_map.py" snapshot` | hourly HH:40:00 (the script's own `--minute 40`) | `state/liq_map/<UTC>.json.gz` (no addresses) | ~3.5 KB an hour (measured, 16 snapshots), about 85 KB/day | up to 2,000 HL `clearinghouseState` reads (weight 2) an hour, so at most 4,000 of the 72,000 HL weight an hour, paced at research priority | 20 min |
| `APEX O2 liq map adapter` | `-m apex.liq_desk.o2_liq_map_adapter` (defaults: `--snaps state/liq_map --tape data/hl/tape`) | hourly HH:45:00 (the author's ":45 after the snapshot") | `data/recorders/o2_liq_map_engine.jsonl` (append, one row per snapshot and coin), `state/paper/o2_liq_map_engine.json` | about 10 coin rows an hour; size estimated at under 0.5 MB/day, not measured | none (tape context only) | 10 min |
| `APEX O3 oracle lag` | `-m apex.liq_desk.o3_oracle_lag_recorder --allow-network --once` | every 10 min (the audit asked for every 5-15 min) | `data/recorders/o3_oracle_lag.jsonl` (append), `state/paper/o3_oracle_lag.json` and `_status.json` (overwrite) | ~4 KB a poll (fixture), about 0.6 MB/day | per poll: 2 Chainlink `eth_call`s, Pyth Hermes (HTTP 401 today, recorded as an error) and a Coinbase/Kraken/Binance ticker, under 10 requests | 5 min |
| `APEX O1 liquidation shadow` | `-m apex.liq_desk.o1_liquidation_shadow_log --allow-network --once` | every 5 min (the author's `--interval-s 300`) | `data/recorders/o1_liquidation_shadow.jsonl` (append), `state/paper/o1_liquidation_shadow_cursor.json` and `_daily.json` | ~1.2 KB per Aave V3 liquidation (fixture); depends on liquidation count | a paced `eth_getLogs` (3 s apart) plus about 5 `eth_call`s per event on the public node | 4 min |

**Why O1 is a 5-minute task and not `--loop`:** it has the same cadence and keeps events inside the public node's state window
(about 25 minutes). It needs no keepalive, and the cursor in `state/paper` resumes each run. `IgnoreNew` stops a slow scan from
overlapping the next.

**Why R1 uses `-c`:** `apex.rates.r1_supplement_feeds` has no CLI. A new wrapper script would be Lane A code inside this Lane B
PR. The task calls the module's public function with its own defaults: `out_dir=state/paper`, `data_dir=data/recorders`.

The frontier refresh already runs R1, but as a dry run (`out_dir=None, data_dir=None, dry_run=True`), so it keeps no history.
This task is the first thing on the PC that appends `data/recorders/usd_rate_map.jsonl`, the history R2 reads.

**Remove a task** (administrator PowerShell):

```
Unregister-ScheduledTask -TaskName "APEX R1 rate map" -Confirm:$false
Unregister-ScheduledTask -TaskName "APEX R2 paper book" -Confirm:$false
Unregister-ScheduledTask -TaskName "APEX liq map snapshot" -Confirm:$false
Unregister-ScheduledTask -TaskName "APEX O2 liq map adapter" -Confirm:$false
Unregister-ScheduledTask -TaskName "APEX O3 oracle lag" -Confirm:$false
Unregister-ScheduledTask -TaskName "APEX O1 liquidation shadow" -Confirm:$false
```

To pause one without removing it, disable it in Task Scheduler; a re-install keeps it disabled. A re-install of the reverted
script does not remove these tasks; unregister them as above.

## Keepalive loop (`scripts/keepalive.ps1`)

| Loop | Command | Cadence | Writes | Disk | Network |
|---|---|---|---|---|---|
| O4 manipulation alert writer, **SHADOW** | `python -X specialize=0 -m apex.liq_desk.o4_alert_writer --allow-network --loop --interval-s 15 >NUL 2>> logs\o4_alert_writer.err.log` | one poll every 15 s; keepalive restarts it within 15 min if it dies | `state/paper/o4_manipulation_alert.json` (shadow path, which no runner reads), `state/paper/o4_radar_history.json`, `state/paper/o4_manipulation_alert_status.json` (each poll), `data/recorders/o4_manipulation_alerts.jsonl` (append only when a verdict changes) | ~0.4 KB per verdict change, plus files that are overwritten; err log capped at 8 MB x 2 | per poll, HL `metaAndAssetCtxs` (weight 20) and `l2Book` for 10 coins with up to 2 aggregation re-reads each (weight 2). That is about 40-80 weight a poll, or **160-320 of the 1,200-a-minute HL IP budget**, at research priority |

- **Started when:** keepalive runs (startup, then every 15 minutes), the PC is not handed over, packages are not being installed,
  `state\o4_shadow\STOP` is absent, and no python process in this checkout already runs
  `apex.liq_desk.o4_alert_writer --allow-network --loop`.
- **Why 15 s and not the default 10 s:** this is shadow calibration. 15 s is the writer's own upper bound, so it still meets the
  gate's 30 s rule, and it uses a third less HL weight. Arming at 10 s stays the owner's own act.
- **`--coins`:** not passed, so it uses the writer's default watch list (BTC, ETH, HYPE, SOL, ZEC, XRP, NEAR, ENA, DOGE, SUI).
  **Owner decision:** before arming, pass the runner universe, because an unwatched coin is only screened for the 5 % hard
  divergence.
- **Stop it:** create `state\o4_shadow\STOP` so keepalive will not restart it. Then stop the python process whose command line
  holds `apex.liq_desk.o4_alert_writer` (it runs in the keepalive task's session, see the session-loop notes). To remove it,
  revert the keepalive block.
- **Arming is not here.** It stays the owner's own act, in the order set in `docs/pending/W61_A11_LIQ_ORACLE_SHADOW.md`:
  1. Set `APEX_O4_ALERT_WRITER_ARM=WRITE_LIVE_O4_ALERT`.
  2. Run with `--arm-live --live-path <file>`.
  3. Set the runner's `APEX_MANIPULATION_ALERT_PATH` (Lane B B4, testnet first).

## Recorders found but NOT scheduled (blocked; nothing guessed)

| Recorder | Why it is not scheduled | Unblock |
|---|---|---|
| M8 listing recorder (`apex/meme_desk/listing_recorder.py`, LB8) | The CLI makes one poll per source and exits. `prev_poll_received_ms` lives in the process only, so in a fresh process every row has `backlog = True`, and `latency_rows` drops backlog rows. A task at Task Scheduler's 1-minute floor would record notices but never measure latency, which is the point of M8. LB8 asks for 10-15 s. | A Lane A PR adds a `--loop --interval-s` mode (one process, prev-poll kept). Then a small Lane B PR adds one keepalive line: `apex.meme_desk.listing_recorder --network --loop --interval-s 15`, output `data/notices/listings_m8.jsonl`. |
| Meme shield outcome labeller (`apex/meme_desk/shield_outcomes.py`) | A library only, with no `main`/CLI. `label_dead_at_24h` also needs LB11's terminal pool probe, and calibration needs 1,000 mints from a live launch feed (B-FEED). | A Lane A CLI that writes calibration rows (after LB11 / B-FEED), then a daily task. |
| TWAP event counter (`apex/twap_event_counter.py`) | Not on `feat/agent-desk`: PR #544 is still open. It is count-only, prints to stdout and writes no file, and its intended caller is the Stage 1 soak (`stage1_dry_run_soak.py`). A `pythonw` task would produce nothing. | After #544 merges, call it from the soak, or have a Lane A change give it an `--out` file and then add a daily task. |

## Tests

`tests/test_w62_recorder_schedule.py`:

- **Existing tasks:** the 11 existing tasks are pinned exactly (description, action, triggers, settings, principal). Exactly the
  six new tasks are added.
- **New tasks:** each one's exact argument, triggers, settings and limit are checked. Every flag must exist in the module's own
  argparse, and each module must declare its shadow flags.
- **Schedule and arming:** the hourly minutes must be unique. No `*_ARM*` assignment, `WRITE_LIVE_O4_ALERT`, `--arm-live` or
  `--live-path` may appear in either launcher.
- **Keepalive:** the O4 block's shadow-only shape is checked, and the change is insert-only against `origin/feat/agent-desk`.
- **Dry run:** the guards are checked as text. On unelevated Windows the real `-WhatIf` run must list every new task.
