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

3. **Real Kamino Flash Fees — Ceiling Rounded, `0 bp` Strictly MarginFi V2 (both scanners)**
   - A Kamino (`klend`) flash loan pays the reserve's own `flashLoanFeeSf`, a `u64` fixed-point fraction with 60 fractional bits (`fee_rate = flashLoanFeeSf / 2^60`). Decoding the reserve account is the caller's job; the scanners take the decoded `kaminoReserve: { flashLoanFeeSf, referralFeeBps, lendingMarket }`.
   - Every division is an exact `BigInt` ceiling (`mulDivUp`): `ceil(amount * flashLoanFeeSf / 2^60)`, at least `1` raw unit when non-zero, plus the `referralFeeBps` share added on top (an upper bound, never an under-estimate). `computeKaminoFlashFee()` in `lending_liq_scanner.mjs` is the single implementation; `lst_clmm_scanner.mjs` reuses it.
   - **`0 bp` is reserved strictly for verified MarginFi V2** native flash loans (`defaultFlashFeeBp: 0n`). An explicit `flashFeeBp: 0n` on Kamino with no decoded reserve is rejected `KAMINO_ZERO_FLASH_FEE_UNVERIFIED` (also when `flashProvider` is omitted, because it defaults to `klend`). With no decoded reserve the fee is the conservative `KAMINO_ASSUMED_FLASH_FEE_BP = 1` bp, never `0`. A decoded `flashLoanFeeSf` of exactly `0` is accepted as an on-chain fact.
   - Fail-closed reasons: `KAMINO_FLASH_LOANS_DISABLED` (`flashLoanFeeSf === u64::MAX`), `UNVERIFIED_KAMINO_MARKET` (only Main Market `7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF` is accepted), `INVALID_KAMINO_FEE_INPUT` / `INVALID_LST_ARB_INPUT` (malformed or out-of-range values). Results carry `flashFeeSource` (`DECODED_RESERVE`, `DECODED_RESERVE_ZERO`, `ASSUMED_CONSERVATIVE_BP`, `PROVIDER_BP_PARAM`).

## Wave 27 Solana Speed-Stack Modules (all read-only, disarmed, zero npm dependencies)

| Module | What it does |
| --- | --- |
| `pool_discovery_feeder.mjs` | Live **read-only** catalog feeder: Orca Whirlpool, Raydium CLMM and Meteora DLMM pools plus Sanctum Infinity LST entries, TVL `>= $1,000` compared as exact `BigInt` micro-USD. GET-only against an `https` host allowlist (no redirects, size and timeout caps). Account hydration goes through `getMultipleAccounts` in batches of 100: the pool account owner must equal the venue's verified program id, Token-2022 mints are accepted only with benign extensions plus epoch-aware `TransferFeeConfig`. Freshness is **slot-lag based**, never wall-clock. |
| `route_graph.mjs` | Pure distinct-pool, same-DEX 2-4 hop cycle graph keyed by pool id, with per-pair/per-mint/per-hop caps, an exact-`BigInt` fee-adjusted pre-screen (`spot * PROD(1 - fee) * PROD(1 - transfer fee) > 1`), `IMPLAUSIBLE` / `UNPRICED` fail-closed statuses and an indexed priority heap (`RoutePriorityQueue`). |
| `account_replay.mjs` | Account-delta replay recorder (artifacts only under `state/paper/sol_jito_bot/replays/`, path-traversal and symlink-escape refused, no URLs or secrets persisted), canonical dependency digest, and a clean-room exact-`BigInt` multi-tick / multi-bin parity verifier. `verifyGoldenReplayFixture()` replays `test/fixtures/golden_solana_pools.v1.json` (Orca dynamic tick arrays + oracle, Raydium bitmap extension + order invariance, Meteora directional bin arrays + Clock-pinned fees, Token-2022 epoch-boundary fees). |
| `unsigned_tx_verifier.mjs` | Strictly **unsigned** v0 bundle verifier: every hard invariant (CU limit, 1232-byte MTU, single fee-payer signer, all-zero signatures, Drift absent from every account and lookup table, exactly one trailing Jito tip, flash borrow/repay instruction order) is checked on the exact bytes **before** the first RPC call, then `simulateTransaction` with `sigVerify: false`. |
| `route_optimizer_cache.mjs` | Bounded decode cache, 50,000-entry exact hop-quote cache keyed on dependency **content** (slot-only refreshes keep hits), deterministic failure cache, selective account-level invalidation, bounded liquidity-aware beam search, worker env stripping, mainnet genesis and Kamino-reserve guards. |
| `quote_parity_and_canary.mjs` | Jupiter v6 instruction guard, the read-only **`$1` USDC canary cap** (exact lamports, derived from the worst-case output of a fresh 1-USDC -> WSOL quote), local-vs-external quote parity, monotonic latest-event latency, and the **30-minute shadow benchmark Go/No-Go gate** (`evaluateThirtyMinBenchmarkGate`, below). |

