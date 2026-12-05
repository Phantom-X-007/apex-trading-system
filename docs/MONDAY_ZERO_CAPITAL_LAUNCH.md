# Monday 2026-11-30 Zero-Capital HyperEVM MEV Launch Guide

Concise, copy-paste-ready operator runbook for launching **Track 1 — APEX MEV Kit v2.1** (`mev_bot/`, sealed by `mev_bot/launch_lock.json`) on HyperEVM (chain `999`) with **$0 trading collateral**.

> **Zero-trust / arming posture:** Everything ships **DISARMED** (`APEX_DEPLOY_ARMED=0`, `APEX_MEV_LIVE_ARMED=0`). Every funding, deploy, and arming command below is typed by the owner on the trading host. `contracts/ApexAtomicFlashExecutor.sol` enforces atomic profit invariants on chain (every path repays the flash lender/pool and requires profit `>= minProfit > 0` with zero loss on any touched token, or the whole transaction reverts), sweeps profit straight to the cold treasury, and holds `0` idle balance between trades. Worst-case loss is gas in the hot operator wallet.

Sources of truth: `mev_bot/README_DEPLOY.md`, `mev_bot/env.example`, `mev_bot/setup_tokyo_vps.sh`, `mev_bot/deploy_executor.mjs`, `mev_bot/launch_lock.json`, `docs/TUESDAY_GO_LIVE_RUNBOOK.md`. If this guide disagrees with the code, the code wins.

---

## 1. Exact Monday 2026-11-30 Zero-Collateral Budget (`$171–$211` All-In, `$0` Trading Collateral)

| Line Item | Role / Scope | Allocation | Cost (USD) | Key Custody |
|---|---|---|---:|---|
| **Tokyo VPS** (`ap-northeast-1`, Ubuntu 22.04 / 24.04) | Hosts `hyperevm_ws_keeper.mjs` + PM2 | 1 VPS (monthly) | `$20–$24` | Tailscale SSH only |
| **Private HyperEVM HTTP + WS RPC** | Low-latency `newHeads` + `eth_call` (e.g. Chainstack / QuickNode / dedicated node) | 1 endpoint (monthly) | `$49` | API URL in `mev_bot/.env` (`chmod 600`) |
| **Separate Hot Deployer** (`APEX_DEPLOYER_KEY`) | One-time `ApexAtomicFlashExecutor` deploy (~4.0M gas via big blocks; guard requires `>= 0.01 HYPE`) + tiny HyperCore activation | `0.05–0.10 HYPE` one-time | `~$3–$6` | Removed from VPS right after deploy |
| **Separate Hot Operator** (`APEX_OPERATOR_KEY`) | Gas float for live keeper (`execute*` + `pause()` only; cannot move treasury/owner funds) | `1.5–2.0 HYPE` gas float | `~$99–$132` | Only key remaining on VPS (DR1 cap: keep active hot balance `<= $100` on Day 1, hold rest in reserve until verified) |
| **Cold Owner** (`APEX_OWNER_ADDRESS`) | Whitelist, rotate operator, `pause()`/`unpause()`, rescue-to-treasury | Hardware / cold wallet | `$0` | **0 keys on server** (address only) |
| **Cold Treasury** (`APEX_TREASURY_ADDRESS`) | Receives 100% of atomic profit at end of every winning trade | Hardware / cold wallet | `$0` | **0 keys on server** (address only) |
| **Trading Collateral** | Flash loans (Morpho Blue `0 bp`, HyperLend) & atomic flash swaps | `$0` | **$0** | N/A |
| **Total All-In Launch Budget** | **Fixed infra (`$69–$73/mo`) + HYPE gas float (`1.55–2.10 HYPE`)** | — | **`$171–$211`** | — |

*(HYPE USD estimates use ~$62–$66/HYPE reference spot; exact USD varies with live HYPE price.)*

---

## 2. Step-by-Step Weekend -> Monday Launch Checklist

### Step 1 — Four-Wallet Separation & Deployer HyperCore Activation (Saturday)

