# APEX Wave 19-A — Standalone Solana Jito Atomic Scanner (`sol_jito_bot/`)

Pure Lane A, zero-external-dependency Node 22 ESM dry-run scanner & atomic v0 bundle planner for Solana zero-capital flash-loan liquidations and Sanctum LST / CLMM arbitrage.

## Core Architecture

1. **Zero-Revert-Burn Jito Atomic Bundle Model (`jito_tip_engine.mjs`)**
   - On Solana via the Jito Block Engine, the tip `SystemProgram.transfer` sits **inside** the atomic v0 transaction/bundle.
   - If simulation or on-chain execution reverts (slippage or profit assertion failure), the bundle drops cleanly and **tip burn = `0` lamports** (`revertTipBurnLamports === 0n`).
   - Exact `BigInt` lamport fee accounting (`1 SOL = 10^9 lamports`):
     - Base signature fee: `signatureCount * 5_000n` lamports
     - CU priority fee: `ceil(computeUnits * microLamportsPerCu / 1_000_000n)` lamports
     - Hard Solana tx CU limit: `computeUnits <= 1_400_000n`
     - Jito tip calibrated against `P50`/`P75`/`P95` tip floor, strictly bounded by `maxTipShareBp` (default `7500` bp = 75%) AND `netProfitLamports >= minProfitLamports`.

2. **Verified Venues & Explicit Drift Blocklist (Non-Negotiable)**
   - **BLOCKED FAIL-CLOSED:** **Drift** (`drift`, `drift_v2`, program `dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH`) is strictly excluded across lending, flash-loan, and DEX legs due to the `$285M` exploit.
   - **Lending Liquidations (`lending_liq_scanner.mjs`):** Kamino Lend (`klend`), MarginFi V2 (`marginfi`), and Save / ex-Solend (`save`) — atomic flash-borrow -> liquidate unhealthy obligation (`LTV >= liqThreshold`) -> swap seized collateral -> flash-repay inside a single v0 transaction + ALT.
   - **Sanctum LST + CLMM Flash Arb (`lst_clmm_scanner.mjs`):** `JitoSOL`, `mSOL`, `bSOL`, `INF`, `dSOL` instant-unstake / mint rate via Sanctum Infinity vs Orca Whirlpool (`orca_whirlpool`), Raydium CLMM (`raydium_clmm`), Meteora DLMM (`meteora_dlmm`), and Phoenix (`phoenix`).

## Safety Invariants (Fail-Closed)

- **Strictly Disarmed (`SOL_JITO_LIVE_ARMED=0`):** Any value other than `"0"` throws `LiveArmViolationError` and exits non-zero (`exitCode = 2`) **before any network I/O or disk write**. `LIVE_BROADCAST_CAPABLE = false`, `broadcastsAttempted = 0`.
- **7-Method Read-Only Solana RPC Allowlist (`sol_rpc_safety.mjs`):** ONLY `getSlot`, `getBlockHeight`, `getLatestBlockhash`, `getAccountInfo`, `getMultipleAccounts`, `getRecentPrioritizationFees`, `simulateTransaction` are permitted. `sendTransaction`, `sendBundle`, and all other RPC methods throw `ReadOnlyRpcError` before calling `fetch()`.
- **URL & Credential Scrubbing:** Every endpoint URL, Bearer token, API key query/path token, and error message passes through `redactUrl()` before logging or persistence.
- **HALT Kill-Switch & Atomic Persisted Breaker:** Creating `state/paper/sol_jito_bot/HALT` halts all candidate planning immediately. Consecutive/rolling RPC failures or any non-zero revert burn persist atomically to `state/paper/sol_jito_bot/breaker_state.json` and fail closed (including on corrupt JSON).

## Quickstart & Verification

No `npm install` or external packages required (Node `>= 20`, tested on Node 22 ESM):

```powershell
# Run deterministic offline sample scan (writes state/paper/sol_jito_bot/keeper_status*.json & events.jsonl)
node sol_jito_bot/sol_jito_runner.mjs --sample

# Run single live read-only Solana RPC head scan (disarmed, 0 broadcasts)
node sol_jito_bot/sol_jito_runner.mjs --once

# Run coalesced dry-run polling loop (1s cadence)
node sol_jito_bot/sol_jito_runner.mjs --poll-ms 1000

# Run full unit test suite
node --test sol_jito_bot/test/unit/sol_jito.test.mjs
```

### Emergency HALT

```powershell
# Engage HALT kill-switch
New-Item -ItemType File -Force state/paper/sol_jito_bot/HALT | Out-Null

# Clear HALT kill-switch
Remove-Item -Force state/paper/sol_jito_bot/HALT
```
