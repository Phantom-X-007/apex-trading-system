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
- The grace covers only a missing or stale reading. A malformed value or a balance under the floor halts the bot at once, grace or not.
- A bot that publishes no reading within the grace after a start is halted and stopped. It is not restarted until the owner deletes its `HALT`.
- Until the first reading arrives the status file and `/health` report the gas floor as breached, and the journal carries one `GAS_TELEMETRY_GRACE` event per start.

The config file must be readable by the fleet account. `/etc/apex` at mode `0700` hides it from `apex-mev`, and the supervisor then exits 2.