Never reuse your main wallet, and **never share the deployer key with the operator key**. Separating them guarantees the HyperCore `evmUserModify` big-blocks switch **never touches the trading key** (`APEX_OPERATOR_KEY` stays strictly on fast ~1 s small blocks), and lets you delete `APEX_DEPLOYER_KEY` from the VPS immediately after deploy.

1. **Prepare 4 distinct addresses:**
   - `APEX_OWNER_ADDRESS` — cold wallet (hardware/offline).
   - `APEX_TREASURY_ADDRESS` — cold wallet (hardware/offline; can be a separate cold account from owner).
   - `APEX_DEPLOYER_KEY` — fresh hot EOA funded with **`0.05–0.10 HYPE`** on HyperEVM (chain `999`).
   - `APEX_OPERATOR_ADDRESS` + `APEX_OPERATOR_KEY` — separate fresh hot EOA funded with **`1.5–2.0 HYPE`** on HyperEVM (chain `999`).
2. **Activate HyperCore for the Deployer wallet ONLY:**
   - Deployment needs ~4.0M gas, which exceeds the 3,000,000 small-block gas cap, so `deploy_executor.mjs` temporarily calls `hl_big_blocks.mjs` (`evmUserModify`, a HyperCore L1 action).
   - Transfer a tiny amount of HYPE (e.g. `0.005 HYPE`) from HyperEVM to HyperCore for the **deployer** wallet (`app.hyperliquid.xyz` -> `Balances -> Transfer EVM -> Core`).
   - Confirm HyperCore recognizes the deployer (`role` must not be `"missing"`):
     ```bash
     curl -s -X POST https://api.hyperliquid.xyz/info \
       -H 'Content-Type: application/json' \
       -d '{"type":"userRole","user":"<DEPLOYER_ADDRESS>"}'
     ```

---

### Step 2 — Tokyo VPS (`ap-northeast-1`), Tailscale Lockdown, `.env`, & Cache Pre-Seeding (Saturday)

1. **Provision Ubuntu 22.04 / 24.04 VPS in Tokyo (`ap-northeast-1`) and lock down SSH over Tailscale:**
   ```bash
   # On the Tokyo VPS (initial bootstrap)
   sudo apt-get update && sudo apt-get install -y ufw curl ca-certificates
   curl -fsSL https://tailscale.com/install.sh | sh
   sudo tailscale up --ssh

   # Restrict inbound SSH strictly to Tailscale interface (verify Tailscale SSH works in a 2nd terminal first!)
   sudo ufw default deny incoming
   sudo ufw default allow outgoing
   sudo ufw allow in on tailscale0 to any port 22 proto tcp
   sudo ufw --force enable
   sudo ufw status verbose
   ```

2. **Ship the sealed kit to the VPS and run `mev_bot/setup_tokyo_vps.sh`:**
   - *Option A — Zero-git frozen release bundle (recommended):*
     ```bash
     # On local workstation
     cd mev_bot && npm run compile && npm run verify-lock && npm run export-bundle
     scp state/releases/apex-mev-launch-v2.tar.gz ubuntu@<TOKYO_TAILSCALE_IP>:~/

     # On Tokyo VPS
     tar -xzf apex-mev-launch-v2.tar.gz && cd apex-mev-launch-v2
     bash mev_bot/setup_tokyo_vps.sh
     ```
   - *Option B — Clean repo checkout:*
     ```bash
     # On Tokyo VPS inside repo root
     bash mev_bot/setup_tokyo_vps.sh
     ```
   - `setup_tokyo_vps.sh` installs Node.js 22 LTS + `pm2@5.4.3`, runs `npm ci --omit=dev --no-audit --no-fund`, recompiles with pinned `solc 0.8.39`, runs `npm run verify-lock`, creates `mev_bot/.env` (`chmod 600`), and runs read-only `npm run preflight`.

