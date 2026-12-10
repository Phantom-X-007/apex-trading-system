# APEX Wave 19-A — Standalone Solana Jito Atomic Scanner (`sol_jito_bot/`)

Zero-external-dependency Node 22 ESM scanner & atomic v0 bundle planner for Solana zero-capital flash-loan liquidations and Sanctum LST / CLMM arbitrage. Since Wave 58 PR-B9 the folder is **Lane B** and can execute live when the owner arms it (`SOL_JITO_LIVE_ARMED=1`); it ships disarmed and behaves exactly as the scanner below until then.

## Wave 58 PR-B9 — armed live execution (Lane B, disarmed by default)

| Module | Role |
| --- | --- |
| `sol_live_tx_signer.mjs` | Pure Ed25519 signer + v0 `VersionedTransaction` builder: base58 / compact-u16 codecs, keypair loading (`APEX_SOL_PRIVATE_KEY` or `APEX_SOL_KEYPAIR_FILE`: 64-byte JSON array, base58 64-byte secret, or 32-byte seed; public key derived through `node:crypto` PKCS#8 and checked), PDA / ATA derivation, ComputeBudget / System / Jito tip / Kamino KLend flash borrow-repay / MarginFi flashloan builders, Jupiter-shape swap instructions, canonical key order, lookup-table compression (tip accounts stay static), atomic-envelope validation and the Hard Line 5 Drift guard, all **before** `crypto.sign`. `txSignature = base58(signature)` is known before sending. |
| `jito_bundle_broadcaster.mjs` | Live https Solana RPC (no `sendTransaction`), multi-region Jito Block Engine client (`getTipAccounts`, `sendBundle` with `{ encoding: "base64" }`, `getBundleStatuses`), the exclusive signer lock `state/paper/.signer_lock_sol_<pubkey>.lock` (hard link + `.reap`), fail-closed `GLOBAL_HALT` / `HALT` probes, SOL gas telemetry, the durable pre-send journal and the shared live pipeline (`createLiveBundleExecutor`). |
| `klend_liquidation_encoder.mjs` | Verified Kamino Lend liquidation encoder (wraps `kamino_liquidation_feed.buildKlendLiquidationInstructions`): pinned klend commit / IDL provenance, Main Market + non-permissioned market gate, `klendSimulationVerdict` (klend `Custom` codes) and `verifyKlendProgramAccount`. Never signs or sends. |
| `sol_live_executor.mjs` | Armed runtime for this bot: preflight, candidate resolution (upstream `execution` blocks or the Jupiter v6 LST round trip inside a KLend WSOL flash loan), Jupiter `/swap-instructions` client, lookup-table fetch, flash-arb net-balance guard, and the status block. |

**Arming.** `SOL_JITO_LIVE_ARMED` unset or `"0"`: scanner only, no key read, no lock, nothing signed or sent (`broadcastsAttempted: 0`). `"1"`: armed. Any other value exits 2 before any I/O; so do `--sample` and `--emit-shadow-telemetry` when armed (offline modes never skip the live preflight).

**Armed preflight (exit 2 on any refusal, every problem listed, no key material printed).** Explicit https RPC (`SOL_RPC_PRIMARY_URL` / `SOL_RPC_FALLBACK_URL` / `SOL_RPC_URLS`) and Jito Block Engine (`SOL_JITO_BLOCK_ENGINE_REGIONS`, `SOL_JITO_BLOCK_ENGINE_URLS` or `JITO_BLOCK_ENGINE_URL`); a valid Ed25519 key; the signer lock; no `GLOBAL_HALT` / `HALT` (any `stat` error other than `ENOENT` counts as present); mainnet genesis hash; a fresh SOL balance at or above `SOL_JITO_MIN_SOL_BALANCE_LAMPORTS` (default 0.5 SOL, the fleet supervisor's floor); a fresh blockhash with block-height margin; at least one Block Engine tip account that is also a public mainnet tip account.

**Per candidate.** Fresh blockhash (`lastValidBlockHeight` margin) -> journal lookup first (an intent never has two landable attempts; LANDED is final) -> gas >= floor + spend -> build + Drift guard + atomic envelope `[CU limit, CU price, setup, flash borrow, swaps / liquidation, flash repay, Jito tip]` + sign -> `simulateTransaction` (`sigVerify: true`, `replaceRecentBlockhash: false`, `err === null`, `unitsConsumed` within the limit) -> net-balance guard on the simulated post-state (delta SOL + delta WSOL - fee >= `SOL_JITO_MIN_PROFIT_LAMPORTS`) -> durable `SIGNED_PRE_SEND` journal entry (fsync + rename) -> `sendBundle` -> reconciliation by `getSignatureStatuses` / `getBundleStatuses`, `EXPIRED` only once the finalized block height passes `lastValidBlockHeight`. There is no resend path. A bundle that does not land costs 0 lamports (tip inside the transaction).

**Candidates.** The scan's executable candidates come from injected inputs or, armed, from `SOL_JITO_OPPORTUNITY_FILE` (`apex.sol_jito_bot.opportunities.v1`: `{ schema, asOfMs, obligations, lstOpportunities }`, stale after `SOL_JITO_OPPORTUNITY_MAX_AGE_MS`, default 2 s). A candidate is executed only when its accounts are resolved: an upstream `execution` block from a verified encoder, or (LST / CLMM arbs) `SOL_JITO_JUPITER_API_URL` plus all four `SOL_JITO_KLEND_*` WSOL reserve accounts. Otherwise it is skipped with `EXECUTION_UNRESOLVED`; accounts are never guessed.

**Status.** Armed `keeper_status.json` carries `mode: "LIVE_ARMED_ATOMIC"`, `liveArmed`, `broadcastsAttempted`, a `live` block (journal counts, refusals, last cycle) and, at the top level for `deploy/fleet_supervisor.mjs`, `gas_balance_base_units` (exact lamports string) and `gasObservedAtMs`, present only while the balance read is at most 30 s old.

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
   - **Sanctum LST + CLMM Flash Arb (`lst_clmm_scanner.mjs`):** `JitoSOL`, `mSOL`, `bSOL`, `INF` instant-unstake / mint rate via Sanctum Infinity vs Orca Whirlpool (`orca_whirlpool`), Raydium CLMM (`raydium_clmm`), Meteora DLMM (`meteora_dlmm`), and Phoenix (`phoenix`).
   - **dSOL is refused (Hard Line 5), at one central rule.** Drift's staked SOL stays in the `SUPPORTED_LSTS` catalog so its mint is recognised, but it is never tradable. `isBlockedProtocol` in `sol_rpc_safety.mjs` (the rule that already refuses the Drift program id) also refuses the exact, case-sensitive dSOL mint (`Dso1bDeDjCQxTrWHqUUi63oBvV7Mdm6WaobLbQ7gnPQ`, alone or inside a longer id; base58 is case-sensitive, so a re-cased mint is not matched), the symbol `dsol` as a whole token (trimmed, any case: `dSOL`, ` dsol `, `dSOL/SOL`), and either key handed over as raw bytes (Buffer, typed array, byte array). Every consumer inherits it: the signer (program ids, accounts, lookup-table keys and entries, labels), the executor (Jupiter route plan and swap accounts, `execution` blocks), `quote_parity_and_canary.mjs`, `alt_shredstream_adapter.mjs`, `unsigned_tx_verifier.mjs`, `route_graph.mjs` and `pool_discovery_feeder.mjs` (dSOL pools and the Sanctum dSOL entry are rejected; the dSOL mint is not sent to a catalog API). Both scanners walk the **whole** candidate with `findBlockedProtocolPath` (every field and key, mints as text or bytes, and the program ids, accounts, lookup tables and base64 / hex instruction data of an `execution` block), so an entry labelled `JitoSOL` whose instructions swap dSOL, or a liquidation with dSOL collateral or debt, is `BLOCKED_PROTOCOL_DRIFT`; a candidate too deep or too large to scan is refused. The live pipeline (`createLiveBundleExecutor.submit`) checks the built plan again **before the key is used** (`findDriftInLivePlan`: the same walk plus the payer's own dSOL token accounts, which a swap into dSOL writes without naming the mint), re-checks the serialized bytes, and then applies **exact** tests to every pre-state and simulated account (`driftExposureOfAccount`): the account's address is the Drift program or the dSOL mint; it is owned by the Drift program; it is an SPL Token / Token-2022 account whose mint field (bytes 0..32) is the dSOL mint (a swap, deposit or liquidation that moves dSOL must write a dSOL token account: the payer's, a pool vault, a reserve supply); or it is an Orca Whirlpool / Raydium CLMM / Meteora DLMM pool state with the dSOL mint in one of its two mint fields, at the offset the bot's own decoder reads. It does **not** search other programs' account data for the 32 bytes: a multi-asset state account (Sanctum Infinity's LST state list, a router config, a token registry) stores the dSOL mint next to every other mint it supports, and a JitoSOL swap that writes it moves no dSOL. The executor watches every writable account of a plan, so a dSOL token account or pool vault at an address nothing derives, or a dSOL pool, stops the bundle at the pre-state read (the transaction exists signed in memory at that point; it is never simulated, journaled or sent). **Lookup tables:** a table is refused for a blocked table key and for the Drift program id at any index. The dSOL mint as a table entry is refused only where an instruction references it (a transaction can only load an index it references, and a shared Jupiter / Sanctum table lists the mint of every LST it serves): `decodeAddressLookupTableAccount`, `packSolanaV0AltTransaction`, `findDriftInLivePlan` and `unsigned_tx_verifier.mjs` all apply `isBlockedUnreferencedTableEntry`. **Not proven by the account gate:** an account the caller never declares for the pre-state read (the executor declares every writable account; a bare caller of `submit` chooses its own `simAddresses`), and exposure through a wrapper or receipt token whose own mint is not dSOL. **Still refused (needs `sol_live_tx_signer.mjs`):** the signer's `assertNoDrift` still fails a table for listing the dSOL mint at any index, so a healthy route through a shared table that lists dSOL is refused at build until that check reads `isBlockedUnreferencedTableEntry` too. **Still open (needs `sol_live_tx_signer.mjs`):** a caller that hands instructions straight to `buildSignedV0Transaction`, outside the scanners and the live pipeline, can still sign the dSOL mint as raw bytes in instruction data, or the payer's dSOL account when the mint is never named (the `known gap` test in `w68_hard_line5_dsol_central_block.test.mjs` records both shapes).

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

- **Disarmed by default (`SOL_JITO_LIVE_ARMED=0`):** the scanner modules below keep `enforceDisarmedMode` (they throw `LiveArmViolationError` on any value other than `"0"`) and an armed process always hands them a keyless, disarmed environment, so `LIVE_BROADCAST_CAPABLE = false` still describes every scanner module. Only the Wave 58 live modules above sign or send, and only when armed.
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

## Deploying this folder (operator checklist)

- **Not self-contained yet.** The runner imports three files from the sibling `keepers_evm/` folder: `soak_metrics.mjs`, `bundle_order_guard.mjs` and (through it) `evm_live_signer.mjs`. Copy `sol_jito_bot/` **and** those three files at the same relative paths (or the whole repo, as `deploy/Dockerfile` does); the folder alone exits with `ERR_MODULE_NOT_FOUND`. `rust/apex-napi/` is optional (the exact BigInt twins decide without it).
- **State lives outside the folder by default:** `../state/paper/sol_jito_bot/` (status, events, breaker, `live_journal/`, risk ledger, `HALT`), the signer lock in `../state/paper/`, and `GLOBAL_HALT` in `../state/paper/`. Set `SOL_JITO_STATE_DIR` (or `--state-dir`) to move the bot's own files; a `GLOBAL_HALT` next to that directory is honoured too.
- **Dry run before arming:** `node sol_jito_runner.mjs --sample` (offline), then `node sol_jito_runner.mjs --once` with `SOL_JITO_LIVE_ARMED=0` and your RPC (read-only, 0 broadcasts). There is no armed preflight-only mode: `SOL_JITO_LIVE_ARMED=1 node sol_jito_runner.mjs --once` runs the preflight (exit 2 with every problem listed, nothing signed) and, when it passes, ONE real live cycle. Run it only once the owner has armed.
- **Profit accrues as WSOL, costs are paid in SOL.** Every landed bundle pays its tip and fee from the operator's SOL and leaves the profit in the operator's WSOL token account; nothing unwraps it. Top up or unwrap by hand before the balance reaches `SOL_JITO_MIN_SOL_BALANCE_LAMPORTS`, or submissions stop with `GAS_BELOW_FLOOR`.
- **3-hop payer token accounts (`SOL_JITO_LIVE_TRIANGULAR=1`).** The plan reads the payer's WSOL / mintA / mintB ATAs at `confirmed` (existence) and at `processed` pinned to the plan slot. An idempotent create is signed only for an ATA absent at `confirmed`, and its rent is in the on-chain minimum-out and the gas check. An existing ATA that is Token-2022, frozen, delegated, closable or not the payer's refuses. The simulation guard allows only those three declared accounts to be created or funded and checks each one before and after. Every Jupiter route step and setup instruction must stay inside the cycle's allow-listed classic-SPL mints, and a pool is used once per leg and once per route.
- **Liquidations: one VERIFIED encoder (Kamino Main Market, WSOL debt executable).** `klend_liquidation_encoder.mjs` is the verified Kamino Lend (Main Market) encoder: `[refresh_reserve x every obligation reserve (Scope / Pyth / Switchboard per reserve config), refresh_obligation, liquidate_obligation_and_redeem_reserve_collateral_v2]`, pinned to Kamino-Finance/klend `c3258aaa` (release 1.28.1). It is byte-for-byte equal to the official `libs/klend-interface` builders run on the committed mainnet fixture (`test/fixtures/klend_liquidation_golden.v1.json`, generator `test/golden/klend_interface_golden`, git-rev pinned), matches the klend IDL in `@kamino-finance/klend-sdk` 14.0.1 (sha256 `8227dbd3...`), and `tools/klend_liquidation_mainnet_sim.mjs` (opt-in, read-only) simulated it on 2 mainnet providers against a real healthy obligation: both fail at the liquidate instruction with `Custom(6016) ObligationHealthy`, so every account constraint, oracle refresh and staleness check passed (`test/fixtures/klend_liquidation_mainnet_sim.v1.json`). Vaults are the reserve's STORED fields (the program checks `address = reserve.liquidity.supply_vault`; legacy Main Market reserves predate the `[seed, reserve]` PDAs that klend-interface's high-level helper derives). Sizing follows klend's close factor / full-liquidation / at-once caps and priority rules (debt reserve = highest borrow factor, collateral = lowest liquidation threshold) in exact BigInt; a permissioned market or a referrer is refused. Round 2 (Codex review): a disabled oracle slot is the zero key OR klend's `NULL_PUBKEY` (`nu11111...`) and is always encoded as `None` (mainnet: refresh succeeds on 2 providers, passing the sentinel fails 6054); a reserve klend marks `stale` or with no refreshable oracle config is refused (`RESERVE_STALE` / `RESERVE_NO_ORACLE` / `RESERVE_ORACLE_CONFIG_INVALID`); `expectedWithdrawLiquidity` is klend's own share / fee rounding capped at the redeemable shares (`WITHDRAW_RESERVE_ILLIQUID` when it cannot redeem all); the farm CPI runs only after a successful liquidation and is NOT verified on chain, so a farmed withdraw / repay reserve is refused (`FARM_PATH_UNVERIFIED`) outside read-only simulation. Round 3 (Codex review): sizing and `expectedWithdrawLiquidity` run klend's own `Fraction` (U68F60) path bit-for-bit (`KlendFraction`; health values, Fraction bonus, close-factor clamp, seized shares, share fee, redemption) instead of a whole-bp bonus, which under-charged the share fee (220 vs klend 218); proven against a Rust reference on `fixed` 1.23.1 (`test/golden/klend_fixed_point_ref`, golden `test/fixtures/klend_fixed_point_golden.v1.json`) and a property test. **Execution slice (armed only, `SOL_JITO_LIVE_ARMED=1` + `SOL_JITO_KLEND_LIQ_SCAN=1`, no new env var):** a live-feed Kamino row whose debt reserve is the configured KLend WSOL flash reserve (`SOL_JITO_KLEND_*`) runs `[CU limit 1,000,000, CU price, payer WSOL / cToken / collateral ATAs, KLend WSOL flash borrow (= repay amount), refresh_reserve x N, refresh_obligation, liquidate v2, Jupiter route collateral -> WSOL, flash repay, Jito tip]`. At build time the obligation, its reserves, the market and the Clock are re-read byte-equal on every provider (`readObligation`) and re-evaluated; it refuses on provider disagreement, a stale slot, a stale or invalid oracle, `OBLIGATION_HEALTHY_AT_BUILD`, `LIQ_RESERVES_CHANGED`, non-WSOL debt or WSOL collateral. `min_received` = the seized-collateral estimate minus 50 bp (enforced by klend on chain). The swap's on-chain minimum out must cover repay + flash fee + tip + tx fee + 3 ATA rents + `SOL_JITO_MIN_PROFIT_LAMPORTS`, and the tip must stay within `SOL_JITO_MAX_TIP_SHARE_BP` of the surplus (otherwise `PROFIT_FLOOR_UNREACHABLE` / `TIP_SHARE_EXCEEDS_CAP`). `assertFlashArbProfitFloor` credits the liquidation leg only its `min_received`. The usual pipeline then applies: `sigVerify` simulation, net-balance guard, journal, `sendBundle`. Rows the runtime cannot execute never take a live top-K slot (`liveExcludedNoEncoderCount`). **Size:** without a KLend address lookup table the packed plan is about 1,386 bytes, so the signer refuses it `TX_TOO_LARGE` before anything is sent. It fits once the KLend accounts come from a table (`cfg.klendLiquidationLookupTables`, code-level; no operator table exists yet). **Disarmed:** one live row per cycle has its verified leg shadow-simulated read-only (`sigVerify: false`, the obligation owner as the simulated payer) into `engines.lendingLiquidations.kaminoShadowSimulation` (`HEALTHY_AT_SIM`, `PASSED_HEALTH_CHECK`, `KLEND_<error>`). MarginFi / Save have no encoder. Only the LST round trip (Jupiter legs inside a KLend WSOL flash loan) or an upstream `execution` block executes.
 **Execution slice (armed only, `SOL_JITO_LIVE_ARMED=1` + `SOL_JITO_KLEND_LIQ_SCAN=1`, no new env var):** a live-feed Kamino row whose debt reserve is the configured KLend WSOL flash reserve (`SOL_JITO_KLEND_*`) runs `[CU limit 1,000,000, CU price, payer WSOL / cToken / collateral ATAs, KLend WSOL flash borrow (= repay amount), refresh_reserve x N, refresh_obligation, liquidate v2, Jupiter route collateral -> WSOL, flash repay, Jito tip]`. At build time the obligation, its reserves, the market and the Clock are re-read byte-equal on every provider (`readObligation`) and re-evaluated; it refuses on provider disagreement, a stale slot, a stale or invalid oracle, `OBLIGATION_HEALTHY_AT_BUILD`, `LIQ_RESERVES_CHANGED`, non-WSOL debt or WSOL collateral. `min_received` = the seized-collateral estimate minus 50 bp (enforced by klend on chain). The swap's on-chain minimum out must cover repay + flash fee + tip + tx fee + 3 ATA rents + `SOL_JITO_MIN_PROFIT_LAMPORTS`, and the tip must stay within `SOL_JITO_MAX_TIP_SHARE_BP` of the surplus (otherwise `PROFIT_FLOOR_UNREACHABLE` / `TIP_SHARE_EXCEEDS_CAP`). `assertFlashArbProfitFloor` credits the liquidation leg only its `min_received`. The usual pipeline then applies: `sigVerify` simulation, net-balance guard, journal, `sendBundle`. Rows the runtime cannot execute never take a live top-K slot (`liveExcludedNoEncoderCount`). **Size (v0 + published lookup tables, no operator table):** the transaction is compiled with Kamino's own Main Market table (`KAMINO_MAIN_MARKET_LOOKUP_TABLE` = `FGMSBiyV...`, the `lookupTable` Kamino publishes in its market config, provenance in code) plus the route's Jupiter tables (`addressLookupTableAddresses` from `/swap-instructions`). Every table is re-read byte-equal on >= 2 providers at build time (the feed's `readAccounts`); a missing, deactivated, wrongly owned or disagreeing table refuses, and a plan still over 1,232 bytes refuses `KLEND_LIQ_TX_TOO_LARGE` before signing. `tools/klend_liquidation_mainnet_sim.mjs --full-v0` simulated the whole transaction (real Jupiter route) on 2 providers: 1,104 bytes (1,687 without tables), failing only at the liquidate instruction with `Custom(6016)` (`test/fixtures/klend_liquidation_mainnet_sim_full_v0.v1.json`). Kamino's table covers 36 of the 58 Main Market reserves (SOL, USDC, USDT, JitoSOL, mSOL, JUP, ...); obligations on the others are refused by the size check. **Disarmed:** one live row per cycle has its verified leg shadow-simulated read-only (`sigVerify: false`, the obligation owner as the simulated payer) into `engines.lendingLiquidations.kaminoShadowSimulation` (`HEALTHY_AT_SIM`, `PASSED_HEALTH_CHECK`, `KLEND_<error>`). MarginFi / Save have no encoder. Only the LST round trip (Jupiter legs inside a KLend WSOL flash loan) or an upstream `execution` block executes.

