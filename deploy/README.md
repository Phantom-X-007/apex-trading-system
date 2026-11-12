# Running the Hyperliquid side on a server

Why: the owner's PC was asleep 142 of the last 336 hours and shut down unexpectedly 7 times in 14 days, 5 of them blue screens. Market data missed then is gone for good, and the runner's limits cannot act on a stopped PC.

This configures five continuous services, each with a restart policy. A one-shot `owner` step runs first and hands `data`, `state` and `logs` to the services' user, since folders made or copied as root on a server are otherwise not writable and the recorder would crash-loop:

- `recorder`: the market tape. No keys, no orders.
- `tick`: each hour, paper scoring, the paper runner, and the health checks.
- `watch`: five-minute limits between hourly passes, sharing the runner lock.
- `outcome-trades`: public outcome trade capture.
- `outcome-books`: ten-minute public outcome book snapshots and scoring.

Set `APEX_STACK_TESTNET` only when a specific stack copy is authorized; the tick
owns its hourly pass and the watch checks its limits using the same scoped
testnet identity. Do not add another `stack_testnet --loop` container against
the same state. Only tick/watch receive testnet credentials. Source/configuration
validation passed; actual image/runtime proof still requires a running Docker
engine and an isolated recovery drill. See `docs/CONTROL_ACCEPTANCE.md`.

It is paper unless `APEX_HL_CORE_TESTNET=1` is set. There is no mainnet path in this code.

## What to rent

Any small Linux server with Docker: 2 CPUs, 4 GB of memory, 80 GB of disk. The tape grew about 0.1 GB a day before the stock and index markets joined it. Expect about twice that, which is still about a year on 80 GB. Check first that Hyperliquid may be used from the server's country.

## Set it up

The repo is private on GitHub, so cloning there would put a GitHub login on the server. A bundle avoids that. From the PC, on the branch to run:

```
git bundle create apex.bundle HEAD
scp apex.bundle <server>:
ssh <server> "git clone apex.bundle apex && mkdir -p apex/data"
```

Bring the history across, from the PC, so scoring and the forward record continue:

```
scp -r data/hl <server>:apex/data/      # includes data/hl/xyz. Without it, run python -m apex.hl_xyz download there once, or the builder market books stay off
scp -r state <server>:apex/
```

Start it, on the server, from the `apex` folder:

```
docker compose -f deploy/compose.yml up -d --build
docker compose -f deploy/compose.yml exec tick python -m apex.hl_status
```

The first scoring pass takes about 15 minutes, as it paces its requests. The hour's limit check runs before it, and a score that hangs is killed after 45 minutes, so scoring cannot delay the limits.

## Alerts

A server has no screen. Set `APEX_ALERT_URL` in `deploy/.env` to anything that takes a plain POST, such as a private [ntfy](https://ntfy.sh) topic with a long random name, and put its app on your phone. Treat the name like a password: anyone who has it can read the alerts. Without this, problems reach only `logs/hl_alerts.log` and the status view.

Those alerts run on the server, so they cannot say the server itself has stopped. For that, set `APEX_HEARTBEAT_URL` to a dead-man check that alerts when its pings stop, such as a free [healthchecks.io](https://healthchecks.io) check with a period of 1 hour and a grace of 1 hour, connected to the same ntfy topic. The tick pings it after every hourly pass.

## Testnet

In `deploy/.env` on the server, never in the repo or in chat. Use a wallet made only for testnet:

```
APEX_HL_CORE_TESTNET=1
HL_TESTNET_ADDRESS=...
HL_TESTNET_KEY=...
```

## After it is running

One paper record only. Once the server's status view reads healthy, stop the PC's tasks so two runners do not diverge:

```
Disable-ScheduledTask -TaskName "APEX fund"
Disable-ScheduledTask -TaskName "APEX recorder"
```

Copy the tape back to the PC when research needs it. A gap between the PC's last tape and the server's first cannot be filled.

## Stop or remove

```
docker compose -f deploy/compose.yml down
```

## Not covered

- Hyperliquid's API being down: the limits can't act then, wherever this runs.
- The server's disk or provider failing: back up `state/` and `data/hl/tape`.
- Real money: this is not a path to it. That needs the forward verdict, a passed testnet run, and a new class the owner decides on.