3. **Configure `mev_bot/.env` for 24 h Dry Run (do NOT add `APEX_DEPLOYER_KEY` yet):**
   ```bash
   chmod 600 mev_bot/.env
   nano mev_bot/.env
   ```
   Set the following values (keep `APEX_EXECUTOR_ADDRESS=` blank and both armed flags `0`):
   ```dotenv
   APEX_HYPEREVM_RPC_URL=https://<YOUR_PRIVATE_TOKYO_HYPEREVM_HTTP_RPC>
   APEX_HYPEREVM_WS_URL=wss://<YOUR_PRIVATE_TOKYO_HYPEREVM_WS_RPC>
   APEX_HYPEREVM_INDEX_RPC_URL=https://rpc.hyperlend.finance

   APEX_OWNER_ADDRESS=0x<COLD_OWNER_ADDRESS>
   APEX_TREASURY_ADDRESS=0x<COLD_TREASURY_ADDRESS>
   APEX_OPERATOR_ADDRESS=0x<HOT_OPERATOR_ADDRESS>

   APEX_DEPLOYER_KEY=
   APEX_OPERATOR_KEY=0x<HOT_OPERATOR_PRIVATE_KEY>

   APEX_EXECUTOR_ADDRESS=
   APEX_DEPLOY_ARMED=0
   APEX_MEV_LIVE_ARMED=0
   ```
   Confirm permissions and zero git exposure:
   ```bash
   chmod 600 mev_bot/.env
   ls -la mev_bot/.env   # must show -rw-------
   ```

4. **Pre-seed Morpho & HyperLend caches from local Run 5:**
   Skip cold-start log backfilling (Morpho starts at block `3,586,000`) by copying the warm caches into the exact paths `keeper_engine.mjs` reads:
   ```bash
   # On Tokyo VPS
   mkdir -p state/paper/morpho_keeper state/paper/hyperlend_keeper state/paper/mev_bot

   # From local workstation (adjust source directory if run5 files are under state/paper/mev_bot_run5/)
   scp positions_cache.run5.json ubuntu@<TOKYO_TAILSCALE_IP>:~/apex-mev-launch-v2/state/paper/morpho_keeper/positions_cache.json
   scp borrowers_cache.run5.json ubuntu@<TOKYO_TAILSCALE_IP>:~/apex-mev-launch-v2/state/paper/hyperlend_keeper/borrowers_cache.json
   ```

---

### Step 3 — 24-Hour Tokyo VPS Dry-Run Acceptance Gates (Saturday -> Sunday)

Start the keeper in `DRY_RUN_WS_KEEPER` mode (with `APEX_EXECUTOR_ADDRESS` empty, it prices a virtual copy of the sealed bytecode against live chain state via `eth_call` state overrides; zero transactions are signed or sent):

```bash
cd mev_bot
pm2 start hyperevm_ws_keeper.mjs --name apex-hyperevm-mev --max-restarts 20 --restart-delay 5000 -- --poll-ms 1000
pm2 install pm2-logrotate && pm2 save && pm2 startup
pm2 logs apex-hyperevm-mev --lines 50
```

**ALL 5 acceptance gates must PASS before Monday live deploy:**

| # | Gate | Command / Metric | PASS Threshold |
|---|---|---|---|
| 1 | **Median scan latency** | `latencyMs` in `state/paper/mev_bot/ws_events.jsonl` / `keeper_status.json` | **`< 400 ms`** median over 24 h |
| 2 | **RPC / WS stability** | `pm2 logs apex-hyperevm-mev` + `ws_events.jsonl` | **`0%`** RPC drop rate / zero sustained reconnect loops |
| 3 | **Simulated capture** | `state/paper/mev_bot/keeper_status.json` & `ws_events.jsonl` | **Non-zero** simulated profitable opportunities logged against live state (confirms pool reads, Morpho/HyperLend caches, and profit math end-to-end) |
| 4 | **Launch lock + bytecode seal** | `node mev_bot/verify_launch_lock.mjs --require-artifact` | **`[LAUNCH_LOCK_VERIFIED] 15/15`** + bytecode SHA-256 `776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642` |
| 5 | **DR1 / DR2 & security audit** | `python -X specialize=0 -m apex.dr_drill_verifier --fixtures state/dr_fixtures.json --now-ms <utc_ms> --out state/dr_drill.json` & `python -X specialize=0 -m apex.security_audit --root .` | **DR1, DR2, DR8 PASS** and **`7/7 PASS`, 0 violations** |