### Environment read by the code but not in `env.example`

| Variable | Default | Meaning |
| --- | --- | --- |
| `SOL_JITO_STATE_DIR` | `../state/paper/sol_jito_bot` | State directory (`--state-dir` wins). |
| `SOL_RPC_URLS` | unset | Extra comma-separated RPC URLs after the primary and fallback. |
| `SOL_JITO_BLOCK_ENGINE_URLS` | unset | Explicit https Block Engine URLs, in addition to the region names. |
| `SOL_JITO_DAILY_LOSS_LAMPORTS` | `500000000` | Realized loss per UTC day that writes the durable `SOL_LIVE_LOSS_LATCH`. |
| `SOL_JITO_ROLLING_LOSS_LAMPORTS` | `1000000000` | Realized loss over a rolling 24 h that writes the same latch. |
| `SOL_JITO_MAX_CONSECUTIVE_LOSSES` | `5` | Consecutive losing or failed on-chain bundles before the latch. |
| `SOL_JITO_MAX_TIP_LAMPORTS` | unset (hard ceiling 5 SOL) | Absolute Jito tip cap per bundle. Set it: the default ceiling is ten times the default SOL floor. |
| `SOL_JITO_MAX_SIM_SLOT_LAG` | `2` | Slots the simulation may run past the pre-state read. |
| `SOL_JITO_MAX_CANDIDATES_PER_CYCLE` | `5` | Ranked candidates one armed cycle may try (1 to 16). |
| `SOL_JITO_LST_SLIPPAGE_BPS` | `8` | Per-leg slippage the scanner and producer price with (also the live legs unless `SOL_JITO_LIVE_SLIPPAGE_BPS` is set). |
| `SOL_JITO_PRODUCER_MIN_BORROW_LAMPORTS` / `_MAX_` / `_BORROW_STEP_` | 1 SOL / 50 SOL / 0.01 SOL | Flash-borrow search range and grid of the producer. |
| `SOL_JITO_SNAPSHOT_CONFIG` | unset | Config path for the `live_pool_snapshot_writer.mjs` CLI (`--config` wins). |
| `SOL_JITO_SPEED_STACK`, `SOL_JITO_JITO_VALIDATORS` | on, empty | See the speed stack section below. |
| `APEX_RUST_CORE=0`, `APEX_NAPI_DISABLE=1` | unset | Force the exact BigInt twins instead of the native kernels. |

### Hot-path benchmark

`node sol_jito_bot/test/bench/hot_path.bench.mjs [--root <other copy>]` runs offline against a fake network and prints the per-scan breaker cost, the blockhash refresh time, the journal bookkeeping per submit and the ordered request trace of one armed LST cycle.

The blockhash cache reads `getLatestBlockhash` and `getBlockHeight` together. A refresh is validated in full before any state changes (a malformed, failed or lagging answer leaves the previous pair, the height and the inline-height memo untouched), and because the two reads may be answered from different slots the height is floored at the one the blockhash answer itself implies (`lastValidBlockHeight - 150`), so the blocks-left margin can only err short.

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
