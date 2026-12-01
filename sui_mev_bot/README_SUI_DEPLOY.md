# Sui PTB MEV Keeper — Max-Speed GraphQL / gRPC-Ready Streaming & Fail-Closed PTB Signer Seam

Run from the repository root with Node 22 (zero external npm dependencies — Node 22 built-ins only). The keeper uses existing Move packages through a programmable transaction block (PTB) with no contract deployment or npm installation.

~~~shell
node --test "sui_mev_bot/test/**/*.test.mjs"
node sui_mev_bot/sui_keeper.mjs --once
node sui_mev_bot/sui_keeper.mjs --poll-ms 250
node sui_mev_bot/sui_keeper.mjs --stream --poll-ms 250
~~~

## Disarmed Posture (Pure Lane A)

- `SUI_MEV_LIVE_ARMED=0` is the default and is strictly enforced by the CLI **before any disk or network I/O**: any non-`"0"` value exits immediately with status code **`2`**.
- `LIVE_BROADCAST_CAPABLE = false` and `LANE_B_PROMOTION_REQUIRED = true` in `sui_mev_bot/ptb_signer_seam.mjs`. No private keys, seed phrases, or live broadcast logic exist in `sui_mev_bot/`.

## Transport Architecture (`sui_rpc.mjs`)

Public Sui JSON-RPC is retired by Mysten/Sui Foundation. `createSuiStreamingTransport` replaces the legacy 8+ sequential HTTP JSON-RPC RTT waterfall with a zero-dependency hybrid transport:

1. **Sui GraphQL Primary (`makeSuiGraphqlClient`):** Auto-detected on `/graphql` endpoints. Bundles checkpoint header, epoch, `referenceGasPrice`, and operator balance into **1 single HTTP RTT** (`fetchTickSnapshot`), and runs candidate simulations via GraphQL `simulateTransaction`.
2. **gRPC-Ready Checkpoint Streaming (`streamFactory` / `--stream`):** Accepts an injectable `streamFactory` (for private Sui gRPC v2 `SubscribeCheckpoints` or subscription bridges) and consumes pushed checkpoint headers directly with **0 checkpoint RTTs** and strict monotonic sequence validation.
3. **Private Fullnode JSON-RPC Fallback:** Automatically fails over to verified private JSON-RPC fullnodes while validating every endpoint via `validateArmedSuiRpcUrl` (HTTPS/GRPCS only, plaintext HTTP/GRPC allowed strictly on loopback, zero embedded URL credentials, full URL/token redaction).
4. **RTT Waterfall Elimination (`<= 2` RTTs steady state, ~30–60 ms target):**
   - Chain identifier verified and cached **once at startup** (0 hot-path RTTs).
   - `ReferenceGasPriceCache` caches `referenceGasPrice` with epoch-aware TTL (`SUI_MEV_GAS_PRICE_TTL_MS=300000`) and non-blocking background refresh (0 hot-path stall).
   - Candidate simulations (`sui_devInspectTransactionBlock` / GraphQL `simulateTransaction`) execute **concurrently** with bounded parallelism (`SUI_MEV_DEVINSPECT_CONCURRENCY=8`).

## DeepBook V3 Pre-Screening & Optional Rust N-API Hook (`deepbook_v3_prescreen.mjs`)

Before spending any simulation RTT, candidates carrying DeepBook V3 orderbook snapshots are pre-screened locally using exact `BigInt` Q64.64 book-walk math matching `rust/apex-core/src/multichain_amm.rs::mc_sui_deepbook_clob_quote`:
- Enforces exact `lot_size` floor rounding and `min_size` abort rules (`DEEPBOOK_BELOW_MIN_SIZE`, `DEEPBOOK_LOT_SIZE_DUST_ABORT`, `DEEPBOOK_BOOK_EXHAUSTED`, `DEEPBOOK_INSUFFICIENT_OUTPUT`).
- Exposes `registerDeepBookNativeKernel(addon)` (contract-verified against `MULTICHAIN_AMM_CONTRACT`) so PR #4A's compiled Rust N-API `mc_sui_deepbook_clob_quote` kernel plugs in cleanly with zero changes when loaded.

## N=16 Owned Gas-Coin Pool & Lane B Signer Seam (`gas_coin_pool_n16.mjs` & `ptb_signer_seam.mjs`)

- Every profitable PTB leases a disjoint owned SUI gas coin from `SuiGasCoinPoolN16`, enforcing owned-object FastPath equivocation protection and the mandatory `>= 1.00 SUI` (`1_000_000_000n` MIST) reserve floor.
- `createPtbSubmissionSeam` packages the complete execution lifecycle (gas coin lease -> frozen execution request with SHA-256 PTB fingerprint & bound `gasPayment` -> `verifyTreasury` -> fast freshness + `HALT` re-check -> exclusive `submission_pending` lock -> signer execution -> atomic coin release & version bump, or equivocation-safe coin quarantine on ambiguous outcomes) behind a clean Lane B promotion seam so a `<50` LOC Lane B PR can wire a private Sui gRPC signer once owner deploys.

## Feed Format, HALT & Recovery

- Feed format: JSON array of at most 100 `lst` or `lending` entries with `checkpoint`, `oracleMs`, `plan`, optional `valuation`, optional `deepbookPool`, and optional `ownedObjects` / `sharedObjects`.
- Default state directory: `state/paper/sui_mev_bot/` (`keeper_status.json`, rotated `sui_events.jsonl`, `breaker_state.json`, `HALT`, `submission_pending`).
- Create `HALT` inside the configured state directory to immediately block all simulations and handoffs:

~~~powershell
New-Item -ItemType Directory -Force state/paper/sui_mev_bot | Out-Null
New-Item -ItemType File -Force state/paper/sui_mev_bot/HALT | Out-Null
~~~