Quick 24 h latency & simulated-capture check on the VPS:
```bash
node -e '
const fs = require("fs");
const lines = fs.readFileSync("state/paper/mev_bot/ws_events.jsonl", "utf8").trim().split("\n").filter(Boolean).map(JSON.parse);
const lats = lines.map(e => e.latencyMs).filter(Number.isFinite).sort((a,b) => a - b);
const med = lats[Math.floor(lats.length / 2)];
const hits = lines.filter(e => (e.arbOpportunity?.netUsd > 0) || (e.morphoOpportunity?.netUsd > 0)).length;
console.log({ scans: lines.length, medianMs: med, p95Ms: lats[Math.floor(lats.length * 0.95)], simHits: hits });
'
```

---

### Step 4 — Live Deploy (Monday Owner Go) & Deployer Key Removal

1. **Temporarily add `APEX_DEPLOYER_KEY` to `mev_bot/.env`** (keep `APEX_OPERATOR_ADDRESS` set to your **separate** hot operator address so the constructor binds `operator = APEX_OPERATOR_ADDRESS`, never the deployer).
2. **Run read-only pre-flight and verify zero `roleProblems`:**
   ```bash
   cd mev_bot && npm run preflight
   ```
   Confirm: `Chain 999 OK`, `Launch lock: VERIFIED`, all pools `OK`, `HyperLend pool matches its addresses provider: true`, `Morpho ... bytecode present (whitelisted)`, `operator=<HOT_OPERATOR_ADDRESS>`, zero `ROLE PROBLEM` lines.
3. **Broadcast live deploy (owner explicit go):**
   ```bash
   cd mev_bot && APEX_DEPLOY_ARMED=1 npm run deploy:live
   ```
   `deploy_executor.mjs` automatically turns big blocks ON for `APEX_DEPLOYER_KEY`, deploys `ApexAtomicFlashExecutor` (~4.0M gas, waits up to 300 s for a big block), turns big blocks OFF in `finally`, checks on-chain runtime bytecode keccak + `owner`/`operator`/`treasury`/whitelist, and writes `state/paper/mev_bot/deployed_executor.json`.
   *(If a deploy times out and big blocks were left on for the deployer, wait until mined/dropped and run `APEX_DEPLOY_ARMED=1 node mev_bot/hl_big_blocks.mjs --off --broadcast`.)*
4. **Verify `deployed_executor.json` bytecode SHA-256 and `usingBigBlocks == false`:**
   ```bash
   cat state/paper/mev_bot/deployed_executor.json
   # Confirm:
   #   bytecodeSha256 == "776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642"
   #   verified.runtimeBytecodeMatchesArtifact == true
   #   verified.ownerOk == true && verified.operatorOk == true && verified.treasuryOk == true && verified.whitelistOk == true

   # Confirm usingBigBlocks == false on BOTH the hot operator and deployer addresses:
   for ADDR in "<HOT_OPERATOR_ADDRESS>" "<DEPLOYER_ADDRESS>"; do
     echo -n "$ADDR -> "
     curl -s -X POST "$APEX_HYPEREVM_RPC_URL" \
       -H 'Content-Type: application/json' \
       -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"eth_usingBigBlocks\",\"params\":[\"$ADDR\"]}"
     echo
   done
   # Expected result for both: {"jsonrpc":"2.0","id":1,"result":false}
   ```
5. **Remove `APEX_DEPLOYER_KEY` from the VPS immediately:**
   - Open `mev_bot/.env`, clear `APEX_DEPLOYER_KEY=` (leave empty) and reset `APEX_DEPLOY_ARMED=0`.
   - Clear shell history (`history -c && history -w`).
   - Only `APEX_OPERATOR_KEY` remains on the VPS.

