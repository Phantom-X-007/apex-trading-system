# Running the Hyperliquid side on a server

Why: the owner's PC was asleep 142 of the last 336 hours and shut down unexpectedly 7 times in 14 days, 5 of them blue screens. Market data missed then is gone for good, and the runner's limits cannot act on a stopped PC. For the real-money pilot the same holds for its stops (docs/ARCHITECTURE_REVIEW.md section A).

**Status, 2026-11-17: prepared, not rented.** No server exists, no account was created, nothing was deployed. The compose file passes `docker compose config --quiet` for every profile (always with `--quiet`: without it the mainnet profile prints the key). The image has never been built or run on a Docker engine (see docs/CONTROL_ACCEPTANCE.md), and the code changes the real-money service was waiting for landed on 2026-11-17 (listed under "Real money on the server"); none of it has run on a server.

## What runs

With no profile, `docker compose -f deploy/compose.yml up -d --build` starts five continuous services, each with a restart policy, exactly as before. A one-shot `owner` step runs first and hands `data`, `state` and `logs` to the services' user, since folders made or copied as root on a server are otherwise not writable and the recorder would crash-loop:

- `recorder`: the market tape. No keys, no orders.
- `tick`: each hour, paper scoring, the paper runner, and the health checks.
- `watch`: five-minute limits between hourly passes, sharing the runner lock.
- `outcome-trades`: public outcome trade capture.
- `outcome-books`: ten-minute public outcome book snapshots and scoring.

Four more services exist and never start unless a profile names them:

| Profile | Service | What it is | Key |
|---|---|---|---|
| `mainnet` | `mainnet` | The real-money loop: a full pass hourly at :25, limits every 5 minutes. Trades only once armed on this server. | The agent key, from an env file on the server |
| `app` | `app` | The Control Center on the server's state: where the server's loop is armed, disarmed, halted and flattened. | None |
| `twin` | `twin` | The twin-listing arbitrage executor, on paper (`python -m apex.live.twin_exec --paper --loop`). Needs `apex/live/twin_exec.py` to have landed. | None |
| `fullrate` | `fullrate` | Full-rate quotes from Hyperliquid and Binance for the speed study (`python -m apex.fullrate --loop`). Needs `apex/fullrate.py` to have landed. | None |

Set `APEX_STACK_TESTNET` only when a specific stack copy is authorized; the tick owns its hourly pass and the watch checks its limits using the same scoped testnet identity. Do not add another `stack_testnet --loop` container against the same state. Only tick and watch receive testnet credentials.

## What to rent

Any small Linux server with Docker and the compose plugin, in Tokyo: 2 CPUs, 4 GB of memory, 80 GB of disk, x86_64. The tape grew about 0.1 GB a day before the stock and index markets joined it. Expect about twice that, which is still about a year on 80 GB; the `fullrate` profile adds its own files under `data/fullrate` (it has a daily cap and 21-day retention; its size here is not measured).

Why Tokyo: Hyperliquid's validators are there, so a read takes about 5 ms instead of 126 ms from Bali (ARCHITECTURE_REVIEW). Uptime is the reason; latency is the by-product.

On AWS, read from AWS's own pages on 2026-11-17:

