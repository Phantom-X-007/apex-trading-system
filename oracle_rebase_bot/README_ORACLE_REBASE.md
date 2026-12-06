# APEX Oracle-Lag, Rebase-Block & Pendle Bot (Wave 18-B, Pure Lane A)

Standalone, **strictly disarmed, read-only** Node.js ESM watcher implementing three zero-capital deterministic
state-transition scanners matching our verified Nov 2026 quant spec in
[`apex/oracle_lag_and_rebase_arb_engine.py`](../apex/oracle_lag_and_rebase_arb_engine.py) and
[`apex/oev_oracle_engine.py`](../apex/oev_oracle_engine.py) in pure exact `BigInt`:

| Scanner | Module | What It Detects |
|---|---|---|
| **Oracle-Lag Deviation & Heartbeat Pre-Stager** | [`oracle_lag_watcher.mjs`](oracle_lag_watcher.mjs) | Compares off-chain reference mids (`CEX / Hyperliquid allMids`) vs on-chain feeds (`Chainlink` / `RedStone` `latestRoundData()` or `Pyth` `getPriceUnsafe()`). Computes exact `divergenceBp`, predicts imminent oracle pushes when `\|divergenceBp\| >= deviationThresholdBp` OR `nowS - updatedAtS >= heartbeatS - preStageLeadS`, and pre-stages zero-capital liquidation / PMM backrun bundles in exact `BigInt`. |
| **LST & Yield-Token Rebase-Block Arb Scanner** | [`rebase_arb_scanner.mjs`](rebase_arb_scanner.mjs) | Tracks on-chain `convertToAssets(1e18)` / `getPooledEthByShares(1e18)` / `getRate()` for `wstETH`, `weETH`, `kHYPE`, `sUSDe`, `sUSDS` against lagging DEX `sqrtPriceX96` or reserve spot ratios. Detects exact rebase-block rate jumps (`deltaRateBp`) and sizes concave optimal zero-capital flash-swaps with buffer-capped zero-excess-revert protection. |
| **Pendle `SY <-> PT + YT` Flash-Mint & Maturity Scanner** | [`pendle_arb_scanner.mjs`](pendle_arb_scanner.mjs) | Checks exact `PT + YT == 1.0 SY` parity (`FLASH_MINT_AND_SELL_PT_YT` when `pt + yt > 1`, `FLASH_BUY_PT_YT_AND_REDEEM` when `pt + yt < 1`) net of mint/redeem fee, swap fee, slippage, quadratic impact, and gas; plus near-maturity PT pull-to-par mispricing and post-maturity atomic 1:1 SY redemption. |

[`oracle_rebase_runner.mjs`](oracle_rebase_runner.mjs) runs all three scanners in one coalesced dry-run loop.
[`rpc_safety.mjs`](rpc_safety.mjs) provides the read-only JSON-RPC failover client, pure-`BigInt` Keccak-256 / ABI /
Multicall3 helpers, `redactUrl()`, HALT kill switch, and persisted rolling revert-gas circuit breaker.

---

## Non-Negotiable Safety Posture

1. **Strictly Disarmed (`ORACLE_REBASE_LIVE_ARMED=0`):** Any value other than `"0"` (e.g., `"1"`, `"true"`, `"yes"`)
   is refused immediately with `SafetyError("LIVE_ARMED_REFUSED")` and exit code `2` before any network or disk I/O.
2. **Read-Only RPC Allowlist:** Only read methods (`eth_call`, `eth_getBlockByNumber`, `eth_chainId`, `eth_gasPrice`,
   `eth_getLogs`, etc.) are allowed. Any write/send method (`eth_sendRawTransaction`, `eth_sendTransaction`, `eth_sign`,
   `mev_sendBundle`, ...) throws `SafetyError("RPC_METHOD_FORBIDDEN")` before touching the network.
3. **Zero External Dependencies:** Pure Node `>=20` / Node 22 ESM built-ins only (`node:crypto`, `node:fs`, `node:path`,
   `node:url`, `node:buffer`, `node:test`, `node:assert/strict`, global `fetch`). Never requires `npm install`.
4. **Exact `BigInt` Arithmetic & Fail-Closed Guards:** All WAD (`1e18`), USD-micros (`1e6`), bps (`1e4`), Q64.96
   `sqrtPriceX96`, and timestamps use exact `BigInt`. Proceeds round down (`mulDivFloor`), costs round up (`mulDivCeil`).
   Stale, future-dated, zero, negative, incomplete-round, wide-confidence, or malformed data fails closed.
5. **URL & Secret Redaction:** Every log line, error message, status JSON, and event entry passes through `redactUrl()`
   (reducing embedded URLs to `scheme://host` or `scheme://host/***`). Zero keys or private tokens in tracked files.

---

## Quickstart & Dry-Run Commands

