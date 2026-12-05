# Running the Hyperliquid side on a server

Why: the owner's PC was asleep 142 of the last 336 hours and shut down unexpectedly 7 times in 14 days, 5 of them blue screens. Market data missed then is gone for good, and the runner's limits cannot act on a stopped PC. For the real-money pilot the same holds for its stops (docs/ARCHITECTURE_REVIEW.md section A).

**Status, 2026-11-17: prepared, not rented.** No server exists, no account was created, nothing was deployed. The compose file passes `docker compose config --quiet` for every profile (always with `--quiet`: without it the mainnet profile prints the key). The image has never been built or run on a Docker engine (see docs/CONTROL_ACCEPTANCE.md), and the code changes the real-money service was waiting for landed on 2026-11-17 (listed under "Real money on the server"); none of it has run on a server. The changes of 2026-11-18 (the quiet-alert service, healthchecks, `reports/`, the required `APEX_HOST_ID`, the pinned `requirements.lock`) were checked by parsing the file with a YAML loader and running the healthcheck commands outside a container; `docker compose config` was not run on them (no Docker engine where they were made).

## What runs

With no profile, `docker compose -f deploy/compose.yml up -d --build` starts six continuous services, each with a restart policy. A one-shot `owner` step runs first and hands `data`, `state`, `logs` and `reports` to the services' user, since folders made or copied as root on a server are otherwise not writable and the recorder would crash-loop:

- `recorder`: the market tape. No keys, no orders.
- `tick`: each hour, paper scoring, the paper runner, and the health checks.
- `watch`: five-minute limits between hourly passes, sharing the runner lock.
- `outcome-trades`: public outcome trade capture.
- `outcome-books`: ten-minute public outcome book snapshots and scoring.
- `quiet-alert` (since 2026-11-18): the dead-man on an armed real-money loop. It tells the owner when the `mainnet` service has gone quiet for 12 minutes. Reads state files, sends alerts, holds no key; does nothing while nothing is armed. On the PC the keepalive task runs the same watcher.

Every continuous service has a healthcheck, shown by `docker compose -f deploy/compose.yml ps` as healthy or unhealthy: the loops by the lock they hold while alive (`python -m apex.singleton held <name>`), the recorder by a tape file written in the last 15 minutes, the tick by `state/fund/hl_tick.json` (written after every pass) being under 2.5 hours old, the app by an answer on its port. Docker does not restart an unhealthy container by itself; a process that exits is restarted by the restart policy, and the hourly status alerts cover the rest. The tick also records a step that raised in `state/fund/health.json` (`failed_steps`), as the PC's `fund_tick` does, so the status check alerts on it (its text says "read logs/fund_tick.log"; on the server read `docker compose -f deploy/compose.yml logs tick`). Since 2026-11-18 the tick also runs the PC tick's readiness, notices and daily summary steps, and the estate refresh before the stack passes.

`reports/` is mounted too, so the daily report, the ledger's online check and the evidence copy's logs stay on the server's disk.

**`APEX_HOST_ID` is required.** `deploy/.env` must hold `APEX_HOST_ID=<this server's own name>` (for example `tokyo-1`); compose refuses every command without it. It is the name an arming is recorded under. Until 2026-11-18 it defaulted to `apex-server` everywhere, so a second server built from the same files would have carried the first one's name, and the rule that an arming belongs to the machine it names could not tell the two apart. Give each server a name used nowhere else, and never change it while armed.
Four more services exist and never start unless a profile names them:

| Profile | Service | What it is | Key |
|---|---|---|---|
| `mainnet` | `mainnet` | The real-money loop: a full pass hourly at :25, limits every 5 minutes. Trades only once armed on this server. | The agent key, from an env file on the server |
| `app` | `app` | The Control Center on the server's state: where the server's loop is armed, disarmed, halted and flattened. | None |
| `twin` | `twin` | The twin-listing arbitrage executor, on paper (`python -m apex.live.twin_exec --paper --loop`). Needs `apex/live/twin_exec.py` to have landed. | None |
| `fullrate` | `fullrate` | Full-rate quotes from Hyperliquid and Binance for the speed study (`python -m apex.fullrate --loop`). Needs `apex/fullrate.py` to have landed. | None |

Set `APEX_STACK_TESTNET` only when a specific stack copy is authorized; the tick owns its hourly pass and the watch checks its limits using the same scoped testnet identity. Do not add another `stack_testnet --loop` container against the same state. Only tick and watch receive testnet credentials.

## What to rent

Any small Linux server with Docker and the compose plugin, in Tokyo: 2 CPUs, 4 GB of memory, **400 GB of disk**, x86_64.

Disk, corrected 2026-11-18: this README said 80 GB from an early 0.1 GB a day. Measured on the PC since the stock and index markets joined, recorded data grows **about 1 GB a day** (docs/HL_EDGE.md), so 80 GB fills in under three months. Plan 400 GB for a year with headroom, or a smaller disk only together with the pruning below and a check of `Disk free` in the status every week. The `fullrate` profile adds up to 1.5 GB a day kept 21 days (about 32 GB at most). The status check alerts below 20 GB free, where the recorder stops itself.