---

### Step 5 — Day-1 Conservative Arming Caps & Instant Kill Switch (Monday)

1. **Set `APEX_EXECUTOR_ADDRESS` and conservative Day-1 caps in `mev_bot/.env`:**
   ```dotenv
   APEX_EXECUTOR_ADDRESS=0x<DEPLOYED_EXECUTOR_ADDRESS>
   APEX_MEV_LIVE_ARMED=1

   # Day-1 conservative caps (raise only after clean live telemetry)
   APEX_MAX_DAILY_GAS_HYPE=0.5              # DR2 ceiling (base fee + priority bids, reverts included)
   APEX_MAX_PRIORITY_SPEND_USD=50           # Conservative Day-1 per-tx bid cap (env.example default: 250)
   APEX_MAX_DAILY_PRIORITY_SPEND_USD=50     # Conservative Day-1 daily bid cap (env.example default: 250)
   APEX_PRIORITY_BID_SHARE=0.30             # Bid up to 30% of simulated net profit (hard max in code: 0.50)

   # Standard safety guardrails (match mev_bot/env.example)
   APEX_MIN_PROFIT_USD=0.50
   # Gas cap: OWNER decision, deliberately not pre-filled here (see "Gas cap" below)
   APEX_PRIORITY_GWEI=0.01
   APEX_MAX_TX_GAS=2500000                  # Must stay under 3,000,000 small-block limit
   APEX_PROFIT_SLACK=0.3
   APEX_MAX_CONSECUTIVE_REVERTS=3
   APEX_TX_TIMEOUT_MS=30000
   ```
   **Gas cap (owner decision, make it explicitly before arming).** The v2.5 keeper (`mev_bot/hyperevm_ws_keeper.mjs` via
   `loadConfig` in `mev_bot/keeper_engine.mjs`) reads its all-in gas cap (base fee plus priority bid, in gwei) from
   `APEX_MAX_GAS_GWEI` in `mev_bot/.env` and nowhere else; the same name in `deploy/.env` or the Stage 1 templates is read by
   nothing, which is why those lines were removed. If you do not set it, the loaded default is **500 gwei** (also what
   `mev_bot/env.example` ships; the code refuses anything above 1000). The trade-off is yours:
   - **2 gwei cannot earn in cascades.** During liquidation cascades the HyperEVM base fee alone runs at 7–200 gwei, so at
     2 gwei the keeper cannot even send; it earns about nothing.
   - **500 gwei is the default that runs.** One worst-case attempt at 500 gwei costs about **1.25 HYPE**
     (`APEX_MAX_TX_GAS` 2,500,000 gas × 500 gwei), on top of the per-transaction and daily priority caps above; the hard
     bound is the hot wallet minus its gas floor.
   - The same variable, when set in `mev_bot/.env`, also caps the one-time executor deploy (`mev_bot/deploy_executor.mjs`,
     which uses 2 gwei when it is unset).

   Write the value you chose into `mev_bot/.env` yourself, or leave it unset and accept 500. Nobody else picks it.
2. **Restart PM2 to arm the keeper:**
   ```bash
   chmod 600 mev_bot/.env
   pm2 restart apex-hyperevm-mev --update-env
   pm2 logs apex-hyperevm-mev --lines 50
   ```
   Confirm startup log shows `[keeper v2] LIVE_ARMED executor=0x...` (no `(virtual: ...)` tag). During the first hour, check `pm2 logs apex-hyperevm-mev`, `state/paper/mev_bot/keeper_status.json`, and the hot operator HYPE balance every 15 minutes.