```powershell
# Run deterministic offline fixture cycle (zero network required)
node oracle_rebase_bot/oracle_rebase_runner.mjs --once --offline-sample

# Run full unit test suite (pure node:test, zero dependencies)
node --test oracle_rebase_bot/test/unit/oracle_rebase.test.mjs

# Syntax check all modules
node --check oracle_rebase_bot/rpc_safety.mjs
node --check oracle_rebase_bot/oracle_lag_watcher.mjs
node --check oracle_rebase_bot/rebase_arb_scanner.mjs
node --check oracle_rebase_bot/pendle_arb_scanner.mjs
node --check oracle_rebase_bot/oracle_rebase_runner.mjs

# Live read-only single cycle or coalesced loop (after copying env.example -> .env)
cd oracle_rebase_bot
copy env.example .env
npm run watch:oracle:once
npm run watch:oracle
```

Exit codes:
- `0`: completed cleanly
- `1`: unexpected internal runtime error
- `2`: refused (`ORACLE_REBASE_LIVE_ARMED !== "0"`, invalid config, or invalid CLI flags)
- `3`: halted (`HALT` file present or circuit breaker tripped under `--once`)

---

## State Layout & Kill Switch

All runtime artifacts live under `state/paper/oracle_rebase_bot/` (git-ignored; override with `ORACLE_REBASE_STATE_DIR`
or `--state-dir`):

| File | Purpose |
|---|---|
| `keeper_status.json` | Atomically written per-cycle telemetry (`armed: false`, `dryRun: true`, `broadcastCapable: false`, per-scanner counts, breaker state). |
| `events.jsonl` | Alert plans, halts, and scanner errors (size-rotated at 5 MB, keeping 3 archives). |
| `HALT` | Operator kill switch. Create this file (any contents) to immediately pause all scanners; delete it to resume. |
| `breaker_state.json` | Atomically persisted rolling revert-gas breaker. Trips and writes `HALT` if rolling revert gas exceeds `ORACLE_REBASE_MAX_REVERT_GAS_USD` within `ORACLE_REBASE_REVERT_WINDOW_S` or consecutive reverts hit `ORACLE_REBASE_MAX_CONSECUTIVE_REVERTS`. Corrupt/unreadable state fails closed (tripped). |

---

## Operator JSON Config Schemas (Read-Only Live Mode)

- `ORACLE_LAG_FEEDS_FILE`: JSON array of `{ opportunityId, asset, chain?, oracleKind ("chainlink"|"redstone"|"pyth"), feedAddress, priceId? (pyth bytes32), decimals?, deviationThresholdBp, heartbeatS, preStageLeadS, pmmOpportunity? }`.
- `REBASE_ARB_VAULTS_FILE`: JSON array of `{ opportunityId, vaultProtocol, vaultSymbol, assetSymbol, vaultAddress, rateMethod ("convertToAssets"|"getPooledEthByShares"|"getRate"), poolAddress, poolKind ("v3_slot0"|"v2_reserves"), token0Decimals?, token1Decimals?, vaultIsToken0?, dexPoolLiquidityUsd, vaultInstantCapacityUsd, maxFlashLoanUsd, gasCostUsd, flashLoanFeeBps?, dexSwapFeeBps?, vaultFeeBps? }`.
- `PENDLE_ARB_MARKETS_FILE`: JSON array of `{ opportunityId, marketSymbol, sySymbol, marketAddress, oracleAddress?, twapDurationS?, ptPriceInSy?, ytPriceInSy?, syPriceUsd, ptAmmLiquidityUsd, ytAmmLiquidityUsd, maxFlashLoanUsd, gasCostUsd, mintRedeemFeeBps?, swapFeeBps?, swapSlippageBps?, benchmarkApyBps? }`.

> Unconfigured scanners report `UNCONFIGURED` cleanly without crashing other scanners. Any future live-execution adapter
> belongs in a separate small **Lane B** PR with explicit owner sign-off, never by flipping flags in this Lane A package.

## Deploy unit, clocks and refusals (W69)

**Files to copy.** This folder does not run alone: it imports four files from its siblings. A host needs
`oracle_rebase_bot/` plus `keepers_evm/evm_live_signer.mjs`, `keepers_evm/executor_v3_encoder.mjs`,
`keepers_evm/soak_metrics.mjs` and `deploy/multichain_route_cache_engine.mjs`, at the same relative paths. No `npm install`.
`rust/apex-napi` is optional (the BigInt twin answers without it). Dry run first:
`node oracle_rebase_bot/oracle_rebase_runner.mjs --once --offline-sample`, then `--once` with the read-only env filled in.

