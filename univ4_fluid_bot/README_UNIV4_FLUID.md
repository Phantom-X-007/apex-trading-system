# APEX Wave 18-A — Uniswap V4 Singleton + Fluid DEX/Vault + RedStone Atom OEV Bot

Standalone **Pure Lane A** dry-run scanner & bid calibrator built with **pure Node 22 ESM built-ins only** (zero external runtime dependencies, no `npm install`, no `node_modules`).

## Modules

| File | Purpose |
| --- | --- |
| `rpc_safety.mjs` | Strictly read-only JSON-RPC failover client (`READ_ONLY_RPC_METHODS` allowlist throws before any `fetch()`), pure-`BigInt` Multicall3 ABI encode/decode, `redactUrl()`, `UNIV4_FLUID_LIVE_ARMED=0` fail-closed guard, `HALT` kill-switch & atomic persisted rolling revert-gas circuit breaker. |
| `univ4_scanner.mjs` | Uniswap V4 `PoolManager.unlock()` 0 bp flash-accounting multi-hop scanner (pure V4 and V4↔V3/Fluid cycles), `LPFeeLibrary` dynamic-fee hook flag (`0x800000`) & volatility-spike fee decay detector, exact `BigInt` currency-delta netting (`delta0 == 0 && delta1 == 0` fail-closed), EIP-1559 gas savings vs V3. |
| `fluid_dex_scanner.mjs` | Fluid DEX Smart-Collateral / Smart-Debt pool cross-venue spread evaluator (vs UniV4/V3/Curve) and Fluid Vault branch/tick batch liquidation planner with exact `BigInt` bad-debt caps, shallow-DEX hyperbolic unwind slippage optimization, and batch vs per-user gas efficiency. |
| `oev_bid_engine.mjs` | RedStone Atom / OEV-Share first-price sealed-bid auction calibrator computing exact `bidWei` via Nash shading `(N-1)/N`, strictly capped by `maxBidShareBp` (≤ 9000 bps) and `netAfterBidUsd >= minProfitUsd`, failing closed on `grossEdge <= gasCost`, `N < 1`, or stale/future oracle timestamps. |
| `univ4_fluid_runner.mjs` | Unified coalesced dry-run loop (`--once`, `--sample`, `--poll-ms`, `--state-dir`), atomic `state/paper/univ4_fluid_bot/keeper_status.json`, and size-rotated redacted `events.jsonl`. |

## Safety Posture (Non-Negotiable)

- **Strictly disarmed by default:** `UNIV4_FLUID_LIVE_ARMED=0`. Setting any other value exits non-zero (code `2`) immediately before touching RPC or disk.
- **Zero keys / zero broadcasting:** `LIVE_BROADCAST_CAPABLE = false`. Any state-mutating RPC call (`eth_sendRawTransaction`, `eth_sendTransaction`, `eth_sign`, `mev_sendBundle`, etc.) throws `ReadOnlyRpcError` before any network request is made.
- **Zero leaked secrets:** Every log line, error message, status snapshot, and JSONL event is scrubbed through `redactUrl()`.
- **Kill-switch & circuit breaker:** Create `state/paper/univ4_fluid_bot/HALT` to immediately halt scans. Corrupt `breaker_state.json` fails closed, writes `HALT`, and preserves the corrupt file intact.

## Quick Verification & Dry-Run Operations

```powershell
# 1. Run full unit test suite (pure Node built-ins, zero network)
node --test univ4_fluid_bot/test/unit/univ4_fluid.test.mjs

# 2. Syntax-check all ESM modules
node --check univ4_fluid_bot/rpc_safety.mjs
node --check univ4_fluid_bot/univ4_scanner.mjs
node --check univ4_fluid_bot/fluid_dex_scanner.mjs
node --check univ4_fluid_bot/oev_bid_engine.mjs
node --check univ4_fluid_bot/univ4_fluid_runner.mjs

# 3. Single offline dry-run pass using deterministic built-in sample fixtures
$env:UNIV4_FLUID_LIVE_ARMED="0"
node univ4_fluid_bot/univ4_fluid_runner.mjs --once --sample

# 4. Verify fail-closed exit when armed flag != "0"
$env:UNIV4_FLUID_LIVE_ARMED="1"
node univ4_fluid_bot/univ4_fluid_runner.mjs --once   # exits non-zero (code 2)

# 5. Continuous coalesced dry-run loop (3s poll)
$env:UNIV4_FLUID_LIVE_ARMED="0"
npm --prefix univ4_fluid_bot run watch:univ4
```

