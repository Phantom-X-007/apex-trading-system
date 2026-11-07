# Always-on Apex: runbook and costs

For whoever rents the server. It assumes patches 0001 to 0004 in `patches/` are applied. Without 0003 the recorder crash-loops on a server where root made the folders, and without 0004 there is no alert when the server itself stops.

## What to rent (prices checked 2026-11-07)

| Option | Size | Monthly | Verdict |
|---|---|---|---|
| **OVH VPS-2, EU region** | 4 vCPU, 8 GB, 75 GB, daily backup included | **from €7.21 ex VAT** | **Recommended.** Cheapest orderable plan with room, backups included |
| OVH VPS-1, EU | 2 vCPU, 4 GB, 40 GB | from €3.81 ex VAT | Works, but 40 GB holds about 6 months of tape |
| Netcup VPS 500 G12.5 | 2 vCPU, 4 GB, 64 GB | €9.50 incl. VAT | Fine alternative |
| Hetzner CX23 / CAX21 | 2/4 GB/40 GB or 4/8 GB/80 GB | €5.99 / €10.99 | **Not orderable today**: "currently unavailable" on every shared plan, and Hetzner's status page has shown limited availability since 2026-06-26 |
| Oracle Always Free A1 | 2 OCPU, 12 GB, 200 GB | $0 | Not dependable: cut to 2 OCPU in June 2026, needs a credit card, and reclaims instances idle under 20 % for 7 days, which a light recorder may be |
| DigitalOcean 4 GB | 2 vCPU, 4 GB, 80 GB | $24 + backups | Too expensive for this |

Sources: hetzner.com/cloud pages and status.hetzner.com, ovhcloud.com/en-ie/vps, netcup.com/en/server/vps, digitalocean.com/pricing/droplets and docs.oracle.com, all read 2026-11-07. OVH's "from" price may need a 12-month term, so check it at checkout.

Measured here: the recorder used about 75 MB of memory and the tick about 300 MB while scoring, so 4 GB is ample and 8 GB is headroom. Tape grew 2.7 MB in its first 8 minutes on 111 coins, so watch disk in week one against the README's 0.2 GB a day estimate.

**Region.** Hyperliquid's terms (last updated 15 Jun 2026) restrict persons in the US and Ontario, plus sanctioned places. Use an EU region (France, Germany, Finland, Netherlands) and no US data centre. Whether Phantom himself may trade is his own legal question, separate from where the server sits.

**Free alerting.** An ntfy.sh topic with a long random name (250 messages a day free) for `APEX_ALERT_URL`. A free healthchecks.io check (20 checks free) for `APEX_HEARTBEAT_URL`, period 1 hour, grace 1 hour, notifying the same ntfy topic.

**Total: about €7–9 a month** (VPS-2 plus VAT), alerts free.

## Set it up (about 30 minutes, once)

On the PC, on the branch to run, with the patches applied:

```
git bundle create apex.bundle HEAD
ssh <server> mkdir -p apex-seed
scp apex.bundle <server>:
scp -r data/hl state <server>:apex-seed/      # history, so scoring and the forward record continue
```

On the server (Debian or Ubuntu, logged in as root is fine after patch 0003):

```
curl -fsSL https://get.docker.com | sh
git clone apex.bundle apex && cd apex
mkdir -p data logs && mv ~/apex-seed/hl data/ && mv ~/apex-seed/state .
cat > deploy/.env <<'EOF'
APEX_ALERT_URL=https://ntfy.sh/<long-random-topic>
APEX_HEARTBEAT_URL=https://hc-ping.com/<uuid>
EOF
chmod 600 deploy/.env
docker compose -f deploy/compose.yml up -d --build
docker compose -f deploy/compose.yml ps                  # owner: exited (0); recorder, tick: running
docker compose -f deploy/compose.yml logs -f tick        # first pass: limits, then scoring (about 15 min with history)
docker compose -f deploy/compose.yml exec tick python -m apex.hl_status
```

Without the PC's history, this builds it from public data. Scoring fails with `FileNotFoundError: data/hl/carry/..._spot.parquet` until all three have run. The first took 23 minutes here:

```
docker compose -f deploy/compose.yml run --rm --no-deps tick python -m apex.hl_data market
docker compose -f deploy/compose.yml run --rm --no-deps tick python -c "from apex import hl_search2 as s; s.ROT_DIR.mkdir(parents=True, exist_ok=True); s.fetch_pairs()"
docker compose -f deploy/compose.yml run --rm --no-deps tick python -m apex.hl_xyz download
```

Seeded this way on 2026-11-07, `hl_core` traded only its HYPE half. Its Binance carry sleeve had no longs or shorts, because the scoring fetches only the last 10 days of Binance premium (from 30 Oct). The Monday rebalance needs 5 days of premium before Monday 2 Nov, so the sleeve stays empty until Monday 9 Nov. **So copy the PC's `data/hl`, including `data/hl/live`.** Use the public-data route only as a fallback.

The tape cannot be rebuilt this way: it only exists from the hour the recorder starts, so copy the PC's `data/hl/tape` if research needs the older tape.

Then stop the PC's tasks, so only one paper record exists (README, "After it is running").

## Every week (5 minutes)

- `docker compose -f deploy/compose.yml exec tick python -m apex.hl_status`: reads healthy.
- `df -h /`: disk under 70 %.
- OVH's backup covers the disk. Also copy `state/` off the box now and then, because `state/` is the forward record.

## When it alerts

| Alert | Do |
|---|---|
| Heartbeat missed (healthchecks.io) | `ssh` in. `docker compose ps`; if the host rebooted, Docker restarts both services on its own. `docker compose up -d` if not |
| `hl_health` problem (ntfy) | `docker compose logs --since 2h tick`, and act on what it names |
| Disk low | Move old `data/hl/tape/*/<old dates>` to the PC, or grow the disk |

## Stop

`docker compose -f deploy/compose.yml down`. Data stays in `data/`, `state/` and `logs/`.
