# APEX Lean-Pro (`$300–$1,000/mo`) Master Go-Live Shopping List & Operator Runbook

> **Posture:** Pure Lane A documentation — **everything in this repository ships strictly disarmed (`*_LIVE_ARMED=0`, `state/mainnet/ARMED` absent, all 21 `oms_switches.py` flags `False`)**. Every deploy, key generation, OMS flip, or arming command below requires explicit owner execution on the trading host. Zero secrets, private keys, or live RPC tokens appear in this document.

**Verified Baseline (2026-12-01 Latency & Concurrency Audit + PR #8 Fleet Upgrade):**
- Frozen `mev_bot` v2.5 (`mev_bot/launch_lock.json`, 18/18 locked files, verified bytecode artifact).
- All 7 remaining zero-collateral EVM fleet bots upgraded for low-latency event-driven WS `newHeads` / WS reference streams, bounded concurrent scanning/hydration, shared static-metadata context caching, optional Rust N-API AMM hooks (with exact BigInt JS fallbacks), and `pga_gas_optimizer/fee_advisory.json` consumption — while remaining 100% disarmed in Pure Lane A.
- Every single Lane A bot (`pga_gas_optimizer`, `hypercore_evm_arb`, `keepers_evm`, `stablecoin_depeg_bot`, `evm_hidden_edges_bot`, `univ4_fluid_bot`, `oracle_rebase_bot`, `sui_mev_bot`, `sol_jito_bot`, `meme_jito_bot`) enforces `*_LIVE_ARMED=0` (exits `2` before network/disk I/O on any other value) and requires a dedicated, owner-approved Lane B promotion PR before live broadcasting.

**Regenerate live preflight truth before acting (read-only, never arms, never sends):**

```bash
python -m apex.security_audit --root .
node deploy/soak_all_bots.mjs --run-tests --json
node mev_bot/verify_launch_lock.mjs --require-artifact
python -m apex.tomorrow_launch_orchestrator --json
node deploy/tomorrow_golive_launch.mjs --dry-run-manifest
```

---

## 1. Lean-Pro (`$300–$1,000/mo`) Shopping List & Monthly Budget

| Item | Region / Target | Lean-Pro Monthly Cost | One-Time / Gas Float | Phase Gate |
|---|---|---:|---:|---|
| **VPS #1 — Tokyo (`ap-northeast-1`)** (4–8 vCPU, 16 GB RAM, NVMe, low-jitter peering to Hyperliquid Tokyo) | Tokyo | `$60–$120/mo` | — | **Phase 1 (Day 1)** |
| **Private HyperEVM RPC + WS (`chainId=999`)** (primary + backup failover, `eth_subscribe("newHeads")` + dedicated index RPC for `mev_bot`) | Tokyo | `$120–$180/mo` | — | **Phase 1 (Day 1)** |
| **Private EVM Multi-Chain RPC/WS** (Ethereum / Base / Arbitrum for `pga_gas_optimizer` + Week-2 EVM dry-run fleet) | Global / Tokyo | `$50–$80/mo` | — | **Phase 1–3** |
| **HyperEVM Hot Gas Float** (deployer `0.05–0.10 HYPE` + operator `3–5 HYPE`, keeping active hot balance `≤ $100` on Day 1 per DR1) | HyperEVM | — | `$100–$180` HYPE | **Phase 1 (Day 1)** |
| **Phase 1 Subtotal (Tokyo Core)** | Tokyo | **`$230–$380/mo`** | **`$100–$180` HYPE** | **Immediate** |
| **Private Sui gRPC Provider** (public Sui JSON-RPC is retired; required for Week-2 `sui_mev_bot` live soak) | APAC / Tokyo | `$70–$120/mo` | `2–5 SUI` (`1.00 SUI` floor, N=16 coin pool) | **Phase 3 (Week 2)** |
| **Optional VPS #2 — EU/US Solana** (Frankfurt / Amsterdam / New York — **NEVER Tokyo**; bare-metal/high-clock + private Solana RPC/Yellowstone gRPC + Jito Block Engine) | Frankfurt / AMS / NY | `+$350–$600/mo` | `~0.5 SOL` searcher float | **Phase 4 ONLY after live shadow `GO`** |
| **Total Lean-Pro Envelope** | Tokyo (+ optional EU/US) | **`$300–$500/mo`** (Phase 1–3) / **`$650–$1,000/mo`** (with Phase 4) | Gas floats only (zero collateral for MEV fleet) | Phased |

> **Hard Budget Rule:** Do **not** rent VPS #2 or a paid Solana Yellowstone/Jito feed until Phase 4's 30-minute live-shadow benchmark produces an explicit `GO` verdict with positive net-of-tip EV.

---

## 2. Phase 1 — Tokyo VPS (`ap-northeast-1`, `$230–$380/mo` + `$100–$180` HYPE Gas)

### Scope
1. **Frozen `mev_bot` v2.5** (the **only** owner-armable zero-collateral rail today).
2. **`pga_gas_optimizer`** (read-only WS `newHeads` racing + HTTP head-race monitor publishing SHA-256-sealed `state/paper/pga_gas_optimizer/fee_advisory.json`).
3. **`hypercore_evm_arb`** (disarmed dry-run telemetry: Track 1 WS `newHeads` cross-pool lag arb + `fee_advisory.json`; Track 2 CoreWriter strictly remains `BLOCKED_ASYNC_SETTLEMENT` with `zeroDirectionalRiskAtomic: false` — never claim single-tx atomicity across delayed CoreWriter!).
4. **`apex/telegram_killswitch_bot.py`** (phone kill-switch daemon, tested before anything else).

### Exact Step-by-Step Execution Order

1. **Harden host & verify repo integrity (zero live keys on disk yet):**
   ```bash
   git status --short
   python -m apex.security_audit --root .                       # MUST be 7/7 PASS, 0 violations
   node deploy/soak_all_bots.mjs --run-tests --json             # MUST exit 0 across all 10 bots
   node mev_bot/verify_launch_lock.mjs --require-artifact       # MUST print VERIFIED (18/18 locked)
   node deploy/tomorrow_golive_launch.mjs --dry-run-manifest --host tokyo
   ```

2. **Start `pga_gas_optimizer` + `mev_bot` + `hypercore_evm_arb` in 100% DISARMED 24-hour dry soak:**
   - Ensure `APEX_MEV_LIVE_ARMED=0`, `APEX_DEPLOY_ARMED=0`, `PGA_LIVE_ARMED=0`, `HYPERCORE_ARB_LIVE_ARMED=0`.
   - Keep `APEX_HYPEREVM_INDEX_RPC_URL` pointed at a **separate** RPC endpoint from `APEX_HYPEREVM_RPC_URLS` / `APEX_HYPEREVM_WS_URL` so pool-index scans never starve hot-path reads.
   - Start `pga_gas_optimizer` with WS `newHeads` enabled (`PGA_WS_ENABLED=1`, `PGA_WS_URLS_999=...`) so it continuously publishes `state/paper/pga_gas_optimizer/fee_advisory.json` (`schema: apex.pga_gas_optimizer.fee_advisory.v1`, canonical SHA-256 seal, `fleetFastRead.chains["999"]`).
   - Run the supervisor dry-run plan, then start the 24-hour soak:
     ```bash
     APEX_FLEET_ONLY=mev_bot,pga_gas_optimizer,hypercore_evm_arb node deploy/fleet_supervisor.mjs --dry-run-plan
     APEX_FLEET_ONLY=mev_bot,pga_gas_optimizer,hypercore_evm_arb node deploy/fleet_supervisor.mjs --run
     ```
   - **24-hour Dry Soak Pass Criteria:**
     - Zero uncaught crashes, zero breaker trips, zero secret/URL leaks in logs or `state/paper/*/events.jsonl`.
     - `pga_gas_optimizer/fee_advisory.json` refreshes cleanly with valid SHA-256 seal and fresh `validUntilMs`.
     - `mev_bot` simulates candidate HyperEVM routes cleanly with fresh WS `newHeads` blocks and healthy failover latency.

3. **Run Disaster-Recovery Drills DR1 & DR2 BEFORE touching real funds or deploying:**
   - **DR1 (Hot Wallet Balance Cap & Key Hygiene):** Confirm owner & treasury are **cold hardware addresses** with zero private keys on the Tokyo VPS. Fund hot deployer with `0.05–0.10 HYPE` only and hot operator with `≤ $100` equivalent HYPE on Day 1 (`1.5–3.0 HYPE`).
   - **DR2 (Kill-Switch & Telegram `/halt all` Verification):** Complete the full Section 7 kill-switch drill below and verify `mev_bot` and the fleet halt fail-closed within one tick when `HALT` / `GLOBAL_HALT` is asserted, then cleanly remove the drill markers.

4. **Deploy Executor Contract (Owner-Executed, Single-Shot Deployer Key Lifecycle):**
   - Temporarily set `APEX_DEPLOY_ARMED=1` and `APEX_DEPLOYER_KEY` in `mev_bot/.env` (`chmod 600`), keeping `APEX_MEV_LIVE_ARMED=0`:
     ```bash
     cd mev_bot
     npm run big-blocks:on              # Enable HyperEVM big blocks for contract deployment
     npm run deploy:live                # Deploy sealed ApexFlashExecutor v2.5 -> writes deployed_executor.json
     npm run big-blocks:off             # IMMEDIATELY return deployer account to fast small blocks
     ```
   - **Verify `deployed_executor.json`** (contract address, owner == cold owner address, treasury == cold treasury address, operator == hot operator address, bytecode hash matches pinned artifact).
   - **IMMEDIATELY delete `APEX_DEPLOYER_KEY` from `mev_bot/.env` (and scrub shell history) and reset `APEX_DEPLOY_ARMED=0`.** Never leave a deployer key on a live VPS!

5. **Arm `mev_bot` v2.5 via the Canonical Fleet Supervisor Procedure (Explicit Owner Sign-Off Only):**
   - Verify `mev_bot/verify_launch_lock.mjs --require-artifact` still passes 18/18.
   - Verify `state/paper/GLOBAL_HALT` and `state/paper/mev_bot/HALT` are absent.
   - **Important (`buildChildEnv` invariant):** Under `deploy/fleet_supervisor.mjs`, `buildChildEnv()` strips and zeros every child `*_ARMED` flag (`=0`) unless **all three** gates are explicitly set:
     1. **Supervisor systemd drop-in (`sudo systemctl edit apex-mev-fleet`):** set `Environment="APEX_FLEET_LIVE_ARMED=1"` and pass `--config /etc/apex/fleet.json` on `ExecStart`, then run `sudo systemctl daemon-reload`.
     2. **Supervisor bot allow-list (`/etc/apex/fleet.json`):** opt in ONLY `mev_bot` with `"enabled": true` and `"allowLive": true` (never arm any Lane A bot):
        ```json
        {"bots": {"mev_bot": {"enabled": true, "allowLive": true}}}
        ```
     3. **Per-bot armed flag (`/etc/apex/fleet.env`, `chmod 600`):** set `APEX_MEV_LIVE_ARMED=1` (keeping all other `*_LIVE_ARMED=0`), then restart `apex-mev-fleet` (`sudo systemctl restart apex-mev-fleet`) and confirm `live_armed_effective: "1"` ONLY for `mev_bot` in fleet status.
     Before that restart, set both of these too, or the armed start is refused (exit 2, #645):
     - **Explicit fleet host id:** install `deploy/systemd/apex-mev-fleet.service.d/host-id.conf.example` as `/etc/systemd/system/apex-mev-fleet.service.d/host-id.conf` with this host's own id (not its hostname, e.g. `tokyo-mev-1`). If the supervisor already ran on this host under the hostname, stop it and delete `state/paper/fleet_owner.json` once before the first armed start (`deploy/README.md`, "The fleet host lease").
     - **One key and one executor per armed bot per chain:** two armed bots on the same key or executor on one chain refuse with `SIGNER_COLLISION`. Arming only `mev_bot`, as here, never collides; arming more bots needs one `<PREFIX>_PRIVATE_KEY_FILE` and one `<PREFIX>_EXECUTOR_V3_ADDRESS_<chainId>` each (`deploy/README_VPS_FLEET.md`, "Keys, executors and sweeps").
   - Monitor the first 2 hours live: confirm revert-gas breaker thresholds, positive realized profit net of HYPE gas, and `0.15 HYPE` gas floor alerting.

---

## 3. Phase 2 — Hyperliquid Mainnet `stack_core` (`$5k–$10k` TCA Pilot → `$30k` → `$60k` → `$100k`)

### Capital Ramp Ladder (Hard Ceiling: `$250,000`)

| Stage | Account Equity | Gate to Advance |
|---|---:|---|
| **Stage 0 — Paper Verification** | Paper | Fresh paper evidence and mainnet dry run, zero reconciliation breaks and orphaned orders, and `exch_stops=true` verified. Testnet is retired. |
| **Stage 1 — TCA Pilot** | **`$5,000–$10,000`** | 72h clean live fills verifying realized slippage/TCA vs simulator, exact tamper-evident ledger hash chain (`python -m apex.fund.ledger_verify`), zero missed exchange stops |
| **Stage 2 — Core Ramp 1** | **`$30,000`** | 7–14 days clean live operation, DR1–DR8 signed off, daily loss & turnover caps never breached unexpectedly |
| **Stage 3 — Core Ramp 2** | **`$60,000`** | 14+ days clean operation, realized Sharpe/drawdown within live expectation band |
| **Stage 4 — Lean-Pro Target** | **`$100,000`** | Owner review (`$250,000` absolute hard ceiling for this architecture) |

### Owner-Signed OMS Launch Posture (`apex/live/oms_switches.py`)

The owner-signed posture ships **19 of 21 switches ON**. Verify the settings below before arming mainnet `stack_core`.

#### A. 12 DR-Required Safety Switches (MUST BE `True`)

| # | Switch Constant | Purpose / Protection |
|---:|---|---|
| 1 | `FRESH_MID` | Re-fetch fresh mid before order sizing & reduce-only checks (eliminates stale mid pricing) |
| 2 | `EXIT_BAND` | Enforce bounded exit price bands on closes so exits never cross into catastrophic slippage |
| 3 | `FUNDING_STOP_BY_LEVERAGE` | Trigger leverage-scaled funding emergency stop before adverse carry drains margin |
| 4 | `TRANSFER_ADJUST` | Adjust high-water mark & daily PnL accounting for owner deposits/withdrawals |
| 5 | `FOREIGN_WATERMARK` | Isolate foreign/manual balance watermarks from automated PnL drawdown triggers |
| 6 | `FOREIGN_HALT_REDUCE` | Fail-closed halt on unexpected foreign positions while keeping risk-reducing orders unblocked |
| 7 | `FLATTEN_WITHOUT_HYPE` | Allow emergency flatten even when HYPE spot fee balance is depleted |
| 8 | `BAK_TRIP_STICKY` | Keep backup/breaker trips sticky across restarts until explicit owner clearance |
| 9 | `DAY_STOP_ACROSS_GAP` | Preserve daily loss stop state across process downtime / UTC boundary gaps |
| 10 | `CARRY_NET_CAPS` | Enforce net carry exposure caps across correlated legs |
| 11 | `CANONICAL_SPOT_ONLY` | Restrict spot legs strictly to canonical verified spot markets |
| 12 | `PARTIAL_ACCOUNT_READ` | Fail closed when exchange account-state read returns partial/truncated payloads |

#### B. 6 Core OMS Hardening Switches (MUST BE `True`)

| # | Switch Constant | Purpose / Protection |
|---:|---|---|
| 13 | `MARGIN_INCLUDE_ORDER` | Include resting open-order margin in pre-trade free-margin checks |
| 14 | `SUBMIN_VENUE_SKIP` | Skip sub-minimum venue notional dust cleanly instead of looping rejects |
| 15 | `CYCLE_ID_SUFFIX` | Deterministic per-cycle `cloid` suffix ("lookup first, never blindly resend") |
| 16 | `TURNOVER_ALLOW_EXITS` | Never allow turnover rate caps to block risk-reducing exits or `FLATTEN` |
| 17 | `STEPPED_REENTRY` | Enforce stepped re-entry cooldown after a stop/breaker event |
| 18 | `OWNED_RETRY` | Retry only verified APEX-owned orders with deterministic `cloid` lookup |

#### C. Remaining Launch Switches

| # | Switch Constant | Mainnet Guidance |
|---:|---|---|
| 19 | `PRUNE_ACCOUNTED_FILLS` | ON. Prune accounted fills after ledger archival. |
| 20 | `TESTNET_HALT_PER_ORDER` | Keep `False` on mainnet (strictly a testnet single-order diagnostic gate) |
| 21 | `STAGGER_FULL_PASS` | OFF for the signed launch posture. |

### Pre-Arm `stack_core` Verification Checklist (DR1–DR9)

- Confirm **Three-Plane Isolation (Non-Negotiable):** APEX's Hyperliquid unified-mode trading account is completely separate from Intafaced's standard-mode builder-fee address; APEX never reads individual customer orders or holds customer funds.
- Confirm `exch_stops=true` is active so exchange-native stop orders protect open risk even if the VPS goes dark.
- Run `--dry-run` and `--check` on the exact `stack_core` mainnet config and inspect every printed guardrail:
  - Deterministic pre-send `cloid` enabled.
  - Risk reductions (`HALT` / `FLATTEN`) never blocked by turnover, drawdown, or rate limiters.
  - `python -m apex.fund.ledger_verify` passes with 0 integrity errors.
- Confirm fresh paper evidence, the signed 19/21 OMS posture, and owner sign-off on the recovery drills before the owner creates `state/mainnet/ARMED` for the Stage 1 TCA pilot.

---

## 4. Phase 3 — `carry_exec` (`$5k → $30k` WS BBO) & Week-2 `sui_mev_bot` + EVM Fleet Expansion

### 4A. Cross-Venue Funding Arb (`apex/carry_exec/`, `$5k → $30k`)
- **Prerequisite:** Dedicated, owner-approved **Lane B promotion PR** (today `apex/carry_exec/gate.py` ships `LIVE_ORDER_CAPABLE = False`, testnet-only).
- **Live Risk Guardrails (Non-Negotiable — Never Match Paper Book's 3.55x Leverage):**
  - **50/50 Venue Capital Split:** Equal equity across the two venues; **start at `$5,000` pilot**, scaling only in verified steps up to **`$30,000` ceiling**.
  - **Per-Venue Margin Cap:** Independent `MAX_VENUE_MARGIN_PCT ≤ 80%` on every leg/venue.
  - **4-State Margin Defense (`apex/carry_exec/engine.py`):** `GREEN` → `AMBER` (no new risk) → `RED` (active deleverage) → `BLACK` (immediate emergency flatten).
  - **Funding Emergency Stop:** `0.40%/h` HL adverse funding stop triggers automatic exit.
  - **WS BBO Execution:** Use live WebSocket BBO pricing (zero stale REST mid assumptions).

### 4B. Week-2 `sui_mev_bot` (Private Sui gRPC — Public JSON-RPC Retired)
- **Prerequisite:** Provision private Sui gRPC (`SUI_GRPC_URLS`) — **do not** use retired public Sui JSON-RPC endpoints.
- **Gas Coin Pool:** Fund `2–5 SUI` split into an `N = 16` owned gas-coin pool with a hard `1.00 SUI` reserve floor so concurrent PTB dry-runs/simulations never hit object-version lock contention.
- **Launch Posture:** Run 100% disarmed (`SUI_MEV_LIVE_ARMED=0`) in Week-2 telemetry soak; live execution requires a dedicated owner-approved Lane B PR.

### 4C. Week-2 Disarmed Zero-Collateral EVM Fleet Sleeves (All PR #8 Upgraded)
Run alongside `pga_gas_optimizer` on the Tokyo VPS (`*_LIVE_ARMED=0` strictly enforced on every bot; consumes shared `state/paper/pga_gas_optimizer/fee_advisory.json`):

| Bot | PR #8 Upgrade Active | Live-Capable Today? | Key Guardrail |
|---|---|---|---|
| `keepers_evm/` | Concurrent `Promise.allSettled` (Curve PegKeeperV2 + Sky Dog/Clipper + Avantis Base) + WS `newHeads` + PGA advisory | No (Lane A dry-run) | Cap priority fee via `KEEPER_MAX_PRIORITY_FEE_GWEI`; respects `gasWar` backoff |
| `stablecoin_depeg_bot/` | Bounded concurrent hydration (`Promise.all`, default concurrency `6`) + WS `newHeads` + optional Rust N-API `mc_curve_stableswap_quote` | No (Lane A dry-run) | Fail-closed exact BigInt JS fallback if Rust N-API absent/overflowed |
| `hypercore_evm_arb/` | Track 1 WS `newHeads` block-pinned Multicall3 + PGA chain-999 advisory | No (Lane A dry-run) | Track 2 CoreWriter strictly `BLOCKED_ASYNC_SETTLEMENT` (`zeroDirectionalRiskAtomic: false`) |
| `evm_hidden_edges_bot/` | WS `newHeads` + PGA advisory + shared chain/head/gas/static-metadata cache (`decimals`, `threshold`, Morpho params, Euler vault params) | No (Lane A dry-run) | Coalesces `eth_getBlockByNumber` across Firepit / Morpho / Euler |
| `univ4_fluid_bot/` | Live Multicall3 `StateView.getSlot0` + `Hooks.sol` 14-bit flags + WS `newHeads` + optional Rust N-API `mc_evm_v3_v4_quote` | No (Lane A dry-run) | Unreadable pool or `HIGH_CUSTOM_DELTA` hook fails closed |
| `oracle_rebase_bot/` | Live WS CEX / Hyperliquid `allMids` / Pyth Hermes ref stream + HTTP `allMids` fallback + concurrent chunked oracle Multicall3 + `decimals()` cache | No (Lane A dry-run) | Rejects wide Pyth confidence (`> 50 bp`) & crossed CEX books fail-closed |

---

## 5. Phase 4 — Optional EU/US Solana VPS (`+$350–$600/mo`, Frankfurt / Amsterdam / NY — NEVER Tokyo)

> **STRICT GO/NO-GO GATE:** Do **NOT** provision or pay for VPS #2 unless a 30-minute live-shadow benchmark proves **positive net-of-Jito-tip EV** after exact Kamino `mulDivUp` fees and zero safety violations.

### Mandatory Live-Shadow Qualification Benchmark

Run from an EU/US probe host (Frankfurt, Amsterdam, or New York — **never Tokyo**, where cross-Pacific RTT to Jito leaders destroys inclusion probability):

```bash
node deploy/benchmark_solana_relay.mjs --mode live-shadow --region eu --duration-sec 1800 --emit-intel-snapshot state/intel/solana_speed_stack.json
```

**ALL 5 criteria MUST pass before spending `+$350–$600/mo` on VPS #2:**
1. **Verdict = `GO`** after ≥ 30 minutes of live-shadow observation.
2. **Golden Math Parity:** `0` golden mismatches against exact Kamino `mulDivUp` fee/repay calculations.
3. **Venue Scope Hygiene:** `0` Drift executions attempted or planned.
4. **Net-of-Tip Positive EV:** Realized simulated gross edge strictly exceeds Jito tip + Solana priority fee + compute budget with positive net EV across the soak window.
5. **Lane B Promotion PR:** `sol_jito_bot` and `meme_jito_bot` both ship strictly disarmed in Pure Lane A (`SOL_JITO_LIVE_ARMED=0`, `MEME_JITO_LIVE_ARMED=0`); live broadcasting requires a dedicated owner-approved Lane B PR and `~0.5 SOL` searcher float (meme cap `0.2 SOL` per trade, `1.0 SOL` daily loss cap).

---

## 6. Exact Non-Secret Environment Variable Checklists

> **Format Rule:** Variable names and non-secret placeholder formats ONLY. Store real values exclusively in local `chmod 600` `.env` files outside git. Never paste real keys or RPC tokens into chat, docs, or commits.

### 6.1 Telegram Kill-Switch (`apex/telegram_killswitch_bot.py`) — ALL Hosts

| Env Var | Example / Placeholder Format | Notes |
|---|---|---|
| `APEX_TELEGRAM_BOT_TOKEN` | `<bot_id>:<token_placeholder>` | BotFather token stored in `chmod 600` host env only |
| `APEX_TELEGRAM_OWNER_CHAT_ID` | `<non_zero_owner_integer_id>` | Strict fail-closed auth; rejects `0`, empty, or foreign chats |

### 6.2 Phase 1 Tokyo Core (`mev_bot` v2.5 + `pga_gas_optimizer` + `hypercore_evm_arb`)

| Bot | Env Var | Example / Placeholder Format | Default / Constraint |
|---|---|---|---|
| `mev_bot` | `APEX_MEV_LIVE_ARMED` | `0` (soak) → `1` (owner arm ONLY after 24h soak + DR1/DR2) | Ships `0` |
| `mev_bot` | `APEX_DEPLOY_ARMED` | `0` (`1` only during single `deploy:live`, then reset `0`) | Ships `0` |
| `mev_bot` | `APEX_HYPEREVM_RPC_URLS` | `https://primary.example.invalid/<key>,https://backup.example.invalid/<key>` | Failover HTTP RPCs |
| `mev_bot` | `APEX_HYPEREVM_WS_URL` | `wss://ws.example.invalid/<key>` | HyperEVM WS `newHeads` |
| `mev_bot` | `APEX_HYPEREVM_INDEX_RPC_URL` | `https://index.example.invalid/<key>` | **Separate** from hot RPC |
| `mev_bot` | `APEX_OPERATOR_KEY` | `<hot_operator_key_in_chmod_600_env_only>` | Stays on host (`≤ $100` HYPE Day 1) |
| `mev_bot` | `APEX_DEPLOYER_KEY` | `<single_shot_deployer_key>` | **DELETE immediately after `deploy:live`** |
| `pga_gas_optimizer` | `PGA_LIVE_ARMED` | `0` | **Must stay `0`** (read-only advisory) |
| `pga_gas_optimizer` | `PGA_RPC_URLS_999` | `https://hyperevm-a.example.invalid/<key>,https://hyperevm-b.example.invalid/<key>` | HyperEVM head-race HTTP RPCs |
| `pga_gas_optimizer` | `PGA_WS_ENABLED` | `1` | Enables PR #8 WS `newHeads` racing |
| `pga_gas_optimizer` | `PGA_WS_URLS_999` | `wss://hyperevm-a.example.invalid/<key>,wss://hyperevm-b.example.invalid/<key>` | HyperEVM WS `newHeads` racers |
| `pga_gas_optimizer` | `PGA_RPC_URLS_1` / `PGA_WS_URLS_1` | `https://...` / `wss://...` | Optional Ethereum L1 gas advisory |
| `pga_gas_optimizer` | `PGA_RPC_URLS_8453` / `PGA_WS_URLS_8453` | `https://...` / `wss://...` | Optional Base gas advisory |
| `pga_gas_optimizer` | `PGA_STATE_DIR` | `state/paper/pga_gas_optimizer` | Publishes `fee_advisory.json` |
| `hypercore_evm_arb` | `HYPERCORE_ARB_LIVE_ARMED` | `0` | **Must stay `0`** (Lane A) |
| `hypercore_evm_arb` | `HYPERCORE_ARB_RPC_URLS` | `https://hyperevm.example.invalid/<key>` | Chain 999 read-only Multicall3 |
| `hypercore_evm_arb` | `HYPERCORE_ARB_WS_URLS` | `wss://hyperevm.example.invalid/<key>` | PR #8 Track 1 WS `newHeads` trigger |
| `hypercore_evm_arb` | `HYPERCORE_ARB_PGA_ADVISORY_FILE` | `state/paper/pga_gas_optimizer/fee_advisory.json` | PR #8 chain-999 fee consumer |

### 6.3 Phase 3 Week-2 Fleet (`keepers_evm`, `stablecoin_depeg_bot`, `evm_hidden_edges_bot`, `univ4_fluid_bot`, `oracle_rebase_bot`, `sui_mev_bot`)

| Bot | Env Var | Example / Placeholder Format | Notes |
|---|---|---|---|
| `keepers_evm` | `KEEPER_LIVE_ARMED` | `0` | Strictly `0` (Lane A) |
| `keepers_evm` | `KEEPER_ETH_RPC_URLS` / `KEEPER_BASE_RPC_URLS` | `https://eth.example.invalid/<key>` | Read-only HTTP failover |
| `keepers_evm` | `KEEPER_ETH_WS_URLS` / `KEEPER_BASE_WS_URLS` | `wss://eth.example.invalid/<key>` | PR #8 WS `newHeads` trigger |
| `keepers_evm` | `KEEPER_PGA_ADVISORY_FILE` | `state/paper/pga_gas_optimizer/fee_advisory.json` | PR #8 PGA fee advisory consumer |
| `stablecoin_depeg_bot` | `STABLE_DEPEG_LIVE_ARMED` | `0` | Strictly `0` (Lane A) |
| `stablecoin_depeg_bot` | `STABLE_DEPEG_RPC_URLS` | `https://eth.example.invalid/<key>` | Read-only HTTP failover |
| `stablecoin_depeg_bot` | `STABLE_DEPEG_ETH_WS_URLS` (and `_ARB_`/`_BASE_`) | `wss://eth.example.invalid/<key>` | PR #8 WS `newHeads` trigger |
| `stablecoin_depeg_bot` | `STABLE_DEPEG_HYDRATION_CONCURRENCY` | `6` | PR #8 bounded `Promise.all` pool hydration |
| `stablecoin_depeg_bot` | `STABLE_DEPEG_RUST_NAPI_PATH` | *(blank or local `.node` path)* | Optional PR #8 `mc_curve_stableswap_quote` |
| `evm_hidden_edges_bot` | `HIDDEN_EDGES_LIVE_ARMED` | `0` | Strictly `0` (Lane A) |
| `evm_hidden_edges_bot` | `HIDDEN_EDGES_RPC_URLS` / `HIDDEN_EDGES_WS_URLS` | `https://...` / `wss://...` | Read-only RPC + PR #8 WS `newHeads` |
| `evm_hidden_edges_bot` | `HIDDEN_EDGES_PGA_ADVISORY_FILE` | `state/paper/pga_gas_optimizer/fee_advisory.json` | PR #8 shared gas calibration |
| `evm_hidden_edges_bot` | `HIDDEN_EDGES_STATIC_META_TTL_MS` | `300000` | PR #8 5-min static metadata cache TTL |
| `univ4_fluid_bot` | `UNIV4_FLUID_LIVE_ARMED` | `0` | Strictly `0` (Lane A) |
| `univ4_fluid_bot` | `UNIV4_FLUID_RPC_URLS` / `UNIV4_FLUID_WS_URLS` | `https://...` / `wss://...` | Read-only RPC + PR #8 WS `newHeads` |
| `univ4_fluid_bot` | `UNIV4_STATE_VIEW_ADDRESS` | `0x<deployed_v4_state_view_address>` | PR #8 live Multicall3 `getSlot0` reader |
| `univ4_fluid_bot` | `UNIV4_FLUID_RUST_NAPI_PATH` | *(blank or local `.node` path)* | Optional PR #8 `mc_evm_v3_v4_quote` |
| `oracle_rebase_bot` | `ORACLE_REBASE_LIVE_ARMED` | `0` | Strictly `0` (Lane A) |
| `oracle_rebase_bot` | `ORACLE_REBASE_RPC_URLS` / `ORACLE_LAG_FEEDS_FILE` | `https://...` / `/path/feeds.json` | Read-only Multicall3 oracle feeds |
| `oracle_rebase_bot` | `ORACLE_LAG_WS_URL` / `ORACLE_LAG_WS_PROTOCOL` | `wss://hermes.pyth.network/ws` / `pyth_hermes` | WS ref stream; `pyth_hermes` is the only head-liveness witness (any other protocol: no plan, armed run refused) |
| `oracle_rebase_bot` | `ORACLE_LAG_WS_PRICE_SYMBOLS` / `ORACLE_LAG_WS_PRICE_IDS_JSON` | `ETH,BTC,HYPE` / `{}` | Hermes feeds by symbol (built-in Pyth mainnet ids) plus any extra feed ID → symbol map |
| `oracle_rebase_bot` | `ORACLE_LAG_HL_INFO_URL` | `https://api.hyperliquid.xyz/info` | HTTP `allMids` fallback |
| `oracle_rebase_bot` | `ORACLE_LAG_RPC_CONCURRENCY` / `ORACLE_LAG_RPC_BATCH_SIZE` | `4` / `32` | PR #8 concurrent Multicall3 chunks |
| `sui_mev_bot` | `SUI_MEV_LIVE_ARMED` | `0` | Strictly `0` (Lane A) |
| `sui_mev_bot` | `APEX_SUI_GRPC_URLS` / `APEX_SUI_RPC_URLS` | `https://sui-grpc.example.invalid/<key>` | Private Sui gRPC (public JSON-RPC retired) |

### 6.4 Phase 4 Optional EU/US Solana VPS (`sol_jito_bot` & `meme_jito_bot`)

| Bot | Env Var | Example / Placeholder Format | Notes |
|---|---|---|---|
| `sol_jito_bot` | `SOL_JITO_LIVE_ARMED` | `0` | Strictly `0` until shadow `GO` + Lane B PR |
| `sol_jito_bot` | `SOLANA_RPC_URLS` / `SOLANA_WS_URL` | `https://eu-sol.example.invalid/<key>` / `wss://...` | EU/US low-RTT RPC (never Tokyo) |
| `sol_jito_bot` | `JITO_BLOCK_ENGINE_URL` | `https://frankfurt.mainnet.block-engine.jito.wtf` | Match VPS region |
| `meme_jito_bot` | `MEME_JITO_LIVE_ARMED` | `0` | Strictly `0`; `0.2 SOL` max trade, `1.0 SOL` daily cap |

---

## 7. Mandatory Telegram `/halt all` & File-Marker Kill-Switch Drill

Run this complete drill **before** deploying `mev_bot` in Phase 1 and **before** arming `stack_core` in Phase 2. Risk reductions (`HALT` / `FLATTEN`) are NEVER blocked.

### Step 1 — Validate Bot Config & Offline Simulation

```bash
python -m apex.telegram_killswitch_bot --dry-run-sim
python -m apex.telegram_killswitch_bot --check-config --owner-chat-id <YOUR_OWNER_CHAT_ID_INT> --root .
```

Confirm exit `0` and confirm unauthorized chat IDs return `AUTH_DENIED` with zero state disclosure.

### Step 2 — Start Live Kill-Switch Poller Daemon

```bash
python -m apex.telegram_killswitch_bot --run --root . --interval-s 3
```

Confirm `state/paper/telegram_killswitch/heartbeat.json` updates every ~3 seconds.

### Step 3 — Verify Read-Only `/status` From Owner Phone

Send `/status` from the authorized owner Telegram chat:
- Confirm reply lists all managed zero-capital bots, `GLOBAL_HALT: CLEAR`, and clean desk summary lines with zero leaked URLs, tokens, or raw `0x` addresses.
- Confirm `/arm` is **explicitly refused** (the Telegram bot can NEVER arm any rail).

### Step 4 — Execute Live `/halt all` Drill

Send `/halt all` from the authorized owner Telegram chat and verify within **≤ 5 seconds**:
1. `state/paper/GLOBAL_HALT` exists containing `APEX_TELEGRAM_KILLSWITCH_HALT`.
2. Per-bot `HALT` markers exist under every managed bot directory (`state/paper/<bot>/HALT`).
3. Every running dry-run fleet bot transitions to `halted: true` in its `keeper_status.json` (and exits `3` under `--once`) without making further scan/quote RPC calls.
4. `pga_gas_optimizer/fee_advisory.json` flips to `halted: true`, causing all downstream PGA advisory consumers to fail closed (`ADVISORY_HALTED`).

**Multi-host rule (Phase 4 adds a second VPS):** a `/halt` only reaches the host whose kill switch received it, because `GLOBAL_HALT` is a file in that host's `state/paper`. Give every host (Tokyo, and the Frankfurt / Amsterdam / New York Solana VPS) its own kill switch with its **own** bot token in its own `/etc/apex/telegram.env`: Telegram serves one `getUpdates` poller per token, so two hosts sharing a token steal each other's commands. Run this step on every host, and in an incident send `/halt all` to every host's bot (or create `state/paper/GLOBAL_HALT` on each). `APEX_FLEET_HOST_ID` names each supervisor's host. Set it explicitly per host with the drop-in `deploy/systemd/apex-mev-fleet.service.d/host-id.conf.example` (installed as `host-id.conf`, a unique id that is not the hostname, e.g. `tokyo-mev-1`); compose falls back to `APEX_HOST_ID`. The unit's `%H` (the hostname) is only the disarmed default: with any bot armed the supervisor refuses it (exit 2, #645).

### Step 5 — Verify Mainnet `stack_core` Emergency Markers (Phase 2 Host)

On the Hyperliquid mainnet host, know and test the two file-marker kill switches (typed directly on host; never arm remotely):
- **Stop new risk immediately:** create `state/mainnet/HALT` (freezes new opens; existing stops remain active).
- **Emergency flatten all open risk:** create `state/mainnet/book/FLATTEN` (closes open positions using reduce-only orders; bypasses turnover/drawdown blocks).
- **Disarm mainnet completely:** remove `state/mainnet/ARMED`.

### Step 6 — Controlled Recovery After Drill

Never delete `HALT` markers blindly after a real incident — inspect `events.jsonl` and `breaker_state.json` first. After a **verified drill**:
1. Remove `state/paper/GLOBAL_HALT` and drill-created `state/paper/<bot>/HALT` markers (confirming each contains `APEX_TELEGRAM_KILLSWITCH_HALT` and not a real circuit-breaker trip).
2. Send `/status` from owner Telegram and confirm `GLOBAL_HALT: CLEAR`.
3. Re-run `node deploy/soak_all_bots.mjs --run-tests --json` (or `--once` probe) and verify every bot resumes cleanly with `halted: false` and `liveArmed: false`.