- The region is **Asia Pacific (Tokyo), code `ap-northeast-1`**. It is enabled by default (no opt-in) and has 4 Availability Zones. [AWS Regions](https://docs.aws.amazon.com/global-infrastructure/latest/regions/aws-regions.html)
- **`t3.medium` is 2 vCPUs and 4 GiB**, x86_64. It is a burstable type: a baseline CPU share, bursting on CPU credits. [EC2 general purpose specifications](https://docs.aws.amazon.com/ec2/latest/instancetypes/gp.html) If the hourly scoring pass (about 15 minutes of CPU) runs it out of credits, move to a non-burstable 2-vCPU type.
- Not checked: prices, and whether a given type is offered in every zone. Look in the console before choosing.

x86_64 rather than ARM because the image installs wheels only (`--only-binary :all:`) and that set has only ever been installed on x86_64.

Check first that Hyperliquid may be used from the server's country. This was not checked for Japan.

Network: no inbound port needs to be open to the internet. Nothing in the compose file publishes a port. Reach the server over Tailscale (below) and close public SSH once that works.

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
tar -czf state.tgz --exclude=state/mainnet/run.ps1 --exclude=state/testnet/run.ps1 --exclude=state/mainnet/ARMED --exclude=state/mainnet/ARMED.host --exclude=state/mainnet/server_key.json --exclude=state/locks --exclude=state/app/token --exclude=state/app/remote.json state
tar -tzf state.tgz | findstr run.ps1
```

The second line must print nothing. What is left out, and why:

- `run.ps1` (both): the PC's launchers, which hold keys. Every container sees `state/`, so a launcher copied there would put a key in all of them.
- `ARMED`, `ARMED.host`: arming never travels. A server is armed on the server.
- `server_key.json`, `locks`, `app/token`, `app/remote.json`: each machine's own.

Then:

```
scp state.tgz <server>:
ssh <server> "tar -xzf state.tgz -C apex && rm state.tgz"
scp -r data/hl <server>:apex/data/      # includes data/hl/xyz. Without it, run python -m apex.hl_xyz download there once, or the builder market books stay off
```

The exclusions were tested with GNU tar; Windows ships a different tar, so the `findstr` check is not optional. Delete `state.tgz` on the PC afterwards.

Start it, on the server, from the `apex` folder:

```
docker compose -f deploy/compose.yml up -d --build
docker compose -f deploy/compose.yml exec tick python -m apex.hl_status
```

The first scoring pass takes about 15 minutes, as it paces its requests. The hour's limit check runs before it, and a score that hangs is killed after 45 minutes, so scoring cannot delay the limits.

## Alerts

A server has no screen. Set `APEX_ALERT_URL` in `deploy/.env` to anything that takes a plain POST, such as a private [ntfy](https://ntfy.sh) topic with a long random name, and put its app on your phone. Treat the name like a password: anyone who has it can read the alerts. Without this, problems reach only `logs/hl_alerts.log` and the status view. (A topic set on the PC app's Phones page travels with `state/` and works on the server too.)

Those alerts run on the server, so they cannot say the server itself has stopped. For that, set `APEX_HEARTBEAT_URL` to a dead-man check that alerts when its pings stop, such as a free [healthchecks.io](https://healthchecks.io) check with a period of 1 hour and a grace of 1 hour, connected to the same ntfy topic. The tick pings it after every hourly pass.

## Testnet

In `deploy/.env` on the server, never in the repo or in chat. Use a wallet made only for testnet:

```
APEX_HL_CORE_TESTNET=1
HL_TESTNET_ADDRESS=...
HL_TESTNET_KEY=...
```

## After it is running

One record only. Once the server's status view reads healthy, stop the PC's tasks so two runners do not diverge:

```
Disable-ScheduledTask -TaskName "APEX fund"
Disable-ScheduledTask -TaskName "APEX recorder"
Disable-ScheduledTask -TaskName "APEX keepalive"     # it restarts the testnet loop and the watch
```

Copy the tape back to the PC when research needs it. A gap between the PC's last tape and the server's first cannot be filled.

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

Found on 2026-11-17 while preparing this. **All four landed in code the same day** (`apex/singleton.py`, `mainnet.key_in_place`, `scripts/hl_tick.py`, the machine name in `ARMED`), so the `mainnet` profile is no longer inert by construction: what stands between this file and real orders is the env file, the owner's entries in the server's app, and arming. They are kept here as what the server path depends on. Still missing: a compose service for the quiet-loop watcher (`python -m apex.live.quiet_alert --loop`); until it exists a server's hourly tick is the only thing that notices a quiet armed loop.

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
7. **Create the env file** (above), then `sudo docker compose -f deploy/compose.yml --profile mainnet up -d mainnet`. `sudo docker compose -f deploy/compose.yml logs mainnet` shows `mainnet start is waiting: mainnet is not armed`.
8. **Arm in the server's app**: Check readiness, Dry run, all green, type the arm phrase. Within 15 seconds the log shows `armed on apex-server: starting the mainnet loop`. The first full pass is at the next :25.

Going back to the PC, or to another server, is the same eight steps in the other direction.

### What the start guard does (`deploy/mainnet_start.py`)

The `mainnet` service does not start the loop directly. It waits, and its log says for what:

- the env file's key must be the API wallet the server's app names (and not the account's own key);
- the account must be armed, **on this server**. An `ARMED` file is accepted when the guard sees it within 10 minutes of its own timestamp, and is then pinned to this host in `state/mainnet/ARMED.host`. An `ARMED` that arrived with a copy of another machine's state has no pin and is refused until the owner disarms and arms again here.

A restart, a crash or a reboot of an armed server finds its pin and starts the loop at once. If the service was down for more than 10 minutes when the owner armed, it asks for a disarm and a new arming; the account is still flat then.

What it cannot see: **a clone.** A disk snapshot or machine image of an armed server holds the env file, `ARMED` and the pin, and would start a second armed loop when booted. Disarm before imaging the server, and never boot a copy of it.

### Stopping

`sudo docker compose -f deploy/compose.yml --profile mainnet stop mainnet` stops the loop and **leaves its positions open with nothing managing them**. To take risk off, use Flatten in the server's app while the loop runs, and stop it after the account is flat. Halt stops all orders, including closing ones.

## The optional loops

```
docker compose -f deploy/compose.yml --profile twin up -d twin
docker compose -f deploy/compose.yml --profile fullrate up -d fullrate
```

Both are public data only and hold no key. `twin` is paper: it has no testnet or mainnet venue. Each fails to start (and restarts in a loop, harmlessly) until its module is in the image, so start them only after those lanes are merged and the image is rebuilt.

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

Name any profile that is running (`--profile mainnet --profile app ...`) to be sure its service is included, and read "Stopping" first if the mainnet loop is armed.

## Not covered

- Hyperliquid's API being down: the limits can't act then, wherever this runs.
- The server's disk or provider failing: back up `state/` and `data/hl/tape`, and see "If the server is lost while armed".
- An alert when the armed loop goes quiet, and stops resting on the exchange: other work (SPEC lanes L3 and L2). Neither is wired into this folder.
- Whether real money should run at all: that still needs the forward verdict, a passed testnet run and the owner's decision. This folder only makes the place ready.