3. **Instant Kill Switches (two independent layers):**
   - **Layer 1 — Instant VPS file halt (stops all sending immediately):**
     ```bash
     touch state/paper/mev_bot/HALT
     ```
     The circuit breaker automatically writes this exact same `HALT` file on `3` consecutive on-chain reverts, a `30 s` stuck/ambiguous tx, or reaching `APEX_MAX_DAILY_GAS_HYPE`. **Never delete `HALT` to resume without first diagnosing the root cause.**
   - **Layer 2 — On-chain cold-owner `pause()` (blocks execution at the contract level):**
     From the cold `owner` wallet (hardware wallet / block explorer / offline signer), call `pause()` on `APEX_EXECUTOR_ADDRESS`. Use immediately on any suspicion of VPS or operator-key compromise, then rotate `operator` via cold owner before calling `unpause()`.

4. **Operating checklist (once armed):**
   - **Sweep profits from hot wallets on a schedule** (at least weekly, and whenever a hot balance rises above about 3× its gas floor). The executor sweeps its own arbitrage profit to the cold treasury in the same transaction, but proceeds that land on a hot key do not move by themselves: Felix liquidation rewards go to the keeper's own address, and Solana proceeds stay on the fee payer. Nothing sweeps them today; move everything above the gas floor to the cold treasury yourself.
   - **Keys are separated, not isolated.** One hot wallet per bot separates wallets; it does not isolate them while all bots on a host run as the same Unix user (`User=apex` in `deploy/systemd/apex-mev-fleet.service`). Keep each hot wallet at its gas cap only. One Unix user per bot is an open follow-up (audit R-013 / N-002).
   - **Each contract-based EVM bot needs its own executor.** If you arm the Stage 1 EVM bots beside this keeper, each needs its own executor whose `operator()` is that bot's own key (`<PREFIX>_EXECUTOR_V3_ADDRESS_<chainId>`); with one shared executor four of the five refuse to start with `EXECUTOR_OPERATOR_MISMATCH`. Each also needs its own key file (`<PREFIX>_PRIVATE_KEY_FILE`). Since #645 the fleet supervisor checks this before it starts anything: two armed bots on one key or one executor on the same chain refuse the whole start with `SIGNER_COLLISION` (exit 2). See `deploy/README_VPS_FLEET.md`, "Keys, executors and sweeps".
   - **Arming under the fleet supervisor needs an explicit host id.** If any bot is armed through `apex-mev-fleet` (not PM2), `APEX_FLEET_HOST_ID` must be set to a unique id that is not the machine hostname, or the start refuses (exit 2). Install `deploy/systemd/apex-mev-fleet.service.d/host-id.conf.example` as `/etc/systemd/system/apex-mev-fleet.service.d/host-id.conf` with this host's own id (for example `tokyo-mev-1`) and run `sudo systemctl daemon-reload`; the unit's `%H` is only the disarmed default.
   - **One-off migration of the host lease.** If the supervisor already ran on this host under the hostname, its `state/paper/fleet_owner.json` names the old id and is refused once the explicit id is set. Stop the supervisor (`sudo systemctl stop apex-mev-fleet`), delete `state/paper/fleet_owner.json` on this host, then start it. Never delete it while that fleet may still run.

---

## 3. Honest Expectations & Post-Monday Roadmap

### Quiet-Day vs Crash-Day Profit Profile (Measured on Live HyperEVM Data)

From our read-only on-chain studies (`docs/research/mev/` Tracks B, C, F, G):

- **Quiet / normal market days (`$0` to a few tens of USD/day):**
  - The entire HyperEVM atomic arbitrage pie across ~70 competing bots was measured at **`~$1.28k gross / $0.82k net per day`**, with the top 3 bots taking ~79% (heavily using WOOFi PMM + ProjectX/Nest/HyperSwap/Ramses/KittenSwap pools).
  - Sealed kit v2.1 runs cross-pool Flash Arb across 24 verified UniV3/Algebra/Ramses/KittenSwap pools (with Morpho 0 bp flash liquidity) plus Morpho Blue & HyperLend liquidation scanners. Expect quiet days to be low-volume; **do not mistake quiet days for a broken bot** — verify scan latency, RPC health, and simulated spreads instead.