## Runtime State Artifacts

Written atomically under `state/paper/univ4_fluid_bot/` (gitignored):
- `keeper_status.json` — latest redacted dry-run summary across UniV4, Fluid, and RedStone Atom OEV.
- `events.jsonl` (rotated `.1`..`.3`) — redacted scan & halt event trail.
- `breaker_state.json` — persisted rolling revert-gas window & consecutive-revert state.
- `HALT` — emergency stop file (remove manually after investigation to resume).

## Wave 58 PR-B8 — live signer (Lane B)

This folder is Lane B (`scripts/check_lane_guard.py`). It still ships disarmed: `UNIV4_FLUID_LIVE_ARMED=0` runs only the
read-only scan plane, which never reads a key, signs or sends. `UNIV4_FLUID_LIVE_ARMED=1` arms the shared signer in
`keepers_evm/evm_live_signer.mjs` only when the whole live block of `env.example` is valid (operator key file, https://
RPCs without user:pass@, private relays on chain 1 / an explicit sequencer on L2s, gas caps, the V3 executor). Anything
missing exits 2 before any I/O, and the offline sample mode is never armed.

- **What it sends:** executable UniV4 / Fluid candidates whose hook-safety gate passed and that carry an owner-verified
  route (`execution` block or `UNIV4_FLUID_EXECUTION_ROUTES_JSON`) through `executeUniV4Unlock` / `executeFlashSteps` /
  `executeBatchSteps`. RedStone Atom OEV bids stay with the mev_bot/v3 solver.
- **Hooks (one positive rule, fail closed):** a plan is forwarded only when (1) every V4 hop of the candidate states its
  hook in exactly one way (`hookAddress`, `hooks`, `poolKey.hooks` or `poolKey.hookAddress`; the zero address states a
  hookless pool; silence, two different values or a non-address refuse the hop) and that hook is the zero address or on
  the allow-list of the chain the plan runs on, `UNIV4_FLUID_HOOK_ALLOWLIST_<chainId>` (no chain-agnostic list, no
  fallback between chains); (2) every built step that can reach a V4 pool decodes to a `PoolKey` whose hook passes the
  same check; and (3) the pools the route touches are exactly the pools the gates evaluated: the same set of `PoolId`s,
  and every gate entry matches the routed key of its id on hook and fee (two hops on one pool that claim different
  hooks or fees are refused, `ROUTE_POOL_MISMATCH`; neither claim can overwrite the other). A Fluid spread with a `univ4` neighbour states that pool as `neighborPoolKey`. The feed's `hookVerified` and
  `hookFlags` are ignored. Dynamic-fee pools are priced and gated with the live `slot0.lpFee`.