**Clocks.** Oracle age is the oracle's own time against the block timestamp of the block it was read at. The local clock
is used for two bounds only:
- **Our own read:** each scanner reads the head and its data in one Multicall3 call (one round trip, one block; two on
  Arbitrum / zkSync, where `block.number` is not the chain's height). A head older than `ORACLE_LAG_MAX_HEAD_AGE_MS` /
  `REBASE_ARB_MAX_TELEMETRY_AGE_MS` / `PENDLE_ARB_MAX_TELEMETRY_AGE_MS` (30 s each), or more than 15 s ahead of the local
  clock, makes that scanner report `ERROR` (`STALE_HEAD` / `HEAD_AHEAD_OF_CLOCK`) with no plans. A lagging RPC or a
  stopped sequencer is never read as a lagging oracle. Keep the host on NTP.
- **Reference age:** a stream price is fresh by its receipt time, and a Pyth Hermes price also by its own `publish_time`.

**Reference must be newer.** A reference published before the on-chain oracle's own update is refused
(`REF_OLDER_THAN_ORACLE` in the watcher, `REFERENCE_OLDER_THAN_ORACLE` in the evidence record).

**Refusals an operator will meet.**
- `ORACLE_LAG_WS_PROTOCOL=pyth_hermes` without `ORACLE_LAG_WS_URL` or with empty `ORACLE_LAG_WS_PRICE_IDS_JSON`: exit 2
  (`BAD_CONFIG`). A keyed Hermes endpoint carries its key in the URL path; it is redacted in every log line.
- Armed, plan on a rollup (anything except Ethereum, its testnets and HyperEVM): vetoed `L2_L1_DATA_FEE_UNACCOUNTED`. The
  shared signer does not price the L1 data fee and this CLI wires no fee source yet, so rollup plans are scanned and
  logged but never sent.
- Oracle-lag and pull-to-par plans need verified Pyth + Chainlink evidence and a simulation record that this CLI does not
  yet produce: they stay `ORACLE_EVIDENCE_MISSING` and are never sent. Rebase, Pendle parity and matured-PT plans on an
  owner route are the plans an armed run can send.
- A failed `decimals()` read skips the feed (`INVALID_ORACLE_DECIMALS`); a failed Pendle PT oracle read skips the market
  (`INVALID_PT_PRICE`). Neither falls back to a default.

## Wave 58 PR-B8 — live signer (Lane B)

This folder is Lane B (`scripts/check_lane_guard.py`). It still ships disarmed: `ORACLE_REBASE_LIVE_ARMED=0` runs only the
read-only scan plane, which never reads a key, signs or sends. `ORACLE_REBASE_LIVE_ARMED=1` arms the shared signer in
`keepers_evm/evm_live_signer.mjs` only when the whole live block of `env.example` is valid (operator key file, https://
RPCs without user:pass@, private relays on chain 1 / an explicit sequencer on L2s, gas caps, the V3 executor). Anything
missing exits 2 before any I/O, and the offline sample mode is never armed.

- **What it sends:** gate-accepted plans with an owner route (`ORACLE_REBASE_EXECUTION_ROUTES_JSON`), through
  `executeFlashSteps` / `executeBatchSteps`. The oracle-lag ranking is unchanged. W67 (KEEPERS-B-1): rebase, Pendle parity
  and matured-PT redeem plans on those atomic routes are judged by the signer's own simulation of the exact calldata
  (no separate `revm` record, no Pyth + Chainlink pair; positive net profit required; the route must bind on an armed V3
  executor). Oracle-lag and pull-to-par plans keep the full Pyth / Chainlink latency, Pendle spread and simulation-evidence
  gate. A matured-PT redeem sizes a `FROM_PLAN` flash from its `optimalNotionalUsdMicro`.
- **Revert breaker (W67, KEEPERS-B-8):** Ethereum mainnet relay routes and non-L2 chains keep the strict 3-revert latching
  `HALT`. Reverts on an L2 rollup in sequencer mode use a cost lane: the same rolling USD cap or
  `ORACLE_REBASE_L2_MAX_CONSECUTIVE_REVERTS` (10) trips a paged cooldown (`BREAKER_L2_ALERT` event, `PAGE` line) that clears
  when the window rolls; the `ORACLE_REBASE_L2_MAX_COOLDOWNS_PER_DAY`-th (3) cooldown in 24 h, or strict-lane spend helping
  exceed the USD cap, latches `HALT`. A fill clears only its own lane (an L2 fill never resets the mainnet count); an
  unknown submit mode is strict.
- **Before signing:** the halt files (`state/paper/GLOBAL_HALT`, `state/paper/mev_bot/HALT`, this bot's `HALT`; any stat error
  other than ENOENT counts as halted), the bot's circuit breaker, `eth_call` + `eth_estimateGas` of the exact calldata,
  the V3 profit probe (`minProfit = type(uint256).max` -> `InsufficientProfit(actual)`, then `minProfit` just under it),
  the fee / gas-limit / per-transaction cost caps, and the net profit after gas.
- **Signing and sending:** a pure-JS secp256k1 EIP-1559 signature (RFC 6979, low-s), a durable journal record keyed by the
  transaction hash and written with fsync BEFORE the broadcast, and private submission with `X-Flashbots-Signature`.
  On start and every tick the journal is reconciled by receipt, nonce and lookup. A transaction is never blindly resent.
- **One signer per key:** `state/paper/.signer_lock_<chainId>_<address>.lock`, the same lock mev_bot/v3 uses.
- **Supervisor telemetry:** `keeper_status.json` carries `gas_balance_base_units` (exact wei) and `gasObservedAtMs` only while
  the operator balance reading is under 30 s old. A missing or stale reading omits both, so the fleet supervisor fails closed.
