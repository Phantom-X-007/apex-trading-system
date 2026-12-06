# Service accounts and credentials

Before installing these units, create separate system accounts with private primary groups.

```sh
for role in apex-mev apex-telegram apex-frontier; do
    getent passwd "$role" >/dev/null || sudo useradd --system --user-group --shell /usr/sbin/nologin "$role"
done
```

Verify each account has a distinct system UID and only its own group. Run Compose from a separate administrator account. Keep service accounts out of the Docker group and away from Docker socket ACLs.

Allow the accounts to traverse `/home/apex` and read and execute the checkout and virtualenv. Keep deployed code administrator-owned. On a private checkout, use named user ACLs on its code directories and interpreter paths. Keep all credentials outside the checkout.

Create `state/paper` before starting the fleet and Telegram units. Both accounts need directory write and traverse access there so Telegram can create the same `GLOBAL_HALT` and per-bot `HALT` files the fleet observes. On Linux with the `acl` package installed, use the following from the checkout.

```sh
sudo mkdir -p state/paper
sudo setfacl -m u:apex-mev:--x,u:apex-telegram:--x,u:apex-frontier:rwx state
sudo find state/paper -type d -exec setfacl -m u:apex-mev:rwx,u:apex-telegram:rwx,d:u:apex-mev:rwx,d:u:apex-telegram:rwx {} +
```

Grant named read access to existing status JSON files where needed. Keep frontier output directories writable for `apex-frontier`. Leave its access to `state/paper` and `state/mainnet` read-only. Recheck ACLs after restoring state or running Compose's ownership initializer.

Keep the existing `/etc/apex/fleet.env`, `/etc/apex/mev-fleet.env` and `/etc/apex/telegram.env` files root-owned at mode `0600`. Systemd reads each unit's `EnvironmentFile` before dropping privileges. Keep `/etc/apex` root-owned at `0700` and omit arming flags from credential files. For role-owned files read directly by an application, use mode `0600`, the corresponding service UID, and a private directory outside the checkout.

On systemd 247 or newer, use `LoadCredential` in a drop-in for bots that accept file-based keys. For example, for a Solana fleet host:

```ini
[Service]
LoadCredential=solana-keypair:/etc/apex/solana-keypair.json
Environment=APEX_SOL_KEYPAIR_FILE=/run/credentials/apex-mev-fleet.service/solana-keypair
```

Keep the source root-owned at mode `0600`. Systemd supplies the file to the fleet service. The fleet's children still share the fleet UID, so this isolates credentials between services. Telegram continues to read its two environment variables from its own mode-`0600` file.

# An armed bot's first gas reading

The supervisor halts an armed bot that has no fresh gas reading (`MISSING_TELEMETRY_FAIL_CLOSED`, or `STALE_TELEMETRY_FAIL_CLOSED` once the reading is over 180 s old). The reading comes from the bot's own status file, so with the default settings an armed bot is halted before its first start. The same happens on any restart more than 180 s after its last reading, and each time its `HALT` is deleted while no reading exists.

To let an armed bot start, the owner sets a grace period in the `--config` file that already carries `allowLive`:

```json
{"tunables": {"gasTelemetryGraceMs": 60000}, "bots": {"keepers_evm": {"allowLive": true}}}
```

- `0` is the default and keeps the strict behaviour. The maximum is `600000`.
- The grace covers only a reading that is absent or stale: no status file, a status file with no gas reading in it, or a timestamped reading over 180 s old.
- These halt the bot at once, grace or not: a malformed value, a status file that exists but is not valid JSON, and a reported balance under the floor, with or without a timestamp.
- A status file is called invalid only after three reads 4 ms apart all fail to parse, so a read that races the bot's own write does not halt a healthy bot. A file the supervisor cannot open at all counts as no reading.

The grace is one deadline per episode. An episode begins at the first start of an armed bot that has no valid reading, and ends when a valid reading arrives.

- A crash restart, a deadman restart or a restart of the supervisor does not begin a new episode. The deadline is kept on the monotonic clock and stored in `fleet_gas_grace/<bot>` under the fleet state root (`state/paper` by default), so setting the system clock back does not extend it. After a reboot an open episode counts as expired.
- When the deadline passes with no valid reading, the supervisor writes the bot's `HALT` and stops it. The bot stays halted.
- Only the owner begins a new episode: by deleting that `HALT` (with the supervisor running or stopped), by deleting `GLOBAL_HALT`, or by releasing a quarantine.
- A bot restarted while its previous reading is still fresh has the same single deadline, counted from its own start, to publish a reading of its own.
- A bot that has published a reading since its start and then loses it gets no grace. It is halted at once and stays halted until the owner deletes its `HALT`.

Worst case, with `G` the grace: an armed bot runs for at most `G` plus one tick (`tickMs`, 500 ms by default) without a valid gas reading, counted from the start that began the episode and across every restart in it. Then its `HALT` is written and the stop begins. The process is gone within `gracefulStopMs` (10 s by default) after that. A bot that drains inventory on a halt gets `ENTRIES_OFF` at the same moment and exits within its drain deadline.

The journal shows what happened:

| Event | Meaning |
|---|---|
| `GAS_TELEMETRY_GRACE` | An armed bot is running with no valid gas reading. Logged once per episode with `remaining_ms`, when the bot is actually started (or, for a bot restarted on its previous reading, when that reading is gone). A supervisor that restarts inside the episode logs it once more with `resumed`. |
| `GAS_FLOOR_RECOVERED` | The first valid reading arrived. The episode is over. |
| `GAS_TELEMETRY_GRACE_EXPIRED` | The deadline passed with no reading. The bot is halted. |
| `GAS_TELEMETRY_GRACE_RESET` | The owner cleared the halt. The next start begins a new episode. |
| `GAS_GRACE_WRITE_FAILED` | The deadline could not be stored. The bot gets no grace and is halted. |

Until the first reading arrives the status file and `/health` report the gas floor as breached.

The config file must be readable by the fleet account. `/etc/apex` at mode `0700` hides it from `apex-mev`, and the supervisor then exits 2.