- **Fee cap (50 bp, fail closed):** every V4 hop must carry a known `PoolKey` fee (a whole `poolKey`, or a bytes32 pool
  id plus `poolKeyFee`); the route binding then proves it, because the `PoolId` hashes the fee. An unknown fee is refused
  (`V4_POOL_FEE_UNKNOWN`), and a dynamic-fee pool (`0x800000`) must state the fee it charges (`beforeSwapFeePpm` / `Bps`
  on the hop or its key, or a spread's `neighborFeePpm`) or it is refused (`DYNAMIC_FEE_UNRESOLVED`). A hop's hook fee
  is its beforeSwap fee plus its afterSwap fee (`afterSwapFeePpm` / `Bps`, which the scanner also charges). A ppm
  beforeSwap value is read as a raw uint24 (range checked, then the `0x400000` override flag stripped); a bps value is
  range checked and never masked; any fee field that is not an integer (bigint, safe number or decimal string) or is
  100% or more refuses. On a dynamic pool the whole LP fee counts (the higher of the stated beforeSwap fee and the priced
  `neighborFeePpm`); on a static pool the priced neighbour fee may not be below the pool's own LP fee
  (`NEIGHBOR_FEE_BELOW_POOL_FEE`; a spread row with no `neighborFeePpm` is priced at the scanner's 500 ppm), a hookless
  static pool's own fee is its price and is not capped, and on a hooked static pool only the part priced above the LP
  fee is. The capped fees of all V4 hops of a leg are added up, and a fee-on-transfer rate (`feeOnTransferBp` on the
  feed row or candidate: bigint, safe number or decimal string, 0..10000) is added on top.
- **What the route layer decodes:** the built steps (the exact calldata the executor runs), not the template shapes.
  `PoolKey` is read from every `IPoolManager` function that takes one: `initialize`, `modifyLiquidity`, `swap`, `donate`,
  `updateDynamicLPFee` and `setProtocolFee`, wherever the call is sent. A PoolManager the route names accepts only those
  and the keyless accounting calls (`sync`, `take`, `settle`, `settleFor`, `clear`, `mint`, `burn`). Uniswap's router
  entry points (`execute`, the 8-argument `executeSigned` and both 4-argument orders, `0x57be37b3` and `0x419003c3`,
  `modifyLiquidities`, `modifyLiquiditiesWithoutUnlock`, `unlock`), the PositionManager's `multicall(bytes[])`
  (`0xac9650d8`) and `initializePool(PoolKey,uint160)` (`0xf7020405`), every Multicall3 entry point (`aggregate`,
  `aggregate3` `0x82ad56cb`, `aggregate3Value`, `tryAggregate`, `tryBlockAndAggregate`, `blockAndAggregate`), and any
  call to a contract listed in `UNIV4_FLUID_V4_CONTRACTS_<chainId>` are refused as undecodable. The same refused set is
  checked again on the bound calldata of every plan, feed and discovery alike, just before the signer
  (`V4_CALL_REFUSED`). A raw step to any other target is not a V4 call and is left alone; the executor's on-chain
  `allowedTargets` list still bounds it.
- **Hydration consistency:** a hop's `PoolKey` fee must be one a pool can have, must hash (with the rest of the key) to
  the hop's pool id, and on a static pool must equal `slot0.lpFee`; a pool at a 100% LP fee is paused. Each failure
  skips that candidate with a reason code. All reads of one hydration come from one block: the head block when it is
  known, otherwise a single `aggregate3` call.
- **Floors:** each plan is held to its own engine's USD floor (`UNIV4_MIN_PROFIT_USD`, `FLUID_ARB_MIN_PROFIT_USD`,
  `FLUID_LIQ_MIN_PROFIT_USD`) on the probed on-chain profit, net of gas and bid. A non-positive floor is refused at
  configuration; an armed start that cannot convert the floors to wei on every armed chain exits 2. `live.execute` runs
  one call at a time per session (a promise queue), so the floor of the plan in hand can never be another call's.
- **Chains:** while armed, a plan is forwarded only on chains with no separate L1 data fee: 1 (Ethereum), 999 (HyperEVM),
  43114 (Avalanche C-Chain) and 11155111 (Sepolia). On every other chain the plan is dropped with
  `L2_L1_DATA_FEE_UNACCOUNTED` in `liveExecution.planSkips`; disarmed scanning and dry-run output there are unchanged.
  The bot models no L1 data fee of its own: the shared signer reads and charges it (PR #742); the bot stays scan-only
  on rollups. Discovery sizes with exactly zero L1 data fee on the chains above, whatever `l1DataFeeWei` its config
  carries. The discovery cost reservation narrows only the per-gas fee cap (with `gasLimitCap = gasUnits` that bounds
  the gas part to `gasUnits x feeCapWei`); the per-transaction cost cap is left at the chain's, so a signer-charged
  data fee on top of gas is not refused. **Before any rollup is unlocked for armed execution**, the rollup's L1-fee bound
  must be subtracted from `remainingRevertWei` before signing: once `l1DataFeeWei > 0`, gas plus the L1 data fee can
  exceed the reservation and the rolling revert budget (cross-vendor review, round 3). Not reachable today: armed
  execution is limited to the chains above.
- **RPC chain binding:** every read-only client is bound to the chain it serves. The scan list (`UNIV4_FLUID_RPC_URLS`)
  serves `UNIV4_FLUID_SCAN_CHAIN_ID` (default 1); an endpoint that reports another chain id is dead for that client and
  its head is never adopted. Discovery's list is bound to the discovery `chainId`.
- **One bad row never stops a cycle:** a malformed or paused candidate is skipped with a reason code
  (`rejectedCandidates` in `keeper_status.json`); the other candidates of every engine are still scanned.
- **Before signing:** the halt files (`state/paper/GLOBAL_HALT`, `state/paper/mev_bot/HALT`, this bot's `HALT`; any stat error
  other than ENOENT counts as halted), the bot's circuit breaker, `eth_call` + `eth_estimateGas` of the exact calldata,
  the V3 profit probe (`minProfit = type(uint256).max` -> `InsufficientProfit(actual)`, then `minProfit` just under it),
  the fee / gas-limit / per-transaction cost caps, and the net profit after gas.
- **Signing and sending:** a pure-JS secp256k1 EIP-1559 signature (RFC 6979, low-s), a durable journal record keyed by the
  transaction hash and written with fsync BEFORE the broadcast, and private submission with `X-Flashbots-Signature`.
  On start and every tick the journal is reconciled by receipt, nonce and lookup. A transaction is never blindly resent.
- **One signer per key:** `state/paper/.signer_lock_<chainId>_<address>.lock`, the same lock mev_bot/v3 uses.
- **What to copy to a server:** this folder does not run alone. It imports `keepers_evm/evm_live_signer.mjs`,
  `keepers_evm/executor_v3_encoder.mjs`, `keepers_evm/soak_metrics.mjs` and `deploy/multichain_route_cache_engine.mjs` by
  relative path (`rust/apex-napi/` is optional). Keep the repository layout, then check with
  `node univ4_fluid_bot/univ4_fluid_runner.mjs --once --sample` (no network, no key).
- **Latency check:** `node univ4_fluid_bot/test/bench/latency_bench.mjs 25` times a discovery cycle against a mock RPC.
- **Supervisor telemetry:** `keeper_status.json` carries `gas_balance_base_units` (exact wei) and `gasObservedAtMs` only while
  the operator balance reading is under 30 s old. A missing or stale reading omits both, so the fleet supervisor fails closed.

## W69 — live UniV4 cycle feed (Lane B)

`univ4_hook_live_feed.mjs` replaces the hand-written `UNIV4_OPPORTUNITIES_JSON` rows when `UNIV4_HOOK_LIVE_FEED_JSON`
is set (see `env.example`). Per cycle: every provider's head in parallel, the lowest fresh same-chain head pinned, then
ONE Multicall3 batch (StateView `getSlot0` / `getLiquidity`, PoolManager flash balances, token `decimals`, Chainlink
`latestRoundData`) at `{blockHash, requireCanonical: true}` on `quorum` distinct providers whose return bytes must be
identical. Rows and hops carry the `blockNumber` / `blockHash` they were read at. A stale, future, wrong-chain or
short-quorum head, diverging heads, a reverted, malformed or disagreeing batch refuse the whole sleeve for that cycle
(`keeper_status.json` `hookLiveFeed.error`); a bad pool, token or price fails only its own cycle. Hop depth is the
virtual reserve of the current tick range and the cycle input is capped so no hop leaves it; the V4 protocol fee is
taken out of the price. The pinned head is one provider's claim (EIP-1898 binds only its hash to the canonical chain),
so the batch opens with Multicall3 `getChainId` / `getBlockNumber` / `getCurrentBlockTimestamp` / `getBasefee` and is
sent with `gasPrice` = the claimed base fee (an `eth_call` without one runs at BASEFEE 0): every quorum provider's EVM
attests the header inside the byte-compared bytes, and a claim that differs is `LIVE_FEED_HEADER_MISMATCH` (round 2,
Gemini P1). Only settlement tokens and the native token read a USD feed, each under its own bound (`tokens.SYM.maxFeedAgeS`,
else `maxFeedAgeS`, default 3600 s). Read-only check against public RPCs: `node univ4_fluid_bot/test/live/univ4_hook_live_feed_mainnet_check.mjs`;
latency: `node univ4_fluid_bot/test/bench/univ4_hook_live_feed_bench.mjs`.