### Opt-in live catalog (`--live-catalog`)

```powershell
# Read-only pool discovery + hydration + route-graph pre-screen, one cycle (disarmed, 0 broadcasts)
node sol_jito_bot/sol_jito_runner.mjs --once --live-catalog
```

- Off by default, so `--sample`, `--once` and every existing test stay deterministic. It cannot be combined with `--sample` (offline) and adds a `liveCatalog` block to `keeper_status.json` only when on.
- Advisory: a catalog outage (`ALL_CATALOG_SOURCES_FAILED`) or hydration error (`HYDRATION_FAILED`) is reported in the block and never trips the breaker or fails the main scan.

### 30-minute shadow benchmark Go/No-Go gate

`evaluateThirtyMinBenchmarkGate()` is strict: **every** check must pass, and missing or malformed evidence is a failure, never a pass. GO only authorises a **read-only** shadow run; signing, broadcasting and live execution stay disabled.

1. `QUEUE_DEPTH_SLOPE_NON_POSITIVE` — exact least-squares slope of queue depth over time `<= 0`.
2. `QUOTE_PARITY_ZERO_MISMATCHES` — zero mismatches and at least one exact comparison.
3. `STALE_RESULT_DISCARD_ACTIVE` — older-slot results are discarded.
4. `PEAK_RSS_BELOW_LIMIT` — peak RSS `< 500,000,000` bytes.
5. `NO_BROADCAST_NO_SIGNING` — `broadcastsAttempted === 0`.

`deploy/benchmark_solana_relay.mjs --emit-intel-snapshot FILE` runs this gate over a real benchmark run and publishes the result to the Control Center `SOLMEV` card (see `deploy/README_VPS_FLEET.md`).

## Safety Invariants (Fail-Closed)

- **Strictly Disarmed (`SOL_JITO_LIVE_ARMED=0`):** Any value other than `"0"` throws `LiveArmViolationError` and exits non-zero (`exitCode = 2`) **before any network I/O or disk write**. `LIVE_BROADCAST_CAPABLE = false`, `broadcastsAttempted = 0`.
- **8-Method Read-Only Solana RPC Allowlist (`sol_rpc_safety.mjs`):** ONLY `getSlot`, `getBlockHeight`, `getLatestBlockhash`, `getAccountInfo`, `getMultipleAccounts`, `getRecentPrioritizationFees`, `getGenesisHash`, `simulateTransaction` are permitted. `getGenesisHash` (added in Wave 27) is a parameterless pure read that lets a runner prove it is talking to Solana mainnet (`5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d`) before it trusts any other answer. `sendTransaction`, `sendBundle`, and all other RPC methods throw `ReadOnlyRpcError` before calling `fetch()`.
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

# Run the core unit suite, or every sol_jito_bot suite
node --test sol_jito_bot/test/unit/sol_jito.test.mjs
node --test sol_jito_bot/test/unit/*.test.mjs
```

### Emergency HALT

```powershell
# Engage HALT kill-switch
New-Item -ItemType File -Force state/paper/sol_jito_bot/HALT | Out-Null

# Clear HALT kill-switch
Remove-Item -Force state/paper/sol_jito_bot/HALT
```

## Speed stack (zero hot-path RTT, still disarmed)

Loop mode (`node sol_jito_runner.mjs`, not `--once` / `--sample`) starts a background cache that refreshes
`getLatestBlockhash(processed)` every 400 ms, recent prioritization fees every 2 s and the leader schedule every 30 s.
Each scan then reads its chain head from that cache with zero RTTs (`status.speedStack.chainHeadSource`), falling back to
RPC when the cache is stale (> 5 s). `SOL_JITO_SPEED_STACK=0` turns it off. `SOL_JITO_JITO_VALIDATORS` (comma list of
validator identities) marks Jito-BAM leaders for `LeaderScheduleTipController`; unknown leaders are refused for bundles.

- Leader schedule reads use a separate two-method read-only allowlist (`getEpochInfo`, `getLeaderSchedule`); the pinned
  8-method `sol_rpc_safety.mjs` allowlist is unchanged.
- `evaluateSpeedStackShadowBundle` composes the cached blockhash, the leader-aware EV-optimal tip, an exact Jito EV
  re-check, `unsigned_tx_verifier.mjs` pre-sim invariants, cached ALT tables and a multi-land lane plan
  (`planMultiLandSubmission`: atomic bundles only on Jito bundle lanes). It never signs or submits.
- `native_speed_kernels.mjs` routes CPMM / CLMM / DLMM quotes, the cycle prescreen, the optimal flash borrow and the
  Jito EV check to `rust/apex-napi/index.mjs` when that addon exists and its contract text matches; otherwise the exact
  BigInt twins decide (held to `test/fixtures/native_speed_kernel_parity.v1.json`, computed by `apex/core_bridge.py`).
  `APEX_RUST_CORE=0` forces the twins.