### Disk: compaction and pruning

Two steps, both from the `apex` folder on the server, both safe to repeat:

1. **Compact** closed days (lossless, docs/TAPE_COMPACTION.md). It keeps every original under `data/hl/_before_compact`, so at first it uses more disk, not less:
   ```
   docker compose -f deploy/compose.yml exec -T tick python -m apex.compact --root data/hl/outcomes/trades --format jsonl --apply --min-age-days 2 --backup data/hl/_before_compact/outcomes_trades
   docker compose -f deploy/compose.yml exec -T tick python -m apex.compact --root data/hl/tape --apply --min-age-days 2 --backup data/hl/_before_compact/tape
   ```
2. **Prune** the kept originals once they are older than N recorded days (default 30, never under 7) and their compacted copy exists (`scripts/prune_data.py`; a dry run without `--apply`). Raw outcome trade `.jsonl` files and tape hours whose `.jsonl.xz` / recompressed / `.parquet` copy is in place are the only things it deletes:
   ```
   docker compose -f deploy/compose.yml exec -T tick python scripts/prune_data.py --days 30            # what would go
   docker compose -f deploy/compose.yml exec -T tick python scripts/prune_data.py --days 30 --apply
   ```
   As a weekly cron line on the host (`crontab -e`), after the compaction lines above:
   `30 3 * * 0 cd ~/apex && docker compose -f deploy/compose.yml exec -T tick python scripts/prune_data.py --days 30 --apply >> logs/prune.log 2>&1`

Pruning removes only duplicates of what compaction already holds, so the history still grows by the compacted size (about 40 to 95 % of the raw size depending on the kind, docs/TAPE_COMPACTION.md). It slows the growth; it does not stop it.

Why Tokyo: Hyperliquid's validators are there, so a read takes about 5 ms instead of 126 ms from Bali (ARCHITECTURE_REVIEW). Uptime is the reason; latency is the by-product.

On AWS, read from AWS's own pages on 2026-11-17:

- The region is **Asia Pacific (Tokyo), code `ap-northeast-1`**. It is enabled by default (no opt-in) and has 4 Availability Zones. [AWS Regions](https://docs.aws.amazon.com/global-infrastructure/latest/regions/aws-regions.html)
- **`t3.medium` is 2 vCPUs and 4 GiB**, x86_64. It is a burstable type: a baseline CPU share, bursting on CPU credits. [EC2 general purpose specifications](https://docs.aws.amazon.com/ec2/latest/instancetypes/gp.html) If the hourly scoring pass (about 15 minutes of CPU) runs it out of credits, move to a non-burstable 2-vCPU type.
- Not checked: prices, and whether a given type is offered in every zone. Look in the console before choosing.

x86_64 rather than ARM because the image installs wheels only (`--only-binary :all:`) and that set has only ever been installed on x86_64. The pinned set (`requirements.lock`) was made without network, so whether each version has a manylinux wheel was not checked where it was made: run `python scripts/check_lock_wheels.py` on a machine with internet before the first build, and after every new lock.

Check first that Hyperliquid may be used from the server's country. This was not checked for Japan.

Network: no inbound port needs to be open to the internet for the default, `mainnet`, `app`, `fleet`, `frontier-refresh`, or `telegram-killswitch` profiles — nothing in those profiles publishes a port; reach the server over Tailscale (below) and close public SSH once that works. **Exception (`commercial-terminal` profile only):** when running the public commercial APEX TERMINAL edge (`caddy-terminal`), open inbound HTTP/HTTPS only with `sudo ufw allow 80,443/tcp` while keeping port `8766` (and `8765`) strictly loopback-only.

## Set it up

The repo is private on GitHub, so cloning there would put a GitHub login on the server. A bundle avoids that. A bundle holds committed files only: no `state/`, no `.env`, no key. From the PC, on the branch to run:

```
git bundle create apex.bundle HEAD
scp apex.bundle <server>:
ssh <server> "git clone apex.bundle apex && mkdir -p apex/data"
```

Keep one copy of the repo on the server. Compose names its project after the folder (`deploy`), so running compose from a second copy would take over the first copy's containers.

### Moving the state from the PC

Stop the PC's loops first when the testnet copy or a real-money loop is running there (their state must not change while it is copied, and one account must never have two loops). Paper alone may overlap for an hour.

`state/` on the PC holds things that must not travel. Pack it without them:

```
tar -czf state.tgz --exclude=state/HANDED_OVER.json --exclude=state/mainnet/run.ps1 --exclude=state/testnet/run.ps1 --exclude=state/mainnet/ARMED --exclude=state/mainnet/ARMED.host --exclude=state/mainnet/arm.key --exclude=state/mainnet/server_key.json --exclude=state/locks --exclude=state/app/token --exclude=state/app/remote.json state
tar -tzf state.tgz | findstr /R "run\.ps1 arm\.key"
```

The second line must print nothing. What is left out, and why:

- `run.ps1` (both): the PC's launchers, which hold keys. Every container sees `state/`, so a launcher copied there would put a key in all of them.
- `ARMED`, `ARMED.host`: arming never travels. A server is armed on the server.
- `state/mainnet/arm.key`, `server_key.json`, `locks`, `app/token`, `app/remote.json`: per-machine secrets and runtime state (each machine generates its own).

Then:

```
scp state.tgz <server>:
ssh <server> "tar -xzf state.tgz -C apex && rm state.tgz"
scp -r data/hl <server>:apex/data/      # includes data/hl/xyz. Without it, run python -m apex.hl_xyz download there once, or the builder market books stay off
```

The exclusions were tested with GNU tar; Windows ships a different tar, so the `findstr` check is not optional. Delete `state.tgz` on the PC afterwards.

Start it, on the server, from the `apex` folder. First name the server (once; see "What runs"):

```
echo "APEX_HOST_ID=tokyo-1" >> deploy/.env
docker compose -f deploy/compose.yml up -d --build
docker compose -f deploy/compose.yml exec tick python -m apex.hl_status
```

The first scoring pass takes about 15 minutes, as it paces its requests. The hour's limit check runs before it, and a score that hangs is killed after 45 minutes, so scoring cannot delay the limits.

### The fleet host lease (`state/paper/fleet_owner.json`)

The MEV fleet supervisor (`deploy/fleet_supervisor.mjs`) records which host owns a `state/paper` folder in
`state/paper/fleet_owner.json`: the host id, boot id, pid namespace and a heartbeat. The host id is `APEX_FLEET_HOST_ID`.

- **Set an explicit fleet host id on every host (#645).** The unit's `APEX_FLEET_HOST_ID=%H` is only the **disarmed default**:
  `%H` is the machine hostname, which a cloned VM image keeps. With any bot armed, the supervisor refuses to start (exit 2)
  when `APEX_FLEET_HOST_ID` is missing or equals the machine hostname. Install the drop-in with this host's own id, one that
  is not its hostname (for example `tokyo-mev-1`):

  ```bash
  sudo install -d -m 755 /etc/systemd/system/apex-mev-fleet.service.d
  sudo install -m 644 deploy/systemd/apex-mev-fleet.service.d/host-id.conf.example \
    /etc/systemd/system/apex-mev-fleet.service.d/host-id.conf
  sudoedit /etc/systemd/system/apex-mev-fleet.service.d/host-id.conf   # replace REPLACE_WITH_UNIQUE_HOST_ID
  sudo systemctl daemon-reload
  ```

  The template's placeholder `REPLACE_WITH_UNIQUE_HOST_ID` and the generic names `localhost`, `ubuntu`, `debian` and
  `apex-server` are refused whether armed or not. A second host or a cloned image gets a new id **and** its own keys.
- **One-off migration to the explicit id.** A lease written under the hostname (what the unit's `%H` disarmed default resolves to) belongs to a different
  host id, so after you set the explicit id the supervisor refuses it (exit 2, "this state root is leased to fleet host …").
  Stop the old supervisor first (`sudo systemctl stop apex-mev-fleet`), then delete `state/paper/fleet_owner.json` on this host
  and start again. Do this once, on the host that owns the state, never while its fleet may still run.

- A `state/` copied to another host carries the first host's lease. The supervisor there refuses to start (exit 2) instead of
  running a second fleet on the same keys. That is the point of the lease: do not work around it.
- **Taking over from a retired host:** stop the old host's fleet first, then delete `state/paper/fleet_owner.json` **on the new
  host**. Never delete it on a host whose fleet may still run.
- A lease of the same host id from another boot is retried until its heartbeat is old (a reboot moments ago, or two machines
  sharing one id). Give every host its own id.
- The Stage 1 soak (`python3 -m apex.stage1_dry_run_soak preflight`) reads the lease in its state root and refuses a
  mismatch before it starts anything, instead of failing mid-soak with `SUPERVISOR_EXITED:2`.

### Starting with empty `data/` (paper-only server)

If you stand up a fresh paper-only server without copying `data/hl` from the PC first:

1. Seed the market metadata and historical pair lists once before expecting trend/ML books to score:
   ```
   docker compose -f deploy/compose.yml exec -T tick python -m apex.hl_data market
   docker compose -f deploy/compose.yml exec -T tick python -c "from apex import hl_search2; hl_search2.fetch_pairs()"
   ```
2. `xs_ml_net` needs either the frozen model `state/fund/hl_shadow/xs_ml_net.joblib` or the historical `data/universe/*.parquet` panel (otherwise its score reports missing universe data and leaves the other books unaffected).
3. To start paper books with full history immediately without copying any keys or private `state/`, unpack a read-only `data/hl` snapshot into `apex/data/hl`.

## Alerts

A server has no screen. Set `APEX_ALERT_URL` in `deploy/.env` to anything that takes a plain POST, such as a private [ntfy](https://ntfy.sh) topic with a long random name, and put its app on your phone. Treat the name like a password: anyone who has it can read the alerts. Without this, problems reach only `logs/hl_alerts.log` and the status view. (A topic set on the PC app's Phones page travels with `state/` and works on the server too.)

Those alerts run on the server, so they cannot say the server itself has stopped. For that, set `APEX_HEARTBEAT_URL` to a dead-man check that alerts when its pings stop, such as a free [healthchecks.io](https://healthchecks.io) check with a period of 1 hour and a grace of 1 hour, connected to the same ntfy topic. The tick pings it after every hourly pass.

## Testnet

**Not before the handover.** Until the PC has been handed over ("After it is running" below), start the server with `APEX_HL_CORE_TESTNET=0`
and no testnet lines (the compose default), and with `APEX_TICK_MESSAGES=0` (also the default): the PC still trades the testnet account
and sends the owner's notices and daily summary, and one account must never have two machines, nor the owner two copies of each message.

Then, create a root-owned mode-600 testnet credential file **outside the repo and `deploy/.env`** (matching `/etc/apex/mainnet.env`), using a wallet made only for testnet:

```
sudo install -d -m 700 -o root -g root /etc/apex
sudo install -m 600 -o root -g root /dev/null /etc/apex/testnet.env
sudoedit /etc/apex/testnet.env
```

Put the two testnet credential lines inside `/etc/apex/testnet.env`:

```
HL_TESTNET_ADDRESS=...
HL_TESTNET_KEY=...
```

And in `deploy/.env` on the server (never in the repo or in chat):

```
APEX_HL_CORE_TESTNET=1
APEX_TICK_MESSAGES=1        # the server is now the primary: it sends the notices and the daily summary and writes the forward ledger
```

and `sudo docker compose -f deploy/compose.yml up -d` to apply it. (`tick` and `watch` read `/etc/apex/testnet.env` via optional `env_file:` so paper-only servers do not need the file.)

**The forward ledger has one writer** (audit Y03, 2026-11-21). Until `APEX_TICK_MESSAGES=1` the server's tick does not append to
`state/ledger` (its `ledger` step reads "off: not the primary machine"; the status view says the ledger has not written, which is true).
The PC's hourly task keeps writing it until `pc_handover.bat` disables that task (a pass already running finishes its hour, so wait until
`state\fund\tick.lock` is gone on the PC), so the server's copy is behind by those hours. Just before setting the flag: after the handover, copy `state/ledger` from the PC again (`tar -czf ledger.tgz state/ledger` on the PC, unpack
over the server's `state/ledger` with the services stopped), then run `python -m apex.fund.ledger_verify state/ledger` on the server and
check that its "Newest line" hash is the PC's. Two machines appending to copies of one chain make two time-stamped continuations of the
same record, and an outsider cannot tell which one is the record.

## After it is running

One record only, and one machine per account. Once the server's status view reads healthy, on the PC double-click **`deploy\pc_handover.bat`** (it asks for administrator rights). It:

- refuses while the PC is armed for real money or its mainnet loop runs (flatten and disarm first: "The order" below);
- takes the runners' state lock (both its token file `.lock` and the operating-system lock on `.lock.os.lock`, opened and locked even before the engine has made it), waiting up to 15 minutes for a pass placing orders; if it cannot, it exits having changed nothing;
- writes `state\HANDED_OVER.json` first, then disables the PC tasks the server replaces (APEX keepalive, APEX fund, APEX recorder, and APEX outcomes / outcome trades / fullrate where installed), stops the running recorder, outcome and fullrate tasks (never a running fund pass), waits up to 2 minutes for a keepalive run in progress to end, and stops the PC's testnet copy, five-minute watch and the outcome and full-rate recorders keepalive started (only a process `apex.singleton` reports alive), then lets the lock go. The marker is saved again after each task it disables.

While `state\HANDED_OVER.json` is there the PC's keepalive starts neither loop and makes no evidence copy, "APEX Install Tasks.bat" installs no trading task, and `scripts/evidence_backup.py` refuses to push from the PC (the server's copy is the live one).

The Control Center and the crypto paper book keep running on the PC; the paper book (`scripts/paper_tick.py`) does not run on the server. `deploy\pc_handover_undo.bat` gives the PC its role back, after the server has been stopped the same way and its state copied back.

Copy the tape back to the PC when research needs it. A gap between the PC's last tape and the server's first cannot be filled.

## Backups off the server

The server is one disk at one provider. Two copies leave it:

1. **The evidence copy** (`state/`, the forward record) runs on the server as it ran on the PC, hourly from 02:00 UTC until the day's copy succeeds, from the host's cron (the image has no git, and the script needs only Python's standard library and git, which the host has). Push it to a **separate private repository** made for it (for example `apex-evidence`) with a **deploy key that has write access to that repository only**, so the server never holds a credential for the code. Then on the host:
   ```
   ssh-keygen -t ed25519 -N "" -f ~/.ssh/apex_evidence          # add ~/.ssh/apex_evidence.pub as a write deploy key of the evidence repository
   # crontab -e:
   5 * * * * cd ~/apex && GIT_SSH_COMMAND="ssh -i ~/.ssh/apex_evidence -o IdentitiesOnly=yes" APEX_EVIDENCE_REMOTE=git@github.com:<owner>/apex-evidence.git APEX_EVIDENCE_DIR=$HOME/apex-evidence python3 scripts/evidence_backup.py --push --if-due >> reports/evidence/$(date -u +\%F).txt 2>&1
   ```
   Its result is `state/app/backup_status.json` (the contract is in the script's docstring); a file over 50 MB, a push that fails, or a copy with more than 20 % fewer files than the last one is reported there, and the last of these is refused unless `state/app/BACKUP_FORCE` exists. If the PC's evidence branch was in the code repository, seed the new repository from it once (`git push git@github.com:<owner>/apex-evidence.git origin/evidence:refs/heads/evidence` from the PC), so the server's first copy is compared against it.
2. **The tape** (`data/hl`) is too large for git. Copy it to storage at another provider (for example `rclone sync data/hl remote:apex-tape` weekly, or the provider's own snapshot product); without it a lost server loses the market history, which cannot be downloaded again.

## The app, over Tailscale

The app reads the `state/` folder of the machine it runs on and nothing else. The PC's app cannot show the server's state, and a synced copy on the PC is not offered on purpose: its Halt, Flatten and Disarm buttons would write to the copy and do nothing on the server. So the server runs its own app, and the PC and the phones open it through the owner's private Tailscale network. It still listens on 127.0.0.1 only.

1. Install Tailscale on the server and sign it in to the same tailnet as the PC and the phones.
2. Start the app: `docker compose -f deploy/compose.yml --profile app up -d app`. It listens on port 8766 (not the PC app's 8765).
3. Serve it inside the tailnet, with the same command the PC's Phones page runs: `sudo tailscale serve --bg http://127.0.0.1:8766`.
4. Tell the app its tailnet name, since it answers no other host name. On the server, write `state/app/remote.json`:
   `{"on": true, "hosts": ["<server>.<tailnet>.ts.net"]}`
   (The Phones page's own button cannot do this on a server: the container has no Tailscale program.)
5. Open `https://<server>.<tailnet>.ts.net/?t=<token>`, where the token is the content of `state/app/token` on the server. Treat that link like a password. Team links made on the PC travel in `state/app/viewers.json` and stay view-only.

Without step 3 and 4, from the PC only: `ssh -N -L 8766:127.0.0.1:8766 <server>` and open `http://127.0.0.1:8766/?t=<token>`.

After the move the two apps are different things: the server's shows what is live; the PC's shows the PC's own (now stopped) copy. Arm, halt and flatten in the server's.

Checked on 2026-11-17, outside a container: the app starts from the files the image holds, answers on loopback, refuses any other host name, and answers the tailnet name once `remote.json` names it. Not checked: a real container, a real tailnet. Its Go live page still words the key step for the PC ("Key launcher ... run.ps1"); on a server the key step is the env file below.

## Real money on the server

Nothing here is needed for paper or testnet. Do none of it until the owner has decided to place the key on a server.

### What must land in code first

Found on 2026-11-17 while preparing this. **All four landed in code the same day** (`apex/singleton.py`, `mainnet.key_in_place`, `scripts/hl_tick.py`, the machine name in `ARMED`), so the `mainnet` profile is no longer inert by construction: what stands between this file and real orders is the env file, the owner's entries in the server's app, and arming. They are kept here as what the server path depends on. The compose service for the quiet-loop watcher (`quiet-alert`) was added on 2026-11-18; before it, a server's hourly tick was the only thing that noticed a quiet armed loop.

1. `python -m apex.live.mainnet --loop` stops with `ValueError: unknown loop 'mainnet'` before its first pass, on any machine: `apex/singleton.py` does not list `mainnet`.
2. The readiness item "Key launcher in place" looks for `state/mainnet/run.ps1`, the PC's launcher. A server has the env file instead. Do not copy or create a `run.ps1` on the server to turn it green.
3. The server's hourly tick (`scripts/hl_tick.py`) does not run `stack_best`, `stack_dyn` or `stack_combo`, which the PC's `fund_tick.py` does. The pilot's twin is `stack_combo`: without it "stack_combo healthy on the testnet" goes stale within 2 hours, arming is refused, and an armed loop would only run its stops. The macro sleeve is also scored only by `fund_tick.py`.
4. Hardening: `mainnet.arm()` does not record which machine armed. The start guard below covers the server; the PC has no equivalent.

### The rule: one approved API wallet, on one machine

Two armed loops on one account would each trade toward the same book and double it. Files cannot fully prevent that across machines, so the lock is on the exchange: **the account has one approved API wallet, and its key exists on exactly one machine.** A loop without an approved key can sign nothing, whatever its files say, and its readiness check ("API wallet approved on the account") disarms it at its next look.

Hyperliquid's documentation (read 2026-11-17, [Nonces and API wallets](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/nonces-and-api-wallets)) says an existing named API wallet is deregistered when a new one is approved under a matching name, and recommends one API wallet per trading process. So: give the server its own new API wallet under the same name as the PC's. If the page will not reuse the name, remove the old wallet there first. Either way, check afterwards that the list shows one wallet. The same page says a wallet can expire: choose the longest validity offered and note the date, because an expired wallet disarms the loop with positions open.

### The key

Only the owner does this, in his own SSH session. The key is never typed into chat, the app, the repo or `deploy/.env`.

```
sudo install -d -m 700 -o root -g root /etc/apex
sudo install -m 600 -o root -g root /dev/null /etc/apex/mainnet.env
sudoedit /etc/apex/mainnet.env
```

Two lines, no quotes, no spaces:

```
HL_MAINNET_ADDRESS=0xYOUR_ACCOUNT_ADDRESS
HL_MAINNET_AGENT_KEY=0xYOUR_SERVER_API_WALLET_PRIVATE_KEY
```

`/etc/apex` is outside the repo, the image and any bundle, readable by root only (`ls -l /etc/apex/mainnet.env` shows `-rw------- root root`). Compose reads it when it starts the `mainnet` service, so that service is started with `sudo`. No other service receives it, and it is not mounted into any container. Never the main wallet's key: an API wallet can trade and cannot withdraw.

Two cautions: `docker compose --profile mainnet config` prints the key to the screen (use `config --quiet`), and anyone who can run `docker` on the server can read it with `docker inspect`. The server should hold nothing else and admit no one else.

### The order: stop there, confirm, then arm here

If the pilot has never been armed on the PC, prefer to keep it that way and let its first armed day be on the server: skip to step 5.

1. **Flatten on the PC.** PC app, Go live, Flatten. The PC loop closes everything at its next look (within 5 minutes). A book cannot be handed over open: arming anywhere needs an account with no positions.
2. **Confirm on the exchange.** On Hyperliquid's own page the account shows no positions and no open orders.
3. **Disarm on the PC**, wait for the "APEX Mainnet" window to print `"status": "off"` and end, then close it. Leave Flatten on at the PC: with it in place the PC cannot be armed again by mistake.
4. **Take the key away from the PC.** Approve the server's new API wallet as above, so the PC's is deregistered, and delete the key from `state\mainnet\run.ps1`. In the PC app, Check readiness now shows "API wallet approved on the account" red. That is the confirmation that the PC can no longer trade.
5. **Move the state** as above (the archive leaves `ARMED` and the launchers behind), start the five services and the app, and let the testnet twin run an hour.
6. **In the server's app**, Go live: enter the account address and the server API wallet's address, Save. Lift Flatten if it came across.
7. **Name this server.** In `deploy/.env` set `APEX_HOST_ID=` to a name no other machine uses (for example `tokyo-1`; never `apex-server`, the old shared default, which the loop now refuses). Its orders and protective stops carry this name, so another machine's on the same account are seen and HALT the loop.
   **Create the env file** (above), then `sudo docker compose -f deploy/compose.yml --profile mainnet up -d mainnet`. `sudo docker compose -f deploy/compose.yml logs mainnet` shows `mainnet start is waiting: mainnet is not armed`.
8. **Arm in the server's app**: Check readiness, Dry run, all green, type the arm phrase. Within 15 seconds the log shows `armed on <your APEX_HOST_ID>: starting the mainnet loop`. The first full pass is at the next :25 (or at once, if it is past :25 and this hour has had none).

Going back to the PC, or to another server, is the same eight steps in the other direction.

Two checks guard a move. **Arming waits** while protective stops placed by the other machine still rest on the account (readiness line "No other machine's stops resting on the account"): Flatten on that machine, or cancel them on app.hyperliquid.xyz: a disarm from the app leaves its stops resting. A failed read of the open orders shows as its own line, "Open orders could not be read: check again". **Once armed**, every pass reads the account's fills of the last 6 hours, but only those after this machine's `ARMED` time and after it began recording the order ids it sends (`state/mainnet/sent_cloids.jsonl`, 7 days). A fill in that window under an id this machine did not send (another machine's, or an older copy of the loop) writes HALT and alerts. So the old machine's last orders, made before you armed here, never halt the new one; any order it sends after you armed here does. Fills without an id (yours, by hand) are never flagged.

### What the start guard does (`deploy/mainnet_start.py`)

The `mainnet` service does not start the loop directly. It waits, and its log says for what:

- `APEX_HOST_ID` must be set, and not to `apex-server` (the old default every server shared). The loop refuses the same, and its order and stop ids carry this name: a fill on the account under another machine's name writes HALT and alerts;
- the env file's key must be the API wallet the server's app names (and not the account's own key). The loop checks this again before it builds the exchange, on the PC too;
- the account must be armed, **on this server**. An `ARMED` file is accepted when the guard sees it within 10 minutes of its own timestamp, and is then pinned to this host in `state/mainnet/ARMED.host`. An `ARMED` that arrived with a copy of another machine's state has no pin and is refused until the owner disarms and arms again here.

A restart, a crash or a reboot of an armed server finds its pin and starts the loop at once. If the service was down for more than 10 minutes when the owner armed, it asks for a disarm and a new arming; the account is still flat then.

What it cannot see: **a clone.** A disk snapshot or machine image of an armed server holds the env file, `ARMED` and the pin, and would start a second armed loop when booted. (Its orders would carry the same `APEX_HOST_ID`, so the foreign-fill check cannot tell the two apart either.) Disarm before imaging the server, and never boot a copy of it.

### Stopping

`sudo docker compose -f deploy/compose.yml --profile mainnet stop mainnet` stops the loop and **leaves its positions open with nothing managing them**. To take risk off, use Flatten in the server's app while the loop runs, and stop it after the account is flat. Halt stops all orders, including closing ones.

## The optional loops

```
docker compose -f deploy/compose.yml --profile twin up -d twin
docker compose -f deploy/compose.yml --profile fullrate up -d fullrate
```

Both are public data only and hold no key. `twin` is paper: it has no testnet or mainnet venue. Each fails to start (and restarts in a loop, harmlessly) until its module is in the image, so start them only after those lanes are merged and the image is rebuilt.

## Wave 44-B / Wave 57 opt-in operations profiles

Four more services sit in `deploy/compose.yml` behind their own profiles. None starts unless its profile is named, none takes a trading key and none places an order. `frontier-refresh` and `telegram-killswitch` mount `state/mainnet` read-only on top (Audit Y07 / H-03), `fleet-supervisor` is built from the self-contained `fleet` image target (supervisor, 11 bots, compiled `contracts/`, Linux `apex_napi` addon and `mev_bot`'s `npm ci --omit=dev` baked in) and mounts ONLY `../state/paper` read-write (never `deploy/.env`, `mev_bot/.env`, `state/mainnet`, or `state/app`), and `caddy-terminal` mounts no APEX state at all. None uses a required `${VAR:?}`, because one would block `up` for the six default services; each fails closed at its own start instead.

| Profile | Service | What it is | Needs |
|---|---|---|---|
| `frontier-refresh` | `frontier-refresh` | `python -m scripts.refresh_live_master_app --fast-public-only` every 30 minutes: public feeds, couplings and the intel roll-up only. The full 51-stage refresh is not run here. | Nothing |
| `telegram-killswitch` | `telegram-killswitch` | The owner's phone halts the fleet (`/halt all`, `/halt <desk or bot>`) and reads `/status`. It never arms, never orders and never clears a HALT. | Root-owned chmod 600 `/etc/apex/telegram.env` (`APEX_TELEGRAM_BOT_TOKEN`, `APEX_TELEGRAM_OWNER_CHAT_ID`; compose refuses to start without it) |
| `fleet` | `fleet-supervisor` | The eleven zero-capital bots under `deploy/fleet_supervisor.mjs`, with all 12 `*_ARMED` flags pinned to `0`. `APEX_FLEET_ONLY` picks this host's bots (Tokyo 9, Solana 2). | Nothing to install on the host (the image already ran `npm ci --omit=dev`); set approved read-only RPC vars in `deploy/.env`, and any per-host secret in the optional root-owned `/etc/apex/mev-fleet.env` |
| `commercial-terminal` | `app` + `caddy-terminal` | Caddy in front of the `app` loopback listener (`127.0.0.1:${APEX_APP_PORT:-8766}`), serving only the licensed read-only routes (`deploy/COMMERCIAL_TERMINAL_DEPLOYMENT.md`). It mounts no APEX state. | `APEX_TERMINAL_DOMAIN`, non-loopback `APEX_TERMINAL_ORIGIN_HOST` (private Tailscale DNS name; refuses empty or `127.0.0.1`/`localhost`), and `sudo ufw allow 80,443/tcp` (all other profiles need zero inbound ports) |

`--profile fleet` needs no host `npm ci`. Only the systemd path (`apex-mev-fleet.service`, which runs the checkout directly) needs `mev_bot`'s production runtime dependencies installed on Tokyo first (so the HyperEVM keeper finds `ethers`):

```
npm --prefix mev_bot ci --omit=dev
```

For `--profile telegram-killswitch` (Docker or systemd), create the root-owned mode-600 env file outside the repo:

```
sudo install -d -m 700 -o root -g root /etc/apex
sudo install -m 600 -o root -g root /dev/null /etc/apex/telegram.env
sudoedit /etc/apex/telegram.env   # APEX_TELEGRAM_BOT_TOKEN=... and APEX_TELEGRAM_OWNER_CHAT_ID=...
```

For `--profile commercial-terminal`, open inbound TLS ports (strictly for this profile; all other profiles require zero inbound ports), set `APEX_TERMINAL_DOMAIN` and a non-loopback `APEX_TERMINAL_ORIGIN_HOST` in `deploy/.env`, and start `app` + `caddy-terminal`:

```
sudo ufw allow 80,443/tcp
docker compose -f deploy/compose.yml --profile commercial-terminal up -d app caddy-terminal
```

Individual opt-in profile commands:

```
docker compose -f deploy/compose.yml --profile frontier-refresh up -d frontier-refresh
sudo docker compose -f deploy/compose.yml --profile telegram-killswitch up -d telegram-killswitch
docker compose -f deploy/compose.yml --profile fleet up -d fleet-supervisor
docker compose -f deploy/compose.yml --profile commercial-terminal up -d caddy-terminal
```

The same three long-running jobs also ship as hardened systemd units in `deploy/systemd/`, for a host without Docker. Each runs as the `apex` user with `NoNewPrivileges` and `ProtectSystem=strict`, keeps `state/mainnet` read-only (`ReadOnlyPaths=-/home/apex/apex-trading-system/state/mainnet`), and is changed only through a drop-in (`sudo systemctl edit <unit>`), never by editing the file:

- `apex-frontier-refresh.service` and `apex-frontier-refresh.timer`: the same fast public refresh, one pass every 30 minutes. Enable the timer, not the service.
- `apex-telegram-killswitch.service`: the phone kill switch, reading `/etc/apex/telegram.env`.
- `apex-mev-fleet.service`: the fleet supervisor with `APEX_FLEET_LIVE_ARMED=0`.

Both Python systemd units verify `.venv/bin/python` via `ExecStartPre=/usr/bin/test -x /home/apex/apex-trading-system/.venv/bin/python`. Create the virtualenv as `apex` before enabling them:

```
python3.13 -m venv .venv && .venv/bin/pip install --only-binary :all: -r deploy/requirements.txt -c requirements.lock
sudo install -m 644 deploy/systemd/apex-*.service deploy/systemd/apex-*.timer /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now apex-frontier-refresh.timer
```

Before starting the fleet on a host, run the Wave 46-A launch preflight from the repository root:

```
node deploy/tomorrow_golive_launch.mjs --dry-run-manifest --json
```

It is read-only. It checks the 18-file MEV launch lock and the pinned bytecode hash, the 11 bot entry points against the supervisor's fleet table, that every `*ARMED` flag ships as `0`, which RPC variable names are set (names only, never values), and the kill-switch wiring, then prints the per-host `APEX_FLEET_ONLY=... node deploy/fleet_supervisor.mjs` commands. Add `--host tokyo` or `--host eu-us` for one host. Exit 0 means safe and disarmed (owner inputs may still be missing; see its warnings), 1 means a safety violation, 2 a usage error. Arming any bot remains the owner's decision.

## Recovery drill

Run drills 1 to 3 before any real money is on the server, and write the results into docs/CONTROL_ACCEPTANCE.md. None of them has been run: there is no server yet. If a result differs from what is written here, stop and do not arm.

1. **A process dies.** `sudo pkill -9 -f "apex.hl_recorder run"`, then `docker compose -f deploy/compose.yml ps`. Expected: the recorder is back within seconds, with a new start time.
2. **The server reboots.** `sudo reboot`. Expected: all five services (and any profile service that was running) are up again without anyone logging in, and `python -m apex.hl_status` reads healthy after the next hour.
3. **The state is restored somewhere else.** Back up `state/` with the same `tar` line as above, plus `data/hl/tape`, to a place that is not this server. Restore it into a scratch folder and verify the ledger without starting anything:
   `docker run --rm -v ~/apex-drill/state:/app/state:ro apex-hl python -m apex.fund.ledger_verify state/ledger`
   Do not run compose in the scratch folder: it would take over the real containers (see "Set it up").
4. **The mainnet service, unarmed.** With no env file, compose refuses to start it. With the env file and nothing armed, its log shows it waiting and no order is possible.
5. **The first armed hour, owner present.** `sudo pkill -9 -f "apex.live.mainnet --loop"`: expected, the log shows `armed on ...: starting the mainnet loop` again within seconds and the next 5-minute look runs. Press Halt in the server's app: the loop's line reads `halted`. Lift it.

**If the server is lost while armed** (provider failure, no answer):

1. Positions stay open and nothing local manages them. Open Hyperliquid on the phone or PC and look.
2. Close them by hand there. Arming a new loop needs a flat account anyway, and restoring an armed book from an older backup onto a new machine has not been exercised.
3. Replace the API wallet on the exchange before anything else is armed. A "lost" server that comes back still holds its key, `ARMED` and pin, and would resume; with its wallet deregistered it can sign nothing and disarms itself.
4. Then rebuild at leisure: new server, restore the last backup, new env file with the new wallet's key, and the arming order from step 5.

## Stop or remove

```
docker compose -f deploy/compose.yml down
```

Compose refuses every command without `APEX_HOST_ID`, stopping included. If `deploy/.env` is missing or broken, stop with any name:
`APEX_HOST_ID=stop docker compose -f deploy/compose.yml --profile mainnet --profile app down`, or `docker stop $(docker ps -q)`.

Name any profile that is running (`--profile mainnet --profile app ...`) to be sure its service is included, and read "Stopping" first if the mainnet loop is armed.

## Not covered

- Hyperliquid's API being down: the limits can't act then, wherever this runs.
- The server's disk or provider failing: see "Backups off the server" and "If the server is lost while armed".
- Stops resting on the exchange: other work (SPEC lane L2). The quiet-loop alert is the `quiet-alert` service.
- Whether real money should run at all: that still needs the forward verdict, a passed testnet run and the owner's decision. This folder only makes the place ready.