- **Volatile / crash days (5%–25%+ HYPE drawdowns — lumpy, event-driven spikes):**
  - HyperEVM liquidations paid **`$98.5k` in 7 days**, with **98% landing on a single crash day**.
  - On **Morpho Blue** (`$33M` usable borrows across the 12 verified scanner markets; `4.38%–12.68%` LIF bonus, `0%` protocol cut, `0 bp` flash loan), a `-20%` HYPE drawdown opens `~$185k` of liquidation bonus (`-25%` opens `~$885k`). On **HyperLend** (`$132.5M` borrows; `4.5%` eMode / `9%–18%` standard net bonus), volatile drawdowns trigger rapid cascades.
  - Because **80–90%** of Morpho/HyperLend liquidation volume currently clears inside **RedStone Atom OEV** same-tx oracle-push auctions, a public N+1 keeper competes for the remaining **10–20% tail** (estimated **`~$45–$90/day` long-run average**, heavily concentrated in crash spikes).

### When to Upgrade RPC

- **Stay on the `$49/mo` private HTTP+WS RPC** while 24 h median scan latency remains `< 400 ms`, RPC drops stay at `0%`, and log indexing stays caught up.
- **Upgrade** (to a dedicated higher-tier Tokyo RPC or self-hosted co-located HyperEVM node) only when live receipts prove we are **losing contested N+1 races on latency** (our transactions land one block late or revert behind a faster searcher), scan latency drifts above `400 ms`, or crash-day log bursts throttle the endpoint.

### Week-2 Roadmap (Separate Lane B PRs + Owner Approval — Never Alter Sealed v2.1 Before Monday Soak)

1. **RedStone Atom OEV Solver Onboarding (Highest Liquidation Leverage):**
   - Unlocks the **80–90%** of Morpho (`0xf2314753...`) and HyperLend (`0x7a0ea1f7...`) liquidations unreachable by public N+1 keepers.
   - Requires: obtaining a RedStone Atom solver API key (`OEV_REDSTONE_API_KEY`), depositing `>= 1–5 HYPE` (`MIN_DEPOSIT = 0.1 HYPE`, 24 h withdrawal cooldown), deploying a thin Lane B **Atom Callback Adapter** invoking `payBid`, and raising the bid-share cap (active solvers bid 75–88% of net profit; estimated `~$25–$60/day` avg with zero reverted PGA gas waste).
2. **Felix CDP (`feUSD`) TroveManager Zero-Capital Liquidation Keeper:**
   - Monitor active Felix Troves (`$7.73M` debt across 4 branches; `CollateralRegistry` `0x9de1e570...`, WHYPE `MCR=135%`). When `ICR < MCR`, a zero-capital EOA call to `TroveManager.liquidate(troveId)` collects gas compensation + `0.5%` collateral (`~$5–$30/day` crash-driven).
3. **WOOFi PMM Arbitrage Route:**
   - Track C identified WOOFi PMM (`WooSwap`) paired with ProjectX/Nest pools among the highest-frequency cross-pool arb legs; evaluate adding a verified WOOFi adapter in a dedicated audited Lane B upgrade after Monday soak telemetry.

### Tuesday 2026-12-01 / Funded-Capital Readiness Note

- **Track 2 (`apex/live/mainnet.py` — funded Hyperliquid mainnet account) remains strictly DISARMED** (`state/mainnet/ARMED` absent, `0/21` switches enabled in `apex/live/oms_switches.py`) until the owner confirms the liquid capital deposit, completes the 24 h testnet soak, signs all 21 OMS switches, passes 8/8 DR drills, and explicitly types `ARM MAINNET $<cap>` per [TUESDAY_GO_LIVE_RUNBOOK.md](TUESDAY_GO_LIVE_RUNBOOK.md).
- Track 1 (HyperEVM MEV on Tokyo VPS) and Track 2 (Hyperliquid Mainnet) share **zero keys, zero wallets, and zero state** — Monday's zero-capital launch can run and scale completely independently of Tuesday's funded-capital decision.
