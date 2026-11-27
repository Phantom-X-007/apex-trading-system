# APEX Wave 17-C — Standalone Zero-Collateral EVM Protocol Keepers (`keepers_evm/`)

> **Lane Classification:** Pure **Lane A** dry-run scanner, profitability engine, and simulation harness (`KEEPER_LIVE_ARMED=0`, `LIVE_BROADCAST_CAPABLE = false`, zero private keys, zero `eth_sendRawTransaction`, zero external runtime dependencies).

## 1. Architecture (Zero Smart Contracts, Zero Flash Loans, $0 Collateral)

All three keepers target permissionless on-chain protocol entrypoints where the protocol pays the EOA caller directly in the same transaction without requiring a custom executor contract, flash loan, or trading collateral:

1. **Curve `PegKeeperV2.update()` (`pegkeeper_v2.mjs`)**
   - Batches `estimate_caller_profit()`, `last_change()`, `action_delay()`, and `debt()` across configured crvUSD / scrvUSD PegKeeperV2 pools in a single Multicall3 (`0xcA11bde05977b3631167028862bE2a173976CA11`) read.
   - Evaluates exact `BigInt` caller reward (`20–50%` of realized peg-defense profit) minus EIP-1559 gas cost (`baseFee + priorityFee`, rounded UP conservatively) and enforces `action_delay` cooldowns.
   - Simulates candidates clearing `minProfitUsd` via `eth_call` + `eth_estimateGas` (with `+15%` gas buffer) and re-validates net profit against actual simulated return value and gas.

2. **Sky / MakerDAO `Dog.bark()` & `Clipper.redo()` (`sky_bark_redo.mjs`)**
   - Computes exact Maker/Sky `1e45` RAD kick bounties: `coin = tip + (tab * chip) / 1e18`.
   - `Dog.bark(ilk, urn, kpr)`: Checks `ink * spot < art * rate` (exact Vat unsafe condition) and available `Dog.Hole - Dog.Dirt` / per-ilk `hole - dirt` capacity before simulating `bark`.
   - `Clipper.redo(id, kpr)`: Detects stale/expired Dutch auctions via elapsed time `block.timestamp - tic >= tail`, price drop `price * 1e27 < top * cusp`, or `Clipper.status(id).needsRedo == true`, then simulates `redo`.

3. **Avantis Base (`8453`) Liquidation & TP/SL Keeper (`avantis_base_keeper.mjs`)**
   - Strictly verifies `eth_chainId == 8453`.
   - Enforces fail-closed oracle freshness (`maxOracleAgeS`, rejecting stale, missing, or future timestamps) and `$0` keeper collateral.
   - Evaluates exact `BigInt` unrealized PnL (net of borrow/rollover fees) with strict trigger precedence: **Liquidation** (`loss >= liqThreshold` or `liqPrice` breach) > **Stop-Loss** > **Take-Profit**.
   - Deducts both Base L2 execution gas and OP-Stack L1 DA fee (`GasPriceOracle.getL1Fee` at `0x420000000000000000000000000000000000000F`), checks `minGasCoverageRatio` (`1.50×` default) and `minProfitUsd`, and simulates execution via `eth_call` + `eth_estimateGas`.

## 2. Verified Keccak-256 4-Byte Function Selectors

| Protocol | Signature | Selector |
|---|---|---|
| Multicall3 | `aggregate3((address,bool,bytes)[])` | `0x82ad56cb` |
| Curve PegKeeperV2 | `estimate_caller_profit()` | `0xd0d18491` |
| Curve PegKeeperV2 | `update()` / `update(address)` | `0xa2e62045` / `0x1c1b8772` |
| Curve PegKeeperV2 | `last_change()` / `action_delay()` / `debt()` | `0x394b146d` / `0x2b9b01e3` / `0x0dca59c1` |
| Sky / Maker Dog | `bark(bytes32,address,address)` | `0xed998908` |
| Sky / Maker Dog/Vat | `ilks(bytes32)` / `Hole()` / `Dirt()` / `urns(bytes32,address)` | `0xd9638d36` / `0xaf7cfeb1` / `0xeda6e121` / `0x2424be5c` |
| Sky / Maker Clipper | `sales(uint256)` / `status(uint256)` / `redo(uint256,address)` | `0xb5f522f7` / `0x42d21ef7` / `0xd843416d` |
| Sky / Maker Clipper | `tip()` / `chip()` / `tail()` / `cusp()` | `0x2755cd2d` / `0xb61500e4` / `0x13d8c840` / `0x49ed5931` |
| Base GasPriceOracle | `getL1Fee(bytes)` | `0x49948e0e` |
| Avantis (Base) | `executeLimitOrder(uint8,address,uint256,uint256,bytes[])` | `0x46f6c8f5` |

## 3. Operational Runbook & Commands

Requires **Node.js >= 20** (tested on Node 22). Zero `npm install` or `node_modules` needed.

```bash
# Run full offline unit test suite (zero network)
node --test keepers_evm/test/unit/keepers.test.mjs

# Syntax-check all ESM modules
node --check keepers_evm/evm_rpc.mjs
node --check keepers_evm/pegkeeper_v2.mjs
node --check keepers_evm/sky_bark_redo.mjs
node --check keepers_evm/avantis_base_keeper.mjs
node --check keepers_evm/keeper_runner.mjs

# Single dry-run scan cycle (writes atomic status + events log)
cd keepers_evm
npm run watch:keepers:once

# Continuous coalesced dry-run watch loop (default 3000 ms)
npm run watch:keepers
```

## 4. Safety Invariants & Kill-Switch

- **Strictly Disarmed:** `KEEPER_LIVE_ARMED=0` everywhere; `attemptBroadcastGuard` never broadcasts when disarmed, halted, or in this Lane A package (`LIVE_BROADCAST_CAPABLE = false`).
- **Emergency HALT Kill-Switch:** Touch `state/paper/keepers_evm/HALT` to immediately halt all scan/execution paths. Remove the file only after investigating the cause.
- **Rolling Revert-Gas Circuit Breaker:** Persisted atomically to `state/paper/keepers_evm/breaker_state.json`. Trips HALT automatically when cumulative revert gas within `windowS` reaches `maxRollingGasUsd` or consecutive reverts reach `maxConsecutiveReverts`. Corrupt breaker state fails closed and writes HALT without overwriting forensic evidence.
- **URL & Credential Scrubbing:** Every RPC endpoint, error message, status output, and rotated `events.jsonl` line passes through `redactUrl()` before writing or logging.
- **Promotion Gate (Lane B):** Adding any live EOA signer/broadcaster requires a dedicated `< 300` LOC `lane-b` PR, 24–48 h dry-run soak with zero unexpected simulation drift, 100% green `Fast Gate (Security, JS, Live & UI)`, and **explicit owner approval**.
