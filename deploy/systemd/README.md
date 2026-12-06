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
