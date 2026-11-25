# APEX Zero-Capital Flashloan & MEV Launch Kit (`mev_bot/`)

Everything needed to deploy and run the zero-capital **HyperEVM (Chain ID `999`)** flashloan & liquidation bot plus the **Solana Jito** watcher — zero Foundry required.

## Safety Locks (Built In)
- **Default Mode:** Strictly `DRY_RUN` (`APEX_MEV_LIVE_ARMED=0`). Zero private keys exist anywhere in the repo.
- **On-Chain Principal Protection:** `contracts/ApexAtomicFlashExecutor.sol` verifies `balanceAfter >= balanceBefore + minProfit` after repaying the flashloan. If a trade isn't profitable, it reverts on-chain (`$0` principal loss possible).
- **Pre-Send Simulation Gate:** Even when armed (`APEX_MEV_LIVE_ARMED=1`), every trade runs a free `eth_call` simulation first and never broadcasts unless the simulation returns net profit.

## Simple 5-Step Launch Checklist

1. **Create a Fresh Gas-Only Wallet** (MetaMask / Rabby — NEVER your main wallet) and send **`$50–$100` in HYPE** on HyperEVM Chain `999`.
2. **Sign Up for Tier-1 Speed (`~$90/mo` HyperEVM-only, or `~$180/mo` with Solana):**
   - **RPC:** Chainstack Growth HyperEVM (`~$49/mo`) — copy your **HTTPS** and **WebSocket (`wss://`)** endpoints.
   - **Server:** Tokyo (`ap-northeast-1`) Ubuntu 22.04/24.04 VPS (`~$40/mo`).
3. **Bootstrap the Server (2 minutes):**
   ```bash
   bash mev_bot/setup_tokyo_vps.sh
   ```
   *(Or locally on Windows: `cd mev_bot && npm install && npm run compile && npm run preflight`)*
4. **Configure `mev_bot/.env` & Deploy the Contract (`~$0.013` gas):**
   - Copy `mev_bot/env.example` to `mev_bot/.env` and paste your Chainstack HTTPS + WS URLs and fresh gas-only wallet key.
   - Deploy with 1 command:
     ```bash
     APEX_DEPLOY_ARMED=1 npm run deploy:live
     ```
   - Paste the printed `APEX_EXECUTOR_ADDRESS=0x...` into `mev_bot/.env`.
5. **Start 24/7 Live Extraction:**
   - First verify 10 minutes in `DRY_RUN` (`APEX_MEV_LIVE_ARMED=0`), then flip `APEX_MEV_LIVE_ARMED=1` in `mev_bot/.env`:
     ```bash
     pm2 start hyperevm_ws_keeper.mjs --name apex-hyperevm-mev -- --poll-ms 1000
     pm2 logs apex-hyperevm-mev
     ```
